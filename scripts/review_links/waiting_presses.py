"""List the presses of nate that the server or this browser still holds."""
from __future__ import annotations

import html
import json
from collections.abc import Iterable
from dataclasses import asdict, dataclass
from typing import Literal, Protocol
from urllib.parse import parse_qs

from scripts.for_you.action import REVIEW_PATH
from scripts.review_links import for_you_page, go_ledger, new_item_dialog, save_fault, unapplied_saves

HEADER = "X-Waiting-Presses"

# These List actions answer the item. An other action answers no request.
ITEM_ANSWERS = frozenset(("tell", "works", "not works", "remove"))
# These List presses give an answer. The text of each other press names an action.
ANSWERS = (ITEM_ANSWERS - {"remove"}) | {"answer-question", "question"}
# These List actions send words of nate. The field `words` of a different action holds a value of the page.
WITH_WORDS = ANSWERS | {"remove", "read", "park", "schedule", "unpark", "unschedule", "unpause", "start-now", "top"}
# These List actions send the text before the edit and the new text.
EDITS = frozenset(("edit-title", "edit-description"))
# The page sends this List action without a press.
PAGE_ACTIONS = frozenset(("read-shown",))


class ActiveBodies(Protocol):
    def active_bodies(self, path: str) -> tuple[bytes, ...]: ...


@dataclass(frozen=True)
class WaitingPress:
    """One press. `answer` is the ask or the question. It is empty for an answer to the full item."""
    item: str
    answer: str
    action: str
    kind: Literal["answer", "action"] = "answer"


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
        if action not in ANSWERS:
            return WaitingPress(item, answer, unapplied_saves.button_name(path, fields), "action")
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
[data-saved-text],[data-saved-words],.stop-main :is([data-saved-text],[data-saved-words]){margin:14px 0 0;color:var(--ink);overflow-wrap:anywhere}
[data-saved-words]{white-space:pre-wrap}
.saved-answers{background:var(--card);text-align:left}
.saved-answers>.stops-group{border-top:1px solid var(--line)}
.list-table+.saved-answers{margin:16px 0;border:1px solid var(--line);border-radius:12px;overflow:hidden}
.list-table+.saved-answers>.stops-group{border-top:0}
"""


def script(list_paths: Iterable[str]) -> str:
    """Join the presses that the server holds with the presses that this browser holds."""
    paths = {"go": (go_ledger.GO_PATH, go_ledger.GO_NO_PATH), "card": new_item_dialog.STUDIO_CARD_PATH,
             "review": REVIEW_PATH, "clear": for_you_page.CLEAR_PATH, "list": sorted(list_paths), "itemAnswers": sorted(ITEM_ANSWERS),
             "answers": sorted(ANSWERS), "withWords": sorted(WITH_WORDS), "edits": sorted(EDITS),
             "pageActions": sorted(PAGE_ACTIONS)}
    return "const waitingPressPaths=" + json.dumps(paths) + ";\n" + save_fault.SCRIPT + _SCRIPT


_SCRIPT = r'''
/**
 * Read one stored save as a press. This is the one place that knows each press on an item.
 * The server reads the item and the answer in the same way.
 * `waits` is true for a press that the server also lists. The composer shows the words of its own presses.
 * `message` is true for a Tell and an Ask. `kind` names what the text says about a press without words.
 */
function waitingPress(entry){
 if(typeof entry?.path!=='string' || typeof entry.body!=='string' || !URL.canParse(entry.path,location.origin)) return null;
 const path=new URL(entry.path,location.origin).pathname,fields=new URLSearchParams(entry.body);
 const keeper=fields.get('keeper'),id=fields.get('id');
 const item=keeper?.trim() && id?.trim() ? keeper+'/'+id : '';
 const press={id:entry.id,item,answer:'',action:entry.button,
  words:fields.get('words') || fields.get('schedule_words') || '',kind:'answer',stored:entry.stored,waits:true,composer:false,message:false,failed:false};
 if(waitingPressPaths.go.includes(path)){
  if(!item) return null;
  const mode=fields.get('delivery-mode');
  if(mode===null) return {...press,answer:fields.get('ask'),composer:true};
  // This body sends the words of an earlier answer again, or it reads their state only.
  return mode==='status' ? null : {...press,words:mode==='retry' ? '' : press.words,kind:'action',waits:false};
 }
 if(path===waitingPressPaths.card || path===waitingPressPaths.review){
  const target=fields.get('studio_item') || fields.get('list_item');
  if(!target || !/^[^/]+\/L[1-9][0-9]*$/.test(target)) return null;
  const outcome=fields.get('outcome'),onQuestion=['answer','question','later'].includes(outcome);
  // A press on a linked change has no box for its text, so the composer shows its words.
  return {...press,item:target,answer:onQuestion ? fields.get('row') : '',
   words:entry.hasWords===false ? '' : fields.get('feedback') ?? '',kind:onQuestion ? 'answer' : 'action',composer:!onQuestion,
   waits:outcome==='answer',message:outcome==='question'};
 }
 // A row of the section at the top can have no item, so its own ID names it.
 if(path===waitingPressPaths.clear){
  const target=entry.itemKey;
  if(target && typeof target!=='string') return null;
  return {...press,item:target || '',answer:fields.get('card'),kind:'action',waits:false};
 }
 const action=fields.get('action');
 if(!item || !waitingPressPaths.list.includes(path) || !action || waitingPressPaths.pageActions.includes(action)) return null;
 const answer=['answer-question','question'].includes(action) && fields.get('question_id') || '';
 // Undo sends the previous title. It has no editor draft.
 const edits=waitingPressPaths.edits.includes(action) && !(action==='edit-title' && entry.hasWords===false);
 let words=waitingPressPaths.withWords.includes(action) ? press.words : '';
 if(edits){
  let pair;
  try{pair=JSON.parse(press.words);}catch{return null;}
  if(!Array.isArray(pair) || pair.length!==2 || !pair.every(text=>typeof text==='string')) return null;
  words=pair[1];
 }
 return {...press,answer,words,edits,tag:action==='add-tag' ? press.words : '',
  kind:waitingPressPaths.answers.includes(action) ? 'answer' : 'action',composer:!answer && !edits && action!=='add-tag',
  message:action==='tell' || action==='question',
  waits:action==='answer-question' || waitingPressPaths.itemAnswers.includes(action),
  // The button that sends this press again.
  value:{schedule:'park',unschedule:'unpark'}[action] ?? action};
}
/** Keep the presses that wait: the list of the server and the saves of this browser. */
function createWaitingPresses({resolve,changed}){
 // The saves of all frames of one tab share the outbox of the top page.
 let owner=window;
 try{if(window.top.saveOutbox && window.top.saveOutbox===window.saveOutbox) owner=window.top;}catch{}
 const saves=new Map();
 let server=[],presses=[];
 function join(){
  const known=[...saves.values()].flatMap(({press})=>press ? [press] : []);
  // A press that is not saved shows on its item, also on its own page.
  const failed=known.filter(press=>press.failed);
  // The page of a press shows it in its own way while it does not fail.
  const local=known.filter(press=>press.waits && (press.own || press.failed));
  // The server knows if it has a press that this browser still sends.
  presses=[...failed,
   ...server.filter(press=>!local.some(other=>other.answer===press.answer && resolve(other.item)===resolve(press.item))),
   ...known.filter(press=>press.waits && !press.own && !press.failed)];
 }
 function scan(){
  const entries=new Map((window.saveOutbox?.unanswered?.() ?? []).map(entry=>[entry.key,entry]));
  let other=false,ended=false,marked=false;
  for(const [key,entry] of entries){
   if(!saves.has(key)){
    const press=waitingPress(entry);
    if(press) press.own=window.saveOutbox.active.has(key) && entry.pressedAt>=performance.timeOrigin;
    saves.set(key,{press});
    if(press?.waits && !press.own) other=true;
   }
   const {press}=saves.get(key);
   if(!press) continue;
   const failed=Boolean(entry.unsavedReason),{fault}=entry;
   // A press with a hold ID is on the server. A press with no reason and no hold ID is on its way.
   const unsavedReason=entry.unsavedReason || (entry.hold ? undefined : 'not_confirmed');
   if(failed!==press.failed ||
      (failed || press.waits && !press.own) && (unsavedReason!==press.unsavedReason || fault!==press.fault)) marked=true;
   Object.assign(press,{failed,unsavedReason,fault});
  }
  for(const [key,save] of saves){
   if(entries.has(key) || save.ended!==undefined) continue;
   save.ended=performance.now();
   const {press}=save;
   if(!press) continue;
   if(!press.own) ended=true;
   if(press.failed) marked=true;
   // The press stays until the list of the server shows its result. It has no failure text then.
   Object.assign(press,{failed:false,unsavedReason:undefined});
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
  /**
   * Read the presses on this item that the server has not saved. Leave out the presses that a box shows.
   * `words` and `actions` come from the composer. The box shows the words of a message, so a message gives no action:
   * the button stays active for a newer draft.
   */
  unsaved(item,shown=[]){
   const failed=presses.filter(press=>press.failed && !shown.includes(press) && resolve(press.item)===item);
   if(!failed.length) return;
   const composed=failed.filter(({composer})=>composer);
   const press=failed.find(press=>press.words.trim()) ?? failed.find(press=>press.kind==='answer') ?? failed[0];
   return {ids:failed.map(({id})=>id),actions:new Set(composed.filter(({message})=>!message).map(({value})=>value)),
    words:composed.map(({words})=>words).filter(Boolean).join('\n\n'),
    kind:press.words.trim() ? 'words' : press.kind,
    unsavedReason:press.unsavedReason,fault:press.fault,stored:failed.every(({stored})=>stored)};
  },
  unsavedItems:()=>new Set(presses.filter(press=>press.failed && press.item).map(press=>resolve(press.item))),
  /** Say if the last try to save this send failed. */
  isFailed:id=>[...saves.values()].some(({press,ended})=>press?.id===id && press.failed && ended===undefined),
  /** Say if this send or a different press on this item is not saved. A send with its final reply gives undefined. */
  showsUnsaved(id,item){
   const press=[...saves.values()].find(save=>save.press?.id===id && save.ended===undefined)?.press;
   return press && (press.failed || item!==undefined && Boolean(this.unsaved(item)));
  },
  /** An answer to the full item waits for each request. An answer that is not saved shows only in its own place. */
  find:(item,answer)=>presses.find(press=>(press.answer===answer || !press.answer && !press.failed) && resolve(press.item)===item),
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
function savedAnswerText({action,kind,unsavedReason,fault,stored,words}){
 if(!unsavedReason) return 'You pressed '+action+'. Your '+(kind==='action' ? 'action' : 'answer')+' is saved and waits. You do not need to do anything.';
 // The save of a press with the reason 'not_confirmed' did not fail. It is on its way.
 // The outbox of an older page gives no cause.
 const cause=unsavedReason==='not_confirmed' ? undefined : fault ?? unsavedReason;
 return notSavedText(words?.trim() ? 'words' : kind,cause,stored);
}
/** Show in one box that its answer waits, or that the server has not saved it. */
function showSavedAnswer(box,press,put=line=>box.append(line)){
 let shown=savedAnswerLines.get(box);
 if(box.hasAttribute('data-saved-answer')!==Boolean(press)) nameSavedAsk(box,Boolean(press));
 box.toggleAttribute('data-saved-answer',Boolean(press));
 if(!press){
  shown?.line.remove();
  shown?.words.remove();
  savedAnswerLines.delete(box);
  return;
 }
 if(!shown){
  shown={line:document.createElement('p'),words:document.createElement('p')};
  shown.line.dataset.savedText='';
  shown.line.setAttribute('role','status');
  shown.words.dataset.savedWords='';
  savedAnswerLines.set(box,shown);
 }
 const {line,words}=shown,text=savedAnswerText(press);
 if(line.textContent!==text) line.textContent=text;
 if(!line.parentNode) put(line);
 // The box hides its form, so it shows the words that are not saved. The composer shows its own words.
 const unsaved=press.failed && !press.composer ? press.words : '';
 if(words.textContent!==unsaved) words.textContent=unsaved;
 if(!unsaved) words.remove();
 else if(!words.parentNode) line.before(words);
}
'''
