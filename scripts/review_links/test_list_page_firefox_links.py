"""Test List linked pages and replies in Firefox."""
from __future__ import annotations
import io
import json
import os
import re
import shutil
import threading
import time
import unittest
from contextlib import nullcontext, redirect_stdout
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import BinaryIO, cast, override
from unittest.mock import Mock, patch
from urllib.parse import urlencode, urlsplit
from scripts.production import list_records
from scripts.review_links import console_paths
from scripts.agents.remote import local_machine
from scripts.lib.test_hang_guard import TEST_HANG_GUARD_SECS
from scripts.review_links.test_page_question import question_outcome
from scripts.production import change_review, change_routing, delivery_state, investigation, staff, the_list
from scripts.review_links import console, list_page, page_frame, serve, studio_page
from scripts.review_links import change_page, new_item_dialog
from scripts.review_links import review_items, review_page
from scripts.review_links.browser_test_support import UNDO_ACTION_SCRIPT
from scripts.review_links.server_test_support import started_review_server
from scripts.statusline import rebuild_row
from scripts.review_links.list_page_test_support import (
    ListPageFixture, MORTY, OWNER, OTHER, DWIGHT, NOW, REVIEW_CARD_CONFLICT_CHECK, closes_idle_chrome,
    complete_studio_detail, load_tests as load_tests,
)


class ListPageFirefoxTests(ListPageFixture):
    @closes_idle_chrome
    def test_new_item_opens_above_the_review_box_and_its_screenshot_shows_the_box(self) -> None:
        from scripts.review_links.test_page_frame import WINDOW_BROWSERS, WINDOW_PROBE, window_probe_results

        if not WINDOW_BROWSERS:
            self.skipTest("Chrome or Firefox is required for the window rule.")
        source = review_items.ChangeSource(self.root / "changes.md", {"#": "C1"},
            change_routing.ChangeAssignment(change_routing.ShowrunnerOwnChange(OWNER.id, OWNER.name), self.root / "sdlc.md"),
            delivery_state.DeliverySlots(delivery_state.NoDelivery(), delivery_state.NoDelivery()))
        change = review_items.ReviewItem("sdlc/C1", "C1", review_items.ReviewType.CHANGE, OWNER.id, OWNER.id,
            "Check C1", review_items.ReviewState.OPEN, review_items.ReviewTimes(NOW, NOW), (), (), source)
        item = self.add("Check the linked change", number=7)
        _ = the_list.link(MORTY.id, item.id, (change.key,), source="morty")
        with (patch.object(list_page, "read_linked_reviews", return_value=[change]),
              patch.object(list_page, "counts_strip", return_value="")):
            markup = self.render_card_fixture(self.root / "reviews")
        page = page_frame.with_owner(markup, "list", MORTY, staff.StaffSnapshot((MORTY,)), new_item_dialog.render)
        probe = r'''
(async()=>{
 if(nested) return;
 try{
  await painted();
  const dialog=document.querySelector('[data-list-review-dialog]');
  const link=document.querySelector('a[data-list-review-card]');
  link.click();
  await until(()=>dialog.open && dialog.querySelector('iframe'),'the review box');
  await until(()=>dialog.querySelector('iframe').contentDocument?.body?.textContent.includes('Review card fixture'),
   'the loaded review card');
  await painted();
  check(onTop(dialog.querySelector('.list-review-close')),'The action area does not cover the review box Close button.');
  check(dialog.getBoundingClientRect().top>=actionsBottom(),'The review box starts below the action area.');
  check(pressNewItem('over the review box')!==null,'The press reaches New item.');
  const capture=await newItemOver(dialog,'the review box');
  const snapshot=await capturedDocument(capture);
  const review=snapshot.querySelector('[data-list-review-dialog][open][data-capture-modal] iframe[srcdoc]');
  check(capture.place===location.pathname && review?.getAttribute('srcdoc').includes('Review card fixture'),
   'The snapshot includes the open review box and the loaded card.');
  check(!snapshot.querySelector('#review-new-item'),'The snapshot omits New item.');
  await closeNewItem(dialog,'the review box');
  dialog.querySelector('.list-review-close').click();
  await until(()=>!dialog.open,'the review box to close');
  frameElement.style.width='390px';
  const spacer=document.createElement('div');
  spacer.style.height='1000px';
  document.querySelector('.page-top').after(spacer);
  scrollTo({top:800,behavior:'instant'});
  await painted();
  const original=document.querySelector('[data-page-actions] [data-owner-new]');
  check(innerWidth===390 && scrollY>=500 && original.getBoundingClientRect().bottom<0,
   'At 390 px the page scrolls past the original New item button.');
  link.click();
  await until(()=>dialog.open && dialog.hasAttribute('data-fullscreen'),'the phone review box');
  await painted();
  const copy=dialog.querySelector('[data-page-window-actions] [data-owner-new]');
  const box=copy.getBoundingClientRect();
  check(box.top>=0 && box.bottom<=innerHeight && onTop(copy),'The New item copy is clickable on the phone.');
  check(dialog.getBoundingClientRect().top>=box.bottom-1,'The phone review box starts below the New item copy.');
  copy.click();
  await until(()=>newItem().matches(':modal'),'New item to open over the phone review box');
  check(dialog.matches(':modal') && onTop(newItem()),'New item opens above the phone review box.');
 }catch(error){failures.push(String(error));}
 await report();
})();'''
        page = page.replace(b"</body>", b"<script>" + (WINDOW_PROBE + probe).encode() + b"</script></body>", 1)
        card = complete_studio_detail(
            '<!doctype html><html data-theme="dark"><body><p>Review card fixture</p></body></html>').encode()
        # The probe uses the module Chrome and the shared Firefox. Close the idle fixture Chrome first.
        if self._chrome is not None:
            self._chrome.close()
        for browser in WINDOW_BROWSERS:
            with self.subTest(browser=browser):
                self.assertEqual(window_probe_results({studio_page.PAGE_PATH: page, list_page.STUDIO_CARD_PATH: card},
                                                      studio_page.PAGE_PATH, browser), [[]])

    @unittest.skipUnless(shutil.which("firefox"), "Firefox is required for browser checks")
    @closes_idle_chrome
    def test_browser_linked_review_send_blocks_a_second_form(self) -> None:
        from scripts.review_links.test_page_frame import window_probe_results

        root = self.root / "reviews"
        doc = self.root / "sdlc.md"
        listing = self.root / f"{change_review.PREFIX}sdlc.md"
        _ = doc.write_text(f'# Production\n- **Change review:** `{listing}`\n')
        _ = listing.write_text(change_review.BODY.replace("\n## Reviewed",
            f"| C1 | Check the change | {NOW.date().isoformat()} | Read the result. |\n\n## Reviewed"))
        key = "sdlc/C1"
        item = self.add("Check the linked review")
        _ = self.add("Another item", number=2)
        _ = the_list.link(MORTY.id, item.id, (key,), source="morty")
        members = staff.StaffSnapshot((MORTY, replace(OWNER, doc=staff.LiveDoc(local_machine(), doc))))
        with (patch.object(staff, "snapshot", return_value=members),
              patch.object(change_review, "lists_directory", return_value=self.root)):
            snapshot = review_page.build_snapshot(root)
            page = self.render_card_fixture(root, include_counts=False, review_records=snapshot.records)
            card = complete_studio_detail(snapshot.body(key, view=review_page.ReviewBodyView.CARD).decode()).encode()
        probe = br'''<script>
(async()=>{
 const failures=[],check=(ok,text)=>{if(!ok) failures.push(text);};
 const dialog=document.querySelector('[data-list-review-dialog]');
 const row=document.querySelector('[data-list-item][data-number="1"]');
 const other=document.querySelector('[data-list-item][data-number="2"]');
 const link=row.querySelector('a[data-list-review-card]');
 const until=(node,ready)=>new Promise((resolve,reject)=>{
  const observer=new MutationObserver(finish);
  const timer=setTimeout(()=>{observer.disconnect();reject(new Error('The card or toast did not appear.'));},5000);
  function finish(){
   if(ready()){observer.disconnect();clearTimeout(timer);resolve();}
  }
  observer.observe(node,{attributes:true,childList:true,subtree:true});finish();
 });
 try{
  for(const method of ['close','escape']){
   link.click();
   const opened=dialog.querySelector('iframe');
   await new Promise(resolve=>opened.addEventListener('load',resolve,{once:true}));
   const field=opened.contentDocument.querySelector('textarea[name=feedback]');
   if(method==='close'){
    field.value='Keep the review draft.';
    field.dispatchEvent(new opened.contentWindow.Event('input',{bubbles:true}));
    dialog.querySelector('[data-close]').click();
   }else{
    check(field.value==='Keep the review draft.','Close keeps the review draft.');
    dialog.dispatchEvent(new Event('cancel',{cancelable:true}));
   }
   if(dialog.open) throw new Error(method+' did not close the dialog.');
  }
  const search=document.querySelector('#list-search');
  search.value='no matching title';
  search.dispatchEvent(new Event('input',{bubbles:true}));
  await until(document.body,()=>other.hidden);
  check(!row.hidden,'The linked draft keeps the parent item.');
  search.value='';
  search.dispatchEvent(new Event('input',{bubbles:true}));
  await until(document.body,()=>!other.hidden);
  link.click();
  const frame=dialog.querySelector('iframe');
  await new Promise(resolve=>frame.addEventListener('load',resolve,{once:true}));
  const view=frame.contentWindow,card=frame.contentDocument,form=card.querySelector('[data-review-form]');
  check(form.elements.feedback.value==='Keep the review draft.','Escape keeps the review draft.');
  form.elements.feedback.value='';
  form.elements.feedback.dispatchEvent(new view.Event('input',{bubbles:true}));
  const toast=()=>top.document.querySelector('[data-send-undo]');
  const hold='a'.repeat(24);
  view.fetch=async(url)=>{
   if(String(url).endsWith('/confirm')) return view.Response.json({});
   if(url.endsWith('/undo')) return view.Response.json({outcome:'undone'});
   if(url.endsWith('/'+hold)) return view.Response.json({reason:'The test save failed.'},
    {status:400,headers:{'X-Send-Hold-Outcome':'result'}});
   return view.Response.json({hold,seconds:30},{status:202,headers:{'X-Send-Hold':'held'}});
  };
  const words='Keep these words.';
  form.elements.feedback.value=words;
  form.elements.feedback.dispatchEvent(new view.Event('input',{bubbles:true}));
  for(const undo of [true,false]){
   form.requestSubmit(form.querySelector('[value="feedback"]'));
   await until(top.document.body,toast);
   link.click();
   if(dialog.open || dialog.querySelectorAll('iframe').length!==1)
    throw new Error('The pending link must leave the original form closed.');
   if(undo) toast().querySelector('button').click();
   else toast().getAnimations()[0].finish();
   await until(dialog,()=>dialog.open && !frame.hasAttribute('data-saving'));
   check(dialog.querySelector('iframe:not([hidden])')===frame && frame.contentDocument===card,
    'The original form returns.');
   check(form.elements.feedback.value===words,'The original words remain.');
   const message=undo ? 'Undone. Edit and send again.' : 'The test save failed.';
   check(card.querySelector('[data-review-card-notice]').textContent===message,'The form shows the result.');
  }
 }catch(error){failures.push(String(error));}
 await fetch('/results',{method:'POST',body:JSON.stringify(failures)});
})();
</script>'''
        page = page.replace(b"</body>", probe + b"</body>", 1)
        if self._chrome is not None:
            self._chrome.close()
        self.assertEqual(window_probe_results(
            {studio_page.PAGE_PATH: page, list_page.STUDIO_CARD_PATH: card}, studio_page.PAGE_PATH, "firefox"), [[]])

    @unittest.skipUnless(shutil.which("firefox"), "Firefox is required for browser checks")
    def test_linked_response_returns_at_undo_and_hides_again_if_too_late(self) -> None:
        from scripts.review_links.test_page_frame import window_probe_results

        page, card = self.linked_response_documents()
        probe = br'''<script>
(async()=>{
 const failures=[],check=(ok,text)=>{if(!ok) failures.push(text);};
 const dialog=document.querySelector('[data-list-review-dialog]');
 const toast=()=>top.document.querySelector('[data-send-undo]');
 const until=async(ready,label)=>{
  const end=performance.now()+8000;
  while(!ready()){
   if(performance.now()>end) throw new Error(label);
   await new Promise(resolve=>requestAnimationFrame(resolve));
  }
 };
 try{
  document.querySelector('[data-list-review-card]').click();
  const frame=dialog.querySelector('iframe');
  await new Promise(resolve=>frame.addEventListener('load',resolve,{once:true}));
  const view=frame.contentWindow,form=frame.contentDocument.querySelector('[data-review-form]');
  const words='Can I use it on a phone?';
  let releaseHold,replyUndo,finishSend;
  view.fetch=(url,options)=>{
   if(String(url).endsWith('/confirm')) return Promise.resolve(view.Response.json({}));
   if(String(url).endsWith('/undo')) return new Promise(resolve=>{replyUndo=resolve;});
   if(options?.method!=='POST') return new Promise(resolve=>{finishSend=resolve;});
   return new Promise(resolve=>{releaseHold=()=>resolve(view.Response.json({hold:'a'.repeat(24),seconds:30},
    {status:202,headers:{'X-Send-Hold':'held'}}));});
  };
  form.elements.feedback.value=words;
  form.elements.feedback.dispatchEvent(new view.Event('input',{bubbles:true}));
  form.requestSubmit(form.querySelector('[value="question"]'));
  await until(()=>releaseHold,'The follow-up did not request a hold.');
  check(!dialog.open && frame.hidden && !toast(),'The List dialog closes before the hold response.');
  releaseHold();
  await until(()=>toast()?.querySelector('button'),'The Undo toast did not show.');
  check(!dialog.open && frame.hidden && toast().querySelector('span').textContent==='Sent to sdlc.',
   'The List dialog closes when the toast names the owner.');
  toast().querySelector('button').click();
  check(replyUndo && dialog.open && !frame.hidden && frame.hasAttribute('data-saving') &&
   form.getClientRects().length && form.elements.feedback.value===words,'Undo must show the dialog before the reply.');
  if(LATE){
   replyUndo(view.Response.json({outcome:'already sent'},{status:409}));
   await until(()=>finishSend,'The card did not request the result.');
   check(!dialog.open && frame.hidden && toast()?.textContent==='Too late to undo. Checking the result\u2026',
    'A late Undo must hide the dialog and show the reason.');
   finishSend(view.Response.json({answer:'feedback sent',words_saved:true,detail_closed:true},
    {headers:{'X-Send-Hold-Outcome':'result'}}));
   await until(()=>!frame.hasAttribute('data-saving'),'The card stayed busy after the result.');
   return;
  }
  replyUndo(view.Response.json({outcome:'undone'}));
  await until(()=>dialog.open && !frame.hasAttribute('data-saving'),'Undo did not reopen the Response.');
  check(!frame.hidden && form.elements.feedback.value===words,'Undo returns the same Response and words.');
 }catch(error){failures.push(String(error));}
 finally{await fetch('/results',{method:'POST',body:JSON.stringify(failures)});}
})();
</script>'''
        for late in (False, True):
            with self.subTest(late=late):
                script = probe.replace(b"LATE", json.dumps(late).encode())
                markup = page.replace(b"</body>", script + b"</body>", 1)
                self.assertEqual(window_probe_results(
                    {list_page.PAGE_PATH: markup, list_page.STUDIO_CARD_PATH: card}, list_page.PAGE_PATH, "firefox"), [[]])

    @unittest.skipUnless(shutil.which("firefox"), "Firefox is required for browser checks")
    def test_linked_response_closes_after_got_it_with_whitespace(self) -> None:
        from scripts.review_links.test_page_frame import window_probe_results

        page, card = self.linked_response_documents()
        probe = br'''<script>
(async()=>{
 const failures=[],dialog=document.querySelector('[data-list-review-dialog]');
 try{
  document.querySelector('[data-list-review-card]').click();
  const frame=dialog.querySelector('iframe');
  await new Promise(resolve=>frame.addEventListener('load',resolve,{once:true}));
  const view=frame.contentWindow,form=frame.contentDocument.querySelector('[data-review-form]');
  const result=new Promise(resolve=>{
   frame.addEventListener('review-card-saved',()=>resolve('saved'),{once:true});
   frame.addEventListener('review-card-saved-with-draft',()=>resolve('draft'),{once:true});
  });
  view.fetch=()=>Promise.resolve(view.Response.json({answer:'marked read',words_saved:false,detail_closed:true}));
  form.elements.feedback.value=' \n\t\u0085';
  form.requestSubmit(form.querySelector('[value="read"]'));
  if(await result!=='saved' || dialog.open || document.querySelector('[data-unsaved-review-key]'))
   failures.push('Got it closes the List dialog with no unsent words.');
 }catch(error){failures.push(String(error));}
 await fetch('/results',{method:'POST',body:JSON.stringify(failures)});
})();
</script>'''
        page = page.replace(b"</body>", probe + b"</body>", 1)
        self.assertEqual(window_probe_results(
            {list_page.PAGE_PATH: page, list_page.STUDIO_CARD_PATH: card}, list_page.PAGE_PATH, "firefox"), [[]])

    @unittest.skipUnless(shutil.which("firefox"), "Firefox is required for browser checks")
    def test_linked_response_keeps_words_edited_during_a_successful_send(self) -> None:
        self.check_linked_response_with_later_words(readable=True)

    @unittest.skipUnless(shutil.which("firefox"), "Firefox is required for browser checks")
    def test_unreadable_linked_response_result_keeps_the_draft(self) -> None:
        self.check_linked_response_with_later_words(readable=False)

    @unittest.skipUnless(shutil.which("firefox"), "Firefox is required for browser checks")
    def test_list_checks_a_lost_review_reply_after_the_card_closes(self) -> None:
        from scripts.review_links.test_page_frame import window_probe_results

        page, card = self.linked_response_documents()
        probe = b'<script>' + UNDO_ACTION_SCRIPT.encode() + br'''
(async()=>{
 const {realFetch,until}=fixtureUndo(),failures=[],reports=[];
 const dialog=document.querySelector('[data-list-review-dialog]');
 let reachable=false,attempt;
 window.fetch=(url,options)=>{
  if(url!=='/console/review-save-failure') return realFetch(url,options);
  reports.push(new URLSearchParams(options.body));
  return reachable ? Promise.resolve(Response.json({outcome:'saved',words_saved:true})) :
   Promise.reject(new TypeError('Connection lost.'));
 };
 try{
  document.querySelector('[data-list-review-card]').click();
  const frame=dialog.querySelector('iframe');
  await new Promise(resolve=>frame.addEventListener('load',resolve,{once:true}));
  const view=frame.contentWindow,form=frame.contentDocument.querySelector('[data-review-form]');
  const words='Keep the words until the outcome is known.';
  const attempts=[];
  let connected=false;
  view.fetch=async(url,options)=>{
   if(String(url).endsWith('/confirm')) return view.Response.json({});
   const headers=new view.Headers(options?.headers);
   const sent=headers.get('X-Review-Save-Attempt');
   if(!sent || url==='/console/review-save-failure') return window.fetch(url,options);
   attempt ??=sent;
   attempts.push(headers.get('X-Undo-Request'));
   if(!connected) throw new TypeError('Connection lost.');
   if(sent!==attempt) failures.push('The retry changed the attempt ID.');
   return view.Response.json({});
  };
  form.elements.feedback.value=words;
  form.requestSubmit(form.querySelector('[value="read"]'));
  await until(()=>attempts.length,'The first save did not start.');
  const pending=JSON.parse(localStorage.getItem('console-save:'+attempts[0]));
  if(new URLSearchParams(pending?.body).get('feedback')!==words) failures.push('The outbox lost the words.');
  connected=true;
  window.dispatchEvent(new Event('online'));
  view.dispatchEvent(new view.Event('online'));
  await until(()=>attempts.length>1 && !frame.hasAttribute('data-saving') && dialog.open,'The unresolved card did not return.');
  if(attempts.some(id=>id!==attempts[0])) failures.push('The retry changed the hold ID.');
  dialog.querySelector('[data-close]').click();
  const copy=()=>document.querySelector('[data-unsaved-review-key]');
  if(dialog.querySelector('iframe') || copy()?.querySelector('textarea').value!==words)
   throw new Error('Close did not keep the words in the List.');
  reachable=true;
  document.dispatchEvent(new Event('visibilitychange'));
  await until(()=>!copy(),'The List did not clear the saved draft after reconnecting.');
  const report=reports.at(-1);
  if(!report) failures.push('The List did not send an outcome check.');
  else{
   if(report.get('failure_attempt')!==attempt) failures.push('The List changed the attempt ID.');
   if(report.get('feedback')!==words) failures.push('The List changed the words.');
  }
  if(dialog.querySelector('iframe')) failures.push('The List opened a card to check the outcome.');
 }catch(error){failures.push(String(error));}
 await realFetch('/results',{method:'POST',body:JSON.stringify(failures)});
})();
</script>'''
        page = page.replace(b"</body>", probe + b"</body>", 1)
        self.assertEqual(window_probe_results(
            {list_page.PAGE_PATH: page, list_page.STUDIO_CARD_PATH: card}, list_page.PAGE_PATH, "firefox"), [[]])

    @unittest.skipUnless(shutil.which("firefox"), "Firefox is required for browser checks")
    @closes_idle_chrome
    def test_browser_review_links_open_one_card_without_leaving_the_list(self) -> None:
        if self._chrome is not None:
            self._chrome.close()
        root = self.root / "reviews"
        doc = self.root / "sdlc.md"
        listing = self.root / f"{change_review.PREFIX}sdlc.md"
        _ = doc.write_text(f'# Production\n- **Change review:** `{listing}`\n')
        now = datetime.now(UTC)
        title = "Check the complete title of a linked review that opens in the List with its own header and controls"
        instructions = "Open the linked change." + " Read each field before you answer." * 36
        tall_title = [f"Title line {line}" for line in range(1, 13)]
        short_title = "Check the `status` field."
        check_url = "https://example.com/check"
        original = (change_review.BODY.replace("\n## Reviewed",
            f"| C1 | {title} | {now.date().isoformat()} | Open the linked change. |\n"
            + f"| C3 | {'<br>'.join(tall_title)} | {now.date().isoformat()} | Open the card. |\n"
            + f"| C4 | {short_title} | {now.date().isoformat()} | {short_title} |\n"
            + f"| C5 | {check_url} | {now.date().isoformat()} | {check_url} |\n\n## Reviewed")
            + "| C2 | A completed change | works | 2026-11-15 |\n")
        members = staff.StaffSnapshot((MORTY, DWIGHT, replace(OWNER, doc=staff.LiveDoc(local_machine(), doc)), OTHER))
        item = self.add("Check the linked reviews", number=111)
        _ = the_list.link(MORTY.id, item.id, ("sdlc/C1", "sdlc/C2"), source="morty")
        extra = self.add("Check the linked reviews at short heights", number=112)
        _ = the_list.link(MORTY.id, extra.id, ("sdlc/C3", "sdlc/C4", "sdlc/C5"), source="morty")
        waiting = investigation.write_record(OWNER.id, "Check the waiting review", "Check the waiting review",
                                     waiting_why="The owner checks the error.")
        waiting_key = f"investigation/{waiting.owner}/{waiting.id}"
        waiting_item = self.add("Check the linked reviews that are waiting", number=113)
        _ = the_list.link(MORTY.id, waiting_item.id, (waiting_key,), source="morty")
        settings = self.root / "config/review_links.conf"
        overlay_settings = settings.read_text()
        for key, value in (("page_request_timeout_seconds", 7), ("card_fade_out_ms", 180), ("card_fade_in_ms", 260)):
            overlay_settings = re.sub(rf"(?m)^{key}=.*$", f"{key}={value}", overlay_settings)
        _ = settings.write_text(overlay_settings)
        pages = (console.ConsolePage("studio", "Studio", "clapperboard", "The Studio", console.AvailablePage(studio_page.PAGE_PATH)),
                 console.ConsolePage("review", "Review", "inbox", "Review", console.AvailablePage(review_page.PAGE_PATH)))
        shell = console.render(pages, console.UnavailablePage()).decode()
        list_place = studio_page.PAGE_PATH + '#' + urlencode({"show": "working", "item": f"{MORTY.id}/{item.id}"})
        review_place = review_page.PAGE_PATH + '#' + urlencode({"show": "Done", "type": "question", "q": "keep"})
        destination = "/proof" + console_paths.console_place_query("studio", list_place) + "&" + urlencode({"at.review": review_place})
        kept_words = "Keep these words of the old form."
        probe = r'''<script>
const failures=[],check=(ok,text)=>{if(!ok) failures.push(text);};
const params=new URLSearchParams(location.search);
const shot=params.has('shot');
const waitingKey=WAITING_KEY;
const expectedTitle=REVIEW_TITLE,tallTitle=TALL_TITLE;
CONFLICT_CHECK
const advance=async()=>{
 if(!(await fetch('/advance-overlay',{method:'POST'})).ok) throw new Error('The source change could not be updated.');
};
const report=async()=>{await fetch('/results',{method:'POST',body:JSON.stringify(failures)});};
const listFrame=document.querySelector('iframe:not([hidden])');
const direct=!listFrame;
const short=params.has('short') || (direct && innerWidth===500);
const animationFrames=win=>new Promise(resolve=>win.requestAnimationFrame(()=>win.requestAnimationFrame(resolve)));
async function inspect(){
 const doc=listFrame?.contentDocument || document,win=doc.defaultView;
 const dialog=doc.querySelector('[data-list-review-dialog]');
 const row=()=>doc.querySelector('[data-number="111"]');
 const link=(key,item=row())=>[...win.recordDetails(item).querySelectorAll('a[data-list-review-card]')].find(link=>
  new URL(link.href).searchParams.get('body')===key);
 const changed=(node,ready,description)=>new Promise((resolve,reject)=>{
  const observer=new win.MutationObserver(checkReady);
  const timer=setTimeout(()=>{
   observer.disconnect();reject(new Error('Timed out: '+description));
  },8000);
  function checkReady(){
   try{
    if(ready()){clearTimeout(timer);observer.disconnect();resolve();}
   }catch(error){clearTimeout(timer);observer.disconnect();reject(error);}
  }
  observer.observe(node,{attributes:true,childList:true,subtree:true});checkReady();
 });
 const readCard=source=>{
  source.click();
  const frame=dialog.querySelector('iframe:not([hidden])');
  if(!frame) throw new Error('The card frame is missing.');
  return new Promise(resolve=>frame.addEventListener('load',()=>{
   const card=frame.contentDocument;
   check(frame.isConnected && card.URL===frame.src && card.querySelector('.review-box') &&
    getComputedStyle(frame).visibility==='visible','Firefox loads the card at the iframe source.');
   resolve(card);
  },{once:true}));
 };
 async function inspectLater(cardDoc){
  const cardWin=cardDoc.defaultView,box=cardDoc.querySelector('.review-box');
  const foot=box.querySelector('.review-box-footer'),height=foot.getBoundingClientRect().height;
  const later=foot.querySelector('[data-later-toggle]'),menu=foot.querySelector('[data-later-menu]');
  const menuAbove=()=>{
   const bounds=menu.getBoundingClientRect();
   return bounds.top>=box.getBoundingClientRect().top-box.scrollTop &&
    bounds.bottom<=foot.getBoundingClientRect().top;
  };
  later.click();
  await animationFrames(cardWin);
  check(menuAbove() && !menu.hidden,'The Later menu shows above the footer.');
  menu.querySelector('[data-later-choose]').click();
  await animationFrames(cardWin);
  check(menuAbove() && menu.hasAttribute('data-choosing'),'The calendar shows above the footer.');
  check(foot.getBoundingClientRect().height===height,'The calendar keeps the footer height.');
  later.click();
  await animationFrames(cardWin);
 }
 async function checkKeptAction(card){
  const reply=await pressOldReviewForm(card,KEPT_WORDS,advance);
  check(reply.status===200 && reply.kept===true && reply.applied===false && reply.words_saved===true,
   'The server keeps the words of the old form and does not apply Works. '+JSON.stringify(reply));
  const note=()=>win.recordDetails(row()).querySelector('.unapplied-save')?.textContent ?? '';
  await changed(doc.body,()=>note() && !dialog.open && !dialog.querySelector('iframe'),
   'the card closes and the item shows the action that was not applied');
  check(note().includes('Your Works at') && note().includes('was not applied.') && note().includes(reply.reason) &&
   note().includes(KEPT_WORDS),'The item shows the action, the reason and the words. '+note());
  check(doc.querySelector('[data-review-refresh-error]').hidden,'The List shows no error for the kept action.');
  const again=await readCard(link('sdlc/C1')),form=again.querySelector('[data-review-form]');
  check(form?.querySelector('[value="works"]') && !again.querySelector('[data-state="Done"]'),
   'The change stays open for a new action.');
  check(form?.elements.feedback.value==='' && again.querySelector('[data-review-body]').textContent.includes('The source changed again.'),
   'The card shows the current text and no unsent words.');
 }
 check(!dialog.querySelector('iframe'),'List loads no card before a click.');
 for(const cell of doc.querySelectorAll('.record-id')){
  if(cell.closest('tbody').hidden) continue;
  check(win.getComputedStyle(cell).whiteSpace==='nowrap','The ID cell does not wrap.');
 }
 await animationFrames(win);
 const listURL=win.location.href;
 const reviewPlace=()=>new URL(location.href).searchParams.get('at.review');
 let savedReviewPlace=reviewPlace();
 const search=doc.querySelector('#list-search');
 search.value='linked reviews';search.dispatchEvent(new win.Event('input',{bubbles:true}));
 await changed(doc.body,()=>link('sdlc/C1') && link('sdlc/C2'),'the List loads the linked cards');
 const waitingRow=doc.querySelector('[data-number="113"]');
 const waitingSummaryLink=()=>waitingRow.querySelector('[data-label="State"] a[data-list-review-card]');
 await changed(doc.body,waitingSummaryLink,'the List loads the linked Waiting summary');
 const waitingLink=waitingSummaryLink();
 const heading=()=>doc.getElementById(dialog.getAttribute('aria-labelledby')).textContent;
 check(!win.recordIsOpen(waitingRow),'The waiting item starts closed.');
 waitingLink.scrollIntoView({block:'center',behavior:'instant'});
 const waitingCard=await readCard(waitingLink);
 // Back leaves one forward entry. Later overlays must reuse it.
 const historyLength=history.length;
 const waitingTop=waitingRow.getBoundingClientRect().top;
 // A phone shows the card full screen, and the List reflows under it at the full width.
 const reflows=matchMedia('(max-width:680px)').matches;
 check(dialog.open && waitingCard.location.pathname==='/console/studio/card' &&
  waitingCard.querySelector('[data-key="'+waitingKey+'"][data-state="Waiting"]'),
  'The summary opens the linked Waiting card on Studio.');
 check(heading()==='Item 113 · Check the linked reviews that are waiting',
  'The window heading names the item number and title.');
 check(win.recordIsOpen(waitingRow),'The summary opens its item behind the window.');
 check(waitingCard.querySelector('.list-row.open .review-waiting-why').textContent.includes('The owner checks the error.'),
  'The open row shows the Waiting reason.');
 check(win.getComputedStyle(dialog,'::backdrop').backgroundColor==='rgba(255, 255, 255, 0.08)',
  'The light backdrop keeps the list visible.');
 check(!waitingCard.querySelector('[data-review-body] section').getClientRects().length,
  'The body hides the section that repeats the title.');
 const closed=new Promise(resolve=>win.addEventListener('popstate',resolve,{once:true}));
 dialog.querySelector('button').click();
 await closed;
 check(!dialog.open && win.recordIsOpen(waitingRow) && doc.activeElement===waitingLink,
  'Close keeps the item open and focuses its link.');
 const closedTop=waitingRow.getBoundingClientRect().top;
 check(reflows ? closedTop>=0 && closedTop<win.innerHeight : Math.abs(closedTop-waitingTop)<1,
  'Close keeps the item at its scroll position. Expected '+waitingTop+' px, found '+closedTop+' px.');
 const unlinked=waitingLink.cloneNode();
 doc.body.append(unlinked);
 win.addEventListener('click',event=>{
  check(!event.defaultPrevented && !dialog.open,'A review link outside an item keeps its destination.');
  event.preventDefault();
 },{once:true});
 unlinked.click();
 unlinked.remove();
 row().querySelector('.list-toggle').click();
 const doneLink=link('sdlc/C2');
 doneLink.scrollIntoView({block:'nearest',behavior:'instant'});
 const doneScroll=win.scrollY,done=await readCard(doneLink);
 check(dialog.open && done.querySelector('[data-state="Done"]'),'Done opens in the dialog.');
 check(!done.querySelector('[data-review-form]'),'The Done card has no action form.');
 check(!done.querySelector('[data-review-body] section').getClientRects().length,'The empty check section is hidden.');
 check(!done.querySelector('[data-review-index]'),'The dialog loads one card.');
 check(heading()==='Item 111 · Check the linked reviews','Each review ID opens under the same item heading.');
 check(win.recordIsOpen(row()),'The Review dialog leaves the List row expanded.');
 const close=dialog.querySelector('button');
 done.body.tabIndex=-1;done.body.focus();
 done.body.dispatchEvent(new done.defaultView.KeyboardEvent('keydown',{key:'Escape',bubbles:true,cancelable:true}));
 check(!dialog.open && doc.activeElement===doneLink && win.recordIsOpen(row()) && win.scrollY===doneScroll,
  'Escape closes the dialog, keeps the item open at its scroll position, and focuses its link.');
 await readCard(doneLink);
 win.history.back();
 await changed(dialog,()=>!dialog.open,'Back closes the record');
 await animationFrames(win);
 check(doc.activeElement===doneLink && win.recordIsOpen(row()) && win.scrollY===doneScroll,
  'Back returns to the source link at the same scroll position.');
 let readyLink=link('sdlc/C1');
 const ready=await readCard(readyLink);
 await animationFrames(win);
 check(ready.querySelector('[data-review-body]').textContent.includes('Open the linked change.'),'The open card shows the Review body.');
 const form=ready.querySelector('[data-review-form]');
 check(!!form.querySelector('[value="works"]') && !!form.querySelector('[value="feedback"]') &&
  !!form.querySelector('[data-later-toggle]'),'The card shows the Review actions.');
 const head=ready.querySelector('.list-row.open'),body=ready.querySelector('.review-box-scroll');
 const foot=form.closest('footer'),panel=body.querySelector('.review-panel');
 check(head.querySelector('.review-title').textContent===expectedTitle &&
  ready.querySelectorAll('.list-table .list-row').length===1 && panel.closest('[data-record-inline-detail]'),
  'The open item row shows the full title and the inline record.');
 const box=ready.querySelector('.review-box'),frame=ready.defaultView.frameElement;
 if(box.hasAttribute('data-whole-scroll')){
  check(!direct && (short || params.has('cap')),'Only a short window scrolls the whole card.');
  box.scrollTop=box.scrollHeight;
  const bounds=foot.getBoundingClientRect();
  check(box.scrollTop>0 && body.scrollTop===0 && bounds.top>=0 && bounds.bottom<=frame.clientHeight,
   'Scrolling the card brings the entire footer into view.');
  box.scrollTop=0;
 }else{
  const top=head.getBoundingClientRect().top,bottom=foot.getBoundingClientRect().bottom;
  const needsScroll=body.scrollHeight>body.clientHeight;
  body.scrollTop=body.scrollHeight;
  check((body.scrollTop>0)===needsScroll && box.scrollTop===0 && ready.scrollingElement.scrollTop===0,
   'Only the card body scrolls when its content exceeds its height.');
  check(head.getBoundingClientRect().top===top && foot.getBoundingClientRect().bottom===bottom,
   'The header and feedback controls stay fixed.');
  check(bottom<=frame.clientHeight && body.clientHeight>=96,
   'The frame contains the entire footer and at least 96 pixels of the body.');
 }
 await inspectLater(ready);
 check(panel.matches('.list-panel-column') && ready.defaultView.getComputedStyle(panel).display==='block',
  'The record uses the item column at every width.');
 const phone=direct || document.querySelector('.mobile-header').getClientRects().length>0;
 check(phone===(direct || new URLSearchParams(location.search).has('phone')),'The List uses the expected layout.');
 const area=dialog.querySelector('[data-page-window-actions]');
 const clear=area ? Math.max(area.getBoundingClientRect().top,
  ...[...area.children].map(control=>control.getBoundingClientRect().bottom)) : 0;
 if(phone){
  const box=dialog.getBoundingClientRect();
  const top=listFrame?.getBoundingClientRect().top ?? 0;
  check(Math.abs(box.width-innerWidth)<=1 && Math.abs(box.top-clear)<1 && Math.abs(box.bottom-innerHeight)<=1
   && top===0,
   'The phone dialog fills the screen below the action area. '
   +JSON.stringify({width:innerWidth,height:innerHeight,box,top,clear}));
 }else{
  const box=dialog.getBoundingClientRect();
  const frozenBottom=doc.querySelector('.page-top').getBoundingClientRect().bottom;
  const top=Math.max(clear,frozenBottom)+16;
  check(box.width<=1060 && Math.abs(box.left+box.right-win.innerWidth)<=20 && Math.abs(box.top-top)<1,
   'The desktop dialog is centered horizontally and starts 16 pixels below the frozen top. '
   +JSON.stringify({box,top}));
 }
 if(short && !direct){
  close.click();
  const extra=doc.querySelector('[data-number="112"]');
  extra.querySelector('.list-toggle').click();
  await changed(doc.body,()=>link('sdlc/C3',extra) && link('sdlc/C4',extra) && link('sdlc/C5',extra),
   'the short List row loads its linked cards');
  const tall=await readCard(link('sdlc/C3',extra));
  await animationFrames(tall.defaultView);
  const box=tall.querySelector('.review-box'),scroll=tall.querySelector('.review-box-scroll');
  const tallFoot=tall.querySelector('.review-box-footer'),title=box.querySelector('.list-row.open .review-title');
  check(title.textContent===tallTitle && box.scrollHeight>box.clientHeight,
   'The box scrolls with the full 12-line title.');
  box.scrollTop=box.scrollHeight;
  const bounds=tallFoot.getBoundingClientRect(),viewport=box.getBoundingClientRect();
  check(box.scrollTop>0 && scroll.scrollTop===0 && bounds.top>=viewport.top && bounds.bottom<=viewport.bottom,
   'Scrolling the box brings the whole footer into view.');
  close.click();
  const compact=await readCard(link('sdlc/C4',extra));
  await animationFrames(compact.defaultView);
  check(!compact.querySelector('[data-review-body] section').getClientRects().length,
   'The body hides text that matches an inline code title.');
  await inspectLater(compact);
  close.click();
  const repeated=await readCard(link('sdlc/C5',extra));
  const checkLink=repeated.querySelector('[data-review-body] a[href="https://example.com/check"]');
  check(checkLink?.getClientRects().length,'The check link stays visible when it matches the title.');
 }
 if(!short && (direct || params.has('cap'))){
  await checkReviewCardConflict(ready,direct ? 'phone' : 'cap',check,advance);
  await checkKeptAction(ready);
  await report();return;
 }
 if(short){await report();return;}
 if(shot){
  check(win.matchMedia('(prefers-color-scheme:dark)').matches,'The desktop uses dark mode.');
  await report();return;
 }
 if(!phone){
  dialog.dispatchEvent(new win.PointerEvent('pointerdown',{clientX:0,clientY:0,bubbles:true}));
  dialog.dispatchEvent(new win.MouseEvent('click',{clientX:0,clientY:0,bubbles:true}));
  check(!dialog.open && doc.activeElement===readyLink,'A click outside closes the dialog and focuses the link.');
  await readCard(readyLink);
 }
 close.click();
 check(!dialog.open && doc.activeElement===readyLink,'Close returns focus to the link.');
 check(reviewPlace()===savedReviewPlace,'Opening and closing a card keeps the saved Review address.');
 if(!phone){
  await readCard(readyLink);
  document.querySelector('.nav-entry[data-page="review"]').click();
  const reviewFrame=document.querySelector('iframe[data-console-page="review"]');
  await new Promise(resolve=>reviewFrame.addEventListener('load',resolve,{once:true}));
  await animationFrames(window);
  const entries=JSON.parse(reviewFrame.contentDocument.querySelector('[data-review-index]').textContent).r;
  check(entries.every(entry=>entry[0]!==waitingKey && entry[0]!=='sdlc/C2'),
   'The Review index excludes the Waiting investigation and the Done change.');
  check(listFrame.hidden && !dialog.open,'Changing the console page closes an idle card.');
  document.querySelector('.nav-entry[data-page="studio"]').click();
  await animationFrames(win);
  check(win.recordIsOpen(row()),'The List keeps the item open on return.');
  check(!listFrame.hidden && !dialog.open && !dialog.querySelector('iframe'),'Returning to List shows no old card.');
  savedReviewPlace=reviewPlace();
  await changed(doc.body,()=>link('sdlc/C1'),'the refreshed List loads the linked card');
  readyLink=link('sdlc/C1');
  const draft=await readCard(readyLink);
  draft.querySelector('[name=feedback]').value='Keep this draft when I switch tabs.';
  draft.querySelector('[name=feedback]').dispatchEvent(new draft.defaultView.Event('input',{bubbles:true}));
  for(const visibility of ['hidden','visible']){
   Object.defineProperty(doc,'visibilityState',{configurable:true,value:visibility});
   doc.dispatchEvent(new win.Event('visibilitychange'));
   await animationFrames(win);
   check(dialog.open && dialog.querySelector('iframe')?.contentDocument===draft &&
     draft.querySelector('[name=feedback]').value==='Keep this draft when I switch tabs.',
    'A browser tab switch keeps the open card and its draft.');
  }
  delete doc.visibilityState;
  check(win.recordIsOpen(row()) && link('sdlc/C1'),'The visible List keeps the item open and retains its link.');
  document.querySelector('.nav-entry[data-page="review"]').click();
  await animationFrames(window);
  check(listFrame.hidden && dialog.open,'Changing console pages keeps a card that has a draft.');
  const beforeReturn=row(),listBeforeReturn=doc.querySelector('[data-list]'),fetchBeforeReturn=win.fetch.bind(win);
  let releaseLinks,linksStarted;
  const heldLinks=new Promise(resolve=>{releaseLinks=resolve;});
  const readingLinks=new Promise(resolve=>{linksStarted=resolve;});
  win.fetch=async(url,options)=>{
   if(String(url).includes('?linked-reviews=1')){linksStarted();await heldLinks;}
   return fetchBeforeReturn(url,options);
  };
  document.querySelector('.nav-entry[data-page="studio"]').click();
  await readingLinks;
  check(doc.querySelector('[data-list]')!==listBeforeReturn && row()===beforeReturn && win.recordIsOpen(row()),
   'The List refreshes and keeps the open row node while it reads links.');
  check(draft.querySelector('[name=feedback]').value==='Keep this draft when I switch tabs.',
   'The draft is still available on the List.');
  const retainedLink=link('sdlc/C1');
  close.click();
  check(!dialog.open && retainedLink && doc.activeElement===retainedLink,
   'Close focuses the retained link while the List loads its links.');
  releaseLinks();
  await animationFrames(win);
  check(doc.activeElement===link('sdlc/C1'),'Focus stays on the link after loading.');
  win.fetch=fetchBeforeReturn;
  readyLink=link('sdlc/C1');
 }
 const fetchList=win.fetch.bind(win);
 if(!phone){
  const timeout=win.AbortSignal.timeout,deadlines=[];
  win.AbortSignal.timeout=milliseconds=>{deadlines.push(milliseconds);return timeout(milliseconds);};
  const saved=await readCard(link('sdlc/C1')),savedWindow=saved.defaultView,savedFrame=savedWindow.frameElement;
  const savedForm=saved.querySelector('[data-review-form]');
  let finishRead,beginRead;
  const reading=new Promise(resolve=>{beginRead=resolve;});
  const heldRead=new Promise(resolve=>{finishRead=resolve;});
  win.fetch=(url,options)=>{
   if(url===win.location.pathname && options?.signal){
    beginRead();return heldRead;
   }
   return fetchList(url,options);
  };
  savedWindow.fetch=async(url,options)=>String(url).endsWith('/confirm') ? savedWindow.Response.json({}) :
   savedWindow.Response.json({answer:'works',words_saved:Boolean(new URLSearchParams(options.body).get('feedback').trim()),
    detail_unavailable:true});
  savedForm.requestSubmit(savedForm.querySelector('[value=works]'));
  await reading;
  check(!dialog.open && doc.activeElement===link('sdlc/C1'),
   'The card stays closed and returns focus during the List refresh.');
  const notice=doc.querySelector('[data-review-refresh-error]');
  check(!notice.hidden && notice.textContent==='Saved; the item could not refresh.',
   'The List reports the unavailable detail from a confirmed save.');
  const currentSearch=doc.querySelector('#list-search');
  currentSearch.focus();
  check(doc.activeElement===currentSearch,'Search stays available during the List refresh.');
  const pageStatus=doc.querySelector('[data-page-status]');
  const readFailed=changed(pageStatus,()=>pageStatus.dataset.state==='Failed','the held refresh fails');
  finishRead(new win.Response(null,{status:503}));
  await readFailed;
  await changed(dialog,()=>!savedFrame.isConnected,'the saved frame is removed');
  check(!notice.hidden,'A failed refresh keeps the error visible.');
  check(!dialog.open && doc.activeElement===currentSearch,'A failed refresh leaves the card closed and preserves focus.');
  check(deadlines.length>0 && deadlines.every(value=>value===7000),
   'List refresh uses the configured seven-second request timeout.');
  win.AbortSignal.timeout=timeout;
  win.fetch=fetchList;
  readyLink=link('sdlc/C1');
 }
 let releaseList,releaseRefresh,listReads=0,delayRefresh=false;
 const listSave=new Promise(resolve=>{releaseList=resolve;});
 const listRefresh=new Promise(resolve=>{releaseRefresh=resolve;});
 if(!phone){
  win.fetch=async(url,options)=>{
   if(url===win.location.pathname || url===doc.querySelector('[data-list]').dataset.listPath){
    if(options?.method==='POST') return listSave;
    if(delayRefresh){listReads++;await listRefresh;}
   }
   return fetchList(url,options);
  };
  const listWords=win.recordDetails(row()).querySelector('textarea[name="words"]');
  listWords.value='A List action is pending.';listWords.dispatchEvent(new win.Event('input',{bubbles:true}));
  const listForm=listWords.form;
  listForm.querySelector('[value="tell"]').click();
  check(!!listForm.dataset.sending,'The List action starts before the Review save.');
 }
 const card=await readCard(readyLink),cardWin=card.defaultView,sendingFrame=cardWin.frameElement;
 const formInCard=()=>card.querySelector('[data-review-form]');
 const status=()=>card.querySelector('[data-review-card-notice]').textContent;
 const button=outcome=>formInCard().querySelector('[value="'+outcome+'"]');
 const submit=outcome=>formInCard().requestSubmit(button(outcome));
 let reviewPosts=0;
 const fades=[];
 if(!phone){
  for(const realm of [win,cardWin]){
   const animate=realm.Element.prototype.animate;
   realm.Element.prototype.animate=function(keyframes,options){
    if(this.matches('.review-box, [data-list-review-dialog] iframe'))
     fades.push([this.tagName,options.duration]);
    return animate.call(this,keyframes,options);
   };
  }
  const fetchCard=cardWin.fetch.bind(cardWin);
  let undoRequests=0,sendReads=0,releaseUndo;
  const hold='/send-hold/'+'a'.repeat(24);
  cardWin.fetch=async(url,options)=>{
   if(String(url).endsWith('/confirm')) return cardWin.Response.json({});
   if(url===hold+'/undo'){
    undoRequests++;
    return new Promise(resolve=>{releaseUndo=()=>resolve(cardWin.Response.json({outcome:'undone'}));});
   }
   if(url===hold){
    sendReads++;
    return cardWin.Response.json({reason:'The test save failed.'},{status:400,headers:{'X-Send-Hold-Outcome':'result'}});
   }
   if(url===cardWin.location.pathname && options?.method==='POST' && ++reviewPosts<=2){
    return cardWin.Response.json({hold:'a'.repeat(24),seconds:30},{status:202,headers:{'X-Send-Hold':'held'}});
   }
   return fetchCard(url,options);
  };
  const words='Keep these words through the failure and conflict.';
  formInCard().elements.feedback.value=words;
  formInCard().elements.feedback.dispatchEvent(new cardWin.Event('input',{bubbles:true}));
  submit('feedback');
  check(!dialog.open && sendingFrame.isConnected,'Send closes the modal and keeps the card frame.');
  const toast=()=>document.querySelector('[data-send-undo]');
  await changed(document.body,()=>toast()?.querySelector('button'),'the Review Undo toast shows');
  check(!dialog.open && toast().parentElement.parentElement===document.body,'The toast shows on the available page.');
  check(toast().querySelector('span').textContent==='Sent to sdlc.','The toast names the linked card owner.');
  const other=await readCard(link('sdlc/C2'));
  check(dialog.open && other.querySelector('[data-state="Done"]') && sendingFrame.hidden,
   'A second card opens while the send waits.');
  toast().querySelector('button').click();
  const offer=dialog.querySelector('[data-list-card-undo] button');
  check(releaseUndo && offer?.textContent==='Open it' && offer.getClientRects().length && sendingFrame.hidden,
   'Undo offers the first card while the other card remains open.');
  offer?.click();
  check(!sendingFrame.hidden && close.disabled && formInCard().elements.feedback.value===words,
   'Open it shows the draft before the Undo reply.');
  releaseUndo();
  await changed(dialog,()=>dialog.open && !close.disabled,'Undo reopens the card');
  check(undoRequests===1 && sendReads===0 && status()==='Undone. Edit and send again.' &&
   formInCard().elements.feedback.value===words && card.activeElement===formInCard().elements.feedback,
   'Undo restores the card and focuses its draft.');
  submit('feedback');
  check(dialog.open && !other.defaultView.frameElement.hidden,'The second card returns after Send.');
  close.click();
  await changed(document.body,()=>toast()?.querySelector('button'),'the next Review Undo toast shows');
  toast().getAnimations()[0].finish();
  await changed(dialog,()=>dialog.open && !close.disabled,'the refusal reopens the card');
  check(status()==='The test save failed.','The failure remains visible.');
  check(sendReads===1 && formInCard().elements.feedback.value===words,'Failure restores the card and its words.');
  await checkReviewCardConflict(card,'short',check,advance);
  delayRefresh=true;
 }
 const before=row(),listBefore=doc.querySelector('[data-list]');
 const refreshed=new Promise((resolve,reject)=>{
  const notice=card.querySelector('[data-review-card-notice]');
  const saveObserver=new card.defaultView.MutationObserver(()=>{
   if(!notice.hidden && notice.textContent){
    saveObserver.disconnect();observer.disconnect();reject(new Error(notice.textContent));
   }
  });
  const observer=new win.MutationObserver(()=>{
   if(!sendingFrame.isConnected){saveObserver.disconnect();observer.disconnect();resolve();}
  });
  saveObserver.observe(notice,{childList:true});
  observer.observe(doc.body,{childList:true,subtree:true,attributes:true,attributeFilter:['open']});
 });
 submit('works');
 check(!dialog.open,'The verdict closes the dialog at Send.');
 if(!phone){
  await changed(sendingFrame,()=>!sendingFrame.hasAttribute('data-saving'),'the verdict is saved');
  check(status()==='' && !card.querySelector('[data-send-status]'),'The verdict shows no status text.');
  await animationFrames(win);
  check(!dialog.open && listReads===0 && row()===before,'The Review refresh waits for the pending List action.');
  releaseList(new win.Response(JSON.stringify({reason:'The test List action was refused.'}),{status:400}));
  await changed(doc.body,()=>!win.recordDetails(row()).querySelector('textarea[name="words"]').form.dataset.sending,
   'the refused List action ends');
  check(listReads===1 && !dialog.open && button('works').disabled,
   'A refused List action starts one refresh and keeps the saved form disabled.');
  const sentPosts=reviewPosts;
  submit('works');
  check(reviewPosts===sentPosts,'The saving form sends no second POST during the refresh.');
  releaseRefresh();
 }
 await refreshed;
 if(!phone) check(doc.querySelector('[data-review-refresh-error]').hidden,
  'A good refresh clears the previous error.');
 if(!phone) check(JSON.stringify(fades)===JSON.stringify([['ARTICLE',180],['ARTICLE',260]]),
  'Show updates uses the configured card fade durations.');
 check(doc.querySelector('[data-list]')!==listBefore && row()===before &&
  row().querySelector('[data-label="State"]').textContent.includes('Reviews done'),
  'The refresh displays the saved verdict.');
 check(doc.activeElement===link('sdlc/C1'),'The refreshed link receives focus.');
 check(location.pathname==='/proof' && listFrame.contentDocument===doc && history.length===historyLength,
  'Opening, closing, and saving do not navigate.');
 check(reviewPlace()===savedReviewPlace,'The Review filters stay the same.');
 const filters=new URLSearchParams(win.location.hash.slice(1));
 check(new URL(listURL).pathname===win.location.pathname && filters.get('show')==='working' &&
  filters.get('q')==='linked reviews' && doc.querySelector('#list-search').value==='linked reviews' &&
  win.recordIsOpen(row()),'The List keeps the filters, search, and open row.');
 await report();
}
const inspectPage=()=>{void inspect().catch(error=>{failures.push(String(error));void report();});};
if(direct) inspectPage();
else listFrame.addEventListener('load',inspectPage,{once:true});
if(direct || shot){const image=new Image();image.hidden=true;image.src='/complete';document.body.append(image);}
</script>'''.replace('WAITING_KEY', json.dumps(waiting_key)).replace('KEPT_WORDS', json.dumps(kept_words)).replace('CONFLICT_CHECK', REVIEW_CARD_CONFLICT_CHECK).replace(
            'REVIEW_TITLE', json.dumps(title)).replace('TALL_TITLE', json.dumps("\n".join(tall_title)))
        standalone_probe = '<script>' + REVIEW_CARD_CONFLICT_CHECK + r'''
document.addEventListener('DOMContentLoaded',async()=>{
 const pressed=JSON.parse(sessionStorage.getItem('pressed-old-form') ?? 'null'),failures=pressed?.failures ?? [];
 const check=(ok,text)=>{if(!ok) failures.push(text);};
 try{
  const form=document.querySelector('.review-box [data-review-form]');
  if(!form) throw new Error('The checked Review card has no form.');
  if(!pressed){
   const advance=async()=>{
    if(!(await fetch('/advance-overlay',{method:'POST'})).ok) throw new Error('The source change could not be updated.');
   };
   await checkReviewCardConflict(document,'standalone',check,advance);
   // The card loads again after the reply. The next load of this script reads the result.
   sessionStorage.setItem('pressed-old-form','{}');
   const reply=await pressOldReviewForm(document,KEPT_WORDS,advance);
   sessionStorage.setItem('pressed-old-form',JSON.stringify({failures,reply}));
   return;
  }
  const {reply}=pressed,shown=document.querySelector('.review-box').textContent;
  check(reply?.status===200 && reply.kept===true && reply.applied===false && reply.words_saved===true,
   'The server keeps the words of the old form and does not apply Works. '+JSON.stringify(reply));
  check(form.querySelector('[value="works"]') && form.elements.feedback.value==='' && shown.includes('The source changed again.'),
   'The change stays open with its current text and no unsent words.');
  check(shown.includes('Works') && shown.includes('was not applied') && shown.includes(KEPT_WORDS),
   'The card shows the action that was not applied and its words. '+shown);
  check(shown.includes(reply?.reason),'The card shows the reason. '+shown);
 }catch(error){failures.push(String(error));}
 await fetch('/results',{method:'POST',body:JSON.stringify(failures)});
},{once:true});
</script>'''.replace('KEPT_WORDS', json.dumps(kept_words))
        shell = shell.replace('</body>', probe + '</body>')
        proof = os.environ.get("LIST_OVERLAY_SCREENSHOT")
        _ = (self.root / "config/scratch.conf").write_text(
            f"holds_file={self.root / 'holds.json'}\n"
            + "# whole: 1..\ndefault_life_seconds=86400\n# whole: 1..\nrepo_depth=3\n"
            + "# whole: 1..\nsuffix_length=6\nrepo_skip=target node_modules .git\n"
            + "# whole: 1..\nrecord_lock_attempts=3\n# whole: 1..\nremoval_remote_timeout_seconds=30\n")
        for size in ("1440,1000", "1440,620", "1474,600", "600,900", "390,900", "500,800",
                     "standalone", *(("screenshot",) if proof else ())):
            with self.subTest(size=size):
                initial = original
                if size == "1440,620":
                    initial = original.replace("Open the linked change.",
                                               "Open the linked change. " + "Check each recorded result. " * 160)
                elif size in ("1474,600", "600,900", "390,900", "500,800", "screenshot"):
                    initial = original.replace("Open the linked change.", instructions)
                elif size == "standalone":
                    # A linked change opens its List item. Use an unlinked change for the standalone card.
                    initial = original.replace("| C1 |", "| C6 |")
                _ = listing.write_text(initial)
                browser_root = root / size.replace(",", "x")
                results: list[list[str]] = []
                complete = threading.Event()
                build_allowed = threading.Event()
                build_allowed.set()
                build = review_page.ReviewSnapshotCache._build_from_stores  # pyright: ignore[reportPrivateUsage]

                def delayed_build(cache: review_page.ReviewSnapshotCache) -> review_page.ReviewSnapshot:
                    _ = build_allowed.wait(30)
                    return build(cache)

                send = Mock(return_value=change_page.DeliveryConfirmed())
                source_texts = iter(("The source changed while the card was open.", "The source changed again."))

                class Probe(serve.ReviewLinksHandler):
                    @override
                    def send_encoded_response(self, status: int, content: bytes, content_type: str,
                                              headers: dict[str, str], prepared: bytes, *,
                                              cache_gzip: bool = False) -> None:
                        if status == 200 and content_type.startswith("text/html"):
                            if self.path in (studio_page.PAGE_PATH + "?direct=1",
                                             studio_page.PAGE_PATH + "?direct=1&short=1"):
                                content = content.replace(b'</body>', probe.encode() + b'</body>', 1)
                                prepared = b""
                            elif self.path.endswith("&standalone-proof=1"):
                                content = content.replace(b'</body>', standalone_probe.encode() + b'</body>', 1)
                                prepared = b""
                        super().send_encoded_response(status, content, content_type, headers, prepared,
                                                      cache_gzip=cache_gzip)

                    @override
                    def send_head(self) -> BinaryIO | None:
                        path = urlsplit(self.path).path
                        if path == "/proof":
                            self.html_response(200, shell.encode())
                            return None
                        if path == "/complete":
                            _ = complete.wait(25)
                            self.json_response(200, {})
                            return None
                        return super().send_head()

                    @override
                    def do_POST(self) -> None:
                        if self.path == "/advance-overlay":
                            _ = listing.write_text(initial.replace('Open the linked change.', next(source_texts)))
                            self.json_response(200, {})
                            return
                        if self.path == "/results":
                            results.append(cast(list[str], json.loads(self.rfile.read(int(self.headers['Content-Length'])))))
                            self.json_response(200, {})
                            build_allowed.set()
                            complete.set()
                            return
                        if size == "standalone":
                            # The card must show its own save before the next Review build ends.
                            build_allowed.clear()
                        super().do_POST()

                with (patch.dict(os.environ, {"REVIEW_LINKS_ROOT": str(browser_root)}),
                      patch.object(review_page.ReviewSnapshotCache, "_build_from_stores", delayed_build),
                      patch.object(time, "time", return_value=now.timestamp()),
                      patch.object(serve, "ReviewLinksHandler", Probe),
                      patch.object(serve, "loaded_module_stamps", return_value={}),
                      patch.object(serve, "tailscale_ip", return_value="127.0.0.1"),
                      patch.multiple(change_page, recover_pending=Mock(), deliver=Mock(), send_to_staff=send,
                                     feature_review_id=Mock(return_value="")),
                      patch.object(list_page, "recover_pending"), patch.object(change_review, "_commit"),
                      patch.object(change_review, "lists_directory", return_value=self.root),
                      patch.object(staff, "snapshot", return_value=members),
                      patch.object(list_page, "counts_strip", return_value=""),
                      started_review_server(("127.0.0.1", 0), browser_root, initialize_review=True) as server,
                      # News must report the menu of the test shell or the console reloads during the probe.
                      patch.object(server, "console_pages", return_value=pages),
                      patch.object(server, "console_rebuilds", return_value=console.UnavailablePage())):
                    thread = threading.Thread(target=server.serve_forever, daemon=True)
                    thread.start()
                    try:
                        viewport = "1440,1000" if size in ("screenshot", "standalone") else size
                        width, height = map(int, viewport.split(","))
                        route = destination
                        if size == "500,800":
                            old_place = list_page.PAGE_PATH + list_place.removeprefix(studio_page.PAGE_PATH)
                            route = old_place.replace("#", "?direct=1&short=1#", 1)
                        elif size == "1474,600":
                            route += "&short=1"
                        elif size == "390,900":
                            route = list_place.replace("#", "?direct=1#", 1)
                        elif size == "1440,620":
                            route += "&cap=1"
                        elif size == "standalone":
                            route = review_page.card_url("sdlc/C6") + "&standalone-proof=1"
                        elif size == "600,900":
                            route += "&phone=1"
                        url = f"http://127.0.0.1:{server.server_port}" + route
                        if size == "screenshot":
                            assert proof is not None
                            result = self.firefox_view(url + "&shot=1", Path(proof), width, height, complete, dark=True)
                            self.assertEqual(result.returncode, 0, result.stderr)
                        elif size == "390,900":
                            result = self.firefox_view(url, None, width, height, complete, dark=True)
                            self.assertEqual(result.returncode, 0, result.stderr)
                        else:
                            # The desktop case holds the request for links that the published snapshot lacks.
                            with (patch.object(server, "list_review_records", return_value=list_page.LinkedReviewRead.FROM_DISK)
                                  if size == "1440,1000" else nullcontext()):
                                self.settle_studio(server)
                                with (firefox := self.firefox()).page(url, width, height, dark=True):
                                    if not complete.wait(35):
                                        self.fail(firefox.probe_failure("The browser must report the overlay results."))
                    finally:
                        build_allowed.set()
                        complete.set()
                        server.shutdown()
                        thread.join(5)
                self.assertEqual(results, [[]])
                reviewed = {row["#"]: row["Verdict"] for row in change_review.review_snapshot(listing).reviewed}
                if size in ("1440,1000", "600,900"):
                    self.assertIn("works", reviewed["C1"].casefold())
                elif size in ("1440,620", "390,900", "standalone"):
                    self.assertEqual(reviewed.keys(), {"C2"})
                    self.assertEqual(sum(kept_words in str(call) for call in send.call_args_list), 1)

    @unittest.skipUnless(shutil.which("firefox"), "Firefox is required for browser checks")
    def test_browser_list_links_show_the_target_inside_the_console(self) -> None:
        source = self.add("Follow the linked items", number=1)
        for number in range(2, 29):
            _ = self.add(f"Fixture item {number}", number=number)
        closed = self.add("Closed linked item", number=29, owner=OTHER.id)
        _ = the_list.close(MORTY.id, closed.id, "The work is complete.", source="morty")
        _ = self.add("Open blocker", number=30)
        other_producer = self.add("Linked item from another producer", number=31)
        _ = the_list.update(MORTY.id, other_producer.id, {"producer": DWIGHT.id}, source="morty")
        _ = the_list.update(MORTY.id, source.id, {"blocked_by": (
            list_records.ItemDependency(30, "The blocker is complete."),)}, source="morty")
        records = list_page.records(include_closed=True)
        for index, entry in enumerate(records):
            if entry.item.id == source.id:
                dependencies = (*entry.item.blocked_by, list_records.ItemDependency(29, "Check the closed blocker."),
                                list_records.ItemDependency(99, "Check the missing blocker."),
                                list_records.ItemDependency(2, "Check item 2."),
                                list_records.ItemDependency(31, "Check item 31."))
                records[index] = list_page.ListRecord(entry.keeper, replace(
                    entry.item, blocked_by=dependencies, unread_since=NOW))
            elif entry.item.id == "L30":
                records[index] = list_page.ListRecord(entry.keeper, replace(entry.item, unread_since=NOW))
        with patch.object(list_page, "records", return_value=records), patch.object(list_page, "counts_strip", return_value=""):
            listing = self.render_card_fixture(self.root / "reviews")
            closed_rows = list_page.render_closed_rows(self.root / "reviews")
        # The closed case reads no Closed rows, so its link shows the closed notice.
        closed_read_fails = [False]
        listing = listing.replace(b'<head>', b'''<head><script>
window.startedHighlights=new WeakSet();
window.endedHighlights=new WeakSet();
document.addEventListener('animationstart',event=>{
 if(event.animationName==='record-highlight') window.startedHighlights.add(event.target);
},true);
document.addEventListener('animationend',event=>{
 if(event.animationName==='record-highlight') window.endedHighlights.add(event.target);
},true);
</script>''', 1)
        listing = listing.replace(b'data-page-facts ', b'data-page-facts data-read-error="Test read failed" ', 1)
        listing = listing.replace(b'</body>', b'''<script>
addEventListener('message',event=>{
 if(event.source!==parent || event.origin!==location.origin || !event.data.clickListLink) return;
 // The status line grows in the same task as the click, before the frozen top is measured again.
 if(event.data.tallBanner){
  document.querySelector('[data-page-status]').style.minHeight='60px';
  document.documentElement.dataset.topAtClick=String(scrollY);
 }
 if(event.data.pendingWords){
  const search=document.querySelector('#list-search');
  search.value=event.data.pendingWords;search.dispatchEvent(new Event('input'));
 }
 const links=recordDetails(document.querySelector('[data-number="1"]')).querySelectorAll('a');
 findListLink(links,event.data.clickListLink).click();
});
function findListLink(links,number){
 const label='#'+number;
 return [...links].find(link=>link.textContent===label || link.textContent.startsWith(label+' '));
}
</script></body>''')
        page = console.ConsolePage("studio", "Studio", "clapperboard", "The Studio", console.AvailablePage(studio_page.PAGE_PATH))
        shell = console.render((page,), console.UnavailablePage()).decode()
        probe = r'''<script>
const params=new URLSearchParams(location.search),number=params.get('number'),scenario=params.get('case');
const proof=scenario==='proof';
const frame=document.querySelector('iframe');
const frames=win=>new Promise(done=>win.requestAnimationFrame(()=>win.requestAnimationFrame(done)));
const changed=win=>new Promise(done=>win.addEventListener('hashchange',done,{once:true}));
frame.addEventListener('load',async()=>{
 const failures=[];
 const check=(ok,message)=>{if(!ok) failures.push(message);};
 try{
  const doc=frame.contentDocument,win=frame.contentWindow;
  const row=id=>doc.querySelector('[data-number="'+id+'"]');
  await frames(win);
  // A closed target row loads only after the click, so the probe reads the target after it.
  const source=row(1),search=doc.querySelector('#list-search');
  let target=row(number);
  if(scenario==='open'){
   const address=new URL(location.href);
   const place=new URL(address.searchParams.get('at.studio'),location.href);
   check(address.searchParams.get('page')==='studio' && !address.searchParams.has('at.list'),
    'The console replaces the old List place with the Studio place.');
   const filters=new URLSearchParams(place.hash.slice(1));
   check(place.pathname===win.location.pathname && (place.searchParams.get('show') || filters.get('show'))==='working'
    && filters.get('item')===source.dataset.key && win.recordIsOpen(source),
    'The old List bookmark opens the same item and keeps its filters.');
  }
  const chip=(name,value)=>doc.querySelector('[data-filter-row="'+name+'"] [data-filter-value="'+value+'"]');
  const selected=name=>doc.querySelector('[data-filter-row="'+name+'"] [aria-pressed="true"]').dataset.filterValue;
  const filters=()=>[selected('owner'),selected('producer'),search.value];
  const pendingWords=scenario==='pending-words' ? 'item' : '';
  const originalFilters=filters();
  if(pendingWords) originalFilters[2]=pendingWords;
  const link=win.findListLink(win.recordDetails(source).querySelectorAll('a'),number);
  const sourceForm=win.recordDetails(source).querySelector('[data-feedback-form]');
  if(scenario==='closed'){
   sourceForm.elements.words.value='Keep the source draft.';
   sourceForm.elements.words.dispatchEvent(new win.Event('input',{bubbles:true}));
  }
  const expanded=item=>item.querySelector('.list-toggle').getAttribute('aria-expanded')==='true';
  const inView=element=>{
   const rect=element.getBoundingClientRect();
   return rect.top>=0 && rect.bottom<=win.innerHeight;
  };
  const originalShow='working';
  check(!source.hidden && expanded(source) && selected('show')===originalShow,'the source starts open in the selected view');
  check(!!document.querySelector('.sidebar .nav-entry'),'the console navigator is visible');
  link.scrollIntoView({block:'center'});
  if(scenario==='history'){
   const bottom=link.getBoundingClientRect().bottom+win.scrollY;
   win.scrollTo(0,Math.max(120,Math.ceil(bottom-win.innerHeight+16)));
   check(inView(link) && win.scrollY>0,'The source link starts visible at a nonzero scroll position.');
  }
  const unavailableProducer=scenario==='unavailable-producer';
  if(unavailableProducer){
   const saved=new URL(win.location.href),params=new URLSearchParams(saved.hash.slice(1));
   params.set('producer','unavailable');
   saved.hash=String(params);
   win.history.replaceState(win.history.state,'',saved);
   win.history.scrollRestoration='manual';
   win.scrollTo(0,270);
   check(win.scrollY===270,'the previous page can scroll to 270');
  }
  const banner=doc.querySelector('[data-page-status]');
  const originalTop=win.scrollY,beforeJump=win.location.href;
  const original=new URL(beforeJump),params=new URLSearchParams(original.hash.slice(1));
  if(pendingWords){params.set('q',pendingWords);original.hash=String(params);}
  const originalPlace=original.href;
  const debounced=pendingWords ? new Promise(done=>search.addEventListener('filterchange',done,{once:true})) : null;
  const consolePlace=()=>new URL(new URLSearchParams(location.search).get('at.studio'),location.href).href;
  const updated=new Promise(resolve=>{
   const done=()=>{
    clearTimeout(timeout);removeEventListener('message',record);resolve();
   };
   const record=event=>{
    if(event.source===win && event.data==='console-place' && win.location.href!==beforeJump &&
       consolePlace()===win.location.href) done();
   };
   addEventListener('message',record);
   const timeout=setTimeout(done,1500);
  });
  if(scenario==='producer'){
   // Delay the animation past the time when the old timer removed the highlight.
   const style=doc.createElement('style');
   style.textContent='.list-table .list-row[data-record-highlight]{animation-delay:1500ms!important}';
   doc.head.append(style);
  }
  win.postMessage({clickListLink:number,pendingWords,tallBanner:scenario==='banner'},location.origin);await updated;await frames(win);
  const rowExpected=number!=='99' && scenario!=='closed';
  for(let tries=0;tries<100 && rowExpected && !row(number);tries++) await frames(win);
  target=row(number);
  // The follow to a row that arrives late sends the console its new place in a later task.
  for(let tries=0;tries<100 && consolePlace()!==win.location.href;tries++) await frames(win);
  if(debounced){
   await debounced;
   check(!target.hidden && expanded(target) && search.value==='','the target stays open after the pending input settles');
  }
  const pageNotice=doc.querySelector('[data-missing-item]');
  const sourceNotice=()=>win.recordDetails(source).closest('[data-record-inline-view]')?.querySelector('[data-record-link-notice]');
  const missing=()=>sourceNotice() ?? pageNotice;
  const keptSource=()=>expanded(source) && win.recordDetails(source).contains(sourceForm) &&
   sourceForm.elements.words.value==='Keep the source draft.';
  check(doc===frame.contentDocument,'the click stays inside the same console frame');
  check(consolePlace()===win.location.href,'the console recorded '+consolePlace()+' instead of '+win.location.href);
  if(number==='99' || scenario==='closed'){
   const message=number==='29' ? 'Item #29 is closed' : 'Item #99 is not on the List';
   // A closed target shows its notice only after the Closed rows read fails, which can come late under load.
   const shown=()=>{const n=missing();return n && !n.hidden && n.textContent===message && inView(n);};
   for(const end=performance.now()+10000;!shown() && performance.now()<end;) await frames(win);
   const notice=missing();
   check((!target || target.hidden) && pageNotice.hidden && notice===sourceNotice() && !notice.hidden &&
    notice.textContent===message && inView(notice),'The expanded row shows the target notice.');
   if(scenario==='closed') check(keptSource(),'A closed target keeps the source form and draft.');
  }else{
   const title=target.querySelector('.list-row');
   const fallback=['producer','open','pending-words','retired-unread','repeat'].includes(scenario);
   check(selected('show')===(fallback ? 'all' : 'working'),'the view after the click is '+selected('show'));
   check(!target.hidden && expanded(target),'the target is visible and open');
   check(inView(title),'the target row is outside the viewport at '+title.getBoundingClientRect().top);
   const highlightStarted=()=>win.startedHighlights.has(title);
   const highlightEnded=()=>win.endedHighlights.has(title);
   const end=performance.now()+10000;
   while(!highlightStarted() && performance.now()<end) await frames(win);
   check(highlightStarted(),'the target row has a short highlight');
   if(scenario==='producer' && highlightStarted()){
    while(!highlightEnded() && performance.now()<end) await frames(win);
    check(highlightEnded() && !title.hasAttribute('data-record-highlight'),
     'The delayed highlight runs to its end and clears.');
   }
   if(scenario==='banner'){
    const frozen=banner.closest('.page-top'), box=frozen.getBoundingClientRect();
    const top=target.getBoundingClientRect().top;
    check(win.getComputedStyle(frozen).position==='sticky' && Math.abs(box.top)<1 &&
     banner.getBoundingClientRect().height>=60,'the tall status line stays in the frozen top');
    const gap=top-box.bottom;
    check(Math.abs(gap-16)<=1,'The row starts 16 px below the frozen top. Found '+gap+' px.');
   }
  }
  const expected=originalFilters.slice();
  if(['producer','open','pending-words'].includes(scenario)) expected[0]='all';
  if(scenario==='producer') expected[1]='all';
  if(['open','retired-unread'].includes(scenario) || pendingWords) expected[2]='';
  check(filters().every((value,index)=>value===expected[index]),'the jump keeps each matching filter: '+JSON.stringify(filters()));
  if(scenario==='repeat'){
   const jumpPlace=win.location.href,jumpHistoryLength=win.history.length;
   link.click();await frames(win);
   check(win.location.href===jumpPlace && win.history.length===jumpHistoryLength,'a second click stays in the same history entry');
  }
  if(scenario==='history'){
   row(3).querySelector('.list-toggle').click();
   const item=new URLSearchParams(win.location.hash.slice(1)).get('item');
   check(item===row(3).dataset.key && expanded(row(3)) && !expanded(target),
    'Opening row 3 closes the linked row and records row 3 in the address.');
  }
  if(scenario==='closed'){
   const missingPlace=win.location.href;
   const valid=win.findListLink(win.recordDetails(source).querySelectorAll('[data-record-jump]'),2);
   valid.click();
   check(expanded(row(2)) && !expanded(source) && missing().hidden,'A valid link opens its row and clears the notice.');
   const backToMissing=changed(win);
   history.back();await backToMissing;await frames(win);
   check(win.location.href===missingPlace && keptSource() && !expanded(row(2)) &&
    !missing().hidden && missing().textContent==='Item #29 is closed',
    'Back restores the open source and the notice for the closed item.');
  }
  if(!proof){
   const back=changed(win);
   history.back();await back;await frames(win);
   if(unavailableProducer){
    const restored=new URLSearchParams(win.location.hash.slice(1));
    check(!restored.has('producer'),'Back removes the unavailable Producer from the frame address');
    check(win.history.state.recordTable.top===270,'the corrected history state keeps top: 270');
    check(win.scrollY===270,'Back restores scroll to 270, got '+win.scrollY);
   }else{
    check(win.location.href===originalPlace,'Back restores the frame address');
    // The taller status line moves the page before the click, so Back returns to the place at the click.
    const clickTop=scenario==='banner' ? Number(doc.documentElement.dataset.topAtClick) : originalTop;
    check(inView(link) && Math.abs(win.scrollY-clickTop)<=1,'Back restored scroll '+win.scrollY+' instead of '+clickTop);
   }
   check(selected('show')===originalShow && !source.hidden && expanded(source),'Back restores the open source');
   check(filters().every((value,index)=>value===originalFilters[index]),'Back restores the staff chips, search and switch.');
   check(!target || !expanded(target),'Back collapses the target row');
   if(scenario==='history') check(!expanded(row(3)),'Back closes row 3.');
  }
  if(scenario==='closed'){
   const navigated=changed(win);
   win.location.hash=link.hash;
   await navigated;await frames(win);
   const targetKey=new URLSearchParams(link.hash.slice(1)).get('item');
   const hasNotice=()=>sourceNotice()?.textContent==='Item #29 is closed' && !sourceNotice()?.hidden;
   const records=()=>win.history.state?.recordTable;
   check(keptSource() && hasNotice() && records()?.opened[0]===source.dataset.key && records()?.linkedItem===targetKey,
    'A direct link to a closed item shows the notice and keeps the source open.');
   const back=changed(win);history.back();await back;await frames(win);
   check(keptSource() && missing().hidden && records()?.opened[0]===source.dataset.key,
    'Back clears the notice and keeps the source draft.');
   const forward=changed(win);history.forward();await forward;await frames(win);
   check(keptSource() && hasNotice() && records()?.linkedItem===targetKey,
    'Forward restores the source draft and the notice for the closed item.');
  }
  if(scenario==='missing'){
   const missingKey=new URLSearchParams(link.hash.slice(1)).get('item');
   const saved=new URLSearchParams(new URL(originalPlace).hash.slice(1));
   saved.set('key',source.dataset.key);saved.set('item',missingKey);
   const clearSearch=()=>new Promise(done=>{
    search.addEventListener('filterchange',done,{once:true});
    search.value='';search.dispatchEvent(new win.Event('input'));
   });
   const changes=[
    ['Show',()=>chip('show','all').click()],
    ['Owner',()=>chip('owner','all').click()],
    ['Producer',()=>chip('producer','all').click()],
    ['Search',clearSearch],
    ['sort',()=>doc.querySelector('[data-sort]').click()],
   ];
   for(const [label,select] of changes){
    const restored=changed(win);win.location.hash=String(saved);await restored;
    check(!missing().hidden && doc.querySelector('[data-missing-keys]').hidden,'the restored missing item shows one notice');
    await select();
    const after=new URLSearchParams(win.location.hash.slice(1));
    check(missing().hidden && !doc.querySelector('[data-missing-keys]').textContent,label+' clears the missing item notice');
    check(after.get('item')!==missingKey && after.getAll('key').join()===source.dataset.key,label+' omits the missing item from the address');
   }
  }
 }catch(error){failures.push(String(error));}
 await fetch('/list-jump-result',{method:'POST',body:JSON.stringify(failures)});
},{once:true});
</script><img hidden src="/list-jump-ready">'''
        shell = shell.replace('</body>', probe + '</body>')
        results: list[list[str]] = []
        complete = threading.Event()

        class Probe(BaseHTTPRequestHandler):
            def do_GET(self) -> None:
                address = urlsplit(self.path)
                path = address.path
                if path == '/list-jump-ready':
                    _ = complete.wait(35)
                if address.query == list_page.CLOSED_ROWS_QUERY:
                    self.send_response(503 if closed_read_fails[0] else 200)
                    self.end_headers()
                    _ = self.wfile.write(b'' if closed_read_fails[0] else closed_rows)
                    return
                body = listing if path == studio_page.PAGE_PATH else shell.encode() if path == "/console/" else b'{}'
                self.send_response(200)
                self.send_header('Content-Type', 'text/html; charset=utf-8' if body != b'{}' else 'application/json')
                self.end_headers()
                try:
                    _ = self.wfile.write(body)
                except BrokenPipeError:
                    pass

            def do_POST(self) -> None:
                if self.path == '/list-jump-result':
                    results.append(cast(list[str], json.loads(self.rfile.read(int(self.headers['Content-Length'])))))
                    complete.set()
                self.send_response(204)
                self.end_headers()

            @override
            def log_message(self, format: str, *args: object) -> None:
                pass

        with ThreadingHTTPServer(('127.0.0.1', 0), Probe) as server:
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            try:
                proof = os.environ.get("LIST_JUMP_PROOF")
                cases = [(30, "open"), (29, "closed"), (31, "producer"), (99, "missing"), (29, "repeat"),
                         (2, "history"), (2, "banner"), (30, "pending-words"), (30, "unavailable-producer"),
                         (30, "retired-unread")]
                if proof:
                    cases.append((29, "proof"))
                for number, case in cases:
                    with self.subTest(link=case):
                        complete.clear()
                        results.clear()
                        closed_read_fails[0] = case == "closed"
                        filters = {"sort": "#", "item": f"{MORTY.id}/{source.id}"}
                        if case in ("open", "closed", "producer", "missing"):
                            filters.update(owner=OWNER.id, producer=MORTY.id, q="linked item")
                        if case == "retired-unread":
                            # An old place can still hold the retired Unread only value. The jump ignores it;
                            # only the words hide the target.
                            filters.update(unread="1", q="item")
                        place = studio_page.PAGE_PATH + "?show=working#" + urlencode(filters)
                        if case == "open":
                            old_place = list_page.PAGE_PATH + place.removeprefix(studio_page.PAGE_PATH)
                            url = "/console/" + console_paths.console_place_query("list", old_place)
                        else:
                            url = "/console/" + console_paths.console_place_query("studio", place)
                        destination = f'http://127.0.0.1:{server.server_port}{url}&number={number}&case={case}'
                        if case == "proof" and proof:
                            result = self.firefox_view(destination, Path(proof), 1440, 1100, complete, dark=True)
                            self.assertEqual(result.returncode, 0, result.stderr)
                        else:
                            with (firefox := self.firefox()).page(destination, 1440, 1100, dark=True):
                                if not complete.wait(30):
                                    self.fail(firefox.probe_failure("The browser must report the result of the link click."))
                        self.assertEqual(results, [[]])
            finally:
                complete.set()
                server.shutdown()
                thread.join(5)

    @unittest.skipUnless(shutil.which("firefox"), "Firefox is required for browser checks")
    def test_browser_refresh_keeps_a_linked_delivered_item_after_its_answer(self) -> None:
        root = self.root / "reviews"
        source = self.add("Follow the delivered item", number=1)
        target = self.add("Check the delivered item", list_records.ItemState.DELIVERED, number=2)
        _ = the_list.update(MORTY.id, source.id, {
            "blocked_by": (list_records.ItemDependency(2, "The check passes."),)}, source="morty")
        _ = the_list.update(MORTY.id, target.id, {
            "latest_status": "\n\n".join(f"Check {n} passed." for n in range(55))}, source="morty")
        with patch.object(change_page, "send_question", return_value=question_outcome()):
            list_page.deliver(list_page.submit(root, urlencode(self.fields(
                target, "question", words="Which check passed?"))))
        receipts = list_records.folder(MORTY.id) / ".question-reminders"
        receipts.mkdir(exist_ok=True)
        _ = (receipts / f"{target.id}-Q1-producer").write_text(NOW.isoformat())
        with patch.object(list_page, "counts_strip", return_value=""):
            before = self.render_card_fixture(root).decode()
            with (
                patch.object(staff, "caller_identity", return_value=MORTY.current_session),
                redirect_stdout(io.StringIO()),
            ):
                self.assertEqual(the_list.main(["answer", target.id, "--question", "Q1", "--text", "The gate passed."]), 0)
            answered = self.render_card_fixture(root).decode()
        setup = r"""<script>
if(!history.state?.recordTable && !location.hash) history.replaceState(null,'','#show=working');
const snapshot=SNAPSHOT;
window.fetch=async(_url,options)=>{
 if(options?.method==='POST') throw new Error('The answer is below the viewport.');
 return new Response(snapshot);
};
</script>""".replace('SNAPSHOT', json.dumps(answered).replace("<", r"\u003c"))
        probe = """<script>
(async()=>{
 const stateKey='list-link-reload';
 const {stage,failures=[]}=JSON.parse(sessionStorage.getItem(stateKey) ?? '{}');
 const check=(ok,message)=>{if(!ok) failures.push(message);};
 const consoleReload=RELOAD_CONSOLE;
 try{
  const source=document.querySelector('[data-number="1"]');
  const row=()=>document.querySelector('[data-number="2"]');
  const section=()=>document.querySelector('[data-linked-item]');
  const chip=name=>document.getElementById('filter-show-'+name);
  const expanded=item=>recordIsOpen(item);
  const linked=item=>!section().hidden && section().contains(item) && !item.hidden && expanded(item);
  const framePlace=()=>location.pathname+location.search+location.hash;
  const consolePlace=()=>new URL(parent.location.href).searchParams.get('at.studio');
  const reload=async next=>{
   if(consoleReload){
    if(consolePlace()!==framePlace()) await new Promise(resolve=>{
     parent.addEventListener('message',function recorded(event){
      if(event.source!==window || consolePlace()!==framePlace()) return;
      parent.removeEventListener('message',recorded);resolve();
     });
    });
    const savedPlace=new URL(consolePlace(),location.href);
    const reveal=new URLSearchParams(savedPlace.hash.slice(1)).get('reveal');
    check(reveal===(next==='answered' ? '1' : null),'The console address tracks the revealed item.');
   }
   sessionStorage.setItem(stateKey,JSON.stringify({stage:next,failures}));
   (consoleReload ? parent.location : location).reload();
  };
  if(stage==='dismissed'){
   check(section().hidden && !expanded(row()),'The reload keeps the dismissed link closed.');
  }else if(stage==='answered'){
   check(linked(row()) && chip('working').getAttribute('aria-pressed')==='true',
    'The reload keeps the answered item linked under Working.');
   chip('all').click();
   check(section().hidden && !expanded(row()),'Changing the filter dismisses the link after reload.');
   await reload('dismissed');
   return;
  }else{
  source.querySelector('.list-toggle').click();
  recordDetails(source).querySelector('a[data-record-jump]').click();
  const waiting=row();
  check(waiting.querySelector('[data-open-question-note]') && waiting.querySelector('[data-question-late]'),
   'The open table card shows the agent and Late.');
  check(linked(waiting) && chip('answering').dataset.filterCount==='1',
   'The link opens the waiting item outside Working and counts it in Answering.');
  const list=document.querySelector('[data-list]');
  const refreshed=new Promise(resolve=>{
   const observer=new MutationObserver(()=>{
    if(list.isConnected) return;
    observer.disconnect();resolve();
   });
   observer.observe(list.parentElement,{childList:true});
  });
  document.dispatchEvent(new Event('visibilitychange'));
  await refreshed;
  const answered=row();
  check(answered===waiting,'The refresh keeps the open linked row node.');
  check(!answered.querySelector('[data-open-question-note],[data-question-late]'),
   'The open table card clears the agent and Late.');
  check(linked(answered) &&
   recordDetails(answered).querySelector('[data-question="Q1"]')?.textContent.includes('The gate passed.'),
   'The refresh displays the answer and keeps the linked item open.');
  check(chip('working').getAttribute('aria-pressed')==='true' &&
   chip('answered').dataset.filterCount==='1' && chip('answering').dataset.filterCount==='0' &&
   document.querySelector('[data-list-count]').textContent.startsWith('1 of 2'),
   'The item counts in Answered and stays outside the Working results.');
  chip('working').click();
  check(linked(answered),'The selected filter keeps the link open.');
  await reload('answered');
  return;
  }
 }catch(error){failures.push(String(error));}
 await parent.fetch('/results',{method:'POST',body:JSON.stringify(failures)});
})();
</script>"""
        for reload_console in (False, True):
            with self.subTest(reload_console=reload_console):
                self.browser_answer_visibility(before, setup, probe.replace("RELOAD_CONSOLE", json.dumps(reload_console)),
                                               reload_markup=answered, reload_console=reload_console)

    @unittest.skipUnless(shutil.which("firefox"), "Firefox is required for browser checks")
    def test_open_answer_stays_unread_after_refresh(self) -> None:
        root = self.root / "reviews"
        item = self.add("Check the result")
        with (patch.object(change_page, "send_question", return_value=question_outcome()),
              patch.object(staff, "caller_identity", return_value=MORTY.current_session), redirect_stdout(io.StringIO())):
            fields = self.fields(item, "question", words="Which check passed?")
            list_page.deliver(list_page.submit(root, urlencode(fields)))
            self.assertEqual(the_list.main(["answer", item.id, "--question", "Q1", "--text", "The gate passed."]), 0)
        markup = self.render_card_fixture(root, include_counts=False).decode()
        markup = re.sub(r'data-refresh-seconds="[^"]+"', 'data-refresh-seconds="0"', markup, count=1)
        _ = the_list.update(MORTY.id, item.id, {"latest_status": "A newer update from morty."}, source="morty")
        refreshed = self.render_card_fixture(root, include_counts=False).decode()
        setup = r"""<script>
history.replaceState(null,'','#show=answered');
const snapshot=SNAPSHOT,reads=[];
window.fetch=async(_url,options)=>{
 if(options?.method==='POST'){
  reads.push(new URLSearchParams(options.body));
  return new Response(JSON.stringify({unread:'false'}));
 }
 return new Response(snapshot);
};
</script>""".replace('SNAPSHOT', json.dumps(refreshed).replace("<", r"\u003c"))
        probe = r"""<script>
(async()=>{
 const failures=[],check=(ok,message)=>{if(!ok) failures.push(message);};
 try{
  const row=()=>document.querySelector('[data-list-item]');
  const detail=()=>recordDetails(row());
  const original=row();
  original.querySelector('.list-toggle').click();
  const answer=detail().querySelector('[data-question="Q1"] p:last-child');
  answer.scrollIntoView({block:'center',behavior:'instant'});
  const shown=await new Promise(resolve=>{
   const observer=new IntersectionObserver(([entry])=>{observer.disconnect();resolve(entry);});
   observer.observe(answer);
  });
  await new Promise(resolve=>requestAnimationFrame(()=>requestAnimationFrame(resolve)));
  check(shown.isIntersecting && reads.length===0,'Opening a visible answer sends no read.');
  const answers=()=>document.getElementById('filter-show-answered');
  const count=()=>document.querySelector('[data-list-count]').textContent;
  const checkUnread=()=>{
   check(!row().hidden && recordIsOpen(row()) && detail().querySelector('.question-unread') &&
    detail().querySelector('[value="read"]')?.textContent==='Mark read','Answered keeps the open unread answer.');
   check(answers().dataset.filterCount==='1' && count().startsWith('1 of 1 items shown · 0 need you'),
    'The Answered count agrees with the visible row.');
  };
  checkUnread();
  const list=document.querySelector('[data-list]');
  const refreshed=new Promise(resolve=>{
   const observer=new MutationObserver(()=>{
    if(list.isConnected) return;
    observer.disconnect();resolve();
   });
   observer.observe(list.parentElement,{childList:true});
  });
  document.dispatchEvent(new Event('visibilitychange'));
  await refreshed;
  check(row()===original,'The refresh keeps the open row node.');
  checkUnread();
  check(detail().textContent.includes('A newer update from morty.'),
   'The refresh applies the new text and keeps the answer unread.');
  check(reads.length===0,'Refresh sends no read.');
 }catch(error){failures.push(String(error));}
 await parent.fetch('/results',{method:'POST',body:JSON.stringify(failures)});
})();
</script>"""
        self.browser_answer_visibility(markup, setup, probe, viewport_height=1120)

    @unittest.skipUnless(shutil.which("firefox"), "Firefox is required for browser checks")
    def test_browser_ask_saves_and_shows_the_newer_update_and_answer(self) -> None:
        item = self.add("Check the current result")
        _ = self.add("Check the other unread result", owner=OTHER.id)
        root = self.root / "reviews"
        results: list[list[str]] = []
        complete = threading.Event()
        probe = """<!doctype html><meta charset="utf-8">
<style>iframe{width:100%;height:calc(100vh - 24px);border:0}</style>
<iframe></iframe><img hidden src="/complete"><script>
const frame=document.querySelector('iframe'), errors=[];
const check=(ok,message)=>{if(!ok) errors.push(message);};
// Use a new fixture value to load a new page when only the fragment changes.
const open=async(show,key='',fresh='')=>{
 await new Promise(resolve=>{
  frame.onload=resolve;
  frame.src='LIST_PATH?fixture='+show+fresh+'#'+new URLSearchParams({show,...(key ? {item:key} : {})});
 });
 // A page load can show a kept page first. Wait for the current version.
 while(frame.contentDocument.querySelector('[data-studio-old]')) await new Promise(resolve=>setTimeout(resolve,25));
 if(key) await waitForDetail();
};
const row=()=>frame.contentDocument.querySelector('[data-number="1"]');
const recordDetails=item=>frame.contentWindow.recordDetails(item);
const recordIsOpen=item=>frame.contentWindow.recordIsOpen(item);
async function waitForDetail(){
 const end=performance.now()+5000;
 // The current detail replaces an old one.
 while(!recordIsOpen(row()) || !recordDetails(row())?.querySelector('[data-feedback-form]') ||
  recordDetails(row()).querySelector('[data-old-detail]')){
  if(performance.now()>end) throw new Error('The item did not load its feedback form.');
  await new Promise(resolve=>setTimeout(resolve,25));
 }
}
async function openDetail(item){
 if(!recordIsOpen(item)) item.querySelector('.list-toggle').click();
 await waitForDetail();
}
const hasDot=()=>row().dataset.unread==='true';
const act=async (action,words='')=>{
 const win=frame.contentWindow, current=row();
 await openDetail(current);
 const form=recordDetails(current).querySelector('[data-feedback-form]'), input=form.elements.words;
 const fetch=win.fetch.bind(win);
 let post, observer;
 const settled=new Promise(resolve=>{
  observer=new win.MutationObserver(()=>{if(!form.dataset.sending) resolve();});
  observer.observe(form,{attributeFilter:['data-sending']});
 });
 win.fetch=(url,options)=>options?.method==='POST'
  ? (post=fetch(url,options))
  : Promise.resolve(new win.Response('',{status:503}));
 try{
  input.value=words;input.dispatchEvent(new win.Event('input'));
  form.querySelector('[value="'+action+'"]').click();
  if(!post || !(await post).ok) throw new Error('The List POST must succeed.');
  await settled;
  return form.querySelector('[data-send-status]').textContent;
 }finally{observer.disconnect();win.fetch=fetch;}
};
const change=async path=>{
 const response=await fetch(path,{method:'POST'});
 if(!response.ok) throw new Error('Fixture update failed: '+path);
 return response.json();
};
(async()=>{
 try{
  await open('all','','1');
  check(!row().hidden && hasDot(),'the item starts unread');
  check(await act('question','Which check passed?')==='','the first question saves without a status message');
  check(!row().hidden && !hasDot(),'the saved question keeps the row in All and clears the dot');
  await openDetail(row());
  check(recordDetails(row()).querySelector('[data-waiting-questions] time[datetime]'),
   'the save response supplies the asked time for the waiting row');
  const key=row().dataset.key;
  await open('answering');
  check(!row().hidden && !row().querySelector('[data-open-question-note]').hidden,
   'Answering shows the saved question and its note.');
  await open('all',key);
  check(!row().hidden && recordIsOpen(row()) &&
   recordDetails(row()).querySelector('[data-waiting-note]')?.textContent==='morty will answer.' &&
   recordDetails(row()).querySelector('[value="question"]'),'A direct link shows the waiting line with Ask.');
  const waitingQuestion=recordDetails(row()).querySelector('[data-waiting-questions] [data-question="Q1"]');
  check(/(?:EST|EDT)$/.test(waitingQuestion?.querySelector('time[datetime]')?.textContent),
   'the waiting question shows the asked time in the user zone');
  await change('/answer');
  await open('answered','','1');
  await openDetail(row());
  const unreadQuestion=recordDetails(row()).querySelector('.list-panel [data-question="Q1"]');
  check(!row().hidden && hasDot() && unreadQuestion?.textContent.includes('Which check passed?') &&
   unreadQuestion.textContent.includes('The gate passed.') && !row().querySelector('[data-open-question-note]'),
   'Answered shows the answer in the panel and clears the question note.');
  check(unreadQuestion?.querySelectorAll('time[datetime]').length===2 &&
   unreadQuestion.querySelector('.question-unread')?.textContent==='Unread',
   'the unread answer shows both times and the Unread mark');
  check(!recordDetails(row()).querySelector('.list-log').textContent.includes('The gate passed.'),
   'the log has no unread answer');
  check(await act('read')==='','Mark read saves without a status message');
  await open('working',key);
  const detail=recordDetails(row()), log=detail.querySelector('.list-log');
  const readAnswer=detail.querySelector('.list-lead-cards [data-question="Q1"]');
  check(!hasDot() && !readAnswer?.querySelector('.question-unread') &&
   readAnswer?.textContent.includes('Answer from morty') && readAnswer.textContent.includes('The gate passed.') &&
   readAnswer.querySelectorAll('time[datetime]').length===1 &&
   readAnswer.getBoundingClientRect().bottom<=detail.querySelector('.list-field-latest_status').getBoundingClientRect().top,
   'The read answer shows its author, time and words above Latest status.');
  check(log.closest('.list-log-fold').hidden,'The Log starts folded.');
  check(log.querySelector('[data-log-index="Q1-answered"]').textContent.includes('Answer from morty') &&
   log.querySelector('[data-log-index="Q1-asked"]').textContent.includes('Question — nate'),
   'the log shows both parts of the read question with their authors');
  await change('/update');
  await open('working','','1');
  await openDetail(row());
  await change('/newer');
  check(await act('question','Which check is next?')==='',
   'the saved question shows no status message for a newer unread update');
  check(hasDot() && row().hidden &&
   frame.contentDocument.getElementById('filter-show-answering').dataset.filterCount==='1',
   'The unread item moves from Working to Answering after the question saves.');
  const nextQuestion=(current)=>recordDetails(current).querySelector('[data-waiting-questions] [data-question="Q2"]');
  const firstAnswer=(current)=>recordDetails(current).querySelector('[data-log-index="Q1-answered"]');
  await open('all',key);
  check(recordIsOpen(row()) && nextQuestion(row()) && firstAnswer(row())?.textContent.includes('The gate passed.'),
   'a direct link shows both the waiting question and the first answer in the log');
  const {loggedAt}=await change('/second-answer');
  await open('answered');
  const original=row(), doc=frame.contentDocument,win=frame.contentWindow;
  let posts=0;
  const fetchList=win.fetch.bind(win);
  win.fetch=(url,options)=>{
   if(options?.method==='POST') posts++;
   return fetchList(url,options);
  };
  const checkAnswers=message=>{
   const current=row(),currentDoc=frame.contentDocument;
   const detail=recordDetails(current),button=detail.querySelector('[value="read"]');
   check(!current.hidden && hasDot() && detail.querySelector('[data-question="Q2"] .question-unread') &&
    recordIsOpen(current) && button?.getClientRects().length && !button.disabled &&
    currentDoc.getElementById('filter-show-answered').dataset.filterCount==='1' &&
    currentDoc.querySelector('[data-list-count]').textContent==='1 of 2 items shown · 0 need you',message);
  };
  await openDetail(original);
  const panelQuestion=recordDetails(original).querySelector('[data-question="Q2"]');
  const askedAt=Date.parse(panelQuestion.querySelector('time').dateTime);
  const answer=panelQuestion.querySelector('p:last-child');
  answer.scrollIntoView({block:'center',behavior:'instant'});
  await new Promise(resolve=>{
   const observer=new win.IntersectionObserver(([entry])=>{observer.disconnect();resolve(entry.isIntersecting);});
   observer.observe(answer);
  }).then(visible=>check(visible,'The answer appears in the viewport.'));
  checkAnswers('Opening the item keeps it unread in Answered and shows Mark read.');
  doc.dispatchEvent(new win.Event('visibilitychange'));
  await new Promise(resolve=>win.requestAnimationFrame(()=>win.requestAnimationFrame(resolve)));
  check(row()===original,'The open row keeps its DOM during refresh.');
  check(posts===0,'Opening and refreshing the item sends no write.');
  checkAnswers('Refresh keeps the item unread in Answered and shows Mark read.');
  doc.getElementById('filter-show-all').click();
  doc.getElementById('filter-show-answered').click();
  checkAnswers('Changing the Show filter keeps the unread item in Answered.');
  await open('answered',key);
  checkAnswers('Reloading the open item keeps it unread in Answered.');
  check(await act('read')==='','Mark read saves without action status.');
  check(row().hidden && !hasDot() &&
   frame.contentDocument.getElementById('filter-show-answered').dataset.filterCount==='0' &&
   frame.contentDocument.querySelector('[data-list-count]').textContent==='0 of 2 items shown · 0 need you',
   'Mark read removes the item from Answered and updates the counts.');
  await open('working',key);
  check(recordDetails(row()).querySelector('[data-log-index="Q2-answered"]').textContent.includes('The next check passed.'),
   'Mark read keeps the answer in the log.');
  const lead=recordDetails(row()).querySelector('.list-lead-cards');
  check(lead.querySelector('[data-question="Q2"]')?.textContent.includes('The next check passed.') &&
   !recordDetails(row()).querySelector('[data-question="Q1"]'),
   'Only the newest read answer has a card.');
  const asked=recordDetails(row()).querySelector('[data-log-index="Q2-asked"]');
  const answered=recordDetails(row()).querySelector('[data-log-index="Q2-answered"]');
  check(asked?.textContent.includes('Which check is next?') && Date.parse(asked.querySelector('time').dateTime)===askedAt &&
   Date.parse(answered.querySelector('time').dateTime)===Date.parse(loggedAt),
   'The Log shows the question and answer with their recorded times.');
 }catch(error){errors.push(String(error));}
 await fetch('/results',{method:'POST',body:JSON.stringify(errors)});
})();
</script>""".replace('LIST_PATH', studio_page.PAGE_PATH).encode()

        class Probe(serve.ReviewLinksHandler):
            @override
            def send_head(self) -> BinaryIO | None:
                if self.path == '/proof':
                    self.html_response(200, probe)
                elif self.path == '/complete':
                    _ = complete.wait(TEST_HANG_GUARD_SECS)
                    self.json_response(200, {})
                else:
                    return super().send_head()
                return None

            @override
            def do_POST(self) -> None:
                if self.path in ('/update', '/newer'):
                    _ = the_list.update(MORTY.id, item.id, {"latest_status": f"New result from {self.path}."}, source="morty")
                    self.json_response(200, {})
                elif self.path in ('/answer', '/second-answer'):
                    question_id, words = (("Q1", "The gate passed.") if self.path == '/answer'
                                          else ("Q2", "The next check passed."))
                    result = the_list.main(["answer", item.id, "--question", question_id, "--text", words])
                    if result:
                        self.json_response(500, {})
                        return
                    logged_at = next(entry.time for entry in list_records.load(MORTY.id, item.id).log
                                     if entry.what == list_records.QuestionAnswered(question_id))
                    self.json_response(200, {"loggedAt": logged_at.isoformat()})
                elif self.path == '/results':
                    results.append(cast(list[str], json.loads(self.rfile.read(int(self.headers['Content-Length'])))))
                    self.json_response(200, {})
                    complete.set()
                else:
                    super().do_POST()

        with (patch.object(serve, "ReviewLinksHandler", Probe),
              patch.object(review_page.ReviewSnapshotCache, "start"),
              patch.object(serve, "tailscale_ip", return_value="127.0.0.1"),
              patch.object(list_page, "counts_strip", return_value=""),
              patch.object(staff, "caller_identity", return_value=MORTY.current_session),
              patch.object(change_page, "send_question", return_value=question_outcome()),
              started_review_server(("127.0.0.1", 0), root) as server):
            thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True)
            thread.start()
            try:
                browser = self.firefox_view(f'http://127.0.0.1:{server.server_port}/proof',
                                            None, 1440, 900, complete)
                self.assertEqual(browser.returncode, 0, browser.stderr)
                self.assertEqual(results, [[]])
            finally:
                complete.set()
                server.shutdown()
                thread.join()

    def test_browser_needs_me_go_rows_send_go_and_no(self) -> None:
        # List 3193: the Go requests show oldest first above the Needs me rows; Needs me counts them.
        first = self.add("Merge the needsme unit", number=1, marks=frozenset({list_records.ItemMark.NEEDS_ME}))
        second = self.add("Push the test branch", number=2)
        _ = the_list.add_ask(MORTY.id, first.id, kind=list_records.AskKind.GO, target=OWNER.id, what="Merge needsme to main.",
                             why="The merge needs nate's go.", config=False, requester=MORTY.id, source="morty")
        with patch.object(the_list, "now", return_value=the_list.now() + timedelta(minutes=5)):
            _ = the_list.add_ask(MORTY.id, second.id, kind=list_records.AskKind.GO, target=OWNER.id, what="Push the branch.",
                                 why="The safety check refused the push.", config=False, requester=MORTY.id, source="morty")
        root = self.root / "reviews"
        results: list[list[str]] = []
        complete = threading.Event()
        probe = """<!doctype html><meta charset="utf-8">
<style>iframe{width:100%;height:calc(100vh - 24px);border:0}</style>
<iframe></iframe><script>
const frame=document.querySelector('iframe'), errors=[];
const check=(ok,message)=>{if(!ok) errors.push(message);};
const settle=async (done,message)=>{
 for(let tries=0;tries<1200 && !done();tries++) await new Promise(resolve=>setTimeout(resolve,25));
 check(done(),message);
};
(async()=>{
 try{
  await new Promise(resolve=>{
   frame.onload=resolve;
   frame.src='LIST_PATH#'+new URLSearchParams({show:'needs-me'});
  });
  const doc=frame.contentDocument;
  // The page also reads the delivery status from the path of an answer. Only a saved answer counts here.
  const saved=new Set(),nativeFetch=frame.contentWindow.fetch;
  frame.contentWindow.fetch=(url,options)=>{
   const reply=nativeFetch(url,options),answer=String(url).match(/list-go(-no)?$/);
   if(answer && !String(options.body).includes('delivery-mode=status'))
    void reply.then(response=>{if(response.status===200) saved.add(answer[0]);},()=>{});
   return reply;
  };
  const section=doc.querySelector('[data-stops-now]');
  const rows=()=>[...section.querySelectorAll('[data-action^="list-go/"]')].filter(row=>!row.hidden);
  await settle(()=>rows().length===2 && !section.hidden,'Needs me shows two Go rows.');
  check(section.querySelector('[data-stops-count]').textContent==='2','The group heading counts two rows.');
  check(rows()[0].querySelector('h2')?.textContent==='Merge needsme to main.',
   'The oldest request is first: '+rows().map(row=>row.querySelector('h2')?.textContent).join(' | '));
  check(section.compareDocumentPosition(doc.querySelector('.list-table'))&Node.DOCUMENT_POSITION_FOLLOWING,
   'The rows that stop work are above the table.');
  check(!doc.querySelector('[data-waits-heading]').hidden,'The Waits for you heading shows.');
  check(doc.getElementById('filter-show-needs-me').dataset.filterCount==='3','Needs me counts both Go requests and the marked item.');
  const go=rows()[0].querySelector('[data-go-box-form="go"] button');
  const no=rows()[0].querySelector('[data-go-box-form="no"] button');
  check(Math.abs(go.getBoundingClientRect().top-no.getBoundingClientRect().top)<2,'Go and No are on one line.');
  const answered=rows()[0];
  go.click();
  check(answered.hidden,'Go hides the row at once.');
  await settle(()=>rows().length===1 && section.querySelector('[data-stops-count]').textContent==='1',
   'The refresh keeps one request.');
  rows()[0].querySelector('[data-go-box-form="no"] button').click();
  await settle(()=>!rows().length && section.hidden,'The group hides after the last answer.');
  await settle(()=>saved.size===2,'The server saves both answers.');
  await settle(()=>doc.getElementById('filter-show-needs-me').dataset.filterCount==='0',
   'The Go response removes the final Needs me mark.');
 }catch(error){errors.push(String(error));}
 await fetch('/results',{method:'POST',body:JSON.stringify(errors)});
})();
</script>""".replace('LIST_PATH', studio_page.PAGE_PATH).encode()

        class Probe(serve.ReviewLinksHandler):
            @override
            def send_head(self) -> BinaryIO | None:
                if self.path == '/proof':
                    self.html_response(200, probe)
                    return None
                return super().send_head()

            @override
            def do_POST(self) -> None:
                if self.path == '/results':
                    results.append(cast(list[str], json.loads(self.rfile.read(int(self.headers['Content-Length'])))))
                    self.json_response(200, {})
                    complete.set()
                else:
                    super().do_POST()

        with (patch.object(serve, "ReviewLinksHandler", Probe),
              patch.object(rebuild_row, "read", return_value=rebuild_row.RebuildAnswer((), False, needs=())),
              patch.object(review_page.ReviewSnapshotCache, "start"),
              patch.object(serve, "tailscale_ip", return_value="127.0.0.1"),
              patch.object(list_page, "counts_strip", return_value=""),
              patch.object(change_page, "send_to_staff"),
              started_review_server(("127.0.0.1", 0), root) as server):
            thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True)
            thread.start()
            try:
                browser = self.firefox_view(f'http://127.0.0.1:{server.server_port}/proof', None, 1440, 900, complete)
                self.assertEqual(browser.returncode, 0, browser.stderr)
                self.assertEqual(results, [[]])
            finally:
                complete.set()
                server.shutdown()
                thread.join()
        given, refused = list_records.load(MORTY.id, first.id), list_records.load(MORTY.id, second.id)
        self.assertEqual((given.asks[0].state, refused.asks[0].state),
                         (list_records.GoState.GIVEN, list_records.GoState.CLOSED_NO))

if __name__ == '__main__':
    _ = unittest.main()
