"""Test review page filters."""
from __future__ import annotations
from scripts.production.question_test_support import legacy_question_store
from scripts.production import (
    list_destination, list_records, issues as issue_store, change_review, change_routing, footer_counts,
    investigation, investigation_items, next_item, proposal_issue, record_store, staff, the_list,
    update_registration,
)
from scripts.lint.memory_test_support import write_config_fixture
from scripts.production.change_review_test_support import pictured_changes
import shutil
import base64
import io
import html
import json
import re
import os
import tempfile
import time
import threading
import unittest
from collections.abc import Generator
from contextlib import contextmanager, redirect_stderr, redirect_stdout
from datetime import date, datetime, timedelta, tzinfo
from http.server import BaseHTTPRequestHandler
from typing import Callable, Literal, Self, TextIO, cast, override
from scripts.lib.test_hang_guard import TEST_HANG_GUARD_SECS
from scripts.lib import atomic_file, conf, conf_reads
from scripts.lib.user_zone import user_zone
from dataclasses import replace
from pathlib import Path
from unittest.mock import Mock, patch
from urllib.parse import urlencode, urlsplit
from uuid import uuid4
from zoneinfo import ZoneInfo
from scripts.agents.remote import local_machine
from scripts.for_you.action import ActionStore, PRICE_READ_REQUESTER
from scripts.nightly_review import candidates
from scripts.production.production_doc import read_production
from scripts.production.issues import Issue
from scripts.production.staff_test_support import fixture_member
from scripts.review_links import (
    answer_sources, change_browser, change_page, console, for_you, page_frame, record_table, review_items, review_page,
    question_path, question_record, review_link, for_you_page, list_page, staff_names, test_change_page,
    efficiency_reviews, new_item_dialog, reply_tokens, review_actions, review_events, review_later, review_save_bug,
    review_submissions,
)
from scripts.review_links.browser_test_support import firefox_probe_results
from scripts.statusline import counts_row
from scripts.review_links.review_links_test_support import (
    unpack_index, NEXT_FRAME_SCRIPT, snapshot_probe_page, patch_snapshot_records, browser_markup, retained_body,
    old_review_markup, browser_pages, ReviewPageFixture,
)


class ReviewPageTests(ReviewPageFixture):
    def test_for_you_actions_share_a_retained_producer_owner_chip(self) -> None:
        owner = staff.StaffRow(staff.StaffId(str(uuid4())), 'producer', 'builds', staff.STAFF_ROOT,
                               current_session=staff.StaffId(str(uuid4())),
                               retirement=staff.RetiredProducer('fixture'))
        store = ActionStore()
        for reference in (owner.id, owner.name):
            _ = store.add(title='Check the path', command='pwd', machine='natedev', cwd='/fixture',
                          requested_by=reference, reason='Confirm the folder.', waits='The release check',
                          concerns='Review', dedupe_key='check-path')
        with (staff.supplied_snapshot(staff.StaffSnapshot((owner,))),
              patch_snapshot_records([])):
            snapshot = review_page.build_snapshot(self.root)
        self.assertEqual([(entry['owner'], entry['ownerName']) for entry in snapshot.entries
                          if entry['type'] == 'for-you'],
                         [(owner.id, owner.name)] * 2)
        self.assertEqual(snapshot.page.count(b'data-owner-name="builds"'), 1)

    def test_for_you_cards_keep_the_requester_when_no_chain_resolves(self) -> None:
        first = replace(self.fixture.unit, name='Shared <name>')
        second = replace(first, id=staff.StaffId(str(uuid4())), current_session=str(uuid4()))
        service_collision = replace(second, id=staff.StaffId(str(uuid4())), name=PRICE_READ_REQUESTER,
                                    current_session=str(uuid4()))
        retired_unit_id = staff.StaffId(str(uuid4()))
        orphan = staff.StaffRow(staff.StaffId(str(uuid4())), 'worker', 'Former worker',
                                staff.ReportsTo(retired_unit_id), current_session=staff.StaffId(str(uuid4())))
        members = staff.StaffSnapshot((first, second, service_collision, orphan))
        missing_session = str(uuid4())
        cases = (
            (PRICE_READ_REQUESTER, PRICE_READ_REQUESTER, PRICE_READ_REQUESTER),
            (missing_session, missing_session, missing_session),
            (first.name, first.name, 'Shared &lt;name&gt;'),
            (retired_unit_id, 'Retired unit', 'Retired unit'),
            (orphan.id, orphan.name, orphan.name),
            ('', '', 'Not recorded'),
        )
        rows = tuple(for_you.ForYouRow(f'action/{uuid4()}', 'action', 'Check the path', 'pwd',
            'natedev', '/fixture', name, 'Confirm the folder.', '', '', 'open', 'manual', '',
            requester_reference=reference) for reference, name, _ in cases)
        with (patch.object(for_you, 'read', return_value=for_you.ForYouSnapshot(rows, (), members=members)),
              patch.object(review_items, 'read', return_value=[])):
            snapshot = review_page.build_snapshot(self.root)
        for row, (_, _, expected) in zip(rows, cases, strict=True):
            for page, card in (('Review', snapshot.body(row.key).decode()),
                               ('For you', for_you_page.card(row, names=snapshot.names))):
                with self.subTest(requester=row.requester_reference, page=page):
                    if page == 'For you':
                        self.assertIn(f'<dt>Asked by</dt><dd><span class="stop-owner">{expected}</span>', card)
                        self.assertNotIn("Producer ", card)
                        self.assertIn(f'<p class="stop-chain">{expected}</p>', card)
                        self.assertEqual(card.count('<dt>Item</dt>'), 1)
                        self.assertIn('<dt>Item</dt><dd class="stop-number">No List item</dd>', card)
                        self.assertEqual(card.casefold().count('no list item'), 1)
                        continue
                    self.assertEqual(card.count('<dt>Requester</dt>'), 1)
                    self.assertIn(f'<dt>Requester</dt><dd>{expected}</dd>', card)
                    self.assertNotIn('<dt>Unit</dt>', card)

    def test_for_you_cards_show_the_units_chain_for_each_worker_role(self) -> None:
        lead = fixture_member('showrunner', name='Release lead')
        producer = fixture_member('producer', name='Console producer')
        unit = replace(self.fixture.unit, name='Console unit', parent=staff.ReportsTo(lead.id))
        roles: tuple[staff.WorkerRole, ...] = ('impl', 'astra-designer', 'astra-reviewer')
        workers = tuple(staff.StaffRow(staff.StaffId(str(uuid4())), 'worker', role, staff.ReportsTo(unit.id),
                                      current_session=staff.StaffId(str(uuid4())), role=staff.KnownWorkerRole(role))
                        for role in roles)
        members = staff.StaffSnapshot((unit, lead, producer, *workers))
        _ = write_config_fixture(self.fixture.temporary / 'config' / 'producer_map.conf',
                                 f'{unit.id}={producer.id}\n')
        rows = tuple(for_you.ForYouRow(f'action/{uuid4()}', 'action', 'Check the path', 'pwd',
            'natedev', '/fixture', worker.name, 'Confirm the folder.', '', '', 'open', 'manual', '',
            requester_reference=worker.current_session) for worker in workers)
        with (patch.object(for_you, 'read', return_value=for_you.ForYouSnapshot(rows, (), members=members)),
              patch.object(review_items, 'read', return_value=[])):
            snapshot = review_page.build_snapshot(self.root)
        for role, row in zip(roles, rows, strict=True):
            for page, card in (('Review', snapshot.body(row.key).decode()),
                               ('For you', for_you_page.card(row, names=snapshot.names))):
                with self.subTest(role=role, page=page):
                    if page == 'For you':
                        self.assertIn(f'Unit {unit.name} · Showrunner {lead.name} · Producer {producer.name}</p>',
                                      re.sub('<(?!/p>)[^>]+>', '', card))
                        self.assertEqual(card.count('<dt>Item</dt>'), 1)
                        self.assertIn('<dt>Item</dt><dd class="stop-number">No List item</dd>', card)
                        self.assertEqual(card.casefold().count('no list item'), 1)
                        continue
                    fields = re.finditer(r'<dt>(Unit|Showrunner|Producer|Worker|Requester)</dt><dd>(.*?)</dd>', card)
                    self.assertEqual([(field[1], re.sub('<[^>]+>', '', field[2])) for field in fields],
                                     [('Unit', unit.name), ('Showrunner', lead.name), ('Producer', producer.name)])

    def test_for_you_owner_leaves_service_keys_and_combined_rebuild_labels_unresolved(self) -> None:
        cases: tuple[tuple[Literal['action', 'rebuild'], str], ...] = (('action', PRICE_READ_REQUESTER), ('rebuild', 'alice, bob'))
        for kind, label in cases:
            with self.subTest(kind=kind):
                member = replace(self.fixture.unit, name=label)
                requester = label if kind == 'action' else ''
                row = for_you.ForYouRow(f'{kind}/{uuid4()}', kind, 'Check the path', 'pwd',
                    'natedev', '/fixture', label, 'Confirm the folder.', 'The release check',
                    '2026-11-17T15:00:00+00:00', 'open', 'manual', '', requester_reference=requester)
                item = for_you.review_item(row, staff.StaffSnapshot((member,)))
                self.assertEqual((item.owner, item.source_unit), (label, label))

    @unittest.skipUnless(shutil.which('firefox'), 'Firefox is required for browser checks')
    def test_browser_owner_chip_moves_the_selected_legacy_key_after_refresh(self) -> None:
        question_key = self.question()
        question = next(item for item in review_items.read(self.root) if item.key == question_key)
        owner = staff.snapshot().by_id(question.owner)
        assert owner is not None
        legacy = replace(question, owner=staff.StaffId(owner.name), source_unit=staff.StaffId(owner.name))
        next_question = replace(question, key=question.key + '-next', id=question.id + '-next')
        page, initial = self.browser_snapshot([legacy])
        _, fresh = self.browser_snapshot([question, next_question])
        self.check_owner_refresh(page, initial, fresh, owner.name, owner.id, (question.key, next_question.key))

    @unittest.skipUnless(shutil.which('firefox'), 'Firefox is required for browser checks')
    def test_browser_owner_chip_leaves_out_a_withdrawn_action_after_refresh(self) -> None:
        question_key = self.question()
        question = next(item for item in review_items.read(self.root) if item.key == question_key)
        owner = staff.snapshot().by_id(question.owner)
        assert owner is not None
        store = ActionStore(self.fixture.temporary / 'for-you-actions')
        action = store.add(title='Check the path', command='pwd', machine='natedev', cwd='/fixture',
                           requested_by=owner.name, reason='Confirm the folder.', waits='The release check',
                           concerns='Review', dedupe_key='check-path')
        _ = store.withdraw(action.key, requested_by=owner.name, reason='The check is complete.')

        page, initial = self.browser_snapshot([question])
        _, fresh = self.browser_snapshot([replace(question, title='Check the revised layout')])
        self.assertNotEqual(initial['version'], fresh['version'])
        steps = r"""
  const {id,name,keys}=OWNER_FIXTURE;
  const ownerRow=document.querySelector('[data-filter-row="owner"]');
  const ownerChip=()=>ownerRow.querySelector('[data-filter-value="'+CSS.escape(staffChipValue(id))+'"]');
  const visibleKeys=()=>[...document.querySelectorAll('[data-list-item]:not([hidden])')]
   .map(row=>row.dataset.key).sort().join();
  const checkChip=stage=>{
   const chips=[...ownerRow.querySelectorAll('[data-owner-name]')].filter(chip=>chip.dataset.ownerName===name);
   check(chips.length===1 && chips[0]===ownerChip(),stage+': one chip uses the staff ID.');
   check(ownerChip()?.querySelector('b')?.textContent==='1',stage+': the chip counts only the question.');
  };
  document.querySelector('[data-filter-row="show"] [data-filter-value="all"]').click();
  checkChip('Initial page');
  ownerChip().click();
  check(visibleKeys()===keys.join(),'The selected Owner chip shows the question and no withdrawn action.');
  refresh();
  await until(()=>document.querySelector('[data-review]').dataset.version===snapshots.fresh.version,'the fresh index');
  checkChip('After refresh');
  check(ownerChip()?.getAttribute('aria-pressed')==='true','Refresh keeps the Owner selection.');
  check(visibleKeys()===keys.join(),'Refresh keeps the withdrawn action off the page.');
"""
        # No done or withdrawn action shows on the Review page (nate, Nov 28).
        fixture = json.dumps({'id': owner.id, 'name': owner.name, 'keys': [question.key]})
        self.assertEqual(self.firefox_probe_results(snapshot_probe_page(
            page, {'initial': initial, 'fresh': fresh}, steps.replace('OWNER_FIXTURE', fixture))), [[]])

        members = staff.snapshot()
        same_name = replace(owner, id=staff.StaffId(str(uuid4())), current_session=staff.StaffId(str(uuid4())))
        service_name = replace(same_name, id=staff.StaffId(str(uuid4())), name=PRICE_READ_REQUESTER,
                               current_session=staff.StaffId(str(uuid4())))
        # An open copy of the old action keeps its stored name; a withdrawn one never shows (nate, Nov 28).
        action_item = for_you.review_item(
            replace(for_you.action_row(store.get(action.key), owner.name), status='open'), members)
        other_id = self.fixture.unit.id
        keys = (question.key, action.key)
        for selected, first, second, expected, case in (
            (owner.name, owner.id, owner.id, owner.id, 'one match'),
            (owner.name, owner.id, same_name.id, '', 'two matches'),
            (owner.name, other_id, other_id, '', 'no match'),
            (owner.id, same_name.id, other_id, '', 'staff ID'),
            (PRICE_READ_REQUESTER, service_name.id, other_id, '', 'service key'),
        ):
            with (self.subTest(case=case),
                  staff.supplied_snapshot(staff.StaffSnapshot((*members.all_rows, same_name, service_name))),
                  patch.object(for_you, 'read', return_value=for_you.ForYouSnapshot((), (), members=staff.snapshot()))):
                page, initial = self.browser_snapshot([
                    replace(action_item, owner=staff.StaffId(selected), source_unit=staff.StaffId(selected))])
                _, fresh = self.browser_snapshot([
                    replace(question, owner=first, source_unit=first),
                    replace(action_item, owner=second, source_unit=second)])
                self.check_owner_refresh(page, initial, fresh, selected, expected, keys)

    def test_for_you_shows_completion_labels_and_keeps_done_for_automatic_actions(self) -> None:
        store = ActionStore()
        opened = store.add(title='Allow AWS price reads', command='deploy.py up --approve-resources',
                           machine='natedev', cwd='/fixture', requested_by=self.fixture.unit.id,
                           reason='AWS refused the price read.', waits='Test runs on AWS', concerns='aws',
                           dedupe_key='aws-price-read', completion='automatic')
        automatic = for_you.action_row(opened, self.fixture.unit.name)
        manual = replace(automatic, key=f'action/{uuid4()}', completion='manual')
        rebuild = replace(automatic, key='rebuild/natedev', kind='rebuild')
        done_button = b'<button data-send-receiver="" name="outcome" value="done"'
        with patch.object(for_you, 'read', return_value=for_you.ForYouSnapshot((automatic, manual, rebuild), (), members=staff.snapshot())):
            snapshot = review_page.build_snapshot(self.root)
            markup = snapshot.body(automatic.key)
            self.assertIn(b'<dt>Completion</dt><dd>Automatic</dd>', markup)
            self.assertIn(done_button, markup)
            self.assertIn(b'<dt>Completion</dt><dd>Manual</dd>', snapshot.body(manual.key))
            self.assertIn(done_button, snapshot.body(manual.key))
            self.assertIn(b'<dt>Completion</dt><dd>Automatic after rebuild</dd>', snapshot.body(rebuild.key))
            self.assertNotIn(done_button, snapshot.body(rebuild.key))
            delivery, result = review_page.submit(self.root, self.card_body(snapshot, automatic.key, 'done'),
                                                  self.status, snapshot=snapshot)
        self.assertIsInstance(delivery, change_page.NoMessageDelivery)
        self.assertEqual(result, 'Done')
        saved = store.get(automatic.key)
        self.assertEqual((saved.status, saved.completion, saved.evidence), ('done', 'automatic', 'Marked Done in Review.'))

    @unittest.skipUnless(shutil.which('firefox'), 'Firefox is required for browser checks')
    def test_needs_me_count_and_review_actions_keep_the_review_draft(self) -> None:
        self.use_legacy_change_index()
        _ = self.question()
        opened = for_you.ForYouRow(f'action/{uuid4()}', 'action', 'Restore GitHub access', 'cd /tmp\ngithub-warmup',
                                   'natedev', '/tmp', 'builder-unit', 'The login needs your browser.',
                                   'The release check', '2026-11-17T15:00:00+00:00', 'open', 'manual', '')
        completed = replace(opened, key=f'action/{uuid4()}', title='Completed action', status='done')
        withdrawn = replace(opened, key=f'action/{uuid4()}', title='Withdrawn action', status='withdrawn')
        rebuild = replace(opened, key='rebuild/natedev', kind='rebuild', title='Rebuild natedev', completion='automatic')
        unavailable = for_you.UnavailableSource('action bad.json', 'The record is unreadable.', partial=True)
        actions = for_you.ForYouSnapshot((opened, completed, withdrawn, rebuild), (unavailable,), members=staff.snapshot())
        with patch.object(for_you, 'read', return_value=actions):
            payload = console.for_you_payload(delivery_status=self.status)
            snapshot = review_page.build_snapshot(self.root)
            for closed in (completed, withdrawn):
                self.assertNotIn(closed.key, snapshot.records)
                self.assertNotIn(closed.key.encode(), snapshot.index_response())
            review = browser_pages(snapshot, ('open',))['open']
        review = review.replace('<head>', r"""<head><script>
window.copied='';
Object.defineProperty(navigator,'clipboard',{value:{writeText:async text=>{window.copied=text;}}});
window.fetch=async(_url,options)=>options?.method==='POST'
 ? Response.json({answer:'Done',words_saved:false,state:'Done'})
 : new Response(null,{status:304});
</script>""", 1)
        pages = (console.ConsolePage('review', 'Review', 'inbox', 'Review',
                                     console.AvailablePage('/console/review.html')),
                 console.ConsolePage('studio', 'Studio', 'clapperboard', 'The Studio',
                                     console.AvailablePage(page_frame.STUDIO_PAGE_PATH)))
        list_counts = ''.join(list_page.count_link(alias, path+'#showrunner=page-owner', alias)
                              for alias, path in (('changes', '/console/changes.html'),
                                                  ('questions', '/console/changes.html?type=questions')))
        list_html = change_page.document(list_counts+'<img hidden src="/list-load">', 'List fixture')
        error_html = change_page.document('<p data-review-unavailable>The Review page is not available.</p>')
        shell = console.render(pages, console.AvailablePage('/console/rebuilds.html')).decode()
        shell = shell.replace('<head>', r"""<head><script>
const sendProbe=fetch;
window.fetch=(url,options)=>String(url).includes('for-you.json') ? Promise.resolve(Response.json(NOTIFIER)) :
 String(url).endsWith('/console/news') ? Promise.resolve(Response.json({new:[]})) : sendProbe(url,options);
</script>""".replace('NOTIFIER', json.dumps(payload).replace('</', '<\\/')), 1)
        probe = r"""<script>
(async()=>{
 const failures=[],check=(ok,label)=>{if(!ok) failures.push(label);};
 // The limit only names a stuck step; each wait ends when its condition holds.
 const until=async(predicate,label)=>{
  const end=performance.now()+20000;
  while(!predicate()){
   if(performance.now()>end) throw new Error('Timed out waiting for '+label+'.');
   await nextFrame();
  }
 };
 const frame=document.querySelector('[data-console-page=review]');
 const review=()=>frame.contentDocument;
 const row=key=>review().querySelector('[data-list-item][data-key="'+key+'"]');
 const chip=value=>review().querySelector('[data-filter-row="show"] [data-filter-value="'+value+'"]');
 const count=value=>Number(chip(value).querySelector('b').textContent);
 const rows=()=>[...review().querySelectorAll('[data-list-item][data-type="for-you"]:not([hidden])')];
 const expanded=key=>row(key)?.querySelector('.list-toggle').getAttribute('aria-expanded')==='true';
 const detail=key=>frame.contentWindow.recordDetails(row(key));
 const draft=()=>detail('page-owner/C1')?.querySelector('textarea');
 const words='Keep these unsent words.';
 const nav=page=>document.querySelector('[data-page='+page+']');
 const list=()=>document.querySelector('[data-console-page=studio]')?.contentDocument;
 const aliasLink=alias=>list()?.querySelector('a[href*="page='+alias+'&"]');
 const selectedType=type=>review().querySelector('[data-filter-row="type"] [data-filter-value="'+type+'"][aria-pressed="true"]');
 try{
  await until(()=>review().readyState==='complete' && review().querySelector('[data-review-unavailable]'),
   'the failed Review document');
  const failed=review();
  check(typeof frame.contentWindow.consoleNavigate==='undefined','The error page does not register navigation.');
  nav('studio').click();
  // The console intercepts List links only after its ready handler runs, a task after readyState changes.
  let listConnected=false;
  document.querySelector('[data-console-page=studio]').addEventListener('console-document-ready',
   ()=>{listConnected=true;},{once:true});
  await until(()=>listConnected && list()?.readyState==='interactive' && aliasLink('questions'),
   'the connected interactive List document');
  aliasLink('questions').click();
  // Firefox can keep the end of a held response unparsed, so wait for the loading document, not its last element.
  await until(()=>review()!==failed && new URL(review().URL).pathname===REVIEW_PATH && review().readyState==='loading',
   'the second Review request');
  check(review().readyState==='loading','The second Review document waits for the fixture.');
  check(frame.contentWindow.location.hash.startsWith('#') && !frame.contentWindow.location.search,
   'The alias reloads Review at a fragment URL.');
  nav('studio').click();
  aliasLink('questions').click();
  nav('studio').click();
  aliasLink('changes').click();
  await fetch('/release-pages');
  await until(()=>selectedType('change'),'the last requested alias');
  check(review()!==failed && !frame.hidden,'The alias replaces the 503 document.');
  const original=review();
  row('page-owner/C1').querySelector('.list-toggle').click();
  await until(draft,'the draft field');
  draft().value=words;
  draft().dispatchEvent(new frame.contentWindow.Event('input',{bubbles:true}));
  const entry=nav('studio'),badge=entry.querySelector('[data-studio-count]');
  await until(()=>!badge.hidden,'the Needs me count');
  check(badge.textContent==='2' && entry.hasAttribute('data-stale'),
        'The badge shows the known count when a source fails.');
  entry.click();
  check(frame.hidden && !document.querySelector('[data-console-page=studio]').hidden,'The Studio opens in its own frame.');
  nav('review').click();
  check(review()===original && draft()?.value===words,'The console keeps the Review document and draft.');
  const chips=[...review().querySelectorAll('[data-filter-row="type"] [data-filter-value]')];
  check(chips[0].dataset.filterValue==='all' && chips[1].dataset.filterValue==='for-you','For you follows All.');
  check(chips[1].querySelector('b').textContent==='2','Review counts two open actions.');
  chips[1].click();
  row(KEY).querySelector('.list-toggle').click();
  await until(()=>expanded(KEY) && detail(KEY)?.querySelector('[data-copy-code]'),'the selected action body');
  detail(KEY).querySelector('[data-copy-code]').click();
  check(frame.contentWindow.copied===COMMAND && detail(KEY).querySelector('[value=done]')?.disabled===false,
        'Copy keeps the action open.');
  // The card with the unsent words stays in each view and in the count of the selected choice.
  check(count('open')===3 && rows().length===2 && count('Done')===0 && chip('Done').hidden && !chip('Withdrawn'),
        'For you counts only open actions and offers no choice for closed actions.');
  chip('all').click();
  check(count('all')===3 && rows().length===2 && !row(COMPLETED) && !row(WITHDRAWN),
        'All excludes Done and Withdrawn actions.');
  const allTypes=review().querySelector('[data-filter-row="type"] [data-filter-value="all"]');
  allTypes.click();
  check(rows().length===2 && !row(COMPLETED) && !row(WITHDRAWN) && count('Done')===0,
        'All types exclude Done and Withdrawn actions.');
  chip('Done').click();
  check(rows().length===0 && count('Done')===1,'The Done view has no actions.');
  chips[1].click();
  row(KEY).querySelector('.list-toggle').click();
  await until(()=>detail(KEY)?.querySelector('[value=done]'),'the action after changing filters');
  detail(KEY).querySelector('[value=done]').click();
  const notice=()=>review().querySelector('[data-hidden-action-status]').textContent;
  await until(()=>!row(KEY) && count('Done')===0,'the saved Done');
  check(!notice(),'Done shows no second message beside the fading Undo message.');
  check(!row(KEY) && count('open')===2 && rows().length===1,'Open loses the completed action and its count.');
  chip('all').click();
  check(count('all')===2 && rows().length===1 && !row(KEY) && !row(COMPLETED) && !row(WITHDRAWN),
        'All excludes every completed action and its count after a save.');
  row(REBUILD).querySelector('.list-toggle').click();
  const details=()=>detail(REBUILD)?.querySelector('a[target="_top"]');
  await until(details,'the rebuild details link');
  details().click();
  check(new URL(location.href).searchParams.get('page')==='rebuilds' && frame.hidden && review()===original,
        'Rebuild details selects Rebuilds and keeps the Review frame.');
  document.querySelector('[data-page=review]').click();
  check(expanded(REBUILD),'Review keeps the selected rebuild card.');
  for(const [alias,type] of [['questions','question'],['changes','change']]){
   nav('studio').click();
   aliasLink(alias).click();
   await until(()=>selectedType(type),'the Review filter for '+alias);
   check(new URL(location.href).searchParams.get('page')==='review' && !frame.hidden && review()===original,
    'The List '+alias+' link selects the existing Review frame.');
   check(review().querySelector('[data-filter-row="owner"] [data-filter-value][aria-pressed="true"]').dataset.ownerName==='page-owner',
    'The List '+alias+' link keeps the selected owner.');
  }
  row('page-owner/C1').querySelector('.list-toggle').click();
  await until(draft,'the restored draft field');
  check(draft().value===words,'Review keeps the draft after navigation.');
 }catch(error){failures.push(String(error));}
 await fetch('/results',{method:'POST',body:JSON.stringify(failures)});
})();
</script>"""
        for name, value in (('KEY', opened.key), ('COMMAND', opened.command), ('COMPLETED', completed.key),
                            ('WITHDRAWN', withdrawn.key), ('REBUILD', rebuild.key),
                            ('REVIEW_PATH', review_page.PAGE_PATH)):
            probe = probe.replace(name, json.dumps(value))
        shell_html = shell.replace('</body>', '<script>'+NEXT_FRAME_SCRIPT+'</script>'+
                                   probe+'<img hidden src="/complete"></body>', 1).encode()
        review_head, review_body = review.split('</head>', 1)
        review_start = (review_head+'</head><body>').encode()
        review_end = review_body.removeprefix('<body>').encode()
        results: list[list[str]] = []
        review_requests: list[tuple[int, str]] = []
        released, complete = threading.Event(), threading.Event()

        class Probe(BaseHTTPRequestHandler):
            def do_GET(self) -> None:
                path = urlsplit(self.path).path
                if path == '/complete':
                    _ = complete.wait(TEST_HANG_GUARD_SECS)
                elif path == '/list-load':
                    _ = released.wait(TEST_HANG_GUARD_SECS)
                elif path == '/release-pages':
                    released.set()
                status = 200
                if path == '/console/review.html':
                    status = 200 if review_requests else 503
                    review_requests.append((status, self.path))
                    body = review_start if status == 200 else error_html
                else:
                    body = {'/console/': shell_html, page_frame.STUDIO_PAGE_PATH: list_html,
                            '/console/rebuilds.html': b'<h1>Rebuilds</h1>'}.get(path, b'')
                self.send_response(status)
                self.send_header('Content-Type', 'text/html; charset=utf-8')
                self.send_header('Cache-Control', 'no-store')
                self.end_headers()
                _ = self.wfile.write(body)
                if path == '/console/review.html' and status == 200:
                    _ = released.wait(TEST_HANG_GUARD_SECS)
                    _ = self.wfile.write(review_end)

            def do_POST(self) -> None:
                results.append(cast(list[str], json.loads(self.rfile.read(int(self.headers['Content-Length'])))))
                released.set()
                complete.set()
                self.send_response(204)
                self.end_headers()

            @override
            def log_message(self, format: str, *args: object) -> None:
                pass

        self.run_browser_probe(Probe, complete, route='/console/?page=review')
        self.assertEqual(results, [[]])
        self.assertEqual(review_requests, [(503, review_page.PAGE_PATH), (200, review_page.PAGE_PATH)])

    def test_validating_change_has_a_card_and_uses_only_a_saved_handoff_time(self) -> None:
        key = 'page-owner/C1'
        until = datetime.now(user_zone()) + timedelta(days=1)
        review_later.save(key, until)
        other = 'page-owner/C2'
        legacy_time = until.replace(tzinfo=None)
        review_later.save(other, legacy_time)
        with patch.object(time, 'time', return_value=1794902400):
            delivery, _ = review_page.submit(self.root, self.body(key, 'validate'), self.status)
        self.deliver_review_message(delivery, self.status)
        with self.subTest(later='cleared by hand-off'):
            self.assertNotIn(key, review_later.times())
            self.assertEqual(review_later.stored_times(review_later.path())[other], legacy_time.isoformat())
        review_later.save(key, until)
        snapshot = review_page.build_snapshot(self.root)
        entry = review_page.card_entry(snapshot.records[key], snapshot.members, snapshot.names, snapshot.zone)
        self.assertEqual(entry['state'], review_items.ReviewState.VALIDATING)
        self.assertEqual(entry['hiddenUntil'], 0)
        self.assertEqual(entry['ownerName'], 'page-owner')
        self.assertEqual(entry.get('handoff', ('', ''))[1], 'Nov 17 03:00 EST')
        card = snapshot.body(key).decode()
        for text in ('How to check', 'Proof', 'Log · newest first', 'Your words',
                     'Ask a question', 'data-validating-age datetime="2026-11-17T03:00:00-05:00"'):
            self.assertIn(text, card)
        self.assertRegex(card, r'Sends to <span[^>]*data-color-text="role.showrunner"[^>]*>page-owner</span>')
        self.assertNotIn('data-later-toggle', card)
        path = self.status.path(self.fixture.page, 'C1')
        fields = cast(dict[str, object], json.loads(path.read_text()))
        _ = fields.pop('handed_at')
        _ = path.write_text(json.dumps(fields))
        snapshot = review_page.build_snapshot(self.root)
        self.assertNotIn('handoff', review_page.card_entry(snapshot.records[key], snapshot.members,
                                                          snapshot.names, snapshot.zone))
        card = snapshot.body(key).decode()
        self.assertIn('class="review-handoff">With ', card)
        self.assertNotIn('Validating for', card)
        self.assertFalse(any(value.startswith(key+'/') for value in
                             review_page.waiting_items(console.NewsRequest(self.root))))

    def test_restart_keeps_the_refusal_when_the_result_write_fails(self) -> None:
        key = "page-owner/C1"
        delivery, _ = review_page.submit(self.root, self.body(key, "question", "Which check passed?"), self.status)
        assert isinstance(delivery, change_page.MessageDelivery)
        with (patch.object(change_page, "send_to_staff", side_effect=change_page.FinalSendFailure("Offline")) as send,
              patch.object(change_page, "alert_delivery_failures") as alert,
              patch.object(self.status, "record_result_locked", side_effect=OSError("Disk full")),
              redirect_stderr(io.StringIO()) as errors):
            change_page.deliver(delivery, self.status)
            change_page.recover_pending(change_page.DeliveryStatus(self.root))
            change_page.recover_pending(change_page.DeliveryStatus(self.root))
        self.assertEqual(send.call_count, 3)
        self.assertEqual(len({cast(str, call.kwargs["key"]) for call in send.call_args_list}), 1)
        alert.assert_called_once()
        self.assertEqual(len(errors.getvalue().splitlines()), 3)
        self.assertIn("Offline", errors.getvalue())
        self.assertIn("Disk full", errors.getvalue())
        snapshot = review_page.build_snapshot(self.root)
        self.assertIn("Question not delivered.", snapshot.body(key).decode())
        self.assertEqual(snapshot.records[key].actions, ("question",))

    def test_review_allows_one_new_change_ask_after_refusal(self) -> None:
        key = "page-owner/C1"
        words = "Which check passed?"
        first, _ = review_page.submit(self.root, self.body(key, "question", words), self.status)
        assert isinstance(first, change_page.MessageDelivery)
        with (patch.object(change_page, "send_to_staff", side_effect=[change_page.FinalSendFailure("Offline"), None]),
              redirect_stderr(io.StringIO())):
            self.assertIsInstance(change_page.deliver_with_outcome(first, self.status), change_page.FailedDelivery)
        snapshot = review_page.build_snapshot(self.root)
        self.assertEqual(snapshot.records[key].state, review_items.ReviewState.OPEN)
        self.assertEqual(snapshot.records[key].actions, ("question",))
        card = snapshot.body(key).decode()
        self.assertIn("Question not delivered.", card)
        self.assertIn('value="question"', card)
        self.assertNotIn('value="later"', card)
        fresh = self.card_body(snapshot, key, "question", words)
        with patch.object(change_page, "send_to_staff", return_value=change_page.DeliveryConfirmed()) as send:
            second, _ = review_page.submit(self.root, fresh, self.status, snapshot=snapshot)
            assert isinstance(second, change_page.MessageDelivery)
            self.assertNotEqual(first.attempt, second.attempt)
            change_page.deliver(second, self.status)
            change_page.recover_pending(change_page.DeliveryStatus(self.root))
        send.assert_called_once()
        current = review_page.build_snapshot(self.root)
        self.assertEqual(current.records[key].state, review_items.ReviewState.WAITING)
        self.assertNotIn('value="question"', current.body(key).decode())

    def test_validating_question_keeps_the_handoff_and_returns_the_answer(self) -> None:
        _ = self.enterContext(patch.object(the_list, "file_exchanges", side_effect=OSError("The List save failed.")))
        key = 'page-owner/C1'
        check, _ = review_page.submit(self.root, self.body(key, 'validate', 'Check the queued step.'), self.status)
        assert isinstance(check, change_page.MessageDelivery)
        change_page.deliver(check, self.status)
        path = self.status.path(check.page, check.row)
        handed_at = change_page.read_handed_at(path)
        validation = self.status.slots(check.page, check.row).validation
        self.fixture.messages.clear()
        destination = self.fixture.temporary/'destination.md'
        _ = destination.write_text(self.fixture.production.read_text())
        runner = fixture_member('showrunner', name='destination', doc=staff.LiveDoc(local_machine(), destination))
        _ = staff.move(self.fixture.unit.id, staff.ReportsTo(runner.id))
        cache = review_page.ReviewSnapshotCache(self.root, start_worker=False)
        self.addCleanup(cache.close)
        question = 'What is holding up validation?'
        current = cache.get()
        self.assertEqual(review_page.owner_name(current.records[key], current.members), 'page-owner')
        self.assertRegex(current.body(key).decode(), r'Sends to <span[^>]*data-color-text="role.showrunner"[^>]*>page-owner</span>')
        fields = self.card_body(current, key, 'question', question)
        sent = cache.save(fields, self.status)
        self.assertEqual(sent.answer, 'question saved')
        self.deliver_review_message(sent.delivery, self.status)
        reopened_status = change_page.DeliveryStatus(self.root)
        change_page.recover_pending(reopened_status)
        change_page.recover_pending(reopened_status)
        self.assertEqual(len(self.fixture.messages), 1)
        target, _, message = self.fixture.messages[0]
        self.assertEqual(target, 'page-owner')
        self.assertIn('Question: '+question, message)
        self.assertIn('Production: page-owner', message)
        self.assertIn('answer-question --item page-owner/C1', message)
        slots = self.status.slots(check.page, check.row)
        self.assertEqual(slots.validation, validation)
        self.assertEqual(change_page.read_handed_at(path), handed_at)
        assert isinstance(slots.question, change_page.OpenQuestion)
        pending, _ = cache.publish_record(cache.get(), key)
        self.assertEqual(pending.records[key].state, review_items.ReviewState.VALIDATING)
        pending_card = pending.body(key).decode()
        validator = r'<span[^>]*data-color-text="role.showrunner"[^>]*>page-owner</span>'
        self.assertRegex(pending_card, 'Question for ' + validator)
        self.assertIn(question, pending_card)
        self.assertNotRegex(pending_card, 'Answer from ' + validator)
        self.assertEqual([event.words for event in pending.records[key].log][-2:],
                         ['Asked page-owner to validate', 'Asked a question about validation'])
        retry = cache.save(self.card_body(pending, key, 'question', question), self.status)
        self.assertIsInstance(retry.delivery, change_page.NoMessageDelivery)
        with self.assertRaisesRegex(question_record.AnswerRefused, 'already has an open question'):
            _ = cache.save(self.card_body(pending, key, 'question', 'Send an update?'), self.status)
        self.assertEqual(len(self.fixture.messages), 1)
        words = 'The macOS release build is still running.'
        self.assertTrue(change_page.answer_item(key, words, slots.question.question_id, self.status))
        self.assertFalse(change_page.answer_item(key, words, slots.question.question_id, self.status))
        answered, _ = cache.publish_record(cache.get(), key)
        self.assertEqual(answered.records[key].state, review_items.ReviewState.VALIDATING)
        self.assertEqual(self.status.slots(check.page, check.row).validation, validation)
        self.assertEqual(change_page.read_handed_at(path), handed_at)
        for snapshot in (answered, review_page.build_snapshot(self.root)):
            with self.subTest(version=snapshot.version):
                self.assertEqual(snapshot.records[key].state, review_items.ReviewState.VALIDATING)
                card = snapshot.body(key).decode()
                for label in ('Question for ', 'Answer from '):
                    self.assertEqual(len(re.findall(label + validator, card)), 1)
                for text in (question, words):
                    self.assertIn(text, card)
                    self.assertEqual(card.count(text), 1)
                self.assertEqual([event.words for event in snapshot.records[key].log][-3:],
                                 ['Asked page-owner to validate', 'Asked a question about validation',
                                  'Answered the question'])
        with self.subTest(state='unread validation answer'):
            members = staff.snapshot()
            now = datetime.now(user_zone())
            self.assertTrue(answered.records[key].for_you(now))
            self.assertIn(key, {item.key for item in review_items.read_open(self.root)})
            document = self.fixture.production
            entries = next_item.read_queue('change', document, record=members).entries
            self.assertEqual({entry.key for entry in entries}, {'C1'})
            self.assertEqual(footer_counts.change_counts(document, members), (1, 0))
            marked = cache.save(self.card_body(answered, key, 'read'), self.status)
            self.assertEqual(marked.answer, 'marked read')
            self.assertNotIn(key, {item.key for item in review_items.read_open(self.root)})
            self.assertEqual(next_item.read_queue('change', document, record=members).entries, [])
            self.assertEqual(footer_counts.change_counts(document, members), (0, 0))
        result = change_review.save_verdict(check.page.review_list, check.row, 'works', self.fixture.production,
                                            validation_id=check.attempt)
        self.assertIsInstance(result, change_review.VerdictSaved)
        closed, item = cache.publish_record(cache.get(), key)
        assert isinstance(item, review_items.ReviewItem)
        self.assertEqual(item.state, review_items.ReviewState.DONE)
        self.assertNotIn(key, closed.records)
        self.assertNotIn(key, {entry["key"] for entry in closed.entries})

        _ = staff.move(self.fixture.unit.id, staff.ReportsTo(check.recipients[0]))
        fault_key = 'page-owner/C2'
        check, _ = review_page.submit(self.root, self.body(fault_key, 'validate'), self.status)
        assert isinstance(check, change_page.MessageDelivery)
        change_page.deliver(check, self.status)
        current, _ = cache.publish_record(cache.get(), fault_key)
        pending = cache.save(self.card_body(current, fault_key, 'question', question), self.status)
        self.deliver_review_message(pending.delivery, self.status)
        result = change_review.save_verdict(check.page.review_list, check.row, 'not works: the gate failed',
                                            self.fixture.production, validation_id=check.attempt)
        self.assertIsInstance(result, change_review.VerdictSaved)
        reopened, _ = cache.publish_record(cache.get(), fault_key)
        self.assertEqual(reopened.records[fault_key].state, review_items.ReviewState.OPEN)
        self.assertIsInstance(self.status.slots(check.page, check.row).question, change_page.NoQuestion)

    def test_validation_uses_the_saved_validator_after_an_owner_change(self) -> None:
        key = 'page-owner/C1'
        validator = staff.snapshot().by_doc(local_machine(), self.fixture.production)
        assert validator is not None
        record = self.status.path(self.fixture.page, 'C1')
        fields: change_page.StoredDeliverySlots = {'validation': {
            'attempt': 'a1b2', 'state': 'sent', 'feedback': 'Check the queued step.', 'recipients': [validator.id]}}
        _ = record.write_text(json.dumps(fields))
        destination = self.fixture.temporary/'destination.md'
        _ = destination.write_text(self.fixture.production.read_text())
        runner = fixture_member('showrunner', name='destination', doc=staff.LiveDoc(local_machine(), destination))
        _ = staff.move(self.fixture.unit.id, staff.ReportsTo(runner.id))

        snapshot = review_page.build_snapshot(self.root)
        self.assertEqual(snapshot.records[key].owner, validator.id)
        self.assertRegex(snapshot.body(key).decode(), r'Sends to <span[^>]*data-color-text="role.showrunner"[^>]*>page-owner</span>')
        body = self.card_body(snapshot, key, 'question', 'Which check is still running?')
        question, _ = review_page.submit(self.root, body, self.status, snapshot=snapshot)
        assert isinstance(question, change_page.MessageDelivery)
        self.assertEqual(question.recipients, (validator.id,))
        change_page.deliver(question, self.status)
        self.assertEqual([recipient for recipient, _, _ in self.fixture.messages], ['page-owner'])
        self.assertEqual(self.status.validators(self.fixture.page, 'C1'), (validator.id,))
        self.assertEqual(self.status.slots(self.fixture.page, 'C1').validation,
                         change_page.ValidationRequested('a1b2', 'Check the queued step.'))

    def test_change_action_heading_uses_the_test_showrunner_kind(self) -> None:
        snapshot = review_page.build_snapshot(self.root)
        item = snapshot.records["page-owner/C1"]
        source = item.source
        assert isinstance(source, review_items.ChangeSource)
        recipient, = source.assignment.owner.showrunner_recipients
        members = replace(snapshot.members, rows=tuple(replace(row, kind="test_showrunner") if row.id == recipient else row
                                                       for row in snapshot.members.rows))
        names = staff_names.StaffNames(members)
        markup = review_page.form(item, snapshot.browser, snapshot.words_rows, "test", names=names)
        self.assertIn("Sends to test_showrunner", markup)
        self.assertNotIn(">showrunner</span>", markup)

    def test_change_feedback_returns_after_a_showrunner_note(self) -> None:
        key = 'page-owner/C1'
        delivery, _ = review_page.submit(self.root, self.body(key, 'feedback', 'Adjust the spacing.\n'), self.status)
        assert isinstance(delivery, change_page.MessageDelivery)
        pending = next(item for item in review_items.read(self.root) if item.key == key)
        with self.subTest(state='waiting for feedback'):
            self.assertEqual(pending.state, review_items.ReviewState.WAITING)
            self.assertEqual(pending.actions, ())
            snapshot = review_page.build_snapshot(self.root)
            card = snapshot.body(key).decode()
            self.assertIn('Adjust the spacing.', card)
            self.assertNotIn('Ask a question', card)
            self.assertNotIn('value="question"', card)
        request = self.status.slots(delivery.page, delivery.row).question
        assert isinstance(request, change_page.OpenFeedback)
        change_page.deliver(delivery, self.status)
        now = datetime.now(user_zone())
        until = now + timedelta(days=1)
        review_later.save(key, until)
        self.assertTrue(change_page.answer_item(key, 'The spacing is adjusted.', request.question_id, self.status))
        returned = next(item for item in review_items.read(self.root) if item.key == key)
        self.assertEqual(returned.state, review_items.ReviewState.OPEN)
        with self.subTest(finding='F007'):
            self.assertTrue(returned.for_you(now), 'The returned feedback is visible in Open.')
            # Mark read returns the item to Later.
            self.assertEqual(review_later.times()[key], until)
        with self.subTest(finding='F008'):
            self.assertEqual([entry.words.rstrip() for entry in returned.log[1:]],
                             ['feedback: Adjust the spacing.', 'Answer: The spacing is adjusted.'])
        with self.subTest(state='read after Later'):
            snapshot = review_page.build_snapshot(self.root)
            self.assertTrue(snapshot.records[key].unread_answer)
            self.assertNotIn(key, {entry['key'] for entry in snapshot.entries})
            body = self.card_body(snapshot, key, 'read')
            _, result = review_page.submit(self.root, body, self.status, snapshot=snapshot)
            self.assertEqual(result, 'marked read')
            read = review_page.build_snapshot(self.root).records[key]
            self.assertFalse(read.unread_answer)
            self.assertTrue(read.hidden_until(now))
            self.assertFalse(read.for_you(now))
            self.assertEqual(review_later.times()[key], until)

    def test_linked_change_renders_feedback_answer_from_the_delivery_slot(self) -> None:
        page = self.fixture.page
        key = 'page-owner/C1'
        words, answer = 'Adjust the spacing.', 'The spacing is adjusted.'
        with self.status.locked():
            slots = self.status.slots(page, 'C1')
            feedback = change_page.CompletedFeedback('saved-feedback', words, answer)
            self.status.write_slots(page, 'C1', replace(slots, question=feedback),
                                    answered_at=datetime.now(user_zone()), answered_by=staff.StaffId('page-owner'))
        self.assertFalse(change_page.answer_row(page, 'C1').get('Review log'))
        change = next(item for item in review_items.read(self.root) if item.key == key)
        source = change.source
        assert isinstance(source, review_items.ChangeSource)
        snapshot = review_page.build_snapshot(self.root)
        inputs = review_page.ReviewBodyInputs(snapshot.browser, snapshot.members, snapshot.words_rows,
                                              {}, snapshot.zone, snapshot.names)

        exchange = review_page.linked_change_exchange(change, source, inputs)

        self.assertIn(words, exchange)
        self.assertIn(answer, exchange)
        self.assertNotIn('question-unread', exchange)

    def test_legacy_feedback_gets_a_review_log_on_return(self) -> None:
        key = 'page-owner/C1'
        request = self.status.ask(self.fixture.page, 'C1', 'Adjust the spacing.', kind='feedback')
        assert isinstance(request, change_page.QuestionDelivery)
        row = change_page.answer_row(self.fixture.page, 'C1')
        self.assertFalse(row.get('Review log'))
        self.assertTrue(change_page.answer_item(key, 'The spacing is adjusted.', request.question_id, self.status))
        row = change_page.answer_row(self.fixture.page, 'C1')
        events = review_events.decode(row['Review log'])
        self.assertEqual([event.words for event in events],
                         ['feedback: Adjust the spacing.', 'Answer: The spacing is adjusted.'])

    def test_waiting_change_feedback_matches_the_request_id(self) -> None:
        page = self.fixture.page
        words = 'Adjust the spacing.'
        answer = 'The spacing is adjusted.'
        with self.status.locked():
            slots = self.status.slots(page, 'C1')
            legacy = change_page.CompletedFeedback('legacy-feedback', words, answer)
            self.status.write_slots(page, 'C1', replace(slots, question=legacy))
        change_review.record_review_log(page.review_list, 'C1', 'Answer: ' + answer, page.production)
        returned = next(item for item in review_items.read(self.root) if item.key == 'page-owner/C1')
        self.assertEqual([event.words for event in returned.log[1:]],
                         ['feedback: ' + words, 'Answer: ' + answer])

        key = 'page-owner/C2'
        delivery, _ = review_page.submit(self.root, self.body(key, 'feedback', words), self.status)
        assert isinstance(delivery, change_page.MessageDelivery)
        slots = self.status.slots(delivery.page, delivery.row)
        request = slots.question
        assert isinstance(request, change_page.OpenFeedback)
        waiting = next(item for item in review_items.read(self.root) if item.key == key)
        self.assertEqual([(event.words, event.feedback_request_id) for event in waiting.log[1:]],
                         [('feedback: ' + words, request.question_id)])

        later = change_page.OpenFeedback('later-feedback', words, change_page.NoDelivery())
        with self.status.locked():
            self.status.write_slots(delivery.page, delivery.row, replace(slots, question=later))
        waiting = next(item for item in review_items.read(self.root) if item.key == key)
        self.assertCountEqual([(event.words, event.feedback_request_id) for event in waiting.log[1:]],
                              [('feedback: ' + words, request.question_id), ('feedback: ' + words, later.question_id)])

        key = 'page-owner/C3'
        legacy_open = change_page.OpenFeedback('untagged-feedback', words, change_page.NoDelivery())
        change_review.record_review_log(page.review_list, 'C3', 'feedback: ' + words, page.production)
        with self.status.locked():
            slots = self.status.slots(page, 'C3')
            self.status.write_slots(page, 'C3', replace(slots, question=legacy_open))
        waiting = next(item for item in review_items.read(self.root) if item.key == key)
        self.assertEqual([event.words for event in waiting.log[1:]], ['feedback: ' + words])
        self.assertEqual(review_page.build_snapshot(self.root).body(key).count(words.encode()), 1)

        self.assertTrue(change_page.answer_item(key, answer, legacy_open.question_id, self.status))
        returned = next(item for item in review_items.read(self.root) if item.key == key)
        self.assertEqual([event.words for event in returned.log[1:]], ['feedback: ' + words, 'Answer: ' + answer])
        self.assertEqual(review_page.build_snapshot(self.root).body(key).count(words.encode()), 1)

    def test_feedback_send_reuses_the_log_entry_after_a_slot_write_failure(self) -> None:
        keeper = fixture_member('producer', name='morty')
        page = self.fixture.page
        key = 'page-owner/C1'
        words = 'Adjust the spacing.'
        before = review_page.build_snapshot(self.root)
        body = self.card_body(before, key, 'feedback', words)
        with patch.object(self.status, 'write_slots', side_effect=OSError('The delivery slot cannot be saved.')):
            with self.assertRaisesRegex(OSError, 'The delivery slot cannot be saved.'):
                _ = review_page.submit(self.root, body, self.status, snapshot=before)
        row = change_page.answer_row(page, 'C1')
        entry, = review_events.decode(row['Review log'])
        self.assertTrue(entry.feedback_request_id)
        self.assertIsInstance(self.status.slots(page, 'C1').question, change_page.NoQuestion)

        restarted = change_page.DeliveryStatus(self.root)
        refreshed = review_page.build_snapshot(self.root)
        changed = self.card_body(before, key, 'feedback', 'Use a different size.')
        with self.assertRaises(review_items.ReviewRecordChanged):
            _ = review_page.submit(self.root, changed, restarted, snapshot=refreshed)
        delivery, _ = review_page.submit(self.root, body, restarted, snapshot=refreshed)
        assert isinstance(delivery, change_page.MessageDelivery)
        request = restarted.slots(page, 'C1').question
        assert isinstance(request, change_page.OpenFeedback)
        self.assertEqual(request.question_id, entry.feedback_request_id)
        row = change_page.answer_row(page, 'C1')
        first, moved = review_events.decode(row['Review log'])
        self.assertEqual(first, entry)
        item, = the_list.records(keeper.id)
        self.assertEqual(moved.words, f'moved to List item {item.number}')
        waiting = review_page.build_snapshot(self.root)
        self.assertEqual(waiting.render_body(waiting.records[key], waiting.assets).count(words.encode()), 1)

    def test_waiting_change_accepts_feedback_and_both_verdicts(self) -> None:
        for row, outcome in (('C1', 'works'), ('C2', 'not works')):
            key = 'page-owner/' + row
            ask, _ = review_page.submit(self.root, self.body(key, 'question', 'Which check passed?'), self.status)
            assert isinstance(ask, change_page.MessageDelivery)
            change_page.deliver(ask, self.status)
            question = self.status.slots(ask.page, row).question
            assert isinstance(question, change_page.OpenQuestion)
            snapshot = review_page.build_snapshot(self.root)
            body = self.card_body(snapshot, key, 'feedback', 'Check the spacing.')
            feedback, _ = review_page.submit(self.root, body, self.status, snapshot=snapshot)
            self.deliver_review_message(feedback, self.status)
            self.assertEqual(self.status.slots(ask.page, row).question, question)
            snapshot = review_page.build_snapshot(self.root)
            body = self.card_body(snapshot, key, outcome, 'I checked the layout.')
            verdict, _ = review_page.submit(self.root, body, self.status, snapshot=snapshot)
            assert isinstance(verdict, (change_page.MessageDelivery, change_page.NoMessageDelivery))
            change_page.deliver(change_page.finish_verdict_cleanup(verdict, self.status), self.status)
            self.assertEqual(change_page.answer_row(ask.page, row)['Verdict'], outcome + ': I checked the layout.')
            self.assertIsInstance(self.status.slots(ask.page, row).question, change_page.NoQuestion)

    def test_both_change_pages_refuse_a_second_handoff(self) -> None:
        key = 'page-owner/C1'
        delivery, _ = review_page.submit(self.root, self.body(key, 'validate', 'Check this.'), self.status)
        assert isinstance(delivery, change_page.MessageDelivery)
        change_page.deliver(delivery, self.status)
        path = self.status.path(delivery.page, delivery.row)
        before = (path.read_bytes(), self.fixture.review_list.read_bytes(), list(self.fixture.messages))
        for outcome in ('validate', 'question', 'feedback'):
            with self.subTest(outcome=outcome):
                with self.assertRaisesRegex(question_record.AnswerRefused, 'already with the showrunner'):
                    _ = review_page.submit(self.root, self.body(key, outcome, 'Check this.'), self.status)
                with self.assertRaisesRegex(question_record.AnswerRefused, 'already with the showrunner'):
                    _ = change_page.submit(self.fixture.page, urlencode(self.fixture.answer(
                        outcome=outcome, feedback='Check this.')), self.status)
                self.assertEqual((path.read_bytes(), self.fixture.review_list.read_bytes(), self.fixture.messages), before)

    def test_showrunner_check_returns_a_fault_and_closes_a_success(self) -> None:
        key = 'page-owner/C1'
        delivery,_ = review_page.submit(self.root,self.body(key,'validate'),self.status)
        self.deliver_review_message(delivery,self.status)
        self.assertEqual(next(item.state for item in review_items.read(self.root) if item.key == key),review_items.ReviewState.VALIDATING)
        assert isinstance(delivery, change_page.MessageDelivery)
        now = datetime.now(user_zone())
        review_later.save(key, now + timedelta(days=1))
        _ = change_review.save_verdict(self.fixture.review_list, 'C1', 'not works: the spacing differs',
                                       self.fixture.production, validation_id=delivery.attempt)
        returned = next(item for item in review_items.read(self.root) if item.key == key)
        self.assertEqual(returned.state, review_items.ReviewState.OPEN)
        self.assertIn('the spacing differs', returned.log[-1].words)
        with self.subTest(finding='F007'):
            self.assertTrue(returned.for_you(now), 'The fault is visible in Open.')
            self.assertNotIn(key, review_later.times())
        delivery, _ = review_page.submit(self.root, self.body('page-owner/C2', 'validate'), self.status)
        assert isinstance(delivery, change_page.MessageDelivery)
        change_page.deliver(delivery, self.status)
        before = list(self.fixture.messages)
        self.assertIsInstance(change_review.save_verdict(self.fixture.review_list, 'C2', 'works',
            self.fixture.production, validation_id=delivery.attempt), change_review.VerdictSaved)
        self.assertEqual(next(item.state for item in review_items.read(self.root) if item.key == 'page-owner/C2'),
                         review_items.ReviewState.DONE)
        self.assertEqual(self.fixture.messages, before)
        selected = replace(self.fixture.page, rows=('C2',))
        done = '^this row already has a saved answer$'
        saved = self.fixture.review_list.read_bytes()
        for outcome in change_page.CHANGE_HANDOFFS:
            with self.subTest(outcome=outcome, page='Review'):
                with self.assertRaisesRegex(question_record.AnswerRefused, done):
                    _ = review_page.submit(self.root, self.body('page-owner/C2', outcome, 'Use the new proof.'), self.status)
            with self.subTest(outcome=outcome, page='selected change'):
                body = urlencode(self.fixture.answer('C2', outcome, 'Use the new proof.'))
                with self.assertRaisesRegex(question_record.AnswerRefused, done):
                    _ = change_page.submit(selected, body, self.status)
        self.assertEqual(self.fixture.review_list.read_bytes(), saved)
        self.assertEqual(self.fixture.messages, before)

    def test_validation_messages_keep_the_exchange_id_after_recovery(self) -> None:
        for recovered in (False, True):
            with self.subTest(recovered=recovered):
                case = ReviewPageTests('runTest')
                case.setUp()
                try:
                    delivery, _ = review_page.submit(case.root, case.body('page-owner/C1', 'validate', 'Check this case.'), case.status)
                    assert isinstance(delivery, change_page.MessageDelivery)
                    if recovered:
                        change_page.recover_pending(change_page.DeliveryStatus(case.root))
                        message = case.fixture.messages[-1][2]
                    else:
                        message = delivery.message
                    self.assertIn('Validation id: '+delivery.attempt, message)
                    self.assertIn('--validation '+delivery.attempt, message)
                    self.assertIn('--production page-owner', message)
                    self.assertIn('--row C1', message)
                    self.assertIn('Check this case.', message)
                finally:
                    case.doCleanups()

    def test_page_reuses_the_list_table_and_has_only_this_phases_actions(self) -> None:
        _ = self.question()
        _ = self.legacy_investigation(kind=investigation.InvestigationKind.BUG)
        source = review_page.render(self.root).decode()
        self.assertIn(record_table.STYLE,source)
        self.assertIn(record_table.SCRIPT,source)
        for label in review_page.HEADERS:
            self.assertIn(label+'<span data-sort-mark',source)
        for kind in ('question', 'investigations'):
            self.assertIn(f'data-filter-value="{kind}"',source)
        for kind in ('change', 'investigation', 'proposal', 'efficiency'):
            self.assertNotIn(f'data-filter-value="{kind}"',source)
        cards = ''.join(review_page.build_snapshot(self.root).body(item.key).decode() for item in review_items.read(self.root))
        self.assertRegex(cards, r'<button[^>]*value="works"[^>]*>Works<template data-send-with-words')
        for action in ('Answer','Does not work','Ask showrunner to check','Ask question','Send feedback','Mark read'):
            self.assertIn('>'+action+'</button>',cards)
        self.assertIn('data-later-toggle>Later <span',cards)
        self.assertIn('createPageRefresh(refresh,()=>content.dataset.refreshSeconds)',source)
        self.assertIn('<template data-review-bug-icon>', source)
        self.assertIn('data-refresh-seconds="15.0"',source)

    def test_open_state_replaces_for_you_without_changing_the_user_totals(self) -> None:
        _ = self.decisions()
        _ = self.question()
        _ = self.legacy_investigation()
        _ = self.investigation(False)
        records = review_items.read(self.root)
        actionable = [item for item in records if item.for_you(datetime.now(user_zone()))]
        self.assertEqual(len(actionable), 7, 'The user totals retain all seven actionable records.')
        self.assertEqual({item.type.value for item in actionable},
                         {'question', 'change', 'investigation', 'proposal', 'efficiency'})
        self.assertEqual({item.state.value for item in actionable}, {'Open'})
        self.assertEqual(tuple(state.value for state in review_items.ReviewState), ('Open', 'Validating', 'Waiting', 'Done'))
        self.assertTrue(all(item.actions for item in actionable))
        self.assertEqual(review_items.read(self.root, show='open'), actionable)
        self.assertEqual(review_page.SHOWS,
                         (('all', 'All'), ('open', 'Open'), ('Done', 'Done')))
        for spelling in ('For you', 'for-you', 'for you'):
            with self.subTest(spelling=spelling):
                markup = review_page.render(self.root, show=spelling).decode()
                self.assertIn('data-show="open"', markup)
                self.assertNotIn('data-state="For you"', markup)
                self.assertNotIn('data-filter-value="For you"', markup)
                self.assertNotIn('data-state="Waiting"', markup)

    def test_open_decisions_keep_their_actions_counts_and_queues(self) -> None:
        keys = self.decisions()
        _ = self.question()
        _ = self.investigation()
        _ = self.investigation(False)
        doc = self.fixture.production
        _ = doc.write_text(doc.read_text()+'Status: PRODUCTION — running\n')
        members = staff.snapshot()
        owner = next(row for row in members.rows if row.name == 'page-owner')
        identities = update_registration.QuestionStaff.for_record(members)
        items = {item.key:item for item in review_items.read(self.root)}
        for key in keys:
            with self.subTest(key=key):
                item = items[key]
                self.assertEqual(item.state, 'Open', 'A proposal or efficiency waits in Open.')
                self.assertEqual(item.actions, review_items.DECISION_ACTIONS)
                self.assertTrue(item.for_you(datetime.now(user_zone())), 'Open decisions remain eligible for automation.')
                self.assertIn(item, review_items.read(self.root, show='open'))
                self.assertIn(item, review_items.read(self.root, show='For you'))
                markup = review_page.render(self.root).decode()
                payload = markup.split('data-review-index>',1)[1].split('</script>',1)[0]
                self.assertNotIn(key, {entry['key'] for entry in unpack_index(payload)})
                card = retained_body(review_page.build_snapshot(self.root), key).decode()
                self.assertTrue(all('value="'+action+'"' in card for action in review_items.DECISION_ACTIONS))
        with self.subTest(check='queue and footer totals'):
            counts = footer_counts.read_counts(doc, questions=1, record=members)
            self.assertEqual((counts.proposals, counts.efficiency), (1, 1))
            for kind in ('proposal', 'efficiency'):
                queue = next_item.read_queue(kind, doc)
                self.assertEqual(len(queue.entries), 1)
            instance = self.fixture.temporary / ('showrunner-'+owner.id)
            instance.mkdir()
            line, _ = counts_row.row(instance, [], identities=identities)
            self.assertEqual(line, footer_counts.counts_line(counts), 'The status line keeps the footer totals.')

    def test_show_chips_replace_the_review_select(self) -> None:
        _ = self.question()
        _ = self.investigation(False)
        snapshot = review_page.build_snapshot(self.root)
        for show, _ in review_page.SHOWS:
            with self.subTest(show=show):
                source = snapshot.render(show=show).decode()
                for label in ('Type', 'Show', 'Owner'):
                    key = label.lower()
                    self.assertIn(f'<div class="record-filter-row" role="group" aria-label="{label}"'
                                  + f' data-filter-row="{key}"><span aria-hidden="true">{label}</span>'
                                  + f'<div id="list-{key}">', source)
                status = source.index('<p class="page-status"')
                words = source.index('id="list-search"')
                self.assertIn('</p><div class="record-filter-words">', source[status:words])
                self.assertLess(words, source.index('role="group" aria-label="Type"'))
                self.assertIn('<label class="list-search-label" for="list-search">Search</label>', source)
                group = source.partition('data-filter-row="show"')[2].partition('</div>')[0]
                self.assertTrue(group, 'Show has a second chip row')
                self.assertNotIn('<select id="list-show"', source)
                self.assertNotIn('<label for="list-show">', source)
                self.assertEqual(group.count('aria-pressed="true"'), 1)
                self.assertIn(f'data-filter-value="{show}" aria-pressed="true"', group)
                for value, label in review_page.SHOWS:
                    self.assertIn(f'data-filter-value="{value}"', group)
                    self.assertIn('>'+label+' <b', group)

    def test_filter_index_has_only_filter_and_sort_values(self) -> None:
        _ = self.question('A title with </script><b>text</b> & words?')
        waiting = self.investigation(False, kind=investigation.InvestigationKind.BUG)
        done = self.investigation(kind=investigation.InvestigationKind.BUG)
        _ = investigation.mark_read(done.owner, done.id)
        records = review_items.read(self.root)
        members = staff.snapshot()
        entries = review_page.filter_index(records, members)
        active = [item for item in records if item.state != review_items.ReviewState.DONE
                  and item.type != review_items.ReviewType.CHANGE]
        self.assertEqual(len(entries), len(active))
        self.assertEqual({entry['state'] for entry in entries}, {'Open', 'Waiting'})
        self.assertIn(f'investigation/{waiting.owner}/{waiting.id}', {entry['key'] for entry in entries})
        self.assertEqual(set(entries[0]), {'key', 'id', 'type', 'owner', 'sourceOwner', 'ownerName',
                                        'title', 'state', 'filed', 'updated', 'hiddenUntil', 'sourceName', 'urgency', 'ownerHtml', 'sourceHtml'})
        self.assertEqual([entry['updated'] for entry in entries], [item.times.updated.isoformat() for item in active])
        encoded = review_page.index_json(entries)
        self.assertNotIn('<', encoded)
        self.assertNotIn('&', encoded)
        self.assertEqual(unpack_index(encoded), entries)
        snapshot = review_page.build_snapshot(self.root)
        for show, _ in review_page.SHOWS:
            source = snapshot.render(show=show).decode()
            payload = source.split('data-review-index>', 1)[1].split('</script>', 1)[0]
            self.assertEqual(unpack_index(payload), entries, 'Every Show carries the same complete index.')
            self.assertNotIn('<span data-list-count', source)

    @unittest.skipUnless(shutil.which('firefox'), 'Firefox is required for browser checks')
    def test_browser_empty_state_filter_names_the_state_and_resets_to_all(self) -> None:
        deadline = datetime(2099, 1, 1, tzinfo=user_zone())
        for title in ('Which layout fits?', 'Which test passed?', 'Which color is visible?'):
            key = self.question(title)
            review_later.save(key, deadline)
        markup = browser_markup(self.root)
        probe = r'''<script>
const failures=[];
const clock=Date.now;
try{
 const ordinary=document.querySelector('[data-empty]');
 if(index.size!==3 || [...index.values()].some(entry=>entry.hiddenUntil<=Date.now()))
  failures.push('All three items are parked.');
 const checkEmpty=()=>{
  if(ordinary.hidden || ordinary.textContent!=='No items in this view.' ||
   document.querySelector('[data-empty-result]'))
   failures.push('The page shows its usual empty text while every item is parked.');
 };
 checkEmpty();
 const search=document.querySelector('#list-search');
 search.value='no match';
 search.dispatchEvent(new Event('input',{bubbles:true}));
 checkEmpty();
 const all=document.querySelector('#filter-show-all');
 all.click();
 checkEmpty();

 Date.now=()=>AFTER_LATER;
 search.value='';
 search.dispatchEvent(new Event('input',{bubbles:true}));
 [...document.querySelectorAll('[data-filter-row="show"] [data-filter-value]')]
  .find(button=>button.firstChild.textContent.trim()==='Done').click();
 const table=document.querySelector('.review-queue table');
 const empty=table.querySelector('[data-empty-result]');
 if(empty?.querySelector('[role="status"]').textContent!=='No item matches Show: Done.')
  failures.push('The table names the empty Show filter.');
 empty.querySelector('[data-reset-empty-filters]').click();
 if(table.querySelector('[data-empty-result]') || !table.querySelector('[data-list-item]:not([hidden])') ||
  all.getAttribute('aria-pressed')!=='true' || document.activeElement!==search)
  failures.push('Show all items reveals the Review rows and focuses search.');
}catch(error){failures.push(String(error));}
finally{Date.now=clock;}
fetch('/results',{method:'POST',body:JSON.stringify(failures)});
</script>'''.replace("AFTER_LATER", str(int(deadline.timestamp() * 1000) + 1))
        self.assertEqual(firefox_probe_results(markup.replace("</body>", probe + "</body>", 1).encode()), [[]])

    @unittest.skipUnless(shutil.which('firefox'), 'Firefox is required for browser checks')
    def test_browser_show_chips_keep_counts_address_reload_and_refresh(self) -> None:
        self.use_legacy_change_index()
        self.maxDiff: int | None = None
        question = self.question()
        ready = self.legacy_investigation(kind=investigation.InvestigationKind.BUG)
        waiting = self.investigation(False, kind=investigation.InvestigationKind.BUG)
        finished = self.investigation(kind=investigation.InvestigationKind.BUG)
        _ = investigation.mark_read(finished.owner, finished.id)
        with patch.object(time, 'time', return_value=1794902400):
            _ = review_page.submit(self.root, self.body('page-owner/C1', 'validate'), self.status)
        review_later.save('page-owner/C1', datetime.now(user_zone()) + timedelta(days=1))
        _ = change_review.append_rows(self.fixture.review_list,
            pictured_changes([change_review.Visible('Check the setup.', 'Follow the setup.', 'It completes.')]),
            datetime.now(user_zone()).date(), '', self.fixture.production,
            producers=[self.fixture.unit.id], record=staff.snapshot())
        waiting_change = 'page-owner/C4'
        _ = review_page.submit(self.root, self.body(waiting_change, 'question', 'Which setup did you use?'), self.status)
        validating_keys = ['page-owner/C1']
        waiting_investigation = f'investigation/{waiting.owner}/{waiting.id}'
        done_key = f'investigation/{finished.owner}/{finished.id}'
        open_keys = ['page-owner/C2', 'page-owner/C3', question, f'investigation/{ready.owner}/{ready.id}']
        expected = {'open':open_keys, 'Done':[],
                    'validationKey':validating_keys[0], 'doneKey':done_key,
                    'waitingInvestigation':waiting_investigation, 'waitingChange':waiting_change,
                    'all':open_keys+validating_keys+[waiting_investigation, waiting_change]}
        pages = browser_pages(review_page.build_snapshot(self.root), [show for show, _ in review_page.SHOWS],
                              track_refresh=True)
        setup = r"""<script>
const nativeFetch=fetch,nativeTimeout=setTimeout;
let reviewClock=1794907200000;
Date.now=()=>reviewClock;
let updateAges;
window.setInterval=callback=>{if(callback.name==='updateHandoffAges') updateAges=callback;return 0;};
window.clearInterval=()=>{};
window.refreshRequests=[];
const showPages=PAGES;
window.fetch=async(url,options)=>{
 if(options?.method==='POST') return Response.json({answer:'saved',words_saved:true});
 window.refreshRequests.push(url);
 const show=new URL(url,location.href).searchParams.get('show') || 'open';
 return {ok:true,text:async()=>showPages[show]};
};
</script>""".replace('PAGES', json.dumps(pages).replace('</', '<\\/'))
        probe = r"""<script>
(async()=>{
 const failures=[],check=(ok,label)=>{if(!ok) failures.push(label);};
 const flush=()=>new Promise(resolve=>nativeTimeout(resolve,80));
 const chip=(value,doc=document)=>doc.querySelector('[data-filter-row="show"] [data-filter-value="'+value+'"]');
 const pressed=(doc=document)=>[...doc.querySelectorAll('[data-filter-row="show"] [data-filter-value][aria-pressed="true"]')];
 const selected=(value,doc=document)=>pressed(doc).length===1 && pressed(doc)[0].dataset.filterValue===value;
 const count=(value,doc=document)=>chip(value,doc)?.querySelector('b');
 const mounted=(doc=document)=>[...doc.querySelectorAll('[data-list-item]')];
 const noMountedKey=(key,doc=document)=>mounted(doc).every(row=>row.dataset.key!==key);
 const noMountedState=(state,doc=document)=>mounted(doc).every(row=>row.dataset.state!==state);
 const exactKeys=(value,doc=document)=>{
  const actual=[...doc.querySelectorAll('[data-list-item]')].filter(row=>!row.hidden).map(row=>row.dataset.key).sort();
  return JSON.stringify(actual)===JSON.stringify(EXPECTED[value].slice().sort());
 };
 try{
  await flush();
  check([...document.querySelectorAll('[data-filter-row="show"] [data-filter-value]')].map(button=>button.dataset.filterValue).join('|')===
    'all|open|Done','The Show chips appear in the required order.');
  check(selected('open'),'exactly one Open chip starts pressed');
  check(exactKeys('open'),'F020: Open mounts the exact Open keys');
  check(noMountedKey(EXPECTED.doneKey),'F064: Open does not mount the Done investigation');
  check(noMountedKey(EXPECTED.waitingInvestigation),'F064: Open does not mount the Waiting investigation');
  check(noMountedState('Done'),'F064: the initial Open view mounts no Done rows');
  check(noMountedKey(EXPECTED.validationKey),'Open must not mount the active check.');
  check(count('open')?.textContent===String(EXPECTED.open.length) && count('Done')?.textContent==='0' &&
    count('all')?.textContent===String(EXPECTED.all.length),
    'F001: All counts the active checks outside Open.');
  check(getComputedStyle(chip('all')).opacity==='1','A nonzero All chip has full opacity.');
  const search=document.querySelector('#list-search');
  search.focus();
  search.value='no matching title';search.dispatchEvent(new Event('input'));
  check(document.activeElement===search && search.type==='search' && search.tabIndex===0 &&
   new URLSearchParams(location.hash.slice(1)).get('q')==='no matching title',
   'The search input keeps focus and saves the query in the link.');
  check(count('all')?.textContent==='0' && Number(getComputedStyle(chip('all')).opacity)<1,
   'A zero All chip is dim.');
  search.value='';search.dispatchEvent(new Event('input'));
  {
   chip('all').click();await flush();await flush();
   const row=mounted().find(row=>row.dataset.key===EXPECTED.validationKey),toggle=row?.querySelector('.list-toggle');
   check(selected('all') && exactKeys('all') && row?.dataset.state==='Validating',
    'All shows the active check with the other records.');
   check(document.querySelector('[data-filter-row="owner"] [data-filter-value="all"] b')?.textContent===String(EXPECTED.all.length) &&
    document.querySelector('[data-filter-row="type"] [data-filter-value="all"] b')?.textContent===String(EXPECTED.all.length) &&
    document.querySelector('[data-filter-row="type"] [data-filter-value="change"] b')?.textContent==='4',
    'Owner and Type count the active check in All.');
   check(row?.dataset.parked==='false' && toggle?.tagName==='BUTTON',
    'The active check can open without a Later state.');
   const handoff=row?.querySelector('[data-label="Item"] .review-handoff');
   check(handoff?.textContent==='With page-owner · Validating for 1 h 20 m',
    'The row shows the validator and elapsed time.');
   toggle?.click();
   const form=await readyReviewCard(row);
   check(recordIsOpen(row) && form.textContent.includes('Sends to page-owner') &&
    form.querySelector('[value="question"]')?.textContent==='Ask a question' &&
    recordDetails(row).querySelector('.review-handoff')?.textContent===handoff?.textContent,
    'Open the card with the same elapsed time and send label.');
   reviewClock+=60000;updateAges();
   check(handoff?.textContent==='With page-owner · Validating for 1 h 21 m' &&
    recordDetails(row).querySelector('.review-handoff')?.textContent===handoff?.textContent,
    'The row and card update without a server read.');
   toggle?.click();
   reviewClock-=60000;
   const owner=handoff?.querySelector('span');
   check(owner && getComputedStyle(owner).whiteSpace==='nowrap','The showrunner name stays together.');
   if(innerWidth>960) check(handoff &&
    handoff.getBoundingClientRect().height<=parseFloat(getComputedStyle(handoff).lineHeight)+1,
    'The hand-off text fits on one desktop line.');
   check(/^\d+ (d|h|min)$/.test(row?.querySelector('[data-label="Age"]')?.textContent.trim() || ''),
    'The Age cell retains the age.');
   chip('open').click();await flush();await flush();
  }
  const decisions=()=>[...document.querySelectorAll('[data-list-item]')].filter(row=>
   ['proposal','efficiency'].includes(row.dataset.type));
  check(decisions().length===0,'The table omits decision rows.');
  check(!document.querySelector('[data-list-count]'),
   'The Show chips replace the right count text.');
  const beforeRequests=window.refreshRequests.length,beforeAddress=location.href;
  chip('open')?.click();await flush();
  check(selected('open') && window.refreshRequests.length===beforeRequests && location.href===beforeAddress,
    'pressing the selected chip changes nothing');
  chip('all')?.focus();chip('all')?.click();await flush();await flush();
  const handed=document.querySelector('[data-key="page-owner/C1"]');
  check(handed && !handed.hidden && handed.textContent.includes('With page-owner · Validating for') &&
   handed.querySelector('button.list-toggle'),'All shows the active check and can open its card.');
  check(count('all')?.textContent===String(EXPECTED.all.length),'All counts the active records.');
  check(noMountedKey(EXPECTED.doneKey) &&
    document.querySelector('[data-filter-row="type"] [data-filter-value="investigations"] b').textContent==='2' &&
    document.querySelector('[data-filter-row="owner"] [data-filter-value="all"] b').textContent===String(EXPECTED.all.length),
    'All excludes the completed Bug from the rows, Type counts and Owner counts.');
  check(document.activeElement===chip('all'),'F002: the pressed Show chip keeps focus after the load');
  const ordinary=document.querySelector('[data-key="'+EXPECTED.waitingChange+'"]');
  ordinary?.querySelector('button.list-toggle')?.click();
  const ordinaryForm=await readyReviewCard(ordinary);
  check(ordinary?.dataset.state==='Waiting' && !ordinary.hidden && !ordinaryForm.querySelector('[value="question"]') &&
   !ordinary.querySelector('.review-handoff'), 'An ordinary question stays in Waiting without validation controls.');
  ordinary?.querySelector('button.list-toggle')?.click();
  chip('Done')?.focus();chip('Done')?.click();await flush();await flush();
  check(exactKeys('Done'),'F020: Done mounts the exact keys');
  check(count('Done')?.textContent==='0','F001: Done retains its count after the load');
  check(document.activeElement===chip('Done'),'F002: the pressed Show chip keeps focus after the load');
  chip('all')?.focus();chip('all')?.click();await flush();await flush();
  await showReview();
  check(document.activeElement===chip('all'),'F002: the Show chip keeps focus after refresh');
  const typeChip=()=>document.querySelector('[data-filter-row="type"] [data-filter-value="change"]');
  typeChip().focus();typeChip().click();
  await showReview();
  check(document.activeElement===typeChip(),'F002: the type chip keeps focus after refresh');
  document.querySelector('[data-filter-row="type"] [data-filter-value="all"]').click();
  chip('Done')?.click();await flush();await flush();
  check(selected('Done') && new URLSearchParams(location.hash.slice(1)).get('show')==='Done',
    'A Show chip changes the pressed state and address.');
  check(exactKeys('Done'),'Done selects only completed actions.');
  const counts=[EXPECTED.all.length,EXPECTED.open.length,0].join('|');
  check(['all','open','Done'].map(value=>count(value)?.textContent).join('|')===counts,
    'Show counts exclude the completed Bug.');
  await showReview();
  check(selected('Done') && new URL(window.refreshRequests.at(-1),location.href).searchParams.has('version'),
    'refresh checks the version and retains the pressed Show view');
  const reload=document.createElement('iframe');reload.src='/reload'+location.hash;
  const loaded=new Promise(resolve=>reload.addEventListener('load',resolve,{once:true}));document.body.append(reload);await loaded;
  check(await waitForReview(()=>selected('Done',reload.contentDocument) &&
    reload.contentDocument.querySelector('[data-review]')?.dataset.show==='Done'),
    'a reload keeps the shared Show address');reload.remove();
  for(const value of ['Done','all','open']){
   chip(value)?.click();await flush();await flush();
   check(selected(value),'exactly one chip stays pressed for '+value);
   check(exactKeys(value),'F020: the selected view mounts its exact keys for '+value);
   check(noMountedKey(EXPECTED.doneKey) && noMountedState('Done'),'Done stays hidden under '+value+'.');
   check(decisions().length===0,'Show loads omit the decision rows.');
  }
  chip('all')?.click();await flush();await flush();
  check(['all','open','Done'].map(value=>count(value)?.textContent).join('|')===counts &&
    [...document.querySelectorAll('[data-filter-row="show"] [data-filter-value] b')].every(number=>!number.hidden),
    'All supplies the count for every Show chip');
  const rows=[...document.querySelectorAll('[data-review] [data-filter-row]')];
  const groups=rows.map(row=>row.querySelector(':scope > div'));
  const buttons=[...document.querySelectorAll('[data-filter-row="show"] [data-filter-value]')];
  const labels=groups.map(group=>group.previousElementSibling);
  const words=search.getBoundingClientRect(),typeRow=groups[0].parentElement.getBoundingClientRect();
  const line=document.querySelector('[data-page-status]').getBoundingClientRect();
  const stacked=matchMedia('(max-width:800px)').matches;
  check(words.bottom<=typeRow.top && Math.abs(words.right-typeRow.right)<1,
   'The search input is above Type and ends at the right edge.');
  check(stacked ? words.top>=line.bottom && Math.abs(words.left-typeRow.left)<1 :
   words.left>=line.right &&
   Math.abs((words.top+words.bottom)-(line.top+line.bottom))<2,
   'The search input shares the status row on desktop and spans the row below the status on a phone.');
  check(labels.map(label=>label.textContent).join('|')==='Type|Show|Owner' &&
    rows.every((row,index)=>row.getAttribute('aria-label')===labels[index].textContent),
    'The three filter rows have visible and accessible labels');
  const narrow=matchMedia('(max-width:480px)').matches;
  check(groups.every((group,index)=>{
    const chips=group.getBoundingClientRect(),label=labels[index].getBoundingClientRect();
    return narrow ? chips.left===label.left && chips.top>=label.bottom : chips.left>=label.right;
  }),'Chips align to the right of the label on desktop and below it on narrow screens');
  check(groups.length===3 && groups[1].getBoundingClientRect().top>=groups[0].getBoundingClientRect().bottom &&
    groups[2].getBoundingClientRect().top>=groups[1].getBoundingClientRect().bottom,
    'Show follows Type and Owner follows Show');
  check(buttons.length===3 && buttons.every(button=>button.type==='button' && button.tabIndex===0),
    'Show chips use native keyboard buttons in tab order');
  chip('all')?.focus();
  check(document.activeElement===chip('all'),'a Show chip accepts keyboard focus');
  check(groups.every(group=>
    getComputedStyle(group).gap==='8px' && [...group.querySelectorAll('button')].every(button=>{
     const box=button.getBoundingClientRect();return box.left>=0 && box.right<=innerWidth;
    })),'the three chip rows use even spacing inside the viewport');

  for(const [address,value,ownerSort] of [['?show=Waiting','open'],['?show=validating','open'],
      ['?state=Waiting','open'],['#state=Waiting','open'],['?state=Waiting&show=open','open'],
      ['?show=all#state=Validating','all'],['?state=Waiting#show=Validating','open'],
      ['?show=Waiting#show=Validating','open'],
      ['?show=Waiting&sort=Age&dir=asc#state=Validating&sort=Owner&dir=desc','open',true]]){
   const linked=document.createElement('iframe');
   linked.src='/reload'+address;
   const loaded=new Promise(resolve=>linked.addEventListener('load',resolve,{once:true}));
   document.body.append(linked);await loaded;await flush();await flush();
   check(selected(value,linked.contentDocument) && exactKeys(value,linked.contentDocument),
    'A direct link selects the Show chip and shows its items: '+address);
   if(ownerSort) check(linked.contentDocument.querySelector('[data-sort="2"]').parentElement
    .getAttribute('aria-sort')==='descending',
    'The Review link sorts by Owner in descending order.');
   linked.remove();
  }
  for(const spelling of ['For you','for-you','for you','FOR YOU']){
   const legacyShow=document.createElement('iframe');
   legacyShow.src='/reload#'+new URLSearchParams({show:spelling});
   const loadedShow=new Promise(resolve=>legacyShow.addEventListener('load',resolve,{once:true}));
   document.body.append(legacyShow);await loadedShow;await flush();await flush();
   const legacyPage=legacyShow.contentDocument;
   check(selected('open',legacyPage) && exactKeys('open',legacyPage) &&
    new URLSearchParams(legacyShow.contentWindow.location.hash.slice(1)).get('show')==='open',
    'the legacy Show spelling opens Open: '+spelling);
   legacyShow.remove();
  }
  const ownerChip=(value,doc=document)=>doc.querySelector('[data-filter-row="owner"] [data-filter-value="'+(value ? CSS.escape(staffChipValue(value)) : 'all')+'"]');
  const ownerChips=()=>[...document.querySelectorAll('[data-filter-row="owner"] [data-filter-value]:not([hidden])')];
  const selectedOwner=(doc=document)=>doc.querySelector('[data-filter-row="owner"] [data-filter-value][aria-pressed="true"]');
  const chooseOwner=value=>ownerChip(value).click();
  const chooseType=async value=>{
   const button=document.querySelector('[data-filter-row="type"] [data-filter-value="'+(value || 'all')+'"]');
   if(!button.hidden){button.click();return;}
   const params=new URLSearchParams(location.hash.slice(1));params.set('type',value);
   const changed=new Promise(resolve=>addEventListener('hashchange',resolve,{once:true}));
   location.hash=params;await changed;
  };
  chip('open').click();await flush();await flush();
  const builder=document.querySelector('[data-type="bug"]').dataset.sourceOwner;
  const builderChip=ownerChip(builder),builderName=builderChip.querySelector('.staff-name');
  check(builderName?.dataset.colorText==='role.unit-director' &&
    getComputedStyle(builderName).color!==getComputedStyle(builderChip).color,
    'An unselected Owner name uses its role color');
  chooseOwner(builder);
  check(builderChip.getAttribute('aria-pressed')==='true' &&
    getComputedStyle(builderName).color===getComputedStyle(builderChip).color,
    'A selected Owner name inherits the chip color');
  await chooseType('question');
  check(ownerChips().length===2 && ownerChips()[0].textContent==='All 1' &&
    ownerChips().some(button=>button.textContent==='page-owner 1') &&
    ownerChip(builder).hidden,
    'F007: Owner lists only owners with the selected type and words in any Show.');
  check(filterControl.ownerId(selectedOwner())==='' && !new URLSearchParams(location.hash.slice(1)).get('owner') &&
    ['all','open','Done'].map(value=>count(value)?.textContent).join('|')==='1|1|0',
    'F007: an owner without the selected type resets to All with matching counts.');
  check([...document.querySelectorAll('[data-list-item]')].filter(row=>!row.hidden).length===1,
    'F007: the question appears after the owner resets.');
  await chooseType('investigations');
  check(ownerChips().some(button=>filterControl.ownerId(button)===builder) && ownerChips()[0].textContent==='All 1',
    'a type change restores owners and counts');
  chooseOwner(builder);chip('all').click();await flush();await flush();
  check(ownerChips()[0].textContent==='All 2' && filterControl.ownerId(selectedOwner())===builder,
    'Show limits Owner counts and retains an owner with matching loaded rows');
  chip('open').click();await flush();await flush();
  await chooseType('question');chooseOwner(filterControl.ownerId(ownerChips().find(button=>button.dataset.ownerName==='page-owner')));
  chip('Done').click();await flush();await flush();
  check(ownerChips().length===2 && ownerChips()[0].textContent==='All 0' && filterControl.ownerId(selectedOwner())!=='' &&
    ownerChips()[1].textContent==='page-owner 0',
    'Show retains the selected owner with a zero count.');
  chip('open').click();await flush();await flush();
  check(ownerChips().length===2 && ownerChips()[0].textContent==='All 1','Show restores matching owners');
  await chooseType('investigations');chooseOwner(builder);
  await showReview();
  check(filterControl.ownerId(selectedOwner())===builder && ownerChips()[0].textContent==='All 1' &&
    ownerChips().every(button=>button.querySelector('b').textContent!=='0'),'refresh retains the matching owner list and selection');
  const legacy=document.createElement('iframe');
  legacy.src='/reload#'+new URLSearchParams({owner:builder,type:'question',show:'open'});
  const legacyLoaded=new Promise(resolve=>legacy.addEventListener('load',resolve,{once:true}));document.body.append(legacy);
  await legacyLoaded;await flush();await flush();
  check(filterControl.ownerId(selectedOwner(legacy.contentDocument))==='' &&
    [...legacy.contentDocument.querySelectorAll('[data-list-item]')].filter(row=>!row.hidden).length===1 &&
    !new URLSearchParams(legacy.contentWindow.location.hash.slice(1)).get('owner'),
    'F007: a legacy owner without the selected type resets to All.');legacy.remove();
  await chooseType('question');
  const navigated=new Promise(resolve=>addEventListener('hashchange',resolve,{once:true}));
  location.hash=new URLSearchParams({owner:'builder-unit',type:'investigations',show:'open'});
  await navigated;await flush();await flush();
  check(filterControl.ownerId(selectedOwner())===builder && [...document.querySelectorAll('[data-list-item]')].filter(row=>!row.hidden).length===1,
    'F004: hash navigation resolves an owner name whose chip was hidden by Questions');
  const translated=document.createElement('iframe');
  translated.src='/reload#'+new URLSearchParams({legacy:'investigation',owner:'no-investigations',type:'investigation',show:'not-read'});
  const translatedLoaded=new Promise(resolve=>translated.addEventListener('load',resolve,{once:true}));
  document.body.append(translated);await translatedLoaded;await flush();await flush();
  const translatedPage=translated.contentDocument,translatedAddress=new URLSearchParams(translated.contentWindow.location.hash.slice(1));
  check(filterControl.ownerId(selectedOwner(translatedPage))==='' &&
    selectedOwner(translatedPage).textContent==='All 1' &&
    !translatedAddress.get('owner') && !translatedAddress.has('source-owner') &&
    [...translatedPage.querySelectorAll('[data-list-item]')].filter(row=>!row.hidden).length===1 &&
    count('open',translatedPage)?.textContent==='1',
    'F003: a legacy investigation reset clears both owner constraints and shows the All rows');
  translated.remove();
  await chooseType('question');chooseOwner(filterControl.ownerId(ownerChips().find(button=>button.dataset.ownerName==='page-owner')));
  const questionOwner=filterControl.ownerId(selectedOwner());
  const hasEmptyOwnerSelection=()=>ownerChips().length===2 && ownerChips()[0].textContent==='All 0' &&
   filterControl.ownerId(selectedOwner())===questionOwner && selectedOwner().textContent==='page-owner 0';
  const question=document.querySelector('[data-type="question"]');question.querySelector('.list-toggle').click();await readyReviewCard(question);
  const form=recordDetails(question).querySelector('[data-review-form]');form.elements.feedback.value='Use this layout.';
  form.elements.feedback.dispatchEvent(new Event('input',{bubbles:true}));
  const saved=nextSaveRefresh();form.querySelector('[value="answer"]').click();await saved;
  check(hasEmptyOwnerSelection() && !question.isConnected && count('all').textContent==='0',
    'A save removes the completed question from the Owner and Show counts.');
  await showReview();
  check(hasEmptyOwnerSelection() && count('all').textContent==='0',
    'Refresh keeps the completed question out of the counts.');
 }catch(error){failures.push(String(error));}
 await nativeFetch('/results',{method:'POST',body:JSON.stringify(failures)});
})();</script>""".replace('EXPECTED', json.dumps(expected))
        base = pages['open'].replace('<head>', '<head>'+setup, 1)
        body = base.replace('</body>', probe+'</body>').encode()
        for width in (1440, 390):
            with self.subTest(width=width):
                self.assertEqual(self.firefox_probe_results(body, width=width, reload_page=base.encode()), [[]])

    @unittest.skipUnless(shutil.which('firefox'), 'Firefox is required for browser checks')
    def test_filter_counts_share_the_complete_index(self) -> None:
        self.use_legacy_change_index()
        _ = self.question()
        _ = self.investigation(False, kind=investigation.InvestigationKind.BUG)
        parked = investigation.write_record(self.fixture.unit.id, 'Later count fixture', 'Read the log.',
                                    waiting_why='The owner checks the log.', kind=investigation.InvestigationKind.BUG)
        deadline = datetime(2099, 1, 1, tzinfo=user_zone())
        review_later.save(f'investigation/{parked.owner}/{parked.id}', deadline)
        _ = review_page.submit(self.root, self.body('page-owner/C1', 'works'), self.status)
        pages = browser_pages(review_page.build_snapshot(self.root), [show for show, _ in review_page.SHOWS],
                              track_refresh=True)
        setup = r"""<script>
const nativeFetch=fetch,nativeTimeout=setTimeout;
window.setInterval=()=>0;window.clearInterval=()=>{};
const showPages=PAGES;
window.fetch=async(url,options)=>{
 if(options?.method==='POST'){window.didSave=true;return Response.json({answer:'saved',words_saved:true});}
 const show=new URL(url,location.href).searchParams.get('show') || 'open';
 const page=new DOMParser().parseFromString(showPages[show],'text/html');
 if(window.didSave){const payload=page.querySelector('[data-review-index]'),entries=JSON.parse(payload.textContent);
  entries.r=entries.r.filter(entry=>entry[2]!==0);
  entries.r.find(entry=>entry[0]==='page-owner/C2')[6]=2;payload.textContent=JSON.stringify(entries);}
 return {ok:true,text:async()=>page.documentElement.outerHTML};
};
</script>""".replace('PAGES', json.dumps(pages).replace('</', '<\\/'))
        probe = r"""<script>
(async()=>{
 const failures=[],check=(ok,label)=>{if(!ok) failures.push(label);};
 const flush=()=>new Promise(resolve=>nativeTimeout(resolve,120));
 const show=value=>document.querySelector('[data-filter-row="show"] [data-filter-value="'+value+'"]');
 const type=value=>document.querySelector('[data-filter-row="type"] [data-filter-value="'+value+'"]');
 const counts=selector=>[...document.querySelectorAll(selector+' b')].map(node=>Number(node.textContent)).join('|');
 const search=value=>{const field=document.querySelector('#list-search');field.value=value;field.dispatchEvent(new Event('input'));};
 try{
  await flush();
  check(!document.querySelector('[data-list-count]'),'The Show chips replace the right count text.');
  check(counts('[data-filter-row="show"] [data-filter-value]')==='4|3|0','The index counts states outside the rendered view.');
  const allCount=show('all').querySelector('b');
  const nativeNow=Date.now,deadline=Date.parse(LATER_DEADLINE);
  let crossedDeadline=false;
  try{
   Date.now=()=>deadline-1;
   Object.defineProperty(allCount,'textContent',{configurable:true,set(value){
    delete this.textContent;
    this.textContent=value;
    Date.now=()=>deadline;
    crossedDeadline=true;
   }});
   search('Later count fixture');
   check(crossedDeadline && counts('[data-filter-row="show"] [data-filter-value]')==='0|0|0',
    'Show counts add up when a Later item becomes eligible after the All count.');
   search('Later count fixture');
   check(counts('[data-filter-row="show"] [data-filter-value]')==='1|0|0','The next render counts the Waiting item.');
   search('Latr cuont fixture');
   check(counts('[data-filter-row="show"] [data-filter-value]')==='1|0|0','List 817: the filter allows a typing error.');
  }finally{
   delete allCount.textContent;
   Date.now=nativeNow;
   search('');
  }
  const ownerChip=value=>document.querySelector('[data-filter-row="owner"] [data-filter-value="'+(value ? CSS.escape(staffChipValue(value)) : 'all')+'"]');
  const selectedOwner=()=>document.querySelector('[data-filter-row="owner"] [data-filter-value][aria-pressed="true"]');
  const builder=document.querySelector('[data-type="change"]').dataset.sourceOwner;
  const chooseOwner=value=>ownerChip(value).click();
  show('all').click();await flush();await flush();
  chooseOwner(builder);
  check(counts('[data-filter-row="show"] [data-filter-value]')==='1|0|0','Show counts use the selected owner.');
  check(type('change').querySelector('b').textContent==='2' && type('investigations').querySelector('b').textContent==='1',
   'Type counts include the rows that appear if the Owner filter returns to All.');
  type('change').click();
  check(filterControl.ownerId(selectedOwner())==='' && counts('[data-filter-row="show"] [data-filter-value]')==='2|2|0',
   'F007: an owner without the selected type resets to All.');
  const bugPlace=new URLSearchParams(location.hash.slice(1));bugPlace.set('type','investigations');
  const bugSelected=new Promise(resolve=>addEventListener('hashchange',resolve,{once:true}));
  location.hash=bugPlace;await bugSelected;
  chooseOwner(builder);show('open').click();await flush();await flush();
  check(filterControl.ownerId(selectedOwner())===builder && counts('[data-filter-row="show"] [data-filter-value]')==='1|0|0' &&
   [...document.querySelectorAll('[data-list-item]')].every(row=>row.hidden),
   'F007: the user case keeps an owner with rows in another Show.');
  show('all').click();await flush();await flush();
  check(counts('[data-filter-row="show"] [data-filter-value]')==='1|0|0','Show counts combine the type and owner.');
  search('gate');
  check(counts('[data-filter-row="show"] [data-filter-value]')==='1|0|0' && ownerChip('').textContent==='All 1',
   'All counts combine the words, owner, type and Show filters.');
  search('');chooseOwner('');type('all').click();show('open').click();await flush();await flush();
  type('change').click();
  check(counts('[data-filter-row="show"] [data-filter-value]')==='2|2|0','Show counts use the selected type.');
  search('Numbered');
  check(counts('[data-filter-row="show"] [data-filter-value]')==='1|1|0','Show counts use the words filter.');
  check(type('change').querySelector('b').textContent==='1' && type('question').querySelector('b').textContent==='0',
   'Type counts use the words filter and Show.');
  check(selectedOwner().textContent==='All 1',
   'Owner counts use the type, Show and words.');
  search('no matching title');
  check(counts('[data-filter-row="show"] [data-filter-value]')==='0|0|0' && [...document.querySelectorAll('[data-filter-row="type"] [data-filter-value] b')].every(n=>n.textContent==='0') &&
   selectedOwner().textContent==='All 0',
   'An empty filtered view has zero in every applicable count.');
  search('');show('all').click();await flush();await flush();
  check(type('change').querySelector('b').textContent==='2','Type counts include the selected Show.');
  check(type('question').hidden,'Questions are absent from the Review Type choices.');
  const place=new URLSearchParams(location.hash.slice(1));place.set('type','question');
  const navigated=new Promise(resolve=>addEventListener('hashchange',resolve,{once:true}));
  location.hash=place;await navigated;
  const row=document.querySelector('[data-list-item][data-type="question"]');
  row.querySelector('.list-toggle').click();await readyReviewCard(row);
  const form=recordDetails(row).querySelector('form');form.elements.feedback.value='Use the first layout.';
  form.elements.feedback.dispatchEvent(new Event('input',{bubbles:true}));
  const saved=nextSaveRefresh();
  form.requestSubmit(form.querySelector('[value="answer"]'));await saved;
  check(counts('[data-filter-row="show"] [data-filter-value]')==='0|0|0','A save removes the completed entry from all Show counts.');
  await showReview();
  check(counts('[data-filter-row="show"] [data-filter-value]')==='0|0|0','A refresh retains the saved state from the server index.');
  type('change').click();
  check(counts('[data-filter-row="show"] [data-filter-value]')==='2|1|0','A refresh replaces an unsaved entry in the index.');
 }catch(error){failures.push(String(error));}
 await nativeFetch('/result',{method:'POST',body:JSON.stringify(failures)});
})();</script>""".replace('LATER_DEADLINE', json.dumps(deadline.isoformat()))
        for width in (1440, 390):
            with self.subTest(width=width):
                base = pages['open'].replace('<head>', '<head>'+setup, 1)
                body = base.replace('</body>', probe+'</body>').encode()
                self.assertEqual(self.firefox_probe_results(body, width=width, reload_page=base.encode()), [[]])

    @unittest.skipUnless(shutil.which('firefox'), 'Firefox is required for browser checks')
    def test_question_chip_counts_match_rows_while_a_saved_followup_awaits_refresh(self) -> None:
        answered = self.question()
        remaining = self.question('What should the header say?')
        other_source = fixture_member('unit', name='other-source', parent=self.fixture.unit.parent)
        _ = self.fixture.file_user_question('What should the footer say?', asker=other_source)
        other_owner = fixture_member('showrunner', name='other-owner')
        other_question = self.fixture.file_user_question('Which label should the button use?', asker=other_source)
        records = [replace(item, owner=other_owner.id) if item.key == other_question else item
                   for item in review_items.read(self.root)]
        with patch_snapshot_records(records):
            cache = review_page.ReviewSnapshotCache(self.root, start_worker=False)
            initial = cache.get()
            markup = browser_pages(initial, ('open',))['open']
        saved = cache.save(self.card_body(initial, answered, 'question', 'Can the compact layout show all controls?'),
                           self.status)
        assert isinstance(saved.detail, review_page.ConfirmedReviewDetail)
        index = {entry['key']: entry for entry in unpack_index(review_page.index_json(
            review_page.build_snapshot(self.root).entries))}
        self.assertTrue(index[answered].get('answering'))
        self.assertFalse(index[remaining].get('answering', False))
        saved_response = json.dumps({'answer': saved.answer, 'words_saved': saved.words_saved,
                                     'state': 'Waiting', 'type': 'question', 'later': 0,
                                     'detail_html': saved.detail.body}).replace('</', '<\\/')
        place = '#' + urlencode({'show': 'all', 'type': 'question', 'owner': answered.split('/')[1],
                                  'source-owner': self.fixture.unit.id})
        setup = '<script>history.replaceState(null, "", '+json.dumps(place)+');</script>'
        probe = r'''<script>
(async()=>{
 const failures=[],check=(ok,message)=>{if(!ok) failures.push(message);};
 const content=document.querySelector('[data-review]'),fetchPage=window.fetch;
 const answered=ANSWERED,remaining=REMAINING;
 const rows=()=>[...content.querySelectorAll('[data-list-item]:not([hidden])')];
 const chip=(kind,value)=>content.querySelector('[data-filter-row="'+kind+'"] [data-filter-value="'+CSS.escape(value)+'"]');
 const ownerChip=id=>chip('owner',id ? staffChipValue(id) : 'all');
 const checkCounts=expected=>{
  const shown=rows().length;
  check(shown===expected,'Expected '+expected+' visible Questions, got '+shown+'.');
  for(const kind of ['type','show','owner']){
   const selected=content.querySelector('[data-filter-row="'+kind+'"] [data-filter-value][aria-pressed="true"]');
   check(selected?.querySelector('b')?.textContent===String(shown),
    'The selected '+kind+' chip counts the visible Questions.');
  }
 };
 let releaseRefresh;
 const refreshResponse=new Promise(resolve=>{releaseRefresh=resolve;});
 window.fetch=(url,options)=>{
  const fields=options?.method==='POST' && new URLSearchParams(options.body);
  if(fields && fields.get('row')===answered && fields.get('outcome')==='question')
   return Promise.resolve(Response.json(SAVED_RESPONSE));
  const params=new URL(url,location.href).searchParams;
  if(params.has('version') && !params.has('body')) return refreshResponse;
  return fetchPage(url,options);
 };
 try{
  frameElement.style.width='1280px';frameElement.style.height='720px';
  check(content.dataset.show==='all' &&
   chip('type','question').getAttribute('aria-pressed')==='true',
   'Review starts with Show All and the Question type.');
  const row=rows().find(item=>item.dataset.key===answered);
  const owner=ownerChip(row.dataset.owner);
  check(owner.getAttribute('aria-pressed')==='true' && owner.querySelector('b').textContent==='2',
   'The selected Owner chip excludes the Question from the other source.');
  checkCounts(2);
  row.querySelector('.list-toggle').click();
  const form=await readyReviewCard(row);
  const saved=new Promise(resolve=>{
   const observer=new MutationObserver(()=>{
    if(!form.dataset.sending){observer.disconnect();resolve();}
   });
   observer.observe(form,{attributes:true,attributeFilter:['data-sending']});
  });
  form.elements.feedback.value='Can the compact layout show all controls?';
  form.elements.feedback.dispatchEvent(new Event('input',{bubbles:true}));
  form.requestSubmit(form.querySelector('[value="question"]'));
  if(!form.dataset.sending) throw new Error('The Question follow-up did not start.');
  await saved;
  const status=form.querySelector('[data-send-status]');
  check(status.textContent==='' && status.hidden,'The saved Question follow-up leaves the status empty and hidden.');
  check(rows()[0]?.dataset.key===remaining,'The other Question stays visible.');
  checkCounts(1);
  check(!chip('show','Waiting'), 'Review has no Waiting chip.');
  const other=ownerChip(OTHER_OWNER),all=ownerChip('');
  const otherCount=Number(other.querySelector('b').textContent),allCount=Number(all.querySelector('b').textContent);
  check(otherCount===1 && allCount===3,'The other Owner and All counts include Questions from the other source.');
  other.click();
  check(other.getAttribute('aria-pressed')==='true' && !new URLSearchParams(location.hash.slice(1)).has('source-owner'),
   'Selecting another Owner clears the source filter.');
  check(rows().length===otherCount && rows()[0]?.dataset.key===OTHER_QUESTION,
   'The other Owner count equals the number of Questions after the click.');
  all.click();
  check(rows().length===allCount,'The All count equals the number of Questions after the click.');
  const answers=chip('type','response');
  check(!answers.hidden && answers.textContent.trim()==='Answers 1','Answers counts the waiting question under Show All.');
  chip('show','open').click();
  check(answers.textContent.trim()==='Answers 0','Open excludes the waiting question from the Answers count.');
  answers.click();
  check(content.dataset.show==='open' && rows().length===0,'Answers under Open excludes the waiting question.');
  chip('show','all').click();
  check(content.dataset.show==='all' && rows().length===1 &&
   rows()[0].dataset.key===answered && rows()[0].dataset.state==='Waiting',
   'Answers under All shows the question that waits for a reply.');
  const answer=rows()[0];
  check(answer.querySelector('.list-state').textContent==='Answering','The Answers row displays Answering.');
  check(JSON.parse(answer.dataset.sortValues)[4]==='Answering','State sort uses Answering.');
  const input=content.querySelector('#list-search');
  const search=text=>{input.value=text;input.dispatchEvent(new Event('input'));};
  search('answering');
  check(rows().length===1 && rows()[0].dataset.key===answered && answers.querySelector('b').textContent==='1',
   'Search finds the Answering row and the Answers count matches.');
  search('waiting');
  check(rows().length===0 && answers.querySelector('b').textContent==='0','Search uses the displayed state.');
 }catch(error){failures.push(String(error));}
 finally{releaseRefresh(Response.json({version:content.dataset.version,facts:pageRefreshFacts()}));}
 await fetchPage('/results',{method:'POST',body:JSON.stringify(failures)});
})();</script>'''.replace('ANSWERED', json.dumps(answered)).replace('REMAINING', json.dumps(remaining)).replace(
            'OTHER_OWNER', json.dumps(other_owner.id)).replace('OTHER_QUESTION', json.dumps(other_question)).replace(
            'SAVED_RESPONSE', saved_response)
        page = markup.replace('<head>', '<head>'+setup, 1).replace('</body>', probe+'</body>', 1)
        self.assertEqual(self.firefox_probe_results(page.encode()), [[]])

    @unittest.skipUnless(shutil.which('firefox'), 'Firefox is required for browser checks')
    def test_response_and_list_ask_take_delivery_lock_before_owner(self) -> None:
        from concurrent.futures import ThreadPoolExecutor
        from scripts.review_links import list_question_delivery

        owner = self.ready_submission_recipient()
        key = self.file_response(owner.id)
        item = review_page.build_snapshot(self.root).records[key]
        assert isinstance(item.source, review_items.QuestionSource)
        record = item.source.record
        members = staff.snapshot()
        answer_sources.file_saved_question(record, members, required=True)
        source = answer_sources.conversation_source(record, members)
        assert source is not None
        keeper = source.destination.keeper
        identity = f"L{source.destination.number}"
        barrier = threading.Barrier(2, timeout=TEST_HANG_GUARD_SECS)
        local = threading.local()
        delivery = self.status.locked
        owners = update_registration.wrap_question_locks

        @contextmanager
        def locked() -> Generator[None]:
            with delivery():
                local.depth = getattr(local, "depth", 0) + 1
                try:
                    yield
                finally:
                    local.depth -= 1

        @contextmanager
        def checked(*ids: staff.StaffId) -> Generator[None]:
            self.assertGreater(getattr(local, "depth", 0), 0)
            with owners(*ids):
                yield

        def review_save() -> None:
            _ = barrier.wait()
            _ = review_page.submit_response(item, "question", "Which width?", self.status,
                                            lambda: item, request="review-width")

        def list_save() -> None:
            _ = barrier.wait()
            _ = list_question_delivery.ask_question(keeper, identity,
                list_records.PageRequest("list-height", "question", "Which height?"), self.status)

        with (patch.object(self.status, "locked", locked),
              patch.object(update_registration, "wrap_question_locks", checked),
              ThreadPoolExecutor(max_workers=2) as pool):
            saves = [pool.submit(review_save), pool.submit(list_save)]
            for save in saves:
                save.result(timeout=TEST_HANG_GUARD_SECS)
        conversation = list_records.load(keeper, identity).conversation
        assert conversation is not None
        self.assertCountEqual([message.words for message in conversation.messages[-2:]], ["Which width?", "Which height?"])

    def test_pending_followup_counts_and_shows_under_all_and_answers_in_open(self) -> None:
        waiting_change = 'page-owner/C1'
        _ = review_page.submit(self.root, self.body(waiting_change, 'question', 'Which setup did you use?'), self.status)
        key = self.file_response(self.ready_submission_recipient().id)
        cache = review_page.ReviewSnapshotCache(self.root, start_worker=False)
        body = self.card_body(cache.get(), key, 'question', 'Can I use the wide layout on a phone?')
        _ = cache.save(body, self.status)
        records = [item for item in review_items.read(self.root) if item.key in (waiting_change, key)]
        with patch_snapshot_records(records):
            markup = browser_markup(self.root)
        probe = r'''<script>
(async()=>{
 const failures=[],check=(ok,message)=>{if(!ok) failures.push(message);};
 const review=document.querySelector('[data-review]');
 const type=value=>review.querySelector('[data-filter-row="type"] [data-filter-value="'+value+'"]');
 try{
  for(const value of ['response','all']){
   const button=type(value);
   check(button.querySelector('b').textContent==='1',value+' counts the pending follow-up before selection.');
   button.click();
   const rows=[...review.querySelectorAll('[data-list-item]:not([hidden])')];
   check(button.getAttribute('aria-pressed')==='true' && review.dataset.show==='open',
    value+' keeps Open selected.');
   check(button.querySelector('b').textContent==='1',value+' counts the pending follow-up after selection.');
   check(rows.length===1 && rows[0].dataset.key===FOLLOWUP_KEY && rows[0].dataset.state==='Waiting',
    value+' shows the pending follow-up.');
  }
 }catch(error){failures.push(String(error));}
 await fetch('/results',{method:'POST',body:JSON.stringify(failures)});
})();</script>'''.replace('FOLLOWUP_KEY', json.dumps(key))
        page = markup.replace('</body>', probe+'</body>').encode()
        self.assertEqual(self.firefox_probe_results(page, width=1280), [[]])

    @unittest.skipUnless(shutil.which('firefox'), 'Firefox is required for browser checks')
    def test_each_review_chip_counts_the_rows_after_its_click(self) -> None:
        question = self.question()
        other_question = self.question('What should the other owner check?')
        _ = self.investigation(False)
        _ = self.file_response(self.ready_submission_recipient().id)
        opened = for_you.ForYouRow(f'action/{uuid4()}', 'action', 'Restore access', '', 'natedev',
                                  '/tmp', 'builder-unit', '', '', '2026-11-17T15:00:00+00:00',
                                  'open', 'manual', '')
        completed = replace(opened, key=f'action/{uuid4()}', title='Completed action', status='done')
        other = fixture_member('showrunner', name='other-owner')
        records = [replace(item, owner=other.id)
                   if item.key == other_question or item.type == review_items.ReviewType.CHANGE else item
                   for item in review_items.read(self.root)]
        with (patch_snapshot_records(records),
              patch.object(for_you, 'read', return_value=for_you.ForYouSnapshot((opened, completed), (), members=staff.snapshot()))):
            markup = browser_markup(self.root, show='all')
        probe = r'''<script>
(async()=>{
 const failures=[],check=(ok,message)=>{if(!ok) failures.push(message);};
 const review=document.querySelector('[data-review]');
 const rows=()=>[...review.querySelectorAll('[data-list-item]:not([hidden])')];
 const chip=(group,value)=>review.querySelector('[data-filter-row="'+group+'"] [data-filter-value="'+
  CSS.escape(group==='owner' ? staffChipValue(value) : value)+'"]');
 const question=QUESTION,owner=question.split('/')[1];
 const place=(type='question',show='all')=>{
  history.replaceState({recordTable:{opened:[]}},'','#'+new URLSearchParams({show,type,owner}));
  dispatchEvent(new HashChangeEvent('hashchange'));
 };
 const clickAndCheck=button=>{
  const label=button.textContent.trim(),count=Number(button.querySelector('b').textContent);
  button.click();
  check(rows().length===count,label+' shows '+rows().length+' rows after the click.');
 };
 const fetchPage=window.fetch;
 window.fetch=(url,options)=>{
  const fields=options?.method==='POST' && new URLSearchParams(options.body);
  if(fields && fields.get('row')===question && fields.get('outcome')==='answer')
   return Promise.resolve(Response.json({answer:'Use wide cards.',words_saved:true,state:'Done'}));
  const params=new URL(url,location.href).searchParams;
  if(params.has('version') && !params.has('body'))
   return Promise.resolve(Response.json({version:review.dataset.version,facts:pageRefreshFacts()}));
  return fetchPage(url,options);
 };
 try{
  frameElement.style.width='1280px';frameElement.style.height='900px';
  window.matchMedia=()=>({matches:true});
  place();
  check(rows().length===1 && rows()[0].dataset.key===question,'The Question starts in the selected view.');
  const buttons=[...review.querySelectorAll('[data-filter-row] [data-filter-value]')].filter(button=>!button.hidden);
  for(const button of buttons){place();clickAndCheck(button);}
  place('investigations');clickAndCheck(chip('type','investigations'));
  place();
  clickAndCheck(chip('type','for-you'));
  check(review.dataset.show==='open' && rows().length===1 && rows()[0].dataset.state==='Open',
   'For you opens the single Open action from All.');
  clickAndCheck(chip('show','all'));
  check(rows().length===1,'For you in All leaves out the Done action (nate, Nov 28).');
  clickAndCheck(chip('type','for-you'));
  check(review.dataset.show==='all','The selected For you chip keeps All.');
  place('response','Validating');
  clickAndCheck(chip('type','response'));
  check(review.dataset.show==='open' && rows().length===1 && rows()[0].dataset.type==='response',
   'Answers opens the single response from Validating.');
  place();
  const [row]=rows();
  row.querySelector('.list-toggle').click();
  const form=await readyReviewCard(row);
  const saved=new Promise(resolve=>{
   const observer=new MutationObserver(()=>{
    if(!form.dataset.sending){observer.disconnect();resolve();}
   });
   observer.observe(form,{attributes:true,attributeFilter:['data-sending']});
  });
  form.elements.feedback.value='Use wide cards.';form.elements.feedback.dispatchEvent(new Event('input',{bubbles:true}));
  form.requestSubmit(form.querySelector('[value="answer"]'));
  if(!form.dataset.sending) throw new Error('Answer did not start.');
  await saved;
  const emptyResult=review.querySelector('[data-empty-result]:not([hidden]) [role="status"]');
  check(rows().length===0 && review.querySelector('[data-empty]').hidden && emptyResult?.textContent.startsWith('No item matches '),
   'Answer empties the selected Question view and the empty row names the filter: '+emptyResult?.textContent);
  for(const button of [chip('type','question'),chip('show','all'),chip('owner',owner)]){
   check(button.getAttribute('aria-pressed')==='true' && button.querySelector('b').textContent==='0',
    'The selected chip displays zero in the empty view.');
   clickAndCheck(button);
  }
  for(const button of buttons){place();if(!button.hidden) clickAndCheck(button);}
 }catch(error){failures.push(String(error));}
 await fetchPage('/results',{method:'POST',body:JSON.stringify(failures)});
})();</script>'''.replace('QUESTION', json.dumps(question))
        self.assertEqual(self.firefox_probe_results(markup.replace('</body>', probe+'</body>', 1).encode()), [[]])

    @unittest.skipUnless(shutil.which('firefox'), 'Firefox is required for browser checks')
    def test_owner_counts_follow_the_type_and_show_chips(self) -> None:
        _ = self.decisions()
        _ = self.question()
        with patch.object(the_list, "file_exchanges", side_effect=OSError("The List save failed.")):
            _ = self.investigation()
        _ = investigation.write_record(self.fixture.unit.id, 'Check the build', 'Which step stopped?',
                               waiting_why='The owner checks the build.', kind=investigation.InvestigationKind.BUG)
        owner = self.ready_submission_recipient()
        _ = self.file_response(owner.id)
        examples = {item.type: item for item in review_items.read(self.root)}
        owners = {fixture_member('showrunner', name=name).id: name
                  for name in ('natedev', 'second-owner', 'third-owner')}
        state_type = review_items.ReviewState
        kinds = tuple(kind for kind in review_items.REVIEW_TYPES if kind != review_items.ReviewType.CHANGE)
        records: list[review_items.ReviewItem] = []
        for owner_index, owner in enumerate(owners):
            for type_index, kind in enumerate(kinds):
                states = ((state_type.OPEN, state_type.DONE) if kind == review_items.ReviewType.RESPONSE
                          else (state_type.OPEN, state_type.WAITING, state_type.DONE))
                record_states = list(states)
                for offset in range(owner_index + type_index):
                    record_states.append(states[(type_index + offset) % len(states)])
                for number, state in enumerate(record_states, 1):
                    key = f'{kind}/{owner}/{number}'
                    records.append(replace(examples[kind], key=key, id=key, owner=owner, source_unit=owner,
                                           state=state, actions=()))

        show_states = {'open': (state_type.OPEN,),
                       'all': review_items.selected_states('active')}
        expected: dict[str, dict[str, dict[str, int]]] = {}
        for show, selected_states in show_states.items():
            expected[show] = {}
            for kind, types in (
                    ('', (review_items.ReviewType.QUESTION, review_items.ReviewType.RESPONSE, review_items.ReviewType.BUG)),
                    ('question', (review_items.ReviewType.QUESTION,)),
                    ('response', (review_items.ReviewType.RESPONSE,)),
                    ('investigations', (review_items.ReviewType.BUG,))):
                counts = {str(owner): sum(item.owner == owner and item.state in selected_states and item.type in types
                                          for item in records)
                          for owner in owners}
                expected[show][kind] = {'': sum(counts.values()), **counts}

        active = [item for item in records if item.state != state_type.DONE]
        with patch_snapshot_records(active):
            page = review_page.render(self.root).decode()

        setup = r"""<script>
const nativeFetch=fetch;
let reads=0;
window.setInterval=()=>0;window.clearInterval=()=>{};
window.fetch=async()=>{reads++;throw new Error('An index filter requested the server.');};
</script>"""
        probe = '<script>' + NEXT_FRAME_SCRIPT + r"""
(async()=>{
 const failures=[],check=(ok,label)=>{if(!ok) failures.push(label);};
 const expected=EXPECTED;
 const chip=(group,value)=>document.querySelector('[data-filter-row="'+group+'"] [data-filter-value="'+
  (group==='owner' && value ? CSS.escape(staffChipValue(value)) : value || 'all')+'"]');
 const selected=group=>document.querySelector('[data-filter-row="'+group+'"] [data-filter-value][aria-pressed="true"]')
  ?.dataset.filterValue;
 const count=owner=>chip('owner',owner)?.querySelector('b')?.textContent;
 const counts=()=>Object.keys(expected.open['']).map(count).join('|');
 const checkCounts=(show,type)=>{
  const wanted=expected[show][type];
  const visible=[...document.querySelectorAll('[data-filter-row="owner"] [data-filter-value]:not([hidden])')];
  check(visible.length===Object.keys(wanted).length && visible.every(button=>Object.hasOwn(wanted,filterControl.ownerId(button))),
   show+' / '+(type || 'All types')+': the Owner chips match the fixture owners.');
  for(const [owner,total] of Object.entries(wanted)){
   const label=chip('owner',owner)?.dataset.ownerName || owner || 'All';
   check(count(owner)===String(total),
    show+' / '+(type || 'All types')+' / '+label+': expected '+total+', got '+count(owner));
  }
 };
 const changeShow=show=>{
  chip('show',show).click();
  check(document.querySelector('[data-review]').dataset.show===show,'Show updates the current index to '+show+'.');
 };
 const changeType=(type,show)=>{
  const button=chip('type',type);
  if(button.hidden){
   const address=new URLSearchParams({type,show});
   history.replaceState({recordTable:{opened:[]}},'','#'+address);
   dispatchEvent(new HashChangeEvent('hashchange'));
  }else{
   button.click();
  }
 };
 try{
  const kind='investigations';
  const beforeType=counts();
  changeType(kind,'open');
  check(selected('type')===kind && selected('show')==='open' && counts()!==beforeType,
   'The Owner counts change when only Type changes.');
  const beforeShow=counts();
  changeShow('all');
  check(selected('type')===kind && selected('show')==='all' && counts()!==beforeShow,
   'The Owner counts change when only Show changes.');
  checkCounts('all',kind);
  chip('type','').click();checkCounts('all','');
  const allTypes=counts();
  changeType(kind,'all');checkCounts('all',kind);
  check(counts()!==allTypes,'Type alone changes the Owner counts in Show All.');
  const allStates=counts();
  changeShow('open');checkCounts('open',kind);
  check(counts()!==allStates,'Show alone changes the Owner counts for Bugs.');
  for(const [show,types] of Object.entries(expected)){
   if(selected('show')!==show) changeShow(show);
   for(const type of Object.keys(types)){
    changeType(type,show);
    check(selected('type')===(type || 'all'), 'Review selects the requested type.');
    checkCounts(show,type);
   }
  }
  await nextFrame();
  check(reads===0,'Owner counts update without a server request.');
 }catch(error){failures.push(String(error));}
 await nativeFetch('/results',{method:'POST',body:JSON.stringify(failures)});
})();</script>""".replace('EXPECTED', json.dumps(expected))
        markup = page.replace('<head>', '<head>'+setup, 1).replace('</body>', probe+'</body>', 1)
        self.assertEqual(self.firefox_probe_results(markup.encode()), [[]])

    def test_server_supplies_the_selected_show_and_complete_index(self) -> None:
        ready = self.investigation(kind=investigation.InvestigationKind.BUG)
        waiting = self.investigation(False, kind=investigation.InvestigationKind.BUG)
        _ = investigation.mark_read(ready.owner, ready.id)
        done_key = f'investigation/{ready.owner}/{ready.id}'
        waiting_key = f'investigation/{waiting.owner}/{waiting.id}'
        done = review_page.render(self.root, show='Done').decode()
        self.assertIn('data-show="Done"', done)
        self.assertIn('data-filter-value="Done" aria-pressed="true"', done)
        all_items = review_page.render(self.root, show='all').decode()
        self.assertNotIn(done_key,{entry['key'] for entry in unpack_index(all_items.split('data-review-index>',1)[1].split('</script>',1)[0])})
        self.assertIn(waiting_key,{entry['key'] for entry in unpack_index(all_items.split('data-review-index>',1)[1].split('</script>',1)[0])})
        for requested, show in (('open', 'open'), ('Waiting', 'open'), ('Validating', 'open'),
                                ('validating', 'open'), ('all', 'all')):
            with self.subTest(show=requested):
                source = review_page.render(self.root, show=requested).decode()
                self.assertIn(f'data-show="{show}"', source)
                self.assertIn(f'data-filter-value="{show}" aria-pressed="true"', source)
                owner_menu = source.partition('id="list-owner"')[2].partition('</div>')[0]
                self.assertIn(f'data-filter-value="staff:{waiting.owner}"', owner_menu,
                              'F002: the unit Owner option remains when its Show view has no rows')

    def test_move_review_bugs_keeps_the_original_words_and_image(self) -> None:

        from scripts.review_links.test_review_submissions import IMAGE, PNG

        owner = self.ready_submission_recipient()
        keeper = fixture_member("producer", name="morty")
        words = "The menu clips its final choice.\n\nClose it and open it again."
        request = replace(self.submission_request(new_item_dialog.SubmissionKind.BUG, owner.id),
                          words=words, images=(IMAGE,))
        old = review_submissions.submit(request)
        key = review_items.submission_review_key(old)
        self.assertTrue(any(entry["key"] == key for entry in review_page.build_snapshot(self.root).entries))
        save = investigation._save  # pyright: ignore[reportPrivateUsage]

        def list_attachment(record: review_items.ReviewItem, image: new_item_dialog.ImageReference) -> str:
            query = urlencode({"key": key, "id": image.id, "list-copy": review_page.list_review_copy(record)})
            return html.escape("/console/review/attachment?" + query, quote=True)

        def fail_archive(store: investigation.Investigations, item: investigation.Investigation,
                         path: Path) -> investigation.Investigation:
            if isinstance(item.list_destination, list_destination.ListDestination):
                raise OSError("The fixture interrupted the archive write.")
            return save(store, item, path)

        scoped = new_item_dialog.read_submission_key(old.key)
        self.assertTrue(investigation.answer_submission(old.path, scoped, "Check the final choice.", old.reply_token,
                                                        owner=owner.id))
        with patch.object(investigation, "_save", side_effect=fail_archive):
            with self.assertRaisesRegex(OSError, "interrupted the archive write"):
                _ = the_list.move_review_bugs(staff.snapshot())
        partial, = the_list.records(keeper.id)
        self.assertEqual(partial.number, 1)
        with self.assertRaisesRegex(list_destination.InvestigationError, "A move to the List is pending"):
            _ = investigation.mark_read(owner.id, old.id)
        during = review_page.build_snapshot(self.root)
        self.assertIn(key, during.records)
        origin = review_items.submission_origin(during.records[key])
        assert isinstance(origin, new_item_dialog.ReviewSubmission)
        picture, = origin.images
        self.assertIn(list_attachment(during.records[key], picture), self.studio_item_detail(keeper.id, partial))
        self.assertEqual((review_submissions.image_folder(origin) / picture.id / picture.file).read_bytes(),
                         base64.b64decode(PNG))
        with patch.object(staff, "caller_identity", return_value=keeper.current_session):
            output = io.StringIO()
            with redirect_stdout(output):
                self.assertEqual(the_list.main(["move-review-bugs"]), 0)
            self.assertEqual(output.getvalue(), "moved to List item 1\n")
            moved, = the_list.records(keeper.id)
            done = investigation.load(owner.id, old.id)
            self.assertEqual(done.state, investigation.InvestigationState.READ)
            self.assertEqual(done.log[-1].words, "moved to List item 1")
            self.assertEqual(done.question, f"{words}\n\n{new_item_dialog.MOCKUP_FIRST}")
            self.assertIsInstance(moved.report, list_records.ListReport)
            assert isinstance(moved.report, list_records.ListReport)
            self.assertEqual(moved.report.words, f"{words}\n\n{new_item_dialog.MOCKUP_FIRST}")
            after = review_page.build_snapshot(self.root)
            self.assertFalse(any(entry["key"] == key for entry in after.entries))
            origin = review_items.submission_origin(after.records[key])
            assert isinstance(origin, new_item_dialog.ReviewSubmission)
            image, = origin.images
            folder = review_submissions.image_folder(origin)
            self.assertEqual((folder / image.id / image.file).read_bytes(), base64.b64decode(PNG))
            page = self.studio_item_detail(keeper.id, moved)
            self.assertIn(list_attachment(after.records[key], image), page)
            self.assertIn("The menu clips its final choice.", page)
            self.assertIn("Close it and open it again.", page)
            second = io.StringIO()
            with redirect_stdout(second):
                self.assertEqual(the_list.main(["move-review-bugs"]), 0)
            self.assertEqual(second.getvalue(), "")
            self.assertEqual(the_list.records(keeper.id), [moved])
            self.assertEqual(investigation.load(owner.id, old.id), done)

    def test_legacy_bug_move_keeps_review_visible_until_the_native_save(self) -> None:
        for index_state in ("missing", "stale"):
            with self.subTest(index=index_state), patch.dict(os.environ, {
                "SHOWRUNNER_STATE_DIR": str(self.fixture.temporary / f"list-move-{index_state}"),
            }):
                if index_state == "stale":
                    index = the_list.handoff_index_path()
                    index.parent.mkdir()
                    _ = index.write_text(json.dumps({"version": the_list.HANDOFF_INDEX_VERSION, "rows": {}}))
                    _ = index.with_suffix(".stamps").write_text("{}")
                self.assert_interrupted_legacy_bug_move()

    def test_pending_bug_move_refuses_review_actions_until_its_list_row_is_repaired(self) -> None:
        keeper = fixture_member("producer", name="morty")
        native = investigation.write_record(self.fixture.unit.id, "Check the menu", "The last entry clips.",
                                    waiting_why="The owner checks the menu.", kind=investigation.InvestigationKind.BUG)
        with patch("scripts.review_links.answer_sources.file_saved_investigation"):
            native = investigation.answer(native.owner, native.id, "Check the last entry.")
        key = review_items.investigation_record_key(native)
        members = staff.snapshot()
        save = investigation._save  # pyright: ignore[reportPrivateUsage]

        def fail_completion(store: investigation.Investigations, item: investigation.Investigation,
                            path: Path) -> investigation.Investigation:
            if isinstance(item.list_destination, list_destination.ListDestination):
                raise OSError("The completion write stopped.")
            return save(store, item, path)

        cache = review_page.ReviewSnapshotCache(self.root, start_worker=False)
        self.addCleanup(cache.close)
        initial = cache.get()
        request = self.card_body(initial, key, "read", "")
        with patch.object(investigation, "_save", side_effect=fail_completion):
            with self.assertRaisesRegex(OSError, "The completion write stopped"):
                _ = the_list.move_review_bugs(members)
        row, = the_list.records(keeper.id)
        destination = list_destination.ListDestination(keeper.id, row.number)
        state = investigation.load(native.owner, native.id)
        self.assertEqual(state.list_move, investigation.PendingListMove(investigation.ListFilingMode.MOVE_BUG, destination))
        self.assertEqual(state.purpose, native.purpose)

        path = list_records.folder(keeper.id) / f"{row.id}.md"
        contents = path.read_bytes()
        _ = path.write_bytes(b"Unreadable List row.")
        fresh, card = cache.publish_record(initial, key, members=members)
        assert isinstance(card, review_items.ReviewItem)
        self.assertFalse(review_items.on_list(card))
        self.assertIn(key, {entry["key"] for entry in fresh.entries})
        self.assertIn(key, {entry["key"] for entry in review_page.build_snapshot(self.root).entries})
        # An OSError keeps the action in the store, and the server repeats it after the repair.
        with self.assertRaisesRegex(OSError, "A move to the List is pending"):
            _ = review_page.submit(self.root, request, self.status, snapshot=fresh)
        with self.assertRaisesRegex(list_destination.InvestigationError, "A move to the List is pending"):
            _ = investigation.mark_read(native.owner, native.id)
        with self.assertRaisesRegex(list_destination.InvestigationError, "A move to the List is pending"):
            _ = review_actions.move_wait_to_list(self.root, card, members)
        with self.assertRaises(list_records.IncompleteListScan):
            _ = the_list.move_review_bugs(members)
        self.assertEqual(investigation.load(native.owner, native.id), state)

        _ = path.write_bytes(contents)
        moved = the_list.move_review_bugs(members)
        self.assertIn(destination, moved)
        self.assertEqual(list(moved), [destination])
        self.assertEqual(the_list.records(keeper.id), [row])
        closed = investigation.load(native.owner, native.id)
        self.assertIs(closed.list_move, investigation.NoListMove.ABSENT)
        self.assertIs(closed.state, investigation.InvestigationState.READ)
        self.assertEqual([event.words for event in closed.log if review_items.list_move_event(event)], ["moved to List item 1"])

    def test_one_git_history_fault_sends_one_review_source_alert(self) -> None:
        repository = self.root / "repository"
        sources = review_items.ReviewSourceStamps(review_save_bug.file_source_failure)
        detail = "fatal: bad object refs/heads/gone"
        with (patch.object(review_save_bug, '_send', return_value="sent to morty") as send,
              self.assertLogs(review_items.__name__, level="WARNING")):
            for name in ("one", "two", "three"):
                doc = repository / f"{name}.md"
                sources.skipped(doc, f"docs/{name}", record_store.GitHistoryUnreadable(doc, repository, detail))
        self.assertEqual(len(sources.notices), 3)
        send.assert_called_once()
        alert = cast(str, send.call_args.args[0])
        self.assertTrue(alert.startswith(review_save_bug.LOAD_TITLE))
        self.assertIn("Git history is unavailable.", alert)
        self.assertNotIn(detail, alert)

    def test_pending_bug_move_keeps_the_card_and_hides_receipted_reply_copies(self) -> None:
        from scripts.review_links import answer_sources

        keeper = fixture_member("producer", name="morty")
        native = investigation.write_record(self.fixture.unit.id, "Check the menu", "The last entry clips.",
                                    waiting_why="The owner checks the menu.", kind=investigation.InvestigationKind.BUG)
        reply = "Check the last entry."
        with patch.object(answer_sources, "file_saved_investigation"):
            native = investigation.answer(native.owner, native.id, reply)
        key = review_items.investigation_record_key(native)
        with patch.object(the_list, "verify_investigation_move", side_effect=OSError("The readback stopped.")):
            with self.assertRaisesRegex(OSError, "The readback stopped"):
                _ = the_list.move_review_bugs(staff.snapshot())
        pending = investigation.load(native.owner, native.id)
        destination = list_destination.ListDestination(keeper.id, 1)
        self.assertEqual(pending.list_move, investigation.PendingListMove(investigation.ListFilingMode.MOVE_BUG, destination))
        before = review_page.build_snapshot(self.root).body(key)
        self.assertEqual(before.count(reply.encode()), 2)

        answer_sources.file_saved_investigation(pending)
        row, = the_list.records(keeper.id)
        exchange, = row.filed_exchanges
        self.assertEqual(the_list.confirmed_exchanges(key, destination, row.filed_exchanges), frozenset({exchange}))
        after = review_page.build_snapshot(self.root)
        saved = after.records[key]
        self.assertFalse(review_items.on_list(saved))
        self.assertIs(saved.moved_report, investigation.NoListDestination.ABSENT)
        self.assertIn(key, {entry["key"] for entry in after.entries})
        card = after.body(key)
        self.assertNotIn(reply.encode(), card)
        self.assertIn(b"Answer filed on the List", card)

    def test_pending_wait_move_resumes_after_the_owner_answers(self) -> None:
        keeper = fixture_member("producer", name="morty")
        native = investigation.write_record(self.fixture.unit.id, "Check startup", "Read the startup log.",
                                    waiting_why="The owner checks the log.")
        key = review_items.investigation_record_key(native)
        members = staff.snapshot()
        with patch.object(the_list, "verify_investigation_move", side_effect=OSError("The readback stopped.")):
            with self.assertRaisesRegex(OSError, "The readback stopped"):
                _ = the_list.move_review_waits(self.root, members)
        row, = the_list.records(keeper.id)
        _ = investigation.answer(native.owner, native.id, "The service started.")
        pending = investigation.load(native.owner, native.id)
        self.assertIs(pending.state, investigation.InvestigationState.ANSWER_READY)
        self.assertIsInstance(pending.list_move, investigation.PendingListMove)
        self.assertNotIn(key, {entry["key"] for entry in review_page.build_snapshot(self.root).entries})
        self.assertEqual(the_list.move_review_waits(self.root, members), [list_destination.ListDestination(keeper.id, row.number)])
        done = investigation.load(native.owner, native.id)
        self.assertIs(done.list_move, investigation.NoListMove.ABSENT)
        self.assertIs(done.state, investigation.InvestigationState.ANSWER_READY)
        self.assertEqual(done.answer, pending.answer)

    def test_review_displays_an_older_pending_bug_move(self) -> None:
        keeper = fixture_member("producer", name="morty")
        with investigation.file_for_list(investigation.InvestigationPurpose.MOVING_LEGACY_BUG):
            native = investigation.write_record(self.fixture.unit.id, "Check the menu", "The last entry clips.",
                                        waiting_why="The owner checks the menu.", kind=investigation.InvestigationKind.BUG)
        key = review_items.investigation_record_key(native)
        self.assertIn(key, {item["key"] for item in review_page.build_snapshot(self.root).entries})
        destination, = the_list.move_review_bugs(staff.snapshot())
        self.assertEqual(destination.keeper, keeper.id)
        self.assertNotIn(key, {item["key"] for item in review_page.build_snapshot(self.root).entries})

    def test_new_investigation_uses_the_shared_list_report(self) -> None:
        owner = self.ready_submission_recipient()
        keeper = fixture_member('producer', name='morty')
        cache = review_page.ReviewSnapshotCache(self.root, start_worker=False)
        self.addCleanup(cache.close)
        words = 'Check the startup delay.\n\nKeep the timing from the log.'
        request = replace(self.submission_request(new_item_dialog.SubmissionKind.INVESTIGATION, owner.id),
                          words=words)
        created = cache.create_submission(request)
        _ = cache.create_submission(request)
        row, = the_list.records(keeper.id)
        self.assertEqual((row.owner, row.state), (owner.id, list_records.ItemState.NEW))
        self.assertIsInstance(row.state_entered, datetime)
        assert isinstance(row.report, list_records.ListReport)
        self.assertEqual((row.report.kind, row.report.words, row.report.evidence_key),
                         (list_records.ReportKind.INVESTIGATION, words, created.key))
        url = review_page.report_url(list_destination.ListDestination(keeper.id, row.number))
        self.assert_studio_report(cache.get(), created.key, url + '&reveal=1')
        self.assert_studio_report(review_page.build_snapshot(self.root), created.key, url)
        self.assertIn('Keep the timing from the log.', self.studio_item_detail(keeper.id, row))

    def test_change_return_and_feedback_use_the_shared_list_report(self) -> None:
        keeper = fixture_member('producer', name='morty')
        cache = review_page.ReviewSnapshotCache(self.root, start_worker=False)
        self.addCleanup(cache.close)
        for key, outcome, words in (('page-owner/C1', 'not works', 'Keep the margin.'),
                                    ('page-owner/C2', 'feedback', 'Check the font.')):
            with self.subTest(outcome=outcome):
                saved = cache.save(self.card_body(cache.get(), key, outcome, words), self.status)
                self.assertIsInstance(saved.delivery, change_page.MessageDelivery)
                self.assertIsInstance(saved.detail, review_page.ClosedReviewDetail)
                self.assertFalse(any(entry['key'] == key for entry in cache.get().entries))
                row = next(item for item in the_list.records(keeper.id) if key in item.reviews)
                self.assertEqual(row.state, list_records.ItemState.NEW)
                assert isinstance(row.report, list_records.ListReport)
                self.assertEqual((row.report.kind, row.report.words), (list_records.ReportKind.CHANGE, words))

    def test_feedback_reply_appears_on_the_report_item_without_the_review_link(self) -> None:
        keeper = fixture_member('producer', name='morty').id
        owner = self.fixture.unit.id
        first_key, key = 'page-owner/C2', 'page-owner/C1'
        first_report = list_records.ListReport(list_records.ReportKind.CHANGE, first_key, 'Check the font.')
        first = the_list.file_report(keeper, first_report, 'Check the font', owner=owner, producer=keeper,
                                     unit='', source='test')
        holder = the_list.link(keeper, f'L{first.number}', (key,), source='test')
        cache = review_page.ReviewSnapshotCache(self.root, start_worker=False)
        self.addCleanup(cache.close)

        saved = cache.save(self.card_body(cache.get(), key, 'feedback', 'Check the margin.'), self.status)
        assert isinstance(saved.delivery, change_page.MessageDelivery)
        request = self.status.slots(saved.delivery.page, saved.delivery.row).question
        assert isinstance(request, change_page.OpenFeedback)
        words = 'The margin is wider now.'
        self.assertTrue(change_page.answer_item(key, words, request.question_id, self.status))

        original, report_item = the_list.records(keeper)
        self.assertEqual(original, holder)
        self.assertEqual(report_item.reviews, ())
        self.assertEqual(report_item.report, list_records.ListReport(list_records.ReportKind.CHANGE, key, 'Check the margin.'))
        answer = review_page.answer_section(words)
        self.assertEqual(sum(self.studio_item_detail(keeper, item).count(answer) for item in the_list.records(keeper)), 1)
        updates = list_page.render_review_updates(self.root, staff.snapshot(), {})
        templates = re.finditer(r'<template data-list-review-key="([^"]+)"[^>]*>(.*?)</template>', updates)
        self.assertEqual([match[1] for match in templates if answer in match[2]],
                         [list_page.ListRecord(keeper, report_item).key])
        for closed in (False, True):
            with self.subTest(closed=closed):
                if closed:
                    _ = the_list.close(keeper, report_item.id, 'Finished', source='nate')
                detail = list_page.saved_action_state(keeper, report_item.id, status=self.status, include_detail=True)
                self.assertIn(answer, detail.get('detail_html', ''))
                self.assertNotIn('data-list-review-card', detail.get('detail_html', ''))

    def test_feedback_reply_stays_with_its_change_after_a_join(self) -> None:
        keeper = fixture_member('producer', name='morty').id
        key = 'page-owner/C1'
        cache = review_page.ReviewSnapshotCache(self.root, start_worker=False)
        self.addCleanup(cache.close)
        saved = cache.save(self.card_body(cache.get(), key, 'feedback', 'Check the margin.'), self.status)
        assert isinstance(saved.delivery, change_page.MessageDelivery)
        request = self.status.slots(saved.delivery.page, saved.delivery.row).question
        assert isinstance(request, change_page.OpenFeedback)
        reply = 'The margin is wider now.'
        self.assertTrue(change_page.answer_item(key, reply, request.question_id, self.status))
        report_item, = the_list.records(keeper)
        _ = the_list.unlink(keeper, report_item.id, (key,), source='test')

        source = self.fixture.review_list.with_name('change-review - other-runner.md')
        changes = pictured_changes([change_review.Visible('Another change', 'Read the log', 'The shield appears')])
        _ = change_review.append_rows(source, changes, date(2026, 11, 1), '', self.fixture.production,
                                      producers=[self.fixture.unit.id], record=staff.snapshot())
        source_page = replace(self.fixture.page, review_list=source, rows=('C1',))
        other = self.status.ask(source_page, 'C1', 'Check the shield.', kind='feedback')
        assert isinstance(other, change_page.QuestionDelivery)
        other_reply = 'The shield is visible now.'
        self.assertTrue(self.status.answer_question(source_page, 'C1', other.question_id, other_reply))

        _ = change_review.join_lists('other-runner', 'page-owner')

        detail = list_page.saved_action_state(keeper, report_item.id, status=self.status, include_detail=True)
        self.assertIn(review_page.answer_section(reply), detail.get('detail_html', ''))
        self.assertNotIn(review_page.answer_section(other_reply), detail.get('detail_html', ''))
        moved, = (row['#'] for row in change_review.pending(self.fixture.review_list) if row['Change'] == 'Another change')
        self.assertNotEqual(moved, 'C1')
        other_report = list_records.ListReport(list_records.ReportKind.CHANGE, f'page-owner/{moved}', 'Check the shield again.')
        filed = the_list.file_report(keeper, other_report, 'Another change', owner=self.fixture.unit.id,
                                     producer=keeper, unit='', source='test')
        self.assertNotEqual(filed.number, report_item.number)
        self.assertEqual(list_records.load(keeper, f'L{filed.number}').report, other_report)

    def test_failed_list_filing_leaves_a_change_return_ready_to_retry(self) -> None:
        keeper = fixture_member('producer', name='morty')
        cache = review_page.ReviewSnapshotCache(self.root, start_worker=False)
        self.addCleanup(cache.close)
        key = 'page-owner/C1'
        words = 'Keep the margin.'
        request = self.card_body(cache.get(), key, 'not works', words)
        with patch.object(the_list, 'file_report', side_effect=OSError('The List write failed.')):
            with self.assertRaisesRegex(question_record.AnswerRefused, 'The answer could not be saved'):
                _ = cache.save(request, self.status)
        row = change_review.review_rows(self.fixture.review_list)[0]
        self.assertFalse(row.get('Verdict'))
        self.assertEqual(cache.get().records[key].state, review_items.ReviewState.OPEN)
        self.assertEqual(the_list.records(keeper.id), [])
        self.assertEqual(self.status.request_attempts, {})

        saved = cache.save(request, self.status)
        self.assertIsInstance(saved.detail, review_page.ClosedReviewDetail)
        report, = the_list.records(keeper.id)
        assert isinstance(report.report, list_records.ListReport)
        self.assertEqual((report.report.evidence_key, report.report.words), (key, words))

    def test_change_return_follows_a_manual_link_move(self) -> None:
        keeper = fixture_member('producer', name='morty').id
        owner = self.fixture.unit.id
        key = 'page-owner/C1'
        old = the_list.add(keeper, 'Original work', owner=owner, source='test', changes={})
        _ = the_list.link(keeper, old.id, (key,), source='test')
        _ = the_list.close(keeper, old.id, 'Finished', source='test')
        # Older closed items can still have pending changes.
        change_review.save_item_link(self.fixture.review_list, 'C1', old.id, self.fixture.production)
        current = the_list.add(keeper, 'Current work', owner=owner, source='test', changes={})
        _ = the_list.link(keeper, current.id, (key,), source='test')
        closed = list_records.load(keeper, old.id)
        cache = review_page.ReviewSnapshotCache(self.root, start_worker=False)
        self.addCleanup(cache.close)

        words = 'Check the margin.'
        saved = cache.save(self.card_body(cache.get(), key, 'not works', words), self.status)

        self.assertIsInstance(saved.detail, review_page.ClosedReviewDetail)
        item = list_records.load(keeper, current.id)
        self.assertEqual((item.reviews, item.state), ((key,), current.state))
        self.assertEqual(item.report, list_records.ListReport(list_records.ReportKind.CHANGE, key, words))
        self.assertEqual(list_records.load(keeper, old.id), closed)
        row = next(row for row in change_review.review_rows(self.fixture.review_list) if row['#'] == 'C1')
        self.assertEqual((row[change_review.ITEM], row['Verdict']), (current.id, 'not works: ' + words))

    def test_review_validation_files_a_list_item_owned_by_the_showrunner(self) -> None:
        keeper = fixture_member('producer', name='morty')
        cache = review_page.ReviewSnapshotCache(self.root, start_worker=False)
        self.addCleanup(cache.close)
        key = 'page-owner/C1'
        words = 'Check the dialog twice.'
        linked = the_list.add_review_item(keeper.id, 'Check the dialog', item_type=list_records.ItemType.TASK, owner=self.fixture.unit.id,
                                          producer=keeper.id, unit='', words='The existing List item.',
                                          evidence='', review_key=key, source='morty',
                                          reservation=self.fixture.temporary/'validation-number')
        saved = cache.save(self.card_body(cache.get(), key, 'validate', words), self.status)
        assert isinstance(saved.delivery, change_page.MessageDelivery)
        owner, = saved.delivery.recipients
        member = staff.snapshot().by_id(owner)
        assert member is not None
        self.assertEqual(member.kind, 'showrunner')
        row, = the_list.records(keeper.id)
        self.assertEqual((row.number, row.owner, row.state, row.reviews),
                         (linked, owner, list_records.ItemState.NEW, (key,)))
        self.assertIsInstance(row.state_entered, datetime)
        assert isinstance(row.report, list_records.ListReport)
        self.assertEqual((row.report.kind, row.report.words), (list_records.ReportKind.VALIDATION, words))
        self.assertFalse(any(entry['key'] == key for entry in cache.get().entries))

    def test_validation_uses_the_item_linked_by_the_list_command(self) -> None:
        keeper = fixture_member('producer', name='morty')
        original = self.publish_validation_change(keeper.id)
        key = 'page-owner/C4'
        selected = the_list.add(keeper.id, 'Check the dialog', owner=self.fixture.unit.id, source='morty', changes={})
        with patch.object(staff, 'caller_identity', return_value=keeper.current_session):
            self.assertEqual(the_list.main(['link', selected.id, '--review-key', key, '--source', 'morty']), 0)

        cache = review_page.ReviewSnapshotCache(self.root, start_worker=False)
        self.addCleanup(cache.close)
        saved = cache.save(self.card_body(cache.get(), key, 'validate', 'Check the margin.'), self.status)
        self.assertIsInstance(saved.delivery, change_page.MessageDelivery)
        older, current = the_list.records(keeper.id, include_closed=True)
        self.assertEqual(older, replace(original, reviews=()))
        self.assertEqual((current.id, current.reviews), (selected.id, (key,)))
        assert isinstance(current.report, list_records.ListReport)
        self.assertIs(current.report.kind, list_records.ReportKind.VALIDATION)
        row = next(row for row in change_review.pending(self.fixture.review_list) if row['#'] == 'C4')
        self.assertEqual(row[change_review.ITEM], selected.id)

    def test_validation_filing_keeps_the_closed_items_review_link(self) -> None:
        keeper = fixture_member('producer', name='morty')
        original = self.publish_validation_change(keeper.id)
        # Restore the link after close to represent a pending change on an older closed item.
        change_review.save_item_link(self.fixture.review_list, 'C4', '', self.fixture.production)
        closed = the_list.close(keeper.id, original.id, 'Finished', source='nate')
        change_review.save_item_link(self.fixture.review_list, 'C4', original.id, self.fixture.production)
        key = 'page-owner/C4'

        cache = review_page.ReviewSnapshotCache(self.root, start_worker=False)
        self.addCleanup(cache.close)
        saved = cache.save(self.card_body(cache.get(), key, 'validate', 'Check the margin.'), self.status)
        self.assertIsInstance(saved.delivery, change_page.MessageDelivery)
        older, current = the_list.records(keeper.id, include_closed=True)
        self.assertEqual(older, closed)
        self.assertEqual(current.reviews, ())
        assert isinstance(current.report, list_records.ListReport)
        self.assertIs(current.report.kind, list_records.ReportKind.VALIDATION)
        row = next(row for row in change_review.pending(self.fixture.review_list) if row['#'] == 'C4')
        self.assertEqual(row[change_review.ITEM], original.id)

    def test_validation_filing_keeps_the_link_when_the_item_cell_is_empty(self) -> None:
        keeper = fixture_member('producer', name='morty')
        key = 'page-owner/C1'
        original = the_list.add_change_item('Original work', owner=self.fixture.unit.id, review_key=key, source='test')
        _ = the_list.close(keeper.id, original, 'Finished', source='nate')

        cache = review_page.ReviewSnapshotCache(self.root, start_worker=False)
        self.addCleanup(cache.close)
        saved = cache.save(self.card_body(cache.get(), key, 'validate', 'Check the margin.'), self.status)
        self.assertIsInstance(saved.delivery, change_page.MessageDelivery)
        older, current = the_list.records(keeper.id, include_closed=True)
        self.assertEqual((older.reviews, current.reviews), ((key,), ()))
        assert isinstance(current.report, list_records.ListReport)
        self.assertEqual(current.report.evidence_key, key)
        row = next(row for row in change_review.pending(self.fixture.review_list) if row['#'] == 'C1')
        self.assertEqual(row.get(change_review.ITEM, ''), '')

    def test_change_return_retry_updates_the_words_after_a_failed_verdict_save(self) -> None:
        keeper = fixture_member('producer', name='morty')
        cache = review_page.ReviewSnapshotCache(self.root, start_worker=False)
        self.addCleanup(cache.close)
        key = 'page-owner/C1'
        first_words = 'Check the first margin.'
        new_words = 'Check the second margin.'
        with patch.object(change_review, 'save_verdict', side_effect=OSError('The verdict write failed.')):
            with self.assertRaisesRegex(question_record.AnswerRefused, 'The answer could not be saved'):
                _ = cache.save(self.card_body(cache.get(), key, 'not works', first_words), self.status)
        first, = the_list.records(keeper.id)
        self.assertEqual(first.report, list_records.ListReport(list_records.ReportKind.CHANGE, key, first_words))
        self.assertFalse(change_review.review_rows(self.fixture.review_list)[0].get('Verdict'))

        _ = cache.save(self.card_body(cache.get(), key, 'not works', new_words), self.status)
        saved, = the_list.records(keeper.id)
        self.assertEqual(saved.number, first.number)
        self.assertEqual(saved.report, list_records.ListReport(list_records.ReportKind.CHANGE, key, new_words))
        row = next(row for row in change_review.review_rows(self.fixture.review_list) if row['#'] == 'C1')
        self.assertEqual(row['Verdict'], 'not works: '+new_words)

    def test_failed_validation_shows_the_validators_words_in_list_details(self) -> None:
        keeper = fixture_member('producer', name='morty')
        cache = review_page.ReviewSnapshotCache(self.root, start_worker=False)
        self.addCleanup(cache.close)
        key = 'page-owner/C1'
        saved = cache.save(self.card_body(cache.get(), key, 'validate', 'Check the margin.'), self.status)
        assert isinstance(saved.delivery, change_page.MessageDelivery)
        words = 'The last row covers the margin.'
        result = change_review.save_verdict(self.fixture.review_list, 'C1', words, self.fixture.production,
                                            validation_id=saved.delivery.attempt)
        self.assertIsInstance(result, change_review.VerdictSaved)
        self.assertNotIn(key, {item.key for item in review_items.read_open(self.root)})
        item, = the_list.records(keeper.id)
        page = self.studio_item_detail(keeper.id, item)
        self.assertIn('<h3>Validation result</h3><p>'+words+'</p>', page)

    def test_validation_result_stays_on_its_report_after_the_review_link_moves(self) -> None:
        keeper = fixture_member('producer', name='morty')
        key = 'page-owner/C1'
        cache = review_page.ReviewSnapshotCache(self.root, start_worker=False)
        self.addCleanup(cache.close)
        saved = cache.save(self.card_body(cache.get(), key, 'validate', 'Check the margin.'), self.status)
        assert isinstance(saved.delivery, change_page.MessageDelivery)
        original, = the_list.records(keeper.id)
        words = 'The last row covers the margin.'
        result = change_review.save_verdict(self.fixture.review_list, 'C1', words, self.fixture.production,
                                            validation_id=saved.delivery.attempt)
        self.assertIsInstance(result, change_review.VerdictSaved)
        other = the_list.add(keeper.id, 'Other work', owner=original.owner, source='test', changes={})
        _ = the_list.link(keeper.id, other.id, (key,), source='test')
        report_item = list_records.load(keeper.id, original.id)
        self.assertEqual(report_item.reviews, ())
        review_records = {item.key: item for item in review_items.read(self.root)}
        result_html = '<h3>Validation result</h3><p>' + words + '</p>'
        details = list_page.review_links(report_item, review_records, the_list.now())
        self.assertIn(result_html, details)
        self.assertNotIn('data-list-review-card', details)
        self.assertNotIn(result_html, list_page.review_links(
            list_records.load(keeper.id, other.id), review_records, the_list.now()))
        self.assertEqual(sum(self.studio_item_detail(keeper.id, item).count(result_html)
                             for item in the_list.records(keeper.id)), 1)

        deferred = list_page.render(self.root, defer_counts=True, review_records={}).decode()
        self.assertNotIn(result_html, deferred)
        original_key = list_page.ListRecord(keeper.id, report_item).key
        pending = re.search(r'<tbody[^>]*data-key="' + re.escape(original_key)
                            + r'"[^>]*data-list-review-version=', deferred)
        self.assertIsNotNone(pending)
        updates = list_page.render_review_updates(self.root, staff.snapshot(), {})
        templates = re.finditer(r'<template data-list-review-key="([^"]+)"[^>]*>(.*?)</template>', updates)
        self.assertEqual([match[1] for match in templates if result_html in match[2]], [original_key])

        saved_state = list_page.saved_action_state(keeper.id, report_item.id, status=self.status, include_detail=True)
        self.assertIn(result_html, saved_state.get('detail_html', ''))
        _ = the_list.close(keeper.id, report_item.id, 'Finished', source='nate')
        closed_state = list_page.saved_action_state(keeper.id, report_item.id, status=self.status, include_detail=True)
        self.assertIn(result_html, closed_state.get('detail_html', ''))

    def test_validation_filing_keeps_both_links_on_the_item_with_another_report(self) -> None:
        keeper = fixture_member('producer', name='morty')
        original = self.publish_validation_change(keeper.id)
        first_key, second_key = 'page-owner/C1', 'page-owner/C4'
        _ = the_list.link(keeper.id, original.id, (first_key,), source='test')
        report = list_records.ListReport(list_records.ReportKind.CHANGE, first_key, 'Check the first change.')
        _ = the_list.file_report(keeper.id, report, original.title, owner=original.owner, producer=keeper.id,
                                 unit=original.unit, source='test')
        before = list_records.load(keeper.id, original.id)

        cache = review_page.ReviewSnapshotCache(self.root, start_worker=False)
        self.addCleanup(cache.close)
        saved = cache.save(self.card_body(cache.get(), second_key, 'validate', 'Check the second change.'), self.status)
        self.assertIsInstance(saved.delivery, change_page.MessageDelivery)

        current, filed = the_list.records(keeper.id)
        self.assertEqual(current, before)
        self.assertEqual(filed.reviews, ())
        assert isinstance(filed.report, list_records.ListReport)
        self.assertEqual((filed.report.kind, filed.report.evidence_key), (list_records.ReportKind.VALIDATION, second_key))
        row = next(row for row in change_review.pending(self.fixture.review_list) if row['#'] == 'C4')
        self.assertEqual(row[change_review.ITEM], original.id)

    def test_edited_validation_retry_shows_the_validators_result(self) -> None:
        keeper = fixture_member('producer', name='morty')
        key = 'page-owner/C1'
        first = review_page.build_snapshot(self.root)
        request = self.card_body(first, key, 'validate', 'Check the first row.')
        with patch.object(self.status, 'write_slots', side_effect=OSError('The delivery slot cannot be saved.')):
            with self.assertRaisesRegex(OSError, 'The delivery slot cannot be saved.'):
                _ = review_page.submit(self.root, request, self.status, snapshot=first)
        original, = the_list.records(keeper.id)
        self.assertEqual(original.report, list_records.ListReport(
            list_records.ReportKind.VALIDATION, key, 'Check the first row.',
            validation_log=review_items.ValidationLogStart(1)))

        cache = review_page.ReviewSnapshotCache(self.root, start_worker=False)
        self.addCleanup(cache.close)
        words = 'Check the last row.'
        saved = cache.save(self.card_body(cache.get(), key, 'validate', words), self.status)
        assert isinstance(saved.delivery, change_page.MessageDelivery)
        result_words = 'The last row covers the margin.'
        result = change_review.save_verdict(self.fixture.review_list, 'C1', result_words, self.fixture.production,
                                            validation_id=saved.delivery.attempt)
        self.assertIsInstance(result, change_review.VerdictSaved)
        updated, = the_list.records(keeper.id)
        html = self.studio_item_detail(keeper.id, updated)
        self.assertTrue('<h3>Validation result</h3><p>'+result_words+'</p>' in html)
        self.assertEqual(updated.number, original.number)
        self.assertEqual(updated.report, list_records.ListReport(
            list_records.ReportKind.VALIDATION, key, words, validation_log=review_items.ValidationLogStart(2)))

    def test_validation_list_details_show_only_the_filed_attempt(self) -> None:
        keeper = fixture_member('producer', name='morty')
        key = 'page-owner/C1'
        first, _ = review_page.submit(self.root, self.body(key, 'validate', 'Check the first margin.'), self.status)
        assert isinstance(first, change_page.MessageDelivery)
        prior_words = 'The first margin is too wide.'
        result = change_review.save_verdict(self.fixture.review_list, 'C1', prior_words, self.fixture.production,
                                            validation_id=first.attempt)
        self.assertIsInstance(result, change_review.VerdictSaved)

        cache = review_page.ReviewSnapshotCache(self.root, start_worker=False)
        self.addCleanup(cache.close)
        second = cache.save(self.card_body(cache.get(), key, 'validate', 'Check the second margin.'), self.status)
        assert isinstance(second.delivery, change_page.MessageDelivery)
        item, = the_list.records(keeper.id)
        pending = self.studio_item_detail(keeper.id, item)
        self.assertFalse('<h3>Validation result</h3>' in pending, 'The pending check has no result.')

        current_words = 'The second margin is too narrow.'
        result = change_review.save_verdict(self.fixture.review_list, 'C1', current_words, self.fixture.production,
                                            validation_id=second.delivery.attempt)
        self.assertIsInstance(result, change_review.VerdictSaved)
        completed = self.studio_item_detail(keeper.id, list_records.load(keeper.id, item.id))
        self.assertIn('<h3>Validation result</h3><p>'+current_words+'</p>', completed)
        self.assertFalse('<h3>Validation result</h3><p>'+prior_words+'</p>' in completed,
                         'The result omits the previous failure.')

    def test_moved_validation_shows_its_result_after_the_move_marker_write_fails(self) -> None:
        keeper = fixture_member('producer', name='morty')
        key = 'page-owner/C1'
        first, _ = review_page.submit(self.root, self.body(key, 'validate', 'Check the first margin.'), self.status)
        assert isinstance(first, change_page.MessageDelivery)
        first_result = change_review.save_verdict(self.fixture.review_list, 'C1', 'The first check failed.',
                                                  self.fixture.production, validation_id=first.attempt)
        self.assertIsInstance(first_result, change_review.VerdictSaved)

        second, _ = review_page.submit(self.root, self.body(key, 'validate', 'Check the next margin.'), self.status)
        assert isinstance(second, change_page.MessageDelivery)
        with patch.object(change_review, 'record_review_log', side_effect=OSError('The source write failed.')):
            with self.assertRaisesRegex(OSError, 'The source write failed'):
                _ = the_list.move_review_waits(self.root, staff.snapshot())
        saved, = the_list.records(keeper.id)
        pending = self.studio_item_detail(keeper.id, saved)
        self.assertFalse('<h3>Validation result</h3>' in pending, 'The pending check has no result.')

        words = 'The second check failed.'
        result = change_review.save_verdict(self.fixture.review_list, 'C1', words, self.fixture.production,
                                            validation_id=second.attempt)
        self.assertIsInstance(result, change_review.VerdictSaved)
        self.assertEqual(the_list.move_review_waits(self.root, staff.snapshot()), [])
        self.assertEqual(the_list.records(keeper.id), [saved])

        third, _ = review_page.submit(self.root, self.body(key, 'validate', 'Check the last margin.'), self.status)
        assert isinstance(third, change_page.MessageDelivery)
        third_result = change_review.save_verdict(self.fixture.review_list, 'C1', 'The third check failed.',
                                                  self.fixture.production, validation_id=third.attempt)
        self.assertIsInstance(third_result, change_review.VerdictSaved)
        page = self.studio_item_detail(keeper.id, list_records.load(keeper.id, saved.id))
        self.assertEqual(re.findall(r'<h3>Validation result</h3><p>(.*?)</p>', page), [words])

    def test_move_review_waits_retries_without_duplicate_items_or_log_lines(self) -> None:
        keeper = fixture_member('producer', name='morty')
        key = 'page-owner/C1'
        _ = review_page.submit(self.root, self.body(key, 'validate', 'Check the result.'), self.status)
        with patch.object(change_review, 'record_review_log', side_effect=OSError('The source write failed.')):
            with self.assertRaisesRegex(OSError, 'The source write failed'):
                _ = the_list.move_review_waits(self.root, staff.snapshot())
        partial, = the_list.records(keeper.id)
        report = investigation.write_record(self.fixture.unit.id, 'Check startup', 'Keep the full words.\n\nCheck the log.',
                                    waiting_why='A check is due.')
        before = {item.key:item for item in review_items.read(self.root)}
        report_key = review_items.investigation_record_key(report)
        self.assertEqual(before[key].state, review_items.ReviewState.VALIDATING)
        self.assertEqual(before[report_key].state, review_items.ReviewState.WAITING)
        with (patch.object(staff, 'caller_identity', return_value=keeper.current_session),
              patch.object(review_link, 'review_root', return_value=self.root)):
            with redirect_stdout(io.StringIO()) as first:
                self.assertEqual(the_list.main(['move-review-waits']), 0)
            with redirect_stdout(io.StringIO()) as repeat:
                self.assertEqual(the_list.main(['move-review-waits']), 0)
        self.assertEqual(len(first.getvalue().splitlines()), 2)
        self.assertEqual(repeat.getvalue(), '')
        rows = the_list.records(keeper.id)
        self.assertEqual(len(rows), 2)
        self.assertIn(partial, rows)
        current = review_page.build_snapshot(self.root)
        self.assertTrue({key, report_key}.isdisjoint(entry['key'] for entry in current.entries))
        for row in rows:
            assert isinstance(row.report, list_records.ListReport)
            moved_key = row.report.evidence_key
            record = current.records[moved_key]
            self.assertEqual(record.log[:-1], before[moved_key].log)
            self.assertEqual(record.log[-1].words, f'moved to List item {row.number}')
        native = investigation.load(report.owner, report.id)
        self.assertEqual(native.question, report.question)
        self.assertIsInstance(native.list_destination, list_destination.ListDestination)
        self.assertEqual(partial.report, list_records.ListReport(list_records.ReportKind.VALIDATION, key, 'Check the result.',
                                                           validation_log=review_items.ValidationLogStart(1)))

    def test_move_review_waits_keeps_sources_that_open_after_the_scan(self) -> None:
        keeper = fixture_member('producer', name='morty')
        report = investigation.write_record(self.fixture.unit.id, 'Check the startup', 'Read the startup log.',
                                    waiting_why='A check is due.')
        key = 'page-owner/C1'
        delivery, _ = review_page.submit(self.root, self.body(key, 'question', 'Check the log.'), self.status)
        assert isinstance(delivery, change_page.MessageDelivery)
        question = self.status.slots(delivery.page, delivery.row).question
        assert isinstance(question, change_page.OpenQuestion)
        scanned = review_items.read(self.root)
        self.assertTrue(self.status.answer_question(delivery.page, delivery.row, question.question_id, 'The log is clear.'))
        _ = investigation.answer(report.owner, report.id, 'The service starts.')
        filed = the_list.records(keeper.id)
        with patch.object(review_items, 'read', return_value=scanned):
            self.assertEqual(the_list.move_review_waits(self.root, staff.snapshot()), [])
        self.assertEqual(the_list.records(keeper.id), filed)
        current = {item.key: item for item in review_items.read(self.root)}
        for identity in (key, review_items.investigation_record_key(report)):
            self.assertEqual(current[identity].state, review_items.ReviewState.OPEN)
            self.assertFalse(any(review_items.list_move_event(event) for event in current[identity].log))

    def test_migrated_investigation_reply_stays_on_the_list(self) -> None:
        keeper = fixture_member('producer', name='morty')
        owner = self.fixture.unit
        report = investigation.write_record(owner.id, 'Check the startup', 'Read the startup log.',
                                    waiting_why='A check is due.')
        destination, = the_list.move_review_waits(self.root, staff.snapshot())
        self.assertEqual(destination.keeper, keeper.id)
        _ = investigation.answer(owner.id, report.id, 'The service starts.')
        key = review_items.investigation_record_key(report)
        self.assertNotIn(key, {item.key for item in review_items.read_open(self.root)})
        _, queue = review_items.next_queue('investigation', owner, False, staff.snapshot())
        self.assertEqual(queue, [])
        self.assertEqual(review_items.ready_investigations(owner.id), 0)
        item = list_records.load(keeper.id, f"L{destination.number}")
        page = self.studio_item_detail(keeper.id, item)
        self.assertIn('Read the startup log.', page)
        self.assertEqual(page.count(review_page.answer_section('The service starts.')), 1)

    def test_migrated_change_keeps_the_request_and_reply_on_the_list(self) -> None:
        keeper = fixture_member('producer', name='morty')
        key = 'page-owner/C1'
        words = 'Check the final entry in the log.'
        delivery, _ = review_page.submit(self.root, self.body(key, 'question', words), self.status)
        assert isinstance(delivery, change_page.MessageDelivery)
        slots = self.status.slots(delivery.page, delivery.row)
        question = slots.question
        assert isinstance(question, change_page.OpenQuestion)
        self.status.write_slots(delivery.page, delivery.row, replace(slots, waiting_why=''))
        before = next(item for item in review_items.read(self.root) if item.key == key)
        self.assertEqual(before.waiting_why, '')

        _ = the_list.move_review_waits(self.root, staff.snapshot())
        report, = the_list.records(keeper.id)
        self.assertEqual(report.report, list_records.ListReport(list_records.ReportKind.CHANGE, key, words))
        self.assertTrue(self.status.answer_question(delivery.page, delivery.row, question.question_id, 'The entry is present.'))
        self.assertNotIn(key, {item.key for item in review_items.read_open(self.root)})
        page = self.studio_item_detail(keeper.id, list_records.load(keeper.id, report.id))
        self.assertIn(words, page)
        self.assertIn('The entry is present.', page)

    def test_moved_efficiency_keeps_the_pending_question_words(self) -> None:
        keeper = fixture_member('producer', name='morty')
        _, key = self.decisions()
        words = 'Which check will this remove?\n\nKeep the crash check.'
        _ = review_page.submit(self.root, self.body(key, 'question', words), self.status)
        item = next(item for item in review_items.read(self.root) if item.key == key)
        self.assertEqual(item.state, review_items.ReviewState.WAITING)

        _ = the_list.move_review_waits(self.root, staff.snapshot())
        row, = the_list.records(keeper.id)
        self.assertEqual(row.report, list_records.ListReport(list_records.ReportKind.EFFICIENCY, key, words))

    def test_investigation_file_command_uses_the_shared_list_report(self) -> None:
        keeper = fixture_member('producer', name='morty')
        owner = self.fixture.unit
        with (patch.object(staff, 'caller_identity', return_value=owner.current_session),
              redirect_stdout(io.StringIO()) as result):
            self.assertEqual(investigation.main(['file', '--title', 'Check the startup',
                '--question', 'Read the startup log.', '--waiting-why', 'A check is due.']), 0)
        report = investigation.load(owner.id, result.getvalue().strip())
        item, = the_list.records(keeper.id)
        self.assertEqual(report.list_destination, list_destination.ListDestination(keeper.id, item.number))
        key = review_items.investigation_record_key(report)
        self.assertEqual(item.report, list_records.ListReport(list_records.ReportKind.INVESTIGATION, key, report.question))
        self.assert_studio_report(review_page.build_snapshot(self.root), key,
                                  review_page.report_url(list_destination.ListDestination(keeper.id, item.number)))

    def test_investigation_file_reuses_the_native_id_after_interrupted_list_filing(self) -> None:
        keeper = fixture_member('producer', name='morty')
        owner = self.fixture.unit
        arguments = ['file', '--title', 'Check the startup', '--question', 'Read the startup log.',
                     '--waiting-why', 'A check is due.']
        with patch.object(staff, 'caller_identity', return_value=owner.current_session):
            with (patch.object(the_list, 'file_report', side_effect=OSError('The List write failed.')),
                  redirect_stdout(io.StringIO()) as failed, redirect_stderr(io.StringIO())):
                self.assertEqual(investigation.main(arguments), 1)
            self.assertEqual(failed.getvalue(), '')
            before, = investigation.records(owner.id)
            self.assertEqual(the_list.records(keeper.id), [])

            review_actions.recover_interrupted_list_reports()
            first, = the_list.records(keeper.id)
            with redirect_stdout(io.StringIO()) as retried:
                self.assertEqual(investigation.main(arguments), 0)
            self.assertEqual(retried.getvalue(), before.id+'\n')
            review_actions.recover_interrupted_list_reports()
            self.assertEqual(the_list.records(keeper.id), [first])
            self.assertEqual([record.id for record in investigation.records(owner.id)], [before.id])

            with redirect_stdout(io.StringIO()) as filed_again:
                self.assertEqual(investigation.main(arguments), 0)
            self.assertNotEqual(filed_again.getvalue(), retried.getvalue())
            self.assertEqual(len(the_list.records(keeper.id)), 2)

    def test_investigation_file_retries_titles_with_quotes_and_spaces(self) -> None:
        keeper = fixture_member('producer', name='morty')
        owner = self.fixture.unit
        cases = (('Check the "ready" status', True), ('  Check the pause  ', False),
                 ('  Check the "start" status  ', True))
        with patch.object(staff, 'caller_identity', return_value=owner.current_session):
            for title, recover in cases:
                with self.subTest(title=title, recover=recover):
                    previous = investigation.records(owner.id)
                    list_count = len(the_list.records(keeper.id))
                    arguments = ['file', '--title', title, '--question', 'Read the log.',
                                 '--waiting-why', '  A check is due.  ']
                    with (patch.object(the_list, 'file_report', side_effect=OSError('The List write failed.')),
                          redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO())):
                        self.assertEqual(investigation.main(arguments), 1)
                    before = investigation.records(owner.id)
                    self.assertEqual(len(before), len(previous)+1)
                    self.assertEqual(before[-1].title, title)
                    if recover:
                        review_actions.recover_interrupted_list_reports()
                    with redirect_stdout(io.StringIO()) as retried:
                        self.assertEqual(investigation.main(arguments), 0)
                    self.assertEqual(retried.getvalue(), before[-1].id+'\n')
                    self.assertEqual(len(investigation.records(owner.id)), len(before))
                    self.assertEqual(len(the_list.records(keeper.id)), list_count+1)

    def test_investigation_file_skips_an_unrelated_pending_record_with_a_damaged_body(self) -> None:
        keeper = fixture_member('producer', name='morty')
        owner = self.fixture.unit
        with investigation.file_for_list(investigation.InvestigationPurpose.LIST_INVESTIGATION):
            damaged = investigation.write_record(owner.id, '  Check the "old" log  ', 'Read the old log.',
                                         waiting_why='A check is due.')
        path = investigation.review_record_path(owner.id, damaged.id)
        contents = path.read_text().partition(record_store.section('Answer'))[0]
        _ = path.write_text(contents)

        with (patch.object(staff, 'caller_identity', return_value=owner.current_session),
              redirect_stdout(io.StringIO()) as filed, redirect_stderr(io.StringIO()) as errors):
            status = investigation.main(['file', '--title', '  Check the "new" log  ',
                                         '--question', 'Read the new log.', '--waiting-why', 'A check is due.'])
        self.assertEqual(status, 0, errors.getvalue())
        error, = errors.getvalue().splitlines()
        self.assertTrue(error.startswith(f'investigation: {path}:'), error)
        report = investigation.load(owner.id, filed.getvalue().strip())
        row, = the_list.records(keeper.id)
        self.assertEqual(report.list_destination, list_destination.ListDestination(keeper.id, row.number))
        self.assertEqual(path.read_text(), contents)

    def test_investigation_file_skips_an_unrelated_pending_record_with_invalid_utf8(self) -> None:
        keeper = fixture_member('producer', name='morty')
        owner = self.fixture.unit
        with investigation.file_for_list(investigation.InvestigationPurpose.LIST_INVESTIGATION):
            damaged = investigation.write_record(owner.id, 'Old report', 'Read the old log.', waiting_why='A check is due.')
        path = investigation.review_record_path(owner.id, damaged.id)
        contents = path.read_bytes().replace(b'Read the old log.', b'Read the old log\xff')
        _ = path.write_bytes(contents)

        with (patch.object(staff, 'caller_identity', return_value=owner.current_session),
              redirect_stdout(io.StringIO()) as filed, redirect_stderr(io.StringIO()) as errors):
            status = investigation.main(['file', '--title', 'New report', '--question', 'Read the new log.',
                                         '--waiting-why', 'A check is due.'])
        self.assertEqual(status, 0, errors.getvalue())
        error, = errors.getvalue().splitlines()
        self.assertTrue(error.startswith(f'investigation: {path}:'), error)
        self.assertIn('utf-8', error)
        identity = filed.getvalue().strip()
        self.assertEqual(identity, f'I{int(damaged.id[1:])+1}')
        report = investigation.load(owner.id, identity)
        row, = the_list.records(keeper.id)
        self.assertEqual(report.list_destination, list_destination.ListDestination(keeper.id, row.number))
        self.assertEqual(path.read_bytes(), contents)

        with (patch.object(staff, 'caller_identity', return_value=owner.current_session),
              redirect_stdout(io.StringIO()) as refused, redirect_stderr(io.StringIO())):
            status = investigation.main(['file', '--title', 'Old report', '--question', 'Read the old log.',
                                         '--waiting-why', 'A check is due.'])
        self.assertEqual(status, 1)
        self.assertEqual(refused.getvalue(), '')
        self.assertEqual(the_list.records(keeper.id), [row])
        self.assertEqual(path.read_bytes(), contents)

    def test_completed_bug_stays_in_its_store_and_out_of_review(self) -> None:
        producer = fixture_member('producer', name='builds')
        bug = investigation.write_record(producer.id, 'Check the build', 'Which step stopped?', waiting_why='builds checks the failure.',
                                 kind=investigation.InvestigationKind.BUG)
        with patch.object(the_list, 'file_exchanges', side_effect=OSError('The List save failed.')):
            _ = investigation.answer(bug.owner, bug.id, 'The test step.')
        key = f'investigation/{bug.owner}/{bug.id}'
        before = review_page.build_snapshot(self.root)
        request = console.NewsRequest(self.root)
        self.assertTrue(any(item.startswith(key+'/') for item in review_page.waiting_items(request, snapshot=before)))

        _ = investigation.mark_read(bug.owner, bug.id)
        with patch.object(investigation, 'read_review_record', wraps=investigation.read_review_record) as read:
            after = review_page.build_snapshot(self.root)
        read.assert_not_called()
        for show, _ in review_page.SHOWS:
            page = after.render(show=show)
            self.assertNotIn(key.encode(), page)
            self.assertNotIn(f'data-filter-value="staff:{producer.id}"'.encode(), page)
        waiting = review_page.waiting_items(console.NewsRequest(self.root), snapshot=after)
        self.assertFalse(any(item.startswith(key+'/') for item in waiting))
        self.assertEqual(investigation.load(bug.owner, bug.id).state, investigation.InvestigationState.READ)

    def test_open_read_skips_done_payloads_and_retains_full_selected_records(self) -> None:
        question_key = self.question()
        ready = self.investigation()
        _ = self.investigation(False)
        _ = investigation.mark_read(ready.owner, ready.id)
        delivery, _ = review_page.submit(self.root, self.body(question_key, 'answer', 'Use the first layout.'), self.status)
        self.deliver_review_message(delivery, self.status)
        _ = change_review.save_verdict(self.fixture.review_list, 'C1', 'works', self.fixture.production)
        all_items = review_items.read(self.root)
        members = staff.snapshot()
        expected_owners = {item.owner:review_page.owner_name(item, members) for item in all_items}
        expected_owners.update({item.source_unit:review_items.name(item.source_unit, members)
                                for item in all_items if item.type == review_items.ReviewType.INVESTIGATION})
        owners: dict[staff.StaffId, str] = {}
        with patch.object(review_items, 'change_item', wraps=review_items.change_item) as project_change, patch.object(
                review_items, 'question_item', wraps=review_items.question_item) as project_question, patch.object(
                investigation, 'read_review_record', wraps=investigation.read_review_record) as load_investigation:
            opened = review_items.read(self.root, show='open', owner_options=owners)
        self.assertEqual(opened, [item for item in all_items if item.state == review_items.ReviewState.OPEN])
        self.assertEqual(owners, expected_owners, 'The owner menu includes owners of omitted Done records.')
        self.assertTrue(project_change.called)
        self.assertFalse(any(cast(dict[str, str], call.args[1]).get('Verdict') for call in project_change.call_args_list),
                         'An Open read does not project a Done change.')
        self.assertFalse(project_question.called, 'An Open read does not project a closed question.')
        self.assertNotIn(ready.id, [cast(Path, call.args[0]).stem for call in load_investigation.call_args_list],
                         'An Open read does not load a read investigation.')
        for show in ('Open', 'Done', 'all'):
            with self.subTest(show=show):
                expected = all_items if show == 'all' else [item for item in all_items if item.state == show]
                self.assertEqual(review_items.read(self.root, show=show), expected)

    def test_native_writer_allocates_question_id_without_decoding_malformed_closed_registration(self) -> None:
        key = self.question()
        identities = update_registration.QuestionStaff.for_record(staff.snapshot())
        record = update_registration.question_records_for_document(self.fixture.production, identities)[0]
        _ = record.item.pop('review_id', None)
        lines = record.path.read_text().splitlines()
        _ = record.path.write_text('\n'.join('registration: '+json.dumps(record.item)
            if line.startswith('registration: ') else line for line in lines)+'\n')
        closed = record.path.with_name('question-closed.md')
        _ = closed.write_text('---\nrecord_type: question\nstatus: closed\n'
            +f'production_id: {record.owner}\nasked_by: {record.asker}\n'
            +'registration: {"review_id": "Q8", invalid}\n---\n')
        update_registration.write_question_record(record, assign_id=True)
        opened = review_items.read(self.root, show='open')
        self.assertEqual(next(item.id for item in opened if item.key == key), 'page-owner/Q9',
                         'F003: allocate after existing IDs without decoding a malformed closed registration.')

    def test_open_retains_reviewed_change_without_verdict(self) -> None:
        _ = change_review.save_verdict(self.fixture.review_list, 'C1', 'works', self.fixture.production)
        text = self.fixture.review_list.read_text()
        _ = self.fixture.review_list.write_text(text.replace('| works |', '|  |'))
        all_items = review_items.read(self.root)
        expected = next(item for item in all_items if item.key == 'page-owner/C1')
        self.assertEqual(expected.state, review_items.ReviewState.OPEN)
        opened = review_items.read(self.root, show='open')
        self.assertEqual(next((item for item in opened if item.key == expected.key), None), expected,
                         'F005: the Verdict decides the state in both Reviewed and Open.')

    def test_open_skips_investigation_that_disappears_after_enumeration(self) -> None:
        record = self.investigation()
        missing = investigation.folder(record.owner) / (record.id+'.md')
        original = Path.open

        def open_record(path: Path, *args: object, **kwargs: object) -> TextIO:
            if path == missing:
                raise FileNotFoundError(str(path))
            return cast(Callable[..., TextIO], original)(path, *args, **kwargs)

        with patch.object(Path, 'open', open_record):
            opened = review_items.read(self.root, show='open')
        self.assertNotIn('investigation/'+record.owner+'/'+record.id, [item.key for item in opened],
                         'F004: skip a record that disappears before state selection.')

    def test_proposal_read_scans_each_shared_folder_once(self) -> None:
        folder = self.fixture.temporary / 'shared-proposals'
        folder.mkdir()
        other_doc = self.fixture.repo / 'other.md'
        _ = other_doc.write_text(f'# Other\n- **Proposals:** {folder}\n')
        other = fixture_member('showrunner', name='other', doc=staff.LiveDoc(local_machine(), other_doc))
        _ = self.fixture.production.write_text(self.fixture.production.read_text()+f'- **Proposals:** {folder}\n')
        paths: list[Path] = []
        for identity, owner, extra in (('P1', self.fixture.unit.id, ''), ('P2', other.id, ''),
                                       ('P3', other.id, 'unit: implementer\n')):
            path = folder / (identity+'.md')
            paths.append(path)
            _ = path.write_text('---\nstatus: open\ntags: [proposal]\nstage: backlog\n'
                +f'proposed_by: {owner}\nproposal_id: {identity}\ndate_created: 2026-11-01\n{extra}---\n')
        with patch.object(issue_store, 'frontmatter', wraps=issue_store.frontmatter) as read_header:
            opened = review_items.proposal_items(staff.snapshot(), (self.fixture.production, other_doc),
                                                states=review_items.selected_states('open'))
        self.assertEqual({item.id for item in opened}, {'page-owner/P1', 'other/P2'})
        calls = [call.args[0] for call in read_header.call_args_list]
        self.assertEqual({path:calls.count(path) for path in paths}, dict.fromkeys(paths, 1),
                         'Read each proposal header once when productions share a folder.')
        (self.fixture.repo / 'extra').mkdir()
        variants = {
            'relative':Path(os.path.relpath(self.fixture.production)),
            'equivalent':self.fixture.repo / 'extra' / '..' / self.fixture.production.name,
        }
        members = staff.snapshot()
        expected_queue = next_item.read_queue('proposal', self.fixture.production, record=members)
        for spelling, document in variants.items():
            with self.subTest(path=spelling):
                self.assertEqual(review_items.proposals(document, record=members), 1,
                                 'F006: an equivalent production path retains the proposal count.')
                self.assertEqual(next_item.read_queue('proposal', document, record=members), expected_queue,
                                 'F006: an equivalent production path retains the /next entry.')
                with patch.object(issue_store, 'frontmatter', wraps=issue_store.frontmatter) as read_header:
                    opened = review_items.proposal_items(members, (document, other_doc),
                                                        states=review_items.selected_states('open'))
                self.assertEqual({item.id for item in opened}, {'page-owner/P1', 'other/P2'})
                calls = [call.args[0] for call in read_header.call_args_list]
                self.assertEqual({path:calls.count(path) for path in paths}, dict.fromkeys(paths, 1),
                                 'F006: equivalent production paths keep one scan per shared folder.')

    def test_fast_reads_keep_count_queue_news_and_list_results(self) -> None:
        _ = self.question()
        ready = self.investigation()
        _ = self.investigation(False)
        _ = investigation.mark_read(ready.owner, ready.id)
        _ = change_review.save_verdict(self.fixture.review_list, 'C1', 'works', self.fixture.production)
        proposals = self.fixture.temporary / 'shared-proposals'
        proposals.mkdir()
        for name, fields in (('first', 'depends_on: [approved]'), ('approved', 'unit: implementer')):
            _ = (proposals / (name+'.md')).write_text('---\nstatus: open\ntags: [proposal]\nstage: backlog\n'
                +f'proposed_by: {self.fixture.unit.id}\nproposal_id: {name}\ndate_created: 2026-11-01\n{fields}\n---\n')
        ledger = self.fixture.temporary / 'shared-efficiency.md'
        _ = ledger.write_text('- 2026-11-01 tests: Open — proposed\n- 2026-11-02 tests: Done — accepted\n')
        _ = self.fixture.production.write_text(self.fixture.production.read_text()
            +f'- **Proposals:** {proposals}\n- **Efficiency ledger:** {ledger}\n')
        members = staff.snapshot()
        owner = next(row for row in members.rows if row.name == 'page-owner')
        identities = update_registration.QuestionStaff.for_record(members)
        original = review_items.read_kind

        def all_states(kind: review_items.ReviewType, scope: Path | staff.StaffRow,
                       record: staff.StaffSnapshot, *, below: bool = False, sources: list[Path] | None = None,
                       own: list[Issue] | None = None, show: str = 'all',
                       zone: ZoneInfo | None = None) -> list[review_items.ReviewItem]:
            _ = show
            return original(kind, scope, record, below=below, sources=sources, own=own, zone=zone)

        def results() -> tuple[footer_counts.FooterCounts, tuple[int, str], list[next_item.Queue], str]:
            counts = footer_counts.read_counts(self.fixture.production, record=members)
            questions = counts_row.question_counts(owner, user_zone(), identities, None)
            queues = [next_item.read_queue(kind, self.fixture.production)
                      for kind in ('question', 'change', 'investigation', 'proposal', 'efficiency')]
            return counts, questions, queues, list_page.counts_strip()

        with patch.object(review_items, 'read_kind', side_effect=all_states):
            before = results()
        self.assertEqual(results(), before, 'Counts, /next and The List keep the same results.')
        now = datetime.now(user_zone())
        expected_news = frozenset(item.key+'/'+item.times.updated.isoformat() for item in review_items.read(self.root)
                                  if item.for_you(now) and review_page.listed_in_review(item))
        self.assertEqual(review_page.waiting_items(console.NewsRequest(self.root)), expected_news,
                         'Console news and the nav new mark keep the same records and revisions.')

        listing = self.fixture.review_list
        saved = listing.read_text()
        _ = listing.write_text(re.sub(r'\| C1 \|[^\n]*', lambda row: row[0].replace('works', '', 1), saved))
        unrelated = change_routing.delivery_path(self.root, listing, 'C97')
        for has_delivery in (False, True):
            with self.subTest(reviewed_without_verdict=True, has_delivery=has_delivery):
                if has_delivery:
                    _ = unrelated.write_text('{}')
                visible = {item.queue_key for item in review_items.read_open(self.root)
                           if item.type == review_items.ReviewType.CHANGE}
                self.assertIn('C1', visible)
                self.assertEqual({entry.key for entry in next_item.read_queue('change', self.fixture.production).entries},
                                 visible)
                self.assertEqual(footer_counts.change_counts(self.fixture.production, members), (len(visible), 0))

    def test_review_reads_each_store_that_the_page_shows_once(self) -> None:
        with patch.object(review_items, 'proposal_items', return_value=[]) as proposals, patch.object(
                review_items, 'efficiency_items', return_value=[]) as efficiency:
            _ = review_page.render(self.root)
        proposals.assert_called_once()
        efficiency.assert_called_once()

    def test_review_nav_replaces_the_three_pages_and_marks_only_for_you(self) -> None:
        _ = self.question()
        _ = self.investigation(False)
        pages = console.read_pages()
        identities = tuple(page.identity for page in pages)
        self.assertEqual(next(page.icon for page in pages if page.identity == 'review'), 'inbox', 'F009: use the Review icon')
        self.assertIn('review', identities)
        self.assertFalse({'changes','questions','investigations'}.intersection(identities))
        request = console.NewsRequest(self.root)
        waiting = review_page.waiting_items(request)
        self.assertFalse(any(key.startswith('investigation/') for key in waiting))
        self.assertTrue(any(key.startswith('question/') for key in waiting))
        self.assertEqual(review_page.legacy_url('/console/changes.html','type=questions'),'/console/review.html?type=question')

    def test_each_type_has_the_approved_action_groups_and_later(self) -> None:
        proposal, efficiency = self.decisions()
        question = self.question()
        ready = self.legacy_investigation()
        expected = {question:('answer','feedback','question'),
                    'page-owner/C1':('works','not works','validate','feedback','question'),
                    f'investigation/{ready.owner}/{ready.id}':('read','feedback','question'),
                    proposal:('approve','decline','feedback','question'),
                    efficiency:('approve','decline','feedback','question')}
        token, initial = change_browser.browser_manifest(change_page.console_folder(self.root))
        for item in review_items.read(self.root):
            if item.key not in expected:
                continue
            with self.subTest(kind=item.type):
                self.assertEqual(item.actions,expected[item.key])
                form = review_page.form(item,change_page.ReviewBrowser(token,initial),4,'fixture-revision')
                self.assertIn('Closes the item',form)
                if item.type == review_items.ReviewType.CHANGE:
                    self.assertIn('<span>Sends to <span class="staff-name" data-color-text="role.showrunner"'
                                  + ' style="color:#a379fd">showrunner</span></span>', form)
                    self.assertIn('value="validate">Ask showrunner to check</button>', form)
                else:
                    self.assertIn('The item returns to you', form)
                if item.type == review_items.ReviewType.QUESTION:
                    # List 2412: a question card has no Later.
                    self.assertNotIn('data-later-toggle', form)
                    continue
                self.assertIn('aria-haspopup="menu" aria-expanded="false" data-later-toggle>Later',form)
                for label in ('1 hour','Tomorrow','Next week','Pick a date…'):
                    self.assertIn('<span>'+label+'</span>',form)
                self.assertNotIn('Until delivered',form)
                self.assertNotIn('type="datetime-local"',form)
                self.assertIn('type="hidden" name="later"',form)
                self.assertIn('role="grid"',form)
                self.assertIn('role="combobox" aria-expanded="false" data-later-time',form)
                self.assertIn('value="later">Save',form)
                self.assertNotIn('value="skip"',form)

    def test_review_render_reads_card_motion_settings(self) -> None:
        before = review_page.build_snapshot(self.root)
        _ = write_config_fixture(conf.path('review_links'), 'card_fade_out_ms=365\ncard_fade_in_ms=725\n')
        after = review_page.build_snapshot(self.root)
        self.assertNotEqual(after.version, before.version)
        self.assertIn(b'data-card-fade-out-ms="365" data-card-fade-in-ms="725"', after.render())
        self.assertIn(b'"cardFadeOutMs": 365, "cardFadeInMs": 725', after.index_response())

    def test_park_settings_validate_the_times_weekday_and_step(self) -> None:
        lines = ('# whole: 1..1440', 'later_soon_minutes=60', 'later_morning=09:30',
                 'later_week_day=Wednesday', 'later_week_time=10:35', '# whole: 1..60', 'park_time_step_minutes=15')
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder)/'review_links.conf'
            _ = path.write_text('\n'.join(lines)+'\n',encoding='utf-8')
            self.assertEqual(record_table.park_settings(conf.read(path)),
                             {'soon': 60, 'morning': 570, 'weekDay': 3, 'weekTime': 635, 'step': 15})
            for bad in ('later_soon_minutes=0', 'later_morning=9:00', 'later_morning=24:00', 'later_week_day=Wed',
                        'later_week_time=9:00', 'park_time_step_minutes=61'):
                with self.subTest(bad=bad):
                    key = bad.split('=')[0]
                    _ = path.write_text('\n'.join(bad if line.startswith(key+'=') else line for line in lines)+'\n',
                                        encoding='utf-8')
                    with self.assertRaisesRegex(ValueError,key):
                        _ = record_table.park_settings(conf.read(path))

    def test_ask_question_and_one_owner_answer_command_for_each_type(self) -> None:
        decisions = self.decisions()
        question = self.question()
        ready = self.legacy_investigation()
        keys = (question,'page-owner/C1',f'investigation/{ready.owner}/{ready.id}',*decisions)
        for key in keys:
            with self.subTest(key=key):
                item = next(item for item in review_items.read(self.root) if item.key == key)
                delivery, result = review_page.submit(self.root,self.body(key,'question','Check the second case.'),self.status)
                expected_answer = 'question saved' if item.type == review_items.ReviewType.CHANGE else 'question sent'
                self.assertEqual(result, expected_answer)
                self.assertIsInstance(delivery,change_page.MessageDelivery)
                assert isinstance(delivery,change_page.MessageDelivery)
                self.assertIn(item.owner,delivery.recipients)
                self.assertIn('change_page.py answer-question --item '+key,delivery.message)
                change_page.deliver(delivery,self.status)
                pending = next(item for item in review_items.read(self.root) if item.key == key)
                self.assertEqual(pending.state, review_items.ReviewState.WAITING)
                snapshot = review_page.build_snapshot(self.root)
                entry = review_page.card_entry(snapshot.records[key], snapshot.members, snapshot.names, snapshot.zone)
                self.assertTrue(entry.get('answering'))
                if item.type == review_items.ReviewType.CHANGE:
                    self.assertEqual(pending.actions, ('works', 'not works', 'feedback'))
                    card = snapshot.body(key).decode()
                    self.assertRegex(card, r'<textarea (?![^>]*(?:disabled|readonly))[^>]*name="feedback"')
                    for action in pending.actions:
                        self.assertIn(f'value="{action}"', card)
                    self.assertNotIn('value="question"', card)
                    with self.assertRaisesRegex(change_page.ChangeHandoffRefused, 'already with the showrunner'):
                        _ = review_page.submit(self.root, self.card_body(snapshot, key, 'question', 'Ask again.'),
                                               self.status, snapshot=snapshot)
                reference = pending.id if item.type in (review_items.ReviewType.QUESTION,
                                                        review_items.ReviewType.INVESTIGATION) else key
                args = ['answer-question','--item',reference,'--text','The second case passes.']
                request = self.status.slots(delivery.page,delivery.row).question
                assert isinstance(request,change_page.OpenQuestion)
                args += ['--question',request.question_id]
                now = datetime.now(user_zone())
                until = now + timedelta(days=1)
                if item.type == review_items.ReviewType.CHANGE:
                    review_later.save(key, until)
                with patch.object(the_list, "_save", side_effect=OSError("The List save failed.")):
                    self.assertEqual(change_page.main(args),0)
                returned = next(item for item in review_items.read(self.root) if item.key == key)
                self.assertEqual(returned.state, review_items.ReviewState.OPEN)
                self.assertEqual(sum('The second case passes.' in entry.words for entry in returned.log),1)
                self.assertEqual(sum('Check the second case.' in entry.words for entry in returned.log),1)
                if item.type == review_items.ReviewType.CHANGE:
                    self.assertTrue(returned.for_you(now), 'The answered change is visible in Open.')
                    # Mark read returns the item to Later.
                    self.assertEqual(review_later.times()[key], until)
                if key in decisions:
                    snapshot = review_page.build_snapshot(self.root)
                    self.assertTrue(snapshot.records[key].unread_answer)
                    request = self.card_body(snapshot, key, 'read')
                    _, result = review_page.submit(self.root, request, self.status, snapshot=snapshot)
                    self.assertEqual(result, 'marked read')
                    read = review_page.build_snapshot(self.root).records[key]
                    self.assertFalse(read.unread_answer)
                    self.assertTrue(read.for_you(now))

        with self.subTest(finding='F022'):
            members = staff.snapshot()
            parent = next(row for row in members.rows if row.name == 'page-owner')
            child_doc = self.fixture.production_copy("child")
            child = fixture_member('showrunner', name='child-owner', parent=parent.id,
                                   doc=staff.LiveDoc(local_machine(), child_doc))
            identities = update_registration.QuestionStaff.for_record(staff.snapshot())
            scope = read_production(child, identities.record)
            update_registration.store_questions(scope, [update_registration.OutstandingItem(
                since='2026-11-12T12:00', text='Which layout should the page use?',
                question='Choose the layout.', asked_by=child.id)], identities)
            child_key = next(item.key for item in review_items.read(self.root)
                             if isinstance(item.source, review_items.QuestionSource) and item.owner == child.id)
            for key in (question, child_key):
                delivery, _ = review_page.submit(self.root,self.body(key,'question','Check this exact record.'),self.status)
                self.deliver_review_message(delivery,self.status)
            child_record = next(item.source.record for item in review_items.read(self.root)
                                if item.key == child_key and isinstance(item.source, review_items.QuestionSource))
            child_before = child_record.path.read_bytes()
            for key, answer in ((question, "The parent layout is ready."), (child_key, "The child layout is ready.")):
                item = next(item for item in review_items.read(self.root) if item.key == key)
                page = review_actions.delivery_page(item, self.status)
                pending = self.status.slots(page, page.rows[0]).question
                assert isinstance(pending, change_page.OpenQuestion)
                self.assertEqual(change_page.main(['answer-question','--item',key,'--question',pending.question_id,'--text',answer]),0,
                                 'F022: the exact item selects its record despite identical subtree text')
                returned = next(item for item in review_items.read(self.root) if item.key == key)
                self.assertEqual(returned.state,review_items.ReviewState.OPEN)
                self.assertIn(answer, returned.log[-1].words)
                if key == question:
                    self.assertEqual(change_page.main(['answer-question','--item',key,'--question',pending.question_id,'--text','Repeat parent answer']),1,
                                     'F022: a repeated parent answer cannot select the child')
                    self.assertEqual(child_record.path.read_bytes(),child_before,'F022: only the selected record changes')
                    self.assertEqual(next(item.state for item in review_items.read(self.root) if item.key == child_key),
                                     review_items.ReviewState.WAITING)

    def test_waiting_cards_keep_the_for_you_action_groups(self) -> None:
        decisions = self.decisions()
        question = self.question()
        with patch("scripts.review_links.answer_sources.file_saved_investigation"):
            report = self.investigation()
        keys = (question, f'investigation/{report.owner}/{report.id}', *decisions)
        token, initial = change_browser.browser_manifest(change_page.console_folder(self.root))
        browser = change_page.ReviewBrowser(token, initial)
        words_rows = conf.read('review_links').whole('review_words_rows')
        for key in keys:
            opened = next(item for item in review_items.read(self.root) if item.key == key)
            delivery, _ = review_page.submit(self.root, self.body(key, 'question', 'Check the old case.'), self.status)
            self.deliver_review_message(delivery, self.status)
            waiting = next(item for item in review_items.read(self.root) if item.key == key)
            with self.subTest(kind=opened.type):
                self.assertEqual(waiting.state, review_items.ReviewState.WAITING)
                self.assertEqual(waiting.actions, opened.actions)
                waiting_form = review_page.form(waiting, browser, words_rows, 'fixture-revision')
                opened_form = review_page.form(opened, browser, words_rows, 'fixture-revision')
                self.assertIn('data-review-state="Waiting"', waiting_form)
                self.assertIn('data-review-state="Open"', opened_form)
                self.assertEqual(waiting_form.replace('data-review-state="Waiting"', 'data-review-state="Open"', 1),
                                 opened_form)

    def test_waiting_question_accepts_each_action(self) -> None:
        self.waiting_actions(review_items.ReviewType.QUESTION, ('answer', 'feedback', 'question'))

    def test_waiting_investigation_question_accepts_each_action(self) -> None:
        self.waiting_actions(review_items.ReviewType.INVESTIGATION, ('read', 'feedback', 'question'))

    def test_open_investigation_accepts_each_action(self) -> None:
        self.waiting_actions(review_items.ReviewType.INVESTIGATION, ('read', 'feedback', 'question'), 'native')

    def test_waiting_proposal_accepts_each_action(self) -> None:
        self.waiting_actions(review_items.ReviewType.PROPOSAL, review_items.DECISION_ACTIONS)

    def test_waiting_efficiency_accepts_each_action(self) -> None:
        self.waiting_actions(review_items.ReviewType.EFFICIENCY, review_items.DECISION_ACTIONS)

    def test_deferred_efficiency_accepts_each_action(self) -> None:
        self.waiting_actions(review_items.ReviewType.EFFICIENCY, review_items.DECISION_ACTIONS, 'deferred')

    def test_feedback_saves_each_type_and_uses_startup_delivery_recovery(self) -> None:
        decisions = self.decisions()
        question = self.question()
        ready = self.investigation()
        failed = investigation.write_record(ready.owner, 'Why did the report stop?', 'Read the report.',
                                    waiting_why='The owner must complete the investigation.')
        failed = investigation.answer(failed.owner, failed.id, 'The report is ready.')
        failed_key = f'investigation/{failed.owner}/{failed.id}'
        keys = (question,'page-owner/C1',f'investigation/{ready.owner}/{ready.id}',*decisions,failed_key)
        write = atomic_file.write_bytes_atomic

        def write_delivery(path: Path, content: bytes, *, mode: int | None = None) -> None:
            if path.name.startswith(change_page.DELIVERY_PREFIX):
                fields = cast(change_page.StoredDeliverySlots, json.loads(content))
                saved = fields.get('review_message')
                if saved is not None and saved.get('row') == failed.id and saved['saved'] and 'verdict' in fields:
                    raise OSError('fixture delivery save mark failed')
            write(path, content, mode=mode)

        for key in keys:
            with self.subTest(key=key), patch.object(atomic_file, 'write_bytes_atomic', new=write_delivery):
                item = next(item for item in review_items.read(self.root) if item.key == key)
                delivery,result = review_page.submit(self.root,self.body(key,'feedback','Use the second layout.'),self.status)
                self.assertEqual(result,'feedback sent')
                assert isinstance(delivery,change_page.MessageDelivery)
                self.assertIn(item.owner,delivery.recipients)
                expected = review_items.ReviewState.WAITING if item.type == review_items.ReviewType.CHANGE else review_items.ReviewState.DONE
                self.assertEqual(next(item.state for item in review_items.read(self.root) if item.key == key),expected)
        restarted = change_page.DeliveryStatus(self.root)
        with patch.object(atomic_file, 'write_bytes_atomic', new=write_delivery):
            change_page.recover_pending(restarted)
        self.assertEqual(sum('Use the second layout.' in message for _,_,message in self.fixture.messages),6,
                         'Each request sends one feedback message to its owner.')
        before = len(self.fixture.messages)
        change_page.recover_pending(change_page.DeliveryStatus(self.root))
        self.assertEqual(len(self.fixture.messages),before)

    def test_question_count_keeps_only_the_question_for_nate(self) -> None:
        owner = self.ready_submission_recipient()
        key = self.question()
        _ = self.file_response(owner.id)
        members = staff.snapshot()
        identities = update_registration.QuestionStaff.for_record(members)
        self.assertIn(key, {item.key for item in review_items.read_open(self.root)})
        self.assertEqual(counts_row.question_counts(owner, user_zone(), identities, None), (1, ''))

    def test_response_to_nate_stays_on_review_without_a_footer_count(self) -> None:
        producer = fixture_member('producer', name='bob')
        key = self.file_response(producer.id)
        members = staff.snapshot()
        identities = update_registration.QuestionStaff.for_record(members)
        item = review_page.build_snapshot(self.root).records[key]
        self.assertIs(item.type, review_items.ReviewType.RESPONSE)
        self.assertIs(item.state, review_items.ReviewState.OPEN)
        self.assertIn('read', item.actions)
        self.assertEqual(counts_row.question_counts(producer, user_zone(), identities, None), (0, ''))
        instance = self.fixture.temporary / ('showrunner-' + producer.id)
        self.assertEqual(counts_row.row(instance, [], identities=identities, require_complete=True), ('', ''))

    def test_followup_on_an_existing_question_counts_for_the_showrunner(self) -> None:
        owner = self.ready_submission_recipient()
        key = self.fixture.file_user_question(asker=self.fixture.unit)
        delivery, result = review_page.submit(self.root, self.body(key, 'question', 'Does the wide layout fit?'), self.status)
        self.assertEqual(result, 'question sent')
        assert isinstance(delivery, change_page.MessageDelivery)
        self.assertEqual(delivery.recipients, (owner.id,))
        pending = review_page.build_snapshot(self.root).records[key]
        self.assertIs(pending.state, review_items.ReviewState.WAITING)
        self.assertEqual(pending.question_answer_due, review_items.StaffAnswerDue(owner.id))
        self.assert_question_footer_counts_for_owner(owner)

    def test_multiline_ask_question_counts_for_its_delivery_recipient(self) -> None:
        owner = self.ready_submission_recipient()
        self.ask_question_from_unit(owner, 'Does the wide layout fit?\nCan we keep both columns?')
        self.assert_question_footer_counts_for_owner(owner)

    def test_ask_question_counts_for_its_delivery_recipient_after_zone_change(self) -> None:
        owner = self.ready_submission_recipient()
        with patch.dict(os.environ, {'USER_ZONE': 'UTC'}):
            self.ask_question_from_unit(owner, 'Does the wide layout fit?')
        with patch.dict(os.environ, {'USER_ZONE': 'Asia/Tokyo'}):
            self.assert_question_footer_counts_for_owner(owner)

    def test_legacy_followup_counts_for_its_delivery_recipient(self) -> None:
        owner = self.ready_submission_recipient()
        unit = self.fixture.unit
        key = self.fixture.file_user_question(asker=unit)
        path, forms, _ = self.fixture.browser('questions')
        browser = change_browser.page_at(self.root, path + '?type=questions')
        fields = self.fixture.browser_fields(forms, key, 'followup', 'Does the wide layout fit?')
        delivery, _ = change_browser.submit(browser, urlencode(fields), self.status)
        assert isinstance(delivery, change_page.MessageDelivery)
        self.assertEqual(delivery.recipients, (unit.id,))

        identities = update_registration.QuestionStaff.read()
        instance = self.fixture.temporary / ('showrunner-' + owner.id)
        unit_counts, _ = counts_row.row(instance, [], identities=identities, source=unit.id, require_complete=True)
        self.assertRegex(unit_counts, r'\b1 question(?:, |$)')
        owner_counts, _ = counts_row.row(instance, [], identities=identities, require_complete=True)
        self.assertNotRegex(owner_counts, r'\b\d+ questions?\b')
        pending = review_page.build_snapshot(self.root).records[key]
        self.assertIs(pending.state, review_items.ReviewState.WAITING)
        self.assertEqual(pending.question_answer_due, review_items.StaffAnswerDue(delivery.recipients[0]))
        assert isinstance(pending.source, review_items.QuestionSource)
        fields = pending.source.record.item
        assert 'followup' in fields
        self.assertEqual(fields['followup'].get('recipient'), delivery.recipients[0])

    def test_old_followup_without_a_recipient_uses_the_legacy_relay(self) -> None:
        _ = self.ready_submission_recipient()
        unit = self.fixture.unit
        key = self.fixture.file_user_question(asker=unit)
        item = review_page.build_snapshot(self.root).records[key]
        assert isinstance(item.source, review_items.QuestionSource)
        record = item.source.record
        record.item['followup'] = update_registration.PendingFollowup(
            text='Does the wide layout fit?', sent='2026-11-12T12:01')
        update_registration.write_question_record(record)

        pending = review_page.build_snapshot(self.root).records[key]
        self.assertEqual(pending.question_answer_due, review_items.StaffAnswerDue(unit.id))

    def test_sent_question_feedback_recovers_when_the_saved_mark_write_fails(self) -> None:
        key = self.file_sent_question()
        words = 'Use the wide layout for the next review.'
        write = atomic_file.write_bytes_atomic

        def write_delivery(path: Path, content: bytes, *, mode: int | None = None) -> None:
            if path.name.startswith(change_page.DELIVERY_PREFIX):
                fields = cast(change_page.StoredDeliverySlots, json.loads(content))
                saved = fields.get('user_answer')
                if saved is not None and saved['saved'] and 'verdict' in fields:
                    raise OSError('fixture delivery save mark failed')
            write(path, content, mode=mode)

        with patch.object(atomic_file, 'write_bytes_atomic', new=write_delivery):
            delivery, result = review_page.submit(self.root, self.body(key, 'feedback', words), self.status)
        self.assertEqual(result, 'feedback sent')
        assert isinstance(delivery, change_page.MessageDelivery)
        self.assertIsInstance(delivery.page, change_page.UserQuestionPage)
        self.assertEqual(self.fixture.messages, [])
        closed = next(item for item in review_items.read(self.root) if item.key == key)
        self.assertEqual(closed.state, review_items.ReviewState.DONE)

        restarted = change_page.DeliveryStatus(self.root)
        change_page.recover_pending(restarted)
        change_page.recover_pending(change_page.DeliveryStatus(self.root))
        self.assertEqual([recipient for recipient, _, message in self.fixture.messages if words in message], ['page-owner'])
        self.assertIsInstance(restarted.slots(delivery.page, delivery.row).verdict, change_page.NoDelivery)
        self.assertFalse(restarted.review_save_receipt(delivery.page, delivery.row).exists())

    def test_recovery_does_not_send_again_when_the_completion_write_fails(self) -> None:
        question = self.file_sent_question()
        record = self.investigation()
        for key in (question, f'investigation/{record.owner}/{record.id}'):
            with self.subTest(key=key):
                status = change_page.DeliveryStatus(self.root)
                write_slots = status.write_slots

                def fail_saved_mark(page: change_page.ReviewPage, row: str, slots: change_page.DeliverySlots) -> None:
                    if isinstance(page, (change_page.UserQuestionPage, change_page.ReviewMessagePage)) and page.saved['saved']:
                        raise OSError('fixture delivery save mark failed')
                    write_slots(page, row, slots)

                words = f'Use the wider layout for {key}.'
                with patch.object(status, 'write_slots', new=fail_saved_mark):
                    delivery, _ = review_page.submit(self.root, self.body(key, 'feedback', words), status)
                assert isinstance(delivery, change_page.MessageDelivery)
                receipt = status.review_save_receipt(delivery.page, delivery.row)
                self.assertTrue(receipt.exists())
                path = status.path(delivery.page, delivery.row)
                restarted = change_page.DeliveryStatus(self.root)
                write = atomic_file.write_bytes_atomic

                def fail_completion(target: Path, content: bytes, *, mode: int | None = None) -> None:
                    if target == path and 'verdict' not in json.loads(content):
                        raise OSError('fixture delivery completion failed')
                    write(target, content, mode=mode)

                self.fixture.messages.clear()
                with patch.object(atomic_file, 'write_bytes_atomic', new=fail_completion):
                    change_page.recover_pending(restarted)
                self.assertIsInstance(restarted.slots(delivery.page, delivery.row).verdict, change_page.DeliveryIntent)
                self.assertTrue(receipt.exists())
                self.assertEqual(sum(words in message for _, _, message in self.fixture.messages), 1)
                change_page.recover_pending(change_page.DeliveryStatus(self.root))
                self.assertEqual(sum(words in message for _, _, message in self.fixture.messages), 1)
                self.assertIsInstance(restarted.slots(delivery.page, delivery.row).verdict, change_page.NoDelivery)
                self.assertFalse(receipt.exists())

    def test_recovery_sends_after_the_dispatch_marker_sync_fails(self) -> None:
        question = self.file_sent_question()
        record = self.investigation()
        for key in (question, f'investigation/{record.owner}/{record.id}'):
            with self.subTest(key=key):
                words = f'Recover the send for {key}.'
                delivery, _ = review_page.submit(self.root, self.body(key, 'feedback', words), self.status)
                assert isinstance(delivery, change_page.MessageDelivery)
                mark = self.status.closeout_path(delivery.page, delivery.row)
                sync = atomic_file.sync_folder
                failed = False

                def fail_sync(folder: Path) -> None:
                    nonlocal failed
                    if folder == mark.parent and mark.exists() and not failed:
                        failed = True
                        raise OSError('fixture dispatch directory sync failed')
                    sync(folder)

                with patch.object(atomic_file, 'sync_folder', new=fail_sync):
                    change_page.recover_pending(change_page.DeliveryStatus(self.root))
                self.assertTrue(failed)
                self.assertFalse(any(words in message for _, _, message in self.fixture.messages))
                change_page.recover_pending(change_page.DeliveryStatus(self.root))
                change_page.recover_pending(change_page.DeliveryStatus(self.root))
                self.assertEqual(sum(words in message for _, _, message in self.fixture.messages), 1)

    @legacy_question_store()
    def test_recovery_alerts_the_showrunner_after_a_failed_send_and_completion_write(self) -> None:
        producer = fixture_member("producer", name="bob")
        _ = staff.move_duty(staff.Duty.UNROUTED_ALERTS, self.fixture.showrunner_id)
        _ = write_config_fixture(conf.path('review_links'), 'unrouted_alert_recipient=unrouted-alerts\n')
        question = self.file_sent_question(producer.id)
        open_record = investigation.write_record(producer.id, "Why did the gate stop?", "Read the gate log.",
                                         waiting_why="The producer checks the gate.")
        with patch.object(the_list, "file_exchanges", side_effect=OSError("The List save failed.")):
            record = investigation.answer(producer.id, open_record.id, "The repair is ready.")
        cases = ((question, 'feedback'), (f'investigation/{record.owner}/{record.id}', 'feedback'),
                 (self.file_response(producer.id), 'question'))
        for key, action in cases:
            with self.subTest(key=key):
                words = f'Keep the feedback for {key}.'
                snapshot = review_page.build_snapshot(self.root)
                body = self.card_body(snapshot, key, action, words)
                delivery, _ = review_page.submit(self.root, body, self.status, snapshot=snapshot)
                assert isinstance(delivery, change_page.MessageDelivery)
                path = self.status.path(delivery.page, delivery.row)
                original_message = change_page.outbound_review_message(delivery).text
                write = atomic_file.write_bytes_atomic
                send = change_page.send_to_staff
                original_sends = 0

                def fail_completion(target: Path, content: bytes, *, mode: int | None = None) -> None:
                    if target == path and 'verdict' not in json.loads(content):
                        raise OSError('fixture delivery completion failed')
                    write(target, content, mode=mode)

                def reject_feedback(recipient: staff.StaffId, sender: str, message: str, *, key: str = "",
                                    **_options: str) -> None:
                    nonlocal original_sends
                    if message == original_message:
                        original_sends += 1
                        raise RuntimeError('fixture recipient offline')
                    _ = send(recipient, sender, message, key=key)

                with patch.object(change_page, 'send_to_staff', new=reject_feedback):
                    with patch.object(atomic_file, 'write_bytes_atomic', new=fail_completion):
                        if action == "question":
                            change_page.deliver(delivery, self.status)
                        else:
                            change_page.recover_pending(change_page.DeliveryStatus(self.root))
                    sends_before_recovery = original_sends
                    self.assertGreater(sends_before_recovery, 0)
                    self.assertEqual(any(words in message for _, _, message in self.fixture.messages), action == "question")
                    if action == "question":
                        self.assertEqual(sends_before_recovery, 1)
                    change_page.recover_pending(change_page.DeliveryStatus(self.root))
                    change_page.recover_pending(change_page.DeliveryStatus(self.root))
                # Each start sends the question again. The team gets one alert.
                self.assertEqual(original_sends, 3 if action == "question" else sends_before_recovery)
                alerts = [(target, message) for target, _, message in self.fixture.messages if words in message]
                self.assertEqual(len(alerts), 1)
                target, message = alerts[0]
                self.assertEqual(target, "page-owner")
                self.assertIn('Last error: fixture recipient offline', message)
                self.assertIsInstance(self.status.slots(delivery.page, delivery.row).verdict,
                                      change_page.DeliveryIntent if action == "question" else change_page.NoDelivery)

    @legacy_question_store()
    def test_recovery_reuses_the_send_key_when_the_result_write_fails(self) -> None:
        sent: dict[str, str] = {}
        for case in ("investigation", "change", "response"):
            with self.subTest(case=case):
                if case == "investigation":
                    record = self.investigation()
                    key = f'investigation/{record.owner}/{record.id}'
                    action = "feedback"
                elif case == "change":
                    key, action = "page-owner/C1", "works"
                else:
                    key, action = self.file_response(self.ready_submission_recipient().id), "question"
                words = "Keep the saved layout."
                snapshot = review_page.build_snapshot(self.root) if case == "response" else None
                body = self.card_body(snapshot, key, action, words) if snapshot else self.body(key, action, words)
                delivery, _ = review_page.submit(self.root, body, self.status, snapshot=snapshot)
                assert isinstance(delivery, change_page.MessageDelivery)
                file = self.status.closeout_path(delivery.page, delivery.row)
                write = atomic_file.write_bytes_atomic
                seen: list[str] = []

                def relay(_address: str, _sender: str, message: str, *, key: str, recipient_key: str,
                          **_options: str) -> None:
                    self.assertTrue(recipient_key)
                    seen.append(key)
                    if key not in sent:
                        sent[key] = message

                def stop(target: Path, content: bytes, *, mode: int | None = None) -> None:
                    if target == file and seen:
                        raise OSError("The server stopped before it saved the send result.")
                    write(target, content, mode=mode)

                with patch.object(change_page, "send_message", new=relay):
                    with patch.object(atomic_file, "write_bytes_atomic", new=stop):
                        if case == "response":
                            change_page.deliver(delivery, self.status)
                        else:
                            change_page.recover_pending(change_page.DeliveryStatus(self.root))
                    if case in ("investigation", "response"):
                        verdict = self.status.slots(delivery.page, delivery.row).verdict
                        assert isinstance(verdict, change_page.DeliveryIntent)
                        self.assertEqual(verdict.attempt, delivery.attempt)
                    if case == "response":
                        current = review_page.build_snapshot(self.root)
                        self.assertEqual(current.records[key].state, review_items.ReviewState.WAITING)
                        with patch.object(reply_tokens, 'path', return_value=self.root / 'absent-reply-token.key'):
                            for source in (current, None):
                                with self.assertRaises(review_items.ReviewRecordChanged):
                                    _ = review_page.submit(self.root, body, self.status, snapshot=source)
                                replayed = self.status.slots(delivery.page, delivery.row).verdict
                                assert isinstance(replayed, change_page.DeliveryIntent)
                                self.assertEqual(replayed.attempt, delivery.attempt)
                    change_page.recover_pending(change_page.DeliveryStatus(self.root))
                send_key = change_page.review_delivery_key(delivery.page.review_list, delivery.row, delivery.attempt)
                self.assertEqual(seen, [send_key] * 2)
                if case == "investigation":
                    self.assertEqual(sum(words in message for message in sent.values()), 1)
                self.assertIsInstance(self.status.slots(delivery.page, delivery.row).verdict, change_page.NoDelivery)
        self.assertEqual(len(sent), 3)

    def test_validating_question_recovers_after_receipt_and_result_write_failures(self) -> None:
        words = 'Keep the saved layout.'
        write = atomic_file.write_bytes_atomic

        def fail_result(target: Path, content: bytes, *, mode: int | None = None) -> None:
            if target == path and self.fixture.messages:
                raise OSError('fixture send result failed')
            write(target, content, mode=mode)

        _ = change_review.append_rows(self.fixture.review_list, pictured_changes([
            change_review.Visible('Retry the Question log', 'Ask the validator.', 'The question arrives.'),
        ]), datetime.now(user_zone()).date(), '', self.fixture.production, record=staff.snapshot())
        cases = (('C1', 'closeout'), ('C2', 'slots'), ('C3', 'receipt and slots'), ('C4', 'question log'))
        write_text = atomic_file.write_text_atomic
        for row, failed_write in cases:
            with self.subTest(write=failed_write):
                self.fixture.messages.clear()
                key = 'page-owner/'+row
                check, _ = review_page.submit(self.root, self.body(key, 'validate'), self.status)
                assert isinstance(check, change_page.MessageDelivery)
                change_page.deliver(check, self.status)
                self.fixture.messages.clear()
                snapshot = review_page.build_snapshot(self.root)
                body = self.card_body(snapshot, key, 'question', words)
                if failed_write == 'question log':
                    with (patch.object(change_review, 'record_review_log', side_effect=OSError('fixture log write failed')),
                          self.assertRaisesRegex(OSError, 'fixture log write failed')):
                        _ = review_page.submit(self.root, body, self.status, snapshot=snapshot)
                    pending = self.status.slots(check.page, row).question
                    assert isinstance(pending, change_page.OpenQuestion)
                    self.assertIsInstance(pending.delivery, change_page.DeliveryIntent)
                    change_page.recover_pending(self.status)
                    change_page.recover_pending(self.status)
                    self.assertEqual(len(self.fixture.messages), 1)
                    self.assertIn(words, self.fixture.messages[0][2])
                    self.assertEqual(self.status.slots(check.page, row).question,
                                     replace(pending, delivery=change_page.NoDelivery()))
                    continue
                delivery, _ = review_page.submit(self.root, body, self.status, snapshot=snapshot)
                assert isinstance(delivery, change_page.MessageDelivery)
                path = (self.status.closeout_path(delivery.page, row) if failed_write == 'closeout'
                        else self.status.path(delivery.page, row))
                pending = self.status.slots(delivery.page, row).question
                assert isinstance(pending, change_page.OpenQuestion)
                assert isinstance(pending.delivery, change_page.DeliveryIntent)
                receipt = self.status.review_save_receipt(delivery.page, row, pending.delivery)

                def fail_receipt(target: Path, content: str, *, new_file_mode: int | None = None) -> None:
                    if failed_write == 'receipt and slots' and target == receipt:
                        raise OSError('fixture acceptance receipt write failed')
                    write_text(target, content, new_file_mode=new_file_mode)

                with (patch.object(atomic_file, 'write_bytes_atomic', new=fail_result),
                      patch.object(atomic_file, 'write_text_atomic', new=fail_receipt)):
                    change_page.deliver(delivery, self.status)
                self.assertEqual(len(self.fixture.messages), 1)
                self.assertEqual(self.status.slots(delivery.page, row).question, pending)
                self.assertEqual(receipt.exists(), failed_write != 'receipt and slots')
                change_page.recover_pending(change_page.DeliveryStatus(self.root))
                change_page.recover_pending(change_page.DeliveryStatus(self.root))
                self.assertEqual(len(self.fixture.messages), 1)
                recovered = self.status.slots(delivery.page, row).question
                self.assertEqual(recovered, replace(pending, delivery=change_page.NoDelivery()))

    def test_later_refuses_an_expired_deadline_before_writing(self) -> None:
        snapshot = review_page.build_snapshot(self.root)
        key = 'page-owner/C1'
        listing = self.fixture.review_list.read_bytes()
        times_before = review_later.times()
        form = self.card_body(snapshot, key, 'later', 'Try this expired time.')
        for value in ('2026-10-31T09:00', '2026-10-31T09:00:00-04:00'):
            with self.subTest(value=value):
                body = form+'&'+urlencode({'later': value})
                with self.assertRaisesRegex(ValueError, r'^Choose a future parking date\.$'):
                    _ = review_page.submit(self.root, body, self.status, snapshot=snapshot)
                self.assertEqual(self.fixture.review_list.read_bytes(), listing)
                self.assertEqual(review_later.times(), times_before)

    @legacy_question_store()
    def test_review_projects_legacy_and_positioned_answers(self) -> None:
        _ = self.enterContext(patch.object(the_list, "file_exchanges", side_effect=OSError("The List save failed.")))
        now = datetime.now(user_zone())
        before = now - timedelta(hours=2)
        read_at = now - timedelta(hours=1)
        after = now - timedelta(minutes=30)
        until = now + timedelta(days=1)
        expected: list[tuple[str, tuple[str, ...], question_path.Queue, bool]] = []
        question = 'Does the layout fit?'
        repeated = 'The layout fits.'
        old_reply = 'The earlier result passed.'
        new_reply = 'The current result passed.'
        for case, positions, log_id, stamps, later, answers, queue, unread in (
            ('first reply unlogged', {}, 'second', (before, after), True, (old_reply, new_reply),
             question_path.Queue.NEEDS_ME, True),
            ('saved position wins', {'1': 1}, 'first', (before, after), True, (repeated, repeated),
             question_path.Queue.NEEDS_ME, True),
            ('read after reply', {}, 'second', (before, before), True, (old_reply, new_reply),
             question_path.Queue.LATER, False),
            ('read at the reply time', {}, '', (before, read_at), False, (old_reply, new_reply),
             question_path.Queue.NEEDS_ME, False),
            ('unnamed log copy', {}, '', (before, after), False, (repeated, repeated),
             question_path.Queue.NEEDS_ME, True),
        ):
            key = self.question(case)
            path = self.question_path(key)
            record, = update_registration.selected_question_records([path], (), None)
            record.item['followups'] = [
                update_registration.FollowupExchange(followup=question, reply=words,
                                                     question_id=identifier, replied_at=stamp.isoformat())
                for identifier, words, stamp in zip(('first', 'second'), answers, stamps, strict=True)
            ]
            if positions:
                record.item['reply_log_positions'] = positions
            read_words = 'Later until ' + until.isoformat() if later else 'Marked read'
            record.item['review_log'] = review_events.encode((
                review_events.ReviewLog(read_at, 'nate', read_words),
                review_events.ReviewLog(stamps[-1], record.asker, 'Answer: ' + answers[-1], log_id),
            ))
            update_registration.write_question_record(record)
            if later:
                review_later.save(key, until)
            shown = (*answers, answers[-1]) if not positions and not log_id else answers
            expected.append((key, shown, queue, unread))

        def legacy_question(title: str, replies: tuple[str, ...], events: tuple[review_events.ReviewLog, ...],
                            positions: dict[str, int]) -> str:
            key = self.question(title)
            record, = update_registration.selected_question_records([self.question_path(key)], (), None)
            record.item['followups'] = [
                update_registration.FollowupExchange(followup=question, reply=reply) for reply in replies]
            if positions:
                record.item['reply_log_positions'] = positions
            record.item['review_log'] = review_events.encode(events)
            update_registration.write_question_record(record)
            review_later.save(key, until)
            return key

        parked = review_events.ReviewLog(read_at, 'nate', 'Later until ' + until.isoformat())
        owner_answer = review_events.ReviewLog(after, 'page-owner', 'Answer: ' + new_reply)
        old_answer = review_events.ReviewLog(before, 'page-owner', 'Answer: ' + old_reply)
        for title, replies, events, positions, shown, queue, unread in (
            ('undated native reply', (new_reply,), (parked,), {}, (new_reply,), question_path.Queue.LATER, False),
            ('unnamed answer after Later', (new_reply,), (parked, owner_answer), {}, (new_reply, new_reply),
             question_path.Queue.NEEDS_ME, True),
            ('log-only Question', (), (parked, old_answer, owner_answer), {}, (new_reply, old_reply),
             question_path.Queue.NEEDS_ME, True),
            ('old reply with a positioned answer', (old_reply, new_reply,), (old_answer, owner_answer, parked),
             {'1': 1}, (old_reply, new_reply, old_reply), question_path.Queue.NEEDS_ME, True),
        ):
            key = legacy_question(title, replies, events, positions)
            expected.append((key, shown, queue, unread))

        orphan = legacy_question('unowned Question', (), (parked, owner_answer), {})
        members = staff.snapshot()
        orphan_owner = next(member for member in members.rows if member.name == 'page-owner')
        without_owner = replace(members, rows=tuple(member for member in members.rows if member.id != orphan_owner.id))
        expected.append((orphan, (new_reply,), question_path.Queue.NEEDS_ME, True))

        extra_changes = [
            change_review.Visible(title, 'Read the log.', 'The result is present.')
            for title in ('Delayed answer log', 'Named answer without a saved time', 'Repeated Change feedback',
                          'Answer before the new handoff', 'Answer before the current question',
                          'Answer while a new question is open', 'Log written after a new handoff')]
        _ = change_review.append_rows(self.fixture.review_list, pictured_changes(extra_changes), now.date(), '',
                                      self.fixture.production, record=staff.snapshot())
        page = self.fixture.page

        class EventClock(datetime):
            @classmethod
            @override
            def now(cls, tz: tzinfo | None = None) -> Self:
                return cls.fromtimestamp(event.time.timestamp(), tz)

        for row, validating, answer_type, saved_time, named, read in (
            ('C1', False, change_page.AnsweredQuestion, after, False, False),
            ('C2', True, change_page.AnsweredQuestion, after, False, False),
            ('C3', False, change_page.AnsweredQuestion, before, False, True),
            ('C4', False, change_page.AnsweredQuestion, before, True, True),
            ('C5', False, change_page.AnsweredQuestion, None, True, False),
            ('C6', False, change_page.CompletedFeedback, after, False, False),
        ):
            key = 'page-owner/' + row
            if validating:
                event = review_events.ReviewLog(read_at, 'nate', 'validate')
                with patch.object(change_review, 'datetime', EventClock):
                    delivery, _ = review_page.submit(self.root, self.body(key, 'validate'), self.status)
                self.deliver_review_message(delivery, self.status)
            previous = new_reply if row == 'C6' else old_reply
            events = [review_events.ReviewLog(before, 'page-owner', 'Answer: ' + previous, 'older')]
            if read:
                events.append(replace(parked, words='Marked read: current') if row == 'C4' else parked)
                review_later.save(key, until)
            elif row in ('C1', 'C6'):
                review_later.save(key, until)
            if named:
                events.append(replace(owner_answer, feedback_request_id=question_path.answer_log_id('current')))
            for event in events:
                with patch.object(change_review, 'datetime', EventClock):
                    change_review.record_review_log(page.review_list, row, event.words, page.production,
                                                    feedback_request_id=event.feedback_request_id)
            with self.status.locked():
                slots = self.status.slots(page, row)
                self.status.write_slots(page, row, replace(slots,
                    question=answer_type('current', question, new_reply)))
            if saved_time is not None:
                path = self.status.path(page, row)
                fields = cast(dict[str, object], json.loads(path.read_text()))
                fields['answered_at'] = saved_time.isoformat()
                if validating:
                    fields['handed_at'] = read_at.isoformat()
                _ = path.write_text(json.dumps(fields))
            shown = (previous, new_reply) if validating else (new_reply, previous)
            expected.append((key, shown, question_path.Queue.LATER if read else question_path.Queue.NEEDS_ME, not read))

        for row, reply_time, current_request, expected_answers in (
            ('C7', before, change_page.NoQuestion(), (old_reply,)),
            ('C8', read_at + timedelta(minutes=15), change_page.AnsweredQuestion('current', question, new_reply),
             (old_reply, new_reply)),
            ('C9', read_at + timedelta(minutes=15), change_page.OpenQuestion('current', question, change_page.NoDelivery()),
             (old_reply,)),
        ):
            key = 'page-owner/' + row
            event = review_events.ReviewLog(read_at, 'nate', 'validate')
            with patch.object(change_review, 'datetime', EventClock):
                delivery, _ = review_page.submit(self.root, self.body(key, 'validate'), self.status)
            self.deliver_review_message(delivery, self.status)
            events = [replace(old_answer, time=reply_time, feedback_request_id='older')]
            if row != 'C7':
                events.append(review_events.ReviewLog(after, 'nate', 'question: ' + question, 'current'))
            for event in events:
                with patch.object(change_review, 'datetime', EventClock):
                    change_review.record_review_log(page.review_list, row, event.words, page.production,
                                                    feedback_request_id=event.feedback_request_id)
            with self.status.locked():
                slots = self.status.slots(page, row)
                self.status.write_slots(page, row, replace(slots, question=current_request))
            path = self.status.path(page, row)
            fields = cast(dict[str, object], json.loads(path.read_text()))
            fields['handed_at'] = read_at.isoformat()
            _ = path.write_text(json.dumps(fields))
            expected.append((key, expected_answers, question_path.Queue.VALIDATING, False))

        key = 'page-owner/C10'
        _ = self.status.ask(page, 'C10', question)
        request = self.status.slots(page, 'C10').question
        assert isinstance(request, change_page.OpenQuestion)
        save_log = change_review.record_review_log

        def write_delayed_log(path: Path, row: str, words: str, production: Path, who: str = 'nate', *,
                              feedback_request_id: str = '',
                              event_time: datetime | Literal['write-time'] = 'write-time',
                              legacy: review_events.ReviewLog | None = None,
                              before: review_events.ReviewLog | None = None) -> None:
            nonlocal event
            if row == 'C10' and words == 'Answer: ' + new_reply:
                event = review_events.ReviewLog(read_at, 'nate', 'validate')
                with (patch.object(change_review, 'datetime', EventClock),
                      patch.object(time, 'time', return_value=read_at.timestamp())):
                    delivery, _ = review_page.submit(self.root, self.body(key, 'validate'), self.status)
                    self.deliver_review_message(delivery, self.status)
                event = replace(owner_answer, time=after)
            with patch.object(change_review, 'datetime', EventClock):
                save_log(path, row, words, production, who, feedback_request_id=feedback_request_id,
                         event_time=event_time, legacy=legacy, before=before)

        event = replace(owner_answer, time=before)
        with (patch.object(change_page, 'datetime', EventClock),
              patch.object(change_review, 'record_review_log', new=write_delayed_log)):
            self.assertTrue(change_page.answer_item(key, new_reply, request.question_id, self.status))
        expected.append((key, (new_reply,), question_path.Queue.VALIDATING, False))

        for kind, legacy in ((investigation.InvestigationKind.INVESTIGATION, False),
                             (investigation.InvestigationKind.INVESTIGATION, True),
                             (investigation.InvestigationKind.BUG, False)):
            report = investigation.write_record(self.fixture.unit.id, 'Why did the gate stop?', 'Read the gate log.',
                                        waiting_why='The owner has the log.', kind=kind)
            key = f'investigation/{report.owner}/{report.id}'
            review_later.save(key, until)
            path = investigation.folder(report.owner) / (report.id + '.md')
            previous_log = next(line for line in path.read_text().splitlines(keepends=True)
                                if line.startswith('review_log: '))
            _ = investigation.answer(report.owner, report.id, new_reply)
            if legacy:
                _ = path.write_text(''.join(previous_log if line.startswith('review_log: ') else line
                                            for line in path.read_text().splitlines(keepends=True)))
            # Main shows both the native answer and the unnamed log answer.
            expected.append((key, (new_reply,) if legacy else (new_reply, new_reply), question_path.Queue.NEEDS_ME, True))

        proposal, efficiency = self.decisions()
        proposal_path = Path(proposal.removeprefix('proposal/'))
        _ = proposal_issue.record_review(proposal_path, 'Answer: ' + new_reply, review_events.KeepMark(), now.date())
        review_later.save(proposal, until)
        expected.append((proposal, (new_reply,), question_path.Queue.NEEDS_ME, True))

        document = self.fixture.production
        _ = document.write_text(document.read_text().replace(
            '# Demo\n', '# Demo\n\n> **Status: PRODUCTION — running.**\n', 1))
        legacy_response = self.file_response(orphan_owner.id)
        cached_response = self.file_response(orphan_owner.id)
        for key, response_case in ((cached_response, 'positioned'),
                                   (self.file_response(orphan_owner.id), 'named exchange'),
                                   (legacy_response, 'legacy with a named log')):
            if response_case != 'positioned':
                record, = update_registration.selected_question_records([self.question_path(key)], (), None)
                del record.item['reply_log_positions']
                del record.item['answered_at']
                assert 'review_log' in record.item and 'followups' in record.item
                events = review_events.decode(record.item['review_log'])
                record.item['review_log'] = review_events.encode(
                    (*events[:-1], replace(events[-1], feedback_request_id=question_path.answer_log_id('current'))))
                if response_case == 'named exchange':
                    record.item['followups'][-1]['question_id'] = 'current'
                update_registration.write_question_record(record)
            if key in (legacy_response, cached_response):
                review_later.save(key, until)
            expected.append((key, ('Use the wide layout.',), question_path.Queue.NEEDS_ME, True))

        ledger = Path(efficiency.removeprefix('efficiency/').rsplit('/', 1)[0])
        _ = ledger.write_text(''.join(f'- 2026-11-01 tests: Check {number} — proposed\n' for number in range(6)))
        stored: dict[str, object] = {}
        for index in range(6):
            key = f'efficiency/{ledger}/{index}'
            later = index % 2 == 1
            events = (
                review_events.ReviewLog(before.replace(tzinfo=None), 'owner', 'Answer: ' + new_reply),
                *((review_events.ReviewLog(read_at.replace(tzinfo=None), 'nate', 'Marked read'),) if later else ()),
            )
            stored[f'E{index+1}'] = {'log': review_events.rows(events)}
            if later:
                review_later.save(key, until)
            expected.append((key, (new_reply,), question_path.Queue.LATER if later else question_path.Queue.NEEDS_ME,
                             not later))
        _ = efficiency_reviews.path(ledger).write_text(json.dumps(stored))

        snapshot = review_page.build_snapshot(self.root)
        late_event, = [entry for entry in snapshot.records['page-owner/C10'].log
                       if entry.feedback_request_id == question_path.answer_log_id(request.question_id)]
        self.assertEqual(late_event.time, before)
        with patch.object(staff, 'snapshot', return_value=without_owner):
            orphan_snapshot = review_page.build_snapshot(self.root)
        self.assertIsInstance(orphan_snapshot.records[orphan].source, review_items.UnownedQuestionSource)
        answers = re.compile('|'.join(re.escape(word) for word in (old_reply, new_reply, repeated, 'Use the wide layout.')))
        entries = {entry['key']: entry for entry in unpack_index(review_page.index_json(snapshot.entries))}
        entries[orphan] = next(entry for entry in unpack_index(review_page.index_json(orphan_snapshot.entries))
                               if entry['key'] == orphan)
        for key, words, queue, unread in expected:
            page_snapshot = orphan_snapshot if key == orphan else snapshot
            item = page_snapshot.records[key]
            with self.subTest(record=item.title, key=key):
                self.assertEqual(tuple(answers.findall(retained_body(page_snapshot, key).decode())), words)
                self.assertIs(item.queue_at(now), queue)
                entry = (review_page.card_entry(item, page_snapshot.members, page_snapshot.names, page_snapshot.zone)
                         if not review_page.listed_in_review(item) else entries[key])
                self.assertEqual(bool(entry.get('unreadAnswer')), unread)

        for key, submission_snapshot in ((orphan, orphan_snapshot), (legacy_response, None), (cached_response, None)):
            record_type = 'Question' if key == orphan else 'Response'
            with self.subTest(record=f'Mark read on an unowned {record_type}', key=key), patch.object(
                    staff, 'snapshot', return_value=without_owner):
                card = retained_body(orphan_snapshot, key).decode()
                self.assertIn('value="read">Mark read</button>', card)
                if record_type == 'Response':
                    parser = test_change_page.SavedAnswerForm()
                    parser.feed(card)
                    body = urlencode(parser.fields)
                else:
                    body = self.card_body(orphan_snapshot, key, 'read')
                if key == cached_response:
                    cache = review_page.ReviewSnapshotCache(self.root, start_worker=False)
                    self.addCleanup(cache.close)
                    saved = cache.save(body, self.status)
                    delivery, answer = saved.delivery, saved.answer
                else:
                    delivery, answer = review_page.submit(self.root, body, self.status, snapshot=submission_snapshot)
                if record_type == 'Response':
                    self.assertIn('<input type="hidden" name="feedback" value="">', card)
                self.assertIsInstance(delivery, change_page.NoMessageDelivery)
                self.assertEqual(answer, 'marked read')
                updated = review_page.build_snapshot(self.root).records[key]
                self.assertIs(updated.queue_at(now), question_path.Queue.LATER)
                self.assertFalse(updated.unread_answer)

        with self.subTest(count='six legacy Efficiency rows'):
            _ = write_config_fixture(conf.path('user_zone'), 'zone=America/New_York\n')
            reads = self.fixture.temporary / 'efficiency-reads'
            with patch.dict(os.environ), conf_reads.record_reads(reads):
                _ = os.environ.pop('USER_ZONE', None)
                self.assertEqual(review_items.efficiency(document, record=snapshot.members), 3)
            self.assertEqual(reads.read_text().splitlines().count('user_zone'), 1)

    def test_an_answer_returns_a_later_investigation_until_mark_read(self) -> None:
        _ = self.enterContext(patch.object(the_list, "file_exchanges", side_effect=OSError("The List save failed.")))
        for legacy_answer in (False, True):
            with self.subTest(legacy_answer=legacy_answer):
                self.check_later_investigation_answer(legacy_answer)

    def test_mark_read_sends_investigation_and_bug_words_to_the_owner(self) -> None:
        owner = self.fixture.unit.id
        for kind in investigation.InvestigationKind:
            for words in (' \n ', 'Keep this.\nCheck the next result.'):
                with self.subTest(kind=kind, words=words):
                    report = investigation.write_record(owner, 'Check the result', 'Which result passed?',
                                                waiting_why='The owner must check the result.', kind=kind)
                    with patch.object(the_list, 'file_exchanges', side_effect=OSError('The List save failed.')):
                        report = investigation.answer(report.owner, report.id, 'The first result passed.')
                    item = review_page.build_snapshot(self.root).records[review_items.investigation_record_key(report)]
                    self.assert_optional_action_words(item, 'read', words)
                    self.assertIs(investigation.load(report.owner, report.id).state, investigation.InvestigationState.READ)

    def test_later_presets_and_date_save_send_words_to_the_owner(self) -> None:
        now = datetime.now(user_zone()).replace(second=0, microsecond=0)
        for delay in (timedelta(hours=1), timedelta(days=2)):
            for words in (' \n ', 'Read both rows.\nCheck the next result.'):
                with self.subTest(delay=delay, words=words):
                    key = self.question('Check the other result?')
                    item = review_page.build_snapshot(self.root).records[key]
                    until = now + delay
                    self.assert_optional_action_words(item, 'later', words, later=until.isoformat())
                    self.assertEqual(review_later.times()[key], until)

    def test_investigation_move_files_and_closes_each_investigation(self) -> None:
        unit = self.fixture.unit.id
        waiting = investigation.write_record(unit, 'Why is the page slow?', 'Time the page.',
                                     waiting_why='The owner must complete the investigation.')
        _ = self.investigation()
        legacy = self.legacy_investigation()
        _ = investigation.mark_read(unit, legacy.id)

        def items() -> dict[str, list_records.ListItem]:
            return {report.evidence_key if isinstance(report := entry.item.report, list_records.ListReport) else entry.item.id:
                    entry.item for entry in the_list.display_list_records(include_closed=True)}

        def move(*arguments: str) -> str:
            output = io.StringIO()
            with redirect_stdout(output):
                self.assertEqual(investigation_items.main(['move', *arguments]), 0)
            return output.getvalue()

        with patch.object(review_link, 'review_root', return_value=self.root):
            before = items()
            self.assertEqual(move(), '2 investigations move: 1 open or not read, 1 read.\n')
            self.assertEqual(items(), before)
            _ = move('--write')
            after = items()
            self.assertEqual(len(after), len(before) + 2)
            moved = after[review_items.investigation_record_key(waiting)]
            # The report kind gives the type; a moved investigation gets no tag (item 941).
            self.assertIsInstance(moved.report, list_records.ListReport)
            assert isinstance(moved.report, list_records.ListReport)
            self.assertEqual((moved.report.kind, moved.tags, moved.state),
                             (list_records.ReportKind.INVESTIGATION, (), list_records.ItemState.NEW))
            self.assertEqual(moved.title, 'Why is the page slow?')
            self.assertIsNot(moved.state, list_records.ItemState.CLOSED)
            self.assertIs(after[review_items.investigation_record_key(legacy)].state, list_records.ItemState.CLOSED)
            self.assertFalse(any(entry['key'].startswith('investigation/')
                                 for entry in review_page.build_snapshot(self.root).entries))
            _ = investigation.answer(unit, waiting.id, 'The page reads every file twice.')
            self.assertIsInstance(items()[review_items.investigation_record_key(waiting)].unread_since, datetime)
            self.assertEqual(move(), '0 investigations move: 0 open or not read, 0 read.\n')

    def test_efficiency_decline_sends_words_to_its_owner(self) -> None:
        _, efficiency = self.decisions()
        ledger = self.fixture.temporary / 'decision-efficiency.md'
        _ = ledger.write_text(ledger.read_text() + '- 2026-11-02 tests: Slower checks — proposed\n')
        items = review_page.build_snapshot(self.root).records
        self.assert_optional_action_words(items[efficiency], 'decline', ' \n ')
        second = next(item for item in items.values() if item.id == 'page-owner/E2')
        self.assert_optional_action_words(second, 'decline', 'Use the other check.')
        self.assertTrue(all(line.endswith(' — declined') for line in ledger.read_text().splitlines()))

    def test_review_action_words_retry_after_a_failed_send(self) -> None:
        _, efficiency = self.decisions()
        record = self.legacy_investigation()
        read = review_items.investigation_record_key(record)
        later = self.question('Check the other result?')
        until = (datetime.now(user_zone()) + timedelta(days=1)).isoformat()
        for key, action in ((efficiency, 'decline'), (read, 'read'), (later, 'later')):
            with self.subTest(action=action):
                cache = review_page.ReviewSnapshotCache(self.root, start_worker=False)
                self.addCleanup(cache.close)
                body = self.card_body(cache.get(), key, action, 'Use the saved words.')
                if action == 'later':
                    body += '&' + urlencode({'later': until})
                first = cache.save(body, self.status)
                assert isinstance(first.delivery, change_page.MessageDelivery)
                with patch.object(change_page, 'send_to_staff', side_effect=OSError('The owner is offline.')):
                    outcome = change_page.deliver_with_outcome(first.delivery, self.status)
                self.assertIsInstance(outcome, change_page.FailedDelivery)
                restarted = change_page.DeliveryStatus(self.status.root)
                with patch.object(change_page, 'send_to_staff') as send:
                    if action == 'later':
                        change_page.recover_review_messages(restarted)
                    else:
                        retry = cache.save(body + '&feedback_retry=1', restarted)
                        self.assertEqual(retry.answer, first.answer)
                        assert isinstance(retry.delivery, change_page.MessageDelivery)
                        self.assertEqual(retry.delivery.attempt, first.delivery.attempt)
                        change_page.deliver(retry.delivery, restarted)
                    replay = cache.save(body + '&feedback_retry=1', restarted)
                    self.assertIsInstance(replay.delivery, change_page.NoMessageDelivery)
                    self.assertEqual(replay.answer, first.answer)
                messages = [call.args[2] for call in send.call_args_list if call.args[0] == first.delivery.recipients[0]]
                self.assertEqual(messages, [first.delivery.message])

    def test_review_retry_ignores_a_later_date_for_read_and_decline(self) -> None:
        _, efficiency = self.decisions()
        record = self.legacy_investigation()
        read = review_items.investigation_record_key(record)
        until = (datetime.now(user_zone()) + timedelta(days=1)).isoformat()
        cache = review_page.ReviewSnapshotCache(self.root, start_worker=False)
        self.addCleanup(cache.close)
        for key, action in ((efficiency, 'decline'), (read, 'read')):
            with self.subTest(action=action):
                body = self.card_body(cache.get(), key, action, 'Use the saved words.') + '&' + urlencode({'later': until})
                first = cache.save(body, self.status)
                assert isinstance(first.delivery, change_page.MessageDelivery)
                with patch.object(change_page, 'send_to_staff', side_effect=OSError('The owner is offline.')):
                    outcome = change_page.deliver_with_outcome(first.delivery, self.status)
                self.assertIsInstance(outcome, change_page.FailedDelivery)
                retry = cache.save(body + '&feedback_retry=1', self.status)
                self.assertEqual(retry.delivery, first.delivery)
                assert isinstance(retry.delivery, change_page.MessageDelivery)
                self.assertEqual(retry.answer, first.answer)
                with patch.object(change_page, 'send_to_staff') as send:
                    change_page.deliver(retry.delivery, self.status)
                send.assert_called_once()

    def test_review_words_retry_without_a_receipt_never_applies_the_action(self) -> None:
        _, efficiency = self.decisions()
        investigation_record = self.investigation(False)
        key = review_items.investigation_record_key(investigation_record)
        question = self.question('Check the pending result?')
        until = (datetime.now(user_zone()) + timedelta(days=1)).isoformat()
        cache = review_page.ReviewSnapshotCache(self.root, start_worker=False)
        self.addCleanup(cache.close)
        for row, action in ((efficiency, 'decline'), (key, 'read'), (question, 'later')):
            with self.subTest(action=action):
                body = self.card_body(cache.get(), row, action, 'Send these saved words.')
                if action == 'later':
                    body += '&' + urlencode({'later': until})
                with self.assertRaisesRegex(ValueError, 'No saved Review words'):
                    _ = cache.save(body + '&feedback_retry=1', self.status)
                self.assertIn(row, cache.get().records)

    def test_legacy_skip_keeps_its_original_notice(self) -> None:
        self.assertEqual(review_page.legacy_url('/console/changes.html', 'type=questions'),
                         '/console/review.html?type=question')
        for words in (' \n ', 'Keep the results.\nCheck the second row.'):
            with self.subTest(words=words):
                key = self.question('Choose the layout for Skip?')
                path, forms, _ = self.fixture.browser('questions')
                fields = self.fixture.browser_fields(forms, key, 'skip', words)
                browser = change_browser.page_at(self.root, path + '?type=questions')
                delivery, _ = change_browser.submit(browser, urlencode(fields), self.status)
                assert isinstance(delivery, change_page.MessageDelivery)
                self.assertEqual(delivery.recipients, (self.fixture.unit.id,))
                message = ('From the user (via the review page), skipped for now; it stays open at the end of the list: '
                           + 'Choose the layout for Skip?\nFor: ' + self.fixture.unit.name)
                with patch.object(change_page, 'send_to_staff') as send:
                    assert isinstance(delivery, (change_page.MessageDelivery, change_page.NoMessageDelivery))
                    change_page.deliver(delivery, self.status)
                send.assert_called_once()
                self.assertEqual(send.call_args.args[2], message)

    def test_later_deadlines_during_the_first_dst_hour(self) -> None:
        zone = ZoneInfo('America/Los_Angeles')
        now = datetime(2026, 11, 1, 1, 15, tzinfo=zone)
        first = now.replace(minute=45)
        second = now.replace(minute=30, fold=1)
        self.check_later_deadlines(now, ((first, True), (second, True), (second.replace(minute=0), True)), first)

    def test_later_deadlines_during_the_second_dst_hour(self) -> None:
        zone = ZoneInfo('America/Los_Angeles')
        now = datetime(2026, 11, 1, 1, 15, tzinfo=zone, fold=1)
        first = now.replace(minute=45, fold=0)
        self.check_later_deadlines(now, ((first, False), (now, False)), None)

    def test_later_preserves_both_instants_of_a_repeated_wall_time(self) -> None:
        key = self.question()
        zone = ZoneInfo('America/Los_Angeles')
        before_repeat = datetime(2026, 11, 1, 8, 30, tzinfo=ZoneInfo('UTC'))
        clock = Mock(wraps=datetime, now=Mock(return_value=before_repeat))
        with (patch.dict(os.environ, {'USER_ZONE': zone.key}),
              patch.object(review_actions, 'datetime', clock)):
            for hour, offset in ((8, '-07:00'), (9, '-08:00')):
                with self.subTest(hour=hour):
                    item = review_page.build_snapshot(self.root).records[key]
                    selected = datetime(2026, 11, 1, hour, 45, tzinfo=ZoneInfo('UTC'))
                    _ = review_actions.later(item, selected.isoformat(), '')
                    saved = review_later.times()[key]
                    self.assertEqual(saved.isoformat(), '2026-11-01T01:45:00' + offset)
                    self.assertEqual(saved.timestamp(), selected.timestamp())

    def test_later_hides_each_type_from_the_shared_queue_and_then_returns(self) -> None:
        _ = change_review.append_rows(self.fixture.review_list,
            pictured_changes([change_review.Visible('Unrouted change', 'Read the log.', 'The result is present.')]),
            datetime.now(user_zone()).date(), '', self.fixture.production,
            producers=[staff.StaffId('missing-producer')], record=staff.snapshot())
        decisions = self.decisions()
        question = self.question()
        ready = self.legacy_investigation()
        keys = (question,'page-owner/C1',f'investigation/{ready.owner}/{ready.id}',*decisions)
        until = datetime.now(user_zone()).replace(second=0,microsecond=0)+timedelta(days=1)
        for key in keys:
            with self.subTest(key=key):
                item = next(item for item in review_items.read(self.root) if item.key == key)
                if key == 'page-owner/C1':
                    delivery, _ = review_page.submit(self.root, self.body(key, 'question', 'Did the check pass?'), self.status)
                    assert isinstance(delivery, change_page.MessageDelivery)
                    assert isinstance(delivery, (change_page.MessageDelivery, change_page.NoMessageDelivery))
                    change_page.deliver(delivery, self.status)
                    request = self.status.slots(delivery.page, delivery.row).question
                    assert isinstance(request, change_page.OpenQuestion)
                    with patch.object(the_list, 'file_exchanges', side_effect=OSError('The List save failed.')):
                        self.assertTrue(change_page.answer_item(key, 'The check passed.', request.question_id, self.status))
                    item = review_page.build_snapshot(self.root).records[key]
                    self.assertTrue(item.unread_answer)
                body = self.body(key,'later','Read this tomorrow.')+'&'+urlencode({'later':until.isoformat()})
                if key == question:
                    with (patch.object(review_later, 'write_text_atomic', side_effect=OSError('fixture deadline write failed')),
                          self.assertRaisesRegex(OSError, 'fixture deadline write failed')):
                        _ = review_page.submit(self.root, body, self.status)
                    current = next(current for current in review_items.read(self.root) if current.key == key)
                    self.assertEqual(current.log, item.log)
                    self.assertNotIn(key, review_later.times())
                _,result = review_page.submit(self.root,body,self.status)
                self.assertIn('later until',result)
                hidden = next(item for item in review_items.read(self.root) if item.key == key)
                self.assertEqual(hidden.state,item.state)
                self.assertFalse(hidden.for_you(datetime.now(user_zone())))
                self.assertTrue(hidden.for_you(until+timedelta(seconds=1)))
                self.assertTrue(any('Read this tomorrow.' in entry.words for entry in hidden.log))
                _,entries = review_items.next_queue(item.type,self.fixture.production,False,staff.snapshot())
                self.assertNotIn(item.queue_key,[entry.key for entry in entries])
                self.assertEqual(review_later.times()[key],until)
        for action, prior_logged_answer in (('read', False), ('later', False), ('read', True), ('later', True)):
            with self.subTest(legacy_question_reply=True, action=action, prior_logged_answer=prior_logged_answer):
                key = self.question(f'Review the legacy reply with {action}?')
                path = self.question_path(key)
                if prior_logged_answer:
                    record, = update_registration.selected_question_records([path], (), None)
                    asked = 'Does the latest layout fit?'
                    replied = 'The full layout fits.'
                    earlier = datetime.now(user_zone()).replace(tzinfo=None) - timedelta(minutes=1)
                    record.item['followups'] = [update_registration.FollowupExchange(
                        followup=asked, reply=replied, question_id='legacy-layout')]
                    record.item['reply_log_positions'] = {'0': 1}
                    record.item['review_log'] = review_events.encode((
                        review_events.ReviewLog(earlier, 'nate', 'question: ' + asked, 'legacy-layout'),
                        review_events.ReviewLog(earlier, record.asker, 'Answer: ' + replied),
                    ))
                    update_registration.write_question_record(record)
                item = review_page.build_snapshot(self.root).records[key]
                _ = review_actions.later(item, until.isoformat(), '')
                record, = update_registration.selected_question_records([path], (), None)
                record.item['answered_at'] = datetime.now(user_zone()).isoformat()
                record.item.setdefault('followups', []).append(update_registration.FollowupExchange(
                    followup='Does the latest layout fit?', reply='The full layout fits.'))
                update_registration.write_question_record(record)
                answered = review_page.build_snapshot(self.root)
                self.assertIn(key, {item.key for item in review_items.read_open(self.root)})
                self.assertTrue(next(entry for entry in answered.entries if entry['key'] == key).get('unreadAnswer'))
                self.assertIn(b'The full layout fits.', answered.body(key))
                words = [event.words for event in answered.records[key].log]
                self.assertEqual(words.count('The full layout fits.'), 1)
                self.assertEqual(words.count('Does the latest layout fit?'), 1)
                body = self.card_body(answered, key, action, 'Keep this note.' if action == 'later' else '')
                if action == 'later':
                    body += '&'+urlencode({'later': (until+timedelta(days=1)).isoformat()})
                _ = review_page.submit(self.root, body, self.status, snapshot=answered)
                current = review_page.build_snapshot(self.root).records[key]
                self.assertFalse(current.unread_answer)
                self.assertTrue(current.hidden_until(datetime.now(user_zone())))
                record, = update_registration.selected_question_records([path], (), None)
                record.item['answered_at'] = datetime.now(user_zone()).isoformat()
                record.item.setdefault('followups', []).append(update_registration.FollowupExchange(
                    followup='Did the test keep the control visible?', reply='The control remains visible.'))
                update_registration.write_question_record(record)
                current = review_page.build_snapshot(self.root).records[key]
                self.assertTrue(current.unread_answer)
                if prior_logged_answer:
                    record, = update_registration.selected_question_records([path], (), None)
                    record.item['followup'] = update_registration.PendingFollowup(
                        text='Does the new layout fit?', sent=datetime.now(user_zone()).strftime('%Y-%m-%dT%H:%M'))
                    update_registration.record_followup_reply(record.item, 'The full layout fits.', record.asker)
                    update_registration.write_question_record(record)
                    current = review_page.build_snapshot(self.root).records[key]
                    self.assertTrue(current.unread_answer)
                    words = [event.words for event in current.log]
                    self.assertEqual(words.count('Answer: The full layout fits.'), 2)
                    self.assertEqual(words.count('The full layout fits.'), 1)

        class AfterLater(datetime):
            @classmethod
            @override
            def now(cls, tz: tzinfo | None = None) -> Self:
                return cls.fromtimestamp((until+timedelta(seconds=1)).timestamp(),tz)
        with patch.object(review_items,'datetime',AfterLater):
            for key in keys:
                item = next(item for item in review_items.read(self.root) if item.key == key)
                _,entries = review_items.next_queue(item.type,self.fixture.production,False,staff.snapshot())
                self.assertIn(item.queue_key,[entry.key for entry in entries])

        with self.subTest(finding='F026', case='unavailable production'):
            key = 'page-owner/C2'
            item = next(item for item in review_items.read(self.root) if item.key == key)
            assert isinstance(item.source, review_items.ChangeSource)
            assignment = replace(item.source.assignment, production=change_routing.UnavailableProduction(self.fixture.review_list))
            unavailable = replace(item, source=replace(item.source, assignment=assignment))
            before = review_later.path().read_bytes()
            body = self.body(key, 'later', 'Keep these words.')+'&'+urlencode({'later':until.isoformat()})
            with patch.object(review_items, 'read', return_value=[unavailable]), \
                    patch.object(change_review, 'record_review_log') as log:
                with self.assertRaisesRegex(question_record.AnswerRefused, '^the production document is not available$'):
                    _ = review_page.submit(self.root, body, self.status)
                log.assert_not_called()
            self.assertNotIn(key, review_later.times())
            self.assertEqual(review_later.path().read_bytes(), before)

        with self.subTest(finding='F026', case='log write failure'):
            key = 'page-owner/C3'
            item = next(item for item in review_items.read(self.root) if item.key == key)
            assert isinstance(item.source, review_items.ChangeSource)
            self.assertIsInstance(item.source.assignment.production, Path)
            before = review_later.path().read_bytes()
            listing = self.fixture.review_list.read_bytes()
            body = self.body(key, 'later', 'Keep these words after the failure.')+'&'+urlencode({'later':until.isoformat()})
            with patch.object(change_review, 'record_review_log', side_effect=OSError('fixture log write failed')) as log:
                with self.assertRaisesRegex(OSError, 'fixture log write failed'):
                    _ = review_page.submit(self.root, body, self.status)
                log.assert_called_once()
            self.assertEqual(review_later.path().read_bytes(), before)
            self.assertNotIn(key, review_later.times())
            self.assertEqual(self.fixture.review_list.read_bytes(), listing)
            visible = next(item for item in review_items.read(self.root) if item.key == key)
            self.assertTrue(visible.for_you(datetime.now(user_zone())))

        with self.subTest(finding='F026', case='unrouted owner with valid production'):
            key = 'page-owner/C4'
            item = next(item for item in review_items.read(self.root) if item.key == key)
            assert isinstance(item.source, review_items.ChangeSource)
            self.assertIsInstance(item.source.assignment.owner, change_routing.UnroutedChange)
            self.assertEqual(item.source.assignment.production, self.fixture.production)
            body = self.body(key, 'later', 'Read the unrouted change tomorrow.')+'&'+urlencode({'later':until.isoformat()})
            _, result = review_page.submit(self.root, body, self.status)
            self.assertIn('later until', result)
            saved = next(item for item in review_items.read(self.root) if item.key == key)
            self.assertTrue(any(entry.words == 'Later until '+until.isoformat()+': Read the unrouted change tomorrow.'
                                for entry in saved.log))
            self.assertEqual(review_later.times()[key], until)

        with self.subTest(value='delivered'):
            key = 'page-owner/C2'
            before = review_later.path().read_bytes()
            body = self.body(key, 'later')+'&'+urlencode({'later':'delivered'})
            with self.assertRaisesRegex(question_record.AnswerRefused, r'^Review Later requires a time\.$'):
                _ = review_page.submit(self.root, body, self.status)
            self.assertEqual(review_later.path().read_bytes(), before)

    def test_decision_cards_list_current_assignees_in_role_colors(self) -> None:
        proposal, efficiency = self.decisions()
        runner = fixture_member('showrunner', name='air', doc=staff.DocUnfilled())
        worker = fixture_member('worker', name='worker', parent=self.fixture.unit.id)
        wrapped = fixture_member('showrunner', name='wrapped',
                                 doc=staff.WrappedDoc(local_machine(), self.fixture.temporary / 'wrapped.md'))
        snapshot = review_page.build_snapshot(self.root)
        expected = [
            (runner.id, f' data-send-receiver="{runner.name}" style="color:#a379fd"', runner.name),
            (self.fixture.unit.id, f' data-send-receiver="{self.fixture.unit.name}" style="color:#ffaf02"',
             self.fixture.unit.name),
            (self.fixture.showrunner_id, ' data-send-receiver="page-owner" style="color:#a379fd"', 'page-owner'),
        ]
        for key in (proposal, efficiency):
            with self.subTest(key=key):
                body = retained_body(snapshot, key).decode()
                self.assertIn('>Approve</button><label class="action-select">Assign', body)
                self.assertEqual(body.count('name="assignee"'), 1)
                options = body.partition('<select name="assignee">')[2].partition('</select>')[0]
                self.assertEqual(re.findall(r'<option value="([^"]*)"([^>]*)>([^<]+)</option>', options),
                                 [('', ' style="color:#a379fd"', 'page-owner decides'), *expected])
                for member in (worker, wrapped):
                    self.assertNotIn(member.id, options)

    def test_response_action_heading_colors_the_producer_name(self) -> None:
        doc = self.fixture.temporary / 'producer.md'
        _ = doc.write_text('# Producer\n')
        producer = fixture_member('producer', name='fixture-producer', doc=staff.LiveDoc(local_machine(), doc))
        cache = review_page.ReviewSnapshotCache(self.root, start_worker=False)
        self.addCleanup(cache.close)
        created = cache.create_submission(self.submission_request(new_item_dialog.SubmissionKind.QUESTION, producer.id))
        with patch.object(the_list, 'file_exchanges', side_effect=OSError('The List save failed.')):
            self.assertTrue(review_submissions.answer(created.saved.key, 'The test passed.', created.saved.reply_token))
        snapshot = review_page.build_snapshot(self.root)
        self.assertIn(created.key, {row['key'] for row in snapshot.entries})
        card = snapshot.body(created.key).decode()
        self.assertRegex(card, r'Sends to <span[^>]*data-color-text="role.producer"'
                         + r' style="color:#90fe42">fixture-producer</span>')

    def test_explicit_approval_delivers_and_records_the_assignee(self) -> None:
        proposal, efficiency = self.decisions()
        path = Path(proposal.removeprefix('proposal/'))
        second_path = path.with_name('P2.md')
        _ = second_path.write_text(path.read_text().replace('P1', 'P2'))
        second_proposal = 'proposal/'+str(second_path)
        runner = fixture_member('showrunner', name='destination')
        unit = fixture_member('unit', name='implementation', parent=runner.id)
        for key, assignee in ((proposal, unit), (second_proposal, runner), (efficiency, runner)):
            with self.subTest(key=key):
                snapshot = review_page.build_snapshot(self.root)
                request = self.card_body(snapshot, key, 'approve')+'&'+urlencode({'assignee': assignee.id})
                with patch.object(proposal_issue, 'write_issue', wraps=proposal_issue.write_issue) as write:
                    delivery, answer = review_page.submit(self.root, request, self.status, snapshot=snapshot)
                expected = 'approved, assigned to '+assignee.name
                self.assertEqual(answer, expected)
                assert isinstance(delivery, change_page.MessageDelivery)
                self.assertEqual(delivery.recipients, (assignee.id,))
                saved = next(item for item in review_items.read(self.root) if item.key == key)
                self.assertEqual(saved.state, review_items.ReviewState.DONE)
                self.assertEqual(saved.log[-1].words, expected)
                if key == proposal:
                    write.assert_called_once()
                    assert isinstance(saved.source, review_items.ProposalSource)
                    issue = saved.source.record
                    self.assertEqual(issue.value('unit'), unit.id)
                    self.assertEqual(issue.value('approved_in'), runner.id)
                    self.assertEqual(issue.value('approved_by'), 'user')
                    self.assertEqual([entry.words for entry in proposal_issue.review_log(issue)], [expected])
                    self.assertIn('The user approved the proposal and assigned it to you.', delivery.message)
                    self.assertIn('The approval is recorded.', delivery.message)
                    self.assertNotIn('proposal_issue.py approve', delivery.message)
                else:
                    self.assertIn('The user assigned this item to you.', delivery.message)
                    if key == second_proposal:
                        assert isinstance(saved.source, review_items.ProposalSource)
                        self.assertEqual(saved.source.record.value('unit'), '')
                        self.assertIn('proposal_issue.py approve', delivery.message)
                        self.assertIn(' --by user --unit <staff id>', delivery.message)
                    else:
                        self.assertIn('candidates.py outcome E1 accepted', delivery.message)
                self.fixture.messages.clear()
                change_page.deliver(delivery, self.status)
                self.assertEqual([target for target, _, _ in self.fixture.messages], [assignee.name])

    @unittest.skipUnless(shutil.which('firefox'), 'Firefox is required for browser checks')
    def test_browser_approve_sends_the_assignment_after_refresh(self) -> None:
        proposal, _ = self.decisions()
        source = old_review_markup(self.root)
        setup = r"""<script>
window.refreshMarkup=MARKUP;
window.posts=[];
const nativeFetch=fetch;
window.fetch=async(url,options={})=>{
 if(options.method!=='POST') return {ok:true,text:async()=>window.refreshMarkup};
 if(url==='/results') return nativeFetch(url,options);
 if(String(url).endsWith('/undo')) return Response.json({});
 window.posts.push(new URLSearchParams(options.body));
 return Response.json({hold:'a'.repeat(24),seconds:30},{status:202,headers:{'X-Send-Hold':'held'}});
};
</script>""".replace('MARKUP', json.dumps(source).replace('</', '<\\/'))
        page = source.replace('<script>', setup+'<script>', 1)
        probe = r"""<script>
(async()=>{
 const failures=[];
 const check=(ok,message)=>{if(!ok) failures.push(message);};
 const row=()=>[...document.querySelectorAll('[data-list-item]')].find(node=>node.dataset.key===KEY);
 let revision=0;
 window.transformFixtureBody=(text,key)=>{
  if(key!==KEY) return text;
  const panel=document.createElement('template');
  panel.innerHTML=text;
  panel.content.querySelector('[name="revision"]').value='fixture-'+revision;
  if(revision===2 && __REMOVE_OPTION__){
   const option=[...panel.content.querySelectorAll('[name="assignee"] option')]
    .find(option=>option.value===ASSIGNEE);
   option.remove();
  }
  return panel.innerHTML;
 };
 try{
  row().querySelector('.list-toggle').click();
  const original=await readyReviewCard(row());
  const assignee=original.elements.assignee;
  check(assignee.value==='' && assignee.selectedOptions[0].textContent==='page-owner decides',
        'Assign starts with the card owner.');
  assignee.value=ASSIGNEE;
  assignee.dispatchEvent(new Event('change',{bubbles:true}));
  const refresh=async()=>{
   revision++;
   dispatchEvent(new MessageEvent('message',{source:parent,origin:location.origin,data:'console-shown'}));
   const end=performance.now()+8000;
   while(recordDetails(row())?.querySelector('[name="revision"]')?.value!=='fixture-'+revision){
    if(performance.now()>end) throw new Error('The refreshed form did not load the assignment.');
    await nextFrame();
   }
   return readyReviewCard(row());
  };
  const form=await refresh();
  check(form!==original && form.elements.assignee.value===ASSIGNEE,'Refresh keeps the assignment.');
  const name=form.elements.assignee.selectedOptions[0].textContent;
  const refreshed=await refresh();
  const unavailable=refreshed.elements.assignee.selectedOptions[0];
  check(refreshed!==form && unavailable.value===ASSIGNEE &&
        unavailable.textContent===(__REMOVE_OPTION__ ? name+' — not available' : name),
        'Refresh keeps the assignee selected.');
  const approve=refreshed.querySelector('[value="approve"]');
  refreshed.requestSubmit(approve);
  check(window.posts.length===1 && window.posts[0].get('outcome')==='approve' &&
        window.posts[0].get('assignee')===ASSIGNEE,'Approve sends the selected assignee ID.');
  const until=performance.now()+8000,host=window.top.document;
  while(!host.querySelector('[data-send-undo]')){
   if(performance.now()>until) throw new Error('The Approve toast did not show.');
   await nextFrame();
  }
  const toast=host.querySelector('[data-send-undo]');
  const expected=__REMOVE_OPTION__ ? 'Sending.' : 'Sent to '+name+'.';
  check(toast.querySelector('span').textContent===expected,'The toast uses the current selected assignee.');
  if(!__REMOVE_OPTION__){
   const receiver=approve.getAttribute('aria-label')?.replace(/^Approve, /,'');
   check(toast.querySelector('span').textContent==='Sent to '+receiver+'.',
         'The Approve button and toast name the same receiver.');
  }
  toast.querySelector('button').click();
 }catch(error){failures.push(String(error));}
 await fetch('/results',{method:'POST',body:JSON.stringify(failures)});
})();
</script>""".replace('KEY', json.dumps(proposal)).replace('ASSIGNEE', json.dumps(self.fixture.unit.id))
        for removed in (False, True):
            with self.subTest(removed=removed):
                self.assertEqual(self.firefox_probe_results((page+probe.replace('__REMOVE_OPTION__', json.dumps(removed))).encode()), [[]])

    def test_approve_and_decline_close_proposals_and_efficiencies(self) -> None:
        _ = write_config_fixture(conf.path('nightly_review'), 'state_folder=nightly-review\ntitle_characters=90\n')
        proposal, efficiency = self.decisions()
        folder = self.fixture.temporary / 'decision-proposals'
        ledger = self.fixture.temporary / 'decision-efficiency.md'
        _ = (folder / 'P2.md').write_text((folder / 'P1.md').read_text().replace('P1', 'P2'))
        _ = ledger.write_text(ledger.read_text()+'- 2026-11-02 tests: Slower checks — proposed\n')
        items = {item.id:item for item in review_items.read(self.root)}
        self.assertEqual(items['page-owner/P1'].key, proposal)
        self.assertEqual(items['page-owner/E1'].key, efficiency)
        body = retained_body(review_page.build_snapshot(self.root), proposal).decode()
        self.assertIn('Run fewer checks.', body, 'The open card loads the issue text.')
        self.assertNotIn('proposal_id', body, 'The issue front matter stays off the card.')
        efficiency_body = retained_body(review_page.build_snapshot(self.root), efficiency).decode()
        self.assertIn('<button data-send-receiver="" name="outcome" value="decline">Decline</button>', efficiency_body)
        report = self.legacy_investigation()
        report_body = retained_body(review_page.build_snapshot(self.root), review_items.investigation_record_key(report)).decode()
        self.assertIn('<button data-send-receiver="" name="outcome" value="read"', report_body)
        commands = {proposal:'proposal_issue.py approve', efficiency:"candidates.py outcome E1 accepted --applied '<repo> <sha>'"}
        for key, command in commands.items():
            with self.subTest(key=key, action='approve'):
                request = self.body(key, 'approve', 'Use it.')+'&assignee='
                delivery, result = review_page.submit(self.root, request, self.status)
                self.assertEqual(result, 'approved, sent to page-owner')
                assert isinstance(delivery, change_page.MessageDelivery)
                self.assertIn('Use it.', delivery.message)
                self.assertIn(command, delivery.message)
                self.fixture.messages.clear()
                change_page.deliver(delivery, self.status)
                self.assertEqual([target for target, _, _ in self.fixture.messages], ['page-owner'])
                approved = next(item for item in review_items.read(self.root) if item.key == key)
                self.assertEqual(approved.state, review_items.ReviewState.DONE, 'Approve makes the item Done at once.')
                self.assertEqual(approved.log[-1].words, 'Approve: Use it.')
                with self.assertRaisesRegex(question_record.AnswerRefused, 'choose an action'):
                    _ = review_page.submit(self.root, self.body(key, 'decline'), self.status)
        with self.subTest(action='decline', kind='proposal'):
            delivery, result = review_page.submit(self.root, self.body(items['page-owner/P2'].key, 'decline', 'Not now.'),
                                                  self.status)
            self.assertEqual(result, 'declined')
            assert isinstance(delivery, change_page.MessageDelivery)
            self.assertIn('/close_issue', delivery.message)
            self.assertIn('style_answer: "declined"', (folder / 'P2.md').read_text())
            declined = next(item for item in review_items.read(self.root) if item.id == 'page-owner/P2')
            self.assertEqual(declined.state, review_items.ReviewState.DONE)
        with self.subTest(action='decline', kind='efficiency'):
            delivery, result = review_page.submit(self.root, self.body(items['page-owner/E2'].key, 'decline', 'Too slow.'),
                                                  self.status)
            self.assertEqual(result, 'declined')
            assert isinstance(delivery, change_page.MessageDelivery)
            self.assertTrue(delivery.message.endswith("\n\nNate's words:\nToo slow."))
            self.assertRegex(ledger.read_text().splitlines()[1], ' — declined', 'Decline writes the ledger outcome at once.')
            declined = next(item for item in review_items.read(self.root) if item.id == 'page-owner/E2')
            self.assertEqual(declined.state, review_items.ReviewState.DONE)
            stored = efficiency_reviews.path(ledger).read_text()
            self.assertEqual(set(efficiency_reviews.read(ledger)), {'E1', 'E2'}, 'The review file is keyed by the E<n> id.')
            self.assertNotIn('Slower checks', stored, 'The review file never copies the ledger line.')

        with self.subTest(action='decline', kind='efficiency', summary='settings unavailable'):
            nightly_ledger = ledger.with_name('ledger.md')
            _ = nightly_ledger.write_text('- 2026-11-03 tests: Slow checks — proposed\n'
                                          +'- 2026-11-04 tests: Faster checks — proposed\n')
            doc = self.fixture.production
            _ = doc.write_text(doc.read_text().replace(str(ledger), str(nightly_ledger)))
            item = next(item for item in review_items.read(self.root) if item.id == 'page-owner/E1')
            with (patch.object(candidates, 'state_root', return_value=nightly_ledger.parent),
                  patch.object(candidates, 'table', side_effect=conf.Unusable('fixture title_characters unavailable')) as summary):
                delivery, result = review_page.submit(self.root, self.body(item.key, 'decline', 'Too slow.'), self.status)
            summary.assert_called_once()
            self.assertEqual(result, 'declined')
            assert isinstance(delivery, change_page.MessageDelivery)
            self.assertTrue(delivery.message.endswith("\n\nNate's words:\nToo slow."))
            self.assertTrue(nightly_ledger.read_text().splitlines()[0].endswith(' — declined'))
            declined = next(record for record in review_items.read(self.root) if record.key == item.key)
            self.assertEqual(declined.state, review_items.ReviewState.DONE)
            self.assertEqual(declined.log[-1].words, 'Decline: Too slow.')

    def test_question_answer_words_remain_after_the_answer_archive_expires(self) -> None:
        key = self.question()
        delivery,_ = review_page.submit(self.root,self.body(key,'answer','Keep these exact answer words.'),self.status)
        self.deliver_review_message(delivery,self.status)
        future = datetime.now(user_zone())+timedelta(days=3)
        _ = update_registration.answered_items(self.fixture.temporary/'outstanding.json',future)
        item = next(item for item in review_items.read(self.root) if item.key == key)
        self.assertEqual(item.state,review_items.ReviewState.DONE)
        self.assertIn('Keep these exact answer words.',item.log[-1].words)

    def test_legacy_links_keep_filters(self) -> None:
        self.assertEqual(review_page.legacy_url('/console/changes.html', 'type=questions&owner=page-owner&show=Waiting&q=layout&sort=Age&dir=desc'),
            '/console/review.html?type=question&owner=page-owner&show=Waiting&q=layout&sort=Age&dir=desc')

    @unittest.skipUnless(shutil.which('firefox'), 'Firefox is required for browser checks')
    def test_legacy_investigations_bookmark_shows_bugs(self) -> None:
        _ = self.investigation(False)
        _ = investigation.write_record(self.fixture.unit.id, 'Check the build', 'Which step stopped?',
                               waiting_why='The owner checks the build.', kind=investigation.InvestigationKind.BUG)
        redirect = review_page.legacy_url('/console/investigations.html', 'show=all')
        page = browser_markup(self.root, show='all')
        setup = '<script>history.replaceState(null,"",'+json.dumps(redirect)+');</script>'
        probe = r"""<script>(async()=>{
 const failures=[];
 const mounted=()=>[...document.querySelectorAll('[data-list-item]:not([hidden])')].map(row=>row.dataset.type).sort().join(',');
 const combined=document.querySelector('[data-filter-row="type"] [data-filter-value="investigations"]');
 if(mounted()!=='bug') failures.push('The bookmark must show Bugs.');
 if(combined?.hidden || combined?.getAttribute('aria-pressed')!=='true')
  failures.push('Select the combined filter on the legacy bookmark.');
 if(document.querySelector('[data-filter-row="type"] [data-filter-value="investigation"]'))
  failures.push('The Investigation filter is still present.');
 await fetch('/results',{method:'POST',body:JSON.stringify(failures)});
})();</script>"""
        markup = page.replace('<head>', '<head>'+setup, 1).replace('</body>', probe+'</body>', 1)
        self.assertEqual(self.firefox_probe_results(markup.encode()), [[]])

    @unittest.skipUnless(shutil.which('firefox'), 'Firefox is required for browser checks')
    def test_legacy_bug_filter_link_selects_all_and_keeps_id_search(self) -> None:
        _ = self.investigation(False)
        _ = investigation.write_record(self.fixture.unit.id, 'Check the build', 'Which step stopped?',
                               waiting_why='The owner checks the build.', kind=investigation.InvestigationKind.BUG)
        page = browser_markup(self.root, show='all')
        probe = r"""<script>(async()=>{
 const failures=[];
 const type=document.querySelector('[data-filter-row="type"]');
 if(type.querySelector('[data-filter-value="bug"]')) failures.push('Review has no Bugs chip.');
 if(type.querySelector('[aria-pressed="true"]')?.dataset.filterValue!=='all')
  failures.push('The Bug link selects All types.');
 const visible=()=>[...document.querySelectorAll('[data-list-item]:not([hidden])')];
 const bug=visible().find(row=>row.dataset.type==='bug');
 if(!bug?.querySelector('.review-icon.bug')) failures.push('The legacy Bug row has its icon.');
 if(visible().some(row=>row.dataset.type==='investigation')) failures.push('All includes Investigations.');
 if(bug){
  const search=document.querySelector('#list-search');
  search.value=bug.dataset.number;
  search.dispatchEvent(new Event('input',{bubbles:true}));
  await nextFrame();
  if(visible().length!==1 || visible()[0].dataset.key!==bug.dataset.key)
   failures.push('An ID search finds the legacy Bug row.');
 }
 await fetch('/results',{method:'POST',body:JSON.stringify(failures)});
})();</script>"""
        for address in ('?type=bug&show=all', '#type=bug&show=all'):
            with self.subTest(address=address):
                setup = '<script>history.replaceState(null,"",'+json.dumps(address)+');</script>'
                markup = page.replace('<head>', '<head>'+setup, 1).replace('</body>', probe+'</body>', 1)
                self.assertEqual(self.firefox_probe_results(markup.encode()), [[]])


if __name__ == '__main__':
    _ = unittest.main()
