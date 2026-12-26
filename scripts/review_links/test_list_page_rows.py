"""Test list page rows."""
from __future__ import annotations
import io
import json
import re
import shlex
import shutil
import threading
import unittest
from collections.abc import Callable
from contextlib import redirect_stderr, redirect_stdout
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import cast
from unittest.mock import patch
from urllib.parse import urlencode
from uuid import uuid4
from scripts.production import (
    item_changes, new_records, record_store,
    list_design, list_destination, list_exchange, list_records, list_settings, change_review, delivery_state, session_pane, staff,
    the_list, unrouted_alert, update_registration,
)
from scripts.herdr.place import HerdrPlace
from scripts.lib import conf
from scripts.lib.test_hang_guard import TEST_HANG_GUARD_SECS
from scripts.lint.memory_test_support import write_config_fixture
from scripts.review_links.test_page_question import question_outcome
from scripts.review_links import (
    console, for_you, for_you_page, images, list_question_delivery, go_ledger, list_page, page_frame, serve, staff_names, studio_page, change_page,
    question_record, review_items, send_hold, unapplied_saves, waiting_presses,
)
from scripts.review_links.browser_test_support import UNDO_ACTION_SCRIPT, assert_status_states
from scripts.review_links.server_test_support import started_review_server
from scripts.review_links.test_staff_names import without_role_colors
from scripts.review_links.list_page_test_support import load_tests as load_tests
from scripts.review_links.list_page_test_support import (
    WAIT_FOR_LIST_CHANGE,
    ListPageFixture, MORTY, OWNER, OTHER, DWIGHT, NOW, AWAIT_STUDIO_FORM, complete_studio_detail,
)


REFUSE_REVIEW = r"""
 const original=window.fetch;
 let reply,posts=0;
 window.fetch=(path,options={})=>{
  if(options.method!=='POST') return original(path,options);
  posts++;
  return new Promise(resolve=>reply=()=>resolve(Response.json({reason:'Disk full.'},{status:400})));
 };
"""


HOLD_REVIEW_REFRESH = r"""
 const original=window.fetch;
 let posts=0,release,requested;
 const refreshing=new Promise(resolve=>requested=resolve);
 const held=new Promise(resolve=>release=resolve);
 window.fetch=async(path,options={})=>{
  if(String(path).endsWith('/confirm')) return original(path,options);
  if(options.method==='POST'){
   posts++;
   return save(path,options);
  }
  if(posts && replacement(new URL(path,location.href))){
   requested();
   await held;
  }
  return original(path,options);
 };
 const checkSaved=async(card,button)=>{
  button.click();
  await refreshing;
  try{
   check(card.isConnected && card.getClientRects().length,'The old card stays in its place during the read.');
   button.click();
   check(posts===1,'A second press cannot repeat the save.');
  }finally{release();}
  await until(()=>!card.isConnected);
 };
"""


class ListPageTests(ListPageFixture):
    @unittest.skipUnless(shutil.which("firefox"), "Firefox is required for browser checks")
    def test_unpark_stays_visible_until_undo_or_refusal(self) -> None:
        item = self.add("Keep the parking time", number=1, item_type=list_records.ItemType.QUESTION)
        _ = the_list.park(MORTY.id, item.id, NOW + timedelta(days=2), source="nate")
        _ = write_config_fixture(conf.path("review_links"), "undo_seconds=30\n")
        markup = self.render_card_fixture(self.root / "reviews", include_counts=False).decode()
        probe = '<script>' + UNDO_ACTION_SCRIPT + r"""
(async()=>{
 const {realFetch,posts,until}=fixtureUndo(),failures=[];
 try{
  document.querySelector('#filter-show-parked').click();
  const row=document.querySelector('[data-list-item][data-number="1"]');
  row.querySelector('.list-toggle').click();
  const card=recordDetails(row),button=card.querySelector('[value=unpark]');
  const pill=()=>row.querySelector('[data-label="State"] .list-state').textContent;
  const parked=pill();
  const checkVisible=stage=>{
   if(!row.getClientRects().length || !recordIsOpen(row) || row.dataset.parked!=='false' ||
      row.dataset.replyChip!=='answering' || pill()===parked || !button.hidden)
    failures.push('Unpark must show the unparked row '+stage+'.');
  };
  const held=window.fetch;
  let release;
  const answer=new Promise(resolve=>release=resolve);
  window.fetch=async(path,options)=>{
   if(new URLSearchParams(options?.body).get('action')==='unpark') await answer;
   return held(path,options);
  };
  button.click();
  checkVisible('before the server answers');
  release();
  const toast=()=>window.top.document.querySelector('[data-send-undo]');
  const undoButton=()=>toast()?.querySelector('button');
  await until(undoButton,'Missing Undo.');
  if(posts.length!==1) failures.push('Unpark must create one hold.');
  checkVisible('during Undo');
  if(undoButton().textContent!=='Undo' || toast().querySelector('span').textContent!=='Sending.')
   failures.push('The message must say Sending. and offer Undo.');
  undoButton().click();
  if(!row.getClientRects().length || button.hidden || pill()!==parked)
   failures.push('Undo must restore parking before the server answers.');
  await until(()=>!button.disabled && !button.hidden,'Undo did not restore Unpark.');
  if(pill()!==parked) failures.push('Undo must restore the parked row.');
  let finish;
  window.fetch=(path,options)=>{
   if(String(path).endsWith('/undo')) return Promise.resolve(Response.json({}, {status:409}));
   if(String(path).endsWith('/confirm')) return held(path,options);
   if(String(path).startsWith('/send-hold/')) return new Promise(resolve=>finish=resolve);
   return held(path,options);
  };
  button.click();
  await until(undoButton,'The second Unpark must offer Undo.');
  undoButton().click();
  await until(()=>finish,'The page did not request the held result.');
  checkVisible('after the server refuses Undo');
  finish(Response.json({reason:'Disk full.'},{status:400,headers:{'X-Send-Hold-Outcome':'result'}}));
  await until(()=>!button.disabled && card.textContent.includes('Disk full.'),'Missing failure on the item.');
  if(!row.getClientRects().length || button.hidden || pill()!==parked || row.dataset.replyChip!=='parked')
   failures.push('A failed save must restore the parked row.');
  window.fetch=(path,options)=>options?.method==='POST'
   ? Promise.resolve(Response.json({reason:'Save refused.'},{status:400})) : realFetch(path,options);
  button.click();
  await until(()=>!button.disabled && card.textContent.includes('Save refused.'),'Missing save refusal.');
  if(!row.getClientRects().length || button.hidden || pill()!==parked || row.dataset.replyChip!=='parked')
   failures.push('A refusal before the hold must restore the parked row.');
 }catch(error){failures.push(String(error));}
 await realFetch('/results',{method:'POST',body:JSON.stringify(failures)});
})();
</script>"""
        self.assertEqual(self.firefox_probe(markup.replace('</body>', probe+'</body>').encode()), [[]])

    @unittest.skipUnless(shutil.which("google-chrome"), "Chrome is required for browser checks")
    def test_linked_verdict_stays_in_place_until_the_new_card_arrives(self) -> None:
        _ = write_config_fixture(conf.path("review_links"), "undo_seconds=0\n")
        with self.studio_linked_changes_fixture():
            self.check_studio_linked_changes(r"""
 await openRow(row(1));
 await ready(()=>thumb(1,'works'),'the Works button');
 const replacement=url=>url.pathname===location.pathname && !url.search;
 const save=(path,options)=>original(path,options);
""" + HOLD_REVIEW_REFRESH + r"""
 await checkSaved(change(1),thumb(1,'works'));
 await until(()=>thumb(1,'works')?.getAttribute('aria-pressed')==='true');
 check(change(1).getClientRects().length,'The refreshed change shows the saved verdict.');
""")

    @unittest.skipUnless(shutil.which("google-chrome"), "Chrome is required for browser checks")
    def test_studio_question_closes_the_item_and_leaves_an_empty_form(self) -> None:
        _ = self.studio_team_question()
        with (patch.object(change_page, "send_question", return_value=question_outcome()),
              self.studio_review_server() as origin):
            self.open_studio_review_fixture(origin, "#show=all")
            self.studio_review_check(r"""
 await openRow(row(1));
 const ask=()=>recordDetails(row(1))?.querySelector('[data-studio-question-card] [value="question"]');
 await until(ask);
 const button=ask(),form=button.form;
 form.elements.feedback.value='Can the wide layout fit?';
 form.elements.feedback.dispatchEvent(new Event('input',{bubbles:true}));
 button.click();
 check(!form.getClientRects().length,'The item closes at the press.');
 await until(()=>row(1)?.dataset.openQuestion==='true' && row(1).getClientRects().length);
 check(!recordIsOpen(row(1)),'The row comes back closed.');
 await openRow(row(1));
 await until(()=>ask()?.getClientRects().length && !ask().form.elements.feedback.value);
""")

    @unittest.skipUnless(shutil.which("google-chrome"), "Chrome is required for browser checks")
    def test_saved_edits_with_no_detail_keep_the_saved_text(self) -> None:
        item = self.add("Read the report", number=1)
        other = self.add("Publish the report", number=202)
        root = self.root / "reviews"
        before = self.render_card_fixture(root, include_counts=False).decode()
        for edit in ("title", "description", "sequence"):
            if edit == "title":
                _ = the_list.update(MORTY.id, item.id, {"title": "Check the report"}, source="nate")
            elif edit == "description":
                _ = the_list.update(MORTY.id, item.id, {"description": "Check item #202."}, source="nate")
            else:
                self.add_after(other, item.number)
            after = self.render_card_fixture(root, include_counts=False).decode()
            for failed_read in ((False,) if edit == "title" else (False, True)):
                with self.subTest(edit=edit, failed_read=failed_read):
                    steps = r"""
 const edit=EDIT,sequence=edit==='sequence',failedRead=FAILED_READ,after=AFTER;
 const words=edit==='title' ? 'Check the report' : 'Check item #202.';
 window.rowIn=(page,key)=>page.querySelector('[data-list-item][data-key="'+key+'"]');
 const find=selector=>rowIn(document,row.dataset.key).querySelector(selector);
 if(sequence){
  find('[data-sequence-add="after"]').click();
  const input=find('[data-link-add-input]');
  input.value='#202';
  input.dispatchEvent(new KeyboardEvent('keydown',{key:'Enter',bubbles:true}));
 }else{
  find('[data-edit-'+edit+']').click();
  const editor=find('[data-'+edit+'-editor]');
  editor.elements[edit].value=words;
  editor.requestSubmit();
 }
 if(failedRead) initialCards.delete(row.dataset.key);
 else if(edit==='description'){
  // Only the detail request can supply the link.
  const page=new DOMParser().parseFromString(after,'text/html');
  initialCards.set(row.dataset.key,recordDetails(rowIn(page,row.dataset.key)).innerHTML);
 }else refreshMarkup=after;
 finishPost({state:'saved',delivery_pending:false,detail_unavailable:true});
 await flush();
 const error=find(sequence ? '[data-unlink-error]' : '[data-'+edit+'-error]');
 if(failedRead) check(!error.hidden && error.textContent==='Saved; the item could not refresh.',
                      'The notice confirms the save when the read fails.');
 else check(error.hidden,error.textContent);
 if(sequence){
  check(find('[data-link-add]').hidden,'The Add box closes.');
  check(!find('[data-link-add-input]').value,'The Add box clears the number.');
  const added=()=>find('[data-sequence]').textContent.includes('Publish the report');
  if(failedRead){
   refreshMarkup=after;
   dispatchEvent(new MessageEvent('message',{source:parent,origin:location.origin,data:'console-shown'}));
   await waitForAction(added);
   check(find('[data-unlink-error]').hidden,'The new Sequence clears the notice.');
  }else check(added(),'The Sequence shows the added item.');
 }else{
  const text=find(edit==='title' ? '[data-label="Item"] strong' : '[data-description-text]');
  check(!text.hidden && text.textContent.includes(words),'The page shows the saved '+edit+'.');
  if(edit==='description' && !failedRead)
   check(text.querySelector('a')?.title==='Publish the report','The description links to the second item.');
  check(find('[data-'+edit+'-editor]').hidden,'The editor closes.');
  refreshMarkup=after;
  find('.list-toggle').click();
  await openItem();
  check(find('[data-'+edit+'-editor]').hidden,'The draft stays closed when the item opens again.');
 }
"""
                    steps = steps.replace("EDIT", json.dumps(edit)).replace("FAILED_READ", json.dumps(failed_read))
                    steps = steps.replace("AFTER", json.dumps(after).replace("<", "\\u003c"))
                    self.browser_action_sequence(steps, markup=before, add_item=False, reduced_motion=True)
            before = after
        with self.subTest(edit="start-delay", failed_read=True):
            self.browser_action_sequence(r"""
 const detail=recordDetails(row),choice=detail.querySelector('[data-start-delay-choice]');
 const first=choice.value;
 const choose=hours=>{
  choice.value=hours;
  choice.dispatchEvent(new Event('change',{bubbles:true}));
 };
 choose('24');
 initialCards.delete(row.dataset.key);
 finishPost({state:'saved',delivery_pending:false,detail_unavailable:true});
 await flush();
 const notice=detail.querySelector('[data-unlink-error]');
 check(choice.checkVisibility() && choice.value==='24','The menu shows the saved delay.');
 check(!notice.hidden && notice.textContent==='Saved; the item could not refresh.','The notice confirms the saved delay.');
 choose(first);
 check(requests[1]?.get('words')===JSON.stringify([24,Number(first)]),
       'The second save changes the delay from 24 hours to the first choice.');
""", markup=before, open_number=other.number, add_item=False, reduced_motion=True)

    @unittest.skipUnless(shutil.which("google-chrome"), "Chrome is required for browser checks")
    def test_a_failed_title_save_restores_the_editor_after_the_row_reopens(self) -> None:
        self.browser_action_sequence(WAIT_FOR_LIST_CHANGE + r"""
 const toggle=()=>row.querySelector('.list-toggle').click();
 const editor=()=>row.querySelector('[data-title-editor]');
 const title=()=>row.querySelector('[data-label="Item"] strong').textContent;
 const before=title(),draft='  Keep my draft  ';
 row.querySelector('[data-edit-title]').click();
 const old=editor();
 old.elements.title.value=draft;
 old.requestSubmit();
 toggle();
 check(!old.isConnected && !recordIsOpen(row),'Closing removes the submitted editor.');
 finishPost({reason:'Disk full.'});
 await changed(()=>title()===before);
 toggle();
 await changed(()=>editor() && !editor().hidden);
 check(editor()!==old && editor().elements.title.value===draft,'The new editor shows the exact draft.');
 const error=row.querySelector('[data-title-error]');
 check(!error.hidden && error.textContent==='Disk full.','The reopened editor shows its own failure.');
 editor().querySelector('[data-cancel-title]').click();
 toggle();toggle();
 check(editor().hidden,'Cancel removes the failed draft.');
""", reduced_motion=True)

    @unittest.skipUnless(shutil.which("google-chrome"), "Chrome is required for browser checks")
    def test_a_title_save_waits_for_an_earlier_save_of_the_item(self) -> None:
        self.browser_action_sequence(r"""
 const original=window.fetch,hold='a'.repeat(24);
 let release;
 window.fetch=(url,options)=>{
  if(new URLSearchParams(options?.body).get('action')==='edit-title')
   return Promise.resolve(Response.json({hold,seconds:0},{status:202,headers:{'X-Send-Hold':'held'}}));
  if(url==='/send-hold/'+hold) return new Promise(resolve=>{
   release=()=>resolve(Response.json({title:'Second title',title_sort:'second title'},
    {headers:{'X-Send-Hold-Outcome':'result'}}));
  });
  return original(url,options);
 };
 const title=()=>row.querySelector('[data-label="Item"] strong').textContent;
 row.querySelector('[data-edit-title]').click();
 const editor=row.querySelector('[data-title-editor]');
 editor.elements.title.value='Second title';
 editor.requestSubmit();
 const settled=async test=>{while(!test()) await new Promise(resolve=>setTimeout(resolve,5));};
 await settled(()=>release);
 check(title()==='Second title' && row.querySelector('[data-title-error]').hidden,'The new title shows during the wait.');
 release();
 await settled(()=>editor.hidden);
 check(title()==='Second title' && row.querySelector('[data-title-error]').hidden,'The title stays after the save.');
""", reduced_motion=True)

    @unittest.skipUnless(shutil.which("google-chrome"), "Chrome is required for browser checks")
    def test_an_action_that_was_not_applied_restores_the_row_and_clears_the_sent_words(self) -> None:
        self.browser_action_sequence(r"""
 for(const action of ['top','remove']){
  form=recordDetails(row).querySelector('[data-feedback-form]');
  const state=row.dataset.state,words=form.elements.words;
  words.value='Check the new title.';
  words.dispatchEvent(new Event('input',{bubbles:true}));
  submit(action);
  finishPost({state:'saved',kept:true,applied:false,words_saved:true});
  while(form.dataset.sending) await new Promise(resolve=>setTimeout(resolve,5));
  check(row.dataset.state===state && !row.querySelector('.list-top-mark'),action+' leaves the item as it was.');
  check(form.elements.words.value==='',action+' does not offer the saved words again.');
  check(!row.textContent.includes('Not saved') && !row.textContent.includes('not confirmed'),action+' shows no save failure.');
 }
""", reduced_motion=True)

    @unittest.skipUnless(shutil.which("google-chrome"), "Chrome is required for browser checks")
    def test_an_action_without_words_keeps_the_typed_words_when_it_was_not_applied(self) -> None:
        item = self.add("Study the page", list_records.ItemState.DELIVERED, item_type=list_records.ItemType.INVESTIGATION)
        list_settings.write_model(list_records.folder(MORTY.id), list_settings.Model.NEW)
        _ = the_list.make_top_priority(MORTY.id, item.id)
        self.browser_action_sequence(r"""
 let read=false;
 readback=key=>{read=true;return {...itemSnapshots.get(key),park_request_saved:false};};
 for(const action of ['turn-into','clear-top']){
  form=recordDetails(row).querySelector('[data-feedback-form]');
  const words=form.elements.words;
  words.value='Keep this draft.';
  words.dispatchEvent(new Event('input',{bubbles:true}));
  if(action==='clear-top') submit(action);
  else{
   form.querySelector('[data-work-item-toggle]').click();
   form.querySelector('[data-work-item-menu] [data-target="Bug"]').click();
  }
  check(requests.at(-1).get('action')===action && !requests.at(-1).get('words'),action+' sends no words.');
  read=false;
  finishPost({state:'saved',kept:true,applied:false});
  // Clear top priority keeps the form locked until the next list read.
  await waitForAction(()=>read && (action==='clear-top' || !form.dataset.sending));
  check(recordDetails(row).querySelector('[data-feedback-form]').elements.words.value==='Keep this draft.',action+' keeps the draft.');
 }
""", reduced_motion=True, add_item=False, open_number=item.number)

    @unittest.skipUnless(shutil.which("google-chrome"), "Chrome is required for browser checks")
    def test_refused_schedule_actions_keep_the_instruction(self) -> None:
        start = list_records.ScheduledRun(datetime(2099, 11, 27, 21, tzinfo=UTC), "Check the time.")
        _ = the_list.add(MORTY.id, "Check the time", owner=OWNER.id, source="nate",
                         changes={"state": list_records.ItemState.SCHEDULED, "schedule": start})
        self.browser_action_sequence(WAIT_FOR_LIST_CHANGE + r"""
 const toggle=form.querySelector('[data-later-toggle]');
 toggle.click();
 const words=form.querySelector('[data-schedule-words]');
 words.value='Keep the start time.';
 words.dispatchEvent(new Event('input',{bubbles:true}));
 for(const [button,action] of [['park','schedule'],['unpark','unschedule'],['start-now','start-now']]){
  submit(button);
  check(requests.at(-1).get('action')===action && !row.getClientRects().length,action+' hides the item before the reply.');
  finishPost({reason:action+' failed.'});
  await changed(()=>row.getClientRects().length && !form.dataset.sending);
  check(row.dataset.state==='Scheduled' && row.textContent.includes(action+' failed.'),action+' restores the schedule.');
  toggle.click();
  check(form.querySelector('[data-schedule-words]').value==='Keep the start time.',action+' keeps the instruction.');
  toggle.click();
 }
""", add_item=False, reduced_motion=True)

    @unittest.skipUnless(shutil.which("google-chrome"), "Chrome is required for browser checks")
    def test_refused_repair_verdict_restores_the_delivery_and_words(self) -> None:
        _ = self.file_repaired_report("Check the menu")
        self.browser_action_sequence(WAIT_FOR_LIST_CHANGE + r"""
 const words=form.elements.words;
 words.value='Keep the menu open.';
 words.dispatchEvent(new Event('input',{bubbles:true}));
 for(const action of ['not works','works']){
  submit(action);
  if(action==='works') check(!row.getClientRects().length,'Works hides the delivery before the reply.');
  else check(row.getClientRects().length && row.dataset.state==='Working',
             'Not fixed shows Working in its place before the reply.');
  finishPost({reason:action+' failed.'});
  await changed(()=>row.getClientRects().length && !form.dataset.sending);
  check(row.dataset.state==='Delivered' && row.textContent.includes(action+' failed.'),action+' restores the delivery.');
  check(words.value==='Keep the menu open.',action+' keeps the draft.');
 }
""", add_item=False, reduced_motion=True)

    @unittest.skipUnless(shutil.which("google-chrome"), "Chrome is required for browser checks")
    def test_words_for_the_producer_keep_the_item_in_its_place(self) -> None:
        self.browser_action_sequence(WAIT_FOR_LIST_CHANGE + r"""
 let words=form.elements.words;
 const pill=()=>row.querySelector('[data-label="State"] .list-state').textContent;
 const before=pill();
 for(const [filter,action] of ['all','working'].flatMap(name=>[[name,'question'],[name,'tell']])){
  show(filter);
  check(row.getClientRects().length,filter+' shows the item before the press.');
  words.value='Which check passed?';
  words.dispatchEvent(new Event('input',{bubbles:true}));
  submit(action);
  check(row.getClientRects().length && pill()==='Answering',action+' shows Answering in its place before the reply.');
  check(!words.getClientRects().length,action+' hides the submitted words.');
  finishPost({reason:action+' failed.'});
  await changed(()=>row.textContent.includes(action+' failed.') && !form.dataset.sending);
  check(row.getClientRects().length && pill()===before,action+' restores the state after a refusal.');
  check(recordIsOpen(row)===(action==='tell'),action+' closes the item only for a question.');
  words=(await openItem()).elements.words;
  check(words.getClientRects().length && words.value==='Which check passed?',action+' keeps the draft.');
 }
""", reduced_motion=True)

    @unittest.skipUnless(shutil.which("google-chrome"), "Chrome is required for browser checks")
    def test_each_form_action_takes_an_answered_row_out_at_the_press(self) -> None:
        """A press in Answered reads the answer. Only a failed save brings the row back (List 6338)."""
        item = self.answered_item("Check the answered item")
        self.browser_action_sequence(WAIT_FOR_LIST_CHANGE + r"""
 for(const action of ['tell','question','read']){
  show('answered');
  form=await openItem();
  form.elements.words.value='Use the short menu.';
  form.elements.words.dispatchEvent(new Event('input',{bubbles:true}));
  check(row.getClientRects().length,action+' starts in Answered.');
  submit(action);
  check(!row.getClientRects().length,action+' takes the row out at the press.');
  finishPost({reason:action+' failed.'});
  await changed(()=>row.getClientRects().length && row.textContent.includes(action+' failed.') && !form.dataset.sending);
  form=await openItem();
  check(form.elements.words.value==='Use the short menu.',action+' keeps the words.');
 }
""", add_item=False, open_number=item.number, reduced_motion=True)

    @unittest.skipUnless(shutil.which("google-chrome"), "Chrome is required for browser checks")
    def test_each_action_takes_its_answered_row_out_at_the_press(self) -> None:
        """Each action of an item reads its answer at the press, whatever the action does (List 6338)."""
        state = list_records.ItemState
        kind = list_records.ItemType
        list_settings.write_model(list_records.folder(MORTY.id), list_settings.Model.NEW)
        plain = self.answered_item("Check the menu")
        _ = the_list.update(MORTY.id, plain.id, {"tags": (list_records.Tag("speed"),)}, source="morty")
        parked = self.ask_question_on(self.add("Check the parked menu"))
        _ = the_list.park(MORTY.id, parked.id, NOW + timedelta(days=2), source="nate")
        self.answer_studio_question(parked)
        scheduled = self.answered_item("Check the time")
        start = list_records.ScheduledRun(datetime(2099, 11, 27, 21, tzinfo=UTC), "Check the time.")
        _ = the_list.update(MORTY.id, scheduled.id, {"state": state.SCHEDULED, "schedule": start}, source="morty")
        repaired = self.answer_question_on(self.file_repaired_report("Fix the menu"))
        paused = self.answer_question_on(self.add("Resume the work", marks=frozenset({list_records.ItemMark.PAUSED})))
        top = self.answered_item("Finish the menu first")
        _ = the_list.make_top_priority(MORTY.id, top.id)
        study = self.answer_question_on(self.add("Study the page", state.DELIVERED, item_type=kind.INVESTIGATION))
        design = self.answer_question_on(the_list.add(
            MORTY.id, "Design the page", owner=OWNER.id, source="nate", mockup=list_design.MockupChoice.FIRST,
            changes={"item_type": kind.ENHANCEMENT, "state": state.NEW}))
        ask = self.answered_item("Choose the width")
        _ = the_list.add_ask(MORTY.id, ask.id, kind=list_records.AskKind.APPROVAL, target=OWNER.id,
                             what="Check approval.", why="The change needs approval.", config=False,
                             requester=MORTY.id, source="morty")
        edited = self.add("Edit the menu", evidence=f"{images.PAGE_PATH}#image=22950000a001")
        self.add_after(edited, plain.number)
        _ = self.answer_question_on(edited)
        numbers = {"edited": edited.number, "plain": plain.number, "parked": parked.number, "scheduled": scheduled.number,
                   "repaired": repaired.number, "paused": paused.number, "top": top.number, "study": study.number,
                   "design": design.number, "ask": ask.number}
        self.browser_action_sequence(WAIT_FOR_LIST_CHANGE + "const numbers=" + json.dumps(numbers) + ";"
                                     + "const failureHtml=" + json.dumps(page_frame.action_failure(None)) + r""";
 const itemRow=name=>document.querySelector('[data-list-item][data-number="'+numbers[name]+'"]');
 const openForm=async name=>{
  const current=itemRow(name);
  if(!recordIsOpen(current)) current.querySelector('.list-toggle').click();
  await waitForAction(()=>recordDetails(current).querySelector('[data-feedback-form]'));
  return recordDetails(current).querySelector('[data-feedback-form]');
 };
 const button=value=>target=>submit(value,target);
 const edit=name=>()=>{
  itemRow('edited').querySelector('[data-edit-'+name+']').click();
  const editor=itemRow('edited').querySelector('[data-'+name+'-editor]');
  check(itemRow('edited').getClientRects().length,'An open '+name+' editor keeps the row.');
  editor.elements[name].value='A new '+name;
  editor.requestSubmit();
 };
 const draftOf=name=>()=>itemRow('edited').querySelector('[data-'+name+'-editor]').elements[name].value==='A new '+name;
 const actions=[
  ['Close item','plain',button('remove')],
  ['Park','plain',target=>{target.elements.until.value='2099-12-01T09:00';submit('park',target);}],
  ['Park until delivered','plain',button('park-until-delivered')],
  ['Make top priority','plain',button('top')],
  ['Remove tag','plain',()=>itemRow('plain').querySelector('[data-open-tag-editor] [data-value-pill="speed"] button').click()],
  ['Add tag','plain',()=>{
   const input=itemRow('plain').querySelector('[data-open-tag-editor] input');
   input.focus();
   input.value='menu';
   input.dispatchEvent(new Event('input',{bubbles:true}));
   input.dispatchEvent(new KeyboardEvent('keydown',{key:'Enter',bubbles:true,cancelable:true}));
  }],
  ['Unpark','parked',button('unpark')],
  ['Schedule','scheduled',target=>{
   target.querySelector('[data-later-toggle]').click();
   target.querySelector('[data-schedule-words]').value='Check the new time.';
   submit('park',target);
  }],
  ['Start now','scheduled',button('start-now')],
  ['Not fixed','repaired',target=>{target.elements.words.value='The menu is closed.';submit('not works',target);}],
  ['Works','repaired',button('works')],
  ['Unpause','paused',button('unpause')],
  ['Clear top priority','top',button('clear-top')],
  ['Turn into a Bug','study',target=>{
   target.querySelector('[data-work-item-toggle]').click();
   target.querySelector('[data-work-item-menu] [data-target="Bug"]').click();
  }],
  ['Choose mockup','design',target=>target.querySelector('.mockup-setting button[name="action"]').click()],
  ['Answer an ask','ask',()=>itemRow('ask').querySelector('[data-go-form] button').click()],
  ['Edit the title','edited',edit('title'),draftOf('title')],
  ['Edit the description','edited',edit('description'),draftOf('description')],
  ['Change the start time','edited',()=>{
   const choice=itemRow('edited').querySelector('[data-start-delay-choice]');
   choice.value='1';
   choice.dispatchEvent(new Event('change',{bubbles:true}));
  }],
  ['Link an item','edited',()=>{
   itemRow('edited').querySelector('[data-sequence-add]').click();
   const input=itemRow('edited').querySelector('[data-link-add-input]');
   input.value='#'+numbers.top;
   input.dispatchEvent(new KeyboardEvent('keydown',{key:'Enter',bubbles:true}));
  },()=>itemRow('edited').querySelector('[data-link-add-input]').value==='#'+numbers.top],
  ['Remove a link','edited',()=>itemRow('edited').querySelector('[data-unlink-item]').click()],
  ['Delete a picture','edited',target=>{
   // This fixture has no picture store, so add the delete button of the server.
   const list=itemRow('edited').querySelector('.item-links ul'),line=list.querySelector('li');
   list.dataset.request=target.elements.request.value;
   list.dataset.token=target.elements.token.value;
   list.insertAdjacentHTML('afterend',failureHtml);
   line.dataset.listPicture=line.querySelector('a').hash.split('=')[1];
   line.insertAdjacentHTML('beforeend','<button type="button" data-delete-picture>Delete picture</button>');
   line.querySelector('[data-delete-picture]').click();
  },()=>[...itemRow('edited').querySelectorAll('.item-links *')].some(part=>!part.children.length &&
   part.textContent.includes('Delete a picture failed.') && part.getClientRects().length)],
 ];
 for(const [label,name,press,returns=()=>true] of actions){
  show('answered');
  const item=itemRow(name);
  if(!item.getClientRects().length){check(false,label+' starts in Answered.');continue;}
  const target=await openForm(name),count=requests.length;
  await waitForAction(()=>!target.dataset.sending);
  press(target);
  check(!item.getClientRects().length,label+' takes the row out at the press.');
  try{
   await waitForAction(()=>requests.length>count);
   finishPost({reason:label+' failed.'});
   await waitForAction(()=>itemRow(name).getClientRects().length && itemRow(name).textContent.includes(label+' failed.'));
   check(returns(),label+' shows its words or its reason again.');
  }catch(error){check(false,label+' brings the row back with the reason. '+error.message);}
 }
""", add_item=False, open_number=plain.number, reduced_motion=True)

    @unittest.skipUnless(shutil.which("google-chrome"), "Chrome is required for browser checks")
    def test_undo_brings_an_answered_row_back_with_its_words(self) -> None:
        item = self.answered_item("Check the menu")
        _ = write_config_fixture(conf.path("review_links"), "undo_seconds=30\n")
        with self.studio_review_server() as origin:
            self.open_studio_review_fixture(origin, "?show=answered")
            self.studio_review_check(f"const item=row({item.number});" + r"""
 await openRow(item);
 const form=recordDetails(item).querySelector('[data-feedback-form]'),words=form.elements.words;
 words.value='Use the short menu.';
 words.dispatchEvent(new Event('input',{bubbles:true}));
 form.querySelector('[value="tell"]').click();
 check(!item.getClientRects().length,'Tell takes the row out at the press.');
 const undo=()=>top.document.querySelector('[data-send-undo] button');
 await until(undo);
 check(!item.getClientRects().length,'The row stays out during the Undo time.');
 undo().click();
 await until(()=>item.getClientRects().length && !form.dataset.sending);
 check(item.dataset.replyChip==='answered' && words.value==='Use the short menu.','Undo keeps the answer unread and the words.');
""")
        self.assertTrue(list_records.unread_answer_ids(list_records.load(MORTY.id, item.id)))

    @unittest.skipUnless(shutil.which("google-chrome"), "Chrome is required for browser checks")
    def test_the_first_list_after_a_saved_action_keeps_an_answered_row_out(self) -> None:
        """The server read ends with the save, so the new list agrees with the press (List 6338)."""
        linked = self.add("Check the window", list_records.ItemState.DELIVERED)
        tagged = self.answered_item("Check the tag")
        asked = self.answered_item("Choose the width")
        _ = the_list.add_ask(MORTY.id, asked.id, kind=list_records.AskKind.APPROVAL, target=OWNER.id,
                             what="Check approval.", why="The change needs approval.", config=False,
                             requester=MORTY.id, source="morty")
        _ = the_list.mark_read(MORTY.id, linked.id, source="nate")
        _ = write_config_fixture(conf.path("review_links"), "undo_seconds=0\n")
        helpers = f"const linked={linked.number},tagged={tagged.number},asked={asked.number};" + r"""
 const shown=number=>Boolean(row(number)?.getClientRects().length);
 const leaves=async(number,press,label)=>{
  check(shown(number),label+' starts in Answered.');
  press();
  check(!shown(number),label+' takes the row out at the press.');
  // Only the new list changes the reply of the row.
  await ready(()=>row(number).dataset.replyChip!=='answered','the list after '+label,null);
  check(!shown(number),label+' keeps the row out in the new list.');
 };
"""
        with (patch.object(change_page, "send_to_staff", return_value=None),
              self.studio_linked_changes_fixture(linked) as (_, page, status, _deliveries)):
            for number, step in enumerate((r"""
 await openRow(row(linked));
 await leaves(linked,()=>{
  const form=recordDetails(row(linked)).querySelector('[data-feedback-form]');
  form.elements.words.value='Use the short menu.';
  form.elements.words.dispatchEvent(new Event('input',{bubbles:true}));
  form.querySelector('[value="tell"]').click();
 },'Tell with only a linked reply');
""", r"""
 await openRow(row(linked));
 await ready(()=>change(2),'the linked change',null);
 await leaves(linked,()=>thumb(2,'works').click(),'Works on a linked Change');
 await openRow(row(tagged));
 const words=recordDetails(row(tagged)).querySelector('[data-feedback-form]').elements.words;
 words.value='A draft for later.';
 words.dispatchEvent(new Event('input',{bubbles:true}));
 await leaves(tagged,()=>{
  const input=row(tagged).querySelector('[data-open-tag-editor] input');
  input.focus();
  input.value='menu';
  input.dispatchEvent(new Event('input',{bubbles:true}));
  input.dispatchEvent(new KeyboardEvent('keydown',{key:'Enter',bubbles:true,cancelable:true}));
 },'Add tag with a draft');
 check(document.activeElement!==document.body,'The keyboard focus moves to a row that shows.');
 await openRow(row(asked));
 await leaves(asked,()=>row(asked).querySelector('[data-go-form] button').click(),'An answer to an ask');
 document.querySelector('[data-filter-row="show"] [data-filter-value="all"]').click();
 await openRow(row(tagged));
 check(recordDetails(row(tagged)).querySelector('[data-feedback-form]').elements.words.value==='A draft for later.',
  'The draft stays saved.');
""", r"""
 document.querySelector('[data-filter-row="show"] [data-filter-value="all"]').click();
 await openRow(row(linked));
 const replies=()=>recordDetails(row(linked)).querySelector('[data-feedback-form]').elements.change_read;
 const editor=()=>row(linked).querySelector('[data-title-editor]');
 check(replies()?.value && editor().dataset.changeRead,'The detail and the title have the unread linked reply.');
 const send=window.fetch;
 let release;
 const held=new Promise(resolve=>{release=resolve;});
 // Hold the next list, so the title keeps the signed request from before Mark read.
 window.fetch=async(path,options={})=>{
  const url=new URL(path,location.href);
  if(options.method!=='POST' && url.pathname===location.pathname && !url.search) await held;
  return send(path,options);
 };
 try{
  recordDetails(row(linked)).querySelector('[data-feedback-form] [value="read"]').click();
  await ready(()=>!replies(),'the detail after Mark read',null);
  check(editor().dataset.changeRead,'The title keeps the request from before Mark read.');
  row(linked).querySelector('[data-edit-title]').click();
  editor().elements.title.value='Check the wide window';
  editor().requestSubmit();
  await ready(()=>!editor().hasAttribute('data-send-pending'),'the end of the title save',null);
  check(editor().hidden,'The title saves: '+editor().nextElementSibling.textContent);
 }finally{release();window.fetch=send;}
"""), start=1):
                change_review.record_review_log(page.review_list, f"C{number}", "Answer: The window stays open.",
                                                page.production, OWNER.id, event_time=NOW + timedelta(minutes=number))
                self.check_studio_linked_changes(helpers + r"""
 await refreshList();
 if(answerChip().getAttribute('aria-pressed')!=='true') answerChip().click();
 await ready(()=>row(linked).dataset.replyChip==='answered' && shown(linked),'the unread linked reply',null);
""" + step)
            self.assertEqual(list_page.signed_tag_request(status.root, MORTY.id, linked.id)["change_read"], "")
            self.assertEqual(list_records.load(MORTY.id, linked.id).title, "Check the wide window")
        for item in (tagged, asked):
            self.assertFalse(list_records.unread_answer_ids(list_records.load(MORTY.id, item.id)))

    @unittest.skipUnless(shutil.which("google-chrome"), "Chrome is required for browser checks")
    def test_a_go_and_a_no_in_the_go_box_read_the_answer_of_a_linked_change(self) -> None:
        item = self.add("Check the window")
        _ = the_list.mark_read(MORTY.id, item.id, source="nate")
        _ = write_config_fixture(conf.path("review_links"), "undo_seconds=0\n")
        with (patch.object(change_page, "send_to_staff", return_value=None),
              patch.object(for_you, "read_for_console", return_value=for_you.ForYouSnapshot((), (), members=staff.snapshot())),
              self.studio_linked_changes_fixture(item) as (_, page, status, _deliveries)):
            for number, answer in enumerate(("go", "no"), start=1):
                ask = the_list.add_ask(MORTY.id, item.id, kind=list_records.AskKind.GO, target=OWNER.id,
                                       what=f"Run gate {number}.", why="The gate needs a Go.", config=False,
                                       requester=MORTY.id, source="morty")
                change_review.record_review_log(page.review_list, f"C{number}", "Answer: The window stays open.",
                                                page.production, OWNER.id, event_time=NOW + timedelta(minutes=number))
                self.check_studio_linked_changes(f"const number={item.number},answer={json.dumps(answer)};" + r"""
 const select=show=>document.querySelector('[data-filter-row="show"] [data-filter-value="'+show+'"]').click();
 const shown=()=>Boolean(row(number)?.getClientRects().length);
 const send=()=>document.querySelector('[data-stops-now] [data-action]:not([hidden]) [data-go-box-form="'+answer+'"] button');
 await refreshList();
 select('answered');
 await ready(()=>row(number).dataset.replyChip==='answered' && shown(),'the unread linked reply',null);
 select('needs-me');
 dispatchEvent(new MessageEvent('message',{origin:location.origin,data:'for-you-completed'}));
 await ready(send,'the Go request',null);
 send().click();
 select('answered');
 check(!shown(),answer+' takes the row out at the press.');
 // Only the new list changes the reply of the row.
 await ready(()=>row(number).dataset.replyChip!=='answered','the list after '+answer,null);
 check(!shown(),answer+' keeps the row out in the new list.');
""")
                self.assertEqual(list_page.signed_tag_request(status.root, MORTY.id, item.id)["change_read"], "")
                saved = next(row for row in list_records.load(MORTY.id, item.id).asks if row.ask_id == ask.ask_id)
                self.assertFalse(saved.is_open)

    def add_go_ask(self, item: list_records.ListItem) -> list_records.Ask:
        return the_list.add_ask(MORTY.id, item.id, kind=list_records.AskKind.GO, target=OWNER.id, what="Run the gate.",
                                why="The gate needs a Go.", config=False, requester=MORTY.id, source="morty")

    def check_go_kept_the_answer_unread(self, item: list_records.ListItem) -> None:
        saved = list_records.load(MORTY.id, item.id)
        self.assertFalse(any(ask.is_open for ask in saved.asks))
        self.assertTrue(list_records.unread_answer_ids(saved))

    @unittest.skipUnless(shutil.which("google-chrome"), "Chrome is required for browser checks")
    def test_a_go_box_newer_than_the_list_leaves_the_new_answer_unread(self) -> None:
        items = {answer: self.add(f"Check the {answer} window") for answer in ("go", "no")}
        for item in items.values():
            _ = self.add_go_ask(item)
        _ = write_config_fixture(conf.path("review_links"), "undo_seconds=0\n")
        with (patch.object(change_page, "send_to_staff", return_value=None),
              patch.object(for_you, "read_for_console", return_value=for_you.ForYouSnapshot((), (), members=staff.snapshot())),
              self.studio_review_server() as origin):
            self.open_studio_review_fixture(origin, "#show=needs-me")
            # Hold each new list, so the rows stay older than the Go box.
            _ = self.studio_evaluate("""(()=>{
 const send=window.fetch,held=new Promise(resolve=>{window.releaseList=resolve;});
 window.fetch=async(path,options={})=>{
  const url=new URL(path,location.href);
  if(options.method!=='POST' && url.pathname===location.pathname) await held;
  return send(path,options);
 };
})()""")
            for item in items.values():
                _ = self.answer_question_on(item)
            numbers = json.dumps({answer: item.number for answer, item in items.items()})
            self.studio_review_check(f"const numbers={numbers};" + r"""
 const late=label=>new Promise(resolve=>setTimeout(()=>resolve('Timed out: '+label),8000));
 const form=(answer,number)=>document.querySelector('[data-stops-now] [data-action^="list-go/"][data-list-key$="/L'+number+'"]:not([hidden]) [data-go-box-form="'+answer+'"]');
 for(const [answer,number] of Object.entries(numbers)){
  dispatchEvent(new MessageEvent('message',{origin:location.origin,data:'for-you-completed'}));
  await until(()=>{
   const update=form(answer,number)?.elements.seen_update?.value;
   return update && !row(number).dataset.titleRequest.includes(update);
  },late('the newer Go request for '+answer));
  check(row(number).dataset.replyChip!=='answered',answer+' starts before the List shows the answer.');
  form(answer,number).querySelector('button').click();
  await until(()=>!form(answer,number),late(answer));
 }
 window.releaseList();
 document.querySelector('[data-filter-row="show"] [data-filter-value="answered"]').click();
 for(const number of Object.values(numbers))
  await until(()=>row(number).dataset.replyChip==='answered' && row(number).getClientRects().length,late('the new answer in Answered'));
""")
        for item in items.values():
            self.check_go_kept_the_answer_unread(item)

    @unittest.skipUnless(shutil.which("google-chrome"), "Chrome is required for browser checks")
    def test_a_go_before_its_row_loads_leaves_the_answer_unread(self) -> None:
        items = [self.add(f"Studio item {number}", number=number) for number in range(1, 42)]
        item = self.answer_question_on(items[-1])
        _ = self.add_go_ask(item)
        _ = write_config_fixture(conf.path("review_links"), "undo_seconds=0\n")
        # The rows below the first screen do not arrive before the press.
        script = list_page.SCRIPT.replace("const savedStudioTop=", r"""
 const rowsHeld=new Promise(resolve=>{window.releaseRows=resolve;}),fixtureFetch=window.fetch;
 window.fetch=async(path,options)=>{
  if(options?.headers?.['X-Studio-Rows']) await rowsHeld;
  return fixtureFetch(path,options);
 };
const savedStudioTop=""", 1)
        self.assertNotEqual(script, list_page.SCRIPT)
        with (patch.object(list_page, "SCRIPT", script), patch.object(change_page, "send_to_staff", return_value=None),
              patch.object(for_you, "read_for_console", return_value=for_you.ForYouSnapshot((), (), members=staff.snapshot())),
              self.studio_review_server() as origin):
            self.open_studio_review_fixture(origin, "?show=parked#show=needs-me")
            self.studio_review_check(f"const number={item.number};" + r"""
 const late=label=>new Promise(resolve=>setTimeout(()=>resolve('Timed out: '+label),8000));
 const send=()=>document.querySelector('[data-stops-now] [data-action]:not([hidden]) [data-go-box-form="go"] button');
 await until(send,late('the Go request'));
 check(!row(number),'The row is not loaded at the press.');
 send().click();
 await until(()=>!send(),late('the Go'));
 window.releaseRows();
 document.querySelector('[data-filter-row="show"] [data-filter-value="answered"]').click();
 await until(()=>row(number)?.dataset.replyChip==='answered' && row(number).getClientRects().length,late('the answer in Answered'));
""")
        self.check_go_kept_the_answer_unread(item)

    @unittest.skipUnless(shutil.which("google-chrome"), "Chrome is required for browser checks")
    def test_an_item_link_waits_for_the_rows_that_still_load(self) -> None:
        items = [self.add(f"Studio item {number}", number=number) for number in range(1, 42)]
        self.add_after(items[0], 41)
        # The rows below the first screen do not arrive before the press.
        script = list_page.SCRIPT.replace("const savedStudioTop=", r"""
 const rowsHeld=new Promise(resolve=>{window.releaseRows=resolve;}),fixtureFetch=window.fetch;
 window.fetch=async(path,options)=>{
  if(options?.headers?.['X-Studio-Rows']) await rowsHeld;
  return fixtureFetch(path,options);
 };
const savedStudioTop=""", 1)
        self.assertNotEqual(script, list_page.SCRIPT)
        with patch.object(list_page, "SCRIPT", script), self.studio_review_server() as origin:
            for number, ending in ((41, "dialog.querySelector('[data-list-item][data-number=\"41\"]')"),
                                   (99, "status()==='Item #99 is not on the List'")):
                with self.subTest(number=number):
                    self.open_studio_review_fixture(origin)
                    self.studio_review_check(f"const number={number},ended=()=>{ending};" + r"""
 const late=label=>new Promise(resolve=>setTimeout(()=>resolve('Timed out: '+label),8000));
 const status=()=>dialog.querySelector('[data-list-linked-overlay] [role="status"]')?.textContent;
 const link=(await openRow(row(1))).querySelector('[data-sequence-number="41"] [data-list-linked-card]');
 link.href=link.href.replace('L41','L'+number);
 check(!row(41),'The row is not loaded at the press.');
 link.click();
 await paint();
 check(status()==='Loading the item…','The item says that it loads: '+status());
 window.releaseRows();
 await until(ended,late('the end of the wait'));
""")

    @unittest.skipUnless(shutil.which("google-chrome"), "Chrome is required for browser checks")
    def test_a_sequence_change_shows_the_reason_of_a_failed_read(self) -> None:
        item, other = self.answered_item("Check the menu"), self.add("Read the menu")
        _ = write_config_fixture(conf.path("review_links"), "undo_seconds=0\n")
        with (self.studio_review_server() as origin,
              patch.object(the_list, "mark_read_after_action", side_effect=OSError("The item is locked.")),
              redirect_stderr(io.StringIO()) as errors):
            self.open_studio_review_fixture(origin, "?show=answered")
            self.studio_review_check(f"const item=()=>row({item.number}),number={item.number},other={other.number};" + r"""
 await openRow(item());
 item().querySelector('[data-sequence-add]').click();
 const input=item().querySelector('[data-link-add-input]');
 input.value='#'+other;
 input.dispatchEvent(new KeyboardEvent('keydown',{key:'Enter',bubbles:true}));
 check(!item().getClientRects().length,'The link takes the row out at the press.');
 const status=document.querySelector('[data-hidden-action-status]');
 const late=new Promise(resolve=>setTimeout(()=>resolve('The reason of the failed read did not show.'),8000));
 await until(()=>!status.hidden && status.textContent.includes('Item '+number+': The answer is still unread.'),late);
 await until(()=>item().getClientRects().length,late);
""")
        self.assertIn("The item is locked.", errors.getvalue())
        self.assertTrue(list_records.unread_answer_ids(list_records.load(MORTY.id, item.id)))

    @unittest.skipUnless(shutil.which("google-chrome"), "Chrome is required for browser checks")
    def test_a_tag_removal_reads_the_answer_when_its_undo_time_ends(self) -> None:
        item = self.answered_item("Check the tag")
        _ = the_list.update(MORTY.id, item.id, {"tags": (list_records.Tag("speed"),)}, source="morty")
        _ = write_config_fixture(conf.path("review_links"), "undo_seconds=30\n")
        start = f"const item=()=>row({item.number});" + r"""
 const shown=()=>Boolean(item().getClientRects().length),notice=()=>document.querySelector('.list-tag-notice');
 const removeTag=async()=>{
  await openRow(item());
  check(shown(),'The row starts in Answered.');
  item().querySelector('[data-open-tag-editor] [data-value-pill="speed"] button').click();
  check(!shown(),'The removal takes the row out at the press.');
  await until(notice);
  check(!shown(),'The row stays out during the Undo time.');
 };
"""
        with self.studio_review_server() as origin:
            self.open_studio_review_fixture(origin, "?show=answered")
            for end, unread, steps in (("Undo", True, r"""
 notice().querySelector('button').click();
 await until(shown);
 await until(()=>!notice() && JSON.parse(item().dataset.tags).includes('speed'));
 check(shown() && item().dataset.replyChip==='answered','Undo brings the row back unread.');
"""), ("time", False, r"""
 notice().getAnimations()[0].finish();
 await until(()=>item().dataset.replyChip!=='answered');
 check(!shown(),'The new list keeps the row out.');
""")):
                with self.subTest(end=end):
                    self.studio_review_check(start + "await removeTag();")
                    self.assertTrue(list_records.unread_answer_ids(list_records.load(MORTY.id, item.id)))
                    self.studio_review_check(start + steps)
                    saved = list_records.load(MORTY.id, item.id)
                    self.assertEqual((bool(list_records.unread_answer_ids(saved)), bool(saved.tags)), (unread, unread))

    @unittest.skipUnless(shutil.which("google-chrome"), "Chrome is required for browser checks")
    def test_a_list_from_before_the_press_does_not_bring_an_answered_row_back(self) -> None:
        item = self.answered_item("Check the menu")
        _ = write_config_fixture(conf.path("review_links"), "undo_seconds=0\n")
        with patch.object(change_page, "send_to_staff", return_value=None), self.studio_review_server() as origin:
            self.open_studio_review_fixture(origin, "?show=answered")
            self.studio_review_check(f"const item=()=>row({item.number});" + r"""
 await openRow(item());
 const fetchPage=window.fetch.bind(window);
 let oldList,releaseOldList;
 window.fetch=async(path,options={})=>{
  const response=await fetchPage(path,options);
  if(oldList || options.method==='POST' || new URL(path,location.href).search) return response;
  oldList=true;
  await new Promise(resolve=>{releaseOldList=resolve;document.body.dataset.oldListHeld='true';});
  return response;
 };
 document.dispatchEvent(new Event('visibilitychange'));
 await until(()=>releaseOldList);
 const form=recordDetails(item()).querySelector('[data-feedback-form]');
 form.elements.words.value='Use the short menu.';
 form.elements.words.dispatchEvent(new Event('input',{bubbles:true}));
 form.querySelector('[value="tell"]').click();
 check(!item().getClientRects().length,'Tell takes the row out at the press.');
 const returned=[];
 const watch=new MutationObserver(()=>{if(item()?.getClientRects().length) returned.push(item().dataset.replyChip);});
 watch.observe(document.body,{subtree:true,childList:true,attributes:true});
 releaseOldList();
 await until(()=>item()?.dataset.replyChip==='answering');
 watch.disconnect();
 check(!returned.length && !item().getClientRects().length,'The row stays out of Answered: '+returned);
 document.querySelector('[data-filter-row="show"] [data-filter-value="answering"]').click();
 check(item().getClientRects().length,'The new list shows the row in Answering.');
""")

    @unittest.skipUnless(shutil.which("google-chrome"), "Chrome is required for browser checks")
    def test_question_actions_take_an_answered_row_out_at_the_press(self) -> None:
        self.file_answered_studio_question()
        self.browser_action_sequence(WAIT_FOR_LIST_CHANGE + r"""
 for(const action of ['question','read','work-item-bug']){
  show('answered');
  form=await openItem();
  if(action==='question'){
   form.elements.words.value='Does it fit?';
   form.elements.words.dispatchEvent(new Event('input',{bubbles:true}));
  }
  check(row.getClientRects().length,action+' starts in Answered.');
  if(action==='work-item-bug') form.querySelector('[data-work-item-toggle]').click();
  submit(action);
  check(!row.getClientRects().length,action+' takes the row out at the press.');
  finishPost({reason:action+' failed.'});
  await changed(()=>row.getClientRects().length && row.textContent.includes(action+' failed.') && !form.dataset.sending);
 }
""", add_item=False, reduced_motion=True)

    @unittest.skipUnless(shutil.which("google-chrome"), "Chrome is required for browser checks")
    def test_a_question_card_takes_an_answered_row_out_at_the_press(self) -> None:
        _ = self.studio_team_question()
        with self.studio_review_server() as origin:
            self.open_studio_review_fixture(origin, "?show=all")
            self.studio_review_check(REFUSE_REVIEW + r"""
 const item=row(1),button=action=>recordDetails(item).querySelector('[data-studio-question-card] [value="'+action+'"]');
 // The item also has an answer that nate did not read.
 item.dataset.replyChip='answered';
 item.dataset.agentQuestion='false';
 document.querySelector('[data-filter-row="show"] [data-filter-value="answered"]').click();
 for(const action of ['question','answer']){
  await openRow(item);
  await until(()=>button(action));
  const form=button(action).form,words=form.elements.feedback;
  words.value='Use the wide layout.';
  words.dispatchEvent(new Event('input',{bubbles:true}));
  check(item.getClientRects().length,action+' starts in Answered.');
  button(action).click();
  check(!item.getClientRects().length,action+' takes the row out at the press.');
  await until(()=>reply);
  reply();
  reply=undefined;
  await until(()=>item.getClientRects().length && !form.dataset.sending);
  check(document.body.textContent.includes('Disk full.') && words.value==='Use the wide layout.',action+' shows the reason and keeps the words.');
 }
""")

    def question_item_with_an_unread_answer(self) -> list_records.ListItem:
        item = self.studio_team_question()
        reply = list_exchange.Exchange(
            list_exchange.Source.SCOPED_REPLY, "submission/question/width", "followup:1",
            list_exchange.Direction.ANSWER_TO_NATE, "Which width?", NOW, list_exchange.Nate.USER, OWNER.id,
            list_exchange.ExchangeAnswer("Use 800 pixels.", NOW, list_exchange.AnswerRead.UNREAD))
        with the_list.lock_exchange_source(reply.source_key) as source:
            _ = the_list.file_exchanges(source, (reply,), reply.question,
                                        linked=list_destination.ListDestination(MORTY.id, item.number),
                                        owner=OWNER.id, members=staff.snapshot())
        self.assertTrue(list_records.unread_answer_ids(list_records.load(MORTY.id, item.id)))
        return item

    @unittest.skipUnless(shutil.which("google-chrome"), "Chrome is required for browser checks")
    def test_disabled_item_and_question_buttons_match_tell(self) -> None:
        _ = self.studio_team_question()
        item = self.add("Check the update", number=2)
        _ = the_list.update(MORTY.id, item.id, {"producer": DWIGHT.id}, source="morty")
        with self.studio_review_server() as origin:
            self.open_studio_review_fixture(origin, "?show=all")
            self.studio_review_check(REFUSE_REVIEW + r"""
 const opacity=button=>Number(getComputedStyle(button).opacity);
 let tellColors;
 function checkContrast(buttons){
  const root=document.documentElement,theme=root.dataset.theme;
  try{
   root.dataset.theme='contrast';
   if(buttons[0].value==='tell'){
    const preset=buttons[0].form.querySelector('[data-later-preset]');
    check(preset.disabled && getComputedStyle(preset).borderTopWidth==='0px','A disabled Park preset must stay borderless.');
    const save=preset.form.querySelector('.later-save button');
    const sample=document.createElement('span');
    sample.style.cssText='color:var(--bg);background:var(--accent)';
    document.body.append(sample);
    const style=getComputedStyle(save),expected=getComputedStyle(sample);
    check(save.disabled && style.color===expected.color && style.backgroundColor===expected.backgroundColor &&
     opacity(save)===0.4,'Disabled Park Save must keep its High contrast colors and opacity.');
    sample.remove();
   }
   for(const button of buttons){
    for(const animation of button.getAnimations()) if(animation instanceof CSSTransition) animation.finish();
    const style=getComputedStyle(button);
    const colors=[style.color,style.backgroundColor,style.borderColor].join('/');
    if(button.value==='tell') tellColors=colors;
    check(style.opacity==='1' && colors===tellColors,button.textContent+' must match disabled Tell in High contrast.');
   }
  }finally{
   if(theme===undefined) delete root.dataset.theme;
   else root.dataset.theme=theme;
  }
 }
 async function send(words,buttons,expected){
  words.value='Use the wide layout.';
  words.dispatchEvent(new Event('input',{bubbles:true}));
  const [submit]=buttons;
  submit.click();
  await until(()=>reply);
  const grey=expected ?? opacity(submit);
  check(grey<1,'Tell must dim during the send.');
  for(const button of buttons){
   const style=getComputedStyle(button);
   check(button.disabled && opacity(button)===grey && style.cursor==='default',button.textContent+' must match disabled Tell.');
  }
  checkContrast(buttons);
  reply();
  reply=undefined;
  await until(()=>!words.form.dataset.sending);
  for(const button of buttons){
   check(button.isConnected && !button.disabled && opacity(button)===1,button.textContent+' must return to full opacity.');
  }
  return grey;
 }
 const form=(await openRow(row(2))).querySelector('[data-feedback-form]');
 const buttons=['tell','remove','read','question'].map(value=>form.querySelector('button[value="'+value+'"]'));
 buttons.push(form.querySelector('[data-later-toggle]'));
 const grey=await send(form.elements.words,buttons);
 const detail=await openRow(row(1));
 await until(()=>detail.querySelector('[data-studio-question-card] [value="answer"]'));
 const answer=detail.querySelector('[data-studio-question-card] [value="answer"]');
 await send(answer.form.elements.feedback,[answer,answer.form.querySelector('[value="question"]')],grey);
""")

    @unittest.skipUnless(shutil.which("google-chrome"), "Chrome is required for browser checks")
    def test_a_saved_question_card_reads_the_other_answer_of_the_item(self) -> None:
        item = self.question_item_with_an_unread_answer()
        _ = write_config_fixture(conf.path("review_links"), "undo_seconds=0\n")
        with patch.object(change_page, "send_to_staff", return_value=None), self.studio_review_server() as origin:
            self.open_studio_review_fixture(origin, "?show=all")
            self.studio_review_check(r"""
 const item=row(1),button=()=>recordDetails(item).querySelector('[data-studio-question-card] [value="answer"]');
 check(item.dataset.unreadAnswer==='true','The item has an unread answer.');
 await openRow(item);
 await until(button);
 const words=button().form.elements.feedback;
 words.value='Use the wide layout.';
 words.dispatchEvent(new Event('input',{bubbles:true}));
 button().click();
 await until(()=>row(1)?.dataset.unreadAnswer!=='true');
""")
        self.assertFalse(list_records.unread_answer_ids(list_records.load(MORTY.id, item.id)))

    @unittest.skipUnless(shutil.which("google-chrome"), "Chrome is required for browser checks")
    def test_a_saved_question_card_reads_the_other_answer_if_the_page_closes(self) -> None:
        saved = threading.Event()
        save_review = serve.ReviewLinksHandler.save_review

        def save(handler: serve.ReviewLinksHandler, body: str, fields: dict[str, list[str]], attempt: str) -> None:
            save_review(handler, body, fields, attempt)
            saved.set()

        item = self.question_item_with_an_unread_answer()
        _ = write_config_fixture(conf.path("review_links"), "undo_seconds=0\n")
        with (patch.object(change_page, "send_to_staff", return_value=None),
              patch.object(serve.ReviewLinksHandler, "save_review", save), self.studio_review_server() as origin):
            self.open_studio_review_fixture(origin, "?show=all")
            # The page gets no result of the save before it closes.
            self.studio_review_check(r"""
 const fetchPage=window.fetch.bind(window);
 window.fetch=async(url,options)=>{
  const response=await fetchPage(url,options);
  if(url==='/console/studio/card' && options?.method==='POST') await new Promise(()=>{});
  return response;
 };
 const item=row(1),button=()=>recordDetails(item).querySelector('[data-studio-question-card] [value="answer"]');
 check(item.dataset.unreadAnswer==='true','The item has an unread answer.');
 await openRow(item);
 await until(button);
 const words=button().form.elements.feedback;
 words.value='Use the wide layout.';
 words.dispatchEvent(new Event('input',{bubbles:true}));
 button().click();
""")
            self.assertTrue(saved.wait(TEST_HANG_GUARD_SECS))
            self.chrome().navigate("about:blank")
        self.assertFalse(list_records.unread_answer_ids(list_records.load(MORTY.id, item.id)))

    @unittest.skipUnless(shutil.which("google-chrome"), "Chrome is required for browser checks")
    def test_words_for_a_needs_me_item_leave_the_list_at_the_press(self) -> None:
        _ = the_list.add(MORTY.id, "Choose the menu", owner=OWNER.id, source="nate",
                         changes={"state": list_records.ItemState.WORKING,
                                  "marks": frozenset({list_records.ItemMark.NEEDS_ME})})
        self.browser_action_sequence(WAIT_FOR_LIST_CHANGE + r"""
 show('needs-me');
 const words=form.elements.words;
 words.value='Use the short menu.';
 words.dispatchEvent(new Event('input',{bubbles:true}));
 submit('question');
 check(!row.getClientRects().length,'The item leaves Needs me before the reply.');
 finishPost({reason:'Disk full.'});
 await changed(()=>row.getClientRects().length && row.textContent.includes('Disk full.'));
 await openItem();
 submit('tell');
 check(!row.getClientRects().length,'A Tell also leaves Needs me before the reply.');
 finishPost({reason:'Disk full.'});
 await waitForAction(()=>row.getClientRects().length && !form.dataset.sending);
 show('all');
 await openItem();
 submit('tell');
 check(row.getClientRects().length && row.dataset.replyChip==='answering','A Tell keeps the item in All and shows Answering.');
 finishPost({reason:'Disk full.'});
 await waitForAction(()=>!form.dataset.sending);
 check(row.dataset.replyChip!=='answering','The failed Tell removes Answering.');
""", add_item=False, reduced_motion=True)

    @unittest.skipUnless(shutil.which("google-chrome"), "Chrome is required for browser checks")
    def test_failed_reads_hide_the_notice_until_the_retry_fails(self) -> None:
        _ = self.add("Check the sources", number=1)
        markup = self.render_card_fixture(self.root / "reviews", include_counts=False).decode()
        notice = list_page.list_read_notice(["List record L2"])
        markup = markup.replace('<p data-list-linked-read-failure', notice + '<p data-list-linked-read-failure', 1)
        self.browser_action_sequence(WAIT_FOR_LIST_CHANGE + r"""
 const list=document.querySelector('[data-list]');
 const footer=document.createElement('div');
 footer.dataset.listCountsUrl='/counts';list.append(footer);
 for(const name of ['list','linked']){
  const button=list.querySelector('[data-retry-'+name+'-read]'),notice=button.closest('p');
  notice.hidden=false;
  let reply,reads=0;
  window.fetch=()=>new Promise(resolve=>{reads++;reply=()=>resolve(new Response(null,{status:503}));});
  button.click();button.click();
  check(notice.hidden && reads===1,name+' starts one read and hides the failure.');
  reply();
  await changed(()=>!notice.hidden);
  check(notice.isConnected && notice.textContent.includes('Retry'),name+' restores the retry message.');
 }
""", markup=markup, add_item=False)

    @unittest.skipUnless(shutil.which("google-chrome"), "Chrome is required for browser checks")
    def test_failed_conversion_restores_the_question(self) -> None:
        self.file_answered_studio_question()
        self.browser_action_sequence(WAIT_FOR_LIST_CHANGE + r"""
 const before=row.dataset.itemType;
 form.querySelector('[data-work-item-toggle]').click();
 submit('work-item-bug');
 check(!row.getClientRects().length,'Conversion hides the question before the reply.');
 finishPost({reason:'Disk full.'});
 await changed(()=>row.getClientRects().length && row.textContent.includes('Disk full.'));
 check(row.dataset.itemType===before && form.textContent.includes('Bug'),'The question and choices return.');
""", add_item=False, reduced_motion=True)

    @unittest.skipUnless(shutil.which("google-chrome"), "Chrome is required for browser checks")
    def test_unpause_and_tell_restore_the_paused_item_and_draft(self) -> None:
        _ = self.add("Resume the work", number=1, marks=frozenset({list_records.ItemMark.PAUSED}))
        self.browser_action_sequence(WAIT_FOR_LIST_CHANGE + r"""
 const words=form.elements.words;
 words.value='Keep this note.';words.dispatchEvent(new Event('input',{bubbles:true}));
 for(const action of ['unpause','tell']){
  submit(action);
  check(!(action==='tell' ? words : row).getClientRects().length,action+' changes the item before the reply.');
  finishPost({reason:action+' failed.'});
  await changed(()=>row.getClientRects().length && row.textContent.includes(action+' failed.') && !form.dataset.sending);
  check(words.value==='Keep this note.' && !form.querySelector('[value="unpause"]').hidden,action+' keeps the paused draft.');
 }
""", add_item=False, reduced_motion=True)

    @unittest.skipUnless(shutil.which("google-chrome"), "Chrome is required for browser checks")
    def test_linked_feedback_returns_with_the_draft_on_failure(self) -> None:
        with self.studio_linked_changes_fixture():
            self.check_studio_linked_changes(REFUSE_REVIEW + r"""
 await openRow(row(1));
 await openChange(5);
 const card=change(5),words=button(5,'feedback').form.elements.feedback;
 press(5,'feedback','Keep this draft.');
 check(posts===1 && card.getClientRects().length,'The change stays in its place before the reply.');
 reply();
 await until(()=>card.querySelector('[data-change-notice]').textContent.includes('Disk full.'));
 check(words.value==='Keep this draft.','The failed feedback keeps the draft.');
""")

    @unittest.skipUnless(shutil.which("google-chrome"), "Chrome is required for browser checks")
    def test_studio_answer_returns_with_the_draft_on_failure(self) -> None:
        _ = self.studio_team_question()
        with self.studio_review_server() as origin:
            self.open_studio_review_fixture(origin, "#show=question")
            self.studio_review_check(REFUSE_REVIEW + r"""
 const item=row(1);
 await openRow(item);
 const answer=()=>recordDetails(item).querySelector('[data-studio-question-card] [value="answer"]');
 await until(answer);
 const words=answer().form.elements.feedback;
 words.value='Use the wide layout.';
 words.dispatchEvent(new Event('input',{bubbles:true}));
 answer().click();
 const count=()=>document.querySelector('#filter-show-question').dataset.filterCount;
 check(posts===1 && item.hidden,'The answer leaves before the reply.');
 check(count()==='0','The answer changes the count before the reply.');
 reply();
 await until(()=>item.getClientRects().length && item.textContent.includes('Disk full.'));
 check(count()==='1' && words.value==='Use the wide layout.','The failed answer returns the count and the draft.');
""")

    @unittest.skipUnless(shutil.which("google-chrome"), "Chrome is required for browser checks")
    def test_pending_refresh_yields_and_protects_a_pressed_button(self) -> None:
        _ = self.add("A visible row", number=1)
        marker = "const pageRefresh=createPageRefresh("
        probe = "window.readStudio=refresh;window.readSeen=()=>deliveredSeen;"
        script = list_page.SCRIPT.replace(marker, probe + marker)
        with patch.object(list_page, "SCRIPT", script), self.studio_review_server() as origin:
            self.open_studio_review_fixture(origin)
            self.studio_review_check(r"""
 const original=window.fetch;
 const button=row(1).querySelector('.list-toggle');
 const pointer=type=>button.dispatchEvent(new PointerEvent(type,{isPrimary:true,pointerId:9,bubbles:true}));
 let calls=0,active=true;
 window.fetch=async()=>{
  calls++;
  if(calls>1) active=false;
  return new Response(null,{status:202});
 };
 setTimeout(()=>{active=false;},0);
 await window.readStudio(false,()=>active);
 check(calls===1,'The timer stops the next request.');
 const seen=window.readSeen();
 pointer('pointerdown');
 calls=0;
 window.fetch=async()=>{
  calls++;
  if(calls>1) return new Response(null,{status:202});
  return new Response(null,{status:202,headers:{'X-Delivered-Seen':'["held"]'}});
 };
 const read=window.readStudio(false,()=>calls<2);
 await paint();
 check(window.readSeen()===seen,'A pressed button holds the delivery update.');
 pointer('pointerup');
 await read;
 check(window.readSeen()?.has('held'),'The release applies the delivery update.');
 window.fetch=original;
""")

    @unittest.skipUnless(shutil.which("google-chrome"), "Chrome is required for browser checks")
    def test_answered_studio_question_stays_off_the_page(self) -> None:
        item = self.studio_team_question()
        followup = the_list.save_message(MORTY.id, item.id, sender=list_exchange.Nate.USER,
                                         action=list_exchange.ConversationAction.ASK, words="Will the controls fit?",
                                         request="followup", recipient=DWIGHT.id)
        assert followup is not None
        reply = the_list.save_message(MORTY.id, item.id, sender=DWIGHT.id,
                                      action=list_exchange.ConversationAction.REPLY, words="Yes, with the new spacing.",
                                      request="reply", reply_to=followup.message.id)
        assert reply is not None
        self.assertTrue(list_records.unread_answer_ids(reply.item))
        with (patch.object(serve.ReviewLinksHandler, "deliver_review", return_value=change_page.DeliveryConfirmed()),
              self.studio_review_server() as origin):
            self.open_studio_review_fixture(origin, "#show=question")
            self.studio_review_check(r"""
 const original=window.fetch;
 let posts=0,release,requested,continued=0;
 const refreshing=new Promise(resolve=>requested=resolve),held=new Promise(resolve=>release=resolve);
 window.fetch=async(path,options={})=>{
  if(options.method==='POST') posts++;
  else if(posts && String(path).split('?')[0]===location.pathname){
   requested();await held;
   if(continued<2){
    continued++;
    check(!row(1)?.getClientRects().length,'The answer stays hidden during retry '+continued);
    return new Response(null,{status:202});
   }
  }
  return original(path,options);
 };
 const item=row(1);
 await openRow(item);
 const answer=()=>recordDetails(item).querySelector('[data-studio-question-card] [value="answer"]');
 await until(answer);
 const words=answer().form.elements.feedback;
 words.value='Use the wide layout.';
 words.dispatchEvent(new Event('input',{bubbles:true}));
 answer().click();
 await refreshing;
 await paint();
 check(!row(1)?.getClientRects().length,'The answered question stays off the page before the refresh.');
 release();
 await until(()=>!row(1) || row(1)!==item || row(1).dataset.state==='Closed');
 await paint();
 check(continued===2,'Both pending replies precede the new version.');
 check(!row(1)?.getClientRects().length,'The answered question stays off the page after the refresh.');
""")
        saved = list_records.load(MORTY.id, item.id)
        self.assertEqual(saved.state, list_records.ItemState.CLOSED)
        self.assertFalse(list_records.unread_answer_ids(saved))
        self.assertIs(saved.unread_at, list_records.NoTimestamp.UNSET)

    @unittest.skipUnless(shutil.which("google-chrome"), "Chrome is required for browser checks")
    def test_overlay_actions_return_with_words_after_refusal(self) -> None:
        source = self.add("Open the related item", number=1)
        _ = self.add("Check the result", number=2)
        self.add_after(source, 2)
        self.browser_action_sequence(WAIT_FOR_LIST_CHANGE + r"""
 recordDetails(row).querySelector('[data-sequence-number="2"] [data-list-linked-card]').click();
 const overlay=document.querySelector('[data-list-linked-overlay]');
 await changed(()=>overlay.querySelector('[data-feedback-form]'));
 const item=overlay.querySelector('[data-list-item]');
 const listed=document.querySelector('[data-list-item][data-number="2"]'),status=document.querySelector('[data-hidden-action-status]');
 const state=()=>listed.querySelector('[data-label="State"]').textContent.trim(),before=state();
 for(const action of ['read','remove','park']){
  const target=overlay.querySelector('[data-feedback-form]');
  target.elements.words.value='Keep my words.';
  target.elements.words.dispatchEvent(new Event('input',{bubbles:true}));
  target.elements.until.value='2099-12-03';
  submit(action,target);
  check(!item.getClientRects().length,action+' hides the overlay item before the reply.');
  check(listed.dataset.replyChip===item.dataset.replyChip && listed.dataset.unread===item.dataset.unread &&
   listed.dataset.state===item.dataset.state && !('sendHeld' in listed.dataset),action+' shows the new state in the List row.');
  check(action==='read' || state()!==before,action+' changes the State of the List row: '+state());
  finishPost({reason:'Disk full.'});
  await changed(()=>item.getClientRects().length && item.textContent.includes('Disk full.') && !target.dataset.sending);
  check(!listed.hidden && state()===before && status.textContent.includes('Item 2: Disk full.'),
   action+' returns the List row with the reason.');
  check(target.elements.words.value==='Keep my words.',action+' keeps the draft.');
 }
""", add_item=False, reduced_motion=True)

    @unittest.skipUnless(shutil.which("google-chrome"), "Chrome is required for browser checks")
    def test_overlay_shows_one_draft_without_a_text_box_after_refusal(self) -> None:
        source = self.add("Open the related item", number=1)
        _ = self.add("Check the result", number=2)
        self.add_after(source, 2)
        self.browser_action_sequence(r"""
 const overlay=document.querySelector('[data-list-linked-overlay]');
 const openWindow=()=>recordDetails(row).querySelector('[data-sequence-number="2"] [data-list-linked-card]').click();
 const listed=document.querySelector('[data-list-item][data-number="2"]');
 const words='Keep my words.';
 const reviewWords='Keep the Review words.';
 const checkCopy=when=>{
  const review=overlay.querySelector('[data-unsaved-review-key] textarea');
  check(review?.value===reviewWords,when+' keeps the Review words. Found '+review?.value);
  const copies=recordDetails(overlay.querySelector('[data-list-item]')).querySelectorAll(':scope>label>[data-review-draft]');
  check(copies.length===1,when+' shows one draft copy. Found '+copies.length+'.');
  const field=copies[0];
  check(field?.readOnly && field.value===words && field.getClientRects().length &&
   field.closest('label')?.textContent==='Your unsaved words',when+' shows the returned words in a read-only field.');
 };
 openWindow();
 await waitForAction(()=>overlay.querySelector('[data-feedback-form]'));
 const target=overlay.querySelector('[data-feedback-form]');
 target.elements.words.value=words;
 target.elements.words.dispatchEvent(new Event('input',{bubbles:true}));
 submit('tell',target);
 const detail=recordDetails(listed);
 detail.querySelector('[data-feedback-form]').remove();
 reviewDrafts.set('review',{edit:{draft:{feedback:reviewWords}}});
 showReviewDraftNotice('review',detail.querySelector('[data-list-item-content]'));
 // Include the field value in the HTML of the reply.
 const notice=detail.querySelector('[data-unsaved-review-key] textarea');
 notice.defaultValue=notice.value;
 readback=key=>({...itemSnapshots.get(key),detail_revision:'replacement',detail_html:detail.innerHTML});
 finishPost({reason:'Disk full.'});
 await waitForAction(()=>!target.isConnected && overlay.querySelector('[data-list-item-content]'));
 checkCopy('The refusal');
 document.querySelector('[data-list-review-dialog] [data-close]').click();
 openWindow();
 await waitForAction(()=>overlay.querySelector('[data-list-item-content]'));
 checkCopy('The reopened window');
""", add_item=False, reduced_motion=True)

    @unittest.skipUnless(shutil.which("google-chrome"), "Chrome is required for browser checks")
    def test_item_draft_follows_its_item_across_replies_and_windows(self) -> None:
        source = self.add("Ask about the result", number=1)
        target = self.add("Keep the draft", number=2)
        _ = self.add("Check the draft", number=3)
        self.add_after(source, 2)
        self.add_after(target, 3)
        markup = self.render_card_fixture(self.root / "reviews", include_counts=False).decode()
        markup = markup.replace("function giveBackWords(entry,message){",
            "Object.assign(window,{giveBackWords,clearSavedWords,offerReturnedReview});\nfunction giveBackWords(entry,message){", 1)
        self.browser_action_sequence(r"""
 const overlay=document.querySelector('[data-list-linked-overlay]');
 const close=()=>document.querySelector('[data-list-review-dialog] [data-close]').click();
 const open=(item,number)=>recordDetails(item).querySelector('[data-sequence-number="'+number+'"] [data-list-linked-card]').click();
 const other=document.querySelector('[data-list-item][data-number="2"]'),key=other.dataset.key;
 const words='Return these words.';
 const copy=item=>recordDetails(item).querySelector('[data-review-draft]');
 recordDetails(other).querySelector('[data-feedback-form]').remove();
 open(row,2);
 const card=()=>overlay.querySelector('[data-list-item]');
 giveBackWords([key,{words},'words'],'Tell failed.');
 check(copy(card())?.value===words,'The open window shows the returned Tell words.');
 close();
 open(row,2);
 const covered=card();
 check(copy(covered)?.value===words,'The window has a copy before another card covers it.');
 covered.querySelector('[data-edit-description]').click();
 open(covered,3);
 check(card()?.dataset.number==='3','Item 3 covers item 2.');
 clearSavedWords(key,{data:new URLSearchParams({words})});
 close();
 check(card()===covered && !copy(covered),'The restored window has no copy after delivery.');
 giveBackWords([key,{words},'words'],'Tell failed again.');
 open(covered,3);
 // Supply the Review card that Undo returns while item 3 covers the editor.
 const review={kind:'review',frame:document.createElement('iframe'),title:'Review',returnFocus:{key}};
 document.querySelector('[data-list-review-dialog]').append(review.frame);
 offerReturnedReview(review);
 review.offer.querySelector('button').click();
 clearSavedWords(key,{data:new URLSearchParams({words})});
 check(overlay.hidden && copy(covered)?.value===words,'The two cards cover the copy during delivery.');
 close();
 check(!overlay.hidden && card()?.dataset.number==='3','Closing the Review restores item 3.');
 close();
 check(card()===covered && !copy(covered),'Closing both cards removes the delivered words from item 2.');
 close();
 giveBackWords([key,{words},'words'],'Another Tell failed.');
 form.elements.words.value='What was the result?';
 form.elements.words.dispatchEvent(new Event('input',{bubbles:true}));
 submit('question');
 other.querySelector('.list-toggle').click();
 check(recordIsOpen(other) && copy(other)?.value===words,'Item 2 shows the draft before the Ask reply.');
 finishPost({item_state:'Working',detail_revision:'asked',detail_html:initialCards.get(row.dataset.key)});
 await flush();
 check(row.dataset.detailRevision==='asked','Item 1 receives the Ask reply.');
 check(recordIsOpen(other) && copy(other)?.value===words,'The Ask reply for item 1 keeps the draft of item 2.');
""", add_item=False, reduced_motion=True, markup=markup)

    @unittest.skipUnless(shutil.which("google-chrome"), "Chrome is required for browser checks")
    def test_item_window_action_changes_the_list_row(self) -> None:
        list_settings.write_model(list_records.folder(MORTY.id), list_settings.Model.NEW)
        source = self.add("Open the related item", number=1)
        study = self.add("Study the page", list_records.ItemState.DELIVERED, item_type=list_records.ItemType.INVESTIGATION,
                         marks=frozenset({list_records.ItemMark.NEEDS_ME}))
        task = self.add("Fix the page", list_records.ItemState.NEW, item_type=list_records.ItemType.BUG)
        self.add_after(source, study.number, task.number)
        self.browser_action_sequence(f"const number={study.number},task={task.number};" + r"""
 const overlay=document.querySelector('[data-list-linked-overlay]');
 const listed=document.querySelector('[data-list-item][data-number="'+number+'"]'),status=document.querySelector('[data-hidden-action-status]');
 const link=(root,to)=>recordDetails(root).querySelector('[data-sequence-number="'+to+'"] [data-list-linked-card]').click();
 const shown=async to=>{
  await waitForAction(()=>overlay.querySelector('[data-list-item][data-number="'+to+'"] [data-feedback-form]'));
  return overlay.querySelector('[data-list-item]');
 };
 const press=(item,button)=>{
  const target=recordDetails(item).querySelector('[data-feedback-form]');
  target.requestSubmit(target.querySelector(button));
  return finishPost;
 };
 const visible=item=>item.getClientRects().length>0;
 const state=()=>listed.querySelector('[data-label="State"]').textContent.trim(),before=state();
 // A failed Turn into returns the List row.
 link(row,number);
 let item=await shown(number);
 press(item,'[data-target="Bug"]');
 check(listed.hidden,'Turn into hides the List row before the reply.');
 finishPost({reason:'Disk full.'});
 await waitForAction(()=>visible(item) && !listed.hidden);
 check(state()===before && status.textContent.includes('Item '+number+': Disk full.'),'The failed Turn into returns the List row.');
 // A copy of a row that waits for its save shows the item.
 press(item,'[data-target="Bug"]');
 link(item,1);
 link(await shown(1),number);
 item=await shown(number);
 check(visible(item),'The window shows the item again during the save.');
 finishPost({item_state:'Working',item_marks:'[]',needs_me:'false',reply_chip:'',reply_pill:'',unread:'false'});
 await waitForAction(()=>!listed.hidden);
 check(overlay.isConnected && !overlay.hidden && listed.dataset.state==='Working' && state()!==before,
  'The List row shows the saved state behind the open window: '+state());
 link(item,1);
 link(await shown(1),number);
 item=await shown(number);
 check(visible(item) && item.dataset.state==='Working','The window shows the item again after the save.');
 // A failed Make top priority returns the state of the List row.
 const taskRow=document.querySelector('[data-list-item][data-number="'+task+'"]');
 const news=()=>document.querySelector('#filter-show-new').dataset.filterCount;
 link(item,1);
 link(await shown(1),task);
 item=await shown(task);
 const newCount=news();
 press(item,'[value="top"]');
 finishPost({reason:'Disk full.'});
 await waitForAction(()=>item.dataset.state==='New');
 await flush();
 check(taskRow.dataset.state==='New' && news()===newCount,'The failed Make top priority returns the List row: '+taskRow.dataset.state);
""", add_item=False, reduced_motion=True)

    @unittest.skipUnless(shutil.which("google-chrome"), "Chrome is required for browser checks")
    def test_failed_tell_shows_its_reason_after_a_later_action(self) -> None:
        source = self.add("Open the related item", number=1, marks=frozenset({list_records.ItemMark.NEEDS_ME}))
        review = self.add("Check the view", number=2,
                          marks=frozenset({list_records.ItemMark.NEEDS_ME, list_records.ItemMark.PAUSED}))
        _ = the_list.update(MORTY.id, source.id, {"related_to": (review.number,)}, source="morty")
        self.browser_action_sequence("const number=" + str(review.number) + r""";
 const overlay=document.querySelector('[data-list-linked-overlay]');
 const listed=document.querySelector('[data-list-item][data-number="'+number+'"]'),status=document.querySelector('[data-hidden-action-status]');
 show('needs-me');
 check(!listed.hidden && !row.hidden,'The two items need an answer.');
 if(!recordIsOpen(row)) row.querySelector('.list-toggle').click();
 await waitForAction(()=>recordIsOpen(row) && recordDetails(row).querySelector('[data-list-linked-card]'));
 const openWindow=async()=>{
  recordDetails(row).querySelector('[data-list-linked-card]').click();
  await waitForAction(()=>overlay.querySelector('[data-feedback-form]'));
  return overlay.querySelector('[data-feedback-form]');
 };
 const box=await openWindow();
 box.elements.words.value='Use the wide layout.';
 box.elements.words.dispatchEvent(new Event('input',{bubbles:true}));
 box.requestSubmit(box.querySelector('[value="tell"]'));
 const failTell=finishPost;
 check(listed.hidden,'The Tell leaves the list.');
 document.querySelector('[data-list-review-dialog] [data-close]').click();
 const later=await openWindow();
 later.elements.words.value='';
 later.elements.words.dispatchEvent(new Event('input',{bubbles:true}));
 later.requestSubmit(later.querySelector('[value="unpause"]'));
 const failUnpause=finishPost;
 check(requests.length===2 && listed.hidden,'The later action holds the row.');
 failTell({reason:'The Tell failed.'});
 await waitForAction(()=>status.textContent.includes('Item '+number+': The Tell failed.'));
 check(listed.hidden,'The failed Tell does not return the row during the later save.');
 failUnpause({reason:'The Unpause failed.'});
 await waitForAction(()=>!listed.hidden);
""", add_item=False, reduced_motion=True)

    @unittest.skipUnless(shutil.which("google-chrome"), "Chrome is required for browser checks")
    def test_older_action_shows_its_reason_and_is_not_sent_again(self) -> None:
        source = self.add("Open the related item", number=1)
        review = self.add("Check the view", number=2, marks=frozenset({list_records.ItemMark.PAUSED}))
        _ = the_list.update(MORTY.id, source.id, {"related_to": (review.number,)}, source="morty")
        for action in ("park", "tell"):
            with self.subTest(action=action):
                self.browser_action_sequence("const number=" + str(review.number) + ",action='" + action + r"""';
 const overlay=document.querySelector('[data-list-linked-overlay]'),status=document.querySelector('[data-hidden-action-status]');
 await waitForAction(()=>recordDetails(row).querySelector('[data-list-linked-card]'));
 const openWindow=async()=>{
  recordDetails(row).querySelector('[data-list-linked-card]').click();
  await waitForAction(()=>overlay.querySelector('[data-feedback-form]'));
  return overlay.querySelector('[data-feedback-form]');
 };
 const older=await openWindow();
 if(action==='park') older.elements.until.value='2030-01-02';
 else older.elements.words.value='Use the wide layout.';
 older.requestSubmit(older.querySelector('[value="'+action+'"]'));
 const lose=losePost,refuse=finishPost;
 document.querySelector('[data-list-review-dialog] [data-close]').click();
 const later=await openWindow();
 later.elements.words.value='';
 later.elements.words.dispatchEvent(new Event('input',{bubbles:true}));
 later.requestSubmit(later.querySelector('[value="unpause"]'));
 const finishLater=finishPost,reason='Item '+number+': '+(action==='park' ? 'The server response is unreadable.' : 'The item is closed.');
 if(action==='park') lose();
 else refuse({status:200,applied:false,reason:'The item is closed.'});
 await waitForAction(()=>requests.length>2 || status.textContent.includes(reason));
 check(requests.length===2,'The older action is not sent again.');
 check(status.textContent.includes(reason),'The older action shows its reason: '+status.textContent);
 finishLater({reason:'Disk full.'});
 await waitForAction(()=>!later.dataset.sending);
 // The item has an answer that nate did not read. A failed action leaves it in Answered.
 const listed=document.querySelector('[data-list-item][data-number="'+number+'"]');
 listed.dataset.replyChip='answered';
 show('answered');
 check(!listed.hidden,'The answer is unread again after the two actions fail.');
""", add_item=False, reduced_motion=True)

    @unittest.skipUnless(shutil.which("google-chrome"), "Chrome is required for browser checks")
    def test_older_failure_keeps_the_state_of_a_later_action(self) -> None:
        source = self.add("Open the related item", number=1)
        review = self.add("Check the view", number=2, marks=frozenset({list_records.ItemMark.PAUSED}))
        _ = the_list.update(MORTY.id, source.id, {"related_to": (review.number,)}, source="morty")
        for action in ("park", "question"):
            with self.subTest(action=action):
                self.browser_action_sequence("const number=" + str(review.number) + ",action='" + action + r"""';
 const overlay=document.querySelector('[data-list-linked-overlay]'),status=document.querySelector('[data-hidden-action-status]');
 const listed=document.querySelector('[data-list-item][data-number="'+number+'"]');
 show('all');
 await waitForAction(()=>recordDetails(row).querySelector('[data-list-linked-card]'));
 const openWindow=async()=>{
  recordDetails(row).querySelector('[data-list-linked-card]').click();
  await waitForAction(()=>overlay.querySelector('[data-feedback-form]'));
  return overlay.querySelector('[data-feedback-form]');
 };
 const older=await openWindow();
 if(action==='park') older.elements.until.value='2030-01-02';
 else older.elements.words.value='Which width?';
 older.requestSubmit(older.querySelector('[value="'+action+'"]'));
 let refuse=finishPost,answerCheck;
 if(action==='park'){
  // The page now checks if the server has the Park.
  readback=()=>new Promise(resolve=>{answerCheck=resolve;});
  await loseParkPost();
  losePost();
  await waitForAction(()=>answerCheck);
  refuse=()=>answerCheck({park_request_saved:false});
 }
 if(document.querySelector('[data-list-review-dialog]').open) document.querySelector('[data-list-review-dialog] [data-close]').click();
 const later=await openWindow(),count=requests.length;
 later.elements.words.value='';
 later.elements.words.dispatchEvent(new Event('input',{bubbles:true}));
 later.requestSubmit(later.querySelector('[value="unpause"]'));
 check(requests.length===count+1,'The later action starts.');
 finishPost({item_state:'Working',item_marks:'[]',needs_me:'false',reply_chip:'',reply_pill:'',unread:'false'});
 await waitForAction(()=>!later.dataset.sending);
 const state=()=>listed.dataset.state+' '+listed.dataset.marks,saved=state();
 check(!saved.includes('Paused'),'The later action resumes the item: '+saved);
 refuse({reason:'Disk full.'});
 await waitForAction(()=>status.textContent.includes('Item '+number+': '));
 check(state()===saved,'The older failure keeps the saved state: '+state());
""", add_item=False, reduced_motion=True)

    @unittest.skipUnless(shutil.which("google-chrome"), "Chrome is required for browser checks")
    def test_later_in_the_item_window_changes_the_list_row(self) -> None:
        # Only the question of a refused command has Later.
        question = self.studio_team_question(refusal=update_registration.RefusalCard(
            "The draft is old.", "The move needs approval.", "Bash", "mv draft.md archive/", 0,
            (update_registration.RefusalAnswer("Approve the move", "The draft moves to the archive."),
             update_registration.RefusalAnswer("Keep the draft", "The draft stays in its folder."))))
        source = self.add("Open the related item", number=2)
        _ = the_list.update(MORTY.id, source.id, {"related_to": (question.number,)}, source="morty")
        with self.studio_review_server() as origin:
            self.open_studio_review_fixture(origin)
            self.studio_review_check(REFUSE_REVIEW + r"""
 const count=()=>document.querySelector('#filter-show-question').dataset.filterCount;
 (await openRow(row(2))).querySelector('[data-list-linked-card]').click();
 const overlay=dialog.querySelector('[data-list-linked-overlay]');
 const later=()=>overlay.querySelector('[data-studio-question-card] [data-later-preset="soon"]');
 await until(later);
 check(count()==='1','The question waits.');
 overlay.querySelector('[data-studio-question-card] [data-later-toggle]').click();
 later().click();
 check(posts===1 && row(1).hidden && count()==='0','Later hides the List row and changes the count before the reply.');
 reply();
 await until(()=>!row(1).hidden && count()==='1');
 await until(()=>later() && !later().disabled);
 window.fetch=original;
 overlay.querySelector('[data-studio-question-card] [data-later-toggle]').click();
 later().click();
 const old=row(1);
 check(old.hidden,'The second Later hides the List row.');
 await until(()=>later() && !later().disabled);
 check(dialog.open && old.hidden && count()==='0','The List row stays away after the save behind the open window.');
 close();
 await until(()=>row(1)!==old);
""")

    def check_unsaved_question(self, item: list_records.ListItem, box: str, press: str, words: str) -> None:
        """Press in the box of a question while the server cannot save. The item comes back with the reason until the save."""
        line = ("Your words are not saved yet, because of a fault in the Studio. They stay here until they are saved. You do nothing."
                if words else
                "Your answer is not saved yet, because of a fault in the Studio. It stays here until it is saved. You do nothing.")
        with self.studio_review_server() as origin:
            self.open_studio_review_fixture(origin, "#show=question")
            self.studio_review_check(f"const BOX={json.dumps(box)},PRESS={json.dumps(press)},WORDS={json.dumps(words)};" + r"""
 const send=window.fetch;
 window.savesFail=true;
 window.fetch=(path,options={})=>savesFail && options.method==='POST' ? Promise.resolve(Response.json({reason:'Fault.'},{status:500})) :
  send(path,options);
 const item=row(NUMBER),box=()=>recordDetails(item).querySelector(BOX);
 await openRow(item);
 await until(()=>box()?.querySelector(PRESS));
 if(WORDS){
  const field=box().querySelector('textarea');
  field.value=WORDS;
  field.dispatchEvent(new Event('input',{bubbles:true}));
 }else box().querySelector('[data-later-toggle]').click();
 box().querySelector(PRESS).click();
 check(item.hidden,'The item leaves at the press.');
""".replace("NUMBER", str(item.number)))
            row = f"document.querySelector('[data-list-item][data-number=\"{item.number}\"]')"
            self.studio_wait(f"!{row}.hidden && [...recordDetails({row})?.querySelectorAll('[data-saved-text]') ?? []]"
                             + f".some(line=>line.textContent==={json.dumps(line)})")
            _ = self.studio_evaluate("savesFail=false;window.dispatchEvent(new Event('online'))")
            self.studio_wait("![...document.querySelectorAll('[data-saved-text]')].some(line=>line.getClientRects().length)"
                             # The refresh after a saved Later shows the row again.
                             + (f" && (!{row} || {row}.hidden)" if words else ""))
            self.studio_wait("!Object.keys(localStorage).some(key=>key.startsWith('console-save:'))")

    @unittest.skipUnless(shutil.which("google-chrome"), "Chrome is required for browser checks")
    def test_later_on_a_question_comes_back_until_the_server_saves_it(self) -> None:
        item = self.studio_team_question(refusal=update_registration.RefusalCard(
            "The draft is old.", "The move needs approval.", "Bash", "mv draft.md archive/", 0,
            (update_registration.RefusalAnswer("Approve the move", "The draft moves to the archive."),
             update_registration.RefusalAnswer("Keep the draft", "The draft stays in its folder."))))
        self.check_unsaved_question(item, "[data-studio-question-card]", '[data-later-preset="soon"]', "")

    @unittest.skipUnless(shutil.which("google-chrome"), "Chrome is required for browser checks")
    def test_an_answer_to_a_question_comes_back_until_the_server_saves_it(self) -> None:
        self.check_unsaved_question(self.studio_team_question(), "[data-studio-question-card]", '[value="answer"]',
                                    "Use the wide layout.")

    @unittest.skipUnless(shutil.which("google-chrome"), "Chrome is required for browser checks")
    def test_a_reply_to_an_agent_comes_back_until_the_server_saves_it(self) -> None:
        list_settings.write_model(list_records.folder(MORTY.id), list_settings.Model.NEW)
        item = self.add("Choose the color", number=1)
        _ = the_list.ask_question(MORTY.id, item.id, OWNER, "Which color?", waits=True, request="color")
        self.check_unsaved_question(item, "[data-agent-reply]", '[value="answer-question"]', "Use blue.")

    @unittest.skipUnless(shutil.which("google-chrome"), "Chrome is required for browser checks")
    def test_answer_keeps_the_item_for_its_other_studio_question(self) -> None:
        list_settings.write_model(list_records.folder(MORTY.id), list_settings.Model.NEW)
        item = self.studio_team_question()
        other = list_exchange.Exchange(list_exchange.Source.STAFF_QUESTION, f"staff/{DWIGHT.id}/other", "question",
            list_exchange.Direction.QUESTION_TO_NATE, "Which color?", NOW, DWIGHT.id, list_exchange.Nate.USER,
            list_exchange.QuestionWithoutAnswer.OPEN)
        with the_list.lock_exchange_source(other.source_key) as source:
            _ = the_list.file_exchanges(source, (other,), item.title, owner=DWIGHT.id, members=staff.snapshot(),
                                        linked=list_destination.ListDestination(MORTY.id, item.number))
        with self.studio_review_server() as origin:
            self.open_studio_review_fixture(origin, "#show=question")
            self.studio_review_check(REFUSE_REVIEW + r"""
 const item=row(1);
 await openRow(item);
 const answer=()=>recordDetails(item).querySelector('[data-studio-question-card] [value="answer"]');
 await until(answer);
 const card=answer().closest('[data-studio-question-card]'),words=answer().form.elements.feedback;
 const pill=()=>item.querySelector('[data-label="State"] .list-state').textContent,before=pill();
 const count=()=>document.querySelector('#filter-show-question').dataset.filterCount;
 check(recordDetails(item).querySelectorAll('[data-studio-question-card]').length===2,'The item has two questions.');
 words.value='Use the wide layout.';
 words.dispatchEvent(new Event('input',{bubbles:true}));
 answer().click();
 check(posts===1 && !item.hidden && count()==='1','The item stays for its other question.');
 check(!card.getClientRects().length && pill()==='Answering','The answer leaves and Answering shows: '+pill());
 reply();
 await until(()=>card.getClientRects().length && item.textContent.includes('Disk full.'));
 check(pill()===before && words.value==='Use the wide layout.','The failed answer returns the question and the draft: '+pill());
 // A draft also keeps the item, so the next check starts with no draft.
 words.value='';
 words.dispatchEvent(new Event('input',{bubbles:true}));
""")
            _ = the_list.update(MORTY.id, item.id, {"marks": frozenset({list_records.ItemMark.PAUSED})}, source="morty")
            self.reload_studio()
            self.studio_review_check(REFUSE_REVIEW + r"""
 const item=row(1);
 const button=()=>recordDetails(item).querySelector('[data-feedback-form] [value="unpause"]');
 await openRow(item);
 await until(()=>button() && recordDetails(item).querySelector('[data-studio-question-card] [value="answer"]'));
 button().click();
 const count=document.querySelector('#filter-show-question').dataset.filterCount;
 check(posts===1 && !item.hidden && count==='1','The item stays for its questions after Unpause: '+posts+' '+item.hidden+' '+count);
 reply();
 await until(()=>item.textContent.includes('Disk full.'));
""")

    @unittest.skipUnless(shutil.which("google-chrome"), "Chrome is required for browser checks")
    def test_delivered_press_removes_the_mark_and_failure_restores_it(self) -> None:
        _ = self.add("Check the delivery", list_records.ItemState.DELIVERED, number=1)
        markup = self.render_card_fixture(self.root / "reviews", include_counts=False).decode()
        markup = markup.replace('<div data-list ', '<div data-list data-delivered-seen="[]" ', 1)
        self.browser_action_sequence(WAIT_FOR_LIST_CHANGE + REFUSE_REVIEW + r"""
 const delivered=document.querySelector('#filter-show-delivered'),mark=()=>delivered.querySelector('.new-mark');
 check(mark(),'The delivery starts with a mark.');
 delivered.click();delivered.click();
 check(!mark()?.getClientRects().length && posts===1,'Two presses remove the mark and start one save.');
 reply();
 await changed(()=>mark()?.getClientRects().length && !document.querySelector('#delivered-seen-failure').hidden);
""", markup=markup, add_item=False)

    @unittest.skipUnless(shutil.which("google-chrome"), "Chrome is required for browser checks")
    def test_list_editors_show_the_new_text_then_restore_the_draft_on_failure(self) -> None:
        self.browser_action_sequence(WAIT_FOR_LIST_CHANGE + r"""
 for(const name of ['title','description']){
  row.querySelector('[data-edit-'+name+']').click();
  const editor=row.querySelector('[data-'+name+'-editor]'),input=editor.elements[name];
  const text=row.querySelector(name==='title' ? '[data-title-line] strong' : '[data-description-text]');
  const before=text.textContent,error=row.querySelector('[data-'+name+'-error]');
  const count=requests.length;
  input.value='Keep this '+name;
  editor.requestSubmit();editor.requestSubmit();
  check(!editor.getClientRects().length && text.getClientRects().length && text.textContent===input.value && requests.length===count+1,name+' changes before one reply.');
  finishPost({reason:'Disk full.'});
  await changed(()=>editor.getClientRects().length && !error.hidden);
  check(text.textContent===before && input.value==='Keep this '+name && error.textContent.includes('Disk full.'),
   name+' returns with the draft and the failure.');
  input.dispatchEvent(new KeyboardEvent('keydown',{key:'Escape',bubbles:true}));
 }
""")

    @unittest.skipUnless(shutil.which("google-chrome"), "Chrome is required for browser checks")
    def test_approval_and_words_retry_return_with_words_after_failure(self) -> None:
        item = self.add("Check approval", number=1)
        _ = the_list.add_ask(MORTY.id, item.id, kind=list_records.AskKind.APPROVAL, target=OWNER.id,
                             what="Check approval.", why="The change needs approval.", config=False,
                             requester=MORTY.id, source="morty")
        self.browser_action_sequence(WAIT_FOR_LIST_CHANGE + r"""
 const box=row.querySelector('[data-ask]'),words=form.elements.words;
 words.value='Keep these words.';words.dispatchEvent(new Event('input',{bubbles:true}));
 box.querySelector('button').click();
 check(!box.isConnected,'Approved removes the box before the reply.');
 finishPost({reason:'Disk full.'});
 await changed(()=>box.isConnected && row.textContent.includes('Disk full.'));
 check(words.value==='Keep these words.','The approval keeps the draft.');
 submit('read');
 finishPost({words_receipt:true,delivery:'saved'});
 await changed(()=>wordsStatusRequests.length);
 finishWordsStatus({words_receipt:true,send_failure:'Offline.'});
 const retry=()=>row.querySelector('[data-words-retry]');
 await changed(retry);
 retry().querySelector('button').click();
 check(!retry(),'Retry removes the saved words before the reply.');
 finishPost({reason:'Still offline.'});
 await changed(()=>retry() && row.textContent.includes('Still offline.'));
 check(retry().textContent.includes('Keep these words.'),'Retry restores the original words.');
""", add_item=False)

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
        path = list_records.folder(MORTY.id) / f"{item.id}.md"
        question = question_record.Question("Q1", NOW.isoformat(), "Is this working?")
        stored = path.read_text().replace("\n---\n", "\nquestions: "
                                         + json.dumps(json.dumps([question_record.stored(question)])) + "\n---\n", 1)
        _ = path.write_text(stored)
        self.assertEqual(list_records.load(MORTY.id, item.id), replace(closed, questions=(question,)))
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
 const firstFailure=FIRST_FAILURE,failFirst=Boolean(firstFailure) && firstFailure!=='partial';
 if(failFirst){
  refreshMarkup=FIRST_PAGE;
  const initial=document.querySelector('[data-list]');
  dispatchEvent(new MessageEvent('message',{source:parent,origin:location.origin,data:'console-shown'}));
  for(let tries=0;tries<50 && initial.isConnected;tries++) await new Promise(resolve=>setTimeout(resolve,20));
  check(!initial.isConnected,'The full refresh sets the baseline for the unchanged read.');
 }
 const rows=closedRowsMarkup;
 if(firstFailure==='partial') closedRowsMarkup=PARTIAL_ROWS;
 if(failFirst) closedRowsMarkup=firstFailure==='cut' ? rows.slice(0,-1) : undefined;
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
 }else if(firstFailure==='partial'){
  for(let tries=0;tries<50 && !closedRowReads;tries++) await new Promise(resolve=>setTimeout(resolve,20));
  check(closedRowReads===1 && !closedRow(),'A partial read keeps the expected row pending.');
  closedRowsMarkup=rows;
  for(let tries=0;tries<100 && !closedRow();tries++) await new Promise(resolve=>setTimeout(resolve,20));
  check(closedRowReads===2 && closedRow() && !closedRow().hidden,'The pending row arrives without a page change.');
 }else{
  for(let tries=0;tries<50 && !closedRow();tries++) await new Promise(resolve=>setTimeout(resolve,20));
  check(closedRowReads===1 && closedRow() && !closedRow().hidden,'The end of the open rows reads the Closed rows under All.');
 }
 check(count()==='41 of 41 items shown · 0 need you','All shows every item after the read: '+count());
'''
        partial_rows = page_frame.complete_detail(b'<template data-closed-rows-pending></template>').decode()
        for first_failure in ("", "refused", "cut", "partial"):
            with self.subTest(first_failure=first_failure):
                self.browser_action_sequence(steps.replace("FIRST_FAILURE", json.dumps(first_failure)).replace(
                    "PARTIAL_ROWS", json.dumps(partial_rows).replace("</", "<\\/")).replace(
                    "FIRST_PAGE", json.dumps(markup).replace("</", "<\\/")),
                    add_item=False, markup=markup, closed_rows=closed_rows)

    @unittest.skipUnless(shutil.which("google-chrome"), "Chrome is required for this browser test")
    def test_browser_closed_rows_show_the_status_of_their_reviews(self) -> None:
        _ = self.add("Open item", number=1)
        item = self.add("A closed item", number=2)
        _ = the_list.link(MORTY.id, item.id, ("sdlc/C1",), source="morty")
        _ = the_list.close(MORTY.id, item.id, "The work is complete.", source="nate")
        item = list_records.load(MORTY.id, item.id)
        closed_rows = list_page.render_closed_rows(self.root / "reviews").decode()
        with patch.object(list_page, "counts_strip", return_value=""):
            markup = self.render_card_fixture(self.root / "reviews").decode()

        version = list_page.review_version(item)

        def answer(label: str, version: str) -> str:
            update = (f'<template data-list-review-key="{MORTY.id}/{item.id}"'
                      + f' data-list-review-version="{version}">'
                      + f'<span data-list-review-summary>{label}</span></template>')
            return json.dumps(page_frame.complete_detail(update.encode()).decode()).replace("</", "<\\/")

        self.browser_action_sequence(r'''
 const closedRow=()=>document.querySelector('[data-list-item][data-number="2"]');
 const summary=()=>closedRow()?.querySelector('[data-list-review-summary]')?.textContent;
 const until=async done=>{for(let tries=0;tries<500 && !done();tries++) await new Promise(resolve=>setTimeout(resolve,20));};
 const settle=async()=>{for(let tries=0;tries<10;tries++) await new Promise(resolve=>setTimeout(resolve,20));};
 const refresh=()=>dispatchEvent(new MessageEvent('message',{source:parent,origin:location.origin,data:'console-shown'}));
 document.querySelector('[data-closed-rows-end]').scrollIntoView();
 await until(()=>closedReviewReads);
 await settle();
 check(summary()==='Checking linked reviews…','A failed read keeps the row on Checking: '+summary());
 closedReviewsMarkup=FIRST_ANSWER;refreshMarkup=PAGE;
 refresh();
 await until(()=>summary()==='1 review for you');
 check(summary()==='1 review for you','The next refresh shows the status: '+summary());
 await settle();
 let reads=closedReviewReads;
 const shown=closedRow();
 const reviewLink=()=>closedRow().querySelector('[data-list-review-card]');
 reviewLink().focus();
 refreshMarkup=refreshMarkup.replace(/data-closed-version="[^"]+"/,'data-closed-version="new"');
 closedReviewsMarkup=undefined;
 refresh();
 await until(()=>closedReviewReads>reads && shown!==closedRow());
 await settle();
 check(shown!==closedRow() && summary()==='1 review for you',
  'A new copy of the row keeps the status until the next answer: '+summary());
 check(reviewLink() && document.activeElement===reviewLink(),
  'The new copy of the row keeps the focus on the link: '+document.activeElement.outerHTML.slice(0,80));
 closedReviewsMarkup=SECOND_ANSWER;
 refresh();
 await until(()=>summary()==='Reviews done');
 check(summary()==='Reviews done','A page without a change shows the changed status: '+summary());
 check(document.activeElement===closedRow().querySelector('.list-toggle'),
  'The row keeps the focus when its status has no link: '+document.activeElement.outerHTML.slice(0,80));
 await settle();
 show('working');
 reads=closedReviewReads;
 refresh();
 await settle();
 check(closedRow().hidden && closedReviewReads===reads,'No Closed row shows, so a refresh reads no status: '+(closedReviewReads-reads));
 closedReviewsMarkup=FIRST_ANSWER;
 const link=document.createElement('a');
 link.dataset.listLinkedCard='';link.href='#item='+encodeURIComponent(closedRow().dataset.key);link.textContent='Item #2';
 recordDetails(document.querySelector('[data-list-item][data-number="1"]')).append(link);
 link.click();
 const opened=()=>document.querySelector('dialog [data-list-item] [data-list-review-summary]')?.textContent;
 await until(()=>opened()==='1 review for you');
 check(opened()==='1 review for you','The open item shows the status: '+opened());
 closedReviewsMarkup=SECOND_ANSWER;
 refresh();
 await until(()=>opened()==='Reviews done');
 check(opened()==='Reviews done','The open item shows the changed status: '+opened());
 const copy=closedRow().cloneNode(true);
 for(const name of ['closedReviewVersion','listCardVersion','detailRevision']) copy.dataset[name]='new';
 recordDetails(copy).innerHTML='<div data-list-item-content>A new log entry.</div>';
 refreshMarkup=refreshMarkup.replace('</table>',()=>copy.outerHTML+'</table>');
 closedReviewsMarkup=CHANGED_ITEM_ANSWER;
 refresh();
 await until(()=>opened()==='1 review for you');
 check(opened()==='1 review for you','An open item that changed shows its new status: '+opened());
'''.replace("CHANGED_ITEM_ANSWER", answer("1 review for you", "new")).replace(
            "FIRST_ANSWER", answer('<a href="#review" data-list-review-card="">1 review for you</a>', version)).replace("SECOND_ANSWER", answer("Reviews done", version)).replace(
            "PAGE", json.dumps(markup).replace("</", "<\\/")), add_item=False, markup=markup, closed_rows=closed_rows)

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
 losePost();
 lostHold=null; // The server still has the hold.
 await waitForAction(()=>requests.length===2);
 check(!row.hidden && row.dataset.unread==='false','Mark read keeps the row and clears the dot during the retry.');
 check(form.querySelector('[data-send-status]').hidden && document.querySelector('[data-hidden-action-status]').hidden,
  'The lost reply shows no failure.');
 check(form.querySelector('[value="read"]').disabled,'Mark read stays disabled during the retry.');
 check(requests[1].get('request')===read.id && requests[1].get('token')===read.token &&
  requests[1].toString()===requests[0].toString(),'The browser repeats the signed Mark read request once.');
 finishPost({unread:'false'});await waitForAction(()=>!form.dataset.sending);
 check(requests.length===2 && !row.hidden && row.dataset.unread==='false',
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
 check(row.dataset.unread==='false' && !recordIsOpen(row),
  'The saved question clears the unread controls.');
 show('working');
 check(!row.hidden,'The saved question keeps the row in Working.');
""")

    @unittest.skipUnless(shutil.which("google-chrome"), "Chrome is required for this browser test")
    def test_browser_moves_question_focus_only_when_the_submitted_row_had_focus(self) -> None:
        _ = self.add("The question item", marks=frozenset({list_records.ItemMark.NEEDS_ME}), number=1)
        _ = self.add("The next item", marks=frozenset({list_records.ItemMark.NEEDS_ME}), number=2, owner=OTHER.id)
        for destination in ("next row", "empty view", "user selection", "same row"):
            with self.subTest(destination=destination):
                self.browser_action_sequence("const destination=" + json.dumps(destination) + r""";
 const search=document.getElementById('list-search');
 const next=document.querySelector('[data-number="2"] [data-wait-title]');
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
 check(!recordIsOpen(row),'The item closes at the press.');
 if(destination==='user selection') all.focus();
 // A concurrent edit clears the Needs me mark.
 finishPost({item_state:'Working',item_marks:'[]',needs_me:'false',unread:'false',
  waiting_for_answer:'true',open_question:'true'});await flush();
 const expected=destination==='same row' ? document.querySelector('[data-number="1"] .list-toggle') :
  destination==='next row' ? next : destination==='empty view' ? search : all;
 check(document.activeElement===expected,'The browser keeps focus at '+destination);
""", add_item=False, reduced_motion=True)

    @unittest.skipUnless(shutil.which("google-chrome"), "Chrome is required for this browser test")
    def test_browser_blocker_link_reveals_waiting_item_without_changing_filters(self) -> None:
        first = self.add("Check the current result", number=1)
        target = self.add("Check the later result", list_records.ItemState.DELIVERED, number=2)
        _ = the_list.update(MORTY.id, first.id, {
            "blocked_by": (list_records.ItemDependency(target.number, "The check passes."),)}, source="nate")
        status = change_page.DeliveryStatus(self.root / "reviews")
        delivery = list_question_delivery.ask_question(MORTY.id, target.id, list_records.PageRequest("ask", "question", "What passed?"), status)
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
    def test_saved_tell_shows_and_clears_who_has_the_words(self) -> None:
        # List 680: the save result puts the note in the State cell, and an empty note removes it.
        self.browser_action_sequence(r'''
 const words=form.elements.words;
 const note=()=>row.querySelector('[data-words-note]');
 const send=async html=>{
  words.value='Start the work.';words.dispatchEvent(new Event('input'));submit('tell');
  finishPost({item_state:'Working',unread:'false',reply_chip:'answering',words_note_html:html});await flush();
 };
 await send('<small data-words-note>morty has your words since <time>09:41</time></small>');
 check(note()?.getClientRects().length && note().textContent==='morty has your words since 09:41' &&
  row.querySelector('td[data-label="State"]').contains(note()) && row.dataset.replyChip==='answering',
  'The State cell names who has the words and since when.');
 await send('<small data-words-note>morty has your words since <time>09:45</time></small>');
 check(row.querySelectorAll('[data-words-note]').length===1 && note().textContent.endsWith('09:45'),
  'A later Tell replaces the note.');
 await send('');
 check(!note(),'An empty note removes it.');
''', reduced_motion=True)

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
 finishPost({item_state:'Working',unread:'false'});await waitForAction(()=>!form.dataset.sending);
 check(words.value==='Check the logs.' && document.activeElement===words &&
  words.selectionStart===2 && words.selectionEnd===5,
  'A saved Tell keeps words edited during the save and keeps their selection.');
 submit('tell');close.click();open();
 const reopened=details().querySelector('[data-feedback-form]');
 edit(reopened.elements.words,'Keep these later words.');
 finishPost({item_state:'Closed',unread:'false'});await waitForAction(()=>!form.dataset.sending);
 check(document.querySelector('[data-record-inline-view]') && details().querySelector('[data-feedback-form]')===reopened &&
  reopened.elements.words.value==='Keep these later words.',
  'A response from before Close leaves the reopened item and its draft in place.');
 submit('tell',reopened);
 edit(reopened.elements.words,'Keep the words after Tell.');
 failPostBody();await waitForAction(()=>!reopened.dataset.sending);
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
 const before={state:row.dataset.state,unread:row.dataset.unread,chip:row.dataset.replyChip};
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
 const pill=()=>row.querySelector('[data-label="State"] .list-state').textContent;
 check(row.getClientRects().length && pill()==='Answering','The List item stays in its place and shows Answering during Undo.');
 document.querySelector('[data-send-undo] button').click();
 await until(()=>notice.textContent==='Undone. Edit and send again.','The row did not say that the send was undone.');
 check(words.value==='Tell morty after Undo.','After Undo the Tell keeps its words.');
 await until(()=>row.getClientRects().length && document.activeElement===words,'Undo did not show the row and focus the draft.');
 check(row.dataset.state===before.state && row.dataset.unread===before.unread && row.dataset.replyChip===before.chip && pill()!=='Answering',
  'After Undo the row keeps its state and its unread mark, so it is not marked sent.');
 check(undos===1 && requests.length===1,'Undo posts once and nothing else is sent.');
'''.replace('HANG_GUARD_MS', str(TEST_HANG_GUARD_SECS * 1000)))

    @unittest.skipUnless(shutil.which("google-chrome"), "Chrome is required for browser checks")
    def test_browser_ordinary_question_and_answer_move_between_studio_chips(self) -> None:
        states = list_records.ItemState
        repaired = self.file_repaired_report("Check the repaired menu")
        cases = ((states.WORKING, list_records.NO_ITEM_MARKS, "working"),
                 (states.WORKING, frozenset({list_records.ItemMark.NEEDS_ME}), "needs-me"),
                 (states.DELIVERED, list_records.NO_ITEM_MARKS, "delivered"),
                 (states.WORKING, frozenset({list_records.ItemMark.BLOCKED}), "blocked"))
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
                    self.studio_wait(f'!{row}.hidden && {row}.dataset.state==={json.dumps(state)}')

                    if chip == "needs-me":
                        _ = the_list.update(MORTY.id, item.id, {"latest_status": "Review the new result."}, source="morty")
                    self.answer_studio_question(item)
                    _ = self.studio_evaluate("document.dispatchEvent(new Event('visibilitychange'))")
                    answers = 'document.querySelector("#filter-show-answered")'
                    self.studio_wait(f'{row}.dataset.unreadAnswer==="true"')
                    self.studio_click(answers)
                    self.studio_wait(f'!{row}.hidden && {row}.dataset.state==={json.dumps(state)}')
                    if not self.studio_evaluate(f'recordIsOpen({row})'):
                        self.studio_click(f'{row}.querySelector(".list-toggle")')
                    self.studio_wait(form)
                    self.assertIs(self.studio_evaluate(f'{form}.closest(".list-panel").textContent.includes("The check passed.")'), True)
                    self.studio_click(f'{form}.querySelector(\'[value="read"]\')')
                    self.studio_wait(f'{row}.dataset.unreadAnswer==="false"')
                    self.studio_click(waiting)
                    self.studio_wait(f'!{row}.hidden')
                    saved = list_records.load(MORTY.id, item.id)
                    self.assertIs(saved.state, state)
                    self.assertFalse(list_records.unread_answer_ids(saved))
                    if chip == "needs-me":
                        self.assertIs(self.studio_evaluate(f'{row}.dataset.unread==="false"'), True)
        self.assertEqual(send.call_count, len(items))

    def check_held_action(self, item: list_records.ListItem, action: str, show: str, *, words: str = "",
                          before: str = "") -> None:
        """The held action moves the row out of its chip once; it stays gone while the server delivers (L853/I211)."""
        _ = write_config_fixture(conf.path("review_links"), "undo_seconds=1\n")
        self.assertEqual(self.held_action_steps(item, action, words, before, show), [])

    @unittest.skipUnless(shutil.which("google-chrome"), "Chrome is required for browser checks")
    def test_browser_held_not_fixed_does_not_return_the_row_to_its_chip(self) -> None:
        item = self.file_repaired_report("The menu hides choices")
        self.check_held_action(item, "not works", "delivered", words="Two choices are still missing.")

    @unittest.skipUnless(shutil.which("google-chrome"), "Chrome is required for browser checks")
    def test_browser_held_works_does_not_return_the_row_to_its_chip(self) -> None:
        self.check_held_action(self.file_repaired_report("The menu hides choices"), "works", "delivered")

    @unittest.skipUnless(shutil.which("google-chrome"), "Chrome is required for browser checks")
    def test_browser_held_works_on_open_work_does_not_return_the_row_to_its_chip(self) -> None:
        item = self.add("The menu hides choices", item_type=list_records.ItemType.BUG)
        self.check_held_action(item, "works", "working", words="The menu works.")

    @unittest.skipUnless(shutil.which("google-chrome"), "Chrome is required for browser checks")
    def test_browser_held_read_does_not_return_the_row_to_its_chip(self) -> None:
        self.check_held_action(self.answered_item("The menu hides choices"), "read", "answered")

    @unittest.skipUnless(shutil.which("google-chrome"), "Chrome is required for browser checks")
    def test_browser_held_park_does_not_return_the_row_to_its_chip(self) -> None:
        park = "form.querySelector('[data-later-toggle]').click();form.querySelector('[data-later-choose]').click();"
        self.check_held_action(self.file_repaired_report("The menu hides choices"), "park", "delivered", before=park)

    @unittest.skipUnless(shutil.which("google-chrome"), "Chrome is required for browser checks")
    def test_browser_held_remove_does_not_return_the_row_to_its_chip(self) -> None:
        item = self.file_repaired_report("The menu hides choices", kind=list_records.ReportKind.ENHANCEMENT)
        self.check_held_action(item, "remove", "delivered")

    @unittest.skipUnless(shutil.which("google-chrome"), "Chrome is required for this browser test")
    def test_list_held_question_keeps_the_item_and_failure_restores_it(self) -> None:
        item = self.add("Ask about the first item", number=1)
        _ = self.add("Keep the second item visible", number=2)
        steps = r'''
 const loaded=window.fetch;
 window.fetch=(url,options={})=>{
  if(String(url).endsWith('/confirm')) return Promise.resolve(Response.json({}));
  if(String(url).startsWith('/send-hold/')){
   const headers={'X-Send-Hold-Outcome':'result'};
   return Promise.resolve(SUCCESS ? Response.json({item_state:'Working',unread:'false',reply_chip:'answering'},{headers}) :
    Response.json({reason:'The question failed.'},{status:400,headers}));
  }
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
 check(message==='Sending.','The toast shows Sending before confirmation.');
 check(order()===before && row.dataset.replyChip==='answering' && all.dataset.filterCount==='2',
  'The held question keeps its item in place and shows Answering.');
 toast().getAnimations()[0].finish();
 if(SUCCESS){
  await changed(()=>!form.dataset.sending,'The save did not finish.');
  check(!document.querySelector('[data-send-undo]') && row.dataset.state==='Working' &&
   row.dataset.replyChip==='answering' && !words.value,'Confirmation removes the toast and clears the sent words.');
 }else{
 await changed(()=>notice.textContent==='The question failed. Your words were not sent.',
  'The row did not report the failure.');
 check(order()===before && row.dataset.replyChip!=='answering' && !recordIsOpen(row) && all.dataset.filterCount==='2' &&
  document.querySelector('[data-hidden-action-status]').innerText==='Item 1: The question failed. Your words were not sent.',
  'Failure restores the closed row, its reason, and the chip count.');
 check((await openItem()).elements.words.value===text,'The item keeps the words.');
 }
'''
        for producer, success in ((MORTY, False), (DWIGHT, False), (MORTY, True)):
            with self.subTest(producer=producer.name, success=success):
                _ = the_list.update(MORTY.id, item.id, {"producer": producer.id}, source="morty")
                with patch.object(session_pane, "session_place"):
                    self.browser_action_sequence(steps.replace("SUCCESS", "true" if success else "false"),
                                                 add_item=False, window_size=(500, 900))

    @unittest.skipUnless(shutil.which("google-chrome"), "Chrome is required for this browser test")
    def test_list_refused_held_ask_shows_unsent_words_and_keeps_the_draft(self) -> None:
        self.browser_action_sequence(r'''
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
  if(String(url).endsWith('/confirm')) return Response.json({});
  if(String(url).startsWith('/send-hold/'))
   return Response.json({reason:failure},{status:400,headers:{'X-Send-Hold-Outcome':'result'}});
  if(options.method!=='POST') throw new Error('Fixture refresh refused');
  requests.push(new URLSearchParams(options.body));
  return Response.json({hold:'a'.repeat(24),seconds:30},{status:202,headers:{'X-Send-Hold':'held'}});
 };
 words.value=draft;words.dispatchEvent(new Event('input'));
 submit('question');
 const toast=()=>document.querySelector('[data-send-undo]:has(button)');
 await changed(toast,'The Undo toast did not show.');
 toast().getAnimations()[0].finish();
 await changed(()=>document.querySelector('[data-hidden-action-status]').innerText.includes('Your words were not sent.'),'The refusal did not appear.');
 check(!recordIsOpen(row),'The item stays closed.');
 check((await openItem()).elements.words.value===draft,'The item keeps the words.');
''', window_size=(500, 900))

    @unittest.skipUnless(shutil.which("google-chrome"), "Chrome is required for this browser test")
    def test_browser_ask_shows_sending_and_keeps_the_named_recipient(self) -> None:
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
                                 [f"Ask question, {DWIGHT.name}", "Sending.", True])
            finally:
                browser.navigate("about:blank")
                server.shutdown()
                thread.join()
        send.assert_called_once()
        assert send.call_args is not None
        self.assertEqual(send.call_args.args[0], f"staff:{DWIGHT.id}")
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
    def test_list_words_compare_inline_and_deferred_review_links(self) -> None:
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
        updates = complete_studio_detail(list_page.render_review_updates(root, staff.snapshot(), published))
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
 submit('tell');
 refreshMarkup=DEFERRED_PAGE;deliveryPending=false;
 finishPost({item_state:'Working',unread:savedRow.dataset.unread,unread_sort:JSON.parse(savedRow.dataset.sortValues)[7],
  detail_html:recordDetails(savedRow).innerHTML,
  detail_revision:savedRow.dataset.detailRevision,delivery_pending:true,delivery:'fixture-delivery'});
 await flush();
 check(countReads===1 && lastPageQuery.has('delivery') && links().textContent.includes('1 change for you'),
  'The saved words keep the same links when the page defers them.');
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
  const readback=action!=='tell';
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
 if(action==='tell') finishPost({delivery_pending:false,detail_unavailable:true});
 else {
  if(action==='park') await loseParkPost();
  finishPost({status:404,hold_state:'missing',reason:'The hold is missing.'});
 }
 await waitForAction(()=>stalled);
 check(reads===(headerStall ? 0 : 1),'The request stalls at the selected stage.');
 const deadline=deadlines.get(stalled);
 check(deadline?.milliseconds===4000,'The readback uses the configured timeout.');
 deadline.timer.abort(new DOMException('The fixture timed out.','TimeoutError'));
 await flush();
 if(action==='tell')
  check(!error.hidden && error.textContent==='Saved; the item could not refresh.',
   'The confirmed save reports a display error.');
 else
  check((form.querySelector('[data-send-status]').textContent+
   document.querySelector('[data-hidden-action-status]').textContent).includes('The hold is missing.'),
   'The closing save stays unconfirmed.');
 check(!form.dataset.sending && followUps>0,'The timeout releases the save and lets a List refresh start.');
'''
        for action in ("tell", "park", "remove"):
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
 const toggle=row.querySelector('.list-toggle');
 check(row.getClientRects().length && !recordIsOpen(row),'The closed row stays in its place before the reply.');
 check(document.activeElement===toggle,'The row has the focus at the press');
 losePost();await flush();
 check(!row.hidden && document.activeElement===toggle,'The restored row keeps the focus');
 check((await openItem()).elements.words.value==='Which check passed?','The item keeps the words');
 submit('question');
 const search=document.getElementById('list-search');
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
 finishPost({unread:'false',waiting_for_answer:'false'});await flush();
 const refreshed=document.querySelector('[data-number="1"]');
 check(!refreshed.hidden,'The refresh keeps the row visible');
 check(!recordIsOpen(refreshed) && document.activeElement===refreshed.querySelector('.list-toggle'),
  'The closed row keeps focus through refresh');
""", reduced_motion=True, add_item=False)

    @unittest.skipUnless(shutil.which("google-chrome"), "Chrome is required for this browser test")
    def test_open_card_keeps_an_upload_when_a_refresh_brings_a_new_detail(self) -> None:
        item = self.add("Keep the picture", number=2)
        with self.studio_review_server() as origin:
            self.open_studio_review_fixture(origin)
            self.studio_review_check(r"""
 const limit=message=>new Promise(done=>setTimeout(done,4500)).then(message);
 const original=window.fetch;
 // The test ends the upload with savePicture. The attribute lets until see the start.
 window.fetch=(path,options)=>path!=='/console/pasted-image' ? original(path,options) : new Promise(done=>{
  window.uploadSignal=options.signal;
  window.savePicture=()=>done({ok:true,json:async()=>({path:'/pictures/0123456789abcdef0123.png'})});
  document.body.dataset.uploadStarted='';
 });
 const field=(await openRow(row(2))).querySelector('textarea[name=words]');
 field.focus();
 field.value='Keep the delivery note.';
 field.dispatchEvent(new Event('input',{bubbles:true}));
 const clipboardData=new DataTransfer();
 clipboardData.items.add(new File(['picture'],'screen.png',{type:'image/png'}));
 field.dispatchEvent(new ClipboardEvent('paste',{clipboardData,bubbles:true,cancelable:true}));
 field.setSelectionRange(4,4);
 await until(()=>window.savePicture,limit(()=>'The upload does not start.'));
 window.picture=recordDetails(row(2)).querySelector('[data-upload=pending]');
 check(picture?.isConnected && !uploadSignal.aborted,'The open card does not show the upload.');
""")
            _ = the_list.update(MORTY.id, item.id, {"latest_status": "Another session changed the status."}, source="morty")
            self.studio_review_check(r"""
 const limit=message=>new Promise(done=>setTimeout(done,4500)).then(message);
 const detail=()=>recordDetails(row(2)),box=()=>detail()?.querySelector('textarea[name=words]');
 const newDetail=()=>Boolean(detail()?.textContent.includes('Another session changed the status.'));
 const caret=()=>document.activeElement===box() ? box().selectionStart : 'not in the box';
 const saw=()=>' The page shows '+JSON.stringify({open:recordIsOpen(row(2)),newDetail:newDetail(),
  uploadStopped:uploadSignal.aborted,pendingPictures:detail()?.querySelectorAll('[data-upload=pending]').length,
  words:box()?.value,caret:caret()})+'.';
 window.postMessage('console-shown',location.origin);
 await until(newDetail,limit(()=>'The open card does not show the new detail during the upload.'+saw()));
 check(recordIsOpen(row(2)),'The refresh closed the card.'+saw());
 check(!uploadSignal.aborted && detail().contains(picture),'The new detail stopped the upload.'+saw());
 check(box()?.value==='Keep the delivery note.','The new detail lost the words.'+saw());
 check(caret()===4,'The new detail moved the caret.'+saw());
 savePicture();
 await until(()=>detail().querySelector('[data-paste-image-name="0123456789abcdef0123.png"]'),
  limit(()=>'The open card lost the picture.'+saw()));
 const words='Keep the delivery note.\nImage: /pictures/0123456789abcdef0123.png\n';
 check(box().value===words,'The box lost the picture or the words.'+saw());
 check(!detail().querySelector('[data-upload]'),'The saved picture still shows as an upload.'+saw());
 check(newDetail(),'The save removed the new detail.'+saw());
 check(caret()===4,'The save moved the caret.'+saw());
 // A card that opens again takes its words from the draft.
 row(2).querySelector('.list-toggle').click();
 await until(()=>!recordIsOpen(row(2)),limit(()=>'The card does not close.'+saw()));
 row(2).querySelector('.list-toggle').click();
 await until(()=>recordIsOpen(row(2)) && box(),limit(()=>'The card does not open again.'+saw()));
 check(box().value===words,'The draft lost the picture or the words.'+saw());
""")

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
 check(row.getClientRects().length,'The item stays in its place before the reply.');
 nav.focus();
 check(!document.hasFocus() && parent.document.activeElement===nav,'The user focuses the console during the request');
 finishPost({unread:'false',waiting_for_answer:'true',open_question:'true'});await flush();
 // Item 941: the producer has the next move, so the asked item stays in Working with its record open.
 check(!row.hidden,'The saved question stays in Working.');
 check(parent.document.activeElement===nav,'The response preserves the console focus');
""", add_item=False, reduced_motion=True, in_frame=True)

    def test_role_text_uses_the_test_kind_for_a_test_unit(self) -> None:
        parent = replace(OWNER, kind="test_showrunner")
        unit = replace(OTHER, kind="test_unit", parent=staff.ReportsTo(parent.id), unit_type=staff.UnitDetails("merge"))
        members = staff.StaffSnapshot((MORTY, parent, unit))
        _ = (self.root / "staff.json").write_text(members.encode(), encoding="utf-8")
        item = self.add("Check the test go", number=1)
        _ = the_list.add_ask(MORTY.id, item.id, kind=list_records.AskKind.GO, target=unit.id, what="Check the test.",
                             why="The test needs a go.", config=False, requester=MORTY.id, source="morty")
        names = staff_names.StaffNames(members)
        role = re.sub(r"<[^>]+>", "", without_role_colors(list_page.staff_role_html(unit, names)))
        self.assertEqual(role, f"a test_unit of {parent.name}")
        go, = list_page.go_rows(self.root / "reviews")
        self.assertEqual((go.row.title, go.row.requested_by), ("Check the test.", unit.name))

    def test_go_rows_skip_current_items_without_a_go(self) -> None:
        root = self.root / "reviews"
        _ = self.add("No request")
        approval = self.add("Approval")
        _ = the_list.add_ask(MORTY.id, approval.id, kind=list_records.AskKind.APPROVAL, target=OWNER.id,
                             what="Publish.", why="Check the page.", config=False, requester=MORTY.id, source="morty")
        folder = list_records.folder(MORTY.id)
        requests = ("Current", "Stale", "Missing", "Damaged")
        need_file: list[str] = []
        for title in requests:
            item = self.add(title)
            entry = folder.with_name(".list-projection") / f"{item.id}.json.z"
            before = entry.read_bytes()
            if title == "Stale":
                _ = the_list.folder_links(MORTY.id)
                the_list.save_link_rows()
            _ = the_list.add_ask(MORTY.id, item.id, kind=list_records.AskKind.GO, target=OWNER.id, what=title,
                                 why="Check the page.", config=False, requester=MORTY.id, source="morty")
            if title == "Stale":
                _ = entry.write_bytes(before)
            elif title == "Missing":
                entry.unlink()
                need_file.append(item.id)
            elif title == "Damaged":
                _ = entry.write_bytes(b"bad index")
                need_file.append(item.id)
        failures = record_store.RecordReadFailures()
        decode = cast(Callable[..., object], getattr(the_list, "_load_list_projection"))
        load = cast(Callable[..., object], getattr(the_list, "_load"))
        with (patch.object(the_list, "_decoded_projections", dict[Path, object]()),
              patch.object(the_list, "_after_indexes", dict[Path, object]()),
              patch.object(the_list, "_load", wraps=load) as full,
              patch.object(the_list, "_load_list_projection", wraps=decode) as reads):
            self.assertCountEqual([go.row.title for go in list_page.go_rows(root, failures=failures)], requests)
            decoded = [cast(dict[str, dict[str, str]], call.args[1])["fields"]["title"] for call in reads.call_args_list]
            self.assertCountEqual(decoded, ["Approval", "Current", "Stale"])
            self.assertEqual(len([title for title in decoded if title in requests]), 2)
            self.assertCountEqual([call.args[1] for call in full.call_args_list], need_file)
            sources = record_store.RecordReadFailures()
            self.assertEqual(len(the_list.studio_request_items(sources)), len(requests) + 2)
            self.assertEqual((failures, failures.unavailable), (sources, sources.unavailable))

    def test_recovery_reads_only_changes_with_delivery_files(self) -> None:
        item, page, status = self.linked_change_records()
        other = self.add("Another list")
        list_settings.write_routes(list_records.folder(MORTY.id), {list_settings.Family.CHANGES: list_settings.Route.MOVED})
        second = change_review.list_file("second")

        def publish(listing: Path, target: list_records.ListItem, key: str) -> str:
            details: new_records.ChangeDetails = {
                "listing": listing.name, "merge": "abcdef12", "live": "2026-01-01", "check": "Check the page.",
                "image": "", "production": "", "producer": "", "from_record": True, "request": "", "urgency": ""}
            return item_changes.save(listing, target.id, target.title, details, False, key=key)["#"]

        _ = publish(page.review_list, item, "sdlc/C1")
        _ = publish(second, other, "second/C1")
        native = publish(page.review_list, self.add("Native change"), "")
        recovered = change_page.DeliveryStatus(status.root)
        sent: list[str] = []

        def send(_recipient: staff.StaffId, _sender: str, message: str, **_options: str) -> None:
            sent.append(message)

        with patch.object(change_page, "send_to_staff", send), patch.object(list_records, "_kept_items", dict[str, object]()):
            for number in ("C1", native):
                attempt = status.begin(page, number, "validation", "Check the page.", recipients=(OWNER.id,))
                if number == native:
                    page.review_list.unlink()
                    _ = status.path(page, number).write_text("{}")
                load = cast(Callable[..., object], getattr(the_list, "_load"))
                with (patch.object(list_records, "load", wraps=list_records.load) as reads,
                      patch.object(the_list, "_load", wraps=load) as loaded,
                      patch.object(the_list, "change_item_records", wraps=the_list.change_item_records) as full):
                    change_page.recover_pending(recovered)
                    self.assertNotIn(other.id, [call.args[1] for call in reads.call_args_list])
                    reads.reset_mock()
                    change_page.recover_pending(recovered)
                    reads.assert_not_called()
                    loaded.assert_not_called()
                    full.assert_not_called()
                self.assertEqual(sum(attempt in message for message in sent), 1)
            question = replace(page, review_list=self.root / "question-old.md")
            unknown = status.begin(question, "question-old", "validation", "Other request.", recipients=(OWNER.id,))
            attempt = status.begin(page, "C1", "validation", "Check again.", recipients=(OWNER.id,))
            with patch.object(the_list, "change_item_records", wraps=the_list.change_item_records) as full:
                change_page.recover_pending(recovered)
            full.assert_not_called()
            self.assertFalse(any(unknown in message for message in sent))
            self.assertEqual(sum(attempt in message for message in sent), 1)

            # A new item during the header read invalidates the proof of the holders.
            field = record_store.NumberedRecords.field

            def add_during_read(store: record_store.NumberedRecords, identity: str, name: str) -> str:
                value = field(store, identity, name)
                if name == "record_details":
                    _ = self.add("New arrival")
                return value

            attempt = status.begin(page, "C1", "validation", "Check the new item.", recipients=(OWNER.id,))
            with (patch.object(record_store.NumberedRecords, "field", add_during_read),
                  patch.object(the_list, "change_item_records", wraps=the_list.change_item_records) as full):
                change_page.recover_pending(recovered)
            self.assertGreater(full.call_count, 0)
            self.assertEqual(sum(attempt in message for message in sent), 1)

    def test_go_request_row_role_text_log_line_and_hidden_boxes(self) -> None:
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
        ask = the_list.add_ask(MORTY.id, item.id, kind=list_records.AskKind.GO, target=merge.id, what="Merge needsme to main.",
                               why="The merge needs nate's go.", config=False, requester=MORTY.id, source="morty")
        unknown = the_list.add_ask(MORTY.id, item.id, kind=list_records.AskKind.APPROVAL, target=staff.StaffId("gone-session"),
                                   what="Publish the key.", why="It needs nate.", config=True, requester=MORTY.id, source="morty")
        opened = list_records.load(MORTY.id, item.id)
        self.assertEqual(the_list.answerable_asks(opened, members), (ask,))
        self.assertNotIn(unknown, the_list.answerable_asks(opened, members))
        with patch.object(list_page, "counts_strip", return_value=""):
            markup = self.render_card_fixture(self.root / "reviews").decode()
        # List 3193: an open Go request shows as a Needs me row, not in the item row.
        # The quote leaves out the page script, which looks up an ask by the same attribute.
        self.assertEqual((markup.count('data-ask="'), markup.count("data-go-box-form=")), (0, 0))
        go, = list_page.go_rows(self.root / "reviews")
        self.assertEqual((go.row.key, go.row.requested_by), (f"list-go/{MORTY.id}/{item.id}/{ask.ask_id}", "natemerge"))
        self.assertIn(f'name="ask" value="{ask.ask_id}"', go.fields)
        sent = "Go sent to natemerge. This log shows when natemerge starts and when it is done."
        self.assertNotIn('class="list-go-sent"', markup)
        _ = the_list.give_go(MORTY.id, item.id, ask.ask_id, "0" * 32, source="nate")
        with patch.object(list_page, "counts_strip", return_value=""):
            markup = self.render_card_fixture(self.root / "reviews").decode()
        self.assertNotIn('data-ask="', markup)
        self.assertEqual(list_page.go_rows(self.root / "reviews"), ())
        self.assertIn("Go — nate: Merge needsme to main. → natemerge", text(without_role_colors(markup)))
        # List 1059: a given Go names where it went until the target starts it; then the log says it runs.
        self.assertEqual(text(without_role_colors(markup)).count(sent), 1)
        _ = the_list.start_go(MORTY.id, item.id, ask.ask_id, "0" * 32, caller=merge.id)
        with patch.object(list_page, "counts_strip", return_value=""):
            markup = self.render_card_fixture(self.root / "reviews").decode()
        self.assertNotIn(sent, text(without_role_colors(markup)))
        self.assertIn("Go request is running", text(without_role_colors(markup)))
        # List 6185: a Go whose action did not start waits for its start again, with no new request for nate.
        _ = the_list.return_go(MORTY.id, item.id, ask.ask_id, "0" * 32, reason="The session stopped.", caller=merge)
        with patch.object(list_page, "counts_strip", return_value=""):
            markup = self.render_card_fixture(self.root / "reviews").decode()
        self.assertEqual(text(without_role_colors(markup)).count(sent), 1)
        self.assertIn("Go request is given — natemerge: The session stopped.", text(without_role_colors(markup)))
        self.assertEqual(list_page.go_rows(self.root / "reviews"), ())
        closed = self.add("Closed with an open ask", number=2)
        _ = the_list.add_ask(MORTY.id, closed.id, kind=list_records.AskKind.GO, target=merge.id, what="Merge.",
                             why="It needs nate.", config=False, requester=MORTY.id, source="morty")
        closed = the_list.close(MORTY.id, closed.id, "Done.", source="nate")
        self.assertEqual((len(the_list.open_asks(closed)), the_list.answerable_asks(closed, members)), (1, ()))
        entry = next(entry for entry in list_page.records(include_closed=True) if entry.item.id == closed.id)
        self.assertEqual(list_page.ask_boxes(entry, "secret", names, list_page.AnswerLinks(MORTY.id, list_page.ListLinks.empty(MORTY.id), 0)), "")

    def test_withdrawn_ask_loses_its_button_and_cannot_grant_a_go(self) -> None:
        item = self.add("Merge the needsme unit", number=1)
        ask = the_list.add_ask(MORTY.id, item.id, kind=list_records.AskKind.GO, target=OWNER.id, what="Merge.",
                               why="The merge needs nate's go.", config=False, requester=MORTY.id, source="morty")
        root = self.root / "reviews"
        # Save the record as a click does before it closes the ask.
        entry = go_ledger.record(root, ask=ask, item=f"{MORTY.id}/{item.id}", recipients=(OWNER.id,),
                                 client="192.0.2.2", page="/console/list.html", moment=the_list.now())
        self.assertEqual([go.row.key for go in list_page.go_rows(root)], [f"list-go/{MORTY.id}/{item.id}/A1"])
        the_list.withdraw_ask(MORTY.id, item.id, ask.ask_id, "The merge is complete.", caller=MORTY)
        with patch.object(list_page, "counts_strip", return_value=""):
            markup = self.render_card_fixture(root).decode()
        self.assertEqual(list_page.go_rows(root), ())
        self.assertIn("Ask withdrawn", markup)
        self.assertIn("The merge is complete.", markup)
        with self.assertRaisesRegex(list_records.ListError, "This ask is no longer open"):
            _ = the_list.give_go(MORTY.id, item.id, ask.ask_id, entry["go_id"], source="nate")
        self.assertEqual(go_ledger.check(root, entry["go_id"], OWNER.id),
                         {"ok": False, "text": "the List has no closed ask for this Go."})
        self.assertFalse(go_ledger.read(root, entry["go_id"])["used"])

    def test_go_request_row_names_a_standalone_session(self) -> None:
        identity = staff.StaffId("6c0c0a8e-3c1f-4d8e-9e43-0d51f0a7c2b1")
        clone = staff.StaffRow(identity, "session", "alpha-copy", staff.StaffRoot(), current_session=identity,
                               launch_folder=staff.SessionLaunchFolder("natedev", self.root),
                               home=staff.SessionHome(self.root / ".claude"))
        _ = (self.root / "staff.json").write_text(json.dumps({"schema": 1, "rows": [
            row.to_json() for row in (MORTY, DWIGHT, OWNER, OTHER, clone)]}))
        item = self.add("Review the clone's work")
        ask = the_list.add_ask(MORTY.id, item.id, kind=list_records.AskKind.GO, target=identity,
                               what="Continue the review.", why="The clone needs nate's go.",
                               config=False, requester=MORTY.id, source="morty")
        go, = list_page.go_rows(self.root / "reviews")
        self.assertEqual((go.row.key.rsplit("/", 1)[1], go.row.requested_by), (ask.ask_id, "alpha-copy"))
        names = staff_names.StaffNames(staff.snapshot())
        self.assertEqual(re.sub(r"<[^>]+>", "", without_role_colors(list_page.staff_role_html(clone, names))),
                         "a standalone session")

    def test_failed_no_alerts_the_showrunner(self) -> None:
        item = self.add("Push the branch")
        ask = the_list.add_ask(MORTY.id, item.id, kind=list_records.AskKind.GO, target=OWNER.id,
                               what="Push the branch.", why="The push needs approval.", config=False,
                               requester=MORTY.id, source="morty", details=list_records.GoRequestDetails(OTHER.id, "Push."))
        closed = the_list.close_go_no(MORTY.id, item.id, ask.ask_id, source="nate")
        with (patch.object(change_page, "send_to_staff", side_effect=[OSError("offline"), change_page.DeliveryConfirmed()]) as sender,
              redirect_stderr(io.StringIO())):
            self.assertEqual(list_page.deliver_go_no(list_page.GoNo(MORTY.id, item, closed)), "The team did not receive No.")
        self.assertEqual([attempt.args[0] for attempt in sender.call_args_list], [OTHER.id, OWNER.id])
        self.assertEqual(sender.call_args.kwargs["purpose"], "alert")
        self.assertIn("Drop this step.", cast(str, sender.call_args.args[2]))

    @unittest.skipUnless(shutil.which("google-chrome"), "Chrome is required for this browser test")
    def test_go_and_no_hide_the_row_before_the_reply_and_restore_it_on_failure(self) -> None:
        item = self.add("Push the branch", number=1)
        _ = the_list.add_ask(MORTY.id, item.id, kind=list_records.AskKind.GO, target=OWNER.id,
                             what="Push the branch.", why="The push needs approval.", config=False,
                             requester=MORTY.id, source="morty")
        go, = list_page.go_rows(self.root / "reviews")
        row = for_you_page.card(go.row, go_fields=go.fields)
        self.browser_action_sequence(r"""
 const section=document.querySelector('[data-stops-now]'),cards=section.querySelector('[data-for-you-cards]');
 cards.innerHTML=ROW_MARKUP;
 const card=cards.querySelector('[data-action^="list-go/"]');
 for(const [answer,reply,text] of [
  ['go',{reason:'The server refused this answer.',status:409},'Not sent: The server refused this answer.'],
  ['no',{reason:'The server refused this answer.',status:409},'Not sent: The server refused this answer.'],
  // Another page confirmed this press, and no fact proves the save.
  ['go',{hold_state:'confirmed',headers:{'X-Send-Hold-Outcome':'confirmed'}},UNCONFIRMED_SAVE],
 ]){
  const restored=new Promise(resolve=>{
   const observer=new MutationObserver(()=>{
    if(card.hidden) return;
    observer.disconnect();
    resolve();
   });
   observer.observe(card,{attributes:true});
  });
  const before=requests.length;
  card.querySelector('[data-go-box-form="'+answer+'"] button').click();
  check(requests.length===before+1,answer+' starts one POST');
  check(card.hidden,answer+' hides the request before the reply');
  finishPost(reply);
  await restored;
  const failure=card.querySelector('[data-go-failure]');
  check(failure?.textContent.startsWith(text),answer+' shows the failure on its row');
  check(section.querySelector('[data-for-you-notice]').hidden,answer+' keeps the shared notice empty');
 }
 const notice=section.querySelector('[data-for-you-notice]');
 document.querySelector('#filter-show-needs-me').click();
 // The fixture has no action list. Keep the read failure out, so only the notice can show the section.
 Object.defineProperty(section.querySelector('[data-for-you-unavailable]'),'hidden',{get:()=>true,set(){}});
 const until=async ready=>{
  const deadline=performance.now()+8000;
  while(!ready()){
   if(performance.now()>=deadline) throw new Error('The rows did not refresh.');
   await turn();
  }
 };
 // Count the refreshes of the rows and the replies that the page read. The save outbox has no part in a status read.
 let refreshes=0,reads=0;
 const send=window.fetch,json=Response.prototype.json;
 window.fetch=(path,options)=>{
  if(path===section.dataset.stopsPath && options?.method!=='POST') refreshes++;
  return send(path,options);
 };
 Response.prototype.json=function(){
  const value=json.call(this),read=()=>{reads++;};
  value.then(read,read);
  return value;
 };
 const refresh=()=>dispatchEvent(new MessageEvent('message',{origin:location.origin,data:'for-you-completed'}));
 for(const [answer,unconfirmed,end] of [['go',true,'other message'],['no',false,'delivered'],['no',false,'refused']]){
  const next=card.cloneNode(true);
  next.dataset.action+='/'+answer+'/'+end;
  cards.replaceChildren(next);
  notice.hidden=true;
  next.querySelector('[data-go-box-form="'+answer+'"] button').click();
  finishPost({delivery:'check'});
  await flush();
  check(requests.at(-1).get('delivery')==='check' && notice.hidden,answer+' asks for the result without a notice');
  finishPost({words_delivery:'pending'});
  await flush();
  check(section.hidden,answer+' hides the section without a request or a notice');
  check(notice.hidden,answer+' shows no failure during the send');
  finishPost({words_delivery:unconfirmed ? 'unconfirmed' : 'failed',delivery_unconfirmed:unconfirmed,
              send_failure:unconfirmed ? 'The sender has not confirmed delivery.' : 'The team did not receive No.'});
  await flush();
  check(notice.checkVisibility() && notice.textContent.includes(unconfirmed ? 'not confirmed' : 'did not receive No.'),answer+' reports delivery');
  check(notice.textContent.includes('Your answer is saved and waits. You do not need to do anything.')===!unconfirmed,
   answer+' says that the answer is saved only for a failed send');
  const failure=notice.textContent;
  // A refresh reads the result again, because the server can deliver the answer later.
  const press=JSON.stringify(saveOutbox.lastPress());
  const readAgain=async result=>{
   const count=requests.length;
   await until(()=>{refresh();return requests.length>count;});
   check(requests.length===count+1 && requests.at(-1).get('delivery-mode')==='status',answer+' only reads the result again');
   check(JSON.stringify(saveOutbox.lastPress())===press,answer+' makes no press from a status read');
   if(end==='other message' && result.words_delivery==='delivered') notice.textContent=other;
   const before=reads;
   finishPost(result);
   await until(()=>reads>before);
   await turn();
   replies=results=0;
  };
  const other='Could not clear the request. Try again.';
  await readAgain({words_delivery:'failed',send_failure:'The team did not receive No.'});
  check(notice.checkVisibility() && notice.textContent===failure,answer+' keeps the failure before the delivery');
  await readAgain(end==='refused' ? {status:400,reason:'This item is gone.'} : {words_delivery:'delivered'});
  if(end==='delivered') check(notice.hidden && section.hidden,'A later delivery removes the failure');
  else check(notice.checkVisibility() && notice.textContent===(end==='refused' ? failure : other),end+' keeps the text');
  const count=requests.length,before=refreshes;
  await until(()=>{refresh();return refreshes>before;});
  check(requests.length===count,end+' ends the status reads');
 }
 for(const answer of ['go','no']){
  const next=card.cloneNode(true);
  next.dataset.action+='/'+answer+'/refused status';
  cards.replaceChildren(next);
  notice.hidden=true;
  next.querySelector('[data-go-box-form="'+answer+'"] button').click();
  finishPost({delivery:'check'});
  await flush();
  finishPost({status:400,reason:'The List token does not match this page.'});
  await flush();
  check(notice.checkVisibility() && notice.textContent.startsWith('The sender has not confirmed delivery.'),
   answer+' reports a refused read of its result');
 }
""".replace("ROW_MARKUP", json.dumps(row)).replace("UNCONFIRMED_SAVE", json.dumps(page_frame.UNCONFIRMED_SAVE)), add_item=False)

    @unittest.skipUnless(shutil.which("google-chrome"), "Chrome is required for browser checks")
    def test_browser_needs_me_count_includes_stops_once(self) -> None:
        question = self.studio_team_question()
        alias = staff.StaffId("zzz-list-alias")
        href = studio_page.PAGE_PATH + page_frame.list_item_fragment(alias, question.number, only_item=True)
        refusal = for_you.ForYouRow(f"question/{MORTY.id}/{question.id}.md", "action", question.title, "", "", "",
                                    DWIGHT.name, "The permission check refused the change.", "", NOW.isoformat(),
                                    "open", "automatic", question_href=href)
        rebuild = for_you.ForYouRow("rebuild/mac", "rebuild", "Rebuild", "rebuild", "mac", "", "", "", "",
                                    NOW.isoformat(), "open", "manual")
        go_item = go_ask = ""
        for kind, words in ((list_records.AskKind.GO, "Publish the change."),
                            (list_records.AskKind.APPROVAL, "Approve the report.")):
            item = self.add(words)
            ask = the_list.add_ask(MORTY.id, item.id, kind=kind, target=OWNER.id, what=words, why="Check the result.",
                                   config=False, requester=MORTY.id, source="morty")
            if kind is list_records.AskKind.GO:
                go_item = item.id
                go_ask = ask.ask_id
        marks = frozenset({list_records.ItemMark.NEEDS_ME})
        marked = self.add("Check the page", marks=marks)
        parked = self.add("Check the new decision", marks=marks)
        quiet = self.add("Leave the draft parked", marks=marks)
        for item in (parked, quiet):
            _ = the_list.park(MORTY.id, item.id, NOW + timedelta(days=2), source="nate")
        status = change_page.DeliveryStatus(self.root / "reviews")
        _ = list_question_delivery.ask_question(MORTY.id, parked.id,
            list_records.PageRequest("ask", "question", "What changed?"), status)
        key = "question/another-layout"
        ask = list_exchange.Exchange(list_exchange.Source.STAFF_QUESTION, key, "initial",
            list_exchange.Direction.QUESTION_TO_NATE, "Which width?", NOW, OWNER.id, list_exchange.Nate.USER,
            list_exchange.QuestionWithoutAnswer.OPEN)
        with the_list.lock_exchange_source(key) as source:
            standalone = the_list.file_exchanges(source, (ask,), ask.question, linked=the_list.NextNumber.AVAILABLE,
                                                 owner=OWNER.id, members=staff.snapshot())
        _ = self.answered_list_question()
        _ = the_list.close(MORTY.id, self.add("Old report").id, "The report is retired.", source="nate")
        folder = list_records.folder(alias)
        folder.parent.mkdir(parents=True)
        folder.symlink_to(list_records.folder(MORTY.id), target_is_directory=True)
        initial = self.render_card_fixture(self.root / "reviews", include_counts=False, query="show=needs-me").decode()
        self.assertRegex(initial, rf'<tbody data-list-item[^>]*data-number="{standalone.number}"[^>]*?(?<! hidden)>')
        snapshot = for_you.ForYouSnapshot((refusal, rebuild), (), members=staff.snapshot())
        with patch.object(for_you, "read_for_console", return_value=snapshot), self.studio_review_server() as origin:
            self.open_studio_review_fixture(origin, "#show=needs-me")
            self.studio_wait("document.querySelector('[data-stops-count]')?.textContent==='3'")
            self.assertEqual(self.studio_evaluate("fetch('/console/for-you.json').then(r=>r.json()).then(v=>v.count)"), 7)
            self.assertEqual(self.studio_evaluate("""['show','producer','type'].map(name=>
                document.querySelector('[data-filter-row="'+name+'"] [aria-pressed="true"]').dataset.filterCount)"""),
                ["7", "7", "7"])
            self.assertEqual(self.studio_evaluate("document.querySelector('[data-list-count]').textContent"),
                             "7 things need you · 3 stop work now")

            self.studio_review_check(r"""
 const select=(name,value)=>document.querySelector('[data-filter-row="'+name+'"] [data-filter-value="'+value+'"]').click();
 const checkStops=(kind,expected)=>{
  const cards=[...document.querySelectorAll('[data-stops-now] [data-action]:not([hidden])')];
  check(cards.length===1 && cards[0].dataset.action.startsWith(kind),'Only '+kind+' matches.');
  check(!document.querySelector('[data-empty-result]')?.getClientRects().length,'Hide the empty result while a stop matches.');
  check(document.querySelector('[data-stops-count]').textContent==='1','One stop matches.');
  check(document.getElementById('filter-show-needs-me').dataset.filterCount===expected,'The chip counts the matching rows.');
  check(document.querySelector('[data-list-count]').textContent==='7 things need you · 3 stop work now','The total stays global.');
 };
 select('producer','staff:PRODUCER');await paint();
 check(document.querySelector('[data-filter-row=producer] [aria-pressed=true]').dataset.filterValue==='staff:PRODUCER','The producer stays selected.');
 checkStops('question/','1');
 const stop=document.querySelector('[data-stops-now] [data-action]:not([hidden])');
 stop.hidden=true;await paint();
 check(document.querySelector('[data-reset-empty-filters]')?.getClientRects().length,'Restore Show all items after the last stop.');
 stop.hidden=false;await paint();
 select('producer','all');await paint();
 select('type','question');await paint();
 checkStops('question/','2');
 select('type','all');await paint();
""".replace("PRODUCER", DWIGHT.id))

            parts = (for_you.ForYouCountPart.REBUILD_REQUESTS,)
            for count in (for_you.StaleOpenCount(2, parts), for_you.PartialOpenCount(2, parts)):
                with self.subTest(count=count), patch.object(for_you, "read_for_console", return_value=replace(snapshot, count=count)):
                    self.assertEqual(self.studio_evaluate("""fetch('/console/for-you.json').then(r=>r.json())
                        .then(v=>[v.count,v.stale,v.partial ?? false,v.kept_parts])"""),
                        [7, True, isinstance(count, for_you.PartialOpenCount), list(parts)])

            _ = the_list.park(MORTY.id, marked.id, NOW + timedelta(hours=1), source="nate")
            self.open_studio_review_fixture(origin, "?show=needs-me#show=needs-me")
            self.studio_wait("document.querySelector('[data-stops-count]')?.textContent==='3'")
            self.assertEqual(self.studio_evaluate("fetch('/console/for-you.json').then(r=>r.json()).then(v=>v.count)"), 6)
            self.assertEqual(self.studio_evaluate("document.querySelector('[data-list-count]').textContent"),
                             "6 things need you · 3 stop work now")

            folder = list_records.folder(MORTY.id)
            path = folder / f"{quiet.id}.md"
            original = path.read_bytes()
            _ = path.write_bytes(b"unreadable record")
            entry, = folder.parent.glob(f".*-projection/{go_item}.json.z")
            entry.unlink()
            partial = console.for_you_payload(delivery_status=status)
            self.assertEqual((partial.get("count"), partial.get("partial"), partial.get("stale"), partial.get("kept_parts")),
                             (6, True, True, (for_you.ForYouCountPart.LIST,)))
            page = str(self.studio_evaluate("fetch('/console/for-you.html').then(r=>r.text())"))
            self.assertIn("Publish the change.", page)
            self.assertIn("List: At least one record could not be read.", page)
            self.assertIn('data-keep-rows="list-go"', page)
            the_list.withdraw_ask(MORTY.id, go_item, go_ask, "Done elsewhere.", caller=MORTY)
            refresh = "window.dispatchEvent(new Event('focus'))"
            _ = self.studio_evaluate(refresh)
            self.studio_wait("document.querySelector('[data-for-you-sources]').textContent.includes('List:')")
            _ = self.studio_evaluate("document.querySelector('[data-go-box-form=go] button').click()")
            self.studio_wait("document.querySelector('[data-for-you-notice]').textContent.includes('Your Go was not applied. This ask is no longer open.')")
            _ = path.write_bytes(original)
            # The read after the answer can still run and take in this event, so send it again.
            self.studio_wait(f"({refresh},!document.querySelector('[data-go-box-form=go]'))")

    @unittest.skipUnless(shutil.which("google-chrome"), "Chrome is required for browser checks")
    def test_two_presses_of_one_go_count_once(self) -> None:
        """Press Go. A device that does not know of this press sends Go again. The second save waits for the first."""
        item = self.add("Push the branch", number=1)
        ask = the_list.add_ask(MORTY.id, item.id, kind=list_records.AskKind.GO, target=OWNER.id, what="Push the branch.",
                               why="The push needs approval.", config=False, requester=MORTY.id, source="morty")
        ledger = self.root / "reviews" / go_ledger.LEDGER_FOLDER
        go_post, order_values = serve.ReviewLinksHandler.go_post, serve.StudioSendHolds.order_values
        presses: list[str] = []
        arrived, release = threading.Condition(), threading.Event()

        def wait_then_go(handler: serve.ReviewLinksHandler) -> None:
            _ = release.wait(TEST_HANG_GUARD_SECS)
            go_post(handler)

        def keep_press(holds: serve.StudioSendHolds, hold_id: str, saved: send_hold.PendingFile) -> frozenset[str]:
            with arrived:
                if saved["path"] == go_ledger.GO_PATH and hold_id not in presses:
                    presses.append(hold_id)
                    arrived.notify_all()
            return order_values(holds, hold_id, saved)

        def press(count: int) -> None:
            self.studio_wait("document.querySelector('[data-go-box-form=go] button')?.getClientRects().length")
            _ = self.studio_evaluate("document.querySelector('[data-go-box-form=go] button').click()")
            with arrived:
                self.assertTrue(arrived.wait_for(lambda: len(presses) == count, TEST_HANG_GUARD_SECS))

        with (patch.object(serve.ReviewLinksHandler, "go_post", wait_then_go),
              patch.object(serve.StudioSendHolds, "order_values", keep_press),
              patch.object(for_you, "read_for_console", return_value=for_you.ForYouSnapshot((), (), members=staff.snapshot())),
              patch.object(change_page, "send_to_staff", return_value=change_page.DeliveryConfirmed()) as send,
              self.studio_review_server() as origin):
            try:
                self.open_studio_review_fixture(origin, "#show=needs-me")
                press(1)
                self.reload_studio()
                self.studio_wait("document.querySelector('.stop-row[data-saved-answer] [data-saved-text]')")
                self.assertFalse(self.studio_evaluate("document.querySelector('[data-go-box-form=go] button').getClientRects().length"))
                with patch.object(waiting_presses, "read", return_value=()):
                    _ = self.studio_evaluate("localStorage.clear()")
                    self.reload_studio()
                    press(2)
                release.set()
                self.studio_wait("!Object.keys(localStorage).some(key=>key.startsWith('console-save:'))")
            finally:
                release.set()
        first = send_hold.action_id(presses[0])
        self.assertEqual([path.stem for path in ledger.glob("*.json")], [first])
        current = list_records.load(MORTY.id, item.id)
        saved, = current.asks
        self.assertEqual((saved.ask_id, saved.go_id, saved.is_open), (ask.ask_id, first, False))
        self.assertEqual([line.what.ask.ask_id for line in current.log if isinstance(line.what, list_records.GoGiven)],
                         [ask.ask_id])
        self.assertEqual([call.args[0] for call in send.call_args_list].count(OWNER.id), 1)
        self.assertNotIn("was not applied", unapplied_saves.note_html(MORTY.id, item.id))

    def test_go_requests_show_as_needs_me_rows_and_no_closes_one(self) -> None:
        # List 3193: open Go requests show oldest first in the rows that stop work now.
        newer = self.add("Merge the needsme unit", number=1)
        older = self.add("Push the test branch", number=2)
        first = the_list.add_ask(MORTY.id, older.id, kind=list_records.AskKind.GO, target=OWNER.id, what="Push the branch.",
                                 why="The safety check refused the push.", config=False, requester=MORTY.id, source="morty",
                                 details=list_records.GoRequestDetails(OTHER.id, "One test speed change."))
        with patch.object(the_list, "now", return_value=the_list.now() + timedelta(minutes=5)):
            _ = the_list.add_ask(MORTY.id, newer.id, kind=list_records.AskKind.GO, target=OWNER.id,
                                 what="Merge needsme to main.", why="The merge needs nate's go.", config=False,
                                 requester=MORTY.id, source="morty")
        approval = the_list.add_ask(MORTY.id, newer.id, kind=list_records.AskKind.APPROVAL, target=OWNER.id,
                                    what="Publish the key.", why="It needs nate.", config=False, requester=MORTY.id,
                                    source="morty")
        self.assertEqual(the_list.needs_me_asks(list_records.load(MORTY.id, newer.id), staff.snapshot()), (approval,))
        root = self.root / "reviews"
        with (patch.object(list_page, "counts_strip", return_value=""),
              patch.object(for_you, "read_for_console", return_value=for_you.ForYouSnapshot((), ()))):
            markup = self.render_card_fixture(root).decode()
            rows = for_you_page.render(go_rows=list_page.go_rows(root)).decode()
        text = " ".join(re.sub(r"<[^>]+>", " ", rows).split())
        self.assertLess(text.index("Push the branch."), text.index("Merge needsme to main."))
        for words in ("Stops One test speed change.", "Waits ", "Waiting for your Go"):
            self.assertIn(words, text)
        self.assertEqual(len(re.findall(r"\bWaits [0-9]+ (?:min|h|days)\b", text)), 2)
        self.assertEqual((text.count("Ask a question"), rows.count('data-go-box-form="no"')), (2, 2))
        self.assertIn('data-count="2"', rows)
        self.assertEqual(markup.count('data-ask="'), 1)
        self.assertIn("data-stops-now", markup)
        self.assertNotIn('data-go-box-form="no"', markup)
        token = list_page.signed_token(list_page.form_secret(root), MORTY.id, older.id, go_ledger.token_prefix(first.ask_id))
        body = urlencode({"keeper": MORTY.id, "id": older.id, "ask": first.ask_id, "token": token, "page": "/console/"})
        closed = list_page.save_go_no(root, body)
        self.assertIs(closed.ask.state, list_records.GoState.CLOSED_NO)
        with self.assertRaisesRegex(ValueError, "no longer open"):
            _ = list_page.save_go_no(root, body)
        with (patch.object(change_page, "send_to_staff", side_effect=OSError("offline")) as delivery,
              patch.object(change_page, "alert_delivery_failures") as alert,
              redirect_stderr(io.StringIO()) as errors):
            self.assertTrue(list_page.deliver_go_no(closed))
        alert.assert_called_once()
        delivery.assert_called_once()
        self.assertIn("not sent to", errors.getvalue())
        self.assertEqual(delivery.call_args.args[0], OTHER.id)
        self.assertIn("Drop this step.", cast(str, delivery.call_args.args[2]))
        self.assertEqual([go.row.title for go in list_page.go_rows(root)], ["Merge needsme to main."])

    def test_assigned_producer_receives_and_answers_a_legacy_list_question(self) -> None:
        status = change_page.DeliveryStatus(self.root / "reviews")
        keeper = staff.StaffId("legacy-keeper")
        for recover in (False, True):
            with self.subTest(recover=recover):
                item = self.add("Check the legacy List item")
                item = the_list.update(MORTY.id, item.id, {"producer": DWIGHT.id}, source="morty")
                legacy = list_records.folder(keeper)
                legacy.mkdir(parents=True, exist_ok=True)
                source = legacy / f"{item.id}.md"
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
                send.assert_called_once_with(DWIGHT.id, claimed.message, claimed.message_id)
                self.assertIs(change_page.read_question_attempt(path).state, delivery_state.QuestionSendState.SENT)
                command = claimed.message.split("Answer with this command: ", 1)[1].splitlines()[0]
                arguments = ["The smoke test passed." if word == "<answer>" else word
                             for word in shlex.split(command)[2:]]
                with (patch.object(staff, "caller_identity", return_value=DWIGHT.current_session),
                      redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()) as errors):
                    result = the_list.main(arguments)
                self.assertEqual(result, 0, errors.getvalue())
                answered = list_records.load(keeper, item.id)
                answer = answered.questions[0].answer
                assert isinstance(answer, question_record.Answer)
                self.assertEqual(answer.text, "The smoke test passed.")
                self.assertEqual(answered.log[-1].source, DWIGHT.name)
                self.assertEqual(answered.unread_since, NOW)

    def test_restart_sends_an_old_unsent_question_through_mortys_list_link(self) -> None:
        status = change_page.DeliveryStatus(self.root / "reviews")
        folder = list_records.folder(MORTY.id)
        linked = list_records.folder(OTHER.id)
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
                item = list_records.load(MORTY.id, item.id)
                notice = the_list.feedback_requests(item)[fields["request"]]
                send.assert_called_once()
                self.assertEqual(send.call_args.args[0], MORTY.id)
                self.assertEqual(notice.recipient_id(MORTY.id), MORTY.id)
                self.assertEqual(notice.state, "sent")

    def test_mark_read_adds_words_to_the_producers_message(self) -> None:
        for marks in (frozenset({list_records.ItemMark.NEEDS_ME}), list_records.NO_ITEM_MARKS):
            with self.subTest(marks=marks):
                item = self.add("Read the figures", marks=marks)
                item = the_list.update(MORTY.id, item.id, {"producer": DWIGHT.id}, source="morty")
                recipient, message = self.page_action_messages(item, "read", words=" Use this.\nKeep both lines.  ")[0]
                self.assertEqual(recipient, DWIGHT.id)
                self.assertTrue(message.endswith("\n\nNate's words:\nUse this.\nKeep both lines."))
                if list_records.ItemMark.NEEDS_ME in marks:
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
                        "state": list_records.ItemState.SCHEDULED,
                        "schedule": list_records.ScheduledRun(NOW + timedelta(days=1), "Check the result."),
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

        def stop_notice(store: object, item: list_records.ListItem, **options: object) -> None:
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
        prepared = the_list.action_words_notice(list_records.load(MORTY.id, first.id), fields["request"])
        assert isinstance(prepared, list_records.PageFeedback)
        assert isinstance(prepared.priority, list_records.PriorityWordsRequest)
        self.assertIs(prepared.priority.save, list_records.PriorityWordsSave.PREPARED)
        _ = the_list.make_top_priority(MORTY.id, second.id)
        settle = staff.settle_priority_request
        with (patch.object(staff, "settle_priority_request", wraps=settle) as native,
              patch.object(change_page, "send_to_staff", return_value=None) as send):
            # The server still repeats this save. The recovery leaves it alone.
            list_page.recover_pending(root, held=lambda request: request == fields["request"])
            native.assert_not_called()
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
        notice = the_list.action_words_notice(list_records.load(MORTY.id, first.id), fields["request"])
        assert isinstance(notice, list_records.PageFeedback)
        assert isinstance(notice.priority, list_records.PriorityWordsRequest)
        self.assertIs(notice.priority.save, list_records.PriorityWordsSave.PREPARED)
        with patch.object(change_page, "send_to_staff") as send:
            list_page.deliver(list_page.ListFeedbackDelivery(MORTY.id, first.id, notice.request))
            list_page.recover_pending(root)
            list_page.recover_pending(root)
            replay, _ = list_page.save_action(root, urlencode(fields), top_priority=list_page.TopPriority.SHOWN)
            self.assertIs(replay, list_page.RefusedPriorityWords.NOT_SAVED)
            with self.assertRaisesRegex(list_records.ListError, "different words"):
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

    def test_a_refused_top_with_words_leaves_the_answer_unread(self) -> None:
        root = self.root / "reviews"
        item = self.answered_item("Check the menu")
        unread = list_records.unread_answer_ids(item)
        self.assertTrue(unread)
        fields = self.fields(item, "top", words="Check this item.")
        # The server stops before the priority save, so the repeat of the request saves nothing.
        with patch.object(staff, "settle_priority_request", side_effect=SystemExit), self.assertRaises(SystemExit):
            _ = list_page.save_action(root, urlencode(fields), top_priority=list_page.TopPriority.SHOWN)
        with patch.object(change_page, "send_to_staff"):
            list_page.recover_pending(root)
            delivery, _ = list_page.save_action(root, urlencode(fields), top_priority=list_page.TopPriority.SHOWN)
        self.assertIs(delivery, list_page.RefusedPriorityWords.NOT_SAVED)
        self.assertEqual(list_records.unread_answer_ids(list_records.load(MORTY.id, item.id)), unread)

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
                    if len(remote_calls) == 1:
                        raise staff.StaffUnreadable("The remote reply was lost.")
                    return outcome.value
                remote_calls.append("resolve")
                return staff.settle_priority_request(key, staff.RefuseUnappliedPriority.REQUEST).value

        members = staff.snapshot()
        with (patch.object(staff, "is_owner", return_value=False),
              patch.object(staff, "_authority_snapshot_over_ssh", return_value=members),
              patch.object(staff, "_remote", side_effect=remote_settle)):
            with self.assertRaisesRegex(staff.StaffUnreadable, "The remote reply was lost"):
                _ = list_page.save_action(root, urlencode(fields), top_priority=list_page.TopPriority.SHOWN)
            # The page and the server repeat the same save.
            saved, _ = list_page.save_action(root, urlencode(fields), top_priority=list_page.TopPriority.SHOWN)
        self.assertEqual(remote_calls, ["apply", "apply"])
        assert isinstance(saved, list_page.PriorityWordsDelivery)
        with patch.object(change_page, "send_to_staff", return_value=None) as send:
            list_page.deliver(saved)
            list_page.recover_pending(root)
        send.assert_called_once()
        feedback = the_list.action_words_notice(list_records.load(MORTY.id, item.id), fields["request"])
        assert isinstance(feedback, list_records.PageFeedback)
        assert isinstance(feedback.priority, list_records.PriorityWordsRequest)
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
        saved = list_records.load(MORTY.id, item.id)
        notices = the_list.feedback_requests(saved)
        self.assertEqual(notices[request["request"]].state, "pending")
        self.assertEqual(notices[request["request"] + "-words"].state, "pending")
        self.assertEqual({attempt.args[0] for attempt in pending.call_args_list}, {MORTY.id, DWIGHT.id})
        with (patch.object(change_page, "send_to_staff") as send,
              patch.object(the_list, "park", side_effect=AssertionError("Park repeated"))):
            list_page.recover_pending(root)
            list_page.recover_pending(root)
        self.assertEqual(send.call_count, 2)
        self.assertTrue(all(attempt in pending.call_args_list for attempt in send.call_args_list))
        saved = list_records.load(MORTY.id, item.id)
        self.assertEqual({notice.state for notice in the_list.feedback_requests(saved).values()}, {"sent"})

    def test_start_now_uses_only_the_current_press_words(self) -> None:
        item = the_list.add(MORTY.id, "Start the check", owner=OWNER.id, source="nate", changes={
            "producer": DWIGHT.id, "state": list_records.ItemState.SCHEDULED,
            "schedule": list_records.ScheduledRun(NOW + timedelta(days=1), "Keep the saved instruction."),
        })
        self.assertEqual(self.page_action_messages(item, "start-now", words="Old box words."), [])
        item = list_records.load(MORTY.id, item.id)
        self.assertEqual(self.page_action_messages(item, "start-now", words=" \n "), [])
        saved = list_records.load(MORTY.id, item.id).schedule
        self.assertEqual(saved, list_records.ScheduledRun(NOW, "Keep the saved instruction."))
        assert isinstance(saved, list_records.ScheduledRun)
        self.assertEqual(saved.start_feedback, "")

    def test_start_now_adds_words_to_the_saved_instruction_message(self) -> None:
        for words in (" \n ", "Keep both rows.\nCheck the total."):
            with self.subTest(words=words):
                item = the_list.add(MORTY.id, "Start the check", owner=OWNER.id, source="nate", changes={
                    "producer": DWIGHT.id, "state": list_records.ItemState.SCHEDULED,
                    "schedule": list_records.ScheduledRun(NOW + timedelta(days=1), "Check the result."),
                })
                self.assertEqual(self.page_action_messages(item, "start-now", words=words, schedule_words="Draft."), [])
                scheduled = list_records.load(MORTY.id, item.id).schedule
                assert isinstance(scheduled, list_records.ScheduledRun)
                self.assertEqual(scheduled.words, "Check the result.")
                self.assertEqual(scheduled.start.astimezone(UTC), NOW)
                command = cast(Callable[[str, list_records.RunDelivery, list_records.RunNotice],
                                        tuple[list[str], str]], getattr(the_list, "_scheduled_notice_command"))
                run = list_records.RunDelivery("0" * 32, scheduled, item.title, OWNER.id, DWIGHT.id, 0,
                                           list_records.AwaitingInstruction.OWNER, ())
                for notice, recipient in ((list_records.RunNotice.OWNER_START, OWNER.id),
                                          (list_records.RunNotice.PRODUCER_START, DWIGHT.id)):
                    argv, message = command(item.id, run, notice)
                    self.assertEqual(argv[argv.index("--to") + 1], f"staff:{recipient}")
                    self.assertIn("\nDo this: Check the result.\n", message)
                    self.assertNotIn("Draft.", message)
                    self.assertEqual(message.partition("\n\nNate's words:\n")[2], words.strip())

    def test_go_and_approved_add_words_to_the_targets_message(self) -> None:
        root = self.root / "reviews"
        for kind in (list_records.AskKind.GO, list_records.AskKind.APPROVAL):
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
                legacy = list_records.folder(keeper)
                legacy.mkdir(parents=True, exist_ok=True)
                created = list_records.folder(MORTY.id) / f"{item.id}.md"
                _ = (legacy / f"{item.id}.md").write_text(created.read_text().replace(MORTY.id, keeper))
                created.unlink()
                markup = self.render_card_fixture(root, include_counts=False).decode()
                self.assertIn(f'data-key="{keeper}/{item.id}"', markup)
                member = staff.local_snapshot().by_id(keeper)
                keeper_name = member.name if member is not None else keeper
                self.assertIn(f'Tell {keeper_name}</button>', markup)

                def submit(action: str, *, words: str = "", until: str = "") -> list_page.ListActionSubmission:
                    current = list_records.load(keeper, item.id)
                    request, token = list_page.signed_item_request(
                        list_page.ListRecord(keeper, current), list_page.form_secret(root))
                    return list_page.submit(root, urlencode(dict(
                        keeper=keeper, id=item.id, request=request, token=token, action=action, words=words,
                        until=until)))

                self.assertIsInstance(submit("read"), change_page.NoMessageDelivery)
                self.assertIs(list_records.load(keeper, item.id).unread_since, list_records.NoTimestamp.UNSET)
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
                self.assertEqual(list_records.load(keeper, item.id).questions[0].words, "Which check passed?")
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
                    answered = list_records.load(keeper, item.id)
                    answer = answered.questions[0].answer
                    assert isinstance(answer, question_record.Answer)
                    self.assertEqual(answer.text, "The smoke test passed.")
                    self.assertEqual(answered.log[-1].source, member.name)
                    self.assertEqual(answered.unread_since, NOW)
                removed = submit("remove")
                assert isinstance(removed, list_page.ListFeedbackDelivery)
                self.assertEqual(removed.keeper, keeper)
                self.assertIs(list_records.load(keeper, item.id).state, list_records.ItemState.CLOSED)

    def test_tell_accepts_a_stored_producer_id_with_a_period(self) -> None:
        root = self.root / "reviews"
        producer = staff.StaffId("producer." + "a" * 32)
        item = self.add("The assigned item")
        _ = self.assign_legacy_producer(item, producer)
        stored = list_records.load(MORTY.id, item.id)
        self.assertEqual(stored.producer, producer)
        fields = self.fields(stored, "tell", words="Keep these words.")
        for suffix in ("", "." + "b" * 32):
            with self.subTest(suffix=suffix):
                request = fields["request"] + suffix
                delivery = list_page.submit(root, urlencode({**fields, "request": request}))
                self.assertEqual(delivery, list_page.ListFeedbackDelivery(MORTY.id, item.id, request))
                saved = the_list.feedback_requests(list_records.load(MORTY.id, item.id))[request]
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
        feedback = the_list.feedback_requests(list_records.load(MORTY.id, item.id))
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
                             (f"staff:{moved.id}", change_page.SENDER,
                              f"Studio: nate's words for item {item.number}\nKeep these words."))
            self.assertEqual(send.call_args.kwargs["recipient_key"], DWIGHT.id)
        saved = the_list.feedback_requests(list_records.load(MORTY.id, item.id))[fields["request"]]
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
        _ = the_list.save_feedback(MORTY.id, item.id, list_records.PageFeedback(request, "Recover these words."))
        with patch.object(change_page, "send_to_staff") as send:
            list_page.recover_pending(root)
            send.assert_called_once()
            self.assertEqual(send.call_args.args[0], MORTY.id)
            self.assertEqual(send.call_args.args[2], f"List page: nate's words for item {item.number}\nRecover these words.")
        feedback = the_list.feedback_requests(list_records.load(MORTY.id, item.id))[request]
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
            self.assertEqual(send.call_args.args[0], f"staff:{OWNER.id}")
            alert = cast(str, send.call_args.args[2])
            list_page.recover_notices(root)
            send.assert_called_once()
            self.assertIn("List feedback needs attention", alert)
            self.assertIn("Keep these words.", alert)
        saved = the_list.feedback_requests(list_records.load(MORTY.id, item.id))[fields["request"]]
        self.assertEqual((saved.state, saved.words, saved.alerted_to), ("alerted", "Keep these words.", OWNER.name))

    def test_tell_marks_an_unread_update_read_once_and_saves_feedback(self) -> None:
        item = self.add("Read the update before sending feedback")
        fields = self.fields(item, "tell", words="Keep this result.")
        for _ in range(2):
            _ = list_page.submit(self.root / "reviews", urlencode(fields))
        saved = list_records.load(MORTY.id, item.id)
        self.assertIs(saved.unread_since, list_records.NoTimestamp.UNSET)
        self.assertEqual([(entry.what, entry.source) for entry in saved.log if isinstance(entry.what, list_records.MarkedRead)],
                         [(list_records.MarkedRead(), list_records.PAGE_SOURCE)])
        self.assertEqual(the_list.feedback_requests(saved)[fields["request"]].words, "Keep this result.")

        root = self.root / "reviews"
        working, delivered = list_records.ItemState.WORKING, list_records.ItemState.DELIVERED
        needs_me, blocked = list_records.ItemMark.NEEDS_ME, list_records.ItemMark.BLOCKED
        for keeper, before, marks, after, retained in (
            (MORTY.id, working, frozenset({needs_me}), working, list_records.NO_ITEM_MARKS),
            (DWIGHT.id, delivered, list_records.NO_ITEM_MARKS, working, list_records.NO_ITEM_MARKS),
            (MORTY.id, working, frozenset({blocked}), working, frozenset({blocked})),
        ):
            with self.subTest(keeper=keeper, state=before, marks=marks):
                item = self.add("Check the Tell state", before, marks=marks)
                if keeper != MORTY.id:
                    legacy = list_records.folder(keeper)
                    legacy.mkdir(parents=True)
                    _ = (list_records.folder(MORTY.id) / f"{item.id}.md").rename(legacy / f"{item.id}.md")
                request, token = list_page.signed_item_request(
                    list_page.ListRecord(keeper, item), list_page.form_secret(root))
                body = urlencode(dict(keeper=keeper, id=item.id, request=request, token=token,
                                      action="tell", words="Keep this state change.", until=""))
                delivery, state = list_page.save_action(root, body, include_detail=True)
                assert state is not None
                saved = list_records.load(keeper, item.id)
                self.assertEqual((saved.state, saved.marks), (after, retained))
                self.assertEqual((state["item_state"], state["unread"]), (after.value, "false"))
                self.assertEqual(saved.questions, ())
                self.assertEqual(delivery, list_page.ListFeedbackDelivery(keeper, item.id, request))
                self.assertEqual(the_list.feedback_requests(saved)[request].words, "Keep this state change.")
                _ = list_page.submit(root, body)
                self.assertEqual(list_records.load(keeper, item.id), saved)

    def test_tell_on_a_read_item_adds_no_read_log_entry(self) -> None:
        item = self.add("An update already read")
        item = the_list.mark_read(MORTY.id, item.id, source="nate")
        before = tuple(entry for entry in item.log if isinstance(entry.what, list_records.MarkedRead))
        fields = self.fields(item, "tell", words="Keep this result.")
        _ = list_page.submit(self.root / "reviews", urlencode(fields))
        saved = list_records.load(MORTY.id, item.id)
        self.assertEqual(tuple(entry for entry in saved.log if isinstance(entry.what, list_records.MarkedRead)), before)
        self.assertEqual(the_list.feedback_requests(saved)[fields["request"]].words, "Keep this result.")

    def test_refused_tell_keeps_the_unread_update_and_log(self) -> None:
        item = self.add("Keep the unread update after a refusal")
        for words in ("", " \t\n "):
            with self.subTest(words=words), self.assertRaises(question_record.AnswerRefused):
                _ = list_page.submit(self.root / "reviews", urlencode(self.fields(item, "tell", words=words)))
            self.assertEqual(list_records.load(MORTY.id, item.id), item)

    def test_tell_storage_failure_keeps_the_unread_update_and_log(self) -> None:
        item = self.add("Keep the update when feedback storage fails")
        fields = self.fields(item, "tell", words="Keep this result.")
        with patch.object(the_list, "save_feedback", side_effect=OSError("Fixture storage failure")):
            with self.assertRaises(OSError):
                _ = list_page.submit(self.root / "reviews", urlencode(fields))
        self.assertEqual(list_records.load(MORTY.id, item.id), item)

    def test_tell_read_failure_keeps_feedback_and_reports_the_unread_update(self) -> None:
        item = self.add("Keep feedback when the read write fails")
        root = self.root / "reviews"
        fields = self.fields(item, "tell", words="Keep this result.")
        with patch.object(the_list, "mark_read_after_action", side_effect=OSError("Fixture read failure")):
            delivery = list_page.submit(root, urlencode(fields))
        saved = list_records.load(MORTY.id, item.id)
        self.assertEqual(saved.unread_since, item.unread_since)
        self.assertFalse(any(isinstance(entry.what, list_records.MarkedRead) for entry in saved.log))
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
        saved = list_records.load(MORTY.id, item.id)
        self.assertEqual(saved, newer)
        self.assertEqual(len(the_list.feedback_requests(saved)), 1)
        self.assertEqual(sum(isinstance(entry.what, list_records.MarkedRead) for entry in saved.log), 1)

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
                    feedback = list_records.PageFeedback(request, words, read_update=the_list.unread_update(item))
                    _ = the_list.save_feedback(MORTY.id, item.id, feedback)
                if case == "newer":
                    item = the_list.update(MORTY.id, item.id, {"latest_status": "A newer result arrived."}, source="morty")
                _ = list_page.submit(root, body)
                saved = list_records.load(MORTY.id, item.id)
                self.assertEqual(saved.unread_since, item.unread_since)
                self.assertEqual(len(the_list.feedback_requests(saved)), 1)
                self.assertEqual(sum(isinstance(entry.what, list_records.MarkedRead) for entry in saved.log), 0)

    def test_conflicting_tell_keeps_a_newer_update_unread(self) -> None:
        item = self.add("Refuse new words under the saved request")
        fields = self.fields(item, "tell", words="Keep this result.")
        root = self.root / "reviews"
        _ = list_page.submit(root, urlencode(fields))
        newer = the_list.update(MORTY.id, item.id, {"latest_status": "A newer result arrived."}, source="morty")
        with self.assertRaises(list_records.ListError):
            _ = list_page.submit(root, urlencode({**fields, "words": "Different words."}))
        self.assertEqual(list_records.load(MORTY.id, item.id), newer)

    def test_tell_keeps_an_update_that_arrives_after_feedback_storage_unread(self) -> None:
        item = self.add("Keep the update that arrives during Tell")
        fields = self.fields(item, "tell", words="Keep this result.")
        save_feedback = the_list.save_feedback

        def save(keeper: staff.StaffId, identity: str, feedback: list_records.PageFeedback) -> list_records.PageFeedback:
            saved = save_feedback(keeper, identity, feedback)
            _ = the_list.update(keeper, identity, {"latest_status": "A newer result arrived."}, source="morty")
            return saved

        with patch.object(the_list, "save_feedback", side_effect=save):
            _ = list_page.submit(self.root / "reviews", urlencode(fields))
        saved = list_records.load(MORTY.id, item.id)
        self.assertEqual(saved.unread_since, item.unread_since)
        self.assertEqual(saved.latest_status, "A newer result arrived.")
        self.assertFalse(any(isinstance(entry.what, list_records.MarkedRead) for entry in saved.log))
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
 return Response.json({unread:'UNREAD'});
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
 for(let tries=0;tries<400 && form.dataset.sending;tries++) await new Promise(resolve=>setTimeout(resolve,5));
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
            item = self.add("Check the waiting result", marks=frozenset({list_records.ItemMark.NEEDS_ME}))
            browser = self.chrome()
            root = self.root / "reviews"
            with (patch.object(serve, "tailscale_ip", return_value="127.0.0.1"),
                  patch.object(change_page, "send_to_staff", return_value=change_page.DeliveryConfirmed()),
                  started_review_server(("127.0.0.1", 0), root) as server):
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
 for(const end=Date.now()+15000;!row.hidden && Date.now()<end;) await new Promise(resolve=>setTimeout(resolve,20));
 return {before,after:[row.hidden,Number(chip.dataset.filterCount),row.dataset.state],
  sameRow:row===document.querySelector('[data-number="ITEM_NUMBER"]')};
})()""".replace("STUDIO_FORM", AWAIT_STUDIO_FORM).replace("ITEM_NUMBER", str(item.number)),
                        "awaitPromise": True, "returnByValue": True}, browser.session)
                    self.assertNotIn("exceptionDetails", result)
                    value = cast(dict[str, object], result["result"])
                    self.assertEqual(value.get("value"), {
                        "before": [False, 1], "after": [True, 0, "Working"], "sameRow": True})
                    self.assertIs(list_records.load(MORTY.id, item.id).state, list_records.ItemState.WORKING)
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
  if(options.method==='POST' && !String(path).endsWith('/confirm')) holds.push(new Headers(options.headers).get('X-Undo-Hold'));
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
 check(tell.id.startsWith(signed.request.value+'.') && signed.request.value.endsWith('~'+RECIPIENT_ID) && tell.token===signed.token.value,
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
        saved = list_records.load(MORTY.id, item.id)
        with (patch.object(change_page, "send_to_staff") as send,
              patch.object(change_review, "lists_directory", return_value=self.root / "lists")):
            list_page.recover_pending(self.root / "reviews")
            send.assert_called_once()
            self.assertIn("Ask sdlc for an ETA.", cast(str, send.call_args.args[2]))
            list_page.recover_pending(self.root / "reviews")
            send.assert_called_once()
        self.assertEqual(the_list.feedback_requests(list_records.load(MORTY.id, item.id)),
                         {key: replace(value, state="sent", confirmed_recipients=(MORTY.id,), delivered_at=NOW)
                          for key, value in the_list.feedback_requests(saved).items()})
        delivery = list_page.submit(root, urlencode(self.fields(item, "remove")))
        def fail_message(recipient: staff.StaffId, _sender: str, _message: str, *, key: str, **_options: str) -> None:
            self.assertTrue(key.startswith("review:"))
            if recipient == MORTY.id:
                raise RuntimeError("fixture offline")
        with (patch.object(change_page, "send_to_staff", side_effect=fail_message) as send,
              redirect_stderr(io.StringIO())):
            list_page.deliver(delivery)
            self.assertEqual(send.call_count, 2)
            self.assertIn("List feedback needs attention", cast(str, send.call_args.args[2]))
            self.assertIn("nate closed item 1", cast(str, send.call_args.args[2]))
            self.assertEqual(send.call_args.args[0], OWNER.id)
            list_page.recover_pending(self.root / "reviews")
            list_page.deliver(delivery)
            self.assertEqual(send.call_args_list[2:], [send.call_args_list[0]] * 2)
            alerted = list_records.load(MORTY.id, item.id)
            latest = tuple(the_list.feedback_requests(alerted).values())[-1]
            self.assertEqual((latest.state, latest.alerted_to), ("alerted", "sdlc"))
            self.assertNotIn("not sent to morty; sdlc told", without_role_colors(self.render_card_fixture(root).decode()))
            self.assertEqual(the_list.mark_read(MORTY.id, item.id, source="morty"), alerted)
            self.assertNotIn("not sent to morty; sdlc told", without_role_colors(self.render_card_fixture(root).decode()))
        self.assertEqual(list_records.load(MORTY.id, item.id).state, list_records.ItemState.CLOSED)

    def test_failed_alert_keeps_feedback_pending_for_post_and_startup_retries(self) -> None:
        root = self.root / "reviews"
        item = self.add("Retry when the alert fails")
        fields = self.fields(item, "tell", words="Keep trying until someone receives this.")
        delivery = list_page.submit(root, urlencode(fields))
        pending = list_records.load(MORTY.id, item.id)
        with (patch.object(change_page, "send_to_staff", side_effect=RuntimeError("all sends fail")) as send,
              redirect_stderr(io.StringIO())):
            list_page.deliver(delivery)
            self.assertEqual(send.call_count, 2)
            self.assertEqual(the_list.feedback_requests(list_records.load(MORTY.id, item.id))[fields["request"]].state, "pending")
            self.assertNotIn("not sent to morty; sdlc told", without_role_colors(self.render_card_fixture(root).decode()))
            list_page.deliver(list_page.submit(root, urlencode(fields)))
            self.assertEqual(send.call_count, 4)
            list_page.recover_pending(self.root / "reviews")
            self.assertEqual(send.call_count, 6)
            expected = tuple(replace(entry, what=replace(entry.what, failed_recipients=(MORTY.id,)))
                             if isinstance(entry.what, list_records.PageFeedback) else entry for entry in pending.log)
            self.assertEqual(list_records.load(MORTY.id, item.id), replace(pending, log=expected))
        with patch.object(change_page, "send_to_staff") as send:
            list_page.deliver(list_page.submit(root, urlencode(fields)))
            send.assert_called_once()
            list_page.recover_pending(self.root / "reviews")
            send.assert_called_once()
        saved = list_records.load(MORTY.id, item.id)
        self.assertEqual(the_list.feedback_requests(saved)[fields["request"]].state, "sent")

    def test_feedback_save_failures_leave_recoverable_requests_only(self) -> None:
        root = self.root / "reviews"
        item = self.add("Save before sending")
        for published in (False, True):
            with self.subTest(published=published):
                fields = self.fields(item, "tell", words="Keep these words.")
                original = the_list.save_feedback
                def failed_save(keeper: staff.StaffId, identity: str, feedback: list_records.PageFeedback) -> list_records.PageFeedback:
                    if published:
                        _ = original(keeper, identity, feedback)
                    raise OSError("fixture save failed")
                with patch.object(the_list, "save_feedback", side_effect=failed_save):
                    with self.assertRaisesRegex(OSError, "fixture save failed"):
                        _ = list_page.submit(root, urlencode(fields))
                saved = list_records.load(MORTY.id, item.id)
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
