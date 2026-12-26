"""Test the New item dialog against a private HTTP fixture."""
from __future__ import annotations

import base64
import hashlib
import json
import os
import shutil
import tempfile
import threading
import unittest
from dataclasses import asdict, dataclass, field, replace
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import cast, override
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit

from scripts.agents.remote import local_machine
from scripts.console_text.test_support import accepting_console_text
from scripts.lint.memory_test_support import write_config_fixture
from scripts.lib import conf
from scripts.production import investigation, producer_map, record_store, staff, workflow
from scripts.review_links import (console_theme, new_item_dialog, page_frame, reply_proofs, reply_tokens, review_page,
                                  review_submissions)
from scripts.review_links.browser_test_support import firefox_probe_results, firefox_until_complete, write_workflow_fixture
from scripts.review_links.test_review_submissions import EVIDENCE, OWNER, PNG, identify_fixture_image

ENDPOINT = "/console/review/new-item"
RECIPIENTS = [{"id": str(OWNER), "name": "builds", "proposal": True}] + [
    {"id": name, "name": name, "proposal": False}
    for name in ("cargo-liner", "hana", "natedev", "sdlc", "spacetime", "brain", "dwight")]
LIST_PRODUCER = staff.StaffId("fixture-list-producer")
RECIPIENTS.append({"id": str(LIST_PRODUCER), "name": "morty", "proposal": False})
OTHER_RECIPIENT = staff.StaffId("cargo-liner")
FORM_TOKEN = "fixture-form-token"
RESTARTED_TOKEN = "fixture-after-restart"
CAPTURE_KEY = "f" * 32
DISPLAY_WORDS = "The nextest row stops updating during shard 2."
OWNER_REASON = "(why builds? because builds owns the Builds page!)"


SHELL = '''
<style>
 main {width: min(1220px, calc(100% - 36px)); margin: 28px auto}
 h1 {font-size: 28px}
 .fixture-memory {display:flex;height:24px;border-radius:6px;overflow:hidden;margin-top:10px}
 .fixture-memory i:nth-child(1) {width:24%;background:#327fd1}
 .fixture-memory i:nth-child(2) {width:34%;background:#199e70}
 .fixture-memory i:nth-child(3) {width:42%;background:#5c5b57}
 table {width:100%;border-collapse:collapse;font-size:14px;text-align:left}
 th,td {padding:10px;border-bottom:1px solid var(--line)}
 .fixture-active {background:#182536}
 .fixture-secondary {margin-top:22px}
 @media(max-width:640px) { .fixture-extra {display:none} }
</style>
<main>
 <h1>Builds</h1>
 <section class="card">
  <h2>Overall memory</h2>
  <p><strong>18.0 GiB</strong> Free for the next step</p>
  <div class="fixture-memory"><i></i><i></i><i></i></div>
 </section>
 <section class="card">
  <h2>Running</h2>
  <table><thead><tr><th>Step</th><th>Stage</th><th class="fixture-extra">Target</th><th></th></tr></thead>
   <tbody><tr class="fixture-active"><td>hana nextest</td><td>testing</td>
    <td class="fixture-extra">natedev</td><td></td></tr>
    <tr><td>cargo test</td><td>building</td><td class="fixture-extra">mac</td><td></td></tr></tbody></table>
 </section>
 <section class="card fixture-secondary">
  <h2>Recent steps</h2>
  <table><thead><tr><th>Step</th><th>State</th><th class="fixture-extra">Target</th></tr></thead><tbody>
   <tr><td>cargo check</td><td>passed</td><td class="fixture-extra">natedev</td></tr>
   <tr><td>hana checks</td><td>passed</td><td class="fixture-extra">mac</td></tr></tbody></table>
 </section>
</main>
'''


PROBE = r'''
const failures = [];
const check = (ok, description) => { if (!ok) failures.push(description); };
let dialog, body, textarea, error, send;
const recipient = () => dialog.querySelector('[name="recipient_id"]');
const launch = document.querySelector('[data-owner-new]'), png = '__PNG__';
const to = () => [...dialog.querySelectorAll('[name="recipient_id"]')];
const morty = () => to().find(input => input.nextElementSibling.textContent === 'morty');
const selectType = kind => dialog.querySelector('[name="kind"][value="'+kind+'"]').click();
async function open({kind, page = 'builds'} = {}) {
 launch.closest('[data-page-owner]').dataset.pageOwner = page;
 launch.click();
 dialog = document.querySelector('dialog:modal');
 body = dialog.querySelector('.new-item-body');
 textarea = dialog.querySelector('textarea');
 error = dialog.querySelector('[role="alert"]');
 send = dialog.querySelector('[type="submit"]');
 const loading = dialog.querySelector('[data-recipients-loading]');
 if (!loading.hidden) await new Promise(resolve => {
  const observer = new MutationObserver(() => {
   if (!loading.hidden) return;
   observer.disconnect();
   resolve();
  });
  observer.observe(loading, {attributes:true, attributeFilter:['hidden']});
 });
 await dialog.waitForPageSnapshotForTest();
 if (kind) selectType(kind);
}
const closeToLauncher = () => !dialog.open && document.activeElement === launch;
function type(text) {
 textarea.value = text;
 textarea.dispatchEvent(new InputEvent('input', {bubbles:true}));
}
function paste() {
 const input = new DataTransfer();
 const bytes = Uint8Array.from(atob(png), character => character.charCodeAt(0));
 input.items.add(new File([bytes], 'pasted.png', {type:'image/png'}));
 const event = new ClipboardEvent('paste', {cancelable:true});
 Object.defineProperty(event, 'clipboardData', {value: input});
 textarea.dispatchEvent(event);
}
function untilError() {
 return new Promise(resolve => {
  const observer = new MutationObserver(() => {
   if (!send.disabled && !error.hidden) { observer.disconnect(); resolve(); }
  });
  observer.observe(dialog, {attributes:true, subtree:true});
 });
}
async function sendSaved() {
 const created = new Promise((resolve, reject) => {
  const onCreated = event => { observer.disconnect(); resolve(event); };
  const observer = new MutationObserver(() => {
   if (error.hidden || send.disabled) return;
   observer.disconnect();
   document.removeEventListener('review-item-created', onCreated);
   reject(new Error(error.textContent));
  });
  document.addEventListener('review-item-created', onCreated, {once:true});
  observer.observe(dialog, {attributes:true, subtree:true, attributeFilter:['hidden','disabled']});
 });
 send.click();
 const event = await created;
 check(closeToLauncher(), 'Send closes the dialog and returns focus.');
 return event;
}
async function sendWithoutAnswer() {
 const saved = new Promise(resolve => document.addEventListener('review-item-created', resolve, {once:true}));
 const failed = new Promise(resolve => addEventListener('console-save-failed', resolve, {once:true}));
 send.click();
 await failed;
 check(!dialog.open && send.disabled && send.textContent === 'Sending…' && error.hidden && textarea.disabled,
       'The outbox keeps the submitted words and shows no error.');
 return {async saved() {
  const event = await saved;
  check(closeToLauncher(), 'The repeated Send closes the dialog and returns focus.');
  return event;
 }};
}
(async () => {
 try {
  if (__PHOTO__) {
   await open();
   recipient().click();
   type(__DISPLAY_WORDS__);
   document.querySelector('#new-item-title').tabIndex = -1;
   document.querySelector('#new-item-title').focus();
   check(dialog.open && dialog.offsetWidth === Math.min(700, innerWidth - 32), 'Screenshot dialog width');
  } else {
   await open();
   check(dialog.open && dialog.matches(':modal'), 'The dialog opens as a native modal.');
   check(document.activeElement.id === 'new-item-title' &&
         dialog.querySelector('[name="kind"]:checked').value === 'bug', 'Bug is selected when the dialog opens.');
   check(dialog.querySelectorAll('[name="kind"]').length === 8, 'Eight keyboard-selectable types are present.');
   check(!!recipient() && recipient().tabIndex === 0, 'To uses native keyboard-selectable radios.');
   check(send.disabled, 'Send needs words and a recipient.');
   dialog.querySelector('[name="include_page"]').click();
   type('Check <index>\nAgain');
   check(recipient().checked && !send.disabled, 'Words and the selected owner enable Send.');

   const bounds = dialog.getBoundingClientRect();
   check(innerWidth === __WIDTH__, 'Firefox uses the requested viewport width.');
   check(bounds.width === Math.min(700, innerWidth - 32), 'The dialog fits the viewport.');
   check(Math.abs(bounds.left - (innerWidth - bounds.right)) < 1 &&
         Math.abs(bounds.top - (innerHeight - bounds.bottom)) < 1, 'The dialog is centered on both axes.');
   const chips = [...dialog.querySelectorAll('.new-item-chip[data-kind]')];
   const group = chips[0].parentElement.getBoundingClientRect();
   const boxes = chips.map(chip => chip.getBoundingClientRect());
   check(boxes[0].left === group.left && boxes.every(box => box.right <= group.right),
         'The type icons fit and align at the left.');
   check(boxes.every((box, index) => index === 0 || box.top !== boxes[index - 1].top ||
         box.left - boxes[index - 1].right === 8), 'The type icons use 8 px gaps.');
   check(innerWidth < 700 || boxes.every(box => box.top === boxes[0].top),
         'The desktop dialog shows the type icons on one row.');
   const typeTip = chip => getComputedStyle(chip, '::after').content;
   const bug = chips[0].querySelector('input');
   bug.focus();
   check(bug.matches(':focus-visible') && typeTip(chips[0]).startsWith('"Bug"'),
         'Keyboard focus shows the type name.');
   textarea.focus();
   check(typeTip(chips[0]) === 'none', 'The type name hides when focus moves away.');
   const details = dialog.querySelector('[data-sent-details]');
   check(details.getBoundingClientRect().top > textarea.getBoundingClientRect().bottom,
         'The page details follow the words.');
   const fixedTop = dialog.querySelector('header').getBoundingClientRect().top;
   const fixedBottom = dialog.querySelector('footer').getBoundingClientRect().bottom;
   body.scrollTop = body.scrollHeight;
   check(fixedTop === dialog.querySelector('header').getBoundingClientRect().top &&
         fixedBottom === dialog.querySelector('footer').getBoundingClientRect().bottom,
         'The header and footer remain visible when the body scrolls.');

   paste();
   paste();
   check(dialog.querySelectorAll('[data-previews] img').length === 2, 'Pasting adds image previews.');
   dialog.querySelector('[data-previews] button').click();
   check(dialog.querySelectorAll('[data-previews] img').length === 1, 'Remove deletes one preview.');
   await fetch('/restart', {method:'POST'});
   const firstSend = sendWithoutAnswer();
   send.click();
   const unanswered = await firstSend;
   check(textarea.value === 'Check <index>\nAgain' && dialog.querySelectorAll('[data-previews] img').length === 1,
         'A failed send keeps words and images.');
   check(dialog.querySelector('[data-later-draft]').hidden, 'The failed send hides separate editing.');
   check((await unanswered.saved()).detail.id === 'I1', 'The event reports the saved item ID.');
   check(error.hidden && !error.textContent, 'A successful Send shows no failure.');

   await open({kind:'question'});
   check(!textarea.value && dialog.querySelector('[data-previews]').hidden, 'Reopen clears the sent draft.');
   check(morty()?.value === 'fixture-list-producer', 'The owner dialog offers morty.');
   const kinds = dialog.querySelector('[name="kind"][value="proposal"]');
   to()[1].click();
   kinds.click();
   check(to().length === 1 && to()[0].value === 'builds-staff' && !to()[0].checked && send.disabled,
         'Proposal clears the selection when the recipient has no proposal folder.');
   dialog.querySelector('[name="kind"][value="question"]').click();
   check(to().length === 9, 'The other types include all recipients.');
   dialog.requestClose();
   check(closeToLauncher(), 'The native cancel action closes the modal and restores focus.');
   await open();
   dialog.querySelector('[name="include_page"]').click();
   const attempted = [], originalFetch = window.fetch;
   window.fetch = (url, options) => {
    if (url !== '/console/review/new-item' || options?.method !== 'POST') return originalFetch(url, options);
    const payload = JSON.parse(options.body);
    if (payload.page_capture) return Promise.resolve(Response.json({error:'No Firefox.'}, {status:503}));
    if (payload.discard_capture) return Promise.resolve(Response.json({}));
    attempted.push(payload);
    if (attempted.length === 1) {
     return Promise.resolve(new Response(
       JSON.stringify({reason:'builds has finished; choose another recipient'}), {status:409}));
    }
    if (attempted.length === 2) {
     return Promise.resolve(new Response(JSON.stringify({error:'Send is forbidden.'}), {status:403}));
    }
    if (attempted.length <= 4) {
     return Promise.resolve(new Response(
       JSON.stringify({code:'stale_token', error:'The token expired again.'}), {status:403}));
    }
    throw new Error('The dialog attempted an extra Send.');
   };
   const trySend = async () => {
    const rejected = untilError();
    send.click();
    await rejected;
   };
   recipient().click();
   type('Keep these words');
   await trySend();
   check(dialog.open && textarea.value === 'Keep these words' &&
         error.textContent === 'builds has finished; choose another recipient', 'A conflict keeps the draft and shows its reason.');
   to()[1].click();
   await trySend();
   check(attempted.length === 2 && error.textContent === 'Send is forbidden.',
         'An unrelated HTTP 403 uses the server message and does not retry.');
   dialog.querySelector('[name="kind"][value="investigation"]').click();
   await trySend();
   window.fetch = originalFetch;
   check(attempted.length === 4 && attempted[2].request_id === attempted[3].request_id &&
         error.textContent === 'The token expired again.', 'The dialog retries an expired token once.');
   check(attempted[0].request_id === attempted[1].request_id && attempted[1].request_id !== attempted[2].request_id &&
         attempted[0].recipient_id !== attempted[1].recipient_id && attempted[1].kind !== attempted[2].kind,
         'Changing the recipient keeps the draft ID. Changing the kind creates a new ID.');
   type('');
   dialog.querySelector('[data-cancel]').click();
   check(closeToLauncher(), 'Cancel restores focus to the launcher.');

   const ownerPosts = [], counts = new Map(), ownerEndpoint = '/console/review/new-item?page=builds';
   let pngAvailable = true, discarded, useLiveSends = false, dropPageReply = true, lostHold;
   let captureKey = 'd34db33fd34db33fd34db33fd34db33f';
   let ownerToken = 'owner-token';
   let releasePreview, expireNextSend = false, failNextSend = false;
   let captureNumber = 0, restartScenario = false, filedReply = false;
   let previewGate = new Promise(resolve => { releasePreview = resolve; });
   const json = (value, status = 200) => Promise.resolve(new Response(JSON.stringify(value), {status}));
   window.fetch = (url, options) => {
    if (url === ownerEndpoint) {
     return json({token:ownerToken, page_owner:'builds-staff', recipients:__RECIPIENTS__});
    }
    if (url === '/console/review/new-item?capture_key=' + captureKey) {
     check(options.headers['X-Review-Token'] === ownerToken, 'The preview requests use the form token.');
     return previewGate.then(() => originalFetch('data:image/png;base64,' + png));
    }
    if (url !== '/console/review/new-item' || options?.method !== 'POST') return originalFetch(url, options);
    const hold = new Headers(options.headers).get('X-Undo-Request');
    const count = new Headers(options.headers).get('X-Save-Pictures');
    if (count) counts.set(JSON.parse(options.body).request_id, count);
    if (lostHold && hold === lostHold && !options.keepalive) {
     lostHold = null;
     return Promise.reject(new TypeError('The Send response was lost.'));
    }
    const payload = JSON.parse(options.body);
    if (payload.discard_capture) {
     ownerPosts.push(payload);
     discarded?.();
     return json({});
    }
    ownerPosts.push(payload);
    if (payload.page_capture) {
     if (restartScenario) {
      captureKey = (++captureNumber).toString(16).padStart(32, '0');
      previewGate = Promise.resolve();
     }
     return pngAvailable ? json({capture_key: captureKey}, 202) : json({error:'No Firefox.'}, 503);
    }
    if (expireNextSend) {
     expireNextSend = false;
     ownerToken = 'restarted-owner-token';
     captureKey = 'e34db33fd34db33fd34db33fd34db33f';
     previewGate = new Promise(resolve => { releasePreview = resolve; });
     return json({code:'screenshot_expired', error:'The screenshot expired.'}, 409);
    }
    if (failNextSend) {
     failNextSend = false;
     return json({error:'Could not publish the item. Try Send again.'}, 503);
    }
    if (filedReply) {
     filedReply = false;
     return json({code:'already_filed', id:'I9', key:'first-item'}, 409);
    }
    if (useLiveSends) {
     const response = originalFetch(url, {...options, body: JSON.stringify({...payload, token: attempted[0].token})});
     return payload.page && dropPageReply ? response.then(saved => {
      if (!saved.ok) return saved;
      dropPageReply = false;
      if (options.keepalive) lostHold = hold;
      throw new TypeError('The Send response was lost.');
     }) : response;
    }
    return json({id:'I2', key:'saved'});
   };
   const checkbox = dialog.querySelector('[name="include_page"]');
   function requestsSince(start) {
    return ownerPosts.slice(start).map(post => post.page_capture ? 'capture' :
     post.discard_capture ? 'discard' : post.request_id ? 'send' : 'unknown').sort().join(',');
   }
   const discardsSince = start => ownerPosts.slice(start).filter(post => post.discard_capture);
   function waitForDiscards(start, count) {
    return new Promise((resolve, reject) => {
     const deadline = setTimeout(() => {
      discarded = undefined;
      reject(new Error('The page did not discard the expected captures.'));
     }, 4000);
     discarded = () => {
      if (discardsSince(start).length < count) return;
      clearTimeout(deadline);
      discarded = undefined;
      resolve();
     };
     discarded();
    });
   }
   function whenShown(element) {
    if (!element.hidden) return Promise.resolve();
    return new Promise(resolve => {
     const observer = new MutationObserver(() => { if (!element.hidden) { observer.disconnect(); resolve(); } });
     observer.observe(element, {attributes:true, attributeFilter:['hidden']});
    });
   }
   async function openOwner(kind = 'question') {
    await open({kind});
    if (!pngAvailable) await whenShown(dialog.querySelector('[data-fallback]'));
    check(checkbox.checked && !checkbox.disabled && !checkbox.closest('label').hidden,
          'The page checkbox is checked and available on open.');
    check(to().length === 9 && to()[0].checked && to()[0].value === 'builds-staff', 'The page owner is selected.');
    check(morty() && !morty().checked, 'The page dialog also offers morty.');
    check(to()[0].nextElementSibling.hasAttribute('data-button-face'), 'The owner chip uses the shared button style.');
    const shown = [...dialog.querySelectorAll('.new-item-chip[data-kind]:not([hidden])')].map(chip => chip.title);
    check(shown.join(',') === 'Bug,Enhancement,Feature,Investigation,Proposal,Question,Scheduled,Task',
          'The dialog shows all eight types in alphabetical order.');
   }
   async function sendOwner() {
    selectType('investigation');
    if (checkbox.checked) await whenShown(pngAvailable ? shot : dialog.querySelector('[data-fallback]'));
    type('Show the queue state.');
    return sendSaved();
   }
   await openOwner('bug');
   check(ownerPosts.length === 1 && ownerPosts[0].page_capture.width === innerWidth,
         'Opening the dialog starts one capture at the requested viewport.');
   const slot = dialog.querySelector('[data-capture-slot]');
   const shot = slot.querySelector('[data-shot]');
   check(!slot.hidden && !slot.querySelector('[data-taking]').hidden && shot.hidden,
         'The screenshot slot shows the placeholder while the capture runs.');
   checkbox.click();
   check(slot.hidden, 'Clearing the checkbox hides the capture slot.');
   checkbox.click();
   releasePreview();
   await whenShown(shot);
   const image = shot.href;
   selectType('question');
   await whenShown(shot);
   const captures = ownerPosts.filter(post => post.page_capture);
   check(shot.href !== image && captures.length === 2 &&
         captures[0].capture_key.slice(0, 35) !== captures[1].capture_key.slice(0, 35),
         'Changing the kind starts a capture for the new draft ID.');
   const beforeCapturedSend = ownerPosts.length;
   await sendOwner();
   const capturedSend = ownerPosts.at(-1);
   check(beforeCapturedSend === 3 && requestsSince(beforeCapturedSend) === 'capture,discard,send' &&
         discardsSince(beforeCapturedSend).every(post => captures.some(capture => capture.capture_key === post.discard_capture)) &&
         capturedSend.capture_key === captureKey && capturedSend.images.length === 0 &&
         capturedSend.evidence.kind === 'none',
         'Send includes the new capture without the fallback rows.' + ' Requests: ' + requestsSince(beforeCapturedSend));

   const beforeSkipped = ownerPosts.length;
   await openOwner();
   checkbox.click();
   const skippedCapture = waitForDiscards(beforeSkipped, 2);
   await sendOwner();
   await skippedCapture;
   const skipped = ownerPosts.findLast(post => post.request_id);
   check(requestsSince(beforeSkipped) === 'capture,capture,discard,discard,send' &&
         !skipped.capture_key && skipped.evidence.kind === 'none' &&
         discardsSince(beforeSkipped).every(post =>
          ownerPosts.some(capture => capture.page_capture && capture.capture_key === post.discard_capture)),
         'Send with the box unchecked discards the capture.' + ' Requests: ' + requestsSince(beforeSkipped));

   const beforeCancel = ownerPosts.length;
   await openOwner();
   await whenShown(shot);
   const canceled = waitForDiscards(beforeCancel, 2);
   dialog.querySelector('[data-cancel]').click();
   await canceled;
   check(requestsSince(beforeCancel) === 'capture,capture,discard,discard' &&
         discardsSince(beforeCancel).every(post =>
          ownerPosts.some(capture => capture.page_capture && capture.capture_key === post.discard_capture)) && !dialog.open,
         'Closing the dialog discards the capture.' + ' Requests: ' + requestsSince(beforeCancel));

   pngAvailable = false;
   const emoji = 'x'.repeat(239) + '😀';
   const main = document.querySelector('main');
   main.querySelector('h1').textContent = emoji + 'overflow';
   const paragraph = document.createElement('p');
   paragraph.textContent = emoji + 'overflow';
   main.append(paragraph);
   const beforeFallback = ownerPosts.length;
   await openOwner();
   await sendOwner();
   const fallbackSend = ownerPosts.findLast(post => post.request_id);
   const previewRequest = ownerPosts.findLast(post => post.page_capture);
   const fallback = fallbackSend.evidence;
   check(ownerPosts.slice(beforeFallback).filter(post => post.request_id).length === 1 &&
         fallbackSend.capture_key === previewRequest.capture_key &&
         fallbackSend.defer_capture?.document_gzip === previewRequest.page_capture.document_gzip &&
         fallback.kind === 'page-data' &&
         fallback.rows.some(row=>row.includes('hana nextest')), 'Send retries the failed preview with the same key, copy and visible rows.' + ' Requests: ' + requestsSince(beforeFallback));
   const running = fallback.sections?.find(section => section.label === 'Running');
   check(running?.columns[0] === 'Step' && running.columns[1] === 'Stage' &&
         running.rows.some(row => row[0] === 'hana nextest' && row[1] === 'testing'),
         'The fallback keeps the displayed build values with their column labels.');
   check(fallback.title === emoji && fallback.rows.some(row=>row.includes(emoji)),
         'The title and rows keep an emoji at the character limit.');
   check(fallbackSend.page === 'builds', 'Send includes the page identity.');

   pngAvailable = true;
   const beforeRestart = ownerPosts.length;
   await openOwner();
   await whenShown(shot);
   // The kind change posts the discard of the Bug capture after its reply; the index checks below start after it.
   await waitForDiscards(beforeRestart, 1);
   const oldKey = captureKey, oldImage = shot.href, at = ownerPosts.length;
   const previousCapture = ownerPosts.findLast(post => post.page_capture).page_capture;
   const expired = dialog.querySelector('[data-capture-expired]');
   type('Keep these Question words after a restart.');
   expireNextSend = true;
   dialog.querySelector('[type="submit"]').click();
   await whenShown(expired);
   check(dialog.open && !checkbox.disabled && !slot.querySelector('[data-taking]').hidden && shot.hidden &&
         !dialog.querySelector('[type="submit"]').disabled, 'Expiration shows the placeholder and keeps Send available.');
   check(textarea.value === 'Keep these Question words after a restart.' &&
         ownerPosts.length === at + 2 && ownerPosts[at].kind === 'question' &&
         ownerPosts[at].capture_key === oldKey && ownerPosts[at].token !== ownerToken &&
         ownerPosts[at + 1].token === ownerToken &&
         ownerPosts[at + 1].page_capture.document_gzip === previousCapture.document_gzip,
         'The restart keeps the Question words and takes a screenshot with the new token.');
   releasePreview();
   await whenShown(shot);
   check(shot.href !== oldImage, 'The new preview replaces the expired image.');
   await sendSaved();
   check(ownerPosts.length === at + 3 && ownerPosts[at + 2].capture_key === captureKey &&
         ownerPosts[at + 2].request_id === ownerPosts[at].request_id &&
         ownerPosts[at + 2].evidence.kind === 'none', 'The second click sends the new screenshot only.');

   await openOwner();
   await whenShown(shot);
   type('Keep this draft when Back restores the page.');
   const discardedOnHide = new Promise(resolve => { discarded = resolve; });
   const beforeRestore = captureKey;
   window.dispatchEvent(new PageTransitionEvent('pagehide', {persisted:true}));
   await discardedOnHide;
   check(shot.hidden && !send.disabled, 'Leaving the page clears the preview and keeps Send available.');
   captureKey = 'f34db33fd34db33fd34db33fd34db33f';
   previewGate = new Promise(resolve => { releasePreview = resolve; });
   window.dispatchEvent(new PageTransitionEvent('pageshow', {persisted:true}));
   check(dialog.open && !slot.querySelector('[data-taking]').hidden && !send.disabled,
         'Back restores the screenshot placeholder and keeps Send available.');
   releasePreview();
   await whenShown(shot);
   dialog.querySelector('[name="kind"][value="bug"]').click();
   await whenShown(shot);
   await sendSaved();
   const restored = ownerPosts.at(-1);
   check(restored.capture_key === captureKey && restored.capture_key !== beforeRestore &&
         restored.evidence.kind === 'page-data' && restored.evidence.rows.length > 0 &&
         restored.words === 'Keep this draft when Back restores the page.',
         'Send uses the new screenshot and the visible Bug rows after Back.');

   pngAvailable = false;
   useLiveSends = true;
   await openOwner();
   const noScreenshot = dialog.querySelector('[data-fallback]');
   await whenShown(noScreenshot);
   dialog.querySelector('[name="kind"][value="investigation"]').click();
   type('Keep this draft and its image.');
   paste();
   await whenShown(noScreenshot);
   const lostReply = await sendWithoutAnswer();
   const ownerRequest = ownerPosts.findLast(post => post.request_id);
   check(dialog.querySelector('[data-later-draft]').hidden, 'The repeated Send hides separate editing.');
   check((await lostReply.saved()).detail.id === 'I2', 'The repeated Send confirms the original item.');
   const retried = ownerPosts.findLast(post => post.request_id);
   check(JSON.stringify(retried) === JSON.stringify(ownerRequest),
         'The repeated Send uses the original ID, page, and pasted image.');
   await openOwner();
   dialog.querySelector('[name="kind"][value="investigation"]').click();
   type('Keep this draft and its image after editing.');
   paste();
   check((await sendSaved()).detail.id === 'I3' &&
         ownerPosts.findLast(post => post.request_id).request_id !== ownerRequest.request_id &&
         ownerPosts.findLast(post => post.request_id).images.length === 0 &&
         counts.get(ownerPosts.findLast(post => post.request_id).request_id) === '1',
         'A fresh Send uses a new ID for the new words and image.');
   await openOwner();
   dialog.querySelector('[name="kind"][value="investigation"]').click();
   type('The first item before replacement.');
   dropPageReply = true;
   await whenShown(noScreenshot);
   const lostFirst = await sendWithoutAnswer();
   const firstDraft = ownerPosts.findLast(post => post.request_id);
   check((await lostFirst.saved()).detail.id === 'I4', 'The repeated Send confirms the first item.');
   check(JSON.stringify(ownerPosts.findLast(post => post.request_id)) === JSON.stringify(firstDraft),
         'The repeated Send uses the original payload.');
   await openOwner();
   dialog.querySelector('[name="kind"][value="investigation"]').click();
   type('The replacement item.');
   to()[1].click();
   const replacement = (await sendSaved()).detail;
   check(replacement.id === 'I5' && ownerPosts.at(-1).request_id !== firstDraft.request_id,
         'The next Send files the changed words for the selected recipient.');
   await openOwner();
   dialog.querySelector('[name="kind"][value="investigation"]').click();
   const undoWords = 'Restore these words after the edit.';
   type(undoWords);
   dropPageReply = true;
   const lostUndo = await sendWithoutAnswer();
   check((await lostUndo.saved()).detail.id === 'I6', 'The repeated Send confirms the first item after the lost reply.');

   const pageTitle = main.querySelector('h1');
   pageTitle.textContent = 'First queue state';
   await openOwner();
   const firstReport = (await sendOwner()).detail;
   const firstReportRequest = ownerPosts.findLast(post => post.request_id);
   pageTitle.textContent = 'Second queue state';
   await openOwner();
   const secondReport = (await sendOwner()).detail;
   check(firstReport.id !== secondReport.id, 'F015 files a new item after a confirmed Send.');
   check(firstReportRequest.request_id !== ownerPosts.findLast(post => post.request_id).request_id, 'F015 starts a new draft ID after success.');
   await openOwner();
   morty().click();
   dialog.querySelector('[name="kind"][value="investigation"]').click();
   type('Check the queue for morty.');
   await sendSaved();
   check(ownerPosts.at(-1).recipient_id === 'fixture-list-producer' &&
         ownerPosts.at(-1).page_recipient === 'selected', 'Send keeps the selected List owner.');

   useLiveSends = false;
   pngAvailable = true;
   for (const checked of [false, true]) {
    await openOwner();
    await whenShown(shot);
    if (!checked) checkbox.click();
    type('Change the screenshot choice after a failed Send.');
    failNextSend = true;
    const uncertain = await sendWithoutAnswer();
    const first = ownerPosts.at(-1);
    check(checkbox.disabled, 'An uncertain Send locks the submitted screenshot choice.');
    await uncertain.saved();
    const retry = ownerPosts.findLast(post => post.request_id);
    check(JSON.stringify(retry) === JSON.stringify(first),
          'The repeated Send uses the submitted screenshot choice and kind.');
    await openOwner();
    await whenShown(shot);
    if (checked) checkbox.click();
    dialog.querySelector('[name="kind"][value="bug"]').click();
    type('Use a different screenshot choice in a new draft.');
    await sendSaved();
    const next = ownerPosts.findLast(post => post.request_id);
    check(next.request_id !== first.request_id && Boolean(next.capture_key) === !checked &&
          next.kind === 'bug' && next.evidence.kind === 'page-data',
          'The new draft sends the changed kind and evidence under a new ID.');
   }
   restartScenario = true;
   {
    await openOwner();
    await whenShown(shot);
    type('Keep these words after a restart.');
    failNextSend = true;
    const uncertain = await sendWithoutAnswer();
    const first = ownerPosts.at(-1);
    filedReply = true;
    check((await uncertain.saved()).detail.id === 'I9', 'An item that the server filed before counts as saved.');
    const retry = ownerPosts.findLast(post => post.request_id);
    check(retry.request_id === first.request_id && retry.capture_key === first.capture_key,
          'The repeated Send uses the same draft ID and capture key.');
   }
   const listPosts = [];
   let listToken = 'list-token-before-restart';
   window.fetch = (url, options) => {
    if (url === '/console/review/new-item?page=list') {
     const morty = {id:'fixture-list-producer',name:'morty'};
     const owner = listToken === 'list-token-before-restart' ? morty : {id:'builds-staff',name:'builds'};
     return originalFetch(url, options).then(async response => {
      const fresh = await response.json();
      return json({...fresh, token:owner === morty ? listToken : fresh.token,
                   page_owner:owner.id, recipients:owner === morty ? [morty] : [owner, morty]});
     });
    }
    if (url === '/console/review/new-item' && options?.method === 'POST') {
     const payload = JSON.parse(options.body);
     if (payload.page_capture) return json({error:'No Firefox.'}, 503);
     if (payload.discard_capture) return json({});
     listPosts.push(payload);
    }
    return originalFetch(url, options);
   };
   await open({page:'list',kind:'investigation'});
   await whenShown(dialog.querySelector('[data-fallback]'));
   type('Keep these List words.');
   listToken = attempted[0].token;
   const listCreated = new Promise(resolve =>
    document.addEventListener('review-item-created', resolve, {once:true}));
   send.click();
   await listCreated;
   check(!dialog.open && listPosts.length === 2 && listPosts[0].request_id.startsWith('r6-') &&
         listPosts[1].request_id === listPosts[0].request_id && listPosts[1].words === listPosts[0].words &&
         listPosts[1].recipient_id === listPosts[0].recipient_id && listPosts[1].token === listToken,
         'After a restart, one press sends the same List draft and recipient with the current token.');

   window.fetch = (url, options) => {
    if (url === '/console/review/new-item?page=list') {
     return json({token:'', page_owner:'list-staff', recipients:[{id:'list-staff',name:'morty'}],
                  send_disabled:'Sending is off on a practice List.'});
    }
    if (url === '/console/review/new-item?page=accounts') {
     return json({error:'The recipient service is unavailable.'}, 503);
    }
    if (url === '/console/review/new-item' && options?.method === 'POST') {
     ownerPosts.push(JSON.parse(options.body));
     return json({});
    }
    return originalFetch(url, options);
   };
   const beforePractice = ownerPosts.length;
   await open({page:'list',kind:'question'});
   const notice = dialog.querySelector('[data-send-disabled]');
   check(dialog.open && to()[0].checked && to()[0].value === 'list-staff', 'The practice dialog shows the List owner.');
   type('A practice item.');
   check(!notice.hidden && notice.textContent === 'Sending is off on a practice List.',
         'The practice dialog shows one reason.');
   check(send.disabled && dialog.querySelector('[name="include_page"]').closest('label').hidden,
         'The practice dialog disables Send and hides capture.');
   send.click();
   check(ownerPosts.length === beforePractice, 'The practice dialog makes no POST.');
   dialog.querySelector('[data-cancel]').click();
   await open({page:'accounts',kind:'question'});
   const nextNotice = dialog.querySelector('[data-send-disabled]');
   check(nextNotice.hidden && !nextNotice.textContent, 'The next dialog clears the previous refusal.');
   const recipientFailure = dialog.querySelector('[data-recipients-status]');
   check(!recipientFailure.hidden && recipientFailure.textContent === 'The recipient service is unavailable.',
         'The recipient request failure shows its reason.');
   check(dialog.querySelector('[data-recipients-loading]').hidden && send.disabled,
         'A failed request clears loading and leaves Send disabled.');
   dialog.querySelector('[data-cancel]').click();
   // Both viewport tests use the same tab. Clear the practice draft before the next test.
   await open({page:'list'});
   check(textarea.value === 'A practice item.', 'Cancel keeps the practice draft.');
   type('');
   dialog.querySelector('[data-cancel]').click();
   window.fetch = originalFetch;
  }
 } catch (failure) {
  failures.push(String(failure));
 }
 await fetch('/results', {method:'POST', body:JSON.stringify(failures)});
 parent.postMessage('finished',location.origin);
})();
'''


OWNER_OPTIONS_PROBE = r"""
(async () => {
 const failures = [];
 const check = (value, description) => { if (!value) failures.push(description); };
 try {
  const buttons = document.querySelectorAll('.page-heading-actions button');
  const dialog = document.querySelector('#review-new-item');
  const recipients = dialog.querySelector('[data-recipients]');
  const loaded = new Promise(resolve => {
   const observer = new MutationObserver(() => {
    if (recipients.children.length) { observer.disconnect(); resolve(); }
   });
   observer.observe(recipients, {childList:true});
  });
  check(buttons.length === 1 && buttons[0].hasAttribute('data-owner-new'), 'The header has one owner button.');
  buttons[0].click();
  if (!dialog.open) throw new Error('The owner button must open the dialog.');
  await loaded;
  const types = [...dialog.querySelectorAll('input[name="kind"]')];
  check(types.map(input => input.getAttribute('aria-label')).join(',') ===
        'Bug,Enhancement,Feature,Investigation,Proposal,Question,Scheduled,Task', 'The types are in alphabetical order.');
  check(types.every(input => {
   const chip = input.closest('label');
   return chip.title === input.getAttribute('aria-label') && !chip.textContent.trim() &&
          chip.querySelector('svg[aria-hidden="true"]');
  }), 'Each type has an icon, a tooltip, and a matching accessible name.');
  check(dialog.querySelector('[name="kind"]:checked').value === 'bug', 'Bug starts selected.');
  const inputs = () => [...recipients.querySelectorAll('input')];
  check(inputs().map(input => input.value).join() === __RECIPIENTS__.map(row => row.id).join(),
        'To shows the full recipient set.');
  const selected = () => recipients.querySelector('input:checked')?.value;
  check(selected() === 'builds-staff', 'To starts on the page owner.');
  const reason = dialog.querySelector('[data-owner-reason]');
  const group = dialog.querySelector('[data-recipient-group]');
  const description = () => document.getElementById(group.getAttribute('aria-describedby'));
  const reasonShown = () => !reason.hidden && description()?.textContent === __OWNER_REASON__
   && reason.contains(description());
  check(reasonShown(), 'The To group describes why the page owner is the target.');
  const emoji = reason.querySelector('[aria-hidden="true"]');
  check(emoji?.textContent === '\u{1F986}' && !description().contains(emoji),
        'The duck follows the reason and stays out of the description.');
  const legend = group.querySelector('legend').getBoundingClientRect(), box = group.getBoundingClientRect();
  const lines = [...description().getClientRects(), ...emoji.getClientRects()];
  check(lines.length && lines[0].top < legend.bottom, 'The reason starts on the To line.');
  check(Math.abs(Math.max(...lines.map(rect => rect.right)) - box.right) < 1,
        'The reason sits at the right side of the To line.');
  const alternate = inputs().find(input => input.value === 'cargo-liner');
  alternate.click();
  check(selected() === alternate.value, 'To accepts another recipient.');
  check(reason.hidden && !group.hasAttribute('aria-describedby'), 'Another recipient hides the reason.');
  inputs().find(input => input.value === 'builds-staff').click();
  check(reasonShown(), 'The page owner chip shows the reason again.');
  alternate.click();
  dialog.querySelector('[name="include_page"]').click();
  const words = dialog.querySelector('textarea'), send = dialog.querySelector('[type="submit"]');
  const status = dialog.querySelector('[data-recipients-status]');
  words.value = 'Check a proposal for this recipient.';
  words.dispatchEvent(new InputEvent('input', {bubbles:true}));
  check(!send.disabled, 'The alternate recipient enables Send.');
  const scheduledInput = dialog.querySelector('[data-kind="scheduled"] input');
  scheduledInput.click();
  const scheduled = dialog.querySelector('[data-schedule]');
  const hidden = element => getComputedStyle(element).display === 'none';
  check(!hidden(send) && !send.disabled && !hidden(scheduled) && hidden(dialog.querySelector('[data-sent-details]')) &&
        hidden(dialog.querySelector('[data-saved-controls]')),
        'Scheduled keeps Send and shows the schedule fields.');
  dialog.querySelector('[data-kind="proposal"] input').click();
  check(scheduled.hidden && !send.hidden && !dialog.querySelector('[data-sent-details]').hidden,
        'The other types can send from the dialog.');
  check(inputs().length === 1 && !selected() && send.disabled && !status.hidden &&
        status.textContent === 'The recipient you chose is not available. Choose a recipient.',
        'Proposal clears the selection and asks for another recipient.');
  dialog.querySelector('[data-kind="question"] input').click();
  check(inputs().length === __RECIPIENTS__.length && !selected() && send.disabled && !status.hidden,
        'Changing the type back keeps the selection empty.');
  inputs().find(input => input.value === alternate.value).click();
  check(selected() === alternate.value && !send.disabled && status.hidden,
        'An explicit selection enables Send and hides the notice.');
  if (__SEND_SCHEDULED__) {
   scheduledInput.click();
   check(words.placeholder === 'Type the instruction.', 'Scheduled asks only for the instruction.');
   words.value = 'Check the queue.';
   const repeat = scheduled.querySelector('[data-repeat]');
   repeat.value = 'daily';
   repeat.dispatchEvent(new Event('change'));
   words.dispatchEvent(new InputEvent('input', {bubbles:true}));
   const sendResponse = window.fetch;
   let posted, release, started, presentZone;
   const originalWords = words.value;
   window.fetch = async (path, options) => {
    if (presentZone && String(path).startsWith('/console/review/new-item') && !options?.body) {
     const response = await sendResponse(path, options);
     const data = await response.json();
     return Response.json({...data, zone:presentZone}, {status:response.status});
    }
    if (path === '/console/review/new-item' && options?.body) {
     const payload = JSON.parse(options.body);
     if (payload.kind === 'scheduled') {
      posted = payload;
      started();
      return new Promise(resolve => { release = resolve; });
     }
    }
    return sendResponse(path, options);
   };
   async function press(label) {
    const request = new Promise(resolve => { started = resolve; });
    check(send.textContent === label && !send.disabled, label + ' is available.');
    send.click();
    check(!dialog.open, label + ' closes Scheduled at the press.');
    await request;
    check(!dialog.open, 'Scheduled stays closed until the reply.');
   }
   const saved = new Promise(resolve => document.addEventListener('review-item-created', resolve, {once:true}));
   await press('Send');
   const start = posted.start, offset = scheduled.querySelector('[data-schedule-zone]');
   const oldOffset = offset.textContent;
   // A zone to the west keeps the start in the future at each time of the day.
   presentZone = 'Pacific/Marquesas';
   release(Response.json({error:'The time zone is now Pacific/Marquesas.'}, {status:400}));
   await new Promise((resolve, reject) => {
    const observer = new MutationObserver(done);
    const deadline = setTimeout(() => { observer.disconnect(); reject(new Error('The new zone did not appear.')); }, 8000);
    function done() {
     if (offset.textContent === oldOffset || send.disabled || send.textContent !== 'Send') return;
     clearTimeout(deadline); observer.disconnect(); resolve();
    }
    observer.observe(dialog, {attributes:true, childList:true, subtree:true, characterData:true});
    done();
   });
   check(dialog.open && offset.textContent === 'GMT-09:30' && !words.readOnly && words.value === originalWords &&
         scheduled.querySelector('[data-start]').value === start &&
         dialog.querySelector('.new-item-error').textContent === 'The time zone is now Pacific/Marquesas.',
         'A zone refusal keeps the draft and shows the new offset.');
   await press('Send');
   check(posted.zone === presentZone && posted.start === start, 'The next Send uses the new zone.');
   for (let failed = 0; failed < 2; failed++) {
    const again = new Promise(resolve => { started = resolve; });
    release(Response.json({error:'The Send failed.'}, {status:503}));
    await again;
    check(!dialog.open && words.value === originalWords && dialog.querySelector('.new-item-error').hidden &&
          send.disabled && send.textContent === 'Sending…', 'A failed Send keeps the words, stays closed and goes again by itself.');
   }
   const receipt = 'Scheduled → cargo-liner. Producer: morty. List item 12.';
   const readback = ['Starts: Fri Jan 15 2027 13:00 PST', 'Repeats: Daily'];
   release(Response.json({id:'L12', receipt, readback}));
   await saved;
   const toast = window.top.document.querySelector('[data-report-receipt]');
   check(!dialog.open && toast?.textContent === [receipt, ...readback].join('\n') && !toast.querySelector('button'),
         'The repeated Send shows the receipt without a button when Undo is off.');
   check(Object.keys(posted ?? {}).sort().join() === 'kind,page,page_recipient,recipient_id,repeat,request_id,start,token,words,zone',
         'Scheduled Send has exactly the fields for a selected recipient.');
   check(posted?.repeat === 'FREQ=DAILY' && posted.start === scheduled.querySelector('[data-start]').value,
         'Scheduled sends the selected start and daily rule.');
   check(posted?.recipient_id === alternate.value && posted.words === originalWords &&
         posted.page_recipient === 'selected', 'Scheduled sends the selected recipient and words.');
   check(/^s1-[0-9a-f]{32}$/.test(posted?.request_id), 'Changing the kind to Scheduled creates a Scheduled draft ID.');
  } else {
   dialog.querySelector('[data-kind="enhancement"] input').click();
   words.value = '   ';
   words.dispatchEvent(new InputEvent('input', {bubbles:true}));
   check(send.disabled, 'Blank words disable Send.');
   words.value = __WIDTH__ === 1440 ? 'Show the next check in the row. '.padEnd(319, 'x') : 'Show the next check in the row.';
   words.dispatchEvent(new InputEvent('input', {bubbles:true}));
   const saved = new Promise(resolve => document.addEventListener('review-item-saved', resolve, {once:true}));
   send.click();
   check(!dialog.open && document.activeElement === buttons[0], 'Send closes the dialog and restores focus at once.');
   check((await saved).detail.id === 'I1', 'Send reports the saved Enhancement.');
  }
 } catch (error) { failures.push(String(error)); }
 await fetch('/results', {method:'POST', body:JSON.stringify(failures)});
 parent.postMessage('finished', location.origin);
})();
"""


SNAPSHOT_READY_HOOK = (
    b" dialog.waitForPageSnapshotForTest = () => pageCapture.status === 'preparing' ? pageCapture.ready : undefined;\n"
    b" return draft;"
)
# Give the restored picture to the page only after the window locked its fields.
PICTURE_READ = b"saveOutbox.pictureFile(row).catch("
LATE_PICTURE_READ = b"""new Promise(resolve => {
      const locked = () => {
       if (!dialog.open || replaceCapture.hidden || !recipientLoading.hidden ||
           form.getAttribute('aria-busy') === 'true') return;
       observer.disconnect();
       resolve(saveOutbox.pictureFile(row));
      };
      const observer = new MutationObserver(locked);
      observer.observe(dialog, {attributes: true, subtree: true});
     }).catch("""


RESTORED_SEND_PROBE = r"""
(async () => {
 const failures = [];
 const check = (value, description) => { if (!value) failures.push(description); };
 const dialog = document.querySelector('#review-new-item');
 const button = document.querySelector('[data-owner-new]');
 const words = dialog.querySelector('textarea'), send = dialog.querySelector('[type="submit"]');
 const kind = '__KIND__', scenario = '__SCENARIO__';
 const selectedKind = dialog.querySelector('[name="kind"][value="' + kind + '"]');
 const recipient = id => dialog.querySelector('[name="recipient_id"][value="' + id + '"]');
 const cancel = dialog.querySelector('[data-cancel]');
 const sendsAgain = () => dialog.open && send.disabled && send.textContent === 'Sending…' && cancel.disabled &&
   !dialog.querySelector('[data-close]').disabled;
 let original = JSON.parse(sessionStorage.getItem('test-restored-send') || 'null');
 const http = window.fetch;
 let posted, expired = false;
 const captureChoice = ['renew', 'omit'].includes(scenario);
 const warning = scenario === 'missing-attachment';
 const deferred = warning || ['open', 'unconfirmed'].includes(scenario);
 window.fetch = async (path, options) => {
  if (path.startsWith('/console/review/new-item?capture_key=')) {
   return new Response(Uint8Array.from(atob('__PNG__'), c => c.charCodeAt(0)), {headers:{'Content-Type':'image/png'}});
  }
  if (path === '/console/review/new-item' && options?.body) {
   const payload = JSON.parse(options.body);
   if (payload.page_capture && deferred) return new Promise(() => {});
   if (payload.page_capture && captureChoice) return Response.json({capture_key:payload.capture_key}, {status:202});
   if (payload.discard_capture) return Response.json({});
   if (payload.kind === kind) {
    posted = payload;
    if (!original && scenario === 'unconfirmed') {
     return Response.json({error:'The result is uncertain.'}, {status:404});
    }
    // This refusal keeps the draft and its pictures.
    if (!original) return Response.json({code:'draft_pending', error:'Retry the original Send for this draft.'}, {status:409});
    if (captureChoice && !expired) {
     expired = true;
     return Response.json({code:'screenshot_expired', error:'The screenshot expired.'}, {status:409});
    }
    if (warning && payload.request_id === original.request_id) {
     return Response.json({id:'I1', attachment_warning:'The saved screenshot is missing or damaged.'});
    }
    return Response.json(kind === 'scheduled'
     ? {id:'L12', receipt:'Scheduled → cargo-liner. Producer: morty. List item 12.'} : {id:'I1'});
   }
  }
  return http(path, options);
 };
 function ready(test) {
  if (test()) return Promise.resolve();
  return new Promise(resolve => {
   const observer = new MutationObserver(() => { if (test()) { observer.disconnect(); resolve(); } });
   observer.observe(dialog, {attributes:true, childList:true, subtree:true});
  });
 }
 function enter(value) {
  words.value = value;
  words.dispatchEvent(new InputEvent('input', {bubbles:true}));
 }
 const saved = new Promise(resolve => document.addEventListener(
  warning ? 'review-item-saved' : 'review-item-created', resolve, {once:true}));
 try {
  if (original && !captureChoice) {
   // The page load sends the stored draft again.
   await saved;
   check(!dialog.open && JSON.stringify(posted) === JSON.stringify(original),
         'After a reload, the page sends the original fields without the window.');
   check(!sessionStorage.getItem('console.new-item.submitted'), 'The receipt clears the submitted draft.');
   sessionStorage.removeItem('test-restored-send');
   await http('/results', {method:'POST', body:JSON.stringify(failures)});
   parent.postMessage('finished', location.origin);
   return;
  }
  button.closest('[data-page-owner]').dataset.pageOwner = '__FIRST_PAGE__';
  if (!original) button.click();
  const include = dialog.querySelector('[name="include_page"]');
  const withCapture = captureChoice || deferred;
  if (!original && !withCapture && include.checked) include.click();
  await ready(() => !!recipient('cargo-liner') && (!original || dialog.open));
  if (!original) {
   selectedKind.click();
   recipient('cargo-liner').click();
   enter('Check the queue. Start Mon Nov 30 09:00.');
   if (kind === 'bug') {
    const clipboard = new DataTransfer();
    clipboard.items.add(new File([Uint8Array.from(atob('__PNG__'), c => c.charCodeAt(0))], 'queue.png', {type:'image/png'}));
    const event = new ClipboardEvent('paste', {cancelable:true});
    Object.defineProperty(event, 'clipboardData', {value: clipboard});
    words.dispatchEvent(event);
   }
   if (captureChoice) await ready(() => !dialog.querySelector('[data-shot]').hidden);
   if (deferred) {
    await ready(() => !dialog.querySelector('[data-capture-slot]').hidden);
    await dialog.waitForPageSnapshotForTest();
   }
   if (kind === 'scheduled') {
    const repeat = dialog.querySelector('[data-repeat]');
    repeat.value = 'daily';
    repeat.dispatchEvent(new Event('change'));
   }
   send.click();
   await ready(() => posted && sendsAgain());
   const namespace = kind === 'scheduled' ? /^s1-/ : /^r6-/;
   check(namespace.test(posted.request_id), 'The first Send uses the namespace for its kind.');
   check(words.readOnly && dialog.querySelector('.new-item-error').hidden &&
         recipient('cargo-liner').matches(':disabled'), 'An uncertain Send locks the submitted fields and shows no error.');
   if (deferred) {
    check(Boolean(posted.defer_capture), 'The uncertain Bug Send includes a deferred screenshot.');
    original = posted;
    check(dialog.querySelector('[data-later-draft]').hidden, 'A failed send hides separate editing.');
   } else if (!failures.length) {
    if (kind === 'scheduled') {
     const key = 'console.new-item.submitted';
     const draft = JSON.parse(sessionStorage.getItem(key));
     draft.payload.evidence = {kind:'none'};
     draft.payload.images = [];
     sessionStorage.setItem(key, JSON.stringify(draft));
    }
    sessionStorage.setItem('test-restored-send', JSON.stringify(posted));
    location.reload();
    return;
   }
  }
  if (original) {
   check(selectedKind.checked && recipient('cargo-liner').checked && words.value === original.words,
         'New item restores the kind, recipient, and words.');
   check(words.readOnly && selectedKind.matches(':disabled') && recipient('cargo-liner').matches(':disabled') &&
         include.disabled && include.checked === withCapture,
         'The restored draft locks the submitted fields.');
   if (kind === 'scheduled') {
    const panel = dialog.querySelector('[data-schedule]');
    check(panel.querySelector('[data-start]').value === original.start &&
          panel.querySelector('[data-later-time]').value === original.start.slice(11) &&
          panel.querySelector('[data-repeat]').value === 'daily' &&
          panel.querySelector('[data-schedule-date]').matches(':disabled') &&
          panel.querySelector('[data-later-time]').matches(':disabled') &&
          panel.querySelector('[data-repeat]').matches(':disabled'), 'Recovery restores and locks the schedule.');
   }
   if (kind === 'bug') {
    // The browser reads the stored picture after the window opens.
    const attachment = () => dialog.querySelector('[data-previews] button');
    await ready(() => attachment());
    check(attachment().disabled, 'The restored Bug keeps its pasted image and locks its remove button.');
   }
   recipient('builds-staff').click();
   check(recipient('cargo-liner').checked, 'The submitted recipient cannot change during recovery.');
   if (captureChoice) {
    const choices = dialog.querySelector('[data-replace-capture]');
    await ready(() => !choices.hidden && send.form.getAttribute('aria-busy') === 'false');
    check(JSON.stringify(posted) === JSON.stringify(original), 'The page load first sends the original payload.');
    check(send.disabled && words.readOnly && dialog.querySelector('[data-bug-page-state]').textContent.includes(original.page_state.url),
          'An expired screenshot pauses the Send and keeps the submitted Bug data.');
    choices.querySelector('[data-' + scenario + '-capture]').click();
    await ready(() => choices.hidden && !send.disabled);
    send.click();
   }
   await saved;
   if (captureChoice) {
    const {capture_key, defer_capture, page_state, ...sent} = posted;
    const {capture_key: previousKey, page_state: previousState, ...previous} = original;
    check(JSON.stringify(sent) === JSON.stringify(previous) &&
          JSON.stringify(page_state) === JSON.stringify({...previousState, include_screenshot:false}),
          'Retry preserves the draft ID, words, images, and page data after the screenshot choice.');
    check(scenario === 'omit' ? !capture_key && !defer_capture
     : capture_key !== previousKey && capture_key.startsWith(original.request_id) &&
       defer_capture.place === location.pathname && !!defer_capture.document_gzip,
     'Retry uses the chosen action with a snapshot of the open page.');
   } else {
    const requestFields = ({defer_capture, ...payload}) => {
     if (!defer_capture) return payload;
     const {document_gzip, ...request} = defer_capture;
     return {...payload, defer_capture:request};
    };
    check(JSON.stringify(requestFields(posted)) === JSON.stringify(requestFields(original)),
          'The repeated Send uses the original fields and capture key.');
    if (original.defer_capture) {
     check(posted.defer_capture.document_gzip === original.defer_capture.document_gzip,
           'The repeated Send keeps the snapshot bytes.');
    }
   }
   if (warning) {
    const done = dialog.querySelector('[data-done]');
    const confirmation = dialog.querySelector('#new-item-saved');
    check(confirmation.textContent === 'Saved “Check the queue. Start Mon Nov 30 09:00.”.\nThe saved screenshot is missing or damaged.' &&
          !confirmation.hidden && document.activeElement === done && send.disabled,
          'A saved item with a missing screenshot displays a warning and asks for acknowledgment.');
    const stored = sessionStorage.getItem('console.new-item.submitted');
    dialog.dispatchEvent(new Event('cancel', {cancelable:true}));
    check(dialog.open && stored && sessionStorage.getItem('console.new-item.submitted') === stored,
          'The submitted draft stays until acknowledgment.');
    done.click();
   }
   check(!sessionStorage.getItem('console.new-item.submitted'), 'The receipt clears the submitted draft.');
  }
 } catch (error) { failures.push(String(error)); }
 sessionStorage.removeItem('test-restored-send');
 await http('/results', {method:'POST', body:JSON.stringify(failures)});
 parent.postMessage('finished', location.origin);
})();
"""


def fixture_page(width: int, *, photo: bool, script: str = PROBE) -> bytes:
    probe = (script.replace("__RECIPIENTS__", json.dumps(RECIPIENTS))
             .replace("__PHOTO__", json.dumps(photo)).replace("__PNG__", PNG).replace("__WIDTH__", str(width))
             .replace("__DISPLAY_WORDS__", json.dumps(DISPLAY_WORDS))
             .replace("__OWNER_REASON__", json.dumps(OWNER_REASON)))
    page = (f'<!doctype html><html lang="en" data-theme="dark"><head><meta charset="utf-8">'
            '<meta name="viewport" content="width=device-width, initial-scale=1"><title>Builds</title>'
            f'<style>{console_theme.CSS}</style></head><body>{SHELL}</body></html>').encode()
    owner = staff.StaffRow(OWNER, "producer", "builds", staff.StaffRoot(), current_session=OWNER)
    rendered = page_frame.with_owner(page, "builds", owner, staff.StaffSnapshot((owner,)), new_item_dialog.render)
    if "waitForPageSnapshotForTest" in script:
        rendered = rendered.replace(b" return draft;", SNAPSHOT_READY_HOOK, 1)
    if "scenario = 'renew'" in script:
        if PICTURE_READ not in rendered:
            raise AssertionError("The page has no picture read to delay.")
        rendered = rendered.replace(PICTURE_READ, LATE_PICTURE_READ, 1)
    return rendered.replace(b"</body>", b"<script>" + probe.encode() + b"</script></body>")


ROW_EVIDENCE_PROBE = r"""
(async () => {
 const failures = [];
 const check = (value, description) => { if (!value) failures.push(description); };
 try {
  let dialog;
  const field = selector => dialog.querySelector(selector);
  const words = () => field('textarea'), send = () => field('[type="submit"]');
  const loading = () => field('[data-recipients-loading]'), error = () => field('.new-item-error');
  const evidence = () => field('[data-evidence]');
  const include = () => field('[name="include_page"]').closest('label');
  const capture = __CAPTURE__, other = {...capture, step_id: 'other-step', title: 'cargo test', tip: []};
  const cells = document.querySelectorAll('.fixture-active td:last-child, .fixture-active + tr td:last-child');
  const [first, second] = [...cells].map(cell => {
   const button = document.createElement('button');
   button.type = 'button';
   button.textContent = '+';
   cell.append(button);
   return button;
  });
  const until = test => test() ? Promise.resolve() : new Promise(resolve => {
   const observer = new MutationObserver(() => { if (test()) { observer.disconnect(); resolve(); } });
   observer.observe(dialog, {attributes: true, childList: true, subtree: true, characterData: true});
  });
  const selected = () => dialog.querySelector('[name="recipient_id"]:checked')?.value;
  const reason = () => field('[data-owner-reason]');
  const hasProducer = __HAS_PRODUCER__;
  async function openRow(trigger, data, laterEvidence) {
   dialog = window.reviewNewItem.open({trigger, recipientPage: 'builds', evidence: data, laterEvidence});
   await until(() => loading().hidden);
  }
  async function save(id, trigger) {
   const saved = new Promise(resolve => document.addEventListener('review-item-created', resolve, {once: true}));
   send().click();
   check((await saved).detail.id === id, 'Send reports the saved row item ID.');
   check(!dialog.open && document.activeElement === trigger, 'Send returns focus to the row.');
  }
  function type(text) {
   words().value = text;
   words().dispatchEvent(new InputEvent('input', {bubbles: true}));
  }
  check(window.reviewNewItem.evidenceLimits.tipEntries === 64, 'The launcher API exposes the evidence limits.');
  // A read that ends after the opening gives its values to the same open dialog only.
  const laterValues = data => {
   let give;
   const evidence = new Promise(resolve => { give = resolve; });
   const chart = {kind: 'field', label: 'Compile · Now', value: '4.0 GiB'};
   return {evidence, async come(value = {evidence: {...data, tip: [...data.tip, chart]}}) { give(value); await evidence; }};
  };
  const hasLaterValues = () => evidence().textContent.includes('Compile · Now');
  const closedRow = laterValues(capture), failedRead = laterValues(other), firstRow = laterValues(capture);
  await openRow(first, capture, closedRow.evidence);
  check(dialog.open && !evidence().hidden && !hasLaterValues(), 'The dialog opens before the later values come.');
  dialog.querySelector('[data-cancel]').click();
  await openRow(second, other, failedRead.evidence);
  await closedRow.come();
  check(dialog.open && evidence().querySelector('h4').textContent === 'cargo test' && !hasLaterValues(),
        'Late values of a closed dialog do not change another dialog.');
  await failedRead.come(null);
  check(dialog.open && evidence().querySelector('h4').textContent === 'cargo test' && !hasLaterValues(),
        'A failed read changes nothing.');
  dialog.querySelector('[data-cancel]').click();
  const lateRow = laterValues(capture);
  await openRow(first, capture, lateRow.evidence);
  dialog.querySelector('[data-cancel]').click();
  await lateRow.come();
  check(!document.querySelector('dialog[open]'), 'Late values open no dialog.');
  await openRow(first, capture, firstRow.evidence);
  await firstRow.come();
  check(hasLaterValues() && evidence().querySelector('h4').textContent === 'hana nextest',
        'The later values come into the evidence of the same open dialog.');
  check(dialog.querySelector('[name="kind"]:checked').value === 'question', 'A row opens a Question.');
  check(selected() === (hasProducer ? 'bob-staff' : undefined), 'The row selects the page owner’s producer when present.');
  check(hasProducer
    ? !reason().hidden && reason().firstElementChild.textContent ===
      '(why bob? because bob is the producer of builds, and builds owns the Builds page)'
    : reason().hidden, 'The reason appears above the choices when the page owner has a producer.');
  field('[name="recipient_id"][value="cargo-liner"]').click();
  check(selected() === 'cargo-liner' && reason().hidden, 'The user can select another producer.');
  field('[name="recipient_id"][value="bob-staff"]').click();
  check(!evidence().hidden && evidence().querySelector('h4').textContent === 'hana nextest', 'The row evidence shows.');
  const memory = evidence().querySelector('.new-item-memory');
  check(memory.querySelector('strong').textContent === '17.9 GiB' &&
        memory.querySelector('.new-item-cap').textContent === 'Queue cap 27.9 GiB' &&
        memory.querySelector('.new-item-memory-legend span').textContent === 'Builds 9.9 GiB',
        'The evidence uses the displayed amounts from the capture.');
  check(include().hidden && dialog.querySelector('[data-capture-slot]').hidden &&
        dialog.querySelector('[data-bug-page-state]').hidden, 'A row sends no screenshot or page state.');
  type('Why does this step wait?');
  dialog.querySelector('[data-cancel]').click();
  await openRow(second, other);
  check(!words().value && evidence().querySelector('h4').textContent === 'cargo test',
        'Another row opens with its own evidence and an empty draft.');
  dialog.querySelector('[data-cancel]').click();
  const newerRow = laterValues({...capture, title: 'A newer reading'});
  await openRow(first, {...capture, title: 'A newer reading'}, newerRow.evidence);
  await newerRow.come();
  check(words().value === 'Why does this step wait?' && evidence().querySelector('h4').textContent === 'hana nextest',
        'Reopen keeps the row draft and its evidence.');
  dialog.querySelector('[name="kind"][value="investigation"]').click();
  const failed = new Promise(resolve => addEventListener('console-save-failed', resolve, {once:true}));
  const saved = save('I1', first);
  await failed;
  check(!dialog.open && send().disabled, 'The outbox retries the saved words with the dialog closed.');
  check(error().hidden && words().value, 'A failed Send keeps the draft and goes again.');
  await saved;
  const sentRow = laterValues(other);
  await openRow(second, other, sentRow.evidence);
  if (!hasProducer) field('[name="recipient_id"][value="bob-staff"]').click();
  type('What does this step run?');
  const sent = save('Q1', second);
  await sentRow.come();
  check(!hasLaterValues(), 'Later values do not change a sent item.');
  await sent;
  document.querySelector('[data-owner-new]').click();
  dialog = document.querySelector('dialog[open]');
  await until(() => loading().hidden);
  check(evidence().hidden && !include().hidden && dialog.querySelector('[name="kind"]:checked').value === 'bug',
        'The page owner button still opens the page dialog without row evidence.');
  dialog.querySelector('[data-cancel]').click();
 } catch (failure) { failures.push(String(failure)); }
 await fetch('/results', {method: 'POST', body: JSON.stringify(failures)});
 parent.postMessage('finished', location.origin);
})();
"""


def row_evidence_page(*, has_producer: bool) -> bytes:
    captured = asdict(EVIDENCE)
    captured["memory"] = {
        "free_for_next_gib": EVIDENCE.memory.free_for_next_gib, "queue_cap_gib": EVIDENCE.memory.queue_cap_gib,
        "free_text": "17.9 GiB", "cap_text": "27.9 GiB",
        "segments": [{**asdict(segment), "text": text} for segment, text in zip(
            EVIDENCE.memory.segments, ("9.9 GiB", "30.0 GiB", "2.0 GiB", "8.0 GiB", "29.0 GiB"), strict=True)],
    }
    script = (ROW_EVIDENCE_PROBE.replace("__CAPTURE__", json.dumps(captured))
              .replace("__HAS_PRODUCER__", json.dumps(has_producer)))
    return fixture_page(1440, photo=False, script=script)


CAPTURE_TEXT = r"""
async function captureText(capture) {
 const bytes = Uint8Array.from(atob(capture.document_gzip), char => char.charCodeAt(0));
 const stream = new Blob([bytes]).stream().pipeThrough(new DecompressionStream('gzip'));
 return new Response(stream).text();
}
"""


BUG_PROBE = CAPTURE_TEXT + r"""
const failures = [];
const check = (value, description) => { if (!value) failures.push(description); };
const wire = [], fetchHTTP = window.fetch;
let holdCapture = __PHOTO__;
let releaseCapture, loseSend = false, previewPending = false, previewRequests = 0;
let resendGate = Promise.resolve(), releaseResend;
const saved = {id:'I1',key:'bug/owner/I1'};
window.fetch = async (path, options) => {
 if (!String(path).startsWith('/console/review/new-item')) return fetchHTTP(path, options);
 if (String(path).includes('capture_key=')) {
  previewRequests++;
  if (previewPending) {
   previewPending = false;
   return Response.json({}, {status:202});
  }
  return new Response(new Blob(['PNG'], {type:'image/png'}));
 }
 if (!options.body) return Response.json({token:'fixture',page_owner:'owner',recipients:[{id:'owner',name:'sdlc',proposal:true}]});
 const payload = JSON.parse(options.body);
 if (payload.discard_capture) return Response.json({});
 wire.push(payload);
 if (payload.page_capture) {
  if (!holdCapture) return Response.json({error:'No Firefox.'},{status:503});
  return new Promise(resolve => {
   releaseCapture = () => resolve(Response.json({capture_key:payload.capture_key}));
  });
 }
 if (loseSend) {
  loseSend = false;
  resendGate = new Promise(resolve => { releaseResend = resolve; });
  return Response.json({});
 }
 await resendGate;
 return Response.json(saved);
};
const dialog = document.querySelector('dialog');
const checkbox = dialog.querySelector('[name="include_page"]');
const words = dialog.querySelector('textarea');
const state = dialog.querySelector('[data-bug-page-state]');
const term = label => [...state.querySelectorAll('dt')].find(node => node.textContent === label);
const trigger = document.querySelector('[data-owner-new]');
const open = () => new Promise(resolve => {
 const recipients = dialog.querySelector('[data-recipients]');
 const observer = new MutationObserver(() => {
  if (recipients.querySelector('input:checked')) { observer.disconnect(); resolve(); }
 });
 observer.observe(recipients, {childList:true,subtree:true});
 trigger.click();
}).then(() => dialog.waitForPageSnapshotForTest());
const type = text => {
 words.value = text;
 words.dispatchEvent(new Event('input', {bubbles:true}));
};
const whenVisible = element => {
 if (!element.hidden) return Promise.resolve();
 return new Promise(resolve => {
  const observer = new MutationObserver(() => {
   if (!element.hidden) { observer.disconnect(); resolve(); }
  });
  observer.observe(element, {attributes:true, attributeFilter:['hidden']});
 });
};
// The window shows again after a reply without an item ID. The next Send of the same draft waits for finishResend.
const sendWithoutAnswer = () => new Promise(resolve => {
 const submit = dialog.querySelector('[type="submit"]'), close = dialog.querySelector('[data-close]');
 const observer = new MutationObserver(() => {
  if (!dialog.open || !submit.disabled || submit.textContent !== 'Sending…' || close.disabled) return;
  observer.disconnect();
  check(dialog.querySelector('.new-item-error').hidden, 'A reply without an item ID shows no error.');
  resolve();
 });
 observer.observe(dialog, {attributes:true, childList:true, subtree:true});
 loseSend = true;
 submit.click();
});
const finishResend = async () => {
 const created = new Promise(resolve => document.addEventListener('review-item-created', resolve, {once:true}));
 releaseResend();
 await created;
 check(!dialog.open, 'The repeated Send closes the dialog.');
};
const send = async () => {
 const created = new Promise(resolve => document.addEventListener('review-item-created', resolve, {once:true}));
 dialog.querySelector('[type="submit"]').click();
 const event = await created;
 check(!dialog.open && event.detail.id === 'I1', 'The Bug dialog closes and reports the saved ID.');
};
(async () => {
 try {
  const url = new URL(location.href);
  url.searchParams.set('view', 'queue');
  url.searchParams.set('detail', 'long-address-'.repeat(48));
  url.hash = 'show=open&owner=builds';
  history.replaceState(null, '', url);
  if (!__PHOTO__) {
   for (let index=0; index<21; index++) dispatchEvent(new ErrorEvent('error', {
    message:'Error '+index,filename:location.origin+'/review.js',lineno:9,colno:3}));
   dispatchEvent(new PromiseRejectionEvent('unhandledrejection', {promise:Promise.resolve(),reason:'Rejected'}));
   const table = document.createElement('table');
   table.style.cssText = 'width:100%;table-layout:fixed';
   for (let row=0; row<48; row++) {
    const line = table.insertRow();
    for (let cell=0; cell<16; cell++) line.insertCell().textContent = '😀'.repeat(240);
   }
   document.querySelector('main').append(table);
  }
  await open();
  check(!state.hidden && state.closest('[data-sent-details]').textContent.includes('Sent with your words'),
        'The Bug dialog lists the page facts with the evidence it sends.');
  check(dialog.querySelector('[data-kind="proposal"]').getClientRects().length > 0,
        'The owner dialog displays Proposal.');
  check(state.textContent.includes('Type All · Show Open · Owner builds'), 'The dialog shows the selected filters.');
  const address = term('Address').nextElementSibling;
  const addressStyle = getComputedStyle(address);
  check(address.textContent === location.href && address.title === location.href,
        'The Address cell keeps the full address in its text and title.');
  check(addressStyle.whiteSpace === 'nowrap' && addressStyle.overflowX === 'hidden' &&
        addressStyle.textOverflow === 'ellipsis' && address.scrollWidth > address.clientWidth,
        'The long Address stays on one line with an ellipsis.');
  check(state.querySelector('[data-visible-text]').textContent === 'Page data and visible text',
        'The Bug block lists page data and visible text.');
  check(state.textContent.includes('2.40 s') && state.textContent.includes('Could not load …/brain.'),
        'The dialog shows the render time and the notice.');
  const errorLines = term('Error lines')?.nextElementSibling;
  check(errorLines?.classList.contains('error-line') && errorLines.textContent === 'Could not load …/brain.',
        'Error lines shows the notice with the error style.');
  if (!__PHOTO__) {
   const scriptErrors = term('Script errors')?.nextElementSibling;
   check(scriptErrors?.classList.contains('error-line') && scriptErrors.textContent.includes('Rejected'),
         'Script errors shows the rejection with the error style.');
  }
  check(checkbox.checked && checkbox.labels[0].textContent.trim() === 'Include a screenshot',
        'The screenshot box is checked by default.');
  check(wire.length === 1 && (await captureText(wire[0].page_capture)).includes('Could not load …/brain.'),
        'Opening the Bug dialog starts the screenshot of the current page.');
  type('Review takes over two seconds with the builds filter. It also shows a load error.');
  if (__PHOTO__) {
   check(!dialog.querySelector('[type="submit"]').disabled && !dialog.querySelector('[data-taking]').hidden,
         'The capture is pending and Send is available.');
   const {x,y,width,height} = dialog.getBoundingClientRect();
   failures.push(JSON.stringify([x,y,width,height]));
  } else {
   checkbox.click();
   document.querySelector('.notice').textContent = 'A later notice.';
   await send();
   const post = wire[1], captured = post.page_state;
   check(wire.length === 2 && !post.capture_key && !captured.include_screenshot,
         'Unchecked Send omits the screenshot.');
   check(post.page === 'review' && captured.url === location.href && !('viewport' in captured),
         'The request includes the page and full address without a viewport.');
   check(captured.render_seconds === 2.4 && captured.notices.join() === 'Could not load …/brain.'
         && post.evidence.kind === 'page-data'
         && post.evidence.rows.some(row=>row.includes('Could not load …/brain.')),
         'The request uses the page facts and visible rows from when the dialog opened.');
   check(captured.script_errors.length === 20 && captured.script_errors[0].message === 'Error 2'
         && captured.script_errors[0].line === 9 && captured.script_errors[0].column === 3
         && captured.script_errors.at(-1).message === 'Rejected', 'The request keeps the last twenty script errors.');

   holdCapture = true;
   await open();
   type('Keep the visible rows when a capture takes too long.');
   if (dialog.querySelector('[type="submit"]').disabled) throw new Error('Send waited for the capture key.');
   await send();
   check(wire.length === 4 && wire[3].capture_key === wire[2].capture_key &&
         wire[3].capture_key.startsWith(wire[3].request_id) &&
         wire[3].defer_capture.document_gzip === wire[2].page_capture.document_gzip && wire[3].evidence.kind === 'page-data',
         'Send carries the draft capture key before the capture response arrives.');
   const evidence = wire[3].evidence;
   const bytes = new TextEncoder().encode(JSON.stringify(evidence)).length;
   check(bytes <= 64*1024 && evidence.rows.length < 48 &&
         evidence.rows.some(row=>row.includes('😀'.repeat(240))),
         'The fallback keeps complete rows within the UTF-8 byte budget.');
   window.dispatchEvent(new PageTransitionEvent('pagehide'));
   releaseCapture();
   check(!dialog.open && wire.length === 4, 'The page leaves without making an attachment request.');

   await open();
   type('Send the same Bug again after the Send response is lost.');
   await sendWithoutAnswer();
   const first = wire.at(-1);
   const scheduled = dialog.querySelector('[data-kind="scheduled"] input');
   scheduled.click();
   check(scheduled.disabled && !scheduled.checked &&
         dialog.querySelector('[name="kind"]:checked').value === 'bug',
         'A pending Bug prevents a change to Scheduled.');
   const beforePreview = previewRequests;
   previewPending = true;
   releaseCapture();
   await whenVisible(dialog.querySelector('[data-shot]'));
   check(previewRequests === beforePreview + 2, 'The dialog requests the preview again after a pending response.');
   await finishResend();
   const retry = wire.at(-1);
   check(JSON.stringify(retry) === JSON.stringify(first),
         'A preview that arrives after a lost response leaves the retry unchanged.');

   trigger.closest('[data-page-owner]').dataset.pageOwner = 'list';
   await open();
   check(!scheduled.disabled, 'Recovering the earlier Bug enables Scheduled.');
   dialog.querySelector('[name="kind"][value="investigation"]').click();
   type('Keep the pending screenshot after a lost List response.');
   await sendWithoutAnswer();
   const listFirst = wire.at(-1);
   check(words.readOnly && dialog.querySelector('[data-later-draft]').hidden,
         'A lost List response locks the submitted fields.');
   await finishResend();
   check(listFirst.request_id.startsWith('r6-') && listFirst.capture_key &&
         JSON.stringify(wire.at(-1)) === JSON.stringify(listFirst),
         'The List sends again with the original capture key and draft ID.');
   trigger.closest('[data-page-owner]').dataset.pageOwner = 'review';
   document.querySelector('.notice').remove();
   window.consoleScriptErrors.length = 0;
   await open();
   check(!term('Error lines') && !term('Script errors'),
         'A page with no errors omits both error rows.');
   checkbox.click();
   type('Send the page details without errors.');
   await send();
   const clean = wire.at(-1).page_state;
   check(Array.isArray(clean.notices) && clean.notices.length === 0 &&
         Array.isArray(clean.script_errors) && clean.script_errors.length === 0,
         'The request includes both empty error lists.');
  }
 } catch (error) {
  failures.push(String(error));
 }
 await fetchHTTP('/results', {method:'POST',body:JSON.stringify(failures)});
 parent.postMessage('finished',location.origin);
})();
"""


def bug_fixture_page(*, photo: bool = False, script: str = BUG_PROBE) -> bytes:
    probe = script.replace("__PHOTO__", json.dumps(photo))
    page = (f'<!doctype html><html lang="en" data-theme="dark"><head><meta charset="utf-8">'
            '<meta name="viewport" content="width=device-width, initial-scale=1"><title>Review</title>'
            f'{page_frame.PAGE_SCRIPT_ERRORS}<style>{console_theme.CSS}{page_frame.OWNER_STYLE.removeprefix("<style>").removesuffix("</style>")}'
            'main{width:min(1220px,calc(100% - 48px));margin:28px auto}.notice{color:var(--error)}</style></head><body>'
            '<main><div class="page-owner" data-page-owner="review"><span>sdlc</span>'
            f'<button data-owner-new aria-label="New item">{page_frame.icon_svg("message-circle-question")}</button></div>'
            '<h1>Review</h1><p data-page-status data-render-seconds="2.40">Live · render 2.40 s</p>'
            '<div role="group" aria-label="Type" data-filter-row="type"><button data-filter-value="all" aria-pressed="true">All <b>2</b></button></div>'
            '<div role="group" aria-label="Show" data-filter-row="show"><button data-filter-value="open" aria-pressed="true">Open</button></div>'
            '<div role="group" aria-label="Owner" data-filter-row="owner"><button data-filter-value="staff:builds" aria-pressed="true">builds</button></div>'
            '<p class="notice">Could not load …/brain.</p></main>'
            f'{new_item_dialog.render()}<script>{probe}</script></body></html>').encode()
    if script in (BUG_PROBE, LIVE_VIEW_PROBE):
        page = page.replace(b" return draft;", SNAPSHOT_READY_HOOK, 1)
    return page


LIVE_VIEW_PROBE = CAPTURE_TEXT + r"""
const failures = [];
const check = (value, description) => { if (!value) failures.push(description); };
const fetchHTTP = window.fetch, wire = [], pictures = [];
let late = false, hold, count, captures = 0, reads = 0;
// Keep the window in its Send after the outbox is empty.
const readJson = Response.prototype.json;
Response.prototype.json = async function() {
 const data = await readJson.call(this);
 if (data?.id && !late) await new Promise(resolve => setTimeout(resolve, 300));
 return data;
};

window.fetch = async (path, options = {}) => {
 if (path.startsWith('/console/save-picture?')) {
  pictures.push([new URL(path, location.href).searchParams.get('hold'),new TextDecoder().decode(options.body)]);
  return Response.json({result:'stored'});
 }
 if (path.includes('?capture_key=')) {
  // A busy server needs more time, then its first image fails.
  const status = [202, 404][reads++];
  return status ? Response.json({}, {status}) : new Response('snapshot', {headers:{'Content-Type':'image/png'}});
 }
 if (!options.body) return Response.json({token:'fixture',page_owner:'owner',recipients:[{id:'owner',name:'sdlc',proposal:true}]});
 const payload = JSON.parse(options.body);
 if (payload.discard_capture) return Response.json({});
 wire.push(payload);
 if (payload.page_capture && late) {
  return ++captures === 1 ? Response.json({error:'Busy.'}, {status:503}) : Response.json({capture_key:payload.capture_key});
 }
 if (payload.page_capture) return new Promise(() => {});
 hold = new Headers(options.headers).get('X-Undo-Request');
 count = new Headers(options.headers).get('X-Save-Pictures');
 return Response.json({id:'I1',key:'bug/owner/I1'});
};
const dialog = document.querySelector('#review-new-item');
const words = dialog.querySelector('textarea');
const send = dialog.querySelector('[type=submit]');
const open = async () => {
 document.querySelector('[data-owner-new]').click();
 for (let step = 0; step < 120 && !dialog.querySelector('[data-recipients] input:checked'); step++) {
  await new Promise(requestAnimationFrame);
 }
 await dialog.waitForPageSnapshotForTest();
};
(async () => {
 try {
  const main = document.querySelector('main');
  main.insertAdjacentHTML('beforeend', `
   <details id="question" open><summary>Question</summary>
   <div id="question-body" style="height:60px;overflow:auto">
   <div style="height:200px">Loaded question body</div><div style="height:260px">Last paragraph</div></div>
   <textarea id="answer"></textarea><input id="who"><input id="important" type="checkbox">
   <select id="state"><option>Open</option><option>Validating</option></select></details>
   <canvas id="drawing" width="20" height="10"></canvas><div style="height:1600px"></div>`);
  const field = selector => document.querySelector(selector);
  field('#answer').value = 'An unsent answer.';
  field('#who').value = 'Typed name';
  field('#important').checked = true;
  field('#state').selectedIndex = 1;
  field('#question-body').scrollTop = 150;
  field('#who').focus({preventScroll:true,focusVisible:true});
  const focusVisible = field('#who').matches(':focus-visible') ? 'visible' : 'hidden';
  field('#drawing').getContext('2d').fillRect(0, 0, 8, 10);
  const pixels = field('#drawing').toDataURL();
  scrollTo({top:240,behavior:'instant'});
  await open();
  check(wire.length === 1, 'Opening New item sends one live snapshot.');
  const snapshot = new DOMParser().parseFromString(await captureText(wire[0].page_capture), 'text/html');
  const copy = selector => snapshot.querySelector(selector);
  check(!copy('script,#review-new-item,[data-new-item-draft]'), 'The snapshot omits scripts and New item.');
  check(copy('#question[open]') && copy('#question-body').textContent.includes('Loaded question body'),
        'The snapshot keeps the loaded question open.');
  check(copy('#answer').value === 'An unsent answer.' && copy('#who').value === 'Typed name',
        'The snapshot keeps the typed text.');
  check(copy('#who').dataset.captureFocus === focusVisible, 'The snapshot records the focus state.');
  check(copy('#important').checked && copy('#state').value === 'Validating',
        'The snapshot keeps the selected values.');
  check(copy('html').dataset.captureScroll === '0 240' && copy('#question-body').dataset.captureScroll === '0 150',
        'The snapshot keeps the window and element scroll.');
  check(copy('img#drawing').getAttribute('src') === pixels, 'The snapshot keeps the canvas pixels.');
  dialog.querySelector('[data-cancel]').click();

  const large = document.createElement('div');
  large.hidden = true;
  large.textContent = 'A'.repeat(__CAPTURE_DOCUMENT_LIMIT__ + 1);
  main.append(large);
  await open();
  const fallback = dialog.querySelector('[data-fallback]');
  check(wire.length === 1 && !fallback.hidden && fallback.textContent === 'Screenshot unavailable.',
        'A snapshot over the limit shows the fallback message without sending the snapshot.');
  words.value = 'Send the page data.';
  words.dispatchEvent(new Event('input', {bubbles:true}));
  check(!send.disabled, 'Send is available after a snapshot exceeds the limit.');
  const settled = new Promise(resolve => document.addEventListener('review-item-created', resolve, {once:true}));
  send.click();
  for (let step = 0; step < 120 && wire.length < 2; step++) await new Promise(requestAnimationFrame);
  check(wire[1]?.evidence.kind === 'page-data' && wire[1].capture_key?.startsWith(wire[1].request_id) &&
        wire[1].defer_capture === null, 'Send keeps the page data and reports no copy for this draft.');
  await settled;
  while (saveOutbox.active.size) await new Promise(requestAnimationFrame);
  large.remove();
  late = true;
  const gate = Promise.withResolvers(), stream = Blob.prototype.stream;
  Blob.prototype.stream = function() {
   const bytes = stream.call(this);
   return bytes.pipeThrough(new TransformStream({async transform(chunk, controller) {
    await gate.promise;
    controller.enqueue(chunk);
   }}));
  };
  document.querySelector('[data-owner-new]').click();
  while (!dialog.querySelector('[data-recipients] input:checked')) await new Promise(requestAnimationFrame);
  words.value = 'Send before compression.';
  words.dispatchEvent(new Event('input', {bubbles:true}));
  const saved = new Promise(resolve => document.addEventListener('review-item-created', resolve, {once:true}));
  send.click();
  await saved;
  check(!dialog.open && wire[2]?.words === 'Send before compression.' && count === '1' && !pictures.length,
        'The words leave before compression finishes.');
  Blob.prototype.stream = stream;
  gate.resolve();
  while (saveOutbox.active.size) await new Promise(requestAnimationFrame);
  check(pictures.length === 1 && pictures[0][0] === hold && pictures[0][1] === 'snapshot',
        'The late screenshot joins the original send once.');
  check(captures === 3 && reads === 3, 'The page copy goes again until the server gives its image.');
 } catch (error) { failures.push(String(error)); }
 await fetchHTTP('/results', {method:'POST',body:JSON.stringify(failures)});
 parent.postMessage('finished',location.origin);
})();
"""


UNDO_PROBE = r"""
const failures = [];
const check = (value, description) => { if (!value) failures.push(description); };
const wire = [], fetchHTTP = window.fetch, host = window.top.document;
const outcome = __OUTCOME__, kind = __KIND__;
const linked = kind === 'question';
const held = '/send-hold/' + 'a'.repeat(24);
const saved = linked ? {id:'Q1',key:'question/owner/Q1'} : {id:'I1',key:'bug/owner/I1'};
const scheduled = kind === 'scheduled';
const report = outcome.startsWith('report-');
const builds = report || outcome === 'skipped-list';
if (scheduled) Object.assign(saved, {
 id:'L17', receipt:'Scheduled → builds. Producer: sdlc. List item 17.',
 readback:['Starts: Fri Jan 15 2027 13:00 PST', 'Repeats: Daily'], notice_warning:'The notice failed.'
});
else if (report) saved.list_number = 17;
if (outcome === 'report-receipt') Object.assign(saved, {
 list_owner:'builds', list_producer:'sdlc', list_url:'/console/studio.html#item=keeper%2FL17'
});
const filing = Promise.withResolvers(), confirmFiling = Promise.withResolvers();
let realSends = 0;
window.fetch = async (path, options = {}) => {
 path = String(path);
 if (path.startsWith('/console/save-picture?') || path.endsWith('/confirm')) return Response.json({});
 if (path === held + '/undo') return Response.json({outcome:'undone'});
 if (path === held) {
  realSends++;
  if (builds) {
   filing.resolve();
   await confirmFiling.promise;
  }
  if (outcome === 'failure' && realSends === 1) return Response.json({error:'The test send failed.'},{status:503});
  return Response.json(saved,{headers:{'X-Send-Hold-Outcome':'result'}});
 }
 if (!path.startsWith('/console/review/new-item')) return fetchHTTP(path, options);
 if (!options.body) return Response.json({token:'fixture',page_owner:'owner',recipients:[
  {id:'owner',name:'sdlc',proposal:true}, {id:'chosen',name:'chosen producer',proposal:true},
 ], ...(linked ? {page_assignee:'builds-owner',assignees:[{id:'builds-owner',name:'builds'}]} : {})});
 const payload = JSON.parse(options.body);
 // The screenshot stays pending, so the first Send keeps its item for a retry.
 if (payload.page_capture) return new Promise(() => {});
 if (payload.discard_capture) return Response.json({});
 wire.push([payload, new Headers(options.headers).get('X-Undo-Hold')]);
 if (wire.length === 1) return Response.json({hold:'a'.repeat(24),seconds:30},{status:202,headers:{'X-Send-Hold':'held'}});
 return Response.json(saved);
};
const dialog = document.querySelector('dialog');
const launch = document.querySelector('[data-owner-new]');
const words = dialog.querySelector('textarea'), error = dialog.querySelector('.new-item-error');
const send = dialog.querySelector('[type="submit"]');
const until = async (test, label) => {
 const end = performance.now() + 8000;
 while (!test()) {
  if (performance.now() > end) throw new Error(label);
  await new Promise(resolve => setTimeout(resolve, 20));
 }
};
const type = text => {
 words.value = text;
 words.dispatchEvent(new Event('input', {bubbles:true}));
};
(async () => {
 try {
  launch.click();
  await until(() => dialog.querySelector('[data-recipients] input:checked'), 'The dialog did not load its recipients.');
  dialog.querySelector('[name="kind"][value="'+kind+'"]').click();
  dialog.querySelector('[name="recipient_id"][value="chosen"]').click();
  type('The first words.');
  const input = new DataTransfer();
  const bytes = Uint8Array.from(atob('__PNG__'), character => character.charCodeAt(0));
  input.items.add(new File([bytes], 'pasted.png', {type:'image/png'}));
  const paste = new ClipboardEvent('paste', {cancelable:true});
  Object.defineProperty(paste, 'clipboardData', {value:input});
  words.dispatchEvent(paste);
  const image = dialog.querySelector('[data-previews] img')?.src;
  await until(() => !send.disabled, 'Send did not become available.');
  const events = [];
  for (const name of ['review-item-saved', 'review-item-created']) {
   document.addEventListener(name, event => events.push([name, event.detail.id, dialog.open]));
  }
  send.click();
  check(!dialog.open && document.activeElement === launch, 'Send closes the dialog and returns focus at once.');
  const toast = () => host.querySelector('[data-send-undo]');
  await until(() => toast()?.querySelector('button'), 'The Undo toast did not show.');
  const undoToast = toast();
  const toastVisible = () => toast() === undoToast && !undoToast.hidden &&
    undoToast.getClientRects().length > 0 && getComputedStyle(undoToast).opacity === '1';
  check(toast().querySelector('span').textContent === 'Sent to chosen producer.',
        'The toast names the selected recipient.');
  check(toast().querySelector('button').textContent === 'Undo', 'The toast offers Undo.');
  check(!dialog.open && toast().parentElement.parentElement === host.body && events.length === 0 && realSends === 0,
        'The page stays available while the send waits.');
  if (outcome === 'second-draft') {
   launch.click();
   const second = document.querySelector('dialog[open]');
   check(second && second !== dialog && !second.querySelector('textarea').value,
         'New item opens an empty second draft during the hold.');
   second.querySelector('textarea').value = 'Keep a separate second draft.';
   second.querySelector('[data-close]').click();
  }
  const undo = outcome.startsWith('undo') || outcome === 'second-draft';
  if (undo) toast().querySelector('button').click();
  else {
   const [hold] = undoToast.getAnimations();
   check(hold.effect.getTiming().duration === 30000, 'The toast uses the duration from the server.');
   if (builds) {
    hold.pause();
    hold.currentTime = 29000;
    const opacity = Number(getComputedStyle(undoToast).opacity);
    check(toast() === undoToast && !undoToast.hidden && opacity > 0 && opacity < .2 &&
          undoToast.querySelector('button')?.textContent === 'Undo',
          'The message fades during the hold and still offers Undo.');
   }
   hold.finish();
   if (builds) {
    await filing.promise;
    check(undoToast.hidden && !undoToast.querySelector('button') &&
          undoToast.querySelector('span').textContent === 'Sent to chosen producer.',
          'The message hides when the hold ends and the server still has no result.');
    confirmFiling.resolve();
   }
  }
  if (outcome === 'failure') {
   await until(() => events.length === 2, 'The failed read did not go again by itself.');
   check(!dialog.open && wire.length === 1 && realSends === 2 && !error.textContent,
         'The page reads the same hold again without a second Send or Undo.');
   return;
  }
  if (undo) {
    await until(() => dialog.open && !error.hidden && !send.disabled, 'The dialog did not reopen for editing.');
    check(error.textContent === 'Undone. Edit and send again.', 'The dialog shows the result above the draft.');
   check(words.value === 'The first words.' && dialog.querySelector('[name="kind"]:checked')?.value === kind &&
         dialog.querySelector('[name="recipient_id"]:checked')?.value === 'chosen',
         'The dialog restores the type, recipient and words.');
   if (!scheduled) check(image && dialog.querySelector('[data-previews] img')?.src === image, 'The dialog restores the pasted image.');
   if (!scheduled) check(dialog.querySelector('[name="include_page"]').checked && !dialog.querySelector('[data-capture-slot]').hidden,
         'The dialog restores the pending page capture.');
   check(!toast() && events.length === 0 && realSends === (undo ? 0 : 1),
         'The page sends no success event after Undo or failure.');
   if (outcome === 'second-draft') {
    dialog.querySelector('[data-close]').click();
    launch.click();
    check(document.querySelector('dialog[open] textarea')?.value === 'Keep a separate second draft.',
          'Undo restores the first draft and keeps the second draft separate.');
   }
   if (outcome !== 'undo-resend') return;
   type('The edited words.');
   send.click();
  }
  await until(() => events.length === 2, 'The successful Send did not report the saved item.');
  check(JSON.stringify(events) === JSON.stringify([
   ['review-item-saved', saved.id, false], ['review-item-created', saved.id, false]
  ]), 'Send closes the dialog before it reports the saved item.');
  if (builds) {
   check(wire[0][0].page === 'builds', 'Send uses the Builds page.');
   if (linked) check(wire[0][0].page_recipient === 'producer' && wire[0][0].assignee_id === 'builds-owner',
                     'The Question uses the producer route and the Builds assignee.');
  }
  if (report) {
   const receipt = scheduled ? [saved.receipt, ...saved.readback, saved.notice_warning].join('\n')
    : outcome === 'report-receipt' ? 'List item 17. Owner builds. Producer sdlc.' : 'List item 17.';
   check(toastVisible() && !undoToast.querySelector('button') && undoToast.querySelector('span').textContent === receipt,
         'The same toast shows the List receipt at full opacity.');
   const link = undoToast.querySelector('a');
   const destination = link && new URL(link.href);
   check(!scheduled && saved.list_url ? destination?.pathname === '/console/' &&
          destination.searchParams.get('page') === 'studio' &&
          destination.searchParams.get('at.studio') === saved.list_url && link.target === '_top' &&
          link.textContent === 'List item 17.' : !link, 'The verified receipt links to its Studio item.');
   const [fade] = undoToast.getAnimations();
   check(getComputedStyle(undoToast.querySelector('span')).whiteSpace === 'pre-line', 'The receipt keeps line breaks.');
   check(fade.effect.getTiming().duration === (scheduled ? 12000 : 3000), 'Each receipt line gets three seconds.');
   fade.finish();
   await until(() => !toast(), 'The List receipt did not fade.');
  } else check(!toast(), 'The Undo toast disappears.');
  if (undo) {
   check(wire.length === 2 && wire[0][0].words === 'The first words.' &&
         wire[1][0].words === 'The edited words.' && wire[1][1] === '1',
         'The Send after Undo posts the edited words.');
   check(wire[0][0].capture_key && wire[1][0].capture_key === wire[0][0].capture_key &&
         JSON.stringify(wire[1][0].defer_capture) === JSON.stringify(wire[0][0].defer_capture),
         'The Send after Undo uses the same page capture.');
  } else {
   check(wire.length === 1 && wire[0][0].kind === kind && wire[0][1] === '1', 'Send holds the selected type once.');
  }
 } catch (failure) {
  failures.push(String(failure));
 } finally {
  await fetchHTTP('/results', {method:'POST', body:JSON.stringify(failures)});
 }
})();
"""

LIST_RETRY_PROBE = r'''
const failures = [];
const check = (ok, description) => { if (!ok) failures.push(description); };
const dialog = document.querySelector('#review-new-item');
const words = dialog.querySelector('textarea'), error = dialog.querySelector('.new-item-error');
const send = dialog.querySelector('[type="submit"]'), shot = dialog.querySelector('[data-shot]');
const type = dialog.querySelector('[name="kind"][value="investigation"]');
const include = dialog.querySelector('[name="include_page"]');
const reloadAfterSend = __RELOAD_AFTER_SEND__, shippedPointer = __SHIPPED_POINTER__;
const shippedUnsent = __SHIPPED_UNSENT__, later = dialog.querySelector('[data-later-draft]');
const launch = document.querySelector('[data-owner-new]');
const scheduled = dialog.querySelector('[name="kind"][value="scheduled"]');
const firstKey = 'e'.repeat(32), readyKey = 'f'.repeat(32);
const probeKey = 'test-list-first-send', draftPrefix = 'console.list.pending-send.';
const draftKey = 'console.list.pending-send';
const restored = JSON.parse(sessionStorage.getItem(probeKey) || 'null');
function storeShippedPointer(id, value) {
 sessionStorage.removeItem(draftPrefix + id);
 sessionStorage.removeItem(draftPrefix + 'state.' + id);
 sessionStorage.setItem(draftKey, value);
}
history.replaceState(null, '', '/console/list.html' + location.search);
const posts = [], fetchHTTP = window.fetch;
let lostHold,count;
const transportFailure = new Promise(resolve => addEventListener('console-save-failed', resolve, {once:true}));
const pictureStarted = Promise.withResolvers();
window.fetch = async (path, options) => {
 if (!restored && shippedPointer && path.startsWith('/console/save-picture?')) {
  pictureStarted.resolve();
  return new Promise(() => {});
 }
 if (!reloadAfterSend && path.endsWith('?capture_key=' + firstKey)) {
  return fetchHTTP(path.replace(firstKey, readyKey), options);
 }
 if (path === '/console/review/new-item' && options?.method === 'POST') {
  const hold = new Headers(options.headers).get('X-Undo-Request');
  if (lostHold && hold === lostHold && !options.keepalive) {
   lostHold = null;
   throw new TypeError('The Send response was lost.');
  }
  const item = JSON.parse(options.body);
  if (!reloadAfterSend && item.page_capture && posts.length < 2) {
   return Response.json({capture_key:firstKey}, {status:202});
  }
  if (shippedUnsent && item.page_capture) return Response.json({error:'No Firefox.'}, {status:503});
  if (item.discard_capture) return Response.json({});
  if (item.request_id) {
   const header = new Headers(options.headers).get('X-Save-Pictures');
   if (header) count = header;
   posts.push(item);
   if (shippedUnsent && item.kind === 'scheduled') {
    if (!restored.scheduled) {
     lostHold = hold;
     throw new TypeError('The Scheduled reply was lost.');
    }
    return Response.json({id:'L1'});
   }
   if (!restored && posts.length === 1) {
    if (reloadAfterSend) {
     const response = await fetchHTTP(path, options);
     if (response.status !== 503) return response;
    }
    if (options.keepalive) lostHold = hold;
    throw new TypeError('The Send response was lost.');
   }
  }
 }
 return fetchHTTP(path, options);
};
function waitFor(test) {
 if (test()) return Promise.resolve();
 return new Promise((resolve, reject) => {
  const observer = new MutationObserver(() => {
   if (!test()) return;
   clearTimeout(deadline);
   observer.disconnect();
   resolve();
  });
  const deadline = setTimeout(() => {
   observer.disconnect();
   reject(new Error('The List draft did not reach the expected state.'));
  }, 8000);
  observer.observe(dialog, {attributes:true, childList:true, subtree:true});
 });
}
const sendFinished = () => send.form.getAttribute('aria-busy') === 'false' && !error.hidden;
async function checkTransportFailure() {
 await transportFailure;
 check(!dialog.open && error.hidden && words.disabled && send.textContent === 'Sending…' && send.disabled,
       'The outbox keeps the locked draft after a lost reply.');
}
// The page load sends a stored draft again by itself.
const sentByPageLoad = new Promise(resolve => document.addEventListener('review-item-created', resolve, {once:true}));
function editable() {
 return dialog.open && !words.disabled && !type.matches(':disabled') && !include.disabled &&
        !dialog.querySelector('[name="recipient_id"]:checked').matches(':disabled');
}
function enterWords(value) {
 words.value = value;
 words.dispatchEvent(new InputEvent('input', {bubbles:true}));
}
function pasteListImage() {
 const clipboard = new DataTransfer();
 clipboard.items.add(new File([Uint8Array.from(atob('__PNG__'), char => char.charCodeAt(0))], 'pasted.png',
                              {type:'image/png'}));
 const event = new ClipboardEvent('paste', {cancelable:true});
 Object.defineProperty(event, 'clipboardData', {value: clipboard});
 words.dispatchEvent(event);
}
async function checkSeparateScheduledDraft() {
 const pending = () => {
  const key = Object.keys(sessionStorage).find(key => key.startsWith(draftPrefix + 'r6-'));
  return key && {id: key.slice(draftPrefix.length), recipient: sessionStorage.getItem(key)};
 };
 const recipientsReady = () => !!dialog.querySelector('[name="recipient_id"]:checked');
 const waitForStep = (test, step) => waitFor(test).catch(() => { throw new Error(step); });
 const scheduleWords = 'Check the List. Start 2099-11-30T09:00Z.';
 if (!restored) {
  await waitForStep(recipientsReady, 'The first List form did not load its recipient.');
  type.click();
  dialog.querySelector('[name="recipient_id"]:checked').dispatchEvent(new Event('input', {bubbles:true}));
  const {id, recipient} = pending();
  check(/^r6-/.test(id) && !posts.length, 'Recipient selection stores a native draft before Send.');
  storeShippedPointer(id, JSON.stringify({id, recipient}));
  sessionStorage.setItem(probeKey, JSON.stringify({id, recipient}));
 } else if (!restored.scheduled) {
  await waitForStep(recipientsReady, 'The shipped draft did not restore its recipient.');
  type.click();
  enterWords('Keep the first List Send.');
  pasteListImage();
  check(!later.hidden && scheduled.disabled, 'The shipped pointer offers a separate draft.');
  later.click();
  check(scheduled.checked && !words.value, 'The separate Scheduled draft has its own fields.');
  enterWords(scheduleWords);
  dialog.querySelector('[data-cancel]').click();
  launch.click();
  await waitForStep(recipientsReady, 'The native draft did not reopen.');
  check(type.checked && words.value === 'Keep the first List Send.' &&
        dialog.querySelectorAll('[data-previews] img').length === 1, 'Reopen shows the native words and image.');
  later.click();
  check(scheduled.checked && words.value === scheduleWords && !send.disabled, 'The separate draft keeps its words.');
  send.click();
  await checkTransportFailure();
  check(posts.length === 1 && /^s1-/.test(posts[0].request_id) && posts[0].words === scheduleWords,
        'The first Scheduled Send uses a fresh ID.');
  check(pending()?.id === restored.id, 'The Scheduled Send keeps the shipped pointer.');
  sessionStorage.setItem(probeKey, JSON.stringify({...restored, scheduled:posts[0]}));
 } else {
  await sentByPageLoad;
  check(posts.length === 1 && JSON.stringify(posts[0]) === JSON.stringify(restored.scheduled) && !dialog.open,
        'The page load sends the same Scheduled draft and keeps the dialog closed.');
  check(pending()?.id === restored.id, 'The Scheduled Send after the reload keeps the shipped pointer.');
  launch.click();
  await waitForStep(recipientsReady, 'The native draft did not open after the Scheduled Send.');
  check(type.checked && words.value === 'Keep the first List Send.' &&
        dialog.querySelectorAll('[data-previews] img').length === 1, 'The Scheduled Send preserves the native words and image. ' +
        JSON.stringify([type.checked, words.value, dialog.querySelectorAll('[data-previews] img').length, error.textContent]));
  if (send.disabled) throw new Error('The native Send is disabled.');
  const saved = new Promise(resolve => dialog.addEventListener('review-item-created', resolve, {once:true}));
  send.click();
  await Promise.race([saved, waitForStep(sendFinished, 'The native Send did not finish.').then(() => { throw new Error(error.textContent); })]);
  check(posts.length === 2 && posts[1].request_id === restored.id && posts[1].recipient_id === restored.recipient,
        'The native Send still uses the shipped ID and recipient.');
  check(!pending(), 'The native confirmation clears the shipped pointer.');
  while(saveOutbox.active.size) await new Promise(requestAnimationFrame);
  return true;
 }
 if (failures.length) return true;
 location.reload();
 return false;
}
async function checkListRetry() {
  if (!restored) {
   type.click();
   enterWords('Keep the first List Send.');
   if (shippedPointer) {
    if (shippedPointer === 'id') {
     const put = IDBObjectStore.prototype.put;
     IDBObjectStore.prototype.put = function(value, key) {
      if (value.file) throw new Error('Cannot copy the draft file.');
      return put.call(this, value, key);
     };
    }
    pasteListImage();
   }
   const evidence = reloadAfterSend ? dialog.querySelector('[data-fallback]') : shot;
   await waitFor(() => !send.disabled && !evidence.hidden);
  } else if (!shippedPointer) {
   await sentByPageLoad;
   check(!dialog.open && posts.length === 1 && JSON.stringify(posts[0]) === JSON.stringify(restored),
         'The page load sends the stored draft again without the window.');
   check(sessionStorage.getItem(draftPrefix + restored.request_id) === null &&
         sessionStorage.getItem('console.new-item.submitted') === null, 'The receipt clears the stored draft.');
   return true;
  } else {
   const loading = dialog.querySelector('[data-recipients-loading]');
   await waitFor(() => loading.hidden);
   check(send.textContent === 'Send' && send.disabled && !words.value && !words.readOnly && !scheduled.disabled,
         'The filed draft opens as a fresh New item.');
   check(!posts.length && !sessionStorage.getItem(draftKey) &&
         sessionStorage.getItem(draftPrefix + restored.request_id) === null &&
         sessionStorage.getItem('console.new-item.submitted') === null,
         'The filed check clears the saved draft and makes no Send.');
   while(saveOutbox.active.size) await new Promise(requestAnimationFrame);
   return true;
  }
  if (send.disabled) throw new Error('Send is disabled.');
  send.click();
  await checkTransportFailure();
  if (reloadAfterSend && !failures.length) {
   sessionStorage.setItem(probeKey, JSON.stringify(posts[0]));
   if (shippedPointer) {
    check(posts[0].images.length === 0 && count === '1', 'The first Send declares one picture.');
    await sentByPageLoad;
    await pictureStarted.promise;
    check(saveOutbox.active.size===1, 'The picture still needs a receipt at reload.');
    sessionStorage.removeItem('console.new-item.submitted');
    const {request_id, recipient_id} = posts[0];
    storeShippedPointer(request_id, shippedPointer === 'id' ? request_id :
                        JSON.stringify({id: request_id, recipient: recipient_id}));
   }
   location.reload();
   return false;
  } else if (!reloadAfterSend && !failures.length) {
   const renew = dialog.querySelector('[data-renew-capture]');
   await waitFor(() => !renew.closest('[data-replace-capture]').hidden && !renew.disabled);
   check(words.readOnly && send.disabled, 'The Send pauses until the user chooses how to handle the expired screenshot.');
   renew.click();
   await waitFor(() => !send.disabled);
   const created = new Promise(resolve => document.addEventListener('review-item-created', resolve, {once:true}));
   send.click();
   const event = await Promise.race([
    created, waitFor(sendFinished).then(() => { throw new Error(error.textContent); })
   ]);
   check(event.detail.id === 'I1' && !dialog.open, 'The replacement screenshot saves one item.');
   check(posts.length === 3 && posts.every(item => item.request_id === posts[0].request_id),
         'Each Send uses the same draft ID.');
   check(posts[0].capture_key === firstKey && posts[1].capture_key === firstKey &&
         posts[2].capture_key.startsWith(posts[0].request_id) && posts[2].capture_key !== firstKey &&
         posts[2].defer_capture, 'The Send requests a new capture after the first one expires.');
   check(!sessionStorage.getItem(draftKey), 'A successful Send clears the draft ID.');
   check(sessionStorage.getItem(draftPrefix + posts[0].request_id) === null,
         'A successful Send clears the draft slot.');
  }
  return true;
}
(async () => {
 try {
  if (!(shippedUnsent ? restored?.scheduled : restored && !shippedPointer)) launch.click();
  if (!await (shippedUnsent ? checkSeparateScheduledDraft() : checkListRetry())) return;
 } catch (error) {
  failures.push(String(error));
 }
 sessionStorage.removeItem(probeKey);
 await fetchHTTP('/results', {method:'POST', body:JSON.stringify(failures)});
 parent.postMessage('finished', location.origin);
})();
'''


TWO_LIST_DRAFTS_PROBE = r"""
const failures = [], posts = [];
const fetchHTTP = window.fetch;
const prefix = 'console.list.pending-send.', probeKey = 'test-list-drafts';
const earlier = JSON.parse(sessionStorage.getItem(probeKey) || 'null');
const reads = [];
const endpoint = '/console/review/new-item';
const check = (ok, message) => { if (!ok) failures.push(message); };
window.fetch = async (path, options) => {
 if (path.startsWith('/send-hold/')) {
  if (path.endsWith('/confirm') || path.endsWith('/send')) return Response.json({});
  reads.push(path);
  return Response.json({id:'I1'},{headers:{'X-Send-Hold-Outcome':'result'}});
 }
 if (!path.startsWith(endpoint)) return fetchHTTP(path, options);
 if (!options?.body) return Response.json({token:'fixture',page_owner:'owner',recipients:[
  {id:'owner',name:'sdlc',proposal:true}, {id:'other',name:'producer',proposal:true},
 ]});
 const item = JSON.parse(options.body);
 if (!item.request_id) return Response.json({});
 posts.push(item);
 const hold = String(posts.length).repeat(24);
 return Response.json({hold,seconds:30},{status:202,headers:{'X-Send-Hold':'held'}});
};
async function waitFor(test) {
 const end = performance.now() + 8000;
 while (!test()) {
  if (performance.now() > end) throw new Error('The dialog or toast did not appear.');
  await new Promise(resolve => setTimeout(resolve, 20));
 }
}
async function send(words = '', select = '') {
 document.querySelector('[data-owner-new]').click();
 const dialog = document.querySelector('dialog[open]');
 await waitFor(() => dialog.querySelector('input[name=recipient_id]:checked'));
 const shown = dialog.querySelector('input[name=recipient_id]:checked').value;
 if (select) dialog.querySelector('input[name=recipient_id][value=' + select + ']').click();
 if (words) {
  if (dialog.querySelector('[name=include_page]').checked) dialog.querySelector('[name=include_page]').click();
  const field = dialog.querySelector('textarea');
  field.value = words;
  field.dispatchEvent(new InputEvent('input',{bubbles:true}));
 }
 const host = window.top.document;
 const existing = new Set(host.querySelectorAll('[data-send-undo]'));
 dialog.querySelector('[type=submit]').click();
 const freshToast = () => [...host.querySelectorAll('[data-send-undo]')].find(toast => !existing.has(toast));
 await waitFor(freshToast);
 return {item:posts.at(-1), shown, toast:freshToast()};
}
(async () => {
 try {
  if (!earlier) {
   const first = await send('The first draft.', 'other');
   const second = await send('The second draft.');
   check(first.item.request_id !== second.item.request_id, 'Concurrent sends use different draft IDs.');
   check(first.toast.querySelector('span').textContent === 'Sent to producer.' &&
         second.toast.querySelector('span').textContent === 'Sent to sdlc.', 'The first sends name their recipients.');
   check(sessionStorage.getItem(prefix + first.item.request_id) === 'other' &&
         sessionStorage.getItem(prefix + second.item.request_id) === 'owner',
         'Each send stores its own recovery slot.');
   if (!failures.length) {
    const stored = Object.keys(localStorage).filter(k => k.startsWith('console-save:'))
     .map(k => JSON.parse(localStorage.getItem(k)));
    check(posts.every(item => stored.some(entry => entry.body === JSON.stringify(item) &&
          entry.button === 'Send' && entry.item === item.words)),
          'The outbox keeps both payloads, button names and item names.');
    if (failures.length) throw new Error(failures[0]);
    sessionStorage.setItem(probeKey, JSON.stringify(posts));
    location.reload();
    return;
   }
  } else {
   let created = 0;
   document.addEventListener('review-item-created', () => { created++; });
   await waitFor(() => created === earlier.length);
   check(!document.querySelector('dialog[open]'), 'The page restores the drafts without the window.');
   check(!posts.length && !window.top.document.querySelector('[data-send-undo]'),
         'The dialog joins the outbox without another submission or Undo.');
   check(JSON.stringify(reads.sort()) === JSON.stringify(['/send-hold/'+'1'.repeat(24),'/send-hold/'+'2'.repeat(24)]),
         'Each original hold has one result reader.');
   check(earlier.every(item => sessionStorage.getItem(prefix + item.request_id) === null),
         'Each save removes its own recovery slot.');
  }
 } catch (error) { failures.push(String(error)); }
 sessionStorage.removeItem(probeKey);
 await fetchHTTP('/results',{method:'POST',body:JSON.stringify(failures)});
})();
"""


RECIPIENT_DRAFT_PROBE = r'''
const failures = [];
const check = (ok, description) => { if (!ok) failures.push(description); };
const dialog = document.querySelector('#review-new-item');
const send = dialog.querySelector('[type="submit"]'), words = dialog.querySelector('textarea');
const status = dialog.querySelector('[data-recipients-status]');
const loading = dialog.querySelector('[data-recipients-loading]');
const launch = document.querySelector('[data-owner-new]');
const include = dialog.querySelector('[name="include_page"]');
const selected = () => dialog.querySelector('[name="recipient_id"]:checked')?.value;
const alternate = () => dialog.querySelector('[name="recipient_id"][value="cargo-liner"]');
const selectType = kind => dialog.querySelector('[name="kind"][value="'+kind+'"]').click();
const scenario = __SCENARIO__, probeKey = 'test-recipient-draft';
const earlier = JSON.parse(sessionStorage.getItem(probeKey) || 'null');
const fetchHTTP = window.fetch;
let firstRequest;
if (scenario === 'reload') {
 window.fetch = (path, options) => {
  if (path === '/console/review/new-item' && options?.method === 'POST') {
   const item = JSON.parse(options.body);
   if (item.request_id) {
    if (!earlier) {
     firstRequest = item.request_id;
     return Promise.resolve(Response.json({}));
    }
    check(earlier.cleared ? item.request_id !== earlier.requestId : item.request_id === earlier.requestId,
          'The Send after a reload keeps the ID. A kind change creates a new ID.');
    if (!earlier.cleared) return Promise.resolve(Response.json({error:'The server refused this Send.'}, {status:409}));
   }
  }
  return fetchHTTP(path, options);
 };
}
function waitFor(test) {
 if (test()) return Promise.resolve();
 return new Promise(resolve => {
  const observer = new MutationObserver(() => { if (test()) { observer.disconnect(); resolve(); } });
  observer.observe(dialog, {attributes:true, childList:true, subtree:true});
 });
}
async function open() {
 launch.click();
 await waitFor(() => loading.hidden);
 if (include.checked) include.click();
}
const sendsAgain = () => dialog.open && send.textContent === 'Sending…' && !dialog.querySelector('[data-close]').disabled;
function checkEmpty() {
 check(!selected() && send.disabled && !status.hidden &&
       status.textContent === 'The recipient you chose is not available. Choose a recipient.',
       'The dialog asks for a recipient and disables Send.');
}
(async () => {
 try {
  if (!earlier || earlier.cleared) {
   await open();
   selectType('investigation');
   words.value = 'Keep the recipient for this draft.';
   words.dispatchEvent(new InputEvent('input', {bubbles:true}));
  }
  if (earlier?.cleared) {
   checkEmpty();
   check(!!alternate(), 'The recipient is available again after the reload.');
   if (!failures.length) {
    alternate().click();
    check(!send.disabled, 'An explicit recipient choice enables Send after reload.');
    if (!send.disabled) {
     send.click();
     await waitFor(() => send.form.getAttribute('aria-busy') === 'false');
     check(!dialog.open, 'The retained draft saves for the selected recipient.');
    }
   }
  } else if (earlier) {
   // The page load sends the draft again. The refusal shows the window.
   await waitFor(() => dialog.open && !words.readOnly && send.form.getAttribute('aria-busy') === 'false');
   check(selected() === 'cargo-liner' && words.value === 'Keep the recipient for this draft.',
         'A refusal after the reload restores the selected recipient and the words.');
   selectType('proposal');
   checkEmpty();
   selectType('investigation');
   checkEmpty();
   const draftKeys = Object.keys(sessionStorage).filter(key => /^console\.list\.pending-send\.r6-/.test(key));
   check(draftKeys.length === 1, 'Only the current draft can restore its recipient.');
   if (!failures.length) {
    sessionStorage.setItem(probeKey, JSON.stringify({...earlier, cleared:true}));
    location.reload();
    return;
   }
  } else {
   alternate().click();
   check(selected() === 'cargo-liner' && !send.disabled, 'The user selected a recipient before retirement or reload.');
   if (scenario === 'reopen') {
    dialog.requestClose();
    await fetch('/restart', {method:'POST'});
    await open();
    check(words.value === 'Keep the recipient for this draft.', 'Reopen preserves the unsent draft.');
    checkEmpty();
   } else {
    if (scenario === 'refresh') await fetch('/restart', {method:'POST'});
    send.click();
    await waitFor(() => scenario === 'reload' ? sendsAgain() : send.form.getAttribute('aria-busy') === 'false');
    if (scenario === 'refresh') {
     check(!alternate(), 'The refreshed options exclude the retired recipient.');
     checkEmpty();
    } else if (!failures.length) {
     if (!firstRequest) throw new Error('The dialog did not send the draft.');
     sessionStorage.setItem(probeKey, JSON.stringify({requestId:firstRequest}));
     location.reload();
     return;
    }
   }
  }
 } catch (error) {
  failures.push(String(error));
 }
 sessionStorage.removeItem(probeKey);
 await fetchHTTP('/results', {method:'POST', body:JSON.stringify(failures)});
 parent.postMessage('finished', location.origin);
})();
'''


@dataclass
class DialogFixture:
    root: Path
    results: list[str] = field(default_factory=list)
    posts: list[review_submissions.NewItemRequest] = field(default_factory=list)
    wire_posts: list[dict[str, object]] = field(default_factory=list)
    pictures: dict[tuple[str, str], tuple[str, int]] = field(default_factory=dict)
    uploaded: dict[tuple[str, int], list[tuple[str, bytes]]] = field(default_factory=dict)
    token: str = FORM_TOKEN
    filed_drafts: set[str] = field(default_factory=set)
    recipient_reads: int = 0
    completed: bool = False
    screenshot: new_item_dialog.PageScreenshot | new_item_dialog.NoPageScreenshot = new_item_dialog.NO_PAGE_SCREENSHOT
    reject_first_send: bool = True
    retire_recipient_on_restart: bool = False
    owner_reason: str = ""
    list_row_saved: bool = True
    route_from_staff: bool = False

    def __post_init__(self) -> None:
        self.root.mkdir(parents=True, exist_ok=True)
        _ = (self.root / "staff.json").write_text('{"schema": 2, "rows": []}\n')

    def environment(self) -> dict[str, str]:
        return {"SHOWRUNNER_STATE_DIR": str(self.root / "state"), "REVIEW_LINKS_ROOT": str(self.root / "review"),
                "XDG_STATE_HOME": str(self.root / "key-state"), "CONF_DIR": str(self.root / "config"),
                "STAFF_FILE": str(self.root / "staff.json")}


def capture_dialogs(fixtures: dict[int, DialogFixture], *, pages: dict[int, bytes] | None = None) -> None:
    for fixture in fixtures.values():
        for name in ("review_links.conf", "user_zone.conf"):
            _ = write_config_fixture(fixture.root / "config" / name)
    if pages is None:
        pages = {width: fixture_page(width, photo=False) for width in fixtures}
    documents = pages
    # The picture and the next item can arrive together. Both handlers change the process environment.
    environment_lock = threading.Lock()
    finished = threading.Event()

    def fixture_width(url: str) -> int | None:
        address = urlsplit(url)
        if address.path.startswith("/case/"):
            return int(address.path.removeprefix("/case/"))
        widths = parse_qs(address.query).get("width")
        return int(widths[0]) if widths else None

    outer = f"""<!doctype html><meta charset="utf-8">
    <style>body{{margin:0}}iframe{{display:block;border:0}}</style>
    <iframe title="Dialog probe"></iframe>
    <script>
    const widths={json.dumps(list(fixtures))}, frame=document.querySelector('iframe');
    let next=0;
    const load=()=>{{
      if(next===widths.length)return;
      const width=widths[next++];
      frame.width=width;frame.height=width<480?844:900;
      frame.src='/case/'+width+'?width='+width;
    }};
    addEventListener('message', event=>{{
      if(event.origin===location.origin && event.source===frame.contentWindow && event.data==='finished')load();
    }});
    load();
    </script>""".encode()

    class Handler(BaseHTTPRequestHandler):
        def response(self, status: int, content_type: str, body: bytes) -> None:
            self.send_response(status)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            _ = self.wfile.write(body)

        def send_json(self, status: int, body: object) -> None:
            self.response(status, "application/json", json.dumps(body).encode())

        def fixture(self) -> DialogFixture:
            width = fixture_width(self.headers["Referer"])
            assert width is not None
            return fixtures[width]

        def do_GET(self) -> None:
            address = urlsplit(self.path)
            if address.path == ENDPOINT:
                fixture = self.fixture()
                fields = parse_qs(address.query)
                if "request_id" in fields:
                    self.send_json(200, {"filed": fields["request_id"][0] in fixture.filed_drafts})
                    return
                if fields.get("capture_key") == [CAPTURE_KEY]:
                    image = fixture.screenshot
                    if isinstance(image, new_item_dialog.PageScreenshot):
                        self.response(200, "image/png", image.png)
                        return
                fixture.recipient_reads += 1
                if fixture.route_from_staff:
                    with environment_lock, patch.dict(os.environ, fixture.environment()):
                        page = fields.get("page", [""])[0]
                        routing = review_submissions.new_item_routing(
                            page, conf.read(fixture.root / "config" / "console.conf"), staff.snapshot())
                    self.send_json(200, {"token": fixture.token, **routing})
                    return
                recipients = RECIPIENTS
                if fixture.retire_recipient_on_restart and fixture.token == RESTARTED_TOKEN:
                    recipients = [row for row in RECIPIENTS if row["id"] != OTHER_RECIPIENT]
                self.send_json(200, {"token": fixture.token, "page_owner": OWNER,
                                     "page_owner_reason": fixture.owner_reason, "recipients": recipients})
            elif self.path == "/":
                self.response(200, "text/html; charset=utf-8", outer)
            elif address.path.startswith("/case/") or address.path == "/console/list.html":
                width = fixture_width(self.path)
                if width is None:
                    width = fixture_width(self.headers.get("Referer", ""))
                if width is not None and width in documents:
                    self.response(200, "text/html; charset=utf-8", documents[width])
                else:
                    self.response(404, "text/plain", b"Unknown fixture")
            else:
                self.response(404, "text/plain", b"Unknown fixture path")

        def do_POST(self) -> None:
            if self.path.startswith("/send-hold/") and self.path.endswith("/confirm"):
                self.send_json(200, {})
                return
            if self.path == "/restart":
                self.fixture().token = RESTARTED_TOKEN
                self.response(204, "text/plain", b"")
                return
            data = self.rfile.read(int(self.headers["Content-Length"]))
            if self.path == "/results":
                fixture = self.fixture()
                fixture.results.extend(cast(list[str], json.loads(data)))
                fixture.completed = True
                self.response(204, "text/plain", b"")
                if all(case.completed for case in fixtures.values()):
                    finished.set()
                return
            if self.path.startswith("/console/save-picture?"):
                fixture = self.fixture()
                query = parse_qs(urlsplit(self.path).query)
                target, number = fixture.pictures[query["hold"][0], query["number"][0]]
                with (environment_lock, patch.dict(os.environ, fixture.environment()), patch.object(Path, "home", return_value=fixture.root),
                      patch.object(review_submissions, "_identify_image", side_effect=identify_fixture_image)):
                    path = review_submissions.save_picture_bytes(self.headers.get_content_type(), data)
                    review_submissions.attach_picture(new_item_dialog.read_submission_key(target), number, path)
                    fixture.uploaded.setdefault((target, number), []).append((query["name"][0], data))
                self.send_json(200, {"result": "stored"})
                return
            if self.path != ENDPOINT:
                self.response(404, "text/plain", b"Unknown fixture path")
                return
            if self.headers["Content-Type"] != "application/json":
                self.send_json(400, {"reason": "The request must use JSON."})
                return
            fixture = self.fixture()
            fields = cast(dict[str, object], json.loads(data))
            if "discard_capture" in fields:
                self.send_json(200, {})
                return
            if "page_capture" in fields:
                if isinstance(fixture.screenshot, new_item_dialog.PageScreenshot):
                    self.send_json(202, {"capture_key": CAPTURE_KEY})
                else:
                    self.send_json(503, {"error": "No Firefox."})
                return
            fixture.wire_posts.append(fields)
            if fields.get("token") != fixture.token:
                self.send_json(403, {"code": "stale_token", "error": "The New item token expired. Try Send again."})
                return
            try:
                request = review_submissions.read_request(fields)
                fixture.posts.append(request)
                image = fixture.screenshot if fields.get("capture_key") == CAPTURE_KEY else new_item_dialog.NO_PAGE_SCREENSHOT
                intent: new_item_dialog.SubmissionCaptureIntent = new_item_dialog.NoDeferredCapture.ABSENT
                if "defer_capture" in fields:
                    key = new_item_dialog.read_capture_key(fields["capture_key"])
                    value = fields["defer_capture"]
                    capture_limits = new_item_dialog.LivePageCaptureLimits(1_000_000, 4_000_000, 4096, 2160)
                    capture = (new_item_dialog.read_live_page_capture(cast(object, value), limits=capture_limits).request
                               if isinstance(value, dict) and "document_gzip" in value
                               else new_item_dialog.read_page_capture(cast(object, value), limits=capture_limits))
                    intent = new_item_dialog.DeferredCaptureIntent(key, request.request_id, capture)
                with (environment_lock, patch.dict(os.environ, fixture.environment()),
                      patch.object(Path, "home", return_value=fixture.root)):
                    item = review_submissions.submit(
                        request, screenshot=image, capture_intent=intent,
                        capture_requested=request.page == "list" and "capture_key" in fields and "defer_capture" not in fields)
                    if (isinstance(intent, new_item_dialog.DeferredCaptureIntent)
                            and isinstance(intent.request, new_item_dialog.PageCaptureRequest)
                            and isinstance(fixture.screenshot, new_item_dialog.PageScreenshot)):
                        _ = review_submissions.attach_submission_screenshot(
                            new_item_dialog.read_submission_key(item.key), fixture.screenshot)
            except new_item_dialog.SubmissionScreenshotExpired as error:
                self.send_json(409, {"code": "screenshot_expired", "error": str(error)})
                return
            except record_store.SubmissionConflict as error:
                self.send_json(error.status, {"reason": str(error)})
                return
            except (OSError, ValueError) as error:
                self.send_json(400, {"reason": str(error)})
                return
            fixture.filed_drafts.add(request.request_id)
            if fixture.reject_first_send and len(fixture.posts) == 1:
                self.send_json(503, {"error": "Fixture rejected the first send."})
                return
            receipt: dict[str, object] = {"id": item.id, "version": "fixture-version"}
            if request.page == "list" and fixture.list_row_saved:
                receipt["list_number"] = 1
            if isinstance(item, review_submissions.EditedSubmission):
                self.send_json(409, {**receipt, "code": "already_filed"})
                return
            if count := self.headers.get("X-Save-Pictures"):
                for number in range(1, int(count) + 1):
                    fixture.pictures[self.headers["X-Undo-Request"], str(number)] = item.key, number
            self.send_json(201, {**receipt, "key": item.key, "state": "Waiting"})

        @override
        def log_message(self, format: str, *args: object) -> None:
            pass

    with accepting_console_text(), ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
        thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True)
        thread.start()
        try:
            firefox_until_complete(f"http://127.0.0.1:{server.server_port}/", finished,
                                   window_size=(1440, 900), timeout=75)
        except AssertionError as error:
            missing = [width for width, fixture in fixtures.items() if not fixture.completed]
            error.add_note(f"Firefox did not report results for dialog widths {missing}.")
            raise
        finally:
            server.shutdown()
            thread.join(1)


class NewItemDialogTests(unittest.TestCase):
    @override
    def setUp(self) -> None:
        configuration = Path(self.enterContext(tempfile.TemporaryDirectory()))
        _ = write_config_fixture(configuration / "review_links.conf")
        _ = write_config_fixture(configuration / "user_zone.conf")
        write_workflow_fixture(configuration)
        _ = cast(object, self.enterContext(patch.dict(os.environ, {"CONF_DIR": str(configuration)})))

    def test_saved_item_and_image_limits_use_the_machine_key(self) -> None:
        _ = write_config_fixture(
            conf.path("review_links"),
            "# whole: 1..2\nnew_item.max_images=2\n"
            + "# whole: 1..\nnew_item.max_images.testhost=3\n"
            + "# whole: 1..101\nnew_item.max_image_bytes=101\n"
            + "# whole: 1..202\nnew_item.max_image_bytes.testhost=199\n"
            + "# whole: 1..2\nnew_item.max_page_rows=2\n"
            + "# whole: 1..\nnew_item.max_page_rows.testhost=3\n")
        evidence = new_item_dialog.PageDataEvidence("Fixture page", (("One",), ("Two",), ("Three",)))
        fields = new_item_dialog.evidence_fields(evidence)
        with patch.object(conf, "local_host_key_name", return_value="testhost"):
            live = new_item_dialog.read_new_item_limits()
            self.assertEqual((live.images, live.image_bytes), (3, 199))
            saved = new_item_dialog.read_saved_item_limits()
            self.assertEqual((saved.images, saved.image_bytes), (3, 202))
            self.assertEqual(new_item_dialog.read_stored_image_byte_limit(), 202)
            self.assertEqual(new_item_dialog.read_evidence(fields), evidence)
        with patch.object(conf, "local_host_key_name", return_value="otherhost"):
            self.assertEqual(new_item_dialog.read_saved_item_limits().images, 2)
            self.assertEqual(new_item_dialog.read_stored_image_byte_limit(), 101)
            with self.assertRaises(record_store.SubmissionError):
                _ = new_item_dialog.read_evidence(fields)

    def test_new_item_uses_a_machine_value_without_a_limit_line(self) -> None:
        _ = write_config_fixture(conf.path("review_links"),
                                 "# whole: 1..20\nnew_item.max_images=10\nnew_item.max_images.natedev=50\n")
        with patch.object(conf, "local_host_key_name", return_value="natedev"):
            self.assertEqual(new_item_dialog.read_new_item_limits().images, 50)
            self.assertEqual(new_item_dialog.read_saved_item_limits().images, 50)
        with patch.object(conf, "local_host_key_name", return_value="otherhost"):
            self.assertEqual(new_item_dialog.read_new_item_limits().images, 10)
            self.assertEqual(new_item_dialog.read_saved_item_limits().images, 20)

    @unittest.skipUnless(shutil.which("firefox"), "Firefox is required for dialog behavior")
    def test_change_opens_one_assignee_menu_with_none_first(self) -> None:
        self.check_assignee_choice("menu")

    @unittest.skipUnless(shutil.which("firefox"), "Firefox is required for dialog behavior")
    def test_other_studio_personnel_is_the_last_menu_choice(self) -> None:
        self.check_assignee_choice("other-menu")

    @unittest.skipUnless(shutil.which("firefox"), "Firefox is required for dialog behavior")
    def test_other_studio_personnel_lists_chips_in_name_order(self) -> None:
        self.check_assignee_choice("other-chips")

    @unittest.skipUnless(shutil.which("firefox"), "Firefox is required for dialog behavior")
    def test_other_studio_personnel_selects_an_assignee_in_one_click(self) -> None:
        self.check_assignee_choice("other-selection")

    @unittest.skipUnless(shutil.which("firefox"), "Firefox is required for dialog behavior")
    def test_enter_applies_the_focused_assignee(self) -> None:
        self.check_assignee_choice("other-enter")

    @unittest.skipUnless(shutil.which("firefox"), "Firefox is required for dialog behavior")
    def test_personnel_keeps_the_selected_chip_visible_after_resize(self) -> None:
        self.check_assignee_choice("other-resize")

    @unittest.skipUnless(shutil.which("firefox"), "Firefox is required for dialog behavior")
    def test_personnel_keeps_the_focused_chip_visible_after_resize(self) -> None:
        self.check_assignee_choice("other-focus-resize")

    @unittest.skipUnless(shutil.which("firefox"), "Firefox is required for dialog behavior")
    def test_assignee_menu_closes_when_focus_leaves(self) -> None:
        self.check_assignee_choice("menu-focus")

    @unittest.skipUnless(shutil.which("firefox"), "Firefox is required for dialog behavior")
    def test_assignee_menu_fits_a_short_viewport(self) -> None:
        self.check_assignee_choice("menu-fit")

    @unittest.skipUnless(shutil.which("firefox"), "Firefox is required for dialog behavior")
    def test_assignee_menu_follows_the_dialog_when_width_changes(self) -> None:
        self.check_assignee_choice("menu-width")

    @unittest.skipUnless(shutil.which("firefox"), "Firefox is required for dialog behavior")
    def test_closing_assignee_menu_with_change_returns_focus(self) -> None:
        self.check_assignee_choice("menu-toggle")

    @unittest.skipUnless(shutil.which("firefox"), "Firefox is required for dialog behavior")
    def test_assignee_menu_fits_when_the_route_row_grows(self) -> None:
        self.check_assignee_choice("menu-grow")

    @unittest.skipUnless(shutil.which("firefox"), "Firefox is required for dialog behavior")
    def test_none_assignee_is_first_and_sends_null(self) -> None:
        self.check_assignee_choice("none")

    @unittest.skipUnless(shutil.which("firefox"), "Firefox is required for dialog behavior")
    def test_builds_assignee_stays_selected_with_none_available(self) -> None:
        self.check_assignee_choice("default")

    @unittest.skipUnless(shutil.which("firefox"), "Firefox is required for dialog behavior")
    def test_none_assignee_stays_selected_when_the_producer_changes(self) -> None:
        self.check_assignee_choice("producer")

    @unittest.skipUnless(shutil.which("firefox"), "Firefox is required for dialog behavior")
    def test_reload_restores_unsent_fields_and_send_clears_them(self) -> None:
        self.check_assignee_choice("edit-send")

    @unittest.skipUnless(shutil.which("firefox"), "Firefox is required for dialog behavior")
    def test_cancel_keeps_an_unsent_draft_across_reload(self) -> None:
        self.check_assignee_choice("edit-cancel")

    @unittest.skipUnless(shutil.which("firefox"), "Firefox is required for dialog behavior")
    def test_none_assignee_survives_a_reload_during_the_repeated_send(self) -> None:
        self.check_assignee_choice("retry")

    @unittest.skipUnless(shutil.which("firefox"), "Firefox is required for dialog behavior")
    def test_cancel_is_off_until_a_repeated_send_has_its_answer(self) -> None:
        probe = r"""
const actualFetch = window.fetch;
const dialog = document.querySelector('#review-new-item');
const launch = document.querySelector('[data-owner-new]');
const draftKey = 'console.new-item.submitted', requestId = 'r6-' + 'a'.repeat(32);
const pointer = 'console.list.pending-send.' + requestId;
const button = dialog.querySelector('[type="submit"]');
const words = dialog.querySelector('textarea');
const loading = dialog.querySelector('[data-recipients-loading]');
const failures = [];
let lookups = 0, posts = 0, answer = false;
window.fetch = (url, options) => {
 if (url.startsWith('/console/save-picture?')) return Promise.resolve(Response.json({result:'stored'}));
 if (url.endsWith('/confirm')) return Promise.resolve(Response.json({}));
 if (url.startsWith('/send-hold/')) return Promise.resolve(Response.json({code:'draft_pending'},
  {status:409,headers:{'X-Send-Hold-Outcome':'result'}}));
 const id = new URL(url, location.href).searchParams.get('request_id');
 if (url.startsWith('/console/review/new-item') && id === requestId) {
  lookups++;
  return Promise.resolve(Response.json({filed:false}));
 }
 if (url.startsWith('/console/review/new-item') && options?.method === 'POST') {
  if (JSON.parse(options.body).request_id && ++posts === 1) {
   const hold = new Headers(options.headers).get('X-Undo-Request');
   return Promise.resolve(Response.json({hold,seconds:0},{status:202,headers:{'X-Send-Hold':'held'}}));
  }
  return Promise.resolve(answer ? Response.json({id:'Q1'}) : Response.json({}, {status:503}));
 }
 if (url.startsWith('/console/review/new-item')) return Promise.resolve(Response.json({
  token:'fixture', recipients:[{id:'morty',name:'morty',proposal:true}], page_owner:'morty'
 }));
 return actualFetch(url, options);
};
async function open() {
 launch.click();
 if (loading.hidden) return;
 await new Promise(resolve => {
  const observer = new MutationObserver(() => {
   if (loading.hidden) { observer.disconnect(); resolve(); }
  });
  observer.observe(loading, {attributes:true});
 });
}
(async () => {
 try {
  sessionStorage.setItem(pointer, 'morty');
  sessionStorage.setItem('console.list.pending-send.state.' + requestId, 'true');
  const file = new File(['picture'], 'draft.png', {type:'image/png'});
  const pictures = saveOutbox.describe([file], 100);
  const key = pictures[0].id;
  await saveOutbox.draftTransaction('readwrite', store=>store.put({file},key));
  const stored = () => saveOutbox.draftTransaction('readonly', store=>store.get(key));
  sessionStorage.setItem(draftKey, JSON.stringify({mode:'live', pictures, payload:{
   request_id:requestId, kind:'question', recipient_id:'morty', page:'list', words:'Keep these words.'
  }}));
  await open();
  const cancel = dialog.querySelector('[data-cancel]');
  const end = performance.now()+8000;
  while (posts < 2 && performance.now()<end) await new Promise(resolve => setTimeout(resolve, 20));
  if (posts < 2) throw new Error('The send did not repeat.');
  if (lookups !== 1 || button.textContent !== 'Sending…' || !button.disabled || !dialog.open ||
      !words.readOnly || words.value !== 'Keep these words.')
   throw new Error('The unfiled draft must go again by itself with the submitted words.');
  if (!dialog.querySelector('.new-item-error').hidden || !dialog.querySelector('[data-later-draft]').hidden ||
      !cancel.disabled || !cancel.getClientRects().length)
   throw new Error('Cancel must be off, and the window must show no error.');
  if (await (await stored())?.file.text() !== 'picture') throw new Error('A held refusal lost the picture.');
  cancel.click();
  if (!dialog.open || sessionStorage.getItem(draftKey) === null) throw new Error('Cancel must do nothing during a Send.');
  dialog.querySelector('[data-close]').click();
  const sent = posts;
  if (dialog.open) throw new Error('Close must hide the window.');
  answer = true;
  const cleared = () => sessionStorage.getItem(draftKey) === null && sessionStorage.getItem(pointer) === null;
  const last = performance.now()+8000;
  while (!cleared() && performance.now()<last) await new Promise(resolve => setTimeout(resolve, 20));
  if (posts <= sent || !cleared()) throw new Error('The hidden window must send until the answer comes.');
  // The picture goes to the server after the answer.
  while (await stored() && performance.now()<last) await new Promise(resolve => setTimeout(resolve, 20));
  if (await stored()) throw new Error('The saved picture stayed in the browser.');
  const total = posts;
  await open();
  if (button.textContent !== 'Send' || words.value || cancel.disabled || lookups !== 1 || posts !== total)
   throw new Error('The next window must show a fresh draft with Cancel on.');
 } catch (error) {
  failures.push(String(error));
 }
 await actualFetch('/results', {method:'POST', body:JSON.stringify(failures)});
})();
"""
        page = bug_fixture_page(script=probe).replace(b'data-page-owner="review"', b'data-page-owner="list"')
        self.assertEqual(firefox_probe_results(page), [[]])

    @unittest.skipUnless(shutil.which("firefox"), "Firefox is required for dialog behavior")
    def test_undo_keeps_none_selected(self) -> None:
        self.check_assignee_choice("undo")

    def check_assignee_choice(self, scenario: str) -> None:
        probe = r"""
const scenario = __SCENARIO__, nativeFetch = window.fetch;
const draftKey = 'console.new-item.submitted';
const submitted = JSON.parse(sessionStorage.getItem(draftKey));
const recovering = scenario === 'retry' && Boolean(submitted);
frameElement.width = 1440;
frameElement.height = 900;
const dialog = document.querySelector('#review-new-item');
const trigger = document.querySelector('[data-owner-new]');
const route = dialog.querySelector('[data-route]');
const change = route.querySelector('[data-route-change]');
const menu = route.querySelector('[data-assignees]');
const other = menu.querySelector('[data-other-assignees]');
const personnel = menu.querySelector('[data-assignee-personnel]');
const send = dialog.querySelector('[type="submit"]');
const words = dialog.querySelector('textarea');
const separate = dialog.querySelector('[data-later-draft]');
const assignees = () => [...menu.querySelectorAll('[name="assignee_id"]')];
const checked = () => assignees().find(input => input.checked);
const routeEnd = () => route.querySelector('[data-route-assignee]').textContent;
const posts = [];
const hold = 'a'.repeat(24), toast = () => window.top.document.querySelector('[data-send-undo] button');
const check = (ok, message) => { if (!ok) throw new Error(message); };
const focusResize = scenario === 'other-focus-resize';
const longRoster = focusResize || scenario === 'other-resize';
const buildName = scenario === 'menu-grow' ? 'Release package owners'
                : longRoster ? 'studio builds' : 'builds';
const crew = longRoster ? Array.from({length:42}, (_, index) => {
 const id = (index < 36 ? 'crew-' : 'visual-') + String(index + 1).padStart(2, '0');
 return {id, name:id};
}) : [];
const observe = (test, message, root = dialog) => new Promise((resolve, reject) => {
 const ready = () => {
  if (!test()) return;
  clearTimeout(deadline);
  observer.disconnect();
  resolve();
 };
 const observer = new MutationObserver(ready);
 const deadline = setTimeout(() => {
  observer.disconnect();
  reject(new Error(message));
 }, 8000);
 observer.observe(root, {attributes:true, childList:true, subtree:true});
 ready();
});
window.fetch = (path, options) => {
 if (path === '/send-hold/' + hold + '/undo') return Promise.resolve(Response.json({outcome:'undone'}));
 if (String(path).startsWith('/send-hold/')) return Promise.resolve(Response.json({}));
 if (!String(path).startsWith('/console/review/new-item')) return nativeFetch(path, options);
 if (!options.body) return Promise.resolve(Response.json({
  token:recovering ? 'fresh' : 'first', page_owner:'dwight', page_assignee:recovering ? 'tests' : 'builds',
  recipients:[{id:'dwight',name:scenario === 'menu-grow' ? 'Bo' : 'dwight',proposal:true},
   {id:'release',name:'release',proposal:true}],
  assignees:[{id:'builds',name:buildName}, {id:'tests',name:'tests'},
   ...(scenario.startsWith('other-') ? [{id:'accounts',name:'Accounts'}] : []), ...crew],
 }));
 const payload = JSON.parse(options.body);
 if (payload.page_capture) return Promise.resolve(Response.json({}, {status:503}));
 if (payload.discard_capture) return Promise.resolve(Response.json({}));
 posts.push(payload);
 if (scenario === 'undo' && posts.length === 1) {
  return Promise.resolve(Response.json({hold,seconds:30},{status:202,headers:{'X-Send-Hold':'held'}}));
 }
 if (scenario === 'retry' && !recovering) {
  return Promise.resolve(Response.json({}));
 }
 return Promise.resolve(Response.json({id:'I1',key:'investigation/dwight/I1'}));
};
const choose = input => {
 if (menu.hidden) change.click();
 check(!menu.hidden && input.getClientRects().length, 'Change must show the assignee option.');
 input.click();
 check(menu.hidden && change.getAttribute('aria-expanded') === 'false', 'Selection must close the menu.');
};
const chooseChip = id => {
 if (menu.hidden) change.click();
 other.click();
 const chip = personnel.querySelector(`button[value="${id}"]`);
 check(chip && !personnel.hidden, 'The chip list must show the assignee.');
 chip.click();
 check(menu.hidden && routeEnd() === chip.textContent, 'The chip must set the assignee and close the list.');
};
(async () => {
 const failures = [];
 try {
  if (recovering) {
   // The page load sends the stored draft again.
   await new Promise(resolve => document.addEventListener('review-item-created', resolve, {once:true}));
   check(!dialog.open && posts.length === 1 && posts[0].assignee_id === null && posts[0].recipient_id === 'dwight',
         'The repeated Send must keep None and the producer.');
   check(posts[0].request_id === submitted.payload.request_id && posts[0].token === 'fresh',
         'The repeated Send must keep the draft ID and use the current token.');
   await nativeFetch('/results', {method:'POST', body:JSON.stringify(failures)});
   return;
  }
  const editing = scenario.startsWith('edit-');
  const reloaded = editing && sessionStorage.getItem('reload-edit');
  if (!reloaded || scenario === 'edit-cancel') trigger.click();
  await observe(() => !route.hidden, 'The route did not open.');
  const [none, builds] = assignees();
  if (editing) {
   const fields = send.form.elements;
   const text = '  Keep my draft.\nSecond line.  ';
   if (!reloaded) {
    dialog.querySelector('[name="kind"][value="enhancement"]').click();
    dialog.querySelector('[name="recipient_id"][value="release"]').click();
    choose(none);
    dialog.querySelector('[name="mockup"][value="none"]').click();
    if (fields.include_page.checked) fields.include_page.click();
    words.value = text;
    words.dispatchEvent(new InputEvent('input', {bubbles:true}));
    if (scenario === 'edit-cancel') {
     dialog.querySelector('[data-cancel]').click();
     check(!dialog.open && !posts.length, 'Cancel must close the dialog without sending.');
    }
    sessionStorage.setItem('reload-edit', 'yes');
    location.reload();
    return;
   }
   check(dialog.open && !words.readOnly && words.value === text && !send.disabled, 'Restore the editable words.');
   check(fields.kind.value === 'enhancement' && fields.mockup.value === 'none' && !fields.include_page.checked,
         'Restore the type, mockup and screenshot choices.');
   check(checked() === none && fields.recipient_id.value === 'release', 'Restore the producer and assignee.');
   if (scenario === 'edit-send') {
    const created = new Promise(resolve => document.addEventListener('review-item-created', resolve, {once:true}));
    send.click();
    await created;
    check(posts.length === 1 && posts[0].words === text, 'Send the restored words once.');
   } else {
    words.value = '';
    words.dispatchEvent(new InputEvent('input', {bubbles:true}));
    dialog.querySelector('[data-cancel]').click();
    check(!posts.length, 'Cancel must send nothing.');
   }
   trigger.click();
   await observe(() => !route.hidden, 'The fresh dialog did not open.');
   check(!words.value && fields.kind.value === 'bug' && checked()?.value === 'builds', 'Open a fresh draft.');
   await nativeFetch('/results', {method:'POST', body:JSON.stringify(failures)});
   return;
  }
  {
   check(menu.hidden && assignees().every(input => !input.getClientRects().length),
         'The assignee options must start hidden.');
   change.click();
   check(!menu.hidden && change.getAttribute('aria-expanded') === 'true', 'Change must open the assignee menu.');
   check(none.value === '' && none.labels[0].textContent === 'None',
         'The first menu choice must offer None.');
   check(checked() === builds && builds.value === 'builds', 'Builds must stay selected at open.');
   check(routeEnd() === builds.labels[0].textContent,
         'The route must show the page default.');
   if (scenario === 'other-menu') {
    const style = getComputedStyle(menu);
    check(style.borderTopWidth === '1px' && style.borderTopStyle === 'solid' && style.paddingTop === '4px',
          'The assignee menu must have a border and padding.');
    const labels = [...menu.querySelectorAll('label,button')].filter(row => row.getClientRects().length);
    check(labels.map(row => row.textContent).join(',') === 'None,builds,Other studio personnel',
          'The menu must show None, builds, and Other studio personnel in that order.');
    await nativeFetch('/results', {method:'POST', body:JSON.stringify(failures)});
    return;
   }
   if (scenario === 'other-enter') {
    chooseChip('accounts');
    change.click();
    none.focus({preventScroll:true});
    check(document.activeElement === none && !checked() && routeEnd() === 'Accounts',
          'Focus must move to None before it applies.');
    const enter = new KeyboardEvent('keydown', {key:'Enter',bubbles:true,cancelable:true});
    none.dispatchEvent(enter);
    check(enter.defaultPrevented && menu.hidden && dialog.open && document.activeElement === change,
          'Enter must close the menu and return focus to Change.');
    check(checked() === none && routeEnd() === 'dwight assigns it', 'Enter must apply the focused choice.');
   }
   if (longRoster) {
    other.click();
    await new Promise(resolve => requestAnimationFrame(() => requestAnimationFrame(resolve)));
    const chips = [...personnel.querySelectorAll('button')];
    const selected = personnel.querySelector('[aria-pressed="true"]');
    const fullyVisible = (chip, margin = 1) => {
     const row = chip.getBoundingClientRect(), box = menu.getBoundingClientRect();
     const top = box.top + menu.clientTop;
     return row.top >= top - margin && row.bottom <= top + menu.clientHeight + margin &&
            document.elementFromPoint(row.left + row.width / 2, row.top + row.height / 2) === chip;
    };
    check(chips.length === 47 && chips.indexOf(selected) >= 36 && selected.value === 'builds',
          'The long list must select the page role near the end.');
    check(menu.scrollHeight > menu.clientHeight && menu.scrollTop > 0 && fullyVisible(selected, 2),
          'The long list must scroll the selected chip into view on open.');
    const focused = focusResize ? chips[0] : selected;
    if (focusResize) {
     focused.focus();
     check(document.activeElement === focused && fullyVisible(focused) && !fullyVisible(selected),
           'Focus must move to a chip near the start of the list.');
    }
    const resize = async height => {
     const resized = new Promise(resolve => addEventListener('resize', resolve, {once:true}));
     frameElement.height = height;
     await resized;
     await new Promise(resolve => requestAnimationFrame(() => requestAnimationFrame(resolve)));
    };
    const oldHeight = menu.clientHeight;
    await resize(480);
    check(menu.clientHeight < oldHeight, 'The shorter viewport must reduce the chip box height.');
    check(!menu.hidden && document.activeElement === focused && fullyVisible(focused),
          'The focused chip must stay fully visible after the resize.');
    if (focusResize) {
     menu.focus({preventScroll:true});
     check(document.activeElement === menu && !fullyVisible(selected),
           'Focus must move to the box while the selected chip is out of view.');
     await resize(550);
     check(!menu.hidden && document.activeElement === menu && fullyVisible(selected),
           'The resize must reveal the selected chip when no chip has focus.');
    }
    await nativeFetch('/results', {method:'POST', body:JSON.stringify(failures)});
    return;
   }
   if (scenario === 'other-chips' || scenario === 'other-selection') {
    check(other && personnel?.hidden, 'Other studio personnel must open a separate chip list.');
    if (scenario === 'other-chips') choose(none);
    if (menu.hidden) change.click();
    other.click();
    const chips = [...personnel.querySelectorAll('button')];
    check(!personnel.hidden && !other.getClientRects().length &&
          chips.map(chip => chip.textContent).join(',') === 'Accounts,builds,dwight,release,tests',
          'The chip list must show all the staff in alphabetical order.');
    const pageRole = chips[1];
    check(chips.filter(chip => chip.getAttribute('aria-pressed') === 'true').length === 1 &&
          pageRole.getAttribute('aria-pressed') === 'true' && document.activeElement === pageRole,
          'The page role must start selected and focused.');
    if (scenario === 'other-chips') {
     const resized = new Promise(resolve => addEventListener('resize', resolve, {once:true}));
     frameElement.height = 480;
     await resized;
     await new Promise(resolve => requestAnimationFrame(() => requestAnimationFrame(resolve)));
     const body = dialog.querySelector('.new-item-body').getBoundingClientRect();
     const box = menu.getBoundingClientRect();
     check(!menu.hidden && box.top >= body.top && box.bottom <= body.bottom && chips.every(chip => {
      const row = chip.getBoundingClientRect();
      const hit = document.elementFromPoint(row.left + row.width / 2, row.top + row.height / 2);
      return row.top >= box.top && row.bottom <= box.bottom && chip.contains(hit);
     }), 'The chip list must keep every choice reachable at 480 px.');
     const escape = new KeyboardEvent('keydown', {key:'Escape',bubbles:true,cancelable:true});
     pageRole.dispatchEvent(escape);
     check(escape.defaultPrevented && menu.hidden && dialog.open && document.activeElement === change &&
           routeEnd() === 'dwight assigns it', 'Escape must close the chip list without selecting the page role.');
     change.click();
     other.click();
     const focused = document.activeElement;
     words.focus();
     if (!document.hasFocus())
      focused.dispatchEvent(new FocusEvent('focusout', {bubbles:true,relatedTarget:words}));
     check(menu.hidden && document.activeElement === words, 'The chip list must close when focus leaves it.');
     await nativeFetch('/results', {method:'POST', body:JSON.stringify(failures)});
     return;
    }
    chips[3].click();
    check(personnel.hidden && menu.hidden && dialog.open && document.activeElement === change &&
          routeEnd() === 'release',
          'One click must select release and return to the New item dialog.');
    change.click();
    check(!menu.hidden && !checked() && document.activeElement === other,
          'Change must focus Other studio personnel when the assignee has no menu radio.');
    other.dispatchEvent(new KeyboardEvent('keydown', {key:'Escape',bubbles:true,cancelable:true}));
   }
   if (scenario === 'menu-focus') {
    const moveFocus = target => {
     const previous = document.activeElement;
     target.focus();
     // Firefox screenshot mode moves focus without sending focus events.
     if (!document.hasFocus())
      previous.dispatchEvent(new FocusEvent('focusout', {bubbles:true,relatedTarget:target}));
    };
    moveFocus(words);
    check(menu.hidden && change.getAttribute('aria-expanded') === 'false' && document.activeElement === words,
          'Leaving the menu must close it and keep focus on the words field.');
    change.click();
    moveFocus(change);
    check(menu.hidden && document.activeElement === change, 'Moving focus back to Change must close the menu.');
    change.click();
    const escape = new KeyboardEvent('keydown', {key:'Escape',bubbles:true,cancelable:true});
    checked().dispatchEvent(escape);
    check(escape.defaultPrevented && menu.hidden && dialog.open && document.activeElement === change,
          'Escape must close only the open menu and return focus to Change.');
    await nativeFetch('/results', {method:'POST', body:JSON.stringify(failures)});
    return;
   }
   if (scenario === 'menu-toggle') {
    check(document.activeElement === builds, 'Opening the menu must focus the selected radio.');
    change.dispatchEvent(new MouseEvent('mousedown', {bubbles:true,cancelable:true,button:0}));
    change.click();
    check(menu.hidden && dialog.open && document.activeElement === change,
          'Closing the menu with Change must return focus to Change.');
    await nativeFetch('/results', {method:'POST', body:JSON.stringify(failures)});
    return;
   }
   if (scenario === 'menu-grow') {
    const body = dialog.querySelector('.new-item-body'), assignment = change.parentElement;
    assignment.style.maxWidth = '180px';
    choose(none);
    change.click();
    const menuHeight = menu.getBoundingClientRect().height;
    change.click();
    const resized = new Promise(resolve => addEventListener('resize', resolve, {once:true}));
    frameElement.height = 480;
    await resized;
    await new Promise(resolve => requestAnimationFrame(() => requestAnimationFrame(resolve)));
    const bounds = body.getBoundingClientRect();
    body.scrollTop += assignment.getBoundingClientRect().bottom + 18 + menuHeight - bounds.bottom;
    change.click();
    const before = assignment.getBoundingClientRect();
    const initialMenu = menu.getBoundingClientRect();
    check(!menu.hidden && initialMenu.top >= before.bottom && initialMenu.bottom <= bounds.bottom,
          `The menu must fit below Change before the route grows. Room below: ${bounds.bottom - before.bottom}.`);
    const oldBodyHeight = body.clientHeight, oldScroll = body.scrollTop;
    // Apply the radio change that an arrow key makes.
    builds.checked = true;
    builds.focus({preventScroll:true});
    builds.dispatchEvent(new Event('input', {bubbles:true}));
    await new Promise(resolve => requestAnimationFrame(() => requestAnimationFrame(resolve)));
    const after = assignment.getBoundingClientRect(), box = menu.getBoundingClientRect();
    check(after.height > before.height && checked() === builds && document.activeElement === builds &&
          body.clientHeight === oldBodyHeight && body.scrollTop === oldScroll,
          `The assignment row must wrap without moving the dialog body. Row: ${before.height} to ${after.height}. ` +
          `Body: ${oldBodyHeight} to ${body.clientHeight}. Scroll: ${oldScroll} to ${body.scrollTop}. ` +
          `Selected: ${checked()?.value}. Focus: ${document.activeElement.value}.`);
    check(!menu.hidden && box.top >= bounds.top && box.bottom <= bounds.bottom,
          'The open menu must fit after the route row grows.');
    const clipped = [...assignees().map(input => input.labels[0]), other].filter(choice => {
     const row = choice.getBoundingClientRect();
     const target = document.elementFromPoint(row.left + row.width / 2, row.top + row.height / 2);
     return row.top < box.top || row.bottom > box.bottom || !choice.contains(target);
    }).map(choice => choice.textContent);
    check(!clipped.length, `The menu clips ${clipped.join(', ')} after the route row grows.` +
          ` Menu height: ${box.height}/${menuHeight}. Room above: ${after.top - bounds.top}.`);
    await nativeFetch('/results', {method:'POST', body:JSON.stringify(failures)});
    return;
   }
   if (scenario === 'menu-fit') {
    choose(none);
    change.click();
    const body = dialog.querySelector('.new-item-body'), originalScroll = body.scrollTop;
    const resized = new Promise(resolve => addEventListener('resize', resolve, {once:true}));
    frameElement.height = 480;
    await resized;
    await new Promise(resolve => requestAnimationFrame(() => requestAnimationFrame(resolve)));
    const bounds = body.getBoundingClientRect(), box = menu.getBoundingClientRect();
    check(innerHeight === 480 && body.scrollTop === originalScroll && !menu.hidden,
          'The open menu must stay open at 480 px without scrolling the dialog.');
    check(box.height > 0 && box.top >= bounds.top && box.bottom <= bounds.bottom,
          'The whole menu must fit inside the dialog body.');
    check([...assignees().map(input => input.labels[0]), other].every(choice => {
     const row = choice.getBoundingClientRect();
     const target = document.elementFromPoint(row.left + row.width / 2, row.top + row.height / 2);
     return row.top >= box.top && row.bottom <= box.bottom && choice.contains(target);
    }), 'All three choices must be visible and reachable.');
    await nativeFetch('/results', {method:'POST', body:JSON.stringify(failures)});
    return;
   }
   if (scenario === 'menu-width') {
    choose(none);
    change.click();
    const body = dialog.querySelector('.new-item-body');
    const bodyWidth = body.offsetWidth, dialogLeft = dialog.getBoundingClientRect().left;
    const menuOffset = () => change.getBoundingClientRect().right - menu.getBoundingClientRect().right;
    const originalOffset = menuOffset();
    const resized = new Promise(resolve => addEventListener('resize', resolve, {once:true}));
    frameElement.width = 1120;
    await resized;
    await new Promise(resolve => requestAnimationFrame(() => requestAnimationFrame(resolve)));
    check(innerWidth === 1120 && innerHeight === 900 && body.offsetWidth === bodyWidth &&
          dialog.getBoundingClientRect().left < dialogLeft, 'The dialog must move without changing width.');
    const checkMenuPosition = () => {
     check(!menu.hidden && Math.abs(menuOffset() - originalOffset) < 1 &&
           menu.getBoundingClientRect().right <= dialog.getBoundingClientRect().right,
           'The open menu must follow Change and stay within the dialog.');
    };
    checkMenuPosition();
    const resizedLeft = dialog.getBoundingClientRect().left;
    dialog.style.insetInlineStart = '48px';
    check(dialog.getBoundingClientRect().left !== resizedLeft, 'The dialog must move again at the same window size.');
    checkMenuPosition();
    await nativeFetch('/results', {method:'POST', body:JSON.stringify(failures)});
    return;
   }
   if (scenario === 'menu') {
    check(change.getAttribute('aria-controls') === menu.id && menu.closest('.route-assignment') === change.parentElement,
          'Change must control the menu beside the route end.');
    check(assignees().map(input => input.labels[0].textContent).join() === 'None,builds',
          'None must come before the page role.');
    check(dialog.querySelectorAll('[name="assignee_id"]').length === assignees().length &&
          !menu.querySelector('.new-item-chip'), 'All assignee choices must be in one menu.');
    check(document.activeElement === builds, 'Change must focus the selected assignee.');
    check(menu.getBoundingClientRect().top >= change.getBoundingClientRect().bottom,
          'The menu must open below Change.');
    builds.dispatchEvent(new KeyboardEvent('keydown', {key:'Escape',bubbles:true,cancelable:true}));
    check(menu.hidden && dialog.open && document.activeElement === change,
          'Escape must close the menu and return focus to Change.');
    await nativeFetch('/results', {method:'POST', body:JSON.stringify(failures)});
    return;
   }
   if (scenario === 'none') chooseChip('tests');
   if (!['default', 'other-selection', 'other-enter'].includes(scenario)) {
    choose(none);
    check(checked() === none && routeEnd() === 'dwight assigns it',
          'None must clear the assignee and show the producer route.');
   }
   if (scenario === 'producer') {
    dialog.querySelector('[name="recipient_id"][value="release"]').click();
    check(checked() === none && routeEnd() === 'release assigns it',
          'The new producer must keep None.');
   }
   const include = dialog.querySelector('[name="include_page"]');
   if (include.checked) include.click();
   words.value = 'Check the Builds queue.';
   words.dispatchEvent(new InputEvent('input', {bubbles:true}));
  }
  const created = new Promise(resolve => document.addEventListener('review-item-created', resolve, {once:true}));
  check(!send.disabled, 'Send must be available.');
  send.click();
  if (scenario === 'retry') {
   await observe(() => dialog.open && send.textContent === 'Sending…' && !dialog.querySelector('[data-close]').disabled,
                 'The Send without an item ID did not wait to go again.');
   const stored = JSON.parse(sessionStorage.getItem(draftKey));
   check(stored.payload.assignee_id === null && posts[0].assignee_id === null,
         'The saved draft and first Send must use null.');
   check(separate.hidden && checked() === none, 'The repeated Send must keep None and hide separate editing.');
   location.reload();
   return;
  }
  if (scenario === 'undo') {
   await observe(toast, 'The Undo button did not appear.', window.top.document.body);
   check(!dialog.open && posts.length === 1 && posts[0].assignee_id === null,
         'The held Send must carry None.');
   toast().click();
   await observe(() => dialog.open && !send.disabled, 'Undo did not restore the draft.');
   change.click();
   check(!menu.hidden && checked() === none && routeEnd() === 'dwight assigns it',
         'Undo must restore None in the assignee menu and route.');
   change.click();
   send.click();
  }
  await created;
  check(posts.length === (scenario === 'undo' ? 2 : 1) &&
        posts.every(post => post.assignee_id === ({default:'builds', 'other-selection':'release'}[scenario] ?? null)),
        'Send must use the assignee shown in the route.');
  check(posts[0].recipient_id === (scenario === 'producer' ? 'release' : 'dwight'), 'Send must use the selected producer.');
 } catch (error) {
  failures.push(String(error));
 }
 await nativeFetch('/results', {method:'POST', body:JSON.stringify(failures)});
})();
"""
        page = bug_fixture_page(script=probe.replace("__SCENARIO__", json.dumps(scenario))).replace(
            b'data-page-owner="review"', b'data-page-owner="builds"')
        self.assertEqual(firefox_probe_results(page, window_size=(1480, 940)), [[]])

    @unittest.skipUnless(shutil.which("firefox"), "Firefox is required for dialog behavior")
    def test_producer_route_and_assignee_change_in_the_browser(self) -> None:
        script = r"""
const failures = [], check = (ok, message) => { if (!ok) failures.push(message); };
const list = __LIST__, nativeFetch = window.fetch;
const dialog = document.querySelector('dialog'), route = dialog.querySelector('[data-route]');
const trigger = document.querySelector('[data-owner-new]'), send = dialog.querySelector('[type="submit"]');
const words = dialog.querySelector('textarea'), hint = dialog.querySelector('[data-producer-hint]');
const change = route.querySelector('[data-route-change]');
const text = name => route.querySelector('[data-route-' + name + ']').textContent;
const posts = [];
if (list) trigger.closest('[data-page-owner]').dataset.pageOwner = 'list';
window.fetch = (path, options) => {
 if (!String(path).startsWith('/console/review/new-item')) return nativeFetch(path, options);
 if (!options.body) {
  check(options.headers['X-New-Item-Route'] === 'producer', 'The dialog asks for producer routes.');
  return Promise.resolve(Response.json({
   token:'fixture', page_owner:list ? '' : 'dwight', page_assignee:list ? '' : 'spacetime',
   page_owner_reason:list ? '' : 'dwight is the producer of spacetime, the owner of this page.',
   recipients:[{id:'bob',name:'bob',proposal:true},{id:'dwight',name:'dwight',proposal:true}],
   assignees:[{id:'spacetime',name:'spacetime'},{id:'fps',name:'fps'}],
  }));
 }
 const payload = JSON.parse(options.body);
 if (payload.page_capture) return Promise.resolve(Response.json({}, {status:503}));
 if (payload.discard_capture) return Promise.resolve(Response.json({}));
 posts.push(payload);
 return Promise.resolve(Response.json({id:'I1',key:'investigation/dwight/I1'}));
};
(async () => {
 try {
  const opened = new Promise(resolve => {
   const observer = new MutationObserver(() => {
    if (!route.hidden) { observer.disconnect(); resolve(); }
   });
   observer.observe(route, {attributes:true});
  });
  trigger.click();
  await opened;
  words.value = 'Check the rows.';
  words.dispatchEvent(new Event('input', {bubbles:true}));
  check([...dialog.querySelectorAll('[data-recipients] input')].map(input => input.value).join() === 'bob,dwight',
        'To shows only producers.');
  const steps = route.querySelector('.route-steps');
  check(!steps.querySelector('[data-route-producer]') && !steps.textContent.includes('tracks it'),
        'The route omits the producer step and its label.');
  check(steps.children.length === 3 && steps.firstElementChild.textContent === 'You' &&
        steps.children[1].matches('svg') && steps.lastElementChild.contains(change),
        'The route has one arrow from You to the assignee and Change.');
  if (list) {
   dialog.querySelector('[data-kind="investigation"] input').click();
   check(text('assignee') === 'The producer assigns it', 'The List has no default route.');
   check(send.disabled && !hint.hidden && hint.textContent === 'Pick a producer', 'The List requires a producer.');
   send.click();
   check(posts.length === 0, 'A disabled Send makes no request.');
   dialog.querySelector('[name="recipient_id"][value="dwight"]').click();
   check(!send.disabled && hint.hidden, 'The producer enables Send.');
   change.click();
   const menu = route.querySelector('[data-assignees]');
   check([...menu.querySelectorAll('label')].map(label => label.textContent).join() === 'None',
         'The List has no page role in the menu.');
   menu.querySelector('[data-other-assignees]').click();
   const personnel = menu.querySelector('[data-assignee-personnel]');
   check(!personnel.hidden && !personnel.querySelector('[aria-pressed="true"]'),
         'The List opens the chip list without a selected page role.');
   document.activeElement.dispatchEvent(new KeyboardEvent('keydown', {key:'Escape',bubbles:true,cancelable:true}));
   check(menu.hidden && text('assignee') === 'dwight assigns it', 'Escape keeps the List assignee empty.');
  } else {
   check(dialog.querySelector('[name="recipient_id"]:checked').value === 'dwight' && text('assignee') === 'spacetime',
         'The page sets the producer and assignee.');
   check(!route.querySelector('p'), 'Where it goes shows no sentence below the route.');
   const mockup = dialog.querySelector('[data-mockup]'), hint = mockup.querySelector('p');
   check(!mockup.hidden && dialog.querySelector('[name="mockup"]:checked').value === 'first' &&
         getComputedStyle(hint).display !== 'none', 'A Bug shows Mockup first and its hint.');
   dialog.querySelector('[name="mockup"][value="none"]').click();
   check(getComputedStyle(hint).display === 'none', 'No mockup hides the hint.');
   check(!dialog.querySelector('[data-kind="enhancement"]').hidden, 'The dialog still shows Enhancement.');
   const menu = route.querySelector('[data-assignees]');
   check(menu.hidden, 'The assignee menu starts closed.');
   change.click();
   check(!menu.hidden && change.getAttribute('aria-expanded') === 'true', 'Change opens the assignee menu.');
   menu.querySelector('[data-other-assignees]').click();
   menu.querySelector('[data-assignee-personnel] button[value="fps"]').click();
   check(menu.hidden && text('assignee') === 'fps', 'The new assignee appears in the route.');
   check(dialog.querySelector('[name="recipient_id"]:checked').value === 'dwight', 'The producer stays selected.');
  }
  const saved = new Promise(resolve => document.addEventListener('review-item-created', resolve, {once:true}));
  send.click();
  await saved;
  check(posts.length === 1 && posts[0].page_recipient === 'producer' && posts[0].recipient_id === 'dwight' &&
        posts[0].assignee_id === (list ? null : 'fps'), 'Send carries the producer and assignee.');
  check(list ? dialog.querySelector('[data-mockup]').hidden && !('mockup_first' in posts[0])
             : posts[0].mockup_first === false, 'Send carries the mockup choice of a Bug only.');
 } catch (error) {
  failures.push(String(error));
 }
 await nativeFetch('/results', {method:'POST', body:JSON.stringify(failures)});
})();
"""
        for page in ("review", "list"):
            with self.subTest(page=page):
                probe = script.replace("__LIST__", json.dumps(page == "list"))
                self.assertEqual(firefox_probe_results(bug_fixture_page(script=probe)), [[]])

    def test_submission_metadata_never_supplies_a_reply_proof(self) -> None:
        token = reply_tokens.RawReplyToken("a" * 43)
        proof = reply_tokens.LegacyReplyProof(reply_tokens.digest(token))
        details = new_item_dialog.ReviewSubmission(
            "fixture", "b" * 64, new_item_dialog.NoEvidence(), (), reply_proof=proof)
        fields = new_item_dialog.stored_submission(details)
        self.assertFalse("reply_token_sha256" in fields)
        self.assertFalse("reply_proof" in fields)
        fields["reply_token"] = token
        fields["reply_token_sha256"] = proof.sha256
        restored = new_item_dialog.read_submission(fields)
        self.assertFalse(new_item_dialog.matches_reply_reference(restored, token))
        self.assertTrue(new_item_dialog.matches_reply_reference(restored.with_reply_proof(proof), token))

    def test_legacy_reply_token_has_the_same_digest_as_the_stored_proof(self) -> None:
        token = reply_tokens.RawReplyToken("a" * 43)
        proof = reply_tokens.LegacyReplyProof(reply_tokens.digest(token))
        details = new_item_dialog.ReviewSubmission(
            "fixture", "b" * 64, new_item_dialog.NoEvidence(), (), reply_proof=proof)
        fields = new_item_dialog.stored_submission(details)
        self.assertNotIn(token, json.dumps(fields))
        for name, value in (("reply_token", token), ("reply_token_sha256", proof.sha256)):
            with self.subTest(field=name):
                remaining, moved, count = reply_proofs.extract_submission({**fields, name: value})
                self.assertEqual((remaining, moved, count), (fields, proof, 1))
                restored = new_item_dialog.read_submission(remaining).with_reply_proof(moved)
                self.assertEqual(restored, details)
                self.assertTrue(new_item_dialog.matches_reply_reference(restored, token))
                self.assertFalse(new_item_dialog.matches_reply_reference(restored, "b" * 43))

    @unittest.skipUnless(shutil.which("firefox"), "Firefox is required for dialog behavior")
    def test_list_send_reports_when_only_the_review_item_is_saved(self) -> None:
        self.check_list_send_without_row()

    @unittest.skipUnless(shutil.which("firefox"), "Firefox is required for dialog behavior")
    def test_list_send_shows_the_studio_receipt_with_or_without_an_attachment_warning(self) -> None:
        self.check_list_send_without_row(studio=True)

    def check_list_send_without_row(self, *, studio: bool = False) -> None:
        temporary = Path(self.enterContext(tempfile.TemporaryDirectory()))
        owner = staff.StaffRow(OWNER, "producer", "builds", staff.StaffRoot(), current_session=OWNER)
        probe = r"""
(async () => {
 const failures = [];
 const destination = __STUDIO__ ? '/console/studio.html?report=investigation%2Fowner%2FI1' : '';
 const warning = __WARNING__ ? 'The saved screenshot is missing or damaged.' : '';
 const fetchHTTP = window.fetch;
 if (destination) window.fetch = async (path, options) => {
  const response = await fetchHTTP(path, options);
  if (response.status !== 201 || !String(path).startsWith('/console/review/new-item')) return response;
  const receipt = {...await response.json(), studio_report:destination};
  if (warning) receipt.attachment_warning = warning;
  return Response.json(receipt, {status:201});
 };
 try {
  const dialog = document.querySelector('#review-new-item');
  const words = dialog.querySelector('textarea');
  const send = dialog.querySelector('[type="submit"]');
  const status = dialog.querySelector('[data-recipients-status]');
  const loading = dialog.querySelector('[data-recipients-loading]');
  const waitFor = test => new Promise((resolve, reject) => {
   const deadline = setTimeout(() => {
    observer.disconnect();
    reject(new Error(status.textContent || dialog.querySelector('.new-item-error').textContent));
   }, 10000);
   const ready = () => {
    if (!test()) return;
    clearTimeout(deadline);
    observer.disconnect();
    resolve();
   };
   const observer = new MutationObserver(ready);
   observer.observe(dialog, {attributes:true, childList:true, subtree:true});
   ready();
  });
  document.querySelector('[data-owner-new]').click();
  await waitFor(() => loading.hidden);
  dialog.querySelector('[name="include_page"]').click();
  dialog.querySelector('[name="kind"][value="investigation"]').click();
  words.value = 'Check the missing List row.';
  words.dispatchEvent(new InputEvent('input', {bubbles:true}));
  if (send.disabled) throw new Error('The List Send is disabled.');
  send.click();
  await waitFor(() => send.form.getAttribute('aria-busy') === 'false');
  if (!dialog.open) failures.push('The dialog closed without showing the missing List row.');
  const confirmation = dialog.querySelector('[data-saved-confirmation]');
  const place = destination ? 'Studio' : 'Review';
  if (!confirmation.textContent.includes('Saved “Check the missing List row.” in '+place+'. No List row was filed.')) {
   failures.push('The result does not name the missing List row.');
  }
  if (destination) {
   const link = confirmation.querySelector('a');
   const route = link && new URL(link.href);
   if (route?.pathname !== '/console/' || route.searchParams.get('page') !== 'studio' ||
       route.searchParams.get('at.studio') !== destination || link.textContent !== 'Open “Check the missing List row.” on Studio' ||
       link.target !== '_top') failures.push('The confirmation lacks the Studio link.');
  }
  if (warning && (!confirmation.textContent.includes(warning) || !dialog.querySelector('[data-close]').hidden))
   failures.push('The dialog does not require acknowledgment of the attachment warning.');
  if ((!warning && words.value) || !send.disabled) failures.push('The dialog can send the saved words again.');
 } catch (error) {
  failures.push(String(error));
 }
 await fetch('/results', {method:'POST', body:JSON.stringify(failures)});
 parent.postMessage('finished', location.origin);
})();
"""
        fixtures: dict[int, DialogFixture] = {}
        pages: dict[int, bytes] = {}
        for width, warning in ((1440, False), (1280, True)) if studio else ((1440, False),):
            fixture = fixtures[width] = DialogFixture(temporary / str(width), reject_first_send=False,
                                                       list_row_saved=False)
            configuration = fixture.root / "config"
            configuration.mkdir()
            _ = (configuration / "console.conf").write_text(f"page.list.owner={OWNER}\n")
            script = probe.replace("__STUDIO__", json.dumps(studio)).replace("__WARNING__", json.dumps(warning))
            pages[width] = fixture_page(width, photo=False, script=script).replace(
                b'data-page-owner="builds"', b'data-page-owner="list"')
        with patch.object(staff, "snapshot", return_value=staff.StaffSnapshot((owner,))):
            capture_dialogs(fixtures, pages=pages)
        for width, fixture in fixtures.items():
            with self.subTest(width=width):
                self.assertEqual(fixture.results, [])
                self.assertEqual(len(fixture.posts), 1)

    def test_a_submission_with_no_proof_reads_and_matches_no_code(self) -> None:
        fields: dict[str, object] = {"request_id": "fixture", "request_digest": "b" * 64,
                                     "evidence": {"kind": "none"}, "images": []}
        details = new_item_dialog.read_submission(fields)
        self.assertIs(details.reply_proof, reply_tokens.MISSING_REPLY_PROOF)
        self.assertEqual(details.reply_token_sha256, "")
        for token in ("a" * 43, ""):
            with self.subTest(token=token):
                self.assertFalse(new_item_dialog.matches_reply_reference(details, token))
        self.assertTrue(new_item_dialog.matches_reply_reference(details, details.reply_exchange))

    def test_a_present_but_bad_reply_token_hash_still_refuses(self) -> None:
        # The join moves submission proofs into the reply proof store; the move refuses a bad hash.
        for digest in ("", "B" * 64, "b" * 63, 7):
            fields: dict[str, object] = {"request_id": "fixture", "request_digest": "b" * 64,
                                         "evidence": {"kind": "none"}, "images": [], "reply_token_sha256": digest}
            with self.subTest(digest=digest), self.assertRaisesRegex(ValueError, "Invalid saved reply hash"):
                _ = reply_proofs.extract_submission(fields)

    def test_a_submission_with_no_proof_is_written_back_without_a_hash(self) -> None:
        details = new_item_dialog.read_submission({"request_id": "fixture", "request_digest": "b" * 64,
                                                   "evidence": {"kind": "none"}, "images": []})
        fields = new_item_dialog.stored_submission(details)
        self.assertNotIn("reply_token_sha256", fields)
        self.assertNotIn("reply_token", fields)
        self.assertEqual(new_item_dialog.read_submission(fields), details)

    @unittest.skipUnless(shutil.which("firefox"), "Firefox is required for dialog behavior")
    def test_list_token_refresh_clears_a_retired_recipient(self) -> None:
        fixture = self.check_recipient_draft("refresh")
        self.assertEqual([post["recipient_id"] for post in fixture.wire_posts], [OTHER_RECIPIENT])
        self.assertEqual(fixture.posts, [])

    @unittest.skipUnless(shutil.which("firefox"), "Firefox is required for dialog behavior")
    def test_list_reload_restores_the_unfiled_recipient_and_preserves_an_empty_selection(self) -> None:
        fixture = self.check_recipient_draft("reload")
        item, = fixture.posts
        self.assertEqual(item.recipient_id, OTHER_RECIPIENT)
        with patch.dict(os.environ, fixture.environment()):
            record, = investigation.records(OTHER_RECIPIENT)
        self.assertEqual((record.id, record.question), ("I1", item.words))

    @unittest.skipUnless(shutil.which("firefox"), "Firefox is required for dialog behavior")
    def test_reopening_a_kept_unsent_draft_clears_a_retired_recipient(self) -> None:
        fixture = self.check_recipient_draft("reopen")
        self.assertEqual(fixture.wire_posts, [])

    def check_recipient_draft(self, scenario: str) -> DialogFixture:
        temporary = Path(self.enterContext(tempfile.TemporaryDirectory()))
        fixture = DialogFixture(temporary, reject_first_send=False, retire_recipient_on_restart=scenario != "reload")
        probe = RECIPIENT_DRAFT_PROBE.replace("__SCENARIO__", json.dumps(scenario))
        page = fixture_page(1440, photo=False, script=probe)
        if scenario != "reopen":
            page = page.replace(b'data-page-owner="builds"', b'data-page-owner="list"')
        owner = staff.StaffRow(OWNER, "producer", "builds", staff.StaffRoot(), current_session=OWNER)
        alternate = staff.StaffRow(OTHER_RECIPIENT, "producer", "cargo-liner", staff.StaffRoot(),
                                   current_session=OTHER_RECIPIENT)
        configuration = temporary / "config"
        configuration.mkdir()
        _ = (configuration / "console.conf").write_text(f"page.list.owner={owner.id}\n")
        with patch.object(staff, "snapshot", return_value=staff.StaffSnapshot((owner, alternate))):
            capture_dialogs({1440: fixture}, pages={1440: page})
        self.assertEqual(fixture.results, [])
        return fixture

    @unittest.skipUnless(shutil.which("firefox"), "Firefox is required for dialog behavior")
    def test_list_send_renews_an_expired_screenshot_after_the_first_send_is_lost(self) -> None:
        self.check_list_retry(reload_after_send=False)

    @unittest.skipUnless(shutil.which("firefox"), "Firefox is required for dialog behavior")
    def test_list_open_after_reload_clears_the_draft_for_a_filed_item(self) -> None:
        for shipped_pointer, shipped_unsent in (("", False), ("id", False), ("id and recipient", False),
                                                ("id and recipient", True)):
            with self.subTest(shipped_pointer=shipped_pointer, shipped_unsent=shipped_unsent):
                self.check_list_retry(reload_after_send=True, shipped_pointer=shipped_pointer,
                                      shipped_unsent=shipped_unsent)

    def check_list_retry(self, *, reload_after_send: bool, shipped_pointer: str = "",
                         shipped_unsent: bool = False) -> None:
        temporary = Path(self.enterContext(tempfile.TemporaryDirectory()))
        owner = staff.StaffRow(OWNER, "producer", "builds", staff.StaffRoot(), current_session=OWNER)
        configuration = temporary / "config"
        configuration.mkdir()
        _ = (configuration / "console.conf").write_text(f"page.list.owner={OWNER}\n")
        image = (new_item_dialog.NO_PAGE_SCREENSHOT if reload_after_send else new_item_dialog.PageScreenshot(
            base64.b64decode(PNG), new_item_dialog.PageViewport(1440, 900, True)))
        fixture = DialogFixture(temporary, screenshot=image, reject_first_send=reload_after_send and not shipped_unsent)
        probe = (LIST_RETRY_PROBE.replace("__RELOAD_AFTER_SEND__", json.dumps(reload_after_send))
                 .replace("__SHIPPED_POINTER__", json.dumps(shipped_pointer))
                 .replace("__SHIPPED_UNSENT__", json.dumps(shipped_unsent)))
        page = fixture_page(1440, photo=False, script=probe).replace(
            b'data-page-owner="builds"', b'data-page-owner="list"')
        with patch.object(staff, "snapshot", return_value=staff.StaffSnapshot((owner,))):
            capture_dialogs({1440: fixture}, pages={1440: page})
        self.assertEqual(fixture.results, [])
        self.assertEqual(len(fixture.posts), 1 if shipped_unsent else 2)
        if not shipped_unsent:
            self.assertEqual(fixture.posts[0].request_id, fixture.posts[1].request_id)
        with patch.dict(os.environ, fixture.environment()):
            record, = investigation.records(owner.id)
        self.assertEqual((record.id, record.question), ("I1", "Keep the first List Send."))
        submission = record.submission
        assert isinstance(submission, new_item_dialog.ReviewSubmission)
        if shipped_pointer:
            self.assertEqual(list(fixture.uploaded.values()), [[("pasted.png", base64.b64decode(PNG))]])
            reference, = submission.images
            with patch.dict(os.environ, fixture.environment()):
                attachment = review_submissions.image_folder(submission) / reference.id / reference.file
            self.assertEqual(attachment.read_bytes(), base64.b64decode(PNG))
        else:
            self.assertEqual(submission.images, () if reload_after_send else (review_submissions.PAGE_SCREENSHOT,))
        if isinstance(image, new_item_dialog.PageScreenshot):
            intent = submission.capture_intent
            assert isinstance(intent, new_item_dialog.DeferredCaptureIntent)
            self.assertEqual(intent.capture_key, fixture.wire_posts[-1]["capture_key"])
            reference, = submission.images
            with patch.dict(os.environ, fixture.environment()):
                attachment = review_submissions.image_folder(submission) / reference.id / reference.file
            self.assertEqual(attachment.read_bytes(), image.png)

    @unittest.skipUnless(shutil.which("firefox"), "Firefox is required for live page capture.")
    def test_capture_keeps_the_live_view_and_falls_back_over_the_limit(self) -> None:
        temporary = Path(self.enterContext(tempfile.TemporaryDirectory()))
        fixture = DialogFixture(temporary)
        document_limit = 256 * 1024
        _ = write_config_fixture(conf.path("review_links"), f"new_item.max_capture_document_bytes={document_limit}\n")
        page = bug_fixture_page(script=LIVE_VIEW_PROBE).replace(
            b"__CAPTURE_DOCUMENT_LIMIT__", str(document_limit).encode())
        capture_dialogs({1440: fixture}, pages={1440: page})
        self.assertEqual(fixture.results, [])

    @unittest.skipUnless(shutil.which("firefox"), "Firefox is required for live page capture.")
    def test_draft_end_paths_release_the_live_page_capture(self) -> None:
        self._check_capture_lifecycle(
            "cancel-preparation", "cancel-post", "cancel-poll", "undo-send", "undo-cancel",
            "no-item-id", "already-filed", "list-row", "list-no-row", "cancel-reopen",
            "continuation-compression", "continuation-token",
        )

    @unittest.skipUnless(shutil.which("firefox"), "Firefox is required for live page capture.")
    def test_a_retry_does_not_capture_another_page(self) -> None:
        self._check_capture_lifecycle("retry-other-page")

    @unittest.skipUnless(shutil.which("firefox"), "Firefox is required for live page capture.")
    def test_cancel_after_a_refused_send_releases_the_capture(self) -> None:
        self._check_capture_lifecycle("refused-cancel")

    def _check_capture_lifecycle(self, *outcomes: str) -> None:
        probe = r"""
const failures = [], fetchHTTP = window.fetch;
const outcome = __OUTCOME__;
const dialog = document.querySelector('#review-new-item'), heading = document.querySelector('main h1');
const launch = document.querySelector('[data-owner-new]'), words = dialog.querySelector('textarea');
const send = dialog.querySelector('[type=submit]'), shot = dialog.querySelector('[data-shot]');
const close = dialog.querySelector('[data-cancel]'), notice = dialog.querySelector('.new-item-error');
const saved = {id:'I1',key:'bug/owner/I1',version:'fixture'};
const hold = 'a'.repeat(24);
const uploads = [], reads = [], sends = [], discarded = [], revoked = [];
const tokenReads = [];
const continuesFiledDraft = ['already-filed','continuation-compression','continuation-token'].includes(outcome);
let serverToken = 'fixture';
const readyImage = () => new Response(new Blob(['fixture PNG'], {type:'image/png'}));
const lateImage = Promise.withResolvers();
const releasePreparation = Promise.withResolvers();
let preparationReady = false;
let preparations = 0;
const revoke = URL.revokeObjectURL;
URL.revokeObjectURL = url => { revoked.push(url); revoke(url); };

function check(value, description) {
 if (!value) throw new Error(description);
}
async function until(test, description) {
 const deadline = performance.now() + 5000;
 while (!test()) {
  if (performance.now() > deadline) throw new Error(description);
  await new Promise(resolve => setTimeout(resolve, 10));
 }
}
function waitForResponse(request) {
 const {signal, gate} = request;
 return new Promise((resolve, reject) => {
  const aborted = () => {
   request.aborted = true;
   reject(signal.reason);
  };
  if (signal?.aborted) return aborted();
  signal?.addEventListener('abort', aborted, {once:true});
  gate.promise.then(value => {
   signal?.removeEventListener('abort', aborted);
   resolve(value);
  });
 });
}
if (['cancel-preparation','continuation-compression'].includes(outcome)) {
 const blockedPreparation = outcome === 'cancel-preparation' ? 1 : 2;
 const blob = Response.prototype.blob;
 Response.prototype.blob = async function() {
  const preparation = ++preparations;
  const result = await blob.call(this);
  if (preparation === blockedPreparation) {
   preparationReady = true;
   await releasePreparation.promise;
  }
  return result;
 };
}
window.fetch = async (path, options = {}) => {
 path = String(path);
 if (path === '/send-hold/' + hold + '/undo') return Response.json({outcome:'undone'});
 if (path.includes('capture_key=') && !options.body) {
  const key = new URL(path, location.href).searchParams.get('capture_key');
  const request = {key, signal:options.signal, gate:Promise.withResolvers()};
  reads.push(request);
  if (outcome === 'cancel-poll' && reads.length === 1) return Response.json({}, {status:202});
  if (outcome === 'cancel-poll') return waitForResponse(request);
  if (outcome === 'cancel-reopen' && reads.length === 1) {
   return {ok:true, status:200, blob:() => { request.reading = true; return lateImage.promise; }};
  }
  return readyImage();
 }
 if (!options.body) {
  tokenReads.push(serverToken);
  return Response.json({token:serverToken,page_owner:'owner',recipients:[{id:'owner',name:'sdlc',proposal:true}]});
 }
 const payload = JSON.parse(options.body);
 if (payload.page_capture) {
  const request = {payload, signal:options.signal, gate:Promise.withResolvers()};
  uploads.push(request);
  if (payload.token !== serverToken) {
   return Response.json({code:'stale_token',error:'The New item token expired.'},{status:403});
  }
  if (outcome === 'continuation-token' && uploads.length === 2) {
   return Response.json({capture_key:payload.capture_key});
  }
  if (['cancel-poll','cancel-reopen','list-row'].includes(outcome)) {
   return Response.json({capture_key:payload.capture_key});
  }
  return waitForResponse(request);
 }
 if (payload.discard_capture) {
  discarded.push(payload.discard_capture);
  return Response.json({});
 }
 sends.push({payload, signal:options.signal, pictures:new Headers(options.headers).get('X-Save-Pictures')});
 if (sends.length === 1) {
  if (outcome === 'refused-cancel') {
   return Response.json({reason:'The title is too long.'},{status:400});
  }
  if (outcome.startsWith('undo-')) {
   return Response.json({hold,seconds:30},{status:202,headers:{'X-Send-Hold':'held'}});
  }
  if (outcome === 'no-item-id') return Response.json({});
  if (continuesFiledDraft) {
   heading.textContent = 'Fresh page evidence';
   if (outcome === 'continuation-token') serverToken = 'after-restart';
   return Response.json({...saved,code:'already_filed'},{status:409});
  }
 }
 if (outcome === 'list-no-row') return Response.json(saved);
 return Response.json({...saved,list_number:17});
};
const type = text => {
 words.value = text;
 words.dispatchEvent(new Event('input',{bubbles:true}));
};
async function sendWords() {
 check(!send.disabled, 'Send is available.');
 const count = sends.length;
 send.click();
 await until(() => sends.length > count, 'Send did not reach the server.');
 await until(() => send.form.getAttribute('aria-busy') === 'false' || sendsAgain(), 'Send did not settle.');
}
const sendsAgain = () => dialog.open && send.textContent === 'Sending…' && close.disabled &&
 !dialog.querySelector('[data-close]').disabled;
async function finishResend(count) {
 await until(() => sends.length === count && send.form.getAttribute('aria-busy') === 'false',
             'The Send did not go again by itself.');
}
function checkReleased() {
 const {owners, activePreview, pendingBytes} = dialog.captureStateForTest();
 check(!owners && !activePreview && !pendingBytes, 'The completed draft releases the capture resources.');
 check(!shot.hasAttribute('href') && !shot.querySelector('img').hasAttribute('src'), 'The preview links are clear.');
}
async function checkContinuation(original, replacement, replacementUpload) {
 check(replacement.evidence.kind === 'page-data' && replacement.evidence.title === 'Fresh page evidence' &&
       replacement.page_state?.title === 'Fresh page evidence', 'Continuation sends the fresh page evidence.');
 check(replacement.request_id !== original.request_id && replacement.capture_key !== original.capture_key &&
       replacement.capture_key?.startsWith(replacement.request_id), 'Continuation uses fresh draft and capture IDs.');
 const expected = replacementUpload.payload.page_capture.document_gzip;
 const gzip = Uint8Array.from(atob(expected), character => character.charCodeAt(0));
 const html = await new Response(new Blob([gzip]).stream().pipeThrough(new DecompressionStream('gzip'))).text();
 check(replacement.defer_capture?.document_gzip === expected && html.includes('<h1>Fresh page evidence</h1>'),
       'Continuation sends the snapshot that matches the fresh page evidence.');
}
async function checkOtherPage() {
 const earlier = {request_id:'r6-' + 'a'.repeat(32), kind:'bug', page:'builds',
                  page_recipient:'selected', recipient_id:'owner', words:'Report a Builds error.',
                  evidence:{kind:'none'}, images:[]};
 sessionStorage.setItem('console.new-item.submitted', JSON.stringify({
  payload:earlier, mode:'retry', selectedKind:'bug', includeScreenshot:true
 }));
 launch.closest('[data-page-owner]').dataset.pageOwner = 'images';
 heading.textContent = 'Images';
 launch.click();
 await finishResend(1);
 const [first] = sends.map(request => request.payload);
 check(first.request_id === earlier.request_id && first.page === 'builds' && first.words === earlier.words,
       'The repeated Send preserves the Builds route and the submitted words.');
 check(!uploads.length && !first.capture_key && !first.defer_capture && !first.page_state,
       'The repeated Builds Send does not capture Images.');
}
(async () => {
 try {
  if (outcome === 'retry-other-page') {
   await checkOtherPage();
   return;
  }
  if (['list-row','list-no-row'].includes(outcome)) {
   launch.closest('[data-page-owner]').dataset.pageOwner = 'list';
  }
  launch.click();
  if (outcome === 'cancel-preparation') {
   await until(() => preparationReady, 'Snapshot preparation did not start.');
   close.click();
   releasePreparation.resolve();
   await new Promise(resolve => setTimeout(resolve, 50));
   check(!uploads.length, 'Late preparation cannot start an upload.');
   checkReleased();
   return;
  }
  await until(() => uploads.length, 'The preview POST did not start.');
  const upload = uploads[0], key = upload.payload.capture_key;
  const png = () => new Blob(['fixture PNG'], {type:'image/png'});
  if (outcome === 'cancel-poll') {
   await until(() => reads.length === 2, 'The preview did not poll again.');
   close.click();
   check(reads[1].aborted && reads[1].signal === upload.signal, 'Cancel aborts the preview poll.');
   check(discarded.includes(key), 'Cancel discards the capture by its request key.');
   checkReleased();
   return;
  }
  if (outcome === 'cancel-post') {
   close.click();
   const discardedBeforeResponse = discarded.includes(key);
   upload.gate.resolve(Response.json({capture_key:key}));
   await new Promise(resolve => setTimeout(resolve, 50));
   check(upload.aborted && upload.signal?.aborted && !reads.length, 'Cancel aborts the preview POST before preview retrieval.');
   check(discardedBeforeResponse, 'Cancel discards the capture before a POST response arrives.');
   checkReleased();
   return;
  }
  if (outcome === 'cancel-reopen') {
   await until(() => reads[0]?.reading, 'The first preview body did not start.');
   close.click();
   launch.click();
   await until(() => !shot.hidden && uploads.length === 2, 'Reopen did not show the replacement preview.');
   const replacement = shot.href;
   lateImage.resolve(png());
   await new Promise(resolve => setTimeout(resolve, 50));
   check(reads[0].signal.aborted && shot.href === replacement &&
         uploads[1].payload.capture_key !== key, 'A late preview cannot replace the new draft preview.');
   close.click();
   check(revoked.includes(replacement), 'Cancel revokes the replacement preview URL.');
   checkReleased();
   return;
  }
  check(dialog.captureStateForTest().owners === 1, 'The open draft has one snapshot owner.');
  type('First draft words.');
  if (outcome.startsWith('undo-')) {
   send.click();
   const undo = () => window.top.document.querySelector('[data-send-undo] button');
   await until(undo, 'The Undo action did not appear.');
   check(sends[0].signal && sends[0].signal !== upload.signal && !upload.signal?.aborted,
         'The held Send uses a separate request lifetime.');
   undo().click();
   await until(() => dialog.open && notice.textContent.startsWith('Undone.') && !send.disabled,
               'Undo did not restore the draft.');
   if (outcome === 'undo-cancel') {
    close.click();
    check(upload.aborted && discarded.includes(key), 'Cancel after Undo aborts and discards the capture.');
   } else {
    type('Edited after Undo.');
    await sendWords();
    const [first, second] = sends.map(request => request.payload);
    check(second.words === 'Edited after Undo.' && second.capture_key === first.capture_key &&
          second.defer_capture?.document_gzip === first.defer_capture?.document_gzip &&
          second.page_state?.title === first.page_state?.title, 'Send after Undo keeps the capture and sends the edit.');
   }
   checkReleased();
   return;
  }
  if (outcome === 'list-row') await until(() => !shot.hidden, 'The List preview did not load.');
  const oldPreview = shot.hasAttribute('href') && shot.href;
  await sendWords();
  const first = sends[0].payload;
  if (outcome !== 'list-row') {
   check(first.defer_capture?.document_gzip === upload.payload.page_capture.document_gzip &&
         sends[0].signal && sends[0].signal !== upload.signal,
         'A pending capture is sent with the held request.');
  }
  if (outcome === 'refused-cancel') {
   check(dialog.open && notice.textContent.includes('The title is too long.') && !words.readOnly,
         'A fresh refusal restores the editable draft.');
   close.click();
   check(upload.aborted && discarded.includes(key), 'Cancel after a refusal discards the capture.');
   checkReleased();
   return;
  }
  if (outcome === 'no-item-id') {
   check(dialog.open && notice.hidden && words.readOnly && !upload.signal?.aborted,
         'A reply without an item ID locks the words, shows no error and keeps the capture.');
   await finishResend(2);
   check(JSON.stringify(sends[1].payload) === JSON.stringify(first), 'The repeated Send uses the original request.');
  }
  if (outcome === 'continuation-compression') {
   await until(() => preparationReady && !send.disabled, 'Send did not become available during compression.');
   check(uploads.length === 1 && !dialog.querySelector('[data-taking]').hidden,
         'Continuation is still preparing the screenshot.');
   send.click();
   check(!dialog.open, 'Send closes the continuation during compression.');
   await until(() => sends.length === 2 && send.form.getAttribute('aria-busy') === 'false',
               'Send did not settle during compression.');
   const second = sends[1];
   check(!second.payload.capture_key && !second.payload.defer_capture && second.pictures === '1',
         'The words go before the screenshot and name it as a later picture.');
   check(second.payload.evidence.title === 'Fresh page evidence' && second.payload.request_id !== first.request_id,
         'Continuation sends the fresh page evidence with a fresh draft ID.');
   check(uploads.length === 1, 'The words do not wait for the snapshot.');
   releasePreparation.resolve();
   await until(() => uploads.length === 2, 'The late screenshot did not upload.');
   const {capture_key, page_capture} = uploads[1].payload;
   check(capture_key.startsWith(second.payload.request_id), 'The late screenshot uses the ID of its draft.');
   const gzip = Uint8Array.from(atob(page_capture.document_gzip), character => character.charCodeAt(0));
   const html = await new Response(new Blob([gzip]).stream().pipeThrough(new DecompressionStream('gzip'))).text();
   check(html.includes('<h1>Fresh page evidence</h1>'), 'The late screenshot shows the fresh page.');
  } else if (outcome === 'continuation-token') {
   await until(() => uploads.length === 2, 'Continuation did not start a fresh preview.');
   check(tokenReads.includes(serverToken) && uploads[1].payload.token === serverToken,
         'Continuation fetches a fresh token before uploading.');
   await until(() => !shot.hidden, 'The replacement preview did not load after restart.');
   await sendWords();
   const second = sends[1].payload;
   check(second.token === serverToken && second.capture_key === uploads[1].payload.capture_key &&
         second.capture_key.startsWith(second.request_id) && second.request_id !== first.request_id &&
         second.evidence.kind === 'page-data' && second.page_state?.title === 'Fresh page evidence',
         'The next Send uses the replacement preview and token.');
  } else if (outcome === 'already-filed') {
   check(dialog.open &&
         words.value === first.words,
         'Continuation keeps the edited dialog.');
   const option = dialog.querySelector('[name="include_page"]').closest('label');
   await until(() => uploads.length === 2 || option.hidden, 'Continuation did not start a fresh preview.');
   await sendWords();
   await checkContinuation(first, sends.at(-1).payload, uploads[1]);
   check(upload.aborted, 'Continuation aborts the original upload.');
  }
  if (oldPreview) check(revoked.includes(oldPreview), 'Filing revokes the preview URL.');
  if (outcome === 'list-no-row') check(dialog.open && !words.value, 'The Review-only result stays open without the draft.');
  checkReleased();
 } catch (error) {
  failures.push(String(error));
 } finally {
  await fetchHTTP('/results', {method:'POST',body:JSON.stringify(failures)});
 }
})();
"""
        inspect_owners = b"""
 dialog.captureStateForTest = () => ({
  owners: [pageContext, pageCapture, captureSession, submittedDraft]
   .filter(value => JSON.stringify(value)?.includes('"document_gzip"')).length,
  activePreview: Boolean(captureSession),
  pendingBytes: JSON.stringify(submittedDraft)?.includes('"document_gzip"')
 });
 return draft;
"""
        for outcome in outcomes:
            with self.subTest(outcome=outcome):
                page = bug_fixture_page(script=probe.replace("__OUTCOME__", json.dumps(outcome)))
                self.assertEqual(firefox_probe_results(page.replace(b" return draft;", inspect_owners, 1)), [[]])

    @unittest.skipUnless(shutil.which("firefox"), "Firefox is required for live page capture.")
    def test_cancel_releases_the_live_page_capture(self) -> None:
        probe = r"""
const failures = [];
const dialog = document.querySelector('#review-new-item');
const fetchHTTP = window.fetch;
let acceptCapture, requestKey, previewReads = 0;
const posted = Promise.withResolvers(), discarded = Promise.withResolvers();
window.fetch = (path, options = {}) => {
 if (options.method !== 'POST') {
  if (String(path).includes('capture_key=')) previewReads++;
  return Promise.resolve(Response.json({
   token:'fixture',page_owner:'owner',recipients:[{id:'owner',name:'sdlc',proposal:true}]
  }));
 }
 const payload = JSON.parse(options.body);
 if (payload.page_capture?.document_gzip) {
  requestKey = payload.capture_key;
  return new Promise(accept => { acceptCapture = accept; posted.resolve(); });
 }
 if (payload.discard_capture === requestKey) discarded.resolve();
 return Promise.resolve(Response.json({}));
};
(async () => {
 try {
  document.querySelector('[data-owner-new]').click();
  await posted.promise;
  const session = dialog.previewSessionForTest();
  if (!dialog.hasLiveCapture()) failures.push('New item has the live snapshot.');
  if (JSON.stringify(session).includes('"document_gzip"')) failures.push('The preview session keeps the posted snapshot.');
  dialog.querySelector('[data-cancel]').click();
  if (dialog.open || dialog.hasLiveCapture()) failures.push('Cancel releases the live snapshot.');
  acceptCapture(Response.json({capture_key:requestKey}, {status:202}));
  await discarded.promise;
  if (previewReads) failures.push('Cancel prevents a preview request after the POST returns.');
 } catch (error) { failures.push(String(error)); }
 await fetchHTTP('/results', {method:'POST',body:JSON.stringify(failures)});
})();
"""
        page = bug_fixture_page(script=probe).replace(
            b" return draft;",
            b" dialog.hasLiveCapture = () => pageCapture.status === 'prepared';\n" +
            b" dialog.previewSessionForTest = () => captureSession;\n return draft;", 1)
        self.assertEqual(firefox_probe_results(page), [[]])

    @unittest.skipUnless(shutil.which("firefox"), "Firefox is required for dialog behavior")
    def test_bug_dialog_reports_the_open_page_even_without_a_screenshot(self) -> None:
        temporary = Path(self.enterContext(tempfile.TemporaryDirectory()))
        fixture = DialogFixture(temporary)
        capture_dialogs({1440: fixture}, pages={1440: bug_fixture_page()})
        self.assertEqual(fixture.results, [])

    @unittest.skipUnless(shutil.which("firefox"), "Firefox is required for dialog behavior")
    def test_owner_button_opens_eight_types_and_selects_the_owner_from_all_recipients(self) -> None:
        temporary = Path(self.enterContext(tempfile.TemporaryDirectory()))
        owner_probe = OWNER_OPTIONS_PROBE.replace("__SEND_SCHEDULED__", "true")
        probes = {1440: owner_probe, 390: owner_probe}
        for width, kind, page, scenario in ((1280, "scheduled", "builds", "reload"),
                                           (412, "scheduled", "list", "reload"),
                                           (1152, "bug", "builds", "reload"),
                                           (1100, "bug", "builds", "open"),
                                           (1090, "bug", "builds", "unconfirmed"),
                                           (1080, "bug", "builds", "renew"),
                                           (1040, "bug", "builds", "omit"),
                                           (1000, "bug", "builds", "missing-attachment")):
            probes[width] = (RESTORED_SEND_PROBE.replace("__FIRST_PAGE__", page).replace("__KIND__", kind)
                             .replace("__SCENARIO__", scenario))
        fixtures = {width: DialogFixture(temporary / str(width), owner_reason=OWNER_REASON) for width in probes}
        capture_dialogs(fixtures,
                        pages={width: fixture_page(width, photo=False, script=probe) for width, probe in probes.items()})
        for width, fixture in fixtures.items():
            with self.subTest(width=width):
                self.assertEqual(fixture.results, [])

    @unittest.skipUnless(shutil.which("firefox"), "Firefox is required for dialog behavior")
    def test_send_after_undo_posts_the_edited_words(self) -> None:
        self.assert_held_send("undo-resend")

    @unittest.skipUnless(shutil.which("firefox"), "Firefox is required for dialog behavior")
    def test_non_list_send_closes_the_dialog_at_send(self) -> None:
        self.assert_held_send("success")

    @unittest.skipUnless(shutil.which("firefox"), "Firefox is required for dialog behavior")
    def test_scheduled_send_offers_undo_and_fades_after_each_receipt_line(self) -> None:
        for outcome in ("undo", "report-receipt"):
            with self.subTest(outcome=outcome):
                probe = UNDO_PROBE.replace("__OUTCOME__", json.dumps(outcome)).replace("__KIND__", '"scheduled"')
                self.assertEqual(firefox_probe_results(fixture_page(1440, photo=False, script=probe)), [[]])

    @unittest.skipUnless(shutil.which("firefox"), "Firefox is required for dialog behavior")
    def test_builds_send_shows_the_list_receipt_in_the_undo_message(self) -> None:
        for kind, outcome in (("bug", "report-receipt"), ("bug", "report-number"),
                              ("enhancement", "report-receipt"), ("question", "report-receipt")):
            with self.subTest(kind=kind, outcome=outcome):
                probe = UNDO_PROBE.replace("__OUTCOME__", json.dumps(outcome)).replace("__KIND__", json.dumps(kind))
                self.assertEqual(firefox_probe_results(fixture_page(1440, photo=False, script=probe)), [[]])

    @unittest.skipUnless(shutil.which("firefox"), "Firefox is required for dialog behavior")
    def test_builds_question_fades_when_list_filing_is_skipped(self) -> None:
        probe = UNDO_PROBE.replace("__OUTCOME__", '"skipped-list"').replace("__KIND__", '"question"')
        self.assertEqual(firefox_probe_results(fixture_page(1440, photo=False, script=probe)), [[]])

    @unittest.skipUnless(shutil.which("firefox"), "Firefox is required for dialog behavior")
    def test_undo_reopens_the_new_item_with_the_words(self) -> None:
        self.assert_held_send("undo")

    @unittest.skipUnless(shutil.which("firefox"), "Firefox is required for dialog behavior")
    def test_new_item_opens_a_second_draft_during_the_hold(self) -> None:
        self.assert_held_send("second-draft")

    @unittest.skipUnless(shutil.which("firefox"), "Firefox is required for dialog behavior")
    def test_send_goes_again_after_the_window_closes(self) -> None:
        probe = r"""
const failures = [], posts = [], nativeFetch = window.fetch;
const dialog = document.querySelector('#review-new-item'), words = dialog.querySelector('textarea');
const send = dialog.querySelector('[type="submit"]'), close = dialog.querySelector('[data-close]');
const check = (ok, message) => { if (!ok) failures.push(message); };
const until = async (test, message) => {
 const end = performance.now() + 8000;
 while (!test()) {
  if (performance.now() > end) throw new Error(message);
  await new Promise(resolve => setTimeout(resolve, 10));
 }
};
window.fetch = async (path, options = {}) => {
 if (!String(path).startsWith('/console/review/new-item')) return nativeFetch(path, options);
 if (!options.body) return Response.json({token:'fixture',page_owner:'owner',recipients:[{id:'owner',name:'sdlc'}]});
 const item = JSON.parse(options.body);
 if (!item.request_id || item.page_capture) return Response.json({}, {status:503});
 posts.push(item);
 return posts.length < 3 ? Response.json({}) : Response.json({id:'I1',key:'investigation/owner/I1'});
};
(async () => {
 try {
  const created = new Promise(resolve => document.addEventListener('review-item-created', resolve, {once:true}));
  document.querySelector('[data-owner-new]').click();
  await until(() => dialog.querySelector('[name="recipient_id"]:checked'), 'The recipient did not load.');
  dialog.querySelector('[name="kind"][value="investigation"]').click();
  dialog.querySelector('[name="include_page"]').click();
  words.value = 'Keep these words until the server confirms.';
  words.dispatchEvent(new Event('input', {bubbles:true}));
  send.click();
  await until(() => dialog.open && send.textContent === 'Sending…' && !close.disabled, 'The window did not show again.');
  check(posts.length === 1 && words.readOnly && dialog.querySelector('.new-item-error').hidden,
        'The window keeps the words and shows no error.');
  close.click();
  check(!dialog.open, 'The window closes while the draft waits.');
  await until(() => posts.length === 2, 'The closed draft did not go again.');
  await new Promise(resolve => setTimeout(resolve, 100));
  check(!dialog.open, 'A further reply without an item ID keeps the window closed.');
  const event = await created;
  check(event.detail.id === 'I1' && posts.length === 3 && !dialog.open &&
        posts.every(post => JSON.stringify(post) === JSON.stringify(posts[0])), 'Each Send uses the same draft.');
  check(sessionStorage.getItem('console.new-item.submitted') === null, 'The save clears the stored draft.');
 } catch (error) { failures.push(String(error)); }
 await nativeFetch('/results', {method:'POST', body:JSON.stringify(failures)});
})();
"""
        self.assertEqual(firefox_probe_results(bug_fixture_page(script=probe)), [[]])

    @unittest.skipUnless(shutil.which("firefox"), "Firefox is required for dialog behavior")
    def test_a_send_that_the_browser_cannot_store_says_why_the_dialog_is_closed(self) -> None:
        probe = r"""
const failures = [], nativeFetch = window.fetch, store = Storage.prototype.setItem;
const dialog = document.querySelector('#review-new-item'), words = dialog.querySelector('textarea');
const send = dialog.querySelector('[type="submit"]'), error = dialog.querySelector('.new-item-error');
const state = dialog.querySelector('[data-saved-confirmation]');
const check = (ok, message) => { if (!ok) failures.push(message); };
const until = async (test, message) => {
 const end = performance.now() + 8000;
 while (!test()) {
  if (performance.now() > end) throw new Error(message);
  await new Promise(resolve => setTimeout(resolve, 10));
 }
};
let reply;
window.fetch = async (path, options = {}) => {
 if (!String(path).startsWith('/console/review/new-item')) return nativeFetch(path, options);
 if (!options.body) return Response.json({token:'fixture',page_owner:'owner',recipients:[{id:'owner',name:'sdlc'}]});
 const item = JSON.parse(options.body);
 if (!item.request_id || item.page_capture) return Response.json({}, {status:503});
 return new Promise(resolve => { reply = resolve; });
};
Storage.prototype.setItem = function(key, value) {
 if (key.startsWith('console-save:')) throw new DOMException('Full', 'QuotaExceededError');
 store.call(this, key, value);
};
(async () => {
 try {
  document.querySelector('[data-owner-new]').click();
  await until(() => dialog.querySelector('[name="recipient_id"]:checked'), 'The recipient did not load.');
  dialog.querySelector('[name="kind"][value="investigation"]').click();
  dialog.querySelector('[name="include_page"]').click();
  words.value = 'Keep these words until the server confirms.';
  words.dispatchEvent(new Event('input', {bubbles:true}));
  send.click();
  await until(() => reply, 'The Send did not start.');
  check(dialog.open && words.disabled, 'The dialog stays closed for changes in view.');
  check(error.hidden && !state.hidden && state.textContent === 'Sending your words. Keep this page open.',
        'The closed dialog says why.');
  reply(Response.json({error:'The server refused this Send.'}, {status:409}));
  await until(() => !words.disabled, 'The refusal did not open the dialog.');
  check(state.hidden && !state.textContent && !error.hidden && error.textContent.startsWith('The server refused this Send.'), 'The refusal replaces the reason.');
  reply = undefined;
  send.click();
  await until(() => reply, 'The second Send did not start.');
  check(!state.hidden && state.textContent === 'Sending your words. Keep this page open.', 'The second wait shows the line.');
  reply(Response.json({id:'I1',key:'investigation/owner/I1'}));
  await until(() => !dialog.open, 'The accepted Send did not close the dialog.');
  check(state.hidden && !state.textContent, 'The line goes away after the accepted Send.');
 } catch (error) { failures.push(String(error)); }
 await nativeFetch('/results', {method:'POST', body:JSON.stringify(failures)});
})();
"""
        self.assertEqual(firefox_probe_results(bug_fixture_page(script=probe)), [[]])

    @unittest.skipUnless(shutil.which("firefox"), "Firefox is required for dialog behavior")
    def test_list_recovers_two_unresolved_drafts_after_reload(self) -> None:
        page = bug_fixture_page(script=TWO_LIST_DRAFTS_PROBE).replace(
            b'data-page-owner="review"', b'data-page-owner="list"')
        self.assertEqual(firefox_probe_results(page), [[]])

    @unittest.skipUnless(shutil.which("firefox"), "Firefox is required for dialog behavior")
    def test_failed_held_send_goes_again_by_itself(self) -> None:
        self.assert_held_send("failure")

    def assert_held_send(self, outcome: str) -> None:
        probe = UNDO_PROBE.replace("__OUTCOME__", json.dumps(outcome)).replace("__KIND__", '"bug"').replace("__PNG__", PNG)
        self.assertEqual(firefox_probe_results(bug_fixture_page(script=probe)), [[]])

    @unittest.skipUnless(shutil.which("firefox"), "Firefox is required for dialog behavior")
    def test_owner_button_selects_the_owner_and_sends_an_enhancement(self) -> None:
        temporary = Path(self.enterContext(tempfile.TemporaryDirectory()))
        owner = staff.StaffRow(OWNER, "producer", "builds", staff.StaffRoot(), current_session=OWNER)
        alternate = staff.StaffRow(OTHER_RECIPIENT, "producer", "cargo-liner", staff.StaffRoot(),
                                   current_session=OTHER_RECIPIENT)
        fixtures = {width: DialogFixture(temporary / str(width), reject_first_send=False, owner_reason=OWNER_REASON)
                    for width in (1440, 390)}
        for fixture in fixtures.values():
            configuration = fixture.root / "config"
            configuration.mkdir(parents=True)
            _ = (configuration / "console.conf").write_text(f"page.builds.owner={OWNER}\n")
        with patch.object(staff, "snapshot", return_value=staff.StaffSnapshot((owner, alternate))):
            probe = OWNER_OPTIONS_PROBE.replace("__SEND_SCHEDULED__", "false")
            capture_dialogs(fixtures,
                            pages={width: fixture_page(width, photo=False, script=probe) for width in fixtures})
        for width, fixture in fixtures.items():
            with self.subTest(width=width), patch.dict(os.environ, fixture.environment()):
                self.assertEqual(fixture.results, [])
                post, = fixture.wire_posts
                title = "Show the next check in the row."
                words = (title + " ").ljust(319, "x") if width == 1440 else title
                self.assertEqual((post["kind"], post["recipient_id"], post["words"], post["mockup_first"]),
                                 ("enhancement", OTHER_RECIPIENT, words, True))
                record, = investigation.records(OTHER_RECIPIENT)
                self.assertEqual(record.title, "Enhancement: " + title + ("…" if width == 1440 else ""))
                self.assertIn(words, record.question)
                self.assertIn(new_item_dialog.MOCKUP_FIRST, record.question)

    @unittest.skipUnless(shutil.which("firefox"), "Firefox is required for dialog behavior")
    def test_builds_row_selects_its_page_producer_and_sends_only_row_evidence(self) -> None:
        temporary = Path(self.enterContext(tempfile.TemporaryDirectory()))
        document = temporary / "builds.md"
        _ = document.write_text("> **Status: PRODUCTION — running.**\n")
        owner = staff.StaffRow(OWNER, "showrunner", "builds", staff.StaffRoot(), current_session=OWNER,
                               doc=staff.LiveDoc(local_machine(), document))
        producer_id = staff.StaffId("bob-staff")
        producer = staff.StaffRow(producer_id, "producer", "bob", staff.StaffRoot(), current_session=producer_id)
        alternate = replace(producer, id=OTHER_RECIPIENT, name="cargo-liner", current_session=OTHER_RECIPIENT)
        _ = self.enterContext(patch.object(staff, "snapshot", return_value=staff.StaffSnapshot((owner, producer, alternate))))
        cases = {1440: True, 900: False}
        fixtures = {width: DialogFixture(temporary / str(width), route_from_staff=True) for width in cases}
        for width, has_producer in cases.items():
            configuration = fixtures[width].root / "config"
            configuration.mkdir()
            _ = (configuration / "console.conf").write_text(f"page.builds.owner={OWNER}\npage.builds.label=Builds\n")
            mapping = f"{OWNER}={producer_id}\n" if has_producer else ""
            _ = (configuration / f"{producer_map.STEM}.conf").write_text(mapping)
        capture_dialogs(fixtures, pages={width: row_evidence_page(has_producer=value) for width, value in cases.items()})
        for width, fixture in fixtures.items():
            with self.subTest(has_producer=cases[width]):
                self.check_row_evidence(fixture, producer_id)

    def check_row_evidence(self, fixture: DialogFixture, producer_id: staff.StaffId) -> None:
        self.assertEqual(fixture.results, [])
        rejected, request, other = fixture.posts
        self.assertEqual(rejected, request)
        self.assertEqual((request.kind, request.recipient_id, request.page), (
            review_submissions.SubmissionKind.INVESTIGATION, producer_id, ""))
        self.assertEqual((other.kind, other.recipient_id, other.page),
                         (review_submissions.SubmissionKind.QUESTION, producer_id, ""))
        self.assertNotEqual(other.request_id, request.request_id)
        assert isinstance(other.evidence, new_item_dialog.BuildStepEvidence)
        # The item was sent before its later values came.
        self.assertEqual((other.evidence.step_id, other.evidence.tip), ("other-step", ()))
        for wire in fixture.wire_posts:
            self.assertNotIn("page", wire)
            self.assertNotIn("capture_key", wire)
        assert isinstance(request.evidence, new_item_dialog.BuildStepEvidence)
        self.assertEqual((request.evidence.step_id, request.evidence.memory.free_text), ("build-step-50", "17.9 GiB"))
        self.assertEqual(request.evidence.tip[-1], new_item_dialog.TipField("Compile · Now", "4.0 GiB"))
        with patch.dict(os.environ, fixture.environment()):
            saved, = investigation.records(producer_id)
        assert isinstance(saved.submission, new_item_dialog.ReviewSubmission)
        card = review_page.submission_assets("investigation/fixture/I1", saved.submission)
        self.assertIn("17.9 GiB free for the next step · Queue cap 27.9 GiB", card)
        self.assertIn("Builds 9.9 GiB · Free RAM 30.0 GiB", card)
        legacy = review_page.submission_assets("investigation/fixture/I1", replace(saved.submission, evidence=EVIDENCE))
        self.assertIn("18 GiB free for the next step · Queue cap 28 GiB", legacy)
        self.assertIn("Builds 10 GiB · Free RAM 30 GiB", legacy)

    def test_render_mounts_one_dialog_with_eight_types(self) -> None:
        markup = new_item_dialog.render()
        self.assertEqual(markup.count('<dialog id="review-new-item"'), 1)
        self.assertIn('name="words" rows="4"', markup)
        self.assertEqual(markup.count('type="radio" name="kind"'), 8)
        self.assertEqual(markup.count('type="radio" name="mockup"'), 2)
        self.assertEqual(markup.count('<span data-button-face>'), 10)
        self.assertNotIn('data-kind="feedback"', markup)
        self.assertIn('data-kind="bug"', markup)
        self.assertIn('data-kind="scheduled"', markup)
        self.assertIn('data-kind="enhancement"', markup)
        self.assertIn('class="lucide lucide-sparkles"', markup)
        self.assertIn('data-kind="task"', markup)
        self.assertIn('class="lucide lucide-list-checks"', markup)
        self.assertIn('<svg aria-hidden="true"', markup)
        self.assertIn('name="include_page" checked', markup)
        self.assertIn('data-sent-details aria-labelledby="sent-details-title"', markup)
        self.assertIn('data-capture-slot hidden', markup)

        text = (conf.repository_root() / "config/workflow.conf").read_text(encoding="utf-8")
        kinds = ("bug", "enhancement", "feature", "investigation", "proposal", "question", "scheduled", "task")
        for kind in kinds:
            key = f"types.{kind}.shown="
            text = text.replace(key + kind.title(), key + f'File "{kind}" & review')
        _ = conf.path("workflow").write_text(text, encoding="utf-8")
        with patch.object(workflow, "read", wraps=workflow.read) as reads:
            changed = new_item_dialog.render()
        reads.assert_called_once()
        for kind in kinds:
            with self.subTest(kind=kind):
                label = f'File &quot;{kind}&quot; &amp; review'
                button = changed.split(f'<label class="new-item-chip" data-kind="{kind}"', 1)[1].split("</label>", 1)[0]
                self.assertIn(f'title="{label}"', button)
                self.assertIn(f'name="kind" value="{kind}" aria-label="{label}"', button)
                original = markup.split(f'<label class="new-item-chip" data-kind="{kind}"', 1)[1].split("</label>", 1)[0]
                self.assertEqual(button.split("data-button-face>", 1)[1], original.split("data-button-face>", 1)[1])
        with self.assertRaisesRegex(new_item_dialog.ScheduledDraftRequired, 'Start a new File "scheduled" & review draft'):
            _ = new_item_dialog.read_scheduled_draft_id(None)

    def test_build_step_retry_uses_a_receipt_from_before_display_text(self) -> None:
        fixture = DialogFixture(Path(self.enterContext(tempfile.TemporaryDirectory())))
        (fixture.root / "config").mkdir()
        _ = write_config_fixture(fixture.root / "config/review_links.conf")
        recipient = staff.StaffRow(OWNER, "producer", "builds", staff.StaffRoot(), current_session=OWNER)
        members = staff.StaffSnapshot((recipient,))
        memory = replace(EVIDENCE.memory, queue_cap_gib=None)
        evidence = {**asdict(EVIDENCE), "memory": {
            "free_for_next_gib": memory.free_for_next_gib, "queue_cap_gib": memory.queue_cap_gib,
            "segments": [{"label": segment.label, "gib": segment.gib, "tone": segment.tone}
                         for segment in memory.segments],
        }}
        request = new_item_dialog.read_request({
            "request_id": f"r1-{'a' * 32}-bug-{OWNER}", "kind": "bug", "recipient_id": OWNER,
            "words": DISPLAY_WORDS, "evidence": evidence, "images": [],
        })
        legacy_hash = hashlib.sha256(json.dumps(["bug", f"{DISPLAY_WORDS}\n\n{new_item_dialog.MOCKUP_FIRST}", evidence, []], sort_keys=True).encode()).hexdigest()
        with (patch.dict(os.environ, fixture.environment()), patch.object(Path, "home", return_value=fixture.root),
              patch.object(staff, "snapshot", return_value=members)):
            with patch.object(review_submissions, "_submission_fingerprints",
                              return_value=review_submissions.SubmissionFingerprints(current=legacy_hash)):
                saved = review_submissions.submit(request, members=members)
            receipt_path = review_submissions.image_folder(saved).parent / "receipt.json"
            receipt = receipt_path.read_bytes()
            fields = cast(dict[str, object], json.loads(receipt))
            self.assertEqual(fields.get("payload_hash"), legacy_hash)
            self.assertEqual(review_submissions.submit(request, members=members), saved)
            self.assertEqual(receipt_path.read_bytes(), receipt)
            self.assertEqual([item.id for item in investigation.records(OWNER)], [saved.id])

    @unittest.skipUnless(shutil.which("firefox"), "Firefox is required for dialog behavior")
    def test_enhancement_text_box_keeps_its_place_when_the_body_scrolls(self) -> None:
        probe = r"""
const nativeFetch = window.fetch;
const dialog = document.querySelector('#review-new-item');
window.fetch = (path, options) => {
 if (String(path).startsWith('/send-hold/')) return Promise.resolve(Response.json({}));
 if (!String(path).startsWith('/console/review/new-item')) return nativeFetch(path, options);
 if (!options?.body) return Promise.resolve(Response.json({
  token:'first', page_owner:'morty', page_assignee:'sdlc',
  recipients:[{id:'morty',name:'morty'}], assignees:[{id:'sdlc',name:'sdlc'}]}));
 return new Promise(() => {});
};
(async () => {
 const failures = [];
 document.querySelector('[data-owner-new]').click();
 const route = dialog.querySelector('[data-route]');
 for (let wait = 0; wait < 100 && route.hidden; wait++) await new Promise(resolve => setTimeout(resolve, 50));
 dialog.querySelector('[data-kind="enhancement"] input').click();
 await Promise.all(document.getAnimations().map(animation => animation.finished));
 await new Promise(resolve => requestAnimationFrame(() => requestAnimationFrame(resolve)));
 const words = dialog.querySelector('textarea'), body = dialog.querySelector('.new-item-body');
 const mockup = dialog.querySelector('[data-mockup]');
 const box = words.getBoundingClientRect();
 const style = getComputedStyle(words), line = parseFloat(style.lineHeight);
 const insets = parseFloat(style.paddingTop) + parseFloat(style.paddingBottom)
   + parseFloat(style.borderTopWidth) + parseFloat(style.borderBottomWidth);
 const short = __SHORT__, overflow = body.scrollHeight - body.clientHeight;
 if (mockup.hidden) failures.push('An Enhancement shows the Mockup line.');
 if (short) {
  if (overflow <= 0) failures.push('The body scrolls in a short window.');
  if (box.height - insets + 0.5 < 3 * line) failures.push('The text box has room for three lines.');
  if (style.position !== 'static') failures.push('The text box has a static position.');
  body.scrollTop = body.scrollHeight;
  await new Promise(resolve => requestAnimationFrame(resolve));
  if (body.scrollTop <= 0 || Math.abs(body.scrollTop - overflow) > 1)
   failures.push('The body scrolls to its end.');
  const scrolled = words.getBoundingClientRect();
  if (mockup.getBoundingClientRect().bottom > scrolled.top)
   failures.push('The text box stays below the Mockup line.');
  for (let section = words.nextElementSibling; section; section = section.nextElementSibling) {
   const bounds = section.getBoundingClientRect();
   if (bounds.height > 0 && bounds.top < scrolled.bottom)
    failures.push('The text box stays above ' + section.tagName + '.');
  }
  const windowBounds = dialog.getBoundingClientRect();
  const bodyEnd = body.getBoundingClientRect().bottom;
  for (const button of dialog.querySelectorAll('[data-cancel], button[type="submit"]')) {
   const bounds = button.getBoundingClientRect();
   if (bounds.height <= 0 || bounds.top < bodyEnd || bounds.bottom > windowBounds.bottom
       || bounds.left < windowBounds.left || bounds.right > windowBounds.right)
    failures.push(button.textContent + ' stays at the bottom of the window.');
  }
 } else {
  const view = body.getBoundingClientRect();
  const shown = Math.min(box.bottom, view.bottom) - Math.max(box.top, view.top) - insets;
  if (overflow > 0) failures.push('The body scrolls by ' + overflow + ' px at ' + innerWidth + ' by ' + innerHeight + '.');
  if (shown + 0.5 < 3 * line) failures.push('The text box shows ' + (shown / line).toFixed(2) + ' lines.');
 }
 await nativeFetch('/results', {method:'POST', body:JSON.stringify(failures)});
})();
"""
        # The screenshot path makes the probe frame fill the window.
        folder = Path(self.enterContext(tempfile.TemporaryDirectory()))
        for height in (900, 520):
            with self.subTest(height=height):
                page = bug_fixture_page(script=probe.replace("__SHORT__", json.dumps(height < 900)))
                self.assertEqual(firefox_probe_results(page, window_size=(1440, height), dark=True,
                                                       screenshot=folder / f"{height}.png"), [[]])

    def test_bug_and_enhancement_words_carry_the_mockup_choice(self) -> None:
        fields: dict[str, object] = {"request_id": "r6-" + "a" * 32, "recipient_id": OWNER, "words": "Fix the row.",
                                     "evidence": {"kind": "none"}, "images": []}
        long_words = "Long words. " * 4001
        cases = (({"kind": "question", "words": long_words}, long_words),
                 ({"kind": "bug"}, "Fix the row.\n\n" + new_item_dialog.MOCKUP_FIRST),
                 ({"kind": "enhancement", "mockup_first": False}, "Enhancement: Fix the row.\n\n" + new_item_dialog.NO_MOCKUP),
                 ({"kind": "question", "mockup_first": False}, "Fix the row."),
                 ({"kind": "task", "mockup_first": True}, "Fix the row."))
        for extra, words in cases:
            with self.subTest(extra=extra):
                request = new_item_dialog.read_request({**fields, **extra})
                self.assertEqual(new_item_dialog.request_words(request), words)
        with self.assertRaisesRegex(record_store.SubmissionError, "Invalid mockup choice"):
            _ = new_item_dialog.read_request({**fields, "kind": "bug", "mockup_first": "no"})

    def test_page_data_and_capture_size_are_checked(self) -> None:
        fields = {"kind": "page-data", "title": "The List", "rows": [["Item", "State"], ["Console", "Open"]]}
        self.assertEqual(new_item_dialog.read_evidence(fields),
                         new_item_dialog.PageDataEvidence("The List", (("Item", "State"), ("Console", "Open"))))
        section = {"label": "Items", "columns": ["Item", "State"], "rows": [["Console", "Open"]]}
        structured = new_item_dialog.read_evidence({**fields, "sections": [section]})
        self.assertEqual(structured, new_item_dialog.PageDataEvidence(
            "The List", (("Item", "State"), ("Console", "Open")),
            (new_item_dialog.PageDataSection("Items", ("Item", "State"), (("Console", "Open"),)),)))
        self.assertEqual(new_item_dialog.evidence_fields(new_item_dialog.read_evidence(fields))["rows"],
                         (("Item", "State"), ("Console", "Open")))
        _ = write_config_fixture(conf.path("review_links"),
                                 "new_item.max_capture_width=1137\nnew_item.max_capture_height=688\n")
        limits = new_item_dialog.read_new_item_limits().capture
        capture = {"place": "/console/list.html#show=open", "width": 1137, "height": 688, "dark": True}
        self.assertEqual(new_item_dialog.read_page_capture(capture, limits=limits),
                         new_item_dialog.PageCaptureRequest("/console/list.html#show=open", 1137, 688, True))
        for bad in ({"width": True}, {"width": 1138}, {"height": 689}, {"place": "//other.invalid/"}, {"dark": "true"}):
            with self.subTest(bad=bad), self.assertRaises(record_store.SubmissionError):
                _ = new_item_dialog.read_page_capture({**capture, **bad}, limits=limits)
        larger = {**capture, "width": 1440, "height": 900}
        self.assertEqual(new_item_dialog.read_page_capture(larger, limits=new_item_dialog.read_saved_item_limits().capture),
                         new_item_dialog.PageCaptureRequest("/console/list.html#show=open", 1440, 900, True))

    @unittest.skipUnless(shutil.which("firefox"), "Firefox is required for dialog behavior")
    def test_desktop_and_phone_dialogs(self) -> None:
        temporary = Path(self.enterContext(tempfile.TemporaryDirectory()))
        recipient = staff.StaffRow(OWNER, "producer", "builds", staff.StaffRoot(), current_session=OWNER)
        other = staff.StaffRow(OTHER_RECIPIENT, "producer", "cargo-liner", staff.StaffRoot(),
                               current_session=OTHER_RECIPIENT)
        morty = staff.StaffRow(LIST_PRODUCER, "producer", "morty", staff.StaffRoot(),
                               current_session=staff.StaffId("fixture-morty-session"))
        snapshot = staff.StaffSnapshot((recipient, other, morty))
        _ = self.enterContext(patch.object(staff, "snapshot", return_value=snapshot))
        _ = self.enterContext(patch.object(review_submissions, "_identify_image", autospec=True,
                                           side_effect=identify_fixture_image))
        fixtures = {width: DialogFixture(temporary / str(width)) for width in (1440, 390)}
        for fixture in fixtures.values():
            configuration = fixture.root / "config"
            configuration.mkdir(parents=True)
            _ = (configuration / "console.conf").write_text(
                f"page.builds.owner={OWNER}\npage.list.owner={morty.id}\n")
        capture_dialogs(fixtures)
        for width, fixture in fixtures.items():
            with self.subTest(width=width), patch.dict(os.environ, fixture.environment()):
                self.assertEqual(fixture.results, [])
                records = investigation.records(OWNER)
                self.assertEqual([item.id for item in records], ["I1", "I2", "I3", "I4", "I6", "I7", "I8"])
                original = records[3]
                for report, title in zip(records[-2:], ("First queue state", "Second queue state"), strict=True):
                    self.assertEqual(report.question, "Show the queue state.")
                    assert isinstance(report.submission, new_item_dialog.ReviewSubmission)
                    self.assertEqual(report.submission.notice, new_item_dialog.DefaultSubmissionNotice.FILED_KIND_FROM_REVIEW)
                    evidence = report.submission.evidence
                    assert isinstance(evidence, new_item_dialog.PageDataEvidence)
                    self.assertEqual(evidence.title, title)
                changed, = investigation.records(OTHER_RECIPIENT)
                self.assertEqual((changed.id, changed.question), ("I5", "The replacement item."))
                for_morty, list_retry = investigation.records(LIST_PRODUCER)
                self.assertEqual((for_morty.owner, for_morty.question), (morty.id, "Check the queue for morty."))
                self.assertEqual((list_retry.owner, list_retry.question), (morty.id, "Keep these List words."))
                self.assertEqual(original.question, "The first item before replacement.")
                self.assertGreaterEqual(fixture.recipient_reads, 7)
                expired, refreshed, reopened, *owner_sends, list_expired, list_sent = fixture.wire_posts
                self.assertEqual(expired["token"], FORM_TOKEN)
                self.assertEqual(refreshed, {**expired, "token": RESTARTED_TOKEN})
                self.assertEqual(reopened, refreshed)
                self.assertEqual(list_sent, {**list_expired, "token": RESTARTED_TOKEN})
                self.assertEqual(len(owner_sends), 11)
                owner_ids = [post["request_id"] for post in owner_sends]
                self.assertEqual([owner_ids[0], owner_ids[3], owner_ids[6]], [owner_ids[1], owner_ids[4], owner_ids[7]])
                self.assertEqual(len({expired["request_id"], *owner_ids}), 9)
                first, retry = fixture.posts[:2]
                self.assertEqual(first, retry)
                self.assertEqual(first.kind, review_submissions.SubmissionKind.BUG)
                self.assertEqual(first.recipient_id, OWNER)
                self.assertEqual(first.evidence.kind, "page-data")
                self.assertEqual(first.images, ())
                self.assertEqual(list(fixture.uploaded.values()), [[("pasted.png", base64.b64decode(PNG))]] * 3)
