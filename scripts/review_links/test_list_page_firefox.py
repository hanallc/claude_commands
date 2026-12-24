"""Test List page layout, filters, tags and reloads in Firefox."""
from __future__ import annotations
import json
import shutil
import unittest
from dataclasses import replace
from datetime import timedelta
from unittest.mock import patch
from urllib.parse import urlencode
from scripts.production import list_records, list_settings
from scripts.review_links.test_page_question import question_outcome
from scripts.production import staff, the_list
from scripts.review_links import list_question_delivery
from scripts.review_links import list_page, page_frame, studio_page
from scripts.review_links import change_page, new_item_dialog
from scripts.review_links import search_fold
from scripts.review_links.browser_test_support import firefox_probe_results
from scripts.review_links.browser_test_support import newer_script_reload_results
from scripts.review_links.test_review_page import CONTROL_SAVE_TIMEOUT, EXPIRE_SAVE
from scripts.review_links.list_page_test_support import (
    ListPageFixture, MORTY, OWNER, OTHER, DWIGHT, NOW, closes_idle_chrome, load_tests as load_tests,
)


class ListPageFirefoxTests(ListPageFixture):
    @unittest.skipUnless(shutil.which("firefox"), "Firefox is required for browser checks")
    def test_phone_labels_the_rank_only_for_a_number(self) -> None:
        _ = self.add("Check the page", list_records.ItemState.QUEUED, number=1)
        _ = self.add("Read the result", number=2)
        list_settings.write_model(list_records.folder(MORTY.id), list_settings.Model.NEW)
        markup = list_page.render(self.root / "reviews", include_counts=False).decode()
        probe = r'''<script>
(async()=>{
 const failures=[];
 try{
  const cell=(number,name)=>document.querySelector('[data-number="'+number+'"] [data-label="'+name+'"]');
  for(const name of ['Rank','ETA']){
   const box=cell(1,name),label=getComputedStyle(box,'::before').content;
   if(!box.getClientRects().length || !(label.includes(name) || label.includes('attr(data-label)')))
    failures.push('The phone must show the '+name+' label.');
  }
  if(cell(1,'Rank').textContent!=='1') failures.push('The queued item must show rank 1.');
  if(cell(2,'Rank').getClientRects().length) failures.push('An empty rank must use no space.');
 }catch(error){failures.push(String(error));}
 await fetch('/results',{method:'POST',body:JSON.stringify(failures)});
})();
</script>'''
        self.browser_answer_visibility(markup, "", probe, viewport_width=390)

    @unittest.skipUnless(shutil.which("firefox"), "Firefox is required for browser checks")
    def test_phone_state_box_keeps_marks_and_notes_when_the_state_pill_is_hidden(self) -> None:
        before = self.add("Complete the first item", number=1)
        blocked = self.add("Wait for the first item", number=2, next_check=NOW - timedelta(hours=1))
        _ = the_list.update(MORTY.id, blocked.id, {
            "marks": frozenset({list_records.ItemMark.BLOCKED, list_records.ItemMark.NEEDS_ME}),
            "blocked_by": (list_records.ItemDependency(before.number, the_list.AFTER_CONDITION),),
            "needs_me_sentence": "Confirm the result.",
        }, source="morty")
        _ = self.add("Pause the new item", list_records.ItemState.NEW, number=3,
                     marks=frozenset({list_records.ItemMark.PAUSED}))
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
        _ = the_list.add_tag(MORTY.id, other.id, list_records.Tag("review flow"), source="morty")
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
        self.assertEqual(list_records.load(MORTY.id, item.id).tags, (list_records.Tag("phone layout"), list_records.Tag("review flow")))

    @unittest.skipUnless(shutil.which("firefox"), "Firefox is required for browser checks")
    def test_list_tag_editor_removes_with_cross_and_backspace_and_can_undo(self) -> None:
        item = self.add("Edit tags", number=1)
        for text in ("review flow", "keyboard"):
            _ = the_list.add_tag(MORTY.id, item.id, list_records.Tag(text), source="morty")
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
        self.assertEqual(list_records.load(MORTY.id, item.id).tags, (list_records.Tag("review flow"),))

    @unittest.skipUnless(shutil.which("firefox"), "Firefox is required for browser checks")
    def test_list_tag_removal_elsewhere_clears_the_chip_without_undo(self) -> None:
        item = self.add("Read the current tags", number=1)
        tag = list_records.Tag("review flow")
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
        saved = list_records.load(MORTY.id, item.id)
        self.assertEqual(saved.tags, ())
        self.assertEqual([entry.what for entry in saved.log if isinstance(entry.what, list_records.TagsChanged)],
                         [list_records.TagsChanged((tag,)), list_records.TagsChanged(())])

    @unittest.skipUnless(shutil.which("firefox"), "Firefox is required for browser checks")
    def test_list_tag_edits_wait_for_each_save_in_order(self) -> None:
        item = self.add("Queue tag edits", number=1)
        self.check_open_list_tag_editor(r"""
 const sent=[],fetchPage=window.fetch;
 let release;
 const held=new Promise(resolve=>{release=resolve;});
 window.fetch=async (url,options)=>{
  const body=new URLSearchParams(options?.body);
  if(body.get('action')!=='add-tag') return fetchPage(url,options);
  sent.push(body.get('words'));
  const response=await fetchPage(url,options);
  if(sent.length===1) await held;
  return response;
 };
 enter('first tag');
 enter('second tag');
 const saved=Object.keys(localStorage).filter(key=>key.startsWith('console-save:'))
  .map(key=>JSON.parse(localStorage[key])).filter(entry=>entry.slot?.startsWith('tags/'));
 check(saved.length===2 && saved[0].slot===saved[1].slot &&
       saved.map(entry=>new URLSearchParams(entry.body).get('words')).sort().join()==='first tag,second tag',
       'Both edits survive a reload before the first reply.');
 check(!pending().hidden && pending().textContent==='2 tag edits pending.',
       'The field reports both pending edits.');
 await Promise.resolve();
 check(sent.join()==='first tag','Only the first request starts before its response.');
 release();
 await wait(()=>pending().hidden && tags().join()==='first tag,second tag');
 check(sent.join()==='first tag,second tag' && !input().value && document.activeElement===input(),
       'Both edits finish in order and the field stays ready.');
""")
        saved = list_records.load(MORTY.id, item.id)
        self.assertEqual([entry.what for entry in saved.log if isinstance(entry.what, list_records.TagsChanged)][-2:], [
            list_records.TagsChanged((list_records.Tag("first tag"),)),
            list_records.TagsChanged((list_records.Tag("first tag"), list_records.Tag("second tag")))])

    @unittest.skipUnless(shutil.which("firefox"), "Firefox is required for browser checks")
    def test_list_tag_backspace_uses_pending_removals(self) -> None:
        item = self.add("Remove two tags", number=1)
        for text in ("alpha", "beta"):
            _ = the_list.add_tag(MORTY.id, item.id, list_records.Tag(text), source="morty")
        self.check_open_list_tag_editor(r"""
 const removed=[],fetchPage=window.fetch;
 let release;
 const held=new Promise(resolve=>{release=resolve;});
 window.fetch=async (url,options)=>{
  const fields=new URLSearchParams(options?.body);
  if(fields.get('action')!=='remove-tag') return fetchPage(url,options);
  removed.push(fields.get('words'));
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
        self.assertEqual(list_records.load(MORTY.id, item.id).tags, ())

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
        self.assertEqual(the_list.after_numbers(list_records.load(MORTY.id, "L3")), (1, 2))
        self.assertEqual(list_records.load(MORTY.id, "L3").related_to, (4,))
        self.assertEqual(list_records.load(MORTY.id, "L4").related_to, ())

    @unittest.skipUnless(shutil.which("firefox"), "Firefox is required for browser checks")
    def test_list_tag_success_clears_an_older_queued_error(self) -> None:
        item = self.add("Replace a tag error", number=1)
        self.check_open_list_tag_editor(r"""
 const fetchPage=window.fetch;
 let release;
 const held=new Promise(resolve=>{release=resolve;});
 window.fetch=async (url,options)=>{
  if(new URLSearchParams(options?.body).get('words')==='bad,tag') await held;
  return fetchPage(url,options);
 };
 enter('bad,tag');
 enter('valid');
 release();
 await wait(()=>editor().querySelector('[data-tag-pending]').hidden && tags().join()==='valid');
 const error=editor().querySelector('[data-tag-error]');
 check(error.hidden && !error.textContent,'Only the latest edit can show an error.');
""")
        self.assertEqual(list_records.load(MORTY.id, item.id).tags, (list_records.Tag("valid"),))

    @unittest.skipUnless(shutil.which("firefox"), "Firefox is required for browser checks")
    def test_list_tag_removal_repeats_after_a_lost_response(self) -> None:
        item = self.add("Read the tag after a lost response", number=1)
        _ = the_list.add_tag(MORTY.id, item.id, list_records.Tag("review flow"), source="morty")
        self.check_collapsed_row_tags(r"""
 const calls=[],fetchPage=window.fetch;
 window.fetch=async (url,options)=>{
  if(new URLSearchParams(options?.body).get('action')==='remove-tag'){
   calls.push(new URLSearchParams(options.body).get('request'));
   const response=await fetchPage(url,options);
   check(response.ok,'The server saved the removal.');
   if(calls.length===1) throw new Error('The save response was lost.');
   return response;
  }
  if(String(url)===location.pathname) throw new Error('The full page refresh is unavailable.');
  return fetchPage(url,options);
 };
 editor().querySelector('[data-value-pill] button').click();
 const undo=()=>document.querySelector('[aria-label="Undo removal of review flow"]');
 await wait(undo);
 check(calls.length===2 && calls[0]===calls[1],'The browser repeats the same request after a lost reply.');
 check(!row().querySelector('[data-value-pill]') && !editor().querySelector('[data-value-pill] button'),
       'The row and editor show the tags from the saved item.');
 check(editor().querySelector('[data-tag-error]').hidden,'The browser shows no error.');
""")
        self.assertEqual(list_records.load(MORTY.id, item.id).tags, ())

    @unittest.skipUnless(shutil.which("firefox"), "Firefox is required for browser checks")
    def test_browser_waiting_item_shows_the_full_panel(self) -> None:
        blocker = self.add("Wait for the guard tests", number=256)
        item = self.add("Check design changes", marks=frozenset({list_records.ItemMark.NEEDS_ME}), number=262)
        root = self.root / "reviews"
        status = change_page.DeliveryStatus(root)
        item = the_list.update(MORTY.id, item.id, {
            "blocked_by": (list_records.ItemDependency(blocker.number, "The guard tests pass."),),
        }, source="morty")
        with patch.object(change_page, "send_question", return_value=question_outcome()):
            list_page.deliver(list_page.submit(root, urlencode(
                self.fields(item, "question", words="What does item 548 have to do with this one?")), status))
        waiting = replace(list_records.load(MORTY.id, item.id), related_to=(548,), unread_since=NOW)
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
        waiting = list_records.load(MORTY.id, item.id)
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
        self.assertEqual(list_records.load(MORTY.id, item.id).tags, (list_records.Tag("waiting tag"),))

    @unittest.skipUnless(shutil.which("firefox"), "Firefox is required for browser checks")
    def test_owner_and_tag_filters_share_fuzzy_selection(self) -> None:
        for number, owner, tags in (
                (1, OTHER.id, ("keyboard", "review flow")), (2, OTHER.id, ("review flow",)),
                (3, OWNER.id, ("keyboard", "efficiency"))):
            item = self.add(f"Item {number}", number=number, owner=owner)
            for tag in tags:
                _ = the_list.add_tag(MORTY.id, item.id, list_records.Tag(tag), source="morty")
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
                _ = the_list.add_tag(MORTY.id, item.id, list_records.Tag(tag), source="morty")
            if number != 4:
                _ = the_list.park(MORTY.id, item.id, list_records.ParkUntilDelivered.DELIVERED, source="nate")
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
                            source="nate", changes={"state": list_records.ItemState.WORKING})
        record = (list_records.folder(MORTY.id) / f"{item.id}.md").read_bytes()
        # Only morty's folder allocates numbers, so give each legacy keeper its own copy of L4.
        for keeper_id in (keeper, staff.StaffId("k%0D1")):
            folder = list_records.folder(keeper_id)
            folder.mkdir(parents=True, exist_ok=True)
            _ = (folder / f"{item.id}.md").write_bytes(record)
        (list_records.folder(MORTY.id) / f"{item.id}.md").unlink()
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
            "<section>" + list_page.ListProgress("", NOW, source, "").next_step_html() + "</section>"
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
    @closes_idle_chrome
    def test_browser_sort_filters_hash_refresh_open_rows_and_phone_cards(self) -> None:
        if self._chrome is not None:
            self._chrome.close()
        _ = self.fixture_items()
        # Item 941: All counts a closed item, and this probe expects none, so item 54 leaves as a deleted record.
        (list_records.folder(MORTY.id) / "L54.md").unlink()
        self.browser(self.render_card_fixture(self.root / "reviews").decode())


if __name__ == '__main__':
    _ = unittest.main()
