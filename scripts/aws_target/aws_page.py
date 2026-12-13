"""Publish the spend, prices, quotas and run data for the AWS console page."""
from __future__ import annotations
try:
    with open(__file__[:__file__.rfind("/") + 1] + "../lib/package_root.py") as _package_root: exec(_package_root.read(), {"__file__": _package_root.name})
except FileNotFoundError:
    pass

import argparse
from calendar import monthrange
from collections import defaultdict
from collections.abc import Mapping, Sequence, Set
from concurrent.futures import ThreadPoolExecutor
from contextlib import suppress
import json
import os
import re
import subprocess
import sys
import time
from dataclasses import dataclass, replace
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from enum import Enum, StrEnum
from fractions import Fraction
from functools import partial
from html import escape
from pathlib import Path
from statistics import median
from typing import Literal, NotRequired, TypedDict

from scripts.alerts import aws_reads
from scripts.aws_target import (
    admin_secrets, aws_target, cloud_gate, config as aws_config, console_help, hana_image, ledger,
    quota_amounts, quota_requests, remote, run_cost, spend as aws_spend, spot_table, teardown,
)
from scripts.aws_target.aws_cli import AwsCli, AwsUnavailable, execute_command
from scripts.aws_target.aws_target import PLACEMENT_SCORE_ACTION, QUOTA_HISTORY_ACTION, ReadFailure, read_failure
from scripts.lib import conf, user_zone
from scripts.lib.atomic_file import write_text_atomic
from scripts.lib.build_steps import read_step_names
from scripts.lib.file_lock import exclusive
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
    # Only day tiles label their headline amount as inside the daily limit.
    inside: NotRequired[str]
    # Tiles with spend carry the amount outside the daily limit.
    outside: NotRequired['OutsidePart']
    # The Spend card uses these rows on load and refresh.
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
    # A 'sub' row shows part of the preceding cost. The total excludes these rows from its sum.
    kind: Literal['', 'sub', 'outside', 'total']


class LateBillData(TypedDict):
    # Empty when no settled day changed later; the page then hides the section.
    summary: str
    # Day, first amount, newest amount and change, oldest day first.
    rows: list[list[str]]


NO_LATE_BILL: LateBillData = {'summary': '', 'rows': []}


class MachineSizeRunGroup(TypedDict):
    runs: int
    time: str
    cost: str
    total_time: str
    total_cost: str


class MachineSizeRow(TypedDict):
    size: str
    next_gate: bool
    groups: list[MachineSizeRunGroup]


class MachineSizesData(TypedDict):
    days: int
    minimum: int
    rows: list[MachineSizeRow]


class SpendData(TypedDict):
    # Empty when the spend is available.
    unavailable: str
    # Today, yesterday and the month to date, in that order.
    tiles: list[SpendTile]
    forecast: str
    machine_sizes: NotRequired[MachineSizesData]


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


LAUNCH_REQUEST_RESULTS = ('launched', 'refused')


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
    reason: str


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


type ImagePeriod = Literal['day', 'week', 'month', 'year']
type ImageRepository = Literal['hana', 'claude_commands']


class StoredImage(TypedDict):
    image: str
    name: str
    created_at: str
    size_bytes: int


class RegionalImageRead(TypedDict):
    region: str
    read_at: int
    images: list[StoredImage]
    error: str


SNAPSHOT_READS = {
    'price': ('Spot price', 'ec2:DescribeSpotPriceHistory'),
    'Standard quota': ('Standard quota', 'servicequotas:GetServiceQuota'),
    'G and VT quota': ('G and VT quota', 'servicequotas:GetServiceQuota'),
}


class ImageStorageRow(TypedDict):
    region: str
    name: ImageRepository
    size_gib: str
    age_days: int
    replaced: bool
    costs: dict[ImagePeriod, list[int] | None]


class ImageStorageData(TypedDict):
    last_read_at: str
    last_read_label: str
    periods: dict[ImagePeriod, list[str]]
    rows: list[ImageStorageRow]
    errors: list[SnapshotLine]


class PageData(TypedDict):
    read_at: int
    render_seconds: float
    launch_state: LaunchState
    spend: SpendData
    # A Spend line for each day that a late bill change put over the daily limit.
    limit_notes: list[str]
    late_bill: LateBillData
    image_storage: NotRequired[ImageStorageData]
    # The configured regions for both filter rows.
    regions: list[str]
    region_names: dict[str, str]
    # The request amounts the user saved on the page, by type group and region.
    quota_amounts: quota_amounts.Amounts
    snapshot: list[SnapshotLine]
    prices: list[TableRowsData]
    placement_scores: TableData
    quotas: list[TableRowsData]
    quota_history: QuotaHistoryData
    cached_spot_status: dict[str, str]
    runs: list[RunCostData]
    hours: HoursComparisonData | HoursComparisonUnavailableData


def table_rows_data(table: spot_table.Table) -> TableRowsData:
    return {'headers': list(table.headers), 'right': sorted(table.right),
            'rows': [list(row) for row in table.rows], 'region_axis': table.region_axis,
            'values': [[float(value) if value is not None else None for value in row] for row in table.values],
            'not_sold': [list(cell) for cell in sorted(table.not_sold)]}


def table_data(table: spot_table.Table) -> TableData:
    return {'title': table.title, **table_rows_data(table)}


def _table_in_regions(table: spot_table.Table, regions: Set[str]) -> spot_table.Table:
    columns = [index for index, label in enumerate(table.headers)
               if table.region_axis != 'columns' or index == 0 or label in regions]
    region_column = 1 if table.region_axis == 'type-region-rows' else 0
    rows = [index for index, row in enumerate(table.rows)
            if table.region_axis == 'columns' or row[region_column] in regions]
    row_indexes = {old: new for new, old in enumerate(rows)}
    column_indexes = {old: new for new, old in enumerate(columns)}
    return replace(table, headers=tuple(table.headers[index] for index in columns),
                   right=frozenset(column_indexes[index] for index in table.right if index in column_indexes),
                   rows=tuple(tuple(table.rows[row][column] for column in columns) for row in rows),
                   values=tuple(tuple(table.values[row][column] for column in columns) for row in rows)
                   if table.values else (),
                   not_sold=frozenset((row_indexes[row], column_indexes[column]) for row, column in table.not_sold
                                      if row in row_indexes and column in column_indexes))


def hours_row_data(row: spot_table.MachineHoursRow) -> ComparedHoursRowData | UnbilledHoursRowData:
    check = row.check
    billed = check.billed_hours
    recorded = round(check.box_hours, 1)
    if billed is None:
        return {'kind': 'unbilled', 'region': row.region, 'cells': [row.size, row.region, '—', f'{recorded:.1f}', '—']}
    difference = round(billed - check.box_hours, 1)
    limit_result: Literal['within_limit', 'higher_bill', 'lower_bill'] = 'within_limit'
    if check.hours_gap_over:
        limit_result = 'higher_bill' if billed > check.box_hours else 'lower_bill'
    if difference:
        shown_difference = f'{difference:+.1f}'
    else:
        shown_difference = 'less than 0.1 hours' if check.hours_gap_over else '0.0'
    cells = [row.size, row.region, f'{billed:.1f}', f'{recorded:.1f}', shown_difference]
    return {'kind': 'compared', 'region': row.region, 'cells': cells, 'billed': float(billed),
            'recorded': float(check.box_hours), 'difference_tenths': int(difference * 10), 'limit_result': limit_result}


@dataclass(frozen=True)
class ZonalPlacementUnavailable:
    region: str


def placement_score_table(regions: Sequence[str], readings: Sequence[ledger.SpotPlacementReading],
                          now: int, *, observed_reads: dict[str, str | None] | None = None) -> spot_table.Table:
    columns = (
        (ledger.SpotPlacementTypeSet.GATE_32_VCPU, 8, '32 vCPU (8 boxes)'),
        (ledger.SpotPlacementTypeSet.ALL_GATE_TYPES, 8, 'All types (8 boxes)'),
        (ledger.SpotPlacementTypeSet.ALL_GATE_TYPES, 20, 'All types (20 boxes)'),
    )
    displayed = {(types, boxes) for types, boxes, _ in columns}
    first = now - ledger.SPOT_PLACEMENT_RETENTION_SECONDS
    locations: set[ledger.SpotPlacementLocation | ZonalPlacementUnavailable] = {
        ledger.SpotPlacementRegion(region) for region in regions}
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

    if observed_reads is not None:
        current = dict.fromkeys(reading for (_, _, _, region), reading in attempts.items() if region in regions)
        for reading in current:
            request = reading.request
            name = (f'Spot placement score read ({request.scope.value}, {request.type_set.value}, '
                    f'{request.boxes} boxes, {", ".join(request.instance_types)}) in {", ".join(sorted(request.regions))}')
            _ = observed_reads.setdefault(
                name, read_failure(AwsUnavailable(reading.reason), PLACEMENT_SCORE_ACTION).detail()
                if isinstance(reading, ledger.SpotPlacementFailure) else None)

    regions_with_zones = {place.region for place in locations if isinstance(place, ledger.SpotPlacementZone)}
    locations.update(ZonalPlacementUnavailable(region) for (scope, _, _, region), reading in attempts.items()
                     if scope is ledger.SpotPlacementScope.ZONE and region not in regions_with_zones
                     and isinstance(reading, ledger.SpotPlacementFailure))

    def cell(location: ledger.SpotPlacementLocation | ZonalPlacementUnavailable,
             types: ledger.SpotPlacementTypeSet, boxes: int) -> str:
        zonal = not isinstance(location, ledger.SpotPlacementRegion)
        if zonal and boxes != 8:
            return 'Not sampled'
        scope = ledger.SpotPlacementScope.ZONE if zonal else ledger.SpotPlacementScope.REGION
        attempt = attempts.get((scope, types, boxes, location.region))
        observed = [] if isinstance(location, ZonalPlacementUnavailable) else scores.get((location, types, boxes), [])
        note = ''
        if isinstance(attempt, ledger.SpotPlacementFailure):
            cause = read_failure(AwsUnavailable(attempt.reason), PLACEMENT_SCORE_ACTION).detail()
            note = f' Spot placement score read failed: {cause}.'
        if not observed:
            if isinstance(attempt, ledger.SpotPlacementFailure) and re.fullmatch(r'[A-Z][A-Za-z0-9]+', attempt.reason):
                return f'Missing ({attempt.reason}).{note}'
            return f'Missing.{note}' if note else 'Missing'
        at, latest = observed[0]
        stale = now - at >= 2 * 3600 or (attempt is not None and attempt.at > at)
        prefix = 'Stale: ' if stale else ''
        return f'{prefix}{latest} / {median(score for _, score in observed):g} / {len(observed)}{note}'

    rows = tuple((place.region, place.zone_id if isinstance(place, ledger.SpotPlacementZone)
                  else 'Zones' if isinstance(place, ZonalPlacementUnavailable) else 'Region',
                  *(cell(place, types, boxes) for types, boxes, _ in columns))
                 for place in sorted(locations, key=lambda place: (region_filter_key(place.region),
                                     not isinstance(place, ledger.SpotPlacementRegion),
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


def card_tile(label: str, card: aws_spend.CardSpend, note: str, words: Sequence[str] = (), *,
              month_total: Decimal | None = None) -> SpendTile:
    """Build a tile from the amounts rounded to cents."""
    total = f'${card.inside_usd if month_total is None else month_total:.2f}'
    outside: OutsidePart = {'usd': f'${card.outside:.2f}', 'label': 'outside the daily limit'}
    breakdown: list[SpendRow] = [
        {'label': 'Used', 'usd': f'${card.used:.2f}', 'kind': ''},
        {'label': 'Fixed', 'usd': f'${card.fixed:.2f}', 'kind': ''},
        {'label': 'Hana storage', 'usd': f'${card.hana_storage:.2f}', 'kind': 'sub'},
        {'label': 'Booked rest of running machines', 'usd': f'${card.booked:.2f}', 'kind': ''},
    ]
    if month_total is not None:
        breakdown.append({'label': outside['label'], 'usd': outside['usd'], 'kind': 'outside'})
    breakdown.append({'label': 'Total', 'usd': total, 'kind': 'total'})
    tile: SpendTile = {'label': label, 'usd': total, 'note': note, 'outside': outside, 'breakdown': breakdown}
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
    runs = (f'{found.runs} runs.' if not outside.runs
            else f'{found.runs - outside.runs} runs inside the limit, {outside.runs} outside.')
    unrounded = aws_spend.day_card(found, bill_so_far=past)
    card = unrounded.rounded()
    tile = card_tile(label, card, f'UTC {day}, {of_limit}. {runs}', outside.words)
    total_runs = max(found.runs, outside.runs)
    tile['inside'] = 'inside the daily limit'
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
                     + 'The monthly limit counts both amounts.', words, month_total=month.to_date)
    runs = sum(max(day.runs, day.outside_daily_limit.runs) for day in month_days)
    tile['period'] = period
    unrounded = sum((aws_spend.day_card(day, bill_so_far=day.day < today_key).total() for day in month_days), Decimal(0))
    tile['readout'] = {'kind': 'month', 'runs': runs, 'total_usd': tile['usd'],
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
        last_day = today.replace(day=monthrange(today.year, today.month)[1])
        tile['chart'] = spend_chart(points, last_day.day * 24, spend.monthly_limit, f'{last_day:%b} {last_day.day}',
                                    month_forecast=month.forecast)
    tiles.append(tile)
    sample = 'the last day with a bill' if month.billed_days == 1 else f'the last {month.billed_days} days with a bill'
    forecast = (f'Month forecast: ${month.forecast:.2f} at ${month.pace:.2f} a day, the average of {sample}. '
                f'32-CPU gate compute is {month.gate_share:.0%} of the spend on {sample}.')
    return {'unavailable': '', 'tiles': tiles, 'forecast': forecast}


def launch_state(records: Sequence[Mapping[str, object]], gate_switch: aws_config.CloudGateSwitch) -> LaunchState:
    """Show the switch state or the latest launch evidence."""
    if isinstance(gate_switch, aws_config.CloudGateDisabled):
        return {'kind': 'off', 'reason': f'{gate_switch.setting} in build_targets.conf'}
    if isinstance(gate_switch, aws_config.CloudGateLaneMissing):
        return {'kind': 'off', 'reason': f'no lane set for {gate_switch.key} in build_targets.conf'}
    if isinstance(gate_switch, aws_config.AwsSwitchUnusable):
        return {'kind': 'invalid'}
    return launch_evidence(records, launch_requests(records))


def launch_requests(records: Sequence[Mapping[str, object]]) -> Set[str]:
    """Name the attempts with a launch request row."""
    return {attempt for row in records if row.get('result') in LAUNCH_REQUEST_RESULTS
            and isinstance(attempt := row.get('attempt'), str) and attempt}


def launch_evidence(records: Sequence[Mapping[str, object]], requested_attempts: Set[str]
                    ) -> NoLaunchEvidence | LaunchesWorking | LaunchesRefused:
    """Read the rows newest first. The newest good launch ends the read; the refusals after it are the current run.

    The records must hold every row from the newest good launch on. requested_attempts names every attempt with a
    launch request row anywhere in the journal. A capacity or price refusal does not end the run. The run starts at
    its oldest refusal and shows the newest code.
    """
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


NO_QUOTA_HISTORY = 'The snapshot has no quota request history for this region.'


def quota_history_failure(reading: quota_requests.QuotaRequestReading) -> ReadFailure | None:
    if isinstance(reading, quota_requests.QuotaRequestReadFailed | quota_requests.QuotaRequestsNotMeasured):
        if reading.reason != NO_QUOTA_HISTORY:
            return read_failure(AwsUnavailable(reading.reason), QUOTA_HISTORY_ACTION)
    return None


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
    elif reading.reason == NO_QUOTA_HISTORY:
        unavailable['history_missing'] = True
    else:
        failure = quota_history_failure(reading)
        if failure is not None:
            detail = f'Quota request history read failed: {failure.detail()}.'
            unavailable.update(detail=detail, note=detail)
        if isinstance(reading, quota_requests.QuotaRequestsNotMeasured):
            unavailable['note'] = quota_request_note(reading.reason)
    return unavailable


def quota_history_data(tables: spot_table.SpotTables, now: int, regions: Set[str], *,
                       observed_reads: dict[str, str | None] | None = None) -> QuotaHistoryData:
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
        if region not in regions:
            continue
        request = history.gpu
        data['standard'][region] = quota_request_columns(history.standard, standard[region], now)
        data['gpu'][region] = quota_request_columns(request, gpu[region], now)
        if observed_reads is not None:
            for label, reading in (('Standard', history.standard), ('G and VT', request)):
                name = f'{label} quota request history read in {region}'
                if isinstance(reading, quota_requests.QuotaRequest | quota_requests.NoQuotaRequest):
                    observed_reads[name] = None
                elif (failure := quota_history_failure(reading)) is not None:
                    observed_reads[name] = failure.detail()
        if (isinstance(request, quota_requests.QuotaRequest)
                and request.status not in quota_requests.CLOSED_QUOTA_REQUEST_STATUSES
                and request.status is not quota_requests.QuotaRequestStatus.UNKNOWN):
            open_regions.append(region)
    return data


GATE_SWITCH_ON = aws_config.AwsOn()


def snapshot_failure_detail(failure: aws_target.SnapshotFailure) -> tuple[str, str]:
    label, action = SNAPSHOT_READS.get(failure.read, ('AWS snapshot', ''))
    detail = read_failure(AwsUnavailable(f'{failure.reason}\n{failure.error}'), action).detail()
    return label, detail


def snapshot_notices(tables: spot_table.SpotTables, regions: Set[str],
                     observed_reads: dict[str, str | None] | None) -> tuple[list[SnapshotLine], dict[str, str]]:
    errors: dict[str, str] = {}
    statuses: dict[str, str] = {}
    for read in tables.regions:
        if read.region not in regions:
            continue
        failure = read.failure
        if failure is not None:
            label, detail = snapshot_failure_detail(failure)
            stamp = datetime.fromtimestamp(failure.at, UTC).isoformat()
            text = f'{read.region}: {label} read failed: {detail}. Last failure at {stamp}.'
            if read.age_s is not None:
                text += f' Last good read {spot_table.minutes_ago(read.age_s)}.'
            errors[read.region] = text
            statuses[read.region] = f'read failed: {detail}'
            if observed_reads is not None:
                observed_reads[f'{label} read in {read.region}'] = detail
        elif read.stale:
            statuses[read.region] = 'old'
        if observed_reads is not None:
            if failure is None and read.age_s is not None:
                observed_reads[f'AWS snapshot read in {read.region}'] = None
            # A snapshot stops at its first failed read in each region.
            for kind, (label, _) in SNAPSHOT_READS.items():
                if failure is not None and (failure.read == kind or failure.read not in SNAPSHOT_READS):
                    break
                if failure is not None or read.age_s is not None:
                    observed_reads[f'{label} read in {read.region}'] = None
    lines: list[SnapshotLine] = [{'region': region, 'text': errors.get(region, text)}
                                 for region, text in tables.snapshot_rows if not region or region in regions]
    return lines, statuses


def page_data(tables: spot_table.SpotTables, spend: SpendData, now: int,
              placement_readings: Sequence[ledger.SpotPlacementReading] = (), *,
              configured_regions: Set[str],
              launch_records: Sequence[Mapping[str, object]] = (), limit_notes: Sequence[str] = (),
              late_bill: LateBillData = NO_LATE_BILL,
              gate_switch: aws_config.CloudGateSwitch = GATE_SWITCH_ON,
              saved_amounts: quota_amounts.Amounts | None = None,
              observed_reads: dict[str, str | None] | None = None) -> PageData:
    region_order = sorted(configured_regions, key=region_filter_key)
    placement = placement_score_table(region_order, placement_readings, now, observed_reads=observed_reads)
    snapshot, cached_spot_status = snapshot_notices(tables, configured_regions, observed_reads)
    hours: HoursComparisonData | HoursComparisonUnavailableData
    if isinstance(tables.hours, spot_table.HoursComparison):
        percent = format(tables.hours.max_gap_ratio, '%').removesuffix('%')
        if '.' in percent:
            percent = percent.rstrip('0').rstrip('.')
        hours = {'kind': 'comparison',
                 'rows': [hours_row_data(row) for row in tables.hours.rows if row.region in configured_regions],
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
        'regions': region_order,
        'region_names': {region: AWS_REGION_NAMES[region] for region in region_order if region in AWS_REGION_NAMES},
        'quota_amounts': saved_amounts or quota_amounts.empty(),
        'snapshot': snapshot,
        'prices': [table_rows_data(_table_in_regions(table, configured_regions)) for table in tables.prices],
        'placement_scores': table_data(_table_in_regions(placement, configured_regions)),
        'quotas': [table_rows_data(_table_in_regions(table, configured_regions)) for table in tables.quotas],
        'quota_history': quota_history_data(tables, now, configured_regions, observed_reads=observed_reads),
        'cached_spot_status': cached_spot_status,
        'runs': [{'scope': costs.scope.name, 'label': costs.scope.label, 'noun': costs.scope.noun,
                  'explanation': costs.explanation,
                  'tables': [table_data(_table_in_regions(without_prices(table), configured_regions)) for table in costs.tables],
                  'prices': [table_rows_data(_table_in_regions(costs.gate_prices, configured_regions))],
                  'estimates': [{'region': entry.region, 'summary': costs.summary_of(entry)}
                                for entry in costs.estimates if entry.region in configured_regions],
                  'no_estimate': costs.summary_of(None),
                  'refused': table_data(_table_in_regions(costs.refused, configured_regions)),
                  'launched': table_data(_table_in_regions(costs.launched, configured_regions))}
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


def waiting_quota_requests(directory: Path, *, configured_regions: Set[str]) -> str:
    """Render the saved requests without calling AWS."""
    try:
        snapshot = quota_requests.read(directory)
        requests = [request for request in snapshot.requests
                    if request.region in configured_regions]
        if not requests:
            return ''
        as_of = quota_requests.shown_time(snapshot.read_at)
        rows: list[str] = []
        for request in requests:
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


def machine_size_group(seconds: list[Decimal], price: Decimal | run_cost.NoPricedGateVariant) -> MachineSizeRunGroup:
    total = sum(seconds, Decimal(0))
    middle = median(seconds) if seconds else Decimal(0)
    minutes, secs = divmod(round(middle), 60)
    return {
        'runs': len(seconds),
        'time': f'{minutes}m {secs:02d}s' if seconds else '—',
        'cost': f'${price * middle / 3600:.4f}' if seconds and isinstance(price, Decimal) else '—',
        'total_time': f'{total / 3600:.1f} h' if total >= 3600 else f'{round(total / 60)} min',
        'total_cost': f'${price * total / 3600:.2f}' if isinstance(price, Decimal) else '—',
    }


def next_gate_size(directory: Path, inputs: run_cost.GatePricingInputs, now: int,
                   values: conf.ConfigRead, policy: conf.ConfigRead) -> str | None:
    """Use saved prices to estimate the first offer for the next gate."""
    if not inputs.prices:
        return None
    timing = run_cost.read_gate_timing(inputs.journal, now, policy)
    eligibility = run_cost.gate_variant_eligibility(inputs.deployed, timing.evidence, 'gate',
                                                   max_gate_minutes=values.whole('max_gate_minutes'))
    placement = run_cost.read_placement_run_history(inputs.journal, now, values, policy, policy.text('region'))
    try:
        snapshot = ledger.CostLedger(directory).read_snapshot()
    except ledger.LedgerUnavailable:
        snapshot = ledger.LedgerEvidence()
    quotas = cloud_gate.gate_quota_capacity(directory, snapshot, now, max_age=policy.whole('price_max_age_seconds'),
                                          pause_seconds=values.whole('capacity_pause.maximum_seconds'))
    ranked = cloud_gate.rank_live_gate_offers(inputs.deployed, inputs.prices, aws_config.gate_spot_policy(values),
                                             eligibility, placement, quotas, values)
    return ranked[0].instance_type if ranked else None


def machine_sizes_data(journal: ledger.GateLaunchHistory, prices: Mapping[run_cost.GateLaunchVariant, Decimal],
                       now: int, values: conf.ConfigRead, policy: conf.ConfigRead,
                       next_size: str | None) -> MachineSizesData:
    """Summarize finished runs across regions at the cheapest deployed Spot price for each size."""
    days = policy.whole('run_cost_days')
    start = now - days * 86400
    sizes = sorted(aws_config.default_gate_types(values), key=lambda size: (ledger.gate_vcpus(size), size))
    step_order = ('test-all', 'test-affected', 'test-modules')
    by_size: dict[tuple[str, str], list[Decimal]] = defaultdict(list)
    for run in run_cost.recorded_gate_outcomes(journal, start, now, policy.text('region')):
        if run.finished and isinstance(run.box_s, Decimal):
            by_size[run.instance_type, run.step].append(run.box_s)
    cheapest: dict[str, Decimal] = {}
    for variant, price in prices.items():
        size = variant.instance_type
        cheapest[size] = min(cheapest.get(size, price), price)
    rows: list[MachineSizeRow] = []
    for size in sizes:
        groups = [by_size[size, step] for step in step_order]
        price = cheapest[size] if size in cheapest else run_cost.NoPricedGateVariant()
        rows.append({'size': size, 'next_gate': size == next_size,
                     'groups': [machine_size_group(records, price)
                                for records in (*groups, [at for group in groups for at in group])]})
    return {'days': days, 'minimum': values.whole('min_runs_per_instance_type'), 'rows': rows}


def _image_record(path: Path) -> dict[str, object]:
    try:
        return remote.read_record(path)
    except (OSError, ValueError):
        return {}


def _image_repository(name: str) -> ImageRepository | None:
    if name.startswith('nixos-hana-'):
        return 'hana'
    if name.startswith(teardown.CPU_GATE_IMAGE_PREFIX):
        return 'claude_commands'
    return None


@dataclass(frozen=True)
class ImageScope:
    region: str
    current: tuple[str, ...]
    legacy_cpu_images: tuple[str, ...]
    registered: tuple[str, ...]
    removal_pending: tuple[str, ...]


def _image_scopes(directory: Path, regions: tuple[str, ...], home_region: str) -> tuple[ImageScope, ...]:
    gate = _image_record(directory / 'gate-deployment.json')
    hana = _image_record(directory / hana_image.RECORD)
    cpu = _image_record(directory / 'cpu-gate-image.json')
    known: defaultdict[str, set[str]] = defaultdict(set)
    current: defaultdict[str, set[str]] = defaultdict(set)
    registered: defaultdict[str, set[str]] = defaultdict(set)
    removal_pending: defaultdict[str, set[str]] = defaultdict(set)
    with suppress(ValueError):
        for row in ledger.rows(gate, 'regions'):
            region = ledger.text(row, 'region')
            if isinstance(image := row.get('cpu_image'), str) and image:
                current[region].add(image)
                known[region].add(image)
            elif isinstance(image := row.get('image'), str) and image:
                current[region].add(image)
    for saved in _image_record(directory / 'regional-images.json').values():
        with suppress(ValueError):
            row = ledger.mapping(saved)
            if row.get('cpu_gate') is True and not row.get('deregistered') and 'image' in row:
                region, image = ledger.text(row, 'region'), ledger.text(row, 'image')
                known[region].add(image)
                if current[region] and row.get(teardown.CPU_IMAGE_REMOVAL_PENDING) is True:
                    removal_pending[region].add(image)
    if isinstance(image := cpu.get('image'), str):
        for region, images in known.items():
            if image in images:
                registered[region].add(image)
                if not current[region]:
                    current[region].add(image)
    # Read saved image IDs from the former Hana deployment.
    image = hana.get('image')
    if isinstance(image, str) and image:
        registered[home_region].add(image)
    setup = _image_record(directory / 'hana/setup.json')
    for kept in (setup.get('image'), image):
        if isinstance(kept, str) and kept:
            current[home_region].add(kept)
    for journal in (teardown.CREATED_HANA_IMAGE_REMOVALS, teardown.APPROVED_HANA_IMAGE_REMOVALS):
        for path in (directory / 'hana' / journal).glob('*.json'):
            for saved in _image_record(path).values():
                with suppress(ValueError):
                    row = ledger.mapping(saved)
                    if not row.get('deregistered'):
                        removal_pending[ledger.text(row, 'region')].add(ledger.text(row, 'image'))
    return tuple(ImageScope(region, tuple(sorted(current[region])), tuple(sorted(known[region])),
                            tuple(sorted(registered[region])), tuple(sorted(removal_pending[region])))
                 for region in regions)


def _read_image_region(api: AwsCli, scope: ImageScope, tag: str, now: int) -> RegionalImageRead:
    target = api.in_region(scope.region)
    action = 'ec2:DescribeImages'
    try:
        found = ledger.rows(target.call('describe-images', '--owners', 'self', '--filters', tag), 'Images')
        # CPU images from older deployments use the saved image IDs.
        legacy = set(scope.legacy_cpu_images) - {ledger.text(row, 'ImageId') for row in found}
        if legacy:
            found += ledger.rows(target.call('describe-images', '--owners', 'self', '--filters',
                'Name=image-id,Values=' + ','.join(sorted(legacy))), 'Images')
        images = {ledger.text(row, 'ImageId'): row for row in found
                  if _image_repository(ledger.text(row, 'Name')) is not None and row.get('State') == 'available'}
        snapshots = {image: set(teardown.image_snapshots((row,))) for image, row in images.items()}
        ids = sorted({snapshot for values in snapshots.values() for snapshot in values})
        sizes: dict[str, int] = {}
        if ids:
            action = 'ec2:DescribeSnapshots'
            reply = target.call('describe-snapshots', '--owner-ids', 'self', '--snapshot-ids', *ids)
            sizes = {ledger.text(row, 'SnapshotId'): ledger.nonnegative_integer(row, 'FullSnapshotSizeInBytes')
                     for row in ledger.rows(reply, 'Snapshots')
                     if row.get('State') == 'completed' and row.get('StorageTier') == 'standard'}
        rows: list[StoredImage] = []
        for image, row in images.items():
            if not snapshots[image]:
                raise ValueError('Image has no snapshot')
            created = datetime.fromisoformat(ledger.text(row, 'CreationDate'))
            if created.utcoffset() is None:
                raise ValueError('Image date has no time zone')
            rows.append({'image': image, 'name': ledger.text(row, 'Name'),
                         'created_at': created.astimezone(UTC).isoformat(),
                         'size_bytes': sum(sizes[snapshot] for snapshot in snapshots[image])})
        return {'region': scope.region, 'read_at': now, 'images': rows, 'error': ''}
    except (AwsUnavailable, OSError, ValueError, KeyError, TypeError, subprocess.SubprocessError) as error:
        detail = read_failure(error, action).detail()
        print(f'aws_page: {scope.region}: image storage read failed: {detail}', file=sys.stderr)
        return {'region': scope.region, 'read_at': now, 'images': [], 'error': detail}


def _cached_image_reads(path: Path, signature: str, now: int) -> dict[str, RegionalImageRead]:
    try:
        saved = remote.read_record(path)
        if saved.get('signature') != signature:
            return {}
        readings: dict[str, RegionalImageRead] = {}
        for reading in ledger.rows(saved, 'readings'):
            with suppress(ValueError):
                at = ledger.instant(reading, 'read_at')
                if reading.get('error') != '' or not 0 <= now - at < 86400:
                    continue
                images: list[StoredImage] = [
                    {'image': ledger.text(row, 'image'), 'name': ledger.text(row, 'name'),
                     'created_at': datetime.fromisoformat(ledger.text(row, 'created_at')).isoformat(),
                     'size_bytes': ledger.nonnegative_integer(row, 'size_bytes')}
                    for row in ledger.rows(reading, 'images')]
                region = ledger.text(reading, 'region')
                readings[region] = {'region': region, 'read_at': at, 'images': images, 'error': ''}
        return readings
    except (OSError, ValueError):
        return {}


def _image_period_end(period: ImagePeriod, start: date) -> date:
    if period == 'year':
        return date(start.year + 1, 1, 1)
    if period == 'month':
        return start + timedelta(days=monthrange(start.year, start.month)[1])
    return start + timedelta(days=7 if period == 'week' else 1)


def _image_periods(first: date, last: date) -> dict[ImagePeriod, list[date]]:
    periods: dict[ImagePeriod, list[date]] = {}
    starts: tuple[tuple[ImagePeriod, date], ...] = (
        ('day', first), ('week', first - timedelta(days=first.weekday())),
        ('month', first.replace(day=1)), ('year', first.replace(month=1, day=1)))
    for period, start in starts:
        days: list[date] = []
        while start <= last:
            days.append(start)
            start = _image_period_end(period, start)
        periods[period] = days
    return periods


def _image_day_balances(created: date, end: date, monthly_usd: Decimal) -> dict[date, int]:
    """Round each cumulative balance once so all periods share the same cents."""
    monthly_cents = Fraction(monthly_usd) * 100
    total = Fraction(0)
    balances: dict[date, int] = {}
    while created < end:
        days = monthrange(created.year, created.month)[1]
        month_end = min(created.replace(day=1) + timedelta(days=days), end)
        daily = monthly_cents / days
        while created < month_end:
            total += daily
            created += timedelta(days=1)
            balances[created] = round(total)
    return balances


def _image_storage_data(directory: Path, at: int, now: int, scopes: Sequence[ImageScope],
                        readings: Sequence[RegionalImageRead]) -> ImageStorageData:
    prices: dict[str, Decimal] = {}
    with suppress(ledger.LedgerUnavailable):
        inventories = ledger.CostLedger(directory).read_snapshot().inventories
        if inventories:
            prices = {row.name: row.usd_per_month for row in inventories[-1].resources}
    today = datetime.fromtimestamp(now, UTC).date()
    tomorrow = today + timedelta(days=1)
    first = min((datetime.fromisoformat(image['created_at']).date() for read in readings for image in read['images']),
                default=today)
    periods = _image_periods(min(first, today), today)
    replaced_images = {scope.region: set(scope.removal_pending) - set(scope.current) for scope in scopes}
    rows: list[ImageStorageRow] = []
    errors: list[SnapshotLine] = []
    for read in sorted(readings, key=lambda read: region_filter_key(read['region'])):
        region = read['region']
        if read['error']:
            errors.append({'region': region, 'text': f"Image storage read failed: {read['error']}."})
        for image in sorted(read['images'], key=lambda image: image['created_at'], reverse=True):
            name = image['name']
            repository = _image_repository(name)
            if repository is None:
                continue
            created = datetime.fromisoformat(image['created_at']).date()
            replaced = image['image'] in replaced_images[region]
            key = (teardown.hana_snapshot_cost_name(region, name) if repository == 'hana'
                   else teardown.cpu_snapshot_cost_name(region, name))
            monthly = prices.get(key)
            costs: dict[ImagePeriod, list[int] | None] = dict.fromkeys(periods)
            if monthly is not None:
                balances = _image_day_balances(created, tomorrow, monthly)
                for period, starts in periods.items():
                    costs[period] = [balances.get(min(_image_period_end(period, start), tomorrow), 0)
                                     - balances.get(start, 0) for start in starts]
            gib = Decimal(image['size_bytes']) / Decimal(1 << 30)
            rows.append({'region': region, 'name': repository, 'size_gib': f'{gib:.3f}'.rstrip('0').rstrip('.'),
                         'age_days': max(0, (today - created).days), 'replaced': replaced, 'costs': costs})
    read_at = datetime.fromtimestamp(at, UTC)
    label = user_zone.shown_time(read_at, UTC, labeled=True)
    with suppress(OSError, ValueError):
        label = user_zone.shown_time(read_at, labeled=True)
    return {'last_read_at': read_at.isoformat(), 'last_read_label': label,
            'periods': {period: [start.isoformat() for start in starts] for period, starts in periods.items()},
            'rows': rows, 'errors': errors}


def image_storage(directory: Path, now: int, regions: tuple[str, ...], configuration: conf.ConfigRead,
                  api: AwsCli, *, force: bool = False,
                  observed_reads: dict[str, str | None] | None = None) -> ImageStorageData:
    """Read the image inventory once a day or when the published images change."""
    scopes = _image_scopes(directory, regions, api.region)
    tag = f"Name=tag:{configuration.text('cost_explorer_tag_key')},Values={configuration.text('cost_explorer_tag_value')}"
    signature = json.dumps([tag, [(scope.region, scope.current, scope.legacy_cpu_images, scope.registered,
                                   scope.removal_pending)
                                  for scope in scopes]])
    path = directory / 'image-storage.json'
    cached = {} if force else _cached_image_reads(path, signature, now)
    missing = [scope for scope in scopes if scope.region not in cached]
    if missing:
        with ThreadPoolExecutor(max_workers=8) as workers:
            for read in workers.map(partial(_read_image_region, api, tag=tag, now=now), missing):
                cached[read['region']] = read
                if observed_reads is not None:
                    observed_reads[f"Image storage read in {read['region']}"] = read['error'] or None
        try:
            saved = [read for read in cached.values() if not read['error']]
            write_text_atomic(path, json.dumps({'signature': signature, 'readings': saved}) + '\n')
        except OSError as error:
            print(f'aws_page: could not save the image storage read ({type(error).__name__})', file=sys.stderr)
    readings = [cached[scope.region] for scope in scopes]
    at = max((read['read_at'] for read in readings), default=now)
    return _image_storage_data(directory, at, now, scopes, readings)


def publish(directory: Path, now: int | None, folder: Path, *, settings_path: Path | None = None,
            image_api: AwsCli | None = None, force_image_read: bool = False) -> Path:
    """Write the page with the tables of the local snapshot and run ledger."""
    configuration = conf.read(settings_path) if settings_path else conf.read_or_repository('aws_target')
    folder.mkdir(parents=True, exist_ok=True)
    with exclusive(folder / '.aws-page.lock'):
        at = int(time.time()) if now is None else now
        page_path = _publish(directory, at, folder, configuration, settings_path, image_api, force_image_read)
    if image_api is not None and not force_image_read:
        aws_reads.deliver(directory, configuration)
    return page_path


def _publish(directory: Path, now: int, folder: Path, configuration: conf.ConfigRead, settings_path: Path | None,
             image_api: AwsCli | None, force_image_read: bool) -> Path:
    started = time.perf_counter()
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
    gate_configuration = cloud_gate.settings()
    region_list = tuple(dict.fromkeys(gate_configuration.words('spot_candidate_regions')))
    configured_regions = frozenset(region_list)
    gate_pricing = run_cost.read_gate_pricing_inputs(directory, now, gate_configuration, configuration)
    gate_switch = aws_config.cloud_gate_launch_switch()
    next_size = (next_gate_size(directory, gate_pricing, now, gate_configuration, configuration)
                 if isinstance(gate_switch, aws_config.AwsOn) else None)
    spend['machine_sizes'] = machine_sizes_data(gate_pricing.journal, gate_pricing.prices,
                                               now, gate_configuration, configuration, next_size)
    tables = spot_table.spot_tables(directory, now, gate_configuration, configured_regions=region_list,
                                   settings_path=settings_path, gate_pricing=gate_pricing)
    try:
        saved_amounts = quota_amounts.read(directory)
    except (OSError, ValueError) as error:
        print(f'aws_page: saved quota request amounts unavailable: {error}', file=sys.stderr)
        saved_amounts = None
    observed_reads: dict[str, str | None] | None = {} if image_api is not None else None
    data = page_data(tables, spend, now, placement, configured_regions=configured_regions,
                     launch_records=gate_pricing.journal.records,
                     limit_notes=limit_notes, late_bill=late_bill_data(watched),
                     gate_switch=gate_switch, saved_amounts=saved_amounts, observed_reads=observed_reads)
    if image_api is not None:
        data['image_storage'] = image_storage(directory, now, region_list, configuration, image_api,
                                              force=force_image_read, observed_reads=observed_reads)
    comparisons = run_cost.gate_comparisons(directory, now, gate_configuration, configuration, gate_pricing=gate_pricing)
    gate_time_price = table_data(_table_in_regions(gate_time_price_table(comparisons), configured_regions))
    gate_time_data = {'table': gate_time_price, 'regions': data['regions']}
    source = console_theme.with_theme(Path(__file__).with_name(PAGE_NAME).read_text(encoding='utf-8'))
    requests = waiting_quota_requests(directory, configured_regions=configured_regions)
    source = record_table.with_empty_result(source)
    # A '</' in a cell must not end the script element.
    data['render_seconds'] = time.perf_counter() - started
    page = (page_frame.template(source, 'AWS', 'aws')
            .replace('__AWS_PRICES_DATA__', json.dumps(data).replace('</', '<\\/'), 1)
            .replace('__AWS_QUOTA_HELP__', quota_help(), 1)
            .replace('__AWS_GATE_TIME_DATA__', json.dumps(gate_time_data).replace('</', '<\\/'), 1)
            .replace('__AWS_QUOTA_REQUESTS__', requests, 1))
    page_path = folder / PAGE_NAME
    write_text_atomic(page_path, page, new_file_mode=0o644)
    if observed_reads is not None:
        aws_reads.record(directory, observed_reads)
    return page_path


def publish_configured(*, force_image_read: bool = False) -> int:
    """Publish the configured AWS page."""
    from scripts.build_targets.target_config import ssh_target_state_directory

    folder = output_folder()
    settings_path = conf.path('aws_target')
    api = aws_target.scaler_snapshot_api(conf.read(settings_path), admin_secrets.credentials_file(),
                                         execute_command, single_attempt=True)
    _ = publish(ssh_target_state_directory('aws'), None, folder, settings_path=settings_path,
                image_api=api, force_image_read=force_image_read)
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
    quiet: bool = False


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description='Publish the AWS page, or print its link.')
    _ = parser.add_argument('command', choices=('publish', 'link'))
    _ = parser.add_argument('--quiet', action='store_true', help='Publish without printing the link.')
    args = parser.parse_args(argv, namespace=Arguments())
    if args.command == 'publish':
        status = publish_configured()
        if status or args.quiet:
            return status
    print(page_url())
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
