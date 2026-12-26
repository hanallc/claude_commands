"""Share the List page test fixture: config files, browsers, page helpers and the test order."""
from __future__ import annotations
import html
import http.client
import io
import json
import os
import re
import shlex
import shutil
import socket
import subprocess
import tempfile
import threading
import time
import unittest
from collections.abc import Callable, Generator, Mapping
from contextlib import contextmanager, redirect_stdout, suppress
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import BinaryIO, ClassVar, Concatenate, Literal, NotRequired, TypedDict, cast, final, override
from unittest.mock import Mock, patch
from urllib.parse import parse_qs, urlencode, urlsplit
from urllib.request import Request, urlopen
from uuid import uuid4
from xml.etree import ElementTree
from scripts.production import list_destination
from scripts.production import list_records
from scripts.console_text.test_support import accepting_console_text
from scripts.message import review_hold, send
from scripts.agents.remote import local_machine
from scripts.lib import atomic_file, conf, file_lock
from scripts.lib.fsync_test_support import fsync_skipped
from scripts.lib.test_hang_guard import TEST_HANG_GUARD_SECS
from scripts.lib.user_zone import user_zone
from scripts.lint.memory_test_support import write_config_fixture
from scripts.production.question_test_support import legacy_question_store
from scripts.review_links.test_page_question import question_outcome
from scripts.production import (change_review, delivery_state, investigation, item_changes, list_exchange, list_settings, record_store,
                                repeat_rule, staff, the_list, update_registration, workflow)
from scripts.review_links import list_question_delivery
from scripts.review_links import console, go_ledger, list_page, serve, settings_page, staff_names, studio_cache, studio_page
from scripts.review_links import (answer_sources, change_browser, change_page, new_item_dialog, question_answers,
                                  question_record)
from scripts.review_links import review_actions, review_items, review_page, review_submissions, save_fault, send_hold, waiting_presses
from scripts.review_links.browser_test_support import Chrome, MarionetteFirefox, firefox_probe_results, shared_firefox, write_workflow_fixture
from scripts.review_links.change_answer_test_support import answer_as_owner
from scripts.review_links.server_test_support import ReviewLinksTestServer, started_review_server
from scripts.review_links.test_serve import HandlerCalls, new_item_notice_log, read_new_item_notices
from scripts.statusline import rebuild_row


MORTY = staff.StaffRow(staff.StaffId("536997b5-4415-4cb1-b683-d777e02e9a22"), "producer", "morty", staff.StaffRoot(),
                        current_session=staff.StaffId("536997b5-4415-4cb1-b683-d777e02e9a22"), duties=(staff.Duty.GO_COPIES,))
OWNER = staff.StaffRow(staff.StaffId("a0882376-677b-4da5-adbb-f11db9146021"), "showrunner", "sdlc", staff.StaffRoot(),
                        current_session=staff.StaffId("a0882376-677b-4da5-adbb-f11db9146021"),
                        showrunner_log=staff.ShowrunnerLog(Path("progress.log")))
OTHER = staff.StaffRow(staff.StaffId("f5636030-6745-4ff4-aeda-4c2773d18da8"), "showrunner", "builds", staff.StaffRoot(),
                        current_session=staff.StaffId("f5636030-6745-4ff4-aeda-4c2773d18da8"))
DWIGHT = staff.StaffRow(staff.StaffId("920b0a64-6eee-479e-8c07-e03e4dcd4ef6"), "producer", "dwight", staff.StaffRoot(),
                        current_session=staff.StaffId("920b0a64-6eee-479e-8c07-e03e4dcd4ef6"))
NOW = datetime(2026, 11, 16, 18, tzinfo=UTC)
STATE_CHIPS = {
    list_records.ItemState.NEW: list_page.ListChip.NEW,
    list_records.ItemState.WORKING: list_page.ListChip.WORKING,
    list_records.ItemState.ANSWERED: list_page.ListChip.DELIVERED,
    list_records.ItemState.SCHEDULED: list_page.ListChip.SCHEDULED,
    list_records.ItemState.DELIVERED: list_page.ListChip.DELIVERED,
    list_records.ItemState.QUEUED: list_page.ListChip.NEW,
}
# Use the natedev font for the layout checks on each machine.
LAYOUT_PROOF_FONT = '<style>html:root,body .page-owner{font-family:"Noto Sans",system-ui,sans-serif}</style>'

DELIVERED_SEEN_FETCH_STUB = f"""
function withDeliveredSeenResponse(fetchAction){{
 return (path,options)=>{{
  const target=new URL(path,location.href);
  if(target.pathname.endsWith('/confirm')) return Promise.resolve(Response.json({{}}));
  if(target.pathname==={json.dumps(studio_page.PAGE_PATH)}){{
   if(options?.method==='POST' && target.search==={json.dumps("?" + list_page.DELIVERED_SEEN_QUERY)})
    return Promise.resolve(Response.json({{}}));  }}
  return fetchAction(path,options);
 }};
}}
"""


CONTRAST_SCRIPT = """
const contrastRatio=(node,property='color',pseudo=null)=>{
 const brush=document.createElement('canvas').getContext('2d');
 const style=getComputedStyle(node);
 const paint=(color,opacity=1)=>{
  brush.globalAlpha=opacity;
  brush.fillStyle=color;
  brush.fillRect(0,0,1,1);
 };
 const background=element=>{
  if(element.parentElement) background(element.parentElement);
  paint(getComputedStyle(element).backgroundColor);
 };
 const luminance=()=>{
  const [r,g,b]=Array.from(brush.getImageData(0,0,1,1).data,v=>v/255)
   .map(v=>v<=0.04045?v/12.92:((v+0.055)/1.055)**2.4);
  return 0.2126*r+0.7152*g+0.0722*b;
 };
 background(node.parentElement);
 const paper=brush.getImageData(0,0,1,1);
 if(property!=='borderTopColor') paint(style.backgroundColor,Number(style.opacity));
 const fill=luminance();
 if(!pseudo) brush.putImageData(paper,0,0);
 const text=getComputedStyle(node,pseudo);
 paint(text[property],Number(style.opacity)*(pseudo?Number(text.opacity):1));
 const ink=luminance();
 return (Math.max(ink,fill)+0.05)/(Math.min(ink,fill)+0.05);
};
"""


def without_scripts(markup: str) -> str:
    return re.sub(r'<script\b[^>]*>.*?</script>', '', markup, flags=re.DOTALL)


def complete_studio_detail(markup: str) -> str:
    return markup if markup.endswith(list_page.STUDIO_DETAIL_END) else markup + list_page.STUDIO_DETAIL_END


class FixtureCardFields(TypedDict):
    parked: bool
    visibility: list_question_delivery.WaitingForAnswer | list_question_delivery.QuestionAttention
    replies: list_page.UnreadItemReplies
    schedule: list_page.DisplayedSchedule
    mark: list_page.TopPriorityMark
    links: list_page.ListLinks
    model: list_settings.Model
    change_keys: NotRequired[frozenset[str]]


def rows_with_fixture_cards[**P](
    render: Callable[Concatenate[list_page.ListRecord, staff_names.StaffNames, datetime, int, str,
                                 list_page.ReviewDisplay, P], str],
) -> Callable[Concatenate[list_page.ListRecord, staff_names.StaffNames, datetime, int, str,
                          list_page.ReviewDisplay, P], str]:
    """Put card details in rows for tests that supply their own HTTP responses."""
    def render_row(entry: list_page.ListRecord, names: staff_names.StaffNames, today: datetime, index: int,
                   secret: str, reviews: list_page.ReviewDisplay, /, *args: P.args, **kwargs: P.kwargs) -> str:
        row = render(entry, names, today, index, secret, reviews, *args, **kwargs)
        # The browser fixture includes the detail that Studio reads when the row opens.
        fields = cast(FixtureCardFields, cast(object, kwargs))
        item = entry.item
        links = fields["links"]
        schedule = fields["schedule"]
        parking_label = list_page.field_html("parked_until", item.parked_until, today, names, definition=workflow.FIXED) if fields["parked"] else ""
        body = list_page.details(
            entry, today, secret, reviews, names, fields["visibility"], fields["replies"],
            parking_label=parking_label, schedule=schedule, mark=fields["mark"],
            progress=list_page.item_progress(item, names, schedule),
            routing=list_page.list_routing(names.members, conf.read("review_links")),
            linked_items=list_page.sequence_html(entry, links.group(item, today, model=fields["model"]), names.members, secret, definition=workflow.FIXED),
            change_keys=fields.get("change_keys", frozenset()), links=links, definition=workflow.FIXED,
        )
        revision = list_page.detail_revision(item, body, secret)
        start, end, _ = row.rpartition("</td></tr></tbody>")
        assert end
        start = re.sub(r'data-detail-revision="[^"]+"', f'data-detail-revision="{revision}"', start, count=1)
        return start + body + end

    return render_row


# List 1088: the linked items table shows only the date of each fixture ETA.
FIXTURE_DATE = "Nov 16"
# A New item send in the live window test makes up to three real server saves and a recipient read.
# A loaded gate machine can take more than 5 s for them, so each step has 30 s; a hang still fails.
LIVE_WINDOW_STEP_MS = 30_000


AWAIT_STUDIO_FORM = r"""(row=>new Promise((resolve,reject)=>{
 const observer=new MutationObserver(ready);
 const timer=setTimeout(()=>{observer.disconnect();reject(new Error('The item form did not load.'));},6000);
 function ready(){
  const form=recordDetails(row).querySelector('[data-feedback-form]');
  // The current detail replaces an old one.
  if(form && !recordDetails(row).querySelector('[data-old-detail]')){observer.disconnect();clearTimeout(timer);resolve(form);}
 }
 observer.observe(row,{childList:true,subtree:true,attributeFilter:['data-old-detail']});ready();
}))"""


REVIEW_CARD_CONFLICT_CHECK = r"""
async function reviewCardPosition(card){
 const win=card.defaultView;
 const paint=window=>new Promise(resolve=>window.requestAnimationFrame(()=>window.requestAnimationFrame(resolve)));
 await paint(win);await paint(win.top);
 const text=card.querySelector('[data-review-body] p');
 const range=card.createRange();range.selectNodeContents(text);
 const line=range.getClientRects()[0];
 let top=line.top,left=line.left,view=win;
 while(view.frameElement){
  const frame=view.frameElement,box=frame.getBoundingClientRect();
  top+=box.top+frame.clientTop;left+=box.left+frame.clientLeft;view=frame.ownerDocument.defaultView;
 }
 const main=card.querySelector('main').getBoundingClientRect().height;
 const frame=win.frameElement;
 const height=frame?.getBoundingClientRect().height ?? win.innerHeight;
 const requested=frame && Number.parseFloat(frame.style.getPropertyValue('--review-card-height'));
 const dialog=frame?.closest('dialog'),fullscreen=dialog?.hasAttribute('data-fullscreen');
 // The item heading takes space above the frame. The desktop keeps 16 px below the window.
 const start=frame?.getBoundingClientRect().top ?? 0;
 const border=dialog ? parseFloat(win.parent.getComputedStyle(dialog).borderBottomWidth) : 0;
 const cap=win.parent.innerHeight-start-(fullscreen ? 0 : 16+border);
 return {top,left,main,height,requested,cap,
  resized:!frame || Math.abs(height-(fullscreen ? cap : Math.min(requested,cap)))<1,
  row:card.querySelector('[data-review-card-updates]').getBoundingClientRect().height,
  dark:win.matchMedia('(prefers-color-scheme:dark)').matches};
}
/** Check the card after a 409 that the test makes. The callers of pressOldReviewForm check the real reply. */
async function checkReviewCardConflict(card,layout,check,advance){
 const win=card.defaultView,request=win.fetch;
 const form=()=>card.querySelector('[data-review-form]');
 const show=card.querySelector('[data-show-record-updates]'),notice=card.querySelector('[data-review-card-notice]');
 const wait=(ready,description)=>new Promise((resolve,reject)=>{
  const observer=new win.MutationObserver(finish);
  const timer=setTimeout(()=>{observer.disconnect();reject(new Error('Timed out: '+description+'. The card says: '+notice.textContent));},8000);
  function finish(){
   if(ready()){clearTimeout(timer);observer.disconnect();resolve();}
  }
  observer.observe(card.body,{attributes:true,childList:true,subtree:true});finish();
 });
 const submit=()=>form().requestSubmit(form().querySelector('[value="works"]'));
 const revision=form().elements.revision.value,original=form();
 const nextBody='The source changed while the card was open.';
 const reason='Open the change on its List item. '.repeat(20).trim();
 let posts=0,status;
 win.fetch=async(url,options)=>{
  if(options?.method!=='POST' || url!==win.location.pathname) return request.call(win,url,options);
  posts++;
  // Submit a linked Change form that lost its List address.
  const body=new win.URLSearchParams(options.body);
  body.delete('list_copy');
  body.delete('list_item');
  body.set('studio_item','');
  const response=await request.call(win,url,{...options,body});
  status=response.status;
  if(status!==409) return response;
  return win.Response.json({...await response.json(),reason},{status,headers:response.headers});
 };
 try{
  const before=await reviewCardPosition(card);
  await advance();
  // A refusal comes from a server that has read the change.
  const end=performance.now()+8000;
  const readRevision=async()=>{
   const page=card.createElement('template');
   page.innerHTML=await (await request.call(win,win.location.href,{cache:'no-store'})).text();
   return page.content.querySelector('[data-card-body]').content.querySelector('[name="revision"]').value;
  };
  while(await readRevision()===revision)
   if(performance.now()>end) throw new Error('Timed out: the server reads the changed source');
  submit();
  await wait(()=>!show.hidden && !original.dataset.sending,'the refused card offers Show updates');
  const after=await reviewCardPosition(card);
  const marker=notice.textContent;
  check(before.dark && after.dark,'The Review card uses dark mode.');
  check(before.resized && after.resized,'The frame takes the height the card requests, up to the cap.');
  check(before.row===52 && after.row===52,'The status row keeps the same 52 pixel height.');
  check(Math.abs(after.top-before.top)<0.5 && Math.abs(after.left-before.left)<0.5 &&
   before.main===after.main && before.height===after.height && before.requested===after.requested,'A 409 keeps the text and card in place. '+JSON.stringify({before,after}));
  if(layout==='cap') check(before.requested>before.height && Math.abs(before.height-before.cap)<1,
   'The tall card reaches the iframe height cap.');
  if(layout==='phone') check(win.top.innerWidth===390 && win.frameElement.closest('dialog').hasAttribute('data-fullscreen'),
   'The phone card fills the List dialog at 390 pixels.');
  if(layout==='standalone') check(win===win.top,'The standalone card runs outside an iframe.');
  check(status===409 && marker===reason && notice.title===marker,
   'The fixed row shows the refusal and keeps the full reason in its title.');
  check(form()===original && form().elements.revision.value===revision &&
   !card.querySelector('[data-review-body]').textContent.includes(nextBody),
   'A 409 keeps the old body and signed form.');
  submit();
  check(posts===1,'The old form cannot submit while Show updates is available.');
  const edited='Keep the edit made while Show updates is available.';
  form().elements.feedback.value=edited;
  form().elements.feedback.dispatchEvent(new win.Event('input',{bubbles:true}));
  show.click();
  await wait(()=>show.hidden,'Show updates shows the current card');
  check(form().elements.revision.value!==revision && notice.textContent===marker &&
   form().elements.feedback.value===edited && card.querySelector('[data-review-body]').textContent.includes(nextBody),
   'Show updates applies the new revision and keeps the edit and failure reason.');
  const words=card.querySelectorAll('textarea');
  check(words.length===1 && words[0]===form().elements.feedback && !words[0].readOnly,
   'Show updates keeps one editable draft.');
  return {before,after};
 }finally{
  win.fetch=request;
 }
}
/** Press Works on a form that became old. The page gets the real reply of the server. */
async function pressOldReviewForm(card,words,advance){
 const win=card.defaultView,request=win.fetch,form=card.querySelector('[data-review-form]');
 await advance();
 form.elements.feedback.value=words;
 form.elements.feedback.dispatchEvent(new win.Event('input',{bubbles:true}));
 const reply=new Promise((resolve,reject)=>{
  win.fetch=async(url,options)=>{
   try{
    const response=await request.call(win,url,options);
    if(options?.method==='POST' && url===win.location.pathname)
     resolve({status:response.status,...await response.clone().json()});
    return response;
   }catch(error){reject(error);throw error;}
  };
 });
 form.requestSubmit(form.querySelector('[value="works"]'));
 return reply;
}
"""


# Tests run in name order, so a test that closes an idle shared browser makes the next user start a new one.
# load_tests runs these tests where the close starts no new browser. Each close stays, so peak memory stays.
_RUNS_FIRST: set[str] = set()
_RUNS_LAST: set[str] = set()


def closes_idle_firefox[**P](test: Callable[P, None]) -> Callable[P, None]:
    """Run the test first, before a test opens the shared Firefox that it closes."""
    _RUNS_FIRST.add(test.__name__)
    return test


def closes_idle_chrome[**P](test: Callable[P, None]) -> Callable[P, None]:
    """Run the test last, after the last test that uses the class Chrome that it closes."""
    _RUNS_LAST.add(test.__name__)
    return test


WAIT_FOR_LIST_CHANGE = r"""
 const changed=test=>new Promise(resolve=>{
  const observer=new MutationObserver(ready);
  function ready(){if(test()){observer.disconnect();resolve();}}
  observer.observe(document.body,{attributes:true,childList:true,subtree:true,characterData:true});
  ready();
 });
"""


def sequence_section(markup: str) -> ElementTree.Element:
    body = markup.split('<section class="item-sequence"', 1)[1].split('</section>', 1)[0]
    return ElementTree.fromstring(re.sub(r' (data-[a-z-]+|hidden)(?=[ >])', r' \1=""', f'<section{body}</section>'))


def sequence_numbers(section: ElementTree.Element) -> list[list[int]]:
    return [[int(box.attrib["data-sequence-number"]) for box in column.findall("ol/li")]
            for column in section.findall(".//ol[@class='sequence-line']/li")]


class ListPageFixture(unittest.TestCase):
    root: Path = Path()

    browser_root: ClassVar[Path]

    _chrome: ClassVar[Chrome | None] = None

    _test_chrome: Chrome | None = None

    _firefox: ClassVar[MarionetteFirefox | None] = None

    _card_fixture_lock: ClassVar[threading.Lock] = threading.Lock()

    @classmethod
    @override
    def setUpClass(cls) -> None:
        cls.enterClassContext(accepting_console_text())
        cls.browser_root = Path(cls.enterClassContext(tempfile.TemporaryDirectory(prefix="list-page-class-")))
        cls._chrome = None
        cls._firefox = None
        config = cls.browser_root / "config"
        config.mkdir()
        _ = write_config_fixture(config / "the_list.conf", "series_run_limit=730\nmax_tags=3\n")
        _ = write_config_fixture(config / "send.conf")
        _ = write_config_fixture(config / "production.conf", "# whole: 20..\nquestion_title_max_chars=100\n")
        write_workflow_fixture(config)
        _ = (config / "statusline.conf").write_text(
            "role.showrunner=#a379fd\nrole.unit-director=#ffaf02\n"
            + "role.producer=#90fe42\nrole.worker=#ff0404\n")
        _ = write_config_fixture(config / "review_links.conf",
            "# whole: 1..20\nfeedback_rows=5\n# whole: 1..20\nreview_words_rows=4\n"
            + "# whole: 1..1440\nlater_soon_minutes=60\n"
            + "later_morning=09:00\n"
            + "later_week_day=Monday\nlater_week_time=09:00\n"
            + "# whole: 1..60\npark_time_step_minutes=15\n"
            + "# range: 5..300\npage_refresh_seconds=15\n# whole: 1..80\nlist_log_max_height_rem=16\n"
            + "# whole: 1..300\npage_request_timeout_seconds=15\n"
            + "# whole: 1..5000\ncard_fade_out_ms=450\n# whole: 1..5000\ncard_fade_in_ms=600\n"
            # Undo is off, so each send saves at once; test_send_hold and test_serve check the wait.
            + "# whole: 0..60\nundo_seconds=0\n"
            + "# range: 0.5..60\nframe_retry_seconds=2\n"
            + "# range: 0.001..\ntailscale_check_seconds=60\n"
            + "# range: 0.001..\nsnapshot_sweep_seconds=3600\n"
            + "# range: 0..\nsnapshot_retention_seconds=604800\n"
            + "# range: 0..365\nchange_image_unclaimed_days=14\n"
            + "# range: 1..600\nstaff_snapshot_seconds=60\n"
            + "# range: 0.001..\ncode_check_seconds=5\n"
            + "# whole: 1..65535\nserver_port=8765\n"
            + "changes_first_root=natedev\nreview_attachments_root=review-attachments\n")
        _ = (config / "console.conf").write_text(
            "page.studio.label=Studio\npage.studio.icon=clapperboard\npage.studio.title=The Studio\n"
            + "page.studio.url=python:scripts.review_links.studio_page:page_url\n"
            + "page.studio.items=python:scripts.review_links.list_page:waiting_updates\n"
            + "# range: 0.001..86400\nstatus.round_trip_limit_seconds=1\n"
            + "# range: 0.001..86400\nstatus.render_limit_seconds=1\n"
            + "# range: 0.001..86400\nstatus.reading_delay_seconds=1\n"
            + "# range: 0.001..86400\nstatus.list.age_limit_seconds=45\n"
            + "# range: 0.001..86400\nstatus.review.age_limit_seconds=45\n")

    def render_card_fixture(self, root: Path, *, include_counts: bool = True, defer_counts: bool = False,
                            status: change_page.DeliveryStatus | Literal["standalone"] = "standalone",
                            review_records: list_page.ReviewRecords | list_page.LinkedReviewRead = list_page.LinkedReviewRead.FROM_DISK,
                            query: str = "") -> bytes:
        """Build row and card fixtures for the tests that supply their own responses."""
        with (self._card_fixture_lock,
              patch.object(list_page, "item_rows", new=rows_with_fixture_cards(list_page.item_rows))):
            return list_page.render(root, include_counts=include_counts, defer_counts=defer_counts,
                                    status=status, review_records=review_records, query=query)

    def chrome(self) -> Chrome:
        cls = type(self)
        browser = cls._chrome
        if browser is None or browser.closed or browser.process.poll() is not None:
            if browser is not None:
                browser.close()
            root = Path(tempfile.mkdtemp(dir=cls.browser_root, prefix="chrome-"))
            browser = Chrome(root)
            cls._chrome = browser
            cls.addClassCleanup(browser.close)
        if self._test_chrome is not browser:
            self._test_chrome = browser
            self.addCleanup(browser.close_test_pages)
        return browser

    def check_studio_delta_refresh(self, browser: Literal["chrome", "firefox"]) -> None:
        for number in range(1, 25):
            kind = list_records.ItemType.BUG if number == 12 else list_records.ItemType.TASK
            _ = self.add(f"Studio item {number}", number=number, item_type=kind)
        removed = list_records.folder(MORTY.id) / "L2.md"
        results: list[object] = []
        complete = threading.Event()
        clock_due = threading.Event()
        refresh_trace: list[str] = []

        case = self
        probe = r'''<script>
(async()=>{
 const failures=[],check=(ok,message)=>{if(!ok) failures.push(message);};
 const row=number=>document.querySelector('[data-number="'+number+'"]');
 const wait=test=>new Promise((resolve,reject)=>{
  const observer=new MutationObserver(ready);
  const timer=setTimeout(()=>{observer.disconnect();reject(new Error('Studio did not apply the refresh.'));},6000);
  function ready(){if(test()){observer.disconnect();clearTimeout(timer);resolve();}}
  observer.observe(document.body,{childList:true,subtree:true,attributes:true});ready();
 });
 const paint=()=>new Promise(resolve=>requestAnimationFrame(()=>requestAnimationFrame(resolve)));
 const refreshPage=()=>dispatchEvent(new MessageEvent('message',{source:parent,origin:location.origin,data:'console-shown'}));
 const fetchPage=window.fetch;
 const titlePosts=[];
 let replies=[],continued=0;
 const words=()=>recordDetails(row(12)).querySelector('textarea[name="words"]');
 let initialTag,original;
 const statusLine=document.querySelector('[data-page-status]');
 let responseType,etag,requestedTag,requestedDelta,change,reportFirst;
 const firstResponse=new Promise(resolve=>reportFirst=resolve);
 window.fetch=async(path,options)=>{
  if(options?.method==='POST' && new URLSearchParams(options.body).get('action')==='edit-title') titlePosts.push(new URLSearchParams(options.body));
  if(path===location.pathname && replies.length){
   const status=replies.shift();
   if(status===202) continued++;
   check(statusLine.dataset.state!=='Failed','A pending read keeps its status.');
   check(row(3)===original && document.activeElement===words() && words().value==='Keep this Studio draft.',
    'A pending read keeps the rows and the focused draft.');
   check(new Headers(options.headers).get('If-None-Match')===initialTag,'A pending read keeps the same base.');
   check(new Headers(options.headers).get('X-Studio-Refresh')===(status===202 && continued<3 ? 'new' : 'next'),
    'The first request starts a read, and the next request continues it.');
   return new Response(null,{status,headers:{'X-Studio-Refresh':'next'}});
  }
  const response=await fetchPage(path,options);
  if(path===location.pathname && options?.method!=='POST' && !options?.headers?.['X-Studio-Rows']){
   responseType=response.headers.get('Content-Type');
   etag=response.headers.get('ETag');
   const headers=new Headers(options.headers);
   requestedTag=headers.get('If-None-Match');
   requestedDelta=headers.get(DELTA_HEADER);
   change=responseType===DELTA_MEDIA ? await response.clone().json() : null;
   reportFirst(response.clone());
  }
  return response;
 };
 try{
  check(!row(24),'The first response omits the last row.');
  const bug=document.querySelector('[data-filter-row="type"] [data-filter-value="bug"]');
  check(bug.dataset.filterCount==='1' && document.querySelector('[data-list-count]').textContent.startsWith('24 of 24'),
   'The filters count all items before the other rows arrive.');
  await wait(()=>row(24));
  check(document.querySelectorAll('[data-list-item]').length===24,'All 24 rows arrive once.');
  const card=()=>row(12);
  card().querySelector('.list-toggle').click();
  await wait(words);
  words().focus({preventScroll:true});words().value='Keep this Studio draft.';
  words().dispatchEvent(new Event('input',{bubbles:true}));
  const headTop=()=>card().querySelector('.list-row').getBoundingClientRect().top;
  scrollTo({top:headTop()+scrollY-document.querySelector('.page-top').offsetHeight-55,behavior:'instant'});
  await paint();
  const top=headTop();
  check(scrollY>0 && top>0 && top<innerHeight,'The open card is visible after scrolling.');
  const initial=document.querySelector('[data-list]');
  const kept=row(4);original=row(3);
  const nodes=()=>document.querySelectorAll('[data-list-item] *').length;
  const initialNodes=nodes();
  initialTag=statusLine.dataset.studioEtag;
  refreshPage();
  const first=await firstResponse;
  await paint();
  check(first.status===304 && (await first.text())==='' && requestedDelta==='1' && requestedTag===initialTag && etag===initialTag,
   'The first refresh validates the page without a body.');
  check(initial.isConnected && original===row(3),'The unchanged response keeps the page.');
  check(!performance.getEntriesByType('resource').some(entry=>entry.name.includes('?counts=1')),
   'The first render needs no counts request.');
  replies=[202,503];
  refreshPage();
  await wait(()=>statusLine.dataset.state==='Failed');
  check(statusLine.querySelector('[data-status-reason]').textContent==='HTTP 503' && continued===1,
   'A real error after a pending read shows its reason.');
  refreshPage();
  await wait(()=>statusLine.dataset.state==='Live');
  replies=[202,202];
  const {titleRequest,titleToken}=card().dataset;
  const tasks=[];
  const observer=PerformanceObserver.supportedEntryTypes.includes('longtask') ?
   new PerformanceObserver(list=>tasks.push(...list.getEntries())) : null;
  observer?.observe({type:'longtask'});
  const table=original.parentNode;
  let shown=etag;
  for(const [step,applied,number] of [
   ['change',()=>row(3)?.querySelector('strong').textContent==='Studio item 3 changed',3],
   ['add',()=>Boolean(row(25)),25],
   ['remove',()=>!row(2),2],
  ]){
   const saved=await fetch('/fixture/'+step,{method:'POST'});
   if(!saved.ok) throw new Error('The fixture could not '+step+' a row.');
   refreshPage();
   await wait(applied);
   await paint();
   check(responseType===DELTA_MEDIA && requestedTag===shown && change?.base===shown && etag!==shown,
    step+' receives a delta from the displayed ETag.');
   const timing=document.querySelector('[data-status-render]');
   check(timing.textContent==='render 0.07 s' && timing.title==='Median 5.15 s of the last 6 renders.',
    step+' uses the delta header time and build history.');
   if(step==='remove') check(change?.removed.length===1 && change.removed[0].endsWith('/L'+number) && change.rows==='',
    'The removed row is the only change.');
   else check(change?.rows.match(/<tbody data-list-item/g)?.length===1 && change.rows.includes('data-number="'+number+'"'),
    step+' sends only the changed row.');
   check(step==='change' ? !change?.order : change?.order.length===(step==='add' ? 25 : 24),
    step+' sends the order only when it changes.');
   check(recordIsOpen(card()) && words()?.value==='Keep this Studio draft.' && document.activeElement===words(),
    step+' keeps the open card, draft and focus.');
   check(Math.abs(headTop()-top)<2,step+' keeps the open row at its scroll position.');
   check(row(4)===kept && !original.isConnected,step+' replaces only the changed rows.');
   if(step==='change'){
    check(continued===3 && statusLine.dataset.state!=='Failed','Two pending reads precede the delta.');
    tasks.push(...(observer?.takeRecords() ?? []));
    observer?.disconnect();
    check(tasks.every(task=>task.duration<=100),'No changed refresh task exceeds 100 ms.');
    check(table===row(3).parentNode && initial.isConnected,'A title change keeps the table and the list in place.');
    check(nodes()===initialNodes,'A title change keeps the node count stable.');
   }
   shown=etag;
  }
  const filter=value=>document.querySelector('[data-filter-row="type"] [data-filter-value="'+value+'"]');
  filter('bug').click();
  const onlyBugs=()=>filter('bug').getAttribute('aria-pressed')==='true' && !card().hidden && row(3).hidden;
  check(onlyBugs(),'The Bug filter shows the bug and hides the task.');
  const status=document.querySelector('[data-page-status]');
  const readAt=Number(status.dataset.readAt);
  const age=()=>status.querySelector('[data-status-age]').textContent;
  Date.now=()=>(readAt+65)*1000;
  await wait(()=>age()==='1 min ago');
  const renewed=await fetch('/fixture/clock',{method:'POST'});
  if(!renewed.ok) throw new Error('The fixture could not renew the data time.');
  refreshPage();
  await wait(()=>age()==='0 s ago');
  check(responseType===DELTA_MEDIA && requestedTag===shown && change?.base===shown && etag!==shown,
   'The clock refresh receives a delta from the displayed ETag.');
  check(change?.rows==='' && change.removed.length===0 && !change.order,
   'The clock refresh sends no changed rows.');
  check(onlyBugs() && recordIsOpen(card()) && words()?.value==='Keep this Studio draft.',
   'The clock refresh keeps the Bug filter and the open draft.');
  filter('all').click();
  check(!row(3).hidden && row(3).querySelector('strong').textContent==='Studio item 3 changed',
   'The All filter restores the task with its updated title.');
  check(titleRequest && titleToken && card().dataset.titleRequest===titleRequest && card().dataset.titleToken===titleToken,
   'The kept row retains its signed title request across the deltas.');
  const title=()=>card().querySelector('[data-label="Item"] strong').textContent;
  const editTitle=()=>{
   card().querySelector('[data-edit-title]').click();
   return card().querySelector('[data-title-editor]:not([hidden])');
  };
  const unchanged=editTitle();
  unchanged.requestSubmit();
  check(unchanged.hidden && title()==='Studio item 12' && titlePosts.length===0,
   'Saving the same title leaves the title unchanged.');
  const edit=editTitle();
  check(edit.dataset.request===titleRequest && edit.dataset.token===titleToken,
   'The second edit uses the same signed title request.');
  edit.elements.title.value='Edit the kept Studio row';
  edit.requestSubmit();
  await wait(()=>title()==='Edit the kept Studio row');
  check(titlePosts.length===1 && titlePosts[0].get('request').startsWith(titleRequest+'.') &&
   titlePosts[0].get('token')===titleToken,'The kept title request saves the edit.');
 }catch(error){failures.push(String(error));}
 await fetch('/fixture/results',{method:'POST',body:JSON.stringify(failures)});
})();
</script>'''.replace("DELTA_MEDIA", json.dumps(studio_page.DELTA_MEDIA)).replace(
            "DELTA_HEADER", json.dumps(studio_page.DELTA_HEADER)).encode()

        class Handler(serve.ReviewLinksHandler):
            @override
            def studio_response(self, shown: studio_cache.StudioPage | studio_cache.OldStudioPage, delivery: bool,
                                request_started: float, *, conditional: bool, seen: str,
                                waiting: tuple[waiting_presses.WaitingPress, ...]) -> None:
                page = shown.page if isinstance(shown, studio_cache.OldStudioPage) else shown
                previous = page.previous.etag if isinstance(page.previous, studio_cache.PreviousStudioRender) else ""
                refresh_trace.append(
                    f"{self.path} requested {self.headers.get('If-None-Match')} "
                    + f"delta {self.headers.get(studio_page.DELTA_HEADER)}. Current {page.etag}. Previous {previous}."
                )
                super().studio_response(shown, delivery, request_started, conditional=conditional, seen=seen, waiting=waiting)

            @override
            def send_encoded_response(self, status: int, content: bytes, content_type: str,
                                      headers: dict[str, str], prepared: bytes, *, cache_gzip: bool = False) -> None:
                if content_type == studio_page.DELTA_MEDIA:
                    headers[studio_page.RENDER_HEADER] = "0.07,5.15,6"
                if (self.path == studio_page.PAGE_PATH and content_type.startswith("text/html")
                        and self.is_page_load()):
                    content = content.replace(b'</body>', probe + b'</body>')
                    prepared = b''
                super().send_encoded_response(status, content, content_type, headers, prepared, cache_gzip=cache_gzip)

            @override
            def do_POST(self) -> None:
                match self.path:
                    case "/fixture/change":
                        _ = the_list.update(MORTY.id, "L3", {"title": "Studio item 3 changed"}, source="morty")
                    case "/fixture/add":
                        _ = case.add("Studio item 25", number=25)
                    case "/fixture/remove":
                        removed.unlink()
                    case "/fixture/clock":
                        cache = cast(serve.ReviewLinksServer, self.server).studio_cache
                        with patch.object(time, "time", return_value=NOW.timestamp() + 65):
                            clock_due.set()
                            started = time.monotonic()
                            _ = cache.refresh(studio_cache.START_QUERY, started, started + TEST_HANG_GUARD_SECS)
                            clock_due.clear()
                            cache.close()
                    case "/fixture/results":
                        length = int(self.headers.get("Content-Length", "0"))
                        results.append(cast(object, json.loads(self.rfile.read(length))))
                        complete.set()
                    case _:
                        super().do_POST()
                        return
                self.send_response(204)
                self.end_headers()

        with (patch.object(serve, "ReviewLinksHandler", Handler),
              patch.object(serve, "loaded_module_stamps", return_value={}),
              patch.object(serve, "tailscale_ip", return_value="127.0.0.1"),
              patch.object(serve.ReviewLinksServer, "list_review_records",
                           return_value=list_page.LinkedReviewRead.FROM_DISK),
              patch.object(list_page, "recover_pending"),
              # The fixture controls when Studio renders a page again for its clock text.
              patch.object(studio_cache, "clock_seconds", side_effect=lambda: 0.0 if clock_due.is_set() else 3600.0),
              started_review_server(("127.0.0.1", 0), self.root / "reviews") as server):
            thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True)
            thread.start()
            destination = f"http://127.0.0.1:{server.server_port}{studio_page.PAGE_PATH}"
            try:
                if browser == "chrome":
                    chrome = self.chrome()
                    chrome.navigate(destination)
                    try:
                        self.assertTrue(complete.wait(20), "Chrome did not report the Studio refresh.")
                    finally:
                        chrome.navigate("about:blank")
                else:
                    firefox = self.firefox()
                    with firefox.single_origin_page(destination, 1440, 960, reduced_motion=True):
                        if not complete.wait(20):
                            self.fail(firefox.probe_failure("Firefox did not report the Studio refresh."))
            finally:
                server.shutdown()
                thread.join(TEST_HANG_GUARD_SECS)
        self.assertEqual(results, [[]], "\n".join(refresh_trace))
        self.assertEqual(list_records.load(MORTY.id, "L12").title, "Edit the kept Studio row")

    @classmethod
    def firefox(cls) -> MarionetteFirefox:
        # The process shares one Firefox; a test that closes it to free memory gets a new one later.
        cls._firefox = shared_firefox()
        return cls._firefox

    def firefox_view(self, destination: str, path: Path | None, width: int, height: int,
                     complete: threading.Event | None = None, *, dark: bool = False
                     ) -> subprocess.CompletedProcess[str]:
        # The shared Firefox also shows a page narrower than its window.
        try:
            browser = self.firefox()
            with browser.page(destination, width, height, dark=dark):
                if complete is None:
                    browser.wait_for_load(destination)
                elif not complete.wait(45):
                    raise TimeoutError(browser.probe_failure("Firefox did not report the page result."))
                if path is not None:
                    browser.screenshot(path)
        except (OSError, RuntimeError) as error:
            raise RuntimeError(f"Firefox could not show {destination}. {error}") from error
        return subprocess.CompletedProcess(destination, 0, "", "")

    def firefox_probe(self, page: bytes, *, window_size: tuple[int, int] | None = None) -> list[list[str]]:
        return firefox_probe_results(page, window_size=window_size or (1366, 768))

    def check_live_window_send(self, *, lose_reply: bool, kind: str = "investigation") -> None:
        root = self.root / "reviews"
        _ = write_config_fixture(conf.path("console"), f"page.list.owner={MORTY.id}\n")
        _ = write_config_fixture(conf.path("producer_map"))
        words = "Keep the wait time next to the queue name."
        saved: list[tuple[int, Mapping[str, object]]] = []
        lost: list[int] = []
        new_item_posts = HandlerCalls()
        notice_recorded = threading.Event()
        probe = r"""<script>
(async()=>{
 const result=document.createElement('p');
 result.id='probe-results';
 const until=(element,ready,step)=>new Promise((resolve,reject)=>{
  const observer=new MutationObserver(finish);
  const started=performance.now();
  const timer=setTimeout(()=>{
   observer.disconnect();
   const dialog=document.querySelector('#review-new-item');
   const send=dialog.querySelector('[type="submit"]');
   const error=dialog.querySelector('.new-item-error');
   reject(new Error(step+' did not settle. '+JSON.stringify({
    open:dialog.open,disabled:send.disabled,error:error.textContent,hidden:error.hidden,
    ms:Math.round(performance.now()-started)
   })));
  },__STEP_MS__);
  function finish(){
   if(ready()){clearTimeout(timer);observer.disconnect();resolve();}
  }
  observer.observe(element,{attributes:true,subtree:true,childList:true});finish();
 });
 try {
  const dialog=document.querySelector('#review-new-item');
  const send=dialog.querySelector('[type="submit"]');
  const words=dialog.querySelector('textarea');
  const error=dialog.querySelector('.new-item-error');
  document.querySelector('[data-owner-new]').click();
  const includePage=dialog.querySelector('[name="include_page"]');
  if(includePage.checked) includePage.click();
  const producer=()=>[...dialog.querySelectorAll('[name="recipient_id"]')]
   .find(input=>input.value===__PRODUCER__);
  await until(dialog,producer,'Recipient selection');
  if(!sessionStorage.getItem('probe-producer-selected')){
   if(dialog.querySelector('[name="recipient_id"]:checked')) throw new Error('New item starts with a selected producer.');
   dialog.querySelector('[name="kind"][value="investigation"]').click();
   producer().click();
   sessionStorage.setItem('probe-producer-selected','yes');
   result.textContent=JSON.stringify([]);
   document.body.append(result);
   return;
  }
  if(!producer().checked) throw new Error('New item lost the selected producer on reload.');
  dialog.querySelector('[name="kind"][value="'+__KIND__+'"]').click();
  words.value=__WORDS__;
  words.dispatchEvent(new Event('input',{bubbles:true}));
  if(send.disabled) throw new Error('Send is disabled with the saved producer selected.');
  let filed=false;
  document.addEventListener('review-item-created',()=>{filed=true;},{once:true});
  const settled=()=>filed || dialog.open && !error.hidden && !send.disabled;
  send.click();
  if(dialog.open) throw new Error('Send did not close the window.');
  if(__RETRY__){
   await until(document.body,()=>filed || dialog.open,'The repeated Send');
   if(dialog.open) throw new Error('A lost reply opened the window again.');
  }
  await until(document.body,settled,'Send');
  if(!filed || dialog.open) throw new Error(error.textContent || 'The List did not confirm the item.');
  const receipt = document.querySelector('[data-report-receipt]')?.textContent;
  if(__KIND__==='bug' && receipt !== 'List item 1. Owner morty. Producer morty.')
   throw new Error('The report receipt shows: ' + receipt);
  result.textContent=JSON.stringify([]);
 } catch(error){
  result.textContent=JSON.stringify([String(error)]);
 }
 document.body.append(result);
})();
</script>"""
        probe = probe.replace("__WORDS__", json.dumps(words)).replace("__RETRY__", json.dumps(lose_reply))
        probe = probe.replace("__KIND__", json.dumps(kind)).replace("__PRODUCER__", json.dumps(MORTY.id))
        probe = probe.replace("__STEP_MS__", str(LIVE_WINDOW_STEP_MS))

        @final
        class Probe(serve.ReviewLinksHandler):
            @override
            def new_item_post(self) -> None:
                with new_item_posts.running():
                    super().new_item_post()

            @override
            def send_encoded_response(self, status: int, content: bytes, content_type: str,
                                      headers: dict[str, str], prepared: bytes, *, cache_gzip: bool = False) -> None:
                if self.path == studio_page.PAGE_PATH and content_type.startswith("text/html"):
                    content = content.replace(b"</body>", probe.encode() + b"</body>", 1)
                    prepared = b""
                super().send_encoded_response(status, content, content_type, headers, prepared, cache_gzip=cache_gzip)

            @override
            def json_response(self, status: int, fields: Mapping[str, object], *,
                              hold: send_hold.HoldHeader | None = None,
                              hold_outcome: Literal["undone", "missing", "confirmed", "result"] | None = None,
                              fault: save_fault.SaveFault | None = None) -> None:
                if self.command == "POST" and self.path == review_page.NEW_ITEM_PATH and "id" in fields:
                    saved.append((status, fields))
                if lose_reply and self.command == "POST" and self.path == review_page.NEW_ITEM_PATH and len(lost) < 2:
                    lost.append(status)
                    self.close_connection = True
                    return
                super().json_response(status, fields, hold=hold, hold_outcome=hold_outcome, fault=fault)

        with (patch.dict(os.environ, {"XDG_STATE_HOME": str(self.root / "key-state"),
                                     "REBUILD_NEEDS_DIR": str(self.root / "rebuild-needs")}),
              patch.object(serve, "tailscale_ip", return_value="127.0.0.1"),
              patch.object(serve, "loaded_module_stamps", return_value={}),
              new_item_notice_log(self.root, MORTY.id, recorded=notice_recorded) as log,
              ReviewLinksTestServer(("127.0.0.1", 0), root) as server):
            server.RequestHandlerClass = Probe
            thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True)
            thread.start()
            try:
                url = f"http://127.0.0.1:{server.server_port}{studio_page.PAGE_PATH}"
                browser = self.chrome()
                first_page = browser.dom(url, "probe-results", reduced_motion=True, window_size=(1280, 900))
                result = browser.dom(url, "probe-results", reduced_motion=True, window_size=(1280, 900),
                                     keep_storage=True)
            finally:
                server.shutdown()
                thread.join()
                self.assertTrue(new_item_posts.wait_until_none_run(), "The New item request did not finish.")
                server.finish_new_item_deliveries()
            marker = '<p id="probe-results">'
            for page in (first_page, result):
                self.assertIn(marker, page.stdout, page.stderr)
                failures = cast(list[str], json.loads(html.unescape(page.stdout.split(marker, 1)[1].split("</p>", 1)[0])))
                self.assertEqual(failures, [], f"The server prepared {len(saved)} saved replies.")
            record, = investigation.records(MORTY.id, include_read=True)
            row, = the_list.records(MORTY.id, include_closed=True)
            self.assertTrue(notice_recorded.wait(30), "The notice sender did not write the log.")
            notice, = read_new_item_notices(log)
            self.assertIn(words, notice["words"])
            self.assertEqual(notice["rows"], [row.id])
            first_status, first = saved[0]
            self.assertEqual(first_status, 200)
            self.assertEqual((first["id"], first["list_number"]), (record.id, row.number))
            assert isinstance(row.report, list_records.ListReport)
            report_kind = list_records.ReportKind.BUG if kind == "bug" else list_records.ReportKind.INVESTIGATION
            self.assertEqual((row.report.kind, row.report.evidence_key), (report_kind, first["key"]))
            self.assertEqual(len(lost), 2 if lose_reply else 0)
            for status, receipt in saved:
                self.assertEqual((status, receipt), (200, {**first, "version": receipt["version"]}))

    def studio_avatars(self, *producers: staff.StaffId) -> Path:
        """Point the Studio at a temporary avatar root with one picture for All and for each producer."""
        root = self.root / "avatars"
        for folder in ("all", *producers):
            (root / folder).mkdir(parents=True)
            for size in studio_page.SIZES:
                _ = (root / folder / f"01-{size}.webp").write_bytes(b"RIFF")
        return root

    def assert_studio_refresh_row_position(self, initial: str, fresh: str, offset: int, verify_growth: str) -> None:
        steps = r'''
 const paint=()=>new Promise(resolve=>requestAnimationFrame(()=>requestAnimationFrame(resolve)));
 const summary=()=>document.querySelector('[data-number="6"] .list-row');
 const header=()=>document.querySelector('.page-top').getBoundingClientRect();
 const measure=()=>{
  const status=document.querySelector('[data-page-status]');
  return {headerBottom:header().bottom,row:summary().getBoundingClientRect(),statusState:status.dataset.state,
   statusHeight:status.getBoundingClientRect().height,
   picturesHeight:document.querySelector('.studio-tabs').getBoundingClientRect().height};
 };
 await paint();
 summary().scrollIntoView({block:'start',behavior:'instant'});
 await paint();
 scrollBy({top:Math.floor(summary().getBoundingClientRect().top-header().bottom-(ROW_OFFSET)),behavior:'instant'});
 await paint();
 const earlier=measure(),offset=earlier.row.top-earlier.headerBottom;
 check(earlier.row.bottom>earlier.headerBottom && Math.abs(offset-(ROW_OFFSET))<2,
  'The open row starts at the expected offset from the header: '+offset);
 refreshMarkup=FRESH_PAGE;
 dispatchEvent(new MessageEvent('message',{source:parent,origin:location.origin,data:'console-shown'}));
 await flush();await paint();await paint();
 const later=measure();
 VERIFY_GROWTH
 check(later.headerBottom>earlier.headerBottom,'The refresh grows the header.');
 check(recordIsOpen(summary().parentElement) && later.row.top>=later.headerBottom-0.5,
  'The open row clears the new header: '+later.row.top+' vs '+later.headerBottom);
'''.replace('ROW_OFFSET', str(offset)).replace('VERIFY_GROWTH', verify_growth)
        steps = steps.replace('FRESH_PAGE', json.dumps(fresh).replace('</', '<\\/'))
        self.browser_action_sequence(steps, reduced_motion=True, add_item=False, markup=initial,
                                     open_number=6, window_size=(1280, 800))

    @contextmanager
    def studio_title_server(self) -> Generator[str]:
        config = self.root / "config" / "review_links.conf"
        _ = config.write_text(config.read_text().replace("undo_seconds=0", "undo_seconds=10"))
        with (patch.object(serve, "tailscale_ip", return_value="127.0.0.1"),
              started_review_server(("127.0.0.1", 0), self.root / "reviews") as server):
            thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True)
            thread.start()
            try:
                yield f"http://127.0.0.1:{server.server_port}{studio_page.PAGE_PATH}"
            finally:
                server.shutdown()
                thread.join(TEST_HANG_GUARD_SECS)

    @contextmanager
    def studio_title_browser(self) -> Generator[Chrome]:
        with self.studio_title_server() as page:
            browser = self.chrome()
            _ = browser.command("Emulation.setDeviceMetricsOverride", {
                "width": 1440, "height": 1000, "deviceScaleFactor": 1, "mobile": False,
            }, browser.session)
            _ = browser.command("Emulation.setEmulatedMedia", {
                "features": [{"name": "prefers-color-scheme", "value": "dark"}],
            }, browser.session)
            browser.navigate(page)
            _ = self.title_eval(browser, """
window.titleRow=number=>document.querySelector('[data-list-item][data-number="'+number+'"]');
window.titleText=number=>titleRow(number).querySelector('[data-label="Item"] strong').textContent;
window.titleWait=ready=>new Promise((resolve,reject)=>{
 const observer=new MutationObserver(check);
 const timer=setTimeout(()=>{observer.disconnect();reject(new Error('The title did not change.'));},6000);
 function check(){if(ready()){observer.disconnect();clearTimeout(timer);resolve(true);}}
 observer.observe(document.body,{childList:true,subtree:true,attributes:true,characterData:true});check();
});
""")
            yield browser

    def title_eval(self, browser: Chrome, expression: str) -> object:
        reply = browser.command("Runtime.evaluate", {
            "expression": expression, "awaitPromise": True, "returnByValue": True,
        }, browser.session)
        self.assertNotIn("exceptionDetails", reply, reply)
        return cast(dict[str, object], reply["result"]).get("value")

    def title_key(self, browser: Chrome, key: Literal["Enter", "Escape"]) -> None:
        fields = {"key": key, "code": key, "windowsVirtualKeyCode": 13 if key == "Enter" else 27}
        pressed: dict[str, object] = {**fields, "type": "rawKeyDown"}
        if key == "Enter":
            pressed.update(type="keyDown", text="\r")
        _ = browser.command("Input.dispatchKeyEvent", pressed, browser.session)
        _ = browser.command("Input.dispatchKeyEvent", {**fields, "type": "keyUp"}, browser.session)

    def title_mouse(self, browser: Chrome, kind: str, point: list[float]) -> None:
        _ = browser.command("Input.dispatchMouseEvent", {
            "type": kind, "x": point[0], "y": point[1], "button": "left", "buttons": 0 if kind == "mouseReleased" else 1,
            "clickCount": 0 if kind == "mouseMoved" else 1,
        }, browser.session)

    def render_sequence_detail(self, item: list_records.ListItem) -> str:
        root = self.root / "reviews"
        return list_page.render_item_detail(root, list_page.ListRecord(MORTY.id, item),
                                           status=change_page.DeliveryStatus(root), review_records={}).decode()

    def add_after(self, item: list_records.ListItem, *numbers: int, related: tuple[int, ...] = ()) -> None:
        """Make an item come After the named items, as the Order choice saves it."""
        _ = the_list.update(MORTY.id, item.id, {
            "related_to": related, "marks": frozenset({list_records.ItemMark.BLOCKED}),
            "blocked_by": tuple(list_records.ItemDependency(number, the_list.AFTER_CONDITION) for number in numbers),
        }, source="morty")

    def linked_overlay_fixture(self) -> list_page.ListRecord:
        leaf = self.add("Publish the last result", number=1)
        middle = self.add("Check the middle result", number=2)
        for number in range(3, 18):
            _ = self.add(f"Studio result {number}", number=number)
        source = self.add("Studio result with two checks", number=18)
        missing = self.add("An item to remove from the fixture", number=99)
        _ = the_list.update(MORTY.id, middle.id, {"related_to": (leaf.number, missing.number)}, source="morty")
        (list_records.folder(MORTY.id) / f"{missing.id}.md").unlink()
        source = the_list.update(MORTY.id, source.id, {"related_to": (middle.number,)}, source="morty")
        return list_page.ListRecord(MORTY.id, source)

    def check_studio_remove_state(self, case: Literal["receipt", "reply", "missing-state", "scoped", "last-run",
                                                   "last-run-state", "no-scoped-receipt"]) -> None:
        last_run = case in ("last-run", "last-run-state")
        if case in ("scoped", "no-scoped-receipt") or last_run:
            start = list_records.ScheduledRun(NOW + timedelta(days=1), "Check the figures.")
            rule = repeat_rule.parse("FREQ=DAILY;COUNT=1" if last_run else "FREQ=DAILY")
            series = list_records.ScheduledSeries(start, rule, list_records.series_run_limit())
            item = the_list.add(MORTY.id, "Check the figures", owner=OWNER.id, source="nate",
                                changes={"state": list_records.ItemState.SCHEDULED, "schedule": series})
        else:
            item = self.add("Check the figures")
        _ = staff.set_producer_top_item(MORTY.id, staff.TopItem(item.number))
        markup = self.render_card_fixture(self.root / "reviews", include_counts=False).decode()
        probe = r'''<script>
(async()=>{
 const failures=[],serverFetch=window.fetch.bind(window),testCase=TEST_CASE;
 const row=document.querySelector('[data-list-item]'),toggle=row.querySelector('.list-toggle');
 const lastRun=testCase.startsWith('last-run'),noReceipt=testCase==='no-scoped-receipt';
 const lost=testCase==='receipt' || testCase==='scoped' || noReceipt,closed=lastRun || noReceipt;
 const saved={item_state:closed ? 'Closed' : testCase==='scoped' ? 'Scheduled' : 'New'};
 if(lost) saved.remove_request_saved=!noReceipt;
 const form=()=>recordDetails(row).querySelector('[data-feedback-form]');
 let post,reply,snapshot,reads=0;
 window.fetch=(url,options)=>{
  if(url==='/results') return serverFetch(url,options);
  if(confirmsSave(url)) return Promise.resolve(Response.json({}));
  if(options?.method==='POST'){
   post=new URLSearchParams(options.body);
   if(lost) return Promise.resolve(saveResultMissing());
   if(closed) return new Promise(resolve=>{reply=()=>resolve(Response.json(saved));});
   return Promise.resolve(Response.json(testCase==='missing-state' ? {detail_unavailable:true} : saved));
  }
  const query=new URL(url,location.href).searchParams;
  if(query.has('item-state')){
   reads++;
   if(query.get('park-request')!==post.get('request'))
    failures.push('Readback uses the original Remove request.');
   return Promise.resolve(Response.json(saved));
  }
  return new Promise(resolve=>{snapshot=resolve;});
 };
 try{
  document.querySelector('[data-filter-row="producer"] [data-filter-value="staff:'+row.dataset.producer+'"]').click();
  toggle.click();
  await new Promise(requestAnimationFrame);
  const band=document.querySelector('.list-top-link').closest('[data-top-band]');
  const mark=row.querySelector('.list-top-mark');
  const checkPriority=stage=>{
   const empty=document.querySelector('[data-top-band="none"]');
   const correct=closed ? !band.isConnected && !mark.isConnected && empty.getClientRects().length
    : band.getClientRects().length && mark.isConnected && !empty.getClientRects().length;
   if(!correct) failures.push('The priority band and flag reflect the Remove reply '+stage+'.');
  };
  const draft='Keep these words.';
  if(noReceipt || testCase==='last-run-state'){
   form().elements.words.value=draft;
   form().elements.words.dispatchEvent(new Event('input',{bubbles:true}));
  }
  form().querySelector('[value="remove"]').click();
  if(testCase==='scoped' || closed){
   const scope=closed ? 'this' : 'all';
   const dialog=document.querySelector('.schedule-dialog[open]');
   dialog.querySelector('[value="'+scope+'"]').click();
   dialog.querySelector('[data-done]').click();
   await studioUntil(()=>post,'Remove sends the chosen scope.');
   if(post.get('scope')!==scope) failures.push('Remove uses the chosen scope.');
  }
  if(lastRun){
   await studioUntil(()=>reply,'The last run has a pending Remove.');
   toggle.click();
   toggle.click();
   if(!recordIsOpen(row)) failures.push('The panel reopens while Remove is pending.');
   reply();
  }
  await studioUntil(()=>snapshot,'Remove requests a snapshot.');
  if(lost && (reads!==1 || (!noReceipt && recordIsOpen(row))))
   failures.push('The Remove receipt confirms the action and closes the panel.');
  if(testCase==='last-run-state' && (row.dataset.state!=='Closed' ||
      row.querySelector('.list-state').textContent!=='Closed' || form().elements.words.value!==draft ||
      row.hidden===['all','closed'].includes(document.querySelector('[data-filter-row="show"] [aria-pressed="true"]').dataset.filterValue)))
   failures.push('The Closed reply updates the reopened row and keeps its draft; All and Closed show the row.');
  if(noReceipt){
   const notice=document.querySelector('[data-hidden-action-status]');
   if(row.dataset.state!=='Closed' || form().elements.words.value!==draft ||
      !notice.textContent.includes('The server has no result for this save.'))
    failures.push('Readback confirms closure and keeps the unconfirmed draft.');
  }
  checkPriority('before the snapshot');
  snapshot(new Response('',{status:503}));
  await studioUntil(()=>document.querySelector('[data-page-status]').dataset.state==='Failed','Studio reports the failed refresh.');
  checkPriority('after the failed snapshot');
  if(testCase==='last-run'){
   const reopened=form(),tell=reopened.querySelector('[value="tell"]');
   if(!tell.disabled) failures.push('Closure keeps Tell disabled after cleanup.');
   reopened.elements.words.value='Words after closure.';
   reopened.elements.words.dispatchEvent(new Event('input',{bubbles:true}));
   if(tell.disabled) failures.push('New words can go to the staff after closure.');
   if(reopened.querySelector('[value="question"]:enabled')) failures.push('A closed item takes no question.');
   toggle.click();
   toggle.click();
   if(row.dataset.state!=='Closed' || form().querySelector('[value="tell"]').disabled ||
      form().querySelector('[value="question"]:enabled'))
    failures.push('The panel opens again as Closed and keeps the new words ready to send.');
  }
 }catch(error){failures.push(String(error));}
 await serverFetch('/results',{method:'POST',body:JSON.stringify(failures)});
})();
</script>'''
        self.check_studio_probe(markup, probe.replace("TEST_CASE", json.dumps(case)))

    def check_studio_remove_snapshot(self, case: Literal["clear", "replacement", "focus", "stale", "readback", "failure"]) -> None:
        previous = self.add("Previous priority", number=263)
        item = self.add("Remove this item", number=264)
        replacement = self.add("Current priority", number=265)
        root = self.root / "reviews"
        top = previous if case in ("focus", "stale") else item
        _ = staff.set_producer_top_item(MORTY.id, staff.TopItem(top.number))
        markup = self.render_card_fixture(root, include_counts=False).decode()
        closed = the_list.close(MORTY.id, item.id, "Done", source="nate")
        status = change_page.DeliveryStatus(root)
        result = list_page.action_state(MORTY.id, closed, status=status, include_detail=True,
                                        top_priority=list_page.TopPriority.SHOWN, park_request=uuid4().hex)
        if case == "replacement":
            _ = staff.set_producer_top_item(MORTY.id, staff.TopItem(replacement.number))
        if case == "stale":
            _ = the_list.update(MORTY.id, previous.id, {"producer": DWIGHT.id}, source="nate")
            _ = the_list.close(MORTY.id, previous.id, "Done", source="nate")
        fresh = self.render_card_fixture(root, include_counts=False).decode()
        probe = r'''<script>
(async()=>{
 const failures=[],serverFetch=window.fetch.bind(window),testCase=TEST_CASE;
 const row=document.querySelector('[data-number="264"]');
 const band=()=>[...document.querySelectorAll('[data-top-band]')].find(node=>node.getClientRects().length);
 const cleared=()=>band()?.dataset.topBand==='none' && band().textContent.includes('No top priority item') &&
  !row.querySelector('.list-top-mark');
 let restore,reads=0;
 window.fetch=(url,options)=>{
  if(url==='/results') return serverFetch(url,options);
  if(confirmsSave(url)) return Promise.resolve(Response.json({}));
  if(options?.method==='POST'){
   if(testCase==='readback') return Promise.resolve(saveResultMissing());
   return Promise.resolve(Response.json(SAVED_STATE));
  }
  if(new URL(url,location.href).searchParams.has('item-state')){
   reads++;
   return Promise.resolve(Response.json(SAVED_STATE));
  }
  return new Promise(resolve=>{restore=resolve;});
 };
 try{
  document.querySelector('[data-filter-row="producer"] [data-filter-value="staff:'+row.dataset.producer+'"]').click();
  row.querySelector('.list-toggle').click();
  await new Promise(requestAnimationFrame);
  const original=band().querySelector('.list-top-link');
  const originalBand=original.closest('[data-top-band]');
  if(testCase==='focus') original.focus();
  recordDetails(row).querySelector('[value="remove"]').click();
  await studioUntil(()=>restore,'Remove requests a snapshot.');
  if(testCase==='focus' || testCase==='stale'){
   if(band().querySelector('.list-top-link')!==original ||
      !document.querySelector('[data-number="263"] .list-top-mark'))
    failures.push('Removing another item keeps the priority link and flag.');
  }else if(originalBand.isConnected || !cleared()){
   failures.push('Confirmed Remove clears the band and flag before the snapshot.');
  }
  if(testCase==='readback' && reads!==1) failures.push('A readback finds the closed item.');
  if(testCase==='failure'){
   restore(new Response('',{status:503}));
   await studioUntil(()=>document.querySelector('[data-page-status]').dataset.state==='Failed','Studio reports the failed refresh.');
   if(!cleared()) failures.push('The failed refresh keeps the confirmed removal visible.');
   return;
  }
  restore(new Response(FRESH_PAGE));
  // Item 941: All keeps the closed row, so the snapshot moves it into the new table.
  await studioUntil(()=>!row.isConnected || row.hasAttribute('data-closed-row'),'Studio applies the snapshot.');
  const link=band().querySelector('.list-top-link');
  if(testCase==='replacement'){
   if(!link?.textContent.includes('#265 Current priority') ||
      !document.querySelector('[data-number="265"] .list-top-mark'))
    failures.push('The snapshot shows the current band and flag.');
  }else if(testCase==='focus'){
   if(link===original || link?.href!==original.href || document.activeElement!==link)
    failures.push('The same priority link keeps focus after refresh.');
  }else if(link || !band().textContent.includes('No top priority item')){
   failures.push('The snapshot shows the empty band.');
  }
  const closedRow=document.querySelector('[data-number="264"]');
  if(closedRow && !closedRow.hasAttribute('data-closed-row')) failures.push('The closed item stays in Studio only as a Closed row.');
 }catch(error){failures.push(String(error));}
 finally{await serverFetch('/results',{method:'POST',body:JSON.stringify(failures)});}
})();
</script>'''
        self.check_studio_probe(markup, probe.replace("TEST_CASE", json.dumps(case)).replace(
            "SAVED_STATE", json.dumps(result).replace("</", "<\\/")).replace("FRESH_PAGE", json.dumps(fresh).replace("</", "<\\/")))

    def check_stale_clear_form(self, case: Literal["saved", "saved-failure", "stale", "reassign", "empty", "failure",
                                                 "retained", "lost-reply", "lost-twice", "unproved"]) -> None:
        item = self.add("Clear this priority", number=264)
        root = self.root / "reviews"
        named = staff.set_producer_top_item(MORTY.id, staff.TopItem(item.number))
        markup = self.render_card_fixture(root, include_counts=False).decode()
        assert isinstance(named.top_item, staff.TopItem)
        if case == "reassign":
            item = the_list.update(MORTY.id, item.id, {"producer": DWIGHT.id}, source="nate")
            _ = staff.set_producer_top_item(DWIGHT.id, staff.TopItem(item.number))
        elif case != "retained":
            _ = staff.clear_producer_top_item(MORTY.id, named.top_item)
            if case not in ("saved", "saved-failure", "lost-reply"):
                _ = staff.set_producer_top_item(MORTY.id, staff.TopItem(item.number))
        result = list_page.action_state(MORTY.id, item, status=change_page.DeliveryStatus(root),
                                        include_detail=True, top_priority=list_page.TopPriority.SHOWN)
        if case == "saved-failure":
            _ = staff.set_producer_top_item(MORTY.id, staff.TopItem(item.number))
        fresh = markup if case == "retained" else self.render_card_fixture(root, include_counts=False).decode()
        probe = r'''<script>
(async()=>{
 const failures=[],serverFetch=window.fetch.bind(window),testCase=TEST_CASE;
 const row=()=>document.querySelector('[data-number="264"]');
 const form=()=>recordDetails(row()).querySelector('[data-feedback-form]');
 const top=id=>document.querySelector('[data-top-band="staff:'+id+'"] .list-top-link');
 const emptyBand=()=>document.querySelector('[data-top-band="none"]');
 const cleared=id=>!top(id) && !row().querySelector('.list-top-mark') && emptyBand().getClientRects().length &&
  emptyBand().textContent.includes('No top priority item');
 const lost=testCase.startsWith('lost-'),saved=testCase==='saved' || testCase==='saved-failure' || testCase==='lost-reply';
 const draft=testCase==='empty' ? '' : 'Keep my words.';
 const snapshots=[],posts=[];
 window.fetch=(url,options)=>{
  if(url==='/results') return serverFetch(url,options);
  if(confirmsSave(url)) return Promise.resolve(Response.json({}));
  if(options?.method==='POST'){
   posts.push(new URLSearchParams(options.body));
   if(lost && (posts.length===1 || testCase==='lost-twice'))
    return Promise.resolve(saveResultMissing());
   if(testCase==='unproved')
    return Promise.resolve(Response.json({hold_state:'confirmed'},{headers:{'X-Send-Hold-Outcome':'confirmed'}}));
   if(posts.length>(lost ? 2 : 1)) return new Promise(()=>{});
   return Promise.resolve(saved ? Response.json({state:'saved',...SAVED_STATE}) :
    Response.json({reason:'The top priority changed.'},{status:400}));
  }
  if(new URL(url,location.href).searchParams.has('item-state')){
   failures.push('The snapshot supplies the signed form.');
   return Promise.resolve(Response.json({}));
  }
  return new Promise(resolve=>snapshots.push(resolve));
 };
 try{
  const initial=document.querySelector('[data-list]'),producer=row().dataset.producer;
  if(saved) initial.querySelector('[data-filter-row="producer"] [data-filter-value="staff:'+producer+'"]').click();
  const original=top(producer),originalBand=original.closest('[data-top-band]');
  row().querySelector('.list-toggle').click();
  await new Promise(requestAnimationFrame);
  const old=form(),token=old.elements.token.value,clear=old.querySelector('[value="clear-top"]');
  old.elements.words.value=draft;
  old.elements.words.dispatchEvent(new Event('input',{bubbles:true}));
  clear.click();
  await studioUntil(()=>snapshots.length===1,'Clear requests a snapshot.');
  if(!clear.disabled || form()!==old) failures.push('Clear stays disabled until the snapshot applies.');
  if(saved){
   if(originalBand.isConnected || !cleared(producer))
    failures.push('Confirmed Clear clears the band and flag before the snapshot.');
  }else if(top(producer)!==original || !row().querySelector('.list-top-mark')){
   failures.push('A refused Clear keeps the priority link and flag.');
  }
  if(posts[0].get('words')!=='') failures.push('Clear does not submit the draft.');
  clear.click();
  if(posts.length!==(lost ? 2 : 1)) failures.push('Clear sends one retry only after a lost reply.');
  if(lost && posts[0].toString()!==posts[1]?.toString())
   failures.push('Clear retries with its original request and signature.');
  if(testCase==='failure' || testCase==='saved-failure' || lost){
   snapshots[0](new Response('',{status:503}));
   await studioUntil(()=>document.querySelector('[data-page-status]').dataset.state==='Failed','Studio reports the failed refresh.');
   if(!clear.disabled || !initial.isConnected) failures.push('A failed refresh keeps Clear disabled.');
   if(saved && !cleared(producer)) failures.push('The failed refresh keeps the confirmed Clear visible.');
   studioRefresh();
   await studioUntil(()=>snapshots.length===2,'Studio retries the snapshot.');
   if(!clear.disabled) failures.push('Clear stays disabled during recovery.');
  }
  snapshots.at(-1)(new Response(FRESH_PAGE));
  await studioUntil(()=>!initial.isConnected,'Studio applies the snapshot.');
  const updated=form();
  if(!recordIsOpen(row()) || updated.elements.words.value!==draft)
   failures.push('The refreshed form keeps the item open and keeps its draft.');
  if(testCase==='saved' || testCase==='lost-reply'){
   if(updated.querySelector('[value="clear-top"]') || !updated.querySelector('[value="top"]:enabled') ||
      top(producer) || row().querySelector('.list-top-mark'))
    failures.push('The snapshot clears the band and flag and enables Make top priority.');
  }else{
   const retry=updated.querySelector('[value="clear-top"]');
   if(!retry || retry.disabled) failures.push('Clear is enabled after snapshot application.');
   if(testCase==='retained'){
    if(updated!==old || updated.elements.token.value!==token) failures.push('Studio keeps the form at the same revision.');
   }else if(updated===old || updated.elements.token.value===token){
    failures.push('A changed revision gives Clear a new signature.');
   }
   if(testCase==='reassign' && (top(producer) || !top(row().dataset.producer)))
    failures.push("The snapshot shows both producers' current bands.");
   if(testCase==='saved-failure' && (!top(producer) || !row().querySelector('.list-top-mark')))
    failures.push('The next snapshot restores the priority selected again on the server.');
   if(testCase==='empty'){
    const actions=[...updated.querySelectorAll('[value="tell"], [value="question"]')];
    if(actions.length!==2 || actions.some(button=>!button.disabled))
     failures.push('Tell and Ask require words.');
    updated.elements.words.value='New words.';
    updated.elements.words.dispatchEvent(new Event('input',{bubbles:true}));
    if(actions.some(button=>button.disabled)) failures.push('New words enable Tell and Ask.');
   }
   if(testCase==='stale'){
    retry.click();
    if(posts.at(-1).get('token')!==updated.elements.token.value || posts.length!==2)
     failures.push('The next Clear submits the new signature.');
   }
  }
 }catch(error){failures.push(String(error));}
 await serverFetch('/results',{method:'POST',body:JSON.stringify(failures)});
})();
</script>'''
        self.check_studio_probe(markup, probe.replace("TEST_CASE", json.dumps(case)).replace(
            "SAVED_STATE", json.dumps(result).replace("</", "<\\/")).replace("FRESH_PAGE", json.dumps(fresh).replace("</", "<\\/")))

    def check_studio_snapshot_order(self, *, save: bool = False) -> None:
        older = self.add("Old priority", number=263)
        newer = self.add("New priority", number=264)
        root = self.root / "reviews"
        _ = staff.set_producer_top_item(MORTY.id, staff.TopItem(older.number))
        markup = self.render_card_fixture(root, include_counts=False).decode()
        _ = staff.set_producer_top_item(MORTY.id, staff.TopItem(newer.number))
        result = list_page.action_state(MORTY.id, newer, status=change_page.DeliveryStatus(root),
                                        include_detail=True, top_priority=list_page.TopPriority.SHOWN)
        fresh = self.render_card_fixture(root, include_counts=False).decode()
        probe = r'''<script>
(async()=>{
 const failures=[],serverFetch=window.fetch.bind(window),save=SAVE_FIRST;
 const requests=[];
 let finishSave;
 const priority=()=>document.querySelector('.list-top-link')?.textContent.trim();
 window.fetch=(url,options)=>{
  if(url==='/results') return serverFetch(url,options);
  if(confirmsSave(url)) return Promise.resolve(Response.json({}));
  if(options?.method==='POST') return new Promise(resolve=>{finishSave=()=>resolve(Response.json(SAVED_STATE));});
  if(new URL(url,location.href).searchParams.has('item-state')) return Promise.resolve(Response.json({}));
  return new Promise(resolve=>requests.push(resolve));
 };
 try{
  studioRefresh();
  await studioUntil(()=>requests.length===1,'The first snapshot starts.');
  if(save){
   const row=document.querySelector('[data-number="264"]');
   row.querySelector('.list-toggle').click();
   await new Promise(requestAnimationFrame);
   recordDetails(row).querySelector('[value="top"]').click();
   await studioUntil(()=>finishSave,'Make starts saving.');
   finishSave();
  }else studioRefresh();
  await studioUntil(()=>requests.length===2,'The second snapshot starts.');
  requests[1](new Response(NEW_PAGE));
  await studioUntil(()=>priority()==='#264 New priority','The new snapshot applies.');
  const accepted=document.querySelector('[data-list]');
  let readOld;
  const oldRead=new Promise(resolve=>{readOld=resolve;});
  requests[0]({ok:true,text:async()=>{readOld();return OLD_PAGE;}});
  await oldRead;
  await new Promise(resolve=>requestAnimationFrame(()=>requestAnimationFrame(resolve)));
  if(!accepted.isConnected || priority()!=='#264 New priority')
   failures.push('The late snapshot cannot replace the accepted snapshot.');
 }catch(error){failures.push(String(error));}
 await serverFetch('/results',{method:'POST',body:JSON.stringify(failures)});
})();
</script>'''
        self.check_studio_probe(markup, probe.replace("SAVE_FIRST", json.dumps(save)).replace(
            "SAVED_STATE", json.dumps(result).replace("</", "<\\/")).replace(
            "NEW_PAGE", json.dumps(fresh).replace("</", "<\\/")).replace("OLD_PAGE", json.dumps(markup).replace("</", "<\\/")))

    def check_studio_make_snapshot(self, *, lost_reply: bool = False) -> None:
        previous = self.add("Previous priority", number=263)
        item = self.add("New priority", number=264)
        root = self.root / "reviews"
        _ = staff.set_producer_top_item(MORTY.id, staff.TopItem(previous.number))
        markup = self.render_card_fixture(root, include_counts=False).decode()
        item = the_list.update(MORTY.id, item.id, {"producer": DWIGHT.id}, source="nate")
        _ = staff.set_producer_top_item(DWIGHT.id, staff.TopItem(item.number))
        result = list_page.action_state(MORTY.id, item, status=change_page.DeliveryStatus(root),
                                        include_detail=True, top_priority=list_page.TopPriority.SHOWN,
                                        include_top_band=True)
        fresh = self.render_card_fixture(root, include_counts=False).decode()
        probe = r'''<script>
(async()=>{
 const failures=[],serverFetch=window.fetch.bind(window),lost=LOST_REPLY;
 const row=()=>document.querySelector('[data-number="264"]');
 const band=()=>[...document.querySelectorAll('.list-top-link')].find(link=>link.textContent.includes('#264'));
 let readbacks=0,confirmReadback,confirmed=false,replyAt,reportedMs;
 window.fetch=(path,options)=>{
  if(path==='/results') return serverFetch(path,options);
  if(confirmsSave(path)) return Promise.resolve(Response.json({}));
  const url=new URL(path,location.href);
  if(url.searchParams.has('words-status')){
   readbacks++;
   return new Promise(resolve=>{confirmReadback=()=>{
    confirmed=true;
    resolve(Response.json({priority_request:url.searchParams.get('request'),
     priority_outcome:'saved',words_receipt:true,words_delivery:'delivered'}));
   };});
  }
  if(options?.method==='POST'){
   if(lost) return Promise.resolve(saveResultMissing());
   replyAt=performance.now();
   return Promise.resolve(Response.json({state:'saved',...SAVED_STATE}));
  }
  if(url.searchParams.has('item-state')) return Promise.resolve(Response.json({}));
  if(lost && !confirmed) return Promise.resolve(new Response(OLD_PAGE));
  if(lost && band()) failures.push('Only the snapshot can show the new band after a lost reply.');
  if(!lost && !band()) failures.push('The save reply shows the new band before Studio requests the snapshot.');
  return serverFetch('/snapshot',options);
 };
 try{
  row().querySelector('.list-toggle').click();
  await new Promise(requestAnimationFrame);
  const form=recordDetails(row()).querySelector('[data-feedback-form]');
  if(lost){
   form.elements.words.value='Check this item.';
   form.elements.words.dispatchEvent(new Event('input',{bubbles:true}));
  }
  form.querySelector('[value="top"]').click();
  if(lost){
   const initial=document.querySelector('[data-list]');
   await studioUntil(()=>confirmReadback && !initial.isConnected,'The first snapshot applies before the readback.');
   if(band()) failures.push('The first snapshot has no new priority.');
   confirmReadback();
  }
  await studioUntil(()=>band() && row().querySelector('.list-top-mark'),'The snapshot shows the band and flag together.');
  if(lost && readbacks!==1) failures.push('One readback confirms the saved priority.');
  if(!lost) reportedMs=performance.now()-replyAt;
 }catch(error){failures.push(String(error));}
 await serverFetch('/results',{method:'POST',body:JSON.stringify({failures,ms:reportedMs})});
})();
</script>'''.replace("LOST_REPLY", json.dumps(lost_reply)).replace(
            "SAVED_STATE", json.dumps(result).replace("</", "<\\/")).replace("OLD_PAGE", json.dumps(markup).replace("</", "<\\/"))
        self.check_studio_probe(markup, probe, snapshot=fresh)

    def check_studio_probe(self, markup: str, probe: str, *, snapshot: str = "") -> None:
        helpers = r"""<script>
// The server has no result for the save, so the page must read the item to learn its state.
const saveResultMissing=()=>Response.json({hold_state:'missing',reason:'The server has no result for this save.',
 keep_seconds:2592000},{status:404,headers:{'X-Send-Hold-Outcome':'missing'}});
const confirmsSave=url=>String(url).startsWith('/send-hold/') && String(url).endsWith('/confirm');
function studioRefresh(){
 dispatchEvent(new MessageEvent('message',{source:parent,origin:location.origin,data:'console-shown'}));
}
async function studioUntil(condition,message){
 const deadline=performance.now()+5000;
 while(!condition()){
  if(performance.now()>deadline) throw new Error(message);
  await new Promise(requestAnimationFrame);
 }
}
</script>"""
        page = markup.replace("</body>", helpers + probe + "</body>").encode()
        results: list[list[str]] = []
        complete = threading.Event()

        class StudioProbe(BaseHTTPRequestHandler):
            def do_GET(self) -> None:
                self.send_response(200)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.end_headers()
                _ = self.wfile.write(snapshot.encode() if self.path == "/snapshot" else page)

            def do_POST(self) -> None:
                result = cast(list[str] | dict[str, list[str] | float],
                              json.loads(self.rfile.read(int(self.headers["Content-Length"]))))
                if isinstance(result, dict):
                    results.append(cast(list[str], result["failures"]))
                    if "ms" in result:
                        print(f"Make reply to Studio band: {result['ms']} ms")
                else:
                    results.append(result)
                self.send_response(204)
                self.end_headers()
                complete.set()

            @override
            def log_message(self, format: str, *args: object) -> None:
                pass

        with ThreadingHTTPServer(("127.0.0.1", 0), StudioProbe) as server:
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            try:
                _ = self.firefox_view(f"http://127.0.0.1:{server.server_port}/", None, 1440, 900, complete)
                self.assertEqual(results, [[]])
            finally:
                server.shutdown()
                thread.join(TEST_HANG_GUARD_SECS)

    def check_list_browser_actions(self, steps: str, *, open_number: int, undo_seconds: int = 10,
                                   remove_undo_seconds: int = 5) -> None:
        root = self.root / "reviews"
        config = self.root / "config" / "review_links.conf"
        _ = write_config_fixture(config, f"undo_seconds={undo_seconds}\nundo_seconds.remove={remove_undo_seconds}\n")
        results: list[list[str]] = []
        complete = threading.Event()
        probe = r'''<script>
(async()=>{
 const failures=[],check=(ok,message)=>{if(!ok) failures.push(message);};
 const row=()=>document.querySelector('[data-list-item][data-number="OPEN_NUMBER"]');
 const wait=ready=>new Promise((resolve,reject)=>{
  const observer=new MutationObserver(read);
  const timer=setTimeout(()=>{observer.disconnect();reject(new Error('The List edit did not finish.'));},8000);
  function read(){if(ready()){observer.disconnect();clearTimeout(timer);resolve();}}
  observer.observe(document.body,{attributes:true,childList:true,subtree:true,characterData:true});read();
 });
 try{
  row().querySelector('.list-toggle').click();
  await wait(()=>recordDetails(row()).querySelector('[data-list-item-content]'));
'''.replace('OPEN_NUMBER', str(open_number)) + steps + '''
 }catch(error){failures.push(String(error));}
 await fetch('/results',{method:'POST',body:JSON.stringify(failures)});
})();
</script>'''

        class ListActionProbe(serve.ReviewLinksHandler):
            @override
            def send_head(self) -> BinaryIO | None:
                if self.path == list_page.PAGE_PATH:
                    server = cast(serve.ReviewLinksServer, self.server)
                    markup = list_page.render(root, include_counts=False,
                                              held_unlinks=server.send_holds.sequence_unlinks()).decode()
                    content = markup.replace("</body>", probe + "</body>").encode()
                    self.html_response(200, self.studio_picture_deletes(content))
                    return None
                return super().send_head()

            @override
            def do_POST(self) -> None:
                if self.path == "/results":
                    results.append(cast(list[str], json.loads(self.rfile.read(int(self.headers["Content-Length"])))))
                    self.json_response(200, {})
                    complete.set()
                else:
                    super().do_POST()

        with (patch.object(serve, "ReviewLinksHandler", ListActionProbe),
              patch.object(serve, "tailscale_ip", return_value="127.0.0.1"),
              started_review_server(("127.0.0.1", 0), root) as server):
            thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True)
            thread.start()
            try:
                page = f"http://127.0.0.1:{server.server_port}{list_page.PAGE_PATH}"
                browser = self.firefox_view(page, None, 1440, 1000, complete)
                self.assertEqual(browser.returncode, 0, browser.stderr)
                self.assertEqual(results, [[]])
            finally:
                server.shutdown()
                thread.join(TEST_HANG_GUARD_SECS)

    def browser_row_expansion(self, steps: str, *,
                              window_size: tuple[int, int] | None = None) -> None:
        markup = self.render_card_fixture(self.root / "reviews", include_counts=False).decode()
        probe = r'''<script>
(async()=>{
const failures=[],check=(ok,message)=>{if(!ok) failures.push(message);};
const rows=[...document.querySelectorAll('[data-list-item]')];
const chip=(group,value)=>document.querySelector('[data-filter-row="'+group+'"] [data-filter-value="'+value+'"]');
const selectOwner=value=>chip('owner',value ? 'staff:'+value : 'all').click();
const toggle=row=>row.querySelector('.list-toggle');
const isExpanded=(row,expanded)=>recordIsOpen(row)===expanded && row.querySelector('[data-detail]').hidden===!expanded;
try{
''' + steps + '''
}catch(error){failures.push(String(error));}
const result=document.createElement('p');
result.id='probe-results';result.textContent=JSON.stringify(failures);document.body.append(result);
})();
</script>'''
        self.browser_actions(markup, "", probe, window_size=window_size)

    def linked_response_documents(self) -> tuple[bytes, bytes]:
        """Render the List and its linked Response from private records."""
        root = self.root / "reviews"
        checkout = self.root / "checkout"
        _ = subprocess.run(["git", "init", "-q", str(checkout)], check=True, capture_output=True)
        doc = checkout / "sdlc.md"
        _ = doc.write_text('# Production\n> **Status: PRODUCTION — running.**\n'
                           + f'- **Proposals:** `{self.root / "proposals"}`\n'
                           + '- **Merge branch:** main\n')
        owner = replace(OWNER, doc=staff.LiveDoc(local_machine(), doc))
        members = staff.StaffSnapshot((MORTY, owner))
        with (patch.object(staff, "snapshot", return_value=members),
              patch.dict(os.environ, {"XDG_STATE_HOME": str(self.root / "state")})):
            with legacy_question_store():
                sent = review_submissions.submit(new_item_dialog.NewItemRequest(
                    f'r1-{uuid4().hex}-question-{owner.id}', new_item_dialog.SubmissionKind.QUESTION, owner.id,
                    'Which layout should I use?', new_item_dialog.NoEvidence()))
            with patch.object(answer_sources, 'file_saved_submission'):
                self.assertTrue(review_submissions.answer(sent.key, 'Use the wide layout.', sent.owner))
            item = self.add("Check the linked Response")
            key = review_items.submission_review_key(sent)
            _ = the_list.link(MORTY.id, item.id, (key,), source="morty")
            snapshot = review_page.build_snapshot(root)
            response = snapshot.records[key]
            self.assertEqual(response.type, review_items.ReviewType.RESPONSE)
            self.assertEqual(response.state, review_items.ReviewState.OPEN)
            page = self.render_card_fixture(root, include_counts=False, review_records=snapshot.records)
            card = complete_studio_detail(snapshot.body(key, view=review_page.ReviewBodyView.CARD).decode()).encode()
        return page, card

    def check_linked_response_with_later_words(self, *, readable: bool) -> None:
        from scripts.review_links.test_page_frame import window_probe_results

        page, card = self.linked_response_documents()
        probe = br'''<script>
(async()=>{
 const readable=READABLE,failures=[],dialog=document.querySelector('[data-list-review-dialog]');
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
  const view=frame.contentWindow,doc=frame.contentDocument,form=doc.querySelector('[data-review-form]');
  const sent='Can I use it on a phone?',draft='Can I use it on a narrow tablet?';
  const hold='a'.repeat(24),posts=[];
  let releaseHold,completed=false;
  view.fetch=(url,options)=>{
   if(String(url).endsWith('/confirm')) return Promise.resolve(view.Response.json({}));
   if(url==='/console/review-save-failure') return Promise.resolve(view.Response.json({outcome:'pending'}));
   if(String(url).endsWith('/'+hold)){
    completed=true;
    const headers={'X-Send-Hold-Outcome':'result'};
    return Promise.resolve(readable ? view.Response.json(
     {answer:'follow-up sent',words_saved:true,state:'Waiting',type:'question'},{headers}) : new view.Response('{"answer":',{headers}));
   }
   posts.push(new URLSearchParams(options.body).get('feedback'));
   return new Promise(resolve=>{releaseHold=()=>resolve(view.Response.json({hold,seconds:30},
    {status:202,headers:{'X-Send-Hold':'held'}}));});
  };
  const field=form.elements.feedback;
  field.value=sent;field.dispatchEvent(new view.Event('input',{bubbles:true}));
  form.requestSubmit(form.querySelector('[value="question"]'));
  await until(()=>releaseHold,'The follow-up did not request a hold.');
  field.value=draft;field.dispatchEvent(new view.Event('input',{bubbles:true}));
  releaseHold();
  await until(()=>toast()?.getAnimations().length,'The Undo toast did not show.');
  toast().getAnimations()[0].finish();
  await until(()=>completed && !frame.hasAttribute('data-saving'),'The follow-up did not finish.');
  const message=doc.querySelector('[data-review-card-notice]').textContent;
  if(!dialog.open || frame.hidden || !field.isConnected || field.value!==draft ||
   (readable ? message!=='Saved. Your newer words are unsent.' : message!==''))
   failures.push('The send result returns the dialog with the newer, unsent words.');
  if(posts.length!==1 || posts[0]!==sent) failures.push('Only the original words were sent.');
  if(!readable){
   dialog.querySelector('[data-close]').click();
   const copy=document.querySelector('[data-unsaved-review-key] textarea');
   if(dialog.open || !copy?.getClientRects().length || copy.value!==draft)
    failures.push('Close shows a visible copy of the unconfirmed draft.');
   document.querySelector('[data-list-review-card]').click();
   const reopened=dialog.querySelector('iframe');
   await new Promise(resolve=>reopened.addEventListener('load',resolve,{once:true}));
   if(reopened.contentDocument.querySelector('[name="feedback"]').value!==draft)
    failures.push('Reopening the card restores the unconfirmed draft.');
  }
 }catch(error){failures.push(String(error));}
 await fetch('/results',{method:'POST',body:JSON.stringify(failures)});
})();
</script>'''
        page = page.replace(b"</body>", probe.replace(b"READABLE", json.dumps(readable).encode()) + b"</body>", 1)
        self.assertEqual(window_probe_results(
            {list_page.PAGE_PATH: page, list_page.STUDIO_CARD_PATH: card}, list_page.PAGE_PATH, "firefox"), [[]])

    @contextmanager
    def studio_review_server(self) -> Generator[str]:
        root = self.root / "reviews"
        with (patch.object(serve, "loaded_module_stamps", return_value={}),
              patch.object(serve, "tailscale_ip", return_value="127.0.0.1"),
              patch.object(change_page, "recover_pending"), patch.object(list_page, "recover_pending"),
              started_review_server(("127.0.0.1", 0), root, initialize_review=True) as server):
            # Request threads are daemons, and shutdown() does not wait for them. A thread that
            # outlives the test reads the next test's state folder from the shared environment.
            requests: list[tuple[threading.Thread, socket.socket]] = []
            serve_request = server.process_request_thread

            def tracked(request: socket.socket, client_address: tuple[str, int]) -> None:
                requests.append((threading.current_thread(), request))
                serve_request(request, client_address)

            worker = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True)
            with patch.object(server, "process_request_thread", tracked):
                worker.start()
                try:
                    self.settle_studio(server)
                    yield f"http://127.0.0.1:{server.server_port}"
                finally:
                    server.shutdown()
                    worker.join(5)
                    for thread, request in requests:
                        # An idle keep-alive connection reads the end and stops; a running request finishes.
                        with suppress(OSError):
                            request.shutdown(socket.SHUT_RD)
                        thread.join(TEST_HANG_GUARD_SECS)
                        self.assertFalse(thread.is_alive(), f"{thread.name} still runs after the server stopped")

    def settle_studio(self, server: serve.ReviewLinksServer) -> None:
        """Make the kept page current, so that no refresh replaces the rows during a check."""
        server.review_cache.read_news()
        url = f"http://127.0.0.1:{server.server_port}" + studio_page.PAGE_PATH
        load = {"Sec-Fetch-Dest": "document", "Sec-Fetch-Mode": "navigate"}
        for _ in range(20):
            with cast(http.client.HTTPResponse, urlopen(Request(url, headers=load), timeout=TEST_HANG_GUARD_SECS)) as reply:
                if b"data-page-facts data-studio-old " not in reply.read():
                    return
            # A read without a page load waits for the new version.
            with cast(http.client.HTTPResponse, urlopen(url, timeout=TEST_HANG_GUARD_SECS)) as reply:
                _ = reply.read()
        self.fail("Studio did not send its current version.")

    def open_studio_review_fixture(self, origin: str, fragment: str = "") -> None:
        browser = self.chrome()
        _ = browser.command("Emulation.setDeviceMetricsOverride",
            {"width": 1440, "height": 900, "deviceScaleFactor": 1, "mobile": False}, browser.session)
        _ = browser.command("Emulation.setEmulatedMedia",
            {"features": [{"name": "prefers-reduced-motion", "value": "reduce"}]}, browser.session)
        browser.navigate(origin + studio_page.PAGE_PATH + fragment)
        # A page load can show a kept page first. Wait for the current version.
        loaded = browser.command("Runtime.evaluate", {"expression": """(async()=>{
 while(document.querySelector('[data-studio-old]')) await new Promise(resolve=>setTimeout(resolve,25));
})()""", "awaitPromise": True, "returnByValue": True}, browser.session)
        self.assertNotIn("exceptionDetails", loaded, loaded)

    def reload_studio(self) -> None:
        browser = self.chrome()
        browser.loaded.clear()
        _ = browser.command("Page.reload", {}, browser.session)
        deadline = time.monotonic() + 20
        while not browser.loaded:
            _ = browser.read(deadline)
        self.studio_wait("!document.querySelector('[data-studio-old]')")

    def studio_review_check(self, steps: str) -> None:
        browser = self.chrome()
        script = r"""(async()=>{
 const failures=[],check=(ok,message)=>{if(!ok) failures.push(message);};
 const dialog=document.querySelector('[data-list-review-dialog]');
 const row=number=>document.querySelector('[data-list-item][data-number="'+number+'"]');
 const close=()=>dialog.querySelector('[data-close]').click();
 const paint=()=>new Promise(resolve=>requestAnimationFrame(()=>requestAnimationFrame(resolve)));
 const until=(predicate,complete)=>new Promise((resolve,reject)=>{
  const observer=new MutationObserver(()=>ready());
  const fail=error=>{observer.disconnect();reject(error);};
  function ready(message){
   try{
    if(predicate()){observer.disconnect();resolve();}
    else if(message) fail(new Error(message));
   }catch(error){fail(error);}
  }
  observer.observe(document.body,{subtree:true,childList:true,attributes:true,characterData:true});
  complete?.then(ready,fail);
  ready();
 });
 async function openRow(item){
  if(!recordIsOpen(item)) item.querySelector('.list-toggle').click();
  return readyDetail(item);
 }
 async function readyDetail(item){
  // The current detail replaces an old one.
  await until(()=>recordDetails(item)?.querySelector('.list-panel') && !recordDetails(item).querySelector('[data-old-detail]'));
  return recordDetails(item);
 }
 async function open(link){
  link.click();
  const frame=dialog.querySelector('iframe');
  if(!dialog.open || !frame) throw new Error('The link did not open a card.');
  await new Promise(resolve=>frame.addEventListener('load',resolve,{once:true}));
  return frame.contentDocument;
 }
 try{
 __STUDIO_REVIEW_STEPS__
 }catch(error){failures.push(String(error));}
 return failures;
})()""".replace("__STUDIO_REVIEW_STEPS__", steps)
        # A wait of the page ends first, so that the failure names its condition.
        result = browser.command("Runtime.evaluate",
                                 {"expression": script, "awaitPromise": True, "returnByValue": True}, browser.session,
                                 timeout=TEST_HANG_GUARD_SECS + 20)
        self.assertNotIn("exceptionDetails", result, result)
        value = cast(dict[str, object], result["result"])
        self.assertEqual(value.get("value"), [])

    @staticmethod
    def clear_list_memory() -> None:
        """Clear the List items, the rows and the changes that the process keeps, as a restart does."""
        for module, name in ((the_list, "_after_indexes"), (the_list, "_decoded_projections"), (list_records, "_kept_items"),
                             (list_records, "_decoded_items"), (item_changes, "_kept_changes")):
            cast(dict[object, object], getattr(module, name)).clear()

    def linked_change_records(self, item: list_records.ListItem | None = None) -> tuple[
            list_records.ListItem, change_page.ReviewPage, change_page.DeliveryStatus]:
        if item is None:
            item = self.add("Keep the New item window usable", list_records.ItemState.DELIVERED, owner=OTHER.id,
                            evidence="Check the window from each console page.")
        identity = item.id
        root = self.root / "reviews"
        doc = self.root / "sdlc.md"
        listing = change_review.list_file("sdlc")
        listing.parent.mkdir(parents=True, exist_ok=True)
        _ = doc.write_text(f'# Production\n- **Showrunner checkout:** `{self.root}`\n- **Change review:** `{listing}`\n')
        showrunner = replace(OWNER, doc=staff.LiveDoc(local_machine(), doc))
        _ = (self.root / 'staff.json').write_text(json.dumps({'schema': 1, 'rows': [
            member.to_json() for member in (MORTY, DWIGHT, showrunner, OTHER)]}))
        titles = ('Keep the List filters and scroll position', 'Show eligible recipients',
                  'Explain why a recipient is selected', 'Capture the open page', 'Open New item above a dialog')
        _ = listing.write_text(change_review.BODY.replace(
            '| # | Change | Merged | How to check |\n| --- | --- | --- | --- |',
            '| # | Change | Merged | How to check | Item |\n| --- | --- | --- | --- | --- |')
            .replace('\n## Reviewed', ''.join(f'| C{i} | {title} | {(NOW - timedelta(days=6)).date()} | Open the console and check the window. | {identity} |\n'
                                               for i, title in enumerate(titles, 1)) + '\n## Reviewed'))
        _ = the_list.link(MORTY.id, identity, tuple(f'sdlc/C{number}' for number in range(1, 6)), source='test')
        return item, change_page.ReviewPage(listing, doc, (), ''), change_page.DeliveryStatus(root)

    @contextmanager
    def studio_linked_changes_fixture(self, item: list_records.ListItem | None = None, *,
                                      delivery_finished: threading.Event | None = None) -> Generator[
            tuple[list_records.ListItem, change_page.ReviewPage, change_page.DeliveryStatus, list[change_page.MessageDelivery]]]:
        item, page, status = self.linked_change_records(item)
        deliveries: list[change_page.MessageDelivery] = []
        refresh = "else if(refreshNeeded || parkExpiryOwed) void pageRefresh.refresh(true);"
        loads = "const linkedChangeLoads=new WeakMap();"
        loaded = "if(slot.dataset.session===String(session)) delete slot.dataset.session;"
        change_key = "const key=card.dataset.studioChange;"
        saving = "pendingChangeVerdicts.set(key,action);"
        unconfirmed = "unconfirmed:showNotice,undone:showNotice,"
        finish = "     form.syncSendLabels?.();\n    }\n    refreshAfterListSave(refresh);"
        refresh_ready = "restorePictureDeletes();"
        for original in (refresh, loads, loaded, change_key, saving, unconfirmed, finish, refresh_ready):
            self.assertIn(original, list_page.SCRIPT)
        script = (list_page.SCRIPT
                  .replace(refresh, refresh.replace("void", "return"), 1)
                  .replace(loads, r"""let fixtureUnconfirmedVerdict;
document.addEventListener('click',()=>delete window.fixturePendingChange,true);
""" + loads, 1)
                  .replace(loaded, r"""if(slot.dataset.session===String(session)){
    delete slot.dataset.session;
    slot.dispatchEvent(new Event('fixture-change-loaded'));
   }""", 1)
                  .replace(change_key, change_key + "\n  const fixtureChange=control?.dataset.changeVerdict ? new EventTarget() : null;", 1)
                  .replace(saving, saving + "\n    if(fixtureChange) window.fixturePendingChange=fixtureChange;", 1)
                  .replace(unconfirmed, r"""unconfirmed:reason=>{
    const action=control?.dataset.changeVerdict;
    if(action) fixtureUnconfirmedVerdict={key,action,view};
    showNotice(reason);
   },undone:showNotice,""", 1)
                  .replace(finish, r"""     form.syncSendLabels?.();
    }
    const refreshed=refreshAfterListSave(refresh);
    const finishChange=()=>{
     if(window.fixturePendingChange===fixtureChange) delete window.fixturePendingChange;
     fixtureChange.dispatchEvent(new Event('fixture-change-finished'));
    };
    if(fixtureChange) Promise.resolve(refreshed).then(()=>{
     const updated=recordDetails(view.openItem)?.querySelector('[data-studio-change="'+CSS.escape(key)+'"]');
     const loading=updated?.querySelector('[data-change-card][data-session]');
     if(loading) loading.addEventListener('fixture-change-loaded',finishChange,{once:true});
     else finishChange();
    },finishChange);""", 1)
                  .replace(refresh_ready, refresh_ready + r"""
window.fixtureRefreshList=async()=>{
 const verdict=fixtureUnconfirmedVerdict;
 fixtureUnconfirmedVerdict=undefined;
 await pageRefresh.refresh(true);
 if(studioStatus.dataset.state==='Failed') throw new Error('The List snapshot failed.');
 if(!verdict) return;
 const {key,action,view}=verdict;
 const card=recordDetails(view.openItem)?.querySelector('[data-studio-change="'+CSS.escape(key)+'"]');
 const selected=card?.querySelector('[data-change-verdict="'+CSS.escape(action)+'"][aria-pressed=true]');
 if(!selected) throw new Error('The List snapshot did not show the recovered verdict for '+key+'.');
};""", 1))

        def deliver(message: change_page.MessageDelivery | change_page.NoMessageDelivery,
                    status: change_page.DeliveryStatus) -> change_page.DeliveryOutcome:
            if isinstance(message, change_page.MessageDelivery):
                deliveries.append(message)
                status.record(message)
                if delivery_finished is not None:
                    delivery_finished.set()
            return change_page.DeliveryConfirmed()

        with (patch.object(list_page, 'SCRIPT', script),
              patch.object(change_page, 'feature_review_id', return_value=''),
              patch.object(change_review, '_commit'),
              patch.object(change_review, 'end_row_scratch', return_value=[]),
              patch.object(change_page, 'deliver_with_outcome', side_effect=deliver),
              patch.object(change_page, 'deliver', side_effect=deliver),
              self.studio_review_server() as origin):
            self.open_studio_review_fixture(origin)
            browser = self.chrome()
            _ = browser.command('Emulation.setEmulatedMedia', {'features': [
                {'name': 'prefers-color-scheme', 'value': 'dark'},
                {'name': 'prefers-reduced-motion', 'value': 'reduce'}]}, browser.session)
            yield item, page, status, deliveries

    @contextmanager
    def delay_change_delivery_until_report(self, rows: tuple[str, ...]) -> Generator[None]:
        reported = {row: threading.Event() for row in rows}
        report = serve.ReviewLinksHandler.review_failure_post
        deliver = change_page.deliver_with_outcome

        def report_then_release(handler: serve.ReviewLinksHandler, query: str) -> None:
            report(handler, query)
            event = reported.get(handler.headers.get('X-Fixture-Change', ''))
            if event is not None:
                event.set()

        def deliver_after_report(message: change_page.MessageDelivery | change_page.NoMessageDelivery,
                                 status: change_page.DeliveryStatus) -> change_page.DeliveryOutcome:
            if isinstance(message, change_page.MessageDelivery) and (event := reported.get(message.row)) is not None:
                self.assertTrue(event.wait(TEST_HANG_GUARD_SECS), f"No save report for {message.row}.")
            return deliver(message, status)

        with (patch.object(serve.ReviewLinksHandler, 'review_failure_post', report_then_release),
              patch.object(change_page, 'deliver_with_outcome', deliver_after_report)):
            try:
                yield
            finally:
                for event in reported.values():
                    event.set()

    def check_studio_linked_changes(self, steps: str) -> None:
        self.studio_review_check(r"""
 const change=number=>document.querySelector('[data-studio-change="sdlc/C'+number+'"]');
 const button=(number,action)=>change(number).querySelector('form button[value="'+action+'"]');
 const thumb=(number,action)=>change(number).querySelector('[data-change-verdict="'+action+'"]');
 const heading=()=>document.querySelector('.list-changes>h3').textContent;
 const state=()=>row(1).dataset.state;
 // One guard for all the waits of the steps, so that it ends before the limit of the browser command.
 const hang=new Promise(resolve=>setTimeout(resolve,__HANG_GUARD_MS__));
 // Each condition has a name, so a timeout shows the ones that stayed false.
 const readyAll=(conditions,label,pending)=>{
  const open=()=>Object.keys(conditions).filter(name=>!conditions[name]());
  return ready(()=>!open().length,()=>label+' without '+open().join(' and '),pending);
 };
 const ready=async(condition,label,pending=window.fixturePendingChange)=>{
  const words=()=>typeof label==='function' ? label() : label;
  // A verdict shows at the press, so a wait for the saved result starts after the change finishes.
  if(pending){
   await Promise.race([
    new Promise(resolve=>pending.addEventListener('fixture-change-finished',resolve,{once:true})),
    hang.then(()=>{throw new Error('The change did not finish: '+words());}),
   ]);
   if(!condition()) throw new Error('The change finished without '+words()+'.');
  }
  if(condition()) return;
  // Each change of the page checks the condition again. Only a hang reaches the guard.
  await until(condition,hang.then(()=>'Timed out: '+words()));
 };
 const press=(number,action,text)=>{
  const control=button(number,action);
  if(!control) throw new Error('No '+action+' button for C'+number);
  control.form.elements.feedback.value=text;
  control.form.elements.feedback.dispatchEvent(new Event('input',{bubbles:true}));
  control.click();
 };
 const readyLinkedItem=async()=>{
  let item;
  await ready(()=>{
   item=dialog.querySelector('[data-list-linked-overlay] [data-list-item]');
   const detail=item && recordDetails(item);
   return dialog.open && detail?.querySelector('.list-panel') && !detail.querySelector('[data-old-detail]');
  },'the loaded detail of the linked item');
  return item;
 };
 const openLinked=number=>{
  recordDetails(row(number)).querySelector('[data-list-linked-card]').click();
  return readyLinkedItem();
 };
 const openChange=async number=>{
  await ready(()=>change(number),'the loaded detail of C'+number,null);
  const details=change(number).querySelector('details');
  if(!details.open) details.querySelector('summary').click();
  await ready(()=>change(number).querySelector('.studio-change-card'),'the open change C'+number,null);
 };
 const itemRead=()=>row(1).querySelector('[data-feedback-form] [value="read"]');
 const answerChip=()=>document.querySelector('[data-filter-row="show"] [data-filter-value="answered"]');
 const turn=()=>dispatchEvent(new MessageEvent('message',{source:parent,origin:location.origin,data:'console-shown'}));
 const refreshList=()=>window.fixtureRefreshList();
""".replace("__HANG_GUARD_MS__", str(TEST_HANG_GUARD_SECS * 1000)) + steps)

    def answer_linked_change(self, page: change_page.ReviewPage, status: change_page.DeliveryStatus,
                             row: str, words: str) -> None:
        request = status.slots(page, row).question
        assert isinstance(request, change_page.OpenQuestion)
        self.assertTrue(answer_as_owner('sdlc/' + row, words, request.question_id, status))

    def save_linked_change_request(self, item: list_records.ListItem, status: change_page.DeliveryStatus,
                                   row: str, outcome: Literal['question', 'validate'], words: str) -> None:
        key = 'sdlc/' + row
        browser = list_page.change_card_browser(status.root)
        assert browser is not None
        change = review_page.read_linked_changes(status.root, {key}, staff.snapshot(), zone=user_zone())[key]
        target = review_actions.read_linked_change_target(f'{MORTY.id}/{item.id}', change)
        card = review_page.linked_change_fields(change, target, browser)
        fields = {name: [value] for name, value in {**card, 'outcome': outcome, 'feedback': words}.items()}
        action = review_page.submit_linked_change(status.root, browser, fields, status)
        assert isinstance(action.delivery, change_page.MessageDelivery)
        status.record(action.delivery)

    def seed_old_change_ask(self, page: change_page.ReviewPage, status: change_page.DeliveryStatus,
                            row: str, words: str) -> None:
        """Keep the phase 4 migration tests on the previous record format."""
        question = change_page.OpenQuestion("list-" + uuid4().hex[:8], words, change_page.NoDelivery())
        with status.locked():
            slots = status.slots(page, row)
            change_page.retain_linked_exchange(status, page, change_page.answer_row(replace(page, rows=(row,)), row),
                                               slots, page.production)
            status.write_slots(page, row, replace(slots, question=question))
        change_review.record_review_log(page.review_list, row, "question: " + words, page.production,
                                        feedback_request_id=question.question_id)

    def open_work_question(self, item: list_records.ListItem, row: str) -> question_record.Question:
        saved = list_records.load(MORTY.id, item.id)
        question, = [entry for entry in list_question_delivery.work_questions(saved, "sdlc/" + row)
                     if entry.answer is None]
        return question

    def reply_to_work_question(self, item: list_records.ListItem, row: str, words: str) -> None:
        question = self.open_work_question(item, row)
        with patch.object(staff, "caller_identity", return_value=OWNER.current_session), redirect_stdout(io.StringIO()):
            self.assertEqual(the_list.main(["answer", item.id, "--keeper", MORTY.id,
                                            "--question", question.question_id, "--text", words]), 0)

    def seed_linked_change_question(self, page: change_page.ReviewPage, status: change_page.DeliveryStatus) -> None:
        words = 'Does the window stay open?'
        question = change_page.OpenQuestion('window-question', words, change_page.NoDelivery())
        with status.locked():
            status.write_slots(page, 'C1', replace(status.slots(page, 'C1'), question=question))
        change_review.record_review_log(page.review_list, 'C1', 'question: ' + words, page.production,
                                        feedback_request_id=question.question_id)

    def answered_list_question(self) -> list_records.ListItem:
        key = "submission/question/with-change"
        exchange = list_exchange.Exchange(list_exchange.Source.SCOPED_REPLY, key, "followup:1",
            list_exchange.Direction.ANSWER_TO_NATE, "Which layout fits?", NOW, list_exchange.Nate.USER, OTHER.id,
            list_exchange.ExchangeAnswer("Use the wide layout.", NOW, list_exchange.AnswerRead.UNREAD))
        with the_list.lock_exchange_source(key) as source:
            row = the_list.file_exchanges(source, (exchange,), exchange.question, linked=the_list.NextNumber.AVAILABLE,
                                          owner=OTHER.id, members=staff.snapshot())
        item = list_records.load(row.keeper, f"L{row.number}")
        self.assertIs(item.state, list_records.ItemState.ANSWERED)
        return item

    def rendered_list_read(self, item: list_records.ListItem, status: change_page.DeliveryStatus) -> dict[str, str]:
        saved = list_page.saved_action_state(MORTY.id, item.id, status=status, include_detail=True)
        detail = saved.get('detail_html', '')
        self.assertIn('value="read">Mark read</button>', detail)
        form = detail.split('data-feedback-form', 1)[1].split('</form>', 1)[0]
        fields = {match[1]: html.unescape(match[2]) for match in
                  re.finditer(r'<input type="hidden" name="([^"]+)" value="([^"]*)">', form)}
        return {**fields, 'action': 'read', 'words': '', 'until': ''}

    def read_answered_list_question(self) -> list_records.ListItem:
        key = "submission/question/read-answer"
        reply = list_exchange.Exchange(list_exchange.Source.SCOPED_REPLY, key, "followup:1",
            list_exchange.Direction.ANSWER_TO_NATE, "Which layout fits?", NOW, list_exchange.Nate.USER, OWNER.id,
            list_exchange.ExchangeAnswer("Use the wide layout.", NOW, list_exchange.AnswerRead.READ))
        pending = replace(reply, exchange_id="followup:2", question="Will it fit a phone?",
                          answer=list_exchange.QuestionWithoutAnswer.OPEN)
        with the_list.lock_exchange_source(key) as source:
            row = the_list.file_exchanges(source, (reply, pending), reply.question, linked=the_list.NextNumber.AVAILABLE,
                                          owner=OWNER.id, members=staff.snapshot())
        identity = f"L{row.number}"
        path = list_records.folder(row.keeper) / f"{identity}.md"
        _ = path.write_text(path.read_text().replace('state: "Working"\n', 'state: "Answered"\n', 1))
        return list_records.load(row.keeper, identity)

    def ask_first_linked_change_question(self) -> None:
        self.check_studio_linked_changes(r"""
 await openRow(row(1));
 await openChange(1);
 press(1,'question','Does the window stay open?');
 await ready(()=>change(1).querySelector('[data-change-exchange]'),'the saved question');
""")

    def check_overlapping_mark_reads(self, steps: str) -> None:
        self.file_answered_studio_question()
        source = self.add("Read the linked question", number=2)
        _ = the_list.update(MORTY.id, source.id, {"related_to": (1,)}, source="morty")
        with self.studio_review_server() as origin:
            self.open_studio_review_fixture(origin)
            self.studio_review_check(r"""
 const posts=[],reports=[],realFetch=window.fetch.bind(window);
 window.fetch=(url,options)=>{
  if(url===reviewSaveFailurePath)
   return new Promise(reply=>reports.push({reply,body:new URLSearchParams(options.body)}));
  if(url===location.pathname && options?.method==='POST' && new URLSearchParams(options.body).get('action')==='read')
   return new Promise(reply=>posts.push(reply));
  return realFetch(url,options);
 };
 const linked=async()=>{
  const detail=await openRow(row(2));
  detail.querySelector('[data-list-linked-card]').click();
  const form=()=>dialog.querySelector('[data-list-linked-overlay] [data-question-read]');
  await until(form);
  return form();
 };
 const table=async()=> (await openRow(row(1))).querySelector('[data-question-read]');
 const status=form=>form.querySelector('[data-send-status]');
 const edit=(form,words)=>{
  form.elements.words.value=words;
  form.elements.words.dispatchEvent(new Event('input',{bubbles:true}));
 };
 const send=async(form,words)=>{
  const count=posts.length;
  edit(form,words);
  form.querySelector('[value="read"]').click();
  await paint();
  if(posts.length!==count+1) throw new Error('Mark read did not submit '+words);
  return posts[count];
 };
 const unknown=reply=>reply(Response.json({state:'read'}));
 const saved=reply=>reply(Response.json({words_saved:true}));
 const missing=reply=>reply(Response.json({outcome:'missing',reason:'The save was missing.',
  save_fault:'Save failed at 7:30 AM; sent to save-holder'}));
 const checkReports=async count=>{
  const end=performance.now()+8000;
  while(reports.length<count && performance.now()<end) await paint();
  if(reports.length!==count) throw new Error('Expected '+count+' reports. Received '+reports.length+'.');
 };
""" + steps)

    def file_answered_studio_question(self) -> None:
        exchange = list_exchange.Exchange(list_exchange.Source.SCOPED_REPLY, "submission/question/answered", "followup:1",
            list_exchange.Direction.ANSWER_TO_NATE, "Which width?", NOW, list_exchange.Nate.USER, OWNER.id,
            list_exchange.ExchangeAnswer("Use 800 pixels.", NOW, list_exchange.AnswerRead.UNREAD))
        members = staff.snapshot()
        with the_list.lock_exchange_source(exchange.source_key) as source:
            _ = the_list.file_exchanges(source, (exchange,), exchange.question, linked=the_list.NextNumber.AVAILABLE,
                                        owner=OWNER.id, members=members)

    def studio_question_with_followup(self, *, two_followups: bool = False) -> list_records.ListItem:
        asked = NOW - timedelta(minutes=18)
        exchange = list_exchange.Exchange(list_exchange.Source.SCOPED_REPLY, "submission/question/updates", "followup:1",
            list_exchange.Direction.ANSWER_TO_NATE, "Which width should the Review page use?", asked, list_exchange.Nate.USER,
            OWNER.id, list_exchange.ExchangeAnswer("Use 800 pixels.", NOW - timedelta(minutes=4),
                                                   list_exchange.AnswerRead.UNREAD))
        with the_list.lock_exchange_source(exchange.source_key) as source:
            destination = the_list.file_exchanges(source, (exchange,), "Check the Review layout",
                linked=the_list.NextNumber.AVAILABLE, owner=OWNER.id, members=staff.snapshot())
        identity = f"L{destination.number}"
        question = question_record.Question("Q1", (NOW - timedelta(minutes=10)).isoformat(),
                                            "Do the controls fit at that width?")
        questions = (question,)
        if two_followups:
            questions += (question_record.Question("Q2", (NOW - timedelta(minutes=8)).isoformat(),
                                                   "Do the controls fit on mobile?"),)
        path = list_records.folder(destination.keeper) / f"{identity}.md"
        stored = path.read_text().replace("\n---\n", "\nquestions: "
                                         + json.dumps(json.dumps([question_record.stored(question)
                                                                  for question in questions])) + "\n---\n", 1)
        _ = path.write_text(stored)
        item = list_records.load(destination.keeper, identity)
        self.assertIs(item.state, list_records.ItemState.ANSWERED)
        self.assertEqual(item.questions, questions)
        return item

    def answer_studio_followup(self, item: list_records.ListItem, *,
                               question_id: str = "Q1", words: str = "Yes. All controls fit at 800 pixels.",
                               minutes_ago: int = 2) -> None:
        moment = NOW - timedelta(minutes=minutes_ago)
        clock = Mock(wraps=datetime)
        clock.configure_mock(**{"now.return_value": moment})
        with (patch.object(question_answers, "datetime", clock), patch.object(the_list, "now", return_value=moment),
              patch.object(staff, "caller_identity", return_value=MORTY.current_session), redirect_stdout(io.StringIO())):
            self.assertEqual(the_list.main(["answer", item.id, "--question", question_id, "--text", words]), 0)

    def browser_studio_question_updates(
            self, scenario: Literal["refresh", "second update", "stale read", "two answers"]) -> None:
        item = self.studio_question_with_followup(two_followups=scenario == "two answers")
        root = self.root / "reviews"
        initial = self.render_card_fixture(root, include_counts=False).decode()
        self.answer_studio_followup(item)
        answered = self.render_card_fixture(root, include_counts=False).decode()
        latest = ""
        if scenario == "second update":
            _ = the_list.update(MORTY.id, item.id, {"latest_status": "The narrow layout also fits."}, source="morty")
        elif scenario == "two answers":
            self.answer_studio_followup(item, question_id="Q2", words="The narrow layout also fits.", minutes_ago=1)
        if scenario in ("second update", "two answers"):
            latest = self.render_card_fixture(root, include_counts=False).decode()
        steps = r"""
 const detail=()=>recordDetails(row);
 const field=()=>detail().querySelector('textarea[name="words"]');
 const read=()=>detail().querySelector('[value="read"]');
 const toast=()=>detail().querySelector('[data-studio-question-update]:not([hidden])');
 const originalQuestion=detail().querySelector('[data-question="Q1"]');
 const oldText=originalQuestion.textContent,oldLog=detail().querySelector('.list-log').textContent;
 const originalToggle=row.querySelector('.list-row').textContent;
 const words='Please check the narrow layout too.';
 const secondUpdate=SECOND_UPDATE,staleRead=STALE_READ;
 field().value=words;field().dispatchEvent(new Event('input'));
 scrollTo({top:120,behavior:'instant'});
 const top=scrollY;
 const snapshotReplaced=()=>{
  const list=document.querySelector('[data-list]');
  return new Promise(resolve=>{
   const observer=new MutationObserver(()=>{
    if(!list.isConnected){observer.disconnect();resolve();}
   });
   observer.observe(list.parentElement,{childList:true});
  });
 };
 const refresh=async markup=>{
  const replaced=snapshotReplaced();
  refreshMarkup=markup;
  document.dispatchEvent(new Event('visibilitychange'));
  await replaced;
 };
 if(staleRead){
  const replaced=snapshotReplaced();
  refreshMarkup=ANSWERED;
  read().click();
  finishPost({reason:'The question changed. Check it again before marking it read.'});
  await flush();
  if(pageReads) await replaced;
  check(detail().querySelector('[data-send-status]').textContent.includes('Your words were not sent.'),
   'The stale read shows that the words were not sent.');
 }else await refresh(ANSWERED);
 const offered=toast();
 if(secondUpdate){
  await refresh(secondUpdate);
  check(offered && toast()===offered && detail().querySelectorAll('[data-studio-question-update]').length===1,
   'A second update keeps the same toast.');
 }
 check(offered?.textContent==='New updatesShow','The open question offers New updates and Show.');
 check(read()?.disabled && !detail().querySelector('[value="question"]').disabled,
  'Only Mark read is disabled.');
 read()?.click();
 check(requests.length===(staleRead ? 1 : 0),'Mark read sends no request while updates are pending.');
 check(detail().querySelector('[data-question="Q1"]')===originalQuestion && originalQuestion.textContent===oldText &&
  detail().querySelector('.list-log').textContent===oldLog && row.querySelector('.list-row').textContent===originalToggle,
  'The open item and its log stay unchanged.');
 check(field().value===words && scrollY===top,'The pending update keeps the draft and scroll position.');
 offered?.querySelector('button').click();
 const question=detail().querySelector('[data-question="Q1"]');
 check(question?.textContent.includes('Yes. All controls fit at 800 pixels.') &&
  question.querySelector('.question-unread')?.textContent==='New' &&
  question.querySelector('time:last-of-type')?.textContent==='Nov 16 12:58 EST',
  'Show draws the new answer with its mark and time.');
 check(!toast() && read()?.disabled===false,'Show hides the toast and enables Mark read.');
 check(field().value===words && scrollY===top,'Show keeps the draft and scroll position.');
 if(secondUpdate) check(detail().textContent.includes('The narrow layout also fits.'),'Show draws the latest update.');
 if(TWO_ANSWERS) check(detail().querySelector('[data-question="Q2"] .question-unread')?.textContent==='New',
  'Show marks the second incoming answer New.');
""".replace('ANSWERED', json.dumps(answered).replace('<', r'\u003c')).replace(
            'SECOND_UPDATE', json.dumps(latest).replace('<', r'\u003c')).replace(
            'STALE_READ', json.dumps(scenario == "stale read")).replace(
            'TWO_ANSWERS', json.dumps(scenario == "two answers"))
        self.browser_action_sequence(steps, add_item=False, markup=initial, reduced_motion=True,
                                     window_size=(1440, 900))

    def browser_studio_filed_reply(self, scenario: Literal["first answer", "stale read", "new mark"]) -> None:
        key = "submission/question/filed-update/" + scenario.replace(" ", "-")
        exchange = list_exchange.Exchange(list_exchange.Source.SCOPED_REPLY, key, "followup:1",
            list_exchange.Direction.ANSWER_TO_NATE, "Which width?", NOW - timedelta(minutes=5),
            list_exchange.Nate.USER, OWNER.id, list_exchange.QuestionWithoutAnswer.OPEN)
        first = replace(exchange, answer=list_exchange.ExchangeAnswer(
            "Use 800 pixels.", NOW - timedelta(minutes=4), list_exchange.AnswerRead.UNREAD))
        second = replace(exchange, exchange_id="followup:2", question="What about mobile?",
            answer=list_exchange.ExchangeAnswer(
                "Use the compact layout.", NOW - timedelta(minutes=2), list_exchange.AnswerRead.UNREAD))
        members = staff.snapshot()
        with the_list.lock_exchange_source(key) as source:
            shown = exchange if scenario == "first answer" else first
            destination = the_list.file_exchanges(source, (shown,), exchange.question,
                linked=the_list.NextNumber.AVAILABLE, owner=OWNER.id, members=members)
        identity = f"L{destination.number}"
        shown_item = list_records.load(destination.keeper, identity)
        self.assertEqual(shown_item.questions, ())
        root = self.root / "reviews"
        initial = self.render_card_fixture(root, include_counts=False).decode()
        with the_list.lock_exchange_source(key) as source:
            incoming = first if scenario == "first answer" else second
            _ = the_list.file_exchanges(source, (incoming,), exchange.question, linked=destination,
                                        owner=OWNER.id, members=members)
        self.assertEqual(list_records.load(destination.keeper, identity).questions, ())
        updated = self.render_card_fixture(root, include_counts=False).decode()
        refusal = ""
        if scenario == "stale read":
            with self.assertRaises(list_records.ListError) as rejected:
                _ = list_page.submit(root, urlencode(self.fields(shown_item, "read")))
            refusal = str(rejected.exception)
            self.assertEqual(refusal, "A new answer arrived. Read it, then press Mark read again.")
        assert isinstance(incoming.answer, list_exchange.ExchangeAnswer)
        steps = r"""
 const detail=()=>recordDetails(row);
 const reply=()=>[...detail().querySelectorAll('.page-question p')].find(p=>p.textContent===NEW_WORDS);
 const toast=()=>detail().querySelector('[data-studio-question-update]');
 const oldLog=detail().querySelector('.list-log').textContent;
 const previousMark=detail().querySelector('.question-unread');
 const earlierWords=previousMark?.closest('h3')?.nextElementSibling?.textContent;
 const content=document.querySelector('[data-list]');
 const replaced=new Promise(resolve=>{
  const observer=new MutationObserver(()=>{
   if(!content.isConnected){observer.disconnect();resolve();}
  });
  observer.observe(content.parentElement,{childList:true});
 });
 refreshMarkup=UPDATED_PAGE;
 const refusal=READ_REFUSAL;
 if(refusal){
  detail().querySelector('[value="read"]').click();
  finishPost({reason:refusal});
  await flush();
  if(pageReads) await replaced;
  check(!detail().querySelector('[data-send-status]').textContent,'The stale read shows no refusal.');
 }else{
  document.dispatchEvent(new Event('visibilitychange'));
  await replaced;
 }
 check(toast()?.textContent==='New updatesShow','A filed reply offers Show.');
 check(!reply() && detail().querySelector('.list-log').textContent===oldLog,'Show controls when the reply and log appear.');
 toast()?.querySelector('button').click();
 check(reply(),'Show reveals the filed reply.');
 if(CHECK_MARK){
  check(reply()?.closest('.page-question').querySelector('.question-unread')?.textContent==='New',
   'Show marks the new filed reply New.');
  // Item 1087: the open item shows the newest answer. An earlier answer keeps its mark on its card,
  // or it moves to the log.
  const shownCard=reply()?.closest('.page-question');
  const earlierCard=[...detail().querySelectorAll('.page-question')]
   .find(card=>card!==shownCard && card.textContent.includes(earlierWords));
  check(earlierCard ? earlierCard.querySelector('.question-unread')?.textContent===previousMark?.textContent
   : detail().querySelector('.list-log').textContent.includes(earlierWords),
   'Show keeps the mark on the earlier answer, or moves the answer to the log.');
 }
""".replace('UPDATED_PAGE', json.dumps(updated).replace('<', r'\u003c')).replace(
            'NEW_WORDS', json.dumps(incoming.answer.text)).replace('READ_REFUSAL', json.dumps(refusal)).replace(
            'CHECK_MARK', json.dumps(scenario == "new mark"))
        self.browser_action_sequence(steps, add_item=False, markup=initial, reduced_motion=True,
                                     open_number=destination.number)

    def browser_studio_asks_after_update(self, initial: str, updated: str, *, ask_available: bool = True) -> None:
        steps = r"""
 const detail=()=>recordDetails(row);
 const toast=()=>detail().querySelector('[data-studio-question-update]');
 const words='Do the controls fit on mobile?';
 form.elements.words.value=words;form.elements.words.dispatchEvent(new Event('input'));
 refreshMarkup=UPDATED_PAGE;
 const nextPage=new DOMParser().parseFromString(refreshMarkup,'text/html');
 const updated=nextPage.querySelector('[data-feedback-form]');
 if(!ASK_AVAILABLE){
  updated.querySelector('[value="question"]').remove();
  refreshMarkup='<!doctype html>'+studioFixtureMarkup(nextPage.documentElement);
 }
 const content=document.querySelector('[data-list]');
 await new Promise((resolve,reject)=>{
  const deadline=setTimeout(()=>{
   observer.disconnect();reject(new Error('The new Studio page did not replace the list.'));
  },3500);
  const observer=new MutationObserver(()=>{
   if(!content.isConnected){observer.disconnect();clearTimeout(deadline);resolve();}
  });
  observer.observe(content.parentElement,{childList:true});
  document.dispatchEvent(new Event('visibilitychange'));
 });
 const ask=detail().querySelector('[value="question"]');
 check(toast() && !ask.disabled,'Ask a follow-up stays enabled while the toast shows.');
 ask.click();
 if(!ASK_AVAILABLE){
  check(requests.length===0,'The updated form has no Ask button.');
  check(document.body.innerText.includes('Studio could not send the follow-up.'),'Studio shows the send failure.');
  check(detail().querySelector('textarea[name="words"]').value===words,'Studio keeps the draft.');
 }else{
  const sent=requests[0];
  check(requests.length===1 && sent.get('action')==='question' && sent.get('words')===words,
   'Ask a follow-up submits the draft once.');
  check(sent?.get('request').split('.')[0]===updated.elements.request.value &&
   sent?.get('token')===updated.elements.token.value,'The follow-up sends the new signed fingerprint.');
  check(!toast() && detail().querySelector('[data-question="Q1"] .question-unread')?.textContent==='New' &&
   detail().querySelector('textarea[name="words"]').value===words,'Ask draws the answer and keeps the draft during the save.');
  if(sent) finishPost({item_state:'Answered',parked:'false'});
 }
""".replace('UPDATED_PAGE', json.dumps(updated).replace('<', r'\u003c')).replace('ASK_AVAILABLE', json.dumps(ask_available))
        self.browser_action_sequence(steps, add_item=False, markup=initial, reduced_motion=True)

    def browser_studio_repeats_a_lost_followup(self, item: list_records.ListItem) -> None:
        words = "Do the controls fit on mobile?"
        answer = "All controls fit on mobile."
        with (patch.object(change_page, "send_question", return_value=question_outcome()) as send,
              self.studio_review_server() as origin):
            self.open_studio_review_fixture(origin, "#show=answered")
            self.studio_review_check(r"""
 const item=row(1);
 const form=(await openRow(item)).querySelector('[data-question-read]');
 const post=window.fetch.bind(window);
 let lostReplies=2;
 window.followupPosts=[];
 window.fetch=async (path,options)=>{
  const body=new URLSearchParams(options?.body);
  if(options?.method!=='POST' || body.get('action')!=='question') return post(path,options);
  followupPosts.push(body);
  const response=await post(path,options);
  if(lostReplies>0 && response.ok){
   lostReplies--;
   throw new Error('Fixture lost response');
  }
  return response;
 };
 form.elements.words.value=FOLLOWUP_WORDS;
 form.elements.words.dispatchEvent(new Event('input'));
 form.querySelector('[value="question"]').click();
 await until(()=>!form.dataset.sending);
 check(followupPosts.length===3 && lostReplies===0 && new Set(followupPosts.map(String)).size===1,
  'The page repeats the same follow-up until a reply arrives.');
 // The form of a question that waits for an answer has no Mark read button.
 const next=recordDetails(row(1)).querySelector('[data-feedback-form]');
 check(next && !next.elements.words?.value,'The confirmed follow-up clears its words.');
""".replace("FOLLOWUP_WORDS", json.dumps(words)))
            saved = list_records.load(MORTY.id, item.id)
            self.assertEqual([(question.question_id, question.words) for question in saved.questions
                              if question.words == words], [("Q2", words)])
            self.answer_studio_followup(item, question_id="Q2", words=answer, minutes_ago=1)
            self.studio_review_check(r"""
 const detail=()=>recordDetails(row(1));
 const toast=()=>detail().querySelector('[data-studio-question-update]');
 const answered=()=>detail()?.querySelector('[data-question="Q2"]')?.textContent.includes(FOLLOWUP_ANSWER);
 document.dispatchEvent(new Event('visibilitychange'));
 // The sent question leaves the Answered tab, so its row can close. The answer brings the row back.
 // An open row can offer the filed question first and its answer next.
 const returned=()=>!recordIsOpen(row(1)) && !row(1).hidden && row(1).dataset.unread==='true';
 const deadline=new Promise((_,reject)=>setTimeout(()=>reject(new Error('Studio did not show the answer: '+
  JSON.stringify({open:recordIsOpen(row(1)),hidden:row(1).hidden,row:{...row(1).dataset},
   detail:detail()?.textContent}))),15000));
 deadline.catch(()=>{});
 while(!answered()){
  await Promise.race([until(()=>toast() || answered() || returned()),deadline]);
  if(toast()) toast().querySelector('button').click();
  else if(!answered()) await Promise.race([openRow(row(1)),deadline]);
  await paint();
 }
 check(followupPosts.length===3,'The answer sends no other follow-up.');
""".replace("FOLLOWUP_ANSWER", json.dumps(answer)))
            saved = list_records.load(MORTY.id, item.id)
            self.assertEqual([(question.question_id, question.words) for question in saved.questions
                              if question.words == words], [("Q2", words)])
            send.assert_called_once()
            self.studio_review_check(r"""
 const [first,...retries]=followupPosts;
 check(retries.every(retry=>first.get('request')===retry.get('request') && first.get('token')===retry.get('token')),
  'Both retries use the original signed request.');
""")

    def studio_team_question(self, *, refusal: update_registration.RefusalCard | None = None) -> list_records.ListItem:
        members = staff.snapshot()
        parts = update_registration.QuestionParts(
            ask="Which layout should the Review page use?",
            context="Both layouts fit the list. The wide layout gives each card more space.",
            items=[], choices=["Use the compact layout.", "Use the wide layout."],
            recommend="Use the wide layout so readers can see the controls.",
        )
        question = update_registration.OutstandingItem(since=NOW.strftime("%Y-%m-%dT%H:%M"), text=parts["ask"],
            question=update_registration.question_text(parts), asked_by=DWIGHT.id, parts=parts)
        if refusal is not None:
            question["permission_refusals"] = ["refusal-1"]
            question["refusal_card"] = refusal.fields()
        folder = record_store.default_question_folder(MORTY.id)
        folder.mkdir(parents=True, exist_ok=True)
        record = update_registration.QuestionRecord(folder / f"question-{DWIGHT.id}-layout.md",
                                                     MORTY.id, DWIGHT.id, question, "open")
        update_registration.write_question_record(record)
        answer_sources.file_saved_question(record, members)
        item, = the_list.records(MORTY.id)
        return item

    def answered_team_question(self) -> list_records.ListItem:
        item = self.studio_team_question()
        self.file_team_answer(item)
        answered = the_list.update(MORTY.id, item.id, {"owner": OWNER.id, "producer": DWIGHT.id}, source=MORTY.name)
        self.assertIs(answered.state, list_records.ItemState.ANSWERED)
        return answered

    def file_team_answer(self, item: list_records.ListItem) -> None:
        prompt, = the_list.question_item_exchanges(item)
        prompt = replace(prompt, answer=list_exchange.ExchangeAnswer(
            "Use the wide layout.", NOW - timedelta(minutes=10), list_exchange.AnswerRead.NOT_TRACKED))
        reply = list_exchange.Exchange(list_exchange.Source.STAFF_QUESTION, prompt.source_key, "followup:1",
            list_exchange.Direction.ANSWER_TO_NATE, "Will the controls fit?", NOW - timedelta(minutes=9),
            list_exchange.Nate.USER, OWNER.id, list_exchange.ExchangeAnswer(
                "Yes, with the new spacing.", NOW - timedelta(minutes=5), list_exchange.AnswerRead.UNREAD))
        destination = list_destination.ListDestination(MORTY.id, item.number)
        members = staff.snapshot()
        with the_list.lock_exchange_source(prompt.source_key) as source:
            _ = the_list.file_exchanges(source, (prompt,), item.title, linked=destination, owner=OWNER.id, members=members)
            _ = the_list.file_exchanges(source, (prompt, reply), item.title, linked=destination, owner=OWNER.id, members=members)

    def render_item_links_panel(self, entry: list_page.ListRecord, sections: str, today: datetime,
                                names: staff_names.StaffNames, unread_answers: frozenset[str], *,
                                schedule: list_page.DisplayedSchedule = list_records.NoSchedule.UNSET) -> str:
        progress = list_page.item_progress(entry.item, names, schedule)
        return list_page.detail_panel(entry, sections, today, names, list_page.UnreadItemReplies({identity: today for identity in unread_answers}),
                                      progress, schedule=schedule, definition=workflow.FIXED)

    def legacy_log(self, *lines: str) -> str:
        item = self.add("Keep the original log")
        path = list_records.folder(MORTY.id) / f"{item.id}.md"
        body, marker, _ = path.read_text().partition("## Log\n\n")
        _ = path.write_text(body + marker + "\n".join(lines) + "\n")
        rendered = self.render_card_fixture(self.root / "reviews").decode()
        return rendered.split('<ol class="list-log">', 1)[1].split("</ol>", 1)[0]

    def long_log_item(self, entries: int = 30) -> list_records.ListItem:
        item = self.add("Long log", number=1, evidence="")
        for update in range(entries):
            _ = the_list.update(MORTY.id, item.id, {"next_step": f"Check result {update}."}, source="morty")
        return item

    def set_log_max_height(self, rem: int) -> None:
        config = self.root / "config" / "review_links.conf"
        text = config.read_text()
        self.assertIn("list_log_max_height_rem=16\n", text)
        _ = config.write_text(text.replace("list_log_max_height_rem=16\n", f"list_log_max_height_rem={rem}\n"))

    @override
    def setUp(self) -> None:
        _ = self.enterContext(fsync_skipped())
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory(prefix="list-page-test-")))
        _ = self.enterContext(patch.object(record_store, "configured_review_vaults", return_value=()))
        config = self.root / "config"
        changes = self.root / "change-reviews"
        _ = shutil.copytree(self.browser_root / "config", config)
        _ = write_config_fixture(config / "models.conf")
        _ = write_config_fixture(config / "statusline.conf", f"rebuild.cache={self.root / 'rebuild-cache'}\n")
        _ = write_config_fixture(config / "review_links.conf", f"studio_avatar_root={self.root / 'avatars'}\n")
        _ = write_config_fixture(config / "console.conf", f"page.list.owner={MORTY.id}\n")
        _ = (config / "change_review.conf").write_text(
            f"lists_directory={changes}\nreview_links_directory={self.root / 'reviews'}\n# whole: 1..\ngit_step_timeout_seconds=300\n")
        environment = {name: value for name, value in os.environ.items() if not name.startswith("GIT_")}
        environment.update({"CONF_DIR": str(config), "CHANGE_REVIEW_DIR": str(changes),
            "SHOWRUNNER_STATE_DIR": str(self.root / "state"), "STAFF_FILE": str(self.root / "staff.json"),
            "XDG_STATE_HOME": str(self.root / "xdg-state"),
            "USER_ZONE": "America/New_York", "REVIEW_LINKS_ROOT": str(self.root / "reviews"),
            "FOR_YOU_ACTIONS_DIR": str(self.root / "for-you-actions")})
        _ = cast(object, self.enterContext(patch.dict(os.environ, environment, clear=True)))
        _ = self.enterContext(patch.object(send, "STATE", review_hold.message_state_directory()))
        _ = (self.root / "staff.json").write_text(json.dumps({"schema": 1, "rows": [
            row.to_json() for row in (MORTY, DWIGHT, OWNER, OTHER)]}))
        _ = self.enterContext(patch.object(the_list, "now", return_value=NOW))
        _ = self.enterContext(patch.object(time, "time", return_value=NOW.timestamp()))
        _ = self.enterContext(patch.object(list_page, "_list_producer_availability", the_list.ListProducerAvailabilityCache()))
        _ = self.enterContext(patch.object(the_list, "_list_producer_check_wait_seconds", return_value=TEST_HANG_GUARD_SECS))
        _ = self.enterContext(patch.object(rebuild_row, "read", return_value=rebuild_row.RebuildAnswer((), False)))
        # The tests of the Closed rows run with the Settings switch on; StudioClosedSwitchTests turn it off.
        _ = self.enterContext(patch.object(settings_page, "studio_shows_closed", return_value=True))
        _ = change_page.console_folder(self.root / "reviews")

    def assign_legacy_producer(self, item: list_records.ListItem, identity: staff.StaffId) -> list_records.ListItem:
        producer = replace(MORTY, id=identity)
        with patch.object(staff, "authority_snapshot", return_value=staff.StaffSnapshot((producer,))):
            return the_list.update(MORTY.id, item.id, {"producer": identity}, source="morty")

    def add(self, title: str, state: list_records.ItemState = list_records.ItemState.WORKING, *,
            owner: list_records.ItemOwner = OWNER.id, number: int | the_list.NextNumber = the_list.NextNumber.AVAILABLE,
            next_check: list_records.NextCheck = list_records.NoTimestamp.UNSET,
            evidence: str = "Read https://example.invalid/proof?x=1&y=2.",
            marks: frozenset[list_records.ItemMark] = list_records.NO_ITEM_MARKS,
            item_type: list_records.ItemType | list_records.NoItemType = list_records.ItemType.TASK) -> list_records.ListItem:
        changes: the_list.ItemChanges = {
            "state": state, "marks": marks, "next_check": next_check, "next_step": "Read the result and check the page.",
            "latest_status": "The page reads the saved records.", "done_when": "The checks pass.",
            "evidence": evidence,
            "eta": list_records.EtaRange(NOW + timedelta(hours=1), NOW + timedelta(hours=2))}
        if isinstance(item_type, list_records.ItemType):
            changes["item_type"] = item_type
        item = the_list.add(MORTY.id, title, owner=owner, number=number, source="nate", changes=changes)
        if isinstance(item_type, list_records.ItemType):
            return item
        # Item 753: only a record from before the type field has no type.
        path = list_records.folder(MORTY.id) / f"{item.id}.md"
        _ = path.write_text(re.sub(r"^item_type: .*\n", "", path.read_text(), count=1, flags=re.MULTILINE))
        the_list.publish_list_replacements((path,))
        return list_records.load(MORTY.id, item.id)

    def fixture_items(self) -> list[list_records.ListItem]:
        paused = self.add("Shared documentation structure", number=41, marks=frozenset({list_records.ItemMark.PAUSED}))
        removed = self.add("Removed task", number=54)
        waiting = self.add("Remove the mesh code", number=58, marks=frozenset({list_records.ItemMark.NEEDS_ME}))
        done = self.add("Read the delivered page", list_records.ItemState.DELIVERED, number=63)
        status = self.add("Console status", number=105, owner=OTHER.id, next_check=NOW - timedelta(minutes=10))
        latest = self.add("The List in the console Straße", number=106, next_check=NOW + timedelta(hours=1))
        items = [waiting, status, latest, paused, done, removed]
        _ = the_list.mark_read(MORTY.id, items[0].id, source="nate")
        _ = the_list.update(MORTY.id, items[1].id, {"producer": DWIGHT.id}, source="morty")
        _ = the_list.update(MORTY.id, items[3].id, {"producer": DWIGHT.id}, source="morty")
        _ = the_list.park(MORTY.id, items[3].id, NOW + timedelta(days=2), source="nate")
        _ = the_list.close(MORTY.id, items[5].id, "The user removed this task.", source="nate")
        return items

    def fields(self, item: list_records.ListItem, action: str, **changes: str) -> dict[str, str]:
        folder = change_page.console_folder(self.root / "reviews")
        secret = change_browser.browser_manifest(folder)[0]
        replies = list_page.unread_item_replies(item, list_page.ItemChangesSection())
        form = list_page.signed_form_fields(list_page.ListRecord(MORTY.id, item), secret,
                                            change_read=replies.read_data() if action == "read" else "")
        fields = {match[1]: html.unescape(match[2]) for match in
                  re.finditer(r'<input type="hidden" name="([^"]+)" value="([^"]*)">', form)}
        return {**fields, "action": action, "words": "", "until": "", **changes}

    def waiting_dwight_item(self) -> tuple[list_records.ListItem, dict[str, str]]:
        item = self.add("Read the waiting result", number=107, marks=frozenset({list_records.ItemMark.NEEDS_ME}))
        item = the_list.update(MORTY.id, item.id, {"producer": DWIGHT.id}, source="morty")
        return item, self.fields(item, "read")

    @staticmethod
    @contextmanager
    def list_clock_after_lock(moment: datetime) -> Generator[None]:
        @contextmanager
        def lock_at_time(path: Path) -> Generator[file_lock.LockResult]:
            with file_lock.exclusive(path) as lock, patch.object(the_list, "now", return_value=moment):
                yield lock

        with patch.object(record_store, "exclusive", lock_at_time):
            yield

    @staticmethod
    def finish_next_scheduled_run(identity: str) -> list_records.ListItem:
        store = record_store.NumberedRecords(MORTY.id, "list", "L", "list item", list_records.ListError)
        with store.locked():
            schedule = list_records.load(MORTY.id, identity).schedule
            assert isinstance(schedule, list_records.ScheduledSeries)
            selected = schedule.next_run()
            assert isinstance(selected, list_records.SeriesRun)
            finished = schedule.finish_runs((selected.number,))
            fields, body = store.read(identity)
            saved = cast(dict[str, object], json.loads(fields["schedule"]))
            saved.update(runs_used=finished.runs_used, finished_runs=sorted(finished.finished_runs))
            fields["schedule"] = json.dumps(saved)
            store.write(identity, fields, body)
            return list_records.load(MORTY.id, identity)

    def browser_waiting_parking_refresh(self, *, unpark: bool, active_park: bool = False,
                                        lost: bool = False) -> None:
        item = self.add("Keep a draft while waiting", number=3, marks=frozenset({list_records.ItemMark.NEEDS_ME}))
        root = self.root / "reviews"
        status = change_page.DeliveryStatus(root)
        if unpark:
            _ = the_list.park(MORTY.id, item.id, NOW + timedelta(days=2), source="nate")
        before = self.render_card_fixture(root, include_counts=False, status=status).decode()
        with patch.object(change_page, "send_question", return_value=question_outcome()):
            list_page.deliver(list_page.submit(root, urlencode(
                self.fields(item, "question", words="Which check passed?")), status))
        waiting = self.render_card_fixture(root, include_counts=False, status=status).decode() if unpark else None
        action = "unpark" if unpark else "park"
        submission = list_page.submit(root, urlencode(self.fields(item, action, until="delivered")), status)
        outcome = list_page.saved_action_state(MORTY.id, item.id, status=status)
        response: dict[str, object] = dict(outcome)
        if isinstance(submission, list_page.ListUnparkSubmission):
            response["unpark_outcome"] = submission.response_outcome(outcome).value
        saved = self.render_card_fixture(root, include_counts=False, status=status).decode()
        with (patch.object(staff, "caller_identity", return_value=MORTY.current_session),
              redirect_stdout(io.StringIO())):
            self.assertEqual(the_list.main(["answer", item.id, "--question", "Q1", "--text", "The check passed."]), 0)
        answered = self.render_card_fixture(root, include_counts=False, status=status).decode()
        fixture = json.dumps({
            "waiting": waiting, "action": action, "response": response, "saved": saved, "answered": answered,
            "lost": lost,
        }).replace("</", "<\\/")
        if active_park:
            self.browser_action_sequence(r"""
 const fixture=FIXTURE;
 const item=()=>document.querySelector('[data-number="3"]');
 const refresh=async markup=>{
  refreshMarkup=markup;
  dispatchEvent(new MessageEvent('message',{source:parent,origin:location.origin,data:'console-shown'}));
  await flush();
 };
 form.elements.words.value='Keep these unsent words.';
 form.elements.words.dispatchEvent(new Event('input'));
 refreshMarkup=fixture.saved;
 submit('park-until-delivered');
 check(document.querySelector('[data-record-inline-view]') && recordIsOpen(item()),'The item stays active while Park waits for its result.');
 check(requests[0].get('words')==='Keep these unsent words.','Park sends the words in the box.');
 if(fixture.lost){readback=()=>({...fixture.response,park_request_saved:true});await loseParkPost();losePost();}
 else finishPost(fixture.response);
 await flush();
 check(!document.querySelector('[data-record-inline-view]') && !recordIsOpen(item()),'Park collapses the active row when the saved item is waiting.');
 show('parked');
 check(!item().hidden && item().dataset.waitingForAnswer==='true','The waiting item appears in Parked.');
 item().querySelector('.list-toggle').click();
 check(document.querySelector('[data-record-inline-view]') &&
  recordDetails(item()).querySelector('[data-feedback-form] textarea[name="words"]'),
  'Reopening the waiting item shows the words box.');
 document.querySelector('[data-list-item] .list-toggle[aria-expanded=true]').click();
 await refresh(fixture.answered);
 show('all');item().querySelector('.list-toggle').click();
 check(document.querySelector('[data-record-inline-view]') && recordDetails(item()).querySelector('textarea[name="words"]').value==='Keep these unsent words.',
  'The dialog retains the unsent text through Park, waiting, closure and the answer.');
""".replace("FIXTURE", fixture), reduced_motion=True, add_item=False, markup=before, open_number=3)
            return
        self.browser_action_sequence(r"""
 const fixture=FIXTURE;
 const parks=fixture.action==='park';
 const current=()=>document.querySelector('[data-number="3"]');
 const other=()=>document.querySelector('[data-number="2"]');
 const numbers=()=>[...document.querySelectorAll('[data-number="2"],[data-number="3"]')]
  .map(item=>item.dataset.number).join(',');
 const refresh=async markup=>{
  refreshMarkup=markup;
  dispatchEvent(new MessageEvent('message',{source:parent,origin:location.origin,data:'console-shown'}));
  await flush();
 };
 const input=recordDetails(current()).querySelector('[data-feedback-form] textarea');
 input.value='Keep the words for this item.';
 input.dispatchEvent(new Event('input'));
 if(fixture.waiting) await refresh(fixture.waiting);
 const prior=current(),beforeOrder=numbers(),otherRow=other();
 const draft=recordDetails(otherRow).querySelector('[data-feedback-form] textarea');
 const editOther=()=>{
  otherRow.querySelector('.list-toggle').click();
  draft.value='Keep the words for the other item.';
  draft.dispatchEvent(new Event('input'));
  draft.focus();draft.setSelectionRange(5,14,'backward');
 };
 if(!parks){
  editOther();prior.querySelector('.list-toggle').click();
  const unpark=recordDetails(prior).querySelector('[data-feedback-form] [value="unpark"]');
  check(unpark?.getClientRects().length,'The waiting row shows Unpark in the shared form.');
 }
 const methods=[];
 window.fetch=new Proxy(window.fetch,{apply(fetch,receiver,args){
  if(!String(args[0]).endsWith('/confirm')) methods.push(args[1]?.method || 'GET');
  return Reflect.apply(fetch,receiver,args);
 }});
 refreshMarkup=fixture.saved;
 // Item 1084: the log is folded under its button. Open it before the save: the row in motion takes no click.
 if(!parks) recordDetails(prior).querySelector('[data-log-toggle]').click();
 submit(parks ? 'park-until-delivered' : 'unpark',recordDetails(prior).querySelector('[data-feedback-form]'));
 if(parks) editOther();
 else recordDetails(prior).querySelector('.list-log-scroll').focus();
 finishPost(fixture.response);
 await flush();
 check(methods.join()==='POST,GET','The save makes one List GET while the item waits.');
 const refreshed=current(),freshDraft=recordDetails(other()).querySelector('[data-feedback-form] textarea');
 // The open row keeps its node; a closed row takes the fresh one.
 check((parks ? refreshed!==prior && other()===otherRow : refreshed===prior) && beforeOrder===(parks ? '3,2' : '2,3') &&
  numbers()===(parks ? '2,3' : '3,2'),'The refresh moves the waiting row to its new group.');
 if(parks){
  check(freshDraft.value==='Keep the words for the other item.','Refresh keeps the other draft.');
  check(!recordIsOpen(refreshed),'Refresh keeps the row closed after the user opens another row.');
  check(document.activeElement===freshDraft && freshDraft.selectionStart===5 &&
   freshDraft.selectionEnd===14 && freshDraft.selectionDirection==='backward',
   'Park keeps focus and the selection in the other draft.');
  refreshed.querySelector('.list-toggle').click();
 }else check(document.activeElement===recordDetails(refreshed).querySelector('.list-log-scroll'),
  'Unpark keeps focus on the log in the waiting row.');
 check(recordIsOpen(refreshed) &&
  recordDetails(refreshed).querySelector('[data-waiting-questions]').textContent.includes('Which check passed?'),
  'The open row shows the waiting question.');
 await refresh(fixture.answered);
 check(recordDetails(current()).querySelector('[data-feedback-form] textarea').value==='Keep the words for this item.',
  'The item draft returns after the producer answers.');
 if(!parks){
  other().querySelector('.list-toggle').click();
  check(recordDetails(other()).querySelector('[data-feedback-form] textarea').value==='Keep the words for the other item.',
   'The other draft returns when its item reopens.');
 }
""".replace("FIXTURE", fixture), reduced_motion=True, add_item=False, markup=before, open_number=3)

    def browser_list_save_animation(self, cases: tuple[str, ...], *,
                                    scroll_start: Literal["top", "row", "bottom"], open_number: int = 5) -> None:
        root = self.root / "reviews"
        for number in range(1, 18):
            _ = self.add(f"List item {number}", number=number)
        before = self.render_card_fixture(root, include_counts=False).decode()
        _ = the_list.update(MORTY.id, "L1", {"marks": frozenset({list_records.ItemMark.BLOCKED})}, source="morty")
        after = self.render_card_fixture(root, include_counts=False).decode()
        steps = r"""
 const main=document.querySelector('main'),firstContent=main.firstElementChild;
 const summary=()=>document.querySelector('[data-number="ANCHOR_NUMBER"] .list-row');
 const currentTop=()=>summary().getBoundingClientRect().top;
 const frame=()=>new Promise(resolve=>requestAnimationFrame(()=>requestAnimationFrame(resolve)));
 show('working');
 form.elements.words.value='Keep this result.';
 form.elements.words.dispatchEvent(new Event('input'));
 submit('tell');
 summary().querySelector('.list-toggle').click();
 const bottom=()=>document.scrollingElement.scrollHeight-document.scrollingElement.clientHeight;
 const positions={top:0,row:currentTop()-150,bottom:bottom()};
 scrollTo({top:positions[SCROLL_START],behavior:'instant'});
 await frame();
 const top=currentTop(),startingScroll=scrollY,startingLimit=bottom();
 check(top>0 && top<innerHeight && row.querySelector('.list-row').getBoundingClientRect().top<top,
  'The saved item is above the new open row.');
 refreshMarkup=AFTER_PAGE;
 finishPost({item_state:'Blocked',unread:'false'});
 await flush();
 const animation=document.querySelector('[data-record-motion]')?.getAnimations({subtree:true})[0];
 if(!animation) throw new Error('The save result did not animate the row above.');
 animation.pause();
 const clip=animation.effect.target;
 const duration=animation.effect.getTiming().duration;
"""
        steps = steps.replace("ANCHOR_NUMBER", str(open_number)).replace("SCROLL_START", json.dumps(scroll_start)).replace(
            "AFTER_PAGE", json.dumps(after).replace("</", r"<\/"))
        for case, checks in enumerate(cases):
            with self.subTest(case=case):
                height = 1050 if scroll_start == "bottom" else 800
                self.browser_action_sequence(steps + checks, add_item=False, markup=before, window_size=(1280, height))

    def save_attempt_before_the_keeper_flag(self, status: change_page.DeliveryStatus,
                                            saved_state: delivery_state.QuestionSendState,
                                            receipt: delivery_state.NoQuestionSendReceipt | delivery_state.QuestionSendReceipt
                                            ) -> tuple[Path, delivery_state.QuestionAttempt, change_page.SavedQuestionDelivery]:
        item = self.add("The question from before the keeper flag")
        asked = list_page.submit(status.root, urlencode(self.fields(item, "question", words="Which check passed?")), status)
        assert isinstance(asked, list_page.ListQuestionDelivery)
        delivery = asked.delivery
        assert isinstance(delivery, change_page.PageQuestionSend)
        assert isinstance(delivery.job, change_page.QuestionJob)
        claimed = delivery.job.record
        current = list_records.load(MORTY.id, item.id)
        saved = change_page.list_question_target(Path(claimed.source.path), current.id, current.number, current.title,
                                                 MORTY.id, keeper=MORTY.id).saved(current.questions[0])
        before_keeper = saved.message.replace(f" --keeper {shlex.quote(MORTY.id)}", "")
        self.assertNotEqual(before_keeper, saved.message)
        path = status.path(delivery.page, delivery.row)
        with status.locked():
            change_page.advance_question_attempt(path, claimed, replace(
                claimed, state=saved_state, message=before_keeper,
                owner=delivery_state.NoQuestionSendOwner(), receipt=receipt))
        _ = delivery.job.release()
        return path, change_page.read_question_attempt(path), saved

    def file_repaired_report(self, title: str, instructions: str = "Open the menu.", *,
                             kind: list_records.ReportKind = list_records.ReportKind.BUG) -> list_records.ListItem:
        native = investigation.write_record(OWNER.id, title, "The menu hides choices.", waiting_why="sdlc checks the menu.")
        report = list_records.ListReport(kind, review_items.investigation_record_key(native), native.question)
        destination = the_list.file_report(MORTY.id, report, native.title, owner=OWNER.id, producer=DWIGHT.id,
                                           unit="", source="nate")
        identity = f"L{destination.number}"
        _ = the_list.update(MORTY.id, identity, {"state": list_records.ItemState.WORKING}, source="dwight")
        return the_list.update(MORTY.id, identity, {"state": list_records.ItemState.DELIVERED, "next_step": instructions},
                               source="dwight")

    def studio_evaluate(self, expression: str) -> object:
        browser = self.chrome()
        result = browser.command("Runtime.evaluate",
            {"expression": expression, "awaitPromise": True, "returnByValue": True}, browser.session)
        self.assertNotIn("exceptionDetails", result, result)
        return cast(dict[str, object], result["result"]).get("value")

    def studio_click(self, expression: str, *, before_release: Callable[[], None] | None = None) -> None:
        browser = self.chrome()
        point = self.studio_evaluate("""(async()=>{
 const end=performance.now()+3000;
 while(performance.now()<end){
  const button=BUTTON;
  if(button && !button.disabled){
   button.scrollIntoView({block:'center',behavior:'instant'});
   const rect=button.getBoundingClientRect(),x=rect.x+rect.width/2,y=rect.y+rect.height/2;
   if(button.contains(document.elementFromPoint(x,y))) return {x,y};
  }
  await new Promise(resolve=>requestAnimationFrame(resolve));
 }
 throw new Error('The button did not become available.');
})()""".replace("BUTTON", expression))
        for event, buttons in (("mousePressed", 1), ("mouseReleased", 0)):
            if event == "mouseReleased" and before_release is not None:
                before_release()
            _ = browser.command("Input.dispatchMouseEvent",
                {**cast(dict[str, object], point), "type": event, "button": "left", "buttons": buttons, "clickCount": 1},
                browser.session)

    def studio_wait(self, condition: str) -> None:
        result = self.studio_evaluate("""(async()=>{
 // A save can be slow on a busy machine. The limit is below the 20 s limit of the browser command.
 const end=performance.now()+18000;
 while(!(CONDITION)){
  if(performance.now()>end) return false;
  await new Promise(resolve=>requestAnimationFrame(resolve));
 }
 return true;
})()""".replace("CONDITION", condition))
        if result is not True:
            self.fail(f"{condition}\n{self.studio_wait_state(condition)}")

    def studio_wait_state(self, condition: str) -> object:
        """Describe the rows the condition names, the selected chips and the last Studio requests."""
        numbers = sorted(set(re.findall(r'data-number="(\d+)"', condition)))
        return self.studio_evaluate("""(()=>{
 const rows=Object.fromEntries(NUMBERS.map(number=>{
  const row=document.querySelector('[data-list-item][data-number="'+number+'"]');
  return [number,row ? {hidden:row.hidden,...row.dataset} : null];
 }));
 const chips=[...document.querySelectorAll('[data-filter-row] [aria-pressed="true"]')].map(button=>button.id);
 const requests=performance.getEntriesByType('resource').filter(entry=>entry.name.includes('/console/'))
  .slice(-8).map(entry=>({path:new URL(entry.name).pathname+new URL(entry.name).search,
   status:entry.responseStatus,start:Math.round(entry.startTime),ms:Math.round(entry.duration)}));
 return JSON.stringify({now:Math.round(performance.now()),hash:location.hash,chips,rows,requests});
})()""".replace("NUMBERS", json.dumps(numbers)))

    def answer_studio_question(self, item: list_records.ListItem) -> None:
        question = list_records.load(MORTY.id, item.id).questions[-1]
        recipient = staff.snapshot().by_id(question.recipient_id(MORTY.id))
        assert recipient is not None
        with (patch.object(staff, "caller_identity", return_value=recipient.current_session),
              redirect_stdout(io.StringIO())):
            self.assertEqual(the_list.main(["answer", item.id, "--question", question.question_id, "--keeper", MORTY.id,
                                            "--text", "The check passed."]), 0)

    def answered_item(self, title: str) -> list_records.ListItem:
        return self.answer_question_on(self.add(title))

    def ask_question_on(self, item: list_records.ListItem) -> list_records.ListItem:
        with (patch.object(change_page, "send_question", return_value=question_outcome()),
              patch.object(change_page, "send_to_staff", return_value=None)):
            list_page.deliver(list_page.submit(self.root / "reviews", urlencode(self.fields(item, "question", words="Is it ready?"))))
        return list_records.load(MORTY.id, item.id)

    def answer_question_on(self, item: list_records.ListItem) -> list_records.ListItem:
        self.answer_studio_question(self.ask_question_on(item))
        return list_records.load(MORTY.id, item.id)

    def held_action_steps(self, item: list_records.ListItem, action: str, words: str, before: str, show: str) -> list[str]:
        """Sample the row every 25 ms after the action; return each step at which it shows again."""
        selector = json.dumps(f'[data-number="{item.number}"]')
        delivered = threading.Event()

        def send(*_args: object, **_options: object) -> None:
            # Delivery ends after the Undo window, so a row released before the reply shows its old state.
            _ = delivered.wait(4)

        with patch.object(change_page, "send_to_staff", side_effect=send), self.studio_review_server() as origin:
            try:
                self.open_studio_review_fixture(origin, "?show=" + show)
                self.studio_click(f"document.querySelector({selector}).querySelector('.list-toggle')")
                # An opened row reads its details from the server, so the test waits for the loaded form.
                self.studio_wait(f"recordDetails(document.querySelector({selector})).querySelector('[data-feedback-form]')")
                steps = self.studio_evaluate(f"""(async()=>{{
 const row=()=>document.querySelector({selector});
 const form=recordDetails(row()).querySelector('[data-feedback-form]');
 form.elements.words.value={json.dumps(words)};
 form.elements.words.dispatchEvent(new Event('input'));
 const steps=[];
 const sample=()=>{{
  const step=Boolean(row()?.getClientRects().length)+'|'+row()?.dataset.state;
  if(steps.at(-1)!==step) steps.push(step);
 }};
 {before}
 sample();
 form.querySelector({json.dumps(f'[value="{action}"]')}).click();
 const end=performance.now()+3500;
 while(performance.now()<end){{
  sample();
  await new Promise(resolve=>setTimeout(resolve,25));
 }}
 return steps;
}})()""")
            finally:
                delivered.set()
        shown = cast(list[str], steps)
        left = next((index for index, step in enumerate(shown) if step.startswith("false")), len(shown))
        return [step for step in shown[left:] if step.startswith("true")] + ([] if left < len(shown) else ["never left"])

    def open_not_fixed_probe(self, origin: str, item: list_records.ListItem, *, show: str = "all") -> None:
        self.open_studio_review_fixture(origin, f"?show={show}")
        selector = json.dumps(f'[data-number="{item.number}"]')
        _ = self.studio_evaluate(f"""
 window.repairRow=()=>document.querySelector({selector});
 window.repairForm=()=>recordDetails(repairRow()).querySelector('[data-feedback-form]');
 window.repairButton=()=>repairForm().querySelector('[value="not works"]');
 window.repairStatus=()=>repairForm().querySelector('[data-send-status]').textContent;
 repairRow().querySelector('.list-toggle').click();
""")
        # An opened row reads its details from the server, so the test waits for the loaded form.
        self.studio_wait("repairForm()")
        _ = self.studio_evaluate("""
 repairForm().elements.words.value='The last choice is still missing.';
 repairForm().elements.words.dispatchEvent(new Event('input'));
""")

    def check_late_not_fixed_undo(self, *, check_row: bool) -> None:
        item = self.file_repaired_report("Fix the menu")
        _ = write_config_fixture(conf.path("review_links"), "undo_seconds=60\n")
        started, release = threading.Event(), threading.Event()

        def send(*_args: object, **_options: object) -> None:
            started.set()
            self.assertTrue(release.wait(TEST_HANG_GUARD_SECS))

        with (patch.object(change_page, "send_to_staff", side_effect=send),
              self.studio_review_server() as origin):
            try:
                self.open_not_fixed_probe(origin, item)
                _ = self.studio_evaluate(r"""
 const actual=window.fetch;
 window.repairResult=Promise.withResolvers();
 window.fetch=async(path,options)=>{
  if(String(path).endsWith('/undo')){
   await actual(path.replace(/undo$/,'send'),options);
   return Response.json({outcome:'already sent'},{status:409});
  }
  if(String(path).startsWith('/send-hold/')) await repairResult.promise;
  return actual(path,options);
 };
 repairButton().click();
""")
                self.studio_wait("document.querySelector('[data-send-undo] button') && repairRow().dataset.state==='Working' && "
                                 + "!repairRow().hasAttribute('data-send-held')")
                _ = self.studio_evaluate("document.querySelector('[data-send-undo] button').click()")
                self.studio_wait("document.querySelector('[data-send-undo]').textContent.includes('Checking the result')")
                self.assertTrue(started.wait(TEST_HANG_GUARD_SECS))
                if check_row:
                    self.assertIs(self.studio_evaluate("""!repairRow().hasAttribute('data-send-held') &&
                                                          !repairRow().hidden"""), True)
                _ = self.studio_evaluate("repairResult.resolve()")
                self.studio_wait("repairStatus() || document.querySelector('[data-send-undo]')?.textContent.includes('Sent to')")
                if check_row:
                    self.assertEqual(self.studio_evaluate("repairRow().dataset.state"), "Working")
                else:
                    self.assertEqual(self.studio_evaluate("document.querySelector('[data-send-undo]').textContent"),
                                     "Too late to undo. Saved. Delivery is pending.")
                release.set()
                self.studio_wait("repairStatus()===''")
            finally:
                release.set()

    def check_not_fixed_retry_after_reload(self, root: Path, item: list_records.ListItem, words: str,
                                          *, scenario: Literal["temporary failure", "lost hold result", "tell"]) -> None:
        lose_hold_result = scenario == "lost hold result"
        tell_after_failure = scenario == "tell"
        tell_words = "A separate Tell before the retry."
        _ = write_config_fixture(conf.path("review_links"),
                                 f"undo_seconds={int(lose_hold_result)}\nsave.retry_seconds=1\n")
        save_failed, saves_work = threading.Event(), threading.Event()
        posted: list[dict[str, list[str]]] = []
        tells: list[str] = []
        accepted: set[tuple[staff.StaffId, str]] = set()
        save_action = list_page.save_action

        def save(request_root: Path, body: str, status: change_page.DeliveryStatus | None = None, *,
                 review_records: list_page.ImmediateReviewRecords, include_detail: bool, accepted_hold: bool,
                 token_checked: bool, top_priority: list_page.TopPriority) -> tuple[list_page.ListActionSubmission, list_page.SavedActionState | None]:
            fields = parse_qs(body, keep_blank_values=True)
            if fields["action"] == ["not works"]:
                posted.append(fields)
                if scenario == "temporary failure" and len(posted) > 1 and not saves_work.is_set():
                    save_failed.set()
                    raise OSError("The List is temporarily unavailable.")
            return save_action(request_root, body, status, review_records=review_records,
                               include_detail=include_detail, accepted_hold=accepted_hold, token_checked=token_checked,
                               top_priority=top_priority)

        def send(recipient: staff.StaffId, _sender: str, message: str, *,
                 key: str, **_options: bool) -> change_page.DeliveryOutcome:
            if tell_after_failure and message.endswith(tell_words):
                self.assertEqual(recipient, DWIGHT.id)
                tells.append(message)
                return change_page.DeliveryConfirmed()
            self.assertTrue(message.endswith(words))
            if recipient == OWNER.id and len(posted) == 1:
                return change_page.DeliveryUnconfirmed()
            if (recipient, key) in accepted:
                return change_page.DeliveryConfirmed(already_accepted=True)
            accepted.add((recipient, key))
            return change_page.DeliveryConfirmed()

        class Probe(serve.ReviewLinksHandler):
            @override
            def do_POST(self) -> None:
                if self.path == "/wait-for-failed-save":
                    self.json_response(200 if save_failed.wait(TEST_HANG_GUARD_SECS) else 500, {})
                elif self.path == "/let-saves-work":
                    saves_work.set()
                    self.json_response(200, {})
                else:
                    super().do_POST()

        script = r"""
(async()=>{
 const frame=document.createElement('iframe'),failures=[];
 const loseHoldResult=LOSE_HOLD_RESULT,tellAfterFailure=TELL_AFTER_FAILURE,holdReads=[];
 const expectedDraft=tellAfterFailure ? '' : 'A separate edit for later.';
 const check=(ok,message)=>{if(!ok) failures.push(message);};
 // The click below reads each reply of the page. A request of this test is not a reply of the page.
 const testFetch=window.fetch.bind(window);
 const until=async(test,message)=>{
  const end=performance.now()+10000;
  while(!test()){
   if(performance.now()>end) throw new Error(message);
   await new Promise(resolve=>requestAnimationFrame(resolve));
  }
 };
 const load=action=>new Promise(resolve=>{frame.addEventListener('load',resolve,{once:true});action();});
 const win=()=>frame.contentWindow;
 const row=()=>win().document.querySelector('[data-number="ITEM_NUMBER"]');
 const form=()=>win().recordDetails(row())?.querySelector('[data-feedback-form]');
 const open=async()=>{
  if(!win().recordIsOpen(row())) row().querySelector('.list-toggle').click();
  await until(()=>form() && !win().recordDetails(row()).querySelector('[data-old-detail]'),
   'The item did not load its feedback form.');
 };
 const words=()=>form().elements.words;
 const edit=value=>{words().value=value;words().dispatchEvent(new (win().Event)('input'));};
 const click=async({loseResult=false}={})=>{
  const view=win(),target=form(),button=target.querySelector('[value="not works"]');
  // The top window repeats a save that started before the frame loaded again.
  const views=[view,window],actual=views.map(page=>page.fetch);
  let result;
  views.forEach((page,index)=>{page.fetch=async(url,options)=>{
   const response=await actual[index].call(page,url,options);
   if(String(url).endsWith('/confirm')) return response;
   if(String(url).startsWith('/send-hold/') && !options?.method &&
      response.headers.get('X-Send-Hold')!=='pending'){
    holdReads.push(url);
    if(loseResult && response.status===200){
     loseResult=false;
     return Response.json({reason:'The hold result was lost.'},{status:503});
    }
    result={status:response.status,fields:await response.clone().json()};
   }else if(options?.method==='POST' && response.status!==202){
    result={status:response.status,fields:await response.clone().json()};
   }
   return response;
  };});
  try{
   check(!button.disabled && button.getClientRects().length,'Not fixed is available on the card.');
   button.click();
   await until(()=>{
    const current=form()?.querySelector('[value="not works"]');
    return result && !target.dataset.sending && current && (!current.disabled || !current.getClientRects().length);
   },'Not fixed did not finish.');
   return result;
  }finally{views.forEach((page,index)=>{page.fetch=actual[index];});}
 };
 try{
  await load(()=>{frame.src=location.pathname;document.body.append(frame);});
  await open();
  edit(SUBMITTED_WORDS);
  const first=await click({loseResult:loseHoldResult}),receipt=first.fields.not_fixed_receipt;
  if(loseHoldResult) check(holdReads.length===2 && holdReads[0]===holdReads[1],'The page reads the lost result again.');
  check(first.status===200 && !first.fields.delivery_pending && receipt?.state==='accepted',
   'The first held result confirms the save and reports the unconfirmed delivery.');
  check(row().dataset.state==='Working' && words().value===SUBMITTED_WORDS,'Working keeps the submitted words.');
  edit('');
  check(!form().querySelector('[value="not works"]').disabled,'An empty draft still permits retry.');
  if(tellAfterFailure){
   edit(TELL_WORDS);
   form().querySelector('[value="tell"]').click();
   await until(()=>!words().value && !form().dataset.sending,'Tell did not clear the draft.');
  }else edit(expectedDraft);
  const saveFails=!loseHoldResult && !tellAfterFailure;
  if(saveFails){
   form().querySelector('[value="not works"]').click();
   const failed=await fetch('/wait-for-failed-save',{method:'POST'});
   check(failed.ok,'The second send has a temporary failure.');
  }
  await load(()=>win().location.reload());
  await open();
  check(words().value===expectedDraft,'Reload restores only unsent draft words.');
  const beforeRefresh=win().document.querySelector('[data-list]');
  const resuming=click();
  if(saveFails) await testFetch('/let-saves-work',{method:'POST'});
  const resumed=await resuming;
  check(resumed.status===200 && resumed.fields.not_fixed_receipt?.state==='delivered',
   'The original request confirms delivery after reload.');
  check(resumed.fields.not_fixed_receipt.request===receipt?.request,'The delivery receipt names the original request.');
  check(words().value===expectedDraft,'Confirmation keeps the current draft.');
  check(!form().querySelector('[value="not works"]').getClientRects().length,'The confirmed request leaves the card.');
  await until(()=>!beforeRefresh.isConnected,'The List did not refresh after the confirmed retry.');
 }catch(error){failures.push(String(error));}
 return failures;
})()
""".replace("ITEM_NUMBER", str(item.number)).replace("SUBMITTED_WORDS", json.dumps(words))
        script = script.replace("LOSE_HOLD_RESULT", json.dumps(lose_hold_result))
        script = script.replace("TELL_AFTER_FAILURE", json.dumps(tell_after_failure))
        script = script.replace("TELL_WORDS", json.dumps(tell_words))
        with (patch.dict(os.environ, {"REVIEW_LINKS_ROOT": str(root)}),
              patch.object(serve, "tailscale_ip", return_value="127.0.0.1"),
              patch.object(serve, "loaded_module_stamps", return_value={}),
              patch.object(serve, "ReviewLinksHandler", Probe),
              patch.object(list_page, "save_action", side_effect=save),
              patch.object(list_page, "counts_strip", return_value=""),
              patch.object(list_page, "recover_pending"),
              patch.object(change_page, "send_to_staff", side_effect=send),
              started_review_server(("127.0.0.1", 0), root) as server):
            thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True)
            thread.start()
            chrome = self.chrome()
            try:
                chrome.navigate(f"http://127.0.0.1:{server.server_port}{studio_page.PAGE_PATH}")
                reply = chrome.command("Runtime.evaluate", {"expression": script, "awaitPromise": True,
                                       "returnByValue": True}, chrome.session)
                self.assertNotIn("exceptionDetails", reply)
                self.assertEqual(cast(dict[str, object], reply["result"])["value"], [])
            finally:
                chrome.navigate("about:blank")
                server.shutdown()
                thread.join()
        if scenario == "temporary failure":
            # The server repeats the save until it works.
            self.assertGreaterEqual(len(posted), 3)
        else:
            self.assertEqual(len(posted), 2)
        self.assertEqual(posted, [posted[0]] * len(posted))
        self.assertEqual(posted[0]["words"], [words])
        request, = posted[0]["request"]
        feedback = the_list.feedback_requests(list_records.load(MORTY.id, item.id))
        if tell_after_failure:
            self.assertEqual(len(tells), 1)
            self.assertEqual([entry.words for entry in feedback.values() if entry.action == "tell"], [tell_words])
            self.assertEqual(len(feedback), 2)
            self.assertEqual(feedback[request].action, list_records.ReportVerdict.NOT_FIXED)
        else:
            self.assertEqual(list(feedback), [request])
        self.assertEqual((feedback[request].state, feedback[request].words), ("sent", words))
        self.assertCountEqual([recipient for recipient, _ in accepted], (OWNER.id, DWIGHT.id))
        self.assertEqual(len({key for _, key in accepted}), 1)

    def add_item_with_failed_question(self) -> list_records.ListItem:
        root = self.root / "reviews"
        item = self.add("Keep the row with a failed question", number=1)
        delivery = list_page.submit(root, urlencode(self.fields(item, "question", words="Which check failed?")))
        with (patch.object(change_page, "send_question", return_value=question_outcome("refused", "Producer offline")),
              patch.object(change_page, "send_to_staff", return_value=None)):
            list_page.deliver(delivery)
        return list_records.load(MORTY.id, item.id)

    def browser_answer_visibility(self, markup: str, setup: str, probe: str, *,
                                  viewport_height: int | None = None, reload_markup: str = "",
                                  reload_console: bool = False, console_fragment: str = "",
                                  viewport_width: int | None = None) -> None:
        if viewport_width is not None:
            probe = '<img hidden src="/complete">' + probe
        page = markup.replace('<head>', '<head>' + setup, 1).replace('</body>', probe + '</body>').encode()
        reloaded = reload_markup.replace('<head>', '<head>' + setup, 1).replace('</body>', probe + '</body>').encode()
        loaded = threading.Event()
        height = f"{viewport_height}px" if viewport_height is not None else "calc(100vh - 24px)"
        frame_path = "/page"
        frame_url = frame_path
        console_shell = b""
        if reload_console or console_fragment:
            frame_path = studio_page.PAGE_PATH
            listing = console.ConsolePage("studio", "Studio", "clapperboard", "The Studio", console.AvailablePage(frame_path))
            console_shell = console.render((listing,), console.UnavailablePage())
            place = frame_path + (console_fragment or "#show=working")
            frame_url = "/console/?" + urlencode({"page": "studio", "at.studio": place})
            if console_fragment:
                console_shell = console_shell.replace(b"</body>", b'<img hidden src="/complete"></body>')
        host_page = (f'<!doctype html><style>iframe{{border:0;width:100%;height:{height}}}'
                     + 'iframe[hidden]{display:block;visibility:hidden}</style>'
                     + f'<iframe data-src="{html.escape(frame_url)}"></iframe><img hidden src="/complete">'
                     + """<script>
// Set the frame size before the List starts its observers.
const frame=document.querySelector('iframe');
requestAnimationFrame(()=>requestAnimationFrame(()=>{frame.src=frame.dataset.src;}));
</script>""").encode()
        results: list[list[str]] = []
        complete = threading.Event()

        class Probe(serve.ReviewLinksHandler):
            @override
            def send_head(self) -> BinaryIO | None:
                if self.path == '/complete':
                    _ = complete.wait(TEST_HANG_GUARD_SECS)
                    self.json_response(200, {})
                elif self.path == frame_path:
                    self.html_response(200, reloaded if reloaded and loaded.is_set() else page)
                    loaded.set()
                elif console_shell and urlsplit(self.path).path == "/console/":
                    self.html_response(200, console_shell)
                elif self.path == "/":
                    self.html_response(200, host_page)
                else:
                    self.send_error(404)
                return None

            @override
            def do_POST(self) -> None:
                if self.path == "/console/news":
                    self.json_response(200, {"new": []})
                    return
                if self.path != "/results":
                    self.send_error(404)
                    return
                results.append(cast(list[str], json.loads(self.rfile.read(int(self.headers['Content-Length'])))))
                self.json_response(200, {})
                complete.set()

        with (patch.object(serve, "ReviewLinksHandler", Probe),
              patch.object(review_page.ReviewSnapshotCache, "start"),
              patch.object(change_page, "recover_pending"),
              patch.object(list_page, "recover_pending"),
              patch.object(serve, "tailscale_ip", return_value="127.0.0.1"),
              started_review_server(("127.0.0.1", 0), self.root / "reviews") as server):
            thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True)
            thread.start()
            try:
                window_height = max(900, (viewport_height or 0) + 32)
                destination = frame_url if console_fragment or viewport_width is not None else "/"
                browser = self.firefox_view(f"http://127.0.0.1:{server.server_port}{destination}",
                                           None, viewport_width or 1280, window_height, complete)
                self.assertEqual(browser.returncode, 0, browser.stderr)
                self.assertEqual(results, [[]])
            finally:
                complete.set()
                server.shutdown()
                thread.join()

    def browser_action_sequence(self, steps: str, *, reduced_motion: bool = False, add_item: bool = True,
                                window_size: tuple[int, int] | None = None, in_frame: bool = False,
                                markup: str | None = None, open_number: int = 1,
                                closed_rows: str | None = None) -> None:
        if add_item:
            _ = self.add("Test List action retries", number=1)
        if markup is None:
            with patch.object(list_page, "counts_strip", return_value=""):
                markup = self.render_card_fixture(self.root / "reviews").decode()
        markup = re.sub(r'data-refresh-seconds="[^"]+"', 'data-refresh-seconds="0"', markup, count=1)
        markup = re.sub(r'data-park-retry-seconds="[^"]+"', 'data-park-retry-seconds="0"', markup, count=1)
        setup = '<script>' + DELIVERED_SEEN_FETCH_STUB + '''
const requests=[],wordsStatusRequests=[],goWordsReads=[],itemSnapshots=new Map();
let goWordsState=()=>undefined,goItemClosed=()=>false,goItemField=()=>true;
const initialCards=new Map();
let replies=0,results=0;
let finishPost,finishWordsStatus,losePost,lostHold,failPostBody,refreshMarkup,readback,deliveryPending,pageReads=0;
let closedRowsMarkup=''' + json.dumps(closed_rows) + ''' ?? undefined,closedRowReads=0;
let closedReviewsMarkup,closedReviewReads=0;
function studioFixtureMarkup(node){
 node.querySelector('meta[data-studio-detail-complete]')?.remove();
 return node.outerHTML+''' + json.dumps(complete_studio_detail('')) + ''';
}
window.fetch=withDeliveredSeenResponse(async(path,options={})=>{
 if(String(path).endsWith('/confirm')) return Response.json({});
 if(options.method!=='POST'){
  const query=new URL(path,location.href).searchParams;
  if(query.has('closed-rows')){
   closedRowReads++;
   if(closedRowsMarkup===undefined) throw new Error('Fixture closed rows refused');
   return {ok:true,text:async()=>closedRowsMarkup};
  }
  if(query.has('closed-reviews')){
   closedReviewReads++;
   if(closedReviewsMarkup===undefined) throw new Error('Fixture closed reviews refused');
   return {ok:true,text:async()=>closedReviewsMarkup};
  }
  if(query.get('detail')==='1'){
   const key=query.get('item');
   const snapshot=refreshMarkup && new DOMParser().parseFromString(refreshMarkup,'text/html');
   const item=snapshot && rowIn(snapshot,key);
   const body=(item && recordDetails(item).innerHTML) || initialCards.get(key);
   if(!body) throw new Error('Fixture detail refused');
   return {ok:true,text:async()=>'<div data-list-card-detail>'+body+''' + json.dumps(complete_studio_detail('</div>')) + '''};
  }
  if(query.has('words-status')){
   wordsStatusRequests.push(query);
   return new Promise(resolve=>{finishWordsStatus=result=>resolve({ok:true,status:200,json:async()=>result});});
  }
  if(query.has('item-state')){
   const key=query.get('keeper')+'/'+query.get('item-state');
   return {ok:true,json:async()=>readback ? readback(key,query.get('park-request')) : {
    ...itemSnapshots.get(key),park_request_saved:false}};
  }
  if(refreshMarkup===undefined) throw new Error('Fixture refresh refused');
  const headers=new Headers();
  pageReads++;
  if(typeof deliveryPending==='boolean') headers.set('X-Item-Delivery-Pending',String(deliveryPending));
  return {ok:true,headers,text:async()=>refreshMarkup};
 }
 if(path===''' + json.dumps(go_ledger.GO_WORDS_PATH) + '''){
  const asked=options.body.getAll('go-words').map(text=>new URLSearchParams(text));
  goWordsReads.push(asked);
  return {ok:true,status:200,json:async()=>({go_words:asked.map(goWordsState),closed:asked.map(goItemClosed),
   words_field:asked.map(goItemField)})};
 }
 const hold=new Headers(options.headers).get('X-Undo-Request');
 if(lostHold && hold===lostHold && !options.keepalive){
  lostHold=null;
  return Response.json({hold_state:'missing',keep_seconds:2592000},{status:404,headers:{'X-Send-Hold-Outcome':'missing'}});
 }
 requests.push(new URLSearchParams(options.body));
 return new Promise((resolve,reject)=>{
  losePost=()=>{
   lostHold=hold;
   replies++;
   reject(new Error('Fixture lost response'));
   top.addEventListener('console-save-failed',()=>queueMicrotask(()=>dispatchEvent(new Event('online'))),{once:true});
  };
  failPostBody=()=>resolve(new Response('{',{status:200}));
  finishPost=result=>{
   const status=result.status ?? (result.reason ? 400 : 200);
   if(status<500 && status!==202) replies++;
   resolve(Response.json({unread:'true',...result},{status,headers:result.headers}));
  };
 });
});
</script>'''
        probe = '''<script>
(async()=>{
 const failures=[],check=(ok,name)=>{if(!ok) failures.push(name);};
 const row=document.querySelector('[data-number="OPEN_NUMBER"]');
 let form;
 const submit=(action,target=form)=>{
  const count=requests.length;
  target.requestSubmit(target.querySelector('[value="'+action+'"]'));
  if(requests.length!==count+1) throw new Error('The test submission did not start.');
  const request=requests.at(-1);
  return {id:request.get('request'),token:request.get('token')};
 };
 const show=value=>document.querySelector('[data-filter-row="show"] [data-filter-value="'+value+'"]').click();
 // A question closes the item at the press, so a later step opens it again.
 const openItem=async()=>{
  const current=document.querySelector('[data-number="OPEN_NUMBER"]');
  if(!recordIsOpen(current)) current.querySelector('.list-toggle').click();
  await waitForAction(()=>recordDetails(current).querySelector('[data-feedback-form]'));
  return form=recordDetails(current).querySelector('[data-feedback-form]');
 };
 const turn=()=>new Promise(resolve=>setTimeout(resolve,0));
 // The page gets a reply after the outbox reads all its bytes.
 const flush=async()=>{
  await turn();
  const deadline=performance.now()+2000;
  while(results<replies && performance.now()<deadline) await turn();
  if(!replies) return;
  results=replies=0;
  for(let turns=0;turns<5;turns++) await turn();
 };
 if(window.saveOutbox){
  const send=saveOutbox.send;
  const ended=()=>{results++;};
  saveOutbox.send=(...values)=>{const answer=send(...values);answer.then(ended,ended);return answer;};
 }
 // The server cannot answer this request, so the outbox sends it again.
 const repeatPost=async()=>{
  const count=requests.length;
  top.addEventListener('console-save-failed',()=>queueMicrotask(()=>dispatchEvent(new Event('online'))),{once:true});
  finishPost({status:503,reason:'Try again.'});
  await waitForAction(()=>requests.length!==count);
 };
 const waitForAction=async ready=>{
  const deadline=performance.now()+8000;
  while(!ready()){
   if(performance.now()>=deadline) throw new Error('The List action did not finish.');
   await flush();
  }
 };
 const loseParkPost=async()=>{
  const count=requests.length;
  losePost();
  await waitForAction(()=>requests.length!==count);
 };
 const listSnapshot=()=>{
  const page=document.documentElement.cloneNode(true);
  const view=page.querySelector('[data-record-inline-view]');
  if(view) view.replaceWith(...view.querySelector('[data-record-inline-detail]').childNodes);
  return studioFixtureMarkup(page);
 };
 const finishRowMotion=async()=>{
  const motions=document.querySelectorAll('[data-record-motion]');
  for(const motion of motions) for(const animation of motion.getAnimations({subtree:true})) animation.finish();
  await flush();
 };
 for(const item of document.querySelectorAll('[data-list-item]')) itemSnapshots.set(item.dataset.key,{
  item_state:item.dataset.state,parked:item.dataset.parked,unread:item.dataset.unread,
  unread_sort:JSON.parse(item.dataset.sortValues)[7],open_question:item.dataset.openQuestion,
  waiting_for_answer:item.dataset.waitingForAnswer,
 });
 try{
  for(const item of document.querySelectorAll('[data-list-item]')){
   initialCards.set(item.dataset.key,recordDetails(item).innerHTML);
  }
  if(row && !recordIsOpen(row)) recordDetails(row).replaceChildren();
  document.querySelector('OPEN_CONTROL')?.click();
  if(row && recordIsOpen(row)) await new Promise((resolve,reject)=>{
   const timer=setTimeout(()=>{observer.disconnect();reject(new Error('The fixture card did not load: '+recordDetails(row).textContent));},3500);
   const observer=new MutationObserver(ready);
   function ready(){
    if(!recordDetails(row).querySelector('.list-panel')) return;
    observer.disconnect();clearTimeout(timer);resolve();
   }
   observer.observe(row,{childList:true,subtree:true});ready();
  });
  form=recordDetails(row)?.querySelector('[data-feedback-form]');
''' + steps + '''
 }catch(error){failures.push(String(error));}
 const result=parent.document.createElement('p');result.id='probe-results';
 result.textContent=JSON.stringify(failures);parent.document.body.append(result);
})();
</script>'''
        open_control = f'[data-number="{open_number}"] .list-toggle'
        probe = probe.replace('OPEN_CONTROL', open_control).replace('OPEN_NUMBER', str(open_number))
        self.browser_actions(markup, setup, probe, reduced_motion=reduced_motion,
                             window_size=window_size, in_frame=in_frame)

    def browser_actions(self, markup: str, setup: str, probe: str, *,
                        reduced_motion: bool = False,
                        window_size: tuple[int, int] | None = None, in_frame: bool = False) -> None:
        page = self.root / 'actions.html'
        _ = page.write_text(markup.replace('<head>', '<head>' + setup, 1).replace('</body>', probe + '</body>'))
        if in_frame:
            page = self.root / 'actions-console.html'
            _ = page.write_text('<!doctype html><button id="console-nav">Console navigation</button>'
                                + '<iframe title="The List" src="actions.html"></iframe>')
        result = self.chrome().dom(page, "probe-results", reduced_motion=reduced_motion, window_size=window_size)
        self.assertEqual(result.returncode, 0, result.stderr)
        marker = '<p id="probe-results">'
        self.assertIn(marker, result.stdout[-3000:], 'The browser must complete the item action checks.')
        failures = cast(list[str], json.loads(html.unescape(result.stdout.split(marker, 1)[1].split('</p>', 1)[0])))
        self.assertEqual(failures, [])

    def page_action_messages(self, item: list_records.ListItem, action: str, **fields: str
                             ) -> list[tuple[staff.StaffId, str]]:
        with patch.object(change_page, "send_to_staff") as send:
            submission, _ = list_page.save_action(
                self.root / "reviews", urlencode(self.fields(item, action, **fields)),
                top_priority=list_page.TopPriority.SHOWN)
            list_page.deliver(submission)
        return [(cast(staff.StaffId, call.args[0]), cast(str, call.args[2])) for call in send.call_args_list]

    def check_priority_words_in_browser(self, mode: Literal[
            "lost", "new", "early", "write-failure", "sync", "in-transit", "reload",
            "invalid-response", "prepare-failure", "interrupted", "retry-first"]) -> None:
        item = self.add("Keep the original priority request", number=1)
        second = self.add("Set a different priority", number=2)
        root = self.root / "reviews"
        _ = write_config_fixture(conf.path("review_links"), "save.retry_seconds=1\n")
        if mode in ("sync", "prepare-failure", "early", "write-failure", "interrupted"):
            # The first reply must precede the one-second retry.
            _ = self.enterContext(patch.object(send_hold, "RESULT_WAIT_SECONDS", 0.25))
        complete = threading.Event()
        write_started = threading.Event()
        release_write = threading.Event()
        original_finished = threading.Event()
        results: list[list[str]] = []
        probe = r"""<!doctype html><meta charset="utf-8"><iframe style="width:100%;height:95vh"></iframe><script>
const frame=document.querySelector('iframe'),errors=[],mode='PROBE_MODE';
const progress=new EventTarget();
const reportProgress=()=>progress.dispatchEvent(new Event('change'));
// Page requests that have not answered yet. A handled check can still change the card while one runs.
let inFlight=0;
function until(condition,message,handled){
 document.title=message;
 return new Promise((resolve,reject)=>{
  const observer=new MutationObserver(check);
  const watch=()=>observer.observe(frame.contentDocument,{childList:true,subtree:true,attributes:true,characterData:true});
  let deadline;
  const limit=setTimeout(()=>{finish();reject(new Error(message));},20000);
  function finish(){
   clearTimeout(limit);
   observer.disconnect();
   progress.removeEventListener('change',check);
   clearTimeout(deadline);
  }
  function check(){
   try{
    if(handled && !handled()) return;
    if(condition()){finish();resolve();return;}
    // A newer check of the same words can replace the handled one. Under load its requests can take long,
    // so fail only after 5 s with no page request in flight.
    if(!handled) return;
    if(inFlight){clearTimeout(deadline);deadline=null;}
    else if(!deadline) deadline=setTimeout(()=>{finish();reject(new Error(message));},5000);
    watch();
   }catch(error){finish();reject(error);}
  }
  if(!handled) watch();
  progress.addEventListener('change',check);
  check();
 });
}
(async()=>{
 try{
  await new Promise(resolve=>{
   frame.onload=resolve;
   frame.src='STUDIO_PATH#'+new URLSearchParams({show:'all',item:'KEEPER/L1'});
  });
  const win=frame.contentWindow;
  const row=()=>frame.contentDocument.querySelector('[data-number="1"]');
  const card=()=>win.recordDetails?.(row());
  const form=()=>card()?.querySelector('[data-feedback-form]');
  const retry=()=>card()?.querySelector('[data-words-retry] button');
  const retryReady=()=>retry()?.matches(':enabled');
  const notice=()=>form()?.querySelector('[data-send-status]')?.textContent ?? '';
  await until(()=>win.recordIsOpen?.(row()) && form(),'Open the item.');
  const fetch=window.fetch.bind(window);
  const topRequests=[],retries=[],delivered=new Set();
  const checkedRequests=new Set();
  let finishedRetries=0;
  const stored=mode==='sync' || mode==='prepare-failure';
  let missingConfirmation,saveFinished=false,holdPath,holdResult,unconfirmed=false;
  const failures=[];
  if(stored){
   const observer=new MutationObserver(()=>{
    if(notice().includes('has not confirmed the priority')) failures.push(notice());
    if(statusHandled() && !unconfirmed && retryReady()) failures.push('Retry after confirmed delivery.');
   });
   observer.observe(frame.contentDocument,{childList:true,subtree:true,attributes:true,characterData:true});
  }
  let lostStatus=false,topStatus,latePost,releaseStatus,lastTop,topPosts=0,brokenResult=false;
  let firstDeliveryToken,firstDeliveryStatus;
  const beforePost=['in-transit','retry-first'].includes(mode);
  const {dataset}=frame.contentDocument.querySelector('[data-list]');
  const requestTimeout=dataset.requestTimeoutSeconds;
  if(mode==='early' || beforePost) dataset.requestTimeoutSeconds='1';
  const intercept=async(path,options={})=>{
   const url=new URL(path,win.location.href),data=new URLSearchParams(options.body);
   if(url.pathname===missingConfirmation) return Response.json({hold_state:'missing',keep_seconds:2592000},{status:404,headers:{'X-Send-Hold-Outcome':'missing'}});
   if(data.get('action')==='top'){
    if(mode==='retry-first' && data.get('request')===topRequests[0]){
     missingConfirmation='/send-hold/'+new Headers(options.headers).get('X-Undo-Request')+'/confirm';
     return Response.json({hold_state:'missing',keep_seconds:2592000},{status:404,headers:{'X-Send-Hold-Outcome':'missing'}});
    }
    // The browser repeats a lost save with the same request.
    if(data.get('request')!==lastTop){lastTop=data.get('request');topPosts=0;topRequests.push(lastTop);}
    topPosts++;
    // Only the first priority POST uses the short timeout. Its timer runs now.
    dataset.requestTimeoutSeconds=requestTimeout;
    reportProgress();
    if(beforePost && topRequests.length===1 && topPosts===1){
     latePost=()=>fetch(path,{method:'POST',body:options.body,headers:options.headers});
     return new Promise((_,reject)=>options.signal.addEventListener('abort',()=>reject(options.signal.reason),{once:true}));
    }
    if(mode==='invalid-response'){
     const request=topRequests.at(-1);
     if(topRequests.length===1 && topPosts===1) return new Response('{',{status:200,headers:{'Content-Type':'application/json'}});
     if(topRequests.length===1) return Response.json({priority_request:request,words_receipt:true});
     if(topRequests.length===2)
      return Response.json({priority_request:topRequests[0],priority_outcome:'saved',words_receipt:true});
     const saved=await fetch(path,options);
     firstDeliveryToken=(await saved.json()).delivery;
     return Response.json({priority_request:request,priority_outcome:'unknown',words_receipt:true});
    }
    const response=await fetch(path,options);
    if((stored || mode==='interrupted' || mode==='write-failure') && topRequests.length===1 && response.headers.get('X-Send-Hold')==='held')
     holdPath='/send-hold/'+(await response.clone().json()).hold;
    const lost=['lost','reload'].includes(mode) && topRequests.length===1 && topPosts===1;
    if(lost){
     firstDeliveryToken=(await response.json()).delivery;
     throw new Error('The action response was lost.');
    }
    topStatus=response.status;
    reportProgress();
    return response;
   }
   if(url.pathname===holdPath){
    const response=await fetch(path,options);
    if(response.status===200) holdResult=await response.clone().json();
    if(mode==='interrupted' && holdResult && !brokenResult){
     brokenResult=true;
     return new Response('{',{status:200,headers:response.headers});
    }
    reportProgress();
    return response;
   }
   const sentRetry=url.searchParams.has('words-status') &&
    retries.find(attempt=>attempt.delivery && attempt.delivery===url.searchParams.get('delivery'));
   if(sentRetry){
    // Retry answers before its send. The page reads the result here.
    const response=await fetch(path,options);
    sentRetry.status=response.status;
    sentRetry.result=(await response.clone().json()).words_delivery;
    reportProgress();
    return response;
   }
   if(url.searchParams.has('words-status')){
    if(firstDeliveryToken && url.searchParams.get('request')===topRequests.at(-1)){
     url.searchParams.set('delivery',firstDeliveryToken);
     firstDeliveryStatus=url;
    }
    if(mode==='invalid-response'){
     await new Promise(resolve=>{releaseStatus=resolve;reportProgress();});
     return Response.json({priority_outcome:'unknown',priority_request:topRequests.at(-1),
      words_receipt:true,words_delivery:'delivered'});
    }
    if((mode==='lost' || mode==='early' || mode==='reload' || beforePost) && !lostStatus){
     if(url.searchParams.get('request')!==topRequests[0]) throw new Error('Status changed the request.');
     if(mode==='retry-first'){
      const response=await fetch(path,options);
      if((await response.json()).priority_outcome!=='unknown') throw new Error('Early status settled the request.');
     }
     lostStatus=true;
     reportProgress();
     throw new Error('The first status response was lost.');
    }
    if(stored || ['write-failure','new','interrupted','retry-first'].includes(mode)){
     const response=await fetch(path,options);
     const result=await response.clone().json();
     if(stored && (result.priority_request!==topRequests[0] || result.priority_outcome!=='saved' ||
        !result.words_receipt)) failures.push('Missing save receipt.');
     if(stored) unconfirmed=result.words_delivery==='unconfirmed';
     if(result.words_delivery==='delivered') delivered.add(url.searchParams.get('request'));
     reportProgress();
     return response;
    }
   }
   if(data?.get?.('action')==='retry-words'){
    const response=await fetch(path,options);
    const result=await response.clone().json();
    retries.push({request:data.get('request'),status:response.status,delivery:result.delivery,
     result:result.words_receipt ? result.words_delivery : result.priority_outcome});
    reportProgress();
    return response;
   }
   return fetch(path,options);
  };
  const tracked=async(path,options)=>{
   inFlight++;
   reportProgress();
   try{return await intercept(path,options);}
   finally{inFlight--;reportProgress();}
  };
  function watchWords(){
   win.fetch=tracked;
   win.addEventListener('fixture-words-handled',event=>{
    if(event.detail.retry) finishedRetries++;
    else checkedRequests.add(event.detail.request);
    reportProgress();
   });
  }
  const statusHandled=()=>checkedRequests.has(topRequests.at(-1));
  async function waitForFirstDelivery(){
   if(!firstDeliveryStatus) throw new Error('The saved request did not provide a delivery token.');
   const receipt=await fetch(firstDeliveryStatus);
   const first=await receipt.json();
   if(!receipt.ok || first.priority_request!==topRequests.at(-1) || first.priority_outcome!=='saved' ||
      first.words_receipt!==true || first.words_delivery!=='failed' || !first.send_failure)
    throw new Error('The initial delivery did not leave saved words to retry. Status: '+first.words_delivery);
  }
  function pressRetry(){
   const next=finishedRetries+1;
   retry().click();
   return ()=>finishedRetries>=next;
  }
  watchWords();
  if(stored) win.addEventListener('fixture-save-finished',()=>{
   saveFinished=true;
   reportProgress();
  });
  function pressTop(){
   const field=form().querySelector('textarea[name=words]');
   field.value='Check this item first.';
   field.dispatchEvent(new win.Event('input',{bubbles:true}));
   const top=form().querySelector('[value="top"]');
   if(!top || top.disabled) throw new Error('Make top priority is unavailable.');
   top.click();
  }
  if(mode!=='invalid-response') pressTop();
  if(mode==='invalid-response'){
   for(const response of ['invalid JSON and a missing outcome','a different request ID','an unknown outcome']){
    releaseStatus=undefined;
    pressTop();
    await until(()=>releaseStatus,
     'The browser reported a save after '+response+'.');
    releaseStatus();
    await until(()=>retryReady() && notice()==='The server has not confirmed the priority save.',
     'An unknown outcome must keep Retry words.',statusHandled);
    const final=response==='an unknown outcome' ? 'delivered' : 'not_saved';
    if(final==='delivered') await waitForFirstDelivery();
    const retryHandled=pressRetry();
    await until(()=>retries.at(-1)?.request===topRequests.at(-1) && retries.at(-1)?.result===final && form() && !retry(),
     'Retry did not reach the final result.',retryHandled);
   }
  }else if(mode==='interrupted' || mode==='write-failure'){
   await until(()=>(brokenResult || mode!=='interrupted') && delivered.has(topRequests[0]) && form() && !retry(),
    'The page did not confirm the interrupted priority save.');
   if(topStatus!==202 || holdResult?.priority_outcome!=='saved' || topRequests.length!==1 || retries.length)
    throw new Error('The stored save did not finish the interrupted request.');
  }else if(mode==='retry-first'){
   await until(()=>lostStatus && retryReady(),'The item offers Retry words.',statusHandled);
   const retryHandled=pressRetry();
   await until(()=>retries.at(-1)?.result==='not_saved' && !retry() && notice()==='The priority request did not apply.',
    'Retry did not settle the unsaved priority request.',retryHandled);
   const delayed=await latePost();
   if(delayed.status!==409 || (await delayed.json()).priority_outcome!=='not_saved')
    throw new Error('The delayed POST did not respect the refusal.');
   pressTop();
   await until(()=>topRequests.length===2 && topStatus===200 && delivered.has(topRequests[1]) &&
    !form()?.querySelector('[value="top"]') && !retry(),
    'The new priority save finished.');
   if(topRequests[0]===topRequests[1]) throw new Error('The new press reused the failed request.');
  }else if(stored){
   await until(()=>saveFinished,'The stored priority save did not finish.');
   if(topStatus!==202 || !holdPath || holdResult?.priority_request!==topRequests[0] ||
      holdResult.priority_outcome!=='saved' || !holdResult.words_receipt)
    throw new Error('The page did not follow the stored save to its receipt.');
   if(mode==='sync'){
    await until(()=>unconfirmed && retryReady(),'The saved words without delivery need Retry.',statusHandled);
    const retryHandled=pressRetry();
    await until(()=>retries.length===1 && retries[0].request===topRequests[0] &&
     retries[0].result==='delivered' && form() && !retry(),'Retry did not deliver the saved words.',retryHandled);
   }else{
    await until(()=>delivered.has(topRequests[0]) && form() && !retry(),
     'The page did not confirm delivery of the stored words.',statusHandled);
    if(retries.length) throw new Error('The page retried confirmed words.');
   }
   if(topRequests.length!==1 || failures.length)
    throw new Error('The stored save repeated or showed a failure. '+failures.join(', '));
  }else if(mode==='new'){
   await until(retryReady,'The item offers Retry words.',statusHandled);
   const changed=await fetch('/set-second-priority',{method:'POST'});
   if(!changed.ok) throw new Error('The other item did not become top priority.');
   frame.contentDocument.dispatchEvent(new win.Event('review-item-created'));
   await until(()=>form()?.querySelector('[value="top"]') && !form().querySelector('[value="top"]').disabled,
    'The item can become top priority again.');
   pressTop();
   await until(()=>topRequests.length===2 || retries.length,'The next press reached the server.');
   if(topRequests.length!==2 || topRequests[0]===topRequests[1] || retries.length)
    throw new Error('Make top priority must submit a new action.');
   await until(()=>delivered.has(topRequests[1]) && !form()?.querySelector('[value="top"]'),'The second action finished.');
  }else{
   if(mode==='early'){
    await until(()=>topPosts>=2,'The browser did not repeat the save.');
    const released=await fetch('/release-priority',{method:'POST'});
    if(!released.ok) throw new Error('The original write did not finish.');
   }
   await until(()=>retryReady() && lostStatus,'The item offers Retry words after a save error.',statusHandled);
   // The probe reads the receipt after both page responses are lost.
   if(mode==='lost' || mode==='reload') await waitForFirstDelivery();
   if(mode==='reload'){
    await new Promise(resolve=>{frame.onload=resolve;win.location.reload();});
    await until(()=>win.recordIsOpen?.(row()) && retryReady(),'The browser did not restore the priority request.');
    watchWords();
   }
   // The first POST arrives after the repeated POST. It must not write or send again.
   if(mode==='in-transit') await latePost();
   if(mode==='reload'){
    const draft=form().querySelector('textarea[name=words]');
    draft.value='A newer draft.';
    draft.dispatchEvent(new win.Event('input',{bubbles:true}));
    const changed=await fetch('/set-second-priority',{method:'POST'});
    if(!changed.ok) throw new Error('The other item did not become top priority.');
   }
   const retryHandled=pressRetry();
   await until(()=>retries.at(-1)?.result==='delivered' && form() && !retry(),'The saved words were sent.',retryHandled);
   if(topRequests.length!==1 || retries.some(attempt=>attempt.request!==topRequests[0]))
    throw new Error('Retry words changed the request.');
   if(mode==='reload' && form().querySelector('textarea[name=words]').value!=='A newer draft.')
    throw new Error('Retry words changed the newer draft.');
  }
 }catch(error){errors.push(String(error));}
 await fetch('/results',{method:'POST',body:JSON.stringify(errors)});
})();
</script>""".replace("STUDIO_PATH", studio_page.PAGE_PATH).replace("KEEPER", MORTY.id).replace("PROBE_MODE", mode).encode()

        # Report when the page finishes applying the result to the card.
        script = list_page.SCRIPT.replace("\nasync function checkActionWords(", r"""
async function checkActionWords(item,submission,data,options){
 try{return await applyActionWords(item,submission,data,options);}
 finally{
  dispatchEvent(new CustomEvent('fixture-words-handled',{
   detail:{request:data.get('request'),retry:options?.retry}
  }));
 }
}
async function applyActionWords(""", 1)
        self.assertNotEqual(script, list_page.SCRIPT)
        if mode in ("sync", "prepare-failure"):
            submit = "void submit(event.submitter);"
            self.assertIn(submit, script)
            script = script.replace(
                submit, "void submit(event.submitter).finally(()=>dispatchEvent(new Event('fixture-save-finished')));", 1)

        settle = staff.settle_priority_request
        writes: list[int] = []
        first_failed = False
        prepare_failed = False
        write_list = cast(Callable[..., None], getattr(the_list, "_save"))
        sync_errors = 0
        sync = atomic_file.sync_folder
        list_folder = list_records.folder(MORTY.id)

        def save_list(store: object, current: list_records.ListItem, **options: object) -> None:
            nonlocal prepare_failed
            if mode in ("prepare-failure", "interrupted") and not prepare_failed and the_list.feedback_requests(current):
                prepare_failed = True
                if mode == "prepare-failure":
                    raise OSError("The List write did not start.")
                write_list(store, current, **options)
                raise OSError("The connection failed after the words were saved.")
            write_list(store, current, **options)

        def sync_words(folder: Path) -> None:
            nonlocal sync_errors
            if mode == "sync" and folder == list_folder and sync_errors < 2:
                current = list_records.load(MORTY.id, item.id)
                if any(notice.action == "action-words" and notice.can_deliver()
                       for notice in the_list.feedback_requests(current).values()):
                    sync_errors += 1
                    raise OSError("The List folder did not sync.")
            sync(folder)

        def save_priority(key: staff.PriorityRequestKey, command: staff.ApplyPriorityRequest | staff.RefuseUnappliedPriority
                          ) -> staff.PriorityRequestOutcome:
            nonlocal first_failed
            if not isinstance(command, staff.ApplyPriorityRequest):
                return settle(key, command)
            writes.append(command.item.number)
            if mode == "write-failure" and not first_failed:
                first_failed = True
                raise OSError("The priority write did not start.")
            if mode == "early":
                write_started.set()
                if not release_write.wait(TEST_HANG_GUARD_SECS):
                    raise OSError("The probe did not release the write.")
            try:
                return settle(key, command)
            finally:
                original_finished.set()

        class Probe(serve.ReviewLinksHandler):
            @override
            def send_head(self) -> BinaryIO | None:
                if self.path == "/proof":
                    self.html_response(200, probe)
                    return None
                return super().send_head()

            @override
            def do_POST(self) -> None:
                if self.path == "/results":
                    results.append(cast(list[str], json.loads(self.rfile.read(int(self.headers["Content-Length"])))))
                    self.json_response(200, {})
                    complete.set()
                elif self.path == "/set-second-priority" and mode in ("new", "reload"):
                    _ = the_list.make_top_priority(MORTY.id, second.id)
                    writes.append(second.number)
                    self.json_response(200, {})
                elif self.path == "/release-priority" and mode == "early":
                    release_write.set()
                    saved = write_started.is_set() and original_finished.wait(TEST_HANG_GUARD_SECS)
                    self.json_response(200 if saved else 500, {})
                else:
                    super().do_POST()

        with (patch.object(serve, "ReviewLinksHandler", Probe),
              patch.object(review_page.ReviewSnapshotCache, "start"),
              patch.object(serve, "tailscale_ip", return_value="127.0.0.1"),
              patch.object(list_page, "SCRIPT", script),
              patch.object(list_page, "counts_strip", return_value=""),
              patch.object(the_list, "_save", side_effect=save_list),
              patch.object(atomic_file, "sync_folder", side_effect=sync_words),
              patch.object(the_list, "sync_folder", side_effect=sync_words),
              patch.object(change_page, "send_to_staff",
                           side_effect=[None] if mode in ("early", "write-failure", "sync", "prepare-failure", "interrupted", "retry-first")
                           else [OSError("offline"), None]) as send,
              patch.object(change_page, "alert_delivery_failures", return_value=False),
              patch.object(staff, "settle_priority_request", side_effect=save_priority),
              started_review_server(("127.0.0.1", 0), root) as server):
            thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True)
            thread.start()
            try:
                browser = self.firefox()
                with browser.page(f"http://127.0.0.1:{server.server_port}/proof", 1440, 900):
                    if not complete.wait(45):
                        self.fail(browser.probe_failure("Firefox did not report the result."))
                self.assertEqual(results, [[]])
            finally:
                release_write.set()
                complete.set()
                server.shutdown()
                thread.join()
        expected = [item.number]
        if mode == "new":
            expected += [second.number, item.number]
        elif mode == "reload":
            expected.append(second.number)
        elif mode == "write-failure":
            expected.append(item.number)
        self.assertEqual(writes, expected)
        self.assertEqual(send.call_count, 1 if mode in ("early", "write-failure", "sync", "prepare-failure", "interrupted", "retry-first") else 2)
        if mode == "prepare-failure":
            self.assertTrue(prepare_failed)
            saved, = the_list.feedback_requests(list_records.load(MORTY.id, item.id)).values()
            self.assertEqual(saved.form_words, "Check this item first.")
            self.assertEqual(saved.state, "sent")
        if mode == "sync":
            self.assertEqual(sync_errors, 2)
        if mode in ("sync", "prepare-failure", "early"):
            saved, = the_list.feedback_requests(list_records.load(MORTY.id, item.id)).values()
            assert isinstance(saved.priority, list_records.PriorityWordsRequest)
            self.assertTrue(send.call_args.kwargs["key"] == saved.priority.delivery_key.value)
            self.assertTrue(saved.form_words in send.call_args.args[2])
        if mode == "lost":
            self.assertTrue(send.call_args_list[0] == send.call_args_list[1])
        producer = staff.snapshot().by_id(MORTY.id)
        assert producer is not None
        assert isinstance(producer.top_item, staff.TopItem)
        self.assertEqual(producer.top_item.number, second.number if mode == "reload" else item.number)

    def browser(self, markup: str) -> None:
        setup = '<script>' + DELIVERED_SEEN_FETCH_STUB + r'''
const nativeFetch=fetch, nativeTimeout=setTimeout, errors=[], reads=[],posts=[];
let original=MARKUP,holdPost=false,finishPost,failRefresh=false,realFeedback=false,lostReplies=0;
window.setInterval=()=>0;window.clearInterval=()=>{};
window.fetch=withDeliveredSeenResponse(async(path,options={})=>{
 if(path==='/console/for-you.html') return new Promise(()=>{});
 if(options.method==='POST'){
  const fields=new URLSearchParams(options.body);posts.push(fields);
  if(realFeedback){
   const result=await nativeFetch('/feedback',options);
   if(lostReplies>0){lostReplies--;throw new Error('fixture lost response');}
   return result;
  }
  if(fields.get('action')==='read'){
   const page=new DOMParser().parseFromString(original,'text/html');
   const row=[...page.querySelectorAll('[data-list-item]')].find(row=>row.dataset.number==='106');
   row.dataset.unread='false';recordDetails(row).querySelector('[value="read"]')?.remove();
   original=page.documentElement.outerHTML;
  }
  const result=Response.json({state:'sent',unread:'false',
   ...(fields.get('action')==='remove' ? {item_state:'Closed'} : {})});
  if(holdPost) return await new Promise(resolve=>finishPost=(reply=result)=>resolve(reply));
  return result;
 }
 reads.push(1);if(failRefresh) throw new Error('fixture refresh failed');
 if(realFeedback) return await nativeFetch('/fresh');
 return {ok:true,status:200,text:async()=>original};
});
addEventListener('error',event=>errors.push(event.message));
addEventListener('unhandledrejection',event=>errors.push(String(event.reason)));
</script>'''
        probe = r'''<script>
(async()=>{
const failed=[],check=(ok,text)=>{if(!ok) failed.push(text);};
const flush=()=>new Promise(resolve=>nativeTimeout(resolve,50));
const submitted=(form,button)=>new Promise((resolve,reject)=>{
 if(form.dataset.sending){reject(new Error('The test submission did not start.'));return;}
 const observer=new MutationObserver(()=>{
  if(!form.dataset.sending){observer.disconnect();resolve();}
 });
 observer.observe(form,{attributes:true,attributeFilter:['data-sending']});
 form.requestSubmit(button);
 if(!form.dataset.sending){observer.disconnect();reject(new Error('The test submission did not start.'));}
});
const until=async (ready,label)=>{
 const deadline=performance.now()+8000;
 while(!ready()){
  if(performance.now()>deadline) throw new Error('Timed out: '+label);
  await flush();
 }
};
const rows=()=>[...document.querySelectorAll('[data-list-item]')];
const visible=()=>rows().filter(row=>!row.hidden);
const shownNumbers=()=>visible().map(row=>row.dataset.number).join(',');
const refreshOrder=async label=>{
 const first=visible()[0],order=shownNumbers();
 dispatchEvent(new MessageEvent('message',{source:parent,origin:location.origin,data:'console-shown'}));
 await until(()=>!first.isConnected,'the table refresh');
 check(shownNumbers()===order,label);
};
const filterRow=name=>document.querySelector('[data-filter-row="'+name+'"]');
const staffChip=(name,value)=>filterRow(name).querySelector('[data-filter-value="'+
 (name==='show' || value==='all' ? value : 'staff:'+value)+'"]');
const chip=value=>staffChip('show',value);
const show=value=>chip(value).click();
const pressed=name=>filterRow(name).querySelector('[aria-pressed="true"]');
const selectedFilter=name=>pressed(name).dataset.filterValue;
const selectedShow=()=>selectedFilter('show');
const select=(name,value)=>staffChip(name,value).click();
const count=value=>Number(chip(value).querySelector('b').textContent);
const staffCount=(name,value)=>Number(staffChip(name,value).dataset.filterCount);
const searchField=()=>document.getElementById('list-search');
const clearFilter=()=>document.querySelector('[data-clear-filter-words]');
const border=()=>getComputedStyle(searchField()).borderTopColor;
const query=()=>new URLSearchParams(location.hash.slice(1)).get('q');
const search=value=>new Promise(done=>{
 const field=searchField();
 field.addEventListener('filterchange',done,{once:true});field.value=value;field.dispatchEvent(new Event('input'));
});
try{
 await flush();
 const reloadKey='list-filter-clear-reload',saved=sessionStorage.getItem(reloadKey);
 if(saved===null){
  const emptyBorder=border();
  check(searchField().autocomplete==='off' && !clearFilter().getClientRects().length,
   'The empty filter hides Clear filter and disables autocomplete.');
  check(getComputedStyle(searchField()).paddingInlineEnd==='10px','The empty filter leaves room for its placeholder.');
  await search('console');
  searchField().blur();
  check(getComputedStyle(searchField()).paddingInlineEnd==='44px','The active filter leaves room for Clear filter.');
  check(border()!==emptyBorder && border()===getComputedStyle(chip('all')).backgroundColor &&
   clearFilter().getClientRects().length===1 && !clearFilter().matches(':hover,:focus') &&
   document.activeElement!==searchField(),'The field with words uses the chip accent and shows Clear filter without focus or hover.');
  select('owner',OWNER);
  check(shownNumbers()==='106' && query()==='console','The Owner chip keeps the words.');
  select('producer',MORTY);
  check(shownNumbers()==='106' && query()==='console','The Producer chip keeps the words.');
  show('working');
  check(shownNumbers()==='106' && query()==='console','The Show chip keeps the words.');
  select('owner','all');select('producer','all');show('all');
  sessionStorage.setItem(reloadKey,JSON.stringify({emptyBorder,failures:[...failed,...errors]}));
  location.reload();
  return;
 }
 sessionStorage.removeItem(reloadKey);
 const {emptyBorder,failures}=JSON.parse(saved);
 failed.push(...failures);
 check(searchField().value==='console' && query()==='console' && visible().length===2 &&
  border()!==emptyBorder && clearFilter().getClientRects().length===1,'Reload restores the filter from the address.');
 searchField().value='auto';
 dispatchEvent(new Event('pageshow'));await flush();
 check(searchField().value==='console' && query()==='console','Silent browser restoration cannot change the address filter.');
 clearFilter().click();
 check(!searchField().value && !query() && visible().length===5 && document.activeElement===searchField() &&
  border()===emptyBorder && !clearFilter().getClientRects().length,'Clear filter removes the words and returns all five rows.');
 await search('console');
 searchField().dispatchEvent(new KeyboardEvent('keydown',{key:'Escape',cancelable:true,bubbles:true}));
 check(!searchField().value && !query() && visible().length===5 && border()===emptyBorder &&
  !clearFilter().getClientRects().length,'Escape removes the words and returns all five rows.');
 const countLine=document.querySelector('[data-list-count]'),filterBox=searchField().closest('.record-filter-words');
 const bounds=element=>element.getBoundingClientRect();
 const near=(a,b)=>Math.abs(a-b)<1;
 const shown=bounds(countLine);
 check(countLine.closest('.page-top') && shown.top>=bounds(filterBox).bottom &&
       near(shown.right,bounds(filterBox).right) && getComputedStyle(countLine).textAlign==='right',
       'The count is right aligned under the filter box in the frozen top.');
 check(!document.querySelector('[data-list-expansion], [aria-label="Expand all"], [aria-label="Collapse all"]'),
       'The List has no bulk expansion controls.');
 check(countLine.textContent.startsWith('5 of 5 items shown') && countLine.getAttribute('role')==='status',
       'The count in the row reports the visible items.');
 check(shown.left>=0 && shown.right<=innerWidth,'The count stays inside the viewport.');
 if(innerWidth>=960){
  check(bounds(document.querySelector('main')).width===Math.min(1124,document.documentElement.clientWidth),
        'The desktop uses the available width up to the shared limit.');
 }
 check(shownNumbers()==='58,105,106,63,41','Parked rows come last in the initial default order.');
 await refreshOrder('Parked rows stay last in the default order after a refresh.');
 check(visible().at(-1).querySelector('[data-parked-note]')?.textContent==='Parked until Nov 18 13:00 EST',
       'The parked row shows its park end time.');
 check(['owner','producer','show'].every(name=>staffCount(name,'all')===5),
       'All three All chips count the parked row with no filters.');
 document.querySelector('[data-sort="0"]').click();
 check(visible().map(row=>row.dataset.number).join(',')==='41,58,63,105,106','The number sort includes the parked row.');
 document.querySelector('[data-sort="0"]').click();
 check(visible().map(row=>row.dataset.number).join(',')==='106,105,63,58,41','A second click reverses the sort.');
 for(let column=1;column<7;column++){
  document.querySelector('[data-sort="'+column+'"]').click();
  check(document.querySelector('[data-sort="'+column+'"]').parentElement.getAttribute('aria-sort')==='ascending','sort column '+column);
  if(column===1) await refreshOrder('Rows with equal Owner values keep their order after a refresh.');
 }
 show('needs-me');check(visible().map(row=>row.dataset.number).join()==='58','Needs me shows the Needs me row.');
 show('delivered');check(visible().map(row=>row.dataset.number).join()==='63','Delivered shows the Delivered row.');
 show('parked');check(visible().length===1 && visible()[0].dataset.number==='41','Parked');
 check(chip('closed') && count('closed')===0,'Closed has its own chip and no closed row here.');
 show('all');check(visible().length===5 && count('all')===5,'All shows and counts every row.');
 show('working');
 const showRow=chip('working').closest('[data-filter-row]');
 const showValues=filterControl.buttons(showRow).map(button=>button.dataset.filterValue);
 filterControl.setVisible(showRow,showValues.filter(value=>value!=='working'));
 dispatchEvent(new PopStateEvent('popstate'));
 check(selectedShow()==='all' && visible().length===5,'Hiding Working selects All and shows five items.');
 check(new URLSearchParams(location.hash.slice(1)).get('show')==='all','the address records the fallback to All');
 filterControl.setVisible(showRow,showValues);
 const theme=document.documentElement.dataset.theme;
 const pixel=document.createElement('canvas').getContext('2d',{willReadFrequently:true});
 const luminance=color=>{
  pixel.fillStyle=color;pixel.fillRect(0,0,1,1);
  const [r,g,b]=[...pixel.getImageData(0,0,1,1).data].slice(0,3).map(byte=>{
   const value=byte/255;
   return value<=.04045 ? value/12.92 : ((value+.055)/1.055)**2.4;
  });
  return .2126*r+.7152*g+.0722*b;
 };
 show('working');select('owner',OWNER);select('producer',MORTY);
 const tab=pressed('producer');
 check(pressed('owner').textContent==='sdlc 1' && tab.querySelector('.studio-name').textContent==='morty'
  && tab.querySelector('b').textContent==='1','The selected staff controls show the names and counts.');
 for(const themeName of ['light','dark']){
  document.documentElement.dataset.theme=themeName;
  for(const view of ['working','blocked']){
   show(view);
   const producer=pressed('producer'),initial=producer.querySelector('.studio-initial');
   const scrim=getComputedStyle(producer,'::after').backgroundImage;
   check(getComputedStyle(producer).opacity==='1' && scrim.startsWith('linear-gradient(')
    && [...producer.querySelectorAll('.studio-name,b')].every(label=>getComputedStyle(label).color==='rgb(255, 255, 255)'),
    'The selected picture tab keeps its label and count over the scrim.');
   for(const control of [chip(view),pressed('owner'),initial]){
    const background=luminance(getComputedStyle(control).backgroundColor);
    for(const element of [control,...control.querySelectorAll('b')]){
     const ink=luminance(getComputedStyle(element).color);
     const contrast=(Math.max(ink,background)+.05)/(Math.min(ink,background)+.05);
     check(getComputedStyle(control).opacity==='1' && contrast>=4.5,
      themeName+' contrast for '+control.textContent+': '+contrast);
    }
   }
  }
 }
 if(theme===undefined) delete document.documentElement.dataset.theme;
 else document.documentElement.dataset.theme=theme;
 select('producer','all');select('owner','all');show('all');
 select('owner',OWNER);
 check(visible().length===4 && staffCount('owner',OWNER)===visible().length &&
       visible().some(row=>row.dataset.number==='41'),'The Owner count includes the parked row in All.');
 check(selectedFilter('owner')==='staff:'+OWNER && new URLSearchParams(location.hash.slice(1)).get('owner')===OWNER,
  'The address keeps the selected owner.');
 select('owner','all');
 select('producer',DWIGHT);
 check(visible().map(row=>row.dataset.number).join(',')==='105,41' &&
       staffCount('producer',DWIGHT)===visible().length,'The Producer count includes the parked row in All.');
 check(staffCount('owner','all')===2 && staffCount('owner',OWNER)===1 && staffCount('owner',OTHER)===1 &&
       count('all')===2 && count('parked')===1,'The Producer filter sets the Owner and Show counts.');
 check(new URLSearchParams(location.hash.slice(1)).get('producer')===DWIGHT,'the address keeps the producer');
 select('owner',OWNER);await search('Parked');
 check(visible().map(row=>row.dataset.number).join()==='41' && count('all')===1 &&
       staffCount('owner',OWNER)===1 && staffCount('producer',DWIGHT)===1,
       'All combines Owner, Producer, and search for the parked row.');
 show('parked');check(visible().map(row=>row.dataset.number).join()==='41' && count('parked')===1,
       'Parked combines Owner, Producer, and search.');
 await search('');select('owner','all');show('all');
 select('producer','all');
 check(visible().length===5 && !new URLSearchParams(location.hash.slice(1)).has('producer'),'All producers');
 check(['show','owner','producer'].every(name=>filterRow(name).querySelector('button').dataset.filterValue==='all'),
  'Each filter row starts with All.');
 show('working');
 check(visible().length===2 && count('working')===2 && count('blocked')===0,
  'Working shows both matching records. Blocked counts zero.');
 check(staffCount('owner',OWNER)===1 && staffCount('producer',DWIGHT)===1,
  'The staff chips count the records in Working.');
 const zero=chip('blocked'),zeroPosition=zero.getBoundingClientRect();
 check(!zero.hidden && !zero.disabled && Number(getComputedStyle(zero).opacity)<1 && zeroPosition.width>0,
  'a zero chip stays in the row, dimmed and enabled');
 show('blocked');
 check(visible().length===0 && count('working')===2,'Selecting a zero chip keeps the other status counts.');
 const ownerPicker=document.querySelector('#list-owner-type');
 ownerPicker.focus();
 const ownerMenu=document.getElementById(ownerPicker.getAttribute('aria-controls'));
 const zeroOwner=ownerMenu.querySelector('[data-value-option="staff:'+OWNER+'"]');
 check(ownerMenu.matches(':popover-open') && zeroOwner?.querySelector('b').textContent==='0' &&
  zeroOwner.getBoundingClientRect().width>0,'The Owner menu shows the suggestion with a count of zero.');
 const zeroProducer=staffChip('producer',DWIGHT);
 check(zeroProducer.dataset.filterCount==='0' && !zeroProducer.hidden && !zeroProducer.disabled &&
  Number(getComputedStyle(zeroProducer).opacity)<1 && zeroProducer.getBoundingClientRect().width>0,
  'The Producer chip with a count of zero stays visible, enabled and dimmed.');
 ownerPicker.blur();

 show('working');select('owner',OWNER);select('producer',DWIGHT);
 check(visible().length===0 && staffCount('owner','all')===1 && staffCount('producer','all')===1 && count('all')===1,
  'Each count ignores only its own filter.');
 select('producer','all');await search('console');
 check(visible().map(row=>row.dataset.number).join(',')==='106' && count('working')===1 &&
  staffCount('producer',DWIGHT)===0 && staffCount('owner','all')===2,'The search and chip rows combine.');
 check(zero.getBoundingClientRect().left===zeroPosition.left,'a zero chip retains its place');
 await search('');show('all');select('owner','all');
 await search('#106');
 check(visible().length===1 && visible()[0].dataset.number==='106','number search');
 await search('console');check(visible().length===2,'title search');
 check(new URLSearchParams(location.hash.slice(1)).get('q')==='console','the address keeps the query');
 for(const title of ['Straße','STRAẞE']){
  await search(title);
  check(visible().length===1 && visible()[0].dataset.number==='106','Unicode title search: '+title);
 }
 await search('console');
 const selected=visible().find(row=>row.dataset.number==='106');selected.querySelector('.list-toggle').click();
 check(recordIsOpen(selected),'a row opens');
 const words=recordDetails(selected).querySelector('[data-feedback-form] textarea'),tell=recordDetails(selected).querySelector('[value="tell"]');
 check(tell.textContent==='Tell morty','the button names its recipient');
 check(words.placeholder==='Your words for morty about this item' && words.getAttribute('aria-label')===words.placeholder,'the words box has its accessible name');
 check(!selected.querySelector('label[for="'+words.id+'"]'),'the words box has no repeated visible label');
 check(!tell.closest('.list-actions') && tell.parentElement.querySelector('[data-send-status]'),'the status stays beside the separate primary button');
 const wordsRect=words.getBoundingClientRect(),tellRect=tell.getBoundingClientRect();
 const composerRect=words.closest('.list-composer').getBoundingClientRect();
 check(tellRect.top>=wordsRect.bottom && tellRect.bottom<=composerRect.bottom && tellRect.right<=composerRect.right
       && composerRect.right-tellRect.right<=16,'the button sits in the bar of the words box at its right edge');
 check(tell.disabled,'empty words disable Tell morty');
 words.value=' \t\n ';words.dispatchEvent(new Event('input'));
 check(tell.disabled,'spaces disable Tell morty');
 const emptyPosts=posts.length;tell.click();check(posts.length===emptyPosts,'empty words cannot send');
 words.value='x';words.dispatchEvent(new Event('input'));check(!tell.disabled,'typed text enables Tell morty immediately');
 words.value='';words.dispatchEvent(new Event('input'));check(tell.disabled,'cleared words disable Tell morty immediately');
 words.value='Keep my draft';words.dispatchEvent(new Event('input'));
 words.focus();words.setSelectionRange(1,3);
 const before=rows();
 document.body.style.minHeight='2400px';scrollTo(0,100);
 dispatchEvent(new MessageEvent('message',{source:parent,origin:location.origin,data:'console-shown'}));await flush();await flush();
 const refreshed=rows().find(row=>row.dataset.number==='106');
 check(reads.length===3,'Each shared status event requests a fresh page.');
 check(document.querySelector('#list-search').value==='console','refresh keeps the query');
 check(document.activeElement===recordDetails(refreshed).querySelector('[data-feedback-form] textarea'),'refresh keeps focus');
 check(document.activeElement.selectionStart===1 && document.activeElement.selectionEnd===3,'refresh keeps the selection');
 check(recordIsOpen(refreshed),'Refresh keeps the open row.');
 check(recordDetails(refreshed).querySelector('[data-feedback-form] textarea').value==='Keep my draft','refresh keeps feedback words');
 check(!recordDetails(refreshed).querySelector('[value="tell"]').disabled,'a restored draft enables Tell morty');
 check(scrollY===100,'refresh keeps scroll');
 check(refreshed===selected && rows().every(row=>row===selected || !before.includes(row)),
  'Refresh applies the snapshot and keeps the open row node.');
 const refusedForm=recordDetails(refreshed).querySelector('[data-feedback-form]');
 holdPost=true;
 const refused=submitted(refusedForm,refusedForm.querySelector('[value="tell"]'));
 // A refresh during a save checks the script version and keeps the current rows.
 const heldRows=rows();
 dispatchEvent(new MessageEvent('message',{source:parent,origin:location.origin,data:'console-shown'}));await flush();
 check(reads.length===4 && rows().length===heldRows.length && rows().every((row,i)=>row===heldRows[i]),
  'The shared status event reads the page and keeps the rows during a row save.');
 finishPost(Response.json({reason:'The row save was refused.'},{status:409}));
 holdPost=false;finishPost=undefined;
 await refused;
 check(reads.length===4 && refreshed.isConnected,'A refused row save makes no List request after the event.');
 check(refreshed.dataset.unread==='true' && refusedForm.elements.words.value==='Keep my draft' &&
       refusedForm.querySelector('[data-send-status]').textContent==='The row save was refused. Your words were not sent.',
       'A refusal restores the unread state and shows the reason beside the draft.');
 realFeedback=true;lostReplies=2;
 const tellRow=rows().find(row=>row.dataset.number==='105');tellRow.querySelector('.list-toggle').click();
 check(visible().length===2 && !recordIsOpen(refreshed) &&
  recordIsOpen(tellRow),'Opening the second List row closes the first row.');
 check(recordDetails(refreshed).querySelector('[data-feedback-form] textarea').value==='Keep my draft','Closing the first row keeps its draft.');
 check(tellRow.dataset.unread==='true' && recordDetails(tellRow).querySelector('[value="read"]'),'Tell starts with a fresh unread row');
 let retryForm=recordDetails(tellRow).querySelector('[data-feedback-form]');
 retryForm.elements.words.value='Deliver this feedback once';retryForm.elements.words.dispatchEvent(new Event('input'));
 const retryId=retryForm.elements.request.value,retryToken=retryForm.elements.token.value,startPosts=posts.length;
 const delivery=submitted(retryForm,retryForm.querySelector('[value="tell"]'));
 await until(()=>lostReplies===0,'the two lost replies');
 check(retryForm.elements.request.value===retryId && retryForm.elements.token.value===retryToken,
       'the pending form keeps the original request identity');
 await delivery;
 const beforeRetryRefresh=document.querySelector('[data-list]');
 dispatchEvent(new MessageEvent('message',{source:parent,origin:location.origin,data:'console-shown'}));
 await until(()=>!beforeRetryRefresh.isConnected,'the refreshed List after the lost response');
 retryForm=recordDetails(rows().find(row=>row.dataset.number==='105')).querySelector('[data-feedback-form]');
 check(posts.length===startPosts+3,'The browser retries both lost replies.');
 check(posts.slice(startPosts).every(post=>post.get('request')===retryId && post.get('token')===retryToken),
       'each attempt uses the original signature');
 retryForm=recordDetails(rows().find(row=>row.dataset.number==='105')).querySelector('[data-feedback-form]');
 check(retryForm.elements.request.value!==retryId,'success clears the saved retry identity');
 check(retryForm.elements.words.value==='' && retryForm.querySelector('[value="tell"]').disabled,'a successful send clears the box and disables Tell morty');
 realFeedback=false;failRefresh=true;
 rows().find(row=>row.dataset.number==='106').querySelector('.list-toggle').click();
 const requestIds=[];
 for(const action of ['read','park','tell','remove']){
  const row=rows().find(row=>row.dataset.number==='106');
  if(!recordIsOpen(row)) row.querySelector('.list-toggle').click();
  const form=recordDetails(row).querySelector('[data-feedback-form]');
  form.elements.until.value='2026-12-03';form.elements.words.value='Explain this simply';
  requestIds.push(form.elements.request.value);
  holdPost=action==='tell';
  form.requestSubmit(form.querySelector('[value="'+action+'"]'));
  if(holdPost){await until(()=>typeof finishPost==='function','the held response');
   form.elements.words.value='New draft during send';form.elements.words.dispatchEvent(new Event('input'));
   check(form.querySelector('[value="tell"]').disabled,'editing words during delivery keeps Tell morty disabled');finishPost();}
  check(form.dataset.sending && !form.querySelector('[data-send-status]').textContent,
   'The pending action disables submission without a status message: '+action);
  await until(()=>!form.dataset.sending,'the '+action+' response');
  check(posts.at(-1).get('action')===action && posts.at(-1).get('id')==='L106','signed feedback '+action);
  check(posts.at(-1).get('token').length===64,'the form carries its token');
  check(form.elements.request.value!==requestIds.at(-1),'success renews the request without refresh: '+action);
  if(action==='remove') check(form.elements.words.value==='','a confirmed Remove clears its words');
  else check(form.elements.request.value!==requestIds.at(-1),'success renews the request without refresh');
  const motions=[...document.querySelectorAll('[data-record-motion]')].flatMap(node=>node.getAnimations({subtree:true}));
  await Promise.allSettled(motions.map(animation=>animation.finished));
  if(action==='tell'){
   check(form.elements.words.value==='New draft during send','a newer draft survives the send');
   check(!form.querySelector('[value="tell"]').disabled,'the newer draft enables Tell morty after delivery');
  }
  const savedStatus=form.querySelector('[data-send-status]').textContent;
  if(action==='tell') check(savedStatus==='','The saved Tell shows only the fading Undo message: '+savedStatus);
  else check(!savedStatus,'The saved action shows no status message: '+action);
  if(action==='remove' || action==='park'){
   check(!recordIsOpen(row) && row.querySelector('[data-detail]').hidden,
    'The saved action collapses the row: '+action);
   // Item 941: All keeps a removed item as Closed; every other Show chip hides it.
   if(action==='remove') check(selectedShow()==='all' ? !row.hidden : row.hidden,
    'Remove hides the item after the save, except in All.');
  }else check(recordIsOpen(row) &&
   !recordIsOpen(rows().find(row=>row.dataset.number==='105')),
   'Feedback keeps item 106 open and item 105 closed.');

 }
 check(new Set(requestIds).size===4,'each new action uses a fresh request');
 realFeedback=true;failRefresh=false;
 const beforeRefresh=document.querySelector('[data-list]');
 const replaced=new Promise(resolve=>{
  const observer=new MutationObserver(()=>{
   if(beforeRefresh.isConnected) return;
   observer.disconnect();resolve();
  });
  observer.observe(beforeRefresh.parentElement,{childList:true});
 });
 dispatchEvent(new MessageEvent('message',{source:parent,origin:location.origin,data:'console-shown'}));
 await replaced;
 realFeedback=false;failRefresh=true;
 location.hash=new URLSearchParams({show:'closed',sort:'#',dir:'desc'});await flush();
 check(visible().length===0 && selectedShow()==='closed','A Closed address opens Closed.');
 location.hash=new URLSearchParams({show:'done'});await flush();
 check(visible().length===0 && selectedShow()==='closed','An old Done address opens Closed.');
 location.hash=new URLSearchParams({show:'all',producer:DWIGHT});await flush();
 check(selectedFilter('producer')==='staff:'+DWIGHT && visible().map(row=>row.dataset.number).join(',')==='105,41',
   'an address restores the producer filter');
 location.hash=new URLSearchParams({show:'all',producer:'missing'});await flush();
 check(selectedFilter('producer')==='all' && visible().length===5,'An unknown producer clears the Producer filter.');
 const restoredOldAddress=new Promise(resolve=>addEventListener('hashchange',resolve,{once:true}));
 location.hash=new URLSearchParams({show:'unread',state:'Working',owner:OWNER,q:'106'});
 await restoredOldAddress;
 check(selectedShow()==='working' && selectedFilter('owner')==='staff:'+OWNER &&
  visible().map(row=>row.dataset.number).join(',')==='106','An old address restores the Show and Owner chips and search.');

 for(const target of rows().filter(row=>row.dataset.state==='Done' || row.dataset.parked==='true')){
  location.hash=new URLSearchParams({item:target.dataset.key});await flush();
  check(!target.hidden && recordIsOpen(target),'an item link shows '+target.dataset.state);
  check(selectedShow()==='all' &&
    selectedFilter('owner')==='all' && selectedFilter('producer')==='all' &&
    document.getElementById('list-search').value==='','An item link selects Show and clears the other filters.');
 }
 const retained=rows().find(row=>row.dataset.number==='106');
 location.hash=new URLSearchParams({item:retained.dataset.key,owner:retained.dataset.owner,show:'working',q:'106',sort:'#',dir:'desc'});await flush();
 check(selectedFilter('owner')==='staff:'+retained.dataset.owner && selectedShow()==='working' &&
   document.getElementById('list-search').value==='106','an address with an open item keeps its filters');
 check(!retained.hidden && recordIsOpen(retained),'an address restores its open item');
 check(document.querySelectorAll('[data-feedback-form]').length===5,'each row has feedback controls');
 check((innerWidth<960)===(FIXTURE_WIDTH<960),'the browser uses the requested layout');
 if(FIXTURE_WIDTH===390) check(innerWidth===390,'The phone cards use the 390 px viewport.');
 if(FIXTURE_WIDTH<960){
  check(getComputedStyle(visible()[0]).display==='block','a phone row is a card');
  const card=number=>rows().find(row=>row.dataset.number===number);
  const cell=(number,label,part=null)=>getComputedStyle(card(number).querySelector('td[data-label="'+label+'"]'),part);
  check(cell('105','Item').fontSize==='17px' && cell('105','Producer').fontSize!=='17px','a phone card shows the title largest');
  check(cell('105','Producer','::before').content.includes('Producer'),'a phone card labels another producer');
  check(cell('106','Producer').display==='none','a phone card leaves out the keeper as producer');
 }
}catch(error){failed.push(String(error));}
await nativeFetch('/results',{method:'POST',body:JSON.stringify([...failed,...errors])});
})();</script>'''
        for name, identity in (("OWNER", OWNER.id), ("DWIGHT", DWIGHT.id), ("MORTY", MORTY.id), ("OTHER", OTHER.id)):
            probe = probe.replace(name, json.dumps(identity))
        for width in (1440, 961, 390):
            with self.subTest(width=width):
                for identity in ("L105", "L106"):
                    _ = the_list.update(MORTY.id, identity,
                        {"latest_status": f"The fixture uses a width of {width} pixels."}, source="morty")
                markup = self.render_card_fixture(self.root / "reviews").decode()
                setup_for_width = setup.replace('MARKUP', json.dumps(markup).replace('</', '<\\/'))
                probe_for_width = probe.replace('FIXTURE_WIDTH', str(width))
                page = markup.replace('<head>', '<head>' + setup_for_width, 1).replace('</body>', probe_for_width + '</body>').encode()
                root = self.root / "reviews"
                results: list[list[str]] = []
                complete = threading.Event()

                render_card_fixture = self.render_card_fixture

                class Probe(BaseHTTPRequestHandler):
                    def do_GET(self) -> None:
                        self.send_response(200)
                        self.send_header('Content-Type', 'text/html; charset=utf-8')
                        self.end_headers()
                        if self.path == '/fresh':
                            _ = self.wfile.write(render_card_fixture(root))
                        elif self.path == '/complete':
                            _ = complete.wait(40)
                        else:
                            _ = self.wfile.write(page if self.path == '/page' else b'<iframe style="border:0;width:100vw;height:100vh" src="/page"></iframe><img hidden src="/complete">')

                    def do_POST(self) -> None:
                        if self.path == '/feedback':
                            body = self.rfile.read(int(self.headers['Content-Length'])).decode()
                            delivery = list_page.submit(root, body)
                            list_page.deliver(delivery)
                            fields = parse_qs(body)
                            result = {"state": "sent", **list_page.saved_action_state(fields["keeper"][0], fields["id"][0])}
                            self.send_response(200)
                            self.send_header('Content-Type', 'application/json')
                            self.end_headers()
                            _ = self.wfile.write(json.dumps(result).encode())
                            return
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
                        with patch.object(change_page, "send_to_staff") as sends:
                            done = self.firefox_view(f'http://127.0.0.1:{server.server_port}/',
                                                     None, width, 900, complete)
                            self.assertEqual(done.returncode, 0, done.stderr)
                            self.assertEqual(results, [[]])
                            sends.assert_called_once()
                    finally:
                        server.shutdown()
                        thread.join(5)


def _close_order(test: unittest.TestCase | unittest.TestSuite) -> int:
    name = test.id().rpartition(".")[2] if isinstance(test, unittest.TestCase) else ""
    return 0 if name in _RUNS_FIRST else 2 if name in _RUNS_LAST else 1


def load_tests(_loader: unittest.TestLoader, tests: unittest.TestSuite, _pattern: str | None) -> unittest.TestSuite:
    ordered = unittest.TestSuite()
    for group in tests:
        ordered.addTests(sorted(group if isinstance(group, unittest.TestSuite) else [group], key=_close_order))
    return ordered
