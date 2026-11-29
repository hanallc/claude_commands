"""The main column, the title and the image zoom that every console page shares."""

from __future__ import annotations

import html
import json
import re
import time
from collections.abc import Callable
from dataclasses import dataclass
from enum import StrEnum
from pathlib import Path

from urllib.parse import urlencode

from scripts.lib import conf
from scripts.lib.user_zone import user_zone
from scripts.production import staff
from scripts.review_links import console_theme, send_hold, setting_controls

ICONS = Path(__file__).with_name("lucide")
QUESTION_WAITING = "The {owner_role} will answer this"
LIST_PAGE_PATH = "/console/list.html"
STUDIO_PAGE_PATH = "/console/studio.html"


def list_item_fragment(keeper: str, number: int, *, only_item: bool = False) -> str:
    key = f"{keeper}/L{number}"
    fields = {"item": key}
    if only_item:
        fields["key"] = key
    return "#" + urlencode(fields)


OWNER_PAGES = frozenset(("accounts", "aws", "builds", "disks", "images", "list", "aws_machines", "placement_disk",
                         "rebuilds", "review", "studio"))
TITLE_ELEMENT = re.compile(rb"<h1(?=[\s>])[^>]*>.*?</h1>", re.DOTALL)
STATUS_ELEMENT = re.compile(rb'\s*<p class="page-status"(?=[\s>])[^>]*>.*?</p>', re.DOTALL)
PAGE_TOP = '<div class="page-top">'
HEADING_ACTIONS = '<div class="page-heading-actions" data-page-actions>'


class OwnerNewItem(StrEnum):
    FOR_SHOWN_OWNER = "shown"
    CHOOSE_RECIPIENT = "choose-recipient"
    UNAVAILABLE = "unavailable"


@dataclass(frozen=True)
class NoShownOwner:
    """There is no staff name to show in the page heading."""


RESERVED_PAGE_ACTIONS = frozenset(("new-item", "owner"))


def page_action_button(action: str, icon: str, label: str, dialog_id: str) -> str:
    """Render one page action button. The frame opens its dialog when the button is pressed."""
    if action in RESERVED_PAGE_ACTIONS:
        raise ValueError(f"reserved page action: {action}")
    action, label, dialog_id = (html.escape(value, quote=True) for value in (action, label, dialog_id))
    return (f'<button type="button" class="page-action" data-page-action="{action}" aria-label="{label}" '
            + f'title="{label}" aria-haspopup="dialog" aria-controls="{dialog_id}">' + icon_svg(icon) + '</button>')


def owner_control(page: str, owner: staff.StaffRow | NoShownOwner, members: staff.StaffSnapshot, *,
                  recipient: str | OwnerNewItem = OwnerNewItem.FOR_SHOWN_OWNER, actions: tuple[str, ...] = ()) -> str:
    """Render the owner name, the page action buttons and the New item button for the page action area."""
    from scripts.review_links import staff_names

    name = ""
    if isinstance(owner, staff.StaffRow):
        rendered = staff_names.StaffNames(members).html(owner.id, owner.name)
        name = f'<span class="page-owner-name">{rendered}</span>'
    button = ""
    if recipient is not OwnerNewItem.UNAVAILABLE:
        label = "New item"
        if recipient is OwnerNewItem.FOR_SHOWN_OWNER and isinstance(owner, staff.StaffRow):
            label = f"New item for {owner.name}"
        elif not isinstance(recipient, OwnerNewItem):
            label = f"New item for {recipient}"
        label = html.escape(label, quote=True)
        button = (f'<button type="button" data-owner-new aria-label="{label}" title="{label}">'
                  + icon_svg("message-circle-question") + '</button>')
    return f'<div class="page-owner" data-page-owner="{page}">' + name + "".join(actions) + button + '</div>'


def with_owner(content: bytes, page: str, owner: staff.StaffRow | NoShownOwner, members: staff.StaffSnapshot,
               dialog: Callable[[], str], *,
               recipient: str | OwnerNewItem = OwnerNewItem.FOR_SHOWN_OWNER, actions: tuple[str, ...] = ()) -> bytes:
    """Add the shared owner control to one served console document."""
    main = re.search(rb"<main(?=[\s>])[^>]*>", content)
    if main is None or b'data-page-owner="' in content:
        return content
    control = owner_control(page, owner, members, recipient=recipient, actions=actions).encode()
    area = HEADING_ACTIONS.encode() + control + b'</div>'
    heading = TITLE_ELEMENT.search(content, main.end())
    top = PAGE_TOP.encode()
    if heading is None:
        row = area + b'<div class="page-heading"></div>'
        content = content[:main.end()] + top + row + b'</div>' + HEADING_MEASURE.encode() + content[main.end():]
    else:
        row = area + b'<div class="page-heading">' + heading[0] + b'</div>'
        if content[:heading.start()].endswith(top):
            content = content[:heading.start()] + row + content[heading.end():]
            content = content.replace(PAGE_TOP_SCRIPT.encode(), b'', 1)
        else:
            status = STATUS_ELEMENT.match(content, heading.end())
            end = status.end() if status else heading.end()
            content = (content[:heading.start()] + top + row + content[heading.end():end] + b'</div>'
                       + HEADING_MEASURE.encode() + content[end:])
    head = re.search(rb"<head(?=[\s>])[^>]*>", content)
    if head is not None:
        content = content[:head.end()] + PAGE_SCRIPT_ERRORS.encode() + content[head.end():]
    row_style = (HEADING_STYLE + PAGE_TOP_STYLE).encode()
    style = (OWNER_STYLE + PAGE_TOP_SCRIPT + ACTIONS_SCRIPT).encode()
    if BUTTON_STATES.encode() not in content:
        style = b'<style>' + BUTTON_STATES.encode() + b'</style>' + style
    if row_style not in content:
        style = b'<style>' + row_style + b'</style>' + style
    content = content.replace(b'</head>', style + b'</head>', 1)
    if recipient is not OwnerNewItem.UNAVAILABLE:
        markup = dialog()
        if CONSOLE_DIALOG_ASSETS.encode() in content:
            markup = markup.replace(CONSOLE_DIALOG_ASSETS, '', 1)
        content = content.replace(b'</body>', markup.encode() + b'</body>', 1)
    return content


HEADING_MEASURE = '<script>measurePageActions();</script>'
HEADING_STYLE = ('.page-heading{box-sizing:border-box;display:flex;align-items:center;margin-bottom:8px}'
                 + '.page-heading>h1{margin:0}'
                 + '[data-page-actions-beside]+.page-heading{min-height:var(--page-controls-height,0px);'
                 + 'padding-inline-end:var(--page-actions-reserve,0px)}')

# Page content and its sticky bars use z-index 3 or lower. The frozen top uses 4.
# Menus, tooltips and the Builds paused badge use 5 to 10. The Undo stack is above them.
# Modal dialogs and the image zoom use the browser top layer.
PAGE_TOP_STYLE = """
:root{scroll-padding-top:var(--page-top-height,0px)}
main:has(>.page-top>.page-status,>.page-top>.page-heading>h1):not(.page-wide){max-width:1124px}
.page-top{position:sticky;top:0;z-index:4;display:flow-root;flex:0 0 100%;min-width:0;
margin-block:-8px 12px;padding-block:8px;background:var(--bg,Canvas)}
.page-top>.page-status{position:relative;top:auto;z-index:auto;padding-block:0;margin:0}
.page-top .page-status>[data-status-reason]{white-space:normal;overflow-wrap:anywhere;min-width:0}
@media (max-width:640px){
 .page-top{display:contents}
 .page-top>:is(.page-heading,.page-title){position:sticky;top:8px;z-index:4;flex:0 0 100%;min-width:0;
 background:var(--bg,Canvas);box-shadow:0 -8px var(--bg,Canvas)}
 .page-top>[data-page-actions-beside]{z-index:5}
 .page-top>.page-status{margin-bottom:20px;flex-basis:100%}
}
"""

OWNER_STYLE = """<style>
.page-owner{display:flex;align-items:center;gap:8px;min-width:0;font:600 14px/1.4 system-ui,sans-serif}
.page-owner-name{min-width:0;overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
.page-owner button{display:grid;place-items:center;flex:none;width:36px;height:36px;min-height:36px;
margin:0;padding:7px;background:var(--card,#1a1a19);color:var(--ink-2,#c3c2b7);border:1px solid var(--line,#34332f);border-radius:8px;cursor:pointer}
.page-owner svg{width:18px;height:18px}
[data-page-actions]{position:relative;flex:0 0 100%;display:flex;
justify-content:flex-end;align-items:flex-start;gap:8px;max-width:100%;margin-bottom:8px;color:var(--ink,CanvasText)}
[data-page-actions][data-page-actions-beside]{height:0;margin-bottom:0}
[data-page-actions]>*{background:var(--bg,Canvas);box-shadow:0 0 0 4px var(--bg,Canvas)}
[data-page-window-actions]{position:fixed;margin:0;pointer-events:none}
[data-page-window-actions]>*{background:none;box-shadow:none;pointer-events:auto}
</style>"""

PAGE_TOP_SCRIPT = """<script>
function pageActionsArea(){
 return document.querySelector('[data-page-actions]:not([data-page-window-actions])');
}
// The controls can extend below the zero-height action area.
function pageActionsBox(area){
 const home=area.getBoundingClientRect();
 let left=home.right,bottom=home.top;
 for(const control of area.children){
  const box=control.getBoundingClientRect();
  left=Math.min(left,box.left);bottom=Math.max(bottom,box.bottom);
 }
 return {top:home.top,left,right:home.right,bottom,width:home.right-left,height:bottom-home.top};
}
function stuckPageActionsBottom(){
 const padding=getComputedStyle(document.documentElement).getPropertyValue('--page-top-height');
 return parseFloat(padding) || 0;
}
// Keep the controls above the title when they cannot fit beside it.
function measurePageActions(){
 const root=document.documentElement, top=document.querySelector('.page-top');
 if(!top) return;
 const home=pageActionsArea(), heading=top.querySelector('.page-heading,.page-title');
 const set=(target,name,pixels)=>{
  if(target.style.getPropertyValue(name)!==pixels+'px') target.style.setProperty(name,pixels+'px');
 };
 if(home && heading){
  const title=heading.querySelector(':scope>h1'), box=pageActionsBox(home);
  let beside=box.width>0;
  if(title && beside){
   const style=title.getAttribute('style');
   title.style.cssText+=';flex:none;width:max-content';
   beside=title.getBoundingClientRect().width+box.width+12<=heading.clientWidth;
   if(style===null) title.removeAttribute('style'); else title.setAttribute('style',style);
  }
  home.toggleAttribute('data-page-actions-beside',beside);
  set(top,'--page-controls-height',box.height);
  set(top,'--page-actions-reserve',beside ? box.width+12 : 0);
 }
 const phone=matchMedia('(max-width:640px)').matches;
 const frozen=phone ? heading : top;
 const height=frozen ? frozen.getBoundingClientRect().height+parseFloat(getComputedStyle(frozen).top) : 0;
 set(root,'--page-top-height',height);
 const panel=top.parentElement;
 if(panel.id==='panel') set(panel,'scroll-padding-top',height+parseFloat(getComputedStyle(panel).paddingTop));
}
document.addEventListener('DOMContentLoaded',()=>{
 const top=document.querySelector('.page-top');
 if(!top) return;
 const measure=()=>{
  measurePageActions();
  dispatchEvent(new Event('page-top-resize'));
 };
 const resize=new ResizeObserver(measure);
 resize.observe(top);
 for(const child of top.children) resize.observe(child);
 const title=top.querySelector('.page-heading>h1');
 if(title) resize.observe(title);
 const home=pageActionsArea();
 if(home) for(const control of home.children) resize.observe(control);
 addEventListener('resize',measure);
 measure();
},{once:true});
</script>"""

# A modal window keeps a copy of the action area in view.
# Keep the parts of the window below the copy where they meet horizontally.
# The screenshot address names the open window.
ACTIONS_SCRIPT = """<script>
(()=>{
 const root=document.documentElement, windows=[];
 // A page action button opens its dialog. When the dialog closes, focus goes back to the button.
 // A press on the copy inside the open dialog moves the focus to the first control of the dialog.
 document.addEventListener('click',event=>{
  const button=event.target instanceof Element ? event.target.closest('[data-page-action]') : null;
  const dialog=button && document.getElementById(button.getAttribute('aria-controls'));
  if(!(dialog instanceof HTMLDialogElement)) return;
  if(dialog.open){
   const controls=dialog.querySelectorAll('button,[href],input,select,textarea,[tabindex]:not([tabindex="-1"])');
   const first=[...controls].find(control=>!control.closest('[data-page-window-actions]') && !control.disabled);
   (first ?? dialog).focus({preventScroll:true});
   return;
  }
  bindConsoleDialog(dialog,()=>dialog.close());
  dialog.addEventListener('close',()=>button.focus({preventScroll:true}),{once:true});
  dialog.showModal();
 });
 // A scroll does not change the left and right edges, so it only moves the copy and the value (measure=false).
 function place(measure=true){
  if(!windows.length) return;
  const home=pageActionsArea();
  if(!home) return;
  const box=home.getBoundingClientRect(), area=pageActionsBox(home);
  const top=Math.max(box.top,8);
  for(const entry of windows){
   const {dialog,copy}=entry;
   Object.assign(copy.style,{top:top+'px',left:box.left+'px',width:box.width+'px'});
   if(measure){
    // The window gets the value only where its parts meet the controls from left to right.
    const meets=()=>[...dialog.children].some(part=>{
     const edges=part.getBoundingClientRect();
     return part!==copy && edges.width>0 && edges.left<area.right && edges.right>area.left;
    });
    // The value only makes parts narrower, because the zoom image follows its height limit.
    // Thus a window that meets with the value also meets without it.
    // Remove the value only when the window does not meet with it, so a measure keeps the scroll of the window.
    entry.meets=meets() || (dialog.style.getPropertyValue('--page-window-top')!==''
     && (dialog.style.removeProperty('--page-window-top'),meets()));
   }
   const value=entry.meets ? (top+area.height)+'px' : '';
   if(dialog.style.getPropertyValue('--page-window-top')!==value) dialog.style.setProperty('--page-window-top',value);
  }
 }
 document.addEventListener('beforetoggle',event=>{
  const dialog=event.target, home=pageActionsArea();
  if(!(dialog instanceof HTMLDialogElement) || !home) return;
  const index=windows.findIndex(entry=>entry.dialog===dialog);
  if(event.newState==='open'){
   if(index>=0) return;
   const copy=home.cloneNode(true);
   copy.toggleAttribute('data-page-window-actions',true);
   copy.querySelectorAll('[id]').forEach(node=>node.removeAttribute('id'));
   windows.push({dialog,copy});
   // The copy comes last, so the window keeps its own first focus.
   dialog.append(copy);
   // The window has its box only after it opens. The measure runs before the browser shows it.
   queueMicrotask(place);
  }else if(index>=0){
   windows.splice(index,1)[0].copy.remove();
   dialog.style.removeProperty('--page-window-top');
   place();
  }
 },true);
 // The edges change only when a window opens or closes, the view or the area changes size, or a picture loads.
 // The width of each window follows only these, so no observer of the window is necessary.
 addEventListener('resize',()=>place());
 addEventListener('scroll',()=>place(false),{passive:true});
 // A picture in a window gets its width when it loads.
 document.addEventListener('load',()=>place(),true);
 window.pageCaptureWindows=()=>windows.map(entry=>entry.dialog);
 addEventListener('page-top-resize',()=>place());
})();
</script>"""


PAGE_SCRIPT_ERRORS = r"""<script>(() => {
 const errors = [];
 window.consoleScriptErrors = errors;
 const clip = (value, length) => value.match(new RegExp('^.{0,' + length + '}', 'su'))[0];
 function remember(message, source = '', line = 0, column = 0) {
  errors.push({message: clip(message.trim() || 'Script error', 512), source: clip(source, 2048),
               line, column, at: new Date().toISOString()});
  if (errors.length > 20) errors.shift();
 }
 window.addEventListener('error', event => {
  if (event instanceof ErrorEvent) remember(event.message, event.filename, event.lineno, event.colno);
 });
 window.addEventListener('unhandledrejection', event => {
  const reason = event.reason;
  remember(reason instanceof Error ? reason.message :
           typeof reason === 'string' ? reason : 'Unhandled promise rejection');
 });
})();</script>"""


def icon_svg(name: str) -> str:
    """Read a vendored Lucide icon without a path outside the icon folder."""
    if not re.fullmatch(r"[a-z][a-z-]*", name):
        raise ValueError(f"unsupported console icon: {name}")
    source = (ICONS / f"{name}.svg").read_text(encoding="utf-8")
    return source[source.index("<svg"):].replace("<svg", '<svg aria-hidden="true" focusable="false"', 1)


def title(text: str, page: str, *, status_companion: str = "") -> str:
    """Build the title and refresh status with an optional control."""
    settings = conf.read_or_repository("console")
    status_page = "list" if page == "studio" else page
    options = {"roundTripLimit": settings.number("status.round_trip_limit_seconds"),
               "renderLimit": settings.number("status.render_limit_seconds"),
               "readingDelay": settings.number("status.reading_delay_seconds"),
               "ageLimit": settings.number(f"status.{status_page}.age_limit_seconds"), "zone": str(user_zone())}
    icons = ''.join(f'<span data-status-icon="{state}"' + ('' if state == 'Reading' else ' hidden')
                    + '>' + icon_svg(icon) + '</span>' for state, icon in (
                        ('Live', 'radio'), ('Reading', 'loader-circle'), ('Late', 'clock-alert'),
                        ('Failed', 'triangle-alert'), ('Paused', 'circle-pause')))
    heading = f'<h1 class="page-title">{html.escape(text)}</h1>'
    return (PAGE_TOP + heading
            + '<p class="page-status" data-page-status data-state="Reading" role="status" aria-live="off" '
            + f'data-status-options="{html.escape(json.dumps(options), quote=True)}" data-page-facts>'
            + '<span class="page-status-state">' + icons + '<span data-status-word>Reading…</span></span>'
            + '<span data-status-age hidden></span><span data-status-trip hidden></span>'
            + '<span data-status-render hidden></span><span data-status-reason hidden></span>'
            + '<span class="page-status-announcement" aria-live="polite" data-status-announcement></span></p>'
            + status_companion + '</div>'
            + PAGE_TOP_SCRIPT + HEADING_MEASURE)


def rendered(content: bytes, started: float, read_at: float) -> bytes:
    """Attach the measured server build time and the data read time."""
    facts = f'data-page-facts data-read-at="{read_at:.6f}" data-render-seconds="{time.perf_counter() - started:.6f}"'
    return content.replace(b'data-page-facts', facts.encode(), 1)


def action_failure(notice: str | None, message: str = "") -> str:
    identity = f' id="{html.escape(notice, quote=True)}"' if notice else ""
    hidden = " hidden" if not message else ""
    return f'<p class="action-failure"{identity} role="alert"{hidden}>{html.escape(message)}</p>'


def with_version_notice(content: bytes, endpoint: str) -> bytes:
    """Place the notice above all console page frames."""
    notice = ('<section class="version-notice" aria-labelledby="version-notice-title" hidden>'
              + '<header><h2 id="version-notice-title">New version loaded</h2>'
              + '<button type="submit" form="version-clear" name="clear" value="all">Clear all</button></header>'
              + f'<form id="version-clear" action="{html.escape(endpoint, quote=True)}" method="post">'
              + action_failure("version-clear-failure") + '<ul></ul></form></section>')
    return (content.replace(b"</head>", (_VERSION_STYLE + "</head>").encode(), 1)
            .replace(b'<main class="workspace">', ('<main class="workspace">' + notice).encode(), 1)
            .replace(b"</body>", ("<script>" + _VERSION_SCRIPT + "</script></body>").encode(), 1))


_VERSION_STYLE = '<style>' + console_theme.TOKENS.replace(':root', '.workspace:has(>.version-notice:not([hidden]))') + '''
.workspace:has(>.version-notice:not([hidden])){background:var(--bg)}
.version-notice{flex:none;margin:16px auto 0;width:min(1060px,calc(100% - 48px));max-height:45dvh;overflow:auto;
border:1px solid var(--line);border-inline-start:3px solid var(--accent);border-radius:12px;
background:var(--card);color:var(--ink);padding:6px 16px;font:15px/1.45 system-ui,sans-serif}
.version-notice header,.version-notice li{display:flex;align-items:center;gap:16px;padding-block:4px}
.version-notice h2{margin:0;font-size:16px;font-weight:650}
.version-notice button{margin-inline-start:auto;flex:none;padding:5px 12px;border-radius:8px;
background:var(--card);color:var(--ink);border:1px solid var(--line);font:13px/18px system-ui,sans-serif;cursor:pointer}
.version-notice button:hover{background:var(--hover)}
.version-notice ul{list-style:none;padding:0;margin:0}
.version-notice li{border-top:1px solid var(--line);color:var(--ink-2)}
.version-notice li span{min-width:0;overflow-wrap:anywhere}
.version-notice a{flex:none;color:var(--accent);font-weight:600;text-underline-offset:3px}
.version-notice a[aria-expanded=true]{color:var(--ink)}
.version-notice [role=alert]{color:var(--error)}
.frame-area > iframe[data-version-card]{z-index:8;background:transparent}
@media(max-width:480px){.version-notice{width:calc(100% - 24px);padding-inline:10px}
.version-notice li,.version-notice header{gap:8px}.version-notice button{min-height:40px}}
</style>'''

_VERSION_SCRIPT = r'''(() => {
 const notice=document.querySelector('.version-notice'),form=notice.querySelector('form');
 const rows=form.querySelector('ul'),failure=form.querySelector('[role=alert]');
 const frames=document.querySelector('.frame-area'),shell=document.querySelector('#console-shell');
 const listDrafts=new Map();
 let current,visible='',reading=false,clearing=false,card,selected='',opener='',requested='',edit=0;
 let refreshPending=false;
 const itemLink=key=>rows.querySelector('a[data-version-item="'+CSS.escape(key)+'"]');
 const itemURL=key=>new URL('/console/studio.html?'+new URLSearchParams({item:key,reveal:'1'}),location.href);
 const cardBusy=()=>card?.contentDocument?.versionListBusy?.();
 function selectItem(key){
  if(key===selected) return;
  itemLink(selected)?.setAttribute('aria-expanded','false');
  selected=key;
  itemLink(selected)?.setAttribute('aria-expanded','true');
 }
 function closeCard(){
  card?.remove();card=null;
  requested='';
  selectItem('');
  itemLink(opener)?.focus({preventScroll:true});
  opener='';
 }
 function render(data){
  current=data;
  const signature=JSON.stringify(data.changes);
  const focused=notice.contains(document.activeElement);
  const changed=signature!==visible;
  const position=changed ? [...rows.children].findIndex(row=>row.contains(document.activeElement)) : -1;
  if(changed){
   visible=signature;
   renderRows(data.changes);
  }
  notice.hidden=!data.changes.length && failure.hidden;
  if(focused && position>=0){
   const target=rows.children[Math.min(position,rows.children.length-1)]?.querySelector('button');
   (target || document.querySelector('.nav-entry[aria-current], [data-console-page]:not([hidden])'))
    ?.focus({preventScroll:true});
  }else if(focused && notice.hidden) document.querySelector('.nav-entry[aria-current]')?.focus({preventScroll:true});
 }
 function renderRows(changes){
  rows.replaceChildren(...changes.map(change=>{
   const row=document.createElement('li'),link=document.createElement('a');
   const title=document.createElement('span'),button=document.createElement('button');
   link.href=itemURL(change.key);
   link.textContent='#'+change.number;
   link.dataset.versionItem=change.key;
   link.setAttribute('aria-haspopup','dialog');
   link.setAttribute('aria-expanded',String(selected===change.key));
   title.textContent=change.title;
   button.type='submit';button.name='clear';button.value=String(change.number);button.textContent='Clear';
   button.setAttribute('aria-label','Clear #'+change.number);
   row.append(link,title,button);
   return row;
  }));
 }
 function reportFailure(message){
  showActionFailure(failure,message);
  notice.hidden=false;
 }
 async function refresh(){
  if(document.visibilityState!=='visible') return;
  if(reading){refreshPending=true;return;}
  if(clearing) return;
  refreshPending=false;
  const started=edit;
  reading=true;
  try{
   const response=await fetch(form.action,{cache:'no-store'});
   if(response.ok){
    const data=await response.json();
    if(started===edit) render(data);
   }
  }catch(_){}finally{
   reading=false;
   if(refreshPending) void refresh();
  }
 }
 form.addEventListener('submit',async event=>{
  event.preventDefault();
  if(clearing || !current) return;
  clearing=true;
  edit++;
  showActionFailure(failure);
  try{
   const {revision,token}=current,clear=event.submitter.value;
   const response=await fetch(form.action,{method:'POST',body:new URLSearchParams({revision,token,clear})});
   const data=await response.json();
   if(!response.ok) throw new Error(data.reason || 'The change could not clear. Try again.');
   render(data);
  }catch(error){
   reportFailure(error instanceof SyntaxError ? 'The change could not clear. Try again.' : error.message);
  }finally{
   clearing=false;
   if(refreshPending && !reading) void refresh();
  }
 });
 function openCard(key){
  if(cardBusy() || key===requested) return false;
  if(!card){
   const frame=card=document.createElement('iframe');frame.title='List item';frame.dataset.versionCard='';
   frame.listDrafts=listDrafts;
   frame.addEventListener('version-card-closed',()=>{if(card===frame) closeCard();});
   frame.addEventListener('version-card-item',event=>{
    if(card===frame && (!event.detail || event.detail===requested)) selectItem(event.detail);
   });
   frame.addEventListener('version-card-target',event=>{
    if(card===frame) openCard(event.detail);
   });
   frame.addEventListener('load',()=>{
    if(card!==frame || frame.contentDocument?.versionListBusy) return;
    closeCard();
    reportFailure('The List item could not open. Try again.');
   });
  }
  requested=key;
  selectItem('');
  const url=itemURL(key);
  url.searchParams.set('version-card','1');
  card.src=url;
  if(!card.isConnected) frames.append(card);
  return true;
 }
 rows.addEventListener('click',event=>{
  const link=event.target.closest('a');
  if(!link || event.button!==0 || event.metaKey || event.ctrlKey || event.shiftKey || event.altKey) return;
  event.preventDefault();
  const key=link.dataset.versionItem;
  if(openCard(key)) opener=key;
 });
 document.addEventListener('keydown',event=>{
  if(event.key==='Escape' && card && !event.defaultPrevented){event.preventDefault();if(!cardBusy()) closeCard();}
 });
 document.addEventListener('visibilitychange',refresh);
 window.addEventListener('focus',refresh);
 setInterval(refresh,Number(shell.dataset.refreshSeconds)*1000);
 void refresh();
})();'''


ACTION_STATUS_SCRIPT = r'''function showActionFailure(status,message=''){
 if(status.textContent!==message) status.textContent=message;
 status.hidden=!message;
}
'''


def template(source: str, text: str, page: str) -> str:
    """Fill the shared title, style and script in a static page template."""
    return (source.replace("__PAGE_FRAME_STYLE__", STYLE).replace("__PAGE_TITLE__", title(text, page))
            .replace("__PAGE_REFRESH_SCRIPT__", REFRESH_SCRIPT)
            .replace("__ACTION_STATUS_SCRIPT__", ACTION_STATUS_SCRIPT)
            .replace("__PAGE_SETTING_CONTROLS__", setting_controls.ASSETS))


CONSOLE_READY_SCRIPT = """(() => {
 const ready = () => window.frameElement?.dispatchEvent(new Event('console-document-ready'));
 document.addEventListener('DOMContentLoaded', ready, {once:true});
 addEventListener('pageshow', event => { if (event.persisted) ready(); });
})();"""


REFRESH_SCRIPT = r'''function pageRefreshFacts(page=document){
 const line=page.querySelector('[data-page-status]');
 if(!line || !line.dataset.readAt) throw new Error('The page has no data time.');
 return {readAt:Number(line.dataset.readAt),renderSeconds:Number(line.dataset.renderSeconds),
  renderMedian:line.dataset.renderMedian,renderCount:line.dataset.renderCount,failure:line.dataset.readError};
}
function restoreFocusAfterRefresh(){
 const {id,selectionStart,selectionEnd,selectionDirection}=document.activeElement || {};
 return ()=>{
  if(!id) return;
  const field=document.getElementById(id);
  field?.focus({preventScroll:true});
  if(typeof field?.setSelectionRange==='function' && typeof selectionStart==='number' && typeof selectionEnd==='number'){
   field.setSelectionRange(selectionStart,selectionEnd,selectionDirection);
  }
 };
}
function createPageRefresh(load,seconds=()=>0,hold=()=>'',initial){
 const line=document.querySelector('[data-page-status]');
 const options=line ? JSON.parse(line.dataset.statusOptions) : {};
 const hidden=()=>document.visibilityState!=='visible' || window.frameElement?.hidden===true;
 const frame=()=>new Promise(resolve=>requestAnimationFrame(()=>requestAnimationFrame(resolve)));
 let last=null,failure='',reading=false,busy='';
 let request=0,active=false,started=0,pending=null,timer,clock,delay;
 let trip=null,state='',nextAt=0;
 const duration=value=>Number(value)<10 ? Number(value).toFixed(2) : Number(value).toFixed(0);
 const held=()=>hidden() ? 'This page is hidden.' : hold();
 function draw(){
  if(!line) return;
  const reason=held(),age=last ? Math.max(0,Math.floor(Date.now()/1000-last.readAt)) : 0;
  // An on-demand page can report a server answer separately from the data time.
  const unanswered=last ? Math.max(0,Math.floor(Date.now()/1000-(last.answeredAt ?? last.readAt))) : 0;
  const next=reason ? 'Paused' : failure ? 'Failed' : last && unanswered>options.ageLimit ? 'Late' : busy || last?.busy ? 'Paused' : reading || !last ? 'Reading' : 'Live';
  line.dataset.state=next;
  line.querySelectorAll('[data-status-icon]').forEach(icon=>icon.hidden=icon.dataset.statusIcon!==next);
  line.querySelector('[data-status-word]').textContent=next==='Reading' ? 'Reading…' : next;
  if(next!==state){line.querySelector('[data-status-announcement]').textContent=next;state=next;}
  const part=(key,text)=>{const node=line.querySelector('[data-status-'+key+']');node.hidden=!text;node.textContent=text;return node;};
  part('age',last ? age<60 ? age+' s ago' : Math.floor(age/60)+' min ago' : '');
  const why=next==='Paused' ? reason || busy || last?.busy : next==='Failed' ? failure : next==='Late' ? 'The feed has stopped.' : '';
  part('reason',why);
  const timings=last && !why;
  const round=part('trip',timings && trip!==null ? 'round trip '+duration(trip)+' s' : '');
  round.classList.toggle('page-status-slow',trip>options.roundTripLimit);
  const render=part('render',timings ? 'render '+duration(last.renderSeconds)+' s' : '');
  render.classList.toggle('page-status-slow',last?.renderSeconds>options.renderLimit);
  render.title=last?.renderMedian ? 'Median '+duration(last.renderMedian)+' s of the last '+last.renderCount+' renders.' : '';
 }
 function failed(error,own){if(own===request){failure=error.message || 'The read failed.';reading=false;draw();}}
 async function present(value,began,own,initial=false){
  try{
  if(!Number.isFinite(value.readAt) || !Number.isFinite(value.renderSeconds)) throw new Error('The data has no render time.');
  if(initial){last=value;if(line) line.dataset.renderSeconds=value.renderSeconds;failure=value.failure || '';draw();}
  await frame();if(own!==request) return;
  if(held()){pending={value,began,own};draw();return;}
  last=value;if(line) line.dataset.renderSeconds=value.renderSeconds;
  trip=(performance.now()-began)/1000;failure=value.failure || '';reading=false;pending=null;draw();
  }catch(error){failed(error,own);}
 }
 async function refresh(supersede=false){
  if(hidden()){draw();return;}
  if(active && !supersede) return;
  const own=++request,began=performance.now();active=true;started=began;
  clearTimeout(delay);if(!last) reading=true;
  delay=setTimeout(()=>{if(own===request){reading=true;draw();}},options.readingDelay*1000);
  draw();
  try{
   const value=await load(supersede,()=>own===request);
   void window.pageSaveReports?.flush();
   if(own===request && value) await present(value,began,own);
  }catch(error){failed(error,own);}
  finally{if(own===request){active=false;clearTimeout(delay);reading=false;draw();}}
 }
 function abandon(){
  request++;active=false;clearTimeout(delay);reading=false;pending=null;draw();
 }
 function setBusy(text){
  busy=text;if(text) failure='';
  if(last) last={...last,busy:text,answeredAt:Date.now()/1000};
  draw();
 }
 function changed(){
  if(pending && !held()){const value=pending;pending=null;void present(value.value,value.began,value.own);}
  draw();
 }
 function restart(){
  clearInterval(timer);clearInterval(clock);
  const period=Number(seconds());nextAt=performance.now()+period*1000;
  clock=setInterval(changed,1000);
  if(!hidden() && period>0) timer=setInterval(()=>{
   if(performance.now()>=nextAt){nextAt=performance.now()+period*1000;void refresh();}
  },period*1000);
  draw();
 }
 document.addEventListener('visibilitychange',()=>{restart();void refresh(true);});
 window.addEventListener('message',event=>{
  if(event.source===parent && event.origin===location.origin && event.data==='console-shown'){
   restart();void refresh(true);
  }
 });
 restart();
 const first=initial || (line?.dataset.readAt ? pageRefreshFacts() : null);
 if(first){const navigation=performance.getEntriesByType('navigation')[0];
  void present(first,navigation?.requestStart || started,request,true);}
 return {restart,refresh,changed,abandon,setBusy};
}
'''

CODE_BLOCK = re.compile(r"(?m)^[ \t]*```[^`\n]*\n([\s\S]*?)\n[ \t]*```[ \t]*(?=\n|$)"
                        + r"|^[ \t]*`([^`\n]+)`[ \t]*(?=\n|$)")


def code_block_html(block: re.Match[str]) -> str:
    """Build a code block with the shared copy button."""
    text = block[1] if block[1] is not None else block[2]
    return copy_code_block(text)


def copy_code_block(text: str) -> str:
    """Show plain text with the shared copy button."""
    return ('<div class="code-block"><pre><code>' + html.escape(text)
            + '</code></pre>' + COPY_BUTTON + '</div>')


def render_code_blocks(text: str, render_text: Callable[[str], str]) -> str:
    """Render code blocks and pass the text between them to the caller's renderer."""
    content: list[str] = []
    start = 0
    for block in CODE_BLOCK.finditer(text):
        before = text[start:block.start()]
        if before.strip():
            content.append(render_text(before))
        content.append(code_block_html(block))
        start = block.end()
    after = text[start:]
    if after.strip() or not content:
        content.append(render_text(after))
    return "".join(content)


BUTTON_STATES = '''
:where(button[aria-pressed=true]){--button-hover-tint:rgb(0 0 0 / 24%)}
:where(:is(button:enabled,summary,th[aria-sort][tabindex="0"]):not([aria-disabled=true]):hover,
label:hover>input:enabled+[data-button-face],tr[aria-expanded]:not([aria-disabled=true]):hover>:is(th,td)){
box-shadow:inset 0 0 0 1px color-mix(in srgb,currentColor 75%,transparent),
inset 0 0 0 100vmax var(--button-hover-tint,rgb(255 255 255 / 28%))}
:where(:is(button:enabled,summary,th[aria-sort][tabindex="0"]):not([aria-disabled=true]):active,
label:active>input:enabled+[data-button-face],tr[aria-expanded]:not([aria-disabled=true]):active>:is(th,td)){
box-shadow:inset 0 0 0 2px currentColor,
inset 0 0 0 100vmax light-dark(rgb(0 0 0 / 32%),rgb(0 0 0 / 64%))}
'''

# The title, status and content share one centered column and page background.
# A text page keeps a 1124 px column; a page whose main has the page-wide class uses the pane width.
# The heading row with its title also sets the column, so the action area script measures the final width.
# A page that measures its layout uses the desktop gutter.
STYLE = (BUTTON_STATES
         + ':root{scrollbar-gutter:stable;scrollbar-color:var(--ink-3,CanvasText) var(--bg,Canvas)}'
         + 'body{background:var(--bg,Canvas);color:var(--ink,CanvasText)}'
         + 'main{box-sizing:border-box;margin:0 auto;padding:32px 32px 64px}'
         + '.page-title{font:700 26px/1.25 system-ui,sans-serif;letter-spacing:normal;margin:0 0 8px;color:var(--ink,CanvasText)}'
         + '@media (max-width:560px){:root:not(.layout-measuring) main{padding:24px 16px 48px}}'
         + r'''
.page-status{display:flex;align-items:center;flex-wrap:wrap;gap:6px 0;font:14px/1.5 system-ui,sans-serif;
color:var(--ink-2);margin:0 0 20px;min-height:21px;background:var(--bg,Canvas)}
.action-failure{color:var(--error);white-space:pre-line;overflow-wrap:anywhere}
[data-send-held],[data-record-motion]:has([data-send-held]){display:none!important}
.page-status>[hidden],.page-status [hidden]{display:none!important}
.page-status>span:not(.page-status-announcement){white-space:nowrap;display:inline-flex;align-items:center;gap:6px}
.page-status>span:not(:first-child):not(.page-status-announcement)::before{content:'·';margin:0 10px;color:var(--ink-3)}
.page-status svg{display:block;width:16px;height:16px;flex:none}
.page-status-state{font-weight:600;color:var(--room)}
.page-status[data-state=Reading] .page-status-state{color:var(--accent)}
.page-status[data-state=Late] .page-status-state,.page-status-slow{color:var(--warning)}
.page-status[data-state=Failed] .page-status-state{color:var(--error)}
.page-status[data-state=Paused] .page-status-state{color:var(--ink-3)}
.page-status-announcement{position:absolute;width:1px;height:1px;overflow:hidden;clip-path:inset(50%)}
[data-status-icon=Reading] svg{animation:page-status-turn 1s linear infinite}
@keyframes page-status-turn{to{transform:rotate(360deg)}}
@media(prefers-reduced-motion:reduce){[data-status-icon=Reading] svg{animation:none}}
.review-actions{display:flex;align-items:flex-end;gap:26px;flex-wrap:wrap}
.review-action-group>span{display:block;font-size:11px;color:var(--ink-3);text-transform:uppercase;margin-bottom:5px}
.review-action-group>div{display:flex;gap:8px;flex-wrap:wrap}
.review-actions label.action-select{display:inline-flex;align-items:center;gap:8px;margin:0;font:inherit;max-width:100%}
.action-select select{box-sizing:border-box;min-height:44px;max-width:min(23ch,65vw);padding:6px 10px;
border:1px solid var(--line);border-radius:8px;background:var(--card);color:var(--ink);font:inherit}
@supports (appearance:base-select){
.action-select select,.action-select select::picker(select){appearance:base-select}
.action-select select::picker(select){max-height:20rem;overflow:auto;padding:4px;border:1px solid var(--line);
border-radius:8px;background:var(--card);color:var(--ink)}
.action-select option{padding:5px 10px;border-radius:4px}
.action-select option:hover{background:var(--bg)}
}
.review-action-group+.review-action-group{padding-left:26px;border-left:1px solid var(--line)}
@media(max-width:960px){.review-action-group+.review-action-group{padding-left:0;border:0}}
@media(max-width:560px){.review-actions{flex-direction:column;align-items:flex-start;flex-wrap:nowrap}}
''' + HEADING_STYLE + PAGE_TOP_STYLE)

class VerdictAction(StrEnum):
    WORKS = "works"
    NOT_FIXED = "not works"


class VerdictItemType(StrEnum):
    CHANGE = "outcome"
    LIST_REPAIR = "action"


NEGATIVE_VERDICT_LABELS = {
    VerdictItemType.CHANGE: "Does not work",
    VerdictItemType.LIST_REPAIR: "Not fixed",
}


def verdict_button(item_type: VerdictItemType, action: VerdictAction, *,
                   primary: bool = False, selected: bool = False) -> str:
    """Render the verdict for a change or a List repair."""
    label = "Works" if action is VerdictAction.WORKS else NEGATIVE_VERDICT_LABELS[item_type]
    pressed = 'aria-pressed="true" ' if selected else ""
    style = ' class="primary"' if primary else ""
    disabled = ' disabled' if item_type is VerdictItemType.LIST_REPAIR and action is VerdictAction.NOT_FIXED else ""
    return f'<button {pressed}name="{item_type}" value="{action}"{style}{disabled}>{label}</button>'


def console_dialog(dialog_id: str, title_id: str, title: str, body: str, *,
                   before_body: str = '', footer: str = '', form: bool = False, body_class: str = '') -> str:
    """Render a console dialog with its shared assets."""
    wrapper = 'form' if form else 'div'
    markup = (f'<dialog id="{dialog_id}" aria-labelledby="{title_id}" data-console-dialog>'
              f'<{wrapper} class="console-dialog-frame"><header><h2 id="{title_id}">{title}</h2>'
              '<button type="button" data-close aria-label="Close">×</button></header>'
              f'{before_body}'
              f'<div class="console-dialog-body{(" " + body_class) if body_class else ""}">'
              f'{body}</div>{footer}</{wrapper}></dialog>')
    return CONSOLE_DIALOG_ASSETS + markup


CONSOLE_DIALOG_STYLE = '''
[data-console-dialog] {
 position: fixed; inset: 0; box-sizing: border-box; margin: auto; padding: 0;
 width: min(560px, calc(100vw - 32px)); max-width: none;
 max-height: calc(100dvh - 2 * max(16px, var(--page-window-top, 16px)));
 color: var(--ink, #f0efec); background: var(--card, #1a1a19); border: 1px solid var(--line, #34332f);
 border-radius: 12px; box-shadow: 0 20px 60px #0006; overflow: hidden;
 font: 15px/1.45 system-ui, sans-serif;
}
[data-console-dialog] *, [data-console-dialog] *::before, [data-console-dialog] *::after { box-sizing: border-box; }
[data-console-dialog] [hidden] { display: none; }
[data-console-dialog]::backdrop { background: #0009; }
.console-dialog-frame { display: grid; grid-template-rows: auto minmax(0, 1fr) auto; margin: 0;
 max-height: calc(100dvh - 2px - 2 * max(16px, var(--page-window-top, 16px))); }
.console-dialog-frame > :is(header, footer) { padding-inline: 24px; }
.console-dialog-frame > header {
 display: flex; align-items: center; justify-content: space-between; gap: 8px; padding-block: 20px 16px;
}
.console-dialog-frame > header h2 { margin: 0; font-size: 22px; line-height: 1.2; }
.console-dialog-frame > header [data-close] {
 flex: none; min-height: 30px; margin: 0; padding: 0; cursor: pointer;
 border: 0; border-radius: 6px; background: transparent; width: 30px; height: 30px;
 color: var(--ink-2, #c3c2b7); font-size: 22px; line-height: 1;
}
.console-dialog-body {
 min-width: 0; padding: 4px 24px 20px; overflow-y: auto; overscroll-behavior: contain;
 scrollbar-width: thin; scrollbar-color: var(--ink-3, #9a988f) var(--card, #1a1a19);
}
@media (max-width: 480px) {
 .console-dialog-frame > :is(header, footer), .console-dialog-body { padding-inline: 16px; }
 .console-dialog-frame > header { padding-block: 14px 12px; }
}
'''


CONSOLE_DIALOG_SCRIPT = '''
// A dialog takes one binding. A second call for the same dialog does nothing.
function bindConsoleDialog(dialog,close){
 if(dialog.dataset.consoleDialogBound) return;
 dialog.dataset.consoleDialogBound='true';
 dialog.querySelector('[data-close]').addEventListener('click',()=>close());
 dialog.addEventListener('cancel',event=>{event.preventDefault();close();});
 let pressedBackdrop=false;
 dialog.addEventListener('pointerdown',event=>{pressedBackdrop=event.target===dialog;});
 dialog.addEventListener('click',event=>{
  if(pressedBackdrop && event.target===dialog) close();
  pressedBackdrop=false;
 });
}
'''


CONSOLE_DIALOG_ASSETS = f'<style>{CONSOLE_DIALOG_STYLE}</style><script>{CONSOLE_DIALOG_SCRIPT}</script>'


def review_action_groups(closing_buttons: str, returning_buttons: str, later_controls: str = "", *,
                         returning_heading_html: str = "") -> str:
    """Render the Review action groups that have controls."""
    groups = (
        ("Closes the item", closing_buttons, ""),
        (returning_heading_html or "The item returns to you", returning_buttons, ""),
        ("Hides it until", later_controls, " review-later"),
    )
    return '<div class="review-actions">' + "".join(
        f'<div class="review-action-group{group_class}"><span>{label}</span>'
        + f'<div>{controls}</div></div>'
        for label, controls, group_class in groups if controls
    ) + '</div>'


def action_select(name: str, label: str, options: str) -> str:
    """Render a select next to the action that uses it."""
    return (f'<label class="action-select">{html.escape(label)}'
            + f'<select name="{html.escape(name, quote=True)}">{options}</select></label>')


COPY_BUTTON = '''<button type="button" data-copy-code aria-label="Copy code" title="Copy">
<svg data-copy-icon width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor"
stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">
<rect width="14" height="14" x="8" y="8" rx="2" ry="2"/>
<path d="M4 16c-1.1 0-2-.9-2-2V4c0-1.1.9-2 2-2h10c1.1 0 2 .9 2 2"/></svg>
<svg data-copied-icon hidden width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor"
stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">
<path d="M20 6 9 17l-5-5"/></svg></button>'''

COPY_STYLE = '''
.code-block{position:relative;margin:16px 0}
.code-block pre{margin:0;padding-right:48px}
.code-block [data-copy-code]{position:absolute;top:6px;right:6px;display:grid;place-items:center;
box-sizing:border-box;width:28px;min-height:28px;height:28px;padding:4px;margin:0;border:0;border-radius:4px;
background:transparent;color:inherit;opacity:.55;cursor:pointer;user-select:none}
.code-block:hover [data-copy-code],.code-block [data-copy-code]:focus-visible{opacity:1}
.code-block [data-copy-code]:focus-visible{background:#8882}
[data-copy-code] [hidden]{display:none}
'''

COPY_SCRIPT = r'''(() => {
const resultMs=2000, states=new WeakMap();
function show(button,copied,failed=false){
 button.setAttribute('aria-label',failed ? 'Copy failed' : 'Copy code');
 button.title=failed ? 'Copy failed' : 'Copy';
 button.querySelector('[data-copy-icon]').toggleAttribute('hidden',copied);
 button.querySelector('[data-copied-icon]').toggleAttribute('hidden',!copied);
}
function copyText(text){
 const active=document.activeElement, selection=getSelection();
 const ranges=selection ? Array.from({length:selection.rangeCount},(_,index)=>selection.getRangeAt(index).cloneRange()) : [];
 const field=active instanceof HTMLInputElement || active instanceof HTMLTextAreaElement ? active : null;
 const start=field?.selectionStart,end=field?.selectionEnd,direction=field?.selectionDirection;
 const area=document.createElement('textarea');area.value=text;area.readOnly=true;area.tabIndex=-1;
 area.setAttribute('aria-hidden','true');area.style.cssText='position:fixed;left:-9999px;top:0;opacity:0';
 document.body.append(area);
 try{area.select();if(!document.execCommand('copy')) throw new Error('Copy failed');}
 finally{
  area.remove();active?.focus({preventScroll:true});
  if(field && start!==null && start!==undefined && end!==null && end!==undefined) field.setSelectionRange(start,end,direction);
  if(selection){selection.removeAllRanges();ranges.forEach(range=>selection.addRange(range));}
 }
}
document.addEventListener('click',async event=>{
 const button=event.target instanceof Element ? event.target.closest('[data-copy-code]') : null;
 if(!button) return;
 const code=button.closest('.code-block')?.querySelector('pre code');
 if(!code) return;
 const state=states.get(button) || {timer:0,request:0};states.set(button,state);
 clearTimeout(state.timer);const request=++state.request;
 let copied=false;
 try{
  if(navigator.clipboard?.writeText) await navigator.clipboard.writeText(code.textContent);
  else copyText(code.textContent);
  copied=true;
 }catch{}
 if(request!==state.request) return;
 show(button,copied,!copied);state.timer=setTimeout(()=>show(button,false),resultMs);
});
})();'''

# A plain click on a data-image-zoom link shows its image over the page; Escape returns focus to that link.
# A click with a modifier key, or any other button, keeps the browser's link action.
# In a data-image-zoom-group, the left and right arrow keys and the arrow buttons show the previous
# and next image, and a badge names the shown image (Before or After for a pair).
# A button's hover tip names its key (the ◀ and ▶ keys on a Mac) and the image it shows.
# A touch screen has no hover, so a tap only moves and never shows a tip that names a key.
# The zoom keeps hrefs, not link nodes, so a page refresh while it is open changes nothing.
ZOOM_STYLE = '''
:root:has([data-image-zoom-dialog][open]){overflow:hidden;scrollbar-gutter:stable}
[data-image-zoom]{cursor:zoom-in}
[data-image-zoom-dialog]{position:fixed;inset:0;box-sizing:border-box;width:100vw;height:100dvh;
max-width:none;max-height:none;margin:0;padding:16px;border:0;background:#000d;outline:none;overflow:hidden}
[data-image-zoom-dialog][open]{display:grid;place-items:center;align-content:center;gap:8px}
[data-image-zoom-dialog] [data-image-zoom-badge]{padding:4px 12px;border-radius:8px;background:#000c;color:#fff;
font:600 14px/20px system-ui,sans-serif}
[data-image-zoom-dialog]:has([data-image-zoom-badge]:not([hidden])) img{max-height:calc(100dvh - 68px)}
[data-image-zoom-dialog]::backdrop{background:transparent}
[data-image-zoom-step]{position:fixed;top:50%;transform:translateY(-50%);width:48px;height:48px;padding:0;
display:grid;place-items:center;border:1px solid #fff4;border-radius:24px;background:#000c;color:#fff;cursor:pointer}
[data-image-zoom-step]:not([disabled]):is(:hover,:focus-visible){background:#222;border-color:#fff8}
[data-image-zoom-step][disabled]{opacity:.3;cursor:default}
[data-image-zoom-step][hidden]{display:none}
[data-image-zoom-step] svg{width:24px;height:24px}
[data-image-zoom-step="-1"]{left:24px}
[data-image-zoom-step="1"]{right:24px}
[data-image-zoom-tip]{position:absolute;top:calc(100% + 10px);padding:7px 11px;border-radius:6px;background:#e8e8e8;
color:#111;font:500 13px/18px system-ui,sans-serif;white-space:nowrap;box-shadow:0 3px 12px #0006;pointer-events:none;
visibility:hidden}
[data-image-zoom-step="-1"] [data-image-zoom-tip]{left:0}
[data-image-zoom-step="1"] [data-image-zoom-tip]{right:0}
[data-image-zoom-step]:not([disabled]):focus-visible [data-image-zoom-tip]{visibility:visible}
@media (hover:hover){[data-image-zoom-step]:not([disabled]):hover [data-image-zoom-tip]{visibility:visible}}
[data-image-zoom-tip] kbd{display:inline-block;min-width:18px;margin:0 2px;padding:0 4px;border:1px solid #999;
border-bottom-width:2px;border-radius:4px;background:#fff;font:700 16px/18px system-ui,sans-serif;text-align:center}
[data-image-zoom-dialog] img{display:block;width:auto;height:auto;max-width:100%;
max-height:calc(100dvh - 2 * max(16px, var(--page-window-top, 16px)));
border:0;border-radius:0;cursor:zoom-out}
'''

ZOOM_SCRIPT = r'''(() => {
const dialog=document.createElement('dialog'), image=document.createElement('img'), badge=document.createElement('div');
dialog.dataset.imageZoomDialog='';dialog.setAttribute('role','dialog');
dialog.setAttribute('aria-modal','true');dialog.tabIndex=-1;
badge.dataset.imageZoomBadge='';badge.setAttribute('aria-live','polite');badge.hidden=true;
const mac=/Mac/.test(navigator.userAgentData?.platform || navigator.platform);
const arrow=paths=>'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 24 24" fill="none" stroke="currentColor" '
 +'stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">'
 +paths.map(path=>'<path d="'+path+'"/>').join('')+'</svg>';
const steps=[[-1,mac ? '◀' : '←','ArrowLeft',['m12 19-7-7 7-7','M19 12H5'],'previous'],
 [1,mac ? '▶' : '→','ArrowRight',['M5 12h14','m12 5 7 7-7 7'],'next']].map(([step,key,shortcut,paths,place])=>{
 const button=document.createElement('button'), tip=document.createElement('span'), kbd=document.createElement('kbd');
 const name=document.createTextNode('');
 button.type='button';button.dataset.imageZoomStep=String(step);button.hidden=true;
 button.setAttribute('aria-keyshortcuts',shortcut);button.innerHTML=arrow(paths);
 kbd.textContent=key;tip.dataset.imageZoomTip='';tip.setAttribute('aria-hidden','true');
 tip.append('Press ',kbd,' to show ',name);button.append(tip);return {step,place,button,name};
});
dialog.append(badge,image,...steps.map(item=>item.button));document.body.append(dialog);
let opener='', shown='', position=[0,0];
const live=href=>[...document.querySelectorAll('a[data-image-zoom]')].find(link=>link.getAttribute('href')===href);
function neighbor(step){
 const current=live(shown), group=current?.closest('[data-image-zoom-group]');
 const links=group ? [...group.querySelectorAll('a[data-image-zoom]')].filter(item=>item.querySelector('img')) : [];
 return {grouped:links.length>1, next:links[links.indexOf(current)+step]};
}
// A page refresh can change the group while the zoom is open, so each move checks the buttons again.
function syncSteps(){
 for(const {step,place,button,name} of steps){
  const {grouped,next}=neighbor(step), text=next?.dataset.imageZoomLabel || 'the '+place+' image';
  button.hidden=!grouped;button.disabled=!next;button.setAttribute('aria-label','Show '+text);name.data=text;
 }
}
function show(link){
 const thumbnail=link.querySelector('img');
 shown=link.getAttribute('href');image.alt=thumbnail.alt;image.src=link.href;
 badge.textContent=link.dataset.imageZoomLabel || '';badge.hidden=!badge.textContent;
 dialog.setAttribute('aria-label',thumbnail.alt || 'Image');
 syncSteps();
}
function move(step){
 const {next}=neighbor(step);
 if(next) show(next);else syncSteps();
 return Boolean(next);
}
function close(){
 if(!dialog.open) return;
 dialog.close();image.removeAttribute('src');
 live(opener)?.focus({preventScroll:true});
 window.scrollTo(...position);opener=shown='';
}
dialog.addEventListener('cancel',event=>{event.preventDefault();close();});
dialog.addEventListener('keydown',event=>{
 if(event.key==='Escape'){event.preventDefault();close();return;}
 const step={ArrowLeft:-1,ArrowRight:1}[event.key];
 if(!step || event.altKey || event.ctrlKey || event.metaKey || event.shiftKey) return;
 if(move(step)) event.preventDefault();
});
// A button that turns off at the end of the group hands focus back to the large view, so the keys keep working.
for(const {step,button} of steps) button.addEventListener('click',()=>{
 move(step);
 if(button.disabled) dialog.focus({preventScroll:true});
});
document.addEventListener('click',event=>{
 if(dialog.open && (event.target===dialog || event.target===image)){close();return;}
 if(event.defaultPrevented || event.button!==0 || event.shiftKey || event.ctrlKey || event.metaKey || event.altKey) return;
 const link=event.target instanceof Element ? event.target.closest('a[data-image-zoom]') : null;
 const thumbnail=link?.querySelector('img');
 if(!thumbnail) return;
 event.preventDefault();position=[window.scrollX,window.scrollY];
 opener=link.getAttribute('href');show(link);
 dialog.showModal();dialog.focus({preventScroll:true});
});
})();'''


# The server holds a marked send for undo_seconds (send_hold.py).
# heldFetch shows a fading Undo toast on the top page or in its open modal dialog.
# Undo throws SendUndone. After the hold, heldFetch returns the response of the real send.
# New item and linked Review callers close their dialogs before the hold and reopen them on Undo or failure.
# The card and dialog scripts share one definition of heldFetch and SendUndone in each frame.
HELD_SEND_STYLE = '''
[data-send-undo-space]{padding-bottom:var(--send-undo-space);scroll-padding-bottom:var(--send-undo-space)}
[data-send-undo-stack]{--undo-gutter:24px;position:fixed;right:var(--undo-gutter);bottom:24px;z-index:2147483647;
display:grid;justify-items:end;gap:8px;margin:0;width:max-content;
max-width:min(var(--undo-width,100%),calc(100% - 2 * var(--undo-gutter)));
max-height:min(calc(100dvh - 48px),max(var(--send-undo-min,0px),
calc(100dvh - var(--send-undo-top,56px) - 72px - 24px)));overflow-y:auto}
@media (max-width:640px){[data-send-undo-stack]{--undo-width:280px}}
@media (max-width:560px){[data-send-undo-stack]{--undo-gutter:16px}}
[data-send-undo]{position:relative;display:flex;align-items:center;gap:16px;padding:10px 10px 12px 16px;
border:1px solid var(--border,#2d3748);border-radius:8px;background:var(--nav,#141b28);color:var(--text,#e4eaf4);
box-shadow:0 4px 16px #0008;font:500 14px/20px system-ui,sans-serif;overflow:hidden;min-width:0}
[data-send-undo][hidden]{display:none}
[data-send-undo] span{min-width:0;overflow-wrap:anywhere}
[data-send-undo] button{flex:none;padding:4px 10px;border:0;border-radius:4px;background:none;color:var(--accent,#c2d4ff);
font:600 14px/20px system-ui,sans-serif;cursor:pointer}
[data-send-undo] button:is(:hover,:focus-visible){background:#fff2}
[data-send-undo-bar]{position:absolute;left:0;right:0;bottom:0;height:3px;background:var(--accent,#c2d4ff);
transform-origin:left}
'''

SEND_UNDO_STACK_SCRIPT = (f'window.getSendUndoStack ||= (() => {{\n'
                          f'const SEND_UNDO_STYLE={json.dumps(HELD_SEND_STYLE)};\n') + r'''
function installSendUndoStyle(doc){
 if(!doc.head || doc.head.querySelector('style[data-send-undo-style]')) return;
 const style=doc.createElement('style');style.dataset.sendUndoStyle='';style.textContent=SEND_UNDO_STYLE;
 doc.head.append(style);
}
function createSendUndoStack(host){
 installSendUndoStyle(host);
 const stack=host.createElement('div');
 stack.dataset.sendUndoStack='';stack.setAttribute('role','status');
 const view=host.defaultView;
 const pages=new Map();
 let pendingMeasure=0;
 const setSpace=(doc,space)=>{
  const root=doc.documentElement;
  if(!root) return;
  if(space && !doc.getElementById('console-shell')){
   installSendUndoStyle(doc);
   const value=space+'px';
   if(root.style.getPropertyValue('--send-undo-space')!==value)
    root.style.setProperty('--send-undo-space',value);
   if(!root.hasAttribute('data-send-undo-space')) root.setAttribute('data-send-undo-space','');
  }else if(root.hasAttribute('data-send-undo-space')){
   root.removeAttribute('data-send-undo-space');
   root.style.removeProperty('--send-undo-space');
  }
 };
 const scheduleMeasure=()=>{
  if(!pendingMeasure && stack.childElementCount) pendingMeasure=view.requestAnimationFrame(measure);
 };
 const frameLoaded=event=>{if(event.target.localName==='iframe') scheduleMeasure();};
 const hasFrame=node=>node.localName==='iframe' || node.querySelector?.('iframe');
 const changed=records=>{
  if(!stack.childElementCount){
   view.cancelAnimationFrame(pendingMeasure);
   size.disconnect();
   for(const stop of pages.values()) stop();
   pages.clear();stack.remove();
   return;
  }
  const modalChanged=records.some(record=>record.attributeName==='open' && record.target.localName==='dialog');
  const moved=!stack.isConnected || modalChanged;
  if(moved) rehome();
  if(moved || records.some(record=>stack.contains(record.target) ||
   (record.type==='attributes' ? hasFrame(record.target)
    : [...record.addedNodes,...record.removedNodes].some(hasFrame)))) scheduleMeasure();
 };
 const watchPage=doc=>{
  const pageView=doc.defaultView;
  const watch=new view.MutationObserver(changed);
  watch.observe(doc,{subtree:true,childList:true,attributes:true,attributeFilter:['open','hidden']});
  doc.addEventListener('load',frameLoaded,true);
  const events=new view.AbortController();
  pageView?.addEventListener('resize',scheduleMeasure,{signal:events.signal});
  pageView?.addEventListener('page-top-resize',scheduleMeasure,{signal:events.signal});
  pages.set(doc,()=>{
   watch.disconnect();events.abort();
   doc.removeEventListener('load',frameLoaded,true);
   setSpace(doc,0);
  });
 };
 const measure=()=>{
  pendingMeasure=0;
  if(!stack.childElementCount) return;
  const current=new Map([[host,{top:0,bottom:view.innerHeight,visible:true}]]);
  let top=Number.NEGATIVE_INFINITY;
  for(const [doc,area] of current){
   for(const frame of doc.querySelectorAll('iframe')){
    const child=frame.contentDocument;
    if(!child) continue;
    const box=frame.getBoundingClientRect(),start=area.top+box.top+frame.clientTop;
    const bottom=Math.min(area.bottom,start+frame.clientHeight);
    const visible=area.visible && box.width>0 && bottom>Math.max(0,start,area.top)
     && doc.defaultView.getComputedStyle(frame).visibility==='visible';
    current.set(child,{top:start,bottom,visible});
   }
   if(!pages.has(doc)) watchPage(doc);
   if(area.visible && doc.documentElement){
    const header=parseFloat(doc.defaultView.getComputedStyle(doc.documentElement)
     .getPropertyValue('--page-top-height'));
    top=Math.max(top,area.top+(Number.isFinite(header) ? header : doc===host ? 56 : 0));
   }
  }
  const limit=Math.max(0,top)+'px';
  if(stack.style.getPropertyValue('--send-undo-top')!==limit)
   stack.style.setProperty('--send-undo-top',limit);
  const minimum=Math.ceil(Math.max(...Array.from(stack.children,toast=>toast.getBoundingClientRect().height)))+'px';
  if(stack.style.getPropertyValue('--send-undo-min')!==minimum)
   stack.style.setProperty('--send-undo-min',minimum);
  const box=stack.getBoundingClientRect();
  for(const [doc,area] of current){
   setSpace(doc,area.visible && box.height ? Math.max(0,area.bottom-box.top) : 0);
  }
  for(const [doc,stop] of pages){
   if(current.has(doc)) continue;
   stop();pages.delete(doc);
  }
 };
 // Move the stack into the open modal so the Undo button stays active.
 const rehome=()=>{
  const place=host.activeElement?.closest('dialog:modal') ||
   [...host.querySelectorAll('dialog:modal')].pop() || host.body;
  if(stack.parentElement!==place) place.append(stack);
 };
 rehome();
 const size=new view.ResizeObserver(scheduleMeasure);
 size.observe(stack);
 watchPage(host);
 return stack;
}
return ()=>document.querySelector('[data-send-undo-stack]') || createSendUndoStack(document);
})();'''

HELD_SEND_SCRIPT = (f'window.heldFetch || (() => {{\nconst SEND_HOLD_PATH={json.dumps(send_hold.HOLD_PATH)},'
                    f'SEND_REQUEST_HEADER={json.dumps(send_hold.REQUEST_HEADER)},'
                    f'SEND_UNDO_STACK_SCRIPT={json.dumps(SEND_UNDO_STACK_SCRIPT)};\n') + r'''class SendUndone extends Error{
 constructor(){super('Undone. Edit and send again.');this.name='SendUndone';}
}
function sendUndoHost(){
 try{ return window.top.document; }catch{ return document; }
}
const pause=(ms,view=window)=>new Promise(resolve=>view.setTimeout(resolve,ms));
const holdRequestSignal=()=>AbortSignal.timeout(30000);
const RETRY_LIMIT_MS=120_000,KEEPALIVE_LIMIT=64*1024;
const heldRequests=new Map();
const newHoldId=()=>Array.from(crypto.getRandomValues(new Uint8Array(12)),
 byte=>byte.toString(16).padStart(2,'0')).join('');
function trackHeldRequest(key,id){
 const view=sendUndoHost().defaultView || window;
 const started=Date.now(),elapsed=performance.now();
 const expired=()=>Date.now()-started>=RETRY_LIMIT_MS || performance.now()-elapsed>=RETRY_LIMIT_MS;
 const request={id,hold:id,expired,closed:false,closeToast:null,finish};
 function finish(){
  view.removeEventListener('pagehide',close);
  if(view!==window) removeEventListener('pagehide',close);
  if(heldRequests.get(key)===request) heldRequests.delete(key);
 }
 function close(){
  if(request.closed) return;
  request.closed=true;
  request.closeToast?.();
  fetch(SEND_HOLD_PATH+'/'+request.hold+'/send',
   {method:'POST',headers:{[SEND_REQUEST_HEADER]:id},keepalive:true}).catch(()=>{});
 }
 view.addEventListener('pagehide',close);
 if(view!==window) addEventListener('pagehide',close);
 heldRequests.set(key,request);
 return request;
}
function createSendToast(){
 const host=sendUndoHost(),view=host.defaultView;
 if(!view.getSendUndoStack){
  // Install the observer in the top window so it stays active after a frame closes.
  const script=host.createElement('script');script.textContent=SEND_UNDO_STACK_SCRIPT;
  host.head.append(script);script.remove();
 }
 const toast=host.createElement('div'),text=host.createElement('span');
 toast.dataset.sendUndo='';toast.append(text);view.getSendUndoStack().append(toast);
 return {host,view,toast,text};
}
function fadeSendToast(toast,duration){
 return toast.animate([{opacity:1},{opacity:1,offset:.5},{opacity:0}],{duration,easing:'linear',fill:'forwards'});
}
function filedReceiptText(response,result,filedReceipt){
 return response?.ok && result && !result.send_failure && filedReceipt?.(result);
}
function showFiledReceipt(toast,text,message,remove){
 text.textContent=message;toast.hidden=false;
 fadeSendToast(toast,3000).finished.then(remove,remove);
}
async function showImmediateReceipt(request,response,filedReceipt){
 if(!filedReceipt || !response.ok || request.closed) return;
 const result=await response.clone().json().catch(()=>null);
 const message=filedReceiptText(response,result,filedReceipt);
 if(!message || request.closed) return;
 const {toast,text}=createSendToast();
 showFiledReceipt(toast,text,message,()=>toast.remove());
}
function showSendUndo(request,seconds,receiver,{saved=false,reason='',resumable=false,filedReceipt}={}){
 const {hold}=request,{host,view,toast,text}=createSendToast();
 const button=host.createElement('button'),bar=host.createElement('div');
 const sent=receiver===null ? 'Saved.' : receiver ? 'Sent to '+receiver+'.' : 'Sent.';
 text.textContent=reason || (receiver || receiver===null ? sent : 'Sending.');
 if(reason) text.setAttribute('role','alert');
 button.type='button';button.textContent='Undo';
 const canUndo=!saved || Boolean(hold);
 if(canUndo){bar.dataset.sendUndoBar='';toast.append(button,bar);}
 const timing={duration:seconds*1000,easing:'linear',fill:'forwards'};
 const countdown=fadeSendToast(toast,timing.duration);
 const removeUndo=()=>{button.remove();bar.remove();};
 return new Promise((resolve,reject)=>{
  let done=false,removalTimer=0;
  const remove=()=>{
   view.clearTimeout(removalTimer);
   window.removeEventListener('pagehide',close);
   toast.remove();
  };
  const finish=undone=>{
   if(done) return;
   done=true;remove();resolve(undone);
  };
  const reportResult=async(response,late=false,warning)=>{
   const result=await response?.clone().json().catch(()=>null);
   if(request.closed || !toast.parentNode) return;
   const message=filedReceiptText(response,result,filedReceipt);
   if(message){
    removeUndo();
    countdown.cancel();
    showFiledReceipt(toast,text,(late ? 'Too late to undo. ' : '')+message,remove);
    return;
   }
   if(!late && !result?.send_failure && (!warning || response?.ok)){
    if(warning) warning.then(remove);
    else remove();
    return;
   }
   const summary=response?.ok && result && !result.send_failure
    ? (result.no_message ? 'Saved.' : sent)
    : result?.send_failure || result?.reason || result?.error || 'The send result is unavailable.';
   text.textContent=(late ? 'Too late to undo. ' : '')+summary;
   countdown.cancel();toast.hidden=false;
   removalTimer=view.setTimeout(remove,3000);
  };
  const close=()=>{
   remove();
   if(!done){done=true;resolve(false);}
  };
  request.closeToast=close;
  window.addEventListener('pagehide',close);
  countdown.finished.then(()=>{
   if(done) return;
   if(saved){finish(false);return;}
   done=true;
   removeUndo();toast.hidden=true;
   resolve(reportResult);
  },()=>{});
  if(!canUndo) return;
  const shrink=bar.animate([{transform:'scaleX(1)'},{transform:'scaleX(0)'}],timing);
  button.addEventListener('click',async()=>{
   button.disabled=true;countdown.pause();shrink.pause();
   const signal=saved || resumable ? holdRequestSignal() : undefined;
   let answer=null;
   for(let tries=0;tries<2 && !answer && !signal?.aborted;tries++){
    try{ answer=await fetch(SEND_HOLD_PATH+'/'+hold+'/undo',{method:'POST',signal}); }
    catch{ if(!signal?.aborted) await pause(500); }
   }
   const result=saved || (resumable && answer?.ok) ? await answer?.json().catch(()=>null) : null;
   if(answer?.ok && (!(saved || resumable) || result?.outcome==='undone')){finish(true);return;}
   if(request.closed) return;
   if(saved){
    done=true;remove();
    reject(Object.assign(new Error(result?.reason || 'The Undo time could not be restored.'),
     {undone:result?.outcome==='undone'}));
    return;
   }
   if(signal?.aborted){
    done=true;remove();
    reject(new Error('The Undo response timed out. The send can still leave.'));
    return;
   }
   done=true;
   removeUndo();countdown.cancel();
   if(answer?.status===409){
    text.textContent='Too late to undo. Checking the result…';
    resolve(response=>reportResult(response,true));
    return;
   }
   const failed='Undo failed. The send can still leave.';
   text.textContent=failed;
   const warning=pause(3000,view).then(()=>{if(text.textContent===failed) toast.hidden=true;});
   resolve(response=>reportResult(response,false,warning));
  });
 });
}
async function heldFetch(url,{holdRequestId,filedReceipt,...init}={},receiver,onHold,holdId){
 const headers=new Headers(init.headers);headers.set('X-Undo-Hold','1');
 const body=String(init.body ?? '');
 const key=holdId ?? holdRequestId ?? JSON.stringify([new URL(url,location.href).href,headers.get('Content-Type'),body]);
 const request=heldRequests.get(key) || trackHeldRequest(key,holdId ?? holdRequestId ?? newHoldId());
 headers.set(SEND_REQUEST_HEADER,request.id);
 const keepalive=body.length<=KEEPALIVE_LIMIT && new TextEncoder().encode(body).length<=KEEPALIVE_LIMIT;
 const post=async keepalive=>{
  if(request.expired()) throw new Error('The retry time ended. The send may have left.');
  return fetch(url,{...init,headers,keepalive});
 };
 const first=await post(keepalive).catch(error=>{
  if(!keepalive) throw error;
  return post(false);
 });
 const holdStatus=first.headers.get('X-Send-Hold');
 if(holdStatus!=='held'){
  if(first.status<500 || holdStatus==='refused') request.finish();
  if(filedReceipt) await showImmediateReceipt(request,first,filedReceipt);
  return first;
 }
 const {hold,seconds}=await first.json();
 if(holdId && hold!==holdId) throw new Error('The send hold does not match this request.');
 request.hold=hold;
 let undo=false;
 if(!request.closed && seconds>0){
  const shown=showSendUndo(request,seconds,receiver,{resumable:Boolean(holdId),filedReceipt});
  onHold?.();
  undo=await shown;
 }
 if(undo===true){request.finish();throw new SendUndone();}
 const result=await readHeldResult(hold,request,undo,Boolean(holdId));
 if(filedReceipt && !undo) await showImmediateReceipt(request,result,filedReceipt);
 return result;
}
async function readHeldResult(hold,request,undo,resumable){
 // A server restart drops the connection; the held send waits in its file, so read its result again.
 const signal=resumable ? holdRequestSignal() : undefined;
 for(let failures=0;;){
  try{
   const response=await fetch(SEND_HOLD_PATH+'/'+hold,{cache:'no-store',signal});
   if(response.headers.get('X-Send-Hold')==='pending') continue;
   if(resumable || response.status!==404 || !request?.expired()) request?.finish();
   if(typeof undo==='function') await undo(response);
   if(resumable && response.status===404 && response.headers.get('X-Send-Hold-Outcome')==='undone')
    throw new SendUndone();
   return response;
  }catch(error){
   if(error instanceof SendUndone) throw error;
   if(signal?.aborted || ++failures>=30){
    if(typeof undo==='function') await undo();
    throw error;
   }
   await pause(1000);
  }
 }
}
heldFetch.newId=newHoldId;
heldFetch.resume=id=>{
 const request=heldRequests.get(id);
 return readHeldResult(request?.hold ?? id,request,false,true);
};
heldFetch.showSaved=({hold,seconds,reason})=>{
 const request={hold,closed:false};
 const done=showSendUndo(request,seconds,null,{saved:true,reason});
 return {done,close(){request.closed=true;request.closeToast();}};
};
function sendActionReceiver(form,data){
 const changeAction=data.get('action');
 if(changeAction==='works') return null;
 if(changeAction==='not works') return form.dataset.repairReceiver;
 const action=data.get('outcome') ?? changeAction;
 if(action==='approve' && data.get('assignee')){
  const option=form.elements.assignee?.selectedOptions[0];
  return option?.value===data.get('assignee') ? option.dataset.sendReceiver : undefined;
 }
 const labels=JSON.parse(form.dataset.sendLabels || '{}');
 const withWords=action+'-with-words';
 return labels[data.get('feedback')?.trim() && Object.hasOwn(labels,withWords) ? withWords : action];
}
window.SendUndone=SendUndone;window.heldFetch=heldFetch;window.sendActionReceiver=sendActionReceiver;
})();
'''

PAGE_SAVE_ACTION_SCRIPT = r'''
const validPageSavePart=result=>result?.outcome!=='delivery_failed' || ['delivery','screenshot'].includes(result.part);
const finalPageSaveResult=result=>validPageSavePart(result) &&
 ['saved','refused','missing','undone','delivery_failed'].includes(result?.outcome) &&
 (!['saved','delivery_failed'].includes(result.outcome) || typeof result.words_saved==='boolean');
function pageSaveBug(result){
 const bug=result?.bug;
 if(typeof bug?.label!=='string' || !bug.label) return null;
 if(bug.state==='removed' && bug.href==='') return bug;
 if(typeof bug.href!=='string' || !bug.href) return null;
 try{if(new URL(bug.href,location.href).origin===location.origin) return bug;}catch{}
 return null;
}
const pageSaveDeliveryFailure=result=>result?.outcome==='saved' &&
 typeof result.send_failure==='string' && Boolean(result.send_failure);
function completePageSaveReport(result){
 if(!finalPageSaveResult(result)) return false;
 const needsBug=['refused','missing','delivery_failed'].includes(result.outcome) ||
  pageSaveDeliveryFailure(result);
 return !needsBug || Boolean(pageSaveBug(result));
}
function keepsPageSaveDraft(report,result){
 if(report.discarded) return false;
 if(['refused','missing','delivery_failed'].includes(result?.outcome) || pageSaveDeliveryFailure(result)) return true;
 if(result?.outcome==='saved') return result.words_saved!==true && report.words.kind==='words';
 return result?.outcome!=='undone' || report.words.kind==='words';
}
function pageSaveReport(body,legacyAction='review-action'){
 const page=body.get('page') ?? 'review',text=body.get('words') ?? body.get('feedback');
 const words=(body.get('words_kind')==='words' || (!body.has('page') && text))
  ? {kind:'words',text:text ?? ''} : {kind:'no_words'};
 return {page,action:body.get('action') ?? legacyAction,item:body.get('item') ?? body.get('row'),
  attempt:body.get('failure_attempt'),words,body};
}
function samePageSaveDraft(first,second){
 return ['page','action','item'].every(key=>first[key]===second[key]) &&
  first.words.kind===second.words.kind && first.words.text===second.words.text;
}
const saveReportsOwner=(()=>{
 try{if(window.top?.location.origin===location.origin) return window.top;}catch{}
 return window;
})();
const newPageSaveId=()=>Array.from(crypto.getRandomValues(new Uint8Array(16)),
 byte=>byte.toString(16).padStart(2,'0')).join('');
function serializeSaveRetry(admit){
 // IndexedDB serializes admission on HTTP origins too.
 const forgetDatabase=()=>{
  if(saveReportsOwner.saveRetryDatabase===database) delete saveReportsOwner.saveRetryDatabase;
 };
 const database=saveReportsOwner.saveRetryDatabase ??= new saveReportsOwner.Promise((resolve,reject)=>{
  const open=saveReportsOwner.indexedDB.open('console-save-retry',1);
  open.onupgradeneeded=()=>open.result.createObjectStore('admission');
  open.onsuccess=()=>{
   const db=open.result;
   db.addEventListener('close',forgetDatabase);
   db.addEventListener('error',()=>{forgetDatabase();db.close();});
   resolve(db);
  };
  open.onerror=()=>reject(open.error);
 }).catch(error=>{
  forgetDatabase();
  throw error;
 });
 return database.then(db=>new saveReportsOwner.Promise((resolve,reject)=>{
  let transaction;
  try{transaction=db.transaction('admission','readwrite');}
  catch(error){
   if(error.name==='InvalidStateError') forgetDatabase();
   throw error;
  }
  let accepted;
  transaction.objectStore('admission').get(0).onsuccess=()=>{accepted=admit();};
  transaction.oncomplete=()=>resolve(accepted);
  transaction.onabort=()=>reject(transaction.error);
 }));
}
function createPageSaveReports(pending,requestSignal,publish,{
 scope,send=(...args)=>fetch(...args),restore=()=>{},forget=()=>{},discardDraft=()=>{},clock=window,isCurrent=()=>true
}){
 const checks=new Map(),retrying=new Set(),draftIds=new Map(),cleanups=new Set();
 const postDeadline=()=>Date.now()+120000;
 const prefix='review-save-report:'+scope+':';
 const discardKey=id=>'review-save-discard:'+scope+':'+id;
 const successorKey=attempt=>'review-save-successor:'+scope+':'+attempt;
 const storage=key=>{try{return clock.localStorage.getItem(key);}catch{return null;}};
 const matchesStored=report=>storage(prefix+report.attempt)===(report.storedValue ?? null);
 const draftIdForAttempt=attempt=>draftIds.get(attempt) ?? attempt;
 function read(attempt){
  if(!/^[0-9a-f]{32}$/.test(attempt ?? '')) return;
  try{
   const value=storage(prefix+attempt);
   const stored=value?.startsWith('{') ? JSON.parse(value) : {body:value};
   if(typeof stored?.body!=='string') return;
   const report=pageSaveReport(new URLSearchParams(stored.body),stored.action);
   if(report.attempt!==attempt || !report.item) return;
   return {...report,result:finalPageSaveResult(stored.result) ? stored.result : undefined,
    restored:true,discarded:stored.discarded===true,draftId:stored.draftId,
    retryOf:stored.retryOf,recheck:stored.recheck===true,reviewDraft:stored.reviewDraft,
    reviewRequest:stored.reviewRequest,postingUntil:stored.postingUntil,admission:stored.admission,
    storedValue:value};
  }catch{}
 }
 function draftId(report){
  const chain=[report.attempt];
  let current=report;
  while(!current.draftId && current.retryOf && !chain.includes(current.retryOf)){
   chain.push(current.retryOf);
   current=pending.get(current.retryOf) ?? read(current.retryOf) ?? {attempt:current.retryOf};
  }
  return current.draftId ?? current.attempt;
 }
 function remember(report){
  report.draftId ??= draftId(report);
  if(report.attempt!==report.draftId) draftIds.set(report.attempt,report.draftId);
  pending.set(report.attempt,report);
 }
 function syncDiscard(report){
  if(!report.discarded && storage(discardKey(report.draftId))!=='1') return false;
  report.discarded=true;
  if(!report.discardNotified){
   report.discardNotified=true;
   discardDraft(report);
   forget(report.attempt);
  }
  return true;
 }
 function load(){
  try{
   for(let index=0;index<clock.localStorage.length;index++){
    const key=clock.localStorage.key(index);
    if(!key?.startsWith(prefix)) continue;
    const attempt=key.slice(prefix.length);
    if(pending.has(attempt)) continue;
    const report=read(attempt);
    if(!report) continue;
    remember(report);
    if(report.discarded && !storage(discardKey(report.draftId))) clock.localStorage.setItem(discardKey(report.draftId),'1');
    if(report.retryOf && !storage(successorKey(report.retryOf)))
     clock.localStorage.setItem(successorKey(report.retryOf),attempt);
   }
  }catch{}
 }
 function persist(report){
  syncDiscard(report);
  try{
   const value=JSON.stringify({body:report.body.toString(),action:report.action,
    result:report.result,discarded:report.discarded || undefined,draftId:report.draftId,
    retryOf:report.retryOf,recheck:report.recheck,
    reviewDraft:report.reviewDraft,reviewRequest:report.reviewRequest,postingUntil:report.postingUntil,
    admission:report.admission});
   clock.localStorage.setItem(prefix+report.attempt,value);
   report.storedValue=value;
   delete report.receiptOnly;
   delete report.postEnded;
   return true;
  }catch{return false;}
 }
 function forgetLocal(attempt){
  pending.delete(attempt);
  clock.clearTimeout(checks.get(attempt)?.timer);
  checks.delete(attempt);
  forget(attempt);
 }
 function remove(attempt){
  try{clock.localStorage.removeItem(prefix+attempt);}catch{return false;}
  forgetLocal(attempt);
  return true;
 }
 function latest(attempt){
  const local=pending.get(attempt),stored=read(attempt);
  if(local?.inFlight || (local?.receiptOnly && local.storedValue===stored?.storedValue)) return local;
  if(!local && stored) remember(stored);
  return stored;
 }
 const successor=attempt=>{
  const next=storage(successorKey(attempt));
  if(next) return latest(next);
  return [...pending.values()].find(report=>report.retryOf===attempt);
 };
 const replaced=report=>{
  const next=successor(report.attempt);
  return next ? finalPageSaveResult(next.result) : Boolean(storage(successorKey(report.attempt)));
 };
 const retainsDraft=(report,result)=>!syncDiscard(report) && !replaced(report) && keepsPageSaveDraft(report,result);
 const complete=report=>!report.recheck && completePageSaveReport(report.result);
 function clean(report){
  if(!retainsDraft(report,report.result)){
   forget(report.attempt);
   if(complete(report) && !report.inFlight && !report.postingUntil && !report.receiptOnly){
    const storedValue=report.storedValue;
    const cleanup=serializeSaveRetry(()=>{
     if(pending.get(report.attempt)===report && !report.inFlight && storedValue===report.storedValue &&
        matchesStored(report)) remove(report.attempt);
    }).catch(()=>{}).finally(()=>cleanups.delete(cleanup));
    cleanups.add(cleanup);
   }
  }
 }
 function settle(report,store){
  if(store){
   if(!persist(report)) return false;
  }else{
   // Only the locked path can change the shared report or release an admission.
   report.receiptOnly=true;
  }
  const prior=report.retryOf && pending.get(report.retryOf);
  if(prior && prior.draftId===report.draftId && finalPageSaveResult(report.result)) clean(prior);
  clean(report);
  return true;
 }
 function syncDiscards(){
  for(const report of [...pending.values()]){
   if(syncDiscard(report)) clean(report);
  }
 }
 function discard(report){
  const id=report.draftId;
  try{clock.localStorage.setItem(discardKey(id),'1');}catch{return false;}
  refreshDiscards();
  clock.dispatchEvent(new clock.Event('page-save-discard'));
  return true;
 }
 function refreshDiscards(){
  if(!isCurrent()) return;
  syncDiscards();
 }
 function storageChanged(event){
  if(event.key?.startsWith(discardKey(''))) refreshDiscards();
  else if(event.key?.startsWith(prefix) && isCurrent()){
   for(const report of [...pending.values()]){
    if(replaced(report)) clean(report);
   }
  }
 }
 clock.addEventListener('storage',storageChanged);
 clock.addEventListener('page-save-discard',refreshDiscards);
 function accept(report,result,store=true){
  if(!finalPageSaveResult(result)) return;
  const {attempt}=report;
  if(!isCurrent() || pending.get(attempt)!==report) return;
  const previous=report.result;
  if(!report.recheck && pageSaveBug(previous) && !pageSaveBug(result) &&
     ['outcome','reason','send_failure','part'].every(key=>previous[key]===result[key]))
   result={...result,bug:previous.bug};
  report.result=result;
  report.recheck=false;
  const current=JSON.stringify(previous)!==JSON.stringify(result);
  if(!settle(report,store) && report.retryOf){
   report.result=previous;
   report.recheck=true;
   return;
  }
  if(current && !syncDiscard(report) && !replaced(report)) publish(report,result);
  return result;
 }
 function refreshStored(report){
  const stored=read(report.attempt);
  if(report.storedValue===undefined || report.storedValue===stored?.storedValue) return report;
  if(stored){
   remember(stored);
   return stored;
  }
  forgetLocal(report.attempt);
 }
 function restoreCurrent(report){
  if(!report.postingUntil && retainsDraft(report,report.result) &&
     (report.restored || report.attached?.()===false)) restore(report);
 }
 async function withReceiptLock(write,applyLocally){
  let started=false;
  try{return await serializeSaveRetry(()=>{started=true;return write();});}
  catch{if(!started) return applyLocally();}
 }
 function check(attempt,report,force=false){
  if(report.inFlight || pending.get(attempt)!==report) return;
  let job=checks.get(attempt);
  if(job?.running && job.report===report){
   if(force && job.received) return job.running.then(()=>check(attempt,report,true));
   job.force ||= force;
   return job.running;
  }
  if(job?.report!==report){
   clock.clearTimeout(job?.timer);
   job={report,delay:1000};
   checks.set(attempt,job);
  }
  clock.clearTimeout(job.timer);
  job.force=force;
  job.received=false;
  job.running=Promise.resolve().then(async()=>{
   try{
    if(!isCurrent()) return;
    const current=refreshStored(report);
    if(current!==report) return current && await check(attempt,current,job.force);
    if(report.cancelPending) return await finishCancellation(report);
    // Wait for a live POST before asking the server to mark an attempt missing.
    if(report.postingUntil>Date.now() && !report.postEnded) return;
    if(!job.restored){
     restoreCurrent(report);
     job.restored=true;
    }
    if(complete(report) && !job.force && !report.receiptOnly) return;
    const storedValue=report.storedValue;
    const view=report.attached?.()!==false ? report : {};
    const response=await (view.send ?? send)('/console/review-save-failure',{
     method:'POST',body:report.body,signal:(view.requestSignal ?? requestSignal)()
    });
    job.received=true;
    if(!response.ok) return;
    const result=await response.json();
    const applyReceipt=store=>{
     if(pending.get(attempt)!==report || report.inFlight || storedValue!==report.storedValue ||
        storage(prefix+attempt)!==(storedValue ?? null)) return;
     if(store && finalPageSaveResult(result)) delete report.postingUntil;
     return accept(report,result,store);
    };
    return await withReceiptLock(()=>applyReceipt(true),()=>applyReceipt(false));
   }catch{}finally{
    job.running=null;
    const current=isCurrent() ? pending.get(attempt) : undefined;
    if(current===report && !complete(report)){
     job.timer=clock.setTimeout(()=>void check(attempt,report),job.delay);
     job.delay=Math.min(job.delay*2,30000);
    }
   }
  });
  return job.running;
 }
 async function flush(){
  load();
  for(const report of [...pending.values()]) clean(report);
  await Promise.all([...pending].map(([attempt,report])=>check(attempt,report)));
  await Promise.all(cleanups);
 }
 function stage(report,requireStorage=false){
  const prior=report.retryOf && (pending.get(report.retryOf) ?? read(report.retryOf));
  if(prior && !samePageSaveDraft(prior,report)) return false;
  report.draftId=prior?.draftId ?? report.draftId ?? draftId(report);
  if(!persist(report) && requireStorage) return false;
  if(report.retryOf && !storage(successorKey(report.retryOf))){
   try{clock.localStorage.setItem(successorKey(report.retryOf),report.attempt);}
   catch{if(requireStorage){remove(report.attempt);return false;}}
  }
  remember(report);
  return true;
 }
 function beginSave(report){return stage({...report,inFlight:true,postingUntil:postDeadline()});}
 function finishCancellation(report){
  const {attempt}=report;
  const cancel=()=>{
   if(pending.get(attempt)!==report || report.admission || !matchesStored(report)) return;
   if(report.retryOf && storage(successorKey(report.retryOf))===attempt){
    try{clock.localStorage.removeItem(successorKey(report.retryOf));}catch{return;}
   }
   remove(attempt);
  };
  return withReceiptLock(cancel,()=>{});
 }
 async function cancelRetry(attempt){
  const report=pending.get(attempt);
  if(!report || report.admission) return;
  report.inFlight=false;
  report.cancelPending=true;
  await check(attempt,report);
 }
 async function beginRetry(report,valid=()=>true){
  return serializeSaveRetry(()=>{
   load();
   const prior=pending.get(report.retryOf) ?? read(report.retryOf);
   if(!valid() || !prior || syncDiscard(prior) || storage(successorKey(prior.attempt))) return false;
   return stage({...report,inFlight:true,postingUntil:postDeadline()},true);
  });
 }
 async function beginDelivery(report,valid){
  return serializeSaveRetry(()=>{
   const current=read(report.attempt);
   if(!valid() || report.inFlight || !current || current.storedValue!==report.storedValue ||
      current.postingUntil>Date.now()) return;
   const admission=newPageSaveId(),previous=report.admission;
   report.inFlight=true;
   report.admission=admission;
   report.postingUntil=postDeadline();
   const recheck=report.recheck;
   report.recheck=true;
   if(persist(report)) return admission;
   report.inFlight=false;
   report.recheck=recheck;
   report.admission=previous;
   delete report.postingUntil;
  });
 }
 async function endDelivery(report,admission,result){
  report.inFlight=false;
  const finish=store=>{
   const current=read(report.attempt);
   if(current?.admission!==admission || !current.postingUntil) return;
   if(!store){
    report.postEnded=true;
    return accept(report,result,false);
   }
   delete report.postingUntil;
   if(finalPageSaveResult(result)) return accept(report,result);
   persist(report);
  };
  try{return await withReceiptLock(()=>finish(true),()=>finish(false));}
  finally{void check(report.attempt,report);}
 }
 function add(attempt,report,result){
  const saveResult=()=>{
   const prior=pending.get(attempt),current=read(attempt);
   if(current?.admission || (prior?.inFlight && !matchesStored(prior))){
    if(prior?.inFlight && !prior.admission){
     prior.inFlight=false;
     void check(attempt,prior);
    }
    return;
   }
   if(prior && prior!==report){
    report.draftId=prior.draftId;
    report.result=prior.result;
    report.recheck=prior.recheck;
    report.restored=prior.restored;
   }
   if(!stage(report)) return;
   if(finalPageSaveResult(result)) accept(report,result);
   void check(attempt,report);
  };
  if(pending.has(attempt) || read(attempt)){
   const applyLocally=()=>{
    const prior=pending.get(attempt);
    if(!prior?.inFlight || prior.admission) return;
    prior.inFlight=false;
    if(matchesStored(prior)){
     prior.postEnded=true;
     Object.assign(prior,{outcomeUnknown:report.outcomeUnknown,reviewDraft:report.reviewDraft,
      reviewRequest:report.reviewRequest,body:report.body});
     accept(prior,result,false);
    }
    void check(attempt,prior);
   };
   return withReceiptLock(saveResult,applyLocally).then(()=>Promise.all(cleanups));
  }
  saveResult();
  return Promise.all(cleanups);
 }
 function retryKind(report,result){
  if(['refused','missing'].includes(result?.outcome) && (report.reviewRequest?.deliveryOnly ||
     new URLSearchParams(report.reviewDraft?.feedbackRetry).get('feedback_retry')==='1')) return 'delivery';
  if(result?.retry!==undefined) return ['save','delivery'].includes(result.retry) ? result.retry : 'unavailable';
  if(!report.body.has('page')){
   if(pageSaveDeliveryFailure(result)) return 'delivery';
   if(['refused','missing'].includes(result?.outcome)) return 'save';
  }
  return 'unavailable';
 }
 function retryPlan(report,result,adapter){
  const kind=retryKind(report,result);
  const operation=adapter[kind];
  return operation && (!adapter.supports || adapter.supports(kind,report,result))
   ? {kind,operation} : {kind:'unavailable'};
 }
 async function retry(attempt,current,adapter){
  const cached=pending.get(attempt);
  const report=cached && (cached.inFlight ? cached : refreshStored(cached));
  if(!report || syncDiscard(report) || retrying.has(report.draftId) || !current()) return;
  retrying.add(report.draftId);
  try{
   const next=successor(attempt);
   if(next){
    const pendingNext=pending.get(next.attempt);
    if(pendingNext) await check(next.attempt,pendingNext,true);
    if(!pendingNext?.cancelPending || successor(attempt)) return;
   }
   if(replaced(report)) return;
   const result=await check(attempt,report,true);
   const currentDraft=()=>!syncDiscard(report) && current();
   const valid=()=>currentDraft() && pending.get(attempt)===report && !successor(attempt) && !replaced(report);
   valid.afterAdmission=currentDraft;
   if(!valid()) return;
   if(!result) return;
   const plan=retryPlan(report,result,adapter);
   if(plan.kind==='unavailable') return;
   const resultOfRetry=await plan.operation(report,valid,result);
   if(resultOfRetry===false && !valid()){
    const active=successor(attempt),pendingNext=active && pending.get(active.attempt);
    if(pendingNext) await check(active.attempt,pendingNext,true);
   }
   return resultOfRetry;
  }catch{}
  finally{retrying.delete(report.draftId);}
 }
 load();
 for(const report of [...pending.values()]) clean(report);
 if(pending.size){
  if(document.readyState==='loading') document.addEventListener('DOMContentLoaded',flush,{once:true});
  else queueMicrotask(flush);
 }
 return {flush,add,stage,beginSave,beginRetry,cancelRetry,beginDelivery,endDelivery,discard,retry,
  canRetry:(report,result,adapter)=>retryPlan(report,result,adapter).kind!=='unavailable',
  refreshRestored:()=>{
   load();
   for(const report of [...pending.values()]){
    const current=report.inFlight ? report : refreshStored(report);
    if(current && !current.inFlight) restoreCurrent(current);
   }
  },
  retainsDraft,
  draftIdForAttempt,
  isDiscarded:attempt=>storage(discardKey(draftIdForAttempt(attempt)))==='1',
  detach:()=>{
   clock.removeEventListener('storage',storageChanged);
   clock.removeEventListener('page-save-discard',refreshDiscards);
   for(const job of checks.values()) clock.clearTimeout(job.timer);
  },
  get active(){return [...pending.values()].some(report=>report.inFlight) || [...checks.values()].some(job=>job.running);}};
}
window.savePageAction ??= (()=>{
 const header='X-Review-Save-Attempt';
 function reportBody(request,attempt){
  const body=new URLSearchParams({page:request.page,action:request.action,item:request.item,token:request.token,
   failure_attempt:attempt,words_kind:request.words.kind});
  if(request.words.kind==='words') body.set('words',request.words.text);
  return body;
 }
 const owner=saveReportsOwner;
 function queue(onLoad=false){
  if(!owner.pageSaveReports?.attached()){
   owner.pageSaveReports?.detach();
   const reports=createPageSaveReports(new Map(),()=>owner.AbortSignal.timeout(30000),(report,result)=>{
    if(report.restored || report.attached?.()===false) showRestoredReport(report,result,reports);
    else report.publish(result);
   },{
    scope:'page',send:(...args)=>owner.fetch(...args),clock:owner,isCurrent:()=>owner.pageSaveReports===reports,
    restore:report=>showRestoredReport(report,report.result ?? {outcome:'unknown'},reports),forget:forgetRestoredReport
   });
   reports.attached=attached;
   owner.pageSaveReports=reports;
   for(const event of ['online','pageshow','focus']) owner.addEventListener(event,event=>{
    if(owner.pageSaveReports===reports && (event.type!=='pageshow' || event.persisted)) void reports.flush();
   });
  }else if(onLoad){
   const {flush}=owner.pageSaveReports;
   if(document.readyState==='loading') document.addEventListener('DOMContentLoaded',flush,{once:true});
   else queueMicrotask(flush);
  }
  return window.pageSaveReports=owner.pageSaveReports;
 }
 function openBug(event,link){
  const doc=link.ownerDocument;
  if(!doc.defaultView.HTMLDialogElement || event.defaultPrevented || event.button!==0 ||
     event.metaKey || event.ctrlKey || event.shiftKey || event.altKey) return;
  const dialog=doc.createElement('dialog'),frame=doc.createElement('iframe'),close=doc.createElement('button');
  dialog.setAttribute('aria-label','List item');
  close.type='button';close.textContent='Close';
  close.addEventListener('click',()=>dialog.close());
  dialog.addEventListener('close',()=>{dialog.remove();link.focus({preventScroll:true});});
  frame.title='List item';frame.src=link.href;
  frame.style.cssText='display:block;border:0;width:min(980px,calc(100vw - 72px));height:72dvh';
  dialog.append(close,frame);doc.body.append(dialog);dialog.showModal();
  event.preventDefault();
 }
 const retryKind=result=>result.retry==='save' || result.retry==='delivery';
 function renderSaveNotice(notice,result,retry){
  const failed=result.outcome==='refused' || result.outcome==='missing',delivery=result.outcome==='delivery_failed';
  const uncertain=result.outcome==='unknown' || result.outcome==='pending';
  notice.replaceChildren();
  notice.hidden=!failed && !delivery && !uncertain;
  if(notice.hidden) return;
  notice.setAttribute('role','status');
  if(failed) notice.textContent='Not saved.';
  else if(delivery) notice.textContent=result.part==='screenshot' ? 'Saved. Screenshot failed.' : 'Saved. Delivery failed.';
  else notice.textContent='Not saved: The save outcome is not known yet.';
  notice.title=result.reason || '';
  const bug=pageSaveBug(result);
  if(bug){
   if(bug.state==='removed') notice.append(' ',bug.label,' was removed.');
   else{
    const url=new URL(bug.href,notice.ownerDocument.location.href);
    const link=notice.ownerDocument.createElement('a');
    link.textContent=bug.label;link.href=url.href;
    link.addEventListener('click',event=>openBug(event,link));
    notice.append(' ',link,bug.state==='closed' ? ' is closed.' : ' is filed.');
   }
  }
  if(!retry || !retryKind(result)) return;
  const button=notice.ownerDocument.createElement('button');
  button.type='button';button.textContent='Retry';
  button.disabled=Boolean(notice.pageSaveRetry);
  button.addEventListener('click',async()=>{
   if(notice.pageSaveRetry) return;
   notice.pageSaveRetry=true;
   button.disabled=true;
   try{await retry();}finally{
    notice.pageSaveRetry=false;
    const current=notice.querySelector('button');
    if(current) current.disabled=false;
   }
  });
  notice.append(' ',button);
 }
 function checkBeforeRetry(report,retry,current,reports){
  const run=kind=>(source,valid)=>{
   const retrySave=(request,view)=>kind==='save' && valid() && samePageSaveDraft(request,source)
    ? savePageAction(request,view,source.attempt,valid) : false;
   return retry(kind,source.attempt,retrySave);
  };
  return reports.retry(report.attempt,current,{save:run('save'),delivery:run('delivery')});
 }
 function restoredReports(){
  return owner.restoredPageSaveReports ??= {rows:new Map(),hooks:new Map()};
 }
 const restoreKey=(page,action)=>JSON.stringify([page,action]);
 function forgetRestoredReport(attempt){
  const {rows}=restoredReports();
  rows.get(attempt)?.row.remove();
  rows.delete(attempt);
 }
 function showRestoredReport(report,result,reports,adapter=null){
  const {rows,hooks}=restoredReports(),{attempt,words}=report;
  let entry=rows.get(attempt);
  const hasWords=words.kind==='words';
  if(!reports.retainsDraft(report,result)){
   forgetRestoredReport(attempt);
   return;
  }
  if(!entry){
   const doc=owner.document,root=doc.querySelector('main') ?? doc.body;
   let list=root.querySelector('[data-restored-save-reports]');
   if(!list){
    list=doc.createElement('div');
    list.dataset.restoredSaveReports='';
    list.style.cssText='max-height:40vh;overflow:auto;padding:0 12px';
    root.prepend(list);
   }
   const row=doc.createElement('section'),item=doc.createElement('strong'),notice=doc.createElement('p');
   row.dataset.restoredSaveAttempt=attempt;
   item.textContent=report.item;
   row.append(item,notice);
   if(hasWords){
    const label=doc.createElement('label'),field=doc.createElement('textarea');
    label.textContent='Your words ';
    field.readOnly=true;field.rows=3;field.value=words.text;
    label.append(field);row.append(label);
   }
   const discard=doc.createElement('button');
   discard.type='button';discard.textContent='Discard';
   discard.addEventListener('click',()=>{
    const entry=rows.get(attempt);
    const reports=entry?.adapter?.currentQueue?.() ?? entry?.reports;
    if(entry) reports.discard(entry.report);
   });
   row.append(discard);
   list.append(row);
   entry={row,notice,report};
   rows.set(attempt,entry);
  }
  entry.report=report;
  entry.result=result;
  entry.reports=reports;
  entry.adapter=adapter;
  const display=adapter?.display(report,result) ?? result;
  const label=entry.row.querySelector('label');
  if(label) label.hidden=result.words_saved===true && !pageSaveDeliveryFailure(report.result);
  const hook=hooks.get(restoreKey(report.page,report.action)),{row,notice}=entry;
  const retry=adapter ? ()=>(adapter.currentQueue?.() ?? reports).retry(attempt,()=>row.isConnected,adapter)
   : hook?.current() ? ()=>checkBeforeRetry(report,(kind,_attempt,retrySave)=>
   hook.retry({...report,body:new URLSearchParams(report.body)},kind,retrySave),
   ()=>row.isConnected && hook.current(),reports) : null;
  renderSaveNotice(notice,display,retry);
  if(display.outcome==='saved' || display.outcome==='undone'){
   notice.hidden=false;
   notice.setAttribute('role','status');
   notice.textContent=display.outcome==='saved' ? 'Saved. Your words are still unsent.' : 'This send was undone.';
  }
 }
 function registerRestore(page,action,retry){
  const {hooks,rows}=restoredReports();
  hooks.set(restoreKey(page,action),{retry,current:attached});
  for(const {report,result,reports,adapter} of rows.values()){
   if(report.page===page && report.action===action) showRestoredReport(report,result,reports,adapter);
  }
 }
 const doc=document,frame=window.frameElement;
 const attached=()=>!frame || (frame.isConnected && frame.contentDocument===doc);
 queue(true);
 async function savePageAction(request,view,retryOf,valid){
  const attempt=newPageSaveId();
  const notice=view.notice,noticeKey=Symbol();
  const reports=queue(),report={...pageSaveReport(reportBody(request,attempt)),publish,attached,retryOf,inFlight:true};
  const admitted=retryOf ? await reports.beginRetry(report,valid) : reports.beginSave(report);
  if(!admitted) return false;
  if(valid?.afterAdmission()===false || reports.isDiscarded(attempt)){
   await reports.cancelRetry(attempt);
   return false;
  }
  if(notice) notice.pageSaveNotice=noticeKey;
  let outcome;
  try{outcome=await request.readReply(await request.post(request.url,{[header]:attempt}));}
  catch(error){
   outcome={outcome:error?.name==='SendUndone' || (typeof SendUndone==='function' && error instanceof SendUndone)
    ? 'undone' : 'unknown'};
  }
  if(!finalPageSaveResult(outcome) && outcome?.outcome!=='pending') outcome={outcome:'unknown'};
  report.inFlight=false;
  function publish(result){
   view.onOutcome(result);
   const current=()=>notice?.pageSaveNotice===noticeKey;
   if(current()) renderSaveNotice(notice,result,request.retry ? ()=>checkBeforeRetry(
    report,request.retry,current,reports) : null);
  }
  if(!finalPageSaveResult(outcome) && !reports.isDiscarded(attempt)) publish(outcome);
  await reports.add(attempt,report,outcome);
  return outcome;
 }
 savePageAction.registerRestore=registerRestore;
 savePageAction.showRestoredReport=showRestoredReport;
 savePageAction.forgetRestoredReport=forgetRestoredReport;
 return savePageAction;
})();
'''


CARD_SUBMIT_SCRIPT = r'''function cardSubmitBlocked(form,fading=false){
 return !form.isConnected || Boolean(form.dataset.sending) || fading;
}
function setCardSubmitting(form,submitting,controls=form){
 if(submitting) form.dataset.sending='true';else delete form.dataset.sending;
 controls.querySelectorAll('button').forEach(button=>button.disabled=submitting);
}
function holdCard(card,changed){
 let held=false,motion;
 function setHeld(value){
  if(held===value) return false;
  held=value;
  if(held && card.hasAttribute('data-list-item')){
   // A departing row can still have a visible copy.
   const key=CSS.escape(card.dataset.key);
   motion=document.querySelector('[data-record-motion-key="'+key+'"]');
  }
  card.toggleAttribute('data-send-held',held);
  motion?.toggleAttribute('data-send-held',held);
  changed?.(held);
  return true;
 }
 return {
  post:(url,init,receiver,id)=>heldFetch(url,init,receiver,()=>setHeld(true),id),
  restore:()=>setHeld(false),
 };
}
''' + HELD_SEND_SCRIPT + PAGE_SAVE_ACTION_SCRIPT


@dataclass(frozen=True)
class CardMotion:
    fade_out_ms: int
    fade_in_ms: int

    @classmethod
    def read(cls, settings: conf.ConfigRead) -> CardMotion:
        return cls(settings.whole("card_fade_out_ms"), settings.whole("card_fade_in_ms"))

    def attributes(self) -> str:
        return f'data-card-fade-out-ms="{self.fade_out_ms}" data-card-fade-in-ms="{self.fade_in_ms}"'


# Complete a cancelled motion before the next motion starts.
MOTION_SCRIPT = r'''function createCardMotion(content){
 const fadeOutMs=()=>Number(content().dataset.cardFadeOutMs);
 const fadeInMs=()=>Number(content().dataset.cardFadeInMs);
 const reduced=()=>matchMedia('(prefers-reduced-motion: reduce)').matches;
 let generation=0, animations=[], commit=()=>{}, pending=Promise.resolve();
 function finish(){
  generation++;
  animations.forEach(animation=>animation.cancel());animations=[];
  const complete=commit;commit=()=>{};complete();
 }
 async function play(element,frames,duration){
  const animation=element.animate(frames,{duration,easing:'ease-out',fill:'both'});
  animations.push(animation);
  try{await animation.finished;}catch(error){}
  animation.cancel();animations=animations.filter(item=>item!==animation);
 }
 function scroll(element,always=false){
  if(!element) return;
  const inset=typeof stuckPageActionsBottom==='function' ? stuckPageActionsBottom() : 0;
  if(always || element.getBoundingClientRect().top<inset)
   element.scrollIntoView({block:'start',behavior:reduced() ? 'instant' : 'smooth'});
 }
 function fadeIn(target){
  return play(target,[{opacity:0,transform:'translateY(4px)'},{opacity:1,transform:'none'}],fadeInMs());
 }
 async function fadeCard(previous,target,reveal,alwaysScroll=false){
  finish();const operation=generation;commit=reveal;
  if(reduced()){finish();scroll(target,alwaysScroll);return;}
  if(previous?.isConnected) await play(previous,[{opacity:1},{opacity:0}],fadeOutMs());
  if(operation!==generation) return;
  commit=()=>{};reveal();scroll(target,alwaysScroll);
  if(target?.isConnected) await fadeIn(target);
 }
 function switchCard(...args){pending=fadeCard(...args);return pending;}
 async function revealCard(target){
  finish();const operation=generation;
  if(reduced()){scroll(target,true);return;}
  const inset=typeof stuckPageActionsBottom==='function' ? stuckPageActionsBottom() : 0;
  const top=Math.min(Math.max(0,scrollY+target.getBoundingClientRect().top-inset),
   Math.max(0,document.documentElement.scrollHeight-innerHeight));
  if(Math.abs(top-scrollY)>1) await new Promise(resolve=>{
   const done=()=>{clearTimeout(timeout);removeEventListener('scrollend',done);resolve();};
   const timeout=setTimeout(done,1000);
   addEventListener('scrollend',done,{once:true});scroll(target,true);
  });
  if(operation!==generation || !target.isConnected) return;
  await fadeIn(target);
 }
 function scrollCard(target){pending=revealCard(target);return pending;}
 async function removeCard(card,removed){
  finish();const operation=generation;
  const siblings=[...card.parentNode.children].filter(item=>item!==card && !item.hidden);
  const closeGap=()=>{
   const tops=siblings.map(item=>item.getBoundingClientRect().top);
   card.remove();removed();
   if(!reduced()) siblings.forEach((item,index)=>{
    const offset=tops[index]-item.getBoundingClientRect().top;
    if(offset) void play(item,[{transform:`translateY(${offset}px)`},{transform:'none'}],fadeInMs());
   });
  };
  commit=()=>{card.remove();removed();};
  if(!reduced()) await play(card,[{opacity:1},{opacity:0}],fadeOutMs());
  if(operation!==generation) return;
  commit=()=>{};closeGap();
 }
 return {switchCard,scrollCard,removeCard,scroll,finish,settled:()=>pending};
}
'''
