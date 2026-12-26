"""Send console page save faults to the current duty holder (List 587)."""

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

from scripts.alerts import switch
from scripts.lib import atomic_file, conf, file_lock
from scripts.lib.user_zone import shown_time
from scripts.message import session_send
from scripts.production import duty_alert, record_store, staff, unrouted_alert

SAVE_FAULT_ALERT = 79
MISSING = "No one holds the save-faults duty."
MISSING_SENT = "No one holds the save-faults duty. The console owner received the alert."
DISABLED = "The alert is off."
UNSENT = "The alert did not reach the duty holder."
PENDING = "The alert is pending."
LOG = logging.getLogger(__name__)
LOAD_TITLE = "Review could not load a file"


class SavePage(StrEnum):
    REVIEW = "Review"
    STUDIO = "Studio"
    IMAGES = "Images"
    SETTINGS = "Settings"
    ACCOUNTS = "Accounts"
    ALERTS = "Alerts"


CARD_PAGES = frozenset({SavePage.REVIEW, SavePage.STUDIO})
"""Pages whose saves belong to a card. A save on another page names only the page."""


class Fault(TypedDict):
    generation: str
    sent: float | None
    more: int
    sources: dict[str, float]
    snapshot_sources: list[str]
    tried: float
    status: str
    closed: bool
    cleared: float | None
    messages: int
    pending: bool
    context: str
    paths: dict[str, str]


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
        snapshot_sources = fields.get("snapshot_sources", [])
        tried = fields.get("tried", sent)
        clear = fields.get("cleared", fields.get("clear_tried"))
        messages = fields.get("messages", 1 if sent is not None else 0)
        pending = fields.get("pending", sent is None and fields.get("status") in (UNSENT, MISSING, PENDING))
        context = fields.get("context", LOAD_TITLE if key == "load" else f"{key} save failed")
        paths = _fields(fields.get("paths"))
        if ((key != "load" and key not in SavePage) or not isinstance(messages, int) or not 0 <= messages <= 4
                or not isinstance(pending, bool) or not isinstance(context, str)):
            continue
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
            snapshot_sources=[label for label in cast(list[object], snapshot_sources)
                              if isinstance(label, str) and label in sources] if isinstance(snapshot_sources, list) else [],
            sources=cast(dict[str, float], sources), tried=at, status=status, closed=closed,
            cleared=cast(float | None, clear), messages=messages, pending=pending, context=context,
            paths={label: name for label, name in paths.items() if isinstance(name, str)})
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
    if reason.startswith("[Errno ") or (reason.startswith("Could not load ") and ": [Errno " in reason):
        return "The source could not be read."
    start = min((i for c in "[{" if (i := reason.find(c)) >= 0), default=len(reason))
    if start < len(reason):
        try:
            report = cast(object, json.loads(reason[start:]))
        except (ValueError, RecursionError):
            return "The report is unreadable."
        rows = cast(list[object], report) if isinstance(report, list) else [report]
        return "\n".join(filter(None, map(_finding, rows))) or "The report has no finding location."
    return "Check the failed operation on the page."


def _alert_allowed() -> bool:
    return switch.allowed(SAVE_FAULT_ALERT) and not session_send.refuses_on_record_copy()


def _send(message: str, key: str) -> str:
    try:
        if not _alert_allowed():
            return DISABLED
        members = staff.snapshot()
        recipient = duty_alert.recipient(staff.Duty.SAVE_FAULTS, members)
        holder = members.by_id(recipient.staff_id)
        assert holder is not None
        if recipient.missing_duty is not None:
            LOG.warning("No staff row holds save-faults. Run agents duty move save-faults --to STAFF.")
        timeout = conf.read_or_repository("review_links", missing_keys_from_repository=True).whole("page_request_timeout_seconds")
        unrouted_alert.send_message(recipient.address, Path(__file__).stem, recipient.message(message), timeout=timeout,
                                    key=key)
        return f"sent to {holder.name}" if recipient.missing_duty is None else MISSING_SENT
    except subprocess.TimeoutExpired:
        # The message can arrive after the time limit. The retry uses the same key, so it sends no second copy.
        LOG.warning("The save fault alert send has no result yet. It is sent again with the same key.")
        return PENDING
    except duty_alert.FallbackUnavailable:
        LOG.warning("No staff row holds save-faults. Run agents duty move save-faults --to STAFF.")
        return MISSING
    except (OSError, ValueError, RuntimeError, staff.StaffRefused, subprocess.SubprocessError) as error:
        LOG.warning("Could not send the save fault alert (%s).", type(error).__name__)
        return UNSENT


def _repeat() -> int:
    settings = conf.read_or_repository("review_links", missing_keys_from_repository=True)
    return settings.whole("save_fault.repeat_minutes") * 60


def retry_seconds() -> float:
    return conf.read_or_repository("review_links", missing_keys_from_repository=True).number("unrouted_alert_retry_seconds")


def _retention() -> float:
    return conf.read_or_repository("review_links", missing_keys_from_repository=True).number("snapshot_retention_seconds")


def _cleared_first(fault: Fault) -> bool:
    """A fault that works again before its first alert gets one line with both times."""
    return fault["closed"] and fault["cleared"] is not None and fault["pending"] and fault["messages"] == 0


def _alert_key(key: str, fault: Fault) -> str:
    step = "cleared" if _cleared_first(fault) else str(fault["messages"])
    return f"review-save-fault:{key}:{fault['generation']}:{step}"


def _message(key: str, fault: Fault) -> str:
    if _cleared_first(fault) and fault["cleared"] is not None:
        title, _, rest = fault["context"].partition("\n")
        failed = next((line.removeprefix("Time: ") for line in rest.splitlines() if line.startswith("Time: ")), "")
        when = f" at {failed}" if failed else ""
        return f"{title}{when}. It works again since {_time(fault['cleared'])}."
    if fault["closed"] and fault["cleared"] is not None and (
            (fault["messages"] == 1 and not fault["pending"]) or (fault["messages"] == 3 and fault["pending"])):
        subject = "Review loads" if key == "load" else f"{key} saves"
        return f"{subject} work again since {_time(fault['cleared'])}."
    if not fault["pending"]:
        return ""
    context = fault["context"]
    sent = fault["sent"]
    if fault["messages"] == 2:
        subject = "The load" if key == "load" else "The save"
        detail = f"{subject} fails again. Do not make a second List item."
    elif sent is None:
        title = context.partition("\n")[0]
        detail = (f'First look for an open List item for this failure (title "{title}"). '
                  + "If one is open, add this failure to it. If none is open, make one List item to fix the bug, and assign it.")
    else:
        subject = "The load" if key == "load" else "The page"
        detail = f"{subject} is still failing, {fault['more']} more since {_time(sent)}. Do not make a second List item."
    return f"{context}\n\n{detail}"


def _deliver(key: str, now: datetime | None) -> None:
    """Only one process sends for a key. A restart releases the send lock."""
    path = _state_path()
    with file_lock.exclusive(path.with_name(key + ".send.lock"), wait=False) as lock:
        if lock is file_lock.LockResult.BUSY:
            return
        # A save can succeed or fail again while the sender runs.
        for _ in range(3):
            with file_lock.exclusive(path.with_suffix(".lock")):
                fault = _read(path)["faults"].get(key)
            if fault is None or not (message := _message(key, fault)):
                return
            if fault["tried"] and (now or datetime.now(UTC)).timestamp() < fault["tried"] + retry_seconds():
                if _alert_allowed():
                    return
                status = DISABLED
            else:
                status = _send(message, _alert_key(key, fault))
            delivered = status.startswith("sent to ") or status == MISSING_SENT
            at = (now or datetime.now(UTC)).timestamp()
            with file_lock.exclusive(path.with_suffix(".lock")):
                state = _read(path)
                current = state["faults"].get(key)
                if current is None:
                    return
                if current["generation"] != fault["generation"]:
                    continue
                if not delivered and fault["pending"] and not current["pending"]:
                    return
                if status == DISABLED:
                    current.update(pending=False, tried=0, cleared=None, status=DISABLED, context="")
                    _write(path, state)
                    return
                current["tried"] = 0 if delivered else at
                if fault["pending"] and fault["messages"] != 3:
                    current["status"] = status
                    if delivered:
                        if fault["messages"] == 2:
                            current["messages"] = 3
                        elif _cleared_first(fault):
                            # The next failure is a new first failure.
                            current.update(messages=0, sent=None)
                        else:
                            current.update(messages=1, sent=at)
                        current["more"] = max(0, current["more"] - fault["more"])
                        # A save can succeed while the holder receives "fails again".
                        current["pending"] = current["closed"] and current["messages"] == 3
                elif delivered:
                    current.update(messages=fault["messages"] + 1, pending=False)
                _write(path, state)
            if not delivered or not _message(key, current):
                return


def has_saved_faults() -> bool:
    return _state_path().is_file()


def _absent(name: str) -> bool:
    try:
        _ = Path(name).stat()
    except FileNotFoundError:
        return True
    except OSError:
        pass
    return False


def recover_pending_alerts(*, now: datetime | None = None) -> None:
    """Retry saved alerts and check for deleted sources on the Alert recovery thread."""
    path = _state_path()
    for key, fault in _read(path)["faults"].items():
        if _message(key, fault):
            _deliver(key, now)
        for label, name in fault["paths"].items():
            if label not in fault["snapshot_sources"] and _absent(name):
                _clear(key, label, now=now, observed=fault["sources"].get(label))


def _record(key: str, title: str, location: str, reason: str, attempt: str = "", source: str = "",
            *, now: datetime | None, source_path: Path | None = None,
            snapshot: bool = False, shown_reason: str | None = None) -> tuple[float, str] | None:
    path = _state_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    at = (now or datetime.now(UTC)).timestamp()
    repeat = _repeat()
    cutoff = at - _retention() if attempt else 0
    enabled = _alert_allowed()
    shown = _safe_reason(reason) if shown_reason is None else shown_reason
    context = f"{title}\n{location}\nTime: {_time(at)}\n{shown}" if enabled else ""
    with file_lock.exclusive(path.with_suffix(".lock")):
        state = _read(path)
        faults, attempts = state["faults"], state["attempts"]
        prior = attempts.get(attempt)
        fault = faults.get(key)
        if prior is not None:
            if fault is None or fault["closed"] or prior["generation"] != fault["generation"]:
                return None
            return prior["time"], fault["status"]
        if fault is None:
            fault = Fault(generation=uuid4().hex, sent=None, more=0, sources={}, snapshot_sources=[],
                          tried=0, paths={},
                          status=PENDING, closed=False, cleared=None, messages=0, pending=False, context="")
            faults[key] = fault
        sent = fault["sent"]
        expired = sent is not None and at - sent >= repeat
        if fault["closed"]:
            if fault["messages"] == 3:
                fault["pending"] = False
            fault.update(closed=False, generation=uuid4().hex, more=0, cleared=None)
            if not fault["pending"]:
                fault["tried"] = 0
            if expired and not fault["pending"]:
                fault.update(messages=0, sent=None)
        elif sent is not None and (source not in fault["sources"] or expired):
            fault["more"] += 1
        if attempt:
            state["attempts"] = {identity: entry for identity, entry in attempts.items() if entry["time"] >= cutoff}
            state["attempts"][attempt] = {"generation": fault["generation"], "time": at}
        if source:
            if snapshot and source not in fault["snapshot_sources"]:
                fault["snapshot_sources"].append(source)
            fault["sources"][source] = at
            if source_path is not None:
                fault["paths"][source] = str(source_path.absolute())
        due = not fault["pending"] and (fault["messages"] in (0, 2) or expired)
        if not fault["pending"]:
            fault["context"] = context
        if due:
            if enabled:
                fault.update(pending=True, status=PENDING, tried=0)
            else:
                fault.update(status=DISABLED, context="")
                due = False
        generation = fault["generation"]
        _write(path, state)
        if not due:
            return at, fault["status"]
    _deliver(key, now)
    current = _read(path)["faults"].get(key)
    if current is None or current["closed"] or current["generation"] != generation:
        return None
    return at, current["status"]


def _clear(key: str, source: str = "", *, now: datetime | None, observed: float | None = None) -> None:
    path = _state_path()
    if not path.is_file():
        return
    with file_lock.exclusive(path.with_suffix(".lock")):
        state = _read(path)
        fault = state["faults"].get(key)
        if fault is None or fault["closed"]:
            return
        if source:
            if source not in fault["sources"] or (observed is not None and fault["sources"][source] != observed):
                return
            del fault["sources"][source]
            if source in fault["snapshot_sources"]:
                fault["snapshot_sources"].remove(source)
            _ = fault["paths"].pop(source, None)
            if fault["sources"]:
                _write(path, state)
                return
        if fault["pending"] and fault["messages"] == 2:
            fault.update(pending=False, tried=0)
        fault.update(closed=True, cleared=(now or datetime.now(UTC)).timestamp())
        _write(path, state)
    if not fault["pending"] and fault["messages"] == 1:
        _deliver(key, now)


def save_failed(page: SavePage, card: str, reason: str, attempt: str, *, action: str = "",
                now: datetime | None = None) -> SaveNotice | None:
    """Record a failed save and name its card and its action. The action is empty when only the browser saw the failure."""
    identity = card if re.fullmatch(r"[\w.-]+/[CQIL]?[0-9]+|question/[\w.-]+/[\w.-]+[.]md", card) else "unavailable"
    location = f"Page: {page}. Card: {identity}." if page in CARD_PAGES else f"Page: {page}."
    if re.fullmatch(r"[a-z][a-z ]{0,29}", action):
        location += f" Action: {action}."
    notice = _record(page.value, f"{page} save failed", location, reason, attempt, now=now)
    if notice is None:
        return None
    at, status = notice
    separator = "; " if status.startswith("sent to ") else ". "
    return {"save_fault": f"Save failed at {_time(at)}{separator}{status}", "alert_pending": status in (PENDING, UNSENT, MISSING)}


def save_succeeded(page: SavePage, *, now: datetime | None = None) -> None:
    _clear(page.value, now=now)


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


def file_source_failure(label: str, reason: str, error: Exception | None = None, path: Path | None = None,
                        *, now: datetime | None = None, snapshot: bool = False) -> None:
    current = now or datetime.now(UTC)
    fault = _load_state()
    if fault and label in fault["sources"] and (not snapshot or label in fault["snapshot_sources"]):
        if fault["status"] == DISABLED:
            if not _alert_allowed():
                return
        elif fault["pending"] or (fault["sent"] is not None and current.timestamp() - fault["sent"] < _repeat()):
            return
    stage, separator, name = label.partition(": ")
    if not separator:
        stage, name = "read", label
    if not re.fullmatch(r"[a-zA-Z -]+", stage):
        stage = "read"
    if not re.fullmatch(r"[\w./ ()-]+", name):
        name = "Review source"
    cause = type(error).__name__ if error is not None else "Read error"
    location = f"Page: Review. Source: {name}. Stage: {stage}. Error: {cause}."
    shown = (f"{error.machine} not reached."
             if isinstance(error, staff.StaffUnreachable) and re.fullmatch(r"[\w.-]+", error.machine) else None)
    _ = _record("load", LOAD_TITLE, location, reason, source=label, source_path=path, now=now, snapshot=snapshot,
                shown_reason=shown)


def failed_sources() -> set[str]:
    fault = _load_state()
    if fault is None:
        return set()
    return set(fault["sources"])


def finish_snapshot(retained: set[str], started: float) -> None:
    """Remove old failures for sources that the complete snapshot no longer uses."""
    fault = _load_state()
    if fault:
        blocked = {Path(name) for label, name in fault["paths"].items() if label in retained}
        for label in fault["snapshot_sources"]:
            observed = fault["sources"][label]
            if observed >= started or label in retained:
                continue
            name = fault["paths"].get(label)
            if name and any(parent in blocked for parent in Path(name).parents):
                continue
            _clear("load", label, now=None, observed=observed)


def source_loaded(label: str, *, now: datetime | None = None) -> None:
    _clear("load", label, now=now)
