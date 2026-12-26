#!/usr/bin/env -S ${HOME}/.claude/scripts/lib/py
"""Prepare local evidence and deploy resources only through an explicit user command.

Commands that need the account stack lock try it once.
If the lock is busy, they refuse before any passphrase prompt.
"""
from __future__ import annotations
try:
    with open(__file__[:__file__.rfind("/") + 1] + "../lib/package_root.py") as _package_root: exec(_package_root.read(), {"__file__": _package_root.name})
except FileNotFoundError:
    pass

import argparse
from collections import Counter
from configparser import ConfigParser
import csv
from io import StringIO
from collections.abc import Callable, Generator, Iterable, Mapping, Sequence
from contextlib import contextmanager, nullcontext
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from enum import StrEnum
from hashlib import sha256
import json
import math
import os
from pathlib import Path
import re
import shlex
import stat
from statistics import median
import subprocess
import sys
import tempfile
import threading
import time
from typing import ClassVar, TypedDict, cast, final
from uuid import uuid4


from scripts.aws_target.controller_lock import account_stack_lock, control_lock
from scripts.aws_target import admin_secrets, aws_test_identity, box, gate_probe, gate_retirement, gate_source, hana_image, ledger, machines, plan_identity, plan_run, quota_requests, remote, teardown
from scripts.aws_target.quota_amounts import REGION as REGION_NAME
from scripts.aws_target.aws_cli import aws_error_code, command_arguments
from scripts.aws_target.aws_target import AwsCli, AwsExecutor, AwsUnavailable, execute_command, fetch_account_charges, fetch_spot_prices, spot_quota, largest_gate_vcpus as largest_gate_vcpus, snapshot as read_price_snapshot
from scripts.aws_target.config import (BudgetNotificationAddress, DeploymentSettings, SpendingSettings, gate_spot_policy, trial_spot_policy,
    deployment_record, gate_deployment, gate_regions, money, positive_seconds,
    read_budget_notification_address, read_deployment_settings, read_settings)
from scripts.lib import build_folders, conf, process_stop
from scripts.build_targets import target_config
from scripts.lib.atomic_file import write_bytes_atomic, write_text_atomic
from scripts.lib.file_lock import LockResult

from scripts.aws_target.controller_lock import ledger_writer

LEDGER_WRITER_PROTOCOL = 3

TEMPLATE = Path(__file__).resolve().parents[2] / 'docs/plans/builds-aws/cloudformation.json'
# AWS CloudTrail retains 90 days of event history.
CLOUDTRAIL_HISTORY_DAYS = 90
QUOTA_PLAN_AUTH_FAILURES = frozenset(('InvalidClientTokenId', 'UnrecognizedClientException',
                                      'AuthFailure', 'SignatureDoesNotMatch'))
PROBE_DENIED_CODES = frozenset(('AccessDenied', 'AccessDeniedException', 'UnauthorizedOperation',
                               'Client.UnauthorizedOperation', 'Forbidden', '401', '403'))
CPU_GATE_IMAGE_PREFIX = teardown.CPU_GATE_IMAGE_PREFIX
CPU_GATE_IMAGE_REGION = teardown.CPU_GATE_IMAGE_REGION
CPU_GATE_IMAGE_MONTHLY_LIMIT = Decimal('0.50')
CPU_GATE_IMAGE_STATE = teardown.CPU_GATE_IMAGE_STATE
NO_CPU_GATE_REGISTRATION = 'no registration: run the image step'
CPU_GATE_PACKAGES_DIFFER = 'packages differ from the live list'


def cpu_gate_image_description(tools: dict[str, object]) -> str:
    return 'CPU gate tools ' + sha256(json.dumps(tools, sort_keys=True).encode()).hexdigest()


def snapshot_monthly_rate(api: AwsCli, region: str) -> Decimal:
    """Read the on-demand Standard snapshot rate for one region."""
    prices = api.in_region('us-east-1').call('get-products', '--service-code', 'AmazonEC2', '--filters',
        f'Type=TERM_MATCH,Field=regionCode,Value={region}',
        'Type=CONTAINS,Field=usagetype,Value=EBS:SnapshotUsage', service='pricing').get('PriceList')
    if not isinstance(prices, list):
        raise DeploymentRefused(f'{region}: AWS returned no snapshot price list')
    rates: list[Decimal] = []
    for entry in cast(list[object], prices):
        if not isinstance(entry, str):
            raise DeploymentRefused(f'{region}: AWS returned an invalid snapshot price')
        product = ledger.mapping(cast(object, json.loads(entry)))
        attributes = ledger.mapping(ledger.mapping(product['product'])['attributes'])
        usage = ledger.text(attributes, 'usagetype')
        if attributes.get('regionCode') != region or not (usage == 'EBS:SnapshotUsage' or usage.endswith('-EBS:SnapshotUsage')):
            continue
        for value in ledger.mapping(ledger.mapping(product['terms'])['OnDemand']).values():
            for dimension in ledger.mapping(ledger.mapping(value)['priceDimensions']).values():
                row = ledger.mapping(dimension)
                if row.get('unit') == 'GB-Mo' and row.get('beginRange') == '0' and row.get('endRange') == 'Inf':
                    rates.append(money(ledger.text(ledger.mapping(row['pricePerUnit']), 'USD')))
    if len(rates) != 1 or rates[0] <= 0:
        raise DeploymentRefused(f'{region}: AWS did not return one Standard snapshot rate')
    return rates[0]


def cpu_gate_snapshot_bytes(api: AwsCli, snapshot: str) -> int:
    rows = ledger.rows(api.call('describe-snapshots', '--snapshot-ids', snapshot), 'Snapshots')
    if (len(rows) != 1 or rows[0].get('SnapshotId') != snapshot or rows[0].get('State') != 'completed'
            or rows[0].get('StorageTier') != 'standard'):
        raise DeploymentRefused('The CPU gate image needs a completed Standard snapshot')
    stored_bytes = ledger.nonnegative_integer(rows[0], 'FullSnapshotSizeInBytes', unit=' bytes')
    if stored_bytes == 0:
        raise DeploymentRefused('AWS reported an empty CPU gate snapshot')
    return stored_bytes


def check_cpu_gate_copy_cost(api: AwsCli, snapshot: str, regions: Sequence[str]) -> dict[str, Decimal]:
    """Check every region before deployment copies an image."""
    stored_bytes = cpu_gate_snapshot_bytes(api, snapshot)
    gib = Decimal(stored_bytes) / 2**30
    print(f'CPU gate snapshot {snapshot}: {stored_bytes:,} stored bytes ({gib:.3f} GiB)', flush=True)
    prices: dict[str, Decimal] = {}
    for region in regions:
        monthly = gib * snapshot_monthly_rate(api, region)
        print(f'CPU gate image {region}: {monthly:.6f} USD per month for one copy', flush=True)
        prices[region] = monthly
    over_budget = [region for region, price in prices.items() if price > CPU_GATE_IMAGE_MONTHLY_LIMIT]
    if over_budget:
        raise DeploymentRefused('CPU gate image exceeds 0.50 USD per copy per month in ' + ', '.join(over_budget))
    return prices


def cpu_gate_snapshot(image: dict[str, object], root: str) -> str:
    mappings = ledger.rows(image, 'BlockDeviceMappings')
    if (len(mappings) != 1 or image.get('RootDeviceName') != root or mappings[0].get('DeviceName') != root
            or image.get('Architecture') != 'x86_64' or image.get('VirtualizationType') != 'hvm'):
        raise DeploymentRefused('The CPU gate image needs one x86-64 HVM root disk')
    return ledger.text(ledger.mapping(mappings[0]['Ebs']), 'SnapshotId')


class CloudTrailLookupEvent(TypedDict, total=False):
    EventSource: object
    EventName: object
    Username: object


def _cloudtrail_region_counts(api: AwsCli, arguments: Sequence[str]) -> Counter[tuple[str, str, str]]:
    counts: Counter[tuple[str, str, str]] = Counter()
    seen_tokens: set[str] = set()
    token = ''
    pages = 0
    while True:
        cursor = ('--next-token', token) if token else ()
        reply = api.call('lookup-events', *arguments, *cursor, service='cloudtrail')
        pages += 1
        for row in ledger.rows(reply, 'Events'):
            event = cast(CloudTrailLookupEvent, cast(object, row))
            username = event.get('Username')
            source = event.get('EventSource')
            name = event.get('EventName')
            if (username is not None and not isinstance(username, str)
                    or not isinstance(source, str) or not source
                    or not isinstance(name, str) or not name):
                raise AwsUnavailable('lookup-events: invalid event fields')
            counts[username or '', source, name] += 1
        next_token = reply.get('NextToken')
        if next_token is None or next_token == '':
            break
        if not isinstance(next_token, str) or next_token in seen_tokens:
            raise AwsUnavailable('lookup-events: invalid page token')
        seen_tokens.add(next_token)
        token = next_token
    print(f'{api.region} pages={pages} events={counts.total()}', flush=True)
    return counts


@dataclass(frozen=True)
class ScalerProbe:
    operation: str | gate_probe.GateCheck
    call: Callable[[AwsCli], object]
    success_reason: gate_probe.ProbeReason = gate_probe.ProbeReason.OK


@dataclass(frozen=True)
class ScalerProbeUnverified:
    reason: gate_probe.ProbeReason


@dataclass(frozen=True)
class ScalerProbePassed:
    pass


@dataclass(frozen=True)
class ScalerProbeFailure:
    operation: str
    code: str
    report: str
    advice: str = ''

    def next_step(self) -> str:
        if self.advice:
            return self.advice
        if self.code in PROBE_DENIED_CODES or self.code in ('AuthFailure', 'TerminationGrantDenied'):
            return 'Check the gate scaler permissions and repeat approved setup.'
        if ((self.operation, self.code) == ('get-cost-and-usage', 'LimitExceededException')
                or self.code.startswith(('Throttl', 'TooManyRequests', 'RequestTimeout'))
                or self.code in ('TimeoutExpired', 'TimeoutError', 'RequestLimitExceeded', 'SlowDown', '429',
                                 'InternalError', 'InternalFailure', 'ServiceUnavailable')
                or re.fullmatch(r'5[0-9]{2}', self.code)):
            return 'Run approved setup again.'
        return 'Check the failed operation and repeat approved setup.'


class TerminationGrantDenied(ValueError):
    pass


class ScalerIdentityMismatch(ValueError):
    pass


@dataclass(frozen=True)
class ScalerProbeRun:
    checks: tuple[gate_probe.ProbeCheck, ...]
    failures: tuple[ScalerProbeFailure, ...]


def run_scaler_probes(label: str, api: AwsCli, probes: Iterable[ScalerProbe], *,
                      show_codes: bool = False) -> ScalerProbeRun:
    checks: list[gate_probe.ProbeCheck] = []
    failures: list[ScalerProbeFailure] = []
    for probe in probes:
        code = ''
        advice = ''
        try:
            result = probe.call(api)
        except (KeyError, OSError, ValueError, AwsUnavailable, subprocess.SubprocessError) as error:
            cause = error.__cause__ if isinstance(error, ledger.ChargeReadError) else error
            if isinstance(cause, ledger.CostExplorerDailyLimit):
                code = 'The Cost Explorer daily read limit is reached'
                if not isinstance(cause, ledger.CostExplorerReadStoppedAtLimit):
                    code = 'not run. ' + code
                advice = str(cause)
            else:
                code = aws_error_code(cause, allow_status=show_codes) if isinstance(cause, AwsUnavailable) else ''
                code = code or (type(error).__name__ if show_codes else '')
            verdict = gate_probe.ProbeVerdict.FAIL
            reason = (gate_probe.ProbeReason.SCALER_IDENTITY_MISMATCH if isinstance(error, ScalerIdentityMismatch)
                      else gate_probe.ProbeReason.CHECK_FAILED)
        else:
            if isinstance(result, ScalerProbeUnverified):
                verdict = gate_probe.ProbeVerdict.UNVERIFIED
                reason = result.reason
            else:
                verdict = gate_probe.ProbeVerdict.PASS
                reason = probe.success_reason
        operation = probe.operation
        if not isinstance(operation, str):
            checks.append(gate_probe.ProbeCheck(operation, verdict, reason))
            operation = operation.operation
        report = gate_probe.format_verdict(operation, verdict, reason, failure_code=code, show_success_code=show_codes)
        if verdict is gate_probe.ProbeVerdict.FAIL:
            failures.append(ScalerProbeFailure(operation, code, report, advice))
        print(f'{label}: {report}', flush=True)
    return ScalerProbeRun(tuple(checks), tuple(failures))


def put_probe_object(api: AwsCli, bucket: str, key: str, content: bytes) -> None:
    with tempfile.TemporaryDirectory(prefix='scaler-probe-') as folder:
        body = Path(folder) / 'probe.json'
        _ = body.write_bytes(content)
        _ = api.call('put-object', '--bucket', bucket, '--key', key, '--body', str(body), service='s3api')


def get_probe_object(api: AwsCli, bucket: str, key: str, content: bytes) -> None:
    with tempfile.TemporaryDirectory(prefix='scaler-probe-') as folder:
        body = Path(folder) / 'probe.json'
        _ = api.call('get-object', '--bucket', bucket, '--key', key, str(body), service='s3api')
        if body.read_bytes() != content:
            raise ValueError('The probe object differs from the value sent')


@contextmanager
def step(command: str, text: str, settings: Path, *, hint: str = '') -> Generator[None]:
    """Show progress until the operation ends."""
    interval = conf.read(settings).number('deploy_progress_interval_s')
    stream = sys.stdout
    started = time.monotonic()
    stopped = threading.Event()
    start = f'{text} ({hint})' if hint else text
    print(f'{command}: {start}', file=stream, flush=True)

    def heartbeat() -> None:
        while not stopped.wait(interval):
            minutes = int((time.monotonic() - started) / 60)
            print(f'{command}: still {text}, {minutes} min', file=stream, flush=True)

    worker = threading.Thread(target=heartbeat, name='deployment-progress', daemon=True)
    worker.start()
    completed = False
    try:
        yield
        completed = True
    finally:
        stopped.set()
        worker.join()
        elapsed = time.monotonic() - started
        outcome = 'done in' if completed else 'failed after'
        print(f'{command}: {text} {outcome} {elapsed:.0f} s', file=stream, flush=True)


class DeploymentRefused(ValueError):
    """Current evidence does not permit a resource request."""


class GateRegionOperation(StrEnum):
    NETWORK = 'network'
    STACK = 'stack'


@dataclass
class GateRegionTimings:
    """Keep successful regional durations for the next deployment estimate."""

    _LABELS: ClassVar[dict[GateRegionOperation, str]] = {
        GateRegionOperation.NETWORK: 'checking the network and image',
        GateRegionOperation.STACK: 'updating the gate stack',
    }
    _path: Path
    _seconds: dict[GateRegionOperation, dict[str, float]]

    @classmethod
    def read(cls, directory: Path) -> GateRegionTimings:
        path = directory / 'gate-region-times.json'
        try:
            saved = remote.read_record(path)
            if saved.get('version') != 1:
                raise ValueError('Unsupported regional timing version')
            operations = ledger.mapping(saved['seconds'])
            seconds: dict[GateRegionOperation, dict[str, float]] = {}
            for operation in GateRegionOperation:
                if operation not in operations:
                    continue
                seconds[operation] = {}
                for region, value in ledger.mapping(operations[operation]).items():
                    if (isinstance(value, bool) or not isinstance(value, (int, float))
                            or not math.isfinite(value) or value < 0):
                        raise ValueError('Invalid regional duration')
                    seconds[operation][region] = float(value)
            return cls(path, seconds)
        except (OSError, ValueError, KeyError, OverflowError):
            return cls(path, {})

    def announce(self, operation: GateRegionOperation, regions: Sequence[str]) -> None:
        if not regions:
            return
        saved = self._seconds.get(operation, {})
        if saved:
            typical = median(saved.values())
            total = sum(saved.get(region, typical) for region in regions)
            estimate = f'expected total {total:.0f} s from saved regional times'
        else:
            estimate = 'expected total is not yet measured'
        print(f'cloud-gate: {self._LABELS[operation]} in {len(regions)} regions: {estimate}', flush=True)

    @contextmanager
    def measure(self, operation: GateRegionOperation, region: str, position: int, total: int,
                settings: Path) -> Generator[None]:
        started = time.monotonic()
        with step(f'cloud-gate: {region}', self._LABELS[operation], settings, hint=f'{position} of {total}'):
            yield
        self._seconds.setdefault(operation, {})[region] = time.monotonic() - started
        record = json.dumps({'version': 1, 'seconds': self._seconds}, sort_keys=True) + '\n'
        try:
            write_text_atomic(self._path, record)
        except OSError:
            print(f'cloud-gate: warning: could not write {self._path.name}', flush=True)


@dataclass
class RegionalStackDigests:
    """Store evidence for regional stacks that completed deployment."""

    path: Path
    entries: dict[str, object]
    _warned: bool = False

    @classmethod
    def read(cls, directory: Path) -> RegionalStackDigests:
        cache = cls(directory / 'regional-stack-digests.json', {})
        try:
            entries = remote.read_record(cache.path)
            for value in entries.values():
                entry = ledger.mapping(value)
                if entry.keys() != {'digest', 'StackId', 'LastUpdatedTime'}:
                    raise ValueError('Invalid regional stack digest fields')
                if not re.fullmatch(r'[0-9a-f]{64}', ledger.text(entry, 'digest')):
                    raise ValueError('Invalid regional stack digest')
                _ = ledger.text(entry, 'StackId')
                if entry['LastUpdatedTime'] is not None:
                    _ = ledger.text(entry, 'LastUpdatedTime')
        except FileNotFoundError:
            pass
        except (OSError, ValueError):
            cache._warn()
        else:
            cache.entries = entries
        return cache

    def save(self) -> None:
        try:
            write_text_atomic(self.path, json.dumps(self.entries, sort_keys=True) + '\n', new_file_mode=0o600)
        except OSError:
            self._warn()

    def _warn(self) -> None:
        if not self._warned:
            print(f'cloud-gate: warning: {self.path.name} is unavailable', flush=True)
            self._warned = True


def regional_stack_digest(digest: str, stack: dict[str, object]) -> dict[str, object]:
    """Bind the digest to a complete stack with a known identity."""
    status = stack.get('StackStatus')
    stack_id = stack.get('StackId')
    updated = stack.get('LastUpdatedTime')
    if status not in ('CREATE_COMPLETE', 'UPDATE_COMPLETE') or not isinstance(stack_id, str) or not stack_id:
        return {}
    # CloudFormation omits LastUpdatedTime until the first update.
    if (updated is None and status == 'CREATE_COMPLETE') or (isinstance(updated, str) and updated):
        return {'digest': digest, 'StackId': stack_id, 'LastUpdatedTime': updated}
    return {}


def quota_targets(home: str) -> tuple[tuple[tuple[str, ...], str, int, str], ...]:
    """Share the gate regions and quota codes between requests and reports.

    A region with only a price read has no gate stack, so a quota request there buys nothing."""
    values = conf.read_or_repository('cloud_gate')
    regions = gate_regions(home, values)
    return (
        (regions, 'L-34B43A08', values.whole('spot_quota_request_vcpus'), 'Spot'),
        (regions, 'L-3819A6DF', values.whole('gpu_spot_quota_request_vcpus'), 'G and VT Spot'),
    )


def quota_display_name(label: str) -> str:
    return 'Standard Spot' if label == 'Spot' else label


def _quota_request_timestamp(request: Mapping[str, object]) -> float:
    created = request.get('Created')
    return quota_requests.timestamp(request.get('LastUpdated') if created is None else created)


def _quota_request_age(created: float, now: float) -> str:
    """Show the age in the largest whole unit."""
    if not math.isfinite(created):
        return 'age unknown'
    elapsed = max(0, int(now - created))
    for unit, seconds in (('d', 86400), ('h', 3600), ('m', 60)):
        if elapsed >= seconds:
            return f'{elapsed // seconds}{unit} old'
    return f'{elapsed}s old'


def request_spot_quota(api: AwsCli, code: str, desired: int, label: str,
                       histories: dict[quota_requests.RegionalQuota, tuple[quota_requests.OpenQuotaRequest, ...]]) -> bool:
    """Request one regional quota unless its value is sufficient or a request is open."""
    region = api.region
    try:
        quota = spot_quota(api, code)
        if quota >= desired:
            histories[region, code] = ()
            print(f'{region}: {label} quota {quota.normalize():f} vCPUs; no request is needed for {desired} vCPUs')
            return True
        name = quota_display_name(label)
        opened: list[quota_requests.OpenQuotaRequest] = []
        for row in quota_requests.read_quota_request_rows(api, code):
            status = ledger.text(row, 'Status')
            if status not in quota_requests.CLOSED_QUOTA_REQUEST_STATUSES:
                opened.append(quota_requests.OpenQuotaRequest.from_reply(region, code, name, status, row))
        histories[region, code] = tuple(opened)
        if opened:
            for request in opened:
                print(f'{region}: open {label} quota request {request.asked_vcpus} vCPUs; status {request.status}')
            return True
        reply = api.call('request-service-quota-increase', '--service-code', 'ec2',
            '--quota-code', code, '--desired-value', str(desired), service='service-quotas')
        row = ledger.mapping(reply['RequestedQuota'])
        status = ledger.text(row, 'Status')
        if status not in quota_requests.CLOSED_QUOTA_REQUEST_STATUSES:
            histories[region, code] = (
                quota_requests.OpenQuotaRequest.from_reply(region, code, name, status, {'DesiredValue': desired, **row}),)
        print(f'{region}: {label} quota request {desired} vCPUs; status {status}')
        return status not in {'DENIED', 'NOT_APPROVED', 'INVALID_REQUEST'}
    except (admin_secrets.SecretsRefused, DeploymentRefused):
        raise
    except (KeyError, OSError, ValueError, AwsUnavailable, subprocess.SubprocessError) as error:
        match = re.search(r'An error occurred \(([A-Za-z][A-Za-z0-9]*)\) when calling ', str(error))
        reason = match[1] if match else type(error).__name__
        print(f'{region}: {label} quota request failed: {reason}')
        return False


@dataclass(frozen=True)
class RegionalNetwork:
    region: str
    vpc: str
    subnets: list[dict[str, object]]
    image: str


@dataclass(frozen=True)
class PreparedDeployment:
    at: int
    fingerprint: str
    parameters: dict[str, str]


def deployment_parameters(path: Path, settings: DeploymentSettings,
                          notification: BudgetNotificationAddress, deployment_id: str) -> dict[str, str]:
    spending = read_settings(path)
    return {
        'VpcId': settings.vpc_id, 'NotificationEmail': notification.value, 'RootDeviceName': settings.root_device_name,
        'MonthlyLimitUsd': str(spending.monthly_limit_usd),
        'NoticeLowPercent': str(settings.notice_low), 'NoticeHighPercent': str(settings.notice_high),
        'StopPercent': str(settings.stop_percent), 'CostTagKey': spending.cost_explorer_tag_key,
        'CostTagValue': spending.cost_explorer_tag_value, 'ScalerUserName': settings.scaler_user_name,
        'DeploymentId': deployment_id,
    }


def fingerprint(settings: DeploymentSettings, parameters: dict[str, str], template: bytes) -> str:
    content = json.dumps({'region': settings.region, 'profile': settings.profile,
                          'stack': settings.stack_name, 'owner': settings.ami_owner_id,
                          'release': settings.nixos_release, 'parameters': parameters}, sort_keys=True)
    return sha256(template + content.encode()).hexdigest()


@final
class Deployment:
    def __init__(self, settings_path: Path, directory: Path, output: Path, *,
                 execute: AwsExecutor = execute_command, clock: Callable[[], float] = time.time,
                 pause: Callable[[float], None] = time.sleep,
                 notify: Callable[[ledger.LimitEvent], bool] = ledger.send_limit_event,
                 mode: plan_run.ApprovedSetup | plan_run.PlanRun = plan_run.APPROVED_SETUP,
                 image_removal: frozenset[str] | None = None) -> None:
        self.settings_path = settings_path
        self.directory = directory
        self.output = output
        self.execute = execute
        self.clock = clock
        self.pause = pause
        self.notify = notify
        self.mode = mode
        self.image_removal = teardown.ImageRemovalList(image_removal)
        self.gate_failure = ''
        self.initial_gate_source = ''
        self.admin: admin_secrets.AdminSecretSession = admin_secrets.AdminSecretSession(settings_path)

    def _deployment_id(self) -> str:
        settings = read_deployment_settings(self.settings_path)
        saved = deployment_record(self.directory)
        if saved.get('stack') and saved['stack'] != settings.stack_name:
            if not saved.get('replacement_deployment_id'):
                saved['replacement_deployment_id'] = uuid4().hex
                write_text_atomic(self.directory / 'deployment.json', json.dumps(saved, sort_keys=True) + '\n')
            return ledger.text(saved, 'replacement_deployment_id')
        if not saved.get('deployment_id'):
            saved.update(deployment_id=uuid4().hex)
            _ = saved.setdefault('stack', settings.stack_name)
            _ = saved.setdefault('region', settings.region)
            _ = saved.setdefault('outputs', {})
            write_text_atomic(self.directory / 'deployment.json', json.dumps(saved, sort_keys=True) + '\n')
        return ledger.text(saved, 'deployment_id')

    def _parameters(self, settings: DeploymentSettings, notification: BudgetNotificationAddress) -> dict[str, str]:
        deployment_id = self._deployment_id()
        saved = deployment_record(self.directory)
        parameters = deployment_parameters(self.settings_path, settings, notification, deployment_id)
        parameters['BudgetName'] = str(saved.get('budget_name', '')) if saved.get('preserve_budget_name') else ''
        return parameters

    def _reserve_stack(self, settings: DeploymentSettings, parameters: dict[str, str]) -> None:
        api = self._api(settings)
        saved = deployment_record(self.directory)
        account = ledger.text(api.call('get-caller-identity', service='sts'), 'Account')
        if saved.get('account_id', account) != account or saved.get('region') != settings.region:
            raise DeploymentRefused('the deployment account or region differs')
        stacks: tuple[dict[str, object], ...]
        try:
            stacks = ledger.rows(api.call('describe-stacks', '--stack-name', settings.stack_name, service='cloudformation'), 'Stacks')
        except AwsUnavailable as error:
            if 'ValidationError' not in str(error) or 'does not exist' not in str(error):
                raise
            stacks = ()
        if stacks and stacks[0].get('StackStatus') != 'REVIEW_IN_PROGRESS':
            if saved.get('stack_id') != stacks[0].get('StackId'):
                raise DeploymentRefused('the stack lacks the saved immutable identity')
            return
        if stacks and saved.get('stack_id') and saved.get('stack_id') == stacks[0].get('StackId'):
            return
        if saved.get('stack') != settings.stack_name:
            for key in ('scaler_user', 'stack_id', 'budget_name', 'replacement_deployment_id', 'preserve_budget_name'):
                _ = saved.pop(key, None)
        saved.update(account_id=account, region=settings.region, stack=settings.stack_name,
                     deployment_id=parameters['DeploymentId'])
        write_text_atomic(self.directory / 'deployment.json', json.dumps(saved, sort_keys=True) + '\n')
        change_name = 'identity-' + parameters['DeploymentId']
        try:
            reply = api.call('describe-change-set', '--stack-name', settings.stack_name,
                             '--change-set-name', change_name, service='cloudformation')
        except AwsUnavailable as error:
            if 'does not exist' not in str(error) and 'ChangeSetNotFound' not in str(error):
                raise
            reply = {}
        if reply:
            values = {ledger.text(row, 'ParameterKey'): row.get('ParameterValue') for row in ledger.rows(reply, 'Parameters')}
            stack_id = ledger.text(reply, 'StackId')
            if (values.get('DeploymentId') != parameters['DeploymentId'] or not stack_id.startswith(
                    f'arn:aws:cloudformation:{settings.region}:{account}:stack/{settings.stack_name}/')):
                raise DeploymentRefused('the reserved change set differs from the saved deployment identity')
        reserved = bool(reply)
        started = self.clock()
        try:
            if not reply:
                # A CREATE change set reserves the StackId before any resource can exist.
                reply = api.call('create-change-set', '--stack-name', settings.stack_name,
                                 '--change-set-name', change_name, '--change-set-type', 'CREATE',
                                 '--template-body', 'file://' + str(self.output / 'template.json'),
                                 '--capabilities', 'CAPABILITY_NAMED_IAM', '--parameters', json.dumps([
                                     {'ParameterKey': key, 'ParameterValue': value} for key, value in
                                     parameters.items()]), service='cloudformation')
                reserved = True
            saved['stack_id'] = ledger.text(reply, 'StackId')
            write_text_atomic(self.directory / 'deployment.json', json.dumps(saved, sort_keys=True) + '\n')
            _ = api.call('wait', 'change-set-create-complete', '--stack-name', ledger.text(saved, 'stack_id'),
                         '--change-set-name', change_name, service='cloudformation',
                         timeout_s=conf.read(self.settings_path).whole('stack_wait_timeout_s'))
        except (AwsUnavailable, subprocess.SubprocessError) as error:
            stack_id = str(saved.get('stack_id') or settings.stack_name)
            try:
                reply = api.call('describe-change-set', '--stack-name', stack_id,
                                 '--change-set-name', change_name, service='cloudformation')
            except (AwsUnavailable, subprocess.SubprocessError):
                pass
            failure = self._stack_failure(api, stack_id, started, error, reply, parameters['NotificationEmail'])
            leftover = self._discard_change_set(api, stack_id, change_name) if reserved else ''
            raise AwsUnavailable(str(failure) + leftover) from None

    def _save_scaler_identity(self, settings: DeploymentSettings) -> None:
        saved = deployment_record(self.directory)
        api = self._api(settings)
        resource = ledger.mapping(api.call('describe-stack-resource', '--stack-name', ledger.text(saved, 'stack_id'),
                                           '--logical-resource-id', 'ScalerUser', service='cloudformation').get('StackResourceDetail'))
        name = ledger.text(resource, 'PhysicalResourceId')
        user = ledger.mapping(api.call('get-user', '--user-name', name, service='iam').get('User'))
        identity = {'name': name, 'arn': ledger.text(user, 'Arn'), 'user_id': ledger.text(user, 'UserId')}
        if saved.get('scaler_user', identity) != identity:
            raise DeploymentRefused('the scaler IAM identity differs from the deployment record')
        saved['scaler_user'] = identity
        write_text_atomic(self.directory / 'deployment.json', json.dumps(saved, sort_keys=True) + '\n')

    def _guard(self) -> ledger.SpendingAllowed:
        decision = ledger.spending_guard(self.settings_path, self.directory, 'deployment',
                                         clock=self.clock, notify=self.notify)
        if not isinstance(decision, ledger.SpendingAllowed):
            raise DeploymentRefused(decision.reason)
        if not ledger.CostLedger(self.directory).decision_is_current(decision):
            raise DeploymentRefused('the deployment guard has no durable confirmation')
        return decision

    def _api(self, settings: DeploymentSettings, *, single_attempt: bool = False) -> AwsCli:
        if isinstance(self.mode, plan_run.PlanRun):
            return self.mode.api(settings.region, settings.timeout_s)
        if single_attempt:
            return AwsCli(settings.profile, settings.region, settings.timeout_s,
                          self.admin.executor(self.execute, single_attempt=True))

        def execute(arguments: Sequence[str], *, capture_output: bool, text: bool,
                    timeout: float, check: bool, env: dict[str, str] | None = None) -> subprocess.CompletedProcess[str]:
            offset = arguments.index('--region') + 2
            if tuple(arguments[offset:offset + 2]) in (('ec2', 'run-instances'), ('ec2', 'create-volume')):
                # Give each saved intent one EC2 attempt per call.
                env = dict(env or {}, AWS_MAX_ATTEMPTS='1')
            return self.execute(arguments, capture_output=capture_output, text=text, timeout=timeout, check=check, env=env)

        return AwsCli(settings.profile, settings.region, settings.timeout_s, self.admin.executor(execute))

    def _print_spot_quota(self, api: AwsCli, largest: int) -> None:
        """Show the regional gate quota without stopping deployment on a failed read."""
        try:
            quota = spot_quota(api)
        except (admin_secrets.SecretsRefused, DeploymentRefused):
            raise
        except (KeyError, OSError, ValueError, AwsUnavailable, subprocess.SubprocessError) as error:
            print(f'{api.region}: Spot vCPU quota unknown: {self.admin.redact(str(error))}')
            return
        print(f'{api.region}: Spot quota {quota.normalize():f} vCPUs')
        if largest == 0:
            print(f'{api.region}: gate vCPU count is unknown')
        elif quota < largest:
            print(f'{api.region}: cannot run one gate ({largest} vCPUs); ask AWS for a Spot vCPU quota increase in this region.')


    def _load(self, notification: BudgetNotificationAddress
              ) -> tuple[DeploymentSettings, dict[str, str]]:
        settings = read_deployment_settings(self.settings_path)
        parameters = self._parameters(settings, notification)
        self._before_request(settings, parameters)
        return settings, parameters

    def _before_request(self, settings: DeploymentSettings, parameters: dict[str, str]) -> None:
        _ = self._guard()
        self._confirm_preparation(settings, parameters)

    @contextmanager
    def _require_account_stack(self, command: str, *, writes_ledger: bool = True) -> Generator[None]:
        with account_stack_lock(self.directory) as access:
            if access is LockResult.BUSY:
                raise DeploymentRefused(f'{command}: Gate launches hold the AWS account lock. Try again in a minute.')
            with ledger_writer(self.directory) if writes_ledger else nullcontext():
                yield

    def use_public_clone(self) -> bool:
        """Select the public clone for new gates."""
        from scripts.aws_target import cloud_gate

        with self._require_account_stack('use-public-clone'):
            path = self.directory / 'gate-deployment.json'
            try:
                manifest = remote.read_record(path)
            except FileNotFoundError:
                print('use-public-clone: no gate deployment', file=sys.stderr)
                return False
            if 'source_tool_paths' not in manifest:
                print('Gates already use the public clone.')
                return True
            del manifest['source_tool_paths']
            cloud_gate.save(path, manifest)
            print('Gates now use the public clone. The next gate takes the public clone.')
            return True

    def cpu_gate_image(self, result: Path, *, approve_resources: bool = False) -> bool:
        """Register the built CPU gate image in Ohio."""
        from scripts.aws_target import aws_trial, cloud_gate

        settings = read_deployment_settings(self.settings_path)
        if settings.region != CPU_GATE_IMAGE_REGION:
            raise DeploymentRefused('Register the CPU gate image in us-east-2')
        packages = list(cloud_gate.settings().words('packages'))
        current_tools: dict[str, object] = {'revision': aws_trial.host_nixpkgs_revision(), 'packages': packages}
        if approve_resources:
            self._require_resource_approval(approve_resources)
        lock = self._require_account_stack('gate-image') if approve_resources else nullcontext()
        with lock:
            if approve_resources:
                self._check_credentials()
            try:
                registered = self._register_cpu_gate_image(settings, result, current_tools, approve_resources)
            except Exception:
                try:
                    self._print_registered_cpu_images(settings, current_tools)
                except Exception:
                    # Keep the registration error if the proof also fails.
                    pass
                raise
            else:
                self._print_registered_cpu_images(settings, current_tools)
                return registered

    def _register_cpu_gate_image(self, settings: DeploymentSettings, result: Path, current_tools: dict[str, object],
                                 approve_resources: bool) -> bool:
        built = hana_image.read_built(result / 'disk')
        tools = remote.read_record(result / 'tools.json')
        if tools != current_tools:
            raise DeploymentRefused('Build the CPU gate image with the current revision and gate packages')
        name = CPU_GATE_IMAGE_PREFIX + built.name.removeprefix('nixos-hana-')
        print(f'Build: {name}; {built.logical_bytes / 2**30:.3f} GiB disk; boot {built.boot_mode}')
        if not approve_resources:
            return False
        description = cpu_gate_image_description(tools)
        timeout = conf.read(self.settings_path).whole('stack_wait_timeout_s')
        api = self._api(settings)
        account = ledger.text(api.call('get-caller-identity', service='sts'), 'Account')
        images = ledger.rows(api.call('describe-images', '--owners', 'self',
            '--filters', 'Name=name,Values=' + name), 'Images')
        if images and (len(images) != 1 or images[0].get('Description') != description):
            raise DeploymentRefused('EC2 did not return one matching CPU gate image')
        if images and images[0].get('State') in ('failed', 'error', 'invalid', 'deregistered'):
            if not self.image_removal.allows(name, api.region):
                raise DeploymentRefused(f'The failed CPU gate image needs {teardown.IMAGE_REMOVAL_OPTION} before retry.')
            teardown.deregister_saved_image(api, ledger.text(images[0], 'ImageId'))
            images = ()
        if images:
            snapshot = cpu_gate_snapshot(images[0], settings.root_device_name)
        else:
            _ = self._guard()
            snapshot = self._cpu_gate_upload(api, built, name, ledger.text(tools, 'revision'), timeout)
        monthly = Decimal(cpu_gate_snapshot_bytes(api, snapshot)) / 2**30 * snapshot_monthly_rate(api, settings.region)
        if images:
            image = ledger.text(images[0], 'ImageId')
        else:
            image = ledger.text(api.call('register-image', '--name', name, '--description', description,
                '--architecture', 'x86_64', '--virtualization-type', 'hvm', '--ena-support',
                '--boot-mode', built.boot_mode, '--imds-support', 'v2.0',
                '--root-device-name', settings.root_device_name, '--block-device-mappings',
                f'DeviceName={settings.root_device_name},Ebs={{SnapshotId={snapshot},VolumeType=gp3,DeleteOnTermination=true}}'),
                'ImageId')
        self._record_cpu_gate_image(settings.region, image, image, name, (snapshot,))
        self._record_cpu_snapshot_cost(settings.region, name, monthly)
        _ = api.call('wait', 'image-available', '--image-ids', image, timeout_s=timeout)
        _ = self._cpu_gate_source(api, settings, account, image, name, tools)
        write_text_atomic(self.directory / CPU_GATE_IMAGE_STATE,
                          json.dumps({'image': image, 'name': name, 'tools': tools}) + '\n')
        return True

    def _print_registered_cpu_images(self, settings: DeploymentSettings, current_tools: dict[str, object]) -> None:
        path = self.directory / 'gate-deployment.json'
        deployment = remote.read_record(path) if path.exists() else {}
        rows = ledger.rows(deployment, 'regions') if 'regions' in deployment else ()
        copies = {
            ledger.text(row, 'region'): (ledger.text(row, 'cpu_image'),
                                        deployment.get('cpu_gate_packages') == current_tools['packages'])
            for row in rows if row.get('cpu_image')
        }
        registration = self.directory / CPU_GATE_IMAGE_STATE
        if registration.exists():
            registered = remote.read_record(registration)
            copies[settings.region] = (ledger.text(registered, 'image'), registered.get('tools') == current_tools)
        regions = gate_regions(settings.region)
        statuses: dict[str, str | None] = {}
        first_error: AwsUnavailable | OSError | ValueError | subprocess.SubprocessError | None = None
        if copies:
            api = self._api(settings)
            for region in regions:
                if region in copies:
                    image, packages_match = copies[region]
                    try:
                        available = cpu_gate_image_available(api.in_region(region), image)
                    except (AwsUnavailable, OSError, ValueError, subprocess.SubprocessError) as error:
                        statuses[region] = None
                        if first_error is None:
                            first_error = error
                        continue
                    if not packages_match:
                        statuses[region] = CPU_GATE_PACKAGES_DIFFER
                    elif available:
                        statuses[region] = ''
        print_cpu_gate_images(regions, statuses)
        if first_error is not None:
            raise first_error

    def _cpu_gate_upload(self, api: AwsCli, built: hana_image.BuiltImage, name: str, revision: str, timeout: int) -> str:
        path = self.directory / 'regional-images.json'
        records = remote.read_record(path) if path.exists() else {}
        identity = f'{api.region}:upload:{name}'
        row = ledger.mapping(records.get(identity, {'region': api.region, 'cpu_gate': True, 'upload': name}))
        records[identity] = row
        write_text_atomic(path, json.dumps(records, sort_keys=True) + '\n')
        snapshots: list[dict[str, object]] = []
        for candidate in teardown.cpu_upload_snapshots(api, name):
            snapshot = ledger.text(candidate, 'SnapshotId')
            if candidate.get('State') == 'completed' or (candidate.get('State') == 'pending' and row.get('submitted') == snapshot):
                snapshots.append(candidate)
            elif candidate.get('State') in ('pending', 'error'):
                if not self.image_removal.allows(name, api.region):
                    raise DeploymentRefused(f'The interrupted CPU gate upload needs {teardown.IMAGE_REMOVAL_OPTION} before retry.')
                teardown.delete_saved_snapshot(api, snapshot)
            else:
                raise DeploymentRefused('EC2 returned an unexpected CPU gate snapshot state')
        if snapshots:
            if len(snapshots) != 1:
                raise DeploymentRefused('EC2 returned more than one submitted CPU gate snapshot')
            snapshot = ledger.text(snapshots[0], 'SnapshotId')
        else:
            pin = 'github:NixOS/nixpkgs/' + revision
            nix = ('nix', '--extra-experimental-features', 'nix-command flakes')
            unit = build_folders.unit_folder('claude', '.aws')
            with build_folders.tool_folder('cpu-gate-image', parent=unit) as folder:
                raw = folder / 'image.raw'
                _ = self.execute([*nix, 'shell', pin + '#qemu_kvm', '--command', 'qemu-img', 'convert',
                    '-f', built.source_format, '-O', 'raw', str(built.file), str(raw)],
                    capture_output=True, text=True, timeout=timeout, check=True)
                tool = self.execute([*nix, 'build', '--no-link', '--print-out-paths', pin + '#coldsnap'],
                    capture_output=True, text=True, timeout=timeout, check=True).stdout.strip()
                upload = self.admin.executor(self.execute)([tool + '/bin/coldsnap', '--region', api.region,
                    'upload', '--no-progress', '--omit-zero-blocks', '--description', name, str(raw)],
                    capture_output=True, text=True, timeout=timeout, check=False)
                if upload.returncode or not re.fullmatch(r'snap-[0-9a-f]+', upload.stdout.strip()):
                    raise DeploymentRefused('The CPU gate snapshot upload failed: ' + upload.stderr.strip())
                snapshot = upload.stdout.strip()
                row['submitted'] = snapshot
                write_text_atomic(path, json.dumps(records, sort_keys=True) + '\n')
        _ = api.call('wait', 'snapshot-completed', '--snapshot-ids', snapshot, timeout_s=timeout)
        return snapshot

    @staticmethod
    def _cpu_gate_source(api: AwsCli, settings: DeploymentSettings, account: str, image: str,
                         name: str, tools: dict[str, object]) -> dict[str, object]:
        if api.region != settings.region:
            raise DeploymentRefused('Read the CPU gate source image in its registration region')
        rows = ledger.rows(api.call('describe-images', '--image-ids', image, '--owners', 'self'), 'Images')
        if (len(rows) != 1 or rows[0].get('ImageId') != image or rows[0].get('OwnerId') != account
                or rows[0].get('State') != 'available' or rows[0].get('Name') != name
                or rows[0].get('Description') != cpu_gate_image_description(tools)):
            raise DeploymentRefused('EC2 did not confirm the registered CPU gate image')
        return rows[0]

    def _record_cpu_gate_image(self, region: str, source: str, image: str, release: str,
                               snapshots: tuple[str, ...]) -> None:
        path = self.directory / 'regional-images.json'
        saved = remote.read_record(path) if path.exists() else {}
        identity = region + ':' + source
        row: dict[str, object] = {'region': region, 'image': image, 'cpu_gate': True, 'release': release}
        if identity in saved:
            previous = ledger.mapping(saved[identity])
            if previous.get('image') and previous['image'] != image:
                saved[f"{identity}:{ledger.text(previous, 'image')}"] = previous
        for key, value in list(saved.items()):
            alias = ledger.mapping(value)
            if alias.get('region') == region and alias.get('image') == image:
                del saved[key]
                snapshots = tuple(dict.fromkeys((*snapshots, *cast(list[str], alias.get('snapshots', [])))))
        if snapshots:
            row['snapshots'] = list(snapshots)
        if region == CPU_GATE_IMAGE_REGION:
            _ = saved.pop(f'{region}:upload:{release}', None)
        saved[identity] = row
        write_text_atomic(path, json.dumps(saved, sort_keys=True) + '\n')

    def _record_cpu_snapshot_cost(self, region: str, release: str, monthly: Decimal) -> None:
        teardown.record_cpu_snapshot_costs(self.directory, self.clock, {
            teardown.cpu_snapshot_cost_name(region, release): monthly,
        }, pause=self.pause)

    def _write_preparation(self, settings: DeploymentSettings, parameters: dict[str, str], template: bytes,
                           decision: ledger.SpendingAllowed, resources: tuple[ledger.PricedResource, ...] = ()) -> PreparedDeployment:
        prepared = PreparedDeployment(int(self.clock()), fingerprint(settings, parameters, template), parameters)
        self.output.mkdir(parents=True, exist_ok=True)
        write_text_atomic(self.output / 'template.json', template.decode())
        write_text_atomic(self.output / 'parameters.json', json.dumps([
            {'ParameterKey': key, 'ParameterValue': value} for key, value in parameters.items()
        ], sort_keys=True) + '\n')
        write_text_atomic(self.output / 'preflight.json', json.dumps({
            'at': prepared.at, 'fingerprint': prepared.fingerprint,
            'decision': ledger.decision_record(decision),
            'inventory': [{'name': resource.name, 'usd_per_month': str(resource.usd_per_month)} for resource in resources],
        }, sort_keys=True) + '\n')
        return prepared

    def prepare(self) -> PreparedDeployment:
        admin_secrets.refuse_plain_admin(self.settings_path)
        settings = read_deployment_settings(self.settings_path)
        now = int(self.clock())
        notification = read_budget_notification_address(self.settings_path)
        parameters = self._parameters(settings, notification)
        book = ledger.CostLedger(self.directory)
        state = book.read_account_evidence() if book.path.exists() else ledger.LedgerEvidence()
        resources = state.inventories[-1].resources if state.inventories else ()
        if not state.inventories:
            book.record_inventory(ledger.ResourceInventory(now, resources, 'Budget foundation', builder_removed=True))
        decision = self._guard()
        template = TEMPLATE.read_bytes()
        return self._write_preparation(settings, parameters, template, decision, resources)

    def _stack(self, settings: DeploymentSettings, *, require_outputs: bool = False) -> dict[str, str]:
        try:
            row = self._api(settings).call('describe-stacks', '--stack-name', settings.stack_name, service='cloudformation')
        except AwsUnavailable as error:
            if 'does not exist' in str(error) and 'ValidationError' in str(error):
                return {}
            raise
        stacks = ledger.rows(row, 'Stacks')
        if len(stacks) != 1:
            raise DeploymentRefused('expected one stack')
        stack = stacks[0]
        saved = deployment_record(self.directory)
        if (saved.get('stack_id') and saved.get('stack') == settings.stack_name
                and stack.get('StackId') != saved['stack_id']):
            raise DeploymentRefused('the live StackId differs from the deployment record')
        return self._stack_outputs(stack, require_outputs=require_outputs)

    @staticmethod
    def _stack_outputs(stack: dict[str, object], *, require_outputs: bool) -> dict[str, str]:
        status = ledger.text(stack, 'StackStatus')
        if status == 'REVIEW_IN_PROGRESS' and not require_outputs:
            return {}
        if status not in ('CREATE_COMPLETE', 'UPDATE_COMPLETE', 'UPDATE_ROLLBACK_COMPLETE'):
            raise DeploymentRefused(f'reconcile the stack before deployment: {status}')
        outputs: dict[str, str] = {}
        for item in ledger.rows(stack, 'Outputs'):
            value = item.get('OutputValue')
            if not isinstance(value, str):
                raise DeploymentRefused('stack output values must contain text')
            outputs[ledger.text(item, 'OutputKey')] = value
        if require_outputs and not outputs:
            raise DeploymentRefused('The existing stack has no outputs. Reconcile it before setup.')
        return outputs

    def _validate_inputs(self, settings: DeploymentSettings) -> None:
        reply = self._api(settings).call('describe-images', '--image-ids', settings.ami_id,
                           '--owners', settings.ami_owner_id)
        images = ledger.rows(reply, 'Images')
        if len(images) != 1:
            raise DeploymentRefused('the selected official NixOS image is unavailable')
        image = images[0]
        if (image.get('ImageId') != settings.ami_id or image.get('OwnerId') != settings.ami_owner_id
                or image.get('Architecture') != 'x86_64' or image.get('State') != 'available'
                or 'nixos' not in str(image.get('Name', '')).lower()
                or settings.nixos_release not in str(image.get('Name', ''))
                or image.get('RootDeviceName') != settings.root_device_name):
            raise DeploymentRefused('the image identity, release, architecture or root device does not match')
        subnet = self._api(settings).call('describe-subnets', '--subnet-ids', settings.subnet_id)
        rows = ledger.rows(subnet, 'Subnets')
        if len(rows) != 1 or rows[0].get('VpcId') != settings.vpc_id or rows[0].get('AvailabilityZone') != settings.availability_zone:
            raise DeploymentRefused('the subnet does not match the VPC and availability zone')

    @staticmethod
    def _discard_change_set(api: AwsCli, stack_id: str, name: str) -> str:
        try:
            _ = api.call('delete-change-set', '--stack-name', stack_id, '--change-set-name', name, service='cloudformation')
        except (ValueError, OSError, AwsUnavailable, subprocess.SubprocessError):
            return '\nunexecuted change set remains: ' + name
        return ''

    def _stack_failure(self, api: AwsCli, stack_id: str, started: float,
                       error: Exception, change: dict[str, object], notification: str) -> AwsUnavailable:
        lines = [str(error)]
        if change.get('StatusReason'):
            lines.append(str(change['StatusReason']))
        lines.extend(failed_stack_events(api, stack_id, started))
        try:
            stacks = ledger.rows(api.call('describe-stacks', '--stack-name', stack_id, service='cloudformation'), 'Stacks')
            for stack in stacks:
                status = ledger.text(stack, 'StackStatus')
                lines.append('stack status: ' + status)
                if status == 'UPDATE_ROLLBACK_COMPLETE':
                    lines.append('the stack rolled back; its resources did not change')
        except (ValueError, AwsUnavailable, subprocess.SubprocessError):
            lines.append('stack status is unavailable')
        return AwsUnavailable('\n'.join(lines).replace(notification, '<notification address>'))

    def _update_stack(self, settings: DeploymentSettings, parameters: dict[str, str]) -> None:
        from scripts.aws_target import cloud_gate

        api = self._api(settings)
        stack_id = ledger.text(deployment_record(self.directory), 'stack_id')
        _ = self._stack(settings)
        notification = parameters.get('NotificationEmail') or '<notification address>'
        values: list[dict[str, object]] = [
            {'ParameterKey': key, 'ParameterValue': value} for key, value in parameters.items()
        ]
        if (self.directory / 'gate-deployment.json').exists():
            template = ledger.mapping(cast(object, json.loads(TEMPLATE.read_text())))
            values.extend({'ParameterKey': key, 'UsePreviousValue': True}
                          for key in ledger.mapping(template['Parameters'])
                          if (key.startswith('Gate') or key == 'EnableGates') and key != 'GateImageReadRegions')
            # Older stacks have no previous value for this parameter.
            values.append({'ParameterKey': 'GateImageReadRegions',
                           'ParameterValue': _gate_image_read_regions(_gate_spot_candidate_regions(cloud_gate.settings()))})
        name = 'update-' + uuid4().hex
        started = self.clock()
        change: dict[str, object] = {}
        created = False
        executed = False
        try:
            _ = api.call('create-change-set', '--stack-name', stack_id, '--change-set-name', name,
                         '--change-set-type', 'UPDATE', '--template-body', 'file://' + str(self.output / 'template.json'),
                         '--capabilities', 'CAPABILITY_NAMED_IAM', '--parameters', json.dumps(values), service='cloudformation')
            created = True
            wait_error: Exception | None = None
            try:
                _ = api.call('wait', 'change-set-create-complete', '--stack-name', stack_id,
                             '--change-set-name', name, service='cloudformation',
                             timeout_s=conf.read(self.settings_path).whole('stack_wait_timeout_s'))
            except (AwsUnavailable, subprocess.SubprocessError) as error:
                wait_error = error
            change = api.call('describe-change-set', '--stack-name', stack_id, '--change-set-name', name,
                              service='cloudformation')
            reason = str(change.get('StatusReason', ''))
            if change.get('Status') == 'FAILED' and any(text in reason.lower() for text in (
                    "didn't contain changes", 'no updates are to be performed', 'no changes')):
                _ = api.call('delete-change-set', '--stack-name', stack_id, '--change-set-name', name, service='cloudformation')
                return
            if wait_error is not None:
                raise wait_error
            if change.get('Status') != 'CREATE_COMPLETE':
                raise AwsUnavailable('the update change set is not complete')
            protected = {
                'AWS::EC2::Instance', 'AWS::EC2::Volume', 'AWS::EC2::VolumeAttachment',
                'AWS::EC2::NetworkInterface', 'AWS::EC2::NetworkInterfaceAttachment',
                'AWS::EC2::EIP', 'AWS::EC2::EIPAssociation', 'AWS::Budgets::Budget',
            }
            replacements: list[str] = []
            for item in ledger.rows(change, 'Changes'):
                resource = ledger.mapping(item.get('ResourceChange'))
                if resource.get('ResourceType') in protected and (resource.get('Action') == 'Remove'
                        or resource.get('Replacement') in ('True', 'Conditional')):
                    replacements.append(f"{ledger.text(resource, 'LogicalResourceId')} ({ledger.text(resource, 'ResourceType')})")
            if replacements:
                raise DeploymentRefused('up refuses replacement: ' + ', '.join(replacements)
                                        + '; run deploy.py down --approve-destroy, then deploy.py up --approve-resources')
            self._before_request(settings, parameters)
            _ = api.call('execute-change-set', '--stack-name', stack_id, '--change-set-name', name, service='cloudformation')
            executed = True
            _ = api.call('wait', 'stack-update-complete', '--stack-name', stack_id, service='cloudformation',
                         timeout_s=conf.read(self.settings_path).whole('stack_wait_timeout_s'))
        except (ValueError, AwsUnavailable, subprocess.SubprocessError) as error:
            if not change:
                try:
                    change = api.call('describe-change-set', '--stack-name', stack_id,
                                      '--change-set-name', name, service='cloudformation')
                    created = True
                except (AwsUnavailable, subprocess.SubprocessError):
                    pass
            leftover = self._discard_change_set(api, stack_id, name) if created and not executed else ''
            if isinstance(error, ValueError):
                raise DeploymentRefused((str(error) + leftover).replace(notification, '<notification address>')) from None
            failure = self._stack_failure(api, stack_id, started, error, change, notification)
            raise AwsUnavailable(str(failure) + leftover) from None


    def _deploy(self, settings: DeploymentSettings, parameters: dict[str, str], ) -> None:
        self._before_request(settings, parameters)
        self._reserve_stack(settings, parameters)
        live = self._stack(settings)
        try:
            self._confirm_preparation(settings, parameters, renew=True)
            self._before_request(settings, parameters)
        except (ValueError, AwsUnavailable, subprocess.SubprocessError) as error:
            if not live:
                stack_id = ledger.text(deployment_record(self.directory), 'stack_id')
                leftover = self._discard_change_set(self._api(settings), stack_id, 'identity-' + parameters['DeploymentId'])
                if leftover:
                    reason = (str(error) + leftover).replace(parameters['NotificationEmail'], '<notification address>')
                    if isinstance(error, ValueError):
                        raise DeploymentRefused(reason) from None
                    raise AwsUnavailable(reason) from None
            raise
        if live:
            self._update_stack(settings, parameters)
        else:
            api = self._api(settings)
            started = self.clock()
            try:
                _ = api.call('deploy',
                    '--stack-name', ledger.text(deployment_record(self.directory), 'stack_id'),
                    '--template-file', str(self.output / 'template.json'),
                    '--capabilities', 'CAPABILITY_NAMED_IAM', '--no-fail-on-empty-changeset',
                    '--parameter-overrides', *[f'{key}={value}' for key, value in parameters.items()],
                    service='cloudformation')
            except (AwsUnavailable, subprocess.SubprocessError) as error:
                raise self._stack_failure(api, ledger.text(deployment_record(self.directory), 'stack_id'),
                                          started, error, {}, parameters['NotificationEmail']) from None
        self._save_scaler_identity(settings)
        outputs = self._stack(settings)
        saved = deployment_record(self.directory)
        saved['outputs'] = {**ledger.mapping(saved.get('outputs', {})), **outputs}
        if outputs.get('BudgetName'):
            saved['budget_name'] = outputs['BudgetName']
        write_text_atomic(self.directory / 'deployment.json', json.dumps(saved, sort_keys=True) + '\n')

    def _confirm_preparation(self, settings: DeploymentSettings, parameters: dict[str, str], *, renew: bool = False) -> None:
        current = read_deployment_settings(self.settings_path)
        notification = BudgetNotificationAddress(parameters['NotificationEmail'])
        current_parameters = self._parameters(current, notification)
        self.confirm_preparation_evidence(settings, parameters, TEMPLATE.read_bytes(), renew=renew,
            current_fingerprint=fingerprint(current, current_parameters, TEMPLATE.read_bytes()))

    def confirm_preparation_evidence(self, settings: DeploymentSettings, parameters: dict[str, str], template: bytes,
                                    *, renew: bool = False, current_fingerprint: str = '', allow_expired: bool = False) -> None:
        """Verify saved preparation before either workload can create resources."""
        preflight = remote.read_record(self.output / 'preflight.json')
        at = ledger.instant(preflight, 'at')
        expected = current_fingerprint or fingerprint(settings, parameters, template)
        age = int(self.clock()) - at
        if ((not renew and (age < 0 or (not allow_expired and age > settings.preflight_max_age_s)))
                or preflight.get('fingerprint') != expected
                or fingerprint(settings, parameters, template) != expected
                or (self.output / 'template.json').read_bytes() != template):
            raise DeploymentRefused('deployment preparation expired or its inputs changed; run prepare again')
        if renew:
            preflight['at'] = int(self.clock())
            write_text_atomic(self.output / 'preflight.json', json.dumps(preflight, sort_keys=True) + '\n')

    def _require_resource_approval(self, approve_resources: bool) -> None:
        if isinstance(self.mode, plan_run.PlanRun):
            raise plan_run.unsupported('this command requires approved setup')
        if not approve_resources:
            raise DeploymentRefused('the user must pass --approve-resources at their terminal')

    def _check_credentials(self) -> None:
        admin_secrets.refuse_plain_admin(self.settings_path)
        try:
            mode = admin_secrets.credentials_file().stat().st_mode
            if not stat.S_ISREG(mode) or stat.S_IMODE(mode) != 0o600:
                raise OSError
        except OSError:
            raise DeploymentRefused('credential_file must name a private mode 0600 file') from None


    def apply(self, *, approve_resources: bool = False) -> dict[str, str]:
        self._require_resource_approval(approve_resources)
        with self._require_account_stack('apply'):
            self._check_credentials()
            settings, parameters = self._load(read_budget_notification_address(self.settings_path))
            stack = self._stack(settings)
            previous_path = self.directory / 'deployment.json'
            if previous_path.exists() and ledger.mapping(remote.read_record(previous_path).get('outputs', {})):
                previous = remote.read_record(previous_path)
                if previous.get('region') != settings.region:
                    raise DeploymentRefused('preserve the region of the saved deployment')
                if previous.get('stack') != settings.stack_name:
                    if self._stack(replace(settings, stack_name=ledger.text(previous, 'stack'))):
                        raise DeploymentRefused('delete the old stack before replacement')
                elif not stack:
                    raise DeploymentRefused('use a new stack_name to preserve the retained Budget')
            self._validate_inputs(settings)
            if not stack:
                self._deploy(settings, parameters)
                stack = self._stack(settings)
                if not stack.get('BudgetName'):
                    raise DeploymentRefused('the Budget foundation has no confirmed evidence')
                self._confirm_preparation(settings, parameters, renew=True)
            self._deploy(settings, parameters)
            outputs = self._stack(settings)
            saved = deployment_record(self.directory)
            saved['fingerprint'] = fingerprint(settings, parameters, TEMPLATE.read_bytes())
            write_text_atomic(self.directory / 'deployment.json', json.dumps(saved, sort_keys=True) + '\n')
            self.scaler_key()
            return outputs


    def _scaler_api(self) -> AwsCli:
        settings = read_deployment_settings(self.settings_path)
        profile = conf.read(self.settings_path).text('credentials_profile')
        return AwsCli(profile, settings.region, settings.timeout_s, self.execute)

    def _scaler_present(self) -> bool:
        try:
            reply = self._scaler_api().call('get-caller-identity', service='sts')
            user = read_deployment_settings(self.settings_path).scaler_user_name
            return ledger.text(reply, 'Arn').endswith('user/' + user)
        except (OSError, ValueError, AwsUnavailable, subprocess.SubprocessError):
            return False


    def scaler_key(self) -> None:
        settings = read_deployment_settings(self.settings_path)
        api = self._api(settings)
        credential_file = admin_secrets.credentials_file()
        previous = credential_file.read_bytes()
        key_id = ''
        checkpoint = self.directory / 'scaler-key.json'
        credentials = ConfigParser(interpolation=None)
        _ = credentials.read_string(previous.decode())
        profile = conf.read(self.settings_path).text('credentials_profile')
        if checkpoint.exists():
            saved_key = ledger.text(remote.read_record(checkpoint), 'access_key_id')
            if credentials.get(profile, 'aws_access_key_id', fallback='') == saved_key and self._scaler_present():
                self._remove_old_scaler_keys(api, settings.scaler_user_name, saved_key)
                checkpoint.unlink()
                return
            _ = api.call('delete-access-key', '--user-name', settings.scaler_user_name,
                         '--access-key-id', saved_key, service='iam')
            checkpoint.unlink()
        try:
            reply = api.call('create-access-key', '--user-name', settings.scaler_user_name, service='iam')
            key = ledger.mapping(reply.get('AccessKey'))
            key_id = ledger.text(key, 'AccessKeyId')
            secret = ledger.text(key, 'SecretAccessKey')
            write_text_atomic(checkpoint, json.dumps({'access_key_id': key_id}) + '\n', new_file_mode=0o600)
            if not credentials.has_section(profile):
                credentials.add_section(profile)
            credentials.set(profile, 'aws_access_key_id', key_id)
            credentials.set(profile, 'aws_secret_access_key', secret)
            content = StringIO()
            credentials.write(content)
            write_bytes_atomic(credential_file, content.getvalue().encode(), mode=0o600)
            attempts = conf.read(self.settings_path).whole('scaler_key_check_attempts')
            for attempt in range(attempts):
                if self._scaler_present():
                    break
                if attempt + 1 < attempts:
                    time.sleep(conf.read(self.settings_path).number('scaler_key_check_delay_s'))
            else:
                raise DeploymentRefused('the new scaler key did not confirm its IAM user')
        except (OSError, ValueError, AwsUnavailable, subprocess.SubprocessError):
            try:
                if key_id:
                    _ = api.call('delete-access-key', '--user-name', settings.scaler_user_name,
                                 '--access-key-id', key_id, service='iam')
            except (OSError, ValueError, AwsUnavailable, subprocess.SubprocessError):
                raise DeploymentRefused('scaler key setup failed; remove the unconfirmed key through IAM') from None
            finally:
                write_bytes_atomic(credential_file, previous, mode=0o600)
            checkpoint.unlink(missing_ok=True)
            raise DeploymentRefused('scaler key setup failed; the new key was removed') from None
        self._remove_old_scaler_keys(api, settings.scaler_user_name, key_id)
        checkpoint.unlink()

    def _remove_old_scaler_keys(self, api: AwsCli, user: str, key_id: str) -> None:
        try:
            reply = api.call('list-access-keys', '--user-name', user, service='iam')
            for old in ledger.rows(reply, 'AccessKeyMetadata'):
                old_id = ledger.text(old, 'AccessKeyId')
                if old_id != key_id:
                    _ = api.call('delete-access-key', '--user-name', user,
                                 '--access-key-id', old_id, service='iam')
        except (OSError, ValueError, AwsUnavailable, subprocess.SubprocessError):
            raise DeploymentRefused('the scaler key works; IAM could not remove every old key') from None


    def remove_hana_snapshots(self, *, approve_destroy: bool = False) -> None:
        self._check_credentials()
        settings = read_deployment_settings(self.settings_path)
        teardown.remove_old_hana_snapshots(self._api(settings), approve_destroy=approve_destroy)

    def remove_images(self, *, approve_destroy: bool = False) -> bool:
        """Boot gates from the official image and delete the saved gate and former builder images."""
        if not approve_destroy:
            print(teardown.IMAGES_DRY_RUN)
            return True
        with self._require_account_stack('remove-images'):
            self._check_credentials()
            settings = read_deployment_settings(self.settings_path)
            api = self._api(settings)
            deployment = gate_deployment(self.directory / 'gate-deployment.json', settings.region)
            home = ledger.rows(deployment, 'regions')[0]
            teardown.remember_deployed_cpu_images(self.directory, deployment, settings.region)
            image_path = self.directory / 'regional-images.json'
            records = remote.read_record(image_path) if image_path.exists() else {}
            home_cpu = str(home.get('cpu_image', ''))
            home_image = ledger.text(home, 'image')
            home_images: set[str] = set()
            for value in records.values():
                row = ledger.mapping(value)
                if row.get('cpu_gate') is True and row.get('region') == settings.region and row.get('image'):
                    if self.image_removal.allows(teardown.saved_image_name(api, row), api.region):
                        home_images.add(ledger.text(row, 'image'))
            switch_home = home_image != settings.ami_id and self.image_removal.allows(
                teardown.saved_image_name(api, {'image': home_image}), api.region)
            stack_id = ledger.text(deployment_record(self.directory), 'stack_id')
            body = api.call('get-template', '--stack-name', stack_id, service='cloudformation')['TemplateBody']
            template_body = ledger.mapping(cast(object, json.loads(body))) if isinstance(body, str) else ledger.mapping(body)
            image_policy = ledger.mapping(ledger.mapping(ledger.mapping(
                ledger.mapping(template_body['Resources'])['GateScalerPolicy'])['Properties'])['PolicyDocument'])
            statements: list[dict[str, object]] = []
            for row in ledger.rows(image_policy, 'Statement'):
                if row.get('Sid') == 'GateImageTransition':
                    image = ledger.text(ledger.mapping(row['Resource']), 'Fn::Sub').rsplit('/', 1)[1]
                    if switch_home and image == home_image or self.image_removal.allows(
                            teardown.saved_image_name(api, {'image': image}), api.region):
                        continue
                statements.append(row)
            template = self.output / 'gate-image-template.json'
            self.output.mkdir(parents=True, exist_ok=True)
            if switch_home:
                # Keep the old image launchable until gate-deployment.json names the official image.
                image_policy['Statement'] = [*statements, {
                    'Sid': 'GateImageTransition', 'Effect': 'Allow', 'Action': ['ec2:RunInstances'],
                    'Resource': {'Fn::Sub': 'arn:${AWS::Partition}:ec2:${AWS::Region}::image/'
                                 + ledger.text(home, 'image')}}]
                write_text_atomic(template, json.dumps(template_body))
                stack = ledger.rows(api.call('describe-stacks', '--stack-name', stack_id,
                                            service='cloudformation'), 'Stacks')[0]
                changes: list[dict[str, object]] = [
                    {'ParameterKey': ledger.text(row, 'ParameterKey'), 'UsePreviousValue': True}
                    for row in ledger.rows(stack, 'Parameters') if row['ParameterKey'] != 'GateImage']
                changes.append({'ParameterKey': 'GateImage', 'ParameterValue': settings.ami_id})
                with step('remove-images', 'switching gates to the official image', self.settings_path,
                          hint='can take several minutes'):
                    self._gate_change(api, stack_id, template, changes)
                home.update(image=settings.ami_id, version=self._stack(settings)['GateLaunchVersion'])
            if home_cpu in home_images or switch_home:
                if home_cpu in home_images:
                    _ = home.pop('cpu_image')
                write_text_atomic(self.directory / 'gate-deployment.json', json.dumps(deployment, sort_keys=True) + '\n')
            if image_policy.get('Statement') != statements or home_images:
                image_policy['Statement'] = statements
                write_text_atomic(template, json.dumps(template_body))
                stack = ledger.rows(api.call('describe-stacks', '--stack-name', stack_id,
                                            service='cloudformation'), 'Stacks')[0]
                changes = []
                for row in ledger.rows(stack, 'Parameters'):
                    key = ledger.text(row, 'ParameterKey')
                    if home_images and key == 'GateRegionImages':
                        arns = str(row.get('ParameterValue', '')).split(',')
                        changes.append({'ParameterKey': key, 'ParameterValue': ','.join(
                            arn for arn in arns if not any(
                                arn.endswith(f':ec2:{settings.region}::image/{image}') for image in home_images))})
                    else:
                        changes.append({'ParameterKey': key, 'UsePreviousValue': True})
                with step('remove-images', 'removing the old image permission', self.settings_path,
                          hint='can take several minutes'):
                    self._gate_change(api, stack_id, template, changes)
            try:
                with step('remove-images', 'deleting the gate image and its snapshot', self.settings_path):
                    removed_cpu = teardown.remove_regional_images(api, self.directory, teardown.HomeCpuImages(),
                                                                  self.image_removal)
                    removed = teardown.remove_gate_images(api, self.directory, self.clock, self.image_removal)
                    if isinstance(removed, teardown.GateImageRemovalRefused):
                        raise DeploymentRefused(removed.reason)
                    removed = removed or removed_cpu
            except DeploymentRefused as error:
                print('remove-images: refused: ' + self.admin.redact(str(error)))
                return False
            with step('remove-images', 'deleting the former builder image and its snapshot', self.settings_path):
                removed = teardown.remove_builder_image(api, self.directory, self.image_removal) or removed
        status = 'done' if removed else 'nothing to remove'
        print(f'remove-images: {status}')
        return True

    def _gate_change(self, api: AwsCli, stack_id: str, template: Path | None,
                     changes: list[dict[str, object]], *, gate_up: bool = False) -> None:
        name = 'gate-' + uuid4().hex
        executed = False
        empty = False
        template_option = ('--use-previous-template',) if template is None else ('--template-body', 'file://' + str(template))
        try:
            print('cloud-gate: preparing the stack change (about 1 minute)', flush=True)
            _ = api.call('create-change-set', '--stack-name', stack_id, '--change-set-name', name,
                         '--change-set-type', 'UPDATE', *template_option,
                         '--capabilities', 'CAPABILITY_NAMED_IAM', '--parameters', json.dumps(changes),
                         service='cloudformation')
            try:
                _ = api.call('wait', 'change-set-create-complete', '--stack-name', stack_id,
                             '--change-set-name', name, service='cloudformation',
                             timeout_s=conf.read(self.settings_path).whole('stack_wait_timeout_s'))
            except AwsUnavailable:
                pass
            change = api.call('describe-change-set', '--stack-name', stack_id,
                              '--change-set-name', name, service='cloudformation')
            reason = str(change.get('StatusReason', '')).lower()
            empty = change.get('Status') == 'FAILED' and any(text in reason for text in (
                "didn't contain changes", 'no updates are to be performed', 'no changes'))
            if empty and gate_up:
                print('cloud-gate: the stack is up to date', flush=True)
            if not empty:
                if change.get('Status') != 'CREATE_COMPLETE':
                    raise DeploymentRefused(f"The gate change set is {change.get('Status')}: {change.get('StatusReason', 'no reason given')}")
                for item in ledger.rows(change, 'Changes'):
                    resource = ledger.mapping(item['ResourceChange'])
                    name_in_stack = ledger.text(resource, 'LogicalResourceId')
                    if template is None and (name_in_stack != 'GateScalerPolicy' or resource.get('Action') != 'Modify'
                                             or resource.get('Replacement', 'False') != 'False'):
                        raise DeploymentRefused('The CPU trial change must only modify GateScalerPolicy')
                    if not name_in_stack.startswith('Gate'):
                        raise DeploymentRefused('The gate change set changes a Rust resource')
                    action = str(resource.get('Action', 'Change'))
                    if gate_up:
                        verb = {'Modify': 'updates', 'Add': 'creates', 'Remove': 'removes'}.get(action, action.lower())
                        action = 'the change ' + verb
                    print(f'cloud-gate: {action} {name_in_stack}', flush=True)
                _ = api.call('execute-change-set', '--stack-name', stack_id, '--change-set-name', name,
                             service='cloudformation')
                executed = True
                print('cloud-gate: applying the change (several minutes)', flush=True)
                try:
                    _ = api.call('wait', 'stack-update-complete', '--stack-name', stack_id, service='cloudformation',
                                 timeout_s=conf.read(self.settings_path).whole('stack_wait_timeout_s'))
                except AwsUnavailable:
                    try:
                        events = ledger.rows(api.call('describe-stack-events', '--stack-name', stack_id,
                                                      '--max-items', '60', service='cloudformation'), 'StackEvents')
                    except Exception as diagnostic:
                        print('aws_deploy: ' + self.admin.redact(str(diagnostic)), file=sys.stderr)
                        events = ()
                    for event in reversed(events):
                        if str(event.get('ResourceStatus', '')).endswith('_FAILED'):
                            failure = event.get('ResourceStatusReason', 'no reason given')
                            line = f"{event.get('LogicalResourceId')} {event.get('ResourceStatus')}: {failure}"
                            print('cloud-gate: ' + self.admin.redact(line), flush=True)
                    raise
        finally:
            if not executed and self._discard_change_set(api, stack_id, name) and empty and gate_up:
                print('cloud-gate: an unused change set stays in AWS. It has no effect.', file=sys.stderr)

    def regional_image(self, api: AwsCli, settings: DeploymentSettings, region: str,
                       *, home_image: dict[str, object] | None = None,
                       cpu_snapshot_monthly: Decimal | None = None) -> str:
        """Find the matching release or retain a copied image for recovery."""
        target = api.in_region(region)
        source = home_image
        if source is None:
            sources = ledger.rows(api.call('describe-images', '--image-ids', settings.ami_id), 'Images')
            if isinstance(self.mode, plan_run.PlanRun) and not sources:
                raise DeploymentRefused('EC2 did not return the configured home gate image.')
            source = sources[0]
        name = ledger.text(source, 'Name')
        cpu_gate = name.startswith(CPU_GATE_IMAGE_PREFIX)
        images = ledger.rows(target.call('describe-images', '--owners', ledger.text(source, 'OwnerId'),
            '--filters', 'Name=name,Values=' + name, 'Name=state,Values=available'), 'Images')
        if images:
            image = ledger.text(images[0], 'ImageId')
            if cpu_gate and not isinstance(self.mode, plan_run.PlanRun):
                self._record_cpu_gate_image(region, settings.ami_id, image, name, teardown.image_snapshots(images[:1]))
                if cpu_snapshot_monthly is not None:
                    self._record_cpu_snapshot_cost(region, name, cpu_snapshot_monthly)
            return image
        path = self.directory / 'regional-images.json'
        saved = remote.read_record(path) if path.exists() else {}
        identity = region + ':' + settings.ami_id
        if isinstance(self.mode, plan_run.PlanRun):
            if identity not in saved:
                raise plan_run.unsupported('the regional gate image needs an EC2 copy')
            image = ledger.text(ledger.mapping(saved[identity]), 'image')
            matches = ledger.rows(target.call('describe-images', '--image-ids', image), 'Images')
            if len(matches) != 1 or matches[0].get('ImageId') != image or matches[0].get('State') != 'available':
                raise plan_run.unsupported('the saved regional gate image is unavailable')
            return image
        row: dict[str, object] = ledger.mapping(saved.get(identity, {'region': region}))
        if cpu_gate and 'image' in row:
            if not row.get('copy_failed'):
                try:
                    matches = ledger.rows(target.call('describe-images', '--image-ids', ledger.text(row, 'image')), 'Images')
                except AwsUnavailable as error:
                    if aws_error_code(error, operation='DescribeImages') != 'InvalidAMIID.NotFound':
                        raise
                    row.update(copy_failed=True, deregistered=True)
                else:
                    if matches and matches[0].get('State') in ('failed', 'error', 'invalid', 'deregistered'):
                        row['copy_failed'] = True
                if row.get('copy_failed'):
                    write_text_atomic(path, json.dumps(saved, sort_keys=True) + '\n')
            if row.get('copy_failed'):
                if not self.image_removal.supplied or not teardown.remove_saved_image(
                        target, path, saved, identity, teardown.AllSavedImages(), self.image_removal):
                    raise DeploymentRefused(f'The failed CPU gate copy in {region} needs '
                                            + f'{teardown.IMAGE_REMOVAL_OPTION} before retry.')
                teardown.record_cpu_snapshot_costs(self.directory, self.clock, {}, pause=self.pause)
                row = {'region': region}
        if 'image' not in row:
            tag: tuple[str, ...] = ()
            token = sha256(identity.encode()).hexdigest()
            if cpu_gate:
                if cpu_snapshot_monthly is None:
                    raise DeploymentRefused('The CPU gate snapshot price is missing')
                evidence = self._guard().evidence
                if not isinstance(evidence.costs, ledger.CostEstimate) or not isinstance(evidence.policy, SpendingSettings):
                    raise DeploymentRefused('The CPU gate copy needs current spending evidence')
                monthly = evidence.costs.monthly.usd + evidence.reserved_monthly_fixed_usd + cpu_snapshot_monthly
                if monthly >= evidence.policy.monthly_limit_usd:
                    raise DeploymentRefused(f'monthly_limit: CPU gate copy in {region} would reach the monthly spending limit')
                token = str(row.setdefault('copy_token', uuid4().hex))
                row.update(cpu_gate=True, release=name)
                saved[identity] = row
                write_text_atomic(path, json.dumps(saved, sort_keys=True) + '\n')
                tag = ('--tag-specifications', *(
                    f'ResourceType={kind},Tags=[{{Key={teardown.CPU_GATE_COPY_TAG},Value={token}}}]'
                    for kind in ('image', 'snapshot')))
            print(f'cloud-gate: {region}: copying the image', flush=True)
            copied = target.call('copy-image', '--source-region', settings.region, '--source-image-id', settings.ami_id,
                '--name', name, '--client-token', token, *tag)
            row['image'] = ledger.text(copied, 'ImageId')
            saved[identity] = row
            write_text_atomic(path, json.dumps(saved, sort_keys=True) + '\n')
        image = ledger.text(row, 'image')
        if cpu_gate and cpu_snapshot_monthly is not None:
            self._record_cpu_snapshot_cost(region, name, cpu_snapshot_monthly)
        _ = target.call('wait', 'image-available', '--image-ids', image,
                       timeout_s=conf.read(self.settings_path).whole('stack_wait_timeout_s'))
        return image

    @contextmanager
    def _cpu_image_region(self, region: str) -> Generator[None]:
        try:
            yield
        except (AwsUnavailable, ValueError, OSError, subprocess.SubprocessError) as error:
            # Keep the original AWS header for aws_error_code.
            message = self.admin.redact(str(error) or type(error).__name__)
            if region not in message.partition('\n')[0]:
                self._remember_gate_failure(f'{region}: {message}')
            raise

    def _cpu_gate_images(self, api: AwsCli, settings: DeploymentSettings, regions: tuple[str, ...],
                         account: str, revision: str, values: conf.ConfigRead) -> dict[str, str]:
        try:
            registered = remote.read_record(self.directory / CPU_GATE_IMAGE_STATE)
        except FileNotFoundError:
            return {}
        tools = ledger.mapping(registered['tools'])
        if tools != {'revision': revision, 'packages': list(values.words('packages'))}:
            return {}
        if settings.region != CPU_GATE_IMAGE_REGION:
            raise DeploymentRefused('Deploy the CPU gate image from us-east-2')
        image = ledger.text(registered, 'image')
        with self._cpu_image_region(settings.region):
            source = self._cpu_gate_source(api, settings, account, image, ledger.text(registered, 'name'), tools)
            snapshot = cpu_gate_snapshot(source, settings.root_device_name)
        monthly: dict[str, Decimal] = {}
        if not isinstance(self.mode, plan_run.PlanRun):
            root_gib = ledger.nonnegative_integer(ledger.mapping(ledger.rows(source, 'BlockDeviceMappings')[0]['Ebs']),
                                                  'VolumeSize')
            if root_gib > values.whole('root_gib'):
                raise DeploymentRefused('The CPU gate image disk exceeds the gate root disk size')
            monthly = check_cpu_gate_copy_cost(api, snapshot, regions)
            name = ledger.text(source, 'Name')
            self._record_cpu_gate_image(settings.region, image, image, name, (snapshot,))
            self._record_cpu_snapshot_cost(settings.region, name, monthly[settings.region])
        cpu_settings = replace(settings, ami_id=image)
        images = {settings.region: image}
        for region in regions[1:]:
            with self._cpu_image_region(region):
                images[region] = self.regional_image(api, cpu_settings, region, home_image=source,
                                                     cpu_snapshot_monthly=monthly.get(region))
        return images

    def regional_network(self, api: AwsCli, settings: DeploymentSettings, region: str,
                         *, home_image: dict[str, object] | None = None) -> RegionalNetwork:
        """Read the default VPC and public subnets of a gate region, and find or copy its gate image."""
        target = api.in_region(region)
        vpcs = ledger.rows(target.call('describe-vpcs', '--filters', 'Name=is-default,Values=true'), 'Vpcs')
        if not vpcs:
            raise DeploymentRefused(region + ': no default VPC is available')
        vpc = ledger.text(vpcs[0], 'VpcId')
        try:
            subnets = gate_subnets(target, vpc)
        except DeploymentRefused as error:
            raise DeploymentRefused(region + ': ' + str(error)) from error
        return RegionalNetwork(region, vpc, subnets, self.regional_image(api, settings, region, home_image=home_image))

    def _regional_gate_values(self, settings: DeploymentSettings, parameters: dict[str, str],
                              network: RegionalNetwork, deployment: str, profile: str) -> dict[str, str]:
        return {**parameters, 'GateImage': network.image, 'VpcId': network.vpc,
            'DeploymentId': deployment, 'CostTagKey': read_settings(self.settings_path).cost_explorer_tag_key,
            'CostTagValue': read_settings(self.settings_path).cost_explorer_tag_value,
            'RootDeviceName': settings.root_device_name, 'HomeGateProfileArn': profile}

    def regional_gate_stack(self, api: AwsCli, settings: DeploymentSettings, home: dict[str, str],
                            parameters: dict[str, str], network: RegionalNetwork,
                            digests: RegionalStackDigests) -> dict[str, object]:
        """Deploy only gate resources in the target region; the home stack's scaler policies cover every gate region."""
        region = network.region
        target = api.in_region(region)
        deployment = ledger.text(deployment_record(self.directory), 'deployment_id')
        values = self._regional_gate_values(settings, parameters, network, deployment, home['GateProfileArn'])
        definition = region_gate_template()
        template_text = json.dumps(definition, sort_keys=True) + '\n'
        definitions = ledger.mapping(definition['Parameters'])
        values = {key: value for key, value in values.items() if key in definitions}
        name = settings.stack_name + '-gates-' + region
        digest = sha256(json.dumps({
            'template': template_text, 'name': name, 'parameters': values,
        }, sort_keys=True, separators=(',', ':')).encode()).hexdigest()
        stack_path = self.directory / 'regional-stacks.json'
        stacks = remote.read_record(stack_path) if stack_path.exists() else {}
        stacks[region] = name
        write_text_atomic(stack_path, json.dumps(stacks) + '\n')
        stack = describe_regional_stack(target, name)
        status = stack.get('StackStatus')
        unchanged = digests.entries.get(region) == regional_stack_digest(digest, stack)
        if unchanged:
            print(f'cloud-gate: {region}: gate stack is up to date', flush=True)
        else:
            if region in digests.entries:
                # A deploy that stops before it saves the new digest must run again.
                del digests.entries[region]
                digests.save()
            wait_s = conf.read(self.settings_path).whole('stack_wait_timeout_s')
            if status == 'ROLLBACK_COMPLETE':
                print(f'cloud-gate: {region}: removing the gate stack whose first create failed')
                _ = target.call('delete-stack', '--stack-name', name, service='cloudformation')
                _ = target.call('wait', 'stack-delete-complete', '--stack-name', name, service='cloudformation', timeout_s=wait_s)
            started = self.clock()
            try:
                with tempfile.TemporaryDirectory(prefix='gate-region-') as folder:
                    template = Path(folder) / 'template.json'
                    _ = template.write_text(template_text, encoding='utf-8')
                    _ = target.call('deploy', '--stack-name', name, '--template-file', str(template),
                        '--capabilities', 'CAPABILITY_NAMED_IAM', '--no-fail-on-empty-changeset', '--parameter-overrides',
                        *[key + '=' + value for key, value in values.items()], service='cloudformation', timeout_s=wait_s)
            except (AwsUnavailable, subprocess.SubprocessError) as error:
                raise AwsUnavailable('\n'.join([f'{region}: {error}', *failed_stack_events(target, name, started)])) from error
            stack = ledger.rows(target.call('describe-stacks', '--stack-name', name, service='cloudformation'), 'Stacks')[0]
        outputs = {ledger.text(row, 'OutputKey'): ledger.text(row, 'OutputValue') for row in ledger.rows(stack, 'Outputs')}
        result: dict[str, object] = {'region': region, 'image': network.image, 'subnets': network.subnets, 'template': outputs['GateLaunchTemplate'],
                'version': outputs['GateLaunchVersion'], 'security_group': outputs['GateSecurityGroup'], 'stack': name}
        if not unchanged:
            entry = regional_stack_digest(digest, stack)
            if entry:
                digests.entries[region] = entry
                digests.save()
        return result

    def cloudtrail_export(self, *, dry_run: bool) -> None:
        account = conf.read(self.settings_path)
        home = account.text('region')
        regions = tuple(dict.fromkeys((*conf.read_or_repository('cloud_gate').words('regions'), home)))
        end = datetime.fromtimestamp(self.clock(), UTC)
        start = end - timedelta(days=CLOUDTRAIL_HISTORY_DAYS)
        start_time, end_time = start.isoformat(timespec='seconds'), end.isoformat(timespec='seconds')
        summary = self.directory / 'cloudtrail' / 'summary.tsv'
        query = ('{Events: Events[].{EventSource: EventSource, EventName: EventName, Username: Username},'
                 + ' NextToken: NextToken}')
        arguments = ('--start-time', start_time, '--end-time', end_time, '--max-results', '50', '--no-paginate',
                     '--query', query)
        if dry_run:
            path = admin_secrets.secret_path(self.settings_path)
            try:
                mode = path.stat().st_mode
                if not stat.S_ISREG(mode) or stat.S_IMODE(mode) != 0o600:
                    raise OSError
            except OSError:
                raise admin_secrets.SecretsRefused(
                    f'admin_secret_file: {path}: require an encrypted file, mode 0600; run deploy.py secrets') from None
            os.close(admin_secrets.terminal())
            print(f'Regions: {", ".join(regions)}')
            print(f'UTC window: {start_time} to {end_time}')
            print(f'Summary path: {summary}')
            for region in regions:
                print(shlex.join(command_arguments(
                    ('aws', '--region', region, 'cloudtrail', 'lookup-events', *arguments, '--output', 'json'))))
            return

        timeout = account.value('deployment_timeout_s', positive_seconds, recover_invalid=False)
        api = AwsCli(account.text('deployment_profile'), home, timeout, self.admin.executor(self.execute))
        regional_counts: dict[str, Counter[tuple[str, str, str]]] = {}
        for region in regions:
            try:
                regional_counts[region] = _cloudtrail_region_counts(api.in_region(region), arguments)
            except (OSError, ValueError, AwsUnavailable, subprocess.SubprocessError) as error:
                raise DeploymentRefused(f'{region}: {error}') from error
        content = StringIO()
        writer = csv.writer(content, delimiter='\t', lineterminator='\n')
        writer.writerows([('region', 'username', 'event source', 'event name', 'count')])
        distinct: set[tuple[str, str, str]] = set()
        for region, counts in sorted(regional_counts.items()):
            distinct.update(counts)
            writer.writerows((region, *event, count) for event, count in sorted(counts.items()))
        summary.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        summary.parent.chmod(0o700)
        write_bytes_atomic(summary, content.getvalue().encode(), mode=0o600)
        print(f'{summary}: {len(distinct)} distinct (username, source, name) rows')

    def prices(self) -> None:
        """Print regional Spot prices without resource identities."""
        settings = read_deployment_settings(self.settings_path)
        api = self._api(settings)
        from scripts.aws_target import cloud_gate
        values = cloud_gate.settings()
        configured_types = machines.listed('cpu', values)
        largest = largest_gate_vcpus(configured_types)
        sizes = tuple(dict.fromkeys((*configured_types, 'r7a.8xlarge', 'm8a.8xlarge', 'c8a.8xlarge',
                                      *machines.listed('gpu', values))))
        regions = tuple(dict.fromkeys([*gate_regions(settings.region), *values.words('spot_candidate_regions')]))
        _ = self.admin.get()
        print('region type zone price')
        for region in regions:
            target = api.in_region(region)
            self._print_spot_quota(target, largest)
            try:
                quota = spot_quota(target, 'L-3819A6DF')
                print(f'{region}: G and VT Spot quota {quota.normalize():f} vCPUs')
            except (admin_secrets.SecretsRefused, DeploymentRefused):
                raise
            except (KeyError, OSError, ValueError, AwsUnavailable, subprocess.SubprocessError) as error:
                code = re.search(r'An error occurred \(([A-Za-z][A-Za-z0-9]*)\) when calling ', str(error))
                reason = code[1] if code else type(error).__name__
                print(f'{region}: G and VT Spot quota unknown: {reason}')
            zones = [ledger.text(row, 'ZoneName') for row in ledger.rows(target.call('describe-availability-zones',
                '--filters', 'Name=state,Values=available'), 'AvailabilityZones')]
            prices = fetch_spot_prices(target, sizes, int(self.clock()))
            latest = {(row.instance_type, row.zone): row.usd_per_hour for row in prices}
            for size in sizes:
                for zone in sorted(zones):
                    print(region, size, zone, str(latest.get((size, zone), 'unavailable')))

    def quota_request(self) -> bool:
        """Request both regional Spot quotas without duplicating open requests."""
        with quota_requests.command_lock(self.directory):
            return self._quota_request()

    def _quota_request(self) -> bool:
        settings = read_deployment_settings(self.settings_path)
        api = self._api(settings)
        success = True
        histories: dict[quota_requests.RegionalQuota, tuple[quota_requests.OpenQuotaRequest, ...]] = {}
        for regions, code, desired, label in quota_targets(settings.region):
            for region in regions:
                if not request_spot_quota(api.in_region(region), code, desired, label, histories):
                    success = False
        quota_requests.save(self.directory, histories, int(self.clock()), complete=False)
        return success

    def quota_status(self) -> bool:
        """Report applied quotas and save open requests without changing AWS."""
        with quota_requests.command_lock(self.directory):
            return self._quota_status()

    def _quota_status(self) -> bool:
        from scripts.aws_target import gpu_size_trial
        plan = plan_run.PlanRun(plan_identity.plan_credentials, self.execute, self.pause)
        _ = plan.credential
        settings = read_deployment_settings(self.settings_path)
        api = plan.api(settings.region, settings.timeout_s)
        needed = gpu_size_trial.required_vcpus(gpu_size_trial.settings())
        now = self.clock()
        regional: dict[str, list[tuple[str, str, int]]] = {}
        for regions, code, desired, label in quota_targets(settings.region):
            for region in dict.fromkeys(regions):
                regional.setdefault(region, []).append((code, quota_display_name(label), desired))
        success = True
        ready: list[str] = []
        opened: list[str] = []
        unknown: list[str] = []
        unknown_quota: list[str] = []
        lines: list[str] = []
        histories: dict[quota_requests.RegionalQuota, tuple[quota_requests.OpenQuotaRequest, ...]] = {}
        for region, quotas in regional.items():
            target = api.in_region(region)
            lines.append(region)
            for code, name, desired in quotas:
                applied: Decimal | None = None
                try:
                    applied = spot_quota(target, code)
                    lines.append(f'  {name}: {applied.normalize():f} vCPUs applied, {desired} vCPUs needed')
                    if code == 'L-3819A6DF' and applied >= needed:
                        ready.append(region)
                    requests = sorted(quota_requests.read_quota_request_rows(target, code),
                                      key=_quota_request_timestamp, reverse=True)
                    open_requests: list[quota_requests.OpenQuotaRequest] = []
                    for request in requests:
                        status = ledger.text(request, 'Status')
                        asked = quota_requests.format_asked_vcpus(request['DesiredValue'])
                        if status not in quota_requests.CLOSED_QUOTA_REQUEST_STATUSES:
                            entry = quota_requests.OpenQuotaRequest.from_reply(region, code, name, status, request)
                            open_requests.append(entry)
                            opened.append(f'{region} {name} {asked} vCPUs ({status})')
                    histories[region, code] = tuple(open_requests)
                    if requests:
                        newest = requests[0]
                        created = _quota_request_timestamp(newest)
                        age = _quota_request_age(created, now)
                        status = ledger.text(newest, 'Status')
                        asked = quota_requests.format_asked_vcpus(newest['DesiredValue'])
                        lines.append(f'    Newest request: {status} for {asked} vCPUs ({age}).')
                    else:
                        lines.append('    No requests.')
                except (KeyError, OSError, OverflowError, ValueError, AwsUnavailable, subprocess.SubprocessError) as error:
                    code_text = aws_error_code(error) if isinstance(error, AwsUnavailable) else ''
                    if code_text in QUOTA_PLAN_AUTH_FAILURES:
                        raise plan_identity.PlanIdentityRefused(
                            'AWS rejected the plan key. Run deploy.py plan-identity --check.') from None
                    reason = code_text or type(error).__name__
                    if applied is None:
                        lines.append(f'  {name}: applied quota unknown, {desired} vCPUs needed')
                        if code == 'L-3819A6DF':
                            unknown_quota.append(region)
                    lines.append('    Quota status failed: ' + reason)
                    unknown.append(region + ' ' + name)
                    success = False
            lines.append('')
        fits = ', '.join(ready)
        if unknown_quota:
            fits += (', ' if fits else '') + 'unknown for ' + ', '.join(unknown_quota)
        elif not fits:
            fits = 'no region has enough applied quota'
        requests_text = 'unknown' if unknown else ', '.join(opened) or 'none'
        incomplete = '; request history unavailable: ' + ', '.join(unknown) if unknown else ''
        lines.append(f'Summary: GPU trial needs {needed} vCPUs; quota fits: {fits}; '
                     + 'open requests: ' + requests_text + incomplete)
        print('\n'.join(lines), flush=True)
        quota_requests.save(self.directory, histories, int(now), complete=success)
        return success

    def gpu_size_trial(self, folder: Path, *, approve_resources: bool = False) -> bool:
        """Check terminal approval and start the scaler service."""
        from scripts.aws_target import cloud_gate, gpu_size_trial
        self._require_resource_approval(approve_resources)
        self._check_credentials()
        limits = gpu_size_trial.settings()
        timeout = (limits.lifetime_minutes * 60 * (len(limits.spot_max_usd_per_hour) + 2)
                   + cloud_gate.settings().number('termination_timeout_s') * len(limits.spot_max_usd_per_hour))
        def execute(arguments: Sequence[str]) -> int:
            return self.execute(arguments, capture_output=False, text=True, timeout=timeout, check=False,
                                env=process_stop.user_systemd_environment()).returncode
        return gpu_size_trial.start_service(folder, self.directory.resolve(),
                                            self.settings_path.resolve(), execute) == 0

    def gate_plan(self) -> None:
        """Preview the approved gate update in configured region order."""
        if not isinstance(self.mode, plan_run.PlanRun):
            raise DeploymentRefused('The gate plan requires the plan identity.')
        with self._require_account_stack('up --workload gates --plan', writes_ledger=False):
            self._gate_plan_locked(self.mode)

    def _gate_plan_locked(self, plan: plan_run.PlanRun) -> None:
        from scripts.aws_target import aws_trial, cloud_gate, gpu_size_trial

        settings = read_deployment_settings(self.settings_path)
        values = cloud_gate.settings()
        regions = gate_regions(settings.region, values)
        api = plan.api(settings.region, settings.timeout_s)
        failures: dict[str, str] = {}
        results: dict[str, str] = {}
        networks: dict[str, RegionalNetwork] = {}
        try:
            self._check_credentials()
            plan.confirm_account(api.region, api.timeout_s)
            owner = plan.credential.owner
            saved = deployment_record(self.directory)
            stack = plan.gate_stack(api, settings.stack_name)
            status = ledger.text(stack, 'StackStatus')
            if status == 'REVIEW_IN_PROGRESS':
                raise plan_run.unsupported('the home gate stack is in REVIEW_IN_PROGRESS')
            stack_id = ledger.text(stack, 'StackId')
            if (saved.get('stack') != settings.stack_name or saved.get('region') != settings.region
                    or saved.get('account_id') != owner.account or saved.get('stack_id') != stack_id):
                raise DeploymentRefused('The home gate stack differs from the saved deployment identity.')
            outputs = self._stack_outputs(stack, require_outputs=False)
            deployment = ledger.text(saved, 'deployment_id')
            live_parameters = {ledger.text(row, 'ParameterKey'): str(row.get('ParameterValue', ''))
                               for row in ledger.rows(stack, 'Parameters')}
            if (not re.fullmatch(r'[a-f0-9]{32}', deployment)
                    or live_parameters.get('DeploymentId') != deployment
                    or live_parameters.get('VpcId') != settings.vpc_id
                    or live_parameters.get('ScalerUserName') != settings.scaler_user_name
                    or outputs.get('ScalerUserName') != settings.scaler_user_name):
                raise DeploymentRefused('The home gate deployment parameters differ from the saved identity.')
            scaler_api = self._gate_scaler_api(settings, values.number('api_timeout_s'))
            _ = gpu_size_trial.gpu_signing_key(scaler_api)
            scaler = scaler_api.call('get-caller-identity', service='sts')
            principal = owner.iam('user/' + settings.scaler_user_name)
            local_scaler = ledger.mapping(saved.get('scaler_user', {}))
            if (scaler.get('Account') != owner.account or scaler.get('Arn') != principal
                    or local_scaler.get('name') != settings.scaler_user_name or local_scaler.get('arn') != principal
                    or local_scaler.get('user_id') != ledger.text(scaler, 'UserId')):
                raise DeploymentRefused('STS did not confirm the saved gate scaler user.')
            reply = api.call('get-template', '--stack-name', stack_id, '--template-stage', 'Original',
                             service='cloudformation')
            body = reply['TemplateBody']
            live = ledger.mapping(cast(object, json.loads(body)) if isinstance(body, str) else body)
            live_resources = ledger.mapping(live['Resources'])
            source = TEMPLATE.read_bytes()
            template = ledger.mapping(cast(object, json.loads(source)))
            definitions = ledger.mapping(template['Parameters'])
            spending = read_settings(self.settings_path)
            gpu_types = list(machines.grant_types(machines.DeploymentGrant.GPU, values))
            wait_s = conf.read(self.settings_path).whole('stack_wait_timeout_s')
            print('plan guard: home gate stack and scaler credentials passed', flush=True)
            images = ledger.rows(api.call('describe-images', '--image-ids', settings.ami_id), 'Images')
            if len(images) != 1 or images[0].get('ImageId') != settings.ami_id:
                raise DeploymentRefused('EC2 did not return the configured home gate image.')
            home_image = images[0]
        except plan_run.PLAN_ERRORS as error:
            for region in regions:
                print(f'plan gate: {region}: refused: {plan_run.safe_reason(error)}', flush=True)
            raise DeploymentRefused('one or more gate regions failed') from None

        for region in regions:
            try:
                if region == settings.region:
                    networks[region] = RegionalNetwork(region, settings.vpc_id, gate_subnets(api, settings.vpc_id),
                                                       settings.ami_id)
                else:
                    networks[region] = self.regional_network(api, settings, region, home_image=home_image)
            except plan_run.PLAN_ERRORS as error:
                failures[region] = plan_run.safe_reason(error)

        try:
            parameters = gate_parameters(settings, values, owner.partition, owner.account, deployment,
                                         [networks[region] for region in regions[1:] if region in networks], gpu_types)
            if (self.directory / CPU_GATE_IMAGE_STATE).exists():
                cpu_images = self._cpu_gate_images(api, settings, regions, owner.account,
                                                   aws_trial.host_nixpkgs_revision(), values)
                allow_cpu_gate_images(parameters, owner.partition, cpu_images)
            proposed = live_parameters | parameters
            regional_template = region_gate_template()
            regional_source = json.dumps(regional_template, sort_keys=True).encode()
            regional_definitions = ledger.mapping(regional_template['Parameters'])
            if failures and settings.region not in failures:
                failures[settings.region] = 'the home gate policy needs the image and VPC of every gate region'
            documents, shared = plan.gate_policy_documents(api.region, settings.scaler_user_name, template, proposed)
            for key, value in (('GateBucket', shared.bucket), ('GateProfileArn', shared.profile), ('GateRoleArn', shared.role)):
                if key in outputs and outputs[key] != value:
                    raise DeploymentRefused('The home gate outputs differ from the proposed resource identities.')

        except plan_run.PLAN_ERRORS as error:
            for region in regions:
                reason = failures.get(region, plan_run.safe_reason(error))
                print(f'plan gate: {region}: refused: {reason}', flush=True)
            raise DeploymentRefused('one or more gate regions failed') from None

        home_policy_ids = tuple(logical_id for logical_id in plan_run.GATE_SCALER_POLICY_IDS
                                if live_parameters.get('EnableGates') == 'true' and logical_id in live_resources)
        displaced = {settings.region: plan_run.GateDisplacedPolicies(stack_id, home_policy_ids)}
        covered_regions: set[str] = set()
        pending_probes: dict[str, plan_run.GateLaunchProbe] = {}
        interrupted = False
        for region in regions:
            if region in failures:
                continue
            try:
                target = api.in_region(region)
                network = networks[region]
                if region == settings.region:
                    changes = gate_update_values(stack, parameters, definitions)
                    with plan.gate_update(target, stack_id, source, changes, wait_s) as preview:
                        displaced[region] = plan_run.GateDisplacedPolicies(
                            stack_id, home_policy_ids + preview.displaced_policy_ids)
                        change_kind = preview.summary
                    regional_outputs = outputs
                else:
                    name = settings.stack_name + '-gates-' + region
                    regional = plan.gate_stack(target, name)
                    if regional.get('StackStatus') == 'ROLLBACK_COMPLETE':
                        change_kind = 'permissions passed; approved setup must recreate the rolled-back stack'
                        regional_outputs = {}
                    else:
                        regional_outputs = self._stack_outputs(regional, require_outputs=False)
                        if regional.get('StackStatus') == 'REVIEW_IN_PROGRESS':
                            raise plan_run.unsupported('the regional gate stack is in REVIEW_IN_PROGRESS')
                        regional_parameters = self._regional_gate_values(settings, parameters, network, deployment,
                                                                         shared.profile)
                        changes = gate_update_values(regional, {key: value for key, value in regional_parameters.items()
                                                                if key in regional_definitions}, regional_definitions)
                        regional_id = ledger.text(regional, 'StackId')
                        with plan.gate_update(target, regional_id, regional_source, changes, wait_s) as preview:
                            displaced[region] = plan_run.GateDisplacedPolicies(regional_id, preview.displaced_policy_ids)
                            change_kind = preview.summary

                pending_probes[region] = plan_run.GateLaunchProbe(deployment, network.image, network.vpc,
                    ledger.text(network.subnets[0], 'id'), regional_outputs.get('GateLaunchTemplate', 'lt-00000000000000000'),
                    regional_outputs.get('GateSecurityGroup', 'sg-00000000000000000'), trial_spot_policy(values).types,
                    {'GateAttempt': 'setup-probe', 'GpuSizeTrial': 'setup-probe', 'ExpiresAt': '0',
                     spending.cost_explorer_tag_key: spending.cost_explorer_tag_value},
                    gpu_size_trial.GPU_TRIAL_ARTIFACT_PREFIX + 'setup-probe.json',
                    gpu_size_trial.GPU_TRIAL_REQUEST_PREFIX + 'setup-probe.json')
                results[region] = change_kind
                covered_regions.add(region)
            except plan_run.GateStackAbsent as error:
                covered_regions.add(region)
                failures[region] = plan_run.safe_reason(error)
            except KeyboardInterrupt:
                covered_regions.discard(region)
                failures[region] = 'The gate preview was interrupted.'
                interrupted = True
                break
            except plan_run.PLAN_ERRORS as error:
                failures[region] = plan_run.safe_reason(error)

        try:
            exclusions = plan.gate_policy_exclusions(api, regions, covered_regions, displaced)
        except plan_run.PlanRefused as error:
            for region in regions:
                _ = failures.setdefault(region, plan_run.safe_reason(error))
        else:
            for region, launch in pending_probes.items():
                try:
                    plan.probe_gate_scaler(api.in_region(region), principal, exclusions, documents, shared, launch,
                                           home=region == settings.region)
                except plan_run.PLAN_ERRORS as error:
                    failures[region] = plan_run.safe_reason(error)

        for region in regions:
            result = f'refused: {failures[region]}' if region in failures else f'pass ({results[region]})'
            print(f'plan gate: {region}: {result}', flush=True)
        if interrupted:
            raise KeyboardInterrupt
        if failures:
            raise DeploymentRefused('one or more gate regions failed')

    def gate_trial_types(self, types: Sequence[str], *, approve_resources: bool = False) -> None:
        """Change the home stack permission for the two extra CPU trial types."""
        from scripts.aws_target import cloud_gate

        values = cloud_gate.settings()
        for size in types:
            if size not in cloud_gate.CPU_TRIAL_VCPUS:
                raise DeploymentRefused(f'{size} is not an extra CPU gate trial type')
            _ = cloud_gate.cpu_trial_policy(values, size)
        configured = machines.grant_types(machines.DeploymentGrant.STANDARD, values)
        self._require_resource_approval(approve_resources)
        with self._require_account_stack('up --trial-instance-types-only'):
            self._check_credentials()
            settings = read_deployment_settings(self.settings_path)
            stack_id = ledger.text(deployment_record(self.directory), 'stack_id')
            manifest_path = self.directory / 'gate-deployment.json'
            manifest = remote.read_record(manifest_path)
            api = self._api(settings)
            stacks = ledger.rows(api.call('describe-stacks', '--stack-name', stack_id, service='cloudformation'), 'Stacks')
            if len(stacks) != 1 or stacks[0].get('StackId') != stack_id:
                raise DeploymentRefused('The live StackId differs from the deployment record')
            stack = stacks[0]
            _ = self._stack_outputs(stack, require_outputs=False)
            parameters = {ledger.text(row, 'ParameterKey'): row for row in ledger.rows(stack, 'Parameters')}
            if 'GateInstanceTypes' not in parameters:
                raise DeploymentRefused('The existing gate stack has no GateInstanceTypes parameter')
            current = ledger.text(parameters['GateInstanceTypes'], 'ParameterValue')
            allowed = tuple(size for size in current.split(',')
                            if size not in cloud_gate.CPU_TRIAL_VCPUS or size in configured)
            desired = ','.join(dict.fromkeys((*allowed, *types)))
            if not desired:
                raise DeploymentRefused('The update must keep at least one gate instance type')
            if desired != current:
                changes = gate_update_values(stack, {'GateInstanceTypes': desired}, parameters)
                with step('up', 'updating the CPU trial types', self.settings_path, hint='can take several minutes'):
                    self._gate_change(api, stack_id, None, changes, gate_up=True)
            if manifest.get('instance_types') != desired.split(','):
                cloud_gate.save(manifest_path, {**manifest, 'instance_types': desired.split(',')})

    def _remember_gate_failure(self, cause: str) -> None:
        if not self.gate_failure:
            self.gate_failure = cause

    def gate_source_action(self) -> str:
        try:
            record = remote.read_record(self.directory / 'gate-deployment.json')
        except FileNotFoundError:
            record = {}
        if isinstance(gate_source.deployment_source(record), gate_source.CurrentFilesSource):
            return 'use the packed files.'
        return 'clone the repository.'

    def report_gate_source(self, *, passed: bool) -> None:
        if not self.initial_gate_source:
            return
        try:
            current = self.gate_source_action()
        except (OSError, ValueError):
            print('aws_deploy: cannot read the final gate source.', file=sys.stderr)
            return
        if current == self.initial_gate_source:
            result = 'passed' if passed else 'failed'
            print(f'Gates still {current.removesuffix(".")}: the deploy {result}.', flush=True)
        else:
            print(f'Gates now {current}', flush=True)

    def gate_up(self, *, approve_resources: bool = False) -> bool:
        """Deploy the gate resources and report CPU image coverage."""
        from scripts.aws_target import aws_trial, cloud_gate

        self.gate_failure = ''
        self.initial_gate_source = ''
        self._require_resource_approval(approve_resources)
        with self._require_account_stack('up --workload gates'):
            self._check_credentials()
            _ = self.admin.get()
            self.initial_gate_source = self.gate_source_action()
            print(f'Gates {self.initial_gate_source}', flush=True)
            values = cloud_gate.settings()
            settings = read_deployment_settings(self.settings_path)
            regions = gate_regions(settings.region)
            revision = aws_trial.host_nixpkgs_revision()
            packages = list(values.words('packages'))
            registration = self.directory / CPU_GATE_IMAGE_STATE
            registered = remote.read_record(registration) if registration.exists() else {}
            registration_reason = ''
            if not registered:
                registration_reason = NO_CPU_GATE_REGISTRATION
            elif registered.get('tools') != {'revision': revision, 'packages': packages}:
                registration_reason = CPU_GATE_PACKAGES_DIFFER
            image_status: dict[str, str] = {}
            try:
                return self._deploy_gates(values, settings, regions, revision, packages, registered,
                                          registration_reason, image_status)
            finally:
                print_cpu_gate_images(regions, image_status, absent_reason=registration_reason)

    def _deploy_gates(self, values: conf.ConfigRead, settings: DeploymentSettings, regions: tuple[str, ...],
                      revision: str, packages: list[str], registered: dict[str, object],
                      registration_reason: str, image_status: dict[str, str]) -> bool:
        from scripts.aws_target import cloud_gate, hana_placement_adapter

        tools = gate_source.prepare_tools(revision, packages)
        api = self._api(settings)
        manifest_path = self.directory / 'gate-deployment.json'
        previous = remote.read_record(manifest_path) if manifest_path.exists() else {}
        previous_regions = ledger.rows(previous, 'regions') if 'regions' in previous else ()
        self._check_cpu_gate_replacement(api, previous_regions, regions, registered, registration_reason, image_status)
        gate_probe.invalidate_record(self.directory)
        saved = deployment_record(self.directory)
        stack_id = ledger.text(saved, 'stack_id')
        _ = self._stack(settings)
        stack = ledger.rows(api.call('describe-stacks', '--stack-name', stack_id,
                                   service='cloudformation'), 'Stacks')[0]
        subnets = gate_subnets(api, settings.vpc_id)
        account = ledger.text(api.call('get-caller-identity', service='sts'), 'Account')
        partition = stack_id.split(':')[1]
        cpu_images: dict[str, str] = {}
        if not registration_reason:
            cpu_images = self._cpu_gate_images(api, settings, regions, account, revision, values)
            self._check_registered_copies(regions, registered, cpu_images, image_status)
        # The home scaler policies cover every gate region, so the scaler user's policy count stays fixed.
        timings = GateRegionTimings.read(self.directory)
        additional = regions[1:]
        timings.announce(GateRegionOperation.NETWORK, additional)
        networks: list[RegionalNetwork] = []
        for position, region in enumerate(additional, 1):
            with timings.measure(GateRegionOperation.NETWORK, region, position, len(additional), self.settings_path):
                networks.append(self.regional_network(api, settings, region))
        trial_policy = trial_spot_policy(values)
        gpu_types = list(machines.grant_types(machines.DeploymentGrant.GPU, values))
        hana_caps = values.value('hana_gpu_spot_max_usd_per_hour', hana_placement_adapter.price_caps,
                                 default={}, recover_invalid=False)
        gpu_caps = {size: min(trial_policy.cap, hana_caps.get(size, trial_policy.cap)) for size in trial_policy.types}
        deployment_id = ledger.text(saved, 'deployment_id')
        parameters = gate_parameters(settings, values, partition, account, deployment_id, networks, gpu_types)
        cpu_types = machines.grant_types(machines.DeploymentGrant.STANDARD, values)
        allow_cpu_gate_images(parameters, partition, cpu_images)
        cpu_rollout = bool(cpu_images) or any(row.get('cpu_image') for row in previous_regions)
        transition = parameters.copy()
        if cpu_rollout:
            official = {settings.region: settings.ami_id, **{row.region: row.image for row in networks}}
            for row in previous_regions:
                region = ledger.text(row, 'region')
                if row.get('cpu_image') and row['cpu_image'] != cpu_images.get(region):
                    allow_cpu_gate_images(transition, partition, {region: ledger.text(row, 'cpu_image')})
                if row.get('image') and row['image'] != official.get(region):
                    allow_cpu_gate_images(transition, partition, {region: ledger.text(row, 'image')})
        if not cpu_images:
            teardown.record_gate_shared_cost(self.directory, self.clock,
                money(str(values.number('shared_usd_per_month'))), pause=self.pause)
        home_template = TEMPLATE.read_bytes()
        known = ledger.mapping(ledger.mapping(cast(object, json.loads(home_template)))['Parameters'])
        changes = gate_update_values(stack, transition, known)
        with tempfile.TemporaryDirectory(prefix='gate-home-') as folder:
            template = Path(folder) / 'template.json'
            _ = template.write_bytes(home_template)
            with step('up', 'updating the stack', self.settings_path, hint='can take several minutes'):
                self._gate_change(api, stack_id, template, changes, gate_up=True)
        outputs = self._stack(settings)
        home: dict[str, object] = {'region': settings.region, 'image': settings.ami_id, 'subnets': subnets,
            'template': outputs['GateLaunchTemplate'], 'version': outputs['GateLaunchVersion'],
            'security_group': outputs['GateSecurityGroup']}
        manifest: dict[str, object] = {
            'deployment_id': deployment_id, 'revision': revision,
            'instance_types': cpu_types,
            'gpu_instance_types': gpu_types,
            'bucket': outputs['GateBucket'], 'artifact_prefix': 'artifacts/' + outputs['GateRoleId'] + ':',
            'regions': [home],
        }
        if registration_reason == CPU_GATE_PACKAGES_DIFFER:
            manifest['cpu_gate_packages'] = ledger.mapping(registered['tools']).get('packages', [])
        publish_progress = not cpu_rollout
        if publish_progress:
            cloud_gate.save(manifest_path, manifest)
        regional = list(ledger.rows(manifest, 'regions'))
        timings.announce(GateRegionOperation.STACK, additional)
        digests = RegionalStackDigests.read(self.directory)
        for position, network in enumerate(networks, 1):
            with timings.measure(GateRegionOperation.STACK, network.region, position, len(networks), self.settings_path):
                regional.append(self.regional_gate_stack(api, settings, outputs, parameters, network, digests))
                manifest['regions'] = regional
                if publish_progress:
                    cloud_gate.save(manifest_path, manifest)
        if cpu_images:
            for region, row in zip(regions, regional, strict=True):
                if row.get('region') != region:
                    raise DeploymentRefused(f'{region}: the gate stack belongs to another region')
                row['cpu_image'] = cpu_images[region]
            manifest['cpu_gate_packages'] = packages
        if not publish_progress:
            cloud_gate.save(manifest_path, manifest)
        if cpu_images:
            published = ledger.rows(remote.read_record(manifest_path), 'regions')
            deployed = {ledger.text(row, 'region'): row.get('cpu_image') for row in published}
            for region, image in cpu_images.items():
                if deployed.get(region) != image:
                    raise DeploymentRefused(f'{region}: the launch record does not use the registered CPU gate image')
                image_status[region] = ''
        for region in regions:
            reason = image_status.get(region, registration_reason or NO_CPU_GATE_REGISTRATION)
            if reason:
                self._remember_gate_failure(f'{region}: {reason}')
                break
        if transition != parameters:
            with tempfile.TemporaryDirectory(prefix='gate-home-') as folder:
                template = Path(folder) / 'template.json'
                _ = template.write_bytes(home_template)
                stack = ledger.rows(api.call('describe-stacks', '--stack-name', stack_id,
                                           service='cloudformation'), 'Stacks')[0]
                with step('up', 'limiting the image permissions to the current images', self.settings_path):
                    self._gate_change(api, stack_id, template, gate_update_values(stack, parameters, known),
                                      gate_up=True)
        replacements: set[tuple[str, str]] = set()
        for row in regional:
            image = row.get('cpu_image') or row.get('image')
            if isinstance(image, str) and image:
                replacements.add((ledger.text(row, 'region'), image))
        removal = teardown.SupersededCpuImages(frozenset(replacements))
        if teardown.remove_regional_images(api, self.directory, removal, self.image_removal):
            print('CPU gate cleanup removed the old images and snapshots', flush=True)
        if cpu_images and not self.image_removal.supplied:
            self._print_cpu_gate_selection(api, cpu_images, ledger.text(registered, 'name'))
        shared_cost = {'gate-shared': money(str(values.number('shared_usd_per_month')))} if cpu_images else {}
        teardown.record_cpu_snapshot_costs(self.directory, self.clock, shared_cost, pause=self.pause)
        if not self.gate_failure:
            print('cloud-gate: the stacks and images are ready')
        self._fill_prices()
        scaler_arn = f"arn:{partition}:iam::{account}:user/{outputs['ScalerUserName']}"
        probe_passed = self._probe_gate_gpu(settings, values, manifest, gpu_caps, admin_api=api,
                                           scaler_arn=scaler_arn, partition=partition, account_id=account)
        if self.gate_failure or not probe_passed:
            return False
        cloud_gate.save(manifest_path, {**manifest, 'source_tool_paths': list(tools)})
        return True

    def _check_cpu_gate_replacement(self, api: AwsCli, previous: tuple[dict[str, object], ...],
                                    regions: tuple[str, ...], registered: dict[str, object],
                                    registration_reason: str, image_status: dict[str, str]) -> None:
        path = self.directory / 'regional-images.json'
        records = remote.read_record(path) if path.exists() else {}
        saved: dict[tuple[str, str], dict[str, object]] = {}
        saved_cpu: set[tuple[str, str]] = set()
        pending_copies: list[tuple[tuple[str, str], dict[str, object]]] = []
        for value in records.values():
            record = ledger.mapping(value)
            live_cpu = record.get('cpu_gate') is True and not record.get('deregistered')
            if not record.get('image'):
                if registration_reason and live_cpu and record.get('copy_token'):
                    pending_copies.append(((ledger.text(record, 'region'), ''), record))
                continue
            key = (ledger.text(record, 'region'), ledger.text(record, 'image'))
            if key not in saved or teardown.recorded_image_name(record):
                saved[key] = record
            if live_cpu:
                saved_cpu.add(key)
        active = dict.fromkeys((ledger.text(row, 'region'), ledger.text(row, 'cpu_image'))
                              for row in previous if row.get('cpu_image'))
        candidates = active.copy()
        source = (regions[0], ledger.text(registered, 'image')) if registered.get('image') else None
        if source is not None:
            candidates[source] = None
        if registration_reason:
            candidates.update(dict.fromkeys(sorted(saved_cpu)))
        image_records = [(key, saved.get(key, {})) for key in candidates]
        for key, recorded in (*image_records, *pending_copies):
            region, image = key
            target = api.in_region(region)
            current = key == source and key not in active and not registration_reason
            name = ''
            if self.image_removal.supplied:
                identity: dict[str, object] = {'image': image, **recorded}
                if key == source and registered.get('name'):
                    identity['name'] = registered['name']
                name = teardown.saved_image_name(target, identity)
                if self.image_removal.allows(name, region):
                    if current:
                        self.image_removal.report_kept(name, region, 'current CPU gate registration')
                    elif not recorded:
                        self._record_cpu_gate_image(region, image, image, name, ())
                    continue
            if current:
                continue
            reason = registration_reason
            if not reason and region in regions:
                if recorded:
                    continue
                if cpu_gate_image_available(target, image):
                    # The inventory uses the release name to retain the snapshot price.
                    name = name or teardown.saved_image_name(target, {'image': image})
                    if name:
                        self._record_cpu_gate_image(region, image, image, name, ())
                        continue
                reason = NO_CPU_GATE_REGISTRATION
            if reason:
                image_status[region] = reason
            detail = reason or 'the region has a CPU gate image'
            self._remember_gate_failure(f'{region}: {detail}. Run the gate-image step or name the image in '
                                        + f'{teardown.IMAGE_REMOVAL_OPTION}.')
        if self.gate_failure:
            raise DeploymentRefused(self.gate_failure)

    def _check_registered_copies(self, regions: tuple[str, ...], registered: dict[str, object],
                                 images: dict[str, str], image_status: dict[str, str]) -> None:
        source = ledger.text(registered, 'image')
        path = self.directory / 'regional-images.json'
        saved = remote.read_record(path) if path.exists() else {}
        for region in regions:
            image = images.get(region)
            expected = source
            if region != regions[0]:
                copy = ledger.mapping(saved.get(f'{region}:{source}', {}))
                expected = str(copy.get('image', '')) if copy.get('release') == registered['name'] else ''
            if not image:
                image_status[region] = NO_CPU_GATE_REGISTRATION
            elif image != expected:
                image_status[region] = 'the region does not use the registered CPU gate image'
            else:
                image_status[region] = ''
                continue
            self._remember_gate_failure(f'{region}: {image_status[region]}')
        if self.gate_failure:
            raise DeploymentRefused(self.gate_failure)
        image_status.clear()

    def _print_cpu_gate_selection(self, api: AwsCli, images: dict[str, str], name: str) -> None:
        saved = remote.read_record(self.directory / 'regional-images.json')
        others: dict[str, dict[str, str]] = {region: {} for region in images}
        for value in saved.values():
            row = ledger.mapping(value)
            if row.get('cpu_gate') is not True or row.get('deregistered') or not row.get('image'):
                continue
            region, image = ledger.text(row, 'region'), ledger.text(row, 'image')
            if region in images and images[region] != image:
                if image not in others[region] or teardown.recorded_image_name(row):
                    others[region][image] = teardown.saved_image_name(api.in_region(region), row) or image
        for region, retained in others.items():
            print(f'CPU gate image: {region}: {name} in use')
            for other in retained.values():
                print(f'CPU gate image: {region}: {other} stays')

    def _gate_scaler_api(self, settings: DeploymentSettings, timeout: float) -> AwsCli:
        # Use the GPU worker's profile and credential file without inherited admin credentials.
        environment = {key: value for key, value in os.environ.items() if not key.startswith('AWS_')}
        environment.update(AWS_SHARED_CREDENTIALS_FILE=str(admin_secrets.credentials_file()),
                           AWS_EC2_METADATA_DISABLED='true')

        def scaler(arguments: Sequence[str], *, capture_output: bool, text: bool, timeout: float,
                   check: bool, env: dict[str, str] | None = None) -> subprocess.CompletedProcess[str]:
            _ = env
            return self.execute(arguments, capture_output=capture_output, text=text, timeout=timeout, check=check,
                                env=environment)

        account = conf.read(self.settings_path)
        return AwsCli(account.text('credentials_profile'), settings.region, timeout, scaler)

    def _probe_gate_gpu(self, settings: DeploymentSettings, values: conf.ConfigRead, manifest: dict[str, object],
                        caps: dict[str, Decimal], *, admin_api: AwsCli, scaler_arn: str,
                        partition: str, account_id: str) -> bool:
        from scripts.aws_target import gpu_size_trial

        api = self._gate_scaler_api(settings, values.number('api_timeout_s'))
        regions = ledger.rows(manifest, 'regions')
        home = regions[0]
        candidates = set(values.words('spot_candidate_regions'))
        subnets = ledger.rows(home, 'subnets')
        types = tuple(caps)
        bucket = ledger.text(manifest, 'bucket')
        deployment_id = ledger.text(manifest, 'deployment_id')
        now = int(self.clock())
        started = datetime.fromtimestamp(now, UTC).isoformat()
        nonce = uuid4().hex
        key = gpu_size_trial.GPU_TRIAL_ARTIFACT_PREFIX + 'setup-probe.json'
        input_key = gpu_size_trial.GPU_TRIAL_REQUEST_PREFIX + 'setup-probe.json'
        content = json.dumps({'probe': nonce}).encode()
        spending = read_settings(self.settings_path)
        termination_targets: list[str] = []
        offered_zones: dict[str, set[str]] = {}
        label = gate_probe.LABEL
        retry_interval = values.whole('gpu_setup_dry_run_retry_interval_s')
        retry_timeout = values.whole('gpu_setup_dry_run_retry_timeout_s')
        simulation_access_denied = False

        def verify_scaler_identity(api: AwsCli) -> None:
            reply = api.call('get-caller-identity', service='sts')
            if reply.get('Arn') != scaler_arn:
                raise ScalerIdentityMismatch

        def describe_instances(api: AwsCli) -> None:
            reply = api.call('describe-instances', '--filters', *gpu_size_trial.GPU_SPOT_FILTERS)
            if reply.get('NextToken'):
                raise ValueError('The GPU Spot instance list is incomplete')
            for reservation in ledger.rows(reply, 'Reservations'):
                for instance in ledger.rows(reservation, 'Instances'):
                    tags = {row['Key']: row['Value'] for row in
                            ledger.rows({'Tags': instance.get('Tags', [])}, 'Tags')}
                    if (tags.get('GateDeployment') == deployment_id and tags.get('Workload') == 'cloud-claude-gate'
                            and tags.get('GpuSizeTrial')):
                        termination_targets.append(ledger.text(instance, 'InstanceId'))

        def describe_offerings(api: AwsCli) -> None:
            reply = api.call('describe-instance-type-offerings', '--location-type', 'availability-zone',
                             '--filters', 'Name=instance-type,Values=' + ','.join(types))
            for row in ledger.rows(reply, 'InstanceTypeOfferings'):
                offered_zones.setdefault(ledger.text(row, 'InstanceType'), set()).add(ledger.text(row, 'Location'))

        def launch_probe(api: AwsCli, size: str, deadline: float) -> ScalerProbePassed | ScalerProbeUnverified:
            zones = offered_zones.get(size, set())
            subnet = next((row for row in subnets if ledger.text(row, 'zone') in zones), None)
            if subnet is None:
                return ScalerProbeUnverified(gate_probe.ProbeReason.NO_OFFERED_SUBNET)
            launch = gpu_size_trial.GpuSpotLaunch(deployment_id, nonce, f'{nonce}-{size}', size, caps[size],
                now + 60 * values.whole('hana_gpu_lifetime_minutes'), values.whole('gpu_size_trial_root_gib'),
                '#!/bin/sh\nexit 0\n')
            arguments = json.dumps(launch.arguments(home, subnet, settings.root_device_name, spending))
            remaining = deadline - time.monotonic()
            timeout = min(api.timeout_s, remaining) if remaining > 0 else api.timeout_s
            while True:
                try:
                    api.ec2_dry_run('run-instances', '--cli-input-json', arguments, timeout_s=timeout)
                    return ScalerProbePassed()
                except AwsUnavailable as error:
                    code = aws_error_code(error, operation='RunInstances', allow_status=True)
                    if code not in PROBE_DENIED_CODES or deadline - time.monotonic() <= retry_interval:
                        raise
                    print(f'{label}: run-instances {size}: AWS does not allow it yet. '
                          + f'A new permission can need a minute. Next try in {retry_interval} s.', flush=True)
                    self.pause(retry_interval)
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        raise
                    timeout = min(api.timeout_s, remaining)

        def simulate_termination(region: str) -> ScalerProbePassed | ScalerProbeUnverified:
            nonlocal simulation_access_denied
            action = 'ec2:TerminateInstances'
            instance_arn = f'arn:{partition}:ec2:{region}:{account_id}:instance/i-00000000000000000'
            context = [{'ContextKeyName': key, 'ContextKeyType': 'string', 'ContextKeyValues': [value]}
                       for key, value in (('ec2:ResourceTag/GateDeployment', deployment_id),
                                          ('ec2:ResourceTag/Workload', 'cloud-claude-gate'),
                                          ('aws:RequestedRegion', region))]
            try:
                reply = admin_api.call('simulate-principal-policy', '--policy-source-arn', scaler_arn,
                    '--action-names', action, '--resource-arns', instance_arn,
                    '--context-entries', json.dumps(context), '--no-paginate', service='iam')
            except AwsUnavailable as error:
                if aws_error_code(error, operation='SimulatePrincipalPolicy', allow_status=True) not in PROBE_DENIED_CODES:
                    raise
                simulation_access_denied = True
                return ScalerProbeUnverified(gate_probe.ProbeReason.SIMULATOR_ACCESS_DENIED)
            incomplete = 'The termination simulation result is incomplete'
            results = ledger.rows(reply, 'EvaluationResults')
            if reply.get('IsTruncated') or len(results) != 1 or results[0].get('EvalActionName') != action:
                raise ValueError(incomplete)
            result = results[0]
            decision_key = 'EvalDecision'
            if 'ResourceSpecificResults' in result:
                matches = [row for row in ledger.rows(result, 'ResourceSpecificResults')
                           if row.get('EvalResourceName') == instance_arn]
                if len(matches) != 1:
                    raise ValueError(incomplete)
                result = matches[0]
                decision_key = 'EvalResourceDecision'
            elif result.get('EvalResourceName') != instance_arn:
                raise ValueError(incomplete)
            decision = result.get(decision_key)
            if decision in ('implicitDeny', 'explicitDeny'):
                raise TerminationGrantDenied('The simulator denied termination for the scaler')
            if decision != 'allowed' or result.get('MissingContextValues'):
                raise ValueError(incomplete)
            return ScalerProbePassed()

        def list_result_probe(api: AwsCli) -> None:
            if not gpu_size_trial.gpu_object_exists(api, bucket, key):
                raise ValueError('The probe object does not appear in the list')

        def probe_multipart(api: AwsCli) -> None:
            location = ('--bucket', bucket, '--key', input_key)
            reply = api.call('create-multipart-upload', *location, service='s3api')
            _ = api.call('abort-multipart-upload', *location, '--upload-id', ledger.text(reply, 'UploadId'), service='s3api')

        def account_charges(api: AwsCli) -> None:
            ledger.CostLedger(self.directory).probe_charges(
                self.settings_path, self.clock,
                lambda start, end, now, fee: fetch_account_charges(api, start, end, now, fee))

        def probes() -> Iterable[ScalerProbe]:
            regional = gate_probe.RegionalCheck
            name = gate_probe.RegionalCheckName
            yield ScalerProbe(regional(name.INSTANCES, api.region), describe_instances)
            if types:
                yield ScalerProbe(regional(name.OFFERINGS, api.region), describe_offerings)
                yield ScalerProbe(regional(name.SPOT_PRICES, api.region), lambda api: api.call('describe-spot-price-history',
                    '--instance-types', *types, '--product-descriptions', 'Linux/UNIX', '--start-time', started))
            yield ScalerProbe(regional(name.SPOT_QUOTA, api.region), lambda api: spot_quota(api, 'L-3819A6DF'))
            yield ScalerProbe(gate_probe.AccountCheck(gate_probe.AccountCheckName.ACCOUNT_CHARGES), account_charges)
            deadline = time.monotonic() + retry_timeout
            for size in types:
                yield ScalerProbe(gate_probe.GpuLaunchCheck(api.region, size),
                                  lambda api, size=size: launch_probe(api, size, deadline), gate_probe.ProbeReason.DRY_RUN)
            if termination_targets:
                yield ScalerProbe(regional(name.TERMINATE, api.region), lambda api: api.ec2_dry_run(
                    'terminate-instances', '--instance-ids', termination_targets[0]), gate_probe.ProbeReason.DRY_RUN)
            for row in regions:
                region = ledger.text(row, 'region')
                if region in candidates and row.get('subnets'):
                    yield ScalerProbe(regional(name.TERMINATION_SIMULATION, region),
                                      lambda _api, region=region: simulate_termination(region),
                                      gate_probe.ProbeReason.IAM_SIMULATION)
            yield ScalerProbe(gate_probe.AccountCheck(gate_probe.AccountCheckName.CREDENTIAL_EXPORT),
                              gpu_size_trial.gpu_signing_key)
            yield ScalerProbe(regional(name.PUT_RESULT, api.region), lambda api: put_probe_object(api, bucket, key, content))
            yield ScalerProbe(regional(name.LIST_RESULT, api.region), list_result_probe)
            yield ScalerProbe(regional(name.GET_RESULT, api.region), lambda api: get_probe_object(api, bucket, key, content))
            yield ScalerProbe(regional(name.PUT_INPUT, api.region),
                              lambda api: put_probe_object(api, bucket, input_key, content))
            yield ScalerProbe(regional(name.GET_INPUT, api.region),
                              lambda api: get_probe_object(api, bucket, input_key, content))
            yield ScalerProbe(regional(name.MULTIPART_INPUT, api.region), probe_multipart)

        caller = gate_probe.AccountCheck(gate_probe.AccountCheckName.CALLER_IDENTITY)
        identity = run_scaler_probes(label, api, (ScalerProbe(caller, verify_scaler_identity),), show_codes=True)
        checks, failed = identity.checks, identity.failures
        if not failed:
            run = run_scaler_probes(label, api, probes(), show_codes=True)
            checks += run.checks
            failed = run.failures
        if failed:
            self._remember_gate_failure(failed[0].report)
        if simulation_access_denied:
            print('gate-setup: The administrator cannot call iam:SimulatePrincipalPolicy.', flush=True)
        if identity.checks[0].reason is not gate_probe.ProbeReason.SCALER_IDENTITY_MISMATCH:
            for next_step in dict.fromkeys(failure.next_step() for failure in failed):
                print(f'gate-setup: {next_step}', flush=True)
        gate_probe.save_record(self.directory, gate_probe.GateProbeRecord(
            deployment_id, datetime.fromtimestamp(self.clock(), UTC), checks))
        return not failed

    def _fill_prices(self) -> None:
        """Read Spot prices and quotas once the stack allows it; the hourly refresh continues."""
        configuration = conf.read(self.settings_path)
        attempts = configuration.whole('deploy_price_fill_attempts')
        for attempt in range(1, attempts + 1):
            try:
                # The user sees the reasons here; the hourly refresh sends the alert if they remain.
                status = read_price_snapshot(self.settings_path, self.directory, execute=self.execute,
                                             clock=self.clock, notify=lambda _key, _push, _timeout: False, force=True)
            except (OSError, ValueError) as error:
                print(f'cloud-gate: the Spot price read did not run: {type(error).__name__}: '
                      + admin_secrets.redact(str(error)), flush=True)
                break
            if status == 0:
                print('cloud-gate: Spot prices and quotas read', flush=True)
                return
            if attempt < attempts:
                self.pause(configuration.number('deploy_price_fill_pause_s'))
        print('cloud-gate: the Spot price read failed for the regions above. '
              + 'The hourly refresh tries again.', flush=True)

    def retire_gate_regions(self, *, approve_destroy: bool = False) -> None:
        lock = self._require_account_stack('retire-gate-regions') if approve_destroy else nullcontext()
        with lock:
            config = conf.read(self.settings_path)
            retirement = gate_retirement.GateRetirement.read(self.directory, config.text('region'))
            print('Retire gate regions: ' + (', '.join(retirement.regions) or 'none'), flush=True)
            if not retirement.regions:
                return
            if not approve_destroy:
                print('Run deploy.py retire-gate-regions --approve-destroy to delete these regional stacks.')
                return
            self._check_credentials()
            settings = read_deployment_settings(self.settings_path)
            home_stack_id = ledger.text(deployment_record(self.directory), 'stack_id')
            retirement.run(self._api(settings), settings.stack_name, home_stack_id, region_gate_template(),
                           config.whole('stack_wait_timeout_s'))

    def down(self, *, approve_destroy: bool = False) -> bool:
        if not approve_destroy:
            print(teardown.DRY_RUN)
            print('down would empty and delete the regional GPU input buckets.')
            return True
        with self._require_account_stack('down'):
            self._check_credentials()
            settings = read_deployment_settings(self.settings_path)
            with step('down', 'removing local and cloud resources', self.settings_path):
                removal = teardown.TargetRemoval(self.settings_path, self.directory, self.output, self.admin,
                    self._api(settings), self.execute, tailnet=box.tailnet_request, clock=self.clock,
                    image_removal=self.image_removal)
                if not removal.run():
                    return False
                try:
                    with control_lock(self.directory / 'gpu-size-trial' / 'uploads'):
                        remove_gpu_input_buckets(removal.api, removal.identity)
                except (OSError, ValueError, AwsUnavailable, subprocess.SubprocessError) as error:
                    print('regional GPU buckets: refused: ' + self.admin.redact(str(error)))
                    return False
                return True


def remove_gpu_input_buckets(api: AwsCli, identity: teardown.RemovalIdentity) -> None:
    from scripts.aws_target.gpu_size_trial import gpu_bucket_prefix, is_gpu_bucket_region

    prefix = gpu_bucket_prefix(identity.deployment_id)
    reply = api.call('list-buckets', '--prefix', prefix, service='s3api')
    refused: list[str] = []
    for row in ledger.rows(reply, 'Buckets'):
        bucket = ledger.text(row, 'Name')
        if not bucket.startswith(prefix):
            continue
        region = bucket.removeprefix(prefix)
        if region == identity.region or not is_gpu_bucket_region(region):
            continue
        target = api.in_region(region)
        location = ('--bucket', bucket, '--expected-bucket-owner', identity.account_id)
        try:
            if row.get('BucketRegion', region) != region:
                raise ValueError('The bucket is in a different region')
            tags = target.call('get-bucket-tagging', *location, service='s3api')
            ownership = {ledger.text(tag, 'Key'): tag.get('Value') for tag in ledger.rows(tags, 'TagSet')}
            if ownership.get('GateDeployment') != identity.deployment_id or ownership.get('Workload') != 'cloud-claude-gate':
                raise ValueError('The bucket has incorrect ownership tags')
            uploads = target.call('list-multipart-uploads', *location, service='s3api')
            for upload in ledger.rows({'Uploads': uploads.get('Uploads', [])}, 'Uploads'):
                _ = target.call('abort-multipart-upload', *location, '--key', ledger.text(upload, 'Key'),
                                '--upload-id', ledger.text(upload, 'UploadId'), service='s3api')
            teardown.empty_gate_bucket(target, bucket, deployment=identity.deployment_id, account_id=identity.account_id)
            _ = target.call('delete-bucket', *location, service='s3api')
        except (OSError, ValueError, AwsUnavailable, subprocess.SubprocessError) as error:
            if not isinstance(error, AwsUnavailable) or aws_error_code(error) != 'NoSuchBucket':
                refused.append(f'{bucket}: {error}')
        else:
            print(f'removed: regional GPU bucket {bucket}')
    if refused:
        raise ValueError('\n'.join(refused))


def cpu_gate_image_available(api: AwsCli, image: str) -> bool:
    try:
        copies = ledger.rows(api.call('describe-images', '--image-ids', image, '--owners', 'self'), 'Images')
    except AwsUnavailable as error:
        if aws_error_code(error, operation='DescribeImages') != 'InvalidAMIID.NotFound':
            raise
        return False
    return any(copy.get('ImageId') == image and copy.get('State') == 'available' for copy in copies)


def print_cpu_gate_images(regions: tuple[str, ...], statuses: Mapping[str, str | None], *, absent_reason: str = '') -> None:
    available = 0
    for region in regions:
        reason = statuses.get(region, absent_reason or NO_CPU_GATE_REGISTRATION)
        if reason is None:
            print(f'CPU gate image: {region}: unknown')
        elif reason:
            print(f'CPU gate image: {region}: none ({reason})')
        else:
            available += 1
            print(f'CPU gate image: {region}: available')
    print(f'CPU gate images: {available} of {len(regions)} regions', flush=True)


def allow_cpu_gate_images(parameters: dict[str, str], partition: str, images: dict[str, str]) -> None:
    if images:
        arns = (f'arn:{partition}:ec2:{region}::image/{image}' for region, image in images.items())
        parameters['GateRegionImages'] = ','.join(filter(None, (parameters['GateRegionImages'], *arns)))


def _gate_spot_candidate_regions(values: conf.ConfigRead) -> tuple[str, ...]:
    return tuple(dict.fromkeys(values.words('spot_candidate_regions')))


def _gate_image_read_regions(candidates: tuple[str, ...]) -> str:
    return ','.join(region for region in candidates if REGION_NAME.fullmatch(region))


def gate_parameters(settings: DeploymentSettings, values: conf.ConfigRead, partition: str, account: str,
                    deployment_id: str, networks: list[RegionalNetwork], gpu_types: list[str]) -> dict[str, str]:
    from scripts.aws_target.gpu_size_trial import GPU_TRIAL_REQUEST_PREFIX, gpu_bucket_prefix, is_gpu_bucket_region

    bucket_prefix = gpu_bucket_prefix(deployment_id)
    arn_prefix = f'arn:{partition}:s3:::{bucket_prefix}'
    candidates = _gate_spot_candidate_regions(values)
    bucket_arns = [arn_prefix + region for region in candidates
                   if is_gpu_bucket_region(region) and len(bucket_prefix + region) <= 63]
    # S3 cannot create a bucket with a trailing hyphen.
    bucket_arns = bucket_arns or [arn_prefix]
    return {
        'EnableGates': 'true', 'GateImage': settings.ami_id,
        'GateVpcs': ','.join([f'arn:{partition}:ec2:{settings.region}:{account}:vpc/{settings.vpc_id}',
                              *(f'arn:{partition}:ec2:{network.region}:{account}:vpc/{network.vpc}' for network in networks)]),
        'GateRegionImages': ','.join(f'arn:{partition}:ec2:{network.region}::image/{network.image}' for network in networks),
        'GateImageReadRegions': _gate_image_read_regions(candidates),
        'GateInstanceTypes': ','.join(machines.grant_types(machines.DeploymentGrant.STANDARD, values)),
        'GateGpuInstanceTypes': ','.join(gpu_types),
        'GateGpuBucketArns': ','.join(bucket_arns),
        'GateGpuInputArns': ','.join(arn + '/' + GPU_TRIAL_REQUEST_PREFIX + '*' for arn in bucket_arns),
        'GateGpuCreationArn': arn_prefix + '${aws:RequestedRegion}',
        'GateRootGiB': str(values.whole('root_gib')),
        'GateSpotMaxPrice': str(gate_spot_policy(values).cap),
        'GateArtifactDays': str(values.whole('artifact_days')), 'GateLogDays': str(values.whole('log_days')),
        'GateExpiryMinutes': str(values.whole('expiry_schedule_minutes')),
        'GateExpiryTimeout': str(values.whole('expiry_timeout_s')),
        'GateExpiryMemory': str(values.whole('expiry_memory_mib')),
    }


def gate_update_values(stack: dict[str, object], parameters: dict[str, str],
                       definitions: Mapping[str, object]) -> list[dict[str, object]]:
    # Preserve the values of parameters that the template still uses.
    changes: list[dict[str, object]] = [
        {'ParameterKey': key, 'UsePreviousValue': True}
        for row in ledger.rows(stack, 'Parameters')
        if (key := ledger.text(row, 'ParameterKey')) not in parameters and key in definitions
    ]
    changes.extend({'ParameterKey': key, 'ParameterValue': value} for key, value in parameters.items())
    return changes


def region_gate_template() -> dict[str, object]:
    """Reuse the home gate bodies without regional copies of global resources."""
    source = ledger.mapping(cast(object, json.loads(TEMPLATE.read_text())))
    # No scaler policy: the scaler user may hold 10 managed policies, and the budget block needs one of them.
    names = ('GateSecurityGroup', 'GateLaunchTemplate', 'GateExpiryRole',
             'GateExpiryFunction', 'GateExpiryLog', 'GateExpirySchedule', 'GateExpiryPermission')
    resources = ledger.mapping(source['Resources'])
    def rewrite(value: object) -> object:
        if isinstance(value, str):
            # IAM role, Lambda and schedule names allow 64 characters; the shorter expiry prefix fits a 19-character region.
            return (value.replace('cloud-claude-gate-${DeploymentId}-expiry', 'gate-${DeploymentId}-${AWS::Region}-expiry')
                    .replace('cloud-claude-gate-${DeploymentId}', 'cloud-gate-${DeploymentId}-${AWS::Region}'))
        if isinstance(value, list):
            return [rewrite(item) for item in cast(list[object], value)]
        if isinstance(value, dict):
            row = ledger.mapping(cast(object, value))
            if row.get('Fn::GetAtt') == ['GateProfile', 'Arn']:
                return {'Ref': 'HomeGateProfileArn'}
            if row.get('Fn::GetAtt') == ['GateRole', 'Arn']:
                return {'Ref': 'HomeGateRoleArn'}
            if row.get('Ref') == 'ScalerUser':
                return {'Ref': 'ScalerUserName'}
            return {key: rewrite(item) for key, item in row.items() if not (key == 'Condition' and item == 'Gates')}
        return value
    regional = {name: rewrite(resources[name]) for name in names}
    outputs = {key: rewrite(value) for key, value in ledger.mapping(source['Outputs']).items()
               if key in ('GateLaunchTemplate', 'GateLaunchVersion', 'GateSecurityGroup')}
    parameters = ledger.mapping(source['Parameters'])
    used = referenced_names([regional, outputs, ledger.mapping(source['Conditions'])['GateEveryMinute']])
    definitions: dict[str, object] = {key: parameters[key] for key in parameters if key in used}
    definitions.update({key: {'Type': 'String'} for key in ('HomeGateProfileArn', 'HomeGateRoleArn', 'ScalerUserName') if key in used})
    return {'AWSTemplateFormatVersion': '2010-09-09', 'Parameters': definitions,
            'Conditions': {'GateEveryMinute': ledger.mapping(source['Conditions'])['GateEveryMinute']},
            'Resources': regional, 'Outputs': outputs}


def referenced_names(value: object) -> set[str]:
    """The names that Ref and Fn::Sub in a template part refer to."""
    if isinstance(value, str):
        return {found.group(1) for found in re.finditer(r'\$\{([A-Za-z0-9]+)', value)}
    if isinstance(value, list):
        return set[str]().union(*(referenced_names(item) for item in cast(list[object], value)))
    if isinstance(value, dict):
        row = ledger.mapping(cast(object, value))
        reference = row.get('Ref')
        names = {reference} if isinstance(reference, str) else set[str]()
        return names.union(*(referenced_names(item) for item in row.values()))
    return set[str]()


def failed_stack_events(api: AwsCli, stack: str, started: float) -> list[str]:
    """One line for each resource event of the stack that failed at or after started."""
    try:
        events = api.call('describe-stack-events', '--stack-name', stack, service='cloudformation')
        lines: list[str] = []
        for event in ledger.rows(events, 'StackEvents'):
            stamp = datetime.fromisoformat(ledger.text(event, 'Timestamp').replace('Z', '+00:00')).timestamp()
            status = ledger.text(event, 'ResourceStatus')
            if stamp >= started and status.endswith('_FAILED'):
                lines.append(f"{ledger.text(event, 'LogicalResourceId')} ({ledger.text(event, 'ResourceType')}): "
                             + f"{status}: {event.get('ResourceStatusReason', '')}")
        return lines
    except (ValueError, OSError, AwsUnavailable, subprocess.SubprocessError):
        return ['stack events are unavailable']


def describe_regional_stack(api: AwsCli, stack: str) -> dict[str, object]:
    """Read the stack status and outputs. Return an empty record for a missing stack."""
    try:
        stacks = ledger.rows(api.call('describe-stacks', '--stack-name', stack, service='cloudformation'), 'Stacks')
    except AwsUnavailable as error:
        if 'does not exist' in str(error):
            return {}
        raise
    return stacks[0] if stacks else {}


def gate_subnets(api: AwsCli, vpc: str) -> list[dict[str, object]]:
    """Choose one public subnet in each available zone."""
    tables = ledger.rows(api.call('describe-route-tables', '--filters', 'Name=vpc-id,Values=' + vpc), 'RouteTables')
    main: dict[str, object] = {'Routes': []}
    assigned: dict[str, dict[str, object]] = {}
    for table in tables:
        for association in ledger.rows(table, 'Associations'):
            if association.get('Main') is True:
                main = table
            if association.get('SubnetId'):
                assigned[ledger.text(association, 'SubnetId')] = table
    zones: dict[str, dict[str, object]] = {}
    reply = api.call('describe-subnets', '--filters', 'Name=vpc-id,Values=' + vpc)
    for subnet in sorted(ledger.rows(reply, 'Subnets'), key=lambda row: ledger.text(row, 'SubnetId')):
        table = assigned.get(ledger.text(subnet, 'SubnetId'), main)
        public = any(route.get('DestinationCidrBlock') == '0.0.0.0/0' and route.get('State') == 'active'
                     and str(route.get('GatewayId', '')).startswith('igw-') for route in ledger.rows(table, 'Routes'))
        if public and subnet.get('State') == 'available':
            zone = ledger.text(subnet, 'AvailabilityZone')
            _ = zones.setdefault(zone, {'zone': zone, 'id': ledger.text(subnet, 'SubnetId')})
    if not zones:
        raise DeploymentRefused('The gate VPC has no available public subnet')
    return [zones[zone] for zone in sorted(zones)]


class DeploymentArguments(argparse.Namespace):
    def __init__(self) -> None:
        super().__init__()
        self.command: str = ''
        self.workload: str = 'rust'
        self.settings: Path = conf.path('aws_target')
        self.directory: Path = target_config.ssh_target_state_directory('aws')
        self.output: Path = Path.home() / '.local/state/aws-build/deployment'
        self.approve_resources: bool = False
        self.approve_destroy: bool = False
        self.approve_release: bool = False
        self.plan: bool = False
        self.dry_run: bool = False
        self.check: bool = False
        self.trial_action: str | None = None
        self.trial_folder: Path = Path()
        self.image: Path | None = None
        self.image_removal_list: Path | None = None
        self.trial_instance_type: list[str] = []
        self.trial_instance_types_only: bool = False


def run_setup_plan(args: DeploymentArguments) -> int:
    try:
        if (args.command != 'up' or args.workload != 'gates'
                or args.trial_action or args.approve_resources or args.approve_destroy):
            raise DeploymentRefused('Use --plan with up --workload gates without approval flags.')
        plan = plan_run.PlanRun(plan_identity.plan_credentials, execute_command, time.sleep)
        subject = Deployment(args.settings, args.directory, args.output, execute=execute_command, mode=plan)
        subject.gate_plan()
    except KeyboardInterrupt:
        print('plan run: refused: interrupted', flush=True)
        return 1
    except (KeyError, OSError, TypeError, ValueError, AwsUnavailable, subprocess.SubprocessError) as error:
        print('plan run: refused: ' + plan_run.safe_reason(error), flush=True)
        return 1
    print('plan run: pass', flush=True)
    return 0


def _refresh_image_page(args: DeploymentArguments) -> None:
    if (args.settings == conf.path('aws_target') and args.directory == target_config.ssh_target_state_directory('aws')):
        from scripts.lib import main_publish

        started = main_publish.reader_start_notice('aws-page')
        if not started.started:
            print(started.notice, file=sys.stderr)


def _deployment(args: DeploymentArguments) -> Deployment:
    names: frozenset[str] | None = None
    if args.image_removal_list is not None:
        try:
            lines = args.image_removal_list.read_text(encoding='utf-8').splitlines()
        except (OSError, UnicodeError) as error:
            raise DeploymentRefused(f'{teardown.IMAGE_REMOVAL_OPTION}: {error}') from error
        names = frozenset(name for line in lines if (name := line.strip()))
    return Deployment(args.settings, args.directory, args.output, image_removal=names)


def _gate_command(args: DeploymentArguments) -> int:
    deploy: Deployment | None = None
    code = 1
    try:
        deploy = _deployment(args)
        os.environ['AWS_SHARED_CREDENTIALS_FILE'] = str(admin_secrets.credentials_file())
        if args.trial_instance_types_only:
            deploy.gate_trial_types(args.trial_instance_type, approve_resources=args.approve_resources)
            passed = True
        else:
            passed = deploy.gate_up(approve_resources=args.approve_resources)
            if args.approve_resources:
                _refresh_image_page(args)
        code = 0 if passed else 1
        cause = deploy.gate_failure
    except KeyboardInterrupt:
        code = 130
        cause = 'interrupted'
    except Exception as error:
        message = str(error) or type(error).__name__
        diagnostic = deploy.admin.redact(message) if deploy else admin_secrets.redact(message)
        print('aws_deploy: ' + diagnostic, file=sys.stderr)
        cause = (deploy.gate_failure if deploy else '') or diagnostic
        code = 1
    finally:
        if deploy and not args.trial_instance_types_only:
            deploy.report_gate_source(passed=code == 0)
    if code == 0:
        print('Deploy passed.', flush=True)
        return 0
    reason = admin_secrets.redact(cause).strip().splitlines()
    first = reason[0].rstrip('. ') if reason else 'gate setup failed'
    print(f'Deploy failed: {first}. Exit code {code}.', flush=True)
    return code


def main() -> int:
    if sys.argv[1:2] == ['aws-trial']:
        from scripts.aws_target import aws_trial
        os.environ['AWS_SHARED_CREDENTIALS_FILE'] = str(admin_secrets.credentials_file())
        settings_path = conf.path('aws_target')
        with step('aws-trial', 'running the trial', settings_path):
            return aws_trial.main(sys.argv[2:], settings_path, target_config.ssh_target_state_directory('aws'))
    parser = argparse.ArgumentParser(description=__doc__, epilog=aws_test_identity.CONSOLE_SETUP)
    _ = parser.add_argument('command', choices=('gpu-size-trial', 'secrets', 'up', 'down', 'retire-gate-regions', 'remove-images', 'prices', 'quota-request', 'quota-status', 'probe-status', 'use-public-clone', 'prepare', 'gate-image', 'apply', 'plan-identity', 'test-identity', 'cloudtrail-export', 'remove-hana-snapshots'),
                            help='Use quota-status to read Spot quotas with the plan key. Use quota-request to request increases with the admin key.')
    _ = parser.add_argument('trial_action', nargs='?', choices=('run',))
    _ = parser.add_argument('--trial-folder', type=Path)
    _ = parser.add_argument('--trial-instance-type', action='append', default=[],
                            help='Allow this extra CPU type. Repeat to allow both trial types.')
    _ = parser.add_argument('--trial-instance-types-only', action='store_true',
                            help='Change only the CPU trial types. Omit the types to remove both temporary permissions.')
    _ = parser.add_argument('--image', type=Path)
    _ = parser.add_argument(teardown.IMAGE_REMOVAL_OPTION, type=Path,
                            help='Read approved image names from a file with one name per line.')
    _ = parser.add_argument('--workload', choices=('gates', 'plan-identity'), default='gates')
    _ = parser.add_argument('--settings', type=Path)
    _ = parser.add_argument('--directory', type=Path)
    _ = parser.add_argument('--output', type=Path)
    _ = parser.add_argument('--approve-resources', action='store_true',
                            help='Approve resource changes. Gate setup, gate-image, and apply take the account stack lock first.')
    _ = parser.add_argument('--approve-destroy', action='store_true',
                            help='Approve deletion. down, remove-images, and retire-gate-regions take the account stack lock. '
                                 + 'remove-hana-snapshots checks image references and deletes without that lock.')
    _ = parser.add_argument('--plan', action='store_true',
                            help='Take the account stack lock and check setup with the AWS plan identity.')
    _ = parser.add_argument('--check', action='store_true', help='Verify the saved plan or test identity without a prompt.')
    _ = parser.add_argument('--dry-run', action='store_true', help='Print the CloudTrail export plan without making AWS calls.')
    args = parser.parse_args(namespace=DeploymentArguments())
    gate_up = args.command == 'up' and args.workload != 'plan-identity' and not args.plan

    def refuse(reason: str) -> None:
        try:
            parser.error(reason)
        except SystemExit as error:
            if gate_up:
                print(f'Deploy failed: {reason} Exit code {error.code}.', flush=True)
            raise

    if args.trial_instance_type and not args.trial_instance_types_only:
        refuse('Use --trial-instance-type with --trial-instance-types-only.')
    if args.trial_instance_types_only and (args.command != 'up' or args.workload != 'gates' or args.plan):
        refuse('Use --trial-instance-types-only with up --workload gates.')
    if args.dry_run and args.command != 'cloudtrail-export':
        refuse('Use --dry-run with cloudtrail-export.')
    if args.command == 'test-identity':
        if args.plan:
            refuse('Use test-identity without --plan.')
        return aws_test_identity.command(args.settings, check=args.check)
    if args.check:
        if args.command != 'plan-identity' or args.plan:
            refuse('Use --check with plan-identity or test-identity.')
        return plan_identity.command_check(args.settings)
    if args.plan:
        return run_setup_plan(args)
    if args.command == 'probe-status':
        gate_probe.print_status(args.directory, now=datetime.now(UTC))
        return 0
    if gate_up:
        return _gate_command(args)
    try:
        deploy = _deployment(args)
    except DeploymentRefused as error:
        print(f'aws_deploy: {error}', file=sys.stderr)
        return 1
    try:
        if args.workload == 'plan-identity' and args.command != 'down':
            raise DeploymentRefused('Use --workload plan-identity only with down.')
        if args.command == 'plan-identity' or args.workload == 'plan-identity':
            if args.command == 'plan-identity':
                plan_identity.command_create(args.settings, approve_resources=args.approve_resources)
            else:
                plan_identity.command_down(args.settings, approve_destroy=args.approve_destroy)
            return 0
        if args.command == 'use-public-clone':
            return 0 if deploy.use_public_clone() else 1
        if args.command == 'quota-status':
            try:
                return 0 if deploy.quota_status() else 1
            except plan_identity.PlanIdentityRefused as error:
                print('quota-status: ' + plan_run.safe_reason(error), file=sys.stderr)
                return 1
        if args.command == 'cloudtrail-export':
            deploy.cloudtrail_export(dry_run=args.dry_run)
            return 0
        os.environ['AWS_SHARED_CREDENTIALS_FILE'] = str(admin_secrets.credentials_file())
        if args.command == 'gpu-size-trial':
            if args.trial_action != 'run' or args.trial_folder == Path():
                raise DeploymentRefused('Use gpu-size-trial run --trial-folder DIR --approve-resources')
            return 0 if deploy.gpu_size_trial(args.trial_folder, approve_resources=args.approve_resources) else 1
        if args.command == 'secrets':
            with step('secrets', 'saving encrypted credentials', args.settings):
                admin_secrets.configure(args.settings)
        elif args.command == 'down':
            return 0 if deploy.down(approve_destroy=args.approve_destroy) else 1
        elif args.command == 'retire-gate-regions':
            deploy.retire_gate_regions(approve_destroy=args.approve_destroy)
        elif args.command == 'remove-images':
            return 0 if deploy.remove_images(approve_destroy=args.approve_destroy) else 1
        elif args.command == 'prices':
            deploy.prices()
        elif args.command == 'remove-hana-snapshots':
            deploy.remove_hana_snapshots(approve_destroy=args.approve_destroy)
        elif args.command == 'quota-request':
            return 0 if deploy.quota_request() else 1
        elif args.command == 'gate-image':
            if args.image is None:
                raise DeploymentRefused('Use gate-image --image RESULT [--approve-resources]')
            if deploy.cpu_gate_image(args.image, approve_resources=args.approve_resources):
                _refresh_image_page(args)
                return 0
            return 1
        elif args.command == 'prepare':
            prepared = deploy.prepare()
            print(json.dumps({'at': prepared.at, 'fingerprint': prepared.fingerprint, 'output': str(args.output)}))
        elif args.command == 'apply':
            print(json.dumps(deploy.apply(approve_resources=args.approve_resources), sort_keys=True))
        return 0
    except (OSError, ValueError, AwsUnavailable, subprocess.SubprocessError) as error:
        print('aws_deploy: ' + deploy.admin.redact(str(error)), file=sys.stderr)
        return 1


if __name__ == '__main__':
    raise SystemExit(main())
