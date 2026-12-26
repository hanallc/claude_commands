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
    # Include settled bills on all dates. Include other days through the cutoff.
    # Keep estimates for days in the cutoff month, after the newest settled bill,
    # or with a bill so far. List the newest days first.
    days: tuple[ledger.DailySpend, ...]
    daily_limit: Decimal
    monthly_limit: Decimal
    outside_daily_limit_sources: frozenset[str] = frozenset()
    finished_gate_sources: frozenset[str] = frozenset()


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
    card: CardSpend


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
        return self.used + self.fixed + self.booked + self.outside

    def __add__(self, other: CardSpend) -> CardSpend:
        return CardSpend(self.used + other.used, self.fixed + other.fixed, self.hana_storage + other.hana_storage,
                         self.booked + other.booked, self.outside + other.outside)

    def rounded(self) -> CardSpend:
        """Round each amount to cents as shown on the card."""
        cent = Decimal('0.01')
        return CardSpend(self.used.quantize(cent), self.fixed.quantize(cent), self.hana_storage.quantize(cent),
                         self.booked.quantize(cent), self.outside.quantize(cent))

    def rounded_inside(self) -> tuple[Decimal, Decimal, Decimal]:
        """Return the rounded amounts that the card adds to its inside total."""
        card = self.rounded()
        return card.used, card.fixed, card.booked

    def total(self) -> Decimal:
        """Add the costs inside and outside the daily limit."""
        return self.used + self.fixed + self.booked + self.outside


@dataclass(frozen=True)
class ShownDay:
    """The amounts shown on the card for one UTC day."""
    day: str
    card: CardSpend


NO_CARD_SPEND = CardSpend(Decimal(0), Decimal(0), Decimal(0), Decimal(0), Decimal(0))


def _has_bill(day: ledger.DailySpend) -> bool:
    return day.source == 'AWS bill' or day.bill_so_far is not None


def day_card(day: ledger.DailySpend, *, bill_so_far: bool) -> CardSpend:
    """Split a day's spend. Add Cost Explorer fees to estimates."""
    bill = day.bill_so_far if bill_so_far else None
    total, machine = (bill.usd, bill.machine) if bill is not None else (day.usd, day.parts.machine)
    if bill is None and day.source != 'AWS bill':
        total += day.query_usd
    outside = min(day.outside_daily_limit.usd, machine)
    fixed = total - machine
    return CardSpend(machine - outside, fixed, min(day.parts.hana_storage, max(fixed, Decimal(0))), day.parts.booked,
                     outside + day.parts.booked_outside)


@dataclass(frozen=True)
class RunMachineCost:
    usd: Decimal = Decimal(0)
    runs: int = 0

    def __add__(self, other: RunMachineCost) -> RunMachineCost:
        return RunMachineCost(self.usd + other.usd, self.runs + other.runs)

    def per_run(self) -> Decimal:
        return self.usd / self.runs


def day_run_cost(day: ledger.DailySpend, spend: Spend, *, past: bool) -> RunMachineCost:
    """Use the machine cost for a past day and only finished gate runs for today."""
    if past:
        machine = day.bill_so_far.machine if day.bill_so_far is not None else day.parts.machine
        return RunMachineCost(machine, max(day.runs, day.outside_daily_limit.runs))
    midnight = int(datetime.combine(date.fromisoformat(day.day), time(), UTC).timestamp())
    # Exclude starts at midnight because they can continue a run from yesterday.
    finished = {charge.source for charge in day.intervals
                if charge.kind == 'instance' and charge.start > midnight and charge.source in spend.finished_gate_sources}
    cost = sum((charge.usd for charge in day.intervals
                if charge.kind == 'instance' and charge.source in finished), Decimal(0))
    return RunMachineCost(cost, len(finished))


def shown_day(day: ledger.DailySpend, today: date) -> ShownDay:
    """Use the bill so far for a past day when a read exists."""
    return ShownDay(day.day, day_card(day, bill_so_far=day.day < today.isoformat()).rounded())


def month_days(days: Sequence[ledger.DailySpend], today: date) -> tuple[ShownDay, ...]:
    """Return the shown days of the current UTC month, oldest first."""
    month = today.isoformat()[:7]
    return tuple(sorted((shown_day(day, today) for day in days if day.day.startswith(month)), key=lambda day: day.day))


def _sum_day_cards(days: Sequence[ShownDay]) -> CardSpend:
    return sum((day.card for day in days), NO_CARD_SPEND)


def month_card(days: Sequence[ledger.DailySpend], today: date) -> CardSpend:
    """Add the shown amounts of each day card in the current UTC month."""
    return _sum_day_cards(month_days(days, today))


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


def _spend_settings(settings: aws_config.SpendingSettings | aws_config.MeasurementUnavailable,
                    snapshot: measurement.AwsMeasurement | aws_config.MeasurementUnavailable
                    ) -> aws_config.SpendingSettings | aws_config.MeasurementUnavailable:
    if isinstance(snapshot, aws_config.MeasurementUnavailable):
        return snapshot
    if isinstance(snapshot.costs, ledger.CostEvidenceUnavailable):
        return aws_config.MeasurementUnavailable(snapshot.costs.reason)
    return settings


def spend_from(inputs: measurement.MeasurementInputs, snapshot: measurement.AwsMeasurement | aws_config.MeasurementUnavailable,
               directory: Path, instant: int, last_day: str, *, journal: ledger.GateLaunchHistory | None = None
               ) -> Spend | aws_config.MeasurementUnavailable:
    """The shown spend days from measurement inputs that the caller already read."""
    settings = _spend_settings(inputs.settings, snapshot)
    if isinstance(settings, aws_config.MeasurementUnavailable):
        return settings
    spends = ledger.CostLedger(directory).spend_days(settings, instant, journal=journal)
    newest_bill_day = max((spend.day for spend in spends if spend.source == 'AWS bill'), default='')
    month_start = last_day[:7] + '-01'
    days = sorted((spend for spend in spends if spend.source == 'AWS bill'
                   or (spend.day <= last_day
                       and (spend.bill_so_far is not None or spend.day >= month_start or spend.day > newest_bill_day))),
                  key=lambda spend: spend.day, reverse=True)
    return Spend(tuple(days), settings.daily_limit_usd, settings.monthly_limit_usd,
                 ledger.outside_daily_limit_sources(inputs.state.gate_reservations),
                 ledger.finished_gate_sources(inputs.state.gate_reservations, instant))


def read_spend(settings_path: Path, directory: Path, instant: int, last_day: str) -> Spend | aws_config.MeasurementUnavailable:
    """Read the ledger and return the shown spend days through the last day."""
    try:
        inputs = measurement.read_inputs(aws_config.account_settings_path(), directory)
        snapshot = measurement.read_measurement(settings_path, directory, instant, inputs=inputs)
        return spend_from(inputs, snapshot, directory, instant, last_day)
    except (OSError, ValueError, ArithmeticError) as error:
        return aws_config.MeasurementUnavailable(str(error))


def month_spend(days: Sequence[ledger.DailySpend], today: date, pace_days: int) -> MonthSpend | None:
    """Calculate month to date and forecast from recent days with a bill."""
    today_key = today.isoformat()
    month = month_days(days, today)
    if not month:
        return None
    candidates = [(spend, amount) for spend in days if spend.day < today_key and _has_bill(spend)
                  if (amount := shown_day(spend, today).card.total()) > 0]
    billed = sorted(candidates, key=lambda entry: entry[0].day, reverse=True)[:pace_days]
    if not billed:
        return None
    billed_usd = sum((amount for _, amount in billed), Decimal(0))
    pace = billed_usd / len(billed)
    days_left = calendar.monthrange(today.year, today.month)[1] - today.day + 1
    base = sum((day.card.total() for day in month if day.day < today_key), Decimal(0))
    card = _sum_day_cards(month)
    to_date = card.total()
    forecast = max(base + pace * days_left, to_date)
    gates = sum((group.usd for spend, _ in billed for group in spend.groups
                 if group.group == ledger.SPEND_GROUPS[0]), Decimal(0))
    return MonthSpend(to_date, forecast, pace, len(billed), min(Decimal(1), gates / billed_usd), card)
