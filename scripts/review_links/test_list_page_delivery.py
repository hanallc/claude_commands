"""Test The List page sends, delivery states and the Not fixed flow in a real browser."""
from __future__ import annotations
import html
import io
import json
import os
import re
import shutil
import sys
import threading
import time
import unittest
from concurrent.futures import Future, ThreadPoolExecutor
from contextlib import redirect_stderr, redirect_stdout
from dataclasses import replace
from datetime import timedelta
from pathlib import Path
from typing import cast
from unittest.mock import patch
from urllib.parse import urlencode
from uuid import uuid4
from xml.etree import ElementTree
from scripts.production import list_records
from scripts.herdr.place import HerdrPlace
from scripts.lib import conf, file_lock
from scripts.lib.test_hang_guard import TEST_HANG_GUARD_SECS
from scripts.lib.user_zone import shown_time, user_zone
from scripts.lint.memory_test_support import write_config_fixture
from scripts.message import send_result, sessions
from scripts.review_links.test_page_question import FakeQuestionTransport, question_outcome
from scripts.production import (change_routing, delivery_state, investigation, list_exchange, repeat_rule,
                                session_pane, staff, the_list, unrouted_alert)
from scripts.review_links import go_ledger, list_page, serve, staff_names
from scripts.review_links import answer_sources, change_page, decision_items, question_record
from scripts.review_links import review_actions, review_events, review_items, review_page, send_hold
from scripts.review_links.server_test_support import started_review_server
from scripts.review_links.test_staff_names import without_role_colors
from scripts.review_links.list_page_test_support import (ListPageFixture, MORTY, OWNER, OTHER, DWIGHT, NOW,
                                                         DELIVERED_SEEN_FETCH_STUB,
                                                         without_scripts, AWAIT_STUDIO_FORM, load_tests as load_tests)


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
            self.assertTrue(all(delivery.recipients == (OWNER.id,) and words in delivery.message
                                for delivery in deliveries))
            row = change_page.answer_row(replace(page, rows=('C1',)), 'C1')
            self.assertEqual([event.words for event in review_events.decode(row['Review log'])],
                             ['feedback: ' + words] * 3)

    @unittest.skipUnless(shutil.which("google-chrome"), "Chrome is required for browser checks")
    def test_linked_change_thumb_sends_your_words(self) -> None:
        delivered = threading.Event()
        with self.studio_linked_changes_fixture(delivery_finished=delivered) as (_, _page, _status, deliveries):
            self.check_studio_linked_changes(r"""
 await openRow(row(1));
 await openChange(1);
 const words=recordDetails(row(1)).querySelector('[data-feedback-form]').elements.words;
 words.value='The window closes too soon.';
 words.dispatchEvent(new Event('input',{bubbles:true}));
 thumb(1,'not works').click();
 await ready(()=>thumb(1,'not works').getAttribute('aria-pressed')==='true','Does not work');
""")
            self.assertTrue(delivered.wait(TEST_HANG_GUARD_SECS))
            fault, = deliveries
            self.assertIn('The window closes too soon.', fault.message)
            self.assertEqual(fault.recipients, (OTHER.id, MORTY.id))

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
   if(url===location.pathname && options?.method==='POST' && options.body.get('action')==='read')
    return realFetch(url,options).then(()=>Response.json({state:'read'}));
   return realFetch(url,options);
  };
 });
 words.value='I will use that width.';words.dispatchEvent(new Event('input',{bubbles:true}));
 form.querySelector('[value="read"]').click();
 await reportReady;await paint();
 check(status.textContent===reviewSaveUnknown,'Show the unknown outcome while the report is pending.');
 if(recordIsOpen(item)) toggle.click();
 const line=()=>document.querySelector('[data-hidden-action-status]');
 await paint();
 check(line().textContent.includes(reviewSaveUnknown),'Keep the line visible after the card closes.');
 release();
 await until(()=>!row(1) || row(1).dataset.state==='Closed');
 check(receipt?.outcome==='saved' && receipt.words_saved===true,'The List receipt confirms the save.');
 check(line().hidden && !line().textContent.includes(reviewSaveUnknown),'Clear the line after the receipt confirms the save.');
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
   if(url===location.pathname && options?.method==='POST' && options.body.get('action')==='read')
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
 check(status().textContent===reviewSaveUnknown && reopened.elements.words.value===words,
  'The reopened dialog shows the pending save and the draft.');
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
 await paint();
 check(status(second).textContent==='Not saved: The second save was refused. Your words were not sent.',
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
 await paint();
 reports[1].reply(Response.json({outcome:'saved',words_saved:true}));
 await paint();
 check(status(fourth).textContent==='Not saved: The fourth save was refused. Your words were not sent.',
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
        tries = conf.read("review_links").whole("delivery_tries")
        keys: list[str] = []

        def send_pending(_recipient: staff.StaffId, _sender: str, _message: str, *, key: str, **_options: str) -> change_page.DeliveryOutcome:
            keys.append(key)
            if len(keys) == tries:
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

        with (patch.object(change_page, "send_to_staff", side_effect=send),
              self.studio_review_server() as origin):
            self.open_studio_review_fixture(origin)
            self.studio_review_check(r"""
 const detail=await openRow(row(2));
 detail.querySelector('[data-list-linked-card]').click();
 const overlay=dialog.querySelector('[data-list-linked-overlay] [data-list-item]');
 const form=()=>recordDetails(overlay).querySelector('[data-studio-question-card] [data-review-form]');
 await until(form);
 const original=form(),words=original.elements.feedback;
 words.value='Does this layout fit on a phone?';words.dispatchEvent(new Event('input'));
 original.querySelector('[value="question"]').click();
 await until(()=>form() && form()!==original);
 const status=form().querySelector('[data-send-status]');
 check(dialog.open && status.hidden,'The new form shows no delivery failure.');
 close();
 check(!dialog.open,'Close dismisses the overlay.');
""")
            self.assertTrue(alerted.wait(TEST_HANG_GUARD_SECS))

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
                    self.assertEqual(saved["status"], 200, saved)
                    self.assertIs(cast(dict[str, object], saved["result"])["words_saved"], True, saved)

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
        with patch.object(review_items, "read", return_value=[review]):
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
                rendered_row = page.split(f'data-number="{item.number}"', 1)[1].split('</tbody>', 1)[0]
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
                self.assertEqual(panel.get("next_step_html"), "<p>Nothing is open.</p>")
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

    def test_repair_feedback_recovers_after_pending_or_partial_delivery(self) -> None:
        root = self.root / "reviews"
        _ = write_config_fixture(conf.path("review_links"), "delivery_tries=1\n")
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
                self.assertEqual(notices, [replace(feedback, state="sent", alerted_to="")])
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
        _ = write_config_fixture(conf.path("review_links"), "delivery_tries=1\ndelivery_pause_seconds=0\n")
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

    def test_remove_alerts_the_showrunner_after_an_unconfirmed_send(self) -> None:
        item = self.add("Remove this duplicate")
        fields = self.fields(item, "remove")
        delivery = list_page.submit(self.root / "reviews", urlencode(fields))
        with (patch.object(change_page, "send_to_staff", side_effect=change_page.UnconfirmedSend("offline")),
              patch.object(change_page, "alert_delivery_failures", return_value=True) as alert):
            list_page.deliver(delivery)
        alert.assert_called_once()
        self.assertEqual(alert.call_args.kwargs["recipients"], (OWNER.id,))
        feedback = the_list.feedback_requests(list_records.load(MORTY.id, item.id))[fields["request"]]
        self.assertEqual((feedback.state, feedback.alerted_to), ("alerted", OWNER.name))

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
 check(row.hidden,'Unpark removes the item from Parked');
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
            change_page.recover_deferred_questions(reopened)
            list_page.deliver(list_page.submit(root, fields, reopened))
            self.assertTrue(reopened.has_deferred_questions())
            return question_outcome()

        with (patch.object(change_page, "send_question", side_effect=send_with_damage) as send,
              redirect_stderr(io.StringIO()), self.assertRaisesRegex(ValueError, "Invalid delivery field job_id")):
            list_page.deliver(asked)
        send.assert_called_once_with(MORTY.id, claimed.message, claimed.message_id)
        with self.assertRaisesRegex(ValueError, "Invalid delivery field job_id"):
            _ = change_page.read_question_attempt(path)
        with patch.object(change_page, "send_question", return_value=question_outcome("skipped")) as send:
            change_page.recover_deferred_questions(reopened)
            change_page.recover_deferred_questions(reopened)
            list_page.deliver(list_page.submit(root, fields, reopened))
        send.assert_called_once_with(MORTY.id, claimed.message, claimed.message_id)
        self.assertFalse(reopened.has_deferred_questions())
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
                sending = replace(claimed, state=delivery_state.QuestionSendState.SENDING,
                                  owner=replace(claimed.owner, job_id=old_job_id))
                delivery.job.release()
                with status.locked():
                    change_page.publish_question_attempt(path, sending)
                locks = {"row": attempt_lock.with_name(path.name), "job": attempt_lock.with_name(old_job_id),
                         "attempt": attempt_lock}

                def send_while_locked(_recipient: staff.StaffId, _message: str, _message_id: str
                                      ) -> tuple[send_result.ConfirmedSendOutcome, str]:
                    for kind, candidate in locks.items():
                        with file_lock.exclusive(candidate, wait=False) as lock:
                            self.assertIs(lock, file_lock.LockResult.BUSY, kind)
                    return question_outcome("skipped")

                reopened = change_page.DeliveryStatus(root)
                with patch.object(change_page, "send_question", side_effect=send_while_locked) as send:
                    with file_lock.exclusive(locks[held]):
                        change_page.recover_review_messages(reopened)
                        send.assert_not_called()
                        self.assertTrue(reopened.has_deferred_questions())
                        self.assertEqual(change_page.read_question_attempt(path), sending)
                    change_page.recover_deferred_questions(reopened)
                    change_page.recover_deferred_questions(reopened)
                send.assert_called_once_with(MORTY.id, claimed.message, claimed.message_id)
                self.assertFalse(reopened.has_deferred_questions())
                saved = change_page.read_question_attempt(path)
                self.assertIs(saved.state, delivery_state.QuestionSendState.SENT)
                self.assertEqual(saved.attempt_id, claimed.attempt_id)

    def test_startup_requeues_a_question_when_a_sender_lock_cannot_open(self) -> None:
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
            self.assertTrue(reopened.has_deferred_questions())
            self.assertEqual(change_page.read_question_attempt(path), claimed)
            with file_lock.exclusive(attempt_lock.with_name(path.name), wait=False) as lock:
                self.assertIs(lock, file_lock.LockResult.ACQUIRED)
            attempt_lock.rmdir()
            change_page.recover_deferred_questions(reopened)
        lines = errors.getvalue().splitlines()
        self.assertEqual(len(lines), 1)
        self.assertTrue(lines[0].startswith(f"review-links question {delivery.row}: "))
        self.assertIn(attempt_lock.name, lines[0])
        send.assert_called_once_with(MORTY.id, claimed.message, claimed.message_id)
        self.assertFalse(reopened.has_deferred_questions())
        saved = change_page.read_question_attempt(path)
        self.assertIs(saved.state, delivery_state.QuestionSendState.SENT)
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
                    self.assertEqual(send.call_args.args[0], f"session:{MORTY.current_session}")

                edited = the_list.update(MORTY.id, item.id, {"title": "New title"}, source="morty")
                target = change_page.list_question_target(Path(claimed.source.path), edited.id, edited.number,
                                                          edited.title, MORTY.id, keeper=MORTY.id)
                with status.locked(), self.subTest(check="state after edit"):
                    view = change_page.question_delivery_view(status, target.saved(edited.questions[0]))
                    self.assertEqual(view.state, previous_state)

                with patch.object(change_page, "send_question", return_value=question_outcome()) as send:
                    change_page.recover_review_messages(status)
                    if previous_state is state.READY:
                        send.assert_called_once_with(MORTY.id, claimed.message, claimed.message_id)
                    else:
                        send.assert_not_called()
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
 check(!document.querySelector('[data-record-inline-view]'),'The refresh closes the submitted panel.');
 const replacement=snapshot.cloneNode(true);
 item(replacement).dataset.detailRevision='replacement';
 if(readonly) item(replacement).querySelector('[data-feedback-form]').remove();
 applyListSnapshot(replacement);
 item(document).querySelector('.list-toggle').click();
 check(!form.isConnected && recordIsOpen(item(document)),
  'The refresh replaces the submitted panel and its request.');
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

    @unittest.skipUnless(shutil.which("google-chrome"), "Chrome is required for browser checks")
    def test_browser_not_fixed_moves_the_repaired_row_to_working(self) -> None:
        item = self.file_repaired_report("The menu hides two choices")
        _ = self.add("Another item needs attention", marks=frozenset({list_records.ItemMark.NEEDS_ME}))
        _ = write_config_fixture(conf.path("review_links"), "undo_seconds=2\n")
        root = self.root / "reviews"
        row = f'document.querySelector(\'[data-number="{item.number}"]\')'
        form = f'recordDetails({row}).querySelector("[data-feedback-form]")'
        with (patch.object(change_page, "send_question", return_value=question_outcome()),
              patch.object(change_page, "send_to_staff", return_value=None) as send):
            list_page.deliver(list_page.submit(root, urlencode(self.fields(item, "question", words="Does the menu fit?"))))
            self.answer_studio_question(item)
            with self.studio_review_server() as origin:
                self.open_studio_review_fixture(origin, "?show=answered")
                self.assertIs(self.studio_evaluate(f'!{row}.hidden'), True)
                self.studio_click(f'{row}.querySelector(".list-toggle")')
                self.studio_wait(form)
                self.studio_click(f'{form}.querySelector(\'[value="read"]\')')
                self.studio_wait(f'{row}.dataset.unreadAnswer==="false" && {row}.hidden')
                link = urlencode({"show": "needs-me", "item": f"{MORTY.id}/{item.id}", "reveal": "1"})
                self.open_studio_review_fixture(origin, "?" + link)
                self.assertIs(self.studio_evaluate(f'!{row}.hidden && recordIsOpen({row})'), True)
                self.studio_wait(form)
                self.assertIs(self.studio_evaluate(f'!{form}.querySelector(\'[value="works"]\').disabled'), True)
                _ = self.studio_evaluate(f"""{form}.elements.words.value='Two choices are still missing.';
 {form}.elements.words.dispatchEvent(new Event('input'));""")
                self.studio_click(f'{form}.querySelector(\'[value="not works"]\')')
                self.studio_wait(f'!{row}.getClientRects().length && document.querySelector("[data-send-undo] button")')
                self.studio_wait('!document.querySelector("[data-send-undo] button")')
                self.studio_wait(f'!{row}.hasAttribute("data-send-held") && !{form}.dataset.sending')
                position = f"""[{row}.dataset.state,{row}.hidden,
 Boolean({row}.closest("[data-linked-item]")),
 document.querySelector("#filter-show-working").dataset.filterCount]"""
                after_save = self.studio_evaluate(position)
                address = cast(str, self.studio_evaluate("location.href"))
                self.chrome().navigate("about:blank")
                self.chrome().navigate(address)
                after_reload = self.studio_evaluate(position)
                self.assertEqual((after_save, after_reload), (["Working", True, False, "1"],) * 2)
                _ = self.studio_evaluate('document.querySelector("#filter-show-working").click()')
                self.assertIs(self.studio_evaluate(f'!{row}.hidden && {row}.dataset.state==="Working"'), True)
        sent = [call.args[0] for call in send.call_args_list if "Two choices are still missing." in call.args[2]]
        self.assertCountEqual(sent, [OWNER.id, DWIGHT.id])

    @unittest.skipUnless(shutil.which("google-chrome"), "Chrome is required for browser checks")
    def test_browser_not_fixed_shows_working_before_delivery(self) -> None:
        item = self.file_repaired_report("Fix the menu")
        _ = write_config_fixture(conf.path("review_links"), "undo_seconds=10\n")
        owner_receipt: Future[None] = Future()
        producer_receipt: Future[None] = Future()
        finish_owner = threading.Event()

        def send(recipient: staff.StaffId, _sender: str, message: str, **_options: object) -> None:
            if "Not fixed for item" not in message:
                return
            if recipient == OWNER.id:
                self.assertTrue(finish_owner.wait(TEST_HANG_GUARD_SECS))
                owner_receipt.set_result(None)
            elif recipient == DWIGHT.id:
                producer_receipt.set_result(None)

        selector = f'[data-number="{item.number}"]'
        row = f"document.querySelector({json.dumps(selector)})"
        with (patch.object(change_page, "send_to_staff", side_effect=send),
              self.studio_review_server() as origin):
            try:
                self.open_studio_review_fixture(origin, "?show=all")
                self.studio_click(f'{row}.querySelector(".list-toggle")')
                # An opened row reads its details from the server, so the test waits for the loaded form.
                self.studio_wait(f'recordDetails({row}).querySelector(\'[value="not works"]\')')
                result = self.studio_evaluate(f'''(async()=>{{
 const item=()=>{row};
 const button=recordDetails(item()).querySelector('[value="not works"]');
 const undo=()=>Boolean(document.querySelector("[data-send-undo] button"));
 const held=()=>item().hasAttribute("data-send-held");
 let duringUndo,afterUndo;
 await new Promise((resolve,reject)=>{{
  const timer=setTimeout(()=>{{observer.disconnect();reject(new Error('Studio did not show the pending delivery.'));}},25000);
  const observer=new MutationObserver(()=>{{
   if(undo()) duringUndo=held();
   else if(duringUndo!==undefined && afterUndo===undefined) afterUndo=held();
   const status=recordDetails(item())?.querySelector('[data-send-status]')?.textContent;
   if(!undo() && status==='Saved. Delivery is pending.'){{
    observer.disconnect();clearTimeout(timer);resolve();
   }}
  }});
  observer.observe(document.body,{{subtree:true,childList:true,attributes:true,characterData:true}});
  button.click();
 }});
 const working=document.querySelector("#filter-show-working");
 const all=[item().dataset.state,Boolean(item().getClientRects().length),undo(),
                held(),working.dataset.filterCount];
 working.click();
 const inWorking=Boolean(item().getClientRects().length);
 document.querySelector("#filter-show-needs-me").click();
 const inNeedsMe=Boolean(item().getClientRects().length);
 document.querySelector("#filter-show-all").click();
 if(!recordIsOpen(item()) && item().getClientRects().length) item().querySelector(".list-toggle").click();
 return [all,inWorking,inNeedsMe,duringUndo,afterUndo];
}})()''')
                self.assertTrue(not owner_receipt.done())
                status = f'recordDetails({row})?.querySelector("[data-send-status]")?.textContent'
                self.studio_wait(f"{status}==='Saved. Delivery is pending.'")
                self.assertEqual(result, [["Working", True, False, False, "1"], True, False, True, False])
                self.assertFalse(owner_receipt.done())
                self.assertEqual(self.studio_evaluate(status), "Saved. Delivery is pending.")
            finally:
                finish_owner.set()
            owner_receipt.result(timeout=TEST_HANG_GUARD_SECS)
            producer_receipt.result(timeout=TEST_HANG_GUARD_SECS)
            self.studio_wait(f"{status}===''")
            self.assertIs(self.studio_evaluate(
                f'Boolean(recordDetails({row}).querySelector(\'[value="not works"]\')?.getClientRects().length)'
            ), True)

    @unittest.skipUnless(shutil.which("google-chrome"), "Chrome is required for browser checks")
    def test_not_fixed_late_undo_reports_pending_until_confirmation(self) -> None:
        self.check_late_not_fixed_undo(check_row=False)

    @unittest.skipUnless(shutil.which("google-chrome"), "Chrome is required for browser checks")
    def test_not_fixed_rejected_undo_restores_the_row_before_delivery(self) -> None:
        self.check_late_not_fixed_undo(check_row=True)

    @unittest.skipUnless(shutil.which("google-chrome"), "Chrome is required for browser checks")
    def test_not_fixed_retry_follows_the_original_delivery(self) -> None:
        item = self.file_repaired_report("Fix the menu")
        _ = write_config_fixture(conf.path("review_links"), "undo_seconds=1\n")
        release = threading.Event()

        def send(recipient: staff.StaffId, _sender: str, message: str, **_options: str) -> None:
            if recipient == OWNER.id and "Not fixed for item" in message:
                self.assertTrue(release.wait(TEST_HANG_GUARD_SECS))

        with (patch.object(change_page, "send_to_staff", side_effect=send) as sent,
              self.studio_review_server() as origin):
            try:
                self.open_not_fixed_probe(origin, item)
                _ = self.studio_evaluate(r"""
 const actualFetch=window.fetch;
 window.repairPosts=0;
 window.followedRepairChecks=[];
 window.fetch=async(path,options)=>{
  const heldResult=String(path).startsWith('/send-hold/') && !options?.method;
  if(heldResult && window.originalRepairCheck) followedRepairChecks.push(path);
  if(options?.method==='POST' && new URLSearchParams(options.body).get('action')==='not works')
   window.repairPosts++;
  const response=await actualFetch(path,options);
  if(heldResult && response.headers.get('X-Send-Hold')==='pending' && !window.originalRepairCheck){
   const result=await response.clone().json();
   if(result.delivery_pending){
    window.originalRepairCheck=path;
    return Response.json({reason:'The fixture lost the held result.'},{status:503});
   }
  }
  return response;
 };
 repairButton().click();
""")
                self.studio_wait("window.originalRepairCheck && repairStatus().includes('lost the held result')")
                _ = self.studio_evaluate("repairButton().click()")
                self.studio_wait("followedRepairChecks.length && repairRow().dataset.state==='Working'")
                self.assertIs(self.studio_evaluate("followedRepairChecks[0]===originalRepairCheck && repairPosts===1"),
                              True)
                release.set()
                self.studio_wait("repairStatus()===''")
                self.assertEqual(self.studio_evaluate("repairForm().elements.words.value"), "")
            finally:
                release.set()
        self.assertCountEqual([call.args[0] for call in sent.call_args_list], [OWNER.id, DWIGHT.id])

    @unittest.skipUnless(shutil.which("google-chrome"), "Chrome is required for browser checks")
    def test_not_fixed_shows_delivery_after_the_status_window(self) -> None:
        item = self.file_repaired_report("Fix the menu")
        _ = write_config_fixture(conf.path("review_links"),
                                 "undo_seconds=0\npage_request_timeout_seconds=4\npage_delivery_window_seconds=1\n")
        release = threading.Event()

        def send(recipient: staff.StaffId, _sender: str, message: str, **_options: str) -> None:
            if recipient == OWNER.id and "Not fixed for item" in message:
                self.assertTrue(release.wait(TEST_HANG_GUARD_SECS))

        with (patch.object(change_page, "send_to_staff", side_effect=send),
              self.studio_review_server() as origin):
            try:
                self.open_not_fixed_probe(origin, item)
                _ = self.studio_evaluate(r"""
 const actualFetch=window.fetch;
 window.fetch=async(path,options)=>{
  const response=await actualFetch(path,options);
  if(String(path).startsWith('/send-hold/') && response.headers.get('X-Send-Hold')==='pending'){
   const result=await response.clone().json();
   if(result.delivery_pending) window.repairSavedBeforeDelivery=true;
  }
  return response;
 };
 repairButton().click();
""")
                self.studio_wait("window.repairSavedBeforeDelivery && repairStatus()==='Saved. Delivery is pending.'")
                self.assertEqual(self.studio_evaluate("""(async()=>{
 await new Promise(resolve=>setTimeout(resolve,5500));
 return repairStatus();
})()"""), "Saved. Delivery is pending.")
                self.assertIs(self.studio_evaluate("repairRow().dataset.state==='Working' && !repairRow().hidden"), True)
                release.set()
                self.studio_wait("repairStatus()===''")
                self.assertEqual(self.studio_evaluate("repairForm().elements.words.value"), "")
            finally:
                release.set()

    @unittest.skipUnless(shutil.which("google-chrome"), "Chrome is required for browser checks")
    def test_not_fixed_shows_delivery_status_below_the_selected_chip(self) -> None:
        _ = write_config_fixture(conf.path("review_links"), "undo_seconds=1\ndelivery_tries=1\n")
        reason = "The owner cannot receive messages."
        outcomes = (
            (change_page.UnconfirmedSend("Sender timed out."), "Saved. The sender has not confirmed delivery."),
            (RuntimeError(reason), f"Delivery failed: {reason}"),
        )
        status = 'document.querySelector("[data-hidden-action-status]")'
        for error, message in outcomes:
            with self.subTest(message=message):
                item = self.file_repaired_report("Fix the menu")
                release = threading.Event()

                def send(*_args: object, **_options: object) -> None:
                    self.assertTrue(release.wait(TEST_HANG_GUARD_SECS))
                    raise error

                with (patch.object(change_page, "send_to_staff", side_effect=send),
                      patch.object(change_page, "alert_delivery_failures", return_value=False),
                      self.studio_review_server() as origin):
                    try:
                        self.open_not_fixed_probe(origin, item, show="delivered")
                        self.studio_click("repairButton()")
                        # The row shows Working at Undo end; the pending status follows with the server reply.
                        pending = json.dumps(f"Item #{item.number}: Saved. Delivery is pending.")
                        self.studio_wait(f"!{status}.hidden && {status}.textContent==={pending}")
                        self.assertIs(self.studio_evaluate("repairRow().dataset.state==='Working' && repairRow().hidden"),
                                      True)
                        release.set()
                        final = f"Item #{item.number}: {message}"
                        self.studio_wait(f'!{status}.hidden && {status}.textContent==={json.dumps(final)}')
                    finally:
                        release.set()

    @unittest.skipUnless(shutil.which("google-chrome"), "Chrome is required for browser checks")
    def test_not_fixed_shows_pending_after_another_card_opens_during_undo(self) -> None:
        _ = write_config_fixture(conf.path("review_links"), "undo_seconds=4\ndelivery_tries=1\n")
        item = self.file_repaired_report("Fix the menu")
        other = self.file_repaired_report("Fix the toolbar")
        release = threading.Event()
        reason = "The owner cannot receive messages."

        def send(*_args: object, **_options: object) -> None:
            self.assertTrue(release.wait(TEST_HANG_GUARD_SECS))
            raise RuntimeError(reason)

        status = 'document.querySelector("[data-hidden-action-status]")'
        other_toggle = f'document.querySelector(\'[data-number="{other.number}"] .list-toggle\')'
        with (patch.object(change_page, "send_to_staff", side_effect=send),
              patch.object(change_page, "alert_delivery_failures", return_value=False),
              self.studio_review_server() as origin):
            try:
                self.open_not_fixed_probe(origin, item, show="delivered")
                self.studio_click("repairButton()")
                self.studio_wait("repairRow().hasAttribute('data-send-held')")
                self.studio_click(other_toggle)
                self.assertIs(self.studio_evaluate(f"{other_toggle}.getAttribute('aria-expanded')==='true' && "
                                                   + "repairRow().hasAttribute('data-send-held')"), True)
                # The row shows Working at Undo end; the pending status follows with the server reply.
                pending = json.dumps(f"Item #{item.number}: Saved. Delivery is pending.")
                self.studio_wait(f"!{status}.hidden && {status}.textContent==={pending}")
                self.assertIs(self.studio_evaluate("repairRow().dataset.state==='Working' && repairRow().hidden"), True)
                release.set()
                final = f"Item #{item.number}: Delivery failed: {reason}"
                self.studio_wait(f"!{status}.hidden && {status}.textContent==={json.dumps(final)}")
                self.assertEqual(self.studio_evaluate(f"{other_toggle}.getAttribute('aria-expanded')"), "true")
            finally:
                release.set()

    @unittest.skipUnless(shutil.which("google-chrome"), "Chrome is required for browser checks")
    def test_not_fixed_sender_timeout_shows_a_saved_status(self) -> None:
        item = self.file_repaired_report("Fix the menu")
        _ = write_config_fixture(conf.path("review_links"), "undo_seconds=0\ndelivery_tries=1\n")
        with (patch.object(change_page, "send_to_staff", side_effect=change_page.UnconfirmedSend("Sender timed out.")),
              self.studio_review_server() as origin):
            self.open_not_fixed_probe(origin, item)
            _ = self.studio_evaluate("repairButton().click()")
            self.studio_wait("repairStatus().includes('has not confirmed delivery')")
            self.assertEqual(self.studio_evaluate("repairStatus()"), "Saved. The sender has not confirmed delivery.")
            self.assertIs(self.studio_evaluate("repairRow().dataset.state==='Working' && !repairButton().disabled"), True)
            self.assertIs(self.studio_evaluate('document.querySelector("[data-hidden-action-status]").hidden'), True)

    @unittest.skipUnless(shutil.which("google-chrome"), "Chrome is required for browser checks")
    def test_not_fixed_shows_the_sender_refusal_reason(self) -> None:
        item = self.file_repaired_report("Fix the menu")
        _ = write_config_fixture(conf.path("review_links"), "undo_seconds=0\ndelivery_tries=1\n")
        reason = "The owner cannot receive messages."
        with (patch.object(change_page, "send_to_staff", side_effect=RuntimeError(reason)),
              patch.object(change_page, "alert_delivery_failures", return_value=False),
              self.studio_review_server() as origin):
            self.open_not_fixed_probe(origin, item)
            _ = self.studio_evaluate("repairButton().click()")
            self.studio_wait("repairStatus() && repairStatus()!=='Saved. Delivery is pending.'")
            self.assertEqual(self.studio_evaluate("repairStatus()"), f"Delivery failed: {reason}")
            self.assertEqual(self.studio_evaluate("repairRow().dataset.state"), "Working")

    def test_repair_and_not_fixed_keep_links_in_the_open_item(self) -> None:
        repair_url = "https://example.test/repair"
        feedback_url = "https://example.test/feedback"
        item = self.file_repaired_report("Fix the menu", f"Try {repair_url}.")
        root = self.root / "reviews"
        body = self.render_card_fixture(root, include_counts=False).decode()
        row = body.split('<tr class="list-row">', 1)[1].split("</tr>", 1)[0]
        self.assertIn(f"Try {repair_url}.", row)
        self.assertNotIn("<a ", row)
        self.assertIn('<h3>How to try</h3><p>Try <a class="item-url"', body)
        self.assertIn(f'href="{repair_url}" target="_blank" rel="noopener"', body)

        fields = self.fields(item, "not works", words=f"See {feedback_url}.")
        _ = list_page.submit(root, urlencode(fields))
        saved = list_page.saved_action_state(MORTY.id, item.id, include_detail=True)
        self.assertEqual(saved.get("next_step_sort"), "dwight repairs it again")
        self.assertIn('class="staff-name', saved.get("next_step_html", ""))
        panel = saved.get("detail_html", "")
        self.assertIn(f'<p>Not fixed: See <a class="item-url" href="{feedback_url}" '
                      + 'target="_blank" rel="noopener">', panel)
        links = panel.split('<section class="item-links">', 1)[1].split("</section>", 1)[0]
        rows = ElementTree.fromstring(f"<section>{links}</section>").findall("ul/li")
        self.assertEqual([(row[0].get("href"), row[1].text) for row in rows],
                         [(repair_url, "Next step"), (feedback_url, "Feedback")])

    @unittest.skipUnless(shutil.which("google-chrome"), "Chrome is required for this browser test")
    def test_list_repair_undo_restores_the_draft_and_works_leaves_needs_me(self) -> None:
        _ = self.file_repaired_report("Fix the menu", "Open the menu and count all six choices.")
        steps = r"""
 document.querySelector('[data-undo-seconds]').dataset.undoSeconds='30';
 const originalFetch=window.fetch;let undos=0;
 const undoOutcome=UNDO_OUTCOME;
 let undoPath='';
 const delivered={item_state:'Delivered',unread:'false',state_time_html:'<time>13:00</time>'};
 window.fetch=withDeliveredSeenResponse(async(path,options={})=>{
  if(String(path).endsWith('/undo')){
   undos++;undoPath=String(path);
   if(undoOutcome===null) return new Response('Invalid JSON');
   return Response.json({outcome:undoOutcome});
  }
  if(String(path).startsWith('/send-hold/')){
   if(undoOutcome==='undone') return Response.json(delivered);
   return Response.json({reason:'The hold result is unavailable.'},
    {status:404,headers:{'X-Send-Hold-Outcome':'missing'}});
  }
  if(options.method==='POST'){
   const fields=new URLSearchParams(options.body);
   check(new Headers(options.headers).get('X-Undo-Hold')==='1',
    fields.get('action')+' uses the shared Undo flow.');
   requests.push(fields);
   return Response.json({hold:new Headers(options.headers).get('X-Undo-Request'),seconds:30},
    {status:202,headers:{'X-Send-Hold':'held'}});
  }
  return originalFetch(path,options);
 });
 const until=async(test,label)=>{
  const end=performance.now()+5000;
  while(!test()){
   if(performance.now()>end) throw new Error(label);
   await new Promise(resolve=>requestAnimationFrame(resolve));
  }
 };
 const words=form.elements.words;
 const text=REPAIR_WORDS;
 const reject=form.querySelector('[value="not works"]');
 const toast=()=>document.querySelector('[data-send-undo]:has(button)');
 // Item 941: a Delivered repair shows under Delivered.
 show('delivered');
 check(row.getClientRects().length && recordIsOpen(row),'Delivered contains the open Repaired item.');
 check(recordDetails(row).textContent.includes('Open the menu and count all six choices.'),'The panel shows how to try it.');
 check(!reject.disabled,'Not fixed accepts an empty box.');
 for(const action of ['tell','question']){
  const button=form.querySelector('[value="'+action+'"]');
  check(button.disabled,action+' requires words.');
  form.requestSubmit(button);
  check(!requests.length,action+' sends no empty request.');
 }
 words.value=text;words.dispatchEvent(new Event('input'));
 const store=Storage.prototype.setItem;
 Storage.prototype.setItem=function(){throw new Error('Storage unavailable');};
 reject.click();
 Storage.prototype.setItem=store;
 check(!requests.length && form.querySelector('[data-send-status]').textContent.includes('cannot store Not fixed'),
  'A storage failure shows before any request leaves.');
 submit('not works');
 await until(toast,'The Undo toast did not show.');
 check(requests[0].get('words')===EXPECTED_WORDS,'Not fixed sends the verdict with or without words.');
 check(toast().textContent.includes('Sent to sdlc and dwight.'),'The toast names the owner and producer.');
 check(!row.getClientRects().length,'The held repair report is hidden.');
 toast().querySelector('button').click();
 if(undoOutcome!=='undone'){
  await until(()=>!form.dataset.sending && row.getClientRects().length,'An uncertain Undo did not restore the row.');
  const key=Object.keys(sessionStorage).find(name=>name.includes('/list-not-fixed-v1/'));
  const saved=JSON.parse(sessionStorage.getItem(key));
  check(undoPath==='/send-hold/'+saved?.hold+'/undo','Undo uses the original hold.');
  check(saved?.payload.request===requests[0].get('request'),'An uncertain Undo keeps the saved request.');
  check(words.value===text && !reject.disabled,'An uncertain Undo keeps the words and permits retry.');
  check(!form.querySelector('[data-send-status]').textContent.startsWith('Undone.'),'The card reports uncertainty.');
 }else{
  await until(()=>row.getClientRects().length && words===document.activeElement,'Undo did not restore the draft.');
  check(row.dataset.state==='Delivered' && words.value===text && undos===1,'Undo keeps the Repaired state and words.');
  check(!Object.keys(sessionStorage).some(key=>key.includes('/list-not-fixed-v1/')),
   'Undo before acceptance removes the request from storage.');
  submit('works');
  await until(toast,'Works did not show the Undo toast.');
  check(toast().textContent.includes('Saved.') && row.dataset.state==='Delivered',
   'Works offers Undo before it changes the state.');
  toast().querySelector('button').click();
  await until(()=>row.getClientRects().length && words===document.activeElement,'Undo did not restore the repair.');
  check(row.dataset.state==='Delivered' && undos===2,'Undo keeps the repair in Delivered.');
  submit('works');
  await until(toast,'Works did not offer Undo again.');
  toast().getAnimations()[0].finish();
  // Item 941: Works keeps the Delivered item under Delivered, with its saved Delivered time.
  await until(()=>row.dataset.state==='Delivered' && !row.hidden &&
   row.querySelector('[data-list-state-time]')?.textContent==='13:00','Works did not save the Delivered item.');
  show('all');
  check(row.getClientRects().length && row.dataset.state==='Delivered','All shows the Delivered item.');
  check(row.querySelector('[data-list-state-time]').textContent==='13:00','The row shows the Delivered time.');
 }
"""
        for outcome, words in (("undone", "The last choice is missing."), ("missing", "The last choice is missing."),
                               (None, "The last choice is missing."), ("undone", ""), ("undone", "\x1c\t\u2028\u3000")):
            with self.subTest(outcome=outcome, words=words):
                probe = steps.replace("UNDO_OUTCOME", json.dumps(outcome)).replace("REPAIR_WORDS", json.dumps(words))
                self.browser_action_sequence(probe.replace("EXPECTED_WORDS", json.dumps(words.strip())),
                                             add_item=False, reduced_motion=True)

    @unittest.skipUnless(shutil.which("google-chrome"), "Chrome is required for this browser test")
    def test_list_not_fixed_uses_the_configured_request_timeout(self) -> None:
        _ = write_config_fixture(conf.path("review_links"), "page_request_timeout_seconds=4\n")
        _ = self.file_repaired_report("Fix the menu")
        steps = r"""
 const originalFetch=window.fetch,deadlines=new Map();
 const configured=Number(document.querySelector('[data-list]').dataset.requestTimeoutSeconds)*1000;
 AbortSignal.timeout=milliseconds=>{
  const {signal}=new AbortController();
  deadlines.set(signal,milliseconds);
  return signal;
 };
 let heldPost,resultRead,resumedRead,receiptRead,retryPost,holdReads=0;
 const button=form.querySelector('[value="not works"]');
 const until=async(condition,message)=>{
  const end=performance.now()+4000;
  while(!condition()){
   if(performance.now()>end) throw new Error(message);
   await new Promise(resolve=>requestAnimationFrame(resolve));
  }
 };
 window.fetch=async(path,options={})=>{
  const timeout=deadlines.get(options.signal);
  if(String(path).startsWith('/send-hold/')){
   if(++holdReads===1){
    resultRead=timeout;
    return Response.json({reason:'The fixture lost the result.'},{status:503});
   }
   resumedRead=timeout;
   return Response.json({}, {status:404,headers:{'X-Send-Hold-Outcome':'missing'}});
  }
  if(new URL(path,location.href).searchParams.has('not-fixed-request')){
   receiptRead=timeout;
   return Response.json({not_fixed_receipt:{request:requests[0].get('request'),state:'accepted'}});
  }
  if(options.method!=='POST') return originalFetch(path,options);
  requests.push(new URLSearchParams(options.body));
  if(requests.length===1){
   heldPost=timeout;
   const hold=new Headers(options.headers).get('X-Undo-Request');
   return Response.json({hold,seconds:0},{status:202,headers:{'X-Send-Hold':'held'}});
  }
  retryPost=timeout;
  check(!new Headers(options.headers).has('X-Undo-Hold'),'An accepted send retries without Undo.');
  return Response.json({reason:'The fixture did not confirm delivery.'},{status:503});
 };
 form.elements.words.value='The last menu choice still disappears.';
 form.elements.words.dispatchEvent(new Event('input'));
 submit('not works');
 await until(()=>!form.dataset.sending && !button.disabled,'The first send did not finish.');
 button.click();
 await until(()=>requests.length===2 && !form.dataset.sending,'The accepted retry did not finish.');
 check(heldPost===configured,'The held POST uses the configured timeout.');
 const allowsGrace=timeout=>timeout>configured && timeout<=configured+RELEASE_GRACE_MS;
 check(allowsGrace(resultRead),
  'The held result uses the configured timeout plus the remaining Undo grace.');
 check(allowsGrace(resumedRead),
  'The resumed result uses the configured timeout plus the remaining Undo grace.');
 check(receiptRead===configured,'The receipt read uses the configured timeout.');
 check(retryPost===configured,'The accepted retry POST uses the configured timeout.');
"""
        self.browser_action_sequence(steps.replace("RELEASE_GRACE_MS", str(send_hold.RELEASE_GRACE_SECONDS * 1000)),
                                     add_item=False, reduced_motion=True)

    @unittest.skipUnless(shutil.which("google-chrome"), "Chrome is required for this browser test")
    def test_list_not_fixed_recovers_when_the_held_post_response_is_lost(self) -> None:
        _ = write_config_fixture(conf.path("review_links"), "page_request_timeout_seconds=4\nundo_seconds=10\n")
        settings = conf.read("review_links")
        undo_seconds = settings.whole("undo_seconds")
        wait_seconds = settings.whole("page_request_timeout_seconds") + undo_seconds + send_hold.RELEASE_GRACE_SECONDS
        item = self.file_repaired_report("Fix the menu")
        root = self.root / "reviews"
        script = r"""
(async()=>{
 const row=document.querySelector('[data-number="ITEM_NUMBER"]');
 row.querySelector('.list-toggle').click();
 const form=await STUDIO_FORM(row);
 const button=form.querySelector('[value="not works"]'),words=form.elements.words;
 const actualFetch=window.fetch,postedHolds=[];
 let result;
 window.fetch=async(path,options={})=>{
  const response=await actualFetch(path,options);
  if(options.method==='POST' && new URLSearchParams(options.body).get('action')==='not works'){
   if(response.status!==202) throw new Error('The server did not hold the Not fixed POST.');
   const held=await response.json();
   if(!postedHolds.length && held.seconds!==UNDO_SECONDS) throw new Error('The server used the wrong Undo time.');
   postedHolds.push(held.hold);
   throw new TypeError('The fixture lost the held POST response.');
  }
  if(String(path)==='/send-hold/'+postedHolds[0] && response.status===200){
   result=await response.clone().json();
  }
  return response;
 };
 const settled=async()=>{
  const deadline=performance.now()+WAIT_SECONDS*1000;
  while(form.dataset.sending){
   if(performance.now()>deadline) throw new Error('The Not fixed request did not settle.');
   await new Promise(resolve=>requestAnimationFrame(resolve));
  }
 };
 words.value='The last menu choice still disappears.';
 words.dispatchEvent(new Event('input'));
 button.click();
 await settled();
 if(postedHolds.length!==2 || postedHolds[0]!==postedHolds[1] || result)
  throw new Error('Both lost responses must refer to the same hold.');
 button.click();
 await settled();
 const stored=()=>Object.keys(sessionStorage).some(key=>key.includes('/list-not-fixed-v1/'));
 // A pending read during a slow release shows the saved repair, and the page ends the delivery in the background.
 const deadline=performance.now()+WAIT_SECONDS*1000;
 while((!result || stored()) && performance.now()<deadline) await new Promise(resolve=>setTimeout(resolve,50));
 const current=document.querySelector('[data-number="ITEM_NUMBER"]');
 return {posts:postedHolds.length,receipt:result?.not_fixed_receipt?.state,state:current.dataset.state,stored:stored()};
})()
""".replace("STUDIO_FORM", AWAIT_STUDIO_FORM).replace("ITEM_NUMBER", str(item.number)).replace("UNDO_SECONDS", str(undo_seconds))
        script = script.replace("WAIT_SECONDS", str(wait_seconds))
        with (patch.dict(os.environ, {"REVIEW_LINKS_ROOT": str(root)}),
              patch.object(serve, "tailscale_ip", return_value="127.0.0.1"),
              patch.object(serve, "loaded_module_stamps", return_value={}),
              patch.object(list_page, "counts_strip", return_value=""),
              patch.object(list_page, "recover_pending"),
              patch.object(change_page, "send_to_staff", return_value=None) as send,
              started_review_server(("127.0.0.1", 0), root) as server):
            thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True)
            thread.start()
            chrome = self.chrome()
            try:
                chrome.navigate(f"http://127.0.0.1:{server.server_port}{list_page.PAGE_PATH}")
                # The script has three waits of up to wait_seconds; each one fails with its own words first.
                reply = chrome.command("Runtime.evaluate", {"expression": script, "awaitPromise": True,
                                       "returnByValue": True}, chrome.session, timeout=3 * wait_seconds + 5)
                self.assertNotIn("exceptionDetails", reply)
                self.assertEqual(cast(dict[str, object], reply["result"])["value"],
                                 {"posts": 2, "receipt": "delivered", "state": "Working", "stored": False})
            finally:
                chrome.navigate("about:blank")
                server.shutdown()
                thread.join(TEST_HANG_GUARD_SECS)
        self.assertCountEqual([call.args[0] for call in send.call_args_list], (OWNER.id, DWIGHT.id))

    @unittest.skipUnless(shutil.which("google-chrome"), "Chrome is required for this browser test")
    def test_list_not_fixed_undo_times_out_while_reading_the_body(self) -> None:
        _ = self.file_repaired_report("Fix the menu")
        steps = r"""
 const deadlines=new Map(),originalFetch=window.fetch;
 const configured=Number(document.querySelector('[data-list]').dataset.requestTimeoutSeconds)*1000;
 const undoSeconds=30;
 AbortSignal.timeout=milliseconds=>{
  const controller=new AbortController();
  deadlines.set(controller.signal,{controller,milliseconds});
  return controller.signal;
 };
 const words=form.elements.words,button=form.querySelector('[value="not works"]');
 const text='The last menu choice still disappears.';
 let undoSignal,resultSignal,bodyReads=0;
 const until=async(condition,message)=>{
  const deadline=performance.now()+4000;
  while(!condition()){
   if(performance.now()>deadline) throw new Error(message);
   await new Promise(resolve=>requestAnimationFrame(resolve));
  }
 };
 window.fetch=async(path,options={})=>{
  if(String(path).endsWith('/undo')){
   undoSignal=options.signal;
   const response=new Response(new ReadableStream({start(controller){
    controller.enqueue(new TextEncoder().encode('{"outcome":'));
    undoSignal?.addEventListener('abort',()=>controller.error(undoSignal.reason),{once:true});
   }}));
   const read=response.json.bind(response);
   response.json=()=>{bodyReads++;return read();};
   return response;
  }
  if(String(path).startsWith('/send-hold/')){
   resultSignal=options.signal;
   return Response.json({reason:'The hold result is unavailable.'},
    {status:404,headers:{'X-Send-Hold-Outcome':'missing'}});
  }
  if(new URL(path,location.href).searchParams.has('not-fixed-request')){
   const request=requests[0].get('request');
   return Response.json({not_fixed_receipt:{request,state:'absent'}});
  }
  if(options.method!=='POST' || requests.length) return originalFetch(path,options);
  requests.push(new URLSearchParams(options.body));
  const hold=new Headers(options.headers).get('X-Undo-Request');
  return Response.json({hold,seconds:undoSeconds},{status:202,headers:{'X-Send-Hold':'held'}});
 };
 words.value=text;words.dispatchEvent(new Event('input'));
 const initial=submit('not works');
 const undo=()=>document.querySelector('[data-send-undo] button');
 await until(undo,'The Undo toast did not show.');
 undo().click();
 await until(()=>bodyReads===1,'The browser did not read the Undo body.');
 const deadline=deadlines.get(undoSignal);
 if(!deadline) throw new Error('The Undo POST has no request deadline.');
 check(Boolean(form.dataset.sending),'The card waits for the incomplete Undo body.');
 deadline.controller.abort(new DOMException('The fixture timed out.','TimeoutError'));
 await until(()=>!form.dataset.sending && !button.disabled,'The Undo timeout did not release the card.');
 check(!undo() && !resultSignal,'The timeout clears the Undo toast and defers the result read until retry.');
 const key=Object.keys(sessionStorage).find(name=>name.includes('/list-not-fixed-v1/'));
 const saved=JSON.parse(sessionStorage.getItem(key));
 check(saved?.payload.request===initial.id && words.value===text,'The timeout keeps the request and the words.');
 check(form.querySelector('[data-send-status]').textContent.includes('The Undo response timed out.'),
  'The card reports the timeout.');
 button.click();
 await until(()=>requests.length===2,'Retry did not send the original request.');
 const resumed=deadlines.get(resultSignal)?.milliseconds;
 check(resumed>configured+RELEASE_GRACE_MS && resumed<=configured+undoSeconds*1000+RELEASE_GRACE_MS,
  'The resumed result deadline allows the remaining Undo time and grace.');
 check(requests[1].toString()===requests[0].toString(),'Retry uses the original signed payload.');
 finishPost({status:503,reason:'The fixture did not confirm delivery.'});
 await until(()=>!form.dataset.sending,'Retry did not finish.');
"""
        self.browser_action_sequence(steps.replace("RELEASE_GRACE_MS", str(send_hold.RELEASE_GRACE_SECONDS * 1000)),
                                     add_item=False, reduced_motion=True)

    @unittest.skipUnless(shutil.which("google-chrome"), "Chrome is required for this browser test")
    def test_list_not_fixed_keeps_the_draft_until_delivery_is_confirmed(self) -> None:
        repaired = self.file_repaired_report("Improve the menu", kind=list_records.ReportKind.ENHANCEMENT)
        root = self.root / "reviews"
        before = self.render_card_fixture(root, include_counts=False).decode()
        words = "The last choice is missing."
        _ = list_page.submit(root, urlencode(self.fields(repaired, "not works", words=words)))
        saved = list_page.saved_action_state(MORTY.id, "L1", include_detail=True)
        probe = r"""
 const result=SAVED,expected=EXPECTED;
 const until=async(condition,message)=>{
  const limit=performance.now()+4000;
  while(!condition()){
   if(performance.now()>limit) throw new Error(message);
   await new Promise(resolve=>requestAnimationFrame(resolve));
  }
 };
 show('delivered');
 const text='The last choice is missing.', words=form.elements.words;
 words.value=text;words.dispatchEvent(new Event('input'));
 const first=submit('not works');
 const receipt=state=>({not_fixed_receipt:{request:first.id,state}});
 finishPost({...result,...receipt(expected ? 'delivered' : 'accepted')});
 await until(()=>row.dataset.state==='Working' && row.hidden,'The saved item did not leave Delivered.');
 show('working');
 row.querySelector('.list-toggle').click();
 await until(()=>recordDetails(row)?.querySelector('[data-feedback-form]'),'Working did not open the saved card.');
 const detail=recordDetails(row),nextStep=detail.querySelector('.list-field-next_step');
 const nextStepCell=row.querySelector('[data-label="Next step"]');
 check(nextStep?.textContent==='Next stepdwight repairs it again','The card says who repairs it again.');
 check(nextStepCell.textContent==='dwight repairs it again','The row says who repairs it again.');
 check([nextStep,nextStepCell].every(field=>field.querySelector('.staff-name')?.textContent==='dwight'),
  'The next step uses the producer role color.');
 check(detail.querySelector('.list-field-latest_status p')?.textContent==='Not fixed: '+text,
  'The latest status shows the repair feedback.');
 const draft=detail.querySelector('textarea[name=words]').value;
 check(draft===(expected ? '' : text),'The card clears the draft only after confirmed delivery.');
 const retryForm=detail.querySelector('[data-feedback-form]'),retry=retryForm.querySelector('[value="not works"]');
 check(Boolean(retry.getClientRects().length)===!expected,'Only unconfirmed delivery shows Not fixed on the Working card.');
 if(!expected){
  retryForm.requestSubmit(retry);
  await until(()=>requests.length===2,'The test retry did not start.');
  const second=requests.at(-1);
  check(second.get('request')===first.id && second.get('token')===first.token,'The retry uses the signed request that saved the words.');
  check(second.get('words')===text,'The retry sends the original words.');
  finishPost({...CONFIRMED,...receipt('delivered')});
  await until(()=>!recordDetails(row).querySelector('textarea[name=words]')?.value,
   'The confirmed retry did not clear the words.');
  const settled=recordDetails(row).querySelector('[value="not works"]');
  check(!settled?.getClientRects().length,'The confirmed retry hides Not fixed.');
 }
"""
        for case in ({}, {"delivery_pending": True}, {"send_failure": "The owner is unavailable."}):
            with self.subTest(result=case):
                steps = probe.replace("SAVED", json.dumps({**saved, **case}).replace("</", "<\\/"))
                steps = steps.replace("EXPECTED", json.dumps(not case))
                steps = steps.replace("CONFIRMED", json.dumps(saved).replace("</", "<\\/"))
                self.browser_action_sequence(steps, add_item=False, markup=before, reduced_motion=True)

        self.browser_action_sequence(r"""
 const words=form.elements.words,button=form.querySelector('[value="not works"]');
 const edit=value=>{words.value=value;words.dispatchEvent(new Event('input'));};
 const storedKey=()=>Object.keys(sessionStorage).find(key=>key.includes('/list-not-fixed-v1/'));
 for(const [invalid,corrected] of [['The original words.','\u0085The corrected words.\u001c'],
                                  ['\ufeff','\u00a0The final words.\u2029']]){
  edit(invalid);
  const first=submit('not works');
  finishPost({reason:'The server refused these words.',not_fixed_receipt:{request:first.id,state:'refused'}});
  await flush();
  check(!storedKey() && words.value===invalid,'An exact refusal removes the request and keeps the draft.');
  edit(corrected);
  const retry=submit('not works');
  check(retry.id!==first.id,'Corrected words start a new request.');
  check(requests.at(-1).get('words')===corrected.slice(1,-1),'The browser sends words without edge whitespace.');
  finishPost({reason:'The server refused these words.',not_fixed_receipt:{request:retry.id,state:'refused'}});
  await flush();
  check(!storedKey() && !button.disabled,'A refused correction can be edited again.');
 }
""", add_item=False, markup=before, reduced_motion=True)

        for scenario in ("temporary failure", "lost hold result", "tell"):
            with self.subTest(scenario=scenario):
                item = self.file_repaired_report(f"Improve the menu in case {scenario}",
                                                 kind=list_records.ReportKind.ENHANCEMENT)
                self.check_not_fixed_retry_after_reload(root, item, words, scenario=scenario)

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
 const view=document.querySelector('[data-record-inline-view]');
 const detail=()=>view.querySelector('[data-record-inline-detail]');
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
                send.assert_called_once_with(DWIGHT.id, claimed.message, claimed.message_id)
                delivered = change_page.read_question_attempt(path)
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
 await new Promise(resolve=>{window.releaseRedraw=resolve;});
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
                    _ = self.studio_evaluate("""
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

    @unittest.skipUnless(shutil.which("google-chrome"), "Chrome is required for browser checks")
    def test_closed_bug_offers_retry_after_works_words_fail(self) -> None:
        root = self.root / "reviews"
        words = "The menu shows the choice again."
        reason = "The owner is still offline."
        _ = write_config_fixture(conf.path("review_links"), "delivery_tries=1\n")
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
                    if linked:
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
        self.assertEqual(the_list.feedback_requests(saved)[delivery.request].state, "sent")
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
        _ = write_config_fixture(conf.path("review_links"), "delivery_tries=3\ndelivery_pause_seconds=0\n")
        for action in ("park", "unpark", "read", "tell", "remove"):
            for box in ("", " \n "):
                for transport, alert_ok in ((None, True), ("pending", True), ("uncertain", True),
                                            ("offline", True), ("offline", False), ("uncertain", False)):
                    with self.subTest(action=action, box=box, transport=transport, alert_ok=alert_ok):
                        marks = frozenset({list_records.ItemMark.NEEDS_ME}) if action == "read" else list_records.NO_ITEM_MARKS
                        item = self.add("Check the existing notice", marks=marks)
                        item = the_list.update(MORTY.id, item.id, {"producer": DWIGHT.id}, source="morty")
                        if action == "unpark":
                            item = the_list.park(MORTY.id, item.id, NOW + timedelta(days=1), source="morty")
                        words = box + "Keep these words." + box if action == "tell" else box
                        fields = self.fields(item, action, until="delivered" if action == "park" else "", words=words)
                        submission = list_page.submit(root, urlencode(fields))
                        error = (change_page.UnconfirmedSend("uncertain") if transport == "uncertain"
                                 else OSError("offline") if transport == "offline" else None)
                        with (patch.object(change_page, "send_to_staff",
                                           return_value=transport, side_effect=error) as send,
                              patch.object(change_page, "alert_delivery_failures", return_value=alert_ok) as alert):
                            list_page.deliver(submission)
                        count = 3 if error is not None else 1
                        self.assertEqual(send.call_count, count)
                        self.assertEqual(alert.call_count, int(error is not None))
                        saved = list_records.load(MORTY.id, item.id)
                        notice, = the_list.feedback_requests(saved).values()
                        recipient = DWIGHT.id if action in ("read", "tell") else MORTY.id
                        self.assertEqual(notice.recipient_id(MORTY.id), recipient)
                        self.assertTrue(all(attempt.args[0] == recipient for attempt in send.call_args_list))
                        source = list_records.folder(MORTY.id) / f"{item.id}.md"
                        key = change_page.review_delivery_key(source, item.id, fields["request"])
                        self.assertTrue(all(attempt.kwargs["key"] == key for attempt in send.call_args_list))
                        expected = "sent" if error is None else "alerted" if alert_ok else "pending"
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
        _ = write_config_fixture(conf.path("review_links"), "delivery_tries=3\ndelivery_pause_seconds=0\n")
        for words in ("", " \n ", "Check the result."):
            for transport, alert_ok in ((None, True), ("pending", True), ("uncertain", True),
                                        ("offline", True), ("offline", False), ("uncertain", False)):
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
                    error = (change_page.UnconfirmedSend("uncertain") if transport == "uncertain"
                             else OSError("offline") if transport == "offline" else None)
                    with (patch.object(change_page, "send_to_staff",
                                       return_value=transport, side_effect=error) as send,
                          patch.object(change_page, "alert_delivery_failures", return_value=alert_ok) as alert):
                        _ = list_page.deliver_go(root, go_id)
                    recipients = (OWNER.id, MORTY.id)
                    self.assertEqual([attempt.args[0] for attempt in send.call_args_list],
                                     list(recipients) * (1 if error is None else 3))
                    self.assertEqual(alert.call_count, int(error is not None))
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
                        self.assertIn(html.escape(words.splitlines()[0]), log)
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
        with patch.object(change_page, "send_to_staff") as send:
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
