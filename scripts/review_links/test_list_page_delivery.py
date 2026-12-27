"""Test List delivery actions and receipts."""
from __future__ import annotations

import base64
import errno
import html
import io
import json
import os
import re
import shutil
import subprocess
import sys
import threading
import time
import unittest
import unittest.mock as mock
from collections.abc import Callable, Generator, Mapping
from concurrent.futures import Future, ThreadPoolExecutor
from contextlib import ExitStack, contextmanager, redirect_stderr, redirect_stdout
from dataclasses import replace
from datetime import timedelta
from pathlib import Path
from typing import cast
from unittest.mock import patch
from urllib.parse import parse_qs, urlencode
from uuid import uuid4
from xml.etree import ElementTree
from scripts.production import list_records, list_settings
from scripts.herdr.place import HerdrPlace
from scripts.lib import conf, file_lock
from scripts.lib.test_hang_guard import TEST_HANG_GUARD_SECS
from scripts.lib.user_zone import shown_time, user_zone
from scripts.lint.memory_test_support import write_config_fixture
from scripts.message import review_hold, send as message_send, send_result, session_send, sessions
from scripts.review_links.test_review_submissions import PNG
from scripts.review_links.test_page_question import FakeQuestionTransport, question_outcome
from scripts.production import (
    change_move, change_review, change_routing, delivery_state, investigation, list_exchange, repeat_rule, session_pane, staff, the_list,
    unrouted_alert,
)
from scripts.review_links import go_ledger, list_page, list_question_delivery, notice_alerts, staff_names
from scripts.review_links import answer_sources, change_browser, change_page, decision_items, question_answers, question_record
from scripts.review_links import review_actions, review_events, review_items, review_page, save_outbox, send_hold, serve, studio_page
from scripts.review_links.test_staff_names import without_role_colors
from scripts.review_links.list_page_test_support import (
    ListPageFixture, MORTY, OWNER, OTHER, DWIGHT, NOW, DELIVERED_SEEN_FETCH_STUB, without_scripts,
    load_tests as load_tests,
)

NOT_SAVED = "Your words are not saved yet, because the disk of the Studio is full. They stay here until they are saved. You do nothing."
NO_ANSWER = "Your words are not saved yet, because the Studio does not answer. They stay here until they are saved. You do nothing."
ACTION_NOT_SAVED = "Your action is not saved yet, because the disk of the Studio is full. It stays here until it is saved. You do nothing."


def press_not_saved(action: str, *, answers: bool = True) -> str:
    kind = "answer" if action in ("go", "works") else "action"
    text = ACTION_NOT_SAVED.replace("Your action", f"Your {kind}")
    return text if answers else text.replace("the disk of the Studio is full", "the Studio does not answer")


class ListPageDeliveryTests(ListPageFixture):
    def test_delivery_park_omits_the_overdue_check(self) -> None:
        item = self.add("Publish the reviewed change", number=123, next_check=NOW - timedelta(hours=1))
        _ = the_list.park(MORTY.id, item.id, list_records.ParkUntilDelivered.DELIVERED, source="nate")
        markup = self.render_card_fixture(self.root / "reviews", include_counts=False).decode()
        row = markup.split('data-number="123"', 1)[1].split("</tbody>", 1)[0]
        self.assertIn("Parked until delivered", row)
        self.assertNotIn("<small data-list-check>", row)
        self.assertEqual(list_page.saved_action_state(MORTY.id, item.id)["check_html"], "")
        _ = the_list.unpark(MORTY.id, item.id, source="nate")
        check = list_page.saved_action_state(MORTY.id, item.id)["check_html"]
        self.assertIn('<span class="warning">Check overdue Nov 16 12:00 EST</span>', check)

    @unittest.skipUnless(shutil.which("google-chrome"), "Chrome is required for browser checks")
    def test_window_send_files_one_linked_row_before_the_notice(self) -> None:
        self.check_live_window_send(lose_reply=False)

    @unittest.skipUnless(shutil.which("google-chrome"), "Chrome is required for browser checks")
    def test_window_bug_receipt_shows_the_saved_number_owner_and_producer(self) -> None:
        self.check_live_window_send(lose_reply=False, kind="bug")

    @unittest.skipUnless(shutil.which("google-chrome"), "Chrome is required for this browser test")
    def test_browser_make_top_priority_saves_and_shows_its_band_at_once_while_a_send_of_the_card_is_held(self) -> None:
        _ = self.studio_avatars(MORTY.id)
        first = self.add("First item", number=1)
        _ = self.add("Second item", number=2)
        root = self.root / "reviews"
        initial = self.render_card_fixture(root, include_counts=False).decode()
        _ = staff.set_producer_top_item(MORTY.id, staff.TopItem(first.number))
        fresh = self.render_card_fixture(root, include_counts=False).decode()
        saved = list_page.action_state(MORTY.id, first, status=change_page.DeliveryStatus(root),
                                       top_priority=list_page.TopPriority.SHOWN, include_top_band=True)
        band = saved.get("top_band_html", "")
        self.assertTrue(band)
        steps = r'''
 const shown=()=>[...document.querySelectorAll('[data-top-band]')].filter(band=>getComputedStyle(band).display!=='none');
 document.querySelector('[data-filter-row="producer"] [data-filter-value="staff:'+MORTY+'"]').click();
 check(shown().length===1 && shown()[0].textContent.includes('No top priority item'),'The producer starts with no top item.');
 refreshMarkup=FRESH_PAGE;
 form.elements.words.value='A held send';
 form.elements.words.dispatchEvent(new Event('input',{bubbles:true}));
 const tell=submit('tell'),finishTell=finishPost,studio=document.querySelector('[data-list]');
 const top=form.querySelector('[value="top"]');
 check(top && !top.disabled,'Make top priority stays usable while the send of its card is held.');
 top.click();
 check(shown().length===1 && shown()[0].textContent.includes('#1 First item'),'The band changes before the reply.');
 check(row.querySelector('.list-top-mark') && top.value==='clear-top' && top.disabled,
  'The flag and the disabled Clear button appear before the reply.');
 const request=requests.at(-1);
 check(requests.length===2 && request.get('action')==='top','The press posts the top action at once.');
 check(request.get('request')!==tell.id && request.get('words')==='','The press uses a new request and does not send the held words.');
 if(requests.length!==2) throw new Error('The priority request did not start.');
 top.click();
 check(requests.length===2,'A second click cannot post while the priority save is pending.');
 const preview=shown()[0];
 finishPost({state:'saved',top_band_html:BAND});
 for(let tries=0;tries<200 && preview.isConnected;tries++) await flush();
 check(!preview.isConnected,'The reply confirms the band.');
 check(shown().length===1 && shown()[0].textContent.includes('#1 First item'),'The band shows the new top item at once.');
 check(pageReads===0 && studio.isConnected,'The band changes with no page refresh.');
 check(top.value==='clear-top' && top.disabled,'Clear waits for a signed form.');
 check(form.elements.words.value==='A held send','The priority save keeps the words for the held send.');
 finishTell({state:'sent'});
 for(let tries=0;tries<200 && studio.isConnected;tries++) await flush();
 check(!studio.isConnected && pageReads===1,'Studio refreshes when the held send ends.');
 check(document.querySelector('[data-number="1"] .list-top-mark'),'The refresh marks item 1 as top priority.');
'''.replace('MORTY', json.dumps(MORTY.id)).replace('BAND', json.dumps(band).replace('</', '<\\/'))
        steps = steps.replace('FRESH_PAGE', json.dumps(fresh).replace('</', '<\\/'))
        self.browser_action_sequence(steps, reduced_motion=True, add_item=False, markup=initial)

    @unittest.skipUnless(shutil.which("google-chrome"), "Chrome is required for browser checks")
    def test_linked_change_repeated_feedback_sends_once_per_fresh_card(self) -> None:
        with self.studio_linked_changes_fixture() as (item, page, status, deliveries):
            key = 'sdlc/C1'
            words = 'Make the window label clearer.'
            browser = list_page.change_card_browser(status.root)
            assert browser is not None

            for _ in range(3):
                change = review_page.read_linked_changes(status.root, {key}, staff.snapshot(), zone=user_zone())[key]
                target = review_actions.read_linked_change_target(f'{MORTY.id}/{item.id}', change)
                card = review_page.linked_change_fields(change, target, browser)
                fields = {name: [value] for name, value in {**card, 'outcome': 'feedback', 'feedback': words}.items()}
                result = review_page.submit_linked_change(status.root, browser, fields, status)
                self.assertEqual(result.answer, 'feedback sent')
                delivery = result.delivery
                assert isinstance(delivery, (change_page.MessageDelivery, change_page.NoMessageDelivery))
                _ = change_page.deliver_with_outcome(delivery, status)

                retry = review_page.submit_linked_change(status.root, browser, fields, status)
                self.assertEqual(retry.answer, 'feedback sent')
                self.assertIsInstance(retry.delivery, change_page.NoMessageDelivery)

            self.assertEqual(len(deliveries), 3)
            self.assertEqual(len({delivery.attempt for delivery in deliveries}), 3)
            self.assertEqual([delivery.recipients for delivery in deliveries], [(OTHER.id, MORTY.id)] * 3)
            self.assertTrue(all(words in delivery.message for delivery in deliveries))
            row = change_page.answer_row(replace(page, rows=('C1',)), 'C1')
            self.assertEqual([event.words for event in review_events.decode(row['Review log'])],
                             ['feedback: ' + words] * 3)

    @unittest.skipUnless(shutil.which("google-chrome"), "Chrome is required for browser checks")
    def test_tell_saves_a_picture_without_words(self) -> None:
        item = self.add("Check this picture", number=1)
        with (patch.object(change_page, "send_to_staff", return_value=change_page.DeliveryConfirmed()),
              self.studio_review_server() as origin):
            self.open_studio_review_fixture(origin)
            self.studio_review_check(r"""
 const detail=await openRow(row(1));
 const form=detail.querySelector('[data-feedback-form]'),words=form.elements.words;
 const tell=form.querySelector('[value=tell]'),ask=form.querySelector('[value=question]');
 const paste=file=>{
  const clipboardData=new DataTransfer();
  clipboardData.items.add(file);
  words.dispatchEvent(new ClipboardEvent('paste',{clipboardData,bubbles:true,cancelable:true}));
 };
 const picture=new File([Uint8Array.from(atob('PNG_DATA'),c=>c.charCodeAt(0))],'gate.png',{type:'image/png'});
 paste(new File([],'empty.png',{type:'image/png'}));
 check(tell.disabled && ask.disabled && !words.value,'An empty picture cannot enable Tell or Ask.');
 form.querySelector('[data-upload=failed] button').click();
 paste(picture);
 check(!tell.disabled && !ask.disabled && !words.textLength,'A picture enables Tell and Ask without visible text.');
 form.querySelector('[data-upload=pending] button').click();
 check(tell.disabled && ask.disabled && !words.value,'Delete disables both buttons.');
 paste(picture);
 const original=window.fetch,uploads=[],sends=[];
 const stored=Promise.withResolvers();
 window.fetch=async(path,options)=>{
  const fields=new URLSearchParams(options?.body);
  if(fields.get('action')==='tell'){
   const headers=new Headers(options.headers);
   sends.push(headers.get('X-Undo-Request'));
   check(fields.get('words')==='Image:' && headers.get('X-Save-Pictures')==='1','Tell declares the picture.');
  }
  const response=await original(path,options);
  if(String(path).startsWith('/console/save-picture?')){
   uploads.push(new URL(path,location.href).searchParams);
   stored.resolve(await response.clone().json());
  }
  return response;
 };
 tell.click();
 const result=await Promise.race([stored.promise,new Promise((_,reject)=>
  setTimeout(()=>reject(new Error('Tell did not store the picture.')),8000))]);
 check(result.result==='stored' && sends.length===1 && uploads.length===1 &&
  uploads[0].get('hold')===sends[0] && uploads[0].get('number')==='1' &&
  uploads[0].get('name')==='gate.png','The picture uses the Tell request once.');
 // The refresh after the save can install a new form.
 const box=()=>recordDetails(row(1)).querySelector('[data-feedback-form]').elements.words;
 await until(()=>!box().form.dataset.sending && !box().value,new Promise(done=>setTimeout(done,15000)).then(()=>
  'The delivered Tell keeps its words. '+JSON.stringify([box()===words,box().value,box().form.innerText])));
 check(!document.hasUnresolvedImagePaste(box()),'The delivered Tell clears the box and picture.');
""".replace("PNG_DATA", PNG))
        saved = the_list.feedback_requests(list_records.load(MORTY.id, item.id))
        self.assertEqual([entry.words for entry in saved.values() if entry.action == "tell"], ["Image:"])
        notice, = (entry.words for entry in saved.values() if entry.action == "action-words")
        self.assertEqual(Path(notice.split("Picture 1 (gate.png) ")[1]).read_bytes(), base64.b64decode(PNG))

    @unittest.skipUnless(shutil.which("google-chrome"), "Chrome is required for browser checks")
    def test_linked_change_thumb_sends_your_words(self) -> None:
        delivered = threading.Event()
        with self.studio_linked_changes_fixture(delivery_finished=delivered) as (_, _page, _status, deliveries):
            self.check_linked_verdict_upload("not works")
            self.assertTrue(delivered.wait(TEST_HANG_GUARD_SECS))
            fault, = deliveries
            self.assertIn('The window closes too soon.', fault.message)
            self.assertEqual(fault.recipients, (OTHER.id, MORTY.id))

    @unittest.skipUnless(shutil.which("google-chrome"), "Chrome is required for browser checks")
    def test_linked_change_quick_works_sends_the_review_image_after_the_verdict(self) -> None:
        with self.studio_linked_changes_fixture():
            self.check_linked_verdict_upload("works")

    def check_linked_verdict_upload(self, verdict: str) -> None:
        self.check_studio_linked_changes("const verdict=" + json.dumps(verdict) + ";" + r"""
 await openRow(row(1));
 await openChange(1);
 const words=verdict==='works' ? change(1).querySelector('[data-review-form]').elements.feedback
  : recordDetails(row(1)).querySelector('[data-feedback-form]').elements.words;
 words.value='The window closes too soon.';
 words.dispatchEvent(new Event('input',{bubbles:true}));
 const original=window.fetch,feedback=[],pictures=[];
 const uploaded=Promise.withResolvers();
 window.fetch=async(url,options)=>{
  if(String(url).startsWith('/console/save-picture?')){
   pictures.push(new TextDecoder().decode(options.body));
   uploaded.resolve();
   return Response.json({result:'stored'});
  }
  const fields=new URLSearchParams(options?.body);
  if(fields.get('outcome')===verdict){
   feedback.push(fields.get('feedback'));
   check(new Headers(options.headers).get('X-Save-Pictures')==='1','The verdict declares one picture.');
  }
  return original(url,options);
 };
 const clipboard=new DataTransfer();
 clipboard.items.add(new File(['picture'],'screen.png',{type:'image/png'}));
 words.dispatchEvent(new ClipboardEvent('paste',{clipboardData:clipboard,bubbles:true,cancelable:true}));
 await ready(()=>words.nextElementSibling.querySelector('[data-upload]'),'the local preview');
 check(!pictures.length,'Paste keeps the picture in the box.');
 thumb(1,verdict).click();
 check(!pictures.length && thumb(1,verdict).getAttribute('aria-pressed')==='true',
  'The verdict appears before the picture upload.');
 await ready(()=>thumb(1,verdict).getAttribute('aria-pressed')==='true',verdict);
 await uploaded.promise;
 check(feedback.length===1 && feedback[0]==='The window closes too soon.' &&
  pictures.length===1 && pictures[0]==='picture','The verdict sends the words and then one picture.');
""")

    @unittest.skipUnless(shutil.which("google-chrome"), "Chrome is required for browser checks")
    def test_browser_mark_read_receipt_clears_the_unknown_save_line(self) -> None:
        self.file_answered_studio_question()
        with (self.studio_review_server() as origin,
              patch.object(change_page, "send_to_staff", return_value=change_page.DeliveryConfirmed())):
            self.open_studio_review_fixture(origin)
            self.studio_review_check(r"""
 const item=row(1),toggle=item.querySelector('.list-toggle');
 toggle.click();await until(()=>recordDetails(item)?.querySelector('[data-question-read]'));
 const form=recordDetails(item).querySelector('[data-question-read]');
 const words=form.elements.words,status=form.querySelector('[data-send-status]');
 const realFetch=window.fetch.bind(window);
 let release,receipt;
 const reportReady=new Promise(resolve=>{
  window.fetch=(url,options)=>{
   if(url===reviewSaveFailurePath) return new Promise(done=>{
    release=()=>done(realFetch(url,options).then(async response=>{
     receipt=await response.clone().json();return response;
    }));
    resolve();
   });
   if(url===location.pathname && options?.method==='POST' && new URLSearchParams(options.body).get('action')==='read')
    return realFetch(url,options).then(()=>Response.json({state:'read'}));
   return realFetch(url,options);
  };
 });
 words.value='I will use that width.';words.dispatchEvent(new Event('input',{bubbles:true}));
 form.querySelector('[value="read"]').click();
 await reportReady;await paint();
 check(status.hidden && !status.textContent && words.value==='I will use that width.','Keep the draft without an error during the report.');
 if(recordIsOpen(item)) toggle.click();
 const line=()=>document.querySelector('[data-hidden-action-status]');
 await paint();
 check(line().hidden && !line().textContent,'Keep the line hidden after the card closes.');
 release();
 await until(()=>!row(1) || row(1).dataset.state==='Closed');
 check(receipt?.outcome==='saved' && receipt.words_saved===true,'The List receipt confirms the save.');
 check(line().hidden && !line().textContent,'Clear the line after the receipt confirms the save.');
""")

    @unittest.skipUnless(shutil.which("google-chrome"), "Chrome is required for browser checks")
    def test_browser_mark_read_receipt_updates_the_reopened_linked_item(self) -> None:
        self.file_answered_studio_question()
        source = self.add("Read the linked question", number=2)
        _ = the_list.update(MORTY.id, source.id, {"related_to": (1,)}, source="morty")
        with (self.studio_review_server() as origin,
              patch.object(change_page, "send_to_staff", return_value=change_page.DeliveryConfirmed())):
            self.open_studio_review_fixture(origin)
            self.studio_review_check(r"""
 const detail=await openRow(row(2));
 const link=detail.querySelector('[data-list-linked-card]');
 link.click();
 const form=()=>dialog.querySelector('[data-list-linked-overlay] [data-question-read]');
 await until(form);
 const status=()=>form().querySelector('[data-send-status]');
 const original=form(),words='I will use that width.';
 const realFetch=window.fetch.bind(window);
 let release,receipt;
 const reportReady=new Promise(resolve=>{
  window.fetch=(url,options)=>{
   if(url===reviewSaveFailurePath) return new Promise(done=>{
    release=async()=>{
     const response=await realFetch(url,options);
     receipt=await response.clone().json();
     done(response);
    };
    resolve();
   });
   if(url===location.pathname && options?.method==='POST' && new URLSearchParams(options.body).get('action')==='read')
    return realFetch(url,options).then(()=>Response.json({state:'read'}));
   return realFetch(url,options);
  };
 });
 original.elements.words.value=words;
 original.elements.words.dispatchEvent(new Event('input',{bubbles:true}));
 original.querySelector('[value="read"]').click();
 await reportReady;await paint();
 close();link.click();
 await until(form);
 const reopened=form();
 check(dialog.open && reopened!==original && !original.isConnected,'Open a new dialog for the same item.');
 check(status().hidden && !status().textContent && reopened.elements.words.value===words,
  'The reopened dialog keeps the draft without an error.');
 await release();await paint();
 check(receipt?.outcome==='saved' && receipt.words_saved===true,'The List receipt confirms the save.');
 check(dialog.open && form()===reopened && status().hidden && !status().textContent,
  'Clear the unknown outcome in the reopened dialog.');
 check(reopened.elements.words.value==='','Clear the saved words in the reopened dialog.');
""")

    @unittest.skipUnless(shutil.which("google-chrome"), "Chrome is required for browser checks")
    def test_browser_older_mark_read_receipt_keeps_a_newer_pending_or_refused_request(self) -> None:
        self.check_overlapping_mark_reads(r"""
 const first=await linked();
 unknown(await send(first,'First words.'));
 await checkReports(1);
 close();
 const second=await linked(),reply=await send(second,'Second words.');
 check(second.dataset.sending && status(second).hidden,'The newer request is pending.');
 missing(reports[0].reply);
 await paint();
 check(second.dataset.sending && status(second).hidden,'The older Bug does not change the pending request.');
 reply(Response.json({reason:'The second save was refused.'},{status:409}));
 await until(()=>!second.dataset.sending);
 check(status(second).textContent==='The second save was refused. Your words were not sent.',
  'The newer refusal stays visible.');
 check(second.elements.words.value==='Second words.','The newer refusal keeps its words.');
 close();
 const third=await linked();
 check(status(third).hidden && third.elements.words.value==='Second words.','A second close keeps the words and retires the old report.');
 unknown(await send(third,'Third words.'));
 await checkReports(2);
 close();
 const fourth=await linked(),refuse=await send(fourth,'Fourth words.');
 refuse(Response.json({reason:'The fourth save was refused.'},{status:409}));
 await until(()=>!fourth.dataset.sending);
 reports[1].reply(Response.json({outcome:'saved',words_saved:true}));
 await paint();
 check(status(fourth).textContent==='The fourth save was refused. Your words were not sent.',
  'The older save receipt leaves the newer refusal visible.');
""")

    @unittest.skipUnless(shutil.which("google-chrome"), "Chrome is required for browser checks")
    def test_browser_older_mark_read_receipt_keeps_newer_undo_and_edited_words(self) -> None:
        self.check_overlapping_mark_reads(r"""
 const first=await linked();
 unknown(await send(first,'First words.'));
 await checkReports(1);
 close();
 const reopened=await linked();
 edit(reopened,'Edited without sending.');
 reports[0].reply(Response.json({outcome:'saved',words_saved:true}));
 await paint();
 check(status(reopened).hidden && reopened.elements.words.value==='Edited without sending.',
  'A matching receipt clears the old line and keeps edited words.');
 unknown(await send(reopened,'Another attempt.'));
 await checkReports(2);
 close();
 const newer=await linked(),reply=await send(newer,'Undo these words.');
 reply(Response.json({hold_state:reviewHeldUndone},{status:404}));
 await paint();
 const undone=status(newer).textContent;
 check(undone==='Undone. Edit and send again.','Show Undo for the newer request.');
 reports[1].reply(Response.json({outcome:'saved',words_saved:true}));
 await paint();
 check(status(newer).textContent===undone,'The old receipt keeps the Undo message.');
 check(newer.elements.words.value==='Undo these words.','The old receipt keeps the Undo draft.');
""")

    @unittest.skipUnless(shutil.which("google-chrome"), "Chrome is required for browser checks")
    def test_browser_studio_answer_alerts_the_team_without_a_delivery_line(self) -> None:
        _ = staff.move_duty(staff.Duty.UNROUTED_ALERTS, OWNER.id)
        item = self.studio_team_question()
        alerted = threading.Event()

        def send(recipient: staff.StaffId, _sender: str, _message: str, *, key: str, **_options: str) -> None:
            self.assertTrue(key.startswith("review:"))
            if recipient == DWIGHT.id:
                raise RuntimeError("The owner is offline.")
            alerted.set()

        with (patch.object(change_page, "send_to_staff", side_effect=send),
              self.studio_review_server() as origin):
            self.open_studio_review_fixture(origin, "#show=question")
            self.studio_review_check(r"""
 const item=row(1);
 item.querySelector('.list-toggle').click();
 const form=()=>recordDetails(item).querySelector('[data-studio-question-card] [data-review-form]');
 await until(form);
 form().elements.feedback.value='Use the wide layout.';
 form().elements.feedback.dispatchEvent(new Event('input',{bubbles:true}));
 form().querySelector('[value="answer"]').click();
 await until(()=>!recordIsOpen(item));
 const status=document.querySelector('[data-hidden-action-status]');
 check(status.hidden,'The closed row shows no delivery failure.');
""")
            self.assertTrue(alerted.wait(TEST_HANG_GUARD_SECS))
        saved = list_records.load(MORTY.id, item.id)
        self.assertEqual(saved.state, list_records.ItemState.CLOSED)

    @unittest.skipUnless(shutil.which("google-chrome"), "Chrome is required for browser checks")
    def test_browser_studio_answer_keeps_pending_delivery_for_recovery(self) -> None:
        item = self.studio_team_question()
        _ = write_config_fixture(conf.path("review_links"), "undo_seconds=1\n")
        pending = threading.Event()
        keys: list[str] = []

        def send_pending(_recipient: staff.StaffId, _sender: str, _message: str, *, key: str, **_options: str) -> change_page.DeliveryOutcome:
            keys.append(key)
            pending.set()
            return change_page.DeliveryUnconfirmed()

        with (patch.object(change_page, "send_to_staff", side_effect=send_pending),
              patch.object(change_page, "review_alert_showrunners", return_value=()),
              self.studio_review_server() as origin):
            self.open_studio_review_fixture(origin, "#show=question")
            self.studio_review_check(r"""
 const item=row(1);
 item.querySelector('.list-toggle').click();
 const readForm=()=>recordDetails(item).querySelector('[data-studio-question-card] [data-review-form]');
 await until(readForm);
 const answer=readForm();
 answer.elements.feedback.value='Use the wide layout.';
 answer.elements.feedback.dispatchEvent(new Event('input',{bubbles:true}));
 answer.querySelector('[value="answer"]').click();
 const undo=()=>document.querySelector('[data-send-undo] button');
 await until(undo);
 check(undo().textContent==='Undo' && undo().previousElementSibling.textContent==='Saving.',
  'A held answer shows Saving and Undo.');
 await until(()=>!recordIsOpen(item));
 const status=document.querySelector('[data-hidden-action-status]');
 check(status.hidden,'The closed row shows no pending delivery line.');
""")
            self.assertTrue(pending.wait(TEST_HANG_GUARD_SECS))
        saved = list_records.load(MORTY.id, item.id)
        exchange, = the_list.displayed_exchanges(saved)
        assert isinstance(exchange.answer, list_exchange.ExchangeAnswer)
        self.assertEqual(exchange.answer.text, "Use the wide layout.")
        self.assertEqual(len(set(keys)), 1)
        status = change_page.DeliveryStatus(self.root / "reviews")
        with patch.object(change_page, "send_to_staff", return_value=change_page.DeliveryConfirmed(True)) as recover:
            list_page.recover_pending(status.root)
            list_page.recover_pending(status.root)
        recover.assert_called_once()
        self.assertEqual(cast(str, recover.call_args.kwargs["key"]), keys[0])

    @unittest.skipUnless(shutil.which("google-chrome"), "Chrome is required for browser checks")
    def test_browser_overlay_hides_delivery_failure_after_form_reload(self) -> None:
        _ = staff.move_duty(staff.Duty.UNROUTED_ALERTS, OWNER.id)
        item = self.studio_team_question()
        source = self.add("Read the linked question", number=2)
        _ = the_list.update(MORTY.id, source.id, {"related_to": (item.number,)}, source="morty")
        alerted = threading.Event()

        def send(recipient: staff.StaffId, _sender: str, _message: str, *, key: str, **_options: str) -> None:
            self.assertTrue(key.startswith("review:"))
            if recipient == DWIGHT.id:
                raise RuntimeError("The owner is offline.")
            alerted.set()

        with (patch.object(change_page, "send_question", return_value=question_outcome("refused", "The owner is offline.")) as question,
              patch.object(change_page, "send_to_staff", side_effect=send),
              self.studio_review_server() as origin):
            self.open_studio_review_fixture(origin)
            self.studio_review_check(r"""
 const detail=await openRow(row(2));
 detail.querySelector('[data-list-linked-card]').click();
 const overlay=()=>dialog.querySelector('[data-list-linked-overlay] [data-list-item]');
 const form=()=>overlay() && recordDetails(overlay())?.querySelector('[data-studio-question-card] [data-review-form]');
 await until(form);
 const original=form(),words=original.elements.feedback;
 words.value='Does this layout fit on a phone?';words.dispatchEvent(new Event('input'));
 original.querySelector('[value="question"]').click();
 await until(()=>!dialog.open);
 await openRow(row(2));
 recordDetails(row(2)).querySelector('[data-list-linked-card]').click();
 await until(()=>form() && form()!==original);
 const status=form().querySelector('[data-send-status]');
 check(dialog.open && status.hidden,'The new form shows no delivery failure.');
 close();
 check(!dialog.open,'Close dismisses the overlay.');
""")
            self.assertTrue(alerted.wait(TEST_HANG_GUARD_SECS))
            question.assert_called_once()
            self.assertEqual(question.call_args.args[0], DWIGHT.id)

    @unittest.skipUnless(shutil.which("google-chrome"), "Chrome is required for browser checks")
    def test_browser_review_mark_read_closes_the_window_and_keeps_the_send(self) -> None:
        undo_seconds = 8
        _ = write_config_fixture(conf.path("review_links"), f"undo_seconds={undo_seconds}\n")
        reviews: list[investigation.Investigation] = []
        for number in (1, 2):
            review = investigation.write_record(OWNER.id, f"Find the cause {number}", "Read the failed check.",
                                         waiting_why="Work continues.")
            item = self.add(f"Read linked answer {number}", number=number)
            key = review_items.investigation_record_key(review)
            _ = the_list.link(MORTY.id, item.id, (key,), source="morty")
            with patch.object(answer_sources, "file_saved_investigation"):
                reviews.append(investigation.answer(review.owner, review.id, "The timeout was too short."))

        browser = self.chrome()
        session = browser.session
        words = "Keep this feedback when the Review window closes."
        dialog = 'document.querySelector("[data-list-review-dialog]")'

        def evaluate(expression: str) -> object:
            response = browser.command("Runtime.evaluate",
                {"expression": expression, "awaitPromise": True, "returnByValue": True}, session)
            self.assertNotIn("exceptionDetails", response, response)
            return cast(dict[str, object], response["result"]).get("value")

        def click(element: str) -> None:
            point = evaluate(f"""(() => {{
 const target={element};
 if(!target || target.disabled) throw new Error("The click target is unavailable.");
 target.scrollIntoView({{block:"nearest",inline:"nearest",behavior:"instant"}});
 const box=target.getBoundingClientRect(),frame=target.ownerDocument.defaultView.frameElement;
 const x=box.left+box.width/2,y=box.top+box.height/2;
 if(!target.contains(target.ownerDocument.elementFromPoint(x,y))) throw new Error("The click target is covered.");
 const outer=frame?.getBoundingClientRect();
 return {{x:x+(outer?.left ?? 0)+(frame?.clientLeft ?? 0),y:y+(outer?.top ?? 0)+(frame?.clientTop ?? 0)}};
}})()""")
            self.assertIsInstance(point, dict)
            fields = {**cast(dict[str, object], point), "button": "left", "clickCount": 1}
            for event in ("mousePressed", "mouseReleased"):
                _ = browser.command("Input.dispatchMouseEvent", {**fields, "type": event}, session)

        with (patch.object(change_page, "send_to_staff", return_value=change_page.DeliveryConfirmed()) as send,
              self.studio_review_server() as origin):
            for number, review in enumerate(reviews, 1):
                reload_during_undo = number == 2
                with self.subTest(reload_during_undo=reload_during_undo):
                    row = f"""document.querySelector('[data-list-item][data-number="{number}"]')"""
                    send.reset_mock()
                    self.open_studio_review_fixture(origin)
                    self.studio_review_check(r"""
 const item=row(ITEM_NUMBER);
 await openRow(item);
 const summary=()=>item.querySelector('[data-list-review-summary]');
 await until(()=>summary()?.textContent==='1 review for you' && summary().querySelector('a[data-list-review-card]'));
 await paint();
""".replace("ITEM_NUMBER", str(number)))
                    link = f"{row}.querySelector('[data-list-review-summary] a[data-list-review-card]')"
                    opened = False
                    # A slow host can drop the first click, so try it again and name the page state.
                    for _attempt in range(3):
                        click(link)
                        opened = evaluate(f"""new Promise(resolve=>{{
 const end=Date.now()+5000;
 (function wait(){{
  if({dialog}.open && {dialog}.querySelector('iframe')) return resolve(true);
  if(Date.now()>end) return resolve(false);
  setTimeout(wait,25);
 }})();
}})""") is True
                        if opened:
                            break
                        lost = evaluate(f"""(() => {{
 const target={link},box=target?.getBoundingClientRect();
 const hit=box && document.elementFromPoint(box.left+box.width/2,box.top+box.height/2);
 return JSON.stringify({{ready:document.readyState,open:{dialog}.open,frames:{dialog}.querySelectorAll('iframe').length,
  hit:hit?.outerHTML.slice(0,160),undo:document.querySelector('[data-send-undo]:not([hidden])')?.textContent}});
}})()""")
                        print(f"Review link click lost: {lost}", file=sys.stderr)
                    self.assertTrue(opened, "The Review link did not open the card after three clicks.")
                    self.studio_review_check(r"""
 const form=()=>dialog.querySelector('iframe')?.contentDocument?.querySelector('[data-review-form]');
 // A slow host can add the frame after the click returns.
 for(let wait=0;!form()&&wait<400;wait++) await new Promise(resolve=>setTimeout(resolve,25));
 const frame=dialog.querySelector('iframe');
 if(!frame) throw new Error('The click did not open a Review iframe.');
 if(!form()) await new Promise(resolve=>frame.addEventListener('load',resolve,{once:true}));
 check(dialog.open && form()?.querySelector('button[value="read"]'),'The card opens with Mark read.');
 const win=frame.contentWindow,request=win.fetch.bind(win),held=Promise.withResolvers();
 window.reviewCloseHold=held.promise;
 win.fetch=async(url,options)=>{
  const response=await request(url,options);
  if(response.headers.get('X-Send-Hold')==='held') held.resolve(await response.clone().json());
  return response;
 };
 const words=form().elements.feedback;
 words.value=FEEDBACK_WORDS;words.dispatchEvent(new win.Event('input',{bubbles:true}));
""".replace("FEEDBACK_WORDS", json.dumps(words)))
                    started = time.monotonic()
                    click(f"""{dialog}.querySelector('iframe').contentDocument.querySelector('button[value="read"]')""")
                    held = evaluate("window.reviewCloseHold")
                    self.assertIsInstance(held, dict)
                    hold = cast(dict[str, object], held)
                    self.assertEqual(hold["seconds"], undo_seconds)
                    self.studio_review_check("""
 const undo=()=>document.querySelector('[data-send-undo]:not([hidden]) button');
 await until(undo);
 check(!dialog.open && undo().getClientRects().length>0,'Mark read closes the window while Undo is visible.');
""")

                    self.assertIs(investigation.load(review.owner, review.id).state, investigation.InvestigationState.ANSWER_READY)
                    if reload_during_undo:
                        browser.loaded.clear()
                        _ = browser.command("Page.reload", {}, session)
                        deadline = time.monotonic() + 20
                        while not browser.loaded:
                            _ = browser.read(deadline)
                        self.assertEqual(evaluate("performance.getEntriesByType('navigation')[0].type"), "reload")

                    result_url = json.dumps(f"{send_hold.HOLD_PATH}/{hold['hold']}")
                    # The server answers 202 while the send waits; the page reads again, so the test does too.
                    result = evaluate(f"""(async()=>{{
 const end=Date.now()+60000;
 for(;;){{
  const response=await fetch({result_url}, {{cache:"no-store"}});
  const answer={{status:response.status,result:await response.json()}};
  if(answer.status!==202 || Date.now()>end) return answer;
 }}
}})()""")
                    self.assertIsInstance(result, dict)
                    saved = cast(dict[str, object], result)
                    # The page can confirm the result before this read.
                    reply = cast(dict[str, object], saved["result"])
                    if reply.get("hold_state") == "confirmed":
                        self.assertEqual(saved["status"], 404, saved)
                        reply = cast(dict[str, object], reply["reply"])
                    else:
                        self.assertEqual(saved["status"], 200, saved)
                    self.assertIs(reply["words_saved"], True, saved)

                    if reload_during_undo:
                        self.open_studio_review_fixture(origin)
                    else:
                        self.assertGreaterEqual(time.monotonic() - started, undo_seconds)
                    self.studio_review_check(r"""
 const summary=()=>row(ITEM_NUMBER)?.querySelector('[data-list-review-summary]');
 await until(()=>summary()?.textContent.includes('Reviews done'));
 check(!dialog.open && !row(ITEM_NUMBER).hidden,'The Studio shows the result with the Review window closed.');
""".replace("ITEM_NUMBER", str(number)))
                    saved_review = investigation.load(review.owner, review.id)
                    self.assertIs(saved_review.state, investigation.InvestigationState.READ)
                    self.assertEqual([entry.words for entry in saved_review.log if entry.words.startswith("Marked read")],
                                     [f"Marked read: {words}"])
                    send.assert_called_once()

    @unittest.skipUnless(shutil.which("google-chrome"), "Chrome is required for this browser test")
    def test_waiting_item_shows_park_actions_and_uses_answering_after_delivery(self) -> None:
        root = self.root / "reviews"
        status = change_page.DeliveryStatus(root)
        item = self.add("Wait for an answer during delivery", number=1)
        source = review_items.ChangeSource(self.root / "changes.md", {"#": "C1"},
            change_routing.ChangeAssignment(change_routing.ShowrunnerOwnChange(OWNER.id, OWNER.name), self.root / "sdlc.md"),
            delivery_state.DeliverySlots(delivery_state.NoDelivery(), delivery_state.NoDelivery()))
        review = review_items.ReviewItem("sdlc/C1", "C1", review_items.ReviewType.CHANGE,
            OWNER.id, OWNER.id, "Read the change", review_items.ReviewState.OPEN,
            review_items.ReviewTimes(NOW, NOW), (), (), source)
        _ = the_list.link(MORTY.id, item.id, (review.key,), source="morty")
        with patch.object(change_page, "send_question", return_value=question_outcome()):
            delivery = list_page.submit(root, urlencode(self.fields(item, "question", words="What changed?")), status)
            list_page.deliver(delivery)
        parking = list_records.ParkUntilDelivered.DELIVERED
        _ = the_list.park(MORTY.id, item.id, parking, source="morty")
        with patch.object(review_page, "read_requested_list_reviews", return_value=[review]):
            before = self.render_card_fixture(root, include_counts=False, status=status).decode()
            pending = list_page.saved_action_state(MORTY.id, item.id, status=status).get("waiting_details_html", "")
            self.assertIn("Parked until delivered", pending)
            self.assertIn('value="unpark"', pending)
            self.assertNotIn(' hidden>Unpark', pending)
            self.assertIn('data-list-review-card="" aria-haspopup="dialog">C1</a>', pending)
            _ = the_list.update(MORTY.id, item.id, {"state": list_records.ItemState.DELIVERED}, source="morty")
            after = self.render_card_fixture(root, include_counts=False, status=status).decode()
            self.assertRegex(after, r'data-filter-value="answering"[^>]*data-filter-count="1"')
        setup = ("<script>" + DELIVERED_SEEN_FETCH_STUB
                 + "window.fetch=withDeliveredSeenResponse(()=>Promise.reject(new Error('Fixture does not send requests')));"
                 + "</script>")
        self.browser_actions(before, setup, r"""<script>
const failures=[];
const row=document.querySelector('[data-number="1"]');
document.getElementById('filter-show-parked').click();
row.querySelector('.list-toggle').click();
const unpark=recordDetails(row).querySelector('[value="unpark"]');
if(row.hidden || !unpark?.getClientRects().length) failures.push('The waiting row shows Unpark in Parked');
if(!recordDetails(row).querySelector('[data-list-review-card]')) failures.push('The waiting row shows its change link');
const result=document.createElement('p');result.id='probe-results';
result.textContent=JSON.stringify(failures);document.body.append(result);
</script>""", reduced_motion=True)
        self.browser_actions(after, setup, r"""<script>
const failures=[];
const row=document.querySelector('[data-number="1"]');
document.getElementById('filter-show-answering').click();
if(row.hidden || row.dataset.unread!=='true') failures.push('Answering shows the unread delivery');
row.querySelector('.list-toggle').click();
if(!recordDetails(row).querySelector('[value="read"]') || !recordDetails(row).querySelector('[data-list-review-card]'))
 failures.push('The waiting row shows Mark read and its change link');
const suggested=[...recordDetails(row).querySelectorAll('[data-feedback-form] [data-suggested]')];
if(suggested.length!==1 || suggested[0].value!=='read')
 failures.push('The unread delivery suggests Mark read.');
document.getElementById('filter-show-working').click();
if(!row.hidden) failures.push('Working excludes the unread delivery');
const result=document.createElement('p');result.id='probe-results';
result.textContent=JSON.stringify(failures);document.body.append(result);
</script>""", reduced_motion=True)

    def test_make_it_a_work_item_keeps_the_number_and_words_and_sets_the_kind(self) -> None:
        root = self.root / "reviews"
        answered = list_exchange.Exchange(
            list_exchange.Source.SCOPED_REPLY, "submission/question/chart", "followup:1",
            list_exchange.Direction.ANSWER_TO_NATE, "Why is the chart empty?", NOW, list_exchange.Nate.USER, OWNER.id,
            list_exchange.ExchangeAnswer("The chart skips compile jobs.", NOW, list_exchange.AnswerRead.UNREAD))
        with the_list.lock_exchange_source(answered.source_key) as source:
            _ = the_list.file_exchanges(source, (answered,), "Question: why is the chart empty",
                                        linked=the_list.NextNumber.AVAILABLE, owner=OWNER.id, members=staff.snapshot())
        question = next(entry.item for entry in the_list.display_list_records(include_closed=False)
                        if entry.item.title == "Question: why is the chart empty")
        self.assertEqual(question.state, list_records.ItemState.ANSWERED)
        markup = self.render_card_fixture(root, include_counts=False).decode()
        self.assertIn(f"Item {question.number} keeps its number and your words.", markup)
        self.assertEqual(re.findall(r'role="menuitem" name="action" value="([a-z-]+)"', markup),
                         ["work-item-bug", "work-item-enhancement", "work-item-investigation",
                          "work-item-proposal", "work-item-efficiency"])
        _, state = list_page.save_action(root, urlencode(self.fields(question, "work-item-investigation")),
                                         include_detail=True)
        assert state is not None
        work = list_records.load(MORTY.id, question.id)
        self.assertEqual((work.number, work.title, work.state, work.tags, work.question_kind, work.unread_since),
                         (question.number, "why is the chart empty", list_records.ItemState.WORKING,
                          (list_records.Tag("investigation"),), list_records.NoQuestionItem.ORDINARY, list_records.NoTimestamp.UNSET))
        self.assertEqual(work.filed_exchanges, question.filed_exchanges)
        self.assertEqual(state["item_state"], "Working")
        self.assertNotIn('<div class="work-item-menu"', self.render_card_fixture(root, include_counts=False).decode())
        with self.assertRaisesRegex(list_records.ListError, "Only a question item can become a work item."):
            _ = list_page.save_action(root, urlencode(self.fields(work, "work-item-bug")))
        self.assertEqual(the_list.work_item_title("Question: a slow page", the_list.WorkItemKind.BUG), "Bug: a slow page")
        self.assertEqual(the_list.work_item_title("a slow page", the_list.WorkItemKind.ENHANCEMENT),
                         "Enhancement: a slow page")

    def test_report_verdicts_use_a_signed_repair_and_send_to_both_recipients(self) -> None:
        root = self.root / "reviews"
        for kind in list_records.ReportKind:
            with self.subTest(kind=kind):
                native = investigation.write_record(OWNER.id, "Check the menu", "The menu hides half the choices.",
                                            waiting_why="sdlc checks the menu.")
                report = list_records.ListReport(kind, review_items.investigation_record_key(native), native.question)
                destination = the_list.file_report(MORTY.id, report, native.title, owner=OWNER.id, producer=DWIGHT.id,
                                                   unit="", source="nate")
                item = list_records.load(destination.keeper, f"L{destination.number}")
                self.assertEqual((item.state, item.state_entered), (list_records.ItemState.NEW, item.opened))
                with patch.object(the_list, "now", return_value=NOW + timedelta(minutes=1)):
                    working = the_list.update(MORTY.id, item.id, {"state": list_records.ItemState.WORKING}, source="dwight")
                self.assertEqual((working.state, working.state_entered),
                                 (list_records.ItemState.WORKING, NOW + timedelta(minutes=1)))
                with self.assertRaisesRegex(list_records.ListError, "Set --next-step"):
                    _ = the_list.update(MORTY.id, item.id, {"state": list_records.ItemState.DELIVERED}, source="dwight")
                instructions = "Open the menu and count the choices."
                with patch.object(the_list, "now", return_value=NOW + timedelta(minutes=2)):
                    repaired = the_list.update(MORTY.id, item.id, {"state": list_records.ItemState.DELIVERED,
                                                "next_step": instructions}, source="dwight")
                page = self.render_card_fixture(root, include_counts=False, query="show=needs-me").decode()
                self.assertIn(f'<strong>{native.title}</strong>', page)
                self.assertIn('<h3>How to try</h3>', page[:page.index('</main>')])
                self.assertIn(instructions, page[:page.index('</main>')])
                saved = list_page.saved_action_state(MORTY.id, item.id, include_detail=True)
                self.assertEqual(saved.get("next_step_html"), "—")
                self.assertEqual(saved.get("next_step_sort"), instructions.casefold())
                self.assertIn(f"<h3>How to try</h3><p>{instructions}</p>", saved.get("detail_html", ""))
                rendered_row = page.split(f'data-number="{item.number}"', 1)[1].split('</tbody>', 1)[0]
                self.assertIn('<td data-label="Next step">—</td>', rendered_row)
                form = rendered_row.split('data-feedback-form', 1)[1].split('</form>', 1)[0]
                suggested = [button.group() for button in re.finditer(
                    r'<button\b[^>]*\bdata-suggested\b[^>]*>[^<]*</button>', form)]
                self.assertEqual(len(suggested), 1)
                self.assertRegex(suggested[0], r'\bvalue="works"[^>]*>Works</button>$')
                self.assertIn('value="not works">Not fixed</button>', page)
                self.assertEqual(repaired.state_entered, NOW + timedelta(minutes=2))
                stale = self.fields(repaired, "works")
                with self.assertRaisesRegex(question_record.AnswerRefused, "List token"):
                    _ = list_page.submit(root, urlencode({**stale, "token": "wrong"}))
                revision = repaired.repair_revision
                _ = the_list.save_image_answer(MORTY.id, item.id, f"review:picture-{destination.number}",
                                               "The image shows the chooser.", image_id="000000000001", approved=True)
                after_image = list_records.load(MORTY.id, item.id)
                self.assertEqual((after_image.state, after_image.next_step, after_image.repair_revision),
                                 (list_records.ItemState.DELIVERED, instructions, revision))
                words = "The last two choices still disappear."
                rejected = self.fields(repaired, "not works", words=f"\x85 {words}\x1c\u3000")
                with patch.object(change_page, "send_to_staff") as send:
                    delivery = list_page.submit(root, urlencode(rejected))
                    self.assertEqual(list_records.load(MORTY.id, item.id).state, list_records.ItemState.WORKING)
                    self.assertEqual(list_records.load(MORTY.id, item.id).next_step, "")
                    send.assert_not_called()
                    list_page.deliver(delivery)
                    list_page.deliver(list_page.submit(root, urlencode(rejected)))
                    self.assertEqual({call.args[0] for call in send.call_args_list}, {OWNER.id, DWIGHT.id})
                    self.assertEqual([call.args[2] for call in send.call_args_list],
                                     [f"Studio: Not fixed for item {item.number}\n{words}"] * 2)

                panel = list_page.saved_action_state(MORTY.id, item.id, include_detail=True)
                self.assertIn(f"<p>Not fixed: {words}</p>", panel.get("detail_html", ""))
                self.assertEqual(panel.get("next_step_sort"), "dwight repairs it again")
                _ = the_list.update(MORTY.id, item.id, {"latest_status": "The producer found the cause.",
                                                     "next_step": "Check the menu code."}, source="dwight")
                panel = list_page.saved_action_state(MORTY.id, item.id, include_detail=True)
                self.assertIn("<p>The producer found the cause.</p>", panel.get("detail_html", ""))
                self.assertEqual(panel.get("next_step_html"), "<p>Check the menu code.</p>")
                self.assertNotIn("list-field-next_step", panel.get("detail_html", ""))

                with patch.object(the_list, "now", return_value=NOW + timedelta(minutes=3)):
                    repaired_again = the_list.update(MORTY.id, item.id, {"state": list_records.ItemState.DELIVERED,
                                                      "next_step": instructions}, source="dwight")
                with self.assertRaisesRegex(list_records.ListError, "The repair changed"):
                    _ = list_page.submit(root, urlencode(stale))
                with patch.object(the_list, "now", return_value=NOW + timedelta(minutes=4)):
                    _ = list_page.submit(root, urlencode(self.fields(repaired_again, "works")))
                delivered = list_records.load(MORTY.id, item.id)
                self.assertEqual((delivered.state, delivered.state_entered, delivered.closed, delivered.closing_words),
                                 (list_records.ItemState.CLOSED, NOW + timedelta(minutes=4), NOW + timedelta(minutes=4),
                                  the_list.WORKS_CLOSING_WORDS))
                self.assertEqual(delivered.next_step, the_list.NOTHING_OPEN)
                live = shown_time(NOW + timedelta(minutes=3), labeled=True)
                pressed = shown_time(NOW + timedelta(minutes=4), labeled=True)
                self.assertEqual(delivered.latest_status, f"Done.\nHow: {instructions}\nWhen: Live since {live}.\n"
                                 + f"Proof: nate pressed Works on {pressed}.")
                self.assertEqual(delivered.log[-1].what, list_records.FieldChange("Closed", {
                    "closing_words": the_list.WORKS_CLOSING_WORDS, "latest_status": delivered.latest_status,
                    "next_step": the_list.NOTHING_OPEN}))
                panel = list_page.saved_action_state(MORTY.id, item.id, include_detail=True)
                self.assertEqual(panel.get("next_step_html"), "—")
                self.assertIn("<h3>Next step</h3><p>Nothing is open.</p>", panel.get("detail_html", ""))
                detail = panel.get("detail_html", "")
                self.assertIn('<section class="list-done" data-list-done>'
                              + '<p class="list-done-mark"><span>✓ Done</span></p>'
                              + f'<p><span>How</span><span>{instructions}</span></p>', detail)
                self.assertIn(f'<p><span>Proof</span><span>nate pressed Works on {pressed}.</span></p>', detail)
                self.assertNotIn('class="list-field-latest_status"', detail)
                done_page = self.render_card_fixture(root, include_counts=False, query="show=needs-me").decode()
                # Works closes the item, so the open List has no row for it.
                self.assertIsNone(re.search(r'<tbody data-list-item [^>]+data-number="'+str(destination.number)+r'"[^>]*>',
                                            done_page))

    def test_repair_alerts_only_the_failed_producer_when_the_owner_is_held(self) -> None:
        self.check_failed_producer(OSError("The producer is unavailable."))

    def test_exhausted_relay_records_one_stop_with_a_held_owner(self) -> None:
        from scripts.message.send import RELAY_FAILED

        self.check_failed_producer(change_page.FinalSendFailure(RELAY_FAILED))

    def check_failed_producer(self, failure: Exception) -> None:
        from scripts.review_links import delivery_stops

        item = self.file_repaired_report("Check the menu")
        fields = self.fields(item, "not works", words="The menu still hides choices.")
        delivery = list_page.submit(self.root / "reviews", urlencode(fields))

        def send(recipient: staff.StaffId, *_args: str, **_options: str) -> change_page.DeliveryOutcome:
            if recipient == DWIGHT.id:
                raise failure
            return change_page.DeliveryUnconfirmed(held=True)

        with (patch.object(change_page, "send_to_staff", side_effect=send) as sender,
              patch.object(delivery_stops, "record") as stop,
              patch.object(list_page, "alert_showrunners", return_value=(OTHER,)),
              patch.object(change_page, "alert_delivery_failures", return_value=True) as alert):
            outcome = list_page.deliver_with_outcome(delivery)
        self.assertCountEqual([attempt.args[0] for attempt in sender.call_args_list], [DWIGHT.id, OWNER.id])
        stop.assert_called_once_with(1, mock.ANY, 1)
        alert.assert_called_once()
        self.assertEqual(alert.call_args.args[0], [change_page.DeliveryFailure(DWIGHT.id, str(failure))])
        self.assertIsInstance(outcome, change_page.FailedDelivery)

    def test_owner_move_message_replaces_the_waiting_entry_after_failure_and_retry(self) -> None:
        root = self.root / "reviews"
        list_settings.write_model(list_records.folder(MORTY.id), list_settings.Model.NEW)
        item = self.add("Plan the work", item_type=list_records.ItemType.ENHANCEMENT)
        plan = the_list.make_plan(MORTY.id, item.id, (), "owner-move-plan-624d3f7d", made_by=list_records.OWNER_MOVE_SOURCE)
        words = f"The owner move changed List {item.id[1:]} to a Plan. You no longer own this item."
        names = staff_names.StaffNames(staff.StaffSnapshot((MORTY, replace(OWNER, name="workqueue"))))
        unread = the_list.unread_update(plan)
        self.assertIsInstance(unread, list_records.UnreadUpdate)

        def check(state: str, label: str) -> None:
            saved = list_records.load(MORTY.id, plan.id)
            notice, = [(entry.source, entry.what.state) for entry in saved.log
                       if isinstance(entry.what, list_records.PageFeedback)]
            self.assertEqual(notice, ("Owner move", state))
            self.assertTrue(all(replace(entry.what, failed_recipients=()).retry_after_alert for entry in saved.log
                                if isinstance(entry.what, list_records.PageFeedback)))
            log = list_page.item_log(list_page.ListRecord(MORTY.id, saved), NOW, names, frozenset()).markup
            text = " ".join(html.unescape(re.sub(r"<[^>]+>", " ", log)).split())
            self.assertEqual(text.count(label), 1)
            self.assertEqual(text.count(words), 1)
            self.assertEqual(the_list.unread_update(saved), unread)

        check("pending", "Message for workqueue — Owner move")
        with (patch.object(change_page, "send_to_staff", side_effect=[OSError("Offline"), change_page.DeliveryConfirmed()]) as send,
              patch.object(list_page, "alert_showrunners", return_value=(OTHER,)),
              patch.object(change_page, "alert_delivery_failures", return_value=True)):
            list_page.recover_pending(root)
            check("alerted", "Message could not reach workqueue — Owner move")
            list_page.recover_pending(root)
            list_page.recover_pending(root)
            check("sent", "Message sent to workqueue — Owner move")
        self.assertEqual([(call.args[0], call.args[2]) for call in send.call_args_list], [(OWNER.id, words)] * 2)

    def test_turn_into_keeps_the_feedback_entry_of_nate(self) -> None:
        root = self.root / "reviews"
        list_settings.write_model(list_records.folder(MORTY.id), list_settings.Model.NEW)
        item = self.add("Check the layout", item_type=list_records.ItemType.INVESTIGATION)
        fields = self.fields(item, "turn-into", target="Plan")
        delivery, _ = list_page.save_action(root, urlencode(fields))
        words = f"nate changed List {item.id[1:]} to a Plan. You no longer own this item."

        def check(state: str) -> None:
            saved = list_records.load(MORTY.id, item.id)
            self.assertEqual([(entry.source, entry.what.state, entry.what.words, entry.what.form_words, entry.what.has_user_words)
                              for entry in saved.log if isinstance(entry.what, list_records.PageFeedback)],
                             [("nate via Studio", state, words, words, True)])

        check("pending")
        with patch.object(change_page, "send_to_staff", return_value=change_page.DeliveryConfirmed()):
            list_page.deliver(delivery)
        check("sent")

    def test_repair_feedback_recovers_after_pending_or_partial_delivery(self) -> None:
        root = self.root / "reviews"
        words = "The menu still hides the last choice."
        for scenario in ("both pending", "owner pending", "owner failed", "owner failed and alerted"):
            with self.subTest(scenario=scenario):
                native = investigation.write_record(OWNER.id, "Check the menu", words, waiting_why="sdlc checks the menu.")
                report = list_records.ListReport(list_records.ReportKind.BUG, review_items.investigation_record_key(native), words)
                destination = the_list.file_report(MORTY.id, report, native.title, owner=OWNER.id, producer=DWIGHT.id,
                                                   unit="", source="nate")
                identity = f"L{destination.number}"
                _ = the_list.update(MORTY.id, identity, {"state": list_records.ItemState.WORKING}, source="dwight")
                repaired = the_list.update(MORTY.id, identity, {"state": list_records.ItemState.DELIVERED,
                            "next_step": "Open the menu."}, source="dwight")
                fields = self.fields(repaired, "not works", words=words)
                delivery = list_page.submit(root, urlencode(fields))
                accepted: list[tuple[staff.StaffId, str]] = []
                recover = False

                def send(recipient: staff.StaffId, _sender: str, message: str, *,
                         key: str, **_options: bool) -> change_page.DeliveryOutcome:
                    self.assertTrue(message.endswith(words))
                    if not recover:
                        if recipient == OWNER.id and scenario.startswith("owner failed"):
                            raise OSError("The owner is unavailable.")
                        if recipient == OWNER.id or scenario == "both pending":
                            return change_page.DeliveryUnconfirmed()
                    if (recipient, key) in accepted:
                        return change_page.DeliveryConfirmed(True)
                    accepted.append((recipient, key))
                    return change_page.DeliveryConfirmed()

                alerted = scenario == "owner failed and alerted"
                with (patch.object(change_page, "send_to_staff", side_effect=send),
                      patch.object(list_page, "alert_showrunners", return_value=(OTHER,) if alerted else ()),
                      patch.object(change_page, "alert_delivery_failures", return_value=alerted) as alert):
                    first = list_page.deliver_with_outcome(delivery)
                    expected = (change_page.FailedDelivery if scenario.startswith("owner failed")
                                else change_page.DeliveryUnconfirmed)
                    self.assertIsInstance(first, expected)
                    saved = list_records.load(MORTY.id, identity)
                    feedback = the_list.feedback_requests(saved)[fields["request"]]
                    self.assertEqual(feedback.state, "alerted" if alerted else "pending")
                    self.assertEqual(saved.next_step, "")
                    recover = True
                    if alerted:
                        alert.assert_called_once()
                    else:
                        list_page.recover_pending(root)
                        list_page.recover_pending(root)
                    self.assertIsInstance(list_page.deliver_with_outcome(list_page.submit(root, urlencode(fields))),
                                          change_page.DeliveryConfirmed)
                done = list_records.load(MORTY.id, identity)
                notices = [entry.what for entry in done.log if isinstance(entry.what, list_records.PageFeedback)]
                self.assertEqual(notices, [replace(feedback, state="sent", alerted_to="", failed_recipients=(),
                                                   confirmed_recipients=(DWIGHT.id, OWNER.id), delivered_at=NOW)])
                self.assertCountEqual([target for target, _ in accepted], [DWIGHT.id, OWNER.id])
                self.assertEqual(len({key for _, key in accepted}), 1)
                _ = the_list.close(MORTY.id, identity, "Test finished.", source="nate")

    def test_unpark_saves_before_delivery_and_sends_one_notice(self) -> None:
        root = self.root / "reviews"
        item = self.add("Unpark this item", number=106)
        _ = the_list.park(MORTY.id, item.id, NOW + timedelta(days=2), source="nate")
        fields = self.fields(item, "unpark")
        with patch.object(change_page, "send_to_staff") as send:
            delivery = list_page.submit(root, urlencode(fields))
            saved = list_records.load(MORTY.id, item.id)
            self.assertIs(saved.parked_until, list_records.NoTimestamp.UNSET)
            self.assertEqual(saved.state, item.state)
            self.assertEqual(saved.log[-2].what, list_records.Unparked())
            self.assertEqual(list_page.saved_action_state(MORTY.id, item.id)["parked_until"], "")
            send.assert_not_called()
            list_page.deliver(delivery)
            self.assertEqual(send.call_count, 1)
            self.assertEqual((send.call_args.args[0], send.call_args.args[2]),
                             (MORTY.id, "Studio: nate unparked item 106."))
            delivered = list_records.load(MORTY.id, item.id)
            list_page.deliver(list_page.submit(root, urlencode(fields)))
            self.assertEqual(list_records.load(MORTY.id, item.id), delivered)
            delivered = the_list.mark_read(MORTY.id, item.id, source="nate")
            fields = self.fields(delivered, "unpark")
            list_page.deliver(list_page.submit(root, urlencode(fields)))
            saved = list_records.load(MORTY.id, item.id)
            receipt = list_records.UnparkNoChangeReceipt(
                list_records.PageRequest(fields["request"], "unpark", "Studio: nate unparked item 106."),
                list_records.UnparkNoChangeReason.NO_ACTIVE_PARKING)
            self.assertEqual(saved.log[-1].what, receipt)
            self.assertEqual(replace(saved, log=saved.log[:-1]), delivered)
            self.assertEqual(send.call_count, 1)

    def test_mark_read_on_a_waiting_item_sends_its_producer_one_next_step_request(self) -> None:
        root = self.root / "reviews"
        item, fields = self.waiting_dwight_item()
        with patch.object(change_page, "send_to_staff") as send:
            delivery, state = list_page.save_action(root, urlencode(fields), include_detail=True)
            assert state is not None
            self.assertEqual((state["item_state"], state["unread"]), ("Working", "false"))
            send.assert_not_called()
            list_page.deliver(delivery)
            self.assertEqual(send.call_count, 1)
            recipient, _, message = cast(tuple[str, object, str], send.call_args.args[:3])
            self.assertEqual(recipient, DWIGHT.id)
            self.assertTrue(message.startswith("Studio: nate read item 107, so it is now Working. Write its next step:"))
            self.assertNotIn("\n", message)
            list_page.deliver(list_page.submit(root, urlencode(fields)))
            self.assertEqual(send.call_count, 1)
        saved = list_records.load(MORTY.id, item.id)
        self.assertEqual(the_list.feedback_requests(saved)[fields["request"]].state, "sent")
        body = self.render_card_fixture(root, include_counts=False).decode()
        self.assertIn("Feedback sent to dwight", without_role_colors(body))

    def test_studio_notice_retry_reports_saved_failure_when_the_sender_is_pending(self) -> None:
        item = self.add("Check the desktop layout", owner=DWIGHT.id)
        request = uuid4().hex
        _ = the_list.save_feedback(MORTY.id, item.id, list_records.PageFeedback(
            request, "Check the desktop layout.", action="read", recipient=DWIGHT.id,
            origin=list_records.PageNoticeOrigin.STUDIO))
        status = change_page.DeliveryStatus(self.root / "reviews")
        delivery = review_actions.StudioNoticeDelivery(MORTY.id, item.id, request, status)
        with (patch.object(change_page, "studio_alert_targets", return_value=(OWNER.id,)),
              patch.object(change_page, "send_to_staff", side_effect=[RuntimeError("Offline"), None, change_page.DeliveryUnconfirmed()]) as send):
            self.assertIsInstance(list_page.deliver_with_outcome(delivery), change_page.FailedDelivery)
            first = the_list.feedback_requests(list_records.load(MORTY.id, item.id))[request]
            self.assertEqual(first.state, "alerted")
            retry = list_page.deliver_with_outcome(delivery)
        self.assertIsInstance(retry, change_page.FailedDelivery)
        assert isinstance(retry, change_page.FailedDelivery)
        self.assertEqual(retry.last_error, "The owner did not receive the Studio notice.")
        self.assertEqual(the_list.feedback_requests(list_records.load(MORTY.id, item.id))[request], first)
        self.assertEqual(send.call_args_list[0], send.call_args_list[2])

    def test_a_busy_studio_lock_delays_the_end_of_a_studio_alert_without_a_second_copy(self) -> None:
        item = self.add("Check the desktop layout", owner=DWIGHT.id)
        request = uuid4().hex
        _ = the_list.save_feedback(MORTY.id, item.id, list_records.PageFeedback(
            request, "Check the desktop layout.", action="read", recipient=DWIGHT.id,
            origin=list_records.PageNoticeOrigin.STUDIO))
        root = self.root / "reviews"
        delivery = review_actions.StudioNoticeDelivery(MORTY.id, item.id, request, change_page.DeliveryStatus(root))
        with (patch.object(change_page, "studio_alert_targets", return_value=(OWNER.id,)),
              patch.object(change_page, "send_to_staff", side_effect=[RuntimeError("Offline"), None, None]) as send):
            _ = list_page.deliver_with_outcome(delivery)
            with (file_lock.exclusive(root.resolve() / ".review-link-delivery.lock"),
                  patch.object(list_page, "NOTICE_LOCK_SECONDS", 0.05)):
                _ = list_page.deliver_with_outcome(delivery)
            self.assertEqual(the_list.feedback_requests(list_records.load(MORTY.id, item.id))[request].state, "pending")
            self.assertIsInstance(list_page.deliver_with_outcome(delivery), change_page.DeliveryConfirmed)
            self.assertEqual(send.call_count, 3)
        self.assertEqual(the_list.feedback_requests(list_records.load(MORTY.id, item.id))[request].state, "sent")

    def test_mark_read_on_a_waiting_item_with_an_open_question_sends_no_message(self) -> None:
        root = self.root / "reviews"
        item = self.add("Answer the waiting question", marks=frozenset({list_records.ItemMark.NEEDS_ME}))
        with (patch.object(change_page, "send_question", return_value=question_outcome()),
              patch.object(staff, "caller_identity", return_value=MORTY.current_session), redirect_stdout(io.StringIO())):
            list_page.deliver(list_page.submit(root, urlencode(self.fields(item, "question", words="Did it pass?"))))
        asked = the_list.update(MORTY.id, item.id, {"latest_status": "A newer result."}, source="morty")
        with patch.object(change_page, "send_to_staff") as send:
            delivery, state = list_page.save_action(root, urlencode(self.fields(asked, "read")), include_detail=True)
            list_page.deliver(delivery)
            send.assert_not_called()
        assert state is not None
        self.assertEqual((state["item_state"], json.loads(state.get("item_marks", "[]")), state["open_question"]),
                         ("Working", ["Needs me"], "true"))
        self.assertIsInstance(delivery, change_page.NoMessageDelivery)

    def test_remove_closes_before_delivery_and_repeated_requests_do_nothing(self) -> None:
        root = self.root / "reviews"
        for words in ("", " \t\n", " Keep <this> & that.\n\nRemove the duplicate.  \n"):
            with self.subTest(words=words), patch.object(change_page, "send_to_staff") as send:
                item = self.add("Remove this item now")
                fields = self.fields(item, "remove", words=words)
                delivery = list_page.submit(root, urlencode(fields))
                closed = list_records.load(MORTY.id, item.id)
                self.assertEqual(closed.state, list_records.ItemState.CLOSED)
                reason = words if words.strip() else ""
                self.assertEqual(closed.closing_words, reason or "Closed by nate on the Studio.")
                self.assertEqual(sum(isinstance(entry.what, list_records.FieldChange) and entry.what.action == "Closed"
                                     for entry in closed.log), 1)
                send.assert_not_called()
                list_page.deliver(delivery)
                expected = f"Studio: nate closed item {item.number}." + (f"\n\n{reason}" if reason else "")
                self.assertEqual((send.call_args.args[0], send.call_args.args[2]), (MORTY.id, expected))
                saved = list_records.load(MORTY.id, item.id)
                if reason:
                    log = list_page.item_log(list_page.ListRecord(MORTY.id, saved), NOW, staff_names.read(), frozenset())
                    escaped = "Keep &lt;this&gt; &amp; that."
                    self.assertIn(f"<dt>Closing words</dt><dd><p>{escaped}</p>", log.markup)
                    self.assertIn(f"<p>Studio: nate closed item {item.number}.</p><p> {escaped}</p>", log.markup)
                    self.assertNotIn("<this>", log.markup)
                list_page.deliver(list_page.submit(root, urlencode(fields)))
                send.assert_called_once()
                self.assertEqual(list_records.load(MORTY.id, item.id), saved)
                with self.assertRaisesRegex(list_records.ListError, "different action or words"):
                    _ = list_page.submit(root, urlencode({**fields, "words": "Changed on retry."}))

    def test_remove_retries_a_receipt_with_a_trimmed_reason(self) -> None:
        root = self.root / "reviews"
        reason = "  Keep the original.  \n"
        for scoped in (False, True):
            with self.subTest(scoped=scoped), patch.object(change_page, "send_to_staff") as send:
                if scoped:
                    start = list_records.ScheduledRun(NOW + timedelta(days=1), "Check the figures.")
                    series = list_records.ScheduledSeries(start, repeat_rule.parse("FREQ=DAILY"),
                                                      list_records.series_run_limit())
                    item = the_list.add(MORTY.id, "Check the figures", owner=OWNER.id, source="nate",
                                        changes={"state": list_records.ItemState.SCHEDULED, "schedule": series})
                    fields = self.fields(item, "remove", scope="this", run="1",
                                         schedule_revision=list_records.schedule_revision(item.schedule))
                else:
                    item = self.add("Remove the duplicate")
                    fields = self.fields(item, "remove")
                list_page.deliver(list_page.submit(root, urlencode({**fields, "words": reason.strip()})))
                saved = list_records.load(MORTY.id, item.id)
                list_page.deliver(list_page.submit(root, urlencode({**fields, "words": reason})))
                send.assert_called_once()
                self.assertEqual(list_records.load(MORTY.id, item.id), saved)

    def test_park_writes_the_date_before_delivery_and_repeated_requests_do_nothing(self) -> None:
        item = self.add("Park this item now")
        fields = self.fields(item, "park", until="2026-12-03")
        root = self.root / "reviews"
        with patch.object(change_page, "send_to_staff") as send:
            delivery = list_page.submit(root, urlencode(fields))
            parked = list_records.load(MORTY.id, item.id)
            self.assertEqual(parked.parked_until, list_records.time_value("2026-12-03"))
            self.assertEqual(parked.state, item.state)
            send.assert_not_called()
            list_page.deliver(delivery)
            self.assertEqual(send.call_args.args[2], f"Studio: nate parked item {item.number} until 2026-12-03.")
            saved = list_records.load(MORTY.id, item.id)
            list_page.deliver(list_page.submit(root, urlencode(fields)))
            send.assert_called_once()
            self.assertEqual(list_records.load(MORTY.id, item.id), saved)

    def test_park_until_delivered_reuses_the_receipt_after_delivery(self) -> None:
        root = self.root / "reviews"
        item = self.add("Keep this work parked until delivery")
        fields = self.fields(item, "park", until="delivered")
        _ = list_page.submit(root, urlencode(fields))
        parked = list_records.load(MORTY.id, item.id)
        self.assertIs(parked.parked_until, list_records.ParkUntilDelivered.DELIVERED)
        self.assertEqual(list_page.saved_action_state(MORTY.id, item.id)["parked_until"], "delivered")
        notice = the_list.feedback_requests(parked)[fields["request"]]
        self.assertEqual(notice.parked_until, parked.parked_until)
        self.assertEqual(notice.words, f"Studio: nate parked item {item.number} until delivered.")
        with self.assertRaisesRegex(list_records.ListError, "different parking"):
            _ = list_page.submit(root, urlencode({**fields, "until": "2026-12-03"}))
        delivered = the_list.update(MORTY.id, item.id, {"state": list_records.ItemState.DELIVERED}, source="morty")
        _ = list_page.submit(root, urlencode(fields))
        self.assertEqual(list_records.load(MORTY.id, item.id), delivered)

    @unittest.skipUnless(shutil.which("google-chrome"), "Chrome is required for this browser test")
    def test_browser_park_preset_keeps_the_words_when_delivery_fails(self) -> None:
        self.browser_action_sequence(r"""
 const words=form.elements.words;
 words.value='Check both rows.\nKeep the headings.';
 words.dispatchEvent(new Event('input',{bubbles:true}));
 form.querySelector('[data-later-toggle]').click();
 form.querySelector('[data-later-preset="soon"]').click();
 check(requests[0]?.get('words')===words.value,'The preset sends the words in the box.');
 finishPost({item_state:'Working',parked:'true',parked_until:'Dec 3 19:30 EST',
  send_failure:'Delivery failed: The producer is unavailable.'});
 await flush();
 check(words.value==='Check both rows.\nKeep the headings.','A failed send keeps the draft.');
 check(form.querySelector('[data-send-status]').textContent.includes('The producer is unavailable.'),
  'A failed send shows its reason.');
""")

    @unittest.skipUnless(shutil.which("google-chrome"), "Chrome is required for this browser test")
    def test_browser_parks_until_delivered_with_one_post(self) -> None:
        _ = self.add("Test List action retries", number=1)
        _ = self.add("Check the other item", number=2)
        self.browser_action_sequence(r"""
 const toggle=form.querySelector('[data-later-toggle]');
 const menu=form.querySelector('[data-later-menu]');
 const preset=menu.querySelector('[data-later-preset]');
 toggle.click();
 check(menu.firstElementChild===preset && preset.textContent==='Until delivered','The preset comes first');
 check(menu.querySelector('[data-later-custom]').hidden,'The date controls wait for Pick a date');
 preset.click();
 check(menu.hidden && requests.length===1,'One click closes the menu and posts once');
 check(requests[0]?.get('action')==='park' && requests[0].get('until')==='delivered','The POST uses the delivery value');
 finishPost({item_state:'Working',parked:'true',parked_until:'delivered'});
 await flush();
 check(!row.hidden && row.nextElementSibling?.dataset.number==='2',
  'All keeps the server order until a refresh.');
 check(document.querySelector('#filter-show-all b').textContent==='2' &&
  document.querySelector('#filter-show-parked b').textContent==='1','All and Parked count the parked item.');
 const status=document.querySelector('[data-hidden-action-status]');
 check(!recordIsOpen(row) && status.hidden && !form.querySelector('[data-send-status]').textContent,'Park collapses the row without a status message.');
 check(document.activeElement===row.querySelector('.list-toggle'),'All returns focus to the visible row.');
 show('working');
 check(row.hidden,'Working hides the item until delivery');
 check(status.hidden && !status.textContent,'The hidden parked row leaves no action status.');
 show('parked');
 check(!row.hidden && !form.querySelector('[value="unpark"]').hidden,'Parked shows the item and Unpark');
 check(form.querySelector('[data-parked-detail]').textContent==='Parked until delivered','The panel shows the condition');
 check(row.querySelector('[data-parked-note]').textContent==='Parked until delivered','The state cell has the condition');
 row.querySelector('.list-toggle').click();
 submit('unpark');
 finishPost({item_state:'Working',parked:'false',parked_until:'',unpark_outcome:'cleared'});
 await flush();
 check(!row.hidden && !recordIsOpen(row) && row.dataset.parked==='false','Unpark keeps the collapsed row visible');
 show('working');
 check(!row.hidden,'Unpark returns the item to Working');
 show('all');
 check(row.nextElementSibling?.dataset.number==='2','All restores the default order after Unpark.');
 show('working');
 row.querySelector('.list-toggle').click();
 toggle.click();preset.focus();preset.click();
 finishPost({item_state:'Working',parked:'true',parked_until:'delivered'});
 await flush();
 check(row.hidden && !recordIsOpen(row),'Until delivered collapses the row and hides it in Working.');
 check(document.activeElement===document.getElementById('filter-show-working'),
  'Until delivered moves focus to the selected Show chip when the row is hidden.');
""", reduced_motion=True, add_item=False)
        self.browser_waiting_parking_refresh(unpark=False)

    def test_another_question_does_not_show_the_first_delivery_failure(self) -> None:
        root = self.root / "reviews"
        status = change_page.DeliveryStatus(root)
        item = self.add("Keep the first question available")

        def ask(words: str) -> list_page.ListQuestionDelivery:
            current = list_records.load(MORTY.id, item.id)
            delivery = list_page.submit(root, urlencode(self.fields(current, "question", words=words)), status)
            assert isinstance(delivery, list_page.ListQuestionDelivery)
            return delivery

        first = ask("Which check passed?")
        with (patch.object(change_page, "send_question", return_value=question_outcome("refused", "Producer offline")),
              patch.object(change_page, "send_to_staff", return_value=None)):
            list_page.deliver(first)
        second = ask("Which check is next?")
        with patch.object(change_page, "send_question", return_value=question_outcome()) as send:
            for pending in (True, False):
                with self.subTest(second_pending=pending):
                    if not pending:
                        list_page.deliver(second)
                        send.assert_called_once()
                    self.assertEqual(list_page.saved_action_state(MORTY.id, item.id, status=status)["waiting_for_answer"], "false")
                    markup = without_scripts(self.render_card_fixture(root, include_counts=False, status=status).decode())
                    self.assertRegex(markup, r'<tbody data-list-item[^>]*data-waiting-for-answer="false"[^>]*">')
                    sections: dict[str, str] = {
                        match.group(1): match.group(2)
                        for match in re.finditer(r'<section class="page-question" data-question="(Q[12])">(.*?)</section>',
                                                 markup, re.DOTALL)}
                    self.assertEqual(set(sections), {"Q1", "Q2"})
                    self.assertNotIn("Question not delivered.", markup)
                    self.assertNotIn('value="resend-', markup)

    def test_a_malformed_job_id_keeps_sender_exclusion_until_the_lock_releases(self) -> None:
        root = self.root / "reviews"
        status = change_page.DeliveryStatus(root)
        item = self.add("Keep the sender lock")
        fields = urlencode(self.fields(item, "question", words="Which check finished?"))
        asked = list_page.submit(root, fields, status)
        assert isinstance(asked, list_page.ListQuestionDelivery)
        delivery = asked.delivery
        assert isinstance(delivery, change_page.PageQuestionSend)
        assert isinstance(delivery.job, change_page.QuestionJob)
        path = status.path(delivery.page, delivery.row)
        claimed = delivery.job.record
        lock_path = Path(cast(str, delivery.job.lock.name))
        self.assertEqual(lock_path.name, claimed.attempt_id)
        lock_path.with_name(path.name).touch()
        current = list_records.load(MORTY.id, item.id)
        reopened = change_page.DeliveryStatus(root)

        def send_with_damage(_recipient: staff.StaffId, _message: str, _message_id: str
                             ) -> tuple[send_result.ConfirmedSendOutcome, str]:
            with status.locked():
                sending = change_page.read_question_attempt(path)
                assert isinstance(sending.owner, delivery_state.QuestionSendOwner)
                change_page.publish_question_attempt(path, replace(sending, owner=replace(sending.owner, job_id="damaged")))
            self.assertEqual(list_page.saved_action_state(MORTY.id, item.id, status=reopened)["waiting_for_answer"], "false")
            body = without_scripts(self.render_card_fixture(root, include_counts=False, status=reopened).decode())
            self.assertIn("Which check finished?", body)
            self.assertNotIn("Question not delivered.", body)
            self.assertNotIn('value="resend-Q1"', body)
            change_page.recover_review_messages(reopened)
            change_page.recover_deferred_studio_notices(reopened)
            list_page.deliver(list_page.submit(root, fields, reopened))
            self.assertFalse(reopened.has_deferred_studio_notices())
            return question_outcome()

        with (patch.object(change_page, "send_question", side_effect=send_with_damage) as send,
              redirect_stderr(io.StringIO()), self.assertRaisesRegex(ValueError, "Invalid delivery field job_id")):
            list_page.deliver(asked)
        send.assert_called_once_with(MORTY.id, claimed.message, claimed.message_id)
        with self.assertRaisesRegex(ValueError, "Invalid delivery field job_id"):
            _ = change_page.read_question_attempt(path)
        with patch.object(change_page, "send_question", return_value=question_outcome("skipped")) as send:
            change_page.recover_review_messages(reopened)
            list_page.deliver(list_page.submit(root, fields, reopened))
        send.assert_called_once_with(MORTY.id, claimed.message, claimed.message_id)
        self.assertFalse(reopened.has_deferred_studio_notices())
        saved = change_page.read_question_attempt(path)
        self.assertIs(saved.state, delivery_state.QuestionSendState.SENT)
        self.assertEqual(saved.attempt_id, claimed.attempt_id)
        self.assertEqual(list_records.load(MORTY.id, item.id), current)

    def test_recovery_waits_for_each_sender_lock(self) -> None:
        root = self.root / "reviews"
        status = change_page.DeliveryStatus(root)
        for held in ("row", "job", "attempt"):
            with self.subTest(held=held):
                item = self.add(f"Recover with the {held} lock held")
                fields = self.fields(item, "question", words="Which check finished?")
                asked = list_page.submit(root, urlencode(fields), status)
                assert isinstance(asked, list_page.ListQuestionDelivery)
                delivery = asked.delivery
                assert isinstance(delivery, change_page.PageQuestionSend)
                assert isinstance(delivery.job, change_page.QuestionJob)
                path = status.path(delivery.page, delivery.row)
                attempt_lock = Path(cast(str, delivery.job.lock.name))
                claimed = delivery.job.record
                assert isinstance(claimed.owner, delivery_state.QuestionSendOwner)
                old_job_id = uuid4().hex + uuid4().hex
                sending = replace(claimed, state=delivery_state.QuestionSendState.CLAIMED,
                                  owner=replace(claimed.owner, job_id=old_job_id))
                delivery.job.release()
                with status.locked():
                    change_page.publish_question_attempt(path, sending)
                locks = {"row": attempt_lock.with_name(path.name), "job": attempt_lock.with_name(old_job_id),
                         "attempt": attempt_lock}

                reopened = change_page.DeliveryStatus(root)
                with patch.object(change_page, "send_question", return_value=question_outcome()) as send:
                    with file_lock.exclusive(locks[held]):
                        change_page.recover_review_messages(reopened)
                        send.assert_not_called()
                        self.assertFalse(reopened.has_deferred_studio_notices())
                        self.assertEqual(change_page.read_question_attempt(path), sending)
                    change_page.recover_deferred_studio_notices(reopened)
                    send.assert_not_called()
                    change_page.resend_questions(reopened)
                send.assert_called_once_with(claimed.recipient_id, claimed.message, claimed.message_id)
                self.assertFalse(reopened.has_deferred_studio_notices())
                saved = change_page.read_question_attempt(path)
                self.assertIs(saved.state, delivery_state.QuestionSendState.SENT)
                self.assertEqual(saved.attempt_id, claimed.attempt_id)

    def test_startup_reports_a_question_lock_error_once(self) -> None:
        root = self.root / "reviews"
        status = change_page.DeliveryStatus(root)
        item = self.add("Recover after a lock error")
        fields = self.fields(item, "question", words="Which check finished?")
        asked = list_page.submit(root, urlencode(fields), status)
        assert isinstance(asked, list_page.ListQuestionDelivery)
        delivery = asked.delivery
        assert isinstance(delivery, change_page.PageQuestionSend)
        assert isinstance(delivery.job, change_page.QuestionJob)
        path = status.path(delivery.page, delivery.row)
        claimed = delivery.job.record
        attempt_lock = Path(cast(str, delivery.job.lock.name))
        delivery.job.release()
        attempt_lock.unlink()
        attempt_lock.mkdir()

        reopened = change_page.DeliveryStatus(root)
        with (patch.object(change_page, "send_question", return_value=question_outcome()) as send,
              redirect_stderr(io.StringIO()) as errors):
            change_page.recover_review_messages(reopened)
            send.assert_not_called()
            self.assertFalse(reopened.has_deferred_studio_notices())
            self.assertEqual(change_page.read_question_attempt(path), claimed)
            with file_lock.exclusive(attempt_lock.with_name(path.name), wait=False) as lock:
                self.assertIs(lock, file_lock.LockResult.ACQUIRED)
            attempt_lock.rmdir()
            change_page.recover_deferred_studio_notices(reopened)
        lines = errors.getvalue().splitlines()
        self.assertEqual(len(lines), 1)
        self.assertTrue(lines[0].startswith(f"review-links question {delivery.row}: "))
        self.assertIn(attempt_lock.name, lines[0])
        send.assert_not_called()
        self.assertFalse(reopened.has_deferred_studio_notices())
        saved = change_page.read_question_attempt(path)
        self.assertIs(saved.state, delivery_state.QuestionSendState.CLAIMED)
        self.assertEqual(saved.attempt_id, claimed.attempt_id)

    def test_ask_sends_to_the_keeper_when_the_producer_is_unavailable(self) -> None:
        root = self.root / "reviews"
        status = change_page.DeliveryStatus(root)
        item = self.add("Check a producer's work")
        item = the_list.update(MORTY.id, item.id, {"producer": DWIGHT.id}, source="morty")
        words = "Which check passed?"
        def form(identity: str, *, full_page: bool = False) -> tuple[dict[str, str], str]:
            current = list_records.load(MORTY.id, identity)
            markup = (self.render_card_fixture(root, include_counts=False, status=status).decode() if full_page else
                      list_page.action_state(MORTY.id, current, status=status, include_detail=True).get("detail_html", ""))
            feedback = markup.split('<form method="post" data-feedback-form onsubmit="return false">', 1)[1].split('</form>', 1)[0]
            fields = dict(re.findall(r'<input type="hidden" name="([^"]+)" value="([^"]*)">', feedback))
            button = re.search(r'<button[^>]+value="question"[^>]+>', feedback)
            assert button is not None
            receiver = re.search(r'aria-label="Ask question, ([^"]+)"', button[0])
            assert receiver is not None
            return {**fields, "action": "question", "words": words, "until": ""}, receiver[1]

        with (patch.object(the_list, "monotonic", return_value=100.0),
              patch.object(session_pane, "session_place", return_value=HerdrPlace("native", "w1:p1")) as place):
            old_form, previous = form(item.id, full_page=True)
            self.assertEqual(previous, DWIGHT.name)
            place.side_effect = OSError("Producer offline")
            _, cached_receiver = form(item.id, full_page=True)
            self.assertEqual(cached_receiver, DWIGHT.name)
            place.assert_called_once_with(DWIGHT.current_session)
            with self.assertRaisesRegex(question_record.AnswerRefused, "The question recipient changed"):
                _ = list_page.submit(root, urlencode(old_form), status)
            self.assertEqual(place.call_count, 2)
            place.assert_called_with(DWIGHT.current_session)
            self.assertEqual(list_records.load(MORTY.id, item.id), item)
            new_form, receiver = form(item.id)
            submission = list_page.submit(root, urlencode(new_form), status)
        saved = list_records.load(MORTY.id, item.id).questions[0]
        self.assertEqual(saved.recipient, question_record.KeeperForUnavailableProducer(MORTY.id, DWIGHT.id))
        markup = without_scripts(self.render_card_fixture(root, include_counts=False, status=status).decode())
        self.assertIn(words, markup)
        note_match = re.search(r'<p data-waiting-note(?: hidden)?>(.*?)</p>', markup)
        assert note_match is not None
        note = ElementTree.fromstring(f"<p>{note_match[1]}</p>")
        self.assertEqual("".join(note.itertext()), "dwight is not live, so morty will answer.")
        self.assertEqual([(name.text, name.get("data-color-text"), name.get("style")) for name in note],
                         [("dwight", "role.producer", "color:#90fe42"), ("morty", "role.producer", "color:#90fe42")])
        for text in ("Resend question", "ready to send", "may not have reached", "Question not delivered."):
            self.assertNotIn(text, markup)
        assert isinstance(submission, list_page.ListQuestionDelivery)
        with patch.object(change_page, "send_question", return_value=question_outcome()) as send:
            list_page.deliver(submission)
        path = status.path(submission.delivery.page, submission.delivery.row)
        record = change_page.read_question_attempt(path)
        self.assertIs(record.state, delivery_state.QuestionSendState.SENT)
        send.assert_called_once_with(MORTY.id, record.message, record.message_id)
        delivered_to = staff.snapshot().by_id(record.recipient_id)
        assert delivered_to is not None
        self.assertEqual(receiver, delivered_to.name)

        retry_item = self.add("Ask the producer when available")
        _ = the_list.update(MORTY.id, retry_item.id, {"producer": DWIGHT.id}, source="morty")
        with patch.object(session_pane, "session_place", side_effect=OSError("Producer offline")):
            offline, _ = form(retry_item.id)
            first = list_page.submit(root, urlencode(offline), status)
        assert isinstance(first, list_page.ListQuestionDelivery)
        with (patch.object(change_page, "send_question", return_value=question_outcome("refused", "Keeper offline")),
              patch.object(change_page, "send_to_staff", return_value=None)):
            list_page.deliver(first)
        old_question, = list_records.load(MORTY.id, retry_item.id).questions
        with patch.object(session_pane, "session_place"):
            stale_form, _ = form(retry_item.id)
            renamed = staff.rename(DWIGHT.id, "renamed-dwight")
            with self.assertRaisesRegex(question_record.AnswerRefused, "The question recipient changed"):
                _ = list_page.submit(root, urlencode(stale_form), status)
            fresh_form, receiver = form(retry_item.id)
            fresh = list_page.submit(root, urlencode(fresh_form), status)
        assert isinstance(fresh, list_page.ListQuestionDelivery)
        with patch.object(change_page, "send_question", return_value=question_outcome()) as send:
            list_page.deliver(fresh)
        questions = list_records.load(MORTY.id, retry_item.id).questions
        self.assertEqual(questions[0], old_question)
        self.assertEqual(len(questions), 2)
        self.assertEqual(questions[1].words, old_question.words)
        self.assertIsNone(questions[1].answer)
        self.assertEqual(receiver, renamed.name)
        self.assertEqual(questions[1].recipient_id(MORTY.id), renamed.id)
        self.assertEqual(send.call_args.args[0], renamed.id)

    def test_linked_ask_retries_only_a_fresh_request_after_refusal(self) -> None:
        item = self.add("Linked question")
        status = change_page.DeliveryStatus(self.root / "reviews")

        def ask(request: str) -> change_page.MessageDelivery | change_page.NoMessageDelivery:
            return list_question_delivery.ask_work(MORTY.id, item.id, "image/test", OWNER.id, "Which check?",
                                                   status, attempt=request)

        with (patch.object(change_page, "send_question", side_effect=[question_outcome("refused"), question_outcome()]) as send,
              patch.object(status, "alert_studio_failure"), redirect_stderr(io.StringIO())):
            first = ask("first")
            change_page.deliver(ask("during"), status)
            change_page.deliver(first, status)
            change_page.deliver(ask("first"), status)
            change_page.deliver(ask("during"), status)
            self.assertEqual(send.call_count, 1)
            change_page.deliver(ask("second"), status)
            self.assertEqual(send.call_count, 2)
            change_page.deliver(ask("third"), status)
            self.assertEqual(send.call_count, 2)

    def test_repeated_list_ask_during_and_after_delivery_sends_once(self) -> None:
        item = self.add("Repeat the question")
        status = change_page.DeliveryStatus(self.root / "reviews")

        def ask() -> change_page.MessageDelivery | change_page.NoMessageDelivery:
            request = list_records.PageRequest(uuid4().hex, "question", "Which check finished?")
            return list_question_delivery.ask_question(MORTY.id, item.id, request, status)

        with patch.object(change_page, "send_question", return_value=question_outcome()) as send:
            first = ask()
            change_page.deliver(ask(), status)
            change_page.deliver(first, status)
            change_page.deliver(ask(), status)
        self.assertEqual(send.call_count, 1)
        self.assertEqual(len(list_records.load(MORTY.id, item.id).questions), 1)

    def test_replaying_a_new_ask_after_two_refusals_does_not_send_again(self) -> None:
        item = self.add("Repeat after refusal")
        status = change_page.DeliveryStatus(self.root / "reviews")
        first = list_records.PageRequest(uuid4().hex, "question", "Which check finished?")
        second = replace(first, request=uuid4().hex)
        with (patch.object(change_page, "send_question", return_value=question_outcome("refused")) as send,
              patch.object(status, "send_pending_alerts"), redirect_stderr(io.StringIO())):
            keys: set[str] = set()
            for request in (first, second, second):
                delivery = list_question_delivery.ask_question(MORTY.id, item.id, request, status)
                change_page.deliver(delivery, status)
                if isinstance(delivery, change_page.MessageDelivery):
                    alerts = status.closeout_fields(delivery.page, delivery.row).get("pending_alerts", [])
                    keys.update(alert["key"] for alert in alerts if "failed_recipient" in alert)
        self.assertEqual(len(keys), 1)
        self.assertEqual(send.call_count, 2)
        self.assertEqual(len(list_records.load(MORTY.id, item.id).questions), 1)

    def test_direct_list_writers_lock_the_question_before_the_save(self) -> None:
        item = self.add("Protect the open question")
        source = list_records.item_store(MORTY.id).path(item.id)
        locks: list[file_lock.LockResult] = []

        def check(*_args: object, **_kwargs: object) -> object:
            with file_lock.exclusive(question_record.lock_path(source, f"Q{len(locks)+1}"), wait=False) as lock:
                locks.append(lock)
            return cast(object, mock.DEFAULT)

        def ask(words: str, previous: frozenset[str]) -> None:
            _ = the_list.save_message(MORTY.id, item.id, sender=list_exchange.Nate.USER,
                action=list_exchange.ConversationAction.ASK, words=words, request=uuid4().hex,
                recipient=OWNER.id, supersedes=previous, notify=True)

        ask("First?", frozenset())
        save = the_list.save_item
        with patch.object(the_list, "save_item", wraps=save, side_effect=check):
            ask("Second?", frozenset({"Q1"}))
            _ = the_list.close(MORTY.id, item.id, "Done", source="nate")
        self.assertEqual(locks, [file_lock.LockResult.BUSY] * 2)

    def test_supersede_and_remove_lock_the_open_list_question(self) -> None:
        root = self.root / "reviews"
        status = change_page.DeliveryStatus(root)
        item = self.add("The open question")
        source = list_records.item_store(MORTY.id).path(item.id)
        locks: list[file_lock.LockResult] = []

        def check(*_args: object, **_kwargs: object) -> object:
            with file_lock.exclusive(question_record.lock_path(source, f"Q{len(locks)+1}"), wait=False) as lock:
                locks.append(lock)
            return cast(object, mock.DEFAULT)

        with patch.object(change_page, "send_question", return_value=question_outcome()):
            first = list_question_delivery.ask_work(MORTY.id, item.id, "proposal/test", OWNER.id, "First?", status)
            change_page.deliver(first, status)
            with patch.object(the_list, "save_message", wraps=the_list.save_message, side_effect=check):
                second = list_question_delivery.ask_work(MORTY.id, item.id, "proposal/test", OWNER.id, "Second?",
                                                         status, replace_wait=True)
            change_page.deliver(second, status)
        fields = self.fields(list_records.load(MORTY.id, item.id), "remove", words="Done")
        save = the_list.save_item
        with patch.object(the_list, "save_item", wraps=save, side_effect=check):
            _ = list_page.submit(root, urlencode(fields), status)
        self.assertEqual(locks, [file_lock.LockResult.BUSY] * 2)

    def test_list_answer_and_send_share_the_question_lock(self) -> None:
        root = self.root / "reviews"
        status = change_page.DeliveryStatus(root)
        item = self.add("The question lock")
        fields = self.fields(item, "question", words="Which check passed?")
        delivery = list_page.submit(root, urlencode(fields), status)
        path = question_record.lock_path(list_records.item_store(MORTY.id).path(item.id), "Q1")
        locks: list[file_lock.LockResult] = []

        def check(*_args: object) -> None:
            with file_lock.exclusive(path, wait=False) as lock:
                locks.append(lock)

        def send(*args: object) -> tuple[send_result.ConfirmedSendOutcome, str]:
            check(*args)
            return question_outcome()

        with patch.object(change_page, "send_question", side_effect=send):
            list_page.deliver(delivery)
        with patch.object(the_list.ListQuestionStore, "set_answer", side_effect=check):
            _ = question_answers.answer(the_list.ListQuestionStore(MORTY.id), item.id, "Q1", "The gate.")
        self.assertEqual(locks, [file_lock.LockResult.BUSY] * 2)

    def test_answer_saved_during_question_send_gets_no_later_sends(self) -> None:
        root = self.root / "reviews"
        status = change_page.DeliveryStatus(root)
        item = self.add("Answer during delivery")
        fields = self.fields(item, "question", words="Which check passed?")
        delivery = list_page.submit(root, urlencode(fields), status)
        answer = "The layout check passed."
        sending = threading.Event()
        answering = threading.Event()
        saved = threading.Event()
        locks: list[file_lock.LockAvailability] = []
        sends_after_save: list[bool] = []
        order: list[str] = []
        lock_path = question_record.lock_path

        def answer_lock(source: Path, question_id: str) -> Path:
            path = lock_path(source, question_id)
            locks.append(file_lock.probe_existing_exclusive(path))
            answering.set()
            return path

        def save_answer() -> None:
            self.assertTrue(sending.wait(TEST_HANG_GUARD_SECS))
            # The List command calls question_answers.answer with the caller's ListQuestionStore.
            with (patch.object(staff, "caller_identity", return_value=MORTY.current_session),
                  patch.object(question_record, "lock_path", side_effect=answer_lock), redirect_stdout(io.StringIO())):
                self.assertEqual(the_list.main(["answer", item.id, "--question", "Q1", "--text", answer]), 0)
            saved.set()
            order.append("answer saved")

        def send(*_args: object) -> tuple[send_result.ConfirmedSendOutcome, str]:
            sends_after_save.append(saved.is_set())
            sending.set()
            if answering.wait(TEST_HANG_GUARD_SECS):
                order.append("send finished")
            return question_outcome()

        with patch.object(change_page, "send_question", side_effect=send):
            with ThreadPoolExecutor(max_workers=1) as pool:
                result = pool.submit(save_answer)
                list_page.deliver(delivery)
                result.result(timeout=TEST_HANG_GUARD_SECS)
            self.assertEqual(locks, [file_lock.LockAvailability.HELD])
            self.assertEqual(order, ["send finished", "answer saved"])
            list_page.deliver(delivery)
            restarted = change_page.DeliveryStatus(root)
            change_page.recover_review_messages(restarted)
        self.assertEqual(len(sends_after_save), 1)
        self.assertEqual(sum(sends_after_save), 0)
        question, = the_list.ListQuestionStore(MORTY.id).questions(item.id)
        assert question.answer is not None
        self.assertEqual(question.answer.text, answer)
        markup = self.render_card_fixture(root, include_counts=False, status=restarted).decode()
        self.assertIn(answer, without_scripts(markup))

    def test_accepted_question_sends_once_when_job_cleanup_fails(self) -> None:
        root = self.root / "reviews"
        status = change_page.DeliveryStatus(root)
        item = self.add("The accepted question")
        fields = self.fields(item, "question", words="Which check passed?")
        delivery = list_page.submit(root, urlencode(fields), status)
        transport = FakeQuestionTransport()

        with patch.object(change_page, "send_question", side_effect=transport.send):
            with (patch.object(status.question_jobs, "discard", side_effect=OSError("Cannot clear the job.")),
                  self.assertRaisesRegex(OSError, "Cannot clear the job.")):
                list_page.deliver(delivery)
            restarted = change_page.DeliveryStatus(root)
            change_page.recover_review_messages(restarted)
            list_page.deliver(list_page.submit(root, urlencode(fields), restarted))
        markup = without_scripts(self.render_card_fixture(root, include_counts=False).decode())
        self.assertIn('data-waiting-for-answer="true"', markup)
        self.assertNotIn('value="resend-Q1"', markup)
        self.assertEqual(len(transport.calls), 1)
        self.assertEqual(len(transport.receipts), 1)

    def test_a_title_edit_preserves_ready_sent_and_queued_questions(self) -> None:
        root = self.root / "reviews"
        status = change_page.DeliveryStatus(root)
        state = delivery_state.QuestionSendState
        cases = ((state.READY, "keeper"), (state.SENT, "keeper"), (state.QUEUED, "keeper"),
                 (state.SENT, "no live process"), (state.SENT, "invalid registry"),
                 (state.SENT, "failed save"), (state.SENT, "exited"))
        for number, (previous_state, producer_state) in enumerate(cases, 1):
            with self.subTest(state=previous_state, producer_state=producer_state):
                item = self.add("Original title", number=number)
                if producer_state != "keeper":
                    item = the_list.update(MORTY.id, item.id, {"producer": DWIGHT.id}, source="morty")
                if producer_state == "exited":
                    producer = replace(DWIGHT, exited=staff.Exited(NOW.isoformat(), "nate", "Stopped work"))
                    _ = (self.root / "staff.json").write_text(json.dumps({"schema": 1, "rows": [
                        row.to_json() for row in (MORTY, producer, OWNER, OTHER)]}))
                words = "Which check passed?\nWhat did you find?"
                fields = urlencode(self.fields(item, "question", words=words))
                with (patch.object(session_pane, "session_place", wraps=session_pane.session_place) as place,
                      patch.object(session_pane, "read_registry", return_value=sessions.RegistryRead((), ())) as registry):
                    if producer_state == "invalid registry":
                        registry.side_effect = ValueError("Invalid registry setting.")
                    if producer_state == "failed save":
                        with (patch.object(the_list, "_save", side_effect=OSError("Cannot save the question.")),
                              self.assertRaisesRegex(OSError, "Cannot save the question")):
                            _ = list_page.submit(root, fields, status)
                        self.assertEqual(list_records.load(MORTY.id, item.id), item)
                        place.assert_called_once_with(DWIGHT.current_session)
                        place.reset_mock()
                    if producer_state in ("failed save", "exited"):
                        place.return_value = HerdrPlace("native", "w1:p1")
                    asked = list_page.submit(root, fields, status)
                    if producer_state in ("keeper", "exited"):
                        place.assert_not_called()
                    else:
                        place.assert_called_once_with(DWIGHT.current_session)
                assert isinstance(asked, list_page.ListQuestionDelivery)
                delivery = asked.delivery
                assert isinstance(delivery, change_page.PageQuestionSend)
                assert isinstance(delivery.job, change_page.QuestionJob)
                claimed = delivery.job.record
                path = status.path(delivery.page, delivery.row)
                if previous_state is state.READY:
                    with status.locked():
                        change_page.advance_question_attempt(path, claimed, replace(
                            claimed, state=state.READY, owner=delivery_state.NoQuestionSendOwner()))
                    _ = delivery.job.release()
                else:
                    outcome = "queued" if previous_state is state.QUEUED else "sent"
                    with patch.object(unrouted_alert, "message_outcome", return_value=question_outcome(outcome)) as send:
                        list_page.deliver(asked)
                    send.assert_called_once()
                    self.assertEqual(send.call_args.args[0], f"staff:{MORTY.id}")

                edited = the_list.update(MORTY.id, item.id, {"title": "New title"}, source="morty")
                target = change_page.list_question_target(Path(claimed.source.path), edited.id, edited.number,
                                                          edited.title, MORTY.id, keeper=MORTY.id)
                with status.locked(), self.subTest(check="state after edit"):
                    view = change_page.question_delivery_view(status, target.saved(edited.questions[0]))
                    self.assertEqual(view.state, previous_state)

                with patch.object(change_page, "send_question", return_value=question_outcome()) as send:
                    change_page.recover_review_messages(status)
                    self.assertEqual(send.call_count, int(previous_state is state.READY))
                final_state = state.SENT if previous_state is state.READY else previous_state
                self.assertEqual(change_page.read_question_attempt(path).state, final_state)
                saved = list_page.saved_action_state(MORTY.id, item.id, status=status)
                self.assertEqual(saved["waiting_for_answer"], "true")
                if producer_state != "keeper":
                    self.assertEqual(edited.questions[0].recipient,
                                     question_record.KeeperForUnavailableProducer(MORTY.id, DWIGHT.id))
                    note = '<p data-waiting-note>dwight is not live, so morty will answer.</p>'
                    waiting_html = saved.get("waiting_details_html", "")
                    self.assertIn(note, without_role_colors(waiting_html))
                    self.assertRegex(waiting_html, r'data-color-text="role.producer"[^>]*>morty</span> will answer.')
                body = without_scripts(self.render_card_fixture(root, include_counts=False, status=status).decode())
                self.assertIn(f'data-key="{MORTY.id}/{item.id}"', body)
                self.assertNotIn('value="resend-Q1"', body)

    def test_a_sent_question_from_before_the_keeper_flag_waits_for_an_answer(self) -> None:
        status = change_page.DeliveryStatus(self.root / "reviews")
        sent = delivery_state.QuestionSendState.SENT
        _, attempt, saved = self.save_attempt_before_the_keeper_flag(
            status, sent, delivery_state.QuestionSendReceipt("sent", ""))
        with status.locked():
            self.assertEqual(change_page.question_delivery_view(status, saved).state, sent)
        state = list_page.saved_action_state(MORTY.id, attempt.source.item_id, status=status)
        self.assertEqual(state["waiting_for_answer"], "true")

    @unittest.skipUnless(shutil.which("google-chrome"), "Chrome is required for this browser test")
    def test_browser_clears_only_the_sent_draft_after_a_panel_refresh(self) -> None:
        _ = self.add("Check the item after a refresh", number=1)
        markup = self.render_card_fixture(self.root / "reviews", include_counts=False).decode()
        markup = markup.replace("function applyListSnapshot(fresh){",
            "window.applyListSnapshot=applyListSnapshot;\nfunction applyListSnapshot(fresh){", 1)
        for action, readonly, edit_after in (
            ("question", True, False),
            ("tell", False, False),
            ("question", False, True),
            ("tell", True, True),
        ):
            with self.subTest(action=action, readonly=readonly, edit_after=edit_after):
                self.browser_action_sequence("const [action,readonly,editAfter]="
                    + json.dumps([action, readonly, edit_after]) + r""";
 const key=row.dataset.key;
 const snapshot=new DOMParser().parseFromString(listSnapshot(),'text/html').querySelector('[data-list]');
 const item=page=>page.querySelector('[data-key="'+CSS.escape(key)+'"]');
 const detail=()=>recordDetails(item(document));
 const words=()=>detail().querySelector('textarea[name="words"]');
 const copy=()=>detail().querySelector('[data-review-draft]');
 const edit=(field,value)=>{field.value=value;field.dispatchEvent(new Event('input'));};
 const sent='Check the result.';
 const later=action==='tell' ? sent : 'Keep the later question.';
 edit(form.elements.words,sent);
 submit(action);
 if(editAfter && readonly){
  edit(form.elements.words,'One more edit.');
  edit(form.elements.words,later);
 }
 const missing=snapshot.cloneNode(true);
 item(missing).remove();
 applyListSnapshot(missing);
 check(item(document) && recordIsOpen(item(document))===(action==='tell'),
  'The refresh keeps the row until the server confirms its words.');
 const replacement=snapshot.cloneNode(true);
 item(replacement).dataset.detailRevision='replacement';
 if(readonly) item(replacement).querySelector('[data-feedback-form]').remove();
 applyListSnapshot(replacement);
 if(!recordIsOpen(item(document))) item(document).querySelector('.list-toggle').click();
 check((!readonly || !form.isConnected) && recordIsOpen(item(document)),
  'The refresh shows the replacement panel.');
 check((readonly ? copy() : words())?.value===sent,'The replacement shows the draft before the reply.');
 if(editAfter && !readonly) edit(words(),later);
 finishPost({item_state:'Working',unread:'false'});
 await flush();
 const expected=editAfter ? later : '';
 check(readonly ? (editAfter ? copy()?.value===expected : !copy()) : !copy() && words()?.value===expected,
  'The reply clears the sent draft and keeps later edits in the replacement.');
 item(snapshot).dataset.detailRevision='editable';
 applyListSnapshot(snapshot);
 check(!copy() && words()?.value===expected,'The editable panel uses the draft after the reply.');
""", add_item=False, reduced_motion=True, markup=markup)

        _ = the_list.add_ask(MORTY.id, "L1", kind=list_records.AskKind.CHOICE, target=OWNER.id,
            what="Which total?", why="Select a total.", config=False, requester=MORTY.id, source=MORTY.name,
            details=list_records.ChoiceDetails(("First", "Last"), "The team updates the totals."))
        markup = self.render_card_fixture(self.root / "reviews", include_counts=False).decode()
        self.browser_action_sequence(r"""
 const words=form.elements.words;
 words.value='Keep the first total.';
 words.dispatchEvent(new Event('input'));
 const original=submit('tell');
 check(words.getClientRects().length>0,'Keep the draft visible during Send.');
 finishPost({words_receipt:true,delivery:'check'});
 await flush();
 check(words.value==='Keep the first total.','Keep the draft until delivery.');
 finishWordsStatus({words_receipt:true,words_delivery:'unconfirmed',send_failure:'The sender has not confirmed delivery.'});
 await flush();
 check(!row.querySelector('[data-choice-failure]') && words.value==='Keep the first total.','A held message has no failure.');
 const again=submit('tell');
 check(again.id===original.id && requests.at(-1).get('action')==='retry-words','Send retries the saved words.');
 finishPost({words_receipt:true,words_delivery:'pending',delivery:'again'});
 await flush();
 finishWordsStatus({words_receipt:true,words_delivery:'failed',send_failure:'Delivery failed: sdlc',
  words_retry_preview:{words:words.value,recipients:['sdlc']}});
 await flush();
 const lines=()=>[...document.querySelectorAll('[data-choice-failure],[data-choice-alert]')].filter(line=>line.getClientRects().length);
 check(words.value==='Keep the first total.' && lines().length===1 && lines()[0].textContent.includes('sdlc'),
  'Keep the words and name the missing recipient once.');
 const retry=submit('tell');
 check(retry.id===original.id && requests.at(-1).get('action')==='retry-words','Send reuses the failed request.');
 finishPost({words_receipt:true,words_delivery:'delivered'});
 await flush();
 check(!words.value && !lines().length,'Delivery clears the draft and the failure.');
""", add_item=False, reduced_motion=True, markup=markup)

    @unittest.skipUnless(shutil.which("google-chrome"), "Chrome is required for this browser test")
    def test_a_failed_status_read_leaves_no_error_after_the_delivery(self) -> None:
        item = self.add("Check the totals", number=1)
        source = self.add("Read the linked item", number=2)
        _ = the_list.update(MORTY.id, source.id, {"related_to": (item.number,)}, source="morty")
        for linked in (False, True):
            with self.subTest(linked=linked):
                self.browser_action_sequence("const linked=" + json.dumps(linked) + r""";
 if(linked){
  refreshMarkup=listSnapshot();
  recordDetails(row).querySelector('[data-list-linked-card]').click();
 }
 const card=()=>linked ? document.querySelector('[data-list-linked-overlay] [data-list-item]') : row;
 const field=()=>recordDetails(card())?.querySelector('[data-feedback-form] textarea[name="words"]');
 await waitForAction(()=>card() && field());
 field().value='Keep the first total.';field().dispatchEvent(new Event('input'));
 submit('tell',field().form);
 const fields={};
 for(const name of ['keeper','id','request','token']) fields[name]=requests.at(-1).get(name);
 const saved={kind:'tell',fields,preview:{words:'Keep the first total.',recipients:['sdlc']},delivery:'again'};
 readback=()=>({complete:true,words_retries:[saved]});
 finishPost({words_receipt:true,delivery:'check'});await flush();
 const error=()=>document.body.innerText.includes('The saved words status is unavailable.');
 for(const read of [1,2]){
  await waitForAction(()=>wordsStatusRequests.length===read);
  finishWordsStatus(null);await flush();
  check(!error() && recordDetails(card()).innerText.includes('The sender has not confirmed delivery.'),
   'The page reads the status again and shows no error for read '+read+'.');
 }
 submit('tell',field().form);
 finishPost({words_receipt:true,words_delivery:'pending',delivery:'again'});
 await waitForAction(()=>wordsStatusRequests.length===3);
 finishWordsStatus(null);await flush();
 check(!error(),'A saved Retry shows no error of its status read.');
 submit('tell',field().form);
 finishPost({reason:'The server refused the Retry.'});await flush();
 check(card().innerText.includes('The server refused the Retry.'),'A refused Retry shows its error.');
 readback=()=>({complete:true,words_retries:[]});
 await waitForAction(()=>!field().value);
 check(!error(),'The card shows no error after the delivery.');
 if(linked) document.querySelector('[data-list-review-dialog]').close();
 else row.querySelector('.list-toggle').click();
 await flush();
 check(!error(),'The List shows no error after the card closes.');
 if(linked){
  const first=document.querySelector('[data-list] [data-number="1"]');
  first.querySelector('.list-toggle').click();
  await waitForAction(()=>recordDetails(first).querySelector('[data-feedback-form]'));
  check(!error(),'The item in the List shows no error.');
 }
""", add_item=False, reduced_motion=True, open_number=2 if linked else 1)

    @unittest.skipUnless(shutil.which("google-chrome"), "Chrome is required for this browser test")
    def test_list_shows_saved_actions_and_refreshes_until_delivery_ends(self) -> None:
        item = self.add("Own actions", number=1)
        self.check_studio_saved_actions(item)

    @unittest.skipUnless(shutil.which("google-chrome"), "Chrome is required for this browser test")
    def test_studio_proposal_ask_and_feedback_show_saved_words_and_later_updates(self) -> None:
        proposal = self.root / "P1.md"
        _ = proposal.write_text(
            "---\nstatus: open\ntags: [proposal]\nstage: backlog\nproposal_id: P1\n---\n"
            + "# Use smaller checks\n\nRun fewer checks.\n", encoding="utf-8")
        destination = decision_items.file_proposal(proposal, staff.snapshot(), OWNER.id)
        item = list_records.load(destination.keeper, f"L{destination.number}")
        self.assertEqual(list_records.item_type(item), list_records.ItemType.PROPOSAL)
        self.check_studio_saved_actions(item)

    def check_studio_saved_actions(self, item: list_records.ListItem) -> None:
        steps = r'''
 const detail=()=>document.querySelector('[data-record-inline-view] [data-record-inline-detail]');
 const list=()=>document.querySelector('[data-list]');
 const refresh=async()=>{
  dispatchEvent(new MessageEvent('message',{source:parent,origin:location.origin,data:'console-shown'}));
  await flush();
 };
 const html=detail().innerHTML,words='Check the logs.';
 const ask=ACTION==='question';
 form.elements.words.value=words;
 form.elements.words.dispatchEvent(new Event('input'));
 submit(ACTION);
 check(requests.at(-1).get('words')===words,'The request includes the words.');
 const body=words=>'<p>'+words+'</p>'+html;
 const fresh=(revision,words)=>{
  const page=list().cloneNode(true);
  const fresh=page.querySelector('[data-list-item]');
  fresh.dataset.detailRevision=revision;
  recordDetails(fresh).innerHTML=body(words);
  return studioFixtureMarkup(page);
 };
 const savedBody='Saved '+(ask ? 'question' : 'feedback')+': '+words;
 refreshMarkup=fresh('saved',savedBody);
 deliveryPending=true;
 const result={item_state:'Working',unread:'false',detail_revision:'saved',delivery_pending:true,delivery:'fixture-delivery'};
 if(!ask) result.detail_html=body(savedBody);
 finishPost(result);await flush();
 if(ask) await openItem();
 check(detail().textContent.includes(savedBody),'The confirmed save appears immediately.');
 const shown=list(),reads=pageReads;
 refreshMarkup=fresh('during','Delivery in progress.');
 await refresh();
 check(pageReads===reads+1 && list()!==shown && detail().textContent.includes('Delivery in progress.'),
  'A delivery refresh updates the open row.');
 refreshMarkup=fresh('after','Delivery ended.');
 deliveryPending=false;
 await refresh();
 check(pageReads===reads+2 && detail().textContent.includes('Delivery ended.'),
  'The next refresh applies the completed delivery result.');
 refreshMarkup=fresh('later','A new owner update.');
 await refresh();
 check(detail().textContent.includes('A new owner update.'),'A later owner update appears in the open row.');
'''
        for action in ("tell", "question"):
            with self.subTest(action=action):
                script = steps.replace("ACTION", json.dumps(action))
                self.browser_action_sequence(script, reduced_motion=True, add_item=False, open_number=item.number)

    def test_typed_words_name_the_alert_recipient_once_on_open_and_closed_rows(self) -> None:
        root = self.root / "reviews"
        item = self.add("Delivery notice")
        submission = list_page.submit(root, urlencode(self.fields(item, "tell", words="Check totals.")))
        with (patch.object(change_page, "send_to_staff", side_effect=OSError("Offline")),
              patch.object(list_page, "delivery_alert_targets", return_value=(DWIGHT.id,)),
              patch.object(change_page, "alert_delivery_failures", return_value=True)):
            list_page.deliver(submission)
        for closed in (False, True):
            with self.subTest(closed=closed):
                if closed:
                    _ = the_list.close(MORTY.id, item.id, "Done.", source=MORTY.name)
                    page = list_page.render_closed_rows(root)
                else:
                    page = self.render_card_fixture(root)
                cell = without_role_colors(page.decode().split('<td data-label="State">', 1)[1].split('</td>', 1)[0])
                self.assertEqual(cell.count(f"{DWIGHT.name} told"), 1, cell)
                self.assertEqual(cell.lower().count("not sent to "), 1, cell)
                self.assertIn(f"Not sent to {MORTY.name}.", cell)

    def test_newer_park_alert_precedes_a_typed_tell_on_open_and_closed_rows(self) -> None:
        root = self.root / "reviews"
        item = self.add("Delivery notice")
        tell = list_records.PageFeedback("a" * 32, "Check totals.", "alerted", DWIGHT.name,
                                         typed_words=True, failed_recipients=(MORTY.id,))
        park = list_records.PageFeedback("b" * 32, "Park until delivery.", "alerted", "sdlc", action="park")
        entries = tuple(list_records.ItemChange(NOW, notice, list_records.PAGE_SOURCE) for notice in (tell, park))
        store = list_records.item_store(MORTY.id)
        with store.locked():
            the_list.save_item(store, replace(item, log=(*item.log, *entries)))
        for closed in (False, True):
            with self.subTest(closed=closed), patch.object(the_list, "feedback_notice_time", return_value=NOW):
                if closed:
                    _ = the_list.close(MORTY.id, item.id, "Done.", source=MORTY.name)
                    page = list_page.render_closed_rows(root)
                else:
                    page = self.render_card_fixture(root)
                cell = without_role_colors(page.decode().split('<td data-label="State">', 1)[1].split('</td>', 1)[0])
                self.assertEqual(cell.count(f"not sent to {MORTY.name}; sdlc told, "), 1, cell)
                self.assertIn("13:00 EST", cell)
                self.assertNotIn(f"{DWIGHT.name} told", cell)
                self.assertEqual(cell.count(f"Not sent to {MORTY.name}."), 1, cell)

    def test_delivery_notices_color_staff_names_and_keep_the_recorded_words(self) -> None:
        item = self.add("Delivery notice")
        _ = the_list.update(MORTY.id, item.id, {"producer": DWIGHT.id}, source="morty")
        cases: tuple[tuple[list_records.PageFeedback, str | None, tuple[str, ...]], ...] = (
            (list_records.PageFeedback("request", "Words"), None, ()),
            (list_records.PageFeedback("request", "Words", "sent"), None, ()),
            (list_records.PageFeedback("request", "Words", action="read", recipient=DWIGHT.id), None, ()),
            (list_records.PageFeedback("request", "Words", action="read", recipient=MORTY.id), None, ()),
            (list_records.PageFeedback("request", "Words", "alerted", "sdlc"), "not sent to morty; sdlc told", ("morty", "sdlc")),
            (list_records.PageFeedback("request", "Words", "alerted", "<unknown>"), "not sent to morty; <unknown> told", ("morty",)),
            (list_records.PageFeedback("request", "Words", "alerted"), "not sent to morty; no showrunner for alert", ("morty",)),
        )
        for feedback, text, colored in cases:
            with (self.subTest(state=feedback.state, action=feedback.action, alerted_to=feedback.alerted_to),
                  patch.object(the_list, "feedback_notice_time", return_value=NOW),
                  patch.object(the_list, "feedback_requests", return_value={feedback.request: feedback})):
                body = self.render_card_fixture(self.root / "reviews").decode()
                cell = body.split('<td data-label="State">', 1)[1].split('</td>', 1)[0]
                if text is None:
                    self.assertNotIn('<small data-feedback-notice>', cell)
                    continue
                notice_html = cell.split('<small data-feedback-notice>', 1)[1].split('</small>', 1)[0]
                notice = ElementTree.fromstring('<small>' + notice_html + '</small>')
                self.assertEqual(''.join(notice.itertext()), text + ", 13:00 EST")
                self.assertEqual(tuple(span.text for span in notice.findall('span')), colored)

    @unittest.skipUnless(shutil.which("google-chrome"), "Chrome checks the open card.")
    def test_saved_words_lookup_keeps_an_unconfirmed_unpause_on_the_card(self) -> None:
        root = self.root / "reviews"
        item = self.add("Review the totals")
        with patch.object(change_page, "send_to_staff", return_value=change_page.DeliveryConfirmed()):
            list_page.deliver(list_page.submit(root, urlencode(self.fields(item, "tell", words="Check the totals."))))
        paused = the_list.update(MORTY.id, item.id, {"marks": frozenset({list_records.ItemMark.PAUSED})}, source="morty")
        with patch.object(change_page, "send_to_staff", side_effect=[OSError("offline"), change_page.DeliveryConfirmed()]):
            list_page.deliver(list_page.submit(root, urlencode(self.fields(paused, "unpause"))))
        fields = {key: [value] for key, value in self.fields(item, "read").items()}
        saved = list_page.saved_words_retries(root, root, fields)
        response = dict(complete=saved.complete, words_retries=saved.retries, missing=saved.missing)
        self.browser_action_sequence("""
 const reply=REPLY;
 let reads=0;
 readback=()=>{reads++;return reply;};
 row.querySelector('.list-toggle').click();await flush();
 row.querySelector('.list-toggle').click();await flush();await flush();
 check(reads>0,'Reopening the card reads the saved words.');
 check(recordDetails(row).querySelector('[data-choice-alert]')?.textContent==='Not sent to morty.',
  'Keep the failed Unpause when the Tell has arrived.');
 check(!recordDetails(row).querySelector('[data-words-retry]'),'Unpause has no typed words.');
""".replace("REPLY", json.dumps(response)), add_item=False)

    def test_timer_retries_only_the_missing_recipient_until_delivery(self) -> None:
        root = self.root / "reviews"
        list_settings.write_model(list_records.folder(MORTY.id), list_settings.Model.NEW)

        def retry() -> None:
            list_page.recover_goes(root)
            list_page.recover_notices(root)

        for action in ("tell", "park", "remove", "unpark", "unpause", "go", "choice", "no", "answer-question", "failed alert"):
            with self.subTest(action=action):
                item = self.add("Check the layout")
                target = DWIGHT if action in ("go", "choice", "no") else OWNER if action == "answer-question" else MORTY
                attempts: list[tuple[staff.StaffId, str, str]] = []
                alerts: list[str] = []
                offline = True

                def send(person: staff.StaffId, _sender: str, text: str, *, key: str, purpose: str = "") -> None:
                    if purpose == "alert":
                        alerts.append(key)
                        if action == "failed alert":
                            raise OSError("Alert offline")
                        return
                    attempts.append((person, text, key))
                    if person == target.id and offline:
                        raise OSError("Recipient offline")

                def row() -> str:
                    body = list_page.render_closed_rows(root) if action == "remove" else list_page.render(root)
                    return html.unescape(body.decode())

                with patch.object(change_page, "send_to_staff", side_effect=send), redirect_stderr(io.StringIO()):
                    if action in ("go", "choice", "no"):
                        kind = list_records.AskKind.CHOICE if action == "choice" else list_records.AskKind.GO
                        details = (list_records.ChoiceDetails(("Wide", "Narrow"), "Set the width.")
                                   if action == "choice" else list_records.NoGoDetails.LEGACY)
                        _ = the_list.add_ask(MORTY.id, item.id, kind=kind, target=target.id, what="Set the width.",
                                               why="Choose the layout.", config=False, requester=MORTY.id,
                                               source="morty", details=details)
                        ask, = list_records.load(MORTY.id, item.id).asks
                        token = list_page.signed_token(list_page.form_secret(root), MORTY.id, item.id,
                                                       go_ledger.token_prefix(ask.ask_id))
                        fields = dict(keeper=MORTY.id, id=item.id, ask=ask.ask_id, token=token, page="/console/list.html")
                        if action == "choice":
                            fields["answer"] = "Wide"
                        if action == "no":
                            closed = list_page.save_go_no(root, urlencode(fields))
                            self.assertEqual(list_page.deliver_go_no(closed), "The team did not receive No.")
                        else:
                            go_id, _ = list_page.save_go(root, root, urlencode(fields), "192.0.2.2")
                            _ = list_page.deliver_go(root, go_id)
                    else:
                        extra: dict[str, str] = {}
                        if action == "unpark":
                            item = the_list.park(MORTY.id, item.id, NOW + timedelta(days=1), source="morty")
                        elif action == "unpause":
                            item = the_list.update(MORTY.id, item.id, {"marks": frozenset({list_records.ItemMark.PAUSED})},
                                                   source="morty")
                        elif action == "answer-question":
                            question = the_list.ask_question(MORTY.id, item.id, OWNER, "Which layout?", waits=True, request="layout")
                            item = list_records.load(MORTY.id, item.id)
                            extra = dict(question_id=question.question_id, answer="words", words="Wide")
                        elif action == "tell":
                            extra = dict(words="Check the width.")
                        elif action in ("park", "failed alert"):
                            extra = dict(until="delivered")
                        fields = self.fields(item, "park" if action == "failed alert" else action, **extra)
                        list_page.deliver(list_page.submit(root, urlencode(fields)))
                    first, = (call for call in attempts if call[0] == target.id)
                    self.assertEqual(len(alerts), 1)
                    line = f"Not sent to {target.name}."
                    self.assertIn(line, row())
                    saved = list_records.load(MORTY.id, item.id)
                    attempts.clear()
                    retry()
                    self.assertEqual(attempts, [first])
                    self.assertEqual(alerts, [alerts[0]] * (2 if action == "failed alert" else 1))
                    self.assertEqual(list_records.load(MORTY.id, item.id), saved)
                    self.assertIn(line, row())
                    if action in ("remove", "unpark"):
                        with patch.object(change_page, "send_to_staff", return_value=change_page.DeliveryUnconfirmed()):
                            retry()
                        self.assertEqual(list_records.load(MORTY.id, item.id), saved)
                        self.assertIn(line, row())
                    if action == "no":
                        remaining = staff.StaffSnapshot(tuple(person for person in staff.snapshot().rows if person.id != target.id))
                        with patch.object(staff, "snapshot", return_value=remaining):
                            retry()
                            self.assertIn(line, row())
                        self.assertEqual(attempts, [first])
                        self.assertEqual(len(alerts), 1)
                    offline = False
                    attempts.clear()
                    retry()
                    self.assertEqual(attempts, [first])
                    self.assertNotIn(line, row())
                    attempts.clear()
                    retry()
                    self.assertEqual(attempts, [])

    def test_timer_checks_the_held_copy_until_delivery(self) -> None:
        from scripts.message.send import key_window_skip_reason

        root = self.root / "reviews"
        _ = write_config_fixture(self.root / "config/send.conf")
        waiting = f"SKIPPED: {send_result.ONE_COPY_WAITS}\n{send_result.HANDOFF_HEADER}queued"
        queued = "QUEUED: waiting"
        kept = "KEPT: held"
        lost = kept + "\n" + send_result.NOT_ARRIVED_HEADER + "The first copy expired."
        late = waiting + "\n" + send_result.NOT_ARRIVED_HEADER + "The retry deadline passed."
        for action in ("park", "tell", "follower-start"):
            for steps in (((queued, False),), ((queued, False), (waiting, False)), ((kept, False), (waiting, False)),
                          ((queued, False), (waiting, False), (lost, True), (waiting, True)),
                          ((queued, False), (late, True), (late, True)),
                          (("SKIPPED: " + send_result.ONE_COPY_WAITS, False),
                           ("SKIPPED: " + send_result.HANDOFF_UNREAD, False))):
                with self.subTest(action=action, steps=steps):
                    item = self.add("Check the held copy", owner=MORTY.id)
                    fields: dict[str, str] = {}
                    if action == "follower-start":
                        request = key = f"list-follower:{MORTY.id}:{item.id}:{uuid4().hex}"
                        _ = the_list.save_feedback(MORTY.id, item.id, list_records.PageFeedback(
                            key, "The item can start.", action="follower-start", recipient=MORTY.id))
                    else:
                        fields = self.fields(item, action, **({"until": "delivered"} if action == "park"
                                                              else {"words": "Check the total."}))
                        _ = list_page.submit(root, urlencode(fields))
                        source = list_records.folder(MORTY.id) / f"{item.id}.md"
                        request = fields["request"]
                        key = change_page.review_delivery_key(source, item.id, request)
                    arrived = "SKIPPED: " + key_window_skip_reason(key, MORTY.id, "12:00", 5)
                    if len(steps) == 1:
                        arrived = "SKIPPED: postmaster confirmed delivery of entry fixture"
                    for output, missing in (*steps, (arrived, False)):
                        result = subprocess.CompletedProcess(["send.py"], 1 if output == queued else 0, output + "\n", "")
                        with (patch("scripts.message.session_send.subprocess.run", return_value=result) as wire,
                              patch.object(change_page, "alert_delivery_failures") as alert):
                            list_page.recover_notices(root)
                            alert.assert_not_called()
                            wire.assert_called_once()
                            argv = cast(list[str], wire.call_args.args[0])
                            self.assertIn("--review-delivery", argv)
                            self.assertEqual(argv[argv.index("--key") + 1], key)
                        notices = the_list.feedback_requests(list_records.load(MORTY.id, item.id))
                        if output == arrived and action == "follower-start":
                            self.assertNotIn(request, notices)
                        else:
                            self.assertEqual(notices[request].state, "sent" if output == arrived else "pending")
                            self.assertEqual(notices[request].failed_recipients, (MORTY.id,) if missing else ())
                        self.assertEqual("Not sent to morty." in list_page.render(root).decode(), missing)
                        if action == "tell" and (late, True) in steps:
                            card = list_page.saved_words_retries(root, root, {k: [v] for k, v in fields.items()})
                            self.assertEqual(card.missing, ("morty",) if missing else ())
                    with patch("scripts.message.session_send.subprocess.run") as wire:
                        list_page.recover_notices(root)
                        wire.assert_not_called()

    def test_timer_reports_a_bad_first_read(self) -> None:
        errors = io.StringIO()
        with (patch.object(list_page, "_records_for_feedback_recovery", side_effect=KeyError("missing index")),
              redirect_stderr(errors)):
            list_page.recover_notices(self.root / "reviews")
        self.assertIn("missing index", errors.getvalue())

    def test_timer_continues_after_an_item_error(self) -> None:
        root = self.root / "reviews"
        for number in range(4):
            item = self.add(f"Check item {number}")
            _ = the_list.save_feedback(MORTY.id, item.id, list_records.PageFeedback(uuid4().hex, "Check this."))
        items: list[str] = []

        def deliver(delivery: list_page.ListFeedbackDelivery) -> None:
            items.append(delivery.identity)
            if len(items) == 1:
                raise staff.StaffRefused("No staff")
            if len(items) == 2:
                raise RuntimeError("No route")
            if len(items) == 3:
                raise KeyError("No item")
            list_page.deliver(delivery)

        errors = io.StringIO()
        with patch.object(change_page, "send_to_staff", return_value=change_page.DeliveryConfirmed()), redirect_stderr(errors):
            list_page.recover_notices(root, send_notice=deliver)
        self.assertEqual(len(items), 4)
        for reason in ("No staff", "No route", "No item"):
            self.assertIn(reason, errors.getvalue())
        for index, identity in enumerate(items):
            notice, = the_list.feedback_requests(list_records.load(MORTY.id, identity)).values()
            self.assertEqual((notice.state, notice.failed_recipients), ("sent" if index == 3 else "pending", ()))

    def test_timer_keeps_the_name_when_the_recipient_leaves_the_staff(self) -> None:
        root = self.root / "reviews"
        _ = write_config_fixture(conf.path("send"), "delivery_copy_limit=3\n")
        for start, after_stop in ((True, False), (False, False), (False, True)):
            # The words go to the producer, so the name stays only when the producer left too.
            members = staff.StaffSnapshot((MORTY,) if start else (DWIGHT,))
            with self.subTest(start=start, after_stop=after_stop):
                item = self.add("Check the notice")
                key = f"list-follower:{MORTY.id}:{item.id}:{uuid4().hex}" if start else uuid4().hex
                _ = the_list.save_feedback(MORTY.id, item.id, list_records.PageFeedback(
                    key, "Check this.", action="follower-start" if start else "tell",
                    recipient=OWNER.id, typed_words=after_stop, recipient_names=((OWNER.id, OWNER.name),)))
                if after_stop:
                    with (patch.object(change_page, "send_to_staff", return_value=change_page.DeliveryUnconfirmed(stopped=True)),
                          patch("scripts.message.send.review_copies", return_value=0),
                          patch.object(change_page, "alert_delivery_failures") as initial):
                        list_page.deliver(list_page.ListFeedbackDelivery(MORTY.id, item.id, key))
                        initial.assert_not_called()
                before = len(list_records.load(MORTY.id, item.id).log)
                with (patch.object(staff, "snapshot", return_value=members),
                      patch.object(change_page, "alert_delivery_failures", return_value=after_stop) as alert,
                      patch.object(unrouted_alert, "message_outcome") as send,
                      redirect_stderr(io.StringIO()) as errors, unrouted_alert.list_timer_sends()):
                    for _ in range(3):
                        list_page.recover_notices(root)
                        notice = the_list.feedback_requests(list_records.load(MORTY.id, item.id))[key]
                        if after_stop:
                            self.assertEqual(alert.call_count, 1)
                            self.assertEqual(notice_alerts.read(root / notice_alerts.FOLDER / notice_alerts.filename(
                                change_page.review_delivery_key(list_records.folder(MORTY.id) / f"{item.id}.md", item.id, key), OWNER.id)).stops, 0)
                        self.assertEqual(notice.failed_recipients, (OWNER.id,))
                        self.assertIn("Not sent to sdlc.", list_page.render(root).decode())
                send.assert_not_called()
                self.assertEqual(alert.call_count, 1 if after_stop else 3)
                self.assertLessEqual(len(list_records.load(MORTY.id, item.id).log) - before, 1)
                self.assertLessEqual(len(errors.getvalue().splitlines()), 1, errors.getvalue())
                with patch.object(change_page, "send_to_staff", return_value=change_page.DeliveryConfirmed()):
                    list_page.recover_notices(root)

    def test_words_go_to_the_producer_when_the_recipient_left_the_staff(self) -> None:
        root = self.root / "reviews"
        held = change_page.DeliveryUnconfirmed(held=True, not_arrived="No receipt.")
        arrived = change_page.DeliveryConfirmed()

        class Stopped(BaseException):
            """The process ends."""

        # Each turn has the producer's result, the people who get a send, whether the name shows, and the alerts so far.
        cases: dict[str, tuple[tuple[staff.StaffId, ...], list[tuple[
            change_page.DeliveryOutcome | type[Stopped], list[staff.StaffId], bool, int]]]] = {
            "producer waits": ((OWNER.id,), [(held, [MORTY.id], True, 0), (arrived, [MORTY.id], False, 0), (arrived, [], False, 0)]),
            "producer is a recipient": ((OWNER.id, MORTY.id), [(held, [MORTY.id], True, 0), (arrived, [MORTY.id], False, 0)]),
            "stop between the sends": ((DWIGHT.id, OWNER.id), [(Stopped, [DWIGHT.id, MORTY.id], False, 0),
                                                              (arrived, [DWIGHT.id, MORTY.id], False, 0), (arrived, [], False, 0)]),
            "producer stopped": ((DWIGHT.id, OWNER.id), [
                (change_page.DeliveryUnconfirmed(stopped=True), [DWIGHT.id, MORTY.id], True, 1), (arrived, [MORTY.id], False, 1)]),
        }
        for case, (people, turns) in cases.items():
            with self.subTest(case=case):
                item = self.add("Check the notice")
                key = uuid4().hex
                _ = the_list.save_feedback(MORTY.id, item.id, list_records.PageFeedback(
                    key, "Check this.", action="tell", recipient=people[0], additional_recipients=people[1:],
                    typed_words=True, recipient_names=((OWNER.id, OWNER.name),)))
                sent: dict[staff.StaffId, set[str]] = {}
                with (patch.object(staff, "snapshot", return_value=staff.StaffSnapshot((MORTY, DWIGHT))),
                      patch.object(change_page, "alert_delivery_failures", return_value=True) as alert,
                      redirect_stderr(io.StringIO())):
                    for producer, calls, missing, alerts in turns:

                        def send(person: staff.StaffId, _sender: str, message: str, **options: str) -> change_page.DeliveryOutcome:
                            sent.setdefault(person, set()).add(options["key"] + message)
                            if person != MORTY.id:
                                return arrived
                            if not isinstance(producer, change_page.DeliveryUnconfirmed | change_page.DeliveryConfirmed):
                                raise Stopped
                            return producer

                        with patch.object(change_page, "send_to_staff", side_effect=send) as wire:
                            if producer is Stopped:
                                with self.assertRaises(Stopped):
                                    list_page.recover_notices(root)
                            else:
                                list_page.recover_notices(root)
                        self.assertEqual([call.args[0] for call in wire.call_args_list], calls)
                        self.assertEqual("Not sent to sdlc" in list_page.render(root).decode(), missing)
                        self.assertEqual(alert.call_count, alerts)
                notice = the_list.feedback_requests(list_records.load(MORTY.id, item.id))[key]
                self.assertEqual((notice.state, notice.failed_recipients), ("sent", ()))
                self.assertNotIn(OWNER.id, notice.confirmed_recipients)
                self.assertIn(MORTY.id, notice.confirmed_recipients)
                self.assertTrue(all(len(messages) == 1 for messages in sent.values()), "A repeat keeps its key and its text.")
                message, = sent[MORTY.id]
                self.assertIn("Check this.", message)
                self.assertEqual("Left the staff: sdlc." in message, MORTY.id not in people)
                if people[0] == OWNER.id:
                    self.assertRegex(re.sub("<[^>]+>", "", list_page.render(root).decode()), r"morty has your words since \S")
                _ = the_list.close(MORTY.id, item.id, "Done.", source="morty")
        for action in ("tell", "moved-form", "scheduled-assignee", "start-assignment"):
            with self.subTest(action=action):
                item = self.add("Check the words")
                _ = the_list.add_ask(MORTY.id, item.id, kind=list_records.AskKind.CHOICE, target=OWNER.id, what="Set the width.",
                                     why="Choose the layout.", config=False, requester=MORTY.id, source="morty",
                                     details=list_records.ChoiceDetails(("Wide", "Narrow"), "Set the width."))
                choice, = list_records.load(MORTY.id, item.id).asks
                _ = the_list.save_feedback(MORTY.id, item.id, list_records.PageFeedback(
                    uuid4().hex, "Use the wide view.", action=action, recipient=OWNER.id, typed_words=action == "tell",
                    choice_ids=(choice.ask_id,)))
                with (patch.object(staff, "snapshot", return_value=staff.StaffSnapshot((MORTY, DWIGHT))),
                      patch.object(change_page, "alert_delivery_failures", return_value=True),
                      patch.object(change_page, "send_to_staff", return_value=arrived) as wire, redirect_stderr(io.StringIO())):
                    list_page.recover_notices(root)
                words = [cast(str, call.args[2]) for call in wire.call_args_list if call.args[0] == MORTY.id]
                self.assertEqual(len(words), int(action != "start-assignment"), "A start notice holds no words of nate.")
                self.assertTrue(all("Use the wide view." in text for text in words))
                self.assertEqual([f"withdraw-ask {item.id} --ask {choice.ask_id}" in text for text in words],
                                 [action == "tell"] * len(words), "Only typed words keep the choices that they can answer.")
                _ = the_list.close(MORTY.id, item.id, "Done.", source="morty")
        with self.subTest("The alert goes past a producer who gets no message."):
            members = staff.StaffSnapshot((MORTY, DWIGHT))
            item = replace(self.add("Check the alert"), producer=DWIGHT.id)
            left = change_page.DeliveryFailure(OWNER.id, "Name unavailable")
            with patch.object(change_page, "send_to_staff", return_value=change_page.DeliveryUnconfirmed(stopped=True)):
                failures, _ = list_page.forward_to_producer(DWIGHT.id, "Check this.", uuid4().hex, members, (OWNER.id,), [left])
            self.assertEqual([failure.recipient for failure in failures], [DWIGHT.id, OWNER.id])
            self.assertEqual(list_page.delivery_alert_targets(MORTY.id, item, members, failures), (MORTY.id,))
        with self.subTest("A staff read that missed a row proves no absence."):
            item = self.add("Check the present reader")
            _ = the_list.save_feedback(MORTY.id, item.id, list_records.PageFeedback(
                uuid4().hex, "Check this.", action="tell", recipient=OWNER.id, typed_words=True))
            partial = staff.StaffSnapshot((MORTY, DWIGHT), completeness=staff.StaffCompleteness.INCOMPLETE)
            reached: list[staff.StaffId] = []

            def reach(person: staff.StaffId, _sender: str, _message: str, **_options: str) -> change_page.DeliveryOutcome:
                reached.append(person)
                return arrived

            with (patch.object(staff, "snapshot", return_value=partial), patch.object(change_page, "send_to_staff", side_effect=reach),
                  patch.object(change_page, "alert_delivery_failures", return_value=True), redirect_stderr(io.StringIO())):
                list_page.recover_notices(root)
            self.assertNotIn(MORTY.id, reached)
            notice, = the_list.feedback_requests(list_records.load(MORTY.id, item.id)).values()
            self.assertNotIn(OWNER.id, notice.confirmed_recipients)
            with (patch.object(staff, "snapshot", return_value=staff.StaffSnapshot((MORTY, DWIGHT, OWNER))),
                  patch.object(change_page, "send_to_staff", side_effect=reach), redirect_stderr(io.StringIO())):
                list_page.recover_notices(root)
            self.assertEqual(reached[-1:], [OWNER.id], "The reader gets the words at the next complete read.")

    def test_a_page_send_has_the_limit_of_the_timer(self) -> None:
        item = self.add("Check the limit", owner=MORTY.id)
        _ = write_config_fixture(conf.path("send"), "delivery_copy_limit=3\ndelivery_timeout=40\ncaller_margin_seconds=15\n")
        notice = list_records.PageFeedback(uuid4().hex, "Check the total.", recipient=MORTY.id, typed_words=True)
        _ = the_list.save_feedback(MORTY.id, item.id, notice)
        wire = mock.Mock(side_effect=subprocess.TimeoutExpired("send.py", 55))
        with patch.object(session_send, "subprocess", mock.Mock(run=wire, TimeoutExpired=subprocess.TimeoutExpired)):
            for count in (1, 2):
                list_page.deliver(list_page.ListFeedbackDelivery(MORTY.id, item.id, notice.request))
                self.assertEqual(wire.call_count, count)
        self.assertEqual({cast(float, call.kwargs["timeout"]) for call in wire.call_args_list}, {55})
        saved = the_list.feedback_requests(list_records.load(MORTY.id, item.id))[notice.request]
        self.assertEqual((saved.state, saved.failed_recipients), ("pending", (MORTY.id,)))
        root = self.root / "reviews"
        question = list_page.submit(root, urlencode(self.fields(list_records.load(MORTY.id, item.id), "question", words="Which check is next?")),
                                    change_page.DeliveryStatus(root))
        wire.reset_mock()
        with patch.object(session_send, "subprocess", mock.Mock(run=wire, TimeoutExpired=subprocess.TimeoutExpired)):
            list_page.deliver(question)
        self.assertEqual({cast(float, call.kwargs["timeout"]) for call in wire.call_args_list}, {55})

    def test_start_names_the_owner_after_an_unconfirmed_send(self) -> None:
        item = self.add("Check the start", owner=MORTY.id)
        key = f"list-follower:{MORTY.id}:{item.id}:{uuid4().hex}"
        notice = the_list.save_feedback(MORTY.id, item.id, list_records.PageFeedback(
            key, "Start now.", action="follower-start", recipient=MORTY.id))
        _ = write_config_fixture(conf.path("send"), "delivery_copy_limit=3\n")
        stopped = subprocess.TimeoutExpired("send.py", 55)
        exhausted = subprocess.CompletedProcess([], 6, "RETRY: waiting\nSEND_NOT_ARRIVED: limit", "")
        wire = mock.Mock(side_effect=[stopped, stopped, stopped, exhausted, stopped, stopped, stopped, stopped, stopped,
                                      subprocess.CompletedProcess([], 0, "SENT: ok", "")])
        with (patch.object(session_send, "subprocess", mock.Mock(run=wire, TimeoutExpired=subprocess.TimeoutExpired)),
              patch("scripts.message.send.read_key_states", return_value={}) as reads,
              patch("scripts.message.send.set_list_alert") as mark,
              patch("scripts.message.send.review_copies", side_effect=[1, 2, 3] + [0] * 10) as copies,
              patch.object(change_page, "alert_delivery_failures", side_effect=[False, True]) as alert,
              unrouted_alert.list_timer_sends()):
            for turn, (count, alerts) in enumerate(((1, 0), (2, 0), (3, 1), (0, 1), (1, 1), (2, 1), (3, 2), (4, 2), (5, 2))):
                reads.reset_mock()
                the_list.deliver_start_notice(MORTY.id, item.id, notice)
                saved = the_list.feedback_requests(list_records.load(MORTY.id, item.id))[key]
                self.assertEqual((saved.state, saved.failed_recipients), ("pending", () if turn < 2 else (MORTY.id,)))
                self.assertEqual(reads.call_count, int(turn != 3))
                self.assertEqual(mark.called, turn >= 6)
                path = self.root / "reviews" / notice_alerts.FOLDER / notice_alerts.filename(key, MORTY.id)
                self.assertEqual(notice_alerts.read(path).stops, count)
                self.assertEqual(alert.call_count, alerts)
            copies.assert_called_with(key, f"staff:{MORTY.id}", states={})
            self.assertEqual(alert.call_args_list[0].kwargs["attempt"], alert.call_args_list[1].kwargs["attempt"])
            the_list.deliver_start_notice(MORTY.id, item.id, notice)
            self.assertNotIn(key, the_list.feedback_requests(list_records.load(MORTY.id, item.id)))

    def test_each_send_result_ends_or_keeps_the_start_notice(self) -> None:
        kept, failed = ("pending", False), ("pending", True)
        results: dict[str, tuple[int, str, tuple[str, bool]]] = {
            "sent": (0, "SENT: ok", ("ended", False)),
            "arrived copy": (0, "SKIPPED: key '{key}' last sent to Owner at 09:25, inside its window", ("ended", False)),
            "waiting copy": (0, "SKIPPED: key '{key}' last sent to Owner at 09:25, inside its window\nSEND_HANDOFF: batch", kept),
            "stopped copy": (0, "SKIPPED: key '{key}' last sent to Owner at 09:25, inside its window\nSEND_NOT_ARRIVED: limit", kept),
            "kept": (0, "KEPT: saved for the batch", kept),
            "queued": (1, "QUEUED: Owner is away", kept),
            "no answer": (1, "", kept),
            "refused": (2, "REFUSED: Owner cannot receive messages", failed),
            "failed": (3, "FAILED: no route", failed),
        }
        for name, (code, output, expected) in results.items():
            with self.subTest(result=name):
                item = self.add("Check the start", owner=MORTY.id)
                key = f"list-follower:{MORTY.id}:{item.id}:{uuid4().hex}"
                notice = the_list.save_feedback(MORTY.id, item.id, list_records.PageFeedback(
                    key, "Start now.", action="follower-start", recipient=MORTY.id))

                def deliver(code: int, output: str) -> tuple[str, bool]:
                    result = subprocess.CompletedProcess([], code, output.format(key=key), "")
                    with (patch.object(session_send, "subprocess",
                                       mock.Mock(run=mock.Mock(return_value=result), TimeoutExpired=subprocess.TimeoutExpired)),
                          patch.object(change_page, "alert_delivery_failures", return_value=True),
                          redirect_stderr(io.StringIO()) as errors):
                        the_list.deliver_start_notice(MORTY.id, item.id, notice)
                    saved = the_list.feedback_requests(list_records.load(MORTY.id, item.id)).get(key)
                    return saved.state if saved else "ended", " failed. " in errors.getvalue()

                self.assertEqual(deliver(code, output), expected)
                self.assertEqual(deliver(0, "SENT: ok"), ("ended", False))

    def test_stop_alert_has_a_separate_key_from_the_hard_failure(self) -> None:
        _ = write_config_fixture(conf.path("send"), "delivery_copy_limit=3\n")
        root = self.root / "reviews"
        item = self.add("Check the alert key")
        stopped = change_page.DeliveryUnconfirmed(stopped=True)
        hard = OSError("offline")
        for events, expected in (
            ([hard, stopped, stopped, stopped, hard, stopped, stopped, stopped], [1] * 8),
            ([stopped, stopped, stopped, stopped, hard, hard], [0, 0, 1, 1, 2, 2]),
        ):
            notice = list_records.PageFeedback(uuid4().hex, "Check the text.", recipient=OWNER.id, typed_words=True)
            _ = the_list.save_feedback(MORTY.id, item.id, notice)
            with (self.subTest(expected=expected), patch("scripts.message.send.review_copies", return_value=0),
                  patch.object(change_page, "send_to_staff", side_effect=[*events, change_page.DeliveryConfirmed()]),
                  patch.object(change_page, "alert_delivery_failures", return_value=True) as alert):
                for count in [*expected, expected[-1]]:
                    list_page.recover_notices(root)
                    self.assertEqual(alert.call_count, count)
                self.assertEqual(len({call.kwargs["attempt"] for call in alert.call_args_list}), expected[-1])

    def test_the_alert_for_a_reader_who_left_goes_past_a_producer_without_the_answer(self) -> None:
        root = self.root / "reviews"
        item = self.add("Check the answer")
        with patch.object(staff, "authority_snapshot", return_value=staff.snapshot()):
            _ = the_list.move_open_producer(MORTY.id, item.id, MORTY.id, DWIGHT.id, source="morty")
        _ = the_list.add_ask(MORTY.id, item.id, kind=list_records.AskKind.CHOICE, target=OWNER.id, what="Set the width.",
                             why="Choose the layout.", config=False, requester=MORTY.id, source="morty",
                             details=list_records.ChoiceDetails(("Wide", "Narrow"), "Set the width."))
        ask, = list_records.load(MORTY.id, item.id).asks
        token = list_page.signed_token(list_page.form_secret(root), MORTY.id, item.id, go_ledger.token_prefix(ask.ask_id))
        go_id, _ = list_page.save_go(root, root, urlencode(dict(
            keeper=MORTY.id, id=item.id, ask=ask.ask_id, token=token, page="/console/list.html",
            answer="Wide", words="Use the wide view.")), "192.0.2.2")
        with (patch.object(staff, "snapshot", return_value=staff.StaffSnapshot((MORTY, DWIGHT))),
              patch.object(change_page, "send_to_staff", side_effect=OSError("Offline")),
              patch.object(change_page, "alert_delivery_failures", return_value=True) as alert):
            self.assertIsInstance(list_page.deliver_go(root, go_id, retry_words=True), change_page.FailedDelivery)
        self.assertEqual({failure.recipient for call in alert.call_args_list
                          for failure in cast(list[change_page.DeliveryFailure], call.args[0])}, {DWIGHT.id, OWNER.id})
        self.assertEqual({call.kwargs["recipients"] for call in alert.call_args_list}, {(MORTY.id,)})

    def test_the_producer_learns_one_time_that_the_reader_of_a_go_or_an_answer_left(self) -> None:
        root = self.root / "reviews"
        gone = staff.StaffSnapshot((MORTY,))
        for kind in (list_records.AskKind.GO, list_records.AskKind.CHOICE):
            for words in ("", "Keep the notes."):
                with self.subTest(kind=kind, words=words):
                    item = self.add("Check the reader")
                    details = (list_records.ChoiceDetails(("Wide", "Narrow"), "Set the width.")
                               if kind is list_records.AskKind.CHOICE else list_records.NoGoDetails.LEGACY)
                    _ = the_list.add_ask(MORTY.id, item.id, kind=kind, target=OWNER.id, what="Set the width.",
                                         why="Choose the layout.", config=False, requester=MORTY.id, source="morty", details=details)
                    ask, = list_records.load(MORTY.id, item.id).asks
                    token = list_page.signed_token(list_page.form_secret(root), MORTY.id, item.id, go_ledger.token_prefix(ask.ask_id))
                    fields = dict(keeper=MORTY.id, id=item.id, ask=ask.ask_id, token=token, page="/console/list.html", words=words)
                    if kind is list_records.AskKind.CHOICE:
                        fields["answer"] = "Wide"
                    go_id, _ = list_page.save_go(root, root, urlencode(fields), "192.0.2.2")

                    def send(person: staff.StaffId, *_args: object, **_options: object) -> change_page.DeliveryOutcome:
                        return (change_page.DeliveryConfirmed() if person == MORTY.id
                                else change_page.DeliveryUnconfirmed(held=True, not_arrived="No receipt."))

                    def shown() -> str:
                        entry = list_page.ListRecord(MORTY.id, list_records.load(MORTY.id, item.id))
                        return list_page.ask_boxes(entry, "secret", staff_names.StaffNames(gone),
                                                   list_page.AnswerLinks(MORTY.id, list_page.ListLinks.empty(MORTY.id), 0))

                    with (patch.object(change_page, "send_to_staff", side_effect=send),
                          patch.object(change_page, "alert_delivery_failures", return_value=True)):
                        _ = list_page.deliver_go(root, go_id, retry_words=True)
                    self.assertEqual(go_ledger.read(root, go_id)["sent"], {OWNER.id: False, MORTY.id: True})
                    with (patch.object(staff, "snapshot", return_value=gone),
                          patch.object(change_page, "send_to_staff", side_effect=OSError("offline")),
                          patch.object(change_page, "alert_delivery_failures", return_value=True) as alert):
                        self.assertIsInstance(list_page.deliver_go(root, go_id, retry_words=True), change_page.FailedDelivery)
                        alert.assert_called()
                    with (patch.object(staff, "snapshot", return_value=gone),
                          patch.object(change_page, "send_to_staff", return_value=change_page.DeliveryConfirmed()) as wire,
                          patch.object(change_page, "alert_delivery_failures") as alert):
                        for _ in range(2):
                            self.assertEqual(list_page.deliver_go(root, go_id, retry_words=True), change_page.DeliveryConfirmed())
                        alert.assert_not_called()
                    self.assertEqual([call.args[0] for call in wire.call_args_list], [MORTY.id])
                    text = cast(str, wire.call_args_list[0].args[2])
                    self.assertIn(f"Left the staff: {OWNER.name}.", text)
                    self.assertEqual("Open a new ask" in text, kind is list_records.AskKind.GO)
                    self.assertIn(words or "Set the width.", text)
                    if kind is list_records.AskKind.GO:
                        self.assertNotIn("Go sent to", shown())
        with self.subTest("The reader left after the Go arrived."):
            item = self.add("Keep the line")
            ask = the_list.add_ask(MORTY.id, item.id, kind=list_records.AskKind.GO, target=OWNER.id, what="Run it.",
                                   why="It needs approval.", config=False, requester=MORTY.id, source="morty")
            token = list_page.signed_token(list_page.form_secret(root), MORTY.id, item.id, go_ledger.token_prefix(ask.ask_id))
            go_id, _ = list_page.save_go(root, root, urlencode(dict(keeper=MORTY.id, id=item.id, ask=ask.ask_id, token=token,
                                                                    page="/console/list.html")), "192.0.2.2")
            with patch.object(change_page, "send_to_staff", return_value=change_page.DeliveryConfirmed()):
                self.assertEqual(list_page.deliver_go(root, go_id), change_page.DeliveryConfirmed())
            entry = list_page.ListRecord(MORTY.id, list_records.load(MORTY.id, item.id))
            self.assertIn("Go sent to", list_page.ask_boxes(entry, "secret", staff_names.StaffNames(gone),
                                                   list_page.AnswerLinks(MORTY.id, list_page.ListLinks.empty(MORTY.id), 0)))

    def saved_go(self, root: Path, kind: list_records.AskKind = list_records.AskKind.GO) -> tuple[list_records.ListItem, str, Path]:
        """Save one Go for OWNER. The result has the item, the Go id and the alert file."""
        item = self.add("Check the Go")
        details = (list_records.ChoiceDetails(("Wide", "Narrow"), "Set the width.")
                   if kind is list_records.AskKind.CHOICE else list_records.NoGoDetails.LEGACY)
        _ = the_list.add_ask(MORTY.id, item.id, kind=kind, target=OWNER.id, what="Set the width.", why="Choose the layout.",
                             config=False, requester=MORTY.id, source="morty", details=details)
        ask, = list_records.load(MORTY.id, item.id).asks
        token = list_page.signed_token(list_page.form_secret(root), MORTY.id, item.id, go_ledger.token_prefix(ask.ask_id))
        fields = dict(keeper=MORTY.id, id=item.id, ask=ask.ask_id, token=token, page="/console/list.html")
        if kind is list_records.AskKind.CHOICE:
            fields["answer"] = "Wide"
        go_id, _ = list_page.save_go(root, root, urlencode(fields), "192.0.2.2")
        source = list_records.folder(MORTY.id) / f"{item.id}.md"
        key = change_page.review_delivery_key(source, item.id, go_id)
        return item, go_id, root / notice_alerts.FOLDER / notice_alerts.filename(key, OWNER.id)

    def test_go_reports_an_ended_group_once_until_the_receipt(self) -> None:
        root = self.root / "reviews"
        _ = write_config_fixture(conf.path("send"), "delivery_copy_limit=3\n")
        for kind in (list_records.AskKind.GO, list_records.AskKind.CHOICE):
            for case in ("ended", "stopped", "refused after stop", "saved copy", "owner left"):
                stopped = case != "ended"
                with self.subTest(kind=kind, case=case):
                    item, go_id, path = self.saved_go(root, kind)
                    missing = (change_page.DeliveryUnconfirmed(stopped=True) if stopped else
                               change_page.DeliveryUnconfirmed(held=True, not_arrived="No receipt."))

                    def send(person: staff.StaffId, *_args: object, **_options: object) -> change_page.DeliveryOutcome:
                        if person == OWNER.id and case == "refused after stop" and turn > 1:
                            raise OSError("The sender refused the Go.")
                        return missing if person == OWNER.id else change_page.DeliveryConfirmed()

                    with (patch.object(change_page, "send_to_staff", side_effect=send) as wire,
                          patch("scripts.message.send.review_copies", return_value=0) as copies,
                          patch.object(change_page, "alert_delivery_failures", return_value=case != "refused after stop") as alert,
                          patch.object(the_list, "log_go_not_delivered", wraps=the_list.log_go_not_delivered) as log):
                        active = staff.snapshot()
                        for turn in range(1, 5):
                            left = case == "owner left" and turn > 1
                            copies.return_value = int(case == "saved copy" and turn == 2)
                            with patch.object(staff, "snapshot", return_value=staff.StaffSnapshot((MORTY,)) if left else active):
                                _ = list_page.deliver_go(root, go_id, retry_words=True)
                            self.assertIsInstance(list_page.go_words_status(root, go_id),
                                                  change_page.DeliveryConfirmed if left else change_page.FailedDelivery)
                            self.assertIs(go_ledger.read(root, go_id)["sent"][OWNER.id], left, "The producer knows that the owner left.")
                            if case in ("refused after stop", "owner left"):
                                self.assertEqual(alert.call_count, turn - 1 if case == "refused after stop" else 0)
                            elif case == "saved copy":
                                self.assertEqual(alert.call_count, int(turn >= 3))
                                self.assertEqual(notice_alerts.read(path).stops, turn)
                            else:
                                self.assertEqual(alert.call_count, int(stopped and turn >= 3))
                            self.assertEqual(sum(call.args[0] == OWNER.id for call in wire.call_args_list), 1 if left else turn)
                        if case == "owner left":
                            with (patch.object(staff, "snapshot", return_value=staff.StaffSnapshot((MORTY,))),
                                  change_page.retry_saved_words()):
                                _ = list_page.deliver_go(root, go_id, retry_words=True)
                            self.assertEqual(alert.call_count, 0, "The producer has the words, so a retry sends no alert.")
                        log.assert_called_once_with(MORTY.id, item.id, go_id, OWNER.id)
                    with (patch.object(change_page, "send_to_staff") as wire, patch.object(list_page, "NOTICE_LOCK_SECONDS", 0),
                          go_ledger.delivery_lock(root, go_id)):
                        list_page.recover_goes(root)
                        wire.assert_not_called()
                    with patch.object(change_page, "send_to_staff", return_value=change_page.DeliveryConfirmed()):
                        list_page.recover_goes(root)
                    self.assertIsInstance(list_page.go_words_status(root, go_id), change_page.DeliveryConfirmed)
                    self.assertFalse(path.exists())

    def test_a_new_delivery_keeps_the_name_until_the_typed_words_arrive(self) -> None:
        _ = write_config_fixture(conf.path("send"))
        root = self.root / "reviews"
        item = self.add("Check the total", owner=MORTY.id)
        fields = self.fields(item, "tell", words="Check the total.")
        with patch.object(change_page, "send_to_staff", return_value=change_page.DeliveryUnconfirmed(
                held=True, not_arrived="The copy limit ended.")):
            list_page.deliver(list_page.submit(root, urlencode(fields)))
        self.assertIn("Not sent to morty.", list_page.render(root).decode())
        newer = self.fields(item, "tell", words="Check the total again.")
        with patch.object(change_page, "send_to_staff", return_value=change_page.DeliveryConfirmed()):
            list_page.deliver(list_page.submit(root, urlencode(newer)))
        self.assertIn("Not sent to morty.", list_page.render(root).decode())
        saved = list_page.saved_words_retries(root, root, {k: [v] for k, v in fields.items()})
        self.assertEqual(saved.missing, ("morty",))
        self.assertEqual(saved.retries[0]["preview"].get("failed"), ("morty",))
        older = list_records.PageFeedback("first", "Check this.", failed_recipients=(MORTY.id,))
        received = list_records.PageFeedback("latest", "Done.", confirmed_recipients=(MORTY.id,))
        self.assertFalse(list_page.notice_failures([older, received]))
        first = replace(older, typed_words=True)
        second = replace(older, request="second", carries_action_words=True)
        for missing in ([first, second], [first], [second]):
            self.assertIn(MORTY.id, list_page.notice_failures([*missing, received]))
        with patch.object(change_page, "send_to_staff", return_value=change_page.DeliveryConfirmed()):
            list_page.recover_notices(root)
        self.assertNotIn("Not sent to morty.", list_page.render(root).decode())

    def test_a_tell_on_a_closed_item_keeps_the_name_until_the_words_arrive(self) -> None:
        _ = write_config_fixture(conf.path("send"))
        root = self.root / "reviews"
        item = self.add("Check the total", owner=MORTY.id)
        _ = the_list.add_ask(MORTY.id, item.id, kind=list_records.AskKind.CHOICE, target=OWNER.id, what="Set the width.",
                             why="Choose the layout.", config=False, requester=MORTY.id, source="morty",
                             details=list_records.ChoiceDetails(("Wide", "Narrow"), "Set the width."))
        # An old page can still show the open card.
        fields = self.fields(list_records.load(MORTY.id, item.id), "tell", words="Check the total.")
        _ = the_list.close(MORTY.id, item.id, "Done.", source="morty")
        with patch.object(change_page, "send_to_staff", return_value=change_page.DeliveryUnconfirmed(
                held=True, not_arrived="The copy limit ended.")):
            list_page.deliver(list_page.submit(root, urlencode(fields)))
        closed = list_records.load(MORTY.id, item.id)
        self.assertIs(closed.state, list_records.ItemState.CLOSED)
        notice = the_list.feedback_requests(closed)[fields["request"]]
        self.assertEqual((notice.typed_words, notice.choice_ids, notice.additional_recipients, notice.failed_recipients),
                         (True, (), (), (MORTY.id,)))
        newer = self.fields(closed, "tell", words="Check the total again.")
        with patch.object(change_page, "send_to_staff", return_value=change_page.DeliveryConfirmed()):
            list_page.deliver(list_page.submit(root, urlencode(newer)))
        self.assertIn("Not sent to morty.", list_page.render_closed_rows(root).decode())
        saved = list_page.saved_words_retries(root, root, {k: [v] for k, v in fields.items()})
        self.assertEqual([(retry["kind"], retry["fields"]["request"]) for retry in saved.retries], [("tell", fields["request"])])
        with patch.object(change_page, "send_to_staff", return_value=change_page.DeliveryConfirmed()) as wire:
            list_page.recover_notices(root)
        self.assertEqual([call.args[0] for call in wire.call_args_list], [MORTY.id])
        self.assertNotIn("Not sent to morty.", list_page.render_closed_rows(root).decode())

    def test_timer_alerts_once_for_each_person_and_waits_for_every_recipient(self) -> None:
        root = self.root / "reviews"
        held = change_page.DeliveryUnconfirmed(held=True)
        for feedback in (
                list_records.PageFeedback(uuid4().hex, "Check the total.", action="tell",
                                          recipient=MORTY.id, additional_recipients=(DWIGHT.id,)),
                list_records.PageFeedback(uuid4().hex, "Check the total.", action="tell", typed_words=True,
                                          recipient=MORTY.id, additional_recipients=(DWIGHT.id,))):
            with self.subTest(typed_words=feedback.typed_words):
                item = self.add("Check two recipients")
                request = feedback.request
                _ = the_list.save_feedback(MORTY.id, item.id, feedback)
                alerts: list[object] = []
                keys: list[object] = []

                def alert(failures: list[change_page.DeliveryFailure], *_args: object, **_fields: object) -> bool:
                    failure, = failures
                    alerts.append(failure.recipient)
                    keys.append(_fields["attempt"])
                    return failure.recipient != DWIGHT.id or alerts.count(DWIGHT.id) > 1

                for morty, dwight, state, alerted in (
                        (OSError("offline"), OSError("offline"), "alerted", [MORTY.id, DWIGHT.id]),
                        (OSError("offline"), held, "alerted", [MORTY.id, DWIGHT.id]),
                        (change_page.DeliveryConfirmed(), held, "pending", [MORTY.id, DWIGHT.id]),
                        (None, OSError("offline"), "alerted", [MORTY.id, DWIGHT.id, DWIGHT.id]),
                        (None, OSError("offline"), "alerted", [MORTY.id, DWIGHT.id, DWIGHT.id]),
                        (None, change_page.DeliveryConfirmed(), "sent", [MORTY.id, DWIGHT.id, DWIGHT.id])):
                    answers = {MORTY.id: morty, DWIGHT.id: dwight}

                    def send(person: staff.StaffId, *_args: object, **_fields: object) -> change_page.DeliveryOutcome:
                        answer = answers[person]
                        if isinstance(answer, OSError):
                            raise answer
                        assert answer is not None
                        return answer

                    with (patch.object(change_page, "send_to_staff", side_effect=send),
                          patch.object(change_page, "alert_delivery_failures", side_effect=alert)):
                        list_page.recover_notices(root)
                    notice = the_list.feedback_requests(list_records.load(MORTY.id, item.id))[request]
                    self.assertEqual((notice.state, alerts), (state, alerted))
                self.assertEqual(keys[1], keys[2])
                self.assertNotEqual(keys[0], keys[1])

    def test_stopped_recipients_share_one_queue_read(self) -> None:
        from scripts.message import send

        _ = write_config_fixture(conf.path("send"), "delivery_copy_limit=3")
        item = self.add("Check two recipients")
        for unreadable in ("", "row", "file"):
            with self.subTest(unreadable=unreadable), patch.object(send, "STATE", self.root / uuid4().hex):
                paths = (send.queue_path("one"), send.queue_path("two"))
                paths[0].parent.mkdir(parents=True)
                for path in paths:
                    _ = path.write_text("")
                if unreadable:
                    _ = paths[0].write_bytes(b"broken row\n" if unreadable == "row" else b"\xff")
                request = uuid4().hex
                note = list_records.PageFeedback(request, "Check both.", recipient=MORTY.id,
                    additional_recipients=(DWIGHT.id,), failed_recipients=(MORTY.id,), typed_words=True)
                _ = the_list.save_feedback(MORTY.id, item.id, note)
                key = change_page.review_delivery_key(list_records.folder(MORTY.id) / f"{item.id}.md", item.id, request)
                folder = self.root / "reviews" / notice_alerts.FOLDER
                records = [folder / notice_alerts.filename(key, person.id) for person in (MORTY, DWIGHT)]
                for record, person in zip(records, (MORTY, DWIGHT), strict=True):
                    notice_alerts.Group(uuid4().hex, person.current_session, 1).save(record)
                reads: list[Path] = []
                read = Path.read_text

                def track(path: Path, encoding: str | None = None, errors: str | None = None, newline: str | None = None) -> str:
                    if path in paths:
                        reads.append(path)
                    return read(path, encoding=encoding, errors=errors, newline=newline)

                with (patch.object(change_page, "send_to_staff", return_value=change_page.DeliveryUnconfirmed(stopped=True)),
                      patch.object(Path, "read_text", track), redirect_stderr(io.StringIO()) as errors):
                    list_page.deliver(list_page.ListFeedbackDelivery(MORTY.id, item.id, request))
                saved = the_list.feedback_requests(list_records.load(MORTY.id, item.id))[request]
                if unreadable:
                    self.assertEqual(saved.failed_recipients, (MORTY.id, DWIGHT.id))
                    self.assertEqual(errors.getvalue().splitlines(), [f"List receipt check could not use {paths[0]}"])
                self.assertCountEqual(reads, paths)
                self.assertEqual([notice_alerts.read(record).stops for record in records], [2, 2])

    def test_stops_during_and_after_queue_delivery(self) -> None:
        _ = write_config_fixture(conf.path("send"), "delivery_copy_limit=3")
        item = self.add("Check the queue")
        members = staff.snapshot()
        people = (MORTY.id, DWIGHT.id)
        failures: list[change_page.DeliveryFailure] = [change_page.UnconfirmedDelivery(person, "", stopped=True)
                                                       for person in people]
        for case in ("active", "damaged", "accepted", "deadline"):
            with (self.subTest(case=case), patch.object(message_send, "STATE", self.root / uuid4().hex),
                  patch.object(change_page, "alert_delivery_failures", return_value=True) as alert,
                  redirect_stderr(io.StringIO()) as errors):
                key = uuid4().hex
                notice = uuid4().hex
                folder = self.root / "reviews" / notice_alerts.FOLDER
                records = [folder / notice_alerts.filename(key, person) for person in people]
                path = message_send.queue_path(message_send.staff_queue_key(DWIGHT.id))
                path.parent.mkdir(parents=True)
                row = {"time": NOW.isoformat(), "from": "fixture", "to": MORTY.id, "summary": "", "text": "Check.",
                       "reason": "busy", "key": key, "kept_after_busy": True, "review_notice": notice}
                first = json.dumps(dict(row, key="other", review_notice="other"))
                bad = "broken row\n" if case == "damaged" else ""
                _ = path.write_text(first + "\n" + bad + json.dumps(row) + "\n")
                with message_send.key_states() as states:
                    states[key] = {"last": {}, "review_notices": {MORTY.id: notice}}
                    if case in ("accepted", "deadline"):
                        states["group-delay:" + notice] = {"last": {}, "delay_notice_attempted": True}
                        states["kept-attempt:" + notice] = {"last": {}, "delivery_copies": {MORTY.id: 1}}
                    if case == "accepted":
                        states["kept-handoff:" + notice] = {"last": {}, "once_accepted": True}
                for turn in range(1, 7):
                    if turn == 4:
                        path.unlink()
                    _, unchanged = list_page.apply_notices(MORTY.id, item, members, key, people, failures, "Check.")
                    missing = list_page.missing_recipients(people, (), failures, unchanged)
                    show = case == "accepted" or turn > 3 and (case != "deadline" or turn == 6)
                    self.assertEqual(missing, people if show else (DWIGHT.id,))
                    self.assertEqual([notice_alerts.read(record).stops for record in records], [max(0, turn - 3), turn])
                    self.assertEqual(alert.call_count, int(turn >= 3) + int(turn == 6 and case != "accepted"))
                if bad:
                    self.assertEqual(errors.getvalue().splitlines(), [f"List receipt check could not use {path}"])
                if case == "accepted":
                    _ = list_page.apply_notices(MORTY.id, item, members, key, people,
                                                [change_page.DeliveryFailure(MORTY.id, "offline")], "Check.")
                    self.assertEqual(alert.call_count, 2)
                    self.assertFalse(records[1].exists())

    def test_busy_notice_locks_show_the_name_at_the_third_check(self) -> None:
        import fcntl

        _ = write_config_fixture(conf.path("send"), "delivery_copy_limit=3")
        item = self.add("Check the lock")
        people = (MORTY.id, DWIGHT.id, OWNER.id, OTHER.id)
        members = staff.snapshot()
        failures: list[change_page.DeliveryFailure] = [change_page.UnconfirmedDelivery(person, "", stopped=True)
                                                       for person in people[:2]]
        failures.append(change_page.DeliveryFailure(OTHER.id, "offline"))
        for lock in ("message", "group"):
            for previous in ((), (MORTY.id,)):
                with (self.subTest(lock=lock, previous=previous), patch.object(message_send, "STATE", self.root / uuid4().hex),
                      patch.object(list_page, "NOTICE_LOCK_SECONDS", 0), patch.object(notice_alerts, "SENDER_LOCK_SECONDS", 0),
                      patch.object(review_hold, "_batch_directory", return_value=message_send.STATE / "batches"),
                      patch.object(change_page, "alert_delivery_failures", return_value=True) as alert):
                    key = uuid4().hex
                    folder = self.root / "reviews" / notice_alerts.FOLDER
                    records = [folder / notice_alerts.filename(key, person.id) for person in (MORTY, DWIGHT, OWNER)]
                    for record, person in zip(records, (MORTY, DWIGHT, OWNER), strict=True):
                        notice_alerts.Group(uuid4().hex, person.current_session, 1).save(record)
                    path = message_send.STATE / ".lock"
                    if lock == "group":
                        batch = review_hold.BatchRecipientKey(MORTY.id).state_path
                        batch.parent.mkdir(parents=True, exist_ok=True)
                        _ = batch.write_text("{}")
                        path = batch.with_suffix(".lock")
                    path.parent.mkdir(parents=True, exist_ok=True)
                    flock = fcntl.flock

                    def bounded(fd: int, mode: int) -> None:
                        if mode == fcntl.LOCK_EX:
                            self.fail("The List tried a blocking lock.")
                        flock(fd, mode)

                    with ThreadPoolExecutor(1) as pool, ExitStack() as held:
                        self.assertEqual(pool.submit(held.enter_context, file_lock.exclusive(path)).result(), file_lock.LockResult.ACQUIRED)
                        with patch.object(fcntl, "flock", bounded), redirect_stderr(io.StringIO()) as errors:
                            # The files have one earlier stop. Each check with a busy lock adds one.
                            for stops, alerts in ((2, 1), (3, 3), (4, 3)):
                                _, unchanged = list_page.apply_notices(MORTY.id, item, members, key, people, failures, "Check.")
                                missing = list_page.missing_recipients(people, previous, failures, unchanged)
                                shown = (MORTY.id, DWIGHT.id) if stops > 2 else previous if lock == "message" else (*previous, DWIGHT.id)
                                self.assertEqual(missing, (*shown, OTHER.id))
                                self.assertEqual(notice_alerts.read(records[0]).stops, stops)
                                self.assertFalse(records[2].exists())
                                self.assertEqual(alert.call_count, alerts)
                    lines = errors.getvalue().splitlines()
                    self.assertEqual(len(lines), 2 if lock == "message" else 1, lines)
                    self.assertIn("a lock was busy at check 3", lines[0])

    def test_a_busy_go_lock_shows_the_name_at_the_third_timer_check(self) -> None:
        _ = write_config_fixture(conf.path("send"), "delivery_copy_limit=3")
        root = self.root / "reviews"
        _, go_id, path = self.saved_go(root)
        reported = go_ledger.read(root, go_id)["reported"]
        with (go_ledger.delivery_lock(root, go_id), patch.object(list_page, "NOTICE_LOCK_SECONDS", 0),
              patch.object(change_page, "send_to_staff") as wire,
              patch.object(change_page, "alert_delivery_failures", return_value=True) as alert,
              patch.object(the_list, "log_go_not_delivered") as log, redirect_stderr(io.StringIO()) as errors):
            for check in range(1, 5):
                list_page.recover_goes(root)
                self.assertEqual(notice_alerts.read(path).stops, check)
                reported = go_ledger.read(root, go_id)["reported"]
                self.assertEqual(set(reported.values()), {check > 2})
                # Each person gets one alert and one log entry.
                self.assertEqual((alert.call_count, log.call_count), (len(reported) if check > 2 else 0,) * 2)
            wire.assert_not_called()
        self.assertEqual(len(errors.getvalue().splitlines()), len(reported), errors.getvalue())
        with (patch.object(change_page, "send_to_staff", return_value=change_page.DeliveryConfirmed()) as wire,
              patch.object(go_ledger, "delivery_lock", wraps=go_ledger.delivery_lock) as lock, change_page.retry_saved_words()):
            _ = list_page.deliver_go(root, go_id, retry_words=True)
        # A press waits for the send of the timer.
        lock.assert_called_once_with(root, go_id, wait_seconds=None)
        # Each alert has all the words that the person gets.
        self.assertEqual({cast(list[change_page.DeliveryFailure], call.args[0])[0].recipient: call.kwargs["message"]
                          for call in alert.call_args_list},
                         {call.args[0]: call.args[2] for call in wire.call_args_list})
        self.assertIsInstance(list_page.go_words_status(root, go_id), change_page.DeliveryConfirmed)
        self.assertFalse(path.exists())

    def test_alert_faults_keep_the_name_and_retry_the_same_alert(self) -> None:
        _ = write_config_fixture(conf.path("send"), "delivery_copy_limit=3")
        for stopped in (False, True):
            for fault in ("keys", "folder", "accepted", "first stop"):
                if not stopped and fault == "first stop":
                    continue
                with self.subTest(stopped=stopped, fault=fault):
                    item = self.add("Check storage")
                    request = uuid4().hex
                    note = list_records.PageFeedback(request, "Check the total.", recipient=MORTY.id,
                                                     additional_recipients=(DWIGHT.id,), typed_words=True)
                    _ = the_list.save_feedback(MORTY.id, item.id, note)
                    key = change_page.review_delivery_key(list_records.folder(MORTY.id) / f"{item.id}.md", item.id, request)
                    name = notice_alerts.filename(key, MORTY.id)
                    save = notice_alerts.Group.save
                    accepted: set[str] = set()
                    attempts: list[str] = []

                    def write(group: notice_alerts.Group, path: Path) -> None:
                        if path.name == name and (fault == "folder" or fault == "accepted" and
                                                  group.accepted != notice_alerts.Accepted.NONE):
                            raise PermissionError("Cannot write alert")
                        save(group, path)

                    def alert(*_args: object, attempt: str, **_kwargs: object) -> bool:
                        attempts.append(attempt)
                        accepted.add(attempt)
                        return True

                    def deliver() -> None:
                        list_page.deliver(list_page.ListFeedbackDelivery(MORTY.id, item.id, request))

                    with (patch.object(change_page, "send_to_staff", side_effect=(
                            [change_page.DeliveryUnconfirmed(stopped=True)] * 20 if stopped else OSError("offline"))),
                          patch.object(change_page, "alert_delivery_failures", side_effect=alert),
                          patch("scripts.message.send.set_list_alert"),
                          patch("scripts.message.send.read_key_states", return_value={}) as reads):
                        if stopped and fault != "first stop":
                            deliver()
                            deliver()
                        reads.reset_mock()
                        if fault in ("keys", "first stop"):
                            reads.side_effect = ValueError("Unreadable keys")
                        with patch.object(notice_alerts.Group, "save", write), redirect_stderr(io.StringIO()) as errors:
                            deliver()
                        self.assertEqual(reads.call_count, int(stopped))
                        current = the_list.feedback_requests(list_records.load(MORTY.id, item.id))[request]
                        self.assertEqual(set(current.failed_recipients), {MORTY.id, DWIGHT.id})
                        self.assertNotEqual(current.state, "sent")
                        if stopped or fault != "keys":
                            self.assertIn("List notice", errors.getvalue())
                        self.assertEqual(len(accepted), 0 if stopped and fault in ("keys", "first stop")
                                         else 1 if fault == "folder" else 2)
                        reads.side_effect = None
                        for _ in range(5):
                            deliver()
                        self.assertEqual(len(accepted), 2)
                        self.assertEqual(len(attempts), 3 if fault == "accepted" else 2)

    def test_timer_ends_replaced_notices_and_keeps_typed_words(self) -> None:
        root = self.root / "reviews"
        for first, words in (("park", ""), ("park", "Check this."), ("unpark", "")):
            with self.subTest(first=first, words=words):
                item = self.add("Check parking")
                if first == "unpark":
                    item = the_list.park(MORTY.id, item.id, list_records.ParkUntilDelivered.DELIVERED, source="morty")
                fields = self.fields(item, first, until="delivered" if first == "park" else "", words=words)
                _ = list_page.submit(root, urlencode(fields))
                saved = list_records.load(MORTY.id, item.id)
                second = "unpark" if first == "park" else "park"
                latest = self.fields(saved, second, until="delivered" if second == "park" else "")
                _ = list_page.submit(root, urlencode(latest))
                with patch.object(change_page, "send_to_staff", return_value=change_page.DeliveryConfirmed()) as send:
                    list_page.recover_notices(root)
                    list_page.recover_notices(root)
                self.assertEqual(send.call_count, 2 if words else 1)
                if words:
                    self.assertIn(words, cast(str, send.call_args_list[0].args[2]))
                notices = the_list.feedback_requests(list_records.load(MORTY.id, item.id))
                self.assertIn(notices[latest["request"]].words, cast(str, send.call_args.args[2]))
                self.assertEqual({notice.state for notice in notices.values()}, {"sent"})
                self.assertFalse(list_page.notice_failures(notices.values()))

        item = self.add("Unpark from the command line")
        fields = self.fields(item, "park", until="delivered")
        _ = list_page.submit(root, urlencode(fields))
        _ = the_list.unpark(MORTY.id, item.id, source="morty")
        with patch.object(change_page, "send_to_staff") as send:
            list_page.recover_notices(root)
        send.assert_not_called()
        self.assertEqual(the_list.feedback_requests(list_records.load(MORTY.id, item.id))[fields["request"]].state, "sent")

        item = self.add("Start this item")
        key = f"list-follower:{MORTY.id}:{item.id}:{uuid4().hex}"
        _ = the_list.save_feedback(MORTY.id, item.id, list_records.PageFeedback(
            key, "The item can start.", action="follower-start", recipient=OWNER.id))
        snapshot = list_page.ListRecord(MORTY.id, list_records.load(MORTY.id, item.id))
        _ = the_list.close(MORTY.id, item.id, "Done.", source="morty")
        with (patch.object(list_page, "_records_for_feedback_recovery", return_value=[snapshot]),
              patch.object(change_page, "send_to_staff") as send):
            list_page.recover_notices(root)
            send.assert_not_called()
        self.assertNotIn(key, the_list.feedback_requests(list_records.load(MORTY.id, item.id)))

    def test_timer_repeats_an_unconfirmed_park_or_unpause(self) -> None:
        root = self.root / "reviews"
        for action, words in (("park", ""), ("park", "Wait for the parts."), ("unpause", ""), ("unpause", "Start the tests.")):
            with self.subTest(action=action, words=words):
                item = self.add("Check the layout")
                extra = {"words": words} if words else {}
                if action == "park":
                    extra["until"] = "delivered"
                else:
                    item = the_list.update(MORTY.id, item.id, {"marks": frozenset({list_records.ItemMark.PAUSED})}, source="morty")
                with patch.object(change_page, "send_to_staff", return_value=change_page.DeliveryUnconfirmed()) as send:
                    list_page.deliver(list_page.submit(root, urlencode(self.fields(item, action, **extra))))
                    first = send.call_args
                with patch.object(change_page, "send_to_staff", return_value=change_page.DeliveryConfirmed()) as send:
                    list_page.recover_notices(root)
                    self.assertEqual(send.call_args_list, [first])
                    list_page.recover_notices(root)
                    self.assertEqual(send.call_count, 1)

    def test_delivered_tell_names_who_has_the_words_until_the_producer_writes(self) -> None:
        # List 680: a Blocked item leaves Blocked for Answering, and the row says who has the words and since when.
        item = self.add("Words for the producer", marks=frozenset({list_records.ItemMark.BLOCKED}))
        _ = the_list.update(MORTY.id, item.id, {"producer": DWIGHT.id}, source="morty")

        conversation = list_exchange.Conversation(
            list_exchange.ConversationOrigin.FROM_NATE, "first", list_exchange.ConversationTurn.NATE,
            (list_exchange.Message("first", list_exchange.Nate.USER, "Which job?", NOW, recipient=DWIGHT.id),
             list_exchange.Message("reply", DWIGHT.id, "The build.", NOW, reply_to="first",
                                   action=list_exchange.ConversationAction.REPLY)))

        def moved_chip() -> the_list.ReplyChip:
            moved = replace(list_records.load(MORTY.id, item.id), state=list_records.ItemState.ANSWERED,
                            marks=list_records.NO_ITEM_MARKS, conversation=conversation,
                            native_question=list_records.NativeQuestionItem(list_records.QuestionItemKind.FROM_NATE,
                                                                           "submission/question/build"))
            return list_page.item_reply(moved, parked=False, unread_reply=False, open_question=False,
                                        open_ask=False, agent_question=False).chip

        def row() -> tuple[str, str]:
            body = self.render_card_fixture(self.root / "reviews").decode()
            chip = re.findall(r'data-reply-chip="([^"]*)"', body)
            return chip[0], body.split('<td data-label="State">', 1)[1].split('</td>', 1)[0]

        def published_chip() -> str:
            body = list_page.render(self.root / "reviews", include_counts=False,
                                    rows_from=list_page.StudioRows.PUBLISHED).decode()
            return body.split('data-reply-chip="', 1)[1].split('"', 1)[0]

        _ = the_list.save_feedback(MORTY.id, item.id, list_records.PageFeedback(
            "tell-680", "Start the work.", recipient=DWIGHT.id))
        chip, cell = row()
        self.assertNotIn("data-words-note", cell, "Words that wait for delivery show no note.")
        self.assertEqual(chip, "answering", "The save starts Answering.")
        self.assertEqual(published_chip(), "answering", "The published row agrees with the record.")
        self.assertIs(moved_chip(), list_page.ListChip.ANSWERING)
        the_list.deliver_feedback(MORTY.id, item.id, "tell-680", lambda _, feedback: replace(feedback, state="sent"))
        chip, cell = row()
        self.assertEqual(chip, "answering")
        self.assertIs(moved_chip(), list_page.ListChip.ANSWERING)
        note = ElementTree.fromstring('<small>' + cell.split('<small data-words-note>', 1)[1].split('</small>', 1)[0]
                                      + '</small>')
        self.assertRegex(''.join(note.itertext()), r"^dwight has your words since \S")
        self.assertEqual([span.text for span in note.findall('span')], ["dwight"])
        self.assertIsNotNone(note.find('time'))
        _ = the_list.update(MORTY.id, item.id, {"latest_status": "I started the work."}, source="dwight")
        chip, cell = row()
        self.assertNotIn("data-words-note", cell, "The note ends when the producer writes.")
        self.assertNotEqual(chip, "answering")
        self.assertNotEqual(published_chip(), "answering")
        self.assertIs(moved_chip(), the_list.OrdinaryStateChip.FROM_ITEM_STATE, "A read answer leaves Answered.")

    @staticmethod
    def answer_row(page: str, number: int) -> str:
        row, = (part for part in page.split("data-list-item")[1:] if f' data-number="{number}"' in part.split(">", 1)[0])
        return row

    def test_answering_an_agent_clears_the_answer_that_nate_saw(self) -> None:
        list_settings.write_model(list_records.folder(MORTY.id), list_settings.Model.NEW)
        root = self.root / "reviews"
        for item, agent in ((self.answered_item("Check the layout"), OWNER), (self.answered_list_question(), OTHER)):
            with self.subTest(item=item.id):
                question = the_list.ask_question(MORTY.id, item.id, agent, "Which view?", waits=True, request="view")
                asked = list_records.load(MORTY.id, item.id)
                for rows in list_page.StudioRows:
                    page = without_scripts(list_page.render(root, rows_from=rows).decode())
                    self.assertIn("data-new-answer", self.answer_row(page, item.number), rows)
                detail = self.render_sequence_detail(asked)
                form = detail.split(f'data-agent-reply="{question.question_id}"', 1)[1].split('</form>', 1)[0]
                fields = {match[1]: html.unescape(match[2]) for match in
                          re.finditer(r'<input type="hidden" name="([^"]+)" value="([^"]*)">', form)}
                self.assertIn("change_read", fields)
                self.assertTrue(fields["change_read"])
                fields.update(action="answer-question", answer="words", words="Wide")
                _ = list_page.save_action(root, urlencode(fields))
                saved = list_records.load(MORTY.id, item.id)
                self.assertNotIn(list_records.ItemMark.NEW_ANSWER, saved.marks)
                self.assertFalse(list_records.unread_answer_ids(saved))
                for rows in list_page.StudioRows:
                    page = without_scripts(list_page.render(root, rows_from=rows).decode())
                    row = self.answer_row(page, item.number)
                    self.assertNotIn("data-new-answer", row, rows)
                    self.assertNotIn('data-reply-chip="answered"', row, rows)

    def test_a_delivered_tell_keeps_a_read_answer_out_of_answered(self) -> None:
        """The published row has no log, so it must also show the read and the Tell (List 6338)."""
        root = self.root / "reviews"

        def shown(number: int, rows: list_page.StudioRows) -> tuple[str, bool, str]:
            page = without_scripts(list_page.render(root, rows_from=rows).decode())
            row = self.answer_row(page, number)
            count = page.split('data-filter-value="answered"', 1)[1].split('data-filter-count="', 1)[1].split('"', 1)[0]
            return row.split('data-reply-chip="', 1)[1].split('"', 1)[0], "<small data-new-answer>" in row, count

        for answer in ("item", "linked change"):
            with self.subTest(answer), patch.object(change_review, "_commit"):
                if answer == "item":
                    item = self.answered_item("Check the page layout")
                    self.assertIsNotNone(item.conversation)
                else:
                    item = self.add("Check the window")
                    _ = the_list.mark_read(MORTY.id, item.id, source="nate")
                    _, page, status = self.linked_change_records(item)
                    self.seed_old_change_ask(page, status, "C1", "Does the window stay open?")
                    self.answer_linked_change(page, status, "C1", "The window stays open.")
                for rows in list_page.StudioRows:
                    self.assertEqual(shown(item.number, rows), ("answered", True, "1"), rows)
                signed = list_page.signed_tag_request(root, MORTY.id, item.id)
                delivery, _ = list_page.save_action(root, urlencode({**signed, "keeper": MORTY.id, "id": item.id, "action": "tell",
                                                                     "words": "Make the line shorter.", "until": ""}))
                for rows in list_page.StudioRows:
                    self.assertEqual(shown(item.number, rows), ("answering", False, "0"), ("saved", rows))
                with patch.object(change_page, "send_to_staff", return_value=change_page.DeliveryConfirmed()):
                    list_page.deliver(delivery)
                saved = list_records.load(MORTY.id, item.id)
                self.assertEqual([notice.state for notice in the_list.feedback_requests(saved).values()
                                  if notice.action == "tell"], ["sent"])
                self.assertFalse(list_records.unread_answer_ids(saved))
                for rows in (*list_page.StudioRows, *list_page.StudioRows):
                    self.assertEqual(shown(item.number, rows), ("answering", False, "0"), ("delivered", rows))

    def test_each_saved_action_reads_the_answer_that_the_page_showed(self) -> None:
        root = self.root / "reviews"
        # A tag or title change reads only when the page sends the replies that it showed.
        # A removal with an Undo and the Undo of a title send none.
        for action, fields, unread in (
                ("top", {}, False), ("tell", {"words": "Use the short menu."}, False), ("read-shown", {}, False),
                ("add-tag", {"words": "menu", "change_read": ""}, False), ("remove-tag", {"words": "speed"}, True),
                ("edit-title", {"words": json.dumps(["Check edit-title", "Check the menu"]), "change_read": ""}, False),
                ("edit-title", {"words": json.dumps(["Check edit-title", "Undo the title"])}, True),
                ("edit-description", {"words": json.dumps(["The page reads the saved records.", "The top row."])}, False)):
            with self.subTest(action), patch.object(change_page, "send_to_staff", return_value=None):
                item = self.answered_item(f"Check {action}")
                _ = list_page.save_action(root, urlencode(self.fields(item, action, **fields)),
                                          top_priority=list_page.TopPriority.SHOWN)
                self.assertEqual(bool(list_records.unread_answer_ids(list_records.load(MORTY.id, item.id))), unread)
        with self.subTest("sequence-add"):
            other, item = self.add("Read the menu"), self.answered_item("Check the link")
            words = json.dumps([other.number, "after", [item.number]])
            _ = list_page.save_action(root, urlencode(self.fields(item, "sequence-add", words=words)))
            self.assertFalse(list_records.unread_answer_ids(list_records.load(MORTY.id, item.id)))
        for update in ("shown", "newer"):
            with self.subTest("No", update=update):
                item = self.answered_item(f"Check the {update} No")
                ask = the_list.add_ask(MORTY.id, item.id, kind=list_records.AskKind.GO, target=OWNER.id, what="Run the gate.",
                                       why="The layout fits.", config=False, requester=MORTY.id, source="morty")
                fields, = (row.fields for row in list_page.go_rows(root) if f'value="{item.id}"' in row.fields)
                go = {match[1]: html.unescape(match[2]) for match in
                      re.finditer(r'<input type="hidden" name="([^"]+)" value="([^"]*)">', fields)}
                if update == "newer":
                    go["seen_update"] = "0" * 64
                closed = list_page.save_go_no(root, urlencode({**go, "page": "/console/studio.html"}))
                self.assertEqual(closed.ask.ask_id, ask.ask_id)
                self.assertEqual(bool(list_records.unread_answer_ids(list_records.load(MORTY.id, item.id))), update == "newer")
        for reply in ("shown", "newer"):
            with self.subTest("Go", reply=reply):
                item = self.answered_item(f"Check the {reply} Go")
                ask = the_list.add_ask(MORTY.id, item.id, kind=list_records.AskKind.APPROVAL, target=OWNER.id,
                                       what="Check approval.", why="The change needs approval.", config=False,
                                       requester=MORTY.id, source="morty")
                item = list_records.load(MORTY.id, item.id)
                secret = change_browser.browser_manifest(change_page.console_folder(root))[0]
                form = list_page.approval_form(list_page.ListRecord(MORTY.id, item), ask, secret)
                go = {match[1]: html.unescape(match[2]) for match in
                      re.finditer(r'<input type="hidden" name="([^"]+)" value="([^"]*)">', form)}
                if reply == "newer":
                    go["seen_update"] = "0" * 64
                _ = list_page.save_go(root, root, urlencode({**go, "page": "/console/studio.html"}), "192.0.2.2")
                unread = bool(list_records.unread_answer_ids(list_records.load(MORTY.id, item.id)))
                self.assertEqual(unread, reply == "newer", "A Go reads only the reply that the page showed.")

    def test_an_action_on_an_item_with_no_linked_change_does_not_wait_for_a_delivery(self) -> None:
        root = self.root / "reviews"
        for later in (False, True):
            with self.subTest(later=later), patch.object(change_page, "send_to_staff", return_value=None):
                item = self.answered_item(f"Check the menu, later answer {later}")
                self.assertFalse(item.reviews)
                signed = list_page.signed_tag_request(root, MORTY.id, item.id)
                self.assertTrue(signed["change_read"])
                if later:
                    _ = self.answer_question_on(item)
                before = list_records.unread_answer_ids(list_records.load(MORTY.id, item.id))
                self.assertTrue(before)
                # The limit makes a wait for the delivery lock fail. The answer would then stay unread.
                with file_lock.exclusive(root.resolve() / ".review-link-delivery.lock"), file_lock.wait_limit(1):
                    _ = list_page.save_action(root, urlencode({**signed, "keeper": MORTY.id, "id": item.id, "action": "add-tag",
                                                               "words": "menu", "until": ""}))
                saved = list_records.load(MORTY.id, item.id)
                self.assertEqual([tag.text for tag in saved.tags], ["menu"])
                self.assertEqual(list_records.unread_answer_ids(saved), before if later else frozenset())

    def test_an_action_reads_an_answer_that_only_a_linked_change_has(self) -> None:
        item, page, status = self.linked_change_records()
        root = status.root
        lost = change_review.RowNotListed("The change is not on a review list.")
        with patch.object(change_review, "_commit"), patch.object(change_page, "send_to_staff", return_value=None):
            _ = the_list.mark_read(MORTY.id, item.id, source="nate")
            for number, (action, failure) in enumerate((("add-tag", None), ("edit-title", None), ("tell", None), ("Go", None),
                                                        ("tell", lost), ("Go", lost)), start=1):
                with self.subTest(action, failure=failure), ExitStack() as patches:
                    ask = the_list.add_ask(MORTY.id, item.id, kind=list_records.AskKind.APPROVAL, target=OWNER.id,
                                           what=f"Check approval {number}.", why="The change needs approval.", config=False,
                                           requester=MORTY.id, source="morty") if action == "Go" else None
                    change_review.record_review_log(page.review_list, f"C{(number - 1) % 3 + 1}", "Answer: The window stays open.",
                                                    page.production, OWNER.id, event_time=NOW + timedelta(minutes=number))
                    signed = list_page.signed_tag_request(root, MORTY.id, item.id)
                    self.assertTrue(signed["change_read"])
                    current = list_records.load(MORTY.id, item.id)
                    self.assertFalse(list_records.unread_answer_ids(current))
                    if failure is not None:
                        read = patches.enter_context(patch.object(change_review, "record_review_log", side_effect=failure))
                    else:
                        read = None
                    if ask is not None:
                        secret = change_browser.browser_manifest(change_page.console_folder(root))[0]
                        form = list_page.approval_form(list_page.ListRecord(MORTY.id, current), ask, secret,
                                                       change_read=signed["change_read"])
                        go = {match[1]: html.unescape(match[2]) for match in
                              re.finditer(r'<input type="hidden" name="([^"]+)" value="([^"]*)">', form)}
                        go_id, state = list_page.save_go(root, root, urlencode({**go, "page": "/console/studio.html"}), "192.0.2.2")
                        asks = list_records.load(MORTY.id, item.id).asks
                        self.assertEqual([saved.go_id for saved in asks if saved.ask_id == ask.ask_id], [go_id])
                    else:
                        words = json.dumps([current.title, "Check the menu"]) if action == "edit-title" else "menu"
                        delivery, state = list_page.save_action(root, urlencode({**signed, "keeper": MORTY.id, "id": item.id,
                                                                                 "action": action, "words": words, "until": ""}),
                                                                include_detail=True)
                        if action == "tell":
                            self.assertIsInstance(delivery, list_page.ListFeedbackDelivery)
                    # A failed read of the linked Change does not change the saved result. The answer stays unread.
                    self.assertIsNotNone(state)
                    if read is not None:
                        read.assert_called()
                    self.assertEqual(bool(list_page.signed_tag_request(root, MORTY.id, item.id)["change_read"]), failure is not None)

    def test_an_action_reads_the_answer_of_a_withdrawn_change(self) -> None:
        for route in (list_settings.Route.SOURCE, list_settings.Route.MOVED):
            with (self.subTest(route=route), patch.object(change_review, "_commit"),
                  patch.object(change_review, "end_row_scratch", return_value=[]),
                  patch.object(change_review, "_caller_name", return_value="sdlc")):
                item, page, status = self.linked_change_records()
                _ = the_list.mark_read(MORTY.id, item.id, source="nate")
                if route is list_settings.Route.MOVED:
                    for number in range(1, 6):
                        history = change_move.read(f"sdlc/C{number}", page.review_list, item, staff.snapshot())
                        change_move.save(MORTY.id, item.id, history, NOW)
                    list_settings.write_routes(list_records.folder(MORTY.id), {list_settings.Family.CHANGES: route})
                change_review.record_review_log(page.review_list, "C1", "Answer: The window stays open.", page.production,
                                                OWNER.id, event_time=NOW + timedelta(minutes=1))
                signed = list_page.signed_tag_request(status.root, MORTY.id, item.id)
                _ = change_review.withdraw_row(page.review_list, "C1", "Obsolete.", NOW + timedelta(minutes=2), page.production)

                def chips() -> set[str]:
                    pages = (without_scripts(list_page.render(status.root, rows_from=rows).decode()) for rows in list_page.StudioRows)
                    return {part.split('data-reply-chip="', 1)[1].split('"', 1)[0]
                            for page in pages for part in page.split("data-list-item")[1:]
                            if f' data-number="{item.number}"' in part.split(">", 1)[0]}

                self.assertEqual(chips(), {"answered"})
                _ = list_page.save_action(status.root, urlencode({**signed, "keeper": MORTY.id, "id": item.id,
                                                                  "action": "add-tag", "words": "menu", "until": ""}), status)
                self.assertNotIn("answered", chips())
                self.assertEqual(list_page.saved_action_state(MORTY.id, item.id, status=status)["change_answer_time"], 0)

    def test_an_answer_line_after_the_close_counts_by_its_time(self) -> None:
        item = self.answered_item("Check the menu")
        self.assertTrue(list_records.unread_answer_ids(item))
        last, = (index for index, entry in enumerate(item.log) if isinstance(entry.what, list_records.QuestionAnswered))
        answer, before = item.log[last], item.log[:last]
        close = list_records.FieldChange("Closed", {})
        minute = timedelta(minutes=1)
        read_line = list_records.MarkedRead()
        change = (("change", "sdlc/C1"),)
        for read, what, source, keys, unread in (
                ("close after the answer", close, "nate", (), False), ("close before the answer", close, "nate", (), True),
                ("close at the answer time", close, "nate", (), True), ("change close after the answer", close, "nate", change, True),
                ("undone close after the answer", close, "nate", (), True),
                ("read after the answer", read_line, list_records.PAGE_SOURCE, (), True),
                ("change read after the answer", read_line, "nate", change, True),
                ("picture answer after the answer", read_line, list_records.IMAGE_ANSWER_SOURCE, (), True)):
            with self.subTest(read):
                moment = answer.time + (minute if "after" in read else -minute if "before" in read else timedelta())
                state = item.state if read.startswith("undone") else list_records.ItemState.CLOSED
                line = list_records.ItemChange(moment, what, source, extra_keys=keys)
                saved = replace(item, state=state, log=(*before, line, answer))
                self.assertEqual(bool(list_records.unread_answer_ids(saved)), unread)
                chip = list_page.item_reply(saved, parked=False, unread_reply=unread, open_question=False,
                                            open_ask=False, agent_question=False).chip
                self.assertEqual(chip is list_page.ListChip.ANSWERED, unread)

    def test_list_question_delivery_accepts_a_keeper_folder_symlink(self) -> None:
        status = change_page.DeliveryStatus(self.root / "reviews")
        legacy_keeper = staff.StaffId("legacy-keeper")
        for keeper in (MORTY.id, legacy_keeper):
            folder = list_records.folder(keeper)
            folder.parent.mkdir(parents=True, exist_ok=True)
            external = self.root / ("external-" + keeper)
            external.mkdir()
            folder.symlink_to(external, target_is_directory=True)
        for mode in ("direct", "recovery", "old recovery"):
            with self.subTest(mode=mode):
                keeper = MORTY.id if mode == "old recovery" else legacy_keeper
                item = self.add("Check the linked List folder")
                item = the_list.update(MORTY.id, item.id, {"producer": DWIGHT.id}, source="morty")
                source = list_records.folder(keeper) / f"{item.id}.md"
                if keeper != MORTY.id:
                    _ = (list_records.folder(MORTY.id) / source.name).rename(source)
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
                self.assertEqual(claimed.source.path, str(source.resolve()))
                self.assertEqual(claimed.recipient_id, DWIGHT.id)
                path = status.path(delivery.page, delivery.row)
                with patch.object(change_page, "send_question", return_value=question_outcome()) as send:
                    if mode == "direct":
                        list_page.deliver(asked)
                    else:
                        with status.locked():
                            change_page.advance_question_attempt(path, claimed, replace(
                                claimed, state=delivery_state.QuestionSendState.READY,
                                owner=delivery_state.NoQuestionSendOwner()))
                            if mode == "old recovery":
                                fields = delivery_state.read_fields(path)
                                attempt = cast(dict[str, object], fields["question_attempt"])
                                saved_source = cast(dict[str, object], attempt["source"])
                                _ = saved_source.pop("keeper", None)
                                _ = path.write_text(json.dumps(fields) + "\n")
                        _ = delivery.job.release()
                        change_page.recover_review_messages(change_page.DeliveryStatus(status.root))
                delivered = change_page.read_question_attempt(path)
                send.assert_called_once_with(DWIGHT.id, claimed.message, claimed.message_id)
                self.assertIs(delivered.state, delivery_state.QuestionSendState.SENT)
                self.assertEqual(delivered.message_id, claimed.message_id)
                fields = delivery_state.read_fields(path)
                attempt = cast(dict[str, object], fields["question_attempt"])
                saved_source = cast(dict[str, object], attempt["source"])
                if mode == "old recovery":
                    self.assertNotIn("keeper", saved_source)
                else:
                    self.assertEqual(saved_source["keeper"], keeper)

    def test_park_presets_and_date_save_send_words_to_the_producer(self) -> None:
        for until in ("delivered", "2026-12-03", (NOW + timedelta(hours=1)).isoformat()):
            with self.subTest(until=until):
                item = self.add("Park after the check")
                item = the_list.update(MORTY.id, item.id, {"producer": DWIGHT.id}, source="morty")
                blank, = self.page_action_messages(item, "park", until=until, words=" \n ")
                _ = the_list.unpark(MORTY.id, item.id, source="nate")
                legacy, copy = self.page_action_messages(item, "park", until=until, words="See the check.")
                self.assertEqual(legacy, blank)
                self.assertEqual(copy, (DWIGHT.id, f"Studio: feedback for item {item.number}.\n\n"
                                                 + "Nate's words:\nSee the check."))

    def test_unpark_sends_words_to_the_producer(self) -> None:
        item = self.add("Unpark after the check")
        item = the_list.update(MORTY.id, item.id, {"producer": DWIGHT.id}, source="morty")
        legacy = (MORTY.id, f"Studio: nate unparked item {item.number}.")
        copy = (DWIGHT.id, f"Studio: feedback for item {item.number}.\n\nNate's words:\nCheck this.")
        for words, notices in (("  ", [legacy]), ("Check this.", [legacy, copy])):
            parked = the_list.park(MORTY.id, item.id, NOW + timedelta(days=1), source="nate")
            self.assertEqual(self.page_action_messages(parked, "unpark", words=words), notices)
        saved = list_records.load(MORTY.id, item.id)
        self.assertEqual(self.page_action_messages(saved, "unpark", words="Check this anyway."),
                         [(DWIGHT.id, f"Studio: feedback for item {item.number}.\n\n"
                                      + "Nate's words:\nCheck this anyway.")])

    def test_unschedule_sends_words_to_the_producer(self) -> None:
        for words in (" \n ", "Check this today."):
            with self.subTest(words=words):
                item = the_list.add(MORTY.id, "Clear the schedule", owner=OWNER.id, source="nate", changes={
                    "producer": DWIGHT.id, "state": list_records.ItemState.SCHEDULED,
                    "schedule": list_records.ScheduledRun(NOW + timedelta(days=1), "Check the result."),
                })
                sent = self.page_action_messages(item, "unschedule", words=words)
                expected = [(DWIGHT.id, f"Studio: feedback for item {item.number}.\n\nNate's words:\n{words}")]
                self.assertEqual(sent, expected if words.strip() else [])
                self.assertIs(list_records.load(MORTY.id, item.id).schedule, list_records.NoSchedule.UNSET)

    def test_make_top_priority_sends_words_to_the_producer(self) -> None:
        item = self.add("Check the priority")
        item = the_list.update(MORTY.id, item.id, {"producer": DWIGHT.id}, source="morty")
        self.assertEqual(self.page_action_messages(item, "top", words=" \n "), [])
        self.assertEqual(self.page_action_messages(item, "top", words="Check it first."),
                         [(DWIGHT.id, f"Studio: feedback for item {item.number}.\n\n"
                                      + "Nate's words:\nCheck it first.")])

    def test_park_words_retry_sends_after_alert_without_parking_again(self) -> None:
        root = self.root / "reviews"
        for separate in (False, True):
            with self.subTest(separate=separate):
                item = self.add("Park with notes")
                if separate:
                    item = the_list.update(MORTY.id, item.id, {"producer": DWIGHT.id}, source="morty")
                fields = self.fields(item, "park", until="delivered", words="Check the notes.")
                first = list_page.submit(root, urlencode(fields))
                alert_target = DWIGHT.id
                with (patch.object(change_page, "send_to_staff", side_effect=OSError("offline")) as send,
                      patch.object(change_page, "alert_delivery_failures", return_value=True) as alert):
                    self.assertIsInstance(list_page.deliver_with_outcome(first), change_page.FailedDelivery)
                self.assertEqual(alert.call_count, 2 if separate else 1)
                previous_key = cast(str, send.call_args.kwargs["key"])
                delivery = list_page.action_words_request(root, {key: [value] for key, value in fields.items()})
                assert isinstance(delivery, list_page.ListFeedbackDelivery)
                with (patch.object(change_page, "send_to_staff", side_effect=[
                        change_page.DeliveryUnconfirmed(held=True), OSError("offline")]),
                      patch.object(change_page, "alert_delivery_failures") as repeated):
                    _ = list_page.deliver_with_outcome(delivery, retry_words=True)
                    pending = the_list.feedback_requests(list_records.load(MORTY.id, item.id))[delivery.request]
                    self.assertEqual(pending.state, "pending")
                    self.assertEqual(pending.failed_recipients, (alert_target if separate else MORTY.id,))
                    self.assertIsInstance(list_page.deliver_with_outcome(delivery, retry_words=True), change_page.FailedDelivery)
                    repeated.assert_not_called()
                _ = the_list.unpark(MORTY.id, item.id, source="morty")
                with (patch.object(change_page, "send_to_staff") as retry,
                      patch.object(the_list, "park", side_effect=AssertionError("Park repeated"))):
                    self.assertIsInstance(list_page.deliver_with_outcome(delivery, retry_words=True),
                                          change_page.DeliveryConfirmed)
                retry.assert_called_once()
                self.assertEqual(retry.call_args.args[0], alert_target if separate else MORTY.id)
                self.assertEqual(retry.call_args.kwargs["key"], previous_key)
                self.assertIn("Nate's words:\nCheck the notes.", cast(str, retry.call_args.args[2]))
                self.assertIs(list_records.load(MORTY.id, item.id).parked_until, list_records.NoTimestamp.UNSET)

    @unittest.skipUnless(shutil.which("google-chrome"), "Chrome is required for browser checks")
    def test_studio_redraw_keeps_the_pressed_link(self) -> None:
        target = self.add("Check the menu", number=2)
        source = self.add("Check the menu layout", number=3)
        closed = self.add("Finish the old menu check", number=4)
        _ = the_list.close(MORTY.id, closed.id, "The menu check passed.", source="morty")
        _ = the_list.update(MORTY.id, source.id, {"related_to": (target.number,)}, source="morty")
        row = f"""document.querySelector('[data-list] [data-number="{source.number}"]')"""
        link = f"""recordDetails({row})?.querySelector('[data-list-linked-card]')"""
        overlay = f"""document.querySelector('[data-list-review-dialog][open] [data-list-linked-overlay] [data-number="{target.number}"]')"""
        closed_row = f"""document.querySelector('[data-list] [data-closed-row][data-number="{closed.number}"]')"""
        new_step = "Review the current menu."
        full_redraw = "if(seenHeader){"
        closed_redraw = "await firstContentfulPaint();"
        self.assertIn(full_redraw, list_page.SCRIPT)
        self.assertIn(closed_redraw, list_page.SCRIPT)
        script = list_page.SCRIPT.replace(full_redraw, "window.studioRefreshReady=true;\n " + full_redraw, 1)
        script = script.replace(closed_redraw, closed_redraw + """
  await new Promise(resolve=>{window.releaseClosedRows=resolve;});
  window.studioRefreshReady=true;
""", 1)

        with patch.object(list_page, "SCRIPT", script), self.studio_review_server() as origin:
            for redraw in ("full page", "Closed rows"):
                with self.subTest(redraw=redraw):
                    self.open_studio_review_fixture(origin)
                    self.studio_click(f'{row}?.querySelector(".list-toggle")')

                    def before_release() -> None:
                        if redraw == "full page":
                            _ = the_list.update(MORTY.id, source.id, {"next_step": new_step}, source="morty")
                            _ = self.studio_evaluate("document.dispatchEvent(new Event('review-item-created'))")
                        else:
                            self.studio_wait("Boolean(window.releaseClosedRows)")
                            _ = self.studio_evaluate("window.releaseClosedRows()")
                        self.studio_wait("window.studioRefreshReady===true")

                    self.studio_click(link, before_release=before_release)
                    self.studio_wait(overlay)
                    if redraw == "Closed rows":
                        self.studio_wait(closed_row)
                    else:
                        self.studio_click("document.querySelector('[data-list-review-dialog] [data-close]')")
                        next_step = f"""{row}?.querySelector('[data-label="Next step"]')?.textContent"""
                        self.studio_wait(f'{next_step}?.includes({json.dumps(new_step)})')

    @unittest.skipUnless(shutil.which("google-chrome"), "Chrome is required for browser checks")
    def test_studio_redraw_keeps_the_pressed_chip(self) -> None:
        item = self.add("Check the menu", number=3, marks=frozenset({list_records.ItemMark.NEEDS_ME}))
        chip = 'document.getElementById("filter-show-needs-me")'
        row = 'document.querySelector(\'[data-list-item][data-number="3"]\')'
        redraw = "if(seenHeader){"
        self.assertIn(redraw, list_page.SCRIPT)
        script = list_page.SCRIPT.replace(redraw, "window.studioRefreshReady=true;\n " + redraw, 1)
        with patch.object(list_page, "SCRIPT", script), self.studio_review_server() as origin:
            self.open_studio_review_fixture(origin, "?show=answered")
            self.assertIs(self.studio_evaluate(f"{row}.hidden"), True)
            _ = self.studio_evaluate(f"void (window.pressedStudioChip={chip})")

            def before_release() -> None:
                _ = the_list.update(MORTY.id, item.id, {"next_step": "Review the current menu."}, source="morty")
                _ = self.studio_evaluate("""
 window.studioRefreshReady=false;
 document.dispatchEvent(new Event('review-item-created'));
""")
                self.studio_wait("window.studioRefreshReady===true")

            self.studio_click(chip, before_release=before_release)
            self.studio_wait(f"{chip}!==window.pressedStudioChip")
            self.assertIs(self.studio_evaluate(f'{chip}.getAttribute("aria-pressed")==="true" && !{row}.hidden'), True)

    @unittest.skipUnless(shutil.which("google-chrome"), "Chrome is required for browser checks")
    def test_studio_redraw_keeps_the_pressed_delivered_badge(self) -> None:
        item = self.add("Check the menu")
        chip = 'document.getElementById("filter-show-delivered")'
        badge = f"{chip}.querySelector('.new-mark')"
        redraw = "if(seenHeader){"
        self.assertIn(redraw, list_page.SCRIPT)
        script = list_page.SCRIPT.replace(redraw, "window.studioRefreshReady=true;\n " + redraw, 1)
        with patch.object(list_page, "SCRIPT", script), self.studio_review_server() as origin:
            self.open_studio_review_fixture(origin, "?show=all")
            delivered = the_list.update(MORTY.id, item.id, {"state": list_records.ItemState.DELIVERED}, source="morty")
            _ = self.studio_evaluate("document.dispatchEvent(new Event('review-item-created'))")
            self.studio_wait(badge)

            def before_release() -> None:
                list_page.mark_delivered_seen(self.root / "reviews", frozenset({list_page.ListRecord(MORTY.id, delivered).delivery_key}))
                _ = self.studio_evaluate("""
 window.studioRefreshReady=false;
 document.dispatchEvent(new Event('review-item-created'));
""")
                self.studio_wait("window.studioRefreshReady===true")
                self.assertIs(self.studio_evaluate(f"Boolean({badge})"), True)

            self.studio_click(chip, before_release=before_release)
            self.studio_wait(f'!{badge} && {chip}.getAttribute("aria-pressed")==="true"')

    @unittest.skipUnless(shutil.which("google-chrome"), "Chrome is required for browser checks")
    def test_studio_redraw_holds_an_action_button_under_the_pointer(self) -> None:
        _ = write_config_fixture(conf.path("review_links"), "studio_action_hover_hold_ms=1500\n")
        item = self.add("Check the menu", number=3)
        row = """document.querySelector('[data-list-item][data-number="3"]')"""
        form = f'recordDetails({row}).querySelector("[data-feedback-form]")'
        ready = "if(seenHeader){"
        seen = "applyDeliveredSeen(seenHeader);"
        apply = "keepRowBelowHeader(()=>applyListSnapshot(fresh));"
        self.assertIn(ready, list_page.SCRIPT)
        self.assertIn(seen, list_page.SCRIPT)
        self.assertIn(apply, list_page.SCRIPT)
        script = list_page.SCRIPT.replace(ready, """
 if(window.holdRedraw) await new Promise(resolve=>{window.releaseRedraw=resolve;});
 """ + ready, 1)
        timer = "setTimeout(()=>clearStudioPointerHold(hold),duration)"
        self.assertIn(timer, script)
        script = script.replace(timer, "setTimeout(()=>{window.hoverExpired=true;clearStudioPointerHold(hold);},duration)", 1)
        script = script.replace(seen, seen + "window.onDeliveredHeader?.();", 1)
        script = script.replace(apply, apply + "window.redrawApplied=true;", 1)

        with (patch.object(list_page, "SCRIPT", script),
              patch.object(change_page, "send_question", return_value=question_outcome()),
              self.studio_review_server() as origin):
            self.open_studio_review_fixture(origin, "?show=all")
            self.studio_click(f'{row}.querySelector(".list-toggle")')
            self.studio_wait(form)
            browser = self.chrome()

            def pointer(event: str, point: dict[str, float]) -> None:
                _ = browser.command("Input.dispatchMouseEvent", {
                    **point, "type": event, "button": "none" if event == "mouseMoved" else "left",
                    "buttons": int(event == "mousePressed"), "clickCount": int(event != "mouseMoved"),
                }, browser.session)

            for index, (action, event) in enumerate((
                ("question", "rest"), ("question", "leave"), ("question", "click"), ("read", "click"),
            ), start=1):
                with self.subTest(action=action, event=event):
                    button = f"""{form}.querySelector('[value="{action}"]')"""
                    pointer("mouseMoved", {"x": 0, "y": 0})
                    _ = the_list.update(MORTY.id, item.id, {
                        "latest_status": " ".join(["Read the current result."] * (index * 12)),
                    }, source="morty")
                    # A page load can show a kept page first. Its own refresh must not wait for a release.
                    _ = self.studio_evaluate("""
 window.holdRedraw=true;
 window.releaseRedraw=null;
 window.hoverExpired=false;
 window.redrawApplied=false;
 document.dispatchEvent(new Event('review-item-created'));
""")
                    self.studio_wait("Boolean(window.releaseRedraw)")
                    point = cast(dict[str, float], self.studio_evaluate(f"""(()=>{{
 const button={button};
 button.scrollIntoView({{block:'center',behavior:'instant'}});
 const rect=button.getBoundingClientRect();
 return {{x:rect.x+rect.width/2,y:rect.y+rect.height/2}};
}})()"""))
                    pointer("mouseMoved", point)
                    self.assertIs(self.studio_evaluate(f"{button}.matches(':hover')"), True)
                    if action == "question" and event == "click":
                        _ = self.studio_evaluate(f"""
 {form}.elements.words.value='Does the check pass?';
 {form}.elements.words.dispatchEvent(new Event('input'));
""")
                    if event == "rest":
                        self.assertIs(self.studio_evaluate("""
 new Promise(resolve=>{
  window.onDeliveredHeader=()=>{window.onDeliveredHeader=null;resolve(true);};
  setTimeout(()=>resolve(false),Number(document.querySelector('[data-list]').dataset.actionHoverHoldMs));
  window.releaseRedraw();
 })
"""), True)
                        self.studio_wait("window.redrawApplied===true")
                        continue
                    _ = self.studio_evaluate("window.releaseRedraw()")
                    self.assertIs(self.studio_evaluate(f"!window.redrawApplied && {button}.matches(':hover')"), True)
                    if event == "click":
                        pointer("mousePressed", point)
                        self.assertIs(self.studio_evaluate("window.redrawApplied"), False)
                        pointer("mouseReleased", point)
                        if action == "question":
                            self.studio_wait(f'{row}.dataset.waitingForAnswer==="true"')
                            self.answer_studio_question(item)
                            self.open_studio_review_fixture(origin, "?show=answered")
                            self.studio_click(f'{row}.querySelector(".list-toggle")')
                            self.studio_wait(form)
                        else:
                            self.studio_wait(f'{row}.dataset.unreadAnswer==="false"')
                            self.assertFalse(list_records.unread_answer_ids(list_records.load(MORTY.id, item.id)))
                    else:
                        pointer("mouseMoved", {"x": 0, "y": 0})
                        self.studio_wait("window.redrawApplied===true")
                        self.assertIs(self.studio_evaluate("window.hoverExpired"), False)

    def failed_words(self, kind: str, words: str) -> list_records.ListItem:
        """Save the words of one action or answer, and let the first send fail."""
        root = self.root / "reviews"
        item = self.add("Fix the menu", item_type=list_records.ItemType.BUG)
        with (patch.object(change_page, "send_to_staff", side_effect=OSError("The owner is offline.")),
              patch.object(change_page, "alert_delivery_failures", return_value=True)):
            if kind == "works":
                submission = list_page.submit(root, urlencode(self.fields(item, kind, words=words)))
                outcome = list_page.deliver_with_outcome(submission)
            else:
                if kind == "answer":
                    ask = the_list.add_ask(MORTY.id, item.id, kind=list_records.AskKind.CHOICE, target=OWNER.id,
                                           what="Check the totals.", why="The report needs a check.", config=False,
                                           requester=OWNER.id, source=OWNER.name,
                                           details=list_records.ChoiceDetails(("Keep", "Undo"), "The team updates the report.")).ask
                else:
                    ask = the_list.add_ask(MORTY.id, item.id, kind=list_records.AskKind.APPROVAL, target=OWNER.id, what="Run it.",
                                           why="It needs approval.", config=False, requester=MORTY.id, source=MORTY.name)
                token = list_page.signed_token(list_page.form_secret(root), MORTY.id, item.id, go_ledger.token_prefix(ask.ask_id))
                body = dict(keeper=MORTY.id, id=item.id, ask=ask.ask_id, token=token, page=list_page.PAGE_PATH, words=words,
                            **({"answer": "Undo"} if kind == "answer" else {}))
                receipt, _ = list_page.save_go(root, root, urlencode(body), "192.0.2.2")
                outcome = list_page.deliver_go(root, receipt)
        self.assertIsInstance(outcome, change_page.FailedDelivery)
        return item

    def fail_message(self, item: list_records.ListItem, notice: list_records.PageFeedback) -> None:
        """Save one more message for the item, and let its first send fail."""
        saved = the_list.save_feedback(MORTY.id, item.id, notice)
        with (patch.object(change_page, "send_to_staff", side_effect=OSError("The owner is offline.")),
              patch.object(change_page, "alert_delivery_failures", return_value=True)):
            outcome = list_page.deliver_with_outcome(list_page.ListFeedbackDelivery(MORTY.id, item.id, saved.request))
        self.assertIsInstance(outcome, change_page.FailedDelivery)

    def check_pending_retry(self, kind: str, label: str) -> None:
        """Fail one Retry, load the page during a second Retry, and check the texts from each press to the end."""
        pending, sent, missing = "Saved. Delivery is pending.", "Sent the saved words.", "Not sent to "
        with patch.dict(os.environ, {"XDG_STATE_HOME": str(self.root / "state")}):
            item = self.failed_words(kind, "The menu shows the choice again.")
            first: Future[None] = Future()
            second: Future[None] = Future()
            sends = [first]
            pressed, entered = threading.Event(), threading.Event()

            def hold(*_args: object, **_options: object) -> None:
                if not pressed.is_set():
                    raise OSError("The owner is offline.")
                entered.set()
                sends[-1].result(TEST_HANG_GUARD_SECS)

            row = f"""document.querySelector('[data-number="{item.number}"]')"""
            retry = f"recordDetails({row})?.querySelector('[data-action-words-retries] button')"
            shows = "document.body.innerText.includes({})".format
            show = "?show=" + ("closed" if kind == "works" else "all")

            def open_item(origin: str) -> None:
                self.open_studio_review_fixture(origin, show)
                self.studio_wait(f"Boolean({row}?.getClientRects().length)")
                _ = self.studio_evaluate(f"recordIsOpen({row}) || {row}.querySelector('.list-toggle').click()")
                # Each painted frame shows one of the two texts.
                _ = self.studio_evaluate(f"""(()=>{{
 globalThis.bothTexts=0;
 const look=()=>{{
  if({shows(json.dumps(missing))} && ({shows(json.dumps(pending))} || {shows(json.dumps(sent))})) globalThis.bothTexts++;
  requestAnimationFrame(look);
 }};
 globalThis.watchTexts=()=>requestAnimationFrame(look);
}})()""")

            with (patch.object(change_page, "send_to_staff", side_effect=hold),
                  patch.object(change_page, "alert_delivery_failures", return_value=True),
                  self.studio_review_server() as origin):
                try:
                    open_item(origin)
                    self.studio_wait(f"{retry}?.textContent==={json.dumps(label)} && {shows(json.dumps(missing))}")
                    _ = self.studio_evaluate("watchTexts()")
                    pressed.set()
                    _ = self.studio_evaluate(f"{retry}.click()")
                    self.assertIs(self.studio_evaluate(f"{shows(json.dumps(pending))} && !{shows(json.dumps(missing))}"), True)
                    self.assertTrue(entered.wait(TEST_HANG_GUARD_SECS))
                    first.set_exception(OSError("The owner is still offline."))
                    self.studio_wait(f"{retry}?.textContent==={json.dumps(label)} && {shows(json.dumps(missing))}")
                    self.assertIs(self.studio_evaluate(shows(json.dumps(pending))), False)

                    sends.append(second)
                    entered.clear()
                    _ = self.studio_evaluate(f"{retry}.click()")
                    self.assertTrue(entered.wait(TEST_HANG_GUARD_SECS))
                    self.assertEqual(self.studio_evaluate("globalThis.bothTexts"), 0)
                    # The row of a closed card also hides the old failure after a page load.
                    self.open_studio_review_fixture(origin, show)
                    self.studio_wait(f"{row}?.getClientRects().length && !{shows(json.dumps(missing))}")
                    self.assertIs(self.studio_evaluate(f"recordIsOpen({row})"), False)
                    open_item(origin)
                    self.studio_wait(f"{shows(json.dumps(pending))} && !{shows(json.dumps(missing))} && !{retry}")
                    _ = self.studio_evaluate("watchTexts()")
                finally:
                    second.set_result(None)
                self.studio_wait(f"{shows(json.dumps(sent))} && !{shows(json.dumps(pending))} && !{retry}")
                self.assertEqual(self.studio_evaluate("globalThis.bothTexts"), 0)

    @unittest.skipUnless(shutil.which("google-chrome"), "Chrome is required for browser checks")
    def test_retry_words_shows_the_pending_text_until_its_send_ends(self) -> None:
        self.check_pending_retry("works", "Retry words")

    @unittest.skipUnless(shutil.which("google-chrome"), "Chrome is required for browser checks")
    def test_retry_go_shows_the_pending_text_until_its_send_ends(self) -> None:
        self.check_pending_retry("go", "Retry Go delivery")

    @unittest.skipUnless(shutil.which("google-chrome"), "Chrome is required for browser checks")
    def test_retry_answer_shows_the_pending_text_until_its_send_ends(self) -> None:
        self.check_pending_retry("answer", "Retry answer delivery")

    @unittest.skipUnless(shutil.which("google-chrome"), "Chrome is required for browser checks")
    def test_a_confirmed_retry_shows_sent_only_after_the_delivery(self) -> None:
        with patch.dict(os.environ, {"XDG_STATE_HOME": str(self.root / "state")}):
            item = self.failed_words("works", "The menu shows the choice again.")
            online = threading.Event()

            def send(*_args: object, **_options: object) -> change_page.DeliveryConfirmed:
                if not online.is_set():
                    raise OSError("The owner is offline.")
                return change_page.DeliveryConfirmed()

            row = f"""document.querySelector('[data-number="{item.number}"]')"""
            retry = f"recordDetails({row})?.querySelector('[data-action-words-retries] button')"
            missing = f"document.body.innerText.includes({json.dumps(f'Not sent to {OWNER.name}.')})"
            with (patch.object(change_page, "send_to_staff", side_effect=send),
                  patch.object(change_page, "alert_delivery_failures", return_value=True),
                  self.studio_review_server() as origin):
                self.open_studio_review_fixture(origin, "?show=closed")
                self.studio_wait(f"Boolean({row}?.getClientRects().length)")
                _ = self.studio_evaluate(f"recordIsOpen({row}) || {row}.querySelector('.list-toggle').click()")
                self.studio_wait(f"Boolean({retry}) && {missing}")
                self.studio_review_check(r"""
 const request=window.fetch;
 window.fetch=async(url,options)=>{
  const response=await request(url,options);
  if(options?.method!=='POST' || new URLSearchParams(options.body).get('action')!=='retry-words') return response;
  // Another page reads and confirms the reply before this page can read it.
  const id=new Headers(options.headers).get('X-Undo-Request'),address='/send-hold/'+id;
  while((await request(address,{cache:'no-store'})).status===202);
  await request(address+'/confirm',{method:'POST',headers:{'X-Undo-Request':id}});
  window.confirmedReply=await request(address,{cache:'no-store'});
  return confirmedReply.clone();
 };
 window.sentTexts=0;
 const look=()=>{
  if(document.body.innerText.includes('Sent the saved words.')) sentTexts++;
  requestAnimationFrame(look);
 };
 look();
""")
                _ = self.studio_evaluate(f"{retry}.click()")
                self.studio_wait(f"window.confirmedReply && {retry} && {missing}")
                self.assertEqual(self.studio_evaluate("confirmedReply.headers.get('X-Send-Hold-Outcome')"), "confirmed")
                self.assertEqual(self.studio_evaluate("sentTexts"), 0)
                online.set()
                _ = self.studio_evaluate(f"{retry}.click()")
                self.studio_wait(f"document.body.innerText.includes('Sent the saved words.') && !{retry}")

    @unittest.skipUnless(shutil.which("google-chrome"), "Chrome is required for browser checks")
    def test_a_confirmed_go_shows_its_failed_send(self) -> None:
        item = self.add("Push the branch", number=1)
        _ = the_list.add_ask(MORTY.id, item.id, kind=list_records.AskKind.GO, target=OWNER.id, what="Push the branch.",
                             why="The push needs approval.", config=False, requester=MORTY.id, source=MORTY.name)
        with (patch.dict(os.environ, {"XDG_STATE_HOME": str(self.root / "state")}),
              patch.object(change_page, "send_to_staff", side_effect=OSError("The owner is offline.")),
              patch.object(change_page, "alert_delivery_failures", return_value=True),
              self.studio_review_server() as origin):
            self.open_studio_review_fixture(origin, "#show=needs-me")
            self.studio_wait("document.querySelector('[data-go-box-form=go] button')?.getClientRects().length")
            self.studio_review_check(r"""
 const request=window.fetch;
 window.fetch=async(url,options)=>{
  const response=await request(url,options);
  if(options?.method!=='POST' || new URL(url,location.href).pathname!==GO_PATH ||
   new URLSearchParams(options.body).has('delivery-mode')) return response;
  // Another page reads and confirms the reply before this page can read it.
  const id=new Headers(options.headers).get('X-Undo-Request'),address='/send-hold/'+id;
  while((await request(address,{cache:'no-store'})).status===202);
  await request(address+'/confirm',{method:'POST',headers:{'X-Undo-Request':id}});
  window.confirmedReply=await request(address,{cache:'no-store'});
  return confirmedReply.clone();
 };
 document.querySelector('[data-go-box-form=go] button').click();
""".replace("GO_PATH", json.dumps(go_ledger.GO_PATH)))
            self.studio_wait("window.confirmedReply && "
                             + "document.querySelector('[data-for-you-notice]').textContent.startsWith('Not sent: Delivery failed: ')")
            self.assertEqual(self.studio_evaluate("confirmedReply.headers.get('X-Send-Hold-Outcome')"), "confirmed")
            self.assertIs(self.studio_evaluate("document.querySelector('[data-for-you-notice]').checkVisibility()"), True)
        saved, = list_records.load(MORTY.id, item.id).asks
        self.assertIs(saved.is_open, False)

    @unittest.skipUnless(shutil.which("google-chrome"), "Chrome is required for browser checks")
    def test_a_retry_keeps_the_name_that_a_message_without_words_misses(self) -> None:
        with patch.dict(os.environ, {"XDG_STATE_HOME": str(self.root / "state")}):
            item = self.failed_words("works", "The menu shows the choice again.")
            self.fail_message(item, list_records.PageFeedback(uuid4().hex, "Check the menu.", recipient=OWNER.id))
            row = f"""document.querySelector('[data-number="{item.number}"]')"""
            retry = f"recordDetails({row})?.querySelector('[data-action-words-retries] button')"
            missing = f"document.body.innerText.includes({json.dumps(f'Not sent to {OWNER.name}.')})"
            with (patch.object(change_page, "send_to_staff", return_value=change_page.DeliveryConfirmed()),
                  self.studio_review_server() as origin):
                self.open_studio_review_fixture(origin, "?show=closed")
                self.studio_wait(f"Boolean({row}?.getClientRects().length)")
                _ = self.studio_evaluate(f"recordIsOpen({row}) || {row}.querySelector('.list-toggle').click()")
                self.studio_wait(f"Boolean({retry})")
                self.assertIs(self.studio_evaluate(f"({retry}.click(),{missing})"), True)
                self.studio_wait("document.body.innerText.includes('Sent the saved words.')")
                self.assertIs(self.studio_evaluate(missing), True)

    def test_a_preview_keeps_the_name_that_a_message_without_a_button_misses(self) -> None:
        root = self.root / "reviews"
        with patch.dict(os.environ, {"XDG_STATE_HOME": str(self.root / "state")}):
            item = self.failed_words("works", "The menu shows the choice again.")
            fields = {key: [value] for key, value in self.fields(item, "read").items()}
            # A Retry button can send the first message. No button can send the second one.
            for request, kept in ((uuid4().hex, None), (f"later-words-{uuid4().hex * 2}", (OWNER.name,))):
                with self.subTest(request=request):
                    self.fail_message(item, list_records.PageFeedback(
                        request, "Check the menu.", action="action-words", recipient=OWNER.id, carries_action_words=True))
                    previews = [retry["preview"] for retry in list_page.saved_words_retries(root, root, fields)]
                    self.assertEqual([(preview.get("failed"), preview.get("still_missing")) for preview in previews],
                                     [((OWNER.name,), kept)] * 2)

    @unittest.skipUnless(shutil.which("google-chrome"), "Chrome is required for browser checks")
    def test_a_page_load_during_a_retry_keeps_the_name_that_other_words_miss(self) -> None:
        send: Future[None] = Future()
        entered = threading.Event()

        def hold(*_args: object, **_options: object) -> None:
            entered.set()
            send.result(TEST_HANG_GUARD_SECS)

        script = list_page.SCRIPT.removesuffix("})();") + "Object.assign(window,{latestActionWordsChecks});})();"
        with patch.dict(os.environ, {"XDG_STATE_HOME": str(self.root / "state")}):
            item = self.failed_words("works", "The menu shows the choice again.")
            self.fail_message(item, list_records.PageFeedback(
                uuid4().hex, "Check the menu.", action="action-words", recipient=OWNER.id, carries_action_words=True))
            row = f"""document.querySelector('[data-number="{item.number}"]')"""
            retry = f"recordDetails({row})?.querySelector('[data-action-words-retries] button')"
            missing = f"{row}.innerText.includes({json.dumps(f'Not sent to {OWNER.name}.')})"
            with (patch.object(list_page, "SCRIPT", script), patch.object(change_page, "send_to_staff", side_effect=hold),
                  self.studio_review_server() as origin):
                try:
                    self.open_studio_review_fixture(origin, "?show=closed")
                    self.studio_wait(f"Boolean({row}?.getClientRects().length)")
                    _ = self.studio_evaluate(f"recordIsOpen({row}) || {row}.querySelector('.list-toggle').click()")
                    self.studio_wait(f"Boolean({retry})")
                    _ = self.studio_evaluate(f"{retry}.click()")
                    self.assertTrue(entered.wait(TEST_HANG_GUARD_SECS))
                    self.open_studio_review_fixture(origin, "?show=closed")
                    self.studio_wait("latestActionWordsChecks.size")
                    self.assertIs(self.studio_evaluate(f"recordIsOpen({row})"), False)
                    self.assertIs(self.studio_evaluate(missing), True)
                finally:
                    send.set_result(None)
                self.studio_wait("!latestActionWordsChecks.size")
                self.assertIs(self.studio_evaluate(missing), True)

    @unittest.skipUnless(shutil.which("google-chrome"), "Chrome is required for browser checks")
    def test_a_refresh_during_the_first_send_keeps_the_end_of_the_answer(self) -> None:
        self.check_refresh_during_the_first_send(late_reply=False)

    @unittest.skipUnless(shutil.which("google-chrome"), "Chrome is required for browser checks")
    def test_a_first_reply_after_the_refresh_keeps_the_end_of_the_answer(self) -> None:
        self.check_refresh_during_the_first_send(late_reply=True)

    def check_refresh_during_the_first_send(self, *, late_reply: bool) -> None:
        item = self.add("Fix the menu", item_type=list_records.ItemType.BUG)
        _ = the_list.add_ask(MORTY.id, item.id, kind=list_records.AskKind.CHOICE, target=OWNER.id,
                             what="Check the totals.", why="The report needs a check.", config=False,
                             requester=OWNER.id, source=OWNER.name,
                             details=list_records.ChoiceDetails(("Keep", "Undo"), "The team updates the report."))
        send: Future[None] = Future()
        entered = threading.Event()
        deliveries: list[str] = []
        read_retries = list_page.saved_words_retries
        item_delivery = serve.ReviewLinksServer.item_delivery
        saved, replied = threading.Event(), threading.Event()
        if not late_reply:
            replied.set()

        @contextmanager
        def delivery(server: serve.ReviewLinksServer, pending: bool,
                     subject: serve.SendSubject | None = None) -> Generator[str]:
            with item_delivery(server, pending, subject) as check:
                saved.set()
                self.assertTrue(replied.wait(TEST_HANG_GUARD_SECS))
                yield check

        def hold(*_args: object, **_options: object) -> None:
            entered.set()
            send.result(TEST_HANG_GUARD_SECS)

        def retries(root: Path, ledger: Path, fields: dict[str, list[str]],
                    sends: Mapping[str, str] | None = None) -> list_page.SavedWordsRetries:
            result = read_retries(root, ledger, fields, sends)
            deliveries.extend(retry.get("delivery", "") for retry in result.retries)
            return result

        row = f"""document.querySelector('[data-number="{item.number}"]')"""
        details = f"recordDetails({row})"
        field = f"{details}?.querySelector('[data-feedback-form] textarea[name=words]')"
        retry = f"{details}?.querySelector('[data-action-words-retries] button')"
        script = (list_page.SCRIPT.removesuffix("})();")
                  + "Object.assign(window,{refresh,readingSavedWords,latestActionWordsChecks,"
                  + "readListDetail,restoreSavedWordsRetries});})();")
        with (patch.dict(os.environ, {"XDG_STATE_HOME": str(self.root / "state")}),
              patch.object(list_page, "SCRIPT", script),
              patch.object(change_page, "send_to_staff", side_effect=hold),
              patch.object(list_page, "saved_words_retries", side_effect=retries),
              patch.object(serve.ReviewLinksServer, "item_delivery", delivery),
              self.studio_review_server() as origin):
            try:
                self.open_studio_review_fixture(origin, "?show=all")
                self.studio_wait(f"Boolean({row}?.getClientRects().length)")
                _ = self.studio_evaluate(f"recordIsOpen({row}) || {row}.querySelector('.list-toggle').click()")
                self.studio_wait(f"Boolean({field}) && !readingSavedWords.size")
                _ = self.studio_evaluate(f"""Object.assign({field},{{value:'The menu shows the choice again.'}});
{field}.dispatchEvent(new Event('input'));
{details}.querySelector('[data-ask] button[value="Undo"]').click()""")
                self.assertTrue(saved.wait(TEST_HANG_GUARD_SECS))
                if late_reply:
                    # The page reads the running send before the reply of its own press.
                    _ = self.studio_evaluate(f"""(async()=>{{
 const detail=document.createElement('template');
 detail.innerHTML=await readListDetail({row}.dataset.key,'after the press');
 await restoreSavedWordsRetries({row},detail.content.querySelector('[data-saved-words-retries]'));
 [globalThis.restoredCheck]=latestActionWordsChecks.values();
}})()""")
                    self.assertIs(self.studio_evaluate("Boolean(restoredCheck)"), True)
                    replied.set()
                    self.studio_wait("latestActionWordsChecks.size && !new Set(latestActionWordsChecks.values()).has(restoredCheck)")
                self.assertTrue(entered.wait(TEST_HANG_GUARD_SECS))
                _ = self.studio_evaluate("""(async()=>{
 const wait=()=>new Promise(resolve=>setTimeout(resolve,25));
 while(!latestActionWordsChecks.size) await wait();
 await refresh();
})()""")
                self.studio_wait(f"Boolean({field}) && !readingSavedWords.size")
                self.assertTrue(any(deliveries), "The refresh did not read the running send.")
                self.assertIs(self.studio_evaluate(f"Boolean({retry})"), False)
                if late_reply:
                    self.studio_wait(f"{details}.innerText.includes('Saved. Delivery is pending.')")
            finally:
                replied.set()
                send.set_result(None)
            self.studio_wait("!latestActionWordsChecks.size")
            self.studio_wait(f"{row}.innerText.includes('You answered Undo.') && !{field}.value && !{retry}")
            self.assertIs(self.studio_evaluate("document.body.innerText.includes('Sent the saved words.')"), False)

    @unittest.skipUnless(shutil.which("google-chrome"), "Chrome is required for browser checks")
    def test_closed_bug_offers_retry_after_works_words_fail(self) -> None:
        root = self.root / "reviews"
        words = "The menu shows the choice again."
        reason = "The owner is still offline."
        # Reload the detail while the card retains its notice.
        script = (list_page.SCRIPT.removesuffix("})();")
                  + "\nwindow.reloadLinkedListDetail=()=>loadListDetail(activeListCard().item,activeListCard().view);\n})();")
        for linked in (False, True):
            with self.subTest(linked=linked):
                item = self.add("Fix the menu", item_type=list_records.ItemType.BUG)
                submission = list_page.submit(root, urlencode(self.fields(item, "works", words=words)))
                with (patch.dict(os.environ, {"XDG_STATE_HOME": str(self.root / "state")}),
                      patch.object(change_page, "send_to_staff", side_effect=OSError("The owner is offline.")),
                      patch.object(change_page, "alert_delivery_failures", return_value=True)):
                    self.assertIsInstance(list_page.deliver_with_outcome(submission), change_page.FailedDelivery)
                self.assertIs(list_records.load(MORTY.id, item.id).state, list_records.ItemState.CLOSED)

                selector = f'[data-number="{item.number}"]'
                source = self.add("Check the menu layout") if linked else None
                if source is not None:
                    _ = the_list.update(MORTY.id, source.id, {"related_to": (item.number,)}, source="morty")
                    selector = f'[data-list-linked-overlay] {selector}'
                row = f"document.querySelector({json.dumps(selector)})"
                retry = f"""recordDetails({row})?.querySelector('[data-action-words-retries] button')"""
                status = f"""recordDetails({row})?.querySelector('[data-send-status]')"""
                visible = f"!{status}.hidden && Boolean({status}.getClientRects().length)"
                failure = f"{status}?.textContent==={json.dumps(f'Delivery failed: {reason}')} && {visible}"
                with (patch.dict(os.environ, {"XDG_STATE_HOME": str(self.root / "state")}),
                      patch.object(change_page, "send_to_staff") as send,
                      patch.object(change_page, "alert_delivery_failures", return_value=False),
                      patch.object(list_page, "SCRIPT", script),
                      self.studio_review_server() as origin):
                    if source is not None:
                        self.open_studio_review_fixture(origin)
                        source_row = f"""document.querySelector('[data-number="{source.number}"]')"""
                        # The Closed rows can arrive between the press and the release and redraw the table,
                        # so a pointer click can open nothing. The element click opens the row at once.
                        self.studio_wait(f'Boolean({source_row}?.querySelector(".list-toggle"))')
                        _ = self.studio_evaluate(f'{source_row}.querySelector(".list-toggle").click()')
                        link = f"""recordDetails({source_row})?.querySelector('[data-list-linked-card]')"""
                        self.studio_wait(link)
                        self.studio_click(link)
                    else:
                        self.open_studio_review_fixture(origin, "?show=closed")
                        self.studio_wait(f'Boolean({row}?.getClientRects().length)')
                        self.studio_click(f'{row}?.querySelector(".list-toggle")')
                    self.studio_wait(f'{retry}?.textContent==="Retry words"')
                    self.assertIs(self.studio_evaluate(
                        f'{retry}.closest("li").querySelector("[data-words-retry-text]")?.textContent==={json.dumps(words)}'
                    ), True)
                    if linked:
                        send.side_effect = RuntimeError(reason)
                        _ = self.studio_evaluate(f"globalThis.beforeWorksRetry={retry}")
                        self.studio_click(retry)
                        self.studio_wait(f"{retry}?.matches(':enabled') && {retry}!==globalThis.beforeWorksRetry")
                        send.assert_called_once()
                        self.studio_wait(failure)
                        self.assertIs(self.studio_evaluate(
                            f"(async()=>{{const previous={status};"
                            + "await reloadLinkedListDetail();"
                            + f"return Boolean({status} && {status}!==previous);}})()"
                        ), True)
                        self.studio_wait(failure)
                        send.reset_mock(side_effect=True)
                    # The detail can redraw between the press and the release, so a pointer click can send nothing.
                    # The element click sends from the enabled button at once.
                    self.studio_wait(f"{retry}?.matches(':enabled')")
                    _ = self.studio_evaluate(f"{retry}.click()")
                    self.studio_wait(f'!({retry})')
                    self.studio_wait(f"{status}?.textContent==='Sent the saved words.' && {visible}")
                send.assert_called_once()
                self.assertEqual(send.call_args.args[0], OWNER.id)
                self.assertIn(words, cast(str, send.call_args.args[2]))
                self.assertIs(list_records.load(MORTY.id, item.id).state, list_records.ItemState.CLOSED)

    def test_park_words_stay_retryable_when_the_keepers_send_is_pending(self) -> None:
        root = self.root / "reviews"
        item = self.add("Park with notes")
        fields = self.fields(item, "park", until="delivered", words="Check the notes.")
        submission = list_page.submit(root, urlencode(fields))
        delivery = list_page.action_words_request(root, {key: [value] for key, value in fields.items()})
        assert isinstance(delivery, list_page.ListFeedbackDelivery)
        self.assertEqual(delivery.request, fields["request"])
        with (patch.object(change_page, "send_to_staff", return_value=change_page.DeliveryUnconfirmed()) as pending,
              patch.object(change_page, "alert_delivery_failures") as alert):
            self.assertIsInstance(list_page.deliver_with_outcome(submission), change_page.DeliveryUnconfirmed)
            self.assertIsInstance(list_page.words_delivery_status(delivery), change_page.DeliveryUnconfirmed)
            list_page.recover_pending(root)
        self.assertEqual(pending.call_args_list, [pending.call_args, pending.call_args])
        alert.assert_not_called()
        self.assertEqual(pending.call_args.args[0], MORTY.id)
        self.assertIn("Nate's words:\nCheck the notes.", cast(str, pending.call_args.args[2]))
        saved = list_records.load(MORTY.id, item.id)
        self.assertEqual(the_list.feedback_requests(saved)[delivery.request].state, "pending")
        log = list_page.item_log(list_page.ListRecord(MORTY.id, saved), NOW,
                                 staff_names.StaffNames(staff.snapshot()), frozenset()).markup
        self.assertIn("Feedback delivery unconfirmed to", log)
        self.assertIn("Check the notes.", log)
        self.assertNotIn("Feedback sent to", log)
        _ = the_list.unpark(MORTY.id, item.id, source="morty")
        with (patch.object(change_page, "send_to_staff") as send,
              patch.object(the_list, "park", side_effect=AssertionError("Park repeated"))):
            for _ in range(2):
                self.assertIsInstance(list_page.deliver_with_outcome(delivery, retry_words=True),
                                      change_page.DeliveryConfirmed)
        self.assertEqual(send.call_args_list, [pending.call_args])
        self.assertIsInstance(list_page.words_delivery_status(delivery), change_page.DeliveryConfirmed)
        self.assertIs(list_records.load(MORTY.id, item.id).parked_until, list_records.NoTimestamp.UNSET)

    def test_blank_actions_keep_the_original_delivery_rules(self) -> None:
        root = self.root / "reviews"
        for action in ("park", "unpark", "read", "tell", "remove"):
            for box in ("", " \n "):
                for transport, alert_ok in ((None, True), ("pending", True), ("refused", True),
                                            ("offline", True), ("offline", False), ("refused", False)):
                    with self.subTest(action=action, box=box, transport=transport, alert_ok=alert_ok):
                        marks = frozenset({list_records.ItemMark.NEEDS_ME}) if action == "read" else list_records.NO_ITEM_MARKS
                        item = self.add("Check the existing notice", marks=marks)
                        item = the_list.update(MORTY.id, item.id, {"producer": DWIGHT.id}, source="morty")
                        if action == "unpark":
                            item = the_list.park(MORTY.id, item.id, NOW + timedelta(days=1), source="morty")
                        words = box + "Keep these words." + box if action == "tell" else box
                        fields = self.fields(item, action, until="delivered" if action == "park" else "", words=words)
                        submission = list_page.submit(root, urlencode(fields))
                        error = (change_page.FinalSendFailure("refused") if transport == "refused"
                                 else OSError("offline") if transport == "offline" else None)
                        unconfirmed = transport == "pending"
                        result = change_page.DeliveryUnconfirmed() if unconfirmed else transport
                        with (patch.object(change_page, "send_to_staff",
                                           return_value=result, side_effect=error) as send,
                              patch.object(change_page, "alert_delivery_failures", return_value=alert_ok) as alert):
                            list_page.deliver(submission)
                        send.assert_called_once()
                        self.assertEqual(alert.call_count, int(error is not None and not unconfirmed))
                        saved = list_records.load(MORTY.id, item.id)
                        notice, = the_list.feedback_requests(saved).values()
                        recipient = DWIGHT.id if action in ("read", "tell") else MORTY.id
                        self.assertEqual(notice.recipient_id(MORTY.id), recipient)
                        self.assertTrue(all(attempt.args[0] == recipient for attempt in send.call_args_list))
                        source = list_records.folder(MORTY.id) / f"{item.id}.md"
                        key = change_page.review_delivery_key(source, item.id, fields["request"])
                        self.assertTrue(all(attempt.kwargs["key"] == key for attempt in send.call_args_list))
                        expected = "sent" if error is None else "alerted" if alert_ok else "pending"
                        if unconfirmed:
                            expected = "pending"
                        self.assertEqual(notice.state, expected)
                        self.assertNotIn("Nate's words:", notice.words)
                        if action == "park":
                            self.assertIs(saved.parked_until, list_records.ParkUntilDelivered.DELIVERED)
                        elif action == "unpark":
                            self.assertIs(saved.parked_until, list_records.NoTimestamp.UNSET)
                        elif action == "remove":
                            self.assertIs(saved.state, list_records.ItemState.CLOSED)
                        else:
                            self.assertIs(saved.state, list_records.ItemState.WORKING)
        for words in ("", " \n "):
            item = self.add("Skip blank Tell")
            with self.assertRaises(ValueError):
                _ = list_page.submit(root, urlencode(self.fields(item, "tell", words=words)))

    def test_go_words_keep_the_original_delivery_rules(self) -> None:
        root = self.root / "reviews"
        for words in ("", " \n ", "Check the result."):
            for transport, alert_ok in ((None, True), ("pending", True), ("refused", True),
                                        ("offline", True), ("offline", False), ("refused", False)):
                with self.subTest(words=words, transport=transport, alert_ok=alert_ok):
                    item = self.add("Check the ask")
                    ask = the_list.add_ask(MORTY.id, item.id, kind=list_records.AskKind.GO, target=OWNER.id,
                                           what="Run the check.", why="The check needs approval.",
                                           config=False, requester=MORTY.id, source="morty")
                    token = list_page.signed_token(list_page.form_secret(root), MORTY.id, item.id,
                                                   go_ledger.token_prefix(ask.ask_id))
                    fields = dict(keeper=MORTY.id, id=item.id, ask=ask.ask_id, token=token, page="/console/list.html")
                    if words:
                        fields["words"] = words
                    go_id, _ = list_page.save_go(root, root, urlencode(fields), "192.0.2.2")
                    error = (change_page.FinalSendFailure("refused") if transport == "refused"
                             else OSError("offline") if transport == "offline" else None)
                    with (patch.object(change_page, "send_to_staff",
                                       return_value=transport, side_effect=error) as send,
                          patch.object(change_page, "alert_delivery_failures", return_value=alert_ok) as alert):
                        _ = list_page.deliver_go(root, go_id)
                    recipients = (OWNER.id, MORTY.id)
                    self.assertEqual([attempt.args[0] for attempt in send.call_args_list],
                                     list(recipients))
                    self.assertEqual([cast(change_page.DeliveryFailure, call.args[0][0]).recipient for call in alert.call_args_list],
                                     list(recipients) if error else [])
                    entry = go_ledger.read(root, go_id)
                    self.assertEqual(entry["sent"], dict.fromkeys(recipients, error is None))
                    self.assertEqual(entry["reported"], dict.fromkeys(recipients, error is not None))
                    self.assertTrue(all(cast(str, attempt.args[2]).partition("\n\nNate's words:\n")[2] == words.strip()
                                        for attempt in send.call_args_list))
                    source = list_records.folder(MORTY.id) / f"{item.id}.md"
                    key = change_page.review_delivery_key(source, item.id, go_id)
                    self.assertTrue(all(attempt.kwargs["key"] == key for attempt in send.call_args_list))
                    closed, = list_records.load(MORTY.id, item.id).asks
                    self.assertEqual((closed.is_open, closed.go_id), (False, go_id))

        retired = staff.StaffSnapshot((MORTY,), retired_producers=(OWNER,))
        legacy = staff.StaffId("old producer")
        self.assertEqual(list_page.missing_names((legacy,), retired, ((legacy, "Sam"),)), "Sam")
        with patch.object(change_page, "send_to_staff") as sender:
            self.assertTrue(list_page.send_to_recipients((OWNER.id,), "Words", "test", retired))
            sender.assert_not_called()
        for words in ("", "Keep the notes."):
            item = self.add("A held Go")
            self.assertEqual(list_page.delivery_alert_targets(MORTY.id, replace(item, producer=OWNER.id), retired, []),
                             (MORTY.id,))
            ask = the_list.add_ask(MORTY.id, item.id, kind=list_records.AskKind.GO, target=OWNER.id,
                                   what="Run it.", why="It needs approval.", config=False, requester=MORTY.id, source="morty")
            token = list_page.signed_token(list_page.form_secret(root), MORTY.id, item.id, go_ledger.token_prefix(ask.ask_id))
            body = urlencode(dict(keeper=MORTY.id, id=item.id, ask=ask.ask_id, token=token,
                                  page="/console/list.html", words=words))
            go_id, _ = list_page.save_go(root, root, body, "192.0.2.2")
            with patch.object(change_page, "send_to_staff", return_value=change_page.DeliveryUnconfirmed(held=True, kept=True)) as held:
                self.assertIsInstance(list_page.deliver_go(root, go_id), change_page.DeliveryUnconfirmed)
                self.assertIsInstance(list_page.deliver_go(root, go_id), change_page.DeliveryUnconfirmed)
                self.assertEqual(held.call_count, 2)
            self.assertIsInstance(list_page.go_words_status(root, go_id), change_page.DeliveryUnconfirmed)
            self.assertEqual(list_page.answer_failures(root, (go_id,), retired, None)[ask.ask_id],
                             list_page.NO_DELIVERY_UNCONFIRMED)
            with (patch.object(staff, "snapshot", return_value=retired),
                  patch.object(change_page, "send_to_staff", return_value=change_page.DeliveryConfirmed()),
                  patch.object(change_page, "alert_delivery_failures") as alert):
                for _ in range(2):
                    self.assertEqual(list_page.deliver_go(root, go_id, retry_words=True), change_page.DeliveryConfirmed())
                alert.assert_not_called()
            self.assertEqual(list_page.answer_failures(root, (go_id,), retired, None)[ask.ask_id], "")
            self.assertTrue(go_ledger.read(root, go_id)["reported"][OWNER.id])
            log = list_records.load(MORTY.id, item.id).log
            self.assertEqual([line.what.recipient for line in log if isinstance(line.what, list_records.GoNotDelivered)],
                             [OWNER.id])

        with self.subTest("The Go target leaves staff after the save"):
            item = self.add("The last Go")
            ask = the_list.add_ask(MORTY.id, item.id, kind=list_records.AskKind.GO, target=OWNER.id,
                                   what="Run it.", why="It needs approval.", config=False, requester=MORTY.id, source="morty")
            token = list_page.signed_token(list_page.form_secret(root), MORTY.id, item.id, go_ledger.token_prefix(ask.ask_id))
            body = urlencode(dict(keeper=MORTY.id, id=item.id, ask=ask.ask_id, token=token,
                                  page="/console/list.html", words="Keep the notes."))
            go_id, _ = list_page.save_go(root, root, body, "192.0.2.2")
            with (patch.object(staff, "snapshot", return_value=staff.StaffSnapshot((MORTY, OTHER, DWIGHT))),
                  patch.object(change_page, "send_to_staff", side_effect=OSError("offline")) as send,
                  patch.object(change_page, "alert_delivery_failures")):
                self.assertIsInstance(list_page.deliver_go(root, go_id), change_page.FailedDelivery)
                self.assertEqual([call.args[0] for call in send.call_args_list], [MORTY.id, MORTY.id])
            self.assertEqual(go_ledger.read(root, go_id)["sent"], {OWNER.id: False, MORTY.id: False})
            with patch.object(change_page, "send_to_staff") as retry:
                self.assertIsInstance(list_page.deliver_go(root, go_id), change_page.DeliveryConfirmed)
                self.assertEqual([call.args[0] for call in retry.call_args_list], [OWNER.id, MORTY.id])

    @unittest.skipUnless(shutil.which("google-chrome"), "Chrome is required for browser checks")
    def test_a_reload_follows_the_words_of_a_go(self) -> None:
        for number, refusal in ((1, ""), (2, "The test refuses this Go.")):
            with self.subTest(refusal=refusal):
                self.check_go_reload(number, refusal)

    def check_go_reload(self, number: int, refusal: str) -> None:
        words = "Check the date too."
        item = self.add("Run the check", number=number)
        ask = the_list.add_ask(MORTY.id, item.id, kind=list_records.AskKind.APPROVAL, target=OWNER.id, what="Run it.",
                               why="It needs approval.", config=False, requester=MORTY.id, source="morty")
        started, release = threading.Event(), threading.Event()
        go_post, save_go = serve.ReviewLinksHandler.go_post, list_page.save_go
        saves: list[str] = []

        def wait_then_go(handler: serve.ReviewLinksHandler) -> None:
            started.set()
            _ = release.wait(TEST_HANG_GUARD_SECS)
            go_post(handler)

        def save(root: Path, store: Path, body: str, client: str, *, go_id: str, token_checked: bool,
                 review_records: list_page.ImmediateReviewRecords) -> tuple[str, list_page.SavedActionState | None]:
            saves.append(body)
            if refusal:
                raise ValueError(refusal)
            return save_go(root, store, body, client, go_id=go_id, token_checked=token_checked, review_records=review_records)

        with (patch.object(serve.ReviewLinksHandler, "go_post", wait_then_go),
              patch.object(list_page, "save_go", side_effect=save),
              patch.object(change_page, "send_to_staff", return_value=change_page.DeliveryConfirmed()),
              self.studio_review_server() as origin):
            try:
                self.open_studio_review_fixture(origin, "?show=all#show=all")
                self.studio_review_check("""
 const detail=await openRow(row(NUMBER)),field=detail.querySelector('[data-feedback-form]').elements.words;
 field.value=WORDS;field.dispatchEvent(new Event('input',{bubbles:true}));
 detail.querySelector('[data-go-form] button').click();
""".replace("NUMBER", str(number)).replace("WORDS", json.dumps(words)))
                self.assertTrue(started.wait(TEST_HANG_GUARD_SECS))
                self.reload_studio()
                empty = """
 const detail=await openRow(row(NUMBER));
 check(detail.querySelector('[data-feedback-form]').elements.words.value==='','The box shows no sent words.');
""".replace("NUMBER", str(number))
                self.studio_review_check(empty)
                release.set()
                if refusal:
                    self.studio_wait("""recordDetails(document.querySelector('[data-list-item][data-number="NUMBER"]'))
 .querySelector('[data-feedback-form]').elements.words.value===WORDS""".replace("NUMBER", str(number)).replace("WORDS", json.dumps(words)))
                else:
                    self.studio_wait("!Object.keys(localStorage).some(key=>key.startsWith('console-save:'))")
                    self.studio_review_check(empty)
                saved, = list_records.load(MORTY.id, item.id).asks
                self.assertIs(saved.is_open, bool(refusal))
                self.assertEqual([parse_qs(body)["ask"] for body in saves], [[ask.ask_id]])
            finally:
                release.set()

    @unittest.skipUnless(shutil.which("google-chrome"), "Chrome is required for browser checks")
    def test_a_reload_follows_the_words_of_a_tell_that_waits_for_delivery(self) -> None:
        words = "Check the date too."
        item = self.add("Run the check", number=1)
        delivered, reads = threading.Event(), threading.Event()
        reads.set()
        saved_words_retries = list_page.saved_words_retries

        def unconfirmed(*_args: object, **_options: object) -> change_page.DeliveryUnconfirmed:
            delivered.set()
            return change_page.DeliveryUnconfirmed()

        def wait_then_read(root: Path, ledger: Path, fields: dict[str, list[str]],
                           sends: Mapping[str, str] | None = None) -> list_page.SavedWordsRetries:
            _ = reads.wait(TEST_HANG_GUARD_SECS)
            return saved_words_retries(root, ledger, fields, sends)

        field = """recordDetails(document.querySelector('[data-list-item][data-number="1"]'))
 .querySelector('[data-feedback-form]').elements.words.value"""
        with (patch.object(change_page, "send_to_staff", side_effect=unconfirmed),
              patch.object(list_page, "saved_words_retries", wait_then_read),
              self.studio_review_server() as origin):
            self.open_studio_review_fixture(origin, "?show=all#show=all")
            self.studio_review_check("""
 const detail=await openRow(row(1)),form=detail.querySelector('[data-feedback-form]'),field=form.elements.words;
 field.value=WORDS;field.dispatchEvent(new Event('input',{bubbles:true}));
 form.querySelector('[value="tell"]').click();
""".replace("WORDS", json.dumps(words)))
            self.assertTrue(delivered.wait(TEST_HANG_GUARD_SECS))
            self.studio_wait("!Object.keys(localStorage).some(key=>key.startsWith('console-save:'))")
            self.studio_wait(field + "===" + json.dumps(words))
            reads.clear()
            try:
                self.reload_studio()
                self.studio_review_check("""
 const detail=await openRow(row(1));
 check(detail.querySelector('[data-feedback-form]').elements.words.value==='','The browser does not keep the sent words as a draft.');
""")
            finally:
                reads.set()
            # The server gives the words back while their delivery waits.
            self.studio_wait(field + "===" + json.dumps(words))
            saved, = the_list.feedback_requests(list_records.load(MORTY.id, item.id)).values()
            self.assertEqual(saved.words, words)

    @contextmanager
    def failing_saves(self) -> Generator[tuple[str, list[Exception], threading.Event, list[str]]]:
        """Fail the save of each press with the last error in the list. The server reads no send result while the event is clear."""
        _ = write_config_fixture(conf.path("review_links"), "save.retry_seconds=1\npage_request_timeout_seconds=4\n")
        errors: list[Exception] = [OSError(errno.ENOSPC, "The disk is full.")]
        answers = threading.Event()
        answers.set()
        save_feedback, hold_result = the_list.save_feedback, serve.ReviewLinksHandler.hold_result
        ask_question = list_question_delivery.ask_question

        def save(keeper: staff.StaffId, identity: str, feedback: list_records.PageFeedback) -> list_records.PageFeedback:
            if errors:
                error = errors[-1]
                if isinstance(error, the_list.ActionChanged):
                    # The server saves its note about these words with the same function.
                    errors.clear()
                raise error
            return save_feedback(keeper, identity, feedback)

        def save_question(keeper: staff.StaffId, identity: str, request: list_records.PageRequest,
                          status: change_page.DeliveryStatus, *, shown: the_list.ListQuestionSignature | the_list.ListQuestionRoute,
                          seen: list_records.UnreadUpdate | list_records.NoUnreadUpdate,
                          route: the_list.OrdinaryQuestion | the_list.QuestionBack
                          ) -> change_page.MessageDelivery | change_page.NoMessageDelivery:
            if errors:
                raise errors[-1]
            return ask_question(keeper, identity, request, status, shown=shown, seen=seen, route=route)

        def failing[**P, Saved](save_press: Callable[P, Saved]) -> Callable[P, Saved]:
            def save_or_fail(*args: P.args, **options: P.kwargs) -> Saved:
                if errors:
                    raise errors[-1]
                return save_press(*args, **options)
            return save_or_fail

        def read(handler: serve.ReviewLinksHandler, hold_id: str) -> None:
            _ = answers.wait(TEST_HANG_GUARD_SECS)
            hold_result(handler, hold_id)

        def tell(*_args: object, **_options: object) -> change_page.DeliveryConfirmed:
            sends.append("tell")
            return change_page.DeliveryConfirmed()

        def ask(*_args: object, **_options: object) -> object:
            sends.append("question")
            return question_outcome()

        sends: list[str] = []
        with (patch.object(the_list, "save_feedback", save),
              patch.object(list_question_delivery, "ask_question", save_question),
              patch.object(the_list, "give_go", failing(the_list.give_go)),
              patch.object(the_list, "close_go_no", failing(the_list.close_go_no)),
              patch.object(the_list, "mark_read_edit", failing(the_list.mark_read_edit)),
              patch.object(the_list, "check_report", failing(the_list.check_report)),
              patch.object(the_list, "park", failing(the_list.park)),
              patch.object(the_list, "close", failing(the_list.close)),
              patch.object(serve.ReviewLinksHandler, "hold_result", read),
              patch.object(change_page, "send_to_staff", tell), patch.object(change_page, "send_question", ask),
              self.studio_review_server() as origin):
            try:
                yield origin, errors, answers, sends
            finally:
                errors.clear()
                answers.set()
                _ = self.studio_evaluate("localStorage.clear()")

    def wait_for_words(self, number: int, *, count: int, line: str, words: str, locked: bool) -> None:
        """Wait until the open or closed item shows this state."""
        expected = json.dumps([count, bool(count), line, words, locked, locked or not words], separators=(",", ":"), ensure_ascii=False)
        self.studio_wait(r"""JSON.stringify((()=>{
 const row=document.querySelector('[data-list-item][data-number="NUMBER"]'),form=recordDetails(row)?.querySelector('[data-feedback-form]');
 const buttons=[...form?.querySelectorAll('[value="tell"],[value="question"]') ?? []];
 return [Number(document.getElementById('filter-show-answered').dataset.filterCount),Boolean(row.getClientRects().length),
  recordDetails(row).querySelector('[data-saved-text]')?.textContent ?? '',form?.elements.words.value,form?.elements.words.readOnly,
  buttons.length===2 && buttons.every(button=>button.disabled)];
})())===EXPECTED""".replace("NUMBER", str(number)).replace("EXPECTED", json.dumps(expected)))

    def send_words(self, number: int, action: str, words: str) -> None:
        self.studio_review_check("""
 const form=(await openRow(row(NUMBER))).querySelector('[data-feedback-form]'),field=form.elements.words;
 field.value=WORDS;field.dispatchEvent(new Event('input',{bubbles:true}));
 form.querySelector('[value="ACTION"]').click();
""".replace("NUMBER", str(number)).replace("WORDS", json.dumps(words)).replace("ACTION", action))

    def reload_item(self, number: int) -> None:
        self.reload_studio()
        self.studio_review_check(f"await openRow(row({number}));")

    @unittest.skipUnless(shutil.which("google-chrome"), "Chrome is required for browser checks")
    def test_a_list_frame_sends_words_with_an_older_console_outbox(self) -> None:
        question = self.studio_team_question()
        answered = self.answered_item("Check the page layout")
        with self.studio_review_server() as origin:
            self.open_studio_review_fixture(origin, "?show=all#show=all")
            self.studio_review_check("""
 delete saveOutbox.hasTypedWords;
 const frame=document.createElement('iframe');
 frame.src=location.href;
 document.body.append(frame);
 await new Promise(resolve=>frame.onload=resolve);
 window.listFrame=frame.contentWindow;
""")
            for item, action, selector, path in (
                (question, "answer", "[data-studio-question-card] [data-review-form]", list_page.STUDIO_CARD_PATH),
                (answered, "tell", "[data-feedback-form]", studio_page.PAGE_PATH),
            ):
                with self.subTest(action=action):
                    _ = self.studio_evaluate(f"""
 window.targetRow=()=>listFrame.document.querySelector('[data-list-item][data-number="{item.number}"]');
 targetRow().querySelector('.list-toggle').click();
 window.targetForm=()=>listFrame.recordDetails(targetRow())?.querySelector('{selector}');
 void 0
""")
                    self.studio_wait("Boolean(targetForm())")
                    self.studio_review_check("""
 const form=targetForm(),field=form.querySelector('textarea'),words='Make the heading wider.';
 const action=ACTION,send=listFrame.fetch;
 if(action==='tell') Storage.prototype.setItem=()=>{throw new DOMException('Full','QuotaExceededError');};
 const sent=[];
 listFrame.fetch=async(url,options)=>{
  if(options?.method!=='POST' || new URL(url,location.href).pathname!==PATH) return send(url,options);
  const data=new URLSearchParams(options.body),id=action==='tell' ? 'id' : 'row';
  if(data.get(id)!==form.elements[id].value || data.get(action==='tell' ? 'action' : 'outcome')!==action)
   return send(url,options);
  sent.push(data.get(action==='tell' ? 'words' : 'feedback'));
  return Response.json({reason:'Press refused.'},{status:400});
 };
 field.value=words;
 field.dispatchEvent(new listFrame.Event('input',{bubbles:true}));
 form.querySelector('[value="'+action+'"]').click();
 await paint();
 listFrame.fetch=send;
 check(sent.length===1 && sent[0]===words,'The frame sends the typed '+action+' once.');
""".replace("ACTION", json.dumps(action)).replace("PATH", json.dumps(path)))

    def hold_item_press(self, number: int, action: str, *, full: bool = True) -> None:
        """Hold the selected press until the test supplies a reply."""
        self.studio_review_check(r"""
 const item=row(NUMBER),detail=await openRow(item),scenario=ACTION;
 const action=({choice:'answer',dialog:'answer',picture:'tell',undo:'tell'})[scenario] ?? scenario;
 const selector=action==='answer' ? '[data-studio-question-card] [data-review-form]' : '[data-feedback-form]';
 const copy=async()=>{
  const link=document.createElement('a');
  link.dataset.listLinkedCard='';
  link.href='#item='+encodeURIComponent(item.dataset.key);
  detail.append(link);
  link.click();
  await until(()=>dialog.open && dialog.querySelector(selector));
  return dialog.querySelector(selector);
 };
 await until(()=>detail.querySelector(selector));
 const inDialog=scenario==='dialog';
 const form=action==='question' || inDialog ? await copy() : detail.querySelector(selector),box=form.querySelector('textarea');
 const button=action==='go' ? detail.querySelector('[data-go-form] button') : form.querySelector('[value="'+action+'"]');
 if(FULL) Storage.prototype.setItem=()=>{throw new DOMException('Full','QuotaExceededError');};
 const send=window.fetch,reply=Promise.withResolvers(),sent=Promise.withResolvers();
 window.reply=reply;
 const path=action==='answer' ? CARD_PATH : action==='go' ? GO_PATH : document.querySelector('[data-list]').dataset.listPath;
 window.holdPress=gate=>{
  window.fetch=(url,options)=>{
   if(options?.method!=='POST' || new URL(url,location.href).pathname!==path) return send(url,options);
   const data=new URLSearchParams(options.body);
   const matches=action==='answer' ? data.get('outcome')===action && data.get('row')===form.elements.row.value :
    data.get('id')===form.elements.id.value &&
    (action==='go' ? data.get('ask')===button.form.elements.ask.value : data.get('action')===action);
   if(!matches) return send(url,options);
   window.fetch=send;
   sent.resolve(data);
   return gate.promise.then(response=>response ?? send(url,options));
  };
 };
 holdPress(reply);
 if(action==='answer' && !inDialog) detail.querySelector('input[name=choice]').click();
 const words=action==='read' ? '' : scenario==='picture' ? 'Image: /pictures/0123456789abcdef0123.png' : 'Use the wide layout.';
 if(scenario!=='choice'){
  box.value=words;
  box.dispatchEvent(new Event('input',{bubbles:true}));
 }
 button.click();
 const posted=await sent.promise;
 if(action==='question'){
  check(!dialog.open && !recordIsOpen(item),'Ask closes the item.');
  await openRow(item);
 }
 await paint();
 const current=recordDetails(item).querySelector(selector),line=current.querySelector('[data-save-wait]');
 if(action==='go' || action==='top') check(posted.get('words')===words,'The press sends the typed words.');
 if(action==='go') check(!button.getClientRects().length,'Approve leaves at the press.');
 if(scenario==='picture') check(posted.get('words').trim()===words,'Tell sends the picture path.');
 if(!FULL || !words || ['choice','picture','top','go'].includes(scenario)){
  check(line.hidden && !line.getClientRects().length,'This press takes no space for a wait message.');
  return failures;
 }
 check(line.innerText==='Sending your words. Keep this page open.' && line.getClientRects().length,'Show the wait message.');
 const field=current.querySelector('textarea'),press=current.querySelector('[value="'+action+'"]');
 const [above,place,below]=[field,line,press].map(node=>node.getBoundingClientRect());
 check(above.bottom<=place.top && place.bottom<=below.top,'Show the message between the words and the buttons.');
 check(field.value===words,'Keep the words.');
 if(action==='tell'){
  const buttons=current.querySelectorAll('button:not([value="top"])');
  check([...buttons].every(node=>node.disabled),'Block a second send.');
 }
 window.waitLine=line;
 window.copyLine=(inDialog ? form : await copy()).querySelector('[data-save-wait]');
 check(copyLine.getClientRects().length && copyLine.innerText===line.innerText,'The item window shows the same wait message.');
 if(scenario!=='tell' && !inDialog) close();
""".replace("NUMBER", str(number)).replace("ACTION", json.dumps(action)).replace("FULL", json.dumps(full))
            .replace("CARD_PATH", json.dumps(list_page.STUDIO_CARD_PATH)).replace("GO_PATH", json.dumps(go_ledger.GO_PATH)))

    @unittest.skipUnless(shutil.which("google-chrome"), "Chrome is required for browser checks")
    def test_the_item_composer_explains_the_wait_for_unsaved_words(self) -> None:
        item = self.answered_item("Check the page layout")
        approval, _ = self.item_to_press("go")
        with self.failing_saves() as (origin, errors, _, sends):
            for action, full in (("read", True), ("tell", False), ("picture", True), ("top", True),
                                 ("go", True), ("question", True), ("tell", True)):
                with self.subTest(action=action, full=full):
                    self.chrome().navigate("about:blank")
                    self.open_studio_review_fixture(origin, "?show=all#show=all")
                    self.hold_item_press(approval.number if action == "go" else item.number, action, full=full)
                    if action == "tell" and full:
                        _ = self.studio_evaluate("reply.resolve()")
                        line = "Your words are not saved yet, because the disk of the Studio is full. Keep this page open until they are saved."
                        self.studio_wait("document.body.innerText.includes(" + json.dumps(line) + ")")
                        self.assertIs(self.studio_evaluate("!waitLine.getClientRects().length"), True)
                        self.assertIs(self.studio_evaluate("!copyLine.getClientRects().length"), True)
                        errors.clear()
                        self.studio_wait("waitLine.hidden && !document.querySelector('[data-saved-text]')")
                        self.assertEqual(sends, ["tell"])
                        self.assertIs(self.studio_evaluate("waitLine.hidden && !waitLine.textContent"), True)
                        self.assertIs(self.studio_evaluate("copyLine.hidden && !copyLine.textContent"), True)
                    else:
                        _ = self.studio_evaluate("reply.resolve(Response.json({reason:'Press refused.'},{status:400}))")
                        self.studio_wait("!document.querySelector('form[data-sending]')")
        _ = write_config_fixture(conf.path("review_links"), "undo_seconds=30\n")
        with self.failing_saves() as (origin, errors, _, sends):
            self.open_studio_review_fixture(origin, "?show=all#show=all")
            self.hold_item_press(item.number, "undo")
            errors.clear()
            self.studio_review_check("""
 reply.resolve();
 const undo=()=>document.querySelector('[data-send-undo]:not([hidden]) button');
 await until(undo);
 undo().click();
 await until(()=>!waitLine.closest('form').dataset.sending);
 check(waitLine.hidden && !waitLine.textContent,'Undo clears the wait message.');
""")
            self.assertEqual(sends, [])

    @unittest.skipUnless(shutil.which("google-chrome"), "Chrome is required for browser checks")
    def test_the_question_card_explains_the_wait_until_a_refusal(self) -> None:
        item = self.studio_team_question()
        with self.studio_review_server() as origin:
            self.open_studio_review_fixture(origin, "#show=question")
            self.hold_item_press(item.number, "choice")
            _ = self.studio_evaluate("reply.resolve(Response.json({reason:'Choice refused.'},{status:400}))")
            self.studio_wait("document.body.innerText.includes('Choice refused.')")
            self.hold_item_press(item.number, "answer")
            self.studio_review_check(r"""
 const card=waitLine.closest('[data-studio-question-card]');
 const retry=Promise.withResolvers();
 holdPress(retry);
 reply.resolve(Response.json({reason:'Save failed.'},{status:503}));
 await until(()=>card.querySelector('[data-saved-text]')?.getClientRects().length);
 check(!waitLine.getClientRects().length,'The reason replaces the wait message.');
 retry.resolve(Response.json({reason:'Answer refused.'},{status:400}));
 await until(()=>card.innerText.includes('Answer refused.'));
 check(waitLine.hidden && !waitLine.textContent,'The refusal clears the wait message.');
 check(card.querySelector('textarea').value==='Use the wide layout.','The refusal keeps the words.');
""")

            self.hold_item_press(item.number, "dialog")
            self.studio_review_check("""
 const card=copyLine.closest('[data-studio-question-card]'),item=card.closest('[data-list-item]');
 const send=window.fetch,refresh=Promise.withResolvers(),release=Promise.withResolvers();
 window.fetch=(url,options)=>{
  const target=new URL(url,location.href),query=target.searchParams;
  if(target.pathname!==location.pathname || query.get('keeper')+'/'+query.get('item-state')!==item.dataset.key) return send(url,options);
  window.fetch=send;
  refresh.resolve();
  return release.promise.then(()=>send(url,options));
 };
 reply.resolve(Response.json({reason:'Dialog answer refused.'},{status:400}));
 await refresh.promise;
 check(card.innerText.includes('Dialog answer refused.'),'The dialog shows the refusal before the refresh.');
 check(!copyLine.getClientRects().length && waitLine.hidden,'The refusal removes both wait messages before the refresh.');
 release.resolve();
 await until(()=>!card.isConnected || !card.querySelector('form').dataset.sending);
""")

    @unittest.skipUnless(shutil.which("google-chrome"), "Chrome is required for browser checks")
    def test_a_tell_stays_on_its_item_until_the_server_saves_it(self) -> None:
        self.check_unsaved_words("tell")

    @unittest.skipUnless(shutil.which("google-chrome"), "Chrome is required for browser checks")
    def test_a_question_stays_on_its_item_until_the_server_saves_it(self) -> None:
        self.check_unsaved_words("question")

    @unittest.skipUnless(shutil.which("google-chrome"), "Chrome is required for browser checks")
    def test_a_tell_stays_on_its_item_until_the_server_answers(self) -> None:
        self.check_unsaved_words("tell", answers=False)

    @unittest.skipUnless(shutil.which("google-chrome"), "Chrome is required for browser checks")
    def test_a_tell_stays_on_its_item_until_the_server_records_it(self) -> None:
        item, words = self.answered_item("Check the page layout"), "Make the line shorter."
        with self.failing_saves() as (origin, errors, _, sends):
            errors.clear()
            self.open_studio_review_fixture(origin, "#show=answered")
            full = send_hold.StoreError("The disk is full.")
            full.__cause__ = OSError(errno.ENOSPC, "The disk is full.")
            with patch.object(send_hold.Holds, "hold", side_effect=full):
                self.send_words(item.number, "tell", words)
                self.wait_for_words(item.number, count=1, line=NOT_SAVED, words=words, locked=True)
            self.wait_for_words(item.number, count=0, line="", words="", locked=False)
            self.assertEqual(sends, ["tell"])

    def check_unsaved_words(self, action: str, *, answers: bool = True) -> None:
        line = NOT_SAVED if answers else NO_ANSWER
        for reloads in (0, 2):
            with self.subTest(reloads=reloads):
                item, words = self.answered_item("Check the page layout"), "Make the line shorter."
                approves = action == "question" and not reloads
                if approves:
                    _ = the_list.add_ask(MORTY.id, item.id, kind=list_records.AskKind.APPROVAL, target=MORTY.id, what="Run it.",
                                         why="It needs approval.", config=False, requester=MORTY.id, source="morty")
                with self.failing_saves() as (origin, errors, answered, sends):
                    self.open_studio_review_fixture(origin, "#show=answered")
                    if not answers:
                        answered.clear()
                    self.send_words(item.number, action, words)
                    if action == "question":
                        # The question closed its item, so the reason shows above the rows.
                        self.studio_wait("document.querySelector('[data-hidden-action-status]').textContent==="
                                         + json.dumps(f"Item {item.number}: {line}"))
                        self.studio_review_check(f"await openRow(row({item.number}));")
                    self.wait_for_words(item.number, count=1, line=line, words=words, locked=True)
                    if approves:
                        self.studio_review_check(f"""
 recordDetails(row({item.number})).querySelector('[data-go-form] button').click();
 const sent=()=>Object.values(localStorage).map(value=>JSON.parse(value)).find(entry=>entry.path==={json.dumps(go_ledger.GO_PATH)});
 await until(sent);
 check(new URLSearchParams(sent().body).get('words')==='','The Go has no unsaved words of the question.');
""")
                        self.wait_for_words(item.number, count=1, line=line, words=words, locked=True)
                    for _ in range(reloads):
                        self.reload_item(item.number)
                        self.wait_for_words(item.number, count=1, line=line, words=words, locked=True)
                    errors.clear()
                    answered.set()
                    self.wait_for_words(item.number, count=0, line="", words="", locked=False)
                    self.studio_wait("!Object.keys(localStorage).some(key=>key.startsWith('console-save:'))")
                    self.assertEqual(self.studio_evaluate("document.querySelector('[data-hidden-action-status]').textContent"), "")
                    self.reload_studio()
                    self.assertIs(self.studio_evaluate(f"""(sessionStorage.getItem('studio-words:'+location.pathname) ?? '')
                        .includes({json.dumps(words)})"""), False, "The words made no draft.")
                    current = list_records.load(MORTY.id, item.id)
                    saved = current.questions if action == "question" else the_list.feedback_requests(current).values()
                    self.assertEqual([record.words for record in saved].count(words), 1)
                    self.assertEqual(sends, [action, *(["tell"] if approves else [])])
                    _ = the_list.close(MORTY.id, item.id, "The test is complete.", source="nate")

    def wait_for_press(self, number: int, press: str, *, count: int, line: str, shown: bool | None = None, active: int = 0) -> None:
        """Wait until the item shows this state of a press. A press that is not saved shows its reason and no active button."""
        expected = [count, bool(count) if shown is None else shown, [line] if line else [], "", active]
        state = r"""(()=>{
 const seen=node=>Boolean(node.getClientRects().length);
 const row=document.querySelector('[data-list-item][data-number="NUMBER"]'),detail=recordDetails(row);
 return [Number(document.getElementById('filter-show-answered').dataset.filterCount),seen(row),
  [...new Set([...detail?.querySelectorAll('[data-saved-text]') ?? []].filter(seen).map(node=>node.textContent))],
  document.querySelector('[data-hidden-action-status]').textContent,
  [...detail?.querySelectorAll(BUTTON) ?? []].filter(button=>seen(button) && !button.disabled).length];
})()""".replace("NUMBER", str(number)).replace("BUTTON", json.dumps(press))
        try:
            self.studio_wait(f"JSON.stringify({state})===JSON.stringify({json.dumps(expected)})")
        except AssertionError:
            self.assertEqual(self.studio_evaluate(state), expected)
            raise

    def item_to_press(self, action: str) -> tuple[list_records.ListItem, str]:
        """Add an item on Answered. Return it with the selector of the button of this action."""
        item = self.answer_question_on(self.file_repaired_report("Check the menu")) if "works" in action else (
            self.answered_item("Check the page layout"))
        if action == "park":
            return item, "[data-feedback-form] [data-later-toggle]"
        if action != "go":
            return item, f'[data-feedback-form] [name="action"][value="{action}"]'
        _ = the_list.add_ask(MORTY.id, item.id, kind=list_records.AskKind.APPROVAL, target=MORTY.id, what="Run it.",
                             why="It needs approval.", config=False, requester=MORTY.id, source="morty")
        return item, "[data-go-form] button"

    def press_on(self, number: int, press: str, words: str = "") -> None:
        self.studio_review_check("""
 const detail=await openRow(row(NUMBER)),button=detail.querySelector(BUTTON);
 const field=(button.closest('[data-agent-reply]') ?? detail.querySelector('[data-feedback-form]')).elements.words;
 if(WORDS){field.value=WORDS;field.dispatchEvent(new Event('input',{bubbles:true}));}
 button.click();
 // Park opens its menu. The first choice is Until delivered.
 detail.querySelector('[data-later-menu]:not([hidden]) [data-later-preset]')?.click();
""".replace("NUMBER", str(number)).replace("WORDS", json.dumps(words)).replace("BUTTON", json.dumps(press)))

    def check_unsaved_press(self, action: str, *, answers: bool = True, reloads: bool = False, words: str = "",
                            show: str = "answered") -> None:
        """Press while the save fails. The item shows the reason with the words, and leaves Answered after the save."""
        line = ((NOT_SAVED if answers else NO_ANSWER) if words else press_not_saved(action, answers=answers))
        item, press = self.item_to_press(action)
        with self.failing_saves() as (origin, errors, answered, _):
            if not answers:
                answered.clear()
            self.open_studio_review_fixture(origin, "#show=" + show)
            self.press_on(item.number, press, words)
            if reloads:
                self.wait_for_press(item.number, press, count=1, line=line)
                self.reload_item(item.number)
            self.wait_for_press(item.number, press, count=1, line=line)
            # A row that leaves Answered can lose its details.
            field = f"""recordDetails(document.querySelector('[data-list-item][data-number="{item.number}"]'))
 ?.querySelector('[data-feedback-form]')?.elements.words.value ?? ''"""
            self.assertEqual(self.studio_evaluate(field), words)
            errors.clear()
            answered.set()
            if show == "answered":
                self.wait_for_press(item.number, press, count=0, line="")
            else:
                self.studio_wait("document.getElementById('filter-show-answered').dataset.filterCount==='0' && "
                                 + "![...document.querySelectorAll('[data-saved-text]')].some(line=>line.getClientRects().length)")
            self.studio_wait("!Object.keys(localStorage).some(key=>key.startsWith('console-save:'))")
            current = list_records.load(MORTY.id, item.id)
            if action == "remove":
                self.assertIs(current.state, list_records.ItemState.CLOSED)
            elif action == "park":
                self.assertIs(current.parked_until, list_records.ParkUntilDelivered.DELIVERED)
            else:
                self.assertIs(current.unread_at, list_records.NoTimestamp.UNSET)
            if action == "go":
                self.assertEqual([ask.is_open for ask in current.asks], [False])
            if words:
                self.assertEqual(self.studio_evaluate(field), "")

    @unittest.skipUnless(shutil.which("google-chrome"), "Chrome is required for browser checks")
    def test_a_go_comes_back_until_the_server_saves_it(self) -> None:
        self.check_unsaved_press("go")

    @unittest.skipUnless(shutil.which("google-chrome"), "Chrome is required for browser checks")
    def test_a_go_comes_back_until_the_server_answers(self) -> None:
        self.check_unsaved_press("go", answers=False)

    @unittest.skipUnless(shutil.which("google-chrome"), "Chrome is required for browser checks")
    def test_the_other_items_change_while_a_press_is_not_saved(self) -> None:
        """A refresh keeps the row, the words and the text of the press. After the save, the row gets its new title."""
        for action, words, opens in (("tell", "Make the line shorter.", True), ("go", "Check the date too.", False),
                                     ("read", "", True)):
            with self.subTest(action=action, words=words, opens=opens):
                line = NOT_SAVED if words else press_not_saved(action)
                item, press = self.item_to_press(action)
                other = self.add("Read the plan")
                title = "document.querySelector('[data-list-item][data-number=\"NUMBER\"] .list-row').textContent.includes(TITLE)"

                def rename(record: list_records.ListItem, name: str) -> str:
                    _ = the_list.update(MORTY.id, record.id, {"title": name}, source="morty")
                    return title.replace("NUMBER", str(record.number)).replace("TITLE", json.dumps(name))

                close_item = the_list.close
                with self.failing_saves() as (origin, errors, _, _):
                    self.open_studio_review_fixture(origin, "#show=all")
                    _ = self.studio_evaluate("window.testPage=true")
                    self.press_on(item.number, press, words)
                    toggle = f"document.querySelector('[data-list-item][data-number=\"{item.number}\"] .list-toggle').click()"
                    self.wait_for_press(item.number, press, count=1, line=line)
                    if not opens:
                        _ = self.studio_evaluate(toggle)
                    own = rename(item, "Check the wide layout")
                    # The first refresh replaces each changed row. The second one replaces only the row that changed again.
                    for name in ("Read the long plan", "Read the short plan"):
                        if action == "read" and name == "Read the short plan":
                            # The open item closes while its press is not saved.
                            _ = close_item(MORTY.id, item.id, "The test is complete.", source="nate")
                        changed = rename(other, name)
                        _ = self.studio_evaluate("document.dispatchEvent(new Event('review-item-saved'))")
                        self.studio_wait(changed)
                    self.assertIs(self.studio_evaluate(own), False)
                    self.assertEqual(self.studio_evaluate(
                        f"document.querySelectorAll('[data-list-item][data-number=\"{item.number}\"]').length"), 1)
                    if not opens:
                        _ = self.studio_evaluate(toggle)
                    self.wait_for_press(item.number, press, count=1, line=line)
                    self.assertEqual(self.studio_evaluate(f"""recordDetails(document.querySelector('[data-list-item][data-number="{item.number}"]'))
 .querySelector('[data-feedback-form]').elements.words.value"""), words)
                    errors.clear()
                    self.studio_wait("!Object.keys(localStorage).some(key=>key.startsWith('console-save:'))")
                    self.studio_wait(own)
                    self.assertIs(self.studio_evaluate("window.testPage"), True)
                current = list_records.load(MORTY.id, item.id)
                if action == "go":
                    self.assertEqual([ask.is_open for ask in current.asks], [False])
                for record in (item, other):
                    _ = the_list.close(MORTY.id, record.id, "The test is complete.", source="nate")

    @unittest.skipUnless(shutil.which("google-chrome"), "Chrome is required for browser checks")
    def test_a_go_that_is_not_saved_comes_back_after_a_reload(self) -> None:
        self.check_unsaved_press("go", reloads=True)

    @unittest.skipUnless(shutil.which("google-chrome"), "Chrome is required for browser checks")
    def test_a_mark_read_comes_back_until_the_server_saves_it(self) -> None:
        self.check_unsaved_press("read")

    @unittest.skipUnless(shutil.which("google-chrome"), "Chrome is required for browser checks")
    def test_a_works_comes_back_until_the_server_saves_it(self) -> None:
        self.check_unsaved_press("works")

    @unittest.skipUnless(shutil.which("google-chrome"), "Chrome is required for browser checks")
    def test_a_not_fixed_comes_back_until_the_server_saves_it(self) -> None:
        self.check_unsaved_press("not works", words="The menu still hides two choices.")

    @unittest.skipUnless(shutil.which("google-chrome"), "Chrome is required for browser checks")
    def test_a_close_comes_back_until_the_server_saves_it(self) -> None:
        self.check_unsaved_press("remove")

    @unittest.skipUnless(shutil.which("google-chrome"), "Chrome is required for browser checks")
    def test_a_park_comes_back_until_the_server_saves_it(self) -> None:
        self.check_unsaved_press("park")

    @unittest.skipUnless(shutil.which("google-chrome"), "Chrome is required for browser checks")
    def test_a_go_with_words_in_all_says_that_it_is_not_saved(self) -> None:
        self.check_unsaved_press("go", words="Check the date too.", show="all")

    @unittest.skipUnless(shutil.which("google-chrome"), "Chrome is required for browser checks")
    def test_each_press_in_all_says_that_it_is_not_saved(self) -> None:
        for action, words in (("read", ""), ("works", ""), ("not works", "The menu still hides two choices."), ("park", ""),
                              ("remove", "")):
            with self.subTest(action=action):
                self.check_unsaved_press(action, words=words, show="all")

    @unittest.skipUnless(shutil.which("google-chrome"), "Chrome is required for browser checks")
    def test_an_undo_after_a_failure_brings_the_item_back_without_the_text(self) -> None:
        item, press = self.item_to_press("read")
        with self.failing_saves() as (origin, errors, _, _):
            errors.clear()
            _ = write_config_fixture(conf.path("review_links"),
                                     "undo_seconds=60\nsave.retry_seconds=1\npage_request_timeout_seconds=4\n")
            self.open_studio_review_fixture(origin, "#show=answered")
            full = send_hold.StoreError("The disk is full.")
            full.__cause__ = OSError(errno.ENOSPC, "The disk is full.")
            with patch.object(send_hold.Holds, "hold", side_effect=full):
                self.press_on(item.number, press)
                self.wait_for_press(item.number, press, count=1, line=ACTION_NOT_SAVED)
            # The next try gets the Undo time.
            self.wait_for_press(item.number, press, count=0, line="")
            undo = "document.querySelector('[data-send-undo]:not([hidden]) button')"
            self.studio_wait(undo)
            _ = self.studio_evaluate(undo + ".click()")
            self.wait_for_press(item.number, press, count=1, line="", active=1)
            self.assertIsNot(list_records.load(MORTY.id, item.id).unread_at, list_records.NoTimestamp.UNSET)

    @unittest.skipUnless(shutil.which("google-chrome"), "Chrome is required for browser checks")
    def test_not_fixed_keeps_an_edit_on_either_side_of_a_refusal(self) -> None:
        original = "The last choice is still missing."
        newer = "The footer is missing."
        for pending, edit, expected in ((False, newer, newer), (True, newer, newer + "\n\n" + original), (True, original, original)):
            with self.subTest(pending=pending, edit=edit), self.studio_review_server() as origin:
                item = self.file_repaired_report("Fix the menu")
                self.open_not_fixed_probe(origin, item)
                if edit == original:
                    self.studio_review_check(r"""
 repairForm().elements.words.value+='\n';
 repairForm().elements.words.dispatchEvent(new Event('input'));
""")
                browser = self.chrome()
                added = browser.command("Page.addScriptToEvaluateOnNewDocument", {"source": """
const readRepair=window.fetch;
window.fetch=(url,options)=>new URLSearchParams(options?.body).get('action')==='not works' ?
 Promise.resolve(Response.json({reason:'The repair changed.'},{status:400})) : readRepair(url,options);
"""}, browser.session)
                try:
                    self.studio_review_check("""
 const read=window.fetch;
 window.fetch=(url,options)=>new URLSearchParams(options?.body).get('action')==='not works' ?
  (PENDING ? new Promise(()=>{}) : Promise.resolve(Response.json({reason:'The repair changed.'},{status:400}))) : read(url,options);
 repairButton().click();
""".replace("PENDING", json.dumps(pending)))
                    self.studio_wait("saveOutbox.lastPress()" if pending else "document.body.innerText.includes('The repair changed.')")
                    self.studio_review_check("""
 const field=(await openRow(row(NUMBER))).querySelector('[data-feedback-form]').elements.words;
 field.value=EDIT;
 field.dispatchEvent(new Event('input',{bubbles:true}));
""".replace("NUMBER", str(item.number)).replace("EDIT", json.dumps(edit)))
                    self.reload_item(item.number)
                    if pending:
                        self.studio_wait("document.body.innerText.includes('The repair changed.')")
                    self.assertEqual(self.studio_evaluate(f"""recordDetails(document.querySelector('[data-number="{item.number}"]'))
 .querySelector('[data-feedback-form]').elements.words.value"""), expected)
                finally:
                    _ = browser.command("Page.removeScriptToEvaluateOnNewDocument", {"identifier": added["identifier"]}, browser.session)

    @unittest.skipUnless(shutil.which("google-chrome"), "Chrome is required for browser checks")
    def test_a_closed_dialog_returns_the_go_retry_refusal_to_the_list(self) -> None:
        with patch.dict(os.environ, {"XDG_STATE_HOME": str(self.root / "state")}):
            item = self.failed_words("go", "Check the menu.")
            with self.studio_review_server() as origin:
                self.open_studio_review_fixture(origin, "#show=all")
                self.studio_review_check("""
 const item=row(NUMBER),link=document.createElement('a');
 link.href='#'+new URLSearchParams({item:item.dataset.key});
 link.dataset.listLinkedCard='';
 (await openRow(item)).append(link);
 link.click();
 const retry=()=>dialog.querySelector('[data-action-words-retries] button');
 await until(()=>retry()?.getClientRects().length);
 const read=window.fetch;
 window.fetch=(url,options)=>new URLSearchParams(options?.body).get('delivery-mode')==='retry' ?
  new Promise(resolve=>{window.refuseRetry=()=>resolve(Response.json({reason:'The answer changed.'},{status:400}));}) : read(url,options);
 retry().click();
 close();
""".replace("NUMBER", str(item.number)))
                self.studio_wait("window.refuseRetry && !document.querySelector('[data-list-review-dialog]').open")
                _ = self.studio_evaluate("refuseRetry()")
                self.studio_wait("document.body.innerText.split('The answer changed.').length===2")

    @unittest.skipUnless(shutil.which("google-chrome"), "Chrome is required for browser checks")
    def test_a_refusal_after_a_failure_shows_one_text(self) -> None:
        for action, reloads in (("go", False), ("read", False), ("go", True), ("read", True), ("not works", True)):
            with self.subTest(action=action, reloads=reloads):
                item, press = self.item_to_press(action)
                with self.failing_saves() as (origin, errors, _, _):
                    self.open_studio_review_fixture(origin, "#show=answered")
                    words = "The menu still hides two choices." if action == "not works" else ""
                    line = NOT_SAVED if words else press_not_saved(action)
                    self.press_on(item.number, press, words)
                    self.wait_for_press(item.number, press, count=1, line=line)
                    if reloads:
                        self.reload_item(item.number)
                        self.wait_for_press(item.number, press, count=1, line=line)
                    errors.append(list_records.ListError("The test refuses this press."))
                    self.wait_for_press(item.number, press, count=1, line="", active=1)
                    self.studio_wait("document.body.innerText.split('The test refuses this press.').length===2")
                    if words:
                        self.assertEqual(self.studio_evaluate(f"""recordDetails(document.querySelector(
 '[data-list-item][data-number="{item.number}"]')).querySelector('[data-feedback-form]').elements.words.value"""), words)
                        self.assertIs(self.studio_evaluate("Object.keys(sessionStorage).some(key=>key.includes('/console/list-not-fixed-v1/'))"), False)
                _ = the_list.close(MORTY.id, item.id, "The test is complete.", source="nate")

    @unittest.skipUnless(shutil.which("google-chrome"), "Chrome is required for browser checks")
    def test_the_text_above_the_rows_needs_no_row(self) -> None:
        """A row can load after the text, and it can leave the page before the save succeeds."""
        for number in range(41):
            _ = self.add(f"Studio item {number}")
        item, press = self.item_to_press("read")
        above = "document.querySelector('[data-hidden-action-status]').textContent"
        row = f"""document.querySelector('[data-list-item][data-number="{item.number}"]')"""
        text = f"Item {item.number}: {ACTION_NOT_SAVED}"
        shows_text = f"{above}==={json.dumps(text)}"
        with self.failing_saves() as (origin, errors, _, _):
            self.open_studio_review_fixture(origin, "#show=answered")
            self.studio_wait(row)
            self.press_on(item.number, press)
            self.wait_for_press(item.number, press, count=1, line=ACTION_NOT_SAVED)
            _ = self.studio_evaluate(row + ".querySelector('.list-toggle').click()")
            self.studio_wait(shows_text)
            browser = self.chrome()
            added = browser.command("Page.addScriptToEvaluateOnNewDocument", {"source": """
const read=window.fetch,rows=Promise.withResolvers();
window.showRows=rows.resolve;
window.fetch=async(url,options)=>{
 if(options?.headers?.['X-Studio-Rows']) await rows.promise;
 return read(url,options);
};
"""}, browser.session)
            try:
                # The first screen of this address has no row of Answered.
                self.open_studio_review_fixture(origin, "?show=parked#show=answered")
                self.studio_wait(shows_text)
                self.assertIs(self.studio_evaluate(f"Boolean({row})"), False)
                _ = self.studio_evaluate("window.showRows()")
                self.studio_wait(row)
                self.assertEqual(self.studio_evaluate(above), text)
                _ = self.studio_evaluate(row + ".remove()")
                errors.clear()
                self.studio_wait(f"{above}===''")
            finally:
                _ = browser.command("Page.removeScriptToEvaluateOnNewDocument", {"identifier": added["identifier"]}, browser.session)

    def check_failed_save_result(self, error: Exception, *, reloads: bool, new_tab: bool = False) -> None:
        words = "Make the line shorter."
        kept = isinstance(error, the_list.ActionChanged)
        item = self.answered_item("Check the page layout")
        with self.failing_saves() as (origin, errors, _, sends):
            self.open_studio_review_fixture(origin, "#show=answered")
            self.send_words(item.number, "tell", words)
            self.wait_for_words(item.number, count=1, line=NOT_SAVED, words=words, locked=True)
            if new_tab:
                # A new tab has the storage of the browser, but not the storage of the closed tab.
                _ = self.studio_evaluate("addEventListener('pagehide',()=>sessionStorage.clear())")
            if reloads:
                self.reload_item(item.number)
                self.wait_for_words(item.number, count=1, line=NOT_SAVED, words=words, locked=True)
            errors.append(error)
            # The item keeps the words of an action that was not applied, so the box is empty.
            self.wait_for_words(item.number, count=1, line="", words="" if kept else words, locked=False)
            for text in (str(error), *([words] if kept else [])):
                self.studio_wait("recordDetails(document.querySelector('[data-number=\"" + str(item.number)
                                 + f"\"]')).textContent.includes({json.dumps(text)})")
            if not kept:
                self.reload_item(item.number)
                self.wait_for_words(item.number, count=1, line="", words=words, locked=False)
                self.assertEqual(self.studio_evaluate(
                    "Object.keys(localStorage).filter(key=>key.startsWith('console-refused:')).length"), 0)
            # The one message is the note about the words that were not applied.
            self.assertEqual(sends, ["tell"] if kept else [])
        _ = the_list.close(MORTY.id, item.id, "The test is complete.", source="nate")

    @unittest.skipUnless(shutil.which("google-chrome"), "Chrome is required for browser checks")
    def test_a_result_after_failed_saves_gives_the_words_back_once_refusal(self) -> None:
        self.check_failed_save_result(list_records.ListError("The test refuses these words."), reloads=False)

    @unittest.skipUnless(shutil.which("google-chrome"), "Chrome is required for browser checks")
    def test_a_result_after_failed_saves_gives_the_words_back_once_refusal_after_reload(self) -> None:
        self.check_failed_save_result(list_records.ListError("The test refuses these words."), reloads=True)

    @unittest.skipUnless(shutil.which("google-chrome"), "Chrome is required for browser checks")
    def test_a_result_after_failed_saves_gives_the_words_back_once_refusal_in_a_new_tab(self) -> None:
        self.check_failed_save_result(list_records.ListError("The test refuses these words."), reloads=True, new_tab=True)

    @unittest.skipUnless(shutil.which("google-chrome"), "Chrome is required for browser checks")
    def test_a_result_after_failed_saves_gives_the_words_back_once_changed_item(self) -> None:
        self.check_failed_save_result(the_list.ActionChanged("The item changed."), reloads=False)

    @unittest.skipUnless(shutil.which("google-chrome"), "Chrome is required for browser checks")
    def test_a_result_after_failed_saves_gives_the_words_back_once_changed_item_after_reload(self) -> None:
        self.check_failed_save_result(the_list.ActionChanged("The item changed."), reloads=True)

    @unittest.skipUnless(shutil.which("google-chrome"), "Chrome is required for browser checks")
    def test_a_long_refusal_in_a_full_browser_store_gives_the_words_back(self) -> None:
        for action, words in (("tell", "Make the line shorter."), ("tell", "Image: use the wide layout."),
                              ("not works", "The menu still hides two choices."), ("question", "Which shade of blue?")):
            with self.subTest(action=action, words=words):
                item, press = self.item_to_press(action)
                show = "#show=answered"
                if action == "question":
                    list_settings.write_model(list_records.folder(MORTY.id), list_settings.Model.NEW)
                    _ = the_list.ask_question(MORTY.id, item.id, OWNER, "Which color?", waits=True, request="color")
                    press = '[data-agent-reply] [value="question"]'
                    show = "#show=all"
                with self.failing_saves() as (origin, errors, _, _):
                    self.open_studio_review_fixture(origin, show)
                    self.press_on(item.number, press, words)
                    if action == "tell":
                        self.wait_for_words(item.number, count=1, line=NOT_SAVED, words=words, locked=True)
                    elif action == "question":
                        self.studio_wait(f"document.body.innerText.includes({json.dumps(NOT_SAVED)})")
                    else:
                        self.wait_for_press(item.number, press, count=1, line=NOT_SAVED)
                    # A new tab lacks the old session storage. It cannot ask the server for the reason.
                    _ = self.studio_evaluate("addEventListener('pagehide',()=>sessionStorage.clear())")
                    # The other page receives the refusal through the outbox.
                    self.chrome().navigate(origin + "/console/health")
                    _ = self.studio_evaluate(save_outbox.SCRIPT + """
let filler='';
for(let size=2**23;size>=1;size/=2)
 try{localStorage.setItem('filler',filler+'x'.repeat(size));filler+='x'.repeat(size);}catch{}
""")
                    errors.append(list_records.ListError("The test refuses these words. " * 200))
                    self.studio_wait("Object.keys(localStorage).some(key=>key.startsWith('console-refused:'))")
                    _ = self.studio_evaluate("localStorage.removeItem('filler')")
                    self.open_studio_review_fixture(origin, show)
                    self.studio_review_check(f"await openRow(row({item.number}));")
                    if action == "tell":
                        self.wait_for_words(item.number, count=1, line="", words=words, locked=False)
                    detail = f"""recordDetails(document.querySelector('[data-number="{item.number}"]')).textContent"""
                    reason = save_outbox.LONG_REFUSAL + (save_outbox.KEPT_WORDS if action == "tell" else "")
                    self.studio_wait(f"{detail}.includes({json.dumps(reason)})")
                    if action == "question":
                        self.assertIn(f"You wrote: “{words}”", str(self.studio_evaluate(detail)))
                    if action != "tell":
                        self.assertNotIn(save_outbox.KEPT_WORDS, str(self.studio_evaluate(detail)))
                _ = the_list.close(MORTY.id, item.id, "The test is complete.", source="nate")

    @unittest.skipUnless(shutil.which("google-chrome"), "Chrome is required for browser checks")
    def test_newer_words_stay_in_the_box_while_the_save_fails(self) -> None:
        item, words, newer = self.answered_item("Check the page layout"), "Make the line shorter.", "Use a wider column."
        with self.failing_saves() as (origin, errors, answered, sends):
            self.open_studio_review_fixture(origin, "#show=answered")
            answered.clear()
            self.send_words(item.number, "tell", words)
            self.reload_item(item.number)
            self.studio_review_check("""
 const field=recordDetails(row(NUMBER)).querySelector('[data-feedback-form]').elements.words;
 field.value=WORDS;field.dispatchEvent(new Event('input',{bubbles:true}));
""".replace("NUMBER", str(item.number)).replace("WORDS", json.dumps(newer)))
            answered.set()
            self.wait_for_words(item.number, count=1, line=NOT_SAVED, words=newer, locked=False)
            errors.clear()
            self.wait_for_words(item.number, count=0, line="", words=newer, locked=False)
            self.assertEqual(sends, ["tell"])

    @unittest.skipUnless(shutil.which("google-chrome"), "Chrome is required for browser checks")
    def test_a_later_action_does_not_hide_a_save_that_fails(self) -> None:
        words = "Make the line shorter."
        for action, newer in (("tell", "Use a wider column."), ("read", "")):
            with self.subTest(action=action):
                item = self.answered_item("Check the page layout")
                shown = f"""!document.querySelector('[data-list-item][data-number="{item.number}"]').hidden &&
 document.querySelector('[data-hidden-action-status]').textContent==={json.dumps(f"Item {item.number}: {NOT_SAVED}")}"""
                with self.failing_saves() as (origin, errors, answered, _):
                    self.open_studio_review_fixture(origin, "#show=answered")
                    answered.clear()
                    self.send_words(item.number, "tell", words)
                    self.reload_item(item.number)
                    if newer:
                        self.studio_review_check("""
 const field=recordDetails(row(NUMBER)).querySelector('[data-feedback-form]').elements.words;
 field.value=WORDS;field.dispatchEvent(new Event('input',{bubbles:true}));
""".replace("NUMBER", str(item.number)).replace("WORDS", json.dumps(newer)))
                    answered.set()
                    self.wait_for_words(item.number, count=1, line=NOT_SAVED, words=newer or words, locked=not newer)
                    self.studio_review_check("""
 recordDetails(row(NUMBER)).querySelector('[data-feedback-form] [value="ACTION"]').click();
 await until(()=>Object.keys(localStorage).filter(key=>key.startsWith('console-save:')).length===2);
 row(NUMBER).querySelector('.list-toggle').click();
""".replace("NUMBER", str(item.number)).replace("ACTION", action))
                    self.studio_wait(shown)
                    self.studio_wait("Object.entries(localStorage).filter(([key,value])=>key.startsWith('console-save:') && JSON.parse(value).hold).length===2")
                    self.assertIs(self.studio_evaluate(shown), True)
                    errors.clear()
                    self.studio_wait("!Object.keys(localStorage).some(key=>key.startsWith('console-save:'))")
                    self.studio_wait("document.querySelector('[data-hidden-action-status]').textContent===''")
                _ = the_list.close(MORTY.id, item.id, "The test is complete.", source="nate")

    @unittest.skipUnless(shutil.which("google-chrome"), "Chrome is required for browser checks")
    def test_a_failed_save_keeps_the_reason_of_a_failed_read(self) -> None:
        item = self.answered_item("Check the page layout")
        read, unread = the_list.mark_read_after_action, f"Item {item.number}: The answer is still unread."
        status = "document.querySelector('[data-hidden-action-status]').textContent"
        with (self.failing_saves() as (origin, errors, _, _),
              patch.object(the_list, "mark_read_after_action", side_effect=OSError("The item is locked.")) as reads,
              redirect_stderr(io.StringIO())):
            errors.clear()
            self.open_studio_review_fixture(origin, "#show=all")
            close = f"document.querySelector('[data-list-item][data-number=\"{item.number}\"] .list-toggle').click()"
            self.send_words(item.number, "tell", "Make the line shorter.")
            self.studio_wait(f"{status}.includes({json.dumps(unread)})")
            errors.append(OSError(errno.ENOSPC, "The disk is full."))
            self.send_words(item.number, "tell", "Use a wider column.")
            _ = self.studio_evaluate(close)
            for reason in (f"Item {item.number}: {NOT_SAVED}", unread):
                self.studio_wait(f"{status}.includes({json.dumps(reason)})")
            # The words are saved now, but the read fails again.
            errors.clear()
            self.studio_wait(f"{status}==={json.dumps(unread)}")
            reads.side_effect = read
            self.send_words(item.number, "tell", "Keep the title.")
            self.studio_wait(f"{status}===''")

    def test_an_answer_read_sends_the_start_notice_without_locks(self) -> None:
        """The server can stop after a close and before the start of the follower. The repeat of a read starts it."""
        keeper = MORTY.id
        list_settings.write_model(list_records.folder(keeper), list_settings.Model.NEW)
        for action in ("read", list_page.SHOWN_READ_ACTION):
            with self.subTest(action=action):
                item, page, status = self.linked_change_records(self.add("Check the window"))
                change_review.record_review_log(page.review_list, "C1", "Answer: The window stays open.", page.production,
                                                OWNER.id, event_time=NOW + timedelta(minutes=1))
                fields = {**self.rendered_list_read(item, status), "action": action}
                follower = the_list.add(keeper, "Run the check", owner=OWNER.id, source="nate", changes={
                    "item_type": list_records.ItemType.TASK,
                    "blocked_by": (list_records.ItemDependency(item.number, list_records.AFTER_CONDITION),)})
                with patch.object(the_list, "_start_followers"), patch.object(change_review, "_commit"):
                    _ = the_list.close(keeper, item.id, "Done.", source="nate")
                locks = (status.root / ".review-link-delivery.lock", status.root / ".change-image-references.lock",
                         list_records.item_store(keeper).lock_path())
                held: list[file_lock.LockAvailability] = []

                def send(owner: staff.StaffRow, words: str, *, once_key: str) -> the_list.AssignmentDelivery:
                    self.assertEqual(owner.id, OWNER.id)
                    self.assertIn(f"Item {follower.number} can start", words)
                    self.assertTrue(once_key)
                    self.assertEqual([lock for lock in locks if not lock.exists()], [])
                    held.extend(map(file_lock.probe_existing_exclusive, locks))
                    return the_list.AssignmentDelivery.ACCEPTED

                with patch.object(the_list, "_send_assignment_notice", send), patch.object(change_review, "_commit"):
                    for _ in range(2):
                        _ = list_page.save_action(status.root, urlencode(fields), status)
                self.assertEqual(held, [file_lock.LockAvailability.AVAILABLE] * len(locks))
                self.assertIs(list_records.load(keeper, follower.id).state, list_records.ItemState.WORKING)

    def test_signed_feedback_logs_words_and_uses_the_shared_sender(self) -> None:
        root = self.root / "reviews"
        item = self.add("The feedback row", number=106)
        initial = item
        with patch.object(change_page, "send_to_staff") as send:
            delivery = list_page.submit(root, urlencode(self.fields(item, "read")))
            list_page.deliver(delivery)
            send.assert_not_called()
            item = list_records.load(MORTY.id, item.id)
            self.assertIs(item.unread_since, list_records.NoTimestamp.UNSET)
            self.assertEqual(item.log[-1].what, list_records.MarkedRead())
            for action, extra, words in (
                    ("park", {"until": "2026-12-03"}, "Studio: nate parked item 106 until 2026-12-03."),
                    ("tell", {"words": "Explain this simply.\nKeep these words."}, "Explain this simply.\nKeep these words."),
                    ("remove", {}, "Studio: nate closed item 106.")):
                with self.subTest(action=action):
                    fields = self.fields(item, action, **extra)
                    delivery = list_page.submit(root, urlencode(fields))
                    item = list_records.load(MORTY.id, item.id)
                    feedback = the_list.feedback_requests(item)[fields["request"]]
                    self.assertEqual(feedback.words, words)
                    if action == "park":
                        self.assertEqual(item.parked_until, list_records.time_value("2026-12-03"))
                    if action == "tell":
                        self.assertEqual(item.log[-1].what, list_records.MarkedRead())
                    self.assertEqual(item.log[-2 if action == "tell" else -1].what, feedback)
                    self.assertEqual(the_list.feedback_notice_time(item), NOW)
                    body = self.render_card_fixture(root).decode()
                    if action == "remove":
                        self.assertNotIn(f'data-key="{MORTY.id}/{item.id}"', body)
                    else:
                        update = body.split('<td data-label="State">', 1)[1].split('</td>', 1)[0]
                        self.assertNotIn('data-feedback-notice', update)
                        self.assertIn('data-feedback-form', body)
                        log = body.split('<ol class="list-log">', 1)[1].split("</ol>", 1)[0]
                        self.assertIn("Feedback for morty", without_role_colors(log))
                        self.assertIn(html.escape(words.splitlines()[0]), re.sub(r"</?a\b[^>]*>", "", log))
                        if action == "park":
                            # An item has no link to itself.
                            self.assertIn("parked item 106 until 2026-12-03.", log)
                        self.assertNotIn(fields["request"], log)
                    list_page.deliver(delivery)
                    self.assertEqual(send.call_args.args[0], MORTY.id)
                    expected = "Studio: nate's words for item 106\n" + words if action == "tell" else words
                    self.assertEqual(send.call_args.args[2], expected)
                    item = list_records.load(MORTY.id, item.id)
                    if action != "remove":
                        body = self.render_card_fixture(root).decode()
                        update = body.split('<td data-label="State">', 1)[1].split('</td>', 1)[0]
                        self.assertNotIn('data-feedback-notice', update)
                        log = body.split('<ol class="list-log">', 1)[1].split("</ol>", 1)[0]
                        self.assertIn("Feedback sent to morty", without_role_colors(log))
                    before = send.call_count, item.log
                    list_page.deliver(list_page.submit(root, urlencode(fields)))
                    self.assertEqual((send.call_count, list_records.load(MORTY.id, item.id).log), before)
            self.assertEqual(item.state, list_records.ItemState.CLOSED)
            self.assertIs(item.parked_until, list_records.NoTimestamp.UNSET)
            self.assertEqual((item.title, item.owner, item.next_step), (initial.title, initial.owner, initial.next_step))
            _ = the_list.reopen(MORTY.id, item.id, source="morty")
            _ = the_list.update(MORTY.id, item.id, {"latest_status": "Morty acts."}, source="morty")
            good = self.fields(item, "tell", words="Keep it.")
            for body in (urlencode({**good, "token": "bad"}), urlencode(good) + '&id=L2',
                         urlencode({**good, "words": ""}), urlencode({**good, "words": " \t\n "}),
                         urlencode({**good, "action": "unknown"}),
                         urlencode({**good, "action": "park", "until": "2026-02-30"})):
                with self.subTest(body=body), self.assertRaises(ValueError):
                    _ = list_page.submit(root, body)

    def test_tell_reloads_and_delivers_for_a_stored_producer_id_with_a_space(self) -> None:
        root = self.root / "reviews"
        producer = staff.StaffId("old producer")
        item = self.add("The assigned item")
        item = self.assign_legacy_producer(item, producer)
        fields = self.fields(item, "tell", words="Keep these words.")
        delivery = list_page.submit(root, urlencode(fields))
        request = fields["request"]
        pending = the_list.feedback_requests(list_records.load(MORTY.id, item.id))[request]
        self.assertEqual((pending.state, pending.recipient), ("pending", producer))
        with (patch.object(staff, "snapshot", return_value=staff.StaffSnapshot((replace(MORTY, id=producer),))),
              patch.object(change_page, "send_to_staff") as send):
            list_page.deliver(delivery)
            send.assert_called_once()
            self.assertEqual(send.call_args.args,
                             (producer, change_page.SENDER, f"Studio: nate's words for item {item.number}\nKeep these words."))
        saved = the_list.feedback_requests(list_records.load(MORTY.id, item.id))[request]
        self.assertEqual((saved.state, saved.recipient, saved.words), ("sent", producer, "Keep these words."))

    def test_feedback_claim_releases_the_list_lock_during_delivery(self) -> None:
        root = self.root / "reviews"
        item = self.add("Send without blocking edits")
        other = self.add("Mark this item read")
        delivery = list_page.submit(root, urlencode(self.fields(item, "tell", words="Keep these words.")))
        entered, release = threading.Event(), threading.Event()
        def send(_recipient: staff.StaffId, _sender: str, _message: str, *, key: str, **_options: str) -> None:
            self.assertTrue(key.startswith("review:"))
            entered.set()
            if not release.wait(TEST_HANG_GUARD_SECS):
                raise RuntimeError("the test did not release delivery")
        def edit_items() -> None:
            _ = the_list.update(MORTY.id, item.id, {"latest_status": "Morty edited during delivery"}, source="morty")
            _ = the_list.mark_read(MORTY.id, other.id, source=list_records.PAGE_SOURCE)
        with patch.object(change_page, "send_to_staff", side_effect=send) as sends, ThreadPoolExecutor(max_workers=2) as pool:
            sending = pool.submit(list_page.deliver, delivery)
            try:
                self.assertTrue(entered.wait(TEST_HANG_GUARD_SECS))
                list_page.deliver(delivery)
                edited = pool.submit(edit_items)
                edited.result(TEST_HANG_GUARD_SECS)
                self.assertIs(list_records.load(MORTY.id, other.id).unread_since, list_records.NoTimestamp.UNSET)
                self.assertEqual(sends.call_count, 1)
            finally:
                release.set()
            sending.result(TEST_HANG_GUARD_SECS)
        current = list_records.load(MORTY.id, item.id)
        self.assertEqual(current.latest_status, "Morty edited during delivery")
        self.assertEqual(tuple(the_list.feedback_requests(current).values())[-1].state, "sent")
        self.assertIs(the_list.feedback_notice_time(current), list_records.NoTimestamp.UNSET)


if __name__ == '__main__':
    _ = unittest.main()
