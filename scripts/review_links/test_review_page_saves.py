"""Test review page saves."""
from __future__ import annotations
from scripts.production import (
    list_destination, list_exchange, change_review, investigation, staff, the_list, update_registration,
)
from scripts.lint.memory_test_support import write_config_fixture
from scripts.production.change_review_test_support import pictured_changes
import shutil
import json
import os
import unittest
from datetime import datetime, timedelta
from typing import Literal, cast
from urllib.parse import parse_qs
from scripts.lib.user_zone import user_zone
from dataclasses import replace
from unittest.mock import patch
from scripts.production.investigation import InvestigationKind
from scripts.production.staff_test_support import fixture_member
from scripts.review_links import console, page_frame, review_items, review_page, list_page, send_hold, new_item_dialog
from scripts.review_links.browser_test_support import UNDO_ACTION_SCRIPT, assert_status_states, firefox_probe_results
from scripts.review_links.test_record_table import save_notice_failures
from scripts.review_links.review_links_test_support import (
    NEXT_FRAME_SCRIPT, WAIT_FOR_BROWSER_STATE, patch_snapshot_records, browser_markup, old_review_report_rows,
    old_review_markup, browser_pages, ReviewPageFixture,
)


class ReviewPageTests(ReviewPageFixture):
    maxDiff: int | None

    def test_old_form_keeps_the_displayed_button(self) -> None:
        response = self.file_response(self.ready_submission_recipient().id)
        answer = self.change_with_unread_answer()
        for key, outcome, label in ((response, "read", "Got it"), (answer, "read", "Mark read"),
                                    ("page-owner/C2", "not works", "Does not work")):
            with self.subTest(key=key):
                fields = parse_qs(self.body(key, outcome), keep_blank_values=True)
                self.assertEqual(review_page.submitted_button(fields), label)
                fields["button"] = ["Keep it"]
                self.assertEqual(review_page.submitted_button(fields), "Keep it")

    @unittest.skipUnless(shutil.which("firefox"), "Firefox is required for browser checks")
    def test_lost_review_reply_shows_the_item_from_the_receipt(self) -> None:
        _ = self.file_response(self.ready_submission_recipient().id)
        probe = '<script>' + UNDO_ACTION_SCRIPT + r"""
(async()=>{
 const {realFetch,until}=fixtureUndo(),holdFetch=window.fetch,failures=[];
 const studio_url='/console/studio.html#item=keeper%2FL52&reveal=1';
 window.fetch=(url,options)=>{
  if(url===reviewSaveFailurePath) return Promise.resolve(Response.json({outcome:'saved',words_saved:true,studio_url}));
  if(options?.method!=='POST' && String(url).endsWith('/'+'a'.repeat(24))) return Promise.resolve(Response.json({},{headers:{'X-Send-Hold-Outcome':'result'}}));
  return holdFetch(url,options);
 };
 try{
  const row=document.querySelector('[data-list-item][data-type="response"]');
  row.querySelector('.list-toggle').click();
  const form=await readyReviewCard(row);
  form.elements.feedback.value='Keep the wide layout.';
  form.elements.feedback.dispatchEvent(new Event('input',{bubbles:true}));
  form.requestSubmit(form.querySelector('[value="read"]'));
  const toast=()=>top.document.querySelector('[data-send-undo]');
  await until(()=>toast()?.getAnimations().length,'Undo did not start.');
  const duration=toast().getAnimations()[0].effect.getTiming().duration;
  toast().getAnimations()[0].finish();
  const link=()=>top.document.querySelector('[data-report-receipt] a');
  await until(link,'The receipt has no item link.');
  const receipt=link().closest('[data-report-receipt]');
  if(receipt.getAnimations()[0].effect.getTiming().duration!==duration) failures.push('Wrong receipt duration.');
  if(link().textContent!=='52' || link().parentElement.textContent!=='Saved on List item 52.'
     || new URL(link().href).searchParams.get('at.studio')!==studio_url)
   failures.push(link().outerHTML);
 }catch(error){failures.push(String(error));}
 await realFetch('/results',{method:'POST',body:JSON.stringify(failures)});
})();
</script>"""
        page = browser_markup(self.root).replace('</body>', probe+'</body>')
        self.assertEqual(firefox_probe_results(page.encode()), [[]])

    @unittest.skipUnless(shutil.which('firefox'), 'Firefox is required for browser checks')
    def test_new_items_keep_every_review_filter(self) -> None:
        kinds: tuple[new_item_dialog.SubmissionKind | Literal['enhancement'], ...] = (
            *new_item_dialog.SubmissionKind, 'enhancement')
        for kind in kinds:
            with self.subTest(kind=kind):
                self.assertEqual(self.firefox_probe_results(self.new_item_filter_page(kind)), [[]])

    @unittest.skipUnless(shutil.which('firefox'), 'Firefox is required for browser checks')
    def test_review_only_question_fades_during_undo(self) -> None:
        page = self.new_item_filter_page(new_item_dialog.SubmissionKind.QUESTION, hold_review_only=True)
        self.assertEqual(firefox_probe_results(page), [[]])

    @unittest.skipUnless(shutil.which('firefox'), 'Firefox is required for browser checks')
    def test_new_item_opens_when_it_matches_every_review_filter(self) -> None:
        page = self.new_item_filter_page(new_item_dialog.SubmissionKind.QUESTION, matches_filters=True)
        self.assertEqual(self.firefox_probe_results(page), [[]])

    @unittest.skipUnless(shutil.which('firefox'), 'Firefox is required for browser checks')
    def test_new_item_hidden_notice_clears_when_search_shows_the_item(self) -> None:
        page = self.new_item_filter_page(new_item_dialog.SubmissionKind.QUESTION, clears_hidden_notice=True)
        self.assertEqual(self.firefox_probe_results(page), [[]])

    def test_the_reader_counts_only_for_you_across_all_five_stores(self) -> None:
        _ = self.legacy_investigation()
        _ = self.investigation(False)
        proposals = self.fixture.temporary / 'issues'
        proposals.mkdir()
        _ = (proposals / 'proposal.md').write_text('---\nstatus: open\ntags: [proposal]\nstage: backlog\n'
            +f'proposed_by: {self.fixture.unit.id}\nproposal_id: P1\ndate_created: 2026-11-01\n---\n# Smaller checks\n')
        ledger = self.fixture.temporary / 'efficiency.md'
        _ = ledger.write_text('- 2026-11-01 tests: Faster checks — proposed\n'
            +'- 2026-11-02 tests: A deferred change — deferred\n')
        doc = self.fixture.production
        _ = doc.write_text(doc.read_text()+f'- **Proposals:** {proposals}\n- **Efficiency ledger:** {ledger}\n')
        _ = self.question()
        identities = update_registration.QuestionStaff.for_record(staff.snapshot())
        owner = next(row for row in identities.record.rows if row.name == 'page-owner')
        reminder = update_registration.outstanding_file(owner.id, identities=identities)
        reminder.parent.mkdir(parents=True, exist_ok=True)
        _ = reminder.write_text(json.dumps([{'since':'2026-11-01T12:00', 'text':'Remind the owner to check the gate'}]))
        items = review_items.read(self.root)
        self.assertFalse(any(item.title == 'Remind the owner to check the gate' for item in items), 'F011: reminders are not user questions')
        count, _ = review_items.question_counts(owner, user_zone(), identities, None)
        self.assertEqual(count, 1, 'F011: count the question without counting the reminder')
        self.assertEqual({item.type.value for item in items},
                         {'question', 'change', 'investigation', 'proposal', 'efficiency'})
        self.assertEqual(review_items.efficiency(doc),1)
        deferred = next(item for item in items if 'deferred change' in item.title)
        self.assertEqual(deferred.state,review_items.ReviewState.WAITING)
        self.assertEqual(review_items.proposals(doc),1)
        self.assertEqual(review_items.ready_investigations(self.fixture.unit.id),1)
        news = review_page.waiting_items(console.NewsRequest(self.root))
        with self.subTest(finding='F017'):
            self.assertFalse(any(key.startswith(('investigation/', 'proposal/', 'efficiency/')) for key in news))
        for fields in ('unit: implementer', 'stage: active', 'style_answer: declined'):
            with self.subTest(finding='F016', fields=fields):
                _ = (proposals / 'approved.md').write_text('---\nstatus: open\ntags: [proposal]\n'
                    +f'proposed_by: {self.fixture.unit.id}\nproposal_id: P2\ndate_created: 2026-11-01\n{fields}\n---\n')
                approved = next(item for item in review_items.read(self.root) if item.id == 'page-owner/P2')
                self.assertEqual(approved.state, review_items.ReviewState.DONE, 'F016: approval finishes the Review item')
                self.assertEqual(review_items.proposals(doc), 1)
                self.assertEqual(len(review_items.next_queue('proposal', doc, False, staff.snapshot())[1]), 1)

    @unittest.skipUnless(shutil.which('firefox'), 'Firefox is required for browser checks')
    def test_browser_title_fallback_checks_rendered_text_and_proposal_loads(self) -> None:
        self.use_legacy_change_index()
        key = self.question()
        question = next(item for item in review_items.read(self.root) if item.key == key)
        _ = self.investigation()
        _ = self.decisions()
        records = review_items.read(self.root)
        assert isinstance(question.source, review_items.QuestionSource)
        question_source = question.source

        def question_case(name: str, title: str, ask: str, context: str = '') -> review_items.ReviewItem:
            fields = question_source.record.item.copy()
            fields['text'] = title
            fields['parts'] = update_registration.QuestionParts(
                ask=ask, context=context, items=[], choices=[], recommend='')
            source = replace(question_source, record=replace(question_source.record, item=fields))
            return replace(question, key='question/'+name, title=title, source=source,
                           log=(replace(question.log[0], words=title),))

        equal = question_case('equal', 'W'*100, 'W'*100)
        code = question_case('code', 'rust', 'Read the code.')
        assert isinstance(code.source, review_items.QuestionSource)
        assert 'parts' in code.source.record.item
        code.source.record.item['parts']['items'] = ['```rust\nlet x = 1;\n```']
        formatted = question_case('formatted', 'Use wide layout', 'Use **wide** layout')
        investigation_item = next(item for item in records if isinstance(item.source, review_items.InvestigationSource))
        assert isinstance(investigation_item.source, review_items.InvestigationSource)
        investigation_source = investigation_item.source
        same_title = 'Why did the gate stop?'
        same = replace(investigation_item, key='investigation/equal', title=same_title,
                       source=replace(investigation_source, record=replace(investigation_source.record, question=same_title)))
        distinct = replace(investigation_item, key='investigation/distinct', title='Gate report')
        paragraphs = replace(investigation_item, key='investigation/paragraphs',
                             title='Which check failed? Which repair works?',
                             source=replace(investigation_source, record=replace(
                                 investigation_source.record, question='Which check failed?\n\nWhich repair works?')))
        spaced = replace(investigation_item, key='investigation/spaced', title='Run a b',
                         source=replace(investigation_source, record=replace(
                             investigation_source.record, question='Run ab')))
        change = next(item for item in records if isinstance(item.source, review_items.ChangeSource))
        assert isinstance(change.source, review_items.ChangeSource)
        image_title = 'Check the blue marker'
        image = replace(change, key='change/image', title=image_title,
                        source=replace(change.source, row={**change.source.row, 'Change': image_title, 'Image': 'fixture-image'}))
        proposal = next(item for item in records if isinstance(item.source, review_items.ProposalSource))
        proposals = [replace(proposal, key='proposal/'+name, title=title)
                     for name, title in (('with-title', 'P1'), ('without-title', 'Other proposal'),
                                         ('empty', 'Empty proposal'), ('failure', 'Failed proposal'))]
        cases = [equal, code, formatted, same, distinct, paragraphs, spaced, image, *proposals]
        with (patch_snapshot_records(cases),
              patch.object(change_review, 'image_path', return_value='/fixture-image.svg'),
              old_review_report_rows()):
            snapshot = review_page.build_snapshot(self.root)
            cards = {key:snapshot.body(key).decode() for key in snapshot.records}
        source = snapshot.render().decode()
        self.assertTrue(all('<section data-title-fallback hidden>' in card for card in cards.values()))
        setup = r'''<script>
const nativeFetch=fetch,nativeTimeout=setTimeout,cards=CARDS;
window.setInterval=()=>0;window.clearInterval=()=>{};
window.bodyRequests=[];window.pendingBodies=new Map();
const version=()=>document.querySelector('[data-review]').dataset.version;
const response=text=>({ok:true,headers:new Headers({'X-Review-Version':version()}),text:async()=>text});
window.fetch=async(url)=>{
 const key=new URL(url,location.href).searchParams.get('body');
 if(!key) return {ok:true,json:async()=>({version:version()})};
 window.bodyRequests.push(key);
 if(!key.startsWith('proposal/')) return response(cards[key]);
 return new Promise(resolve=>window.pendingBodies.set(key,body=>{
  if(body===null){resolve(new Response('',{status:503}));return;}
  const panel=document.createElement('div');panel.innerHTML=cards[key];
  panel.querySelector('[data-proposal-body]').innerHTML=body;
  resolve(response(panel.innerHTML));
 }));
};
</script>'''.replace('CARDS', json.dumps(cards).replace('</', '<\\/'))
        probe = r'''<script>
(async()=>{
 const failures=[],check=(ok,label)=>{if(!ok) failures.push(label);};
 const flush=()=>new Promise(resolve=>nativeTimeout(resolve,80));
 const row=key=>[...document.querySelectorAll('[data-list-item]')].find(row=>row.dataset.key===key);
 const panel=key=>recordDetails(row(key)).querySelector('.review-panel');
 const fallback=key=>panel(key).querySelector('[data-title-fallback]');
 const open=key=>{const button=row(key).querySelector('.list-toggle');if(button.getAttribute('aria-expanded')!=='true') button.click();};
 const visibleText=key=>{
  const copy=panel(key).cloneNode(true);
  copy.querySelectorAll('[hidden],.list-log,form,.review-source').forEach(node=>node.remove());
  return copy.textContent.replace(/\s+/g,' ').trim();
 };
 const refresh=async()=>{
  dispatchEvent(new MessageEvent('message',{source:parent,origin:location.origin,data:'console-shown'}));
  await flush();await flush();await flush();
 };
 try{
  await flush();
  for(const [key,hidden,title] of [
   ['question/equal',true,'W'.repeat(100)],['question/code',false,'rust'],
   ['question/formatted',true,'Use wide layout'],
   ['investigation/equal',true,'Why did the gate stop?'],['investigation/distinct',false,'Gate report'],
   ['change/image',false,'Check the blue marker']]){
   open(key);await flush();
   check(fallback(key).hidden===hidden,key+': fallback follows rendered text');
   check(visibleText(key).split(title).length-1===1,key+': one visible title');
  }
  check(panel('question/code').querySelector('code').textContent.includes('let x = 1;'),'the code block renders');
  check(row('question/equal').querySelector('.review-title').textContent==='W'.repeat(100),'the title limit preserves a full title');
  check(panel('question/formatted').querySelector('strong').textContent==='wide','the ask formatting renders');
  check(panel('change/image').querySelector('img').alt.includes('Check the blue marker'),'the image alt contains the title');
  open('investigation/paragraphs');await flush();
  const paragraphs=[...panel('investigation/paragraphs').querySelectorAll('[data-review-body] p')];
  check(paragraphs.some(p=>p.textContent==='Which check failed?'),'the first question paragraph renders');
  check(paragraphs.some(p=>p.textContent==='Which repair works?'),'the second question paragraph renders');
  check(fallback('investigation/paragraphs').hidden,'paragraph boundaries preserve the title');
  open('investigation/spaced');await flush();
  check([...panel('investigation/spaced').querySelectorAll('[data-review-body] p')]
   .some(p=>p.textContent==='Run ab'),'the body keeps the joined word');
  check(!fallback('investigation/spaced').hidden,'different word spacing keeps the fallback visible');
  const outcomes=[
   ['proposal/with-title','<h2>P1</h2><p>Use fewer checks.</p>',true],
   ['proposal/without-title','<p>Use fewer checks.</p>',false],
   ['proposal/empty','',false],['proposal/failure',null,false]];
  for(const [key,body,hidden] of outcomes){
   open(key);
   check(recordDetails(row(key)).textContent.includes('Loading the item'),key+': loading text');
   check(row(key).querySelector('.review-title').textContent.length>0,key+': the title remains visible while loading');
   const resolve=window.pendingBodies.get(key);
   check(typeof resolve==='function',key+': a body request starts');
   resolve(body);
   await flush();await flush();
   if(body===null) check(document.querySelector('[data-record-error]:not([hidden])')?.textContent.includes('503'),
    key+': the error appears outside the body');
   else{
    check(fallback(key).hidden===hidden,key+': fallback follows the loaded body');
    check(visibleText(key).split(row(key).querySelector('.review-title').textContent).length-1===1,key+': one title after loading');
   }
  }
  for(const [key,body,hidden] of outcomes){
   open('question/equal');
   const count=()=>window.bodyRequests.filter(requested=>requested===key).length;
   const before=count();
   await refresh();open(key);await flush();
   if(body===null){
    check(count()===before+1,key+': refresh retries the failed load');
    check(row(key).querySelector('.review-title').textContent.length>0,key+': the title shows during the retry');
    window.pendingBodies.get(key)(null);await flush();
   }else{
    check(count()===before,key+': refresh uses the cached body');
    check(panel(key).querySelector('[data-proposal-body]').innerHTML===body,key+': cache replaces the loading text');
   }
   if(body!==null) check(fallback(key).hidden===hidden,key+': fallback follows the refreshed body');
  }
 }catch(error){failures.push(String(error));}
 await nativeFetch('/results',{method:'POST',body:JSON.stringify(failures)});
})();</script>'''
        body = source.replace('<head>', '<head>'+setup, 1).replace('</body>', probe+'</body>').encode()
        image = b'<svg xmlns="http://www.w3.org/2000/svg"/>'
        self.assertEqual(self.firefox_probe_results(body, width=390, image=image), [[]])

    @unittest.skipUnless(shutil.which('firefox'), 'Firefox is required for browser checks')
    def test_browser_clears_the_review_save_notice(self) -> None:
        self.use_legacy_change_index()
        fixture = self.fixture
        _ = change_review.append_rows(fixture.review_list, pictured_changes([
            change_review.Visible(f'Change {number}', 'Read the diff', 'Check the result')
            for number in range(4, 9)
        ]), datetime.now(user_zone()).date(), '', fixture.production, record=staff.snapshot())
        self.assertEqual(save_notice_failures(browser_markup(self.root).encode(), 'works'), [[]])

    @unittest.skipUnless(shutil.which('firefox'), 'Firefox is required for browser checks')
    def test_browser_card_actions_fade_and_slide(self) -> None:
        self.use_legacy_change_index()
        source = browser_markup(self.root)
        setup = r"""<script>
const realFetch=fetch,posts=[];
window.setInterval=()=>0;
window.fetch=(url,options)=>options?.method==='POST'
 ? (posts.push(new URLSearchParams(options.body).get('outcome')),new Promise(()=>{}))
 : realFetch(url,options);
if(REDUCED) window.matchMedia=()=>({matches:true});
</script>"""
        probe = r"""<script>
(async()=>{
 const failures=[],check=(ok,label)=>{if(!ok) failures.push(label);};
 const top=row=>row.getBoundingClientRect().top;
 try{
  frameElement.style.width='1280px';frameElement.style.height='820px';
  const [row,next]=document.querySelectorAll('[data-list-item][data-type="change"]');
  row.querySelector('.list-toggle').click();
  const form=await readyReviewCard(row);
  const first=top(row),start=top(next);
  const action=ACTION;
  form.elements.feedback.value='Review these words.';
  form.elements.feedback.dispatchEvent(new Event('input',{bubbles:true}));
  if(action==='later'){
   form.querySelector('[data-later-toggle]').click();
   form.querySelector('[data-later-preset="soon"]').click();
  }else form.requestSubmit(form.querySelector('button[value="'+action+'"]'));
  check(posts[0]===action && !row.isConnected,'The action posts and removes the record.');
  const motion=()=>document.querySelector('[data-record-motion]');
  if(REDUCED){
   check(!motion() && Math.abs(top(next)-first)<2,'Reduced motion moves the next card at once.');
  }else{
   const clip=motion()?.querySelector('.record-motion-clip'),exit=clip?.getAnimations()[0];
   if(!exit) throw new Error('The shared exit animation is missing.');
   check(motion().querySelector('[data-detail]:not([hidden])'),'The expanded row fades with its summary.');
   check(exit.effect.getTiming().duration===Number(document.querySelector('[data-review]').dataset.cardFadeOutMs),
    'The card uses the configured fade time.');
   exit.pause();exit.currentTime=0;
   const initialOpacity=Number(getComputedStyle(clip).opacity);
   check(Math.abs(top(next)-start)<2,'The next card starts in its original position.');
   exit.currentTime=exit.effect.getTiming().duration/2;
   const opacity=Number(getComputedStyle(clip).opacity);
   check(opacity>0 && opacity<initialOpacity,'The motion copy fades before it disappears.');
   check(top(next)<start && top(next)>first,'The next card moves up during the fade.');
   const submitter=form.querySelector('button[value="'+action+'"]');
   form.dispatchEvent(new SubmitEvent('submit',{cancelable:true,submitter}));
   check(posts.length===1,'A second submit during the fade sends no POST.');
   exit.finish();await exit.finished;
   check(!motion() && Math.abs(top(next)-first)<2,'The next card fills the gap when the copy leaves.');
  }
 }catch(error){failures.push(String(error));}
 await realFetch('/results',{method:'POST',body:JSON.stringify(failures)});
})();</script>"""
        cases = [(action, False) for action in ('works', 'not works', 'validate', 'question', 'feedback', 'later')]
        for action, reduced in [*cases, ('later', True)]:
            with self.subTest(action=action, reduced_motion=reduced):
                markup = source.replace('<head>', '<head>'+setup, 1).replace('</body>', probe+'</body>')
                markup = markup.replace('REDUCED', json.dumps(reduced)).replace('ACTION', json.dumps(action))
                self.assertEqual(self.firefox_probe_results(markup.encode()), [[]])

    @unittest.skipUnless(shutil.which('firefox'), 'Firefox is required for browser checks')
    def test_browser_departing_card_keeps_its_place_in_the_scrolled_window(self) -> None:
        self.use_legacy_change_index()
        change = next(item for item in review_items.read(self.root) if item.type == review_items.ReviewType.CHANGE)
        records = [replace(change, key=f'change-{number}', id=f'C{number}') for number in range(1, 181)]
        with patch_snapshot_records(records):
            source = browser_markup(self.root)
        self.check_card_motion(source, r"""
 document.querySelector('[data-sort="0"]').click();
 scrollTo(0,4800);
 // The list draws its window on a later frame. Under load, nextFrame can end at its time limit before that frame.
 const inView=()=>rows().find(node=>top(node)>120 && top(node)<420);
 for(let frame=0;frame<120 && !inView();frame++) await nextFrame(1);
 const row=inView();
 if(!row) throw new Error('A card must be in the viewport.');
 const panel=motionKey(row),next=row.nextElementSibling;
 const before=top(row);
 row.querySelector('.list-toggle').click();
 const form=await readyReviewCard(row);
 await nextFrame(2);
 const following=top(next);
 check(near(top(row),before) && following>before+recordDetails(row).getBoundingClientRect().height,
  'The row opens below its summary and leaves the summary in place.');
 send(form);
 const clip=copy(panel);
 check(clip && near(top(clip),before),'The summary copy starts at the original position.');
 check(next.isConnected && near(top(next),following),'The visible next card keeps its position.');
 const exit=clip.getAnimations()[0];
 halfway(exit);dispatchEvent(new Event('scroll'));await nextFrame(2);
 check(near(top(clip),before),'The shrinking copy keeps its place after a redraw.');
 check(next.isConnected && top(next)<following,'The next card stays mounted while it moves up.');
 const saveTop=scrollY,height=clip.getBoundingClientRect().height,key=row.dataset.key;
 let redraws=0;
 const observer=new MutationObserver(records=>redraws+=records.length);
 observer.observe(document.querySelector('[data-filter-row="owner"] [data-filter-value="all"] b'),{childList:true});
 // The page reads the save distance in its scroll handler. Under load, nextFrame can end before that event.
 const scrolled=new Promise(resolve=>addEventListener('scroll',resolve,{once:true}));
 scrollBy(0,innerHeight+50);await scrolled;await nextFrame(2);
 check(scrollY-saveTop>=innerHeight,'The page scrolls one viewport during the save.');
 check(copy(panel)===clip && near(clip.getBoundingClientRect().height,height),
  'A scroll during the save keeps the same fade at the same height.');
 scrollTo(0,saveTop);await nextFrame(2);
 check(redraws===0 && !rows().some(row=>row.dataset.key===key),
  'The pending card stays out of the window during the fade.');
 exit.finish();await exit.finished;await nextFrame(2);
 check(!copy(panel),'The summary copy disappears when the fade ends.');
 check(redraws===1,'The deferred redraw runs once after the fade.');
 observer.disconnect();
 const bottomFade=async words=>{
  scrollTo(0,document.scrollingElement.scrollHeight);await nextFrame(2);
  const last=rows().at(-1),lastForm=await openCard(last);
  lastForm.elements.feedback.value=words;
  scrollTo(0,document.scrollingElement.scrollHeight);await nextFrame(2);
  send(lastForm);
  const key=motionKey(last),clip=copy(key),exit=clip.getAnimations()[0];
  scrollTo(0,document.scrollingElement.scrollHeight);await nextFrame(2);
  const bottom=scrollY,position=top(clip);
  check(near(bottom,document.scrollingElement.scrollHeight-innerHeight),'The paused fade is at the page bottom.');
  return {key,exit,stays:()=>near(top(clip),position) && scrollY===bottom};
 };
 const words='Keep the words from the bottom of Review.';
 const first=await bottomFade(words),notice=document.querySelector('[data-review-notice]');
 const draft=()=>document.querySelector('[data-unsaved-review-key="'+CSS.escape(first.key)+'"]');
 showReviewDraftNotice(first.key,notice);
 await nextFrame(2);
 check(!draft() && first.stays(),'Inserting a draft copy waits until the fade ends.');
 first.exit.finish();await first.exit.finished;await nextFrame(2);
 check(draft()?.previousElementSibling===notice && draft().querySelector('textarea').value===words,
  'The draft copy shows after the Review notice when the fade ends.');
 const second=await bottomFade('');
 hideReviewDraftNotice(first.key);
 await nextFrame(2);
 check(draft() && second.stays(),'Removing a draft copy waits until the fade ends.');
 second.exit.finish();await second.exit.finished;await nextFrame(2);
 check(!draft(),'The draft copy disappears after the fade.');
""")

    @unittest.skipUnless(shutil.which('firefox'), 'Firefox is required for browser checks')
    def test_browser_later_keeps_the_last_owner_through_the_fade(self) -> None:
        source = self.last_owner_card_markup()
        for cancel in (False, True):
            with self.subTest(cancel=cancel):
                self.check_card_motion(source, r"""
 const owner=document.querySelector('[data-owner-name="page-owner"]');
 const selected=()=>document.querySelector('[data-filter-row="owner"] [data-filter-value][aria-pressed="true"]');
 document.querySelector('[data-sort="3"]').click();
 owner.click();
 const [row]=rows(),panel=motionKey(row);
 const form=await openCard(row);
 form.querySelector('[data-later-toggle]').click();
 form.querySelector('[data-later-preset="soon"]').click();
 const clip=copy(panel),exit=clip.getAnimations()[0];
 halfway(exit);
 const position=top(clip);
 posts.get(row.dataset.key)(Response.json({answer:'later',words_saved:false,state:'Open',later:Date.now()+3600000}));
 await frameUntil(()=>!rows().length);
 check(selected()===owner && !owner.hidden,'The last owner stays selected and visible during the fade.');
 check(copy(panel)===clip && near(top(clip),position) && !rows().length,
  'The fading card keeps its position and the other owner’s card stays out of view.');
 if(CANCEL) document.querySelector('[data-sort="3"]').click();
 else exit.finish();
 await frameUntil(()=>!copy(panel));
 check(!copy(panel) && selected()===owner && !owner.hidden,
  'The Owner filter stays selected after the fade.');
 check(!rows().length && posts.size===1,'Later hides the last card in this view.');
 check(postCount===1,'Later sends exactly one POST.');
""".replace('CANCEL', json.dumps(cancel)))

    @unittest.skipUnless(shutil.which('firefox'), 'Firefox is required for browser checks')
    def test_review_card_submits_keep_every_filter(self) -> None:
        self.use_legacy_change_index()
        _ = self.question('Keep this question')
        source = browser_markup(self.root)
        for kind, outcome, state in (
            ('question', 'answer', 'Done'),
            ('question', 'answer', 'saved'),
            ('change', 'works', 'Done'),
            ('change', 'not works', 'Done'),
            ('change', 'feedback', 'Validating'),
            ('change', 'question', 'Validating'),
            ('change', 'validate', 'Validating'),
        ):
            with self.subTest(outcome=outcome):
                settings = json.dumps({'kind': kind, 'outcome': outcome, 'state': state})
                self.check_card_motion(source, 'const action='+settings+r""";
 const initial=rows().find(row=>row.dataset.type===action.kind);
 const filters={type:action.kind,show:'open',owner:initial.dataset.owner,q:initial.dataset.number};
 history.replaceState(null,'','#'+new URLSearchParams(filters));
 dispatchEvent(new HashChangeEvent('hashchange'));
 const row=rows().find(row=>row.dataset.key===initial.dataset.key);
 const form=await openCard(row);
 form.elements.feedback.value='Save these words.';
 form.elements.feedback.dispatchEvent(new Event('input',{bubbles:true}));
 form.requestSubmit(form.querySelector('[value="'+action.outcome+'"]'));
 const clip=copy(motionKey(row));
 const motion=clip?.getAnimations()[0];
 const staysOpen=['feedback','question'].includes(action.outcome);
 if(!posts.has(row.dataset.key) || (staysOpen ? !recordIsOpen(row) : !motion))
  throw new Error('The save did not start with the expected row state.');
 posts.get(row.dataset.key)(Response.json({answer:'saved',words_saved:Boolean(form.elements.feedback.value.trim()),state:action.state,later:0,applied:action.state!=='saved'}));
 motion?.finish();
 if(action.state==='saved'){
  await frameUntil(()=>!form.dataset.sending);
  check(rows().some(item=>item.dataset.key===row.dataset.key),'A changed question still needs an answer.');
 }
 await frameUntil(()=>action.state!=='Done' || !rows().some(item=>item.dataset.key===row.dataset.key));
 if(action.state==='Done') check(!rows().some(item=>item.dataset.key===row.dataset.key),
  'The completed item leaves Review.');
 const place=new URLSearchParams(location.hash.slice(1));
 check(Object.entries(filters).every(([key,value])=>place.get(key)===value),
  'The card submit keeps every filter in the address.');
 check(document.querySelector('[data-filter-row="type"] [data-filter-value][aria-pressed="true"]').dataset.filterValue===filters.type &&
  document.querySelector('[data-filter-row="show"] [data-filter-value][aria-pressed="true"]').dataset.filterValue===filters.show &&
  filterControl.ownerId(document.querySelector('[data-filter-row="owner"] [data-filter-value][aria-pressed="true"]'))===filters.owner &&
  document.querySelector('#list-search').value===filters.q,'The card submit keeps each selected control.');
""")

    @unittest.skipUnless(shutil.which('firefox'), 'Firefox is required for browser checks')
    def test_held_save_repeats_a_stalled_or_lost_result_read(self) -> None:
        probe = r"""<script>
(async()=>{
 const failures=[],check=(ok,label)=>{if(!ok) failures.push(label);};
 const realFetch=window.fetch;
 try{
  for(const mode of ['stall','pending','disconnect']){
   const hold='a'.repeat(24),signals=[];
   let postSignal;
   window.fetch=async(url,options)=>{
    if(String(url).endsWith('/confirm')) return Response.json({});
    if(url==='/save'){
     postSignal=options.signal;
     check(postSignal instanceof AbortSignal,mode+': the POST has a timeout signal');
     return Response.json({hold,seconds:.05},{status:202,headers:{'X-Send-Hold':'held'}});
    }
    check(url==='/send-hold/'+hold,mode+': the read uses the returned hold ID');
    check(options.signal instanceof AbortSignal && options.signal!==postSignal && !signals.includes(options.signal),
          mode+': each read has a new signal');
    signals.push(options.signal);
    if(signals.length>1) return Response.json({saved:true},{headers:{'X-Send-Hold-Outcome':'result'}});
    if(mode==='pending') return Response.json({pending:true},{status:202,headers:{'X-Send-Hold':'pending'}});
    if(mode==='disconnect') throw new TypeError('The connection closed.');
    return new Promise((_,reject)=>{
     options.signal.addEventListener('abort',()=>reject(options.signal.reason),{once:true});
    });
   };
   let guard;
   const result=await Promise.race([
    heldFetch('/save',{method:'POST',body:mode,requestTimeoutSeconds:.18},null).catch(error=>error),
    new Promise(resolve=>{guard=setTimeout(()=>resolve('The result wait did not end.'),8000);}),
   ]);
   clearTimeout(guard);
   check(result instanceof Response && (await result.json()).saved,mode+': the page reads the saved result: '+result);
   check(signals.length===2,mode+': the page repeats the read once: '+signals.length);
   if(mode==='stall') check(signals[0].reason?.name==='TimeoutError','A stalled read ends at its timeout.');
  }
 }catch(error){failures.push(String(error));}
 window.fetch=realFetch;
 await fetch('/results',{method:'POST',body:JSON.stringify(failures)});
})();
</script>"""
        html = '<!doctype html><html><body><script>' + page_frame.HELD_SEND_SCRIPT + '</script>' + probe + '</body></html>'
        self.assertEqual(firefox_probe_results(html.encode()), [[]])

    @unittest.skipUnless(shutil.which('firefox'), 'Firefox is required for browser checks')
    def test_held_save_waits_while_the_server_reports_the_send_pending(self) -> None:
        # List 924: a delivery that ran past the page time limit left a sent update as a draft.
        probe = r"""<script>
(async()=>{
 const failures=[],check=(ok,label)=>{if(!ok) failures.push(label);};
 const realFetch=window.fetch,hold='d'.repeat(24),requestTimeoutSeconds=.4;
 let reads=0;
 window.fetch=async(url,options)=>{
  if(String(url).endsWith('/confirm')) return Response.json({});
  if(url==='/save') return Response.json({hold,seconds:.05},{status:202,headers:{'X-Send-Hold':'held'}});
  check(url==='/send-hold/'+hold,'The read uses the hold ID.');
  reads++;
  // The server answers each read before the page time limit. The delivery ends after three answers.
  await new Promise(resolve=>setTimeout(resolve,120));
  options.signal?.throwIfAborted();
  if(reads<4) return Response.json({pending:true},{status:202,headers:{'X-Send-Hold':'pending'}});
  return Response.json({state:'sent'},{headers:{'X-Send-Hold-Outcome':'result'}});
 };
 let guard;
 try{
  const result=await Promise.race([
   heldFetch('/save',{method:'POST',body:'Long delivery',requestTimeoutSeconds},null).catch(error=>error),
   new Promise(resolve=>{guard=setTimeout(()=>resolve('The result wait did not end.'),8000);}),
  ]);
  clearTimeout(guard);
  check(result instanceof Response,'The page reads the result after a delivery longer than the time limit: '+result);
  check(result instanceof Response && (await result.json()).state==='sent','The result says sent.');
  check(reads===4,'The page reads until the server has the result: '+reads);
 }catch(error){failures.push(String(error));}
 window.fetch=realFetch;
 await fetch('/results',{method:'POST',body:JSON.stringify(failures)});
})();
</script>"""
        html = '<!doctype html><html><body><script>' + page_frame.HELD_SEND_SCRIPT + '</script>' + probe + '</body></html>'
        self.assertEqual(firefox_probe_results(html.encode()), [[]])

    @unittest.skipUnless(shutil.which('firefox'), 'Firefox is required for browser checks')
    def test_held_save_starts_the_result_timeout_after_natural_undo_expiry(self) -> None:
        probe = r"""<script>
(async()=>{
 const failures=[],check=(ok,label)=>{if(!ok) failures.push(label);};
 const realFetch=window.fetch,host=window.top.document;
 try{
  for(const stalled of [false,true]){
   const label=stalled ? 'Stalled' : 'Healthy';
   const hold='b'.repeat(24),requestTimeoutSeconds=.18;
   let postSignal,resultSignal,reads=0,readStarted;
   window.fetch=async(url,init)=>{
    if(String(url).endsWith('/confirm')) return Response.json({});
    if(url==='/save'){
     postSignal=init.signal;
     return Response.json({hold,seconds:.4},{status:202,headers:{'X-Send-Hold':'held'}});
    }
    const previous=resultSignal;
    reads++;
    resultSignal=init.signal;
    if(reads===2){
     check(previous.reason?.name==='TimeoutError',label+': the stalled read reaches its timeout');
     check(performance.now()-readStarted>=150,label+': the stalled read gets a full timeout');
    }
    readStarted=performance.now();
    check(url==='/send-hold/'+hold,label+': the read uses the hold ID');
    check(!host.querySelector('[data-send-undo] button'),label+': the read starts after Undo');
    check(postSignal?.aborted,label+': the POST timeout expired during Undo');
    check(resultSignal && resultSignal!==postSignal && !resultSignal.aborted,label+': the read starts with a fresh timeout');
    if(!stalled || reads===2) return Response.json({saved:true},{headers:{'X-Send-Hold-Outcome':'result'}});
    return new Promise((_,reject)=>{
     resultSignal?.throwIfAborted();
     resultSignal?.addEventListener('abort',()=>reject(resultSignal.reason),{once:true});
    });
   };
   let guard;
   const result=await Promise.race([
    heldFetch('/save',{method:'POST',body:label,requestTimeoutSeconds},null,()=>{
     check(host.querySelector('[data-send-undo] button')?.textContent==='Undo',label+': the hold shows Undo');
    }).catch(error=>error),
    new Promise(resolve=>{guard=setTimeout(()=>resolve('The result wait did not end.'),8000);}),
   ]);
   clearTimeout(guard);
   check(reads===(stalled ? 2 : 1),label+': the page repeats only a stalled read');
   check(result instanceof Response && (await result.json()).saved,label+': the page reads the saved result');
  }
 }catch(error){failures.push(String(error));}
 window.fetch=realFetch;
 await fetch('/results',{method:'POST',body:JSON.stringify(failures)});
})();
</script>"""
        html = '<!doctype html><html><body><script>' + page_frame.HELD_SEND_SCRIPT + '</script>' + probe + '</body></html>'
        self.assertEqual(firefox_probe_results(html.encode()), [[]])

    @unittest.skipUnless(shutil.which('firefox'), 'Firefox is required for browser checks')
    def test_held_save_reads_the_result_at_the_minimum_timeout(self) -> None:
        probe = r"""<script>
(async()=>{
 const failures=[],check=(ok,label)=>{if(!ok) failures.push(label);};
 const realFetch=window.fetch;
 const hold='c'.repeat(24),undoSeconds=.2;
 let releaseDueAt,readStarted;
 window.fetch=async(url,options)=>{
  if(String(url).endsWith('/confirm')) return Response.json({});
  if(url==='/save'){
   releaseDueAt=performance.now()+(undoSeconds+__RELEASE_GRACE_SECONDS__)*1000;
   return Response.json({hold,seconds:undoSeconds},{status:202,headers:{'X-Send-Hold':'held'}});
  }
  check(url==='/send-hold/'+hold,'The read uses the hold ID.');
  readStarted=performance.now();
  return new Promise((resolve,reject)=>{
   const delay=Math.max(0,releaseDueAt-readStarted)+200;
   const ready=setTimeout(()=>resolve(Response.json({saved:true},{headers:{'X-Send-Hold-Outcome':'result'}})),delay);
   options.signal?.addEventListener('abort',()=>{
    clearTimeout(ready);
    reject(options.signal.reason);
   },{once:true});
  });
 };
 let guard;
 try{
  const response=await Promise.race([
   heldFetch('/save',{method:'POST',body:'Minimum timeout',requestTimeoutSeconds:1}),
   new Promise((_,reject)=>{guard=setTimeout(()=>reject(new Error('The result wait did not end.')),2800);}),
  ]);
  check((await response.json()).saved,'The page reads the saved result at the one-second timeout.');
  check(readStarted>=releaseDueAt,'The result read starts after the server grace period.');
 }catch(error){failures.push(String(error));}
 clearTimeout(guard);
 window.fetch=realFetch;
 await fetch('/results',{method:'POST',body:JSON.stringify(failures)});
})();
</script>""".replace('__RELEASE_GRACE_SECONDS__', str(send_hold.RELEASE_GRACE_SECONDS))
        html = '<!doctype html><html><body><script>' + page_frame.HELD_SEND_SCRIPT + '</script>' + probe + '</body></html>'
        self.assertEqual(firefox_probe_results(html.encode()), [[]])

    @unittest.skipUnless(shutil.which('firefox'), 'Firefox is required for browser checks')
    def test_held_save_reads_after_the_grace_period_when_the_countdown_ends_early(self) -> None:
        # A busy page can start the Undo countdown at an older frame time, so the countdown ends early.
        probe = r"""<script>
(async()=>{
 const failures=[],check=(ok,label)=>{if(!ok) failures.push(label);};
 // The Undo toast shows in the top window, so its countdown uses that window's animate.
 const view=window.top,realFetch=window.fetch,realAnimate=view.Element.prototype.animate;
 const hold='e'.repeat(24),undoSeconds=.4,earlyMs=300;
 let releaseDueAt,readStarted,moved=0;
 view.Element.prototype.animate=function(keyframes,options){
  const animation=realAnimate.call(this,keyframes,options);
  if(options?.duration===undoSeconds*1000){
   animation.startTime=view.document.timeline.currentTime-earlyMs;
   moved++;
  }
  return animation;
 };
 window.fetch=async(url,options)=>{
  if(String(url).endsWith('/confirm')) return Response.json({});
  if(url==='/save'){
   releaseDueAt=performance.now()+(undoSeconds+__RELEASE_GRACE_SECONDS__)*1000;
   return Response.json({hold,seconds:undoSeconds},{status:202,headers:{'X-Send-Hold':'held'}});
  }
  readStarted=performance.now();
  return new Promise((resolve,reject)=>{
   const ready=setTimeout(()=>resolve(Response.json({saved:true},{headers:{'X-Send-Hold-Outcome':'result'}})),Math.max(0,releaseDueAt-readStarted)+200);
   options.signal?.addEventListener('abort',()=>{
    clearTimeout(ready);
    reject(options.signal.reason);
   },{once:true});
  });
 };
 let guard;
 try{
  const response=await Promise.race([
   heldFetch('/save',{method:'POST',body:'Early countdown',requestTimeoutSeconds:1}),
   new Promise((_,reject)=>{guard=setTimeout(()=>reject(new Error('The result wait did not end.')),3200);}),
  ]);
  check((await response.json()).saved,'The page reads the saved result.');
  check(moved>0,'The probe starts the Undo countdown early.');
  check(readStarted>=releaseDueAt,'The result read starts after the server grace period.');
 }catch(error){failures.push(String(error));}
 clearTimeout(guard);
 window.fetch=realFetch;view.Element.prototype.animate=realAnimate;
 await fetch('/results',{method:'POST',body:JSON.stringify(failures)});
})();
</script>""".replace('__RELEASE_GRACE_SECONDS__', str(send_hold.RELEASE_GRACE_SECONDS))
        html = '<!doctype html><html><body><script>' + page_frame.HELD_SEND_SCRIPT + '</script>' + probe + '</body></html>'
        self.assertEqual(firefox_probe_results(html.encode()), [[]])

    @unittest.skipUnless(shutil.which('firefox'), 'Firefox is required for browser checks')
    def test_held_save_reads_a_zero_second_hold_at_once(self) -> None:
        probe = r"""<script>
(async()=>{
 const failures=[],check=(ok,label)=>{if(!ok) failures.push(label);};
 const realFetch=window.fetch,graceMs=__RELEASE_GRACE_SECONDS__*1000;
 const hold='d'.repeat(24),resultPath='/send-hold/'+hold;
 try{
  for(const mode of ['ready','stall']){
   let replyAt,readAt,reads=0;
   window.fetch=async(url,options)=>{
    if(String(url).endsWith('/confirm')) return Response.json({});
    if(url==='/save'){
     replyAt=performance.now();
     return Response.json({hold,seconds:0},{status:202,headers:{'X-Send-Hold':'held'}});
    }
    check(url===resultPath,mode+' uses the returned hold ID.');
    readAt??=performance.now();reads++;
    if(mode==='ready' || reads===2) return Response.json({saved:true},{headers:{'X-Send-Hold-Outcome':'result'}});
    return new Promise((_,reject)=>{
     options.signal.addEventListener('abort',()=>reject(options.signal.reason),{once:true});
    });
   };
   let guard;
   const result=await Promise.race([
    heldFetch('/save',{method:'POST',body:mode,requestTimeoutSeconds:1}).catch(error=>error),
    new Promise(resolve=>{guard=setTimeout(()=>resolve('The result wait did not end.'),8000);}),
   ]);
   clearTimeout(guard);
   check(reads===(mode==='stall' ? 2 : 1) && readAt-replyAt<graceMs*.65,mode+' reads the result at once.');
   check(result instanceof Response && (await result.json()).saved,mode+' reads the saved result.');
  }
 }catch(error){failures.push(String(error));}
 window.fetch=realFetch;
 await fetch('/results',{method:'POST',body:JSON.stringify(failures)});
})();
</script>""".replace('__RELEASE_GRACE_SECONDS__', str(send_hold.RELEASE_GRACE_SECONDS))
        html = '<!doctype html><html><body><script>' + page_frame.HELD_SEND_SCRIPT + '</script>' + probe + '</body></html>'
        self.assertEqual(firefox_probe_results(html.encode()), [[]])

    @unittest.skipUnless(shutil.which('firefox'), 'Firefox is required for browser checks')
    def test_browser_undo_restores_later_and_validate_cards(self) -> None:
        self.use_legacy_change_index()
        probe = '<script>' + UNDO_ACTION_SCRIPT + r"""
(async()=>{
 const {realFetch,posts,until,undo}=fixtureUndo();
 const failures=[],check=(ok,label)=>{if(!ok) failures.push(label);};
 try{
  frameElement.style.width='1280px';frameElement.style.height='820px';
  const visible=()=>[...document.querySelectorAll('[data-list-item]:not([hidden])')];
  const key=visible().find(item=>item.dataset.type==='change').dataset.key;
  const row=()=>visible().find(item=>item.dataset.key===key);
  row().querySelector('.list-toggle').click();
  const initial=()=>visible().map(item=>item.dataset.key).join(',');
  const order=initial(),state=row().dataset.state;
  for(const action of ['later','validate']){
   const form=await readyReviewCard(row());
   form.elements.feedback.value='Keep these words.';
   const receiver=sendActionReceiver(form,new URLSearchParams({outcome:action,feedback:form.elements.feedback.value}));
   if(action==='later'){
    form.querySelector('[data-later-toggle]').click();
    form.querySelector('[data-later-preset="soon"]').click();
   }else form.querySelector('[value="validate"]').click();
   check(!row(),action+' hides the card at once.');
   await undo(action==='later' ? (receiver ? 'Sent to '+receiver+'.' : 'Sending.') : 'Sending.');
   await until(()=>row() && recordIsOpen(row()) &&
    recordDetails(row()).querySelector('[value="validate"]:enabled'),action+' did not restore the open card.');
   check(initial()===order && row().dataset.state===state,action+' restores the card order and state.');
   check((await readyReviewCard(row())).elements.feedback.value==='Keep these words.',action+' restores the words.');
   await until(()=>!document.querySelector('[data-record-motion]'),'The return animation did not finish.');
  }
  check(posts.map(post=>post.get('outcome')).join(',')==='later,validate','Each action creates one hold.');
 }catch(error){failures.push(String(error));}
 await realFetch('/results',{method:'POST',body:JSON.stringify(failures)});
})();
</script>"""
        markup = browser_markup(self.root).replace('</body>', probe+'</body>')
        self.assertEqual(self.firefox_probe_results(markup.encode()), [[]])

    @unittest.skipUnless(shutil.which('firefox'), 'Firefox is required for browser checks')
    def test_browser_scroll_keeps_held_later_and_validate_cards_hidden(self) -> None:
        self.use_legacy_change_index()
        _ = write_config_fixture(self.fixture.temporary / "config/review_links.conf", "undo_seconds=30\n")
        probe = '<script>' + UNDO_ACTION_SCRIPT + r"""
(async()=>{
 const {realFetch,posts,until,undo}=fixtureUndo(),failures=[];
 try{
  frameElement.style.width='1280px';frameElement.style.height='820px';
  const spacer=document.createElement('div');spacer.style.height='400vh';document.body.append(spacer);
  const key=document.querySelector('[data-list-item][data-type="change"]').dataset.key;
  const row=()=>document.querySelector('[data-list-item][data-key="'+CSS.escape(key)+'"]:not([hidden])');
  row().querySelector('.list-toggle').click();
  for(const action of ['later','validate']){
   const form=await readyReviewCard(row());
   const receiver=action==='later' && sendActionReceiver(form,new URLSearchParams({outcome:action,feedback:''}));
   if(action==='later'){
    form.querySelector('[data-later-toggle]').click();
    form.querySelector('[data-later-preset="soon"]').click();
   }else form.querySelector('[value=validate]').click();
   const top=scrollY;
   await until(()=>window.top.document.querySelector('[data-send-undo] button'),'Undo did not show.');
   scrollTo(0,top+innerHeight*2);await nextFrame(2);
   if(scrollY-top<innerHeight) failures.push('The page did not scroll far enough.');
   await until(()=>!document.querySelector('[data-record-motion]'),'The departure animation did not finish.');
   scrollTo(0,top);await nextFrame(2);
   if(row()) failures.push(action+' must stay hidden while held.');
   await undo(receiver ? 'Sent to '+receiver+'.' : 'Sending.');
   await until(()=>row() && recordIsOpen(row()),'Undo did not restore the card.');
   await until(()=>!document.querySelector('[data-record-motion]'),'The return animation did not finish.');
  }
  if(posts.map(post=>post.get('outcome')).join()!=='later,validate') failures.push('Each action creates one hold.');
 }catch(error){failures.push(String(error));}
 await realFetch('/results',{method:'POST',body:JSON.stringify(failures)});
})();
</script>"""
        markup = browser_markup(self.root).replace('</body>', probe+'</body>')
        self.assertEqual(self.firefox_probe_results(markup.encode()), [[]])

    @unittest.skipUnless(shutil.which('firefox'), 'Firefox is required for browser checks')
    def test_browser_review_retry_preserves_newer_words(self) -> None:
        self.use_legacy_change_index()
        _ = self.decisions()
        setup = r"""<script>
const realFetch=fetch,posts=[],found=Promise.withResolvers();
window.setInterval=()=>0;
window.fetch=async(url,options)=>{
 if(options?.method!=='POST') return realFetch(url,options);
 if(String(url).endsWith('/confirm')) return Response.json({});
 if(url===reviewSaveFailurePath) return found.promise;
 posts.push(new URLSearchParams(options.body));
 if(posts.length===1) return Response.json({action_feedback:true,send_failure:'The owner is offline.'});
 return Response.json(RETRY_REPLY,RETRY_REPLY.hold_state ? {headers:{'X-Send-Hold-Outcome':'confirmed'}} : {});
};
</script>"""
        probe = r"""<script>
(async()=>{
 const failures=[];
 const until=async(test,label)=>{
  const end=performance.now()+8000;
  while(!test()){
   if(performance.now()>end) throw new Error(label);
   await new Promise(resolve=>setTimeout(resolve,20));
  }
 };
 try{
  frameElement.style.width='1280px';frameElement.style.height='820px';
  const row=document.querySelector('[data-list-item][data-type="efficiency"]:not([hidden])');
  row.querySelector('.list-toggle').click();
  const form=await readyReviewCard(row);
  const words=form.elements.feedback;
  words.value='Send these words.';
  words.dispatchEvent(new Event('input',{bubbles:true}));
  form.requestSubmit(form.querySelector('[value="decline"]'));
  const retry=()=>form.querySelector('[data-review-feedback-retry]:not([disabled])');
  await until(retry,'The card did not offer Retry.');
  words.value='Keep these new words.';
  words.dispatchEvent(new Event('input',{bubbles:true}));
  await until(()=>retry() && !document.querySelector('[data-record-motion]'),'The card did not settle.');
  retry().click();
  if(row.isConnected) failures.push('Retry did not remove the row at once.');
  await until(()=>posts.length===2 && !form.dataset.sending && !document.querySelector('[data-record-motion]'),
   'Retry did not finish.');
  if(posts[1].get('feedback_retry')!=='1') failures.push('Retry did not use the words delivery path.');
  if(posts[1].get('feedback')!=='Send these words.') failures.push('Retry changed the original words.');
  if(words.value!=='Keep these new words.') failures.push('Retry cleared the newer words.');
  if(!form.getClientRects().length || !recordIsOpen(row)) failures.push('Retry hid the box with the newer words.');
  const proved=!RETRY_REPLY.hold_state || Boolean(RETRY_REPLY.reply);
  if(proved===Boolean(form.querySelector('[data-review-feedback-retry]'))) failures.push('Retry must stay only without proof of the save.');
  if(!proved){
   const reason=()=>form.querySelector('[data-send-status]').textContent;
   const checks=()=>reviewDrafts.pendingSaveReports?.size;
   await until(checks,'The page did not check the save.');
   if(TYPED){
    words.value='Keep these last words.';
    words.dispatchEvent(new Event('input',{bubbles:true}));
   }
   found.resolve(Response.json({outcome:'saved',words_saved:true}));
   await until(()=>!checks() && reason()===(TYPED ? '' : reviewWordsUnsent),'The card shows a wrong reason after the check.');
   if(words.value!==(TYPED ? 'Keep these last words.' : 'Keep these new words.')) failures.push('The check cleared the newer words.');
  }
 }catch(error){failures.push(String(error));}
 await realFetch('/results',{method:'POST',body:JSON.stringify(failures)});
})();
</script>"""
        proved = "{hold_state:'confirmed',reply:{answer:'',delivery_pending:false,words_saved:true}}"
        unproved = "{hold_state:'confirmed'}"
        for reply, typed in (("{action_feedback:true,answer:'declined',state:'Done',detail_closed:true,later:0}", "false"),
                             (proved, "false"), (unproved, "true"), (unproved, "false")):
            with self.subTest(reply=reply, typed=typed):
                markup = (old_review_markup(self.root).replace('<head>', '<head>'+setup, 1)
                          .replace('</body>', probe+'</body>').replace('RETRY_REPLY', f'({reply})').replace('TYPED', typed))
                self.assertEqual(firefox_probe_results(markup.encode()), [[]])

    @unittest.skipUnless(shutil.which('firefox'), 'Firefox is required for browser checks')
    def test_browser_undo_keeps_the_card_words_and_a_second_send_posts_again(self) -> None:
        self.use_legacy_change_index()
        keeper = fixture_member('producer', name='morty')
        producer = fixture_member('producer', name='layout-producer')
        key = 'page-owner/C1'
        item = the_list.add(keeper.id, 'Check the changed layout', owner=self.fixture.showrunner_id,
                            source='nate', changes={'producer': producer.id})
        linked = the_list.link(keeper.id, item.id, (key,), source='nate')
        self.assertNotEqual(linked.producer, keeper.id)
        setup = r"""<script>
const realFetch=fetch,posts=[];
let confirmUndo,finishVerdict;
window.setInterval=()=>0;
window.fetch=async(url,options)=>{
 if(options?.method!=='POST') return realFetch(url,options);
 if(String(url).endsWith('/confirm')) return Response.json({});
 if(String(url).endsWith('/undo')) return new Promise(resolve=>{confirmUndo=resolve;});
 posts.push(new URLSearchParams(options.body));
 return Response.json({hold:(posts.length===1?'a':'b').repeat(24),seconds:30},
  {status:202,headers:{'X-Send-Hold':'held'}});
};
</script>"""
        probe = r"""<script>
(async()=>{
 const failures=[],check=(ok,label)=>{if(!ok) failures.push(label);};
 const fetchPage=window.fetch;
 window.fetch=(url,options)=>String(url).startsWith('/send-hold/') && options?.method!=='POST'
  ? new Promise(resolve=>{finishVerdict=resolve;}) : fetchPage(url,options);
 const host=window.top.document,words='Keep these words.';
 let sentTo='';
 const until=async(test,label)=>{
  const end=performance.now()+8000;
  while(!test()){
   if(performance.now()>end) throw new Error(label);
   await new Promise(resolve=>setTimeout(resolve,20));
  }
 };
 try{
  frameElement.style.width='1280px';frameElement.style.height='820px';
  const key=document.querySelector('[data-list-item][data-type="change"]').dataset.key;
  const row=()=>document.querySelector('[data-list-item][data-key="'+CSS.escape(key)+'"]');
  row().querySelector('.list-toggle').click();
  let form=await readyReviewCard(row());
  const version=document.querySelector('[data-review]').dataset.version;
  form.elements.feedback.value=words;
  form.elements.feedback.dispatchEvent(new Event('input',{bubbles:true}));
  const works=form.querySelector('[value="works"]');
  form.requestSubmit(works);
  await until(()=>host.querySelector('[data-send-undo] button'),'The Undo toast did not show.');
  sentTo=host.querySelector('[data-send-undo] span').textContent;
  check(sentTo==='Sent to page-owner and builder-unit.',
        'The toast names every receiver of the verdict with words.');
  const receiver=works.getAttribute('aria-label')?.replace(/^Works, /,'');
  check(host.querySelector('[data-send-undo] span').textContent==='Sent to '+receiver+'.',
        'The Works button and toast name the same receivers.');
  check(!row()?.getClientRects().length,'The verdict card is gone when the Undo toast shows.');
  host.querySelector('[data-send-undo] button').click();
  check(row()?.getClientRects().length,'Undo must show the Review row before the reply.');
  confirmUndo(Response.json({outcome:'undone'}));
  const cardForm=()=>row()?.isConnected && !row().hidden ? recordDetails(row())?.querySelector('[data-review-form]') : null;
  const undone=()=>cardForm()?.querySelector('[data-send-status]').textContent==='Undone. Edit and send again.';
  await until(()=>undone() || (row()?.isConnected && !row().hidden && !cardForm()),'Undo did not return the item.');
  if(!cardForm()) row().querySelector('.list-toggle').click();
  await until(undone,'The card did not say that the send was undone.');
  form=cardForm();
  check(form.elements.feedback.value===words,'After Undo the card keeps the words.');
  await until(()=>row()?.dataset.bodyVersion && row().dataset.bodyVersion!==version,
   'The restored card did not receive the new snapshot.');
  check(cardForm()===form,'A refresh with the same body keeps the restored form.');
  await until(()=>document.activeElement===form.elements.feedback,'Undo did not focus the feedback field.');
  await until(()=>!form.querySelector('[value="works"]').disabled,'The card did not enable Send after Undo.');
  // The row comes back with a short fade, and a Send during that fade does nothing, so Send again until it posts.
  let next=0;
  await until(()=>{
   if(posts.length<2 && performance.now()>next){
    next=performance.now()+250;cardForm()?.requestSubmit(cardForm().querySelector('[value="works"]'));
   }
   return posts.length===2;
  },'The second Send did not post.');
  check(posts.every(post=>post.get('outcome')==='works' && post.get('feedback')===words),
   'The second Send posts the same words again.');
  await until(()=>host.querySelector('[data-send-undo] button'),'The second Undo did not show.');
  host.querySelector('[data-send-undo] button').click();
  check(row()?.getClientRects().length,'The second Undo must show the row at the press.');
  confirmUndo(Response.json({outcome:'already sent'},{status:409}));
  await until(()=>finishVerdict,'The page did not request the verdict.');
  check(!row()?.getClientRects().length,'A late Undo must hide the row again before the verdict.');
  check(host.querySelector('[data-send-undo]')?.textContent==='Too late to undo. Checking the result…',
   'A late Undo must show the reason.');
  check(form.dataset.sending,'The save must stay pending until the verdict.');
  finishVerdict(Response.json({answer:'works',words_saved:true,state:'Done',later:0},
   {headers:{'X-Send-Hold-Outcome':'result'}}));
  await until(()=>!form.dataset.sending,'The verdict stayed pending after a late Undo.');
 }catch(error){failures.push(String(error));}
 failures.push(JSON.stringify([sentTo,posts.at(-1)?.toString() || '']));
 await realFetch('/results',{method:'POST',body:JSON.stringify(failures)});
})();</script>"""
        markup = browser_markup(self.root).replace('<head>', '<head>'+setup, 1).replace('</body>', probe+'</body>')
        results, = self.firefox_probe_results(markup.encode())
        self.assertEqual(results[:-1], [])
        toast, body = cast(tuple[str, str], json.loads(results[-1]))
        snapshot = review_page.build_snapshot(self.root)
        delivery, _ = review_page.submit(self.root, body, self.status, snapshot=snapshot)
        self.deliver_review_message(delivery, self.status)
        receivers = [recipient for recipient, _, message in self.fixture.messages if 'Keep these words.' in message]
        self.assertIn(self.fixture.unit.name, receivers)
        self.assertCountEqual(receivers, toast.removeprefix('Sent to ').removesuffix('.').split(' and '))

    @unittest.skipUnless(shutil.which('firefox'), 'Firefox is required for browser checks')
    def test_browser_held_review_question_and_feedback_hide_the_row(self) -> None:
        self.use_legacy_change_index()
        probe = '<script>' + UNDO_ACTION_SCRIPT + r"""
(async()=>{
 const {realFetch,posts,until}=fixtureUndo(),failures=[];
 const check=(ok,label)=>{if(!ok) failures.push(label);};
 const heldFetch=window.fetch,host=window.top.document;
 window.fetch=(url,options)=>String(url).startsWith('/send-hold/') && options?.method!=='POST'
  ? Promise.resolve(Response.json({reason:'The Review send failed.'},{status:400,headers:{'X-Send-Hold-Outcome':'result'}})) : heldFetch(url,options);
 try{
  frameElement.style.width='1280px';frameElement.style.height='820px';
  const key=document.querySelector('[data-list-item][data-type="change"]').dataset.key;
  const rows=()=>[...document.querySelectorAll('[data-list-item]')].filter(item=>item.getClientRects().length);
  const row=()=>rows().find(item=>item.dataset.key===key);
  const before=rows().map(item=>item.dataset.key).join();
  row().querySelector('.list-toggle').click();
  const words='Keep the Review draft.';
  for(const [outcome,message] of [
   ['question','Undone. Edit and send again.'],
   ['feedback','The Review send failed.'],
  ]){
   const form=await readyReviewCard(row());
   form.elements.feedback.value=words;
   form.elements.feedback.dispatchEvent(new Event('input',{bubbles:true}));
   form.requestSubmit(form.querySelector('[value="'+outcome+'"]'));
   check(!row(),outcome+' removes the row before the hold reply.');
   const toast=()=>host.querySelector('[data-send-undo]:has(button)');
   await until(toast,'The Undo toast did not show.');
   const motion=document.querySelector('[data-record-motion-key="'+CSS.escape(key)+'"]');
   check(!row() && !motion?.getClientRects().length,'The row and its animation leave when the toast appears.');
   if(outcome==='question') toast().querySelector('button').click();
   else toast().getAnimations()[0].finish();
   const restored=()=>row() && recordDetails(row()).querySelector('[data-review-form]');
   await until(()=>restored()?.querySelector('[data-send-status]').textContent===message,'The card did not report the result.');
   if(outcome==='question')
    await until(()=>document.activeElement===restored()?.elements.feedback,'Undo did not focus the Review draft.');
   check(recordIsOpen(row()) && restored().elements.feedback.value===words &&
    rows().map(item=>item.dataset.key).join()===before,'Undo and failure restore the open row, its order and its draft.');
  }
  check(posts.map(post=>post.get('outcome')).join()==='question,feedback','Each Review send creates one hold.');
 }catch(error){failures.push(String(error));}
 await realFetch('/results',{method:'POST',body:JSON.stringify(failures)});
})();
</script>"""
        markup = browser_markup(self.root).replace('</body>', probe+'</body>')
        self.assertEqual(self.firefox_probe_results(markup.encode()), [[]])

    @unittest.skipUnless(shutil.which('firefox'), 'Firefox is required for browser checks')
    def test_browser_refused_card_reverses_above_the_next_departing_card(self) -> None:
        self.use_legacy_change_index()
        self.check_card_motion(browser_markup(self.root), r"""
 const [first,second,next]=rows(),firstPanel=motionKey(first),secondPanel=motionKey(second);
 const firstForm=await openCard(first);send(firstForm);
 const firstClip=copy(firstPanel);halfway(firstClip.getAnimations()[0]);
 const secondForm=await openCard(second);send(secondForm);
 const secondClip=copy(secondPanel);halfway(secondClip.getAnimations()[0]);
 const height=firstClip.getBoundingClientRect().height,opacity=Number(getComputedStyle(firstClip).opacity);
 const following=top(next);
 posts.get(first.dataset.key)(Response.json({reason:'Try again.'},{status:400}));
 await frameUntil(()=>copy(firstPanel) && copy(firstPanel)!==firstClip);
 const restored=copy(firstPanel);
 check(restored && restored!==firstClip,'The refused card reverses its fade.');
 check(restored?.getAnimations()[0]?.effect.getTiming().duration===
   Number(document.querySelector('[data-review]').dataset.cardFadeInMs),'The return uses the configured duration.');
 check(restored && top(restored)<top(secondClip),'The first card returns above the departing second card.');
 check(restored && near(restored.getBoundingClientRect().height,height) &&
   near(Number(getComputedStyle(restored).opacity),opacity,0.01),'The reverse starts at the current height and opacity.');
 check(near(top(next),following),'The next card does not jump when the fade reverses.');
""")

    @unittest.skipUnless(shutil.which('firefox'), 'Firefox is required for browser checks')
    def test_browser_link_to_a_returning_card_waits_for_both_fades(self) -> None:
        self.use_legacy_change_index()
        self.check_card_motion(browser_markup(self.root), r"""
 const [first,second]=rows(),firstPanel=motionKey(first),secondPanel=motionKey(second);
 const firstKey=first.dataset.key;
 send(await openCard(first));
 const firstExit=copy(firstPanel).getAnimations()[0];
 halfway(firstExit);
 send(await openCard(second));
 const secondClip=copy(secondPanel),secondExit=secondClip.getAnimations()[0];
 halfway(secondExit);
 posts.get(firstKey)(Response.json({reason:'Try again.'},{status:400}));
 await frameUntil(()=>{const fade=copy(firstPanel)?.getAnimations()[0];return fade && fade!==firstExit;});
 const returning=copy(firstPanel),returnFade=returning.getAnimations()[0];
 check(returnFade!==firstExit,'The refused card starts its return fade.');
 const jumped=()=>rows().find(row=>row.dataset.key===firstKey)?.querySelector('[data-record-highlight]');
 const changed=new Promise(resolve=>addEventListener('hashchange',resolve,{once:true}));
 location.hash=new URLSearchParams({jump:firstKey});
 await changed;await nextFrame(2);
 check(copy(firstPanel)===returning && copy(secondPanel)===secondClip && !jumped(),
  'The link waits while both cards fade.');
 returnFade.finish();await returnFade.finished;await frameUntil(()=>!copy(firstPanel));
 check(!copy(firstPanel) && copy(secondPanel)===secondClip && !jumped(),
  'The link waits for the second card after the first card returns.');
 if(secondClip.isConnected) secondExit.finish();
 await nextFrame(2);
 check(!copy(secondPanel) && jumped(),'The link opens the first card after both fades end.');
""")

    @unittest.skipUnless(shutil.which('firefox'), 'Firefox is required for browser checks')
    def test_browser_age_down_arrow_puts_the_largest_age_first(self) -> None:
        self.use_legacy_change_index()
        change = next(item for item in review_items.read(self.root) if item.type == review_items.ReviewType.CHANGE)
        now = datetime.now(user_zone())
        records = [replace(change, key=f'change-{days}', id=f'C{days}',
                           times=replace(change.times, filed=now - timedelta(days=days))) for days in (2, 9, 5)]
        with patch_snapshot_records(records):
            markup = browser_markup(self.root)
        probe = r"""<script>
(async()=>{
 const failures=[],check=(ok,text)=>{if(!ok) failures.push(text);};
 try{
  const ids=()=>[...document.querySelectorAll('[data-list-item]:not([hidden])')].map(row=>row.dataset.key);
  const header=document.querySelector('[data-sort="5"]');
  check(ids().length===3,'The three changes show.');
  header.click();
  check(header.textContent.endsWith('↑') && ids().join()==='change-2,change-5,change-9',
   'The up arrow puts the smallest age first.');
  header.click();
  check(header.textContent.endsWith('↓') && header.parentElement.getAttribute('aria-sort')==='descending' &&
   ids().join()==='change-9,change-5,change-2','The down arrow puts the largest age first.');
 }catch(error){failures.push(String(error));}
 await fetch('/results',{method:'POST',body:JSON.stringify(failures)});
})();
</script>"""
        page = markup.replace('</body>', probe+'</body>').encode()
        self.assertEqual(self.firefox_probe_results(page), [[]])

    @unittest.skipUnless(shutil.which('firefox'), 'Firefox is required for browser checks')
    def test_browser_saved_card_keeps_its_place_when_sorted_by_state(self) -> None:
        self.use_legacy_change_index()
        self.check_card_motion(browser_markup(self.root), r"""
 document.querySelector('[data-sort="4"]').click();
 const [first,row,next]=rows(),panel=motionKey(row);
 check([first,row,next].every(node=>node.dataset.state==='Open'),'Three open cards are sorted by State.');
 send(await openCard(row));
 const clip=copy(panel),exit=clip.getAnimations()[0];
 halfway(exit);
 const position=top(clip),following=top(next);
 check(top(first)<position && position<following,'The departing card starts between its neighbors.');
 posts.get(row.dataset.key)(Response.json({answer:'works',words_saved:true,state:'Done',later:0}));
 await nextFrame(2);
 check(copy(panel)===clip && near(top(clip),position),'The saved card keeps its position during the fade.');
 check(near(top(next),following),'The next card keeps its position when the save completes.');
 exit.finish();await exit.finished;await frameUntil(()=>!copy(panel) && top(next)<following);
 check(!copy(panel) && top(next)<following,'The next card fills the gap when the fade ends.');
""")

    @unittest.skipUnless(shutil.which('firefox'), 'Firefox is required for browser checks')
    def test_browser_completed_card_leaves_after_remount_during_save(self) -> None:
        self.use_legacy_change_index()
        change = next(item for item in review_items.read(self.root) if item.type == review_items.ReviewType.CHANGE)
        records = [replace(change, key=f'change-{number}', id=f'C{number}') for number in range(1, 181)]
        with patch_snapshot_records(records):
            source = browser_markup(self.root)
        self.check_card_motion(source, r"""
 document.querySelector('[data-sort="0"]').click();
 const row=rows()[1],key=row.dataset.key,panel=motionKey(row);
 const current=()=>rows().find(node=>node.dataset.key===key);
 send(await openCard(row));
 check(posts.has(key) && !row.isConnected,'The pending save removes the original row.');
 const firstExit=copy(panel)?.getAnimations()[0];
 if(!firstExit) throw new Error('The original row must animate when it leaves.');
 scrollTo({top:document.documentElement.scrollHeight,behavior:'instant'});await nextFrame(2);
 check(scrollY>innerHeight && !current() && copy(panel),'Scrolling away preserves the first fade.');
 firstExit.finish();await firstExit.finished;await nextFrame(2);
 check(!current() && !copy(panel),'The first fade ends while the row is outside the window.');
 scrollTo({top:0,behavior:'instant'});
 // The list mounts rows on its scroll event, which can come some frames late under load.
 for(let frame=0;frame<120 && !current();frame++) await nextFrame(1);
 const remounted=current();
 if(!remounted || remounted===row) throw new Error('The pending row must mount again.');
 const form=await readyReviewCard(remounted);
 check(form.dataset.sending==='true','The remounted form shows the pending save.');
 posts.get(key)(Response.json({answer:'works',words_saved:true,state:'Done',later:0}));
 await frameUntil(()=>!current());
 check(!current(),'The completed row leaves the table.');
 const exit=copy(panel)?.getAnimations()[0];
 if(!exit) throw new Error('The remounted row must animate when it leaves.');
 exit.finish();await exit.finished;await frameUntil(()=>!current() && !document.querySelector('[data-record-motion]'));
 check(!current() && !document.querySelector('[data-record-motion]'),'The animation leaves no row or spacer.');
""")

    @unittest.skipUnless(shutil.which('firefox'), 'Firefox is required for browser checks')
    def test_reload_keeps_a_saved_verdict_and_the_selected_show(self) -> None:
        self.check_review_address_cases('copied-legacy-refresh', 'copied-legacy-link', 'copied-legacy-row', 'verdict', 'show')

    @unittest.skipUnless(shutil.which('firefox'), 'Firefox is required for browser checks')
    def test_reload_keeps_marked_review_links(self) -> None:
        self.check_review_address_cases('restored', 'copied', 'copied-row', 'appearance')

    @unittest.skipUnless(shutil.which('firefox'), 'Firefox is required for browser checks')
    def test_copied_review_filter_keeps_its_resolved_key(self) -> None:
        self.use_legacy_change_index()
        shown_ids = {'page-owner/C1': 'builds/C1', 'page-owner/C2': 'page-owner/C1'}
        records = [replace(item, id=shown_ids.get(item.key, item.id)) for item in review_items.read(self.root)]
        with patch_snapshot_records(records):
            page = browser_markup(self.root)
        setup = r"""<script>
window.setInterval=()=>0;
const copiedPlace=sessionStorage.getItem('review-filter-place');
history.replaceState(null,'',copiedPlace || '#show=all&filter-id=builds%2FC1');
const initialHistory=history.state;
</script>"""
        before_index = r"""<script>
if(copiedPlace){
 const node=document.querySelector('[data-review-index]'),data=JSON.parse(node.textContent);
 data.r=data.r.filter(row=>row[0]!=='page-owner/C1');
 node.textContent=JSON.stringify(data);
}
</script>"""
        probe = r"""<script>
const failures=[];
const shown=[...document.querySelectorAll('[data-list-item]:not([hidden])')].map(row=>row.dataset.key);
if(!copiedPlace && shown.join()==='page-owner/C1'){
 sessionStorage.setItem('review-filter-place',location.hash);
 location.reload();
}else{
 if(!copiedPlace) failures.push('The filter selects the row by its displayed ID.');
 if(initialHistory!==null) failures.push('The copied filter loads without browser history state.');
 if(shown.length) failures.push('The stored filter key cannot select a row with the same displayed ID.');
 void fetch('/results',{method:'POST',body:JSON.stringify(failures)});
}
</script>"""
        request_script = '<script>'+review_page.CARD_REQUEST_SCRIPT
        page = page.replace('<head>', '<head>'+setup, 1).replace(request_script, before_index+request_script, 1)
        page = page.replace('</body>', probe+'</body>', 1)
        self.assertEqual(self.firefox_probe_results(page.encode()), [[]])

    @unittest.skipUnless(shutil.which('firefox'), 'Firefox is required for browser checks')
    def test_review_links_retry_only_marked_displayed_ids(self) -> None:
        self.use_legacy_change_index()
        records = [replace(item, id='builds/C2') if item.key == 'page-owner/C2' else item
                   for item in review_items.read(self.root)]
        with patch_snapshot_records(records):
            page = browser_markup(self.root)
        setup = r"""<script>
window.setInterval=()=>0;
history.replaceState(HISTORY,'','#'+new URLSearchParams({owner:'',show:'all',q:'',sort:'',dir:'asc',...LINK}));
</script>"""
        before_index = r"""<script>
const node=document.querySelector('[data-review-index]'),fullIndex=JSON.parse(node.textContent);
const indexWithoutTarget={...fullIndex,r:fullIndex.r.filter(row=>row[0]!=='page-owner/C2')};
node.textContent=JSON.stringify(indexWithoutTarget);
</script>"""
        probe = r"""<script>
(async()=>{
 const failures=[],key='page-owner/C2',review=document.querySelector('[data-review]');
 const check=(condition,message)=>{if(!condition) failures.push(message);};
 const row=()=>review.querySelector('[data-key="'+key+'"]');
 const address=()=>new URLSearchParams(location.hash.slice(1));
 const nativeFetch=fetch,facts=pageRefreshFacts(),link=LINK;
 const refresh=async(index,version)=>{
  window.fetch=(url,options)=>{
   const params=new URL(url,location.href).searchParams;
   if(params.has('index')) return Promise.resolve(Response.json({index,version,facts}));
   if(params.has('version') && !params.has('body')) return Promise.resolve(Response.json({version,facts}));
   return nativeFetch(url,options);
  };
  const refreshed=new Promise(resolve=>review.addEventListener('review-refreshed',resolve,{once:true}));
  dispatchEvent(new MessageEvent('message',{source:parent,origin:location.origin,data:'console-shown'}));
  await refreshed;
 };
 try{
  check(!row(),'The displayed ID is unresolved at startup.');
  await refresh(indexWithoutTarget,'missing');
  const stored=link['item-kind']!=='id' && !link['filter-id'];
  const retained=link.item ? (address().get('item-kind') || 'key')===(stored ? 'key' : 'id') &&
   address().get('item')==='builds/C2' : address().get(stored ? 'filter-key' : 'filter-id')==='builds/C2';
  check(!row() && retained,'A refresh keeps the address while the row is absent.');
  await refresh(fullIndex,'confirmed');
  const open=row()?.querySelector('.list-toggle').getAttribute('aria-expanded');
  if(stored && link.item){
   check(open==='false' && address().get('item')==='builds/C2' &&
    !review.querySelector('[data-missing-item]').hidden,'The older card address keeps the missing item notice.');
  }else if(stored){
   check(!row() && address().get('filter-key')==='builds/C2' &&
    !review.querySelector('[data-missing-keys]').hidden,'The older filter keeps the missing key notice.');
  }else if(link.item){
   check(open==='true' && address().get('item')===key && address().get('item-kind')==='key',
    'A refresh resolves the marked item link and saves the key.');
  }else{
   check(open==='false' && address().get('filter-key')===key && !address().has('filter-id'),
    'A refresh resolves the marked filter link and saves the key.');
  }
 }catch(error){failures.push(String(error));}
 await nativeFetch('/results',{method:'POST',body:JSON.stringify(failures)});
})();</script>"""
        request_script = '<script>'+review_page.CARD_REQUEST_SCRIPT
        old_link = {'item': 'builds/C2', 'linked': '1'}
        old_history: dict[str, object] = {'recordTable': {'opened': [], 'linkedItem': 'builds/C2', 'pendingItem': True}}
        for link, history in ((old_link, None), (old_link, old_history), ({'key': 'builds/C2'}, None),
                              ({**old_link, 'item-kind': 'id'}, None), ({'filter-id': 'builds/C2'}, None)):
            with self.subTest(link=link, history=history):
                script = setup.replace('HISTORY', json.dumps(history)).replace('LINK', json.dumps(link))
                markup = page.replace('<head>', '<head>'+script, 1)
                markup = markup.replace(request_script, before_index+request_script, 1)
                markup = markup.replace('</body>', probe.replace('LINK', json.dumps(link))+'</body>', 1)
                self.assertEqual(self.firefox_probe_results(markup.encode()), [[]])

    @unittest.skipUnless(shutil.which('firefox'), 'Firefox is required for browser checks')
    def test_back_during_a_save_keeps_the_link_for_a_change_and_question(self) -> None:
        self.use_legacy_change_index()
        _ = self.question()
        setup = r"""<script>
const sendProbe=fetch;
let finishSave,savedState;
window.setInterval=()=>0;
window.fetch=(url,options={})=>{
 if(options.method!=='POST') return sendProbe(url,options);
 if(String(url).endsWith('/confirm')) return Promise.resolve(Response.json({}));
 return new Promise(resolve=>{finishSave=()=>resolve(Response.json({answer:'saved',words_saved:true,state:savedState}));});
};
</script>"""
        probe = r"""<script>
(async()=>{
 const failures=[];
 const content=document.querySelector('[data-review]');
 const row=key=>content.querySelector('[data-key="'+key+'"]');
 const fetchCard=fetch;
 let snapshot;
 window.fetch=(url,options)=>{
  const params=new URL(url,location.href).searchParams;
  if(params.has('index') && snapshot) return Promise.resolve(Response.json(snapshot));
  if(params.has('version') && !params.has('body'))
   return Promise.resolve(Response.json({version:snapshot?.version ?? content.dataset.version,facts:pageRefreshFacts()}));
  return fetchCard(url,options);
 };
 const afterHash=()=>new Promise(resolve=>addEventListener('hashchange',resolve,{once:true}));
 const follow=async key=>{
  const changed=afterHash();
  location.hash=new URLSearchParams({item:key});
  await changed;
 };
 try{
  const question=content.querySelector('[data-type="question"][data-list-item]').dataset.key;
  for(const [key,action] of [['page-owner/C1','works'],[question,'answer'],['page-owner/C3','validate']]){
   await follow(key);
   const form=await readyReviewCard(row(key));
   form.elements.feedback.value='The saved words.';
   form.elements.feedback.dispatchEvent(new Event('input',{bubbles:true}));
   const previous={href:location.href,state:history.state};
   const saved=new Promise(resolve=>{
    const observer=new MutationObserver(()=>{
     if(!form.dataset.sending){observer.disconnect();resolve();}
    });
    observer.observe(form,{attributes:true,attributeFilter:['data-sending']});
   });
   form.requestSubmit(form.querySelector('[value="'+action+'"]'));
   await follow('page-owner/C2');
   const oldURL=location.href;
   history.replaceState(previous.state,'',previous.href);
   dispatchEvent(new PopStateEvent('popstate',{state:previous.state}));
   dispatchEvent(new HashChangeEvent('hashchange',{oldURL,newURL:previous.href}));
   savedState=action==='validate' ? 'Validating' : 'Done';
   const refreshed=new Promise(resolve=>content.addEventListener('review-refreshed',resolve,{once:true}));
   if(action==='validate'){
    const index=JSON.parse(content.querySelector('[data-review-index]').textContent);
    snapshot={index,version:'handoff-publication-pending',facts:pageRefreshFacts()};
   }
   finishSave();await saved;
   await refreshed;
   const target=row(key),item=new URLSearchParams(location.hash.slice(1)).get('item');
   if(action==='validate'){
    if(item!==key || content.dataset.version!==snapshot.version || target)
     failures.push('The deferred link keeps the Validating marker when a new snapshot still shows the old Change.');
    continue;
   }
   if(item!==key || target || content.querySelector('[data-missing-item]').hidden)
    failures.push('Back keeps the link and reports the completed item as unavailable: '+key+'.');
  }
 }catch(error){failures.push(String(error));}
 await sendProbe('/results',{method:'POST',body:JSON.stringify(failures)});
})();
</script>"""
        page = browser_markup(self.root).replace('<head>', '<head>'+setup, 1)
        page = page.replace('</body>', probe+'</body>', 1)
        self.assertEqual(self.firefox_probe_results(page.encode()), [[]])

    @unittest.skipUnless(shutil.which('firefox'), 'Firefox is required for browser checks')
    def test_back_and_forward_defer_the_link_to_its_own_pending_save(self) -> None:
        self.use_legacy_change_index()
        _ = self.question()
        setup = r"""<script>
const sendProbe=fetch,finishSave=new Map();
history.scrollRestoration='manual';
window.setInterval=()=>0;
window.fetch=(url,options={})=>{
 if(options.method!=='POST') return sendProbe(url,options);
 if(String(url).endsWith('/confirm')) return Promise.resolve(Response.json({}));
 const key=new URLSearchParams(options.body).get('row');
 return new Promise(resolve=>finishSave.set(key,resolve));
};
</script>"""
        probe = r"""<script>
(async()=>{
 const failures=[];
 const content=document.querySelector('[data-review]');
 const row=key=>content.querySelector('[data-key="'+key+'"]');
 const fetchCard=fetch;
 window.fetch=(url,options)=>new URL(url,location.href).search==='?version=1'
  ? Promise.resolve(Response.json({version:content.dataset.version,facts:pageRefreshFacts()}))
  : fetchCard(url,options);
 const afterHash=step=>new Promise((resolve,reject)=>{
  const timeout=setTimeout(()=>reject(new Error('The history entry did not change during '+step+'.')),5000);
  addEventListener('hashchange',()=>{clearTimeout(timeout);resolve();},{once:true});
 });
 const item=()=>new URLSearchParams(location.hash.slice(1)).get('item');
 async function start(key,action){
  const changed=afterHash('link to '+key);location.hash=new URLSearchParams({item:key});await changed;
  const form=await readyReviewCard(row(key));
  form.elements.feedback.value='The saved words.';
  form.elements.feedback.dispatchEvent(new Event('input',{bubbles:true}));
  form.requestSubmit(form.querySelector('[value="'+action+'"]'));
  return form;
 }
 async function settle(key,form,response=Response.json({answer:'saved',words_saved:true,state:'Done'})){
  finishSave.get(key)(response);
  while(form.dataset.sending) await nextFrame();
 }
 const afterFades=async()=>{
  const fades=[...content.querySelectorAll('.record-motion-clip')].flatMap(node=>node.getAnimations());
  await Promise.allSettled(fades.map(animation=>animation.finished));
  await nextFrame(2);
 };
 try{
  if(document.readyState!=='complete') await new Promise(resolve=>addEventListener('load',resolve,{once:true}));
  frameElement.style.width='1280px';frameElement.style.height='820px';
  await nextFrame();
  const change='page-owner/C1',question=content.querySelector('[data-type="question"][data-list-item]').dataset.key;
  const changeForm=await start(change,'works'),questionForm=await start(question,'answer');
  const panel=recordFromDetail(questionForm).dataset.key;
  const clip=content.querySelector('[data-record-motion-key="'+CSS.escape(panel)+'"] .record-motion-clip')
   ?.closest('.record-motion-clip');
  const exit=clip?.getAnimations()[0];
  if(!exit) throw new Error('The Question must fade during the save.');
  exit.pause();exit.currentTime=exit.effect.getTiming().duration/2;
  const back=afterHash('Back');history.back();await back;
  if(item()!==change) failures.push('Back restores the pending Change link.');
  if(REFUSE_QUESTION){
   await settle(change,changeForm);
   if(!clip.isConnected || row(change)) throw new Error('The Change link must wait for the Question fade.');
   let returning;
   const animate=Element.prototype.animate;
   Element.prototype.animate=function(keyframes,options){
    const motion=animate.call(this,keyframes,options);
    if(this.classList.contains('record-motion-clip') && keyframes.at(-1).opacity===1){
     motion.pause();motion.currentTime=motion.effect.getTiming().duration/2;returning={clip:this,motion};
    }
    return motion;
   };
   await settle(question,questionForm,Response.json({reason:'Try again.'},{status:400}));
   Element.prototype.animate=animate;
   if(!returning) throw new Error('The refused Question must start a return fade.');
   if(!returning.clip.isConnected || row(change))
    failures.push('F007: The deferred Change link waits for the Question return fade.');
   if(returning.clip.isConnected) returning.motion.finish();
  }else{
   const forward=afterHash('Forward');history.forward();await forward;
   if(item()!==question) failures.push('Forward restores the pending Question link.');
   await settle(change,changeForm);
   if(!questionForm.dataset.sending || item()!==question)
    failures.push('The Change save leaves the Question link pending.');
   await settle(question,questionForm);
   if(!clip.isConnected || row(question))
    failures.push('The Question link waits for the fade after the save. Fade mounted: '+clip.isConnected+'.');
   exit.finish();
  }
  await afterFades();
  const linked=REFUSE_QUESTION ? change : question,target=row(linked);
   if(item()!==linked || target || content.querySelector('[data-missing-item]').hidden)
    failures.push('The restored link reports the completed item as unavailable after the fades.');
 }catch(error){failures.push(String(error));}
 await sendProbe('/results',{method:'POST',body:JSON.stringify(failures)});
})();
</script>"""
        page = browser_markup(self.root).replace('<head>', '<head>'+setup, 1)
        for refuse_question in (False, True):
            with self.subTest(refuse_question=refuse_question):
                script = probe.replace('REFUSE_QUESTION', json.dumps(refuse_question))
                self.assertEqual(self.firefox_probe_results(page.replace('</body>', script+'</body>', 1).encode()), [[]])

    @unittest.skipUnless(shutil.which('firefox'), 'Firefox is required for browser checks')
    def test_console_reload_preserves_show_and_an_explicit_link_opens_the_card(self) -> None:
        self.use_legacy_change_index()
        _ = change_review.record_verdict(self.fixture.review_list, 'C1', 'works',
                                         datetime.now(user_zone()).date(), self.fixture.production)
        review = browser_markup(self.root)
        pages = (console.ConsolePage('review', 'Review', 'inbox', 'Review',
                                     console.AvailablePage('/console/review.html')),)
        shell = console.render(pages, console.UnavailablePage()).decode()
        shell = shell.replace('</head>', '''<script>
const sendProbe=fetch;
window.fetch=(url,options)=>String(url)==='/results' ? sendProbe(url,options) :
 Promise.resolve(Response.json({available:true,count:0,entries:[],new:[]}));
</script></head>''', 1)
        probe = r"""<script>
(async()=>{
 const failures=[],stage=sessionStorage.getItem('console-reload');
 const frame=document.querySelector('iframe'),open='page-owner/C2',done='page-owner/C1';
 const explicit='/console/review.html?show=all&item='+encodeURIComponent(open);
 const row=key=>frame.contentDocument.querySelector('[data-key="'+key+'"]');
 const show=()=>frame.contentDocument.querySelector('[data-review]')?.dataset.show;
 const until=async (predicate,label)=>{
  const end=performance.now()+8000;
  while(!predicate()){
   if(performance.now()>end) throw new Error('Timed out waiting for '+label+'.');
   await nextFrame();
  }
 };
 try{
  if(!stage){
   sessionStorage.setItem('console-reload','linked');
   location.search=new URLSearchParams({'page':'review','at.review':explicit});return;
  }
  await until(()=>frame.contentWindow.history.state?.recordTable,'Review to load');
  if(stage==='linked'){
   if(show()!=='all' || !frame.contentWindow.recordIsOpen(row(open)) || row(done))
    failures.push('An explicit link opens the active Change under All and leaves the completed Change hidden.');
   frame.contentDocument.querySelector('[data-filter-row="show"] [data-filter-value="open"]').click();
   await until(()=>new URLSearchParams(location.search).get('at.review')==='/console/review.html'+
    frame.contentWindow.location.hash,'Console to record Open');
   sessionStorage.setItem('console-reload','reloaded');location.reload();return;
  }
  if(show()!=='open' || row(done)) failures.push('A Console reload keeps Open and hides the completed Change.');
 }catch(error){failures.push(String(error));}
 await fetch('/results',{method:'POST',body:JSON.stringify(failures)});
})();
</script>"""
        shell = shell.replace('</body>', '<script>'+NEXT_FRAME_SCRIPT+'</script>'+probe+'</body>', 1)
        review_html, shell_html = (json.dumps(page).replace('</', '<\\/') for page in (review, shell))
        router = f'<script>document.write(location.pathname.endsWith("review.html") ? {review_html} : {shell_html});</script>'
        self.assertEqual(self.firefox_probe_results(router.encode()), [[]])

    @unittest.skipUnless(shutil.which('firefox'), 'Firefox is required for browser checks')
    def test_links_keep_completed_changes_and_questions_hidden(self) -> None:
        self.use_legacy_change_index()
        _ = self.question()
        setup = r"""<script>
const nativeFetch=fetch;
let finishVerdict;
history.replaceState(null,'','#show=all');
window.setInterval=()=>0;
window.fetch=(url,options={})=>{
 if(options.method!=='POST') return nativeFetch(url,options);
 if(String(url).endsWith('/confirm')) return Promise.resolve(Response.json({}));
 const fields=new URLSearchParams(options.body);
 if(fields.get('row').startsWith('question/') && fields.get('outcome')==='answer')
  return Promise.resolve(Response.json({answer:'answered',words_saved:true,state:'Done'}));
 if(!['page-owner/C1','page-owner/C2'].includes(fields.get('row')) || fields.get('outcome')!=='works')
  throw new Error('The form did not submit a verdict for the expected Change.');
 const result=()=>Response.json({answer:'works',words_saved:true,state:'Done'});
 if(fields.get('row')==='page-owner/C1') return new Promise(resolve=>{finishVerdict=()=>resolve(result());});
 return Promise.resolve(result());
};
</script>"""
        probe = r"""<script>
(async()=>{
 const failures=[];
 const check=(ok,message)=>{if(!ok) failures.push(message);};
 const change=key=>document.querySelector('[data-key="'+key+'"]');
 const read=fetch;
 window.fetch=(url,options)=>new URL(url,location.href).search==='?version=1'
  ? Promise.resolve(Response.json({version:document.querySelector('[data-review]').dataset.version,facts:pageRefreshFacts()}))
  : read(url,options);
 const review=document.querySelector('[data-review]');
 const selectShow=value=>document.querySelector('[data-filter-row="show"] [data-filter-value="'+value+'"]').click();
 const selectedOwner=()=>filterControl.ownerId(document.querySelector('[data-filter-row="owner"] [data-filter-value][aria-pressed="true"]'));
 const follow=async(params,key='page-owner/C1')=>{
  const link=document.createElement('a');
  link.href='#'+new URLSearchParams({item:key,...params});
  link.textContent='Open review item';
  document.body.append(link);
  const navigated=new Promise(resolve=>addEventListener('hashchange',resolve,{once:true}));
  link.click();
  await navigated;
  link.remove();
  return change(key);
 };
 const savedForm=form=>new Promise(resolve=>{
  const observer=new MutationObserver(()=>{
   if(form.dataset.sending) return;
   observer.disconnect();resolve();
  });
  observer.observe(form,{attributes:true,attributeFilter:['data-sending']});
 });
 const expanded=(row,state)=>row?.dataset.state===state && !row.hidden && recordIsOpen(row);
 try{
  const owner=change('page-owner/C1').dataset.owner;
  document.querySelector('[data-filter-row="owner"] [data-filter-value="'+CSS.escape(staffChipValue(owner))+'"]').click();
  selectShow('open');
  if(selectedOwner()!==owner) document.querySelector('[data-filter-row="owner"] [data-filter-value="'+CSS.escape(staffChipValue(owner))+'"]').click();
  check(expanded(await follow({}),'Open') && review.dataset.show==='open' && selectedOwner()===owner,
   'F003: A bare link preserves the matching Show and Owner filters.');
  const jump=document.createElement('a');
  jump.dataset.recordJump='';
  review.append(jump);
  jump.href='#item=page-owner%2FC99';jump.click();
  const missing=document.querySelector('[data-record-link-notice]'),missingHash=location.hash;
  jump.href='#item=page-owner%2FC2';jump.click();
  jump.remove();
  check(expanded(change('page-owner/C2'),'Open') && missing.hidden,'A valid review link clears the notice.');
  const restored=new Promise(resolve=>addEventListener('hashchange',resolve,{once:true}));
  history.back();await restored;
  check(location.hash===missingHash && expanded(change('page-owner/C1'),'Open') &&
   !expanded(change('page-owner/C2'),'Open') && !missing.hidden &&
   missing.textContent==='This review is no longer on the Review page.',
   'Back restores the open review and the notice for the missing review.');
  change('page-owner/C1').querySelector('.list-toggle').click();

  for(const key of ['page-owner/C2','page-owner/C1']){
   const row=change(key);
   check(row && !row.hidden,key+' is visible before the save.');
   row.querySelector('.list-toggle').click();
   const form=await readyReviewCard(row);
   const saved=savedForm(form);
   form.requestSubmit(form.querySelector('button[value="works"]'));
   if(!form.dataset.sending) throw new Error('The save did not start for '+key+'.');
   if(key==='page-owner/C1'){
    const clip=document.querySelector('[data-record-motion-key="'+
     CSS.escape(row.dataset.key)+'"]')?.querySelector('.record-motion-clip');
    const exit=clip?.getAnimations()[0];
    if(!exit) throw new Error('The Change must fade during the save.');
    const midpoint=exit.effect.getTiming().duration/2;
    exit.pause();exit.currentTime=midpoint;
    await follow({show:'all',owner});
    finishVerdict();
    await saved;
    check(clip.isConnected && exit.currentTime===midpoint && !change(key),
     'The link waits for the fade after the save.');
    if(clip.isConnected){
     exit.finish();await exit.finished;
     await nextFrame();
    }
   }
   await saved;
   check(!form.querySelector('[data-send-status]').textContent,key+' saves without action status.');
   check(!change(key),'The save removes '+key+'.');
   if(key==='page-owner/C2'){
    const fades=[...review.querySelectorAll('.record-motion-clip')].flatMap(node=>node.getAnimations());
    await Promise.allSettled(fades.map(animation=>animation.finished));
   }
  }
  check(!change('page-owner/C1') && selectedOwner()===owner,
   'A link during a save keeps the completed Change hidden and preserves the owner.');
  check(!(await follow({show:'all'})) && review.dataset.show==='all',
   'A same-tab link cannot reopen the completed Change under All.');
  selectShow('open');
  check(!(await follow({show:'open'})) && review.dataset.show==='open',
   'A same-tab link cannot reopen the completed Change under Open.');
  check(!change('page-owner/C2'),'The other completed Change stays hidden.');

  const question=document.querySelector('[data-type="question"][data-list-item]');
  question.querySelector('.list-toggle').click();
  const answerForm=await readyReviewCard(question),answered=savedForm(answerForm);
  answerForm.elements.feedback.value='Use the wide layout.';
  answerForm.elements.feedback.dispatchEvent(new Event('input',{bubbles:true}));
  answerForm.requestSubmit(answerForm.querySelector('[value="answer"]'));
  if(!answerForm.dataset.sending) throw new Error('The Question save did not start.');
  await answered;
  selectShow('all');
  check(!(await follow({},question.dataset.key)) && review.dataset.show==='all',
   'A link cannot reopen the answered Question.');
 }catch(error){failures.push(String(error));}
 await nativeFetch('/results',{method:'POST',body:JSON.stringify(failures)});
})();</script>"""
        markup = browser_markup(self.root, show='all')
        page = markup.replace('<head>', '<head>'+setup, 1).replace('</body>', probe+'</body>', 1)
        with self.subTest(navigation='same tab'):
            self.assertEqual(self.firefox_probe_results(page.encode()), [[]])

        fixture = self.fixture
        _ = change_review.record_verdict(fixture.review_list, 'C1', 'works', datetime.now(user_zone()).date(),
                                         fixture.production)
        markup = browser_markup(self.root)
        initial_link = '<script>history.replaceState(null, "", "#show=open&item=page-owner%2FC1");</script>'
        initial_probe = r"""<script>
const review=document.querySelector('[data-review]'),row=review.querySelector('[data-key="page-owner/C1"]');
const hidden=!row && !review.querySelector('[data-missing-item]').hidden;
void fetch('/results',{method:'POST',body:JSON.stringify(hidden && review.dataset.show==='open' ? [] :
 ['F004: A fresh link reports that the completed Change is unavailable.'])});
</script>"""
        page = markup.replace('<head>', '<head>'+initial_link, 1).replace('</body>', initial_probe+'</body>', 1)
        with self.subTest(navigation='fresh load'):
            self.assertEqual(self.firefox_probe_results(page.encode()), [[]])

    @unittest.skipUnless(shutil.which('firefox'), 'Firefox is required for browser checks')
    def test_browser_filters_single_card_refresh_drafts_and_saved_row_removal(self) -> None:
        # A red shows the full step and page state; the default diff limit cut them at 644 characters.
        self.use_legacy_change_index()
        self.maxDiff = None
        question_key = self.question()
        question_item = next(item for item in review_items.read(self.root) if item.key == question_key)
        assert isinstance(question_item.source, review_items.QuestionSource)
        question_item.source.record.item['parts'] = update_registration.QuestionParts(
            ask='Which layout should the page use?',context='Choose a layout.',items=[],
            recommend='',choices=['Compact layout','Wide layout'])
        update_registration.write_question_record(question_item.source.record, assign_id=True)
        filed = self.investigation()
        _ = self.investigation(False, kind=investigation.InvestigationKind.BUG)
        for _ in range(3):
            done = self.investigation()
            _ = investigation.mark_read(done.owner, done.id)
        filed_key = review_items.investigation_record_key(filed)
        confirmed_answers = [
            exchange.answer.text
            for entry in list_page.records()
            for exchange in the_list.confirmed_exchanges(
                filed_key, list_destination.ListDestination(entry.keeper, entry.item.number), entry.item.filed_exchanges)
            if isinstance(exchange.answer, list_exchange.ExchangeAnswer)
        ]
        self.assertEqual(confirmed_answers, [filed.answer])
        _ = self.legacy_investigation(kind=InvestigationKind.BUG)
        snapshot = review_page.build_snapshot(self.root)
        source = browser_pages(snapshot, ('open',), track_refresh=True)['open']
        setup = r"""<script>
const nativeFetch=fetch, nativeTimeout=setTimeout, original=MARKUP;
window.setInterval=()=>0;window.clearInterval=()=>{};
window.refreshMarkup=original;
let heldBody;
window.transformFixtureBody=async(text,key)=>{
 if(heldBody?.key===key) await heldBody.ready;
 const panel=document.createElement('div');panel.innerHTML=text;
 if(key.startsWith('question/')){
  const form=panel.querySelector('form');form.elements.token.value+='-refreshed';
 }
 return panel.innerHTML;
};
window.refreshRequests=[];
window.posts=[];
let nextPost;
window.fetch=async(_url,options={})=>{
 if(String(_url).endsWith('/confirm')) return Response.json({});
 if(options.method==='POST'){
  const form=new URLSearchParams(options.body);
  window.posts.push(form);
  if(nextPost){const post=nextPost;nextPost=null;return post;}
  return Response.json({answer:'works',words_saved:Boolean(form.get('feedback').trim())});
 }
 window.refreshRequests.push(_url);return {ok:true,text:async()=>window.refreshMarkup};
};
</script>""".replace('MARKUP',json.dumps(source).replace('</','<\\/'))
        probe = r"""<script>
(async()=>{
 const failures=[],check=(ok,label)=>{if(!ok) failures.push(label);};
 const flush=()=>new Promise(resolve=>nativeTimeout(resolve,60));
 const rows=()=>[...document.querySelectorAll('[data-list-item]')];
 const shown=()=>rows().filter(row=>!row.hidden);
 const holdPost=()=>{
  let finish;nextPost=new Promise(resolve=>{finish=resolve;});
  return {save:()=>finish(Response.json({
     answer:'works',words_saved:Boolean(window.posts.at(-1).get('feedback').trim())})),
   refuse:reason=>finish(Response.json({reason},{status:400}))};
 };
 const visibleStatus=text=>[...document.querySelectorAll('[data-send-status],[data-hidden-action-status]')]
   .some(node=>node.textContent.includes(text) && node.getClientRects().length);
 const leavingNow=row=>!row.isConnected && Boolean(document.querySelector('[data-record-motion]'));
 const selectedOwner=(doc=document)=>doc.querySelector('[data-filter-row="owner"] [data-filter-value][aria-pressed="true"]');
 const choose=(id,value,event='change')=>{
  if(id==='list-owner'){document.querySelector('[data-filter-row="owner"] [data-filter-value="'+(value ? CSS.escape(staffChipValue(value)) : 'all')+'"]').click();return;}
  if(id==='list-show'){document.querySelector('[data-filter-row="show"] [data-filter-value="'+value+'"]').click();return;}
  const field=document.getElementById(id);field.value=value;field.dispatchEvent(new Event(event,{bubbles:true}));
 };
 const showValue=(doc=document)=>doc.querySelector('[data-filter-row="show"] [data-filter-value][aria-pressed="true"]').dataset.filterValue;
 WAIT_FOR_BROWSER_STATE
 const readyReviewCard=async row=>{
  const form=()=>recordDetails(row).querySelector('[data-review-form]');
  await until(form,'the open card '+row.dataset.key);
  return form();
 };
 try{
  await flush();
  check(shown().length===5 && shown().every(row=>row.dataset.state==='Open'),'Open includes only Open records');
  check(document.querySelector('[data-filter-row="show"] [data-filter-value="open"] b').textContent==='5',
    'F007: Open counts only Open records');
  check(!document.querySelector('[data-filter-row="show"] [data-filter-value="Validating"]'),
    'The Show row has no Validating chip.');
  check(document.querySelector('[data-filter-row="type"] [data-filter-value="question"]').hidden,
   'The legacy Question filter stays hidden under All.');
  choose('list-search','Q1','input');check(shown().length===1,'Search finds the legacy Question by ID.');
  choose('list-search','','input');
  const question=rows().find(row=>row.dataset.type==='question');question.querySelector('.list-toggle').click();await readyReviewCard(question);
  const change=rows().find(row=>row.dataset.type==='change');change.querySelector('.list-toggle').click();await readyReviewCard(change);
  check(!recordIsOpen(question),'only one card opens');
  question.querySelector('.list-toggle').click();await readyReviewCard(question);
  const picked=recordDetails(question).querySelector('input[name=choice]');picked.click();
  const draft=recordDetails(question).querySelector('textarea');draft.value='Keep this draft';draft.dispatchEvent(new Event('input'));
  draft.focus();draft.setSelectionRange(2,7,'backward');
  await showReview();
  const currentQuestion=()=>rows().find(row=>row.dataset.type==='question');
  await until(()=>recordDetails(currentQuestion())?.querySelector('[name="token"]')?.value.endsWith('-refreshed'),
   'the revised question');
  let fresh=currentQuestion();
  const refreshedDraft=recordDetails(fresh).querySelector('textarea');
  check(recordIsOpen(fresh) && refreshedDraft.value==='Keep this draft','Refresh keeps the card and draft.');
  check(document.activeElement===refreshedDraft && refreshedDraft.selectionStart===2 &&
    refreshedDraft.selectionEnd===7 && refreshedDraft.selectionDirection==='backward','refresh keeps focus and selection');
  check(recordDetails(fresh).querySelector('input[name=choice]:checked')?.value===picked.value,'F018: refresh keeps the selected choice');
  check(recordDetails(fresh).querySelector('form').elements.row.value===fresh.dataset.key &&
    recordDetails(fresh).querySelector('form').elements.token.value.endsWith('-refreshed'),'F018: refresh supplies the row and token');
  const [initialTarget,other]=rows().filter(row=>row.dataset.type==='change');
  const liveRow=key=>rows().find(row=>row.dataset.key===key);
  other.querySelector('.list-toggle').click();
  let otherForm=await readyReviewCard(other);
  let rejected=holdPost();
  otherForm.requestSubmit(otherForm.querySelector('[value="works"]'));
  check(leavingNow(other),'The row starts to leave before the response.');
  let releaseBody;
  heldBody={key:other.dataset.key,ready:new Promise(resolve=>{releaseBody=resolve;})};
  let refreshed=nextSaveRefresh();rejected.refuse('Fixture older refusal');await refreshed;
  const returnedOther=liveRow(other.dataset.key);
  otherForm=await readyReviewCard(returnedOther);
  const retainedWorks=otherForm.querySelector('[value="works"]');
  check(retainedWorks.disabled && !otherForm.elements.feedback.disabled,
   'During refresh the retained form disables actions and keeps the draft editable.');
  const postCount=posts.length;
  retainedWorks.click();
  check(posts.length===postCount,'Clicking the disabled action sends no request.');
  releaseBody();heldBody=null;
  const works=()=>recordDetails(returnedOther).querySelector('[value="works"]:enabled:not([aria-disabled="true"])');
  await until(works,'the actions in the returned card');
  check(visibleStatus('Fixture older refusal'),'A refused row shows the reason.');
  rejected=holdPost();works().click();
  refreshed=nextSaveRefresh();rejected.refuse('Fixture newer refusal');await refreshed;
  check(!visibleStatus('Fixture older refusal'),'A later refusal replaces the previous reason.');
  const targetKey=initialTarget.dataset.key;
  liveRow(targetKey).querySelector('.list-toggle').click();
  await until(()=>recordDetails(liveRow(targetKey))?.querySelector('[data-review-form]'),
   'the target Change body');
  const target=liveRow(targetKey);
  const form=recordDetails(target).querySelector('form'),savedResponse=holdPost();
  form.requestSubmit(form.querySelector('[value="works"]'));
  check(leavingNow(target),'A save starts the departure before the response.');
  refreshed=nextSaveRefresh();savedResponse.save();
  await flush();
  check(!form.querySelector('[data-send-status]').textContent,'The saved row shows no action status.');
  const status=document.querySelector('[data-hidden-action-status]');
  check(status.hidden && !status.textContent,'The hidden row leaves no action status.');
  check(!visibleStatus('Fixture newer refusal'),'saving another card clears the failure notice');
  await refreshed;
  check(target.hidden,'the saved row leaves the view');
  check(status.hidden && !status.textContent,'The animation leaves no action status.');
  check(document.querySelector('[data-filter-row="show"] [data-filter-value="open"] b').textContent==='4','the count excludes the saved row');
  check(rows().every(row=>!recordIsOpen(row)),'no next card opens');
  choose('list-show','all');
  const allTarget=rows().find(row=>row.dataset.type==='change' && row!==target);allTarget.querySelector('.list-toggle').click();await readyReviewCard(allTarget);
  const allForm=recordDetails(allTarget).querySelector('form');
  refreshed=nextSaveRefresh();allForm.requestSubmit(allForm.querySelector('[value="works"]'));await refreshed;
  check(allTarget.hidden,'F010: the saved row leaves All');
  location.hash=new URLSearchParams({item:target.dataset.key});await flush();
  const reopened=liveRow(target.dataset.key);
  check(!reopened, 'A same-tab link keeps the completed Change hidden.');
  check(!liveRow(allTarget.dataset.key),'F010: the unlinked saved Change stays hidden in All.');
  const reloaded=document.createElement('iframe');reloaded.src='/console/review.html#'+new URLSearchParams({item:target.dataset.key});
  const reloadComplete=new Promise(resolve=>reloaded.addEventListener('load',resolve,{once:true}));document.body.append(reloaded);await reloadComplete;
  const linkedTarget=reloaded.contentDocument.querySelector('[data-key="'+target.dataset.key+'"]');
  check(linkedTarget.dataset.state==='Open' && !linkedTarget.hidden && recordIsOpen(linkedTarget),
   'The fixture still shows the Change as Open on a fresh load.');
  check(showValue(reloaded.contentDocument)==='open' && filterControl.ownerId(selectedOwner(reloaded.contentDocument))==='' &&
    reloaded.contentDocument.getElementById('list-search').value==='','A bare link keeps the default filters for an Open Change.');
  reloaded.remove();
  const retained={item:fresh.dataset.key,type:'question',owner:fresh.dataset.owner,show:'open',q:'Q1',sort:'Age',dir:'desc'};
  location.hash=new URLSearchParams(retained);await flush();
  fresh=rows().find(row=>row.dataset.type==='question');
  check(filterControl.ownerId(selectedOwner())===retained.owner && showValue()==='open' &&
    document.getElementById('list-search').value==='Q1' && document.querySelector('[data-filter-row="type"] [data-filter-value="question"]').getAttribute('aria-pressed')==='true',
    'F014: restore the filters with an open row');
  check(!fresh.hidden && recordIsOpen(fresh),'F014: restore the open row');
  check(document.querySelector('[data-sort="5"]').parentElement.getAttribute('aria-sort')==='descending','F014: restore the sort');

  const legacy=document.createElement('iframe');
  legacy.src='/console/changes.html?type=questions#'+new URLSearchParams({showrunner:'page-owner',show:'Waiting',q:'layout',sort:'Age',dir:'desc'});
  const loaded=new Promise(resolve=>legacy.addEventListener('load',resolve,{once:true}));document.body.append(legacy);await loaded;
  await flush();await flush();
  const restored=legacy.contentDocument;
  check(filterControl.ownerId(selectedOwner(restored))===fresh.dataset.owner &&
    selectedOwner(restored).textContent==='page-owner 1' && showValue(restored)==='open' &&
    restored.getElementById('list-search').value==='layout' && restored.querySelector('[data-filter-row="type"] [data-filter-value="question"]').getAttribute('aria-pressed')==='true',
    'F012: a legacy link selects Open and retains the other filters.');
  check(restored.querySelector('[data-sort="5"]').parentElement.getAttribute('aria-sort')==='descending','F012: the legacy link keeps its sort');
  legacy.remove();

  if(innerWidth<960) check(getComputedStyle(shown()[0]).display==='block','phone rows are cards');
  document.querySelector('[data-filter-row="type"] [data-filter-value="all"]').click();choose('list-search','','input');
  const laterRow=shown().find(row=>row.dataset.type==='bug' && row.dataset.state==='Open');
  laterRow.querySelector('.list-toggle').click();await readyReviewCard(laterRow);
  const laterCount=Number(document.querySelector('[data-filter-row="show"] [data-filter-value="open"] b').textContent);
  const laterToggle=recordDetails(laterRow).querySelector('[data-later-toggle]'),laterMenu=recordDetails(laterRow).querySelector('[data-later-menu]');
  const menuNow=Date.now;Date.now=()=>Date.parse('2026-11-23T04:53:00Z');
  laterToggle.click();
  Date.now=menuNow;
  const menuItems=()=>[...laterMenu.querySelectorAll('[role=menuitem]')].filter(item=>!item.hidden);
  const presetTime=name=>laterMenu.querySelector('[data-later-preset="'+name+'"] small').textContent;
  check(!laterMenu.hidden && laterToggle.getAttribute('aria-expanded')==='true' && document.activeElement===menuItems()[0],
    'Later opens its menu with the first preset in focus');
  check(presetTime('soon')==='' && presetTime('morning')==='09:00' &&
    presetTime('week')==='Mon 09:00','Later shows relative choices without dates');
  menuItems()[0].dispatchEvent(new KeyboardEvent('keydown',{key:'ArrowUp',bubbles:true}));
  check(document.activeElement===menuItems().at(-1),'ArrowUp moves from the first item to the last');
  menuItems().at(-1).dispatchEvent(new KeyboardEvent('keydown',{key:'ArrowDown',bubbles:true}));
  check(document.activeElement===menuItems()[0],'ArrowDown moves from the last item to the first');
  dispatchEvent(new MessageEvent('message',{source:parent,origin:location.origin,data:'console-shown'}));await flush();
  check(laterRow.isConnected && !laterMenu.hidden,'an open Later menu holds the page refresh');
  const chooserDraft=recordDetails(laterRow).querySelector('[name="later"]');chooserDraft.value='';
  chooserDraft.dispatchEvent(new Event('input',{bubbles:true}));
  const chooserNow=Date.now;Date.now=()=>Date.parse('2026-11-30T15:00:00Z');
  laterMenu.querySelector('[data-later-choose]').click();
  const calendar=laterMenu.querySelector('[role=grid]'),timeField=laterMenu.querySelector('[data-later-time]');
  check(!laterMenu.querySelector('[data-later-custom]').hidden && document.activeElement===calendar?.querySelector('[tabindex="0"]'),
    'Pick a date shows the calendar with the selected day in focus');
  const times=document.getElementById(timeField.getAttribute('aria-controls'));
  check([...times.children].slice(0,3).map(option=>option.textContent).join()==='10:15,10:30,10:45',
    'The time list starts at the next quarter hour');
  const chooserChecks=['the grid opens on tomorrow in the user zone','arrows move the selected day across months',
    'a past day cannot be picked','Save is disabled for a time before now','the summary shows the selected wall time',
    'the chooser fits within the menu and viewport'];
  let submitter='';const watch=event=>{submitter=event.submitter.value;event.preventDefault();event.stopImmediatePropagation();};
  recordDetails(laterRow).querySelector('form').addEventListener('submit',watch,{capture:true});
  if(calendar){
   const wall=()=>recordDetails(laterRow).querySelector('[name="later"]').value;
   const selected=()=>calendar.querySelector('[tabindex="0"]');
   check(wall()==='2026-12-01T09:00' && timeField.value==='09:00',chooserChecks[0]);
   selected().dispatchEvent(new KeyboardEvent('keydown',{key:'ArrowLeft',bubbles:true,cancelable:true}));
   check(wall()==='2026-11-30T09:00' && laterMenu.querySelector('[data-later-month]').textContent==='November 2026',chooserChecks[1]);
   const past=calendar.querySelector('[data-date="2026-11-29"]');past.click();
   check(past.disabled && wall()==='2026-11-30T09:00',chooserChecks[2]);
   check(laterMenu.querySelector('[value="later"]').disabled,chooserChecks[3]);
   selected().dispatchEvent(new KeyboardEvent('keydown',{key:'ArrowRight',bubbles:true,cancelable:true}));
   selected().dispatchEvent(new KeyboardEvent('keydown',{key:'ArrowDown',bubbles:true,cancelable:true}));
   check(wall()==='2026-12-08T09:00','ArrowDown moves the selected day by one week');
   selected().dispatchEvent(new KeyboardEvent('keydown',{key:'ArrowUp',bubbles:true,cancelable:true}));
   timeField.value='10:15';timeField.dispatchEvent(new Event('input',{bubbles:true}));
   check(wall()==='2026-12-01T10:15' && laterMenu.querySelector('[data-later-summary]').textContent==='Hides until Tue 1 Dec 10:15',chooserChecks[4]);
   const box=laterMenu.getBoundingClientRect(),grid=calendar.getBoundingClientRect();
   check(box.left>=0 && box.right<=innerWidth && grid.left>=box.left && grid.right<=box.right,chooserChecks[5]);
   selected().dispatchEvent(new KeyboardEvent('keydown',{key:'Enter',bubbles:true,cancelable:true}));
  }else{
   chooserChecks.forEach(label=>check(false,label));
   check(false,'ArrowDown moves the selected day by one week');
   document.activeElement.value='2099-01-01T09:00';
   document.activeElement.dispatchEvent(new KeyboardEvent('keydown',{key:'Enter',bubbles:true,cancelable:true}));
  }
  recordDetails(laterRow).querySelector('form').removeEventListener('submit',watch,{capture:true});
  check(submitter==='later','Enter in the chooser saves it as Later');
  document.activeElement.dispatchEvent(new KeyboardEvent('keydown',{key:'Escape',bubbles:true}));
  check(laterMenu.hidden && laterMenu.querySelector('[data-later-custom]').hidden && document.activeElement===laterToggle,
    'Escape closes the menu and returns focus to Later');
  laterToggle.click();
  // The Review card is a modal dialog, so the focus goes to a field in the card outside the Later menu.
  const outside=[...recordDetails(laterRow).querySelectorAll('textarea,input[type=text]')]
   .find(field=>!laterMenu.contains(field) && field.getClientRects().length),previous=document.activeElement;
  outside.focus();
  // Firefox screenshot mode moves focus without sending focus events.
  if(!document.hasFocus()) previous.dispatchEvent(new FocusEvent('focusout',{bubbles:true,relatedTarget:outside}));
  check(laterMenu.hidden && document.activeElement===outside && !dateTimePickerOpen(laterRow),
    'Focus outside Later closes the menu and releases the refresh hold');
  Date.now=()=>Date.parse('2026-11-23T04:59:00Z');
  laterToggle.click();
  const week=laterMenu.querySelector('[data-later-preset="week"]'),laterPosts=window.posts.length;
  check(presetTime('week')==='Mon 09:00','The relative choice shows Monday at 09:00 before midnight');
  Date.now=()=>Date.parse('2026-11-23T05:01:00Z');
  const laterResponse=holdPost();
  week.click();
  check(laterMenu.hidden && window.posts.length===laterPosts+1,'One click after midnight submits Later');
  // The clock runs on from the fixture night, so the Monday deadline stays ahead on any real date.
  const laterClicked=chooserNow();Date.now=()=>Date.parse('2026-11-23T05:01:00Z')+chooserNow()-laterClicked;
  check(leavingNow(laterRow),'Later starts the departure before the response');
  check(document.querySelector('[data-filter-row="show"] [data-filter-value="open"] b').textContent===String(laterCount-1) &&
    filterControl.ownerId(selectedOwner())===retained.owner,'Later updates the count and keeps the owner while the request runs');
  refreshed=nextSaveRefresh();laterResponse.save();await refreshed;
  check(window.posts.at(-1).get('outcome')==='later' && window.posts.at(-1).get('later')==='2026-11-30T14:00:00.000Z',
    'The first click sends the deadline for the new day');
  check(laterRow.hidden,'Later removes the Bug from the page');
  check(document.querySelector('[data-filter-row="show"] [data-filter-value="open"] b').textContent===String(laterCount-1),'Later removes the Bug from the filtered count');
  const nativeNow=Date.now;Date.now=()=>new Date('2099-01-01T09:00').getTime()+1000;
  await showReview();
  let returned=rows().find(row=>row.dataset.key===laterRow.dataset.key);
  check(!returned.hidden && returned.dataset.state==='Open','Later returns the Bug with its original state');
  Date.now=nativeNow;
  returned.querySelector('.list-toggle').click();await readyReviewCard(returned);
  const answerForm=recordDetails(returned).querySelector('form');
  check(answerForm.elements.feedback.value==='' && answerForm.elements.later.value==='',
    'F081: a successful save and unmount discard the submitted draft.');
  answerForm.elements.later.value='';
  answerForm.requestSubmit(answerForm.querySelector('[value="later"]'));await flush();
  refreshed=nextSaveRefresh();answerForm.requestSubmit(answerForm.querySelector('[value="read"]'));await flush();
  check(!answerForm.querySelector('[data-send-status]').textContent,
    'F023: Read leaves no action status after an empty Later.');
  await refreshed;
  choose('list-show','open');choose('list-search','','input');choose('list-owner','');
  document.querySelector('[data-filter-row="type"] [data-filter-value="all"]').click();
  const pending=rows().find(row=>row.dataset.number==='page-owner/c3'),pendingKey=pending.dataset.key;
  pending.querySelector('.list-toggle').click();await readyReviewCard(pending);
  const pendingForm=recordDetails(pending).querySelector('form');pendingForm.elements.feedback.value='Wait for a new answer.';
  pendingForm.elements.feedback.dispatchEvent(new Event('input',{bubbles:true}));
  const initialCount=Number(document.querySelector('[data-filter-row="show"] [data-filter-value="open"] b').textContent);
  const questionResponse=holdPost();
  pendingForm.requestSubmit(pendingForm.querySelector('[value="question"]'));
  check(window.posts.at(-1).get('outcome')==='question' && !pending.isConnected &&
    Number(document.querySelector('[data-filter-row="show"] [data-filter-value="open"] b').textContent)===initialCount-1,
    'Ask question removes the row and updates the count before the response');
  const heldRefresh=showReview().then(()=>false,error=>error.message==='The requested Review refresh did not apply.');
  refreshed=nextSaveRefresh();questionResponse.save();await refreshed;
  check(await heldRefresh,'A later save refresh does not satisfy the refresh that the pending save held.');
  const sent=liveRow(pendingKey);
  if(recordIsOpen(sent)) sent.querySelector('.list-toggle').click();
  const revision=pending.dataset.updated;
  for(const [state,updated,revealed] of [
    ['Open',revision,false],['Validating',revision,false],
    ['Validating','2099-02-01T09:00:00+00:00',false],['Open','2099-02-01T10:00:00+00:00',true]]){
   const update=new DOMParser().parseFromString(original,'text/html');
   const payload=update.querySelector('[data-review-index]'),entries=JSON.parse(payload.textContent);
   const entry=entries.r.find(entry=>entry[0]===pendingKey);entry[6]=['Open','Waiting','Validating'].indexOf(state);entry[8]=updated;
   payload.textContent=JSON.stringify(entries);
   window.refreshMarkup=update.documentElement.outerHTML;
   await showReview();
   const shownPending=rows().find(row=>row.dataset.key===pendingKey);
   check(Boolean(shownPending && !shownPending.hidden)===revealed,'F021: state and revision control return for '+state+' '+updated);
   check(Number(document.querySelector('[data-filter-row="show"] [data-filter-value="open"] b').textContent)===initialCount-(revealed?0:1),
     'F021: only the new Open response restores the count');
  }
  const beforeShowRequests=window.refreshRequests.length;
  choose('list-show','all');await flush();await flush();
  check(document.querySelector('[data-filter-row="show"] [data-filter-value="all"] b').textContent==='3' &&
    rows().every(row=>row.dataset.state!=='Done'),
    'All excludes completed records, saved verdicts and the saved answer.');
  check(window.refreshRequests.length===beforeShowRequests,
    'the Show chips select rows without a request');
  await showReview();
  check(new URL(window.refreshRequests.at(-1),location.href).searchParams.has('version') &&
    showValue()==='all','the refresh keeps the selected Show view');
 }catch(error){failures.push(String(error));}
 await nativeFetch('/results',{method:'POST',body:JSON.stringify(failures)});
})();</script>"""
        probe = probe.replace('WAIT_FOR_BROWSER_STATE', WAIT_FOR_BROWSER_STATE)
        body = source.replace('<head>', '<head>'+setup, 1).replace('</body>', probe+'</body>').encode()
        legacy_pages = {show: snapshot.render(show=show) for show, _ in review_page.SHOWS}
        for width in (1440, 390):
            with self.subTest(width=width):
                self.assertEqual(self.firefox_probe_results(body, width=width, legacy_pages=legacy_pages), [[]])

    @unittest.skipUnless(shutil.which('firefox'), 'Firefox is required for browser checks')
    def test_later_focus_moves_to_the_calendar_when_previous_month_disables(self) -> None:
        _ = self.legacy_investigation(kind=InvestigationKind.BUG)
        with patch.dict(os.environ, {'USER_ZONE': 'UTC'}):
            source = browser_markup(self.root)
        setup = r"""<script>
window.setInterval=()=>0;
Date.now=()=>Date.parse('2026-11-30T15:00:00Z');
</script>"""
        probe = r"""<script>
(async()=>{
 const failures=[],check=(ok,label)=>{if(!ok) failures.push(label);};
 try{
  const row=document.querySelector('[data-type="bug"]');
  row.querySelector('.list-toggle').click();
  const form=await readyReviewCard(row);
  form.querySelector('[data-later-toggle]').click();
  const menu=form.querySelector('[data-later-menu]');
  const originalWidth=menu.offsetWidth;
  menu.querySelector('[data-later-preset="week"] small').textContent='Wednesday at 09:00';
  check(menu.offsetWidth>originalWidth,'A longer preset makes Later wider.');
  form.querySelector('[data-later-choose]').click();
  const bounds=menu.getBoundingClientRect();
  check(bounds.left>=0 && bounds.right<=document.documentElement.clientWidth,
   'The Later picker fits inside the viewport: '+JSON.stringify(bounds));
  const previous=form.querySelector('[data-later-month-step="-1"]');
  const grid=form.querySelector('[data-later-grid]');
  previous.focus();
  check(document.activeElement===previous,'Previous month has focus in December');
  previous.click();
  const day=grid.querySelector('button:not(:disabled)[tabindex="0"]');
  check(previous.disabled && day?.dataset.date==='2026-11-30','November has an enabled day');
  check(document.activeElement===day,'Focus moves from Previous month to the enabled day');
 }catch(error){failures.push(String(error));}
 await fetch('/results',{method:'POST',body:JSON.stringify(failures)});
})();</script>"""
        markup = source.replace('<head>', '<head>'+setup, 1).replace('</body>', probe+'</body>')
        for width in (1440, 390):
            with self.subTest(width=width):
                self.assertEqual(self.firefox_probe_results(markup.encode(), width=width), [[]])

    @unittest.skipUnless(shutil.which('firefox'), 'Firefox is required for browser checks')
    def test_later_time_displays_and_saves_24_hour_time(self) -> None:
        _ = self.legacy_investigation(kind=InvestigationKind.BUG)
        with patch.dict(os.environ, {'USER_ZONE': 'UTC'}):
            source = browser_markup(self.root)
        setup = r"""<script>
const nativeFetch=fetch,posts=[];
window.setInterval=()=>0;
Date.now=()=>Date.parse('2026-11-30T15:00:00Z');
window.fetch=async(_url,options={})=>{
 if(options.method==='POST') posts.push(new URLSearchParams(options.body));
 return Response.json({answer:'later',words_saved:false});
};
</script>"""
        probe = r"""<script>
(async()=>{
 const failures=[],check=(ok,label)=>{if(!ok) failures.push(label);};
 try{
  const row=document.querySelector('[data-type="bug"]');
  row.querySelector('.list-toggle').click();await readyReviewCard(row);
  const form=recordDetails(row).querySelector('form');
  const field=form.querySelector('[data-later-time]'),save=form.querySelector('[value="later"]');
  form.elements.later.value='2026-12-01T17:30';
  form.querySelector('[data-later-toggle]').click();form.querySelector('[data-later-choose]').click();
  check(field.type==='text' && field.value==='17:30',
   'The 17:30 draft shows 17:30 without AM or PM (input type: '+field.type+')');
  const key=name=>field.dispatchEvent(new KeyboardEvent('keydown',{key:name,bubbles:true,cancelable:true}));
  const type=value=>{field.value=value;field.dispatchEvent(new Event('input',{bubbles:true}));};
  const times=form.querySelector('[data-later-times]'),menu=form.querySelector('[data-later-menu]');
  check(field.getAttribute('aria-controls')===times.id && times.hidden && !field.form,
   'Time controls the suggestion list and has no implicit form action');
  field.focus();
  key('ArrowDown');
  for(const name of ['ArrowLeft','ArrowRight','Home','End','Tab']){
   check(key(name) && field.value==='17:30' && form.elements.later.value==='2026-12-01T17:30',
    'The page leaves '+name+' to the browser and keeps the draft');
  }
  key('Escape');
  check(times.hidden && !menu.hidden && !posts.length,'Escape closes only the suggestion list');
  key('ArrowDown');key('Enter');
  check(times.hidden && !menu.hidden && field.value==='15:15' && !posts.length,
   'Enter accepts the active suggestion without saving the draft');
  for(const value of ['9:00','0900','09:00']){
   field.focus();type(value);
   check(field.getAttribute('aria-invalid')==='false' && !save.disabled &&
    form.elements.later.value==='2026-12-01T09:00','The draft accepts '+value);
   field.dispatchEvent(new FocusEvent('blur'));
   check(field.value==='09:00','Blur shows 09:00 for '+value);
  }
  field.focus();
  for(const value of ['','24:00','12:60','9:00 AM','17:30:00']){
   type(value);key('Enter');
   check(field.getAttribute('aria-invalid')==='true' && save.disabled && !form.elements.later.value && !posts.length,
    'An invalid time disables Save: '+JSON.stringify(value));
  }
  const error=document.createElement('span');error.style.color='var(--error)';form.append(error);
  const errorColor=getComputedStyle(error).color,style=getComputedStyle(field);
  check(style.color===errorColor && style.borderTopColor===errorColor,'An invalid time uses the console error color');
  type('1730');
  save.focus();
  if(!document.hasFocus()) field.dispatchEvent(new FocusEvent('blur',{relatedTarget:save}));
  check(field.value==='17:30' && field.getAttribute('aria-invalid')==='false' && !save.disabled && !posts.length,
   'Moving from Time to Save formats 17:30 and enables Save');
  field.focus();key('Enter');
  check(posts.length===1 && posts[0].get('later')==='2026-12-01T17:30:00.000Z',
   'Enter in Time sends T17:30 in UTC when the list is closed');
 }catch(error){failures.push(String(error));}
 await nativeFetch('/results',{method:'POST',body:JSON.stringify(failures)});
})();</script>"""
        markup = source.replace('<head>', '<head>'+setup, 1).replace('</body>', probe+'</body>')
        self.assertEqual(self.firefox_probe_results(markup.encode()), [[]])

    @unittest.skipUnless(shutil.which('firefox'), 'Firefox is required for browser checks')
    def test_later_retains_drafts_and_resolves_daylight_saving_times(self) -> None:
        _ = self.legacy_investigation(kind=InvestigationKind.BUG)
        with patch.dict(os.environ, {'USER_ZONE': 'America/New_York'}):
            source = browser_markup(self.root)
        setup = r"""<script>
const nativeFetch=fetch,nativeTimeout=setTimeout;
window.setInterval=()=>0;window.clearInterval=()=>{};
window.posts=[];
window.fetch=async(_url,options={})=>{
 if(options.method==='POST'){
  window.posts.push(new URLSearchParams(options.body));return Response.json({answer:'later',words_saved:false});
 }
 return {ok:true,text:async()=>MARKUP};
};
Date.now=()=>Date.parse(SCENARIO==='gap' ? '2027-03-13T15:00:00Z' :
 SCENARIO==='repeat' ? '2027-11-06T14:00:00Z' : '2026-11-30T15:00:00Z');
</script>""".replace('MARKUP', json.dumps(source).replace('</', '<\\/'))
        probe = r"""<script>
(async()=>{
 const failures=[],check=(ok,label)=>{if(!ok) failures.push(label);};
 const flush=()=>new Promise(resolve=>nativeTimeout(resolve,60));
 const form=()=>recordDetails(document.querySelector('[data-type="bug"]')).querySelector('[data-review-form]');
 const open=()=>{form().querySelector('[data-later-toggle]').click();form().querySelector('[data-later-choose]').click();};
 const close=()=>form().querySelector('[data-later-grid] [tabindex="0"]')
  .dispatchEvent(new KeyboardEvent('keydown',{key:'Escape',bubbles:true}));
 const time=value=>{const field=form().querySelector('[data-later-time]');field.value=value;field.dispatchEvent(new Event('input',{bubbles:true}));};
 const selected=()=>form().querySelector('[role=grid] [aria-selected="true"]')?.dataset.date;
 try{
  const row=document.querySelector('[data-type="bug"]');row.querySelector('.list-toggle').click();await readyReviewCard(row);
  check(document.querySelector('[data-review]').dataset.zone==='America/New_York','the fixture sets America/New_York');
  if(SCENARIO==='draft'){
   open();
   form().querySelector('[role=grid] [tabindex="0"]').dispatchEvent(new KeyboardEvent('keydown',{key:'ArrowRight',bubbles:true,cancelable:true}));
   time('10:15');close();open();
   check(form().elements.later.value==='2026-12-02T10:15' && selected()==='2026-12-02' &&
    form().querySelector('[data-later-time]').value==='10:15','F004: Escape and reopen retain the selected day and time');
   time('11:45');
   const restored=form().elements.later.value;
   close();
   dispatchEvent(new MessageEvent('message',{source:parent,origin:location.origin,data:'console-shown'}));await flush();await flush();
   await readyReviewCard(document.querySelector('[data-type="bug"]'));
   check(form().elements.later.value===restored,'F004: refresh restores the Later draft');
   open();
   check(form().elements.later.value===restored && selected()===restored.slice(0,10) &&
    form().querySelector('[data-later-time]').value==='11:45','F004: opening the chooser retains the restored draft');
  }else{
   const gap=SCENARIO==='gap',clock=gap ? '02:30' : '01:30';
   const expected=gap ? '2027-03-14T07:30:00.000Z' : '2027-11-07T05:30:00.000Z';
   const content=document.querySelector('[data-review]'),settings=JSON.parse(content.dataset.later);
   settings.morning=gap ? 150 : 90;content.dataset.later=JSON.stringify(settings);
   form().querySelector('[data-later-toggle]').click();
   const preset=form().querySelector('[data-later-preset="morning"]');
   const at=parkPresetTime(preset.dataset.laterPreset,Date.now(),content.dataset.zone,settings);
   check(new Date(at).toISOString()===expected,'F005: '+SCENARIO+' preset resolves at activation');
   form().querySelector('[data-later-choose]').click();time(clock);
   check(form().querySelector('[data-later-summary]').textContent===
    (gap ? 'Hides until Sun 14 Mar 03:30' : 'Hides until Sun 7 Nov 01:30'),
    'F005: '+SCENARIO+' summary shows the saved instant');
   form().requestSubmit(form().querySelector('[value="later"]'));await flush();
   const save=window.posts.findLast(post=>post.get('outcome')==='later');
   check(save?.get('later')===expected,'F005: '+SCENARIO+' Save sends the compatible instant');
  }
 }catch(error){failures.push(String(error));}
 await nativeFetch('/results',{method:'POST',body:JSON.stringify(failures)});
})();</script>"""
        for scenario in ('draft', 'gap', 'repeat'):
            with self.subTest(scenario=scenario):
                page = source.replace('<head>', '<head>'+setup, 1).replace('</body>', probe+'</body>')
                body = page.replace('SCENARIO', json.dumps(scenario)).encode()
                self.assertEqual(self.firefox_probe_results(body, width=1440), [[]])

    @unittest.skipUnless(shutil.which('firefox'), 'Firefox is required for browser checks')
    def test_later_chooser_validates_restored_drafts(self) -> None:
        _ = self.legacy_investigation(kind=InvestigationKind.BUG)
        with patch.dict(os.environ, {'USER_ZONE': 'UTC'}):
            source = browser_markup(self.root)
        setup = r"""<script>
const nativeFetch=fetch;
window.setInterval=()=>0;
Date.now=()=>Date.parse('2026-11-30T15:00:00Z');
window.fetch=async()=>({headers:new Headers(),ok:true,text:async()=>MARKUP});
</script>""".replace('MARKUP', json.dumps(source).replace('</', '<\\/'))
        probe = r"""<script>
(async()=>{
 const failures=[],errors=[],check=(ok,label)=>{if(!ok) failures.push(label);};
 const row=()=>document.querySelector('[data-type="bug"]');
 addEventListener('error',event=>errors.push(event.error?.name || event.message));
 try{
  row().querySelector('.list-toggle').click();await readyReviewCard(row());
  const fallback='2026-12-01T09:00';
  for(const [draft,expected] of [
   ['2026-12-08T7',fallback],['2026-12-08T24:00',fallback],['2026-12-08T23:60',fallback],
   ['2026-12-08T',fallback],['2027-02-29T09:00',fallback],['2026-12-08T1730','2026-12-08T17:30']
  ]){
   const original=row(),version=original.dataset.bodyVersion;
   const wall=recordDetails(original).querySelector('[name="later"]');
   wall.value=draft;wall.dispatchEvent(new Event('input',{bubbles:true}));
   dispatchEvent(new MessageEvent('message',{source:parent,origin:location.origin,data:'console-shown'}));
   const end=performance.now()+8000;
   while(row().dataset.bodyLoaded!=='true' || row().dataset.bodyVersion===version){
    if(performance.now()>end) throw new Error('The card did not refresh.');
    await nextFrame();
   }
   const current=row(),form=await readyReviewCard(current);
   check(form===wall.form,'Refresh keeps the Later form.');
   check(current!==original && form.elements.later.value===draft,'Refresh restores '+draft);
   const toggle=form.querySelector('[data-later-toggle]'),chooser=form.querySelector('[data-later-custom]');
   toggle.click();form.querySelector('[data-later-choose]').click();
   const selected=chooser.querySelector('[aria-selected="true"]')?.dataset.date;
   const field=chooser.querySelector('[data-later-time]'),save=chooser.querySelector('[value="later"]');
   check(!errors.length,'Opening '+draft+' raises '+errors.join(', '));errors.length=0;
   check(!chooser.hidden && selected===expected.slice(0,10) && field.value===expected.slice(11) &&
    form.elements.later.value===expected && !save.disabled,'Opening '+draft+' selects '+expected);
   toggle.click();
  }
 }catch(error){failures.push(String(error));}
 await nativeFetch('/results',{method:'POST',body:JSON.stringify(failures)});
})();</script>"""
        markup = source.replace('<head>', '<head>'+setup, 1).replace('</body>', probe+'</body>')
        self.assertEqual(self.firefox_probe_results(markup.encode()), [[]])

    @unittest.skipUnless(shutil.which('firefox'), 'Firefox is required for browser checks')
    def test_browser_review_draws_the_same_body_as_the_single_card(self) -> None:
        self.use_legacy_change_index()
        key = 'page-owner/C1'
        snapshot = review_page.build_snapshot(self.root)
        single = snapshot.body(key, view=review_page.ReviewBodyView.CARD).decode()
        probe = r"""<script>
(async()=>{
 const failures=[];
 try{
  const row=document.querySelector('[data-key="page-owner/C1"]');
  row.querySelector('.list-toggle').click();
  const form=await readyReviewCard(row);
  const template=new DOMParser().parseFromString(SINGLE,'text/html').querySelector('[data-card-body]');
  const rendered=recordDetails(row).cloneNode(true);
  // The picker adds the suggestion list ID when it binds the form.
  rendered.querySelector('[data-later-time]').removeAttribute('aria-controls');
  rendered.querySelector('[data-later-times]').removeAttribute('id');
  // The page disables the buttons that need words while their box is blank.
  for(const button of rendered.querySelectorAll('button:disabled')) button.disabled=false;
  for(const selector of ['[data-review-body]','.list-log','.review-actions']){
   if(rendered.querySelector(selector).innerHTML!==template.content.querySelector(selector).innerHTML)
    failures.push('Review and the single card draw different '+selector+'.');
  }
  if(!form.elements.revision.value) failures.push('The Review action has no revision.');
 }catch(error){failures.push(String(error));}
 await fetch('/results',{method:'POST',body:JSON.stringify(failures)});
})();</script>""".replace("SINGLE", json.dumps(single).replace('</', '<\\/'))
        markup = browser_pages(snapshot, ('open',))['open'].replace('</body>', probe + '</body>')
        self.assertEqual(self.firefox_probe_results(markup.encode()), [[]])

    @unittest.skipUnless(shutil.which('firefox'), 'Firefox is required for browser checks')
    def test_review_uses_the_shared_status_with_the_real_loader(self) -> None:
        _ = self.question()
        _ = self.investigation()
        assert_status_states(self, browser_markup(self.root), 15, run_probe=self.run_browser_probe)


if __name__ == '__main__':
    _ = unittest.main()
