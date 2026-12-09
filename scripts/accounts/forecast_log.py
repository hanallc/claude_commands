"""Record weekly quota forecasts and observed account events."""

from __future__ import annotations

import fcntl
import json
import os
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import TypedDict, cast

from scripts.accounts import accounts, moves
from scripts.lib import atomic_file
from scripts.whoami import run_out

WINDOW = timedelta(days=35)


class _AccountState(TypedDict):
    hour: str
    roles: list[str]
    left: float | None
    read_at: str | None
    resets_at: str | None


def log_path() -> Path:
    return Path.home() / ".local/state/accounts/forecast_log.jsonl"


def _time(value: object) -> datetime | None:
    if not isinstance(value, str):
        return None
    try:
        stamp = datetime.fromisoformat(value)
    except ValueError:
        return None
    return stamp if stamp.tzinfo is not None else None


def _stamp(value: datetime | None) -> str | None:
    return value.astimezone(timezone.utc).isoformat() if value is not None else None


def _percent(value: object) -> float | None:
    if isinstance(value, (int, float)) and not isinstance(value, bool) and 0 <= value <= 100:
        return float(value)
    return None


def _states(value: object, cutoff: datetime) -> dict[str, _AccountState]:
    states: dict[str, _AccountState] = {}
    if not isinstance(value, dict):
        return states
    for label, item in cast(dict[object, object], value).items():
        if not isinstance(label, str) or not isinstance(item, dict):
            continue
        fields = cast(dict[str, object], item)
        hour, roles = fields.get("hour"), fields.get("roles")
        if not isinstance(hour, str) or not isinstance(roles, list):
            continue
        if (stamp := _time(hour)) is None or stamp < cutoff:
            continue
        read_at = _time(fields.get("read_at"))
        left = _percent(fields.get("left"))
        usable = read_at is not None and read_at >= cutoff and left is not None
        states[label] = _AccountState(hour=hour, roles=[role for role in cast(list[object], roles) if isinstance(role, str)],
                                     left=left if usable else None, read_at=_stamp(read_at) if usable else None,
                                     resets_at=_stamp(_time(fields.get("resets_at"))) if usable else None)
    return states


def _read_log(text: str, now: datetime) -> tuple[list[str], dict[str, _AccountState], datetime | None]:
    cutoff = now - WINDOW
    kept: list[str] = []
    states: dict[str, _AccountState] = {}
    saved_at = None
    for line in text.splitlines():
        try:
            document = cast(object, json.loads(line))
        except ValueError:
            continue
        if not isinstance(document, dict):
            continue
        fields = cast(dict[str, object], document)
        at = _time(fields.get("at"))
        if at is None or at < cutoff:
            continue
        if fields.get("kind") == "state":
            saved_at = at
            states = _states(fields.get("accounts"), cutoff)
        else:
            kept.append(line + "\n")
    return kept, states, saved_at


def _events(label: str, last: _AccountState, current: _AccountState, now: datetime) -> list[dict[str, object]]:
    events: list[dict[str, object]] = []
    if current["roles"] != last["roles"]:
        events.append({"kind": "roles", "at": _stamp(now), "account": label, "roles": current["roles"]})
    new_left, old_left = current["left"], last["left"]
    read_at = _time(current["read_at"])
    if read_at is None or new_left is None:
        return events
    reset, old_reset = _time(current["resets_at"]), _time(last["resets_at"])
    reset_moved = reset is not None and old_reset is not None and reset > old_reset
    refilled = old_left is not None and new_left - old_left >= 1
    if reset_moved or refilled:
        at = old_reset if reset_moved and old_reset is not None and old_reset <= read_at else read_at
        events.append({"kind": "reset", "at": _stamp(at), "account": label})
    if new_left == 0 and (old_left != 0 or reset_moved):
        events.append({"kind": "empty", "at": _stamp(read_at), "account": label})
    return events


def _forecasts(rows: list[accounts.StatusRow], now: datetime) -> list[dict[str, object]]:
    settings = accounts.read_account_settings()
    arrivals = accounts.read_role_arrivals(moves.read_move_progress(recover=False), now)
    inputs = accounts.read_account_usage_rate_inputs(rows, now, account_config=settings, role_arrivals=arrivals)
    lines: list[dict[str, object]] = []
    for row in rows:
        current, reset = accounts.weekly_rate_reading(row)
        rate = accounts.account_usage_rate(row.label, now, account_config=settings, inputs=inputs)
        empty = run_out.weekly_run_out(rate, reset, current, now)
        lines.append({"kind": "forecast", "at": _stamp(now), "account": row.label,
                      "left": _percent(row.weekly_left_percent),
                      "read_at": _stamp(row.read_at) if isinstance(row.read_at, datetime) else None,
                      "resets_at": _stamp(reset) if isinstance(reset, datetime) else None,
                      "used_per_hour": None if isinstance(rate, run_out.NoUsageRate) else rate.points_per_hour,
                      "empty_at": _stamp(empty.at) if isinstance(empty, run_out.RunOutAt) else None})
    return lines


def _update(text: str, reading: accounts.StatusReading) -> str:
    now = reading.checked_at.astimezone(timezone.utc)
    kept, states, saved_at = _read_log(text, now)
    if saved_at is not None and now < saved_at:
        return text
    previous = states.copy()
    hour = now.replace(minute=0, second=0, microsecond=0).isoformat()
    due: list[accounts.StatusRow] = []
    events: list[dict[str, object]] = []
    for row in reading.rows:
        last = states.get(row.label)
        if last is None or last["hour"] < hour:
            due.append(row)
        state = _AccountState(hour=hour, roles=sorted(row.selected_roles), left=None, read_at=None, resets_at=None)
        if last is not None:
            state.update(left=last["left"], read_at=last["read_at"], resets_at=last["resets_at"])
        left = _percent(row.weekly_left_percent)
        last_read = _time(state["read_at"])
        if (left is not None and isinstance(row.read_at, datetime) and now - WINDOW <= row.read_at <= now
                and (last_read is None or last_read <= row.read_at)):
            state.update(left=left, read_at=_stamp(row.read_at),
                         resets_at=_stamp(row.resets_at) if isinstance(row.resets_at, datetime) else state["resets_at"])
        if last is None:
            if state["left"] == 0:
                events.append({"kind": "empty", "at": state["read_at"], "account": row.label})
        else:
            events.extend(_events(row.label, last, state, now))
        states[row.label] = state
    lines = [*(_forecasts(due, now) if due else ()), *events]
    if states:
        lines.append({"kind": "state", "at": _stamp(now if states != previous else saved_at), "accounts": states})
    return "".join(kept) + "".join(json.dumps(line, sort_keys=True) + "\n" for line in lines)


def sample(reading: accounts.StatusReading) -> None:
    """Update the log from the status that the notes job already read."""
    path = log_path()
    if not reading.rows and not path.exists():
        return
    path.parent.mkdir(parents=True, exist_ok=True)
    # Lock the directory so atomic replacement keeps the same lock for each writer.
    descriptor = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
    try:
        fcntl.flock(descriptor, fcntl.LOCK_EX)
        try:
            text = path.read_text(encoding="utf-8")
        except FileNotFoundError:
            text = ""
        updated = _update(text, reading)
        if updated != text:
            atomic_file.write_text_atomic(path, updated)
    finally:
        os.close(descriptor)
