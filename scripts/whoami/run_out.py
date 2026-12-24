"""Weekly usage rates and credit use from saved account readings."""

from __future__ import annotations

import json
import math
import os
import stat
from bisect import bisect_left
from collections.abc import Callable, Iterable, Iterator, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from enum import Enum, auto
from functools import cache
from pathlib import Path
from typing import TYPE_CHECKING, TypedDict, TypeGuard, cast


from scripts.lib import atomic_file, conf
from scripts.lib.conf import UseConfiguredValue
from scripts.whoami.note_file import NoResetKnown, NumberedAccountLabel, canonical_label

if TYPE_CHECKING:
    from scripts.whoami.agent_accounts import ClaudeCreditAmount

STATE = Path.home() / ".local/state/agent-notes"
READINGS_LOG = STATE / "readings.jsonl"
MAX_GAP = timedelta(minutes=15)


@dataclass(frozen=True, order=True)
class Reading:
    at: datetime
    used_percent: float


@dataclass(frozen=True)
class FableReading:
    reading: Reading
    reset: datetime | NoResetKnown


@dataclass(frozen=True, order=True)
class CreditReading:
    at: datetime
    credits: float


class ClaudeCreditSpend(TypedDict):
    limit_usd: float
    spent_usd: float


@dataclass(frozen=True)
class NoClaudeCreditSpend:
    """The reading lacks a numeric credit limit or spend."""


def claude_credit_spend(limit: object, spent: object) -> ClaudeCreditSpend | NoClaudeCreditSpend:
    if _numeric(limit) and _numeric(spent) and limit >= 0 and spent >= 0:
        return ClaudeCreditSpend(limit_usd=limit, spent_usd=spent)
    return NoClaudeCreditSpend()


@dataclass(frozen=True)
class ClaudeSpendReading:
    at: datetime
    spend: ClaudeCreditSpend

    def remaining_limit(self) -> CreditReading:
        return CreditReading(self.at, max(0, self.spend["limit_usd"] - self.spend["spent_usd"]))


@dataclass(frozen=True)
class CreditsUsed:
    used: float
    observed_from: datetime
    observed_to: datetime


@dataclass(frozen=True)
class NoCreditReading:
    """No numeric credit observation exists for this account by the cutoff."""


@dataclass(frozen=True)
class UnlimitedCreditBalance:
    """The provider reports that the credit balance has no limit."""


@dataclass(frozen=True)
class CreditBalanceUnavailable:
    """The forecast has no current balance from the provider."""


CurrentCreditBalance = CreditReading | UnlimitedCreditBalance | CreditBalanceUnavailable


@dataclass(frozen=True)
class UsageUnknown:
    reason: str


@dataclass(frozen=True)
class AccountReadingHistory:
    weekly: dict[str, list[Reading]]
    credits: dict[str, list[CreditReading]]
    claude_spend: dict[str, list[ClaudeSpendReading]] = field(default_factory=dict)
    fable: dict[str, list[FableReading]] = field(default_factory=dict)


def _aware_time(value: object) -> datetime | NoResetKnown:
    if isinstance(value, str):
        try:
            reset = datetime.fromisoformat(value)
        except ValueError:
            return NoResetKnown()
        if reset.tzinfo is not None:
            return reset
    return NoResetKnown()


def read_account_history(path: Path) -> AccountReadingHistory:
    """Read weekly usage, Fable usage and credit balances from the same log."""
    try:
        with path.open(encoding="utf-8") as stream:
            info = os.fstat(stream.fileno())
            if path != READINGS_LOG or not stat.S_ISREG(info.st_mode):
                return _decode_readings(stream.read().splitlines())
            stamp = _history_stamp(info)
            cache_path = path.with_suffix(".history-v1.json")
            history = _read_history_cache(cache_path, stamp)
            if history is not None:
                return history
            history = _decode_readings(stream.read().splitlines())
            if stamp == _history_stamp(os.fstat(stream.fileno())):
                _save_history_cache(cache_path, stamp, history)
            return history
    except (OSError, UnicodeError):
        return AccountReadingHistory({}, {})


def _history_stamp(info: os.stat_result) -> list[int]:
    return [info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns]


def page_history_start(at: datetime, lookback: timedelta, last_rise_reach: timedelta) -> datetime:
    """Include the source window before a recent move and the span before a rise."""
    return at - max(2 * lookback, last_rise_reach) - MAX_GAP


def _page_history_path(path: Path) -> Path:
    return path.with_suffix(".page-history-v1")


def read_page_history(path: Path, since: datetime) -> AccountReadingHistory:
    """Use the writer's snapshot if it still covers the requested window."""
    try:
        snapshot = _page_history_path(path)
        if snapshot.is_file():
            with snapshot.open("rb") as stream:
                header = stream.readline(256)
                start_text, separator, source_text = header.partition(b" ")
                if separator and header.endswith(b"\n"):
                    start = _aware_time(start_text.decode("ascii"))
                    stamp = cast(object, json.loads(source_text))
                    if isinstance(start, datetime) and start <= since and stamp == _history_stamp(path.stat()):
                        return _decode_history_cache(cast(dict[str, object], json.load(stream)))
    except (AttributeError, KeyError, OSError, RecursionError, TypeError, ValueError):
        pass
    return AccountReadingHistory({}, {})


def _page_series[T](rows: list[T], since: datetime, *, at: Callable[[T], datetime],
                    plateau: Callable[[T], float] | None = None) -> list[T]:
    """Keep the previous time group and the start of the unchanged quota."""
    previous = bisect_left(rows, since, key=at) - 1
    start = bisect_left(rows, at(rows[previous]), hi=previous, key=at) if previous >= 0 else 0
    kept: list[T] = []
    for row in rows[start:]:
        if not kept or row != kept[-1]:
            kept.append(row)
    if previous >= 0 and plateau is not None:
        first = previous
        used = plateau(rows[previous])
        while first > 0 and plateau(rows[first - 1]) == used:
            first -= 1
        if at(rows[first]) < at(rows[previous]):
            kept.insert(0, rows[first])
    return kept


def _page_fable_series(rows: list[FableReading], since: datetime) -> list[FableReading]:
    by_reset: dict[datetime, list[FableReading]] = {}
    for row in rows:
        if isinstance(row.reset, datetime) and row.reset >= since and row.reset - WEEK <= row.reading.at:
            by_reset.setdefault(row.reset, []).append(row)
    return [entry for series in by_reset.values() for entry in _page_series(
        series, since, at=lambda row: row.reading.at, plateau=lambda row: row.reading.used_percent)]


def publish_page_history(path: Path, source: os.stat_result, records: Iterable[Mapping[str, object]],
                         at: datetime, *, account_config: conf.ConfigRead) -> None:
    """Save the recent history from the records in the new log."""
    since = page_history_start(at, timedelta(minutes=account_config.whole("rate.lookback_minutes")),
                               timedelta(minutes=account_config.whole("rate.last_rise_reach_minutes")))
    full = _decode_reading_records(records)
    history = AccountReadingHistory(
        {label: _page_series(rows, since, at=lambda row: row.at, plateau=lambda row: row.used_percent)
         for label, rows in full.weekly.items()},
        {label: _page_series(rows, since, at=lambda row: row.at) for label, rows in full.credits.items()},
        {label: _page_series(sorted(rows, key=lambda row: row.at), since, at=lambda row: row.at)
         for label, rows in full.claude_spend.items()},
        {label: _page_fable_series(rows, since) for label, rows in full.fable.items()},
    )
    stamp = json.dumps(_history_stamp(source), separators=(",", ":"))
    document = json.dumps(_history_document(history), separators=(",", ":"))
    atomic_file.write_text_atomic(_page_history_path(path), f"{since.isoformat()} {stamp}\n{document}\n", new_file_mode=0o600)


def _read_history_cache(path: Path, stamp: list[int]) -> AccountReadingHistory | None:
    try:
        saved = cast(dict[str, object], json.loads(path.read_bytes()))
        if saved["source"] != stamp:
            return None
        return _decode_history_cache(saved)
    except (AttributeError, KeyError, OSError, RecursionError, TypeError, ValueError):
        return None


def _decode_history_cache(saved: Mapping[str, object]) -> AccountReadingHistory:
    at = cache(datetime.fromisoformat)
    weekly = cast(dict[str, list[tuple[str, float]]], saved["weekly"])
    credits = cast(dict[str, list[tuple[str, float]]], saved["credits"])
    spend = cast(dict[str, list[tuple[str, float, float]]], saved["spend"])
    fable = cast(dict[str, list[tuple[str, float, str | None]]], saved["fable"])
    reset = cache(_aware_time)
    return AccountReadingHistory(
        {label: [Reading(at(time), value) for time, value in rows] for label, rows in weekly.items()},
        {label: [CreditReading(at(time), value) for time, value in rows] for label, rows in credits.items()},
        {label: [ClaudeSpendReading(at(time), ClaudeCreditSpend(limit_usd=limit, spent_usd=spent))
                 for time, limit, spent in rows] for label, rows in spend.items()},
        {label: [FableReading(Reading(at(time), value), reset(resets_at)) for time, value, resets_at in rows]
         for label, rows in fable.items()},
    )


def _history_document(history: AccountReadingHistory) -> dict[str, object]:
    iso = cache(datetime.isoformat)
    return {
        "weekly": {label: [(iso(row.at), row.used_percent) for row in rows] for label, rows in history.weekly.items()},
        "credits": {label: [(iso(row.at), row.credits) for row in rows] for label, rows in history.credits.items()},
        "spend": {label: [(iso(row.at), row.spend["limit_usd"], row.spend["spent_usd"]) for row in rows]
                  for label, rows in history.claude_spend.items()},
        "fable": {label: [(iso(row.reading.at), row.reading.used_percent,
                           iso(row.reset) if isinstance(row.reset, datetime) else None) for row in rows]
                  for label, rows in history.fable.items()},
    }


def _save_history_cache(path: Path, stamp: list[int], history: AccountReadingHistory) -> None:
    try:
        document = json.dumps({"source": stamp, **_history_document(history)}, separators=(",", ":"))
        atomic_file.write_text_atomic(path, document, new_file_mode=0o600)
    except OSError:
        pass


def _decode_readings(lines: Iterable[str]) -> AccountReadingHistory:
    def records() -> Iterator[dict[str, object]]:
        for line in lines:
            try:
                item = cast(object, json.loads(line))
            except (ValueError, TypeError):
                continue
            if isinstance(item, dict):
                yield cast(dict[str, object], item)

    return _decode_reading_records(records())


def _decode_reading_records(records: Iterable[Mapping[str, object]]) -> AccountReadingHistory:
    weekly: dict[str, list[Reading]] = {}
    credits: dict[str, list[CreditReading]] = {}
    claude_spend: dict[str, list[ClaudeSpendReading]] = {}
    fable: dict[str, list[FableReading]] = {}
    account_label = cache(canonical_label)
    reading_time = cache(datetime.fromisoformat)
    fable_reset = cache(_aware_time)
    for value in records:
        try:
            account_text, at_text = value.get("account"), value.get("at")
            if not isinstance(account_text, str) or not isinstance(at_text, str):
                continue
            at = reading_time(at_text)
            if at.tzinfo is None:
                continue
            account = account_label(account_text)
            remaining = value.get("remaining")
            fable_remaining = value.get("fable_remaining")
            balance = value.get("credits")
            if _numeric(remaining):
                weekly.setdefault(account, []).append(Reading(at, 100 - remaining))
            if _numeric(fable_remaining) and 0 <= fable_remaining <= 100:
                reset = value.get("fable_reset")
                fable.setdefault(account, []).append(FableReading(Reading(at, 100 - fable_remaining),
                    fable_reset(reset if isinstance(reset, str) else None)))
            if _numeric(balance) and balance >= 0:
                credits.setdefault(account, []).append(CreditReading(at, balance))
            if "claude_spend" in value:
                spend = decode_claude_spend(value["claude_spend"])
                if not isinstance(spend, NoClaudeCreditSpend):
                    claude_spend.setdefault(account, []).append(ClaudeSpendReading(at, spend))
        except (ValueError, TypeError):
            continue
    return AccountReadingHistory({account: sorted(found) for account, found in weekly.items()},
                                 {account: sorted(found) for account, found in credits.items()}, claude_spend,
                                 fable={account: sorted(found, key=lambda entry: entry.reading.at)
                                        for account, found in fable.items()})


def decode_claude_spend(value: object) -> ClaudeCreditSpend | NoClaudeCreditSpend:
    if not isinstance(value, dict):
        return NoClaudeCreditSpend()
    fields = cast(dict[str, object], value)
    return claude_credit_spend(fields.get("limit_usd"), fields.get("spent_usd"))


def _numeric(value: object) -> TypeGuard[int | float]:
    try:
        return not isinstance(value, bool) and isinstance(value, (int, float)) and math.isfinite(value)
    except OverflowError:
        return False


def read_readings(path: Path) -> dict[str, list[Reading]]:
    """Each account's readings in time order; a line that does not parse is skipped."""
    return read_account_history(path).weekly


def read_credit_readings(path: Path) -> dict[str, list[CreditReading]]:
    return read_account_history(path).credits


def credits_used(readings: dict[str, list[CreditReading]], label: str, *,
                 since: datetime, until: datetime) -> CreditsUsed | NoCreditReading | UsageUnknown:
    available = sorted(item for item in readings.get(canonical_label(label), []) if item.at <= until)
    if not available:
        return NoCreditReading()
    before = [item for item in available if item.at <= since]
    start = before[-1] if before else available[0]
    observed = [item for item in available if item.at >= start.at]
    newest = observed[-1]
    if newest.at < until - timedelta(minutes=10):
        return UsageUnknown("the newest credit reading is older than 10 minutes")
    if newest.at - max(start.at, since) < timedelta(minutes=30):
        return UsageUnknown("credit observations cover less than 30 minutes of the hour")
    used = sum(max(0, old.credits - new.credits) for old, new in zip(observed, observed[1:]))
    return CreditsUsed(used, start.at, newest.at)


@dataclass(frozen=True)
class UsageRate:
    points_per_hour: float


@dataclass(frozen=True)
class NoUsageRate:
    """The readings do not support a positive usage rate."""


@dataclass(frozen=True)
class ObservedUsage:
    """The usage rise and duration of the spans that count."""

    used: float
    duration: timedelta
    first_reading_at: datetime
    last_reading_at: datetime

    @property
    def per_hour(self) -> float:
        return self.used * 3600 / self.duration.total_seconds()


@dataclass(frozen=True)
class ExcludedUsageSpan:
    """This span contributes neither usage nor duration to the rate."""


def _weekly_spend(before: Reading, after: Reading) -> float | ExcludedUsageSpan:
    if (before.used_percent >= 100 or after.used_percent < before.used_percent
            or before.used_percent == after.used_percent == 0):
        return ExcludedUsageSpan()
    return after.used_percent - before.used_percent


def _credit_spend(before: CreditReading, after: CreditReading) -> float | ExcludedUsageSpan:
    if before.credits <= 0 or after.credits > before.credits:
        return ExcludedUsageSpan()
    return before.credits - after.credits


def _observed_usage[T: (Reading, CreditReading)](
    readings: list[T], cutoff: datetime, spend: Callable[[T, T], float | ExcludedUsageSpan],
) -> ObservedUsage | NoUsageRate:
    used = 0.0
    duration = timedelta()
    first_reading_at = last_reading_at = cutoff
    for before, after in zip(readings, readings[1:]):
        span = after.at - before.at
        if span > MAX_GAP:
            continue
        amount = spend(before, after)
        if isinstance(amount, ExcludedUsageSpan):
            continue
        observed = after.at - max(before.at, cutoff)
        used += amount * (observed / span)
        if not duration:
            first_reading_at = before.at
        duration += observed
        last_reading_at = after.at
    if not duration or not math.isfinite(used):
        return NoUsageRate()
    return ObservedUsage(used, duration, first_reading_at, last_reading_at)


def _whole_window_usage[T: (Reading, CreditReading)](
    readings: list[T], now: datetime, lookback: timedelta, spend: Callable[[T, T], float | ExcludedUsageSpan],
) -> ObservedUsage | NoUsageRate:
    cutoff = now - lookback
    start_reading: T | None = None
    by_time: dict[datetime, T] = {}
    for reading in readings:
        if reading.at <= cutoff:
            if start_reading is None or reading.at >= start_reading.at:
                start_reading = reading
        elif reading.at <= now:
            by_time[reading.at] = reading
    if start_reading is None:
        return NoUsageRate()

    recent = [start_reading, *sorted(by_time.values())]
    if now - recent[-1].at > MAX_GAP:
        return NoUsageRate()
    usage = _observed_usage(recent, cutoff, spend)
    return usage if isinstance(usage, ObservedUsage) and usage.used > 0 else NoUsageRate()


def hourly_usage_rate(readings: list[Reading], now: datetime, *,
                      account_config: conf.ConfigRead | UseConfiguredValue = UseConfiguredValue.CURRENT
                      ) -> UsageRate | NoUsageRate:
    """Divide the usage rise by the observed hours in the lookback window."""
    if isinstance(account_config, UseConfiguredValue):
        account_config = conf.read("accounts")
    lookback = timedelta(minutes=account_config.whole("rate.lookback_minutes"))
    usage = _whole_window_usage(readings, now, lookback, _weekly_spend)
    return UsageRate(usage.per_hour) if isinstance(usage, ObservedUsage) else usage


@dataclass(frozen=True)
class CreditUsageRate:
    usage: ObservedUsage

    @property
    def credits_per_hour(self) -> float:
        return self.usage.per_hour


def hourly_credit_rate(readings: list[CreditReading], now: datetime, *, lookback: timedelta) -> CreditUsageRate | NoUsageRate:
    """Apply the weekly lookback and gap rules to credit balances."""
    usage = _whole_window_usage(readings, now, lookback, _credit_spend)
    return CreditUsageRate(usage) if isinstance(usage, ObservedUsage) else usage


@dataclass(frozen=True)
class UnknownMoveSource:
    """The records do not identify the account that the role left."""


@dataclass(frozen=True)
class RoleArrival:
    role: str
    source: NumberedAccountLabel | UnknownMoveSource
    destination: NumberedAccountLabel
    at: datetime
    restart_until: datetime | None = None


@dataclass(frozen=True)
class LastKnownRoleRate:
    role: str
    account: NumberedAccountLabel
    points_per_hour: float
    until: datetime


@dataclass(frozen=True)
class WholeWindowRate:
    usage: ObservedUsage

    @property
    def points_per_hour(self) -> float:
        return self.usage.per_hour


@dataclass(frozen=True)
class LastStepRate:
    """The rise since the last whole point step, when the last hour holds no rise."""

    usage: ObservedUsage

    @property
    def points_per_hour(self) -> float:
        return self.usage.per_hour


@dataclass(frozen=True)
class LastKnownRate:
    sources: tuple[LastKnownRoleRate, ...]

    @property
    def points_per_hour(self) -> float:
        return sum(source.points_per_hour for source in self.sources)


@dataclass(frozen=True)
class PartialWindowRate:
    since: datetime
    usage: ObservedUsage
    lookback: timedelta
    prior: LastKnownRate | NoUsageRate

    @property
    def points_per_hour(self) -> float:
        measured = self.usage.per_hour
        if isinstance(self.prior, NoUsageRate):
            return measured
        covered = self.usage.duration / self.lookback
        return covered * measured + (1 - covered) * self.prior.points_per_hour


PageUsageRate = WholeWindowRate | LastStepRate | PartialWindowRate | LastKnownRate | NoUsageRate
WEEK = timedelta(weeks=1)


@dataclass(frozen=True)
class WeeklyReadingUnavailable:
    """The account status has no weekly balance with a time."""


def is_current_weekly_reading(current: Reading | WeeklyReadingUnavailable, now: datetime,
                              reset: datetime | NoResetKnown) -> TypeGuard[Reading]:
    return (isinstance(current, Reading) and now - MAX_GAP <= current.at <= now
            and 0 <= current.used_percent <= 100
            and (isinstance(reset, NoResetKnown) or reset - WEEK <= current.at and now < reset))


def _partial_window_usage(readings: Iterable[Reading], since: datetime, now: datetime) -> ObservedUsage | NoUsageRate:
    recent = {reading.at: reading for reading in readings
              if since <= reading.at <= now and 0 <= reading.used_percent <= 100}
    return _observed_usage(sorted(recent.values()), since, _weekly_spend)


def _rate_before_move(arrival: RoleArrival, histories: Mapping[str, list[Reading]],
                      lookback: timedelta) -> LastKnownRoleRate | NoUsageRate:
    source = arrival.source
    if not isinstance(source, NumberedAccountLabel) or source.tool != arrival.destination.tool:
        return NoUsageRate()
    readings = histories.get(source.label, [])
    usage = _whole_window_usage(readings, arrival.at, lookback, _weekly_spend)
    if isinstance(usage, NoUsageRate):
        return NoUsageRate()
    return LastKnownRoleRate(arrival.role, source, usage.per_hour, arrival.at)


def _last_step_usage(readings: list[Reading], now: datetime, lookback: timedelta,
                     reach: timedelta) -> ObservedUsage | NoUsageRate:
    """Measure from the reading before the last rise, when that rise is older than the lookback window.

    Weekly readings rise in whole points, so a slow account can hold no rise for a full hour.
    The search stops at a reading gap, a weekly reset or the reach, so an idle account keeps no rate.
    """
    by_time = {reading.at: reading for reading in readings if reading.at <= now}
    ordered = sorted(by_time.values())
    if not ordered or now - ordered[-1].at > MAX_GAP:
        return NoUsageRate()
    for index in range(len(ordered) - 1, 0, -1):
        before, after = ordered[index - 1], ordered[index]
        if after.at - before.at > MAX_GAP or after.at < now - reach:
            return NoUsageRate()
        amount = _weekly_spend(before, after)
        if isinstance(amount, ExcludedUsageSpan):
            return NoUsageRate()
        if amount > 0:
            if after.at > now - lookback:
                return NoUsageRate()
            usage = _observed_usage(ordered[index - 1:], before.at, _weekly_spend)
            return usage if isinstance(usage, ObservedUsage) and usage.used > 0 else NoUsageRate()
    return NoUsageRate()


def observed_quota_rate(stored: Sequence[Reading], current: Reading, now: datetime, *,
                        lookback: timedelta, last_rise_reach: timedelta) -> WholeWindowRate | LastStepRate | NoUsageRate:
    """Measure usage during the lookback or since the last rise."""
    readings = [reading for reading in stored if reading.at < current.at] + [current]
    usage = _whole_window_usage(readings, now, lookback, _weekly_spend)
    if isinstance(usage, ObservedUsage):
        return WholeWindowRate(usage)
    step = _last_step_usage(readings, now, lookback, last_rise_reach)
    return LastStepRate(step) if isinstance(step, ObservedUsage) else usage


def page_usage_rate(label: str, current: Reading | WeeklyReadingUnavailable, now: datetime, *, lookback: timedelta,
                    last_rise_reach: timedelta, histories: Mapping[str, list[Reading]], current_reset: datetime | NoResetKnown,
                    arrivals: Sequence[RoleArrival], departure: datetime | None = None) -> PageUsageRate:
    """Estimate the page rate from this account and the roles that moved onto it."""
    cutoff = now - lookback
    recent = [arrival for arrival in arrivals if arrival.at <= now and cutoff < (arrival.restart_until or arrival.at)]
    stored = histories.get(label, [])
    if departure is not None and cutoff < departure <= now and all(move.at <= departure for move in recent):
        if not is_current_weekly_reading(current, now, current_reset) or current.at <= departure:
            return NoUsageRate()
        readings = [reading for reading in stored if departure < reading.at < current.at]
        readings.append(current)
        usage = _partial_window_usage(readings, departure, now)
        if isinstance(usage, ObservedUsage) and usage.used > 0:
            return PartialWindowRate(departure, usage, lookback, NoUsageRate())
        return NoUsageRate()

    sources = tuple(rate for arrival in recent
                    if isinstance(rate := _rate_before_move(arrival, histories, lookback), LastKnownRoleRate))
    prior = LastKnownRate(sources) if sources else NoUsageRate()
    if not recent:
        if not is_current_weekly_reading(current, now, current_reset):
            return prior
        return observed_quota_rate(stored, current, now, lookback=lookback, last_rise_reach=last_rise_reach)

    since = max(arrival.restart_until or arrival.at for arrival in recent)
    readings = [*stored, current] if isinstance(current, Reading) else stored
    partial = _partial_window_usage(readings, since, now)
    return PartialWindowRate(since, partial, lookback, prior) if isinstance(partial, ObservedUsage) else prior


# The estimate stays one tenth under the next whole reading, so it never shows that reading early.
ESTIMATE_STEP_LIMIT = 0.9


def estimated_weekly_left(readings: Sequence[Reading], current: Reading, points_per_hour: float,
                          now: datetime) -> float:
    """Estimate the percent left in a weekly quota between two whole readings.

    The estimate uses the quota's rate and starts at the last change.
    It stays above the next whole value.
    """
    changed = current.at
    for reading in reversed(readings):
        if reading.at > current.at:
            continue
        if reading.used_percent != current.used_percent:
            break
        changed = reading.at
    hours = max((now - changed).total_seconds() / 3600, 0.0)
    used = current.used_percent + min(max(points_per_hour, 0.0) * hours, ESTIMATE_STEP_LIMIT)
    return max(100 - used, 0.0) if current.used_percent < 100 else 0.0


@dataclass(frozen=True)
class RunOutAt:
    at: datetime


class RunOutWithoutTime(Enum):
    NO_USAGE_RATE = auto()
    NO_CURRENT_BALANCE = auto()
    ALREADY_EMPTY = auto()
    NO_CREDIT_BALANCE = auto()
    UNLIMITED_CREDITS = auto()
    CREDITS_EMPTY = auto()
    BEYOND_CALENDAR = auto()


RunOut = RunOutAt | RunOutWithoutTime


def _run_out_at(balance: float, per_hour: float, now: datetime) -> RunOut:
    if not math.isfinite(per_hour) or per_hour <= 0:
        return RunOutWithoutTime.NO_USAGE_RATE
    try:
        return RunOutAt(now + timedelta(hours=balance / per_hour))
    except OverflowError:
        return RunOutWithoutTime.BEYOND_CALENDAR


def weekly_run_out(rate: PageUsageRate, reset: datetime | NoResetKnown,
                   current: Reading | WeeklyReadingUnavailable, now: datetime) -> RunOut:
    """Estimate when the weekly balance runs out at the displayed rate."""
    if not is_current_weekly_reading(current, now, reset):
        if isinstance(rate, NoUsageRate):
            return RunOutWithoutTime.NO_USAGE_RATE
        return RunOutWithoutTime.NO_CURRENT_BALANCE
    if current.used_percent == 100:
        return RunOutWithoutTime.ALREADY_EMPTY
    if isinstance(rate, NoUsageRate):
        return RunOutWithoutTime.NO_USAGE_RATE
    return _run_out_at(100 - current.used_percent, rate.points_per_hour, now)


def credit_run_out(rate: CreditUsageRate | NoUsageRate, balance: float, now: datetime) -> RunOut:
    """Estimate when the remaining credits reach zero."""
    if not math.isfinite(balance) or balance < 0:
        return RunOutWithoutTime.NO_CREDIT_BALANCE
    if balance == 0:
        return RunOutWithoutTime.CREDITS_EMPTY
    if isinstance(rate, NoUsageRate):
        return RunOutWithoutTime.NO_USAGE_RATE
    return _run_out_at(balance, rate.credits_per_hour, now)


@dataclass(frozen=True)
class CreditForecast:
    rate: CreditUsageRate | NoUsageRate
    empty: RunOut


def credit_forecast(history: list[CreditReading], current: CurrentCreditBalance,
                    now: datetime, *, lookback: timedelta) -> CreditForecast:
    """Use the current credit observation and saved history to forecast exhaustion."""
    if isinstance(current, CreditReading) and math.isfinite(current.credits) and current.credits >= 0:
        rate = hourly_credit_rate([*history, current], now, lookback=lookback)
        return CreditForecast(rate, credit_run_out(rate, current.credits, now))
    rate = hourly_credit_rate(history, now, lookback=lookback)
    empty = (RunOutWithoutTime.UNLIMITED_CREDITS if isinstance(current, UnlimitedCreditBalance)
             else RunOutWithoutTime.NO_CREDIT_BALANCE)
    return CreditForecast(rate, empty)


def claude_credit_run_out(history: list[ClaudeSpendReading], current: ClaudeSpendReading,
                         now: datetime, *, reported_balance: ClaudeCreditAmount,
                         lookback: timedelta, weekly_empty: datetime) -> RunOut:
    """Estimate when recent spending uses the available credit balance."""
    limit = current.spend["limit_usd"]
    earlier = [item for item in history if item.at < current.at]
    changed = max((item.at for item in earlier if item.spend["limit_usd"] != limit), default=None)
    current_limit_room = current.remaining_limit()
    available = (min(reported_balance, current_limit_room.credits)
                 if isinstance(reported_balance, (int, float)) else current_limit_room.credits)
    balances = [item.remaining_limit() for item in earlier if changed is None or item.at > changed]
    rate = hourly_credit_rate([*balances, current_limit_room], now, lookback=lookback)
    return credit_run_out(rate, available, max(now, weekly_empty))
