"""Test List Studio updates in Firefox."""
from __future__ import annotations
import base64
import json
import os
import re
import shutil
import tempfile
import unittest
from datetime import timedelta
from pathlib import Path
from unittest.mock import patch
from urllib.parse import urlencode
from scripts.production import list_destination, list_exchange, list_records, list_settings
from scripts.review_links.test_page_question import question_outcome
from scripts.production import repeat_rule, staff, the_list
from scripts.review_links import list_page
from scripts.review_links import change_page, image_store, images
from scripts.review_links import pasted_image, review_page, review_submissions, sequence_unlinks
from scripts.review_links.list_page_test_support import (
    ListPageFixture, MORTY, OWNER, NOW, complete_studio_detail, load_tests as load_tests,
)


class ListPageFirefoxTests(ListPageFixture):
    @unittest.skipUnless(shutil.which("firefox"), "Firefox is required for browser checks")
    def test_a_question_from_a_picture_shows_its_pasted_picture_and_not_the_path(self) -> None:
        from scripts.review_links.test_review_submissions import PNG
        saved = review_submissions.pasted_image_folder() / ("ab12" * 5 + ".png")
        saved.parent.mkdir(parents=True)
        _ = saved.write_bytes(base64.b64decode(PNG))
        item = self.add("Shade the changed part", number=2207)
        key = "image/be91af11ca6a"
        asked = list_exchange.Exchange(
            list_exchange.Source.PICTURE, key, "Q1", list_exchange.Direction.ANSWER_TO_NATE,
            f"Image: {saved}\n\nThis whole area is shaded.\n\nWhy is that?", NOW, list_exchange.Nate.USER, OWNER.id,
            list_exchange.ExchangeAnswer("The shade marks the changed part.", NOW, list_exchange.AnswerRead.UNREAD))
        with the_list.lock_exchange_source(key) as locked:
            _ = the_list.file_exchanges(locked, (asked,), asked.question, owner=OWNER.id, members=staff.snapshot(),
                                        linked=list_destination.ListDestination(MORTY.id, item.number))
        # The browser sends the picture of a box without words after the marker.
        question = the_list.save_message(MORTY.id, item.id, sender=list_exchange.Nate.USER, words="Image:", request="picture",
                                         action=list_exchange.ConversationAction.ASK, recipient=OWNER.id)
        assert question is not None
        label = the_list.question_picture_label(item.id, question.message.local_question)
        _ = the_list.save_feedback(MORTY.id, item.id, list_records.PageFeedback(
            "picture-1", f"{label}\nPicture 1 (shot.png) {saved}", action="action-words", recipient=OWNER.id))
        # The server adds the shared picture style to each console page that it sends.
        render = list_page.render

        def served(root: Path, *, include_counts: bool, held_unlinks: sequence_unlinks.HeldSequenceUnlinks | None) -> bytes:
            return pasted_image.with_assets(render(root, include_counts=include_counts, held_unlinks=held_unlinks))

        _ = self.enterContext(patch.object(list_page, "render", side_effect=served))
        self.check_list_browser_actions(r"""
 const question=[...recordDetails(row()).querySelectorAll('.page-question')]
  .find(box=>box.innerText.includes('This whole area is shaded.'));
 const text=question.innerText;
 check(text.includes('Why is that?'),'The question keeps its words.');
 for(const box of [question,recordDetails(row()).querySelector('.page-question[data-question]')]){
  check(!box.innerText.includes('Image:') && !box.innerText.includes('/pasted/'),'The question must not show the path of its picture.');
  const picture=box.querySelector('a[data-image-zoom] img');
  check(picture?.checkVisibility() && picture.getBoundingClientRect().height===58,'The question must show its picture.');
  if(picture){
   picture.loading='eager';
   await picture.decode();
   check(picture.naturalWidth===16,'The page must load the saved picture.');
  }
 }
""", open_number=2207)

    @unittest.skipUnless(shutil.which("firefox"), "Firefox is required for browser checks")
    def test_after_line_clears_on_unlink_and_start(self) -> None:
        list_settings.write_model(list_records.folder(MORTY.id), list_settings.Model.NEW)
        _ = self.enterContext(patch.object(change_page, "send_to_staff", return_value=change_page.DeliveryConfirmed()))
        for number, target in ((2, 1), (4, 3)):
            before = self.add(f"Prepare the notes {target}", number=target, item_type=list_records.ItemType.BUG)
            item = self.add(f"Check the notes {number}", number=number, item_type=list_records.ItemType.BUG)
            _ = the_list.wait_after(MORTY.id, item.id, (before.number,), "", source="runner")
        self.check_list_browser_actions(r"""
 const line=item=>item.querySelector('.list-row [data-list-readiness]:not([hidden])')?.textContent;
 check(row().dataset.state==='Queued' && line(row())==='After item 1','The queued row shows its wait.');
 recordDetails(row()).querySelector('[data-sequence] [data-unlink-item="1"]').click();
 await wait(()=>line(row())==='Ready' && !document.querySelector('[data-send-undo]'));
 check(row().dataset.state==='Queued','Removing the last link keeps the item queued.');
 const other=()=>document.querySelector('[data-list-item][data-number="4"]');
 other().querySelector('.list-toggle').click();
 const start=()=>recordDetails(other()).querySelector('[value="work-on-now"]');
 await wait(start);
 check(line(other())==='After item 3','The other item still waits.');
 start().click();
 await wait(()=>other().dataset.state==='Working');
 check(!line(other()),'Work on now hides the line even when the link stays.');
""", open_number=2, undo_seconds=1, remove_undo_seconds=1)
        unlinked = list_records.load(MORTY.id, "L2")
        self.assertEqual((unlinked.state, the_list.after_numbers(unlinked)), (list_records.ItemState.QUEUED, ()))
        started = list_records.load(MORTY.id, "L4")
        self.assertEqual((started.state, the_list.after_numbers(started)), (list_records.ItemState.WORKING, (3,)))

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
 const visible=()=>step().querySelectorAll('[data-sequence-number]:not([hidden])').length;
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
  if(new URLSearchParams(options?.body).get('action')==='sequence-unlink') posts.push(options);
  if(String(path).startsWith('/send-hold/') && String(path).endsWith('/send')) earlyReleases.push(path);
  return request(path,options);
 };
 check(heading()==='STEP 2' && visible()===2,'Step 2 starts with two items.');
 button().click();
 check(card().hidden && heading()==='STEP 2' && visible()===1,'Unlink hides one card at once.');
 check(getComputedStyle(step().querySelector('[aria-current]')).borderLeftWidth==='3px','The current card keeps its edge.');
 await wait(notice);
 check(notice().textContent==='Unlinked #667. 5 seconds left.Undo' && notice().getAnimations()[0].effect.getTiming().duration===5000 &&
  notice().parentElement.hasAttribute('data-send-undo-stack'),'Undo uses the shared five-second notice.');
 check(posts.length===1 && new Headers(posts[0].headers).get('X-Undo-Hold')==='1','The page sends the hold at once.');
 check((await detail(325)).querySelector('[data-sequence-number="667"]').hidden,
  'Another member shows the held unlink.');
 check((await detail(725)).querySelector('[data-sequence-number="667"]').hidden,
  'A fresh read of the source shows the held unlink.');
 notice().querySelector('button').click();
 await wait(()=>!card().hidden && !notice());
 check(heading()==='STEP 2' && visible()===2 && posts.length===1 &&
  !(await detail(325)).querySelector('[data-sequence-number="667"]').hidden,
  'Undo cancels the hold and restores the box on both pages.');
 button().click();
 await wait(notice);
 window.dispatchEvent(new Event('pagehide'));
 check(earlyReleases.length===0 && (await detail(725)).querySelector('[data-sequence-number="667"]').hidden,
  'Closing the page leaves the timed server hold in place.');
 await wait(()=>!button() && !notice());
 check(posts.length===2 && JSON.parse(new URLSearchParams(posts[1].body).get('words'))[0]===667 && heading()==='STEP 2',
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
        self.assertEqual(the_list.after_numbers(list_records.load(MORTY.id, closed.id)), ())
        saved = list_records.load(MORTY.id, source.id)
        self.assertEqual(the_list.after_numbers(saved), ())
        self.assertNotIn(list_records.ItemMark.BLOCKED, saved.marks)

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
        with patch.object(the_list, "save_sequence_unlink", side_effect=list_records.ListError(reason)):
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
        start = list_records.ScheduledRun(NOW + timedelta(days=1), "Check the figures.")
        series = list_records.ScheduledSeries(start, repeat_rule.parse("FREQ=DAILY;COUNT=1"), list_records.series_run_limit())
        item = the_list.add(MORTY.id, "Check the figures", owner=OWNER.id, source="nate",
                            changes={"state": list_records.ItemState.SCHEDULED, "schedule": series})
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
  if(confirmsSave(url)) return Promise.resolve(Response.json({}));
  if(options?.method==='POST'){
   posts++;
   post=new URLSearchParams(options.body);
   return new Promise(resolve=>{
    finishPost=()=>resolve(lostReply ? saveResultMissing() :
     Response.json({state:'saved',delivery_pending:false,detail_unavailable:true}));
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
  const scope=document.querySelector('.schedule-dialog[open]');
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
    def test_browser_studio_does_not_retry_an_unproved_clear(self) -> None:
        self.check_stale_clear_form("unproved")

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
        self.assertIn('data-agent-question="true"', before, "The fixture must start with an open question.")
        self.assertNotIn('data-agent-question="true"', after, "The answer must close the question before the refresh.")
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


if __name__ == '__main__':
    _ = unittest.main()
