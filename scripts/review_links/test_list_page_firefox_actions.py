"""Test List picture changes, undo and priority in Firefox."""
from __future__ import annotations
import base64
import json
import shutil
import threading
import unittest
from datetime import timedelta
from typing import BinaryIO, cast, override
from unittest.mock import patch
from scripts.production import list_records
from scripts.lint.memory_test_support import write_config_fixture
from scripts.production import staff, the_list
from scripts.review_links import list_page, serve, studio_page
from scripts.review_links import change_page, image_store, images, send_hold
from scripts.review_links import review_page
from scripts.review_links.browser_test_support import UNDO_ACTION_SCRIPT
from scripts.review_links.server_test_support import started_review_server
from scripts.review_links.test_record_table import save_notice_failures
from scripts.review_links.list_page_test_support import (
    ListPageFixture, MORTY, OWNER, DWIGHT, NOW, load_tests as load_tests,
)


class ListPageFirefoxTests(ListPageFixture):
    @unittest.skipUnless(shutil.which("firefox"), "Firefox is required for browser checks")
    def test_list_picture_delete_waits_for_undo_and_restores_a_refusal(self) -> None:
        from scripts.review_links.test_review_submissions import PNG

        root = self.root / "reviews"
        shot = self.root / "layout.png"
        _ = shot.write_bytes(base64.b64decode(PNG))
        directory = images.images_root(root)
        overview = image_store.register_file(shot, directory, "Overview")
        pair = image_store.register_file(shot, directory, "Details and revised", before=shot)
        # Only the picture record links the deleted picture to the item.
        picture = image_store.register_file(shot, directory, "Layout", list_item="L1", list_keeper=MORTY.id)
        links = [f"{images.PAGE_PATH}#image={record['id']}" for record in (overview, pair)]
        _ = self.add("Check the layout", number=1, evidence=" ".join((*links, "https://example.test/layout")))
        self.check_list_browser_actions(r'''
 const picture=()=>recordDetails(row()).querySelector('[data-list-picture="DELETED_PICTURE"]');
 const box=()=>recordDetails(row()).querySelector('.item-links');
 const remainingPictures=()=>[...box().querySelectorAll('[data-list-picture]:not([hidden])')];
 const keptPictures=()=>remainingPictures().map(line=>line.querySelectorAll('img').length).join(',')==='1,2';
 const toast=()=>document.querySelector('[data-send-undo]');
 const pressedAt=hold=>JSON.parse(localStorage.getItem('console-save:'+hold))?.pressedAt;
 const reloadHold=sessionStorage.getItem('picture-delete-reload');
 if(reloadHold==='saved'){
  check(!picture(),'The reloaded page omits the deleted picture.');
  check(keptPictures(),'The two earlier picture rows stay visible.');
  check(box().querySelector('li:last-child .item-link-label').textContent==='example.test/layout','The ordinary link stays.');
 }else if(reloadHold){
  check(!sessionStorage.getItem('picture-delete-release'),'Reload leaves the hold on the server.');
  const {hold,undo,pressed}=JSON.parse(reloadHold);
  await wait(()=>picture()?.hidden);
  check(pressed && pressedAt(hold)===pressed,'Reload keeps the original press time.');
  check(keptPictures(),'Only the third picture row stays hidden after reload.');
  if(undo){
   await wait(()=>toast()?.querySelector('button'));
   toast().querySelector('button').click();
   check(!picture().hidden,'Undo after reload must restore the picture at the press.');
   await wait(()=>!toast());
   const result=await fetch(HOLD_PATH+'/'+hold);
   check(result.status===404 && result.headers.get('X-Send-Hold-Outcome')==='undone',
         'Undo after reload cancels the original hold.');
   const fetchPage=window.fetch;
   window.fetch=async(url,options)=>{
    const response=await fetchPage(url,options);
    if(new URLSearchParams(options?.body).get('action')==='delete-picture'){
     const next=await response.clone().json();
     sessionStorage.setItem('picture-delete-reload',JSON.stringify({hold:next.hold,undo:false,pressed:pressedAt(next.hold)}));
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
 if(!picture()) throw Error('The linked picture has no thumbnail in the item.');
 const tokens=[],undos=[];
 let currentHold;
 const fetchPage=window.fetch;
 window.fetch=async(url,options)=>{
  if(new URLSearchParams(options?.body).get('action')==='delete-picture'){
   tokens.push(new URLSearchParams(options.body).get('token'));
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
 const restored=new Promise(resolve=>picture().querySelector('[data-delete-picture]')
  .addEventListener('focus',resolve,{once:true}));
 toast().querySelector('button').click();
 check(!picture().hidden,'Undo must restore the picture at the press.');
 await restored;
 check(!picture().hidden && !toast(),'The confirmed Undo keeps the picture and removes the notice.');
 check(undos.length===1 && undos[0]===HOLD_PATH+'/'+currentHold.hold+'/undo','Undo cancels the held request.');
 click();
 await wait(()=>toast());
 check(tokens.length===3 && tokens.every(token=>/^[a-f0-9]{64}$/.test(token)),
       'Each click sends one signed delete to Studio.');
 if(failures.length) throw Error(failures.join(' '));
 sessionStorage.setItem('picture-delete-reload',JSON.stringify({hold:currentHold.hold,undo:true,pressed:pressedAt(currentHold.hold)}));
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
   if(action.startsWith('park') || action==='remove'){
    const toast=()=>window.top.document.querySelector('[data-send-undo] button');
    await until(toast,'The action did not offer Undo.');
    toast().click();
    const shown=row.classList.contains('record-motion-source')
     ? document.querySelector('[data-record-motion-key="'+CSS.escape(row.dataset.key)+'"] .list-row')
     : row;
    check(!row.hidden && shown?.getClientRects().length && state()===original,
     action+' must restore the row and state before the reply.');
   }else await undo();
   await until(()=>!row.hidden && recordIsOpen(row) &&
    form.querySelector('[value="read"]:enabled'),action+' did not restore the open row.');
   check(order()===before,action+' restores the row order.');
   check(state()===original,action+' restores the row state.');
   check(form.elements.words.value==='Keep this draft.',action+' keeps the draft.');
   await until(()=>!document.querySelector('[data-record-motion]'),'The return animation did not finish.');
  }
  check(posts.map(post=>post.get('action')).join(',')==='park,park,read,remove','Each action creates one hold.');
  check(posts[1]?.get('until')==='delivered','Until delivered keeps its parking value.');
  const held=window.fetch;
  let finish;
  window.fetch=(url,options)=>{
   if(String(url).endsWith('/undo')) return Promise.resolve(Response.json({}, {status:409}));
   if(String(url).startsWith('/send-hold/')) return new Promise(resolve=>{finish=resolve;});
   return held(url,options);
  };
  form.querySelector('[value="remove"]').click();
  const toast=()=>window.top.document.querySelector('[data-send-undo]');
  await until(()=>toast()?.querySelector('button'),'Remove did not offer Undo.');
  toast().querySelector('button').click();
  check(!row.hidden,'Undo must restore the row before a refusal.');
  await until(()=>finish,'The page did not read the held result.');
  check(row.hidden && toast()?.textContent==='Too late to undo. Checking the result…',
   'A failed Undo must hide the row again and show the reason.');
  finish(Response.json({reason:'Remove refused.'},{status:400}));
 }catch(error){failures.push(String(error));}
 await realFetch('/results',{method:'POST',body:JSON.stringify(failures)});
})();
</script>"""
        self.assertEqual(self.firefox_probe(markup.replace('</body>', probe+'</body>').encode()), [[]])

    @unittest.skipUnless(shutil.which("firefox"), "Firefox is required for browser checks")
    def test_browser_undo_unpark_restores_the_parked_row(self) -> None:
        item = self.add("Keep the parking time", number=1, item_type=list_records.ItemType.QUESTION)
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
  if(!row.getClientRects().length || row.dataset.replyChip!=='answering') failures.push('Unpark changes the chip at once.');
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
  const linkKept=()=>{
   const place=new URLSearchParams(location.hash.slice(1));
   const saved=history.state?.recordTable;
   return place.get('item')===key && place.get('reveal')==='1' && (!saved || saved.linkedItem===key);
  };
  const button=recordDetails(row).querySelector('[value=unpark]');
  button.click();
  const visible=()=>linked.contains(row) && row.getClientRects().length && recordIsOpen(row) &&
   linkKept() && row.dataset.parked==='false';
  if(!visible()) failures.push('Unpark keeps the linked row in place.');
  await until(()=>window.top.document.querySelector('[data-send-undo] button'),'Undo did not appear.');
  if(!visible()) failures.push('The linked row stays visible during Undo.');
  await undo();
  await until(()=>!button.disabled && !button.hidden && linked.contains(row) && row.getClientRects().length && recordIsOpen(row),
   'Undo did not restore the linked row.');
  if(!linkKept() || row.dataset.parked!==parking)
   failures.push('Undo keeps the link and the original parking time.');
  if(posts.length!==1 || posts[0].get('action')!=='unpark') failures.push('Unpark creates one hold.');
 }catch(error){failures.push(String(error));}
 await realFetch('/results',{method:'POST',body:JSON.stringify(failures)});
})();
</script>"""
        self.assertEqual(self.firefox_probe(markup.replace('</body>', probe+'</body>').encode()), [[]])

    def test_browser_reload_restores_pending_park_and_go_words(self) -> None:
        parked = self.add("Park the item", number=1)
        asked = self.add("Approve the check", number=2)
        for what in ("Run the first check.", "Run the second check."):
            _ = the_list.add_ask(MORTY.id, asked.id, kind=list_records.AskKind.APPROVAL, target=OWNER.id, what=what,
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
 for(let tries=0;tries<1200;tries++){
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
 await until(()=>[...frame.contentDocument.querySelectorAll('[role=status],[role=alert]')]
  .some(status=>status.textContent.includes('The sender has not confirmed delivery.')),'Wait for the delivery status.');
 await until(()=>{openIfClosed(number);return retries(number).length===count;},'Show the pending retries.');
}
const deliveryNotice=()=>[...frame.contentDocument.querySelectorAll('[role=status],[role=alert]')]
 .some(status=>status.textContent.includes('The sender has not confirmed delivery.'));
async function reloadAndRetry(number,expected,go=false){
 const previous=frame.contentDocument;
 await navigate(()=>frame.contentWindow.location.reload());
 if(frame.contentDocument===previous) throw new Error('The browser did not reload.');
 openIfClosed(number);
 // A Go shows its words from the browser at once. The server then adds the What text, the recipient, and the button.
 await until(()=>retries(number).length===expected.length &&
  retries(number).every(row=>row.querySelector('[data-words-retry-recipients]')),'Restore the pending retries.');
 // A Go keeps its delivery notice through a reload. The retry list alone shows the words of a Park.
 if(deliveryNotice()!==go) throw new Error(go ? 'The reload removed the Go delivery notice.' : 'The reload showed a delivery error.');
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
 await until(()=>!deliveryNotice(),'Clear the delivery notice after each confirmed retry.');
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
                          ['Proceed.','sdlc','Retry Go delivery','What: Run the first check.']],true);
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

        attempts: dict[tuple[staff.StaffId, str], int] = {}

        def send(recipient: staff.StaffId, _sender: str, message: str, *, key: str,
                 **_options: str) -> change_page.DeliveryOutcome:
            delivery = recipient, key
            attempts[delivery] = attempts.get(delivery, 0) + 1
            pending = ("Words for second Park." in message or "Words for first Park." in message or recipient == OWNER.id)
            if pending and attempts[delivery] == 1:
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
        self.assertEqual([call.args[0] for call in second_park], [DWIGHT.id] * 2)
        self.assertEqual(first_park[0], first_park[1])
        self.assertEqual(second_park, [second_park[0]] * 2)
        self.assertNotEqual(first_park[0].kwargs["key"], second_park[0].kwargs["key"])
        for sends in (first_go, second_go):
            self.assertEqual([call.args[0] for call in sends], [OWNER.id, MORTY.id, OWNER.id])
            self.assertEqual(sends[0], sends[-1])
            self.assertIn("Nate's words:\nProceed.", cast(str, sends[-1].args[2]))
        self.assertNotEqual(first_go[0].kwargs["key"], second_go[0].kwargs["key"])
        self.assertEqual(sender.call_args_list[-2:], [second_go[-1], first_go[-1]])
        self.assertEqual(len(sender.call_args_list), 11)
        park_log = list_records.load(MORTY.id, parked.id).log
        go_log = list_records.load(MORTY.id, asked.id).log
        self.assertEqual(sum(isinstance(change.what, list_records.FieldChange) and change.what.action == "Parked"
                             for change in park_log), 2)
        self.assertEqual(sum(isinstance(change.what, list_records.GoGiven) for change in go_log), 2)

    @unittest.skipUnless(shutil.which("firefox"), "Firefox is required for browser checks")
    def test_browser_keeps_priority_words_when_both_responses_are_lost(self) -> None:
        self.check_priority_words_in_browser("lost")

    @unittest.skipUnless(shutil.which("firefox"), "Firefox is required for browser checks")
    def test_browser_priority_button_starts_a_new_write_after_failed_words(self) -> None:
        self.check_priority_words_in_browser("new")

    @unittest.skipUnless(shutil.which("firefox"), "Firefox is required for browser checks")
    def test_browser_repeats_a_priority_save_while_the_first_write_waits(self) -> None:
        self.check_priority_words_in_browser("early")

    @unittest.skipUnless(shutil.which("firefox"), "Firefox is required for browser checks")
    def test_browser_recovers_priority_words_after_the_list_sync_fails(self) -> None:
        self.check_priority_words_in_browser("sync")

    @unittest.skipUnless(shutil.which("firefox"), "Firefox is required for browser checks")
    def test_browser_priority_applies_once_when_the_first_post_arrives_late(self) -> None:
        self.check_priority_words_in_browser("in-transit")

    @unittest.skipUnless(shutil.which("firefox"), "Firefox is required for browser checks")
    def test_browser_restores_an_unresolved_priority_request_after_reload(self) -> None:
        self.check_priority_words_in_browser("reload")

    @unittest.skipUnless(shutil.which("firefox"), "Firefox is required for browser checks")
    def test_browser_saves_the_priority_after_the_first_write_fails(self) -> None:
        self.check_priority_words_in_browser("write-failure")

    @unittest.skipUnless(shutil.which("firefox"), "Firefox is required for browser checks")
    def test_browser_requires_priority_save_proof(self) -> None:
        self.check_priority_words_in_browser("invalid-response")

    @unittest.skipUnless(shutil.which("firefox"), "Firefox is required for browser checks")
    def test_browser_retry_settles_priority_after_preparation_fails(self) -> None:
        self.check_priority_words_in_browser("prepare-failure")

    @unittest.skipUnless(shutil.which("firefox"), "Firefox is required for browser checks")
    def test_browser_finishes_the_priority_after_the_words_save_stops(self) -> None:
        self.check_priority_words_in_browser("interrupted")

    @unittest.skipUnless(shutil.which("firefox"), "Firefox is required for browser checks")
    def test_browser_priority_post_respects_an_earlier_retry_refusal(self) -> None:
        self.check_priority_words_in_browser("retry-first")


if __name__ == '__main__':
    _ = unittest.main()
