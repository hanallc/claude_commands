"""Render Settings and store its choices and Undo receipts."""
from __future__ import annotations

import html
import json
import logging
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from enum import StrEnum
from pathlib import Path
from math import ceil
from typing import TypedDict, cast

from scripts.lib import atomic_file, conf, file_lock, user_zone, zone
from scripts.review_links import console_theme, console_tune, page_frame, record_table, send_hold, setting_controls, settings_zone
from scripts.whoami import github_unlock

PAGE_PATH = "/console/settings.html"
SETTINGS_FILE = ".review-link-settings.json"
ZONE_FILE = ".review-link-zone-undo.json"
THEME_FILE = ".review-link-theme.json"
STUDIO_CLOSED_FILE = ".review-link-studio-closed.json"


LOGGER = logging.getLogger(__name__)


@dataclass(frozen=True)
class UndoReceipt[Value]:
    """Keep the current choice and its previous choice until the Undo deadline."""

    current: Value
    previous: Value | None
    undo_id: str
    expires_ns: int
    reason: str = ""

    @staticmethod
    def start[Pick](current: Pick, previous: Pick | None, seconds: int, reason: str = "") -> UndoReceipt[Pick]:
        expires_ns = time.time_ns() + int((seconds + send_hold.RELEASE_GRACE_SECONDS) * 1_000_000_000)
        return UndoReceipt(current, previous, send_hold.new_hold_id(), expires_ns, reason)

    def remaining_seconds(self) -> float:
        return max(0.0, (self.expires_ns - time.time_ns()) / 1_000_000_000 - send_hold.RELEASE_GRACE_SECONDS)


@dataclass(frozen=True)
class UndoneReceipt[Value]:
    """Keep the restored choice and confirm a repeated Undo."""

    restored: Value | None
    undo_id: str


type UndoPreference[Value: int | str] = Value | None | UndoReceipt[Value] | UndoneReceipt[Value]


def _current[Value: int | str](preference: UndoPreference[Value]) -> Value | None:
    if isinstance(preference, UndoReceipt):
        return preference.current
    if isinstance(preference, UndoneReceipt):
        return preference.restored
    return preference


class SettingsSyncUnconfirmed(OSError):
    """The Settings change is visible, and the folder sync failed."""


def sync_folder(root: Path) -> None:
    try:
        atomic_file.sync_folder(root)
    except OSError as error:
        raise SettingsSyncUnconfirmed(str(error)) from error


@dataclass(frozen=True)
class UndoStore[Value: int | str]:
    filename: str
    key: str
    decode: Callable[[object], Value | None]

    def read(self, root: Path) -> UndoPreference[Value]:
        try:
            value = cast(object, json.loads((root / self.filename).read_text(encoding="utf-8")))
        except (OSError, ValueError, RecursionError):
            return None
        if not isinstance(value, dict):
            return None
        fields = cast(dict[str, object], value)
        current = self.decode(fields.get(self.key))
        undo_id, expires_ns = fields.get("undo_id"), fields.get("expires_ns")
        if isinstance(undo_id, str) and send_hold.valid_hold_id(undo_id):
            if fields.get("undone") is True:
                return UndoneReceipt(current, undo_id)
            if current is not None and type(expires_ns) is int and expires_ns > 0:
                reason = fields.get("reason")
                return UndoReceipt(current, self.decode(fields.get("previous")), undo_id, expires_ns,
                                   reason if isinstance(reason, str) else "")
        return current

    def write(self, root: Path, preference: UndoReceipt[Value] | UndoneReceipt[Value]) -> None:
        fields: dict[str, object] = {self.key: _current(preference), "undo_id": preference.undo_id}
        if isinstance(preference, UndoReceipt):
            fields.update(previous=preference.previous, expires_ns=preference.expires_ns)
            if preference.reason:
                fields["reason"] = preference.reason
        else:
            fields["undone"] = True
        try:
            atomic_file.write_text_atomic(root / self.filename, json.dumps(fields) + "\n", new_file_mode=0o600)
        except atomic_file.AtomicDurabilityUnconfirmed as error:
            if self.read(root) != preference:
                raise
            raise SettingsSyncUnconfirmed(str(error)) from error

    def lock_path(self, root: Path) -> Path:
        return root / (self.filename + ".lock")

    def undo(self, root: Path, undo_id: str, *,
             restore: Callable[[UndoReceipt[Value]], None] | None = None) -> send_hold.UndoResult:
        """Restore the previous choice if the receipt is still current."""
        saved = self.read(root)
        if not isinstance(saved, (UndoReceipt, UndoneReceipt)) or saved.undo_id != undo_id:
            return send_hold.UndoResult.MISSING
        with file_lock.exclusive(self.lock_path(root)):
            saved = self.read(root)
            if not isinstance(saved, (UndoReceipt, UndoneReceipt)) or saved.undo_id != undo_id:
                return send_hold.UndoResult.MISSING
            if isinstance(saved, UndoneReceipt):
                sync_folder(root)
                return send_hold.UndoResult.UNDONE
            if time.time_ns() >= saved.expires_ns:
                return send_hold.UndoResult.ALREADY_SENT
            if restore is not None:
                restore(saved)
            self.write(root, UndoneReceipt(saved.previous, undo_id))
        return send_hold.UndoResult.UNDONE


def _seconds(value: object) -> int | None:
    return value if type(value) is int and 0 < value <= 60 else None


def _zone_name(value: object) -> str | None:
    return value if isinstance(value, str) and value else None


UNDO_TIME = UndoStore(SETTINGS_FILE, "seconds", _seconds)
ZONE_UNDO = UndoStore(ZONE_FILE, "zone", _zone_name)


class SavedUndoTime(TypedDict):
    seconds: int
    hold: str
    previous: int
    remaining_seconds: float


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
    """Read the range from the config."""
    shortest = config.origin("undo_seconds_slider_min", conf.positive_whole)
    longest = config.origin("undo_seconds_slider_max", conf.positive_whole)
    if (isinstance(shortest, conf.UsableLiveValue) and isinstance(longest, conf.UsableLiveValue)
            and shortest.value < longest.value):
        return UndoRange(shortest.value, longest.value)
    raise conf.Unusable("The undo_seconds_slider_min or undo_seconds_slider_max setting is missing or invalid.")


def _effective_seconds(choice: int | None, config: conf.ConfigRead) -> int:
    return choice if choice is not None else config.whole("undo_seconds")


def _allowed_choice(choice: int | None, bounds: UndoRange) -> int | None:
    return choice if choice is not None and bounds.holds(choice) else None


def undo_seconds(root: Path, config: conf.ConfigRead) -> int:
    """Read the saved time, or use the default from the config."""
    choice = _current(UNDO_TIME.read(root))
    if choice is not None:
        try:
            choice = _allowed_choice(choice, undo_range(config))
        except conf.Unusable:
            choice = None
    return _effective_seconds(choice, config)


def saved_time(receipt: UndoReceipt[int], bounds: UndoRange, config: conf.ConfigRead) -> SavedUndoTime:
    previous = _effective_seconds(_allowed_choice(receipt.previous, bounds), config)
    return {"seconds": receipt.current, "hold": receipt.undo_id, "previous": previous,
            "remaining_seconds": receipt.remaining_seconds()}


def save(root: Path, config: conf.ConfigRead, value: str) -> SavedUndoTime:
    """Save one choice and keep the earlier choice for Undo."""
    bounds = undo_range(config)
    seconds = int(value) if value.isascii() and value.isdecimal() else 0
    if str(seconds) != value or not bounds.holds(seconds):
        raise ValueError(f"Choose an Undo time from {bounds.shortest} to {bounds.longest} seconds.")
    with file_lock.exclusive(UNDO_TIME.lock_path(root)):
        saved = UNDO_TIME.read(root)
        if isinstance(saved, UndoReceipt) and saved.current == seconds:
            receipt = saved
        else:
            previous = _allowed_choice(_current(saved), bounds)
            current = _effective_seconds(previous, config)
            if seconds == current:
                visible: SavedUndoTime = {"seconds": seconds, "hold": "", "previous": current, "remaining_seconds": 0.0}
                if saved is not None:
                    try:
                        sync_folder(root)
                    except SettingsSyncUnconfirmed as error:
                        raise SaveSyncUnconfirmed(visible) from error
                return visible
            receipt = UndoReceipt.start(seconds, previous, seconds)
        try:
            if receipt is saved:
                sync_folder(root)
            else:
                UNDO_TIME.write(root, receipt)
        except SettingsSyncUnconfirmed as error:
            raise SaveSyncUnconfirmed(saved_time(receipt, bounds, config)) from error
        return saved_time(receipt, bounds, config)


def undo(root: Path, undo_id: str) -> send_hold.UndoResult:
    """Restore the previous Undo time."""
    return UNDO_TIME.undo(root, undo_id)


def copy_choices(root: Path, saved: Mapping[str, object]) -> None:
    """Keep the theme and the Undo time that natedev saved, for the pages that stay on the Mac."""
    if isinstance(name := saved.get("theme"), str):
        _ = save_theme(root, name)
    if (seconds := _seconds(saved.get("seconds"))) is not None:
        # natedev has the Undo receipt, so the copy has only the time.
        atomic_file.write_text_atomic(root / SETTINGS_FILE, json.dumps({UNDO_TIME.key: seconds}) + "\n", new_file_mode=0o600)


class SavedZone(TypedDict):
    zone: str
    previous: str
    hold: str
    remaining_seconds: float
    reason: str


def save_zone(root: Path, name: str, seconds: int, *, report: Callable[[str], None] = LOGGER.info,
              defer: zone.DeferDelivery | None = None) -> SavedZone:
    """Apply the time zone and save the receipt for Undo."""
    if name not in settings_zone.cities():
        raise ValueError("Choose a city from the time zone menu.")
    with file_lock.exclusive(ZONE_UNDO.lock_path(root)):
        previous = user_zone.configured_zone_name()
        receipt = earlier = ZONE_UNDO.read(root)
        if previous != name and seconds:
            receipt = UndoReceipt.start(name, previous, seconds)
            ZONE_UNDO.write(root, receipt)
        try:
            change = zone.change_zone(name, report=report, expected=previous, defer=defer)
        except (zone.Refusal, OSError):
            # A stop after the zone write keeps the receipt, so a repeat can still give its Undo.
            if receipt is not earlier and user_zone.configured_zone_name() != name:
                if isinstance(earlier, (UndoReceipt, UndoneReceipt)):
                    ZONE_UNDO.write(root, earlier)
                else:
                    (root / ZONE_FILE).unlink(missing_ok=True)
            raise
        if change.delivered is None:
            reason = "Saved. The Mac gets it when it is on."
        elif change.delivered:
            reason = ""
        else:
            reason = "Saved. Some sessions did not receive the time zone update."
        if change.previous != change.current:
            if not seconds:
                (root / ZONE_FILE).unlink(missing_ok=True)
                receipt = None
            elif isinstance(receipt, UndoReceipt) and receipt.reason != reason:
                receipt = UndoReceipt(receipt.current, receipt.previous, receipt.undo_id, receipt.expires_ns, reason)
                ZONE_UNDO.write(root, receipt)
        if isinstance(receipt, UndoReceipt) and receipt.current == change.current and receipt.previous is not None:
            remaining = receipt.remaining_seconds()
            if remaining > 0:
                return {"zone": change.current, "previous": receipt.previous, "hold": receipt.undo_id,
                        "remaining_seconds": remaining, "reason": receipt.reason}
        return {"zone": change.current, "previous": change.previous, "hold": "",
                "remaining_seconds": 0.0, "reason": reason}


def undo_zone(root: Path, undo_id: str, *, report: Callable[[str], None] = LOGGER.info,
              defer: zone.DeferDelivery | None = None) -> send_hold.UndoResult:
    """Restore the previous time zone if the active zone still matches."""
    def restore(receipt: UndoReceipt[str]) -> None:
        if receipt.previous is None:
            raise zone.ZoneChanged("The previous time zone is missing.")
        _ = zone.change_zone(receipt.previous, report=report, expected=receipt.current, defer=defer)

    try:
        return ZONE_UNDO.undo(root, undo_id, restore=restore)
    except zone.ZoneChanged:
        return send_hold.UndoResult.ALREADY_SENT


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
    switch = setting_controls.switch(
        "Show closed items in The Studio", on=shown,
        binding=setting_controls.SwitchSubmit("studio-closed", following.value, "studio-closed-help"))
    control = record_table.labelled_chip_row(
        "Show closed items in The Studio", switch, filter_key="studio-closed",
        label_html='<strong>Show closed items in The Studio</strong><span id="studio-closed-help">'
        + 'A link to a closed item in an open item still opens it.</span>')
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


def _settings_slider(identity: str, label: str, *, minimum: Decimal, maximum: Decimal,
                     step: Decimal, value: Decimal, live: Decimal, unit: str = "") -> str:
    slider = setting_controls.slider(identity, label, minimum=minimum, maximum=maximum,
                                     step=step, value=value, live=live, decimals=0, unit=unit)
    if value == live:
        slider = (slider.replace(f'id="{identity}-now">', f'id="{identity}-now" hidden>', 1)
                  .replace('class="setting-slider-tick" aria-hidden="true">',
                           'class="setting-slider-tick" aria-hidden="true" hidden>', 1))
    return slider


def unlock_card() -> str:
    """Render the GitHub unlock time with the shared Slider and Go button."""
    setting = console_tune.SETTINGS[(console_tune.SETTINGS_PAGE, github_unlock.UNLOCK_DAYS_KEY)]
    try:
        config = conf.read(setting.document)
        live = Decimal(config.whole(github_unlock.UNLOCK_DAYS_KEY))
        notice_days = config.whole("github_unlock_notice_days")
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
            + '<p id="github-unlock-help" class="setting-help">Days GitHub stays unlocked after github-warmup.</p></div>'
            + '<div class="unlock-control">'
            + _settings_slider("github-unlock-days", "Days", minimum=setting.minimum, maximum=setting.maximum,
                               step=setting.step, value=live, live=live).replace(
                                   'aria-describedby="github-unlock-days-now"',
                                   'aria-describedby="github-unlock-help github-unlock-days-now"', 1)
            + setting_controls.go_button("github-unlock-go", "Go", page=console_tune.SETTINGS_PAGE,
                                         key=github_unlock.UNLOCK_DAYS_KEY)
            + f'</div></div><ul class="unlock-machines">{machines}</ul>'
            + '<div class="unlock-notes">'
            + '<p class="unlock-note">Go applies within minutes without github-warmup, '
            + 'and locked machines need it to unlock. '
            + f'The Accounts page warns {notice_days} {"day" if notice_days == 1 else "days"} before a lock, '
            + 'and your phone gets a message when the machine locks.</p></div></section>')


def render(root: Path, config: conf.ConfigRead, token: str) -> bytes:
    """Render the Settings page in the shared frame."""
    try:
        bounds = undo_range(config)
    except conf.Unusable as error:
        return _document(f'<p class="action-failure" role="alert">{html.escape(str(error))}</p>')
    selected = _effective_seconds(_allowed_choice(_current(UNDO_TIME.read(root)), bounds), config)
    control = _settings_slider(
        "undo-seconds", "Undo time", minimum=Decimal(bounds.shortest), maximum=Decimal(bounds.longest),
        step=Decimal(1), value=Decimal(min(max(selected, bounds.shortest), bounds.longest)),
        live=Decimal(selected), unit="s")
    control = (control.replace('aria-describedby="undo-seconds-now"',
                               'aria-describedby="undo-time-help undo-seconds-now"', 1)
               .replace('<label for="undo-seconds-value">',
                        '<div class="setting-description"><label for="undo-seconds-value" class="setting-title">', 1)
               .replace('</label>', '</label><p id="undo-time-help" class="setting-help">'
                        + 'How long the Undo message stays after you save or send.</p></div>', 1))
    form = (f'<form method="post" action="{PAGE_PATH}" class="settings-row" id="undo-time">'
            + f'<input type="hidden" name="token" value="{html.escape(token, quote=True)}">'
            + control + page_frame.action_failure("settings-error") + '</form>')
    return _document('<div class="settings-group">' + _theme_form(theme(root), token)
                     + settings_zone.form(PAGE_PATH, token) + form
                     + _studio_closed_form(studio_shows_closed(root), token) + '</div>' + unlock_card(),
                     page_frame.HELD_SEND_SCRIPT + page_frame.ACTION_STATUS_SCRIPT + page_frame.PAGE_SAVE_SCRIPT + THEME_SCRIPT
                     + settings_zone.SCRIPT
                     + setting_controls.SCRIPT.replace(setting_controls.REQUEST_SCRIPT, SETTING_REQUEST)
                     + SCRIPT + STUDIO_CLOSED_SCRIPT + UNLOCK_SCRIPT)


def _document(content: str, script: str = "") -> bytes:
    return page_frame.complete_detail(('''<!doctype html><html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1"><title>Settings</title><style>'''
            + console_theme.CSS + page_frame.STYLE + '</style>' + record_table.STYLE + '<style>'
            + setting_controls.STYLE + STYLE + settings_zone.STYLE
            + '</style></head><body><main><h1 class="page-title">Settings</h1>'
            + content + '</main><script>' + script
            + page_frame.CONSOLE_READY_SCRIPT + '</script></body></html>').encode("utf-8"))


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
[data-filter-row=theme] button[aria-pressed=true]{background:color-mix(in srgb,var(--filter-selected-bg) 75%,var(--accent))}
#studio-closed button.setting-switch[aria-checked=false]{box-shadow:inset 0 0 0 2px var(--ink-3)}
.settings-columns,#undo-time .setting-slider{display:grid;grid-template-columns:minmax(0,1fr) minmax(0,340px);
align-items:center;gap:0 20px}
.setting-description{grid-row:span 2}
.settings-group .setting-slider>output{margin:0;font-size:14px;line-height:20px;font-weight:600;text-align:right}
.settings-group .setting-slider-track{background:linear-gradient(90deg,var(--accent) var(--setting-fill),
color-mix(in srgb,var(--ink-2) 65%,var(--card)) var(--setting-fill))}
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
.unlock-machines:empty{display:none}
.unlock-machines li{display:grid;grid-template-columns:84px minmax(0,1fr);gap:12px;padding:7px 0;
border-top:1px solid var(--line);font-size:13px}
.unlock-machines b{font-weight:600}
.unlock-machines span,.unlock-note{color:var(--ink-2)}
.unlock-notes{padding:10px 16px 12px;border-top:1px solid var(--line)}
.unlock-note{margin:0;font-size:12px;line-height:1.45}
@media(max-width:680px){.settings-columns,#undo-time .setting-slider{grid-template-columns:minmax(0,1fr);row-gap:4px}}
@media(max-width:470px){:is([data-filter-row=theme],[data-filter-row=time-zone]).record-filter-row{
grid-template-columns:minmax(0,1fr)}
:is([data-filter-row=theme],[data-filter-row=time-zone])>div{width:fit-content}}
'''

# Use the token in the form so an offline press needs no preliminary request.
SETTING_REQUEST = r"""
async function requestSettingSave(fields){
 const token=document.querySelector('#studio-closed input[name=token]').value;
 const response=await heldFetch.setting('/console/tune',{method:'POST',
  slot:'setting/'+fields.page+'/'+fields.key,replace:true,itemName:fields.key,buttonName:'Go',body:new URLSearchParams({...fields,token})});
 return {response,result:await response.json()};
}
"""

STUDIO_CLOSED_SCRIPT = r'''
(() => {
 const form=document.getElementById('studio-closed'), error=document.getElementById('studio-closed-error');
 const button=form.querySelector('button[name=studio-closed]');
 const select=shown=>{button.setAttribute('aria-checked',String(shown));button.value=shown ? 'off' : 'on';};
 const choose=pageLatestSave({
  saved:button.getAttribute('aria-checked')==='true',show:select,
  send:async shown=>{
   const body=new URLSearchParams(new FormData(form));
   body.set('studio-closed',shown ? 'on' : 'off');
   const response=await heldFetch.setting(form.action,{method:'POST',body,slot:'setting/studio-closed',
    replace:true,itemName:'Show closed items in The Studio',buttonName:shown ? 'On' : 'Off'});
   const result=await pageSaveReply(response);
   noteSaveSuccess('Settings');
   if(result.replaced) return result;
   return result.show_closed ?? shown;
  },
  failed:failure=>showSaveFailure(error,'Settings',failure),
 });
 form.addEventListener('submit',event=>{
  event.preventDefault();
  showActionFailure(error);
  choose(button.getAttribute('aria-checked')!=='true');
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
 // The theme changes at the press; a failed save shows the saved theme again.
 const choose=pageLatestSave({
  saved:choices.find(button=>button.getAttribute('aria-pressed')==='true').value,
  show:theme=>{select(theme);for(const page of documents()) page.documentElement.dataset.theme=theme;},
  send:async theme=>{
   const body=new URLSearchParams(new FormData(form));
   body.set('theme',theme);
   const result=await pageSaveReply(await heldFetch.setting(form.action,{method:'POST',body,
    slot:'setting/theme',replace:true,itemName:'Theme',buttonName:theme}));
   noteSaveSuccess('Settings');
   if(result.replaced) return result;
   return result.theme ?? theme;
  },
  failed:failure=>showSaveFailure(error,'Settings',failure),
 });
 form.addEventListener('submit',event=>{
  event.preventDefault();
  if(!event.submitter) return;
  showActionFailure(error);
  choose(event.submitter.value);
 });
})();
'''

SCRIPT = r'''
function connectSettingsSlider(root){
 const slider=pageSettingControls.connectSlider(root);
 const tick=root.querySelector('.setting-slider-tick');
 const caption=root.querySelector('.setting-slider-now');
 const {setValue,setLive}=slider;
 const drawMarks=()=>{tick.hidden=caption.hidden=slider.value===slider.live;};
 slider.input.addEventListener('input',drawMarks);
 slider.setValue=value=>{setValue(value);drawMarks();};
 slider.setLive=(value,note)=>{setLive(value,note);drawMarks();};
 drawMarks();
 return slider;
}
(() => {
 const form=document.getElementById('undo-time'), error=document.getElementById('settings-error');
 const slider=connectSettingsSlider(document.getElementById('undo-seconds'));
 // The Now mark shows the saved time; the slider moves to it unless the user moved it again during the save.
 let toast, choice=0;
 const select=(seconds,move=true)=>{
  slider.setLive(seconds);
  if(move) slider.setValue(seconds);
 };
 form.addEventListener('submit',event=>event.preventDefault());
 slider.input.addEventListener('change',save);
 async function save(){
  const id=++choice;
  const body=new URLSearchParams({seconds:String(slider.value),token:form.elements.token.value});
  form.dataset.saving='true';
  showActionFailure(error);
  try{
   const response=await heldFetch.setting(form.action,{method:'POST',body,
    slot:'setting/undo-time',replace:true,itemName:'Undo time',buttonName:'Undo time'});
   const result=await response.json();
   if(result.replaced) return;
   if(Number.isInteger(result.seconds)) select(result.seconds,id===choice);
   else if(result.applied) select(Number(body.get('seconds')),id===choice);
   if(id!==choice) return;
   const reason=response.ok ? '' : result.reason || 'The Undo time could not be saved.';
   if(result.hold){
    toast?.close();
    toast=undefined;
    const remaining=result.remaining_seconds;
    if(reason && remaining<=0){showActionFailure(error,reason);return;}
    showActionFailure(error);
    const current=toast=heldFetch.showSaved({hold:remaining>0 ? result.hold : '',
     seconds:remaining>0 ? remaining : 3,reason,onUndo(){
      if(toast!==current || form.dataset.saving) return;
      select(result.previous);
      return ()=>{if(toast===current) select(result.seconds,!form.dataset.saving);};
     }});
    current.done.then(undone=>{
     if(toast!==current) return;
     if(undone) select(result.previous,!form.dataset.saving);
     else if(reason && error.hidden) showActionFailure(error,reason);
    }).catch(failure=>{
     if(toast!==current) return;
     if(failure.undone) select(result.previous,!form.dataset.saving);
     showActionFailure(error,failure.message);
    });
   }else if(reason){
    showSaveFailure(error,'Settings',response.status>=500 ? new Error(reason) : new PageSaveRefusal(reason));
    slider.setValue(slider.live);
   }
   if(response.ok) noteSaveSuccess('Settings');
  }catch(failure){
   if(id!==choice) return;
   showSaveFailure(error,'Settings',failure);
   slider.setValue(slider.live);
  }finally{
   if(id===choice) delete form.dataset.saving;
  }
 }
})();
'''

UNLOCK_SCRIPT = page_frame.DETAIL_END_SCRIPT + r'''
(() => {
 const root=document.getElementById('github-unlock-days'), go=document.getElementById('github-unlock-go');
 if(!root || !go) return;
 const card=document.getElementById('github-unlock');
 const slider=connectSettingsSlider(root);
 let newestRead=0;
 go.addEventListener('setting-saved',async()=>{
  const read=++newestRead;
  try{
   const response=await fetch(location.href,{cache:'no-store'});
   if(!response.ok) throw new Error('Settings could not be read.');
   const page=new DOMParser().parseFromString(await readCompleteDetail(response,'Settings could not be read.'),'text/html');
   const machines=page.querySelector('#github-unlock .unlock-machines');
   if(!machines) throw new Error('GitHub unlock could not be read.');
   if(read===newestRead) card.querySelector('.unlock-machines').replaceWith(machines);
  }catch(_){
   if(read===newestRead) location.reload();
  }
 });
 pageSettingControls.connectGo(go,slider,null,()=>({
  summary:'Change from '+slider.format(slider.live)+' to '+slider.format(slider.value)+' days.'
 }));
})();
'''
