"""The saved Mac idle reading and the one line shown by build views."""
from __future__ import annotations

import json
import math
import os
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime
from enum import Enum, auto
from pathlib import Path
from typing import TYPE_CHECKING, Literal, NotRequired, TypedDict, cast

from scripts.buildlog import store
from scripts.lib import conf
from scripts.lib.display_text import display_field
from scripts.production import hold_words

if TYPE_CHECKING:
    from zoneinfo import ZoneInfo


@dataclass(frozen=True)
class MacIdleConfig:
    """Validated timing policy shared by the idle watch and its views."""

    alert_seconds: float
    stale_seconds: float
    repeat_minutes: float
    send_timeout_s: float


# Keep the public error name for callers that report idle configuration failures.
MacIdleConfigError = conf.Unusable


def idle_config(config: conf.ConfigRead) -> MacIdleConfig:
    """Read the idle policy from one validated configuration file."""
    return MacIdleConfig(config.number("alert_seconds"), config.number("stale_seconds"), config.number("repeat_minutes"),
                         config.number("send_timeout_s"))


def read_idle_config() -> MacIdleConfig:
    return idle_config(conf.read("mac_test"))


def nonnegative_time(value: object) -> bool:
    """JSON numbers used as times must also fit a finite float."""
    try:
        return type(value) in (int, float) and math.isfinite(cast(float, value)) and cast(float, value) >= 0
    except OverflowError:
        return False


def state_dir() -> Path:
    return Path(os.environ.get("MAC_IDLE_STATE_DIR", str(store.root().parent / "mac-idle"))).expanduser()


class SavedMirrorBusy(TypedDict):
    repository: str
    until: float


class SavedAlert(TypedDict):
    version: int
    written: float
    state: Literal["busy", "idle", "unreachable", "unreadable"]
    since: float
    changed: float
    waiting: int
    cause: Literal["blocked", "claim_idle", "free", "disk", "mirror_busy", ""]
    holder: str
    detail: str
    until: float
    messaged: bool
    admission_error: NotRequired[str]
    kept_claims: NotRequired[int]
    mirror_busy: NotRequired[SavedMirrorBusy]
    since_first_failure: NotRequired[Literal[True]]
    words: NotRequired[hold_words.HoldWordsRecord]
    # All steps that wait for the Mac. The field "waiting" counts only the steps past alert_seconds.
    all_waiting: NotRequired[int]
    # The last pass with the Mac off, with an install hold that has its own alert, or with a lost connection and no
    # step that waits. Idle messages count from it.
    silent_at: NotRequired[float]
    # The first good reading after the Mac failed to answer or its state was unreadable.
    # Only a failure before the first idle message restarts the wait.
    idle_recovered_at: NotRequired[float]
    # The idle outage that continues while the Mac does not answer or runs a GitHub job.
    continuing_outage: NotRequired[SavedAlert]


def idle_count_start(saved: SavedAlert) -> float:
    """Count idle minutes from the later of the idle start and recovery."""
    return max(saved["since"], saved.get("idle_recovered_at", 0.0))


def message_wait_start(saved: SavedAlert) -> float:
    """The time from which the outage message counts its wait."""
    return max(idle_count_start(saved), saved.get("silent_at", 0.0)) if saved["state"] == "idle" else saved["since"]


@dataclass(frozen=True)
class NoSavedAlert:
    """The watch has not written a reading."""


@dataclass(frozen=True)
class UnreadableAlert:
    """The reason explains why the idle alert cannot be read."""
    reason: str


def read_alert(path: Path) -> SavedAlert | NoSavedAlert | UnreadableAlert:
    try:
        raw = cast(object, json.loads(path.read_text()))
    except FileNotFoundError:
        return NoSavedAlert()
    except (OSError, ValueError, UnicodeError) as error:
        return UnreadableAlert(str(error))
    return _saved_alert(raw)


def _saved_alert(raw: object) -> SavedAlert | UnreadableAlert:
    if not isinstance(raw, dict):
        return UnreadableAlert("saved reading is not an object")
    row = cast(dict[str, object], raw)
    if type(row.get("version")) is not int or row["version"] != 1:
        return UnreadableAlert("invalid version")
    for field in ("written", "since", "changed", "until"):
        if not nonnegative_time(row.get(field)):
            return UnreadableAlert(f"invalid {field}")
    if row.get("state") not in ("busy", "idle", "unreachable", "unreadable"):
        return UnreadableAlert("invalid state")
    if row.get("cause") not in ("blocked", "claim_idle", "free", "disk", "mirror_busy", ""):
        return UnreadableAlert("invalid cause")
    waiting = row.get("waiting")
    if type(waiting) is not int or waiting < 0:
        return UnreadableAlert("invalid waiting")
    for field in ("all_waiting", "kept_claims"):
        count = row.get(field, 0)
        if type(count) is not int or count < 0:
            return UnreadableAlert(f"invalid {field}")
    for field in ("holder", "detail"):
        if not isinstance(row.get(field), str):
            return UnreadableAlert(f"invalid {field}")
    if "admission_error" in row and not isinstance(row["admission_error"], str):
        return UnreadableAlert("invalid admission_error")
    if "mirror_busy" in row:
        raw_backoff = row["mirror_busy"]
        if not isinstance(raw_backoff, dict):
            return UnreadableAlert("invalid mirror_busy")
        backoff = cast(dict[str, object], raw_backoff)
        if not isinstance(backoff.get("repository"), str) or not nonnegative_time(backoff.get("until")):
            return UnreadableAlert("invalid mirror_busy")
    for field in ("silent_at", "idle_recovered_at"):
        if field in row and not nonnegative_time(row[field]):
            return UnreadableAlert(f"invalid {field}")
    if "continuing_outage" in row and isinstance(outage := _saved_alert(row["continuing_outage"]), UnreadableAlert):
        return UnreadableAlert(f"invalid continuing_outage: {outage.reason}")
    if type(row.get("messaged")) is not bool:
        return UnreadableAlert("invalid messaged")
    try:
        _ = hold_words.read_words(row)
    except ValueError as error:
        return UnreadableAlert(str(error))
    if row.get("since_first_failure") is not True:
        _ = row.pop("since_first_failure", None)
    return cast(SavedAlert, cast(object, row))


def clock_text(at: float, zone: ZoneInfo, *, include_zone: bool = False) -> str:
    try:
        return datetime.fromtimestamp(at, zone).strftime("%H:%M %Z" if include_zone else "%H:%M")
    except (OSError, OverflowError, ValueError):
        return "unknown time"


def mirror_busy_text(repository: str, until: float, zone: ZoneInfo) -> str:
    return f"busy for {display_field(repository)} until {clock_text(until, zone)}"


class BlockText(Enum):
    """The Builds page shows a Mac block in its own card, so its alert keeps only the diagnostics."""

    SHOWN = auto()
    OMITTED = auto()


def kept_claims_text(count: int) -> str:
    """Name retained claims without reporting running work."""
    noun = "claim" if count == 1 else "claims"
    return f"{count} {noun} kept for cleanup"


def waiting_steps_text(count: int) -> str:
    """Use the count to select the noun and verb."""
    return f"{count} step waits" if count == 1 else f"{count} steps wait"


def alert_line(path: Path, now: float, zone: ZoneInfo, *, block: BlockText = BlockText.SHOWN,
               live_agrees: Callable[[SavedAlert], bool] | None = None,
               mirror_busy_agrees: Callable[[SavedMirrorBusy], bool] | None = None) -> str | None:
    """Format the saved reading and its mirror backoff."""
    saved = read_alert(path)
    if isinstance(saved, NoSavedAlert):
        return None
    if isinstance(saved, UnreadableAlert):
        return f"MAC IDLE WATCH: Mac state unreadable: {display_field(saved.reason)}."
    line = _state_line(saved, now, zone, block, live_agrees)
    mirror_busy: SavedMirrorBusy | None = saved.get("mirror_busy")
    if mirror_busy is None and saved["cause"] == "mirror_busy":
        mirror_busy = {"repository": saved["detail"], "until": saved["until"]}
    if (mirror_busy is None or mirror_busy["until"] <= now
            or (mirror_busy_agrees is not None and not mirror_busy_agrees(mirror_busy))):
        return line
    busy = mirror_busy_text(mirror_busy["repository"], mirror_busy["until"], zone)
    return f"{line.removesuffix('.')} · {busy}." if line else f"MAC IDLE WATCH: {busy}."


def _state_line(saved: SavedAlert, now: float, zone: ZoneInfo, block: BlockText,
                live_agrees: Callable[[SavedAlert], bool] | None) -> str | None:
    try:
        settings = read_idle_config()
    except MacIdleConfigError as error:
        return f"MAC IDLE WATCH: config unreadable: {display_field(str(error))}."
    if now - saved["written"] > settings.stale_seconds:
        return f"MAC IDLE WATCH: no reading since {clock_text(saved['written'], zone)}; check buildlog-sample.timer."
    if saved["state"] == "unreadable":
        return f"MAC IDLE WATCH: Mac state unreadable: {display_field(saved['detail'])}."
    admission_error = saved.get("admission_error", "")
    query_reason = f"admission query failed: {display_field(admission_error)}" if admission_error else ""
    quiet = f"MAC IDLE WATCH: {query_reason}." if query_reason else None
    if saved["state"] == "busy" or saved["waiting"] == 0:
        return quiet
    waiting = saved["waiting"]
    if saved["state"] == "unreachable":
        if live_agrees is not None and not live_agrees(saved):
            return quiet
        if saved["until"] > now:
            return f"MAC UNREACHABLE until {clock_text(saved['until'], zone)}: {waiting_steps_text(waiting)} for the Mac."
        return f"MAC UNREACHABLE: the last probe failed: {waiting_steps_text(waiting)} for the Mac."
    elapsed = now - idle_count_start(saved)
    if elapsed < settings.alert_seconds or (saved["cause"] == "blocked" and block is BlockText.OMITTED):
        return quiet
    if live_agrees is not None and not live_agrees(saved):
        return quiet
    holder, detail = display_field(saved["holder"]), display_field(saved["detail"])
    suffix = f"; {query_reason}" if query_reason else ""
    if saved["cause"] == "blocked":
        words = hold_words.saved_words(hold_words.read_words(saved), prefix=" | ")
        return (f"MAC BLOCKED by {holder} since {clock_text(saved['since'], zone)} ({detail}): {waiting_steps_text(waiting)} "
                + f"for the Mac, idle {int(elapsed // 60)} min; /build:mac unblock clears it{suffix}.{words}")
    if saved["cause"] == "claim_idle":
        cause = f"Claim of {holder} ({detail}) runs no build or test on the Mac"
    elif saved["cause"] == "disk":
        cause = "Mac disk exclusion keeps these steps on natedev"
    else:
        kept_claims = saved.get("kept_claims", 0)
        cause = (f"No block; {kept_claims_text(kept_claims)}. Kept claims hold no work; "
                 if kept_claims else "No block and no claim; ")
        cause += "the waiting steps do not take the Mac"
    return f"MAC IDLE {int(elapsed // 60)} min: {waiting_steps_text(waiting)} for the Mac. {cause}{suffix}."
