"""Record weekly quota forecasts and observed account events."""

from __future__ import annotations

import fcntl
import json
import os
from collections import Counter
from dataclasses import dataclass, replace
from datetime import datetime, timezone
from hashlib import sha256
from pathlib import Path
from typing import Literal, NotRequired, TypedDict, cast

from scripts.accounts import accounts, moves, role_map
from scripts.lib import atomic_file, conf
from scripts.whoami import agent_accounts, run_out
from scripts.whoami.note_file import NoResetKnown, NumberedAccountLabel, canonical_label, parse_account_label

WINDOW = agent_accounts.WEEKLY_HISTORY_WINDOW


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
    explicit_roles: NotRequired[dict[str, str]]


_LogRecord = _ForecastRecord | _RolesRecord | _EmptyRecord | _ResetRecord | _StateRecord


@dataclass(frozen=True)
class _RoleChange:
    selection: accounts.RecordedRoleSelection
    at: datetime
    key: str
    restoration: moves.GroupStopRequest | None = None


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


def _read_log(text: str, now: datetime) -> tuple[list[str], dict[str, _AccountState], dict[str, str] | None,
                                               dict[str, str] | None, datetime | None]:
    cutoff = now - WINDOW
    kept: list[str] = []
    states: dict[str, _AccountState] = {}
    role_entries: dict[str, str] | None = None
    explicit_roles: dict[str, str] | None = None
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
            explicit = fields.get("explicit_roles")
            explicit_roles = ({key: label for key, label in cast(dict[str, object], explicit).items()
                               if isinstance(label, str)} if isinstance(explicit, dict) else None)
        else:
            kept.append(line + "\n")
    return kept, states, role_entries, explicit_roles, saved_at


def _role_changes(known: dict[str, str]) -> list[_RoleChange]:
    occurrences: Counter[str] = Counter()
    changes: list[_RoleChange] = []
    for entry in accounts.read_role_selections():
        if entry.account.tool != ("codex" if entry.role == "workers" else "claude"):
            continue
        source = entry.source.label if entry.source_recorded and isinstance(entry.source, NumberedAccountLabel) else None
        identity = json.dumps((_utc(entry.at), entry.role, entry.account.label, source, entry.move_id))
        occurrences[identity] += 1
        key = sha256(f"{identity}:{occurrences[identity]}".encode()).hexdigest()
        stop = (moves.group_stop_request(entry.role, "", entry.move_id)
                if entry.stopped and entry.move_id and entry.role != "workers" else None)
        if stop is not None and stop.restored_account is not None:
            restored_at = max(entry.at, stop.restored_at or stop.requested)
            changes.append(_RoleChange(entry, restored_at, f"{key}:restore", stop))
        elif entry.stopped and key not in known:
            continue
        changes.append(_RoleChange(entry, entry.at, key))
    return sorted(changes, key=lambda change: (change.at, change.restoration is not None))


def _effective_roles(selected: dict[str, str]) -> dict[str, str]:
    assignments = selected.copy()
    for role in role_map.CLAUDE_GROUPS:
        if (label := selected.get(role_map.effective_claude_group(selected, role))) is not None:
            assignments[role] = label
    return assignments


def _role_events(known: dict[str, str], saved: dict[str, str], saved_at: datetime | None,
                 now: datetime, *, legacy_entries: bool, legacy_assignments: bool) -> list[_RolesRecord]:
    selected: dict[str, str] = {}
    events: list[_RolesRecord] = []
    cutoff = now - WINDOW
    snapshot_pending = saved_at is not None
    for change in _role_changes(known):
        if change.at > now:
            break
        if snapshot_pending and saved_at is not None and saved_at < change.at:
            inherited = (legacy_assignments and "producers" not in selected
                         and saved.get("producers") == saved.get("showrunners"))
            selected = saved.copy()
            if inherited:
                _ = selected.pop("producers", None)
            snapshot_pending = False
        entry = change.selection
        role = entry.role
        if change.restoration is None and isinstance(entry.source, NumberedAccountLabel):
            source = entry.source.label
            if _effective_roles(selected).get(role) != source:
                selected[role] = source
        before = _effective_roles(selected)
        if change.restoration is None:
            selected[role] = entry.account.label
        else:
            stop = change.restoration
            _ = selected.pop(role, None)
            restored = parse_account_label(stop.restored_account or "")
            if (isinstance(restored, NumberedAccountLabel) and stop.restored_explicit is not False
                    and (stop.restored_explicit is True or _effective_roles(selected).get(role) != restored.label)):
                selected[role] = restored.label
        if change.at < cutoff or change.key in known:
            continue
        at = _utc(change.at)
        known[change.key] = at
        if legacy_entries and saved_at is not None and change.at <= saved_at:
            continue
        after = _effective_roles(selected)
        changed = [role for role in sorted(before.keys() | after.keys()) if before.get(role) != after.get(role)]
        affected = dict.fromkeys(label for roles in (before, after) for role in changed
                                 if (label := roles.get(role)) is not None)
        for label in affected:
            roles = sorted(role for role, account in after.items() if account == label)
            events.append(_RolesRecord(kind="roles", at=at, account=label, roles=roles))
    return events


def _weekly_events(row: accounts.StatusRow, state: _AccountState, history: list[run_out.Reading],
                   now: datetime) -> list[_EmptyRecord | _ResetRecord]:
    previous = _time(state["read_at"])
    cutoff = now - WINDOW
    observations = {item.at: accounts.WeeklyObservation(item, NoResetKnown())
                    for item in history if 0 <= item.used_percent <= 100 and cutoff <= item.at <= now
                    and (previous is None or previous < item.at)}
    saved = row.weekly_observation
    retained = agent_accounts.read_weekly_history(row.tool.title(), row.login) if row.login else ()
    for item in retained:
        if not cutoff <= item.at <= now or (previous is not None and item.at < previous):
            continue
        rounded = item.at.replace(microsecond=0)
        if (legacy := observations.get(rounded)) is not None and legacy.reading.used_percent == 100 - item.left:
            del observations[rounded]
        observation = accounts.WeeklyObservation(run_out.Reading(item.at, 100 - item.left), item.reset or NoResetKnown())
        observations[item.at] = observation
        if (saved is not None and saved.reading.at == rounded and saved.reading.used_percent == observation.reading.used_percent
                and saved.reset == observation.reset):
            saved = None
    if saved is not None and cutoff <= saved.reading.at <= now and (previous is None or previous <= saved.reading.at):
        saved_at = saved.reading.at
        rounded = saved_at.replace(microsecond=0)
        if (item := observations.get(rounded)) is not None and item.reading.used_percent == saved.reading.used_percent:
            del observations[rounded]
        observations[saved_at] = saved
        old_reset = _time(state["resets_at"])
        if old_reset is not None and isinstance(saved.reset, datetime) and old_reset < saved.reset and old_reset <= saved_at:
            # Apply the reset to the first older history row after the known boundary.
            first_after_reset = min(at for at in observations if old_reset <= at <= saved_at)
            first = observations[first_after_reset]
            if isinstance(first.reset, NoResetKnown):
                observations[first_after_reset] = replace(first, reset=saved.reset)
    events: list[_EmptyRecord | _ResetRecord] = []
    for at, observation in sorted(observations.items()):
        reset, old_reset = observation.reset, _time(state["resets_at"])
        reset_moved = isinstance(reset, datetime) and old_reset is not None and reset > old_reset
        old_left, left = state["left"], 100 - observation.reading.used_percent
        if reset_moved or (old_left is not None and left - old_left >= 1):
            event_at = old_reset if reset_moved and old_reset is not None and old_reset <= at else at
            if event_at >= cutoff:
                events.append(_ResetRecord(kind="reset", at=_utc(event_at), account=row.label))
        if left == 0 and (old_left != 0 or reset_moved):
            events.append(_EmptyRecord(kind="empty", at=_utc(at), account=row.label))
        state.update(left=left, read_at=_utc(at),
                     resets_at=_stamp(reset) if isinstance(reset, datetime) else state["resets_at"])
    return events


def _forecasts(rows: list[accounts.StatusRow], now: datetime,
               inputs: accounts.AccountUsageRateInputs, settings: conf.ConfigRead) -> list[_ForecastRecord]:
    lines: list[_ForecastRecord] = []
    for row in rows:
        current, reset = accounts.weekly_rate_reading(row)
        rate = accounts.account_usage_rate(row.label, now, account_config=settings, inputs=inputs)
        empty = run_out.weekly_run_out(rate, reset, current, now)
        left = _percent(100 - current.used_percent) if isinstance(current, run_out.Reading) else None
        lines.append(_ForecastRecord(kind="forecast", at=_utc(now), account=row.label, left=left,
                      read_at=_utc(current.at) if isinstance(current, run_out.Reading) and current.at <= now else None,
                      resets_at=_stamp(reset) if isinstance(reset, datetime) else None,
                      used_per_hour=None if isinstance(rate, run_out.NoUsageRate) else rate.points_per_hour,
                      empty_at=_stamp(empty.at) if isinstance(empty, run_out.RunOutAt) else None))
    return lines


def _update(text: str, reading: accounts.StatusReading) -> str:
    now = reading.checked_at.astimezone(timezone.utc)
    kept, states, known_roles, saved_roles, saved_at = _read_log(text, now)
    if saved_at is not None and now < saved_at:
        return text
    previous = states.copy()
    role_entries = known_roles if known_roles is not None else {}
    legacy_assignments = saved_roles is None
    if saved_roles is None:
        saved_roles = {role: label for label, state in states.items() for role in state["roles"]}
    roles = _role_events(role_entries, saved_roles, saved_at, now, legacy_entries=known_roles is None,
                         legacy_assignments=legacy_assignments)
    hour = now.replace(minute=0, second=0, microsecond=0).isoformat()
    due = [row for row in reading.rows if row.label not in states or states[row.label]["hour"] < hour]
    lines: list[_LogRecord] = []
    if due:
        settings = accounts.read_account_settings()
        arrivals = accounts.read_role_arrivals(moves.read_move_progress(recover=False), now)
        inputs = accounts.read_account_usage_rate_inputs(due, now, account_config=settings, role_arrivals=arrivals)
        history = inputs.history
        lines.extend(_forecasts(due, now, inputs, settings))
    else:
        history = run_out.read_account_history(run_out.READINGS_LOG)
    lines.extend(roles)
    for row in reading.rows:
        last = states.get(row.label)
        state = _AccountState(hour=hour, roles=sorted(row.selected_roles), left=None, read_at=None, resets_at=None)
        if last is not None:
            state.update(left=last["left"], read_at=last["read_at"], resets_at=last["resets_at"])
        lines.extend(_weekly_events(row, state, history.weekly.get(canonical_label(row.label), []), now))
        states[row.label] = state
    if states or role_entries:
        at = now if saved_at is None or states != previous or roles else saved_at
        explicit = {role: row.label for row in reading.rows for role in row.selected_roles
                    if role not in row.inherited_roles} if reading.rows else saved_roles
        lines.append(_StateRecord(kind="state", at=_utc(at), accounts=states,
                                  role_entries=role_entries, explicit_roles=explicit))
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
