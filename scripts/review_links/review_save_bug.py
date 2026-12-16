"""Send Review and Studio save faults to the current duty holder."""

from __future__ import annotations

import json
import logging
import re
import subprocess
from datetime import UTC, datetime
from enum import StrEnum
from functools import lru_cache
from pathlib import Path
from typing import TypedDict, cast
from uuid import uuid4

from scripts.alerts import registry, switch
from scripts.lib import atomic_file, conf, file_lock
from scripts.lib.user_zone import shown_time
from scripts.production import duty_alert, record_store, staff, unrouted_alert

ALERT = registry.SAVE_FAILED
MISSING = "No one holds the save-faults duty."
MISSING_SENT = "No one holds the save-faults duty. The console owner received the alert."
UNAVAILABLE = "The save-faults duty holder is unavailable."
DISABLED = "The alert is off."
UNSENT = "The alert did not reach the duty holder."
PENDING = "The alert is pending."
LOG = logging.getLogger(__name__)
LOAD_TITLE = "Review could not load a file"


class SavePage(StrEnum):
    REVIEW = "Review"
    STUDIO = "Studio"


class Fault(TypedDict):
    generation: str
    sent: float | None
    more: int
    sources: dict[str, float]
    tried: float
    status: str
    closed: bool
    clear_tried: float | None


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


def _timestamp(value: object) -> bool:
    return type(value) in (int, float) and 0 <= cast(float, value) < 253402214400


def _fields(value: object) -> dict[str, object]:
    return cast(dict[str, object], value) if isinstance(value, dict) else {}


def _read(path: Path) -> SavedFaults:
    state: SavedFaults = {"faults": {}, "attempts": {}}
    try:
        raw = cast(object, json.loads(path.read_text(encoding="utf-8")))
    except FileNotFoundError:
        return state
    except (ValueError, RecursionError):
        LOG.warning("Invalid save fault JSON.")
        return state
    document = _fields(raw)
    faults, attempts = document.get("faults"), document.get("attempts")
    if not isinstance(faults, dict) or not isinstance(attempts, dict):
        LOG.warning("Invalid save fault state.")
        return state
    for key, row in cast(dict[str, object], faults).items():
        fields = _fields(row)
        generation, more = fields.get("generation"), fields.get("more")
        sent, sources = fields.get("sent"), fields.get("sources")
        tried = fields.get("tried", sent)
        clear = fields.get("clear_tried")
        status = fields.get("status", UNSENT)
        closed = fields.get("closed", False)
        if not (isinstance(generation, str) and generation and isinstance(more, int) and more >= 0
                and _timestamp(tried) and isinstance(status, str) and isinstance(closed, bool)
                and (sent is None or _timestamp(sent)) and (clear is None or _timestamp(clear))):
            continue
        at = cast(float, tried)
        if isinstance(sources, list):
            sources = {name: at for name in cast(list[object], sources) if isinstance(name, str)}
        if not isinstance(sources, dict) or not all(map(_timestamp, cast(dict[str, object], sources).values())):
            continue
        state["faults"][key] = Fault(generation=generation, more=more, sent=cast(float | None, sent),
            sources=cast(dict[str, float], sources), tried=at, status=status, closed=closed,
            clear_tried=cast(float | None, clear))
    for identity, entry in cast(dict[str, object], attempts).items():
        fields = _fields(entry)
        generation, recorded = fields.get("generation"), fields.get("time")
        if isinstance(generation, str) and _timestamp(recorded):
            state["attempts"][identity] = Attempt(generation=generation, time=cast(float, recorded))
    return state


def _write(path: Path, state: SavedFaults) -> None:
    atomic_file.write_text_atomic(path, json.dumps(state) + "\n")


def _time(at: float) -> str:
    return shown_time(datetime.fromtimestamp(at, UTC), labeled=True)


def _finding(raw: object) -> str:
    match raw:
        case {"File": str(file), "StartLine": int(line), "RuleID": str(rule)} if (
                re.fullmatch(r"[\w./ -]+", file) and re.fullmatch(r"[\w.-]+", rule) and line > 0):
            return f"{file}:{line}: {rule}"
        case _:
            return ""


def _safe_reason(reason: str) -> str:
    """Only fixed messages and structured finding locations can enter the command."""
    if reason in {"this item changed while Review was open.", "The answer could not be saved.",
                  "The send is empty or too large.", "The connection dropped.",
                  "The server could not record the hold."}:
        return reason
    if reason.startswith("Delivery failed:"):
        return "Delivery failed."
    if reason.startswith("Could not read the Git history in "):
        return "Git history is unavailable."
    start = min((i for c in "[{" if (i := reason.find(c)) >= 0), default=len(reason))
    if start < len(reason):
        try:
            report = cast(object, json.loads(reason[start:]))
        except (ValueError, RecursionError):
            return "The report is unreadable."
        rows = cast(list[object], report) if isinstance(report, list) else [report]
        return "\n".join(filter(None, map(_finding, rows))) or "The report has no finding location."
    return "Check the failed operation on the page."


def _send(message: str) -> str:
    try:
        if not switch.allowed(ALERT):
            return DISABLED
        members = staff.snapshot()
        recipient = duty_alert.recipient(staff.Duty.SAVE_FAULTS, members)
        holder = members.by_id(recipient.staff_id)
        if holder is None:
            return UNAVAILABLE
        if recipient.missing_duty is not None:
            LOG.warning("No staff row holds save-faults. Run agents duty move save-faults --to STAFF.")
        timeout = conf.read_or_repository("review_links", missing_keys_from_repository=True).whole("page_request_timeout_seconds")
        unrouted_alert.send_message(recipient.address, Path(__file__).stem, recipient.message(message), timeout=timeout)
        return f"sent to {holder.name}" if recipient.missing_duty is None else MISSING_SENT
    except duty_alert.FallbackUnavailable:
        LOG.warning("No staff row holds save-faults. Run agents duty move save-faults --to STAFF.")
        return MISSING
    except (OSError, ValueError, RuntimeError, staff.StaffRefused, subprocess.SubprocessError) as error:
        LOG.warning("Could not send the save fault alert (%s).", type(error).__name__)
        return UNSENT


def _repeat() -> int:
    return conf.read_or_repository("accounts", missing_keys_from_repository=True).whole("fault_bug.repeat_minutes") * 60


def _retention() -> float:
    return conf.read_or_repository("review_links", missing_keys_from_repository=True).number("snapshot_retention_seconds")


def _record(key: str, title: str, location: str, reason: str, attempt: str = "", source: str = "",
            *, now: datetime) -> tuple[float, str] | None:
    path = _state_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    at = now.timestamp()
    repeat = _repeat()
    with file_lock.exclusive(path.with_suffix(".lock")):
        state = _read(path)
        faults, attempts = state["faults"], state["attempts"]
        prior = attempts.get(attempt)
        fault = faults.get(key)
        if prior is not None:
            if fault is None or fault["closed"] or prior["generation"] != fault["generation"]:
                return None
            return prior["time"], fault["status"]
        cutoff = at - _retention()
        if fault is not None and source and at - fault["tried"] >= repeat:
            if source not in fault["sources"] and all(seen < cutoff for seen in fault["sources"].values()):
                fault = None
        if fault is None or (fault["closed"] and at - fault["tried"] >= repeat):
            fault = Fault(generation=uuid4().hex, sent=None, more=0, sources={}, tried=at,
                          status=PENDING, closed=False, clear_tried=None)
            faults[key] = fault
            due = True
        else:
            due = at - fault["tried"] >= repeat
            if fault["closed"]:
                fault.update(closed=False, generation=uuid4().hex, sent=None, status=UNSENT, more=0)
            fault["clear_tried"] = None
            if not source or source not in fault["sources"] or due:
                fault["more"] += 1
        if attempt:
            state["attempts"] = {identity: entry for identity, entry in attempts.items() if entry["time"] >= cutoff}
            state["attempts"][attempt] = {"generation": fault["generation"], "time": at}
        if source:
            fault["sources"] = {label: seen for label, seen in fault["sources"].items() if seen >= cutoff}
            fault["sources"][source] = at
        if not due:
            _write(path, state)
            return at, fault["status"]
        sent = fault["sent"]
        count = fault["more"]
        generation = fault["generation"]
        fault["tried"] = at
        if sent is None:
            fault["status"] = PENDING
        _write(path, state)
    if sent is None:
        detail = (f'First look for an open List item for this failure (title "{title}"). '
                  + "If one is open, add this failure to it. If none is open, make one List item to fix the bug, and assign it.")
    else:
        subject = "The load" if source else "The page"
        detail = f"{subject} is still failing, {count} more since {_time(sent)}. Do not make a second List item."
    status = _send(f"{title}\n{location}\nTime: {_time(at)}\n{_safe_reason(reason)}\n\n{detail}")
    with file_lock.exclusive(path.with_suffix(".lock")):
        state = _read(path)
        current = state["faults"].get(key)
        if current is None or current["generation"] != generation or current["tried"] != at:
            return None
        current["status"] = status
        if status.startswith("sent to ") or status == MISSING_SENT:
            current["sent"] = at
            current["more"] -= count
        closed = current["closed"]
        _write(path, state)
    if closed:
        _clear(key, now=now)
        return None
    return at, status


def _clear(key: str, source: str = "", *, now: datetime) -> None:
    path = _state_path()
    if not path.is_file():
        return
    at = now.timestamp()
    with file_lock.exclusive(path.with_suffix(".lock")):
        state = _read(path)
        fault = state["faults"].get(key)
        if fault is None:
            return
        if not fault["closed"]:
            if source:
                if source not in fault["sources"]:
                    return
                del fault["sources"][source]
                cutoff = at - _retention()
                fault["sources"] = {name: seen for name, seen in fault["sources"].items() if seen >= cutoff}
                if fault["sources"]:
                    _write(path, state)
                    return
            fault["closed"] = True
            _write(path, state)
        last = fault["clear_tried"]
        if fault["sent"] is None or (last is not None and at - last < _repeat()):
            return
        fault["clear_tried"] = at
        generation = fault["generation"]
        _write(path, state)
    detail = "Review loads work again" if key == "load" else f"{key} saves work again"
    status = _send(f"{detail} since {_time(at)}.")
    if status == UNSENT:
        return
    with file_lock.exclusive(path.with_suffix(".lock")):
        state = _read(path)
        current = state["faults"].get(key)
        if current is not None and current["generation"] == generation and current["closed"]:
            current["sent"] = None
            _write(path, state)


def save_failed(page: SavePage, card: str, reason: str, attempt: str, *,
                now: datetime | None = None) -> SaveNotice | None:
    identity = card if re.fullmatch(r"[\w.-]+/(?:C|Q|I)?[0-9]+", card) else "unavailable"
    notice = _record(page.value, f"{page} save failed", f"Page: {page}. Card: {identity}.", reason, attempt,
                     now=now or datetime.now(UTC))
    if notice is None:
        return None
    at, status = notice
    separator = "; " if status.startswith("sent to ") else ". "
    return {"save_fault": f"Save failed at {_time(at)}{separator}{status}", "alert_pending": status == PENDING}


def save_succeeded(page: SavePage, *, now: datetime | None = None) -> None:
    _clear(page.value, now=now or datetime.now(UTC))


@lru_cache(maxsize=8)
def _load_fault(path: Path, stamp: tuple[int, int]) -> Fault | None:
    _ = stamp
    return _read(path)["faults"].get("load")


def _load_state() -> Fault | None:
    path = _state_path()
    try:
        info = path.stat()
    except FileNotFoundError:
        return None
    return _load_fault(path, (info.st_ino, info.st_mtime_ns))


def file_source_failure(label: str, reason: str, *, now: datetime | None = None) -> None:
    current = now or datetime.now(UTC)
    fault = _load_state()
    if fault and label in fault["sources"] and current.timestamp() - fault["tried"] < _repeat():
        return
    _ = _record("load", LOAD_TITLE, "Page: Review.", reason, source=label, now=current)


def failed_sources() -> set[str]:
    fault = _load_state()
    if fault is None:
        return set()
    return set(fault["sources"])


def source_loaded(label: str, *, now: datetime | None = None) -> None:
    _clear("load", label, now=now or datetime.now(UTC))
