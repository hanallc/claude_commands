"""Test List repair reports, drafts and undo."""
from __future__ import annotations
import json
import shutil
import threading
import time
import unittest
from concurrent.futures import Future
from typing import cast
from unittest.mock import patch
from urllib.parse import urlencode
from xml.etree import ElementTree
from scripts.production import list_records
from scripts.lib import conf
from scripts.lib.test_hang_guard import TEST_HANG_GUARD_SECS
from scripts.lint.memory_test_support import write_config_fixture
from scripts.review_links.test_page_question import question_outcome
from scripts.production import staff
from scripts.review_links import list_page
from scripts.review_links import change_page
from scripts.review_links.list_page_test_support import (
    ListPageFixture, MORTY, OWNER, DWIGHT, load_tests as load_tests,
)


class ListPageDeliveryTests(ListPageFixture):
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
 {form}.elements.words.dispatchEvent(new Event('input'));
 void Object.defineProperty(window,'sessionStorage',{{get(){{throw new Error('Storage unavailable.');}}}});""")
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
 const inPlace=()=>Boolean(item().getClientRects().length) && item().dataset.state==="Working";
 let duringUndo,afterUndo;
 await new Promise((resolve,reject)=>{{
  const timer=setTimeout(()=>{{observer.disconnect();reject(new Error('Studio did not show the pending delivery.'));}},25000);
  const observer=new MutationObserver(()=>{{
   if(undo()) duringUndo=inPlace();
   else if(duringUndo!==undefined && afterUndo===undefined) afterUndo=inPlace();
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
                self.assertEqual(result, [["Working", True, False, False, "1"], True, False, True, True])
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
    def test_the_page_reloads_for_a_new_script_while_a_not_fixed_waits_for_its_delivery(self) -> None:
        item = self.file_repaired_report("Fix the menu")
        _ = write_config_fixture(conf.path("review_links"), "undo_seconds=1\n")
        release = threading.Event()

        def send(recipient: staff.StaffId, _sender: str, message: str, **_options: str) -> None:
            if recipient == OWNER.id and "Not fixed for item" in message:
                self.assertTrue(release.wait(TEST_HANG_GUARD_SECS))

        with (patch.object(change_page, "send_to_staff", side_effect=send),
              self.studio_review_server() as origin):
            try:
                self.open_not_fixed_probe(origin, item)
                # Words in a form stop a reload.
                _ = self.studio_evaluate("""repairForm().elements.words.value='';
repairForm().elements.words.dispatchEvent(new Event('input'));
repairButton().click()""")
                self.studio_wait("repairStatus()==='Saved. Delivery is pending.'")
                browser = self.chrome()
                browser.loaded.clear()
                _ = self.studio_evaluate("""document.querySelector('[data-page-status]').dataset.scriptVersion='older-script';
document.dispatchEvent(new Event('review-item-saved'))""")
                deadline = time.monotonic() + 20
                while not browser.loaded:
                    _ = browser.read(deadline)
                self.assertFalse(release.is_set())
            finally:
                release.set()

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
                # The page repeats the lost check without another press.
                self.studio_wait("followedRepairChecks.length && repairRow().dataset.state==='Working'")
                self.assertIs(self.studio_evaluate("followedRepairChecks[0]===originalRepairCheck && repairPosts===1"),
                              True)
                release.set()
                self.studio_wait("repairStatus()==='' && repairForm().elements.words.value===''")
            finally:
                release.set()
        self.assertCountEqual([call.args[0] for call in sent.call_args_list], [OWNER.id, DWIGHT.id])

    def test_repair_and_not_fixed_keep_links_in_the_open_item(self) -> None:
        repair_url = "https://example.test/repair"
        feedback_url = "https://example.test/feedback"
        item = self.file_repaired_report("Fix the menu", f"Try {repair_url}.")
        root = self.root / "reviews"
        body = self.render_card_fixture(root, include_counts=False).decode()
        row = body.split('<tr class="list-row">', 1)[1].split("</tr>", 1)[0]
        self.assertIn('<td data-label="Next step">—</td>', row)
        self.assertNotIn(repair_url, row)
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
   if(undoOutcome==='undone') return Response.json(delivered,{headers:{'X-Send-Hold-Outcome':'result'}});
   return Response.json({reason:'The hold result is unavailable.',keep_seconds:2592000},
    {status:404,headers:{'X-Send-Hold-Outcome':'missing'}});
  }
  if(options.method==='POST'){
   const fields=new URLSearchParams(options.body);
   check(new Headers(options.headers).get('X-Undo-Hold')==='1',
    fields.get('action')+' uses the shared Undo flow.');
   if(undoOutcome!=='undone' && requests.length){
    check(fields.toString()===requests[0].toString(),'Recovery repeats the original request.');
    check(undoPath==='/send-hold/'+new Headers(options.headers).get('X-Undo-Request')+'/undo',
     'Recovery keeps the original hold.');
    return Response.json({reason:'The hold result is unavailable.'});
   }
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
 if(undoOutcome==='undone' && text.trim()) Storage.prototype.setItem=function(key,value){
  if(this===sessionStorage) throw new Error('Storage unavailable.');
  store.call(this,key,value);
 };
 try{submit('not works');}finally{Storage.prototype.setItem=store;}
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
  check(toast().textContent.includes('Sending.') && row.dataset.state==='Delivered',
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
 const originalFetch=window.fetch,limit=AbortSignal.timeout;
 const configured=Number(document.querySelector('[data-list]').dataset.requestTimeoutSeconds)*1000;
 AbortSignal.timeout=milliseconds=>{
  lastTimeout=milliseconds;
  return limit.call(AbortSignal,milliseconds);
 };
 let heldPost,resultRead,repeatedRead,receiptRead,retryPost,holdReads=0,lastTimeout;
 const button=form.querySelector('[value="not works"]');
 const until=async(condition,message)=>{
  const end=performance.now()+4000;
  while(!condition()){
   if(performance.now()>end) throw new Error(message);
   await new Promise(resolve=>requestAnimationFrame(resolve));
  }
 };
 window.fetch=async(path,options={})=>{
  const timeout=lastTimeout;
  if(String(path).endsWith('/confirm')) return Response.json({});
  if(String(path).startsWith('/send-hold/')){
   if(++holdReads===1){
    resultRead=timeout;
    return Response.json({reason:'The fixture lost the result.'},{status:503});
   }
   repeatedRead=timeout;
   return Response.json({unread:'true',not_fixed_receipt:{request:requests[0].get('request'),state:'accepted'}},
    {headers:{'X-Send-Hold-Outcome':'result'}});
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
  return Response.json({unread:'true',not_fixed_receipt:{request:requests[0].get('request'),state:'delivered'}});
 };
 show('all');
 form.elements.words.value='The last menu choice still disappears.';
 form.elements.words.dispatchEvent(new Event('input'));
 submit('not works');
 await until(()=>!form.dataset.sending && !button.disabled,'The first send did not finish.');
 button.click();
 await until(()=>requests.length===2 && !form.dataset.sending,'The accepted retry did not finish.');
 check(heldPost===configured,'The held POST uses the configured timeout.');
 check(resultRead===configured,'The held result uses the configured timeout.');
 check(repeatedRead===configured,'The repeated result read uses the configured timeout.');
 check(receiptRead===configured,'The receipt read uses the configured timeout.');
 check(retryPost===configured,'The accepted retry POST uses the configured timeout.');
"""
        self.browser_action_sequence(steps, add_item=False, reduced_motion=True)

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
 check(row.querySelector('[data-label="Next step"]').textContent==='—','The row leaves the check in the panel.');
 const text='The last choice is missing.', words=form.elements.words;
 words.value=text;words.dispatchEvent(new Event('input'));
 const first=submit('not works');
 const receipt=state=>({not_fixed_receipt:{request:first.id,state}});
 finishPost({...result,...receipt(expected ? 'delivered' : 'accepted')});
 await until(()=>row.dataset.state==='Working' && row.hidden && !form.dataset.sending,'The saved item did not leave Delivered.');
 show('working');
 row.querySelector('.list-toggle').click();
 await until(()=>recordDetails(row)?.querySelector('[data-feedback-form]'),'Working did not open the saved card.');
 const detail=recordDetails(row),nextStep=detail.querySelector('.list-field-next_step');
 const nextStepCell=row.querySelector('[data-label="Next step"]');
 check(!nextStep,'The card does not repeat the repair step.');
 check(nextStepCell.textContent==='dwight repairs it again','The row says who repairs it again.');
 check(nextStepCell.querySelector('.staff-name')?.textContent==='dwight',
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


if __name__ == '__main__':
    _ = unittest.main()
