"""Show the delivered List items that the user can clear."""
from __future__ import annotations

import html
import sys
import time
from collections import Counter
from dataclasses import dataclass
from datetime import UTC, datetime, tzinfo
from enum import Enum
from pathlib import Path
from urllib.parse import quote, urlencode

from scripts.lib import conf
from scripts.lib.user_zone import user_zone
from scripts.production import staff, the_list
from scripts.review_links import change_page, console, list_page, page_frame, page_version, record_table, version_notice

PAGE_PATH = f"/{change_page.CONSOLE_FOLDER}/delivered.html"
ITEM_PATH = f"/{change_page.CONSOLE_FOLDER}/delivered-item/"
TITLE = "Delivered"


def clear_closed_item(root: Path, key: str) -> str:
    """Clear the item from the current notice after Close saves."""
    try:
        notice = version_notice.read(root)
        for change in notice.changes:
            if change.key == key and not change.cleared:
                _ = version_notice.clear(root, notice.revision, version_notice.ClearOne(change.number))
                break
    except (OSError, ValueError) as error:
        print(f"review-links Delivered clear {key}: {error}", file=sys.stderr)
        return "The version notice could not save."
    return ""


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
    place = ITEM_PATH + quote(change.key, safe="") + "#" + urlencode({"item": change.key, "reveal": "1"})
    toggle = page_frame.list_row_toggle(f"#{change.number}", f"Open item #{change.number}",
                                        data_delivered_toggle=place)
    shown = '<span class="delivered-time" aria-label="Delivery time unavailable">—</span>'
    if isinstance(row.delivered, datetime):
        moment = row.delivered.astimezone(zone)
        label = f"{moment:%b} {moment.day} {moment:%H:%M}"
        shown = f'<time class="delivered-time" datetime="{moment.isoformat()}">{label}</time>'
    mark = ('<span class="delivered-mark" data-delivered-mark role="img" aria-label="New"'
            + ('' if new else ' hidden') + '>' + page_frame.icon_svg("sparkle") + '</span>')
    return (f'<li data-delivered-key="{html.escape(change.key, quote=True)}">' + toggle
            + '<span class="delivered-icons">' + mark + list_page.type_icon(row.kind) + '</span>'
            + f'<span class="delivered-title">{html.escape(row.title)}</span>' + shown
            + f'<button class="button-outline" type="submit" name="clear" value="{change.number}"'
            + f' aria-label="Clear #{change.number}">'
            + 'Clear</button></li>')


def _type_counts(rows: list[Row]) -> str:
    counts = Counter(row.kind for row in rows)
    labels = [
        f'<span class="delivered-type-count" data-delivered-count="{list_page.type_value(kind)}"'
        + f' role="img" aria-label="{kind.value}: {counts[kind]}" title="{kind.value}">'
        + list_page.type_icon(kind) + f'<span>{counts[kind]}</span></span>'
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
            + ('<header' + ('' if rows else ' hidden') + '><div>'
               + f'<p aria-live="polite"><span data-delivered-total>{len(rows)}</span> delivered items · '
               + f'<span data-delivered-new>{len(fresh)} new</span></p>' + _type_counts(rows) + '</div>'
               + '<button class="button-outline" type="submit" name="clear" value="all">Clear all</button></header>')
            + '<p class="delivered-empty"' + (' hidden' if rows else '') + '>No delivered items.</p>'
            + f'<ul>{lines}</ul>'
            + '</form><script>' + SCRIPT + '</script>')
    return page_frame.rendered(change_page.document(body, TITLE), started, read_at)


def render_item(root: Path, key: str, *, status: change_page.DeliveryStatus,
                review_records: list_page.ImmediateReviewRecords) -> bytes:
    """Serve the List view for the item on a Delivered row."""
    for change in version_notice.read(root).changes:
        if change.key != key or change.cleared:
            continue
        item = _item(change)
        if isinstance(item, the_list.ListItem):
            keeper, _, _ = key.partition("/")
            return list_page.render(root, include_counts=False, status=status, review_records=review_records,
                                    query=urlencode({"item": key, "reveal": "1"}),
                                    inline_item=list_page.ListRecord(staff.StaffId(keeper), item))
        break
    return change_page.document('<p role="status">This List item is not available.</p>', TITLE)


STYLE = record_table.STYLE + """
<style>
main{max-width:1120px}
[data-delivered]{--delivery-time-width:8em;padding:14px 16px;margin:0;border:1px solid var(--line);border-radius:12px;
background:var(--card);color:var(--ink-2);font:15px/1.45 system-ui,sans-serif}
[data-delivered] header{display:flex;align-items:center;justify-content:space-between;gap:8px;padding-bottom:14px}
[data-delivered] header[hidden]{display:none}
[data-delivered] p,[data-delivered] ul{margin:0;padding:0}
[data-delivered] ul{display:grid;list-style:none}
[data-delivered] li{display:grid;
grid-template-columns:max-content 42px minmax(0,1fr) var(--delivery-time-width) auto;
align-items:center;gap:8px 12px;border-top:1px solid var(--line);padding:8px 0}
[data-delivered] li[hidden]{display:none}
[data-delivered] li:has([data-delivered-mark]:not([hidden])) .delivered-title{font-weight:650;color:var(--ink)}
.delivered-icons{display:grid;grid-template-columns:16px 16px;align-items:center;gap:8px}
.delivered-icons .list-type{grid-column:2;grid-row:1}
[data-delivered-mark]{width:16px;color:var(--accent)}
.delivered-icons svg,.delivered-type-count svg{display:block;width:16px;height:16px}
[data-delivered] .delivered-counts{display:flex;flex-wrap:wrap;align-items:center;gap:4px 8px;
margin-top:4px;color:var(--ink-3);font-size:13px;font-variant-numeric:tabular-nums}
.delivered-type-count{display:inline-flex;align-items:center;gap:4px}
[data-delivered-new]{color:var(--accent);font-weight:650}
.delivered-time{color:var(--ink-3);font-size:13px;font-variant-numeric:tabular-nums;white-space:nowrap;text-align:right}
[data-delivered] button[type=submit]{margin:0;min-height:32px;padding:4px 12px;font-size:13px;white-space:nowrap;
background:var(--card);color:var(--ink);border-radius:8px;cursor:pointer}
[data-delivered] button:hover{background:var(--hover)}
[data-delivered] button:disabled{opacity:.55;cursor:default}
[data-delivered] li{cursor:pointer}
[data-delivered] .list-toggle{min-height:32px;cursor:pointer}
.delivered-item{display:block;width:100%;min-height:64px;border:0;grid-column:1/-1;cursor:default}
.delivered-item[hidden]{display:none}
@media(max-width:560px){
 [data-delivered]{padding:10px}
 [data-delivered] li{grid-template-columns:max-content minmax(36px,1fr) var(--delivery-time-width) auto;column-gap:6px}
 .delivered-icons{gap:4px}
 [data-delivered] .delivered-title{grid-row:2;grid-column:2/-1}
 [data-delivered] :is(.list-toggle,button[type=submit]){min-height:40px}
}
</style>
"""

SCRIPT = (page_frame.REFRESH_SCRIPT + page_frame.ACTION_STATUS_SCRIPT + page_frame.CARD_SUBMIT_SCRIPT
          + page_frame.LIST_ROW_TOGGLE_SCRIPT + r"""(() => {
const content=document.querySelector('[data-delivered]');
const clearControls={querySelectorAll:()=>content.querySelectorAll('button[name=clear]')};
const clearingRows=new Set();
let clearGeneration=0,refreshAfterClear=false,itemFrame=null;
const failure=document.querySelector('#delivered-failure');
const deliveryFailures=new Map();
let clearFailure='';
function showFailures(){
 const messages=[...deliveryFailures.values()];
 if(clearFailure) messages.unshift(clearFailure);
 showActionFailure(failure,messages.join('\n'));
}
const frame=window.frameElement;
const listDrafts=frame ? (frame.listDrafts ??= new Map()) : new Map();
const reviewDraftsByItem=listDrafts.reviewDraftsByItem ??= new Map();
const freshKeys=new Set();
const focusDocument=frame?.ownerDocument ?? document;
let lastSeenBody='',sendingSeen=false;
function saveShownRows(){
 const form=content;
 requestAnimationFrame(()=>requestAnimationFrame(async ()=>{
  if(frame?.hidden || document.visibilityState!=='visible' ||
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
// Store the row markup before a user opens the item or starts a Clear.
const rowMarkup=new WeakMap();
for(const row of content.querySelectorAll('[data-delivered-key]')) rowMarkup.set(row,row.innerHTML);
saveShownRows();
focusDocument.defaultView.addEventListener('focus',saveShownRows);
document.addEventListener('visibilitychange',saveShownRows);
addEventListener('message',event=>{
 if(event.source===parent && event.origin===location.origin && event.data==='console-shown'){
  freshKeys.clear();
  itemFrame?.contentWindow?.postMessage('console-shown',location.origin);
 }
});
function setDeliveredToggle(row){
 const button=row.querySelector('[data-delivered-toggle]');
 if(!button) return;
 const number=button.querySelector('.list-toggle-number').textContent;
 const held=Boolean(row.querySelector('.delivered-item[data-send-held]'));
 const shown=!held && itemFrame?.parentElement===row && !itemFrame.hidden;
 if(held) button.setAttribute('aria-disabled','true');
 else button.removeAttribute('aria-disabled');
 setListRowToggle(button,shown,(shown ? 'Close item ' : 'Open item ')+number);
}
function showItem(card,shown){
 card.hidden=!shown;
 setDeliveredToggle(card.parentElement);
 if(shown) card.contentWindow?.postMessage('console-shown',location.origin);
}
function removeItem(card){
 const row=card.parentElement;
 card.remove();
 if(row.hidden && !row.querySelector('.delivered-item')) row.remove();
}
function releaseItem(card){
 if(card===itemFrame){
  const focused=document.activeElement===card;
  showItem(card,false);
  itemFrame=null;
  if(focused) card.parentElement.querySelector('[data-delivered-toggle]').focus({preventScroll:true});
 }
 if(!card.contentDocument?.listItemHasWork?.()) removeItem(card);
}
function retireRow(row){
 row.hidden=true;
 delete row.dataset.deliveredKey;
 row.removeAttribute('data-send-held');
 for(const card of row.querySelectorAll('.delivered-item')) releaseItem(card);
 if(!row.querySelector('.delivered-item')) row.remove();
 else for(const child of [...row.children]) if(!child.matches('.delivered-item')) child.remove();
}
function createItem(row){
 const button=row.querySelector('[data-delivered-toggle]'),key=row.dataset.deliveredKey;
 const card=document.createElement('iframe');
 card.className='delivered-item';
 card.dataset.itemKey=key;
 card.title='Item '+button.querySelector('.list-toggle-number').textContent;
 card.listDrafts=listDrafts;
 card.beginDeliveredClose=()=>{
  const clear=holdClear(row.querySelector('button[name="clear"]'),true);
  clear?.hold.hide();
  return clear;
 };
 if(!reviewDraftsByItem.has(key)) reviewDraftsByItem.set(key,new Map());
 card.itemReviewDrafts=reviewDraftsByItem.get(key);
 card.src=button.dataset.deliveredToggle;
 card.addEventListener('list-item-closed',()=>{
  card.dataset.itemClosed='';
  releaseItem(card);
 });
 card.addEventListener('list-item-idle',()=>{if(card.hidden) releaseItem(card);});
 card.addEventListener('list-item-delivery',event=>{
  const {key,message}=event.detail;
  if(message) deliveryFailures.set(key,message);
  else deliveryFailures.delete(key);
  showFailures();
 });
 new MutationObserver(()=>{
  if(card.isConnected) setDeliveredToggle(row);
 }).observe(card,{attributes:true,attributeFilter:['data-send-held']});
 card.addEventListener('load',()=>{
  const doc=card.contentDocument;
  card.toggleAttribute('data-load-failed',!doc?.listItemHasWork);
  const main=doc?.querySelector('main');
  if(!main) return;
  const measure=()=>{
   const height=Math.ceil(main.getBoundingClientRect().bottom);
   if(height>0 && card.height!==String(height)) card.height=height;
  };
  new ResizeObserver(measure).observe(main);
  measure();
 });
 row.append(card);
 return card;
}
document.addEventListener('click',event=>{
 const row=event.target.closest('[data-delivered-key]:not([data-send-held])');
 if(!row || event.target.closest('button[type=submit]') ||
    row.querySelector('.delivered-item[data-send-held]')) return;
 if(itemFrame?.parentElement===row && !(itemFrame.hidden && itemFrame.hasAttribute('data-load-failed'))){
  showItem(itemFrame,itemFrame.hidden);
  return;
 }
 if(itemFrame) releaseItem(itemFrame);
 itemFrame=row.querySelector('.delivered-item:not([data-item-closed])') ?? createItem(row);
 showItem(itemFrame,true);
});
function updateRows(form){
 const incoming=new Map(Array.from(form.querySelectorAll('[data-delivered-key]'),row=>[row.dataset.deliveredKey,row]));
 const list=content.querySelector('ul');
 const rows=new Map();
 for(const row of [...list.children]){
  const key=row.dataset.deliveredKey ?? row.querySelector('.delivered-item')?.dataset.itemKey;
  if(incoming.has(key)) rows.set(key,row);
  else retireRow(row);
 }
 let cursor=list.firstElementChild;
 for(const [key,fresh] of incoming){
  const row=rows.get(key) ?? fresh,markup=fresh.innerHTML;
  if(row===fresh) list.insertBefore(row,cursor);
  else{
   if(rowMarkup.get(row)!==markup || row.hidden){
    for(const node of [...row.children]) if(!node.matches('.delivered-item')) node.remove();
    row.prepend(...fresh.children);
    row.dataset.deliveredKey=key;
    row.hidden=false;
    setDeliveredToggle(row);
   }
   if(row!==cursor) list.moveBefore(row,cursor);
  }
  rowMarkup.set(row,markup);
  cursor=row.nextElementSibling;
 }
 content.querySelector('header').replaceWith(form.querySelector('header'));
 content.querySelector('.delivered-empty').hidden=form.querySelector('.delivered-empty').hidden;
 content.elements.token.value=form.elements.token.value;
 content.elements.revision.value=form.elements.revision.value;
 Object.assign(content.dataset,form.dataset);
}
function confirmClear(rows){
 for(const row of rows) retireRow(row);
 const remaining=[...content.querySelectorAll('[data-delivered-key]')];
 content.querySelector('header').hidden=!remaining.length;
 content.querySelector('.delivered-empty').hidden=Boolean(remaining.length);
 content.querySelector('[data-delivered-total]').textContent=remaining.length;
 for(const count of content.querySelectorAll('[data-delivered-count]')){
  const kind=count.dataset.deliveredCount;
  const number=remaining.filter(row=>row.querySelector('[data-item-type="'+kind+'"]')).length;
  if(number){
   count.lastElementChild.textContent=number;
   count.setAttribute('aria-label',count.getAttribute('aria-label').replace(/\d+$/,number));
  }else{
   (count.previousElementSibling ?? count.nextElementSibling)?.remove();
   count.remove();
  }
 }
 markRows(content);
}
function deliveredHoldsReload(keys){
 return clearingRows.size || keys.some(key=>{
  const draft=listDrafts.get(key);
  return draft?.words || draft?.schedule || draft?.unconfirmed?.size || reviewDraftsByItem.get(key)?.size;
 }) || [...content.querySelectorAll('.delivered-item')].some(card=>
  card.hasAttribute('data-repair-delivery-pending') ||
  keys.includes(card.dataset.itemKey) && card.contentDocument?.listItemHasWork?.());
}
async function refresh(_supersede,current){
 const response=await fetch(location.pathname,{cache:'no-store',
  signal:AbortSignal.timeout(Number(content.dataset.requestTimeoutSeconds)*1000)});
 if(!response.ok) throw new Error('The delivered items are unavailable.');
 const page=new DOMParser().parseFromString(await response.text(),'text/html');
 if(!current() || clearingRows.size || window.frameElement?.hidden) return;
 const form=page.querySelector('[data-delivered]');
 if(!form) throw new Error('The delivered items are unavailable.');
 const keys=[...form.querySelectorAll('[data-delivered-key]')].map(row=>row.dataset.deliveredKey);
 const newer=reloadForNewScript(page,()=>deliveredHoldsReload(keys));
 if(newer) return newer;
 markRows(form);
 const focus=document.activeElement;
 const key=focus.closest('[data-delivered-key]')?.dataset.deliveredKey;
 const restore=content.contains(focus) && focus!==itemFrame;
 updateRows(form);
 if(content.dataset.sending) setCardSubmitting(content,true,clearControls);
 if(restore && document.activeElement!==focus){
  const next=key && content.querySelector('[data-delivered-key="'+CSS.escape(key)+'"]');
  const selector=focus.matches('[data-delivered-toggle]') ? '[data-delivered-toggle]' : 'button[type=submit]';
  const target=next?.querySelector(selector) || content.querySelector('header button');
  target?.focus({preventScroll:true});
 }
 saveShownRows();
 return pageRefreshFacts(page);
}
const refreshPage=createPageRefresh(refresh,()=>content.dataset.refreshSeconds,
 ()=>clearingRows.size ? 'A clear is pending.' : '');
function holdClear(button,closeItem=false){
 const form=content;
 if(!button || (!closeItem && cardSubmitBlocked(form))) return;
 const all=button.value==='all';
 const rows=all ? [...form.querySelectorAll('[data-delivered-key]')] : [button.closest('[data-delivered-key]')];
 const [row,...companions]=rows;
 if(!row || rows.some(row=>clearingRows.has(row))) return;
 const openedItem=itemFrame?.hidden ? null : itemFrame;
 const hold=holdCard(row,undefined,{companions});
 rows.forEach(row=>clearingRows.add(row));
 clearGeneration++;
 refreshPage.abandon();
 clearFailure='';
 showFailures();
 setCardSubmitting(form,true,clearControls);
 const undoText=closeItem ? 'Close and clear #'+button.value+'.'
  : all ? 'Clear all delivered items.' : 'Clear #'+button.value+'.';
 function releaseClear(){
  setCardSubmitting(form,false,clearControls);
  if(document.activeElement===document.body){
   const openedToggle=itemFrame && itemFrame!==openedItem && !itemFrame.hidden
    ? itemFrame.parentElement.querySelector('[data-delivered-toggle]') : null;
   const target=openedToggle ?? (button.isConnected ? button : content.querySelector('header button'));
   target?.focus({preventScroll:true});
  }
 }
 return {hold,undoText,async finish(confirmed,refreshRows,failureMessage=''){
  if(failureMessage){
   clearFailure=failureMessage;
   showFailures();
  }
  if(confirmed) confirmClear(rows);
  else hold.restore();
  rows.forEach(row=>clearingRows.delete(row));
  refreshAfterClear ||= confirmed || refreshRows;
  if(clearingRows.size) return;
  const generation=clearGeneration;
  if(!confirmed) releaseClear();
  if(refreshAfterClear){
   await refreshPage.refresh(true);
   if(generation!==clearGeneration) return;
   refreshAfterClear=false;
  }
  if(confirmed) releaseClear();
  refreshPage.changed();
 }};
}
document.addEventListener('submit',async event=>{
 if(event.target!==content) return;
 event.preventDefault();
 const form=content,button=event.submitter,clear=holdClear(button);
 if(!clear) return;
 const data=new URLSearchParams(new FormData(form));
 data.set('clear',button.value);
 let confirmed=false,refreshRows=false,failureMessage='';
 try{
  const response=await clear.hold.post(form.action,{method:'POST',body:data,undoText:clear.undoText,
   requestTimeoutSeconds:Number(form.dataset.requestTimeoutSeconds)},null);
  if(!response.ok){
   const result=await response.json();
   refreshRows=response.status===409;
   throw new Error(result.reason || 'The delivered items could not clear.');
  }
  confirmed=true;
 }catch(error){
  if(!(error instanceof SendUndone)) failureMessage=error.message;
 }finally{
  await clear.finish(confirmed,refreshRows,failureMessage);
 }
});
})();""")

SCRIPT_VERSION = page_version.script_version(change_page.DOCUMENT_ASSETS, STYLE, SCRIPT)
