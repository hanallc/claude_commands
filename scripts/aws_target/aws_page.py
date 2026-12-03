"""Publish the spend, prices, quotas and run data for the AWS console page."""
from __future__ import annotations
try:
    with open(__file__[:__file__.rfind("/") + 1] + "../lib/package_root.py") as _package_root: exec(_package_root.read(), {"__file__": _package_root.name})
except FileNotFoundError:
    pass

import argparse
import calendar
from collections import defaultdict
from collections.abc import Mapping, Sequence, Set
import json
import os
import sys
import time
from dataclasses import replace
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from enum import Enum, StrEnum
from html import escape
from pathlib import Path
from statistics import median
from typing import Literal, NotRequired, TypedDict

from scripts.aws_target import cloud_gate, config as aws_config, console_help, ledger, quota_amounts, quota_requests, run_cost, spend as aws_spend, spot_table
from scripts.lib import conf
from scripts.lib.atomic_file import write_text_atomic
from scripts.lib.build_steps import read_step_names
from scripts.review_links import console_theme, page_frame, record_table, review_link

PAGE_NAME = 'aws_prices.html'
# The user's order for the region filter, 2026-11-15: the groups in this order, then each group A to Z.
REGION_GROUPS = ('us', 'eu', 'ap', 'ca', 'sa')
# The names the AWS console gives each region.
AWS_REGION_NAMES = {
    'us-east-1': 'US East (N. Virginia)', 'us-east-2': 'US East (Ohio)',
    'us-west-1': 'US West (N. California)', 'us-west-2': 'US West (Oregon)',
    'ca-central-1': 'Canada (Central)', 'sa-east-1': 'South America (São Paulo)',
    'eu-central-1': 'Europe (Frankfurt)', 'eu-west-1': 'Europe (Ireland)', 'eu-west-2': 'Europe (London)',
    'eu-west-3': 'Europe (Paris)', 'eu-south-1': 'Europe (Milan)', 'eu-south-2': 'Europe (Spain)',
    'eu-north-1': 'Europe (Stockholm)', 'ap-south-1': 'Asia Pacific (Mumbai)',
    'ap-northeast-1': 'Asia Pacific (Tokyo)', 'ap-northeast-2': 'Asia Pacific (Seoul)',
    'ap-northeast-3': 'Asia Pacific (Osaka)', 'ap-southeast-1': 'Asia Pacific (Singapore)',
    'ap-southeast-2': 'Asia Pacific (Sydney)',
}


def region_filter_key(region: str) -> tuple[int, str]:
    """Sort a region into its group, then by name; a region outside the groups comes last."""
    group = region.split('-', 1)[0]
    return (REGION_GROUPS.index(group) if group in REGION_GROUPS else len(REGION_GROUPS), region)


class TableRowsData(TypedDict):
    headers: list[str]
    right: list[int]
    rows: list[list[str]]
    region_axis: spot_table.RegionAxis
    # The number of each cell for the color scale, row by row; null for a cell without a number.
    values: list[list[float | None]]
    # [row, column] cells of a type that the region does not sell.
    not_sold: list[list[int]]


class TableData(TableRowsData):
    title: str


class EstimateData(TypedDict):
    region: str
    summary: str


class SnapshotLine(TypedDict):
    # Empty when the line covers every region.
    region: str
    text: str


class RunCostData(TypedDict):
    scope: str
    label: str
    noun: str
    explanation: str
    tables: list[TableData]
    # Keep the standard Gate table at index 0 for pages that are already open.
    prices: list[TableRowsData]
    # The summary for each candidate estimate, cheapest first; the page shows the first in the chosen regions.
    estimates: list[EstimateData]
    no_estimate: str
    refused: TableData
    launched: TableData


class SpendTile(TypedDict):
    label: str
    usd: str
    note: str
    period: NotRequired[str]
    readout: NotRequired['DailySpendReadout | MonthlySpendReadout']
    chart: NotRequired['SpendChart']
    status: NotRequired[Literal['no spend day yet', 'no billed day yet']]
    # nate's words for the runs outside the daily limit; absent on a day with none.
    title: NotRequired[str]
    # The label under `usd`, and the amount outside the daily limit beside it; absent on a card with no spend.
    inside: NotRequired[str]
    outside: NotRequired['OutsidePart']
    # A page that is already open can refresh from this payload.
    breakdown: NotRequired[list['SpendRow']]


class DailySpendReadout(TypedDict):
    kind: Literal['day']
    inside_runs: int
    outside_runs: int
    runs: int
    total_usd: str
    per_run: str


class MonthlySpendReadout(TypedDict):
    kind: Literal['month']
    runs: int
    total_usd: str
    per_run: str


class SpendChart(TypedDict):
    # Each point gives the hour since the start and the accrued USD.
    points: list[tuple[float, float]]
    end_hour: int
    limit: float
    trend_start: float
    trend_end: float
    over_limit: bool
    forecast: str


class OutsidePart(TypedDict):
    usd: str
    label: str


class SpendRow(TypedDict):
    label: str
    usd: str
    # 'sub' is a part of the row above it; 'total' is the sum of the plain rows.
    kind: Literal['', 'sub', 'total']


class LateBillData(TypedDict):
    # Empty when no settled day changed later; the page then hides the section.
    summary: str
    # Day, first amount, newest amount and change, oldest day first.
    rows: list[list[str]]


NO_LATE_BILL: LateBillData = {'summary': '', 'rows': []}


class SpendData(TypedDict):
    # Empty when the spend is available.
    unavailable: str
    # Today, yesterday and the month to date, in that order.
    tiles: list[SpendTile]
    forecast: str


class NormalLaunchRefusal(StrEnum):
    PRICE = 'SpotMaxPriceTooLow'
    SPOT_QUOTA = 'MaxSpotInstanceCountExceeded'
    VCPU_QUOTA = 'VcpuLimitExceeded'
    INSTANCE_CAPACITY = 'InsufficientInstanceCapacity'
    SPOT_CAPACITY = 'InsufficientSpotCapacity'


class OtherLaunchRefusal(StrEnum):
    UNKNOWN = 'unknown code'
    BLOCKED = 'Blocked'
    AUTH_FAILURE = 'AuthFailure'
    INVALID_CLIENT_TOKEN = 'InvalidClientTokenId'
    UNRECOGNIZED_CLIENT = 'UnrecognizedClientException'
    BAD_SIGNATURE = 'SignatureDoesNotMatch'
    EXPIRED_TOKEN = 'ExpiredToken'
    EXPIRED_TOKEN_EXCEPTION = 'ExpiredTokenException'
    UNAUTHORIZED_OPERATION = 'UnauthorizedOperation'
    ACCESS_DENIED = 'AccessDenied'
    ACCESS_DENIED_EXCEPTION = 'AccessDeniedException'
    UNSUPPORTED = 'Unsupported'
    INVALID_INSTANCE_TYPE = 'InvalidInstanceType'
    INSTANCE_TYPE_NOT_FOUND = 'InvalidInstanceType.NotFound'
    REQUEST_LIMIT = 'RequestLimitExceeded'
    REQUEST_TIMEOUT = 'RequestTimeout'
    SERVICE_UNAVAILABLE = 'ServiceUnavailable'
    INTERNAL_ERROR = 'InternalError'
    INTERNAL_FAILURE = 'InternalFailure'
    SERVER_INTERNAL = 'ServerInternal'
    UNAVAILABLE = 'Unavailable'


LAUNCH_REFUSAL_REASONS = {
    OtherLaunchRefusal.BLOCKED: 'The account is blocked.',
    OtherLaunchRefusal.AUTH_FAILURE: 'AWS could not authenticate the launch credentials.',
    OtherLaunchRefusal.INVALID_CLIENT_TOKEN: 'AWS rejected the launch credentials.',
    OtherLaunchRefusal.UNRECOGNIZED_CLIENT: 'AWS rejected the launch credentials.',
    OtherLaunchRefusal.BAD_SIGNATURE: 'AWS rejected the request signature.',
    OtherLaunchRefusal.EXPIRED_TOKEN: 'The launch credentials expired.',
    OtherLaunchRefusal.EXPIRED_TOKEN_EXCEPTION: 'The launch credentials expired.',
}


class LaunchRowEvidence(Enum):
    LAUNCHED = 'launched'
    NO_ATTEMPT = 'no attempt'


def classify_launch_row(
    row: Mapping[str, object], requested_attempts: Set[str],
) -> LaunchRowEvidence | NormalLaunchRefusal | OtherLaunchRefusal:
    """A fallback counts only when its ID identifies an attempt without a launch request."""
    result = row.get('result')
    match result:
        case 'launched':
            return LaunchRowEvidence.LAUNCHED
        case 'refused' | 'fallback':
            if result == 'fallback':
                attempt = row.get('attempt')
                if not isinstance(attempt, str) or not attempt or attempt in requested_attempts:
                    return LaunchRowEvidence.NO_ATTEMPT
            code = row.get('error_code')
            if code in NormalLaunchRefusal:
                return NormalLaunchRefusal(code)
            if code in OtherLaunchRefusal:
                return OtherLaunchRefusal(code)
            # A fallback can contain a local reason, such as the end of a capacity search.
            return OtherLaunchRefusal.UNKNOWN if result == 'refused' else LaunchRowEvidence.NO_ATTEMPT
        case 'finished':
            return LaunchRowEvidence.NO_ATTEMPT
        case _:
            return LaunchRowEvidence.NO_ATTEMPT


class CloudGatesOff(TypedDict):
    kind: Literal['off']


class InvalidCloudGateSetting(TypedDict):
    kind: Literal['invalid']


class NoLaunchEvidence(TypedDict):
    kind: Literal['no-evidence']


class LaunchesWorking(TypedDict):
    kind: Literal['working']
    last_good_at: float
    latest_attempt_at: float


class LaunchesRefused(TypedDict):
    kind: Literal['refused']
    code: OtherLaunchRefusal
    reason: str
    first_at: float
    latest_attempt_at: float
    count: int
    last_good_at: NotRequired[float]


type LaunchState = CloudGatesOff | InvalidCloudGateSetting | NoLaunchEvidence | LaunchesWorking | LaunchesRefused


class QuotaRequestColumns(TypedDict):
    wanted: str
    request: QuotaRequestOutcome | Literal['not measured', '—']
    age: str
    detail: NotRequired[str]
    note: NotRequired[str]
    history_missing: NotRequired[Literal[True]]


class GpuQuotaSummary(TypedDict):
    target_vcpus: int
    # Each region whose newest G and VT request AWS still shows open, in every row, shown or not.
    open_regions: list[str]


class QuotaHistoryData(TypedDict):
    standard: dict[str, QuotaRequestColumns]
    gpu: dict[str, QuotaRequestColumns]
    gpu_summary: GpuQuotaSummary


class UnbilledHoursRowData(TypedDict):
    kind: Literal['unbilled']
    region: str
    cells: list[str]


class ComparedHoursRowData(TypedDict):
    kind: Literal['compared']
    region: str
    cells: list[str]
    billed: float
    recorded: float
    difference_tenths: int
    limit_result: Literal['within_limit', 'higher_bill', 'lower_bill']


class HoursComparisonData(TypedDict):
    kind: Literal['comparison']
    rows: list[ComparedHoursRowData | UnbilledHoursRowData]
    limit_percent: str


class HoursComparisonUnavailableData(TypedDict):
    kind: Literal['unavailable']
    reason: str


class PageData(TypedDict):
    read_at: int
    render_seconds: float
    launch_state: LaunchState
    spend: SpendData
    # A Spend line for each day that a late bill change put over the daily limit.
    limit_notes: list[str]
    late_bill: LateBillData
    # Every region a table shows, for the region filter.
    regions: list[str]
    region_names: dict[str, str]
    # The request amounts the user saved on the page, by type group and region.
    quota_amounts: quota_amounts.Amounts
    snapshot: list[SnapshotLine]
    prices: list[TableRowsData]
    placement_scores: TableData
    quotas: list[TableRowsData]
    quota_history: QuotaHistoryData
    cached_spot_status: dict[str, Literal['read failed', 'old']]
    runs: list[RunCostData]
    hours: HoursComparisonData | HoursComparisonUnavailableData


def table_rows_data(table: spot_table.Table) -> TableRowsData:
    return {'headers': list(table.headers), 'right': sorted(table.right),
            'rows': [list(row) for row in table.rows], 'region_axis': table.region_axis,
            'values': [[float(value) if value is not None else None for value in row] for row in table.values],
            'not_sold': [list(cell) for cell in sorted(table.not_sold)]}


def table_data(table: spot_table.Table) -> TableData:
    return {'title': table.title, **table_rows_data(table)}


def hours_row_data(row: spot_table.MachineHoursRow) -> ComparedHoursRowData | UnbilledHoursRowData:
    check = row.check
    billed = check.billed_hours
    recorded = round(check.box_hours, 1)
    if billed is None:
        return {'kind': 'unbilled', 'region': row.region, 'cells': [row.size, row.region, '—', f'{recorded:.1f}', '—', '—']}
    difference = round(billed - check.box_hours, 1)
    limit_result: Literal['within_limit', 'higher_bill', 'lower_bill'] = 'within_limit'
    if check.hours_gap_over:
        limit_result = 'higher_bill' if billed > check.box_hours else 'lower_bill'
    if difference:
        shown_difference = f'{difference:+.1f}'
    else:
        shown_difference = 'less than 0.1 hours' if check.hours_gap_over else '0.0'
    reserved = check.hana_reserved_hours
    cells = [row.size, row.region, f'{billed:.1f}', f'{recorded:.1f}', shown_difference,
             f'{reserved:.1f}' if billed >= check.box_hours and reserved > 0 else '—']
    return {'kind': 'compared', 'region': row.region, 'cells': cells, 'billed': float(billed),
            'recorded': float(check.box_hours), 'difference_tenths': int(difference * 10), 'limit_result': limit_result}


def placement_score_table(regions: Sequence[str], readings: Sequence[ledger.SpotPlacementReading],
                          now: int) -> spot_table.Table:
    columns = (
        (ledger.SpotPlacementTypeSet.GATE_32_VCPU, 8, '32 vCPU (8 boxes)'),
        (ledger.SpotPlacementTypeSet.ALL_GATE_TYPES, 8, 'All types (8 boxes)'),
        (ledger.SpotPlacementTypeSet.ALL_GATE_TYPES, 20, 'All types (20 boxes)'),
    )
    displayed = {(types, boxes) for types, boxes, _ in columns}
    first = now - ledger.SPOT_PLACEMENT_RETENTION_SECONDS
    locations: set[ledger.SpotPlacementLocation] = {ledger.SpotPlacementRegion(region) for region in regions}
    current_types: dict[ledger.SpotPlacementTypeSet, tuple[str, ...]] = {}
    attempts: dict[tuple[ledger.SpotPlacementScope, ledger.SpotPlacementTypeSet, int, str],
                   ledger.SpotPlacementReading] = {}
    scores: defaultdict[tuple[ledger.SpotPlacementLocation, ledger.SpotPlacementTypeSet, int],
                        list[tuple[int, int]]] = defaultdict(list)
    for reading in sorted(readings, key=lambda row: row.at, reverse=True):
        if not first <= reading.at <= now:
            continue
        request = reading.request
        if (request.type_set, request.boxes) not in displayed:
            continue
        if current_types.setdefault(request.type_set, request.instance_types) != request.instance_types:
            continue
        for region in request.regions:
            locations.add(ledger.SpotPlacementRegion(region))
            _ = attempts.setdefault((request.scope, request.type_set, request.boxes, region), reading)
        if isinstance(reading, ledger.SpotPlacementSample):
            for entry in reading.scores:
                locations.add(entry.location)
                scores[entry.location, request.type_set, request.boxes].append((reading.at, entry.score))

    def cell(location: ledger.SpotPlacementLocation, types: ledger.SpotPlacementTypeSet, boxes: int) -> str:
        zonal = isinstance(location, ledger.SpotPlacementZone)
        if zonal and boxes != 8:
            return 'Not sampled'
        scope = ledger.SpotPlacementScope.ZONE if zonal else ledger.SpotPlacementScope.REGION
        attempt = attempts.get((scope, types, boxes, location.region))
        observed = scores.get((location, types, boxes), [])
        if not observed:
            return f'Missing ({attempt.reason})' if isinstance(attempt, ledger.SpotPlacementFailure) else 'Missing'
        at, latest = observed[0]
        stale = now - at >= 2 * 3600 or (attempt is not None and attempt.at > at)
        prefix = 'Stale: ' if stale else ''
        return f'{prefix}{latest} / {median(score for _, score in observed):g} / {len(observed)}'

    rows = tuple((place.region, place.zone_id if isinstance(place, ledger.SpotPlacementZone) else 'Region',
                  *(cell(place, types, boxes) for types, boxes, _ in columns))
                 for place in sorted(locations, key=lambda place: (region_filter_key(place.region),
                                     place.zone_id if isinstance(place, ledger.SpotPlacementZone) else '')))
    headers = ('Region', 'Location', *(label for _, _, label in columns))
    return spot_table.Table('Spot placement scores', headers, frozenset(range(2, len(headers))), rows, 'rows')


def gate_time_price_table(comparisons: Sequence[run_cost.GateTimeComparison]) -> spot_table.Table:
    """Show the run costs and the time price that makes the 32-vCPU box cheaper."""
    def cells(estimate: run_cost.GateRunEstimate | run_cost.NoPricedGateVariant) -> tuple[str, str, str, str]:
        if isinstance(estimate, run_cost.NoPricedGateVariant):
            return '—', '—', '—', '—'
        minutes = estimate.median_minutes
        return (estimate.instance_type, f'{estimate.spot_usd_per_hour:.4f}',
                f'{minutes:.1f}' if isinstance(minutes, Decimal) else 'no measurement',
                f'{estimate.usd_per_run:.4f}')

    def break_even(row: run_cost.GateTimeComparison) -> str:
        result = run_cost.gate_break_even(row.small, row.large)
        if isinstance(result, run_cost.BreakEvenCondition):
            return result.value
        direction = 'more' if result.faster_32_vcpu else 'less'
        return f'{result.usd_per_minute:.4f} or {direction}'

    headers = ('Region', '16 vCPU type', '16 vCPU Spot (USD/h)', '16 vCPU median (min)', '16 vCPU run (USD)',
               '32 vCPU type', '32 vCPU Spot (USD/h)', '32 vCPU median (min)', '32 vCPU run (USD)',
               '32 vCPU break-even (USD/min)')
    rows = tuple((row.region, *cells(row.small), *cells(row.large), break_even(row))
                 for row in sorted(comparisons, key=lambda row: region_filter_key(row.region)))
    gate = read_step_names().shown('gate')
    return spot_table.Table(f'32-vCPU {gate} break-even', headers, frozenset((2, 3, 4, 6, 7, 8, 9)), rows, 'rows')


def without_prices(table: spot_table.Table) -> spot_table.Table:
    """Omit the Spot price and estimate that the Prices and quotas card shows."""
    keep = [index for index, header in enumerate(table.headers)
            if header not in (spot_table.SPOT_HEADER, spot_table.ESTIMATE_HEADER)]
    return replace(table, headers=tuple(table.headers[index] for index in keep),
                   right=frozenset(position for position, index in enumerate(keep) if index in table.right),
                   rows=tuple(tuple(row[index] for index in keep) for row in table.rows))


def card_tile(label: str, card: aws_spend.CardSpend, note: str, words: Sequence[str] = ()) -> SpendTile:
    """Build a tile from the amounts rounded to cents."""
    total = f'${card.used + card.fixed + card.booked:.2f}'
    tile: SpendTile = {
        'label': label, 'usd': total, 'note': note, 'inside': 'inside the daily limit',
        'outside': {'usd': f'${card.outside:.2f}', 'label': 'outside the daily limit'},
        'breakdown': [{'label': 'Used', 'usd': f'${card.used:.2f}', 'kind': ''},
                      {'label': 'Fixed', 'usd': f'${card.fixed:.2f}', 'kind': ''},
                      {'label': 'Hana storage', 'usd': f'${card.hana_storage:.2f}', 'kind': 'sub'},
                      {'label': 'Booked rest of running machines', 'usd': f'${card.booked:.2f}', 'kind': ''},
                      {'label': 'Total', 'usd': total, 'kind': 'total'}]}
    if words:
        tile['title'] = 'Outside the daily limit: ' + '; '.join(words)
    return tile


def spend_per_run(total: Decimal, runs: int) -> str:
    return f'${total / runs:.3f}' if runs else ''


def day_tile(label: str, day: str, spend: aws_spend.Spend, *, past: bool = False,
             limit_changes: Sequence[aws_spend.LimitChange] = ()) -> SpendTile:
    """A past day shows the AWS bill so far and the highest daily limit of that day (List 1042)."""
    found = next((row for row in spend.days if row.day == day), None)
    if found is None:
        return {'label': label, 'period': day, 'usd': '—', 'status': 'no spend day yet',
                'note': f'UTC {day}: no spend day yet'}
    if found.provisional_bill or (past and found.bill_so_far is not None):
        source = 'AWS bill so far (it can still change), of'
    else:
        source = 'AWS bill of' if found.source == 'AWS bill' else 'estimate of'
    limit = aws_spend.highest_daily_limit(limit_changes, spend.daily_limit, day) if past else spend.daily_limit
    of_limit = f'{source} the ${limit:.2f} daily limit' + (' (the highest limit that day)' if past else '')
    outside = found.outside_daily_limit
    runs = (f'{found.runs} gate runs.' if not outside.runs
            else f'{found.runs - outside.runs} gate runs inside the limit, {outside.runs} outside.')
    unrounded = aws_spend.day_card(found, bill_so_far=past)
    card = unrounded.rounded()
    tile = card_tile(label, card, f'UTC {day}, {of_limit}. {runs}', outside.words)
    total_runs = max(found.runs, outside.runs)
    tile['period'] = day
    tile['readout'] = {'kind': 'day', 'inside_runs': total_runs - outside.runs, 'outside_runs': outside.runs,
                       'runs': total_runs, 'total_usd': f'${card.total():.2f}',
                       'per_run': spend_per_run(unrounded.total(), total_runs)}
    return tile


def hourly_spend_points(charges: Sequence[ledger.ChargedInterval], now: int) -> list[tuple[int, Decimal]]:
    """Sample accrued USD at elapsed seconds from the start of the UTC day."""
    start = now - now % 86400
    if not charges or now == start:
        return []
    times = (*range(start, now, 3600), now)
    return [(at - start, ledger.period_cost(charges, start, at)) for at in times]


def month_hourly_spend_points(charges: Sequence[ledger.ChargedInterval], now: int,
                              outside_sources: frozenset[str], shown_total: Decimal) -> list[tuple[int, Decimal]]:
    """Round each accrued part as the day card does, up to the shown day total."""
    if not charges:
        return []
    inside = tuple(charge for charge in charges if charge.kind == 'instance' and charge.source not in outside_sources)
    outside = tuple(charge for charge in charges if charge.kind == 'instance' and charge.source in outside_sources)
    fixed = tuple(charge for charge in charges if charge.kind != 'instance')
    start = now - now % 86400
    points: list[tuple[int, Decimal]] = []
    zero = Decimal(0)
    accrued = zero
    for at in range(start + 3600, now, 3600):
        card = aws_spend.CardSpend(ledger.period_cost(inside, start, at), ledger.period_cost(fixed, start, at),
                                  zero, zero, ledger.period_cost(outside, start, at))
        accrued = min(shown_total, max(accrued, card.rounded().total()))
        points.append((at - start, accrued))
    return points


def spend_chart(points: list[tuple[int, Decimal]], end_hour: int, limit: Decimal, end_label: str, *,
                month_forecast: Decimal | None = None) -> SpendChart:
    """Anchor the forecast line at the last spend point."""
    last_at, last = points[-1]
    remaining = end_hour * 3600 - last_at
    if month_forecast is None:
        count = len(points)
        time_sum = sum(at for at, _ in points)
        amount_sum = sum((usd for _, usd in points), Decimal(0))
        variance = count * sum(at * at for at, _ in points) - time_sum * time_sum
        covariance = count * sum((at * usd for at, usd in points), Decimal(0)) - time_sum * amount_sum
        slope_numerator = max(Decimal(0), covariance)
        projection = last * variance + slope_numerator * remaining
        # Compare before division to keep the exact limit check.
        over_limit = projection >= limit * variance
        forecast = projection / variance
        intercept = (last * variance - slope_numerator * last_at) / variance
    else:
        forecast = month_forecast
        over_limit = forecast >= limit
        intercept = last - (forecast - last) * last_at / remaining
    words = ' inside the limit' if month_forecast is None and not over_limit else ''
    over = ', over the limit' if over_limit else ''
    return {'points': [(at / 3600, float(usd)) for at, usd in points], 'end_hour': end_hour, 'limit': float(limit),
            'trend_start': float(intercept), 'trend_end': float(forecast), 'over_limit': over_limit,
            'forecast': f'Forecast ${forecast:.2f}{words} at {end_label}{over}'}


def spend_data(spend: aws_spend.Spend | aws_config.MeasurementUnavailable, now: int, pace_days: int,
               limit_changes: Sequence[aws_spend.LimitChange] = ()) -> SpendData:
    """Show UTC day amounts and the month to date in the Spend card."""
    if isinstance(spend, aws_config.MeasurementUnavailable):
        return {'unavailable': f'AWS spend unavailable: {spend.reason}.', 'tiles': [], 'forecast': ''}
    today = datetime.fromtimestamp(now, UTC).date()
    today_key = today.isoformat()
    tiles = [day_tile('Today', today_key, spend),
             day_tile('Yesterday', (today - timedelta(days=1)).isoformat(), spend, past=True, limit_changes=limit_changes)]
    today_charges = tuple(charge for day in spend.days if day.day == today_key
                          for charge in day.intervals)
    daily_points = hourly_spend_points(tuple(charge for charge in today_charges
                                            if charge.source not in spend.outside_daily_limit_sources), now)
    if daily_points:
        tiles[0]['chart'] = spend_chart(daily_points, 24, spend.daily_limit, '24:00 UTC')
    days = tuple(day for day in spend.days if day.day <= today_key)
    month = aws_spend.month_spend(days, today, pace_days)
    period = f'{today:%Y-%m}'
    if month is None:
        tiles.append({'label': 'Month to date', 'period': period, 'usd': '—', 'status': 'no billed day yet',
                      'note': f'UTC {period}: no billed day yet'})
        return {'unavailable': '', 'tiles': tiles, 'forecast': ''}
    month_days = tuple(day for day in days if day.day.startswith(period))
    words = tuple(dict.fromkeys(words for day in month_days for words in day.outside_daily_limit.words))
    tile = card_tile('Month to date', month.card, f'UTC {period}, of the ${spend.monthly_limit:.2f} monthly limit. '
                     + 'The monthly limit counts both amounts.', words)
    runs = sum(max(day.runs, day.outside_daily_limit.runs) for day in month_days)
    tile['period'] = period
    unrounded = sum((aws_spend.day_card(day, bill_so_far=day.day < today_key).total() for day in month_days), Decimal(0))
    tile['readout'] = {'kind': 'month', 'runs': runs, 'total_usd': f'${month.to_date:.2f}',
                       'per_run': spend_per_run(unrounded, runs)}
    points = [(0, Decimal(0))]
    accrued = Decimal(0)
    for day in aws_spend.month_days(month_days, today):
        day_of_month = date.fromisoformat(day.day).day
        if day.day < today_key:
            accrued += day.card.total()
            points.append((day_of_month * 86400, accrued))
            continue
        day_start = (day_of_month - 1) * 86400
        points.extend((day_start + at, accrued + amount)
                      for at, amount in month_hourly_spend_points(today_charges, now,
                          spend.outside_daily_limit_sources, day.card.total()))
        at = day_start + now % 86400
        if points[-1][0] == at:
            points[-1] = (at, month.to_date)
        else:
            points.append((at, month.to_date))
    if len(points) > 1:
        last_day = today.replace(day=calendar.monthrange(today.year, today.month)[1])
        tile['chart'] = spend_chart(points, last_day.day * 24, spend.monthly_limit, f'{last_day:%b} {last_day.day}',
                                    month_forecast=month.forecast)
    tiles.append(tile)
    sample = 'the last day with a bill' if month.billed_days == 1 else f'the last {month.billed_days} days with a bill'
    forecast = (f'Month forecast: ${month.forecast:.2f} at ${month.pace:.2f} a day, the average of {sample}. '
                f'32-CPU gate compute is {month.gate_share:.0%} of the spend on {sample}.')
    return {'unavailable': '', 'tiles': tiles, 'forecast': forecast}


def launch_state(records: Sequence[Mapping[str, object]], gate_switch: aws_config.AwsSwitch) -> LaunchState:
    """Show the switch state or the latest launch evidence."""
    if isinstance(gate_switch, aws_config.AwsOff):
        return {'kind': 'off'}
    if isinstance(gate_switch, aws_config.AwsSwitchUnusable):
        return {'kind': 'invalid'}
    return launch_evidence(records)


def launch_evidence(records: Sequence[Mapping[str, object]]) -> NoLaunchEvidence | LaunchesWorking | LaunchesRefused:
    """Read the rows newest first. The newest good launch ends the read; the refusals after it are the current run.

    A capacity or price refusal does not end the run. The run starts at its oldest refusal and shows the newest code.
    """
    requested_attempts = {attempt for row in records if row.get('result') in ('launched', 'refused')
                          and isinstance(attempt := row.get('attempt'), str) and attempt}
    latest_attempt_at: float | None = None
    last_good_at: float | None = None
    refusals: list[tuple[float, OtherLaunchRefusal, object]] = []
    for row in reversed(sorted(records, key=lambda row: float(str(row['time'])))):
        evidence = classify_launch_row(row, requested_attempts)
        if evidence is LaunchRowEvidence.NO_ATTEMPT:
            continue
        at = float(str(row['time']))
        if latest_attempt_at is None:
            latest_attempt_at = at
        if evidence is LaunchRowEvidence.LAUNCHED:
            last_good_at = at
            break
        if isinstance(evidence, OtherLaunchRefusal):
            refusals.append((at, evidence, row.get('attempt')))
    if latest_attempt_at is None:
        return {'kind': 'no-evidence'}
    if not refusals:
        if last_good_at is None:
            return {'kind': 'no-evidence'}
        return {'kind': 'working', 'last_good_at': last_good_at, 'latest_attempt_at': latest_attempt_at}
    # One attempt with several refusal rows counts once. A row without an attempt ID counts by itself.
    named = {attempt for _, _, attempt in refusals if isinstance(attempt, str) and attempt}
    count = len(named) + sum(not (isinstance(attempt, str) and attempt) for _, _, attempt in refusals)
    code = refusals[0][1]
    refused: LaunchesRefused = {
        'kind': 'refused', 'code': code, 'latest_attempt_at': latest_attempt_at,
        'reason': LAUNCH_REFUSAL_REASONS.get(code, 'The launch could not proceed.'),
        'first_at': refusals[-1][0], 'count': count,
    }
    if last_good_at is not None:
        refused['last_good_at'] = last_good_at
    return refused


class QuotaRequestOutcome(StrEnum):
    GRANTED = 'granted'
    OPEN = 'open'
    STATUS_UNKNOWN = 'status unknown'


class AppliedQuotaUnavailable(Enum):
    NOT_MEASURED = 'not measured'


def quota_request_outcome(request: quota_requests.QuotaRequest, applied: Decimal | AppliedQuotaUnavailable,
                          wanted: Decimal) -> QuotaRequestOutcome:
    if isinstance(applied, Decimal) and applied >= wanted:
        return QuotaRequestOutcome.GRANTED
    if request.status is quota_requests.QuotaRequestStatus.UNKNOWN:
        return QuotaRequestOutcome.STATUS_UNKNOWN
    return QuotaRequestOutcome.OPEN


def quota_request_age(request: quota_requests.QuotaRequest, now: int) -> str:
    stamp = request.created_at if isinstance(request.created_at, datetime) else request.updated_at
    if not isinstance(stamp, datetime) or (seconds := now - stamp.timestamp()) < 0:
        return 'age unknown'
    hours = int(seconds // 3600)
    if hours >= 24:
        days = hours // 24
        return f'{days} day' + ('s' if days != 1 else '')
    if hours == 0:
        return 'less than 1 hour'
    return f'{hours} hour' + ('s' if hours != 1 else '')


def quota_request_note(reason: str) -> str:
    if reason.startswith('The AWS plan key is locked.'):
        return 'The plan identity is locked. Run github-warmup on natedev.'
    if reason.startswith('The AWS plan key is missing.'):
        return 'The plan identity is missing.'
    if reason == 'The quota request history deadline expired.':
        return 'The quota request history read timed out.'
    return 'The page could not measure quota request history.'


def quota_request_columns(reading: quota_requests.QuotaRequestReading,
                          applied: Decimal | AppliedQuotaUnavailable, now: int) -> QuotaRequestColumns:
    # The columns show only a request that AWS has not closed.
    if isinstance(reading, quota_requests.QuotaRequest) and reading.status not in quota_requests.CLOSED_QUOTA_REQUEST_STATUSES:
        wanted = reading.requested_vcpus
        outcome = quota_request_outcome(reading, applied, wanted)
        columns: QuotaRequestColumns = {'wanted': f'{wanted:f}', 'request': outcome, 'age': quota_request_age(reading, now)}
        if outcome is QuotaRequestOutcome.STATUS_UNKNOWN:
            columns.update(request='not measured', detail=outcome)
        return columns
    unavailable: QuotaRequestColumns = {'wanted': '—', 'request': 'not measured', 'age': '—'}
    if isinstance(reading, quota_requests.NoQuotaRequest | quota_requests.QuotaRequest):
        unavailable['request'] = '—'
    elif isinstance(reading, quota_requests.QuotaRequestReadFailed):
        unavailable['detail'] = 'request read failed'
    elif reading.reason == 'The snapshot has no quota request history for this region.':
        unavailable['history_missing'] = True
    else:
        unavailable['note'] = quota_request_note(reading.reason)
    return unavailable


def quota_history_data(tables: spot_table.SpotTables, now: int) -> QuotaHistoryData:
    standard, gpu = (
        {row[0]: value if isinstance(value := numbers[1], Decimal) else AppliedQuotaUnavailable.NOT_MEASURED
         for row, numbers in zip(table.rows, table.values, strict=True)}
        for table in tables.quotas
    )
    open_regions: list[str] = []
    data: QuotaHistoryData = {'standard': {}, 'gpu': {},
                             'gpu_summary': {'target_vcpus': tables.gpu_quota_needed, 'open_regions': open_regions}}
    for history in tables.quota_requests:
        region = history.region
        request = history.gpu
        data['standard'][region] = quota_request_columns(history.standard, standard[region], now)
        data['gpu'][region] = quota_request_columns(request, gpu[region], now)
        if (isinstance(request, quota_requests.QuotaRequest)
                and request.status not in quota_requests.CLOSED_QUOTA_REQUEST_STATUSES
                and request.status is not quota_requests.QuotaRequestStatus.UNKNOWN):
            open_regions.append(region)
    return data


GATE_SWITCH_ON = aws_config.AwsOn()


def page_data(tables: spot_table.SpotTables, spend: SpendData, now: int,
              placement_readings: Sequence[ledger.SpotPlacementReading] = (), *,
              launch_records: Sequence[Mapping[str, object]] = (), limit_notes: Sequence[str] = (),
              late_bill: LateBillData = NO_LATE_BILL,
              gate_switch: aws_config.AwsSwitch = GATE_SWITCH_ON,
              saved_amounts: quota_amounts.Amounts | None = None) -> PageData:
    # The billed hours table can add a region that is no longer a candidate.
    placement = placement_score_table(tuple(read.region for read in tables.regions), placement_readings, now)
    regions = {row[0] for row in placement.rows} | tables.hours.checked_regions
    hours: HoursComparisonData | HoursComparisonUnavailableData
    if isinstance(tables.hours, spot_table.HoursComparison):
        percent = format(tables.hours.max_gap_ratio, '%').removesuffix('%')
        if '.' in percent:
            percent = percent.rstrip('0').rstrip('.')
        hours = {'kind': 'comparison', 'rows': [hours_row_data(row) for row in tables.hours.rows],
                 'limit_percent': f'{percent}%'}
    else:
        hours = {'kind': 'unavailable', 'reason': tables.hours.reason}
    return {
        'read_at': now,
        'render_seconds': 0.0,
        'launch_state': launch_state(launch_records, gate_switch),
        'spend': spend,
        'limit_notes': list(limit_notes),
        'late_bill': late_bill,
        'regions': sorted(regions, key=region_filter_key),
        'region_names': {region: AWS_REGION_NAMES[region] for region in regions if region in AWS_REGION_NAMES},
        'quota_amounts': saved_amounts or quota_amounts.empty(),
        'snapshot': [{'region': region, 'text': text} for region, text in tables.snapshot_rows],
        'prices': [table_rows_data(table) for table in tables.prices],
        'placement_scores': table_data(placement),
        'quotas': [table_rows_data(table) for table in tables.quotas],
        'quota_history': quota_history_data(tables, now),
        'cached_spot_status': {read.region: 'read failed' if read.failure else 'old'
                               for read in tables.regions if read.failure or read.stale},
        'runs': [{'scope': costs.scope.name, 'label': costs.scope.label, 'noun': costs.scope.noun,
                  'explanation': costs.explanation,
                  'tables': [table_data(without_prices(table)) for table in costs.tables],
                  'prices': [table_rows_data(costs.gate_prices)],
                  'estimates': [{'region': entry.region, 'summary': costs.summary_of(entry)} for entry in costs.estimates],
                  'no_estimate': costs.summary_of(None),
                  'refused': table_data(costs.refused), 'launched': table_data(costs.launched)}
                 for costs in tables.runs],
        'hours': hours,
    }


def output_folder() -> Path:
    return Path(os.path.expandvars(conf.read('aws_page').text('output_folder'))).expanduser()


def quota_help() -> str:
    """Render the shared instructions with a link to the case list."""
    link = escape(console_help.CASE_LIST_URL)
    steps: list[str] = []
    for step in console_help.QUOTA_CASE_STEPS:
        text = escape(step).replace(link, f'<a href="{link}">{link}</a>')
        steps.append(f'<li>{text}</li>')
    return '<ol>' + ''.join(steps) + f'</ol>\n<p>{escape(console_help.WRONG_ACCOUNT)}</p>'


def changed_days(watched: Sequence[ledger.WatchedChargeDay]) -> list[tuple[str, ledger.SettledChargeChanged]]:
    return sorted((day.day, settlement) for day in watched
                  if isinstance(settlement := day.settlement, ledger.SettledChargeChanged))


def late_bill_data(watched: Sequence[ledger.WatchedChargeDay]) -> LateBillData:
    """Summarize the settled days that AWS changed later; nate approved the section on Dec 1 (List 1085)."""
    changed = changed_days(watched)
    if not changed:
        return NO_LATE_BILL
    settled = sum(isinstance(day.settlement, (ledger.SettledChargeUnchanged, ledger.SettledChargeChanged))
                  for day in watched)
    total = sum((change.difference_usd for _, change in changed), Decimal(0))
    largest_day, largest = max(changed, key=lambda item: abs(item[1].difference_usd))
    return {'summary': f'{len(changed)} of {settled} settled days changed later: {total:+.2f} in total, '
                       + f'the largest {largest.difference_usd:+.2f} on {largest_day}.',
            'rows': [[day, f'{change.settled_usd:.2f}', f'{change.newest_usd:.2f}', f'{change.difference_usd:+.2f}']
                     for day, change in changed]}


def late_limit_notes(watched: Sequence[ledger.WatchedChargeDay], limit: Decimal) -> list[str]:
    """Name each day that a late bill change put over the daily limit: the one late change with an action."""
    return [f'{day} went over the daily limit after AWS settled it: USD {change.newest_usd:.2f} against '
            + f'{limit:.2f}. Look at the AWS bill for that day.'
            for day, change in changed_days(watched) if change.settled_usd <= limit < change.newest_usd]


def waiting_quota_requests(directory: Path) -> str:
    """Render the saved requests without calling AWS."""
    try:
        snapshot = quota_requests.read(directory)
        if not snapshot.requests:
            return ''
        as_of = quota_requests.shown_time(snapshot.read_at)
        rows: list[str] = []
        for request in snapshot.requests:
            quota_url = escape(console_help.quota_page_url(request.region, request.quota_code))
            updated = escape(quota_requests.shown_time(request.updated_at))
            rows.append(
                f'<tr><td>{escape(request.region)}</td>'
                + f'<td><a href="{quota_url}">{escape(request.quota_name)}</a></td>'
                + f'<td class="n">{escape(request.asked_vcpus)}</td><td>{escape(request.status)}</td>'
                + f'<td>{updated}</td></tr>')
    except FileNotFoundError:
        command = f'<code>{escape(console_help.QUOTA_STATUS_COMMAND)}</code>'
        return '<p>' + escape(console_help.NO_SAVED_QUOTA_REQUESTS).format(command=command) + '</p>'
    except (OSError, ValueError, OverflowError):
        return '<p>' + escape(console_help.QUOTA_REQUESTS_READ_FAILURE) + '</p>'
    case_list = f'<a href="{escape(console_help.CASE_LIST_URL)}">{escape(console_help.CASE_LIST_LABEL)}</a>'
    intro = (escape(console_help.QUOTA_RECORD_TIME).format(time=escape(as_of)) + ' '
             + escape(console_help.QUOTA_CASE_STATUS).format(case_list=case_list))
    headers = ''.join(f'<th class="n">{escape(title)}</th>' if index == 2 else f'<th>{escape(title)}</th>'
                      for index, title in enumerate(console_help.QUOTA_REQUEST_COLUMNS))
    return ('<section class="card quota-requests" aria-labelledby="waiting-quota-title">'
            + f'<h3 id="waiting-quota-title">{escape(console_help.WAITING_QUOTA_HEADING)}</h3>'
            + f'<p>{intro}</p>'
            + '<div class="scroll"><table><thead><tr>' + headers
            + '</tr></thead><tbody>' + ''.join(rows) + '</tbody></table></div></section>')


def publish(directory: Path, now: int, folder: Path, *, settings_path: Path | None = None) -> Path:
    """Write the page with the tables of the local snapshot and run ledger."""
    started = time.perf_counter()
    configuration = conf.read(settings_path) if settings_path else conf.read_or_repository('aws_target')
    today = datetime.fromtimestamp(now, UTC).date().isoformat()
    source = settings_path or conf.path('aws_target')
    read = aws_spend.read_spend(source, directory, now, today)
    # One git log read of the settings file, about 50 ms: the daily limits of Yesterday (List 1042).
    spend = spend_data(read, now, configuration.whole('spend_pace_days'), aws_spend.daily_limit_changes(source))
    try:
        spending = aws_config.read_settings(configuration)
        watched = ledger.CostLedger(directory).read_charge_watch(spending, now)
        limit_notes = late_limit_notes(watched, spending.daily_limit_usd)
    except (OSError, ValueError):
        watched, limit_notes = (), []
    try:
        placement = ledger.read_spot_placement_scores(directory)
    except (OSError, ValueError, KeyError) as error:
        print(f'aws_page: Spot placement scores unavailable: {type(error).__name__}', file=sys.stderr)
        placement = ()
    values = cloud_gate.settings()
    gate_pricing = run_cost.read_gate_pricing_inputs(directory, now, values, configuration)
    tables = spot_table.spot_tables(directory, now, settings_path=settings_path, gate_pricing=gate_pricing)
    try:
        saved_amounts = quota_amounts.read(directory)
    except (OSError, ValueError) as error:
        print(f'aws_page: saved quota request amounts unavailable: {error}', file=sys.stderr)
        saved_amounts = None
    data = page_data(tables, spend, now, placement, launch_records=gate_pricing.launch_records,
                     limit_notes=limit_notes, late_bill=late_bill_data(watched),
                     gate_switch=aws_config.aws_switch(values),
                     saved_amounts=saved_amounts)
    comparisons = run_cost.gate_comparisons(directory, now, values, configuration, gate_pricing=gate_pricing)
    gate_time_price = table_data(gate_time_price_table(comparisons))
    regions = sorted(set(data['regions']).union(row[0] for row in gate_time_price['rows']), key=region_filter_key)
    gate_time_data = {'table': gate_time_price, 'regions': regions}
    source = console_theme.with_theme(Path(__file__).with_name(PAGE_NAME).read_text(encoding='utf-8'))
    requests = waiting_quota_requests(directory)
    source = record_table.with_empty_result(source)
    # A '</' in a cell must not end the script element.
    data['render_seconds'] = time.perf_counter() - started
    page = (page_frame.template(source, 'AWS', 'aws')
            .replace('__AWS_PRICES_DATA__', json.dumps(data).replace('</', '<\\/'), 1)
            .replace('__AWS_QUOTA_HELP__', quota_help(), 1)
            .replace('__AWS_GATE_TIME_DATA__', json.dumps(gate_time_data).replace('</', '<\\/'), 1)
            .replace('__AWS_QUOTA_REQUESTS__', requests, 1))
    page_path = folder / PAGE_NAME
    folder.mkdir(parents=True, exist_ok=True)
    write_text_atomic(page_path, page, new_file_mode=0o644)
    return page_path


def publish_configured() -> int:
    """Publish the page from the AWS target state folder; the hourly job calls this."""
    from scripts.build_targets.target_config import ssh_target_state_directory

    _ = publish(ssh_target_state_directory('aws'), int(time.time()), output_folder(), settings_path=conf.path('aws_target'))
    return 0


def page_url() -> str:
    """Return the page URL for config/console.conf without publishing it."""
    page = output_folder().resolve() / PAGE_NAME
    url = review_link.snapshot_url(review_link.review_root().resolve(), page)
    if not page.is_file():
        raise FileNotFoundError(f'AWS page is not available: {page}')
    return url


class Arguments(argparse.Namespace):
    command: str = 'link'


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description='Publish the AWS page, or print its link.')
    _ = parser.add_argument('command', choices=('publish', 'link'))
    if parser.parse_args(argv, namespace=Arguments()).command == 'publish':
        _ = publish_configured()
    print(page_url())
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
