"""Prepare local GPU trials and run their scaler service."""
from __future__ import annotations
try:
    with open(__file__[:__file__.rfind("/") + 1] + "../lib/package_root.py") as _package_root: exec(_package_root.read(), {"__file__": _package_root.name})
except FileNotFoundError:
    pass

import argparse
import ast
import base64
from importlib import import_module
from collections.abc import Callable, Generator, Mapping, Sequence
from concurrent.futures import CancelledError, FIRST_EXCEPTION, Future, ThreadPoolExecutor, wait
from contextlib import contextmanager, ExitStack, redirect_stdout, suppress
from dataclasses import asdict, dataclass, field, replace
from datetime import UTC, date, datetime, time as local_time, timedelta
from decimal import Decimal
from email.utils import parsedate_to_datetime
from enum import Enum
import fcntl
from functools import cache, partial
import hashlib
import hmac
from io import BytesIO, StringIO
import json
import math
import os
from pathlib import Path
import re
import shlex
import shutil
import signal
import stat
import subprocess
import sys
import tarfile
from tempfile import TemporaryDirectory
from threading import current_thread, Event, Lock, main_thread, Thread
import time
import tokenize
import tomllib
from types import CodeType, FrameType, FunctionType
from typing import BinaryIO, cast, final, Literal, Never, Protocol, TypedDict, Unpack
from urllib.parse import quote
from uuid import uuid4
from xml.etree import ElementTree

from scripts.aws_target import config as aws_config
from scripts.aws_target.gpu_trial_records import (
    assigned_gpu_controller_lock, idle_gpu_worker, imported_module_code, open_regular_input,
    read_assigned_gpu_bookings, cleanup_receipt, gpu_attempt_id, gpu_box, gpu_claim_paths, gpu_execution_lock,
    host_trial_folder, mapping, online_gpu_attempt_id, read_json, string_list, trial_lock_directory,
    CLOSURE_CACHE,
)
from scripts.aws_target.s3_presign import GpuAwsTimeout as GpuAwsTimeout
from scripts.aws_target import cloud_gate, cloud_gate_run, gpu_trial_records, key_refusal, ledger, machines, run_cost, s3_presign
from scripts.aws_target.aws_cli import AwsExecutor, aws_error_code, execute_command
from scripts.aws_target.aws_target import AwsCli, AwsUnavailable, control_lock, largest_gate_vcpus, spot_quota
from scripts.aws_target.config import SpendingSettings, gate_deployment, money, read_settings, trial_spot_policy
from scripts.aws_target.daily_limit import (COUNTED_IN_DAILY_LIMIT, OUTSIDE_DAILY_LIMIT, DailyLimitScope, OutsideDailyLimit,
                                           daily_limit_scope)
from scripts.aws_target.gate_box import BOX_CURL_RETRY, MEMORY_USED_AWK
from scripts.aws_target.gpu_command_policy import PACKAGE_UNION, nextest_allows_empty, nextest_name_filters
from scripts.aws_target.hana_placement import HanaStepRefused, gpu_setup, read_execution_transport
from scripts.aws_target.gate_pin import REGION_FLAG, REGION_PIN, UNPINNED, PinValue, Pinned, saved_pin
from scripts.aws_target.quota_requests import GPU_SPOT_QUOTA, STANDARD_SPOT_QUOTA
from scripts.build_queue.admission_jobs import StepJob
from scripts.build_queue import admission_records, admission_wire, progress_profile, remote_use, step_estimator
from scripts.build_queue.admission_client import AdmissionHoldCheck
from scripts.build_queue.queue_place import QueuePlace, QueuePlaceRefused, RepositoryProgramRow, queue_place
from scripts.build_targets import target_config
from scripts.build_targets.execution_transport import HanaGpuNextestTransport
from scripts.buildlog import repository
from scripts.lib import build_folders, cancellation, conf, process_start, process_stop
from scripts.lib.atomic_file import sync_folder, write_text_atomic
from scripts.lib.process_group import check_process_group, send_process_group
from scripts.lib.process_group import _send_checked_group  # pyright: ignore[reportPrivateUsage]
from scripts.mac_test import claim_state
from scripts.production import gate
from scripts.production.gate_modules import GateRefused

from scripts.aws_target.controller_lock import ledger_writer

LEDGER_WRITER_PROTOCOL = 3


@dataclass(frozen=True)
class _GuestSourceUnavailable:
    """The worker could not read the guest source at import."""


def _read_guest_source(filename: str) -> str | _GuestSourceUnavailable:
    with suppress(OSError, SyntaxError, UnicodeError):
        with tokenize.open(filename) as source:
            return source.read()
    return _GuestSourceUnavailable()


_IMPORTED_GPU_CODE = imported_module_code()
_GPU_SOURCE = _read_guest_source(_IMPORTED_GPU_CODE.co_filename)
_RECORD_SOURCE = _read_guest_source(gpu_trial_records.IMPORTED_RECORD_CODE.co_filename)
_SIGNAL_SOURCE = _read_guest_source(check_process_group.__code__.co_filename)


ROOT = Path(__file__).resolve().parents[2]
SYSTEM_MODULE = ROOT / 'docs/plans/builds-aws/gpu-trial.nix'
WRAPPER = Path(__file__).with_name('gpu_trial_wrapper.py')
ARCHIVE_PROFILE = 'gpu-size-trial-archive'
NEXTEST_INFRASTRUCTURE_EXIT = 125
NEXTEST_LOG_TAIL_CHUNK_BYTES = 64 * 1024
GPU_PROGRESS_UPLOAD_TIMEOUT_SECONDS = 20
GPU_NEXTEST_COUNTER = re.compile(progress_profile.TEST_COUNTER.pattern.encode())
GPU_SIZE_SCAN_SECONDS = 3
GPU_SIZE_UPLOAD_SECONDS = 3
GPU_SIZE_REPORT_SECONDS = GPU_SIZE_SCAN_SECONDS + GPU_SIZE_UPLOAD_SECONDS + 1
HANA_ARCHIVE_NAME = 'hana-tests.tar.zst'
HANA_ARCHIVE = 'hana_archive'
HANA_ARCHIVE_RUN = 'hana_archive_run'
HANA_ARCHIVE_RUN_ARGUMENTS = ('--profile', 'ci', '-E', '(group(gpu) | group(gpu-render))')
ARCHIVE_RUN_RESULT_PREPARE_SECONDS = 5
ARCHIVE_RUN_SIGNAL_GRACE_SECONDS = 2
ARCHIVE_RUN_DEADLINE_EXIT = 124
ARCHIVE_RUN_DEADLINE_REASON = 'The Hana archive run reached its test deadline'
ARCHIVE_SINGLE_PUT_BYTES = 5_000_000_000
ARCHIVE_PART_BYTES = 128 * 1024**2
ARCHIVE_MULTIPART_STEP = 'archive multipart'
ARCHIVE_BUILD_REPORT = 'archive-build.json'
ARCHIVE_UPLOAD_INTERRUPTED = 'The archive upload did not finish'
PENDING_END_NOTICE = 'end of the machine requested, not yet confirmed'
SPOT_RECLAIMED_PREFIX = 'Spot reclaimed: '
EARLIER_GPU_BOOKING_OPEN = 'An earlier GPU trial booking remains open. Complete cleanup for that run, then retry.'
# Use the upper limits for expiry_schedule_minutes and expiry_timeout_s in cloud_gate.conf.
MAX_GATE_EXPIRY_INTERVAL_MINUTES = 60
MAX_GATE_EXPIRY_FUNCTION_SECONDS = 60
EVENTBRIDGE_DELIVERY_MARGIN_SECONDS = 60
# Lambda retries function errors twice, after delays of one and two minutes.
# https://docs.aws.amazon.com/lambda/latest/dg/invocation-async-error-handling.html
EXPIRY_RETRY_DELAYS_SECONDS = (60, 120)
HANA_EXPIRY_MARGIN_SECONDS = (
    MAX_GATE_EXPIRY_INTERVAL_MINUTES * 60
    + (1 + len(EXPIRY_RETRY_DELAYS_SECONDS)) * MAX_GATE_EXPIRY_FUNCTION_SECONDS
    + sum(EXPIRY_RETRY_DELAYS_SECONDS)
    + EVENTBRIDGE_DELIVERY_MARGIN_SECONDS
)
SPOT_QUOTA_REFUSALS = frozenset({'MaxSpotInstanceCountExceeded', 'VcpuLimitExceeded'})
HANA_VCPU_LOOKUP_REFUSAL = 'DefaultVCpusUnavailable'
HANA_OFFER_CHANGED = 'HanaOfferChanged'
HANA_REGIONAL_REFUSALS = SPOT_QUOTA_REFUSALS | {HANA_VCPU_LOOKUP_REFUSAL}
CAPACITY_REFUSALS = frozenset({'InsufficientInstanceCapacity'})
HANA_GPU_OFFER_REFUSALS = SPOT_QUOTA_REFUSALS | CAPACITY_REFUSALS
HANA_GPU_OFFER_CHANGES = {
    'QuotaChanged': 'The selected Hana GPU offer no longer fits the available Spot quota',
    'PriceChanged': 'The selected Hana GPU Spot price is unavailable or above the cap',
}
# Use EC2 errors that reject the request.
RUN_INSTANCES_REFUSALS = frozenset({
    'UnauthorizedOperation', 'AuthFailure', 'InvalidParameter', 'InvalidParameterValue',
    'InvalidParameterCombination', 'MissingParameter', 'Unsupported', 'InstanceLimitExceeded',
}) | HANA_GPU_OFFER_REFUSALS
PREPARED_INPUT_NAMES = frozenset(('hana-tests.tar.zst', 'closure.export', 'source.tar', 'cargo-home'))
HANA_STOP_REQUEST = 'stop-requested'
PREPARED_NAMES = PREPARED_INPUT_NAMES | {HANA_STOP_REQUEST, 'runtime.env', 'gpu-trial.nix', 'closure.json', 'request.json',
    'manifest.json', 'inventory.json', 'gpu_trial_wrapper.py', 'machines', 'prepare.log'}
RUN_INPUT_NAMES = ('hana-tests.tar.zst', 'closure.export', 'source.tar', 'payload.tar', 'cargo-home')
PUBLIC_NIX_CACHE = 'https://cache.nixos.org'
PUBLIC_NIX_KEY = 'cache.nixos.org-1:6NCHdD59X431o0gWypbMrAURkbJ16ZPMQFGspcDShjY='
NARINFO_CACHE = 'verified-narinfo.json'
NARINFO_MAX_AGE_SECONDS = 86400
STORE_PATH_PATTERN = r'/nix/store/([0-9abcdfghijklmnpqrsvwxyz]{32})-[A-Za-z0-9+._?=-]+'
GPU_TRIAL_ARTIFACT_PREFIX = 'artifacts/gpu-size-trial/'
GPU_TRIAL_REQUEST_PREFIX = 'requests/gpu-size-trial/'
GPU_TRIAL_REQUEST_INPUTS = ('payload.tar', 'manifest.json')
GPU_INPUT_WAIT_NAME = 'input-wait.json'
GPU_CLOSURE_COPY_PART_BYTES = 1024**3
GPU_SHARED_INPUTS = {'closure.export': ('closure', '.export'),
                     'source.tar': ('source', '.tar'),
                     'cargo-home.tar': ('cargo-home', '.tar')}
SPOT_USAGE_FILTERS = ('Name=instance-lifecycle,Values=spot', 'Name=instance-state-name,Values=pending,running')
GPU_SPOT_FILTERS = (*SPOT_USAGE_FILTERS, 'Name=instance-type,Values=g*.*,vt*.*')
# The letters in the Standard quota name identify these numbered families.
STANDARD_SPOT_TYPE = re.compile(r'(?:[acdhimrtz]|im|is)[0-9][^.]*\.[^.]+')
# These families use the standard large and xlarge vCPU counts.
STANDARD_SPOT_SIZED_FAMILIES = frozenset('''
    c5 c5a c5ad c5d c5n c6a c6g c6gd c6gn c6i c6id c6in c7a c7g c7gd c7gn c7i c7i-flex
    c8a c8g c8gb c8gd c8gn c8i c8id c8i-flex c8in c8ine c8ib c9g c9gd
    m5 m5a m5ad m5d m5dn m5n m5zn m6a m6g m6gd m6i m6id m6idn m6in m7a m7g m7gd m7i m7i-flex
    m8a m8azn m8g m8gb m8gd m8gn m8i m8id m8i-flex m8in m8idn m8ine m8ib m8idb m9g m9gd
    r5 r5a r5ad r5b r5d r5dn r5n r6a r6g r6gd r6i r6id r6idn r6in r7a r7g r7gd r7i r7iz
    r8a r8g r8gb r8gd r8gn r8i r8id r8i-flex r8in r8idn r8ib r8idb r9g r9gd i7i i7ie i8g i8ge
'''.split())
BURSTABLE_VCPUS = {'nano': 2, 'micro': 2, 'small': 2, 'medium': 2, 'large': 2, 'xlarge': 4, '2xlarge': 8}


def standard_spot_vcpus(instance_type: str) -> int:
    """Return zero when the type needs an EC2 lookup."""
    family, _, size = instance_type.partition('.')
    if family == 't2' and size in ('nano', 'micro', 'small'):
        return 1
    if family in ('t2', 't3', 't3a', 't4g'):
        return BURSTABLE_VCPUS.get(size, 0)
    return observed_size_vcpus(size) if family in STANDARD_SPOT_SIZED_FAMILIES else 0


def observed_size_vcpus(size: str) -> int:
    """Count an observed AWS instance whose family uses these size names."""
    if size == 'large':
        return 2
    match = re.fullmatch(r'([1-9][0-9]*)?xlarge', size)
    return 4 * int(match[1] or '1') if match else 0


@dataclass(frozen=True)
class TrialLimits:
    limit_usd: Decimal
    lifetime_minutes: int
    spot_max_usd_per_hour: dict[str, Decimal]
    vcpus: dict[str, int] = field(default_factory=dict)


@dataclass(frozen=True)
class GpuSizeComparison:
    pass


GPU_SIZE_COMPARISON = GpuSizeComparison()


# The cargo subcommands that a Hana GPU box runs besides nextest.
HANA_CARGO_VERBS = ('check', 'build', 'doc', 'clippy')
# The saved key of a cargo judgment in the Hana GPU request; its value is the cargo subcommand.
HANA_CARGO = 'hana_cargo'
HANA_GPU_TEST_MODE = 'gpu_test_mode'
HANA_TEST_ENVIRONMENT = 'test_environment'


@dataclass(frozen=True)
class NextestStep:
    """The box runs cargo nextest; a pass needs evidence that each selected test passed."""
    gpu_test_mode: Literal['all', 'only', 'none'] = 'all'


@dataclass(frozen=True)
class CargoStep:
    """The box runs one cargo judgment; its exit status is the result."""
    verb: str


@dataclass(frozen=True)
class ArchiveStep:
    """Build the Hana workspace test archive on Standard Spot."""


class HanaArchiveRegionMismatch(ValueError):
    def __init__(self, bucket_region: str, gpu_region: str) -> None:
        super().__init__(f'HanaArchiveRegionMismatch: The archive bucket is in {bucket_region}. '
                         + f'The GPU box region is {gpu_region}.')


@dataclass(frozen=True)
class StoredHanaArchive:
    """The source and measurements of a published Hana test archive."""
    commit: str
    tree: str
    archive_bucket: str
    archive_s3_key: str
    archive_region: str
    archive_sha256: str
    archive_bytes: int
    archive_minutes: float
    archive_upload_minutes: float

    @classmethod
    def from_fields(cls, fields: object) -> StoredHanaArchive:
        row = mapping(fields)
        archive = cls(
            commit=ledger.text(row, 'commit'), tree=ledger.text(row, 'tree'),
            archive_bucket=ledger.text(row, 'archive_bucket'), archive_s3_key=ledger.text(row, 'archive_s3_key'),
            archive_region=ledger.text(row, 'archive_region'), archive_sha256=ledger.text(row, 'archive_sha256'),
            archive_bytes=ledger.nonnegative_integer(row, 'archive_bytes'),
            archive_minutes=elapsed_minutes(row, 'archive_minutes'),
            archive_upload_minutes=elapsed_minutes(row, 'archive_upload_minutes'))
        if (any(not re.fullmatch(r'[a-f0-9]{40}', value) for value in (archive.commit, archive.tree))
                or not re.fullmatch(r'[a-f0-9]{64}', archive.archive_sha256)
                or not re.fullmatch(re.escape(GPU_TRIAL_REQUEST_PREFIX)
                    + r'[A-Za-z0-9_-]{1,128}/[a-f0-9]{64}/' + re.escape(HANA_ARCHIVE_NAME), archive.archive_s3_key)
                or not archive.archive_bytes):
            raise ValueError('The Hana archive receipt has invalid archive evidence')
        return archive


@dataclass(frozen=True)
class ArchiveRunStep:
    """Run the Hana GPU tests from a published archive in the bucket region."""
    archive: StoredHanaArchive


NEXTEST_STEP = NextestStep()
type HanaGpuStep = NextestStep | CargoStep | ArchiveStep | ArchiveRunStep


@dataclass(frozen=True)
class HanaGpuRequest:
    """One Hana step on one Spot box. The arguments follow the Cargo subcommand."""
    arguments: tuple[str, ...]
    instance_types: tuple[str, ...]
    region: PinValue = UNPINNED
    daily_limit: DailyLimitScope = COUNTED_IN_DAILY_LIMIT
    step: HanaGpuStep = NEXTEST_STEP
    test_environment: tuple[tuple[str, str], ...] = ()

    def __post_init__(self) -> None:
        if not self.instance_types or len(set(self.instance_types)) != len(self.instance_types):
            raise ValueError('Supply a list of distinct Hana GPU types')
        if isinstance(self.step, ArchiveStep):
            if any(ledger.spot_quota_class(size) is not ledger.SpotQuotaClass.STANDARD for size in self.instance_types):
                raise ValueError('Hana archive requires standard Spot instance types')
            if self.arguments or self.test_environment:
                raise ValueError('Hana archive uses the workspace and accepts no extra arguments')
            return
        if isinstance(self.step, ArchiveRunStep):
            if isinstance(self.region, Pinned) and self.region.value != self.step.archive.archive_region:
                raise HanaArchiveRegionMismatch(self.step.archive.archive_region, self.region.value)
            if self.arguments != HANA_ARCHIVE_RUN_ARGUMENTS:
                raise ValueError('A Hana archive run selects the GPU groups with the CI profile')
        if any(ledger.spot_quota_class(size) is not self.quota_class for size in self.instance_types):
            raise ValueError('A Hana request cannot mix standard and GPU Spot types')
        standard_nextest = isinstance(self.step, NextestStep) and self.step.gpu_test_mode == 'none'
        if isinstance(self.step, CargoStep):
            if self.step.verb not in HANA_CARGO_VERBS:
                raise ValueError('The Hana GPU box runs only cargo ' + ', '.join(HANA_CARGO_VERBS))
            if self.test_environment:
                raise ValueError('The Hana GPU test environment requires a nextest step')
        elif standard_nextest and self.quota_class is not ledger.SpotQuotaClass.STANDARD:
            raise ValueError('Hana nextest without GPU tests requires standard Spot instance types')
        elif not standard_nextest and self.quota_class is not ledger.SpotQuotaClass.G_AND_VT:
            raise ValueError('Hana nextest requires GPU instance types')
        elif not self.arguments:
            raise ValueError('Supply nextest arguments')
        else:
            _ = nextest_name_filters(self.arguments)
            _ = read_test_environment(dict(self.test_environment))

    @property
    def quota_class(self) -> ledger.SpotQuotaClass:
        return ledger.spot_quota_class(self.instance_types[0])

    def fields(self) -> dict[str, object]:
        """Save the request and omit default fields."""
        return {'arguments': list(self.arguments), 'instance_types': list(self.instance_types),
                **({REGION_PIN: self.region.value} if isinstance(self.region, Pinned) else {}),
                **({OUTSIDE_DAILY_LIMIT: self.daily_limit.words} if isinstance(self.daily_limit, OutsideDailyLimit) else {}),
                **({HANA_CARGO: self.step.verb} if isinstance(self.step, CargoStep) else {}),
                **({HANA_GPU_TEST_MODE: self.step.gpu_test_mode}
                   if isinstance(self.step, NextestStep) and self.step.gpu_test_mode != 'all' else {}),
                **({HANA_ARCHIVE: True} if isinstance(self.step, ArchiveStep) else {}),
                **({HANA_ARCHIVE_RUN: asdict(self.step.archive)} if isinstance(self.step, ArchiveRunStep) else {}),
                **({HANA_TEST_ENVIRONMENT: dict(self.test_environment)} if self.test_environment else {})}

    def regions(self, candidates: Sequence[str]) -> tuple[str, ...]:
        """Give the regions to search: the pinned region alone, else the candidate regions."""
        if isinstance(self.step, ArchiveRunStep):
            return (self.step.archive.archive_region,)
        return (self.region.value,) if isinstance(self.region, Pinned) else tuple(candidates)


@dataclass(frozen=True)
class HanaGpuNextestResult:
    attempt: str
    commit: str
    tree: str
    exit_code: int
    stdout: str
    stderr: str


@dataclass(frozen=True)
class HanaArchiveResult(HanaGpuNextestResult):
    archive_bytes: int
    archive_gb: float
    archive_minutes: float
    archive_s3_key: str
    archive_region: str
    archive_upload_error: str


@dataclass(frozen=True)
class PublishedHanaArchiveResult(HanaArchiveResult):
    archive_bucket: str
    archive_sha256: str
    archive_upload_minutes: float


@dataclass(frozen=True)
class HanaArchiveRunResult(HanaGpuNextestResult):
    archive_bytes: int
    archive_minutes: float
    archive_upload_minutes: float
    download_minutes: float
    test_minutes: float
    storage_cost_usd: float


def write_json(path: Path, value: object) -> None:
    _ = path.write_text(json.dumps(value, indent=2, sort_keys=True) + '\n')


class _HanaSpotPlacement(Protocol):
    def gpu_setup(self, transport: HanaGpuNextestTransport, *, standard_spot: bool
                  ) -> tuple[str, ...] | HanaStepRefused:
        ...

    def hana_spot_prices(self, settings: conf.ConfigRead, *, gpu_tests: bool) -> dict[str, Decimal]:
        ...


def _hana_spot_placement() -> _HanaSpotPlacement:
    return cast(_HanaSpotPlacement, cast(object, import_module('scripts.aws_target.hana_placement_adapter')))


def settings() -> TrialLimits:
    source = conf.read_or_repository('cloud_gate')
    policy = trial_spot_policy(source)
    if not policy.types:
        raise ValueError('The GPU trial needs at least one GPU type in test_machines')
    return TrialLimits(conf.decimal(source.text('gpu_size_trial_limit_usd')),
                       source.whole('gpu_size_trial_lifetime_minutes'), dict.fromkeys(policy.types, policy.cap),
                       {size: ledger.gate_vcpus(size, source) for size in policy.types})


def hana_step_prices(settings: conf.ConfigRead, request: HanaGpuRequest) -> dict[str, Decimal]:
    gpu_tests = request.quota_class is ledger.SpotQuotaClass.G_AND_VT
    return _hana_spot_placement().hana_spot_prices(settings, gpu_tests=gpu_tests)


def hana_nextest_limits(request: HanaGpuRequest) -> TrialLimits:
    source = conf.read_or_repository('cloud_gate')
    prices = hana_step_prices(source, request)
    missing = ('No Hana standard Spot price cap for ' if request.quota_class is ledger.SpotQuotaClass.STANDARD
               else 'No eligible Hana type and price cap for ')
    for size in request.instance_types:
        if size not in prices:
            machine = machines.spec(size, source)
            if machine is None or machine.enabled:
                raise ValueError(missing + size)
    maximums = {size: cap for size, cap in prices.items() if size in request.instance_types}
    if not maximums:
        raise ValueError(missing + ', '.join(request.instance_types))
    return TrialLimits(conf.decimal(source.text('gpu_size_trial_limit_usd')),
                       source.whole('hana_gpu_lifetime_minutes'), maximums)


def read_test_environment(value: object) -> dict[str, str]:
    """Read the names and values that the caller selects for nextest."""
    environment: dict[str, str] = {}
    for name, entry in mapping(value).items():
        if not re.fullmatch(r'[A-Za-z_][A-Za-z0-9_]*', name):
            raise ValueError('The Hana GPU test environment has an invalid name')
        if not isinstance(entry, str) or '\0' in entry:
            raise ValueError('The Hana GPU test environment has an invalid value for ' + name)
        environment[name] = entry
    return environment


def nextest_request(document: dict[str, object]) -> GpuSizeComparison | HanaGpuRequest:
    if 'hana_nextest' not in document:
        return GPU_SIZE_COMPARISON
    request = mapping(document['hana_nextest'])
    mode = request.get(HANA_GPU_TEST_MODE, 'all')
    step: HanaGpuStep
    if HANA_ARCHIVE_RUN in request:
        if {HANA_ARCHIVE, HANA_CARGO, HANA_GPU_TEST_MODE} & request.keys():
            raise ValueError('The Hana archive run request has an invalid step')
        step = ArchiveRunStep(StoredHanaArchive.from_fields(request[HANA_ARCHIVE_RUN]))
    elif HANA_ARCHIVE in request:
        if request[HANA_ARCHIVE] is not True or HANA_CARGO in request or HANA_GPU_TEST_MODE in request:
            raise ValueError('The Hana archive request has an invalid step')
        step = ArchiveStep()
    elif HANA_CARGO in request:
        if HANA_GPU_TEST_MODE in request:
            raise ValueError('The Hana GPU test mode requires a nextest step')
        step = CargoStep(str(request[HANA_CARGO]))
    elif isinstance(mode, str) and (mode == 'all' or mode == 'only' or mode == 'none'):
        step = NextestStep(mode)
    else:
        raise ValueError('The saved Hana GPU test mode is invalid')
    return HanaGpuRequest(string_list(request['arguments']), string_list(request['instance_types']),
                                 saved_pin(request).region,
                                 daily_limit_scope(str(request.get(OUTSIDE_DAILY_LIMIT, ''))),
                                 step,
                                 tuple(read_test_environment(request.get(HANA_TEST_ENVIRONMENT, {})).items()))


def require_standard_nextest_filter(arguments: tuple[str, ...]) -> None:
    config = conf.read('build_targets')
    groups = config.origin('gpu_test_filter', str)
    if not isinstance(groups, conf.UsableLiveValue) or not groups.value.strip():
        raise ValueError(f'{config.source}: gpu_test_filter requires a value')

    options = arguments[:arguments.index('--')] if '--' in arguments else arguments
    filters: list[str] = []
    for index, option in enumerate(options):
        if option in ('-E', '--filterset'):
            filters.append(options[index + 1] if index + 1 < len(options) else '')
        elif option.startswith('--filterset='):
            filters.append(option.removeprefix('--filterset='))
        elif option.startswith('-E'):
            filters.append(option[2:].removeprefix('='))
        elif option.startswith('-') and not option.startswith('--') and 'E' in option:
            # Refuse a filter option mixed with other short options.
            filters.append('')

    # Filtersets form a union. Require one expression in the form that Verify uses.
    package = rf'(?:package\([\w-]+\)|{PACKAGE_UNION})'
    test = r'test\([A-Za-z0-9_:]+\)'
    selection = rf'(?:{package} & )?(?:(?:{test}|\({test}(?: \| {test})+\)) & )?'
    exclusion = re.escape(f'not ({groups.value})')
    if len(filters) != 1 or not re.fullmatch(selection + exclusion, filters[0]):
        raise ValueError('Hana nextest on standard Spot requires one filter that excludes the configured GPU groups')


def check_nextest_pass(stdout: str, stderr: str, arguments: Sequence[str]) -> None:
    """Require one successful test event for each test selected by nextest."""
    planned = list(re.finditer(r'^[ \t]*Starting ([0-9]+) tests? across ', stderr, re.MULTILINE))
    started: set[str] = set()
    passed: set[str] = set()
    reported = 0
    for line in stdout.removesuffix('\n').split('\n') if stdout else ():
        event = mapping(cast(object, json.loads(line)))
        kind, status = event.get('type'), event.get('event')
        if kind == 'test' and status in ('started', 'ok'):
            name = event.get('name')
            seen = started if status == 'started' else passed
            if not isinstance(name, str) or '$' not in name:
                raise ValueError('The Hana GPU result has invalid test evidence')
            if status == 'ok' and name not in started:
                name = re.sub(r'#(?:[2-9]|[1-9][0-9]+)$', '', name)
            if name in seen:
                raise ValueError('The Hana GPU result has invalid test evidence')
            seen.add(name)
        elif kind == 'suite' and status == 'ok':
            count = event.get('passed')
            if type(count) is not int or count < 0:
                raise ValueError('The Hana GPU result has invalid test evidence')
            reported += count
        elif status == 'failed':
            raise ValueError('The Hana GPU result reports a failed test')
    if not (started or passed or reported) and nextest_allows_empty(arguments):
        if ((len(planned) == 1 and planned[0][1] == '0')
                or (not planned and re.search(r'^warning: no tests to run[ \t]*$', stderr, re.MULTILINE))):
            return
    if (len(planned) != 1 or not passed or len(passed) != int(planned[0][1])
            or reported != len(passed) or not passed <= started):
        raise ValueError('The Hana GPU result does not confirm that all selected tests passed')
    test_names = [name.split('$', 1)[1] for name in passed]
    for name, exact in nextest_name_filters(arguments):
        if not any(name == test if exact else name in test for test in test_names):
            raise ValueError('The Hana GPU result has no passing test for the filter ' + name)


def read_complete_result(path: Path) -> dict[str, object] | None:
    if not path.is_file():
        return None
    result = read_json(path)
    return result if result.get('status') == 'complete' else None


def elapsed_minutes(row: dict[str, object], field: str) -> float:
    value = row.get(field)
    if not isinstance(value, (float, int)) or isinstance(value, bool) or not 0 <= value < math.inf:
        raise ValueError(f'The Hana archive result has invalid {field}')
    return float(value)


def nextest_result(document: dict[str, object], attempt: str, manifest: Mapping[str, object]) -> HanaGpuNextestResult:
    if document.get('status') != 'complete':
        raise ValueError('The Hana GPU run did not complete: ' + str(document.get('reason', 'unknown reason')))
    result = mapping(document['nextest'])
    commit, tree = manifest['commit'], manifest['tree']
    if result.get('attempt') != attempt or result.get('commit') != commit or result.get('tree') != tree:
        raise ValueError('The Hana GPU result has the wrong attempt or source identity')
    code, stdout, stderr = result.get('exit_code'), result.get('stdout'), result.get('stderr')
    if not isinstance(code, int) or isinstance(code, bool) or not 0 <= code <= 255 or not isinstance(stdout, str) or not isinstance(stderr, str):
        raise ValueError('The Hana GPU result has an invalid exit status or output')
    request = nextest_request(dict(manifest))
    if isinstance(request, HanaGpuRequest) and isinstance(request.step, (NextestStep, ArchiveRunStep)):
        if code == 4 and isinstance(request.step, NextestStep):
            raise ValueError('Cargo nextest selected no tests')
        if code == 0:
            try:
                check_nextest_pass(stdout, stderr, request.arguments)
            except ValueError as error:
                if not isinstance(request.step, ArchiveRunStep):
                    raise
                code = 1
                if stderr and not stderr.endswith('\n'):
                    stderr += '\n'
                stderr += str(error) + '\n'
        if isinstance(request.step, ArchiveRunStep):
            stored = request.step.archive
            run = mapping(result['archive_run'])
            cost = money(ledger.text(run, 'storage_cost_usd'))
            return HanaArchiveRunResult(attempt, str(commit), str(tree), code, stdout, stderr,
                stored.archive_bytes, stored.archive_minutes, stored.archive_upload_minutes,
                elapsed_minutes(run, 'download_minutes'), elapsed_minutes(run, 'test_minutes'), float(cost))
    if isinstance(request, HanaGpuRequest) and isinstance(request.step, ArchiveStep):
        if 'archive' in result:
            archive = mapping(result['archive'])
            size = ledger.nonnegative_integer(archive, 'archive_bytes')
            minutes = archive.get('archive_minutes')
            key = ledger.text(archive, 'archive_s3_key')
            region = ledger.text(archive, 'archive_region')
            upload_error = archive.get('archive_upload_error')
            if (isinstance(minutes, bool) or not isinstance(minutes, (float, int))
                    or not math.isfinite(minutes) or minutes < 0 or size == 0
                    or key != hana_archive_key(str(manifest['trial']), attempt) or not region
                    or not isinstance(upload_error, str) or bool(code) != bool(upload_error)):
                raise ValueError('The Hana archive result has invalid archive evidence')
            if not code and any(field in archive for field in ('archive_bucket', 'archive_sha256', 'archive_upload_minutes')):
                stored = StoredHanaArchive.from_fields(dict(archive, commit=commit, tree=tree))
                return PublishedHanaArchiveResult(attempt, str(commit), str(tree), code, stdout, stderr,
                    size, size / 10**9, minutes, key, region, upload_error,
                    stored.archive_bucket, stored.archive_sha256, stored.archive_upload_minutes)
            return HanaArchiveResult(attempt, str(commit), str(tree), code, stdout, stderr,
                                     size, size / 10**9, minutes, key, region, upload_error)
        if code == 0:
            raise ValueError('The Hana archive result has no archive evidence')
    return HanaGpuNextestResult(attempt, str(commit), str(tree), code, stdout, stderr)


def hana_archive_key(trial_id: str, attempt: str) -> str:
    return f'{GPU_TRIAL_REQUEST_PREFIX}{trial_id}/{attempt}/{HANA_ARCHIVE_NAME}'


def required_vcpus(limits: TrialLimits) -> int:
    """Return the quota needed to cover every configured trial type."""
    return max(comparison_vcpus(limits).values(), default=0)


def comparison_vcpus(limits: TrialLimits) -> dict[str, int]:
    """Read the vCPU count for each configured trial type."""
    counts: dict[str, int] = {}
    for size in limits.spot_max_usd_per_hour:
        vcpus = limits.vcpus.get(size)
        if not vcpus:
            raise ValueError('No vCPU count is available for configured GPU type: ' + size)
        counts[size] = vcpus
    return counts


def digest(path: Path) -> str:
    with open_regular_input(path) as descriptor, os.fdopen(descriptor, 'rb', closefd=False) as content:
        return hashlib.file_digest(content, 'sha256').hexdigest()


def checked(arguments: Sequence[str], cwd: Path, *, environment: Mapping[str, str] = os.environ,
            timeout: float | None = None, capture_stderr: bool = False) -> str:
    result = subprocess.run(arguments, cwd=cwd, env=environment, check=True,
                            stdout=subprocess.PIPE, stderr=subprocess.PIPE if capture_stderr else None,
                            text=True, timeout=timeout)
    return result.stdout.strip()


def hardware_vulkan(payload: str) -> tuple[dict[str, str], ...]:
    """Require a hardware GPU and record all adapter names and types."""
    adapters: list[dict[str, str]] = []
    for line in payload.splitlines():
        key, separator, value = line.partition('=')
        if not separator:
            continue
        if key.strip() == 'deviceType':
            adapters.append({'type': value.strip(), 'name': ''})
        elif key.strip() == 'deviceName' and adapters:
            adapters[-1]['name'] = value.strip()
    if not any(adapter['type'] in ('PHYSICAL_DEVICE_TYPE_DISCRETE_GPU',
                                   'PHYSICAL_DEVICE_TYPE_INTEGRATED_GPU',
                                   'PHYSICAL_DEVICE_TYPE_VIRTUAL_GPU') for adapter in adapters):
        raise ValueError('The trial needs at least one hardware Vulkan adapter')
    return tuple(adapters)


def trial_environment() -> dict[str, str]:
    environment = dict(os.environ)
    for key in ('VK_DRIVER_FILES', 'VK_ICD_FILENAMES', 'LIBGL_ALWAYS_SOFTWARE',
                'LIBGL_DRIVERS_PATH', '__EGL_VENDOR_LIBRARY_FILENAMES', 'CARGO_TARGET_DIR',
                'RUSTUP_HOME', 'RUSTC_WRAPPER', 'RUSTC_WORKSPACE_WRAPPER', 'CARGO_BUILD_RUSTC_WRAPPER'):
        _ = environment.pop(key, None)
    environment.update(WGPU_BACKEND='vulkan', CARGO_NET_OFFLINE='true',
                       CARGO_INCREMENTAL='0', RUSTFLAGS='-C target-cpu=x86-64',
                       CARGO_BUILD_TARGET='x86_64-unknown-linux-gnu')
    _ = environment.pop('CARGO_ENCODED_RUSTFLAGS', None)
    return environment


def preflight(source: Path, environment: Mapping[str, str], *, guest_only: bool = False) -> dict[str, str]:
    """Check external tools and evaluate the Rust toolchain before admission, without building it."""
    timeout = conf.read_or_repository('aws_target').number('gpu_size_trial_preflight_timeout_s')
    tools: dict[str, str] = {}
    specifications = (
        ('git', False, ('--version',)),
        ('nix', False, ('--version',)),
        ('nix-store', False, ('--version',)),
        ('python', False, ('--version',)),
        ('sh', True, ('-c', ':')),
        ('cargo', True, ('--version',)),
        ('rustc', True, ('--version',)),
        ('rustdoc', True, ('--version',)),
        ('cargo-nextest', True, ('--version',)),
        ('zstd', True, ('--version',)),
        ('vulkaninfo', True, ('--summary',)),
    )
    for name, in_shell, arguments in specifications:
        if guest_only and name in ('zstd', 'vulkaninfo'):
            continue
        context = name + (' in the dev shell' if in_shell else '')
        try:
            prefix = [tools['nix'], 'develop', '--no-write-lock-file', '.#default', '-c'] if in_shell else []
            if name == 'vulkaninfo':
                tools['vulkan_tools'] = checked(
                    [tools['nix'], 'build', '--no-link', '--print-out-paths', '--inputs-from',
                     str(source), 'nixpkgs#vulkan-tools'], source, environment=environment, timeout=timeout)
                if not re.fullmatch(r'/nix/store/[A-Za-z0-9+._?-]+', tools['vulkan_tools']):
                    raise ValueError('vulkan-tools must resolve to one Nix store path')
                path = tools['vulkan_tools'] + '/bin/vulkaninfo'
            elif in_shell:
                path = checked([*prefix, 'sh', '-c', 'command -v "$1"', 'gpu-trial-preflight', name],
                               source, environment=environment, timeout=timeout)
            else:
                path = sys.executable if name == 'python' else shutil.which(name, path=environment.get('PATH'))
            if not path:
                raise ValueError('The tool is missing')
            tools[name] = path
            payload = checked([*prefix, path, *arguments], source, environment=environment, timeout=timeout)
            if name == 'vulkaninfo':
                _ = hardware_vulkan(payload)
        except (OSError, ValueError, subprocess.SubprocessError) as error:
            raise ValueError(f'GPU trial preflight failed for {context}: {error}') from error
    # A Rust release that the overlay lacks fails here, before the queue wait, and not in preparation.
    try:
        _ = checked([tools['nix'], 'eval', '--impure', '--raw', '--expr', toolchain_bindings(source) + 'in chosen.drvPath'],
                    source, environment=environment, timeout=timeout, capture_stderr=True)
    except subprocess.CalledProcessError as error:
        stderr = cast(object, error.stderr)
        lines = [line.strip() for line in (stderr if isinstance(stderr, str) else '').splitlines() if line.strip()]
        raise ValueError('GPU trial preflight failed for the Nix toolchain: '
                         + (lines[-1] if lines else f'exit {error.returncode}')) from error
    except (OSError, subprocess.SubprocessError) as error:
        raise ValueError(f'GPU trial preflight failed for the Nix toolchain: {error}') from error
    return tools


def _trial_entry(folder: Path, path: Path) -> Path:
    folder, path = folder.absolute(), path.absolute()
    if (path == folder or not path.is_relative_to(folder) or path.name == '..'
            or path.parent.resolve() != path.parent):
        raise ValueError(f'Cannot remove {path}: expected an entry below {folder} without linked parents')
    return path


def trial_target(name: str) -> build_folders.BuildFolderSpec:
    return build_folders.BuildFolderSpec(kind='target', parent=aws_config.gpu_trial_build_folder(),
                                        purpose=name, suffix_length=0)


def trial_input_folder(folder: Path, record: Mapping[str, object]) -> Path:
    if record.get('schema') == 3:
        return build_folders.build_folder_path(trial_target('trial-' + folder.name))
    return folder


def remove_trial_file(folder: Path, path: Path) -> None:
    """Unlink a file or a link below the run folder."""
    path = _trial_entry(folder, path)
    try:
        path.unlink(missing_ok=True)
    except IsADirectoryError as error:
        raise ValueError(f'Cannot remove {path}: expected a file and found a directory') from error


def remove_trial_folder(folder: Path, path: Path) -> None:
    """Remove an owned directory below the run folder."""
    from stat import S_ISDIR

    path = _trial_entry(folder, path)
    try:
        mode = path.lstat().st_mode
    except FileNotFoundError:
        return
    if not S_ISDIR(mode):
        raise ValueError(f'Cannot remove {path}: expected an owned directory without links')
    shutil.rmtree(path)


@contextmanager
def trial_lock(folder: Path, *, exclusive: bool = False) -> Generator[None]:
    directory = trial_lock_directory(folder)
    directory.mkdir(parents=True, exist_ok=True)
    with (directory / 'controller.lock').open('a') as lock:
        fcntl.flock(lock, (fcntl.LOCK_EX if exclusive else fcntl.LOCK_SH) | fcntl.LOCK_NB)
        try:
            yield
        finally:
            fcntl.flock(lock, fcntl.LOCK_UN)


@contextmanager
def held_trial(folder: Path, *, wait_for_runner: bool = False) -> Generator[None]:
    folder = host_trial_folder(folder)
    if wait_for_runner:
        # The runner holds a shared controller.lock. Wait without the root lock.
        with control_lock(trial_lock_directory(folder)):
            if not folder.is_dir() or folder.is_symlink():
                raise ValueError('The trial folder is absent or is a directory link')
            yield
        return
    with ExitStack() as held:
        with control_lock(aws_config.gpu_trial_root()):
            if not folder.is_dir() or folder.is_symlink():
                raise ValueError('The trial folder is absent or is a directory link')
            _ = held.enter_context(trial_lock(folder))
        yield


@contextmanager
def new_trial(folder: Path, *, prune_previous: bool = True, region: PinValue = UNPINNED) -> Generator[None]:
    """Reserve a trial folder and check the existing claims before preparation."""
    folder = host_trial_folder(folder)
    root = aws_config.gpu_trial_root()
    with ExitStack() as held:
        with control_lock(root):
            if folder.exists() or folder.is_symlink():
                raise FileExistsError('The new trial folder already exists: ' + str(folder))
            if isinstance(region, Pinned) or prune_previous:
                claims = tuple(held for held in claim_state.read_claims(gpu_claim_paths())
                               if held.record.get('cleanup_pending') or not gpu_trial_records.gpu_claim_owner_ended(held.record))
                if isinstance(region, Pinned) and region.value in full_gpu_regions(claims, folder.name):
                    raise ValueError(f'The Hana GPU region {region.value} is busy')
            else:
                claims = ()
            if prune_previous:
                regional_trials = {held.record['claim_id'] for held in claims if held.record.get('gpu_region')}
                previous_folders = [path for path in sorted(root.iterdir())
                                    if path.name not in ('.locks', CLOSURE_CACHE) and (path.is_dir() or path.is_symlink())]
                busy = False
                for previous in previous_folders:
                    print(f'kept for a manual removal list: {previous} (gpu_size_trial, earlier trial)', file=sys.stderr)
                    if previous.is_symlink():
                        continue
                    _ = host_trial_folder(previous)
                    if previous.name in regional_trials:
                        continue
                    try:
                        with trial_lock(previous, exclusive=True):
                            pass
                    except BlockingIOError:
                        busy = True
                if busy:
                    raise ValueError('A GPU trial folder is held by a live run; finish that run before preparing another trial')
            _ = held.enter_context(trial_lock(folder))
            folder.mkdir(parents=True, exist_ok=False)
        yield


def report_kept_run_inputs(inputs: Path, reason: str) -> None:
    for name in RUN_INPUT_NAMES:
        print(f'kept for a manual removal list: {inputs / name} (gpu_size_trial, {reason})', file=sys.stderr)


def require_cleanup_trial(folder: Path, trial_id: str, *, allow_unreadable_record: bool = False) -> None:
    online = folder / 'online.json'
    try:
        if read_json(online).get('trial') == trial_id:
            return
    except FileNotFoundError:
        return
    except (OSError, ValueError) as error:
        if allow_unreadable_record:
            return
        reason = f'Cannot read the saved trial record: {error}'
    else:
        reason = 'The saved trial ID differs from the manifest'
    report_kept_run_inputs(folder, reason)
    raise ValueError(reason)


def require_trial_folder_name(folder: Path, trial_id: str) -> None:
    if trial_id != folder.name:
        raise ValueError('The trial folder name differs from the manifest')


def cleanup_trial_id(folder: Path) -> str:
    trial_id = ledger.text(read_json(folder / 'manifest.json'), 'trial')
    require_trial_folder_name(folder, trial_id)
    require_cleanup_trial(folder, trial_id, allow_unreadable_record=True)
    return trial_id


def has_terminal_trial_receipt(folder: Path, mode: HanaGpuRequest | GpuSizeComparison) -> bool:
    receipt = folder / 'online-result.json'
    if not receipt.exists():
        return False
    status = read_json(receipt).get('status')
    if isinstance(mode, GpuSizeComparison):
        return status in ('complete', 'budget stop', 'input unavailable')
    return status != 'cleanup pending'


def keep_run_inputs(folder: Path, manifest: dict[str, object], *, assigned: bool = False) -> bool:
    mode = nextest_request(manifest)
    if has_terminal_trial_receipt(folder, mode):
        return False
    if isinstance(mode, HanaGpuRequest) and not assigned and manifest.get('schema') == 3:
        return True
    error = folder / 'run-error.json'
    online_path = folder / 'online.json'
    if not online_path.exists():
        return not error.is_file() or read_json(error).get('terminal') is not True
    online = read_json(online_path)
    if isinstance(mode, GpuSizeComparison):
        if 'upload_started' in online:
            return online['upload_started'] is False and online.get('uploaded') is not True
        if 'bucket' not in online:
            return True
    if isinstance(mode, HanaGpuRequest) and not isinstance(mode.region, Pinned):
        region = online.get('region')
        if 'ranked_offers' not in online or not isinstance(region, str):
            return True
        offers = tuple(EligibleHanaGpuOffer.from_fields(row) for row in ledger.rows(online, 'ranked_offers'))
        refused_regions = string_list(online.get('quota_refused_regions', []))
        candidate = next_hana_gpu_offer(offers, excluded_regions=(region, *refused_regions),
                                        refused_offers=saved_hana_gpu_refusals(online))
        if isinstance(candidate, EligibleHanaGpuOffer):
            return True
    confirmation = online.get('confirmed_inputs')
    if confirmation is None or online.get('input_bucket_pending') or online.get('input_refresh_pending'):
        return True
    saved = mapping(confirmation)
    if saved.get('bucket') != asdict(gpu_input_bucket(online)):
        return True
    objects = mapping(saved['objects'])
    prefix = GPU_TRIAL_REQUEST_PREFIX + ledger.text(online, 'trial') + '/'
    expected = {entry.key: entry.checksum for entry in saved_shared_inputs(folder, online, manifest)}
    expected[gpu_trial_input_key(online, 'payload.tar')] = ledger.text(online, 'payload_sha256')
    hashes = mapping(manifest['sha256'])
    if 'hana-tests.tar.zst' in hashes:
        expected[prefix + 'hana-tests.tar.zst'] = ledger.text(hashes, 'hana-tests.tar.zst')
    manifest_checksum = objects.get(gpu_trial_input_key(online, 'manifest.json'))
    return (not isinstance(manifest_checksum, str) or not re.fullmatch(r'[a-f0-9]{64}', manifest_checksum)
            or any(objects.get(key) != checksum for key, checksum in expected.items()))


def manifest_file_version(status: os.stat_result) -> tuple[int, int, int, int, int]:
    return status.st_dev, status.st_ino, status.st_size, status.st_mtime_ns, status.st_ctime_ns


@dataclass(frozen=True)
class ValidatedManifestIdentity:
    trial_id: str
    sha256: str
    file_version: tuple[int, int, int, int, int]
    inputs: Path

    def cleanup_authorization(self) -> dict[str, object]:
        return {'trial': self.trial_id, 'manifest_sha256': self.sha256}


@dataclass(frozen=True)
class ValidatedTrialManifest:
    fields: dict[str, object]
    identity: ValidatedManifestIdentity


def has_cleanup_authorization(folder: Path, identity: ValidatedManifestIdentity) -> bool:
    path = folder / 'inputs-removal-authorized.json'
    try:
        with open_regular_input(path) as descriptor, os.fdopen(descriptor, encoding='utf-8', closefd=False) as record:
            return cast(object, json.load(record)) == identity.cleanup_authorization()
    except (OSError, ValueError):
        return False


def closure_root_key(roots: Sequence[str]) -> str:
    return hashlib.sha256(json.dumps(sorted(set(roots))).encode()).hexdigest()


def is_cached_closure(folder: Path, inputs: Path, status: os.stat_result) -> bool:
    """Check that the trial links to the export for its saved export paths."""
    cache = folder.parent / CLOSURE_CACHE
    try:
        if inputs != folder:
            cache = build_folders.build_folder_path(trial_target('closure-cache'))
        closure = read_json(folder / 'closure.json')
        paths = string_list(closure['export_paths'] if 'export_paths' in closure else closure['roots'])
        entry = cache / closure_root_key(paths)
        if not stat.S_ISDIR(cache.lstat().st_mode) or not stat.S_ISDIR(entry.lstat().st_mode):
            return False
        return os.path.samestat(status, (entry / 'closure.export').lstat())
    except (FileNotFoundError, KeyError):
        return False


def payload_removal_problem(file_mode: int) -> str:
    if stat.S_ISREG(file_mode):
        return 'no ownership evidence for the payload file'
    return 'expected a regular file without links'


type InputRemovalReason = Literal['normal', 'Hana service cleanup']


def validate_run_input_removal(folder: Path, identity: ValidatedManifestIdentity, *,
                               removal: InputRemovalReason = 'normal') -> None:
    refused: list[str] = []
    inputs = identity.inputs
    for name in RUN_INPUT_NAMES:
        path = inputs / name
        try:
            status = _trial_entry(inputs, path).lstat()
            mode = status.st_mode
            if name == 'cargo-home':
                if not stat.S_ISDIR(mode):
                    raise ValueError('expected an owned directory without links')
            elif name == 'payload.tar':
                if removal != 'Hana service cleanup' or inputs == folder or not stat.S_ISREG(mode) or status.st_nlink != 1:
                    raise ValueError(payload_removal_problem(mode))
            elif not stat.S_ISREG(mode):
                raise ValueError('expected a regular file without links')
            elif name == 'closure.export' and status.st_nlink > 1 and not is_cached_closure(folder, inputs, status):
                raise ValueError('expected a regular file without links or a link to the cached closure')
        except FileNotFoundError:
            continue
        except (OSError, RuntimeError, ValueError) as error:
            refused.append(f'{path}: {error}')
    if refused:
        reason = 'run input cleanup refused: ' + ' | '.join(refused)
        report_kept_run_inputs(inputs, reason)
        raise ValueError(reason)
    manifest = folder / 'manifest.json'
    try:
        unchanged = manifest_file_version(manifest.lstat()) == identity.file_version
    except OSError:
        unchanged = False
    if not unchanged:
        reason = 'The validated manifest changed before input removal'
        report_kept_run_inputs(inputs, reason)
        raise ValueError(reason)


def remove_run_inputs(folder: Path, at: float, identity: ValidatedManifestIdentity, *,
                      removal: InputRemovalReason = 'normal') -> None:
    folder = host_trial_folder(folder)
    validate_run_input_removal(folder, identity, removal=removal)
    authorization = folder / 'inputs-removal-authorized.json'
    cloud_gate.save(authorization, identity.cleanup_authorization())
    inputs = identity.inputs
    if inputs == folder:
        for name in RUN_INPUT_NAMES:
            if name == 'cargo-home':
                remove_trial_folder(folder, folder / name)
            elif name != 'payload.tar':
                remove_trial_file(folder, folder / name)
    elif os.path.lexists(inputs) and not build_folders.remove_build_folder(inputs, repair_access=True):
        raise OSError(f'Could not remove GPU trial inputs at {inputs}')
    cloud_gate.save(folder / 'inputs-removed.json', {'at': at})
    authorization.unlink(missing_ok=True)


def cleanup_worker_inputs(folder: Path, at: float, prepared: ValidatedTrialManifest, *, assigned: bool = False) -> None:
    if keep_run_inputs(folder, prepared.fields, assigned=assigned):
        validate_run_input_removal(folder, prepared.identity)
    else:
        remove_run_inputs(folder, at, prepared.identity)


def prepare(repo: Path, commit: str, folder: Path) -> None:
    with new_trial(folder):
        prepare_locked(repo, commit, folder)


@contextmanager
def preparation_place(repo: Path, source: Path, hold: gate.BuildHoldWait) -> Generator[QueuePlace]:
    """Hold the natedev place of the preparation: a build row of the trial repository, sized from earlier trials.

    When this process holds a live Hana GPU claim, the queue service starts the step at once.
    """
    name = repository.repo_name(str(repo))
    if name is None:
        raise GateRefused(f'Cannot read the repository name of {repo}')
    first = step_estimator.memory_config().program_first_peaks.get('test-affected')
    if first is None:
        raise GateRefused(f"{conf.path('build_admission')}: program_first_peak_gib.test-affected is missing or invalid")
    # A Hana row reads the test-affected first need: the Cargo first need of 12 GiB makes the first
    # trial wait for no cause. No full preparation is measured yet; its learned need replaces this one.
    sizing = admission_records.HistoryPeakSizing(first, admission_records.FirstProgramPeak(first), 0.0)
    try:
        with queue_place('build', source, sizing=sizing, row=RepositoryProgramRow(name),
                         before_check=AdmissionHoldCheck(hold.wait_until_free, hold.admits),
                         trace_sampling=admission_wire.ProcessTreeTraceSampling()) as place:
            yield place
    except QueuePlaceRefused as error:
        raise GateRefused(str(error)) from error


def prepare_locked(repo: Path, commit: str, folder: Path,
                   mode: GpuSizeComparison | HanaGpuRequest = GPU_SIZE_COMPARISON,
                   fallback: ExitStack | Literal['no runner'] = 'no runner') -> None:
    """Check external tools, then admit the local preparation worker."""
    folder = host_trial_folder(folder)
    log = folder / 'prepare.log'
    inputs = folder
    try:
        log.touch()
        limits = hana_nextest_limits(mode) if isinstance(mode, HanaGpuRequest) else settings()
        resolved = checked(['git', 'rev-parse', '--verify', commit + '^{commit}'], repo)
        if not re.fullmatch('[0-9a-f]{40}', resolved):
            raise ValueError('The trial needs a resolved Git commit')
        with build_folders.leased_build_folder(trial_target('trial-' + folder.name)) as inputs:
            build_folders.mark_folder_use(inputs)
            source = export_source(repo, resolved, inputs)
            nextest = isinstance(mode, HanaGpuRequest)
            environment = trial_environment()
            tools = preflight(source, environment, guest_only=True) if nextest else preflight(source, environment)
            request: dict[str, object] = {'repo': str(repo), 'commit': resolved, 'tools': tools,
                'limits': {'limit_usd': str(limits.limit_usd), 'lifetime_minutes': limits.lifetime_minutes,
                           'spot_max_usd_per_hour': {key: str(value) for key, value in limits.spot_max_usd_per_hour.items()}}}
            if isinstance(mode, HanaGpuRequest):
                request['hana_nextest'] = mode.fields()
            write_json(folder / 'request.json', request)
            hold = gate.BuildHoldWait()
            hold.wait_until_free()
            with preparation_place(repo, source, hold) as place, stop_preparation_worker(folder, place, fallback):
                hold.wait_until_free()
                command = [sys.executable, '-m', 'scripts.aws_target.gpu_size_trial', '--prepare-worker', str(folder)]
                with log.open('wb') as output:
                    process = place.popen(command, cwd=ROOT, env=os.environ, stdout=output, stderr=subprocess.STDOUT)
                    status = process.wait()
                if status:
                    raise GateRefused(f'GPU trial preparation failed with exit {status}: {log}')
    except Exception as error:
        _ = host_trial_folder(folder)
        with log.open('a') as output:
            _ = output.write(str(error) + '\n')
        append_failed_nextest_logs(folder)
        if inputs != folder and not build_folders.remove_build_folder(inputs, repair_access=True):
            report_kept_run_inputs(inputs, 'preparation failed')
        for path in folder.iterdir():
            if path == log:
                continue
            if not path.is_symlink() and path.is_dir():
                remove_trial_folder(folder, path)
            else:
                remove_trial_file(folder, path)
        raise
    if isinstance(mode, GpuSizeComparison):
        print(folder)


def nextest_log_tail(path: Path) -> str:
    """Read up to 200 final lines within a fixed byte limit."""
    limit = conf.read("cloud_gate").whole("gpu_size_trial.nextest_log_tail_bytes")
    chunks: list[bytes] = []
    newlines = 0
    with path.open('rb') as content:
        position = content.seek(0, os.SEEK_END)
        remaining = min(position, limit)
        while remaining and newlines <= 200:
            size = min(remaining, NEXTEST_LOG_TAIL_CHUNK_BYTES)
            position -= size
            _ = content.seek(position)
            chunk = content.read(size)
            chunks.append(chunk)
            newlines += chunk.count(b'\n')
            remaining -= size
    text = b''.join(reversed(chunks)).decode('utf-8', errors='replace')
    return ''.join(text.splitlines(keepends=True)[-200:])


def append_failed_nextest_logs(folder: Path) -> None:
    """Keep the last 200 lines of failed nextest logs before preparation removes them."""
    with (folder / 'prepare.log').open('a') as output:
        for diagnostic in sorted(folder.glob('machines/*/*/nextest.log')):
            try:
                if read_json(diagnostic.with_name('run.json')).get('status') == 0:
                    continue
            except (OSError, ValueError):
                # Keep the diagnostic when the runner did not write a valid status.
                pass
            _ = output.write('\nNextest diagnostic: ' + str(diagnostic.relative_to(folder)) + ' (last 200 lines)\n')
            try:
                _ = output.write(nextest_log_tail(diagnostic) + '\n')
            except (OSError, conf.Unusable) as error:
                _ = output.write('Could not read the nextest diagnostic: ' + str(error) + '\n')


def export_source(repo: Path, commit: str, folder: Path) -> Path:
    source = folder / 'source'
    source.mkdir()
    archive = folder / 'source.tar'
    with archive.open('wb') as output:
        _ = subprocess.run(['git', 'archive', '--format=tar', commit], cwd=repo, stdout=output, check=True)
    with tarfile.open(archive) as bundle:
        bundle.extractall(source, filter='data')
    return source


def nix_string(value: str) -> str:
    return json.dumps(value).replace('${', '\\${')


def scan_toolchain_wrappers(toolchain: Path) -> None:
    """Refuse wrappers that depend on files in a user's home."""
    for path in (toolchain / 'bin').iterdir():
        if not path.is_file():
            continue
        with path.open('rb') as content:
            prefix = content.read(1024 * 1024)
        if prefix.startswith(b'#!') and any(value in prefix for value in (
                b'/home/', b'/Users/', b'/.rustup', b'cargo-tile-capture', str(Path.home()).encode())):
            raise ValueError('The Nix toolchain wrapper depends on a user home: ' + path.name)


def verify_hana_nextest(source: Path, version: str) -> None:
    workflow = (source / '.github/workflows/ci.yml').read_text()
    pins = list(re.finditer(r"""^  HANA_NEXTEST_VERSION: (["']?)([0-9]+\.[0-9]+\.[0-9]+)\1 *$""",
                            workflow, re.MULTILINE))
    if len(pins) != 1:
        raise ValueError('The Hana CI workflow must specify one HANA_NEXTEST_VERSION')
    pinned = pins[0][2]
    if not re.match(r'^cargo-nextest ' + re.escape(pinned) + r'(?:\s|$)', version):
        raise ValueError('Cargo nextest does not match the Hana CI pin ' + pinned)


def toolchain_bindings(source: Path) -> str:
    """Open a Nix let block that binds `chosen`: the source's own toolchain output, else its rust-toolchain.toml release."""
    return ('let host = builtins.getFlake "path:/etc/nixos"; '
        + 'hana = builtins.getFlake ' + nix_string('path:' + str(source)) + '; '
        + 'pkgs = import host.inputs.nixpkgs { system = "x86_64-linux"; overlays = [ '
        # The host's own rust-overlay input moves with each flake update; lanzaboote's copy stays at its pin.
        + 'host.inputs.rust-overlay.overlays.default ]; }; '
        + 'fallback = if builtins.pathExists ' + nix_string(str(source / 'rust-toolchain.toml'))
        + ' then pkgs.rust-bin.fromRustupToolchainFile (builtins.toPath '
        + nix_string(str(source / 'rust-toolchain.toml')) + ') else pkgs.symlinkJoin { '
        + 'name = "gpu-trial-toolchain"; paths = [ pkgs.rustc pkgs.cargo ]; }; '
        + 'chosen = hana.packages.x86_64-linux.rust-toolchain or (hana.packages.x86_64-linux.toolchain or fallback); ')


def nix_toolchain(folder: Path, source: Path, environment: Mapping[str, str], *, hana_nextest: bool = False) -> str:
    nextest = '''
        nextest = pkgs.runCommand "cargo-nextest-0.9.143" {
          src = pkgs.fetchurl {
            url = "https://github.com/nextest-rs/nextest/releases/download/cargo-nextest-0.9.143/cargo-nextest-0.9.143-x86_64-unknown-linux-musl.tar.gz";
            sha256 = "6d891c18105ec2d33f6e441a4f92b7ccab47ba263e22055c8bb66884243f3389";
          };
        } ''
          mkdir -p "$out/bin"
          tar -xzf "$src" -C "$out/bin" cargo-nextest
        '';
    ''' if hana_nextest else ''
    paths = '[ nextest chosen ]' if hana_nextest else '[ chosen pkgs.cargo-nextest ]'
    expression = (toolchain_bindings(source)
        + nextest + 'in pkgs.symlinkJoin { name = "gpu-trial-toolchain-with-nextest"; paths = ' + paths + '; }')
    toolchain = checked([environment.get('GPU_TRIAL_NIX', 'nix'), 'build', '--impure', '--out-link', str(folder / 'toolchain-profile'),
                         '--print-out-paths', '--expr', expression], folder,
                        environment=environment)
    if not re.fullmatch(r'/nix/store/[A-Za-z0-9+._?-]+', toolchain):
        raise ValueError('The trial toolchain must come from the Nix store')
    scan_toolchain_wrappers(Path(toolchain))
    empty_home = folder / 'toolchain-probe-home'
    empty_home.mkdir()
    _ = checked([toolchain + '/bin/cargo', '--version'], source,
                environment={**environment, 'HOME': str(empty_home), 'CARGO_HOME': str(empty_home),
                             'RUSTUP_HOME': str(empty_home)})
    return toolchain


def closure_cache_directory(folder: Path) -> Path:
    """Find or create the state folder for saved checks and the cache lock."""
    cache = host_trial_folder(folder).parent / CLOSURE_CACHE
    cache.mkdir(mode=0o700, exist_ok=True)
    if not stat.S_ISDIR(cache.lstat().st_mode):
        raise ValueError('The closure cache must be a directory without links')
    return cache


def nix_accepts_public_path(path: str, nix: str, environment: Mapping[str, str]) -> bool:
    """Ask Nix to check the public metadata and its signature."""
    if re.fullmatch(STORE_PATH_PATTERN, path) is None:
        raise ValueError(f'Invalid GPU closure store path: {path}')
    command = [nix, '--extra-experimental-features', 'nix-command', '--store', PUBLIC_NIX_CACHE,
               '--option', 'trusted-public-keys', PUBLIC_NIX_KEY, '--option', 'secret-key-files', '',
               '--option', 'narinfo-cache-positive-ttl', '60', '--option', 'narinfo-cache-negative-ttl', '0',
               '--option', 'download-attempts', '1']
    try:
        reply = subprocess.run([*command, 'path-info', '--json', '--json-format', '1', '--', path],
                               stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, check=True,
                               env=environment, timeout=15)
        info = mapping(mapping(cast(object, json.loads(reply.stdout))).get(path))
        # Nix can trust content-addressed paths without a signature.
        if info.get('ca') is not None:
            return False
        _ = subprocess.run([*command, 'store', 'verify', '--no-contents', '--sigs-needed', '1', '--', path],
                           stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, check=True,
                           env=environment, timeout=15)
    except (OSError, subprocess.SubprocessError, ValueError, RecursionError):
        return False
    return True


@dataclass(frozen=True)
class GpuClosurePaths:
    public_paths: tuple[str, ...]
    export_paths: tuple[str, ...]


def classify_closure_paths(folder: Path, paths: Sequence[str], nix: str,
                           environment: Mapping[str, str], *, inputs: Path | None = None) -> GpuClosurePaths:
    """Cache public answers for the store paths in this closure."""
    work = folder if inputs is None else inputs
    cache = closure_cache_directory(folder)
    answer_file = cache / NARINFO_CACHE

    def read_answers(now: int) -> dict[str, int]:
        try:
            saved = read_json(answer_file)
        except (FileNotFoundError, ValueError):
            return {}
        return {path: value for path, value in saved.items()
                if type(value) is int and 0 <= now - value < NARINFO_MAX_AGE_SECONDS}

    ordered = sorted(set(paths))
    checked_at = int(time.time())
    with control_lock(cache):
        answers = read_answers(checked_at)
    missing = [path for path in ordered if path not in answers]
    if missing:
        with TemporaryDirectory(prefix='narinfo-', dir=work) as directory:
            query_environment = {**environment, 'XDG_CACHE_HOME': directory}
            with ThreadPoolExecutor(max_workers=16) as queries:
                verify = partial(nix_accepts_public_path, nix=nix, environment=query_environment)
                verified = queries.map(verify, missing)
                fresh = {path: checked_at for path, public in zip(missing, verified, strict=True) if public}
        answers.update(fresh)
        with control_lock(cache):
            saved = {**fresh, **read_answers(int(time.time()))}
            write_text_atomic(answer_file, json.dumps(saved, sort_keys=True) + '\n', new_file_mode=0o600)
    return GpuClosurePaths(tuple(path for path in ordered if path in answers),
                           tuple(path for path in ordered if path not in answers))


def cache_closure_export(folder: Path, nix_store: str, export_paths: Sequence[str],
                         environment: Mapping[str, str], *, inputs: Path | None = None) -> str:
    """Publish an export with its checksum and link it into the trial."""
    work = folder if inputs is None else inputs
    state = closure_cache_directory(folder)
    name = 'closure.export'
    with control_lock(state), ExitStack() as lease:
        cache = state
        if work != folder:
            cache = lease.enter_context(build_folders.leased_build_folder(trial_target('closure-cache')))
            build_folders.mark_folder_use(cache)
        entry = cache / closure_root_key(export_paths)
        present = os.path.lexists(entry)
        if present and not stat.S_ISDIR(entry.lstat().st_mode):
            raise ValueError('The closure cache entry must be a folder without symbolic links')
        # The sweep can stop after it removes the export and before it removes the checksum.
        if not os.path.lexists(entry / name):
            with TemporaryDirectory(dir=cache, prefix='.partial-') as staging:
                pending = Path(staging)
                with (pending / name).open('xb') as output:
                    _ = subprocess.run([nix_store, '--export', *sorted(set(export_paths))],
                                       stdout=output, check=True, env=environment)
                    output.flush()
                    os.fsync(output.fileno())
                checksum = digest(pending / name)
                write_text_atomic(pending / 'sha256', checksum + '\n', new_file_mode=0o600)
                if present:
                    directory = os.open(entry, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
                    _ = lease.callback(os.close, directory)
                    with suppress(FileNotFoundError):
                        os.unlink('sha256', dir_fd=directory)
                _ = pending.rename(entry)
        else:
            if not stat.S_ISREG((entry / name).lstat().st_mode):
                raise ValueError('The closure cache entry must contain a regular export without symbolic links')
            with (open_regular_input(entry / 'sha256') as descriptor,
                  os.fdopen(descriptor, 'rb', closefd=False) as saved):
                value = saved.read(66)
            if not re.fullmatch(rb'[0-9a-f]{64}\n', value):
                raise ValueError('The closure cache entry has an invalid SHA-256 checksum')
            checksum = value[:-1].decode('ascii')
        # Confirm the directory entries again if a previous sync failed.
        sync_folder(cache)
        sync_folder(cache.parent)
        os.link(entry / name, work / name, follow_symlinks=False)
    return checksum


@dataclass(frozen=True)
class BuiltGpuSystem:
    store_path: str
    closure_sha256: str


def build_system(folder: Path, source: Path, environment: Mapping[str, str], toolchain: str, *,
                 inputs: Path, hana_nextest: bool = False, with_nvidia: bool = True) -> BuiltGpuSystem:
    """Build the trial system from the deployment host's locked nixpkgs input."""
    nix = environment.get('GPU_TRIAL_NIX', 'nix')
    nix_store = environment.get('GPU_TRIAL_NIX_STORE', 'nix-store')
    nixpkgs = checked([nix, 'eval', '--impure', '--raw', '--expr',
                      '(builtins.getFlake "path:/etc/nixos").inputs.nixpkgs.outPath'], folder, environment=environment)
    runtime = folder / 'runtime-profile'
    shell = checked([nix, 'print-dev-env', '--no-write-lock-file', '--profile', str(runtime), '.#default'], source,
                    environment=environment)
    _ = (folder / 'runtime.env').write_text(shell + '\n')
    module = folder / 'gpu-trial.nix'
    _ = shutil.copyfile(SYSTEM_MODULE, module)
    expression = ('let pkgsPath = builtins.toPath ' + nix_string(nixpkgs) + '; in '
                  + '(import (pkgsPath + "/nixos/lib/eval-config.nix") { system = "x86_64-linux"; modules = [ '
                  + '(import (builtins.toPath ' + nix_string(str(module)) + ') { runtimeRoots = [ (builtins.toPath '
                  + nix_string(str(runtime.resolve())) + ') ]; toolchain = builtins.toPath '
                  + nix_string(toolchain) + '; hanaNextest = ' + ('true' if hana_nextest else 'false')
                  + '; withNvidia = ' + ('true' if with_nvidia else 'false')
                  + '; }) ]; }).config.system.build.toplevel')
    system = checked([nix, 'build', '--impure', '--out-link', str(folder / 'system-profile'),
                      '--print-out-paths', '--expr', expression], folder,
                     environment=environment)
    roots = checked([nix_store, '--query', '--requisites', system, str(runtime.resolve()), toolchain], folder,
                    environment=environment).splitlines()
    paths = classify_closure_paths(folder, roots, nix, environment, inputs=inputs)
    checksum = cache_closure_export(folder, nix_store, paths.export_paths, environment, inputs=inputs)
    write_json(folder / 'closure.json', {'system': system, 'toolchain': toolchain,
                                        'nixpkgs': nixpkgs, 'roots': roots, **asdict(paths)})
    return BuiltGpuSystem(system, checksum)


def cache_dependencies(folder: Path, source: Path, environment: Mapping[str, str]) -> None:
    destination = folder / 'cargo-home'
    destination.mkdir()
    online = {**environment, 'CARGO_HOME': str(destination), 'CARGO_NET_OFFLINE': 'false'}
    _ = checked([environment.get('GPU_TRIAL_NIX', 'nix'), 'develop', '--no-write-lock-file', '.#default', '-c',
                 environment['GPU_TRIAL_CARGO'], 'fetch', '--locked'], source, environment=online)
    _ = (destination / 'config.toml').write_text('[net]\noffline = true\n')


def inventory(payload: dict[str, object]) -> list[dict[str, str]]:
    result: list[dict[str, str]] = []
    for binary, raw in mapping(payload['rust-suites']).items():
        suite = mapping(raw)
        for name, item in mapping(suite['testcases']).items():
            case = mapping(item)
            if case.get('ignored') is False and mapping(case['filter-match']).get('status') == 'matches':
                result.append({'binary': binary, 'test': name})
    if not result:
        raise ValueError('The archive contains no selected tests')
    return result


def archive_arguments(folder: Path, source: Path) -> list[str]:
    return ['--archive-file', str(folder / 'hana-tests.tar.zst'), '--workspace-remap', str(source),
            '--profile', 'ci']


def archive_config(source: Path, target: Path) -> str:
    """Add target shared libraries to nextest's archive include list."""
    original = mapping(cast(object, tomllib.loads((source / '.config/nextest.toml').read_text())))
    profiles = mapping(original.get('profile', {}))
    defaults = mapping(mapping(profiles.get('default', {})).get('archive', {}))
    archive = mapping(mapping(profiles.get('ci', {})).get('archive', defaults))
    includes = [mapping(entry) for entry in cast(list[object], archive.get('include', []))]
    paths = {str(entry.get('path', '')) for entry in includes}
    for library in sorted(target.rglob('*.so*')):
        if library.is_file():
            path = library.relative_to(target).as_posix()
            if path not in paths:
                includes.append({'path': path, 'relative-to': 'target', 'on-missing': 'error'})
                paths.add(path)
    return '[profile.ci]\n[profile.' + ARCHIVE_PROFILE + ']\ninherits = "ci"\n[profile.' + ARCHIVE_PROFILE + '.archive]\ninclude = [\n' + ''.join(
        '  { ' + ', '.join(json.dumps(key) + ' = ' + json.dumps(value) for key, value in entry.items()) + ' },\n'
        for entry in includes) + ']\n'


def archive_tests(folder: Path, source: Path, environment: Mapping[str, str], prefix: Sequence[str]) -> list[dict[str, str]]:
    """Build and archive tests, then verify their shared libraries before closure work."""
    cargo = environment.get('GPU_TRIAL_CARGO', 'cargo')
    selection = ['--locked', '--workspace', '--all-features', '--tests']
    binaries = mapping(cast(object, json.loads(checked(
        [*prefix, cargo, 'nextest', 'list', '--profile', 'ci', *selection,
         '--list-type', 'binaries-only', '--message-format', 'json'],
        source, environment=environment))))
    target = Path(str(mapping(binaries['rust-build-meta'])['target-directory']))
    config = folder / 'archive-nextest.toml'
    _ = config.write_text(archive_config(source, target))
    _ = checked([*prefix, cargo, 'nextest', 'archive', '--profile', ARCHIVE_PROFILE, *selection,
                 '--config-file', str(source / '.config/nextest.toml'), '--tool-config-file', 'gpu-size-trial:' + str(config),
                 '--archive-file', str(folder / 'hana-tests.tar.zst')], source, environment=environment)
    try:
        listed = checked([*prefix, cargo, 'nextest', 'list', *archive_arguments(folder, source),
                          '--message-format', 'json'], source, environment=environment, capture_stderr=True)
    except subprocess.CalledProcessError as error:
        diagnostic = cast(str | None, error.stderr)
        raise ValueError('Nextest could not list the archived tests: ' + (diagnostic or str(error))) from error
    return inventory(mapping(cast(object, json.loads(listed))))


def junit_config(text: str, path: Path, *, profile: str = 'ci') -> str:
    name = re.escape(profile)
    key = profile if re.fullmatch(r'[A-Za-z0-9_-]+', profile) else json.dumps(profile)
    section = re.compile(rf'''(?ms)^[ \t]*\[\s*profile\s*\.\s*(?:{name}|"{name}"|'{name}')\s*\.\s*junit\s*\][^\n]*\n(.*?)(?=^[ \t]*\[|\Z)''')
    header = f'[profile.{key}.junit]\n'
    value = 'path = ' + json.dumps(str(path)) + '\n'
    found = section.search(text)
    if found is None:
        return text + '\n' + header + value
    body = re.sub(r'''(?m)^[ \t]*(?:path|"path"|'path')\s*=.*\n?''', '', found[1])
    return text[:found.start()] + header + value + body + text[found.end():]


def no_publish(_run: Path) -> None:
    pass


def gpu_output_sizes(target: Path, archive: Path) -> dict[str, object]:
    """Count regular file bytes in the target and archive."""
    sizes: dict[str, object] = {'cargo_target_bytes': None, 'nextest_archive_bytes': None}
    with suppress(OSError):
        if stat.S_ISDIR(target.lstat().st_mode):
            pending = [target]
            hard_links: set[tuple[int, int]] = set()
            total = 0
            while pending:
                with os.scandir(pending.pop()) as entries:
                    for entry in entries:
                        info = entry.stat(follow_symlinks=False)
                        if stat.S_ISDIR(info.st_mode):
                            pending.append(Path(entry.path))
                        elif stat.S_ISREG(info.st_mode):
                            if info.st_nlink > 1:
                                identity = (info.st_dev, info.st_ino)
                                if identity in hard_links:
                                    continue
                                hard_links.add(identity)
                            total += info.st_size
            sizes['cargo_target_bytes'] = total
    with suppress(OSError):
        info = archive.lstat()
        if stat.S_ISREG(info.st_mode):
            sizes['nextest_archive_bytes'] = info.st_size
    return sizes


def measure_machine(folder: Path, machine: str, source: Path, environment: Mapping[str, str], *,
                    prefix: Sequence[str] = ('nix', 'develop', '--no-write-lock-file', '.#default', '-c'),
                    vulkaninfo: str = 'vulkaninfo',
                    publish: Callable[[Path], None] = no_publish, host: bool = True) -> None:
    if host:
        folder = host_trial_folder(folder)
    destination = folder / 'machines' / machine
    destination.mkdir(parents=True, exist_ok=False)
    payload = checked([*prefix, vulkaninfo, '--summary'], source, environment=environment)
    adapters = hardware_vulkan(payload)
    _ = (destination / 'vulkan.txt').write_text(payload + '\n')
    write_json(destination / 'machine.json', {'adapters': adapters, 'commit': read_json(folder / 'request.json')['commit'],
                                            'archive_sha256': digest(folder / 'hana-tests.tar.zst')})
    for number in (1, 2):
        run = destination / str(number)
        run.mkdir()
        try:
            run_source = run / 'source'
            _ = shutil.copytree(source, run_source, ignore=shutil.ignore_patterns('target', '.git'))
            config = run / 'nextest.toml'
            text = (source / '.config/nextest.toml').read_text()
            # Keep all existing groups, priorities, and timeouts.
            text = junit_config(text, run / 'junit.xml')
            _ = config.write_text(text)
            wrapper = shlex.join([sys.executable, str(folder / 'gpu_trial_wrapper.py')])
            run_environment = {**environment, 'GPU_TRIAL_SAMPLES': str(run / 'samples'),
                               'CARGO_TARGET_X86_64_UNKNOWN_LINUX_GNU_RUNNER': wrapper,
                               'CARGO_TARGET_DIR': str(run / 'cargo-target')}
            # Nextest requires the explicit extraction directory to exist.
            (run / 'archive').mkdir()
            command = [*prefix, environment.get('GPU_TRIAL_CARGO', 'cargo'), 'nextest', 'run', *archive_arguments(folder, run_source),
                       '--extract-to', str(run / 'archive'), '--config-file', str(config), '--retries', '0', '--no-fail-fast']
            with (run / 'nextest.log').open('wb') as output:
                status = subprocess.run(command, cwd=run_source, env=run_environment,
                                        stdout=output, stderr=subprocess.STDOUT, check=False).returncode
            write_json(run / 'run.json', {'status': status, 'config_sha256': digest(config),
                                         **gpu_output_sizes(run / 'cargo-target', folder / 'hana-tests.tar.zst')})
            publish(run)
            if status not in (0, 100):
                raise ValueError(f'Nextest could not complete run {number}; exit {status}')
        finally:
            if host:
                _ = host_trial_folder(folder)
            for name in ('archive', 'source', 'cargo-target'):
                remove_trial_folder(folder, run / name)


def prepare_worker(folder: Path) -> None:
    with held_trial(folder):
        prepare_worker_locked(folder)


def prepare_worker_locked(folder: Path) -> None:
    folder = host_trial_folder(folder)
    request = read_json(folder / 'request.json')
    inputs = (folder if (folder / 'source').is_dir()
              else build_folders.build_folder_path(trial_target('trial-' + folder.name)))
    repo, commit = Path(str(request['repo'])), str(request['commit'])
    tools = {name: str(path) for name, path in mapping(request['tools']).items()}
    environment = trial_environment()
    environment.update(GPU_TRIAL_NIX=tools['nix'], GPU_TRIAL_NIX_STORE=tools['nix-store'])
    environment['PATH'] = os.pathsep.join(dict.fromkeys(
        [str(Path(path).parent) for name, path in tools.items() if name != 'vulkan_tools']
        + [environment.get('PATH', '')]))
    source = inputs / 'source'
    mode = nextest_request(request)
    toolchain = nix_toolchain(folder, source, environment, hana_nextest=isinstance(mode, HanaGpuRequest))
    environment.update(GPU_TRIAL_CARGO=toolchain + '/bin/cargo', CARGO=toolchain + '/bin/cargo',
                       RUSTC=toolchain + '/bin/rustc', RUSTDOC=toolchain + '/bin/rustdoc', PATH=toolchain + '/bin:' + environment.get('PATH', ''))
    if isinstance(mode, HanaGpuRequest):
        version = checked([toolchain + '/bin/cargo-nextest', 'nextest', '--version'], source, environment=environment)
        verify_hana_nextest(source, version)
    else:
        version = ''
    cache_dependencies(inputs, source, environment)
    environment['CARGO_HOME'] = str(inputs / 'cargo-home')
    prefix = [tools['nix'], 'develop', '--no-write-lock-file', '.#default', '-c']
    artifact_names = ['source.tar', 'runtime.env', 'gpu-trial.nix', 'closure.json']
    if isinstance(mode, HanaGpuRequest):
        system = build_system(folder, source, environment, toolchain, inputs=inputs, hana_nextest=True,
                              with_nvidia=mode.quota_class is not ledger.SpotQuotaClass.STANDARD)
    else:
        # Require a hardware GPU before the expensive archive build.
        _ = hardware_vulkan(checked([*prefix, tools['vulkaninfo'], '--summary'], source, environment=environment))
        tests = archive_tests(inputs, source, environment, prefix)
        write_json(folder / 'inventory.json', {'tests': tests})
        _ = shutil.copyfile(WRAPPER, folder / WRAPPER.name)
        system = build_system(folder, source, environment, toolchain, inputs=inputs)
        artifact_names += ['hana-tests.tar.zst', 'gpu_trial_wrapper.py', 'inventory.json']
        version = checked([*prefix, environment['GPU_TRIAL_CARGO'], 'nextest', '--version'], source, environment=environment)
    manifest: dict[str, object] = {'schema': 2 if inputs == folder else 3, 'toolchain_source': 'nix',
        'trial': folder.name, 'commit': commit,
        'tree': checked([tools['git'], 'rev-parse', commit + '^{tree}'], repo, environment=environment),
        'created': datetime.now(UTC).isoformat(), 'system': system.store_path, 'toolchain': toolchain,
        'rustc': checked([*prefix, environment['RUSTC'], '-Vv'], source, environment=environment),
        'nextest': version, 'limits': request['limits'], 'state': 'preparing',
        'sha256': {'closure.export': system.closure_sha256, **{
            name: digest((inputs if name in PREPARED_INPUT_NAMES else folder) / name) for name in artifact_names}},
        'locks': {name: digest(source / name) for name in ('Cargo.lock', 'flake.lock')}}
    if isinstance(mode, HanaGpuRequest):
        manifest['hana_nextest'] = mode.fields()
    else:
        manifest['vulkan_tools'] = tools['vulkan_tools']
    write_json(folder / 'manifest.json', manifest)
    if isinstance(mode, GpuSizeComparison):
        _ = host_trial_folder(folder)
        remove_trial_folder(inputs, source)
        source.mkdir()
        with tarfile.open(inputs / 'source.tar') as archive:
            archive.extractall(source, filter='data')
        remove_trial_file(inputs, inputs / 'archive-nextest.toml')
        remove_trial_folder(folder, folder / 'toolchain-probe-home')
        if inputs == folder:
            measure_machine(folder, 'natedev', source, environment, prefix=prefix, vulkaninfo=tools['vulkaninfo'])
        else:
            for name in ('request.json', WRAPPER.name):
                _ = shutil.copyfile(folder / name, inputs / name)
            try:
                measure_machine(inputs, 'natedev', source, environment, prefix=prefix,
                                vulkaninfo=tools['vulkaninfo'], host=False)
            finally:
                if (inputs / 'machines').is_dir():
                    _ = shutil.move(inputs / 'machines', folder / 'machines')
                for name in ('request.json', WRAPPER.name):
                    remove_trial_file(inputs, inputs / name)
    manifest['state'] = 'prepared'
    write_json(folder / 'manifest.json', manifest)
    _ = host_trial_folder(folder)
    for path in folder.iterdir():
        if path.name in PREPARED_NAMES:
            continue
        if not path.is_symlink() and path.is_dir():
            remove_trial_folder(folder, path)
        else:
            remove_trial_file(folder, path)
    if inputs != folder:
        remove_trial_folder(inputs, inputs / 'source')


@dataclass(frozen=True)
class TestSample:
    status: int
    wall_s: float
    largest_process_peak_rss_kib: float


@dataclass(frozen=True)
class IncompleteTest:
    reason: str


@dataclass(frozen=True)
class MachineTestPair:
    first: TestSample | IncompleteTest
    second: TestSample | IncompleteTest

    def verdict(self) -> str:
        if isinstance(self.first, IncompleteTest) or isinstance(self.second, IncompleteTest):
            return 'incomplete'
        return 'flaky' if self.first.status != self.second.status else 'stable'


def sample(row: dict[str, object]) -> TestSample:
    if type(row['status']) is not int:
        raise ValueError('The test status must be an integer')
    values: list[float] = []
    for name in ('wall_s', 'largest_process_peak_rss_kib'):
        value = row[name]
        if isinstance(value, bool) or not isinstance(value, (float, int)) or not math.isfinite(value) or value < 0:
            raise ValueError('The test has an invalid ' + name)
        values.append(float(value))
    return TestSample(row['status'], values[0], values[1])


def comparison(baseline: MachineTestPair, candidate: MachineTestPair) -> str:
    if baseline.verdict() == 'flaky':
        return 'inconclusive'
    if baseline.verdict() == 'incomplete' or candidate.verdict() == 'incomplete':
        return 'incomplete'
    if candidate.verdict() == 'flaky':
        return 'flaky'
    assert isinstance(baseline.first, TestSample) and isinstance(candidate.first, TestSample)
    return 'same' if baseline.first.status == candidate.first.status else 'difference'


def read_run(folder: Path) -> dict[tuple[str, str], TestSample]:
    rows: dict[tuple[str, str], TestSample] = {}
    try:
        status = read_json(folder / 'run.json')['status']
        if type(status) is not int or status not in (0, 100) or not (folder / 'junit.xml').is_file():
            return rows
        for path in sorted((folder / 'samples').glob('*.json')):
            row = read_json(path)
            key = str(row['binary']), str(row['test'])
            if key in rows:
                raise ValueError('The run contains a duplicate test')
            rows[key] = sample(row)
    except (OSError, KeyError, ValueError):
        return {}
    return rows


def sample_columns(item: TestSample | IncompleteTest) -> tuple[str, str, str]:
    if isinstance(item, IncompleteTest):
        return 'missing', 'missing', 'missing'
    return str(item.status), str(item.wall_s), str(item.largest_process_peak_rss_kib)


def compare(folder: Path) -> str:
    manifest = read_json(folder / 'manifest.json')
    expected = read_json(folder / 'inventory.json')['tests']
    if not isinstance(expected, list):
        raise ValueError('The trial inventory must be a list')
    machines: dict[str, tuple[dict[tuple[str, str], TestSample], dict[tuple[str, str], TestSample]]] = {}
    hashes = mapping(manifest['sha256'])
    if digest(folder / 'inventory.json') != hashes['inventory.json']:
        raise ValueError('The inventory differs from the manifest')
    for machine in sorted((folder / 'machines').glob('*')):
        if not machine.is_dir():
            continue
        try:
            identity = read_json(machine / 'machine.json')
            valid = identity.get('commit') == manifest['commit'] and identity.get('archive_sha256') == hashes['hana-tests.tar.zst']
            _ = hardware_vulkan((machine / 'vulkan.txt').read_text())
        except (OSError, ValueError):
            valid = False
        machines[machine.name] = ((read_run(machine / '1'), read_run(machine / '2')) if valid else ({}, {}))
    missing = IncompleteTest('No completed test measurement')
    baseline = machines.get('natedev', ({}, {}))
    _ = machines.setdefault('natedev', ({}, {}))
    for name in mapping(mapping(manifest['limits'])['spot_max_usd_per_hour']):
        _ = machines.setdefault(name, ({}, {}))
    lines = ['# GPU size trial', '', 'Peak RSS means the kernel peak RSS of the largest single process of the test.',
             '', '| Binary | Test | Machine | Status 1 / 2 | Wall seconds 1 / 2 | Peak RSS KiB 1 / 2 | Result |',
             '|---|---|---|---|---|---|---|']
    for raw in cast(list[object], expected):
        test = mapping(raw)
        key = str(test['binary']), str(test['test'])
        base_pair = MachineTestPair(*(run.get(key, missing) for run in baseline))
        for name, runs in machines.items():
            pair = MachineTestPair(*(run.get(key, missing) for run in runs))
            verdict = pair.verdict() if name == 'natedev' else comparison(base_pair, pair)
            first, second = sample_columns(pair.first), sample_columns(pair.second)
            values = [value for pair_values in zip(first, second) for value in pair_values]
            escaped = [value.replace('|', '\\|').replace('\n', ' ') for value in (key[0], key[1], name)]
            lines.append('| ' + ' | '.join([*escaped, *(values[index] + ' / ' + values[index + 1]
                                                        for index in (0, 2, 4)), verdict]) + ' |')
    report = '\n'.join(lines) + '\n'
    _ = (folder / 'comparison.md').write_text(report)
    return report


def read_trial_manifest(folder: Path) -> tuple[dict[str, object], ValidatedManifestIdentity]:
    with (open_regular_input(folder / 'manifest.json') as descriptor,
          os.fdopen(descriptor, encoding='utf-8', closefd=False) as record):
        version = manifest_file_version(os.fstat(descriptor))
        manifest = mapping(cast(object, json.load(record)))
        if manifest_file_version(os.fstat(descriptor)) != version:
            raise ValueError('The GPU trial manifest changed while it was read')
    encoded = json.dumps(manifest, sort_keys=True).encode()
    return manifest, ValidatedManifestIdentity(ledger.text(manifest, 'trial'), hashlib.sha256(encoded).hexdigest(),
                                               version, trial_input_folder(folder, manifest))


def validate_prepared(folder: Path, *, allow_removed_before_upload: bool = False) -> ValidatedTrialManifest:
    manifest, identity = read_trial_manifest(folder)
    mode = nextest_request(manifest)
    if isinstance(mode, HanaGpuRequest):
        if any(not re.fullmatch(r'[0-9a-f]{40}', str(manifest[key])) for key in ('commit', 'tree')):
            raise ValueError('The prepared Hana source identity is invalid')
        if isinstance(mode.step, ArchiveRunStep):
            archive = mode.step.archive
            if (manifest['commit'], manifest['tree']) != (archive.commit, archive.tree):
                raise ValueError('The prepared Hana source differs from the archive source')
    if manifest.get('schema') not in (2, 3) or manifest.get('toolchain_source') != 'nix':
        raise ValueError('Prepare the trial again with the Nix toolchain and current GPU system module')
    if manifest.get('state') != 'prepared' or not re.fullmatch(r'[A-Za-z0-9_-]{1,128}', str(manifest['trial'])):
        raise ValueError('The trial folder has no completed preparation')
    inputs = identity.inputs
    receipt = folder / 'inputs-removed.json'
    completed = (receipt.is_file() and not receipt.is_symlink()
                 and not any(os.path.lexists(inputs / name) for name in RUN_INPUT_NAMES))
    cleanup_started = has_cleanup_authorization(folder, identity) or completed
    online_path = folder / 'online.json'
    allow_missing_run_inputs = allow_removed_before_upload
    if cleanup_started and not allow_missing_run_inputs and online_path.exists():
        online = read_json(online_path)
        allow_missing_run_inputs = (online.get('uploaded') is True or (
            isinstance(mode, GpuSizeComparison) and online.get('trial') == identity.trial_id
            and comparison_has_all_outcomes(folder, online)))
    for name, checksum in mapping(manifest['sha256']).items():
        if Path(name).name != name:
            raise ValueError('The manifest contains an invalid artifact name')
        try:
            actual = digest((inputs if name in RUN_INPUT_NAMES else folder) / name)
        except FileNotFoundError as error:
            if cleanup_started and name in RUN_INPUT_NAMES:
                if not allow_missing_run_inputs:
                    raise ValueError('The trial inputs were removed before upload; prepare another trial') from error
                continue
            report_kept_run_inputs(inputs, str(error))
            raise
        except (OSError, ValueError) as error:
            report_kept_run_inputs(inputs, str(error))
            raise
        if actual != checksum:
            raise ValueError('The prepared artifact differs from the manifest: ' + name)
    return ValidatedTrialManifest(manifest, identity)


def gpu_service_name(trial: str) -> str:
    return 'gpu-size-trial-' + hashlib.sha256(trial.encode()).hexdigest()[:24]


def full_gpu_regions(claims: Sequence[claim_state.HeldClaim], trial: str,
                     bookings: Sequence[ledger.GateReservation] = ()) -> set[str]:
    """Count each other run once per region, including its unsettled bookings."""
    holders: dict[str, set[str]] = {}
    for held in claims:
        if (region := held.record.get('gpu_region')) and held.record['claim_id'] != trial:
            holders.setdefault(region, set()).add(held.record['claim_id'])
    for row in bookings:
        if (isinstance(row.trial, ledger.GateTrialBudget) and row.trial.trial_id != trial
                and ledger.gate_is_open(row)):
            if not row.region:
                raise ValueError(EARLIER_GPU_BOOKING_OPEN)
            holders.setdefault(row.region, set()).add(row.trial.trial_id)
    limit = conf.read_or_repository('cloud_gate', missing_keys_from_repository=True).whole('hana_gpu_runs_per_region')
    return {region for region, runs in holders.items() if len(runs) >= limit}


def uses_regional_gpu_claim(trial: str) -> bool:
    return any(held.record['claim_id'] == trial and 'gpu_region' in held.record
               for held in claim_state.read_claims(gpu_claim_paths()))


@contextmanager
def regional_gpu_controller(directory: Path, trial: str) -> Generator[None]:
    """Run several regional workers and exclude the older trial modes."""
    execution = gpu_execution_lock(directory, trial)
    if execution == directory:
        raise ValueError('The regional Hana GPU trial has an invalid claim ID')
    directory.mkdir(parents=True, exist_ok=True)
    with (directory / 'controller.lock').open('a') as lock:
        fcntl.flock(lock, fcntl.LOCK_SH)
        with control_lock(execution):
            yield


def confirm_assigned_gpu_service(trial: str) -> None:
    """Retain the exact live claim before the service can launch a box."""
    paths = gpu_claim_paths()
    with claim_state.locked(paths.lock):
        for held in claim_state.read_claims(paths):
            record = held.record
            if record['claim_id'] != trial or 'remote_host' not in record:
                continue
            if (record.get('cleanup_pending')
                    or process_start.process_start(record['pid']) != process_start.Started(record['proc_start'])):
                break
            cloud_gate.save(held.path, dict(record, cleanup_pending=True))
            return
    raise ValueError('The Hana GPU service has no live claim')


def assigned_gpu_cleanup_pending(trial: str) -> bool:
    paths = gpu_claim_paths()
    with claim_state.locked(paths.lock):
        return any(held.record['claim_id'] == trial and held.record.get('cleanup_pending')
                   for held in claim_state.read_claims(paths))


def request_assigned_gpu_cleanup(trial: str) -> None:
    """Request reconciliation for a retained GPU claim without waiting for cleanup."""
    try:
        directory = target_config.ssh_target_state_directory('aws')
        if isinstance(key_refusal.read(directory), key_refusal.KeyRefused):
            return
        with idle_gpu_worker(assigned_gpu_controller_lock(directory, trial)):
            rows = read_assigned_gpu_bookings(directory, trial)
        now = int(time.time())
        if not any(cloud_gate.cleanup_due(row, now) for row in rows):
            return
    except (OSError, ValueError, RuntimeError):
        return
    try:
        cloud_gate.start_reconcile_service(cloud_gate.reconcile_command(directory, start_only=True),
            cloud_gate.settings().number('api_timeout_s'), existing_unit='cloud-gate-reconcile')
    except (OSError, ValueError, RuntimeError, KeyError, TypeError, ArithmeticError, subprocess.SubprocessError) as error:
        cloud_gate_run.warn_reconcile_start_once(trial, error)


def stop_assigned_gpu_service(trial: str) -> int:
    command = ['systemctl', '--user']
    if not assigned_gpu_cleanup_pending(trial):
        command.append('--no-block')
    elif gpu_trial_records.assigned_gpu_cleanup_confirmed(trial):
        return 0
    unit = gpu_service_name(trial) + '.service'
    stopped = subprocess.run([*command, 'stop', unit], stderr=subprocess.PIPE, text=True, check=False,
                             env=process_stop.user_systemd_environment())
    if stopped.returncode == 5:
        return 0
    if stopped.stderr:
        _ = sys.stderr.write(stopped.stderr)
    return stopped.returncode


def start_service(folder: Path, directory: Path, settings_path: Path,
                  execute: Callable[[Sequence[str]], int], *, assigned: bool = False) -> int:
    if isinstance(key_refusal.read(directory), key_refusal.KeyRefused):
        raise ValueError(key_refusal.REFUSED_REASON)
    folder = host_trial_folder(folder)
    with held_trial(folder):
        prepared = validate_prepared(folder)
        trial = prepared.identity.trial_id
        require_trial_folder_name(folder, trial)
        arguments = ['--worker', str(folder), '--directory', str(directory), '--settings', str(settings_path)]
        if assigned:
            arguments.append('--assigned')
        command = cloud_gate_run.service_command('scripts.aws_target.gpu_size_trial', arguments, gpu_service_name(trial))
        if not os.environ.get('BUILDLOG_UNIT') and (unit := gate.aws_run_unit(admission_records.request_owner(""))):
            command.insert(1, f'--setenv=BUILDLOG_UNIT={unit}')
        if assigned and 'BUILD_TARGETS_STATE_DIR' in os.environ:
            command.insert(1, f'--setenv=BUILD_TARGETS_STATE_DIR={target_config.build_targets_state_root()}')
        if isinstance(nextest_request(prepared.fields), HanaGpuRequest):
            command = ['--working-directory=' + str(ROOT) if arg.startswith('--working-directory=') else arg
                       for arg in command]
        return execute(command)


class GpuTestCounts(TypedDict, total=False):
    tests_done: int
    tests_total: int


def gpu_memory_sample() -> dict[str, int]:
    """Read system RAM use in bytes for the guest progress report."""
    try:
        memory: dict[str, int] = {}
        with Path('/proc/meminfo').open() as stream:
            for entry in stream:
                name, _, value = entry.partition(':')
                if name in ('MemTotal', 'MemAvailable'):
                    memory[name] = int(value.split()[0])
                if len(memory) == 2:
                    used = memory['MemTotal'] - memory['MemAvailable']
                    return {'ram_used_bytes': used * 1024} if used >= 0 else {}
    except (OSError, ValueError, IndexError):
        pass
    return {}


def _record_gpu_progress_sent(root: Path) -> None:
    marker = root / 'progress-sent'
    try:
        if not marker.is_file():
            marker.touch(exist_ok=False)
    except OSError as error:
        try:
            print(f'Cannot write the GPU progress marker: {error}', file=sys.stderr, flush=True)
        finally:
            # The upload can run in a reporter thread.
            os._exit(1)


def upload_gpu_progress(root: Path, links: dict[str, object], step: str, line: str = '', *,
                        deadline: float = math.inf, **counts: Unpack[GpuTestCounts]) -> None:
    url = links.get('progress')
    if not isinstance(url, str):
        return
    try:
        path = root / 'progress.json'
        write_json(path, {'step': step, 'at': int(time.time()), 'line': line, **gpu_memory_sample(), **counts})
        timeout = min(GPU_PROGRESS_UPLOAD_TIMEOUT_SECONDS, deadline - time.monotonic())
        if timeout <= 0:
            return
        upload = subprocess.run(['curl', '--fail', '--silent', '--max-time', str(timeout),
                                 '--output', os.devnull, '--write-out', '%{http_code}', '-T', str(path), url],
                                check=True, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                                timeout=timeout if deadline < math.inf else None)
    except (OSError, ValueError, subprocess.SubprocessError):
        return
    if re.fullmatch(rb'2[0-9]{2}', upload.stdout):
        _record_gpu_progress_sent(root)


def gpu_test_counts(frame: bytes) -> GpuTestCounts:
    if match := GPU_NEXTEST_COUNTER.search(frame):
        try:
            done, total = int(match[1]), int(match[2])
        except ValueError:
            return {}
        if total > 0 and done <= total:
            return {'tests_done': done, 'tests_total': total}
    return {}


@final
class GpuCargoProgress:
    def __init__(self, step: str, *, track_tests: bool) -> None:
        self.step = step
        self.track_tests = track_tests
        self.counts: GpuTestCounts = {}
        self.offset = 0
        self.partial_line = b''
        self.starting = re.compile(rb'^[ \t]*Starting \d+ tests? across', re.MULTILINE)

    def read(self, descriptor: int, exited: Callable[[], bool]) -> str:
        try:
            end = os.fstat(descriptor).st_size
            while self.track_tests and self.offset < end and not exited():
                chunk = os.pread(descriptor, min(end - self.offset, NEXTEST_LOG_TAIL_CHUNK_BYTES), self.offset)
                if not chunk:
                    break
                self.offset += len(chunk)
                pending = self.partial_line + chunk
                if self.step == 'build start' and self.starting.search(pending):
                    self.step = 'test start'
                frames = pending.split(b'\n')
                self.partial_line = frames.pop()[-4096:]
                for frame in frames:
                    if counts := gpu_test_counts(frame):
                        self.counts = counts
            tail = os.pread(descriptor, min(end, 4096), max(0, end - 4096))
        except OSError:
            return ''
        lines = tail.decode('utf-8', errors='replace').splitlines()
        return next((line.strip()[:200] for line in reversed(lines) if line.strip()), '')


def upload_final_gpu_progress(root: Path, links: dict[str, object], stderr: str, deadline: float) -> None:
    for line in reversed(stderr.splitlines()):
        if time.monotonic() >= deadline:
            return
        if counts := gpu_test_counts(line.encode()):
            upload_gpu_progress(root, links, 'test start', line.strip()[:200], deadline=deadline, **counts)
            return


def toml_value(value: object) -> str:
    if isinstance(value, dict):
        fields = ', '.join(f'{toml_value(key)} = {toml_value(item)}' for key, item in mapping(cast(object, value)).items())
        return '{ ' + fields + ' }'
    if isinstance(value, list):
        return '[' + ', '.join(toml_value(item) for item in cast(list[object], value)) + ']'
    if isinstance(value, str):
        return json.dumps(value, ensure_ascii=False).replace('\x7f', r'\u007f')
    if isinstance(value, bool):
        return 'true' if value else 'false'
    if isinstance(value, (date, local_time)):
        return value.isoformat()
    if isinstance(value, (int, float)):
        return str(value)
    raise ValueError('Unsupported TOML value')


def hana_junit_arguments(root: Path, source: Path, report: Path) -> list[str]:
    """Set the report path in a copy of the repository config."""
    config = source / '.config' / 'nextest.toml'
    try:
        text = config.read_text() if config.is_file() else ''
        fields = mapping(cast(object, tomllib.loads(text)))
        profiles = mapping(fields.setdefault('profile', {}))
        _ = profiles.setdefault('default', {})
        for profile in profiles.values():
            junit = mapping(mapping(profile).setdefault('junit', {}))
            junit['path'] = str(report)
        report.unlink(missing_ok=True)
        private_config = root / 'nextest.toml'
        _ = private_config.write_text(''.join(f'{toml_value(key)} = {toml_value(value)}\n'
                                              for key, value in fields.items()))
    except (OSError, ValueError):
        return []
    return ['--config-file', str(private_config)]


def record_junit_start(path: Path, steps: dict[str, float]) -> None:
    with suppress(OSError, ValueError, ElementTree.ParseError, StopIteration):
        with open_regular_input(path) as descriptor, os.fdopen(descriptor, 'rb', closefd=False) as report:
            _, root = cast(tuple[str, ElementTree.Element], next(ElementTree.iterparse(report, events=('start',))))
            if root.tag == 'testsuites':
                started = aws_timestamp(root.get('timestamp'))
                if started != 'unreported' and steps['build start'] <= started <= steps['end']:
                    steps['test start'] = started


def archive_transfer(operation: str, deadline: float, *arguments: str, body: str = '') -> str:
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise ValueError(operation + ': the transfer reached its deadline')
    try:
        response = subprocess.run(['curl', '-q', '--fail', '--silent', '--max-time', str(remaining),
                                   '--write-out', '\n%{response_code}', *arguments],
                                  input=body, capture_output=True, text=True, check=True, timeout=remaining).stdout
    except subprocess.TimeoutExpired:
        raise ValueError(operation + ': the transfer reached its deadline') from None
    except subprocess.CalledProcessError as error:
        raise ValueError(f'{operation}: curl exited with status {error.returncode}') from None
    except OSError as error:
        raise ValueError(f'{operation}: {error.strerror}') from None
    output, _, status = response.rpartition('\n')
    if not re.fullmatch(r'2[0-9]{2}', status):
        raise ValueError(f'{operation}: unexpected HTTP status {status}')
    return output


def upload_hana_archive(path: Path, size: int, links: dict[str, object]) -> tuple[str, float]:
    single_put = size <= ARCHIVE_SINGLE_PUT_BYTES
    checksum = digest(path) if single_put else ''
    started = time.monotonic()
    deadline = started + max(0, int(str(links['archive_stop_at'])) - time.time())
    if single_put:
        _ = archive_transfer('Upload the archive', deadline, '-T', str(path), str(links['archive_put']))
    else:
        checksum = upload_hana_archive_parts(path, size, links, deadline)
    headers = archive_transfer('Check the stored archive', deadline, '--head', str(links['archive_head']))
    response_headers = headers.rstrip().split('\n\n')[-1]
    lengths = list(re.finditer(r'^content-length:[ \t]*([0-9]+)[ \t]*$', response_headers,
                               re.IGNORECASE | re.MULTILINE))
    if len(lengths) != 1 or int(lengths[0][1]) != size:
        raise ValueError('The stored archive size differs from the local archive size')
    return checksum, (time.monotonic() - started) / 60


def archive_part_count(size: int) -> int:
    return (size + ARCHIVE_PART_BYTES - 1) // ARCHIVE_PART_BYTES


def download_hana_archive(path: Path, archive: dict[str, object], links: dict[str, object],
                          started: float, deadline: float) -> float:
    size = int(str(archive['archive_bytes']))
    _ = archive_transfer('Download the archive', deadline, '--max-filesize', str(size),
                         '-o', str(path), str(links['archive_get']))
    minutes = (time.monotonic() - started) / 60
    if path.stat().st_size != size:
        raise ValueError('The downloaded Hana archive has the wrong size')
    # Use a process so a blocked checksum cannot delay the result.
    with open_regular_input(path) as descriptor:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise ValueError('The Hana archive checksum reached its deadline')
        try:
            checksum = subprocess.run([sys.executable, '-c',
                "import hashlib, sys; print(hashlib.file_digest(sys.stdin.buffer, 'sha256').hexdigest())"],
                stdin=descriptor, capture_output=True, text=True, check=True, timeout=remaining).stdout.strip()
        except subprocess.TimeoutExpired:
            raise ValueError('The Hana archive checksum reached its deadline') from None
        except subprocess.CalledProcessError as error:
            raise ValueError(f'The Hana archive checksum exited with status {error.returncode}') from None
    if checksum != archive['archive_sha256']:
        raise ValueError('The downloaded Hana archive has the wrong checksum')
    return minutes


def upload_hana_archive_parts(path: Path, size: int, links: dict[str, object], deadline: float) -> str:
    progress = path.with_name('progress.json')
    write_json(progress, {'step': ARCHIVE_MULTIPART_STEP, 'at': int(time.time()), 'line': str(size)})
    _ = archive_transfer('Request multipart links', deadline, '-T', str(progress), str(links['progress']))
    _record_gpu_progress_sent(progress.parent)
    # Leave time to publish the measurements if the worker cannot supply the links.
    plan_deadline = min(deadline, time.monotonic() + int(str(links['archive_plan_wait_seconds'])))
    plan_json = archive_transfer('Read multipart links', plan_deadline, '--retry', '30', '--retry-delay', '2',
                                 '--retry-all-errors', '--retry-max-time', str(max(1, plan_deadline - time.monotonic())),
                                 str(links['archive_plan']))
    plan = mapping(cast(object, json.loads(plan_json)))
    if 'error' in plan:
        raise ValueError(str(plan['error']))
    part_file = path.with_name('archive.part')
    try:
        parts = string_list(plan['parts'])
        if len(parts) != archive_part_count(size):
            raise ValueError('The archive multipart plan has the wrong number of parts')
        completed = ElementTree.Element('CompleteMultipartUpload')
        checksum = hashlib.sha256()
        with path.open('rb') as archive:
            for number, url in enumerate(parts, 1):
                length = min(ARCHIVE_PART_BYTES, size - (number - 1) * ARCHIVE_PART_BYTES)
                chunk = archive.read(length)
                if len(chunk) != length:
                    raise ValueError('The archive ended before all parts were read')
                _ = part_file.write_bytes(chunk)
                headers = archive_transfer(f'Upload archive part {number}', deadline, '-D', '-', '-o', '/dev/null',
                                           '-T', str(part_file), url)
                etag = re.search(r'^etag:[ \t]*(\S+)', headers, re.IGNORECASE | re.MULTILINE)
                if etag is None:
                    raise ValueError(f'Archive part {number} has no ETag')
                part = ElementTree.SubElement(completed, 'Part')
                ElementTree.SubElement(part, 'PartNumber').text = str(number)
                ElementTree.SubElement(part, 'ETag').text = etag[1]
                checksum.update(chunk)
        response = archive_transfer('Complete the archive upload', deadline, '-X', 'POST', '-H',
                                    'Content-Type: application/xml', '--data-binary', '@-', str(plan['complete']),
                                    body=ElementTree.tostring(completed, encoding='unicode'))
        result = ElementTree.fromstring(response)
        if result.tag.split('}')[-1] != 'CompleteMultipartUploadResult':
            raise ValueError('S3 did not complete the archive upload (' + str(result.findtext('./{*}Code') or 'no code') + ')')
        return checksum.hexdigest()
    except (ValueError, OSError, KeyError, ElementTree.ParseError):
        with suppress(ValueError, KeyError):
            _ = archive_transfer('Abort the archive upload', time.monotonic() + 5, '-X', 'DELETE', str(plan['abort']))
        raise
    finally:
        with suppress(OSError):
            part_file.unlink(missing_ok=True)


def wait_for_measured_cargo(process: subprocess.Popen[bytes], root: Path, links: dict[str, object],
                            stderr_fd: int, started: float, progress_seconds: int, progress: GpuCargoProgress,
                            deadline: float) -> tuple[int, float]:
    finished = Event()

    def publish_progress() -> None:
        while not finished.wait(progress_seconds):
            line = progress.read(stderr_fd, finished.is_set)
            if not finished.is_set():
                upload_gpu_progress(root, links, progress.step, line, deadline=deadline, **progress.counts)

    reporter = Thread(target=publish_progress)
    reporter.start()
    try:
        try:
            status = process.wait(timeout=deadline - time.monotonic() if deadline < math.inf else None)
        except subprocess.TimeoutExpired:
            # The second SIGTERM tells nextest to kill its remaining test groups.
            for _ in range(2):
                process.terminate()
                try:
                    _ = process.wait(timeout=ARCHIVE_RUN_SIGNAL_GRACE_SECONDS)
                    break
                except subprocess.TimeoutExpired:
                    pass
            with suppress(ProcessLookupError):
                send_process_group(process.pid, signal.SIGKILL)
            _ = process.wait()
            _ = os.write(stderr_fd, ('\n' + ARCHIVE_RUN_DEADLINE_REASON + '\n').encode())
            status = ARCHIVE_RUN_DEADLINE_EXIT
        return status, (time.monotonic() - started) / 60
    finally:
        finished.set()
        reporter.join()


def nextest_options(arguments: Sequence[str]) -> tuple[list[str], list[str], list[str]]:
    build_options = arguments[:arguments.index('--')] if '--' in arguments else arguments
    locked = [] if '--locked' in build_options or '--frozen' in build_options else ['--locked']
    offline = [] if '--offline' in build_options or '--frozen' in build_options else ['--offline']
    empty_policy = [] if '--no-tests=warn' in build_options else ['--no-tests', 'fail']
    return locked, offline, empty_policy


def run_hana_nextest(root: Path, source: Path, manifest: dict[str, object], links: dict[str, object],
                     environment: dict[str, str], steps: dict[str, float], *, deadline: float = math.inf,
                     require_hardware_vulkan: bool = True) -> dict[str, object]:
    if require_hardware_vulkan:
        _ = hardware_vulkan(checked(['vulkaninfo', '--summary'], source, environment=environment))
    request = mapping(manifest['hana_nextest'])
    arguments = string_list(request['arguments'])
    verb = str(request.get('hana_cargo', ''))
    is_archive = request.get(HANA_ARCHIVE) is True
    is_archive_run = HANA_ARCHIVE_RUN in request
    locked, offline, empty_policy = nextest_options(arguments)
    target = root / 'target'
    if not is_archive_run:
        target.mkdir()
    environment.update(CARGO_TARGET_DIR=str(target), NEXTEST_EXPERIMENTAL_LIBTEST_JSON='1')
    cargo = environment.get('GPU_TRIAL_CARGO', 'cargo')
    report = root / 'hana-run.xml'
    junit_arguments: list[str] = []
    archive = root / HANA_ARCHIVE_NAME
    result: dict[str, object] = {'attempt': links['attempt'], 'commit': manifest['commit'], 'tree': manifest['tree']}
    archive_run: dict[str, object] = {}
    if is_archive_run:
        archive_run.update(test_minutes=0.0, storage_cost_usd=links['archive_storage_cost_usd'])
        result['archive_run'] = archive_run
        upload_gpu_progress(root, links, 'archive download', deadline=deadline)
        started = time.monotonic()
        try:
            archive_run['download_minutes'] = download_hana_archive(
                archive, mapping(request[HANA_ARCHIVE_RUN]), links, started, deadline)
        except (ValueError, OSError) as error:
            archive_run['download_minutes'] = (time.monotonic() - started) / 60
            return {**result, 'exit_code': 1, 'stdout': '', 'stderr': str(error)}
    if is_archive:
        command = [cargo, 'nextest', 'archive', '--workspace', '--archive-file', str(archive), *locked, *offline,
                   '--color', 'never']
    elif verb:
        if verb == 'doc':
            environment['RUSTDOCFLAGS'] = '-D warnings'
        command = [cargo, verb, *locked, *offline, '--color', 'never', *arguments]
    else:
        environment.update(read_test_environment(request.get(HANA_TEST_ENVIRONMENT, {})))
        if is_archive_run:
            location = ['--archive-file', str(archive), '--workspace-remap', str(source), '--extract-to', str(root)]
        else:
            location = [*locked, *offline, '--target-dir', str(target)]
            junit_arguments = hana_junit_arguments(root, source, report)
        command = [cargo, 'nextest', 'run', *location, *empty_policy, '--color', 'never',
                   '--message-format', 'libtest-json', '--message-format-version', '0.1',
                   *junit_arguments, *arguments]
    # Let Cargo set the job count from the CPUs available to its process.
    _ = environment.pop('CARGO_BUILD_JOBS', None)
    progress_seconds = int(str(links['progress_seconds']))
    tail_bytes = 4096
    step = 'test start' if is_archive_run else 'build start'
    progress = GpuCargoProgress(step, track_tests=not verb and not is_archive)

    def record_exit(process: subprocess.Popen[bytes]) -> int:
        status = process.wait()
        steps['end'] = time.time()
        return status

    with (root / 'stdout').open('w+b') as stdout, (root / 'stderr').open('w+b') as stderr:
        upload_gpu_progress(root, links, step, deadline=deadline)
        measured = is_archive or is_archive_run
        started = time.monotonic()
        if started >= deadline:
            return {**result, 'exit_code': ARCHIVE_RUN_DEADLINE_EXIT, 'stdout': '', 'stderr': ARCHIVE_RUN_DEADLINE_REASON}
        steps[step] = time.time()
        command_minutes = 0.0
        with subprocess.Popen(command, cwd=source, env=environment, stdout=stdout, stderr=stderr,
                              start_new_session=is_archive_run) as process:
            if measured:
                status, command_minutes = wait_for_measured_cargo(
                    process, root, links, stderr.fileno(), started, progress_seconds, progress, deadline)
                steps['end'] = steps[step] + command_minutes * 60
            else:
                with ThreadPoolExecutor(max_workers=1) as observers:
                    exit_status = observers.submit(record_exit, process)
                    while True:
                        try:
                            status = exit_status.result(timeout=progress_seconds)
                            break
                        except TimeoutError:
                            line = progress.read(stderr.fileno(), exit_status.done)
                            if not exit_status.done():
                                upload_gpu_progress(root, links, progress.step, line, deadline=deadline, **progress.counts)
        if status < 0 and not measured:
            raise ValueError(f'Cargo {verb or "nextest"} stopped on signal {-status}')
        if status == 4 and not verb and not measured:
            raise ValueError('Cargo nextest selected no tests')
        if junit_arguments:
            record_junit_start(report, steps)
        # Read only the bytes present when Cargo exits.
        with (root / 'stdout').open('rb') as output, (root / 'stderr').open('rb') as errors:
            stdout_size = os.fstat(output.fileno()).st_size
            stderr_size = os.fstat(errors.fileno()).st_size
            if is_archive:
                _ = output.seek(max(0, stdout_size - tail_bytes))
                _ = errors.seek(max(0, stderr_size - tail_bytes))
            saved_stdout = output.read(stdout_size - output.tell())
            saved_stderr = errors.read(stderr_size - errors.tell())
        result.update(exit_code=status if status >= 0 else 128 - status,
                      stdout=saved_stdout.decode('utf-8', errors='replace'),
                      stderr=saved_stderr.decode('utf-8', errors='replace'))
    if is_archive_run:
        archive_run['test_minutes'] = command_minutes
    if is_archive and status == 0:
        size = archive.stat().st_size
        if size == 0:
            raise ValueError('Cargo nextest made an empty archive')
        evidence = {'archive_bytes': size, 'archive_gb': size / 10**9, 'archive_minutes': command_minutes,
                    'archive_s3_key': links['archive_key'], 'archive_region': links['archive_region'],
                    'archive_upload_error': ARCHIVE_UPLOAD_INTERRUPTED}
        report = root / ARCHIVE_BUILD_REPORT
        try:
            write_json(report, {'status': 'complete', 'nextest': {**result, 'exit_code': 1, 'archive': evidence}})
            _ = archive_transfer('Publish archive measurements', time.monotonic() + GPU_PROGRESS_UPLOAD_TIMEOUT_SECONDS,
                                 '-T', str(report), str(links['archive_build']))
            checksum, upload_minutes = upload_hana_archive(archive, size, links)
        except (ValueError, OSError, KeyError, ElementTree.ParseError) as error:
            evidence['archive_upload_error'] = str(error)
            result['exit_code'] = 1
        else:
            evidence.update(archive_upload_error='', archive_bucket=links['archive_bucket'],
                            archive_sha256=checksum, archive_upload_minutes=upload_minutes)
        result['archive'] = evidence
    return result


GUEST = r'''
root = Path('/var/lib/gpu-size-trial')
if sys.argv[1:] == ['--measure-output-sizes']:
    print(json.dumps(gpu_output_sizes(root / 'target', root / 'hana-tests.tar.zst')))
    sys.exit(0)
os.chdir(root)
links = read_json(root / 'links.json')
deadline = math.inf
if 'archive_get' in links:
    deadline = time.monotonic() + (int(str(links['archive_stop_at'])) - time.time()) - ARCHIVE_RUN_RESULT_PREPARE_SECONDS
upload_gpu_progress(root, links, 'runner start', deadline=deadline)
manifest = read_json(root / 'manifest.json')


def transfer(operation, *arguments):
    try:
        subprocess.run(['curl', '--fail', '--silent', *arguments], check=True, stderr=subprocess.DEVNULL)
    except (OSError, subprocess.SubprocessError) as error:
        raise ValueError(operation + ': ' + type(error).__name__) from None


def publish(run):
    machine = run.parent
    bundle = root / ('result-' + run.name + '.tar.gz')
    with tarfile.open(bundle, 'w:gz') as output:
        for name in ('machine.json', 'vulkan.txt'):
            output.add(machine / name, arcname='machines/' + machine.name + '/' + name)
        for name in ('samples', 'run.json', 'junit.xml', 'nextest.log', 'nextest.toml'):
            path = run / name
            if path.exists():
                output.add(path, arcname='machines/' + machine.name + '/' + run.name + '/' + name)
    transfer('Upload GPU run result', '--max-time', '60', '-T', str(bundle), str(links['result-' + run.name]))


status = 'incomplete'
reason = ''
result = {}
steps = {}
try:
    setup = read_json(root / 'setup.json')
    setup['runner_start'] = time.time()
    setup['boot_seconds'] = setup['boot'] - float(links['started'])
    setup['import_seconds'] = setup['import_end'] - setup['import_start']
    setup['reboot_seconds'] = setup['runner_start'] - setup['reboot']
    setup['setup_seconds'] = setup['runner_start'] - float(links['started'])
    write_json(root / 'setup.json', setup)
    if 'hana_nextest' in manifest:
        steps = {'launch': setup['boot'], 'import': setup['import_start']}
        # Read cached EC2 metadata for the launch time.
        for metadata_path in ('/etc/ec2-metadata/instance-identity-document', '/run/cloud-init/instance-data.json'):
            with suppress(OSError, ValueError, KeyError, RecursionError):
                metadata = read_json(Path(metadata_path))
                if 'ds' in metadata:
                    ds = mapping(metadata['ds'])
                    identity = mapping(mapping(ds['dynamic'])['instance-identity'])
                    metadata = mapping(identity['document'])
                launched_at = aws_timestamp(metadata.get('pendingTime'))
                if launched_at != 'unreported' and 0 <= launched_at <= setup['boot']:
                    steps['launch'] = launched_at
                    break
    if 'hana_nextest' not in manifest:
        transfer('Download GPU archive', '--max-time', '120', str(links['archive']),
                 '-o', str(root / 'hana-tests.tar.zst'))
    for name, checksum in mapping(manifest['sha256']).items():
        if Path(name).name != name or digest(root / name) != checksum:
            raise ValueError('The artifact differs from the manifest: ' + name)
    source = root / 'source'
    source.mkdir()
    with tarfile.open(root / 'source.tar') as archive:
        archive.extractall(source, filter='data')
    version = subprocess.check_output(['cargo', 'nextest', '--version'], text=True).strip()
    if version != manifest['nextest']:
        raise ValueError('The box nextest version differs from the prepared version')
    environment = trial_environment()
    environment['CARGO_HOME'] = str(root / 'cargo-home')
    if 'hana_nextest' in manifest:
        verify_hana_nextest(source, version)
        result['nextest'] = run_hana_nextest(root, source, manifest, links, environment, steps,
                                           deadline=deadline, require_hardware_vulkan=REQUIRE_HARDWARE_VULKAN)
    else:
        measure_machine(root, str(links['instance_type']), source, environment, prefix=(), publish=publish, host=False)
    status = 'complete'
except Exception as error:
    reason = str(error)
finally:
    finished = root / 'finished.json'
    finished_at = time.time()
    if steps:
        steps.setdefault('end', finished_at)
        result['steps'] = steps
    sizes_url = links.get('sizes')
    if isinstance(sizes_url, str):
        result['sizes_follow'] = True
    elif 'hana_nextest' not in manifest:
        result.update(gpu_output_sizes(root / 'target', root / 'hana-tests.tar.zst'))
    write_json(finished, {'status': status, 'reason': reason,
                         'setup': read_json(root / 'setup.json'), 'finished': finished_at, **result})
    transfer('Upload GPU final result', '--max-time', '60', '-T', str(finished), str(links['finished']))
    if result.get('sizes_follow'):
        with suppress(OSError, ValueError, subprocess.SubprocessError):
            measured = subprocess.check_output([sys.executable, __file__, '--measure-output-sizes'],
                                               timeout=GPU_SIZE_SCAN_SECONDS)
            sizes = root / 'sizes.json'
            sizes.write_bytes(measured)
            transfer('Upload GPU output sizes', '--max-time', str(GPU_SIZE_UPLOAD_SECONDS), '-T', str(sizes), sizes_url)
    if 'nextest' in result:
        request = mapping(manifest['hana_nextest'])
        if not request.get('hana_cargo') and request.get(HANA_ARCHIVE) is not True:
            report = mapping(result['nextest'])
            upload_final_gpu_progress(root, links, str(report['stderr']), deadline)
'''


def _same_guest_code(candidate: CodeType, imported: CodeType) -> bool:
    if (candidate != imported or candidate.co_exceptiontable != imported.co_exceptiontable
            or candidate.co_flags != imported.co_flags):
        return False
    return all(_same_guest_code(left, right) for left, right in
               zip(cast(tuple[object, ...], candidate.co_consts), cast(tuple[object, ...], imported.co_consts))
               if isinstance(left, CodeType) and isinstance(right, CodeType))


def _guest_source_error(filename: str) -> ValueError:
    return ValueError(f'GpuGuestSourceMismatch: The GPU guest source differs from the imported code ({Path(filename).name}).')


def _compile_guest_source(source: str | _GuestSourceUnavailable, filename: str) -> tuple[ast.Module, CodeType]:
    if isinstance(source, _GuestSourceUnavailable):
        raise _guest_source_error(filename)
    try:
        tree = ast.parse(source, filename)
        return tree, compile(tree, filename, 'exec', dont_inherit=True)
    except SyntaxError as error:
        raise _guest_source_error(filename) from error


def _guest_definitions(source: str, tree: ast.Module) -> dict[str, str]:
    lines = StringIO(source).readlines()
    return {node.name: ''.join(lines[(node.decorator_list or [node])[0].lineno - 1:node.end_lineno])
            for node in tree.body if isinstance(node, (ast.FunctionDef, ast.ClassDef))}


def _check_signal_source(tree: ast.Module, compiled: CodeType, function: FunctionType) -> None:
    name = function.__name__
    definitions = [node for node in tree.body if isinstance(node, ast.FunctionDef) and node.name == name]
    codes = [code for code in cast(tuple[object, ...], compiled.co_consts)
             if isinstance(code, CodeType) and code.co_name == name]
    if len(definitions) == 1 and len(codes) == 1:
        node, = definitions
        code, = codes
        args = (*node.args.posonlyargs, *node.args.args, *node.args.kwonlyargs)
        annotations = {arg.arg: ast.unparse(arg.annotation) for arg in args if arg.annotation is not None}
        if node.returns is not None:
            annotations['return'] = ast.unparse(node.returns)
        if (not node.decorator_list and not node.args.defaults and not any(node.args.kw_defaults)
                and annotations == function.__annotations__ and _same_guest_code(code, function.__code__)):
            return
    raise _guest_source_error(function.__code__.co_filename)


@cache
def _verified_guest_definitions() -> str:
    filename = _IMPORTED_GPU_CODE.co_filename
    tree, compiled = _compile_guest_source(_GPU_SOURCE, filename)
    # The module code includes decorators, defaults, and class bodies.
    if not _same_guest_code(compiled, _IMPORTED_GPU_CODE):
        raise _guest_source_error(filename)
    assert isinstance(_GPU_SOURCE, str)
    gpu = _guest_definitions(_GPU_SOURCE, tree)
    record_code = gpu_trial_records.IMPORTED_RECORD_CODE
    record_tree, compiled = _compile_guest_source(_RECORD_SOURCE, record_code.co_filename)
    if not _same_guest_code(compiled, record_code):
        raise _guest_source_error(record_code.co_filename)
    assert isinstance(_RECORD_SOURCE, str)
    records = _guest_definitions(_RECORD_SOURCE, record_tree)
    signal_file = check_process_group.__code__.co_filename
    tree, compiled = _compile_guest_source(_SIGNAL_SOURCE, signal_file)
    functions = (check_process_group, _send_checked_group, send_process_group)
    for function in functions:
        _check_signal_source(tree, compiled, function)
    assert isinstance(_SIGNAL_SOURCE, str)
    signals = _guest_definitions(_SIGNAL_SOURCE, tree)
    record_names = ('mapping', 'read_json', 'open_regular_input', 'string_list')
    names = ('write_json', 'digest', 'checked', 'hardware_vulkan',
             'trial_environment', '_trial_entry', 'remove_trial_folder', 'archive_arguments', 'junit_config',
             'no_publish', 'gpu_output_sizes', 'measure_machine', 'verify_hana_nextest',
             'gpu_memory_sample', '_record_gpu_progress_sent', 'upload_gpu_progress', 'gpu_test_counts',
             'GpuCargoProgress', 'upload_final_gpu_progress',
             'read_test_environment', 'aws_timestamp', 'toml_value', 'hana_junit_arguments', 'record_junit_start',
             'archive_transfer', 'archive_part_count', 'download_hana_archive', 'upload_hana_archive_parts',
             'upload_hana_archive', 'wait_for_measured_cargo', 'nextest_options', 'run_hana_nextest')
    return '\n'.join([*(records[name] for name in record_names), *(gpu[name] for name in names),
                      *(signals[function.__name__] for function in functions)])


def guest_program(*, require_hardware_vulkan: bool = True) -> str:
    return ('from __future__ import annotations\n'
            + 'from pathlib import Path\nfrom collections.abc import Callable, Generator, Mapping, Sequence\n'
            + 'from contextlib import contextmanager, suppress\n'
            + 'from concurrent.futures import ThreadPoolExecutor\nfrom datetime import date, datetime, time as local_time\n'
            + 'from threading import Event, Thread\n'
            + 'from typing import cast, final\nfrom xml.etree import ElementTree\n'
            + 'import hashlib, json, math, os, re, shlex, shutil, signal, stat, subprocess, sys, tarfile, time, tomllib\n'
            + f'GPU_PROGRESS_UPLOAD_TIMEOUT_SECONDS = {GPU_PROGRESS_UPLOAD_TIMEOUT_SECONDS}\n'
            + f'NEXTEST_LOG_TAIL_CHUNK_BYTES = {NEXTEST_LOG_TAIL_CHUNK_BYTES}\n'
            + f'GPU_NEXTEST_COUNTER = re.compile({GPU_NEXTEST_COUNTER.pattern!r})\n'
            + f'ARCHIVE_RUN_RESULT_PREPARE_SECONDS = {ARCHIVE_RUN_RESULT_PREPARE_SECONDS}\n'
            + f'ARCHIVE_RUN_SIGNAL_GRACE_SECONDS = {ARCHIVE_RUN_SIGNAL_GRACE_SECONDS}\n'
            + f'ARCHIVE_RUN_DEADLINE_EXIT = {ARCHIVE_RUN_DEADLINE_EXIT}\n'
            + f'ARCHIVE_RUN_DEADLINE_REASON = {ARCHIVE_RUN_DEADLINE_REASON!r}\n'
            + f'GPU_SIZE_SCAN_SECONDS = {GPU_SIZE_SCAN_SECONDS}\n'
            + f'GPU_SIZE_UPLOAD_SECONDS = {GPU_SIZE_UPLOAD_SECONDS}\n'
            + f'HANA_TEST_ENVIRONMENT = {HANA_TEST_ENVIRONMENT!r}\n'
            + f'HANA_ARCHIVE = {HANA_ARCHIVE!r}\nHANA_ARCHIVE_NAME = {HANA_ARCHIVE_NAME!r}\n'
            + f'HANA_ARCHIVE_RUN = {HANA_ARCHIVE_RUN!r}\n'
            + f'ARCHIVE_SINGLE_PUT_BYTES = {ARCHIVE_SINGLE_PUT_BYTES}\nARCHIVE_PART_BYTES = {ARCHIVE_PART_BYTES}\n'
            + f'ARCHIVE_MULTIPART_STEP = {ARCHIVE_MULTIPART_STEP!r}\n'
            + f'ARCHIVE_BUILD_REPORT = {ARCHIVE_BUILD_REPORT!r}\nARCHIVE_UPLOAD_INTERRUPTED = {ARCHIVE_UPLOAD_INTERRUPTED!r}\n'
            + f'REQUIRE_HARDWARE_VULKAN = {require_hardware_vulkan!r}\n'
            + _verified_guest_definitions() + GUEST)


def _check_guest_program(guest: str) -> None:
    try:
        _ = compile(guest, 'guest.py', 'exec')
    except SyntaxError as error:
        location = f'Line {error.lineno}: {error.msg}'
        raise ValueError(f'GpuGuestCompileError: The GPU guest program does not compile. {location}') from error


def gpu_user_data(links: dict[str, str], system: str, toolchain: str, expires: int, stop_at: int) -> str:
    """Return the bootstrap script as UserData for the AWS CLI to base64-encode once."""
    if not re.fullmatch(r'/nix/store/[A-Za-z0-9+._?-]+', system) or not re.fullmatch(r'/nix/store/[A-Za-z0-9+._?-]+', toolchain):
        raise ValueError('The prepared system or toolchain path is invalid')
    retries = shlex.join(BOX_CURL_RETRY)
    download_timeout = max(1, stop_at - int(links['started']))
    token_match = re.search(r'&X-Amz-Security-Token=[^&]+', links['progress'])
    token_query = token_match[0] if token_match is not None else ''

    def shell_value(value: str) -> str:
        if token_query:
            return '"$token_query"'.join(shlex.quote(part) for part in value.split(token_query))
        return shlex.quote(value)

    def download(link: str, filename: str, label: str) -> str:
        return shlex.join(('download', filename, label, links[link + '_sha256'])) + ' ' + shell_value(links[link]) + '\n'

    inputs = download('payload', 'payload.tar', 'payload') + 'tar -xf "$root/payload.tar" -C "$root"\n'
    if 'closure_json_sha256' in links:
        inputs += shlex.join(('check_input', 'closure.json', links['closure_json_sha256'])) + '\n'
    if 'public_paths_sha256' in links:
        inputs += shlex.join(('check_input', 'public-paths', links['public_paths_sha256'])) + '\n'
    else:
        inputs += '[ ! -e "$root/public-paths" ] || { echo "GPU public paths have no checksum"; exit 1; }\n'
    if 'source' in links:
        inputs += (download('source', 'source.tar', 'source') + download('cargo_home', 'cargo-home.tar', 'Cargo home')
                   + 'tar -xf "$root/cargo-home.tar" -C "$root"\n')
    inputs += download('closure', 'closure.export', 'closure')
    guest_links = {key: value for key, value in links.items() if key not in (
        'payload', 'payload_sha256', 'closure', 'closure_sha256', 'source', 'source_sha256',
        'cargo_home', 'cargo_home_sha256', 'closure_json_sha256', 'public_paths_sha256')}
    script = f'''#!/bin/sh
set -eu
export PATH=/run/current-system/sw/bin:$PATH
if [ "$(date +%s)" -ge {stop_at} ]; then
    /run/current-system/sw/bin/shutdown -h now
    exit 0
fi
systemd-run --unit=gpu-trial-bootstrap-expiry --on-calendar=@{stop_at} --timer-property=AccuracySec=1s /run/current-system/sw/bin/shutdown -h now
root=/var/lib/gpu-size-trial
# Amazon init can read this script again after the reboot.
[ ! -e "$root/imported" ] || exit 0
mkdir -p "$root"
exec >> "$root/boot.log" 2>&1
token_query={shlex.quote(token_query)}
progress_url={shell_value(links['progress'])}
cat > "$root/progress.sh" <<'GPU_PROGRESS'
progress() {{
    line=$(printf '%s' "${{2-}}" | tr '\\n' ' ' | LC_ALL=C tr -cd '[:print:]' |
        cut -c "1-${{3:-200}}" | sed 's/[\\\\"]/\\\\&/g') || line=
    memory=$(awk '{MEMORY_USED_AWK}' /proc/meminfo) || memory=
    case "$memory" in
        ''|*[!0-9]*) memory= ;;
        *) memory=,"\\\"ram_used_bytes\\\":"$memory ;;
    esac
    printf '{{"step":"%s","at":%s,"line":"%s"%s}}\\n' "$1" "$(date +%s)" "$line" "$memory" > "$root/progress.json" || return 0
    curl --fail --silent {retries} --max-time {GPU_PROGRESS_UPLOAD_TIMEOUT_SECONDS} -T "$root/progress.json" "$progress_url" || true
}}
GPU_PROGRESS
. "$root/progress.sh"
report_start_failure() {{
    status=$1
    if [ "$status" -ne 0 ]; then
        if [ -n "${{substitute_error-}}" ]; then
            progress 'start failed' "$(printf '%s' "$substitute_error" | tail -c 2000)" 2000 || true
        else
            last=$(awk '/[^[:space:]]/ {{line=$0}} END {{print line}}' "$root/boot.log") || last=
            progress 'start failed' "$last" || true
        fi
    fi
    exit "$status"
}}
check_input() {{
    printf '%s  %s\\n' "$2" "$root/$1" | sha256sum -c -
}}
download() {{
    curl --fail --silent {retries} --max-time {download_timeout} "$4" -o "$root/$1" 2>/dev/null ||
        {{ echo "Download GPU $2 failed"; exit 1; }}
    check_input "$1" "$3"
}}
substitute_public_paths() {{
    set --
    while IFS= read -r path; do
        set -- "$@" "$path"
    done < "$root/public-paths"
    [ "$#" -gt 0 ] || return 0
    if ! nix --extra-experimental-features nix-command copy --from {PUBLIC_NIX_CACHE} \\
        --option trusted-public-keys {PUBLIC_NIX_KEY} --option require-sigs true -- "$@" > "$root/substitute.log" 2>&1; then
        substitute_error=$(tail -n 10 "$root/substitute.log")
        echo 'GPU public substitute failed'
        printf '%s\\n' "$substitute_error"
        return 1
    fi
    rm -f "$root/substitute.log"
}}
trap 'report_start_failure "$?"' EXIT
boot=$(date +%s)
progress boot
{inputs}[ ! -f "$root/public-paths" ] || substitute_public_paths
progress import
import_start=$(date +%s)
nix-store --import < "$root/closure.export"
import_end=$(date +%s)
progress reboot
printf '%s\\n' {shell_value(json.dumps(guest_links))} > "$root/links.json"
(umask 077; printf '%s\\n' "$progress_url" > "$root/progress-url")
printf '{{"boot":%s,"import_start":%s,"import_end":%s,"reboot":%s}}\\n' "$boot" "$import_start" "$import_end" "$(date +%s)" > "$root/setup.json"
cat > "$root/run" <<'GPU_RUN'
#!/run/current-system/sw/bin/bash
set -euo pipefail
root=/var/lib/gpu-size-trial
marker_reset=no
report_run_exit() {{
    status=$?
    trap - EXIT
    if [ "$marker_reset" = yes ]; then
        cat "$root/guest.stderr" >&2 || true
    fi
    if [ "$status" -ne 0 ] && {{ [ "$marker_reset" = no ] || [ ! -f "$root/progress-sent" ]; }}; then
        . "$root/progress.sh" || exit "$status"
        progress_url=$(cat "$root/progress-url") || exit "$status"
        last=
        if [ "$marker_reset" = yes ]; then
            last=$(awk '/[^[:space:]]/ {{line=$0}} END {{print line}}' "$root/guest.stderr") || last=
        fi
        progress 'start failed' "${{last:-GPU guest exited with status $status}}" || true
    fi
    exit "$status"
}}
trap report_run_exit EXIT
export PATH=/run/current-system/sw/bin:$PATH
rm -f "$root/progress-sent"
marker_reset=yes
(
    cd "$root"
    . ./runtime.env
    export PATH={shlex.quote(toolchain + '/bin')}:/run/current-system/sw/bin:$PATH
    export HOME=/home/gpu-trial CARGO_HOME=/var/lib/gpu-size-trial/cargo-home
    export TMPDIR=/var/lib/gpu-size-trial/tmp TMP=/var/lib/gpu-size-trial/tmp TEMP=/var/lib/gpu-size-trial/tmp
    export XDG_CACHE_HOME=/var/lib/gpu-size-trial/cache XDG_RUNTIME_DIR=/var/lib/gpu-size-trial/runtime
    mkdir -p "$TMPDIR" "$XDG_CACHE_HOME" "$XDG_RUNTIME_DIR"
    export RUSTC={shlex.quote(toolchain + '/bin/rustc')} RUSTDOC={shlex.quote(toolchain + '/bin/rustdoc')}
    export GPU_TRIAL_CARGO={shlex.quote(toolchain + '/bin/cargo')}
    exec /run/current-system/sw/bin/python3 ./guest.py
) 2>"$root/guest.stderr"
GPU_RUN
chmod 700 "$root/run"
{shlex.quote(system + '/bin/switch-to-configuration')} boot
printf '%s\\n' {stop_at} > "$root/stop-at"
touch "$root/imported"
trap - EXIT
reboot
'''
    if len(script.encode()) > 16384 or stop_at > expires:
        raise ValueError('The GPU bootstrap exceeds its size or time limit')
    return script


def gpu_aws_executor(execute: AwsExecutor, launch_times: GpuLaunchTimeRecorder) -> AwsExecutor:
    """Keep AWS arguments and response details out of trial diagnostics."""
    def call(arguments: Sequence[str], *, capture_output: bool, text: bool,
             timeout: float, check: bool, env: dict[str, str] | None = None) -> subprocess.CompletedProcess[str]:
        operation = arguments[6]
        environment = {**(os.environ if env is None else env), 'AWS_CLI_ERROR_FORMAT': 'legacy'}
        if operation in ('run-instances', 'upload-part-copy'):
            environment['AWS_MAX_ATTEMPTS'] = '1'
        try:
            result = execute(arguments, capture_output=capture_output, text=text, timeout=timeout, check=check, env=environment)
        except subprocess.TimeoutExpired:
            raise GpuAwsTimeout(f'{operation}: TimeoutExpired') from None
        except (OSError, subprocess.SubprocessError) as error:
            raise AwsUnavailable(f'{operation}: {type(error).__name__}') from None
        if result.returncode:
            error = AwsUnavailable(result.stderr.strip())
            expected = ''.join(part.capitalize() for part in operation.split('-'))
            code = aws_error_code(error, allow_status=True, operation=expected)
            if not code:
                raise AwsUnavailable(f'{operation}: AwsUnavailable')
            first_attempt = operation == 'run-instances' and bool(aws_error_code(error, first_attempt_of='RunInstances'))
            raise cloud_gate.AwsServiceFailure(operation, code, first_attempt=first_attempt)
        if operation == 'describe-instances':
            launch_times.observe(arguments[4], result.stdout)
        return result
    return call


@dataclass(frozen=True)
class GpuSpotLaunch:
    deployment_id: str
    trial_id: str
    attempt: str
    instance_type: str
    max_price: Decimal
    expires_at: int
    root_gib: int
    user_data: str

    def arguments(self, regional: Mapping[str, object], subnet: Mapping[str, object],
                  root_device: str, policy: SpendingSettings) -> dict[str, object]:
        """Build the Spot request for the trial and its setup probe."""
        tags = [{'Key': 'GateDeployment', 'Value': self.deployment_id},
                {'Key': 'Workload', 'Value': 'cloud-claude-gate'}, {'Key': 'GateAttempt', 'Value': self.attempt},
                {'Key': 'ExpiresAt', 'Value': str(self.expires_at)}, {'Key': 'GpuSizeTrial', 'Value': self.trial_id},
                {'Key': policy.cost_explorer_tag_key, 'Value': policy.cost_explorer_tag_value}]
        return {
            'LaunchTemplate': {'LaunchTemplateId': regional['template'], 'Version': regional['version']},
            'ImageId': regional['image'], 'MinCount': 1, 'MaxCount': 1, 'ClientToken': self.attempt,
            'InstanceType': self.instance_type,
            'InstanceMarketOptions': {'MarketType': 'spot', 'SpotOptions': {'SpotInstanceType': 'one-time',
                'InstanceInterruptionBehavior': 'terminate', 'MaxPrice': str(self.max_price)}},
            'BlockDeviceMappings': [{'DeviceName': root_device,
                'Ebs': {'VolumeSize': self.root_gib, 'VolumeType': 'gp3', 'Encrypted': True, 'DeleteOnTermination': True}}],
            'NetworkInterfaces': [{'DeviceIndex': 0, 'SubnetId': subnet['id'], 'Groups': [regional['security_group']],
                                   'AssociatePublicIpAddress': True}],
            'TagSpecifications': [{'ResourceType': kind, 'Tags': tags} for kind in ('instance', 'volume')],
            'UserData': self.user_data,
        }


def gpu_object_exists(api: AwsCli, bucket: str, key: str) -> bool:
    """List the exact object key."""
    # The exact key comes first in a general-purpose bucket's sorted response.
    reply = api.call('list-objects-v2', '--bucket', bucket, '--prefix', key,
                     '--max-keys', '1', '--no-paginate', service='s3api')
    return any(row.get('Key') == key for row in ledger.rows({'Contents': reply.get('Contents', [])}, 'Contents'))


def gpu_shared_input_key(name: str, sha256: str) -> str:
    if not re.fullmatch(r'[0-9a-f]{64}', sha256):
        raise ValueError(f'The SHA-256 for {name} is invalid')
    prefix, extension = GPU_SHARED_INPUTS[name]
    return GPU_TRIAL_REQUEST_PREFIX + prefix + '/' + sha256 + extension


def archive_cargo_home(cargo_home: Path, destination: Path) -> None:
    def fixed_metadata(entry: tarfile.TarInfo) -> tarfile.TarInfo | None:
        if entry.name in ('cargo-home/.global-cache', 'cargo-home/.package-cache', 'cargo-home/.package-cache-mutate'):
            return None
        if entry.islnk():
            entry.type = tarfile.REGTYPE
            entry.size = (cargo_home.parent / entry.name).lstat().st_size
            entry.linkname = ''
        entry.mtime = 0
        entry.uid = entry.gid = 0
        entry.uname = entry.gname = ''
        return entry

    with tarfile.open(destination, mode='x') as archive:
        # TarFile.add visits child names in sorted order.
        archive.add(cargo_home, arcname='cargo-home', filter=fixed_metadata)


@dataclass(frozen=True)
class GpuTrialBucket:
    name: str
    region: str


def gpu_bucket_prefix(deployment_id: str) -> str:
    return f'cloud-claude-gate-{deployment_id}-'


def is_gpu_bucket_region(region: str) -> bool:
    return re.fullmatch(r'(eu|us)-[a-z0-9-]+-[0-9]+', region) is not None


def bundle_input_names(online: dict[str, object]) -> list[str]:
    names = ['closure.export', 'payload.tar']
    if 'cargo_home_sha256' in online:
        names += ['source.tar', 'cargo-home.tar']
    return names


def home_download_size(online: dict[str, object], mode: HanaGpuRequest | GpuSizeComparison) -> int | None:
    """Add the sizes of the files that a box in the region of the inputs downloads. Give None when a size is not known."""
    sizes_bytes = mapping(online.get('bundle_sizes', {}))
    names = [*bundle_input_names(online), *([HANA_ARCHIVE_NAME] if isinstance(mode, GpuSizeComparison) else [])]
    if any(name not in sizes_bytes for name in names):
        return None
    size_bytes = sum(ledger.nonnegative_integer(sizes_bytes, name) for name in names)
    # An archive run also gets the stored test archive. It always runs in the region of the inputs.
    if isinstance(mode, HanaGpuRequest) and isinstance(mode.step, ArchiveRunStep):
        size_bytes += mode.step.archive.archive_bytes
    return size_bytes


def gpu_download_fields(size_bytes: int | None,
                        transfer: ledger.GpuBundleTransfer | ledger.NoGpuBundleTransfer) -> dict[str, object]:
    """Give the download size and price that the Builds page shows. The price is the transfer price of the booking."""
    if size_bytes is None:
        return {}
    price = transfer.usd if isinstance(transfer, ledger.GpuBundleTransfer) else Decimal(0)
    return {'download': {'size_bytes': size_bytes, 'usd': format(price, 'f')}}


def gpu_input_bucket(online: dict[str, object]) -> GpuTrialBucket:
    return GpuTrialBucket(ledger.text(online, 'bucket'), ledger.text(online, 'bucket_region'))


def gpu_trial_input_key(online: dict[str, object], name: str) -> str:
    if 'request_keys' in online and name in GPU_TRIAL_REQUEST_INPUTS:
        return ledger.text(mapping(online['request_keys']), name)
    if online.get('repacked_payload') is True and name in GPU_TRIAL_REQUEST_INPUTS:
        stem, suffix = name.split('.')
        name = f'{stem}-{ledger.text(online, "payload_sha256")}.{suffix}'
    return GPU_TRIAL_REQUEST_PREFIX + ledger.text(online, 'trial') + '/' + name


def add_payload_member(archive: tarfile.TarFile, name: str, contents: bytes) -> None:
    member = tarfile.TarInfo(name)
    member.size = len(contents)
    archive.addfile(member, BytesIO(contents))


def gpu_result_bucket_name(online: dict[str, object]) -> str:
    key = 'result_bucket' if 'result_bucket' in online else 'bucket'
    return ledger.text(online, key)


def gpu_result_bucket(online: dict[str, object]) -> GpuTrialBucket:
    key = 'result_bucket_region' if 'result_bucket' in online else 'bucket_region'
    return GpuTrialBucket(gpu_result_bucket_name(online), ledger.text(online, key))


@dataclass(frozen=True)
class GpuInputAvailable:
    expires_at: float
    metadata: dict[str, object]


@dataclass(frozen=True)
class GpuInputMissing:
    pass


@dataclass(frozen=True)
class SharedGpuInput:
    name: str
    path: Path
    checksum: str

    @property
    def key(self) -> str:
        return gpu_shared_input_key(self.name, self.checksum)


@dataclass(frozen=True)
class ClosureCopyPart:
    first: int
    last: int
    sha256: bytes


@dataclass(frozen=True)
class PreparedRegionalClosure:
    entry: SharedGpuInput
    size: int
    parts: Sequence[ClosureCopyPart]


@dataclass(frozen=True)
class NoRegionalClosureCopy:
    pass


def closure_copy_parts(entry: SharedGpuInput, size: int) -> list[ClosureCopyPart]:
    whole = hashlib.sha256()
    parts: list[ClosureCopyPart] = []
    part_bytes = max(GPU_CLOSURE_COPY_PART_BYTES, (size + 9999) // 10000)
    with (open_regular_input(entry.path) as descriptor,
          os.fdopen(descriptor, 'rb', closefd=False) as content):
        for first in range(0, size, part_bytes):
            end = min(first + part_bytes, size)
            part = hashlib.sha256()
            remaining = end - first
            while remaining:
                chunk = content.read(min(remaining, 8 * 1024**2))
                if not chunk:
                    raise ValueError('The prepared GPU closure became shorter during verification')
                remaining -= len(chunk)
                part.update(chunk)
                whole.update(chunk)
            parts.append(ClosureCopyPart(first, end - 1, part.digest()))
        if not parts or content.read(1) or whole.hexdigest() != entry.checksum:
            raise ValueError('The prepared GPU closure differs from its saved size or SHA-256')
    return parts


def regional_closure_metadata(head: dict[str, object], entry: SharedGpuInput, size: int) -> dict[str, object]:
    metadata = mapping(head.get('Metadata', {}))
    checksum = head.get('ChecksumSHA256')
    if (head.get('ContentLength') != size or metadata.get('sha256') != entry.checksum
            or not isinstance(checksum, str) or checksum != metadata.get('multipart-sha256')):
        raise ValueError('The regional GPU closure has an incorrect size or SHA-256')
    return metadata


class GpuClosureCopyBudgetStop(ValueError):
    pass


def saved_shared_inputs(folder: Path, online: dict[str, object], manifest: dict[str, object]) -> list[SharedGpuInput]:
    hashes = mapping(manifest['sha256'])
    work = trial_input_folder(folder, manifest)
    inputs = [SharedGpuInput('closure.export', work / 'closure.export', ledger.text(hashes, 'closure.export'))]
    if 'cargo_home_sha256' in online:
        inputs += [SharedGpuInput('source.tar', work / 'source.tar', ledger.text(hashes, 'source.tar')),
                   SharedGpuInput('cargo-home.tar', work / 'cargo-home', ledger.text(online, 'cargo_home_sha256'))]
    return inputs


def shared_inputs_cover_stop(online: dict[str, object], stop_at: int) -> bool:
    return 'shared_inputs_valid_through' in online and stop_at <= ledger.instant(online, 'shared_inputs_valid_through')


@contextmanager
def trial_upload_folder(folder: Path, inputs: Path, prefix: str) -> Generator[Path]:
    with ExitStack() as lease:
        if inputs != folder:
            spec = trial_target('trial-' + folder.name)
            scope = (build_folders.leased_build_folder(spec) if os.path.lexists(inputs)
                     else build_folders.temporary_build_folder(spec))
            inputs = lease.enter_context(scope)
            build_folders.mark_folder_use(inputs)
        with TemporaryDirectory(prefix=prefix, dir=inputs) as directory:
            yield Path(directory)


@contextmanager
def trial_payload(folder: Path, inputs: Path, staging: Path, *, replacement: bool) -> Generator[tuple[Path, BinaryIO]]:
    if replacement:
        payload = staging / 'payload.tar'
        with payload.open('xb') as stream:
            yield payload, stream
        return
    payload = inputs / 'payload.tar'
    descriptor = os.open(payload, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
    with os.fdopen(descriptor, 'wb') as stream:
        created = os.fstat(stream.fileno())
        try:
            yield payload, stream
        finally:
            _ = host_trial_folder(folder)
            try:
                current = payload.lstat()
            except FileNotFoundError:
                pass
            else:
                if os.path.samestat(created, current):
                    remove_trial_file(inputs, payload)
                else:
                    print(f'kept for a manual removal list: {payload} (gpu_size_trial, payload changed)', file=sys.stderr)


def gpu_signing_key(api: AwsCli) -> s3_presign.SigningKey:
    reply = api.call('export-credentials', '--format', 'process', service='configure')
    return s3_presign.SigningKey(ledger.text(reply, 'AccessKeyId'), ledger.text(reply, 'SecretAccessKey'),
                                str(reply.get('SessionToken', '')))


def signed_archive_parts(bucket: str, region: str, key: str, upload_id: str, part_count: int,
                         credentials: s3_presign.SigningKey, now: int, expires: int) -> dict[str, object]:
    """Sign the operations for one multipart upload, including its query fields."""
    host = f'{bucket}.s3.{region}.amazonaws.com'
    path = '/' + quote(key, safe='/~')
    stamp = datetime.fromtimestamp(now, UTC).strftime('%Y%m%dT%H%M%SZ')
    scope = f'{stamp[:8]}/{region}/s3/aws4_request'
    fields = {'X-Amz-Algorithm': 'AWS4-HMAC-SHA256', 'X-Amz-Credential': f'{credentials.access}/{scope}',
              'X-Amz-Date': stamp, 'X-Amz-Expires': str(max(1, expires - now)), 'X-Amz-SignedHeaders': 'host',
              'uploadId': upload_id}
    if credentials.token:
        fields['X-Amz-Security-Token'] = credentials.token
    signing = ('AWS4' + credentials.secret).encode()
    for value in (stamp[:8], region, 's3', 'aws4_request'):
        signing = hmac.digest(signing, value.encode(), 'sha256')

    def url(method: str, **query_fields: str) -> str:
        query = '&'.join(f'{quote(name, safe="")}={quote(value, safe="")}'
                         for name, value in sorted((fields | query_fields).items()))
        canonical = f'{method}\n{path}\n{query}\nhost:{host}\n\nhost\nUNSIGNED-PAYLOAD'
        content = f'AWS4-HMAC-SHA256\n{stamp}\n{scope}\n{hashlib.sha256(canonical.encode()).hexdigest()}'
        signature = hmac.new(signing, content.encode(), hashlib.sha256).hexdigest()
        return f'https://{host}{path}?{query}&X-Amz-Signature={signature}'

    return {'parts': [url('PUT', partNumber=str(number)) for number in range(1, part_count + 1)],
            'complete': url('POST'), 'abort': url('DELETE')}

@dataclass(frozen=True)
class PricedSubnet:
    price: Decimal
    subnet: dict[str, object]


@dataclass(frozen=True)
class DiscoverComparisonZones:
    pass


@dataclass(frozen=True)
class SavedComparisonZones:
    zones: tuple[str, ...]


@dataclass(frozen=True)
class ComparisonOffer:
    region: dict[str, object]
    offer: PricedSubnet


class ComparisonRefusal(Enum):
    QUOTA_TOO_SMALL = 'quota too small'
    NOT_OFFERED = 'not offered'
    PRICE_ABOVE_MAX = 'price above max'
    PRICE_UNAVAILABLE = 'price unavailable'


@dataclass(frozen=True)
class EligibleHanaGpuOffer:
    region: str
    instance_type: str
    zone: str
    estimated_total_usd: Decimal
    spot_price: Decimal | Literal['unrecorded']

    @classmethod
    def from_fields(cls, fields: dict[str, object]) -> EligibleHanaGpuOffer:
        price: Decimal | Literal['unrecorded'] = 'unrecorded'
        saved_price = fields.get('spot_price')
        if isinstance(saved_price, str):
            with suppress(ValueError):
                price = money(saved_price)
        return cls(ledger.text(fields, 'region'), ledger.text(fields, 'instance_type'), ledger.text(fields, 'zone'),
                   conf.decimal(ledger.text(fields, 'estimated_total_usd')), price)

    def fields(self) -> dict[str, object]:
        fields: dict[str, object] = {'region': self.region, 'instance_type': self.instance_type, 'zone': self.zone,
                                    'estimated_total_usd': str(self.estimated_total_usd)}
        if isinstance(self.spot_price, Decimal):
            fields['spot_price'] = str(self.spot_price)
        return fields


@dataclass(frozen=True)
class RefusedHanaGpuOffer:
    region: str
    zone: str
    instance_type: str
    code: str

    @classmethod
    def from_fields(cls, fields: dict[str, object]) -> RefusedHanaGpuOffer:
        return cls(ledger.text(fields, 'region'), ledger.text(fields, 'zone'),
                   ledger.text(fields, 'instance_type'), ledger.text(fields, 'code'))


def saved_hana_gpu_refusals(online: dict[str, object]) -> list[RefusedHanaGpuOffer]:
    rows = ledger.rows(online, 'refused_offers') if 'refused_offers' in online else ()
    return [RefusedHanaGpuOffer.from_fields(row) for row in rows]


@dataclass(frozen=True)
class NoEligibleHanaGpuOffer:
    reason: str = 'No Hana GPU Spot offer fits the applied quota and price cap after current use'


def hana_capacity_timeout(refused_offers: Sequence[RefusedHanaGpuOffer]) -> ValueError:
    tried = ', '.join(f'{offer.instance_type} {offer.zone} ({offer.code})' for offer in dict.fromkeys(refused_offers))
    if any(offer.code in CAPACITY_REFUSALS for offer in refused_offers):
        return ValueError(f'No Hana GPU Spot offer has capacity. The worker tried {tried}')
    reason = NoEligibleHanaGpuOffer().reason
    if refused_offers:
        code = refused_offers[-1].code
        detail = HANA_GPU_OFFER_CHANGES.get(code, f'run-instances: {code}')
        return ValueError(f'{reason}. {detail}. The worker tried {tried}')
    return ValueError(reason)


class GpuTrialStopReached(ValueError):
    def __init__(self) -> None:
        super().__init__('The GPU trial reached its stop time before launch')


@final
class HanaGpuOfferChanged(ValueError):
    def __init__(self, code: Literal['QuotaChanged', 'PriceChanged']) -> None:
        super().__init__(HANA_GPU_OFFER_CHANGES[code])
        self.code = code


def next_hana_gpu_offer(offers: Sequence[EligibleHanaGpuOffer], *, excluded_regions: Sequence[str] = (),
                        refused_offers: Sequence[RefusedHanaGpuOffer] = (),
                        fits_quota: Callable[[EligibleHanaGpuOffer], bool] = lambda _: True
                        ) -> EligibleHanaGpuOffer | NoEligibleHanaGpuOffer:
    refused_locations = {(offer.region, offer.zone, offer.instance_type) for offer in refused_offers}
    blocked_regions = set(excluded_regions)
    blocked_regions.update(offer.region for offer in refused_offers if offer.code in HANA_REGIONAL_REFUSALS)
    return next((offer for offer in offers if offer.region not in blocked_regions
                 and (offer.region, offer.zone, offer.instance_type) not in refused_locations
                 and fits_quota(offer)), NoEligibleHanaGpuOffer())


def gpu_box_extra_cost(gate_settings: conf.ConfigRead, account: conf.ConfigRead, region: str, *,
                       root_gib: int, booked_seconds: int, poll_window_seconds: int, poll_seconds: int,
                       keys_per_check: int) -> Decimal:
    polls = (poll_window_seconds + poll_seconds - 1) // poll_seconds
    # Include the final check.
    list_requests = (polls + 1) * keys_per_check
    list_cost = list_requests * conf.decimal(gate_settings.text('gpu_size_trial_s3_list_usd_per_1000')) / 1000
    booked_hours = Decimal(booked_seconds) / 3600
    regional_gp3 = run_cost.region_numbers(gate_settings, 'gpu_size_trial_gp3_usd_per_gib_month_by_region')
    if region in regional_gp3:
        gp3_price = regional_gp3[region]
    else:
        gp3_price = conf.decimal(gate_settings.text('gpu_size_trial_gp3_usd_per_gib_month'))
    disk_cost = root_gib * gp3_price * booked_hours / (30 * 24)
    ipv4_cost = conf.decimal(account.text('ipv4_usd_per_month')) * booked_hours / 730
    return list_cost + disk_cost + ipv4_cost


@dataclass(frozen=True)
class ArchiveAllowance:
    box_usd: Decimal
    storage_usd_per_gib: Decimal
    transfer_usd_per_gb: Decimal
    write_usd: Decimal

    def for_size(self, size: int) -> Decimal:
        return (self.box_usd + self.storage_and_writes(size) + self.transfer_usd_per_gb * size / 10**9)

    def storage_and_writes(self, size: int) -> Decimal:
        # Count the build report and the object PUT for a single PUT.
        # For multipart, count the report, link request, upload creation, plan, and completion.
        writes = 2 if size <= ARCHIVE_SINGLE_PUT_BYTES else 5 + archive_part_count(size)
        return self.storage_usd_per_gib * size / 1024**3 + self.write_usd * writes

    def fields(self) -> dict[str, str]:
        return {'box_usd': str(self.box_usd), 'storage_usd_per_gib': str(self.storage_usd_per_gib),
                'transfer_usd_per_gb': str(self.transfer_usd_per_gb), 'write_usd': str(self.write_usd)}

    @classmethod
    def from_fields(cls, fields: object) -> ArchiveAllowance:
        saved = mapping(fields)
        return cls(*(money(ledger.text(saved, key)) for key in
                     ('box_usd', 'storage_usd_per_gib', 'transfer_usd_per_gb', 'write_usd')))


def archive_s3_rate(readings: Sequence[ledger.ChargeRead], now: int, region: str, usage: str,
                    unit: str, fallback: Decimal) -> Decimal:
    for bill in sorted(readings, key=lambda bill: (bill.period_end, bill.at), reverse=True):
        if not ledger.is_billed_day(bill) or bill.period_end > now:
            continue
        rows = [row for row in bill.usage_types if row.usage_type.endswith(usage)
                and ledger.usage_region(row.usage_type, usage) == region
                and row.unit == unit and row.quantity > 0 and row.usd > 0]
        if rows:
            return sum((row.usd for row in rows), Decimal(0)) / sum(row.quantity for row in rows)
    return fallback


def s3_expiration(metadata: dict[str, object]) -> datetime:
    expiry_date = re.search(r'\bexpiry-date="([^"]+)"', ledger.text(metadata, 'Expiration'))
    if expiry_date is None:
        raise ValueError('The S3 object expiration has no expiry date')
    expiration = parsedate_to_datetime(expiry_date[1])
    if expiration.tzinfo is None:
        raise ValueError('The S3 object expiration has no time zone')
    return expiration


def aws_timestamp(aws_time: object) -> float | Literal['unreported']:
    if isinstance(aws_time, str):
        try:
            launched = datetime.fromisoformat(aws_time)
            if launched.tzinfo is not None:
                return launched.timestamp()
        except (ValueError, OverflowError, OSError):
            return 'unreported'
    return 'unreported'


def gpu_launch_report(launched: dict[str, object], instance: str, region: str, zone: str, size: str,
                      offer: PricedSubnet, ranked_offers: Sequence[EligibleHanaGpuOffer]) -> dict[str, object]:
    placement = launched.get('Placement')
    reply_zone = cast(dict[str, object], placement).get('AvailabilityZone') if isinstance(placement, dict) else None
    launched_zone = reply_zone if isinstance(reply_zone, str) and reply_zone else zone
    reply_size = launched.get('InstanceType')
    launched_size = reply_size if isinstance(reply_size, str) and reply_size else size
    report: dict[str, object] = {'region': region, 'zone': launched_zone, 'instance': instance,
                                 'instance_type': launched_size}
    launched_at = aws_timestamp(launched.get('LaunchTime'))
    if launched_at != 'unreported':
        report['launched_at'] = launched_at
    if launched_zone == offer.subnet.get('zone') and launched_size == size:
        report['spot_price'] = {'usd_per_hour': str(offer.price), 'zone': launched_zone}
    else:
        for ranked in ranked_offers:
            if ((ranked.region, ranked.zone, ranked.instance_type) == (region, launched_zone, launched_size)
                    and isinstance(ranked.spot_price, Decimal)):
                report['spot_price'] = {'usd_per_hour': str(ranked.spot_price), 'zone': launched_zone}
                break
    return report


@dataclass(frozen=True)
class PendingGpuLaunchTime:
    path: Path
    region: str
    instance: str
    report: dict[str, object]
    attempt: str
    book: ledger.CostLedger
    clock: Callable[[], float]
    report_saved: bool = False


@final
class GpuLaunchTimeRecorder:
    def __init__(self) -> None:
        self.pending: PendingGpuLaunchTime | Literal['idle'] = 'idle'

    def observe(self, region: str, stdout: str) -> None:
        pending = self.pending
        if pending == 'idle' or pending.region != region:
            return
        with suppress(ValueError, RecursionError):
            reply = ledger.mapping(cast(object, json.loads(stdout)))
            for group in ledger.rows(reply, 'Reservations'):
                for instance in ledger.rows(group, 'Instances'):
                    if instance.get('InstanceId') != pending.instance:
                        continue
                    if observed := cloud_gate.runtime_observation(instance, int(pending.clock())):
                        cloud_gate.record_gate_runtime(pending.book, pending.attempt, pending.instance, observed)
                    if not pending.report_saved:
                        launched_at = aws_timestamp(instance.get('LaunchTime'))
                        if launched_at != 'unreported' and 'launched_at' not in pending.report:
                            pending = replace(pending, report=dict(pending.report, launched_at=launched_at))
                            self.pending = pending
                        if 'launched_at' in pending.report:
                            with suppress(OSError):
                                cloud_gate.save(pending.path, pending.report)
                                self.pending = replace(pending, report_saved=True)
                    return


def comparison_has_all_outcomes(folder: Path, online: dict[str, object]) -> bool:
    trial_id = ledger.text(online, 'trial')
    sizes = string_list(online.get('types', []))
    for size in sizes:
        box = gpu_box(folder, trial_id, size, online_gpu_attempt_id(online, size))
        try:
            _ = ledger.text(read_json(box / 'outcome.json'), 'status')
        except FileNotFoundError:
            return False
    return bool(sizes)


def save_online_trial(path: Path, online: dict[str, object]) -> None:
    cloud_gate.save(path, online)


def record_upload_attempt(path: Path, online: dict[str, object]) -> None:
    if online.get('upload_started') is False:
        save_online_trial(path, {**online, 'upload_started': True})
        online['upload_started'] = True


def save_hana_capacity_round(folder: Path, online: dict[str, object], outcome: str, at: float, *,
                             report: Literal['log round', 'update receipt'] = 'log round') -> None:
    number = ledger.instant(online, 'capacity_round') if 'capacity_round' in online else 1
    start = ledger.instant(online, 'capacity_round_start') if 'capacity_round_start' in online else 0
    rows = ledger.rows(online, 'refused_offers') if 'refused_offers' in online else ()
    offers = list(rows[start:])
    if outcome == 'launched':
        size, = string_list(online['types'])
        offers.append({'region': online['region'], 'zone': online['selected_zone'], 'instance_type': size,
                       'code': 'Launched'})
    path = folder / f'capacity-round-{number}.json'
    ended_at = int(at)
    if report == 'update receipt':
        with suppress(FileNotFoundError):
            previous = read_json(path)
            if 'ended_at' in previous:
                ended_at = ledger.instant(previous, 'ended_at')
    cloud_gate.save(path, {'round': number, 'offers': offers, 'outcome': outcome, 'ended_at': ended_at})
    if report == 'log round':
        tried = ', '.join(f'{row["region"]}/{row["zone"]}/{row["instance_type"]} {row["code"]}' for row in offers) or 'none'
        stamp = datetime.fromtimestamp(at, UTC)
        print(f'{stamp:%Y-%m-%d %H:%M:%S UTC} GPU capacity round {number} ended with status {outcome}. Offers tried {tried}.',
              file=sys.stderr, flush=True)


@dataclass(frozen=True)
class NoGpuProgress:
    """S3 reports that the progress record is absent."""


@dataclass(frozen=True)
class GpuProgressReadFailure:
    reason: str


@dataclass(frozen=True)
class MalformedGpuProgress(GpuProgressReadFailure):
    """The box sent a progress record that the worker cannot parse."""


@dataclass(frozen=True)
class GpuProgressRecord:
    step: str
    at: int
    line: str
    ram_used: int | remote_use.UnknownUse
    counter: progress_profile.ProgressCounter | progress_profile.NoCounter

    def launch_offset(self, started: int) -> str:
        minutes = (self.at - started) // 60
        return f'at {minutes} min after launch' + (f' ({self.line})' if self.line else '')


@dataclass(frozen=True)
class NoGpuProgressSidecar:
    """This launch has no Builds page sample destination."""


NO_GPU_PROGRESS_SIDECAR = NoGpuProgressSidecar()


HANA_GPU_BOX_STEPS = ('launch', 'import', 'build start', 'test start', 'end')


def hana_gpu_result_steps(result: Mapping[str, object]) -> dict[str, object]:
    if not isinstance(result.get('steps'), dict):
        return {}
    times = mapping(result['steps'])
    return {step: at for step in HANA_GPU_BOX_STEPS if isinstance(at := times.get(step), (int, float))
            and not isinstance(at, bool) and 0 <= at <= sys.maxsize}


def print_hana_gpu_run_report(path: Path, result: Mapping[str, object]) -> None:
    times: Mapping[str, object] = hana_gpu_result_steps(result)
    if 'steps' not in result:
        with suppress(OSError, ValueError, RecursionError):
            times = read_json(path)
    fields: list[str] = []
    for label, first, last in (('setup', 'launch', 'build start'), ('compile', 'build start', 'test start'),
                               ('test', 'test start', 'end')):
        start, end = times.get(first), times.get(last)
        minutes = (f'{(end - start) / 60:.1f} min' if isinstance(start, (int, float)) and isinstance(end, (int, float))
                   and 0 <= start <= end <= sys.maxsize else '—')
        fields.append(f'{label} {minutes}')
    sizes = result
    if result.get('sizes_follow') is True:
        sizes = {}
        with suppress(OSError, ValueError, RecursionError):
            sizes = read_json(path.with_name('sizes.json'))
    for label, key in (('Cargo target', 'cargo_target_bytes'), ('nextest archive', 'nextest_archive_bytes')):
        size = sizes.get(key)
        gigabytes = (f'{size / 1_000_000_000:.2f} GB'
                     if isinstance(size, int) and not isinstance(size, bool) and 0 <= size <= sys.maxsize else '—')
        fields.append(f'{label} {gigabytes}')
    print('GPU step times — ' + ', '.join(fields), file=sys.stderr, flush=True)


class GpuBoxEnded(ValueError):
    """EC2 reports that the box is ending or ended before the worker received a result."""


class HanaSpotVcpuLookupFailure(ValueError):
    """EC2 did not confirm the default vCPU counts for this region."""


class HanaOfferChanged(ValueError):
    """The selected offer became ineligible before launch."""


@dataclass(frozen=True)
class _BatchInputWait:
    stop_event: Event
    record_lock: Lock


@contextmanager
def _defer_input_batch_interrupt(record: Callable[[BaseException], None]) -> Generator[None]:
    previous = signal.getsignal(signal.SIGINT)
    if current_thread() is not main_thread() or not callable(previous):
        yield
        return
    handler = cast(Callable[[int, FrameType | None], None], previous)

    def record_interrupt(number: int, frame: FrameType | None) -> None:
        try:
            handler(number, frame)
        except BaseException as error:
            record(error)

    try:
        _ = signal.signal(signal.SIGINT, record_interrupt)
        yield
    finally:
        _ = signal.signal(signal.SIGINT, previous)


@final
class GpuTrialWorker:
    """Run sequential boxes with durable bookings and shared gate cleanup."""
    def __init__(self, gates: cloud_gate.GateWorker, launch_times: GpuLaunchTimeRecorder, *,
                 report_pending_end: bool = True,
                 progress_sidecar: Path | NoGpuProgressSidecar = NO_GPU_PROGRESS_SIDECAR) -> None:
        self.gates = gates
        self.launch_times = launch_times
        self.report_pending_end = report_pending_end
        self.progress_sidecar = progress_sidecar
        self._input_state_lock = Lock()

    def comparison_regions(self, deployment: dict[str, object], limits: TrialLimits, *,
                           saved_regions: Sequence[str] = ()) -> dict[str, Decimal]:
        needed = min(comparison_vcpus(limits).values())
        deployed = {ledger.text(row, 'region') for row in ledger.rows(deployment, 'regions')}
        candidates = saved_regions or conf.read_or_repository('cloud_gate').words('spot_candidate_regions')
        applied: list[str] = []
        eligible: dict[str, Decimal] = {}
        for region in candidates:
            if region not in deployed:
                continue
            try:
                quota = spot_quota(self.gates.regional_api(region), GPU_SPOT_QUOTA)
            except (AwsUnavailable, OSError, ValueError, KeyError, TypeError, subprocess.SubprocessError):
                applied.append(f'{region}=unavailable')
                continue
            applied.append(f'{region}={quota.normalize():f}')
            if quota >= needed:
                eligible[region] = quota
        if eligible:
            return eligible
        raise ValueError(f'No configured region has an applied G and VT Spot quota of at least {needed} vCPUs; '
                         + 'applied vCPUs: ' + ', '.join(applied))

    def hana_spot_types_with_quota(self, region: str, instance_types: Sequence[str],
                                  quota_class: ledger.SpotQuotaClass) -> dict[str, int]:
        """Return the default vCPU counts of offers that fit the regional quota."""
        api = self.gates.regional_api(region)
        gpu = quota_class is ledger.SpotQuotaClass.G_AND_VT
        quota = spot_quota(api, GPU_SPOT_QUOTA if gpu else STANDARD_SPOT_QUOTA)
        configuration = cloud_gate.settings()
        defaults = {size: ledger.gate_vcpus(size, configuration) for size in instance_types}
        if any(not count for count in defaults.values()):
            raise ValueError('The Hana offer includes a type outside the machine lists')
        if quota < min(vcpus or 1 for vcpus in defaults.values()):
            return {}
        # A one-time RunInstances request launches or fails immediately and leaves no open request.
        instances = api.call('describe-instances', '--filters', *(GPU_SPOT_FILTERS if gpu else SPOT_USAGE_FILTERS))
        pool = 'GPU' if gpu else 'standard'
        if instances.get('NextToken'):
            raise ValueError(f'The regional {pool} Spot usage is incomplete')

        sizes: dict[str, str] = {}
        for reservation in ledger.rows(instances, 'Reservations'):
            for instance in ledger.rows(reservation, 'Instances'):
                size = ledger.text(instance, 'InstanceType')
                if gpu or STANDARD_SPOT_TYPE.fullmatch(size):
                    sizes[ledger.text(instance, 'InstanceId')] = size

        for size in set(sizes.values()) - defaults.keys():
            # Count active instances that were not part of this launch list.
            defaults[size] = ledger.gate_vcpus(size, configuration) or (
                observed_size_vcpus(size.partition('.')[2]) if gpu else standard_spot_vcpus(size))
        unknown = sorted(size for size, vcpus in defaults.items() if not vcpus)
        if unknown:
            if gpu:
                raise ValueError(f'The regional {pool} Spot usage has a type with an unknown vCPU count')
            try:
                types = api.call('describe-instance-types', '--instance-types', *unknown)
                for row in ledger.rows(types, 'InstanceTypes'):
                    size = ledger.text(row, 'InstanceType')
                    if size in unknown:
                        info = ledger.mapping(row.get('VCpuInfo'))
                        defaults[size] = ledger.nonnegative_integer(info, 'DefaultVCpus')
            except (AwsUnavailable, ledger.LedgerUnavailable, ValueError) as error:
                raise HanaSpotVcpuLookupFailure(f'Cannot check Standard Spot usage in {region}: {error}') from error
            if any(not defaults[size] for size in unknown):
                raise HanaSpotVcpuLookupFailure(f'Cannot check Standard Spot usage in {region}: missing default vCPU counts')
        available = quota - sum(defaults[size] for size in sizes.values())
        return {size: defaults[size] for size in instance_types if defaults[size] <= available}

    def eligible_hana_spot_types(self, region: str, instance_types: Sequence[str],
                                quota_class: ledger.SpotQuotaClass) -> dict[str, int]:
        try:
            return self.hana_spot_types_with_quota(region, instance_types, quota_class)
        except HanaSpotVcpuLookupFailure as error:
            print(error, file=sys.stderr)
            return {}

    def earlier_gpu_bookings(self, trial_id: str, *, legacy_only: bool = False) -> tuple[ledger.GateReservation, ...]:
        directory = self.gates.book.directory
        return tuple(row for row in self.gates.book.read_open_gate_evidence().gate_reservations
                     if isinstance(row.trial, ledger.GateTrialBudget) and row.trial.trial_id != trial_id
                     and ledger.gate_is_open(row)
                     and (not legacy_only or assigned_gpu_controller_lock(directory, row.trial.trial_id).parent
                          == directory / 'gpu-size-trial'))

    def earlier_gpu_trial_open(self, trial_id: str) -> bool:
        return bool(self.earlier_gpu_bookings(trial_id))

    def reconcile_orphaned_legacy_bookings(self, bookings: Sequence[ledger.GateReservation]) -> None:
        """Queue cleanup for known boxes after the controller lock excludes legacy workers."""
        ownerless_boxes = [row for row in bookings if isinstance(row.owner, ledger.GateOwnerUnknown)
                           and isinstance(row.state, ledger.GateRunning)
                           and isinstance(row.cleanup, ledger.GateCleanupNotStarted) and row.region]
        if ownerless_boxes:
            with self.gates.book.gate_cleanup_transaction() as cleanup:
                for row in ownerless_boxes:
                    assert isinstance(row.state, ledger.GateRunning)
                    try:
                        _ = cleanup.mark(row.attempt, row.owner, ledger.GateCleanupTargets(row.region, (row.state.instance_id,)))
                    except ledger.GateCleanupSuperseded:
                        continue
        self.gates.start_reconcile()

    def wait_for_earlier_gpu_trials(self, trial_id: str, deadline: float) -> None:
        poll_seconds = cloud_gate.settings().whole('gpu_size_trial_result_poll_s')
        announced = False
        while self.earlier_gpu_trial_open(trial_id):
            remaining = deadline - self.gates.clock()
            if remaining <= 0:
                raise ValueError(EARLIER_GPU_BOOKING_OPEN)
            if not announced:
                print('waits for the confirmed end of the last GPU machine', flush=True)
                announced = True
            self.gates.start_reconcile()
            remaining = deadline - self.gates.clock()
            if remaining > 0:
                self.gates.pause(min(poll_seconds, remaining))

    def select_and_claim_gpu_offer(self, trial: str, request: HanaGpuRequest,
                                   offers: Sequence[EligibleHanaGpuOffer], *,
                                   excluded_regions: Sequence[str] = (),
                                   refused_offers: Sequence[RefusedHanaGpuOffer] = ()
                                   ) -> EligibleHanaGpuOffer | NoEligibleHanaGpuOffer:
        paths = gpu_claim_paths()
        with claim_state.locked(paths.lock):
            claims = gpu_trial_records.live_gpu_claims(paths)
            for held in claims:
                record = held.record
                if record['claim_id'] == trial and 'remote_host' in record and 'gpu_region' in record:
                    blocked = full_gpu_regions(claims, trial, self.gates.book.read_open_gate_evidence().gate_reservations)
                    if isinstance(request.region, Pinned) and request.region.value in blocked:
                        raise ValueError(f'The Hana GPU region {request.region.value} is busy')

                    @cache
                    def available(region: str) -> dict[str, int]:
                        sizes = tuple(offer.instance_type for offer in offers if offer.region == region)
                        return self.eligible_hana_spot_types(region, sizes, request.quota_class)

                    choice = next_hana_gpu_offer(offers, excluded_regions=(*excluded_regions, *blocked),
                        refused_offers=refused_offers,
                        fits_quota=lambda offer: offer.instance_type in available(offer.region))
                    if isinstance(choice, EligibleHanaGpuOffer):
                        if (not record.get('cleanup_pending') and
                                process_start.process_start(record['pid']) != process_start.Started(record['proc_start'])):
                            break
                        cloud_gate.save(held.path, dict(record, gpu_region=choice.region, cleanup_pending=True))
                    return choice
            raise ValueError('The Hana GPU service has no regional claim')

    def select_nextest_offer(self, deployment: dict[str, object], prices: dict[str, Decimal], *,
                             lifetime_minutes: int, request: HanaGpuRequest,
                             excluded_regions: Sequence[str] = (), check_quota: bool = True
                             ) -> tuple[EligibleHanaGpuOffer, ...] | NoEligibleHanaGpuOffer:
        if not prices:
            return NoEligibleHanaGpuOffer()
        regions = {str(row['region']): row for row in ledger.rows(deployment, 'regions')}
        offers: list[EligibleHanaGpuOffer] = []
        booked_seconds = lifetime_minutes * 60 + HANA_EXPIRY_MARGIN_SECONDS
        booked_hours = Decimal(booked_seconds) / 3600
        if isinstance(request.region, Pinned) and request.region.value not in regions:
            raise ValueError(f'{REGION_FLAG} {request.region.value} is not a gate deployment region ({", ".join(regions)})')
        for region in dict.fromkeys(request.regions(cloud_gate.settings().words('spot_candidate_regions'))):
            if region in excluded_regions or region not in regions:
                continue
            regional = regions[region]
            regional_prices = prices
            if check_quota:
                eligible = self.eligible_hana_spot_types(region, tuple(prices), request.quota_class)
                regional_prices = {size: prices[size] for size in eligible}
            for size, cap in regional_prices.items():
                subnets = self.offered_zones(regional, size)
                if not subnets:
                    continue
                priced = self.priced_subnets(regional, size, cap, subnets)
                if isinstance(priced, str):
                    continue
                for offer in priced:
                    total = offer.price * booked_hours
                    offers.append(EligibleHanaGpuOffer(region, size, ledger.text(offer.subnet, 'zone'), total,
                                                       offer.price))
        if offers:
            return tuple(machines.ranked_offers(offers, tuple(prices), max(prices.values()),
                instance_type=lambda offer: offer.instance_type, price=lambda offer: money(str(offer.spot_price))))
        return NoEligibleHanaGpuOffer()

    def offered_zones(self, regional: dict[str, object], size: str) -> list[dict[str, object]]:
        api = self.gates.regional_api(str(regional['region']))
        offered: set[str] = set()
        token = ''
        while True:
            arguments = ['--location-type', 'availability-zone', '--filters', 'Name=instance-type,Values=' + size,
                         '--no-paginate']
            if token:
                arguments += ['--next-token', token]
            reply = api.call('describe-instance-type-offerings', *arguments)
            offered.update(str(row['Location']) for row in ledger.rows(reply, 'InstanceTypeOfferings')
                           if row['InstanceType'] == size)
            token = str(reply.get('NextToken', ''))
            if not token:
                break
        return [row for row in ledger.rows(regional, 'subnets') if row['zone'] in offered]

    def price_zone(self, regional: dict[str, object], size: str, maximum: Decimal,
                   subnets: Sequence[dict[str, object]]) -> PricedSubnet | str:
        priced = self.priced_subnets(regional, size, maximum, subnets)
        return priced if isinstance(priced, str) else min(priced, key=lambda offer: offer.price)

    def comparison_offer(self, regions: Sequence[dict[str, object]], size: str, maximum: Decimal,
                         zones: DiscoverComparisonZones | SavedComparisonZones) -> ComparisonOffer | ComparisonRefusal:
        if not regions:
            return ComparisonRefusal.QUOTA_TOO_SMALL
        offers: list[ComparisonOffer] = []
        refusals: set[ComparisonRefusal] = set()
        for region in regions:
            subnets = (self.offered_zones(region, size) if isinstance(zones, DiscoverComparisonZones) else
                       [row for row in ledger.rows(region, 'subnets') if row['zone'] in zones.zones])
            if not subnets:
                continue
            offer = self.price_zone(region, size, maximum, subnets)
            if isinstance(offer, str):
                refusals.add(ComparisonRefusal(offer))
            else:
                offers.append(ComparisonOffer(region, offer))
        if offers:
            return min(offers, key=lambda row: row.offer.price)
        order = (ComparisonRefusal.PRICE_ABOVE_MAX, ComparisonRefusal.PRICE_UNAVAILABLE)
        return next((reason for reason in order if reason in refusals), ComparisonRefusal.NOT_OFFERED)

    def priced_subnets(self, regional: dict[str, object], size: str, maximum: Decimal,
                       subnets: Sequence[dict[str, object]]) -> list[PricedSubnet] | str:
        api = self.gates.regional_api(str(regional['region']))
        reply = api.call('describe-spot-price-history', '--instance-types', size, '--product-descriptions', 'Linux/UNIX',
                         '--start-time', datetime.fromtimestamp(self.gates.clock(), UTC).isoformat())
        prices = ledger.regional_spot_prices(api.region, reply, (size,), int(self.gates.clock()))
        eligible = machines.ranked_offers(prices, (size,), maximum,
            instance_type=lambda price: price.instance_type, price=lambda price: price.usd_per_hour)
        available = [PricedSubnet(price.usd_per_hour, subnet) for subnet in subnets for price in eligible
                     if price.zone == subnet['zone']]
        return available or ('price above max' if prices else 'price unavailable')

    def prepare_input_bucket(self, home: GpuTrialBucket, deployment_id: str, region: str, *, trial: str) -> GpuTrialBucket:
        if region == home.region or not is_gpu_bucket_region(region):
            return home
        name = gpu_bucket_prefix(deployment_id) + region
        if len(name) > 63:
            print(f'GPU input bucket {name} exceeds 63 characters. Use the home bucket.', file=sys.stderr)
            return home
        api = self.gates.regional_api(region)
        account = ledger.text(api.call('get-caller-identity', service='sts'), 'Account')
        location = ('--bucket', name, '--expected-bucket-owner', account)
        policy = read_settings(self.gates.settings_path)
        ownership = {policy.cost_explorer_tag_key: policy.cost_explorer_tag_value,
                     'GateDeployment': deployment_id, 'Workload': 'cloud-claude-gate'}
        tags = [{'Key': key, 'Value': value} for key, value in ownership.items()]
        bucket = GpuTrialBucket(name, region)

        def read_tags() -> GpuTrialBucket | Literal['configure']:
            reply: dict[str, object]
            try:
                reply = api.call('get-bucket-tagging', *location, service='s3api')
            except cloud_gate.AwsServiceFailure as error:
                if error.code != 'NoSuchTagSet':
                    raise
                reply = {'TagSet': []}
            current = {ledger.text(tag, 'Key'): tag.get('Value') for tag in ledger.rows(reply, 'TagSet')}
            if current.get(policy.cost_explorer_tag_key) != policy.cost_explorer_tag_value:
                print(f'The GPU input bucket {name} has a missing or incorrect cost tag. Use the home bucket.',
                      file=sys.stderr)
                return home
            if current.get('GateDeployment') != deployment_id or current.get('Workload') != 'cloud-claude-gate':
                raise ValueError(f'The GPU input bucket {name} has incorrect ownership tags')
            return bucket if current.get('Name') == 'cloud-claude-gate' else 'configure'

        def check_bucket() -> GpuTrialBucket | Literal['missing', 'configure']:
            try:
                head = api.call('head-bucket', *location, service='s3api')
            except cloud_gate.AwsServiceFailure as error:
                if error.code not in ('403', '404', 'Forbidden', 'NotFound', 'NoSuchBucket', 'AccessDenied'):
                    raise
                return 'missing'
            if head.get('BucketRegion', region) != region:
                raise ValueError(f'The GPU input bucket {name} is in a different region')
            return read_tags()

        ready = check_bucket()
        if isinstance(ready, GpuTrialBucket):
            return ready
        with self.gates.book.gpu_bucket_setup(region, name, trial=trial, clock=self.gates.clock):
            ready = check_bucket()
            if ready == 'missing':
                # S3 can return 403 for a missing bucket when the caller lacks ListBucket.
                configuration: dict[str, object] = {'Tags': tags}
                if region != 'us-east-1':
                    configuration['LocationConstraint'] = region
                try:
                    _ = api.call('create-bucket', '--bucket', name, '--create-bucket-configuration',
                                 json.dumps(configuration), service='s3api')
                except cloud_gate.AwsServiceFailure as error:
                    if error.code in ('403', 'Forbidden', 'AccessDenied'):
                        print(f'The scaler cannot create the GPU input bucket in {region}. Use the home bucket.',
                              file=sys.stderr)
                        return home
                    if error.code != 'BucketAlreadyOwnedByYou':
                        raise
                    head = api.call('head-bucket', *location, service='s3api')
                    if head.get('BucketRegion', region) != region:
                        raise ValueError(f'The GPU input bucket {name} is in a different region')
                ready = read_tags()
            if isinstance(ready, GpuTrialBucket):
                return ready
            public_access = dict.fromkeys(('BlockPublicAcls', 'IgnorePublicAcls', 'BlockPublicPolicy',
                                           'RestrictPublicBuckets'), True)
            _ = api.call('put-public-access-block', *location, '--public-access-block-configuration',
                         json.dumps(public_access), service='s3api')
            encryption = {'Rules': [{'ApplyServerSideEncryptionByDefault': {'SSEAlgorithm': 'AES256'}}]}
            _ = api.call('put-bucket-encryption', *location, '--server-side-encryption-configuration',
                         json.dumps(encryption), service='s3api')
            rule = {'ID': 'GateArtifacts', 'Status': 'Enabled', 'Filter': {'Prefix': ''},
                    'Expiration': {'Days': cloud_gate.settings().whole('artifact_days')},
                    'AbortIncompleteMultipartUpload': {'DaysAfterInitiation': 1}}
            _ = api.call('put-bucket-lifecycle-configuration', *location, '--lifecycle-configuration',
                         json.dumps({'Rules': [rule]}), service='s3api')
            arn = f'arn:aws:s3:::{name}'
            tls = {'Version': '2012-10-17', 'Statement': [{'Effect': 'Deny', 'Principal': '*', 'Action': 's3:*',
                'Resource': [arn, arn + '/*'], 'Condition': {'Bool': {'aws:SecureTransport': 'false'}}}]}
            _ = api.call('put-bucket-policy', *location, '--policy', json.dumps(tls), service='s3api')
            # The Name tag marks completion of setup.
            _ = api.call('put-bucket-tagging', *location, '--tagging',
                         json.dumps({'TagSet': [*tags, {'Key': 'Name', 'Value': 'cloud-claude-gate'}]}), service='s3api')
        return bucket

    def upload(self, bucket: GpuTrialBucket, key: str, path: Path, timeout_s: int, *,
               before_upload: Callable[[], None] = lambda: None) -> None:
        api = self.gates.regional_api(bucket.region)
        if path.stat().st_size < 5 * 1024**3:
            body = str(path)
            before_upload()
            _ = api.call('put-object', '--bucket', bucket.name, '--key', key, '--body', body,
                         service='s3api', timeout_s=timeout_s)
        else:
            source = str(path)
            destination = 's3://' + bucket.name + '/' + key
            before_upload()
            _ = api.call('cp', source, destination, '--only-show-errors', service='s3', timeout_s=timeout_s)

    def trial_upload_timeout(self, online: dict[str, object], lifetime_s: int, transfers_left: int, *,
                             s3_checks: int = 0) -> int:
        if 'stop_at' not in online:
            return lifetime_s
        # Reserve time for S3 checks and signing, then quota, usage, price, and launch.
        s3_and_signing = s3_checks + len(GPU_TRIAL_REQUEST_INPUTS) + 1
        regional = self.gates.regional_api(ledger.text(online, 'region'))
        remaining = (ledger.instant(online, 'stop_at') - self.gates.clock()
                     - self.gates.api.timeout_s * s3_and_signing - regional.timeout_s * 4)
        if remaining <= transfers_left:
            raise GpuTrialStopReached()
        return min(lifetime_s, math.floor(remaining / max(1, transfers_left)))

    def upload_trial_inputs(self, online: dict[str, object], uploads: Sequence[tuple[str, Path]],
                            lifetime_s: int, *, before_upload: Callable[[], None], s3_checks: int = 0) -> None:
        if not uploads:
            return
        bucket = gpu_input_bucket(online)
        label = f'GPU request inputs in {bucket.region} for trial {ledger.text(online, "trial")}'
        with self.gates.book.gpu_bucket_writes(label, self.gates.clock):
            for index, (key, path) in enumerate(uploads):
                timeout = self.trial_upload_timeout(online, lifetime_s, len(uploads) - index, s3_checks=s3_checks)
                self.upload_trial_input(bucket, key, path, timeout, lifetime_s, before_upload)

    def upload_trial_input(self, bucket: GpuTrialBucket, key: str, path: Path, timeout: int,
                           lifetime_s: int, before_upload: Callable[[], None]) -> None:
        try:
            self.upload(bucket, key, path, timeout, before_upload=before_upload)
        except GpuAwsTimeout as error:
            if timeout < lifetime_s:
                raise GpuTrialStopReached() from error
            raise

    def download_trial_object(self, bucket: GpuTrialBucket, key: str, path: Path, *, timeout_s: float) -> None:
        _ = self.gates.regional_api(bucket.region).call('get-object', '--bucket', bucket.name, '--key', key, str(path),
                                service='s3api', timeout_s=timeout_s)

    def add_legacy_inputs(self, archive: tarfile.TarFile, inputs: Path, staging: Path, online: dict[str, object],
                          *, source_hash: str, lifetime_s: int, s3_checks: int) -> None:
        source = inputs / 'source.tar'
        cargo = inputs / 'cargo-home'
        if source.is_file() and cargo.is_dir():
            archive.add(source, arcname=source.name)
            archive.add(cargo, arcname=cargo.name)
            return
        saved = staging / 'legacy-payload.tar'
        key = gpu_trial_input_key(online, 'payload.tar')
        timeout = self.trial_upload_timeout(online, lifetime_s, 3, s3_checks=s3_checks)
        try:
            self.download_trial_object(gpu_input_bucket(online), key, saved, timeout_s=timeout)
        except GpuAwsTimeout as error:
            if timeout < lifetime_s:
                raise GpuTrialStopReached() from error
            raise
        except cloud_gate.AwsServiceFailure as error:
            if error.code in ('403', '404', 'NoSuchKey'):
                raise ValueError('The saved GPU payload is unavailable. Prepare a new GPU trial.') from error
            raise
        try:
            if digest(saved) != ledger.text(online, 'payload_sha256'):
                raise ValueError('the payload SHA-256 differs')
            with tarfile.open(saved) as previous:
                source_entry = previous.getmember('source.tar')
                cargo_entry = previous.getmember('cargo-home')
                if not source_entry.isfile() or not cargo_entry.isdir():
                    raise ValueError('the source or Cargo home has an invalid archive entry')
                source_data = previous.extractfile(source_entry)
                assert source_data is not None
                checksum = hashlib.sha256()
                with source_data:
                    while chunk := source_data.read(1024**2):
                        checksum.update(chunk)
                if checksum.hexdigest() != source_hash:
                    raise ValueError('the source SHA-256 differs')
                for member in previous.getmembers():
                    if member.name == 'source.tar' or member.name == 'cargo-home' or member.name.startswith('cargo-home/'):
                        if '..' in Path(member.name).parts:
                            raise ValueError('the archive entry leaves its input directory')
                        _ = tarfile.data_filter(member, str(staging))
                        if member.isfile():
                            content = previous.extractfile(member)
                            assert content is not None
                            with content:
                                archive.addfile(member, content)
                        else:
                            archive.addfile(member)
        except (KeyError, tarfile.TarError, ValueError) as error:
            raise ValueError(f'The saved GPU payload is invalid ({error}). Prepare a new GPU trial.') from error

    def input_availability(self, bucket: GpuTrialBucket, key: str, *,
                           verify_checksum: bool = False) -> GpuInputAvailable | GpuInputMissing:
        checksum_mode = ('--checksum-mode', 'ENABLED') if verify_checksum else ()
        try:
            metadata = self.gates.regional_api(bucket.region).call(
                'head-object', '--bucket', bucket.name, '--key', key, *checksum_mode, service='s3api')
        except AwsUnavailable as error:
            code = error.code if isinstance(error, cloud_gate.AwsServiceFailure) else aws_error_code(error, allow_status=True)
            if code in ('403', '404'):
                return GpuInputMissing()
            raise
        if 'Expiration' not in metadata:
            return GpuInputAvailable(math.inf, metadata)
        return GpuInputAvailable(s3_expiration(metadata).timestamp(), metadata)

    def archive_retention_days(self, archive: StoredHanaArchive, stop_at: int) -> Decimal:
        metadata = self.gates.api.call('head-object', '--bucket', archive.archive_bucket,
                                       '--key', archive.archive_s3_key, service='s3api')
        expiration = s3_expiration(metadata)
        created = datetime.fromisoformat(ledger.text(metadata, 'LastModified'))
        if created.tzinfo is None or expiration <= created:
            raise ValueError('The Hana archive has invalid S3 retention dates')
        if expiration.timestamp() <= stop_at:
            raise ValueError('The Hana archive expires before the GPU box can stop')
        return Decimal((expiration - created) // timedelta(seconds=1)) / 86400

    def required_input_expiration(self, bucket: GpuTrialBucket, key: str) -> float:
        evidence = self.input_availability(bucket, key)
        if isinstance(evidence, GpuInputMissing):
            raise ValueError(f'The GPU trial input {key} is missing or unreadable. Prepare a new GPU trial.')
        return evidence.expires_at

    def copy_regional_closure(self, origin: GpuTrialBucket, destination: GpuTrialBucket,
                              entry: SharedGpuInput, source: GpuInputAvailable, request: ledger.GpuClosureCopy,
                              parts: Sequence[ClosureCopyPart], timeout_s: int, *,
                              before_upload: Callable[[], None], stop_event: Event) -> ledger.GpuBundleTransfer:
        size = request.transfer.size_bytes
        if source.metadata.get('ContentLength') != size:
            raise ValueError('The home GPU closure has a missing or incorrect size')
        api = self.gates.regional_api(destination.region)
        location = ('--bucket', destination.name, '--key', entry.key)
        composite = hashlib.sha256(b''.join(part.sha256 for part in parts)).digest()
        checksum = base64.b64encode(composite).decode('ascii') + f'-{len(parts)}'
        request = replace(request, reserved_at=int(self.gates.clock()))
        booking = self.gates.book.reserve_gpu_closure_copy(self.gates.settings_path, request)
        if isinstance(booking, ledger.GateCapReached):
            raise GpuClosureCopyBudgetStop(booking.reason)
        metadata = {'sha256': entry.checksum, 'multipart-sha256': checksum,
                    'copied-for': booking.trial.trial_id, 'closure-copy-id': booking.copy_id}
        try:
            copy_from = ('--copy-source', quote(origin.name + '/' + entry.key),
                         '--copy-source-if-match', ledger.text(source.metadata, 'ETag'))
            arguments = (*location, '--checksum-algorithm', 'SHA256', '--metadata', json.dumps(metadata))
            if stop_event.is_set():
                raise CancelledError()
            before_upload()
            created = api.call('create-multipart-upload', *arguments, service='s3api')
            upload = ('--upload-id', ledger.text(created, 'UploadId'))
        except Exception:
            self.gates.book.interrupt_gpu_closure_copy(booking.identity, int(self.gates.clock()))
            raise
        completed: list[dict[str, object]] = []
        try:
            for number, part in enumerate(parts, 1):
                if stop_event.is_set():
                    raise CancelledError()
                # S3 requires a source larger than 5 MB when the request specifies a range.
                byte_range = ('--copy-source-range', f'bytes={part.first}-{part.last}') if len(parts) > 1 else ()
                requested_at = int(self.gates.clock())
                self.gates.book.start_gpu_closure_copy_part(booking.identity, part.last + 1, requested_at)
                copied = api.call('upload-part-copy', *location, *upload, *copy_from, *byte_range,
                                  '--part-number', str(number), service='s3api', timeout_s=timeout_s)
                result = mapping(copied['CopyPartResult'])
                reported_at = aws_timestamp(result.get('LastModified'))
                transferred_at = int(self.gates.clock() if reported_at == 'unreported' else reported_at)
                self.gates.book.finish_gpu_closure_copy_part(booking.identity, part.last + 1, transferred_at)
                expected = base64.b64encode(part.sha256).decode('ascii')
                if result.get('ChecksumSHA256') != expected:
                    raise ValueError('The copied GPU closure part differs from the prepared closure')
                completed.append({'PartNumber': number, 'ETag': ledger.text(result, 'ETag'), 'ChecksumSHA256': expected})
            if stop_event.is_set():
                raise CancelledError()
            _ = api.call('complete-multipart-upload', *location, *upload, '--multipart-upload', json.dumps({'Parts': completed}),
                         service='s3api', timeout_s=timeout_s)
        except Exception:
            try:
                _ = api.call('abort-multipart-upload', *location, *upload, service='s3api')
            except (AwsUnavailable, subprocess.SubprocessError):
                pass
            finally:
                self.gates.book.interrupt_gpu_closure_copy(booking.identity, int(self.gates.clock()))
            raise
        _ = self.gates.book.complete_gpu_closure_copy(booking.identity, int(self.gates.clock()))
        verified = api.call('head-object', *location, '--checksum-mode', 'ENABLED', service='s3api')
        _ = regional_closure_metadata(verified, entry, size)
        return booking.transfer

    def prepare_shared_transfers(
        self, folder: Path, online: dict[str, object], inputs: Sequence[SharedGpuInput], staging: ExitStack, *,
        last_stop_at: int,
    ) -> tuple[list[SharedGpuInput], PreparedRegionalClosure | NoRegionalClosureCopy]:
        bucket = gpu_input_bucket(online)
        origin = gpu_result_bucket(online)
        uploads: list[SharedGpuInput] = []
        regional_closure: PreparedRegionalClosure | NoRegionalClosureCopy = NoRegionalClosureCopy()
        for entry in inputs:
            copy = entry.name == 'closure.export' and bucket != origin
            evidence = self.input_availability(bucket, entry.key, verify_checksum=copy)
            if copy:
                sizes = mapping(online.get('bundle_sizes', {}))
                size = ledger.nonnegative_integer(sizes, entry.name) if entry.name in sizes else entry.path.stat().st_size
                if isinstance(evidence, GpuInputAvailable) and self.record_regional_closure(
                        folder, online, bucket, entry, evidence, size, last_stop_at):
                    continue
                regional_closure = PreparedRegionalClosure(entry, size, closure_copy_parts(entry, size))
            elif isinstance(evidence, GpuInputAvailable) and evidence.expires_at > last_stop_at:
                self.log_reused_input(entry, evidence)
            else:
                uploads.append(replace(entry, path=self.prepare_shared_upload(entry, staging)))
        return uploads, regional_closure

    def _transfer_input_batch(self, folder: Path, online: dict[str, object], uploads: Sequence[SharedGpuInput],
                              closure: PreparedRegionalClosure | NoRegionalClosureCopy, *,
                              last_stop_at: int, lifetime_s: int, daily_limit: DailyLimitScope,
                              transfers_after: int = 0) -> None:
        wait_lock = Lock()
        stop_event = Event()
        upload = partial(self.transfer_shared_inputs, folder, online, uploads, wait_lock=wait_lock, stop_event=stop_event,
                         last_stop_at=last_stop_at, lifetime_s=lifetime_s, transfers_after=transfers_after)
        if isinstance(closure, NoRegionalClosureCopy):
            upload()
            return
        copy = partial(self.transfer_regional_closure, folder, online, closure, wait_lock=wait_lock, stop_event=stop_event,
                       last_stop_at=last_stop_at, lifetime_s=lifetime_s, daily_limit=daily_limit)
        if not uploads:
            copy()
            return
        failures: list[tuple[str, BaseException]] = []
        start_lock = Lock()

        def transfer(path: str, operation: Callable[[], None]) -> None:
            # Start only after the executor registers both transfers.
            with start_lock:
                if failures:
                    return
            try:
                operation()
            except BaseException as error:
                failures.append((path, error))
                raise

        with _defer_input_batch_interrupt(lambda error: failures.append(('batch', error))):
            workers = ThreadPoolExecutor(max_workers=2)
            futures: tuple[Future[None], ...] = ()
            try:
                with start_lock:
                    try:
                        copying = workers.submit(transfer, 'copy', copy)
                        uploading = workers.submit(transfer, 'upload', upload)
                        futures = (copying, uploading)
                    except BaseException as error:
                        failures.append(('batch', error))
                # Check for a recorded interrupt even if both transfers still run.
                while not failures and any(not future.done() for future in futures):
                    _ = wait(futures, timeout=1, return_when=FIRST_EXCEPTION)
            except BaseException as error:
                failures.append(('batch', error))
            finally:
                while True:
                    try:
                        if failures:
                            stop_event.set()
                        # Wait for both transfers even if an interrupt breaks the thread join.
                        _ = wait(futures)
                        workers.shutdown()
                        break
                    except BaseException as error:
                        failures.append(('batch', error))
        if failures:
            for path, error in failures[1:]:
                if path != 'batch' and not isinstance(error, CancelledError):
                    detail = ' '.join(str(error).splitlines()) or type(error).__name__
                    _ = sys.stderr.write(f'GPU input {path} also failed: {detail}\n')
            _ = sys.stderr.flush()
            raise failures[0][1]

    @contextmanager
    def _lock_input_transfer(self, folder: Path, bucket: GpuTrialBucket, key: str, *, owner: str,
                             action: Literal['copy', 'upload'], wait_policy: _BatchInputWait) -> Generator[None]:
        with self.gates.book.gpu_input_uploads(bucket.region, key, trial=owner, action=action, clock=self.gates.clock,
                                              wait_file=folder / GPU_INPUT_WAIT_NAME, wait_policy=wait_policy):
            yield

    def _record_input_upload(self, path: Path, online: dict[str, object]) -> None:
        with self._input_state_lock:
            record_upload_attempt(path, online)

    def transfer_shared_inputs(self, folder: Path, online: dict[str, object], uploads: Sequence[SharedGpuInput], *,
                               wait_lock: Lock, last_stop_at: int, lifetime_s: int, transfers_after: int = 0,
                               stop_event: Event) -> None:
        bucket = gpu_input_bucket(online)
        owner = ledger.text(online, 'trial')
        before_upload = partial(self._record_input_upload, folder / 'online.json', online)
        wait_policy = _BatchInputWait(stop_event, wait_lock)
        for entry in uploads:
            if stop_event.is_set():
                raise CancelledError()
            evidence = self.input_availability(bucket, entry.key)
            if isinstance(evidence, GpuInputAvailable) and evidence.expires_at > last_stop_at:
                self.log_reused_input(entry, evidence)
                continue
            with self._lock_input_transfer(folder, bucket, entry.key, owner=owner, action='upload',
                                           wait_policy=wait_policy):
                current = self.input_availability(bucket, entry.key)
                if isinstance(current, GpuInputAvailable) and current.expires_at > last_stop_at:
                    self.log_reused_input(entry, current)
                    continue
                timeout = self.trial_upload_timeout(online, lifetime_s, 1 + transfers_after)
                if stop_event.is_set():
                    raise CancelledError()
                with self._log_input_transfer(entry, bucket, 'upload', entry.path.stat().st_size):
                    self.upload_trial_input(bucket, entry.key, entry.path, timeout, lifetime_s, before_upload)

    @staticmethod
    def prepare_shared_upload(entry: SharedGpuInput, staging: ExitStack) -> Path:
        path = entry.path
        if path.name == 'cargo-home':
            directory = staging.enter_context(TemporaryDirectory(prefix='upload-', dir=path.parent))
            archive = Path(directory) / entry.name
            archive_cargo_home(path, archive)
            path = archive
        if digest(path) != entry.checksum:
            raise ValueError(f'The GPU trial input {entry.name} differs from its saved SHA-256')
        return path

    def log_reused_input(self, entry: SharedGpuInput, evidence: GpuInputAvailable) -> None:
        until = ('with no expiration' if math.isinf(evidence.expires_at) else
                 f'until {datetime.fromtimestamp(evidence.expires_at, UTC):%Y-%m-%d %H:%M UTC}')
        at = datetime.fromtimestamp(self.gates.clock(), UTC)
        name = f'{Path(entry.name).stem} {entry.checksum[:12]}'
        _ = sys.stderr.write(f'{at:%Y-%m-%d %H:%M:%S UTC} GPU trial {name} is in S3 {until} (upload skipped)\n')
        _ = sys.stderr.flush()

    @contextmanager
    def _log_input_transfer(self, entry: SharedGpuInput, bucket: GpuTrialBucket, action: Literal['copy', 'upload'],
                            size: int) -> Generator[None]:
        name = f'{Path(entry.name).stem} {entry.checksum[:12]}'
        label = f'GPU trial {name} {action} to {bucket.region}'

        def log(message: str) -> None:
            at = datetime.fromtimestamp(self.gates.clock(), UTC)
            _ = sys.stderr.write(f'{at:%Y-%m-%d %H:%M:%S UTC} {label} {message}\n')
            _ = sys.stderr.flush()

        started = time.monotonic()
        log(f'started, {size / 10**9:.2f} GB')
        try:
            yield
        except BaseException:
            log(f'failed in {time.monotonic() - started:.2f} s')
            raise
        else:
            log(f'done in {time.monotonic() - started:.2f} s')

    def transfer_regional_closure(self, folder: Path, online: dict[str, object], closure: PreparedRegionalClosure, *,
                                  wait_lock: Lock, last_stop_at: int, lifetime_s: int,
                                  daily_limit: DailyLimitScope, stop_event: Event) -> None:
        bucket, origin = gpu_input_bucket(online), gpu_result_bucket(online)
        owner = ledger.text(online, 'trial')
        entry, size = closure.entry, closure.size
        before_upload = partial(self._record_input_upload, folder / 'online.json', online)
        wait_policy = _BatchInputWait(stop_event, wait_lock)
        if stop_event.is_set():
            raise CancelledError()
        evidence = self.input_availability(bucket, entry.key, verify_checksum=True)
        if isinstance(evidence, GpuInputAvailable) and self.record_regional_closure(
                folder, online, bucket, entry, evidence, size, last_stop_at):
            return
        for can_seed_home in (True, False):
            with self._lock_input_transfer(folder, bucket, entry.key, owner=owner, action='copy',
                                           wait_policy=wait_policy):
                evidence = self.input_availability(bucket, entry.key, verify_checksum=True)
                if isinstance(evidence, GpuInputAvailable) and self.record_regional_closure(
                        folder, online, bucket, entry, evidence, size, last_stop_at):
                    return
                source = self.input_availability(origin, entry.key)
                if isinstance(source, GpuInputAvailable):
                    timeout = self.trial_upload_timeout(online, lifetime_s, 1)
                    values = conf.read_or_repository('cloud_gate', missing_keys_from_repository=True)
                    rate = values.value('gpu_size_trial.transfer_usd_per_gb', money)
                    scope = ledger.GateTrialBudget(owner, conf.decimal(ledger.text(online, 'limit_usd')))
                    request = ledger.GpuClosureCopy(uuid4().hex, scope, bucket.name, entry.key,
                        ledger.GpuBundleTransfer(size, Decimal(size) * rate / 10**9),
                        int(self.gates.clock()), daily_limit, route=ledger.GpuClosureCopyRoute(origin.region, bucket.region))
                    with self._log_input_transfer(entry, bucket, 'copy', size):
                        transfer = self.copy_regional_closure(origin, bucket, entry, source, request, closure.parts,
                                                              timeout, before_upload=before_upload, stop_event=stop_event)
                    self.save_regional_closure(folder, online, bucket, {'size_bytes': size, 'usd': str(transfer.usd)})
                    return
            if can_seed_home:
                with self._lock_input_transfer(folder, origin, entry.key, owner=owner, action='upload',
                                               wait_policy=wait_policy):
                    if isinstance(self.input_availability(origin, entry.key), GpuInputMissing):
                        if entry.path.stat().st_size != size or digest(entry.path) != entry.checksum:
                            raise ValueError('The prepared GPU closure differs from its saved size or SHA-256')
                        timeout = self.trial_upload_timeout(online, lifetime_s, 1)
                        if stop_event.is_set():
                            raise CancelledError()
                        with self._log_input_transfer(entry, origin, 'upload', size):
                            self.upload(origin, entry.key, entry.path, timeout, before_upload=before_upload)
        raise ValueError('The home GPU closure has a missing or incorrect size')

    def record_regional_closure(self, folder: Path, online: dict[str, object], bucket: GpuTrialBucket,
                                entry: SharedGpuInput, evidence: GpuInputAvailable, size: int, last_stop_at: int) -> bool:
        reusable = evidence.expires_at > last_stop_at
        metadata = mapping(evidence.metadata.get('Metadata', {}))
        copy_id = metadata.get('closure-copy-id')
        same_trial = metadata.get('copied-for') == online['trial']
        if reusable or isinstance(copy_id, str):
            _ = regional_closure_metadata(evidence.metadata, entry, size)
        recorded: dict[str, object] = {'size_bytes': size}
        if isinstance(copy_id, str):
            identity = ledger.GpuClosureCopyIdentity(copy_id, ledger.text(metadata, 'copied-for'), bucket.name, entry.key)
            done = self.gates.book.complete_gpu_closure_copy(identity, int(self.gates.clock()))
            if same_trial:
                recorded['usd'] = str(done.transfer.usd)
        if reusable:
            self.log_reused_input(entry, evidence)
            if same_trial:
                self.save_regional_closure(folder, online, bucket, recorded)
        return reusable

    def save_regional_closure(self, folder: Path, online: dict[str, object], bucket: GpuTrialBucket,
                              recorded: dict[str, object]) -> None:
        with self._input_state_lock:
            copies = mapping(online.get('regional_closure_copies', {}))
            if bucket.name not in copies:
                copies[bucket.name] = recorded
                online['regional_closure_copies'] = copies
                save_online_trial(folder / 'online.json', online)

    def artifacts(self, folder: Path, online: dict[str, object]) -> None:
        folder = host_trial_folder(folder)
        online_path = folder / 'online.json'
        manifest = read_json(folder / 'manifest.json')
        inputs_folder = trial_input_folder(folder, manifest)
        hashes = mapping(manifest['sha256'])
        mode = nextest_request(manifest)
        comparison = isinstance(mode, GpuSizeComparison)
        standard_spot = isinstance(mode, HanaGpuRequest) and mode.quota_class is ledger.SpotQuotaClass.STANDARD
        guest = guest_program(require_hardware_vulkan=not standard_spot)
        _check_guest_program(guest)
        guest_bytes = guest.encode('utf-8')
        guest_hash = hashlib.sha256(guest_bytes).hexdigest()
        with (open_regular_input(folder / 'closure.json') as descriptor,
              os.fdopen(descriptor, 'rb', closefd=False) as record):
            closure_bytes = record.read()
        closure_hash = hashlib.sha256(closure_bytes).hexdigest()
        if 'closure.json' in hashes and closure_hash != hashes['closure.json']:
            raise ValueError('The GPU trial input closure.json differs from its saved SHA-256')
        closure = mapping(cast(object, json.loads(closure_bytes)))
        public_paths = string_list(closure.get('public_paths', []))
        if any(re.fullmatch(STORE_PATH_PATTERN, path) is None for path in public_paths):
            raise ValueError('The GPU closure has an invalid public store path')
        public_bytes = ''.join(path + '\n' for path in public_paths).encode()
        public_hash = hashlib.sha256(public_bytes).hexdigest() if public_bytes else None
        uploaded = online.get('uploaded') is True
        missing_region = 'bucket_region' not in online
        _ = online.setdefault('bucket_region', self.gates.api.region)
        if uploaded and (comparison or online.get('guest_sha256') == guest_hash):
            self.repack_uploaded_payload(folder, online, closure_bytes, public_bytes, current_guest=guest_bytes,
                                         inputs=inputs_folder)
            if missing_region:
                save_online_trial(online_path, online)
            return
        if not uploaded and 'public_paths' in closure and 'closure.json' not in hashes:
            raise ValueError('The GPU closure has no saved SHA-256. Prepare the trial again.')
        if uploaded and online.get('closure_json_sha256', closure_hash) != closure_hash:
            raise ValueError('The GPU closure differs from the saved payload. Prepare the trial again.')

        payload_names = ['runtime.env', 'gpu-trial.nix', 'request.json']
        if comparison:
            payload_names += ['inventory.json', 'gpu_trial_wrapper.py']
        legacy = uploaded and 'cargo_home_sha256' not in online
        before_upload = partial(record_upload_attempt, online_path, online)
        with trial_upload_folder(folder, inputs_folder, 'upload-') as staging, ExitStack() as shared_staging:
            guest_path = staging / 'guest.py'
            _ = guest_path.write_text(guest, encoding='utf-8')
            with trial_payload(folder, inputs_folder, staging, replacement=uploaded) as (payload, stream):
                lifetime_s = ledger.instant(online, 'lifetime_minutes') * 60
                prefix = GPU_TRIAL_REQUEST_PREFIX + ledger.text(online, 'trial')
                uploads: list[SharedGpuInput] = []
                regional_closure: PreparedRegionalClosure | NoRegionalClosureCopy = NoRegionalClosureCopy()
                other_uploads: list[tuple[str, Path]] = []
                last_stop_at = 0
                daily_limit = mode.daily_limit if isinstance(mode, HanaGpuRequest) else COUNTED_IN_DAILY_LIMIT
                shared_fields: dict[str, object] = {}
                confirmation: dict[str, object] = {}
                s3_checks_after_upload = 0
                if uploaded:
                    stop_at = (ledger.instant(online, 'stop_at') if 'stop_at' in online else
                               int(self.gates.clock()) + lifetime_s)
                    if not online.get('closure_by_sha256'):
                        s3_checks_after_upload = 1
                    elif not shared_inputs_cover_stop(online, stop_at):
                        s3_checks_after_upload = len(saved_shared_inputs(folder, online, manifest))
                    _ = self.trial_upload_timeout(online, lifetime_s, 2, s3_checks=s3_checks_after_upload)
                    if not legacy:
                        hashes['cargo-home.tar'] = ledger.text(online, 'cargo_home_sha256')
                    if 'confirmed_inputs' in online:
                        confirmation.update(mapping(online['confirmed_inputs']))
                        confirmation['objects'] = dict(mapping(confirmation['objects']))
                        for name in GPU_TRIAL_REQUEST_INPUTS:
                            _ = mapping(confirmation['objects']).pop(gpu_trial_input_key(online, name), None)
                else:
                    _ = self.trial_upload_timeout(online, lifetime_s, 2, s3_checks=len(GPU_SHARED_INPUTS))
                    cargo = staging / 'cargo-home.tar'
                    archive_cargo_home(inputs_folder / 'cargo-home', cargo)
                    cargo_hash = digest(cargo)
                    hashes['cargo-home.tar'] = cargo_hash
                    last_stop_at = (ledger.instant(online, 'stop_at') if 'stop_at' in online else
                                    int(self.gates.clock()) + lifetime_s * len(string_list(online['types'])))
                    inputs = [SharedGpuInput(name, cargo if name == cargo.name else inputs_folder / name,
                                             ledger.text(hashes, name)) for name in GPU_SHARED_INPUTS]
                    objects = {entry.key: entry.checksum for entry in inputs}
                    if comparison:
                        archive_key = prefix + '/' + HANA_ARCHIVE_NAME
                        other_uploads.append((archive_key, inputs_folder / HANA_ARCHIVE_NAME))
                        objects[archive_key] = ledger.text(hashes, HANA_ARCHIVE_NAME)
                    confirmation.update(bucket=asdict(gpu_input_bucket(online)), objects=objects)
                    shared_fields.update(closure_by_sha256=True, cargo_home_sha256=cargo_hash,
                                         bundle_sizes={entry.name: entry.path.stat().st_size for entry in inputs},
                                         shared_inputs_valid_through=last_stop_at)
                    if comparison:
                        mapping(shared_fields['bundle_sizes'])[HANA_ARCHIVE_NAME] = (
                            inputs_folder / HANA_ARCHIVE_NAME).stat().st_size
                    uploads, regional_closure = self.prepare_shared_transfers(folder, online, inputs, shared_staging,
                                                                              last_stop_at=last_stop_at)
                hashes.update({'guest.py': guest_hash, 'closure.json': closure_hash})
                # Keep the prepared manifest identity for local input cleanup.
                uploaded_manifest = staging / 'manifest.json'
                write_json(uploaded_manifest, manifest)
                with tarfile.open(fileobj=stream, mode='w') as archive:
                    for name in payload_names:
                        archive.add(folder / name, arcname=name)
                    if legacy:
                        self.add_legacy_inputs(archive, inputs_folder, staging, online,
                                               source_hash=ledger.text(hashes, 'source.tar'),
                                               lifetime_s=lifetime_s, s3_checks=s3_checks_after_upload)
                    add_payload_member(archive, 'closure.json', closure_bytes)
                    if public_bytes:
                        add_payload_member(archive, 'public-paths', public_bytes)
                    archive.add(guest_path, arcname='guest.py')
                    archive.add(uploaded_manifest, arcname='manifest.json')
                stream.flush()
                payload_hash = digest(payload)
                manifest_hash = digest(uploaded_manifest)
                if uploaded:
                    prefix += '/payloads/' + payload_hash
                keys = {name: prefix + '/' + name for name in GPU_TRIAL_REQUEST_INPUTS}
                final_uploads = [(keys['payload.tar'], payload), *other_uploads, (keys['manifest.json'], uploaded_manifest)]
                self._transfer_input_batch(folder, online, uploads, regional_closure, last_stop_at=last_stop_at,
                                           lifetime_s=lifetime_s, daily_limit=daily_limit, transfers_after=len(final_uploads))
                self.upload_trial_inputs(online, final_uploads, lifetime_s, s3_checks=s3_checks_after_upload,
                                         before_upload=before_upload)
                saved = {**online, **shared_fields, 'uploaded': True}
                if 'bundle_sizes' in saved:
                    saved['bundle_sizes'] = {**mapping(saved['bundle_sizes']), 'payload.tar': os.fstat(stream.fileno()).st_size}
                saved.update(request_keys=keys, manifest_sha256=manifest_hash, guest_sha256=guest_hash,
                             payload_sha256=payload_hash, closure_json_sha256=closure_hash)
                _ = saved.pop('repacked_payload', None)
                if public_hash is not None:
                    saved['public_paths_sha256'] = public_hash
                else:
                    _ = saved.pop('public_paths_sha256', None)
                if confirmation:
                    mapping(confirmation['objects']).update({keys['payload.tar']: payload_hash,
                                                              keys['manifest.json']: manifest_hash})
                    saved['confirmed_inputs'] = confirmation
                save_online_trial(online_path, saved)
                online.clear()
                online.update(saved)

    def repack_uploaded_payload(self, folder: Path, online: dict[str, object],
                                closure_bytes: bytes, public_bytes: bytes, *, current_guest: bytes, inputs: Path) -> None:
        bucket = gpu_input_bucket(online)
        lifetime_s = ledger.instant(online, 'lifetime_minutes') * 60
        closure_hash = hashlib.sha256(closure_bytes).hexdigest()
        public_hash = hashlib.sha256(public_bytes).hexdigest() if public_bytes else None
        saved_closure_hash = online.get('closure_json_sha256')
        if 'closure_json_sha256' not in online:
            saved_closure_hash = mapping(read_json(folder / 'manifest.json')['sha256']).get('closure.json')
        repack = saved_closure_hash != closure_hash or online.get('public_paths_sha256') != public_hash
        timeout = self.trial_upload_timeout(online, lifetime_s, 3 if repack else 1)
        with trial_upload_folder(folder, inputs, 'repack-') as directory:
            old_payload = directory / 'saved.tar'
            payload = directory / 'payload.tar'
            manifest_path = directory / 'manifest.json'
            self.download_trial_object(bucket, gpu_trial_input_key(online, 'payload.tar'), old_payload, timeout_s=timeout)
            if digest(old_payload) != ledger.text(online, 'payload_sha256'):
                raise ValueError('The uploaded GPU payload differs from its saved SHA-256')
            with tarfile.open(old_payload, mode='r:') as saved, ExitStack() as writes:
                guests = [member for member in saved.getmembers() if Path(member.name) == Path('guest.py')]
                if len(guests) != 1 or guests[0].name != 'guest.py' or not guests[0].isfile():
                    raise ValueError('GpuGuestCompileError: The saved GPU payload needs one regular guest.py file.')
                guest_file = saved.extractfile(guests[0])
                assert guest_file is not None
                with guest_file:
                    if guest_file.read(len(current_guest) + 1) != current_guest:
                        reason = 'The saved GPU guest differs from the current guest.'
                        raise ValueError(f'GpuGuestCompileError: {reason} Prepare a new GPU trial.')
                if not repack:
                    return
                updated = writes.enter_context(tarfile.open(payload, mode='w'))
                original = saved.extractfile('closure.json')
                if original is None or original.read() != closure_bytes:
                    raise ValueError('The GPU closure differs from the saved payload. Prepare the trial again.')
                record = saved.extractfile('manifest.json')
                if record is None:
                    raise ValueError('The saved GPU payload has no manifest. Prepare the trial again.')
                manifest = mapping(cast(object, json.load(record)))
                hashes = mapping(manifest['sha256'])
                if hashes.get('closure.json', closure_hash) != closure_hash:
                    raise ValueError('The GPU closure differs from the saved payload manifest')
                hashes['closure.json'] = closure_hash
                for member in saved:
                    if member.name in ('manifest.json', 'public-paths'):
                        continue
                    contents = saved.extractfile(member) if member.isfile() else None
                    updated.addfile(member, contents)
                write_json(manifest_path, manifest)
                add_payload_member(updated, 'manifest.json', manifest_path.read_bytes())
                if public_bytes:
                    add_payload_member(updated, 'public-paths', public_bytes)
            replacement = {**online, 'repacked_payload': True, 'payload_sha256': digest(payload),
                           'closure_json_sha256': closure_hash, 'manifest_sha256': digest(manifest_path)}
            _ = replacement.pop('request_keys', None)
            if public_bytes:
                replacement['public_paths_sha256'] = public_hash
            else:
                _ = replacement.pop('public_paths_sha256', None)
            if 'bundle_sizes' in online:
                replacement['bundle_sizes'] = {**mapping(online['bundle_sizes']), 'payload.tar': payload.stat().st_size}
            # Keep the saved payload usable until the new upload record is saved.
            files = [(gpu_trial_input_key(replacement, 'payload.tar'), payload),
                     (gpu_trial_input_key(replacement, 'manifest.json'), manifest_path)]
            self.upload_trial_inputs(replacement, files, lifetime_s, before_upload=lambda: None)
            if 'confirmed_inputs' in online:
                confirmation = mapping(online['confirmed_inputs'])
                if confirmation['bucket'] == asdict(bucket):
                    objects = dict(mapping(confirmation['objects']))
                    for name, checksum in (('payload.tar', replacement['payload_sha256']),
                                           ('manifest.json', digest(manifest_path))):
                        _ = objects.pop(gpu_trial_input_key(online, name), None)
                        objects[gpu_trial_input_key(replacement, name)] = checksum
                    replacement['confirmed_inputs'] = {**confirmation, 'objects': objects}
            save_online_trial(folder / 'online.json', replacement)
            online.clear()
            online.update(replacement)

    def refresh_shared_inputs(self, folder: Path, online: dict[str, object], manifest: dict[str, object], *,
                              stop_at: int, last_stop_at: int, lifetime_s: int) -> None:
        if not online.get('closure_by_sha256'):
            return
        if shared_inputs_cover_stop(online, stop_at):
            return
        inputs = saved_shared_inputs(folder, online, manifest)
        _ = self.trial_upload_timeout(online, lifetime_s, 0, s3_checks=len(inputs))
        mode = nextest_request(manifest)
        online['input_refresh_pending'] = True
        save_online_trial(folder / 'online.json', online)
        daily_limit = mode.daily_limit if isinstance(mode, HanaGpuRequest) else COUNTED_IN_DAILY_LIMIT
        with ExitStack() as staging:
            uploads, regional_closure = self.prepare_shared_transfers(folder, online, inputs, staging,
                                                                      last_stop_at=last_stop_at)
            self._transfer_input_batch(folder, online, uploads, regional_closure, last_stop_at=last_stop_at,
                                       lifetime_s=lifetime_s, daily_limit=daily_limit)
        online['shared_inputs_valid_through'] = last_stop_at
        _ = online.pop('input_refresh_pending')
        save_online_trial(folder / 'online.json', online)

    def trial_input_expirations(self, online: dict[str, object], *, comparison: bool) -> dict[str, float]:
        bucket = gpu_input_bucket(online)
        names = ['payload.tar', 'manifest.json']
        if comparison:
            names.append(HANA_ARCHIVE_NAME)
        if not online.get('closure_by_sha256'):
            names.append('closure.export')
        return {name: self.required_input_expiration(bucket, gpu_trial_input_key(online, name)) for name in names}

    def signed_links(self, folder: Path, online: dict[str, object], request: dict[str, object]) -> dict[str, str]:
        signing = gpu_signing_key(self.gates.api)
        now = int(self.gates.clock())
        inputs = gpu_input_bucket(online)
        results = gpu_result_bucket(online)
        prefix = GPU_TRIAL_REQUEST_PREFIX + str(online['trial'])
        def url(bucket: GpuTrialBucket, method: str, key: str) -> str:
            return s3_presign.presign(method, f'{bucket.name}.s3.{bucket.region}.amazonaws.com', key,
                                     bucket.region, signing, datetime.fromtimestamp(now, UTC),
                                     max(1, int(str(request['expires'])) - now))
        result_prefix = GPU_TRIAL_ARTIFACT_PREFIX + str(request['attempt'])
        manifest = read_json(folder / 'manifest.json')
        hashes = mapping(manifest['sha256'])
        closure_hash = ledger.text(hashes, 'closure.export')
        # Older trials uploaded the closure under the trial prefix.
        closure_key = (gpu_shared_input_key('closure.export', closure_hash) if online.get('closure_by_sha256')
                       else prefix + '/closure.export')
        links = {'payload': url(inputs, 'GET', gpu_trial_input_key(online, 'payload.tar')), 'closure': url(inputs, 'GET', closure_key),
                 'finished': url(results, 'PUT', result_prefix + '/finished.json'),
                 'progress': url(results, 'PUT', result_prefix + '/progress.json'),
                 'progress_seconds': str(cloud_gate.settings().whole('gpu_size_trial.progress_seconds')),
                 'payload_sha256': str(online['payload_sha256']), 'closure_sha256': closure_hash,
                 'instance_type': str(request['instance_type']), 'started': str(request['started'])}
        if 'closure.json' in hashes:
            links['closure_json_sha256'] = ledger.text(hashes, 'closure.json')
        elif 'closure_json_sha256' in online:
            links['closure_json_sha256'] = ledger.text(online, 'closure_json_sha256')
        if 'public_paths_sha256' in online:
            links['public_paths_sha256'] = ledger.text(online, 'public_paths_sha256')
        if 'cargo_home_sha256' in online:
            source_hash = ledger.text(hashes, 'source.tar')
            cargo_hash = ledger.text(online, 'cargo_home_sha256')
            links.update(source=url(inputs, 'GET', gpu_shared_input_key('source.tar', source_hash)), source_sha256=source_hash,
                         cargo_home=url(inputs, 'GET', gpu_shared_input_key('cargo-home.tar', cargo_hash)),
                         cargo_home_sha256=cargo_hash)
        mode = nextest_request(manifest)
        if isinstance(mode, HanaGpuRequest):
            links['attempt'] = str(request['attempt'])
            links['sizes'] = url(results, 'PUT', result_prefix + '/sizes.json')
            if 'archive_key' in request:
                key = ledger.text(request, 'archive_key')
                poll_seconds = cloud_gate.settings().whole('gpu_size_trial_result_poll_s')
                links.update(archive_key=key, archive_region=results.region, archive_bucket=results.name,
                             archive_put=url(results, 'PUT', key),
                             archive_head=url(results, 'HEAD', key),
                             archive_build=url(results, 'PUT', result_prefix + '/' + ARCHIVE_BUILD_REPORT),
                             archive_plan=url(results, 'GET', key + '.upload.json'),
                             archive_plan_wait_seconds=str(max(60, 2 * poll_seconds)),
                             archive_stop_at=str(ledger.instant(request, 'stop_at') - GPU_PROGRESS_UPLOAD_TIMEOUT_SECONDS))
            elif isinstance(mode.step, ArchiveRunStep):
                archive = mode.step.archive
                archive_bucket = GpuTrialBucket(archive.archive_bucket, archive.archive_region)
                links.update(archive_get=url(archive_bucket, 'GET', archive.archive_s3_key),
                             archive_storage_cost_usd=ledger.text(request, 'archive_storage_cost_usd'),
                             archive_stop_at=str(ledger.instant(request, 'stop_at') - GPU_PROGRESS_UPLOAD_TIMEOUT_SECONDS))
        else:
            links.update(archive=url(inputs, 'GET', prefix + '/hana-tests.tar.zst'),
                         archive_sha256=str(hashes['hana-tests.tar.zst']),
                         **{f'result-{number}': url(results, 'PUT', f'{result_prefix}/result-{number}.tar.gz')
                            for number in (1, 2)})
        return links

    def offer_archive_multipart(self, box: Path, request: dict[str, object], online: dict[str, object], size: str) -> None:
        key = ledger.text(request, 'archive_key')
        bucket = gpu_result_bucket(online)
        location = ('--bucket', bucket.name, '--key', key)
        api = self.gates.regional_api(bucket.region)
        upload_id = ''
        with TemporaryDirectory(prefix='archive-urls-', dir=box) as directory:
            path = Path(directory) / 'upload.json'
            try:
                size_bytes = int(size)
                part_count = archive_part_count(size_bytes)
                if size_bytes <= ARCHIVE_SINGLE_PUT_BYTES or part_count > 10_000:
                    raise ValueError('The archive size is outside the multipart limits')
                credentials = gpu_signing_key(api)
                started = api.call('create-multipart-upload', *location, service='s3api')
                upload_id = ledger.text(started, 'UploadId')
                plan = signed_archive_parts(bucket.name, bucket.region, key, upload_id, part_count, credentials,
                                            int(self.gates.clock()), ledger.instant(request, 'expires'))
                write_json(path, plan)
                self.upload(bucket, key + '.upload.json', path, GPU_PROGRESS_UPLOAD_TIMEOUT_SECONDS)
            except (OSError, ValueError, AwsUnavailable, subprocess.SubprocessError) as error:
                if upload_id:
                    with suppress(AwsUnavailable, OSError, subprocess.SubprocessError):
                        _ = api.call('abort-multipart-upload', *location, '--upload-id', upload_id, service='s3api')
                with suppress(AwsUnavailable, OSError, subprocess.SubprocessError):
                    write_json(path, {'error': 'Prepare the archive multipart upload: ' + type(error).__name__})
                    self.upload(bucket, key + '.upload.json', path, GPU_PROGRESS_UPLOAD_TIMEOUT_SECONDS)

    def open_trial_bookings(self, trial_id: str) -> list[ledger.GateReservation]:
        return [reservation for reservation in self.gates.book.read_open_gate_evidence().gate_reservations
                if isinstance(reservation.trial, ledger.GateTrialBudget)
                and reservation.trial.trial_id == trial_id and ledger.gate_is_open(reservation)]

    def cleanup(self, folder: Path) -> bool:
        trial_id = cleanup_trial_id(folder)
        attempts: list[cloud_gate.GateCleanupAttempt] = []
        unreadable_launch = False
        for reservation in self.open_trial_bookings(trial_id):
            # Use the ledger when it identifies the box and region.
            if (isinstance(reservation.cleanup, ledger.GateCleanupPending)
                    or isinstance(reservation.state, ledger.GateRunning) and reservation.region):
                attempts.append(cloud_gate.GateCleanupAttempt(reservation, {}, False))
                continue
            box = gpu_box(folder, trial_id, reservation.instance_type, reservation.attempt)
            launch_record_checked = False
            try:
                launch = read_json(box / 'launch.json')
            except FileNotFoundError:
                launch = {}
                launch_record_checked = (box / 'request.json').is_file()
            except (OSError, ValueError, RecursionError):
                if not isinstance(reservation.state, ledger.GateLaunchPending):
                    raise
                # The attempt tag can identify a box after an uncertain launch.
                launch = {}
                unreadable_launch = True
            attempts.append(cloud_gate.GateCleanupAttempt(reservation, launch, launch_record_checked))
        confirmed = cloud_gate.cleanup_attempts(attempts, self.gates)
        if unreadable_launch and not confirmed:
            self.gates.start_reconcile()
        return confirmed

    def recover_comparison_box(self, folder: Path, box: Path, trial_id: str, booking: ledger.GateReservation) -> bool:
        outcome_path = box / 'outcome.json'
        if outcome_path.exists():
            outcome = read_json(outcome_path)
            if ledger.gate_is_open(booking) and not self.cleanup(folder):
                cloud_gate.save(folder / 'online-result.json', {'trial': trial_id, 'status': 'cleanup pending'})
                return False
            if outcome.get('status') == 'start failed':
                raise ValueError(ledger.text(outcome, 'reason'))
            return True
        result_path = box / 'result.json'
        if isinstance(booking.state, (ledger.GateLaunchPending, ledger.GateAbsent)) and result_path.is_file():
            result = read_json(result_path)
            if result.get('status') == 'refused':
                if isinstance(booking.state, ledger.GateLaunchPending):
                    self.gates.book.resolve_gate(booking.attempt, ledger.GateAbsent(int(self.gates.clock())))
                cloud_gate.save(outcome_path, result)
                return True
        if not self.cleanup(folder):
            raise ValueError('The previous GPU box termination remains unconfirmed')
        cloud_gate.save(outcome_path, {'status': 'incomplete', 'reason': 'The service restarted'})
        return True

    def recover_open_comparison_boxes(self, folder: Path, trial_id: str) -> bool:
        online = read_json(folder / 'online.json')
        if online.get('trial') != trial_id:
            raise ValueError('The saved trial ID differs from the manifest')
        sizes = {online_gpu_attempt_id(online, size): size for size in string_list(online['types'])}
        for booking in self.open_trial_bookings(trial_id):
            if booking.attempt in sizes:
                box = gpu_box(folder, trial_id, sizes[booking.attempt], booking.attempt)
                if not self.recover_comparison_box(folder, box, trial_id, booking):
                    return False
        return True

    def download_result(self, bucket: GpuTrialBucket, key: str, path: Path) -> bool:
        if not gpu_object_exists(self.gates.regional_api(bucket.region), bucket.name, key):
            return False
        try:
            return self.gates.artifacts.download(bucket.name, key, path, region=bucket.region)
        except subprocess.TimeoutExpired:
            raise GpuAwsTimeout('get-object: TimeoutExpired') from None

    def collect(self, folder: Path, box: Path, request: dict[str, object], online: dict[str, object],
                poll_seconds: int, *, instance: str) -> None:
        prefix = GPU_TRIAL_ARTIFACT_PREFIX + ledger.text(request, 'attempt')
        bucket = gpu_result_bucket(online)
        stop_at = ledger.instant(request, 'stop_at')
        while True:
            final_check = self.gates.clock() >= stop_at
            finished = self.download_result(bucket, prefix + '/finished.json', box / 'finished.json')
            if not finished:
                progress = self.read_gpu_progress(bucket, prefix + '/progress.json', box / 'progress.json')
                if isinstance(progress, GpuProgressRecord) and progress.step == 'start failed':
                    started = ledger.instant(request, 'started')
                    reason = f'The GPU box start script failed {progress.launch_offset(started)}'
                    cloud_gate.save(box / 'outcome.json', {'status': 'start failed', 'reason': reason})
                    raise ValueError(reason)
            for number in (1, 2):
                local = box / ('result-' + str(number) + '.tar.gz')
                temporary = local.with_suffix('.partial')
                if not local.exists() and self.download_result(bucket, prefix + '/' + local.name, temporary):
                    with tarfile.open(temporary) as archive:
                        # Results contain only this machine's report files.
                        allowed = 'machines/' + str(request['instance_type']) + '/'
                        if any(not member.name.startswith(allowed) or '..' in Path(member.name).parts
                               or not (member.isfile() or member.isdir()) for member in archive.getmembers()):
                            raise ValueError('The result archive contains an unexpected machine')
                        archive.extractall(folder, filter='data')
                    _ = temporary.replace(local)
            if finished or final_check:
                break
            remaining = stop_at - self.gates.clock()
            if remaining > 0:
                self.gates.pause(min(poll_seconds, remaining))
        result: dict[str, object]
        if finished:
            result = read_json(box / 'finished.json')
            if result.get('status') == 'complete' and not all(
                    (box / ('result-' + str(number) + '.tar.gz')).is_file() for number in (1, 2)):
                raise ValueError('The completed box has missing result files')
            self.record_comparison_runtime(request, result, instance)
        else:
            result = {'status': 'incomplete', 'reason': 'The box reached its early stop time'}
        cloud_gate.save(box / 'result.json', result)

    def record_comparison_runtime(self, request: dict[str, object], result: dict[str, object], instance: str) -> None:
        try:
            boot_at = ledger.instant(ledger.mapping(result.get('setup')), 'boot')
            requested_at = ledger.instant(request, 'started')
        except ledger.LedgerUnavailable:
            return
        now = self.gates.clock()
        if not requested_at <= boot_at <= now:
            return
        finished = result.get('finished')
        last_seen_at = (int(finished) if isinstance(finished, (int, float)) and not isinstance(finished, bool)
                        and boot_at <= finished <= now else boot_at)
        cloud_gate.record_gate_runtime(self.gates.book, ledger.text(request, 'attempt'), instance,
                                      ledger.GateGuestRuntime(boot_at, last_seen_at))

    def read_gpu_progress(self, bucket: GpuTrialBucket, key: str,
                          path: Path) -> NoGpuProgress | GpuProgressRecord | GpuProgressReadFailure:
        try:
            if not self.download_result(bucket, key, path):
                return NoGpuProgress()
        except (AwsUnavailable, OSError, ValueError) as error:
            return GpuProgressReadFailure(str(error))
        try:
            record = read_json(path)
            step = ledger.text(record, 'step')
            at = ledger.instant(record, 'at')
            line = record.get('line')
            if not isinstance(line, str):
                raise ValueError('The GPU progress record has an invalid line')
        except (OSError, ValueError, RecursionError) as error:
            return MalformedGpuProgress(str(error))
        ram_used = record.get('ram_used_bytes')
        done, total = record.get('tests_done'), record.get('tests_total')
        return GpuProgressRecord(step, at, line,
            ram_used if type(ram_used) is int and ram_used >= 0 else remote_use.UnknownUse(),
            progress_profile.ProgressCounter('test:1', done, total)
            if type(done) is int and type(total) is int and total > 0 and 0 <= done <= total
            else progress_profile.NoCounter())

    def publish_nextest_progress(self, progress: GpuProgressRecord, region: str) -> bool:
        sidecar = self.progress_sidecar
        if isinstance(sidecar, NoGpuProgressSidecar):
            return True
        published = True
        # The trace reader uses the new memory timestamp to read the counter.
        if isinstance(progress.counter, progress_profile.ProgressCounter):
            try:
                progress_profile.publish_counter(sidecar, progress.counter)
            except OSError:
                published = False
        if isinstance(progress.ram_used, int):
            try:
                remote_use.publish(sidecar, remote_use.RemoteUse(self.gates.size_vcpus or remote_use.UnknownVcpus(),
                    progress.ram_used, remote_use.PidNotReported(), self.gates.clock(), region=region))
            except OSError:
                published = False
        return published

    def read_nextest_result(self, api: AwsCli, instance_id: str, bucket: GpuTrialBucket, key: str, path: Path) -> bool:
        finished = self.download_result(bucket, key, path)
        try:
            reply = api.call('describe-instances', '--instance-ids', instance_id)
            instance, = (row for group in ledger.rows(reply, 'Reservations') for row in ledger.rows(group, 'Instances'))
            state = ledger.text(ledger.mapping(instance.get('State')), 'Name')
        except (AwsUnavailable, ValueError):
            return finished
        if finished or instance.get('InstanceId') != instance_id or state not in ('shutting-down', 'terminated'):
            return finished
        if self.download_result(bucket, key, path):
            return True
        reason = instance.get('StateReason')
        fields = cast(dict[str, object], reason) if isinstance(reason, dict) else {}
        reason_code, message = fields.get('Code'), fields.get('Message')
        code = reason_code if isinstance(reason_code, str) else ''
        detail = message.strip() if isinstance(message, str) else ''
        prefix = SPOT_RECLAIMED_PREFIX if code in cloud_gate.SPOT_INTERRUPTION_CODES else 'The GPU box ended: '
        raise GpuBoxEnded(prefix + (detail or code or state))

    def collect_nextest_sizes(self, box: Path, request: dict[str, object], online: dict[str, object]) -> None:
        sizes = box / 'sizes.json'
        with suppress(OSError, ValueError, RecursionError):
            if sizes.is_file():
                return
            document = read_complete_result(box / 'finished.json')
            if document is None or document.get('sizes_follow') is not True:
                return
            bucket = gpu_result_bucket(online)
            key = GPU_TRIAL_ARTIFACT_PREFIX + ledger.text(request, 'attempt') + '/sizes.json'
            now = self.gates.clock()
            deadline = min(now + GPU_SIZE_REPORT_SECONDS, ledger.instant(request, 'stop_at'))
            first_read = True
            temporary = sizes.with_suffix('.partial')
            while (remaining := deadline - self.gates.clock()) > 0 or first_read:
                timeout = remaining if remaining > 0 else GPU_SIZE_UPLOAD_SECONDS
                first_read = False
                try:
                    self.download_trial_object(bucket, key, temporary, timeout_s=min(timeout, self.gates.regional_api(bucket.region).timeout_s))
                except cloud_gate.AwsServiceFailure as error:
                    if error.code not in ('403', '404', 'NoSuchKey'):
                        return
                except AwsUnavailable:
                    return
                else:
                    _ = temporary.replace(sizes)
                    return
                if (remaining := deadline - self.gates.clock()) > 0:
                    self.gates.pause(min(remaining, 1))

    def recover_archive_build(self, box: Path, bucket: GpuTrialBucket, prefix: str, reason: str) -> bool:
        report = box / ARCHIVE_BUILD_REPORT
        if not self.download_result(bucket, prefix + '/' + ARCHIVE_BUILD_REPORT, report):
            return False
        document = read_json(report)
        result = mapping(document['nextest'])
        archive = mapping(result['archive'])
        if result.get('exit_code') != 1 or archive.get('archive_upload_error') != ARCHIVE_UPLOAD_INTERRUPTED:
            raise ValueError('The Hana archive build report has an invalid upload status')
        archive['archive_upload_error'] = reason
        cloud_gate.save(box / 'finished.json', document)
        return True

    def resume_archive_result(self, box: Path, bucket: GpuTrialBucket, attempt: str, *, recover_build: bool) -> None:
        finished = box / 'finished.json'
        try:
            _ = read_json(finished)
        except FileNotFoundError:
            pass
        except (ValueError, RecursionError):
            finished.unlink(missing_ok=True)
        else:
            return
        prefix = GPU_TRIAL_ARTIFACT_PREFIX + attempt
        if not self.download_result(bucket, prefix + '/finished.json', finished) and recover_build:
            _ = self.recover_archive_build(box, bucket, prefix,
                'The archive has no final upload result after the worker restarted')

    def collect_nextest(self, box: Path, request: dict[str, object], online: dict[str, object],
                        poll_seconds: int, *, instance: str) -> None:
        attempt = ledger.text(request, 'attempt')
        prefix = GPU_TRIAL_ARTIFACT_PREFIX + attempt
        bucket = gpu_result_bucket(online)
        region = ledger.text(online, 'region')
        api = self.gates.regional_api(region)
        started = ledger.instant(request, 'started')
        stop_at = ledger.instant(request, 'stop_at')
        boot_minutes = cloud_gate.settings().whole('gpu_size_trial.boot_report_minutes')
        boot_deadline = started + boot_minutes * 60
        boot_report_pending = True
        last_progress: GpuProgressRecord | NoGpuProgress = NoGpuProgress()
        result_key, result_path = prefix + '/finished.json', box / 'finished.json'
        multipart_offered = False
        is_archive = 'archive_key' in request
        while True:
            poll_time = self.gates.clock()
            progress = self.read_gpu_progress(bucket, prefix + '/progress.json', box / 'progress.json')
            if (isinstance(progress, GpuProgressRecord) and progress != last_progress
                    and self.publish_nextest_progress(progress, region)):
                last_progress = progress
            if isinstance(progress, GpuProgressRecord) and progress.step == 'start failed':
                if self.download_result(bucket, result_key, result_path):
                    self.collect_nextest_sizes(box, request, online)
                    return
                raise ValueError(f'The Hana GPU box start script failed {progress.launch_offset(started)}; '
                                 + 'the worker ended it early')
            try:
                if self.read_nextest_result(api, instance, bucket, result_key, result_path):
                    self.collect_nextest_sizes(box, request, online)
                    return
            except GpuBoxEnded as error:
                if is_archive and self.recover_archive_build(box, bucket, prefix, str(error)):
                    return
                raise
            if poll_time >= stop_at:
                break
            if (not multipart_offered and is_archive and isinstance(progress, GpuProgressRecord)
                    and progress.step == ARCHIVE_MULTIPART_STEP):
                self.offer_archive_multipart(box, request, online, progress.line)
                multipart_offered = True
            if isinstance(progress, (GpuProgressRecord, MalformedGpuProgress)):
                boot_report_pending = False
            if boot_report_pending and poll_time >= boot_deadline and isinstance(progress, NoGpuProgress):
                raise ValueError(f'The Hana GPU box sent no progress within {boot_minutes} min of launch; '
                                 + 'the worker ended it early')
            now = self.gates.clock()
            remaining = stop_at - now
            if boot_report_pending and poll_time < boot_deadline:
                remaining = min(remaining, boot_deadline - now)
            if remaining > 0:
                self.gates.pause(min(poll_seconds, remaining))
        if isinstance(progress, GpuProgressRecord):
            detail = f'last step: {progress.step} {progress.launch_offset(started)}'
        elif isinstance(progress, GpuProgressReadFailure):
            detail = f'the progress record could not be read ({progress.reason})'
        else:
            detail = 'the box sent no progress'
        reason = f'The Hana GPU box reached its stop time without a result; {detail}'
        if not (is_archive and self.recover_archive_build(box, bucket, prefix, reason)):
            raise ValueError(reason)

    def selected_hana_attempt_has_booking(self, folder: Path) -> bool:
        try:
            online = read_json(folder / 'online.json')
        except FileNotFoundError:
            return False
        if 'types' not in online:
            return False
        size, = string_list(online['types'])
        attempt = online_gpu_attempt_id(online, size)
        return self.gates.book.read_gate_booking(attempt) is not None

    def execute(self, folder: Path, deployment: dict[str, object], *, assigned: bool = False) -> None:
        folder = host_trial_folder(folder)
        with held_trial(folder), ExitStack() as controller:
            if (folder / HANA_STOP_REQUEST).is_file() and not (folder / 'online.json').exists():
                raise ValueError('The runner requested a stop before the trial started')
            prepared = validate_prepared(folder)
            trial_id = prepared.identity.trial_id
            require_trial_folder_name(folder, trial_id)
            mode = nextest_request(prepared.fields)
            lock_directory = self.gates.book.directory / 'gpu-size-trial'
            regional = assigned and uses_regional_gpu_claim(trial_id)
            require_cleanup_trial(folder, trial_id)
            try:
                work_pending = not has_terminal_trial_receipt(folder, mode)
                if (work_pending and isinstance(mode, HanaGpuRequest) and isinstance(mode.step, NextestStep)
                        and mode.step.gpu_test_mode == 'none' and not self.selected_hana_attempt_has_booking(folder)):
                    require_standard_nextest_filter(mode.arguments)
                if not regional and work_pending:
                    if (isinstance(mode, GpuSizeComparison) and (folder / 'online.json').is_file()
                            and self.open_trial_bookings(trial_id)):
                        with control_lock(lock_directory):
                            if not self.recover_open_comparison_boxes(folder, trial_id):
                                return
                    limits = hana_nextest_limits(mode) if isinstance(mode, HanaGpuRequest) else settings()
                    wait_deadline = self.gates.clock() + limits.lifetime_minutes * 60
                    self.wait_for_earlier_gpu_trials(trial_id, wait_deadline)
                _ = controller.enter_context(regional_gpu_controller(lock_directory, trial_id) if regional
                                             else control_lock(lock_directory))
                (folder / GPU_INPUT_WAIT_NAME).unlink(missing_ok=True)
                if assigned and not regional:
                    confirm_assigned_gpu_service(folder.name)
                if regional:
                    with claim_state.locked(gpu_claim_paths().lock):
                        if not uses_regional_gpu_claim(trial_id):
                            raise ValueError('The Hana GPU service has no regional claim')
                    if legacy_bookings := self.earlier_gpu_bookings(trial_id, legacy_only=True):
                        self.reconcile_orphaned_legacy_bookings(legacy_bookings)
                        raise ValueError(EARLIER_GPU_BOOKING_OPEN)
                    self.run_trial(folder, deployment, prepared.fields, regional_claim=True)
                else:
                    self.run_trial(folder, deployment, prepared.fields)
            except Exception as error:
                terminal = (not (folder / 'online.json').exists()
                            and (isinstance(mode, HanaGpuRequest) or str(error) != EARLIER_GPU_BOOKING_OPEN))
                cloud_gate.save(folder / 'run-error.json', {'status': 'failed', 'reason': str(error),
                                                            **({'terminal': True} if terminal else {})})
                raise
            finally:
                require_cleanup_trial(folder, trial_id)
                if not self.open_trial_bookings(trial_id):
                    cleanup_worker_inputs(folder, self.gates.clock(), prepared, assigned=assigned)

    def run_trial(self, folder: Path, deployment: dict[str, object], manifest: dict[str, object], *,
                  regional_claim: bool = False) -> None:
        mode = nextest_request(manifest)
        allowed_types: tuple[str, ...] = ()
        if isinstance(mode, HanaGpuRequest):
            key = 'instance_types' if mode.quota_class is ledger.SpotQuotaClass.STANDARD else 'gpu_instance_types'
            allowed_types = string_list(deployment.get(key, []))
            if isinstance(mode.step, ArchiveRunStep):
                archive = mode.step.archive
                if archive.archive_bucket != deployment['bucket']:
                    raise ValueError('The Hana archive must be in the current gate bucket')
                if archive.archive_region != self.gates.api.region:
                    raise HanaArchiveRegionMismatch(self.gates.api.region, archive.archive_region)
                if not any(row['region'] == archive.archive_region for row in ledger.rows(deployment, 'regions')):
                    raise ValueError('The Hana archive bucket region has no GPU gate deployment')
        path = folder / 'online.json'
        online: dict[str, object]
        comparison_quotas: dict[str, Decimal] = {}
        starting_trial = not path.exists()
        if not starting_trial:
            online = read_json(path)
            if online['trial'] != manifest['trial']:
                raise ValueError('The saved trial ID differs from the manifest')
            if online['deployment_id'] != deployment['deployment_id']:
                raise ValueError('The gate deployment changed. Prepare a new GPU trial.')
            if 'regional' in online:
                online['region'] = mapping(online.pop('regional'))['region']
                if 'selected_subnet' in online:
                    online['selected_zone'] = mapping(online.pop('selected_subnet'))['zone']
                if 'offerings' in online:
                    offerings = mapping(online['offerings'])
                    online['offerings'] = {size: [row['zone'] for row in ledger.rows(offerings, size)] for size in offerings}
                cloud_gate.save(path, online)
        else:
            if self.gates.book.read_trial_bookings(str(manifest['trial'])):
                raise ValueError('The trial already has bookings; resume its original trial folder')
            root_gib = cloud_gate.settings().whole('gpu_size_trial_root_gib')
            selection: dict[str, object] = {}
            if isinstance(mode, HanaGpuRequest):
                limits = hana_nextest_limits(mode)
            else:
                limits = settings()
                comparison_quotas = self.comparison_regions(deployment, limits)
                selection = {'comparison_regions': list(comparison_quotas),
                             'types': list(limits.spot_max_usd_per_hour)}
            online = {'trial': manifest['trial'],
                      'deployment_id': deployment['deployment_id'],
                      'limit_usd': str(min(limits.limit_usd, conf.decimal(str(mapping(manifest['limits'])['limit_usd'])))),
                      'lifetime_minutes': limits.lifetime_minutes,
                      'root_gib': root_gib,
                      **selection,
                      'prices': {key: str(value) for key, value in limits.spot_max_usd_per_hour.items()}}
            if isinstance(mode, GpuSizeComparison):
                cloud_gate.save(path, online)
        receipt = folder / 'online-result.json'
        if has_terminal_trial_receipt(folder, mode):
            return

        trial_id = ledger.text(online, 'trial')

        if isinstance(mode, GpuSizeComparison):
            self.run_boxes(folder, deployment, manifest, mode, online, allowed_types,
                           ranked_offers=(), regional_claim=regional_claim, comparison_quotas=comparison_quotas)
            return

        def rank_trial_offers(request: HanaGpuRequest, excluded_regions: Sequence[str] = ()
                              ) -> tuple[EligibleHanaGpuOffer, ...] | NoEligibleHanaGpuOffer:
            saved_prices = mapping(online['prices'])
            if starting_trial and not any(size in allowed_types for size in saved_prices):
                raise ValueError('The gate deployment record allows none of the requested Hana GPU types. Update the gate setup.')
            live_prices = hana_step_prices(cloud_gate.settings(), request)
            prices = {size: min(conf.decimal(str(saved_prices[size])), cap)
                      for size, cap in live_prices.items() if size in allowed_types and size in saved_prices}
            ranked = self.select_nextest_offer(deployment, prices, request=request, excluded_regions=excluded_regions,
                lifetime_minutes=ledger.instant(online, 'lifetime_minutes'), check_quota=not regional_claim)
            online['ranked_offers'] = [] if isinstance(ranked, NoEligibleHanaGpuOffer) else [offer.fields() for offer in ranked]
            return ranked

        round_number = ledger.instant(online, 'capacity_round') if 'capacity_round' in online else 1
        refused_rows = ledger.rows(online, 'refused_offers') if 'refused_offers' in online else ()
        refused_offers = [RefusedHanaGpuOffer.from_fields(row) for row in refused_rows]
        round_start = ledger.instant(online, 'capacity_round_start') if 'capacity_round_start' in online else 0
        refused_regions = list(string_list(online.get('quota_refused_regions', [])))
        first_wait_stop = int(self.gates.clock()) + ledger.instant(online, 'lifetime_minutes') * 60
        if not starting_trial:
            bookings = self.gates.book.read_trial_bookings(trial_id)
            if bookings:
                online['stop_at'] = bookings[0].expires - HANA_EXPIRY_MARGIN_SECONDS
            elif 'capacity_round' not in online:
                _ = online.pop('stop_at', None)
            # A saved refusal keeps the selected replacement in the same capacity round.
            if 'types' in online and not refused_offers:
                size, = string_list(online['types'])
                selected = online_gpu_attempt_id(online, size)
                if all(row.attempt != selected for row in bookings):
                    for key in ('region', 'types', 'selected_zone', 'selected_attempt', 'ranked_offers'):
                        _ = online.pop(key, None)

        while True:
            if 'capacity_retry_at' in online:
                stop_at = ledger.instant(online, 'stop_at')
                retry_at = min(stop_at, ledger.instant(online, 'capacity_retry_at'))
                while (remaining := retry_at - self.gates.clock()) > 0:
                    self.gates.pause(remaining)
                if self.gates.clock() >= stop_at:
                    # The round ended before the retry wait and already has a log line.
                    save_hana_capacity_round(folder, online, 'stop time reached', self.gates.clock(), report='update receipt')
                    error = hana_capacity_timeout(refused_offers)
                    cloud_gate.save(receipt, {'trial': trial_id, 'status': 'capacity stop', 'reason': str(error)})
                    raise error
                round_number += 1
                round_start = len(refused_offers)
                online.update(capacity_round=round_number, capacity_round_start=round_start)
                del online['capacity_retry_at']
                _ = online.pop('ranked_offers', None)
                save_online_trial(path, online)

            if 'ranked_offers' in online:
                ranked_offers = tuple(EligibleHanaGpuOffer.from_fields(row) for row in ledger.rows(online, 'ranked_offers'))
            elif 'region' not in online:
                ranked = rank_trial_offers(mode, refused_regions)
                ranked_offers = () if isinstance(ranked, NoEligibleHanaGpuOffer) else ranked
            else:
                ranked_offers = ()

            if 'region' not in online:
                round_refusals = refused_offers[round_start:]
                candidate = (self.select_and_claim_gpu_offer(trial_id, mode, ranked_offers,
                    excluded_regions=refused_regions, refused_offers=round_refusals) if regional_claim and ranked_offers else
                    next_hana_gpu_offer(ranked_offers, excluded_regions=refused_regions, refused_offers=round_refusals))
                if 'stop_at' in online and self.gates.clock() >= ledger.instant(online, 'stop_at'):
                    save_hana_capacity_round(folder, online, 'stop time reached', self.gates.clock())
                    error = hana_capacity_timeout(refused_offers)
                    cloud_gate.save(receipt, {'trial': trial_id, 'status': 'capacity stop', 'reason': str(error)})
                    raise error
                if isinstance(candidate, NoEligibleHanaGpuOffer):
                    interval = conf.read_or_repository('cloud_gate', missing_keys_from_repository=True).whole(
                        'hana_gpu_capacity_retry_s')
                    if 'stop_at' not in online:
                        online['stop_at'] = first_wait_stop
                    online.update(capacity_round=round_number, capacity_retry_at=math.ceil(self.gates.clock() + interval))
                    save_hana_capacity_round(folder, online, 'no eligible offer', self.gates.clock())
                    save_online_trial(path, online)
                    continue
                if refused_offers and candidate.region != refused_offers[-1].region:
                    online['input_bucket_pending'] = True
                online.update(region=candidate.region, types=[candidate.instance_type], selected_zone=candidate.zone)
                if refused_offers or round_number > 1:
                    attempt = gpu_attempt_id(trial_id, candidate.instance_type, candidate.region, candidate.zone)
                    online['selected_attempt'] = (attempt if round_number == 1 else
                                                  hashlib.sha256(f'{attempt}:{round_number}'.encode()).hexdigest())
                save_online_trial(path, online)

            try:
                self.run_boxes(folder, deployment, manifest, mode, online, allowed_types,
                               ranked_offers=ranked_offers, regional_claim=regional_claim,
                               comparison_quotas=comparison_quotas)
                return
            except GpuTrialStopReached as error:
                save_hana_capacity_round(folder, online, 'stop time reached', self.gates.clock())
                if 'capacity_round' in online or refused_offers:
                    failure = hana_capacity_timeout(refused_offers)
                    if not refused_offers and not online.get('uploaded'):
                        cloud_gate.save(receipt, {'trial': trial_id, 'status': 'capacity stop', 'reason': str(failure)})
                    raise failure from error
                raise
            except (HanaGpuOfferChanged, HanaOfferChanged, cloud_gate.AwsServiceFailure, HanaSpotVcpuLookupFailure) as error:
                if isinstance(error, cloud_gate.AwsServiceFailure) and (
                        not error.first_attempt or error.code not in HANA_GPU_OFFER_REFUSALS):
                    raise
                if isinstance(error, HanaSpotVcpuLookupFailure):
                    code = HANA_VCPU_LOOKUP_REFUSAL
                elif isinstance(error, HanaOfferChanged):
                    code = HANA_OFFER_CHANGED
                    _ = online.pop('ranked_offers', None)
                else:
                    code = error.code
                size, = string_list(online['types'])
                refusal = RefusedHanaGpuOffer(ledger.text(online, 'region'), ledger.text(online, 'selected_zone'),
                                             size, code)
                if refusal not in refused_offers[round_start:]:
                    refused_offers.append(refusal)
                    online['refused_offers'] = [asdict(offer) for offer in refused_offers]
                if code in HANA_REGIONAL_REFUSALS and refusal.region not in refused_regions:
                    refused_regions.append(refusal.region)
                    online['quota_refused_regions'] = refused_regions
                for key in ('region', 'types', 'selected_zone', 'selected_attempt'):
                    _ = online.pop(key, None)
                save_online_trial(path, online)

    def prepare_launch_inputs(self, folder: Path, deployment: dict[str, object], online: dict[str, object],
                              mode: HanaGpuRequest | GpuSizeComparison, region: str, *, inputs: Path) -> None:
        path = folder / 'online.json'
        home = GpuTrialBucket(ledger.text(deployment, 'bucket'), self.gates.api.region)
        if 'bucket' in online and 'bucket_region' in online:
            home = gpu_result_bucket(online)
        saved = gpu_input_bucket(online) if 'bucket' in online and 'bucket_region' in online else home
        if online.get('uploaded'):
            _ = online.setdefault('bucket', home.name)
        if isinstance(mode, GpuSizeComparison) and 'bucket' not in online and not online.get('uploaded'):
            _ = online.setdefault('upload_started', False)
        if 'bucket' not in online or online.get('input_bucket_pending') or saved != home:
            target = region if saved == home or online.get('input_bucket_pending') else saved.region
            local_inputs = ((inputs / 'cargo-home').is_dir()
                            and all((inputs / name).is_file() for name in ('closure.export', 'source.tar'))
                            and (not isinstance(mode, GpuSizeComparison) or (inputs / HANA_ARCHIVE_NAME).is_file()))
            if online.get('uploaded') and not local_inputs:
                target = saved.region
            bucket = self.prepare_input_bucket(home, ledger.text(online, 'deployment_id'), target,
                                               trial=ledger.text(online, 'trial'))
            if saved != home and bucket == home and not local_inputs:
                raise ValueError('The Ohio GPU input fallback needs the local inputs. Start a new GPU trial.')
            if bucket != saved:
                for name in ('uploaded', 'shared_inputs_valid_through', 'confirmed_inputs', 'input_refresh_pending'):
                    _ = online.pop(name, None)
            online.update(bucket=bucket.name, bucket_region=bucket.region,
                          result_bucket=home.name, result_bucket_region=home.region)
        _ = online.setdefault('bucket', home.name)
        _ = online.setdefault('bucket_region', home.region)
        save_online_trial(path, online)
        self.artifacts(folder, online)
        if online.pop('input_bucket_pending', False):
            save_online_trial(path, online)

    def record_uncertain_launch(self, request: dict[str, object], vcpus: int, region: str, zone: str) -> None:
        unit = request.get('unit')
        if isinstance(unit, str) and unit:
            with suppress(OSError):
                cloud_gate.append_launch(self.gates.book.directory, {
                    'result': 'fallback', 'mode': request['mode'], 'time': self.gates.clock(),
                    'attempt': request['attempt'], 'instance_type': request['instance_type'], 'vcpus': vcpus,
                    'region': region, 'availability_zone': zone,
                }, gate_job=StepJob('gpu-size-trial', unit=unit))

    def remote_download_size(self, online: dict[str, object], bucket: GpuTrialBucket, *, comparison: bool) -> int:
        """Add the sizes of the files that a box in another region downloads from the bucket."""
        if 'bundle_sizes' not in online:
            raise ValueError('The uploaded GPU bundle has no saved sizes. Prepare a new trial for this region.')
        sizes_bytes = mapping(online['bundle_sizes'])
        size_bytes = sum(ledger.nonnegative_integer(sizes_bytes, name) for name in bundle_input_names(online))
        if not comparison:
            return size_bytes
        if HANA_ARCHIVE_NAME in sizes_bytes:
            return size_bytes + ledger.nonnegative_integer(sizes_bytes, HANA_ARCHIVE_NAME)
        metadata = self.gates.regional_api(bucket.region).call('head-object', '--bucket', bucket.name,
            '--key', gpu_trial_input_key(online, HANA_ARCHIVE_NAME), service='s3api')
        return size_bytes + ledger.nonnegative_integer(metadata, 'ContentLength')

    def run_boxes(self, folder: Path, deployment: dict[str, object], manifest: dict[str, object],
                  mode: HanaGpuRequest | GpuSizeComparison, online: dict[str, object],
                  allowed_types: tuple[str, ...], *, ranked_offers: Sequence[EligibleHanaGpuOffer],
                  regional_claim: bool, comparison_quotas: dict[str, Decimal]) -> None:
        path = folder / 'online.json'
        empty: dict[str, object] = {}
        deployed = {ledger.text(row, 'region'): row for row in ledger.rows(deployment, 'regions')}
        saved_regions = () if 'comparison_regions' in online else (ledger.text(online, 'region'),)
        if any(name not in deployed for name in saved_regions):
            raise ValueError('The saved GPU trial region has no gate deployment')
        trial_id = ledger.text(online, 'trial')
        sizes = string_list(online['types'])
        inputs_ready = False
        comparison = isinstance(mode, GpuSizeComparison)
        daily_limit = mode.daily_limit if isinstance(mode, HanaGpuRequest) else COUNTED_IN_DAILY_LIMIT
        for index, size in enumerate(sizes):
            attempt = online_gpu_attempt_id(online, size)
            box = gpu_box(folder, trial_id, size, attempt)
            box.mkdir(parents=True, exist_ok=True)
            result_path = box / 'result.json'
            previous = self.gates.book.read_gate_booking(attempt)
            if isinstance(mode, GpuSizeComparison) and previous is not None:
                if not self.recover_comparison_box(folder, box, trial_id, previous):
                    return
                continue
            if (box / 'outcome.json').exists():
                continue
            if previous is not None:
                if isinstance(previous.state, (ledger.GateLaunchPending, ledger.GateAbsent)) and result_path.is_file():
                    result = read_json(result_path)
                    changed = result.get('offer_changed')
                    if isinstance(mode, HanaGpuRequest) and changed in ('QuotaChanged', 'PriceChanged'):
                        if isinstance(previous.state, ledger.GateLaunchPending):
                            self.gates.book.resolve_gate(attempt, ledger.GateAbsent(int(self.gates.clock())))
                        raise HanaGpuOfferChanged(changed)
                    code = result.get('quota_refusal', result.get('capacity_refusal'))
                    if (isinstance(mode, HanaGpuRequest) and isinstance(code, str)
                            and code in HANA_GPU_OFFER_REFUSALS | HANA_REGIONAL_REFUSALS | {HANA_OFFER_CHANGED}):
                        if isinstance(previous.state, ledger.GateLaunchPending):
                            self.gates.book.resolve_gate(attempt, ledger.GateAbsent(int(self.gates.clock())))
                        if code == HANA_VCPU_LOOKUP_REFUSAL:
                            raise HanaSpotVcpuLookupFailure(ledger.text(result, 'reason'))
                        if code == HANA_OFFER_CHANGED:
                            raise HanaOfferChanged(ledger.text(result, 'reason'))
                        raise cloud_gate.AwsServiceFailure('run-instances', code, first_attempt=True)
                if isinstance(previous.state, ledger.GateRunning):
                    with suppress(OSError, ValueError, RecursionError):
                        self.collect_nextest_sizes(box, read_json(box / 'request.json'), online)
                if not self.cleanup(folder):
                    raise ValueError('The previous GPU box termination remains unconfirmed')
                if (isinstance(previous.state, (ledger.GateLaunchPending, ledger.GateAbsent))
                        and not (box / 'launch.json').exists() and not (box / 'finished.json').exists()
                        and (saved := self.gates.book.read_gate_booking(attempt)) is not None
                        and isinstance(saved.state, ledger.GateAbsent)):
                    reason = 'The saved booking did not send a launch request'
                    cloud_gate.save(result_path, {'capacity_refusal': HANA_OFFER_CHANGED, 'reason': reason})
                    raise HanaOfferChanged(reason)
                if isinstance(mode, HanaGpuRequest) and isinstance(mode.step, (ArchiveStep, ArchiveRunStep)):
                    self.resume_archive_result(box, gpu_result_bucket(online), attempt,
                                               recover_build=isinstance(mode.step, ArchiveStep))
                self.finish_nextest(folder, box, size, attempt, manifest)
                return
            gate_settings = cloud_gate.settings()
            if isinstance(mode, GpuSizeComparison):
                policy = trial_spot_policy(gate_settings)
                if size not in policy.types:
                    machine = machines.spec(size, gate_settings)
                    if machine is not None and not machine.enabled:
                        cloud_gate.save(box / 'outcome.json', {'status': 'off'})
                        continue
                    raise ValueError(f'{size} is outside the current machine list')
                current_cap = policy.cap
            else:
                current_cap = hana_step_prices(gate_settings, mode).get(size)
                if current_cap is None:
                    raise HanaOfferChanged(f'{size} has no current Hana Spot price cap')
            maximum = min(conf.decimal(str(mapping(online['prices'])[size])), current_cap)
            offer: PricedSubnet | str = 'price unavailable'
            if isinstance(mode, HanaGpuRequest):
                if size not in allowed_types:
                    raise ValueError('The gate deployment record does not allow the selected Hana GPU type. Update the gate setup.')
                regional = deployed[ledger.text(online, 'region')]
                regional_subnets = ledger.rows(regional, 'subnets')
                subnet = next((row for row in regional_subnets if row['zone'] == online['selected_zone']), empty)
                if not subnet:
                    raise ValueError('The selected Hana GPU zone has no gate subnet')
            else:
                if not comparison_quotas:
                    comparison_quotas = self.comparison_regions(deployment, settings(), saved_regions=saved_regions)
                vcpus = ledger.gate_vcpus(size, gate_settings)
                if not vcpus:
                    raise ValueError('No vCPU count is available for configured GPU type: ' + size)
                regions = tuple(deployed[name] for name, quota in comparison_quotas.items() if quota >= vcpus)
                zones = (SavedComparisonZones(string_list(mapping(online['offerings'])[size]))
                         if 'offerings' in online else DiscoverComparisonZones())
                selected = self.comparison_offer(regions, size, maximum, zones)
                if isinstance(selected, ComparisonRefusal):
                    print(size + ': ' + selected.value, flush=True)
                    cloud_gate.save(box / 'outcome.json', {'status': selected.value})
                    continue
                regional, offer = selected.region, selected.offer
                subnet = offer.subnet
            region = ledger.text(regional, 'region')
            if isinstance(mode, HanaGpuRequest) and isinstance(mode.step, ArchiveRunStep):
                archive_region = mode.step.archive.archive_region
                if region != archive_region:
                    raise HanaArchiveRegionMismatch(archive_region, region)
                saved_region = str(online.get('bucket_region', archive_region))
                if saved_region != archive_region:
                    raise HanaArchiveRegionMismatch(saved_region, region)
            lifetime = int(str(online['lifetime_minutes'])) * 60
            expiry_backstop_s = stop_margin_s = 0
            if comparison:
                expiry_backstop_s = gate_settings.whole('expiry_schedule_minutes') * 60 + gate_settings.whole('expiry_timeout_s')
                stop_margin_s = max(300, expiry_backstop_s + 1)
            saved_stop = ledger.instant(online, 'stop_at') if not comparison and 'stop_at' in online else None
            if lifetime <= stop_margin_s:
                raise ValueError('The GPU trial lifetime is too short for the expiry schedule')
            root_gib = int(str(online['root_gib']))
            poll_seconds = gate_settings.whole('gpu_size_trial_result_poll_s')
            margin = 0 if comparison else HANA_EXPIRY_MARGIN_SECONDS

            def booking_at(at: int, account: conf.ConfigRead) -> ledger.GateReservation:
                end = saved_stop if saved_stop is not None else at + lifetime
                if end - stop_margin_s <= at:
                    raise GpuTrialStopReached()
                extra = gpu_box_extra_cost(gate_settings, account, region, root_gib=root_gib,
                    booked_seconds=end + margin - at, poll_window_seconds=end - at,
                    poll_seconds=poll_seconds, keys_per_check=4 if comparison else 2)
                return ledger.GateReservation(attempt, at, end + margin, maximum, extra,
                    instance_type=size, region=region, mode='gpu-size-trial', root_gib=root_gib,
                    trial=ledger.GateTrialBudget(trial_id, conf.decimal(str(online['limit_usd']))),
                    daily_limit=daily_limit)

            def budget_stop(reason: str, *, closure_copy: bool = False) -> None:
                if online.pop('input_bucket_pending', False):
                    save_online_trial(path, online)
                result: dict[str, object] = {'status': 'budget stop', 'reason': reason}
                print('GPU size trial stopped: ' + reason, flush=True)
                cloud_gate.save(folder / 'online-result.json', {'trial': trial_id, **result})
                if not closure_copy:
                    cloud_gate.save(box / 'outcome.json', result)
                if not comparison:
                    save_hana_capacity_round(folder, online, 'budget stop', self.gates.clock())

            self.gates.charges()
            preview = booking_at(int(self.gates.clock()), conf.read(self.gates.settings_path))
            reason = self.gates.book.gate_booking_refusal(self.gates.book.read_snapshot(), self.gates.settings_path, preview,
                                                          daemon=False)
            if reason:
                budget_stop(reason)
                return
            try:
                if not inputs_ready:
                    self.prepare_launch_inputs(folder, deployment, online, mode, region,
                                               inputs=trial_input_folder(folder, manifest))
                    inputs_ready = True
                    # The bills can change during an upload.
                    self.gates.charges()
                planned_now = int(self.gates.clock())
                planned_stop = saved_stop if saved_stop is not None else planned_now + lifetime - stop_margin_s
                if planned_stop <= planned_now:
                    raise GpuTrialStopReached()
                self.refresh_shared_inputs(folder, online, manifest, stop_at=planned_stop,
                                           last_stop_at=planned_stop + (len(sizes) - index - 1) * lifetime,
                                           lifetime_s=lifetime)
            except GpuClosureCopyBudgetStop as error:
                budget_stop(str(error), closure_copy=True)
                return
            input_expirations = self.trial_input_expirations(online, comparison=comparison)
            now = int(self.gates.clock())
            # Upload time can move a box past the shared input check.
            if ('shared_inputs_valid_through' in online
                    and now + lifetime - stop_margin_s > ledger.instant(online, 'shared_inputs_valid_through')
                    and saved_stop is None):
                bucket = gpu_input_bucket(online)
                for entry in saved_shared_inputs(folder, online, manifest):
                    input_expirations[entry.name] = self.required_input_expiration(bucket, entry.key)
                now = int(self.gates.clock())
            account = conf.read(self.gates.settings_path)
            reservation = booking_at(now, account)
            expires = reservation.expires - margin
            stop_at = expires - stop_margin_s
            for name, expiration in input_expirations.items():
                if expiration <= stop_at:
                    raise ValueError(f'The GPU trial input {name} expires before the box can stop. Prepare a new GPU trial.')
            tag_expires = expires - expiry_backstop_s
            transfer: ledger.GpuBundleTransfer | ledger.NoGpuBundleTransfer = ledger.NoGpuBundleTransfer()
            bucket = gpu_input_bucket(online)
            copies = mapping(online.get('regional_closure_copies', {}))
            regional_copy = mapping(copies.get(bucket.name, {}))
            size_bytes = 0
            transfer_rate = Decimal(0)
            if region != bucket.region:
                size_bytes = self.remote_download_size(online, bucket, comparison=comparison)
            elif regional_copy and not (isinstance(copied := regional_copy.get('attempt'), str)
                                        and self.gates.book.read_gate_booking(copied) is not None):
                size_bytes = ledger.nonnegative_integer(regional_copy, 'size_bytes')
                if 'usd' in regional_copy:
                    transfer = ledger.GpuBundleTransfer(size_bytes, money(ledger.text(regional_copy, 'usd')))
                regional_copy['attempt'] = attempt
                save_online_trial(path, online)
            result_region = gpu_result_bucket(online).region
            remote_archive = (isinstance(mode, HanaGpuRequest) and isinstance(mode.step, ArchiveStep)
                              and region != result_region)
            unpriced_transfer = isinstance(transfer, ledger.NoGpuBundleTransfer) and (
                size_bytes > 0 or region != bucket.region)
            if unpriced_transfer or remote_archive:
                values = conf.read_or_repository('cloud_gate', missing_keys_from_repository=True)
                transfer_rate = values.value('gpu_size_trial.transfer_usd_per_gb', money)
            if unpriced_transfer:
                transfer = ledger.GpuBundleTransfer(size_bytes, Decimal(size_bytes) * transfer_rate / 10**9)
            request: dict[str, object] = {'attempt': attempt, 'trial': online['trial'], 'mode': 'gpu-size-trial',
                'unit': gate.aws_run_unit(admission_records.request_owner("")),
                'commit': manifest['commit'], 'instance_type': size, 'started': now, 'expires': expires, 'stop_at': stop_at}
            request.update(gpu_download_fields(
                home_download_size(online, mode) if region == bucket.region else size_bytes, transfer))
            extra_cost = reservation.allowance_usd
            if isinstance(mode, HanaGpuRequest) and isinstance(mode.step, (ArchiveStep, ArchiveRunStep)):
                bills = self.gates.book.read_bills()
                archive_region = result_region if isinstance(mode.step, ArchiveStep) else mode.step.archive.archive_region
                # Use the S3 Standard rates when the bucket region has no usable bill.
                # https://aws.amazon.com/s3/pricing/
                storage_rate = archive_s3_rate(bills, now, archive_region, 'TimedStorage-ByteHrs', 'GB-Month',
                                               Decimal('0.023'))
                retention = (gate_settings.whole('artifact_days') if isinstance(mode.step, ArchiveStep)
                             else self.archive_retention_days(mode.step.archive, stop_at))
                allowance = ArchiveAllowance(extra_cost, storage_rate * retention / 30,
                    transfer_rate if remote_archive else Decimal(0),
                    money(gate_settings.text('gpu_size_trial_s3_list_usd_per_1000')) / 1000)
                if isinstance(mode.step, ArchiveStep):
                    request.update(archive_key=hana_archive_key(trial_id, attempt), archive_region=archive_region,
                                   archive_allowance=allowance.fields())
                    extra_cost = allowance.for_size(root_gib * 1024**3)
                else:
                    read_rate = archive_s3_rate(bills, now, archive_region, 'Requests-Tier2', 'Requests',
                                                Decimal('0.0004') / 1000)
                    # Count the retention HEAD and the guest GET.
                    read_cost = 2 * read_rate
                    request['archive_storage_cost_usd'] = str(
                        allowance.storage_and_writes(mode.step.archive.archive_bytes) + read_cost)
                    extra_cost += read_cost
            reservation = replace(reservation, allowance_usd=extra_cost, gpu_bundle_transfer=transfer)
            if not regional_claim and self.earlier_gpu_trial_open(trial_id):
                raise ValueError(EARLIER_GPU_BOOKING_OPEN)
            if isinstance(mode, HanaGpuRequest) and isinstance(mode.step, NextestStep) and mode.step.gpu_test_mode == 'none':
                require_standard_nextest_filter(mode.arguments)
            cloud_gate.save(box / 'request.json', request)
            decision = self.gates.book.reserve_gate(self.gates.settings_path, reservation)
            if not isinstance(decision, ledger.GateReserved):
                budget_stop(decision.reason)
                return
            if isinstance(mode, HanaGpuRequest) and 'stop_at' not in online:
                online['stop_at'] = decision.reservation.expires - HANA_EXPIRY_MARGIN_SECONDS
            launch_failed = False
            first_error: BaseException | None = None
            try:
                links = self.signed_links(folder, online, request)
                policy = read_settings(self.gates.settings_path)
                vcpus = largest_gate_vcpus((size,))
                bookings = self.open_trial_bookings(trial_id)
                if any(row.attempt != attempt for row in bookings):
                    raise ValueError(EARLIER_GPU_BOOKING_OPEN)
                if not any(isinstance(row.state, ledger.GateLaunchPending)
                           and isinstance(row.cleanup, ledger.GateCleanupNotStarted) for row in bookings):
                    raise ledger.LedgerUnavailable('The gate booking cannot launch a box')
                if isinstance(mode, HanaGpuRequest):
                    current = hana_step_prices(cloud_gate.settings(), mode).get(size)
                    if current is None:
                        raise HanaOfferChanged(f'{size} has no current Hana Spot price cap')
                    maximum = min(maximum, current)
                    eligible = self.hana_spot_types_with_quota(region, (size,), mode.quota_class)
                    if size not in eligible:
                        raise HanaGpuOfferChanged('QuotaChanged')
                    vcpus = eligible[size]
                    offer = self.price_zone(regional, size, maximum, (subnet,))
                    if isinstance(offer, str):
                        raise HanaGpuOfferChanged('PriceChanged')
                assert isinstance(offer, PricedSubnet)
                launch = GpuSpotLaunch(str(online['deployment_id']), trial_id, attempt, size, maximum, tag_expires,
                    root_gib, gpu_user_data(links, str(manifest['system']), str(manifest['toolchain']), tag_expires, stop_at))
                arguments = launch.arguments(regional, subnet, account.text('root_device_name'), policy)
                if self.gates.clock() >= stop_at:
                    raise GpuTrialStopReached()
                zone = ledger.text(subnet, 'zone')
                location: dict[str, object] = {'region': region, 'zone': zone}
                launch_path = box / 'launch.json'
                cloud_gate.save(launch_path, location)
                self.gates.box_region = region
                self.gates.size_vcpus = vcpus
                api = self.gates.regional_api(region)
                launch_arguments = json.dumps(arguments)
                remaining = stop_at - self.gates.clock()
                if remaining <= 0 or (isinstance(mode, HanaGpuRequest) and (folder / HANA_STOP_REQUEST).is_file()):
                    self.gates.book.resolve_gate(attempt, ledger.GateAbsent(int(self.gates.clock())))
                    raise GpuTrialStopReached()
                launch_timeout = min(api.timeout_s, remaining) if isinstance(mode, HanaGpuRequest) else api.timeout_s
                try:
                    reply = api.call('run-instances', '--cli-input-json', launch_arguments, timeout_s=launch_timeout)
                except AwsUnavailable as error:
                    launch_failed = True
                    if (not isinstance(error, cloud_gate.AwsServiceFailure)
                            or not error.first_attempt or error.code not in RUN_INSTANCES_REFUSALS):
                        self.record_uncertain_launch(request, vcpus, region, zone)
                        raise
                    if isinstance(mode, HanaGpuRequest) and error.code in HANA_GPU_OFFER_REFUSALS:
                        refusal_key = 'quota_refusal' if error.code in SPOT_QUOTA_REFUSALS else 'capacity_refusal'
                        cloud_gate.save(result_path, {refusal_key: error.code})
                    if isinstance(mode, GpuSizeComparison):
                        cloud_gate.save(result_path, {'status': 'refused', 'reason': str(error)})
                    self.gates.book.resolve_gate(attempt, ledger.GateAbsent(int(self.gates.clock())))
                    if isinstance(mode, HanaGpuRequest):
                        raise
                else:
                    launched = ledger.rows(reply, 'Instances')[0]
                    instance = ledger.text(launched, 'InstanceId')
                    self.gates.book.resolve_gate(attempt, ledger.GateRunning(instance), instance_type=size)
                    if observed := cloud_gate.runtime_observation(launched, int(self.gates.clock())):
                        cloud_gate.record_gate_runtime(self.gates.book, attempt, instance, observed)
                    self.gates.record_launch(request, size, zone, 'launched')
                    report = gpu_launch_report(launched, instance, region, zone, size, offer, ranked_offers)
                    # The journal already has the location for cleanup.
                    with suppress(OSError):
                        cloud_gate.save(launch_path, report)
                    self.launch_times.pending = PendingGpuLaunchTime(
                        launch_path, region, instance, report, attempt, self.gates.book, self.gates.clock,
                        report_saved='launched_at' in report)
                    if isinstance(mode, HanaGpuRequest):
                        save_hana_capacity_round(folder, online, 'launched', self.gates.clock())
                        self.collect_nextest(box, request, online, poll_seconds, instance=instance)
                    else:
                        self.collect(folder, box, request, online, poll_seconds, instance=instance)
            except (HanaGpuOfferChanged, HanaOfferChanged, HanaSpotVcpuLookupFailure) as error:
                first_error = error
                if isinstance(error, HanaGpuOfferChanged):
                    cloud_gate.save(result_path, {'offer_changed': error.code})
                elif isinstance(error, HanaOfferChanged):
                    cloud_gate.save(result_path, {'capacity_refusal': HANA_OFFER_CHANGED, 'reason': str(error)})
                else:
                    cloud_gate.save(result_path, {'quota_refusal': HANA_VCPU_LOOKUP_REFUSAL, 'reason': str(error)})
                self.gates.book.resolve_gate(attempt, ledger.GateAbsent(int(self.gates.clock())))
                raise
            except BaseException as error:
                first_error = error
                raise
            finally:
                cleanup_error = 'GPU box termination remains unconfirmed; the next box cannot launch'
                try:
                    cleanup_confirmed = self.cleanup(folder)
                    if isinstance(first_error, GpuBoxEnded):
                        self.gates.start_reconcile()
                except Exception as cleanup_failure:
                    if first_error is not None:
                        raise ValueError(f'{first_error}. {cleanup_failure}. {cleanup_error}') from first_error
                    raise
                finally:
                    self.launch_times.pending = 'idle'
                if not cleanup_confirmed and not launch_failed:
                    if first_error is not None:
                        raise ValueError(f'{first_error}. {cleanup_error}') from first_error
                    saved_result = box / 'finished.json' if isinstance(mode, HanaGpuRequest) else result_path
                    if read_complete_result(saved_result) is None:
                        raise ValueError(cleanup_error)
                    if self.report_pending_end:
                        print(PENDING_END_NOTICE, flush=True)
            if isinstance(mode, HanaGpuRequest):
                self.finish_nextest(folder, box, size, attempt, manifest)
                return
            cloud_gate.save(box / 'outcome.json', read_json(result_path))
            if not cleanup_confirmed and index + 1 < len(sizes):
                cloud_gate.save(folder / 'online-result.json', {'trial': trial_id, 'status': 'cleanup pending'})
                return
        cloud_gate.save(folder / 'online-result.json', {'trial': online['trial'], 'status': 'complete'})


    def finish_nextest(self, folder: Path, box: Path, size: str, attempt: str, manifest: dict[str, object]) -> None:
        result = box / 'finished.json'
        if not result.is_file():
            raise ValueError('The booked Hana GPU attempt has no result')
        document = read_json(result)
        finished = nextest_result(document, attempt, manifest)
        if times := hana_gpu_result_steps(document):
            with suppress(OSError):
                cloud_gate.save(box / 'steps.json', times)
        if isinstance(finished, HanaArchiveResult) and finished.exit_code == 0:
            self.settle_archive_allowance(box, finished)
        if isinstance(finished, HanaArchiveRunResult):
            request = read_json(box / 'request.json')
            if finished.storage_cost_usd != float(money(ledger.text(request, 'archive_storage_cost_usd'))):
                raise ValueError('The Hana archive result has the wrong storage cost')
        cloud_gate.save(folder / 'online-result.json', {'trial': manifest['trial'], 'status': 'complete',
                                                         'attempt': attempt, 'instance_type': size})

    def settle_archive_allowance(self, box: Path, result: HanaArchiveResult) -> None:
        request = read_json(box / 'request.json')
        if 'archive_allowance' not in request:
            return
        if result.archive_region != ledger.text(request, 'archive_region'):
            raise ValueError('The stored archive has the wrong bucket region')
        allowance = ArchiveAllowance.from_fields(request['archive_allowance'])
        self.gates.book.settle_archive_allowance(result.attempt, result.archive_bytes,
                                                allowance.for_size(result.archive_bytes))


def online_main(arguments: Sequence[str]) -> int:
    parser = argparse.ArgumentParser(description='Run the GPU trial service')
    modes = parser.add_mutually_exclusive_group(required=True)
    _ = modes.add_argument('--worker', type=Path)
    _ = modes.add_argument('--cleanup', type=Path)
    _ = parser.add_argument('--directory', type=Path, required=True)
    _ = parser.add_argument('--settings', type=Path, required=True)
    _ = parser.add_argument('--assigned', action='store_true')
    _ = parser.add_argument('--progress-sidecar', default='')
    args = parser.parse_args(arguments)
    directory, settings_path = cast(Path, args.directory), cast(Path, args.settings)
    cleanup = cast(Path | None, args.cleanup)
    folder = cleanup if cleanup is not None else cast(Path, args.worker)
    try:
        if isinstance(key_refusal.read(directory), key_refusal.KeyRefused):
            raise ValueError(key_refusal.REFUSED_REASON)
        folder = host_trial_folder(folder)
    except ValueError as error:
        print('GPU size trial refused: ' + str(error), file=sys.stderr)
        return 1
    configuration = conf.read(settings_path)
    launch_times = GpuLaunchTimeRecorder()
    api = AwsCli(configuration.text('credentials_profile'), configuration.text('region'),
                 cloud_gate.settings().number('api_timeout_s'), gpu_aws_executor(execute_command, launch_times))
    assigned = cast(bool, args.assigned)
    sidecar = cast(str, args.progress_sidecar)
    # The assigned caller reports the pending end with the result.
    worker = GpuTrialWorker(cloud_gate.GateWorker(api, ledger.CostLedger(directory), settings_path,
        folder / 'reservation.cgroup'), launch_times, report_pending_end=not assigned,
        progress_sidecar=Path(sidecar) if assigned and sidecar else NO_GPU_PROGRESS_SIDECAR)
    try:
        if cleanup is not None:
            controller = directory / 'gpu-size-trial'
            execution = gpu_execution_lock(controller, folder.name)
            regional = assigned and ((execution != controller and (execution / 'controller.lock').is_file())
                or uses_regional_gpu_claim(folder.name))
            with (ledger_writer(directory),
                  regional_gpu_controller(controller, folder.name) if regional else control_lock(controller),
                  held_trial(folder)):
                wait_file = folder / GPU_INPUT_WAIT_NAME
                try:
                    wait_file.unlink(missing_ok=True)
                except OSError as error:
                    print(f'Warning: Cannot remove the input wait record {wait_file}: {error}', file=sys.stderr)
                trial_id = cleanup_trial_id(folder)
                try:
                    confirmed = worker.cleanup(folder)
                finally:
                    if not (folder / 'online-result.json').exists() and not (folder / 'run-error.json').exists():
                        cloud_gate.save(folder / 'run-error.json', {'status': 'failed',
                            **({'terminal': True} if not (folder / 'online.json').exists() else {}),
                            'reason': 'The online worker ended before it saved a final result'})
                if not confirmed:
                    return 1
                require_cleanup_trial(folder, trial_id)
                prepared = validate_prepared(folder, allow_removed_before_upload=True)
                if prepared.identity.trial_id != trial_id:
                    reason = 'The manifest trial ID changed during cloud cleanup'
                    report_kept_run_inputs(prepared.identity.inputs, reason)
                    raise ValueError(reason)
                mode = nextest_request(prepared.fields)
                if isinstance(mode, HanaGpuRequest) and prepared.identity.inputs != folder:
                    if assigned or (folder / HANA_STOP_REQUEST).is_file() or has_terminal_trial_receipt(folder, mode):
                        remove_run_inputs(folder, worker.gates.clock(), prepared.identity, removal='Hana service cleanup')
                    else:
                        validate_run_input_removal(folder, prepared.identity)
                else:
                    cleanup_worker_inputs(folder, worker.gates.clock(), prepared)
                if isinstance(mode, HanaGpuRequest):
                    cloud_gate.save(cleanup_receipt(folder), {'trial': folder.name})
                return 0
        with ledger_writer(directory):
            deployment = gate_deployment(directory / 'gate-deployment.json', api.region)
            worker.execute(folder, deployment, assigned=assigned)
        return 0
    except (OSError, ValueError, KeyError, AwsUnavailable, subprocess.SubprocessError) as error:
        print('GPU size trial refused: ' + str(error), file=sys.stderr)
        return 1


@dataclass(frozen=True)
class AssignedHanaGpuLaunch:
    trial: str
    before_service: Callable[[], None]
    sidecar: Path | NoGpuProgressSidecar = NO_GPU_PROGRESS_SIDECAR


@dataclass(frozen=True)
class StandaloneHanaGpuLaunch:
    pass


STANDALONE_HANA_GPU_LAUNCH = StandaloneHanaGpuLaunch()


def require_hana_gpu_setup(request: HanaGpuRequest) -> None:
    """Refuse a hand run when AWS cannot take it, with the gpu_setup check of the queued path."""
    transport = read_execution_transport(target_config.configured_ssh_target('hana-gpu'))
    if not isinstance(transport, HanaGpuNextestTransport):
        raise ValueError('The hana-gpu target does not use the Hana GPU transport')
    if request.quota_class is ledger.SpotQuotaClass.STANDARD:
        setup = _hana_spot_placement().gpu_setup(transport, standard_spot=True)
    else:
        setup = gpu_setup(transport)
    if isinstance(setup, HanaStepRefused):
        raise ValueError(setup.reason)


def remove_unstarted_inputs(folder: Path, *, require_manifest: bool = False) -> None:
    folder = host_trial_folder(folder)
    if not re.fullmatch('[0-9a-f]{32}', folder.name):
        raise ValueError('Expected a GPU trial ID with 32 hexadecimal digits')
    try:
        _ = (folder / 'online.json').lstat()
    except FileNotFoundError:
        pass
    else:
        return
    try:
        _ = (folder / 'manifest.json').lstat()
    except FileNotFoundError:
        if require_manifest:
            return
        inputs = build_folders.build_folder_path(trial_target('trial-' + folder.name))
        if os.path.lexists(inputs) and not build_folders.remove_build_folder(inputs, repair_access=True):
            raise OSError(f'Could not remove GPU trial inputs at {inputs}')
        return
    manifest, identity = read_trial_manifest(folder)
    if manifest.get('schema') != 3 or manifest.get('state') != 'preparing':
        identity = validate_prepared(folder, allow_removed_before_upload=True).identity
    require_trial_folder_name(folder, identity.trial_id)
    remove_run_inputs(folder, datetime.now(UTC).timestamp(), identity)


def fail_unstarted_run(folder: Path, reason: str) -> Never:
    try:
        remove_unstarted_inputs(folder, require_manifest=True)
    except Exception as failure:
        raise ValueError(reason) from failure
    raise ValueError(reason)


def remove_after_stop(folder: Path) -> None:
    try:
        with trial_lock(folder, exclusive=True):
            remove_unstarted_inputs(folder)
    except (OSError, ValueError, KeyError, GateRefused) as failure:
        print(f'GPU trial cleanup failed: {failure}', file=sys.stderr)


def stop_command_timeout() -> float:
    # Leave time for both the unit stop and a removal request if the unit is absent.
    return conf.read_or_repository('shutdown').whole('stop_grace_seconds') / 3


def start_input_removal(folder: Path, fallback: ExitStack) -> None:
    if (folder / 'online.json').exists():
        arguments = ['--cleanup', str(folder), '--directory', str(target_config.ssh_target_state_directory('aws')),
                     '--settings', str(conf.path('aws_target'))]
        command = cloud_gate.controller_service_command('scripts.aws_target.gpu_size_trial', arguments,
            gpu_service_name(folder.name) + '-cleanup', stop_timeout=cloud_gate.controller_stop_timeout(cloud_gate.settings()),
            start_only=True)
        _ = subprocess.run(command, check=True, stdin=subprocess.DEVNULL,
                           env=process_stop.user_systemd_environment(), timeout=stop_command_timeout())
        return
    checkout = Path.home() / '.claude'
    arguments = ['--remove-unstarted-inputs', str(folder)]
    command = ['systemd-run', '--user', '--collect', '--no-block', '--quiet',
               '--working-directory=' + str(checkout), '--property=UMask=0077']
    if 'CONF_DIR' in os.environ:
        command.append('--setenv=CONF_DIR=' + os.environ['CONF_DIR'])
    command.extend(['--', *cloud_gate.controller_argv('scripts.aws_target.gpu_size_trial', arguments)])
    try:
        _ = subprocess.run(command, check=True, stdin=subprocess.DEVNULL,
                           env=process_stop.user_systemd_environment(), timeout=stop_command_timeout())
    except (OSError, subprocess.SubprocessError) as error:
        with suppress(OSError, ValueError):
            print(f'Could not start GPU input removal ({error}). Removing inputs here.', file=sys.stderr)
        _ = fallback.callback(remove_after_stop, folder)


def record_stop_request(folder: Path) -> None:
    try:
        (folder / HANA_STOP_REQUEST).touch(exist_ok=False)
    except FileExistsError:
        pass
    except OSError as error:
        with suppress(OSError, ValueError):
            print(f'Cannot record the stop request: {error}', file=sys.stderr)


@contextmanager
def stop_preparation_worker(folder: Path, place: QueuePlace, fallback: ExitStack | Literal['no runner']) -> Generator[None]:
    try:
        yield
    except SystemExit:
        # QueuePlace waits for the program on exit. Submit removal before that wait.
        if isinstance(fallback, ExitStack):
            try:
                record_stop_request(folder)
                start_input_removal(folder, fallback)
                config = place.configuration
                grace = min(config.program_stop_seconds, stop_command_timeout())
                place.configuration = replace(config, program_stop_seconds=grace)
            except (OSError, ValueError, KeyError, GateRefused) as failure:
                print(f'GPU trial cleanup failed: {failure}', file=sys.stderr)
        raise


@contextmanager
def stop_hana_run(folder: Path, fallback: ExitStack) -> Generator[Callable[[Sequence[str]], int]]:
    """Record a stop before ending the client or the service."""
    request = folder / HANA_STOP_REQUEST
    submitted = False

    def direct_service(command: Sequence[str]) -> int:
        nonlocal submitted
        with cancellation.deferred_stops():
            client = clients.enter_context(subprocess.Popen(command, stdout=sys.stderr,
                                                             env=process_stop.user_systemd_environment()))
            _ = clients.callback(client.kill)
            submitted = True
            return cancellation.interruptible(client.wait)

    with cancellation.exit_on_signal(), ExitStack() as clients:
        try:
            yield direct_service
        except SystemExit:
            try:
                if submitted:
                    record_stop_request(folder)
                    unit = gpu_service_name(folder.name)
                    on_absent = partial(start_input_removal, folder, fallback)
                    if gpu_trial_records.stop_box_unit(unit, timeout=stop_command_timeout(), on_absent=on_absent):
                        print(f'Cannot stop {unit}', file=sys.stderr)
                elif not request.exists():
                    record_stop_request(folder)
                    start_input_removal(folder, fallback)
            except (OSError, ValueError, KeyError, GateRefused, subprocess.SubprocessError) as failure:
                with suppress(OSError, ValueError):
                    print(f'GPU trial cleanup failed: {failure}', file=sys.stderr)
            raise


def run_nextest(repo: Path, commit: str, request: HanaGpuRequest, *,
                launch: AssignedHanaGpuLaunch | StandaloneHanaGpuLaunch = STANDALONE_HANA_GPU_LAUNCH
                ) -> HanaGpuNextestResult:
    if isinstance(launch, StandaloneHanaGpuLaunch):
        # The queued path checks AWS before its claim; the hand command checks it here, before the preparation.
        require_hana_gpu_setup(request)
    folder = aws_config.gpu_trial_root() / (launch.trial if isinstance(launch, AssignedHanaGpuLaunch) else uuid4().hex)
    with ExitStack() as fallback, new_trial(folder, prune_previous=False, region=request.region):
        def service(command: Sequence[str]) -> int:
            if isinstance(launch, StandaloneHanaGpuLaunch):
                return direct_service(command)
            launch.before_service()
            preparation.close()
            if isinstance(launch.sidecar, Path):
                command = [*command, '--progress-sidecar', str(launch.sidecar)]
            return subprocess.run(command, stdout=sys.stderr, env=process_stop.user_systemd_environment()).returncode

        with ExitStack() as preparation:
            direct_service = preparation.enter_context(stop_hana_run(folder, fallback))
            with redirect_stdout(sys.stderr):
                prepare_locked(repo, commit, folder, request, fallback)
            directory = target_config.ssh_target_state_directory('aws')
            settings = conf.path('aws_target')
            error = folder / 'run-error.json'
            cleanup_pending = False
            if isinstance(launch, AssignedHanaGpuLaunch):
                status = start_service(folder, directory, settings, service, assigned=True)
            else:
                status = start_service(folder, directory, settings, service)
        if isinstance(launch, AssignedHanaGpuLaunch):
            if not gpu_trial_records.assigned_gpu_cleanup_confirmed(launch.trial):
                cleanup_pending = assigned_gpu_cleanup_pending(launch.trial)
                if not cleanup_pending:
                    reason = (ledger.text(read_json(error), 'reason') if error.is_file()
                              else f'The Hana GPU service did not start (status {status})')
                    fail_unstarted_run(folder, reason)
        receipt = folder / 'online-result.json'
        outcome = read_json(receipt) if receipt.is_file() else None
        if outcome is not None and outcome.get('status') == 'complete':
            size = ledger.text(outcome, 'instance_type')
            if size not in request.instance_types:
                raise ValueError('The Hana GPU result has the wrong instance type')
            attempt = ledger.text(outcome, 'attempt')
            manifest = read_json(folder / 'manifest.json')
            box = gpu_box(folder, ledger.text(manifest, 'trial'), size, attempt)
            finished = box / 'finished.json'
            document = read_complete_result(finished) if cleanup_pending else read_json(finished)
            if document is not None:
                result = nextest_result(document, attempt, manifest)
                print_hana_gpu_run_report(box / 'steps.json', document)
                if cleanup_pending:
                    print(PENDING_END_NOTICE, file=sys.stderr, flush=True)
                return result
        if outcome is not None and not cleanup_pending:
            raise ValueError(str(outcome.get('reason', 'The Hana GPU worker did not complete')))
        if error.is_file():
            raise ValueError(ledger.text(read_json(error), 'reason'))
        if cleanup_pending:
            raise ValueError('The Hana GPU service has no cleanup confirmation')
        fail_unstarted_run(folder, f'The Hana GPU worker exited with status {status} and has no result')


def main(arguments: Sequence[str]) -> int:
    if arguments and arguments[0] not in ('nextest', 'archive', 'archive-run') and ('--worker' in arguments or '--cleanup' in arguments):
        return online_main(arguments)
    parser = argparse.ArgumentParser(description=__doc__)
    _ = parser.add_argument('--remove-unstarted-inputs', type=Path, help=argparse.SUPPRESS)
    _ = parser.add_argument('--prepare-worker', type=Path, help=argparse.SUPPRESS)
    commands = parser.add_subparsers(dest='command')
    prepare_parser = commands.add_parser('prepare')
    _ = prepare_parser.add_argument('--commit', default='refs/remotes/origin/main')
    _ = prepare_parser.add_argument('--repo', type=Path, default=Path.home() / 'rust/hana')
    _ = prepare_parser.add_argument('--trial-folder', type=Path,
                                   default=Path.home() / '.local/state/gpu-size-trial' / uuid4().hex)
    compare_parser = commands.add_parser('compare')
    _ = compare_parser.add_argument('--trial-folder', type=Path, required=True)
    nextest = commands.add_parser('nextest', help='Run one Hana nextest command on a temporary GPU Spot box')
    _ = nextest.add_argument('--repo', type=Path, required=True)
    _ = nextest.add_argument('--commit', required=True)
    _ = nextest.add_argument('--instance-types', required=True, help='A comma-separated list of permitted GPU types')
    _ = nextest.add_argument('nextest_arguments', nargs=argparse.REMAINDER)
    archive = commands.add_parser('archive', help='Build the Hana workspace test archive on Standard Spot')
    _ = archive.add_argument('--repo', type=Path, required=True)
    _ = archive.add_argument('--commit', required=True)
    _ = archive.add_argument('--instance-types', required=True, help='A comma-separated list of permitted Standard Spot types')
    archive_run = commands.add_parser('archive-run', help='Run Hana GPU tests from a stored Hana archive')
    _ = archive_run.add_argument('--repo', type=Path, required=True)
    _ = archive_run.add_argument('--archive-result', type=Path, required=True, help='The successful archive command output')
    _ = archive_run.add_argument('--instance-types', required=True, help='A comma-separated list of permitted GPU types')
    args = parser.parse_args(arguments)
    command = cast(str | None, args.command)
    try:
        worker = cast(Path | None, args.prepare_worker)
        removal = cast(Path | None, args.remove_unstarted_inputs)
        if removal is not None:
            with held_trial(removal, wait_for_runner=True):
                remove_unstarted_inputs(removal)
        elif worker is not None:
            prepare_worker(host_trial_folder(worker))
        elif command == 'prepare':
            prepare(cast(Path, args.repo).expanduser().resolve(), cast(str, args.commit),
                    host_trial_folder(cast(Path, args.trial_folder)))
        elif command == 'compare':
            print(compare(host_trial_folder(cast(Path, args.trial_folder))), end='')
        elif command in ('nextest', 'archive', 'archive-run'):
            types = tuple(cast(str, args.instance_types).split(','))
            repo = cast(Path, args.repo).expanduser().resolve()
            if command == 'archive':
                request = HanaGpuRequest((), types, step=ArchiveStep())
                _ = hana_nextest_limits(request)
                commit = cast(str, args.commit)
            elif command == 'archive-run':
                receipt = read_json(cast(Path, args.archive_result).expanduser())
                if type(receipt.get('exit_code')) is not int or receipt['exit_code'] != 0 or receipt.get('archive_upload_error') != '':
                    raise ValueError('The Hana archive receipt does not show a successful upload')
                stored = StoredHanaArchive.from_fields(receipt)
                request = HanaGpuRequest(HANA_ARCHIVE_RUN_ARGUMENTS, types, Pinned(stored.archive_region),
                                         step=ArchiveRunStep(stored))
                commit = stored.commit
            else:
                arguments = cast(list[str], args.nextest_arguments)
                if arguments[:1] != ['--']:
                    raise ValueError('Put -- before the nextest arguments')
                request = HanaGpuRequest(tuple(arguments[1:]), types)
                commit = cast(str, args.commit)
            result = run_nextest(repo, commit, request)
            print(json.dumps(asdict(result)))
            return result.exit_code
        else:
            parser.error('Choose prepare, compare, nextest, archive, or archive-run')
    except (OSError, ValueError, KeyError, subprocess.SubprocessError, GateRefused) as error:
        if command == 'nextest':
            print('Hana GPU infrastructure failure: ' + str(error), file=sys.stderr)
            return NEXTEST_INFRASTRUCTURE_EXIT
        print('GPU size trial refused: ' + str(error), file=sys.stderr)
        return 1
    return 0


if __name__ == '__main__':
    raise SystemExit(main(sys.argv[1:]))
