"""Render Settings and store the console's Undo time."""
from __future__ import annotations

import hashlib
import html
import json
import time
from dataclasses import dataclass, replace
from pathlib import Path
from typing import TYPE_CHECKING, TypedDict, cast

from scripts.lib import atomic_file, conf, file_lock
from scripts.review_links import console_theme, page_frame, record_table, send_hold

if TYPE_CHECKING:
    from scripts.review_links import save_attempts

PAGE_PATH = "/console/settings.html"
SETTINGS_FILE = ".review-link-settings.json"
SYNC_RECEIPTS = ".review-link-settings-sync"
SAVE_TARGET = page_frame.PageSaveTarget("settings", "set-undo-time", "undo-time")


def register_saves(store: save_attempts.SaveAttempts, tokens: page_frame.PageSaveTokens, root: Path) -> None:
    def read_save(item: str, key: str) -> page_frame.NativePageSaveState:
        return "saved" if item == SAVE_TARGET.item and _resolve_sync(root, "save", key) else "missing"

    def read_undo(_item: str, key: str) -> page_frame.NativePageSaveState:
        return "undone" if _resolve_sync(root, "undo", key) else "missing"

    page_frame.register_page_save(store, tokens, SAVE_TARGET.page, SAVE_TARGET.action, read_save)
    page_frame.register_page_save(store, tokens, SAVE_TARGET.page, "undo", read_undo)


def _sync_receipt(root: Path, action: str, key: str) -> Path:
    digest = hashlib.sha256(key.encode()).hexdigest()
    return root / SYNC_RECEIPTS / f"{action}-{digest}"


def confirms_sync(root: Path, action: str, key: str) -> bool:
    """Check a legacy receipt for a completed directory sync."""
    if not key or action not in ("save", "undo"):
        return False
    try:
        return _sync_receipt(root, action, key).read_text(encoding="ascii") == "confirmed\n"
    except FileNotFoundError:
        return False


def _resolve_sync(root: Path, action: str, key: str) -> bool:
    if confirms_sync(root, action, key):
        return True
    with file_lock.exclusive(root / (SETTINGS_FILE + ".lock")):
        try:
            has_key = key in _request_keys(_read_fields(root), action)
        except RecursionError as error:
            raise ValueError("Invalid Settings record.") from error
        if not key or not has_key:
            return False
        _sync_folder(root)
        return True


@dataclass(frozen=True)
class ConfigDefault:
    """Use the Undo time from the config."""


@dataclass(frozen=True)
class SavedPick:
    """Use the Undo time the user selected."""

    seconds: int


type UndoChoice = ConfigDefault | SavedPick


@dataclass(frozen=True)
class UndoReceipt:
    """Keep the current choice and its previous choice until the Undo deadline."""

    current: SavedPick
    previous: UndoChoice
    undo_id: str
    expires_ns: int
    save_request_key: str = ""


@dataclass(frozen=True)
class UndoneReceipt:
    """Keep the restored choice and confirm a repeated Undo."""

    restored: UndoChoice
    undo_id: str


type UndoPreference = UndoChoice | UndoReceipt | UndoneReceipt


@dataclass(frozen=True)
class NoMatchingSaveReceipt:
    """The request key does not identify the visible save."""


class SavedUndoTime(TypedDict):
    seconds: int
    hold: str
    previous: int
    remaining_seconds: float


class SettingsSyncUnconfirmed(OSError):
    """The Settings change is visible, and the folder sync failed."""


class SaveSyncUnconfirmed(SettingsSyncUnconfirmed):
    """The response includes the visible choice and its Undo receipt."""

    def __init__(self, visible: SavedUndoTime) -> None:
        super().__init__("The selected time is active. The server could not confirm the save. Select this time again to retry.")
        self.visible: SavedUndoTime = visible


def undo_choices(config: conf.ConfigRead) -> tuple[int, ...]:
    def parse(value: str) -> tuple[int, ...]:
        choices = tuple(conf.positive_whole(word.strip()) for word in value.split(","))
        if len(set(choices)) != len(choices) or any(choice > 60 for choice in choices):
            raise ValueError("Use distinct Undo times from 1 to 60 seconds.")
        return choices

    choices = config.origin("undo_seconds_choices", parse)
    if isinstance(choices, conf.UsableLiveValue):
        return choices.value
    raise conf.Unusable("The undo_seconds_choices setting is missing or invalid.")


def _choice(value: object) -> UndoChoice:
    return SavedPick(value) if type(value) is int and 0 < value <= 60 else ConfigDefault()


def _read_fields(root: Path) -> dict[str, object]:
    try:
        value = cast(object, json.loads((root / SETTINGS_FILE).read_text(encoding="utf-8")))
    except FileNotFoundError:
        return {}
    if not isinstance(value, dict):
        raise ValueError("Invalid Settings record.")
    return cast(dict[str, object], value)


def _request_keys(fields: dict[str, object], action: str) -> set[str]:
    keys = fields.get(f"{action}_requests", [])
    if not isinstance(keys, list) or any(not isinstance(key, str) for key in cast(list[object], keys)):
        raise ValueError("Invalid Settings request keys.")
    return set(cast(list[str], keys))


def _read(root: Path) -> UndoPreference:
    try:
        return _preference(_read_fields(root))
    except (OSError, ValueError, RecursionError):
        return ConfigDefault()


def _preference(fields: dict[str, object]) -> UndoPreference:
    current = _choice(fields.get("seconds"))
    undo_id, expires_ns = fields.get("undo_id"), fields.get("expires_ns")
    save_request_key = fields.get("save_request_key")
    if isinstance(undo_id, str) and send_hold.valid_hold_id(undo_id):
        if fields.get("undone") is True:
            return UndoneReceipt(current, undo_id)
        if isinstance(current, SavedPick) and type(expires_ns) is int and expires_ns > 0:
            return UndoReceipt(current, _choice(fields.get("previous")), undo_id, expires_ns,
                               save_request_key if isinstance(save_request_key, str) else "")
    return current


def _current(preference: UndoPreference) -> UndoChoice:
    if isinstance(preference, UndoReceipt):
        return preference.current
    if isinstance(preference, UndoneReceipt):
        return preference.restored
    return preference


def _effective_seconds(choice: UndoChoice, config: conf.ConfigRead) -> int:
    return choice.seconds if isinstance(choice, SavedPick) else config.whole("undo_seconds")


def _allowed_choice(choice: UndoChoice, choices: tuple[int, ...]) -> UndoChoice:
    if isinstance(choice, SavedPick) and choice.seconds in choices:
        return choice
    return ConfigDefault()


def undo_seconds(root: Path, config: conf.ConfigRead) -> int:
    """Read the saved time, or use the default from the config."""
    choice = _current(_read(root))
    if isinstance(choice, SavedPick):
        try:
            choice = _allowed_choice(choice, undo_choices(config))
        except conf.Unusable:
            choice = ConfigDefault()
    return _effective_seconds(choice, config)


def _write(root: Path, preference: UndoPreference, stored: dict[str, object], *,
           action: str, key: str) -> None:
    current = _current(preference)
    fields: dict[str, object] = {
        "seconds": current.seconds if isinstance(current, SavedPick) else None,
    }
    if isinstance(preference, UndoReceipt):
        previous = preference.previous
        fields.update(previous=previous.seconds if isinstance(previous, SavedPick) else None,
                      expires_ns=preference.expires_ns, undo_id=preference.undo_id)
        if preference.save_request_key:
            fields["save_request_key"] = preference.save_request_key
        active: set[str] = set()
        if stored.get("undo_id") == preference.undo_id:
            active = _request_keys(stored, "active_save")
            previous_key = stored.get("save_request_key")
            if isinstance(previous_key, str) and previous_key:
                active.add(previous_key)
        if preference.save_request_key:
            active.add(preference.save_request_key)
        if active:
            fields["active_save_requests"] = sorted(active)
    elif isinstance(preference, UndoneReceipt):
        fields["undo_id"] = preference.undo_id
        fields["undone"] = True
    for kind in ("save", "undo"):
        keys = _request_keys(stored, kind)
        if kind == action and key:
            keys.add(key)
        if keys:
            fields[f"{kind}_requests"] = sorted(keys)
    try:
        atomic_file.write_text_atomic(root / SETTINGS_FILE, json.dumps(fields) + "\n", new_file_mode=0o600)
    except atomic_file.AtomicDurabilityUnconfirmed as error:
        if _read_fields(root) != fields:
            raise
        raise SettingsSyncUnconfirmed(str(error)) from error


def _sync_folder(root: Path) -> None:
    try:
        atomic_file.sync_folder(root)
    except OSError as error:
        raise SettingsSyncUnconfirmed(str(error)) from error


def _saved_time(receipt: UndoReceipt, choices: tuple[int, ...], config: conf.ConfigRead) -> SavedUndoTime:
    remaining = (receipt.expires_ns - time.time_ns()) / 1_000_000_000 - send_hold.RELEASE_GRACE_SECONDS
    previous = _effective_seconds(_allowed_choice(receipt.previous, choices), config)
    return {"seconds": receipt.current.seconds, "hold": receipt.undo_id, "previous": previous,
            "remaining_seconds": max(0.0, remaining)}


def visible_save_receipt(root: Path, request_key: str) -> UndoReceipt | NoMatchingSaveReceipt:
    """Find the exact visible save. This read cannot confirm a folder sync."""
    preference = _read(root)
    if isinstance(preference, UndoReceipt) and request_key and preference.save_request_key == request_key:
        return preference
    return NoMatchingSaveReceipt()


def recover_undo_time(root: Path, config: conf.ConfigRead, request_key: str) -> SavedUndoTime | NoMatchingSaveReceipt:
    fields = _read_fields(root)
    receipt = _preference(fields)
    if (isinstance(receipt, UndoReceipt) and request_key
            and (request_key == receipt.save_request_key or request_key in _request_keys(fields, "active_save"))):
        saved = _saved_time(receipt, undo_choices(config), config)
        if saved["remaining_seconds"] > 0:
            return saved
    return NoMatchingSaveReceipt()


def visible_undo(root: Path, undo_id: str) -> bool:
    """Check the visible restore for this Undo ID."""
    saved = _read(root)
    return isinstance(saved, UndoneReceipt) and saved.undo_id == undo_id


def save(root: Path, config: conf.ConfigRead, value: str, *, request_key: str = "") -> SavedUndoTime:
    """Save one choice and keep the earlier choice for Undo."""
    choices = undo_choices(config)
    numbers = {str(seconds): seconds for seconds in choices}
    if value not in numbers:
        raise ValueError("Choose an Undo time shown on the Settings page.")
    seconds = numbers[value]
    with file_lock.exclusive(root / (SETTINGS_FILE + ".lock")):
        try:
            stored = _read_fields(root)
            for action in ("save", "active_save", "undo"):
                _ = _request_keys(stored, action)
        except (OSError, ValueError, RecursionError):
            stored = {}
        saved = _preference(stored)
        if isinstance(saved, UndoReceipt) and saved.current.seconds == seconds:
            receipt = (replace(saved, save_request_key=request_key)
                       if request_key and request_key != saved.save_request_key else saved)
        else:
            previous = _allowed_choice(_current(saved), choices)
            current = _effective_seconds(previous, config)
            if seconds == current:
                visible: SavedUndoTime = {"seconds": seconds, "hold": "", "previous": current, "remaining_seconds": 0.0}
                try:
                    if request_key and request_key not in _request_keys(stored, "save"):
                        _write(root, saved, stored, action="save", key=request_key)
                    elif isinstance(saved, UndoneReceipt):
                        _sync_folder(root)
                except SettingsSyncUnconfirmed as error:
                    raise SaveSyncUnconfirmed(visible) from error
                return visible
            expires_ns = time.time_ns() + int((seconds + send_hold.RELEASE_GRACE_SECONDS) * 1_000_000_000)
            receipt = UndoReceipt(SavedPick(seconds), previous, send_hold.new_hold_id(), expires_ns, request_key)
        try:
            if receipt is saved and (not request_key or request_key in _request_keys(stored, "save")):
                _sync_folder(root)
            else:
                _write(root, receipt, stored, action="save", key=request_key)
        except SettingsSyncUnconfirmed as error:
            raise SaveSyncUnconfirmed(_saved_time(receipt, choices, config)) from error
        return _saved_time(receipt, choices, config)

def undo(root: Path, undo_id: str, *, request_key: str = "") -> send_hold.UndoResult:
    """Restore the previous choice if this change is still current."""
    saved = _read(root)
    if not isinstance(saved, (UndoReceipt, UndoneReceipt)) or saved.undo_id != undo_id:
        return send_hold.UndoResult.MISSING
    with file_lock.exclusive(root / (SETTINGS_FILE + ".lock")):
        stored = _read_fields(root)
        saved = _preference(stored)
        if not isinstance(saved, (UndoReceipt, UndoneReceipt)) or saved.undo_id != undo_id:
            return send_hold.UndoResult.MISSING
        if isinstance(saved, UndoneReceipt):
            if request_key and request_key not in _request_keys(stored, "undo"):
                _write(root, saved, stored, action="undo", key=request_key)
            else:
                _sync_folder(root)
            return send_hold.UndoResult.UNDONE
        if time.time_ns() >= saved.expires_ns:
            return send_hold.UndoResult.ALREADY_SENT
        _write(root, UndoneReceipt(saved.previous, undo_id), stored, action="undo", key=request_key)
    return send_hold.UndoResult.UNDONE


def render(root: Path, config: conf.ConfigRead, token: str, *, report_token: str = "") -> bytes:
    """Render the Settings page in the shared frame."""
    try:
        choices = undo_choices(config)
    except conf.Unusable as error:
        return _document(f'<p class="action-failure" role="alert">{html.escape(str(error))}</p>')
    selected = _effective_seconds(_allowed_choice(_current(_read(root)), choices), config)
    buttons = "".join(f'<button type="submit" name="seconds" value="{seconds}" '
                      + f'aria-pressed="{str(seconds == selected).lower()}">{seconds} s</button>'
                      for seconds in choices)
    control = record_table.labelled_chip_row(
        "Undo time", buttons, filter_key="undo-time",
        label_html='<strong>Undo time</strong><span id="undo-time-help">'
        + 'How long the Undo message stays after you save or send.</span>')
    control = control.replace('role="group"', 'role="group" aria-describedby="undo-time-help"', 1)
    form = (f'<form method="post" action="{PAGE_PATH}" class="card" id="undo-time">'
            + f'<input type="hidden" name="token" value="{html.escape(token, quote=True)}">'
            + f'<input type="hidden" data-save-token value="{html.escape(report_token, quote=True)}">'
            + control + page_frame.action_failure("settings-error") + '</form>')
    return _document(form, page_frame.native_page_save_script() + page_frame.HELD_SEND_SCRIPT
                     + page_frame.ACTION_STATUS_SCRIPT + SCRIPT)


def _document(content: str, script: str = "") -> bytes:
    return ('''<!doctype html><html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1"><title>Settings</title><style>'''
            + console_theme.CSS + page_frame.STYLE + '</style>' + record_table.STYLE + '<style>' + STYLE
            + '</style></head><body><main><h1 class="page-title">Settings</h1>'
            + content + '</main><script>' + script
            + page_frame.CONSOLE_READY_SCRIPT + '</script></body></html>').encode("utf-8")


STYLE = '''
:root{scrollbar-gutter:auto}
main{max-width:1124px}
.page-title{margin-bottom:16px}
.card{padding:20px 24px}
.card .record-filter-row{grid-template-columns:minmax(0,1fr) auto;align-items:center;gap:16px;margin:0}
.card .record-filter-row>span{font-size:15px}
.card .record-filter-row strong{display:block;color:var(--ink);font-size:16px;margin-bottom:4px}
.card .record-filter-row>div{padding:4px;border:1px solid var(--line);border-radius:9px;background:var(--bg);gap:3px}
[data-filter-row=undo-time] button{justify-content:center;min-width:56px;border:0;border-radius:5px;background:none}
[data-filter-row=undo-time] button[aria-pressed=true]{background:var(--filter-selected-bg)}
@media(max-width:650px){.card .record-filter-row{grid-template-columns:minmax(0,1fr)}
.card .record-filter-row>div{width:fit-content}}
'''

SCRIPT = r'''
(() => {
 const form=document.getElementById('undo-time'), error=document.getElementById('settings-error');
 const choices=[...form.querySelectorAll('button')];
 const select=seconds=>choices.forEach(button=>button.setAttribute('aria-pressed',String(Number(button.value)===seconds)));
 let toast,edit=0;
 async function freshChoice(updateValue){
  const response=await fetch(form.action,{cache:'no-store'});
  if(!response.ok) return;
  const documentCopy=new DOMParser().parseFromString(await response.text(),'text/html');
  const current=documentCopy.querySelector('#undo-time');
  if(!current) return;
  form.elements.token.value=current.elements.token.value;
  form.querySelector('[data-save-token]').value=current.querySelector('[data-save-token]').value;
  if(updateValue && edit===updateValue){
   const selected=current.querySelector('[aria-pressed=true]');
   if(selected) select(Number(selected.value));
  }
 }
 async function saveTime(seconds){
  if(form.dataset.saving) return;
  const body=new URLSearchParams({token:form.elements.token.value,seconds});
  const token=form.querySelector('[data-save-token]').value, currentEdit=++edit;
  form.dataset.saving='true';
  showActionFailure(error);
  try{
   const started=performance.timeOrigin+performance.now();
   const init={method:'POST',body};
   function apply(result,reason='',replyStarted=started){
    if(!Number.isInteger(result?.seconds)) return false;
    select(result.seconds);
    if(!result.hold){if(reason) showActionFailure(error,reason);return true;}
    toast?.close();
    toast=undefined;
    const transit=Math.max(0,(performance.timeOrigin+performance.now()-replyStarted)/1000-(result.processing_seconds || 0));
    const remaining=result.remaining_seconds-transit;
    if(reason && remaining<=0){showActionFailure(error,reason);return true;}
    const current=toast=heldFetch.showSaved({hold:remaining>0 ? result.hold : '',
     seconds:remaining>0 ? remaining : 3,reason,undoToken:result.undo_token,notice:error,
     onUndo(){if(toast===current) select(result.previous);}});
    current.done.then(undone=>{
     if(toast!==current) return;
     if(undone) select(result.previous);
     else if(reason && error.hidden) showActionFailure(error,reason);
    }).catch(failure=>{
     if(toast!==current) return;
     if(failure.undone) select(result.previous);
     if(!failure.reported) showActionFailure(error,failure.message);
    });
    return true;
   }
   if(token){
    let visible=false, visibleUnconfirmed=false;
    await runNativePageSave({page:'settings',action:'set-undo-time',item:'undo-time',token,url:form.action,init,
     async readReply(response){
      const result=await response.json();
      const reason=response.ok ? '' : result.reason || 'The Undo time could not be saved.';
      visible=apply(result,reason);
      visibleUnconfirmed=visible && !response.ok;
      return nativePageOutcome(response,result,value=>Number.isInteger(value?.seconds));
     },
     async retry(kind){
      if(kind!=='save' || edit!==currentEdit) return;
      await freshChoice(0);
      if(edit===currentEdit) await saveTime(seconds);
     }
    },{notice:error,showOutcome:()=>!visibleUnconfirmed,onOutcome(result,reportStarted){
     if(result.outcome!=='saved' || (visible && !visibleUnconfirmed) || edit!==currentEdit) return;
     visibleUnconfirmed=false;
     if(result.settings) visible=apply(result.settings,'',reportStarted);
     else{
      toast?.close();
      toast=undefined;
      void freshChoice(currentEdit).catch(()=>{});
     }
    }});
   }else{
    const response=await fetch(form.action,init),result=await response.json();
    const reason=response.ok ? '' : result.reason || 'The Undo time could not be saved.';
    if(!apply(result,reason) && reason) showActionFailure(error,reason);
   }
  }catch(failure){
   showActionFailure(error,'The Undo time could not be saved. '+(failure.message || ''));
  }finally{delete form.dataset.saving;}
 }
 form.addEventListener('submit',event=>{
  event.preventDefault();
  if(event.submitter) void saveTime(event.submitter.value);
 });
})();
'''
