"""Record weekly quota forecasts and observed account events."""

from __future__ import annotations

import fcntl
import json
import os
from collections import Counter
from dataclasses import dataclass, replace
from datetime import datetime, timedelta, timezone
from hashlib import sha256
from pathlib import Path
from typing import Literal, TypedDict, cast

from scripts.accounts import accounts, moves, role_map, worker_names
from scripts.lib import atomic_file, conf
from scripts.whoami import run_out, usage_store
from scripts.whoami.note_file import NumberedAccountLabel, canonical_label, parse_account_label

WINDOW = timedelta(days=35)


class _AccountState(TypedDict):
    hour: str
    roles: list[str]
    left: float | None
    read_at: str | None
    resets_at: str | None


class _ForecastRecord(TypedDict):
    kind: Literal["forecast"]
    at: str
    account: str
    left: float | None
    read_at: str | None
    resets_at: str | None
    used_per_hour: float | None
    empty_at: str | None


class _RolesRecord(TypedDict):
    kind: Literal["roles"]
    at: str
    account: str
    roles: list[str]


class _EmptyRecord(TypedDict):
    kind: Literal["empty"]
    at: str
    account: str


class _ResetRecord(TypedDict):
    kind: Literal["reset"]
    at: str
    account: str


class _StateRecord(TypedDict):
    kind: Literal["state"]
    at: str
    accounts: dict[str, _AccountState]
    role_entries: dict[str, str]


_LogRecord = _ForecastRecord | _RolesRecord | _EmptyRecord | _ResetRecord | _StateRecord


@dataclass(frozen=True)
class _WeeklyObservation:
    at: datetime
    left: float
    reset: datetime | None = None


@dataclass(frozen=True)
class _RoleSelection:
    role: str
    account: str
    at: datetime
    source: str | None
    move_id: str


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


def _utc(value: datetime) -> str:
    return value.astimezone(timezone.utc).isoformat()


def _stamp(value: datetime | None) -> str | None:
    return _utc(value) if value is not None else None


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


def _read_log(text: str, now: datetime) -> tuple[list[str], dict[str, _AccountState], dict[str, str] | None, datetime | None]:
    cutoff = now - WINDOW
    kept: list[str] = []
    states: dict[str, _AccountState] = {}
    role_entries: dict[str, str] | None = None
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
            entries = fields.get("role_entries")
            role_entries = ({key: _utc(stamp) for key, value in cast(dict[str, object], entries).items()
                             if (stamp := _time(value)) is not None and stamp >= cutoff}
                            if isinstance(entries, dict) else None)
        else:
            kept.append(line + "\n")
    return kept, states, role_entries, saved_at


def _role_selection(line: str) -> _RoleSelection | None:
    try:
        item = worker_names.journal_entry(cast(object, json.loads(line)))
    except ValueError:
        return None
    if not isinstance(item, dict):
        return None
    fields = cast(dict[str, object], item)
    role = fields.get("group", fields.get("role"))
    if role == "unit":
        role = "units"
    if not isinstance(role, str) or role not in (*role_map.CLAUDE_GROUPS, "workers") or fields.get("stopped") is True:
        return None
    family = "codex" if role == "workers" else "claude"
    label, source, move_id = (fields.get("account_label", fields.get("label")), fields.get("source_account"),
                              fields.get("move_id"))
    account = parse_account_label(label) if isinstance(label, str) else None
    prior = parse_account_label(source) if isinstance(source, str) else None
    at = _time(fields.get("at"))
    if not isinstance(account, NumberedAccountLabel) or account.tool != family or at is None:
        return None
    return _RoleSelection(role, account.label, at, prior.label
                          if isinstance(prior, NumberedAccountLabel) and prior.tool == family else None,
                          move_id if isinstance(move_id, str) else "")


def _role_selections() -> list[_RoleSelection]:
    path = accounts.roles_history_file()
    try:
        with path.open(encoding="utf-8") as source:
            fcntl.flock(source.fileno(), fcntl.LOCK_SH)
            recovery = path.with_name(f".{path.name}.workers")
            try:
                lines = recovery.read_text(encoding="utf-8").splitlines()
            except FileNotFoundError:
                lines = source.readlines()
    except FileNotFoundError:
        return []
    return sorted((selection for line in lines if (selection := _role_selection(line)) is not None),
                  key=lambda selection: selection.at)


def _role_events(known: dict[str, str], states: dict[str, _AccountState], saved_at: datetime | None,
                 now: datetime, *, legacy: bool) -> list[_RolesRecord]:
    selected: dict[str, str] = {}
    saved = {role: account for account, state in states.items() for role in state["roles"]}
    occurrences: Counter[str] = Counter()
    events: list[_RolesRecord] = []
    for entry in _role_selections():
        if entry.at > now:
            break
        baseline = saved if saved_at is not None and saved_at < entry.at else {}
        source = entry.source or selected.get(entry.role) or baseline.get(entry.role)
        selected[entry.role] = entry.account
        if entry.at < now - WINDOW:
            continue
        at = _utc(entry.at)
        identity = json.dumps((at, entry.role, entry.account, entry.source, entry.move_id))
        occurrences[identity] += 1
        key = sha256(f"{identity}:{occurrences[identity]}".encode()).hexdigest()
        if key in known:
            continue
        known[key] = at
        if (legacy and saved_at is not None and entry.at <= saved_at) or source == entry.account:
            continue
        for account in (source, entry.account):
            if account is not None:
                roles = sorted(role for role, label in {**baseline, **selected}.items() if label == account)
                events.append(_RolesRecord(kind="roles", at=at, account=account, roles=roles))
    return events


def _saved_weekly(row: accounts.StatusRow, usage: usage_store.UsageReadings) -> _WeeklyObservation | None:
    tool = "Codex" if row.tool == "codex" else "Claude"
    stored = usage.get(usage_store.key(tool, row.login)) if row.login else None
    window = stored.get("weekly") if stored is not None else None
    if window is None or (at := _time(window["at"])) is None or (left := _percent(window["left"])) is None:
        return None
    return _WeeklyObservation(at, left, _time(window["resets"]))


def _weekly_events(label: str, state: _AccountState, history: list[run_out.Reading], saved: _WeeklyObservation | None,
                   now: datetime) -> list[_EmptyRecord | _ResetRecord]:
    previous = _time(state["read_at"])
    cutoff = now - WINDOW
    observations = {item.at: _WeeklyObservation(item.at, 100 - item.used_percent)
                    for item in history if 0 <= item.used_percent <= 100 and cutoff <= item.at <= now
                    and (previous is None or previous < item.at)}
    if saved is not None and cutoff <= saved.at <= now and (previous is None or previous <= saved.at):
        # The history stores whole seconds. Prefer the exact time for the same reading.
        rounded = saved.at.replace(microsecond=0)
        if (item := observations.get(rounded)) is not None and item.left == saved.left:
            del observations[rounded]
        observations[saved.at] = saved
        old_reset = _time(state["resets_at"])
        if old_reset is not None and saved.reset is not None and old_reset < saved.reset and old_reset <= saved.at:
            # Apply the reset to the first observation after the known boundary.
            first_after_reset = min(at for at in observations if old_reset <= at <= saved.at)
            observations[first_after_reset] = replace(observations[first_after_reset], reset=saved.reset)
    events: list[_EmptyRecord | _ResetRecord] = []
    for at, observation in sorted(observations.items()):
        reset, old_reset = observation.reset, _time(state["resets_at"])
        reset_moved = reset is not None and old_reset is not None and reset > old_reset
        old_left, left = state["left"], observation.left
        if reset_moved or (old_left is not None and left - old_left >= 1):
            event_at = old_reset if reset_moved and old_reset is not None and old_reset <= at else at
            if event_at >= cutoff:
                events.append(_ResetRecord(kind="reset", at=_utc(event_at), account=label))
        if left == 0 and (old_left != 0 or reset_moved):
            events.append(_EmptyRecord(kind="empty", at=_utc(at), account=label))
        state.update(left=left, read_at=_utc(at), resets_at=_stamp(reset) if reset is not None else state["resets_at"])
    return events


def _forecasts(rows: list[accounts.StatusRow], now: datetime, weekly: dict[str, _WeeklyObservation | None],
               inputs: accounts.AccountUsageRateInputs, settings: conf.ConfigRead) -> list[_ForecastRecord]:
    lines: list[_ForecastRecord] = []
    for row in rows:
        current, reset = accounts.weekly_rate_reading(row)
        rate = accounts.account_usage_rate(row.label, now, account_config=settings, inputs=inputs)
        empty = run_out.weekly_run_out(rate, reset, current, now)
        left = _percent(row.weekly_left_percent)
        saved = weekly[row.label]
        lines.append(_ForecastRecord(kind="forecast", at=_utc(now), account=row.label, left=left,
                      read_at=_utc(saved.at) if saved is not None and saved.left == left and saved.at <= now else None,
                      resets_at=_stamp(reset) if isinstance(reset, datetime) else None,
                      used_per_hour=None if isinstance(rate, run_out.NoUsageRate) else rate.points_per_hour,
                      empty_at=_stamp(empty.at) if isinstance(empty, run_out.RunOutAt) else None))
    return lines


def _update(text: str, reading: accounts.StatusReading) -> str:
    now = reading.checked_at.astimezone(timezone.utc)
    kept, states, known_roles, saved_at = _read_log(text, now)
    if saved_at is not None and now < saved_at:
        return text
    previous = states.copy()
    role_entries = known_roles if known_roles is not None else {}
    roles = _role_events(role_entries, states, saved_at, now, legacy=known_roles is None)
    hour = now.replace(minute=0, second=0, microsecond=0).isoformat()
    due = [row for row in reading.rows if row.label not in states or states[row.label]["hour"] < hour]
    usage = usage_store.load()
    weekly = {row.label: _saved_weekly(row, usage) for row in reading.rows}
    lines: list[_LogRecord] = []
    if due:
        settings = accounts.read_account_settings()
        arrivals = accounts.read_role_arrivals(moves.read_move_progress(recover=False), now)
        inputs = accounts.read_account_usage_rate_inputs(due, now, account_config=settings, role_arrivals=arrivals)
        history = inputs.history
        lines.extend(_forecasts(due, now, weekly, inputs, settings))
    else:
        history = run_out.read_account_history(run_out.READINGS_LOG)
    lines.extend(roles)
    for row in reading.rows:
        last = states.get(row.label)
        state = _AccountState(hour=hour, roles=sorted(row.selected_roles), left=None, read_at=None, resets_at=None)
        if last is not None:
            state.update(left=last["left"], read_at=last["read_at"], resets_at=last["resets_at"])
        lines.extend(_weekly_events(row.label, state, history.weekly.get(canonical_label(row.label), []),
                                    weekly[row.label], now))
        states[row.label] = state
    if states or role_entries:
        at = now if saved_at is None or states != previous or roles else saved_at
        lines.append(_StateRecord(kind="state", at=_utc(at), accounts=states, role_entries=role_entries))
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
