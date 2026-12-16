"""Send Review and Studio save faults to the current duty holder."""

from __future__ import annotations

import json
import logging
import re
import subprocess
from datetime import UTC, datetime
from enum import StrEnum
from pathlib import Path
from typing import TypedDict, cast
from uuid import uuid4

from scripts.alerts import registry, switch
from scripts.lib import atomic_file, conf, file_lock
from scripts.lib.user_zone import shown_time
from scripts.production import duty_alert, record_store, staff, unrouted_alert

ALERT = registry.SAVE_FAILED
SAVE_TITLE = "Review save failed"
LOAD_TITLE = "Review could not load a file"


class SavePage(StrEnum):
    REVIEW = "Review"
    STUDIO = "Studio"


class Fault(TypedDict):
    generation: str
    sent: float | None
    more: int
    sources: list[str]


class Attempt(TypedDict):
    generation: str
    time: float


class SavedFaults(TypedDict):
    faults: dict[str, Fault]
    attempts: dict[str, Attempt]


class SaveNotice(TypedDict):
    save_fault: str
    alert_pending: bool


def _state_path() -> Path:
    return record_store.state_root() / ".review-save-faults" / "state.json"


def _read(path: Path) -> SavedFaults:
    try:
        return cast(SavedFaults, json.loads(path.read_text(encoding="utf-8")))
    except FileNotFoundError:
        return {"faults": {}, "attempts": {}}


def _write(path: Path, state: SavedFaults) -> None:
    atomic_file.write_text_atomic(path, json.dumps(state) + "\n")


def _time(at: float) -> str:
    return shown_time(datetime.fromtimestamp(at, UTC), labeled=True)


def _finding(raw: object) -> str:
    match raw:
        case {"File": str(file), "StartLine": int(line), "RuleID": str(rule)} if (
                file.isprintable() and re.fullmatch(r"[\w.-]+", rule) and line > 0):
            return f"{file}:{line}: {rule}"
        case _:
            return ""


def _safe_reason(reason: str) -> str:
    """Keep only the location and rule from a secret scan finding."""
    index = min((at for mark in ("{", "[") if (at := reason.find(mark)) >= 0), default=len(reason))
    secret_scan = bool(re.search(r"gitleaks|secret[ -]scan|potential secret", reason, re.IGNORECASE))
    if index < len(reason) and (secret_scan or not reason[:index].strip()):
        try:
            report = cast(object, json.JSONDecoder().raw_decode(reason[index:])[0])
        except ValueError:
            return "The save returned an unreadable report."
        rows = cast(list[object], report) if isinstance(report, list) else [report]
        return "\n".join(filter(None, map(_finding, rows))) or "The save returned an unreadable report."
    if secret_scan:
        locations = (line for line in reason.splitlines()
                     if re.fullmatch(r"[^\s].*:[1-9][0-9]*: [\w.-]+", line))
        return "\n".join(locations) or "The secret scan gave no finding location."
    return " ".join(reason.splitlines())


def _send(message: str) -> bool:
    if not switch.allowed(ALERT):
        return False
    try:
        recipient = duty_alert.recipient(staff.Duty.SAVE_FAULTS)
        if recipient.missing_duty is not None:
            return False
        unrouted_alert.send_message(recipient.address, Path(__file__).stem, message)
    except duty_alert.FallbackUnavailable:
        return False
    except (OSError, ValueError, RuntimeError, subprocess.SubprocessError):
        logging.getLogger(__name__).warning("Could not send the save fault alert.")
        return False
    return True


def _record(key: str, title: str, location: str, reason: str, attempt: str = "", source: str = "",
            *, now: datetime) -> tuple[float, bool] | None:
    path = _state_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    at = now.timestamp()
    with file_lock.exclusive(path.with_suffix(".lock")):
        state = _read(path)
        faults, attempts = state["faults"], state["attempts"]
        prior = attempts.get(attempt)
        fault = faults.get(key)
        if prior is not None and (fault is None or prior["generation"] != fault["generation"]):
            return None
        if fault is None:
            fault = faults[key] = {"generation": uuid4().hex, "sent": None, "more": 0, "sources": []}
        if prior is None:
            if fault["sent"] is not None:
                fault["more"] += 1
            if attempt:
                retained_since = at - conf.read_or_repository("review_links").number("snapshot_retention_seconds")
                state["attempts"] = {identity: entry for identity, entry in attempts.items()
                                     if entry["time"] >= retained_since}
                state["attempts"][attempt] = {"generation": fault["generation"], "time": at}
        new_source = bool(source and source not in fault["sources"])
        if new_source:
            fault["sources"].append(source)
        if prior is None or new_source:
            _write(path, state)
        sent = fault["sent"]
        if sent is None:
            detail = (f'First look for an open List item for this failure (title "{title}"). '
                      "If one is open, add this failure to it. If none is open, make one List item to fix the bug, and assign it.")
        elif prior is None and at - sent >= conf.read("accounts").whole("fault_bug.repeat_minutes") * 60:
            detail = f"The page is still failing, {fault['more']} more since {_time(sent)}. Do not make a second List item."
        else:
            return (prior["time"] if prior is not None else at), True
        message = f"{title}\n{location}\nTime: {_time(at)}\n{_safe_reason(reason)}\n\n{detail}"
        accepted = _send(message)
        if accepted:
            fault["sent"], fault["more"] = at, 0
            _write(path, state)
        return (prior["time"] if prior is not None else at), accepted or sent is not None


def _clear(key: str, detail: str, source: str = "", *, now: datetime) -> None:
    path = _state_path()
    if not path.is_file():
        return
    with file_lock.exclusive(path.with_suffix(".lock")):
        state = _read(path)
        fault = state["faults"].get(key)
        if fault is None or (source and source not in fault["sources"]):
            return
        if fault["sent"] is not None and switch.allowed(ALERT) and not _send(f"{detail} since {_time(now.timestamp())}."):
            return
        if source and len(fault["sources"]) > 1:
            fault["sources"].remove(source)
        else:
            del state["faults"][key]
        _write(path, state)


def save_failed(page: SavePage, card: str, reason: str, attempt: str, *,
                now: datetime | None = None) -> SaveNotice | None:
    notice = _record(page.value, SAVE_TITLE, f"Page: {page}. Card: {card}.", reason, attempt,
                     now=now or datetime.now(UTC))
    if notice is None:
        return None
    at, sent = notice
    try:
        holder = staff.duty_holder(staff.snapshot(), staff.Duty.SAVE_FAULTS)
    except (OSError, ValueError, staff.StaffRefused):
        return {"save_fault": f"Save failed at {_time(at)}. The save-faults duty holder is unavailable.",
                "alert_pending": False}
    head = f"Save failed at {_time(at)}"
    if isinstance(holder, staff.NoDutyHolder):
        return {"save_fault": f"{head}. No one holds the save-faults duty.", "alert_pending": False}
    if not sent:
        return {"save_fault": f"{head}. The alert to {holder.name} is pending.",
                "alert_pending": switch.allowed(ALERT)}
    return {"save_fault": f"{head}; sent to {holder.name}", "alert_pending": False}


def save_succeeded(page: SavePage, *, now: datetime | None = None) -> None:
    _clear(page.value, f"{page} saves work again", now=now or datetime.now(UTC))


def file_source_failure(label: str, reason: str, *, now: datetime | None = None) -> None:
    _ = _record("load", LOAD_TITLE, f"Source: {label}", reason, source=label, now=now or datetime.now(UTC))


def failed_sources() -> set[str]:
    fault = _read(_state_path())["faults"].get("load")
    return set(fault["sources"]) if fault is not None else set()


def source_loaded(label: str, *, now: datetime | None = None) -> None:
    _clear("load", f"Review loads {label} again", label, now=now or datetime.now(UTC))
