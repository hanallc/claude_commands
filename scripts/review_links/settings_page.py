"""Render Settings and store the console's Undo time and theme."""
from __future__ import annotations

import html
import json
import time
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from enum import StrEnum
from pathlib import Path
from math import ceil
from typing import TypedDict, cast

from scripts.lib import atomic_file, conf, file_lock, user_zone
from scripts.review_links import console_theme, console_tune, page_frame, record_table, send_hold, setting_controls
from scripts.whoami import github_unlock

PAGE_PATH = "/console/settings.html"
SETTINGS_FILE = ".review-link-settings.json"
THEME_FILE = ".review-link-theme.json"
STUDIO_CLOSED_FILE = ".review-link-studio-closed.json"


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


@dataclass(frozen=True)
class UndoneReceipt:
    """Keep the restored choice and confirm a repeated Undo."""

    restored: UndoChoice
    undo_id: str


type UndoPreference = UndoChoice | UndoReceipt | UndoneReceipt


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


@dataclass(frozen=True)
class UndoRange:
    """The shortest and the longest Undo time on the Settings slider."""

    shortest: int
    longest: int

    def holds(self, seconds: int) -> bool:
        return self.shortest <= seconds <= self.longest


def undo_range(config: conf.ConfigRead) -> UndoRange:
    """Read the slider range; the shortest time must be below the longest."""
    shortest = config.origin("undo_seconds_slider_min", conf.positive_whole)
    longest = config.origin("undo_seconds_slider_max", conf.positive_whole)
    if (isinstance(shortest, conf.UsableLiveValue) and isinstance(longest, conf.UsableLiveValue)
            and shortest.value < longest.value):
        return UndoRange(shortest.value, longest.value)
    raise conf.Unusable("The undo_seconds_slider_min or undo_seconds_slider_max setting is missing or invalid.")


def _choice(value: object) -> UndoChoice:
    return SavedPick(value) if type(value) is int and 0 < value <= 60 else ConfigDefault()


def _read(root: Path) -> UndoPreference:
    try:
        value = cast(object, json.loads((root / SETTINGS_FILE).read_text(encoding="utf-8")))
    except (OSError, ValueError, RecursionError):
        return ConfigDefault()
    if not isinstance(value, dict):
        return ConfigDefault()
    fields = cast(dict[str, object], value)
    current = _choice(fields.get("seconds"))
    undo_id, expires_ns = fields.get("undo_id"), fields.get("expires_ns")
    if isinstance(undo_id, str) and send_hold.valid_hold_id(undo_id):
        if fields.get("undone") is True:
            return UndoneReceipt(current, undo_id)
        if isinstance(current, SavedPick) and type(expires_ns) is int and expires_ns > 0:
            return UndoReceipt(current, _choice(fields.get("previous")), undo_id, expires_ns)
    return current


def _current(preference: UndoPreference) -> UndoChoice:
    if isinstance(preference, UndoReceipt):
        return preference.current
    if isinstance(preference, UndoneReceipt):
        return preference.restored
    return preference


def _effective_seconds(choice: UndoChoice, config: conf.ConfigRead) -> int:
    return choice.seconds if isinstance(choice, SavedPick) else config.whole("undo_seconds")


def _allowed_choice(choice: UndoChoice, bounds: UndoRange) -> UndoChoice:
    if isinstance(choice, SavedPick) and bounds.holds(choice.seconds):
        return choice
    return ConfigDefault()


def undo_seconds(root: Path, config: conf.ConfigRead) -> int:
    """Read the saved time, or use the default from the config."""
    choice = _current(_read(root))
    if isinstance(choice, SavedPick):
        try:
            choice = _allowed_choice(choice, undo_range(config))
        except conf.Unusable:
            choice = ConfigDefault()
    return _effective_seconds(choice, config)


def _write(root: Path, preference: UndoReceipt | UndoneReceipt) -> None:
    current = _current(preference)
    fields: dict[str, object] = {
        "seconds": current.seconds if isinstance(current, SavedPick) else None,
        "undo_id": preference.undo_id,
    }
    if isinstance(preference, UndoReceipt):
        previous = preference.previous
        fields.update(previous=previous.seconds if isinstance(previous, SavedPick) else None,
                      expires_ns=preference.expires_ns)
    else:
        fields["undone"] = True
    try:
        atomic_file.write_text_atomic(root / SETTINGS_FILE, json.dumps(fields) + "\n", new_file_mode=0o600)
    except atomic_file.AtomicDurabilityUnconfirmed as error:
        if _read(root) != preference:
            raise
        raise SettingsSyncUnconfirmed(str(error)) from error


def _sync_folder(root: Path) -> None:
    try:
        atomic_file.sync_folder(root)
    except OSError as error:
        raise SettingsSyncUnconfirmed(str(error)) from error


def _saved_time(receipt: UndoReceipt, bounds: UndoRange, config: conf.ConfigRead) -> SavedUndoTime:
    remaining = (receipt.expires_ns - time.time_ns()) / 1_000_000_000 - send_hold.RELEASE_GRACE_SECONDS
    previous = _effective_seconds(_allowed_choice(receipt.previous, bounds), config)
    return {"seconds": receipt.current.seconds, "hold": receipt.undo_id, "previous": previous,
            "remaining_seconds": max(0.0, remaining)}


def save(root: Path, config: conf.ConfigRead, value: str) -> SavedUndoTime:
    """Save one choice and keep the earlier choice for Undo."""
    bounds = undo_range(config)
    seconds = int(value) if value.isascii() and value.isdecimal() else 0
    if str(seconds) != value or not bounds.holds(seconds):
        raise ValueError(f"Choose an Undo time from {bounds.shortest} to {bounds.longest} seconds.")
    with file_lock.exclusive(root / (SETTINGS_FILE + ".lock")):
        saved = _read(root)
        if isinstance(saved, UndoReceipt) and saved.current.seconds == seconds:
            receipt = saved
        else:
            previous = _allowed_choice(_current(saved), bounds)
            current = _effective_seconds(previous, config)
            if seconds == current:
                visible: SavedUndoTime = {"seconds": seconds, "hold": "", "previous": current, "remaining_seconds": 0.0}
                if isinstance(saved, UndoneReceipt):
                    try:
                        _sync_folder(root)
                    except SettingsSyncUnconfirmed as error:
                        raise SaveSyncUnconfirmed(visible) from error
                return visible
            expires_ns = time.time_ns() + int((seconds + send_hold.RELEASE_GRACE_SECONDS) * 1_000_000_000)
            receipt = UndoReceipt(SavedPick(seconds), previous, send_hold.new_hold_id(), expires_ns)
        try:
            if receipt is saved:
                _sync_folder(root)
            else:
                _write(root, receipt)
        except SettingsSyncUnconfirmed as error:
            raise SaveSyncUnconfirmed(_saved_time(receipt, bounds, config)) from error
        return _saved_time(receipt, bounds, config)

def undo(root: Path, undo_id: str) -> send_hold.UndoResult:
    """Restore the previous choice if this change is still current."""
    saved = _read(root)
    if not isinstance(saved, (UndoReceipt, UndoneReceipt)) or saved.undo_id != undo_id:
        return send_hold.UndoResult.MISSING
    with file_lock.exclusive(root / (SETTINGS_FILE + ".lock")):
        saved = _read(root)
        if not isinstance(saved, (UndoReceipt, UndoneReceipt)) or saved.undo_id != undo_id:
            return send_hold.UndoResult.MISSING
        if isinstance(saved, UndoneReceipt):
            _sync_folder(root)
            return send_hold.UndoResult.UNDONE
        if time.time_ns() >= saved.expires_ns:
            return send_hold.UndoResult.ALREADY_SENT
        _write(root, UndoneReceipt(saved.previous, undo_id))
    return send_hold.UndoResult.UNDONE


class Theme(StrEnum):
    """A console theme that the user selected on Settings."""

    DARK = "dark"
    LIGHT = "light"
    CONTRAST = "contrast"


THEME_LABELS = {Theme.DARK: "Dark", Theme.LIGHT: "Light", Theme.CONTRAST: "High contrast"}


@dataclass(frozen=True)
class SystemTheme:
    """No theme is saved: each page follows the light or dark mode of the system."""


type ThemeChoice = Theme | SystemTheme


def theme(root: Path) -> ThemeChoice:
    """Read the saved theme."""
    try:
        value = cast(object, json.loads((root / THEME_FILE).read_text(encoding="utf-8")))
    except (OSError, ValueError, RecursionError):
        return SystemTheme()
    name = cast(dict[str, object], value).get("theme") if isinstance(value, dict) else None
    return Theme(name) if isinstance(name, str) and name in Theme else SystemTheme()


def save_theme(root: Path, value: str) -> Theme:
    """Save the theme that every console page uses."""
    if value not in Theme:
        raise ValueError("Choose a theme shown on the Settings page.")
    choice = Theme(value)
    try:
        atomic_file.write_text_atomic(root / THEME_FILE, json.dumps({"theme": choice.value}) + "\n", new_file_mode=0o600)
    except atomic_file.AtomicDurabilityUnconfirmed:
        # The new theme is in use; a lost folder sync costs only the choice after a power loss.
        if theme(root) != choice:
            raise
    return choice


def with_theme(content: bytes, choice: ThemeChoice) -> bytes:
    """Mark an HTML document with the saved theme, so its theme rules apply."""
    if isinstance(choice, SystemTheme):
        return content
    return content.replace(b"<html", f'<html data-theme="{choice.value}"'.encode(), 1)


class StudioClosed(StrEnum):
    """Item 1009: the Settings switch that shows closed items in the Studio."""

    ON = "on"
    OFF = "off"


def studio_shows_closed(root: Path) -> bool:
    """Read the switch. It is off until the user turns it on."""
    try:
        value = cast(object, json.loads((root / STUDIO_CLOSED_FILE).read_text(encoding="utf-8")))
    except (OSError, ValueError, RecursionError):
        return False
    return isinstance(value, dict) and cast(dict[str, object], value).get("show_closed") is True


def save_studio_closed(root: Path, value: str) -> bool:
    """Save the switch and give the saved state."""
    if value not in StudioClosed:
        raise ValueError("Turn the switch on or off.")
    shown = StudioClosed(value) is StudioClosed.ON
    try:
        atomic_file.write_text_atomic(root / STUDIO_CLOSED_FILE, json.dumps({"show_closed": shown}) + "\n",
                                      new_file_mode=0o600)
    except atomic_file.AtomicDurabilityUnconfirmed:
        # The Studio uses the new state; a lost folder sync costs only the state after a power loss.
        if studio_shows_closed(root) != shown:
            raise
    return shown


def _studio_closed_form(shown: bool, token: str) -> str:
    # The button submits the next state, so the form also works without its script.
    following = StudioClosed.OFF if shown else StudioClosed.ON
    switch = (f'<button type="submit" name="studio-closed" value="{following.value}" class="mac-switch" role="switch" '
              + f'aria-checked="{str(shown).lower()}" aria-label="Show closed items in The Studio" '
              + 'aria-describedby="studio-closed-help"><i></i></button>')
    control = record_table.labelled_chip_row(
        "Show closed items in The Studio", switch, filter_key="studio-closed",
        label_html='<strong>Show closed items in The Studio</strong><span id="studio-closed-help">'
        + 'When off, the Studio hides closed items. A link to a closed item in an open item still opens it.</span>')
    return (f'<form method="post" action="{PAGE_PATH}" class="settings-row" id="studio-closed">'
            + f'<input type="hidden" name="token" value="{html.escape(token, quote=True)}">'
            + control + page_frame.action_failure("studio-closed-error") + '</form>')


def _theme_form(choice: ThemeChoice, token: str) -> str:
    buttons = "".join(f'<button type="submit" name="theme" value="{option.value}" '
                      + f'aria-pressed="{str(option == choice).lower()}">{THEME_LABELS[option]}</button>'
                      for option in Theme)
    control = record_table.labelled_chip_row(
        "Theme", buttons, filter_key="theme",
        label_html='<strong>Theme</strong><span id="theme-help">Colors for every console page.</span>')
    control = control.replace('role="group"', 'role="group" aria-describedby="theme-help"', 1)
    return (f'<form method="post" action="{PAGE_PATH}" class="settings-row" id="theme">'
            + f'<input type="hidden" name="token" value="{html.escape(token, quote=True)}">'
            + control + page_frame.action_failure("theme-error") + '</form>')


def _unlock_state(state: github_unlock.Warm | github_unlock.Locked | github_unlock.Unknown, machine: str,
                  now: datetime) -> str:
    if isinstance(state, github_unlock.Warm):
        at = state.ends_at.astimezone(user_zone.user_zone())
        days = ceil((state.ends_at - now) / timedelta(days=1))
        return (f'unlocked until <time datetime="{state.ends_at.isoformat()}">{at:%a %m-%d %H:%M %Z}</time> '
                + f'({days} {"day" if days == 1 else "days"} left)')
    if isinstance(state, github_unlock.Locked):
        return f'locked: run <code>github-warmup</code> in a terminal on {html.escape(machine)}'
    return "unknown"


def unlock_card() -> str:
    """Render the GitHub unlock time with the shared Slider and Go button."""
    setting = console_tune.SETTINGS[(console_tune.SETTINGS_PAGE, github_unlock.UNLOCK_DAYS_KEY)]
    try:
        live = Decimal(conf.read(setting.document).whole(github_unlock.UNLOCK_DAYS_KEY))
    except (OSError, ValueError) as error:
        return ('<section class="settings-group settings-row" id="github-unlock">'
                + '<strong class="setting-title">GitHub unlock</strong>'
                + f'<p class="action-failure" role="alert">{html.escape(str(error))}</p></section>')
    now = datetime.now(timezone.utc)
    machines = "".join(f'<li><b>{html.escape(reading.machine)}</b>'
                       + f'<span>{_unlock_state(reading.state, reading.machine, now)}</span></li>'
                       for reading in github_unlock.read_all(now))
    return ('<section class="settings-group" id="github-unlock"><div class="settings-row settings-columns">'
            + '<div><strong class="setting-title">GitHub unlock</strong>'
            + '<p id="github-unlock-help" class="setting-help">How long one github-warmup keeps GitHub unlocked on each machine.</p></div>'
            + '<div class="unlock-control">'
            + setting_controls.slider("github-unlock-days", "Days", minimum=setting.minimum, maximum=setting.maximum,
                                      step=setting.step, value=live, live=live, decimals=0).replace(
                                          'aria-describedby="github-unlock-days-now"',
                                          'aria-describedby="github-unlock-help github-unlock-days-now"', 1)
            + setting_controls.go_button("github-unlock-go", "Go", page=console_tune.SETTINGS_PAGE,
                                         key=github_unlock.UNLOCK_DAYS_KEY)
            + '</div></div>' + (f'<ul class="unlock-machines">{machines}</ul>' if machines else '')
            + '<div class="unlock-notes">'
            + '<p class="unlock-note">Each machine uses the new time at its next relock check, '
            + 'a few minutes later. A Go does not need github-warmup. '
            + 'A machine that is locked stays locked until you run github-warmup on it.</p>'
            + '<p class="unlock-note">One day before a machine locks, the Accounts page shows a warning on its '
            + 'GitHub unlock row. When a machine locks, your phone gets a message that names the machine '
            + 'and tells you to run github-warmup in a terminal there.</p></div></section>')


def render(root: Path, config: conf.ConfigRead, token: str) -> bytes:
    """Render the Settings page in the shared frame."""
    try:
        bounds = undo_range(config)
    except conf.Unusable as error:
        return _document(f'<p class="action-failure" role="alert">{html.escape(str(error))}</p>')
    selected = _effective_seconds(_allowed_choice(_current(_read(root)), bounds), config)
    control = setting_controls.slider(
        "undo-seconds", "Undo time", minimum=Decimal(bounds.shortest), maximum=Decimal(bounds.longest),
        step=Decimal(1), value=Decimal(min(max(selected, bounds.shortest), bounds.longest)),
        live=Decimal(selected), decimals=0, unit="s")
    control = (control.replace('aria-describedby="undo-seconds-now"',
                               'aria-describedby="undo-time-help undo-seconds-now"', 1)
               .replace('<label for="undo-seconds-value">',
                        '<div class="setting-description"><label for="undo-seconds-value" class="setting-title">', 1)
               .replace('</label>', '</label><p id="undo-time-help" class="setting-help">'
                        + 'How long the Undo message stays after you save or send.</p></div>', 1))
    form = (f'<form method="post" action="{PAGE_PATH}" class="settings-row" id="undo-time">'
            + f'<input type="hidden" name="token" value="{html.escape(token, quote=True)}">'
            + control + page_frame.action_failure("settings-error") + '</form>')
    return _document('<div class="settings-group">' + _theme_form(theme(root), token) + form
                     + _studio_closed_form(studio_shows_closed(root), token) + '</div>' + unlock_card(),
                     page_frame.HELD_SEND_SCRIPT + page_frame.ACTION_STATUS_SCRIPT + THEME_SCRIPT
                     + setting_controls.SCRIPT + SCRIPT + STUDIO_CLOSED_SCRIPT + UNLOCK_SCRIPT)


def _document(content: str, script: str = "") -> bytes:
    return ('''<!doctype html><html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1"><title>Settings</title><style>'''
            + console_theme.CSS + page_frame.STYLE + '</style>' + record_table.STYLE + '<style>'
            + setting_controls.STYLE + STYLE
            + '</style></head><body><main><h1 class="page-title">Settings</h1>'
            + content + '</main><script>' + script
            + page_frame.CONSOLE_READY_SCRIPT + '</script></body></html>').encode("utf-8")


STYLE = '''
:root{scrollbar-gutter:auto}
main{max-width:920px}
.page-title{font-size:24px;margin-bottom:16px}
.settings-group{background:var(--card);border:1px solid var(--line);border-radius:12px;margin-bottom:14px}
.settings-row{padding:13px 16px}
.settings-row+.settings-row{border-top:1px solid var(--line)}
.settings-row .action-failure{margin:8px 0 0;font-size:13px}
.settings-row .record-filter-row{grid-template-columns:minmax(0,1fr) auto;align-items:center;gap:8px 20px;margin:0}
.setting-title,.settings-row .record-filter-row strong{display:block;color:var(--ink);font-size:15px;font-weight:600}
.setting-help,.settings-row .record-filter-row>span{color:var(--ink-2);font-size:13px;line-height:1.4}
.setting-help{margin:3px 0 0}
.settings-row .record-filter-row strong{margin-bottom:3px}
[data-filter-row=theme]>div{padding:3px;border:1px solid var(--line);border-radius:8px;background:var(--bg);gap:2px}
[data-filter-row=theme] button{justify-content:center;min-height:26px;padding:0 10px;border:0;border-radius:5px;background:none}
[data-filter-row=theme] button[aria-pressed=true]{background:var(--filter-selected-bg)}
.settings-columns,#undo-time .setting-slider{display:grid;grid-template-columns:minmax(0,1fr) minmax(0,340px);
align-items:center;gap:0 20px}
.setting-description{grid-row:span 2}
.settings-group .setting-slider>output{margin:0;font-size:14px;line-height:20px;font-weight:600;text-align:right}
.settings-group .setting-slider-marks{height:15px;font-size:11px;font-weight:500}
.settings-group .setting-slider-now{top:1px}
#github-unlock-days{display:grid;grid-template-columns:1fr auto}
#github-unlock-days>label{font-size:13px}
#github-unlock-days .setting-slider-scale{grid-column:1/-1}
.unlock-control{display:grid;grid-template-columns:minmax(0,1fr) auto;column-gap:12px;align-items:center}
.unlock-control .setting-go{display:contents}
.unlock-control .setting-go button{padding:4px 12px;font-size:13px}
.unlock-control :is(.setting-confirm,.setting-error){grid-column:1/-1;font-size:13px}
.unlock-control .setting-error:empty{display:none}
.unlock-machines{list-style:none;margin:0;padding:0 16px}
.unlock-machines li{display:grid;grid-template-columns:84px minmax(0,1fr);gap:12px;padding:7px 0;
border-top:1px solid var(--line);font-size:13px}
.unlock-machines b{font-weight:600}
.unlock-machines span,.unlock-note{color:var(--ink-2)}
.unlock-notes{padding:10px 16px 12px;border-top:1px solid var(--line)}
.unlock-note{margin:0;font-size:12px;line-height:1.45}
.unlock-note+.unlock-note{margin-top:4px}
@media(max-width:680px){.settings-columns,#undo-time .setting-slider{grid-template-columns:minmax(0,1fr);row-gap:4px}}
@media(max-width:470px){[data-filter-row=theme].record-filter-row{grid-template-columns:minmax(0,1fr)}
[data-filter-row=theme]>div{width:fit-content}}
[data-filter-row=studio-closed] button.mac-switch{all:unset;position:relative;display:inline-block;flex:none;
width:38px;height:22px;border-radius:11px;background:rgba(120,120,128,.36);cursor:pointer;transition:background-color .15s}
[data-filter-row=studio-closed] button.mac-switch i{position:absolute;top:2px;left:2px;width:18px;height:18px;
border-radius:50%;background:#fff;box-shadow:0 1px 1px rgba(0,0,0,.18),0 1.5px 4px rgba(0,0,0,.32);transition:left .15s}
[data-filter-row=studio-closed] button.mac-switch[aria-checked=true]{background:#0a84ff}
[data-filter-row=studio-closed] button.mac-switch[aria-checked=true] i{left:18px}
[data-filter-row=studio-closed] button.mac-switch:focus-visible{outline:2px solid var(--accent);outline-offset:2px}
@media(prefers-reduced-motion:reduce){[data-filter-row=studio-closed] button.mac-switch,
[data-filter-row=studio-closed] button.mac-switch i{transition:none}}
'''

STUDIO_CLOSED_SCRIPT = r'''
(() => {
 const form=document.getElementById('studio-closed'), error=document.getElementById('studio-closed-error');
 const button=form.querySelector('button.mac-switch');
 const select=shown=>{button.setAttribute('aria-checked',String(shown));button.value=shown ? 'off' : 'on';};
 form.addEventListener('submit',async event=>{
  event.preventDefault();
  if(form.dataset.saving) return;
  const before=button.getAttribute('aria-checked')==='true';
  const body=new URLSearchParams(new FormData(form,button));
  // The switch moves at once; a refused save moves it back.
  select(!before);
  form.dataset.saving='true';
  showActionFailure(error);
  try{
   const response=await fetch(form.action,{method:'POST',body});
   const result=await response.json();
   if(!response.ok){select(before);showActionFailure(error,result.reason || 'The switch could not be saved.');return;}
   select(result.show_closed===true);
  }catch(failure){
   select(before);
   showActionFailure(error,'The switch could not be saved. '+(failure.message || ''));
  }finally{delete form.dataset.saving;}
 });
})();
'''

THEME_SCRIPT = r'''
(() => {
 const form=document.getElementById('theme'), error=document.getElementById('theme-error');
 const choices=[...form.querySelectorAll('button')];
 const select=theme=>choices.forEach(button=>button.setAttribute('aria-pressed',String(button.value===theme)));
 if(!choices.some(button=>button.getAttribute('aria-pressed')==='true'))
  select(matchMedia('(prefers-color-scheme: dark)').matches ? 'dark' : 'light');
 // Every open console document takes the new theme: the shell, each page frame and this page.
 const documents=()=>{
  const found=[];
  const add=view=>{
   try{if(view.document.documentElement && !found.includes(view.document)) found.push(view.document);}catch{return;}
   for(const frame of view.document.querySelectorAll('iframe')) if(frame.contentWindow) add(frame.contentWindow);
  };
  add(window.top);
  return found;
 };
 form.addEventListener('submit',async event=>{
  event.preventDefault();
  if(!event.submitter || form.dataset.saving) return;
  const body=new URLSearchParams(new FormData(form,event.submitter));
  form.dataset.saving='true';
  showActionFailure(error);
  try{
   const response=await fetch(form.action,{method:'POST',body});
   const result=await response.json();
   if(!response.ok){showActionFailure(error,result.reason || 'The theme could not be saved.');return;}
   select(result.theme);
   for(const page of documents()) page.documentElement.dataset.theme=result.theme;
  }catch(failure){
   showActionFailure(error,'The theme could not be saved. '+(failure.message || ''));
  }finally{delete form.dataset.saving;}
 });
})();
'''

SCRIPT = r'''
(() => {
 const form=document.getElementById('undo-time'), error=document.getElementById('settings-error');
 const slider=pageSettingControls.connectSlider(document.getElementById('undo-seconds'));
 // The Now mark shows the saved time; the slider moves to it unless the user moved it again during the save.
 let toast, again=false;
 const select=(seconds,move=true)=>{
  slider.setLive(seconds);
  if(move) slider.setValue(seconds);
 };
 form.addEventListener('submit',event=>event.preventDefault());
 slider.input.addEventListener('change',save);
 async function save(){
  if(form.dataset.saving){again=true;return;}
  again=false;
  const body=new URLSearchParams({seconds:String(slider.value),token:form.elements.token.value});
  form.dataset.saving='true';
  showActionFailure(error);
  try{
   const started=performance.now();
   const response=await fetch(form.action,{method:'POST',body});
   const result=await response.json();
   if(Number.isInteger(result.seconds)) select(result.seconds,!again);
   const reason=response.ok ? '' : result.reason || 'The Undo time could not be saved.';
   if(result.hold){
    toast?.close();
    toast=undefined;
    const transit=Math.max(0,(performance.now()-started)/1000-result.processing_seconds);
    const remaining=result.remaining_seconds-transit;
    if(reason && remaining<=0){showActionFailure(error,reason);return;}
    showActionFailure(error);
    const current=toast=heldFetch.showSaved({hold:remaining>0 ? result.hold : '',
     seconds:remaining>0 ? remaining : 3,reason});
    current.done.then(undone=>{
     if(toast!==current) return;
     if(undone) select(result.previous);
     else if(reason && error.hidden) showActionFailure(error,reason);
    }).catch(failure=>{
     if(toast!==current) return;
     if(failure.undone) select(result.previous);
     showActionFailure(error,failure.message);
    });
   }else if(reason){
    showActionFailure(error,reason);
    if(!again) slider.setValue(slider.live);
   }
  }catch(failure){
   showActionFailure(error,'The Undo time could not be saved. '+(failure.message || ''));
   if(!again) slider.setValue(slider.live);
  }finally{
   delete form.dataset.saving;
   if(again && slider.value!==slider.live) save();
   else if(again) again=false;
  }
 }
})();
'''

UNLOCK_SCRIPT = r'''
(() => {
 const root=document.getElementById('github-unlock-days'), go=document.getElementById('github-unlock-go');
 if(!root || !go) return;
 const slider=pageSettingControls.connectSlider(root);
 pageSettingControls.connectGo(go,slider,null,()=>({
  summary:'Change from '+slider.format(slider.live)+' to '+slider.format(slider.value)+' days.'
 }));
})();
'''
