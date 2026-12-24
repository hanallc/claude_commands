#!/usr/bin/env -S ${HOME}/.claude/scripts/lib/py
"""Refresh regional prices and account charges."""
from __future__ import annotations

import time

SERVE_IMPORT_STARTED_AT_NS = time.time_ns()

try:
    with open(__file__[:__file__.rfind("/") + 1] + "../lib/package_root.py") as _package_root: exec(_package_root.read(), {"__file__": _package_root.name})
except FileNotFoundError:
    pass

import argparse
from collections import defaultdict
from collections.abc import Callable, Sequence
from concurrent.futures import ThreadPoolExecutor, wait
import ast
from contextvars import ContextVar
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from enum import StrEnum
import fcntl
from functools import partial
from importlib import import_module
import json
from math import inf, isfinite
from pathlib import Path
import re
import os
from statistics import median
import subprocess
import sys
from time import monotonic
from typing import TYPE_CHECKING, Literal, NotRequired, TypedDict, cast, final
from uuid import uuid4

from scripts.alerts import active, switch
from scripts.aws_target import key_refusal, ledger, machines, paid_calls, price_days, quota_requests, run_cost
from scripts.aws_target.aws_cli import KEY_REFUSED_CODES, aws_error_code
from scripts.aws_target.aws_cli import AwsCli as AwsCli, AwsExecutor as AwsExecutor, AwsUnavailable as AwsUnavailable, execute_command as execute_command
from scripts.aws_target.config import (
    AwsOff, AwsOn, MeasurementUnavailable, aws_switch, default_gate_types, read_settings,
)
from scripts.aws_target.controller_lock import control_lock as control_lock
from scripts.build_queue import snapshot_codec
from scripts.build_targets.target_config import ssh_target_state_directory, target_enabled
from scripts.for_you.action import ActionStore, ActionStoreError, PRICE_READ_REQUESTER, action_id
from scripts.lib import conf
from scripts.lib.boot_identity import boot_identity
from scripts.lib.file_lock import LockResult, exclusive
from scripts.message import send_budget, send_result
from scripts.message.session_send import send_argv
from scripts.notify import push_texts
from scripts.lib.atomic_file import write_text_atomic
from scripts.lib.code_version import changed_since, loaded_source_paths, source_version

from scripts.aws_target.controller_lock import ledger_writer

LEDGER_WRITER_PROTOCOL = 3
if TYPE_CHECKING:
    from scripts.production import staff


SNAPSHOT_ERROR_PATTERNS = (
    r'^An error occurred \(',
    r'^aws:\s*(?i:error|\[error\]):',
    r'^Invalid choice\b',
    r'^Parameter validation failed\b',
    r'^Unable to locate credentials\b',
    r'^Could not connect to the endpoint\b',
    r'^[A-Z][A-Za-z]*:\s',
)
SNAPSHOT_DUMP_LINE = re.compile(
    r'(?i)^(?:(?:request|response|headers?)\b|'
    + r'(?:[a-z0-9]+(?:-[a-z0-9]+)+|authorization|host|date|connection|cookie)\s*:|[{\[<])')
# The alert numbers match scripts/alerts/registry.py.
HOURS_GAP_ALERT = 24
SNAPSHOT_FAILED_ALERT = 27
CPU_GATE_IMAGE_ALERT = 68
SERVICE_RESTART_ALERT = 77
SERVICE_RESTART_STATE = 'aws-service-restart-alert.json'
SERVICE_RESTART_ACTION = 'Check the service journal.'
CPU_GATE_IMAGE_ALERT_STATE = 'cpu-gate-image-alert.json'
CPU_GATE_IMAGE_ACTION = 'Run the CPU gate image step.'
CPU_GATE_IMAGE_MISSING_REASON = 'no available image for the live package list'
CPU_GATE_IMAGE_READ_ACTION = 'Wait for the next AWS check.'
CPU_GATE_IMAGE_READ_NOTICE = 'Do not build the images again. The check reads AWS again at the next check.'
PRICE_READ_ACTION_KEY = 'aws-price-read'
QUOTA_HISTORY_ACTION = 'servicequotas:ListRequestedServiceQuotaChangeHistoryByQuota'
PLACEMENT_SCORE_ACTION = 'ec2:GetSpotPlacementScores'


class ReadFailureCause(StrEnum):
    PERMISSION = 'missing permission'
    CREDENTIALS = 'no credentials'
    TIMEOUT = 'timeout'
    KEY_NOT_OPENED = 'natedev could not open the key for AWS'
    OTHER = 'other'


@dataclass(frozen=True)
class ReadFailure:
    cause: ReadFailureCause
    action: str = ''
    diagnostic: str = ''

    def detail(self) -> str:
        return f'{self.cause} ({self.action})' if self.action else str(self.cause)

    def notice_detail(self) -> str:
        fields = ', '.join(field for field in (self.diagnostic, self.action) if field)
        return f'{self.cause} ({fields})' if fields else str(self.cause)


def read_failure(error: Exception, action: str = '') -> ReadFailure:
    """Keep only the cause class and the denied AWS action."""
    text = str(error)
    code = aws_error_code(error) if isinstance(error, AwsUnavailable) else ''
    diagnostic = code or type(error).__name__
    if re.search(r'\b(?:AccessDenied(?:Exception)?|UnauthorizedOperation|not authorized|missing permission)\b',
                 f'{code} {text}', re.IGNORECASE):
        denied = re.search(r'\b(?:ec2|servicequotas|ce|sts):[A-Z][A-Za-z0-9]+\b', text)
        return ReadFailure(ReadFailureCause.PERMISSION, denied[0] if denied else action, diagnostic)
    if (code in KEY_REFUSED_CODES or text.partition('\n')[0].strip() in KEY_REFUSED_CODES or re.search(
            r'no (?:AWS )?credentials|unable to locate credentials|partial credentials|credentials? (?:were )?not found'
            + r'|NoCredentialsError|config profile .* could not be found|plan key is (?:locked|missing)',
            text, re.IGNORECASE)):
        return ReadFailure(ReadFailureCause.CREDENTIALS, diagnostic=diagnostic)
    if (isinstance(error, TimeoutError | subprocess.TimeoutExpired) or re.search(
            r'timeout|timed out|TimeoutExpired|deadline expired', text, re.IGNORECASE)):
        return ReadFailure(ReadFailureCause.TIMEOUT, diagnostic=diagnostic)
    return ReadFailure(ReadFailureCause.OTHER, diagnostic=diagnostic)


def saved_read_failure(error: AwsUnavailable, code: str, fallback: str) -> str:
    """Keep a safe code if it preserves the cause and its details."""
    failure = read_failure(error)
    if failure.cause is ReadFailureCause.OTHER:
        return code or fallback
    if code and not failure.action and read_failure(AwsUnavailable(code)).cause is failure.cause:
        return code
    return failure.detail()


def largest_gate_vcpus(instance_types: tuple[str, ...]) -> int:
    """Return the largest known count, or zero when all types have unknown counts."""
    return max((run_cost.gate_vcpus(name) for name in instance_types), default=0)


def spot_quota(api: AwsCli, code: str = quota_requests.STANDARD_SPOT_QUOTA) -> Decimal:
    """Read the applied regional Spot quota in vCPUs."""
    reply = api.call('get-service-quota', '--service-code', 'ec2',
                     '--quota-code', code, service='service-quotas')
    value = conf.decimal(str(ledger.mapping(reply['Quota'])['Value']))
    if not value.is_finite() or value < 0:
        raise ValueError('The Spot quota is invalid')
    return value


def fetch_spot_prices(api: AwsCli, sizes: Sequence[str], now: int) -> tuple[ledger.RegionalSpotPrice, ...]:
    """Read every page and select the latest price for each type and zone."""
    reply = api.call('describe-spot-price-history', '--instance-types', *sizes,
        '--product-descriptions', 'Linux/UNIX', '--start-time', datetime.fromtimestamp(now, UTC).isoformat())
    return ledger.regional_spot_prices(api.region, reply, sizes, now)


def read_snapshot(directory: Path) -> dict[str, object]:
    """Read the local price and quota snapshot without creating files."""
    try:
        return ledger.mapping(cast(object, json.loads((directory / 'spot-prices.json').read_text())))
    except FileNotFoundError:
        return {'prices': [], 'regions': []}


@dataclass(frozen=True)
class SnapshotFailure:
    region: str
    at: int
    read: str
    error: str
    reason: str


@dataclass(frozen=True)
class SnapshotFailureStreak:
    since: int
    notice_claimed: bool
    action_key: str
    action_created: bool

    def record(self) -> dict[str, object]:
        output: dict[str, object] = {'since': self.since, 'notice_claimed': self.notice_claimed}
        if self.action_key:
            output.update(action_key=self.action_key, action_created=self.action_created)
        return output


@dataclass(frozen=True)
class SnapshotHealthy:
    """Every regional read succeeded."""


def snapshot_failures(document: dict[str, object]) -> tuple[SnapshotFailure, ...]:
    """Read the latest failed attempt for each region."""
    return tuple(SnapshotFailure(ledger.text(row, 'region'), ledger.instant(row, 'at'),
        ledger.text(row, 'read'), ledger.text(row, 'error'), str(row.get('reason', '')))
        for row in ledger.rows(document, 'failures')) if 'failures' in document else ()


def snapshot_failure_notice(key: str, push: push_texts.RenderedPush, timeout: float) -> bool:
    """Send a keyed user notice through the existing message interface. A switched-off alert counts as sent."""
    if not switch.allowed(SNAPSHOT_FAILED_ALERT):
        return True
    try:
        result = subprocess.run(push_texts.user_send_argv(push, key=key),
                                capture_output=True, text=True, check=False, timeout=timeout)
        return result.returncode == 0
    except (OSError, subprocess.SubprocessError):
        return False


def snapshot_permission_failure(failure: SnapshotFailure) -> bool:
    """Select permission failures that the gate deployment can repair."""
    return re.search(r'\b(?:AccessDenied(?:Exception)?|UnauthorizedOperation|not authorized)\b',
                     failure.error + ' ' + failure.reason, re.IGNORECASE) is not None


def snapshot_failure_push(failures: Sequence[SnapshotFailure]) -> push_texts.RenderedPush:
    """Render the refused reads and include a console link when available."""
    reads = [{'region': failure.region, 'read': failure.read} for failure in failures]
    values = {'failures': json.dumps(reads)}
    try:
        # The verify offload tree imports this module without review_links.
        from scripts.review_links import review_link

        host = review_link.link_host()
        port = conf.read('review_links').whole('server_port')
        if host:
            values['for_you_url'] = f'http://{host}:{port}/console/?page=for-you'
    except (ImportError, OSError, ValueError, subprocess.SubprocessError):
        pass
    return push_texts.render('aws.snapshot_failed', **values)


def withdraw_price_read_action(actions: ActionStore, *, reason: str, keep_key: str = '') -> None:
    """Withdraw the open price read action unless its key matches keep_key."""
    for record in actions.list():
        if (record.status == 'open' and record.requested_by == PRICE_READ_REQUESTER
                and record.dedupe_key == PRICE_READ_ACTION_KEY and record.key != keep_key):
            _ = actions.withdraw(record.key, requested_by=PRICE_READ_REQUESTER, reason=reason)
            return


def file_price_read_action(failures: Sequence[SnapshotFailure], *, key: str) -> None:
    """File the action for a permission refusal with the saved key."""
    key = f'action/{action_id(key)}'
    actions = ActionStore()
    withdraw_price_read_action(actions, reason='A new refused read replaced this action.', keep_key=key)
    regions = ', '.join(failure.region for failure in failures)
    record = actions.add(
        title='Allow AWS price reads',
        command='~/.claude/scripts/lib/py ~/.claude/scripts/aws_target/deploy.py up --approve-resources',
        machine='natedev', cwd='/home/natepiano', requested_by=PRICE_READ_REQUESTER,
        reason=f'AWS refused the price read in {regions}. '
               + 'After 2 hours without the read, test runs on AWS can pick a region that costs more. '
               + 'The command allows the read, costs nothing, and asks for your AWS admin passphrase.',
        waits=f'Test runs on AWS in {regions}', concerns='aws', dedupe_key=PRICE_READ_ACTION_KEY, key=key,
        completion='automatic',
    )
    if record.key != key:
        raise ActionStoreError('Another open action appeared before the new action could be added.')


def gpu_price_sizes(values: conf.ConfigRead) -> tuple[str, ...]:
    """Read the GPU types for price reports."""
    return machines.listed('gpu', values)


def gate_sizes(values: conf.ConfigRead) -> tuple[str, ...]:
    """Read the CPU and GPU types for price reports."""
    return (*machines.listed('cpu', values), *gpu_price_sizes(values))


def hours_check_scope(gate: conf.ConfigRead) -> run_cost.SpotHoursScope:
    return run_cost.SpotHoursScope(gate_sizes(gate))


def spot_placement_requests(values: conf.ConfigRead) -> tuple[ledger.SpotPlacementRequest, ...]:
    """Use the same ordered batches for each hour of the collection."""
    regions = tuple(dict.fromkeys(values.words('regions')))
    batches = tuple(regions[start:start + 10] for start in range(0, len(regions), 10))
    gate_types = tuple(dict.fromkeys(default_gate_types(values)))
    gate_32_vcpu = tuple(size for size in gate_types if ledger.gate_vcpus(size) == 32)
    pair, all_types = ledger.SpotPlacementTypeSet.GATE_32_VCPU, ledger.SpotPlacementTypeSet.ALL_GATE_TYPES
    regional, zonal = ledger.SpotPlacementScope.REGION, ledger.SpotPlacementScope.ZONE
    shapes = (
        (regional, 8, pair, gate_32_vcpu),
        (regional, 8, all_types, gate_types),
        (zonal, 8, pair, gate_32_vcpu),
        (zonal, 8, all_types, gate_types),
        (regional, 20, all_types, gate_types),
    )
    return tuple(ledger.SpotPlacementRequest(scope, type_set, boxes, types, batch)
                 for scope, boxes, type_set, types in shapes if types for batch in batches)


def read_spot_placement(api: AwsCli, request: ledger.SpotPlacementRequest, now: int) -> ledger.SpotPlacementReading:
    """Keep the scores that AWS returns and record any failed request once."""
    zonal = request.scope is ledger.SpotPlacementScope.ZONE
    try:
        reply = api.call('get-spot-placement-scores', '--instance-types', *request.instance_types,
                         '--target-capacity', str(request.boxes), '--target-capacity-unit-type', 'units',
                         '--single-availability-zone' if zonal else '--no-single-availability-zone',
                         '--region-names', *request.regions)
        if reply.get('NextToken'):
            raise ValueError('The Spot placement score reply is incomplete')
        scores: dict[ledger.SpotPlacementLocation, ledger.SpotPlacementScore] = {}
        for row in ledger.rows(reply, 'SpotPlacementScores'):
            region = ledger.text(row, 'Region')
            if region not in request.regions:
                continue
            place = (ledger.SpotPlacementZone(region, ledger.text(row, 'AvailabilityZoneId')) if zonal
                     else ledger.SpotPlacementRegion(region))
            scores[place] = ledger.SpotPlacementScore(place, ledger.instant(row, 'Score'))
        return ledger.SpotPlacementSample(request, now, tuple(scores.values()))
    except AwsUnavailable as error:
        code = aws_error_code(error, operation='GetSpotPlacementScores')
        reason = saved_read_failure(error, code, 'AWS request failed')
        return ledger.SpotPlacementFailure(request, now, reason)
    except (OSError, ValueError, subprocess.SubprocessError) as error:
        return ledger.SpotPlacementFailure(request, now, type(error).__name__)


def collect_spot_placement(api: AwsCli, requests: Sequence[ledger.SpotPlacementRequest],
                           history: Sequence[ledger.SpotPlacementReading], now: int) -> tuple[ledger.SpotPlacementReading, ...]:
    """Refresh accepted shapes and add at most one shape after the initial shapes."""
    first = now - ledger.SPOT_PLACEMENT_RETENTION_SECONDS
    accepted = {row.request for row in history if isinstance(row, ledger.SpotPlacementSample) and first <= row.at <= now}
    recent = {row.request for row in history if now - 24 * 3600 < row.at <= now}
    shapes: dict[tuple[ledger.SpotPlacementScope, int, ledger.SpotPlacementTypeSet],
                 list[ledger.SpotPlacementRequest]] = {}
    for request in requests:
        shapes.setdefault((request.scope, request.boxes, request.type_set), []).append(request)
    scheduled: list[list[ledger.SpotPlacementRequest]] = []
    pending: list[list[ledger.SpotPlacementRequest]] = []
    initial_accepted = True
    for (scope, boxes, _), batches in shapes.items():
        if scope is ledger.SpotPlacementScope.REGION and boxes == 8:
            scheduled.append(batches)
            initial_accepted = initial_accepted and accepted.issuperset(batches)
        elif accepted.issuperset(batches):
            scheduled.append(batches)
        else:
            pending.append(batches)

    readings: list[ledger.SpotPlacementReading] = []
    can_start = True
    for batches in (*scheduled, *(pending[:1] if initial_accepted else ())):
        new = set(batches) - recent
        if not can_start and (new or batches in pending):
            continue
        if new and len(recent) + len(new) > ledger.SPOT_PLACEMENT_AWS_24_HOUR_CONFIGURATION_LIMIT:
            can_start = False
            continue
        recent.update(new)
        results = tuple(read_spot_placement(api, request, now) for request in batches)
        readings.extend(results)
        can_start = can_start and all(isinstance(result, ledger.SpotPlacementSample) for result in results)
    return tuple(readings)


def scaler_snapshot_api(configuration: conf.ConfigRead, credential_file: Path, execute: AwsExecutor,
                        *, single_attempt: bool = False) -> AwsCli:
    environment = {key: value for key, value in os.environ.items() if key not in (
        'AWS_ACCESS_KEY_ID', 'AWS_SECRET_ACCESS_KEY', 'AWS_SESSION_TOKEN', 'AWS_SECURITY_TOKEN',
        'AWS_CONFIG_FILE', 'AWS_PROFILE', 'AWS_DEFAULT_PROFILE')}
    environment['AWS_SHARED_CREDENTIALS_FILE'] = str(credential_file)
    environment['AWS_CONFIG_FILE'] = os.devnull
    environment['AWS_EC2_METADATA_DISABLED'] = 'true'
    if single_attempt:
        environment['AWS_MAX_ATTEMPTS'] = '1'

    def scaler_execute(arguments: Sequence[str], *, capture_output: bool, text: bool,
                       timeout: float, check: bool, env: dict[str, str] | None = None) -> subprocess.CompletedProcess[str]:
        _ = env
        return execute(arguments, capture_output=capture_output, text=text, timeout=timeout, check=check, env=environment)

    return AwsCli(configuration.text('credentials_profile'), configuration.text('region'),
                  configuration.number('aws_timeout_s'), scaler_execute)


def placement_snapshot(settings_path: Path, directory: Path, *, execute: AwsExecutor = execute_command,
                       clock: Callable[[], float] = time.time) -> None:
    """Collect placement scores once per UTC hour, independent of prices."""
    from scripts.aws_target import admin_secrets

    try:
        credential_file = admin_secrets.credentials_file()
        if not credential_file.is_file():
            return
        requests = spot_placement_requests(conf.read_or_repository('cloud_gate'))
        api = scaler_snapshot_api(conf.read(settings_path), credential_file, execute, single_attempt=True)
        directory.mkdir(parents=True, exist_ok=True)
        with (directory / 'spot-placement-scores.lock').open('a+') as lock:
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                return
            now = int(clock())
            hour = str(now // 3600)
            _ = lock.seek(0)
            if lock.read().strip() == hour:
                return
            try:
                history = ledger.read_spot_placement_scores(directory)
            except (OSError, ValueError, KeyError) as error:
                print(f'aws_target: Spot placement history unreadable: {type(error).__name__}', file=sys.stderr)
                history = ()
            # Claim the hour before AWS calls so a restart does not repeat them.
            _ = lock.seek(0)
            _ = lock.truncate()
            _ = lock.write(hour)
            lock.flush()
            readings = collect_spot_placement(api, requests, history, now)
            ledger.write_spot_placement_scores(directory, (*history, *readings), now)
    except (OSError, ValueError, KeyError) as error:
        print(f'aws_target: Spot placement scores unavailable: {type(error).__name__}', file=sys.stderr)


def hours_gap_message(day: str, size: str, region: str, check: run_cost.HoursCheck, limit: Decimal) -> str:
    gap = (f'The gap is {check.hours_gap_ratio:.0%}.' if check.hours_gap_ratio is not None
           else 'The gap covers all billed hours.')
    return '\n'.join((
        'AWS Spot hours differ from the cost ledger.',
        f'On {day} UTC, AWS billed {check.billed_hours or 0:.2f} h of {size} Spot in {region}.',
        f'The cost ledger records {check.box_hours:.2f} h for that size, region, and day.',
        f'{gap} The limit is {limit:.0%}.',
        'File an investigation for this gap and add it to the list.',
    ))


def send_hours_gap(message: str, delivery_timeout: float) -> bool:
    """Send the hours gap to the AWS cost duty. A switched-off alert counts as sent."""
    from scripts.production import staff

    if not switch.allowed(HOURS_GAP_ALERT):
        return True
    return send_duty_notice(staff.Duty.AWS_COST_CHANGES, 'AWS hours check', message, delivery_timeout)


def send_duty_notice(duty: staff.Duty, sender: str, message: str, delivery_timeout: float, *, urgent: bool = False) -> bool:
    from scripts.production import duty_alert

    try:
        recipient = duty_alert.recipient(duty)
        command = send_argv('--to', recipient.address, '--from', sender,
                            '--timeout', f'{delivery_timeout:g}', '--text', recipient.message(message), urgent=urgent)
        result = subprocess.run(command, capture_output=True, text=True, check=False,
                                timeout=send_budget.seconds(delivery_timeout))
    except (OSError, ValueError, subprocess.SubprocessError):
        return False
    outcome = send_result.send_outcome(result.returncode, result.stdout)
    return (isinstance(outcome, send_result.ConfirmedSendOutcome)
            and outcome.header.outcome in ('sent', 'kept', 'skipped', 'queued'))


def aws_read_reason(error: Exception, limit: int) -> str:
    if isinstance(error, subprocess.TimeoutExpired):
        seconds = str(error.timeout).removesuffix('.0')
        return f'timeout after {seconds} s'[:limit]
    if isinstance(error, subprocess.CalledProcessError):
        return f'command exited with status {error.returncode}'[:limit]

    from scripts.aws_target import admin_secrets

    raw_lines: list[str] = []
    for raw_line in str(error).splitlines():
        if SNAPSHOT_DUMP_LINE.match(raw_line.lstrip()):
            break
        raw_lines.append(raw_line)
    redacted = admin_secrets.redact('\n'.join(raw_lines))
    lines = [line.strip() for line in redacted.splitlines() if line.strip()]
    line = next((line for line in lines if any(re.match(pattern, line)
                 for pattern in SNAPSHOT_ERROR_PATTERNS)), lines[0] if lines else '')
    return admin_secrets.redact(' '.join(line.split()))[:limit]


class CpuGateImageCheckHeld(RuntimeError):
    """A refused key stopped the CPU gate image check."""


class CpuGateImageFailure(TypedDict):
    state: Literal['missing', 'read failed']
    reason: str


def cpu_gate_image_read_failure(error: Exception, limit: int) -> CpuGateImageFailure:
    reason = aws_read_reason(error, limit) or type(error).__name__
    return {'state': 'read failed', 'reason': reason}


def cpu_gate_image_check(configuration: conf.ConfigRead, *, directory: Path | None = None,
                         execute: AwsExecutor = execute_command) -> tuple[int, dict[str, CpuGateImageFailure]]:
    """Read the current CPU gate image status in each gate region."""
    from scripts.aws_target import admin_secrets

    # The deploy and trial commands import AWS helpers from this module.
    trial = import_module('scripts.aws_target.aws_trial')
    deployment = import_module('scripts.aws_target.deploy')
    host_revision = cast(Callable[[], str], trial.host_nixpkgs_revision)
    image_description = cast(Callable[[dict[str, object]], str], deployment.cpu_gate_image_description)

    gate = conf.read_or_repository('cloud_gate')
    regions = tuple(dict.fromkeys(gate.words('regions')))
    reason_limit = configuration.whole('snapshot_error_reason_max_chars')
    try:
        description = image_description({'revision': host_revision(), 'packages': list(gate.words('packages'))})
        api = scaler_snapshot_api(configuration, admin_secrets.credentials_file(), execute, single_attempt=True)
    except (OSError, ValueError, KeyError) as error:
        return len(regions), dict.fromkeys(regions, cpu_gate_image_read_failure(error, reason_limit))

    def read_region(region: str) -> CpuGateImageFailure | None:
        if directory is not None and isinstance(key_refusal.read(directory), key_refusal.KeyRefused):
            raise CpuGateImageCheckHeld
        try:
            reply = api.in_region(region).call('describe-images', '--owners', 'self', '--filters',
                                               f'Name=description,Values={description}')
            if any(image.get('Description') == description and image.get('State') == 'available'
                   for image in ledger.rows(reply, 'Images')):
                return None
            return {'state': 'missing', 'reason': CPU_GATE_IMAGE_MISSING_REASON}
        except (AwsUnavailable, OSError, ValueError, subprocess.SubprocessError) as error:
            return cpu_gate_image_read_failure(error, reason_limit)

    with ThreadPoolExecutor(max_workers=8) as workers:
        return len(regions), {region: failure for region, failure in zip(regions, workers.map(read_region, regions))
                              if failure is not None}


def cpu_gate_image_alert_text(count: int, failures: dict[str, CpuGateImageFailure]) -> tuple[str, str, str]:
    groups: dict[tuple[str, str], list[str]] = defaultdict(list)
    for region, failure in failures.items():
        groups[failure['state'], failure['reason']].append(region)
    missing: list[str] = []
    read_failed: list[str] = []
    for (status, reason), regions in groups.items():
        all_regions = len(regions) == count
        names = ', '.join(regions)
        if status == 'missing':
            missing.append(f'All {count} gate regions: no current image' if all_regions else f'No current image: {names}')
        else:
            if re.fullmatch(r'timeout after [0-9]+(?:\.[0-9]+)? s', reason):
                reason = f'AWS gave no answer ({reason})'
            read_failed.append(f'All {count} gate regions: {reason}' if all_regions else f'{reason}: {names}')
    notices: list[str] = []
    if missing:
        notices.extend(('RED ALERT: CPU gate images are unavailable.', *missing, CPU_GATE_IMAGE_ACTION))
    if read_failed:
        notices.extend(('RED ALERT: The CPU gate image check cannot read AWS.', *read_failed, CPU_GATE_IMAGE_READ_NOTICE))
    if missing and read_failed:
        action = 'Run the CPU gate image step for missing images and wait for the next AWS check for read failures.'
    elif missing:
        action = CPU_GATE_IMAGE_ACTION
    else:
        action = CPU_GATE_IMAGE_READ_ACTION if read_failed else ''
    return '\n'.join((*missing, *read_failed)), action, '\n'.join(notices)


class CpuGateImageAlertState(TypedDict, total=False):
    last_check: int
    region_count: int
    last_send: int
    fault_since: int
    failures: dict[str, CpuGateImageFailure]
    recovery_pending: bool


def read_cpu_gate_image_alert_state(path: Path) -> CpuGateImageAlertState:
    try:
        values = ledger.mapping(cast(object, json.loads(path.read_text())))
    except (FileNotFoundError, ValueError):
        return {}
    state: CpuGateImageAlertState = {}
    for key in ('last_check', 'last_send', 'fault_since', 'region_count'):
        value = values.get(key)
        if type(value) is int:
            state[key] = value
    failures = values.get('failures')
    if isinstance(failures, dict):
        parsed: dict[str, CpuGateImageFailure] = {}
        for region, failure in cast(dict[object, object], failures).items():
            if not isinstance(region, str):
                continue
            if isinstance(failure, str):
                if failure == CPU_GATE_IMAGE_MISSING_REASON:
                    parsed[region] = {'state': 'missing', 'reason': failure}
                else:
                    parsed[region] = {'state': 'read failed', 'reason': 'an earlier read failed'}
            elif isinstance(failure, dict):
                fields = cast(dict[object, object], failure)
                status, reason = fields.get('state'), fields.get('reason')
                if status in ('missing', 'read failed') and isinstance(reason, str):
                    parsed[region] = {'state': status, 'reason': reason}
        state['failures'] = parsed
    if values.get('recovery_pending') is True:
        state['recovery_pending'] = True
    return state


def cpu_gate_image_check_due(configuration: conf.ConfigRead, state: CpuGateImageAlertState, now: int) -> bool:
    last_check = state.get('last_check')
    return (last_check is None or 'failures' not in state
            or not 0 <= now - last_check < configuration.whole('cpu_gate_image_check_interval_s'))


def cpu_gate_image_notice_due(configuration: conf.ConfigRead, state: CpuGateImageAlertState, now: int) -> bool:
    if not state.get('failures'):
        return False
    last_send = state.get('last_send')
    return last_send is None or not 0 <= now - last_send < configuration.whole('cpu_gate_image_alert_repeat_s')


def cpu_gate_image_alert_tick(settings_path: Path, directory: Path, *, execute: AwsExecutor = execute_command,
                              clock: Callable[[], float] = time.time) -> None:
    """Check live images and send one notice when a fault starts, repeats, or clears."""
    configuration = conf.read(settings_path)
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / CPU_GATE_IMAGE_ALERT_STATE
    with exclusive(path.with_suffix('.lock'), wait=False) as lock:
        if lock is LockResult.BUSY:
            return
        state = read_cpu_gate_image_alert_state(path)
        now = int(clock())
        saved_state = json.dumps(state) + '\n'
        failures = state.get('failures', {})
        count = state.get('region_count', 0)
        if cpu_gate_image_check_due(configuration, state, now):
            state['last_check'] = now
            claimed_state = json.dumps(state) + '\n'
            write_text_atomic(path, claimed_state)
            try:
                count, failures = cpu_gate_image_check(configuration, directory=directory, execute=execute)
            except CpuGateImageCheckHeld:
                write_text_atomic(path, saved_state)
                return
            saved_state = claimed_state
            state['failures'] = failures
            state['region_count'] = count
        elif not cpu_gate_image_notice_due(configuration, state, now):
            return
        if failures:
            since = state.setdefault('fault_since', now)
            _ = state.pop('recovery_pending', None)
            happened, action, message = cpu_gate_image_alert_text(count, failures)
            if (cpu_gate_image_notice_due(configuration, state, int(clock())) and switch.allowed(CPU_GATE_IMAGE_ALERT)
                    and send_cpu_gate_image_notice(configuration, message, urgent=True)):
                state['last_send'] = int(clock())
            alert = active.ActiveAlert(happened=happened, since=since, action=action, notice=message,
                                       sent_to='aws-gate-faults duty' if 'last_send' in state else '—',
                                       clears='All gate regions have current images.')
        else:
            alert = None
            _ = state.pop('fault_since', None)
            if state.pop('last_send', None) is not None:
                state['recovery_pending'] = True
            message = f'CPU gate images are in all {count} gate regions again.'
            if state.get('recovery_pending') and (not switch.allowed(CPU_GATE_IMAGE_ALERT)
                    or send_cpu_gate_image_notice(configuration, message, urgent=False)):
                del state['recovery_pending']
        updated_state = json.dumps(state) + '\n'
        if updated_state != saved_state:
            write_text_atomic(path, updated_state)
        try:
            if alert is None:
                active.clear(CPU_GATE_IMAGE_ALERT)
            else:
                active.record(CPU_GATE_IMAGE_ALERT, alert)
        except OSError as error:
            print(f'aws_target: could not update the Alerts page state ({type(error).__name__})', file=sys.stderr)


def send_cpu_gate_image_notice(configuration: conf.ConfigRead, message: str, *, urgent: bool) -> bool:
    from scripts.production import staff

    if send_duty_notice(staff.Duty.AWS_GATE_FAULTS, 'AWS CPU gate image check', message,
                        configuration.number('snapshot_notification_timeout_s'), urgent=urgent):
        return True
    print('aws_target: CPU gate image notice remains pending', file=sys.stderr)
    return False


def hours_gap_notices(settings_path: Path, directory: Path, *, clock: Callable[[], float] = time.time) -> int:
    """Send one alert per type, region, and UTC day above the gap limit."""
    configuration = conf.read(settings_path)
    limit = conf.decimal(configuration.text('billed_hours_gap_max_ratio'))
    end = datetime.fromtimestamp(clock(), UTC)
    days = configuration.whole('run_cost_days')
    start = end - timedelta(days=days)
    try:
        scope = hours_check_scope(conf.read_or_repository('cloud_gate'))
        settlement = run_cost.read_bill_settlement_policy(configuration)
        checks = run_cost.day_hours_checks(ledger.CostLedger(directory), start, end, configuration.text('region'),
                                           configuration.text('instance_type'), scope, limit, settlement=settlement)
    except (ledger.LedgerUnavailable, OSError, ValueError, KeyError, TypeError, ArithmeticError) as error:
        print(f'aws_target: hours check unavailable: {type(error).__name__}: {error}', file=sys.stderr)
        return 1
    path = directory / 'hours-gap-notices.json'
    saved = ledger.mapping(cast(object, json.loads(path.read_text()))).get('claimed') if path.exists() else None
    # A day before the window is never checked again, so its key is dropped.
    claimed = {key for key in (cast(list[object], saved) if isinstance(saved, list) else [])
               if isinstance(key, str) and key.rpartition(':')[2] >= start.date().isoformat()}
    def save() -> None:
        write_text_atomic(path, json.dumps({'claimed': sorted(claimed)}) + '\n')
    status = 0
    for (size, region, day), check in sorted(checks.items()):
        key = f'aws-hours-gap:{size}:{region}:{day}'
        if not check.hours_gap_over or key in claimed:
            continue
        message = hours_gap_message(day, size, region, check, limit)
        if send_hours_gap(message, configuration.number('snapshot_notification_timeout_s')):
            claimed.add(key)
            save()
        else:
            print(f'aws_target: hours gap notice for {size} in {region} on {day} remains pending', file=sys.stderr)
            status = 1
    save()
    return status


class QuotaHistoryCallFailed(RuntimeError):
    """Carry a safe reason for a failed quota history call."""


def read_snapshot_quota_requests(regions: tuple[str, ...], timeout: float,
                                 execute: AwsExecutor) -> tuple[quota_requests.RegionalQuotaRequests, ...]:
    """Collect independent quota request readings with the plan identity."""
    from scripts.aws_target import plan_identity, plan_run

    if not regions:
        return ()
    deadline = monotonic() + timeout
    missed_deadline = quota_requests.QuotaRequestsNotMeasured('The quota request history deadline expired.')
    known_codes = {'AccessDenied', 'AccessDeniedException', 'NoSuchResourceException',
                   'ServiceException', 'ThrottlingException', 'TooManyRequestsException'}
    unavailable = 'QuotaHistoryUnavailable'

    def safe_reason(error: AwsUnavailable) -> str:
        code = aws_error_code(error)
        return saved_read_failure(error, code if code in known_codes else '', unavailable)

    def execute_history(arguments: Sequence[str], *, capture_output: bool, text: bool, timeout: float,
                        check: bool, env: dict[str, str] | None = None) -> subprocess.CompletedProcess[str]:
        # Classify the failure before the plan executor removes the CLI diagnostic.
        try:
            result = execute(arguments, capture_output=capture_output, text=text, timeout=timeout, check=check, env=env)
        except (TimeoutError, subprocess.TimeoutExpired):
            raise QuotaHistoryCallFailed(ReadFailureCause.TIMEOUT) from None
        except AwsUnavailable as error:
            raise QuotaHistoryCallFailed(safe_reason(error)) from None
        if result.returncode:
            raise QuotaHistoryCallFailed(safe_reason(AwsUnavailable(result.stderr)))
        return result

    plan = plan_run.PlanRun(plan_identity.plan_credentials, execute_history, time.sleep)

    def read(region: str, code: str) -> quota_requests.QuotaRequestReading:
        remaining = deadline - monotonic()
        if remaining <= 0:
            return missed_deadline
        api = plan.api(region, remaining)
        try:
            requests = quota_requests.read_quota_requests(api, code)
            reading: quota_requests.QuotaRequestReading = max(requests, key=lambda request: request.order_time,
                                                              default=quota_requests.NoQuotaRequest())
        except QuotaHistoryCallFailed as error:
            reading = quota_requests.QuotaRequestReadFailed(str(error))
        except Exception:
            reading = quota_requests.QuotaRequestReadFailed(unavailable)
        return reading if monotonic() < deadline else missed_deadline

    # Each worker runs one AWS program of about 60 MB, so six workers keep the hourly job under 500 MB (List 3008).
    workers = ThreadPoolExecutor(max_workers=6)
    try:
        try:
            _ = workers.submit(lambda: plan.credential).result(timeout=max(0, deadline - monotonic()))
        except TimeoutError:
            return tuple(quota_requests.RegionalQuotaRequests(region, missed_deadline, missed_deadline)
                         for region in regions)
        except plan_identity.PlanIdentityRefused as error:
            not_measured = quota_requests.QuotaRequestsNotMeasured(str(error))
            return tuple(quota_requests.RegionalQuotaRequests(region, not_measured, not_measured)
                         for region in regions)
        codes = (quota_requests.STANDARD_SPOT_QUOTA, quota_requests.GPU_SPOT_QUOTA)
        pending = {(region, code): workers.submit(read, region, code) for region in regions for code in codes}
        done, _ = wait(pending.values(), timeout=max(0, deadline - monotonic()))
        readings = {key: future.result() if future in done else missed_deadline for key, future in pending.items()}
        return tuple(quota_requests.RegionalQuotaRequests(
            region, readings[region, codes[0]], readings[region, codes[1]]) for region in regions)
    finally:
        workers.shutdown(wait=False, cancel_futures=True)


def snapshot(settings_path: Path, directory: Path, *, execute: AwsExecutor = execute_command,
             clock: Callable[[], float] = time.time,
             notify: Callable[[str, push_texts.RenderedPush, float], bool] = snapshot_failure_notice,
             force: bool = False, allow_aws_unavailable: bool = False) -> int:
    """Replace successful regional reads and preserve failed regional reads.

    Use force to read early without moving the refresh interval.
    Use allow_aws_unavailable to accept AWS read failures."""
    # Import here because administrator deployment also uses the shared read functions.
    from scripts.aws_target import admin_secrets

    configuration = conf.read(settings_path)
    values = conf.read_or_repository('cloud_gate')
    regions = tuple(dict.fromkeys(values.words('spot_candidate_regions')))
    sizes = gate_sizes(values)
    directory.mkdir(parents=True, exist_ok=True)
    with (directory / 'spot-prices.lock').open('a+') as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return 0
        now = int(clock())
        _ = lock.seek(0)
        try:
            last = int(lock.read().strip() or '0')
        except ValueError:
            last = 0
        if not force and last and 0 <= now - last < configuration.whole('price_refresh_seconds'):
            return 0
        # The stamp is the last scheduled read, written before the reads, so a read that fails or stops does not
        # repeat within the refresh interval. A forced read leaves it, so the next hourly read still runs.
        if not force:
            _ = lock.seek(0)
            _ = lock.truncate()
            _ = lock.write(str(now))
            lock.flush()
        api = scaler_snapshot_api(configuration, admin_secrets.credentials_file(), execute)
        document = read_snapshot(directory)
        prices = list(ledger.rows(document, 'prices'))
        readings = list(ledger.rows(document, 'regions')) if 'regions' in document else []
        reason_limit = configuration.whole('snapshot_error_reason_max_chars')
        failures = {row.region: row for row in snapshot_failures(document)}
        status = 0
        aws_unavailable = False
        read_prices: list[ledger.RegionalSpotPrice] = []
        for region in regions:
            read_name = 'price'
            try:
                target = api.in_region(region)
                regional = fetch_spot_prices(target, sizes, now)
                read_name = 'Standard quota'
                standard = spot_quota(target)
                read_name = 'G and VT quota'
                gpu = spot_quota(target, quota_requests.GPU_SPOT_QUOTA)
                prices = [row for row in prices if row.get('region') != region]
                prices.extend(dict(region=row.region, zone=row.zone, instance_type=row.instance_type,
                    usd_per_hour=str(row.usd_per_hour), read_at=row.read_at) for row in regional)
                readings = [row for row in readings if row.get('region') != region]
                readings.append(dict(region=region, read_at=now, requested_types=list(sizes),
                                     standard_vcpus=str(standard), gpu_vcpus=str(gpu)))
                read_prices.extend(regional)
                _ = failures.pop(region, None)
            except (AwsUnavailable, OSError, ValueError, KeyError, TypeError, ArithmeticError, subprocess.SubprocessError) as error:
                reason = aws_read_reason(error, reason_limit)
                print(f'aws_target: snapshot {region} {read_name} unavailable: {type(error).__name__}: {reason}', file=sys.stderr)
                failures[region] = SnapshotFailure(region, now, read_name, type(error).__name__, reason)
                if isinstance(error, AwsUnavailable):
                    aws_unavailable = True
                else:
                    status = 1
        current_failures = tuple(failures[region] for region in regions if region in failures)
        output: dict[str, object] = {'prices': prices, 'regions': readings, 'failures': [
            dict(region=row.region, at=row.at, read=row.read, error=row.error, reason=row.reason)
            for row in current_failures]}
        try:
            request_readings = read_snapshot_quota_requests(regions, api.timeout_s, execute)
        except Exception:
            unavailable = quota_requests.QuotaRequestReadFailed('QuotaHistoryUnavailable')
            request_readings = tuple(quota_requests.RegionalQuotaRequests(region, unavailable, unavailable)
                                     for region in regions)
        output['quota_requests'] = [
            {'region': row.region, 'standard': quota_requests.request_record(row.standard),
             'gpu': quota_requests.request_record(row.gpu)}
            for row in request_readings]
        access_failures = tuple(row for row in current_failures if snapshot_permission_failure(row))
        streak: SnapshotFailureStreak | SnapshotHealthy = SnapshotHealthy()
        if current_failures:
            previous = ledger.mapping(document['failure_streak']) if 'failure_streak' in document else {}
            since = ledger.instant(previous, 'since') if previous else now
            notice_claimed = previous.get('notice_claimed', previous.get('notified')) is True
            action_key = ledger.text(previous, 'action_key') if 'action_key' in previous else ''
            if access_failures and not action_key:
                # Save the key before creating the action so a retry uses the same key.
                action_key = f'action/{uuid4()}'
            streak = SnapshotFailureStreak(since, notice_claimed, action_key,
                                           previous.get('action_created') is True)

        def save_snapshot() -> None:
            if isinstance(streak, SnapshotFailureStreak):
                output['failure_streak'] = streak.record()
            content = json.dumps(output, sort_keys=True) + '\n'
            ledger.publish_spot_snapshot(directory, content)

        save_snapshot()
        try:
            price_days.record(directory, read_prices, now, configuration.whole('spot_price_days_keep'))
        except (OSError, ValueError, KeyError, TypeError, ArithmeticError) as error:
            print(f'aws_target: daily Spot prices not saved: {type(error).__name__}: {error}', file=sys.stderr)
            status = 1
        action_filed = False
        try:
            if isinstance(streak, SnapshotHealthy):
                stamp = datetime.fromtimestamp(now, UTC).isoformat()
                withdraw_price_read_action(ActionStore(), reason=f'The hourly read succeeded at {stamp}.')
            elif access_failures and not streak.action_created:
                file_price_read_action(access_failures, key=streak.action_key)
                action_filed = True
        except (ActionStoreError, OSError) as error:
            detail = ' '.join(str(error).split())
            print(f'aws_target: cannot update the AWS price read action: {detail}', file=sys.stderr)
            status = 1
        if access_failures and isinstance(streak, SnapshotFailureStreak):
            if action_filed:
                streak = replace(streak, action_created=True)
                save_snapshot()
            if not streak.notice_claimed:
                try:
                    push = snapshot_failure_push(access_failures)
                    timeout = configuration.number('snapshot_notification_timeout_s')
                except (OSError, ValueError, subprocess.SubprocessError) as error:
                    detail = ' '.join(str(error).split())
                    print(f'aws_target: snapshot user notice remains pending: {detail}', file=sys.stderr)
                else:
                    # Save the claim before delivery because note keys alone do not suppress repeats.
                    streak = replace(streak, notice_claimed=True)
                    save_snapshot()
                    if not notify(f'aws-spot-snapshot:{streak.since}', push, timeout):
                        streak = replace(streak, notice_claimed=False)
                        save_snapshot()
                        print('aws_target: snapshot user notice remains pending', file=sys.stderr)
        if aws_unavailable and allow_aws_unavailable:
            print('aws_target: AWS not available', file=sys.stderr)
        return status or int(aws_unavailable and not allow_aws_unavailable)


USAGE_ONLY = json.dumps({'Not': {'Dimensions': {'Key': 'RECORD_TYPE', 'Values': ['Credit', 'Refund']}}})


def fetch_account_charges(api: AwsCli, start: int, end: int, now: int,
                          read_usd: Decimal) -> tuple[ledger.ChargeRead, ...]:
    """Read daily account costs by usage type and count every API page.

    A read that fails after AWS answered a page raises ChargeReadError with the fee of the answered pages.
    """
    period = f'Start={datetime.fromtimestamp(start, UTC):%Y-%m-%d},End={datetime.fromtimestamp(end, UTC):%Y-%m-%d}'
    days: dict[str, ledger.ChargeRead] = {}
    token = ''
    pages = 0
    try:
        while True:
            arguments = ['--time-period', period, '--granularity', 'DAILY', '--metrics', 'UnblendedCost', 'UsageQuantity',
                         '--group-by', 'Type=DIMENSION,Key=USAGE_TYPE', '--filter', USAGE_ONLY, '--no-paginate']
            if token:
                arguments.extend(('--next-page-token', token))
            reply = api.call('get-cost-and-usage', *arguments, service='ce')
            pages += 1
            items = ledger.rows(reply, 'ResultsByTime')
            if not items:
                raise ValueError('Cost Explorer daily reply is unavailable')
            for item in items:
                bounds = ledger.mapping(item['TimePeriod'])
                day = ledger.text(bounds, 'Start')
                usage: list[ledger.UsageTypeCost] = []
                for group in ledger.rows(item, 'Groups'):
                    keys = cast(list[str], group['Keys'])
                    metrics = ledger.mapping(group['Metrics'])
                    cost = ledger.mapping(metrics['UnblendedCost'])
                    quantity = ledger.mapping(metrics['UsageQuantity'])
                    if cost.get('Unit') != 'USD':
                        raise ValueError('Cost Explorer requires USD')
                    # AWS can send a usage group with an empty quantity Unit. The Unit is only a label, so keep it as ''.
                    unit = quantity.get('Unit', '')
                    if not isinstance(unit, str):
                        raise ValueError('Cost Explorer usage unit is not text')
                    usage.append(ledger.UsageTypeCost(keys[0], conf.decimal(ledger.text(cost, 'Amount')),
                                                      conf.decimal(ledger.text(quantity, 'Amount')), unit))
                previous = days.get(day)
                combined: dict[str, ledger.UsageTypeCost] = {}
                for row in (*previous.usage_types, *usage) if previous else usage:
                    old = combined.get(row.usage_type, ledger.UsageTypeCost(row.usage_type, Decimal(0)))
                    combined[row.usage_type] = replace(row, usd=old.usd + row.usd, quantity=old.quantity + row.quantity)
                types = tuple(row for _, row in sorted(combined.items()))
                days[day] = ledger.ChargeRead(day, now,
                    int(datetime.fromisoformat(day).replace(tzinfo=UTC).timestamp()),
                    int(datetime.fromisoformat(ledger.text(bounds, 'End')).replace(tzinfo=UTC).timestamp()),
                    sum((row.usd for row in types), Decimal(0)), Decimal(0), Decimal(0), types,
                    item['Estimated'] is True or bool(previous and previous.provisional))
            token = str(reply.get('NextPageToken', ''))
            if not token:
                break
    except Exception as error:
        if not pages:
            raise
        raise ledger.ChargeReadError(str(error) or type(error).__name__, read_usd * pages) from error
    readings = tuple(days[day] for day in sorted(days))
    return (*readings[:-1], replace(readings[-1], query_usd=read_usd * pages))


def price_read_due(directory: Path, configuration: conf.ConfigRead, now: int) -> bool:
    """Say if no Spot quota row is current and no scheduled price read started in the refresh interval.

    The hourly read skips while AWS is off, so after AWS turns on the gate has no current quota row."""
    try:
        quotas = ledger.read_spot_quotas(directory)
    except (OSError, ValueError, KeyError, TypeError, ArithmeticError):
        quotas = ()
    if any(0 <= now - row.read_at <= configuration.whole('price_max_age_seconds') for row in quotas):
        return False
    try:
        last = int((directory / 'spot-prices.lock').read_text().strip() or '0')
    except FileNotFoundError:
        last = 0
    except (OSError, ValueError):
        return False
    return not (last and 0 <= now - last < configuration.whole('price_refresh_seconds'))


def start_price_read(settings_path: Path, directory: Path) -> None:
    """Start the hourly price read apart from the tick, because the read takes longer than the tick time limit."""
    _ = subprocess.Popen([sys.executable, str(Path(__file__).resolve()), 'snapshot', '--settings', str(settings_path),
                          '--directory', str(directory)], stdin=subprocess.DEVNULL, start_new_session=True)


def start_cpu_gate_image_check(settings_path: Path, directory: Path, now: int) -> None:
    """Start an image check or a due notice outside the account refresh time limit."""
    if not isinstance(aws_switch('claude-aws', 'hana-gpu', 'cargo-aws'), AwsOn):
        return
    state = read_cpu_gate_image_alert_state(directory / CPU_GATE_IMAGE_ALERT_STATE)
    configuration = conf.read(settings_path)
    if (cpu_gate_image_check_due(configuration, state, now)
            or (cpu_gate_image_notice_due(configuration, state, now) and switch.allowed(CPU_GATE_IMAGE_ALERT))):
        _ = subprocess.Popen([sys.executable, str(Path(__file__).resolve()), 'cpu-gate-image-check',
                              '--settings', str(settings_path), '--directory', str(directory)],
                             stdin=subprocess.DEVNULL, start_new_session=True)


_TICK_DEADLINE_ENV = 'AWS_TARGET_TICK_DEADLINE'
_ACCOUNT_REFRESH_CLOCK: ContextVar[Callable[[], float]] = ContextVar('account_refresh_clock', default=time.time)
_ACCOUNT_REFRESH_DEADLINE: ContextVar[float] = ContextVar('account_refresh_deadline', default=inf)


def _account_refresh_time() -> float:
    return _ACCOUNT_REFRESH_CLOCK.get()()


def _account_refresh_seconds_left() -> float:
    return _ACCOUNT_REFRESH_DEADLINE.get() - monotonic()


class _CostReadNotStarted(subprocess.TimeoutExpired):
    """The tick has no time to start this Cost Explorer command."""


@final
class AccountRefresh:
    def __init__(self, settings_path: Path, directory: Path, *,
                 execute: AwsExecutor = execute_command, clock: Callable[[], float] = _account_refresh_time,
                 start_read: Callable[[Path, Path], None] | None = None) -> None:
        self.settings_path = settings_path
        self.directory = directory
        self.execute = execute
        self.clock = clock
        self.start_read = start_read

    def tick(self) -> None:
        if not isinstance(aws_switch("claude-aws", "hana-gpu", "cargo-aws"), AwsOn):
            return
        now = int(self.clock())
        configuration = conf.read(self.settings_path)
        if price_read_due(self.directory, configuration, now):
            (start_price_read if self.start_read is None else self.start_read)(self.settings_path, self.directory)
        api = AwsCli(configuration.text('credentials_profile'), configuration.text('region'),
                     configuration.number('aws_timeout_s'), self._execute_cost_read)
        _ = self.refresh_charges(api, now, request_clock=self.clock)

    def _execute_cost_read(self, arguments: Sequence[str], *, capture_output: bool, text: bool,
                           timeout: float, check: bool, env: dict[str, str] | None = None
                           ) -> subprocess.CompletedProcess[str]:
        remaining = min(timeout, _account_refresh_seconds_left())
        if remaining <= 0:
            attempts = paid_calls.cost_explorer_attempts.get()
            if attempts is not None:
                attempts.count -= 1
            raise _CostReadNotStarted(arguments, timeout)
        return self.execute(arguments, capture_output=capture_output, text=text, timeout=remaining, check=check, env=env)

    def refresh_charges(self, api: AwsCli, now: int, *,
                        request_clock: Callable[[], float] | Literal['use supplied time'] = 'use supplied time'
                        ) -> ledger.ChargeRead | MeasurementUnavailable:
        """Use the request clock when the caller supplies one."""
        settings = read_settings(self.settings_path)

        def fetch(start: int, end: int, request_at: int, read_usd: Decimal) -> tuple[ledger.ChargeRead, ...] | None:
            try:
                return fetch_account_charges(api, start, end, request_at, read_usd)
            except Exception as error:
                if isinstance(error, _CostReadNotStarted) or isinstance(error.__cause__, _CostReadNotStarted):
                    return None
                code = refused_key_code(error)
                if code:
                    _save_key_refusal(self.directory, code, int(self.clock()))
                raise

        clock = request_clock if callable(request_clock) else lambda: now
        return ledger.CostLedger(self.directory).refresh_account_charges(self.settings_path, now,
            clock=clock, fetch=fetch, seconds_left=_account_refresh_seconds_left,
            settings=settings, request_clock=request_clock if callable(request_clock) else self.clock)


def refused_key_code(error: Exception) -> str:
    """Name the AWS code when AWS refused the key itself; empty for every other failure."""
    if isinstance(error, ledger.ChargeReadError) and isinstance(error.__cause__, AwsUnavailable):
        error = error.__cause__
    code = aws_error_code(error) if isinstance(error, AwsUnavailable) else ''
    return code if code in KEY_REFUSED_CODES else ''


def _save_key_refusal(directory: Path, code: str, at: int) -> None:
    try:
        key_refusal.write(directory, key_refusal.KeyRefused(code, at, off_seen=False))
    except OSError as error:
        print(f'aws_target: cannot save the AWS key hold: {error}', file=sys.stderr)


def key_refusal_holds(directory: Path) -> bool:
    """Hold every AWS call after a refused key until a tick sees all AWS machines off and a later tick sees one on."""
    refusal = key_refusal.read(directory)
    if isinstance(refusal, key_refusal.NoKeyRefusal):
        return False
    switch = aws_switch("claude-aws", "hana-gpu", "cargo-aws")
    if not isinstance(switch, AwsOn):
        # An unusable value is no proof that a person turned the machines off.
        if isinstance(switch, AwsOff) and not refusal.off_seen:
            key_refusal.write(directory, replace(refusal, off_seen=True))
        return True
    if not refusal.off_seen:
        return True
    key_refusal.clear(directory)
    print('aws_target: an AWS machine is on again after a refused key; AWS calls start again', file=sys.stderr)
    return False


def _start_cost_read_notice(settings_path: Path, directory: Path) -> None:
    try:
        book = ledger.CostLedger(directory)
        if not book.path.is_file():
            return
        notice = book.read_snapshot().charge_read_notice
        if not isinstance(notice, ledger.ChargeReadNoticePending) or notice.consecutive_failures < 2:
            return
        if switch.allowed(ledger.COST_READ_FAILED_ALERT):
            _ = subprocess.run(['systemd-run', '--user', '--collect', '--no-block', '--quiet', '--',
                                sys.executable, str(Path(__file__).resolve()), 'deliver-cost-read-notice',
                                '--settings', str(settings_path), '--directory', str(directory)], check=True)
    except (OSError, ValueError, subprocess.SubprocessError) as error:
        print(f'aws_target: cannot start the cost read notice ({type(error).__name__})', file=sys.stderr)


def controller_tick(settings_path: Path, directory: Path, *, refresh: Callable[[], object] | None = None,
                    clock: Callable[[], float] = time.time, deadline: float | None = None) -> int:
    """Refresh account charges within the tick deadline."""
    started = monotonic()
    if key_refusal_holds(directory):
        if refresh is None:
            _start_cost_read_notice(settings_path, directory)
        return 0
    status = 0
    if refresh is None:
        try:
            start_cpu_gate_image_check(settings_path, directory, int(clock()))
        except (OSError, ValueError) as error:
            print(f'aws_target: could not start the CPU gate image check ({type(error).__name__})', file=sys.stderr)
            status = 1
    try:
        tick_deadline = started + conf.read(settings_path).whole('account_refresh_timeout_seconds')
        if deadline is not None and isfinite(deadline):
            tick_deadline = min(tick_deadline, deadline)
        # Keep one second to save the result and stop a timed-out command.
        limit = _ACCOUNT_REFRESH_DEADLINE.set(tick_deadline - 1)
        token = _ACCOUNT_REFRESH_CLOCK.set(clock)
        try:
            _ = (AccountRefresh(settings_path, directory).tick if refresh is None else refresh)()
        finally:
            _ACCOUNT_REFRESH_CLOCK.reset(token)
            _ACCOUNT_REFRESH_DEADLINE.reset(limit)
    except (OSError, ValueError, RuntimeError, ArithmeticError, subprocess.SubprocessError) as error:
        print(f'aws_target: account refresh unavailable: {type(error).__name__}', file=sys.stderr)
        code = refused_key_code(error)
        if code:
            if isinstance(key_refusal.read(directory), key_refusal.NoKeyRefusal):
                _save_key_refusal(directory, code, int(clock()))
            print(f'aws_target: {key_refusal.REFUSED_REASON} ({code})', file=sys.stderr)
            return 1
        status = 1
    finally:
        if refresh is None:
            _start_cost_read_notice(settings_path, directory)
    return status


def refresh_switch_on() -> bool:
    """Check the live switches without recovery during the pause between ticks."""
    registry = conf.read('build_targets')
    if not isinstance(registry.settings, dict):
        return False
    for target in ('claude-aws', 'hana-gpu', 'cargo-aws'):
        try:
            if target_enabled(registry, target):
                return True
        except conf.Unusable:
            continue
    return False


class RestartNotice(TypedDict):
    token: str
    count: int
    since: float
    delivery: str


class RestartAlertState(TypedDict):
    boot: NotRequired[str]
    count: NotRequired[int]
    pid: NotRequired[int]
    code_change_pid: NotRequired[int]
    notice: NotRequired[RestartNotice]


def read_restart_alert(path: Path) -> RestartAlertState:
    try:
        raw = cast(object, json.loads(path.read_text()))
    except FileNotFoundError:
        return {}
    return cast(RestartAlertState, snapshot_codec.parse_snapshot_value(raw, RestartAlertState))


def restart_count(pid: int) -> int:
    result = subprocess.run(['systemctl', '--user', 'show', '--property=NRestarts,MainPID', '--',
                             'aws-target.service'], check=True, capture_output=True, text=True, timeout=5)
    properties = {key: value for line in result.stdout.splitlines() for key, _, value in (line.partition('='),)}
    if int(properties['MainPID']) != pid or (count := int(properties['NRestarts'])) < 0:
        raise ValueError('Invalid restart sample for this supervisor')
    return count


def restart_notice_text(count: int) -> str:
    return f'aws-target.service restarted. NRestarts is {count}. {SERVICE_RESTART_ACTION}'


def record_restart_alert(state: RestartAlertState) -> None:
    notice = state.get('notice')
    try:
        if notice is None:
            active.clear(SERVICE_RESTART_ALERT)
        else:
            active.record(SERVICE_RESTART_ALERT, active.ActiveAlert(
                happened='The AWS service restarted after a failure.', since=notice['since'],
                action=SERVICE_RESTART_ACTION, notice=restart_notice_text(notice['count']), sent_to=notice['delivery'],
                clears='The service completes a tick.'))
    except OSError as error:
        print(f'aws_target: cannot update the restart alert ({type(error).__name__})', file=sys.stderr)


def observe_service_restart(path: Path, settings_path: Path, pid: int) -> None:
    try:
        count, boot = restart_count(pid), boot_identity()
        path.parent.mkdir(parents=True, exist_ok=True)
        with exclusive(path.with_suffix('.lock')):
            state: RestartAlertState = read_restart_alert(path)
            if state.get('boot') != boot or count < state.get('count', 0):
                state = {'boot': boot}
            code_change_pid = state.pop('code_change_pid', 0)
            if count > state.get('count', 0) and (not code_change_pid or code_change_pid != state.get('pid')):
                state['notice'] = RestartNotice(token=f'aws-service-restart:{uuid4()}', count=count, since=time.time(),
                    delivery='Pending' if switch.allowed(SERVICE_RESTART_ALERT) else 'Off')
            state['count'] = count
            state['pid'] = pid
            write_text_atomic(path, json.dumps(state) + '\n', new_file_mode=0o600)
            record_restart_alert(state)
        deliver_service_restart(path, settings_path)
    except (OSError, ValueError, KeyError, subprocess.SubprocessError) as error:
        print(f'aws_target: cannot read the service restart count ({type(error).__name__})', file=sys.stderr)


def deliver_service_restart(path: Path, settings_path: Path) -> None:
    from scripts.production import duty_alert

    try:
        with exclusive(path.with_suffix('.send.lock'), wait=False) as access:
            if access is LockResult.BUSY:
                return
            with exclusive(path.with_suffix('.lock')):
                notice = read_restart_alert(path).get('notice')
                if notice is None or notice['delivery'] != 'Pending':
                    return
            if switch.allowed(SERVICE_RESTART_ALERT):
                settings = conf.read(settings_path)
                recipient = duty_alert.configured(settings, 'notification_recipient')
                timeout = settings.whole('notification_timeout_s')
                command = send_argv('--to', recipient.address, '--from', 'AWS target', '--key', notice['token'],
                                    '--once-per-key', '--timeout', str(timeout), '--text',
                                    recipient.message(restart_notice_text(notice['count'])),
                                    urgent=False)
                result = subprocess.run(command, check=False, capture_output=True, text=True,
                                        timeout=send_budget.seconds(timeout))
                outcome = send_result.send_outcome(result.returncode, result.stdout)
                if not isinstance(outcome, send_result.ConfirmedSendOutcome) or outcome.header.outcome not in (
                        'sent', 'kept', 'skipped', 'queued'):
                    return
                delivery = f'{outcome.header.outcome.capitalize()} to {recipient.address}'
            else:
                delivery = 'Off'
            with exclusive(path.with_suffix('.lock')):
                state = read_restart_alert(path)
                if state.get('notice') == notice:
                    notice['delivery'] = delivery
                    state['notice'] = notice
                    write_text_atomic(path, json.dumps(state) + '\n', new_file_mode=0o600)
                    record_restart_alert(state)
    except (conf.Unusable, OSError, ValueError, subprocess.SubprocessError) as error:
        print(f'aws_target: restart notice remains pending ({type(error).__name__})', file=sys.stderr)


def update_restart_after_tick(path: Path, *, code_change_pid: int = 0) -> bool:
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        with exclusive(path.with_suffix('.lock')):
            state = read_restart_alert(path)
            if code_change_pid:
                state['code_change_pid'] = code_change_pid
            else:
                _ = state.pop('notice', None)
            write_text_atomic(path, json.dumps(state) + '\n', new_file_mode=0o600)
            if not code_change_pid:
                record_restart_alert(state)
        return True
    except (OSError, ValueError) as error:
        print(f'aws_target: cannot save the restart alert state ({type(error).__name__})', file=sys.stderr)
        return False


def serve(settings_path: Path, directory: Path, *,
          run: Callable[..., subprocess.CompletedProcess[str]] = subprocess.run,
          pause: Callable[[float], None] = time.sleep, keep_running: Callable[[], bool] = lambda: True,
          code_version: Callable[[], str] | None = None, monitor_restarts: bool = False) -> int:
    """Bound each tick in a child process and release all tick locks between attempts."""
    if code_version is None:
        source_root = Path(__file__).resolve().parents[2]
        paths = loaded_source_paths(source_root)
        code_version = partial(source_version, source_root, paths)
        started_version = code_version()
        if changed_since(source_root, paths, SERVE_IMPORT_STARTED_AT_NS):
            started_version = 'source changed during import'
    else:
        started_version = code_version()
    restart_path = directory / SERVICE_RESTART_STATE
    pid = os.getpid()
    clear_after_tick = monitor_restarts
    if monitor_restarts:
        observe_service_restart(restart_path, settings_path, pid)
    while keep_running():
        if code_version() != started_version:
            if monitor_restarts:
                _ = update_restart_after_tick(restart_path, code_change_pid=pid)
            print('aws_target: the installed code changed; exiting so systemd restarts the service', file=sys.stderr)
            return 1
        settings = conf.read(settings_path)
        was_on = refresh_switch_on()
        timeout = settings.whole('account_refresh_timeout_seconds')
        previous_deadline = os.environ.get(_TICK_DEADLINE_ENV)
        os.environ[_TICK_DEADLINE_ENV] = str(monotonic() + timeout)
        try:
            result = run([sys.executable, str(Path(__file__).resolve()), 'tick', '--settings', str(settings_path),
                '--directory', str(directory)], timeout=timeout, check=False, text=True)
            if result.returncode == 0 and clear_after_tick:
                clear_after_tick = not update_restart_after_tick(restart_path)
        except (OSError, subprocess.SubprocessError) as error:
            print(f'aws_target: bounded tick failed: {type(error).__name__}', file=sys.stderr)
        finally:
            if previous_deadline is None:
                del os.environ[_TICK_DEADLINE_ENV]
            else:
                os.environ[_TICK_DEADLINE_ENV] = previous_deadline
        is_on = refresh_switch_on()
        if is_on and not was_on:
            continue
        was_on = is_on
        for _second in range(settings.whole('account_refresh_interval_seconds')):
            pause(1)
            is_on = refresh_switch_on()
            if is_on and not was_on:
                break
            was_on = is_on
    return 0


def hourly(settings_path: Path, directory: Path, *, allow_aws_unavailable: bool = False) -> int:
    """Read prices and placement scores and check billed hours while AWS is on."""
    # With AWS off, no charge refresh runs, so a provisional bill would give false hours-gap notices.
    if not isinstance(aws_switch("claude-aws", "hana-gpu", "cargo-aws"), AwsOn):
        return 0
    # After a refused key, each call is refused too; only the controller tick clears the record.
    if isinstance(key_refusal.read(directory), key_refusal.KeyRefused):
        return 0
    status = 0
    read_prices = partial(snapshot, allow_aws_unavailable=True) if allow_aws_unavailable else snapshot
    for label, operation in (('price snapshot', read_prices), ('hours-gap check', hours_gap_notices)):
        try:
            status = max(status, operation(settings_path, directory))
        except Exception as error:
            if allow_aws_unavailable and isinstance(error, AwsUnavailable):
                print(f'aws_target: {label}: AWS not available', file=sys.stderr)
                continue
            print(f'aws_target: {label} failed: {type(error).__name__}', file=sys.stderr)
            status = max(status, 1)
    if not isinstance(aws_switch("claude-aws"), AwsOn):
        return status
    try:
        placement_snapshot(settings_path, directory)
    except Exception as error:
        print(f'aws_target: placement snapshot failed: {type(error).__name__}', file=sys.stderr)
    return status


def report_gate_locks(directory: Path, hours: float, now: float) -> int:
    from scripts.buildlog.moments import nearest_rank

    by_step: dict[str, list[ledger.GateCostLedgerLock]] = defaultdict(list)
    for sample in ledger.gate_cost_ledger_locks(directory, now - hours * 3600, now):
        by_step[sample.step].append(sample)
    if not by_step:
        print(f'No cost-ledger lock samples in the last {hours:g} hours.')
        return 0
    print(f"{'Step':30} {'Samples':>7} {'Wait median (s)':>15} {'Wait p90 (s)':>12} "
          + f"{'Hold median (s)':>15} {'Hold p90 (s)':>12}")
    for step, samples in sorted(by_step.items()):
        waits = [sample.wait_s for sample in samples]
        holds = [sample.hold_s for sample in samples]
        print(f'{step:30} {len(samples):7d} {median(waits):15.6f} {nearest_rank(waits, 90):12.6f} '
              + f'{median(holds):15.6f} {nearest_rank(holds, 90):12.6f}')
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    _ = parser.add_argument('command', choices=('tick', 'snapshot', 'serve', 'open-gates', 'migrate-ledger',
                                                'deliver-cost-read-notice',
                                                'cpu-gate-image-check', 'cpu-gate-image-preview', 'gate-lock-timings'))
    _ = parser.add_argument('--settings', type=Path)
    _ = parser.add_argument('--directory', type=Path)
    _ = parser.add_argument('--tick-deadline', type=float, help=argparse.SUPPRESS)
    _ = parser.add_argument('--hours', type=float, help='Look back this many hours for gate-lock-timings (default: 24).')
    _ = parser.add_argument('--apply', action='store_true', help='Apply the ledger migration.')
    args = parser.parse_args(namespace=RefreshArguments())
    if args.apply and args.command != 'migrate-ledger':
        parser.error('--apply requires migrate-ledger')
    if args.command == 'migrate-ledger':
        return report_ledger_migration(args.directory, args.settings, int(time.time()), apply=args.apply)
    if args.command == 'gate-lock-timings':
        if args.hours <= 0 or not isfinite(args.hours * 3600):
            parser.error('--hours must be a finite positive number of hours')
        return report_gate_locks(args.directory, args.hours, time.time())
    if args.command == 'open-gates':
        from scripts.aws_target.open_gates import report
        return report(args.directory, int(time.time()))
    if args.command == 'snapshot':
        with ledger_writer(args.directory):
            return hourly(args.settings, args.directory)
    if args.command == 'serve':
        return serve(args.settings, args.directory, monitor_restarts=True)
    if args.command == 'deliver-cost-read-notice':
        with ledger_writer(args.directory):
            ledger.CostLedger(args.directory).deliver_cost_read_notice(args.settings)
        return 0
    if args.command == 'cpu-gate-image-check':
        if (isinstance(aws_switch('claude-aws', 'hana-gpu', 'cargo-aws'), AwsOn)
                and isinstance(key_refusal.read(args.directory), key_refusal.NoKeyRefusal)):
            with ledger_writer(args.directory):
                cpu_gate_image_alert_tick(args.settings, args.directory)
        return 0
    if args.command == 'cpu-gate-image-preview':
        count, failures = cpu_gate_image_check(conf.read(args.settings))
        if failures:
            _, _, message = cpu_gate_image_alert_text(count, failures)
        else:
            message = f'CPU gate images are in all {count} gate regions.'
        print(message)
        return 0
    deadline = args.tick_deadline
    if deadline is None and (inherited := os.environ.get(_TICK_DEADLINE_ENV)) is not None:
        try:
            deadline = float(inherited)
        except ValueError:
            parser.error(f'{_TICK_DEADLINE_ENV} must be a number')
    with ledger_writer(args.directory):
        return controller_tick(args.settings, args.directory, deadline=deadline)


class RefreshArguments(argparse.Namespace):
    def __init__(self) -> None:
        super().__init__()
        self.command: str = ''
        self.settings: Path = conf.path('aws_target')
        self.directory: Path = ssh_target_state_directory('aws')
        self.tick_deadline: float | None = None
        self.hours: float = 24
        self.apply: bool = False


def _has_ledger_writer_protocol(path: Path) -> bool:
    try:
        source = ast.parse(path.read_text(), filename=str(path))
    except (OSError, ValueError, SyntaxError):
        return False
    for node in source.body:
        if isinstance(node, ast.Assign) and any(isinstance(target, ast.Name) and target.id == 'LEDGER_WRITER_PROTOCOL'
                                                for target in node.targets):
            return isinstance(node.value, ast.Constant) and node.value.value == LEDGER_WRITER_PROTOCOL
    return False


def _ledger_writer_blockers(installed: Path, *, require_all: bool) -> dict[str, str]:
    writers = {
        'aws_target.py': 'builder state, prices, inventories, bills, and limit notices',
        'aws_trial.py': 'CPU and paired trial bookings',
        'cloud_gate.py': 'gate bookings, launch evidence, and cleanup',
        'deploy.py': 'deployment inventory and spending decisions',
        'gate_dispatch.py': 'gate dispatch settlement',
        'gpu_size_trial.py': 'GPU trial bookings, Hana records, and copy charges',
        'measurement.py': 'account bill refresh',
        'teardown.py': 'resource removal and inventory',
    }
    shared = tuple(installed / name for name in ('ledger.py', 'controller_lock.py'))
    shared_ready = all(_has_ledger_writer_protocol(path) for path in shared)
    blockers = {str(installed / script): purpose for script, purpose in writers.items()
                if (require_all or (installed / script).is_file())
                and (not shared_ready or not _has_ledger_writer_protocol(installed / script))}
    return blockers


def report_ledger_migration(directory: Path, settings_path: Path, now: int, *, apply: bool = False) -> int:
    """Compare a local copy or apply a verified migration to the selected folder."""
    installed = Path.home() / '.claude' / 'scripts' / 'aws_target'

    def verify_writers() -> None:
        blockers = _ledger_writer_blockers(installed, require_all=True)
        if blockers:
            raise ledger.LedgerUnavailable('Install version 3 writers before migration. ' + ', '.join(blockers))

    try:
        book = ledger.CostLedger(directory.resolve())
        gate_settings = conf.read_or_repository('cloud_gate')
        if apply:
            report = book.apply_gate_start_migration(settings_path.resolve(), gate_settings, now,
                                                     verify_writers=verify_writers)
            matches = True
        else:
            report, matches = book.gate_start_migration_report(settings_path.resolve(), gate_settings, now)
    except (OSError, ValueError, KeyError, TypeError, ArithmeticError) as error:
        operation = 'apply' if apply else 'dry run'
        print(f'Ledger migration {operation} failed. {error}', file=sys.stderr)
        return 1
    report['installed_writers_without_version_3'] = _ledger_writer_blockers(installed, require_all=apply)
    print(json.dumps(report, indent=2))
    return 0 if matches else 1


if __name__ == '__main__':
    raise SystemExit(main())
