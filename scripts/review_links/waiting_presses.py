"""List the presses of nate that the server or this browser still holds."""
from __future__ import annotations

import html
import json
from collections.abc import Iterable
from dataclasses import asdict, dataclass
from typing import Protocol
from urllib.parse import parse_qs

from scripts.review_links import go_ledger, new_item_dialog, unapplied_saves

HEADER = "X-Waiting-Presses"

# These List actions answer the item. An other action answers no request.
ITEM_ANSWERS = frozenset(("tell", "works", "not works", "remove"))


class ActiveBodies(Protocol):
    def active_bodies(self, path: str) -> tuple[bytes, ...]: ...


@dataclass(frozen=True)
class WaitingPress:
    """One press. `answer` is the ask or the question. It is empty for an answer to the full item."""
    item: str
    answer: str
    action: str


def _press(path: str, body: bytes) -> WaitingPress | None:
    fields = parse_qs(body.decode("utf-8"), keep_blank_values=True, strict_parsing=True)
    if path in (go_ledger.GO_PATH, go_ledger.GO_NO_PATH):
        if "delivery-mode" in fields:
            return None  # This body repeats words only.
        item, answer = f"{fields['keeper'][0]}/{fields['id'][0]}", fields["ask"][0]
    elif path == new_item_dialog.STUDIO_CARD_PATH:
        if fields.get("outcome") != ["answer"]:
            return None
        item, answer = (fields.get("studio_item") or fields["list_item"])[0], fields["row"][0]
    else:
        action = fields.get("action", [""])[0]
        if action not in ITEM_ANSWERS and action != "answer-question":
            return None
        item = f"{fields['keeper'][0]}/{fields['id'][0]}"
        answer = fields["question_id"][0] if action == "answer-question" else ""
    return WaitingPress(item, answer, unapplied_saves.button_name(path, fields))


def read(holds: ActiveBodies, list_paths: frozenset[str]) -> tuple[WaitingPress, ...]:
    """Read each press that waits on the server. A body that nobody can read gives no row."""
    presses: dict[WaitingPress, None] = {}
    for path in (go_ledger.GO_PATH, go_ledger.GO_NO_PATH, new_item_dialog.STUDIO_CARD_PATH, *sorted(list_paths)):
        for body in holds.active_bodies(path):
            try:
                press = _press(path, body)
            except (OSError, ValueError, LookupError):
                continue
            if press is not None:
                presses[press] = None
    return tuple(presses)


def text(presses: tuple[WaitingPress, ...]) -> str:
    """Write the list in ASCII, so it also fits in a header. It holds no words and no token."""
    return json.dumps([asdict(press) for press in presses], separators=(",", ":"))


def attribute(presses: tuple[WaitingPress, ...]) -> str:
    return f'data-waiting-presses="{html.escape(text(presses))}"'


STYLE = """
[data-waits-heading][data-none]:not([hidden]){display:none}
[data-waits-heading][data-none]:not([hidden])+.list-table{border-top:1px solid var(--line);border-radius:12px}
[data-stops-now]:not([hidden])+[data-waits-heading][data-none]:not([hidden])+.list-table{border-top:0;border-radius:0 0 12px 12px}
[data-waits-heading]:not([hidden])+.list-table:has([data-saved-answers]) :is([data-empty-result],[data-empty]),
[data-waits-heading]:not([hidden])+.list-table:has(+ [data-saved-answers]) :is([data-empty-result],[data-empty]){display:none}
.stop-row[data-saved-answer]{border-left-color:var(--line);background:var(--card)}
.stop-row[data-saved-answer] :is(.stop-controls,.stop-pill,.unapplied-save,.for-you-notice){display:none}
.list-ask[data-saved-answer]{border-color:var(--line)}
.list-ask[data-saved-answer] form,[data-studio-question-card][data-saved-answer] form{display:none}
[data-saved-text],.stop-main [data-saved-text]{margin:14px 0 0;color:var(--ink);overflow-wrap:anywhere}
.saved-answers{background:var(--card);text-align:left}
.saved-answers>.stops-group{border-top:1px solid var(--line)}
.list-table+.saved-answers{margin:16px 0;border:1px solid var(--line);border-radius:12px;overflow:hidden}
.list-table+.saved-answers>.stops-group{border-top:0}
"""


def script(list_paths: Iterable[str]) -> str:
    """Join the presses that the server holds with the presses that this browser holds."""
    paths = {"go": (go_ledger.GO_PATH, go_ledger.GO_NO_PATH), "card": new_item_dialog.STUDIO_CARD_PATH,
             "list": sorted(list_paths), "itemAnswers": sorted(ITEM_ANSWERS)}
    return "const waitingPressPaths=" + json.dumps(paths) + ";" + _SCRIPT


_SCRIPT = r'''
/** Read one stored save as a press, in the same way as the server. */
function waitingPress(entry){
 if(!entry.path || typeof entry.body!=='string') return null;
 const path=new URL(entry.path,location.origin).pathname,fields=new URLSearchParams(entry.body);
 let item=fields.get('keeper')+'/'+fields.get('id'),answer;
 if(waitingPressPaths.go.includes(path)){
  if(fields.has('delivery-mode')) return null;
  answer=fields.get('ask');
 }else if(path===waitingPressPaths.card){
  if(fields.get('outcome')!=='answer') return null;
  item=fields.get('studio_item') || fields.get('list_item');
  answer=fields.get('row');
 }else if(waitingPressPaths.list.includes(path)){
  const action=fields.get('action');
  if(action==='answer-question') answer=fields.get('question_id');
  else if(waitingPressPaths.itemAnswers.includes(action)) answer='';
 }
 return item && typeof answer==='string' ? {item,answer,action:entry.button,words:Boolean(tellOrAsk(entry)),stored:entry.stored} : null;
}
/** Read the words of a Tell or an Ask. */
function tellOrAsk(entry){
 if(!entry.path || typeof entry.body!=='string') return;
 const fields=new URLSearchParams(entry.body);
 if(!waitingPressPaths.list.includes(new URL(entry.path,location.origin).pathname) ||
    !['tell','question'].includes(fields.get('action')) || !fields.get('words')) return;
 return {id:entry.id,item:fields.get('keeper')+'/'+fields.get('id'),words:fields.get('words'),stored:entry.stored};
}
/** Keep the presses that wait: the list of the server and the saves of this browser. */
function createWaitingPresses({resolve,changed}){
 // The saves of all frames of one tab share the outbox of the top page.
 let owner=window;
 try{if(window.top.saveOutbox && window.top.saveOutbox===window.saveOutbox) owner=window.top;}catch{}
 const saves=new Map();
 let server=[],presses=[];
 function join(){
  const known=[...saves.values()].filter(save=>save.press);
  // The page of a press shows it in its own way, so its own press never counts here.
  // Unsaved words show in the box of their item, so their press does not count here also.
  const own=known.filter(save=>save.own || save.sent).map(save=>save.press);
  const others=known.filter(save=>!save.own && !save.sent).map(save=>save.press);
  // The server knows if it has a press that this browser still sends.
  presses=[...others.filter(press=>press.unsavedReason==='save_failed'),
   ...server.filter(press=>!own.some(other=>other.answer===press.answer && resolve(other.item)===resolve(press.item))),
   ...others.filter(press=>press.unsavedReason!=='save_failed')];
 }
 function scan(){
  const entries=new Map((window.saveOutbox?.unanswered?.() ?? []).map(entry=>[entry.key,entry]));
  let other=false,ended=false,marked=false;
  for(const [key,entry] of entries){
   let save=saves.get(key);
   if(!save){
    const press=waitingPress(entry);
    const own=window.saveOutbox.active.has(key) && entry.pressedAt>=performance.timeOrigin;
    saves.set(key,save={id:entry.id,press,own,words:tellOrAsk(entry)});
    if(press && !own) other=true;
   }
   const sent=entry.unsavedReason && save.words ? {...save.words,unsavedReason:entry.unsavedReason} : undefined;
   // A press with a hold ID is on the server.
   const unsavedReason=entry.unsavedReason==='save_failed' ? 'save_failed' : entry.hold ? undefined : 'not_confirmed';
   if(sent?.unsavedReason!==save.sent?.unsavedReason ||
      save.press && !save.own && unsavedReason!==save.press.unsavedReason) marked=true;
   save.sent=sent;
   if(save.press) save.press.unsavedReason=unsavedReason;
  }
  for(const [key,save] of saves){
   if(entries.has(key) || save.ended!==undefined) continue;
   save.ended=performance.now();
   if((save.press || save.words) && !save.own) ended=true;
   if(save.sent) marked=true;
   save.sent=undefined;
   // The press stays until the list of the server shows its result. It has no failure text then.
   if(save.press) save.press.unsavedReason=undefined;
  }
  join();
  return {other,ended,marked};
 }
 function check(){
  const {other,ended,marked}=scan();
  if(other || ended || marked) changed(ended);
 }
 owner.addEventListener('console-save-changed',check);
 addEventListener('pagehide',()=>owner.removeEventListener('console-save-changed',check));
 addEventListener('pageshow',event=>{
  if(!event.persisted) return;
  owner.addEventListener('console-save-changed',check);
  check();
 });
 return {
  /** Read the list of the server from a page that started at this time. Return true if a press changed. */
  read(text,started){
   if(text===null || text===undefined) return false;
   const before=JSON.stringify(presses);
   scan();
   server=JSON.parse(text);
   // Only a read that started after the final reply can show its result.
   for(const [key,save] of saves) if(save.ended<=started) saves.delete(key);
   join();
   return JSON.stringify(presses)!==before;
  },
  any:()=>presses.length>0,
  /** Read the words on this item that the server has not saved. */
  unsaved(item){
   const sent=[...saves.values()].map(save=>save.sent).filter(sent=>sent && resolve(sent.item)===item);
   if(sent.length) return {ids:sent.map(({id})=>id),words:sent.map(({words})=>words).join('\n\n'),
    unsavedReason:sent[0].unsavedReason,stored:sent.every(({stored})=>stored)};
  },
  unsavedItems:()=>new Set([...saves.values()].filter(save=>save.sent).map(save=>resolve(save.sent.item))),
  /** Say if this item has unsaved words during this send. A send with its final reply gives undefined. */
  showsUnsaved(id,item){
   const save=[...saves.values()].find(save=>save.id===id && save.ended===undefined);
   return save && Boolean(this.unsaved(item));
  },
  find:(item,answer)=>presses.find(press=>(!press.answer || press.answer===answer) && resolve(press.item)===item),
 };
}
const savedAnswerLines=new WeakMap();
/** Change "Needs your approval" to "Your approval" while the answer waits. */
function nameSavedAsk(box,saved){
 const title=box.querySelector(':scope>h3');
 if(!title) return;
 const [from,to]=saved ? ['Needs your ','Your '] : ['Your ','Needs your '];
 if(title.textContent.startsWith(from)) title.textContent=to+title.textContent.slice(from.length);
}
function savedAnswerText({action,words,unsavedReason,stored}){
 if(!unsavedReason) return 'You pressed '+action+'. Your answer is saved and waits. You do not need to do anything.';
 // The browser could not store this press, so a reload loses it.
 if(!stored) return words ? 'Your words are not saved yet. Keep this page open until they are saved.' :
  'Your answer is not saved yet. Keep this page open until it is saved.';
 // Only words have the reason 'no_answer'.
 if(unsavedReason==='no_answer') return 'The Studio does not answer. Your words stay here until they are saved. You do nothing.';
 return words ? 'Your words are not saved yet. They stay here until they are saved. You do nothing.' :
  'Your answer is not saved yet. It stays here until it is saved. You do nothing.';
}
/** Show in one box that its answer waits, or that the server has not saved it. */
function showSavedAnswer(box,press,put=line=>box.append(line)){
 let line=savedAnswerLines.get(box);
 if(box.hasAttribute('data-saved-answer')!==Boolean(press)) nameSavedAsk(box,Boolean(press));
 box.toggleAttribute('data-saved-answer',Boolean(press));
 if(!press){
  line?.remove();
  savedAnswerLines.delete(box);
  return;
 }
 if(!line){
  line=document.createElement('p');
  line.dataset.savedText='';
  line.setAttribute('role','status');
  savedAnswerLines.set(box,line);
 }
 const text=savedAnswerText(press);
 if(line.textContent!==text) line.textContent=text;
 if(!line.parentNode) put(line);
}
'''
