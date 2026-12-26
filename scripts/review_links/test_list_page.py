"""Test The List page with private records and a real browser."""
from __future__ import annotations
import base64
import html
import io
import json
import os
import re
import shutil
import subprocess
import tempfile
import threading
import time
import unittest
import zlib
from collections.abc import Callable, Generator, Sequence
from concurrent.futures import Future, ThreadPoolExecutor
from contextlib import closing, contextmanager, redirect_stderr, redirect_stdout
from dataclasses import replace
from datetime import UTC, date, datetime, timedelta
from http.client import HTTPConnection, IncompleteRead
from itertools import product
from pathlib import Path
from typing import BinaryIO, cast, override
from unittest.mock import Mock, patch
from urllib.parse import parse_qs, urlencode, urlsplit
from uuid import uuid4
from xml.etree import ElementTree
from scripts.production import (
    change_move, followers, delivery_state, family_move, investigation, item_changes, list_design, list_destination, list_records, list_settings, change_record_alert, change_review, change_routing, list_exchange, queue_order, record_store,
    repeat_rule, showrunners, staff, the_list, update_registration, workflow, session_pane,
)
from scripts.agents.remote import local_machine
from scripts.lib import build_folders, conf, file_lock, scratch
from scripts.lib.git_test_support import commit_repository, fixture_git_environment
from scripts.lib.process_supervisor import launch
from scripts.lib.test_hang_guard import TEST_HANG_GUARD_SECS
from scripts.lib.user_zone import user_zone
from scripts.lint.memory_test_support import write_config_fixture
from scripts.message import session_send
from scripts.review_links.test_page_question import question_outcome
from scripts.production.staff_test_support import legacy_producer_fixture
from scripts.production.change_review_test_support import registered_fixture_image
from scripts.review_links import (
    console, form_nonce, fuzzy_search, go_ledger, image_store, list_page, list_question_delivery, org_chart, page_frame, serve, settings_page, studio_page, answer_sources,
    change_browser, change_page, new_item_dialog, page_version, question_record, reply_proofs, review_events, review_items,
    review_link, review_page, review_submissions, staff_names,
)
from scripts.review_links.browser_test_support import Chrome, firefox_probe_results, outage_view_script
from scripts.review_links.change_answer_test_support import answer_as_owner, calling_as_owner
from scripts.review_links.server_test_support import started_review_server
from scripts.review_links.list_page_test_support import load_tests as load_tests
from scripts.review_links.list_page_test_support import (
    ListPageFixture, MORTY, OWNER, OTHER, DWIGHT, NOW, LAYOUT_PROOF_FONT, without_scripts,
    DELIVERED_SEEN_FETCH_STUB, complete_studio_detail, sequence_numbers, sequence_section,
)
from scripts.worktree import worktree_records, worktrees


TYPE_IN_FIELD = r"""
 window.type=(field,text)=>{
  if(document.activeElement!==field()) throw new Error('The field has no cursor.');
  document.execCommand('insertText',false,text);
 };
"""

# The read of the current detail of L1 waits for release(). The page shows the kept copy until then.
FIELD_IN_USE = TYPE_IN_FIELD + r"""
 const released=new Promise(resolve=>{window.release=resolve;});
 const read=window.fetch.bind(window),query=url=>new URL(url,location.href).searchParams;
 window.fetch=async(url,options)=>{
  if(query(url).get('detail')==='1' && query(url).get('item').endsWith('/L1') && !query(url).has('copy')) await released;
  return read(url,options);
 };
 window.card=()=>{
  const open=document.querySelector('[data-list-linked-overlay] [data-list-item]') ?? row(1);
  return recordDetails(open);
 };
 window.old=()=>card().querySelector('[data-old-detail]');
 window.pause=JSON.parse(document.querySelector('[data-page-status]').dataset.statusOptions).typingQuietSeconds*1000+500;
"""

OPEN_LINKED_CARD = r"""
 await openRow(row(2));
 recordDetails(row(2)).querySelector('[data-sequence-number="1"] [data-list-linked-card]').click();
"""
LINKED_CARD_IS_READY = ("document.querySelector('[data-list-linked-overlay] [data-list-item]') && !old()"
                        + " && card().querySelector('[data-sequence-add]')")
# window.used gives the field in the current detail, and window.field is the element that nate uses.
FIELD_STAYS = r"""
 for(const end=performance.now()+pause;performance.now()<end && field.isConnected;)
  await new Promise(resolve=>setTimeout(resolve,50));
 if(used()!==field || document.activeElement!==field) throw new Error('The new detail replaced the field in use.');
"""
# The add box is open in the step of L2. It has words and does not have the cursor.
WORDS_IN_ADD_BOX = r"""
 card().querySelector('[data-sequence-number="2"]').closest('.sequence-step').querySelector('[data-sequence-add="related"]').click();
 window.used=()=>card().querySelector('[data-link-add-input]');
 window.field=used();
 type(used,'#2');
 field.blur();
"""
WORDS_MOVED = ("used() && used()!==field && used().value==='#2' && used().checkVisibility()"
               + """ && used().closest('.sequence-step').querySelector('[data-sequence-number="2"]')"""
               + """ && used().closest('.sequence-step').querySelector('[data-sequence-add="related"][aria-expanded="true"]')""")

MESSAGE_BOX = "window.box??=()=>card()?.querySelector('[data-feedback-form] textarea[name=words]');"
# Type words in window.box and paste a picture.
PASTE_PICTURE = r"""
 const field=box();
 field.focus();
 field.value='Keep the delivery note.';
 field.dispatchEvent(new Event('input',{bubbles:true}));
 const clipboardData=new DataTransfer();
 clipboardData.items.add(new File(['picture'],'screen.png',{type:'image/png'}));
 field.dispatchEvent(new ClipboardEvent('paste',{clipboardData,bubbles:true,cancelable:true}));
 field.setSelectionRange(4,4);
"""
# window.box gives the box with the picture, and window.caretBox gives the box with the caret. Each is the message box if the test sets no other.
# The upload starts here and ends when the test calls savePicture().
UPLOAD_STARTS = r"""
 window.limit=message=>new Promise(done=>setTimeout(done,4500)).then(message);
""" + MESSAGE_BOX + r"""
 window.caretBox??=box;
 window.caret=()=>document.activeElement===caretBox() ? caretBox().selectionStart : 'not in the box';
 const send=window.fetch;
 // The attribute lets until see the start.
 window.fetch=(path,options)=>path!=='/console/pasted-image' ? send(path,options) : new Promise(done=>{
  window.uploadSignal=options.signal;
  window.uploadCount=(window.uploadCount ?? 0)+1;
  window.failPicture=status=>done(new Response(null,{status}));
  // The result ends when the page has read the answer.
  window.savePicture=()=>new Promise(read=>done({ok:true,json:async()=>{
   setTimeout(read);
   return {path:'/pictures/0123456789abcdef0123.png'};
  }}));
  document.body.dataset.uploadStarted='';
 });
""" + PASTE_PICTURE + r"""
 await until(()=>window.savePicture,limit(()=>'The upload does not start.'));
 check(card().querySelector('[data-upload=pending]') && !uploadSignal.aborted,'The card does not show the upload.');
"""
# The test starts the next try of the upload with nextTry(). The result of pictureIsMarked() ends when the page marks the picture.
NEXT_TRY_WAITS = r"""
 const wait=window.setTimeout.bind(window);
 window.setTimeout=(run,delay,...rest)=>delay===5000 ? (window.nextTry=run,0) : wait(run,delay,...rest);
 window.pictureIsMarked=tile=>new Promise(done=>new MutationObserver(done).observe(tile,{attributes:true,attributeFilter:['data-reason']}));
"""
# The card is in the dialog. Its row in the List is closed, so no box of the item stays on the page.
CARD_LEAVES = r"""
 const left=box(),returned=new Promise(resolve=>addEventListener('popstate',resolve,{once:true}));
 close();
 await Promise.race([returned,limit(()=>{throw new Error('The page does not return from the dialog.');})]);
 check(!left.isConnected,'The card stays on the page.');
 check(!box(),'The page still has a message box for the item.');
"""
NEXT_CARD_OPENS = r"""
 row(1).querySelector('.list-toggle').click();
 await until(()=>box() && !old(),limit(()=>'The next card does not open.'));
"""
# window.box gives the instruction box. It is on the page only while the Later picker is open.
INSTRUCTION_BOX = r"""
 window.limit=message=>new Promise(done=>setTimeout(done,4500)).then(message);
 window.box=()=>card()?.querySelector('[data-schedule-words]');
"""
PICKER_OPENS = r"""
 const form=card().querySelector('[data-feedback-form]');
 form.querySelector('[data-later-toggle]').click();
 if(form.querySelector('[data-later-custom]').hidden) form.querySelector('[data-later-choose]').click();
 await until(box,limit(()=>'The Later picker does not open.'));
"""
# Item 1 has a question. The picture goes in its card.
QUESTION_BOX = r"""
 window.card=()=>recordDetails(row(1));
 window.box=()=>card()?.querySelector('[data-studio-question-card] [data-review-form] textarea[name=feedback]');
 await openRow(row(1));
 await until(box,new Promise(done=>setTimeout(done,4500)).then(()=>'The question card does not load.'));
"""
QUESTION_LEAVES = r"""
 const message=()=>card()?.querySelector('[data-feedback-form] textarea[name=words]');
 window.postMessage('console-shown',location.origin);
 await until(()=>message() && !box(),limit(()=>'The question leaves, but the item has no message with its draft.'));
"""
# NEW_CONTENT is the text that only the new detail has.
UPLOAD_STAYS = r"""
 const newDetail=()=>Boolean(card()?.textContent.includes(NEW_CONTENT));
 const saw=()=>' The card shows '+JSON.stringify({newDetail:newDetail(),uploadStopped:uploadSignal.aborted,
  pendingPictures:card()?.querySelectorAll('[data-upload=pending]').length,words:box()?.value,caret:caret()})+'.';
 await until(()=>newDetail() && box(),limit(()=>'The card does not show the new detail during the upload.'+saw()));
 check(!uploadSignal.aborted && card().querySelectorAll('[data-upload=pending]').length===1,'The new detail stopped the upload.'+saw());
 check(box()?.value==='Keep the delivery note.','The new detail lost the words.'+saw());
 check(caret()===4,'The new detail moved the caret.'+saw());
 savePicture();
 await until(()=>card().querySelector('[data-paste-image-name="0123456789abcdef0123.png"]'),
  limit(()=>'The card lost the picture.'+saw()));
 check(box().value==='Keep the delivery note.\nImage: /pictures/0123456789abcdef0123.png\n','The box lost the picture or the words.'+saw());
 check(!card().querySelector('[data-upload]'),'The saved picture still shows as an upload.'+saw());
 check(newDetail(),'The save removed the new detail.'+saw());
 check(caret()===4,'The save moved the caret.'+saw());
"""

# window.ask sends a question from a form of a row. window.line gives the reasons above the rows.
# window.reply gives the reply to the next question with the words "Which totals?".
ASK_FROM_A_ROW = r"""
 window.questionCard='[data-studio-question-card] [data-review-form]';
 window.itemForm='[data-feedback-form]';
 window.line=()=>document.querySelector('[data-hidden-action-status]').textContent;
 window.shown=number=>Boolean(row(number)?.getClientRects().length);
 window.undoButton=()=>document.querySelector('[data-send-undo] button');
 window.ask=async(number,selector,words,action='question')=>{
  const form=()=>recordDetails(row(number))?.querySelector(selector);
  await until(()=>{
   if(!row(number)) return false;
   if(!recordIsOpen(row(number))) row(number).querySelector('.list-toggle').click();
   return form() && !form().dataset.sending && !recordDetails(row(number)).querySelector('[data-old-detail]');
  });
  const {elements}=form(),field=elements.feedback ?? elements.words;
  field.value=words;field.dispatchEvent(new Event('input',{bubbles:true}));
  form().querySelector('[value="'+action+'"]').click();
 };
 const send=window.fetch;
 window.reply=null;
 window.fetch=(url,options)=>{
  const body=options?.method==='POST' && reply ? new URLSearchParams(options.body) : null;
  if(!body || (body.get('feedback') || body.get('words'))!=='Which totals?') return send(url,options);
  const answer=reply;
  window.reply=null;
  return answer;
 };
"""

ADD_BOX_IS_CLOSED = ("used() && used().closest('[data-link-add]').hidden && !used().value"
                     + """ && !card().querySelector('[data-sequence-add][aria-expanded="true"]')""")


class ListPageTests(ListPageFixture):
    def test_a_video_link_has_no_thumbnail(self) -> None:
        root = self.root / "reviews"
        video = Path(__file__).parent / "fixtures/mockup-video.webm"
        record = image_store.register_file(video, image_store.images_root(root), "Movement", allow_video=True)
        link = f"/console/images.html#image={record['id']}"
        item = self.add("Check the video", evidence=link)
        detail = list_page.render_item_detail(root, list_page.ListRecord(MORTY.id, item),
                                             status=change_page.DeliveryStatus(root),
                                             review_records=list_page.LinkedReviewRead.FROM_DISK).decode()
        links = detail.split('<section class="item-links">', 1)[1].split("</section>", 1)[0]
        self.assertIn(f'data-list-picture="{record["id"]}"', links)
        self.assertIn(f'href="{link}"', links)
        self.assertNotIn("<img", links)

    def test_item_log_shows_unit_values_as_owners(self) -> None:
        folder = list_records.folder(MORTY.id)
        other_unit = replace(OTHER, kind="unit")
        members = staff.StaffSnapshot((MORTY, DWIGHT, OWNER, other_unit))
        with staff.supplied_snapshot(members):
            list_settings.write_model(folder, list_settings.Model.OLD)
            item = the_list.add(MORTY.id, "Check the release", owner=other_unit.id, source="nate",
                                changes={"item_type": list_records.ItemType.BUG, "unit": other_unit.name})
            keys = MORTY.id, item.id
            _ = the_list.update(*keys, {"owner": OWNER.id, "unit": "unknown-team",
                                        "next_step": "Read the release notes."}, source="nate")
            _ = the_list.update(*keys, {"unit": other_unit.name}, source="nate")
            _ = the_list.update(*keys, {"unit": ""}, source="nate")
            saved = the_list.update(*keys, {"unit": "last-team"}, source="nate")
            old = self.render_sequence_detail(saved)
            list_settings.write_model(folder, list_settings.Model.NEW)
            new = self.render_sequence_detail(saved)

        def rows(detail: str) -> dict[str, str]:
            log = detail.split('<ol class="list-log">', 1)[1].split("</ol>", 1)[0]
            return dict(re.findall(r'data-log-index="([0-9]+)">(.*?)</li>', log, re.DOTALL))

        previous = rows(old)
        self.assertEqual(list(previous), ["4", "3", "2", "1", "0"])
        self.assertIn("Log <b>5</b>", old)
        for row in previous.values():
            self.assertIn(">Unit<", row)
        self.assertIn("Not recorded", previous["3"])
        self.assertIn("unknown-team", previous["1"])
        self.assertIn(other_unit.name, previous["2"])
        self.assertEqual(previous["0"].count(">Owner<"), 1)

        current = rows(new)
        self.assertEqual(list(current), ["4", "2", "1", "0"])
        self.assertIn("Log <b>4</b>", new)
        self.assertNotIn(">Unit<", new)
        self.assertEqual(current["0"].count(">Owner<"), 1)
        owner_row = re.search(r"<dt>[^<]*Owner</dt><dd>.*?</dd>", previous["0"])
        assert owner_row is not None
        self.assertIn(owner_row.group(), current["0"])
        self.assertIn(owner_row.group(), current["2"])
        self.assertEqual(current["1"].count(">Owner<"), 2)
        self.assertLess(current["1"].index(OWNER.name), current["1"].index("unknown-team"))
        self.assertIn("Read the release notes.", current["1"])
        self.assertIn(">Owner</dt><dd>last-team</dd>", current["4"])
        added = saved.log[0]
        assert isinstance(added.what, list_records.FieldChange)
        named = replace(added, what=replace(added.what, fields={**added.what.fields, "owner": other_unit.name}))
        with staff.supplied_snapshot(members):
            legacy = rows(self.render_sequence_detail(replace(saved, log=(named, *saved.log[1:]))))
        self.assertEqual(legacy["0"].count(">Owner<"), 1)
        record = list_records.load(*keys)
        self.assertEqual(record.unit, "last-team")
        self.assertEqual(record.log, saved.log)

    def test_item_log_shows_the_owner_move_and_omits_hidden_updates(self) -> None:
        plan = self.add("Prepare the release", list_records.ItemState.QUEUED, item_type=list_records.ItemType.PLAN)
        source = "plan conversion 65, request owner-move-plan-4b508888"
        ready = list_records.ItemChange(NOW, list_records.FieldChange("Updated", {"working_count": 0}), "design-ready")
        queued = list_records.ItemState.QUEUED
        cases: tuple[list_records.LogFields, ...] = ({"state": queued}, {"state": queued, "working_count": 0})
        for fields in cases:
            with self.subTest(fields=fields):
                move = list_records.ItemChange(NOW, list_records.FieldChange("Updated", fields), source)
                detail = self.render_sequence_detail(replace(plan, log=(move, ready)))
                log = detail.split('<ol class="list-log">', 1)[1].split("</ol>", 1)[0]
                rows: list[str] = re.findall(r'</time><div>(.*?)</div></li>', log, re.DOTALL)
                self.assertEqual([" ".join(re.sub(r"<[^>]+>", " ", row).split()) for row in rows],
                                 ["Updated — Owner move State Queued"])
                for word in ("plan conversion", "owner-move-plan-", "design-ready"):
                    self.assertNotIn(word, detail)

    def test_item_log_omits_design_only_updates(self) -> None:
        list_settings.write_model(list_records.folder(MORTY.id), list_settings.Model.NEW)
        keys = MORTY.id, the_list.add(MORTY.id, "Improve the page", owner=OWNER.id, source="nate",
                                      changes={"item_type": list_records.ItemType.PLAN}, has_plan_document=True).id
        _ = the_list.save_feedback(*keys, list_records.PageFeedback("comment", "Change the color."))
        saved = the_list.update(*keys, {"next_step": "Read the comment."}, source=OWNER.name)
        self.assertIn("design", [field for entry in saved.log if isinstance(entry.what, list_records.FieldChange)
                                 and entry.what.action == "Updated" for field in entry.what.fields])
        detail = self.render_sequence_detail(saved)
        log = detail.split('<ol class="list-log">', 1)[1].split("</ol>", 1)[0]
        self.assertEqual(re.findall(r'data-log-index="([0-9]+)"', log), ["3", "2", "0"])
        self.assertIn("Log <b>3</b>", detail)

    def test_workflow_words_and_fixed_values(self) -> None:
        root = self.root / "reviews"
        bug = self.add("Check the page", item_type=list_records.ItemType.BUG)
        request = self.add("Choose the layout")
        request = the_list.update(MORTY.id, request.id, {
            "marks": frozenset({list_records.ItemMark.NEEDS_ME}),
            "needs_me_sentence": "Choose a layout."}, source=DWIGHT.name)
        question = self.answered_list_question()
        for title in ("Read the report", "Check the result"):
            item = self.add(title)
            _ = the_list.close(MORTY.id, item.id, "Complete.", source="nate")
        list_settings.write_model(list_records.folder(MORTY.id), list_settings.Model.NEW)
        text = (conf.repository_root() / "config/workflow.conf").read_text(encoding="utf-8")
        _ = conf.path("workflow").write_text(text, encoding="utf-8")
        original = list_page.render(root, include_counts=False).decode()
        self.assertIn(f'data-script-version="{list_page.WORK_VERSION}"', original)
        text = text.replace("types.bug.shown=Bug", "types.bug.shown=Defect")
        _ = conf.path("workflow").write_text(text, encoding="utf-8")
        renamed = list_page.render(root, include_counts=False).decode()
        version = renamed.split('data-script-version="', 1)[1].split('"', 1)[0]
        self.assertNotEqual(version, list_page.WORK_VERSION)
        self.assertIn('"Working": "working"', renamed.split("const stateSearchText=", 1)[1].split(";", 1)[0])
        self.assertIn('"Needs me": "needs me"', renamed.split("const markSearchText=", 1)[1].split(";", 1)[0])

        text = text.replace("states.working.shown=Working", "states.working.shown=In progress")
        text = text.replace("states.delivered.shown=Delivered", "states.delivered.shown=Ready")
        text = text.replace("states.closed.shown=Closed", "states.closed.shown=Finished")
        text = text.replace("marks.needs_me.shown=Needs me", "marks.needs_me.shown=My turn")
        _ = conf.path("workflow").write_text(text, encoding="utf-8")

        with patch.object(workflow, "read", wraps=workflow.read) as reads:
            page = list_page.render(root, include_counts=False).decode()
        reads.assert_called_once()
        row = page.split(f'data-key="{MORTY.id}/{bug.id}"', 1)[1].split("</tbody>", 1)[0]
        self.assertIn('data-state="Working"', row)
        self.assertIn('>In progress</span>', row)
        self.assertIn('aria-label="Defect" title="Defect" data-item-type="bug"', row)
        mark = page.split(f'data-key="{MORTY.id}/{request.id}"', 1)[1].split("</tbody>", 1)[0]
        self.assertIn('data-marks="[&quot;Needs me&quot;]"', mark)
        self.assertIn('>My turn</span>', mark)
        self.assertIn('data-state-note="Needs me">You: Choose a layout.</small>', mark)
        chip = page.split('id="filter-type-bug"', 1)[1].split("</button>", 1)[0]
        self.assertIn('data-filter-value="bug"', chip)
        self.assertIn('</span>Defect', chip)
        self.assertIn('"Working": "in progress"', page.split("const stateSearchText=", 1)[1].split(";", 1)[0])
        self.assertIn('"Needs me": "my turn"', page.split("const markSearchText=", 1)[1].split(";", 1)[0])
        for words, match, other in (("In progress", bug, question), ("My turn", request, bug)):
            with self.subTest(search=words):
                result = list_page.render(root, include_counts=False, query=urlencode({"q": words})).decode()
                rows = {row_match[1]: row_match[2].endswith(" hidden") for row_match in re.finditer(
                    r'<tbody data-list-item data-key="([^"]+)"([^>]*)>', result)}
                self.assertFalse(rows[f"{MORTY.id}/{match.id}"])
                self.assertTrue(rows[f"{MORTY.id}/{other.id}"])
        request_detail = self.render_sequence_detail(request)
        self.assertIn("The next step starts when all items before it are Ready.", request_detail)
        self.assertIn("<dt>My turn</dt><dd>Choose a layout.</dd>", request_detail)
        saved = list_page.action_state(MORTY.id, bug, status=change_page.DeliveryStatus(root), include_detail=True,
                                       top_priority=list_page.TopPriority.SHOWN, include_top_band=True)
        self.assertIn("The next step starts when all items before it are Ready.", saved.get("detail_html", ""))

        with patch.object(workflow, "read", wraps=workflow.read) as reads:
            detail = self.render_sequence_detail(question)
        reads.assert_called_once()
        self.assertIn('value="turn-into" data-target="Bug"><b>Defect</b>', detail)

        with patch.object(workflow, "read", wraps=workflow.read) as reads:
            closed = list_page.render_closed_rows(root).decode()
        reads.assert_called_once()
        self.assertEqual(closed.count('data-state="Closed"'), 2)
        self.assertEqual(closed.count('>Finished</span>'), 2)

    def test_turn_into_choices_and_plan_owner(self) -> None:
        root = self.root / "reviews"
        question = self.answered_list_question()
        study = self.add("Check the layout", item_type=list_records.ItemType.INVESTIGATION)
        self.assertIn("Make it a work item", self.render_sequence_detail(question))
        self.assertNotIn("Turn into", self.render_sequence_detail(study))
        list_settings.write_model(list_records.folder(MORTY.id), list_settings.Model.NEW)
        for item, expected in ((question, ["Bug", "Enhancement", "Investigation", "Proposal", "Task", "Plan"]),
                               (study, ["Plan"])):
            detail = self.render_sequence_detail(item)
            self.assertIn("Turn into ▾", detail)
            self.assertNotIn("Make it a work item", detail)
            self.assertEqual(re.findall(r'value="turn-into" data-target="(.*?)"', detail), expected)
            self.assertIn("Write the plan document first, then approve it.", detail)
        old = replace(question, state=list_records.ItemState.CLOSED, closed=NOW, closing_words="Same request as item 156.",
                      item_type=list_records.ItemType.QUESTION, native_question=list_records.NoQuestionItem.ORDINARY,
                      conversation=None)
        self.assertIn("Turn into ▾", self.render_sequence_detail(old))
        fields = self.fields(study, "turn-into", target="Plan")
        _, state = list_page.save_action(root, urlencode(fields), include_detail=True)
        assert state is not None
        self.assertEqual(state.get("item_type"), "plan")
        assert "task_assignment" in state
        self.assertEqual(state["task_assignment"]["owner"], study.producer)
        _ = list_page.save_action(root, urlencode(fields))
        plan = list_records.load(MORTY.id, study.id)
        self.assertEqual((plan.owner, plan.item_type), (study.producer, list_records.ItemType.PLAN))

    def test_delivered_study_actions_and_report_by_model(self) -> None:
        for kind, url in ((list_records.ItemType.INVESTIGATION, "https://example.org/study"),
                          (list_records.ItemType.PROPOSAL, "/tmp/study  notes.md")):
            item = self.add("Study the page", item_type=kind)
            report = list_records.ListReport(list_records.ReportKind(kind.value), "investigation/L1", "Study the page")
            facts = the_list.DeliveryFacts("Read the report", "Studio", url)
            delivered = replace(the_list.deliver(MORTY.id, item.id, facts, source="morty").item, report=report)
            for model in list_settings.Model:
                with self.subTest(model=model, kind=kind):
                    list_settings.write_model(list_records.folder(MORTY.id), model)
                    detail = self.render_sequence_detail(delivered)
                    actions = detail.split('<div class="list-actions">', 1)[1].split('<div class="list-parking-actions">', 1)[0]
                    buttons = re.findall(r'>(Turn into [^<]+|Close item)</button>', actions)
                    if model is list_settings.Model.OLD:
                        self.assertEqual(buttons, ["Close item"])
                        self.assertIn('value="works"', detail)
                        self.assertIn('value="not works"', detail)
                        self.assertIn('<span>Proof</span>', detail)
                    else:
                        self.assertEqual(buttons, ["Close item"])
                        self.assertEqual(re.findall(r'role="menuitem" name="action" value="turn-into" data-target="(.*?)"', detail),
                                         ["Bug", "Enhancement", "Plan"])
                        self.assertNotIn("data-task-choice", detail)
                        self.assertNotIn('value="works"', detail)
                        self.assertNotIn('value="not works"', detail)
                        self.assertNotIn('<span>Proof</span>', detail)
                        if url.startswith("/"):
                            self.assertIn(f'<span>Report</span><span>{url}</span>', detail)
                            self.assertNotIn('file:///tmp/study', detail)
                        else:
                            self.assertIn(f'<span>Report</span><span><a class="item-url" href="{url}"', detail)

    def test_browser_study_menu_keeps_the_draft_after_a_failed_save(self) -> None:
        item = self.add("Study the page", list_records.ItemState.DELIVERED, item_type=list_records.ItemType.INVESTIGATION)
        list_settings.write_model(list_records.folder(MORTY.id), list_settings.Model.NEW)
        self.browser_action_sequence("""
 form.elements.words.value='Keep this draft';
 for(const target of ['Bug','Enhancement','Plan']){
  form.querySelector('[data-work-item-toggle]').click();
  form.querySelector('[data-work-item-menu] [data-target="'+target+'"]').click();
  const request=requests.at(-1);
  check(request.get('action')==='turn-into' && request.get('target')===target && request.get('request'),target);
  finishPost({reason:'Cannot save '+target});
  await flush();await finishRowMotion();
  check(form.querySelector('[data-send-status]').textContent.includes('Cannot save '+target),'failure '+target);
  check(form.elements.words.value==='Keep this draft','draft '+target);
 }
""", add_item=False, open_number=item.number)

    def test_browser_each_action_leaves_the_list_at_the_press(self) -> None:
        states, types, marks = list_records.ItemState, list_records.ItemType, list_records.ItemMark
        list_settings.write_model(list_records.folder(MORTY.id), list_settings.Model.NEW)
        other = self.add("Read the other item")
        question = self.answered_list_question()
        report = self.add("Check the menu", states.DELIVERED, item_type=types.BUG)
        paused = self.add("Resume the work", marks=frozenset({marks.PAUSED}))
        request = self.add("Choose the width", marks=frozenset({marks.NEEDS_ME}))
        start = list_records.ScheduledRun(datetime(2099, 11, 27, 21, tzinfo=UTC), "Check the time.")
        later = the_list.add(MORTY.id, "Check the time", owner=OWNER.id, source="nate",
                             changes={"state": states.SCHEDULED, "schedule": start})
        bug = the_list.add(MORTY.id, "Fix the view", owner=OWNER.id, source="nate",
                           changes={"item_type": types.BUG, "state": states.NEW}, mockup=list_design.MockupChoice.FIRST)
        actions = [
            ("tell", "", request, "needs-me", "Use the wide layout."),
            ("turn-into", "Task", question, "answered", ""),
            ("turn-into", "Bug", question, "answered", ""),
            ("work-on-now", "", bug, "new", ""),
            ("add-to-queue", "", bug, "new", ""),
            ("unpause", "", paused, "paused", ""),
            ("schedule", "", later, "scheduled", ""),
            ("unschedule", "", later, "scheduled", ""),
            ("start-now", "", later, "scheduled", ""),
            ("works", "", report, "delivered", ""),
        ]
        cases = json.dumps([(action, target, item.number, chip, words) for action, target, item, chip, words in actions])
        self.browser_action_sequence("const cases=" + cases + r""";
 const numbered=number=>document.querySelector('[data-list-item][data-number="'+number+'"]');
 const count=chip=>Number(document.querySelector('#filter-show-'+chip).dataset.filterCount);
 const status=()=>document.querySelector('[data-hidden-action-status]').textContent;
 const open=async item=>{
  if(!recordIsOpen(item)) item.querySelector('.list-toggle').click();
  await waitForAction(()=>recordDetails(item).querySelector('[data-feedback-form]'));
  return recordDetails(item).querySelector('[data-feedback-form]');
 };
 // Without Undo, a schedule change and Works also wait for the save.
 row.closest('[data-list]').dataset.undoEnabled='false';
 for(const [action,target,number,chip,words] of cases){
  const item=numbered(number),name=action+' '+target;
  show(chip);
  const box=await open(item),before=count(chip),posts=requests.length;
  if(words){
   box.elements.words.value=words;
   box.elements.words.dispatchEvent(new Event('input',{bubbles:true}));
  }
  const value={schedule:'park',unschedule:'unpark'}[action] ?? action;
  const button=box.querySelector(target ? '[data-target="'+target+'"]' : '[value="'+value+'"]');
  box.requestSubmit(button);
  check(requests.length===posts+1 && requests.at(-1).get('action')===action,name+' starts one save.');
  check(item.hidden,name+' leaves the list at the press.');
  check(count(chip)===before-1,name+' changes the count at the press.');
  dispatchEvent(new MessageEvent('message',{source:parent,origin:location.origin,data:'console-shown'}));
  show('all');
  await open(row);
  check(item.hidden && count(chip)===before-1,name+' stays away during the save.');
  const reason='Cannot save '+name;
  finishPost({reason});
  await waitForAction(()=>!item.hidden && !box.dataset.sending);
  check(status().includes('Item '+number+': '+reason),name+' shows the reason with a different item open: '+status());
  check(count(chip)===before,name+' returns the count.');
  show(chip);
  const back=await open(item);
  check(!item.hidden && back.textContent.includes(reason),name+' returns the item with the reason.');
  check(back.elements.words.value===words,name+' keeps the words.');
 }
 const [,,number]=cases.find(([action])=>action==='unpause'),item=numbered(number);
 show('paused');
 submit('unpause',await open(item));
 show('all');
 await open(row);
 finishPost({status:200,applied:false,reason:'The item is not paused.'});
 await waitForAction(()=>!item.hidden);
 check(status().includes('Item '+number+': The item is not paused.'),'An action that did not apply shows its reason: '+status());
""", add_item=False, open_number=other.number, reduced_motion=True)

    def test_browser_action_keeps_the_item_for_its_other_work(self) -> None:
        list_settings.write_model(list_records.folder(MORTY.id), list_settings.Model.NEW)
        paused = self.add("Resume the work", marks=frozenset({list_records.ItemMark.PAUSED}))
        _ = the_list.ask_question(MORTY.id, paused.id, OWNER, "Which width?", waits=True, request="width")
        self.browser_action_sequence(r"""
 check(row.dataset.workQuestion==='true','The item has an open question.');
 const count=chip=>document.querySelector('#filter-show-'+chip).dataset.filterCount;
 const words=form.elements.words;
 const fail=async()=>{
  finishPost({reason:'Disk full.'});
  await waitForAction(()=>!form.dataset.sending);
 };
 for(const [filter,stays] of [['question',true],['paused',false]]){
  show(filter);
  if(!recordIsOpen(row)) row.querySelector('.list-toggle').click();
  submit('unpause');
  check(row.hidden!==stays,'Unpause in '+filter+': the question '+(stays ? 'keeps' : 'does not keep')+' the item.');
  await fail();
  check(!row.hidden && count(filter)==='1','The failed Unpause returns the item in '+filter+'.');
 }
 show('question');
 if(!recordIsOpen(row)) row.querySelector('.list-toggle').click();
 row.dataset.needsMe='true';row.dataset.replyChip='needs-me';
 words.value='Use the wide layout.';
 words.dispatchEvent(new Event('input',{bubbles:true}));
 submit('tell');
 check(!row.hidden && count('question')==='1' && row.dataset.replyChip==='answering' && !words.getClientRects().length,
  'A Tell keeps the item for its question and shows Answering.');
 await fail();
 check(row.dataset.replyChip!=='answering' && words.value==='Use the wide layout.' && words.getClientRects().length,
  'The failed Tell returns the words.');
""", add_item=False, open_number=paused.number, reduced_motion=True)
        bug = self.add("Fix the view", list_records.ItemState.NEW, item_type=list_records.ItemType.BUG)
        self.browser_action_sequence(r"""
 form.elements.words.value='Keep this draft';
 form.elements.words.dispatchEvent(new Event('input',{bubbles:true}));
 show('new');
 submit('work-on-now');
 check(!row.hidden && row.getClientRects().length && form.elements.words.value==='Keep this draft',
  'The item stays for the words that are not sent.');
 finishPost({reason:'Disk full.'});
 await waitForAction(()=>!form.dataset.sending);
""", add_item=False, open_number=bug.number, reduced_motion=True)

    def test_browser_mockup_choice_keeps_the_item_in_new(self) -> None:
        list_settings.write_model(list_records.folder(MORTY.id), list_settings.Model.NEW)
        bug = the_list.add(MORTY.id, "Fix the view", owner=OWNER.id, source="nate", mockup=list_design.MockupChoice.FIRST,
                           changes={"item_type": list_records.ItemType.BUG, "state": list_records.ItemState.NEW})
        self.browser_action_sequence(r"""
 const count=()=>document.querySelector('#filter-show-new').dataset.filterCount;
 show('new');
 const chip=form.querySelector('[value="choose-mockup"]:not([aria-pressed="true"])');
 form.requestSubmit(chip);
 check(requests.at(-1).get('action')==='choose-mockup' && chip.getAttribute('aria-pressed')==='true','The press shows the choice.');
 check(!row.hidden && row.getClientRects().length && count()==='1','The item and its count stay in New.');
 finishPost({reason:'Disk full.'});
 await waitForAction(()=>!form.dataset.sending);
 check(chip.getAttribute('aria-pressed')==='false' && row.textContent.includes('Disk full.'),'A failure returns the earlier choice.');
""", add_item=False, open_number=bug.number, reduced_motion=True)

    def test_browser_task_shows_working_when_the_item_stays(self) -> None:
        list_settings.write_model(list_records.folder(MORTY.id), list_settings.Model.NEW)
        question = self.answered_list_question()
        self.browser_action_sequence(r"""
 const pill=()=>row.querySelector('[data-label="State"] .list-state').textContent;
 const before=[row.dataset.state,pill()];
 form.elements.words.value='Keep this draft';
 form.elements.words.dispatchEvent(new Event('input',{bubbles:true}));
 form.requestSubmit(form.querySelector('[data-target="Task"]'));
 check(!row.hidden && row.dataset.state==='Working' && pill()!==before[1],'The item stays and shows Working: '+pill());
 finishPost({reason:'Disk full.'});
 await waitForAction(()=>!form.dataset.sending);
 check(row.dataset.state===before[0] && pill()===before[1],'A failure returns the earlier state: '+pill());
""", add_item=False, open_number=question.number, reduced_motion=True)

    def test_browser_tell_undo_during_the_save_returns_the_item(self) -> None:
        item = self.add("Choose the width", marks=frozenset({list_records.ItemMark.NEEDS_ME}))
        self.browser_action_sequence(r"""
 const count=()=>document.querySelector('#filter-show-needs-me').dataset.filterCount;
 const listFetch=window.fetch;
 let hold,undos=0;
 window.fetch=async(path,options={})=>{
  if(String(path).endsWith('/undo')){undos++;return Response.json({outcome:'undone'});}
  if(options.method==='POST' && !hold) return new Promise(resolve=>{hold=()=>resolve(
   Response.json({hold:'a'.repeat(24),seconds:30},{status:202,headers:{'X-Send-Hold':'held'}}));});
  return listFetch(path,options);
 };
 const words=form.elements.words;
 words.value='Use the wide layout.';words.dispatchEvent(new Event('input',{bubbles:true}));
 show('needs-me');
 form.requestSubmit(form.querySelector('[value="tell"]'));
 check(row.hidden && count()==='0','Tell leaves the list before the server holds it.');
 hold();
 const undo=()=>top.document.querySelector('[data-send-undo] button');
 await waitForAction(undo);
 check(row.hidden && count()==='0','Tell stays away during Undo.');
 undo().click();
 await waitForAction(()=>!row.hidden && !form.dataset.sending);
 check(undos===1 && count()==='1' && words.value==='Use the wide layout.','Undo returns the item, its count and its words.');
""", add_item=False, open_number=item.number, reduced_motion=True)

    def test_browser_refused_answer_does_not_hold_the_next_answer(self) -> None:
        self.browser_two_question_sequence(r"""
 show('question');
 answer('W1')({status:200,applied:false,words_saved:true,reason:'The question was withdrawn.',item_state:'Working',unread:'false',work_question:'true'});
 await waitForAction(()=>reply('W1')?.textContent.includes('The question was withdrawn.'));
 answer('W2');
 check(row.hidden,'The item leaves after the answer to its last open question.');
 finishPost({reason:'Disk full.'});
 await waitForAction(()=>!row.hidden);
 // All keeps the item, so the refused box takes a second answer while the other answer waits.
 const count=()=>document.querySelector('#filter-show-question').dataset.filterCount;
 show('all');
 const failLast=answer('W2');
 answer('W1')({status:200,applied:false,words_saved:true,reason:'The answer came late.',item_state:'Working',unread:'false',work_question:'true'});
 await waitForAction(()=>reply('W1')?.textContent.includes('The answer came late.'));
 const failAgain=answer('W1');
 check(count()==='0','The second answer in the refused box takes the item out of the count.');
 failAgain({reason:'Disk full.'});
 await waitForAction(()=>reply('W1').textContent.includes('Disk full.'));
 check(count()==='1','The failed second answer returns the question to the count: '+count());
 failLast({reason:'Disk full.'});
""")

    def test_queued_task_shows_the_wait_without_a_blocked_mark(self) -> None:
        list_settings.write_model(list_records.folder(MORTY.id), list_settings.Model.NEW)
        first = self.add("Read the page")
        link = list_records.ItemDependency(first.number, the_list.AFTER_CONDITION)
        task = the_list.add(MORTY.id, "Send the result", owner=OWNER.id, source="nate",
                            changes={"item_type": list_records.ItemType.TASK, "blocked_by": (link,)})
        with patch.object(list_settings, "read_model", wraps=list_settings.read_model) as reads:
            studio = list_page.render(self.root / "reviews", include_counts=False).decode()
        self.assertIn(first.title, studio)
        self.assertIn(task.title, studio)
        reads.assert_called_once_with(list_records.folder(MORTY.id))
        page = self.render_card_fixture(self.root / "reviews", include_counts=False).decode()
        row = page.split(f'data-key="{MORTY.id}/{task.id}"', 1)[1].split("</tbody>", 1)[0]
        self.assertIn('data-state="Queued"', row)
        summary = row.split("</tr>", 1)[0]
        self.assertIn(f'<small data-list-readiness>After item {first.number}</small>', summary)
        self.assertNotIn("Waits for item", summary)
        self.assertNotIn('Blocked', row)

    def test_after_line_in_the_row_and_sequence(self) -> None:
        state, bug = list_records.ItemState, list_records.ItemType.BUG
        first = self.add("Read the draft", number=371)
        second = self.add("Check the draft", number=372)
        both = self.add("Publish both changes", state.QUEUED, number=374, item_type=bug)
        one = self.add("Check memory use", state.QUEUED, number=422, item_type=bug)
        limit = self.add("Set the limit", number=531)
        held = self.add("Get approval", state.QUEUED, item_type=bug)
        active = self.add("Read the notes", item_type=bug)
        new = self.add("Send the notes", state.NEW, item_type=bug)
        delayed = self.add("Check the result", state.QUEUED, item_type=bug)
        plan = replace(self.add("Publish the notes", state.QUEUED, item_type=bug), item_type=list_records.ItemType.PLAN)
        member = self.add("Check the title", state.DELIVERED, item_type=bug)
        follower = self.add("Check the release", state.QUEUED, item_type=bug, marks=frozenset({list_records.ItemMark.BLOCKED}))
        store = list_records.item_store(MORTY.id)
        with store.locked():
            the_list.save_item(store, plan)
            the_list.save_item(store, replace(member, part_of=plan.number))
            for item, targets in ((both, (first, second)), (one, (limit,)), (held, (first,)),
                                  (active, (first,)), (new, (first,)), (delayed, (first,)), (follower, (plan,))):
                links = tuple(list_records.ItemDependency(target.number, the_list.AFTER_CONDITION) for target in targets)
                the_list.save_item(store, replace(item, blocked_by=links, start_delay_hours=72 if item is delayed else 0))
        _ = the_list.wait_after(MORTY.id, held.id, (), "Wait for approval.", source="runner")
        for model in list_settings.Model:
            list_settings.write_model(store.folder(), model)
            page = list_page.render(self.root / "reviews", include_counts=False).decode()
            current = model is list_settings.Model.NEW
            sequence = sequence_section(self.render_sequence_detail(first))
            for item, pill, line in (
                (one, "Queued", "After item 531" if current else ""),
                (both, "Queued", "After items 371 and 372" if current else ""),
                (held, "Blocked", "After item 371" if current else "Waits for item 371"),
                (follower, "Blocked", "" if current else f"Waits for item {plan.number}"),
                (active, "Working", ""),
                (new, "New", "After item 371" if current else ""),
                (delayed, "Queued", "Starts 3 days after item 371 is complete" if current else ""),
            ):
                with self.subTest(model=model, item=item.number):
                    row = page.split(f'data-key="{MORTY.id}/{item.id}"', 1)[1].split("</tr>", 1)[0]
                    cell = row.split('data-label="State">', 1)[1].split("</td>", 1)[0]
                    self.assertIn(f">{pill}</span>", cell)
                    self.assertEqual(re.sub(r"<[^>]+>", "", cell), pill + line)
                    group = sequence
                    if item is one or item is follower:
                        group = sequence_section(self.render_sequence_detail(limit if item is one else plan))
                    box = group.find(f".//ol[@class='sequence-line']/li/ol/li[@data-sequence-number='{item.number}']")
                    assert box is not None
                    self.assertEqual(box.findtext("div/span[@class='sequence-state']/span"), pill)
                    self.assertEqual(box.findtext("div[@class='sequence-start']/small", ""),
                                     "Starts 3 days after item 371 is complete" if item is delayed else line)

    def test_rank_and_readiness_in_the_list_and_linked_rows(self) -> None:
        root = self.root / "reviews"
        folder = list_records.folder(MORTY.id)
        state = list_records.ItemState
        mark = list_records.ItemMark
        before = self.add("Check the release")
        link = (list_records.ItemDependency(before.number, the_list.AFTER_CONDITION),)
        ready = self.add("Publish the notes", state.QUEUED)
        later = self.add("Read the notes", state.QUEUED)
        after = self.add("Send the result", state.QUEUED)
        paused = self.add("Check the report", state.QUEUED, marks=frozenset({mark.PAUSED}))
        blocked = self.add("Write the report", state.QUEUED)
        unowned = self.add("Find an owner", state.QUEUED)
        delayed = self.add("Review the release", state.QUEUED)
        plan = self.add("Prepare the release", state.QUEUED)
        other = self.add("Check the build", state.QUEUED, owner=OTHER.id)
        closed = self.add("Finish the review")
        _ = the_list.close(MORTY.id, closed.id, "The review is complete.", source="nate")
        mixed = self.add("Review both changes", state.QUEUED)
        question = self.add("Which build?", state.QUEUED, item_type=list_records.ItemType.QUESTION)
        imported = self.add("Check the archive")
        imported = the_list.close(MORTY.id, imported.id, "The archive is complete.", source="nate")
        follower = self.add("Read the archive", state.QUEUED)
        both = self.add("Check both items", state.QUEUED)
        timed = self.add("Check both items later", state.QUEUED)
        member = self.add("Deliver the release", state.DELIVERED)
        finished = self.add("Check the completed Plan", state.QUEUED)
        waited = self.add("Read the archive later", state.QUEUED)
        pair = (*link, list_records.ItemDependency(ready.number, the_list.AFTER_CONDITION))
        store = list_records.item_store(MORTY.id)
        due = NOW + timedelta(hours=1)
        with store.locked():
            for item in (
                replace(both, blocked_by=pair),
                replace(timed, blocked_by=pair, not_before=due),
                replace(member, part_of=plan.number),
                replace(finished, blocked_by=(list_records.ItemDependency(plan.number, the_list.AFTER_CONDITION),)),
                replace(later, not_before=due),
                replace(after, blocked_by=link),
                replace(blocked, marks=frozenset({mark.BLOCKED}), blocked_by=link, not_before=due),
                replace(unowned, owner=list_records.UnassignedOwner.NOT_RECORDED),
                replace(delayed, blocked_by=link, start_delay_hours=2),
                replace(mixed, blocked_by=(*link, list_records.ItemDependency(ready.number, "Review")),
                        start_delay_hours=2),
                replace(imported, unread_since=list_records.NoTimestamp.UNSET,
                        log=(replace(imported.log[0], source=the_list.CLOSED_IMPORT_SOURCE), *imported.log[1:])),
                replace(follower, blocked_by=(list_records.ItemDependency(imported.number, the_list.AFTER_CONDITION),)),
                replace(waited, blocked_by=(list_records.ItemDependency(imported.number, the_list.AFTER_CONDITION),),
                        start_delay_hours=2),
                replace(plan, item_type=list_records.ItemType.PLAN),
            ):
                the_list.save_item(store, item)
            the_list.index_closed_imports(MORTY.id, [imported.id])
        with queue_order.locked(OWNER.id):
            queue_order.write(OWNER.id, (later.id, ready.id))

        def row(page: str, item: list_records.ListItem) -> str:
            return page.split(f'data-number="{item.number}"', 1)[1].split("</tbody>", 1)[0]

        def rank_text(body: str) -> str:
            return body.split('data-label="Rank">', 1)[1].split("</td>", 1)[0]

        old = without_scripts(list_page.render(root, include_counts=False).decode())
        self.assertNotIn(">Rank<", old)
        self.assertNotIn('data-label="Rank"', old)
        self.assertNotIn(">Ready<", old)
        self.assertIn('colspan="7"', row(old, ready))
        self.assertEqual(re.findall(r'data-label="([^"]+)"', row(old, ready).split("</tr>", 1)[0]),
                         ["#", "Owner", "Producer", "ETA", "Item", "State", "Next step"])
        list_settings.write_model(folder, list_settings.Model.NEW)
        cases = (
            (ready, "2", "Ready"), (other, "1", "Ready"), (later, "1", "Not before 14:00 EST"),
            (after, "3", f"After item {before.number}"), (paused, "4", ""),
            (blocked, "5", f"After item {before.number}, Not before 14:00 EST"),
            (unowned, "", "No owner"), (delayed, "6", ""), (mixed, "7", f"After item {ready.number}"),
            (question, "", "Ready"), (follower, "8", "Ready"), (plan, "", ""), (before, "", ""), (closed, "", ""),
            (both, "9", f"After items {before.number} and {ready.number}"),
            (timed, "10", f"After items {before.number} and {ready.number}, Not before 14:00 EST"),
            (finished, "11", "Ready"), (waited, "12", "Ready"),
        )
        closed_rows = list_page.render_closed_rows(root).decode()
        _ = self.enterContext(patch.object(settings_page, "studio_shows_closed", return_value=False))
        query = f"show=working&item={MORTY.id}/{ready.id}&reveal=1"
        for source in (list_page.StudioRows.RECORDS, list_page.StudioRows.PUBLISHED):
            page = without_scripts(list_page.render(root, include_counts=False, rows_from=source, query=query).decode())
            self.assertIn(f'data-number="{ready.number}"', page.split('<section data-linked-item', 1)[1])
            if source is list_page.StudioRows.PUBLISHED:
                self.assertNotIn(f'data-number="{imported.number}"', page)
            headers = [match[1] for match in re.finditer(r'<thead>(.*?)</thead>', page, re.S)]
            self.assertEqual(len(headers), 2)
            for header in headers:
                self.assertIn("OwnerRankProducer", re.sub(r"<[^>]+>", "", header))
            for item, rank, reason in cases:
                with self.subTest(source=source, item=item.title):
                    body = row(closed_rows if item is closed else page, item)
                    self.assertIn('colspan="8"', body)
                    cells = body.split("</tr>", 1)[0]
                    self.assertEqual(re.findall(r'data-label="([^"]+)"', cells),
                                     ["#", "Owner", "Rank", "Producer", "ETA", "Item", "State", "Next step"])
                    self.assertEqual(rank_text(cells), rank)
                    status = cells.split('data-label="State"', 1)[1].split("</td>", 1)[0]
                    self.assertEqual(re.findall(r'data-list-readiness[^>]*>([^<]*)<', status), [reason] if reason else [])
                    self.assertNotIn("Waits for item", status)
                    if item is delayed or item is mixed:
                        self.assertIn(f"Starts 2 hours after item {before.number} is complete", status)
                        self.assertNotIn(f"After item {before.number}", status)
                    if item is delayed:
                        self.assertNotIn("After item", status)
                    if item is waited:
                        self.assertNotIn("Starts 2 hours", status)

        def version(body: str) -> str:
            return body.split('data-list-card-version="', 1)[1].split('"', 1)[0]

        def published() -> str:
            return list_page.render(root, include_counts=False, rows_from=list_page.StudioRows.PUBLISHED, query=query).decode()

        with patch("time.time", return_value=due.timestamp()):
            released = row(published(), later)
        self.assertIn(">Ready<", released)
        self.assertEqual(rank_text(released), "1")
        self.assertNotEqual(version(row(page, later)), version(released))
        with queue_order.locked(OWNER.id):
            queue_order.write(OWNER.id, (ready.id, later.id))
        moved = row(published(), ready)
        self.assertEqual(rank_text(moved), "1")
        self.assertNotEqual(version(row(page, ready)), version(moved))
        _ = queue_order.path(OWNER.id).write_text("{}")
        damaged = list_page.render(root, include_counts=False).decode()
        for item, expected in ((ready, ""), (later, ""), (other, "1")):
            self.assertEqual(rank_text(row(damaged, item)), expected)
        self.assertIn("Not before 14:00 EST", row(damaged, later))

    def test_scheduled_type_filter_and_start_now(self) -> None:
        root = self.root / "reviews"
        _ = self.add("Working task")
        self.assertNotIn('id="filter-type-scheduled"', self.render_card_fixture(root, include_counts=False).decode())
        list_settings.write_model(list_records.folder(MORTY.id), list_settings.Model.NEW)
        item = the_list.add(MORTY.id, "Check the page", owner=OWNER.id, source="nate",
                            changes={"item_type": list_records.ItemType.SCHEDULED, "state": list_records.ItemState.SCHEDULED,
                                     "schedule": list_records.ScheduledRun(NOW + timedelta(days=1), "Check the page")})
        page = self.render_card_fixture(root, include_counts=False, query="type=scheduled").decode()
        self.assertRegex(page, r'id="filter-type-scheduled" data-filter-value="scheduled" aria-pressed="true" data-filter-count="1"')
        self.assertIn('role="img" aria-label="Scheduled"', page)
        self.assertIn(list_page.CLOCK_ICON, page.split('aria-label="Scheduled"', 1)[1].split('</span>', 1)[0])
        detail = self.render_sequence_detail(item)
        self.assertIn('value="start-now">Start now', detail)
        self.assertIn('value="remove">Close item', detail)
        self.assertNotRegex(detail, r'value="(work-on-now|add-to-queue|choose-mockup)"')

    def test_working_repeat_close_scope(self) -> None:
        run = list_records.ScheduledRun(NOW, "Check the page")
        series = list_records.ScheduledSeries(run, repeat_rule.parse("FREQ=DAILY;COUNT=3"), 730).finish_runs((1,))
        item = self.add("Check the page")
        working = replace(item, schedule=series)
        for model in list_settings.Model:
            list_settings.write_model(list_records.folder(MORTY.id), model)
            detail = self.render_sequence_detail(working)
            self.assertEqual('data-rule="FREQ=DAILY;COUNT=3"' in detail, model is list_settings.Model.NEW)
            self.assertIn('value="remove">Close item', detail)

    def test_turn_conversation_into_work(self) -> None:
        root = self.root / "reviews"
        store = list_records.item_store(MORTY.id)
        list_settings.write_model(store.folder(), list_settings.Model.NEW)
        first = list_exchange.Message("first", list_exchange.Nate.USER, "Which size?", NOW, recipient=OWNER.id)
        reply = list_exchange.Message("second", OWNER.id, "Use 800 pixels.", NOW, reply_to=first.id,
                                      action=list_exchange.ConversationAction.REPLY)
        conversation = list_exchange.Conversation(list_exchange.ConversationOrigin.FROM_NATE, first.id,
                                                  list_exchange.ConversationTurn.NATE, (first, reply))
        for state in (list_records.ItemState.SCHEDULED, list_records.ItemState.QUEUED, list_records.ItemState.WORKING):
            with self.subTest(state=state):
                changes: the_list.ItemChanges = {"state": state, "item_type": list_records.ItemType.QUESTION}
                if state is list_records.ItemState.SCHEDULED:
                    changes["schedule"] = list_records.ScheduledRun(NOW + timedelta(days=1), "Check the size.")
                item = the_list.add(MORTY.id, first.words, owner=OWNER.id, source="nate", changes=changes)
                with store.locked():
                    the_list.save_item(store, replace(item, conversation=conversation))
                item = list_records.load(MORTY.id, item.id)
                detail = self.render_sequence_detail(item)
                if state is list_records.ItemState.SCHEDULED:
                    self.assertNotIn("Turn into", detail)
                    with self.assertRaisesRegex(list_records.ListError, "Scheduled"):
                        _ = the_list.turn_into(MORTY.id, item.id, list_records.ItemType.BUG, "scheduled")
                    continue
                self.assertIn("Turn into", detail)
                if state is list_records.ItemState.QUEUED:
                    with queue_order.locked(OWNER.id):
                        queue_order.write(OWNER.id, (item.id,))
                    fields = self.fields(item, "turn-into", target="Task", assignee_id=DWIGHT.id)
                    delivery = list_page.submit(root, urlencode(fields))
                    self.assertNotIn(item.id, queue_order.read(OWNER.id))
                    with queue_order.locked(OWNER.id):
                        queue_order.write(OWNER.id, (item.id,))
                    _ = list_page.submit(root, urlencode(fields))
                    self.assertNotIn(item.id, queue_order.read(OWNER.id))
                    with patch.object(change_page, "send_to_staff") as sent:
                        _ = list_page.deliver_with_outcome(delivery)
                    self.assertCountEqual([call.args[0] for call in sent.call_args_list], [DWIGHT.id, OWNER.id])
                    continue
                fields = self.fields(item, "turn-into", target="Bug")
                _ = the_list.ask_question(MORTY.id, item.id, OWNER, "What height?", waits=False, request="height")
                _, result = list_page.save_action(root, urlencode(fields), include_detail=True)
                assert result is not None
                self.assertEqual(result["unread"], "true")
                self.assertEqual((result["item_state"], result.get("conversation_chip")), ("New", ""))
                changed = list_records.load(MORTY.id, item.id)
                assert changed.conversation is not None
                self.assertEqual(changed.conversation.messages, conversation.messages)
                ask = self.fields(changed, "question", words="How tall is the window?")
                _ = list_page.submit(root, urlencode(ask))
                follow = list_records.load(MORTY.id, item.id)
                self.assertIs(list_page.conversation_membership(follow), list_exchange.ConversationMembership.WAITING)

    def test_browser_turn_into_sends_the_target_and_task_assignee(self) -> None:
        list_settings.write_model(list_records.folder(MORTY.id), list_settings.Model.NEW)
        _ = self.answered_list_question()
        with self.studio_review_server() as origin:
            self.open_studio_review_fixture(origin, "#show=all")
            self.studio_review_check("""
 const item=row(1),detail=await openRow(item);
 const fetchOriginal=window.fetch;
 const requests=[];
 window.fetch=(path,options)=>{
  if(new URLSearchParams(options?.body).get('action')!=='turn-into') return fetchOriginal(path,options);
  requests.push(new URLSearchParams(options.body));
  const reason='Cannot convert to '+requests.at(-1).get('target');
  return Promise.resolve(new Response(JSON.stringify({reason}),{status:400}));
 };
 for(const target of ['Bug','Enhancement','Investigation','Proposal','Task','Plan']){
  detail.querySelector('[data-work-item-toggle]').click();
  if(target==='Task') detail.querySelector('[data-task-choice]').click();
  const button=detail.querySelector('[data-target="'+target+'"]');
  if(!button) throw new Error('Missing choice '+target);
  button.click();
  const data=requests.at(-1);
  check(data.get('target')===target,'target '+target);
  check(data.get('assignee_id')===(target==='Task'?item.dataset.owner:null),'assignment '+target);
  await until(()=>detail.querySelector('[data-send-status]').textContent.includes('Cannot convert to '+target));
  await until(()=>!detail.querySelector('[data-work-item-toggle]').disabled);
 }
""")

    def test_local_ids_stay_in_agent_messages_and_leave_the_page(self) -> None:
        list_settings.write_model(list_records.folder(MORTY.id), list_settings.Model.NEW)
        item = self.add("Check the chart")
        subject = list_records.FoundWork("Fix the chart", "Check Q1.", "All jobs show.", list_records.ItemType.BUG,
                                         list_records.FoundWorkAnswer.QUEUE, "The chart must include each job.")
        question = the_list.found_work(MORTY.id, item.id, OWNER, subject, request="chart")
        saved = the_list.answer_question(MORTY.id, item.id, question.question_id,
                                         list_records.FoundWorkAnswer.QUEUE, "", "answer")
        notice = the_list.feedback_requests(saved)["answer"]
        self.assertIn(f"{item.id} W1: Check Q1.", notice.words)
        preview = list_page.list_words_preview(MORTY.id, notice, staff.snapshot(), saved)
        self.assertTrue(preview["words"].startswith(f"{item.id}: Check Q1.\n"))
        self.assertNotIn(f"{item.id} W1:", self.render_sequence_detail(saved))
        status = saved.agent_questions[0].status
        assert isinstance(status, list_records.AgentQuestionAnswer)
        child = list_records.load(MORTY.id, f"L{status.number}")
        receipt = list_records.ItemChange(NOW, "Marked read: Q12", "nate", extra_keys=(("change", "sdlc/C1"),))
        detail = self.render_sequence_detail(replace(child, log=(*child.log, receipt)))
        self.assertIn("<div>Marked read <small>", detail)
        self.assertNotIn("Marked read: Q12", detail)
        self.assertNotIn(f"Found work on {item.id} W1", detail)
        self.assertIn(f"Found work on {item.id}.", detail)
        no = list_records.PageFeedback("no", "nate pressed No on the Go request A2 of L42 (Chart): Check W1.",
                                       action="go-no")
        picture = list_records.PageFeedback("image", "L5/Q2\nPicture failed.", action="action-words")
        personal = list_records.PageFeedback("tell", "L42 W1: I checked Q1.", action="tell")
        for value, shown in (
            (no, "nate pressed No on the Go request of L42 (Chart): Check W1."),
            (picture, "L5\nPicture failed."),
            (personal, personal.words),
            ("Found work on L42 W1", "Found work on L42"),
            ("Found work on L42 W1 in Q1.", "Found work on L42 W1 in Q1."),
            ("Marked read: Q1", "Marked read"),
            ("Marked read: great", "Marked read: great"),
            ("Marked read: Q1 is correct", "Marked read: Q1 is correct"),
        ):
            with self.subTest(value=value):
                self.assertEqual(list_page.shown_list_text(value), shown)

    def test_question_back_keeps_the_question_and_wait_until_the_answer(self) -> None:
        root = self.root / "reviews"
        folder = list_records.folder(MORTY.id)
        list_settings.write_model(folder, list_settings.Model.NEW)
        item = self.add("Check the view")
        question = the_list.ask_question(MORTY.id, item.id, OWNER, "Which view?", waits=True, request="view")
        saved = list_records.load(MORTY.id, item.id)
        detail = self.render_sequence_detail(saved)
        self.assertIn("The work waits for your answer.", detail)
        self.assertIn(" asked · Which view?", detail)
        self.assertIn("Ask question back", detail)
        form = detail.split('data-agent-reply="W1"', 1)[1].split('</form>', 1)[0]
        self.assertIn('aria-label="Your words"', form)
        fields = {match[1]: html.unescape(match[2]) for match in
                  re.finditer(r'<input type="hidden" name="([^"]+)" value="([^"]*)">', form)}
        fields.update(action="question", words="Which views are available?")
        _ = list_page.save_action(root, urlencode(fields))
        asked = list_records.load(MORTY.id, item.id)
        self.assertEqual(asked.agent_questions, (question,))
        self.assertIn(list_records.ItemMark.WAITING_ON_QUESTION, asked.marks)
        self.assertEqual(asked.questions[-1].recipient_id(MORTY.id), OWNER.id)
        answer = self.fields(asked, "answer-question", question_id=question.question_id, answer="words", words="Use the wide view.")
        delivery, state = list_page.save_action(root, urlencode(answer), include_detail=True)
        self.assertIsInstance(delivery, list_page.ListFeedbackDelivery)
        with (patch.object(change_page, "send_to_staff", side_effect=OSError("offline")),
              patch.object(change_page, "alert_delivery_failures", return_value=True)):
            self.assertIsInstance(list_page.deliver_with_outcome(delivery), change_page.FailedDelivery)
        retry = list_page.action_words_request(root, {key: [value] for key, value in answer.items()})
        with patch.object(change_page, "send_to_staff") as sent:
            self.assertIsInstance(list_page.deliver_with_outcome(retry, retry_words=True), change_page.DeliveryConfirmed)
        sent.assert_called_once()
        self.assertEqual(sent.call_args.args[0], OWNER.id)
        self.assertIn("Use the wide view.", cast(str, sent.call_args.args[2]))
        assert state is not None
        self.assertNotIn('data-agent-reply=', state.get("detail_html", ""))
        self.assertIn("You answered · Use the wide view.", state.get("detail_html", ""))
        self.assertNotIn("Waiting on question", state.get("item_marks", ""))
        list_settings.write_model(folder, list_settings.Model.OLD)
        self.assertNotIn("Question to you", self.render_sequence_detail(saved))

    def test_question_back_uses_the_owner_at_send(self) -> None:
        root = self.root / "reviews"
        list_settings.write_model(list_records.folder(MORTY.id), list_settings.Model.NEW)
        for stop in ("before save", "retry", "startup", "failed", "sent", "claimed", "recipient saved"):
            with self.subTest(stop=stop), patch.object(change_page, "send_question", return_value=question_outcome()) as send:
                status = change_page.DeliveryStatus(root)
                item = self.add("Check the view")
                _ = the_list.ask_question(MORTY.id, item.id, OWNER, "Which view?", waits=True, request="view")
                detail = self.render_sequence_detail(list_records.load(MORTY.id, item.id))
                form = detail.split('data-agent-reply="W1"', 1)[1].split('</form>', 1)[0]
                fields = {match[1]: html.unescape(match[2]) for match in
                          re.finditer(r'<input type="hidden" name="([^"]+)" value="([^"]*)">', form)}
                body = urlencode(dict(fields, action="question", words="Which views are available?"))
                if stop == "before save":
                    with patch.object(the_list, "save_message", side_effect=OSError("Stopped")), self.assertRaises(OSError):
                        _ = list_page.submit(root, body, status)
                else:
                    first = list_page.submit(root, body, status)
                    assert isinstance(first, list_page.ListQuestionDelivery)
                    delivery = first.delivery
                    assert isinstance(delivery, change_page.PageQuestionSend)
                    assert isinstance(delivery.job, change_page.QuestionJob)
                    if stop in ("retry", "startup"):
                        _ = delivery.job.release()
                    elif stop == "failed":
                        with (patch.object(change_page, "send_question", return_value=question_outcome("refused", "Offline")) as refused,
                              patch.object(change_page, "send_to_staff")):
                            self.assertIsInstance(list_page.deliver_with_outcome(first), change_page.FailedDelivery)
                            self.assertEqual(refused.call_args.args[0], OWNER.id)
                    elif stop == "sent":
                        list_page.deliver(first)
                    else:
                        self.assertTrue(the_list.move_owner(MORTY.id, item.id, OWNER.id, OTHER.id, source="nate"))
                        if stop == "recipient saved":
                            with patch.object(change_page, "advance_question_attempt", side_effect=SystemExit), self.assertRaises(SystemExit):
                                list_page.deliver(first)
                        else:
                            list_page.deliver(first)
                if stop not in ("claimed", "recipient saved"):
                    self.assertTrue(the_list.move_owner(MORTY.id, item.id, OWNER.id, OTHER.id, source="nate"))
                if stop not in ("startup", "claimed"):
                    list_page.deliver(list_page.submit(root, body, status))
                if stop in ("startup", "sent"):
                    change_page.recover_pending(change_page.DeliveryStatus(root))
                    list_page.recover_pending(root)
                expected = OWNER if stop == "sent" else OTHER
                send.assert_called_once()
                self.assertEqual(send.call_args.args[0], expected.id)
                saved = list_records.load(MORTY.id, item.id)
                question, = saved.questions
                self.assertEqual(question.recipient_id(MORTY.id), expected.id)
                self.assertIn(f"{expected.name} will answer.", re.sub("<[^>]+>", "", self.render_sequence_detail(saved)))
                target = list_question_delivery.list_question_target(MORTY.id, saved, expected.id).saved(question)
                path = status.path(target.page(), target.source.row)
                attempt = change_page.read_question_attempt(path)
                self.assertEqual((attempt.recipient_id, attempt.state), (expected.id, delivery_state.QuestionSendState.SENT))
                if stop == "startup":
                    args = ["answer", item.id, "--keeper", MORTY.id, "--question", question.question_id, "--text", "Wide."]
                    with patch.object(staff, "caller_identity", return_value=OWNER.current_session):
                        self.assertNotEqual(the_list.main(args), 0)
                    self.answer_studio_question(saved)

    def test_a_question_goes_to_the_producer_when_its_reader_left_the_staff(self) -> None:
        root = self.root / "reviews"
        list_settings.write_model(list_records.folder(MORTY.id), list_settings.Model.NEW)
        for stop in ("before the send", "retry", "between the saves"):
            with (self.subTest(stop=stop), patch.object(session_pane, "session_place"),
                  patch.object(change_page, "send_question", return_value=question_outcome()) as send):
                status = change_page.DeliveryStatus(root)
                item = self.add("Check the view", owner=OWNER.id)
                with patch.object(staff, "authority_snapshot", return_value=staff.snapshot()):
                    _ = the_list.move_open_producer(MORTY.id, item.id, MORTY.id, DWIGHT.id, source="morty")
                item = list_records.load(MORTY.id, item.id)
                body = urlencode(self.fields(item, "question", words="Which views are available?"))
                first = list_page.submit(root, body, status)
                assert isinstance(first, list_page.ListQuestionDelivery)
                question, = list_records.load(MORTY.id, item.id).questions
                reader = question.recipient_id(MORTY.id)
                self.assertEqual(reader, DWIGHT.id)
                left = staff.StaffSnapshot(tuple(row for row in staff.snapshot().rows if row.id != reader))
                partial = replace(left, completeness=staff.StaffCompleteness.INCOMPLETE)
                if stop == "retry":
                    send.return_value = question_outcome("refused", "Offline")
                    with patch.object(change_page, "send_to_staff"), patch.object(staff, "snapshot", return_value=partial):
                        _ = list_page.deliver_with_outcome(first)
                    question, = list_records.load(MORTY.id, item.id).questions
                    self.assertEqual(question.recipient_id(MORTY.id), reader, "An incomplete staff read moves no question.")
                    send.return_value = question_outcome()
                    send.reset_mock()
                with patch.object(staff, "snapshot", return_value=left):
                    if stop == "retry":
                        change_page.resend_questions(status)
                    elif stop == "between the saves":
                        with patch.object(change_page, "advance_question_attempt", side_effect=SystemExit), self.assertRaises(SystemExit):
                            list_page.deliver(first)
                        send.assert_not_called()
                        change_page.recover_pending(change_page.DeliveryStatus(root))
                    else:
                        list_page.deliver(first)
                send.assert_called_once()
                self.assertEqual(send.call_args.args[0], MORTY.id)
                self.assertIn("Which views are available?", cast(str, send.call_args.args[1]))
                question, = list_records.load(MORTY.id, item.id).questions
                self.assertEqual(question.recipient_id(MORTY.id), MORTY.id)

    def test_an_unconfirmed_question_back_goes_again_until_it_arrives(self) -> None:
        root = self.root / "reviews"
        list_settings.write_model(list_records.folder(MORTY.id), list_settings.Model.NEW)
        _ = write_config_fixture(conf.path("send"), "delivery_copy_limit=3\ndelivery_timeout=40\ncaller_margin_seconds=15\n")
        stopped = subprocess.TimeoutExpired("send.py", 55)
        unconfirmed = subprocess.CompletedProcess([], 5, "PENDING: no receipt", "")
        sent = subprocess.CompletedProcess([], 0, "SENT: ok", "")
        for case, first_result in (("stopped", stopped), ("unconfirmed", unconfirmed), ("server start", stopped), ("second press", stopped)):
            with self.subTest(case=case):
                status = change_page.DeliveryStatus(root)
                item = self.add("Check the view")
                _ = the_list.ask_question(MORTY.id, item.id, OWNER, "Which view?", waits=True, request="view")
                detail = self.render_sequence_detail(list_records.load(MORTY.id, item.id))
                form = detail.split('data-agent-reply="W1"', 1)[1].split('</form>', 1)[0]
                fields = {match[1]: html.unescape(match[2]) for match in
                          re.finditer(r'<input type="hidden" name="([^"]+)" value="([^"]*)">', form)}
                body = urlencode(dict(fields, action="question", words="Which views are available?"))
                first = list_page.submit(root, body, status)
                assert isinstance(first, list_page.ListQuestionDelivery)
                assert isinstance(first.delivery, change_page.PageQuestionSend)
                path = status.path(first.delivery.page, first.delivery.row)
                wire = Mock(side_effect=[first_result, stopped, sent])
                with patch.object(session_send, "subprocess", Mock(run=wire, TimeoutExpired=subprocess.TimeoutExpired)):
                    list_page.deliver(first)
                    self.assertIs(change_page.read_question_attempt(path).state, delivery_state.QuestionSendState.UNKNOWN)
                    if case == "server start":
                        # A new server process has no list of unsent questions.
                        change_page._unsent_questions.clear()  # pyright: ignore[reportPrivateUsage]
                        status = change_page.DeliveryStatus(root)
                        change_page.recover_pending(status)
                        list_page.recover_pending(root)
                    else:
                        if case == "second press":
                            list_page.deliver(list_page.submit(root, body, status))
                            self.assertEqual(wire.call_count, 1)
                        change_page.resend_questions(status)
                    self.assertEqual(wire.call_count, 2)
                    for _ in range(2):
                        change_page.resend_questions(status)
                self.assertEqual(wire.call_count, 3)
                self.assertIs(change_page.read_question_attempt(path).state, delivery_state.QuestionSendState.SENT)
                commands = [cast(list[str], call.args[0]) for call in wire.call_args_list]
                self.assertEqual(commands[1:], commands[:1] * 2)
                self.assertIn("Which views are available?", cast(str, wire.call_args_list[0].kwargs["input"]))
                self.assertEqual({cast(float, call.kwargs["timeout"]) for call in wire.call_args_list}, {55})

    def test_found_work_answers_use_the_signed_page_action(self) -> None:
        root = self.root / "reviews"
        list_settings.write_model(list_records.folder(MORTY.id), list_settings.Model.NEW)
        item = self.add("Check the chart")
        for choice in list_records.FoundWorkAnswer:
            with self.subTest(choice=choice):
                subject = list_records.FoundWork("Fix the chart", "The chart skips jobs.", "All jobs show.",
                                                 list_records.ItemType.BUG, choice, "The chart must include each job.")
                q = the_list.found_work(MORTY.id, item.id, OWNER, subject, request=choice.value)
                current = list_records.load(MORTY.id, item.id)
                detail = self.render_sequence_detail(current)
                self.assertIn("The work continues.", detail)
                self.assertIn("All jobs show.", detail)
                self.assertIn(f'data-answer="{choice.value}" data-suggested>{choice.label}', detail)
                self.assertEqual(re.findall(r'data-answer="(.*?)"', detail), ["add", "deny", "start", "queue"])
                fields = self.fields(current, "answer-question", question_id=q.question_id, answer=choice.value)
                delivery, state = list_page.save_action(root, urlencode(fields), include_detail=True)
                if choice in (list_records.FoundWorkAnswer.START, list_records.FoundWorkAnswer.QUEUE):
                    fields["request"] += "." + "a" * 32
                    retry, _ = list_page.save_action(root, urlencode(fields))
                    self.assertIsInstance(delivery, list_page.ListFeedbackDelivery)
                    self.assertEqual(retry, delivery)
                    fields["words"] = "Different words after a reload."
                    with self.assertRaises(list_records.ActionChanged):
                        _ = list_page.save_action(root, urlencode(fields))
                assert state is not None
                self.assertIn(choice.label, state.get("detail_html", ""))
                self.assertEqual(state.get("work_question"), "false")

    def test_browser_found_work_save_keeps_the_other_question_draft(self) -> None:
        list_settings.write_model(list_records.folder(MORTY.id), list_settings.Model.NEW)
        item = self.add("Check the controls")
        subject = list_records.FoundWork("Show the label", "A button has no label.", "Each button has a label.",
                                         list_records.ItemType.BUG, list_records.FoundWorkAnswer.ADD, "The label helps readers.")
        _ = the_list.found_work(MORTY.id, item.id, OWNER, subject, request="label")
        other = the_list.ask_question(MORTY.id, item.id, OWNER, "Which font?", waits=False, request="font")
        with patch.object(change_page, "send_once", return_value=[]), self.studio_review_server() as origin:
            self.open_studio_review_fixture(origin, "#show=all")
            self.studio_review_check("""
 const detail=await openRow(row(1));
 const draft=()=>detail.querySelector('[data-agent-reply="W2"] textarea');
 draft().value='Use the body font.';
 draft().dispatchEvent(new Event('input',{bubbles:true}));
 const reply=detail.querySelector('[data-agent-reply="W1"]');
 check(reply.querySelector('[value="question"]').disabled,'Ask question back needs words');
 const fill=button=>getComputedStyle(button).backgroundColor;
 const accent=fill(reply.querySelector('[data-suggested]'));
 const plain=fill(reply.querySelector('[value="question"]'));
 check(plain!==accent,'The recommendation has a distinct color.');
 for(const button of detail.querySelectorAll('[data-agent-reply] button')){
  check(fill(button)===(button.matches('[data-suggested],[data-answer="words"]')?accent:plain),button.textContent);
 }
 reply.querySelector('[data-answer="add"]').click();
 check(reply.hidden,'immediate response');
 await until(()=>detail.textContent.includes('You answered · Add it to this item') || reply.querySelector('[role=alert]').textContent);
 check(!detail.querySelector('[data-agent-reply="W1"]'),'completed answer');
 check(draft().value==='Use the body font.','other draft');
""")
            self.chrome().navigate("about:blank")
            self.open_studio_review_fixture(origin, "#show=parked")
            self.studio_review_check("""
 check(!row(1).hidden,'The filter keeps the agent question.');
 if(row(1).hidden) return failures;
 const detail=await openRow(row(1));
 check(detail.querySelector('[data-agent-reply="W2"] textarea').value==='Use the body font.','Reload keeps the reply.');
 const feedback=detail.querySelector('[data-feedback-form]').elements.words;
 feedback.value='Check the label.';
 feedback.dispatchEvent(new Event('input',{bubbles:true}));
""")
            self.chrome().navigate("about:blank")
            withdrawn = the_list.withdraw_question(MORTY.id, item.id, OWNER, other.question_id, "The design specifies the font.")
            self.open_studio_review_fixture(origin, "?show=all")
            self.studio_review_check(r"""
 const detail=await openRow(row(1));
 const form=detail.querySelector('[data-feedback-form]');
 check(form.elements.words.value==='Check the label.\n\nUse the body font.','Append the withdrawn reply once.');
 check(!form.querySelector('[value=tell]').disabled,'Tell can send both notes.');
""")
        detail = self.render_sequence_detail(withdrawn)
        self.assertIn("Question withdrawn · ", detail)
        self.assertIn("The design specifies the font.", detail)
        self.assertNotIn("Question to you", detail)

    def test_browser_question_chip_and_failed_replies_keep_the_words(self) -> None:
        list_settings.write_model(list_records.folder(MORTY.id), list_settings.Model.NEW)
        item = self.add("Check the colors")
        _ = the_list.ask_question(MORTY.id, item.id, OWNER, "Which color?", waits=True, request="color")
        self.browser_action_sequence("""
 const chip=document.querySelector('[data-filter-row="show"] [data-filter-value="question"]');
 check(chip.textContent.includes('Questions to me') && chip.dataset.filterCount==='1','question count');
 check(document.querySelector('[data-filter-value="needs-me"]').dataset.filterCount==='0','no to-do');
 show('question');
 check(!row.hidden,'item under Questions to me');
 const reply=recordDetails(row).querySelector('[data-agent-reply]');
 const field=reply.elements.words;
 check([...reply.querySelectorAll('button')].every(button=>button.disabled),'words required');
 field.value='Use blue.';
 field.dispatchEvent(new Event('input',{bubbles:true}));
 for(const action of ['answer-question','question']){
  submit(action,reply);
  check(!reply.getClientRects().length,'immediate response');
  if(action==='question') check(!row.hidden && chip.dataset.filterCount==='1','Ask question back keeps the item.');
  check(reply.querySelector('[role=alert]').hidden && reply.querySelector('[data-save-wait]').hidden,'A stored save shows no status.');
  check(requests.at(-1).get('question_id')==='W1','question identity');
  finishPost({reason:'Cannot save '+action});
  await waitForAction(()=>reply.getClientRects().length);
  check(reply.getClientRects().length && reply.querySelector('[role=alert]').textContent==='Cannot save '+action,'failure');
  check(field.value==='Use blue.','keep the words');
 }
 Object.defineProperty(window,'localStorage',{get(){throw new Error('Storage unavailable.');}});
 submit('answer-question',reply);
 check(reply.getClientRects().length && field.value==='Use blue.','Unsaved words stay visible.');
 const posts=requests.length;
 check(field.readOnly,'The words cannot change while the save waits.');
 const notice=reply.querySelector('[role=alert]'),wait=reply.querySelector('[data-save-wait]');
 const closed=()=>notice.hidden && !wait.hidden && wait.textContent==='Sending your words. Keep this page open.';
 check(closed(),'The closed box says why.');
 const [boxPlace,linePlace,buttonPlace]=[field,wait,reply.querySelector('button[value]')].map(node=>node.getBoundingClientRect());
 check(linePlace.top>=boxPlace.bottom && buttonPlace.top>=linePlace.bottom,'The line stands between the box and the buttons.');
 check([...reply.querySelectorAll('button[value]')].every(button=>button.disabled),'No second press is possible.');
 reply.querySelector('[value="answer-question"]').click();
 check(requests.length===posts,'One press sends one save.');
 finishPost({reason:'Storage unavailable.'});
 await waitForAction(()=>reply.querySelector('[role=alert]').textContent==='Storage unavailable.');
 check(wait.hidden && !wait.textContent,'The line goes away at a refusal.');
 check(!field.readOnly && field.value==='Use blue.','A refusal opens the box with the same words.');
 check([...reply.querySelectorAll('button[value]')].every(button=>!button.disabled),'A refusal gives the buttons back.');
 field.value='Use dark blue.';
 field.dispatchEvent(new Event('input',{bubbles:true}));
 submit('answer-question',reply);
 check(requests.at(-1).get('words')==='Use dark blue.','The next press sends the changed words.');
 finishPost({reason:'Storage unavailable.'});
 await waitForAction(()=>!field.readOnly);
 submit('answer-question',reply);
 check(closed(),'Each wait says why the box is closed.');
 finishPost({});
 await waitForAction(()=>!reply.isConnected);
 check(notice.hidden && wait.hidden && !wait.textContent,'The line goes away at the reply.');
""", add_item=False, open_number=item.number)

    def browser_answer_sequence(self, steps: str) -> None:
        """Run the steps on three items with one open question each. The test ends each save."""
        list_settings.write_model(list_records.folder(MORTY.id), list_settings.Model.NEW)
        first, *_ = items = [self.add(title) for title in ("Check the colors", "Check the width", "Check the font")]
        for item in items:
            _ = the_list.ask_question(MORTY.id, item.id, OWNER, "Which one?", waits=True, request="choice")
        numbers = json.dumps([str(item.number) for item in items])
        self.browser_action_sequence("const [first,second,third]=" + numbers + r""";
 const rowOf=(number,page=document)=>page.querySelector('[data-list-item][data-number="'+number+'"]');
 const replyOf=number=>recordDetails(rowOf(number)).querySelector('[data-agent-reply]');
 const chip=()=>document.querySelector('[data-filter-row="show"] [data-filter-value="question"]').dataset.filterCount;
 const status=()=>document.querySelector('[data-hidden-action-status]');
 const openReply=async number=>{
  if(!recordIsOpen(rowOf(number))) rowOf(number).querySelector('.list-toggle').click();
  await waitForAction(()=>replyOf(number)?.getClientRects().length);
  return replyOf(number);
 };
 const answer=async(number,words)=>{
  const reply=await openReply(number);
  reply.elements.words.value=words;
  reply.elements.words.dispatchEvent(new Event('input',{bubbles:true}));
  submit('answer-question',reply);
  return finishPost;
 };
 // The server page before and after the answers to these items.
 const pageAfter=(...numbers)=>{
  const page=new DOMParser().parseFromString(startPage,'text/html');
  for(const number of numbers) rowOf(number,page).dataset.workQuestion='false';
  return studioFixtureMarkup(page.documentElement);
 };
 const saved={item_state:'Working',unread:'false',work_question:'false'};
 // End the save, and wait until the page shows the new server page.
 const savePage=async(numbers,finish)=>{
  const old=rowOf(third);
  refreshMarkup=pageAfter(...numbers);
  finish(saved);
  await waitForAction(()=>rowOf(third)!==old);
 };
 show('question');
 const startPage=listSnapshot();
 refreshMarkup=startPage;
 check(chip()==='3','Three questions wait: '+chip());
""" + steps, add_item=False, open_number=first.number)

    def test_browser_answered_question_leaves_before_the_save_ends(self) -> None:
        self.browser_answer_sequence(r"""
 const finish=await answer(first,'Use blue.');
 check(rowOf(first).hidden,'The answered question must leave at the press, before the save ends.');
 check(chip()==='2','The count must change at the press: '+chip());
 check(!rowOf(second).hidden && rowOf(second).contains(document.activeElement),'The focus goes to the next question.');
 dispatchEvent(new MessageEvent('message',{source:parent,origin:location.origin,data:'console-shown'}));
 await flush();
 check(rowOf(first).hidden && chip()==='2','A refresh during the save does not return the question.');
 show('all');
 check(!rowOf(first).hidden && chip()==='2','All keeps the item and does not count the question.');
 show('question');
 await savePage([first],finish);
 check(rowOf(first).hidden && chip()==='2','The question stays away after the save.');
""")

    def test_browser_answered_question_leaves_with_a_different_item_open(self) -> None:
        self.browser_answer_sequence(r"""
 const finish=await answer(first,'Use blue.');
 // Before the repair the row still shows here, so its own click cannot hide the fault.
 rowOf(second).querySelector('.list-toggle').click();
 await waitForAction(()=>recordIsOpen(rowOf(second)) && replyOf(second));
 check(rowOf(first).hidden,'The answered question must leave while a different item is open.');
 check(chip()==='2','The count must change while a different item is open: '+chip());
 await savePage([first],finish);
 check(rowOf(first).hidden && recordIsOpen(rowOf(second)),'The different item stays open after the save.');
""")

    def test_browser_failed_answer_returns_the_question_with_its_words(self) -> None:
        self.browser_answer_sequence(r"""
 const order=()=>[...document.querySelectorAll('[data-list-item]')].filter(item=>!item.hidden).map(item=>item.dataset.number).join();
 const place=order();
 for(const other of [false,true]){
  const finish=await answer(first,'Use blue.');
  check(rowOf(first).hidden,'The question leaves at the press.');
  if(other) await openReply(second);
  finish({reason:'Disk full.'});
  await waitForAction(()=>!rowOf(first).hidden);
  check(order()===place && chip()==='3','The question returns to its place: '+order());
  const above='Item '+rowOf(first).dataset.number+': Disk full.';
  check(status().hidden===!other && status().textContent===(other ? above : ''),'The reason above the rows: '+status().textContent);
  if(other) check(status().getClientRects().length && recordIsOpen(rowOf(second)),'The reason shows and the other item stays open.');
  const reply=await openReply(first);
  check(reply.elements.words.value==='Use blue.' && !reply.elements.words.readOnly,'The words return.');
  check(reply.querySelector('[role=alert]').textContent==='Disk full.' && !reply.querySelector('[role=alert]').hidden,'The item shows the reason.');
 }
 const finish=await answer(first,'Use blue.');
 const reads=pageReads;
 finish({kept:true,applied:false,words_saved:false,reason:'W1 is no longer open.',status:200});
 await waitForAction(()=>!rowOf(first).hidden);
 check(replyOf(first).querySelector('[role=alert]').textContent==='W1 is no longer open.','An answer that did not apply shows a reason.');
 await waitForAction(()=>pageReads>reads).catch(()=>check(false,'A refused answer must request a refresh.'));
""")

    def test_browser_failed_answer_returns_an_answered_row_with_its_words(self) -> None:
        list_settings.write_model(list_records.folder(MORTY.id), list_settings.Model.NEW)
        item = self.answered_item("Check the colors")
        _ = the_list.ask_question(MORTY.id, item.id, OWNER, "Which color?", waits=True, request="color")
        self.browser_action_sequence(r"""
 const reply=()=>recordDetails(row).querySelector('[data-agent-reply]');
 show('answered');
 if(!recordIsOpen(row)) row.querySelector('.list-toggle').click();
 await waitForAction(()=>reply()?.getClientRects().length);
 check(row.getClientRects().length && row.dataset.replyChip==='answered','The row with the question starts in Answered.');
 reply().elements.words.value='Use blue.';
 reply().elements.words.dispatchEvent(new Event('input',{bubbles:true}));
 submit('answer-question',reply());
 check(!row.getClientRects().length,'The answer takes the row out at the press.');
 finishPost({reason:'Disk full.'});
 await waitForAction(()=>row.getClientRects().length);
 if(!recordIsOpen(row)) row.querySelector('.list-toggle').click();
 await waitForAction(()=>reply()?.getClientRects().length);
 check(reply().elements.words.value==='Use blue.' && !reply().elements.words.readOnly,'The words return.');
 const alert=reply().querySelector('[role=alert]');
 check(!alert.hidden && alert.textContent==='Disk full.','The row shows the reason: '+alert.textContent);
""", add_item=False, open_number=item.number)

    def test_browser_refused_answer_with_saved_words_shows_its_reason(self) -> None:
        self.browser_answer_sequence(r"""
 const reason='The owner changed. Open the item again.';
 const refuse=async(number,page)=>{
  const finish=await answer(number,'Use blue.'),old=rowOf(third);
  refreshMarkup=page;
  finish({kept:true,applied:false,words_saved:true,unread:'false',reason,status:200});
  await waitForAction(()=>rowOf(third)!==old);
  check(status().textContent.includes('Item '+number+': '+reason),'A refused answer with saved words must show its reason: '+status().textContent);
 };
 await refuse(first,startPage);
 check(!rowOf(first).hidden && chip()==='3','A question that is still open returns.');
 const reply=await openReply(first);
 check(!reply.elements.words.value,'The box does not offer the saved words again.');
 check(reply.querySelector('[role=alert]').textContent===reason,'The box of the open question shows the reason.');
 await refuse(second,pageAfter(second));
 check(rowOf(second).hidden && chip()==='2','A question that is no longer open stays away.');
""")

    def test_browser_reply_of_an_earlier_action_does_not_return_the_question(self) -> None:
        self.browser_answer_sequence(r"""
 await openReply(first);
 const composer=recordDetails(rowOf(first)).querySelector('[data-feedback-form]');
 composer.elements.words.value='Check the logs.';
 composer.elements.words.dispatchEvent(new Event('input',{bubbles:true}));
 submit('tell',composer);
 const finishTell=finishPost;
 const finish=await answer(first,'Use blue.');
 await openReply(second);
 finishTell({item_state:'Working',unread:'false',work_question:'true'});
 await flush();
 check(rowOf(first).hidden && chip()==='2','The reply of an earlier action must not return the question: '+chip());
 await savePage([first],finish);
 check(rowOf(first).hidden && chip()==='2','The question stays away after the save.');
""")

    def test_browser_two_answers_do_not_return_a_question(self) -> None:
        self.browser_answer_sequence(r"""
 const finishFirst=await answer(first,'Use blue.');
 const finishSecond=await answer(second,'Use the wide one.');
 check(rowOf(first).hidden && rowOf(second).hidden && chip()==='1','Both questions leave: '+chip());
 finishFirst(saved);
 await flush();
 check(rowOf(first).hidden && rowOf(second).hidden && chip()==='1','The first save returns no question.');
 await savePage([first,second],finishSecond);
 check(rowOf(first).hidden && rowOf(second).hidden && chip()==='1','The second save returns no question.');
""")

    def browser_two_question_sequence(self, steps: str) -> None:
        """Run the steps on one item with the open questions W1 and W2."""
        list_settings.write_model(list_records.folder(MORTY.id), list_settings.Model.NEW)
        item = self.add("Check the colors")
        for words in ("Which color?", "Which width?"):
            _ = the_list.ask_question(MORTY.id, item.id, OWNER, words, waits=True, request=words.split()[1])
        self.browser_action_sequence(r"""
 const reply=id=>recordDetails(row).querySelector('[data-agent-reply="'+id+'"]');
 const answer=id=>{
  reply(id).elements.words.value='Use this for '+id;
  reply(id).elements.words.dispatchEvent(new Event('input',{bubbles:true}));
  submit('answer-question',reply(id));
  return finishPost;
 };
""" + steps, add_item=False, open_number=item.number)

    def test_browser_answered_question_stays_for_its_other_question(self) -> None:
        self.browser_two_question_sequence(r"""
 show('question');
 const finishFirst=answer('W1');
 check(!row.hidden && !reply('W1').getClientRects().length && reply('W2').getClientRects().length,'The item stays for W2.');
 const finishSecond=answer('W2');
 check(row.hidden,'The item leaves after its last answer.');
 finishFirst({item_state:'Working',unread:'false',work_question:'true'});
 await flush();
 check(row.hidden,'The first save does not return the item.');
 finishSecond({reason:'Disk full.'});
 await waitForAction(()=>!row.hidden);
 check(reply('W2').elements.words.value==='Use this for W2' && !reply('W1'),'Only the failed answer returns.');
""")

    def test_browser_item_window_shows_the_reason_of_a_refused_answer(self) -> None:
        self.browser_two_question_sequence(r"""
 const link=document.createElement('a');
 link.href='#'+new URLSearchParams({item:row.dataset.key});
 link.dataset.listLinkedCard='';
 recordDetails(row).append(link);
 link.click();
 const dialog=document.querySelector('[data-list-review-dialog]');
 const boxOf=id=>dialog.querySelector('[data-agent-reply="'+id+'"]');
 await waitForAction(()=>boxOf('W1')?.getClientRects().length);
 const times=(place,reason)=>place.innerText.split(reason).length-1;
 for(const [id,action] of [['W1','answer-question'],['W2','question']]){
  const reason=id+' has a different owner.',box=boxOf(id);
  box.elements.words.value='Use blue.';
  box.elements.words.dispatchEvent(new Event('input',{bubbles:true}));
  submit(action,box);
  finishPost({kept:true,applied:false,words_saved:true,unread:'false',reason,status:200});
  await waitForAction(()=>!box.elements.words.readOnly || !box.isConnected);
  await flush();
  check(times(dialog,reason)===1,'The item window must show the reason one time for '+action+': '+times(dialog,reason));
  check(!boxOf(id)?.elements.words.value,'The item window does not offer the saved words again.');
  const list=[...recordDetails(row).querySelectorAll('[role=alert]'),document.querySelector('[data-hidden-action-status]')];
  const shown=list.filter(place=>place.getClientRects().length && place.textContent.includes(reason)).length;
  check(shown===1,'The List must show the reason one time for '+action+': '+shown);
 }
""")

    def test_browser_item_from_a_link_stays_for_its_other_question(self) -> None:
        self.browser_two_question_sequence(r"""
 const changed=new Promise(resolve=>addEventListener('hashchange',resolve,{once:true}));
 location.hash=new URLSearchParams({show:'delivered',item:row.dataset.key,reveal:'1'});
 await changed;
 await waitForAction(()=>reply('W1')?.getClientRects().length);
 answer('W1');
 check(!row.hidden,'An item from a link must stay for its other question.');
 const finish=answer('W2');
 check(row.hidden,'The item leaves after its last answer.');
 finish({reason:'Disk full.'});
 await waitForAction(()=>!row.hidden);
""")

    def test_browser_answer_releases_the_row_that_unpark_keeps(self) -> None:
        list_settings.write_model(list_records.folder(MORTY.id), list_settings.Model.NEW)
        item = self.add("Check the colors")
        _ = the_list.ask_question(MORTY.id, item.id, OWNER, "Which color?", waits=True, request="color")
        _ = the_list.park(MORTY.id, item.id, list_records.ParkUntilDelivered.DELIVERED, source="nate")
        self.browser_action_sequence(r"""
 show('question');
 submit('unpark',await openItem());
 check(!row.hidden,'Unpark keeps the row.');
 const reply=recordDetails(row).querySelector('[data-agent-reply]');
 reply.elements.words.value='Use blue.';
 reply.elements.words.dispatchEvent(new Event('input',{bubbles:true}));
 submit('answer-question',reply);
 check(row.hidden,'An answer must release the row that Unpark keeps.');
""", add_item=False, open_number=item.number)

    def test_browser_answer_without_a_reply_waits_under_the_outage_page(self) -> None:
        list_settings.write_model(list_records.folder(MORTY.id), list_settings.Model.NEW)
        item = self.add("Check the colors")
        _ = the_list.ask_question(MORTY.id, item.id, OWNER, "Which color?", waits=True, request="color")
        self.browser_action_sequence(outage_view_script() + r"""
 const reply=recordDetails(row).querySelector('[data-agent-reply]'),field=reply.elements.words;
 const buttons=()=>[...reply.querySelectorAll('button[value]')];
 Object.defineProperty(window,'localStorage',{get(){throw new Error('Storage unavailable.');}});
 const respond=window.fetch,sent=[];
 window.fetch=(path,options={})=>{
  const answer=respond(path,options);
  if(options.method!=='POST' || String(path).endsWith('/confirm')) return answer;
  sent.push(new Headers(options.headers).get('X-Undo-Request'));
  return consoleDown ? Promise.reject(new TypeError('The connection broke.')) : answer;
 };
 field.value='Use blue.';
 field.dispatchEvent(new Event('input',{bubbles:true}));
 submit('answer-question',reply);
 await waitForAction(shownPress);
 check(/^Answer on “Check the colors”, with your words, at \d\d:\d\d \+07\.\s+This browser keeps it and sends it when the console is back\.$/.test(shownPress()),shownPress());
 const waits=()=>reply.getClientRects().length && field.readOnly && field.value==='Use blue.' && buttons().every(button=>button.disabled)
  && !recordDetails(row).textContent.includes('You answered');
 check(waits(),'The box waits with the words, and nothing shows as saved.');
 const before=sent.length;
 consoleDown=false;
 await waitForAction(()=>!document.getElementById('console-down').open && sent.length>before);
 check(waits(),'The box waits until the server replies.');
 check(new Set(sent).size===1 && sent[0],'Each repeat has the same request number.');
 finishPost({reason:'Cannot save.'});
 await waitForAction(()=>reply.querySelector('[role=alert]').textContent==='Cannot save.');
 check(!field.readOnly && field.value==='Use blue.' && buttons().every(button=>!button.disabled),'The box opens again with the same words.');
 check(!saveOutbox.lastPress(),'A press with a reply is no longer the last press.');
""", add_item=False, open_number=item.number)

    def test_work_buttons_by_model_type_state_and_owner(self) -> None:
        item = self.add("Check the controls", list_records.ItemState.NEW, item_type=list_records.ItemType.BUG)
        for model in list_settings.Model:
            list_settings.write_model(list_records.folder(MORTY.id), model)
            for kind, state in product(list_records.ItemType, list_records.ItemState):
                with self.subTest(model=model, kind=kind, state=state):
                    row = replace(item, item_type=kind, state=state)
                    actions = list_page.work_buttons(list_page.ListRecord(MORTY.id, row))
                    expected: list[str] = []
                    if model is list_settings.Model.NEW and kind.value in ("Bug", "Enhancement", "Feature", "Investigation", "Proposal"):
                        expected = {"New": ["Work on now", "Add to queue"], "Queued": ["Work on now"]}.get(state, [])
                    self.assertEqual(re.findall(r'>([^<]+)</button>', actions), expected)
            unassigned = replace(item, owner=list_records.UnassignedOwner.NOT_RECORDED)
            self.assertEqual(list_page.work_buttons(list_page.ListRecord(MORTY.id, unassigned)), "")
            for design, label in ((list_records.DesignNeeded(), "No mockup"),
                                  (list_records.DesignStarted("first", NOW), "No mockup"),
                                  (list_records.DesignSkipped(), "Mockup first"), (list_records.DesignReady(), "")):
                row = replace(item, design=design)
                detail = self.render_sequence_detail(row)
                choice = re.findall(r'value="choose-mockup"[^>]*>([^<]+)</button>', detail)
                self.assertEqual(choice, [label] if model is list_settings.Model.NEW and label else [])
                chips = [(m[1], m[2]) for m in re.finditer(r'data-choice="(?:first|none)" aria-pressed="(true|false)">([^<]+)</button>', detail)]
                if choice:
                    self.assertEqual([text for _, text in chips], ["Mockup first", "No mockup"])
                    self.assertEqual([text for pressed, text in chips if pressed == "false"], [label])
                    self.assertIn('role="group" aria-label="Mockup"', detail)
                else:
                    self.assertEqual(chips, [])

    def test_work_actions_send_one_start_message_and_keep_other_marks(self) -> None:
        root = self.root / "reviews"
        list_settings.write_model(list_records.folder(MORTY.id), list_settings.Model.NEW)
        item = the_list.add(MORTY.id, "Fix the view", owner=OWNER.id, source="nate",
                            changes={"item_type": list_records.ItemType.BUG, "state": list_records.ItemState.NEW,
                                     "marks": frozenset({list_records.ItemMark.PAUSED, list_records.ItemMark.NEEDS_ME})},
                            mockup=list_design.MockupChoice.FIRST)
        skip = urlencode(self.fields(item, "choose-mockup", words="none"))
        _ = list_page.save_action(root, skip)
        skipped = list_records.load(MORTY.id, item.id)
        self.assertIsInstance(skipped.design, list_records.DesignSkipped)
        _ = list_page.save_action(root, urlencode(self.fields(skipped, "choose-mockup", words="first")))
        _ = list_page.save_action(root, skip)
        restored = list_records.load(MORTY.id, item.id)
        self.assertIsInstance(restored.design, list_records.DesignNeeded)
        queue = urlencode(self.fields(restored, "add-to-queue"))
        _ = list_page.save_action(root, queue)
        queued = list_records.load(MORTY.id, item.id)
        self.assertIs(queued.state, list_records.ItemState.QUEUED)
        start = urlencode(self.fields(queued, "work-on-now"))
        delivery, _ = list_page.save_action(root, start)
        self.assertIsInstance(delivery, list_page.ListFeedbackDelivery)
        started = list_records.load(MORTY.id, item.id)
        self.assertIs(started.state, list_records.ItemState.WORKING)
        self.assertEqual(started.marks, {list_records.ItemMark.NEEDS_ME})
        notice, = the_list.feedback_requests(started).values()
        self.assertEqual(notice.recipient, OWNER.id)
        self.assertIn(f"started item {item.number}", notice.words)
        _ = list_page.save_action(root, start)
        _ = list_page.save_action(root, queue)
        self.assertEqual(list_records.load(MORTY.id, item.id), started)

        _ = the_list.update(MORTY.id, item.id, {"owner": OTHER.id, "eta": NOW + timedelta(hours=1)}, source="morty")
        changed = list_records.load(MORTY.id, item.id)
        repeat, _ = list_page.save_action(root, start)
        self.assertEqual(repeat, delivery)
        self.assertEqual(list_records.load(MORTY.id, item.id), changed)
        retry, = list_page.saved_words_retries(root, self.root, parse_qs(start))
        self.assertIn(f"started item {item.number}", retry["preview"]["words"])
        signed = {key: [value] for key, value in retry["fields"].items()}
        pending = list_page.action_words_request(root, signed)
        self.assertEqual(pending, delivery)
        with patch.object(change_page, "send_once", return_value=[]) as send:
            list_page.deliver(pending)
        self.assertEqual(send.call_args.args[1:], ((OWNER.id,), notice.words))
        sent, = the_list.feedback_requests(list_records.load(MORTY.id, item.id)).values()
        self.assertEqual(sent.state, "sent")
        self.assertIsInstance(list_page.save_action(root, start)[0], change_page.NoMessageDelivery)

    def priority_number(self, producer: staff.StaffId) -> int:
        row = staff.local_snapshot().by_id(producer)
        assert row and isinstance(row.top_item, staff.TopItem)
        return row.top_item.number

    def test_priority_starts_only_assigned_work_in_the_new_model(self) -> None:
        state, kind, model = list_records.ItemState, list_records.ItemType, list_settings.Model
        for mode, before, owner, category, after in (
            (model.NEW, state.NEW, OWNER.id, kind.BUG, state.WORKING),
            (model.NEW, state.QUEUED, OWNER.id, kind.INVESTIGATION, state.WORKING),
            (model.NEW, state.WORKING, OWNER.id, kind.BUG, state.WORKING),
            (model.NEW, state.NEW, list_records.UnassignedOwner.NOT_RECORDED, kind.BUG, state.NEW),
            (model.NEW, state.NEW, OWNER.id, kind.TASK, state.NEW),
            (model.OLD, state.NEW, OWNER.id, kind.BUG, state.NEW),
            (model.OLD, state.QUEUED, OWNER.id, kind.BUG, state.QUEUED),
        ):
            with self.subTest(mode=mode, state=before, owner=owner, category=category):
                folder = list_records.folder(MORTY.id)
                legacy_task = category is kind.TASK and before is state.NEW and mode is model.NEW
                list_settings.write_model(folder, model.OLD if legacy_task else mode)
                item = self.add("Review the layout", state.NEW if before is state.QUEUED else before,
                                owner=owner, item_type=category)
                if legacy_task:
                    list_settings.write_model(folder, mode)
                if before is state.QUEUED:
                    item = the_list.queue_item(MORTY.id, item.id, top=False, source="nate")
                words = "Review it first." if category is kind.INVESTIGATION else ""
                body = urlencode(self.fields(item, "top", words=words))
                delivery, _ = list_page.save_action(self.root / "reviews", body, top_priority=list_page.TopPriority.SHOWN)
                saved = list_records.load(MORTY.id, item.id)
                self.assertIs(saved.state, after)
                self.assertEqual(self.priority_number(item.producer), item.number)
                with patch.object(change_page, "send_once", return_value=[]) as send:
                    list_page.deliver(delivery)
                messages = [(call.args[1], call.args[2]) for call in send.call_args_list]
                self.assertEqual(len(messages), int(before != after) + int(bool(words)))
                if before != after:
                    self.assertEqual(messages[0], ((OWNER.id,), the_list.start_words(MORTY.id, saved)))
                    self.assertNotIn(item.id, queue_order.read(OWNER.id))
                if words:
                    self.assertEqual(messages[1][0], (item.producer,))
                    self.assertIn(words, cast(str, messages[1][1]))

    def test_priority_refusal_and_retry_keep_one_start(self) -> None:
        root = self.root / "reviews"
        list_settings.write_model(list_records.folder(MORTY.id), list_settings.Model.NEW)
        first = self.add("Current priority")
        item = self.add("Review the layout", list_records.ItemState.NEW, item_type=list_records.ItemType.BUG)
        _ = the_list.make_top_priority(MORTY.id, first.id)
        body = urlencode(self.fields(item, "top"))
        with (patch.object(the_list, "work_on_now", side_effect=list_records.ListError("Start refused")),
              self.assertRaisesRegex(list_records.ListError, "Start refused")):
            _ = list_page.save_action(root, body, top_priority=list_page.TopPriority.SHOWN)
        self.assertEqual(list_records.load(MORTY.id, item.id), item)
        self.assertEqual(self.priority_number(item.producer), first.number)
        for words, write in (("", "set_producer_top_item"), ("Check this first.", "settle_priority_request")):
            with self.subTest(words=words), patch.object(change_page, "send_once", return_value=[]) as send:
                if words:
                    _ = the_list.make_top_priority(MORTY.id, first.id)
                    item = self.add("Second review", list_records.ItemState.NEW, item_type=list_records.ItemType.BUG)
                    body = urlencode(self.fields(item, "top", words=words))
                with (patch.object(staff, write, side_effect=OSError("Disk full")),
                      self.assertRaisesRegex(OSError, "Disk full")):
                    _ = list_page.save_action(root, body, top_priority=list_page.TopPriority.SHOWN)
                started = list_records.load(MORTY.id, item.id)
                self.assertIs(started.state, list_records.ItemState.WORKING)
                self.assertEqual(self.priority_number(item.producer), first.number)
                delivery, _ = list_page.save_action(root, body, top_priority=list_page.TopPriority.SHOWN)
                self.assertEqual(len(list_records.load(MORTY.id, item.id).log), len(started.log))
                list_page.deliver(delivery)
                self.assertEqual(send.call_count, 2 if words else 1)
                self.assertEqual(send.call_args_list[0].args[1], (OWNER.id,))
                if words:
                    self.assertIn(words, cast(str, send.call_args_list[1].args[2]))
                self.assertEqual(self.priority_number(item.producer), item.number)
                saved = list_records.load(MORTY.id, item.id)
                self.assertEqual(len(saved.log), len(started.log))
                if words:
                    # The words keep their place in the log. The sent start notice can come after them.
                    prepared, = (notice for notice in the_list.feedback_requests(started).values() if notice.typed_words)
                    receipt = the_list.feedback_requests(saved)[prepared.request]
                    self.assertEqual((prepared.state, receipt.state, receipt.form_words), ("pending", "sent", words))
                    self.assertIsInstance(receipt.delivered_at, datetime)

    def test_work_requests_repair_an_interrupted_queue_write(self) -> None:
        root = self.root / "reviews"
        list_settings.write_model(list_records.folder(MORTY.id), list_settings.Model.NEW)
        item = self.add("Repair the queue", list_records.ItemState.NEW, item_type=list_records.ItemType.BUG)
        other = self.add("Next item", list_records.ItemState.NEW, item_type=list_records.ItemType.BUG)
        queue = urlencode(self.fields(item, "add-to-queue"))
        with patch.object(queue_order, "write", side_effect=OSError("Disk full")), self.assertRaises(OSError):
            _ = list_page.save_action(root, queue)
        queued = list_records.load(MORTY.id, item.id)
        self.assertIs(queued.state, list_records.ItemState.QUEUED)
        _ = list_page.save_action(root, queue)
        _ = the_list.queue_item(MORTY.id, other.id, top=False, source="morty")
        _ = list_page.save_action(root, queue)
        self.assertEqual(queue_order.read(OWNER.id), (item.id, other.id))
        start = urlencode(self.fields(queued, "work-on-now"))
        with patch.object(queue_order, "write", side_effect=OSError("Disk full")), self.assertRaises(OSError):
            _ = list_page.save_action(root, start)
        started = list_records.load(MORTY.id, item.id)
        self.assertIs(started.state, list_records.ItemState.WORKING)
        notice, = the_list.feedback_requests(started).values()
        self.assertEqual(notice.state, "pending")
        list_settings.write_model(list_records.folder(MORTY.id), list_settings.Model.OLD)
        delivery, _ = list_page.save_action(root, start)
        self.assertEqual(delivery, list_page.ListFeedbackDelivery(MORTY.id, item.id, notice.request))
        self.assertEqual(queue_order.read(OWNER.id), (other.id,))
        self.assertEqual(list_records.load(MORTY.id, item.id), started)

    def test_work_actions_check_the_current_type_and_model(self) -> None:
        root = self.root / "reviews"
        folder = list_records.folder(MORTY.id)
        for action, model in product(("work-on-now", "add-to-queue"), list_settings.Model):
            with self.subTest(action=action, model=model):
                list_settings.write_model(folder, list_settings.Model.NEW)
                item = self.add("Review the plan", list_records.ItemState.NEW, item_type=list_records.ItemType.BUG)
                body = urlencode(self.fields(item, action))
                if model is list_settings.Model.NEW:
                    _ = the_list.update(MORTY.id, item.id, {"item_type": list_records.ItemType.PLAN}, source="morty")
                else:
                    list_settings.write_model(folder, model)
                before = list_records.load(MORTY.id, item.id)
                with self.assertRaisesRegex(list_records.ListError, "unavailable"):
                    _ = list_page.save_action(root, body)
                self.assertEqual(list_records.load(MORTY.id, item.id), before)

    def test_work_on_now_replaces_a_retired_eta(self) -> None:
        list_settings.write_model(list_records.folder(MORTY.id), list_settings.Model.NEW)
        store = list_records.item_store(MORTY.id)
        item = self.add("Set the time", list_records.ItemState.NEW, item_type=list_records.ItemType.BUG)
        fields, body = store.read(item.id)
        store.write(item.id, {**fields, "eta": list_records.LegacyEtaWord.NO_TIME_YET}, body)
        _ = list_page.save_action(self.root / "reviews", urlencode(self.fields(item, "work-on-now")))
        self.assertEqual(store.read(item.id)[0]["eta"], list_records.EtaStatus.NO_ETA_YET)

    def test_browser_work_buttons_show_a_failed_save_on_the_item(self) -> None:
        list_settings.write_model(list_records.folder(MORTY.id), list_settings.Model.NEW)
        item = the_list.add(MORTY.id, "Fix the view", owner=OWNER.id, source="nate",
                            changes={"item_type": list_records.ItemType.BUG, "state": list_records.ItemState.NEW},
                            mockup=list_design.MockupChoice.FIRST)
        self.browser_action_sequence("""
 const actions=form.querySelector('.list-actions');
 check(actions.firstElementChild.textContent==='Work on now','first action');
 const chips=form.querySelector('.mockup-setting');
 const first=chips.querySelector('[data-choice="first"]'),none=chips.querySelector('[data-choice="none"]');
 check(!actions.contains(chips) && chips.getBoundingClientRect().bottom<=form.elements.words.getBoundingClientRect().top,'above words');
 first.click();
 check(requests.length===0 && first.ariaPressed==='true','current choice does nothing');
 form.elements.words.value='Keep this draft';
 for(const action of ['work-on-now','add-to-queue','choose-mockup']){
  submit(action);
  const request=requests.at(-1);
  check(request.get('action')===action && request.get('words')===(action==='choose-mockup'?'none':''),action);
  if(action==='choose-mockup') check(none.ariaPressed==='true' && first.ariaPressed==='false','preview choice');
  finishPost({reason:'Cannot save '+action});
  await flush();await finishRowMotion();
  check(form.querySelector('[data-send-status]').textContent.includes('Cannot save '+action),'failure '+action);
  check(form.elements.words.value==='Keep this draft','draft '+action);
  check(first.ariaPressed==='true' && none.ariaPressed==='false','restore choice');
 }
""", add_item=False, open_number=item.number)

    def test_browser_priority_previews_work_and_restores_a_refused_start(self) -> None:
        list_settings.write_model(list_records.folder(MORTY.id), list_settings.Model.NEW)
        item = the_list.add(MORTY.id, "Review the layout", owner=OWNER.id, source="nate",
                            changes={"item_type": list_records.ItemType.ENHANCEMENT, "state": list_records.ItemState.NEW},
                            mockup=list_design.MockupChoice.FIRST)
        for reason in ("The priority changed.", "L1 started. The top priority save failed. The priority changed."):
            with self.subTest(reason=reason):
                self.browser_action_sequence("""
 const start=form.querySelector('[value="work-on-now"]'),chips=form.querySelector('.mockup-setting');
 submit('top');
 check(row.dataset.state==='Working' && row.querySelector('.list-top-mark'),'preview start and flag');
 check(!start.offsetWidth && !chips.offsetWidth,'hide settings and start');
 finishPost({reason:'Start refused'});
 await flush();await finishRowMotion();
 check(row.dataset.state==='New' && !row.querySelector('.list-top-mark'),'restore state and flag');
 check(start.offsetWidth && chips.offsetWidth,'restore choices');
 check(form.querySelector('[data-send-status]').textContent.includes('Start refused'),'refusal');
 readback=()=>({item_state:'Working'});
 submit('top');
 finishPost({reason:REASON});
 await flush();await finishRowMotion();
 const status=form.querySelector('[data-send-status]').textContent;
 check(status.includes('The top priority save failed.') && status.includes('The priority changed.'),'reason after start');
 check(status.split('The top priority save failed.').length===2,'one priority failure');
""".replace("REASON", json.dumps(reason)), add_item=False, open_number=item.number)

    def test_late_chip_counts_and_filters_working_items(self) -> None:
        first = self.add("First")
        second = self.add("Second")
        _ = self.add("Later")
        _ = self.add("New item", list_records.ItemState.NEW)
        _ = the_list.update(MORTY.id, first.id, {"eta": NOW - timedelta(minutes=1)}, source="morty")
        _ = the_list.update(MORTY.id, second.id, {"eta": list_records.EtaStatus.NO_ETA_YET}, source="morty")
        page = without_scripts(list_page.render(self.root / "reviews", include_counts=False, query="show=late").decode())
        self.assertRegex(page, r'data-filter-value="late" aria-pressed="true" data-filter-count="2"')
        self.assertRegex(page, r'data-filter-value="working"[^>]*data-filter-count="3"')
        rows = re.finditer(r'<tbody data-list-item[^>]*data-number="(\d+)"([^>]*)>(.*?)</tbody>', page, re.S)
        visible = {int(row[1]): row[3] for row in rows if " hidden" not in row[2]}
        self.assertEqual(set(visible), {first.number, second.number})
        self.assertIn("Late: the ETA passed", visible[first.number])
        self.assertIn("Late: no ETA", visible[second.number])

    def refusal_question_fixture(self) -> tuple[update_registration.QuestionRecord, list_records.ListItem]:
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
        return record, list_records.load(MORTY.id, f"L{route.destination.number}")

    def test_studio_still_closes_a_refusal_after_mark_read(self) -> None:
        record, item = self.refusal_question_fixture()
        status = change_page.DeliveryStatus(self.root / "reviews")
        _ = the_list.mark_read_edit(MORTY.id, item.id, source=list_records.PAGE_SOURCE,
            update=the_list.ReadCurrentUpdate.CURRENT, page_request=the_list.NoPageRequest.ABSENT,
            prepare_reply_read=lambda _: the_list.PreparedReplyRead(NOW, True, False, lambda: None))
        self.assertEqual(update_registration.read_question_record(record.path, record.owner).status, "open")
        fresh = list_records.load(MORTY.id, item.id)
        self.assertTrue(the_list.has_open_question_to_nate(fresh))
        form, fields = self.cut_question_form(fresh, status)
        self.assertIn('value="remove">Close item</button>', form)
        _, saved = list_page.save_action(status.root, urlencode({**fields, "action": "remove", "words": "", "until": ""}),
                                         status, include_detail=True)
        assert saved is not None
        self.assertEqual(saved["item_state"], "Closed")
        self.assertEqual(update_registration.read_question_record(record.path, record.owner).status, "closed")

    def test_a_refusal_close_and_an_action_of_the_same_owner_both_end(self) -> None:
        record, closing_item = self.refusal_question_fixture()
        list_settings.write_routes(list_records.folder(MORTY.id), {list_settings.Family.QUESTIONS: list_settings.Route.MOVED})
        parts = update_registration.QuestionParts(ask="Which date?", context="", items=[], recommend="", choices=[])
        asked = update_registration.ask(
            update_registration.ProducerQuestions(MORTY), "Choose a date", parts, "", update_registration.Ranking(),
            identities=update_registration.QuestionStaff.for_record(staff.snapshot()),
            outgoing=update_registration.KeyedStaffQuestion(reply_proofs.StaffQuestionRequestKey("choose-date")))
        shown = the_list.make_work_item(MORTY.id, list_records.load_question_item(asked.path).id, the_list.WorkItemKind.BUG,
                                        source=list_records.PAGE_SOURCE)
        self.assertEqual(update_registration.read_question_metadata(shown.id, shown.question_registration).owner, record.owner)
        _, page, status = self.linked_change_records(closing_item)
        _ = the_list.unlink(MORTY.id, closing_item.id, ("sdlc/C5",), source="test")
        _ = the_list.link(MORTY.id, shown.id, ("sdlc/C5",), source="test")
        listed = page.review_list.read_text()
        _ = page.review_list.write_text(re.sub(r"(?m)^(\| C5 .*\| )L\d+ \|$", rf"\g<1>{shown.id} |", listed))
        change_review.record_review_log(page.review_list, "C5", "Answer: The window stays open.", page.production, OWNER.id,
                                        event_time=NOW + timedelta(minutes=1))
        signed = list_page.signed_tag_request(status.root, MORTY.id, shown.id)
        self.assertTrue(signed["change_read"])
        delivery_lock = status.root.resolve() / ".review-link-delivery.lock"
        owner_locked, action_waits = threading.Event(), threading.Event()
        action = threading.current_thread()
        record_verdicts, read_lock = change_review.record_close_verdicts, change_review.linked_answer_read_lock
        closes: list[Future[list_records.ListItem]] = []

        def record_after_the_action_waits(keeper: staff.StaffId, identity: str, reviews: Sequence[str], closer: str) -> None:
            owner_locked.set()
            self.assertTrue(action_waits.wait(TEST_HANG_GUARD_SECS))
            record_verdicts(keeper, identity, reviews, closer)

        @contextmanager
        def lock_for_the_action(root: Path) -> Generator[None]:
            if threading.current_thread() is not action:
                with read_lock(root):
                    yield
                return
            # The action saved its tag. Now the close takes the owner lock.
            closes.append(worker.submit(close))
            self.assertTrue(owner_locked.wait(TEST_HANG_GUARD_SECS))
            if file_lock.probe_existing_exclusive(delivery_lock) is file_lock.LockAvailability.HELD:
                action_waits.set()
            with read_lock(root):
                action_waits.set()
                yield

        def close() -> list_records.ListItem:
            # The limit ends the wait for the delivery lock when the action holds it and waits for the owner lock.
            with file_lock.wait_limit(2):
                return the_list.close(MORTY.id, closing_item.id, "Stopped in Studio.", source=list_records.PAGE_SOURCE)

        with (patch.object(change_review, "_commit"), patch.object(change_review, "record_close_verdicts", record_after_the_action_waits),
              patch.object(change_review, "linked_answer_read_lock", lock_for_the_action), ThreadPoolExecutor(1) as worker):
            _ = list_page.save_action(status.root, urlencode({**signed, "keeper": MORTY.id, "id": shown.id, "action": "add-tag",
                                                             "words": "menu", "until": ""}), status)
            closed, = closes
            self.assertIs(closed.result(TEST_HANG_GUARD_SECS).state, list_records.ItemState.CLOSED)
        rows = {row["#"]: row for row in change_review.review_rows(page.review_list)}
        self.assertEqual({number: change_review.current_verdict(row).kind for number, row in rows.items()},
                         {"C5": change_review.ChangeVerdictKind.NONE}
                         | {f"C{number}": change_review.ChangeVerdictKind.WORKS for number in range(1, 5)})
        self.assertEqual({review_events.decode(rows[f"C{number}"]["Review log"])[-1].who for number in range(1, 5)}, {"nate"})
        self.assertFalse(list_page.signed_tag_request(status.root, MORTY.id, shown.id)["change_read"])

    def test_studio_can_end_a_refusal_when_its_source_is_missing_or_moved(self) -> None:
        for action, missing in product(("close", "turn into"), (True, False)):
            with self.subTest(action=action, missing=missing):
                record, item = self.refusal_question_fixture()
                if missing:
                    record.path.unlink()
                moved = the_list.ExchangeDestination(list_destination.ListDestination(DWIGHT.id, item.number), True)
                with patch.object(the_list, "exchange_reservation", return_value=moved):
                    if action == "close":
                        with patch.object(the_list, "now", return_value=NOW):
                            saved = the_list.close(MORTY.id, item.id, "Stopped in Studio.", source=list_records.PAGE_SOURCE)
                        self.assertIs(saved.state, list_records.ItemState.CLOSED)
                        if not missing:
                            closed = update_registration.read_question_record(record.path, record.owner)
                            self.assertEqual(closed.status, "closed")
                            self.assertEqual(closed.item.get("closed_by"), list_records.PAGE_SOURCE)
                            self.assertEqual(closed.item.get("question"), record.item.get("question"))
                            expected = record.item.copy()
                            events = review_events.decode(expected.get("review_log", ""))
                            event = review_events.ReviewLog(NOW, "nate", "Closed in Studio.")
                            expected["review_log"] = review_events.encode(review_events.append(events, event))
                            expected["closed_by"] = list_records.PAGE_SOURCE
                            self.assertEqual(closed, replace(record, status="closed", item=expected))
                            with patch.object(answer_sources, "file_saved_question") as file:
                                update_registration.file_open_refusal_in_studio(closed, staff.snapshot())
                            file.assert_not_called()
                    else:
                        saved = the_list.make_work_item(MORTY.id, item.id, the_list.WorkItemKind.BUG,
                                                        source=list_records.PAGE_SOURCE)
                        self.assertIs(list_records.item_type(saved), list_records.ItemType.BUG)
                self.assertNotIn(list_records.ItemMark.NEEDS_ME, saved.marks)
                if not missing and action == "turn into":
                    self.assertEqual(update_registration.read_question_record(record.path, record.owner), record)

    def test_refusal_does_not_offer_or_accept_until_delivered(self) -> None:
        _, item = self.refusal_question_fixture()
        status = change_page.DeliveryStatus(self.root / "reviews")
        members = staff.snapshot()
        form = list_page.feedback_form(list_page.ListRecord(MORTY.id, item), list_page.form_secret(status.root),
                                       members=members, parking_label="", schedule=list_records.NoSchedule.UNSET,
                                       today=NOW, routing=the_list.ListQuestionRouting(members), unread_answers=frozenset(),
                                       definition=workflow.FIXED)
        self.assertIn('data-later-preset="soon"', form)
        self.assertNotIn("Until delivered", form)
        _, fields = self.cut_question_form(item, status)
        with self.assertRaisesRegex(list_records.ListError, "Choose a time for this question"):
            _ = list_page.save_action(status.root, urlencode({**fields, "action": "park", "words": "",
                                                             "until": "delivered"}), status)
        self.assertEqual(list_records.load(MORTY.id, item.id), item)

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
                with self.assertRaisesRegex(list_records.ListError, "Cannot read the source question"):
                    _ = the_list.close(MORTY.id, item.id, "Stopped in Studio.", source=list_records.PAGE_SOURCE)
                with self.assertRaisesRegex(list_records.ListError, "Cannot read the source question"):
                    _ = the_list.make_work_item(MORTY.id, item.id, the_list.WorkItemKind.BUG, source=list_records.PAGE_SOURCE)
                with self.assertRaisesRegex(list_records.ListError, "Cannot read the source question"):
                    _ = the_list.make_work_item(MORTY.id, item.id, the_list.WorkItemKind.BUG, source="fixture")
                self.assertEqual(list_records.load(MORTY.id, item.id), item)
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
                saved = list_records.load(MORTY.id, item.id)
                self.assertIs(saved.state, list_records.ItemState.CLOSED)
                self.assertEqual(saved.closing_words, "Stopped in Studio.")
                self.assertNotIn(list_records.ItemMark.NEEDS_ME, saved.marks)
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
        self.assertEqual(list_records.load(MORTY.id, item.id), item)
        self.assertEqual(update_registration.read_question_record(record.path, record.owner), record)

    def test_a_reply_after_a_studio_refusal_close_gets_the_new_answer_mark(self) -> None:
        for action in ("close", "turn into"):
            with self.subTest(action=action):
                record, item = self.refusal_question_fixture()
                if action == "close":
                    saved = the_list.close(MORTY.id, item.id, "Stopped in Studio.", source=list_records.PAGE_SOURCE)
                else:
                    _ = the_list.make_work_item(MORTY.id, item.id, the_list.WorkItemKind.BUG, source=list_records.PAGE_SOURCE)
                    saved = the_list.update(MORTY.id, item.id, {
                        "marks": frozenset({list_records.ItemMark.NEEDS_ME}),
                        "needs_me_sentence": "Check the new result."}, source=DWIGHT.name)
                key = update_registration.staff_question_source_key(record)
                self.assertEqual(update_registration.read_question_record(record.path, record.owner).item.get("closed_by"),
                                 list_records.PAGE_SOURCE)
                reply = list_exchange.Exchange(list_exchange.Source.STAFF_QUESTION, key, "followup:1",
                    list_exchange.Direction.ANSWER_TO_NATE, "Did the check finish?", NOW,
                    list_exchange.Nate.USER, DWIGHT.id, list_exchange.ExchangeAnswer(
                        "The check passed.", NOW + timedelta(minutes=1), list_exchange.AnswerRead.UNREAD))
                prompt, = list_records.load(MORTY.id, item.id).filed_exchanges
                self.assertIs(prompt.answer, list_exchange.QuestionWithoutAnswer.CLOSED)
                with the_list.lock_exchange_source(key) as source:
                    _ = the_list.file_exchanges(source, (prompt, reply), item.title,
                        linked=list_destination.ListDestination(MORTY.id, item.number), owner=record.owner,
                        members=staff.snapshot())
                refreshed = list_records.load(MORTY.id, item.id)
                self.assertIs(refreshed.state, saved.state)
                self.assertIn(list_records.ReturnedAnswerId(key, reply.exchange_id), list_records.unread_answer_ids(refreshed))
                if action == "close":
                    self.assertIsInstance(refreshed.unread_at, datetime)
                    with patch.object(the_list, "now", return_value=NOW + timedelta(minutes=2)):
                        read = the_list.mark_read(MORTY.id, item.id, source=list_records.PAGE_SOURCE)
                    self.assertFalse(list_records.unread_answer_ids(read))
                else:
                    self.assertIn(list_records.ItemMark.NEW_ANSWER, refreshed.marks)
                    self.assertIn(list_records.ItemMark.NEEDS_ME, refreshed.marks)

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

    def team_question_with_context(self, words: str) -> list_records.ListItem:
        """File the team question with more words in its context."""
        file_question = answer_sources.file_saved_question

        def file_question_with_reference(record: update_registration.QuestionRecord, members: staff.StaffSnapshot) -> None:
            assert 'parts' in record.item
            parts = record.item['parts']
            parts['context'] += words
            record.item['question'] = update_registration.question_text(parts)
            update_registration.write_question_record(record)
            file_question(record, members)

        with patch.object(answer_sources, 'file_saved_question', new=file_question_with_reference):
            return self.studio_team_question()

    def test_studio_question_card_closes_after_its_list_handoff_is_removed(self) -> None:
        item = self.team_question_with_context(' Compare item 2262 and #gpuhana.')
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
        tag_link = f'data-list-tag-link href="{page_frame.list_tag_fragment("gpuhana")}">#gpuhana</a>'.encode()
        for title, tagged in (('Original layout result', False), ('Renamed layout result', False),
                              ('Renamed layout result', True)):
            with self.subTest(filed_question_target=title, tagged=tagged):
                if tagged:
                    _ = the_list.add_tag(DWIGHT.id, target.id, list_records.Tag('gpuhana'), source='test')
                elif title != target.title:
                    _ = the_list.update(DWIGHT.id, target.id, {'title': title}, source='test')
                snapshot = review_page.build_snapshot(root)
                body = snapshot.body(source.source_key, view=review_page.ReviewBodyView.STUDIO_INLINE,
                                     studio_item=studio_key)
                self.assertIn(f'title="{title}">2262</a>'.encode(), body)
                self.assertEqual(tag_link in body, tagged)
                page = list_page.render(root, include_counts=False, review_records=snapshot.records)
                revision = row_revision.search(page)
                assert revision is not None
                versions.append(revision[1])
        self.assertEqual(len(set(versions)), 3)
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
                        (list_records.folder(MORTY.id) / f'{item.id}.md').unlink()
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
            for kind in (review_items.ReviewType.PROPOSAL, review_items.ReviewType.EFFICIENCY):
                review = replace(ready, state=state, type=kind)
                link = ElementTree.fromstring(list_page.review_card(review.key, {review.key: review}))
                place = urlsplit(link.attrib["href"])
                self.assertEqual(place.path, list_page.STUDIO_CARD_PATH)
                self.assertEqual(parse_qs(place.query), {"body": [review.key],
                                                        "list-copy": [review_page.list_review_copy(review)]})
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

    def test_a_removed_proposal_counts_as_done(self) -> None:
        removed = f"proposal/{self.root / 'removed proposal.md'}"
        unknown = f"proposal/{self.root / 'no folder' / 'proposal.md'}"
        item = self.add("Linked work")
        closed = replace(item, state=list_records.ItemState.CLOSED)
        for record, keys, expected in ((item, (removed,), "Reviews done — decide: close, keep or park"),
                                       (closed, (removed,), "Reviews done"),
                                       (closed, (removed, unknown), list_page.REVIEW_UNAVAILABLE)):
            with self.subTest(expected=expected):
                self.assertEqual(list_page.review_summary(replace(record, reviews=keys), {}, NOW), expected)

    def test_closed_rows_wait_for_the_status_of_their_reviews(self) -> None:
        root = self.root / "reviews"
        damaged = change_review.list_file("damaged")
        damaged.parent.mkdir(parents=True, exist_ok=True)
        _ = damaged.write_text("---\ntags: [change-review]\n")
        expected: dict[str, tuple[str, str]] = {}
        for key, status in ((f"proposal/{self.root / 'removed proposal.md'}", "Reviews done"),
                            ("damaged/C1", list_page.REVIEW_UNAVAILABLE),
                            ("sdlc/C1", list_page.REVIEW_UNAVAILABLE)):
            item = self.add("Closed work")
            _ = the_list.link(MORTY.id, item.id, (key,), source="morty")
            _ = the_list.close(MORTY.id, item.id, "The work is complete.", source="morty")
            expected[f"{MORTY.id}/{item.id}"] = (list_page.review_version(list_records.load(MORTY.id, item.id)), status)
        rows = list_page.render_closed_rows(root).decode()
        updates = list_page.render_closed_review_updates(root, staff.snapshot())
        self.assertEqual(rows.count("Checking linked reviews…"), len(expected))
        self.assertNotIn(f">{list_page.REVIEW_UNAVAILABLE}<", rows)
        for key, (version, status) in expected.items():
            with self.subTest(status=status):
                self.assertIn(f'data-closed-review-version="{version}"', rows)
                self.assertIn(f'<template data-list-review-key="{key}" data-list-review-version="{version}">'
                              + f'<span data-list-review-summary>{status}</span></template>', updates)
        with patch.object(the_list, "projected_import", return_value=True):
            imported = list_page.render_closed_rows(root).decode()
        self.assertEqual(imported.count(f"<small>{list_page.REVIEW_UNAVAILABLE}</small>"), 1)

    def test_linked_change_card_uses_the_last_row_for_its_key(self) -> None:
        item, _, status = self.linked_change_records()
        key = 'sdlc/C1'
        current = review_page.read_linked_changes(status.root, {key}, staff.snapshot(), zone=user_zone())[key]
        source = current.source
        assert isinstance(source, review_items.ChangeSource)
        old_check = 'Check the earlier version.'
        earlier = replace(current, source=replace(source, row={**source.row, 'How to check': old_check}))
        _ = change_page.console_folder(status.root)
        with patch.object(review_items, 'change_items', return_value=[earlier, current]) as read:
            body = list_page.linked_change_card(status.root, f'{MORTY.id}/{item.id}', key)
        read.assert_called_once()
        self.assertIn(source.row['How to check'], body)
        self.assertNotIn(old_check, body)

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
            list_records.EtaRange(NOW + timedelta(days=1), NOW + timedelta(days=2)),
            past, future, list_records.EtaDescription(text.strip()),
            list_records.EtaRange(past, future), list_records.EtaRange(past - timedelta(hours=1), past),
            list_records.EtaDescription("After build " + "0123456789abcdef" * 10),
            datetime(2026, 11, 20, 8, 30, tzinfo=UTC), future,
            datetime(2026, 12, 3, 8, 30, tzinfo=UTC),
            date(2026, 11, 20), NOW.date(), NOW.date() - timedelta(days=1), list_records.EtaStatus.NO_ETA_YET,
        ), start=1):
            item = self.add(f"ETA example {number}", number=number, next_check=future if number == 3 else past)
            _ = the_list.update(MORTY.id, item.id, {"eta": eta}, source="morty")
            if number == 8:
                _ = the_list.park(MORTY.id, item.id, datetime(2026, 11, 20, 14, tzinfo=UTC), source="nate")
            if number == 9:
                _ = the_list.update(MORTY.id, item.id, {"marks": frozenset({list_records.ItemMark.PAUSED})}, source="morty")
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
        for number, source, name in ((125, list_records.PAGE_SOURCE, "nate"), (126, "morty", "morty")):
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
 if(path==='/console/for-you.html') return new Promise(()=>{});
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
            _ = the_list.park(MORTY.id, item.id, list_records.ParkUntilDelivered.DELIVERED, source="nate")
            _ = the_list.update(MORTY.id, item.id, {"state": list_records.ItemState.DELIVERED}, source="morty")
        for number in range(25, 31):
            _ = self.add(f"Working item {number}", number=number)
        markup = self.render_card_fixture(root, include_counts=False)
        self.assertRegex(markup.decode(), r'data-filter-value="delivered"[^>]*data-filter-count="24"')
        initial = page_frame.with_owner(markup, "list", MORTY, staff.StaffSnapshot((MORTY,)),
                                        new_item_dialog.render).decode()
        _ = self.add("A Working item after the send", number=31)
        fresh = self.render_card_fixture(root, include_counts=False).decode()
        setup = "<script>" + DELIVERED_SEEN_FETCH_STUB + r"""
const owner=__OWNER__,fresh=__FRESH__;
let reads=0;
window.setInterval=()=>0;
window.fetch=withDeliveredSeenResponse(async (path,options={})=>{
 if(path===location.pathname){
  if(options.method==='POST') return Response.json({});
  reads++;
  return new Response(fresh);
 }
 const request=new URL(path,location.href);
 if(request.search==='?page=list') return Response.json({token:'fixture',page_owner:owner,recipients:[{id:owner,name:'morty'}]});
 if(options.body && JSON.parse(options.body).page_capture) return Response.json({});
 return Response.json({id:'Q1',key:'fixture-review-key'});
});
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
    def test_browser_new_item_repeated_send_refreshes_without_revealing_the_saved_row(self) -> None:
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
 if(String(path).endsWith('/confirm')) return Response.json({});
 if(path===location.pathname) return new Response(fresh);
 if(new URL(path,location.href).search==='?page=list')
  return Response.json({token:'fixture',page_owner:owner,recipients:[{id:owner,name:'morty'}]});
 const payload=JSON.parse(options.body);
 if(payload.page_capture){
  captures.push(payload.capture_key);
  return new Promise(()=>{});
 }
 sends.push(payload);
 if(sends.length<=2) return Response.json({});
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
  const cancel=dialog.querySelector('[data-cancel]'),close=dialog.querySelector('[data-close]');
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
  send.click();
  for(let attempt=1;attempt<=2;attempt++){
   await until(dialog,()=>sends.length===attempt && dialog.open && send.textContent==='Sending…' && !close.disabled,
               'the wait after send '+attempt);
   check(send.disabled && cancel.disabled && !cancel.hidden && dialog.querySelector('.new-item-error').hidden &&
         dialog.querySelector('[data-later-draft]').hidden && words.readOnly && words.value==='The first Send',
         'A failed send shows no error, turns Cancel off and locks the words.');
   if(attempt===1){address=location.href;top=scrollY;}
   else check(location.href===address && scrollY===top,'A repeated Send keeps the List address and scroll position.');
  }
  check(top>0,'The List has scrolled before the last Send.');
  const row=()=>document.querySelector('[data-list-item][data-key="'+CSS.escape(savedKey)+'"]');
  await until(document.body,()=>row() && !row().hidden,'the saved row');
  await frame();
  // The screenshot goes in its own request. The words do not wait for it.
  check(captures.length && captures.every(Boolean) &&
        sends.length===3 && sends.every(send=>JSON.stringify(send)===JSON.stringify(sends[0])),
        'Both repeated sends use the original draft.');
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
            _ = self.add(title, marks=frozenset({list_records.ItemMark.NEEDS_ME}))
        _ = self.add("Deploy gamma", marks=frozenset({list_records.ItemMark.NEEDS_ME}), owner=OTHER.id)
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
        self.assertEqual(list_records.load(MORTY.id, hidden.id), hidden)
        self.assertEqual(list_records.load(MORTY.id, visible.id), visible)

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

    def test_stored_actions_show_no_save_error_while_they_wait(self) -> None:
        from scripts.review_links import accounts_page, alerts_page, for_you_page, images, pause_actions, setting_controls

        scripts = (list_page.SCRIPT, list_page.WORK_SCRIPT, review_page.SCRIPT, review_page.CARD_VIEW_SCRIPT,
                   change_browser.SCRIPT, for_you_page.STOPS_SCRIPT, new_item_dialog.SCRIPT, images.SCRIPT,
                   accounts_page.SCRIPT, alerts_page.SCRIPT, settings_page.SCRIPT, setting_controls.SCRIPT,
                   pause_actions.SCRIPT, page_frame.PAGE_SAVE_SCRIPT, page_frame.HELD_SEND_SCRIPT)
        for script in scripts:
            for line in script.splitlines():
                self.assertNotIn("Not saved", line)
                self.assertNotIn("The save can still finish.", line)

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

    def test_the_change_record_warning_box_shows_only_while_the_alert_is_active(self) -> None:
        _ = self.fixture_items()
        quiet = self.render_card_fixture(self.root / "reviews").decode()
        self.assertNotIn('data-page-warning', quiet)
        words = "2 finished changes are missing from their List items (2608, 2610), so you cannot check them there. morty is fixing this."
        with patch.object(change_record_alert, "studio_line", return_value=words):
            active = self.render_card_fixture(self.root / "reviews").decode()
        self.assertLess(active.index('data-page-warning'), active.index('<h1 class="page-title">'))
        self.assertIn(f'<b>Warning</b><span>{html.escape(words)}</span></div>', active)

    @unittest.skipUnless(shutil.which("google-chrome") or shutil.which("firefox"),
                         "Chrome or Firefox is required to check the Studio view.")
    def test_browser_studio_restores_and_switches_the_org_chart_view(self) -> None:
        item = self.add("Check the Studio view", number=41)
        root = self.root / "reviews"
        markup = self.render_card_fixture(root, include_counts=False).decode()
        org_markup = page_frame.complete_detail(org_chart.fragment(root, OWNER.id).encode()).decode()
        setup = '''<script>
localStorage.setItem('studio-view','org-chart');
const studioTestFetch=window.fetch.bind(window);
let cutChart=false;
window.fetch=(path,options)=>new URL(path,location.href).searchParams.has('org-chart')
 ? Promise.resolve({ok:true,text:async()=>cutChart ? ORG_MARKUP.slice(0,-1) : ORG_MARKUP})
 : studioTestFetch(path,options);
</script>'''.replace('ORG_MARKUP', json.dumps(org_markup).replace('<', r'\u003c'))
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
  check(parts.length===3 && parts.every(hidden) && !hidden(chart) && !hidden(button('org-chart')) &&
   shown('org-chart') && !shown('list'),'The saved Org chart hides the List and keeps the switch visible.');
  checkSwitch();
  button('list').click();
  check(parts.every(node=>!hidden(node)) && hidden(chart) && shown('list') && !shown('org-chart'),
   'List restores the rows and controls.');
  checkActiveView('list');
  checkSwitch();
  const oldChart=chart.firstElementChild;
  cutChart=true;
  button('org-chart').click();
  await new Promise(resolve=>setTimeout(resolve,0));
  check(oldChart && chart.firstElementChild===oldChart,'A cut read keeps the displayed chart and queue.');
  cutChart=false;
  button('list').click();
  button('org-chart').click();
  await new Promise(resolve=>setTimeout(resolve,0));
  check(chart.firstElementChild!==oldChart,'A complete read installs the chart.');
  check(parts.every(hidden) && !hidden(chart) && localStorage.getItem('studio-view')==='org-chart',
   'The Org button hides the rows and saves the view.');
  checkActiveView('org-chart');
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
</script>'''.replace('ITEM_KEY', json.dumps(list_page.ListRecord(MORTY.id, item).key))
        if shutil.which("google-chrome"):
            for width in (1366, 390):
                with self.subTest(browser="Chrome", width=width):
                    self.browser_actions(markup, setup, probe, window_size=(width, 900))
        if shutil.which("firefox"):
            with self.subTest(browser="Firefox"):
                page = markup.replace('<head>', '<head>' + setup, 1).replace('</body>', probe + '</body>')
                self.assertEqual(firefox_probe_results(page.encode()), [[]])

    @unittest.skipUnless(shutil.which("google-chrome"), "Chrome is required to check the org chart actions.")
    def test_browser_org_chart_actions_change_at_the_press_and_roll_back_on_failure(self) -> None:
        text = (conf.repository_root() / "config/workflow.conf").read_text(encoding="utf-8")
        text = text.replace("states.working.shown=Working", "states.working.shown=In progress")
        _ = conf.path("workflow").write_text(text, encoding="utf-8")
        _ = self.add("Check the new row", list_records.ItemState.NEW, number=51)
        for title, number in (("First queued", 52), ("Second queued", 53)):
            queued = self.add(title, list_records.ItemState.NEW, number=number)
            _ = the_list.queue_item(MORTY.id, queued.id, top=False, source="nate")
        root = self.root / "reviews"
        markup = self.render_card_fixture(root, include_counts=False).decode()
        org_markup = page_frame.complete_detail(org_chart.fragment(root, OWNER.id).encode()).decode()
        setup = '''<script>
localStorage.setItem('studio-view','org-chart');
localStorage.setItem('studio-org-person',OWNER_ID);
const studioTestFetch=window.fetch.bind(window);
window.orgTest={chartFails:false,save:null,pause:null};
const refused=reason=>Response.json({reason},{status:409});
window.fetch=(path,options)=>{
 const url=new URL(path,location.href);
 if(url.searchParams.has('org-chart')) return Promise.resolve(orgTest.chartFails
  ? {ok:false,status:503,text:async()=>''} : {ok:true,text:async()=>ORG_MARKUP});
 if(options?.method==='POST' && url.pathname==='/console/pause-actions.json')
  return orgTest.pause.then(()=>refused('The pause failed.'));
 if(options?.method==='POST') return orgTest.save.then(()=>refused('The queue save failed.'));
 return studioTestFetch(path,options);
};
</script>'''.replace('ORG_MARKUP', json.dumps(org_markup).replace('<', r'\u003c')).replace('OWNER_ID', json.dumps(OWNER.id))
        probe = r'''<script>
(async()=>{
 const failures=[];
 const check=(ok,message)=>{if(!ok) failures.push(message);};
 const chart=document.querySelector('[data-org-view]');
 const until=async test=>{for(let tries=0;tries<300 && !test();tries++) await new Promise(resolve=>setTimeout(resolve,10));return test();};
 const settle=()=>new Promise(resolve=>setTimeout(resolve,50));
 const gate=()=>{let release;const promise=new Promise(resolve=>release=resolve);return {promise,release};};
 const part=node=>node?.closest('[data-org-part]')?.dataset.orgPart;
 const queued=()=>[...chart.querySelectorAll('[data-org-part="Queued"] [data-org-row]')].map(node=>node.dataset.orgRow);
 try{
  check(await until(()=>chart.querySelector('.org-queue [data-org-part="New"]')),'The open queue has a New row.');
  let save=gate();orgTest.save=save.promise;
  const id=chart.querySelector('[data-org-part="New"] [data-org-row]').dataset.orgRow;
  const row=()=>chart.querySelector('[data-org-row="'+id+'"]');
  row().querySelector('[data-org-action="queue-top"]').click();
  check(part(row())==='Queued' && queued()[0]===id,'Top of queue moves the row at the press.');
  save.release();
  check(await until(()=>part(row())==='New'),'A failed save puts the row back.');
  check(await until(()=>chart.querySelector('[data-org-error]')?.textContent==='The queue save failed.'),
   'The queue head shows the save failure.');
  await settle();
  save=gate();orgTest.save=save.promise;
  row().querySelector('[data-org-action="queue-start"]').click();
  check(part(row())==='Working' && chart.querySelector('[data-org-part="Working"] h3')?.textContent==='In progress',
   'Start now creates the Working section with the configured heading.');
  save.release();
  check(await until(()=>part(row())==='New'),'A failed start restores the New row.');
  await settle();
  save=gate();orgTest.save=save.promise;
  const order=queued();
  chart.querySelector('[data-org-row="'+order[0]+'"] [data-org-grip]')
   .dispatchEvent(new KeyboardEvent('keydown',{key:'ArrowDown',bubbles:true,cancelable:true}));
  check(queued()[1]===order[0],'ArrowDown moves the row at the press.');
  save.release();
  check(await until(()=>queued()[0]===order[0]),'A failed move puts the row back.');
  await settle();
  const pause=gate();orgTest.pause=pause.promise;
  const control=()=>chart.querySelector('[data-pause-member="'+OWNER_ID+'"]');
  const before=control().getAttribute('aria-checked');
  const disabled=()=>[...chart.querySelectorAll('[data-pause-member]')].map(node=>node.disabled);
  const enabled=disabled();
  control().click();
  check(control().getAttribute('aria-checked')!==before,'The switch changes at the press.');
  check(JSON.stringify(disabled())===JSON.stringify(enabled),'A switch press disables no other switch.');
  pause.release();
  check(await until(()=>control().getAttribute('aria-checked')===before),'A failed pause puts the switch back.');
  check(await until(()=>chart.querySelector('[data-org-pause-error]')?.textContent==='The pause failed.'),
   'The chart shows the pause failure.');
  await settle();
  const other=[...chart.querySelectorAll('[data-org-person]')].find(node=>node.dataset.orgPerson!==OWNER_ID);
  check(other,'The chart has a second person.');
  orgTest.chartFails=true;
  const owner=()=>chart.querySelector('[data-org-person="'+OWNER_ID+'"]');
  other.click();
  check(!chart.querySelector('.org-queue') && owner().getAttribute('aria-expanded')==='false' &&
   other.getAttribute('aria-expanded')==='true','A queue press closes the old queue at once.');
  check(await until(()=>chart.querySelector('.org-queue') && owner().getAttribute('aria-expanded')==='true'),
   'A failed read opens the old queue again.');
  check(chart.querySelector('[data-org-pause-error]')?.textContent==='The queue could not be read. Try again.',
   'The chart shows the read failure.');
  orgTest.chartFails=false;
 }catch(error){failures.push(String(error));}
 const result=parent.document.createElement('p');result.id='probe-results';
 result.textContent=JSON.stringify(failures);parent.document.body.append(result);
})();
</script>'''.replace('OWNER_ID', json.dumps(OWNER.id))
        self.browser_actions(markup, setup, probe)

    def check_queue_moves(self, actions: str) -> None:
        root = self.root / "reviews"
        markup = self.render_card_fixture(root, include_counts=False).decode()
        fragment = page_frame.complete_detail(org_chart.fragment(root, OWNER.id).encode()).decode()
        setup = r'''<script>
localStorage.setItem('studio-view','org-chart');
localStorage.setItem('studio-org-person',OWNER_ID);
const studioFetch=window.fetch.bind(window),moves=[];
window.fetch=async(path,options)=>{
 if(new URL(path,location.href).searchParams.has('org-chart')) return {ok:true,text:async()=>ORG_MARKUP};
 if(options?.method==='POST'){
  if(!String(path).endsWith('/confirm')) moves.push(Object.fromEntries(new URLSearchParams(options.body)));
  return Response.json({});
 }
 return studioFetch(path,options);
};
</script>'''.replace('ORG_MARKUP', json.dumps(fragment).replace('<', r'\u003c')).replace('OWNER_ID', json.dumps(OWNER.id))
        probe = r'''<script>
(async()=>{
 const failures=[],chart=document.querySelector('[data-org-view]');
 const check=(ok,message)=>{if(!ok) failures.push(message);};
 try{
  for(let i=0;i<300 && !chart.querySelector('.org-queue');i++) await new Promise(resolve=>setTimeout(resolve,10));
  ACTIONS
 }catch(error){failures.push(String(error));}
 const result=parent.document.createElement('p');result.id='probe-results';
 result.textContent=JSON.stringify(failures);parent.document.body.append(result);
})();
</script>'''.replace('ACTIONS', actions)
        self.browser_actions(markup, setup, probe)

    @unittest.skipUnless(shutil.which("google-chrome"), "Chrome is required to move queue rows.")
    def test_browser_queue_moves_stop_before_a_plan(self) -> None:
        _ = self.add("First", list_records.ItemState.QUEUED, number=51)
        _ = self.add("Second", list_records.ItemState.QUEUED, number=52)
        plan = self.add("Prepare the release", list_records.ItemState.QUEUED, number=53)
        _ = self.add("New task", list_records.ItemState.NEW, number=54)
        store = list_records.item_store(MORTY.id)
        with store.locked():
            the_list.save_item(store, replace(plan, item_type=list_records.ItemType.PLAN))
        list_settings.write_model(list_records.folder(MORTY.id), list_settings.Model.NEW)
        self.check_queue_moves(r'''
  const list=chart.querySelector('[data-org-part="Queued"] ol');
  const order=()=>[...list.children].map(node=>node.dataset.orgRow).join(',');
  const [first,last]=list.querySelectorAll('[data-org-grip]');
  const down=grip=>grip.dispatchEvent(new KeyboardEvent('keydown',{key:'ArrowDown',bubbles:true,cancelable:true}));
  down(last);
  check(order()==='L51,L52,L53' && !moves.length,'The last item must stay in place without a save.');
  down(first);
  check(order()==='L52,L51,L53' && moves.length===1 && moves[0].words==='','Arrow Down must send an empty target.');
  // A synthetic pointer has no capture in the browser.
  last.setPointerCapture=()=>{};
  const pointer=(type,y)=>last.dispatchEvent(new PointerEvent(type,{bubbles:true,clientY:y,pointerId:1}));
  pointer('pointerdown',last.getBoundingClientRect().top);
  pointer('pointermove',list.lastElementChild.getBoundingClientRect().bottom+10);
  pointer('pointerup',0);
  check(order()==='L51,L52,L53' && moves.length===2 && moves[1].words==='','The drop must end before the Plan.');
  chart.querySelector('[data-org-action="queue-bottom"]').click();
  check(order()==='L51,L52,L54,L53','Bottom of queue must keep the Plan last.');
''')

    @unittest.skipUnless(shutil.which("google-chrome"), "Chrome is required to check queue sections.")
    def test_browser_queue_opens_before_scheduled(self) -> None:
        _ = self.add("New task", list_records.ItemState.NEW)
        list_settings.write_model(list_records.folder(MORTY.id), list_settings.Model.NEW)
        _ = the_list.add(MORTY.id, "Check the page", owner=OWNER.id, source="nate", changes={
            "item_type": list_records.ItemType.SCHEDULED, "state": list_records.ItemState.SCHEDULED,
            "schedule": list_records.ScheduledRun(NOW + timedelta(days=1), "Check the page")})
        self.check_queue_moves(r'''
  chart.querySelector('[data-org-action="queue-bottom"]').click();
  const parts=[...chart.querySelectorAll('[data-org-part]')].map(node=>node.dataset.orgPart);
  check(parts.join(',')==='Queued,Scheduled,New','Queued must open before Scheduled.');
''')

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

    @unittest.skipUnless(shutil.which("google-chrome"), "Chrome is required to check the first refresh.")
    def test_browser_reads_the_new_version_at_once_when_the_first_page_is_old(self) -> None:
        _ = self.add("Read the kept page", number=1)
        current = self.render_card_fixture(self.root / "reviews", include_counts=False).decode().replace(
            "data-page-facts ", 'data-page-facts data-studio-etag="W/&quot;first&quot;" ', 1)
        old = current.replace("data-page-facts ", "data-page-facts data-studio-old ", 1)
        setup = r"""<script>
window.pageReads=[];
const fixtureFetch=window.fetch;
window.fetch=(path,options)=>{
 if(path!==location.pathname) return Promise.resolve(Response.json({}));
 pageReads.push(new Headers(options.headers).get('If-None-Match'));
 return Promise.resolve(new Response(REPLY,{status:STATUS,headers:{ETag:'W/"first"'}}));
};
</script>"""
        probe = r"""<script>
addEventListener('load',async()=>{
 const failures=[];
 for(let i=0;i<50 && pageReads.length<EXPECTED;i++) await new Promise(resolve=>setTimeout(resolve,20));
 await new Promise(resolve=>setTimeout(resolve,200));
 if(JSON.stringify(pageReads)!==JSON.stringify(Array(EXPECTED).fill('W/"first"'))) failures.push('Page reads: '+JSON.stringify(pageReads));
 for(let i=0;i<500 && document.querySelector('[data-studio-old]');i++) await new Promise(resolve=>setTimeout(resolve,20));
 if(document.querySelector('[data-studio-old]')) failures.push('The page that the server confirms still has the old mark.');
 const result=document.createElement('p');
 result.id='probe-results';result.textContent=JSON.stringify(failures);document.body.append(result);
});
</script>"""
        same_page = json.dumps(current).replace("</", "<\\/")
        for state, markup, reads, status, reply in (
                ("old, not changed", old, 1, 304, "null"), ("old, sent again", old, 1, 200, same_page),
                ("current", current, 0, 304, "null")):
            with self.subTest(page=state):
                self.browser_actions(markup, setup.replace("STATUS", str(status)).replace("REPLY", reply),
                                     probe.replace("EXPECTED", str(reads)))

    @unittest.skipUnless(shutil.which("google-chrome"), "Chrome is required to check Studio drafts.")
    def test_browser_studio_keeps_words_after_another_session_closes_the_item(self) -> None:
        for action in ('delete', 'tell', 'park', 'schedule'):
            with self.subTest(action=action):
                self.browser_action_sequence(r'''
 const initial=document.querySelector('[data-list]'),key=row.dataset.key;
 const current=()=>document.querySelector('[data-list-item][data-key="'+CSS.escape(key)+'"]');
 const field=form.elements.words;
 field.value='Keep this note.';
 field.dispatchEvent(new Event('input',{bubbles:true}));
 const page=new DOMParser().parseFromString(listSnapshot(),'text/html');
 const closed=page.querySelector('[data-list-item]');
 closed.dataset.state='Closed';
 page.querySelector('[data-list]').dataset.closedRows=JSON.stringify([{...closed.dataset,replyChip:'closed'}]);
 closed.remove();
 refreshMarkup=studioFixtureMarkup(page.documentElement);
 dispatchEvent(new MessageEvent('message',{source:parent,origin:location.origin,data:'console-shown'}));
 await waitForAction(()=>!initial.isConnected);
 check(current() && recordIsOpen(current()) && !current().hidden,'Keep the open card.');
 const words=()=>recordDetails(current()).querySelector('textarea[name="words"]');
 check(words().value==='Keep this note.','Keep the words.');
 check(words().form.querySelector('[value=question]').disabled,'A closed item takes no new Ask.');
 check(!words().form.querySelector('[value=tell]').disabled,'The open card can still tell the words.');
 const status=words().form.querySelector('[data-send-status]'),close=words().form.querySelector('[value=remove]');
 check(!status.hidden && status.textContent==='This item is closed.','The old card says that the item is closed.');
 showActionFailure(status);
 check(!close.disabled,'The old card still has Close item.');
 close.click();
 check(!requests.length && !status.hidden && status.textContent==='This item is closed.','The press says why it sends nothing.');
 current().querySelector('.list-toggle').click();
 await flush();
 check(current() && !current().hidden,'Keep the collapsed row.');
 current().querySelector('.list-toggle').click();
 await waitForAction(()=>words());
 check(words().value==='Keep this note.','Restore the words.');
 const action='ACTION';
 if(action!=='delete'){
  const currentForm=words().form;
  let instruction;
  if(action==='tell'){
   check(!currentForm.querySelector('[value=tell]').disabled,'Tell stays available.');
   submit('tell',currentForm);
  }else{
   currentForm.querySelector('[data-later-toggle]').click();
   if(action==='schedule'){
    if(currentForm.querySelector('[data-later-custom]').hidden) currentForm.querySelector('[data-later-choose]').click();
    instruction=currentForm.querySelector('[data-schedule-words]');
    currentForm.elements.until.value='2030-11-30T09:00';
    currentForm.elements.until.dispatchEvent(new Event('input',{bubbles:true}));
    instruction.value='Check tomorrow.';
    instruction.dispatchEvent(new Event('input',{bubbles:true}));
    currentForm.querySelector('[value=park]').click();
   }else currentForm.querySelector('[data-later-preset=soon]').click();
  }
  check(requests.at(-1)?.get('action')===action,'Send '+action+' on a closed item.');
  check(requests.at(-1)?.get(action==='schedule'?'schedule_words':'words')===
   (action==='schedule'?'Check tomorrow.':'Keep this note.'),'Send the selected words.');
  if(action==='schedule'){
   finishPost({state:'saved',applied:false,words_saved:true});
   await waitForAction(()=>!instruction.value);
   check(words()?.value==='Keep this note.','The separate feedback stays.');
  }
 }else{
  words().value='';
  words().dispatchEvent(new Event('input',{bubbles:true}));
  await waitForAction(()=>!current());
 }
'''.replace('ACTION', action), reduced_motion=True, add_item=action == 'delete')

    @unittest.skipUnless(shutil.which("google-chrome"), "Chrome is required to check Studio drafts.")
    def test_studio_shows_a_closed_item_as_closed_while_it_keeps_the_draft(self) -> None:
        item = self.add("Keep a note when the item closes", number=2)
        opened = self.add("Keep the open card when the item closes", number=3)
        _ = self.enterContext(patch.object(settings_page, "studio_shows_closed", return_value=False))
        with self.studio_review_server() as origin:
            self.open_studio_review_fixture(origin)
            self.studio_review_check("""
 const original=window.fetch;
 // These picture uploads do not end before the test ends the first one with savePicture.
 window.fetch=(path,options)=>path==='/console/pasted-image' ? new Promise(done=>{window.savePicture??=done;}) : original(path,options);
 const paste=box=>{
  const clipboardData=new DataTransfer();
  clipboardData.items.add(new File(['picture'],'screen.png',{type:'image/png'}));
  box.dispatchEvent(new ClipboardEvent('paste',{clipboardData,bubbles:true,cancelable:true}));
 };
 const field=(await openRow(row(2))).querySelector('textarea[name=words]');
 field.value='Keep the delivery note.';
 field.dispatchEvent(new Event('input',{bubbles:true}));
 paste(field);
 row(2).querySelector('.list-toggle').click();
 const open=(await openRow(row(3))).querySelector('textarea[name=words]');
 open.value='Keep the open note.';
 open.dispatchEvent(new Event('input',{bubbles:true}));
 check(!open.form.querySelector('[value=question]').disabled,'An open item takes a question.');
 paste(open);
 open.focus();
 open.setSelectionRange(4,4);
""")
            for closed in (item, opened):
                _ = the_list.close(MORTY.id, closed.id, "The work is complete.", source="morty")
            self.studio_review_check("""
 // The three limits together stay below the 20 s limit of a browser command.
 const limit=message=>new Promise(done=>setTimeout(done,4500)).then(message);
 const old=recordDetails(row(3)).querySelector('[data-feedback-form]'),picture=old.querySelector('[data-upload=pending]');
 window.postMessage('console-shown',location.origin);
 const notes=()=>recordDetails(row(3)).querySelectorAll('[data-closed-note]');
 await until(()=>notes().length,limit(()=>'The open card does not say that the item is closed.'));
 check(notes().length===1 && notes()[0].textContent.startsWith('This item is closed. '),'Say once that the item is closed.');
 check(recordIsOpen(row(3)) && !row(3).hidden,'Keep the card open.');
 check(recordDetails(row(3)).contains(picture),'The closed card shows the picture that is not saved.');
 picture?.querySelector('button').click();
 const kept=recordDetails(row(3)).querySelector('[data-feedback-form]');
 check(kept.elements.words.value==='Keep the open note.','Keep the words in the open card.');
 check(kept!==old && document.activeElement===kept.elements.words && kept.elements.words.selectionStart===4,'Keep the caret in the words.');
 check(kept.querySelector('[data-send-status]').hidden,'The note is the only text about the close.');
 check(kept.querySelector('[value=question]').disabled,'A closed item takes no new Ask.');
 check(!kept.querySelector('[value=tell]').disabled,'The words in the open card can go.');
 await until(()=>row(2)?.dataset.state==='Closed',limit(()=>'The collapsed row does not become Closed during the upload.'));
 const words='Keep the delivery note.\\nImage: /pictures/0123456789abcdef0123.png\\n';
 savePicture({ok:true,json:async()=>({path:'/pictures/0123456789abcdef0123.png'})});
 await new Promise(done=>setTimeout(done));
 check(document.querySelectorAll('[data-list-item][data-number="2"]').length===1,'Show the item once.');
 row(2).querySelector('.list-toggle').click();
 const closedForm=()=>recordDetails(row(2))?.querySelector('[data-feedback-form]');
 await until(closedForm,limit(()=>'The closed card does not open with its words.'));
 const form=closedForm();
 check(form.elements.words.value===words,'Keep the words and the picture.');
 check(form.querySelector('[data-paste-image-name="0123456789abcdef0123.png"]'),'Show the picture.');
 check(!form.querySelector('[value=remove]'),'A closed item has no Close item button.');
 check(!form.querySelector('[value=tell]').disabled,'The words can go.');
""")

    def upload_picture_in_collapsed_card(self) -> None:
        """Leave a picture upload in the collapsed card of item 2. The test ends it with savePicture."""
        self.studio_review_check(r"""
 window.within=(work,message)=>Promise.race([work,
  new Promise((_,fail)=>setTimeout(()=>fail(new Error(message())),4500))]);
 const field=(await within(openRow(row(2)),()=>'The card of item 2 does not open.')).querySelector('textarea[name=words]');
 field.value='Keep the delivery note.';
 field.dispatchEvent(new Event('input',{bubbles:true}));
 const original=window.fetch;
 window.fetch=(path,options)=>path!=='/console/pasted-image' ? original(path,options) : new Promise(done=>uploadStarted(done));
 // Paste a picture, and return the function that ends its upload.
 window.pastePicture=async(box,path='/pictures/0123456789abcdef0123.png')=>{
  const started=new Promise(ready=>{window.uploadStarted=ready;});
  const clipboardData=new DataTransfer();
  clipboardData.items.add(new File(['picture'],'screen.png',{type:'image/png'}));
  box.dispatchEvent(new ClipboardEvent('paste',{clipboardData,bubbles:true,cancelable:true}));
  const end=await within(started,()=>'The upload does not start.');
  return ()=>end({ok:true,json:async()=>({path})});
 };
 window.savePicture=await pastePicture(field);
 window.picture=recordDetails(row(2)).querySelector('[data-upload=pending]');
 row(2).querySelector('.list-toggle').click();
 await within(until(()=>!recordIsOpen(row(2)) && picture.isConnected),
  ()=>'The collapsed card does not keep the upload. Open: '+recordIsOpen(row(2))+'. Picture: '+picture?.isConnected);
 window.pictureIsInTheOpenCard=()=>{
  row(2).querySelector('.list-toggle').click();
  return within(until(()=>recordIsOpen(row(2)) && recordDetails(row(2)).contains(picture)),()=>'The new card does not show the upload.');
 };
 // Open the card again as a user does, and compare the draft with the words and the saved picture.
 // A refresh can replace the row, so each step reads the row again.
 window.savedPictureFailure=async(expected='Keep the delivery note.\nImage: /pictures/0123456789abcdef0123.png\n')=>{
  if(!recordIsOpen(row(2))) row(2).querySelector('.list-toggle').click();
  const box=()=>recordDetails(row(2))?.querySelector('textarea[name=words]');
  await within(until(()=>recordIsOpen(row(2)) && box() && !recordDetails(row(2)).querySelector('[data-old-detail]')),
   ()=>'The card of item 2 does not open again with its current detail.');
  const words=box().value;
  return words===expected ? '' :
   'The draft lost the picture. The draft is '+JSON.stringify(words)+'.';
 };
""")

    @unittest.skipUnless(shutil.which("google-chrome"), "Chrome is required to check Studio drafts.")
    def test_studio_keeps_an_upload_when_the_row_of_its_collapsed_card_changes(self) -> None:
        item = self.add("Keep the picture", number=2)
        # The kept parts of the page name the refresh path. Focus in the row stops the short path, and a new row stops both patches.
        for path, focus, adds_row, kept in (("the short path", False, False, "list and header"),
                                            ("patchStudioList", True, False, "list"),
                                            ("the full replacement", False, True, "nothing")):
            with self.subTest(path=path), self.studio_review_server() as origin:
                self.open_studio_review_fixture(origin)
                self.upload_picture_in_collapsed_card()
                self.studio_review_check("""
 window.shownList=document.querySelector('[data-list]');
 window.shownHeader=shownList.querySelector('table[aria-label="The List"]').tHead;
 document.activeElement.blur();
 if(FOCUS) row(2).querySelector('.list-toggle').focus();
""".replace("FOCUS", json.dumps(focus)))
                title = f"Changed by {path}"
                _ = the_list.update(MORTY.id, item.id, {"title": title}, source="morty")
                if adds_row:
                    _ = self.add("Change the row order", number=3)
                self.studio_review_check("""
 window.postMessage('console-shown',location.origin);
 const title=()=>row(2)?.querySelector('[data-label="Item"] strong').textContent;
 await within(until(()=>title()===TITLE),()=>'The row does not change. Its title is '+title()+'.');
 const kept=!shownList.isConnected ? 'nothing' : shownHeader.isConnected ? 'list and header' : 'list';
 check(kept===KEPT,'The refresh used another path. It kept '+kept+'.');
 if(kept==='nothing') await pictureIsInTheOpenCard();
 savePicture();
 await new Promise(done=>setTimeout(done));
 const failure=await savedPictureFailure();
 check(!failure,failure);
""".replace("TITLE", json.dumps(title)).replace("KEPT", json.dumps(kept)))

    @unittest.skipUnless(shutil.which("google-chrome"), "Chrome is required to check Studio drafts.")
    def test_open_card_keeps_an_upload_when_its_item_closes_with_an_unread_reply(self) -> None:
        item = self.add("Keep the picture", number=2)
        with self.studio_review_server() as origin:
            self.open_studio_review_fixture(origin)
            self.studio_review_check("window.card=()=>recordDetails(row(2));await openRow(row(2));" + UPLOAD_STARTS)
            _ = self.close_with_unread_reply(item)
            self.studio_review_check("window.postMessage('console-shown',location.origin);"
                                     + UPLOAD_STAYS.replace('NEW_CONTENT', json.dumps('Reply 1.')))

    @unittest.skipUnless(shutil.which("google-chrome"), "Chrome is required to check Studio drafts.")
    def test_question_card_keeps_an_upload_when_a_refresh_brings_a_new_detail(self) -> None:
        item = self.studio_team_question()
        with self.studio_review_server() as origin:
            self.open_studio_review_fixture(origin)
            self.studio_review_check("""
 window.card=()=>recordDetails(row(1));
 window.box=()=>card()?.querySelector('[data-studio-question-card] [data-review-form] textarea[name=feedback]');
 await openRow(row(1));
 await until(box,new Promise(done=>setTimeout(done,4500)).then(()=>'The question card does not load.'));
""" + UPLOAD_STARTS + """
 // A refresh waits while the focus is in the question card, so nate moves to the search box. The item has no message box.
 window.caretBox=()=>document.querySelector('#list-search');
 const search=caretBox();
 search.focus();
 search.value='Which layout';
 search.dispatchEvent(new Event('input',{bubbles:true}));
 search.setSelectionRange(4,4);
""")
            status = "Another session changed the status."
            _ = the_list.update(MORTY.id, item.id, {"latest_status": status}, source="morty")
            self.studio_review_check("window.postMessage('console-shown',location.origin);"
                                     + UPLOAD_STAYS.replace('NEW_CONTENT', json.dumps(status)))

    def file_unread_reply(self, item: list_records.ListItem, number: int, answered: datetime) -> None:
        """File an unread reply. It keeps the Closed row in the normal rows of the List."""
        exchange = list_exchange.Exchange(list_exchange.Source.SCOPED_REPLY, "submission/question/closed-picture",
            f"followup:{number}", list_exchange.Direction.ANSWER_TO_NATE, "Which height?", NOW, list_exchange.Nate.USER, OWNER.id,
            list_exchange.ExchangeAnswer(f"Reply {number}.", answered, list_exchange.AnswerRead.UNREAD))
        with the_list.lock_exchange_source(exchange.source_key) as source:
            _ = the_list.file_exchanges(source, (exchange,), exchange.question,
                                        linked=list_destination.ListDestination(MORTY.id, item.number),
                                        owner=OWNER.id, members=staff.snapshot())

    def close_with_unread_reply(self, item: list_records.ListItem) -> datetime:
        closed = the_list.close(MORTY.id, item.id, "The work is complete.", source="morty")
        assert isinstance(closed.updated, datetime)
        self.file_unread_reply(item, 1, closed.updated + timedelta(minutes=1))
        return closed.updated

    @unittest.skipUnless(shutil.which("google-chrome"), "Chrome is required to check Studio drafts.")
    def test_studio_keeps_an_upload_when_a_closed_row_arrives(self) -> None:
        item = self.add("Keep the picture", number=2)

        remember = """
 document.activeElement.blur();
 window.shownRow=row(2);
 window.shownVersion=document.querySelector('[data-list]').dataset.rowSearchVersion;
"""
        arrive = """
 window.postMessage('console-shown',location.origin);
 await within(until(()=>document.querySelector('[data-list]').dataset.rowSearchVersion!==shownVersion),
  ()=>'The changed item does not arrive.');
"""
        with self.studio_review_server() as origin:
            self.open_studio_review_fixture(origin)
            self.upload_picture_in_collapsed_card()
            self.studio_review_check(remember)
            closed = self.close_with_unread_reply(item)
            self.studio_review_check(arrive + """
 check(row(2)!==shownRow && row(2).dataset.state==='Closed','The Closed row does not show during the upload.');
 await pictureIsInTheOpenCard();
 savePicture();
 await new Promise(done=>setTimeout(done));
 const failure=await savedPictureFailure();
 check(!failure,failure);
 // The words keep the message box in the Closed card, so it can take one more picture.
 window.savePicture=await pastePicture(recordDetails(row(2)).querySelector('textarea[name=words]'),'/pictures/1123456789abcdef0123.png');
 window.picture=recordDetails(row(2)).querySelector('[data-upload=pending]');
 row(2).querySelector('.list-toggle').click();
 await within(until(()=>!recordIsOpen(row(2)) && picture?.isConnected),()=>'The Closed card does not keep the upload.');
""" + remember)
            self.file_unread_reply(item, 2, closed + timedelta(minutes=2))
            self.studio_review_check(arrive + r"""
 check(row(2)!==shownRow && row(2).dataset.state==='Closed','The new Closed row does not show.');
 await pictureIsInTheOpenCard();
 savePicture();
 await new Promise(done=>setTimeout(done));
 const failure=await savedPictureFailure('Keep the delivery note.\nImage: /pictures/0123456789abcdef0123.png\nImage: /pictures/1123456789abcdef0123.png\n');
 check(!failure,failure);
""")

    @unittest.skipUnless(shutil.which("google-chrome"), "Chrome is required to check Studio drafts.")
    def test_a_paste_in_the_dialog_keeps_the_picture_of_the_card(self) -> None:
        source = self.add("Open the linked item", number=1)
        _ = self.add("Keep the picture", number=2)
        _ = the_list.update(MORTY.id, source.id, {"related_to": (2,)}, source="morty")
        with self.studio_review_server() as origin:
            self.open_studio_review_fixture(origin)
            self.upload_picture_in_collapsed_card()
            self.studio_review_check(r"""
 const detail=await within(openRow(row(1)),()=>'The card of item 1 does not open.');
 detail.querySelector('[data-sequence-number="2"] [data-list-linked-card]').click();
 const shown=recordDetails(dialog.querySelector('[data-list-item]')),card=recordDetails(row(2));
 const words=shown.querySelector('textarea[name=words]');
 const uploads=place=>place.querySelectorAll('[data-upload=pending]').length;
 const names=place=>[...place.querySelectorAll('[data-paste-image-name]')].map(tile=>tile.dataset.pasteImageName[0]).join();
 const saw=()=>JSON.stringify({dialog:[uploads(shown),names(shown),words.value],card:[uploads(card),names(card)]});
 const saveSecond=await pastePicture(words,'/pictures/1123456789abcdef0123.png');
 check(uploads(shown)===2 && !uploads(card) && shown.contains(picture),'The two uploads are not in the dialog only. '+saw());
 savePicture();
 await new Promise(done=>setTimeout(done));
 check(uploads(shown)===1 && !uploads(card) && names(shown)==='0' && names(card)==='0' &&
  words.value==='Keep the delivery note.\nImage: /pictures/0123456789abcdef0123.png\n','The first picture is not saved one time. '+saw());
 const returned=new Promise(resolve=>addEventListener('popstate',resolve,{once:true}));
 close();
 await within(returned,()=>'The page does not return from the dialog.');
 await paint();
 check(uploads(card)===1 && names(card)==='0','The card does not take the second upload. '+saw());
 saveSecond();
 await new Promise(done=>setTimeout(done));
 check(!uploads(card) && names(card)==='0,1','The card does not show each picture one time. '+saw());
 const failure=await savedPictureFailure('Keep the delivery note.\nImage: /pictures/0123456789abcdef0123.png\nImage: /pictures/1123456789abcdef0123.png\n');
 check(!failure,failure);
""")

    @unittest.skipUnless(shutil.which("google-chrome"), "Chrome is required to check Studio drafts.")
    def test_item_dialog_shows_no_dead_picture_while_the_card_uploads_it(self) -> None:
        source = self.add("Open the linked item", number=1)
        _ = self.add("Keep the picture", number=2)
        _ = the_list.update(MORTY.id, source.id, {"related_to": (2,)}, source="morty")
        note = "Keep the delivery note."
        for action, words in (("close", note), ("later", note), ("tell", note), ("tell", ""), ("remove", note)):
            with (self.subTest(action=action, words=words), patch.object(change_page, "send_to_staff", return_value=change_page.DeliveryConfirmed()),
                  self.studio_review_server() as origin):
                self.open_studio_review_fixture(origin)
                self.upload_picture_in_collapsed_card()
                self.studio_review_check("""
 const field=recordDetails(row(2)).querySelector('textarea[name=words]');
 field.value+='\\nImage: /pictures/aaaaaaaaaaaaaaaaaaaa.png';
 field.dispatchEvent(new Event('input',{bubbles:true}));
 const detail=await within(openRow(row(1)),()=>'The card of item 1 does not open.');
 detail.querySelector('[data-sequence-number="2"] [data-list-linked-card]').click();
 const shown=dialog.querySelector('[data-list-item]');
 check(dialog.open && shown?.dataset.number==='2' &&
  recordDetails(shown).querySelector('textarea[name=words]')?.value.startsWith('Keep the delivery note.'),
  'The dialog does not show the draft of item 2. It shows item '+shown?.dataset.number+'.');
 const buttons=[...shown.querySelectorAll('button[aria-label="Delete image"]')];
 check(buttons.length===1,'The dialog shows '+buttons.length+' picture tiles, not only the saved picture.');
 for(const button of buttons) button.click();
 const dead=buttons.filter(button=>button.isConnected).length;
 check(!dead,'The dialog shows '+dead+' picture tiles with a delete button that does nothing.');
 check(recordDetails(shown).querySelector('textarea[name=words]').value==='Keep the delivery note.',
  'The dialog does not keep only the words after the delete.');
 const words=recordDetails(shown).querySelector('textarea[name=words]');
 const type=text=>{words.value=text;words.dispatchEvent(new Event('input',{bubbles:true}));};
 type('');
 check(!field.textLength && picture.isConnected,'The card did not delete only the words. It shows '+JSON.stringify(field.value)+'.');
 type(WORDS);
 check(field.value===(WORDS || 'Image:') && picture.isConnected,'The card lost its upload while the dialog was open.');
 const action=ACTION,image='Image: /pictures/0123456789abcdef0123.png\\n';
 if(action==='later'){
  const form=words.form;
  form.querySelector('[data-later-toggle]').click();
  if(form.querySelector('[data-later-custom]').hidden) form.querySelector('[data-later-choose]').click();
  const instruction=form.querySelector('[data-schedule-words]');
  // The first words hide the calendar. The picker closes if the focus is still there.
  instruction.focus();
  const saveInstruction=await pastePicture(instruction);
  const tile=form.querySelector('[data-upload=pending]');
  savePicture();
  await new Promise(done=>setTimeout(done));
  check(!picture.isConnected && words.value==='Keep the delivery note.\\n'+image,'The dialog does not show the picture of the card.');
  check(tile?.isConnected,'The end of the card upload deleted the picture in the instruction box.');
  saveInstruction();
  await new Promise(done=>setTimeout(done));
  check(instruction.value===image,'The instruction box does not keep its picture. It has '+JSON.stringify(instruction.value)+'.');
  return failures;
 }
 if(action==='tell' || action==='remove'){
  let sentPictures;
  const send=window.fetch;
  window.fetch=(url,options)=>{sentPictures ??= new Headers(options?.headers).get('X-Save-Pictures');return send(url,options);};
  words.form.querySelector('[value='+action+']').click();
  const cardTell=field.form.querySelector('[value=tell]');
  // A picture alone leaves no words that show the start of the Tell.
  const ended=()=>!field.textLength && sentPictures && (action==='remove' || cardTell.disabled);
  const deadline=performance.now()+10000;
  while(!ended() && performance.now()<deadline) await paint();
  if(action==='remove'){
   check(!field.textLength,'Close item did not clear the words in the card. The card shows '+JSON.stringify(field.value)+'.');
   check(sentPictures==='1','Close item in the dialog did not send the picture of the card.');
   check(!document.hasUnresolvedImagePaste(),'Close item in the dialog did not end the picture of the card.');
   return failures;
  }
  check(sentPictures==='1','The Tell in the dialog did not take the picture that uploads in the card.');
  check(!picture.isConnected && !field.value,'The Tell did not clear the draft. The card shows '+JSON.stringify(field.value)+'.');
  check(cardTell.disabled,'The Tell of the card stays on after the dialog sent its draft.');
 }
 savePicture();
 await new Promise(done=>setTimeout(done));
 const returned=new Promise(resolve=>addEventListener('popstate',resolve,{once:true}));
 close();
 await within(returned,()=>'The page does not return from the dialog. The dialog is open: '+dialog.open+'.');
 const failure=await savedPictureFailure(action==='tell' ? '' : undefined);
 check(!failure,failure);
""".replace("ACTION", json.dumps(action)).replace("WORDS", json.dumps(words)))

    @unittest.skipUnless(shutil.which("google-chrome"), "Chrome is required to check Studio drafts.")
    def test_studio_sends_the_draft_after_a_closed_item_reload(self) -> None:
        item = self.add("Keep a note across a reload", number=2)
        _ = self.enterContext(patch.object(settings_page, "studio_shows_closed", return_value=False))
        with patch.object(change_page, "send_to_staff", return_value=change_page.DeliveryConfirmed()), self.studio_review_server() as origin:
            self.open_studio_review_fixture(origin)
            self.studio_review_check("""
 const field=(await openRow(row(2))).querySelector('textarea[name=words]');
 field.value='Keep the delivery note.';
 field.dispatchEvent(new Event('input',{bubbles:true}));
""")
            self.chrome().navigate("about:blank")
            _ = the_list.close(MORTY.id, item.id, "The work is complete.", source="morty")
            self.open_studio_review_fixture(origin, "?show=all")
            self.studio_review_check("""
 await until(()=>row(2)?.dataset.state==='Closed',new Promise(done=>setTimeout(done,10000)).then(()=>
  'The closed item is not on the page. '+row(2)?.dataset.state));
 const count=document.querySelector('[data-list-count]').textContent;
 check(count.startsWith('1 of 1 items shown'),'Count the draft with Show Closed off. '+count);
 const field=(await openRow(row(2))).querySelector('textarea[name=words]');
 check(field.value==='Keep the delivery note.','The closed card restores the note.');
 const tell=field.form.querySelector('[value=tell]'),form=field.form;
 tell.click();
 await until(()=>!field.isConnected || !field.value,new Promise(done=>setTimeout(done,15000)).then(()=>
  'The sent words stay. '+JSON.stringify([tell.disabled,form.dataset.sending,form.innerText])));
""")
            saved = list_records.load(MORTY.id, item.id)
            self.assertEqual([note.words for note in the_list.feedback_requests(saved).values()
                              if note.words == "Keep the delivery note."], ["Keep the delivery note."])

        self.chrome().navigate("about:blank")
        first = self.add("First closed draft", number=3)
        second = self.add("Second closed draft", number=4)
        for number in range(5, 36):
            _ = self.add(f"Open item {number}", number=number)
        setup = "window.readClosed=loadClosedRows;window.loaded=()=>closedRowsLoaded;"
        script = list_page.SCRIPT.replace('const savedStudioTop=', setup + 'const savedStudioTop=', 1)
        with (patch.object(settings_page, "studio_shows_closed", return_value=True),
              patch.object(list_page, "SCRIPT", script), self.studio_review_server() as origin):
            self.open_studio_review_fixture(origin)
            self.studio_review_check("""
 for(const number of [3,4]){
  const field=(await openRow(row(number))).querySelector('[data-feedback-form]').elements.words;
  field.value='Delete this draft.';
  field.dispatchEvent(new Event('input',{bubbles:true}));
  row(number).querySelector('.list-toggle').click();
 }
""")
            self.chrome().navigate("about:blank")
            for target in (first, second):
                _ = the_list.close(MORTY.id, target.id, "The work is complete.", source="morty")
            self.open_studio_review_fixture(origin, "?show=all")
            self.studio_review_check("""
 const show=value=>document.querySelector('[data-filter-row="show"] [data-filter-value="'+value+'"]').click();
 for(const number of [3,4]){
  await until(()=>row(number)?.dataset.state==='Closed');
  const field=(await openRow(row(number))).querySelector('[data-feedback-form]').elements.words;
  check(field.value==='Delete this draft.','Keep the draft before deletion.');
  check(loaded()===(number===4),'Check both stages of the Closed load.');
  field.value='';
  field.dispatchEvent(new Event('input',{bubbles:true}));
  await paint();
  show('closed');
  const deadline=performance.now()+5000;
  while((!row(number) || row(number).hidden) && performance.now()<deadline) await paint();
  check(row(number) && !row(number).hidden,'The Closed filter restores item '+number);
  const count=document.querySelector('[data-list-count]').textContent;
  check(count.startsWith('3 of 34 items shown'),'Count the three closed items. '+count);
  await readClosed();
  show('all');
 }
""")

    def test_studio_resumes_a_submitted_draft_after_reload(self) -> None:
        _ = self.studio_team_question()
        list_settings.write_model(list_records.folder(MORTY.id), list_settings.Model.NEW)
        item = self.add("Keep the feedback", number=2)
        question = the_list.ask_question(MORTY.id, item.id, OWNER, "Which layout?", waits=False, request="layout")
        browser = self.chrome()
        hook = browser.command("Page.addScriptToEvaluateOnNewDocument", {"source": """
 const originalFetch=window.fetch;
 window.attempts=[];
 window.fetch=(url,options)=>{
  if(String(url).endsWith('/send-hold/'+sessionStorage.firstId)){
   window.resultRead=originalFetch(url,options);
   return window.resultRead;
  }
  if(options?.method!=='POST' || !String(url).includes('/studio')) return originalFetch(url,options);
  const id=new Headers(options.headers).get('X-Undo-Request');
  return new Promise(resolve=>attempts.push({id,send:()=>originalFetch(url,options),
   finish:accept=>resolve(accept ? originalFetch(url,options) :
    Response.json({reason:'The request changed.'},{status:400}))}));
 };
"""}, browser.session)
        self.addCleanup(browser.command, "Page.removeScriptToEvaluateOnNewDocument", hook, browser.session)
        setup = "window.openCopy=key=>showListCard(key,'Item',{key,restore:()=>{}});"
        script = list_page.SCRIPT.replace('const savedStudioTop=', setup + 'const savedStudioTop=', 1)
        with (patch.object(change_page, "send_to_staff", return_value=change_page.DeliveryConfirmed()),
              patch.object(list_page, "SCRIPT", script),
              patch.object(list_page, "WORK_SCRIPT", list_page.WORK_SCRIPT.replace(
                  'const savedStudioTop=', setup + 'const savedStudioTop=', 1)), self.studio_review_server() as origin):
            for action in ("agent", "schedule", "inline", "refused", "tell", "again", "late", "other", "elsewhere", "withdrawn"):
                with self.subTest(action=action):
                    setup = """
 const action='ACTION',twice=['again','late'].includes(action),number=action==='inline'?1:2,agent=['agent','withdrawn'].includes(action);
 const selector=agent?'[data-agent-reply]':action==='inline'?'[data-studio-question-card] [data-review-form]':'[data-feedback-form]';
 const detail=await openRow(row(number));
 if(action==='inline') await until(()=>detail.querySelector(selector));
 const form=detail.querySelector(selector);
 const edit=(field,value)=>{field.value=value;field.dispatchEvent(new Event('input',{bubbles:true}));};
 const fieldOf=target=>{
  if(action!=='schedule') return target.elements.feedback ?? target.elements.words;
  if(!target.querySelector('[data-schedule-words]')){
   target.querySelector('[data-later-toggle]').click();
   if(target.querySelector('[data-later-custom]').hidden) target.querySelector('[data-later-choose]').click();
  }
  return target.querySelector('[data-schedule-words]');
 };
 const button=agent?'[data-answer=words]':action==='schedule'?'[value=park]':action==='inline'?'[value=answer]':'[value=tell]';
 const pending=()=>Object.keys(localStorage).filter(key=>key.startsWith('console-save:'));
""".replace('ACTION',action)
                    self.chrome().navigate("about:blank")
                    _ = browser.command("Storage.clearDataForOrigin", {"origin": origin, "storageTypes": "local_storage"}, browser.session)
                    self.open_studio_review_fixture(origin)
                    self.studio_review_check(setup + """
 const field=fieldOf(form);
 if(action==='schedule') edit(form.elements.until,'2030-11-30T09:00');
 edit(field,twice?'First note across two reloads.':'Send this once.');
 form.querySelector(button).click();
 check(pending().length===1,'The browser stores the request.');
 sessionStorage.firstId=attempts[0].id;
 if(action==='other'){
  const reply=await attempts[0].send();
  check(reply.ok,'The other tab saves the note.');
  localStorage.removeItem(pending()[0]);
 }
 if(action==='elsewhere'){
  // Another tab reads and confirms the refusal before this tab reads it.
  const key=pending()[0],entry=JSON.parse(localStorage.getItem(key));
  const body=new URLSearchParams(entry.body);
  body.set('words','');
  await originalFetch(entry.path,{method:'POST',headers:entry.headers,body:String(body)});
  const path='/send-hold/'+entry.id;
  const refused=await originalFetch(path);
  check(refused.status>=400 && refused.headers.get('X-Send-Hold-Outcome')==='result','The server refuses the note.');
  sessionStorage.reason=(await refused.json()).reason;
  const confirmed=await originalFetch(path+'/confirm',{method:'POST',headers:{'X-Undo-Request':entry.id}});
  check(confirmed.ok,'The other tab confirms the refusal.');
  localStorage.removeItem(key);
 }
""")
                    self.chrome().navigate("about:blank")
                    if action == "withdrawn":
                        _ = the_list.withdraw_question(MORTY.id, item.id, OWNER, question.question_id, "We chose the layout.")
                    self.open_studio_review_fixture(origin, "?show=all")
                    if action in ("again", "late"):
                        self.studio_review_check(setup + """
 check(!fieldOf(form).value,'The pending note is separate.');
 edit(fieldOf(form),'A newer note.');
""")
                        self.chrome().navigate("about:blank")
                        self.open_studio_review_fixture(origin)
                    self.studio_review_check(setup + r"""
 if(action==='other'){
  const reply=await window.resultRead;
  check(reply?.headers.get('X-Send-Hold-Outcome')==='result','Read the saved result by request ID.');
  await paint();
  check(!attempts.length && !fieldOf(form).value,'A save in another tab stays saved.');
  return failures;
 }
 if(action==='elsewhere'){
  const reply=await window.resultRead;
  check(reply?.headers.get('X-Send-Hold-Outcome')==='result' && !reply.ok,'Read the refusal after its confirmation.');
  await openCopy(row(number).dataset.key);
  for(const current of [form,dialog.querySelector(selector)]){
   await until(()=>fieldOf(current).value);
   check(fieldOf(current).value==='Send this once.','A refusal in another tab returns the words. '+fieldOf(current).value);
   check(current.querySelector('[data-send-status]')?.textContent===sessionStorage.reason,'Show the reason of the refusal.');
  }
  check(!attempts.length,'Do not send the refused words again.');
  edit(fieldOf(dialog.querySelector(selector)),'');
  close();
  return failures;
 }
 if(action==='schedule'){
  check(!fieldOf(form)?.value,'The schedule starts empty.');
  form.querySelector('[data-later-toggle]').click();
  await paint();
 }
 await openCopy(row(number).dataset.key);
 const copy=dialog.querySelector('[data-list-item]');
 const target=action==='withdrawn'?'[data-feedback-form]':selector;
 const forms=[detail.querySelector(target),copy.querySelector(target)];
 if(action==='withdrawn') edit(forms[1].elements.words,'A newer note.');
 else if(action!=='schedule') check(fieldOf(form)?.value===(twice?'A newer note.':''),'Do not restore submitted words.');
 check(attempts.length===1 && attempts[0].id===sessionStorage.firstId,'Only the original request can run.');
 if(twice){
  edit(forms[1].elements.words,'Send the newer note.');
  forms[1].querySelector(button).click();
  check(attempts.length===2 && attempts[1].id!==attempts[0].id,'The newer note has its own request.');
  if(action==='late'){
   attempts[0].finish(false);
   await until(()=>pending().length===1);
   await paint();
  }
  attempts[1].finish(true);
 }
 attempts[0].finish(action==='tell' || action==='again');
 const deadline=performance.now()+7500;
 while(pending().length && performance.now()<deadline) await paint();
 check(!pending().length,'The server confirms the save.');
 await paint();
 if(action==='again'){
  check(attempts.length===2,'Send each request once.');
 }else if(action==='late'){
  for(const current of forms) check(fieldOf(current).value.includes('First note across two reloads.'),
   'A newer save keeps the refused words. '+fieldOf(current).value);
  edit(fieldOf(forms[1]),'');
 }else if(action==='tell'){
  check(!fieldOf(recordDetails(row(number)).querySelector(target)).value,'The saved words do not return.');
 }else{
  const newer=action==='withdrawn';
  for(const current of forms){
   const field=fieldOf(current);
   const send=current.querySelector(action==='withdrawn'?'[value=tell]':button);
   check(!current.hidden && !send.disabled,'Restore controls after a refusal.');
   check(field?.value===(newer?'A newer note.\n\n':'')+'Send this once.',
    'A refusal keeps the words in copy '+forms.indexOf(current)+'. '+field?.value);
   const notice=current.closest('[data-studio-question-card]')?.querySelector('[data-send-status]') ??
    current.querySelector(current.hasAttribute('data-agent-reply')?'[role=alert]':'[data-send-status]');
   check(!notice?.hidden && notice?.textContent==='The request changed.','Both copies report the reason.');
  }
  edit(fieldOf(forms[1]),'');
 }
 close();
""")
                    if action == "again":
                        saved = list_records.load(MORTY.id, item.id)
                        notes = [note.words for note in the_list.feedback_requests(saved).values()]
                        self.assertEqual(notes.count("First note across two reloads."), 1)
                        self.assertEqual(notes.count("Send the newer note."), 1)

    def test_studio_reloads_an_editable_question(self) -> None:
        item = self.studio_team_question()
        with self.studio_review_server() as origin:
            for first in (True, False):
                self.chrome().navigate("about:blank")
                self.open_studio_review_fixture(origin, "" if first else "#show=parked")
                self.studio_review_check("""
 check(!row(1).hidden,'The filtered page includes the question draft.');
 if(row(1).hidden) return failures;
 const detail=await openRow(row(1));
 const question=()=>detail.querySelector('[data-studio-question-card] [data-review-form]');
 await until(question);
 const field=question().elements.feedback;
 if(FIRST){
  field.value='Check the second layout.';
  field.dispatchEvent(new Event('input',{bubbles:true}));
 }else{
  check(field.value==='Check the second layout.','The question keeps the words.');
  field.value='';
  field.dispatchEvent(new Event('input',{bubbles:true}));
  check(question().querySelector('[value=question]').disabled,'The restored question reacts to edits.');
  field.value='Send the revised layout.';
  field.dispatchEvent(new Event('input',{bubbles:true}));
 }
""".replace('FIRST',json.dumps(first)))
            self.chrome().navigate("about:blank")
            _ = the_list.close(MORTY.id, item.id, "Withdraw the question.", source=DWIGHT.name,
                               assigned_to=the_list.ListCloseCaller(DWIGHT, True))
            self.open_studio_review_fixture(origin, "?show=all")
            self.studio_review_check("""
 await until(()=>row(1)?.dataset.state==='Closed');
 const detail=await openRow(row(1));
 const form=detail.querySelector('[data-feedback-form]');
 check(form?.elements.words.value==='Send the revised layout.','Move the closed question draft to Tell.');
 check(form?.querySelector('[value=tell]')?.disabled===false,'Tell can send the answer.');
""")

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
 check(document.querySelector('[data-number="1"] strong mark[data-search-match]')?.textContent==='Te',
  'The refreshed title marks the current search.');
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

    @unittest.skipUnless(shutil.which("google-chrome"), "Chrome is required for browser checks")
    def test_a_failed_question_keeps_its_reason_after_an_action_on_another_item(self) -> None:
        _ = write_config_fixture(conf.path("review_links"), "undo_seconds=0\n")
        _ = self.studio_team_question()
        for number, title in ((2, "Check the chart"), (3, "Check the report"), (4, "Check the label")):
            _ = self.add(title, number=number)
        with (patch.object(change_page, "send_question", return_value=question_outcome()),
              self.studio_review_server() as origin):
            self.open_studio_review_fixture(origin, "#show=all")
            self.studio_review_check(ASK_FROM_A_ROW)
            for number, form, other in ((1, "questionCard", 3), (2, "itemForm", 4)):
                with self.subTest(form=form):
                    self.studio_review_check(r"""
 window.reply=new Promise(resolve=>{window.refuse=()=>resolve(Response.json({reason:'Disk full.'},{status:400}));});
 await ask(NUMBER,FORM,'Which totals?');
 await ask(OTHER,itemForm,'Which date?');
 refuse();
""".replace("NUMBER", str(number)).replace("FORM", form).replace("OTHER", str(other)))
                    self.studio_wait("line().includes('Disk full.') && !document.sendActive()")
                    self.assertEqual(self.studio_evaluate("[line().startsWith('Item NUMBER: Disk full.'),line().split('Disk full.').length-1]"
                                                          .replace("NUMBER", str(number))), [True, 1])
                    # The last action of the page is now the failed question.
                    self.studio_review_check(r"""
 window.reply=Promise.resolve(Response.json({reason:'Disk full.'},{status:400}));
 await ask(NUMBER,FORM,'Which totals?');
 check(!line(),'A new question of the item ends its old reason.');
""".replace("NUMBER", str(number)).replace("FORM", form))
                    self.studio_wait("line().includes('Disk full.') && !document.sendActive()")
                    self.assertEqual(self.studio_evaluate("line().split('Disk full.').length-1"), 1)
                    self.studio_review_check("await ask(NUMBER,FORM,'Which totals?');"
                                             .replace("NUMBER", str(number)).replace("FORM", form))
                    self.studio_wait("!document.sendActive()")
                    self.assertEqual(self.studio_evaluate("line()"), "")

    @unittest.skipUnless(shutil.which("google-chrome"), "Chrome is required for browser checks")
    def test_a_question_with_a_lost_reply_says_that_the_save_is_not_confirmed(self) -> None:
        # Only the check of the save can refresh the page during this test.
        _ = write_config_fixture(conf.path("review_links"), "undo_seconds=0\npage_refresh_seconds=300\n")
        _ = self.studio_team_question()
        with (patch.object(change_page, "send_question", return_value=question_outcome()),
              self.studio_review_server() as origin):
            self.open_studio_review_fixture(origin, "#show=question")
            self.studio_review_check(ASK_FROM_A_ROW + r"""
 const request=window.fetch;
 const outcome=new Promise(resolve=>{window.settle=()=>resolve(Response.json({outcome:'saved',words_saved:true}));});
 window.fetch=async(url,options)=>{
  if(String(url)===reviewSaveFailurePath) return outcome;
  const response=await request(url,options);
  if(options?.method!=='POST' && !String(url).includes('/send-hold/')) return response;
  // The server saves the question, but its reply does not say so.
  const result=await response.clone().json().catch(()=>null);
  return result?.words_saved===true ? Response.json({}) : response;
 };
 await ask(1,questionCard,'Which totals?');
""")
            self.studio_wait("line()==='Item 1: The server did not confirm the save.'")
            self.studio_wait("shown(1)")
            self.studio_review_check("settle();")
            self.studio_wait("!line()")
            self.studio_wait("!shown(1)")

    @unittest.skipUnless(shutil.which("google-chrome"), "Chrome is required for browser checks")
    def test_an_answer_with_a_lost_reply_loses_its_reason_after_the_check(self) -> None:
        _ = write_config_fixture(conf.path("review_links"), "undo_seconds=0\npage_refresh_seconds=300\n")
        _ = self.studio_team_question()
        with self.studio_review_server() as origin:
            self.open_studio_review_fixture(origin, "#show=all")
            self.studio_review_check(ASK_FROM_A_ROW + r"""
 const request=window.fetch;
 const outcome=new Promise(resolve=>{window.settle=()=>resolve(Response.json({outcome:'saved',words_saved:true}));});
 window.fetch=(url,options)=>String(url)===reviewSaveFailurePath ? outcome : request(url,options);
 window.reason=()=>recordDetails(row(1))?.querySelector('[data-studio-question-card] [data-send-status]')?.textContent;
 window.reply=Promise.resolve(Response.json({}));
 await ask(1,questionCard,'Which totals?','answer');
""")
            self.studio_wait("reason()==='The server did not confirm the save.'")
            self.studio_review_check("settle();")
            self.studio_wait("reason()===''")

    @unittest.skipUnless(shutil.which("google-chrome"), "Chrome is required for browser checks")
    def test_a_confirmed_answer_leaves_the_box_only_with_proof(self) -> None:
        _ = write_config_fixture(conf.path("review_links"), "undo_seconds=0\npage_refresh_seconds=300\n")
        _ = self.studio_team_question()
        script = list_page.SCRIPT.replace('const savedStudioTop=', 'window.testTable=tableView;\nconst savedStudioTop=', 1)
        self.assertNotEqual(script, list_page.SCRIPT)
        with patch.object(list_page, "SCRIPT", script), self.studio_review_server() as origin:
            self.open_studio_review_fixture(origin, "#show=all")
            self.studio_review_check(ASK_FROM_A_ROW + r"""
 const request=window.fetch;
 const outcome=new Promise(resolve=>{window.settle=()=>resolve(Response.json({outcome:'saved',words_saved:true}));});
 window.fetch=(url,options)=>String(url)===reviewSaveFailurePath ? outcome : request(url,options);
 // An answer closes the row at the press. Each call opens the closed row.
 window.card=()=>{
  if(!row(1)) return;
  if(!recordIsOpen(row(1))) row(1).querySelector('.list-toggle').click();
  const detail=recordDetails(row(1));
  return detail?.querySelector('[data-old-detail]') ? undefined : detail?.querySelector('[data-studio-question-card]');
 };
 window.reason=()=>card()?.querySelector('[data-send-status]')?.textContent;
 window.box=()=>card()?.querySelector('[name=feedback]')?.value;
 window.confirmed=reply=>Promise.resolve(Response.json({hold_state:'confirmed',...(reply && {reply})},
  {headers:{'X-Send-Hold-Outcome':'confirmed'}}));
 // The facts of the first reply prove the save.
 window.reply=confirmed({answer:'',delivery_pending:false,words_saved:true});
 await ask(1,questionCard,'Which totals?','answer');
""")
            self.studio_wait("!document.sendActive() && box()==='' && reason()===''")
            # An old line of the save log has no facts.
            self.studio_review_check("window.reply=confirmed();await ask(1,questionCard,'Which totals?','answer');")
            self.studio_wait(f"reason()==={json.dumps(page_frame.UNCONFIRMED_SAVE)} && box()==='Which totals?'")
            # A failed read of the item adds these words to the reason.
            self.studio_review_check("""
 testTable.showActionResult(row(1),undefined,'Item 1',{kind:'failure',questionKey:card().dataset.studioQuestionCard,
  message:reason()+' The item could not refresh.'});
 settle();
""")
            self.studio_wait("reason()==='' && box()===''")

    @unittest.skipUnless(shutil.which("google-chrome"), "Chrome is required for browser checks")
    def test_an_unproved_tell_does_not_say_that_its_words_were_not_sent(self) -> None:
        _ = write_config_fixture(conf.path("review_links"), "undo_seconds=0\npage_refresh_seconds=300\n")
        _ = self.add("Check the chart", number=1)
        with self.studio_review_server() as origin:
            self.open_studio_review_fixture(origin, "#show=all")
            self.studio_review_check(ASK_FROM_A_ROW + r"""
 window.words=()=>recordDetails(row(1))?.querySelector(itemForm)?.elements.words.value;
 window.notes=()=>[...(recordDetails(row(1))?.querySelectorAll('[data-send-status]') ?? [])].map(status=>status.textContent);
 window.reply=Promise.resolve(Response.json({hold_state:'confirmed'},{headers:{'X-Send-Hold-Outcome':'confirmed'}}));
 await ask(1,itemForm,'Which totals?','tell');
""")
            self.studio_wait(f"!document.sendActive() && notes().includes({json.dumps(page_frame.UNCONFIRMED_SAVE)}) && "
                             + "words()==='Which totals?'")
            self.assertIs(self.studio_evaluate("document.body.innerText.includes('Your words were not sent.')"), False)

    @unittest.skipUnless(shutil.which("google-chrome"), "Chrome is required for browser checks")
    def test_a_saved_action_removes_only_its_words_from_the_box(self) -> None:
        _ = write_config_fixture(conf.path("review_links"), "undo_seconds=0\npage_refresh_seconds=300\n")
        actions = ("read", "park-until-delivered", "unpark", "top")
        items: dict[str, list[int]] = {}
        for action in actions:
            rows = [(self.answered_item if action == "read" else self.add)(f"{action} {reply}")
                    for reply in ("saved", "typed", "lost")]
            for item in rows if action == "unpark" else ():
                _ = the_list.park(MORTY.id, item.id, datetime.now(UTC) + timedelta(days=7), source="nate")
            items[action] = [item.number for item in rows]
        with (patch.object(change_page, "send_to_staff", return_value=change_page.DeliveryConfirmed()),
              self.studio_review_server() as origin):
            self.open_studio_review_fixture(origin, "#show=all")
            self.studio_review_check(ASK_FROM_A_ROW + r"""
 const request=window.fetch;
 // Each call opens the closed row. The words are undefined until the current detail shows.
 window.box=number=>{
  if(!row(number)) return;
  if(!recordIsOpen(row(number))) row(number).querySelector('.list-toggle').click();
  const detail=recordDetails(row(number));
  return detail?.querySelector('[data-old-detail]') ? undefined : detail?.querySelector(itemForm)?.elements.words;
 };
 window.fetch=async(url,options)=>{
  const response=await request(url,options);
  if(options?.method!=='POST' || new URLSearchParams(options.body).get('words')!=='Which totals?') return response;
  if(typed){
   while(!box(typed)) await new Promise(resolve=>setTimeout(resolve,25));
   box(typed).value='Newer words.';box(typed).dispatchEvent(new Event('input',{bubbles:true}));
  }
  if(!lost) return response;
  // Another page reads and confirms the result before this page can read it.
  const id=new Headers(options.headers).get('X-Undo-Request'),address='/send-hold/'+id;
  while((await request(address,{cache:'no-store'})).status===202);
  await request(address+'/confirm',{method:'POST',headers:{'X-Undo-Request':id}});
  return request(address,{cache:'no-store'});
 };
""")

            def press(number: int, action: str, reply: str, words: str) -> None:
                self.studio_review_check(f"window.typed=window.lost=0;{reply};await ask({number},itemForm,'Which totals?','{action}');")
                self.studio_wait(f"!document.sendActive() && box({number})?.value==={json.dumps(words)}")

            for action, (saved, typed, lost) in items.items():
                with self.subTest(action=action):
                    press(saved, action, "reply=Promise.resolve(Response.json({reason:'Disk full.'},{status:400}))", "Which totals?")
                    press(saved, action, "", "")
                    press(typed, action, f"typed={typed}", "Newer words.")
                    press(lost, action, "lost=1", "")
            self.reload_studio()
            self.studio_review_check("""
 const words=async number=>(await openRow(row(number))).querySelector('[data-feedback-form]').elements.words.value;
 for(const [saved,typed] of ROWS){
  check(await words(saved)==='','A reload does not return the sent words of item '+saved+'.');
  check(await words(typed)==='Newer words.','A reload keeps the unsent words of item '+typed+'.');
 }
""".replace("ROWS", json.dumps(list(items.values()))))

    @unittest.skipUnless(shutil.which("google-chrome"), "Chrome is required for browser checks")
    def test_an_action_in_the_linked_card_ends_the_reason_of_a_failed_question(self) -> None:
        _ = write_config_fixture(conf.path("review_links"), "undo_seconds=0\n")
        target = self.add("Check the chart", number=1)
        source = self.add("Check the report", number=2)
        _ = the_list.update(MORTY.id, source.id, {"related_to": (target.number,)}, source="morty")
        with self.studio_review_server() as origin:
            self.open_studio_review_fixture(origin, "#show=all")
            self.studio_review_check(ASK_FROM_A_ROW + r"""
 window.refused=()=>Promise.resolve(Response.json({reason:'Disk full.'},{status:400}));
 window.reply=refused();
 await ask(1,itemForm,'Which totals?');
""")
            self.studio_wait("line().includes('Disk full.') && !document.sendActive()")
            self.studio_review_check(r"""
 (await openRow(row(2))).querySelector('[data-list-linked-card]').click();
 const linked=()=>dialog.querySelector('[data-list-linked-overlay] [data-list-item]');
 const form=()=>linked() && recordDetails(linked())?.querySelector('[data-feedback-form]');
 await until(()=>form() && !recordDetails(linked()).querySelector('[data-old-detail]'));
 check(line().includes('Disk full.'),'The reason stays while the linked card opens.');
 const words=form().elements.words;
 words.value='Which totals?';words.dispatchEvent(new Event('input',{bubbles:true}));
 window.reply=refused();
 form().querySelector('[value="tell"]').click();
 check(!line(),'The action in the linked card ends the old reason of its item.');
""")
            self.studio_wait("!document.sendActive()")

    @unittest.skipUnless(shutil.which("google-chrome"), "Chrome is required for browser checks")
    def test_a_question_from_its_card_keeps_the_row_in_all(self) -> None:
        _ = write_config_fixture(conf.path("review_links"), "undo_seconds=60\n")
        item = self.studio_team_question()
        with self.studio_review_server() as origin:
            self.open_studio_review_fixture(origin, "#show=all")
            self.studio_review_check(ASK_FROM_A_ROW)
            for show, stays in (("all", True), ("question", False)):
                with self.subTest(show=show):
                    self.studio_review_check(r"""
 document.querySelector('#filter-show-SHOW').click();
 await until(()=>shown(1));
 await ask(1,questionCard,'Which totals?');
 check(!recordIsOpen(row(1)),'The press closes the item.');
 check(shown(1)===STAYS,'The press keeps the row only in All.');
 await until(undoButton);
 await paint();
 check(shown(1)===STAYS,'The row keeps its place during Undo.');
 undoButton().click();
""".replace("SHOW", show).replace("STAYS", json.dumps(stays)))
                    self.studio_wait("shown(1) && !document.querySelector('[data-send-undo]')")
            self.assertEqual(list_records.load(MORTY.id, item.id).questions, ())

    def test_open_item_follows_the_approved_studio_design(self) -> None:
        """Show tags below the item title, the Sequence, and the folded log."""
        _ = self.add("Ship the store", number=1)
        item = self.add("Follow the store", number=2)
        _ = the_list.update(MORTY.id, item.id, {"related_to": (1,)}, source="morty")
        _ = the_list.add_tag(MORTY.id, item.id, list_records.Tag("speed"), source="morty")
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
                         + r' aria-controls="(log-[^"]+-panel)" id="\1-toggle">'
                         + r'<span class="list-chevron" aria-hidden="true">›</span>Log <b>\d+</b></button>')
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

    def test_moved_investigations_keep_their_sources_and_use_the_studio_form(self) -> None:
        self.enterContext(patch.dict(os.environ, {"HOME": str(self.root)}))
        root = self.root / "reviews"
        folder = list_records.folder(MORTY.id)
        list_settings.write_model(folder, list_settings.Model.NEW)
        _ = settings_page.save_studio_closed(root, "on")
        first = investigation.write_record(OWNER.id, "First study", "Which menu?", waiting_why="Check the size.")
        second = investigation.write_record(OTHER.id, "Second study", "Which button?", waiting_why="Check the label.",
                                             kind=investigation.InvestigationKind.BUG)
        first_path = investigation.review_record_path(first.owner, first.id)
        _ = investigation.review_action(first.owner, first.id, "read", "Keep this choice.",
            path=investigation.InvestigationReviewCopy(first_path, first))
        paths = (first_path, investigation.review_record_path(second.owner, second.id))
        old = {path: path.read_bytes() for path in paths}
        keys = tuple(map(investigation.investigation_record_key, (first, second)))
        study = self.add("Study the menu", owner=DWIGHT.id, item_type=list_records.ItemType.INVESTIGATION,
                         marks=frozenset({list_records.ItemMark.NEEDS_ME}))
        store = list_records.item_store(MORTY.id)
        with store.locked():
            report = list_records.ListReport(list_records.ReportKind.INVESTIGATION, keys[0], "Menu size report.")
            the_list.save_item(store, replace(study, reviews=keys, report=report))
        family = list_settings.Family.INVESTIGATIONS
        plan = family_move.make_plan(family)
        family_move.write_plan(plan)
        family_move.missing_words(plan)[study.id].save()
        # Another owner can have the same old number.
        other = self.add("Other problem", state=list_records.ItemState.NEW, owner=OWNER.id, item_type=list_records.ItemType.BUG)
        earlier = datetime(2026, 11, 1, 9, 20)
        duplicate = replace(second, id=first.id, owner=MORTY.id,
                            log=(review_events.ReviewLog(earlier, "nate", "Keep the menu."),))
        key = investigation.investigation_record_key(duplicate)
        bug = the_list.report_from_investigation(duplicate, list_records.ReportKind.BUG, key)
        the_list.save_moved_investigations(MORTY.id, other.id, the_list.MovedInvestigations(
            (bug,), {key: investigation.history_fields(duplicate, bug)}, ()))
        list_settings.write_routes(folder, {family: list_settings.Route.MOVED})
        investigation.record_review_log(second.owner, second.id, "Check the position.")
        _ = investigation.answer(second.owner, second.id, "Use the top button.")
        study = list_records.load(MORTY.id, study.id)
        with patch.object(investigation, "read_review_record", side_effect=AssertionError("Read the old file")):
            for search, found in ((first.id, {study.id, other.id}), (f"{OWNER.name}/{first.id}", {study.id}),
                                  (f"{MORTY.name} {first.id}", {other.id}), (OWNER.name, {study.id, other.id}),
                                  (study.id, {study.id})):
                page = list_page.render(root, include_counts=False, rows_from=list_page.StudioRows.PUBLISHED,
                                        query=urlencode({"q": search})).decode()
                visible = {match[1] for match in re.finditer(r'<tbody data-list-item data-key="[^"]+/(L\d+)"([^>]*)>', page)
                           if not match[2].endswith(" hidden")}
                self.assertEqual(visible, found, search)
            query = urlencode({"owner": OWNER.id, "type": "investigation"})
            page = list_page.render(root, include_counts=False, query=query).decode()
            self.assertIn('data-filter-value="investigation" aria-pressed="true" data-filter-count="0"', page)
            query = urlencode({"type": "investigation", "owner": DWIGHT.id, "show": "needs-me"})
            page = list_page.render(root, include_counts=False, query=query).decode()
            self.assertRegex(page, r'data-filter-value="needs-me"[^>]*data-filter-count="1"')
            self.assertRegex(page, r'data-filter-value="investigation"[^>]*data-filter-count="1"')
            self.assertRegex(page, rf'data-key="{MORTY.id}/{study.id}"[^>]*data-needs-me="true"')
            detail = self.render_sequence_detail(study)
            self.assertIn('value="turn-into" data-target="Plan"', detail)
            for words in ("Menu size report.", first.question, second.question, "Keep this choice.",
                          "Check the position.", "Use the top button.", OWNER.name, OTHER.name):
                self.assertIn(words, detail)
            self.assertNotIn("original evidence is unavailable", detail)
        if shutil.which("google-chrome"):
            self.browser_row_expansion(r"""
 const currentOwner=chip('owner','staff:'+CURRENT_ID);
 currentOwner.click();
 check(rows.filter(row=>!row.hidden).map(row=>row.dataset.number).join()===BUG,'The owner selects only the bug.');
 check(currentOwner.dataset.filterCount==='1','The owner counts only the bug.');
 chip('owner','all').click();
 const words=document.querySelector('#list-search');
 words.value=SOURCE;
 words.dispatchEvent(new Event('input'));
 chip('show','needs-me').click();
 check(rows.filter(row=>!row.hidden).map(row=>row.dataset.number).join()===STUDY,'The source selects the study.');
 words.value=OTHER_SOURCE;
 words.dispatchEvent(new Event('input'));
 chip('show','all').click();
 check(rows.filter(row=>!row.hidden).map(row=>row.dataset.number).join()===BUG,'The other owner selects the bug.');
""".replace("CURRENT_ID", json.dumps(OWNER.id)).replace("OTHER_SOURCE", json.dumps(f"{MORTY.name}/{first.id}"))
                .replace("SOURCE", json.dumps(f"{OWNER.name} {first.id}"))
                .replace("STUDY", json.dumps(str(study.number))).replace("BUG", json.dumps(str(other.number))))
        body = urlencode(self.fields(study, "turn-into", target="Plan"))
        with self.studio_review_server() as origin:
            results: list[list_records.ListItem] = []
            for _ in range(2):
                with closing(HTTPConnection(urlsplit(origin).netloc, timeout=TEST_HANG_GUARD_SECS)) as connection:
                    connection.connect()
                    with connection.sock.dup() as stream:
                        connection.request("POST", studio_page.PAGE_PATH, body, {
                            "Origin": origin, "Accept": "application/json",
                            "Content-Type": "application/x-www-form-urlencoded"})
                        response = connection.getresponse()
                        reply = response.read()
                        self.assertEqual(response.status, 200, reply)
                        # The server sends the notice after its reply. It closes the connection when the request ends.
                        self.assertEqual(stream.recv(1), b"")
                results.append(list_records.load(MORTY.id, study.id))
            self.assertEqual(results[0], results[1])
            self.assertIs(results[0].item_type, list_records.ItemType.PLAN)
            self.assertEqual(results[0].record_details, study.record_details)
        # The page counts the state of an approved Plan. The history of the study stays in its detail.
        _ = the_list.record_plan_approval(MORTY.id, study.id, list_records.PlanApproved("a" * 64, "Add to queue"))
        detail = self.render_sequence_detail(list_records.load(MORTY.id, study.id))
        self.assertIn("Check the position.", detail)
        self.assertIn("Use the top button.", detail)
        other = list_records.load(MORTY.id, other.id)
        self.assertIn('value="add-to-queue"', self.render_sequence_detail(other))
        queue = urlencode(self.fields(other, "add-to-queue"))
        _ = list_page.save_action(root, queue)
        queued = list_records.load(MORTY.id, other.id)
        self.assertIs(queued.state, list_records.ItemState.QUEUED)
        self.assertEqual(queued.record_details, other.record_details)
        _ = list_page.save_action(root, queue)
        self.assertEqual(list_records.load(MORTY.id, other.id), queued)
        closed = the_list.close(MORTY.id, other.id, "Finished.", source="nate")
        with patch.object(investigation, "read_review_record", side_effect=AssertionError("Read the old file")):
            detail = self.render_sequence_detail(closed)
            self.assertIn(f'datetime="{earlier.replace(tzinfo=user_zone()).isoformat()}"', detail)
            self.assertIn(duplicate.question, detail)
            self.assertIn(MORTY.name, detail)
            query = urlencode({"q": f"{MORTY.name}/{first.id}", "show": "closed", "owner": OWNER.id, "type": "bug"})
            page = list_page.render(root, include_counts=False, query=query, rows_from=list_page.StudioRows.PUBLISHED).decode()
            self.assertRegex(page, r'data-filter-value="closed" aria-pressed="true" data-filter-count="1"')
            self.assertRegex(page, r'data-filter-value="bug" aria-pressed="true" data-filter-count="1"')
            self.assertIn(f'data-investigations="{MORTY.name}/{first.id.lower()}"', list_page.render_closed_rows(root).decode())
        self.assertEqual({path: path.read_bytes() for path in old}, old)

    def test_detail_reads_only_the_linked_investigation(self) -> None:
        review = investigation.write_record(OWNER.id, "Find the cause", "Read the failed check.", waiting_why="Work continues.")
        _ = investigation.write_record(OWNER.id, "Other work", "Read another check.", waiting_why="Work continues.")
        item = self.add("Check the investigation")
        key = review_items.investigation_record_key(review)
        _ = the_list.link(MORTY.id, item.id, (key,), source="morty")
        entry = list_page.ListRecord(MORTY.id, list_records.load(MORTY.id, item.id))
        root = self.root / "reviews"
        status = change_page.DeliveryStatus(root)
        reviews = list_page.linked_reviews(root, staff.snapshot(), {}, entry.item)
        self.assertIn(key, reviews)
        with patch.object(form_nonce, "take", return_value="a" * 32):
            expected = list_page.render_item_detail(root, entry, status=status, review_records=reviews)
            with patch.object(investigation, "read_review_record", wraps=investigation.read_review_record) as read:
                actual = list_page.render_item_detail(root, entry, status=status, review_records={})
        self.assertEqual(actual, expected)
        self.assertEqual([call.args[0] for call in read.call_args_list], [investigation.review_record_path(OWNER.id, review.id)])

    def test_missing_detail_review_skips_unrelated_list_handoffs(self) -> None:
        _ = investigation.write_record(OWNER.id, "Other work", "Read another check.", waiting_why="Work continues.")
        item = self.add("Missing investigation")
        _ = the_list.link(MORTY.id, item.id, (f"investigation/{OWNER.id}/I999",), source="morty")
        the_list.handoff_index_path().unlink(missing_ok=True)
        saved = list_records.load(MORTY.id, item.id)
        with patch.object(the_list, "display_list_records", side_effect=AssertionError("detail read every List item")):
            self.assertIn("data-list-card-detail", self.render_sequence_detail(saved))

    def test_detail_reuses_published_links_until_an_edit(self) -> None:
        base = self.add("First step", number=71)
        later = self.add("Next step", number=72)
        other = self.add("Unrelated", number=73)
        self.add_after(later, base.number)
        tag = list_records.Tag("gpuhana")
        _ = the_list.add_tag(MORTY.id, other.id, tag, source="morty")
        base = the_list.update(MORTY.id, base.id, {"description": "Read #gpuhana."}, source="morty")
        _ = list_page.render(self.root / "reviews", include_counts=False, rows_from=list_page.StudioRows.PUBLISHED)
        with patch.object(the_list, "_read_list_projection", side_effect=AssertionError("detail scanned the folder")):
            markup = self.render_sequence_detail(base)
        self.assertEqual(sequence_numbers(sequence_section(markup)), [[71], [72]])
        self.assertIn(page_frame.list_tag_fragment(tag.text), markup)

        _ = the_list.remove_tag(MORTY.id, other.id, tag, source="morty")
        self.add_after(later, other.number)
        changed = self.render_sequence_detail(base)
        self.assertNotIn(page_frame.list_tag_fragment(tag.text), changed)
        self.assertEqual(sequence_numbers(sequence_section(changed)), [[71]])
        with patch.object(the_list, "_folder_rows", side_effect=AssertionError("detail rescanned the folder")):
            self.assertEqual(sequence_numbers(sequence_section(self.render_sequence_detail(other))), [[73], [72]])

    def test_the_first_detail_of_a_process_reads_only_the_items_that_it_shows(self) -> None:
        base = self.add("First step", number=71)
        later = self.add("Next step", number=72)
        tagged = self.add("Unrelated", number=73)
        self.add_after(later, base.number)
        tag = list_records.Tag("gpuhana")
        _ = the_list.add_tag(MORTY.id, tagged.id, tag, source="morty")
        base = the_list.update(MORTY.id, base.id, {"description": "Read #gpuhana."}, source="morty")
        _ = the_list.refresh_list_projections()
        for name in ("_decoded_projections", "_after_indexes"):
            cast(dict[object, object], getattr(the_list, name)).clear()
        cast(dict[object, object], getattr(list_page, "_published_links")).clear()
        read = cast(Callable[..., object], getattr(the_list, "_read_list_projection"))
        _ = self.enterContext(patch.object(form_nonce, "take", return_value="a" * 32))
        with patch.object(the_list, "_read_list_projection", side_effect=read) as reads:
            markup = self.render_sequence_detail(base)
        self.assertEqual({cast(Path, call.args[1]).stem for call in reads.call_args_list}, {base.id, later.id})
        self.assertEqual(sequence_numbers(sequence_section(markup)), [[71], [72]])
        self.assertIn(page_frame.list_tag_fragment(tag.text), markup)
        _ = list_page.render(self.root / "reviews", include_counts=False, rows_from=list_page.StudioRows.PUBLISHED)
        published = self.render_sequence_detail(base)
        first, second = (ElementTree.tostring(sequence_section(text), encoding="unicode") for text in (markup, published))
        self.assertEqual(first, second)

    def test_only_the_new_model_counts_the_plans(self) -> None:
        root = self.root / "reviews"
        plan = self.add("Prepare the release", list_records.ItemState.QUEUED, item_type=list_records.ItemType.PLAN)
        waiting = self.add("Publish the notes", list_records.ItemState.QUEUED)
        self.add_after(waiting, plan.number)
        for model, count in ((list_settings.Model.OLD, 0), (list_settings.Model.NEW, 1)):
            list_settings.write_model(list_records.folder(MORTY.id), model)
            for source in (list_page.StudioRows.RECORDS, list_page.StudioRows.PUBLISHED):
                with (self.subTest(model=model, source=source),
                      patch.object(followers, "done_plans", wraps=followers.done_plans) as done):
                    _ = list_page.render(root, include_counts=False, rows_from=source)
                    self.assertEqual(done.call_count, count)

    def test_card_fixture_uses_the_model_for_a_completed_plan(self) -> None:
        plan = self.add("Prepare the release", list_records.ItemState.QUEUED)
        member = self.add("Deliver the release", list_records.ItemState.DELIVERED)
        waiting = self.add("Publish the notes", list_records.ItemState.QUEUED)
        store = list_records.item_store(MORTY.id)
        with store.locked():
            for item in (replace(plan, item_type=list_records.ItemType.PLAN), replace(member, part_of=plan.number),
                         replace(waiting, blocked_by=(list_records.ItemDependency(plan.number, the_list.AFTER_CONDITION),))):
                the_list.save_item(store, item)
        list_settings.write_model(store.folder(), list_settings.Model.NEW)
        page = without_scripts(self.render_card_fixture(self.root / "reviews", include_counts=False).decode())
        card = page.split(f'data-number="{waiting.number}"', 1)[1].split("</tbody>", 1)[0]
        self.assertIn("data-sequence-number", card)
        self.assertNotIn(f"After item {plan.number}", card)

    @unittest.skipUnless(shutil.which("google-chrome"), "Chrome is required for browser checks")
    def test_studio_resolves_saved_alias_keys_in_filters_and_across_refresh(self) -> None:
        first = self.add("Open the first item", number=1)
        filtered = self.add("Ask for a decision", marks=frozenset({list_records.ItemMark.NEEDS_ME}), number=2)
        closed = self.add("Close this check", number=3)
        link = self.add("Check the links", number=4)
        _ = the_list.update(MORTY.id, link.id, {"related_to": (1, 2, 3)}, source="morty")
        _ = the_list.close(MORTY.id, closed.id, "The check passed.", source="morty")
        original = list_records.folder(MORTY.id)
        alias = staff.StaffId("000-list-alias")
        distinct = staff.StaffId("001-separate-list")
        separate = list_records.folder(distinct)
        separate.mkdir(parents=True)
        _ = (separate / "L1.md").write_text((original / "L1.md").read_text().replace(first.title, "A separate item"))

        root = self.root / "reviews"
        initial = self.render_card_fixture(root, include_counts=False).decode()
        alias_folder = list_records.folder(alias)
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

    def test_studio_detail_build_failure_returns_unavailable(self) -> None:
        item = self.add("Report a detail build failure")
        query = urlencode({"item": f"{MORTY.id}/{item.id}", "detail": "1"})
        with (self.studio_review_server() as origin,
              patch.object(list_page, "render_item_detail", side_effect=OSError("The fixture could not render.")),
              closing(HTTPConnection(urlsplit(origin).netloc, timeout=TEST_HANG_GUARD_SECS)) as connection):
            connection.request("GET", f"{studio_page.PAGE_PATH}?{query}")
            response = connection.getresponse()
            self.assertEqual(response.status, 503)
            body = response.read()
            self.assertIn(b"The Studio page is not available.", body)
            self.assertTrue(body.endswith(list_page.STUDIO_DETAIL_END.encode()))

    def test_studio_detail_write_failure_logs_the_started_response(self) -> None:
        item = self.add("Report a detail write failure")
        key = f"{MORTY.id}/{item.id}"
        query = urlencode({"item": key, "detail": "1"})
        sizes: list[int] = []

        class DisconnectDuringBody(serve.ReviewLinksHandler):
            @override
            def send_encoded_response(self, status: int, content: bytes, content_type: str,
                                      headers: dict[str, str], prepared: bytes, *, cache_gzip: bool = False) -> None:
                if "detail=1" not in self.path:
                    # The fixture reads the full page before the test starts.
                    super().send_encoded_response(status, content, content_type, headers, prepared, cache_gzip=cache_gzip)
                    return
                write = self.wfile.write

                def disconnect(data: bytes) -> int:
                    if data.startswith(b"HTTP/"):
                        return write(data)
                    sizes.append(len(data))
                    raise BrokenPipeError("The fixture disconnected.")

                with patch.object(self.wfile, "write", disconnect):
                    super().send_encoded_response(status, content, content_type, headers, prepared, cache_gzip=cache_gzip)

        errors = io.StringIO()
        with (patch.object(serve, "ReviewLinksHandler", DisconnectDuringBody), redirect_stderr(errors),
              self.studio_review_server() as origin,
              closing(HTTPConnection(urlsplit(origin).netloc, timeout=TEST_HANG_GUARD_SECS)) as connection):
            connection.request("GET", f"{studio_page.PAGE_PATH}?{query}")
            response = connection.getresponse()
            self.assertEqual(response.status, 200)
            with self.assertRaises(IncompleteRead) as failure:
                _ = response.read()
            self.assertEqual(failure.exception.partial, b"")
        self.assertEqual(len(sizes), 1)
        self.assertRegex(errors.getvalue(), re.escape(f"Detail write failed for {key}: render ")
                         + r"\d+\.\d{3}" + re.escape(f" s, body {sizes[0]} bytes: The fixture disconnected."))

    @unittest.skipUnless(shutil.which("google-chrome"), "Chrome is required for browser checks")
    def test_studio_rejects_a_cut_detail_and_installs_a_complete_detail(self) -> None:
        _ = self.add("Check the complete item", number=1, evidence="https://example.invalid/failure")
        with self.studio_review_server() as origin:
            self.open_studio_review_fixture(origin)
            self.studio_review_check(r"""
 const read=window.fetch.bind(window);
 let cut=true,reads=0;
 window.fetch=async(url,options)=>{
  const response=await read(url,options);
  if(new URL(url,location.href).searchParams.get('detail')!=='1') return response;
  reads++;
  if(!cut || !response.ok) return response;
  const text=await response.text();
  const end=text.indexOf('<div class="list-item-fields">');
  if(end<0) throw new Error('The fixture has no item fields.');
  return new Response(text.slice(0,end),{status:200});
 };
 const item=row(1),toggle=item.querySelector('.list-toggle');
 const detail=()=>recordDetails(item);
 toggle.click();
 while(!reads) await paint();
 await paint();
 check(detail().querySelector('[role=status]')?.textContent==='Loading the item…' &&
   !document.querySelector('[data-record-inline-view] [data-record-error]:not([hidden])') &&
   !detail().querySelector('.list-panel') && reads===1,
   'A cut 200 response keeps the loading line and installs no detail.');
 cut=false;
 await readyDetail(item);
 check(detail().querySelector('.item-links a')?.href==='https://example.invalid/failure' &&
   detail().querySelector('[data-feedback-form]') && reads>1,
   'The page reads again by itself and installs the evidence and the form.');
""")

    @unittest.skipUnless(shutil.which("google-chrome"), "Chrome is required for browser checks")
    def test_studio_shows_the_last_detail_while_the_server_reads_the_current_one(self) -> None:
        item = self.add("Read the first step", number=1)
        _ = the_list.update(MORTY.id, item.id, {"next_step": "The first step."}, source="morty")
        held = r"""
 let release;
 const released=new Promise(resolve=>{release=resolve;});
 const read=window.fetch.bind(window),query=url=>new URL(url,location.href).searchParams;
 window.fetch=async(url,options)=>{
  if(query(url).get('detail')==='1' && !query(url).has('copy')) await released;
  return read(url,options);
 };
 const old=()=>recordDetails(row(1)).querySelector('[data-old-detail]');
 const words=()=>recordDetails(row(1)).querySelector('textarea[name="words"]');
 async function checkOldDetail(before,after){
  if(!recordIsOpen(row(1))) row(1).querySelector('.list-toggle').click();
  await until(old);
  check(recordDetails(row(1)).textContent.includes(before),'The last detail shows before the read ends.');
  words().value='My draft.';words().dispatchEvent(new Event('input',{bubbles:true}));
  release();
  await until(()=>!old());
  check(recordDetails(row(1)).textContent.includes(after) && words().value==='My draft.',
   'The current detail replaces the old one and keeps the typed words.');
 }
"""
        with self.studio_review_server() as origin:
            self.open_studio_review_fixture(origin)
            self.studio_review_check(r"""
 await openRow(row(1));
 row(1).querySelector('.list-toggle').click();
""")
            _ = the_list.update(MORTY.id, item.id, {"next_step": "The second step."}, source="morty")
            with self.subTest(copy="page"):
                self.studio_review_check(held + r"""
 dispatchEvent(new MessageEvent('message',{source:parent,origin:location.origin,data:'console-shown'}));
 await until(()=>row(1).textContent.includes('The second step.'));
 await checkOldDetail('The first step.','The second step.');
""")
            _ = the_list.update(MORTY.id, item.id, {"next_step": "The third step."}, source="morty")
            with self.subTest(copy="server"):
                self.open_studio_review_fixture(origin)
                self.studio_review_check(held + "await checkOldDetail('The second step.','The third step.');")
            _ = the_list.update(MORTY.id, item.id, {"next_step": "The fourth step."}, source="morty")
            with self.subTest(press="Ask"):
                self.open_studio_review_fixture(origin)
                self.studio_review_check(held + r"""
 let posts=0;
 const send=window.fetch;
 window.fetch=(url,options)=>{if(options?.method==='POST' && url===location.pathname) posts++;return send(url,options);};
 row(1).querySelector('.list-toggle').click();
 await until(old);
 const ask=recordDetails(row(1)).querySelector('[value="question"]'),shown=words();
 shown.focus();shown.value='Which step is next?';
 shown.dispatchEvent(new InputEvent('input',{bubbles:true,data:'?',inputType:'insertText'}));
 release();
 await new Promise(resolve=>setTimeout(resolve,300));
 // The press starts while the page waits for the end of typing.
 const pointer=type=>ask.dispatchEvent(new PointerEvent(type,{bubbles:true,isPrimary:true,button:0,pointerId:1}));
 pointer('pointerdown');ask.focus();
 const quiet=JSON.parse(document.querySelector('[data-page-status]').dataset.statusOptions).typingQuietSeconds*1000;
 await new Promise(resolve=>setTimeout(resolve,quiet+500));
 if(!ask.isConnected || !old()) throw new Error('The kept copy must stay while the button is down.');
 pointer('pointerup');ask.click();
 await until(()=>!old() && recordDetails(row(1)).textContent.includes('The fourth step.'));
 await until(()=>recordDetails(row(1)).querySelector('[data-waiting-questions]'));
 check(posts===1 && words().value==='' &&
  recordDetails(row(1)).querySelector('[data-waiting-questions]').textContent.includes('Which step is next?'),
  'The press in the kept copy saves the question one time and shows it.');
""")

    def item_with_a_linked_card(self) -> list_records.ListItem:
        """Add L1 with a Starts menu, and L2 with a link to the card of L1."""
        list_settings.write_model(list_records.folder(MORTY.id), list_settings.Model.NEW)
        item = self.add('Check the window')
        linked = self.add('Check the linked card')
        self.add_after(item, linked.number)
        _ = the_list.update(MORTY.id, linked.id, {'related_to': (item.number,)}, source='morty')
        return item

    def open_linked_card(self, origin: str) -> None:
        self.open_studio_review_fixture(origin)
        self.studio_review_check(FIELD_IN_USE + "release();" + OPEN_LINKED_CARD)
        self.studio_wait(LINKED_CARD_IS_READY)

    def open_table_row(self, origin: str) -> None:
        self.open_studio_review_fixture(origin)
        self.studio_review_check(FIELD_IN_USE + "release();if(!recordIsOpen(row(1))) await openRow(row(1));")
        self.studio_wait("!old() && card().querySelector('[data-sequence-add]')")

    def refresh_after_agent_change(self, item: list_records.ListItem, number: int) -> str:
        """Change the item as an agent, wait until the page reads the change, and give the new next step."""
        step = f'The agent step {number}.'
        # A new link in the description makes the card take the new detail.
        note = self.add(f'Write note {number}')
        _ = the_list.update(MORTY.id, item.id, {'description': f'Read item {note.number}.', 'next_step': step}, source='morty')
        self.studio_review_check(r"""
 const readPage=window.fetch;
 window.pageIsRead=false;
 window.fetch=async(url,options)=>{
  const response=await readPage(url,options);
  if(url===location.pathname && response.ok && (await response.clone().text()).includes(STEP)) window.pageIsRead=true;
  return response;
 };
 dispatchEvent(new MessageEvent('message',{source:parent,origin:location.origin,data:'console-shown'}));
""".replace('STEP', json.dumps(step)))
        self.studio_wait("window.pageIsRead")
        return step

    @unittest.skipUnless(shutil.which("google-chrome"), "Chrome is required for browser checks")
    def test_a_field_in_use_keeps_its_cursor_when_the_current_detail_arrives(self) -> None:
        item = self.item_with_a_linked_card()
        _ = the_list.ask_question(MORTY.id, item.id, OWNER, 'Which width?', waits=False, request='width')
        table = "row(1).querySelector('.list-toggle').click();"
        leave = """
 for(const item of [row(1),row(2)]) if(recordIsOpen(item)) item.querySelector('.list-toggle').click();
"""
        with self.studio_review_server() as origin:
            self.open_studio_review_fixture(origin)
            self.studio_review_check("await openRow(row(1));" + leave)
            for step, view in enumerate(('table', 'linked card')):
                with self.subTest(view=view):
                    if view == 'linked card':
                        self.open_studio_review_fixture(origin)
                        self.studio_review_check("await openRow(row(2));" + leave)
                    _ = the_list.update(MORTY.id, item.id, {'next_step': f'The current step {step}.'}, source='morty')
                    self.open_studio_review_fixture(origin)
                    self.studio_review_check(FIELD_IN_USE + (table if view == 'table' else OPEN_LINKED_CARD))
                    self.studio_wait("old() && card().querySelector('[data-agent-reply] textarea')")
                    self.studio_review_check(r"""
 window.reply=()=>card().querySelector('[data-agent-reply] textarea');
 window.first=reply();
 first.focus();type(reply,'The wide.');first.setSelectionRange(8,8);
 release();
""")
                    self.studio_wait("!old() && reply() && reply()!==first")
                    self.studio_review_check(r"""
 type(reply,' one');
 check(reply().value==='The wide one.','The letters and the cursor place stay: '+reply().value);
 const ids=[...document.querySelectorAll('[id]')].map(field=>field.id);
 check(ids.filter(id=>id===reply().id).length===1,'The id of the field is unique on the page.');
 reply().value='';reply().dispatchEvent(new Event('input',{bubbles:true}));
 document.querySelector('[data-list-linked-overlay] [data-close]')?.click();
""" + leave)
            fields = {
                'add box': ("card().querySelector('[data-sequence-add]').click();", '[data-link-add-input]', "'#'", "'2'", '#2'),
                'custom wait': (r"""
 const choice=card().querySelector('[data-start-delay-choice]');
 choice.value='custom';choice.dispatchEvent(new Event('change',{bubbles:true}));
""", '[data-start-delay-count]', "'1'", "'2'", '12'),
            }
            for step, (name, (start, field, before, after, words)) in enumerate(fields.items(), start=2):
                with self.subTest(field=name):
                    _ = the_list.update(MORTY.id, item.id, {'next_step': f'The current step {step}.'}, source='morty')
                    self.open_studio_review_fixture(origin)
                    self.studio_review_check(FIELD_IN_USE + table)
                    self.studio_wait("old() && card().querySelector('[data-sequence]')")
                    self.studio_review_check(start + f"""
 window.used=()=>card().querySelector({json.dumps(field)});
 type(used,{before});
 release();
 await new Promise(resolve=>setTimeout(resolve,pause));
 type(used,{after});
 check(old() && used().value==='{words}','The old detail stays while the field is in use: '+used().value);
 used().value='';used().blur();
""")
                    self.studio_wait(f"!old() && card().textContent.includes('The current step {step}.')")
                    self.studio_review_check(leave)

    @unittest.skipUnless(shutil.which("google-chrome"), "Chrome is required for browser checks")
    def test_the_row_and_the_linked_card_show_the_newest_answer_draft(self) -> None:
        item = self.item_with_a_linked_card()
        _ = the_list.ask_question(MORTY.id, item.id, OWNER, 'Which width?', waits=False, request='width')
        reply_is_ready = LINKED_CARD_IS_READY + " && reply()"
        with self.studio_review_server() as origin:
            self.open_studio_review_fixture(origin)
            self.studio_review_check(FIELD_IN_USE + r"""
 window.reply=()=>card().querySelector('[data-agent-reply] textarea');
 release();
 await openRow(row(1));
 check(reply().value==='','The row starts with an empty field.');
 row(1).querySelector('.list-toggle').click();
""" + OPEN_LINKED_CARD)
            self.studio_wait(reply_is_ready)
            self.studio_review_check(r"""
 reply().focus();type(reply,'The wide.');
 reply().setSelectionRange(4,4);type(reply,'very ');
 check(reply().value==='The very wide.' && reply().selectionStart===9,'The cursor of the copy in use does not move.');
 const returned=new Promise(resolve=>addEventListener('popstate',resolve,{once:true}));
 close();
 await returned;
 await openRow(row(1));
 check(reply().value==='The very wide.','The row shows the draft of the card: '+reply().value);
 reply().focus();reply().setSelectionRange(reply().value.length,reply().value.length);
 type(reply,' one');
 check(reply().value==='The very wide. one','The next letters extend the newest draft: '+reply().value);
""" + OPEN_LINKED_CARD)
            self.studio_wait(reply_is_ready)
            self.studio_review_check(r"""
 check(reply().value==='The very wide. one','The card shows the draft of the row: '+reply().value);
""")

    @unittest.skipUnless(shutil.which("google-chrome"), "Chrome is required for browser checks")
    def test_a_sequence_field_in_a_linked_card_keeps_its_words_when_an_agent_changes_the_item(self) -> None:
        item = self.item_with_a_linked_card()
        fields = {
            'add box': ("card().querySelector('[data-sequence-add]').click();", '[data-link-add-input]', '#', '2',
                        "field.value='';field.blur();", '[data-start-delay="0"]'),
            # The default unit is days, so 12 saves 288 hours.
            'custom wait': (r"""
 const choice=card().querySelector('[data-start-delay-choice]');
 choice.value='custom';choice.dispatchEvent(new Event('change',{bubbles:true}));
""", '[data-start-delay-count]', '1', '2',
                            "field.dispatchEvent(new Event('change',{bubbles:true}));", '[data-start-delay="288"]'),
        }
        with self.studio_review_server() as origin:
            for number, (name, (start, selector, before, after, finish, delay)) in enumerate(fields.items()):
                with self.subTest(field=name):
                    self.open_linked_card(origin)
                    self.studio_review_check(start + f"""
 window.used=()=>card().querySelector({json.dumps(selector)});
 window.field=used();
 type(used,{json.dumps(before)});
""")
                    step = self.refresh_after_agent_change(item, number)
                    self.studio_review_check(FIELD_STAYS + f"""
 type(used,{json.dumps(after)});
 check(field.value==={json.dumps(before + after)},'The words and the cursor stay: '+field.value);
""" + finish)
                    self.studio_wait(f"card().textContent.includes({json.dumps(step)}) && card().querySelector({json.dumps(delay)})")

    @unittest.skipUnless(shutil.which("google-chrome"), "Chrome is required for browser checks")
    def test_a_linked_card_keeps_an_upload_when_an_agent_changes_the_item(self) -> None:
        item = self.item_with_a_linked_card()
        with self.studio_review_server() as origin:
            self.open_linked_card(origin)
            self.studio_review_check(UPLOAD_STARTS)
            step = self.refresh_after_agent_change(item, 0)
            self.studio_review_check(UPLOAD_STAYS.replace('NEW_CONTENT', json.dumps(step)))

    @unittest.skipUnless(shutil.which("google-chrome"), "Chrome is required for browser checks")
    def test_a_picture_saved_without_a_card_is_in_the_next_card(self) -> None:
        _ = self.item_with_a_linked_card()
        with self.studio_review_server() as origin:
            self.open_linked_card(origin)
            self.studio_review_check(UPLOAD_STARTS + CARD_LEAVES + r"""
 check(!uploadSignal.aborted,'The upload stopped when the card left the page.');
 savePicture();
 await new Promise(done=>setTimeout(done));
""" + NEXT_CARD_OPENS + r"""
 check(box()?.value==='Keep the delivery note.\nImage: /pictures/0123456789abcdef0123.png\n',
  'The next card does not have the words and the picture. It has '+JSON.stringify(box()?.value)+'.');
 check(card().querySelector('[data-paste-image-name="0123456789abcdef0123.png"]') && !card().querySelector('[data-upload]'),
  'The next card does not show the saved picture.');
""")

    @unittest.skipUnless(shutil.which("google-chrome"), "Chrome is required for browser checks")
    def test_words_that_return_without_a_card_stay_when_the_upload_ends(self) -> None:
        _ = self.item_with_a_linked_card()
        browser = self.chrome()
        # The test ends each send with refuse().
        hook = browser.command("Page.addScriptToEvaluateOnNewDocument", {"source": """
 const read=window.fetch;
 window.fetch=(url,options)=>options?.method==='POST' && String(url).includes('/studio') ?
  new Promise(done=>{window.refuse=()=>done(Response.json({reason:'The request changed.'},{status:400}));}) : read(url,options);
"""}, browser.session)
        self.addCleanup(browser.command, "Page.removeScriptToEvaluateOnNewDocument", hook, browser.session)
        for words, expected in (("Keep the delivery note.", "Keep the delivery note.\n\nSend this first."), ("", "Send this first.")):
            with self.subTest(words=words), self.studio_review_server() as origin:
                self.open_linked_card(origin)
                self.studio_review_check(MESSAGE_BOX + r"""
 box().value='Send this first.';
 box().dispatchEvent(new Event('input',{bubbles:true}));
 box().form.querySelector('[value=tell]').click();
""")
                browser.navigate("about:blank")
                # The page follows the first send after the reload, and nate starts a new message.
                self.open_linked_card(origin)
                self.studio_review_check(UPLOAD_STARTS.replace("'Keep the delivery note.'", json.dumps(words)) + CARD_LEAVES + r"""
 const unsettled=()=>Object.keys(localStorage).some(key=>key.startsWith('console-save:'));
 check(unsettled(),'The first send is not open after the reload.');
 refuse();
 for(const end=performance.now()+4500;unsettled() && performance.now()<end;) await paint();
 check(!unsettled(),'The page does not read the refusal.');
 await paint();
 savePicture();
 await new Promise(done=>setTimeout(done));
""" + NEXT_CARD_OPENS + r"""
 check(box().value===WORDS+'\nImage: /pictures/0123456789abcdef0123.png\n',
  'The next card does not have only the words and the picture. It has '+JSON.stringify(box().value)+'.');
""".replace('WORDS', json.dumps(expected)))

    @unittest.skipUnless(shutil.which("google-chrome"), "Chrome is required for browser checks")
    def test_a_picture_goes_with_the_words_of_a_question_that_leaves(self) -> None:
        item = self.studio_team_question()
        with self.studio_review_server() as origin:
            self.open_studio_review_fixture(origin)
            self.studio_review_check(QUESTION_BOX + NEXT_TRY_WAITS + UPLOAD_STARTS + "document.querySelector('#list-search').focus();")
            self.withdraw_question(item)
            self.studio_review_check(QUESTION_LEAVES + r"""
 const tile=()=>message().form.querySelector('[data-upload]'),line=()=>message().form.querySelector('.paste-image-status');
 check(tile(),'The item message does not have the picture of the question. It has '+JSON.stringify(message().value)+'.');
 if(!tile()) return failures;
 await until(()=>uploadCount===2,limit(()=>'The item message does not upload the picture.'));
 const marked=pictureIsMarked(tile());
 failPicture(503);
 await marked;
 check(line().checkVisibility() && line().textContent==='The picture is not saved yet, because of a fault in the Studio. Keep this page open until it is saved.',
  'The item message does not say that the picture is not saved. It says '+line().textContent);
 nextTry();
 await new Promise(done=>setTimeout(done));
 await savePicture();
 check(message().value==='Keep the delivery note.\nImage: /pictures/0123456789abcdef0123.png\n' && !tile(),
  'The item message does not have the words and the picture one time. It has '+JSON.stringify(message().value)+'.');
""")

    @unittest.skipUnless(shutil.which("google-chrome"), "Chrome is required for browser checks")
    def test_a_question_draft_keeps_its_words_and_its_item_without_a_card(self) -> None:
        item = self.studio_team_question()
        browser = self.chrome()
        # The test ends each send with refuse(). It ends each read of the question card with loadQuestion() after holdQuestion=true.
        hook = browser.command("Page.addScriptToEvaluateOnNewDocument", {"source": """
 const read=window.fetch;
 window.fetch=async(url,options)=>{
  if(!String(url).includes(STUDIO)) return read(url,options);
  if(options?.method==='POST')
   return new Promise(done=>{window.refuse=()=>done(Response.json({reason:'The request changed.'},{status:400}));});
  if(window.holdQuestion) await new Promise(done=>{window.loadQuestion=done;});
  return read(url,options);
 };
""".replace("STUDIO", json.dumps(list_page.STUDIO_CARD_PATH))}, browser.session)
        self.addCleanup(browser.command, "Page.removeScriptToEvaluateOnNewDocument", hook, browser.session)
        with self.studio_review_server() as origin:
            self.open_studio_review_fixture(origin)
            self.studio_review_check(QUESTION_BOX + r"""
 box().value='Send this first.';
 box().dispatchEvent(new Event('input',{bubbles:true}));
 box().form.querySelector('[value=answer]').click();
""")
            browser.navigate("about:blank")
            # The page follows the first send after the reload, and nate starts a new answer.
            self.open_studio_review_fixture(origin)
            self.studio_review_check(QUESTION_BOX + UPLOAD_STARTS + """
 window.holdQuestion=true;
 document.querySelector('#list-search').focus();
""")
            _ = the_list.update(MORTY.id, item.id, {"next_step": "Read the new step."}, source="morty")
            self.studio_review_check(r"""
 window.postMessage('console-shown',location.origin);
 await until(()=>window.loadQuestion && !box(),limit(()=>'The new card does not wait for the question.'));
 const unsettled=()=>Object.keys(localStorage).some(key=>key.startsWith('console-save:'));
 check(unsettled(),'The first send is not open after the reload.');
 refuse();
 for(const end=performance.now()+4500;unsettled() && performance.now()<end;) await paint();
 check(!unsettled(),'The page does not read the refusal.');
 await paint();
 await savePicture();
 window.holdQuestion=false;
 loadQuestion();
 await until(box,limit(()=>'The new question card does not load.'));
 window.answer='Keep the delivery note.\n\nSend this first.\nImage: /pictures/0123456789abcdef0123.png\n';
 check(box().value===answer,'The new question card lost words or the picture. It has '+JSON.stringify(box().value)+'.');
 document.querySelector('#list-search').focus();
""")
            self.withdraw_question(item)
            self.studio_review_check(QUESTION_LEAVES + r"""
 check(message().value===answer,'The item message does not have the draft of the question. It has '+JSON.stringify(message().value)+'.');
""")

    def withdraw_question(self, item: list_records.ListItem) -> None:
        _ = the_list.close(MORTY.id, item.id, "Withdraw the question.", source=DWIGHT.name,
                           assigned_to=the_list.ListCloseCaller(DWIGHT, True))

    @unittest.skipUnless(shutil.which("google-chrome"), "Chrome is required for browser checks")
    def test_the_next_try_starts_when_the_later_picker_opens_again(self) -> None:
        _ = self.item_with_a_linked_card()
        with self.studio_review_server() as origin:
            self.open_table_row(origin)
            self.studio_review_check(NEXT_TRY_WAITS + r"""
 const form=card().querySelector('[data-feedback-form]'),toggle=form.querySelector('[data-later-toggle]');
 window.box=()=>form.querySelector('[data-schedule-words]');
 const openPicker=()=>{
  toggle.click();
  if(form.querySelector('[data-later-custom]').hidden) form.querySelector('[data-later-choose]').click();
 };
 openPicker();
""" + UPLOAD_STARTS + r"""
 const marked=pictureIsMarked(form.querySelector('[data-upload]'));
 toggle.click();
 await until(()=>!box(),limit(()=>'The picker does not close.'));
 failPicture(503);
 await marked;
 nextTry();
 await new Promise(done=>setTimeout(done));
 check(uploadCount===1,'The page sent the picture again without a box.');
 openPicker();
 await until(box,limit(()=>'The picker does not open again.'));
 await new Promise(done=>setTimeout(done));
 check(uploadCount===2,'The next try does not start when the picker opens again. The page sent the picture '+uploadCount+' times.');
 if(uploadCount!==2) return failures;
 await savePicture();
 check(box().value==='Keep the delivery note.\nImage: /pictures/0123456789abcdef0123.png\n',
  'The instruction does not have the picture. It has '+JSON.stringify(box().value)+'.');
""")

    @unittest.skipUnless(shutil.which("google-chrome"), "Chrome is required for browser checks")
    def test_a_card_that_closes_during_schedule_keeps_the_picture(self) -> None:
        _ = write_config_fixture(conf.path("review_links"), "undo_seconds=0\npage_refresh_seconds=300\n")
        item = self.item_with_a_linked_card()
        with self.studio_review_server() as origin:
            self.open_table_row(origin)
            self.studio_review_check(UPLOAD_STARTS + r"""
 const form=box().form,request=window.fetch;
 const held=new Promise(resolve=>{window.answerSchedule=resolve;});
 window.fetch=async(url,options)=>{
  const response=await request(url,options);
  if(options?.method==='POST' && url===location.pathname){window.scheduleIsSaved=true;await held;}
  return response;
 };
 const edit=(field,value)=>{field.value=value;field.dispatchEvent(new Event('input',{bubbles:true}));};
 form.querySelector('[data-later-toggle]').click();
 if(form.querySelector('[data-later-custom]').hidden) form.querySelector('[data-later-choose]').click();
 edit(form.elements.until,'2030-11-30T09:00');
 edit(form.querySelector('[data-schedule-words]'),'Check tomorrow.');
 form.querySelector('[value=park]').click();
""")
            self.studio_wait("window.scheduleIsSaved")
            self.studio_review_check(r"""
 await until(()=>row(1).hidden,limit(()=>'The row does not leave at the press.'));
 check(!uploadSignal.aborted,'The upload stopped when the row left.');
 answerSchedule();
 await until(()=>!recordIsOpen(row(1)),limit(()=>'The card does not close.'));
""")
            self.studio_wait("!document.sendActive()")
            self.studio_review_check("await savePicture();window.earlierRow=row(1);")
            _ = the_list.update(MORTY.id, item.id, {"title": "Check the new window"}, source="morty")
            self.studio_review_check(r"""
 const title=()=>row(1)?.querySelector('[data-label="Item"] strong').textContent;
 window.postMessage('console-shown',location.origin);
 await until(()=>title()==='Check the new window' && row(1)!==earlierRow,limit(()=>'The row does not change. Its title is '+title()+'.'));
""" + NEXT_CARD_OPENS + r"""
 check(box().value==='Keep the delivery note.\nImage: /pictures/0123456789abcdef0123.png\n',
  'The card lost the picture after Schedule. It has '+JSON.stringify(box().value)+'.');
""")

    @unittest.skipUnless(shutil.which("google-chrome"), "Chrome is required for browser checks")
    def test_start_now_and_unpark_end_the_picture_of_the_instruction(self) -> None:
        _ = write_config_fixture(conf.path("review_links"), "undo_seconds=0\npage_refresh_seconds=300\n")
        list_settings.write_model(list_records.folder(MORTY.id), list_settings.Model.NEW)
        item = self.add("Check the window")
        run = list_records.ScheduledRun(NOW + timedelta(days=7), "Check the build.")
        # The item keeps its instruction until the work starts. Unpark removes the schedule.
        for action, schedule in (("start-now", replace(run, start=NOW)), ("unpark", list_records.NoSchedule.UNSET)):
            _ = the_list.update(MORTY.id, item.id, {"state": list_records.ItemState.SCHEDULED, "schedule": run}, source="nate")
            with (self.subTest(action=action), patch.object(change_page, "send_to_staff", return_value=change_page.DeliveryConfirmed()),
                  self.studio_review_server() as origin):
                self.open_table_row(origin)
                self.studio_review_check(INSTRUCTION_BOX + PICKER_OPENS + UPLOAD_STARTS + r"""
 card().querySelector('[value=ACTION]').click();
 await until(()=>document.sendActive(),limit(()=>'The save does not start.'));
""".replace("ACTION", action))
                self.studio_wait("!document.sendActive()")
                self.assertEqual(list_records.load(MORTY.id, item.id).schedule, schedule)
                self.studio_review_check(r"""
 await savePicture();
 if(!recordIsOpen(row(1))) await openRow(row(1));
""" + PICKER_OPENS + r"""
 check(box().value===WORDS,'The old instruction came back as a draft. The box has '+JSON.stringify(box().value)+'.');
""".replace("WORDS", json.dumps(schedule.words if isinstance(schedule, list_records.ScheduledRun) else "")))

    @unittest.skipUnless(shutil.which("google-chrome"), "Chrome is required for browser checks")
    def test_an_upload_that_ends_during_the_undo_time_leaves_no_draft(self) -> None:
        # The test ends the Undo time.
        _ = write_config_fixture(conf.path("review_links"), "undo_seconds=60\nundo_seconds.remove=60\npage_refresh_seconds=300\n")
        list_settings.write_model(list_records.folder(MORTY.id), list_settings.Model.NEW)
        item = self.add("Check the window")
        run = list_records.ScheduledRun(NOW + timedelta(days=7), "Check the build.")
        for action, saved in (("start-now", run.words), ("unpark", ""), ("remove", "")):
            _ = the_list.update(MORTY.id, item.id, {"state": list_records.ItemState.SCHEDULED, "schedule": run}, source="nate")
            instruction = action != "remove"
            with (self.subTest(action=action), patch.object(change_page, "send_to_staff", return_value=change_page.DeliveryConfirmed()),
                  self.studio_review_server() as origin):
                self.open_table_row(origin)
                self.studio_review_check((INSTRUCTION_BOX + PICKER_OPENS if instruction else "") + UPLOAD_STARTS + r"""
 window.pressed=box();
 const undoTime=()=>document.querySelector('[data-send-undo]')?.getAnimations()[0],request=window.fetch;
 let hold;
 window.fetch=async(url,options)=>{
  const response=await request(url,options);
  if(response.status===202) ({hold}=await response.clone().json());
  return response;
 };
 card().querySelector('[data-feedback-form] [value=ACTION]').click();
 await until(undoTime,limit(()=>'The page does not show Undo.'));
 await savePicture();
 undoTime().finish();
 check((await request('/send-hold/'+hold+'/send',{method:'POST'})).ok,'The server did not end the Undo time.');
""".replace("ACTION", action))
                self.studio_wait("!document.sendActive()")
                self.studio_review_check((r"""
 if(!recordIsOpen(row(1))) await openRow(row(1));
""" + PICKER_OPENS if instruction else " const box=()=>pressed;") + r"""
 check(box().value===SAVED,'The upload in the Undo time left a draft. The box has '+JSON.stringify(box().value)+'.');
""".replace("SAVED", json.dumps(saved)))

    @unittest.skipUnless(shutil.which("google-chrome"), "Chrome is required for browser checks")
    def test_undo_returns_the_words_and_the_picture(self) -> None:
        _ = write_config_fixture(conf.path("review_links"), "undo_seconds=60\nundo_seconds.remove=60\npage_refresh_seconds=300\n")
        list_settings.write_model(list_records.folder(MORTY.id), list_settings.Model.NEW)
        item = self.add("Check the window")
        run = list_records.ScheduledRun(NOW + timedelta(days=7), "Check the build.")
        _ = the_list.update(MORTY.id, item.id, {"state": list_records.ItemState.SCHEDULED, "schedule": run}, source="nate")
        for action in ("start-now", "unpark", "remove"):
            instruction = action != "remove"
            with self.subTest(action=action), self.studio_review_server() as origin:
                self.open_table_row(origin)
                self.studio_review_check((INSTRUCTION_BOX + PICKER_OPENS if instruction else "") + UPLOAD_STARTS + r"""
 const undoButton=()=>document.querySelector('[data-send-undo] button');
 card().querySelector('[data-feedback-form] [value=ACTION]').click();
 await until(undoButton,limit(()=>'The page does not show Undo.'));
 check(uploadSignal.aborted,'The press did not take the picture. The upload continues during the Undo time.');
 undoButton().click();
""".replace("ACTION", action))
                self.studio_wait("!document.sendActive()")
                self.studio_review_check(r"""
 if(!recordIsOpen(row(1))) await openRow(row(1));
""" + (PICKER_OPENS if instruction else "") + r"""
 await until(()=>uploadCount===2,limit(()=>'Undo did not return the picture. The page sent it '+uploadCount+' times.'));
 await savePicture();
 check(box().value==='Keep the delivery note.\nImage: /pictures/0123456789abcdef0123.png\n',
  'Undo did not return the words and the picture. The box has '+JSON.stringify(box().value)+'.');
""")

    @unittest.skipUnless(shutil.which("google-chrome"), "Chrome is required for browser checks")
    def test_close_item_sends_the_picture_that_uploads(self) -> None:
        from scripts.review_links.test_review_submissions import PNG

        _ = write_config_fixture(conf.path("review_links"), "undo_seconds=0\nundo_seconds.remove=0\npage_refresh_seconds=300\n")
        list_settings.write_model(list_records.folder(MORTY.id), list_settings.Model.NEW)
        item = self.add("Check the window")
        _ = the_list.update(MORTY.id, self.add("Check the linked card").id, {"related_to": (item.number,)}, source="morty")
        run = list_records.ScheduledRun(NOW + timedelta(days=7), "Check the build.")
        series = list_records.ScheduledSeries(run, repeat_rule.parse("FREQ=DAILY;COUNT=3"), 730)
        cases: tuple[tuple[str, Callable[[str], None], the_list.ItemChanges], ...] = (
            ("dialog", self.open_linked_card, {}), ("card", self.open_table_row, {}),
            ("repeat", self.open_table_row, {"state": list_records.ItemState.SCHEDULED, "schedule": series}))
        for case, open_card, changes in cases:
            _ = the_list.reopen(MORTY.id, item.id, source="nate")
            if changes:
                _ = the_list.update(MORTY.id, item.id, changes, source="nate")
            before = the_list.feedback_requests(list_records.load(MORTY.id, item.id))
            with (self.subTest(case=case), patch.object(change_page, "send_to_staff", return_value=change_page.DeliveryConfirmed()),
                  self.studio_review_server() as origin):
                open_card(origin)
                self.studio_review_check(UPLOAD_STARTS.replace("['picture']", f"[Uint8Array.from(atob('{PNG}'),c=>c.charCodeAt(0))]") + r"""
 window.pressed=box();
 const request=window.fetch;
 window.pictureSaves=0;
 window.fetch=async(url,options)=>{
  if(new URLSearchParams(options?.body).get('action')==='remove') window.sentPictures=new Headers(options.headers).get('X-Save-Pictures') ?? 'no';
  const response=await request(url,options);
  if(String(url).startsWith('/console/save-picture?')) window.pictureSaves++;
  return response;
 };
 card().querySelector('[data-feedback-form] [value=remove]').click();
 if(REPEATS) document.querySelector('.schedule-dialog[open] [data-done]').click();
""".replace("REPEATS", json.dumps(case == "repeat")))
                self.studio_wait("window.sentPictures")
                self.studio_review_check(" check(sentPictures==='1','Close item sent '+sentPictures+' picture with the words.');")
                self.studio_wait("pictureSaves && !document.sendActive()")
                self.studio_review_check(r"""
 await savePicture();
 check(!pressed.value && pictureSaves===1,'Close item left a draft or repeated the picture. '+JSON.stringify([pressed.value,pictureSaves]));
""")
                saved = the_list.feedback_requests(list_records.load(MORTY.id, item.id))
                words = [entry.words for request, entry in saved.items() if request not in before]
                self.assertEqual(sum("Keep the delivery note." in entry for entry in words), 1, words)
                picture, = (entry for entry in words if "Picture 1 (screen.png) " in entry)
                self.assertEqual(Path(picture.split("(screen.png) ")[1]).read_bytes(), base64.b64decode(PNG))

    @unittest.skipUnless(shutil.which("google-chrome"), "Chrome is required for browser checks")
    def test_the_next_card_shows_that_a_picture_is_not_saved(self) -> None:
        _ = self.item_with_a_linked_card()
        for status, line in ((503, "The picture is not saved yet, because of a fault in the Studio. Keep this page open until it is saved."),
                             (400, "The picture is not saved yet, because the Studio refused it. "
                                   + "It stays here and goes with your words when you press Send.")):
            with self.subTest(status=status), self.studio_review_server() as origin:
                self.open_linked_card(origin)
                self.studio_review_check(NEXT_TRY_WAITS + UPLOAD_STARTS + r"""
 const marked=pictureIsMarked(card().querySelector('[data-upload]'));
""" + CARD_LEAVES + r"""
 failPicture(STATUS);
 await marked;
 if(STATUS===503) nextTry();
 await new Promise(done=>setTimeout(done));
 check(uploadCount===1,'The page sent the picture again without a card.');
""".replace("STATUS", str(status)) + NEXT_CARD_OPENS + r"""
 const tile=()=>card().querySelector('[data-upload]'),line=()=>card().querySelector('.paste-image-status');
 check(tile()?.dataset.reason===LINE,'The next card does not mark the picture. It shows '+tile()?.dataset.reason+'.');
 check(line()?.checkVisibility() && line().textContent===LINE,'The next card does not say that the picture is not saved. It says '+line()?.textContent);
 check(box().value==='Keep the delivery note.','The next card changed the words. It has '+JSON.stringify(box().value)+'.');
 if(STATUS===400){
  tile().querySelector('button').click();
 }else{
  check(uploadCount===2,'The next card does not start the next try. The page sent the picture '+uploadCount+' times.');
  savePicture();
  await until(()=>card().querySelector('[data-paste-image-name]'),limit(()=>'The next try did not save the picture.'));
 }
 check(!tile() && !line().textContent,'The line about the picture stays. It says '+line().textContent);
""".replace("STATUS", str(status)).replace("LINE", json.dumps(line)))

    @unittest.skipUnless(shutil.which("google-chrome"), "Chrome is required for browser checks")
    def test_a_late_answer_does_not_put_a_stopped_picture_back(self) -> None:
        _ = self.item_with_a_linked_card()
        for stop, act, words in (
                ("delete", "card().querySelector('[data-upload=pending] button').click();", "Keep the delivery note."),
                ("clear", "box().value='';box().dispatchEvent(new Event('input',{bubbles:true}));", ""),
                ("send", "card().querySelector('[data-feedback-form] [value=tell]').click();", "")):
            with (self.subTest(stop=stop), patch.object(change_page, "send_to_staff", return_value=change_page.DeliveryConfirmed()),
                  self.studio_review_server() as origin):
                self.open_linked_card(origin)
                # The picture is in its second card when it stops.
                self.studio_review_check(UPLOAD_STARTS + CARD_LEAVES + NEXT_CARD_OPENS + r"""
 check(card().querySelector('[data-upload=pending]') && !uploadSignal.aborted,'The next card does not have the upload.');
""" + act + r"""
 await until(()=>uploadSignal.aborted && box()?.value===WORDS,limit(()=>'The upload does not stop. The card has '+JSON.stringify(box()?.value)+'.'));
 await savePicture();
 check(box()?.value===WORDS && !card().querySelector('[data-upload],[data-paste-image-name]'),
  'The late answer put the picture back. The card has '+JSON.stringify(box()?.value)+'.');
""".replace("WORDS", json.dumps(words)))

    @unittest.skipUnless(shutil.which("google-chrome"), "Chrome is required for browser checks")
    def test_a_late_answer_does_not_put_a_picture_back_after_a_reload(self) -> None:
        _ = self.item_with_a_linked_card()
        started, answer, ended = threading.Event(), threading.Event(), threading.Event()

        def save(_media_type: str, _data: str) -> Path:
            started.set()
            _ = answer.wait(TEST_HANG_GUARD_SECS)
            ended.set()
            return Path("/pictures/0123456789abcdef0123.png")

        with patch.object(review_submissions, "save_pasted_image", side_effect=save), self.studio_review_server() as origin:
            self.addCleanup(answer.set)
            self.open_table_row(origin)
            self.studio_review_check(UPLOAD_STARTS.replace("window.fetch=(path", "window.heldFetch=(path")
                                     .replace(" await until(()=>window.savePicture", " return failures;\n await until(()=>window.savePicture"))
            self.assertTrue(started.wait(TEST_HANG_GUARD_SECS))
            self.reload_studio()
            self.studio_review_check(FIELD_IN_USE + "release();" + MESSAGE_BOX
                                     + "if(!recordIsOpen(row(1))) await openRow(row(1));await until(box);")
            answer.set()
            self.assertTrue(ended.wait(TEST_HANG_GUARD_SECS))
            # This answer comes after the held answer.
            self.studio_review_check(r"""
 await (await fetch(location.pathname,{cache:'no-store'})).text();
 check(box().value==='Keep the delivery note.' && !card().querySelector('[data-upload],[data-paste-image-name]'),
  'The card shows a picture after the reload. It has '+JSON.stringify(box().value)+'.');
""")

    @unittest.skipUnless(shutil.which("google-chrome"), "Chrome is required for browser checks")
    def test_open_card_keeps_an_upload_when_nate_answers_a_question(self) -> None:
        item = self.item_with_a_linked_card()
        _ = the_list.ask_question(MORTY.id, item.id, OWNER, 'Which width?', waits=False, request='width')
        with self.studio_review_server() as origin:
            self.open_table_row(origin)
            self.studio_review_check(UPLOAD_STARTS)
            step = 'The step after the question.'
            _ = the_list.update(MORTY.id, item.id, {'next_step': step}, source='morty')
            self.studio_review_check(r"""
 const reply=card().querySelector('[data-agent-reply] textarea');
 reply.value='The wide one.';
 reply.dispatchEvent(new Event('input',{bubbles:true}));
 card().querySelector('[data-agent-reply] [value="answer-question"]').click();
 box().focus();
 box().setSelectionRange(4,4);
""" + UPLOAD_STAYS.replace('NEW_CONTENT', json.dumps(step)))

    @unittest.skipUnless(shutil.which("google-chrome"), "Chrome is required for browser checks")
    def test_a_new_sequence_section_takes_the_words_of_the_add_box(self) -> None:
        item = self.item_with_a_linked_card()
        with self.studio_review_server() as origin:
            for number, (place, open_place) in enumerate((('linked card', self.open_linked_card), ('row', self.open_table_row))):
                with self.subTest(place=place):
                    added = self.add(f'Add this item {number}')
                    open_place(origin)
                    self.studio_review_check(WORDS_IN_ADD_BOX)
                    title = f'The agent title {number}'
                    _ = the_list.update(MORTY.id, 'L2', {'title': title}, source='morty')
                    step = self.refresh_after_agent_change(item, number)
                    self.studio_wait(f"card().textContent.includes({json.dumps(step)}) && " + WORDS_MOVED)
                    if place == 'row':
                        self.studio_wait("document.querySelector('[data-list-item][data-number=\"2\"] .list-row')"
                                         + f".textContent.includes({json.dumps(title)})")
                    self.studio_review_check(f"""
 check(used().getAttribute('aria-expanded')==='false','The match list stays closed.');
 used().focus();used().select();type(used,'#{added.number}');
 used().dispatchEvent(new KeyboardEvent('keydown',{{key:'Enter',bubbles:true}}));
""")
                    self.studio_wait("!used().value")
                    self.studio_wait(ADD_BOX_IS_CLOSED)
                    # The parallel link is on L2, so the Sequence of L1 does not show the added item.
                    self.assertIn(added.number, list_records.load(MORTY.id, 'L2').related_to)
            for delay, place, open_place in ((24, 'linked card', self.open_linked_card), (48, 'row', self.open_table_row)):
                with self.subTest(change='Starts save', place=place):
                    open_place(origin)
                    self.studio_review_check(WORDS_IN_ADD_BOX + f"""
 field.focus();field.select();type(used,'note');field.setSelectionRange(1,1);
 window.selected=()=>card().querySelector('[data-link-add-number][aria-selected="true"]')?.dataset.linkAddNumber;
 window.second=card().querySelectorAll('[data-link-add-number]')[1].dataset.linkAddNumber;
 field.dispatchEvent(new KeyboardEvent('keydown',{{key:'ArrowDown',bubbles:true}}));
 check(selected()===second,'ArrowDown selects the second match.');
 const choice=card().querySelector('[data-start-delay-choice]');
 choice.value='{delay}';choice.dispatchEvent(new Event('change',{{bubbles:true}}));
""")
                    self.studio_wait(f"card().querySelector('[data-start-delay=\"{delay}\"]') && "
                                     + WORDS_MOVED.replace('#2', 'note'))
                    self.studio_review_check(r"""
 check(used().getAttribute('aria-expanded')==='true' && selected()===second,'The open list keeps the second match: '+selected());
 type(used,'1');
 check(used().value==='n1ote','The next letter goes in at the cursor: '+used().value);
""")
            with self.subTest(change='other item'):
                self.open_table_row(origin)
                self.studio_review_check(WORDS_IN_ADD_BOX + r"""
 await openRow(row(2));
 window.card=()=>recordDetails(row(2));
""" + f"check({ADD_BOX_IS_CLOSED},'The add box of the other item is closed and empty.');")
            with self.subTest(change='card of the open row'):
                self.open_table_row(origin)
                self.studio_review_check(WORDS_IN_ADD_BOX + r"""
 window.link=number=>card().querySelector('[data-sequence-number="'+number+'"] [data-list-linked-card]');
 window.cardOf=number=>document.querySelector('[data-list-linked-overlay] [data-list-item][data-number="'+number+'"]');
 link(2).click();
""")
                self.studio_wait("cardOf(2) && link(1)")
                self.studio_review_check("link(1).click();")
                self.studio_wait(f"cardOf(1) && {ADD_BOX_IS_CLOSED}"
                                 + " && field.isConnected && field.value==='#2' && field.checkVisibility()")
            with self.subTest(change='sent answer'):
                _ = the_list.ask_question(MORTY.id, item.id, OWNER, 'Which width?', waits=False, request='width')
                self.open_table_row(origin)
                self.studio_review_check(WORDS_IN_ADD_BOX + r"""
 window.reply=()=>card().querySelector('[data-agent-reply] textarea');
 reply().focus();type(reply,'The wide one.');
 card().querySelector('[data-agent-reply] [value="answer-question"]').click();
""")
                self.studio_wait("!reply() && " + WORDS_MOVED)
            with self.subTest(change='place removed'):
                self.open_table_row(origin)
                self.studio_review_check(WORDS_IN_ADD_BOX.replace('"related"', '"after"'))
                for identity in ('L2', item.id):
                    _ = the_list.update(MORTY.id, identity, {'related_to': (), 'marks': frozenset[list_records.ItemMark](),
                                                             'blocked_by': ()}, source='morty')
                step = self.refresh_after_agent_change(item, 2)
                self.studio_wait(f"card().textContent.includes({json.dumps(step)})"
                                 + " && !card().querySelector('[data-sequence-number=\"2\"]') && used()!==field"
                                 + " && used().value==='#2' && used().checkVisibility()"
                                 + """ && card().querySelector('[data-sequence-add="after"][aria-expanded="true"]')""")

    @unittest.skipUnless(shutil.which("google-chrome"), "Chrome is required for browser checks")
    def test_filtered_answer_keeps_sequence_words(self) -> None:
        _ = write_config_fixture(conf.path("review_links"), "undo_seconds=0\n")
        studio = self.studio_team_question()
        list_settings.write_model(list_records.folder(MORTY.id), list_settings.Model.NEW)
        linked = self.add('Check the linked card')
        agent = self.add('Check the window')
        self.add_after(studio, linked.number)
        self.add_after(agent, linked.number)
        _ = the_list.ask_question(MORTY.id, agent.id, OWNER, 'Which width?', waits=False, request='width')
        with self.studio_review_server() as origin:
            for item, action in ((agent, 'answer-question'), (studio, 'answer')):
                with self.subTest(action=action):
                    self.chrome().navigate("about:blank")
                    self.check_filtered_answer(origin, item, action)

    def linked_studio_question(self) -> list_records.ListItem:
        _ = write_config_fixture(conf.path("review_links"), "undo_seconds=0\n")
        studio = self.studio_team_question()
        list_settings.write_model(list_records.folder(MORTY.id), list_settings.Model.NEW)
        linked = self.add('Check the linked card')
        self.add_after(studio, linked.number)
        _ = the_list.update(MORTY.id, linked.id, {'related_to': (studio.number,)}, source='morty')
        return studio

    @unittest.skipUnless(shutil.which("google-chrome"), "Chrome is required for browser checks")
    def test_hidden_sequence_words_do_not_keep_the_answer_dialog_open(self) -> None:
        _ = self.linked_studio_question()
        with self.studio_review_server() as origin:
            self.open_studio_review_fixture(origin, "#show=needs-me")
            self.studio_review_check(TYPE_IN_FIELD + """
 window.card=()=>recordDetails(row(1));
 await openRow(row(1));
""" + WORDS_IN_ADD_BOX + """
 row(1).querySelector('.list-toggle').click();
 row(1).querySelector('[data-wait-answer]').click();
 const choice=()=>dialog.querySelector('input[name=choice]');
 await until(choice);
 choice().click();
 dialog.querySelector('[value=answer]').click();
 await until(()=>!dialog.open,new Promise(done=>setTimeout(()=>done('The hidden words kept the answer dialog open.'),5000)));
""")

    @unittest.skipUnless(shutil.which("google-chrome"), "Chrome is required for browser checks")
    def test_dialog_answer_keeps_sequence_words_in_the_row(self) -> None:
        studio = self.linked_studio_question()
        with self.studio_review_server() as origin:
            self.check_filtered_answer(origin, studio, 'answer', in_dialog=True)

    def check_filtered_answer(self, origin: str, item: list_records.ListItem, action: str, *, in_dialog: bool = False) -> None:
        selector = '[data-agent-reply]' if action == 'answer-question' else '[data-studio-question-card] [data-review-form]'
        self.open_studio_review_fixture(origin, "#show=question")
        self.studio_review_check(TYPE_IN_FIELD + f"""
 window.itemRow=()=>row({item.number});
 window.card=()=>recordDetails(itemRow());
 window.reply=()=>card()?.querySelector('{selector} textarea');
 check(!itemRow().hidden,'The filter must show the question.');
 if(itemRow().hidden) return failures;
 await openRow(itemRow());
 await until(reply);
 window.beforeAnswer=itemRow().dataset.listCardVersion;
""" + WORDS_IN_ADD_BOX)
        if in_dialog:
            self.studio_review_check("""
 card().querySelector('[data-sequence-number="2"] [data-list-linked-card]').click();
 const back=()=>dialog.querySelector('[data-sequence-number="1"] [data-list-linked-card]');
 const limit=message=>new Promise(done=>setTimeout(()=>done(message),5000));
 await until(back,limit('The linked card has no link to the question.'));
 back().click();
 window.reply=()=>dialog.querySelector('[data-number="1"] [data-studio-question-card] [data-review-form] textarea');
 await until(reply,limit('The dialog does not show the question.'));
""")
        self.studio_review_check(f"""
 reply().focus();type(reply,'The wide one.');
 reply().form.querySelector('[value="{action}"]').click();
""")
        self.studio_wait("!document.sendActive() && (itemRow().hidden || !reply())")
        if in_dialog:
            self.studio_review_check("""
 check(!itemRow().hidden,'The answer in the dialog must keep the row visible.');
 if(dialog.open) close();
""")
        self.studio_wait("itemRow().dataset.listCardVersion!==beforeAnswer && !reply()")
        self.studio_review_check("""
 // The message box can also keep the row when Studio returns the answer words.
 const message=card().querySelector('[data-feedback-form] textarea[name=words]');
 if(message?.value){
  message.value='';message.dispatchEvent(new Event('input',{bubbles:true}));
  await paint();
 }
 check(recordIsOpen(itemRow()) && !itemRow().hidden && used()?.checkVisibility() && used().value==='#2',
  'The answer must keep the item open and show #2 in the add box.');
""")
        if action == 'answer-question':
            self.studio_review_check("""
 used().focus();used().select();document.execCommand('delete');
 await paint();
 check(used().checkVisibility() && !used().value,'The empty add box must stay open while nate edits it.');
 used().dispatchEvent(new KeyboardEvent('keydown',{key:'Escape',bubbles:true}));
""")
        else:
            self.studio_review_check("""card().querySelector('[data-sequence-add][aria-expanded="true"]').click();""")
        self.studio_review_check("""
 await paint();
 check(!itemRow()?.getClientRects().length,'The item must leave Questions to me when the add box closes.');
""")

    @unittest.skipUnless(shutil.which("google-chrome"), "Chrome is required for browser checks")
    def test_reopened_item_stays_after_nate_clears_the_sequence_box(self) -> None:
        item = self.item_with_a_linked_card()
        with self.studio_review_server() as origin:
            self.open_table_row(origin)
            self.studio_review_check("window.itemRow=()=>row(1);" + WORDS_IN_ADD_BOX)
            _ = the_list.close(MORTY.id, item.id, "The work is complete.", source="morty")
            self.studio_review_check("window.postMessage('console-shown',location.origin);")
            self.studio_wait("itemRow()?.dataset.state==='Closed'")
            self.studio_review_check("""
 used().value='';used().dispatchEvent(new Event('input',{bubbles:true}));
""")
            _ = the_list.reopen(MORTY.id, item.id, source="nate")
            self.studio_review_check("window.postMessage('console-shown',location.origin);")
            self.studio_wait("itemRow() && itemRow().dataset.state!=='Closed'")
            self.studio_review_check("""
 const words=(await openRow(row(1))).querySelector('[data-feedback-form] textarea[name=words]');
 words.focus();document.execCommand('insertText',false,'A note.');
 words.select();document.execCommand('delete');
 await paint();
 check(row(1) && !row(1).hidden,'The open item must stay when the message is empty.');
""")

    @unittest.skipUnless(shutil.which("google-chrome"), "Chrome is required for browser checks")
    def test_a_saved_add_does_not_return_its_words_to_a_row_that_nate_opened_again(self) -> None:
        _ = self.item_with_a_linked_card()
        added = self.add('Add this item')
        with self.studio_review_server() as origin:
            self.open_table_row(origin)
            self.studio_review_check(WORDS_IN_ADD_BOX + f"""
 const send=window.fetch,answered=new Promise(resolve=>{{window.answer=resolve;}});
 window.fetch=async(url,options)=>{{
  const response=await send(url,options);
  if(options?.method==='POST' && url===location.pathname){{window.addIsSaved=true;await answered;}}
  return response;
 }};
 field.focus();field.select();type(used,'#{added.number}');
 field.dispatchEvent(new KeyboardEvent('keydown',{{key:'Enter',bubbles:true}}));
""")
            self.studio_wait("window.addIsSaved")
            self.assertIn(added.number, list_records.load(MORTY.id, 'L2').related_to)
            self.studio_review_check(r"""
 const toggle=row(1).querySelector('.list-toggle');
 toggle.click();await paint();toggle.click();await paint();
 answer();
""")
            self.studio_wait("used() && !used().value")
            self.studio_wait(ADD_BOX_IS_CLOSED)

    @unittest.skipUnless(shutil.which("google-chrome"), "Chrome is required for browser checks")
    def test_a_refusal_text_stays_until_the_next_sequence_action(self) -> None:
        item = self.item_with_a_linked_card()
        select = r"""
 used().value='DELAY';used().dispatchEvent(new Event('change',{bubbles:true}));
"""
        with self.studio_review_server() as origin:
            self.open_table_row(origin)
            self.open_start_menu()
            _ = the_list.update(MORTY.id, item.id, {'start_delay_hours': 1}, source='morty')
            step = self.refresh_after_agent_change(item, 0)
            self.studio_review_check(FIELD_STAYS + select.replace('DELAY', '24'))
            error = "card().querySelector('[data-unlink-error]')"
            self.studio_wait(f"used()!==field && card().textContent.includes({json.dumps(step)})"
                             + f" && !{error}.hidden && {error}.textContent.includes('The wait changed.')")
            self.studio_review_check(select.replace('DELAY', '48'))
            self.studio_wait(f"""card().querySelector('[data-start-delay="48"]') && {error}.hidden""")
            self.studio_review_check(f"""
 const button=card().querySelector('[data-sequence-add]'),error={error};
 button.click();
 document.activeElement.dispatchEvent(new KeyboardEvent('keydown',{{key:'Enter',bubbles:true}}));
 check(error.textContent.startsWith('Type an item number'),'An empty add box asks for a number.');
 button.click();
 check(error.hidden,'The text goes away with the add box.');
""")

    def open_start_menu(self) -> None:
        self.studio_review_check(r"""
 window.used=()=>card().querySelector('[data-start-delay-choice]');
 window.field=used();
""")
        self.studio_click("used()")
        self.assertIs(self.studio_evaluate("field.matches(':open')"), True, 'The mouse press must open the "Starts" menu.')

    @unittest.skipUnless(shutil.which("google-chrome"), "Chrome is required for browser checks")
    def test_the_start_menu_stays_until_nate_selects_a_value_or_closes_it(self) -> None:
        item = self.item_with_a_linked_card()
        cases = (('old detail', 'close', 0), ('old detail', 'select', 1),
                 ('linked card', 'close', 0), ('linked card', 'select', 24),
                 ('row', 'close', 0), ('row', 'select', 48))
        with self.studio_review_server() as origin:
            # The server keeps a copy of the detail that it read.
            self.open_studio_review_fixture(origin)
            self.studio_review_check("await openRow(row(1));")
            for number, (place, end, delay) in enumerate(cases):
                with self.subTest(place=place, end=end):
                    step = f'The current step {number}.'
                    _ = the_list.update(MORTY.id, item.id, {'next_step': step, 'start_delay_hours': 0}, source='morty')
                    if place == 'old detail':
                        self.open_studio_review_fixture(origin)
                        self.studio_review_check(FIELD_IN_USE + r"""
 if(!recordIsOpen(row(1))) row(1).querySelector('.list-toggle').click();
""")
                        self.studio_wait("old() && card().querySelector('[data-start-delay-choice]')")
                        self.open_start_menu()
                        self.studio_review_check("release();")
                    else:
                        open_place = self.open_linked_card if place == 'linked card' else self.open_table_row
                        open_place(origin)
                        self.open_start_menu()
                        step = self.refresh_after_agent_change(item, number)
                    self.studio_review_check(FIELD_STAYS)
                    if end == 'close':
                        # Escape closes the menu, and the menu keeps the focus.
                        self.title_key(self.chrome(), 'Escape')
                    else:
                        self.studio_review_check(
                            f"field.value='{delay}';field.dispatchEvent(new Event('change',{{bubbles:true}}));")
                    self.studio_wait(f"!old() && card().textContent.includes({json.dumps(step)})"
                                     + f""" && card().querySelector('[data-start-delay="{delay}"]')""")
            with self.subTest(change='page script'):
                self.open_table_row(origin)
                self.open_start_menu()
                self.studio_review_check("document.querySelector('[data-page-status]').dataset.scriptVersion='older-script';")
                _ = self.refresh_after_agent_change(item, len(cases))
                self.studio_review_check(FIELD_STAYS)
                browser = self.chrome()
                browser.loaded.clear()
                self.title_key(browser, 'Escape')
                deadline = time.monotonic() + 20
                while not browser.loaded:
                    _ = browser.read(deadline)

    @unittest.skipUnless(shutil.which("google-chrome"), "Chrome is required for browser checks")
    def test_studio_reads_detail_on_open_and_retains_the_draft(self) -> None:
        source = self.add("Check the first card", number=1)
        target = self.add("Check the linked card", number=2)
        _ = the_list.update(MORTY.id, source.id, {"related_to": (2,), "next_step": "Read https://example.test/result."},
                            source="morty")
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
 await wait(()=>detail().querySelector('[data-feedback-form]'));
 check(reads===2 && detail().querySelector('.list-field-done_when') &&
  detail().querySelector('.list-log') && row(1).querySelector('.list-row [data-tag-editor]') &&
  !detail().querySelector('[data-tag-editor]'),
  'The page reads again by itself and shows fields, log and the form; the tag field stays in the row.');
 const draft=detail().querySelector('textarea[name="words"]');
 draft.focus();draft.value='My unsent draft.';draft.dispatchEvent(new Event('input',{bubbles:true}));
 const initial=document.querySelector('[data-list]');
 dispatchEvent(new MessageEvent('message',{source:parent,origin:location.origin,data:'console-shown'}));
 await wait(()=>studioResponse!==undefined);
 check(studioResponse===304 && initial.isConnected,'The first refresh keeps the original list.');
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
  await wait(()=>item.querySelector('[data-label="Next step"]').textContent.includes('The card has a new next step.'));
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
                link = """document.querySelector('[data-number="1"] [data-label="Next step"] a')"""
                self.assertEqual(self.studio_evaluate(link + ".href"), "https://example.test/result")
                # Use a local target so Chrome never contacts the example site.
                _ = self.studio_evaluate(link + ".href='about:blank#step'")
                for key in (False, True):
                    tabs = {tab["targetId"] for tab in browser.tabs()}
                    if key:
                        _ = self.studio_evaluate(link + ".focus()")
                        for event in ("keyDown", "keyUp"):
                            _ = browser.command("Input.dispatchKeyEvent", {"type": event, "key": "Enter",
                                "code": "Enter", "windowsVirtualKeyCode": 13, "text": "\r" if event == "keyDown" else ""},
                                browser.session)
                    else:
                        self.studio_click(link)
                    opened = [tab["targetId"] for tab in browser.tabs() if tab["targetId"] not in tabs]
                    self.assertEqual(len(opened), 1)
                    browser.close_tab(opened[0])
                    self.assertIs(self.studio_evaluate(f"recordIsOpen({link}.closest('[data-list-item]'))"), False)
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
                          item_type=list_records.NoItemType.ABSENT)
        open_item = self.add("Keep a linked item open", number=413)
        waiting = self.add("Ask for a decision", marks=frozenset({list_records.ItemMark.NEEDS_ME}), number=464)
        umbrella = self.add("The workflow is consistent and simple", number=494)
        _ = the_list.update(MORTY.id, umbrella.id, {"related_to": (open_item.number, closed.number, waiting.number)},
                            source="morty")
        _ = the_list.make_top_priority(MORTY.id, umbrella.id)
        root = self.root / "reviews"
        initial = self.render_card_fixture(root, include_counts=False).decode()
        _ = the_list.update(MORTY.id, closed.id, {'item_type': list_records.ItemType.BUG}, source='morty')
        _ = the_list.close(MORTY.id, closed.id, "The check passed.", source="morty")
        fresh = self.render_card_fixture(root, include_counts=False).decode()
        steps = r'''
 const item=number=>document.querySelector('[data-number="'+number+'"]');
 const links=()=>recordDetails(item(494)).querySelector('[data-linked-items]');
 const states=()=>[...links().querySelectorAll('.list-state')].map(badge=>badge.textContent).join(',');
 const heading=()=>links().querySelector('.sequence-parallel').innerText;
 check(states()==='Working,Working,Working,Needs me,Working','The boxes show the states from the first page.');
 check(heading()==='STEP 1 · NOW','The label marks the first open step.');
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
 check(heading()==='STEP 1 · NOW','The Closed item stays in the same step after refresh.');
 check(typeIcon(210)?.dataset.itemType==='bug','The earlier item gains an icon.');
 check(!focusedIcon.isConnected && document.activeElement===typeIcon(413),
  'Focus stays on the same linked item after the refresh replaces its icon.');
 const sectionRight=links().getBoundingClientRect().right;
 const badges=[...links().querySelectorAll('.list-state')].map(badge=>badge.getBoundingClientRect());
 const stateBadges=[...links().querySelectorAll('.list-state:not([data-item-mark])')];
 check(stateBadges.every(badge=>badge.getBoundingClientRect().left===badges[0].left),
  'State badges start in the same column.');
 check(badges.every(badge=>sectionRight-badge.right>=8),'Each badge has at least 8 px to the section edge.');
 check([...links().querySelectorAll('.sequence-item')].every(card=>getComputedStyle(card).borderLeftWidth==='3px'),
  'Each card has a colored edge.');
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
    def test_browser_a_tag_word_in_a_text_filters_the_list(self) -> None:
        source = self.add("Use the GPU", number=2517)
        other = self.add("Another GPU item", number=2518)
        untagged = self.add("GPU without a tag", number=2519)
        for item in (source, other):
            _ = the_list.add_tag(MORTY.id, item.id, list_records.Tag("gpuhana"), source="morty")
        _ = the_list.update(MORTY.id, source.id, {
            "description": "Same GPU work as #gpuhana and #2518. Keep #unknown as text.\n\n```\nGPU\n```",
        }, source="morty")
        _ = the_list.update(MORTY.id, source.id, {
            "latest_status": "The status names #gpuhana.", "next_step": "Test #gpuhana."}, source="morty")
        _ = the_list.update(MORTY.id, untagged.id, {"next_step": "Test #gpuhana."}, source="morty")
        self.browser_action_sequence(r'''
 const description=recordDetails(row).querySelector('[data-description-text]');
 const links=[...description.querySelectorAll('a')];
 check(links.map(link=>link.textContent).join(',')==='#gpuhana,#2518',
  'Only the known tag and the item number are links.');
 const code=description.querySelector('code'),copy=description.querySelector('[data-copy-code]');
 const text=code.textContent,search=document.querySelector('#list-search');
 const marked=new Promise(resolve=>{
  const observer=new MutationObserver(()=>{
   if(!code.querySelector('mark[data-search-match]')) return;
   observer.disconnect();resolve();
  });
  observer.observe(code,{childList:true});
 });
 search.value='GPU';
 search.dispatchEvent(new InputEvent('input',{bubbles:true}));
 await marked;
 check(code.textContent===text && copy && description.querySelector('[data-copy-code]')===copy,
  'The code keeps its text and copy button.');
 check(links[0].querySelector('mark[data-search-match]')?.textContent==='gpu','The tag link marks the search.');
 const filtered=new Promise(resolve=>addEventListener('hashchange',resolve,{once:true}));
 links[0].querySelector('mark').click();
 await filtered;
 const shown=[...document.querySelectorAll('[data-list-item]')].filter(item=>!item.hidden)
  .map(item=>item.dataset.number).sort().join(',');
 check(shown==='2517,2518','The tag link shows only the items with that tag.');
 check(document.querySelector('[data-picker="tag"] [data-value-pill="gpuhana"]'),'The Tag filter shows the tag.');
''', reduced_motion=True, add_item=False, open_number=source.number)
        with self.studio_review_server() as origin:
            self.open_studio_review_fixture(origin)
            self.studio_review_check(r"""
 const shown=()=>[...document.querySelectorAll('[data-list-item]')].filter(item=>!item.hidden && item.getClientRects().length)
  .map(item=>item.dataset.number).sort().join(',');
 const press=async(link,message)=>{
  const filtered=new Promise(resolve=>addEventListener('hashchange',resolve,{once:true}));
  link.click();
  await filtered;
  await until(()=>shown()==='2517,2518');
  check(document.querySelector('[data-picker="tag"] [data-value-pill="gpuhana"]'),message+' filters the List for the tag.');
 };
 const back=async()=>{history.back();await until(()=>shown()==='2517,2518,2519');};
 const step=number=>row(number).querySelector('[data-label="Next step"] a');
 await press(step(2517),'The tag in the next step');
 check(!recordIsOpen(row(2517)),'The tag in the next step leaves the row closed.');
 await back();
 await press(step(2519),'The tag in the next step of an item without the tag');
 await back();
 const status=[...(await openRow(row(2517))).querySelectorAll('a[data-list-tag-link]')]
  .find(link=>link.parentElement.textContent==='The status names #gpuhana.');
 await press(status,'The tag in the status');
 check(recordIsOpen(row(2517)),'The tag in the status leaves the row open.');
""")

    @unittest.skipUnless(shutil.which("google-chrome"), "Chrome is required for browser checks")
    def test_browser_a_mouse_press_on_a_link_in_the_item_dialog_goes_to_its_place(self) -> None:
        for number, status in ((2517, "Read item 2518."), (2518, "The status names #gpuhana."), (2519, "Read item 2517.")):
            item = self.add(f"GPU item {number}", number=number)
            if number != 2519:
                _ = the_list.add_tag(MORTY.id, item.id, list_records.Tag("gpuhana"), source="morty")
            _ = the_list.update(MORTY.id, item.id, {"latest_status": status, "next_step": "Test #gpuhana."}, source="morty")
        dialog = "document.querySelector('[data-list-review-dialog]')"
        row = "document.querySelector('[data-list-item][data-number=\"%d\"]')"
        # The scripted click() of a test follows a link before the dialog takes its Back step. A mouse press does not.
        link = "[...(%s?.querySelectorAll('a.list-number-reference') ?? [])].find(link=>link.textContent==='%s' && %s)"
        in_status = "link.parentElement.textContent.startsWith('%s')"
        shows = ("[...document.querySelectorAll('[data-list-item]')].filter(item=>!item.closest('dialog') && !item.hidden"
                 " && item.getClientRects().length).map(item=>item.dataset.number).sort().join(',')==='%s'")

        def shows_in_dialog(number: int) -> str:
            return f"{dialog}.open && {dialog}.querySelector('[data-list-item]')?.dataset.number==='{number}'"

        with self.studio_review_server() as origin:
            self.open_studio_review_fixture(origin)
            self.studio_review_check("await openRow(row(2519));")
            self.studio_click(link % (f"recordDetails({row % 2519})", "2517", in_status % "Read item"))
            item_link = link % (dialog, "2518", in_status % "Read item")
            self.studio_wait(f"{shows_in_dialog(2517)} && {item_link}")
            self.studio_click(item_link)
            tag_link = link % (dialog, "#gpuhana", in_status % "The status names")
            self.studio_wait(f"{shows_in_dialog(2518)} && {tag_link}")
            self.studio_click(tag_link)
            # The dialog sets 'manual' while its history entry is open.
            self.studio_wait(f"!{dialog}.open && history.scrollRestoration==='auto' && {shows % '2517,2518'}")
            self.studio_review_check(f"await paint();check({shows % '2517,2518'},'The List keeps the filter.');")
            _ = self.studio_evaluate("history.back()")
            self.studio_wait(f"!{dialog}.open && {shows % '2517,2518,2519'}")
            # A second press on the same tag must not keep a row open at a later Back.
            next_step = link % (row % 2517, "#gpuhana", "link.closest('[data-label=\"Next step\"]')")
            self.studio_click(next_step)
            self.studio_wait(shows % "2517,2518")
            self.studio_click(next_step)
            self.studio_wait("location.hash==='#'+new URLSearchParams({tag:JSON.stringify(['gpuhana'])})")
            self.studio_click(next_step)
            self.studio_click("document.querySelector('[data-picker=\"tag\"] [data-value-pill] button')")
            self.studio_wait(shows % "2517,2518,2519")
            self.studio_review_check("await openRow(row(2517));")
            _ = self.studio_evaluate("history.back()")
            self.studio_wait(shows % "2517,2518")
            self.studio_review_check("await paint();check(!recordIsOpen(row(2517)),'Back closes the row again.');")

    @unittest.skipUnless(shutil.which("google-chrome"), "Chrome is required for browser checks")
    def test_browser_the_loaded_question_card_links_a_tag(self) -> None:
        question = self.team_question_with_context(" Compare #gpuhana, not #other.")
        tagged = self.add("Use the GPU", number=2518)
        _ = the_list.add_tag(MORTY.id, tagged.id, list_records.Tag("gpuhana"), source="morty")
        card = f"document.querySelector('[data-list-item][data-number=\"{question.number}\"]')"
        links = f"[...recordDetails({card}).querySelectorAll('[data-studio-question-card][data-loaded=ready] a[data-list-tag-link]')]"
        with self.studio_review_server() as origin:
            self.open_studio_review_fixture(origin)
            self.studio_review_check(f"""
 await openRow({card});
 await until(()=>recordDetails({card}).querySelector('[data-studio-question-card][data-loaded=ready]'));
 check({links}.map(link=>link.textContent).join()==='#gpuhana','The loaded card links only the known tag.');
""")
            self.studio_click(links + "[0]")
            self.studio_wait(f"{card}.hidden && !document.querySelector('[data-list-item][data-number=\"2518\"]').hidden")

    def test_log_fences_leave_other_rows_visible_to_links_and_row_facts(self) -> None:
        target = self.add("The target", number=62)
        _ = the_list.add_tag(MORTY.id, target.id, list_records.Tag("gpuhana"), source="morty")
        item = self.add("Separate log texts", number=71)
        for status in ("First ```", "See item 62 and #gpuhana.", "Last ```", "Done."):
            item = the_list.update(MORTY.id, item.id, {"latest_status": status}, source="morty")
        entry = list_page.ListRecord(MORTY.id, item)
        self.assertEqual(list_page.prose_references(entry, list_page.facts_log(entry)), ([62], ["gpuhana"]))
        self.assertRegex(self.render_sequence_detail(item), r"See item <a [^>]+>62</a> and <a [^>]+>#gpuhana</a>")

    def test_delivery_lines_and_log_fields_match_the_saved_references(self) -> None:
        before = self.add("The earlier task", number=5)
        item = self.add("Show separate fields", number=71)
        target = self.add("The target", number=2275)
        _ = the_list.add_tag(MORTY.id, target.id, list_records.Tag("gpuhana"), source="morty")
        first, words, last = "First ```", "See #2275 and #gpuhana", "then ```"
        status = f"Done.\nHow: {first}\nWhere: {words}\nProof: {last}"
        closed = replace(item, state=list_records.ItemState.CLOSED, latest_status=status, closed=NOW, closed_by="nate")
        added = list_records.FieldChange("Added", {"next_step": first, "latest_status": f"{words} {last}"})
        logged = replace(item, description="Check the log.", log=(list_records.ItemChange(NOW, added, "nate"),))
        for place, shown in (("data-list-done", closed), ('class="list-log-panel"', logged)):
            with self.subTest(place=place):
                entry = list_page.ListRecord(MORTY.id, shown)
                facts = list_page.prose_references(entry, list_page.facts_log(entry))
                self.assertEqual(facts, ([2275], ["gpuhana"]))
                card = self.render_sequence_detail(shown).split(place, 1)[1].split("</section>", 1)[0]
                labels = re.findall(r'<a class="list-number-reference"[^>]*>#([^<]+)</a>', card)
                self.assertEqual(labels, [str(facts[0][0]), facts[1][0]])

        list_settings.write_model(list_records.folder(MORTY.id), list_settings.Model.NEW)
        for dependency in (before, target):
            with self.subTest(after=dependency.number):
                after = list_records.ItemDependency(dependency.number, the_list.AFTER_CONDITION)
                change = list_records.FieldChange("Updated", {"blocked_by": (after,)})
                task = replace(item, log=(list_records.ItemChange(NOW, change, "nate"),))
                entry = list_page.ListRecord(MORTY.id, task)
                self.assertEqual(list_page.prose_references(entry, list_page.facts_log(entry)), ([dependency.number], []))
                self.assertRegex(self.render_sequence_detail(task), rf"After</dt><dd>item <a [^>]+>{dependency.number}</a>")

    def test_each_text_of_an_item_links_existing_items_and_tags(self) -> None:
        """List 2268 and List 2517: a missing item or tag, code and a URL get no link."""
        named = self.add("The named item", number=62)
        _ = the_list.add_tag(MORTY.id, named.id, list_records.Tag("gpuhana"), source="morty")
        words = ("reads item 62, item 9999, `item 62`, #gpuhana, #other, `#gpuhana`, #1, #90fe42, https://x.test/a#gpuhana"
                 " and https://x.test/62#62.")
        linked = (r' reads item <a class="list-number-reference" data-list-linked-card aria-haspopup="dialog"'
                  rf' href="#item={MORTY.id}%2FL62" title="The named item">62</a>, item 9999,'
                  r' (<code>item 62</code>|`item 62`),'
                  rf' <a class="list-number-reference" data-list-tag-link href="{page_frame.list_tag_fragment("gpuhana")}">#gpuhana</a>,'
                  r' #other, (<code>#gpuhana</code>|`#gpuhana`), #1, #90fe42,'
                  r' <a (class="item-url" )?href="https://x.test/a#gpuhana" [^>]*>https://x.test/a#gpuhana</a>'
                  r' and <a (class="item-url" )?href="https://x.test/62#62"'
                  r' [^>]*>https://x.test/62#62</a>\.')
        item = self.add("Name an item in each text", number=71)
        _ = the_list.update(MORTY.id, item.id, {"latest_status": f"The log row {words}"}, source="morty")
        item = the_list.update(MORTY.id, item.id, {
            "latest_status": f"The status {words}", "next_step": f"The next step {words}",
            "done_when": f"The done text {words}", "description": f"The description {words}"}, source="morty")
        question = question_record.Question("Q1", NOW.isoformat(), f"The question {words}",
                                            question_record.Answer(f"The answer {words}", NOW.isoformat()))
        asked = replace(item, questions=(question,))
        delivered = replace(item, state=list_records.ItemState.DELIVERED)
        moved = self.add("Move a study", number=72, item_type=list_records.ItemType.BUG)
        study = replace(investigation.write_record(OWNER.id, "First study", f"The moved question {words}", waiting_why="Wait."),
                        answer=f"The moved answer {words}")
        key = investigation.investigation_record_key(study)
        bug = the_list.report_from_investigation(study, list_records.ReportKind.BUG, key)
        the_list.save_moved_investigations(MORTY.id, moved.id, the_list.MovedInvestigations(
            (bug,), {key: investigation.history_fields(study, bug)}, ()))
        closed = self.add("Close an item", number=73)
        closed = the_list.close(MORTY.id, closed.id, f"The closing words {words}", source="morty")
        old_study = investigation.write_record(OWNER.id, "Old study", f"The old question {words}", waiting_why="Wait.")
        _ = investigation.answer(OWNER.id, old_study.id, f"The old answer {words}")
        imported = self.add("Import an item", number=84)
        imported = the_list.close(MORTY.id, imported.id, "Done.", source="morty")
        imported = replace(imported, reviews=(investigation.investigation_record_key(old_study),),
                           log=(replace(imported.log[0], source=the_list.CLOSED_IMPORT_SOURCE), *imported.log[1:]))
        self.assertTrue(the_list.closed_import(imported))
        entry = list_page.ListRecord(MORTY.id, imported)
        numbers, tags = list_page.prose_references(entry, list_page.facts_log(entry))
        self.assertIn(62, numbers)
        self.assertEqual(tags, ["gpuhana", "other"])
        import_detail = self.render_sequence_detail(imported)
        links = list_page.AnswerLinks(MORTY.id, list_page.ListLinks.loaded(MORTY.id), 85)
        reviewed = list_records.with_report(self.add("Read a review", number=85), list_records.ListReport(
            list_records.ReportKind.BUG, "proposal/sdlc/P1", "The page is slow."))
        reviews = {"proposal/sdlc/P1": review_items.ReviewItem(
            "proposal/sdlc/P1", "sdlc/P1", review_items.ReviewType.PROPOSAL, OWNER.id, OWNER.id, "A proposal",
            review_items.ReviewState.OPEN, review_items.ReviewTimes(NOW, NOW),
            (review_items.ReviewLog(NOW, "sdlc", f"Answer: The review answer {words}"),), (), review_items.ProposalLedgerSource(self.root / "proposals.md"))}
        self.assertEqual(list_page.review_answer_targets(list_page.ListRecord(MORTY.id, reviewed), reviews, links, frozenset()),
                         (links.target(62), "gpuhana"))
        review = list_page.review_links(reviewed, reviews, NOW, links)
        waiting = {key: replace(found, state=review_items.ReviewState.WAITING, waiting_why=f"The reason {words}", log=())
                   for key, found in reviews.items()}
        self.assertEqual(list_page.review_answer_targets(list_page.ListRecord(MORTY.id, reviewed), waiting, links, frozenset()),
                         (links.target(62), "gpuhana"))
        reason = list_page.review_links(reviewed, waiting, NOW, links)
        reported = list_records.with_report(self.add("Read a report", number=87), list_records.ListReport(
            list_records.ReportKind.BUG, investigation.investigation_record_key(old_study), f"The report {words}"))
        asks = self.add("Ask nate", number=88)
        _ = the_list.add_ask(MORTY.id, asks.id, kind=list_records.AskKind.CHOICE, target=OWNER.id, what=f"The what {words}",
                             why=f"The why {words}", config=False, requester=OWNER.id, source=OWNER.name,
                             details=list_records.ChoiceDetails(("Keep", "Undo"), f"The result {words}"))
        needed = self.add("Decide", number=89)
        _ = the_list.update(MORTY.id, needed.id, {"marks": frozenset({list_records.ItemMark.NEEDS_ME}),
                            "needs_me_sentence": f"The sentence {words}"}, source=OTHER.name)
        command = self.add("Run a command", number=90)
        command = the_list.update(MORTY.id, command.id, {"next_step": "Run this command: `check item 62 #gpuhana`"}, source="morty")
        step = list_page.item_progress(command, staff_names.read(), list_records.NoSchedule.UNSET).next_step_cell(command, lambda: links)
        self.assertIn("check item 62 #gpuhana", step)
        self.assertNotIn("<a ", step)
        detail = self.render_sequence_detail(asked)
        body = self.render_card_fixture(self.root / "reviews", include_counts=False).decode()
        row = body.split(f'data-key="{MORTY.id}/{item.id}"', 1)[1].split('<tr class="list-row">', 1)[1].split("</tr>", 1)[0]
        cell = row.split('<td data-label="Next step">', 1)[1].split("</td>", 1)[0]
        band = list_page.top_item_band(list_page.ListRecord(MORTY.id, item), NOW, staff_names.read(),
                                       links=lambda: list_page.ListLinks.loaded(MORTY.id), definition=workflow.FIXED)
        moved_detail = self.render_sequence_detail(list_records.load(MORTY.id, moved.id))
        reported_detail = self.render_sequence_detail(reported)
        asks_detail = self.render_sequence_detail(list_records.load(MORTY.id, asks.id))

        def waiting_row(number: int) -> str:
            return body.split(f'data-key="{MORTY.id}/L{number}"', 1)[1].split(' data-wait-cell>', 1)[1].split('</td>', 1)[0]

        for place, markup in (
            ("The status", detail), ("The done text", detail), ("The question", detail), ("The answer", detail),
            ("The log row", detail), ("The description", detail), ("The next step", cell),
            ("The next step", self.render_sequence_detail(delivered)),
            ("The closing words", self.render_sequence_detail(closed)),
            ("The moved question", moved_detail), ("The moved answer", moved_detail),
            ("The old question", import_detail), ("The old answer", import_detail), ("The review answer", review),
            ("The report", reported_detail), ("The old answer", reported_detail),
            ("The what", asks_detail), ("The why", asks_detail), ("The what", waiting_row(88)), ("The why", waiting_row(88)),
            ("The result", waiting_row(88)), ("The sentence", waiting_row(89)),
        ):
            with self.subTest(place=place):
                self.assertRegex(markup, place + linked)
                shown = re.sub(r'="[^"]*"', "", re.sub(r"<textarea.*?</textarea>", "", markup, flags=re.DOTALL))
                self.assertNotIn(f"{place} reads item 62", shown)
        # A waiting reason shows a URL as plain text.
        self.assertRegex(reason, "The reason" + linked.partition(" <a (class")[0])
        # A number in the band goes to the item. It opens no dialog.
        self.assertRegex(band, "The next step" + linked.replace(' data-list-linked-card aria-haspopup="dialog"', ""))
        saved = list_page.saved_action_state(MORTY.id, item.id, include_detail=True)
        self.assertEqual(saved.get("next_step_html"), cell)

    def test_an_agent_question_links_an_item(self) -> None:
        list_settings.write_model(list_records.folder(MORTY.id), list_settings.Model.NEW)
        target, item = self.add("The named item", number=62), self.add("Check the view", number=71)
        _ = the_list.ask_question(MORTY.id, item.id, OWNER, "Does item 62 end item 71?", waits=True, request="view")
        box = self.render_sequence_detail(list_records.load(MORTY.id, item.id)).split("Question to you", 1)[1].split("</dl>", 1)[0]
        self.assertRegex(box, rf'Does item <a [^>]*href="#item={MORTY.id}%2F{target.id}"[^>]*>62</a> end item 71\?')

    def test_an_item_has_no_link_to_itself(self) -> None:
        _ = self.add("The named item", number=62)
        item = self.add("Name this item", number=71)
        words = "waits: item 71, #71, L71 and item 62."
        _ = the_list.update(MORTY.id, item.id, {"latest_status": f"The log row {words}"}, source="morty")
        item = the_list.update(MORTY.id, item.id, {"latest_status": f"The status {words}", "next_step": f"The next step {words}"},
                               source="morty")
        markup = self.render_sequence_detail(item) + (list_page.saved_action_state(MORTY.id, item.id).get("next_step_html") or "")
        for place in ("The log row", "The status", "The next step"):
            with self.subTest(place=place):
                self.assertRegex(markup, place + " waits: item 71, #71, L71 and item <a [^>]*>62</a>")

    def test_an_open_reads_a_named_item_and_the_config_one_time(self) -> None:
        """List 2268: a save of a different item removes the published links. The next open reads each item one time."""
        named = [self.add(f"Item {number}", number=number) for number in (62, 63)]
        item, other = self.add("Name items", number=71), self.add("Change an item", number=72)
        _ = self.enterContext(patch.object(form_nonce, "take", return_value="a" * 32))
        read = cast(Callable[..., object], getattr(the_list, "_read_list_projection"))
        read_config = cast(Callable[..., object], getattr(conf, "_read_now"))

        def reads(open_item: Callable[[list_records.ListItem], object]) -> tuple[list[str], int]:
            _ = the_list.update(MORTY.id, other.id, {"latest_status": f"Change {next(changes)}"}, source="morty")
            _ = the_list.refresh_list_projections()
            _ = the_list.folder_tags(MORTY.id)
            saved = list_records.load(MORTY.id, item.id)
            with (patch.object(the_list, "_read_list_projection", side_effect=read) as rows,
                  patch.object(conf, "_read_now", side_effect=read_config) as configs):
                _ = open_item(saved)
            identities = [cast(Path, call.args[1]).stem for call in rows.call_args_list]
            files = [cast(str | Path, call.args[0]) for call in configs.call_args_list]
            return [identity for identity in identities if identity in {row.id for row in named}], files.count("the_list")

        def reply(saved: list_records.ListItem) -> object:
            return list_page.action_state(MORTY.id, saved, include_detail=True)

        changes = iter(range(9))
        for name, open_item in (("open", self.render_sequence_detail),
                                ("save reply", reply)):
            with self.subTest(name=name):
                for _ in range(3):
                    _ = the_list.update(MORTY.id, item.id, {"latest_status": "Wait for item 62, item 63 and item 62."}, source="morty")
                    _ = the_list.update(MORTY.id, item.id, {"latest_status": "Then item 63 and item 62."}, source="morty")
                found, config_reads = reads(open_item)
                self.assertEqual(sorted(found), [row.id for row in named])
                self.assertEqual(config_reads, 1)

    def test_an_open_shows_the_message_of_a_damaged_investigation(self) -> None:
        study = investigation.write_record(OWNER.id, "Old study", "The old question", waiting_why="Wait.")
        imported = the_list.close(MORTY.id, self.add("Import an item", number=84).id, "Done.", source="morty")
        imported = replace(imported, reviews=(investigation.investigation_record_key(study),),
                           log=(replace(imported.log[0], source=the_list.CLOSED_IMPORT_SOURCE), *imported.log[1:]))
        entry = list_page.ListRecord(MORTY.id, imported)
        with patch.object(investigation, "list_evidence_record", side_effect=ValueError("The record is damaged.")):
            self.assertTrue(list(list_page.field_markups(entry, list_page.facts_log(entry))))
            with self.assertRaisesRegex(ValueError, "The record is damaged."):
                _ = self.render_sequence_detail(imported)

        key = investigation.investigation_record_key(study)
        report = list_records.ListReport(list_records.ReportKind.INVESTIGATION, key, "See item 62.")
        history = dict(investigation.history_fields(replace(study, title="Read item 71"), report))
        absent = {name: value for name, value in history.items() if name != "review_log"}
        no_words = [{"time": NOW.isoformat(), "who": MORTY.id, "words": None}]
        for damage, fields, numbers in (("none", history, [62, 71]), ("no log", absent, [62]),
                                        ("no words", {**history, "review_log": no_words}, [62])):
            with self.subTest(damage=damage):
                moved = replace(imported, reviews=(), report=report, record_details={key: fields})
                entry = list_page.ListRecord(MORTY.id, moved)
                self.assertEqual(list_page.prose_references(entry, list_page.facts_log(entry)), (numbers, []))

    def test_a_card_changes_when_an_item_or_a_tag_that_its_status_names_changes(self) -> None:
        target = self.add("The named item", number=62)
        source = self.add("Wait for an item", number=71)
        other = self.add("Name no item", number=72)
        _ = the_list.update(MORTY.id, source.id, {"latest_status": "Wait for item 62 and #gpuhana."}, source="morty")

        def versions() -> dict[str, str]:
            _ = the_list.refresh_list_projections()
            page = list_page.render(self.root / "reviews", include_counts=False, rows_from=list_page.StudioRows.PUBLISHED).decode()
            return {found[1]: found[2] for found in re.finditer(
                r'data-key="[^"]+/(L\d+)"[^>]* data-list-card-version="([^"]+)"', page)}

        tagged, tag = self.add("Use the GPU", number=73), list_records.Tag("gpuhana")
        choice = self.add("Choose", number=74)
        _ = the_list.add_ask(MORTY.id, choice.id, kind=list_records.AskKind.CHOICE, target=OWNER.id, what="Which one?", why="Two fit.",
                             config=False, requester=OWNER.id, source=OWNER.name,
                             details=list_records.ChoiceDetails(("Keep", "Undo"), "Start item 62 and #gpuhana."))
        before = versions()
        for change in (lambda: the_list.close(MORTY.id, target.id, "Done.", source="morty"),
                       lambda: the_list.add_tag(MORTY.id, tagged.id, tag, source="morty"),
                       lambda: the_list.remove_tag(MORTY.id, tagged.id, tag, source="morty")):
            _ = change()
            after = versions()
            for named in (source, choice):
                self.assertNotEqual(before[named.id], after[named.id])
            self.assertEqual(before[other.id], after[other.id])
            before = after

    def test_an_open_card_reads_its_detail_again_after_the_repair_of_its_old_row(self) -> None:
        """List 2268: an old row can miss a tag of the card. The last use of the tag can end before the repair."""
        named, tag = self.add("Use the GPU", number=71), list_records.Tag("gpuhana")
        _ = the_list.add_tag(MORTY.id, named.id, tag, source="morty")
        source, closed = self.add("Name a tag", number=72), self.add("Name a tag", number=73)
        for item in (source, closed):
            _ = the_list.update(MORTY.id, item.id, {"latest_status": "See #gpuhana."}, source="morty")
        _ = the_list.close(MORTY.id, closed.id, "Done.", source="morty")
        _ = the_list.refresh_list_projections()
        for item in (source, closed):
            path = the_list._projection_path(list_records.folder(MORTY.id), item.id)  # pyright: ignore[reportPrivateUsage]
            row = cast(dict[str, object], json.loads(zlib.decompress(path.read_bytes())))
            for facts in (row["studio_facts"], row["closed"]):
                if facts:
                    cast(dict[str, object], facts)["prose_tags"] = []
            _ = path.write_bytes(zlib.compress(json.dumps(row | {"version": 15}).encode()))
        the_list._decoded_projections.clear()  # pyright: ignore[reportPrivateUsage]

        def versions() -> dict[str, dict[str, str]]:
            root = self.root / "reviews"
            page = (list_page.render(root, include_counts=False, rows_from=list_page.StudioRows.PUBLISHED)
                    + list_page.render_closed_rows(root)).decode()
            return {found[1]: {"card": found[2], "prose": found[3]} for found in re.finditer(
                r'data-key="[^"]+/(L\d+)"[^>]* data-list-card-version="([^"]+)"[^>]* data-list-prose-version="([^"]*)"', page)}

        before = versions()
        _ = the_list.remove_tag(MORTY.id, named.id, tag, source="morty")
        _ = the_list.refresh_list_projections()
        after = versions()
        for item in (source, closed):
            # The page reads the detail again for a new card version, and it shows the detail for a new prose version.
            for version in ("card", "prose"):
                with self.subTest(item=item.id, version=version):
                    self.assertNotEqual(before[item.id][version], after[item.id][version])

    def test_item_links_in_the_rows_add_no_store_read(self) -> None:
        target = self.add("The named item", number=62)
        items = [self.add(f"Item {number}", number=number) for number in (71, 72, 73)]
        _ = the_list.add_tag(MORTY.id, target.id, list_records.Tag("gpuhana"), source="morty")
        read = cast(Callable[..., object], getattr(the_list, "_read_list_projection"))

        def reads() -> tuple[int, int]:
            _ = the_list.refresh_list_projections()
            with (patch.object(the_list, "_read_list_projection", side_effect=read) as rows,
                  patch.object(list_records, "load", wraps=list_records.load) as records):
                page = list_page.render(self.root / "reviews", include_counts=False, rows_from=list_page.StudioRows.PUBLISHED)
                reply = list_page.saved_action_state(MORTY.id, items[1].id, include_detail=True)
            self.assertEqual("<a " in reply.get("next_step_html", ""), bool(named))
            self.assertEqual(page.count(b'<td data-label="Next step"><p>After item <a '), named)
            self.assertEqual(page.count(b'data-list-tag-link href='), named)
            return rows.call_count, records.call_count

        named = 0
        plain = reads()
        for item in items:
            _ = the_list.update(MORTY.id, item.id, {"next_step": "After item 62 and #gpuhana."}, source="morty")
        named = len(items)
        self.assertEqual(reads(), plain)

    def test_a_save_reply_reads_the_links_one_time(self) -> None:
        """List 2268: only a text that names an item or a tag needs the links."""
        root = self.root / "reviews"
        _ = self.add("The named item", number=62)
        item = self.add("Name an item", number=71)
        item = the_list.add_tag(MORTY.id, item.id, list_records.Tag("gpuhana"), source="morty")
        loaded, model = list_page.ListLinks.loaded, list_settings.read_model
        reported = list_records.with_report(item, list_records.ListReport(
            list_records.ReportKind.BUG, f"investigation/{OWNER.id}/I1", "The page is slow."))

        def reads(next_step: str, include_detail: bool) -> tuple[int, int]:
            saved = replace(reported, next_step=next_step)
            with (patch.object(list_page.ListLinks, "loaded", side_effect=loaded) as links,
                  patch.object(list_settings, "read_model", side_effect=model) as models):
                state = list_page.action_state(MORTY.id, saved, include_detail=include_detail, include_top_band=True,
                                               top_priority=list_page.TopPriority.SHOWN)
            self.assertEqual("<a " in state.get("next_step_html", ""), next_step != "Read the page.")
            return links.call_count, models.call_count

        for include_detail, plain_reads in ((False, 0), (True, 1)):
            with self.subTest(include_detail=include_detail):
                plain = reads("Read the page.", include_detail)
                self.assertEqual(plain[0], plain_reads)
                for next_step in ("After item 62.", "See #gpuhana."):
                    self.assertEqual(reads(next_step, include_detail), (1, plain[1]))
        words = json.dumps([the_list.item_description(item), "Read item 62."])
        with patch.object(list_page.ListLinks, "loaded", side_effect=loaded) as links:
            _, state = list_page.save_action(root, urlencode(self.fields(item, "edit-description", words=words)), include_detail=True)
        assert state is not None
        self.assertIn("<a ", state.get("description_html", ""))
        self.assertEqual(links.call_count, 1)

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
 check(inlineStyle.fontSize===getComputedStyle(description).fontSize,'The inline number has the size of its text.');
 check(getComputedStyle(detail.querySelector('[data-sequence-number] a')).fontSize==='12px','The Sequence number keeps its size.');
 links[0].click();
 const dialog=document.querySelector('[data-list-review-dialog]');
 check(dialog.open && dialog.querySelector('[data-list-item]').dataset.number==='2262',
  'The reference opens the item dialog.');
 check(recordIsOpen(row),'The source item remains open.');
''', reduced_motion=True, add_item=False, open_number=source.number)

        prose_source = self.add("Compare numbers in prose", number=2269)
        _ = the_list.update(MORTY.id, prose_source.id, {
            "description": "Compare item 2262 with item 2270.",
            "latest_status": "Item 2262 is ready.", "next_step": "Read item 2262.",
        }, source="morty")
        with self.studio_review_server() as origin:
            self.open_studio_review_fixture(origin)
            self.studio_review_check(r"""
 const shown=()=>dialog.open && dialog.querySelector('[data-list-item]')?.dataset.number==='2262';
 // The close goes back in the history. That event sets which row is open.
 const closeCard=()=>new Promise(resolve=>{addEventListener('popstate',resolve,{once:true});close();});
 const step=row(2269).querySelector('[data-label="Next step"] a');
 check(getComputedStyle(step).fontSize===getComputedStyle(step.parentElement).fontSize,'The number in the next step has the size of its text.');
 step.click();
 await until(shown);
 check(!recordIsOpen(row(2269)),'The number in the next step opens its item and leaves the row closed.');
 await closeCard();
 const status=[...(await openRow(row(2269))).querySelectorAll('a[data-list-linked-card]')]
  .find(link=>link.parentElement.textContent==='Item 2262 is ready.');
 status.click();
 await until(shown);
 check(recordIsOpen(row(2269)),'The number in the status opens its item and leaves the row open.');
 await closeCard();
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
        self.assertEqual(list_records.load(MORTY.id, item.id).description, "A short ask.")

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
        self.assertEqual(list_records.load(MORTY.id, item.id), item)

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
        self.assertEqual(list_records.load(MORTY.id, item.id), item)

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
            self.assertEqual(list_records.load(MORTY.id, item.id), item)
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
                    saved = list_records.load(MORTY.id, item.id)
                    self.assertEqual(saved.title, revised)
                    edited = [change for change in saved.log
                              if not isinstance(change.what, list_records.MarkedRead)][-1]
                    self.assertEqual(edited.source, "nate")
                    self.assertEqual(edited.what, list_records.FieldChange("Updated", {"title": revised}))
                    if submit == "Enter":
                        self.assertEqual(self.title_eval(browser, f"""
(async () => {{
 const original=window.fetch;
 let release;
 const reply=new Promise(resolve=>{{release=resolve;}});
 window.fetch=(url,options)=>new URLSearchParams(options?.body).get('action')==='edit-title' ? reply : original(url,options);
 const button={undo};
 button.click();
 const immediate=titleText(1);
 window.fetch=original;
 release(Response.json({{reason:'Title refused.'}},{{status:400}}));
 await titleWait(()=>!button.disabled);
 return [immediate,titleText(1),button.parentElement.querySelector('span').textContent];
}})()
"""), [item.title, revised, "Could not restore the title."])
                        self.assertEqual(self.title_eval(browser, """
[recordDetails(titleRow(1)).innerText.includes('Title refused.'),
 Object.keys(localStorage).filter(key=>key.startsWith('console-refused:'))]
"""), [True, []])
                    self.assertEqual(self.title_eval(browser, f"""
(() => {{
 const original=window.fetch;
 let release;
 const reply=new Promise(resolve=>{{release=resolve;}});
 window.fetch=(url,options)=>new URLSearchParams(options?.body).get('action')==='edit-title'
  ? reply.then(()=>original(url,options)) : original(url,options);
 {undo}.click();
 const immediate=titleText(1);
 window.fetch=original;
 release();
 return immediate;
}})()
"""), item.title)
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
                    self.assertEqual(list_records.load(MORTY.id, other.id).title, expected)
                    self.assertEqual(list_records.load(MORTY.id, item.id).title, item.title)
                    if action == "cancel":
                        _ = self.title_eval(browser, "titleRow(2).querySelector('[data-edit-title]').click()")
        restored = list_records.load(MORTY.id, item.id)
        self.assertEqual(restored.title, item.title)
        self.assertEqual(restored.log[-1].source, "nate")
        self.assertEqual(restored.log[-1].what, list_records.FieldChange("Updated", {"title": item.title}))

    @unittest.skipUnless(shutil.which("google-chrome"), "Chrome is required for browser checks")
    def test_kept_edits_close_and_reload_the_item(self) -> None:
        _ = self.studio_avatars(MORTY.id)
        item = self.add("Earlier title", number=1)
        _ = the_list.update(MORTY.id, item.id, {"description": "Earlier description"}, source="morty")
        with self.studio_title_browser() as browser:
            _ = self.title_eval(browser, """
 const originalFetch=window.fetch;
 window.fetch=(url,options)=>['edit-title','edit-description'].includes(new URLSearchParams(options?.body).get('action'))
  ? Promise.resolve(Response.json({state:'saved',applied:false})) : originalFetch(url,options);
 titleRow(1).querySelector('.list-toggle').click();
 titleWait(()=>recordDetails(titleRow(1))?.querySelector('[data-description-editor]'));
""")
            for field in ("title", "description"):
                with self.subTest(field=field):
                    if field == "title":
                        _ = the_list.update(MORTY.id, item.id, {"title": "Original title"}, source="morty")
                    else:
                        _ = the_list.update(MORTY.id, item.id, {"description": "Original description"}, source="morty")
                    self.assertEqual(self.title_eval(browser, """
(async field=>{
 const row=titleRow(1);
 const scope=row=>field==='title' ? row : recordDetails(row);
 scope(row).querySelector('[data-edit-'+field+']').click();
 const form=scope(row).querySelector('[data-'+field+'-editor]');
 form.elements[field].value='Changed '+field;
 form.requestSubmit();
 await titleWait(()=>{
  const current=titleRow(1);
  if(!current || !scope(current)?.querySelector('[data-'+field+'-editor]')?.hidden) return false;
  const value=field==='title' ? titleText(1) : scope(current).querySelector('[data-description]').dataset.description;
  return value==='Original '+field;
 });
 const fresh=scope(titleRow(1));
 return [fresh.querySelector('[data-'+field+'-editor]').hidden,
         field==='title' ? titleText(1) : fresh.querySelector('[data-description]').dataset.description];
})(""" + json.dumps(field) + ")"), [True, "Original " + field])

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
        _ = the_list.update(MORTY.id, before.id, {"state": list_records.ItemState.DELIVERED}, source="morty")
        self.assertIs(list_records.load(MORTY.id, waiting.id).state, list_records.ItemState.SCHEDULED)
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
        saved = list_records.load(MORTY.id, source.id)
        self.assertEqual((saved.state, saved.marks, saved.related_to, saved.start_delay_hours),
                         (source.state, {list_records.ItemMark.BLOCKED}, (), 1))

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
 await until(()=>row(40));
 check(row(40).getBoundingClientRect().top>=innerHeight,'The target starts below the viewport.');
 check(!recordIsOpen(row(40)) && !row(41),'The home page leaves both target cards closed.');
""")
            for number, reveal in ((40, ""), (41, "&reveal=1")):
                place = studio_page.PAGE_PATH + list_page.item_link(MORTY.id, number) + reveal
                for address in (place, place.replace("#", "?", 1),
                                "/console/?" + urlencode({"page": "studio", "at.studio": place})):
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
    def test_studio_filters_and_opens_a_row_below_the_first_screen(self) -> None:
        for number in range(1, 42):
            kind = list_records.ItemType.BUG if number == 41 else list_records.ItemType.TASK
            _ = self.add(f"Studio item {number}", number=number, item_type=kind)
        with self.studio_review_server() as origin:
            self.open_studio_review_fixture(origin, "#L41")
            self.studio_review_check(r"""
 await until(()=>recordIsOpen(row(41)));
 await until(()=>row(40));
 await paint();
 const bounds=row(41).querySelector('.list-row').getBoundingClientRect();
 check(bounds.top>=0 && bounds.bottom<=innerHeight,'The late link stays in view as earlier rows arrive.');
 const bug=document.querySelector('[data-filter-row="type"] [data-filter-value="bug"]');
 bug.click();
 check(bug.dataset.filterCount==='1' && !row(41).hidden && row(1).hidden && row(40).hidden,
  'The Bug filter includes the last item and hides the other rows.');
""")

    @unittest.skipUnless(shutil.which("google-chrome"), "Chrome is required for browser checks")
    def test_studio_interactions_during_batch_loading(self) -> None:
        first = self.add("Plan the sequence", number=1)
        items = {number: self.add("20 choices" if number == 3 else f"Studio item {number}", number=number)
                 for number in range(2, 42)}
        self.add_after(first, 2)
        setup = r"""
 const gate=Promise.withResolvers();
 const test=window.batchTest={release:gate.resolve,focusAfterQuestion,tableView,requests:[]};
 test.addSpace=()=>{
  recordSpaceAbove=setRecordSpace(createRecordSpace(tableView.openItem.closest('main'),true),50);
  bindRecordScroll();
  return recordSpaceAbove;
 };
 const originalFetch=window.fetch;
 window.fetch=async(url,options)=>{
  if(new URL(url,location.href).searchParams.has('closed-rows')) await gate.promise;
  if(options?.headers?.['X-Studio-Rows']){
   await gate.promise;
   if(test.fail) return new Response('',{status:412});
  }
  return originalFetch(url,options);
 };
 const saved=new URLSearchParams(location.hash.slice(1)).get('fixture');
 if(saved){
  const opened=saved==='card' ? ['KEEPER/L41'] : saved==='scroll' ? [] : ['KEEPER/L4'];
  history.replaceState({recordTable:{opened,linkedItem:'',top:300}},'');
 }
""".replace('KEEPER', MORTY.id)
        script = list_page.SCRIPT.replace('const savedStudioTop=', setup + 'const savedStudioTop=', 1)
        script = script.replace(' void loadStudioRows(savedStudioTop)', ' test.done=loadStudioRows(savedStudioTop)', 1)
        script = script.replace('if(!studioCardHost) restorePictureDeletes();\nfunction refreshAfterNewItem', r"""
 const refreshPage=pageRefresh.refresh;
 pageRefresh.refresh=(...args)=>{
  const request=refreshPage(...args);
  test.requests.push(request);
  return request;
 };
 if(!studioCardHost) restorePictureDeletes();
function refreshAfterNewItem""", 1)
        adjust = r"""
 check(recordIsOpen(row(4)),'Studio opens the saved card.');
 await readyDetail(row(4));
 await paint();
 const before=scrollY;
 test.tableView.preserveRecordRowTop(()=>{row(1).closest('table').style.marginTop='180px';});
 await paint();
 check(scrollY!==before,'Studio adjusts the position of the open card.');
"""
        cases = {
            "draft": r"""
 document.querySelector('[data-filter-row="show"] [data-filter-value="parked"]').click();
 test.tableView.apply(false);
 test.release();await test.done;
 check(document.querySelectorAll('[data-number="41"][data-list-item]').length===1,'One row returns.');
 check(!row(41).hidden && document.querySelector('[data-list-count]').textContent.startsWith('1 of '),
  'The count includes the visible draft.');
 if(row(41).hidden) return failures;
 const detail=await openRow(row(41));
 const form=detail.querySelector('[data-feedback-form]');
 form.querySelector('[data-later-toggle]').click();
 if(form.querySelector('[data-later-custom]').hidden) form.querySelector('[data-later-choose]').click();
 check(form.elements.words.value==='Ordinary feedback.','Reload keeps feedback on the same row.');
 check(form.querySelector('[data-schedule-words]').value==='Check the result.','Reload keeps schedule words.');
""",
            "recovery": r"""
 await openRow(row(1));
 row(1).querySelector('[data-edit-title]').click();
 test.fail=true;test.release();await test.done;
 await Promise.all(test.requests);
 check(!row(41),'The editor holds the replacement page.');
 row(1).querySelector('.list-toggle').click();
 await paint();
 await Promise.all(test.requests);
 check(row(41),'Closing the card retries the missed batch.');
""",
            "card": r"""
 test.release();await test.done;
 check(recordIsOpen(row(41)),'The saved card opens when its row arrives.');
""",
            "sequence": r"""
 const detail=await openRow(row(1));
 detail.querySelector('[data-sequence-add]').click();
 const input=detail.querySelector('[data-link-add-input]');
 input.value='#20';input.dispatchEvent(new Event('input',{bubbles:true}));
 const chosen=()=>detail.querySelector('[data-link-add-number][aria-selected=true]');
 check(chosen()?.dataset.linkAddNumber==='20','The pending exact number precedes a title match.');
 test.release();await test.done;
 check(chosen()?.textContent.includes('Studio item 20'),'The picker shows the complete title.');
""",
            "sort": r"""
 test.release();await test.done;
 document.querySelector('#list-sort-4').click();
 const toggle=row(4).querySelector('.list-toggle');
 toggle.focus();
 const values=JSON.parse(row(3).dataset.sortValues);
 values[4]='zzzz';row(3).dataset.sortValues=JSON.stringify(values);
 test.tableView.apply(false);
 check(document.activeElement===toggle,'Moving another row keeps keyboard focus.');
""",
            "automatic": adjust + r"""
 test.release();await test.done;
 check(Math.abs(scrollY-300)<2,'Studio restores the saved position after its own adjustment.');
""",
            "anchoring": adjust + r"""
 const card=row(4).querySelector('.list-row');
 const top=card.getBoundingClientRect().top,position=scrollY;
 test.tableView.preserveRecordRowTop(()=>{
  // Simulate browser anchoring before Studio measures the row again.
  card.closest('table').style.marginTop='360px';
  scrollTo({top:position+180,behavior:'instant'});
  check(card.getBoundingClientRect().top===top,'The browser keeps the card in place.');
 });
 await paint();
 check(scrollY===position+180,'The page moves with the anchor.');
 test.release();await test.done;
 check(Math.abs(scrollY-300)<2,'Studio restores the saved position after browser anchoring.');
""",
            "scroll_before_alignment": adjust + r"""
 const space=test.addSpace();
 check(space.getBoundingClientRect().height===50,'The spacer adds 50 pixels above the card.');
 window.dispatchEvent(new WheelEvent('wheel',{deltaY:110}));
 scrollTo({top:290,behavior:'instant'});
 const card=row(4).querySelector('.list-row'),top=card.getBoundingClientRect().top;
 test.tableView.preserveRecordRowTop(()=>{});
 await paint();
 check(!space.isConnected,'The scroll event releases the spacer after alignment.');
 test.release();await test.done;
 check(Math.abs(card.getBoundingClientRect().top-top)<2,'Studio keeps the position that the user chose.');
""",
            "wheel": adjust + r"""
 window.dispatchEvent(new WheelEvent('wheel',{deltaY:60}));
 scrollTo({top:240,behavior:'instant'});await paint();
 test.release();await test.done;
 check(Math.abs(scrollY-240)<2,'A user scroll after the adjustment cancels restoration.');
""",
            "scroll": r"""
 scrollTo({top:120,behavior:'instant'});await paint();
 test.release();await test.done;
 check(Math.abs(scrollY-120)<2,'A late batch respects the new scroll position.');
""",
            "focus": r"""
 const last=[...document.querySelectorAll('[data-list-item]')].at(-1);
 const expected=Number(last.dataset.order)+2;
 test.focusAfterQuestion(last);
 test.release();await test.done;
 check(document.activeElement===row(expected)?.querySelector('.list-toggle'),'Focus advances to the next pending item.');
""",
        }
        closed_cases = {
            "closed_sequence": r"""
 const detail=await openRow(row(1));
 detail.querySelector('[data-sequence-add]').click();
 const input=detail.querySelector('[data-link-add-input]');
 input.value='#20';input.dispatchEvent(new Event('input',{bubbles:true}));
 check(!row(20) && !row(201),'Both matching rows are pending.');
 check(detail.querySelector('[data-link-add-number="201"]'),'The prefix matches item 201.');
 const chosen=detail.querySelector('[data-link-add-number][aria-selected=true]');
 check(chosen?.dataset.linkAddNumber==='20','Closed item 20 precedes open item 201.');
 check(chosen?.textContent.includes('Studio item 20'),'The picker shows the Closed title.');
 test.release();await test.done;
""",
        }
        for group in (cases, closed_cases):
            if group is closed_cases:
                _ = the_list.close(MORTY.id, items[20].id, "The work is complete.", source="morty")
                _ = self.add("Another choice", number=201)
            with patch.object(list_page, "SCRIPT", script), self.studio_review_server() as origin:
                for name, steps in group.items():
                    with self.subTest(case=name):
                        self.chrome().navigate("about:blank")
                        if name == "draft":
                            self.open_studio_review_fixture(origin)
                            self.studio_review_check("""
 batchTest.release();await batchTest.done;
 const form=(await openRow(row(41))).querySelector('[data-feedback-form]');
 form.elements.words.value='Ordinary feedback.';
 form.elements.words.dispatchEvent(new Event('input',{bubbles:true}));
 form.querySelector('[data-later-toggle]').click();
 if(form.querySelector('[data-later-custom]').hidden) form.querySelector('[data-later-choose]').click();
 const words=form.querySelector('[data-schedule-words]');
 words.value='Check the result.';
 words.dispatchEvent(new Event('input',{bubbles:true}));
 row(41).querySelector('.list-toggle').click();
""")
                            self.chrome().navigate("about:blank")
                        saved = name in ("scroll", "card", "automatic", "anchoring", "scroll_before_alignment", "wheel")
                        self.open_studio_review_fixture(origin, "#fixture=" + name if saved else "")
                        self.studio_review_check("const test=window.batchTest;check(!row(41),'The last row is pending.');" + steps)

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
 const prose=recordDetails(row(2)).querySelector('[data-description-text] a');
 const overlay=dialog.querySelector('[data-list-linked-overlay]');
 const read=window.fetch.bind(window);
 let cutReads=0;
 window.fetch=async(url,options)=>{
  const response=await read(url,options);
  if(new URL(url,location.href).searchParams.get('reveal')!=='1') return response;
  cutReads++;
  return new Response((await response.text()).slice(0,-1),{status:response.status});
 };
 prose.click();
 while(!cutReads) await paint();
 await paint();
 check(!opened() && overlay.querySelector('[role=status]')?.textContent==='Loading the item…',
  'A cut row response keeps the loading line and installs no row.');
 window.fetch=read;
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
    def test_browser_record_overlay_uses_the_open_row_and_returns_to_the_link(self) -> None:
        review = investigation.write_record(OWNER.id, "Find the cause", "Read the failed check.", waiting_why="Work continues.")
        item = self.add("Check the investigation", number=1)
        _ = the_list.link(MORTY.id, item.id, (review_items.investigation_record_key(review),), source="morty")
        with self.studio_review_server() as origin:
            self.open_studio_review_fixture(origin)
            self.studio_review_check(r"""
 const detail=await openRow(row(1));
 await until(()=>detail.querySelector('[data-list-review-card]'));
 const link=detail.querySelector('[data-list-review-card]');
 link.focus();
 const place=location.href,top=scrollY;
 for(const action of ['Back','Escape','Close']){
  const doc=await open(link);
  check(doc.querySelector('.list-table .list-row.open .list-toggle[aria-expanded=true]') &&
   doc.querySelector('[data-record-inline-detail] .review-panel'),'The record uses the open item layout.');
  check(doc.querySelector('.review-waiting-why')?.textContent.includes('Work continues.'),'The record keeps its waiting reason.');
  check(doc.querySelector('[data-review-form] [name=feedback]') && doc.querySelector('[data-later-toggle]'),
   'The record keeps its feedback field and Later button.');
  const returned=new Promise(resolve=>addEventListener('popstate',resolve,{once:true}));
  if(action==='Back') history.back();
  else if(action==='Escape') doc.dispatchEvent(new KeyboardEvent('keydown',{key:'Escape',cancelable:true}));
  else close();
  await returned;
  check(!dialog.open && document.activeElement===link && recordIsOpen(row(1)) &&
   location.href===place && scrollY===top,action+' returns to the same place.');
 }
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
 const place=location.href,top=scrollY,searchWords=search.value;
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
 check(opened().querySelector('.list-row.open') && recordDetails(opened()).matches('[data-record-inline-detail]'),
  'The related item uses the open item layout.');
 check(getComputedStyle(dialog,'::backdrop').backgroundColor==='rgba(255, 255, 255, 0.08)',
  'The light backdrop keeps the list visible.');
 check(row(2).hidden && !recordIsOpen(row(2)),'The overlay can open a row outside the filter.');
 await readyDetail(opened());
 check(recordDetails(opened()).querySelector('[data-feedback-form]').elements.id.value==='L2',
  'The overlay has the same action form as the row.');
 recordDetails(opened()).querySelector('[data-list-linked-card]').click();
 check(document.querySelectorAll('dialog[open]').length===1 && opened()?.dataset.number==='1',
  'The second link replaces the item in the same window.');
 await readyDetail(opened());
 check(snapshotReads===0 && detailReads.join()==='L2,L1','Each open reads only its own detail.');
 const returned=new Promise(resolve=>addEventListener('popstate',resolve,{once:true}));
 dialog.dispatchEvent(new KeyboardEvent('keydown',{key:'Escape',bubbles:true,cancelable:true}));
 await returned;
 check(!dialog.open && !opened(),'Escape closes the window without a back step.');
 check(document.activeElement===link && recordIsOpen(original),'Escape returns focus to the first link.');
 check(location.href===place && recordIsOpen(original),'Escape restores the original history entry.');
 link.click();
 await readyDetail(opened());
 history.back();
 await until(()=>!dialog.open);
 check(document.activeElement===link && location.href===place,'Back returns to the first link.');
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
    def test_browser_studio_card_host_opens_the_studio_item_overlay_on_another_page(self) -> None:
        """dwight 12-10 (List 2626): another page shows a List item in the Studio's own overlay, and Esc closes one level."""
        item = self.add("Show the item from the Builds page", number=2626)
        _ = self.add("An item without the tag", number=2627)
        _ = the_list.add_tag(MORTY.id, item.id, list_records.Tag("gpuhana"), source="morty")
        _ = the_list.update(MORTY.id, item.id, {"latest_status": "The status names #gpuhana."}, source="morty")
        style, script = (re.search(f"<{tag}>(.*?)</{tag}>", page_frame.STUDIO_CARD_HOST, re.S) for tag in ("style", "script"))
        assert style is not None and script is not None
        pages = tuple(console.ConsolePage(name, title, "clapperboard", title, console.AvailablePage(path)) for name, title, path in (
            ("studio", "Studio", studio_page.PAGE_PATH), ("builds", "Builds", "/studio-card-host")))
        with patch.object(console, "read_pages", return_value=pages), self.studio_review_server() as origin:
            self.open_studio_review_fixture(origin)
            self.chrome().navigate(origin + "/studio-card-host")
            self.studio_review_check(r"""
 document.head.insertAdjacentHTML('beforeend','<style>'+__STYLE__+'</style>');
 document.body.innerHTML='<button id="opener">Open</button>';
 (0,eval)(__SCRIPT__);
 let parentEscapes=0;
 document.addEventListener('keydown',event=>{if(event.key==='Escape') parentEscapes++;});
 const wait=async(predicate,message)=>{
  for(const end=performance.now()+10000;!predicate();await new Promise(resolve=>setTimeout(resolve,10)))
   if(performance.now()>end) throw new Error(message);
 };
 const opener=document.querySelector('#opener');
 opener.focus();
 const [keeper,id]=__KEY__.split('/');
 localStorage.setItem('console-refused:read',JSON.stringify({path:__PATH__,body:String(new URLSearchParams({keeper,id,action:'read'})),
  reply:{status:400,body:JSON.stringify({reason:'The question changed.'})}}));
 studioCard.prepare();
 const frame=document.querySelector('iframe[data-studio-card-host]');
 await wait(()=>frame.contentWindow?.studioCardOnly,'The prepared frame did not load.');
 check(!frame.contentWindow.saveOutbox.handlesRefusal('read'),'The hidden frame leaves the refusal for the item.');
 studioCard.open(__KEY__,opener);
 const studio=()=>frame.contentDocument;
 const overlay=()=>studio()?.querySelector('[data-list-linked-overlay]');
 await wait(()=>frame.hasAttribute('data-open') && overlay()?.querySelector('[data-list-item-content]'),
  'The item does not open in the Studio overlay.');
 await wait(()=>overlay().innerText.includes('The question changed.'),'The opened item did not show its refusal.');
 check(studio().documentElement.hasAttribute('data-list-card-only'),'The frame shows the Studio in item-only mode.');
 check(studio().querySelector('[data-list-review-dialog]').open,'The Studio item overlay is open.');
 check(overlay().querySelector('[data-list-item]').dataset.number==='2626','The overlay shows the asked item.');
 check(overlay().querySelector('[data-title-editor]'),'The item is editable as in the Studio overlay.');
 check(getComputedStyle(studio().querySelector('[data-list]')).display==='none','The Studio table takes no layout.');
 check(frame.contentWindow.getComputedStyle(studio().body).visibility==='hidden','The Studio page stays hidden.');
 (studio().activeElement || studio().body).dispatchEvent(
  new KeyboardEvent('keydown',{key:'Escape',bubbles:true,cancelable:true}));
 await wait(()=>!frame.hasAttribute('data-open'),'Escape does not close the item.');
 check(document.activeElement===opener,'Focus goes back to the opener.');
 check(parentEscapes===0,'Escape closes only the item and does not reach the page.');
 studioCard.open(__KEY__,opener);
 await wait(()=>frame.hasAttribute('data-open') && overlay()?.querySelector('[data-list-item-content]'),
  'The prepared frame does not open the item again.');
 check(document.querySelectorAll('iframe[data-studio-card-host]').length===1,'A second open keeps one frame.');
 studioCard.release();
 check(!document.querySelector('iframe[data-studio-card-host]'),'Release removes the frame.');
 for(const [draft,tell,expected] of [
  ['ship','','ship'],
  ['Check shipping dates.','','Check shipping dates.\n\nship'],
  ['ship','Check the dates.','ship\n\nCheck the dates.'],
 ]){
  const sent=[[__KEY__,{requestId:'go',words:'ship'},'words']];
  if(tell) sent.push([__KEY__,{requestId:'tell',words:tell},'words']);
  sessionStorage.setItem('studio-words:'+__PATH__,JSON.stringify({words:[[__KEY__,{words:draft,stamp:1}]],sent}));
  for(const [,request] of sent){
   const go=request.requestId==='go',fields=go ? {ask:'A1'} : {action:'tell'};
   localStorage.setItem('console-refused:'+request.requestId,JSON.stringify({path:go ? __GO__ : __PATH__,
    body:String(new URLSearchParams({keeper,id,...fields,words:request.words})),
    reply:{status:400,body:JSON.stringify({reason:go ? 'The Go failed.' : 'The Tell failed.'})}}));
  }
  studioCard.open(__KEY__,opener);
  const card=()=>document.querySelector('iframe[data-studio-card-host]')?.contentDocument?.querySelector('[data-list-linked-overlay]');
  await wait(()=>card()?.innerText.includes('The Go failed.'),'The item did not show the Go refusal.');
  const actual=card().querySelector('[data-feedback-form]').elements.words.value;
  check(actual===expected,'Expected '+expected+' but got '+actual);
  studioCard.release();
  check(!JSON.parse(sessionStorage.getItem('studio-words:'+__PATH__)).sent.length,'Studio must not follow the refused messages again.');
 }
 const words='Check the dates.';
 sessionStorage.setItem('studio-words:'+__PATH__,JSON.stringify({words:[[__KEY__,{words,requestId:'tell'}]]}));
 localStorage.setItem('console-refused:tell',JSON.stringify({path:__PATH__,body:String(new URLSearchParams({keeper,id,action:'tell',words})),
  reply:{status:400,body:JSON.stringify({reason:'The message changed.'})}}));
 studioCard.open(__KEY__,opener);
 const feedback=()=>document.querySelector('iframe[data-studio-card-host]')?.contentDocument
  ?.querySelector('[data-list-linked-overlay] [data-feedback-form]')?.elements.words.value;
 await wait(()=>feedback()===words,'The item did not show the refused feedback.');
 studioCard.release();
 const saved=JSON.parse(sessionStorage.getItem('studio-words:'+__PATH__));
 check(!saved.sent.length,'Studio must not follow the returned feedback again.');
""".replace("__STYLE__", json.dumps(style.group(1))).replace("__SCRIPT__", json.dumps(script.group(1)))
                .replace("__GO__", json.dumps(go_ledger.GO_PATH))
                .replace("__PATH__", json.dumps(studio_page.PAGE_PATH)).replace("__KEY__", json.dumps(list_page.ListRecord(MORTY.id, item).key)))
            self.open_studio_review_fixture(origin, "?show=all")
            self.studio_review_check("""
 const form=(await openRow(row(2626))).querySelector('[data-feedback-form]');
 check(form.elements.words.value==='Check the dates.','Studio must show the feedback once. Got '+form.elements.words.value);
""")
            # List 2517: in the console, a tag in the item opens the filtered List. The console does not load again.
            self.chrome().navigate(origin + "/console/?page=builds")
            page = "document.querySelector('iframe[data-console-page=\"%s\"]')"
            builds = page % "builds"
            self.studio_wait(f"{builds}?.contentWindow.location.pathname==='/studio-card-host' && {builds}.contentDocument.readyState==='complete'")
            _ = self.studio_evaluate(r"""(()=>{
 window.sameConsole=true;
 const child=__PAGE__.contentWindow;
 child.document.head.insertAdjacentHTML('beforeend','<style>'+__STYLE__+'</style>');
 child.eval(__SCRIPT__);
 child.studioCard.open(__KEY__);
})()""".replace("__PAGE__", builds).replace("__STYLE__", json.dumps(style.group(1)))
                .replace("__SCRIPT__", json.dumps(script.group(1)))
                .replace("__KEY__", json.dumps(list_page.ListRecord(MORTY.id, item).key)))
            tag_link = (f"{builds}.contentDocument.querySelector('iframe[data-studio-card-host][data-open]')"
                        + "?.contentDocument.querySelector('[data-list-linked-overlay] [data-list-tag-link]')")
            self.studio_wait(f"Boolean({tag_link})")
            _ = self.studio_evaluate(f"{tag_link}.click()")
            studio = page % "studio"
            self.studio_wait(f"{studio} && !{studio}.hidden && {builds}.hidden && "
                             + f"[...{studio}.contentDocument.querySelectorAll('[data-list-item]')]"
                             + ".filter(row=>row.getClientRects().length).map(row=>row.dataset.number).join(',')==='2626'")
            self.assertIs(self.studio_evaluate("window.sameConsole===true"), True)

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
    def test_browser_linked_overlay_refreshes_rank_and_readiness_in_place(self) -> None:
        root = self.root / "reviews"
        source = self.add("Read the result", number=1)
        target = self.add("Publish the result", list_records.ItemState.QUEUED, number=2)
        other = self.add("Check the release", list_records.ItemState.QUEUED, number=3)
        _ = the_list.update(MORTY.id, source.id, {"related_to": (target.number,)}, source="morty")
        store = list_records.item_store(MORTY.id)
        due = NOW + timedelta(hours=1)
        with store.locked():
            the_list.save_item(store, replace(target, not_before=due))
        list_settings.write_model(store.folder(), list_settings.Model.NEW)
        initial = self.render_card_fixture(root, include_counts=False).decode()
        with queue_order.locked(OWNER.id):
            queue_order.write(OWNER.id, (other.id, target.id))
        with patch("time.time", return_value=due.timestamp()):
            fresh = self.render_card_fixture(root, include_counts=False).decode()
        steps = r"""
 recordDetails(row).querySelector('[data-list-linked-card]').click();
 await flush();
 const item=document.querySelector('[data-list-linked-overlay] [data-list-item]');
 const words=recordDetails(item).querySelector('[data-feedback-form] textarea');
 words.value='Keep this draft.';
 words.focus();
 const rank=()=>item.querySelector('.list-row [data-label="Rank"]').textContent.trim();
 const note=()=>item.querySelector('.list-row [data-list-readiness]').textContent.trim();
 const version=item.dataset.listCardVersion;
 check(rank()==='1' && note()==='Not before 14:00 EST','The overlay shows the first rank and the time.');
 refreshMarkup=FRESH_PAGE;
 dispatchEvent(new MessageEvent('message',{source:parent,origin:location.origin,data:'console-shown'}));
 await flush();
 check(pageReads===1 && rank()==='2' && note()==='Ready','The refresh updates the rank and readiness.');
 check(JSON.parse(item.dataset.sortValues).at(-1)[0]===2 && item.dataset.listCardVersion===version,
  'The overlay takes the new sort value. It keeps its card version for the next full refresh.');
 check(recordIsOpen(item) && document.activeElement===words && words.value==='Keep this draft.' &&
  recordDetails(item).querySelector('[data-feedback-form] textarea')===words,'The same editor keeps focus and the draft.');
"""
        steps = steps.replace("FRESH_PAGE", json.dumps(fresh).replace("</", "<\\/"))
        self.browser_action_sequence(steps, reduced_motion=True, add_item=False, markup=initial)

    @unittest.skipUnless(shutil.which("google-chrome"), "Chrome is required for browser checks")
    def test_browser_editor_that_opens_during_the_detail_load_stops_the_overlay_refresh(self) -> None:
        root = self.root / "reviews"
        source = self.add("Read the result", number=1)
        target = self.add("Publish the result", number=2)
        _ = the_list.update(MORTY.id, source.id, {"related_to": (target.number,)}, source="morty")
        initial = self.render_card_fixture(root, include_counts=False).decode()
        # The page keeps this function private, so the fixture counts its calls.
        start = "async function refreshListOverlay(item,view,{focusButton,changeKey,reason,snapshot,current}={}){\n"
        self.assertEqual(initial.count(start), 1)
        initial = initial.replace(start, start + " window.overlayRefreshes=(window.overlayRefreshes ?? 0)+1;\n")
        _ = the_list.update(MORTY.id, target.id, {"next_step": "Check the result."}, source="morty")
        # The served table has no card details, so the refresh loads them.
        fresh = list_page.render(root, include_counts=False).decode()
        steps = r"""
 recordDetails(row).querySelector('[data-list-linked-card]').click();
 await flush();
 const item=document.querySelector('[data-list-linked-overlay] [data-list-item]');
 const served=window.fetch,detail=recordDetails(item).innerHTML;
 let sendDetail;
 window.overlayRefreshes=0;
 window.fetch=async(path,options={})=>{
  if(new URL(path,location.href).searchParams.get('detail')!=='1') return served(path,options);
  await new Promise(resolve=>{sendDetail=resolve;});
  return {ok:true,text:async()=>'<div data-list-card-detail>'+detail+DETAIL_END};
 };
 const refresh=async edit=>{
  sendDetail=null;
  dispatchEvent(new MessageEvent('message',{source:parent,origin:location.origin,data:'console-shown'}));
  for(let i=0;i<50 && !sendDetail;i++) await new Promise(resolve=>setTimeout(resolve,20));
  check(sendDetail,'The refresh loads the card details.');
  if(edit) item.querySelector('[data-edit-description]').click();
  sendDetail();
  for(let i=0;i<5;i++) await flush();
 };
 refreshMarkup=FRESH_PAGE;
 await refresh(true);
 check(item.querySelector('[data-description-editor]').getClientRects().length,'The editor stays open.');
 check(window.overlayRefreshes===0,'The open editor stops the refresh of the card.');
 item.querySelector('[data-description-editor]').elements.description.dispatchEvent(new KeyboardEvent('keydown',{key:'Escape',bubbles:true}));
 await refresh(false);
 check(window.overlayRefreshes===1,'The card refreshes when no editor is open.');
"""
        steps = (steps.replace("FRESH_PAGE", json.dumps(fresh).replace("</", "<\\/"))
                 .replace("DETAIL_END", json.dumps(complete_studio_detail("</div>")).replace("</", "<\\/")))
        self.browser_action_sequence(steps, reduced_motion=True, add_item=False, markup=initial)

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
</script>""".replace("COUNTS", json.dumps(complete_studio_detail(counts)))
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
            initial = initial.replace("data-page-facts ", 'data-page-facts data-render-median="5.19" data-render-count="2" data-studio-etag="W/&quot;first&quot;" ', 1)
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
 check(renderTime.title==='Median 5.19 s of the last 2 renders.' && !renderTime.classList.contains('page-status-slow'),
  'The warning uses the request time. The hover shows the build times.');
 check(shown.includes('/01-128.webp') && !shown.includes('/02-'),'The first render shows picture 01.');
 check(tab('staff:'+DWIGHT).dataset.filterCount==='0' && tab('all').dataset.filterCount==='1',
  'The first render counts one item.');
 const fetchPage=window.fetch;
 const requestedVersions=[];
 let unchanged=false,fullTiming=false;
 window.fetch=(path,options)=>{
  if(path===location.pathname){
   const tag=new Headers(options.headers).get('If-None-Match');
   requestedVersions.push(tag);
   if(unchanged){
    const headers=new Headers({ETag:tag});
    if(tag==='W/"next"') headers.set('X-Studio-Render','0.03,5.20,3');
    return Promise.resolve(new Response(null,{status:304,headers}));
   }
   if(fullTiming) return fetchPage(path,options).then(response=>{
    response.headers.set('X-Studio-Render','0.04,5.21,4');
    return response;
   });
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
 check(requestedVersions[0]==='W/"first"','The first refresh sends the initial page version.');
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
 const cut=FRESH_PAGE.lastIndexOf('<tbody data-list-item');
 refreshMarkup=FRESH_PAGE.slice(0,cut);
 await refreshPage();
 check(document.querySelector('[data-list]')===originalTable && originalRow.isConnected &&
  !document.querySelector('[data-number="2"]') && status.dataset.state==='Failed',
  'A cut refresh retains the current table and shows the existing failure.');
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
 fullTiming=true;
 await refreshPage();
 check(renderTime.textContent==='render 0.04 s' && renderTime.title==='Median 5.21 s of the last 4 renders.',
  'A full refresh uses the header time and build history.');
 fullTiming=false;
 unchanged=true;
 await refreshPage();
 check(requestedVersions.at(-1)==='W/"next"','The next refresh sends the version of the new rows.');
 check(renderTime.textContent==='render 0.03 s' && renderTime.title==='Median 5.20 s of the last 3 renders.',
  'A 304 updates the request time and the build history.');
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
  if(options.method==='POST' && !String(path).endsWith('/confirm')) check(path===STUDIO_PATH,'Studio posts to its own path.');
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
                _ = the_list.add_tag(MORTY.id, item.id, list_records.Tag(name), source="morty")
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
                _ = the_list.add_tag(MORTY.id, item.id, list_records.Tag(tag), source="morty")
        root = self.root / "reviews"
        initial = self.render_card_fixture(root, include_counts=False).decode()
        pages: list[str] = []
        for title in ("New owner row title", "New tag row title"):
            _ = the_list.update(MORTY.id, "L1", {"title": title}, source="morty")
            pages.append(self.render_card_fixture(root, include_counts=False).decode())
        added = self.add("Atlas item", owner=OTHER.id, number=6)
        for tag in ("atlas", "avalanche"):
            _ = the_list.add_tag(MORTY.id, added.id, list_records.Tag(tag), source="morty")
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
            _ = the_list.add_tag(MORTY.id, tagged.id, list_records.Tag(tag), source="morty")
        root = self.root / "reviews"
        initial = self.render_card_fixture(root, include_counts=False).decode()
        pages: list[str] = []
        for title in ("Refresh the closed menu", "Refresh the open menu"):
            _ = the_list.update(MORTY.id, item.id, {"title": title}, source="morty")
            pages.append(self.render_card_fixture(root, include_counts=False).decode())
        _ = the_list.add_tag(MORTY.id, item.id, list_records.Tag("gamma"), source="morty")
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
            _ = the_list.add_tag(MORTY.id, tagged.id, list_records.Tag(tag), source="morty")
        root = self.root / "reviews"
        initial = self.render_card_fixture(root, include_counts=False).decode()
        _ = the_list.remove_tag(MORTY.id, tagged.id, list_records.Tag("gamma"), source="morty")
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
                (1, OWNER.id, list_records.NO_ITEM_MARKS, ("review flow", "keyboard")),
                (2, OWNER.id, frozenset({list_records.ItemMark.BLOCKED}), ("blocked tag",)),
                (3, OTHER.id, list_records.NO_ITEM_MARKS, ("other tag",))):
            item = self.add(f"Item {number}", marks=marks, number=number, owner=owner)
            for tag in tags:
                _ = the_list.add_tag(MORTY.id, item.id, list_records.Tag(tag), source="morty")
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
        _ = self.add("Older item", number=2, item_type=list_records.NoItemType.ABSENT)
        page = self.render_card_fixture(self.root / "reviews", include_counts=False, query="type=no-type").decode()
        self.assertRegex(page, r'id="filter-type-no-type" data-filter-value="no-type" aria-pressed="true" data-filter-count="1"')

    @unittest.skipUnless(shutil.which("google-chrome"), "Chrome is required for browser checks")
    def test_browser_type_row_combines_with_show_and_counts(self) -> None:
        _ = self.add("Working task", number=1)
        _ = self.add("Blocked task", marks=frozenset({list_records.ItemMark.BLOCKED}), number=2)
        for kind, key, words in ((list_records.ReportKind.BUG, "L998", "The gate failed."),
                                 (list_records.ReportKind.ENHANCEMENT, "L999", "Show the region.")):
            _ = the_list.file_report(MORTY.id, list_records.ListReport(kind, key, words), words, owner=OWNER.id,
                                     producer=DWIGHT.id, unit="", source="nate", state=list_records.ItemState.WORKING)
        # Item 941: an item from before the type field shows no icon and counts under No type.
        _ = self.add("Older item", number=5, item_type=list_records.NoItemType.ABSENT)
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
        _ = the_list.add_tag(MORTY.id, item.id, list_records.Tag("existing tag first"), source="morty")
        _ = the_list.add_tag(MORTY.id, other.id,
            list_records.Tag("suggest a tag name long enough to need the full width"), source="morty")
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
        tag = list_records.Tag('<em data-example="tag">tag text</em>')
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
            _ = the_list.add_tag(MORTY.id, first.id, list_records.Tag(name), source="morty")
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
  if(new URLSearchParams(settings?.body).get('action')!=='add-tag') return fetchPage(url,settings);
  attempts.push(new URLSearchParams(settings.body).get('words'));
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
 check(!menu().matches(':popover-open'),'The menu stays closed after a refused match.');
 press('ArrowDown');
 const retry=document.getElementById(input().getAttribute('aria-activedescendant'));
 check(input().value==='lyu' && menu().matches(':popover-open') && retry?.dataset.valueOption==='layout',
  'ArrowDown highlights the fuzzy match for the restored query.');
 press('Enter');
 await until(settled);
 check(pills().join()==='layout' && attempts.join()==='layout,layout' && !input().value,
  'Enter retries the same tag and saves no tag from the query.');
 let releaseRemove;
 const holdRemove=new Promise(resolve=>{releaseRemove=resolve;});
 window.fetch=(url,settings)=>new URLSearchParams(settings?.body).get('action')==='remove-tag'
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
 const pressFull=key=>fullInput().dispatchEvent(new KeyboardEvent('keydown',{key,bubbles:true,cancelable:true}));
 const fullMenuOpen=()=>fullEditor().querySelector('[data-value-choices]').matches(':popover-open');
 const refused=()=>!fullEditor().querySelector('[data-tag-error]').hidden &&
  fullEditor().querySelector('[data-tag-pending]').hidden;
 let releaseAdd;
 const holdAdd=new Promise(resolve=>{releaseAdd=resolve;});
 window.fetch=(url,settings)=>new URLSearchParams(settings?.body).get('action')==='add-tag'
  ? holdAdd.then(()=>fetchPage(url,settings)) : fetchPage(url,settings);
 fullInput().focus();
 typeFull('fourth tag');
 pressFull('Enter');
 check(!fullInput().value,'The query clears while the save is pending.');
 releaseAdd();
 await until(refused);
 check(fullEditor().querySelector('[data-tag-error]').textContent.includes('at most 3 tags') &&
  fullEditor().querySelectorAll('[data-value-pill]').length===3 && fullInput().value==='fourth tag',
  'The tag limit restores the saved pills and preserves the draft.');
 check(document.activeElement===fullInput() && !fullMenuOpen(),
  'The field keeps focus and the menu stays closed so the reason is visible.');

 window.fetch=fetchPage;
 typeFull('another tag');
 check(fullMenuOpen(),'Typing opens the tag menu.');
 pressFull('Escape');
 check(!fullMenuOpen(),'Escape closes the tag menu.');
 fullInput().click();
 check(fullMenuOpen(),'A click opens the tag menu again.');
 pressFull('Enter');
 typeFull('new draft');
 await until(refused);
 check(fullInput().value==='new draft','A refused add preserves newer text.');
 check(fullMenuOpen(),'A refusal keeps the menu open for newer text.');
 fullEditor().querySelector('[data-value-pill] span').click();
 check(recordIsOpen(row(1)),'A click on a pill label keeps the item open.');
""")
        self.assertEqual([value.text for value in list_records.load(MORTY.id, "L2").tags], ["efficiency"])

    def test_close_records_works_only_for_linked_changes_without_a_verdict(self) -> None:
        item, page, status = self.linked_change_records()
        with status.locked():
            slots = status.slots(page, "C1")
            check = change_page.ValidationRequested("check-window", "Check the window.")
            status.write_slots(page, "C1", replace(slots, validation=check))
        path, doc = page.review_list, page.production
        _ = change_review.record_verdict(path, "C2", "works: checked", NOW.date(), doc)
        change_review.record_review_log(path, "C3", "not works: missing filter", doc,
                                        feedback_request_id=change_review.LIST_VERDICT_MARK + "failed")
        _ = change_review.withdraw_row(path, "C4", "Removed the change.", NOW, doc)
        before = {row["#"]: row for row in change_review.review_rows(path)}
        with patch.object(change_review, "end_row_scratch", return_value=[]) as cleanup:
            _ = the_list.close(MORTY.id, item.id, "Done.", source="nate")
        after = {row["#"]: row for row in change_review.review_rows(path)}
        for key in ("C1", "C5"):
            self.assertEqual(change_review.current_verdict(after[key]).kind, change_review.ChangeVerdictKind.WORKS)
        for key in ("C2", "C3", "C4"):
            self.assertEqual(after[key], before[key])
        self.assertFalse(status.slots(page, "C1").validation_requested)
        self.assertCountEqual([call.args[1] for call in cleanup.call_args_list], ["C1", "C5"])

    def test_close_ignores_a_change_that_now_names_another_item(self) -> None:
        item, page, _ = self.linked_change_records()
        other = self.add("Check the filters")
        change_review.save_item_link(page.review_list, "C1", other.id, page.production)
        with patch.object(change_review, "end_row_scratch", return_value=[]):
            _ = the_list.close(MORTY.id, item.id, "Done.", source="nate")
        pending = change_review.review_snapshot(page.review_list).pending
        self.assertEqual([(row["#"], row[change_review.ITEM]) for row in pending], [("C1", other.id)])

    def picture_repository(self, main_message: str) -> Path:
        from scripts.lint import scratch_references

        self.enterContext(patch.dict(scratch_references.live_files, clear=True))
        self.enterContext(patch.dict(scratch_references.main_trees, clear=True))
        self.enterContext(patch.dict(os.environ, {
            "HOME": str(self.root), "CLAUDE_CONFIG_DIR": str(self.root / ".claude"),
            "SESSION_TEMP_ROOT": str(self.root / "sessions"), "UNIT_QUEUE_STATE_DIR": str(self.root / "queues")}))
        (self.root / "queues").mkdir()
        repo = self.root / "pictures-repo"
        repo.mkdir()
        _ = cast(object, self.enterContext(patch.dict(os.environ, fixture_git_environment(self.root), clear=True)))
        _ = self.enterContext(patch.object(worktree_records, "main_checkout_for_word", return_value=repo))
        for arguments in (("init", "-q", "-b", "main"), ("commit", "--allow-empty", "-qm", main_message),
                          ("update-ref", "refs/remotes/origin/main", "HEAD")):
            _ = subprocess.run(["git", "-C", str(repo), *arguments], check=True, capture_output=True,
                               timeout=TEST_HANG_GUARD_SECS)
        return repo

    def test_unclaimed_change_images(self) -> None:
        from scripts.review_links import images

        root = self.root / "reviews"
        pictures = root / image_store.CHANGE_FOLDER
        detail, closed, text, pending, linked, reviewed, outside, main, unused, recent = (
            registered_fixture_image(root) for _ in range(10))
        repo = self.picture_repository(f"Change-Review: Main | Open | Read | item L1 | image {main}")
        for identity in (detail, closed, text, pending, linked, reviewed, outside, main, unused):
            os.utime(pictures / identity, (1, 1))
        os.utime(pictures / recent, (NOW.timestamp(), NOW.timestamp()))
        (pictures / "aaaaaaaaaaaa").symlink_to(pictures / unused)
        (pictures / "other").mkdir()
        item = self.add(f"Read the picture {text}")
        done = self.add("Check the closed picture")
        _ = the_list.close(MORTY.id, done.id, "Done.", source="nate")
        store = list_records.item_store(MORTY.id)
        for entry, image in ((item, detail), (done, closed)):
            fields, body = store.read(entry.id)
            fields["record_details"] = json.dumps({"sdlc/C1": {"image": image}})
            store.write(entry.id, fields, body)
        listing = change_review.lists_directory() / (change_review.PREFIX + "test.md")
        listing.parent.mkdir(exist_ok=True)
        _ = listing.write_text(
            f"## To review\n\n| # | Image |\n| --- | --- |\n| C1 | {pending} |\n\n"
            + f"## Reviewed\n\n| # | Image | Item |\n| --- | --- | --- |\n"
            + f"| C2 | {linked} | {item.id} |\n| C3 | {reviewed} | |\n")
        outside_list, doc = self.root / "outside.md", self.root / "production.md"
        _ = outside_list.write_text(f"## To review\n\n| # | Image |\n| --- | --- |\n| C4 | {outside} |\n")
        _ = doc.write_text(f"{change_review.LIST_HEADER} `{outside_list}`\n")
        future = self.root / "future.md"
        _ = future.write_text(f"{change_review.LIST_HEADER} `{listing.with_name('no row yet.md')}`\n")
        owners = (replace(OWNER, doc=staff.LiveDoc(local_machine(), doc)),
                  replace(OWNER, id=staff.StaffId("7d1c4f0a-52be-4f0e-9a36-1b2f6c8e9d10"), name="future", doc=staff.LiveDoc(local_machine(), future)))
        _ = self.enterContext(patch.object(staff, "snapshot", return_value=staff.StaffSnapshot((MORTY, *owners))))
        with redirect_stdout(io.StringIO()) as output:
            self.assertEqual(images.main(["unclaimed"]), 0)
        self.assertEqual(output.getvalue().splitlines(), [
            "1 of 10 picture folders have no name and are older than 14 days", str(pictures / unused)])
        for selection in ((unused,), (text, unused), (pending, outside, unused)):
            with self.subTest(selection=selection):
                found = images.unclaimed_change_images(root, NOW.timestamp(), folder_names=selection)
                self.assertEqual(found.folders, (pictures / unused,))
        _ = self.add(f"Use picture {unused}")
        with redirect_stdout(io.StringIO()) as output:
            self.assertEqual(images.main(["unclaimed"]), 0)
        self.assertEqual(output.getvalue().splitlines(), [
            "0 of 10 picture folders have no name and are older than 14 days"])

        first, second, planned = (registered_fixture_image(root) for _ in range(3))
        for identity in (first, second, planned):
            os.utime(pictures / identity, (1, 1))
        selected = images.unclaimed_change_images(root, NOW.timestamp(), folder_names=(text, planned))
        self.assertEqual(selected.folders, (pictures / planned,))
        message = (f"Work in progress\n\nChange-Review: First | Open | Read | item L1 | image {first}\n"
                   f"Change-Review: Second | Open | Read | item L2 | image {second}")
        for arguments in (("checkout", "-qb", "topic"), ("commit", "--allow-empty", "-qm", message),
                          ("checkout", "-q", "main")):
            _ = subprocess.run(["git", "-C", str(repo), *arguments], check=True, capture_output=True,
                               timeout=TEST_HANG_GUARD_SECS)
        plans = root / ".change-publication"
        plans.mkdir()
        _ = (plans / "pending.json").write_text(json.dumps({"image": planned}))
        selected = images.unclaimed_change_images(root, NOW.timestamp(), folder_names=(first, second, planned))
        self.assertEqual(selected.folders, ())
        with redirect_stdout(io.StringIO()) as output:
            self.assertEqual(images.main(["unclaimed"]), 0)
        self.assertEqual(output.getvalue().splitlines(), [
            "0 of 13 picture folders have no name and are older than 14 days"])

        # Write the commit directly because git commit repairs invalid UTF-8.
        legacy = registered_fixture_image(root)
        os.utime(pictures / legacy, (1, 1))
        git = ["git", "-C", str(repo)]
        head = subprocess.run([*git, "cat-file", "commit", "HEAD"], check=True, capture_output=True,
                              timeout=TEST_HANG_GUARD_SECS)
        raw = head.stdout.partition(b"\n\n")[0] + b"\n\nOld picture \xff" + legacy.encode("ascii")
        commit = subprocess.run([*git, "hash-object", "-t", "commit", "-w", "--stdin"], input=raw,
                                check=True, capture_output=True, timeout=TEST_HANG_GUARD_SECS)
        for arguments in (("update-ref", "refs/heads/legacy", commit.stdout.decode("ascii").strip()),
                          ("config", "i18n.logOutputEncoding", "UTF-16LE"), ("replace", "legacy", "HEAD")):
            _ = subprocess.run([*git, *arguments], check=True, capture_output=True, timeout=TEST_HANG_GUARD_SECS)
        selected = images.unclaimed_change_images(root, NOW.timestamp(), folder_names=(legacy, main))
        self.assertEqual(selected.folders, ())

        queued = registered_fixture_image(root)
        os.utime(pictures / queued, (1, 1))
        note = self.root / "queues/queue.json"
        _ = note.write_text("{}")
        self.assertEqual(images.unclaimed_change_images(root, NOW.timestamp(), folder_names=(queued,)).folders,
                         (pictures / queued,))
        _ = note.write_text(f"a{queued}b")
        self.assertEqual(images.unclaimed_change_images(root, NOW.timestamp(), folder_names=(queued,)).folders, ())

    def test_unclaimed_change_images_requires_all_sources_even_without_candidates(self) -> None:
        from scripts.review_links import images

        item = list_records.item_store(MORTY.id).path(self.add("Check the picture").id)
        listing = change_review.lists_directory() / (change_review.PREFIX + "test.md")
        listing.parent.mkdir(exist_ok=True)
        _ = listing.write_text(change_review.BODY)
        pictures = self.root / "reviews" / image_store.CHANGE_FOLDER
        pictures.mkdir()
        repo = self.picture_repository("Start")
        config = repo / ".git/config"
        shallow = repo / ".git/shallow"
        plan = pictures.parent / ".change-publication/pending.json"
        plan.parent.mkdir()
        _ = plan.write_text("{}")
        doc = self.root / "production.md"
        _ = doc.write_text(f"{change_review.LIST_HEADER} `{listing}`\n")
        owner = replace(OWNER, doc=staff.WrappedDoc(local_machine(), doc))
        _ = (self.root / "staff.json").write_text(json.dumps({"schema": 1, "rows": [
            row.to_json() for row in (MORTY, DWIGHT, owner, OTHER)]}))
        state = self.root / "state"
        for fault, path, replacement in (
                ("unreadable queue", self.root / "queues", "denied"),
                ("shallow repository", shallow, "head"),
                ("unreadable repository", config, "broken"), ("missing production document", doc, "none"),
                ("unreadable saved plan", plan, "broken"),
                ("missing List root", state, "none"), ("empty List", state, "folder"),
                ("unreadable item", item, "broken"), ("missing review folder", listing.parent, "none"),
                ("no review list", listing, "none"), ("unreadable review list", listing, "broken"),
                ("missing staff record", self.root / "staff.json", "none"),
                ("missing picture folder", pictures, "none"), ("picture symlink", pictures, "link")):
            with self.subTest(fault=fault):
                saved = self.root / "saved"
                if path != shallow:
                    _ = path.rename(saved)
                if replacement == "folder":
                    path.mkdir()
                elif replacement == "denied":
                    path.mkdir(mode=0)
                elif replacement == "head":
                    _ = path.write_bytes((repo / ".git/refs/heads/main").read_bytes())
                elif replacement == "broken":
                    _ = path.write_bytes(b"\xff")
                elif replacement == "link":
                    path.symlink_to(saved)
                with redirect_stdout(io.StringIO()) as output, redirect_stderr(io.StringIO()) as errors:
                    code = images.main(["unclaimed"])
                with self.assertRaises((OSError, ValueError, change_review.ChangeReviewError)):
                    _ = images.unclaimed_change_images(pictures.parent, NOW.timestamp(), folder_names=("abcd01234567",))
                if replacement in ("folder", "denied"):
                    path.rmdir()
                elif replacement != "none":
                    path.unlink()
                if path != shallow:
                    _ = saved.rename(path)
                self.assertEqual(code, 1)
                self.assertEqual(output.getvalue(), "")
                self.assertEqual(len(errors.getvalue().splitlines()), 1)
                if path in (config, shallow, doc, plan):
                    self.assertIn(str(repo if path in (config, shallow) else path), errors.getvalue())

    def test_stop_interrupts_the_list_scan(self) -> None:
        _ = self.add("Read the first item")
        with self.assertRaises(list_records.IncompleteListScan):
            _ = list_records.scan_list_records(stopping=lambda: True)

    def test_question_withdrawal_leaves_linked_changes_without_verdicts(self) -> None:
        item, page, _ = self.linked_change_records(self.studio_team_question())
        before = page.review_list.read_bytes()
        closed = the_list.close(MORTY.id, item.id, "Withdraw the question.", source=DWIGHT.name,
                                assigned_to=the_list.ListCloseCaller(DWIGHT, True))
        self.assertEqual(closed.state, list_records.ItemState.CLOSED)
        self.assertEqual(page.review_list.read_bytes(), before)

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
            with (redirect_stdout(output), patch.object(review_link, 'review_root', return_value=status.root),
                  calling_as_owner(key, status.root)):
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
            entry = list_records.load(MORTY.id, identity)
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
            self.assertIn(f"  List {item.number} — Capture the open page: {OWNER.id}\n", output)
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
            self.assertIn(key, list_records.load(MORTY.id, identity).reviews)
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
            self.assertIn(key, list_records.load(MORTY.id, item.id).reviews)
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
            ("C15 withdraw", command(lambda: withdrawal("Use the new filter.", OWNER.name), f"List {item.number} — Keep the List filters and scroll position withdrawn\n",
                "withdraw", *target("C1"), "--reason", "Use the new filter.")),
            ("C17 correct-withdraw-who", command(lambda: withdrawal("Use the new filter.", "morty"),
                f"List {item.number} — Keep the List filters and scroll position withdrawal author set to morty\n",
                "correct-withdraw-who", *target("C1"), "--at", NOW.isoformat(), "--who", "morty")),
            ("C16 reopen", command(reopened, f"List {item.number} — Keep the List filters and scroll position reopened\n",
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
            report = list_records.ListReport(list_records.ReportKind.VALIDATION, 'sdlc/C1', 'Check the window.')
            destination = list_destination.ListDestination(MORTY.id, item.number)
            self.assertEqual(the_list.file_report(MORTY.id, report, item.title, owner=OWNER.id,
                                 producer=item.producer, unit=item.unit, source='nate', reservation=destination),
                             destination)
            change_review.record_review_log(page.review_list, 'C1', f'moved to List item {item.number}', page.production)
            self.seed_linked_change_question(page, status)
            self.check_studio_linked_changes("await openRow(row(1)); await openChange(1);")
            _ = the_list.close(MORTY.id, item.id, 'Removed.', source=list_records.PAGE_SOURCE)

            reply = 'The window stays open.'
            self.answer_linked_change(page, status, 'C1', reply)

            saved = list_records.load(MORTY.id, item.id)
            self.assertIs(saved.state, list_records.ItemState.CLOSED)
            self.assertEqual([entry.what.words for entry in saved.log if isinstance(entry.what, list_records.ReturnedAnswer)],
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
            assert isinstance(report.report, list_records.ListReport)
            self.assertEqual(report.report.evidence_key, 'sdlc/C2')

            self.seed_old_change_ask(page, status, 'C2', 'Does the window stay open?')
            request = status.slots(page, 'C2').question
            assert isinstance(request, change_page.OpenQuestion)
            _ = list_page.submit(status.root, urlencode(self.fields(original, 'remove')), status)
            self.answer_linked_change(page, status, 'C2', reply)
            self.assertFalse(answer_as_owner('sdlc/C2', reply, request.question_id, status))

        saved = list_records.load(MORTY.id, item.id)
        self.assertIs(saved.state, list_records.ItemState.CLOSED)
        self.assertEqual([entry.what.words for entry in saved.log if isinstance(entry.what, list_records.ReturnedAnswer)],
                         [reply])
        self.assertFalse(list_records.load(MORTY.id, report.id).filed_exchanges)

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
            self.seed_old_change_ask(page, status, 'C1', 'Does the window stay open?')
            self.answer_linked_change(page, status, 'C1', reply)
            saved = list_records.load(MORTY.id, item.id)
            _ = list_page.submit(status.root, urlencode(self.rendered_list_read(saved, status)), status)
            saved = list_records.load(MORTY.id, item.id)
            _ = list_page.submit(status.root, urlencode(self.fields(saved, 'remove')), status)

        closed = list_page.saved_action_state(MORTY.id, item.id, status=status, include_detail=True)
        self.assertTrue(closed.get('detail_closed'))
        self.assertIn(reply, closed.get('detail_html', ''))
        saved = list_records.load(MORTY.id, item.id)
        self.assertEqual([entry.what.words for entry in saved.log if isinstance(entry.what, list_records.ReturnedAnswer)],
                         [reply])
        self.assertFalse(list_records.unread_answer_ids(saved))

    def test_mark_read_locks_images_before_the_list(self) -> None:
        item, page, status = self.linked_change_records()
        image_lock = change_routing.review_root() / '.change-image-references.lock'
        keeper_lock = list_records.folder(MORTY.id) / '.lock'
        probes: list[file_lock.LockAvailability] = []

        @contextmanager
        def list_lock(path: Path) -> Generator[file_lock.LockResult]:
            if path == keeper_lock:
                probes.append(file_lock.probe_existing_exclusive(image_lock))
            with file_lock.exclusive(path) as result:
                yield result

        with patch.object(change_review, '_commit'):
            self.seed_old_change_ask(page, status, 'C1', 'Does the window stay open?')
            self.answer_linked_change(page, status, 'C1', 'The window stays open.')
            saved = list_records.load(MORTY.id, item.id)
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
            self.reply_to_work_question(item, 'C1', reply)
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
 await ready(toast,'the Undo toast',null);
 check(toast().querySelector('span').textContent==='Sent to builds and morty.',
       'The Undo toast names the owner and producer.');
 check(!change(1).querySelector('details').open,'The change stays collapsed.');
 toast().querySelector('button').click();
 await ready(()=>!toast(),'the Undo toast closes');
""")

    @unittest.skipUnless(shutil.which("google-chrome"), "Chrome is required for browser checks")
    def test_linked_change_second_question_reads_the_previous_answer(self) -> None:
        with self.studio_linked_changes_fixture() as (item, _page, _status, _deliveries):
            self.ask_first_linked_change_question()
            self.reply_to_work_question(item, 'C1', 'The window stays open.')
            self.check_studio_linked_changes(r"""
 turn();
 await ready(()=>change(1).querySelector('.question-unread'),'the unread answer');
 press(1,'question','Does this also work on Images?');
 await ready(()=>change(1).querySelector('[data-change-exchange]')?.textContent.includes('Does this also work on Images?'),
             'the second question');
 check(!change(1).querySelector('summary [data-new-answer]'),'The change has no New answer mark.');
 check(!row(1).querySelector('.list-row [data-new-answer]'),'The item has no New answer mark.');
 check(document.getElementById('filter-show-answered').dataset.filterCount==='0' &&
       document.getElementById('filter-show-answering').dataset.filterCount==='1',
       'Only Answering includes the open follow-up.');
 const exchange=change(1).querySelector('[data-change-exchange]').textContent;
 const first=exchange.indexOf('Does the window stay open?');
 const answer=exchange.indexOf('The window stays open.');
 const second=exchange.indexOf('Does this also work on Images?');
 check(first>=0 && first<answer && answer<second,'The first answer appears between the two questions.');
""")
            self.reply_to_work_question(item, 'C1', 'It also works on Images.')
            self.check_studio_linked_changes(r"""
 turn();
 const exchange=()=>change(1).querySelector('[data-change-exchange]')?.textContent;
 await ready(()=>exchange()?.includes('It also works on Images.'),'the second answer');
 const parts=['Does the window stay open?','The window stays open.',
              'Does this also work on Images?','It also works on Images.'];
 const positions=parts.map(words=>exchange().indexOf(words));
 check(positions.every((position,index)=>position>(positions[index-1] ?? -1)),
       'Both answers appear under their questions.');
 check(change(1).querySelector('summary [data-new-answer]'),'The change shows the second answer as new.');
""")

    @unittest.skipUnless(shutil.which("google-chrome"), "Chrome is required for browser checks")
    def test_linked_change_question_keeps_a_later_answer_unread(self) -> None:
        with self.studio_linked_changes_fixture() as (item, _page, _status, _deliveries):
            self.ask_first_linked_change_question()
            self.check_studio_linked_changes(r"""
 await openChange(2);
 press(2,'question','Does the recipient stay selected?');
 await ready(()=>change(2).querySelector('[data-change-exchange]'),'the question on C2');
""")
            self.reply_to_work_question(item, 'C1', 'The window stays open.')
            self.check_studio_linked_changes(r"""
 turn();
 await ready(()=>change(1).querySelector('.question-unread'),'the unread answer');
 await openChange(1);
 // The request waits, so the answer on C2 comes after the press and before the save.
 const post=window.fetch.bind(window);
 const waiting=new Promise(resolve=>{
  window.fetch=(url,options)=>{
   if(url!=='/console/studio/card' || options?.method!=='POST') return post(url,options);
   window.fetch=post;
   return new Promise(reply=>{
    window.sendHeldQuestion=()=>reply(post(url,options));
    resolve();
   });
  };
 });
 press(1,'question','Does this also work on Images?');
 await waiting;
""")
            with patch.object(the_list, "now", return_value=NOW + timedelta(minutes=1)):
                self.reply_to_work_question(item, 'C2', 'The recipient stays selected.')
            self.check_studio_linked_changes(r"""
 window.sendHeldQuestion();
 await ready(()=>change(1).querySelector('[data-change-exchange]')?.textContent.includes('Does this also work on Images?'),
             'the second question on C1');
 check(!change(1).querySelector('summary [data-new-answer]'),'The question reads the shown answer.');
 check(change(2).querySelector('summary [data-new-answer]'),'The later answer stays unread.');
 check(row(1).querySelector('.list-row [data-new-answer]'),'The item shows the later answer as new.');
""")

    @unittest.skipUnless(shutil.which("google-chrome"), "Chrome is required for browser checks")
    def test_a_failed_answer_read_shows_its_reason_until_a_read_succeeds(self) -> None:
        with self.studio_linked_changes_fixture() as (item, _page, _status, _deliveries):
            self.ask_first_linked_change_question()
            self.reply_to_work_question(item, 'C1', 'The window stays open.')
            with (patch.object(the_list, "mark_read_after_action", side_effect=OSError("The item is locked.")),
                  redirect_stderr(io.StringIO()) as errors):
                self.check_studio_linked_changes(r"""
 turn();
 await ready(()=>change(1).querySelector('.question-unread'),'the unread answer');
 await openChange(1);
 press(1,'question','Does this also work on Images?');
 const status=document.querySelector('[data-hidden-action-status]');
 await ready(()=>!status.hidden && status.textContent.includes('Item 1: The answer is still unread.'),'the reason of the failed read');
 check(!document.body.textContent.includes('The item is locked.'),'The page shows no system error.');
 await ready(()=>change(1)?.querySelector('[data-change-exchange]')?.textContent.includes('Does this also work on Images?'),'the saved question',null);
 check(row(1).querySelector('.list-row [data-new-answer]'),'The item keeps its New answer mark.');
""")
            self.assertIn("The item is locked.", errors.getvalue())
            self.check_studio_linked_changes(r"""
 await openChange(2);
 press(2,'question','Does the recipient stay selected?');
 const status=document.querySelector('[data-hidden-action-status]');
 await ready(()=>!status.textContent.includes('The answer is still unread.'),'the end of the reason');
 await ready(()=>!row(1).querySelector('.list-row [data-new-answer]'),'the read answer',null);
""")

    @unittest.skipUnless(shutil.which("google-chrome"), "Chrome is required for browser checks")
    def test_linked_change_follow_up_keeps_a_question_saved_only_in_its_slot(self) -> None:
        with self.studio_linked_changes_fixture() as (item, page, status, _deliveries):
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
            self.reply_to_work_question(item, 'C1', 'The Images view uses it.')
            self.check_studio_linked_changes(r"""
 turn();
 const exchange=()=>change(1).querySelector('[data-change-exchange]');
 await ready(()=>exchange()?.textContent.includes('The Images view uses it.'),'the follow-up answer');
 const words=[...exchange().querySelectorAll('p')].map(p=>p.textContent);
 check(words.join('|')==='Which layout fits?|The wide layout fits.|Which view uses it?|The Images view uses it.',
       'The exchange keeps both questions and answers in order. Found: '+words.join('|'));
 check(exchange().querySelectorAll('.question-unread').length===1,'The follow-up reads the first answer. The second answer stays unread.');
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
            self.assertEqual(list_records.load(MORTY.id, item.id).state, item.state)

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
            self.assertIsNone(self.open_work_question(item, 'C1').answer)
            self.reply_to_work_question(item, 'C1', 'The window stays open.')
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
            self.assertIsNone(self.open_work_question(item, 'C2').answer)
            self.reply_to_work_question(item, 'C2', 'It works on phones.')
            self.assertFalse(status.slots(page, 'C2').validation_requested)
            self.assertIs(list_records.load(MORTY.id, item.id).state, list_records.ItemState.WORKING)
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
            self.seed_linked_change_question(page, status)
            self.check_studio_linked_changes("await openRow(row(1)); await openChange(1);")
            self.answer_linked_change(page, status, 'C1', 'The window stays open.')
            self.check_studio_linked_changes(r"""
 await openRow(row(1));
 turn();
 await ready(()=>change(1)?.querySelector('.question-unread'),'the unread change answer');
 itemRead().click();
 await ready(()=>row(1)?.dataset.state==='Closed','the closed Question item');
""")
        saved = list_records.load(MORTY.id, item.id)
        self.assertFalse(list_records.unread_answer_ids(saved))
        change = review_page.read_linked_changes(status.root, {'sdlc/C1'}, staff.snapshot(), zone=user_zone())['sdlc/C1']
        self.assertIsNone(review_page.linked_change_answer(change))

    @unittest.skipUnless(shutil.which("google-chrome"), "Chrome is required for browser checks")
    def test_answered_question_refuses_read_when_a_linked_answer_arrives(self) -> None:
        item = self.answered_list_question()
        with self.studio_linked_changes_fixture(item) as (_, page, status, _deliveries):
            self.seed_linked_change_question(page, status)
            self.check_studio_linked_changes("await openRow(row(1)); await openChange(1);")
            item = list_records.load(MORTY.id, item.id)
            stale = self.rendered_list_read(item, status)
            self.answer_linked_change(page, status, 'C1', 'The window stays open.')
            with self.assertRaisesRegex(list_records.ListError, 'A new answer arrived'):
                _ = list_page.submit(status.root, urlencode(stale), status)
            stale = self.rendered_list_read(item, status)
            cutoff = datetime.fromisoformat(stale['change_read'].split(',', 1)[0])
            change_review.record_review_log(page.review_list, 'C2', 'Answer: The labels fit.',
                                            page.production, OWNER.id, event_time=cutoff + timedelta(minutes=1))
            with self.assertRaisesRegex(list_records.ListError, 'A new answer arrived'):
                _ = list_page.submit(status.root, urlencode(stale), status)
            self.assertIs(list_records.load(MORTY.id, item.id).state, list_records.ItemState.ANSWERED)
            keys = {'sdlc/C1', 'sdlc/C2'}
            changes = review_page.read_linked_changes(status.root, keys, staff.snapshot(), zone=user_zone())
            self.assertEqual(set(changes), keys)
            self.assertTrue(all(review_page.linked_change_answer(change) is not None for change in changes.values()))
            self.check_studio_linked_changes(r"""
 itemRead().click();
 const detail=()=>recordDetails(row(1));
 await ready(()=>detail().querySelector('.unapplied-save')?.textContent.includes('A new answer arrived'),
             'the stale read message');
 check(state()==='Answered','The stale read keeps the Question open.');
""")
            fresh = self.rendered_list_read(item, status)
            _ = list_page.submit(status.root, urlencode(fresh), status)
            self.assertIs(list_records.load(MORTY.id, item.id).state, list_records.ItemState.CLOSED)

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
                                linked=list_destination.ListDestination(MORTY.id, item.number), owner=OTHER.id, members=staff.snapshot())
                    item = list_records.load(MORTY.id, item.id)
                    self.assertEqual((item.state, item.marks), (list_records.ItemState.NEW, {list_records.ItemMark.NEEDS_ME}))
                    _ = list_page.submit(status.root, urlencode(self.rendered_list_read(item, status)), status)
                    self.assertFalse(list_records.unread_answer_ids(list_records.load(MORTY.id, item.id)))
                    change = review_page.read_linked_changes(
                        status.root, {'sdlc/'+row}, staff.snapshot(), zone=user_zone())['sdlc/'+row]
                    self.assertIsNone(review_page.linked_change_answer(change))

    def cut_question_form(self, item: list_records.ListItem, status: change_page.DeliveryStatus) -> tuple[str, dict[str, str]]:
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
        item = list_records.load(MORTY.id, item.id)
        self.assertIs(item.state, list_records.ItemState.WORKING)
        with (patch.object(staff, "caller_identity", return_value=OWNER.current_session), redirect_stdout(io.StringIO())):
            self.assertEqual(the_list.main(["answer", item.id, "--keeper", MORTY.id, "--question", "Q1",
                                           "--text", "Yes, the layout fits."]), 0)
        item = list_records.load(MORTY.id, item.id)
        self.assertIs(item.state, list_records.ItemState.ANSWERED)

        with (patch.object(the_list.ListQuestionRouting, "_owner_available", return_value=False),
              patch.object(change_page, "send_question", return_value=question_outcome()) as send):
            form, fields = self.cut_question_form(item, status)
            self.assertEqual(form.count(f'data-send-receiver="{MORTY.name}"'), 2)
            _ = list_page.submit(status.root, urlencode({
                **fields, "action": "read", "words": "Use that layout.", "until": "",
            }), status)
            item = list_records.load(MORTY.id, item.id)
            self.assertIs(item.state, list_records.ItemState.CLOSED)
            item = the_list.reopen(MORTY.id, item.id, source="nate")
            _, fields = self.cut_question_form(item, status)
            _ = list_page.submit(status.root, urlencode({
                **{name: value for name, value in fields.items() if name != "change_read"}, "action": "tell", "words": "Keep the spacing.", "until": "",
            }), status)
            item = list_records.load(MORTY.id, item.id)
            self.assertIs(item.state, list_records.ItemState.CLOSED)
            item = the_list.reopen(MORTY.id, item.id, source="nate")
            _, fields = self.cut_question_form(item, status)
            list_page.deliver(list_page.submit(status.root, urlencode({
                **{name: value for name, value in fields.items() if name != "change_read"}, "action": "question", "words": "Does the menu fit too?", "until": "",
            }), status))
        item = list_records.load(MORTY.id, item.id)
        notices = {notice.action: notice.recipient_id(MORTY.id)
                   for notice in the_list.feedback_requests(item).values() if notice.words in (
                       "Use that layout.", "Keep the spacing.")}
        self.assertEqual(notices, {"read": MORTY.id, "tell": MORTY.id})
        self.assertEqual(send.call_args.args[0], MORTY.id)
        self.assertIs(item.state, list_records.ItemState.WORKING)

    def test_question_from_nate_shows_each_reply_and_time_once(self) -> None:
        key = "submission/question/two-exchanges"
        words, reply = "Will the first screen fit?", "The first screen fits."
        prompt = list_exchange.Exchange(list_exchange.Source.SCOPED_REPLY, key, "followup:1",
            list_exchange.Direction.ANSWER_TO_NATE, words, NOW - timedelta(minutes=9), list_exchange.Nate.USER,
            OWNER.id, list_exchange.ExchangeAnswer(reply, NOW - timedelta(minutes=5), list_exchange.AnswerRead.UNREAD))
        with the_list.lock_exchange_source(key) as source:
            row = the_list.file_exchanges(source, (prompt,), "Check the screens", linked=the_list.NextNumber.AVAILABLE,
                                          owner=OWNER.id, members=staff.snapshot())
        item = list_records.load(row.keeper, f"L{row.number}")
        status = change_page.DeliveryStatus(self.root / "reviews")
        _, fields = self.cut_question_form(item, status)
        _ = fields.pop("change_read", None)
        with patch.object(change_page, "send_question", return_value=question_outcome()):
            list_page.deliver(list_page.submit(status.root, urlencode({
                **fields, "action": "question", "words": "Will the next screen fit?", "until": "",
            }), status))
        with patch.object(staff, "caller_identity", return_value=MORTY.current_session), redirect_stdout(io.StringIO()):
            self.assertEqual(the_list.main(["answer", item.id, "--question", "Q1", "--text", "The next screen fits."]), 0)
        item = list_records.load(row.keeper, item.id)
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
        item = list_records.load(MORTY.id, item.id)
        question, = item.questions
        time = datetime.fromisoformat(question.asked_at).isoformat()
        for answered in (False, True):
            with self.subTest(answered=answered):
                if answered:
                    with patch.object(staff, "caller_identity", return_value=OWNER.current_session), redirect_stdout(io.StringIO()):
                        self.assertEqual(the_list.main(["answer", item.id, "--keeper", MORTY.id, "--question",
                                                       question.question_id, "--text", "Yes, it fits."]), 0)
                current = list_records.load(MORTY.id, item.id)
                detail = list_page.render_item_detail(status.root, list_page.ListRecord(MORTY.id, current),
                                                     status=status, review_records={}).decode()
                card = detail.split(f'data-question="{question.question_id}">', 1)[1].split("</section>", 1)[0]
                self.assertIn(f'<h3>Question from nate · <time datetime="{time}">', card)
                self.assertEqual(detail.count(f'<time datetime="{time}">'), 1)

    def test_feedback_closes_the_question_and_keeps_the_notice(self) -> None:
        store = list_records.item_store(MORTY.id)
        list_settings.write_model(store.folder(), list_settings.Model.NEW)
        list_settings.write_routes(store.folder(), {list_settings.Family.QUESTIONS: list_settings.Route.MOVED})
        kind = new_item_dialog.SubmissionKind.QUESTION
        status = change_page.DeliveryStatus(self.root / "reviews")
        words = "Use the wide layout."
        for case in ("reply", "agent question", "to nate", "approval", "waiting", "park", "active park",
                     "expired park", "later reply", "linked reply", "no change_read", "filed follow-up"):
            with self.subTest(case=case):
                request = new_item_dialog.NewItemRequest(f"r1-{uuid4().hex}-{kind}-{MORTY.id}", kind, MORTY.id,
                    "Which layout fits?", new_item_dialog.NoEvidence(), page="studio",
                    page_recipient=new_item_dialog.PageRecipient.SELECTED)
                question = review_submissions.submit(request)
                item = list_records.load_question_item(question.path)
                with patch.object(staff, "caller_identity", return_value=MORTY.current_session), redirect_stdout(io.StringIO()):
                    self.assertEqual(the_list.main(["answer", item.id, "--keeper", MORTY.id, "--question", question.id,
                                                   "--text", "The wide layout fits."]), 0)
                item = list_records.load(MORTY.id, item.id)
                self.assertIs(item.state, list_records.ItemState.ANSWERED)
                if case == "agent question":
                    _ = the_list.ask_question(MORTY.id, item.id, MORTY, "Which color?", waits=False, request="color")
                elif case == "approval":
                    _ = the_list.add_ask(MORTY.id, item.id, kind=list_records.AskKind.APPROVAL, target=OWNER.id,
                        what="Approve the layout.", why="The layout fits.", config=False, requester=MORTY.id, source=MORTY.name)
                elif case in ("to nate", "waiting"):
                    sender = OWNER.id if case == "to nate" else list_exchange.Nate.USER
                    message = list_exchange.Message("next", sender, "Which font?", NOW,
                                                    recipient=OWNER.id if case == "waiting" else None)
                    origin = (list_exchange.ConversationOrigin.TO_NATE if case == "to nate"
                              else list_exchange.ConversationOrigin.FROM_NATE)
                    turn = list_exchange.ConversationTurn.NATE if case == "to nate" else OWNER.id
                    conversation = list_exchange.Conversation(origin, message.id, turn, (message,))
                    with store.locked():
                        the_list.save_item(store, replace(item, conversation=conversation))
                elif case == "filed follow-up":
                    first, = the_list.displayed_exchanges(item)
                    pending = replace(first, exchange_id="followup:2", question="Which font?",
                                      answer=list_exchange.QuestionWithoutAnswer.OPEN)
                    ask = list_exchange.Message("sdlc/C1/first", list_exchange.Nate.USER, "Does it fit?", NOW, recipient=OWNER.id)
                    reply = list_exchange.Message("sdlc/C1/reply", OWNER.id, "Yes.", NOW, reply_to=ask.id,
                                                  action=list_exchange.ConversationAction.REPLY)
                    conversation = list_exchange.Conversation(list_exchange.ConversationOrigin.FROM_NATE, ask.id,
                                                              list_exchange.ConversationTurn.NATE, (ask, reply))
                    with store.locked():
                        the_list.save_item(store, replace(item, filed_exchanges=(first, pending), conversation=conversation))
                elif case in ("active park", "expired park"):
                    until = NOW + timedelta(hours=1 if case == "active park" else -1)
                    with store.locked():
                        the_list.save_item(store, replace(item, parked_until=until))
                if case in ("linked reply", "no change_read"):
                    _, page, status = self.linked_change_records(item)
                    _, fields = self.cut_question_form(list_records.load(MORTY.id, item.id), status)
                    if case == "no change_read":
                        _ = fields.pop("change_read", None)
                    change_review.record_review_log(page.review_list, "C1", "Answer: The labels fit.",
                        page.production, OWNER.id, event_time=NOW + timedelta(minutes=1))
                else:
                    _, fields = self.cut_question_form(list_records.load(MORTY.id, item.id), status)
                if case == "later reply":
                    entry = list_records.ItemChange(NOW + timedelta(minutes=1), list_records.ReturnedAnswer(
                        list_records.ReturnedAnswerId("submission/question/extra", "followup:1"), "The labels fit."), OWNER.id)
                    with store.locked():
                        the_list.save_item(store, replace(item, log=(*item.log, entry), unread_since=entry.time))
                park = case == "park"
                delivery = list_page.submit(status.root, urlencode({
                    **fields, "action": "park" if park else "tell", "words": "" if park else words,
                    "until": "delivered" if park else "",
                }), status)
                with patch.object(change_page, "send_to_staff", return_value=change_page.DeliveryConfirmed()):
                    list_page.deliver(delivery)
                saved = list_records.load(MORTY.id, item.id)
                if case in ("reply", "expired park"):
                    self.assertEqual((saved.state, saved.closing_words), (list_records.ItemState.CLOSED, "Read by nate"))
                    state = list_page.saved_action_state(MORTY.id, item.id, status=status)
                    self.assertEqual((state["reply_chip"], state["reply_pill"]), ("closed", "closed"))
                else:
                    self.assertIs(saved.state, list_records.ItemState.ANSWERED)
                if park:
                    self.assertIs(saved.parked_until, list_records.ParkUntilDelivered.DELIVERED)
                else:
                    self.assertEqual([(note.words, note.state) for note in the_list.feedback_requests(saved).values()
                                      if note.action == "tell"], [(words, "sent")])
                self.assertEqual(bool(list_records.unread_answer_ids(saved)), case == "later reply")
                if case == "agent question":
                    read = the_list.mark_read(MORTY.id, item.id, source=list_records.PAGE_SOURCE)
                    self.assertIs(read.state, list_records.ItemState.WORKING)
                    self.assertIsInstance(read.agent_questions[0].status, list_records.AgentQuestionOpen)
                    state = list_page.saved_action_state(MORTY.id, item.id, status=status)
                    self.assertEqual((state["reply_chip"], state["reply_pill"]), ("answering", "answering"))
                if case in ("linked reply", "no change_read"):
                    self.assertIs(saved.unread_since, list_records.NoTimestamp.UNSET)
                    change = review_page.read_linked_changes(status.root, {"sdlc/C1"}, staff.snapshot(), zone=user_zone())
                    self.assertIsNotNone(review_page.linked_change_answer(change["sdlc/C1"]))

    def test_only_mark_read_gives_works_to_the_linked_changes_of_a_question(self) -> None:
        answered = self.answered_list_question()
        store = list_records.item_store(MORTY.id)
        cases = (("tell", "The menu is too wide.", change_review.ChangeVerdictKind.NONE),
                 ("read", "", change_review.ChangeVerdictKind.WORKS),
                 ("read", "The menu fits.", change_review.ChangeVerdictKind.WORKS))
        for route, (action, words, verdict) in product(list_settings.Route, cases):
            with self.subTest(route=route, action=action, words=words):
                routes = {list_settings.Family.CHANGES: list_settings.Route.SOURCE}
                list_settings.write_routes(list_records.folder(MORTY.id), routes)
                with store.locked():
                    the_list.save_item(store, answered)
                item, page, status = self.linked_change_records(answered)
                if route is list_settings.Route.MOVED:
                    # The item itself keeps the change and its verdict.
                    details = change_move.read("sdlc/C1", page.review_list, item, staff.snapshot()).changes[0].details
                    list_settings.write_routes(list_records.folder(MORTY.id), {list_settings.Family.CHANGES: route})
                    for number in range(1, 6):
                        _ = item_changes.save(page.review_list, item.id, f"Check the window {number}", details.copy(),
                                              False, key=f"sdlc/C{number}")
                item = list_records.load(MORTY.id, answered.id)
                self.assertTrue(item.reviews)
                _, fields = self.cut_question_form(item, status)
                with (patch.object(change_review, "_commit"),
                      patch.object(change_page, "send_to_staff", return_value=change_page.DeliveryConfirmed())):
                    list_page.deliver(list_page.submit(status.root, urlencode({
                        **fields, "action": action, "words": words, "until": ""}), status))
                saved = list_records.load(MORTY.id, item.id)
                self.assertEqual((saved.state, saved.closing_words), (list_records.ItemState.CLOSED, "Read by nate"))
                rows = {"sdlc/" + row["#"]: row for row in change_review.review_rows(page.review_list)}
                if route is list_settings.Route.MOVED:
                    rows = {key: item_changes.cells(saved, key) for key in item.reviews}
                self.assertEqual({key: change_review.current_verdict(rows[key]).kind for key in item.reviews},
                                 dict.fromkeys(item.reviews, verdict))

    def test_a_later_reply_reopens_a_read_question(self) -> None:
        for item in (self.answered_team_question(), self.answered_list_question()):
            with self.subTest(kind=item.question_kind):
                closed = the_list.mark_read(MORTY.id, item.id, source=list_records.PAGE_SOURCE)
                self.assertIs(closed.state, list_records.ItemState.CLOSED)
                exchanges = the_list.question_item_exchanges(closed)
                previous = exchanges[-1]
                reply = list_exchange.Exchange(previous.source, previous.source_key, "followup:2",
                    list_exchange.Direction.ANSWER_TO_NATE, "Does it fit on a phone?", NOW, list_exchange.Nate.USER,
                    OWNER.id, list_exchange.ExchangeAnswer("Yes.", NOW + timedelta(minutes=1), list_exchange.AnswerRead.UNREAD))
                destination = list_destination.ListDestination(MORTY.id, item.number)
                if item.question_kind is list_records.QuestionItemKind.TO_NATE:
                    store = list_records.item_store(MORTY.id)
                    entry = list_records.ItemChange(NOW, list_records.ReturnedAnswer(
                        list_records.ReturnedAnswerId("submission/question/extra", "followup:1"), "It fits."), OWNER.id)
                    with store.locked():
                        the_list.save_item(store, replace(closed, log=(*closed.log, entry)))
                    earlier = replace(reply, exchange_id="followup:3", answer=list_exchange.ExchangeAnswer(
                        "It fits.", NOW - timedelta(minutes=1), list_exchange.AnswerRead.UNREAD))
                    with the_list.lock_exchange_source(previous.source_key) as source:
                        _ = the_list.file_exchanges(source, (*exchanges, earlier), item.title,
                            linked=destination, owner=OWNER.id, members=staff.snapshot())
                    imported = list_records.load(MORTY.id, item.id)
                    self.assertTrue(list_records.unread_answer_ids(imported))
                    self.assertIs(imported.state, list_records.ItemState.CLOSED)
                with the_list.lock_exchange_source(previous.source_key) as source:
                    _ = the_list.file_exchanges(source, (*exchanges, reply), item.title,
                        linked=destination, owner=OWNER.id, members=staff.snapshot())
                saved = list_records.load(MORTY.id, item.id)
                self.assertIs(saved.state, list_records.ItemState.ANSWERED)
                page = list_page.render(self.root / "reviews", rows_from=list_page.StudioRows.PUBLISHED).decode()
                row = page.split(f'data-number="{item.number}"', 1)[1].split("</tbody>", 1)[0]
                self.assertIn('data-reply-chip="answered"', row)
                self.assertIn('<small data-new-answer>', row)

    def test_followup_button_stays_in_the_row_until_mark_read_closes(self) -> None:
        item = self.answered_team_question()
        status = change_page.DeliveryStatus(self.root / "reviews")
        form, _ = self.cut_question_form(item, status)
        row = form.split('class="list-composer-bar"', 1)[1]
        self.assertIn("Ask a follow-up", row)
        self.assertIn('value="question"', row)
        self.assertEqual(form.count('name="words"'), 1)
        # List 2495: Mark read with no words on the last answer closes the question.
        read = the_list.mark_read(MORTY.id, item.id, source=list_records.PAGE_SOURCE)
        self.assertIs(read.state, list_records.ItemState.CLOSED)

    def test_linked_items_lists_a_closed_relation_once_and_keeps_blockers_and_urls(self) -> None:
        related = self.add("Related item", number=210)
        _ = self.add("Blocking item", number=211)
        url = "https://console.test/check"
        item = the_list.add(MORTY.id, "Inspect the links", owner=OWNER.id, source="nate", changes={
            "latest_status": f"See {url}.", "related_to": (210,),
            "blocked_by": (list_records.ItemDependency(211, "The check passes."),),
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

    @unittest.skipUnless(shutil.which("google-chrome"), "Chrome is required to check search marks.")
    def test_browser_marks_rows_on_scroll_and_clears_the_whole_list(self) -> None:
        for number in range(1, 49):
            _ = self.add(f"Studio item {number}")
        markup = list_page.render(self.root / "reviews", include_counts=False).decode()
        probe = r"""<script>
(async()=>{
 const failures=[];
 const check=(ok,message)=>{if(!ok) failures.push(message);};
 const search=document.querySelector('#list-search');
 const filter=value=>{
  search.value=value;
  search.dispatchEvent(new CustomEvent('filterchange',{detail:value,bubbles:true}));
 };
 const marks=row=>[...row.querySelectorAll('strong mark[data-search-match]')].map(m=>m.textContent).join('|');
 const rows=document.querySelectorAll('[data-list-item]');
 const first=rows[0],last=rows[rows.length-1];
 filter('stdio');
 check(marks(first)==='St|dio','The first row has marks when the filter returns.');
 check(last.getBoundingClientRect().top>innerHeight && !marks(last),'The last row has no marks before the scroll.');
 const scrolled=new Promise(resolve=>addEventListener('scroll',resolve,{once:true}));
 last.scrollIntoView({block:'center',behavior:'instant'});
 await scrolled;
 check(marks(last)==='St|dio','The last row has marks when the scroll ends.');
 filter('');
 check(!document.querySelector('mark[data-search-match]'),'The clear removes the marks from every row.');
 const result=document.createElement('p');result.id='probe-results';
 result.textContent=JSON.stringify(failures);document.body.append(result);
})();
</script>"""
        self.browser_actions(markup, "", probe, reduced_motion=True, window_size=(1440, 900))

    @unittest.skipUnless(shutil.which("google-chrome"), "Chrome is required to check search marks.")
    def test_browser_fuzzy_search_marks_the_list_chart_and_open_item(self) -> None:
        item = self.add("Studio view", number=41)
        description = "Read https://example.invalid/Studio?x=1&y=2.\n\nCheck the Stduio view."
        _ = the_list.update(MORTY.id, item.id, {"description": description}, source="nate")
        root = self.root / "reviews"
        markup = self.render_card_fixture(root, include_counts=False).decode()
        chart = page_frame.complete_detail(org_chart.fragment(root, OWNER.id).encode()).decode()
        setup = """<script>
let holdChartRead=false;
window.fetch=async(path,options)=>{
 if(String(path).endsWith('/confirm')) return Response.json({});
 if(new URLSearchParams(options?.body).get('action')==='edit-title')
  return Response.json({title:'Camera view',title_sort:'camera view'},{status:200});
 if(holdChartRead && new URL(path,location.href).searchParams.has('org-chart')) return new Promise(()=>{});
 return {ok:true,text:async()=>ORG_MARKUP};
};
</script>"""
        setup = setup.replace("ORG_MARKUP", json.dumps(chart).replace("<", r"\u003c"))
        probe = r"""<script>
(async()=>{
 const failures=[];
 const check=(ok,message)=>{if(!ok) throw new Error(message);};
 const wait=async (predicate,message)=>{
  for(let i=0;i<100 && !predicate();i++) await new Promise(resolve=>setTimeout(resolve,25));
  check(predicate(),message);
 };
 const marks=element=>[...element.querySelectorAll('mark[data-search-match]')].map(mark=>mark.textContent).join('|');
 const search=document.querySelector('#list-search');
 const row=document.querySelector('[data-number="41"]');
 const title=row.querySelector('[data-label="Item"] strong');
 const view=name=>document.querySelector('[data-studio-view-button="'+name+'"]');
 const type=text=>check(document.execCommand('insertText',false,text),'The browser inserts the text.');
 const find=text=>{search.focus();search.select();type(text);};
 try{
  search.focus();
  for(const [letter,expected] of [['s','S'],['t','St'],['u','Stu'],['d','Stud']]){
   type(letter);
   await wait(()=>marks(title)===expected,'The title marks each letter of '+search.value+'.');
  }
  find('stdio');
  await wait(()=>marks(title)==='St|dio','The List title marks the fuzzy match.');
  view('org-chart').click();
  const orgTitle=()=>document.querySelector('[data-org-row="L41"] .org-title');
  await wait(()=>orgTitle() && marks(orgTitle())==='St|dio','The Org chart marks the fuzzy match.');
  view('list').click();
  row.querySelector('.list-toggle').click();
  const detail=()=>recordDetails(row);
  await wait(()=>!row.hidden && recordIsOpen(row) && !!detail().querySelector('[data-description-text]'),'The List opens the item.');
  const box=detail().querySelector('[data-description-text]'),link=box.querySelector('a');
  check(search.value==='stdio' && marks(title)==='St|dio' && marks(link)==='St|dio',
   'The search marks the open title and description.');
  const descriptionText=()=>[...box.querySelectorAll('p')].map(p=>p.textContent).join('\n\n');
  check(title.textContent==='Studio view' && descriptionText()===DESCRIPTION &&
   link.href==='https://example.invalid/Studio?x=1&y=2','The marks preserve the text and URL.');
  const selected=getSelection();
  selected.setBaseAndExtent(link.lastChild,link.lastChild.length,link.firstChild,0);
  const savedText=selected.toString();
  search.value='studio';
  search.dispatchEvent(new InputEvent('input',{bubbles:true}));
  await wait(()=>marks(title)==='Studio' && marks(box.querySelector('p:last-child'))==='Stduio',
   'The exact title match permits a fuzzy match in the description.');
  check(savedText.includes('Studio') && selected.toString()===savedText,'The selected link text survives a new mark.');
  selected.removeAllRanges();
  row.querySelector('[data-edit-title]').click();
  const titleForm=row.querySelector('[data-title-editor]');
  check(titleForm.elements.title.value==='Studio view','The title editor has the full title.');
  type(' edit');
  check(titleForm.elements.title.value==='Studio view edit','The title editor accepts text.');
  titleForm.querySelector('[data-cancel-title]').click();
  detail().querySelector('[data-edit-description]').click();
  const descriptionForm=detail().querySelector('[data-description-editor]');
  check(descriptionForm.elements.description.value===DESCRIPTION,'The description editor has the full text.');
  descriptionForm.elements.description.select();
  type('Edited description');
  check(descriptionForm.elements.description.value==='Edited description','The description editor accepts text.');
  descriptionForm.querySelector('[data-cancel-description]').click();
  const words=detail().querySelector('textarea[name="words"]');
  words.focus();
  type('Keep these Studio words.');
  find('studi');
  await wait(()=>marks(title)==='Studi' && marks(link)==='Studi','The open item marks the new search.');
  check(words.value==='Keep these Studio words.','The new search preserves the words.');
  search.select();
  check(document.execCommand('delete'),'The browser clears the search.');
  await wait(()=>!document.querySelector('mark[data-search-match]'),'Clearing the search removes every mark.');
  check(box.querySelector('a')===link && title.textContent==='Studio view' &&
   descriptionText()===DESCRIPTION && words.value==='Keep these Studio words.',
   'Clearing the search preserves the link, text and draft.');
  find('stdio');
  await wait(()=>marks(title)==='St|dio','The current search matches the original title.');
  // A row with unsent words stays in the List.
  words.focus();words.select();
  check(document.execCommand('delete'),'The browser clears the words.');
  row.querySelector('[data-edit-title]').click();
  titleForm.elements.title.select();
  type('Camera view');
  titleForm.requestSubmit();
  await wait(()=>title.textContent==='Camera view' && row.hidden,'The search hides the renamed item in the List.');
  holdChartRead=true;
  view('org-chart').click();
  await wait(()=>orgTitle()?.textContent==='Studio view' && marks(orgTitle())==='St|dio',
   'The Org chart still shows and marks the previous title.');
  const chartLink=document.querySelector('[data-org-row="L41"] .org-num');
  chartLink.click();
  await wait(()=>!row.hidden && recordIsOpen(row),'The Org chart link shows and opens the renamed item.');
  check(search.value==='' && !new URLSearchParams(chartLink.hash.slice(1)).has('q'),
   'The Org chart item link clears the search.');
 }catch(error){failures.push(String(error));}
 const result=document.createElement('p');result.id='probe-results';
 result.textContent=JSON.stringify(failures);document.body.append(result);
})();
</script>""".replace("DESCRIPTION", json.dumps(description))
        self.browser_actions(markup, setup, probe, reduced_motion=True)

    def test_fuzzy_search_matches_and_marks_a_long_word_in_a_small_heap(self) -> None:
        node = shutil.which('node') or str(next(Path('/nix/store').glob('*nodejs*/bin/node')))
        probe = fuzzy_search.SCRIPT + fuzzy_search.HIGHLIGHT_SCRIPT + r'''
const assert=require('node:assert/strict');
// Count only arrays that the search creates. queryObjects collects garbage first.
class Uint8Array extends globalThis.Uint8Array {}
const shared='a'.repeat(4095),word=shared+'b',candidate=shared+'c';
const fold=character=>character;
const endings=['c',...Array.from({length:63},(_,index)=>String.fromCodePoint(0x4e00+index))];
function checkCache(){
 assert.ok(fuzzyPairs.units<=fuzzyPairCacheUnits);
 let units=0;
 for(const key of fuzzyPairs.comparisons.keys()) units+=key.length;
 assert.equal(fuzzyPairs.units,units);
}
let marked=0;
applyFuzzyMarks=(_element,mask)=>{
 assert.equal(mask.length,4096);
 assert.equal(mask.indexOf(0),4095);
 marked++;
};
const highlight=fuzzyHighlighter(word,fold);
for(const ending of endings){
 const textContent=shared+ending;
 assert.equal(fuzzyMatches(word,[textContent]),true);
 checkCache();
 highlight({textContent,querySelectorAll:()=>[]});
}
assert.equal(marked,endings.length);
assert.equal(require('node:v8').queryObjects(Uint8Array),0);
for(const ending of endings){
 const query=shared+(ending==='c' ? 'b' : ending);
 assert.equal(fuzzyMatches(query,[candidate]),true);
 checkCache();
 fuzzyHighlighter(query,fold)({textContent:candidate,querySelectorAll:()=>[]});
}
assert.equal(marked,2*endings.length);
assert.equal(fuzzyPairs.comparisons.size,1);
assert.equal(fuzzyMatches('',[candidate]),true);
assert.equal(fuzzyPairs.comparisons.size,0);
checkCache();
// The separator adds one unit to the two halves of the key.
const half='a'.repeat(fuzzyPairCacheUnits/2-1);
assert.equal(fuzzyMatches(half+'b',[half+'c']),true);
assert.equal(fuzzyPairs.comparisons.size,0);
checkCache();
'''
        # A background compile job holds the last search array until it ends. Compile on the main thread.
        result = subprocess.run([node, '--max-old-space-size=32', '--no-concurrent-recompilation', '-e', probe],
                                cwd=self.root, capture_output=True, text=True, timeout=40)
        self.assertEqual(result.returncode, 0, result.stderr)


if __name__ == '__main__':
    _ = unittest.main()
