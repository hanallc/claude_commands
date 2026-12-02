"""Show the delivered List items that the user can clear."""
from __future__ import annotations

import html
import time
from collections import Counter
from dataclasses import dataclass
from datetime import UTC, datetime, tzinfo
from enum import Enum
from pathlib import Path
from urllib.parse import urlencode

from scripts.lib import conf
from scripts.lib.user_zone import user_zone
from scripts.production import staff, the_list
from scripts.review_links import change_page, console, list_page, page_frame, page_version, studio_page, version_notice

PAGE_PATH = f"/{change_page.CONSOLE_FOLDER}/delivered.html"
TITLE = "Delivered"


def page_url() -> str:
    return PAGE_PATH


def _keys(notice: version_notice.Notice) -> frozenset[str]:
    return frozenset(change.key for change in notice.changes if not change.cleared)


def waiting_items(request: console.NewsRequest) -> frozenset[str]:
    """Name every change that the user can clear."""
    return _keys(request.shared(version_notice.read))


def mark_seen(root: Path, shown: frozenset[str]) -> None:
    """Record keys from the rows that the focused page displayed."""
    console.mark_delivered_seen(root, shown, lambda: _keys(version_notice.read(root)))


@dataclass(frozen=True)
class Row:
    change: version_notice.Change
    title: str
    kind: the_list.ItemType | the_list.NoItemType
    delivered: datetime | the_list.NoTimestamp


class UnavailableRecord(Enum):
    UNREADABLE = "unreadable"


def _item(change: version_notice.Change) -> the_list.ListItem | UnavailableRecord:
    keeper, _, identity = change.key.partition("/")
    if not keeper or identity != f"L{change.number}":
        return UnavailableRecord.UNREADABLE
    owner = staff.StaffId(keeper)
    try:
        return the_list.load(owner, identity)
    except (OSError, the_list.ListError):
        return UnavailableRecord.UNREADABLE


def _row(change: version_notice.Change) -> Row:
    item = _item(change)
    title = item.title if isinstance(item, the_list.ListItem) else change.title
    if isinstance(the_list.title_type(title), the_list.ItemType):
        title = title.partition(":")[2].lstrip()
    if isinstance(item, UnavailableRecord):
        return Row(change, title, the_list.NoItemType.ABSENT, the_list.NoTimestamp.UNSET)
    return Row(change, title, the_list.item_type(item), item.last_delivery_time)


def _row_html(row: Row, zone: tzinfo, *, new: bool) -> str:
    change = row.change
    place = studio_page.PAGE_PATH + "?" + urlencode({"item": change.key, "reveal": "1"})
    link = list_page.count_link("studio", place, f"#{change.number}")
    shown = '<span class="delivered-time" aria-label="Delivery time unavailable">—</span>'
    if isinstance(row.delivered, datetime):
        moment = row.delivered.astimezone(zone)
        label = f"{moment:%b} {moment.day} {moment:%H:%M}"
        shown = f'<time class="delivered-time" datetime="{moment.isoformat()}">{label}</time>'
    mark = ('<span class="delivered-mark" data-delivered-mark role="img" aria-label="New"'
            + ('' if new else ' hidden') + '>' + page_frame.icon_svg("sparkle") + '</span>')
    return (f'<li data-delivered-key="{html.escape(change.key, quote=True)}">'
            + '<span class="delivered-icons">' + mark + list_page.type_icon(row.kind) + '</span>'
            + link + f'<span class="delivered-title">{html.escape(row.title)}</span>' + shown
            + f'<button class="button-outline" type="submit" name="clear" value="{change.number}" aria-label="Clear #{change.number}">'
            + 'Clear</button></li>')


def _type_counts(rows: list[Row]) -> str:
    counts = Counter(row.kind for row in rows)
    labels = [
        f'<span class="delivered-type-count" data-delivered-count="{list_page.type_value(kind)}"'
        + f' role="img" aria-label="{kind.value}: {counts[kind]}" title="{kind.value}">'
        + list_page.type_icon(kind) + str(counts[kind]) + '</span>'
        for kind in the_list.ItemType if counts[kind]
    ]
    if not labels:
        return ''
    return '<p class="delivered-counts">' + '<span aria-hidden="true">·</span>'.join(labels) + '</p>'


def render(root: Path, token: str) -> bytes:
    started, read_at = time.perf_counter(), time.time()
    settings = conf.read("review_links")
    seconds = settings.number("page_refresh_seconds")
    timeout = settings.whole("page_request_timeout_seconds")
    zone = user_zone()
    heading = page_frame.title(TITLE, "delivered", SCRIPT_VERSION)
    notice = version_notice.read(root)
    changes = [change for change in notice.changes if not change.cleared]
    rows = [_row(change) for change in changes]
    rows.sort(key=lambda row: row.delivered if isinstance(row.delivered, datetime)
              else datetime.min.replace(tzinfo=UTC), reverse=True)
    fresh = console.delivered_news(root, _keys(notice))
    lines = ''.join(_row_html(row, zone, new=row.change.key in fresh) for row in rows)
    body = (STYLE + heading + page_frame.item_type_symbols() + page_frame.action_failure("delivered-failure")
            + f'<form data-delivered action="{version_notice.PATH}" method="post"'
            + f' data-refresh-seconds="{seconds}" data-request-timeout-seconds="{timeout}">'
            + f'<input type="hidden" name="token" value="{html.escape(token, quote=True)}">'
            + f'<input type="hidden" name="revision" value="{html.escape(notice.revision, quote=True)}">'
            + (f'<header><div><p aria-live="polite">{len(rows)} delivered items · '
               + f'<span data-delivered-new>{len(fresh)} new</span></p>'
               + _type_counts(rows) + '</div>'
               + '<button class="button-outline" type="submit" name="clear" value="all">Clear all</button></header>'
               + f'<ul>{lines}</ul>' if rows else '<p class="delivered-empty">No delivered items.</p>')
            + '</form><script>' + SCRIPT + '</script>')
    return page_frame.rendered(change_page.document(body, TITLE), started, read_at)


STYLE = """
<style>
main{max-width:1120px}
[data-delivered]{--delivery-time-width:8em;padding:14px 16px;margin:0;border:1px solid var(--line);border-radius:12px;
background:var(--card);color:var(--ink-2);font:15px/1.45 system-ui,sans-serif}
[data-delivered] header{display:flex;align-items:center;justify-content:space-between;gap:8px;padding-bottom:14px}
[data-delivered] p,[data-delivered] ul{margin:0;padding:0}
[data-delivered] ul{list-style:none}
[data-delivered] li{display:grid;
grid-template-columns:42px minmax(3ch,max-content) minmax(0,1fr) var(--delivery-time-width) auto;
align-items:center;gap:8px 12px;border-top:1px solid var(--line);padding:8px 0}
[data-delivered] li:has([data-delivered-mark]:not([hidden])) .delivered-title{font-weight:650;color:var(--ink)}
.delivered-icons{display:flex;align-items:center;gap:8px}
[data-delivered-mark]{width:16px;color:var(--accent)}
[data-delivered-mark][hidden]{display:block;visibility:hidden}
.delivered-icons svg,.delivered-type-count svg{display:block;width:16px;height:16px}
[data-delivered] .delivered-counts{display:flex;flex-wrap:wrap;align-items:center;gap:4px 8px;
margin-top:4px;color:var(--ink-3);font-size:13px;font-variant-numeric:tabular-nums}
.delivered-type-count{display:inline-flex;align-items:center;gap:4px}
[data-delivered] a,[data-delivered-new]{color:var(--accent);font-weight:650}
.delivered-time{color:var(--ink-3);font-size:13px;font-variant-numeric:tabular-nums;white-space:nowrap;text-align:right}
[data-delivered] button{margin:0;min-height:32px;padding:4px 12px;font-size:13px;white-space:nowrap;
background:var(--card);color:var(--ink);border-radius:8px;cursor:pointer}
[data-delivered] button:hover{background:var(--hover)}
[data-delivered] button:disabled{opacity:.55;cursor:default}
@media(max-width:560px){
 [data-delivered]{padding:10px}
 [data-delivered] li{grid-template-columns:36px minmax(3ch,1fr) var(--delivery-time-width) auto;column-gap:6px}
 .delivered-icons{gap:4px}
 [data-delivered] .delivered-title{grid-row:2;grid-column:2/-1}
 [data-delivered] button{min-height:40px}
}
</style>
"""

SCRIPT = page_frame.REFRESH_SCRIPT + page_frame.ACTION_STATUS_SCRIPT + page_frame.HELD_SEND_SCRIPT + r"""(() => {
let content=document.querySelector('[data-delivered]'),saving=false;
const failure=document.querySelector('#delivered-failure');
const freshKeys=new Set();
const frame=window.frameElement;
const focusDocument=frame?.ownerDocument ?? document;
let lastSeenBody='',sendingSeen=false;
function saveShownRows(){
 const form=content;
 requestAnimationFrame(()=>requestAnimationFrame(async ()=>{
  if(form!==content || frame?.hidden || document.visibilityState!=='visible' ||
     !focusDocument.hasFocus() || sendingSeen) return;
  const keys=[...form.querySelectorAll('[data-delivered-key]')].map(row=>row.dataset.deliveredKey);
  const body=JSON.stringify({token:form.elements.token.value,keys});
  if(body===lastSeenBody) return;
  sendingSeen=true;
  try{
   const response=await fetch(location.pathname,{method:'POST',body,headers:{'Content-Type':'application/json'},
    signal:AbortSignal.timeout(Number(form.dataset.requestTimeoutSeconds)*1000)});
   if(response.ok) lastSeenBody=body;
  }catch(_){}
  finally{sendingSeen=false;}
 }));
}
function markRows(form){
 let count=0;
 for(const row of form.querySelectorAll('[data-delivered-key]')){
  const mark=row.querySelector('[data-delivered-mark]');
  if(!mark.hidden) freshKeys.add(row.dataset.deliveredKey);
  mark.hidden=!freshKeys.has(row.dataset.deliveredKey);
  if(!mark.hidden) count++;
 }
 const total=form.querySelector('[data-delivered-new]');
 if(total) total.textContent=count+' new';
}
markRows(content);
saveShownRows();
focusDocument.defaultView.addEventListener('focus',saveShownRows);
document.addEventListener('visibilitychange',saveShownRows);
addEventListener('message',event=>{
 if(event.source===parent && event.origin===location.origin && event.data==='console-shown') freshKeys.clear();
});
async function refresh(_supersede,current){
 const response=await fetch(location.pathname,{cache:'no-store',
  signal:AbortSignal.timeout(Number(content.dataset.requestTimeoutSeconds)*1000)});
 if(!response.ok) throw new Error('The delivered items are unavailable.');
 const page=new DOMParser().parseFromString(await response.text(),'text/html');
 if(!current() || saving || window.frameElement?.hidden) return;
 const form=page.querySelector('[data-delivered]');
 if(!form) throw new Error('The delivered items are unavailable.');
 const newer=reloadForNewScript(page,()=>saving);
 if(newer) return newer;
 markRows(form);
 const focus=document.activeElement;
 const row=focus.closest('[data-delivered-key]');
 let target;
 if(row){
  const next=form.querySelector('[data-delivered-key="'+CSS.escape(row.dataset.deliveredKey)+'"]');
  target=next?.querySelector(focus.matches('button') ? 'button' : 'a');
 }
 if(!target && content.contains(focus)) target=form.querySelector('header button');
 content.replaceWith(form);content=form;
 target?.focus({preventScroll:true});
 saveShownRows();
 return pageRefreshFacts(page);
}
const refreshPage=createPageRefresh(refresh,()=>content.dataset.refreshSeconds,
 ()=>saving ? 'A clear is pending.' : '');
document.addEventListener('submit',async event=>{
 if(event.target!==content) return;
 event.preventDefault();
 const button=event.submitter;
 if(saving || !button) return;
 saving=true;
 refreshPage.abandon();
 showActionFailure(failure);
 const data=new URLSearchParams(new FormData(content));
 data.set('clear',button.value);
 const buttons=content.querySelectorAll('button');
 buttons.forEach(control=>{control.disabled=true;});
 let refreshRows=false;
 try{
  const response=await heldFetch(content.action,{method:'POST',body:data,
   requestTimeoutSeconds:Number(content.dataset.requestTimeoutSeconds),
   undoText:button.value==='all' ? 'Clear all delivered items.' : 'Clear #'+button.value+'.'},null);
  if(!response.ok){
   const result=await response.json();
   refreshRows=response.status===409;
   throw new Error(result.reason || 'The delivered items could not clear.');
  }
  refreshRows=true;
 }catch(error){
  if(!(error instanceof SendUndone)) showActionFailure(failure,error.message);
 }finally{
  saving=false;
  buttons.forEach(control=>{control.disabled=false;});
  button.focus({preventScroll:true});
  refreshPage.changed();
  if(refreshRows) void refreshPage.refresh(true);
 }
});
})();"""

SCRIPT_VERSION = page_version.script_version(change_page.DOCUMENT_ASSETS, STYLE, SCRIPT)
