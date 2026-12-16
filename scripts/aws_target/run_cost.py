"""Measure finished cloud gate runs and their billed cost by machine type and kind."""
from __future__ import annotations

from collections import Counter, defaultdict
from collections.abc import Iterable, Iterator, Mapping, Sequence
from copy import deepcopy
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime, timedelta
from decimal import Decimal, InvalidOperation
from enum import Enum
import json
from pathlib import Path
from statistics import median
import sys
from threading import local
from typing import Final, cast
from weakref import ReferenceType, ref

from scripts.aws_target import config, ledger
from scripts.aws_target.ledger import gate_vcpus as gate_vcpus
from scripts.aws_target.measurement import number
from scripts.lib import conf
from scripts.lib.build_steps import read_step_names

KINDS = ('gate', 'test-affected')
# The mode of a launch request written before launch rows recorded a mode.
NO_MODE = ''


@dataclass(frozen=True)
class GateLaunchVariant:
    region: str
    instance_type: str
    subnet_id: str
    zone: str


@dataclass(frozen=True)
class DeployedGateVariants:
    variants: tuple[GateLaunchVariant, ...]
    unsupported_types: tuple[str, ...]


def deployed_gate_variants(deployment: dict[str, object], types: tuple[str, ...]) -> DeployedGateVariants:
    """List each configured type that the stack allows in each deployed subnet."""
    allowed = cast(list[str], deployment['instance_types']) if 'instance_types' in deployment else types
    unsupported = tuple(size for size in types if size not in allowed)
    sizes = tuple(size for size in types if size in allowed)
    if not sizes:
        return DeployedGateVariants((), unsupported)
    variants = tuple(
        GateLaunchVariant(ledger.text(regional, 'region'), size, ledger.text(subnet, 'id'), ledger.text(subnet, 'zone'))
        for regional in ledger.rows(deployment, 'regions') for size in sizes for subnet in ledger.rows(regional, 'subnets')
    )
    return DeployedGateVariants(variants, unsupported)


def read_deployed_gate_variants(directory: Path, types: tuple[str, ...], home: str) -> tuple[GateLaunchVariant, ...]:
    """Read the local deployment. Return no variants if the deployment is unavailable."""
    try:
        deployment = ledger.mapping(cast(object, json.loads((directory / 'gate-deployment.json').read_text())))
        if 'regions' not in deployment:
            deployment = {**deployment, 'regions': [{**deployment, 'region': deployment.get('region', home)}]}
        return deployed_gate_variants(deployment, types).variants
    except (OSError, ValueError, TypeError):
        return ()


@dataclass(frozen=True)
class RunScope:
    """The run kinds that one cost table counts."""
    name: str
    # The filter label on the AWS page.
    label: str
    # One run of this scope, as the table headers and sentences name it.
    noun: str
    modes: tuple[str, ...]


def scopes() -> tuple[RunScope, ...]:
    gate = read_step_names().shown('gate')
    return (RunScope('gate', gate.capitalize() + 's', gate, ('gate',)),
            RunScope('test-affected', 'Targeted runs', 'targeted test', ('test-affected',)),
            RunScope('both', 'Both', 'run', KINDS))

# The region has no Spot quota room.
QUOTA_REFUSALS = frozenset({'MaxSpotInstanceCountExceeded', 'VcpuLimitExceeded'})


# The launch row result of a box that reached its life with no final result.
EXPIRED_RESULT: Final = 'expired'
SPOT_INTERRUPTED_RESULT: Final = 'spot-interrupted'


@dataclass(frozen=True)
class FinishedGateRun:
    instance_type: str
    # Rows written before launches recorded a region ran in the home region.
    region: str
    mode: str
    day: str
    test_s: Decimal
    # From the launch row to the finished row: boot, test and the box stop.
    box_s: Decimal


@dataclass(frozen=True)
class NoBoxTimeMeasurement:
    """The run evidence has no box time for this choice."""


@dataclass(frozen=True)
class ExpiredGateRun:
    """A run that reached expiry without a final result."""
    ended_at: Decimal
    box_s: Decimal | NoBoxTimeMeasurement


@dataclass(frozen=True)
class GateRuns:
    runs: list[FinishedGateRun]
    omitted: int
    fallbacks: list[tuple[datetime, dict[str, object]]]


def gate_runs(book: ledger.CostLedger, start: datetime, end: datetime, home: str) -> GateRuns:
    """Each finished run in [start, end) with its launch, and the fallbacks in the same window."""
    return read_gate_run_history(book, start, end, home).report


DayKey = tuple[str, str, str]
BilledKey = tuple[str, str, str, str]
BillSettlementPolicy = config.SpendingSettings | config.MeasurementUnavailable


class UseAccountBillSettlementPolicy(Enum):
    CURRENT = 'current'


def read_bill_settlement_policy(configuration: conf.ConfigRead) -> BillSettlementPolicy:
    """Read the policy from the caller's configuration."""
    try:
        return config.read_settings(configuration)
    except (OSError, ValueError, ArithmeticError) as error:
        print(f'AWS bill settlement unavailable: {error}', file=sys.stderr)
        return config.MeasurementUnavailable(str(error))


def read_account_bill_settlement_policy() -> BillSettlementPolicy:
    return read_bill_settlement_policy(conf.read(config.account_settings_path()))


def billed_readings(book: ledger.CostLedger, start: datetime, end: datetime, *, now: int,
                    settlement: BillSettlementPolicy,
                    invalid_files: ledger.InvalidChargeFilePolicy) -> list[ledger.ChargeRead]:
    """Read the settled UTC bills in [start, end)."""
    if isinstance(settlement, config.MeasurementUnavailable):
        return []
    first, last = start.date().isoformat(), end.date().isoformat()
    readings = book.read_settled_bills(settlement, now, invalid_files=invalid_files)
    return [reading for reading in readings if first <= reading.day < last]


def spot_bills(book: ledger.CostLedger, start: datetime, end: datetime, *, now: int,
               settlement: BillSettlementPolicy,
               invalid_files: ledger.InvalidChargeFilePolicy) -> dict[DayKey, tuple[Decimal, Decimal]]:
    """The billed Spot USD and box hours for each type, region and day in [start, end)."""
    return bills_from_readings(billed_readings(book, start, end, now=now, settlement=settlement,
                                             invalid_files=invalid_files))


def _spot_usage_key(usage_type: str) -> tuple[str, str] | None:
    size = usage_type.partition('SpotUsage:')[2]
    region = ledger.usage_region(usage_type, 'SpotUsage:')
    return (size, region) if size and region is not None else None


def bills_from_readings(readings: Sequence[ledger.ChargeRead]) -> dict[tuple[str, str, str], tuple[Decimal, Decimal]]:
    bills: dict[tuple[str, str, str], tuple[Decimal, Decimal]] = {}
    for reading in readings:
        for usage in reading.usage_types:
            key = _spot_usage_key(usage.usage_type)
            if key is not None:
                size, region = key
                usd, hours = bills.get((size, region, reading.day), (Decimal(0), Decimal(0)))
                bills[size, region, reading.day] = usd + usage.usd, hours + usage.quantity
    return bills


def paid_per_hour(bills: dict[tuple[str, str, str], tuple[Decimal, Decimal]]) -> dict[tuple[str, str], Decimal]:
    """The billed Spot USD per box hour of each type and region."""
    totals: dict[tuple[str, str], tuple[Decimal, Decimal]] = {}
    for (size, region, _day), (usd, hours) in bills.items():
        paid, used = totals.get((size, region), (Decimal(0), Decimal(0)))
        totals[size, region] = paid + usd, used + hours
    return {key: usd / hours for key, (usd, hours) in totals.items() if hours > 0}


def billed_allocations(bills: dict[tuple[str, str, str], tuple[Decimal, Decimal]],
                       runs: list[FinishedGateRun]) -> dict[BilledKey, Decimal]:
    """Split each daily Spot bill for a type and region by box time across all modes."""
    groups: dict[BilledKey, Decimal] = defaultdict(Decimal)
    for run in runs:
        groups[run.instance_type, run.region, run.day, run.mode] += run.box_s
    totals: dict[DayKey, Decimal] = defaultdict(Decimal)
    for (size, region, at, _mode), seconds in groups.items():
        totals[size, region, at] += seconds
    allocations: dict[BilledKey, Decimal] = {}
    for (size, region, at, mode), seconds in groups.items():
        day_key = (size, region, at)
        total = totals[day_key]
        if total != 0 and day_key in bills:
            allocations[size, region, at, mode] = bills[day_key][0] * seconds / total
    return allocations


def billed_runs(runs: list[FinishedGateRun], allocations: dict[BilledKey, Decimal]) -> list[FinishedGateRun]:
    return [run for run in runs if (run.instance_type, run.region, run.day, run.mode) in allocations]


def billed_cost_per_run(runs: list[FinishedGateRun], allocations: dict[BilledKey, Decimal]) -> Decimal:
    groups = {(run.instance_type, run.region, run.day, run.mode) for run in runs}
    return sum((allocations[key] for key in groups), Decimal(0)) / len(runs)


@dataclass(frozen=True)
class SpotHoursScope:
    """The checked machine types."""
    sizes: tuple[str, ...]


@dataclass(frozen=True)
class HoursCheck:
    """Compare billed Spot hours with recorded hours on billed days."""
    # None when no day has a bill read; box_hours then counts every day.
    billed_hours: Decimal | None
    box_hours: Decimal
    # Distance from the range, divided by the bound on that side.
    hours_gap_ratio: Decimal | None
    hours_gap_over: bool


def hours_check(billed: Decimal | None, box: Decimal, max_ratio: Decimal) -> HoursCheck:
    ratio = abs(billed - box) / box if billed is not None and box > 0 else None
    over = billed is not None and (ratio > max_ratio if ratio is not None else billed > 0)
    return HoursCheck(billed, box, ratio, over)


def _utc_day_hours(left: int, right: int, start: datetime, end: datetime) -> Iterator[tuple[str, Decimal]]:
    left = max(left, int(start.timestamp() // 86400) * 86400)
    right = min(right, int(end.timestamp() // 86400) * 86400)
    while left < right:
        stop = min(right, (left // 86400 + 1) * 86400)
        yield datetime.fromtimestamp(left, UTC).date().isoformat(), Decimal(stop - left) / 3600
        left = stop


def box_hours(book: ledger.CostLedger, start: datetime, end: datetime, home: str, builder: str) -> dict[DayKey, Decimal]:
    first = int(start.timestamp() // 86400) * 86400
    last = int(end.timestamp() // 86400) * 86400
    return _box_hours(book.read_box_hours_evidence(first, last), start, end, home, builder)


def counted_gate_running_interval(reservation: ledger.GateReservation) -> tuple[int, int] | None:
    """Select the billable running interval to compare with the settled bill."""
    if not isinstance(reservation.state, ledger.GateTerminated):
        return None
    end = reservation.termination_observed_at
    if end is None:
        # Older records contain only the interval used to price the gate.
        return reservation.at, reservation.state.at
    start = reservation.running_started_at
    if start is None:
        start = reservation.guest_boot_at
    if start is None:
        return None
    if reservation.termination_reason_code in ledger.SPOT_INTERRUPTION_CODES:
        interrupted = reservation.spot_interruption_observed_at
        if interrupted is None:
            interrupted = end
        if start <= interrupted < start + 3600:
            return None
    return start, end


def _box_hours(snapshot: ledger.LedgerEvidence, start: datetime, end: datetime, home: str,
               builder: str) -> dict[DayKey, Decimal]:
    """The expected billable hours of each type, region and UTC day in [start, end).

    Count each closed gate's billable running interval.
    Count the builder from each running observation to the next other state."""
    hours: dict[DayKey, Decimal] = defaultdict(Decimal)
    def add(size: str, region: str, left: int, right: int) -> None:
        for day, duration in _utc_day_hours(left, right, start, end):
            hours[size, region, day] += duration
    for reservation in snapshot.gate_reservations:
        interval = counted_gate_running_interval(reservation)
        if interval is not None and reservation.instance_type:
            add(reservation.instance_type, reservation.region or home, *interval)
    # A builder day bills Spot hours of the builder type, so its running time is box time too.
    running: int | None = None
    for observation in sorted(snapshot.observations, key=lambda row: row.at):
        if observation.state == 'running' and running is None:
            running = observation.at
        elif observation.state != 'running' and running is not None:
            add(builder, home, running, observation.at)
            running = None
    if running is not None:
        add(builder, home, running, int(end.timestamp()))
    return dict(hours)


def day_hours_checks(book: ledger.CostLedger, start: datetime, end: datetime, home: str, builder: str,
                     scope: SpotHoursScope, max_ratio: Decimal, *,
                     settlement: BillSettlementPolicy) -> dict[DayKey, HoursCheck]:
    """Check each type in scope by region and UTC day in the window.

    A bill without Spot usage for a type counts as zero hours."""
    now = int(end.timestamp())
    readings = billed_readings(book, start, end, now=now, settlement=settlement,
                               invalid_files=ledger.InvalidChargeFilePolicy.SKIP)
    read_days = {reading.day for reading in readings}
    bills = bills_from_readings(readings)
    boxes = box_hours(book, start, end, home, builder)
    keys = {key for key in boxes.keys() | bills.keys() if key[0] in scope.sizes}
    return {key: hours_check(bills[key][1] if key in bills else Decimal(0) if key[2] in read_days else None,
                             boxes.get(key, Decimal(0)), max_ratio) for key in keys}


def hours_checks(book: ledger.CostLedger, start: datetime, end: datetime, home: str, builder: str,
                 scope: SpotHoursScope, max_ratio: Decimal, *,
                 settlement: BillSettlementPolicy) -> dict[tuple[str, str], HoursCheck]:
    """The hours check of each type in sizes and region, summed over the days in [start, end) with a bill."""
    billed: dict[tuple[str, str], list[HoursCheck]] = defaultdict(list)
    unbilled: dict[tuple[str, str], list[HoursCheck]] = defaultdict(list)
    daily = day_hours_checks(book, start, end, home, builder, scope, max_ratio, settlement=settlement)
    for (size, region, _day), check in daily.items():
        (unbilled if check.billed_hours is None else billed)[size, region].append(check)
    checks: dict[tuple[str, str], HoursCheck] = {}
    for key in billed.keys() | unbilled.keys():
        days = billed[key] if key in billed else unbilled[key]
        billed_hours = sum((day.billed_hours or Decimal(0) for day in days), Decimal(0)) if key in billed else None
        checks[key] = hours_check(billed_hours, sum((day.box_hours for day in days), Decimal(0)), max_ratio)
    return checks


def median_run_time(seconds: list[Decimal]) -> str:
    if not seconds:
        return '—'
    minutes, remainder = divmod(int(median(seconds)), 60)
    return f'{minutes}m {remainder}s'


class BoxTimeSource(Enum):
    """Where the box times of a type and region come from."""
    OWN = ''
    OTHER_REGIONS = ' elsewhere'
    SAME_VCPUS = ' same vCPUs'


@dataclass(frozen=True)
class RunEvidence:
    """Box times and refusals by type and region, for the expected cost of one run."""
    by_region: dict[tuple[str, str, str], list[Decimal]]
    by_type: dict[tuple[str, str], list[Decimal]]
    by_mode: dict[str, list[Decimal]]
    # Requests by type, region and mode; NO_MODE holds requests without a mode.
    refused: dict[tuple[str, str, str], int]
    launched: dict[tuple[str, str, str], int]
    # Median seconds from a refused launch request to the next request of the same attempt.
    refusal_wait_s: Decimal
    # The latest outcome for this type, region, and mode was an expiry.
    latest_expiries: dict[tuple[str, str, str], ExpiredGateRun] = field(default_factory=dict)

    def box_seconds(self, size: str, region: str, modes: tuple[str, ...]) -> tuple[list[Decimal], BoxTimeSource]:
        """Own region box times, else the type's times in all regions, else times of types with its vCPU count."""
        kinds = dict.fromkeys(modes)
        own = [time for kind in kinds for time in self.by_region.get((size, region, kind), [])]
        if own:
            return own, BoxTimeSource.OWN
        typed = [time for kind in kinds for time in self.by_type.get((size, kind), [])]
        if typed:
            return typed, BoxTimeSource.OTHER_REGIONS
        # A type without runs is priced by the runs of a type with the same vCPU count, not by the median of all types.
        vcpus = gate_vcpus(size)
        return [time for (other, mode), times in self.by_type.items()
                if vcpus and mode in kinds and gate_vcpus(other) == vcpus for time in times], BoxTimeSource.SAME_VCPUS

    def median_box_seconds(self, size: str, region: str, modes: tuple[str, ...]) -> Decimal | NoBoxTimeMeasurement:
        seconds, _source = self.box_seconds(size, region, modes)
        return median(seconds) if seconds else NoBoxTimeMeasurement()

    def refusals_per_launch(self, size: str, region: str, modes: tuple[str, ...]) -> tuple[Decimal | None, int, int]:
        """Refused requests for each launched box, with the counts it comes from.

        Requests without a mode count only when the modes cover every kind.
        """
        kinds = tuple(dict.fromkeys(modes))
        counted = (*kinds, NO_MODE) if set(KINDS) <= set(kinds) else kinds
        refused = sum(self.refused.get((size, region, mode), 0) for mode in counted)
        launched = sum(self.launched.get((size, region, mode), 0) for mode in counted)
        if not refused + launched:
            return None, 0, 0
        return Decimal(refused) / max(launched, 1), refused, launched

    def expected_usd(self, price: Decimal, size: str, region: str, modes: tuple[str, ...], wait_usd_per_minute: Decimal,
                     default_seconds: Decimal, *, unmeasured_extra_s: Decimal) -> Decimal:
        """Spot price for the median box time, plus the wait cost of the expected refusals first.

        A region without its own runs borrows the other regions' box time and adds unmeasured_extra_s for its transfers."""
        seconds, source = self.box_seconds(size, region, modes)
        seconds = seconds or [time for kind in dict.fromkeys(modes) for time in self.by_mode.get(kind, [])]
        box = ((Decimal(median(seconds)) if seconds else default_seconds)
               + (Decimal(0) if source is BoxTimeSource.OWN else unmeasured_extra_s))
        # Capacity refusals do not depend on the run kind, so every request counts.
        refusals = self.refusals_per_launch(size, region, KINDS)[0] or Decimal(0)
        return price * box / 3600 + refusals * self.refusal_wait_s * wait_usd_per_minute / 60


def is_full_gate_step(step: str) -> bool:
    return step in ('test-all', 'test-nightly')


def recorded_gate_step(row: Mapping[str, object]) -> str:
    """Group nightly with test-all. Return an empty string when the row has no step."""
    job = row.get('gate_job')
    if isinstance(job, Mapping):
        step = cast(Mapping[str, object], job).get('step')
        if isinstance(step, str):
            return 'test-all' if is_full_gate_step(step) else step
    return ''


@dataclass(frozen=True)
class RecordedGateOutcome:
    instance_type: str
    region: str
    step: str
    ended_at: Decimal
    box_s: Decimal | NoBoxTimeMeasurement
    finished: bool


def recorded_gate_outcomes(journal: ledger.GateLaunchHistory, start: float, end: float,
                           home: str) -> Iterator[RecordedGateOutcome]:
    """Match recent outcomes to their launches, including launches before the window."""
    return _recorded_outcomes(journal.outcomes_with_launches(start, end, ('finished', EXPIRED_RESULT)), home)


def _recorded_outcomes(rows: Iterable[tuple[Mapping[str, object], Mapping[str, object]]],
                       home: str) -> Iterator[RecordedGateOutcome]:
    for row, launch in rows:
        step = recorded_gate_step(launch) or recorded_gate_step(row)
        size = launch.get('instance_type') or row.get('instance_type')
        if step not in ('test-all', 'test-affected', 'test-modules') or not isinstance(size, str) or not size:
            continue
        ended_at = Decimal(str(row['time']))
        box: Decimal | NoBoxTimeMeasurement = NoBoxTimeMeasurement()
        if launch:
            try:
                seconds = ended_at - Decimal(str(launch['time']))
                if seconds.is_finite() and seconds >= 0:
                    box = seconds
            except (InvalidOperation, KeyError):
                pass
        region = str(launch.get('region') or row.get('region') or home)
        yield RecordedGateOutcome(size, region, step, ended_at, box, row.get('result') == 'finished')


@dataclass(frozen=True)
class GateTiming:
    evidence: RunEvidence
    full_runs_by_type: Counter[str]


@dataclass(frozen=True)
class _GateTimingRead:
    journal: ReferenceType[ledger.GateLaunchHistory]
    span: tuple[int, int]
    home: str
    timing: GateTiming


class _GateTimingCache(local):
    def __init__(self) -> None:
        self.latest: _GateTimingRead | None = None


_gate_timing_cache = _GateTimingCache()


def read_gate_timing(journal: ledger.GateLaunchHistory, now: float, policy: conf.ConfigRead) -> GateTiming:
    """Read the timing evidence used by placement and pricing."""
    start = now - policy.whole('run_cost_days') * 86400
    span = journal.span(start, now)
    home = policy.text('region')
    cached = _gate_timing_cache.latest
    if cached is not None and cached.journal() is journal and cached.span == span and cached.home == home:
        return cached.timing
    timing = _gate_timing(recorded_gate_outcomes(journal, start, now, home))
    _gate_timing_cache.latest = _GateTimingRead(ref(journal), span, home, timing)
    return timing


def _gate_timing(outcomes: Iterable[RecordedGateOutcome]) -> GateTiming:
    by_region: dict[tuple[str, str, str], list[Decimal]] = defaultdict(list)
    by_type: dict[tuple[str, str], list[Decimal]] = defaultdict(list)
    by_mode: dict[str, list[Decimal]] = defaultdict(list)
    counts: Counter[str] = Counter()
    last_finished: dict[tuple[str, str, str], Decimal] = {}
    last_expired: dict[tuple[str, str, str], ExpiredGateRun] = {}
    for run in outcomes:
        if run.step == 'test-modules':
            continue
        mode = 'gate' if run.step == 'test-all' else run.step
        key = run.instance_type, run.region, mode
        if run.finished:
            last_finished[key] = max(run.ended_at, last_finished.get(key, run.ended_at))
            if run.step == 'test-all' and isinstance(run.box_s, Decimal):
                counts[run.instance_type] += 1
        elif key not in last_expired or last_expired[key].ended_at < run.ended_at:
            last_expired[key] = ExpiredGateRun(run.ended_at, run.box_s)
        if isinstance(run.box_s, Decimal):
            by_region[key].append(run.box_s)
            by_type[run.instance_type, mode].append(run.box_s)
            by_mode[mode].append(run.box_s)
    expiries = {key: expiry for key, expiry in last_expired.items()
                if last_finished.get(key, expiry.ended_at) <= expiry.ended_at}
    evidence = RunEvidence(by_region, by_type, by_mode, {}, {}, Decimal(0), expiries)
    return GateTiming(evidence, counts)


@dataclass(frozen=True)
class GateRunEstimate:
    instance_type: str
    spot_usd_per_hour: Decimal
    median_minutes: Decimal | NoBoxTimeMeasurement
    usd_per_run: Decimal


@dataclass(frozen=True)
class NoPricedGateVariant:
    """The snapshot has no current price for this vCPU count in the region."""


@dataclass(frozen=True)
class GateTimeComparison:
    region: str
    small: GateRunEstimate | NoPricedGateVariant
    large: GateRunEstimate | NoPricedGateVariant


class BreakEvenCondition(Enum):
    ALWAYS = 'always'
    NEVER = 'never'
    NO_MEASUREMENT = 'no measurement'
    NO_CURRENT_PRICE = 'no current price'


@dataclass(frozen=True)
class BreakEvenRate:
    usd_per_minute: Decimal
    faster_32_vcpu: bool


def gate_break_even(
    small: GateRunEstimate | NoPricedGateVariant,
    large: GateRunEstimate | NoPricedGateVariant,
) -> BreakEvenRate | BreakEvenCondition:
    """Find the time price at which the two estimates have the same total cost."""
    if isinstance(small, NoPricedGateVariant) or isinstance(large, NoPricedGateVariant):
        return BreakEvenCondition.NO_CURRENT_PRICE
    if isinstance(small.median_minutes, NoBoxTimeMeasurement) or isinstance(large.median_minutes, NoBoxTimeMeasurement):
        return BreakEvenCondition.NO_MEASUREMENT
    minutes_saved = small.median_minutes - large.median_minutes
    extra_usd = large.usd_per_run - small.usd_per_run
    if minutes_saved >= 0 and extra_usd <= 0:
        return BreakEvenCondition.ALWAYS
    if minutes_saved <= 0 and extra_usd > 0:
        return BreakEvenCondition.NEVER
    return BreakEvenRate((extra_usd / minutes_saved).copy_abs(), minutes_saved > 0)


@dataclass(frozen=True)
class GateRunPricing:
    """The policy and run evidence that rank priced gate variants."""
    evidence: RunEvidence
    home: str
    modes: tuple[str, ...]
    # A type with no box time gets this many seconds at default_vcpus, and half of it at twice the vCPUs.
    default_seconds: Decimal
    default_vcpus: int
    remote_transfer_usd: Decimal
    region_transfer_usd: dict[str, Decimal]
    wait_usd_per_minute: Decimal
    region_extra_seconds: dict[str, Decimal]
    unmeasured_extra_seconds: dict[str, Decimal]

    @classmethod
    def from_config(cls, values: conf.ConfigRead, evidence: RunEvidence, home: str,
                    modes: tuple[str, ...]) -> GateRunPricing:
        return cls(evidence, home, modes,
                   Decimal(values.whole('lifetime_minutes') * 60),
                   min((vcpus for name in config.default_gate_types(values) if (vcpus := gate_vcpus(name))), default=0),
                   conf.decimal(values.text('remote_region_transfer_usd')),
                   region_numbers(values, 'region_transfer_usd'),
                   conf.decimal(values.text('gate_wait_usd_per_minute')),
                   region_numbers(values, 'region_extra_gate_seconds'),
                   region_numbers(values, 'unmeasured_region_extra_seconds'))

    def default_box_seconds(self, size: str) -> Decimal:
        vcpus = gate_vcpus(size)
        return self.default_seconds * self.default_vcpus / vcpus if vcpus and self.default_vcpus else self.default_seconds

    def expected_usd(self, price: Decimal, size: str, region: str) -> Decimal:
        box_and_refusals = self.evidence.expected_usd(
            price, size, region, self.modes, self.wait_usd_per_minute, self.default_box_seconds(size),
            unmeasured_extra_s=self.unmeasured_extra_seconds.get(region, Decimal(0)),
        )
        transfer = self.region_transfer_usd.get(region, self.remote_transfer_usd) if region != self.home else Decimal(0)
        wait = self.region_extra_seconds.get(region, Decimal(0)) * self.wait_usd_per_minute / 60
        return box_and_refusals + transfer + wait

    def estimate(self, price: Decimal, size: str, region: str) -> GateRunEstimate:
        seconds = self.evidence.median_box_seconds(size, region, self.modes)
        minutes = seconds / 60 if isinstance(seconds, Decimal) else seconds
        return GateRunEstimate(size, price, minutes, self.expected_usd(price, size, region))


def current_zone_prices(directory: Path, now: float, max_age: int) -> dict[tuple[str, str, str], Decimal]:
    """Use the latest current Spot price for each region, type, and zone."""
    try:
        return {(row.region, row.instance_type, row.zone): row.usd_per_hour
                for row in sorted(ledger.read_spot_prices(directory), key=lambda row: row.read_at)
                if 0 <= now - row.read_at <= max_age}
    except (OSError, ValueError, KeyError, TypeError, ArithmeticError):
        return {}


@dataclass(frozen=True)
class CapacityPause:
    seconds: int
    ends_at: float


@dataclass(frozen=True)
class PlacementRunHistory:
    """Active pauses and run evidence for placement."""
    capacity_pauses: Mapping[ledger.GateCapacityPair, CapacityPause]
    interrupted_zones: frozenset[tuple[str, str]]
    run_history: GateRunHistory


@dataclass(frozen=True)
class _RunHistoryRead:
    """One run history and the journal version and outcome rows that it read."""
    journal: ReferenceType[ledger.GateLaunchHistory]
    span: tuple[int, int]
    home: str
    history: GateRunHistory
    outcomes: tuple[RecordedGateOutcome, ...] | None = None


class _RunHistoryCache(local):
    """Keep the last run history of each thread.

    An AWS availability reading repeats each second, and the history changes only when a row enters or leaves the window.
    """

    def __init__(self) -> None:
        self.last: _RunHistoryRead | None = None


_run_history_cache = _RunHistoryCache()


def _capacity_pauses(journal: ledger.GateLaunchHistory, now: float, first: int, maximum: int
                     ) -> dict[ledger.GateCapacityPair, CapacityPause]:
    """Find active pauses without scanning older refusals."""
    first = min(first, maximum)
    max_doublings = ((maximum - 1) // first).bit_length()
    pauses: dict[ledger.GateCapacityPair, CapacityPause] = {}
    for pair, latest, count in journal.capacity_refusal_streaks(now - maximum, now, max_doublings + 1):
        seconds = min(maximum, first << (count - 1))
        ends_at = latest + seconds
        if now < ends_at:
            pauses[pair] = CapacityPause(seconds, ends_at)
    return pauses


def read_placement_run_history(source: Path | ledger.GateLaunchHistory, now: float, values: conf.ConfigRead,
                               policy: conf.ConfigRead, home: str) -> PlacementRunHistory:
    """Select recent rows and match their outcomes to launches from any time."""
    end = datetime.fromtimestamp(now, UTC)
    start = end - timedelta(days=policy.whole('run_cost_days'))
    journal = ledger.GateSpendingReader(source).read_launch_history() if isinstance(source, Path) else source
    return _placement_facts(journal, now, values, _read_run_history(journal, start, end, home).history)


def _read_run_history(journal: ledger.GateLaunchHistory, start: datetime, end: datetime, home: str, *,
                      page: bool = False) -> _RunHistoryRead:
    since, before = start.timestamp(), end.timestamp()
    span = journal.span(since, before)
    saved = _run_history_cache.last
    if (saved is not None and saved.journal() is journal and saved.span == span and saved.home == home
            and (saved.outcomes is not None) == page):
        return saved
    outcomes = None
    if page:
        rows, launches = journal.page_run_rows(since, before)
        history = _gate_history(rows, launches, start, end, home, include_fallback_details=False)
        ordered = sorted(((at, row) for at, row in rows if row.get('result') in ('finished', EXPIRED_RESULT)),
                         key=lambda item: item[0])
        outcomes = tuple(_recorded_outcomes(((row, launches.get(str(row.get('attempt', '')), {}))
                                            for _, row in ordered), home))
    else:
        history = _window_history(journal, start, end, home)
    read = _RunHistoryRead(ref(journal), span, home, history, outcomes)
    _run_history_cache.last = read
    return read


def _placement_facts(journal: ledger.GateLaunchHistory, now: float, values: conf.ConfigRead,
                     history: GateRunHistory) -> PlacementRunHistory:
    maximum = values.whole('capacity_pause.maximum_seconds')
    pauses = _capacity_pauses(journal, now, values.whole('capacity_pause.initial_seconds'), maximum)
    interrupted = frozenset((str(row.get('region', '')), str(row.get('availability_zone', '')))
                            for _, row in journal.run_time_window(now - maximum, now)
                            if row.get('result') == SPOT_INTERRUPTED_RESULT)
    return PlacementRunHistory(pauses, interrupted, history)


def deployed_gate_prices(
    variants: Sequence[GateLaunchVariant], zone_prices: Mapping[tuple[str, str, str], Decimal],
) -> dict[GateLaunchVariant, Decimal]:
    """Match each deployed variant to its zone price."""
    return {variant: zone_prices[key] for variant in variants
            if (key := (variant.region, variant.instance_type, variant.zone)) in zone_prices}


@dataclass(frozen=True)
class GatePricingInputs:
    """The shared deployment, prices, and run history for the AWS page."""
    deployed: tuple[GateLaunchVariant, ...]
    prices: dict[GateLaunchVariant, Decimal]
    history: GateRunHistory
    journal: ledger.GateLaunchHistory
    outcomes: tuple[RecordedGateOutcome, ...]
    placement: PlacementRunHistory
    timing: GateTiming


def read_gate_pricing_inputs(directory: Path, now: int, values: conf.ConfigRead,
                             policy: conf.ConfigRead, *, journal: ledger.GateLaunchHistory | None = None
                             ) -> GatePricingInputs:
    home = policy.text('region')
    deployed = read_deployed_gate_variants(directory, config.default_gate_types(values), home)
    zone_prices = current_zone_prices(directory, now, policy.whole('price_max_age_seconds')) if deployed else {}
    if journal is None:
        journal = ledger.GateSpendingReader(directory).read_report_launch_history()
    start = now - policy.whole('run_cost_days') * 86400
    if journal.use_saved_outcomes:
        run_read = _read_run_history(journal, datetime.fromtimestamp(start, UTC), datetime.fromtimestamp(now, UTC),
                                     home, page=True)
        placement = _placement_facts(journal, now, values, run_read.history)
        assert run_read.outcomes is not None
        outcomes = run_read.outcomes
    else:
        placement = read_placement_run_history(journal, now, values, policy, home)
        outcomes = tuple(recorded_gate_outcomes(journal, start, now, home))
    timing = _gate_timing(outcomes)
    recorded = timing.evidence
    history = placement.run_history
    evidence = history.evidence
    # Keep the request counts and the timing evidence for the targeted scope.
    priced = replace(
        evidence,
        by_region=({key: times for key, times in evidence.by_region.items() if key[-1] != 'gate'}
                   | {key: times for key, times in recorded.by_region.items() if key[-1] == 'gate'}),
        by_type=({key: times for key, times in evidence.by_type.items() if key[-1] != 'gate'}
                 | {key: times for key, times in recorded.by_type.items() if key[-1] == 'gate'}),
        by_mode={**evidence.by_mode, 'gate': recorded.by_mode.get('gate', [])},
    )
    return GatePricingInputs(deployed, deployed_gate_prices(deployed, zone_prices),
                             replace(history, evidence=priced), journal, outcomes, placement, timing)


@dataclass(frozen=True)
class GateVariantEligibility:
    variants: tuple[GateLaunchVariant, ...]
    slow_box_seconds: dict[tuple[str, str], Decimal]
    expired_types: frozenset[tuple[str, str]]


def slow_gate_types(
    deployed: Sequence[GateLaunchVariant], evidence: RunEvidence, modes: tuple[str, ...], max_gate_minutes: int,
) -> dict[tuple[str, str], Decimal]:
    """Return median box times above the limit for each deployed type and region."""
    sizes = dict.fromkeys((variant.instance_type, variant.region) for variant in deployed)
    return {(size, region): seconds for size, region in sizes
            if isinstance(seconds := evidence.median_box_seconds(size, region, modes), Decimal)
            and seconds > max_gate_minutes * 60}


def gate_variant_eligibility(
    deployed: Sequence[GateLaunchVariant], evidence: RunEvidence, mode: str, *, max_gate_minutes: int,
) -> GateVariantEligibility:
    """Exclude recent expiries and median box times above the limit."""
    expired = frozenset((variant.instance_type, variant.region) for variant in deployed
                        if (variant.instance_type, variant.region, mode) in evidence.latest_expiries)
    candidates = tuple(variant for variant in deployed if (variant.instance_type, variant.region) not in expired)
    slow = slow_gate_types(candidates, evidence, (mode,), max_gate_minutes)
    variants = tuple(variant for variant in candidates if (variant.instance_type, variant.region) not in slow)
    return GateVariantEligibility(variants, slow, expired)


@dataclass(frozen=True)
class GatePlacement:
    """The placement facts that rank the live Spot offers of one run.

    They are a few KB. The controller reads them once and sends them in the worker request."""
    capacity_pauses: Mapping[ledger.GateCapacityPair, CapacityPause]
    interrupted_zones: frozenset[tuple[str, str]]
    expired_types: frozenset[tuple[str, str]]
    slow_box_seconds: Mapping[tuple[str, str], Decimal]
    finished_runs: Mapping[str, int]

    def eligible(self, variants: Sequence[GateLaunchVariant]) -> tuple[GateLaunchVariant, ...]:
        """Keep the variants without a latest expiry or a slow median box time."""
        return tuple(variant for variant in variants if (key := (variant.instance_type, variant.region))
                     not in self.expired_types and key not in self.slow_box_seconds)

    def payload(self) -> dict[str, object]:
        return {'capacity_pauses': [[*pair, pause.seconds, pause.ends_at] for pair, pause in self.capacity_pauses.items()],
                'interrupted_zones': sorted([*zone] for zone in self.interrupted_zones),
                'expired_types': sorted([*key] for key in self.expired_types),
                'slow_box_seconds': [[size, region, str(seconds)] for (size, region), seconds in self.slow_box_seconds.items()],
                'finished_runs': dict(self.finished_runs)}

    @classmethod
    def from_payload(cls, value: Mapping[str, object]) -> GatePlacement:
        def rows(key: str) -> list[list[object]]:
            return cast(list[list[object]], value[key])
        return cls({(str(region), str(size), str(zone)): CapacityPause(int(str(seconds)), float(str(ends_at)))
                    for region, size, zone, seconds, ends_at in rows('capacity_pauses')},
                   frozenset((str(region), str(zone)) for region, zone in rows('interrupted_zones')),
                   frozenset((str(size), str(region)) for size, region in rows('expired_types')),
                   {(str(size), str(region)): Decimal(str(seconds)) for size, region, seconds in rows('slow_box_seconds')},
                   {str(size): int(str(count)) for size, count in ledger.mapping(value['finished_runs']).items()})


def gate_placement(history: PlacementRunHistory, timing: GateTiming, variants: Sequence[GateLaunchVariant], mode: str, *,
                   max_gate_minutes: int) -> GatePlacement:
    """Keep only the facts that rank these variants for this run kind."""
    eligibility = gate_variant_eligibility(variants, timing.evidence, mode, max_gate_minutes=max_gate_minutes)
    return GatePlacement(history.capacity_pauses, history.interrupted_zones, eligibility.expired_types,
                         eligibility.slow_box_seconds, timing.full_runs_by_type)


def gate_comparisons(directory: Path, now: int, values: conf.ConfigRead,
                     policy: conf.ConfigRead, *, gate_pricing: GatePricingInputs | None = None,
                     ) -> tuple[GateTimeComparison, ...]:
    """Compare the lowest costs for 16-vCPU and 32-vCPU gates in each region."""
    regions = tuple(dict.fromkeys(values.words('regions')))
    home = policy.text('region')
    missing = NoPricedGateVariant()
    inputs = gate_pricing if gate_pricing is not None else read_gate_pricing_inputs(directory, now, values, policy)
    if not inputs.prices:
        return tuple(GateTimeComparison(region, missing, missing) for region in regions)
    modes = ('gate',)
    evidence = inputs.history.evidence
    slow = slow_gate_types(inputs.deployed, evidence, modes, values.whole('max_gate_minutes'))
    pricing = GateRunPricing.from_config(values, evidence, home, modes)
    estimates: dict[tuple[str, int], list[GateRunEstimate]] = defaultdict(list)
    for variant, price in inputs.prices.items():
        vcpus = gate_vcpus(variant.instance_type)
        if (vcpus in (16, 32) and variant.region in regions
                and (variant.instance_type, variant.region) not in slow):
            estimates[variant.region, vcpus].append(pricing.estimate(price, variant.instance_type, variant.region))
    return tuple(GateTimeComparison(
        region, min(estimates[region, 16], key=lambda row: row.usd_per_run, default=missing),
        min(estimates[region, 32], key=lambda row: row.usd_per_run, default=missing),
    ) for region in regions)


def region_numbers(values: conf.ConfigRead, key: str) -> dict[str, Decimal]:
    """Read a JSON map from region names to nonnegative numbers; a missing region has none."""
    numbers = {region: conf.decimal(str(value))
               for region, value in ledger.mapping(cast(object, json.loads(values.text(key)))).items()}
    if any(not region or value < 0 for region, value in numbers.items()):
        raise ValueError(f'{key} needs region names and nonnegative numbers')
    return numbers


@dataclass(frozen=True)
class GateRunHistory:
    """Finished runs for billing and run evidence for the same outcome window."""
    report: GateRuns
    evidence: RunEvidence


def read_gate_run_history(book: ledger.CostLedger, start: datetime, end: datetime, home: str) -> GateRunHistory:
    """Read the indexed outcomes and their launches."""
    return _window_history(ledger.GateSpendingReader(book.directory).read_report_launch_history(), start, end, home)


def _window_history(journal: ledger.GateLaunchHistory, start: datetime, end: datetime, home: str) -> GateRunHistory:
    """Read the window rows and the launches of their outcomes. Keep no row outside the window."""
    since, through = start.timestamp(), end.timestamp()
    launches = journal.run_launches(journal.window_attempts(since, through, ('finished', EXPIRED_RESULT)))
    return _gate_history(journal.run_window(since, through), launches, start, end, home)


def run_evidence(rows: Sequence[Mapping[str, object]], start: datetime, end: datetime, home: str) -> RunEvidence:
    return _gate_history_from_rows(rows, start, end, home).evidence


def _gate_history_from_rows(rows: Sequence[Mapping[str, object]], start: datetime, end: datetime,
                            home: str) -> GateRunHistory:
    launches = {str(row.get('attempt', '')): row for row in rows if row.get('result') == 'launched'}
    return _gate_history(((float(str(row['time'])), row) for row in rows), launches, start, end, home)


def _gate_history(rows: Iterable[tuple[float, Mapping[str, object]]],
                  launch_rows: Mapping[str, Mapping[str, object]],
                  start: datetime, end: datetime, home: str, *, include_fallback_details: bool = True) -> GateRunHistory:
    """Select outcomes in [start, end) and pair them with launches from any time."""
    runs: list[FinishedGateRun] = []
    fallbacks: list[tuple[datetime, dict[str, object]]] = []
    omitted = 0
    by_region: dict[tuple[str, str, str], list[Decimal]] = defaultdict(list)
    by_type: dict[tuple[str, str], list[Decimal]] = defaultdict(list)
    by_mode: dict[str, list[Decimal]] = defaultdict(list)
    refused: dict[tuple[str, str, str], int] = defaultdict(int)
    launched: dict[tuple[str, str, str], int] = defaultdict(int)
    attempts: dict[str, list[tuple[Decimal, str]]] = defaultdict(list)
    last_finished: dict[tuple[str, str, str], Decimal] = {}
    last_expired: dict[tuple[str, str, str], ExpiredGateRun] = {}
    low, high = start.timestamp(), end.timestamp()
    for seconds, row in rows:
        if not low <= seconds < high:
            continue
        at = number(row['time'])
        result = row.get('result')
        attempt = str(row.get('attempt', ''))
        attempts[attempt].append((at, str(result)))
        size = row.get('instance_type', '')
        recorded_mode = row.get('mode', NO_MODE)
        mode = str(recorded_mode)
        key = str(size), str(row.get('region') or home), mode
        if 'mode' not in row:
            omitted += 1
        if result == 'launched':
            launched[key] += 1
        elif result == 'fallback' and include_fallback_details:
            fallbacks.append((datetime.fromtimestamp(seconds, UTC), deepcopy(dict(row))))
        elif result in ('finished', EXPIRED_RESULT):
            launch = launch_rows.get(attempt)
            launch_region = launch.get('region') if launch is not None else ''
            region = str(row.get('region') or launch_region or home)
            outcome_key = str(size), region, mode
            box = at - number(launch['time']) if launch is not None else NoBoxTimeMeasurement()
            if result == 'finished':
                last_finished[outcome_key] = max(at, last_finished.get(outcome_key, at))
                if 'mode' not in row:
                    continue
                if (launch is None or 'mode' not in launch or not isinstance(box, Decimal)
                        or not isinstance(size, str) or not size or not isinstance(recorded_mode, str)):
                    omitted += 1
                    continue
                day = datetime.fromtimestamp(seconds, UTC).date().isoformat()
                runs.append(FinishedGateRun(size, region, mode, day, number(row['gate_s']), box))
            else:
                expiry = ExpiredGateRun(at, box)
                if outcome_key not in last_expired or last_expired[outcome_key].ended_at < at:
                    last_expired[outcome_key] = expiry
            if isinstance(box, Decimal):
                by_region[outcome_key].append(box)
                by_type[str(size), mode].append(box)
                by_mode[mode].append(box)
        elif result == 'refused' and row.get('error_code') in ledger.GATE_ZONE_REFUSALS | QUOTA_REFUSALS:
            refused[key] += 1
    waits: list[Decimal] = []
    for events in attempts.values():
        ordered = sorted(events)
        waits.extend(after[0] - before[0] for before, after in zip(ordered, ordered[1:]) if before[1] == 'refused')
    latest_expiries = {key: expiry for key, expiry in last_expired.items()
                       if last_finished.get(key, expiry.ended_at) <= expiry.ended_at}
    evidence = RunEvidence(dict(by_region), dict(by_type), dict(by_mode), dict(refused), dict(launched),
                           Decimal(median(waits)) if waits else Decimal(0), latest_expiries)
    return GateRunHistory(GateRuns(runs, omitted, fallbacks), evidence)
