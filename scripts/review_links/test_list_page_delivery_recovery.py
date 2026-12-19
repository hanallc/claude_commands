"""Test List delivery status and recovery for Not fixed."""
from __future__ import annotations
import json
import os
import shutil
import threading
import unittest
from typing import cast
from unittest.mock import patch
from scripts.lib import conf
from scripts.lib.test_hang_guard import TEST_HANG_GUARD_SECS
from scripts.lint.memory_test_support import write_config_fixture
from scripts.production import staff
from scripts.review_links import list_page, serve
from scripts.review_links import change_page
from scripts.review_links import send_hold
from scripts.review_links.server_test_support import started_review_server
from scripts.review_links.list_page_test_support import (
    ListPageFixture, OWNER, DWIGHT, AWAIT_STUDIO_FORM, load_tests as load_tests,
)


class ListPageDeliveryTests(ListPageFixture):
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
        _ = write_config_fixture(conf.path("review_links"), "undo_seconds=1\n")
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
        _ = write_config_fixture(conf.path("review_links"), "undo_seconds=4\n")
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
        _ = write_config_fixture(conf.path("review_links"), "undo_seconds=0\n")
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
        _ = write_config_fixture(conf.path("review_links"), "undo_seconds=0\n")
        reason = "The owner cannot receive messages."
        with (patch.object(change_page, "send_to_staff", side_effect=RuntimeError(reason)),
              patch.object(change_page, "alert_delivery_failures", return_value=False),
              self.studio_review_server() as origin):
            self.open_not_fixed_probe(origin, item)
            _ = self.studio_evaluate("repairButton().click()")
            self.studio_wait("repairStatus() && repairStatus()!=='Saved. Delivery is pending.'")
            self.assertEqual(self.studio_evaluate("repairStatus()"), f"Delivery failed: {reason}")
            self.assertEqual(self.studio_evaluate("repairRow().dataset.state"), "Working")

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
 let result,released=false;
 window.fetch=async(path,options={})=>{
  // Release the real hold when the browser resumes the lost request.
  if(!released && postedHolds.length===2 && String(path)==='/send-hold/'+postedHolds[0]){
   released=true;
   await actualFetch(path+'/send',{method:'POST'});
  }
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


if __name__ == '__main__':
    _ = unittest.main()
