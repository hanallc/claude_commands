"""The main column, the title and the image zoom that every console page shares."""

from __future__ import annotations

import html
import json
import re
import secrets
import time
from collections import deque
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from enum import StrEnum
from functools import cache
from itertools import count
from pathlib import Path

from urllib.parse import urlencode

from scripts.lib import conf
from scripts.lib.user_zone import user_zone
from scripts.production import staff
from scripts.review_links import save_outbox, send_hold, setting_controls
from scripts.review_links.console_paths import console_place_url

ICONS = Path(__file__).with_name("lucide")
QUESTION_WAITING = "The {owner_role} will answer this"
LIST_PAGE_PATH = "/console/list.html"
STUDIO_PAGE_PATH = "/console/studio.html"

# Lucide pencil from github.com/lucide-icons/lucide/blob/main/icons/pencil.svg.
EDIT_PENCIL = (
    '<svg class="lucide lucide-pencil" width="15" height="15" viewBox="0 0 24 24"'
    ' fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"'
    ' aria-hidden="true" focusable="false">'
    '<path d="M21.174 6.812a1 1 0 0 0-3.986-3.987L3.842 16.174a2 2 0 0 0-.5.83l-1.321 4.352'
    'a.5.5 0 0 0 .623.622l4.353-1.32a2 2 0 0 0 .83-.497z"/><path d="m15 5 4 4"/></svg>'
)


def list_row_toggle(number: str, label: str, **attributes: str) -> str:
    """Render the button that opens and closes a List row."""
    fields = "".join(f' {key.replace("_", "-")}="{html.escape(value, quote=True)}"'
                     for key, value in attributes.items())
    return ('<button type="button" class="list-toggle" aria-expanded="false"'
            + f' aria-label="{html.escape(label, quote=True)}"{fields}>'
            + '<span class="list-chevron" aria-hidden="true">›</span>'
            + f'<span class="list-toggle-number">{html.escape(number)}</span></button>')


LIST_ROW_TOGGLE_SCRIPT = """function setListRowToggle(button, expanded, label){
 button.setAttribute('aria-expanded',String(expanded));
 button.setAttribute('aria-label',label);
}
"""


def counted_fold_html(panel_id: str, label: str, count: int, content: str) -> str:
    """Render a closed fold with a count in its label."""
    panel = html.escape(panel_id, quote=True)
    return ('<button type="button" class="list-log-toggle" data-log-toggle aria-expanded="false"'
            + f' aria-controls="{panel}" id="{panel}-toggle"><span class="list-chevron" aria-hidden="true">›</span>'
            + f'{html.escape(label)} <b>{count}</b></button>'
            + f'<div class="list-log-fold" id="{panel}" hidden>{content}</div>')


COUNTED_FOLD_STYLE = '''
.list-log-toggle{display:inline-flex;align-items:center;gap:8px;margin-top:16px;padding:5px 12px;border:1px solid var(--line);
 border-radius:999px;background:transparent;color:var(--ink);font:inherit;font-size:13px;cursor:pointer}
.list-log-toggle b{color:var(--ink-2);font-weight:600}
.list-log-toggle .list-chevron{color:var(--ink-3)}
.list-log-toggle[aria-expanded="true"] .list-chevron{transform:rotate(90deg)}
.list-log-fold{margin-top:10px;padding:12px 16px;border:1px solid var(--line);border-radius:10px;background:var(--card)}
'''

# The save line of a closed text box stands between the box and its buttons, in the style of the help line of a box.
ANSWER_HELP_STYLE = '.answer-help{margin:4px 0 8px;font-size:14px;opacity:.8}'
SAVE_WAIT = '<p class="answer-help" role="status" data-save-wait hidden></p>'

COUNTED_FOLD_SCRIPT = r'''function createCountedFolds(keyFor) {
 const openFolds = new Set();
 function show(button, open) {
  const panel = button.nextElementSibling;
  if (!panel?.matches('.list-log-fold')) return;
  button.setAttribute('aria-expanded', String(open));
  panel.hidden = !open;
 }
 return {
  handleClick(event) {
   if (event.defaultPrevented || event.button !== 0 || !(event.target instanceof Element)) return false;
   const button = event.target.closest('[data-log-toggle]');
   if (!button) return false;
   const open = button.getAttribute('aria-expanded') !== 'true';
   show(button, open);
   const key = keyFor(button);
   if (key) {
    if (open) openFolds.add(key);
    else openFolds.delete(key);
   }
   return true;
  },
  restore(root) {
   for (const button of root.querySelectorAll('[data-log-toggle]')) {
    if (openFolds.has(keyFor(button))) show(button, true);
   }
  }
 };
}
'''


def list_item_fragment(keeper: str, number: int, *, only_item: bool = False) -> str:
    key = f"{keeper}/L{number}"
    fields = {"item": key}
    if only_item:
        fields["key"] = key
    return "#" + urlencode(fields)


def list_tag_fragment(tag: str) -> str:
    """List 2517: show the List filtered for this tag."""
    return "#" + urlencode({"tag": json.dumps([tag])})


_snapshot_sequence = count(1)
_snapshot_generation = secrets.token_hex(12)


def next_snapshot_sequence() -> int:
    return next(_snapshot_sequence)


def snapshot_generation() -> str:
    return _snapshot_generation


OWNER_PAGES = frozenset(("accounts", "alerts", "aws", "builds", "disks", "images", "jack_panel", "list", "machines", "placement_disk",
                         "rebuilds", "review", "settings", "studio", "workflow"))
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


def console_owner(members: staff.StaffSnapshot, identity: staff.StaffId) -> staff.OwnerResolution:
    """Resolve test ownership and keep the existing route for live rows."""
    from scripts.production.development_roles import is_test_kind

    row = members.by_id(identity)
    if row is not None and not is_test_kind(row.kind):
        return staff.LegacyOwner(row)
    return staff.resolve_owner(members, identity)


def owner_row(members: staff.StaffSnapshot, identity: staff.StaffId) -> staff.StaffRow | None:
    """Find the staff row for a console label or document."""
    owner = console_owner(members, identity)
    if isinstance(owner, (staff.StaffOwner, staff.LegacyOwner)):
        return owner.row
    if isinstance(owner, (staff.OwnerFenced, staff.OwnerStopped)):
        return owner.owner.row
    return members.by_id(identity)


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
        owner = owner_row(members, owner.id) or owner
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
    heading = TITLE_ELEMENT.search(content, 0 if page == "jack_panel" else main.end())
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
        for asset in re.finditer(r'<(script|style|template) data-shared[^>]*>(.*?)</\1>', markup, re.S):
            if asset[2].encode() in content:
                markup = markup.replace(asset[0], '', 1)
        if CONSOLE_DIALOG_ASSETS.encode() in content:
            markup = markup.replace(CONSOLE_DIALOG_ASSETS, '', 1)
        content = content.replace(b'</body>', markup.encode() + b'</body>', 1)
    return content


HEADING_MEASURE = '<script>watchPageTop();</script>'
HEADING_STYLE = ('.page-heading{box-sizing:border-box;display:flex;align-items:center;margin-bottom:8px}'
                 + '.page-heading>h1{margin:0}'
                 + '[data-page-actions-beside]+.page-heading{min-height:var(--page-controls-height,0px);'
                 + 'padding-inline-end:var(--page-actions-reserve,0px)}')

# Page content and its sticky bars use z-index 3 or lower. The frozen top uses 4.
# Menus, tooltips and the Builds paused badge use 5 to 10. The Undo stack is above them.
# Modal dialogs and the image zoom use the browser top layer.
PAGE_TOP_STYLE = """
@property --page-top-height{syntax:"*";inherits:false}
:root{scroll-padding-top:var(--page-top-height,0px)}
main:has(>.page-top>.page-status,>.page-top>.page-heading>h1,>div>.page-top>[data-page-top-controls]):not(.page-wide){
max-width:1124px}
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
margin:0;padding:7px;background:var(--card,#1a1a19);color:var(--ink-2,#c3c2b7);border-radius:8px;cursor:pointer}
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
 // The resize observer can run after this read, so measure the frozen top first.
 measurePageActions();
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
 for(const target of document.querySelectorAll('[data-page-top-offset]')) set(target,'--page-top-height',height);
 const panel=top.parentElement;
 if(panel.id==='panel') set(panel,'scroll-padding-top',height+parseFloat(getComputedStyle(panel).paddingTop));
}
function watchPageTop(){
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
 // The parser can add sticky bars after the first resize notification.
 if(document.readyState==='loading') document.addEventListener('readystatechange',()=>{
  if(document.querySelector('[data-page-top-offset]')) measure();
 },{once:true});
}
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
 let frozenBottom=0;
 // On scroll, keep the last measured bottom of the frozen top and move the action copy.
 function place(measure=true){
  if(!windows.length) return;
  const home=pageActionsArea();
  if(!home) return;
  const box=home.getBoundingClientRect(), area=pageActionsBox(home);
  const top=Math.max(box.top,8);
  if(measure){
   const frozen=home.closest('.page-top:has(>[data-page-top-controls])');
   frozenBottom=frozen?.getBoundingClientRect().bottom ?? 0;
  }
  const bottom=Math.max(top+area.height,frozenBottom);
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
   const value=entry.meets ? bottom+'px' : '';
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


# Item 941: one icon and one color for each item type, for the List rows and the New item dialog.
ITEM_TYPE_STYLES = {"bug": ("bug", "#ed876b"), "enhancement": ("sparkles", "#efbd63"), "feature": ("zap", "#78b8fa"),
                    "investigation": ("microscope", "#1cc1b5"), "proposal": ("lamp", "#ed7da9"),
                    "question": ("circle-help", "#af90ed"), "task": ("list-checks", "#4fd1d9")}

NEW_MARK_STYLE = """
.new-mark{display:grid;place-items:center;margin-left:auto;color:light-dark(#2849a3,#c2d4ff)}
.new-mark svg{width:14px;height:14px;fill:currentColor}
:root[data-theme="contrast"] .new-mark{color:#8cd2ff}
"""


def icon_svg(name: str) -> str:
    """Read a Lucide icon without a path outside the icon folder."""
    if not re.fullmatch(r"[a-z][a-z-]*", name):
        raise ValueError(f"unsupported console icon: {name}")
    source = (ICONS / f"{name}.svg").read_text(encoding="utf-8")
    return source[source.index("<svg"):].replace("<svg", '<svg aria-hidden="true" focusable="false"', 1)


@dataclass(frozen=True)
class ItemTypeArtwork:
    reference: str
    symbol: str


@cache
def _item_type_artwork(name: str) -> ItemTypeArtwork:
    start, _, rest = icon_svg(name).partition(">")
    shapes, _, _ = rest.partition("</svg>")
    return ItemTypeArtwork(reference=f'{start}><use href="#item-type-{name}"/></svg>',
                           symbol=f'<symbol id="item-type-{name}" viewBox="0 0 24 24">{shapes}</symbol>')


def item_type_icon(name: str) -> str:
    """Draw an icon from the page's item type symbols."""
    return _item_type_artwork(name).reference


def item_type_symbols() -> str:
    """Define the icons for all item types, including rows loaded later."""
    symbols = ''.join(_item_type_artwork(name).symbol for name, _ in ITEM_TYPE_STYLES.values())
    return ('<svg width="0" height="0" style="position:absolute" aria-hidden="true" focusable="false">'
            + symbols + '</svg>')


# Register the Console handler before the Review links appear.
CONSOLE_LINK_SCRIPT = """<script>
if (window.frameElement?.consoleLinkHandler) {
 document.addEventListener('click', window.frameElement.consoleLinkHandler);
}
</script>"""


def warning_box(words: str) -> str:
    """The one warning box at the top of a console page; empty when there is no warning."""
    if not words:
        return ''
    return f'<div class="page-warning" role="alert" data-page-warning><b>Warning</b><span>{html.escape(words)}</span></div>'


def title(text: str, page: str, version: str = "", *, status_companion: str = "",
          frozen_controls: str = "", status_options: Mapping[str, object] | None = None, warning: str = "") -> str:
    """Build the warning box, the title, refresh status, and optional frozen controls."""
    options = dict(status_options) if status_options is not None else {}
    if status_options is None:
        settings = conf.read_or_repository("console")
        status_page = "list" if page == "studio" else page
        options.update(roundTripLimit=settings.number("status.round_trip_limit_seconds"),
                       renderLimit=settings.number("status.render_limit_seconds"),
                       readingDelay=settings.number("status.reading_delay_seconds"),
                       ageLimit=settings.number(f"status.{status_page}.age_limit_seconds"), zone=str(user_zone()))
        if status_page in {"list", "review", "accounts", "images"}:
            options["typingQuietSeconds"] = typing_quiet_seconds()
    icons = ''.join(f'<span data-status-icon="{state}"' + ('' if state == 'Reading' else ' hidden')
                    + '>' + icon_svg(icon) + '</span>' for state, icon in (
                        ('Live', 'radio'), ('Reading', 'loader-circle'), ('Late', 'clock-alert'),
                        ('Failed', 'triangle-alert'), ('Paused', 'circle-pause')))
    heading = f'<h1 class="page-title">{html.escape(text)}</h1>'
    controls = f'<div data-page-top-controls>{frozen_controls}</div>' if frozen_controls else ''
    return ((CONSOLE_LINK_SCRIPT if page == "review" else '') + warning_box(warning) + PAGE_TOP + heading
            + '<p class="page-status" data-page-status data-state="Reading" role="status" aria-live="off" '
            + f'data-status-options="{html.escape(json.dumps(options), quote=True)}" '
            + (f'data-script-version="{version}" ' if version else '') + 'data-page-facts>'
            + '<span class="page-status-state">' + icons + '<span data-status-word>Reading…</span></span>'
            + '<span data-status-age hidden></span><span data-status-trip hidden></span>'
            + '<span data-status-render hidden></span><span data-status-reason hidden></span>'
            + '<span class="page-status-announcement" aria-live="polite" data-status-announcement></span></p>'
            + status_companion + controls + '</div>'
            + PAGE_TOP_SCRIPT + HEADING_MEASURE)


def typing_quiet_seconds() -> float:
    return conf.read_or_repository("review_links").value(
        "page_typing_quiet_seconds", lambda value: float(conf.decimal(value)), default=2.0)


def recent_render_times() -> deque[float]:
    """Keep the last ten successful build times for the status line."""
    return deque(maxlen=10)


def rendered(content: bytes, started: float, read_at: float, *, sequence: int = 0) -> bytes:
    """Attach the measured server build time and the data read time."""
    facts = f'data-page-facts data-read-at="{read_at:.6f}" data-render-seconds="{time.perf_counter() - started:.6f}"'
    if sequence:
        facts += f' data-snapshot-sequence="{sequence}" data-snapshot-generation="{snapshot_generation()}"'
    return content.replace(b'data-page-facts', facts.encode(), 1)


def action_failure(notice: str | None, message: str = "") -> str:
    identity = f' id="{html.escape(notice, quote=True)}"' if notice else ""
    hidden = " hidden" if not message else ""
    return f'<p class="action-failure"{identity} role="alert"{hidden}>{html.escape(message)}</p>'


ACTION_STATUS_SCRIPT = r'''function showActionFailure(status,message=''){
 if(status.textContent!==message) status.textContent=message;
 status.hidden=!message;
}
'''


# Commands outside the outbox still report faults.
PAGE_SAVE_REPORT_PATH = "/console/page-save-report"
PAGE_SAVE_SCRIPT = ("const pageSaveReportPath=" + json.dumps(PAGE_SAVE_REPORT_PATH) + r''';
const failedPages=new Set();
const pageSaveFetch=window.fetch.bind(window);
class PageSaveRefusal extends Error{}
// The server marks a failed action that it does not repeat. The page sends one fault report for it.
class PageActionFault extends Error{}
async function pageSaveReply(response){
 let reply;
 try{reply=await response.json();}catch{throw new Error('The server reply is unreadable.');}
 if(response.ok) return reply;
 const reason=typeof reply?.reason==='string' && reply.reason ? reply.reason : 'HTTP '+response.status;
 if(reply?.fault) throw new PageActionFault(reason);
 throw response.status<500 ? new PageSaveRefusal(reason) : new Error(reason);
}
async function reportPageSave(page,report,command=false){
 if(!command && report.outcome==='failed') failedPages.add(page);
 const response=await pageSaveFetch(pageSaveReportPath,{method:'POST',signal:AbortSignal.timeout(10000),
  body:new URLSearchParams({page,outcome:report.outcome,reason:report.reason,attempt:report.attempt})});
 const reply=await response.json();
 if(!response.ok) throw new Error(reply?.reason || 'HTTP '+response.status);
 if(!command && report.outcome==='saved') failedPages.delete(page);
 return typeof reply?.save_fault==='string' ? reply.save_fault : '';
}
// Only account commands outside the outbox need a persistent fault report.
const accountFaultKey='console-account-command-fault';
function accountFault(){
 try{return JSON.parse(localStorage.getItem(accountFaultKey));}catch{return null;}
}
let commandFault=accountFault();
async function reportCommand(page,report){
 commandFault=report;
 try{localStorage.setItem(accountFaultKey,JSON.stringify(report));}catch{}
 const notice=await reportPageSave(page,report,true);
 if(commandFault===report && accountFault()?.attempt===report.attempt){
  try{
   if(report.outcome==='saved') localStorage.removeItem(accountFaultKey);
   else localStorage.setItem(accountFaultKey,JSON.stringify({...report,sent:true}));
  }catch{}
 }
 if(commandFault===report && report.outcome==='saved') commandFault=null;
 return notice;
}
function noteAccountSuccess(page){
 if(commandFault || accountFault()) void reportCommand(page,{outcome:'saved',reason:'',attempt:newPageSaveAttempt()}).catch(()=>{});
}
function showAccountFailure(status,page,error,line){
 return showSaveFailure(status,page,error,line,reportCommand);
}
if(commandFault && !commandFault.sent) void reportCommand('Accounts',commandFault).catch(()=>{});
function newPageSaveAttempt(){
 return Array.from(crypto.getRandomValues(new Uint8Array(16)),byte=>byte.toString(16).padStart(2,'0')).join('');
}
function pageSaveLine(error){
 return error?.message || String(error);
}
// The promise gives the full line, with the fault report notice, for a page that shows the line again later.
async function showSaveFailure(status,page,error,line=pageSaveLine(error),report=reportPageSave){
 showActionFailure(status,line);
 if(error instanceof PageSaveRefusal) return line;
 let shown;
 try{
  const notice=await report(page,{outcome:'failed',reason:line,attempt:newPageSaveAttempt()});
  shown=notice ? line+' '+notice : line;
 }catch{shown=line;}
 if(status.textContent===line) showActionFailure(status,shown);
 return shown;
}
function noteSaveSuccess(page){
 if(failedPages.has(page)) void reportPageSave(page,{outcome:'saved',reason:'',attempt:newPageSaveAttempt()}).catch(()=>{});
}
''')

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


# Callers outside the outbox still use the timeout helper.
SAVE_TIMEOUT_SCRIPT = r'''function saveTimeoutWords(){return '';}
'''
# The HTML parser discards an incomplete marker start tag.
STUDIO_DETAIL_END = '<meta data-studio-detail-complete="">'
_DETAIL_END = STUDIO_DETAIL_END.encode()
_DETAIL_BODY_START = b'<body>'
_DETAIL_SUFFIX = _DETAIL_BODY_START + _DETAIL_END
DETAIL_END_SCRIPT = ('\nconst studioDetailEnd=' + json.dumps(STUDIO_DETAIL_END)
                     + ';\nconst studioDetailSuffix=' + json.dumps(_DETAIL_SUFFIX.decode()) + r''';
function hasDetailEnd(text){return text.endsWith(studioDetailEnd);}
async function readReviewPage(url,options,newSignal){
 for(;;){
  const response=await fetch(url,options);
  if(response.status!==503 || (await response.clone().json().catch(()=>null))?.code!=='starting') return response;
  await new Promise(resolve=>setTimeout(resolve,2000));
  options={...options,signal:newSignal()};
 }
}
async function readCompleteDetail(response,unavailable){
 const text=await response.text();
 if(!hasDetailEnd(text)) throw new Error(unavailable);
 const suffix=text.endsWith(studioDetailSuffix) ? studioDetailSuffix : studioDetailEnd;
 return text.slice(0,-suffix.length);
}
''')


def complete_detail(content: bytes) -> bytes:
    """Mark the end of a complete HTML response."""
    if content.endswith(_DETAIL_SUFFIX):
        return content
    trimmed = content.rstrip(b' \t\r\n\f')
    if trimmed.endswith(_DETAIL_END):
        content = trimmed[:-len(_DETAIL_END)].removesuffix(_DETAIL_BODY_START) + content[len(trimmed):]
    # A body start keeps the marker in the body of a title-only page.
    return content + _DETAIL_SUFFIX


TYPING_QUIET_SCRIPT = r'''function pageTypingPause(seconds){
 const quietTime=seconds*1000;
 const textField=field=>field?.isContentEditable ||
  (!field?.readOnly && !field?.disabled && (field?.tagName==='TEXTAREA' ||
   field?.tagName==='INPUT' && /^(text|search|email|tel|url|password|number)$/.test(field.type)));
 let lastLetter=-Infinity;
 if(quietTime>0) document.addEventListener('input',event=>{
  if(event.data && (event.inputType==='insertText' || event.inputType==='insertCompositionText') &&
   textField(event.target)) lastLetter=performance.now();
 },true);
 const typingDelay=()=>textField(document.activeElement) ? quietTime-(performance.now()-lastLetter) : 0;
 // The feedback pane of the image zoom writes to a card of the page, so the card stays while the pane is open.
 async function waitUntilQuiet(current){
  while(current()){
   const delay=typingDelay();
   if(document.feedbackPane) await document.feedbackPane.promise;
   else if(delay>0) await new Promise(resolve=>setTimeout(resolve,Math.ceil(delay)));
   else return;
  }
 }
 return (current=()=>true)=>{
  if((document.feedbackPane || typingDelay()>0) && current()) return waitUntilQuiet(current);
 };
}
'''


REFRESH_SCRIPT = TYPING_QUIET_SCRIPT + r'''// Only what the user can see now holds a script reload: a field with unsaved text, an open dialog, menu or picker, or a selection.
function pageHoldsInput(){
 const shown=node=>node.checkVisibility ? node.checkVisibility() : node.getClientRects().length>0;
 if([...document.querySelectorAll('dialog[open],[role=dialog],[role=menu]')].some(shown)) return true;
 // A selection in a hidden row or a closed dialog has no client rects, so it does not hold the reload.
 const selection=getSelection();
 if(selection && !selection.isCollapsed && selection.rangeCount && selection.getRangeAt(0).getClientRects().length) return true;
 // The address restores a [data-reload-safe] field after a short wait, so its text is a draft only while it has focus.
 const draft=field=>!field.hasAttribute('data-reload-safe') || field===document.activeElement && document.hasFocus();
 return [...document.querySelectorAll('textarea,input:is([type=text],[type=search],[type=url],[type=email],[type=number],:not([type]))')]
  .some(field=>!field.readOnly && shown(field) && field.value!==field.defaultValue && draft(field));
}
// A fragment from a changed page script can need a newer script than this page runs.
// Each page refresh calls this first, before any page early return.
// `page` is the fetched page, or the script version that a JSON read names (none from an older server).
// `held` is the page's own hold, such as a save in flight; pageHoldsInput always adds the visible edit.
// Returns refresh facts when the fresh page has another script version, else null.
// A held reload returns an empty busy reason, so the status shows no hold text and keeps its data time.
// The page keeps the held reload and loads the newer page as soon as the hold ends.
let pageReloadHeld=null,pageReloadListening=false;
function reloadForNewScript(page,held=()=>false){
 const version=root=>root.querySelector('[data-page-status]')?.dataset.scriptVersion;
 const fresh=page instanceof Document ? version(page) : page,own=version(document);
 if(!fresh || !own || fresh===own){pageReloadHeld=null;return null;}
 if(held() || pageHoldsInput()){pageReloadHeld=held;listenForHoldEnd();return {busy:''};}
 location.reload();
 return pageRefreshFacts();
}
// The 1 s status clock, an edit, a dialog close, a selection change and each save end call this.
function reloadWhenHoldEnds(){
 if(pageReloadHeld && !pageReloadHeld() && !pageHoldsInput()){pageReloadHeld=null;location.reload();}
}
// The first held reload adds these listeners, so the script has no top-level page effects.
// The bubble phase lets the page's own handlers run first. A close event does not bubble, so its check waits one task.
function listenForHoldEnd(){
 if(pageReloadListening) return;
 pageReloadListening=true;
 for(const name of ['input','change','selectionchange']) document.addEventListener(name,reloadWhenHoldEnds);
 document.addEventListener('close',()=>setTimeout(reloadWhenHoldEnds,0),true);
}
function pageRequestSeconds(){
 return Number(document.querySelector('[data-request-timeout-seconds]')?.dataset.requestTimeoutSeconds);
}
// A save fetch ends after the page_request_timeout_seconds that the page writes in data-request-timeout-seconds.
// So a save in flight holds a script reload for a limited time.
function pageRequestSignal(){
 return AbortSignal.timeout(pageRequestSeconds()*1000);
}
''' + SAVE_TIMEOUT_SCRIPT + r'''function pageRefreshFacts(page=document){
 const line=page.querySelector('[data-page-status]');
 if(!line || !line.dataset.readAt) throw new Error('The page has no data time.');
 return {readAt:Number(line.dataset.readAt),renderSeconds:Number(line.dataset.renderSeconds),
  renderMedian:line.dataset.renderMedian,renderCount:line.dataset.renderCount,failure:line.dataset.readError,
  sequence:Number(line.dataset.snapshotSequence),generation:line.dataset.snapshotGeneration};
}
function snapshotOrder(){
 let {sequence:newest,generation}=pageRefreshFacts();
 const retired=new Set();
 return facts=>{
  if(!facts?.generation || !Number.isSafeInteger(facts.sequence) || facts.sequence<1) return false;
  if(facts.generation!==generation){
   if(retired.has(facts.generation)) return false;
   retired.add(generation);generation=facts.generation;newest=0;
  }
  if(facts.sequence<newest) return false;
  newest=facts.sequence;
  return true;
 };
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
 const hiddenAncestor=()=>{
  for(let frame=window.frameElement?.ownerDocument?.defaultView?.frameElement;
      frame;frame=frame.ownerDocument?.defaultView?.frameElement)
   if(frame.hidden) return true;
  return false;
 };
 const pageHidden=()=>hidden() || hiddenAncestor();
 const frame=()=>new Promise(resolve=>requestAnimationFrame(()=>requestAnimationFrame(resolve)));
 const typingPause=pageTypingPause(options.typingQuietSeconds || 0);
 let last=null,failure='',reading=false,busy='',heldBeforeData='';
 let request=0,active=false,started=0,pending=null,timer,clock,delay;
 let trip=null,state='',nextAt=0;
 const duration=value=>Number(value)<10 ? Number(value).toFixed(2) : Number(value).toFixed(0);
 const held=()=>pageHidden() ? 'This page is hidden.' : document.feedbackPane ? 'You have text in a field.' : hold();
 function setStatusLimits(value){
  if(!line || !value || value===line.dataset.statusOptions) return;
  const {roundTripLimit,renderLimit,readingDelay,ageLimit}=JSON.parse(value);
  Object.assign(options,{roundTripLimit,renderLimit,readingDelay,ageLimit});
  line.dataset.statusOptions=value;
 }
 function draw(){
  if(!line) return;
  const reason=held(),age=last ? Math.max(0,Math.floor(Date.now()/1000-last.readAt)) : 0;
  // An on-demand page can report a server answer separately from the data time.
  const unanswered=last ? Math.max(0,Math.floor(Date.now()/1000-(last.answeredAt ?? last.readAt))) : 0;
  const next=reason ? 'Paused' : failure ? 'Failed' : last && unanswered>options.ageLimit ? 'Late'
   : busy || last?.busy || heldBeforeData ? 'Paused' : reading || !last ? 'Reading' : 'Live';
  line.dataset.state=next;
  line.querySelectorAll('[data-status-icon]').forEach(icon=>icon.hidden=icon.dataset.statusIcon!==next);
  line.querySelector('[data-status-word]').textContent=next==='Reading' ? 'Reading…' : next;
  if(next!==state){line.querySelector('[data-status-announcement]').textContent=next;state=next;}
  const part=(key,text)=>{const node=line.querySelector('[data-status-'+key+']');node.hidden=!text;node.textContent=text;return node;};
  part('age',last ? age<60 ? age+' s ago' : Math.floor(age/60)+' min ago' : '');
  const why=next==='Paused' ? busy || last?.busy || heldBeforeData || reason : next==='Failed' ? failure : next==='Late' ? 'The feed has stopped.' : '';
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
  // A busy answer without data keeps the shown data and counts as an answer now, as setStatus does.
  // A page hold does not keep it back, because it has no new data. Before the first data, it shows only its reason.
  const status=value.readAt===undefined;
  if(status){
   if(!last){heldBeforeData=value.busy;failure='';reading=false;draw();return;}
   value={...last,busy:value.busy,answeredAt:Date.now()/1000};
  }else heldBeforeData='';
  if(!Number.isFinite(value.readAt) || !Number.isFinite(value.renderSeconds)) throw new Error('The data has no render time.');
  if(initial){last=value;if(line) line.dataset.renderSeconds=value.renderSeconds;failure=value.failure || '';draw();}
  await frame();if(own!==request) return;
  if(held() && !status){pending={value,began,own};draw();return;}
  const {aroundStatusDraw,...facts}=value;
  last=facts;if(line) line.dataset.renderSeconds=facts.renderSeconds;
  trip=(performance.now()-began)/1000;failure=facts.failure || '';reading=false;pending=null;
  if(aroundStatusDraw) aroundStatusDraw(draw); else draw();
  }catch(error){failed(error,own);}
 }
 async function refresh(supersede=false){
  if(hidden()){draw();return;}
  if(hiddenAncestor()){draw();return;}
  if(active && !supersede) return;
  const own=++request,current=()=>own===request;
  const pauseForTyping=()=>typingPause(current);
  active=true;clearTimeout(delay);
  try{
   const pause=pauseForTyping();
   if(pause) await pause;
   if(!current() || pageHidden()) return;
   const began=performance.now();started=began;
   if(!last) reading=true;
   delay=setTimeout(()=>{if(current()){reading=true;draw();}},options.readingDelay*1000);
   draw();
   const value=await load(supersede,current,pauseForTyping);
   if(current() && value) await present(value,began,own);
  }catch(error){failed(error,own);}
  finally{if(current()){active=false;clearTimeout(delay);reading=false;draw();}}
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
  reloadWhenHoldEnds();
  if(pending && !held()){const value=pending;pending=null;void present(value.value,value.began,value.own);}
  draw();
 }
 function restart(){
  clearInterval(timer);clearInterval(clock);
  const period=Number(seconds());nextAt=performance.now()+period*1000;
  clock=setInterval(changed,1000);
  if(!pageHidden() && period>0) timer=setInterval(()=>{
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
 return {restart,refresh,changed,abandon,setBusy,setStatusLimits,pageHidden};
}
'''

CODE_FENCE_CLOSE = r"[ \t]*(?P=fence)[ \t]*\r?$"
CODE_BLOCK = re.compile(
    rf"(?m)^[ \t]*(?:(?P<fence>`{{3,}}+)[^`\n]*\n(?:(?!{CODE_FENCE_CLOSE})[^\n]*+\n)*+{CODE_FENCE_CLOSE}"
    + r"|`([^`\n]+)`[ \t]*\r?$)"
)


def code_block_run(text: str) -> tuple[re.Match[str], ...]:
    """Find consecutive code blocks when the text has no prose."""
    blocks: list[re.Match[str]] = []
    start = 0
    for block in CODE_BLOCK.finditer(text):
        if text[start:block.start()].strip():
            return ()
        blocks.append(block)
        start = block.end()
    return () if text[start:].strip() else tuple(blocks)


def code_block_html(block: re.Match[str]) -> str:
    """Build a code block with the shared copy button."""
    if (inline := block[2]) is not None:
        return copy_code_block(inline)
    _, _, after_opening = block[0].partition("\n")
    body, _, _ = after_opening.rpartition("\n")
    return copy_code_block(body.removesuffix("\r"))


def copy_code_block(text: str) -> str:
    """Show plain text with the shared copy button."""
    return ('<div class="code-block"><pre><code>' + html.escape(text)
            + '</code></pre>' + COPY_BUTTON + '</div>')


def refused_command_detail(command: str, *, tool: str = "", reason: str = "") -> str:
    """Keep a refused command, its tool and the permission check reason in one closed detail."""
    label = f'<div class="refusal-tool">{html.escape(tool)}</div>' if tool else ''
    words = f'<p class="refusal-reason">{reason}</p>' if reason else ''
    return ('<details class="refusal-command"><summary>Refused command</summary><div class="refusal-code">'
            + words + label + copy_code_block(command) + '</div></details>')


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
.page-owner button,.button-outline{border:1px solid color-mix(in srgb,var(--ink,CanvasText) 50%,var(--card,Canvas))}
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
.page-warning{display:flex;align-items:baseline;gap:12px;margin:0 0 16px;padding:12px 16px;border-radius:10px;
font:15px/1.45 system-ui,sans-serif;color:var(--ink,CanvasText);
border:1px solid color-mix(in srgb,var(--warning) 45%,var(--line));background:color-mix(in srgb,var(--warning) 8%,var(--card))}
.page-warning b{color:var(--warning);font-size:12px;font-weight:700;letter-spacing:.08em;text-transform:uppercase;white-space:nowrap}
[data-send-pending],[data-send-held],[data-record-motion]:has([data-send-held]){display:none!important}
.page-status>[hidden],.page-status [hidden]{display:none!important}
.page-status>span:not(.page-status-announcement){white-space:nowrap;display:inline-flex;align-items:center;gap:6px}
.page-status>span:not(.page-status-announcement):has(~span:not([hidden],.page-status-announcement))::after{
 content:'·';margin:0 12px 0 6px;color:var(--ink-3);font-weight:400}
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


class SendWithoutName(StrEnum):
    SAVE_ONLY = "save without a send"
    UNAVAILABLE = "receiver name unavailable"


@dataclass(frozen=True)
class SendTo:
    """The displayed name of the send destination."""

    name: str

    def __post_init__(self) -> None:
        if not self.name.strip():
            raise ValueError("A send destination needs a name.")


type SendReceiver = SendTo | SendWithoutName


@dataclass(frozen=True)
class SendControl:
    label_html: str
    attributes: str


def send_control(label: str, receiver: SendReceiver, *, show_receiver: bool = False) -> SendControl:
    """Use one receiver name for the control and its send message."""
    if receiver is SendWithoutName.SAVE_ONLY:
        return SendControl(html.escape(label), ' data-send-receiver=""')
    if receiver is SendWithoutName.UNAVAILABLE:
        return SendControl(html.escape(label), "")
    receiver_html = html.escape(receiver.name, quote=True)
    attributes = f' data-send-receiver="{receiver_html}"'
    if show_receiver:
        label = f"{label} {receiver.name}" if label else receiver.name
    else:
        attributes += f' aria-label="{html.escape(label, quote=True)}, {receiver_html}"'
    return SendControl(html.escape(label), attributes)


def send_button(label: str, receiver: SendReceiver, attributes: str, *, show_receiver: bool = False,
                with_words: SendReceiver = SendWithoutName.UNAVAILABLE) -> str:
    control = send_control(label, receiver, show_receiver=show_receiver)
    alternative = ""
    if with_words is not SendWithoutName.UNAVAILABLE:
        named = send_control("", with_words, show_receiver=True)
        alternative = f'<template data-send-with-words{named.attributes}></template>'
    return f'<button{control.attributes} {attributes}>{control.label_html}{alternative}</button>'


def verdict_button(item_type: VerdictItemType, action: VerdictAction, *,
                   primary: bool = False, selected: bool = False, suggested: bool = False,
                   receiver: SendReceiver = SendWithoutName.UNAVAILABLE,
                   with_words: SendReceiver = SendWithoutName.UNAVAILABLE) -> str:
    """Render the verdict for a change or a List repair."""
    label = "Works" if action is VerdictAction.WORKS else NEGATIVE_VERDICT_LABELS[item_type]
    pressed = 'aria-pressed="true" ' if selected else ""
    highlight = 'data-suggested ' if suggested else ""
    style = ' class="primary"' if primary else ""
    return send_button(label, receiver, f'{pressed}{highlight}name="{item_type}" value="{action}"{style}',
                       with_words=with_words)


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
 width: min(var(--console-dialog-width-limit, 560px), calc(100vw - 32px)); max-width: none;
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
.console-dialog-frame > header [data-close], .console-close {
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


DIALOG_ROOT_SCRIPT = '''
var openDialogsByRootAttribute=openDialogsByRootAttribute ?? new Map();
function trackDialogRoot(dialog,attribute,match='[open]',attributes=['open']){
 let open=openDialogsByRootAttribute.get(attribute);
 if(!open){open=new Set();openDialogsByRootAttribute.set(attribute,open);}
 const root=dialog.ownerDocument.documentElement;
 const sync=()=>{
  if(dialog.isConnected && dialog.matches(match)) open.add(dialog);
  else open.delete(dialog);
  root.toggleAttribute(attribute,open.size>0);
 };
 new MutationObserver(sync).observe(dialog,{attributes:true,attributeFilter:attributes});
 sync();
 return sync;
}
'''


CONSOLE_DIALOG_SCRIPT = DIALOG_ROOT_SCRIPT + '''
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


# A page outside the Studio shows one List item in the Studio's own item overlay (List 2626).
# The frame holds the Studio page in its item-only mode, so the item has the Studio code and style.
STUDIO_CARD_HOST = ('<style>iframe[data-studio-card-host]{position:fixed;inset:0;width:100%;height:100%;'
                    + 'border:0;background:transparent;z-index:2147483647}'
                    + 'iframe[data-studio-card-host]:not([data-open]){visibility:hidden;pointer-events:none}</style>'
                    + '<script>' + r'''
// prepare() loads the Studio once, so a later open() shows the item at once. release() removes the frame.
var studioCard=studioCard ?? (()=>{
 let frame=null,returnFocus=null,pending=null;
 const ready=()=>frame?.contentWindow?.studioCardOnly;
 const show=()=>{
  if(!pending || !ready()) return;
  frame.toggleAttribute('data-open',true);
  frame.focus();
  ready().open(pending);
  pending=null;
 };
 function prepare(){
  if(frame) return;
  frame=document.createElement('iframe');
  frame.setAttribute('data-studio-card-host','');
  frame.title='List item';
  frame.addEventListener('studio-card-ready',show);
  frame.addEventListener('studio-card-closed',()=>{
   frame.removeAttribute('data-open');
   const target=returnFocus;returnFocus=null;
   target?.focus({preventScroll:true});
  });
  frame.src=''' + json.dumps(STUDIO_PAGE_PATH) + r''';
  document.body.append(frame);
 }
 // key is the List key "<keeper>/L<number>"; focus returns to returnTo when the item closes.
 function open(key,returnTo){
  prepare();
  returnFocus=returnTo ?? document.activeElement;
  pending=key;
  show();
 }
 function release(){
  frame?.remove();
  frame=null;pending=null;returnFocus=null;
 }
 return {prepare,open,release};
})();
''' + '</script>')


LIST_ITEM_DIALOG = (
    CONSOLE_LINK_SCRIPT + '<style>#review-bug-dialog{width:min(1060px,calc(100vw - 32px))}'
    + '#review-bug-dialog .review-bug-content{display:flex;padding:0}'
    + '#review-bug-dialog iframe{width:100%;height:72dvh;border:0}</style>'
    + console_dialog('review-bug-dialog', 'review-bug-title', 'List item',
                     '<iframe title="List item"></iframe>', body_class='review-bug-content'))

LIST_ITEM_DIALOG_SCRIPT = r'''
const bugDialog=document.getElementById('review-bug-dialog'),bugFrame=bugDialog.querySelector('iframe');
let bugOrigin;
bindConsoleDialog(bugDialog,()=>bugDialog.close());
bugDialog.addEventListener('close',()=>{
 bugFrame.removeAttribute('src');
 const {link,key}=bugOrigin ?? {};
 let target=link;
 if(key && !link.isConnected){
  const card=document.querySelector('[data-list-item-focus="'+CSS.escape(key)+'"]');
  const selector='a[data-review-item-link][href="'+CSS.escape(link.getAttribute('href'))+'"]';
  target=card?.querySelector(selector) ?? card;
 }
 target?.focus({preventScroll:true});
 bugOrigin=null;
});
bugFrame.addEventListener('load',()=>bugFrame.contentDocument?.addEventListener('keydown',event=>{
 if(event.key==='Escape' && !event.defaultPrevented && !event.isComposing &&
  !bugFrame.contentDocument.querySelector('dialog[open]')) bugDialog.close();
}));
document.addEventListener('click',event=>{
 const link=event.target.closest('a[data-review-item-link]');
 if(!link || event.defaultPrevented || event.button!==0 || event.metaKey || event.ctrlKey ||
  event.shiftKey || event.altKey) return;
 event.preventDefault();
 bugOrigin={link,key:link.closest('[data-list-item-focus]')?.dataset.listItemFocus};
 bugFrame.src=link.href;
 bugDialog.showModal();
});
'''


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


COPY_ICONS = '''
<svg data-copy-icon width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor"
stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">
<rect width="14" height="14" x="8" y="8" rx="2" ry="2"/>
<path d="M4 16c-1.1 0-2-.9-2-2V4c0-1.1.9-2 2-2h10c1.1 0 2 .9 2 2"/></svg>
<svg data-copied-icon hidden width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor"
stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">
<path d="M20 6 9 17l-5-5"/></svg>'''
COPY_BUTTON = '<button type="button" data-copy-code aria-label="Copy code" title="Copy">' + COPY_ICONS + '</button>'

COPY_STYLE = '''
.code-block{position:relative;margin:16px 0}
.code-block pre{margin:0;padding-right:48px}
.code-block [data-copy-code]{position:absolute;top:6px;right:6px;display:grid;place-items:center;
box-sizing:border-box;width:28px;min-height:28px;height:28px;padding:4px;margin:0;border:0;border-radius:4px;
background:transparent;color:inherit;opacity:.55;cursor:pointer;user-select:none}
.code-block:hover [data-copy-code]:where(:enabled),.code-block [data-copy-code]:focus-visible{opacity:1}
.code-block [data-copy-code]:focus-visible{background:#8882}
[data-copy-code] [hidden]{display:none}
'''

COPY_SCRIPT = r'''(() => {
const resultMs=2000, states=new WeakMap();
function show(button,copied,failed=false){
 const label=button.querySelector('[data-copy-label]');
 if(label) label.textContent=failed ? 'Copy failed' : copied ? 'Copied' : 'Copy';
 else{
  button.setAttribute('aria-label',failed ? 'Copy failed' : 'Copy code');
  button.title=failed ? 'Copy failed' : 'Copy';
 }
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
 const button=event.target instanceof Element ? event.target.closest('[data-copy-code],[data-copy-text]') : null;
 if(!button) return;
 const source=button.hasAttribute('data-copy-text') ? document.getElementById(button.dataset.copyText)
  : button.closest('.code-block')?.querySelector('pre code');
 if(!source) return;
 const state=states.get(button) || {timer:0,request:0};states.set(button,state);
 clearTimeout(state.timer);const request=++state.request;
 let copied=false;
 try{
  if(navigator.clipboard?.writeText) await navigator.clipboard.writeText(source.textContent);
  else copyText(source.textContent);
  copied=true;
 }catch{}
 if(request!==state.request) return;
 show(button,copied,!copied);state.timer=setTimeout(()=>show(button,false),resultMs);
});
})();'''

# A plain click on a data-image-zoom link opens its image in a panel over the page (item 707).
# The panel spans the area of the image, such as the item with its log, so more of the image shows.
# It starts at Fit. The + and - tools and keys, or a click on the image, step it from Fit up to 4x.
# A click keeps the point under the pointer in place. A click at 4x returns to Fit.
# A mouse drags an image larger than the panel, with a hand cursor; touch and trackpads scroll it.
# Escape, the close tool or a click outside the panel closes it and returns focus to the link.
# A click with a modifier key, or any other button, keeps the browser's link action.
# In a data-image-zoom-group, the left and right arrow keys and the arrow buttons show the previous
# and next image, and a badge names the shown image (Before or After for a pair).
# A button's hover tip names its key (the ◀ and ▶ keys on a Mac) and the image it shows.
# A touch screen has no hover, so a tap only moves and never shows a tip that names a key.
# The zoom keeps hrefs, not link nodes, so a page refresh while it is open changes nothing.
# From the press on Crop until the zoom closes, a page refresh waits (pageTypingPause).
# Crop attaches a part of the image to the feedback box of the image, on the path of a pasted picture (pasted_image.py).
# The pane beside the panel has a second box of the same draft. Its buttons are copies that press the buttons of the page.
ZOOM_STYLE = '''
:root[data-image-zoom-open]{overflow:hidden;scrollbar-gutter:stable}
[data-image-zoom]{cursor:zoom-in}
[data-image-zoom-dialog]{position:fixed;inset:0;box-sizing:border-box;width:100vw;height:100dvh;
max-width:none;max-height:none;margin:0;padding:0;border:0;background:#0006;outline:none;overflow:hidden}
[data-image-zoom-dialog][open]{display:block}
[data-image-zoom-dialog]::backdrop{background:transparent}
[data-image-zoom-panel]{position:absolute;box-sizing:border-box;display:flex;flex-direction:column;
border:1px solid var(--line,#34332f);border-radius:8px;background:var(--card,#1a1a19);color:var(--ink,#f0efec);
box-shadow:0 8px 32px #0008;overflow:hidden}
[data-image-zoom-tools]{display:flex;flex:none;align-items:center;gap:4px;padding:6px 8px;
border-bottom:1px solid var(--line,#34332f)}
[data-image-zoom-dialog] [data-image-zoom-badge]{min-width:0;padding:2px 8px;border-radius:6px;background:var(--hover,#242422);
font:600 13px/20px system-ui,sans-serif;white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
[data-image-zoom-gap]{flex:1}
[data-image-zoom-tool],[data-image-zoom-step]{position:relative;display:grid;flex:none;place-items:center;box-sizing:border-box;
width:28px;height:28px;margin:0;padding:0;border:0;border-radius:6px;background:none;color:inherit;cursor:pointer}
:is([data-image-zoom-tool],[data-image-zoom-step]):not([disabled]):is(:hover,:focus-visible){background:var(--hover,#242422)}
:is([data-image-zoom-tool],[data-image-zoom-step])[disabled]{opacity:.3;cursor:default}
:is([data-image-zoom-step],[data-image-zoom-tool])[hidden]{display:none}
:is([data-image-zoom-tool],[data-image-zoom-step]) svg{width:18px;height:18px}
[data-image-zoom-level]{min-width:40px;text-align:center;font:600 13px/20px system-ui,sans-serif;
font-variant-numeric:tabular-nums}
[data-image-zoom-tip]{position:absolute;top:calc(100% + 10px);left:0;z-index:1;padding:7px 11px;border-radius:6px;
background:#e8e8e8;color:#111;font:500 13px/18px system-ui,sans-serif;white-space:nowrap;box-shadow:0 3px 12px #0006;
pointer-events:none;visibility:hidden}
[data-image-zoom-step]:not([disabled]):focus-visible [data-image-zoom-tip]{visibility:visible}
[data-image-zoom-tool]:focus-visible [data-image-zoom-tip]{visibility:visible}
@media (hover:hover){[data-image-zoom-step]:not([disabled]):hover [data-image-zoom-tip]{visibility:visible}}
@media (hover:hover){[data-image-zoom-tool]:hover [data-image-zoom-tip]{visibility:visible}}
[data-image-zoom-tool] [data-image-zoom-tip]{left:50%;transform:translateX(-50%)}
[data-image-zoom-tip] kbd{display:inline-block;min-width:18px;margin:0 2px;padding:0 4px;border:1px solid #999;
border-bottom-width:2px;border-radius:4px;background:#fff;font:700 16px/18px system-ui,sans-serif;text-align:center}
[data-image-zoom-frame]{flex:1 1 auto;min-height:0;overflow:auto;overscroll-behavior:contain;background:var(--bg,#121211)}
[data-image-zoom-stage]{position:relative;width:max-content;margin:0 auto;overflow:hidden}
[data-image-zoom-frame] img{display:block;width:auto;height:auto;max-width:100%;margin:0 auto;
border:0;border-radius:0;cursor:zoom-in;user-select:none}
[data-image-zoom-dialog][data-image-zoom-most] [data-image-zoom-frame] img{cursor:zoom-out}
[data-image-zoom-dialog][data-image-zoom-moves] [data-image-zoom-frame] img{cursor:grab}
[data-image-zoom-dialog][data-image-zoom-moving] [data-image-zoom-frame] img{cursor:grabbing}
[data-image-zoom-tool=crop][aria-pressed=true]{color:#398de6}
[data-image-zoom-panel]:has([data-crop-box]:not([hidden])) [data-image-zoom-frame]{min-height:72px}
[data-crop-box]{position:absolute;box-sizing:border-box;border:1px solid #fff;box-shadow:0 0 0 200vmax #0009;
cursor:move;touch-action:none;user-select:none}
[data-crop-box]:focus-visible{outline:2px solid #398de6;outline-offset:-3px}
:is([data-crop-box],[data-crop-actions])[hidden]{display:none}
[data-crop-edge]{position:absolute;display:grid;place-items:center}
[data-crop-edge]::before{content:'';box-sizing:border-box;background:#fff;border:1px solid #202020;border-radius:1px}
:is([data-crop-edge=n],[data-crop-edge=s]){height:20px;left:0;right:0;cursor:ns-resize}
:is([data-crop-edge=e],[data-crop-edge=w]){width:20px;top:0;bottom:0;cursor:ew-resize}
:is([data-crop-edge=n],[data-crop-edge=s])::before{width:28px;max-width:75%;height:8px}
:is([data-crop-edge=e],[data-crop-edge=w])::before{width:8px;height:28px;max-height:75%}
[data-crop-edge=n]{top:-10px}
[data-crop-edge=s]{bottom:-10px}
[data-crop-edge=e]{right:-10px}
[data-crop-edge=w]{left:-10px}
:is([data-crop-edge=nw],[data-crop-edge=ne],[data-crop-edge=sw],[data-crop-edge=se]){width:24px;height:24px}
:is([data-crop-edge=nw],[data-crop-edge=ne],[data-crop-edge=sw],[data-crop-edge=se])::before{width:11px;height:11px}
:is([data-crop-edge=nw],[data-crop-edge=ne]){top:-12px}
:is([data-crop-edge=sw],[data-crop-edge=se]){bottom:-12px}
:is([data-crop-edge=nw],[data-crop-edge=sw]){left:-12px}
:is([data-crop-edge=ne],[data-crop-edge=se]){right:-12px}
:is([data-crop-edge=nw],[data-crop-edge=se]){cursor:nwse-resize}
:is([data-crop-edge=ne],[data-crop-edge=sw]){cursor:nesw-resize}
[data-crop-actions]{position:absolute;display:flex;gap:4px;padding:4px;
background:var(--card,#1a1a19);border:1px solid var(--line,#34332f);border-radius:8px;box-shadow:0 3px 12px #0006}
[data-crop-actions] [data-image-zoom-tool]{min-height:28px}
[data-image-zoom-tool=use-crop]:not([disabled]){background:#398de6;color:#0c1a2b}
[data-image-zoom-tool=use-crop]:not([disabled]):is(:hover,:focus-visible){background:#6baaf0}
[data-crop-status]{position:absolute;bottom:8px;left:8px;box-sizing:border-box;max-width:calc(100% - 16px);margin:0;
padding:6px 12px;border-radius:6px;background:var(--card,#1a1a19);font:13px/20px system-ui,sans-serif}
[data-crop-status]:empty{display:none}
[data-feedback-pane]{position:absolute;box-sizing:border-box;overflow:auto;padding:16px;
border:1px solid var(--line,#34332f);border-radius:8px;background:var(--card,#1a1a19);color:var(--ink,#f0efec);
box-shadow:0 8px 32px #0008}
[data-feedback-pane][hidden]{display:none}
[data-image-zoom-dialog]:has([data-feedback-pane]:not([hidden])){background:#0009}
[data-feedback-pane] label{display:block;margin:0 0 16px}
[data-feedback-pane] textarea{box-sizing:border-box;width:100%;height:114px;margin:0;padding:4px;font:inherit;
color:CanvasText;background:Canvas;resize:vertical}
[data-feedback-pane] .paste-image-previews{margin:30px 0 15px}
[data-feedback-pane] .review-actions{display:grid;gap:10px;margin-top:12px}
[data-feedback-pane] .review-actions button{margin:0}
'''

ZOOM_SCRIPT = DIALOG_ROOT_SCRIPT + r'''(() => {
const make=(tag,name)=>{const part=document.createElement(tag);if(name) part.setAttribute(name,'');return part;};
const dialog=make('dialog','data-image-zoom-dialog'), panel=make('div','data-image-zoom-panel');
const tools=make('div','data-image-zoom-tools'), frame=make('div','data-image-zoom-frame'), image=make('img');
const stage=make('div','data-image-zoom-stage'), cropBox=make('div','data-crop-box'), cropStatus=make('p','data-crop-status');
const cropActions=make('div','data-crop-actions'), feedbackPane=make('div','data-feedback-pane');
image.draggable=false;
const badge=make('div','data-image-zoom-badge'), level=make('span','data-image-zoom-level'), gap=make('span','data-image-zoom-gap');
dialog.setAttribute('role','dialog');dialog.setAttribute('aria-modal','true');dialog.tabIndex=-1;
badge.setAttribute('aria-live','polite');badge.hidden=true;level.setAttribute('aria-live','polite');
const mac=/Mac/.test(navigator.userAgentData?.platform || navigator.platform);
const icon=paths=>'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 24 24" fill="none" stroke="currentColor" '
 +'stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">'
 +paths.map(path=>'<path d="'+path+'"/>').join('')+'</svg>';
const steps=[[-1,mac ? '◀' : '←','ArrowLeft',['m12 19-7-7 7-7','M19 12H5'],'previous'],
 [1,mac ? '▶' : '→','ArrowRight',['M5 12h14','m12 5 7 7-7 7'],'next']].map(([step,key,shortcut,paths,place])=>{
 const button=make('button'), tip=make('span','data-image-zoom-tip'), kbd=make('kbd');
 const name=document.createTextNode('');
 button.type='button';button.dataset.imageZoomStep=String(step);button.hidden=true;
 button.setAttribute('aria-keyshortcuts',shortcut);button.innerHTML=icon(paths);
 kbd.textContent=key;tip.setAttribute('aria-hidden','true');
 tip.append('Press ',kbd,' to show ',name);button.append(tip);return {step,place,button,name};
});
const tool=(name,text,paths,tag='button')=>{
 const control=make(tag);control.dataset.imageZoomTool=name;control.innerHTML=icon(paths);
 control.setAttribute('aria-label',text);control.title=text;
 if(tag==='button') control.type='button';
 return control;
};
const smaller=tool('smaller','Make smaller',['M5 12h14']), larger=tool('larger','Magnify',['M5 12h14','M12 5v14']);
const cropper=tool('crop','Crop',['M6 2v14a2 2 0 0 0 2 2h14','M18 22V8a2 2 0 0 0-2-2H2']);
const cancelCrop=tool('cancel-crop','Cancel crop',['M18 6 6 18','m6 6 12 12']);
const useCrop=tool('use-crop','Use crop',['M20 6 9 17l-5-5']);
const newTab=tool('open','Open in a new tab',['M14 4h6v6','M20 4l-9 9','M18 14v5a1 1 0 0 1-1 1H5a1 1 0 0 1-1-1V7a1 1 0 0 1 1-1h5'],'a');
const closer=tool('close','Close',['M6 6l12 12','M18 6 6 18']);
newTab.target='_blank';newTab.rel='noopener';
const cropTip=make('span','data-image-zoom-tip');
cropTip.textContent=cropper.title;cropTip.setAttribute('aria-hidden','true');cropper.append(cropTip);
cropper.removeAttribute('title');cropper.setAttribute('aria-pressed','false');
cropBox.tabIndex=0;cropBox.setAttribute('role','group');cropBox.setAttribute('aria-label','Crop selection');
cropBox.setAttribute('aria-keyshortcuts','ArrowLeft ArrowRight ArrowUp ArrowDown');
cropStatus.setAttribute('role','status');
// The corners come last, so they are above the sides.
for(const edge of ['n','e','s','w','nw','ne','sw','se']){
 const handle=make('span');handle.dataset.cropEdge=edge;cropBox.append(handle);
}
cropper.hidden=cropBox.hidden=cropActions.hidden=feedbackPane.hidden=true;
tools.append(steps[0].button,badge,steps[1].button,gap,smaller,level,larger,cropper,newTab,closer);
stage.append(image,cropBox);frame.append(stage);cropActions.append(cancelCrop,useCrop);
panel.append(tools,frame,cropActions,cropStatus);dialog.append(panel,feedbackPane);document.body.append(dialog);
const syncZoomOpen=trackDialogRoot(dialog,'data-image-zoom-open');
// Fit, then each magnify step as a multiple of Fit.
const LEVELS=[1,1.5,2,3,4];
let opener='', shown='', position=[0,0], bounds={left:16,width:480,top:16}, at=0;
const live=href=>[...document.querySelectorAll('a[data-image-zoom]')]
 .find(link=>!dialog.contains(link) && link.getAttribute('href')===href);
// The feedback box of the shown image on the page, and its second box in the pane.
let feedback=null, feedbackRoot=document, field=null, paneWanted=false;
// The crop in natural pixels of the image, and the pointer that changes it.
let selection=null, grip=null;
const clamp=(value,low,high)=>Math.min(high,Math.max(low,value));
// A card in a List item has its own box. A picture belongs to the nearest card, never to the box of a different card.
const CARDS='article,.studio-change-card,[data-studio-question-card],.list-ask,section[data-type="changes"],'
 +'.list-panel,[data-review-card]';
function feedbackFor(link){
 if(!document.pastedPictures || link.closest('.paste-image-previews,.saved-pictures')) return null;
 const card=link.closest(CARDS);
 // The words of a schedule have no name. They are not feedback.
 return [...card?.querySelectorAll('textarea[data-paste-image][name]') || []]
  .find(box=>box.closest(CARDS)===card && !box.matches(':disabled,[readonly]') && box.getClientRects().length) ?? null;
}
// A page refresh waits while document.feedbackPane is set. Its promise ends when the pane closes.
function holdPane(wanted){
 paneWanted=wanted;
 if(wanted) document.feedbackPane??=Promise.withResolvers();
 else{document.feedbackPane?.resolve();delete document.feedbackPane;}
}
// The page can replace a card. Its new box has the same draft key, and so has the box of the pane.
// The dialog of a List item can show a copy of a card that is also on the page. The new box is in the root of the old box.
// Without a new box there, the old box still writes to the draft.
const rootOf=box=>box?.closest('dialog') ?? document;
function liveBox(box,root=feedbackRoot){
 return box.isConnected ? box : [...document.querySelectorAll(
  'textarea[data-paste-image="'+CSS.escape(box.dataset.pasteImage)+'"]')].find(found=>rootOf(found)===root) ?? box;
}
// The buttons that send the words of the box.
const SENDS='.review-actions button:not(.later-menu *),[data-refusal-editor] button,.answer-actions [name=outcome],'
 +'[data-feedback-form] :is([value=question],[value=tell],[value="not works"]),[data-bug-verdicts] [value=works]';
function sendButtons(){
 if(!feedback.isConnected) return [];
 return [...feedback.form.querySelectorAll(SENDS)].filter(button=>!button.closest('[hidden]'));
}
// Copy the buttons with their parents and the name of their group, so the styles of the page apply.
function copyActions(part,sends){
 const send=sends.includes(part), whole=send || part.matches('.review-action-group>span');
 if(!whole && !sends.some(button=>part.contains(button))) return [];
 const copy=part.cloneNode(whole);
 copy.removeAttribute('id');
 if(send) copy.type='button';
 if(!whole) copy.append(...[...part.children].flatMap(child=>copyActions(child,sends)));
 return [copy];
}
let shownActions=null;
const paneSync=new MutationObserver(syncPane);
function syncPane(){
 feedback=liveBox(feedback);
 if(field.value!==feedback.value) field.value=feedback.value;
 const sends=sendButtons(), [actions=null]=sends.length ? copyActions(feedback.form,sends) : [];
 if(shownActions===actions || shownActions?.isEqualNode(actions)) return;
 shownActions?.remove();shownActions=actions;
 if(actions) feedbackPane.append(actions);
}
feedbackPane.addEventListener('click',event=>{
 const button=event.target.closest('button'), index=[...shownActions?.querySelectorAll('button') || []].indexOf(button);
 if(index<0) return;
 const press=sendButtons()[index];
 close();press?.click();
});
function openPane(){
 const label=make('label');
 let box=feedback;
 const root=feedbackRoot;
 field=box.cloneNode(false);
 field.id=label.htmlFor='image-zoom-feedback';field.removeAttribute('name');
 label.textContent=box.labels[0]?.textContent || box.getAttribute('aria-label');
 feedbackPane.style.font=getComputedStyle(box.form).font;
 feedbackPane.replaceChildren(label,field);feedbackPane.hidden=false;
 field.value=box.value;
 const own=field;
 own.addEventListener('input',()=>{
  box=liveBox(box,root);box.value=own.value;box.dispatchEvent(new Event('input',{bubbles:true}));
 });
 document.pastedPictures.add(field,[]);
 syncPane();
 paneSync.observe(document,{subtree:true,childList:true,attributes:true,attributeFilter:['disabled','hidden']});
}
// Pictures that are not saved return to the box of the page, because it has the same draft key.
function closePane(){
 paneSync.disconnect();
 field=shownActions=null;feedbackPane.hidden=true;feedbackPane.replaceChildren();
}
// The panel spans the area of the image: the item with its log, a dialog, or the page column.
function measure(link){
 const own=link.getBoundingClientRect(), area=link.closest('[data-image-zoom-area], .list-panel, dialog, main') || document.body;
 const box=area.getBoundingClientRect(), view=document.documentElement.clientWidth;
 const left=Math.max(16,Math.min(box.left,own.left)), right=Math.min(view-16,Math.max(box.right,own.right));
 const width=Math.min(view-32,Math.max(right-left,480));
 bounds={left:Math.max(16,Math.min(left,view-16-width)),width,top:own.top};
}
const PANE_WIDTH=350, PANE_GAP=20;
function layout(){
 const top=Math.max(16,parseFloat(getComputedStyle(dialog).getPropertyValue('--page-window-top')) || 0);
 const most=innerHeight-top-16;
 const beside=PANE_WIDTH+PANE_GAP, room=dialog.clientWidth-32-beside;
 const side=paneWanted && room>=480;
 if(side!==Boolean(field)){if(side) openPane();else closePane();}
 const width=side ? Math.min(bounds.width,790,room) : bounds.width;
 const left=side ? (dialog.clientWidth-width-beside)/2 : bounds.left;
 panel.style.left=left+'px';panel.style.width=width+'px';panel.style.maxHeight=most+'px';
 const [wide,high]=[image.naturalWidth,image.naturalHeight];
 if(wide && high){
  // Fit shows the whole image in the panel and never makes it larger than its own size.
  const fit=Math.min(wide,width-2,wide*(most-tools.offsetHeight-2)/high);
  image.style.width=fit*LEVELS[at]+'px';image.style.maxWidth='none';
 }
 feedbackPane.style.maxHeight=most+'px';
 const tallest=Math.max(panel.offsetHeight,feedbackPane.offsetHeight);
 panel.style.top=feedbackPane.style.top=Math.max(top,Math.min(bounds.top,innerHeight-16-tallest))+'px';
 feedbackPane.style.left=left+width+PANE_GAP+'px';feedbackPane.style.width=PANE_WIDTH+'px';
 level.textContent=at ? LEVELS[at]+'×' : 'Fit';
 smaller.disabled=at===0;larger.disabled=at===LEVELS.length-1;
 dialog.toggleAttribute('data-image-zoom-most',at===LEVELS.length-1);
 dialog.toggleAttribute('data-image-zoom-moves',frame.scrollWidth>frame.clientWidth || frame.scrollHeight>frame.clientHeight);
 cropper.disabled=!image.complete || !wide;
 placeCropActions();
}
// The part of the image at a place in the view stays at that place when the layout changes.
function keepPlace(place,change){
 const view=frame.getBoundingClientRect(), box=image.getBoundingClientRect(), [inside,below]=place(view);
 const across=box.width ? (view.left+inside-box.left)/box.width : .5;
 const down=box.height ? (view.top+below-box.top)/box.height : .5;
 change();
 const moved=frame.getBoundingClientRect(), grown=image.getBoundingClientRect(), [right,low]=place(moved);
 frame.scrollLeft+=grown.left+across*grown.width-(moved.left+right);
 frame.scrollTop+=grown.top+down*grown.height-(moved.top+low);
}
const middle=view=>[view.width/2,view.height/2];
// The point under the pointer, or the middle of the panel, stays in place as the image grows or shrinks.
function zoomTo(next,x,y){
 next=Math.max(0,Math.min(LEVELS.length-1,next));
 if(next===at) return;
 const view=frame.getBoundingClientRect(), point=x===undefined ? middle(view) : [x-view.left,y-view.top];
 keepPlace(()=>point,()=>{at=next;layout();});
}
// The two buttons stay below the crop and in the view, and leave its corner free.
function placeCropActions(){
 if(!selection) return;
 const box=cropBox.getBoundingClientRect(), view=frame.getBoundingClientRect(), {left,top}=panel.getBoundingClientRect();
 const x=clamp(box.right-cropActions.offsetWidth,view.left+16,view.left+frame.clientWidth-cropActions.offsetWidth-16);
 const y=clamp(box.bottom+10,view.top+16,view.top+frame.clientHeight-cropActions.offsetHeight-16);
 cropActions.style.left=x-left-panel.clientLeft+'px';cropActions.style.top=y-top-panel.clientTop+'px';
}
function select(next){
 selection=next;
 const across=value=>100*value/image.naturalWidth+'%', down=value=>100*value/image.naturalHeight+'%';
 Object.assign(cropBox.style,{left:across(next.left),top:down(next.top),
  width:across(next.right-next.left),height:down(next.bottom-next.top)});
 // A handle on the edge of the image moves inside, so all of it shows.
 for(const {dataset:{cropEdge:edge},style} of cropBox.children){
  const right=edge.includes('w') && next.left<=0 ? 6 : edge.includes('e') && next.right>=image.naturalWidth ? -6 : 0;
  const low=edge.includes('n') && next.top<=0 ? 6 : edge.includes('s') && next.bottom>=image.naturalHeight ? -6 : 0;
  style.translate=right+'px '+low+'px';
 }
 placeCropActions();
}
// Natural pixels of the image in one pixel of the page.
const pixelScale=()=>image.naturalWidth/image.getBoundingClientRect().width;
let paneBefore=false;
function enterCrop(){
 feedback=liveBox(feedback);
 if(!feedback.isConnected){cropper.hidden=true;dialog.focus({preventScroll:true});return;}
 paneBefore=paneWanted;holdPane(true);
 keepPlace(middle,layout);
 const scale=pixelScale(), box=image.getBoundingClientRect(), view=frame.getBoundingClientRect();
 const {naturalWidth:width,naturalHeight:height}=image;
 const right=view.left+frame.clientWidth, bottom=view.top+frame.clientHeight;
 cropBox.hidden=cropActions.hidden=false;cropper.setAttribute('aria-pressed','true');
 select({left:clamp((view.left-box.left)*scale,0,width),top:clamp((view.top-box.top)*scale,0,height),
  // The size of the view has no fraction, so less than one pixel out of view is in view.
  right:box.right-right<1 ? width : (right-box.left)*scale,
  bottom:box.bottom-bottom<1 ? height : (bottom-box.top)*scale});
 cropBox.focus({preventScroll:true});
}
function leaveCrop(){
 selection=grip=null;useCrop.disabled=false;
 cropBox.hidden=cropActions.hidden=true;cropper.setAttribute('aria-pressed','false');cropStatus.textContent='';
}
function dropCrop(){
 leaveCrop();holdPane(paneBefore);
 keepPlace(middle,layout);cropper.focus({preventScroll:true});
}
function changeCrop(start,edge,across,down){
 const {naturalWidth:width,naturalHeight:height}=image;
 const wide=start.right-start.left, high=start.bottom-start.top;
 if(!edge){
  const left=clamp(start.left+across,0,width-wide), top=clamp(start.top+down,0,height-high);
  select({left,top,right:left+wide,bottom:top+high});
  return;
 }
 const least=24*pixelScale(), leastWide=Math.min(least,wide), leastHigh=Math.min(least,high);
 select({
  left:edge.includes('w') ? clamp(start.left+across,0,start.right-leastWide) : start.left,
  top:edge.includes('n') ? clamp(start.top+down,0,start.bottom-leastHigh) : start.top,
  right:edge.includes('e') ? clamp(start.right+across,start.left+leastWide,width) : start.right,
  bottom:edge.includes('s') ? clamp(start.bottom+down,start.top+leastHigh,height) : start.bottom,
 });
}
// Keep the full size when the server accepts it. Else make the picture smaller in proportion until it fits.
// The server refuses an area at the limit, so the area stays below it.
async function cropPng(crop,{bytes,side,pixels}){
 const left=Math.round(crop.left), top=Math.round(crop.top), canvas=make('canvas'), pen=canvas.getContext('2d');
 const wide=Math.max(1,Math.round(crop.right)-left), high=Math.max(1,Math.round(crop.bottom)-top);
 let scale=Math.min(1,side/wide,side/high,Math.sqrt((pixels-1)/(wide*high)));
 for(;;){
  canvas.width=Math.max(1,Math.floor(wide*scale));canvas.height=Math.max(1,Math.floor(high*scale));
  pen.imageSmoothingQuality='high';
  pen.drawImage(image,left,top,wide,high,0,0,canvas.width,canvas.height);
  const png=await new Promise(resolve=>canvas.toBlob(resolve,'image/png'));
  if(!png || png.size<=bytes) return png;
  if(canvas.width*canvas.height===1) return null;
  scale*=.9*Math.sqrt(bytes/png.size);
 }
}
async function attachCrop(){
 const crop=selection;
 let png=null;
 useCrop.disabled=true;keepKeys(useCrop);cropStatus.textContent='';
 try{png=await cropPng(crop,document.pastedPictures);}catch{}
 if(selection!==crop) return;
 if(!png){
  useCrop.disabled=false;useCrop.focus({preventScroll:true});
  cropStatus.textContent='Your browser cannot make this picture.';
  return;
 }
 leaveCrop();
 document.pastedPictures.add(field ?? feedback,[new File([png],'Crop.png',{type:png.type})]);
 layout();(field ?? cropper).focus({preventScroll:true});
}
cropBox.addEventListener('pointerdown',event=>{
 if(!event.isPrimary || event.button!==0 || useCrop.disabled) return;
 event.preventDefault();cropBox.focus({preventScroll:true});
 event.target.setPointerCapture(event.pointerId);
 grip={edge:event.target.dataset.cropEdge,x:event.clientX,y:event.clientY,start:selection};
});
cropBox.addEventListener('pointermove',event=>{
 if(!grip || !event.isPrimary) return;
 const scale=pixelScale();
 changeCrop(grip.start,grip.edge,(event.clientX-grip.x)*scale,(event.clientY-grip.y)*scale);
});
cropBox.addEventListener('lostpointercapture',()=>{grip=null;});
frame.addEventListener('scroll',placeCropActions);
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
 leaveCrop();holdPane(false);feedback=feedbackFor(link);feedbackRoot=rootOf(feedback);cropper.hidden=!feedback;
 shown=link.getAttribute('href');at=0;image.style.width=image.style.maxWidth='';
 image.alt=thumbnail.alt;image.src=link.href;newTab.href=link.href;
 badge.textContent=link.dataset.imageZoomLabel || '';badge.hidden=!badge.textContent;
 dialog.setAttribute('aria-label',thumbnail.alt || 'Image');
 syncSteps();layout();frame.scrollTo(0,0);
}
function move(step){
 const {next}=neighbor(step);
 if(next) show(next);else syncSteps();
 return Boolean(next);
}
function close(){
 if(!dialog.open) return;
 leaveCrop();closePane();holdPane(false);
 dialog.close();image.removeAttribute('src');
 syncZoomOpen();
 live(opener)?.focus({preventScroll:true});
 window.scrollTo(...position);opener=shown='';
}
image.addEventListener('load',()=>{if(dialog.open) layout();});
addEventListener('resize',()=>{
 const link=live(opener);
 if(!dialog.open) return;
 if(link) measure(link);
 layout();
});
const escape=()=>{if(selection) dropCrop();else close();};
dialog.addEventListener('cancel',event=>{event.preventDefault();escape();});
dialog.addEventListener('keydown',event=>{
 if(event.isComposing) return;
 if(event.key==='Escape'){event.preventDefault();escape();return;}
 if(event.target===field) return;
 if(event.altKey || event.ctrlKey || event.metaKey) return;
 const change={'+':1,'=':1,'-':-1,'_':-1}[event.key];
 if(change){event.preventDefault();zoomTo(at+change);return;}
 if(selection){
  const offset={ArrowLeft:[-1,0],ArrowRight:[1,0],ArrowUp:[0,-1],ArrowDown:[0,1]}[event.key];
  if(event.target!==cropBox || !offset) return;
  event.preventDefault();
  if(!useCrop.disabled) changeCrop(selection,'',...offset.map(pixel=>event.shiftKey ? 10*pixel : pixel));
  return;
 }
 const step={ArrowLeft:-1,ArrowRight:1}[event.key];
 if(!step || event.shiftKey) return;
 if(move(step)) event.preventDefault();
});
// A control that turns off hands focus back to the panel, so the keys keep working.
const keepKeys=control=>{if(control.disabled) dialog.focus({preventScroll:true});};
for(const {step,button} of steps) button.addEventListener('click',()=>{move(step);keepKeys(button);});
smaller.addEventListener('click',()=>{zoomTo(at-1);keepKeys(smaller);});
larger.addEventListener('click',()=>{zoomTo(at+1);keepKeys(larger);});
cropper.addEventListener('click',()=>{if(selection) dropCrop();else enterCrop();});
cancelCrop.addEventListener('click',dropCrop);
useCrop.addEventListener('click',attachCrop);
closer.addEventListener('click',close);
// A mouse press that moves 4px or more is a drag, never a click. It moves an image larger than the panel.
let drag=null, dragged=false;
image.addEventListener('pointerdown',event=>{
 if(drag) return;
 dragged=false;
 if(event.pointerType!=='mouse' || event.button!==0) return;
 drag={id:event.pointerId,x:event.clientX,y:event.clientY,left:frame.scrollLeft,top:frame.scrollTop};
 image.setPointerCapture(event.pointerId);
});
image.addEventListener('pointermove',event=>{
 if(drag?.id!==event.pointerId) return;
 const across=event.clientX-drag.x, down=event.clientY-drag.y;
 if(!dragged && Math.hypot(across,down)<4) return;
 dragged=true;
 if(!dialog.hasAttribute('data-image-zoom-moves')) return;
 dialog.toggleAttribute('data-image-zoom-moving',true);
 frame.scrollLeft=drag.left-across;frame.scrollTop=drag.top-down;
});
const stopDrag=event=>{
 if(drag?.id!==event.pointerId) return;
 drag=null;dialog.removeAttribute('data-image-zoom-moving');
};
for(const name of ['pointerup','pointercancel','lostpointercapture']) image.addEventListener(name,stopDrag);
image.addEventListener('click',event=>{
 if(dragged){dragged=false;return;}
 if(selection) return;
 zoomTo(at===LEVELS.length-1 ? 0 : at+1,event.clientX,event.clientY);
});
document.addEventListener('click',event=>{
 if(dialog.open && event.target===dialog){close();return;}
 if(event.defaultPrevented || event.button!==0 || event.shiftKey || event.ctrlKey || event.metaKey || event.altKey) return;
 const link=event.target instanceof Element ? event.target.closest('a[data-image-zoom]') : null;
 const thumbnail=link?.querySelector('img');
 if(!thumbnail) return;
 event.preventDefault();
 // A picture in the pane opens in the panel that is already open.
 if(!dialog.open){
  position=[window.scrollX,window.scrollY];
  opener=link.getAttribute('href');measure(link);
  dialog.showModal();syncZoomOpen();
 }
 show(link);
 dialog.focus({preventScroll:true});
});
})();'''


def with_zoom(content: bytes) -> bytes:
    """Add the shared image zoom to a served console document that lacks it, so every image link zooms."""
    head, body = content.find(b"</head>"), content.rfind(b"</body>")
    if b"data-image-zoom-panel" in content or head < 0 or body < head:
        return content
    script = ("<script>" + ZOOM_SCRIPT + "</script>").encode()
    content = content[:body] + script + content[body:]
    return content[:head] + ("<style>" + ZOOM_STYLE + "</style>").encode() + content[head:]


# The server holds a marked send for undo_seconds (send_hold.py).
# heldFetch shows a fading Undo toast on the top page or in its open modal dialog.
# Undo throws SendUndone. After the hold, heldFetch returns the response of the real send.
# New item and linked Review callers close their dialogs before the hold and reopen them on Undo or failure.
# The card and dialog scripts share one definition of heldFetch and SendUndone in each frame.
UNDO_TOAST_STYLE = '''
[data-send-undo]{position:relative;display:flex;align-items:center;gap:16px;padding:10px 10px 12px 16px;
border:1px solid var(--border,#2d3748);border-radius:8px;background:var(--nav,#141b28);color:var(--text,#e4eaf4);
box-shadow:0 4px 16px #0008;font:500 14px/20px system-ui,sans-serif;overflow:hidden;min-width:0}
[data-send-undo][hidden]{display:none}
[data-send-undo] span{min-width:0;overflow-wrap:anywhere}
[data-report-receipt] span{white-space:pre-line}
[data-send-undo] button{flex:none;padding:4px 10px;border:0;border-radius:4px;background:none;color:var(--accent,#c2d4ff);
font:600 14px/20px system-ui,sans-serif;cursor:pointer}
[data-send-undo] button:is(:hover,:focus-visible){background:#fff2}
'''

HELD_SEND_STYLE = UNDO_TOAST_STYLE + '''
[data-send-undo-space]{padding-bottom:var(--send-undo-space);scroll-padding-bottom:var(--send-undo-space)}
[data-send-undo-stack]{--undo-gutter:24px;position:fixed;right:var(--undo-gutter);bottom:24px;z-index:2147483647;
display:grid;justify-items:end;gap:8px;margin:0;width:max-content;
max-width:min(var(--undo-width,100%),calc(100% - 2 * var(--undo-gutter)));
max-height:min(calc(100dvh - 48px),max(var(--send-undo-min,0px),
calc(100dvh - var(--send-undo-top,56px) - 72px - 24px)));overflow-y:auto}
@media (max-width:640px){[data-send-undo-stack]{--undo-width:280px}}
@media (max-width:560px){[data-send-undo-stack]{--undo-gutter:16px}}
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

UNREADABLE_SAVE = save_outbox.UNREADABLE_SAVE
UNCONFIRMED_SAVE = save_outbox.UNCONFIRMED_SAVE

# A page reads its sent words with this script after a reload. The page must also hold HELD_SEND_SCRIPT.
SENT_WORDS_SCRIPT = r'''// Only the outbox owns submitted words. A second reload keeps their original IDs.
function followSentWords(sent,settle){
 for(const entry of [...sent]) void (async()=>{
  const id=entry[1].requestId,receive=saveOutbox.readHere(id,window);
  const response=receive(await saveOutbox.resumeHold(id));
  const result=await response.json().catch(()=>null);
  const undone=response.headers.get('X-Send-Hold-Outcome')==='undone' || result?.hold_state==='UNDONE';
  const saved=!undone && response.ok && Boolean(result) && (result.words_saved ?? result.applied!==false);
  // A page read can confirm the words first.
  if(!sent.includes(entry)) return;
  sent.splice(sent.indexOf(entry),1);
  settle(entry,saved ? null : undone ? new SendUndone().message : result?.reason || 'UNREADABLE_SAVE',result);
 })();
}
'''.replace("'UNDONE'", json.dumps(send_hold.HoldState.UNDONE.value)).replace("'UNREADABLE_SAVE'", json.dumps(UNREADABLE_SAVE))

HELD_SEND_SCRIPT = save_outbox.SCRIPT + (f'window.heldFetch || (() => {{\nconst SEND_HOLD_PATH={json.dumps(send_hold.HOLD_PATH)},'
                    f'SEND_REQUEST_HEADER={json.dumps(send_hold.REQUEST_HEADER)},'
                    f'RELEASE_GRACE_SECONDS={send_hold.RELEASE_GRACE_SECONDS},'
                    f'SEND_UNDO_STACK_SCRIPT={json.dumps(SEND_UNDO_STACK_SCRIPT)};\n') + r'''class SendUndone extends Error{
 constructor(){super('Undone. Edit and send again.');this.name='SendUndone';}
}
function sendUndoHost(){
 try{ return window.top.document; }catch{ return document; }
}
const pause=(ms,view=window,signal)=>new Promise((resolve,reject)=>{
 signal?.throwIfAborted();
 const abort=()=>{view.clearTimeout(timer);reject(signal.reason);};
 const timer=view.setTimeout(()=>{signal?.removeEventListener('abort',abort);resolve();},ms);
 signal?.addEventListener('abort',abort,{once:true});
});
const undoRequestSignal=()=>AbortSignal.timeout(30000);
const releaseGraceEndsAt=()=>performance.now()+RELEASE_GRACE_SECONDS*1000;
const COUNTDOWN_CLOCK_SLACK_MS=100;
const KEEPALIVE_LIMIT=64*1024;
const heldRequests=new Map();
const newHoldId=()=>Array.from(crypto.getRandomValues(new Uint8Array(12)),
 byte=>byte.toString(16).padStart(2,'0')).join('');
function trackHeldRequest(key,id,releaseOnPageHide){
 const view=sendUndoHost().defaultView || window;
 const request={id,hold:id,closed:false,closeToast:null,finish};
 function finish(){
  view.removeEventListener('pagehide',close);
  if(view!==window) removeEventListener('pagehide',close);
  if(heldRequests.get(key)===request) heldRequests.delete(key);
 }
 function close(){
  if(request.closed) return;
  request.closed=true;
  request.closeToast?.();
  if(releaseOnPageHide) fetch(SEND_HOLD_PATH+'/'+request.hold+'/send',
   {method:'POST',headers:{[SEND_REQUEST_HEADER]:id},keepalive:true}).catch(()=>{});
 }
 view.addEventListener('pagehide',close);
 if(view!==window) addEventListener('pagehide',close);
 heldRequests.set(key,request);
 return request;
}
// The console menu does not load again while a send of this page has no result.
document.sendActive=()=>heldRequests.size>0;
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
// The countdown starts now. A busy page can otherwise start it at an older frame time, so it ends early.
function startSendCountdown(animation,view){
 animation.startTime=view.performance.now();
 return animation;
}
function fadeSendToast(toast,duration){
 const view=toast.ownerDocument.defaultView;
 return startSendCountdown(toast.animate([{opacity:1},{opacity:1,offset:.5},{opacity:0}],{duration,easing:'linear',fill:'forwards'}),view);
}
function filedReceiptText(response,result,filedReceipt){
 return response?.ok && result && !result.send_failure && filedReceipt?.(result);
}
const SEND_MESSAGE_MS=3000;
let undoSeconds=0;
function showMovedItem(result){
 if(!result?.studio_url) return;
 const address=new URL(result.studio_url,location.href);
 const key=new URLSearchParams(address.hash.slice(1)).get('item');
 const {host,toast,text}=createSendToast();
 const link=host.createElement('a');
 link.href=''' + json.dumps(console_place_url("studio", "")) + r''' + encodeURIComponent(result.studio_url);
 link.textContent=key.split('/').pop().slice(1);
 text.append('Saved on List item ',link,'.');
 toast.dataset.reportReceipt='';
 fadeSendToast(toast,undoSeconds*1000 || SEND_MESSAGE_MS).finished.then(()=>toast.remove(),()=>toast.remove());
}
function showFiledReceipt(toast,text,message,remove){
 toast.dataset.reportReceipt='';
 text.textContent=message;toast.hidden=false;
 fadeSendToast(toast,SEND_MESSAGE_MS*message.split('\n').length).finished.then(remove,remove);
}
async function showImmediateReceipt(response,filedReceipt,isCurrent){
 if(!filedReceipt || !response.ok || !isCurrent()) return;
 const result=await response.clone().json().catch(()=>null);
 const message=filedReceiptText(response,result,filedReceipt);
 if(!message || !isCurrent()) return;
 const {toast,text}=createSendToast();
 showFiledReceipt(toast,text,message,()=>toast.remove());
}
function showSendUndo(request,seconds,receiver,{saved=false,reason='',resumable=false,filedReceipt,onExpiry,onEnd,onUndo,undoLabel,undo}={}){
 const {hold}=request,{host,view,toast,text}=createSendToast();
 const button=host.createElement('button'),bar=host.createElement('div');
 const sent=receiver===null ? (saved ? 'Saved.' : 'Sending.') : receiver ? 'Sent to '+receiver+'.' : 'Sent.';
 text.textContent=reason || (receiver || receiver===null ? sent : 'Sending.');
 if(reason) text.setAttribute('role','alert');
 button.type='button';button.textContent='Undo';
 if(undoLabel) button.setAttribute('aria-label',undoLabel);
 const canUndo=!saved || Boolean(hold || undo);
 if(canUndo){bar.dataset.sendUndoBar='';toast.append(button,bar);}
 const timing={duration:seconds*1000,easing:'linear',fill:'forwards'};
 const countdown=fadeSendToast(toast,timing.duration);
 const removeUndo=()=>{
  button.remove();bar.remove();
  const ended=onEnd;onEnd=undefined;ended?.();
 };
 return new Promise((resolve,reject)=>{
  let done=false,removalTimer=0;
  const remove=()=>{
   view.clearTimeout(removalTimer);
   window.removeEventListener('pagehide',close);
   removeUndo();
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
   const repair=result?.not_fixed_receipt;
   const summary=repair?.state==='accepted' && !result.send_failure
    ? (result.delivery_pending ? 'Saved. Delivery is pending.' : 'Saved. The sender has not confirmed delivery.')
    : response?.ok && result && !result.send_failure
     ? (result.no_message || receiver===null ? 'Saved.' : sent)
     : result?.send_failure || result?.reason || result?.error || 'The send result is unavailable.';
   text.textContent=(late ? 'Too late to undo. ' : '')+summary;
   countdown.cancel();toast.hidden=false;
   removalTimer=view.setTimeout(remove,SEND_MESSAGE_MS);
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
   onExpiry?.();
   // A pending result ends no send. The outbox reads it again.
   resolve((response,pending)=>pending ? undefined : reportResult(response));
  },()=>{});
  if(!canUndo) return;
  const shrink=startSendCountdown(bar.animate([{transform:'scaleX(1)'},{transform:'scaleX(0)'}],timing),view);
  button.addEventListener('click',async()=>{
   if(done || !button.parentNode) return;
   countdown.cancel();shrink.cancel();
   button.remove();bar.remove();
   if(undo){finish(true);undo();return;}
   const rollback=onUndo?.();
   const signal=saved || resumable ? undoRequestSignal() : undefined;
   let answer=null;
   for(let tries=0;tries<2 && !answer && !signal?.aborted;tries++){
    try{ answer=await fetch(SEND_HOLD_PATH+'/'+hold+'/undo',{method:'POST',signal}); }
    catch{ if(!signal?.aborted) await pause(500); }
   }
   const result=saved || (resumable && answer?.ok) ? await answer?.json().catch(()=>null) : null;
   if(answer?.ok && (!(saved || resumable) || result?.outcome==='undone')){finish(true);return;}
   if(request.closed) return;
   const failed=answer?.status===409 ? 'Too late to undo. Checking the result…' :
    'Undo failed. The send can still leave.';
   if(result?.outcome!=='undone') rollback?.(failed);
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
    text.textContent=failed;
    resolve((response,pending)=>{
     if(pending){
      if(!request.closed && toast.parentNode) text.textContent='Too late to undo. Saved. Delivery is pending.';
      return;
     }
     return reportResult(response,true);
    });
    return;
   }
   text.textContent=failed;
   const warning=pause(SEND_MESSAGE_MS,view).then(()=>{if(text.textContent===failed) toast.hidden=true;});
   resolve((response,pending)=>{if(!pending) return reportResult(response,false,warning);});
  });
 });
}
let clicked;
document.addEventListener('click',event=>{
 clicked=event.target.closest?.('button');
 queueMicrotask(()=>{clicked=undefined;});
},true);
function includesTypedWords(body,control){
 const scope=control?.closest('form,[data-item],[data-list-item],dialog') || document;
 const boxes=scope.querySelectorAll('textarea[name],input[type=text][name],input[name]:not([type])');
 if(!boxes.length) return false;
 let submitted=body;
 if(!(body instanceof URLSearchParams)){
  try{submitted=new URLSearchParams(JSON.parse(body));}catch{return false;}
 }
 return [...boxes].some(box=>box.value.trim() && submitted.getAll(box.name).includes(box.value));
}
async function heldFetch(url,{holdRequestId,filedReceipt,requestTimeoutSeconds,allowUndo=true,onPending,onRequestId,
                          slot,replace,group,keepRefusal,onStored,closedStatus,itemName,buttonName,hasWords,undoText='',undoLabel,onUndo,releaseOnPageHide=true,joinHold=false,...init}={},
                          receiver,onHold,holdId,onUndoEnd){
 const headers=new Headers(init.headers);
 if(allowUndo && !headers.has('X-Undo-Hold')) headers.set('X-Undo-Hold','1');
 const body=String(init.body ?? '');
 if(init.body instanceof URLSearchParams && !headers.has('Content-Type'))
  headers.set('Content-Type','application/x-www-form-urlencoded;charset=UTF-8');
 const path=new URL(url,location.href).href;
 const key=holdId ?? holdRequestId ?? (slot ? newHoldId() : JSON.stringify([path,headers.get('Content-Type'),body]));
 const request=heldRequests.get(key) || trackHeldRequest(key,holdId ?? holdRequestId ?? newHoldId(),releaseOnPageHide);
 onRequestId?.(request.id);
 headers.set(SEND_REQUEST_HEADER,request.id);
 const keepalive=init.keepalive!==false && body.length<=KEEPALIVE_LIMIT && new TextEncoder().encode(body).length<=KEEPALIVE_LIMIT;
 const control=clicked || document.activeElement;
 const row=control?.closest('[data-item],[data-list-item]');
 const item=itemName ?? row?.dataset.key ?? row?.dataset.item ?? document.title;
 const pressed=control?.closest('button');
 const button=buttonName?.trim() || pressed?.getAttribute('aria-label') || pressed?.textContent.trim() ||
  undoLabel || headers.get('X-Action') || (init.body instanceof URLSearchParams && init.body.get('action')) || 'Save';
 // The List registers its reader here. Other pages can request recovery for their own actions.
 keepRefusal ??= Boolean(heldFetch.itemPress?.({path,body})?.item);
 const entry=saveOutbox.start(request.id,path,headers,body,item || document.title,button,
  requestTimeoutSeconds,slot,replace,window.takePastedPictures?.(body),keepRefusal,hasWords ?? includesTypedWords(init.body,control),group);
 const closing=new AbortController();
 const stop=()=>closing.abort();
 addEventListener('pagehide',stop,{once:true});
 let undo=false,heldSeconds=0;
 async function held({hold,seconds}){
  heldSeconds=seconds;
  const resumable=Boolean(holdId);
  if(resumable && hold!==holdId && !joinHold) throw new Error('The send hold does not match this request.');
  request.hold=hold;
  if(request.closed || seconds<=0){
   if(joinHold) onHold?.(hold);
   return false;
  }
  // The server returns the time left when it accepts the save.
  request.releaseDueAt=releaseGraceEndsAt()+seconds*1000;
  let expired=false;
  const reason=typeof undoText==='function' ? undoText(seconds) : undoText;
  const shown=showSendUndo(request,seconds,receiver,{reason,undoLabel,onUndo,resumable,filedReceipt,onEnd:onUndoEnd,onExpiry:()=>{
   expired=true;
   request.releaseDueAt=Math.min(request.releaseDueAt,releaseGraceEndsAt()+COUNTDOWN_CLOCK_SLACK_MS);
  }});
  onHold?.(hold);
  if(joinHold){
   void shown.catch(()=>{});
   return false;
  }
  undo=await shown;
  if(expired && requestTimeoutSeconds!==undefined && !request.closed){
   for(let left=request.releaseDueAt-performance.now();left>0;left=request.releaseDueAt-performance.now())
    await pause(Math.ceil(left));
  }
  return undo===true;
 }
 try{
  // Without a browser copy, the box stays closed until the final reply. Its status element says why.
  if(closedStatus && !entry.stored){closedStatus.textContent=heldFetch.closedText;closedStatus.hidden=false;}
  onStored?.(entry.stored);
  // A keepalive request must continue after the page closes.
  const ends=[!keepalive && closing.signal,init.signal].filter(Boolean);
  const signal=ends.length ? AbortSignal.any(ends) : undefined;
  const receive=entry.keepRefusal ? saveOutbox.readHere(entry.id,window) : null;
  const response=await saveOutbox.send(entry,{...init,signal,keepalive},held,onPending && (async pending=>{
   if(!await onPending(await pending.json())) return false;
   if(typeof undo==='function') await undo(pending,true);
   return true;
  }),window);
  receive?.(response);
  if(response.headers.get('X-Send-Hold-Outcome')==='undone') throw new SendUndone();
  if(allowUndo) undoSeconds=heldSeconds;
  if(typeof undo==='function') await undo(response);
  if(filedReceipt && !undo) await showImmediateReceipt(response,filedReceipt,()=>!request.closed);
  return response;
 }finally{
  removeEventListener('pagehide',stop);
  if(closedStatus?.textContent===heldFetch.closedText){closedStatus.textContent='';closedStatus.hidden=true;}
  if(joinHold) request.closeToast?.();
  request.finish();
 }
}
heldFetch.setting=(url,init)=>heldFetch(url,{holdRequestId:newHoldId(),...init,allowUndo:false,releaseOnPageHide:false});
heldFetch.newId=newHoldId;
heldFetch.closedText='Sending your words. Keep this page open.';
heldFetch.showReceipt=showImmediateReceipt;
heldFetch.resume=async(id,{requestTimeoutSeconds,onPending}={})=>{
 const receive=saveOutbox.readHere(id,window);
 const response=await saveOutbox.resumeHold(id,requestTimeoutSeconds,
  onPending && (async pending=>onPending(await pending.json())));
 receive(response);
 if(response.headers.get('X-Send-Hold-Outcome')==='undone') throw new SendUndone();
 return response;
};
heldFetch.showSaved=({hold,seconds,reason,undoLabel,onUndo,undo})=>{
 const request={hold,closed:false};
 const done=showSendUndo(request,seconds,null,{saved:true,reason,undoLabel,onUndo,undo});
 return {done,close(){request.closed=true;request.closeToast();}};
};
function sendReceiver(control){
 const form=control?.form;
 const assignee=control?.hasAttribute('data-send-assignee') && form?.elements.assignee;
 const withWords=control?.querySelector('[data-send-with-words]');
 if(assignee?.value) control=assignee.selectedOptions[0];
 else if(withWords && form?.elements.feedback?.value.trim()) control=withWords;
 const receiver=control?.getAttribute('data-send-receiver');
 return receiver==='' ? null : receiver ?? undefined;
}
function sendActionReceiver(form,data,button){
 const changeAction=data.get('action');
 if(changeAction==='works') return null;
 if(changeAction==='not works') return form.dataset.repairReceiver;
 if(button?.hasAttribute('data-send-receiver')) return sendReceiver(button);
 const action=data.get('outcome') ?? changeAction;
 if(action==='approve' && data.get('assignee')){
  const option=form.elements.assignee?.selectedOptions[0];
  return option?.value===data.get('assignee') ? option.dataset.sendReceiver : undefined;
 }
 const labels=JSON.parse(form.dataset.sendLabels || '{}');
 const withWords=action+'-with-words';
 return labels[data.get('feedback')?.trim() && Object.hasOwn(labels,withWords) ? withWords : action];
}
function updateSendLabel(button){
 const receiver=sendReceiver(button);
 if(receiver) button.setAttribute('aria-label',button.textContent+', '+receiver);
 else button.removeAttribute('aria-label');
}
window.showMovedItem=showMovedItem;
window.SendUndone=SendUndone;window.heldFetch=heldFetch;window.sendReceiver=sendReceiver;
window.sendActionReceiver=sendActionReceiver;window.updateSendLabel=updateSendLabel;
})();
'''

CARD_SUBMIT_SCRIPT = r'''function cardSubmitBlocked(form,fading=false){
 return !form.isConnected || Boolean(form.dataset.sending) || fading;
}
function setCardSubmitting(form,submitting,controls=form){
 if(submitting) form.dataset.sending='true';else delete form.dataset.sending;
 controls.querySelectorAll('button').forEach(button=>button.disabled=submitting);
}
function holdCard(card,changed,{hideDuringUndo=true,undoPressed}={}){
 let held=false,motion,preview;
 function setHeld(value){
  preview?.removeAttribute('data-send-pending');
  preview=null;
  if(held===value) return false;
  held=value;
  if(held && card.hasAttribute('data-list-item')){
   // A departing row can still have a visible copy.
   const key=CSS.escape(card.dataset.key);
   motion=document.querySelector('[data-record-motion-key="'+key+'"]');
  }
  // Only the latest hold of a card shows it again.
  if(held) card.latestHold=setHeld;
  if(card.latestHold===setHeld){
   card.toggleAttribute('data-send-held',held);
   motion?.toggleAttribute('data-send-held',held);
  }
  changed?.(held);
  return true;
 }
 return {
  get pending(){return held || Boolean(preview);},
  preview:(node=card)=>{
   preview=node;
   node.setAttribute('data-send-pending','');
  },
  async post(url,init,receiver,id){
   function onUndo(){
    if(!hideDuringUndo) return undoPressed?.();
    if(!setHeld(false)) return;
    const rollback=undoPressed?.();
    return ()=>{
     rollback?.();
     setHeld(true);
    };
   }
   return heldFetch(url,{itemName:card.dataset.key,...init,onUndo},receiver,hideDuringUndo ? ()=>setHeld(true) : undefined,id);
  },
  hide:()=>setHeld(true),
  restore:()=>setHeld(false),
 };
}
''' + HELD_SEND_SCRIPT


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
