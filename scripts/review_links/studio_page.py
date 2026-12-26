"""Show The Studio: the List rows under one picture tab for each producer."""
from __future__ import annotations

import html
import re
from collections.abc import Iterable
from dataclasses import replace
from pathlib import Path
from random import choice

from scripts.production import list_records
from scripts.lib import conf
from scripts.production import staff
from scripts.review_links import change_page, page_frame, pause_actions, record_table, save_fault

PAGE_PATH = page_frame.STUDIO_PAGE_PATH
TITLE = "The Studio"
LIST_TABLE_START = '<table aria-label="The List">'
LIST_END = '<!-- studio-list-end -->'
RENDER_HEADER = "X-Studio-Render"
DELTA_HEADER = "X-Studio-Delta"
DELTA_MEDIA = "application/vnd.studio-delta+json"
AVATAR_PATH = f"/{change_page.CONSOLE_FOLDER}/studio/avatars"
# The All tab reads the folder "all"; each producer tab reads the folder named by its staff ID.
FOLDER = re.compile(r"all|[0-9a-f-]{36}")
PICTURE = re.compile(r"([0-9]{2})-(64|128|256)\.webp")
SIZES = ("64", "128", "256")
# The largest avatar file is about 21 KB.
MAX_AVATAR_BYTES = 64 * 1024


def page_url() -> str:
    """Return the fixed page path for config/console.conf."""
    return PAGE_PATH


def avatar_root() -> Path:
    """The folder named by studio_avatar_root in config/review_links.conf.

    A relative path is in the document folder of the List producer, so a producer rename changes no config (List 3019).
    """
    root = Path(conf.read_or_repository("review_links").text("studio_avatar_root")).expanduser()
    if root.is_absolute():
        return root.resolve()
    try:
        keeper_id = staff.list_keeper_id()
    except staff.ListKeeperUnset as error:
        raise ValueError(f"studio_avatar_root: {root}: {error}") from error
    keeper = staff.snapshot().by_id(keeper_id)
    if keeper is None or not isinstance(keeper.doc, (staff.LiveDoc, staff.WrappedDoc)):
        raise ValueError(f"studio_avatar_root: {root}: the List producer has no document folder")
    return (keeper.doc.path / root).resolve()


def pictures(root: Path, folder: str) -> tuple[str, ...]:
    """Return each picture number that has every size. A missing or linked folder has none."""
    path = root / folder
    try:
        if not FOLDER.fullmatch(folder) or path.resolve() != path:
            return ()
        sizes: dict[str, set[str]] = {}
        for entry in path.iterdir():
            if (found := PICTURE.fullmatch(entry.name)) and not entry.is_symlink():
                sizes.setdefault(found[1], set()).add(found[2])
    except OSError:
        return ()
    return tuple(sorted(number for number, found in sizes.items() if found == set(SIZES)))


def picture_html(root: Path, folder: str, keep: str, size: int) -> str:
    """Show a random picture of the folder at this size, or return "" when the folder has none."""
    numbers = pictures(root, folder)
    if not numbers:
        return ""
    base = f"{AVATAR_PATH}/{folder}/{choice(numbers)}-"
    sources = ", ".join(f"{base}{width}.webp {width}w" for width in SIZES)
    return (f'<img data-keep-src="{html.escape(keep, quote=True)}" src="{base}128.webp"'
            + f' srcset="{sources}" sizes="{size}px" width="{size}" height="{size}" alt="">')


def tab_label(root: Path, chip: record_table.Chip) -> record_table.Chip:
    """Put a random picture, or the initial in a circle, above the chip name."""
    picture = picture_html(root, chip.value.removeprefix("staff:"), chip.value, 88)
    if not picture:
        initial = html.escape(html.unescape(chip.label_html)[:1].upper())
        picture = f'<span class="studio-initial" aria-hidden="true">{initial}</span>'
    return replace(chip, label_html=picture + f'<span class="studio-name">{chip.label_html}</span>')


def producer_ids(members: staff.StaffSnapshot, with_items: Iterable[list_records.ItemOwner]) -> set[list_records.ItemOwner]:
    """Include active producers that have no items."""
    producers = set(with_items)
    for producer in staff.active(members, "producer"):
        row = page_frame.owner_row(members, producer.id)
        if row is not None and not isinstance(row.retirement, staff.RetiredProducer):
            producers.add(row.id)
    return producers


def tabs(chips: Iterable[record_table.Chip], selected: str) -> str:
    """Render the Producer filter as picture tabs: All, then each producer by name."""
    root = avatar_root()
    pictures = (tab_label(root, chip) for chip in chips)
    row = record_table.chip_row("Producer", pictures, selected, encode_values=True)
    return '<div class="studio-tabs">' + row + '</div>'


STYLE = '''<style>
[data-list]{--studio-tab-size:88px;--studio-tab-bottom:12px;--studio-search-width:300px;--studio-search-gap:12px}
[data-page-top-controls]{display:flow-root;margin-top:20px}
@media(max-width:640px){[data-page-top-controls]{margin-top:0}}
@media(width > 640px) and (height <= 500px){
[data-page-top-controls]{max-height:max(44px,calc(100dvh - 17rem));overflow-y:auto}
}
@media(640px < width <= 960px) and (height <= 500px){
[data-page-top-controls]{margin-top:8px}
}
.studio-tabs{margin-bottom:var(--studio-tab-bottom)}
[data-page-top-controls]:has(>.studio-side){display:flex;flex-wrap:wrap;align-items:center;column-gap:var(--studio-search-gap)}
/* The filter box and the count line stay in the frozen top, at the right of the picture tabs. */
.studio-side{display:flex;flex-direction:column;align-items:flex-end;gap:10px;margin-inline-start:auto;
 margin-bottom:var(--studio-tab-bottom)}
.studio-side .record-filter-words{width:var(--studio-search-width);margin:0}
.studio-side input{display:block}
.studio-side [data-list-count]{margin:0}
@media(max-width:640px){.studio-side{width:100%;align-items:stretch}.studio-side .record-filter-words{width:100%}}
/* The Top priority box has the same space above and below. */
[data-list]>[data-record-filters]{margin-bottom:20px}
.studio-tabs .record-filter-row{display:block;margin-bottom:0}
.studio-tabs .record-filter-row>span{display:none}
.studio-tabs .record-filter-row>div{gap:10px}
.studio-tabs [data-filter-row] button{position:relative;display:block;width:var(--studio-tab-size);height:var(--studio-tab-size);padding:0;
border:2px solid var(--line);border-radius:12px;overflow:hidden;background:var(--card)}
.studio-tabs [data-filter-row] button[aria-pressed=true]{border-color:var(--filter-selected-bg);
box-shadow:0 0 0 2px var(--filter-selected-bg)}
.studio-tabs [data-filter-row] button::after{content:"";position:absolute;inset:auto 0 0;height:36px;
background:linear-gradient(transparent,rgb(0 0 0 / 72%))}
.studio-tabs img{display:block;width:100%;height:100%;object-fit:cover}
.studio-initial{position:absolute;top:10px;left:50%;translate:-50% 0;display:grid;place-items:center;width:44px;
height:44px;border-radius:50%;background:var(--filter-selected-bg);color:var(--filter-selected-ink);
font-size:20px;font-weight:600}
.studio-tabs :is(.studio-name,b){position:absolute;bottom:4px;z-index:1;color:#fff;font-size:12px;line-height:16px}
.studio-name{left:6px;right:24px;overflow:hidden;white-space:nowrap;text-overflow:ellipsis;text-align:left}
.studio-tabs b{right:6px}
.list-top-band{gap:16px;align-items:center;flex-wrap:wrap;margin:0 0 20px;padding:10px 14px;border-radius:10px;
border:1px solid color-mix(in srgb,var(--warning) 45%,var(--line));background:color-mix(in srgb,var(--warning) 8%,var(--card))}
.list-top-label{display:flex;align-items:center;gap:6px;color:var(--warning);font-size:12px;font-weight:700;
letter-spacing:.08em;text-transform:uppercase;white-space:nowrap}
.list-top-what{flex:1 1 240px;min-width:0}
.list-top-what b{display:block;font-size:16px}
.list-top-link,[data-list-linked-card]{font-size:16px;font-weight:700}
.list-top-next{color:var(--ink-2);font-size:13.5px}.list-top-next p{margin:0}
.list-top-meta{display:flex;flex-direction:column;align-items:flex-end;gap:4px;white-space:nowrap}
.list-top-meta small{color:var(--ink-3);font-size:12px}
.list-top-flag{width:14px;height:14px;fill:currentColor;flex:none}
.list-top-mark{display:inline-flex;vertical-align:-2px;margin-right:4px;color:var(--warning)}
/* List 1239: the view switch has equal columns and a height of 32 px. */
.studio-view{display:inline-grid;grid-auto-flow:column;grid-auto-columns:1fr;justify-self:end;
padding:2px;border:1px solid var(--line);border-radius:10px;background:var(--card)}
.studio-view button{height:26px;min-height:0;margin:0;padding:0 12px;border:0;border-radius:7px;background:none;font-size:14px;font-weight:500;
color:var(--ink-2)}
.studio-view button[aria-pressed=true]{background:var(--filter-selected-bg);color:var(--filter-selected-ink,var(--ink));font-weight:600}
/* Use the full page as the sticky header's containing block in the Org chart. */
body[data-studio-active-view=org-chart] [data-list]{display:contents}
body[data-studio-active-view=org-chart] :is([data-list]>:not(.page-top),[data-page-top-controls]){display:none}
[data-org-view]{margin-top:16px}
@media(width > 640px){
[data-list]>.page-top{display:grid;grid-template-columns:minmax(0,1fr) auto;column-gap:12px;align-items:center}
[data-list]>.page-top>*{grid-column:1/-1}
[data-list]>.page-top>.page-status{grid-column:1}
[data-list]>.page-top>.studio-view{grid-column:2}
}
@media(max-width:640px){.studio-view{margin-bottom:20px}}
[data-org-view][hidden]{display:none}
.org-failure{color:var(--ink-2)}
/* Each column takes the room its names need; a narrow page puts the columns on more lines. */
.org-chart{display:flex;flex-wrap:wrap;border:1px solid var(--line);border-radius:12px;background:var(--card);overflow:hidden}
.org-col{flex:1 1 320px;min-width:min(100%,320px);padding:14px 4px 16px;box-shadow:-1px 0 0 var(--line)}
@media(max-width:900px){.org-chart{flex-wrap:wrap}.org-col{min-width:200px;box-shadow:-1px -1px 0 var(--line)}}
/* The page buttons are 44 px high; the chart and the queue use the small quiet buttons of the approved picture. */
[data-org-view] button{min-height:0}
.org-chart button{font:inherit;margin:0;color:inherit}
.org-producer{display:flex;align-items:center;gap:12px;width:100%;padding:4px;border:0;border-radius:10px;background:none;text-align:left}
.org-producer img,.org-picture{flex:none;display:grid;place-items:center;width:56px;height:56px;border-radius:50%;object-fit:cover;
box-shadow:0 0 0 1px var(--line);background:var(--hover);font-size:22px;font-weight:600;color:var(--ink-2)}
.org-none .org-picture{background:none;box-shadow:none;border:1px dashed var(--line)}
.org-producer .org-name{display:block;font-size:15px;font-weight:600;line-height:21px}
.org-none .org-name{color:var(--ink-2)}
.org-producer .org-count{display:block;font-size:13px;line-height:19px;color:var(--ink-3);font-variant-numeric:tabular-nums}
.org-tree{list-style:none;margin:0;padding:0 0 0 12px}
.org-col>.org-tree{margin:6px 0 0 14px;padding-left:12px}
.org-node+.org-tree{margin-left:17px}
.org-pause-person+.org-tree{margin-left:17px}
.org-pause-person{display:grid;grid-template-columns:minmax(0,1fr) auto;align-items:center;gap:8px;padding-right:12px}
.org-pause-person[data-paused] :is(.org-node,.org-producer){filter:grayscale(1);opacity:.55}
.org-pause-progress{display:flex;align-items:center;gap:10px;margin:0 12px 4px 4px;
color:var(--ink-2);font-size:12px;font-variant-numeric:tabular-nums}
.org-pause-progress[hidden]{display:none}
.org-pause-progress progress{flex:1;min-width:0;height:4px;border:0;border-radius:4px;background:var(--line)}
.org-pause-progress progress::-moz-progress-bar{background:var(--accent);border-radius:4px}
.org-pause-progress progress::-webkit-progress-bar{background:var(--line);border-radius:4px}
.org-pause-progress progress::-webkit-progress-value{background:var(--accent);border-radius:4px}
.org-tree>li{position:relative}
.org-tree>li::before{content:"";position:absolute;left:-12px;top:0;width:10px;height:18px;border:solid var(--line);
border-width:0 0 1px 1px;border-bottom-left-radius:7px}
.org-tree>li:not(:last-child)::after{content:"";position:absolute;left:-12px;top:0;bottom:0;border-left:1px solid var(--line)}
.org-tree .org-tree>li::before{height:15px}
.org-node{display:flex;align-items:center;gap:6px;width:100%;height:36px;padding:0 6px 0 4px;border:0;border-radius:8px;
background:none;font-size:14px;text-align:left}
.org-tree .org-tree .org-node{height:30px;font-size:13px}
.org-initial{flex:none;display:grid;place-items:center;width:26px;height:26px;border-radius:50%;background:var(--hover);
font-size:12px;font-weight:600;line-height:1;color:var(--ink-2)}
.org-tree .org-tree .org-initial{width:20px;height:20px;font-size:10.5px}
.org-node .org-name{flex:1;min-width:0;overflow:hidden;white-space:nowrap;text-overflow:ellipsis}
.org-showrunner .org-name{font-weight:600}
.org-node .org-count{font-size:13px;font-variant-numeric:tabular-nums;color:var(--ink-2)}
.org-node .org-count.zero{color:var(--ink-3)}
:is(.org-node,.org-producer):hover{background:var(--hover)}
:is(.org-node,.org-producer)[aria-expanded=true]{background:color-mix(in srgb,var(--accent) 20%,var(--card));
box-shadow:inset 0 0 0 1px var(--accent)}
.org-node[aria-expanded=true] .org-count{color:var(--ink);font-weight:600}
:is(.org-node[aria-expanded=true],.org-queue-head) .org-initial{background:var(--accent);color:#fff}
.org-queue{position:relative;margin-top:16px;border:1px solid var(--line);border-radius:12px;background:var(--card);overflow:hidden}
/* The blue bar runs along the full height of the open queue, above the row backgrounds. */
.org-queue::before{content:"";position:absolute;inset:0 auto 0 0;z-index:1;width:3px;background:var(--accent);pointer-events:none}
.org-queue-head{display:flex;align-items:center;gap:9px;min-height:52px;padding:0 20px;border-bottom:1px solid var(--line);
background:var(--hover)}
.org-queue-head img{width:26px;height:26px;border-radius:50%;object-fit:cover}
.org-fold{display:inline-flex;align-items:center;justify-content:center;width:22px;height:22px;margin:0 0 0 -6px;padding:0;border:0;
border-radius:5px;background:none;color:var(--ink)}
.org-fold svg{width:14px;height:14px}
.org-queue-head b{font-size:15px;font-weight:600}
.org-queue-head small{font-size:13px;color:var(--ink-3);font-variant-numeric:tabular-nums}
.org-queue-error{margin:0 0 0 auto;color:light-dark(#b42323,#ff7070);font-size:13px}
.org-row[data-org-moved] .org-end{visibility:hidden}
.org-part{margin:0;padding:0}
.org-part>header{display:flex;align-items:center;gap:7px;height:42px;padding:0 20px;border-bottom:1px solid var(--line);
font-size:13px;line-height:1}
.org-part+.org-part>header{border-top:1px solid var(--line);margin-top:-1px}
.org-part h3{margin:0;font-size:13px;font-weight:600;color:var(--ink-2)}
.org-n{font-variant-numeric:tabular-nums;color:var(--ink-3)}
.org-eta-head{margin-left:auto;width:124px;font-size:12px;color:var(--ink-3)}
.org-part ol{list-style:none;margin:0;padding:0}
.org-row{display:grid;grid-template-columns:50px 56px 64px minmax(0,1fr) auto;column-gap:8px;align-items:center;min-height:44px;
padding:0 20px;border-bottom:1px solid var(--line);background:var(--card)}
.org-part:last-child .org-row:last-child{border-bottom:0}
.org-lead{display:flex;align-items:center;gap:8px}
.org-grip{display:inline-flex;align-items:center;justify-content:center;width:18px;height:28px;margin:0 0 0 -5px;padding:0;border:0;
border-radius:5px;background:none;color:var(--ink-3);cursor:grab;touch-action:none}
.org-grip svg{width:10px;height:16px;fill:currentColor}
.org-place{font-size:13px;font-weight:600;font-variant-numeric:tabular-nums}
.org-num{color:var(--working,#5aa8ff);font-weight:600;font-variant-numeric:tabular-nums;text-decoration:none}
.org-num:hover{text-decoration:underline}
.org-by{min-width:0;overflow:hidden;white-space:nowrap;text-overflow:ellipsis}
.org-item{display:flex;align-items:center;gap:8px;min-width:0}
.org-item .list-type{display:inline-flex}.org-item .list-type svg{width:16px;height:16px}
.org-item .list-top-mark{margin:0}
.org-title{min-width:0;overflow:hidden;white-space:nowrap;text-overflow:ellipsis}
.org-item .list-state{flex:none;height:20px;padding:0 8px;font-size:11.5px}
.org-end{display:flex;gap:6px;min-width:124px}
.org-eta{font-size:13px;font-variant-numeric:tabular-nums;color:var(--ink-2);white-space:nowrap}
.org-when{white-space:normal;overflow-wrap:anywhere;max-width:clamp(18rem,45vw,42rem)}
.org-end button{display:inline-flex;align-items:center;height:28px;margin:0;padding:0 10px;border:1px solid var(--line);
border-radius:7px;background:transparent;font-size:13px;font-weight:500;line-height:1;color:var(--ink-2);white-space:nowrap}
.org-end button:hover{background:var(--hover);color:var(--ink)}
.org-row[aria-busy=true]{opacity:.6}
.org-parked>:not(.org-lead),.org-parked .org-place{opacity:.45}
.org-slot{position:relative;border-bottom:1px solid var(--line)}
.org-slot::before{content:"";position:absolute;inset:4px 12px;border:1px dashed color-mix(in srgb,var(--accent) 70%,var(--line));
border-radius:8px;background:color-mix(in srgb,var(--accent) 7%,transparent)}
.org-row.org-held{position:fixed;box-sizing:border-box;z-index:20;min-height:42px;border:1px solid var(--accent);border-radius:10px;background:var(--hover);
box-shadow:0 8px 16px rgb(0 0 0/.42),0 1px 3px rgb(0 0 0/.4);cursor:grabbing;pointer-events:none}
.org-row.org-held .org-grip{color:var(--accent)}
.org-empty{margin:0;padding:14px 20px;color:var(--ink-3)}
@media(max-width:640px){
.org-row{grid-template-columns:44px 52px minmax(0,1fr);row-gap:4px;padding:8px 16px}
.org-item,.org-end{grid-column:1/-1}
.org-end{min-width:0;flex-wrap:wrap}
.org-eta-head{display:none}
}
/* The top layer keeps the picture outside the scroll boxes and the frozen header. */
:is(.studio-tabs,.org-producer) img.studio-preview{
 --zoom:2.5;--half:calc(var(--picture-width) * var(--zoom) / 2);
 position:fixed;inset:auto;margin:0;padding:0;border:0;pointer-events:none;
 width:var(--picture-width);height:var(--picture-width);translate:-50% -50%;scale:var(--zoom);
 left:clamp(var(--half),var(--picture-x),100vw - var(--half));
 top:clamp(var(--half),var(--picture-y),100vh - var(--half))}
@media(prefers-reduced-motion:no-preference){
 .studio-preview:popover-open{transition:scale 150ms ease-out}
 @starting-style{:is(.studio-tabs,.org-producer) img.studio-preview:popover-open{scale:1}}
}
</style>'''

VIEWS = (("list", "List"), ("org-chart", "Org"))
VIEW_KEY = "studio-view"
# The Studio path reads the chart with ?org-chart=1 and the open queue with &person=<staff id>.
CHART_QUERY = "org-chart"
PERSON_QUERY = "person"


def view_switch() -> str:
    """Render the List and Org buttons. Apply the saved view before the List appears."""
    buttons = ''.join(f'<button type="button" data-studio-view-button="{view}" aria-pressed="{str(view == "list").lower()}">'
                      + f'{label}</button>' for view, label in VIEWS)
    return ('<div class="studio-view" role="group" aria-label="View" data-studio-view>' + buttons + '</div>'
            + "<script>(()=>{const node=document.currentScript.previousElementSibling;let view='list';"
            + f"try{{view=localStorage.getItem('{VIEW_KEY}')==='org-chart' ? 'org-chart' : 'list';}}catch(_){{}}"
            + "document.body.dataset.studioActiveView=view;"
            + "for(const button of node.children) button.setAttribute('aria-pressed',String(button.dataset.studioViewButton===view));"
            + "})();</script>")


# The org chart lives outside the List, so a List refresh does not replace it.
ORG_VIEW = '<section data-org-view aria-label="Org chart" hidden></section>'

PICTURE_SCRIPT = '''
document.addEventListener('pointerover',event=>{
 const trigger=event.target.closest('.studio-tabs button,.org-producer img');
 if(!trigger || trigger.contains(event.relatedTarget) || event.pointerType==='touch' ||
    !matchMedia('(hover:hover) and (pointer:fine)').matches) return;
 const picture=trigger.closest('button')?.querySelector('img[data-keep-src]');
 if(!picture) return;
 const box=picture.getBoundingClientRect();
 const preview=new Image();
 preview.className='studio-preview';
 preview.alt='';
 preview.popover='manual';
 preview.sizes='256px';
 preview.srcset=picture.srcset;
 // The tab button clips the picture at the inner edge of its border.
 const frame=getComputedStyle(trigger);
 preview.style.borderRadius='calc('+frame.borderTopLeftRadius+' - '+frame.borderLeftWidth+')';
 preview.style.setProperty('--picture-width',box.width+'px');
 preview.style.setProperty('--picture-x',box.left+box.width/2+'px');
 preview.style.setProperty('--picture-y',box.top+box.height/2+'px');
 picture.after(preview);
 preview.showPopover();
 trigger.addEventListener('pointerleave',()=>preview.remove(),{once:true});
});
'''


def org_script(heading: str) -> str:
    return PICTURE_SCRIPT + pause_actions.SCRIPT + f'''
/* List 1103: the org chart view and the queue of one person. */
const orgSwitch=document.querySelector('[data-studio-view]');
const orgView=document.querySelector('[data-org-view]');
if(orgSwitch && orgView){{
 let orgPerson='';
 try{{orgPerson=localStorage.getItem('studio-org-person') || '';}}catch(_){{}}
 let orgRead=0,orgTimer=0,orgDrag=null,orgSaves=0,orgFailure='',orgPausing=0,chartFailure='';
 const orgShown=()=>document.body.dataset.studioActiveView==='org-chart';
 const orgSeconds=()=>Number(content.dataset.refreshSeconds) || 30;
 function showStudioView(view){{
  if(document.body.dataset.studioActiveView!==view) document.body.dataset.studioActiveView=view;
  for(const button of orgSwitch.children) button.setAttribute('aria-pressed',String(button.dataset.studioViewButton===view));
  orgView.hidden=view!=='org-chart';
  try{{localStorage.setItem('{VIEW_KEY}',view);}}catch(_){{}}
  clearTimeout(orgTimer);
  if(view==='org-chart') void loadOrgChart();
  else tableView.showHiddenActionResults();
 }}
 function orgFocus(){{
  const node=document.activeElement;
  if(!node || !orgView.contains(node)) return '';
  const row=node.closest('[data-org-row]');
  if(row && node.matches('[data-org-grip]')) return '[data-org-row="'+CSS.escape(row.dataset.orgRow)+'"] [data-org-grip]';
  if(node.matches('[data-org-person]')) return '[data-org-person="'+CSS.escape(node.dataset.orgPerson)+'"]';
  if(node.matches('[data-pause-member]')) return '[data-pause-member="'+CSS.escape(node.dataset.pauseMember)+'"]';
  return node.matches('[data-org-fold]') ? '[data-org-fold]' : '';
 }}
 function applyOrgChart(markup){{
  const focus=orgFocus();
  const template=document.createElement('template');template.innerHTML=markup;
  for(const picture of orgView.querySelectorAll('img[data-keep-src]')){{
   const next=template.content.querySelector('img[data-keep-src="'+CSS.escape(picture.dataset.keepSrc)+'"]');
   for(const name of ['src','srcset']) next?.setAttribute(name,picture.getAttribute(name));
  }}
  orgView.replaceChildren(template.content);
  if(listSearchQuery) markOrgSearch(orgView);
  orgError(orgFailure);
  showChartError();
  if(focus) orgView.querySelector(focus)?.focus();
 }}
 async function loadOrgChart(){{
  clearTimeout(orgTimer);
  const read=++orgRead;
  const query=new URLSearchParams({{'{CHART_QUERY}':'1'}});
  if(orgPerson) query.set('{PERSON_QUERY}',orgPerson);
  let ok=true,fault=navigator.onLine===false ? 'no_network' : 'no_answer';
  try{{
   const response=await fetch(actionPath+'?'+query,{{cache:'no-store',signal:listRequestSignal()}});
   // The Mac names this cause in its reply. A proxy gives no name.
   if(![502,503,504].includes(response.status) || (response.headers.get('{save_fault.HEADER}') ?? fault)!==fault) fault='other';
   if(!response.ok) throw new Error('HTTP '+response.status);
   const markup=await readCompleteDetail(response);
   if(read===orgRead && !orgDrag && !orgSaves && !orgPausing && orgShown()) applyOrgChart(markup);
  }}catch(_){{
   ok=read!==orgRead;
   if(read===orgRead && !orgView.firstElementChild)
    orgView.innerHTML='<p class="org-failure" role="status">The org chart is not here yet'+becauseOf(fault)+'. You do nothing.</p>';
  }}finally{{
   if(read===orgRead && orgShown()) orgTimer=setTimeout(()=>{{
    if(orgDrag || orgSaves) orgTimer=setTimeout(loadOrgChart,1000); else void loadOrgChart();
   }},orgSeconds()*1000);
  }}
  return ok;
 }}
 function markOrgPerson(person){{
  orgPerson=person;
  try{{localStorage.setItem('studio-org-person',person);}}catch(_){{}}
  for(const node of orgView.querySelectorAll('[data-org-person]'))
   node.setAttribute('aria-expanded',String(node.dataset.orgPerson===person));
 }}
 // The old queue leaves at the press. A failed read of a new queue opens the old queue again and shows the reason.
 async function openOrgPerson(person){{
  const previous=orgPerson,queue=orgView.querySelector('.org-queue');
  orgFailure='';chartFailure='';showChartError();
  markOrgPerson(person);
  queue?.remove();
  if(!person){{void loadOrgChart();return;}}
  if(await loadOrgChart() || orgPerson!==person) return;
  markOrgPerson(previous);
  if(queue && !orgView.querySelector('.org-queue')) orgView.append(queue);
  chartFailure='The queue could not be read. Try again.';showChartError();
 }}
 function movableRows(list){{
  return Array.from(list.querySelectorAll('[data-org-grip]'),grip=>grip.closest('[data-org-row]'));
 }}
 function orgPlaces(list){{
  movableRows(list).forEach((row,index)=>{{row.querySelector('.org-place').textContent=String(index+1);}});
 }}
 function orgCounts(){{
  for(const part of orgView.querySelectorAll('[data-org-part]')){{
   const count=part.querySelector('.org-n');
   if(count) count.textContent=String(part.querySelectorAll('[data-org-row]').length);
  }}
 }}
 // A failed save keeps its reason in the queue head over the next reads, until a save works or the queue closes.
 function orgError(message){{
  orgFailure=message;
  const line=orgView.querySelector('[data-org-error]');
  if(!line) return;
  line.textContent=message;line.hidden=!message;
 }}
 function showChartError(){{
  const line=orgView.querySelector('[data-org-pause-error]');
  if(line){{line.textContent=chartFailure;line.hidden=!chartFailure;}}
 }}
 function setRunning(control,running){{
  control.setAttribute('aria-checked',String(running));
  control.closest('[data-staff-id]').toggleAttribute('data-paused',!running);
 }}
 // The outbox stores each command at the press.
 // A failed command puts its switch back and shows the reason.
 const pauseChoices=new Map();
 async function changePause(button){{
  if(button.disabled) return;
  const target=button.dataset.pauseMember;
  const active=button.getAttribute('aria-checked')==='true';
  const choice=pauseChoices.get(target) ?? {{running:active,press:0}};
  pauseChoices.set(target,choice);
  const press=++choice.press;
  for(const control of orgView.querySelectorAll('[data-pause-member]')){{
   if(control.dataset.pauseMember===target) setRunning(control,!active);
  }}
  orgPausing++;chartFailure='';showChartError();
  const verb=active?'pause':'resume', action=active?'Pausing':'Resuming';
  const progress=button.closest('.org-col').querySelector('[data-pause-progress]');
  const bar=progress.querySelector('progress'),status=progress.querySelector('[role=status]');
  const name=button.closest('[data-staff-id]').querySelector('.org-name').textContent;
  bar.removeAttribute('value');status.textContent=action+' '+name+"'s tree";progress.hidden=false;
  try{{
   await pauseAction({{verb,target}},result=>{{
    for(const control of orgView.querySelectorAll('[data-pause-member]')){{
     const running=result.members?.[control.dataset.pauseMember];
     if(typeof running!=='boolean') continue;
     const pending=pauseChoices.get(control.dataset.pauseMember);
     if(pending){{
      pending.running=running;
      if(pending!==choice || press!==choice.press) continue;
     }}
     setRunning(control,running);
    }}
    if(press!==choice.press || !result.progress) return;
    const {{name,done,total}}=result.progress;
    bar.max=Math.max(1,total);bar.value=done;
    status.textContent=action+' '+name+"'s tree: "+done+' of '+total;
   }});
   choice.running=!active;
  }}catch(error){{
   if(press===choice.press){{
    for(const control of orgView.querySelectorAll('[data-pause-member]')){{
     if(control.dataset.pauseMember===target) setRunning(control,choice.running);
    }}
    chartFailure=error.message;
   }}
  }}finally{{
   if(press===choice.press){{pauseChoices.delete(target);progress.hidden=true;}}
   orgPausing--;showChartError();
   if(!orgPausing) void loadOrgChart();
  }}
 }}
 // Put a row back at its place before a move.
 function orgPlace(row){{
  const list=row.parentElement,next=row.nextElementSibling;
  return ()=>{{
   if(next?.parentElement===list) next.before(row); else list.append(row);
   orgPlaces(list);
  }};
 }}
 function orgPart(state){{
  const found=orgView.querySelector('[data-org-part="'+state+'"] ol');
  if(found) return [found,null];
  const part=document.createElement('section');
  part.className='org-part';part.dataset.orgPart=state;
  const header=document.createElement('header'),title=document.createElement('h3'),count=document.createElement('span');
  title.textContent={heading};count.className='org-n';
  header.append(title,count);
  if(state==='Working'){{
   const eta=document.createElement('span');eta.className='org-eta-head';eta.textContent='ETA';header.append(eta);
  }}
  const list=document.createElement('ol');
  part.append(header,list);
  const later=[...orgView.querySelectorAll('[data-org-part]')].find(node=>
   ORG_PARTS.indexOf(node.dataset.orgPart)>ORG_PARTS.indexOf(state));
  if(later) later.before(part); else orgView.querySelector('.org-queue').append(part);
  return [list,part];
 }}
 const ORG_PARTS=['Working','Queued','Scheduled','New'];
 // A queue button moves its row at the press. A failed save puts the row back.
 function moveByAction(row,action){{
  const back=orgPlace(row);
  const [list,made]=orgPart(action==='queue-start' ? 'Working' : 'Queued');
  if(action==='queue-start') list.append(row);
  else if(action==='queue-top') list.prepend(row);
  else{{
   const last=movableRows(list).at(-1);
   if(last) last.after(row); else list.prepend(row);
  }}
  row.setAttribute('data-org-moved','');
  orgPlaces(list);orgCounts();
  return ()=>{{
   back();row.removeAttribute('data-org-moved');
   if(made && !made.querySelector('[data-org-row]')) made.remove();
   orgCounts();
  }};
 }}
 async function saveQueue(row,action,words,restore){{
  const {{key,request,token}}=row.dataset;
  if(!key) return;
  const [keeper,id]=key.split('/');
  const body=new URLSearchParams({{keeper,id,request:freshListRequest(request),token,action,words,until:''}});
  orgSaves++;
  try{{await postListEdit(body,'The queue could not be saved. Try again.');orgError('');}}
  catch(error){{restore();orgError(error.message);}}
  finally{{orgSaves--;void loadOrgChart();}}
 }}
 orgSwitch.addEventListener('click',event=>{{
  const button=event.target.closest('[data-studio-view-button]');
  if(button) showStudioView(button.dataset.studioViewButton);
 }});
 orgView.addEventListener('click',event=>{{
  const pause=event.target.closest('[data-pause-member]');
  if(pause){{void changePause(pause);return;}}
  const person=event.target.closest('[data-org-person]');
  if(person){{void openOrgPerson(person.getAttribute('aria-expanded')==='true' ? '' : person.dataset.orgPerson);return;}}
  if(event.target.closest('[data-org-fold]')){{void openOrgPerson('');return;}}
  const action=event.target.closest('[data-org-action]');
  if(action){{
   const row=action.closest('[data-org-row]');
   if(row.hasAttribute('data-org-moved')) return;
   void saveQueue(row,action.dataset.orgAction,'',moveByAction(row,action.dataset.orgAction));
   return;
  }}
  // An item number opens the item in the List view.
  if(event.target.closest('.org-num[href]')) showStudioView('list');
 }});
 function adjacentQueued(row,direction){{
  const rows=movableRows(row.parentElement);
  return rows[rows.indexOf(row)+direction];
 }}
 function moveQueued(row,restore){{
  const after=adjacentQueued(row,1);
  orgPlaces(row.parentElement);
  void saveQueue(row,'queue-move',after?.dataset.orgRow || '',restore);
 }}
 orgView.addEventListener('keydown',event=>{{
  const grip=event.target.closest('[data-org-grip]');
  if(!grip || !['ArrowUp','ArrowDown'].includes(event.key)) return;
  event.preventDefault();
  const row=grip.closest('[data-org-row]');
  const other=adjacentQueued(row,event.key==='ArrowUp' ? -1 : 1);
  if(!other) return;
  const restore=orgPlace(row);
  if(event.key==='ArrowUp') other.before(row); else other.after(row);
  grip.focus();
  moveQueued(row,restore);
 }});
 orgView.addEventListener('pointerdown',event=>{{
  const grip=event.target.closest('[data-org-grip]');
  if(!grip || event.button!==0 || orgDrag) return;
  event.preventDefault();
  const row=grip.closest('[data-org-row]'),box=row.getBoundingClientRect();
  const slot=document.createElement('li');slot.className='org-slot';slot.style.height=box.height+'px';
  const restore=orgPlace(row);
  row.before(slot);
  row.classList.add('org-held');
  Object.assign(row.style,{{left:box.left+'px',width:box.width+'px',top:box.top+'px'}});
  grip.setPointerCapture(event.pointerId);
  orgDrag={{row,slot,grip,next:adjacentQueued(row,1),restore,offset:event.clientY-box.top}};
 }});
 orgView.addEventListener('pointermove',event=>{{
  if(!orgDrag) return;
  const {{row,slot,offset}}=orgDrag;
  row.style.top=(event.clientY-offset)+'px';
  const rows=movableRows(slot.parentElement).filter(node=>node!==row);
  const below=rows.find(node=>{{const box=node.getBoundingClientRect();return event.clientY<box.top+box.height/2;}});
  if(below) below.before(slot); else rows.at(-1)?.after(slot);
 }});
 function dropQueued(save){{
  const {{row,slot,grip,next,restore}}=orgDrag;
  orgDrag=null;
  row.classList.remove('org-held');row.removeAttribute('style');
  slot.replaceWith(row);
  grip.focus();
  if(save && adjacentQueued(row,1)!==next) moveQueued(row,restore);
  else restore();
 }}
 orgView.addEventListener('pointerup',()=>{{if(orgDrag) dropQueued(true);}});
 orgView.addEventListener('pointercancel',()=>{{if(orgDrag) dropQueued(false);}});
 if(orgShown()) showStudioView('org-chart');
}}
'''


def avatar(relative: str) -> bytes:
    """Read one picture below the avatar root. Raise FileNotFoundError for any other path."""
    folder, _, name = relative.partition("/")
    if not FOLDER.fullmatch(folder) or not PICTURE.fullmatch(name):
        raise FileNotFoundError(relative)
    path = avatar_root() / folder / name
    if path.resolve() != path:
        raise FileNotFoundError(relative)
    with path.open("rb") as stream:
        content = stream.read(MAX_AVATAR_BYTES + 1)
    if not 0 < len(content) <= MAX_AVATAR_BYTES:
        raise FileNotFoundError(relative)
    return content
