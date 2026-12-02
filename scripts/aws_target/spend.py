"""The AWS spend per day and per month from the local cost ledger, without an AWS call.

The buildlog report and the AWS page both read the spend here, so both show the same numbers.
"""
from __future__ import annotations

import calendar
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, date, datetime, time
from decimal import Decimal, InvalidOperation
from pathlib import Path
import subprocess

from scripts.aws_target import config as aws_config, ledger, measurement


@dataclass(frozen=True)
class Spend:
    # Every billed day, each estimate day of the month of the last day through the last day,
    # and each older estimate day after the newest bill; newest first.
    days: tuple[ledger.DailySpend, ...]
    daily_limit: Decimal
    monthly_limit: Decimal
    outside_daily_limit_sources: frozenset[str] = frozenset()


NO_SPEND = Spend((), Decimal(0), Decimal(0))


@dataclass(frozen=True)
class MonthSpend:
    to_date: Decimal
    forecast: Decimal
    # The average spend of the latest billed days.
    pace: Decimal
    billed_days: int
    # The 32-CPU gate compute share of the spend on those billed days.
    gate_share: Decimal


@dataclass(frozen=True)
class CardSpend:
    """One AWS page spend card (nate, List 1023): the cost inside the daily limit in parts, and the machine time outside it."""
    used: Decimal
    fixed: Decimal
    # A part of fixed.
    hana_storage: Decimal
    booked: Decimal
    outside: Decimal

    @property
    def inside_usd(self) -> Decimal:
        return sum((amount.quantize(Decimal('0.01')) for amount in (self.used, self.fixed, self.booked)), Decimal(0))

    @property
    def total_usd(self) -> Decimal:
        return self.inside_usd + self.outside.quantize(Decimal('0.01'))

    def __add__(self, other: CardSpend) -> CardSpend:
        return CardSpend(self.used + other.used, self.fixed + other.fixed, self.hana_storage + other.hana_storage,
                         self.booked + other.booked, self.outside + other.outside)


NO_CARD_SPEND = CardSpend(Decimal(0), Decimal(0), Decimal(0), Decimal(0), Decimal(0))


def day_card(day: ledger.DailySpend, *, bill_so_far: bool) -> CardSpend:
    """Split one day; with bill_so_far, a day whose bill has not settled shows that bill read, not the estimate."""
    total, machine = ((day.bill_so_far.usd, day.bill_so_far.machine) if bill_so_far and day.bill_so_far is not None
                      else (day.usd, day.parts.machine))
    outside = min(day.outside_daily_limit.usd, machine)
    fixed = total - machine
    return CardSpend(machine - outside, fixed, min(day.parts.hana_storage, max(fixed, Decimal(0))), day.parts.booked,
                     outside + day.parts.booked_outside)


def month_card(days: Sequence[ledger.DailySpend], today: date) -> CardSpend:
    """The sum of the day cards of the month of today."""
    return sum((day_card(day, bill_so_far=False) for day in days if day.day.startswith(f'{today:%Y-%m}')),
               NO_CARD_SPEND)


@dataclass(frozen=True)
class LimitChange:
    at: int
    old: Decimal
    new: Decimal


DAILY_LIMIT_KEY = 'daily_limit_usd'


def daily_limit_changes(settings_path: Path) -> tuple[LimitChange, ...]:
    """Read each daily limit change from the git history of the settings file, oldest first (List 1042)."""
    try:
        result = subprocess.run(['git', '-C', str(settings_path.parent), 'log', '--reverse', '--format=commit %at',
                                 '-p', '-U0', '--', settings_path.name], capture_output=True, text=True, timeout=10, check=False)
    except (OSError, subprocess.TimeoutExpired):
        return ()
    if result.returncode != 0:
        return ()
    return limit_changes(result.stdout)


def limit_changes(log: str) -> tuple[LimitChange, ...]:
    """Read the daily limit changes from `git log --format='commit %at' -p -U0` output."""
    changes: list[LimitChange] = []
    at, old = 0, None
    for line in log.splitlines():
        if line.startswith('commit '):
            at, old = int(line.removeprefix('commit ')), None
        elif line.startswith(f'-{DAILY_LIMIT_KEY}='):
            old = _limit_value(line)
        elif line.startswith(f'+{DAILY_LIMIT_KEY}=') and old is not None and (new := _limit_value(line)) is not None:
            changes.append(LimitChange(at, old, new))
    return tuple(changes)


def _limit_value(line: str) -> Decimal | None:
    try:
        return Decimal(line.partition('=')[2].strip())
    except InvalidOperation:
        return None


def highest_daily_limit(changes: Sequence[LimitChange], current: Decimal, day: str) -> Decimal:
    """The highest daily limit in force on one UTC day."""
    start = int(datetime.combine(date.fromisoformat(day), time(), UTC).timestamp())
    before = [change for change in changes if change.at <= start]
    after = [change for change in changes if start < change.at < start + 86400]
    at_start = before[-1].new if before else changes[0].old if changes else current
    return max([at_start, *(change.new for change in after)])


def spend_from(inputs: measurement.MeasurementInputs, snapshot: measurement.AwsMeasurement | aws_config.MeasurementUnavailable,
               directory: Path, instant: int, last_day: str) -> Spend | aws_config.MeasurementUnavailable:
    """The shown spend days from measurement inputs that the caller already read."""
    if isinstance(snapshot, aws_config.MeasurementUnavailable):
        return snapshot
    if isinstance(snapshot.costs, ledger.CostEvidenceUnavailable):
        return aws_config.MeasurementUnavailable(snapshot.costs.reason)
    if isinstance(inputs.settings, aws_config.MeasurementUnavailable):
        return inputs.settings
    spends = ledger.CostLedger(directory).spend_days(inputs.settings, instant)
    newest_bill_day = max((spend.day for spend in spends if spend.source == 'AWS bill'), default='')
    month_start = last_day[:7] + '-01'
    days = sorted((spend for spend in spends if spend.source == 'AWS bill'
                   or (spend.day <= last_day and (spend.day >= month_start or spend.day > newest_bill_day))),
                  key=lambda spend: spend.day, reverse=True)
    return Spend(tuple(days), inputs.settings.daily_limit_usd, inputs.settings.monthly_limit_usd,
                 ledger.outside_daily_limit_sources(inputs.state.gate_reservations))


def read_spend(settings_path: Path, directory: Path, instant: int, last_day: str) -> Spend | aws_config.MeasurementUnavailable:
    """Read the ledger and return the shown spend days through the last day."""
    try:
        inputs = measurement.read_inputs(aws_config.account_settings_path(), directory)
        snapshot = measurement.read_measurement(settings_path, directory, instant, inputs=inputs)
        return spend_from(inputs, snapshot, directory, instant, last_day)
    except (OSError, ValueError, ArithmeticError) as error:
        return aws_config.MeasurementUnavailable(str(error))


def month_spend(days: Sequence[ledger.DailySpend], today: date, pace_days: int) -> MonthSpend | None:
    """Month to date, and the month forecast from the average of the latest billed days."""
    month = [spend for spend in days if spend.day.startswith(f'{today:%Y-%m}')]
    billed = sorted((spend for spend in days if spend.source == 'AWS bill'), key=lambda spend: spend.day)[-pace_days:]
    billed_usd = sum((spend.usd for spend in billed), Decimal(0))
    if not month or not billed or billed_usd <= 0:
        return None
    pace = billed_usd / len(billed)
    days_left = calendar.monthrange(today.year, today.month)[1] - today.day + 1
    forecast = sum((spend.usd for spend in month if spend.day < today.isoformat()), Decimal(0)) + pace * days_left
    gates = sum((group.usd for spend in billed for group in spend.groups if group.group == ledger.SPEND_GROUPS[0]), Decimal(0))
    return MonthSpend(sum((spend.usd for spend in month), Decimal(0)), forecast, pace, len(billed), gates / billed_usd)
