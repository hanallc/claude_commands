"""Show the steps and controls of one List sequence."""
from __future__ import annotations

import hashlib
import html
import json
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime
from functools import cached_property
from typing import NamedTuple

from scripts.production import list_records, the_list, workflow


def sequence_note(definition: workflow.Definition, steps: int) -> str:
    delivered = definition.word(list_records.ItemState.DELIVERED)
    hidden = ' hidden="hidden"' if steps < 2 else ''
    return ('Items in one step can run in parallel.'
            + f'<span{hidden}> The next step starts when all items before it are {html.escape(delivered)}.</span>')


class Hold(NamedTuple):
    hold: str
    number: int
    undo_until: float


@dataclass(frozen=True)
class SequenceGroup:
    """The layout, records and version of the Sequence shown for an item."""

    steps: tuple[tuple[int, ...], ...]
    items: Mapping[int, list_records.ListItem | list_records.ListSummary]
    waits: Mapping[int, tuple[int, ...]]
    links: tuple[the_list.SequenceLink, ...]
    held_unlinks: tuple[Hold, ...]
    today: datetime
    checks: Mapping[int, str]
    plan_counts: Mapping[int, str]

    @cached_property
    def version(self) -> str:
        fields = (self.today.date(), self.steps, self.links, tuple(unlink.hold for unlink in self.held_unlinks), tuple(
            (number, item.title, list_records.item_type(item), item.state, item.marks, item.eta, item.owner, item.next_check,
             item.parked_until, item.start_delay_hours, self.waits[number], self.checks.get(number, ''))
            for number, item in sorted(self.items.items())), sorted(self.plan_counts.items()))
        return hashlib.sha256(repr(fields).encode()).hexdigest()


def sequence_add_button(order: the_list.LinkOrder, label: str) -> str:
    return (f'<button type="button" class="sequence-add" data-sequence-add="{order}" aria-expanded="false"'
            + f' aria-label="{label}" aria-description="{label}">+</button>')


# Item 1090: the Unlink control is the kill icon of the Builds page.
KILL_ICON = ('<svg viewBox="0 0 24 24" aria-hidden="true"><path d="M7.86 2h8.28L22 7.86v8.28L16.14 22H7.86L2 16.14V7.86z'
             + 'M15 9l-6 6m0-6 6 6"/></svg>')
SEQUENCE_PICKER = ('<div class="link-add" data-link-add hidden><span class="link-add-field">'
                   + '<input type="text" data-link-add-input placeholder="Find an item by number or words"'
                   + ' aria-label="Find an item by number or words" autocomplete="off" role="combobox" aria-expanded="false"/>'
                   + '<ul class="link-add-matches" data-link-add-matches role="listbox" hidden></ul></span></div>')


@dataclass(frozen=True)
class Card:
    number: int
    address: str
    title: str
    owner: str
    icon: str
    state: list_records.ItemState
    badges: str
    eta: str
    delay: str
    check: str


@dataclass(frozen=True)
class MissingCard:
    number: int
    address: str


def card_html(card: Card | MissingCard, *, here: bool, linked: bool, held: bool) -> str:
    number = card.number
    classes = 'sequence-item' + (' here' if here else '')
    current = ' aria-current="true"' if here else ''
    hidden = ' hidden="hidden"' if held else ''
    state = card.state.value if isinstance(card, Card) else ''
    container = (f'<li class="{classes}" data-sequence-number="{number}" data-state="{state}"'
                 + f'{current}{hidden}>')
    label = f'Unlink #{number}'
    remove = (f'<button type="button" data-unlink-item="{number}" aria-label="{label}" aria-description="{label}">'
              + KILL_ICON + '</button>') if linked else ''
    dialog = '' if here else ' data-list-linked-card aria-haspopup="dialog"'
    link = f'<a class="list-number-reference"{dialog} href="{html.escape(card.address)}">#{number}'
    if isinstance(card, MissingCard):
        return container + f'<span class="sequence-top">{link} not found</a>{remove}</span></li>'
    you = '<span class="sequence-here">this item</span>' if here else ''
    title = html.escape(card.title)
    eta = f'<span class="sequence-eta">{html.escape(card.eta)}</span>' if card.eta else ''
    return (container + f'<span class="sequence-top">{card.icon}{link}</a>'
            + f'<span class="sequence-owner" title="Owner">{html.escape(card.owner)}</span>{you}{remove}</span>'
            + f'<span class="sequence-title" title="{title}">{title}</span>{card.delay}'
            + f'<div class="sequence-details"><span class="sequence-state">{card.badges}</span>{eta}</div>'
            + card.check + '</li>')


def stack_html(steps: int, expanded: bool, definition: workflow.Definition) -> str:
    states = (definition.word(list_records.ItemState.DELIVERED)
              + f" and {definition.word(list_records.ItemState.CLOSED).lower()}")
    hidden = '' if steps else ' hidden="hidden"'
    return (f'<button type="button" class="sequence-stack" data-sequence-stack{hidden} data-completed-states="{html.escape(states)}"'
            + f' aria-expanded="{str(expanded).lower()}"><span class="sequence-label"></span>'
            + '<span class="sequence-pile"><b></b><small></small></span>'
            + '<span class="sequence-toggle"></span></button>')


def sequence_html(sequence: SequenceGroup, cards: Mapping[int, Card | MissingCard], number: int,
                  plan: int | list_records.NoPlan, request: str, token: str,
                  definition: workflow.Definition) -> str:
    held = {hold.number for hold in sequence.held_unlinks}
    visible = [tuple(n for n in step if n not in held) for step in sequence.steps]
    shown = [step for step in visible if step]
    current = next((i for i, step in enumerate(shown, 1) if number in step), 0)
    completed = 0
    for step in shown:
        if not all(n in sequence.items and the_list.before_done(sequence.items[n]) for n in step):
            break
        completed += 1
    expanded = 0 < current <= completed
    stack = stack_html(completed, expanded, definition)
    steps: list[str] = []
    index = 0
    for step, active in zip(sequence.steps, visible, strict=True):
        if active:
            index += 1
        done = bool(active) and index <= completed
        hidden = ' hidden="hidden"' if not active or (done and not expanded) else ''
        attr = ' data-completed' if done else ''
        now = ' · now' if active and index == completed + 1 else ''
        items = ''.join(card_html(cards[n], here=n == number, linked=bool(sequence.links), held=n in held)
                        for n in step)
        after = sequence_add_button(the_list.LinkOrder.AFTER, f"Add an existing item after step {index}")
        related = sequence_add_button(the_list.LinkOrder.RELATED, f"Add an existing item in parallel to step {index}")
        steps.append(f'<li class="sequence-step"{attr}{hidden}><span class="sequence-parallel">'
                     + f'<span class="sequence-label">Step <span data-step-number>{index}</span>'
                     + f'<span class="sequence-now">{now}</span></span></span>{related}<ol>{items}</ol>{after}</li>')
    group = html.escape(json.dumps([link.fields() for link in sequence.links]))
    linked = ' data-linked-items' if sequence.links else ''
    holds = html.escape(json.dumps(sequence.held_unlinks))
    place = f'· step {current} of {len(shown)}' if current else ''
    plan_number = str(plan) if isinstance(plan, int) else ''
    parent = f' · part of plan #{plan_number}' if plan_number else ''
    if isinstance(plan, int) and (count := sequence.plan_counts.get(plan)):
        parent += f' · {count}'
    return (f'<section class="item-sequence" data-sequence{linked} data-sequence-links="{group}"'
            + f' data-sequence-holds="{holds}" data-sequence-version="{sequence.version}:{plan_number}"'
            + f' data-unlink-request="{html.escape(request)}" data-unlink-token="{token}">'
            + f'<h3>Sequence <span data-sequence-place>{place}</span><span>{parent}</span></h3>'
            + f'<p class="sequence-note">{sequence_note(definition, len(shown))}</p><div class="sequence-frame">'
            + '<div class="sequence-scroll" tabindex="0" role="region" aria-label="Sequence">'
            + stack + '<ol class="sequence-line">' + ''.join(steps) + '</ol>' + SEQUENCE_PICKER + '</div>'
            + '<div class="sequence-fade"></div></div><p data-unlink-error role="status" hidden></p></section>')


STYLE = '''
[data-unlink-error]{color:var(--error);font-size:13px}
.start-delay-custom{display:inline-flex;align-items:center;gap:8px}
.start-delay-custom[hidden]{display:none}
.start-delay-custom input{box-sizing:border-box;width:64px;min-height:28px;padding:0 8px;border:1px solid var(--line);
 border-radius:7px;background:var(--card);color:var(--ink);font:inherit;font-size:13px}
.link-add{display:flex;margin:0 0 10px}
.link-add[hidden]{display:none}
.link-add-field{position:relative;flex:1;min-width:0}
.link-add input{box-sizing:border-box;width:100%;min-height:30px;padding:4px 10px;border:1px solid var(--line);border-radius:6px;
background:var(--card);color:var(--ink);font:inherit;font-size:13px}
.link-add-matches{max-height:280px;overflow:auto;margin:4px 0 0;
padding:4px 0;list-style:none;border:1px solid var(--line);border-radius:8px;background:var(--card);
box-shadow:0 8px 24px rgb(0 0 0 / .35);font-size:13px}
.link-add-matches li{padding:7px 12px;cursor:pointer;overflow-wrap:anywhere}
.link-add-matches li:hover,.link-add-matches li[aria-selected="true"]{background:var(--hover)}
.link-add-matches b{margin-right:6px;color:var(--accent-text)}
.link-order{min-height:26px;margin:0;padding:3px 21px 3px 6px;border:1px solid var(--line);border-radius:5px;
 appearance:none;color:var(--ink);font:inherit;font-size:12px;cursor:pointer;
 background:var(--card) url("data:image/svg+xml,%3Csvg xmlns='http://www.w3.org/2000/svg' width='10' height='6'%3E%3Cpath d='M1 1l4 4 4-4' fill='none' stroke='%23888888' stroke-width='1.4'/%3E%3C/svg%3E") right 6px center no-repeat}
@media(pointer:coarse){.link-order{min-height:44px}}
.link-order:disabled{cursor:default;opacity:.6}
.sequence-start{display:flex;flex-wrap:wrap;align-items:center;gap:5px;font-size:12px;color:var(--ink-2)}
.sequence-start>svg{flex:none;width:14px;height:14px;fill:none;stroke:var(--ink-3);stroke-width:2;stroke-linecap:round;
stroke-linejoin:round}

.item-sequence{margin-block:16px;min-width:0;container-type:inline-size;line-height:1.4}
.item-sequence h3,.list-panel-column .item-sequence h3{margin:0;font-size:17px;font-weight:700}
.item-sequence h3>span{color:var(--ink-2);font-weight:500}
.sequence-note{margin:4px 0 16px;color:var(--ink-2);font-size:13px}
.sequence-frame{position:relative;isolation:isolate;--frame:var(--card);background:var(--frame);
 border:1px solid var(--line);border-radius:12px}
.sequence-scroll{display:flex;align-items:flex-start;box-sizing:border-box;max-height:640px;overflow:auto;scroll-padding:18px;
 padding:18px;scrollbar-width:thin;scrollbar-color:var(--ink-3) var(--line);border-radius:inherit}
.sequence-frame *{box-sizing:border-box}
.sequence-frame [hidden]{display:none}
.sequence-fade{position:absolute;inset:0;z-index:2;pointer-events:none;border-radius:10px;--fade-width:min(90px,20%);
 background:linear-gradient(to left,var(--right,transparent),transparent var(--fade-width)),
 linear-gradient(to right,var(--left,transparent),transparent var(--fade-width)),
 linear-gradient(to top,var(--bottom,transparent),transparent min(70px,20%)),
 linear-gradient(to bottom,var(--top,transparent),transparent min(70px,20%))}
/* In a narrow frame the fade is as wide as the padding, so it stays clear of a step in view. */
@container(max-width:480px){.sequence-fade{--fade-width:18px}}
.sequence-stack{display:flex;flex-direction:column;align-items:flex-start;flex:none;width:150px;margin:0 22px 0 0;
 padding:0;border:0;background:none;text-align:left;cursor:pointer;color:var(--accent-text);font:inherit}
.sequence-pile{position:relative;isolation:isolate;margin:24px 0 10px 14px;width:132px;height:86px;
 display:flex;flex-direction:column;justify-content:center;padding:10px 12px;border-radius:9px;
 color:light-dark(#1d7a3c,#6fd08c);background:light-dark(#e5f6ea,#17251e);
 border:1px solid color-mix(in srgb,currentColor 35%,var(--frame));
 box-shadow:-7px -7px 0 -1px var(--frame),-7px -7px 0 color-mix(in srgb,currentColor 25%,var(--frame)),
 -14px -14px 0 -1px var(--frame),-14px -14px 0 color-mix(in srgb,currentColor 15%,var(--frame))}
.sequence-pile b{font-size:22px}
.sequence-pile small{font-size:12px;color:light-dark(#245634,#9fcdb4)}
.sequence-toggle{font-size:12px;margin-left:14px;white-space:normal}
.sequence-frame ol{margin:0;padding:0;list-style:none}
.sequence-line{display:flex;flex:none;align-items:flex-start}
.sequence-step{position:relative;flex:none;width:296px;padding-right:34px}
.sequence-parallel,.sequence-stack>.sequence-label{display:block;height:16px;white-space:nowrap;
 font-size:11px;font-weight:700;letter-spacing:.08em;text-transform:uppercase;color:var(--ink-3)}
.sequence-parallel{margin-bottom:10px}
.sequence-label:has(.sequence-now:not(:empty)){color:light-dark(#835600,#f0b648)}
.sequence-step:has(~.sequence-step:not([hidden]))::before,.sequence-step:has(~.sequence-step:not([hidden]))::after{
 content:"";position:absolute;right:16px;top:78px;width:11px;height:2px;background:var(--ink-3);opacity:.75}
.sequence-step:has(~.sequence-step:not([hidden]))::after{right:4px;top:73px;width:0;height:0;background:none;
 border:6px solid transparent;border-left-color:var(--ink-3)}
.sequence-step>ol{display:flex;flex-direction:column;gap:10px}
.sequence-item{display:flex;flex-direction:column;justify-content:space-between;gap:8px;
 min-height:106px;padding:10px 12px;border:1px solid var(--line);border-radius:9px;font-size:13px;
 background:color-mix(in srgb,var(--ink) 3%,var(--frame));overflow-wrap:anywhere}
.sequence-item.here{border-color:var(--accent);box-shadow:0 0 0 1px var(--accent)}
.sequence-item:hover{background:var(--hover)}
.sequence-step .sequence-item{position:relative;border-left:3px solid var(--ink-3)}
.sequence-step .sequence-item:has(.list-state){border-left-color:transparent}
/* The first label draws the card edge in its own color. */
.sequence-state>.list-state:first-child::before{content:"";position:absolute;inset:-1px -1px -1px -3px;
 pointer-events:none;border-left:3px solid currentColor;border-radius:9px}
.sequence-top{display:flex;align-items:center;gap:8px;font-size:12px;color:var(--ink-2);min-height:17px}
.sequence-top .list-type{display:inline-flex;margin:0;flex:none}
.sequence-top .list-type svg{width:16px;height:16px;fill:none;stroke:currentColor;stroke-width:2;
 stroke-linecap:round;stroke-linejoin:round}
.sequence-top>.list-number-reference{font-size:12px;flex:none}
.sequence-owner{min-width:0;overflow:hidden;white-space:nowrap;text-overflow:ellipsis}
.sequence-here{margin-left:auto;white-space:nowrap;font-size:10px;font-weight:700;letter-spacing:.06em;text-transform:uppercase;color:var(--accent-text)}
.sequence-title{font-size:13.5px;font-weight:600;line-height:1.25;display:-webkit-box;-webkit-line-clamp:2;
 -webkit-box-orient:vertical;overflow:hidden}
.sequence-details,.sequence-state{display:flex;flex-wrap:wrap;align-items:center;gap:4px}
.sequence-eta{font-size:11.5px;color:var(--ink-2);margin-left:auto}
.sequence-item .list-state{font-size:11px;font-weight:700;padding:1px 8px;border-radius:999px}
.sequence-add,.sequence-top [data-unlink-item]{margin:0;position:absolute;display:inline-grid;place-items:center;opacity:0;
 padding:0;width:22px;height:22px;min-height:22px;border:1px solid var(--ink-3);border-radius:6px;
 background:var(--card);color:var(--ink);font:inherit;font-size:15px;line-height:1;cursor:pointer}
.sequence-add[data-sequence-add="related"]{top:-4px;right:34px}
.sequence-add[data-sequence-add="after"]{top:96px;right:6px}
.sequence-top [data-unlink-item]{position:relative;flex:none;margin:-3px 0 -3px auto;color:light-dark(#b42323,#ef7372)}
.sequence-here+[data-unlink-item]{margin-left:0}
.sequence-top [data-unlink-item] svg{width:14px;height:14px}
.sequence-step:is(:hover,:focus-within)>.sequence-add,.sequence-add[aria-expanded=true],
.sequence-item:is(:hover,:focus-within) [data-unlink-item]{opacity:1}
.sequence-add:is(:hover,:focus-visible,[aria-expanded=true]){border-color:var(--accent);color:var(--accent)}
.sequence-frame .list-type[aria-description]{position:relative}
.sequence-frame [aria-description]:is(:hover,:focus-visible){z-index:3}
.sequence-frame [aria-description]:is(:hover,:focus-visible)::after{
 content:attr(aria-description);position:absolute;left:var(--tip-x,0px);bottom:var(--tip-y,calc(100% + 5px));
 width:max-content;max-width:var(--tip-width,280px);box-sizing:border-box;padding:4px 8px;pointer-events:none;
 border:1px solid var(--ink-3);border-radius:6px;background:var(--bg);color:var(--ink);font:500 12px/1.4 system-ui,sans-serif;
 text-transform:none;letter-spacing:normal;white-space:normal}
/* With a pointer, Unlink takes the place of the label. */
@media(hover:hover){
 .sequence-here+[data-unlink-item]{margin-left:-30px}
 .sequence-item:is(:hover,:focus-within) .sequence-here:has(+[data-unlink-item]){opacity:0}
}
@media(hover:none){
 /* Leave 18 px of padding and a 1 px frame on each side. */
 .sequence-step{width:min(314px,100cqw - 38px);padding-right:52px}
 .sequence-add,.sequence-top [data-unlink-item]{opacity:1;width:44px;height:44px;min-height:44px;
  border-width:0;background:none;isolation:isolate}
 :is(.sequence-add,.sequence-top [data-unlink-item])::before{content:"";position:absolute;inset:11px;z-index:-1;
  border:1px solid;border-color:inherit;border-radius:6px;background:var(--card)}
 .sequence-top [data-unlink-item]{margin-block:-14px;margin-right:-11px}
 .sequence-add[data-sequence-add="related"]{top:-18px;right:41px}
 .sequence-add[data-sequence-add="after"]{right:4px;top:80px}
}
'''

SCRIPT = r'''
const linkedItemSaves=new Set(),pendingSequenceRemovals=new Map(),observedSequenceHolds=new Set();
function sequenceKey(section){
 return recordFromDetail(section)?.dataset.key.split('/')[0]+'/'+section.dataset.sequenceLinks;
}
function sequenceHolds(section){
 return JSON.parse(section.dataset.sequenceHolds || '[]');
}
function sequenceIsSaving(section,key){
 return linkedItemSaves.has(key) || pendingSequenceRemovals.has(sequenceKey(section)) || sequenceHolds(section).length>0;
}
function sequenceError(section,message){
 const error=section.querySelector('[data-unlink-error]');
 error.textContent=message;error.hidden=!message;
}
function signedSequence(section,key){
 return editRequest(key,{request:section.dataset.unlinkRequest,token:section.dataset.unlinkToken});
}
async function saveLinkedItem(key,signed,action,words,request,showError,submit){
 if(linkedItemSaves.has(key)) return false;
 const view=activeListCard()?.item?.dataset.key===key ? activeListCard().view : tableView;
 const reading=view.openItem?.dataset.key===key ? view.startItemRequest(key) : null;
 const [keeper,id]=key.split('/');
 const body=new URLSearchParams({...signed,keeper,id,request,action,words,until:''});
 linkedItemSaves.add(key);
 startListSave();
 const answer=readEditedAnswer(key);
 let saved=false,applied=true,result;
 try{
  result=await (submit ? submit(body) : postListEdit(body,'The link could not be saved.'));
  if(result.applied===false){
   saved=true;applied=false;
   throw new Error(result.reason);
  }
  clearSavedNotice(key,action);
  if(result.detail_unavailable || result.sequence_key && result.sequence_key!==key){
   const section=await readSavedField(key,request,'[data-sequence]');
   if(!section){
    saved=true;
    showError?.(savedRefreshMessage);
    return true;
   }
   result.sequence_html=section.outerHTML;
  }
  if(typeof result.sequence_html!=='string') throw new Error('The saved Sequence could not be displayed.');
  saved=true;
  if(reading && view.currentItemRequest(reading)){
   const field=document.activeElement,cursor=[field?.selectionStart,field?.selectionEnd,field?.selectionDirection];
   view.updateItemDetail(view.openItem,detail=>{
    rememberSequence(detail);
    const current=detail.querySelector('[data-sequence]');
    const template=document.createElement('template');template.innerHTML=result.sequence_html;
    if(current) current.replaceWith(...template.content.childNodes);
    else detail.querySelector('.list-item-fields')?.after(template.content);
    installSequence(detail,view);
   });
   keepSequenceState(view.openItem,view,{field,cursor});
  }
 }catch(error){if(!(error instanceof SendUndone)) showError?.(error.message,error.sequenceRestoreFailed);}
 finally{
  linkedItemSaves.delete(key);
  answer.end(saved && applied,result);
  saving--;
  refreshAfterListSave(saved);
 }
 return saved && applied;
}
function showSequenceRemoval(section,number,hidden){
 const card=section.querySelector('[data-sequence-number="'+number+'"]');
 if(!card) return;
 card.hidden=hidden;
 layoutSequence(section);
}
function layoutSequence(section){
 const stack=section.querySelector('[data-sequence-stack]');
 const expanded=stack.getAttribute('aria-expanded')==='true';
 let count=0,current=0,completed=0,items=0;
 for(const step of section.querySelectorAll('.sequence-step')){
  const cards=[...step.querySelectorAll('[data-sequence-number]:not([hidden])')];
  const done=cards.length>0 && completed===count &&
   cards.every(card=>card.dataset.state==='Delivered' || card.dataset.state==='Closed');
  step.toggleAttribute('data-completed',done);
  step.hidden=!cards.length || (done && !expanded);
  if(!cards.length) continue;
  if(done){completed++;items+=cards.length;}
  step.querySelector('[data-step-number]').textContent=String(++count);
  step.querySelector('.sequence-now').textContent=count===completed+1 ? ' · now' : '';
  if(cards.some(card=>card.hasAttribute('aria-current'))) current=count;
  for(const button of step.querySelectorAll('[data-sequence-add]')){
   const suffix=button.dataset.sequenceAdd==='after' ? 'after step ' : 'in parallel to step ';
   const label='Add an existing item '+suffix+count;
   button.setAttribute('aria-label',label);button.setAttribute('aria-description',label);
  }
 }
 section.querySelector('[data-sequence-place]').textContent=current ? '· step '+current+' of '+count : '';
 section.querySelector('.sequence-note span').hidden=count<2;
 stack.hidden=!completed;
 stack.querySelector('.sequence-label').textContent=!completed ? '' : completed===1 ? 'Step 1' : 'Steps 1 to '+completed;
 stack.querySelector('small').textContent=completed ? stack.dataset.completedStates : '';
 stack.querySelector('b').textContent=!items ? '' : items===1 ? '1 item' : items+' items';
 const target=completed===1 ? 'the completed step' : 'the '+completed+' completed steps';
 stack.querySelector('.sequence-toggle').textContent=!completed ? '' : expanded ? 'Hide '+target+' ‹' : 'Show '+target+' ›';
 sequenceFades(section.querySelector('.sequence-scroll'));
}
function updateSequenceState(detail,state,badges){
 const card=detail.querySelector('[data-sequence-number][aria-current="true"]');
 if(!card) return;
 card.querySelector('.sequence-state').innerHTML=badges;
 card.dataset.state=state;
 const eta=card.querySelector('.sequence-eta');
 if(eta) eta.hidden=state==='Closed' || state==='Delivered';
 layoutSequence(card.closest('[data-sequence]'));
}
function revealInFrame(frame,element){
 const sequence=frame.matches('.sequence-scroll');
 const area=frame.getBoundingClientRect(),box=element.getBoundingClientRect();
 const left=area.left+frame.clientLeft,top=area.top+frame.clientTop;
 const shift=(start,end,size,fade)=>{
  if(end-start>size) return start;
  const margin=sequence ? Math.min(fade,(size-(end-start))/2) : 0;
  return start<margin ? start-margin : Math.max(0,end-size+margin);
 };
 const bounds=sequence ? element.closest('.sequence-step').getBoundingClientRect() : box;
 frame.scrollBy(shift(bounds.left-left,bounds.right-left,frame.clientWidth,90),
                shift(box.top-top,box.bottom-top,frame.clientHeight,70));
}
function revealSequence(element){
 if(element) revealInFrame(element.closest('.sequence-scroll'),element);
}
function sequenceFades(frame){
 const fade=frame.nextElementSibling;
 const area=frame.getBoundingClientRect(),line=frame.querySelector('.sequence-line').getBoundingClientRect();
 const stack=frame.querySelector('[data-sequence-stack]');
 const first=frame.querySelector('.sequence-step:not([hidden])>ol');
 const cards=first?.getBoundingClientRect() ?? line;
 const start=stack.hidden ? cards : stack.getBoundingClientRect();
 const left=area.left+frame.clientLeft,top=area.top+frame.clientTop;
 // Each step has the same space for its arrow after the cards.
 const arrow=first ? first.parentElement.offsetWidth-cards.width : 0;
 const edges={left:left-start.left,top:top-start.top,
  right:line.right-arrow-left-frame.clientWidth,
  bottom:Math.max(line.bottom,start.bottom)-top-frame.clientHeight};
 // Keep the scroll bars clear. A bar that takes no space covers about 9 pixels of the cards.
 const bar=(space,scrolls)=>(space || (scrolls ? 9 : 0))+'px';
 fade.style.right=bar(frame.offsetWidth-frame.clientWidth,frame.scrollHeight>frame.clientHeight);
 fade.style.bottom=bar(frame.offsetHeight-frame.clientHeight,frame.scrollWidth>frame.clientWidth);
 for(const [edge,distance] of Object.entries(edges))
  fade.style.setProperty('--'+edge,distance>1 ? 'var(--frame)' : 'transparent');
}
const activeSequenceTips=new Set();
function showSequenceTip(event){
 const control=event.target.closest('[aria-description]');
 if(!control) return;
 activeSequenceTips.add(control);
 placeSequenceTips();
}
function placeSequenceTips(){
 for(const control of activeSequenceTips){
  if(control.matches(':hover,:focus-visible')) sequenceTip(control);
  else activeSequenceTips.delete(control);
 }
}
// A scroll of the page or of the frame moves the control below a different edge.
document.addEventListener('scroll',placeSequenceTips,true);
function sequenceTip(control){
 const frame=control.closest('.sequence-scroll');
 const bounds=frame.getBoundingClientRect(),rect=control.getBoundingClientRect();
 control.style.setProperty('--tip-width',Math.max(1,frame.clientWidth-8)+'px');
 const tip=getComputedStyle(control,'::after');
 const width=parseFloat(tip.width),height=parseFloat(tip.height);
 if(!width || !height) return;
 const header=parseFloat(getComputedStyle(document.documentElement).getPropertyValue('--page-top-height')) || 0;
 const top=Math.max(bounds.top,header);
 const x=Math.max(bounds.left+4,Math.min(rect.right-width,bounds.left+frame.clientWidth-width-4));
 control.style.setProperty('--tip-x',x-rect.left-control.clientLeft+'px');
 control.style.setProperty('--tip-y',rect.top-top>height+8 ? 'calc(100% + 5px)' : (-height-5)+'px');
}
// A table refresh can replace the entire detail before it calls installSequence.
const sequenceViews=new WeakMap();
const sequenceFrames=new WeakMap();
/** Give the place of a step on the screen, from the left of its frame. */
function stepLeft(step){
 return step.getBoundingClientRect().left-step.closest('.sequence-scroll').getBoundingClientRect().left;
}
function rememberSequence(detail){
 const frame=detail.querySelector('.sequence-scroll');
 const active=sequenceFrames.get(frame);
 if(!active || !frame.clientWidth) return;
 active.place={left:frame.scrollLeft,top:frame.scrollTop,steps:[...frame.querySelectorAll('.sequence-step')].map(stepLeft),
  expanded:frame.querySelector('[data-sequence-stack]').getAttribute('aria-expanded')==='true'};
}
// A browser drops the scroll place of a frame that moves in the page.
function restoreSequence(detail){
 const frame=detail?.querySelector('.sequence-scroll');
 const place=sequenceFrames.get(frame)?.place;
 if(place) frame.scrollTo(place.left,place.top);
}
function installSequence(detail,view){
 const section=detail.querySelector('[data-sequence]');
 if(!section) return;
 installSequenceHolds(section);
 const frame=section.querySelector('.sequence-scroll'),stack=frame.querySelector('[data-sequence-stack]');
 const session=view.openSession,key=recordFromDetail(section)?.dataset.key;
 const last=sequenceViews.get(view);
 const same=last && last.session===session && last.key===key;
 if(same && last.frame===frame) return;
 const saved=same ? last.place : null;
 last?.observer.disconnect();
 const here=frame.querySelector('[aria-current="true"]');
 stack.setAttribute('aria-expanded',String(saved?.expanded ?? !!here?.closest('[data-completed]')));
 layoutSequence(section);
 const save=()=>{
  if(!frame.isConnected || !frame.clientWidth) return;
  sequenceFades(frame);
  rememberSequence(detail);
 };
 let initial=true;
 const measure=()=>{
  if(initial && frame.clientWidth){
   initial=false;
   if(saved) frame.scrollTo(saved.left,saved.top);
   else{
    frame.scrollTo(0,0);
    revealSequence(here);
   }
  }
  save();
 };
 const observer=new ResizeObserver(measure);
 const active={session,key,frame,observer};
 sequenceViews.set(view,active);
 sequenceFrames.set(frame,active);
 measure();
 observer.observe(frame);
 observer.observe(frame.querySelector('.sequence-line'));
 frame.onscroll=save;
 frame.onmouseover=showSequenceTip;
 frame.addEventListener('focusin',showSequenceTip);
 stack.onclick=()=>{
  stack.setAttribute('aria-expanded',String(stack.getAttribute('aria-expanded')!=='true'));
  layoutSequence(section);
  save();
 };
}
const shownSequences=new WeakMap();
/** A new Sequence section takes the refusal text and the open add box, with its words, from the section it replaces.
 The box stays in its step while that step exists. The completed steps open when they would hide a box that was shown. */
function keepSequenceState(item,view,typing={}){
 if(item!==view.openItem) return;
 const section=recordDetails(item).querySelector('[data-sequence]'),session=view.openSession;
 if(!section) return;
 const previous=shownSequences.get(view);
 shownSequences.set(view,{section,session});
 if(!previous || previous.session!==session || previous.section===section) return;
 const error=previous.section.querySelector('[data-unlink-error]');
 if(!error.hidden && error.textContent!==savedRefreshMessage) sequenceError(section,error.textContent);
 const add=previous.section.querySelector('[data-link-add]');
 if(add.hidden) return;
 const button=previous.section.querySelector('[data-sequence-add][aria-expanded="true"]');
 const numbers=step=>[...step.querySelectorAll('[data-sequence-number]')].map(card=>card.dataset.sequenceNumber);
 const from=button.closest('.sequence-step'),shown=numbers(from);
 const steps=[...section.querySelectorAll('.sequence-step')];
 // Item 410: the words stay when no step has an item of the old step. The box then opens in the last step.
 const step=steps.find(next=>numbers(next).some(number=>shown.includes(number))) ??
  steps.findLast(next=>!next.hidden) ?? steps.at(-1);
 if(!step) return;
 const opens=!from.hidden && step.hidden && step.hasAttribute('data-completed');
 if(opens){
  section.querySelector('[data-sequence-stack]').setAttribute('aria-expanded','true');
  layoutSequence(section);
 }
 const place=step.querySelector('[data-sequence-add="'+button.dataset.sequenceAdd+'"]');
 const words=add.querySelector('[data-link-add-input]'),input=openSequencePicker(place,words.value);
 // The frame has its full size again, so it can take the scroll place of the frame that it replaces.
 const scroll=sequenceFrames.get(previous.section.querySelector('.sequence-scroll'))?.place;
 if(scroll){
  const frame=section.querySelector('.sequence-scroll');
  frame.scrollTo(scroll.left,scroll.top);
  // The steps that open before the box move it to the right. Scroll to put it back at its place on the screen.
  const index=[...previous.section.querySelectorAll('.sequence-step')].indexOf(from);
  if(opens) frame.scrollBy(stepLeft(step)-scroll.steps[index],0);
 }
 rememberSequence(recordDetails(item));
 if(typing.field!==words) return;
 input.focus({preventScroll:true});
 input.setSelectionRange(...typing.cursor);
 // The new list keeps the match that nate selected.
 const matches=box=>box.querySelector('[data-link-add-matches]');
 matches(section).replaceChildren(...matches(add).childNodes);
 showLinkMatches(input,true);
}
// The "Starts" menu can keep the focus after it closes, so only an open menu is in use.
const startMenuInUse='[data-start-delay-choice]'+(CSS.supports('selector(:open)') ? ':open' : ':focus');
function sequenceFieldInUse(item){
 const sequence=item && recordDetails(item)?.querySelector('[data-sequence]');
 if(!sequence) return false;
 return sequence.contains(document.activeElement?.closest('[data-link-add],[data-start-delay-custom]') ?? null) ||
  Boolean(sequence.querySelector(startMenuInUse));
}
const heldSequenceViews=new WeakSet();
function sequenceFieldHoldsRefresh(view){
 if(!sequenceFieldInUse(view.openItem)) return false;
 if(!heldSequenceViews.has(view)) void refreshAfterSequenceField(view);
 return true;
}
async function refreshAfterSequenceField(view){
 heldSequenceViews.add(view);
 do await new Promise(resolve=>setTimeout(resolve,200));
 while(saving || sequenceFieldInUse(view.openItem));
 heldSequenceViews.delete(view);
 void pageRefresh.refresh(true);
}
function projectSequenceRemoval(group,number,hidden){
 for(const section of document.querySelectorAll('[data-sequence][data-linked-items]'))
  if(sequenceKey(section)===group) showSequenceRemoval(section,number,hidden);
}
function sequenceHoldSections(group,hold){
 return [...document.querySelectorAll('[data-sequence][data-linked-items]')].filter(section=>
  sequenceKey(section)===group || (hold && sequenceHolds(section).some(([id])=>id===hold)));
}
function showSequenceHoldFailure(group,hold,message,restoreFailed){
 for(const section of sequenceHoldSections(group,hold)){
  if(restoreFailed) section.querySelector('.sequence-frame').hidden=true;
  sequenceError(section,message);
 }
}
async function readSequenceHold(response){
 const result=await response.json();
 if(!response.ok) throw Object.assign(new Error(result.reason || 'The unlink could not be saved.'),
  {sequenceRestoreFailed:result.sequence_restore_failed===true});
 return result;
}
function sequenceUndoLabel(number){return 'Undo unlink of #'+number;}
function sequenceUndoText(number,seconds){return 'Unlinked #'+number+'. '+Math.ceil(seconds)+' seconds left.';}
function clearSequenceHold(group,hold,number,restore){
 for(const section of sequenceHoldSections(group,hold)){
  const remaining=sequenceHolds(section).filter(([id])=>id!==hold);
  section.dataset.sequenceHolds=JSON.stringify(remaining);
  if(restore && !remaining.some(([,target])=>String(target)===String(number)))
   showSequenceRemoval(section,number,false);
 }
}
function installSequenceHolds(section){
 const group=sequenceKey(section),own=pendingSequenceRemovals.get(group);
 if(own) showSequenceRemoval(section,own.number,true);
 for(const [hold,number,until] of sequenceHolds(section)){
  if(observedSequenceHolds.has(hold) || [...pendingSequenceRemovals.values()].some(({id})=>id===hold)) continue;
  observedSequenceHolds.add(hold);
  void followSequenceHold(group,hold,number,until);
 }
}
async function followSequenceHold(group,hold,number,until){
 const seconds=Math.max(0,until-Date.now()/1000);
 const undo=seconds && heldFetch.showSaved({hold,seconds,reason:sequenceUndoText(number,seconds),undoLabel:sequenceUndoLabel(number)});
 let saved=false,restoreFailed=false;
 try{
  if(undo) void undo.done.catch(()=>{});
  if(saveOutbox.handlesRefusal(hold)) return;
  await readSequenceHold(await heldFetch.resume(hold,{requestTimeoutSeconds:listRequestSeconds()}));
  saved=true;
 }catch(error){
  restoreFailed=error.sequenceRestoreFailed;
  if(!(error instanceof SendUndone)) showSequenceHoldFailure(group,hold,error.message,restoreFailed);
 }finally{
  undo?.close?.();
  clearSequenceHold(group,hold,number,!saved && !restoreFailed);
  if(saved) void pageRefresh.refresh(true);
 }
}
async function unlinkListItem(button){
 const key=recordFromDetail(button)?.dataset.key,section=button.closest('[data-sequence]');
 if(!key || sequenceIsSaving(section,key)) return;
 const number=button.dataset.unlinkItem,group=sequenceKey(section),signed=signedSequence(section,key);
 const words=JSON.stringify([Number(number),JSON.parse(section.dataset.sequenceLinks)]);
 const request=freshListRequest(signed.request),id=heldFetch.newId();
 sequenceError(section,'');
 pendingSequenceRemovals.set(group,{number,id});
 projectSequenceRemoval(group,number,true);
 let restoreFailed=false;
 const saved=await saveLinkedItem(key,signed,'sequence-unlink',words,request,(message,failed)=>{
  restoreFailed=failed;
  showSequenceHoldFailure(group,pendingSequenceRemovals.get(group)?.id,message,failed);
 },async body=>{
  const response=await heldFetch(actionPath,{method:'POST',body,requestTimeoutSeconds:listRequestSeconds(),releaseOnPageHide:false,
   itemName:listItemName(key),buttonName:button.getAttribute('aria-label') || button.textContent.trim(),joinHold:true,undoText:seconds=>sequenceUndoText(number,seconds),undoLabel:sequenceUndoLabel(number)},null,
   hold=>pendingSequenceRemovals.set(group,{number,id:hold}),id);
  return readSequenceHold(response);
 });
 const hold=pendingSequenceRemovals.get(group)?.id ?? id;
 pendingSequenceRemovals.delete(group);
 clearSequenceHold(group,hold,number,!saved && !restoreFailed);
}
async function previewSequenceEdit(editor,label,save){
 const preview=document.createElement('span');
 preview.textContent=label;
 editor.before(preview);
 editor.hidden=true;
 try{return await save();}
 finally{preview.remove();editor.hidden=false;}
}
function openSequencePicker(button,words=''){
 const add=button.closest('[data-sequence]').querySelector('[data-link-add]'),input=add.querySelector('[data-link-add-input]');
 add.hidden=false;
 button.setAttribute('aria-expanded','true');
 button.closest('.sequence-step').querySelector('ol').before(add);
 input.value=words;
 return input;
}
/** Close the open add box and give its button. */
function closeSequencePicker(detail){
 const button=detail.querySelector('[data-sequence-add][aria-expanded="true"]');
 if(!button) return null;
 const section=button.closest('[data-sequence]'),add=section.querySelector('[data-link-add]');
 const input=add.querySelector('[data-link-add-input]');
 // A copy for a dialog starts with an empty box. Only a live box can keep a row visible.
 if(input.isConnected) queueMicrotask(()=>{releaseDraftRows();tableView.apply(false);});
 button.setAttribute('aria-expanded','false');
 add.hidden=true;input.value='';
 hideLinkMatches(add);sequenceError(section,'');
 return button;
}
function toggleSequencePicker(button){
 const section=button.closest('[data-sequence]');
 if(sequenceIsSaving(section,recordFromDetail(button).dataset.key)) return;
 if(closeSequencePicker(section)===button) return;
 const input=openSequencePicker(button);
 input.focus({preventScroll:true});
 showLinkMatches(input);
}
/** Item 1089: show the page rows that match the typed number or words, without the item and its links. */
function showLinkMatches(input,retain=false){
 const add=input.closest('[data-link-add]'),box=add.querySelector('[data-link-add-matches]');
 const words=input.value.trim().toLowerCase().replace(/^#/,'');
 const own=recordFromDetail(input)?.dataset.number;
 const section=add.closest('[data-sequence]');
 const linked=new Set([...section.querySelectorAll('[data-sequence-number]')].map(card=>card.dataset.sequenceNumber));
 const selected=retain && box.querySelector('[aria-selected="true"]')?.dataset.linkAddNumber;
 const found=new Map();
 const rows=words ? studioItems().concat(closedPending) : [];
 const titleOf=row=>!row.querySelector ? row.dataset.displayTitle ?? row.dataset.title :
  row.querySelector('td[data-label="Item"] strong')?.textContent ?? '';
 const exact=rows.find(row=>row.dataset.number===words);
 if(exact && words!==own && !linked.has(words)) found.set(words,titleOf(exact));
 for(const row of rows){
  const number=row.dataset.number;
  if(!number || number===own || linked.has(number) || found.has(number)) continue;
  const title=titleOf(row);
  if(number.startsWith(words) || title.toLowerCase().includes(words)) found.set(number,title);
  if(found.size===8) break;
 }
 const chosen=found.has(selected) ? selected : found.keys().next().value;
 box.replaceChildren(...[...found].map(([number,title])=>{
  const option=document.createElement('li'),mark=document.createElement('b');
  option.setAttribute('role','option');option.setAttribute('aria-selected',String(number===chosen));
  option.dataset.linkAddNumber=number;mark.textContent='#'+number;option.append(mark,title);
  return option;
 }));
 box.hidden=!found.size;
 input.setAttribute('aria-expanded',String(!box.hidden));
 revealSequence(add);
}
function hideLinkMatches(add){
 const box=add.querySelector('[data-link-add-matches]');
 box.hidden=true;box.replaceChildren();
 add.querySelector('[data-link-add-input]').setAttribute('aria-expanded','false');
}
function moveLinkMatch(add,step){
 const options=[...add.querySelectorAll('[data-link-add-number]')];
 if(!options.length) return;
 const current=options.findIndex(option=>option.getAttribute('aria-selected')==='true');
 const next=(current+step+options.length)%options.length;
 options.forEach((option,index)=>option.setAttribute('aria-selected',String(index===next)));
 const box=add.querySelector('[data-link-add-matches]');
 revealInFrame(box,options[next]);
}
async function linkListItem(add,picked=null){
 const input=add.querySelector('[data-link-add-input]');
 const chosen=picked ?? add.querySelector('[data-link-add-number][aria-selected="true"]');
 const typed=input.value.trim().replace(/^#/,'');
 const number=chosen ? Number(chosen.dataset.linkAddNumber) : (/^[0-9]+$/.test(typed) ? Number(typed) : 0);
 const section=add.closest('[data-sequence]');
 if(!number){sequenceError(section,'Type an item number or choose a match.');return;}
 const key=recordFromDetail(add)?.dataset.key;
 const button=section.querySelector('[data-sequence-add][aria-expanded="true"]');
 if(!key || !button || sequenceIsSaving(section,key)) return;
 const signed=signedSequence(section,key),order=button.dataset.sequenceAdd;
 const column=[...add.closest('.sequence-step').querySelectorAll('[data-sequence-number]')]
  .map(card=>Number(card.dataset.sequenceNumber));
 sequenceError(section,'');hideLinkMatches(add);
 let message='';
 const saved=await previewSequenceEdit(add,'#'+number,()=>saveLinkedItem(key,signed,'sequence-add',
  JSON.stringify([number,order,column]),freshListRequest(signed.request),reason=>{message=reason;}));
 // This section can stay until the next refresh, which must not find an open box or the saved words.
 if(saved) closeSequencePicker(section);
 if(message) sequenceError(section,message);
}
document.addEventListener('input',event=>{
 const input=event.target instanceof Element && event.target.closest('[data-link-add-input]');
 if(input instanceof HTMLInputElement) showLinkMatches(input);
});
document.addEventListener('keydown',event=>{
 const input=event.target instanceof Element && event.target.closest('[data-link-add-input]');
 if(!(input instanceof HTMLInputElement)) return;
 const add=input.closest('[data-link-add]');
 if(event.key==='ArrowDown' || event.key==='ArrowUp'){event.preventDefault();moveLinkMatch(add,event.key==='ArrowDown' ? 1 : -1);}
 else if(event.key==='Enter'){event.preventDefault();void linkListItem(add);}
 else if(event.key==='Escape'){
  const button=add.closest('[data-sequence]').querySelector('[data-sequence-add][aria-expanded="true"]');
  if(button){event.preventDefault();event.stopPropagation();toggleSequencePicker(button);button.focus();}
 }
},true);
document.addEventListener('mousedown',event=>{
 if(event.target instanceof Element && event.target.closest('[data-link-add-number]')) event.preventDefault();
});
/** List 1126: the item starts a set time after the items before it are complete. */
async function saveStartDelay(line,hours){
 const item=recordFromDetail(line),key=item?.dataset.key,section=line.closest('[data-sequence]');
 const shown=Number(line.dataset.startDelay),choice=line.querySelector('[data-start-delay-choice]');
 const custom=line.querySelector('[data-start-delay-custom]');
 const reset=()=>{
  const preset=[...choice.options].some(option=>option.value===String(shown));
  choice.value=preset ? String(shown) : 'custom';custom.hidden=preset;
 };
 if(!key || hours===shown){reset();return;}
 if(sequenceIsSaving(section,key)){reset();return;}
 const signed=signedSequence(section,key);
 const unit=custom.querySelector('[data-start-delay-unit]');
 const label=choice.value==='custom' ? custom.querySelector('input').value+' '+unit.selectedOptions[0].textContent+' later'
  : choice.selectedOptions[0].textContent;
 sequenceError(section,'');
 const saved=await previewSequenceEdit(line,'Starts '+label,()=>saveLinkedItem(key,signed,'start-delay',
  JSON.stringify([shown,hours]),freshListRequest(signed.request),message=>sequenceError(section,message)));
 if(saved) line.dataset.startDelay=String(hours);
 else reset();
}
document.addEventListener('change',event=>{
 const control=event.target instanceof Element && event.target.closest('[data-start-delay] :is(select,input)');
 if(!control) return;
 const line=control.closest('[data-start-delay]'),choice=line.querySelector('[data-start-delay-choice]');
 const custom=line.querySelector('[data-start-delay-custom]');
 if(control===choice){
  custom.hidden=choice.value!=='custom';
  if(choice.value==='custom') custom.querySelector('input').focus();
  else void saveStartDelay(line,Number(choice.value));
  return;
 }
 const count=Number(custom.querySelector('[data-start-delay-count]').value);
 const unit=Number(custom.querySelector('[data-start-delay-unit]').value);
 if(Number.isInteger(count) && count>0) void saveStartDelay(line,count*unit);
});
document.addEventListener('click',event=>{
 const unlink=event.target instanceof Element && event.target.closest('[data-unlink-item]');
 if(unlink && !event.defaultPrevented && event.button===0){void unlinkListItem(unlink);return;}
 const sequenceAdd=event.target instanceof Element && event.target.closest('[data-sequence-add]');
 if(sequenceAdd && !event.defaultPrevented && event.button===0){toggleSequencePicker(sequenceAdd);return;}
 const linkAdd=event.target instanceof Element && event.target.closest('[data-link-add-number]');
 if(linkAdd && !event.defaultPrevented && event.button===0){void linkListItem(linkAdd.closest('[data-link-add]'),linkAdd);return;}
});
'''
