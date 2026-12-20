"""Record weekly quota forecasts and observed account events."""

from __future__ import annotations

import fcntl
import json
import os
from collections import Counter
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from hashlib import sha256
from pathlib import Path
from typing import BinaryIO, Literal, TypedDict, cast

from scripts.accounts import accounts, moves, role_map
from scripts.herdr.herdr import complete_transcript_lines_from_end, complete_transcript_offset
from scripts.lib import atomic_file, build_folder_lock, conf, file_lock, waits
from scripts.whoami import run_out
from scripts.whoami.note_file import NumberedAccountLabel, parse_account_label


class _WeeklyValue(TypedDict):
    at: str
    left: float
    reset: str | None


class _AccountState(TypedDict):
    hour: str
    weekly: _WeeklyValue | None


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
    trimmed_on: str
    retention_days: int
    accounts: dict[str, _AccountState]
    role_entries: dict[str, str]
    explicit_roles: dict[str, str]
    role_versions: list[list[int] | None]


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


def _valid_account_state(value: object) -> bool:
    if not isinstance(value, dict):
        return False
    account = cast(dict[str, object], value)
    if _time(account.get("hour")) is None or "weekly" not in account:
        return False
    weekly = account["weekly"]
    if weekly is None:
        return True
    if not isinstance(weekly, dict):
        return False
    window = cast(dict[str, object], weekly)
    return (_time(window.get("at")) is not None and _percent(window.get("left")) is not None
            and "reset" in window and (window["reset"] is None or _time(window["reset"]) is not None))


def _valid_state(fields: dict[str, object]) -> bool:
    days = fields.get("retention_days")
    saved_accounts = fields.get("accounts")
    entries = fields.get("role_entries")
    roles = fields.get("explicit_roles")
    return (isinstance(fields.get("trimmed_on"), str) and type(days) is int and days > 0
            and isinstance(fields.get("role_versions"), list)
            and isinstance(saved_accounts, dict)
            and all(_valid_account_state(value) for value in cast(dict[str, object], saved_accounts).values())
            and isinstance(entries, dict) and all(isinstance(at, str) for at in cast(dict[str, object], entries).values())
            and isinstance(roles, dict) and all(isinstance(label, str) for label in cast(dict[str, object], roles).values()))


def _decode_row(line: bytes) -> tuple[_LogRecord, datetime] | None:
    try:
        value = cast(object, json.loads(line))
    except ValueError:
        return None
    if not isinstance(value, dict):
        return None
    fields = cast(dict[str, object], value)
    at = _time(fields.get("at"))
    kind = fields.get("kind")
    if at is None or kind not in ("forecast", "roles", "empty", "reset", "state"):
        return None
    if kind == "state" and not _valid_state(fields):
        return None
    return cast(_LogRecord, cast(object, fields)), at


def _last_state(log: BinaryIO) -> tuple[_StateRecord | None, int]:
    complete_end = complete_transcript_offset(log)
    end = complete_end
    for line in complete_transcript_lines_from_end(log):
        if (decoded := _decode_row(line)) is not None:
            record, _ = decoded
            if record["kind"] == "state":
                return record, end
        end -= len(line) + 1
    return None, complete_end


def _retained_rows(log: BinaryIO, end: int, cutoff: datetime) -> list[bytes]:
    kept: list[bytes] = []
    _ = log.seek(0)
    for line in log.read(end).splitlines(keepends=True):
        if (decoded := _decode_row(line)) is None:
            continue
        record, at = decoded
        if record["kind"] != "state" and at >= cutoff:
            kept.append(line)
    return kept


def _role_versions() -> list[list[int] | None]:
    journal = accounts.roles_history_file()
    paths = (journal, journal.with_name(f".{journal.name}.workers"),
             *(moves._group_stop_path(group) for group in role_map.CLAUDE_GROUPS))  # pyright: ignore[reportPrivateUsage]
    versions: list[list[int] | None] = []
    for path in paths:
        try:
            info = path.stat()
        except FileNotFoundError:
            versions.append(None)
        else:
            versions.append([info.st_ino, info.st_size, info.st_mtime_ns])
    return versions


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


def _role_events(changes: list[_RoleChange], known: dict[str, str], saved: dict[str, str],
                 saved_at: datetime | None, now: datetime, cutoff: datetime) -> list[_RolesRecord]:
    selected: dict[str, str] = {}
    events: list[_RolesRecord] = []
    snapshot_pending = saved_at is not None
    for change in changes:
        if change.at > now:
            break
        if snapshot_pending and saved_at is not None and saved_at < change.at:
            selected = saved.copy()
            snapshot_pending = False
        entry = change.selection
        role = entry.role
        if change.restoration is None and isinstance(entry.source, NumberedAccountLabel):
            source = entry.source.label
            if _effective_roles(selected).get(role) != source:
                selected[role] = source
        elif change.restoration is not None:
            selected[role] = entry.account.label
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
        after = _effective_roles(selected)
        changed = [role for role in sorted(before.keys() | after.keys()) if before.get(role) != after.get(role)]
        affected = dict.fromkeys(label for roles in (before, after) for role in changed
                                 if (label := roles.get(role)) is not None)
        for label in affected:
            roles = sorted(role for role, account in after.items() if account == label)
            events.append(_RolesRecord(kind="roles", at=at, account=label, roles=roles))
    return events


def _weekly_events(label: str, old: _WeeklyValue | None, current: _WeeklyValue,
                   cutoff: datetime) -> list[_EmptyRecord | _ResetRecord]:
    at = datetime.fromisoformat(current["at"])
    left = current["left"]
    old_reset = _time(old["reset"]) if old is not None else None
    reset = _time(current["reset"])
    boundary = old_reset if old_reset is not None and old_reset <= at and reset is not None and reset > old_reset else None
    events: list[_EmptyRecord | _ResetRecord] = []
    if boundary is not None or (old is not None and left - old["left"] >= 1):
        event_at = boundary if boundary is not None else at
        if event_at >= cutoff:
            events.append(_ResetRecord(kind="reset", at=_utc(event_at), account=label))
    if left == 0 and (old is None or old["left"] != 0 or boundary is not None):
        events.append(_EmptyRecord(kind="empty", at=current["at"], account=label))
    return events


def _weekly_value(row: accounts.StatusRow, cutoff: datetime, now: datetime) -> _WeeklyValue | None:
    weekly = row.weekly_observation
    if weekly is None or not cutoff <= weekly.reading.at <= now:
        return None
    left = _percent(100 - weekly.reading.used_percent)
    if left is None:
        return None
    return _WeeklyValue(at=_utc(weekly.reading.at), left=left,
                        reset=_stamp(weekly.reset if isinstance(weekly.reset, datetime) else None))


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


def _update(saved: _StateRecord | None, reading: accounts.StatusReading, now: datetime,
            retention_days: int, settings: conf.ConfigRead) -> tuple[list[_LogRecord], _StateRecord]:
    cutoff = now - timedelta(days=retention_days)
    cutoff_stamp = _utc(cutoff)
    previous = saved["accounts"] if saved is not None else {}
    states = {label: state for label, state in previous.items() if state["hour"] >= cutoff_stamp}
    role_entries = ({key: at for key, at in saved["role_entries"].items() if at >= cutoff_stamp}
                    if saved is not None else {})
    saved_roles = saved["explicit_roles"] if saved is not None else {}
    explicit = reading.explicit_role_assignments if reading.explicit_role_assignments is not None else saved_roles
    lines: list[_LogRecord] = []
    versions = _role_versions()
    if saved is None or versions != saved["role_versions"]:
        changes = _role_changes(role_entries)
        saved_at = datetime.fromisoformat(saved["at"]) if saved is not None else None
        lines.extend(_role_events(changes, role_entries, saved_roles, saved_at, now, cutoff))
        if changes and changes[-1].at > now:
            versions = []
    hour = now.replace(minute=0, second=0, microsecond=0).isoformat()
    due = [row for row in reading.rows if row.label not in states or states[row.label]["hour"] < hour]
    if due:
        arrivals = accounts.read_role_arrivals(moves.read_move_progress(recover=False), now, account_config=settings)
        inputs = accounts.read_account_usage_rate_inputs(due, now, account_config=settings, role_arrivals=arrivals)
        lines.extend(_forecasts(due, now, inputs, settings))
    for row in reading.rows:
        last = previous.get(row.label)
        old = last["weekly"] if last is not None else None
        current = _weekly_value(row, cutoff, now)
        if current is not None and (old is None or current["at"] > old["at"]):
            lines.extend(_weekly_events(row.label, old, current, cutoff))
        else:
            current = old
        states[row.label] = _AccountState(hour=hour, weekly=current)
    state = _StateRecord(kind="state", at=saved["at"] if saved is not None else _utc(now),
                         trimmed_on=now.date().isoformat(), retention_days=retention_days,
                         accounts=states, role_entries=role_entries, explicit_roles=explicit, role_versions=versions)
    if lines or state != saved:
        state["at"] = _utc(now)
    return lines, state


def _encode(records: list[_LogRecord]) -> bytes:
    return "".join(json.dumps(record, sort_keys=True) + "\n" for record in records).encode("utf-8")


def _sample(path: Path, reading: accounts.StatusReading, settings: conf.ConfigRead) -> None:
    now = reading.checked_at.astimezone(timezone.utc)
    retention_days = settings.whole("forecast_log.retention_days")
    try:
        log = path.open("r+b", buffering=0)
    except FileNotFoundError:
        lines, state = _update(None, reading, now, retention_days, settings)
        atomic_file.write_locked_atomic(path, _encode([*lines, state]), mode=0o600)
        return
    with log:
        saved, end = _last_state(log)
        if saved is not None and now < datetime.fromisoformat(saved["at"]):
            return
        lines, state = _update(saved, reading, now, retention_days, settings)
        if (saved is None or saved["trimmed_on"] != state["trimmed_on"]
                or saved["retention_days"] != retention_days):
            kept = _retained_rows(log, end, now - timedelta(days=retention_days))
            content = b"".join([*kept, _encode([*lines, state])])
            atomic_file.write_locked_atomic(path, content, mode=0o600)
            return
        # The state row marks the end of a complete append.
        if log.seek(0, os.SEEK_END) != end:
            _ = log.truncate(end)
            _ = log.seek(end)
        if lines or state != saved:
            payload = _encode([*lines, state])
            try:
                if log.write(payload) != len(payload):
                    raise OSError("Incomplete forecast log write.")
                os.fsync(log.fileno())
            except OSError:
                _ = log.truncate(end)
                raise


def sample(reading: accounts.StatusReading) -> None:
    """Update the log from the status that the notes job already read."""
    path = log_path()
    if not reading.rows and not reading.explicit_role_assignments and not path.exists():
        return
    path.parent.mkdir(parents=True, exist_ok=True)
    account_config = accounts.read_account_settings()
    limit = waits.read(waits.WaitKind.LOCK)
    timing = build_folder_lock.ProbeTiming(limit.seconds, file_lock.LOCK_RETRY_SECONDS)
    # Lock the directory to keep the lock during file replacement.
    descriptor = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
    try:
        if not build_folder_lock.take_lock(descriptor, fcntl.LOCK_EX, timing):
            raise TimeoutError(limit.limit_message("the forecast log directory lock"))
        _sample(path, reading, account_config)
    finally:
        os.close(descriptor)
