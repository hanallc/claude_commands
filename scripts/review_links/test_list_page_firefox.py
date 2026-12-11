"""Test The List page in the shared Firefox."""
from __future__ import annotations
import base64
import io
import json
import os
import re
import shutil
import tempfile
import threading
import time
import unittest
from contextlib import redirect_stdout
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import BinaryIO, cast, override
from unittest.mock import patch
from urllib.parse import urlencode, urlsplit
from scripts.agents.remote import local_machine
from scripts.lib import conf
from scripts.lib.test_hang_guard import TEST_HANG_GUARD_SECS
from scripts.lint.memory_test_support import write_config_fixture
from scripts.review_links.test_page_question import question_outcome
from scripts.production import change_review, change_routing, delivery_state, investigation, repeat_rule, staff, the_list
from scripts.review_links import list_question_delivery
from scripts.review_links import console, list_page, page_frame, serve, studio_page
from scripts.review_links import change_page, image_store, images, new_item_dialog, send_hold
from scripts.review_links import review_items, review_page, search_fold
from scripts.review_links.browser_test_support import UNDO_ACTION_SCRIPT, firefox_probe_results
from scripts.review_links.server_test_support import started_review_server
from scripts.review_links.browser_test_support import newer_script_reload_results
from scripts.review_links.test_record_table import save_notice_failures
from scripts.review_links.test_review_page import CONTROL_SAVE_TIMEOUT, EXPIRE_SAVE
from scripts.review_links.list_page_test_support import (ListPageFixture, MORTY, OWNER, OTHER, DWIGHT, NOW,
                                                         LAYOUT_PROOF_FONT, REVIEW_CARD_CONFLICT_CHECK,
                                                         closes_idle_chrome, complete_studio_detail,
                                                         load_tests as load_tests)


class ListPageFirefoxTests(ListPageFixture):
    @unittest.skipUnless(shutil.which("firefox"), "Firefox is required for browser checks")
    def test_phone_state_box_keeps_marks_and_notes_when_the_state_pill_is_hidden(self) -> None:
        before = self.add("Complete the first item", number=1)
        blocked = self.add("Wait for the first item", number=2, next_check=NOW - timedelta(hours=1))
        _ = the_list.update(MORTY.id, blocked.id, {
            "marks": frozenset({the_list.ItemMark.BLOCKED, the_list.ItemMark.NEEDS_ME}),
            "blocked_by": (the_list.ItemDependency(before.number, the_list.AFTER_CONDITION),),
            "needs_me_sentence": "Confirm the result.",
        }, source="morty")
        _ = self.add("Pause the new item", the_list.ItemState.NEW, number=3,
                     marks=frozenset({the_list.ItemMark.PAUSED}))
        markup = self.render_card_fixture(self.root / "reviews", include_counts=False).decode()
        probe = r'''<script>
(async()=>{
 const failures=[],check=(ok,message)=>{if(!ok) failures.push(message);};
 try{
  const row=number=>document.querySelector('[data-number="'+number+'"]');
  const cell=item=>item.querySelector('.list-row [data-label="State"]');
  const pills=item=>Array.from(cell(item).querySelectorAll('.list-state'),pill=>pill.textContent).join(',');
  const shows=(box,selector,text)=>{
   const note=box.querySelector(selector);
   return note?.getClientRects().length>0 && note.textContent.includes(text);
  };
  const blocked=row(2),paused=row(3),box=cell(blocked);
  check(innerWidth<=960 && getComputedStyle(box.closest('tr')).display!=='table-row','The phone layout is active.');
  check(pills(blocked)==='Needs me,Blocked' && blocked.dataset.state==='Working',
   'The Blocked row keeps both marks and omits Working from the DOM.');
  check(pills(paused)==='Paused' && paused.dataset.state==='New',
   'The Paused row omits New from the DOM.');
  blocked.querySelector('.list-toggle').click();
  check(recordIsOpen(blocked) && pills(blocked)==='Needs me,Blocked',
   'The open item shows the same marks in its State box.');
  check(shows(box,'[data-list-waits]','Waits for item 1') && shows(box,'[data-list-check]','Check overdue') &&
   shows(box,'[data-state-note="Needs me"]','Confirm the result.'),'The three notes stay visible.');
 }catch(error){failures.push(String(error));}
 await fetch('/results',{method:'POST',body:JSON.stringify(failures)});
})();
</script>'''
        self.browser_answer_visibility(markup, "", probe, viewport_width=390)

    @unittest.skipUnless(shutil.which("firefox"), "Firefox is required for browser checks")
    def test_list_owner_button_is_the_only_title_action_at_320_pixels(self) -> None:
        owner = replace(MORTY, name="cargo-liner")
        markup = page_frame.with_owner(self.render_card_fixture(self.root / "reviews", include_counts=False),
                                       "list", owner, staff.StaffSnapshot((owner,)), new_item_dialog.render)
        setup = LAYOUT_PROOF_FONT + f"<script>Date.now=()=>{int(NOW.timestamp() * 1000)};</script>"
        probe = """<script>
(async()=>{
 const failures=[];
 try{
  await document.fonts.ready;
  await new Promise(resolve=>requestAnimationFrame(()=>requestAnimationFrame(resolve)));
  const title=document.querySelector('.page-heading h1'), button=document.querySelector('[data-owner-new]');
  if(title.parentElement.querySelector('button') ||
     document.querySelector('[data-page-actions]').querySelectorAll('button').length!==1 ||
     button.getAttribute('aria-label')!=='New item for cargo-liner'){
   failures.push('The page owner button is the only action beside the title.');
  }
 }catch(error){failures.push(String(error));}
 await fetch('/results',{method:'POST',body:JSON.stringify(failures)});
})();
</script>"""
        for in_console in (False, True):
            with self.subTest(in_console=in_console):
                self.browser_answer_visibility(markup.decode(), setup, probe, reload_console=in_console,
                                               viewport_width=320)

    @unittest.skipUnless(shutil.which("firefox"), "Firefox is required for browser checks")
    def test_an_open_page_reloads_for_a_newer_script_after_a_visible_edit_or_save_ends(self) -> None:
        # The probe types "typed words", so every title matches it as a search.
        for number in range(30):
            _ = self.add(f"Check typed words {number}")
        markup = self.render_card_fixture(self.root / "reviews", include_counts=False).decode()
        self.assertEqual(markup.count(f'data-script-version="{list_page.SCRIPT_VERSION}"'), 1)
        newer = "(url,options)=>options?.cache==='no-store' ? Promise.resolve({ok:true,text:async()=>NEWER_PAGE}) : undefined"
        newer = newer.replace("NEWER_PAGE", json.dumps(markup.replace(list_page.SCRIPT_VERSION, "newer-script"))
                              .replace("</", "<\\/"))
        row = "[...document.querySelectorAll('[data-list-item]')][20]"
        toggle = (f"{row}.querySelector('.list-toggle').click();"
                  + "await new Promise(resolve=>setTimeout(resolve,500));")
        place = toggle + f"scrollTo({{top:{row}.getBoundingClientRect().top+scrollY-40,behavior:'instant'}});"
        words = f"recordDetails({row}).querySelector('textarea[name=words]')"
        opened = f"recordIsOpen({row})"
        with self.subTest(hold="the words of an open item"):
            self.assertEqual(newer_script_reload_results(
                markup, newer=newer, place=place, placed=opened, start=f"type({words},'typed words');",
                end=f"type({words},'');"), [[]])
        with self.subTest(hold="none, for the words of a closed item"):
            self.assertEqual(newer_script_reload_results(
                markup, newer=newer, place=place, holds=False,
                start=f"type({words},'typed words');" + toggle + f"check(!{opened},'the item closes with its words');"),
                [[]])
        with self.subTest(hold="search words while the field has focus"):
            # The address keeps the search words only after a short wait, so the field holds while it has focus.
            # A headless frame never has focus, so the probe gives it focus as a user's typing does.
            search = ("(field=>{document.hasFocus=()=>true;field.focus({preventScroll:true});type(field,'typed words');})"
                      + "(document.querySelector('#list-search'));")
            self.assertEqual(newer_script_reload_results(
                markup, newer=newer, place=place, placed=opened, start=search, end="document.hasFocus=()=>false;"),
                [[]])
        with self.subTest(hold="an open Park picker"):
            picker = f"recordDetails({row}).querySelector('[data-later-toggle]')"
            self.assertEqual(newer_script_reload_results(
                markup, newer=newer, place=place, placed=opened,
                start=f"{picker}.click();check(dateTimePickerOpen(document),'the picker opens');",
                end=f"{picker}.click();check(!dateTimePickerOpen(document),'the picker closes');"), [[]])
        with self.subTest(hold="a Mark read save that never answers"):
            # The save has no visible edit, so only the save holds the reload.
            short = markup.replace('data-request-timeout-seconds="15"', 'data-request-timeout-seconds="5"', 1)
            self.assertNotEqual(short, markup)
            save = (f"const form=recordDetails({row}).querySelector('[data-feedback-form]');"
                    + "form.requestSubmit(form.querySelector('[value=\"read\"]'));")
            self.assertEqual(newer_script_reload_results(
                short, newer=newer, place=place, placed=opened, start=CONTROL_SAVE_TIMEOUT+save,
                saves=True, end=EXPIRE_SAVE), [[]])

    @unittest.skipUnless(shutil.which("firefox"), "Firefox is required to check the frozen Studio filters.")
    def test_browser_studio_freezes_the_picture_tabs_the_filter_box_and_the_count(self) -> None:
        for number in range(1, 25):
            _ = self.add(f"Check Studio item {number}", number=number)
        markup = self.render_card_fixture(self.root / "reviews", include_counts=False)
        page = page_frame.with_owner(markup, "studio", MORTY, staff.StaffSnapshot((MORTY,)), new_item_dialog.render)
        probe = b'''<script>
(async()=>{
 const failures=[],check=(ok,message)=>{if(!ok) failures.push(message);};
 const paint=()=>new Promise(resolve=>requestAnimationFrame(()=>requestAnimationFrame(resolve)));
 const find=selector=>document.querySelector(selector);
 const box=element=>element.getBoundingClientRect();
 const hit=element=>{
  const {left,top,width,height}=box(element);
  return element.contains(document.elementFromPoint(left+width/2,top+height/2));
 };
 try{
  frameElement.style.height='800px';
  const top=find('.page-top'), title=find('.page-heading');
  const heading=find('.list-table thead'), row=find('[data-number="20"] .list-row');
  const tabs=[...top.querySelectorAll('.studio-tabs button')];
  const band=find('.list-top-bands'),filters=find('[data-record-filters]');
  const search=find('#list-search'),count=find('[data-list-count]');
  const scrolling=['#list-owner-type','#filter-show-all'].map(find);
  check(tabs.length>0 && filters.nextElementSibling===band && top.contains(search) && top.contains(count) &&
   scrolling.every(control=>!top.contains(control)),
   'The frozen top holds the picture tabs, the filter box and the count. The other filters scroll.');
  for(const width of [1440,390]){
   frameElement.style.width=width+'px';
   scrollTo({top:0,behavior:'instant'});
   await paint();
   check(hit(search),width+' px: Search accepts pointer input.');
   const first=box(row).top,headerStart=box(heading).top;
   const searchStart=box(search).top,searchBesideTabs=searchStart-box(tabs[0]).top;
   for(const scroll of [700,980]){
    scrollTo({top:scroll,behavior:'instant'});
    await paint();
    check(innerWidth===width && scrollY===scroll && Math.abs(box(row).top-first+scroll)<1,
     width+' px: the table rows scroll under the frame.');
    check(Math.abs(box(heading).top-headerStart+scroll)<1 && scrolling.every(control=>box(control).bottom<0),
     width+' px: the other filters and the table header scroll with the rows.');
    check(width===1440 ? tabs.every(hit) && hit(search) && Math.abs(box(search).top-box(tabs[0]).top-searchBesideTabs)<1 &&
     box(count).top>=box(search).bottom && box(count).bottom<=box(top).bottom :
     tabs.every(tab=>box(tab).bottom<0) && Math.abs(box(search).top-searchStart+scroll)<1 && hit(title),
     width+' px: the desktop keeps the picture tabs, the filter box and the count in view. The phone keeps only the title.');
   }
   row.scrollIntoView({block:'start',behavior:'instant'});
   await paint();
   check(box(row).top>=box(width===1440 ? top : title).bottom-1 && hit(row.querySelector('.list-toggle')),
    width+' px: scrolling a row into view clears the frozen top.');
  }
 }catch(error){failures.push(String(error));}
 await fetch('/results',{method:'POST',body:JSON.stringify(failures)});
})();
</script>'''
        self.assertEqual(firefox_probe_results(page.replace(b'</body>', probe + b'</body>')), [[]])

    @unittest.skipUnless(shutil.which("firefox"), "Firefox is required to check the short Studio layout.")
    def test_browser_short_studio_keeps_rows_and_filters_reachable(self) -> None:
        producers = tuple(staff.StaffRow(identity, "producer", name, staff.StaffRoot(), current_session=identity)
                          for identity, name in ((OWNER.id, "first"), (OTHER.id, "second")))
        members = staff.StaffSnapshot((MORTY, DWIGHT, *producers))
        _ = (self.root / "staff.json").write_text(json.dumps({"schema": 1, "rows": [
            member.to_json() for member in members.rows]}))
        for number in range(1, 9):
            _ = self.add(f"Check Studio item {number}")
        markup = self.render_card_fixture(self.root / "reviews", include_counts=False)
        page = page_frame.with_owner(markup, "studio", MORTY, members, new_item_dialog.render)
        probe = b'''<script>
(async()=>{
 const failures=[],check=(ok,message)=>{if(!ok) failures.push(message);};
 const paint=()=>new Promise(resolve=>requestAnimationFrame(()=>requestAnimationFrame(resolve)));
 const box=element=>element.getBoundingClientRect();
 const hit=element=>{
  const {left,top,width,height}=box(element);
  return element.contains(document.elementFromPoint(left+width/2,top+height/2));
 };
 try{
  frameElement.style.width='800px';frameElement.style.height='320px';
  await paint();
  const filters=document.querySelector('[data-page-top-controls]');
  const tabs=filters.querySelectorAll('.studio-tabs button');
  const search=document.querySelector('#list-search');
  const first=document.querySelector('.list-table .list-row');
  const last=document.querySelector('[data-number="8"] .list-row');
  check(innerWidth===800 && innerHeight===320 && tabs.length===5 && filters.contains(search),
   'The five Producer tabs and Search stay in the frozen top.');
  check(filters.scrollHeight>filters.clientHeight,'The picture tabs have their own scroll area.');
  first.scrollIntoView({block:'start',behavior:'instant'});await paint();
  check(box(first).top>=box(filters.closest('.page-top')).bottom-1 && hit(first.querySelector('.list-toggle')),
   'The first row is reachable below the frozen top.');
  last.scrollIntoView({block:'start',behavior:'instant'});await paint();
  const pageScroll=scrollY;
  search.focus();await paint();
  check(document.activeElement===search && hit(search) && scrollY===pageScroll,
   'Search takes focus in the frozen top and the rows keep their place.');
  for(const selector of ['#list-owner-type','#filter-show-all']){
   const control=document.querySelector(selector);
   control.scrollIntoView({block:'start',behavior:'instant'});
   control.focus();await paint();
   check(document.activeElement===control && hit(control),'The filter takes focus and stays visible: '+selector);
  }
 }catch(error){failures.push(String(error));}
 await fetch('/results',{method:'POST',body:JSON.stringify(failures)});
})();
</script>'''
        self.assertEqual(firefox_probe_results(page.replace(b'</body>', probe + b'</body>')), [[]])

    @unittest.skipUnless(shutil.which("firefox"), "Firefox is required for browser checks")
    def test_browser_sequence_add_buttons_align_and_have_contrast(self) -> None:
        first = self.add("Check the first result", number=1)
        second = self.add("Check the second result", number=2)
        third = self.add("Check the parallel result", number=3)
        self.add_after(second, first.number)
        self.add_after(third, first.number)
        probe = r'''
const done=arguments[0];
void (async()=>{
 const result=[],check=(ok,message)=>{if(!ok) result.push(message);};
 const paint=()=>new Promise(resolve=>requestAnimationFrame(()=>requestAnimationFrame(resolve)));
 const box=element=>element.getBoundingClientRect();
 const luminance=color=>{
  const channels=color.match(/[0-9.]+/g).slice(0,3).map(value=>Number(value)/255);
  const [red,green,blue]=channels.map(value=>value<=0.04045 ? value/12.92 : ((value+0.055)/1.055)**2.4);
  return 0.2126*red+0.7152*green+0.0722*blue;
 };
 const contrast=(first,second)=>{
  const colors=[luminance(first),luminance(second)];
  return (Math.max(...colors)+0.05)/(Math.min(...colors)+0.05);
 };
 try{
  const row=document.querySelector('[data-list-item][data-number="2"]');
  row.querySelector('.list-toggle').click();
  const section=await new Promise((resolve,reject)=>{
   const observer=new MutationObserver(read);
   const timer=setTimeout(()=>{observer.disconnect();reject(new Error('The Sequence did not load.'));},5000);
   function read(){
    const sequence=row.querySelector('[data-sequence]');
    if(sequence){observer.disconnect();clearTimeout(timer);resolve(sequence);}
   }
   observer.observe(row,{childList:true,subtree:true});
   read();
  });
  await document.fonts.ready;
  await paint();
  const steps=[...section.querySelectorAll('.sequence-step')];
  const lower=steps.map(step=>step.querySelector('[data-sequence-add="related"]'));
  if(innerWidth===390){
   check(box(steps[0]).left===box(steps[1]).left && box(steps[0]).bottom<box(steps[1]).top &&
    steps.every((step,index)=>box(lower[index]).top>box(step.querySelector('ol')).bottom),
    'The narrow view keeps each lower button under its step.');
   lower[1].click();
   const input=section.querySelector('[data-link-add-input]');
   check(box(input).top>box(steps[1].querySelector('ol')).bottom && box(input).bottom<box(lower[1]).top,
    'The narrow view puts the open picker between the items and the lower button.');
   done(result);
   return;
  }
  const buttons=[...section.querySelectorAll('[data-sequence-add]')];
  const tops=()=>lower.map(button=>box(button).top);
  const aligned=()=>tops()[0]===tops()[1];
  const card=getComputedStyle(section.closest('[data-detail]>td')).backgroundColor;
  const ratios=buttons.map(button=>{
   const style=getComputedStyle(button);
   return [contrast(style.borderTopColor,card),contrast(style.borderTopColor,style.backgroundColor)];
  });
  check(steps.map(step=>step.querySelector('ol').children.length).join()==='1,2','The steps have one and two items.');
  check(box(steps[0]).left<box(steps[1]).left && aligned(),'The lower buttons share the same top in the row.');
  check(ratios.flat().every(ratio=>ratio>=3),'Each border has at least 3:1 contrast against both backgrounds.');
  for(const button of buttons){
   const label=button.getAttribute('aria-label');
   button.focus({preventScroll:true});
   check(button.matches(':focus-visible') && getComputedStyle(button,'::after').content===JSON.stringify(label),
    'The tooltip shows the button label.');
   button.blur();
  }
  lower[1].click();
  check(!section.querySelector('[data-link-add]').hidden && aligned(),'The lower buttons align when the picker opens.');
  check(document.activeElement===section.querySelector('[data-link-add-input]'),'The open picker takes focus.');
 }catch(error){result.push(String(error));}
 done(result);
})();
'''
        with self.studio_review_server() as origin:
            browser = self.firefox()
            destination = origin + studio_page.PAGE_PATH
            for dark in (False, True):
                for width in (1440, 390):
                    with self.subTest(dark=dark, width=width), browser.page(destination, width, 900, dark=dark):
                        browser.wait_for_load(destination)
                        self.assertEqual(browser.command("WebDriver:ExecuteAsyncScript", {"script": probe, "args": []}),
                                         {"value": []})
                        if width == 390:
                            continue
                        for reverse, expected in ((True, "after"), (False, "picker"), (False, "related")):
                            tab = [("keyDown", "\ue004"), ("keyUp", "\ue004")]
                            keys = [("keyDown", "\ue008"), *tab, ("keyUp", "\ue008")] if reverse else tab
                            _ = browser.command("WebDriver:PerformActions", {"actions": [{
                                "type": "key", "id": "keyboard",
                                "actions": [{"type": action, "value": key} for action, key in keys],
                            }]})
                            self.assertEqual(browser.script(r'''
const focused=document.activeElement;
if(!focused.matches('.sequence-step:nth-child(2) *')) return null;
return focused.hasAttribute('data-link-add-input') ? 'picker' : focused.dataset.sequenceAdd;
''', []), expected)

    @unittest.skipUnless(shutil.which("firefox"), "Firefox is required for browser checks")
    def test_browser_studio_unlinks_an_item_and_can_undo(self) -> None:
        before = self.add("Check the first result", number=325)
        closed = self.add("Close the second result", number=667)
        source = self.add("Unlink a linked item", number=725, evidence="")
        self.add_after(source, before.number)
        self.add_after(closed, before.number)
        _ = the_list.close(MORTY.id, closed.id, "The check passed.", source="morty")
        self.check_list_browser_actions(r'''
 const group=()=>recordDetails(row()).querySelector('[data-sequence]');
 const step=()=>group().querySelectorAll('.sequence-step')[1];
 const heading=()=>step().querySelector('.sequence-parallel').innerText;
 const button=()=>group().querySelector('[data-unlink-item="667"]');
 const card=()=>button()?.closest('li');
 const state=()=>row().querySelector('.list-row [data-label="State"]');
 const pills=box=>[...(box?.querySelectorAll('.list-state') ?? [])].map(pill=>pill.textContent).join();
 const notice=()=>document.querySelector('[data-send-undo]');
 const detail=async number=>{
  const query=new URLSearchParams({item:row().dataset.key.replace(/L\d+$/,'L'+number),detail:'1'});
  const response=await fetch(document.querySelector('[data-list]').dataset.listPath+'?'+query,{cache:'no-store'});
  return new DOMParser().parseFromString(await response.text(),'text/html').querySelector('[data-sequence]');
 };
 const posts=[],earlyReleases=[];
 const request=window.fetch;
 window.fetch=(path,options)=>{
  if(options?.body?.get?.('action')==='sequence-unlink') posts.push(options);
  if(String(path).startsWith('/send-hold/') && String(path).endsWith('/send')) earlyReleases.push(path);
  return request(path,options);
 };
 check(heading()==='STEP 2 · IN PARALLEL','Step 2 starts with two items.');
 button().click();
 check(card().hidden && heading()==='STEP 2','Unlink hides the box and changes the heading at once.');
 check(getComputedStyle(step()).borderLeftWidth==='2px','A step with one item keeps its line.');
 await wait(notice);
 check(notice().textContent==='Unlinked #667. 5 seconds left.Undo' && notice().getAnimations()[0].effect.getTiming().duration===5000 &&
  notice().parentElement.hasAttribute('data-send-undo-stack'),'Undo uses the shared five-second notice.');
 check(posts.length===1 && posts[0].headers.get('X-Undo-Hold')==='1','The page sends the hold at once.');
 check((await detail(325)).querySelector('[data-sequence-number="667"]').hidden,
  'Another member shows the held unlink.');
 check((await detail(725)).querySelector('[data-sequence-number="667"]').hidden,
  'A fresh read of the source shows the held unlink.');
 notice().querySelector('button').click();
 await wait(()=>!card().hidden && !notice());
 check(heading()==='STEP 2 · IN PARALLEL' && posts.length===1 &&
  !(await detail(325)).querySelector('[data-sequence-number="667"]').hidden,
  'Undo cancels the hold and restores the box on both pages.');
 button().click();
 await wait(notice);
 window.dispatchEvent(new Event('pagehide'));
 check(earlyReleases.length===0 && (await detail(725)).querySelector('[data-sequence-number="667"]').hidden,
  'Closing the page leaves the timed server hold in place.');
 await wait(()=>!button() && !notice());
 check(posts.length===2 && JSON.parse(posts[1].body.get('words'))[0]===667 && heading()==='STEP 2',
  'The server saves the removal once and the page keeps the new heading.');
 check(!(await detail(325)).querySelector('[data-sequence-number="667"]'),
  'The saved unlink is visible from another member.');
 const sourceBox=()=>group()?.querySelector('[aria-current="true"] .sequence-state');
 check(pills(state())==='Blocked' && pills(sourceBox())==='Blocked' && state().querySelector('[data-list-waits]'),
  'The remaining wait shows Blocked in the row and the Sequence.');
 group().querySelector('[data-unlink-item="325"]').click();
 await wait(()=>pills(state())==='Working' && pills(sourceBox())==='Working');
 check(!state().querySelector('[data-list-waits]'),'Removing the last wait clears the wait line.');
''', open_number=source.number)
        self.assertEqual(the_list.after_numbers(the_list.load(MORTY.id, closed.id)), ())
        saved = the_list.load(MORTY.id, source.id)
        self.assertEqual(the_list.after_numbers(saved), ())
        self.assertNotIn(the_list.ItemMark.BLOCKED, saved.marks)

    @unittest.skipUnless(shutil.which("firefox"), "Firefox is required for browser checks")
    def test_browser_linked_overlay_refreshes_the_sequence_and_shows_a_held_refusal(self) -> None:
        first = self.add("Check the first item", number=1)
        second = self.add("Check the second item", number=2)
        last = self.add("Check the last item", number=3)
        peer = self.add("Check the second item's related link", number=4)
        self.add_after(second, first.number)
        _ = the_list.update(MORTY.id, first.id, {"related_to": (last.number,)}, source="morty")
        _ = the_list.update(MORTY.id, second.id, {"related_to": (peer.number,)}, source="morty")
        reason = "The Sequence changed. Open the item again."
        with patch.object(the_list, "save_sequence_unlink", side_effect=the_list.ListError(reason)):
            self.check_list_browser_actions(r'''
 const source=recordDetails(row()).querySelector('[data-sequence]');
 source.querySelector('[data-sequence-number="2"] [data-list-linked-card]').click();
 const overlay=()=>document.querySelector('[data-list-linked-overlay] [data-sequence]');
 await wait(overlay);
 const hidden=()=>overlay()?.querySelector('[data-sequence-number="1"]')?.hidden;
 check(overlay().querySelector('[data-sequence-number="4"]') && !overlay().querySelector('[data-sequence-number="3"]'),
  'The overlay shows its own Related links.');
 const [keeper,id]=row().dataset.key.split('/');
 const body=new URLSearchParams({keeper,id,action:'sequence-unlink',until:'',
  request:source.dataset.unlinkRequest,token:source.dataset.unlinkToken,
  words:JSON.stringify([1,JSON.parse(source.dataset.sequenceLinks)])});
 const path=document.querySelector('[data-list]').dataset.listPath;
 const refresh=()=>dispatchEvent(new MessageEvent('message',{source:parent,origin:location.origin,data:'console-shown'}));
 const startHold=async()=>{
  const response=await fetch(path,{method:'POST',body,headers:{'X-Undo-Hold':'1','X-Undo-Request':heldFetch.newId()}});
  const {hold}=await response.json();
  check(response.status===202 && Boolean(hold),'The server accepts the unlink.');
  return hold;
 };
 const undone=await startHold();
 refresh();
 await wait(hidden);
 check(overlay().querySelector('[aria-current=true]').dataset.sequenceNumber==='2',
  'A Sequence-only refresh keeps the linked item open and applies the hold.');
 const undo=await fetch('/send-hold/'+undone+'/undo',{method:'POST'});
 check(undo.ok,'The server cancels the hold.');
 await wait(()=>hidden()===false);
 const hold=await startHold();
 refresh();
 await wait(hidden);
 const release=await fetch('/send-hold/'+hold+'/send',{method:'POST'});
 check(release.ok,'The server releases the hold.');
 const error=()=>overlay()?.querySelector('[data-unlink-error]');
 await wait(()=>!hidden() && error() && !error().hidden);
 check(error().textContent==='The Sequence changed. Open the item again.',
  'An overlay that observes the hold restores the box and shows the refusal.');
''', open_number=first.number)

    def check_open_list_tag_editor(self, steps: str) -> None:
        self.check_list_browser_actions(r'''
 const summary=()=>row().querySelector('.list-row');
 const editor=()=>summary().querySelector('[data-open-tag-editor]');
 const input=()=>editor()?.querySelector('[role="combobox"]');
 const pending=()=>editor().querySelector('[data-tag-pending]');
 const tags=()=>JSON.parse(row().dataset.tags ?? '[]');
 const type=text=>{input().value=text;input().dispatchEvent(new Event('input',{bubbles:true}));};
 const press=key=>input().dispatchEvent(new KeyboardEvent('keydown',{key,bubbles:true,cancelable:true}));
 const enter=text=>{type(text);press('Enter');};
 await wait(()=>input()?.getClientRects().length);
 input().focus();
''' + steps, open_number=1)

    def check_collapsed_row_tags(self, steps: str) -> None:
        self.check_list_browser_actions(r"""
 const editor=()=>row().querySelector('[data-tag-editor]');
 const tags=()=>JSON.parse(row().dataset.tags ?? '[]');
 const toggle=row().querySelector('.list-toggle');
 if(toggle.getAttribute('aria-expanded')==='true') toggle.click();
 await wait(()=>editor()?.getClientRects().length);
""" + steps, open_number=1)

    @unittest.skipUnless(shutil.which("firefox"), "Firefox is required for browser checks")
    def test_list_tag_editor_adds_suggestions_and_displays_validation_errors(self) -> None:
        item = self.add("Edit tags", number=1)
        other = self.add("Existing tags", number=2)
        _ = the_list.add_tag(MORTY.id, other.id, the_list.Tag("review flow"), source="morty")
        self.check_open_list_tag_editor(r'''
 let original=summary();
 enter('  Phone   Layout  ');
 await wait(()=>summary()!==original && tags().join()==='phone layout');
 check(!input().value && document.activeElement===input(),'A new tag clears the field and keeps focus.');
 type('Re');
 const choices=[...editor().querySelectorAll('[data-value-choices] [role="option"]')];
 check(choices.map(choice=>choice.textContent).join('|')==='review flow|Create "re"',
       'An existing match appears before Create.');
 original=summary();
 choices[0].click();
 await wait(()=>summary()!==original && tags().join()==='phone layout,review flow');
 check(!input().value && document.activeElement===input(),'Selecting a suggestion keeps the field ready.');
 press('Enter');
 check(pending().hidden,'Enter with no suggestion sends no add.');
 for(const [text,error] of [['bad,tag','a tag cannot contain a comma'],
  ['a\u0000b','a tag cannot contain a control character'],
  ['none',"'none' is reserved for an empty tag list"]]){
  enter(text);
  await wait(()=>editor().querySelector('[data-tag-error]').textContent===error);
  check(input().value===text && tags().join()==='phone layout,review flow',
        'The Tag error preserves the text and saved tags.');
 }
''')
        self.assertEqual(the_list.load(MORTY.id, item.id).tags, (the_list.Tag("phone layout"), the_list.Tag("review flow")))

    @unittest.skipUnless(shutil.which("firefox"), "Firefox is required for browser checks")
    def test_list_tag_editor_removes_with_cross_and_backspace_and_can_undo(self) -> None:
        item = self.add("Edit tags", number=1)
        for text in ("review flow", "keyboard"):
            _ = the_list.add_tag(MORTY.id, item.id, the_list.Tag(text), source="morty")
        self.check_open_list_tag_editor(r'''
 const notice=()=>document.querySelector('.list-tag-notice');
 const undo=()=>notice()?.querySelector('button');
 const remove=()=>editor().querySelector('[data-value-pill="keyboard"] button');
 let original=summary();
 remove().click();
 await wait(()=>summary()!==original && tags().join()==='review flow' && undo());
 check(notice().textContent.includes('Removed "keyboard".') && notice().getAnimations().length===1,
       'The chip goes away and the Undo notice fades.');
 original=summary();
 undo().click();
 await wait(()=>summary()!==original && tags().join()==='review flow,keyboard' && !undo());
 check(remove(),'Undo adds the chip back.');
 original=summary();
 input().focus();press('Backspace');
 await wait(()=>summary()!==original && tags().join()==='review flow' && undo());
 check(undo().getAttribute('aria-label')==='Undo removal of keyboard' && document.activeElement===input(),
       'Backspace removes the last tag and keeps focus.');
''')
        self.assertEqual(the_list.load(MORTY.id, item.id).tags, (the_list.Tag("review flow"),))

    @unittest.skipUnless(shutil.which("firefox"), "Firefox is required for browser checks")
    def test_list_tag_removal_elsewhere_clears_the_chip_without_undo(self) -> None:
        item = self.add("Read the current tags", number=1)
        tag = the_list.Tag("review flow")
        _ = the_list.add_tag(MORTY.id, item.id, tag, source="morty")
        self.check_collapsed_row_tags(r"""
 const [keeper,id]=row().dataset.key.split('/');
 const query=new URLSearchParams({'tag-fields':id,keeper});
 const signed=await (await fetch(location.pathname+'?'+query)).json();
 const body=new URLSearchParams({...signed,keeper,id,until:'',action:'remove-tag',words:'review flow'});
 const other=await fetch(location.pathname,{method:'POST',body});
 check(other.ok && (await other.json()).tags.length===0,'Another session removes the tag.');
 const chip=editor().querySelector('[data-value-pill] button');
 check(chip && tags().join()==='review flow','The first page still shows the stale chip.');
 chip.click();
 await wait(()=>!tags().length && editor().querySelector('[data-tag-pending]').hidden);
 check(!row().querySelector('[data-value-pill]') && !editor().querySelector('[data-value-pill] button'),
       'The save clears the stale chip from the row and editor.');
 check(!document.querySelector('[aria-label="Undo removal of review flow"]'),
       'A removal that saves nothing has no Undo.');
""")
        saved = the_list.load(MORTY.id, item.id)
        self.assertEqual(saved.tags, ())
        self.assertEqual([entry.what for entry in saved.log if isinstance(entry.what, the_list.TagsChanged)],
                         [the_list.TagsChanged((tag,)), the_list.TagsChanged(())])

    @unittest.skipUnless(shutil.which("firefox"), "Firefox is required for browser checks")
    def test_list_tag_edits_wait_for_each_save_in_order(self) -> None:
        item = self.add("Queue tag edits", number=1)
        self.check_open_list_tag_editor(r"""
 const sent=[],fetchPage=window.fetch;
 let release;
 const held=new Promise(resolve=>{release=resolve;});
 window.fetch=async (url,options)=>{
  const action=options?.body?.get?.('action');
  if(action!=='add-tag') return fetchPage(url,options);
  sent.push(options.body.get('words'));
  const response=await fetchPage(url,options);
  if(sent.length===1) await held;
  return response;
 };
 enter('first tag');
 enter('second tag');
 check(!pending().hidden && pending().textContent==='2 tag edits pending.',
       'The field reports both pending edits.');
 await Promise.resolve();
 check(sent.join()==='first tag','Only the first request starts before its response.');
 release();
 await wait(()=>pending().hidden && tags().join()==='first tag,second tag');
 check(sent.join()==='first tag,second tag' && !input().value && document.activeElement===input(),
       'Both edits finish in order and the field stays ready.');
""")
        saved = the_list.load(MORTY.id, item.id)
        self.assertEqual([entry.what for entry in saved.log if isinstance(entry.what, the_list.TagsChanged)][-2:], [
            the_list.TagsChanged((the_list.Tag("first tag"),)),
            the_list.TagsChanged((the_list.Tag("first tag"), the_list.Tag("second tag")))])

    @unittest.skipUnless(shutil.which("firefox"), "Firefox is required for browser checks")
    def test_list_tag_backspace_uses_pending_removals(self) -> None:
        item = self.add("Remove two tags", number=1)
        for text in ("alpha", "beta"):
            _ = the_list.add_tag(MORTY.id, item.id, the_list.Tag(text), source="morty")
        self.check_open_list_tag_editor(r"""
 const removed=[],fetchPage=window.fetch;
 let release;
 const held=new Promise(resolve=>{release=resolve;});
 window.fetch=async (url,options)=>{
  if(options?.body?.get?.('action')!=='remove-tag') return fetchPage(url,options);
  removed.push(options.body.get('words'));
  if(removed.length===1) await held;
  return fetchPage(url,options);
 };
 const backspace=()=>input().dispatchEvent(new KeyboardEvent('keydown',{key:'Backspace',bubbles:true,cancelable:true}));
 backspace();
 await Promise.resolve();
 backspace();
 release();
 await wait(()=>editor().querySelector('[data-tag-pending]').hidden);
 check(removed.join()==='beta,alpha' && tags().length===0,'Each Backspace removes the last remaining tag.');
 const undo=[...document.querySelectorAll('.list-tag-notice button')];
 check(undo.map(button=>button.getAttribute('aria-label')).join()==='Undo removal of beta,Undo removal of alpha',
       'Each removed tag has one Undo notice.');
""")
        self.assertEqual(the_list.load(MORTY.id, item.id).tags, ())

    @unittest.skipUnless(shutil.which("firefox"), "Firefox is required for browser checks")
    def test_list_log_folds_and_the_sequence_adds_matching_items(self) -> None:
        """Fold the log and add an item from each plus control."""
        _ = self.add("Ship the store", number=1)
        item = self.add("Edit from the Sequence", number=2)
        _ = self.add("Write the reader", number=3)
        _ = self.add("Check the retry", number=4)
        _ = the_list.update(MORTY.id, item.id, {"related_to": (1,)}, source="morty")
        self.check_list_browser_actions(r'''
 const detail=()=>recordDetails(row());
 const toggle=detail().querySelector('[data-log-toggle]'),fold=detail().querySelector('.list-log-fold');
 check(fold.hidden && toggle.getAttribute('aria-expanded')==='false','The log starts folded.');
 toggle.click();
 check(!fold.hidden && toggle.getAttribute('aria-expanded')==='true','One click opens the log.');
 toggle.click();
 check(fold.hidden && toggle.getAttribute('aria-expanded')==='false','A second click folds the log.');
 const step=index=>detail().querySelectorAll('.sequence-step')[index];
 const input=()=>detail().querySelector('[data-link-add-input]');
 const numbers=()=>[...detail().querySelectorAll('[data-link-add-number]')].map(option=>option.dataset.linkAddNumber);
 const type=words=>{input().value=words;input().dispatchEvent(new Event('input',{bubbles:true}));};
 const heading=index=>step(index).querySelector('.sequence-parallel').innerText;
 step(0).querySelector('[data-sequence-add="after"]').click();
 type('reader');
 check(numbers().join()==='3','Words find the matching item.');
 type('');
 check(!numbers().length && detail().querySelector('[data-link-add-matches]').hidden,'An empty field shows no match.');
 type('#3');
 detail().querySelector('[data-link-add-number="3"]').click();
 await wait(()=>step(1)?.querySelector('[data-sequence-number="3"]'));
 check(heading(1)==='STEP 2','After adds a step with one item.');
 step(1).querySelector('[data-sequence-add="related"]').click();
 type('retry');
 input().dispatchEvent(new KeyboardEvent('keydown',{key:'Enter',bubbles:true}));
 await wait(()=>!input().disabled && !input().value);
 check(!step(1).querySelector('[data-sequence-number="4"]'),'The card keeps its own Related links.');
 step(1).querySelector('[data-list-linked-card]').click();
 const linked=()=>document.querySelector('[data-list-linked-overlay] [data-sequence-number="4"]');
 await wait(linked);
 check(linked().closest('.sequence-step').querySelector('.sequence-parallel').innerText==='STEP 2 · IN PARALLEL',
  'The linked item shows the new parallel box.');
 check([...detail().querySelectorAll('.sequence-step')].every(column=>getComputedStyle(column).borderLeftWidth==='2px'),
  'Each column has the same line.');
''', open_number=2)
        self.assertEqual(the_list.after_numbers(the_list.load(MORTY.id, "L3")), (1, 2))
        self.assertEqual(the_list.load(MORTY.id, "L3").related_to, (4,))
        self.assertEqual(the_list.load(MORTY.id, "L4").related_to, ())

    @unittest.skipUnless(shutil.which("firefox"), "Firefox is required for browser checks")
    def test_list_picture_delete_waits_for_undo_and_restores_a_refusal(self) -> None:
        from scripts.review_links.test_review_submissions import PNG

        root = self.root / "reviews"
        shot = self.root / "layout.png"
        _ = shot.write_bytes(base64.b64decode(PNG))
        directory = images.images_root(root)
        overview = image_store.register_file(shot, directory, "Overview")
        pair = image_store.register_file(shot, directory, "Details and revised", before=shot)
        picture = image_store.register_file(shot, directory, "Layout")
        links = [f"{images.PAGE_PATH}#image={record['id']}" for record in (overview, pair, picture)]
        _ = self.add("Check the layout", number=1, evidence=" ".join((*links, "https://example.test/layout")))
        self.check_list_browser_actions(r'''
 const picture=()=>recordDetails(row()).querySelector('[data-list-picture="DELETED_PICTURE"]');
 const box=()=>recordDetails(row()).querySelector('.item-links');
 const remainingPictures=()=>[...box().querySelectorAll('[data-list-picture]:not([hidden])')];
 const keptPictures=()=>remainingPictures().map(line=>line.querySelectorAll('img').length).join(',')==='1,2';
 const toast=()=>document.querySelector('[data-send-undo]');
 const reloadHold=sessionStorage.getItem('picture-delete-reload');
 if(reloadHold==='saved'){
  check(!picture(),'The reloaded page omits the deleted picture.');
  check(keptPictures(),'The two earlier picture rows stay visible.');
  check(box().querySelector('li:last-child .item-link-label').textContent==='example.test/layout','The ordinary link stays.');
 }else if(reloadHold){
  check(!sessionStorage.getItem('picture-delete-release'),'Reload leaves the hold on the server.');
  const {hold,undo}=JSON.parse(reloadHold);
  await wait(()=>picture()?.hidden);
  check(keptPictures(),'Only the third picture row stays hidden after reload.');
  if(undo){
   await wait(()=>toast()?.querySelector('button'));
   toast().querySelector('button').click();
   await wait(()=>!picture().hidden);
   const result=await fetch(HOLD_PATH+'/'+hold);
   check(result.status===404 && result.headers.get('X-Send-Hold-Outcome')==='undone',
         'Undo after reload cancels the original hold.');
   const fetchPage=window.fetch;
   window.fetch=async(url,options)=>{
    const response=await fetchPage(url,options);
    if(options?.body?.get?.('action')==='delete-picture'){
     const next=await response.clone().json();
     sessionStorage.setItem('picture-delete-reload',JSON.stringify({hold:next.hold,undo:false}));
    }
    return response;
   };
   picture().querySelector('[data-delete-picture]').click();
   await wait(()=>toast());
   if(failures.length) throw Error(failures.join(' '));
   history.replaceState(null,'',location.pathname);
   location.reload();
   return;
  }
  const result=await heldFetch.resume(hold);
  if(!result.ok || (await result.json()).state!=='saved') throw Error('The server did not complete the held delete.');
  if(failures.length) throw Error(failures.join(' '));
  sessionStorage.setItem('picture-delete-reload','saved');
  history.replaceState(null,'',location.pathname);
  location.reload();
  return;
 }else{
 const tokens=[],undos=[];
 let currentHold;
 const fetchPage=window.fetch;
 window.fetch=async(url,options)=>{
  if(options?.body?.get?.('action')==='delete-picture'){
   tokens.push(options.body.get('token'));
   if(tokens.length===1) return Response.json({reason:'Delete refused.'},
                                             {status:400,headers:{'X-Send-Hold':'refused'}});
   const response=await fetchPage(url,options);
   currentHold=await response.clone().json();
   return response;
  }
  if(options?.method==='POST' && String(url).startsWith(HOLD_PATH)){
   if(String(url).endsWith('/undo')) undos.push(url);
   if(String(url).endsWith('/send')) sessionStorage.setItem('picture-delete-release','yes');
  }
  return fetchPage(url,options);
 };
 const click=()=>picture().querySelector('[data-delete-picture]').click();
 click();
 check(picture().hidden && tokens.length===1,'The first click hides the row and posts at once.');
 await wait(()=>box().querySelector('.action-failure').textContent==='Delete refused.');
 check(!picture().hidden,'The refusal restores the picture row.');
 click();
 await wait(()=>toast());
 check(keptPictures(),'Only the third picture row hides during Undo. The pair keeps both thumbnails.');
 check(toast().querySelector('span').textContent==='Picture deleted. 7 seconds left.' &&
       toast().getAnimations()[0].effect.getTiming().duration===7000 && currentHold.seconds===7,
       'The browser and server use the configured 7 seconds.');
 toast().querySelector('button').click();
 await wait(()=>!picture().hidden && !toast());
 check(undos.length===1 && undos[0]===HOLD_PATH+'/'+currentHold.hold+'/undo','Undo cancels the held request.');
 click();
 await wait(()=>toast());
 check(tokens.length===3 && tokens.every(token=>/^[a-f0-9]{64}$/.test(token)),
       'Each click sends one signed delete to Studio.');
 if(failures.length) throw Error(failures.join(' '));
 sessionStorage.setItem('picture-delete-reload',JSON.stringify({hold:currentHold.hold,undo:true}));
 history.replaceState(null,'',location.pathname);
 location.reload();
 return;
 }
'''.replace('HOLD_PATH', json.dumps(send_hold.HOLD_PATH)).replace('DELETED_PICTURE', picture['id']),
                                        open_number=1, remove_undo_seconds=7)
        self.assertTrue(image_store.is_removed(directory / picture['id']))
        self.assertEqual((directory / picture['id'] / picture['file']).read_bytes(), shot.read_bytes())

    @unittest.skipUnless(shutil.which("firefox"), "Firefox is required for browser checks")
    def test_picture_undo_in_one_page_restores_the_other_page_without_an_error(self) -> None:
        from scripts.review_links.test_review_submissions import PNG

        shot = self.root / "shared-picture.png"
        _ = shot.write_bytes(base64.b64decode(PNG))
        directory = images.images_root(self.root / "reviews")
        picture = image_store.register_file(shot, directory, "Shared picture")
        _ = self.add("Check the picture", number=1, evidence=f"{images.PAGE_PATH}#image={picture['id']}")
        self.check_list_browser_actions(r'''
 if(window!==top) return;
 const frame=document.createElement('iframe');
 frame.src=location.pathname;
 const loaded=new Promise(resolve=>frame.addEventListener('load',resolve,{once:true}));
 document.body.append(frame);
 await loaded;
 const child=frame.contentDocument;
 const parentPicture=()=>document.querySelector('[data-list-picture]');
 const childPicture=()=>child.querySelector('[data-list-picture]');
 const waitForChild=ready=>new Promise((resolve,reject)=>{
  const observer=new MutationObserver(read);
  const timer=setTimeout(()=>{observer.disconnect();reject(Error('The other page did not update.'));},8000);
  function read(){if(ready()){observer.disconnect();clearTimeout(timer);resolve();}}
  observer.observe(child.body,{attributes:true,childList:true,subtree:true,characterData:true});read();
 });
 await waitForChild(childPicture);
 const toasts=()=>document.querySelectorAll('[data-send-undo] button');
 parentPicture().querySelector('button').click();
 await wait(()=>toasts().length===1);
 childPicture().querySelector('button').click();
 await wait(()=>toasts().length===2);
 check(parentPicture().hidden && childPicture().hidden,'Both pages hide the picture while the hold runs.');
 toasts()[0].click();
 await wait(()=>!parentPicture().hidden);
 await waitForChild(()=>!childPicture().hidden);
 const error=childPicture().closest('.item-links').querySelector('.action-failure');
 check(error.hidden && !error.textContent,'Undo on the first page restores the second page without an error.');
''', open_number=1)
        self.assertFalse(image_store.is_removed(directory / picture['id']))

    @unittest.skipUnless(shutil.which("firefox"), "Firefox is required for browser checks")
    def test_studio_refresh_updates_the_links_box_in_an_open_overlay(self) -> None:
        from scripts.review_links.test_review_submissions import PNG

        shot = self.root / "overlay.png"
        _ = shot.write_bytes(base64.b64decode(PNG))
        picture = image_store.register_file(shot, images.images_root(self.root / "reviews"), "Picture in overlay")
        link = f"{images.PAGE_PATH}#image={picture['id']}"
        item = self.add("Linked item with a picture", number=2, evidence=link)
        _ = the_list.add(MORTY.id, "Open the linked item", owner=OWNER.id, number=3, source="nate",
                         changes={"related_to": (item.number,)})
        self.check_list_browser_actions(r'''
 const link=recordDetails(row()).querySelector('[data-list-linked-card]');
 link.click();
 const overlay=document.querySelector('[data-list-linked-overlay]');
 const picture=()=>overlay.querySelector('[data-list-picture]');
 await wait(picture);
 const form=overlay.querySelector('[data-feedback-form]');
 const item=recordFromDetail(picture()),[keeper,id]=item.dataset.key.split('/');
 const {request,token}=picture().parentElement.dataset;
 const words=picture().dataset.listPicture;
 const body=new URLSearchParams({keeper,id,request,token,action:'delete-picture',words,until:''});
 const response=await fetch(document.querySelector('[data-list]').dataset.listPath,{method:'POST',body});
 check(response.ok,'The other request saves the delete.');
 document.dispatchEvent(new Event('visibilitychange'));
 await wait(()=>!picture());
 check(!overlay.hidden && overlay.contains(item),'The refresh keeps the overlay open.');
 check(overlay.querySelector('[data-feedback-form]')===form,'The refresh keeps the existing action form.');
''', open_number=3)

    @unittest.skipUnless(shutil.which("firefox"), "Firefox is required for browser checks")
    def test_list_tag_success_clears_an_older_queued_error(self) -> None:
        item = self.add("Replace a tag error", number=1)
        self.check_open_list_tag_editor(r"""
 const fetchPage=window.fetch;
 let release;
 const held=new Promise(resolve=>{release=resolve;});
 window.fetch=async (url,options)=>{
  if(options?.body?.get?.('words')==='bad,tag') await held;
  return fetchPage(url,options);
 };
 enter('bad,tag');
 enter('valid');
 release();
 await wait(()=>editor().querySelector('[data-tag-pending]').hidden && tags().join()==='valid');
 const error=editor().querySelector('[data-tag-error]');
 check(error.hidden && !error.textContent,'Only the latest edit can show an error.');
""")
        self.assertEqual(the_list.load(MORTY.id, item.id).tags, (the_list.Tag("valid"),))

    @unittest.skipUnless(shutil.which("firefox"), "Firefox is required for browser checks")
    def test_list_tag_removal_reads_the_record_after_a_lost_response(self) -> None:
        item = self.add("Read the tag after a lost response", number=1)
        _ = the_list.add_tag(MORTY.id, item.id, the_list.Tag("review flow"), source="morty")
        self.check_collapsed_row_tags(r"""
 const calls=[],fetchPage=window.fetch;
 window.fetch=async (url,options)=>{
  if(options?.body?.get?.('action')==='remove-tag'){
   calls.push('remove');
   const response=await fetchPage(url,options);
   check(response.ok,'The server saved the removal.');
   throw new Error('The save response was lost.');
  }
  const query=new URL(url,location.href).searchParams;
  if(query.has('item-state')){
   calls.push('read');
   return fetchPage(url,options);
  }
  if(String(url)===location.pathname) throw new Error('The full page refresh is unavailable.');
  return fetchPage(url,options);
 };
 editor().querySelector('[data-value-pill] button').click();
 const error=()=>editor().querySelector('[data-tag-error]');
 await wait(()=>!error().hidden);
 check(calls.join()==='remove,read','The browser immediately reads the saved item.');
 check(!row().querySelector('[data-value-pill]') && !editor().querySelector('[data-value-pill] button'),
       'The row and editor show the tags from the saved item.');
 check(error().textContent==='The save response was lost.' &&
       document.querySelector('[aria-label="Undo removal of review flow"]'),
       'The browser shows the error and offers Undo for the removal.');
""")
        self.assertEqual(the_list.load(MORTY.id, item.id).tags, ())

    @unittest.skipUnless(shutil.which("firefox"), "Firefox is required for browser checks")
    def test_browser_studio_remove_clears_the_top_band_after_refresh(self) -> None:
        self.check_studio_remove_snapshot("clear")

    @unittest.skipUnless(shutil.which("firefox"), "Firefox is required for browser checks")
    def test_browser_studio_remove_shows_the_current_priority_after_refresh(self) -> None:
        self.check_studio_remove_snapshot("replacement")

    @unittest.skipUnless(shutil.which("firefox"), "Firefox is required for browser checks")
    def test_browser_studio_remove_keeps_focus_on_the_same_priority_link(self) -> None:
        self.check_studio_remove_snapshot("focus")

    @unittest.skipUnless(shutil.which("firefox"), "Firefox is required for browser checks")
    def test_browser_studio_late_remove_uses_the_snapshot_band(self) -> None:
        self.check_studio_remove_snapshot("stale")

    @unittest.skipUnless(shutil.which("firefox"), "Firefox is required for browser checks")
    def test_browser_studio_remove_readback_without_a_receipt_refreshes_the_band(self) -> None:
        self.check_studio_remove_snapshot("readback")

    @unittest.skipUnless(shutil.which("firefox"), "Firefox is required for browser checks")
    def test_browser_studio_saved_remove_keeps_the_band_empty_after_a_failed_refresh(self) -> None:
        self.check_studio_remove_snapshot("failure")

    @unittest.skipUnless(shutil.which("firefox"), "Firefox is required for browser checks")
    def test_browser_studio_remove_receipt_keeps_the_reopened_priority(self) -> None:
        self.check_studio_remove_state("receipt")

    @unittest.skipUnless(shutil.which("firefox"), "Firefox is required for browser checks")
    def test_browser_studio_remove_reply_keeps_the_reopened_priority(self) -> None:
        self.check_studio_remove_state("reply")

    @unittest.skipUnless(shutil.which("firefox"), "Firefox is required for browser checks")
    def test_browser_studio_remove_without_item_state_keeps_the_priority(self) -> None:
        self.check_studio_remove_state("missing-state")

    @unittest.skipUnless(shutil.which("firefox"), "Firefox is required for browser checks")
    def test_browser_studio_scoped_remove_receipt_keeps_the_scheduled_priority(self) -> None:
        self.check_studio_remove_state("scoped")

    @unittest.skipUnless(shutil.which("firefox"), "Firefox is required for browser checks")
    def test_browser_studio_remove_of_the_last_run_clears_the_priority_after_reopening_the_panel(self) -> None:
        self.check_studio_remove_state("last-run")

    @unittest.skipUnless(shutil.which("firefox"), "Firefox is required for browser checks")
    def test_browser_studio_closed_remove_updates_the_reopened_row_and_keeps_the_draft(self) -> None:
        self.check_studio_remove_state("last-run-state")

    @unittest.skipUnless(shutil.which("firefox"), "Firefox is required for browser checks")
    def test_browser_studio_closed_readback_clears_priority_without_a_scoped_receipt(self) -> None:
        self.check_studio_remove_state("no-scoped-receipt")

    @unittest.skipUnless(shutil.which("firefox"), "Firefox is required for browser checks")
    def test_browser_studio_remove_readback_keeps_retyped_words(self) -> None:
        self.check_last_run_remove_readback(lost_reply=True)

    @unittest.skipUnless(shutil.which("firefox"), "Firefox is required for browser checks")
    def test_browser_studio_remove_without_detail_clears_priority_on_closed_readback(self) -> None:
        self.check_last_run_remove_readback(lost_reply=False)

    def check_last_run_remove_readback(self, *, lost_reply: bool) -> None:
        start = the_list.ScheduledRun(NOW + timedelta(days=1), "Check the figures.")
        series = the_list.ScheduledSeries(start, repeat_rule.parse("FREQ=DAILY;COUNT=1"), the_list.series_run_limit())
        item = the_list.add(MORTY.id, "Check the figures", owner=OWNER.id, source="nate",
                            changes={"state": the_list.ItemState.SCHEDULED, "schedule": series})
        _ = staff.set_producer_top_item(MORTY.id, staff.TopItem(item.number))
        markup = self.render_card_fixture(self.root / "reviews", include_counts=False).decode()
        probe = r'''<script>
(async()=>{
 const failures=[],serverFetch=window.fetch.bind(window),lostReply=LOST_REPLY;
 const row=document.querySelector('[data-list-item]'),toggle=row.querySelector('.list-toggle');
 const form=()=>recordDetails(row).querySelector('[data-feedback-form]');
 let post,finishPost,failSnapshot,reads=0,posts=0;
 window.fetch=(url,options)=>{
  if(url==='/results') return serverFetch(url,options);
  if(options?.method==='POST'){
   posts++;
   post=options.body;
   return new Promise((resolve,reject)=>{
    finishPost=()=>lostReply ? reject(new Error('The Remove reply was lost.')) :
     resolve(Response.json({state:'saved',delivery_pending:false,detail_unavailable:true}));
   });
  }
  const query=new URL(url,location.href).searchParams;
  if(query.has('item-state')){
   reads++;
   if(query.get('park-request')!==post.get('request') || query.get('item-state')!==post.get('id') ||
      query.get('keeper')!==post.get('keeper')) failures.push('Readback uses the original Remove identity.');
   return Promise.resolve(Response.json({item_state:'Closed',remove_request_saved:true}));
  }
  return new Promise(resolve=>{failSnapshot=()=>resolve(new Response(null,{status:503}));});
 };
 try{
  document.querySelector('[data-filter-row="producer"] [data-filter-value="staff:'+row.dataset.producer+'"]').click();
  toggle.click();
  await new Promise(requestAnimationFrame);
  const band=document.querySelector('.list-top-link').closest('[data-top-band]');
  const flag=row.querySelector('.list-top-mark');
  const draft='Keep these words.';
  const typeWords=value=>{
   const words=form().elements.words;
   words.value=value;
   words.dispatchEvent(new Event('input',{bubbles:true}));
  };
  if(lostReply) typeWords(draft);
  form().querySelector('[value="remove"]').click();
  const scope=document.querySelector('.list-schedule-dialog[open]');
  scope.querySelector('[value="this"]').click();
  scope.querySelector('[data-done]').click();
  await studioUntil(()=>finishPost,'Remove starts for the last run.');
  if(lostReply){
   toggle.click();
   toggle.click();
   if(!recordIsOpen(row)) failures.push('The panel reopens before the Remove reply.');
   typeWords('');
   typeWords(draft);
  }
  finishPost();
  await studioUntil(()=>failSnapshot,'Remove requests a snapshot.');
  if(reads!==1 || posts!==1) failures.push('Remove reads the item once without sending again.');
  const checkSaved=()=>{
   if(row.dataset.state!=='Closed') failures.push('Readback shows the last run as Closed.');
   if(lostReply){
    if(form().elements.words.value!==draft) failures.push('Readback keeps the retyped words.');
   }else if(band.isConnected || flag.isConnected || !document.querySelector('[data-top-band="none"]').getClientRects().length){
    failures.push('Readback clears the top line and flag.');
   }
  };
  checkSaved();
  failSnapshot();
  await studioUntil(()=>document.querySelector('[data-page-status]').dataset.state==='Failed','Studio reports the failed refresh.');
  checkSaved();
 }catch(error){failures.push(String(error));}
 await serverFetch('/results',{method:'POST',body:JSON.stringify(failures)});
})();
</script>'''
        self.check_studio_probe(markup, probe.replace("LOST_REPLY", json.dumps(lost_reply)))

    @unittest.skipUnless(shutil.which("firefox"), "Firefox is required for browser checks")
    def test_browser_studio_clear_priority_empties_the_top_band_after_refresh(self) -> None:
        self.check_stale_clear_form("saved")

    @unittest.skipUnless(shutil.which("firefox"), "Firefox is required for browser checks")
    def test_browser_studio_saved_clear_keeps_the_band_empty_after_a_failed_refresh(self) -> None:
        self.check_stale_clear_form("saved-failure")

    @unittest.skipUnless(shutil.which("firefox"), "Firefox is required for browser checks")
    def test_browser_studio_reloads_the_form_after_a_stale_clear(self) -> None:
        self.check_stale_clear_form("stale")

    @unittest.skipUnless(shutil.which("firefox"), "Firefox is required for browser checks")
    def test_browser_studio_refreshes_bands_after_a_reassigned_clear(self) -> None:
        self.check_stale_clear_form("reassign")

    @unittest.skipUnless(shutil.which("firefox"), "Firefox is required for browser checks")
    def test_browser_studio_keeps_empty_words_actions_disabled_after_a_stale_clear(self) -> None:
        self.check_stale_clear_form("empty")

    @unittest.skipUnless(shutil.which("firefox"), "Firefox is required for browser checks")
    def test_browser_studio_keeps_clear_disabled_after_a_failed_refresh(self) -> None:
        self.check_stale_clear_form("failure")

    @unittest.skipUnless(shutil.which("firefox"), "Firefox is required for browser checks")
    def test_browser_studio_releases_a_retained_clear_form_after_refresh(self) -> None:
        self.check_stale_clear_form("retained")

    @unittest.skipUnless(shutil.which("firefox"), "Firefox is required for browser checks")
    def test_browser_studio_retries_the_signed_clear_after_a_lost_reply(self) -> None:
        self.check_stale_clear_form("lost-reply")

    @unittest.skipUnless(shutil.which("firefox"), "Firefox is required for browser checks")
    def test_browser_studio_clear_stops_after_one_lost_reply_retry(self) -> None:
        self.check_stale_clear_form("lost-twice")

    @unittest.skipUnless(shutil.which("firefox"), "Firefox is required for browser checks")
    def test_browser_studio_applies_the_latest_of_two_snapshot_replies(self) -> None:
        self.check_studio_snapshot_order()
        with (self.subTest(response="delta"), tempfile.TemporaryDirectory(dir=self.root) as folder,
              patch.dict(os.environ, {"SHOWRUNNER_STATE_DIR": folder})):
            self.check_studio_delta_refresh("firefox")

    @unittest.skipUnless(shutil.which("firefox"), "Firefox is required for browser checks")
    def test_browser_studio_save_invalidates_an_earlier_snapshot(self) -> None:
        self.check_studio_snapshot_order(save=True)

    @unittest.skipUnless(shutil.which("firefox"), "Firefox is required for browser checks")
    def test_studio_answer_keeps_its_state_after_a_delayed_refresh(self) -> None:
        root = self.root / "reviews"
        item = self.studio_team_question()
        exchange, = item.filed_exchanges
        before = self.render_card_fixture(root, include_counts=False).decode()
        snapshot = review_page.build_snapshot(root)
        card = complete_studio_detail(snapshot.body(exchange.source_key, view=review_page.ReviewBodyView.STUDIO_INLINE,
                                                    studio_item=f"{MORTY.id}/{item.id}").decode())
        fields = dict(re.findall(r'name="(row|token|revision)" value="([^"]+)"', card))
        words = "Use the wide layout."
        _ = review_page.submit(root, urlencode({**fields, "outcome": "answer", "feedback": words}),
                               change_page.DeliveryStatus(root), snapshot=snapshot)
        after = self.render_card_fixture(root, include_counts=False).decode()
        self.check_studio_save_with_delayed_refresh(before, after, "answer",
                                                   {"answer": words, "words_saved": True, "detail_closed": True},
                                                   card=card)

    @unittest.skipUnless(shutil.which("firefox"), "Firefox is required for browser checks")
    def test_studio_mark_read_keeps_its_state_after_a_delayed_refresh(self) -> None:
        root = self.root / "reviews"
        item = self.add("Check the result")
        with patch.object(change_page, "send_question", return_value=question_outcome()):
            list_page.deliver(list_page.submit(root, urlencode(self.fields(item, "question", words="Does it fit?"))))
        item = the_list.update(MORTY.id, item.id, {"latest_status": "The tests passed."}, source="morty")
        before = self.render_card_fixture(root, include_counts=False).decode()
        _, state = list_page.save_action(root, urlencode(self.fields(item, "read")), include_detail=True)
        assert state is not None
        self.assertEqual((state["waiting_for_answer"], state["unread"]), ("true", "false"))
        after = self.render_card_fixture(root, include_counts=False).decode()
        self.check_studio_save_with_delayed_refresh(before, after, "read", {"words_saved": True, **state})

    def check_studio_save_with_delayed_refresh(self, before: str, after: str, action: str,
                                               receipt: dict[str, object], *, card: str = "") -> None:
        before = re.sub(r'data-refresh-seconds="[^"]+"', 'data-refresh-seconds="0"', before, count=1)
        probe = r"""<script>
(async()=>{
 const {action,before,after,receipt,card}=FIXTURE;
 const failures=[],nativeFetch=window.fetch.bind(window);
 const save=Promise.withResolvers(),freshRead=Promise.withResolvers(),staleReads=[];
 const row=()=>document.querySelector('[data-list-item][data-number="1"]');
 const saved=()=>action==='answer' ? row()?.dataset.agentQuestion!=='true' : row()?.dataset.unread==='false';
 let posted=false,saveConfirmed=false,freshReads=0;
 window.fetch=(url,options)=>{
  if(options?.method==='POST'){
   posted=true;
   return save.promise;
  }
  const target=new URL(url,location.href);
  if(target.searchParams.has('body')) return Promise.resolve(new Response(card));
  if(target.pathname!==location.pathname) return nativeFetch(url,options);
  if(!saveConfirmed) return new Promise(resolve=>staleReads.push(resolve));
  freshReads++;
  if(action==='read') return freshRead.promise;
  return Promise.resolve(new Response(after));
 };
 try{
  if(saved()) throw new Error('The item must start in its earlier state.');
  const original=row();
  original.querySelector('.list-toggle').click();
  const button=()=>recordDetails(original).querySelector('button[value="'+action+'"]');
  await studioUntil(button,'The action must be available.');
  const form=button().form;
  if(action==='answer'){
   form.elements.feedback.value=receipt.answer;
   form.elements.feedback.dispatchEvent(new Event('input',{bubbles:true}));
  }
  studioRefresh();
  await studioUntil(()=>staleReads.length===1,'The refresh must start before the save.');
  button().click();
  await studioUntil(()=>posted,'The save must start.');
  studioRefresh();
  await studioUntil(()=>staleReads.length===2,'The refresh must start during the save.');
  saveConfirmed=true;
  save.resolve(Response.json(receipt));
  const settled=()=>action==='answer' ? !recordIsOpen(original) : !form.dataset.sending;
  await studioUntil(()=>saved() && settled(),'The save must change the item state.');
  await Promise.all(staleReads.map(resolve=>{
   const read=Promise.withResolvers();
   resolve({ok:true,text:async()=>{read.resolve();return before;}});
   return read.promise;
  }));
  await new Promise(resolve=>requestAnimationFrame(()=>requestAnimationFrame(resolve)));
  if(!saved()) throw new Error('The delayed refresh restored the state before '+action+'.');
  if(action==='read'){
   await studioUntil(()=>freshReads===1,'The page must read again after the save.');
   freshRead.resolve(new Response(after));
  }
 }catch(error){failures.push(String(error));}
 await nativeFetch('/results',{method:'POST',body:JSON.stringify(failures)});
})();
</script>"""
        fixture = {"action": action, "before": before, "after": after, "receipt": receipt, "card": card}
        self.check_studio_probe(before, probe.replace("FIXTURE", json.dumps(fixture).replace("<", r"\u003c")))

    @unittest.skipUnless(shutil.which("firefox"), "Firefox is required for browser checks")
    def test_browser_studio_make_after_reassignment_refreshes_the_band_and_flag(self) -> None:
        self.check_studio_make_snapshot()

    @unittest.skipUnless(shutil.which("firefox"), "Firefox is required for browser checks")
    def test_browser_studio_lost_make_words_reply_refreshes_the_band_on_readback(self) -> None:
        self.check_studio_make_snapshot(lost_reply=True)

    @unittest.skipUnless(shutil.which("firefox"), "Firefox is required for browser checks")
    def test_browser_waiting_item_shows_the_full_panel(self) -> None:
        blocker = self.add("Wait for the guard tests", number=256)
        item = self.add("Check design changes", marks=frozenset({the_list.ItemMark.NEEDS_ME}), number=262)
        root = self.root / "reviews"
        status = change_page.DeliveryStatus(root)
        item = the_list.update(MORTY.id, item.id, {
            "blocked_by": (the_list.ItemDependency(blocker.number, "The guard tests pass."),),
        }, source="morty")
        with patch.object(change_page, "send_question", return_value=question_outcome()):
            list_page.deliver(list_page.submit(root, urlencode(
                self.fields(item, "question", words="What does item 548 have to do with this one?")), status))
        waiting = replace(the_list.load(MORTY.id, item.id), related_to=(548,), unread_since=NOW)
        waiting = replace(waiting, questions=tuple(replace(question, question_id="Q6", asked_at=NOW.isoformat())
                                                   for question in waiting.questions))
        with (patch.object(list_page, "records", return_value=[list_page.ListRecord(MORTY.id, waiting)]),
              patch.object(list_question_delivery, "question_visibility", return_value=list_question_delivery.WaitingForAnswer())):
            markup = self.render_card_fixture(root, include_counts=False, status=status).decode()
        probe = r'''<script>
(async()=>{
 const failures=[],check=(ok,message)=>{if(!ok) failures.push(message);};
 const row=document.querySelector('[data-number="262"]');
 row.querySelector('.list-toggle').click();
 const panel=recordDetails(row);
 const visible=selector=>Boolean(panel.querySelector(selector)?.getClientRects().length);
 check(visible('[data-waiting-note]') && panel.querySelector('[data-waiting-note]').textContent==='morty will answer.',
  'The panel names the person who will answer.');
 check(visible('[data-question="Q6"]'),'The panel shows the waiting question.');
 check(panel.querySelector('[data-linked-items] [data-list-linked-card]')?.textContent==='#548 not found',
  'The panel shows the related item link.');
 check(panel.querySelector('.item-links:not([data-linked-items])')?.textContent.includes('The guard tests pass.'),
  'The panel shows the blocking condition.');
 check(panel.querySelectorAll('[data-feedback-form]').length===1,'The panel has one action form.');
 for(const selector of ['textarea[name="words"]','[value="question"]','[value="tell"]','[value="read"]',
  '[data-later-toggle]','[value="remove"]','[value="top"]']){
  check(visible(selector),'The waiting panel shows '+selector+'.');
 }
 await fetch('/results',{method:'POST',body:JSON.stringify(failures)});
})();
</script>'''
        self.check_studio_probe(markup, probe)

    @unittest.skipUnless(shutil.which("firefox"), "Firefox is required for browser checks")
    def test_list_tag_editor_saves_on_a_waiting_row_with_feedback_actions(self) -> None:
        item = self.add("Wait for an answer", number=1)
        root = self.root / "reviews"
        with patch.object(change_page, "send_question", return_value=question_outcome()):
            delivery = list_page.submit(root, urlencode(self.fields(item, "question", words="What changed?")))
            list_page.deliver(delivery)
        waiting = the_list.load(MORTY.id, item.id)
        # An item with no active producer has no Make top priority action.
        entries = [list_page.ListRecord(MORTY.id, replace(waiting, number=number, producer=staff.StaffId("missing")))
                   for number in range(1, 321)]
        with (patch.object(list_page, "records", return_value=entries),
              patch.object(list_question_delivery, "question_visibility", return_value=list_question_delivery.WaitingForAnswer())):
            markup = self.render_card_fixture(root, include_counts=False).decode()
        self.assertEqual(markup.count('data-waiting-for-answer="true"'), 320)
        self.assertEqual(markup.count('name="token"'), 320)
        _ = staff.set_producer_top_item(waiting.producer, staff.TopItem(waiting.number))
        self.check_open_list_tag_editor(r"""
 await wait(()=>recordDetails(row()).querySelector('[data-feedback-form] textarea[name="words"]'));
 const detail=recordDetails(row());
 check(detail.querySelector('[data-feedback-form] textarea[name="words"]'),'The waiting item has feedback controls.');
 enter('waiting tag');
 await wait(()=>tags().join()==='waiting tag');
 const requests=performance.getEntriesByType('resource').filter(entry=>
  new URL(entry.name).searchParams.has('tag-fields'));
 check(requests.length===0,'The tag editor reuses the signed fields from the shared form.');
""")
        self.assertEqual(the_list.load(MORTY.id, item.id).tags, (the_list.Tag("waiting tag"),))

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
 const row=document.querySelector('[data-list-item]');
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
  link.click();
  const frame=dialog.querySelector('iframe');
  await new Promise(resolve=>frame.addEventListener('load',resolve,{once:true}));
  const view=frame.contentWindow,card=frame.contentDocument,form=card.querySelector('[data-review-form]');
  const toast=()=>top.document.querySelector('[data-send-undo]');
  const hold='a'.repeat(24);
  view.fetch=async(url)=>{
   if(url.endsWith('/undo')) return view.Response.json({outcome:'undone'});
   if(url.endsWith('/'+hold)) return view.Response.json({reason:'The test save failed.'},{status:503});
   return view.Response.json({hold,seconds:30},{status:202,headers:{'X-Send-Hold':'held'}});
  };
  const words='Keep these words.';
  form.elements.feedback.value=words;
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
   const message=undo ? 'Undone. Edit and send again.' : 'Not saved: The test save failed.';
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
    def test_linked_response_stays_open_until_the_undo_toast_shows(self) -> None:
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
  let releaseHold;
  view.fetch=url=>String(url).endsWith('/undo') ? Promise.resolve(view.Response.json({outcome:'undone'})) :
   new Promise(resolve=>{releaseHold=()=>resolve(view.Response.json({hold:'a'.repeat(24),seconds:30},
    {status:202,headers:{'X-Send-Hold':'held'}}));});
  form.elements.feedback.value=words;
  form.requestSubmit(form.querySelector('[value="question"]'));
  await until(()=>releaseHold,'The follow-up did not request a hold.');
  check(dialog.open && !frame.hidden && !toast(),'The List dialog stays open until the hold response.');
  releaseHold();
  await until(()=>toast()?.querySelector('button'),'The Undo toast did not show.');
  check(!dialog.open && frame.hidden && toast().querySelector('span').textContent==='Sent to sdlc.',
   'The List dialog closes when the toast names the owner.');
  toast().querySelector('button').click();
  await until(()=>dialog.open && !frame.hasAttribute('data-saving'),'Undo did not reopen the Response.');
  check(!frame.hidden && form.elements.feedback.value===words,'Undo returns the same Response and words.');
 }catch(error){failures.push(String(error));}
 await fetch('/results',{method:'POST',body:JSON.stringify(failures)});
})();
</script>'''
        page = page.replace(b"</body>", probe + b"</body>", 1)
        self.assertEqual(window_probe_results(
            {list_page.PAGE_PATH: page, list_page.STUDIO_CARD_PATH: card}, list_page.PAGE_PATH, "firefox"), [[]])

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
  view.fetch=(_url,options)=>{
   const sent=new view.Headers(options?.headers).get('X-Review-Save-Attempt');
   if(sent) attempt=sent;
   return Promise.reject(new TypeError('Connection lost.'));
  };
  form.elements.feedback.value=words;
  form.requestSubmit(form.querySelector('[value="read"]'));
  await until(()=>!frame.hasAttribute('data-saving') && dialog.open,'The unresolved card did not return.');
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
        waiting = investigation.file(OWNER.id, "Check the waiting review", "Check the waiting review",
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
        destination = "/proof" + console.place_query("studio", list_place) + "&" + urlencode({"at.review": review_place})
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
 check(!dialog.querySelector('iframe'),'List loads no card before a click.');
 for(const cell of doc.querySelectorAll('.record-id')){
  if(cell.closest('tbody').hidden) continue;
  check(win.getComputedStyle(cell).whiteSpace==='nowrap','The ID cell does not wrap.');
 }
 await animationFrames(win);
 const listURL=win.location.href,historyLength=history.length;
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
 const waitingTop=waitingRow.getBoundingClientRect().top;
 // A phone shows the card full screen, and the List reflows under it at the full width.
 const reflows=matchMedia('(max-width:680px)').matches;
 check(dialog.open && waitingCard.querySelector('[data-key="'+waitingKey+'"][data-state="Waiting"]'),
  'The summary opens the linked Waiting card.');
 check(heading()==='Item 113 · Check the linked reviews that are waiting',
  'The window heading names the item number and title.');
 check(win.recordIsOpen(waitingRow),'The summary opens its item behind the window.');
 check(waitingCard.querySelector('.review-box-meta').textContent.includes('The owner checks the error.'),
  'The metadata shows the Waiting reason.');
 check(!waitingCard.querySelector('[data-review-body] section').getClientRects().length,
  'The body hides the section that repeats the title.');
 dialog.querySelector('button').click();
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
 let readyLink=link('sdlc/C1');
 const ready=await readCard(readyLink);
 await animationFrames(win);
 check(ready.querySelector('[data-review-body]').textContent.includes('Open the linked change.'),'The open card shows the Review body.');
 const form=ready.querySelector('[data-review-form]');
 check(!!form.querySelector('[value="works"]') && !!form.querySelector('[value="feedback"]') &&
  !!form.querySelector('[data-later-toggle]'),'The card shows the Review actions.');
 const head=ready.querySelector('.review-box-header'),body=ready.querySelector('.review-box-scroll');
 const foot=form.closest('footer'),panel=body.querySelector('.review-panel');
 check(head.querySelector('h1').textContent===expectedTitle && !ready.querySelector('.list-row'),
  'The header shows the full title without a table row.');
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
 const columns=ready.defaultView.getComputedStyle(panel).gridTemplateColumns.split(' ').length;
 check(columns===(ready.defaultView.innerWidth<800 ? 1 : 2),'The card changes columns at 800 pixels.');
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
  const tallFoot=tall.querySelector('.review-box-footer'),title=box.querySelector('h1');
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
  check(entries.some(entry=>entry[0]===waitingKey) && entries.every(entry=>entry[0]!=='sdlc/C2'),
   'The Review index includes the Waiting card and excludes the Done card.');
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
  let releaseCounts,countsStarted;
  const heldCounts=new Promise(resolve=>{releaseCounts=resolve;});
  const readingCounts=new Promise(resolve=>{countsStarted=resolve;});
  win.fetch=async(url,options)=>{
   if(String(url).includes('?counts=')){countsStarted();await heldCounts;}
   return fetchBeforeReturn(url,options);
  };
  document.querySelector('.nav-entry[data-page="studio"]').click();
  await readingCounts;
  check(doc.querySelector('[data-list]')!==listBeforeReturn && row()===beforeReturn && win.recordIsOpen(row()),
   'The List refreshes and keeps the open row node while it reads links.');
  check(draft.querySelector('[name=feedback]').value==='Keep this draft when I switch tabs.',
   'The draft is still available on the List.');
  const retainedLink=link('sdlc/C1');
  close.click();
  check(!dialog.open && retainedLink && doc.activeElement===retainedLink,
   'Close focuses the retained link while the List loads its links.');
  releaseCounts();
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
  savedWindow.fetch=(_url,options)=>Promise.resolve(savedWindow.Response.json({
   answer:'works',words_saved:Boolean(options.body.get('feedback').trim()),detail_unavailable:true}));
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
  let undoRequests=0,sendReads=0;
  const hold='/send-hold/'+'a'.repeat(24);
  cardWin.fetch=async(url,options)=>{
   if(url===hold+'/undo'){
    undoRequests++;
    return cardWin.Response.json({outcome:'undone'});
   }
   if(url===hold){
    sendReads++;
    return cardWin.Response.json({reason:'The test save failed.'},{status:503});
   }
   if(url===cardWin.location.pathname && options?.method==='POST' && ++reviewPosts<=2){
    return cardWin.Response.json({hold:'a'.repeat(24),seconds:30},{status:202,headers:{'X-Send-Hold':'held'}});
   }
   return fetchCard(url,options);
  };
  const words='Keep these words through the failure and conflict.';
  formInCard().elements.feedback.value=words;
  submit('feedback');
  check(!dialog.open && sendingFrame.isConnected,'Send closes the modal and keeps the card frame.');
  const toast=()=>document.querySelector('[data-send-undo]');
  await changed(document.body,()=>toast()?.querySelector('button'),'the Review Undo toast shows');
  check(!dialog.open && toast().parentElement.parentElement===document.body,'The toast shows on the available page.');
  check(toast().querySelector('span').textContent==='Sent to sdlc.','The toast names the linked card owner.');
  const other=await readCard(link('sdlc/C2'));
  check(dialog.open && other.querySelector('[data-state="Done"]') && sendingFrame.hidden,
   'A second card opens while the send waits.');
  close.click();
  toast().querySelector('button').click();
  await changed(dialog,()=>dialog.open && !close.disabled,'Undo reopens the card');
  check(undoRequests===1 && sendReads===0 && status()==='Undone. Edit and send again.' &&
   formInCard().elements.feedback.value===words && card.activeElement===formInCard().elements.feedback,
   'Undo restores the card and focuses its draft.');
  submit('feedback');
  await changed(document.body,()=>toast()?.querySelector('button'),'the next Review Undo toast shows');
  toast().getAnimations()[0].finish();
  await changed(dialog,()=>dialog.open && !close.disabled,'the refusal reopens the card');
  check(status()==='Not saved: The test save failed.','The failure remains visible.');
  check(sendReads===1 && formInCard().elements.feedback.value===words,'Failure restores the card and its words.');
  await checkReviewCardConflict(card,'short',check,advance);
  delayRefresh=true;
 }
 const before=row(),listBefore=doc.querySelector('[data-list]');
 const refreshed=new Promise((resolve,reject)=>{
  const notice=card.querySelector('[data-review-card-notice]');
  const saveObserver=new card.defaultView.MutationObserver(()=>{
   if(notice.textContent.startsWith('Not saved:')){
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
  submit('works');
  check(reviewPosts===4,'The saving form sends no second POST during the refresh.');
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
</script>'''.replace('WAITING_KEY', json.dumps(waiting_key)).replace('CONFLICT_CHECK', REVIEW_CARD_CONFLICT_CHECK).replace(
            'REVIEW_TITLE', json.dumps(title)).replace('TALL_TITLE', json.dumps("\n".join(tall_title)))
        standalone_probe = '<script>' + REVIEW_CARD_CONFLICT_CHECK + r'''
document.addEventListener('DOMContentLoaded',async()=>{
 const failures=[];
 try{
  if(!document.querySelector('.review-box [data-review-form]')) throw new Error('The checked Review card has no form.');
  await checkReviewCardConflict(document,'standalone',(ok,text)=>{if(!ok) failures.push(text);},async()=>{
   if(!(await fetch('/advance-overlay',{method:'POST'})).ok) throw new Error('The source change could not be updated.');
  });
 }catch(error){failures.push(String(error));}
 await fetch('/results',{method:'POST',body:JSON.stringify(failures)});
},{once:true});
</script>'''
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
                _ = listing.write_text(initial)
                browser_root = root / size.replace(",", "x")
                results: list[list[str]] = []
                complete = threading.Event()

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
                            _ = listing.write_text(initial.replace('Open the linked change.',
                                'The source changed while the card was open.'))
                            self.json_response(200, {})
                            return
                        if self.path == "/results":
                            results.append(cast(list[str], json.loads(self.rfile.read(int(self.headers['Content-Length'])))))
                            self.json_response(200, {})
                            complete.set()
                            return
                        super().do_POST()

                with (patch.dict(os.environ, {"REVIEW_LINKS_ROOT": str(browser_root)}),
                      patch.object(time, "time", return_value=now.timestamp()),
                      patch.object(serve, "ReviewLinksHandler", Probe),
                      patch.object(serve, "loaded_module_stamps", return_value={}),
                      patch.object(serve, "tailscale_ip", return_value="127.0.0.1"),
                      patch.object(change_page, "recover_pending"), patch.object(list_page, "recover_pending"),
                      patch.object(change_page, "deliver"), patch.object(change_review, "_commit"),
                      patch.object(change_page, "feature_review_id", return_value=""),
                      patch.object(change_review, "lists_directory", return_value=self.root),
                      patch.object(staff, "snapshot", return_value=members),
                      patch.object(list_page, "counts_strip", return_value=""),
                      started_review_server(("127.0.0.1", 0), browser_root, initialize_review=True) as server):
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
                            route = review_page.card_url("sdlc/C1") + "&standalone-proof=1"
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
                            with self.firefox().page(url, width, height, dark=True):
                                self.assertTrue(complete.wait(35), "The browser must report the overlay results.")
                    finally:
                        complete.set()
                        server.shutdown()
                        thread.join(5)
                self.assertEqual(results, [[]])
                if size in ("1440,1000", "600,900"):
                    reviewed = {row["#"]: row["Verdict"] for row in change_review.review_snapshot(listing).reviewed}
                    self.assertIn("works", reviewed["C1"].casefold())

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
            the_list.ItemDependency(30, "The blocker is complete."),)}, source="morty")
        records = list_page.records(include_closed=True)
        for index, entry in enumerate(records):
            if entry.item.id == source.id:
                dependencies = (*entry.item.blocked_by, the_list.ItemDependency(29, "Check the closed blocker."),
                                the_list.ItemDependency(99, "Check the missing blocker."),
                                the_list.ItemDependency(2, "Check item 2."),
                                the_list.ItemDependency(31, "Check item 31."))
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
                            url = "/console/" + console.place_query("list", old_place)
                        else:
                            url = "/console/" + console.place_query("studio", place)
                        destination = f'http://127.0.0.1:{server.server_port}{url}&number={number}&case={case}'
                        if case == "proof" and proof:
                            result = self.firefox_view(destination, Path(proof), 1440, 1100, complete, dark=True)
                            self.assertEqual(result.returncode, 0, result.stderr)
                        else:
                            with self.firefox().page(destination, 1440, 1100, dark=True):
                                self.assertTrue(complete.wait(30), "The browser must report the result of the link click.")
                        self.assertEqual(results, [[]])
            finally:
                complete.set()
                server.shutdown()
                thread.join(5)

    @unittest.skipUnless(shutil.which("firefox"), "Firefox is required for browser checks")
    def test_owner_and_tag_filters_share_fuzzy_selection(self) -> None:
        for number, owner, tags in (
                (1, OTHER.id, ("keyboard", "review flow")), (2, OTHER.id, ("review flow",)),
                (3, OWNER.id, ("keyboard", "efficiency"))):
            item = self.add(f"Item {number}", number=number, owner=owner)
            for tag in tags:
                _ = the_list.add_tag(MORTY.id, item.id, the_list.Tag(tag), source="morty")
        markup = self.render_card_fixture(self.root / "reviews", include_counts=False).decode()
        probe = r"""<script>
const failures=[];
const check=(ok,message)=>{if(!ok) failures.push(message);};
try{
 const owner=document.querySelector('#list-owner-type'),tag=document.querySelector('#list-tag-search');
 const type=(input,text)=>{input.value=text;input.dispatchEvent(new Event('input',{bubbles:true}));};
 const menu=input=>input.nextElementSibling;
 const options=input=>[...menu(input).querySelectorAll('[role=option]')];
 const selected=input=>input.previousElementSibling.querySelectorAll('[data-value-pill]');
 const visible=()=>[...document.querySelectorAll('[data-list-item]:not([hidden])')].map(row=>row.dataset.number).sort().join();
 const press=(input,key)=>input.dispatchEvent(new KeyboardEvent('keydown',{key,bubbles:true,cancelable:true}));
 owner.focus();type(owner,'bld');
 check(options(owner).length===1 && options(owner)[0].querySelectorAll('mark').length===3,
       'The owner menu marks a fuzzy match.');
 press(owner,'Enter');
 check(visible()==='1,2' && selected(owner).length===1 && !menu(owner).matches(':popover-open'),
       'Enter selects one owner.');
 tag.focus();type(tag,'rvw');
 options(tag)[0].click();
 type(tag,'kybd');press(tag,'Enter');
 check(visible()==='1' && selected(tag).length===2 && menu(tag).matches(':popover-open'),
       'The tag menu applies both tags and stays open.');
 press(tag,'Escape');
 check(!menu(tag).matches(':popover-open') && document.activeElement===tag,
       'Escape closes the suggestions and keeps focus.');
 selected(tag)[0].querySelector('button').click();
 selected(tag)[0].querySelector('button').click();
 selected(owner)[0].querySelector('button').click();
 check(visible()==='1,2,3' && !selected(owner).length && !selected(tag).length,
       'The remove buttons clear both filters.');
}catch(error){failures.push(String(error));}
void fetch('/results',{method:'POST',body:JSON.stringify(failures)});
</script>"""
        self.assertEqual(self.firefox_probe(markup.replace("</body>", probe + "</body>").encode()), [[]])

    @unittest.skipUnless(shutil.which("firefox"), "Firefox is required for browser checks")
    def test_browser_keeps_the_first_paint_rows_and_chip_counts_for_query_filters(self) -> None:
        upper, lower = "\u1c89", "\u1c8a"
        smile = "\U0001f642"
        for number, character, owner, tags in (
                # Item 941 caps an item at three tags, so item 4 holds the replacement-character tag.
                (1, upper, OWNER.id, ("alpha", "shared", smile)), (2, lower, OWNER.id, ("alpha",)),
                (3, upper, OTHER.id, ("beta", "shared")), (4, upper, OWNER.id, ("a\ufffdb",))):
            item = self.add(f"Check \0 {character}", owner=owner, number=number)
            for tag in tags:
                _ = the_list.add_tag(MORTY.id, item.id, the_list.Tag(tag), source="morty")
            if number != 4:
                _ = the_list.park(MORTY.id, item.id, the_list.ParkUntilDelivered.DELIVERED, source="nate")
            if number == 3:
                _ = the_list.mark_read(MORTY.id, item.id, source="nate")
        query = urlencode({"show": "parked", "owner": OWNER.id, "q": f"CHECK \0 {upper}"})
        fragment = urlencode({"show": "working", "owner": OTHER.id, "q": "unmatched"})
        key_query = urlencode({"show": "working", "key": f"{MORTY.id}/L4"})
        key_fragment = urlencode({"key": f"{MORTY.id}/L1"})
        owner_query = urlencode({"owner": OWNER.id})
        tag_query = urlencode({"tag": json.dumps(["alpha", "shared", smile, "a\u0000b", "a\ud800b"])})
        tag_fragment = urlencode({"tag": json.dumps(["beta"])})
        numbers = ["1", "2"] if search_fold.fold(upper) == search_fold.fold(lower) else ["1"]
        # Old links can still name the retired Unread only filter; it no longer filters rows.
        retired_unread = "show=unread&unread=1"
        all_rows = ["1", "2", "3", "4"]
        before = r'''<script>
const [address,firstRows,loadedRows,allCount,firstTags]=CASE;
history.replaceState(null,'',address);
const snapshot=()=>({
 rows:[...document.querySelectorAll('[data-list-item]:not([hidden])')].map(row=>row.dataset.number).sort(),
 chips:[...document.querySelectorAll('[data-filter-count]')].map(chip=>
  [chip.id,chip.dataset.filterCount,chip.getAttribute('aria-pressed')]),
 tags:[...document.querySelectorAll('[data-picker="tag"] [data-value-pill]')].map(pill=>pill.dataset.valuePill),
});
const firstPaint=snapshot();
</script>'''
        after = r'''<script>
const failures=[];
const check=(ok,message)=>{if(!ok) failures.push(message);};
const loaded=snapshot();
check(JSON.stringify(firstPaint.rows)===JSON.stringify(firstRows),'The server shows the matching rows.');
check(JSON.stringify(loaded.rows)===JSON.stringify(loadedRows),'Script start shows the matching rows.');
if(firstTags)
 check(JSON.stringify(firstPaint.tags)===JSON.stringify(firstTags),'The server shows the expected tag selection.');
if(JSON.stringify(firstRows)===JSON.stringify(loadedRows))
 check(JSON.stringify(firstPaint)===JSON.stringify(loaded),'Script start keeps the rows and chip counts: '+
  JSON.stringify(loaded.chips.filter((chip,index)=>JSON.stringify(chip)!==JSON.stringify(firstPaint.chips[index]))));
check(document.querySelector('#filter-show-all').dataset.filterCount===String(allCount),'The All chip has the expected count.');
const row=document.querySelector('[data-number="1"]');
check(JSON.parse(row.dataset.sortValues)[4].includes('\0'),'The Item sort key keeps the null character.');
void fetch('/results',{method:'POST',body:JSON.stringify(failures)});
</script>'''
        script = "<script>" + list_page.SCRIPT
        for server_query, browser_fragment, first_rows, loaded_rows, all_count in (
                ("", "", all_rows, all_rows, 4),
                (query, fragment, numbers, numbers, len(numbers) + 1),
                (query, fragment + "&unread=1", numbers, numbers, len(numbers) + 1),
                ("unread=1", "show=unread", all_rows, all_rows, 4),
                ("show=parked", retired_unread, ["1", "2", "3"], ["1", "2", "3"], 4),
                ("", retired_unread, all_rows, all_rows, 4),
                ("show=unread", "", all_rows, all_rows, 4),
                (retired_unread, "unread=1", all_rows, all_rows, 4),
                (key_query, key_fragment, ["4"], ["4"], 1),
                (owner_query, "", ["1", "2", "4"], ["1", "2", "4"], 3),
                (tag_query, tag_fragment, ["1"], ["1"], 1),
        ):
            with self.subTest(query=server_query, fragment=browser_fragment):
                address = ("?" + server_query if server_query else "") + ("#" + browser_fragment if browser_fragment else "")
                first_tags = ["alpha", "shared", smile] if server_query == tag_query else []
                case = json.dumps((address, first_rows, loaded_rows, all_count, first_tags))
                markup = self.render_card_fixture(self.root / "reviews", include_counts=False, query=server_query).decode()
                page = markup.replace(script, before.replace("CASE", case) + script, 1)
                page = page.replace("</body>", after + "</body>", 1)
                self.assertEqual(self.firefox_probe(page.encode()), [[]])

    @unittest.skipUnless(shutil.which("firefox"), "Firefox is required for browser checks")
    def test_browser_preserves_staff_ids_in_query_filters(self) -> None:
        owner, producer = staff.StaffId("o\ra"), staff.StaffId("p\rb")
        for number, owner_id, producer_id in (
            (1, owner, producer), (2, owner, staff.StaffId("p%0Db")), (3, staff.StaffId("o%0Da"), producer),
        ):
            item = self.add(f"Check item {number}", owner=owner_id, number=number)
            _ = self.assign_legacy_producer(item, producer_id)
        before = r'''<script>
history.replaceState(null,'',ADDRESS);
const visible=()=>[...document.querySelectorAll('[data-list-item]:not([hidden])')]
 .map(row=>row.dataset.number).sort().join();
const firstPaint=visible();
</script>'''

        def check_query(query: str, after: str) -> None:
            markup = self.render_card_fixture(self.root / "reviews", include_counts=False, query=query).decode()
            script = "<script>" + list_page.SCRIPT
            start = before.replace('ADDRESS', json.dumps(f"?{query}"))
            page = markup.replace(script, start + script, 1).replace("</body>", after + "</body>", 1)
            self.assertEqual(self.firefox_probe(page.encode()), [[]])

        after = r'''<script>
const failures=[],check=(ok,message)=>{if(!ok) failures.push(message);};
const chip=(name,selection)=>document.querySelector('[data-filter-row="'+name+'"] '+selection);
check(firstPaint==='1' && visible()===firstPaint,'Both filters keep the first paint row.');
const ownerChip=chip('owner','[aria-pressed="true"]'),producerChip=chip('producer','[aria-pressed="true"]');
check(ownerChip.dataset.filterCount==='1' && producerChip.dataset.filterCount==='1',
 'Both selected chips show one matching row.');
chip('owner','[data-filter-value="all"]').click();
check(visible()==='1,3','The producer filter keeps its carriage return.');
ownerChip.click();
chip('producer','[data-filter-value="all"]').click();
check(visible()==='1,2','The owner filter keeps its carriage return.');
producerChip.click();
const place=new URLSearchParams(location.hash.slice(1));
check(visible()==='1' && place.get('owner')==='o\ra' && place.get('producer')==='p\rb',
 'The selected chips write the original IDs to the address.');
void fetch('/results',{method:'POST',body:JSON.stringify(failures)});
</script>'''
        with self.subTest(filter="staff"):
            check_query(urlencode({"owner": owner, "producer": producer}), after)

        keeper = staff.StaffId("k\r1")
        item = the_list.add(MORTY.id, "Check the linked item", owner=OTHER.id, number=4,
                            source="nate", changes={"state": the_list.ItemState.WORKING})
        record = (the_list.folder(MORTY.id) / f"{item.id}.md").read_bytes()
        # Only morty's folder allocates numbers, so give each legacy keeper its own copy of L4.
        for keeper_id in (keeper, staff.StaffId("k%0D1")):
            folder = the_list.folder(keeper_id)
            folder.mkdir(parents=True, exist_ok=True)
            _ = (folder / f"{item.id}.md").write_bytes(record)
        (the_list.folder(MORTY.id) / f"{item.id}.md").unlink()
        key = f"{keeper}/L4"
        after = r'''<script>
const failures=[],check=(ok,message)=>{if(!ok) failures.push(message);};
const row=document.querySelector('[data-list-item]:not([hidden])');
const working=document.querySelector('[data-filter-row="show"] [aria-pressed="true"]');
check(firstPaint==='4' && visible()===firstPaint,'The key filter keeps the first paint row.');
check(row?.dataset.key===KEY && working.dataset.filterCount==='1',
 'The selected row keeps its original key and the Working chip counts one row.');
row?.querySelector('.list-toggle').click();
const place=new URLSearchParams(location.hash.slice(1));
check(place.get('item')===KEY && place.getAll('key').join()===KEY,
 'The selected row writes the original key to the address.');
void fetch('/results',{method:'POST',body:JSON.stringify(failures)});
</script>'''.replace('KEY', json.dumps(key))
        with self.subTest(filter="key"):
            check_query(urlencode({"show": "working", "key": key}), after)

    @unittest.skipUnless(shutil.which("firefox"), "Firefox is required for this browser test")
    def test_browser_next_step_fences_keep_each_copy_button_with_its_code(self) -> None:
        label = "Run this command:\n\n"
        first = 'printf "<x> & y"'
        second = "printf z"
        example = "Example\n\n" + label + first
        lf_cases = (
            (f"{label}```sh\n```\n```sh\n{first}\n```", ["", first]),
            (f"{label}```sh\n{first}\n```\n```sh\n{second}\n```", [first, second]),
            (f"```text\n{example}\n```", [example]),
        )
        cases = lf_cases + tuple((source.replace("\n", "\r\n") + ending, codes)
                                for source, codes in lf_cases for ending in ("", "\r\n"))
        sections = "".join(
            "<section>" + list_page.ListProgress("", NOW, source, "", True).next_step_html() + "</section>"
            for source, _ in cases
        )
        probe = r'''
const failures=[];
const expected=EXPECTED_CODES;
const copied=[];
Object.defineProperty(navigator,'clipboard',{value:{writeText:async text=>{copied.push(text);}}});
for(const [index,section] of [...document.querySelectorAll('section')].entries()){
 const start=copied.length;
 for(const button of section.querySelectorAll('[data-copy-code]')) button.click();
 const codes=copied.slice(start);
 if(JSON.stringify(codes)!==JSON.stringify(expected[index]))
  failures.push('Unexpected code for case '+index+': '+JSON.stringify(codes));
 if(section.querySelector('.list-command')) failures.push('Unexpected Studio command for case '+index);
}
void fetch('/results',{method:'POST',body:JSON.stringify(failures)});
'''.replace("EXPECTED_CODES", json.dumps([codes for _, codes in cases]))
        page = f"<!doctype html><meta charset=utf-8>{sections}<script>{page_frame.COPY_SCRIPT}\n{probe}</script>"
        self.assertEqual(firefox_probe_results(page.encode()), [[]])

    @unittest.skipUnless(shutil.which("firefox"), "Firefox is required for browser checks")
    def test_browser_clears_the_list_save_notice(self) -> None:
        for number in range(1, 9):
            _ = self.add(f"List item {number}", number=number)
        with patch.object(list_page, "counts_strip", return_value=""):
            page = self.render_card_fixture(self.root / "reviews")
        self.assertEqual(save_notice_failures(page, 'remove'), [[]])

    @unittest.skipUnless(shutil.which("firefox"), "Firefox is required for browser checks")
    def test_browser_undo_restores_park_mark_read_and_remove(self) -> None:
        item = self.add("Restore the original item", number=1)
        _ = self.add("Keep the next item in place", number=2)
        _ = the_list.update(MORTY.id, item.id, {"latest_status": "An update is ready."}, source="morty")
        _ = write_config_fixture(self.root / "config/review_links.conf", "undo_seconds=30\n")
        markup = self.render_card_fixture(self.root / "reviews", include_counts=False).decode()
        probe = '<script>' + UNDO_ACTION_SCRIPT + r"""
(async()=>{
  const {realFetch,posts,until,undo}=fixtureUndo();
 const failures=[],check=(ok,label)=>{if(!ok) failures.push(label);};
 try{
  frameElement.style.width='1280px';frameElement.style.height='820px';
  const row=document.querySelector('[data-list-item][data-number="1"]');
  row.querySelector('.list-toggle').click();
  const form=recordDetails(row).querySelector('[data-feedback-form]');
  const order=()=>[...document.querySelectorAll('[data-list-item]:not([hidden])')].map(item=>item.dataset.key).join(',');
  const state=()=>JSON.stringify([row.dataset.state,row.dataset.parked,row.dataset.unread,JSON.parse(row.dataset.sortValues)]);
  const before=order(),original=state();
  form.elements.words.value='Keep this draft.';
  for(const action of ['park','park-until-delivered','read','remove']){
   if(action.startsWith('park')){
    form.querySelector('[data-later-toggle]').click();
    form.elements.until.value='2026-12-03';
   }
   form.querySelector('[value="'+action+'"]').click();
   check(row.hidden,action+' hides the row at once.');
   if(action==='remove'){
    const toast=()=>window.top.document.querySelector('[data-send-undo]');
    await until(()=>toast()?.querySelector('button'),'Remove did not show the Undo toast.');
    check(!document.querySelector('dialog[open]'),'Remove opens no confirmation window.');
    check(toast().getAnimations().some(animation=>animation.effect.getKeyframes().at(-1).opacity==='0'),
     'The Remove toast fades.');
   }
   await undo();
   await until(()=>!row.hidden && recordIsOpen(row) &&
    form.querySelector('[value="read"]:enabled'),action+' did not restore the open row.');
   check(order()===before,action+' restores the row order.');
   check(state()===original,action+' restores the row state.');
   check(form.elements.words.value==='Keep this draft.',action+' keeps the draft.');
   await until(()=>!document.querySelector('[data-record-motion]'),'The return animation did not finish.');
  }
  check(posts.map(post=>post.get('action')).join(',')==='park,park,read,remove','Each action creates one hold.');
  check(posts[1]?.get('until')==='delivered','Until delivered keeps its parking value.');
 }catch(error){failures.push(String(error));}
 await realFetch('/results',{method:'POST',body:JSON.stringify(failures)});
})();
</script>"""
        self.assertEqual(self.firefox_probe(markup.replace('</body>', probe+'</body>').encode()), [[]])

    @unittest.skipUnless(shutil.which("firefox"), "Firefox is required for browser checks")
    def test_browser_undo_unpark_restores_the_parked_row(self) -> None:
        item = self.add("Keep the parking time", number=1, item_type=the_list.ItemType.QUESTION)
        _ = the_list.park(MORTY.id, item.id, NOW + timedelta(days=2), source="nate")
        _ = write_config_fixture(self.root / "config/review_links.conf", "undo_seconds=30\n")
        markup = self.render_card_fixture(self.root / "reviews", include_counts=False).decode()
        probe = '<script>' + UNDO_ACTION_SCRIPT + r"""
(async()=>{
 const {realFetch,posts,until,undo}=fixtureUndo(),failures=[];
 try{
  document.querySelector('#filter-show-parked').click();
  const row=document.querySelector('[data-list-item][data-number="1"]'),parking=row.dataset.parked;
  row.querySelector('.list-toggle').click();
  const button=recordDetails(row).querySelector('[value=unpark]');
  button.click();
  if(!row.hidden || row.dataset.replyChip!=='answering') failures.push('Unpark changes the chip at once.');
  await undo();
  await until(()=>!row.hidden && recordIsOpen(row) && !button.disabled,'Undo did not restore the parked row.');
  if(!parking || row.dataset.parked!==parking || row.dataset.replyChip!=='parked' || button.hidden)
   failures.push('Undo restores the Parked chip and its parking time.');
  if(posts.map(post=>post.get('action')).join()!=='unpark') failures.push('Unpark creates one hold.');
 }catch(error){failures.push(String(error));}
 await realFetch('/results',{method:'POST',body:JSON.stringify(failures)});
})();
</script>"""
        self.assertEqual(self.firefox_probe(markup.replace('</body>', probe+'</body>').encode()), [[]])

    @unittest.skipUnless(shutil.which("firefox"), "Firefox is required for browser checks")
    def test_browser_undo_unpark_restores_the_linked_row(self) -> None:
        item = self.add("Keep the parking time", number=1)
        _ = the_list.park(MORTY.id, item.id, NOW + timedelta(days=2), source="nate")
        _ = write_config_fixture(self.root / "config/review_links.conf", "undo_seconds=30\n")
        markup = self.render_card_fixture(self.root / "reviews", include_counts=False).decode()
        probe = '<script>' + UNDO_ACTION_SCRIPT + r"""
(async()=>{
 const {realFetch,posts,until,undo}=fixtureUndo(),failures=[];
 try{
  const row=document.querySelector('[data-list-item][data-number="1"]'),parking=row.dataset.parked;
  const key=row.dataset.key,linked=document.querySelector('[data-linked-item]');
  location.hash=new URLSearchParams({show:'working',item:key,reveal:'1'});
  await until(()=>!linked.hidden && linked.contains(row) && recordIsOpen(row),'The link did not open the parked row.');
  const button=recordDetails(row).querySelector('[value=unpark]');
  button.click();
  if(!row.hidden || history.state.recordTable.linkedItem) failures.push('Held Unpark hides the row and releases the link.');
  await until(()=>linked.hidden,'The linked section did not hide.');
  await undo();
  await until(()=>!linked.hidden && linked.contains(row) && !row.hidden && recordIsOpen(row),
   'Undo did not restore the linked row.');
  if(history.state.recordTable.linkedItem!==key || row.dataset.parked!==parking)
   failures.push('Undo keeps the link and the original parking time.');
  if(posts.length!==1 || posts[0].get('action')!=='unpark') failures.push('Unpark creates one hold.');
 }catch(error){failures.push(String(error));}
 await realFetch('/results',{method:'POST',body:JSON.stringify(failures)});
})();
</script>"""
        self.assertEqual(self.firefox_probe(markup.replace('</body>', probe+'</body>').encode()), [[]])

    @unittest.skipUnless(shutil.which("firefox"), "Firefox is required for browser checks")
    def test_browser_refresh_keeps_a_linked_delivered_item_after_its_answer(self) -> None:
        root = self.root / "reviews"
        source = self.add("Follow the delivered item", number=1)
        target = self.add("Check the delivered item", the_list.ItemState.DELIVERED, number=2)
        _ = the_list.update(MORTY.id, source.id, {
            "blocked_by": (the_list.ItemDependency(2, "The check passes."),)}, source="morty")
        _ = the_list.update(MORTY.id, target.id, {
            "latest_status": "\n\n".join(f"Check {n} passed." for n in range(55))}, source="morty")
        with patch.object(change_page, "send_question", return_value=question_outcome()):
            list_page.deliver(list_page.submit(root, urlencode(self.fields(
                target, "question", words="Which check passed?"))))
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
   check(answers().dataset.filterCount==='1' && count().startsWith('1 of 1 items shown · 1 need you'),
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
 if(key) await waitForDetail(row());
};
const row=()=>frame.contentDocument.querySelector('[data-number="1"]');
const recordDetails=item=>frame.contentWindow.recordDetails(item);
const recordIsOpen=item=>frame.contentWindow.recordIsOpen(item);
async function waitForDetail(item){
 const end=performance.now()+5000;
 while(!recordIsOpen(item) || !recordDetails(item)?.querySelector('[data-feedback-form]')){
  if(performance.now()>end) throw new Error('The item did not load its feedback form.');
  await new Promise(resolve=>setTimeout(resolve,25));
 }
}
async function openDetail(item){
 if(!recordIsOpen(item)) item.querySelector('.list-toggle').click();
 await waitForDetail(item);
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
  check(nextQuestion(row()) && firstAnswer(row())?.textContent.includes('The gate passed.'),
   'the Ask response keeps the first answer in the log beside the new waiting question');
  await open('all',key);
  check(recordIsOpen(row()) && nextQuestion(row()) && firstAnswer(row()),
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
    currentDoc.querySelector('[data-list-count]').textContent==='1 of 2 items shown · 1 need you',message);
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
                    logged_at = next(entry.time for entry in the_list.load(MORTY.id, item.id).log
                                     if entry.what == the_list.QuestionAnswered(question_id))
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

    def test_browser_go_closes_the_ask_and_the_item_leaves_needs_me(self) -> None:
        added = self.add("Merge the needsme unit", marks=frozenset({the_list.ItemMark.NEEDS_ME}), number=1)
        item = the_list.mark_read(MORTY.id, added.id, source="nate")
        _ = the_list.add_ask(MORTY.id, item.id, kind=the_list.AskKind.GO, target=OWNER.id, what="Merge needsme to main.",
                             why="The merge needs nate's go.", config=False, requester=MORTY.id, source="morty")
        root = self.root / "reviews"
        results: list[list[str]] = []
        complete = threading.Event()
        key = f"{MORTY.id}/{item.id}"
        probe = """<!doctype html><meta charset="utf-8">
<style>iframe{width:100%;height:calc(100vh - 24px);border:0}</style>
<iframe></iframe><script>
const frame=document.querySelector('iframe'), errors=[];
const check=(ok,message)=>{if(!ok) errors.push(message);};
const settle=async (done,message)=>{
 for(let tries=0;tries<200 && !done();tries++) await new Promise(resolve=>setTimeout(resolve,25));
 check(done(),message);
};
(async()=>{
 try{
  await new Promise(resolve=>{
   frame.onload=resolve;
   frame.src='LIST_PATH#'+new URLSearchParams({show:'needs-me',item:'KEY'});
  });
  const doc=frame.contentDocument,win=frame.contentWindow;
  const row=doc.querySelector('[data-number="1"]');
  await settle(()=>!row.hidden && win.recordIsOpen(row),'The item shows open in Needs me.');
  check(doc.getElementById('filter-show-needs-me').dataset.filterCount==='1' &&
   doc.getElementById('filter-show-question').dataset.filterCount==='0','Needs me alone counts the open Go.');
  await settle(()=>win.recordDetails(row)?.querySelector('.list-item-fields'),'The item detail loads.');
  const state=row.querySelector('.list-row [data-label="State"]');
  check(Array.from(state.querySelectorAll('.list-state'),pill=>pill.textContent).join()==='Needs me',
   'The State box has one Needs me pill.');
  const box=win.recordDetails(row).querySelector('[data-ask]');
  const button=box?.querySelector('[data-go-form] button');
  const note=button && doc.getElementById(button.getAttribute('aria-describedby'));
  check(box?.querySelector('h3')?.textContent==='Needs your go' &&
   box.compareDocumentPosition(win.recordDetails(row).querySelector('.list-item-fields'))&Node.DOCUMENT_POSITION_FOLLOWING,
   'The open row shows the Go box above the item fields.');
  check(button?.textContent==='Go' && note?.tagName==='SMALL' && note.textContent==='Pressing Go sends your go to sdlc.',
   'The Go button has the small text through aria-describedby.');
  button.focus();
  check(doc.activeElement===button,'The Go button takes the keyboard focus.');
  const words=win.recordDetails(row).querySelector('[data-feedback-form] textarea[name=words]');
  words.value='Check the merge result.';
  words.dispatchEvent(new win.Event('input',{bubbles:true}));
  button.click();
  await settle(()=>!box.isConnected && row.hidden,'Go closes the box and the item leaves Needs me.');
  // List 1059: the Go box becomes the line that says where the Go went.
  check(win.recordDetails(row).querySelector('.list-go-sent')?.textContent===
   'Go sent to sdlc. This log shows when sdlc starts and when it is done.',
   'The Go box changes to the Go sent line.');
  doc.getElementById('filter-show-all').click();
  await settle(()=>!row.hidden,'All shows the saved item.');
  row.querySelector('.list-toggle').click();
  const retry=()=>win.recordDetails(row).querySelector('[data-action-words-retries] button');
  await settle(()=>retry()?.textContent==='Retry Go delivery','The item offers a delivery retry.');
  const draft=win.recordDetails(row).querySelector('[data-feedback-form] textarea[name=words]');
  check(draft.value==='Check the merge result.','The box keeps the words after a failed send.');
  draft.value='Keep the newer words.';
  draft.dispatchEvent(new win.Event('input',{bubbles:true}));
  retry().click();
  await settle(()=>!retry(),'Retry finishes the saved Go delivery.');
  check(draft.value==='Keep the newer words.','Retry keeps the newer words.');
  check(doc.getElementById('filter-show-needs-me').dataset.filterCount==='0','The Needs me count is 0 after Go.');
  check(row.dataset.state==='Working' && row.querySelector('.list-row [data-label="State"] .list-state')?.textContent==='Working',
   'The Go on the last ask sets the waiting row to Working in place.');
 }catch(error){errors.push(String(error));}
 await fetch('/results',{method:'POST',body:JSON.stringify(errors)});
})();
</script>""".replace('LIST_PATH', studio_page.PAGE_PATH).replace('KEY', key).encode()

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

        target_sends = 0

        def send_to_target(recipient: staff.StaffId, _sender: str, _message: str, **_options: str) -> None:
            nonlocal target_sends
            if recipient == OWNER.id:
                target_sends += 1
                if target_sends <= 3:
                    raise OSError("The target is offline.")

        with (patch.object(serve, "ReviewLinksHandler", Probe),
              patch.object(review_page.ReviewSnapshotCache, "start"),
              patch.object(serve, "tailscale_ip", return_value="127.0.0.1"),
              patch.object(list_page, "counts_strip", return_value=""),
              patch.object(change_page, "send_to_staff", side_effect=send_to_target) as delivery,
              serve.ReviewLinksServer(("127.0.0.1", 0), root) as server):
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
        saved = the_list.load(MORTY.id, item.id)
        self.assertEqual((the_list.open_asks(saved), saved.state), ((), the_list.ItemState.WORKING))
        self.assertIn(the_list.GoGiven(saved.asks[0]), [change.what for change in saved.log])
        self.assertEqual(sorted(cast(str, sent.args[0]) for sent in delivery.call_args_list),
                         sorted([OWNER.id] * 4 + [MORTY.id]))
        target_calls = [sent for sent in delivery.call_args_list if sent.args[0] == OWNER.id]
        self.assertEqual(len({(sent.args[2], sent.kwargs["key"]) for sent in target_calls}), 1)
        self.assertIn("Nate's words:\nCheck the merge result.", cast(str, target_calls[-1].args[2]))

    def test_browser_reload_restores_pending_park_and_go_words(self) -> None:
        parked = self.add("Park the item", number=1)
        asked = self.add("Approve the check", number=2)
        for what in ("Run the first check.", "Run the second check."):
            _ = the_list.add_ask(MORTY.id, asked.id, kind=the_list.AskKind.GO, target=OWNER.id, what=what,
                                 why="The check needs approval.", config=False, requester=MORTY.id, source="morty")
        root = self.root / "reviews"
        results: list[list[str]] = []
        complete = threading.Event()
        probe = r"""<!doctype html><meta charset="utf-8">
<style>iframe{width:100%;height:95vh;border:0}</style><iframe></iframe><script>
const frame=document.querySelector('iframe'),errors=[];
const navigate=action=>new Promise(resolve=>{frame.onload=resolve;action();});
const current=number=>frame.contentDocument.querySelector('[data-number="'+number+'"]');
const detail=number=>frame.contentWindow.recordDetails(current(number));
const retries=number=>[...(detail(number)?.querySelectorAll('[data-words-retry]') ?? [])];
const retryText=row=>row.querySelector('[data-words-retry-text]').textContent;
const retryWhat=row=>row.querySelector('[data-words-retry-what]');
async function until(condition,message){
 for(let tries=0;tries<160;tries++){
  if(condition()) return;
  await new Promise(resolve=>setTimeout(resolve,25));
 }
 throw new Error(message);
}
function draft(number,words){
 const field=detail(number).querySelector('textarea[name=words]');
 field.value=words;
 field.dispatchEvent(new frame.contentWindow.Event('input',{bubbles:true}));
}
function openIfClosed(number){
 const row=current(number);
 if(!frame.contentWindow.recordIsOpen(row)) row.querySelector('.list-toggle').click();
}
async function openItem(number){
 const key='KEEPER/L'+number;
 await navigate(()=>{frame.src='STUDIO_PATH?item-test='+number+'#'+new URLSearchParams({show:'all',item:key});});
 await until(()=>frame.contentWindow.recordIsOpen?.(current(number)),'Open item '+number);
}
async function pressWithWords(number,words,count,press){
 openIfClosed(number);
 await until(()=>detail(number)?.querySelector('textarea[name=words]'),'Load the words field.');
 draft(number,words);
 press(detail(number));
 await until(()=>[...frame.contentDocument.querySelectorAll('[role=status]')]
  .some(status=>status.textContent.includes('The sender has not confirmed delivery.')),'Wait for the delivery status.');
 await until(()=>{openIfClosed(number);return retries(number).length===count;},'Show the pending retries.');
}
async function reloadAndRetry(number,expected){
 const previous=frame.contentDocument;
 await navigate(()=>frame.contentWindow.location.reload());
 if(frame.contentDocument===previous) throw new Error('The browser did not reload.');
 openIfClosed(number);
 await until(()=>retries(number).length===expected.length,'Restore the pending retries.');
 if([...frame.contentDocument.querySelectorAll('[role=status]')]
  .some(status=>status.textContent.includes('The sender has not confirmed delivery.')))
  throw new Error('The reload showed a delivery error.');
 draft(number,'New draft.');
 for(const [words,recipient,label,what=''] of expected){
  const matches=row=>retryText(row)===words && (retryWhat(row)?.textContent ?? '')===what;
  const row=retries(number).find(matches);
  if(!row || row.querySelector('[data-words-retry-recipients]')?.textContent!=='To '+recipient)
   throw new Error('Show the saved words, recipient, and What text for '+(what || words));
  const button=row.querySelector('button');
  const description=frame.contentDocument.getElementById(button.getAttribute('aria-describedby'));
  if(button.textContent!==label || !description?.contains(row.querySelector('[data-words-retry-text]')) ||
     (what && !description.contains(retryWhat(row)))) throw new Error('Describe the retry for '+(what || words));
  button.click();
  await until(()=>!retries(number).some(matches) &&
   detail(number).querySelector('[data-send-status]')?.textContent==='Sent the saved words.',
   'Confirm the retry for '+(what || words));
 }
 if(detail(number).querySelector('textarea[name=words]').value!=='New draft.') throw new Error('Keep the new draft.');
}
const park=preset=>card=>{
 card.querySelector('[data-later-toggle]').click();
 card.querySelectorAll('[data-later-preset]')[preset].click();
};
(async()=>{
 try{
  await openItem(1);
  await pressWithWords(1,'Words for first Park.',1,park(0));
  const change=await fetch('/change-producer',{method:'POST'});
  if(!change.ok) throw new Error('Change the producer in the fixture.');
  await pressWithWords(1,'Words for second Park.\nCheck line two.',2,park(1));
  await reloadAndRetry(1,[['Words for second Park.\nCheck line two.','dwight','Retry words'],
                          ['Words for first Park.','morty','Retry words']]);
  await openItem(2);
  await pressWithWords(2,'Proceed.',1,card=>card.querySelector('[data-ask="A1"] [data-go-form] button').click());
  await pressWithWords(2,'Proceed.',2,card=>card.querySelector('[data-ask="A2"] [data-go-form] button').click());
  await reloadAndRetry(2,[['Proceed.','sdlc','Retry Go delivery','What: Run the second check.'],
                          ['Proceed.','sdlc','Retry Go delivery','What: Run the first check.']]);
 }catch(error){errors.push(String(error));}
 await fetch('/results',{method:'POST',body:JSON.stringify(errors)});
})();</script>""".replace('KEEPER', MORTY.id).replace('STUDIO_PATH', studio_page.PAGE_PATH).encode()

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
                elif self.path == '/change-producer':
                    _ = the_list.update(MORTY.id, parked.id, {"producer": DWIGHT.id}, source="morty")
                    self.json_response(200, {})
                else:
                    super().do_POST()

        tries = conf.read("review_links").whole("delivery_tries")
        attempts: dict[tuple[staff.StaffId, str], int] = {}

        def send(recipient: staff.StaffId, _sender: str, message: str, *, key: str,
                 **_options: str) -> change_page.DeliveryOutcome:
            delivery = recipient, key
            attempts[delivery] = attempts.get(delivery, 0) + 1
            pending_tries = tries if "Words for second Park." in message else int(
                "Words for first Park." in message or recipient == OWNER.id)
            if attempts[delivery] <= pending_tries:
                return change_page.DeliveryUnconfirmed()
            return change_page.DeliveryConfirmed()

        with (patch.object(serve, "ReviewLinksHandler", Probe),
              patch.object(review_page.ReviewSnapshotCache, "start"),
              patch.object(serve, "tailscale_ip", return_value="127.0.0.1"),
              patch.object(list_page, "counts_strip", return_value=""),
              patch.object(change_page, "send_to_staff", side_effect=send) as sender,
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
        first_park = [call for call in sender.call_args_list if "Words for first Park." in cast(str, call.args[2])]
        second_park = [call for call in sender.call_args_list if "Words for second Park." in cast(str, call.args[2])]
        first_go = [call for call in sender.call_args_list if "What: Run the first check.\n" in cast(str, call.args[2])]
        second_go = [call for call in sender.call_args_list if "What: Run the second check.\n" in cast(str, call.args[2])]
        self.assertEqual([call.args[0] for call in first_park], [MORTY.id, MORTY.id])
        self.assertEqual([call.args[0] for call in second_park], [DWIGHT.id] * (tries + 1))
        self.assertEqual(first_park[0], first_park[1])
        self.assertEqual(second_park, [second_park[0]] * (tries + 1))
        self.assertNotEqual(first_park[0].kwargs["key"], second_park[0].kwargs["key"])
        for sends in (first_go, second_go):
            self.assertEqual([call.args[0] for call in sends], [OWNER.id, MORTY.id, OWNER.id])
            self.assertEqual(sends[0], sends[-1])
            self.assertIn("Nate's words:\nProceed.", cast(str, sends[-1].args[2]))
        self.assertNotEqual(first_go[0].kwargs["key"], second_go[0].kwargs["key"])
        self.assertEqual(sender.call_args_list[-2:], [second_go[-1], first_go[-1]])
        self.assertEqual(len(sender.call_args_list), tries + 10)
        park_log = the_list.load(MORTY.id, parked.id).log
        go_log = the_list.load(MORTY.id, asked.id).log
        self.assertEqual(sum(isinstance(change.what, the_list.FieldChange) and change.what.action == "Parked"
                             for change in park_log), 2)
        self.assertEqual(sum(isinstance(change.what, the_list.GoGiven) for change in go_log), 2)

    @unittest.skipUnless(shutil.which("firefox"), "Firefox is required for browser checks")
    def test_browser_keeps_priority_words_when_both_responses_are_lost(self) -> None:
        self.check_priority_words_in_browser("lost")

    @unittest.skipUnless(shutil.which("firefox"), "Firefox is required for browser checks")
    def test_browser_priority_button_starts_a_new_write_after_failed_words(self) -> None:
        self.check_priority_words_in_browser("new")

    @unittest.skipUnless(shutil.which("firefox"), "Firefox is required for browser checks")
    def test_browser_keeps_the_priority_request_when_retry_precedes_its_save(self) -> None:
        self.check_priority_words_in_browser("early")

    @unittest.skipUnless(shutil.which("firefox"), "Firefox is required for browser checks")
    def test_browser_recovers_priority_words_after_the_list_sync_fails(self) -> None:
        self.check_priority_words_in_browser("sync")

    @unittest.skipUnless(shutil.which("firefox"), "Firefox is required for browser checks")
    def test_browser_keeps_priority_words_before_the_server_receives_the_post(self) -> None:
        self.check_priority_words_in_browser("in-transit")

    @unittest.skipUnless(shutil.which("firefox"), "Firefox is required for browser checks")
    def test_browser_restores_an_unresolved_priority_request_after_reload(self) -> None:
        self.check_priority_words_in_browser("reload")

    @unittest.skipUnless(shutil.which("firefox"), "Firefox is required for browser checks")
    def test_browser_drops_priority_words_after_a_completed_save_failure(self) -> None:
        self.check_priority_words_in_browser("refused")

    @unittest.skipUnless(shutil.which("firefox"), "Firefox is required for browser checks")
    def test_browser_requires_priority_save_proof(self) -> None:
        self.check_priority_words_in_browser("invalid-response")

    @unittest.skipUnless(shutil.which("firefox"), "Firefox is required for browser checks")
    def test_browser_retry_settles_priority_after_preparation_fails(self) -> None:
        self.check_priority_words_in_browser("prepare-failure")

    @unittest.skipUnless(shutil.which("firefox"), "Firefox is required for browser checks")
    def test_browser_priority_post_respects_an_earlier_retry_refusal(self) -> None:
        self.check_priority_words_in_browser("retry-first")

    @unittest.skipUnless(shutil.which("firefox"), "Firefox is required for browser checks")
    @closes_idle_chrome
    def test_browser_sort_filters_hash_refresh_open_rows_and_phone_cards(self) -> None:
        if self._chrome is not None:
            self._chrome.close()
        _ = self.fixture_items()
        # Item 941: All counts a closed item, and this probe expects none, so item 54 leaves as a deleted record.
        (the_list.folder(MORTY.id) / "L54.md").unlink()
        self.browser(self.render_card_fixture(self.root / "reviews").decode())


if __name__ == '__main__':
    _ = unittest.main()
