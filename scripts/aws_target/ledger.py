"""Persist cost evidence and spending decisions without making AWS calls."""
from __future__ import annotations

from _thread import RLock
from bisect import bisect_left, bisect_right
from collections import Counter, defaultdict
from collections.abc import Callable, Generator, Iterable, Iterator, Mapping, Sequence
from concurrent.futures import CancelledError
from contextlib import ExitStack, closing, contextmanager, nullcontext, suppress
from contextvars import ContextVar
from copy import deepcopy
from dataclasses import asdict, dataclass, field, replace
from datetime import UTC, date, datetime, time as day_time, timedelta
from decimal import Decimal, getcontext
from enum import Enum
import fcntl
from functools import lru_cache, partial
from hashlib import blake2b, sha256
import json
from itertools import batched, chain
from math import ceil, inf, isfinite, isnan
import os
from pathlib import Path
from shutil import copy2, copytree, rmtree
import sqlite3
import stat
import subprocess
import sys
from tempfile import TemporaryDirectory, mkdtemp
from threading import Event, Lock, Thread, local
import time
from types import MappingProxyType
from uuid import uuid4
from weakref import finalize
from typing import TYPE_CHECKING, BinaryIO, Literal, Protocol, cast, overload, override
from zoneinfo import ZoneInfo

from scripts.aws_target.aws_cli import GateAwsCliCall as GateAwsCliCall
from scripts.aws_target.daily_limit import (COUNTED_IN_DAILY_LIMIT, OUTSIDE_DAILY_LIMIT, CountedInDailyLimit, DailyLimitScope,
                                             OutsideDailyLimit, daily_limit_scope)
from scripts.lib import atomic_file, conf, process_start
from scripts.lib.atomic_file import AtomicDurabilityUnconfirmed, sync_folder, write_text_atomic
from scripts.lib.file_lock import LockAvailability, LockResult, exclusive, lock_holder, probe_existing_exclusive
from scripts.aws_target import machines as aws_machines, paid_calls, remote
from scripts.aws_target.config import (
    AwsOn, LimitSettingEvidence, MeasurementUnavailable, SpotPolicy, SpendingConfigurationUnavailable, SpendingSettings,
    account_settings_path, aws_switch, gate_spot_policy, money, read_settings,
)
from scripts.build_targets.target_config import build_targets_state_root
from scripts.aws_target.controller_lock import (LEDGER_MIGRATION_PENDING, ledger_migration_fence, ledger_writer,
                                                release_ledger_migration_fence)

if TYPE_CHECKING:
    from scripts.production import duty_alert

InstanceState = Literal["pending", "running", "stopping", "stopped", "shutting-down", "terminated", "unknown"]
SpendingPurpose = Literal["deployment", "start", "admission"]
ChargeKind = Literal["instance", "fixed", "explorer", "reconciliation", "transfer"]

LEDGER_VERSION = 2
LEDGER_WRITER_PROTOCOL = 3
_GATE_START_VERSION = 3
_GATE_START_TARGET_BYTES = 32 * 1024
GATE_BOOKING_HISTORY_NAME = 'cost-ledger-history.sqlite'
CPU_JOURNAL = "cpu-gate-trial-launches.jsonl"
LAUNCH_JOURNAL_LOCK = "cloud-gate-launches.lock"
SPOT_INTERRUPTION_CODES = frozenset(('Server.SpotInstanceTermination', 'Server.SpotInstanceShutdown'))
GATE_ZONE_REFUSALS = frozenset({'InsufficientInstanceCapacity', 'InsufficientSpotCapacity', 'SpotMaxPriceTooLow'})

type GateCapacityPair = tuple[str, str, str]

@dataclass(frozen=True)
class RunEndUnconfirmed:
    """No record confirms that the run exposure ended."""


@dataclass(frozen=True)
class RunEndConfirmed:
    at: int


@dataclass(frozen=True)
class RunExposure:
    at: int
    end: RunEndUnconfirmed | RunEndConfirmed

    def priced_end(self, now: int, *, open_until: int) -> int:
        return min(now, self.end.at) if isinstance(self.end, RunEndConfirmed) else open_until


@dataclass(frozen=True)
class InstanceObservation:
    at: int
    state: InstanceState
    source: str


@dataclass(frozen=True)
class ComputeUnconfirmed:
    """The resource request has no confirmed result."""


@dataclass(frozen=True)
class ComputeInstanceConfirmed:
    at: int
    instance_id: str


@dataclass(frozen=True)
class ComputeResourcesAbsent:
    at: int


@dataclass(frozen=True)
class ComputeRequest:
    at: int
    stack: str
    region: str
    spot_max_usd_per_hour: Decimal
    request_id: str = field(default_factory=lambda: uuid4().hex)
    resolution: ComputeUnconfirmed | ComputeInstanceConfirmed | ComputeResourcesAbsent = ComputeUnconfirmed()

    def run_exposure(self) -> RunExposure:
        end = RunEndUnconfirmed() if isinstance(self.resolution, ComputeUnconfirmed) else RunEndConfirmed(self.resolution.at)
        return RunExposure(self.at, end)


@dataclass(frozen=True)
class GateLaunchPending:
    """The launch has no confirmed instance identity."""


@dataclass(frozen=True)
class GateRunning:
    instance_id: str


@dataclass(frozen=True, slots=True)
class GateAbsent:
    at: int


@dataclass(frozen=True, slots=True)
class GateTerminated:
    """A confirmed termination. The saved at field ends the charge."""

    at: int
    instance_id: str
    additional_instances: tuple[str, ...] = ()

    def confirms(self, instances: tuple[str, ...]) -> bool:
        return {self.instance_id, *self.additional_instances} == set(instances)


@dataclass(frozen=True)
class BoxRate:
    usd_per_hour: Decimal
    source: str


def cap_rate(usd_per_hour: Decimal) -> BoxRate:
    """Price a box at its Spot bid ceiling."""
    return BoxRate(usd_per_hour, 'spot_max_usd_per_hour')


SAVED_SPOT_PRICE = 'saved Spot price'


@dataclass(frozen=True, slots=True)
class GateAllowance:
    usd: Decimal
    source: str


@dataclass(frozen=True)
class GateAllowanceUnpriced:
    """Bill pricing has not established the completed gate's allowance."""


@dataclass(frozen=True)
class GateOwnerUnknown:
    """No worker identity establishes whether the attempt is active."""


@dataclass(frozen=True, slots=True)
class GateWorkerOwner:
    pid: int
    start: str
    folder: str


@dataclass(frozen=True)
class NoGateCleanupOwnerCheck:
    """The update is independent of a cleanup selection."""


NO_GATE_CLEANUP_OWNER_CHECK = NoGateCleanupOwnerCheck()


@dataclass(frozen=True)
class GateCleanupNotStarted:
    """Cleanup has not reserved the booking for termination."""


GATE_CLEANUP_NOT_STARTED = GateCleanupNotStarted()


@dataclass(frozen=True)
class GateCleanupTargets:
    region: str
    instances: tuple[str, ...]


@dataclass(frozen=True)
class GateResultNotReceived:
    """Use the billing stop time or, without it, the confirmation time."""


GATE_RESULT_NOT_RECEIVED = GateResultNotReceived()


@dataclass(frozen=True)
class GateCleanupPending:
    targets: GateCleanupTargets
    result_seen_at: int | GateResultNotReceived = GATE_RESULT_NOT_RECEIVED


@dataclass(frozen=True)
class NoGateTrial:
    pass


@dataclass(frozen=True)
class GateTrialBudget:
    trial_id: str
    limit_usd: Decimal


@dataclass(frozen=True)
class NoGpuBundleTransfer:
    """The booking has no recorded cross-region bundle transfer."""


@dataclass(frozen=True)
class GpuBundleTransfer:
    """The bytes and estimated cost of one GPU bundle download."""
    size_bytes: int
    usd: Decimal


@dataclass(frozen=True)
class GpuClosureCopyPending:
    bytes_at_risk: int = 0


@dataclass(frozen=True)
class GpuClosureCopyCompleted:
    at: int


@dataclass(frozen=True)
class GpuClosureCopyPartTransfer:
    """The part bytes and their UTC time, estimated until the reply arrives."""
    at: int
    size_bytes: int


@dataclass(frozen=True)
class GpuClosureCopyIdentity:
    copy_id: str
    trial_id: str
    bucket: str
    key: str


@dataclass(frozen=True)
class GpuClosureCopyRoute:
    origin: str
    destination: str


@dataclass(frozen=True)
class GpuClosureCopyRouteUnknown:
    pass


@dataclass(frozen=True)
class GpuClosureCopy:
    copy_id: str
    trial: GateTrialBudget
    bucket: str
    key: str
    transfer: GpuBundleTransfer
    reserved_at: int
    daily_limit: DailyLimitScope
    state: GpuClosureCopyPending | GpuClosureCopyCompleted = GpuClosureCopyPending()
    route: GpuClosureCopyRoute | GpuClosureCopyRouteUnknown = GpuClosureCopyRouteUnknown()
    part_transfers: tuple[GpuClosureCopyPartTransfer, ...] = ()

    @property
    def identity(self) -> GpuClosureCopyIdentity:
        return GpuClosureCopyIdentity(self.copy_id, self.trial.trial_id, self.bucket, self.key)

    def charge(self, now: int, *, reserve: bool) -> Iterator[ChargedInterval]:
        if isinstance(self.state, GpuClosureCopyPending):
            if reserve and self.reserved_at <= now:
                yield ChargedInterval(now, now, self.transfer.usd, self.source, 'transfer')
            return
        if not self.part_transfers:
            if self.state.at < now or reserve and self.state.at == now:
                yield ChargedInterval(self.state.at, self.state.at, self.transfer.usd, self.source, 'transfer')
            return
        accounted_bytes = 0
        accounted_usd = Decimal(0)
        for part in self.part_transfers:
            accounted_bytes += part.size_bytes
            total = (self.transfer.usd if accounted_bytes == self.transfer.size_bytes else
                     self.transfer.usd * accounted_bytes / self.transfer.size_bytes)
            if part.at < now or reserve and part.at == now:
                yield ChargedInterval(part.at, part.at, total - accounted_usd, self.source, 'transfer')
            accounted_usd = total

    @property
    def source(self) -> str:
        return 'GPU closure copy:' + self.copy_id


@dataclass(frozen=True)
class GateRuntimeObservation:
    at: int
    state: InstanceState
    reason_code: str = ''
    stop_started_at: int | None = None


@dataclass(frozen=True)
class GateGuestRuntime:
    boot_at: int
    last_seen_at: int


@dataclass(frozen=True, slots=True)
class GateReservation:
    attempt: str
    at: int
    expires: int
    usd_per_hour: Decimal
    allowance_usd: Decimal
    state: GateLaunchPending | GateRunning | GateAbsent | GateTerminated = GateLaunchPending()
    instance_type: str = ''
    rate: BoxRate = BoxRate(Decimal(0), 'not priced')
    region: str = ''
    day_rates: tuple[tuple[str, BoxRate], ...] = ()
    booked_allowance: GateAllowance | GateAllowanceUnpriced = GateAllowanceUnpriced()
    owner: GateWorkerOwner | GateOwnerUnknown = GateOwnerUnknown()
    mode: str = ''
    trial: GateTrialBudget | NoGateTrial = NoGateTrial()
    root_gib: int = 0
    placement_claim: str = ''
    cleanup: GateCleanupNotStarted | GateCleanupPending = GATE_CLEANUP_NOT_STARTED
    daily_limit: DailyLimitScope = COUNTED_IN_DAILY_LIMIT
    gpu_bundle_transfer: GpuBundleTransfer | NoGpuBundleTransfer = NoGpuBundleTransfer()
    running_started_at: int | None = None
    termination_observed_at: int | None = None
    termination_reason_code: str = ''
    instance_last_seen_at: int | None = None
    guest_boot_at: int | None = None
    spot_interruption_observed_at: int | None = None
    client_token: str = ''
    billing_stopped_at: int | None = None

    def with_runtime_observation(self, observation: GateRuntimeObservation | GateGuestRuntime) -> GateReservation:
        if isinstance(observation, GateGuestRuntime):
            boot_at = observation.boot_at if self.guest_boot_at is None else min(self.guest_boot_at, observation.boot_at)
            last_seen_at = max(self.instance_last_seen_at or 0, observation.last_seen_at)
            return replace(self, guest_boot_at=boot_at, instance_last_seen_at=last_seen_at)
        start = self.running_started_at
        end = self.termination_observed_at
        at = observation.at
        if observation.state == 'running':
            start = at if start is None else min(start, at)
        if observation.state == 'terminated':
            end = at if end is None else min(end, at)
        reason = self.termination_reason_code
        if observation.reason_code and (observation.state == 'terminated'
                or self.termination_observed_at is None and observation.state in ('stopping', 'stopped', 'shutting-down')):
            reason = observation.reason_code
        interruption = self.spot_interruption_observed_at
        stopped = self.billing_stopped_at
        if observation.state in ('stopping', 'stopped', 'shutting-down', 'terminated'):
            transition = observation.stop_started_at
            stop = transition if transition is not None and self.at <= transition <= at else at
            stopped = stop if stopped is None else min(stopped, stop)
            if observation.reason_code in SPOT_INTERRUPTION_CODES:
                interruption = at if interruption is None else min(interruption, at)
        last_seen = self.instance_last_seen_at
        if observation.state != 'unknown':
            last_seen = at if last_seen is None else max(last_seen, at)
        return replace(self, running_started_at=start, termination_observed_at=end,
                       termination_reason_code=reason, instance_last_seen_at=last_seen,
                       spot_interruption_observed_at=interruption, billing_stopped_at=stopped)


def gate_booking(values: conf.ConfigRead, attempt: str, now: int, expires: int, *,
                 policy: SpotPolicy | None = None) -> GateReservation:
    """Use the same booking terms for placement and the worker."""
    policy = gate_spot_policy(values) if policy is None else policy
    if not policy.types:
        raise conf.Unusable('No machine type matches the cloud gate lane')
    return GateReservation(attempt, now, expires, policy.cap,
        money(str(values.number('attempt_allowance_usd'))), instance_type=policy.types[0])


def gate_charge_source(attempt: str) -> str:
    """Name the charge interval of one gate attempt."""
    return 'gate:' + attempt


def outside_daily_limit_sources(reservations: Sequence[GateReservation]) -> frozenset[str]:
    """Name the charge intervals of the runs that the daily limit does not count."""
    return frozenset(gate_charge_source(row.attempt) for row in reservations
                     if isinstance(row.daily_limit, OutsideDailyLimit))


def finished_gate_sources(reservations: Sequence[GateReservation], now: int) -> frozenset[str]:
    """Name the gate runs that finished by the page time."""
    return frozenset(gate_charge_source(row.attempt) for row in reservations
                     if isinstance(row.state, GateTerminated) and row.state.at <= now)


def gate_is_open(reservation: GateReservation) -> bool:
    """Keep pending and running reservations open until AWS confirms closure."""
    return isinstance(reservation.state, (GateLaunchPending, GateRunning))


@dataclass(frozen=True)
class HanaExposureOpen:
    """No observation confirms the end of this exposure."""


@dataclass(frozen=True)
class HanaExposureClosed:
    at: int


@dataclass(frozen=True)
class HanaComputeExposure:
    at: int
    expires: int
    generation: int
    usd_per_hour: Decimal
    state: HanaExposureOpen | HanaExposureClosed = HanaExposureOpen()
    instance_type: str = ''
    region: str = field(kw_only=True)
    observed_active: bool = False


@dataclass(frozen=True)
class HanaLifecycleUnfenced:
    """No saved time establishes the order of Hana lifecycle observations."""


@dataclass(frozen=True)
class HanaLifecycleFence:
    """Reject lifecycle observations before this permit or observation time."""

    at: int
    generation: int


@dataclass(frozen=True)
class HanaStorageExposure:
    at: int
    usd_per_month: Decimal
    state: HanaExposureOpen | HanaExposureClosed = HanaExposureOpen()

@dataclass(frozen=True)
class HanaHostGeneration:
    """One boot of the removed Hana machine, kept so past attempt rows stay readable."""
    deployment: str
    start_token: str
    boot_id: str


@dataclass(frozen=True)
class HanaAttemptKey:
    episode: str
    attempt: str
    claim_id: str
    generation: HanaHostGeneration


@dataclass(frozen=True)
class LogicalStepLink:
    call_id: str
    episode: str


@dataclass(frozen=True)
class HanaAttemptCharge:
    """One past attempt on the removed Hana machine."""
    key: HanaAttemptKey
    link: LogicalStepLink
    uploaded_bytes: int
    downloaded_bytes: int
    requests: int
    started_at: float
    finished_at: float
    ledger_references: tuple[str, ...]


def encode_attempt_charge(charge: HanaAttemptCharge) -> dict[str, object]:
    generation = charge.key.generation
    return {'key': {'episode': charge.key.episode, 'attempt': charge.key.attempt, 'claim_id': charge.key.claim_id,
                    'generation': {'deployment': generation.deployment, 'start_token': generation.start_token,
                                   'boot_id': generation.boot_id}},
            'call_id': charge.link.call_id, 'episode': charge.link.episode,
            'uploaded_bytes': charge.uploaded_bytes, 'downloaded_bytes': charge.downloaded_bytes,
            'requests': charge.requests, 'started_at': charge.started_at, 'finished_at': charge.finished_at,
            'ledger_references': list(charge.ledger_references)}


def decode_attempt_charge(value: object) -> HanaAttemptCharge:
    row = _object_fields(value)
    references = row['ledger_references']
    if not isinstance(references, list) or any(not isinstance(item, str) for item in cast(list[object], references)):
        raise ValueError('Invalid Hana ledger references')
    saved_key = _object_fields(row['key'])
    generation = _object_fields(saved_key.get('generation'))
    key = HanaAttemptKey(_string_field(saved_key, 'episode'), _string_field(saved_key, 'attempt'),
        _string_field(saved_key, 'claim_id'),
        HanaHostGeneration(_string_field(generation, 'deployment'), _string_field(generation, 'start_token'),
                           _string_field(generation, 'boot_id')))
    link = LogicalStepLink(_string_field(row, 'call_id'), _string_field(row, 'episode'))
    if link.episode != key.episode:
        raise ValueError('Hana charge has a different episode')
    charge = HanaAttemptCharge(key, link, _integer_field(row, 'uploaded_bytes'), _integer_field(row, 'downloaded_bytes'),
        _integer_field(row, 'requests'), _seconds_field(row, 'started_at'), _seconds_field(row, 'finished_at'),
        tuple(cast(list[str], references)))
    if charge.finished_at < charge.started_at:
        raise ValueError('Hana charge ends before it starts')
    return charge


def _object_fields(value: object) -> dict[str, object]:
    if not isinstance(value, dict) or any(not isinstance(key, str) for key in cast(dict[object, object], value)):
        raise ValueError('Hana record must be an object')
    return cast(dict[str, object], value)


def _string_field(row: dict[str, object], name: str) -> str:
    value = row.get(name)
    if not isinstance(value, str) or '\0' in value or not value:
        raise ValueError(f'Invalid Hana field: {name}')
    return value


def _integer_field(row: dict[str, object], name: str) -> int:
    value = row.get(name)
    if type(value) is not int or value < 0:
        raise ValueError(f'Invalid Hana integer: {name}')
    return value


def _seconds_field(row: dict[str, object], name: str) -> float:
    value = row.get(name)
    if not isinstance(value, int | float) or isinstance(value, bool) or not 0 <= value <= sys.float_info.max:
        raise ValueError(f'Invalid Hana time: {name}')
    return float(value)


@dataclass(frozen=True)
class GateReserved:
    reservation: GateReservation
    created: bool = True


@dataclass(frozen=True)
class GateAttemptEnded:
    reason: str = 'The attempt booking has ended; use a new attempt id'


@dataclass(frozen=True)
class GateCapReached:
    reason: str


@dataclass(frozen=True)
class PriceSample:
    at: int
    usd_per_hour: Decimal
    source: str


@dataclass(frozen=True)
class RegionalSpotPrice:
    region: str
    zone: str
    instance_type: str
    usd_per_hour: Decimal
    read_at: int


def regional_spot_prices(region: str, reply: dict[str, object], sizes: Sequence[str],
                         read_at: int) -> tuple[RegionalSpotPrice, ...]:
    """Select the latest Linux/UNIX price for each requested type and zone."""
    if reply.get('NextToken'):
        raise ValueError('The regional Spot price reply is incomplete')
    latest: dict[tuple[str, str], tuple[float, RegionalSpotPrice]] = {}
    for row in rows(reply, 'SpotPriceHistory'):
        size, zone = text(row, 'InstanceType'), text(row, 'AvailabilityZone')
        if size not in sizes:
            continue
        at = datetime.fromisoformat(text(row, 'Timestamp').replace('Z', '+00:00')).timestamp()
        price = money(text(row, 'SpotPrice'))
        if not zone or price < 0:
            raise ValueError('The regional Spot price reply has invalid rows')
        key = (zone, size)
        if key not in latest or at > latest[key][0]:
            latest[key] = (at, RegionalSpotPrice(region, zone, size, price, read_at))
    return tuple(price for _, price in latest.values())


def read_spot_prices(directory: Path) -> tuple[RegionalSpotPrice, ...]:
    """Read the complete regional price snapshot, or return no rows when absent."""
    try:
        source = (directory / 'spot-prices.json').read_bytes()
    except FileNotFoundError:
        return ()
    return _decode_spot_prices(source)


def _decode_spot_prices(source: bytes) -> tuple[RegionalSpotPrice, ...]:
    document = mapping(cast(object, json.loads(source)))
    prices = tuple(RegionalSpotPrice(text(row, 'region'), text(row, 'zone'), text(row, 'instance_type'),
        money(text(row, 'usd_per_hour')), instant(row, 'read_at')) for row in rows(document, 'prices'))
    if any(not row.region or not row.zone or not row.instance_type or row.usd_per_hour < 0 or row.read_at < 0 for row in prices):
        raise ValueError('The regional Spot price snapshot has invalid rows')
    return prices


SPOT_PLACEMENT_RETENTION_SECONDS = 72 * 3600
SPOT_PLACEMENT_AWS_24_HOUR_CONFIGURATION_LIMIT = 10
SPOT_PLACEMENT_FILE = 'spot-placement-scores.json'


class SpotPlacementScope(str, Enum):
    REGION = 'region'
    ZONE = 'zone'


class SpotPlacementTypeSet(str, Enum):
    GATE_32_VCPU = 'gate_32_vcpu'
    ALL_GATE_TYPES = 'all_gate_types'


@dataclass(frozen=True)
class SpotPlacementRequest:
    scope: SpotPlacementScope
    type_set: SpotPlacementTypeSet
    boxes: int
    instance_types: tuple[str, ...]
    regions: tuple[str, ...]

    def __post_init__(self) -> None:
        object.__setattr__(self, 'instance_types', tuple(sorted(self.instance_types)))


@dataclass(frozen=True)
class SpotPlacementRegion:
    region: str


@dataclass(frozen=True)
class SpotPlacementZone:
    region: str
    zone_id: str


SpotPlacementLocation = SpotPlacementRegion | SpotPlacementZone


@dataclass(frozen=True)
class SpotPlacementScore:
    location: SpotPlacementLocation
    score: int

    def __post_init__(self) -> None:
        if not 1 <= self.score <= 10:
            raise ValueError('The Spot placement score must be between 1 and 10')


@dataclass(frozen=True)
class SpotPlacementSample:
    request: SpotPlacementRequest
    at: int
    scores: tuple[SpotPlacementScore, ...]


@dataclass(frozen=True)
class SpotPlacementFailure:
    request: SpotPlacementRequest
    at: int
    reason: str


SpotPlacementReading = SpotPlacementSample | SpotPlacementFailure


def _placement_request_words(row: dict[str, object], key: str) -> tuple[str, ...]:
    value = row.get(key)
    if not isinstance(value, list):
        raise LedgerUnavailable(f'{key}: expected text entries')
    words = cast(list[object], value)
    if not words or any(not isinstance(word, str) or not word for word in words):
        raise LedgerUnavailable(f'{key}: expected nonempty text entries')
    return tuple(cast(list[str], words))


def _decode_spot_placement(row: dict[str, object]) -> SpotPlacementReading:
    saved = mapping(row['request'])
    request = SpotPlacementRequest(SpotPlacementScope(text(saved, 'scope')),
        SpotPlacementTypeSet(text(saved, 'type_set')), instant(saved, 'boxes'),
        _placement_request_words(saved, 'instance_types'), _placement_request_words(saved, 'regions'))
    at = instant(row, 'at')
    if 'reason' in row:
        return SpotPlacementFailure(request, at, text(row, 'reason'))

    scores: list[SpotPlacementScore] = []
    for score in rows(row, 'scores'):
        location = mapping(score['location'])
        region = text(location, 'region')
        place = (SpotPlacementZone(region, text(location, 'zone_id')) if request.scope is SpotPlacementScope.ZONE
                 else SpotPlacementRegion(region))
        scores.append(SpotPlacementScore(place, instant(score, 'score')))
    return SpotPlacementSample(request, at, tuple(scores))


def read_spot_placement_scores(directory: Path) -> tuple[SpotPlacementReading, ...]:
    """Read saved Spot placement results without making an AWS request."""
    try:
        document = mapping(cast(object, json.loads((directory / SPOT_PLACEMENT_FILE).read_text())))
    except FileNotFoundError:
        return ()
    if document.get('version') != 1:
        raise LedgerUnavailable('Unsupported Spot placement score file version')
    return tuple(_decode_spot_placement(row) for row in rows(document, 'readings'))


def write_spot_placement_scores(directory: Path, readings: Sequence[SpotPlacementReading], now: int) -> None:
    """Save the last 72 hours of Spot placement results atomically."""
    first = now - SPOT_PLACEMENT_RETENTION_SECONDS
    kept = [asdict(reading) for reading in readings if first <= reading.at <= now]
    write_text_atomic(directory / SPOT_PLACEMENT_FILE, json.dumps({'version': 1, 'readings': kept}) + '\n')


class SpotQuotaClass(str, Enum):
    STANDARD = 'standard'
    G_AND_VT = 'g_and_vt'
    P = 'p'


def spot_quota_class(instance_type: str, configuration: conf.ConfigRead | None = None) -> SpotQuotaClass:
    machine = aws_machines.spec(instance_type, configuration)
    return SpotQuotaClass.G_AND_VT if machine is not None and machine.kind == 'gpu' else SpotQuotaClass.STANDARD


def gate_vcpus(instance_type: str, configuration: conf.ConfigRead | None = None) -> int:
    """Return the configured vCPU count, or zero for an unknown type."""
    machine = aws_machines.spec(instance_type, configuration)
    return machine.vcpus if machine is not None else 0


@dataclass(frozen=True)
class SpotQuotaPool:
    region: str
    quota_class: SpotQuotaClass


@dataclass(frozen=True)
class GateQuotaRefusal:
    pool: SpotQuotaPool
    # Keep the live count as historical evidence. No rule reads it.
    live_vcpus_at_refusal: int
    at: int

    def within_pause(self, now: float, pause_seconds: float) -> bool:
        return now < self.at + pause_seconds


@dataclass(frozen=True)
class NoGateLaunchSend:
    """The launch has no confirmed send time."""


NO_GATE_LAUNCH_SEND = NoGateLaunchSend()


@dataclass(frozen=True)
class NoSpotQuota:
    """The snapshot has no limit for this quota class."""


@dataclass(frozen=True)
class SpotQuota:
    """The Spot vCPU quotas of one region from the hourly snapshot."""
    region: str
    standard_vcpus: Decimal
    gpu_vcpus: Decimal
    read_at: int
    p_vcpus: Decimal | NoSpotQuota = NoSpotQuota()

    def limit(self, quota_class: SpotQuotaClass) -> Decimal | NoSpotQuota:
        if quota_class is SpotQuotaClass.G_AND_VT:
            return self.gpu_vcpus
        if quota_class is SpotQuotaClass.P:
            return self.p_vcpus
        return self.standard_vcpus


def read_spot_quotas(directory: Path) -> tuple[SpotQuota, ...]:
    """Read the regional Spot quotas of the snapshot, or return no rows when absent."""
    try:
        document = mapping(cast(object, json.loads((directory / 'spot-prices.json').read_text())))
    except FileNotFoundError:
        return ()
    if 'regions' not in document:
        return ()
    quotas = tuple(SpotQuota(text(row, 'region'), Decimal(text(row, 'standard_vcpus')), Decimal(text(row, 'gpu_vcpus')),
                             instant(row, 'read_at'), Decimal(text(row, 'p_vcpus')) if 'p_vcpus' in row else NoSpotQuota())
                   for row in rows(document, 'regions'))
    if any(isinstance(limit, Decimal) and (not limit.is_finite() or limit < 0)
           for row in quotas for limit in (row.standard_vcpus, row.gpu_vcpus, row.p_vcpus)):
        raise ValueError('The regional Spot quota snapshot has invalid rows')
    return quotas


def lowest_spot_prices(prices: Iterable[RegionalSpotPrice]) -> dict[tuple[str, str], Decimal]:
    """The lowest zone price of each type and region."""
    lowest: dict[tuple[str, str], Decimal] = {}
    for row in prices:
        key = (row.instance_type, row.region)
        lowest[key] = min(lowest.get(key, row.usd_per_hour), row.usd_per_hour)
    return lowest


def write_spot_prices(directory: Path, prices: Sequence[RegionalSpotPrice]) -> None:
    """Replace the complete regional price snapshot atomically."""
    document = {'prices': [dict(region=row.region, zone=row.zone, instance_type=row.instance_type,
        usd_per_hour=str(row.usd_per_hour), read_at=row.read_at) for row in prices]}
    publish_spot_snapshot(directory, json.dumps(document, sort_keys=True) + '\n')


def publish_spot_snapshot(directory: Path, content: str) -> None:
    """Sync the snapshot before taking the launch journal lock for replacement."""
    path = directory / 'spot-prices.json'
    replaced = False
    try:
        directory.mkdir(parents=True, exist_ok=True)
        try:
            status = path.stat()
        except FileNotFoundError:
            version = _SpendingFileMissing()
            mode = atomic_file._default_permissions(path)  # pyright: ignore[reportPrivateUsage]
        else:
            version = _SpendingFileVersion.from_stat(status)
            mode = stat.S_IMODE(status.st_mode)
        with atomic_file.prepared_replacement(path, content, mode=mode) as temporary:
            with ledger_writer(directory), exclusive(directory / LAUNCH_JOURNAL_LOCK):
                if _spending_file_version(path) != version:
                    raise OSError(f'{path.name} changed before replacement')
                os.replace(temporary, path)
                replaced = True
            sync_folder(directory)
    except OSError as error:
        if replaced:
            raise atomic_file.AtomicDurabilityUnconfirmed(
                error.errno, f'new content visible; durability unconfirmed: {error}', str(path)) from error
        raise atomic_file.AtomicPublicationFailed(
            error.errno, f'not replaced; previous content retained: {error}', str(path)) from error


GATE_CLI_CALLS_FIELD = 'aws_cli_calls'
# The wall time at which the worker started the attempt (List 781).
GATE_ATTEMPT_STARTED_FIELD = 'attempt_started_at'
# The named local steps of the attempt before its box starts (List 781).
GATE_LOCAL_STEPS_FIELD = 'local_steps'
GATE_COST_LEDGER_LOCKS_FIELD = 'cost_ledger_locks'


@dataclass(frozen=True)
class GateLocalStep:
    name: str
    started_at: float
    ended_at: float


@dataclass(frozen=True)
class GateCostLedgerLock:
    step: str
    wait_s: float
    hold_s: float


@dataclass(frozen=True)
class AttemptStartNotRecorded:
    """A launch row written before the attempt start was recorded."""


@dataclass(frozen=True)
class GateAwsCliCallBatch:
    attempt: str
    calls: tuple[GateAwsCliCall, ...]
    attempt_started_at: float | AttemptStartNotRecorded = AttemptStartNotRecorded()
    local_steps: tuple[GateLocalStep, ...] = ()


def _gate_launch_journal_newest_first(directory: Path) -> Iterator[tuple[float, dict[str, object]]]:
    """Read backwards in 64 KiB blocks. Skip a damaged row. The caller stops the read when it has the rows it needs."""
    try:
        with (directory / 'cloud-gate-launches.jsonl').open('rb') as stream:
            position = stream.seek(0, 2)
            pending = b''
            while position:
                count = min(position, 65536)
                position -= count
                _ = stream.seek(position)
                lines = (stream.read(count) + pending).split(b'\n')
                pending = lines.pop(0) if position else b''
                for line in reversed(lines):
                    if not line:
                        continue
                    try:
                        row = mapping(cast(object, json.loads(line)))
                        at = float(str(row['time']))
                    except (ValueError, KeyError, TypeError, UnicodeError):
                        continue
                    yield at, row
    except FileNotFoundError:
        return


def _strip_gate_timings(row: dict[str, object]) -> dict[str, object]:
    _ = row.pop(GATE_CLI_CALLS_FIELD, None)
    _ = row.pop(GATE_ATTEMPT_STARTED_FIELD, None)
    _ = row.pop(GATE_LOCAL_STEPS_FIELD, None)
    _ = row.pop(GATE_COST_LEDGER_LOCKS_FIELD, None)
    return row


def gate_launches_newest_first(directory: Path) -> Iterator[tuple[float, dict[str, object]]]:
    """Read launch results without offline call timings."""
    return ((at, _strip_gate_timings(row)) for at, row in _gate_launch_journal_newest_first(directory))


def offline_gate_aws_cli_calls(directory: Path) -> Iterator[GateAwsCliCallBatch]:
    """Read call timings in launch journal order, newest batch first."""
    for _, row in _gate_launch_journal_newest_first(directory):
        if GATE_CLI_CALLS_FIELD not in row:
            continue
        try:
            calls = tuple(GateAwsCliCall(text(call, 'service'), text(call, 'operation'),
                          float(str(call['started_at'])), float(str(call['ended_at'])))
                          for call in rows(row, GATE_CLI_CALLS_FIELD))
            started = (float(str(row[GATE_ATTEMPT_STARTED_FIELD])) if GATE_ATTEMPT_STARTED_FIELD in row
                       else AttemptStartNotRecorded())
            steps = tuple(GateLocalStep(text(step, 'name'), float(str(step['started_at'])), float(str(step['ended_at'])))
                          for step in rows(row, GATE_LOCAL_STEPS_FIELD)) if GATE_LOCAL_STEPS_FIELD in row else ()
            if calls and all(isfinite(call.started_at) and isfinite(call.ended_at) for call in calls):
                yield GateAwsCliCallBatch(text(row, 'attempt'), calls, started, steps)
        except (ValueError, KeyError, TypeError, ArithmeticError):
            continue


def gate_cost_ledger_locks(directory: Path, since: float, until: float) -> Iterator[GateCostLedgerLock]:
    """Read lock samples from launch rows in the time window."""
    for at, row in _gate_launch_journal_newest_first(directory):
        if not isfinite(at):
            continue
        if at < since:
            break
        if at > until or GATE_COST_LEDGER_LOCKS_FIELD not in row:
            continue
        try:
            samples = rows(row, GATE_COST_LEDGER_LOCKS_FIELD)
        except (ValueError, TypeError):
            continue
        for sample in samples:
            try:
                step = text(sample, 'step')
                wait_s = float(str(sample['wait_s']))
                hold_s = float(str(sample['hold_s']))
            except (ValueError, KeyError, TypeError):
                continue
            if 0 <= wait_s < inf and 0 <= hold_s < inf:
                yield GateCostLedgerLock(step, wait_s, hold_s)


def recent_gate_launches(directory: Path, since: float) -> tuple[dict[str, object], ...]:
    """Read newest first until the first row before the window."""
    selected: list[dict[str, object]] = []
    for at, row in gate_launches_newest_first(directory):
        if at < since:
            break
        selected.append(row)
    return tuple(selected)


def all_gate_launches(directory: Path) -> tuple[dict[str, object], ...]:
    """Read every row newest first."""
    return tuple(row for _, row in gate_launches_newest_first(directory))


@dataclass(frozen=True)
class PricedResource:
    name: str
    usd_per_month: Decimal


@dataclass(frozen=True)
class ResourceInventory:
    at: int
    resources: tuple[PricedResource, ...]
    source: str
    builder_removed: bool = False


@dataclass(frozen=True)
class EstablishedDayCost:
    day: str
    usd: Decimal


@dataclass(frozen=True)
class CostReconciliation:
    at: int
    period_start: int
    period_end: int
    usd: Decimal
    source: str
    query_usd: Decimal = Decimal(0)
    established_days: tuple[EstablishedDayCost, ...] = field(default=(), compare=False)
    request_fees_usd: Decimal = Decimal(0)


@dataclass(frozen=True, kw_only=True)
class _ReconciliationWithBilledRequests(CostReconciliation):
    billed_request_usd: Decimal


@dataclass(frozen=True)
class UsageTypeCost:
    usage_type: str
    usd: Decimal
    quantity: Decimal = Decimal(0)
    unit: str = ''


@dataclass(frozen=True)
class ChargeRead:
    day: str
    at: int
    period_start: int
    period_end: int
    actual_usd: Decimal
    estimated_usd: Decimal
    query_usd: Decimal
    usage_types: tuple[UsageTypeCost, ...] = ()
    provisional: bool = True
    account_bill: bool = True
    request_fees_usd: Decimal = Decimal(0)

    @property
    def difference_usd(self) -> Decimal:
        return self.actual_usd - self.estimated_usd


@dataclass(frozen=True)
class ChargeReadFailure:
    """A failed Cost Explorer read and the fees for its attempts."""
    at: int
    reason: str
    query_usd: Decimal
    request_fees_usd: Decimal = Decimal(0)


class ChargeReadError(ValueError):
    """A failed Cost Explorer read with a known fee."""

    def __init__(self, reason: str, query_usd: Decimal) -> None:
        super().__init__(reason)
        self.query_usd: Decimal = query_usd


@dataclass(frozen=True)
class CostExplorerProbeFee:
    """The fee from a setup probe saved before fees moved to the request records."""

    at: int
    usd: Decimal


@dataclass(frozen=True)
class CostExplorerRequestFee:
    """The fee saved when the ledger reserves a Cost Explorer request."""

    at: int
    usd: Decimal


class CostExplorerDailyLimit(ValueError):
    def __init__(self, limit: int, reset_at: int) -> None:
        reset = datetime.fromtimestamp(reset_at, UTC)
        super().__init__(f'Cost Explorer reached its daily read limit ({limit}). '
                         + f'The limit resets at {reset:%Y-%m-%d %H:%M} UTC.')


class CostExplorerReadStoppedAtLimit(CostExplorerDailyLimit):
    """The cap stopped a read after at least one request started."""


class _CostExplorerReadDeferred(Exception):
    """The tick cannot start the read."""


class FirstCostExplorerRequest(Enum):
    RESERVE_AT_SEND = 'reserve at send'
    SLOT_RESERVED = 'slot reserved'
    FEE_RESERVED = 'slot and fee reserved'


class InvalidChargeFilePolicy(Enum):
    SKIP = 'skip'
    REJECT = 'reject'


@dataclass(frozen=True)
class CompleteDayAmount:
    start: int
    end: int
    usd: Decimal
    usage_types: tuple[UsageTypeCost, ...] = ()


@dataclass(frozen=True, kw_only=True)
class _CompleteDayWithBilledRequests(CompleteDayAmount):
    billed_request_usd: Decimal


@dataclass(frozen=True, slots=True)
class ChargedInterval:
    start: int
    end: int
    usd: Decimal
    source: str
    kind: ChargeKind
    confirmed_uptime_s: int = 0


@dataclass(frozen=True)
class DailyTotal:
    day: str
    usd: Decimal


@dataclass(frozen=True)
class MonthlyTotal:
    month: str
    usd: Decimal


@dataclass(frozen=True)
class CostEstimate:
    at: int
    daily: DailyTotal
    monthly: MonthlyTotal
    intervals: tuple[ChargedInterval, ...]
    inventory_at: int
    observation_at: int
    established_reconciliations: tuple[CostReconciliation, ...] = ()


@dataclass(frozen=True)
class CostEvidenceUnavailable:
    reason: str


@dataclass(frozen=True)
class SpendingPolicyUnavailable:
    reason: str


UNVALIDATED_SPENDING_POLICY = SpendingPolicyUnavailable("spending settings have not been validated")


@dataclass(frozen=True)
class GuardEvidence:
    purpose: SpendingPurpose
    limits: tuple[LimitSettingEvidence, ...]
    costs: CostEstimate | CostEvidenceUnavailable
    policy: SpendingSettings | SpendingPolicyUnavailable = UNVALIDATED_SPENDING_POLICY
    reserved_daily_fixed_usd: Decimal = Decimal(0)
    reserved_monthly_fixed_usd: Decimal = Decimal(0)


@dataclass(frozen=True)
class SpendingAllowed:
    at: int
    evidence: GuardEvidence


@dataclass(frozen=True)
class SpendingRefused:
    at: int
    reason: str
    evidence: GuardEvidence
    action: Literal["drain"] = "drain"


@dataclass(frozen=True)
class SpendingUnavailable:
    at: int
    reason: str
    evidence: GuardEvidence


SpendingDecision = SpendingAllowed | SpendingRefused | SpendingUnavailable


class DeliveryState(str, Enum):
    PENDING = "pending"
    DELIVERED = "delivered"
    EXPIRED = "expired"


class _LimitNoticeDelivery(Enum):
    NO_ATTEMPT = 'no attempt'
    ATTEMPTED = 'attempted'
    BUSY = 'busy'


def _notice_clock(now: float, clock: Callable[[], float]) -> Callable[[], float]:
    started = clock()

    def delivery_time() -> float:
        return now + (clock() - started)

    return delivery_time


def _notice_timeout(configured: int, seconds_left: Callable[[], float]) -> int:
    return max(0, int(min(configured, seconds_left())))


@dataclass(frozen=True)
class NoChargeReadNotice:
    """No failed read streak is active."""


@dataclass(frozen=True)
class ChargeReadNoticePending:
    at: int
    consecutive_failures: int = 0


@dataclass(frozen=True)
class ChargeReadNoticeDelivered:
    at: int
    sent_to: str = ''
    consecutive_failures: int = 0


ChargeReadNotice = NoChargeReadNotice | ChargeReadNoticePending | ChargeReadNoticeDelivered


@dataclass(frozen=True)
class ChargeReadLimitPending:
    at: int
    limit: int


@dataclass(frozen=True)
class DeliveryUnowned:
    """No caller has reserved this notice for delivery."""


@dataclass(frozen=True)
class DeliveryOwner:
    """The caller that holds the delivery lock for this notice."""

    token: str


@dataclass(frozen=True)
class LimitEvent:
    event_id: str
    at: int
    period: str
    estimate_usd: Decimal
    limit_usd: Decimal
    recipient: str
    timeout_s: int
    delivery: DeliveryState = DeliveryState.PENDING
    retry_after: int = 0
    owner: DeliveryOwner | DeliveryUnowned = DeliveryUnowned()

    def period_has_ended(self, at: float, zone: ZoneInfo) -> bool:
        day = datetime.fromtimestamp(at, zone).date().isoformat()
        period, _, key = self.event_id.partition(":")
        return (period in ("daily", HANA_DAILY_PERIOD) and key < day) or (period == "monthly" and key < day[:7])


# The limit period of the Hana daily budget; the limit notice names it (List 1025).
HANA_DAILY_PERIOD = "daily Hana"

@dataclass(frozen=True)
class LimitBreach:
    """The count under check reaches a spending limit."""

    period: Literal["daily", "monthly"]
    key: str
    count: Decimal
    limit: Decimal

    @property
    def reason(self) -> str:
        return f"{self.period}_limit"


@dataclass(frozen=True)
class WithinLimits:
    """The count under check reaches no spending limit."""


def breach_reason(breach: LimitBreach | WithinLimits) -> str:
    return breach.reason if isinstance(breach, LimitBreach) else ""


LIMIT_REASONS = frozenset({"daily_limit", "monthly_limit"})


@dataclass
class LedgerEvidence:
    observations: list[InstanceObservation] = field(default_factory=list)
    prices: list[PriceSample] = field(default_factory=list)
    inventories: list[ResourceInventory] = field(default_factory=list)
    reconciliations: list[CostReconciliation] = field(default_factory=list)
    events: list[LimitEvent] = field(default_factory=list)
    price_refresh_at: int = 0
    decision: dict[str, object] = field(default_factory=dict)
    charge_refresh_at: int = 0
    compute_requests: list[ComputeRequest] = field(default_factory=list)
    gate_reservations: list[GateReservation] = field(default_factory=list)
    hana_compute: list[HanaComputeExposure] = field(default_factory=list)
    hana_storage: list[HanaStorageExposure] = field(default_factory=list)
    hana_lifecycle_fence: HanaLifecycleFence | HanaLifecycleUnfenced = HanaLifecycleUnfenced()
    hana_attempts: list[HanaAttemptCharge] = field(default_factory=list)
    gate_quota_refusals: list[GateQuotaRefusal] = field(default_factory=list)
    unstarted_hana_generations: frozenset[int] = frozenset()
    charge_read_failures: list[ChargeReadFailure] = field(default_factory=list)
    cost_explorer_probe_fees: list[CostExplorerProbeFee] = field(default_factory=list)
    cost_explorer_request_fees: list[CostExplorerRequestFee] = field(default_factory=list)
    charge_read_notice: ChargeReadNotice = NoChargeReadNotice()
    # A missing UTC day has no cap notice.
    charge_read_limit_notices: dict[int, ChargeReadLimitPending | ChargeReadNoticeDelivered] = field(default_factory=dict)
    # The reservation time of each Cost Explorer request in the current UTC day.
    cost_explorer_reads: list[int] = field(default_factory=list)
    gpu_closure_copies: list[GpuClosureCopy] = field(default_factory=list)
    gate_start_record: _GateStartRecord | None = field(default=None, compare=False, repr=False)
    gate_account_loaded: bool = field(default=False, compare=False, repr=False)
    gate_archive_allowances: dict[int, Decimal] = field(default_factory=dict, compare=False, repr=False)

    def last_cost_read_at(self) -> int:
        """Return the latest successful or failed read time. Zero means no read."""
        return max(self.charge_refresh_at, max((row.at for row in self.charge_read_failures), default=0))

    def builder_observations(self) -> list[InstanceObservation]:
        return sorted((row for row in self.observations if row.state != 'unknown'), key=lambda row: row.at)

    def builder_run_exposures(self, max_observation_age: int) -> Iterator[RunExposure]:
        observations = self.builder_observations()
        if not observations:
            first = min((row.at for row in self.inventories if not row.builder_removed), default=None)
            if first is not None:
                yield RunExposure(first, RunEndUnconfirmed())
            return
        first = min((row.at for row in self.inventories), default=observations[0].at)
        started = first if first < observations[0].at else None
        for index, row in enumerate(observations):
            if row.state not in ('stopped', 'terminated'):
                if started is None:
                    started = row.at
                continue
            if started is not None:
                yield RunExposure(started, RunEndConfirmed(row.at))
                started = None
            if row.state == 'stopped':
                stale_at = row.at + max_observation_age
                if index + 1 == len(observations) or stale_at < observations[index + 1].at:
                    started = stale_at
        if started is not None:
            yield RunExposure(started, RunEndUnconfirmed())

    def gate_run_exposures(self) -> Iterator[tuple[GateReservation, RunExposure]]:
        for row in self.gate_reservations:
            if isinstance(row.state, GateAbsent):
                continue
            end = RunEndConfirmed(row.state.at) if isinstance(row.state, GateTerminated) else RunEndUnconfirmed()
            yield row, RunExposure(row.at, end)

    def hana_run_exposures(self) -> Iterator[tuple[HanaComputeExposure, RunExposure]]:
        for row in self.hana_compute:
            if hana_compute_counts(self, row):
                end = RunEndConfirmed(row.state.at) if isinstance(row.state, HanaExposureClosed) else RunEndUnconfirmed()
                yield row, RunExposure(row.at, end)

    def run_exposures(self, max_observation_age: int) -> Iterator[RunExposure]:
        """Read each exposure and its billing end when known."""
        yield from self.builder_run_exposures(max_observation_age)
        yield from (row.run_exposure() for row in self.compute_requests)
        yield from (exposure for _, exposure in self.gate_run_exposures())
        yield from (exposure for _, exposure in self.hana_run_exposures())

    def live_gate_vcpus(self, now: float) -> dict[SpotQuotaPool, int]:
        counts: dict[SpotQuotaPool, int] = {}
        running = (row for row in self.gate_reservations
                   if isinstance(row.state, GateRunning) and row.region and row.expires > now)
        values = None
        for row in running:
            if values is None:
                values = aws_machines.read_configuration()
            pool = SpotQuotaPool(row.region, spot_quota_class(row.instance_type, values))
            counts[pool] = counts.get(pool, 0) + gate_vcpus(row.instance_type, values)
        return counts

    def clear_expired_quota_refusals(self, now: float, pause_seconds: float) -> None:
        self.gate_quota_refusals = [row for row in self.gate_quota_refusals if row.within_pause(now, pause_seconds)]


class ObservationRejected(ValueError):
    """The observation does not confirm a lifecycle state."""


class LedgerUnavailable(ValueError):
    """Evidence cannot establish a safe spending decision."""


class _GateBookingExpired(LedgerUnavailable):
    """The booking expired before the launch cap check."""


class SpendingInputsChanged(LedgerUnavailable):
    """A cost file changed while the spending check read it, so a new read gives the answer."""


class _GateLaunchJournalGrew(SpendingInputsChanged):
    """The launch journal grew during the ranking read."""


class LedgerLockBusy(LedgerUnavailable):
    """The cost ledger lock remained busy until the deadline."""


@dataclass(frozen=True)
class LedgerLockDeadline:
    """Limit how long settlement can wait for the cost ledger lock."""

    at: float
    sample_seconds: float

    def acquire(self, descriptor: int, path: Path) -> None:
        waiting_since: float | None = None
        while True:
            try:
                fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
                return
            except BlockingIOError:
                waiting_since = self.wait_after_contention(path, waiting_since)

    def wait_after_contention(self, path: Path, waiting_since: float | None) -> float:
        now = time.monotonic()
        if waiting_since is None:
            waiting_since = now
        remaining = self.at - now
        if remaining <= 0:
            name = 'launch journal' if path.name == LAUNCH_JOURNAL_LOCK else 'cost ledger'
            holder = lock_holder(str(path))
            detail = f' (holder PID {holder})' if holder is not None else ''
            raise LedgerLockBusy(f'The AWS {name} lock remains busy after {now - waiting_since:.0f} s{detail}')
        time.sleep(min(self.sample_seconds, remaining))
        return waiting_since


class GateCleanupSuperseded(LedgerUnavailable):
    """The booking closed or changed owner after cleanup selected it."""


class GateCleanupInProgress(LedgerUnavailable):
    """The booking is reserved for cleanup."""


def require_gate_cleanup_owner(state: LedgerEvidence, attempt: str,
                               owner: GateWorkerOwner | GateOwnerUnknown) -> GateReservation:
    """Check the cleanup selection while the ledger lock is held."""
    booking = next((row for row in state.gate_reservations if row.attempt == attempt), None)
    if booking is None or not gate_is_open(booking):
        raise GateCleanupSuperseded(f'Skipped gate cleanup for {attempt}: the booking is no longer open')
    if booking.owner != owner:
        raise GateCleanupSuperseded(f'Skipped gate cleanup for {attempt}: the booking owner changed')
    return booking


@dataclass
class GateCleanupTransaction:
    """Stage cleanup for the selected bookings under the ledger lock."""

    _state: LedgerEvidence
    has_pending_cleanup: bool = field(default=False, init=False)

    def mark(
        self, attempt: str, owner: GateWorkerOwner | GateOwnerUnknown,
        targets: GateCleanupTargets, *, result_seen_at: int | GateResultNotReceived = GATE_RESULT_NOT_RECEIVED,
        observation: GateRuntimeObservation | None = None,
    ) -> GateCleanupPending | GateTerminated:
        """Stage cleanup or return the closed booking state."""
        state = self._state
        booking = next((row for row in state.gate_reservations if row.attempt == attempt), None)
        if (booking is not None and isinstance(booking.state, GateTerminated)
                and booking.region == targets.region and booking.state.confirms(targets.instances)):
            return booking.state
        booking = require_gate_cleanup_owner(state, attempt, owner)
        if isinstance(booking.cleanup, GateCleanupPending) and booking.cleanup.targets != targets:
            raise GateCleanupSuperseded(f'Skipped gate cleanup for {attempt}: the selected instances changed')
        self.has_pending_cleanup = True
        index = state.gate_reservations.index(booking)
        if (observation is not None and len(targets.instances) == 1
                and (isinstance(booking.state, GateLaunchPending) or booking.state == GateRunning(targets.instances[0]))):
            booking = booking.with_runtime_observation(observation)
            state.gate_reservations[index] = booking
        if isinstance(booking.cleanup, GateCleanupPending):
            if isinstance(booking.cleanup.result_seen_at, int) or isinstance(result_seen_at, GateResultNotReceived):
                return booking.cleanup
        pending = GateCleanupPending(targets, result_seen_at)
        state.gate_reservations[index] = replace(booking, region=targets.region, cleanup=pending)
        return pending


def mapping(value: object) -> dict[str, object]:
    if not isinstance(value, dict):
        raise LedgerUnavailable("expected an evidence record")
    return cast(dict[str, object], value)


def text(row: Mapping[str, object], key: str) -> str:
    value = row.get(key)
    if not isinstance(value, str) or not value:
        raise LedgerUnavailable(f"{key}: expected nonempty text")
    return value


def nonnegative_integer(row: dict[str, object], key: str, *, unit: str = '') -> int:
    value = row.get(key)
    if type(value) is not int or value < 0:
        raise LedgerUnavailable(f"{key}: expected nonnegative integer{unit}")
    return value


def instant(row: dict[str, object], key: str) -> int:
    return nonnegative_integer(row, key, unit=' seconds')


def rows(row: dict[str, object], key: str) -> tuple[dict[str, object], ...]:
    value = row.get(key)
    if not isinstance(value, list):
        raise LedgerUnavailable(f"{key}: expected evidence records")
    return tuple(mapping(item) for item in cast(list[object], value))


def _decode_limit_events(row: dict[str, object]) -> list[LimitEvent]:
    return [
        LimitEvent(text(r, "event_id"), instant(r, "at"), text(r, "period"), money(text(r, "estimate_usd")),
                   money(text(r, "limit_usd")), text(r, "recipient"), instant(r, "timeout_s"),
                   DeliveryState.EXPIRED if r.get("delivery") == "delivered" and r.get("expired") is True
                   else DeliveryState(r.get("delivery", "pending")),
                   instant(r, "retry_after") if "retry_after" in r else 0,
                   DeliveryOwner(text(r, "owner")) if r.get("owner") else DeliveryUnowned())
        for r in rows(row, "events")
    ]


def _cost_explorer_read_times(row: dict[str, object]) -> list[int]:
    reads = row.get('cost_explorer_reads', [])
    if not isinstance(reads, list) or any(type(at) is not int or at < 0 for at in cast(list[object], reads)):
        raise LedgerUnavailable('cost_explorer_reads: expected nonnegative integer seconds')
    return cast(list[int], reads)


@dataclass(frozen=True)
class _CostReadStatus:
    last_attempt_at: int = 0
    last_success_at: int = 0
    failure_streak: bool = False
    utc_day_start: int = 0
    reads_in_day: int = 0

    @classmethod
    def from_evidence(cls, state: LedgerEvidence) -> _CostReadStatus:
        attempt = state.last_cost_read_at()
        newest_counted = max(state.cost_explorer_reads, default=0)
        day_start = newest_counted - newest_counted % 86400
        return cls(attempt, state.charge_refresh_at, not isinstance(state.charge_read_notice, NoChargeReadNotice), day_start,
                   sum(at >= day_start for at in state.cost_explorer_reads))

    @classmethod
    def decode(cls, row: dict[str, object]) -> _CostReadStatus:
        attempt = instant(row, 'last_attempt_at')
        success = instant(row, 'last_success_at')
        streak = row.get('failure_streak')
        if not isinstance(streak, bool) or attempt < success:
            raise LedgerUnavailable('invalid cost read failure streak')
        day_start = instant(row, 'utc_day_start')
        if day_start % 86400:
            raise LedgerUnavailable('utc_day_start: expected UTC midnight')
        return cls(attempt, success, streak, day_start, instant(row, 'reads_in_day'))

    def reads_today(self, now: int) -> int:
        return self.reads_in_day if self.utc_day_start == now - now % 86400 else 0


@dataclass(frozen=True)
class _CostReadStatusUnavailable:
    modified_at_ns: int


@dataclass
class _LedgerRows:
    """Keep immutable rows from the last valid ledger."""

    observations: tuple[InstanceObservation, ...] = ()
    reservations: dict[str, tuple[str, GateReservation]] = field(default_factory=dict)


def _decode_reconciliation(row: dict[str, object]) -> CostReconciliation:
    established_days = tuple(EstablishedDayCost(date.fromisoformat(text(day, 'day')).isoformat(), money(text(day, 'usd')))
                             for day in rows(row, 'established_days')) if 'established_days' in row else ()
    values = (instant(row, 'at'), instant(row, 'period_start'), instant(row, 'period_end'),
              conf.decimal(text(row, 'usd')), text(row, 'source'), money(str(row.get('query_usd', '0'))),
              established_days, money(str(row.get('request_fees_usd', '0'))))
    billed_request_usd = money(str(row.get('billed_request_usd', '0')))
    if billed_request_usd:
        return _ReconciliationWithBilledRequests(*values, billed_request_usd=billed_request_usd)
    return CostReconciliation(*values)


def _decode(row: dict[str, object], *, reuse: _LedgerRows | None = None) -> LedgerEvidence:
    if row.get("version") not in (1, LEDGER_VERSION):
        raise LedgerUnavailable("unsupported ledger version")
    observations: list[InstanceObservation] = []
    previous = reuse.observations if reuse is not None else ()
    for index, record in enumerate(rows(row, "observations")):
        if index < len(previous):
            saved = previous[index]
            at = record.get("at")
            if (type(at) is int and saved.at == at and saved.state == record.get("state")
                    and saved.source == record.get("source")):
                observations.append(saved)
                continue
        state = text(record, "state")
        if state not in ("pending", "running", "stopping", "stopped", "shutting-down", "terminated", "unknown"):
            raise LedgerUnavailable("unknown instance state")
        observations.append(InstanceObservation(instant(record, "at"), state, text(record, "source")))
    evidence = LedgerEvidence(
        observations,
        [PriceSample(instant(r, "at"), money(text(r, "usd_per_hour")), text(r, "source")) for r in rows(row, "prices")],
        [ResourceInventory(instant(r, "at"), tuple(PricedResource(text(p, "name"), money(text(p, "usd_per_month")))
                                                 for p in rows(r, "resources")), text(r, "source"), r.get("builder_removed") is True)
         for r in rows(row, "inventories")],
        [_decode_reconciliation(r) for r in rows(row, 'reconciliations')],
        _decode_limit_events(row),
        instant(row, "price_refresh_at"), mapping(row["decision"]),
        instant(row, "charge_refresh_at") if "charge_refresh_at" in row else 0)
    for record in rows(row, 'compute_requests') if 'compute_requests' in row else ():
        resolution = mapping(record.get('resolution'))
        outcome = text(resolution, 'outcome')
        if outcome == 'unconfirmed':
            resolved = ComputeUnconfirmed()
        elif outcome == 'instance':
            resolved = ComputeInstanceConfirmed(instant(resolution, 'at'), text(resolution, 'instance_id'))
        elif outcome == 'absent':
            resolved = ComputeResourcesAbsent(instant(resolution, 'at'))
        else:
            raise LedgerUnavailable('unknown compute request outcome')
        request = ComputeRequest(instant(record, 'at'), text(record, 'stack'), text(record, 'region'),
                                 money(text(record, 'spot_max_usd_per_hour')), text(record, 'request_id'), resolved)
        if not isinstance(resolved, ComputeUnconfirmed) and resolved.at < request.at:
            raise LedgerUnavailable('compute reconciliation precedes its request')
        evidence.compute_requests.append(request)
    for record in rows(row, 'hana_compute') if 'hana_compute' in row else ():
        evidence.hana_compute.append(HanaComputeExposure(
            instant(record, 'at'), instant(record, 'expires'), instant(record, 'generation'),
            money(text(record, 'usd_per_hour')), _hana_exposure_state(record),
            text(record, 'instance_type') if 'instance_type' in record else '', region=text(record, 'region'),
            observed_active=record.get('observed_active') is True or 'accepted_at' in record))
    for record in rows(row, 'hana_storage') if 'hana_storage' in row else ():
        evidence.hana_storage.append(HanaStorageExposure(
            instant(record, 'at'), money(text(record, 'usd_per_month')), _hana_exposure_state(record)))
    for record in rows(row, 'hana_attempts') if 'hana_attempts' in row else ():
        evidence.hana_attempts.append(decode_attempt_charge(record))
    if len({r.key for r in evidence.hana_attempts}) != len(evidence.hana_attempts):
        raise LedgerUnavailable('Duplicate Hana attempt charge')
    if 'hana_lifecycle_fence' in row:
        fence = mapping(row['hana_lifecycle_fence'])
        evidence.hana_lifecycle_fence = HanaLifecycleFence(instant(fence, 'at'), instant(fence, 'generation'))
        if evidence.hana_lifecycle_fence.generation != max((r.generation for r in evidence.hana_compute), default=0):
            raise LedgerUnavailable('The Hana lifecycle fence has a different generation')
    for exposure in (*evidence.hana_compute, *evidence.hana_storage):
        if isinstance(exposure.state, HanaExposureClosed) and exposure.state.at < exposure.at:
            raise LedgerUnavailable('Hana exposure ends before it starts')
    if any(r.expires <= r.at or r.generation <= 0 for r in evidence.hana_compute):
        raise LedgerUnavailable('Hana permit evidence is invalid')
    if sum(isinstance(r.state, HanaExposureOpen) for r in evidence.hana_compute) > 1:
        raise LedgerUnavailable('Multiple Hana compute exposures are open')
    if sum(isinstance(r.state, HanaExposureOpen) for r in evidence.hana_storage) > 1:
        raise LedgerUnavailable('Multiple Hana storage exposures are open')
    if len({r.request_id for r in evidence.compute_requests}) != len(evidence.compute_requests):
        raise LedgerUnavailable('duplicate compute request identity')
    if sum(isinstance(r.resolution, ComputeUnconfirmed) for r in evidence.compute_requests) > 1:
        raise LedgerUnavailable('multiple unconfirmed compute requests')
    reservations: dict[str, tuple[str, GateReservation]] = {}
    for item in rows(row, 'gate_reservations') if 'gate_reservations' in row else ():
        attempt = text(item, 'attempt')
        # JSON values with different types can compare equal in Python.
        signature = repr(item) if reuse is not None else ''
        if reuse is not None:
            cached = reuse.reservations.get(attempt)
            if cached is not None and cached[0] == signature:
                evidence.gate_reservations.append(cached[1])
                reservations[attempt] = cached
                continue
        reservation = _decode_gate_reservation(item, attempt)
        evidence.gate_reservations.append(reservation)
        if reuse is not None:
            reservations[attempt] = (signature, reservation)
    if len({r.attempt for r in evidence.gate_reservations}) != len(evidence.gate_reservations):
        raise LedgerUnavailable('duplicate gate attempt')
    if 'gate_quota_refusals' in row:
        evidence.gate_quota_refusals = list(_decode_gate_quota_refusals(row))
    if 'gpu_closure_copies' in row:
        for item in rows(row, 'gpu_closure_copies'):
            reserved_at = instant(item, 'reserved_at')
            size = nonnegative_integer(item, 'size_bytes')
            copy_state = (GpuClosureCopyCompleted(instant(item, 'completed_at')) if 'completed_at' in item else
                          GpuClosureCopyPending(nonnegative_integer(item, 'bytes_at_risk') if 'bytes_at_risk' in item else size))
            route = (GpuClosureCopyRoute(text(item, 'origin_region'), text(item, 'destination_region'))
                     if 'origin_region' in item else GpuClosureCopyRouteUnknown())
            parts = tuple(GpuClosureCopyPartTransfer(instant(part, 'at'), nonnegative_integer(part, 'size_bytes'))
                          for part in rows(item, 'part_transfers')) if 'part_transfers' in item else ()
            copy = GpuClosureCopy(text(item, 'copy_id'),
                GateTrialBudget(text(item, 'trial_id'), money(text(item, 'limit_usd'))),
                text(item, 'bucket'), text(item, 'key'),
                GpuBundleTransfer(size, money(text(item, 'usd'))), reserved_at,
                daily_limit_scope(text(item, OUTSIDE_DAILY_LIMIT)) if OUTSIDE_DAILY_LIMIT in item else COUNTED_IN_DAILY_LIMIT,
                copy_state, route, parts)
            if isinstance(copy_state, GpuClosureCopyPending) and copy_state.bytes_at_risk > size:
                raise LedgerUnavailable('The GPU closure copy exceeds its reserved size')
            if isinstance(copy_state, GpuClosureCopyCompleted) and copy_state.at < reserved_at:
                raise LedgerUnavailable('The GPU closure copy completed before its reservation')
            expected_bytes = copy_state.bytes_at_risk if isinstance(copy_state, GpuClosureCopyPending) else size
            if parts and (sum(part.size_bytes for part in parts) != expected_bytes
                          or any(part.at < reserved_at or part.size_bytes <= 0 for part in parts)):
                raise LedgerUnavailable('The GPU closure copy has invalid part transfers')
            evidence.gpu_closure_copies.append(copy)
        copies = evidence.gpu_closure_copies
        if len({r.copy_id for r in copies}) != len(copies):
            raise LedgerUnavailable('duplicate GPU closure copy')
    if 'charge_read_failures' in row:
        evidence.charge_read_failures = [
            ChargeReadFailure(instant(item, 'at'), text(item, 'reason'), money(text(item, 'query_usd')),
                              money(str(item.get('request_fees_usd', '0'))))
            for item in rows(row, 'charge_read_failures')]
    if 'cost_explorer_probe_fees' in row:
        evidence.cost_explorer_probe_fees = [CostExplorerProbeFee(instant(item, 'at'), money(text(item, 'usd')))
                                             for item in rows(row, 'cost_explorer_probe_fees')]
    if 'cost_explorer_request_fees' in row:
        evidence.cost_explorer_request_fees = [CostExplorerRequestFee(instant(item, 'at'), money(text(item, 'usd')))
                                               for item in rows(row, 'cost_explorer_request_fees')]
    if 'charge_read_notice' in row:
        if row['charge_read_notice'] is not None:
            notice = mapping(row['charge_read_notice'])
            at = instant(notice, 'at')
            delivery = text(notice, 'delivery')
            if delivery == 'delivered':
                sent_to = text(notice, 'sent_to') if 'sent_to' in notice else ''
                count = instant(notice, 'consecutive_failures') if 'consecutive_failures' in notice else 2
                evidence.charge_read_notice = ChargeReadNoticeDelivered(at, sent_to, count)
            elif delivery in ('pending', 'expired'):
                count = instant(notice, 'consecutive_failures') if 'consecutive_failures' in notice else 0
                evidence.charge_read_notice = ChargeReadNoticePending(at, count)
            else:
                raise LedgerUnavailable('invalid charge read notice delivery state')
    else:
        # Keep the original key. Count the next scheduled failures.
        first = min((failure.at for failure in evidence.charge_read_failures
                     if failure.at > evidence.charge_refresh_at), default=None)
        if first is not None:
            evidence.charge_read_notice = ChargeReadNoticePending(first)
    if 'charge_read_limit_notices' in row:
        for notice in rows(row, 'charge_read_limit_notices'):
            at = instant(notice, 'at')
            day_start = at - at % 86400
            delivery = text(notice, 'delivery')
            if day_start in evidence.charge_read_limit_notices:
                raise LedgerUnavailable('duplicate Cost Explorer cap notice')
            if delivery == 'pending' and (limit := instant(notice, 'limit')) > 0:
                evidence.charge_read_limit_notices[day_start] = ChargeReadLimitPending(at, limit)
            elif delivery == 'delivered':
                evidence.charge_read_limit_notices[day_start] = ChargeReadNoticeDelivered(at)
            else:
                raise LedgerUnavailable('invalid Cost Explorer cap notice')
    evidence.cost_explorer_reads = _cost_explorer_read_times(row)
    for inventory in evidence.inventories:
        names = [resource.name for resource in inventory.resources]
        if not names and not inventory.builder_removed or len(set(names)) != len(names):
            raise LedgerUnavailable("expected distinct priced resources")
    states: dict[int, str] = {}
    for observation in evidence.observations:
        if observation.state == "unknown":
            continue
        if observation.at in states and states[observation.at] != observation.state:
            raise LedgerUnavailable("conflicting instance observations")
        states[observation.at] = observation.state
    prices: dict[int, Decimal] = {}
    for sample in evidence.prices:
        if sample.at in prices and prices[sample.at] != sample.usd_per_hour:
            raise LedgerUnavailable("conflicting price observations")
        prices[sample.at] = sample.usd_per_hour
    if any(reading.period_end <= reading.period_start or reading.period_end > reading.at
           for reading in evidence.reconciliations):
        raise LedgerUnavailable("invalid Cost Explorer period")
    if reuse is not None:
        reuse.observations = tuple(observations)
        reuse.reservations = reservations
    return evidence


_NO_BUNDLE_TRANSFER = NoGpuBundleTransfer()
_NO_TRIAL = NoGateTrial()
_UNKNOWN_OWNER = GateOwnerUnknown()
_UNPRICED_ALLOWANCE = GateAllowanceUnpriced()
_saved_money = lru_cache(maxsize=512)(money)


@lru_cache(maxsize=512)
def _saved_box_rate(amount: str, source: str) -> BoxRate:
    return BoxRate(_saved_money(amount), source)


@lru_cache(maxsize=512)
def _saved_day_rates(day: str, amount: str, source: str) -> tuple[tuple[str, BoxRate], ...]:
    return ((day, _saved_box_rate(amount, source)),)


def _decoded_day_rates(item: dict[str, object]) -> tuple[tuple[str, BoxRate], ...]:
    rates = rows(item, 'day_rates')
    if len(rates) == 1:
        rate = rates[0]
        return _saved_day_rates(text(rate, 'day'), text(rate, 'usd_per_hour'), text(rate, 'source'))
    return tuple((text(rate, 'day'), _saved_box_rate(text(rate, 'usd_per_hour'), text(rate, 'source'))) for rate in rates)


@lru_cache(maxsize=512)
def _saved_allowance(amount: str, source: str) -> GateAllowance:
    return GateAllowance(_saved_money(amount), source)


@lru_cache(maxsize=512)
def _booking_label(value: str) -> str:
    """Share common region, machine and mode names across history groups."""
    return value


def _decode_gate_reservation(item: dict[str, object], attempt: str) -> GateReservation:
    status = mapping(item['state'])
    kind = text(status, 'kind')
    if kind == 'pending':
        gate_state = GateLaunchPending()
    elif kind == 'running':
        gate_state = GateRunning(text(status, 'instance_id'))
    elif kind == 'absent':
        gate_state = GateAbsent(instant(status, 'at'))
    elif kind == 'terminated':
        additional = (tuple(text(row, 'id') for row in rows(status, 'additional_instances'))
                      if 'additional_instances' in status else ())
        gate_state = GateTerminated(instant(status, 'at'), text(status, 'instance_id'), additional)
    else:
        raise LedgerUnavailable('unknown gate reservation state')
    cleanup = GATE_CLEANUP_NOT_STARTED
    if 'cleanup' in item:
        saved = mapping(item['cleanup'])
        instances = tuple(text(instance, 'id') for instance in rows(saved, 'instances'))
        if not isinstance(gate_state, (GateRunning, GateLaunchPending)) or not instances:
            raise LedgerUnavailable('Invalid gate cleanup state')
        result_seen_at = instant(saved, 'result_seen_at') if 'result_seen_at' in saved else GATE_RESULT_NOT_RECEIVED
        cleanup = GateCleanupPending(GateCleanupTargets(text(saved, 'region'), instances), result_seen_at)
    transfer: GpuBundleTransfer | NoGpuBundleTransfer = _NO_BUNDLE_TRANSFER
    if 'gpu_bundle_transfer' in item:
        saved = mapping(item['gpu_bundle_transfer'])
        transfer = GpuBundleTransfer(nonnegative_integer(saved, 'size_bytes'), money(text(saved, 'usd')))
    return GateReservation(
        attempt, instant(item, 'at'), instant(item, 'expires'),
        _saved_money(text(item, 'usd_per_hour')), _saved_money(text(item, 'allowance_usd')), gate_state,
        _booking_label(str(item.get('instance_type', ''))),
        _saved_box_rate(str(item.get('applied_usd_per_hour', item['usd_per_hour'])),
                        str(item.get('rate_source', 'spot_max_usd_per_hour'))), _booking_label(str(item.get('region', ''))),
        _decoded_day_rates(item) if 'day_rates' in item else (),
        _saved_allowance(text(mapping(item['booked_allowance']), 'usd'),
                         text(mapping(item['booked_allowance']), 'source'))
        if item.get('booked_allowance') is not None else _UNPRICED_ALLOWANCE,
        GateWorkerOwner(instant(mapping(item['owner']), 'pid'), text(mapping(item['owner']), 'start'),
                        text(mapping(item['owner']), 'folder')) if item.get('owner') else _UNKNOWN_OWNER,
        _booking_label(str(item.get('mode', ''))),
        GateTrialBudget(text(mapping(item['trial']), 'trial_id'), _saved_money(text(mapping(item['trial']), 'limit_usd')))
        if item.get('trial') else _NO_TRIAL, int(str(item.get('root_gib', 0))),
        text(item, 'placement_claim') if 'placement_claim' in item else '', cleanup,
        daily_limit_scope(text(item, OUTSIDE_DAILY_LIMIT)) if OUTSIDE_DAILY_LIMIT in item else COUNTED_IN_DAILY_LIMIT,
        transfer,
        running_started_at=instant(item, 'running_started_at') if 'running_started_at' in item else None,
        termination_observed_at=instant(item, 'termination_observed_at') if 'termination_observed_at' in item else None,
        termination_reason_code=text(item, 'termination_reason_code') if 'termination_reason_code' in item else '',
        instance_last_seen_at=instant(item, 'instance_last_seen_at') if 'instance_last_seen_at' in item else None,
        guest_boot_at=instant(item, 'guest_boot_at') if 'guest_boot_at' in item else None,
        billing_stopped_at=instant(item, 'billing_stopped_at') if 'billing_stopped_at' in item else None,
        spot_interruption_observed_at=(instant(item, 'spot_interruption_observed_at')
                                       if 'spot_interruption_observed_at' in item else None),
        client_token=text(item, 'client_token') if 'client_token' in item else '')


def _hana_exposure_state(record: dict[str, object]) -> HanaExposureOpen | HanaExposureClosed:
    state = mapping(record.get('state'))
    if state.get('kind') == 'open':
        return HanaExposureOpen()
    if state.get('kind') == 'closed':
        return HanaExposureClosed(instant(state, 'at'))
    raise LedgerUnavailable('Hana exposure state is missing or invalid')


def _hana_state_record(state: HanaExposureOpen | HanaExposureClosed) -> dict[str, object]:
    return {'kind': 'open'} if isinstance(state, HanaExposureOpen) else {'kind': 'closed', 'at': state.at}


def _decode_gate_quota_refusals(document: dict[str, object]) -> tuple[GateQuotaRefusal, ...]:
    return tuple(GateQuotaRefusal(SpotQuotaPool(text(row, 'region'), SpotQuotaClass(text(row, 'quota_class'))),
                                  instant(row, 'live_vcpus_at_refusal'), instant(row, 'at'))
                 for row in rows(document, 'gate_quota_refusals') if 'at' in row)


def _encode_gate_quota_refusals(refusals: Sequence[GateQuotaRefusal]) -> list[dict[str, object]]:
    return [{'region': row.pool.region, 'quota_class': row.pool.quota_class.value,
             'live_vcpus_at_refusal': row.live_vcpus_at_refusal, 'at': row.at} for row in refusals]


def _encode(state: LedgerEvidence) -> dict[str, object]:
    notice = state.charge_read_notice
    return {
        "version": LEDGER_VERSION,
        **({'hana_lifecycle_fence': {'at': state.hana_lifecycle_fence.at,
                                    'generation': state.hana_lifecycle_fence.generation}}
           if isinstance(state.hana_lifecycle_fence, HanaLifecycleFence) else {}),
        'hana_compute': [
            {'at': r.at, 'expires': r.expires, 'generation': r.generation,
             'usd_per_hour': str(r.usd_per_hour), 'state': _hana_state_record(r.state),
             'region': r.region,
             **({'observed_active': True} if r.observed_active else {}),
             **({'instance_type': r.instance_type} if r.instance_type else {})} for r in state.hana_compute],
        'hana_attempts': [encode_attempt_charge(r) for r in state.hana_attempts],
        'hana_storage': [
            {'at': r.at, 'usd_per_month': str(r.usd_per_month), 'state': _hana_state_record(r.state)}
            for r in state.hana_storage],
        "observations": [{"at": r.at, "state": r.state, "source": r.source} for r in state.observations],
        "prices": [{"at": r.at, "usd_per_hour": str(r.usd_per_hour), "source": r.source} for r in state.prices],
        "inventories": [{"at": r.at, "source": r.source,
                         "resources": [{"name": p.name, "usd_per_month": str(p.usd_per_month)} for p in r.resources],
                         **({"builder_removed": True} if r.builder_removed else {})}
                        for r in state.inventories],
        "reconciliations": [{"at": r.at, "period_start": r.period_start, "period_end": r.period_end,
                             "usd": str(r.usd), "source": r.source, "query_usd": str(r.query_usd),
                             **({"request_fees_usd": str(r.request_fees_usd)} if r.request_fees_usd else {}),
                             **({"billed_request_usd": str(r.billed_request_usd)}
                                if isinstance(r, _ReconciliationWithBilledRequests) else {}),
                             "established_days": [{"day": d.day, "usd": str(d.usd)} for d in r.established_days]}
                            for r in state.reconciliations],
        "events": [{"event_id": r.event_id, "at": r.at, "period": r.period, "estimate_usd": str(r.estimate_usd),
                    "limit_usd": str(r.limit_usd), "recipient": r.recipient, "timeout_s": r.timeout_s,
                    "delivery": "delivered" if r.delivery is DeliveryState.EXPIRED else r.delivery.value,
                    **({"expired": True} if r.delivery is DeliveryState.EXPIRED else {}),
                    "retry_after": r.retry_after,
                    "owner": r.owner.token if isinstance(r.owner, DeliveryOwner) else ""} for r in state.events],
        "price_refresh_at": state.price_refresh_at, "decision": state.decision,
        "charge_refresh_at": state.charge_refresh_at,
        **({'gpu_closure_copies': [
            {'copy_id': r.copy_id, 'trial_id': r.trial.trial_id, 'limit_usd': str(r.trial.limit_usd),
             'bucket': r.bucket, 'key': r.key, 'size_bytes': r.transfer.size_bytes, 'usd': str(r.transfer.usd),
             'reserved_at': r.reserved_at,
             **({'completed_at': r.state.at} if isinstance(r.state, GpuClosureCopyCompleted)
                else {'bytes_at_risk': r.state.bytes_at_risk}),
             **({'origin_region': r.route.origin, 'destination_region': r.route.destination}
                if isinstance(r.route, GpuClosureCopyRoute) else {}),
             **({'part_transfers': [asdict(part) for part in r.part_transfers]} if r.part_transfers else {}),
             **({OUTSIDE_DAILY_LIMIT: r.daily_limit.words} if isinstance(r.daily_limit, OutsideDailyLimit) else {})}
            for r in state.gpu_closure_copies]} if state.gpu_closure_copies else {}),
        **({'gate_quota_refusals': _encode_gate_quota_refusals(state.gate_quota_refusals)}
           if state.gate_quota_refusals else {}),
        **({'charge_read_failures': [{'at': row.at, 'reason': row.reason, 'query_usd': str(row.query_usd),
                                     **({'request_fees_usd': str(row.request_fees_usd)} if row.request_fees_usd else {})}
                                     for row in state.charge_read_failures]}
           if state.charge_read_failures else {}),
        **({'cost_explorer_probe_fees': [{'at': row.at, 'usd': str(row.usd)} for row in state.cost_explorer_probe_fees]}
           if state.cost_explorer_probe_fees else {}),
        **({'cost_explorer_request_fees': [{'at': row.at, 'usd': str(row.usd)} for row in state.cost_explorer_request_fees]}
           if state.cost_explorer_request_fees else {}),
        **({'charge_read_notice': None if isinstance(notice, NoChargeReadNotice) else {
            'at': notice.at, 'delivery': 'pending' if isinstance(notice, ChargeReadNoticePending) else 'delivered',
            'consecutive_failures': notice.consecutive_failures,
            **({'sent_to': notice.sent_to} if isinstance(notice, ChargeReadNoticeDelivered) and notice.sent_to else {})}}
           if state.charge_read_failures else {}),
        **({'charge_read_limit_notices': [
            {'at': cap.at, 'delivery': 'pending', 'limit': cap.limit} if isinstance(cap, ChargeReadLimitPending)
            else {'at': cap.at, 'delivery': 'delivered'} for cap in state.charge_read_limit_notices.values()]}
           if state.charge_read_limit_notices else {}),
        **({'cost_explorer_reads': list(state.cost_explorer_reads)} if state.cost_explorer_reads else {}),
        'gate_reservations': [_encode_gate_reservation(row) for row in state.gate_reservations],
        "compute_requests": [
            {'at': r.at, 'stack': r.stack, 'region': r.region, 'spot_max_usd_per_hour': str(r.spot_max_usd_per_hour),
             'request_id': r.request_id,
             'resolution': {'outcome': 'unconfirmed'} if isinstance(r.resolution, ComputeUnconfirmed) else
             {'outcome': 'instance', 'at': r.resolution.at, 'instance_id': r.resolution.instance_id}
             if isinstance(r.resolution, ComputeInstanceConfirmed) else {'outcome': 'absent', 'at': r.resolution.at}}
            for r in state.compute_requests],
    }


def _encode_gate_reservation(r: GateReservation) -> dict[str, object]:
    return {
        'attempt': r.attempt, 'at': r.at, 'expires': r.expires, 'usd_per_hour': str(r.usd_per_hour),
        'allowance_usd': str(r.allowance_usd), 'instance_type': r.instance_type, 'region': r.region,
        'mode': r.mode, 'root_gib': r.root_gib,
        **({'running_started_at': r.running_started_at} if r.running_started_at is not None else {}),
        **({'termination_observed_at': r.termination_observed_at} if r.termination_observed_at is not None else {}),
        **({'termination_reason_code': r.termination_reason_code} if r.termination_reason_code else {}),
        **({'instance_last_seen_at': r.instance_last_seen_at} if r.instance_last_seen_at is not None else {}),
        **({'guest_boot_at': r.guest_boot_at} if r.guest_boot_at is not None else {}),
        **({'billing_stopped_at': r.billing_stopped_at} if r.billing_stopped_at is not None else {}),
        **({'spot_interruption_observed_at': r.spot_interruption_observed_at}
           if r.spot_interruption_observed_at is not None else {}),
        **({'gpu_bundle_transfer': {'size_bytes': r.gpu_bundle_transfer.size_bytes, 'usd': str(r.gpu_bundle_transfer.usd)}}
           if isinstance(r.gpu_bundle_transfer, GpuBundleTransfer) else {}),
        **({'placement_claim': r.placement_claim} if r.placement_claim else {}),
        **({'client_token': r.client_token} if r.client_token else {}),
        **({OUTSIDE_DAILY_LIMIT: r.daily_limit.words} if isinstance(r.daily_limit, OutsideDailyLimit) else {}),
        **({'cleanup': {
            'region': r.cleanup.targets.region,
            'instances': [{'id': value} for value in r.cleanup.targets.instances],
            **({'result_seen_at': r.cleanup.result_seen_at} if isinstance(r.cleanup.result_seen_at, int) else {})}}
           if isinstance(r.cleanup, GateCleanupPending) else {}),
        'trial': {'trial_id': r.trial.trial_id, 'limit_usd': str(r.trial.limit_usd)}
                 if isinstance(r.trial, GateTrialBudget) else None,
        'owner': {'pid': r.owner.pid, 'start': r.owner.start, 'folder': r.owner.folder}
                 if isinstance(r.owner, GateWorkerOwner) else None,
        'booked_allowance': {'usd': str(r.booked_allowance.usd), 'source': r.booked_allowance.source}
                            if isinstance(r.booked_allowance, GateAllowance) else None,
        'day_rates': [{'day': day, 'usd_per_hour': str(rate.usd_per_hour), 'source': rate.source}
                      for day, rate in r.day_rates],
        'applied_usd_per_hour': str(r.rate.usd_per_hour), 'rate_source': r.rate.source, 'state':
        {'kind': 'pending'} if isinstance(r.state, GateLaunchPending) else
        {'kind': 'running', 'instance_id': r.state.instance_id} if isinstance(r.state, GateRunning) else
        {'kind': 'absent', 'at': r.state.at} if isinstance(r.state, GateAbsent) else
        {'kind': 'terminated', 'at': r.state.at, 'instance_id': r.state.instance_id,
         **({'additional_instances': [{'id': value} for value in r.state.additional_instances]}
            if r.state.additional_instances else {})}
    }


def period_bounds(day: date, zone: ZoneInfo) -> tuple[int, int]:
    first = datetime.combine(day, day_time(), zone)
    return int(first.timestamp()), int((first + timedelta(days=1)).timestamp())


def charge_period_day(now: int) -> date:
    return datetime.fromtimestamp(now, ZoneInfo('UTC')).date() - timedelta(days=1)


def _days(start: int, end: int, zone: ZoneInfo) -> Iterator[tuple[int, int]]:
    utc = zone.key == 'UTC'
    while start < end:
        if utc:
            boundary = start - start % 86400 + 86400
        else:
            _, boundary = period_bounds(datetime.fromtimestamp(start, zone).date(), zone)
        stop = min(end, boundary)
        yield start, stop
        start = stop


@lru_cache(maxsize=128)
def _utc_day(number: int) -> str:
    return datetime.fromtimestamp(number * 86400, UTC).date().isoformat()


def _month_seconds(at: int, zone: ZoneInfo) -> int:
    current = datetime.fromtimestamp(at, zone)
    first = current.replace(day=1, hour=0, minute=0, second=0, microsecond=0)
    following = (first.replace(day=28) + timedelta(days=4)).replace(day=1)
    return int(following.timestamp()) - int(first.timestamp())


def _month_bounds(day: date, zone: ZoneInfo) -> tuple[int, int]:
    start, _ = period_bounds(day.replace(day=1), zone)
    return start, start + _month_seconds(start, zone)


def _overlap(charge: ChargedInterval, start: int, end: int) -> Decimal:
    if charge.start == charge.end:
        return charge.usd if start <= charge.start < end else Decimal(0)
    seconds = max(0, min(end, charge.end) - max(start, charge.start))
    return charge.usd * Decimal(seconds) / Decimal(charge.end - charge.start)


def _charge_window(state: LedgerEvidence, now: int, window_start: int
                   ) -> tuple[int, list[CostReconciliation]]:
    # Include the complete periods needed by overlapping reconciliations.
    for reading in sorted(state.reconciliations, key=lambda r: r.period_end, reverse=True):
        if reading.period_end > window_start and reading.period_start < now:
            window_start = min(window_start, reading.period_start)
    return window_start, [r for r in state.reconciliations if r.period_end > window_start and r.period_start < now]


_COST_EXPLORER_REQUEST_SOURCE = 'Cost Explorer request'


def _explorer_charges(state: LedgerEvidence, window_start: int, pricing_end: int,
                      readings: Sequence[CostReconciliation]) -> Iterator[ChargedInterval]:
    if state.charge_refresh_at:
        for reading in readings:
            legacy_fee = reading.query_usd - reading.request_fees_usd
            yield ChargedInterval(reading.period_start, reading.period_start, legacy_fee,
                                  "confirmed Cost Explorer read", "explorer")
    for failure in state.charge_read_failures:
        legacy_fee = failure.query_usd - failure.request_fees_usd
        if legacy_fee:
            yield ChargedInterval(failure.at, failure.at, legacy_fee, "failed Cost Explorer read", "explorer")
    for probe in state.cost_explorer_probe_fees:
        yield ChargedInterval(probe.at, probe.at, probe.usd, "Cost Explorer setup probe", "explorer")
    for request in state.cost_explorer_request_fees:
        if request.usd and window_start <= request.at <= pricing_end:
            yield ChargedInterval(request.at, request.at, request.usd, _COST_EXPLORER_REQUEST_SOURCE, "explorer")


def _charges(state: LedgerEvidence, settings: SpendingSettings, now: int, *,
             current_window: bool = False, require_fresh: bool = True,
             window: date | None = None, pricing_end: int | None = None) -> CostEstimate:
    if type(now) is not int or now < 0:
        raise LedgerUnavailable("decision time must use nonnegative integer seconds")
    pricing_end = now if pricing_end is None else pricing_end
    if not state.inventories:
        raise LedgerUnavailable("a priced resource inventory is required before spending")
    inventories = sorted(state.inventories, key=lambda item: item.at)
    observations = state.builder_observations()
    prices = sorted(state.prices, key=lambda item: item.at)
    if any(r.at > pricing_end for r in (*inventories, *observations, *prices)) or (require_fresh and any(
            r.at > now for r in state.reconciliations)):
        raise LedgerUnavailable("cost evidence is from the future")
    if (require_fresh and observations and observations[-1].state != "terminated"
            and now - observations[-1].at > settings.observation_max_age_seconds):
        raise LedgerUnavailable("instance state evidence is stale")
    local = datetime.fromtimestamp(now, settings.accounting_zone)
    month_start = int(local.replace(day=1, hour=0, minute=0, second=0, microsecond=0).timestamp())
    window_start = period_bounds(window, settings.accounting_zone)[0] if window is not None else month_start if current_window else 0
    requested_start = window_start
    window_start, relevant_readings = _charge_window(state, now, window_start)
    intervals: list[ChargedInterval] = []
    inventory_index = max(0, bisect_right(inventories, window_start, key=lambda r: r.at) - 1)
    for index in range(inventory_index, len(inventories)):
        inventory = inventories[index]
        end = inventories[index + 1].at if index + 1 < len(inventories) else pricing_end
        monthly = max(Decimal(0) if inventory.builder_removed else settings.fixed_usd_per_month,
                      sum((p.usd_per_month for p in inventory.resources), Decimal(0)))
        for start, stop in _days(max(inventory.at, window_start), end, settings.accounting_zone):
            intervals.append(ChargedInterval(start, stop, monthly * Decimal(stop - start)
                                             / Decimal(_month_seconds(start, settings.accounting_zone)), inventory.source, "fixed"))

    def fallback(start: int, end: int) -> None:
        for left, right in _days(max(start, window_start), end, settings.accounting_zone):
            intervals.append(ChargedInterval(left, right, settings.fallback_usd_per_hour * Decimal(right - left)
                                             / Decimal(3600), "unobserved instance time at configured fallback", "instance"))

    observation_index = max(0, bisect_right(observations, window_start, key=lambda r: r.at) - 1)
    for index in range(observation_index, len(observations)):
        observation = observations[index]
        end = observations[index + 1].at if index + 1 < len(observations) else pricing_end
        if end <= window_start:
            continue
        confirmed_end = min(end, observation.at + settings.observation_max_age_seconds)
        if observation.state != "terminated":
            fallback(confirmed_end, end)
        if observation.state not in ("running", "pending", "stopping"):
            continue
        begin = max(observation.at, window_start)
        if begin >= confirmed_end:
            continue
        first_price = max(0, bisect_right(prices, begin, key=lambda p: p.at) - 1)
        last_price = bisect_left(prices, confirmed_end, key=lambda p: p.at)
        applicable_prices = prices[first_price:last_price]
        cuts = sorted({begin, confirmed_end, *(p.at for p in applicable_prices if begin < p.at < confirmed_end),
                       *(p.at + settings.price_max_age_seconds for p in applicable_prices
                         if begin < p.at + settings.price_max_age_seconds < confirmed_end)})
        for start, stop in zip(cuts, cuts[1:]):
            price_index = bisect_right(prices, start, key=lambda p: p.at) - 1
            if price_index >= 0 and start - prices[price_index].at < settings.price_max_age_seconds:
                price, source = prices[price_index].usd_per_hour, prices[price_index].source
            else:
                price, source = settings.fallback_usd_per_hour, "configured fallback_usd_per_hour"
            for left, right in _days(start, stop, settings.accounting_zone):
                intervals.append(ChargedInterval(left, right, price * Decimal(right - left) / Decimal(3600),
                                                 source, "instance", right - left))
    if observations and inventories[0].at < observations[0].at:
        fallback(inventories[0].at, observations[0].at)
    for request in state.compute_requests:
        if request.at > pricing_end:
            raise LedgerUnavailable('compute request evidence is from the future')
        start = max(request.at, window_start)
        end = request.run_exposure().priced_end(pricing_end, open_until=pricing_end)
        if start >= end:
            continue
        rate = max(settings.fallback_usd_per_hour, request.spot_max_usd_per_hour)
        for left, right in _days(start, end, settings.accounting_zone):
            intervals.append(ChargedInterval(left, right, rate * Decimal(right - left)
                                             / Decimal(3600), 'unconfirmed compute request', 'instance'))
    for charge in gate_compute_intervals(state, pricing_end, settings.box_minimum_seconds):
        if charge.start == charge.end:
            if charge.start >= window_start:
                intervals.append(charge)
        else:
            for left, right in _days(max(charge.start, window_start), charge.end, settings.accounting_zone):
                usd = _overlap(charge, left, right)
                intervals.append(charge if left == charge.start and right == charge.end and usd == charge.usd
                                 else replace(charge, start=left, end=right, usd=usd))
    for reservation in state.gate_reservations:
        if isinstance(reservation.state, GateAbsent):
            continue
        if window_start <= reservation.at < pricing_end:
            allowance = gate_allowance(reservation)
            intervals.append(ChargedInterval(reservation.at, reservation.at, allowance.usd,
                                             'gate storage and transfer:' + reservation.attempt + ' (' + allowance.source + ')', 'fixed'))
    for charge in hana_intervals(state, pricing_end, settings.box_minimum_seconds):
        if charge.start == charge.end:
            if charge.start >= window_start:
                intervals.append(charge)
        else:
            for left, right in _days(max(charge.start, window_start), charge.end, settings.accounting_zone):
                intervals.append(replace(charge, start=left, end=right, usd=_overlap(charge, left, right)))
    intervals.extend(charge for row in state.gpu_closure_copies for charge in row.charge(pricing_end, reserve=False)
                     if charge.start >= window_start)
    intervals.extend(_explorer_charges(state, window_start, pricing_end, relevant_readings))
    utc_days: dict[int, list[ChargedInterval]] = defaultdict(list)
    group_days = settings.accounting_zone.key == 'UTC' and len(relevant_readings) > 1
    if group_days:
        for charge in intervals:
            utc_days[charge.start // 86400].append(charge)

    def period_rows(start: int, end: int) -> Sequence[ChargedInterval]:
        if group_days and start // 86400 == (end - 1) // 86400:
            return utc_days.get(start // 86400, ())
        return intervals

    established_reconciliations: list[CostReconciliation] = []
    for reading in relevant_readings:
        if reading.period_end <= reading.period_start:
            raise LedgerUnavailable("invalid Cost Explorer period")
        in_period = period_rows(reading.period_start, reading.period_end)
        estimated = period_cost((r for r in in_period if r.kind != 'explorer'), reading.period_start, reading.period_end)
        extra = max(Decimal(0), reading.usd - estimated)
        covered = (_covered_request_usd(reading.billed_request_usd, in_period, reading.period_start, reading.period_end)
                   if isinstance(reading, _ReconciliationWithBilledRequests) else Decimal(0))
        established_days: list[EstablishedDayCost] = []
        previous = {d.day: d.usd for d in reading.established_days}
        for start, end in _days(reading.period_start, reading.period_end, settings.accounting_zone):
            day = datetime.fromtimestamp(start, settings.accounting_zone).date().isoformat()
            base = period_cost((r for r in period_rows(start, end) if r.kind != 'explorer'), start, end)
            seconds = Decimal(end - start)
            duration = Decimal(reading.period_end - reading.period_start)
            computed = base + extra * seconds / duration
            established = max(computed, previous.get(day, Decimal(0)))
            established_days.append(EstablishedDayCost(day, established))
            # Keep the gross floor. The request intervals already carry the covered fee.
            adjustment = max(Decimal(0), established - base - covered * seconds / duration)
            charge = ChargedInterval(start, end, adjustment, reading.source, 'reconciliation')
            intervals.append(charge)
            if group_days:
                utc_days[start // 86400].append(charge)
        established_reconciliations.append(replace(reading, established_days=tuple(established_days)))
    if window is not None or pricing_end > now:
        intervals = [replace(r, start=max(r.start, requested_start), end=min(r.end, now),
                             usd=_overlap(r, requested_start, now),
                             confirmed_uptime_s=max(0, min(now, r.end) - max(requested_start, r.start))
                             if r.confirmed_uptime_s else 0) for r in intervals
                     if (r.end > requested_start or r.start == r.end >= requested_start) and r.start < now]
    day, month = local.date().isoformat(), local.strftime("%Y-%m")
    if settings.accounting_zone.key == 'UTC':
        today = now // 86400
        _, month_end = _month_bounds(local.date(), settings.accounting_zone)
        daily = sum((r.usd for r in intervals if r.start // 86400 == today), Decimal(0))
        monthly_total = sum((r.usd for r in intervals if month_start <= r.start < month_end), Decimal(0))
    else:
        daily = sum((r.usd for r in intervals
                     if datetime.fromtimestamp(r.start, settings.accounting_zone).date().isoformat() == day), Decimal(0))
        monthly_total = sum((r.usd for r in intervals
                             if datetime.fromtimestamp(r.start, settings.accounting_zone).strftime('%Y-%m') == month), Decimal(0))
    return CostEstimate(now, DailyTotal(day, daily), MonthlyTotal(month, monthly_total), tuple(intervals),
                        inventories[-1].at, observations[-1].at if observations else 0, tuple(established_reconciliations))


def costs_from_evidence(state: LedgerEvidence, settings: SpendingSettings, now: int, *,
                        current_window: bool = True, window: date | None = None) -> CostEstimate:
    """Calculate report costs without publishing a decision or requiring fresh admission evidence."""
    reconciliations = [r for r in state.reconciliations if r.period_start < now]
    # Price complete reconciliation periods before restricting costs to the report window.
    pricing_end = max(now, max((r.period_end for r in reconciliations), default=now))
    snapshot = LedgerEvidence(
        [r for r in state.observations if r.at <= pricing_end], [r for r in state.prices if r.at <= pricing_end],
        [r for r in state.inventories if r.at <= pricing_end], reconciliations,
        charge_refresh_at=state.charge_refresh_at,
        compute_requests=[r for r in state.compute_requests if r.at <= pricing_end],
        gate_reservations=[r for r in state.gate_reservations if r.at <= pricing_end],
        hana_compute=[r for r in state.hana_compute if r.at <= pricing_end],
        hana_storage=[r for r in state.hana_storage if r.at <= pricing_end],
        unstarted_hana_generations=state.unstarted_hana_generations,
        gpu_closure_copies=state.gpu_closure_copies,
        charge_read_failures=[r for r in state.charge_read_failures if r.at <= pricing_end],
        cost_explorer_probe_fees=[r for r in state.cost_explorer_probe_fees if r.at <= pricing_end],
        cost_explorer_request_fees=state.cost_explorer_request_fees)
    return _charges(snapshot, settings, now, current_window=current_window, require_fresh=False,
                    window=window, pricing_end=pricing_end)


def period_cost(intervals: Sequence[ChargedInterval] | Iterator[ChargedInterval], start: int, end: int) -> Decimal:
    """Return the sum of charges inside the requested period."""
    # A charge outside the period adds zero, so the integer test skips its Decimal arithmetic.
    return sum((_overlap(charge, start, end) for charge in intervals
                if charge.start < end and (charge.end > start or charge.start == charge.end >= start)), Decimal(0))


def _covered_request_usd(billed_usd: Decimal, intervals: Sequence[ChargedInterval], start: int, end: int) -> Decimal:
    if not billed_usd:
        return Decimal(0)
    saved_usd = period_cost((row for row in intervals if row.kind == 'explorer'
                             and row.source == _COST_EXPLORER_REQUEST_SOURCE), start, end)
    return min(billed_usd, saved_usd)


def _complete_day_adjustments(complete_days: Sequence[CompleteDayAmount], intervals: Sequence[ChargedInterval],
                              gate_reservations: Sequence[GateReservation], start: int,
                              end: int) -> tuple[tuple[int, Decimal], ...]:
    covered = tuple(day for day in complete_days if start <= day.start and day.end <= end)
    if not covered:
        return ()
    open_gates = tuple(row for row in gate_reservations if gate_is_open(row))
    preserved = {'gate storage and transfer:' + row.attempt + ' (' + gate_allowance(row).source + ')'
                 for row in open_gates}
    preserved.update(gate_charge_source(row.attempt) for row in open_gates)
    usage = tuple(row for row in intervals if row.kind != 'explorer' and row.source not in preserved)
    return tuple((day.start, day.usd - period_cost(usage, day.start, day.end)
                  - (_covered_request_usd(day.billed_request_usd, intervals, day.start, day.end)
                     if isinstance(day, _CompleteDayWithBilledRequests) else Decimal(0))) for day in covered)


def complete_day_adjustment(complete_days: Sequence[CompleteDayAmount], intervals: Sequence[ChargedInterval],
                            gate_reservations: Sequence[GateReservation], start: int, end: int) -> Decimal:
    """Replace old usage with the AWS amount for each complete UTC day in the window."""
    adjustments = _complete_day_adjustments(complete_days, intervals, gate_reservations, start, end)
    return sum((usd for _, usd in adjustments), Decimal(0))


def read_charge(path: Path) -> ChargeRead:
    return _decode_charge(cast(object, json.loads(path.read_text())))


def _decode_charge(record: object) -> ChargeRead:
    row = mapping(record)
    reading = ChargeRead(text(row, 'day'), instant(row, 'at'), instant(row, 'period_start'),
                         instant(row, 'period_end'), conf.decimal(text(row, 'actual_usd')),
                         money(text(row, 'estimated_usd')), money(text(row, 'query_usd')),
                         tuple(UsageTypeCost(text(item, 'usage_type'), conf.decimal(text(item, 'usd')),
                                             conf.decimal(str(item.get('quantity', '0'))), str(item.get('unit', '')))
                               for item in rows(row, 'usage_types')) if 'usage_types' in row else (),
                         row.get('provisional', True) is True, row.get('excludes_credits') is True,
                         request_fees_usd=money(str(row.get('request_fees_usd', '0'))))
    if reading.period_end <= reading.period_start or reading.period_end > reading.at:
        raise LedgerUnavailable('invalid charge reconciliation')
    return reading


def unique_charge_fields(pairs: list[tuple[str, object]]) -> dict[str, object]:
    fields: dict[str, object] = {}
    for key, value in pairs:
        if key in fields:
            raise LedgerUnavailable('duplicate charge field')
        fields[key] = value
    return fields


@dataclass(frozen=True)
class _ChargeAmountRead:
    at: int
    actual_usd: Decimal


@dataclass(frozen=True)
class _ChargeReadHistory:
    latest: ChargeRead
    amounts: tuple[_ChargeAmountRead, ...]


@dataclass(frozen=True)
class ChargeNotSettled:
    """No sequence of reads has established a settled amount."""


@dataclass(frozen=True)
class SettledChargeUnchanged:
    settled_usd: Decimal


@dataclass(frozen=True)
class SettledChargeChanged:
    settled_usd: Decimal
    newest_usd: Decimal

    @property
    def difference_usd(self) -> Decimal:
        return self.newest_usd - self.settled_usd

    def display_line(self, day: str) -> str:
        return (f'{day} changed from USD {self.settled_usd:.2f} to USD {self.newest_usd:.2f}'
                + f' ({self.difference_usd:+.2f}).')


ChargeSettlement = ChargeNotSettled | SettledChargeUnchanged | SettledChargeChanged


@dataclass(frozen=True)
class WatchedChargeDay:
    day: str
    checked_at: int
    settlement: ChargeSettlement


@dataclass(frozen=True)
class _UnsentSettledChange:
    day: str
    change: SettledChargeChanged


def _first_settled_read(history: _ChargeReadHistory, settings: SpendingSettings) -> _ChargeAmountRead | ChargeNotSettled:
    """Find the first read that completes a sequence of equal counted amounts."""
    amount = history.latest.actual_usd
    count = 0
    next_at = history.latest.period_end
    for read in history.amounts:
        if read.at < history.latest.period_end:
            continue
        if read.actual_usd != amount:
            amount = read.actual_usd
            count = 0
            next_at = read.at
        if read.at >= next_at:
            count += 1
            if count == settings.cost_explorer_unchanged_reads:
                return read
            next_at = read.at + settings.cost_explorer_interval_seconds
    return ChargeNotSettled()


def _charge_settlement(history: _ChargeReadHistory, settings: SpendingSettings) -> ChargeSettlement:
    """Compare the newest amount with the first settled amount."""
    settled = _first_settled_read(history, settings)
    if isinstance(settled, ChargeNotSettled):
        return settled
    if history.latest.actual_usd == settled.actual_usd:
        return SettledChargeUnchanged(settled.actual_usd)
    return SettledChargeChanged(settled.actual_usd, history.latest.actual_usd)


def _decode_charge_history(record: dict[str, object], latest: ChargeRead) -> _ChargeReadHistory:
    last = _ChargeAmountRead(latest.at, latest.actual_usd)
    amounts = tuple(_ChargeAmountRead(instant(item, 'at'), conf.decimal(text(item, 'actual_usd')))
                    for item in rows(record, 'amount_reads')) if 'amount_reads' in record else (last,)
    if not amounts or amounts[-1] != last or any(a.at >= b.at for a, b in zip(amounts, amounts[1:])):
        raise LedgerUnavailable('invalid charge amount history')
    return _ChargeReadHistory(latest, amounts)


def read_strict_charge(path: Path) -> ChargeRead:
    return _decode_charge(_strict_charge_record(path.read_text()))


def _strict_charge_record(document: str) -> dict[str, object]:
    return mapping(cast(object, json.loads(document, object_pairs_hook=unique_charge_fields)))


def matches_utc_charge_day(name: str, reading: ChargeRead, day: date) -> bool:
    """Check that the file name, label and bounds match the full UTC day."""
    label = day.isoformat()
    return (name == label + '.json' and reading.day == label
            and (reading.period_start, reading.period_end) == period_bounds(day, ZoneInfo('UTC')))


def _utc_account_bill_reads(readings: Iterable[tuple[str, _ChargeReadHistory]], now: int) -> Iterator[_ChargeReadHistory]:
    for name, history in readings:
        reading = history.latest
        try:
            matches = matches_utc_charge_day(name, reading, date.fromisoformat(reading.day))
        except (OSError, ValueError, ArithmeticError):
            continue
        if matches and reading.at <= now and reading.account_bill:
            yield history


def _bill_day_reads(readings: Iterable[tuple[str, _ChargeReadHistory]], now: int) -> Iterator[_ChargeReadHistory]:
    return (history for history in _utc_account_bill_reads(readings, now)
            if history.latest.actual_usd >= Decimal('.01'))


def _bill_is_complete(history: _ChargeReadHistory, settings: SpendingSettings, now: int) -> bool:
    reading = history.latest
    first = charge_period_day(now) - timedelta(days=settings.cost_explorer_lookback_days - 1)
    if date.fromisoformat(reading.day) < first:
        return True
    count = settings.cost_explorer_unchanged_reads
    next_at = reading.at
    for amount in reversed(history.amounts):
        if amount.at < reading.period_end or amount.actual_usd != reading.actual_usd:
            break
        if amount.at <= next_at:
            count -= 1
            if count == 0:
                return True
            next_at = amount.at - settings.cost_explorer_interval_seconds
    return False


def _complete_day_amounts(readings: Iterable[tuple[str, _ChargeReadHistory]], settings: SpendingSettings,
                          now: int) -> tuple[CompleteDayAmount, ...]:
    return tuple(_complete_day_amount(history.latest)
                 for history in _bill_day_reads(readings, now) if _bill_is_complete(history, settings, now))


def charge_record(reading: ChargeRead) -> dict[str, object]:
    return {'day': reading.day, 'at': reading.at, 'period_start': reading.period_start,
            'period_end': reading.period_end, 'actual_usd': str(reading.actual_usd),
            'estimated_usd': str(reading.estimated_usd), 'query_usd': str(reading.query_usd),
            **({'request_fees_usd': str(reading.request_fees_usd)} if reading.request_fees_usd else {}),
            **({'usage_types': [{'usage_type': item.usage_type, 'usd': str(item.usd),
                                'quantity': str(item.quantity), 'unit': item.unit} for item in reading.usage_types],
                'provisional': reading.provisional, 'excludes_credits': True} if reading.account_bill else {})}


def _save_charge_read(path: Path, reading: ChargeRead, settings: SpendingSettings) -> ChargeRead:
    document = charge_record(reading)
    _ = _decode_charge(document)
    if not reading.account_bill or not matches_utc_charge_day(path.name, reading, date.fromisoformat(reading.day)):
        raise LedgerUnavailable('invalid completed account charge')

    earlier: tuple[_ChargeAmountRead, ...] = ()
    newest = reading
    log_change = False
    try:
        record = _strict_charge_record(path.read_text())
        previous = _decode_charge_history(record, _decode_charge(record))
        saved = previous.latest
        if not saved.account_bill or not matches_utc_charge_day(path.name, saved, date.fromisoformat(saved.day)):
            raise LedgerUnavailable('invalid saved account charge')
    except (FileNotFoundError, ValueError, ArithmeticError):
        pass
    else:
        earlier = previous.amounts
        # Concurrent refreshes can record one USD 0.01 fee for two Cost Explorer reads.
        if any(amount.at == reading.at for amount in earlier):
            return saved
        if saved.at > reading.at:
            document = record
            newest = saved
        else:
            log_change = (saved.actual_usd >= Decimal('.01') and saved.actual_usd != reading.actual_usd
                          and _bill_is_complete(previous, settings, reading.at))
            if 'settled_change_notices_sent' in record:
                document['settled_change_notices_sent'] = record['settled_change_notices_sent']

    amounts = tuple(sorted((*earlier, _ChargeAmountRead(reading.at, reading.actual_usd)), key=lambda amount: amount.at))
    document['amount_reads'] = [{'at': amount.at, 'actual_usd': str(amount.actual_usd)} for amount in amounts]
    write_text_atomic(path, json.dumps(document, sort_keys=True) + '\n')
    if log_change and (newest.actual_usd < Decimal('.01')
                       or not _bill_is_complete(_ChargeReadHistory(newest, amounts), settings, reading.at)):
        print(f'aws_target: {newest.day} UTC bill no longer settled: '
              + f'USD {amounts[-2].actual_usd} changed to USD {newest.actual_usd}', file=sys.stderr)
    return newest


def _sent_settled_changes(record: dict[str, object]) -> set[Decimal]:
    if 'settled_change_notices_sent' not in record:
        return set()
    return {conf.decimal(text(row, 'actual_usd')) for row in rows(record, 'settled_change_notices_sent')}


# Cost Explorer rows on the Alerts page (scripts/alerts/registry.py).
COST_READS_ALERT = 25
SETTLED_CHANGE_ALERT = 26
COST_READ_FAILED_ALERT = 73
COST_READ_OVERDUE_ALERT = 74
COST_READ_OVERDUE_GRACE_INTERVALS = 2


def send_settled_changes(settings: SpendingSettings, changes: Sequence[_UnsentSettledChange]) -> bool:
    """Send one keyed notice for the current changes. A switched-off alert counts as sent."""
    # A gate process imports the alert code only when it sends a notice.
    from scripts.alerts import switch
    from scripts.message import session_send
    from scripts.production import duty_alert

    if not switch.allowed(SETTLED_CHANGE_ALERT):
        return True
    identities = tuple((notice.day, notice.change.newest_usd.as_integer_ratio()) for notice in changes)
    key = 'aws-settled-changes:' + sha256(repr(identities).encode()).hexdigest()
    repeat_minutes = (datetime.max - datetime.min) // timedelta(minutes=1) + 1
    message = '\n'.join(notice.change.display_line(notice.day) for notice in changes)
    try:
        recipient = duty_alert.recipient(settings.cost_explorer_change_recipient)
        result = subprocess.run(session_send.send_argv(
            '--to', recipient.address, '--from', 'aws-settled-watch',
            '--key', key, '--repeat-minutes', str(repeat_minutes), '--text', recipient.message(message), urgent=False),
            capture_output=True, text=True, timeout=settings.notification_timeout_s, check=False)
    except conf.Unusable as error:
        print(f"ledger: {error}", file=sys.stderr)
        return False
    except (OSError, subprocess.SubprocessError):
        return False
    return result.returncode == 0 and result.stdout.startswith(('SENT:', 'SKIPPED:'))


def send_read_limit_notice(settings: SpendingSettings, now: int, reads: int,
                           last_good: ChargeRead | MeasurementUnavailable, *, retry_at: int | None = None) -> bool:
    """Send the notice of the read that reaches the daily limit; the key keeps it to one for each UTC day."""
    from scripts.alerts import switch
    from scripts.lib import user_zone
    from scripts.production import duty_alert

    if not switch.allowed(COST_READS_ALERT):
        return True
    day = datetime.fromtimestamp(now, ZoneInfo('UTC')).date().isoformat()
    if retry_at is not None and retry_at // 86400 > now // 86400:
        message = (f'AWS paid calls: get-cost-and-usage reached the limit of '
                   f'{settings.cost_explorer_daily_limit} calls on {day} UTC')
    else:
        message = (f'AWS paid calls: get-cost-and-usage made {reads} calls today (UTC), at the limit of '
                   f'{settings.cost_explorer_daily_limit}. Later calls today are refused')
    if isinstance(last_good, ChargeRead):
        read_at = datetime.fromtimestamp(last_good.at, user_zone.user_zone())
        message += f'; gate starts use the costs read at {read_at:%H:%M %Z}.'
    else:
        message += '.'
    return _send_cost_notice(settings, f'aws-paid-calls-limit:{day}', message,
                             resolve_recipient=lambda: duty_alert.recipient(settings.cost_explorer_change_recipient))


_COST_READ_FAILURE_TEXT = ('Two consecutive AWS cost reads failed. Switch AWS off now. '
                           'Check the aws-target.service journal.')


def send_read_failure_notice(settings_path: Path, failed_at: int) -> str:
    """Return the recipient only when the urgent sender exits successfully."""
    from scripts.message import session_send
    from scripts.production import duty_alert

    try:
        settings = conf.read(settings_path)
        recipient = duty_alert.configured(settings, 'notification_recipient')
        argv = session_send.send_argv('--to', recipient.address, '--from', 'aws-paid-calls',
            '--key', f'aws-cost-read-failed:{failed_at}', '--text', recipient.message(_COST_READ_FAILURE_TEXT),
            urgent=True)
        result = subprocess.run(argv, capture_output=True, text=True,
                                timeout=settings.whole('notification_timeout_s'), check=False)
    except (conf.Unusable, OSError, subprocess.SubprocessError):
        return ''
    return recipient.address if result.returncode == 0 else ''


def _record_cost_read_alert(notice: ChargeReadNotice) -> None:
    from scripts.alerts import active, switch

    try:
        if isinstance(notice, NoChargeReadNotice):
            active.clear(COST_READ_FAILED_ALERT)
        elif isinstance(notice, ChargeReadNoticeDelivered) or notice.consecutive_failures >= 2:
            delivery = (notice.sent_to if isinstance(notice, ChargeReadNoticeDelivered)
                        else 'Pending' if switch.allowed(COST_READ_FAILED_ALERT) else 'Off')
            active.record(COST_READ_FAILED_ALERT, active.ActiveAlert(
                happened='Two consecutive AWS cost reads failed.', since=notice.at, action='Switch AWS off now.',
                notice=_COST_READ_FAILURE_TEXT, sent_to=delivery, clears='The next good scheduled read clears the alert.'))
    except OSError as error:
        print(f'ledger: cannot update the cost read alert ({type(error).__name__})', file=sys.stderr)


def _send_cost_notice(settings: SpendingSettings, key: str, message: str, *,
                      resolve_recipient: Callable[[], duty_alert.Recipient],
                      still_due: Callable[[], bool] | None = None) -> bool:
    """Send the notice if it is due. Count a canceled notice as handled."""
    from scripts.message import send_result, session_send

    try:
        recipient = resolve_recipient()
        argv = session_send.send_argv(
            '--to', recipient.address, '--from', 'aws-paid-calls',
            '--key', key, '--once-per-key', '--text', recipient.message(message), urgent=False)
        if still_due is not None and not still_due():
            return True
        result = subprocess.run(argv, capture_output=True, text=True, timeout=settings.notification_timeout_s, check=False)
    except conf.Unusable as error:
        print(f"ledger: {error}", file=sys.stderr)
        return False
    except (OSError, subprocess.SubprocessError):
        return False
    outcome = send_result.send_outcome(result.returncode, result.stdout)
    if isinstance(outcome, send_result.UnconfirmedSendOutcome):
        return False
    receipt = outcome.header.outcome
    if receipt in ('sent', 'kept', 'skipped'):
        return True
    if receipt == 'queued':
        from scripts.message.send import once_accepted

        return once_accepted(key)
    return False


SPEND_GROUPS = ('gate compute at 32 CPU', 'compute at 16 CPU', 'storage', 'public IPv4', 'data transfer', 'other',
                'kept-machine compute')


@dataclass(frozen=True)
class SpendGroupCost:
    group: str
    usd: Decimal


@dataclass(frozen=True)
class OutsideDailyLimitSpend:
    """The gate runs of one day that nate put outside daily_limit_usd, their compute cost and his words."""
    runs: int = 0
    usd: Decimal = Decimal(0)
    words: tuple[str, ...] = ()


@dataclass(frozen=True)
class SpendParts:
    """The parts of one day that the AWS page spend cards show (nate, List 1023)."""
    # Spot and On-Demand machine time, the runs outside the daily limit included.
    machine: Decimal = Decimal(0)
    # The ledger's Hana storage rows: a part of the other costs.
    hana_storage: Decimal = Decimal(0)
    # The booked rest of the running machines, inside and outside the daily limit.
    booked: Decimal = Decimal(0)
    booked_outside: Decimal = Decimal(0)


@dataclass(frozen=True)
class BillSoFar:
    """The AWS bill read of a day that shows the estimate because its bill has not settled."""
    usd: Decimal
    machine: Decimal


@dataclass(frozen=True)
class DailySpend:
    day: str
    source: str
    groups: tuple[SpendGroupCost, ...]
    runs: int
    query_usd: Decimal = Decimal(0)
    intervals: tuple[ChargedInterval, ...] = ()
    provisional_bill: bool = False
    outside_daily_limit: OutsideDailyLimitSpend = OutsideDailyLimitSpend()
    parts: SpendParts = SpendParts()
    bill_so_far: BillSoFar | None = None

    @property
    def usd(self) -> Decimal:
        return sum((row.usd for row in self.groups), Decimal(0))


def _decode_kept_spend_day(value: object) -> DailySpend:
    row = mapping(value)
    outside = mapping(row['outside_daily_limit'])
    parts = mapping(row['parts'])
    intervals: list[ChargedInterval] = []
    for item in rows(row, 'intervals'):
        kind = text(item, 'kind')
        if kind not in ('instance', 'fixed', 'explorer', 'reconciliation', 'transfer'):
            raise LedgerUnavailable('invalid kept charge kind')
        intervals.append(ChargedInterval(instant(item, 'start'), instant(item, 'end'),
            conf.decimal(text(item, 'usd')), text(item, 'source'), kind, nonnegative_integer(item, 'confirmed_uptime_s')))
    words = outside['words']
    provisional = row['provisional_bill']
    if (not isinstance(words, list) or not all(isinstance(word, str) for word in cast(list[object], words))
            or not isinstance(provisional, bool) or row['bill_so_far'] is not None):
        raise LedgerUnavailable('invalid kept spend day')
    groups = tuple(SpendGroupCost(text(item, 'group'), conf.decimal(text(item, 'usd'))) for item in rows(row, 'groups'))
    return DailySpend(text(row, 'day'), text(row, 'source'), groups, nonnegative_integer(row, 'runs'),
                      conf.decimal(text(row, 'query_usd')), tuple(intervals), provisional,
                      OutsideDailyLimitSpend(nonnegative_integer(outside, 'runs'), conf.decimal(text(outside, 'usd')),
                                             tuple(cast(list[str], words))),
                      SpendParts(*(conf.decimal(text(parts, key))
                                   for key in ('machine', 'hana_storage', 'booked', 'booked_outside'))))


def _machine_usage(usage_type: str) -> bool:
    return 'SpotUsage:' in usage_type or 'BoxUsage:' in usage_type


def spend_group(usage_type: str) -> str:
    """Assign each AWS usage type to one spend group."""
    if _machine_usage(usage_type):
        size = usage_type.partition(':')[2]
        if size.endswith('.8xlarge'):
            return SPEND_GROUPS[0]
        if size.endswith('.4xlarge'):
            return SPEND_GROUPS[1]
    lowered = usage_type.lower()
    if any(name in lowered for name in ('ebs:', 'timedstorage', 'storageusage', 'volumeusage', 'snapshotusage')):
        return 'storage'
    if 'publicipv4' in lowered:
        return 'public IPv4'
    if any(name in lowered for name in ('datatransfer', 'dataxfer', 'aws-out-bytes', 'aws-in-bytes', 'regional-bytes')):
        return 'data transfer'
    return 'other'


def _cost_explorer_request_usage(usage_type: str) -> bool:
    return usage_type.rsplit('-', 1)[-1] == 'APIRequest'


def _billed_request_usd(reading: ChargeRead) -> Decimal:
    return max(Decimal(0), sum((row.usd for row in reading.usage_types
                                if _cost_explorer_request_usage(row.usage_type)), Decimal(0)))


def _complete_day_amount(reading: ChargeRead) -> CompleteDayAmount:
    values = (reading.period_start, reading.period_end, reading.actual_usd, reading.usage_types)
    if billed := _billed_request_usd(reading):
        return _CompleteDayWithBilledRequests(*values, billed_request_usd=billed)
    return CompleteDayAmount(*values)


def _run_related_usage(usage_type: str) -> bool:
    usage = usage_type.lower()
    return spend_group(usage_type) == 'data transfer' or any(marker in usage for marker in (
        'spotusage:', 'boxusage:', 'publicipv4:inuseaddress', 'requests-tier',
    ))


def _carried_bill_groups(bill: ChargeRead, *, idle: bool,
                         closure_copy_costs: Sequence[tuple[GpuClosureCopyRoute, Decimal]] = ()
                         ) -> tuple[SpendGroupCost, ...]:
    """Carry saved usage amounts and retain unknown usage."""
    groups: dict[str, Decimal] = dict.fromkeys(SPEND_GROUPS, Decimal(0))
    copy_costs = dict(closure_copy_costs)
    copy_usage = {f'{origin}-{destination}-AWS-Out-Bytes': route for route in copy_costs
                  for origin in REGION_USAGE_PREFIXES.get(route.origin, ()) if origin
                  for destination in REGION_USAGE_PREFIXES.get(route.destination, ()) if destination}
    for row in bill.usage_types:
        usage_type = row.usage_type
        if 'SpotUsage:' in usage_type or _cost_explorer_request_usage(usage_type):
            continue
        if not idle or not _run_related_usage(usage_type):
            carry = row.usd
            if (route := copy_usage.get(usage_type)) is not None:
                matched = min(max(Decimal(0), row.usd), copy_costs[route])
                copy_costs[route] -= matched
                carry -= matched
            groups[spend_group(usage_type)] += carry
    groups['other'] += bill.actual_usd - sum((row.usd for row in bill.usage_types), Decimal(0))
    return tuple(SpendGroupCost(group, usd) for group, usd in groups.items())


def _uses_idle_bill_carry(day: str, start: int, end: int, prior_bill: ChargeRead,
                          saved_days: set[str], exposures: Sequence[RunExposure]) -> bool:
    if day <= prior_bill.day or day in saved_days:
        return False
    return all(isinstance(row.end, RunEndConfirmed) and row.end.at < start
               for row in exposures if row.at < end)


def is_billed_day(reading: ChargeRead) -> bool:
    """A bill must round to at least one cent."""
    return reading.account_bill and reading.actual_usd.quantize(Decimal('.01')) >= Decimal('.01')


@dataclass(frozen=True)
class _GateCountUnavailable:
    """The bill day has S3 costs but no recorded gate launches."""


@dataclass(frozen=True)
class _AllowanceRatesUnavailable:
    """No usable bill rows establish the non-compute rates."""


@dataclass(frozen=True)
class _AllowanceRate:
    usd_per_hour: Decimal
    usd_per_gate: Decimal | _GateCountUnavailable
    source: str


@dataclass(frozen=True)
class _BillRates:
    days: tuple[str, ...]
    rates: tuple[BoxRate, ...]
    allowance_days: tuple[str, ...] = ()
    allowances: tuple[_AllowanceRate | _AllowanceRatesUnavailable, ...] = ()

    def for_day(self, day: str, fallback: BoxRate) -> BoxRate:
        """Select the day's rate without reading the bill history again."""
        return self.rates[max(0, bisect_right(self.days, day) - 1)] if self.days else fallback

    def allowance_for_day(self, day: str) -> _AllowanceRate | _AllowanceRatesUnavailable:
        """Select non-compute rates with the same bill day rule."""
        return (self.allowances[max(0, bisect_right(self.allowance_days, day) - 1)] if self.allowance_days
                else _AllowanceRatesUnavailable())


# AWS bill usage types start with the region billing code; us-east-1 rows can have no code.
REGION_USAGE_PREFIXES: dict[str, tuple[str, ...]] = {
    'us-east-1': ('', 'USE1'), 'us-east-2': ('USE2',), 'us-west-1': ('USW1',), 'us-west-2': ('USW2',),
    'eu-north-1': ('EUN1',), 'eu-south-1': ('EUS1',), 'eu-south-2': ('EUS2',),
    'ca-central-1': ('CAN1',), 'sa-east-1': ('SAE1',), 'eu-west-1': ('EU',), 'eu-west-2': ('EUW2',),
    'eu-west-3': ('EUW3',), 'eu-central-1': ('EUC1',), 'eu-central-2': ('EUC2',),
    'ap-south-1': ('APS3',), 'ap-northeast-1': ('APN1',),
    'ap-northeast-2': ('APN2',), 'ap-northeast-3': ('APN3',), 'ap-southeast-1': ('APS1',), 'ap-southeast-2': ('APS2',)}


def usage_region(usage_type: str, usage: str) -> str | None:
    """The region of a bill usage type such as USE2-SpotUsage:c7a.8xlarge, or None for an unknown code."""
    code = usage_type.partition(usage)[0].removesuffix('-')
    return next((region for region, codes in REGION_USAGE_PREFIXES.items() if code in codes), None)


def _billed_readings(readings: Sequence[ChargeRead], now: int) -> list[ChargeRead]:
    """Completed bills in read order, so a later read of a day replaces an earlier one."""
    return [reading for reading in sorted(readings, key=lambda row: row.at)
            if is_billed_day(reading) and reading.period_end <= now]


def _bill_rates(readings: Sequence[ChargeRead], instance_type: str, now: int, region: str = '') -> _BillRates:
    """Index completed bills once for one type and region."""
    prefixes = REGION_USAGE_PREFIXES
    rates: dict[str, BoxRate] = {}
    for reading in _billed_readings(readings, now):
        rows_for_type = [row for row in reading.usage_types
                         if row.usage_type.partition('SpotUsage:')[2] == instance_type and instance_type
                         and (not region or row.usage_type.partition('SpotUsage:')[0].removesuffix('-')
                              in prefixes.get(region, ()))]
        hours = sum((row.quantity for row in rows_for_type), Decimal(0))
        usd = sum((row.usd for row in rows_for_type), Decimal(0))
        if hours > 0 and usd > 0:
            rates[reading.day] = BoxRate(usd / hours, 'AWS bill ' + reading.day)
    days = tuple(sorted(rates))
    return _BillRates(days, tuple(rates[day] for day in days))


_GATE_S3_USAGE = ('Requests-Tier1', 'Requests-Tier2', 'TimedStorage-ByteHrs', 'DataTransfer-Out-Bytes')


def _gate_s3_usage(reading: ChargeRead) -> Iterator[UsageTypeCost]:
    return (row for row in reading.usage_types if row.usage_type.endswith(_GATE_S3_USAGE))


def _bill_allowances(readings: Sequence[ChargeRead], now: int, region: str, *, root_gib: int,
                     gate_counts: Mapping[str, int]) -> _BillRates:
    """Index the non-compute bill rates once for one region; they do not depend on the box type."""
    prefixes = REGION_USAGE_PREFIXES
    allowances: dict[str, _AllowanceRate | _AllowanceRatesUnavailable] = {}
    for reading in _billed_readings(readings, now):
        def matches(row: UsageTypeCost, usage: str) -> bool:
            return row.usage_type.endswith(usage) and (not region
                or row.usage_type.removesuffix(usage).removesuffix('-') in prefixes.get(region, ()))

        ipv4 = [row for row in reading.usage_types if matches(row, 'PublicIPv4:InUseAddress')]
        root = [row for row in reading.usage_types if matches(row, 'EBS:VolumeUsage.gp3')]
        s3 = tuple(_gate_s3_usage(reading))
        ipv4_hours = sum((row.quantity for row in ipv4), Decimal(0))
        root_months = sum((row.quantity for row in root), Decimal(0))
        s3_usd = sum((row.usd for row in s3), Decimal(0))
        count = gate_counts.get(reading.day, 0)
        allowances[reading.day] = _AllowanceRatesUnavailable()
        if ((ipv4 or root or s3)
                and not any(row.usd > 0 and row.quantity <= 0 for row in (*ipv4, *root))):
            month_hours = Decimal(_month_seconds(reading.period_start, ZoneInfo('UTC'))) / Decimal(3600)
            hourly = (sum((row.usd for row in ipv4), Decimal(0)) / ipv4_hours if ipv4_hours > 0 else Decimal(0))
            hourly += (sum((row.usd for row in root), Decimal(0)) * root_gib / root_months / month_hours
                       if root_months > 0 else Decimal(0))
            share = s3_usd / count if count else Decimal(0) if not s3_usd else _GateCountUnavailable()
            allowances[reading.day] = _AllowanceRate(hourly, share,
                                                    'AWS bill ' + reading.day)
    allowance_days = tuple(sorted(allowances))
    return _BillRates((), (), allowance_days, tuple(allowances[day] for day in allowance_days))


def gate_allowance(reservation: GateReservation) -> GateAllowance:
    """Use the booked cost for completed gates and retain the reserve for open gates."""
    if isinstance(reservation.state, GateTerminated) and isinstance(reservation.booked_allowance, GateAllowance):
        return reservation.booked_allowance
    return GateAllowance(reservation.allowance_usd, 'attempt_allowance_usd')


def _book_allowance(reservation: GateReservation, indexes: Sequence[_BillRates], *, at: int | None = None
                    ) -> GateAllowance | GateAllowanceUnpriced:
    """Price actual box hours and one share of the launch day's S3 costs."""
    if not isinstance(reservation.state, GateTerminated):
        return GateAllowanceUnpriced()
    at = reservation.at if at is None else at
    total = Decimal(0)
    sources: list[str] = []
    spans = tuple(_days(at, reservation.state.at, ZoneInfo('UTC'))) or ((at, at),)
    for number, (start, end) in enumerate(spans):
        day = _utc_day(start // 86400)
        candidates = [index.allowance_for_day(day) for index in indexes]
        if not candidates or any(isinstance(rate, _AllowanceRatesUnavailable)
                or (number == 0 and isinstance(rate.usd_per_gate, _GateCountUnavailable)) for rate in candidates):
            return GateAllowance(reservation.allowance_usd, 'attempt_allowance_usd')
        costs = [GateAllowance(rate.usd_per_hour * Decimal(end - start) / Decimal(3600)
                               + (rate.usd_per_gate if number == 0 and isinstance(rate.usd_per_gate, Decimal)
                                  else Decimal(0)), rate.source)
                 for rate in candidates if isinstance(rate, _AllowanceRate)]
        selected = max(costs, key=lambda cost: cost.usd)
        total += selected.usd
        if selected.source not in sources:
            sources.append(selected.source)
    return GateAllowance(total, ', '.join(sources))


def _established_allowance_floor(reading: CostReconciliation) -> Decimal:
    return sum((day.usd for day in reading.established_days), Decimal(0))


def _allowance_floor_exceeds_bill(reading: CostReconciliation,
                                  bills: Mapping[tuple[int, int], Decimal]) -> bool:
    bill = bills.get((reading.period_start, reading.period_end))
    return (reading.source == 'Cost Explorer' and bill is not None
            and _established_allowance_floor(reading) > bill)


def _correct_allowance_estimates(state: LedgerEvidence, readings: Sequence[ChargeRead], now: int) -> None:
    """Recompute obsolete allowance floors where the gate day has its own bill."""
    billed_starts = sorted(row.at for row in state.gate_reservations
        if isinstance(row.state, GateTerminated) and isinstance(row.booked_allowance, GateAllowance)
        and row.booked_allowance.source.startswith('AWS bill '))
    bills = {(row.period_start, row.period_end): row.actual_usd for row in readings
             if is_billed_day(row) and row.period_end <= now}
    corrected: list[CostReconciliation] = []
    for reading in state.reconciliations:
        position = bisect_left(billed_starts, reading.period_start)
        if (position < len(billed_starts) and billed_starts[position] < reading.period_end
                and _allowance_floor_exceeds_bill(reading, bills)):
            reading = replace(reading, established_days=())
        corrected.append(reading)
    state.reconciliations = corrected


def box_rate(readings: Sequence[ChargeRead], instance_type: str, fallback: Decimal, now: int, day: str, *,
             region: str = '') -> BoxRate:
    """Use the day's bill, the nearest earlier bill, or the oldest available bill."""
    return _bill_rates(readings, instance_type, now, region).for_day(day, cap_rate(fallback))


def gate_rate(readings: Sequence[ChargeRead], instance_type: str, fallback: Decimal, now: int, day: str,
              region: str = '') -> BoxRate:
    """Use the box region or reserve the highest configured regional rate for the day."""
    regions = (region,) if region else conf.read_or_repository('cloud_gate').words('regions')
    return max((box_rate(readings, instance_type, fallback, now, day, region=item) for item in regions),
               key=lambda rate: rate.usd_per_hour, default=cap_rate(fallback))


def box_cost(rate: BoxRate, running_seconds: int, minimum_seconds: int) -> Decimal:
    """Price one box with the configured minimum running time."""
    return rate.usd_per_hour * Decimal(max(minimum_seconds, running_seconds)) / Decimal(3600)


def day_compute_intervals(start: int, end: int, minimum_seconds: int, rate_for_day: Callable[[str], BoxRate], *,
                          source: str = '') -> tuple[ChargedInterval, ...]:
    """Split a lifetime at UTC midnight and apply its minimum charge once."""
    duration = max(1, end - start)
    billable = Decimal(max(minimum_seconds, end - start))
    day = start // 86400
    if end <= (day + 1) * 86400:
        rate = rate_for_day(_utc_day(day))
        usd = rate.usd_per_hour * billable * Decimal(duration) / Decimal(duration) / Decimal(3600)
        return (ChargedInterval(start, max(start, end), usd, source or rate.source, 'instance'),)
    intervals: list[ChargedInterval] = []
    for left, right in _days(start, end, ZoneInfo('UTC')):
        rate = rate_for_day(_utc_day(left // 86400))
        usd = rate.usd_per_hour * billable * Decimal(max(1, right - left)) / Decimal(duration) / Decimal(3600)
        intervals.append(ChargedInterval(left, right, usd, source or rate.source, 'instance'))
    return tuple(intervals)


def trial_gate_cost(reservation: GateReservation, minimum_seconds: int) -> Decimal:
    """Keep the full maximum for open boxes and book confirmed box costs."""
    if isinstance(reservation.state, GateAbsent):
        return Decimal(0)
    if isinstance(reservation.state, GateTerminated):
        evidence = LedgerEvidence(gate_reservations=[reservation])
        return (sum((row.usd for row in gate_compute_intervals(evidence, reservation.state.at, minimum_seconds)), Decimal(0))
                + gate_allowance(reservation).usd)
    return (reservation.usd_per_hour * Decimal(max(minimum_seconds, reservation.expires - reservation.at))
            / Decimal(3600) + reservation.allowance_usd)


def _gpu_trial_budget(state: LedgerEvidence, trial: GateTrialBudget, minimum_seconds: int) -> tuple[Decimal, Decimal]:
    gates = [row for row in state.gate_reservations
             if isinstance(row.trial, GateTrialBudget) and row.trial.trial_id == trial.trial_id]
    copies = [row for row in state.gpu_closure_copies if row.trial.trial_id == trial.trial_id]
    limit = min([trial.limit_usd, *(row.trial.limit_usd for row in gates if isinstance(row.trial, GateTrialBudget)),
                 *(row.trial.limit_usd for row in copies)])
    total = sum((trial_gate_cost(row, minimum_seconds) for row in gates), Decimal(0))
    return limit, total + sum((row.transfer.usd for row in copies), Decimal(0))


def gate_compute_intervals(state: LedgerEvidence, now: int, minimum_seconds: int, *,
                           reserve: bool = False) -> tuple[ChargedInterval, ...]:
    intervals: list[ChargedInterval] = []
    for reservation in state.gate_reservations:
        if isinstance(reservation.state, GateAbsent) or (reservation.at > now and not reserve):
            continue
        intervals.extend(_gate_compute_charges(reservation, now, minimum_seconds, reserve=reserve))
    return tuple(intervals)


def _gate_compute_charges(reservation: GateReservation, now: int, minimum_seconds: int, *,
                          reserve: bool) -> tuple[ChargedInterval, ...]:
    end = (min(now, reservation.state.at) if isinstance(reservation.state, GateTerminated)
           else max(now, reservation.expires) if reserve else now)
    rate = reservation.rate if reservation.rate.source != 'not priced' else cap_rate(reservation.usd_per_hour)
    rates = dict(reservation.day_rates)
    return day_compute_intervals(reservation.at, end, minimum_seconds, lambda day: rates.get(day, rate),
                                 source=gate_charge_source(reservation.attempt))


def hana_compute_counts(state: LedgerEvidence, exposure: HanaComputeExposure) -> bool:
    """Skip a closed exposure only when the journal proves a start refusal."""
    return (isinstance(exposure.state, HanaExposureOpen) or exposure.observed_active
            or exposure.generation not in state.unstarted_hana_generations)


def hana_intervals(state: LedgerEvidence, now: int, minimum_seconds: int, *,
                   reserve: bool = False, readings: Sequence[ChargeRead] = ()) -> tuple[ChargedInterval, ...]:
    """Keep compute open until stop confirmation and storage open until deletion."""
    intervals: list[ChargedInterval] = []
    zone = ZoneInfo('UTC')
    horizon = max([now, *(r.expires for r in state.hana_compute if isinstance(r.state, HanaExposureOpen))])
    for row, exposure in state.hana_run_exposures():
        end = exposure.priced_end(now, open_until=max(now, row.expires) if reserve else now)
        if row.at > end:
            continue
        rates = _bill_rates(readings, row.instance_type, now, row.region) if row.instance_type else _BillRates((), ())
        intervals.extend(day_compute_intervals(row.at, end, minimum_seconds,
            lambda day, rate=row.usd_per_hour, index=rates: index.for_day(day, cap_rate(rate)), source='Hana compute'))
    for row in state.hana_storage:
        end = min(now, row.state.at) if isinstance(row.state, HanaExposureClosed) else (
            period_bounds(datetime.fromtimestamp(horizon, zone).date(), zone)[1] if reserve else now)
        for start, stop in _days(row.at, end, zone):
            intervals.append(ChargedInterval(start, stop, row.usd_per_month * Decimal(stop - start)
                / Decimal(30 * 86400), 'Hana storage', 'fixed'))
    return tuple(intervals)


def older_compute_intervals(intervals: Sequence[ChargedInterval], readings: Sequence[ChargeRead],
                            settings: SpendingSettings, now: int) -> tuple[ChargedInterval, ...]:
    """Price each UTC day and apply the minimum once per builder lifetime."""
    lifetimes: list[ChargedInterval] = []
    for row in sorted((row for row in intervals if row.kind == 'instance'), key=lambda row: row.start):
        if lifetimes and lifetimes[-1].end == row.start:
            lifetimes[-1] = replace(lifetimes[-1], end=row.end)
        else:
            lifetimes.append(row)
    rates = _bill_rates(readings, settings.instance_type, now)
    return tuple(charge for row in lifetimes for charge in day_compute_intervals(
        row.start, row.end, settings.box_minimum_seconds,
        lambda day: rates.for_day(day, cap_rate(settings.spot_max_usd_per_hour))))


def spending_periods(intervals: Sequence[ChargedInterval], zone: ZoneInfo) -> tuple[dict[str, Decimal], dict[str, Decimal]]:
    """Allocate charges to the configured accounting days and months."""
    daily: dict[str, Decimal] = {}
    monthly: dict[str, Decimal] = {}
    for charge in intervals:
        spans = ((charge.start, charge.end),) if charge.start == charge.end else _days(charge.start, charge.end, zone)
        for start, end in spans:
            day = _utc_day(start // 86400) if zone.key == 'UTC' else datetime.fromtimestamp(start, zone).date().isoformat()
            usd = charge.usd if start == end else _overlap(charge, start, end)
            daily[day] = daily.get(day, Decimal(0)) + usd
            monthly[day[:7]] = monthly.get(day[:7], Decimal(0)) + usd
    return daily, monthly


NO_ESTIMATE_DAYS: frozenset[str] = frozenset()
_NO_KEPT_REPORT_DAYS: frozenset[str] = frozenset()
"""No bill day shows as an estimate."""
_NO_SETTLED_UTC_DAYS: frozenset[int] = frozenset()
_BILLED_OUTSIDE_LIMIT = 'AWS bill outside the daily limit'


def _shown_bills(readings: Sequence[ChargeRead], now: int) -> dict[str, ChargeRead]:
    """The account bills of whole UTC days, by day."""
    return {r.day: r for r in readings if is_billed_day(r) and r.period_end <= now}


def _settled_utc_days(bills: Mapping[str, ChargeRead], estimate_days: frozenset[str]) -> frozenset[int]:
    return frozenset(day for key, row in bills.items() if key not in estimate_days
                     and _utc_day(day := row.period_start // 86400) == key)


def _gate_fits_settled_days(start: int, end: int, settled: frozenset[int]) -> bool:
    first = start // 86400
    last = max(start, end - 1) // 86400
    if first == last:
        return first in settled
    return all(day in settled for day in range(first, last + 1))


def _spend_reserve_start(state: LedgerEvidence, now: int, launches: Mapping[str, _GateLaunch]) -> int | None:
    starts = [row.at for row in state.hana_compute if isinstance(row.state, HanaExposureOpen)]
    for row in state.gate_reservations:
        if isinstance(row.state, GateAbsent):
            continue
        launch = launches.get(row.attempt)
        at = row.at if launch is None else launch.at
        if at > now or (gate_is_open(row) and row.expires > now):
            starts.append(at)
    first = min(starts, default=None)
    return None if first is None else first - first % 86400


def _spend_parts(state: LedgerEvidence, settings: SpendingSettings, readings: Sequence[ChargeRead], now: int,
                 days: Sequence[DailySpend], estimate_days: frozenset[str],
                 gate_charges: Mapping[str, tuple[ChargedInterval, ...]]) -> tuple[DailySpend, ...]:
    """Add the card parts to each spend day: machine time, Hana storage and the booked rest of the running machines."""
    utc = ZoneInfo('UTC')
    minimum = settings.box_minimum_seconds
    outside = outside_daily_limit_sources(state.gate_reservations)

    def machine_days(reserve: bool, first: int) -> tuple[dict[str, Decimal], dict[str, Decimal]]:
        gates: list[ChargedInterval] = []
        for booking in state.gate_reservations:
            if isinstance(booking.state, GateAbsent) or (booking.at > now and not reserve):
                continue
            if (isinstance(booking.state, GateTerminated) and booking.at < first
                    and min(now, booking.state.at) <= first):
                continue
            saved = gate_charges.get(booking.attempt)
            if saved is None or (reserve and gate_is_open(booking)):
                saved = _gate_compute_charges(booking, now, minimum, reserve=reserve)
            gates.extend(saved)
        charges = (*(row for row in gates if row.start >= first),
                   *(row for row in hana_intervals(state, now, minimum, reserve=reserve)
                     if row.kind == 'instance' and row.start >= first))
        inside_days, _months = spending_periods([row for row in charges if row.source not in outside], utc)
        outside_days, _months = spending_periods([row for row in charges if row.source in outside], utc)
        return inside_days, outside_days

    first = _spend_reserve_start(state, now, {})
    (inside, outside_used), (inside_booked, outside_booked) = (
        (machine_days(False, first), machine_days(True, first)) if first is not None else (({}, {}), ({}, {})))
    hana_storage, _months = spending_periods(
        [row for row in hana_intervals(state, now, minimum) if row.source == 'Hana storage'], utc)
    bills = _shown_bills(readings, now)
    zero = Decimal(0)
    shown: list[DailySpend] = []
    for day in days:
        bill = bills.get(day.day)
        machine = (_bill_machine(bill) if bill is not None and day.day not in estimate_days
                   else sum((row.usd for row in day.intervals if row.kind == 'instance'), zero))
        parts = SpendParts(machine, hana_storage.get(day.day, zero),
                           max(zero, inside_booked.get(day.day, zero) - inside.get(day.day, zero)),
                           max(zero, outside_booked.get(day.day, zero) - outside_used.get(day.day, zero)))
        so_far = (BillSoFar(bill.actual_usd, _bill_machine(bill)) if bill is not None and day.day in estimate_days
                  else None)
        shown.append(replace(day, parts=parts, bill_so_far=so_far))
    return tuple(shown)


def _bill_machine(bill: ChargeRead) -> Decimal:
    return sum((row.usd for row in bill.usage_types if _machine_usage(row.usage_type)), Decimal(0))


def _counted_spot_exposures(state: LedgerEvidence, settings: SpendingSettings
                            ) -> Iterator[tuple[str, str, RunExposure]]:
    for run, exposure in state.gate_run_exposures():
        if isinstance(run.daily_limit, CountedInDailyLimit):
            yield run.instance_type, run.region, exposure
    for exposure in state.builder_run_exposures(settings.observation_max_age_seconds):
        yield settings.instance_type, '', exposure
    for request in state.compute_requests:
        yield settings.instance_type, request.region, request.run_exposure()
    for run, exposure in state.hana_run_exposures():
        yield run.instance_type, run.region, exposure


def _counted_spot_seconds(state: LedgerEvidence, settings: SpendingSettings, now: int,
                          bills: Iterable[ChargeRead]) -> dict[int, dict[tuple[str, str], Decimal]]:
    seconds: dict[int, dict[tuple[str, str], Decimal]] = {bill.period_start: {} for bill in bills}
    if not seconds:
        return seconds
    first, last = min(seconds), max(seconds) + 86400
    utc = ZoneInfo('UTC')
    for size, region, run in _counted_spot_exposures(state, settings):
        end = run.priced_end(now, open_until=now)
        if end < run.at or (end <= first and run.at < first) or run.at >= last:
            continue
        duration = max(1, end - run.at)
        billable = Decimal(max(duration, settings.box_minimum_seconds))
        spans = _days(max(first, run.at), min(end, last), utc) if end > run.at else ((run.at, run.at),)
        for start, stop in spans:
            day = seconds.get(start // 86400 * 86400)
            if day is not None:
                machine = (size, region)
                day[machine] = day.get(machine, Decimal(0)) + billable * max(1, stop - start) / duration
    return seconds


def _billed_outside_compute(bill: ChargeRead, complete: CompleteDayAmount | None,
                            charges: Sequence[tuple[GateReservation, ChargedInterval]],
                            counted: Mapping[tuple[str, str], Decimal]) -> Decimal:
    """Cap the outside estimate at its observed share of matching billed Spot hours."""
    zero = Decimal(0)
    if bill.period_start % 86400 or bill.period_end != bill.period_start + 86400:
        return zero
    outside_seconds: dict[tuple[str, str], int] = {}
    outside_estimates: dict[tuple[str, str], Decimal] = {}
    for run, charge in charges:
        observed_start = run.running_started_at if run.running_started_at is not None else run.guest_boot_at
        observed_end = run.termination_observed_at
        if (not isinstance(run.daily_limit, OutsideDailyLimit) or not isinstance(run.state, GateTerminated)
                or observed_start is None or observed_end is None):
            continue
        machine = (run.instance_type, run.region)
        start, end = max(charge.start, bill.period_start), min(charge.end, bill.period_end)
        seconds = min(end, observed_end) - max(start, observed_start)
        if seconds > 0:
            outside_seconds[machine] = outside_seconds.get(machine, 0) + seconds
            outside_estimates[machine] = outside_estimates.get(machine, zero) + _overlap(charge, start, end)
    if not outside_seconds:
        return zero

    usage_types = bill.usage_types if complete is None else complete.usage_types
    billed: dict[tuple[str, str], tuple[Decimal, Decimal]] = {}
    for usage in usage_types:
        region = usage_region(usage.usage_type, 'SpotUsage:')
        size = usage.usage_type.partition('SpotUsage:')[2]
        if not size or region is None or usage.usd <= 0 or usage.quantity <= 0:
            continue
        machine = (size, region)
        if machine in outside_seconds:
            amount, seconds = billed.get(machine, (zero, zero))
            billed[machine] = (amount + usage.usd, seconds + usage.quantity * 3600)

    excluded = zero
    for (size, region), (usd, seconds) in billed.items():
        machine = (size, region)
        # A missing type or region leaves the hours in every possible matching row.
        counted_seconds = sum((counted.get(key, zero) for key in (machine, (size, ''), ('', region), ('', ''))), zero)
        available = max(zero, seconds - counted_seconds)
        attributable = min(available, Decimal(outside_seconds[machine]))
        excluded += min(outside_estimates[machine], usd * attributable / seconds)
    # If the rows exceed the bill total, keep the other rows in the count first.
    other = sum((max(zero, row.usd) for row in usage_types), zero) - excluded
    total = bill.actual_usd if complete is None else min(bill.actual_usd, complete.usd)
    return max(zero, min(excluded, total - other))


def gate_spend_days(state: LedgerEvidence, settings: SpendingSettings, readings: Sequence[ChargeRead], now: int, *,
                    reserve: bool = False, estimate_days: frozenset[str] = NO_ESTIMATE_DAYS,
                    skip_days: frozenset[str] = _NO_KEPT_REPORT_DAYS) -> tuple[DailySpend, ...]:
    """Use account bills for completed days and bill rates for unbilled days.

    A day in estimate_days shows the estimate; its bill still gives the rates of other days.
    """
    return _gate_spend_days(state, settings, readings, now, reserve=reserve, estimate_days=estimate_days,
                           skip_days=skip_days)


def _gate_spend_days(state: LedgerEvidence, settings: SpendingSettings, readings: Sequence[ChargeRead], now: int, *,
                     reserve: bool, memory: _GatePricing | None = None,
                     estimate_days: frozenset[str] = NO_ESTIMATE_DAYS,
                     complete_days: Sequence[CompleteDayAmount] = (),
                     gate_charges: dict[str, tuple[ChargedInterval, ...]] | None = None,
                     skip_days: frozenset[str] = _NO_KEPT_REPORT_DAYS) -> tuple[DailySpend, ...]:
    zone = ZoneInfo('UTC')
    today = datetime.fromtimestamp(now, zone).date()
    local = datetime.fromtimestamp(now, settings.accounting_zone)
    month_start, _ = period_bounds(local.date().replace(day=1), settings.accounting_zone)
    first = min(today.replace(day=1), datetime.fromtimestamp(month_start, zone).date())
    last_at = max((r.expires for r in state.gate_reservations
                   if gate_is_open(r)), default=now) if reserve else now
    last = datetime.fromtimestamp(max(now, last_at - 1), zone).date()
    bills = _shown_bills(readings, now)
    complete_by_start = {day.start: day for day in complete_days}
    if bills:
        first = min(first, date.fromisoformat(min(bills)))
    latest = max(bills.values(), key=lambda row: row.day, default=None)
    # An unsettled bill gives no rates to its own day; that day takes the newest settled bill.
    settled = max((row for row in bills.values() if row.day not in estimate_days),
                  key=lambda row: row.day, default=None)
    utc_settings = replace(settings, accounting_zone=zone)
    if memory is not None and latest is not None:
        older, explorer = memory.builder_usage(state, utc_settings, readings, now)
        base_costs: tuple[ChargedInterval, ...] = ()
        estimate_older = older
    else:
        base = _charges(replace(state, gate_reservations=[], hana_compute=[], hana_storage=[], gpu_closure_copies=[]),
                        utc_settings, now, require_fresh=False)
        base_older = tuple(row for row in base.intervals if row.kind == 'instance')
        older = base_older if latest is None else older_compute_intervals(base_older, readings, settings, now)
        # An unsettled bill gives no builder rate to its own day.
        settled_reads = tuple(r for r in readings if not (r.account_bill and r.day in estimate_days))
        estimate_older = (older if not estimate_days else base_older if settled is None
                          else older_compute_intervals(base_older, settled_reads, settings, now))
        explorer = tuple(row for row in base.intervals if row.kind == 'explorer')
        base_costs = tuple(row for row in base.intervals if row.kind not in ('explorer', 'instance'))
    # A settled bill replaces counted compute. Keep the outside charges for the daily limit.
    settled_day_numbers = (_settled_utc_days(bills, estimate_days)
                           if reserve or gate_charges is not None else _NO_SETTLED_UTC_DAYS)
    compute_days: dict[int, list[tuple[GateReservation, ChargedInterval]]] = {}
    gate_days: dict[int, list[GateReservation]] = {}
    older_days: dict[int, list[ChargedInterval]] = {}
    for row in state.gate_reservations:
        gate_days.setdefault(row.at // 86400, []).append(row)
        if isinstance(row.state, GateAbsent) or (row.at > now and not reserve):
            continue
        if (settled_day_numbers and isinstance(row.state, GateTerminated)
                and isinstance(row.daily_limit, CountedInDailyLimit)
                and _gate_fits_settled_days(row.at, min(now, row.state.at), settled_day_numbers)):
            continue
        charges = (_gate_compute_charges(row, now, settings.box_minimum_seconds, reserve=reserve)
                   if memory is None else memory.gate_charges(row, now))
        if gate_charges is not None:
            gate_charges[row.attempt] = charges
        for charge in charges:
            compute_days.setdefault(charge.start // 86400, []).append((row, charge))
    outside_bills = [bill for bill in bills.values() if any(isinstance(row.daily_limit, OutsideDailyLimit)
                     for row, _ in compute_days.get(bill.period_start // 86400, ()))]
    counted_spot = _counted_spot_seconds(state, settings, now, outside_bills)
    for charge in older:
        older_days.setdefault(charge.start // 86400, []).append(charge)
    estimate_older_days: dict[int, list[ChargedInterval]] = {}
    for charge in estimate_older:
        estimate_older_days.setdefault(charge.start // 86400, []).append(charge)
    copy_days: dict[int, list[ChargedInterval]] = {}
    completed_copy_costs: dict[int, dict[GpuClosureCopyRoute, Decimal]] = {}
    for copy in state.gpu_closure_copies:
        for charge in copy.charge(now, reserve=reserve):
            day_index = charge.start // 86400
            copy_days.setdefault(day_index, []).append(charge)
            if isinstance(copy.state, GpuClosureCopyCompleted) and isinstance(copy.route, GpuClosureCopyRoute):
                costs = completed_copy_costs.setdefault(day_index, {})
                costs[copy.route] = costs.get(copy.route, Decimal(0)) + charge.usd
    hana_readings = () if reserve else readings
    # Older storage is already in the newest bill's account-wide storage estimate.
    hana_storage = [r for r in state.hana_storage if latest is None or reserve or r.at >= latest.period_end]
    hana = hana_intervals(replace(state, hana_storage=hana_storage), now,
        settings.box_minimum_seconds, reserve=reserve, readings=hana_readings)
    saved_days = {r.day for r in readings if r.account_bill and r.period_end <= now}
    exposures: tuple[RunExposure, ...] | None = None
    open_gates = tuple(row for row in state.gate_reservations if gate_is_open(row))
    hana_by_region = {(kind, region): hana_intervals(replace(state, hana_storage=[],
        hana_compute=[r for r in state.hana_compute if (r.instance_type, r.region) == (kind, region)]), now,
        settings.box_minimum_seconds, reserve=reserve, readings=hana_readings)
        for kind, region in {(r.instance_type, r.region) for r in state.hana_compute if r.instance_type}}
    if hana:
        last = max(last, datetime.fromtimestamp(max(r.end for r in hana) - 1, zone).date())
    days: list[DailySpend] = []
    for offset in range((last - first).days + 1):
        day = first + timedelta(days=offset)
        key = day.isoformat()
        if key in skip_days:
            continue
        start, end = period_bounds(day, zone)
        stop = end if reserve else min(now, end)
        groups: dict[str, Decimal] = dict.fromkeys(SPEND_GROUPS, Decimal(0))
        intervals: list[ChargedInterval] = []

        def include(charge: ChargedInterval) -> None:
            if charge.start == charge.end:
                if start <= charge.start < end:
                    intervals.append(charge)
            elif charge.start < end and charge.end > start:
                usd = _overlap(charge, start, end)
                if start <= charge.start and charge.end <= end and usd.compare_total(charge.usd) == 0:
                    intervals.append(charge)
                else:
                    intervals.append(replace(charge, start=max(start, charge.start), end=min(end, charge.end),
                                             usd=usd))

        for charge in explorer:
            include(charge)
        query_usd = period_cost(explorer, start, end)
        bill, newest = (bills.get(key), latest) if key not in estimate_days else (None, settled)
        day_index = start // 86400
        reservations = gate_days.get(day_index, ())
        runs = sum(isinstance(row.state, (GateRunning, GateTerminated)) for row in reservations)
        outside = [row for row in reservations if isinstance(row.state, (GateRunning, GateTerminated))
                   and isinstance(row.daily_limit, OutsideDailyLimit)]
        charges = compute_days.get(day_index, ())
        outside_daily_limit = OutsideDailyLimitSpend(len(outside), sum(
            (_overlap(charge, start, end) for row, charge in charges
             if isinstance(row.daily_limit, OutsideDailyLimit)), Decimal(0)),
            tuple(dict.fromkeys(row.daily_limit.words for row in outside if isinstance(row.daily_limit, OutsideDailyLimit))))
        if bill is not None:
            kept_remaining = {key: period_cost(charges, start, end) for key, charges in hana_by_region.items()}
            for row in bill.usage_types:
                groups[spend_group(row.usage_type)] += row.usd
                kind = row.usage_type.partition('SpotUsage:')[2]
                region = usage_region(row.usage_type, 'SpotUsage:')
                if region is not None and (kind, region) in kept_remaining and row.quantity > 0:
                    kept = min(row.usd, kept_remaining[kind, region])
                    kept_remaining[kind, region] -= kept
                    groups[spend_group(row.usage_type)] -= kept
                    groups['kept-machine compute'] += kept
            groups['other'] += bill.actual_usd - sum(groups.values(), Decimal(0))
            excluded = _billed_outside_compute(bill, complete_by_start.get(start), charges, counted_spot.get(start, {}))
            outside_daily_limit = replace(outside_daily_limit, usd=excluded)
            covered = _covered_request_usd(_billed_request_usd(bill), intervals, start, end)
            include(ChargedInterval(start, end, bill.actual_usd - excluded - covered, 'AWS bill', 'reconciliation'))
            if excluded:
                include(ChargedInterval(start, end, excluded, _BILLED_OUTSIDE_LIMIT, 'reconciliation'))
            source = 'AWS bill'
        else:
            source = 'estimated from the newest bill' if newest is not None else 'estimated from configured prices'
            if newest is not None:
                idle = False
                if (key > newest.day and key not in saved_days and not any(row.at < end for row in open_gates)):
                    if exposures is None:
                        exposures = tuple(state.run_exposures(settings.observation_max_age_seconds))
                    idle = _uses_idle_bill_carry(key, start, end, newest, saved_days, exposures)
                for group in _carried_bill_groups(newest, idle=idle,
                        closure_copy_costs=tuple(completed_copy_costs.get(newest.period_start // 86400, {}).items())):
                    groups[group.group] += group.usd
                include(ChargedInterval(start, end, sum(groups.values(), Decimal(0)), 'newest bill non-compute', 'fixed'))
            else:
                groups['storage'] += period_cost(base_costs, start, end)
                for charge in base_costs:
                    include(charge)
            builder = (older_days if key not in estimate_days else estimate_older_days).get(day_index, ())
            groups[spend_group('SpotUsage:' + settings.instance_type)] += period_cost(builder, start, end)
            for charge in builder:
                include(charge)
            for reservation, charge in charges:
                if reservation.at <= stop:
                    groups[spend_group('SpotUsage:' + reservation.instance_type)] += _overlap(charge, start, end)
                    include(charge)
        if bill is None:
            for charge in hana:
                groups['storage' if charge.kind == 'fixed' else 'kept-machine compute'] += _overlap(charge, start, end)
                include(charge)
            for charge in copy_days.get(day_index, ()):
                groups['data transfer'] += charge.usd
                include(charge)
        for reservation in reservations:
            if isinstance(reservation.state, GateAbsent):
                continue
            if ((bill is None and newest is None) or
                    (reserve and gate_is_open(reservation))):
                allowance = _gate_allowance_charge(reservation)
                groups['other'] += allowance.usd
                include(allowance)
        days.append(DailySpend(key, source, tuple(SpendGroupCost(group, usd) for group, usd in groups.items()),
                              runs, query_usd, tuple(intervals), provisional_bill=bill is not None and bill.provisional,
                              outside_daily_limit=outside_daily_limit))
    return tuple(days)


def _add_idle_bill_carry(state: LedgerEvidence, costs: CostEstimate, settings: SpendingSettings,
                         readings: Sequence[ChargeRead],
                         latest: ChargeRead) -> CostEstimate:
    """Use the idle day estimate and keep any higher established charges."""
    carry = sum((row.usd for row in _carried_bill_groups(latest, idle=True)), Decimal(0))
    if carry <= 0:
        return costs
    saved_days = {row.day for row in readings if row.account_bill and row.period_end <= costs.at}
    exposures = tuple(state.run_exposures(settings.observation_max_age_seconds))
    known_costs = tuple(row for row in costs.intervals if row.kind != 'explorer')
    utc = ZoneInfo('UTC')
    zone = settings.accounting_zone
    month_start, _ = _month_bounds(datetime.fromtimestamp(costs.at, zone).date(), zone)
    extra: list[ChargedInterval] = []
    utc_month_start, _ = period_bounds(datetime.fromtimestamp(month_start, utc).date(), utc)
    for day_start, _ in _days(max(latest.period_end, utc_month_start), costs.at + 1, utc):
        day = datetime.fromtimestamp(day_start, utc).date().isoformat()
        day_end = day_start + 86400
        if day_end <= month_start or not _uses_idle_bill_carry(
                day, day_start, day_end, latest, saved_days, exposures):
            continue
        for start, end in _days(max(day_start, month_start), day_end, zone):
            if start > costs.at:
                break
            expected = carry * Decimal(end - start) / Decimal(86400)
            difference = expected - period_cost(known_costs, start, end)
            if difference > 0:
                extra.append(ChargedInterval(start, end, difference, 'carried resource usage from AWS bill', 'reconciliation'))
    daily, monthly = spending_periods(extra, zone)
    return replace(costs, daily=replace(costs.daily, usd=costs.daily.usd + daily.get(costs.daily.day, Decimal(0))),
                   monthly=replace(costs.monthly, usd=costs.monthly.usd + monthly.get(costs.monthly.month, Decimal(0))),
                   intervals=(*costs.intervals, *extra))


def _reserved_fixed_costs(state: LedgerEvidence, settings: SpendingSettings, costs: CostEstimate) -> tuple[Decimal, Decimal]:
    """Reserve each period's known fixed costs before the first resource allocation."""
    local = datetime.fromtimestamp(costs.at, settings.accounting_zone)
    inventory = max(state.inventories, key=lambda item: item.at)
    monthly = max(Decimal(0) if inventory.builder_removed else settings.fixed_usd_per_month,
                      sum((p.usd_per_month for p in inventory.resources), Decimal(0)))
    day_start, day_end = period_bounds(local.date(), settings.accounting_zone)
    denominator = Decimal(_month_seconds(costs.at, settings.accounting_zone))
    daily_accrued = sum((r.usd for r in costs.intervals if r.kind == "fixed" and r.source != "Hana storage"
                         and datetime.fromtimestamp(r.start, settings.accounting_zone).date() == local.date()), Decimal(0))
    monthly_accrued = sum((r.usd for r in costs.intervals if r.kind == "fixed" and r.source != "Hana storage"
                           and datetime.fromtimestamp(r.start, settings.accounting_zone).strftime("%Y-%m") == costs.monthly.month), Decimal(0))
    return (max(Decimal(0), monthly * Decimal(day_end - day_start) / denominator - daily_accrued),
            max(Decimal(0), monthly - monthly_accrued))


def gate_future_periods(state: LedgerEvidence, settings: SpendingSettings, now: int) -> tuple[dict[str, Decimal], dict[str, Decimal]]:
    """Reserve each open gate across all affected days and months."""
    daily: dict[str, Decimal] = {}
    monthly: dict[str, Decimal] = {}
    for reservation in state.gate_reservations:
        if isinstance(reservation.state, (GateAbsent, GateTerminated)):
            continue
        pending = replace(state, gate_reservations=[reservation])
        reserved_days, _months = spending_periods(
            gate_compute_intervals(pending, now, settings.box_minimum_seconds, reserve=True), settings.accounting_zone)
        accrued_days, _months = spending_periods(
            gate_compute_intervals(pending, now, settings.box_minimum_seconds), settings.accounting_zone)
        for day, reserved in reserved_days.items():
            cost = max(Decimal(0), reserved - accrued_days.get(day, Decimal(0)))
            daily[day] = daily.get(day, Decimal(0)) + cost
            monthly[day[:7]] = monthly.get(day[:7], Decimal(0)) + cost
        if reservation.at >= now:
            day = datetime.fromtimestamp(reservation.at, settings.accounting_zone).strftime('%Y-%m-%d')
            daily[day] = daily.get(day, Decimal(0)) + reservation.allowance_usd
            monthly[day[:7]] = monthly.get(day[:7], Decimal(0)) + reservation.allowance_usd
    return daily, monthly


def gate_future_costs(state: LedgerEvidence, settings: SpendingSettings, now: int) -> tuple[Decimal, Decimal]:
    """Return open reservations for the current accounting periods."""
    daily, monthly = gate_future_periods(state, settings, now)
    day = datetime.fromtimestamp(now, settings.accounting_zone).strftime('%Y-%m-%d')
    return daily.get(day, Decimal(0)), monthly.get(day[:7], Decimal(0))


@dataclass(frozen=True)
class _LimitAmount:
    adjusted_usage: Decimal
    adjustment: Decimal
    reserves: Decimal

    @property
    def limit_count(self) -> Decimal:
        return self.adjusted_usage + self.reserves


def _limit_amount(old_usage: Decimal, adjustment: Decimal, reserves: Decimal) -> _LimitAmount:
    return _LimitAmount(old_usage + adjustment, adjustment, reserves)


type _ReservationPeriod = tuple[Literal['daily', 'monthly'], str, _LimitAmount]


def _reservation_period_totals(state: LedgerEvidence, settings: SpendingSettings, now: int,
                               fixed: tuple[Decimal, Decimal], readings: Sequence[ChargeRead],
                               complete_days: Sequence[CompleteDayAmount], memory: _GatePricing | None = None, *,
                               daily_limit: DailyLimitScope = COUNTED_IN_DAILY_LIMIT,
                               ) -> Iterator[_ReservationPeriod]:
    """Calculate the spend and reserves for each period a gate can affect."""
    days = _gate_spend_days(state, settings, readings, now, reserve=True, memory=memory, complete_days=complete_days)
    intervals = tuple(charge for day in days for charge in day.intervals)
    zone = settings.accounting_zone
    today = datetime.fromtimestamp(now, zone).date().isoformat()
    daily, monthly = spending_periods(intervals, zone)
    outside = outside_daily_limit_sources(state.gate_reservations) | {_BILLED_OUTSIDE_LIMIT}
    outside |= frozenset(row.source for row in state.gpu_closure_copies if isinstance(row.daily_limit, OutsideDailyLimit))
    counted, _ = spending_periods(tuple(charge for charge in intervals if charge.source not in outside), zone)
    for day in daily if isinstance(daily_limit, CountedInDailyLimit) else ():
        if day >= today:
            bounds = period_bounds(date.fromisoformat(day), zone)
            adjustment = complete_day_adjustment(complete_days, intervals, state.gate_reservations, *bounds)
            yield 'daily', day, _limit_amount(counted.get(day, Decimal(0)), adjustment, fixed[0])
    for month, amount in monthly.items():
        if month >= today[:7]:
            bounds = _month_bounds(date.fromisoformat(month + '-01'), zone)
            adjustment = complete_day_adjustment(complete_days, intervals, state.gate_reservations, *bounds)
            yield 'monthly', month, _limit_amount(amount, adjustment, fixed[1])


def _reservation_limit_breach(totals: Iterable[_ReservationPeriod], settings: SpendingSettings, *,
                              examined: list[_ReservationPeriod] | None = None) -> LimitBreach | WithinLimits:
    for total in totals:
        if examined is not None:
            examined.append(total)
        period, key, amount = total
        limit = settings.daily_limit_usd if period == 'daily' else settings.monthly_limit_usd
        if amount.limit_count >= limit:
            return LimitBreach(period, key, amount.limit_count, limit)
    return WithinLimits()


def _gate_spending_start(now: int, zone: ZoneInfo) -> int:
    month = datetime.fromtimestamp(now, zone).date().replace(day=1)
    first, _ = period_bounds(month, zone)
    return first - first % 86400


def _gate_allowance_charge(row: GateReservation) -> ChargedInterval:
    allowance = gate_allowance(row)
    return ChargedInterval(row.at, row.at, allowance.usd,
                           'gate storage and transfer:' + row.attempt + ' (' + allowance.source + ')', 'fixed')


def _encode_gate_trial_total(total: tuple[Decimal, Decimal]) -> dict[str, str]:
    limit, usd = total
    return {'limit_usd': str(limit), 'usd': str(usd)}


def _decode_gate_trial_total(document: object) -> tuple[Decimal, Decimal]:
    amount = mapping(document)
    return money(text(amount, 'limit_usd')), money(text(amount, 'usd'))


@dataclass(frozen=True, slots=True)
class _GateStartBooking:
    number: int
    reservation: GateReservation

    def close_identity(self) -> str:
        """Identify the open booking that a close confirmed."""
        encoded = json.dumps(_encode_gate_reservation(self.reservation), sort_keys=True, separators=(',', ':'))
        return sha256(encoded.encode()).hexdigest()


def _with_open_gate_facts(booking: GateReservation, current: GateReservation) -> GateReservation:
    """Keep facts that do not affect the cost of an open booking."""
    return replace(booking, state=current.state, owner=current.owner, cleanup=current.cleanup,
                   client_token=current.client_token, running_started_at=current.running_started_at,
                   termination_observed_at=current.termination_observed_at,
                   termination_reason_code=current.termination_reason_code,
                   instance_last_seen_at=current.instance_last_seen_at, guest_boot_at=current.guest_boot_at,
                   spot_interruption_observed_at=current.spot_interruption_observed_at,
                   billing_stopped_at=current.billing_stopped_at)


@dataclass(frozen=True)
class _GateStartRecord:
    epoch: str
    revision: int
    last_booking_number: int
    spending_inputs: str
    as_of: int
    bookings: tuple[_GateStartBooking, ...]
    daily: Mapping[str, _LimitAmount]
    monthly: Mapping[str, _LimitAmount]
    trials: Mapping[str, tuple[Decimal, Decimal]]
    quota_refusals: tuple[GateQuotaRefusal, ...] = ()
    shared: dict[str, object] | None = None
    account_revision: str = ''

    def require_same_spending(self, previous: _GateStartRecord) -> None:
        """Allow only changes to the revision and non-spending facts of open bookings."""
        if self.revision >= previous.revision and len(self.bookings) == len(previous.bookings):
            bookings = tuple(replace(row, reservation=_with_open_gate_facts(row.reservation, old.reservation))
                             for row, old in zip(self.bookings, previous.bookings, strict=True))
            if replace(self, revision=previous.revision, bookings=bookings) == previous:
                return
        raise SpendingInputsChanged('Cost files changed during the spending check')

    def open_evidence(self) -> LedgerEvidence:
        return LedgerEvidence(gate_reservations=[row.reservation for row in self.bookings],
                              gate_quota_refusals=list(self.quota_refusals), gate_start_record=self)

    def with_open_evidence(self, state: LedgerEvidence) -> _GateStartRecord:
        changed = {row.attempt: row for row in state.gate_reservations}
        if len(changed) != len(self.bookings) or any(not gate_is_open(row) for row in changed.values()):
            raise LedgerUnavailable('the gate update must retain the open bookings')
        bookings = tuple(replace(row, reservation=changed[row.reservation.attempt]) for row in self.bookings)
        return replace(self, revision=self.revision + 1, bookings=bookings,
                       quota_refusals=tuple(state.gate_quota_refusals))

    def with_shared_evidence(self, state: LedgerEvidence) -> _GateStartRecord:
        shared = _encode(replace(state, gate_reservations=[], gate_quota_refusals=[], events=[], decision={},
                                 cost_explorer_reads=[]))
        candidate = replace(self, shared=shared)
        length = len(json.dumps(candidate.encode(), separators=(',', ':')).encode()) + 1
        return candidate if length <= _GATE_START_TARGET_BYTES else replace(self, shared=None)

    def totals_current(self, spending_revision: str, now: int, zone: ZoneInfo) -> bool:
        return (spending_revision == self.spending_inputs and now >= self.as_of and now // 86400 == self.as_of // 86400
                and datetime.fromtimestamp(now, zone).date() == datetime.fromtimestamp(self.as_of, zone).date())

    def encode(self) -> dict[str, object]:
        def periods(totals: Mapping[str, _LimitAmount]) -> dict[str, object]:
            return {key: {'adjusted_usage_usd': str(value.adjusted_usage),
                          'bill_adjustment_usd': str(value.adjustment), 'reserve_usd': str(value.reserves)}
                    for key, value in totals.items()}

        return {'version': _GATE_START_VERSION, 'epoch': self.epoch, 'revision': self.revision,
                'last_booking_number': self.last_booking_number, 'spending_inputs': self.spending_inputs,
                'as_of': self.as_of,
                'gate_reservations': [dict(_encode_gate_reservation(row.reservation), booking_number=row.number)
                                      for row in self.bookings],
                'gate_quota_refusals': _encode_gate_quota_refusals(self.quota_refusals),
                'shared_resources': self.shared,
                **({'account_revision': self.account_revision} if self.account_revision else {}),
                'spending_totals': {'daily': periods(self.daily), 'monthly': periods(self.monthly),
                    'trials': {trial: _encode_gate_trial_total(value) for trial, value in self.trials.items()}}}

    @classmethod
    def decode(cls, document: dict[str, object]) -> _GateStartRecord:
        if document.get('version') != _GATE_START_VERSION:
            raise LedgerUnavailable('unsupported gate start record version')
        maximum = nonnegative_integer(document, 'last_booking_number')
        bookings = tuple(_GateStartBooking(nonnegative_integer(item, 'booking_number'),
                                           _decode_gate_reservation(item, text(item, 'attempt')))
                         for item in rows(document, 'gate_reservations'))
        if (any(not 0 < row.number <= maximum or not gate_is_open(row.reservation) for row in bookings)
                or len({row.number for row in bookings}) != len(bookings)
                or len({row.reservation.attempt for row in bookings}) != len(bookings)):
            raise LedgerUnavailable('invalid gate start bookings')
        totals = mapping(document['spending_totals'])

        def periods(key: str) -> dict[str, _LimitAmount]:
            result: dict[str, _LimitAmount] = {}
            for period, raw in mapping(totals[key]).items():
                amount = mapping(raw)
                result[period] = _LimitAmount(conf.decimal(text(amount, 'adjusted_usage_usd')),
                    conf.decimal(text(amount, 'bill_adjustment_usd')), money(text(amount, 'reserve_usd')))
            return result

        active = {row.reservation.trial.trial_id for row in bookings if isinstance(row.reservation.trial, GateTrialBudget)}
        trials = {trial: _decode_gate_trial_total(value) for trial, value in mapping(totals['trials']).items()
                  if trial in active}
        return cls(text(document, 'epoch'), nonnegative_integer(document, 'revision'), maximum,
                   text(document, 'spending_inputs'), instant(document, 'as_of'), bookings,
                   periods('daily'), periods('monthly'), trials, _decode_gate_quota_refusals(document),
                   mapping(document['shared_resources']) if document.get('shared_resources') is not None else None,
                   text(document, 'account_revision') if 'account_revision' in document else '')


@dataclass(frozen=True)
class _PreparedGateStart:
    inputs: _GateStartInputs
    record: _GateStartRecord
    ended: tuple[_GateStartBooking, ...]
    account: dict[str, object]


@dataclass(frozen=True)
class _GateBookingProjection:
    reason: str
    record: _GateStartRecord | None = None
    inputs: _GateStartInputs | None = None
    breach: LimitBreach | None = None
    availability_totals: _AvailabilityTotals | None = None


def _encode_gate_account(state: LedgerEvidence) -> dict[str, object]:
    document = _encode(replace(state, gate_reservations=[], gate_quota_refusals=[]))
    if state.gate_archive_allowances:
        document['archive_allowances'] = {str(key): str(value) for key, value in state.gate_archive_allowances.items()}
    _ = _decode(document)
    return document


@dataclass
class _SpendingHistory:
    """Keep one account revision and the last selection of ended bookings."""

    version: _GateHistoryVersion
    epoch: str
    account_revision: str
    account: LedgerEvidence | None = None
    selection: tuple[int, frozenset[int], int, tuple[tuple[int, int], ...], frozenset[str]] | None = None
    ended: tuple[_GateStartBooking, ...] = ()


@dataclass(frozen=True)
class CpuTrialScope:
    mode: str

    def includes(self, row: GateReservation) -> bool:
        return row.mode == self.mode


@dataclass(frozen=True)
class TrialAttempts:
    attempts: frozenset[str]

    def includes(self, row: GateReservation) -> bool:
        return row.attempt in self.attempts


@dataclass(frozen=True)
class _ReportBooking:
    number: int
    attempt: str
    start: int
    end: int
    region: str
    outcome: str
    body: str


@dataclass(frozen=True)
class FinishedReportDay[Day]:
    day: str
    value: Day


@dataclass(frozen=True)
class ReportDayNeedsCalculation:
    day: str
    digest: str


@dataclass(frozen=True)
class ReportDayInputs:
    settings: SpendingSettings
    now: int
    readings: tuple[ChargeRead, ...]
    estimate_days: frozenset[str]
    versions: tuple[tuple[Path, _SpendingFileVersion | _SpendingFileMissing], ...]


class _ReportPriceChange(Enum):
    RETRY = 'retry'
    SHOW_WITHOUT_SAVING = 'show without saving'


@dataclass(frozen=True)
class _ReportDayWindow:
    first: int
    attempts: Sequence[str] = ()
    journal_ends: Mapping[str, int] = field(default_factory=dict[str, int])


@dataclass(frozen=True)
class ReportDaysNeedFullRead:
    """Evidence crosses day boundaries or the launch index cannot supply the report rows."""


@dataclass(frozen=True)
class _UseCurrentSpotPrices:
    """Use the pricing cache or read the current prices from disk."""


_USE_CURRENT_SPOT_PRICES = _UseCurrentSpotPrices()

type _ReportLaunchRows = tuple[dict[str, object], ...]
type _BuildLaunchHistory = tuple[_ReportLaunchRows, GateLaunchHistory | ReportDaysNeedFullRead]


@dataclass(frozen=True)
class _ReportDaySelection[Day]:
    evidence: LedgerEvidence
    kept: dict[str, Day]
    pruned_attempts: frozenset[str]
    price_settings: _GatePriceSettings
    launches: Mapping[str, _GateLaunch]
    spot_prices: tuple[RegionalSpotPrice, ...]


def _report_digest(*values: object) -> str:
    return sha256(repr(values).encode()).hexdigest()


# Keep the JSON spelling of each value. SQLite converts large numbers if we use json_each.value.
PACKED_ACCOUNT_SCHEMA = (
    """CREATE TABLE account_parts (
        id INTEGER PRIMARY KEY, epoch TEXT NOT NULL, name TEXT NOT NULL, value TEXT NOT NULL)""",
    """CREATE INDEX account_field ON account_parts(epoch, name, octet_length(value))""",
    """CREATE TABLE account_revision_ids (
        id INTEGER PRIMARY KEY, epoch TEXT NOT NULL, revision TEXT NOT NULL, UNIQUE(epoch, revision))""",
    """CREATE TABLE account_revision_parts (
        revision_id INTEGER NOT NULL, position INTEGER NOT NULL, part_id INTEGER NOT NULL,
        PRIMARY KEY(revision_id, position)) WITHOUT ROWID""",
    """CREATE VIEW account_revisions AS
        SELECT r.epoch, r.revision, (SELECT '{' || coalesce(group_concat(
            p.name || ':' || p.value, ',' ORDER BY m.position), '') || '}'
            FROM account_revision_parts m JOIN account_parts p ON p.id = m.part_id
            WHERE m.revision_id = r.id) AS evidence
        FROM account_revision_ids r""",
    """CREATE TRIGGER account_revision_insert INSTEAD OF INSERT ON account_revisions BEGIN
        INSERT INTO account_revision_ids(epoch, revision) VALUES (new.epoch, new.revision);
        INSERT INTO account_parts(epoch, name, value)
            SELECT new.epoch, f.name, f.value FROM (
                SELECT CASE WHEN substr(fullkey, 3, 1) = '"' THEN substr(fullkey, 3) ELSE json_quote(key) END AS name,
                       new.evidence -> fullkey AS value FROM json_each(new.evidence)
            ) f WHERE NOT EXISTS (
                SELECT 1 FROM account_parts p WHERE p.epoch = new.epoch AND p.name = f.name
                AND octet_length(p.value) = octet_length(f.value) AND p.value = f.value);
        INSERT INTO account_revision_parts
            SELECT r.id, e.id, p.id FROM json_each(new.evidence) e
            JOIN account_revision_ids r ON r.epoch = new.epoch AND r.revision = new.revision
            -- Read each JSON field once before looking for its stored value.
            CROSS JOIN account_parts p ON p.epoch = new.epoch
                AND p.name = CASE WHEN substr(e.fullkey, 3, 1) = '"' THEN substr(e.fullkey, 3) ELSE json_quote(e.key) END
                AND octet_length(p.value) = octet_length(new.evidence -> e.fullkey)
                AND p.value = new.evidence -> e.fullkey;
    END""",
)


# Each change of a booking row removes the save. A program that does not know the save also removes it.
_ENDED_BOOKING_TRIGGERS = {f'ended_booking_{change.lower()}': change for change in ('INSERT', 'UPDATE', 'DELETE')}
_ENDED_BOOKING_SUMMARY_SCHEMA = (
    """CREATE TABLE IF NOT EXISTS ended_booking_summary (
        epoch TEXT PRIMARY KEY NOT NULL, bookings INTEGER NOT NULL, last_number INTEGER NOT NULL,
        longest_seconds INTEGER NOT NULL, checksum TEXT NOT NULL)""",
    *(f"""CREATE TRIGGER IF NOT EXISTS {name} AFTER {change} ON bookings BEGIN
        DELETE FROM ended_booking_summary;
    END""" for name, change in _ENDED_BOOKING_TRIGGERS.items()),
)


_BOOKING_GROUP_SIZE = 1024


class _GateBookingHistory:
    def __init__(self, directory: Path) -> None:
        self.path: Path = directory / GATE_BOOKING_HISTORY_NAME

    def write(self, epoch: str, bookings: Sequence[_GateStartBooking], *, account: dict[str, object] | None = None,
              source: tuple[int, _GateStartBooking] | None = None) -> None:
        """Save the outcome for the open booking that supplied its evidence."""
        values: list[tuple[str, str, int, str, str, int, int, int, str, str, str, str]] = []
        for booking in bookings:
            reservation = booking.reservation
            state = reservation.state
            if not isinstance(state, (GateAbsent, GateTerminated)):
                raise LedgerUnavailable('an open booking cannot enter ended history')
            start = reservation.at
            outcome = 'absent' if isinstance(state, GateAbsent) else 'terminated'
            seconds = 0 if isinstance(state, GateAbsent) else max(0, state.at - start)
            body = _encode_gate_reservation(reservation)
            if source is not None:
                body.update(close_revision=source[0], close_identity=source[1].close_identity())
            values.append((f'{epoch}:{booking.number}', epoch, booking.number, reservation.attempt, reservation.placement_claim,
                           start, state.at, seconds, reservation.region, reservation.instance_type, outcome,
                           json.dumps(body, separators=(',', ':'))))
        try:
            with closing(sqlite3.connect(self.path)) as db, db:
                db.execute('PRAGMA synchronous=FULL').close()
                db.execute('''CREATE TABLE IF NOT EXISTS bookings (
                    booking_id TEXT PRIMARY KEY NOT NULL,
                    epoch TEXT NOT NULL,
                    booking_number INTEGER NOT NULL,
                    attempt TEXT NOT NULL,
                    placement_claim TEXT NOT NULL,
                    usage_start INTEGER NOT NULL,
                    usage_end INTEGER NOT NULL,
                    seconds INTEGER NOT NULL,
                    region TEXT NOT NULL,
                    instance_type TEXT NOT NULL,
                    outcome TEXT NOT NULL CHECK (outcome IN ('absent', 'terminated')),
                    reservation TEXT NOT NULL,
                    UNIQUE (epoch, attempt)
                )''').close()
                db.execute('CREATE INDEX IF NOT EXISTS booking_claim ON bookings (epoch, placement_claim)').close()
                db.execute('CREATE INDEX IF NOT EXISTS booking_usage_end ON bookings (epoch, usage_end)').close()
                db.execute('''CREATE INDEX IF NOT EXISTS booking_trial ON bookings
                    (epoch, json_extract(reservation, '$.trial.trial_id'), booking_number)''').close()
                db.execute('''CREATE INDEX IF NOT EXISTS booking_mode ON bookings
                    (epoch, coalesce(json_extract(reservation, '$.mode'), ''), booking_number)''').close()
                db.execute('BEGIN IMMEDIATE').close()
                # A trigger from an earlier write needs the summary table before a booking row changes.
                for statement in _ENDED_BOOKING_SUMMARY_SCHEMA:
                    db.execute(statement).close()
                db.executemany('''INSERT INTO bookings VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(booking_id) DO UPDATE SET usage_start = excluded.usage_start,
                        usage_end = excluded.usage_end, seconds = excluded.seconds,
                        region = excluded.region, instance_type = excluded.instance_type,
                        outcome = excluded.outcome, reservation = excluded.reservation
                    WHERE coalesce(json_extract(bookings.reservation, '$.close_revision'), -1)
                        < json_extract(excluded.reservation, '$.close_revision')
                    AND json_extract(bookings.reservation, '$.close_identity')
                        IS NOT json_extract(excluded.reservation, '$.close_identity')''', values).close()
                self._save_summary(db, epoch)
                if account is not None:
                    db.execute('''CREATE TABLE IF NOT EXISTS account_evidence (
                        epoch TEXT PRIMARY KEY NOT NULL, evidence TEXT NOT NULL
                    )''').close()
                    db.execute('INSERT INTO account_evidence VALUES (?, ?)',
                               (epoch, json.dumps(account, separators=(',', ':')))).close()
            sync_folder(self.path.parent)
        except (OSError, sqlite3.Error) as error:
            raise LedgerUnavailable(f'ended booking history is unavailable: {error}') from error

    @staticmethod
    def _save_summary(db: sqlite3.Connection, epoch: str) -> None:
        """Save the count and the longest box time in the transaction that changes the bookings."""
        with closing(db.execute('''SELECT count(DISTINCT booking_number), coalesce(max(booking_number), 0),
                coalesce(max(usage_end - usage_start) FILTER (WHERE outcome = 'terminated'), 0)
                FROM bookings WHERE epoch = ? AND booking_number >= 1''', (epoch,))) as cursor:
            summary = cast(tuple[int, int, int], cursor.fetchone())
        db.execute('INSERT OR REPLACE INTO ended_booking_summary VALUES (?, ?, ?, ?, ?)',
                   (epoch, *summary, _report_digest(epoch, *summary))).close()

    @contextmanager
    def _reader(self) -> Generator[sqlite3.Connection]:
        try:
            uri = self.path.resolve().as_uri() + '?mode=ro'
            with closing(sqlite3.connect(uri, uri=True)) as db:
                yield db
        except (OSError, sqlite3.Error) as error:
            raise LedgerUnavailable(f'ended booking history is unavailable: {error}') from error

    @staticmethod
    def _saved_longest_seconds(db: sqlite3.Connection, record: _GateStartRecord,
                               open_numbers: frozenset[int]) -> int | None:
        """Return the saved longest box time, or None if the save does not prove that history is complete."""
        # If a trigger is absent, a booking row can change and the save can stay.
        try:
            with closing(db.execute('SELECT bookings, last_number, longest_seconds, checksum FROM ended_booking_summary'
                                    + ' WHERE epoch = ? AND (SELECT count(*) FROM sqlite_schema'
                                    + " WHERE type = 'trigger' AND tbl_name = 'bookings'"
                                    + ' AND name IN (SELECT value FROM json_each(?))) = ?',
                                    (record.epoch, json.dumps(list(_ENDED_BOOKING_TRIGGERS)),
                                     len(_ENDED_BOOKING_TRIGGERS)))) as cursor:
                saved = cast(tuple[object, object, object, object] | None, cursor.fetchone())
        except sqlite3.DatabaseError:
            return None
        match saved:
            case (int(bookings), int(last_number), int(longest_seconds), str(checksum)):
                if (checksum != _report_digest(record.epoch, bookings, last_number, longest_seconds)
                        or last_number > record.last_booking_number):
                    return None
            case _:
                return None
        with closing(db.execute('SELECT count(*) FROM bookings WHERE booking_id IN (SELECT value FROM json_each(?))',
                                (json.dumps([f'{record.epoch}:{number}' for number in open_numbers]),))) as cursor:
            open_in_history, = cast(tuple[int], cursor.fetchone())
        complete = bookings - open_in_history + len(open_numbers) == record.last_booking_number
        return longest_seconds if complete else None

    def _require_coverage(self, db: sqlite3.Connection, record: _GateStartRecord,
                          open_numbers: frozenset[int]) -> int | None:
        """Refuse missing ended bookings. Return the longest box time, or None after a full count."""
        longest_seconds = self._saved_longest_seconds(db, record, open_numbers)
        if longest_seconds is not None:
            return longest_seconds
        # A close can commit history before it removes the open booking from JSON.
        parameters = record.epoch, record.last_booking_number, json.dumps(sorted(open_numbers))
        visible = 'epoch = ? AND booking_number BETWEEN 1 AND ? AND booking_number NOT IN (SELECT value FROM json_each(?))'
        with closing(db.execute('SELECT count(DISTINCT booking_number) FROM bookings WHERE ' + visible,
                                parameters)) as cursor:
            count, = cast(tuple[int], cursor.fetchone())
        if count + len(open_numbers) != record.last_booking_number:
            raise LedgerUnavailable('the gate start record has missing ended bookings')
        return None

    def require_ended_bookings(self, record: _GateStartRecord) -> None:
        """Refuse a start record with missing ended bookings, without a read of their contents."""
        with self._reader() as db:
            db.execute('BEGIN').close()
            _ = self._require_coverage(db, record, frozenset(row.number for row in record.bookings))

    def report_bookings(self, record: _GateStartRecord, since: int,
                        attempts: Sequence[str], *, include_absent: bool) -> tuple[_ReportBooking, ...]:
        open_numbers = frozenset(row.number for row in record.bookings)
        with self._reader() as db:
            db.execute('BEGIN').close()
            eligible = 'epoch = ? AND booking_number BETWEEN 1 AND ?'
            params = (record.epoch, record.last_booking_number)
            _ = self._require_coverage(db, record, open_numbers)
            fields = 'booking_number, attempt, usage_start, usage_end, region, outcome, reservation'
            base = f'SELECT {fields} FROM bookings WHERE ' + eligible
            if include_absent:
                cursor = db.execute(base + ' ORDER BY booking_number', params)
            else:
                live_days = base + " AND outcome = 'terminated' AND usage_end >= ?"
                launch_days = base + " AND outcome = 'terminated' AND attempt IN (SELECT value FROM json_each(?))"
                cursor = db.execute(live_days + ' UNION ' + launch_days + ' ORDER BY booking_number',
                                    (*params, since, *params, json.dumps(attempts)))
            with closing(cursor):
                return tuple(_ReportBooking(*row)
                             for row in cast(Iterable[tuple[int, str, int, int, str, str, str]], cursor)
                             if row[0] not in open_numbers)

    def kept_days[Day](self, epoch: str, kind: str, keys: Mapping[str, str],
                       decode: Callable[[object], Day]) -> tuple[FinishedReportDay[Day] | ReportDayNeedsCalculation, ...]:
        with self._reader() as db:
            db.execute('BEGIN').close()
            schema, = cast(tuple[int], db.execute('PRAGMA user_version').fetchone())
            if schema == 0:
                return tuple(ReportDayNeedsCalculation(day, key) for day, key in keys.items())
            if schema != 1:
                raise LedgerUnavailable('unsupported kept report day format')
            values: list[FinishedReportDay[Day] | ReportDayNeedsCalculation] = []
            with closing(db.execute('SELECT day, digest, body, checksum FROM kept_report_day WHERE epoch = ?'
                                    + ' AND kind = ? AND day IN (SELECT value FROM json_each(?))',
                                    (epoch, kind, json.dumps(list(keys))))) as cursor:
                saved = {day: (key, body, checksum) for day, key, body, checksum
                         in cast(Iterable[tuple[str, str, str, str]], cursor)}
            for day, key in keys.items():
                row = saved.get(day)
                if row is None:
                    values.append(ReportDayNeedsCalculation(day, key))
                    continue
                saved_key, body, checksum = row
                if checksum != _report_digest(day, saved_key, body):
                    raise LedgerUnavailable('invalid kept report day')
                if saved_key == key:
                    values.append(FinishedReportDay(day, decode(cast(object, json.loads(body)))))
                else:
                    values.append(ReportDayNeedsCalculation(day, key))
            return tuple(values)

    def save_report_days(self, epoch: str, kind: str, days: Mapping[str, tuple[str, str]]) -> None:
        if not days:
            return
        try:
            uri = self.path.resolve().as_uri() + '?mode=rw'
            with closing(sqlite3.connect(uri, uri=True, timeout=0.05)) as db, db:
                db.execute('BEGIN IMMEDIATE').close()
                schema, = cast(tuple[int], db.execute('PRAGMA user_version').fetchone())
                if schema == 0:
                    db.execute('''CREATE TABLE kept_report_day (
                        epoch TEXT NOT NULL, kind TEXT NOT NULL, day TEXT NOT NULL, digest TEXT NOT NULL,
                        body TEXT NOT NULL, checksum TEXT NOT NULL, PRIMARY KEY (epoch, kind, day))''').close()
                    db.execute('PRAGMA user_version = 1').close()
                elif schema != 1:
                    raise LedgerUnavailable('unsupported kept report day format')
                db.executemany('''INSERT INTO kept_report_day VALUES (?, ?, ?, ?, ?, ?)
                    ON CONFLICT(epoch, kind, day) DO UPDATE SET digest=excluded.digest, body=excluded.body,
                    checksum=excluded.checksum''',
                    ((epoch, kind, day, key, body, _report_digest(day, key, body))
                     for day, (key, body) in days.items())).close()
        except sqlite3.OperationalError as error:
            if error.sqlite_errorcode in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED):
                return
            raise LedgerUnavailable(f'cannot save report days: {error}') from error
        except (OSError, sqlite3.Error) as error:
            raise LedgerUnavailable(f'cannot save report days: {error}') from error

    def write_account(self, epoch: str, document: dict[str, object]) -> str:
        """Store a revision that becomes visible when JSON selects it."""
        revision = uuid4().hex
        try:
            with closing(sqlite3.connect(self.path.resolve().as_uri() + '?mode=rw', uri=True)) as db, db:
                db.execute('PRAGMA synchronous=FULL').close()
                db.execute('BEGIN IMMEDIATE').close()
                if db.execute("SELECT 1 FROM sqlite_schema WHERE name='account_revisions'").fetchone() is None:
                    for statement in PACKED_ACCOUNT_SCHEMA:
                        db.execute(statement).close()
                db.execute('INSERT INTO account_revisions VALUES (?, ?, ?)',
                           (epoch, revision, json.dumps(document, separators=(',', ':')))).close()
        except (OSError, sqlite3.Error) as error:
            raise LedgerUnavailable(f'account history is unavailable: {error}') from error
        return revision

    def keep_reconciliations(self, record: _GateStartRecord, readings: list[CostReconciliation]) -> str:
        """Save each corrected floor in its original account row."""
        account = self.account(record)
        if [row.established_days for row in account.reconciliations] == [row.established_days for row in readings]:
            return record.account_revision
        account.reconciliations = readings
        return self.write_account(record.epoch, _encode_gate_account(account))

    @staticmethod
    def _account_row(db: sqlite3.Connection, record: _GateStartRecord, expression: str = 'evidence') -> str | None:
        if record.account_revision:
            statement = f'SELECT {expression} FROM account_revisions WHERE epoch = ? AND revision = ?'
            keys = (record.epoch, record.account_revision)
        else:
            statement = f'SELECT {expression} FROM account_evidence WHERE epoch = ?'
            keys = (record.epoch,)
        with closing(db.execute(statement, keys)) as cursor:
            row = cast(tuple[str | None] | None, cursor.fetchone())
        if row is None:
            raise LedgerUnavailable('the start record has no account evidence')
        return row[0]

    @staticmethod
    def _decode_allowances(value: object) -> dict[int, Decimal]:
        return {int(number): money(str(amount)) for number, amount in mapping(value).items()}

    def _archive_allowances(self, db: sqlite3.Connection, record: _GateStartRecord) -> dict[int, Decimal]:
        if not record.account_revision:
            return {}
        saved = self._account_row(db, record, "json_extract(evidence, '$.archive_allowances')")
        return self._decode_allowances(cast(object, json.loads(saved))) if saved is not None else {}

    def read(self, record: _GateStartRecord) -> tuple[_GateStartBooking, ...]:
        """Read confirmed bookings that the start record no longer holds open."""
        return tuple(self.ended_bookings(record))

    def ended_bookings(self, record: _GateStartRecord) -> Iterator[_GateStartBooking]:
        open_numbers = frozenset(row.number for row in record.bookings)
        count = len(open_numbers)
        with self._reader() as db:
            allowances = self._archive_allowances(db, record)
            for number, attempt, body in self._booking_rows(db, record, open_numbers, '1', ()):
                yield self._booking(number, attempt, body, allowances.get(number))
                count += 1
        if count != record.last_booking_number:
            raise LedgerUnavailable('the gate start record has missing ended bookings')

    def closed_booking(self, epoch: str, booking: _GateStartBooking) -> _GateStartBooking | None:
        """Read the first confirmed outcome for the given booking."""
        with self._reader() as db:
            with closing(db.execute('SELECT attempt, reservation FROM bookings WHERE booking_id = ?',
                                    (f'{epoch}:{booking.number}',))) as cursor:
                row = cast(tuple[str, str] | None, cursor.fetchone())
        if row is None:
            return None
        attempt, body = row
        if attempt != booking.reservation.attempt:
            raise LedgerUnavailable('the ended booking names a different attempt')
        document = mapping(cast(object, json.loads(body)))
        if document.get('close_identity') != booking.close_identity():
            return None
        return self._booking(booking.number, attempt, body)

    def for_spending(self, record: _GateStartRecord, settings: SpendingSettings, now: int,
                     readings: Sequence[ChargeRead], trials: set[str],
                     reconciliations: Sequence[CostReconciliation], *,
                     saved: _SpendingHistory | None = None) -> tuple[_GateStartBooking, ...]:
        """Read the ended bookings that affect spending or a reconciliation floor."""
        start = _gate_spending_start(now, settings.accounting_zone)
        bills = _shown_bills(readings, now)
        today = datetime.fromtimestamp(now, settings.accounting_zone).date()
        day_start, _ = period_bounds(today, settings.accounting_zone)
        # A bill that overlaps the current accounting day still needs the gate hours.
        while start + 86400 <= day_start and datetime.fromtimestamp(start, UTC).date().isoformat() in bills:
            start += 86400
        amounts = {(row.period_start, row.period_end): row.actual_usd for row in bills.values()}
        # A floor above its bill needs the boxes of its own period only, not each box since that period.
        floor_periods = tuple(sorted({(row.period_start, row.period_end) for row in reconciliations
                                      if row.period_start < start and _allowance_floor_exceeds_bill(row, amounts)}))

        open_numbers = frozenset(row.number for row in record.bookings)
        selection = record.last_booking_number, open_numbers, start, floor_periods, frozenset(trials)
        if saved is not None and saved.selection == selection:
            return saved.ended
        with self._reader() as db:
            db.execute('BEGIN').close()
            allowances = self._archive_allowances(db, record)
            longest_seconds = self._require_coverage(db, record, open_numbers)
            selected = self._spending_bookings(db, record, open_numbers, 'outcome = ? AND usage_end >= ?',
                                               ('terminated', start))
            for left, right in floor_periods:
                condition, values = 'outcome = ? AND usage_end >= ? AND usage_start < ?', ('terminated', left, right)
                if longest_seconds is not None:
                    # A box that starts before the period end cannot end later than this limit.
                    condition, values = condition + ' AND usage_end < ?', (*values, right + longest_seconds)
                selected.update(self._spending_bookings(db, record, open_numbers, condition, values))
            for trial in trials:
                selected.update(self._spending_bookings(db, record, open_numbers,
                    "json_extract(reservation, '$.trial.trial_id') = ?", (trial,)))
        ended = tuple(self._archive_allowance(selected[number], allowances.get(number)) for number in sorted(selected))
        if saved is not None:
            saved.selection = selection
            saved.ended = ended
        return ended

    def for_report(self, record: _GateStartRecord, since: int, attempts: Sequence[str], *,
                   page: _PageLedgerReads | None = None) -> tuple[_GateStartBooking, ...]:
        """Read closed boxes that overlap the report or have a launch in its window."""
        open_numbers = frozenset(row.number for row in record.bookings)
        with self._reader() as db:
            db.execute('BEGIN').close()
            if page is None:
                allowances = self._archive_allowances(db, record)
                selected = self._spending_bookings(db, record, open_numbers, 'outcome = ? AND usage_end >= ?',
                                                   ('terminated', since))
            else:
                allowances = page.account(self, record).gate_archive_allowances
                selected = page.report_rows(self, db, record, open_numbers, since)
            selected_attempts = {row.reservation.attempt for row in selected.values()}
            remaining = set(attempts) - selected_attempts - {row.reservation.attempt for row in record.bookings}
            if remaining:
                selected.update(self._spending_bookings(db, record, open_numbers,
                    "outcome = 'terminated' AND attempt IN (SELECT value FROM json_each(?))", (_json_list(remaining),)))
        return tuple(self._archive_allowance(selected[number], allowances.get(number)) for number in sorted(selected))

    def for_box_hours(self, record: _GateStartRecord, since: int, before: int, *,
                      page: _PageLedgerReads | None = None) -> tuple[_GateStartBooking, ...]:
        """Read terminated boxes whose billable time overlaps the report window."""
        open_numbers = frozenset(row.number for row in record.bookings)
        report = page.report_before if page is not None and page.record == record else None
        found = {} if report is None or page is None else page.ended.copy()
        with self._reader() as db:
            found.update(self._spending_bookings(db, record, open_numbers,
                "outcome = 'terminated' AND usage_end > ? AND usage_start < ?"
                + ('' if report is None else ' AND usage_end < ?'),
                (since, before) if report is None else (since, before, report)))
        return tuple(found.values())

    def _spending_bookings(self, db: sqlite3.Connection, record: _GateStartRecord, open_numbers: frozenset[int],
                           condition: str, values: tuple[str | int, ...]) -> dict[int, _GateStartBooking]:
        return {number: self._booking(number, attempt, body)
                for number, attempt, body in self._booking_rows(
                    db, record, open_numbers, 'booking_number >= 1 AND (' + condition + ')', values)}

    @staticmethod
    def _booking_rows(db: sqlite3.Connection, record: _GateStartRecord, open_numbers: frozenset[int],
                      condition: str, values: tuple[str | int, ...]) -> Iterator[tuple[int, str, str]]:
        with closing(db.execute('SELECT booking_number, attempt, reservation FROM bookings '
                                + 'WHERE epoch = ? AND booking_number <= ? AND ' + condition
                                + ' ORDER BY booking_number', (record.epoch, record.last_booking_number, *values))) as cursor:
            while group := cast(list[tuple[int, str, str]], cursor.fetchmany(_BOOKING_GROUP_SIZE)):
                yield from (row for row in group if row[0] not in open_numbers)

    def trial_bookings(self, record: _GateStartRecord, trial_id: str) -> tuple[_GateStartBooking, ...]:
        """Read the ended bookings of one trial in booking order."""
        open_numbers = frozenset(row.number for row in record.bookings)
        with self._reader() as db:
            allowances = self._archive_allowances(db, record)
            selected = self._spending_bookings(db, record, open_numbers,
                "json_extract(reservation, '$.trial.trial_id') = ?", (trial_id,))
        return tuple(self._archive_allowance(selected[number], allowances.get(number)) for number in sorted(selected))

    def selected_trial_bookings(self, record: _GateStartRecord,
                                selection: CpuTrialScope | TrialAttempts) -> tuple[_GateStartBooking, ...]:
        open_numbers = frozenset(row.number for row in record.bookings)
        with self._reader() as db:
            db.execute('BEGIN').close()
            allowances = self._archive_allowances(db, record)
            _ = self._require_coverage(db, record, open_numbers)
            if isinstance(selection, CpuTrialScope):
                selected = self._spending_bookings(db, record, open_numbers,
                    "coalesce(json_extract(reservation, '$.mode'), '') = ?", (selection.mode,))
            else:
                selected = self._spending_bookings(db, record, open_numbers,
                    'attempt IN (SELECT value FROM json_each(?))', (_json_list(sorted(selection.attempts)),))
        return tuple(self._archive_allowance(selected[number], allowances.get(number)) for number in sorted(selected))

    def ended_attempt(self, record: _GateStartRecord, attempt: str) -> GateReservation | None:
        """Find one ended attempt in the epoch and range of the start record."""
        booking = self.ended_booking(record, attempt)
        return booking.reservation if booking is not None else None

    def ended_booking(self, record: _GateStartRecord, attempt: str) -> _GateStartBooking | None:
        with self._reader() as db:
            with closing(db.execute('SELECT booking_number, reservation FROM bookings WHERE epoch = ?'
                                    + ' AND attempt = ? AND booking_number <= ?',
                                    (record.epoch, attempt, record.last_booking_number))) as cursor:
                row = cast(tuple[int, str] | None, cursor.fetchone())
            if row is None:
                return None
            number, body = row
            return self._booking(number, attempt, body, self._archive_allowances(db, record).get(number))

    def ended_claims(self, record: _GateStartRecord, claim: str) -> tuple[_GateStartBooking, ...]:
        open_numbers = frozenset(row.number for row in record.bookings)
        with self._reader() as db:
            allowances = self._archive_allowances(db, record)
            # SQLite reads each booking of the epoch if one SELECT has both conditions.
            base = 'SELECT booking_number, attempt, reservation FROM bookings WHERE epoch = ? AND booking_number <= ? AND '
            params = (record.epoch, record.last_booking_number, claim)
            with closing(db.execute(base + 'attempt = ? UNION ' + base + 'placement_claim = ? ORDER BY booking_number',
                                    (*params, *params))) as cursor:
                values = cast(list[tuple[int, str, str]], cursor.fetchall())
        return tuple(self._booking(number, attempt, body, allowances.get(number)) for number, attempt, body in values
                     if number not in open_numbers)

    @staticmethod
    def _booking(number: int, attempt: str, body: str, allowance: Decimal | None = None) -> _GateStartBooking:
        document = mapping(cast(object, json.loads(body)))
        reservation = _decode_gate_reservation(document, text(document, 'attempt'))
        if reservation.attempt != attempt or gate_is_open(reservation):
            raise LedgerUnavailable('invalid ended booking')
        return _GateBookingHistory._archive_allowance(_GateStartBooking(number, reservation), allowance)

    @staticmethod
    def _archive_allowance(booking: _GateStartBooking, allowance: Decimal | None) -> _GateStartBooking:
        if allowance is None:
            return booking
        reservation = booking.reservation
        priced = (GateAllowance(allowance, 'Hana archive measured size')
                  if isinstance(reservation.state, GateTerminated) else reservation.booked_allowance)
        return replace(booking, reservation=replace(reservation, allowance_usd=allowance, booked_allowance=priced))

    def account(self, record: _GateStartRecord) -> LedgerEvidence:
        """Read the account evidence used to prepare spending outside the lock."""
        with self._reader() as db:
            saved = self._account_row(db, record)
        if saved is None:
            raise LedgerUnavailable('the start record has no account evidence')
        document = mapping(cast(object, json.loads(saved)))
        state = _decode(document)
        state.gate_archive_allowances = self._decode_allowances(document.get('archive_allowances', {}))
        return state


@dataclass
class _PageLedgerReads:
    """Share the account and overlapping bookings for one AWS page."""

    path: Path
    record: _GateStartRecord | None = None
    evidence: LedgerEvidence | None = None
    report_before: int | None = None
    ended: dict[int, _GateStartBooking] = field(default_factory=dict)

    def account(self, history: _GateBookingHistory, record: _GateStartRecord) -> LedgerEvidence:
        if self.evidence is None or self.record != record:
            self.evidence = history.account(record)
            self.record = record
            self.report_before = None
            self.ended.clear()
        return self.evidence

    def report_rows(self, history: _GateBookingHistory, db: sqlite3.Connection, record: _GateStartRecord,
                    open_numbers: frozenset[int], since: int) -> dict[int, _GateStartBooking]:
        previous = self.report_before
        if previous is None or since < previous:
            self.ended.update(history._spending_bookings(db, record, open_numbers,  # pyright: ignore[reportPrivateUsage]
                "outcome = 'terminated' AND usage_end >= ?" + ('' if previous is None else ' AND usage_end < ?'),
                (since,) if previous is None else (since, previous)))
            self.report_before = since
            return self.ended.copy()
        return {number: row for number, row in self.ended.items()
                if isinstance(row.reservation.state, GateTerminated) and row.reservation.state.at >= since}


_page_ledger_reads = ContextVar[_PageLedgerReads | None]('page_ledger_reads', default=None)


@contextmanager
def page_ledger_reads(directory: Path) -> Generator[None]:
    """Share ledger reads during one page publication."""
    token = _page_ledger_reads.set(_PageLedgerReads((directory / GATE_BOOKING_HISTORY_NAME).absolute()))
    try:
        yield
    finally:
        _page_ledger_reads.reset(token)


def _gate_start_totals(state: LedgerEvidence, settings: SpendingSettings, now: int,
                       fixed: tuple[Decimal, Decimal], readings: Sequence[ChargeRead],
                       complete_days: Sequence[CompleteDayAmount],
                       ) -> tuple[dict[str, _LimitAmount], dict[str, _LimitAmount]]:
    daily: dict[str, _LimitAmount] = {}
    monthly: dict[str, _LimitAmount] = {}
    for period, key, amount in _reservation_period_totals(
            state, settings, now, fixed, readings, complete_days):
        (daily if period == 'daily' else monthly)[key] = amount
    return daily, monthly


def _gate_trials(bookings: Iterable[GateReservation]) -> dict[str, GateTrialBudget]:
    return {row.trial.trial_id: row.trial for row in bookings
            if gate_is_open(row) and isinstance(row.trial, GateTrialBudget)}


def _active_gate_trials(state: LedgerEvidence, minimum_seconds: int) -> dict[str, tuple[Decimal, Decimal]]:
    return {key: _gpu_trial_budget(state, trial, minimum_seconds)
            for key, trial in _gate_trials(state.gate_reservations).items()}


def _gate_start_time(now: int, bookings: Iterable[GateReservation]) -> int:
    return max(now, max((row.state.at for row in bookings if isinstance(row.state, GateTerminated)), default=now))


@dataclass(frozen=True)
class _GuardAccrual:
    amount: _LimitAmount
    bounds: tuple[int, int]
    day_adjustments: tuple[tuple[int, Decimal], ...]


def _require_instance_observation(state: LedgerEvidence) -> None:
    if not any(row.state != 'unknown' for row in state.observations):
        raise LedgerUnavailable('instance state evidence is missing')


def _guard_outside_usage(state: LedgerEvidence, settings: SpendingSettings, costs: CostEstimate,
                         readings: Sequence[ChargeRead], complete_days: Sequence[CompleteDayAmount],
                         bounds: tuple[int, int]) -> Decimal:
    outside = outside_daily_limit_sources(state.gate_reservations)
    gate_costs = tuple(row for row in costs.intervals if row.source in outside)
    copy_sources = {row.source for row in state.gpu_closure_copies if isinstance(row.daily_limit, OutsideDailyLimit)}
    usage = period_cost(gate_costs, *bounds) + period_cost(
        (row for row in costs.intervals if row.source in copy_sources), *bounds)
    bills = tuple(bill for bill in _shown_bills(readings, costs.at).values()
                  if bill.period_start % 86400 == 0 and bill.period_end == bill.period_start + 86400
                  and bill.period_start < bounds[1] and bill.period_end > bounds[0]) if gate_costs else ()
    if not bills:
        return usage

    complete_by_start = {day.start: day for day in complete_days}
    counted = _counted_spot_seconds(state, settings, costs.at, bills)
    charges = tuple((run, charge) for run in state.gate_reservations if isinstance(run.state, GateTerminated)
                    and isinstance(run.daily_limit, OutsideDailyLimit)
                    for charge in _gate_compute_charges(run, costs.at, settings.box_minimum_seconds, reserve=False))
    for bill in bills:
        start, end = max(bill.period_start, bounds[0]), min(bill.period_end, bounds[1])
        estimate = period_cost(gate_costs, start, end)
        capped = _billed_outside_compute(bill, complete_by_start.get(bill.period_start), charges,
                                        counted[bill.period_start])
        share = capped * Decimal(end - start) / Decimal(bill.period_end - bill.period_start)
        usage -= max(Decimal(0), estimate - share)
    return usage


def _guard_limit_amounts(state: LedgerEvidence, settings: SpendingSettings, costs: CostEstimate,
                         readings: Sequence[ChargeRead], complete_days: Sequence[CompleteDayAmount]
                         ) -> tuple[_GuardAccrual, _GuardAccrual]:
    now = costs.at
    daily_fixed, monthly_fixed = _reserved_fixed_costs(state, settings, costs)
    gate_daily, gate_monthly = gate_future_costs(state, settings, now)
    reserved, reserved_months = spending_periods(
        hana_intervals(state, now, settings.box_minimum_seconds, reserve=True), settings.accounting_zone)
    accrued, accrued_months = spending_periods(
        hana_intervals(state, now, settings.box_minimum_seconds), settings.accounting_zone)
    daily_fixed += gate_daily + max(Decimal(0), reserved.get(costs.daily.day, Decimal(0))
                                   - accrued.get(costs.daily.day, Decimal(0)))
    monthly_fixed += gate_monthly + max(Decimal(0), reserved_months.get(costs.monthly.month, Decimal(0))
                                       - accrued_months.get(costs.monthly.month, Decimal(0)))
    zone = settings.accounting_zone
    day = datetime.fromtimestamp(now, zone).date()

    def for_window(old_usage: Decimal, reserves: Decimal, bounds: tuple[int, int]) -> _GuardAccrual:
        adjustments = _complete_day_adjustments(complete_days, costs.intervals, state.gate_reservations, *bounds)
        adjustment = sum((usd for _, usd in adjustments), Decimal(0))
        amount = _limit_amount(old_usage, adjustment, reserves)
        return _GuardAccrual(amount, bounds, adjustments)

    # The daily count leaves out the runs outside the daily limit; the monthly count keeps them.
    day_bounds = period_bounds(day, zone)
    outside_usage = _guard_outside_usage(state, settings, costs, readings, complete_days, day_bounds)
    outside_future, _month = gate_future_costs(replace(state, gate_reservations=[
        row for row in state.gate_reservations if isinstance(row.daily_limit, OutsideDailyLimit)]), settings, now)
    for row in state.gpu_closure_copies:
        for charge in row.charge(now, reserve=True):
            if charge.start != now:
                continue
            monthly_fixed += charge.usd
            if isinstance(row.daily_limit, CountedInDailyLimit):
                daily_fixed += charge.usd
    return (for_window(costs.daily.usd - outside_usage, daily_fixed - outside_future, day_bounds),
            for_window(costs.monthly.usd, monthly_fixed, _month_bounds(day, zone)))


# Spending limit rows on the Alerts page.
SPENDING_ALERT = 21


def _limit_notice(event: LimitEvent, applies: str) -> str:
    """Write the notice. The message names the period, and the Alerts page names the end of the period."""
    return (f"The AWS spending guard refused new work. The {event.period} limit {applies}. "
            + f"Drain the target. Estimate ${event.estimate_usd:.2f}. Limit ${event.limit_usd:.2f}.")


def send_limit_event(event: LimitEvent) -> bool:
    """Use the existing message interface after persisting the event identity."""
    from scripts.alerts import switch
    from scripts.message import send_result, session_send
    from scripts.production import duty_alert

    _, _, period_key = event.event_id.partition(":")
    notice = _limit_notice(event, f"for {period_key} applies")
    if not switch.allowed(SPENDING_ALERT):
        record_limit_alert(event)
        return True
    try:
        recipient = duty_alert.recipient(duty_alert.parse("notification_recipient", event.recipient))
    except conf.Unusable as error:
        print(f"ledger: {error}", file=sys.stderr)
        return False
    notice = recipient.message(notice)
    result = subprocess.run(session_send.send_argv("--to", recipient.address, "--from", "aws-spending-guard",
                             "--key", f"aws-limit:{event.event_id}", "--once-per-key", "--text",
                             notice, urgent=False), capture_output=True, text=True, timeout=event.timeout_s, check=False)
    delivered = send_result.handed_over(result.returncode, result.stdout, accept_skipped=True)
    if not delivered:
        outcome = send_result.send_outcome(result.returncode, result.stdout)
        delivered = (isinstance(outcome, send_result.ConfirmedSendOutcome) and outcome.header.outcome == "queued"
                     and outcome.header.detail.startswith("durable acceptance. "))
    if delivered:
        record_limit_alert(replace(event, recipient=recipient.address))
    return delivered


def limit_period_end(event: LimitEvent, zone: ZoneInfo) -> int:
    """The end of the day or month that the limit event names, in the accounting zone."""
    period, _, key = event.event_id.partition(":")
    if period in ("daily", HANA_DAILY_PERIOD):
        return period_bounds(date.fromisoformat(key), zone)[1]
    year, month = (int(part) for part in key.split("-"))
    return int(datetime(year + month // 12, month % 12 + 1, 1, tzinfo=zone).timestamp())


class _SpendingAlertReplacementRefused(Exception):
    """The alert period ended or an active monthly alert has priority."""


def record_limit_alert(event: LimitEvent) -> None:
    """Show the spending limit as active on the Alerts page until its period ends."""
    from scripts.alerts import active
    from scripts.lib import machines

    try:
        zone = ZoneInfo(conf.read("aws_target").text("accounting_zone"))
        linux_alias = next((workstation.alias for workstation in machines.workstations()
                            if workstation.platform == "linux"), None)
        if linux_alias is None:
            raise ValueError("machines.conf has no Linux workstation")
        action = ("Hana refuses new work." if event.period == HANA_DAILY_PERIOD
                  else f"New AWS work drains to {linux_alias}. Runs on AWS finish.")
        until = limit_period_end(event, zone)
        if time.time() >= until:
            return
        number = SPENDING_ALERT
        record = active.ActiveAlert(
            happened=f"AWS spend reached the {event.period} limit: ${event.estimate_usd:.2f} of ${event.limit_usd:.2f}.",
            since=event.at, action=action, notice=_limit_notice(event, f"applies until {active.time_mark(until)}"),
            sent_to=event.recipient, clears=f"The {event.period} period ends, or nate raises the limit.",
            until=until)

        def check_replacement() -> None:
            if event.period == "daily":
                current = active.active().get(number)
                if current is not None and current.happened.startswith("AWS spend reached the monthly limit:"):
                    raise _SpendingAlertReplacementRefused
            if time.time() >= until:
                raise _SpendingAlertReplacementRefused

        path = active.folder() / f"{number}.json"
        path.parent.mkdir(parents=True, exist_ok=True)
        with exclusive(path.with_suffix(".lock")):
            atomic_file.write_text_atomic(path, json.dumps(asdict(record), indent=1) + "\n", new_file_mode=0o644,
                                          before_replace=check_replacement)
    except _SpendingAlertReplacementRefused:
        return
    except (OSError, ValueError, conf.Unusable) as error:
        print(f"ledger: cannot record the Alerts page state: {error}", file=sys.stderr)


def record_limit_event(state: LedgerEvidence, settings: SpendingSettings, period: str, key: str,
                       count: Decimal, limit: Decimal, now: int) -> None:
    """Save one pending limit notice for each limit and period."""
    event_id = f"{period}:{key}"
    if not any(event.event_id == event_id for event in state.events):
        state.events.append(LimitEvent(event_id, now, period, count, limit,
                                       settings.notification_recipient, settings.notification_timeout_s))


def decision_record(decision: SpendingDecision) -> dict[str, object]:
    evidence = decision.evidence
    record: dict[str, object] = {
        "at": decision.at, "purpose": evidence.purpose,
        "status": "allowed" if isinstance(decision, SpendingAllowed) else "refused" if isinstance(decision, SpendingRefused) else "unavailable",
        "reason": "" if isinstance(decision, SpendingAllowed) else decision.reason,
        "limits": [{"key": r.key, "origin": r.origin, "reason": r.reason} for r in evidence.limits],
        "reserved_daily_fixed_usd": str(evidence.reserved_daily_fixed_usd),
        "reserved_monthly_fixed_usd": str(evidence.reserved_monthly_fixed_usd),
    }
    if isinstance(evidence.costs, CostEstimate):
        costs = evidence.costs
        record.update({
            "daily_usd": str(costs.daily.usd), "monthly_usd": str(costs.monthly.usd),
            "inventory_at": costs.inventory_at, "observation_at": costs.observation_at,
            "intervals": [{"start": r.start, "end": r.end, "usd": str(r.usd), "source": r.source, "kind": r.kind}
                          for r in costs.intervals
                          if isinstance(evidence.policy, SpendingSettings)
                          and datetime.fromtimestamp(r.start, evidence.policy.accounting_zone).date().isoformat() == costs.daily.day],
        })
    else:
        record["costs_unavailable"] = evidence.costs.reason
    if isinstance(evidence.policy, SpendingSettings):
        record.update({"daily_limit_usd": str(evidence.policy.daily_limit_usd),
                       "monthly_limit_usd": str(evidence.policy.monthly_limit_usd)})
    return record


@dataclass(frozen=True, slots=True)
class _GateLaunch:
    at: int
    instance_type: str


@dataclass(frozen=True, slots=True)
class _LaunchIndex:
    rows: _FirstLaunches
    counts: Mapping[str, int]

    def for_bookings(self, bookings: Iterable[GateReservation], known: Mapping[str, _GateLaunch] | None = None
                     ) -> Iterator[tuple[GateReservation, _GateLaunch | None]]:
        """Keep the booking order across groups. Share the bill rates across all groups."""
        for group in batched(bookings, _BOOKING_GROUP_SIZE):
            launches = self.rows.select(row.attempt for row in group) if known is None else known
            for booking in group:
                yield booking, launches.get(booking.attempt)

    @staticmethod
    def terms(booking: GateReservation, launch: _GateLaunch | None) -> _GateLaunch:
        if launch is None:
            return _GateLaunch(booking.at, booking.instance_type)
        if not launch.instance_type:
            raise LedgerUnavailable('instance_type: expected nonempty text')
        return launch


def _fixed_reserve(state: LedgerEvidence, settings: SpendingSettings, readings: Sequence[ChargeRead], now: int,
                   costs: CostEstimate | None = None) -> tuple[Decimal, Decimal]:
    if any(is_billed_day(row) and row.period_end <= now for row in readings):
        return Decimal(0), Decimal(0)
    if costs is None:
        costs = _charges(state, settings, now, current_window=True, require_fresh=False)
    return _reserved_fixed_costs(state, settings, costs)


def _read_hana_exclusions(state: LedgerEvidence, directory: Path) -> None:
    if any(isinstance(row.state, HanaExposureClosed) and not row.observed_active for row in state.hana_compute):
        journal = remote.read_hana_start_journal(directory)
        state.unstarted_hana_generations = journal.unstarted_exposures([row.generation for row in state.hana_compute])


def _gpu_wait_holder(record: Path, region: str, key: str) -> str:
    try:
        row = mapping(cast(object, json.loads(record.read_text())))
        if row.get('region') == region and row.get('key') == key:
            pid = nonnegative_integer(row, 'pid')
            start = text(row, 'start')
            if pid > 0 and process_start.process_start(pid) == process_start.Started(start):
                since = datetime.fromtimestamp(instant(row, 'since'), UTC)
                return f'trial {text(row, "trial")} ({text(row, "action")} since {since:%Y-%m-%d %H:%M:%S UTC})'
    except (OSError, ValueError, OverflowError):
        pass
    return 'an unknown holder'


@dataclass(frozen=True)
class NoGpuInputWaitRecord:
    pass


NO_GPU_INPUT_WAIT_RECORD = NoGpuInputWaitRecord()


@dataclass(frozen=True)
class _StandaloneGpuInputWait:
    pass


class _CancellableGpuInputWait(Protocol):
    @property
    def stop_event(self) -> Event: ...

    @property
    def record_lock(self) -> Lock: ...


_GpuInputWait = _StandaloneGpuInputWait | _CancellableGpuInputWait
_STANDALONE_GPU_INPUT_WAIT = _StandaloneGpuInputWait()


@dataclass(frozen=True)
class _GpuInputWaitRecord:
    path: Path
    action: Literal['copy', 'upload', 'setup']
    region: str
    key: str
    lock: Lock

    def write(self, now: int) -> None:
        row = {'action': self.action, 'region': self.region, 'key': self.key, 'since': now, **_gpu_process_identity()}
        with self.lock:
            write_text_atomic(self.path, json.dumps(row) + '\n')

    def remove(self) -> None:
        with self.lock, suppress(FileNotFoundError):
            row = mapping(cast(object, json.loads(self.path.read_text())))
            if row.get('region') == self.region and row.get('key') == self.key:
                self.path.unlink()


@contextmanager
def _gpu_transfer_lock(path: Path, mode: int, label: str, clock: Callable[[], float],
                       holder: Callable[[], str], *,
                       wait_record: _GpuInputWaitRecord | NoGpuInputWaitRecord = NO_GPU_INPUT_WAIT_RECORD,
                       wait_policy: _GpuInputWait = _STANDALONE_GPU_INPUT_WAIT,
                       ) -> Generator[None]:
    if not isinstance(wait_policy, _StandaloneGpuInputWait) and wait_policy.stop_event.is_set():
        raise CancelledError()
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open('a') as lock:
        try:
            fcntl.flock(lock, mode | fcntl.LOCK_NB)
        except BlockingIOError:
            started = time.monotonic()
            now = clock()
            try:
                if isinstance(wait_record, _GpuInputWaitRecord):
                    wait_record.write(int(now))
                at = datetime.fromtimestamp(now, UTC)
                _ = sys.stderr.write(f'{at:%Y-%m-%d %H:%M:%S UTC} {label} waits for {holder()}\n')
                _ = sys.stderr.flush()
                if isinstance(wait_policy, _StandaloneGpuInputWait):
                    fcntl.flock(lock, mode)
                else:
                    while not wait_policy.stop_event.wait(1):
                        try:
                            fcntl.flock(lock, mode | fcntl.LOCK_NB)
                        except BlockingIOError:
                            continue
                        break
                    else:
                        raise CancelledError()
            finally:
                if isinstance(wait_record, _GpuInputWaitRecord):
                    wait_record.remove()
            elapsed = time.monotonic() - started
            at = datetime.fromtimestamp(clock(), UTC)
            _ = sys.stderr.write(f'{at:%Y-%m-%d %H:%M:%S UTC} {label} waited {elapsed:.2f} s\n')
            _ = sys.stderr.flush()
        if not isinstance(wait_policy, _StandaloneGpuInputWait) and wait_policy.stop_event.is_set():
            raise CancelledError()
        yield


def _gpu_process_identity() -> dict[str, int | str | None]:
    pid = os.getpid()
    identity = process_start.process_start(pid)
    return {'pid': pid, 'start': identity.start if isinstance(identity, process_start.Started) else None}


@contextmanager
def _gpu_recorded_lock(path: Path, label: str, clock: Callable[[], float], trial: str,
                       action: Literal['copy', 'upload', 'setup'], region: str, key: str, *,
                       wait_record: _GpuInputWaitRecord | NoGpuInputWaitRecord = NO_GPU_INPUT_WAIT_RECORD,
                       wait_policy: _GpuInputWait = _STANDALONE_GPU_INPUT_WAIT) -> Generator[None]:
    record = path.with_suffix('.holder')
    with _gpu_transfer_lock(path, fcntl.LOCK_EX, label, clock, lambda: _gpu_wait_holder(record, region, key),
                            wait_record=wait_record, wait_policy=wait_policy):
        try:
            row = {'trial': trial, 'action': action, 'region': region, 'key': key, 'since': int(clock()),
                   **_gpu_process_identity()}
            write_text_atomic(record, json.dumps(row) + '\n')
            yield
        finally:
            record.unlink(missing_ok=True)


_gate_lock_measurement: ContextVar[tuple[CostLedger, str, list[GateCostLedgerLock]] | None] = ContextVar(
    'gate_lock_measurement', default=None)
_locked_gate_index_updates: ContextVar[dict[Path, Callable[[], bool]] | None] = ContextVar(
    'locked_gate_index_updates', default=None)


@dataclass(frozen=True)
class GateLaunchTransaction:
    """Check or close a launch booking before the worker sends it."""

    close_gate: Callable[[str, int], None]
    _recheck_gate_booking: Callable[[Path, str, int], str]

    def check_launch_booking(self, settings_path: Path, attempt: str, now: int, *,
                             close_before: Callable[[], bool] | None = None) -> str:
        reason = self._recheck_gate_booking(settings_path, attempt, now)
        if reason and (close_before is None or close_before()):
            self.close_gate(attempt, now)
        return reason


class _CheckGateLaunchBooking(Protocol):
    def __call__(self, settings_path: Path, attempt: str, now: int, *,
                 close_before: Callable[[], bool] | None = None) -> str: ...


@dataclass(frozen=True)
class GateBookingTransaction:
    """Run local booking steps before the worker starts a gate."""

    saved_charges: Callable[[Path], None]
    reserve_gate: Callable[[Path, GateReservation], GateReserved | GateCapReached | GateAttemptEnded]
    gate_owner: Callable[[str, GateWorkerOwner, float], None]
    check_launch_booking: _CheckGateLaunchBooking


def retry_gate_spending[Result](check: Callable[[], Result]) -> Result:
    with suppress(SpendingInputsChanged):
        return check()
    return check()


class CostLedger:
    def __init__(self, directory: Path) -> None:
        self.directory: Path = directory
        self.path: Path = directory / "cost-ledger.json"
        self.launch_history_path: Path = directory / 'cloud-gate-launches.jsonl'
        self._cost_refresh_lock: Path = directory / 'cost-refresh.lock'
        self._cost_read_status_path: Path = directory / 'cost-read-status.json'

    def _read(self, scope: Literal['account', 'gate', 'gate_mutation', 'report', 'account_summary', 'bills'] = 'account', *,
              report_since: int | Callable[[LedgerEvidence], int] | None = None,
              report_attempts: Sequence[str] = (), box_hours: tuple[int, int] | None = None) -> LedgerEvidence:
        """Read atomically published evidence without creating files or acquiring locks."""
        try:
            document = mapping(cast(object, json.loads(self.path.read_text())))
            if document.get('version') == _GATE_START_VERSION:
                record = _GateStartRecord.decode(document)
                if scope in ('gate', 'gate_mutation'):
                    return record.open_evidence()
                history = _GateBookingHistory(self.directory)
                page = _page_ledger_reads.get()
                if page is not None and page.path != history.path.absolute():
                    page = None
                if page is None:
                    state = history.account(record)
                else:
                    account = page.account(history, record)
                    state = replace(account, gpu_closure_copies=account.gpu_closure_copies.copy())
                if scope == 'account_summary':
                    return state
                if scope == 'bills':
                    # Bill recovery changes only the account. It needs no ended booking.
                    history.require_ended_bookings(record)
                    ended = ()
                elif box_hours is not None:
                    ended = history.for_box_hours(record, *box_hours, page=page)
                elif report_since is not None:
                    since = report_since(state) if callable(report_since) else report_since
                    ended = history.for_report(record, since, report_attempts, page=page)
                else:
                    ended = history.read(record)
                bookings = sorted((*record.bookings, *ended), key=lambda row: row.number)
                state.gate_reservations = [row.reservation for row in bookings]
                state.gate_quota_refusals = list(record.quota_refusals)
                state.gate_start_record = record
                state.gate_account_loaded = scope in ('account', 'bills')
            else:
                state = _decode(document)
            if scope == 'gate':
                state.gate_reservations = [row for row in state.gate_reservations if gate_is_open(row)]
            elif scope != 'account_summary' and box_hours is None:
                _read_hana_exclusions(state, self.directory)
            return state
        except (OSError, ValueError, KeyError, TypeError, ArithmeticError) as error:
            raise LedgerUnavailable(f"ledger evidence is unavailable: {error}") from error

    def read_snapshot(self) -> LedgerEvidence:
        """Read the published evidence without creating coordination files."""
        return self._read('report')

    def read_account_evidence(self) -> LedgerEvidence:
        """Read the saved account evidence without archived bookings."""
        return self._read('account_summary')

    def read_box_hours_evidence(self, start: int, end: int) -> LedgerEvidence:
        """Read closed boxes in the UTC hours window when the archive exists."""
        if not _GateBookingHistory(self.directory).path.is_file():
            return self.read_snapshot()
        return self._read('report', box_hours=(start, end))

    def read_spend_evidence(self, settings: SpendingSettings, now: int) -> LedgerEvidence:
        """Read bookings for the accounting month, its reconciliations, and the current UTC day."""
        def since(state: LedgerEvidence) -> int:
            month = datetime.fromtimestamp(now, settings.accounting_zone).date().replace(day=1)
            start, _ = period_bounds(month, settings.accounting_zone)
            return min(_charge_window(state, now, start)[0], now - now % 86400)

        return self._read('report', report_since=since)

    def requires_gate_history(self) -> bool:
        """Check the ledger format and identify the format that needs SQLite."""
        try:
            document = mapping(cast(object, json.loads(self.path.read_text())))
        except FileNotFoundError:
            return False
        except (OSError, ValueError) as error:
            raise LedgerUnavailable('the cost ledger is unreadable') from error
        version = document.get('version')
        if type(version) is not int or version not in (1, LEDGER_VERSION, _GATE_START_VERSION):
            raise LedgerUnavailable('unsupported cost ledger format')
        return version == _GATE_START_VERSION

    def read_open_gate_evidence(self) -> LedgerEvidence:
        """Read the bookings and quota refusals used for placement and cleanup."""
        return self._read('gate')

    def _has_gate_start(self) -> bool:
        return (_GateBookingHistory(self.directory).path.is_file()
                and self.read_open_gate_evidence().gate_start_record is not None)

    def read_gate_booking(self, attempt: str) -> GateReservation | None:
        """Read one booking, with a history lookup if it is no longer open."""
        try:
            document = mapping(cast(object, json.loads(self.path.read_text())))
            if document.get('version') == _GATE_START_VERSION:
                record = _GateStartRecord.decode(document)
                open_row = next((row.reservation for row in record.bookings if row.reservation.attempt == attempt), None)
                return open_row if open_row is not None else _GateBookingHistory(self.directory).ended_attempt(record, attempt)
            return next((row for row in _decode(document).gate_reservations if row.attempt == attempt), None)
        except (OSError, ValueError, KeyError, TypeError, ArithmeticError) as error:
            raise LedgerUnavailable(f'ledger evidence is unavailable: {error}') from error

    def read_trial_bookings(self, trial_id: str) -> tuple[GateReservation, ...]:
        """Read the bookings of one trial, open or ended, in booking order, without the other ended bookings."""
        def of_trial(row: GateReservation) -> bool:
            return isinstance(row.trial, GateTrialBudget) and row.trial.trial_id == trial_id

        try:
            document = mapping(cast(object, json.loads(self.path.read_text())))
            if document.get('version') != _GATE_START_VERSION:
                return tuple(row for row in _decode(document).gate_reservations if of_trial(row))
            record = _GateStartRecord.decode(document)
            ended = _GateBookingHistory(self.directory).trial_bookings(record, trial_id)
            rows = sorted((*record.bookings, *ended), key=lambda row: row.number)
            return tuple(row.reservation for row in rows if of_trial(row.reservation))
        except (OSError, ValueError, KeyError, TypeError, ArithmeticError) as error:
            raise LedgerUnavailable(f'ledger evidence is unavailable: {error}') from error

    @staticmethod
    def _check_migration_target(source: Path, target: Path) -> None:
        live_folders = (Path.home() / '.local/state/build-targets/aws', build_targets_state_root() / 'aws')
        for folder in (path.resolve() for path in (source, *live_folders)):
            if target.is_relative_to(folder) or folder.is_relative_to(target):
                raise LedgerUnavailable('the migration target overlaps the source or live ledger')

    @staticmethod
    def migrate_gate_start_copy(source: Path, target: Path, settings_path: Path, now: int) -> None:
        """Build a version 3 pair in a scratch folder and leave the source read-only."""
        if target.is_symlink():
            raise LedgerUnavailable('the migration target is a symlink')
        source, target = source.resolve(), target.resolve()
        CostLedger._check_migration_target(source, target)
        if target.exists():
            raise LedgerUnavailable('the migration target already exists')

        book = CostLedger(source)
        with book._gate_start_publication_locks('until available', read_only=True):
            if book.requires_gate_history():
                raise LedgerUnavailable('unsupported ledger version for migration')
            prepared = book._prepare_gate_start(settings_path, now, keep_booking_facts=True)
            target.parent.mkdir(parents=True, exist_ok=True)
            with TemporaryDirectory(prefix='.ledger-migration-', dir=target.parent) as temporary:
                staging = Path(temporary) / 'ledger'
                staging.mkdir(mode=0o700)
                document = book._stage_gate_history(staging, prepared)
                write_text_atomic(staging / book.path.name, json.dumps(document, separators=(',', ':')) + '\n',
                                  new_file_mode=0o600)
                if book.gate_start_inputs(settings_path) != prepared.inputs:
                    raise SpendingInputsChanged('Cost files changed during the spending check')
                _ = staging.rename(target)
                sync_folder(target.parent)

    def gate_start_migration_report(self, settings_path: Path, gate_settings: conf.ConfigRead,
                                    now: int) -> tuple[dict[str, object], bool]:
        """Compare a scratch copy and its migrated ledger at the same spending time."""
        with self._migration_scratch() as root:
            with self._gate_start_publication_locks('until available', read_only=True):
                inputs = self.gate_start_inputs(settings_path)
                copy, policy = self._copy_migration_inputs(root, settings_path, inputs)
            return self._compare_migration_copy(copy, policy, gate_settings, now)

    @contextmanager
    def _migration_scratch(self) -> Generator[Path]:
        # Avoid gettempdir(), which can test the directory by writing a file.
        parent = Path(os.environ.get('TMPDIR') or '/tmp').resolve()
        root = parent / f'ledger-dry-run-{uuid4().hex}'
        self._check_migration_target(self.directory, root)
        root.mkdir(mode=0o700)
        try:
            yield root
        finally:
            rmtree(root)

    def _copy_migration_inputs(self, root: Path, settings_path: Path,
                               inputs: _GateStartInputs) -> tuple[CostLedger, Path]:
        copy = CostLedger(root / 'source')
        copy.directory.mkdir()
        policy = root / 'account.conf'
        _ = copy2(settings_path, policy)
        for number, (path, version) in enumerate(inputs.publication):
            if path == settings_path or isinstance(version, _SpendingFileMissing):
                continue
            target = (copy.directory / path.relative_to(self.directory) if path.is_relative_to(self.directory)
                      else root / f'pricing-{number}-{path.name}')
            target.parent.mkdir(parents=True, exist_ok=True)
            if path.is_dir():
                _ = copytree(path, target)
            else:
                _ = copy2(path, target)
        if self.gate_start_inputs(settings_path) != inputs:
            raise SpendingInputsChanged('Cost files changed during the migration copy')
        return copy, policy

    def _compare_migration_copy(self, copy: CostLedger, policy: Path, gate_settings: conf.ConfigRead,
                               now: int, *, writers_drained: bool = False) -> tuple[dict[str, object], bool]:
        legacy = copy._read()
        now = _gate_start_time(now, legacy.gate_reservations)
        locks_book = copy if writers_drained else self
        if locks_book.reconcile_gpu_closure_copies(legacy, now):
            copy._save(legacy)
        with ExitStack() as locks:
            if any(isinstance(row.state, GpuClosureCopyPending) for row in legacy.gpu_closure_copies):
                # Preserve the source lock observations for both comparisons.
                controller = copy._gpu_upload_directory / 'controller.lock'
                controller.parent.mkdir(parents=True)
                _ = locks.enter_context(exclusive(controller))
            return copy._compare_gate_start_migration(copy.directory.with_name('version-3'), policy, gate_settings,
                                                       legacy, now)

    @staticmethod
    def _migration_checksums(root: Path, *, durable: bool = False) -> dict[str, str]:
        checksums: dict[str, str] = {}
        directories = [root]
        for path in sorted(root.rglob('*')):
            if path.is_dir():
                directories.append(path)
            elif path != root / 'checksums.json':
                with path.open('rb') as file:
                    checksums[str(path.relative_to(root))] = sha256(file.read()).hexdigest()
                    if durable:
                        os.fsync(file.fileno())
        if durable:
            for path in reversed(directories):
                sync_folder(path)
        return checksums

    def apply_gate_start_migration(self, settings_path: Path, gate_settings: conf.ConfigRead,
                                   now: int, *, verify_writers: Callable[[], None]) -> dict[str, object]:
        """Make a verified backup and publish history before the compact ledger."""
        verify_writers()
        if self.requires_gate_history() and not (self.directory / LEDGER_MIGRATION_PENDING).exists():
            raise LedgerUnavailable('the AWS ledger already uses version 3')
        with self._migration_scratch() as root, ledger_migration_fence(self.directory) as pending:
            try:
                verify_writers()
                if self.requires_gate_history():
                    _ = self.read_snapshot()
                    sync_folder(self.directory)
                    report: dict[str, object] = {'version': _GATE_START_VERSION, 'recovered': True}
                else:
                    with self._drained_legacy_locks():
                        report = self._apply_migration_copy(root, settings_path, gate_settings, now, verify_writers)
            except BaseException:
                # Keep the fence when the replacement is visible or the version is uncertain.
                with suppress(OSError, ValueError):
                    if not self.requires_gate_history():
                        release_ledger_migration_fence(pending)
                raise
            release_ledger_migration_fence(pending)
            return report

    @contextmanager
    def _drained_legacy_locks(self) -> Generator[None]:
        """Refuse the switch while a pre-protocol worker can still write."""
        with ExitStack() as locks:
            for relative in ('gate-up/controller.lock', 'up/controller.lock', 'gpu-size-trial/controller.lock',
                             'gpu-size-trial/uploads/controller.lock', 'cost-notice.lock'):
                path = self.directory / relative
                if path.is_file() and locks.enter_context(exclusive(path, wait=False)) is LockResult.BUSY:
                    raise LedgerUnavailable(f'An older writer holds {relative}')
            for reservation in self.read_open_gate_evidence().gate_reservations:
                if isinstance(owner := reservation.owner, GateWorkerOwner):
                    current = process_start.process_start(owner.pid)
                    if (isinstance(current, process_start.Unreadable)
                            or isinstance(current, process_start.Started) and current.start == owner.start):
                        raise LedgerUnavailable(f'An older gate worker can still write {reservation.attempt}')
            yield

    def _apply_migration_copy(self, root: Path, settings_path: Path, gate_settings: conf.ConfigRead,
                              now: int, verify_writers: Callable[[], None]) -> dict[str, object]:
        inputs = self.gate_start_inputs(settings_path)
        backup = self.directory / f'ledger-migration-backup-{uuid4().hex}'
        backup.mkdir(mode=0o700)
        _ = self._copy_migration_inputs(backup, settings_path, inputs)
        checksums = self._migration_checksums(backup, durable=True)
        write_text_atomic(backup / 'checksums.json', json.dumps(checksums, sort_keys=True) + '\n', new_file_mode=0o600)
        sync_folder(self.directory)
        restored = root / 'restored'
        _ = copytree(backup, restored)
        manifest = mapping(cast(object, json.loads((restored / 'checksums.json').read_text())))
        if manifest != checksums or self._migration_checksums(restored) != checksums:
            raise LedgerUnavailable('the ledger backup failed restore verification')
        copy = CostLedger(restored / 'source')
        report, matches = self._compare_migration_copy(copy, restored / 'account.conf', gate_settings, now,
                                                        writers_drained=True)
        if not matches:
            raise LedgerUnavailable('the restored ledger did not match the version 3 comparison')
        self._publish_migration(copy, settings_path, inputs, verify_writers)
        return {**report, 'version': _GATE_START_VERSION, 'backup': str(backup)}

    def _publish_migration(self, copy: CostLedger, settings_path: Path, inputs: _GateStartInputs,
                           verify_writers: Callable[[], None]) -> None:
        record = copy.read_open_gate_evidence().gate_start_record
        if record is None:
            raise LedgerUnavailable('the migration has no compact ledger record')
        document = replace(record, spending_inputs=inputs.spending_revision).encode()
        history = self.directory / GATE_BOOKING_HISTORY_NAME
        history_bytes = (copy.directory / GATE_BOOKING_HISTORY_NAME).read_bytes()
        if self.gate_start_inputs(settings_path) != inputs:
            raise SpendingInputsChanged('Cost files changed before ledger migration')
        mode = stat.S_IMODE(self.path.stat().st_mode)
        with (atomic_file.prepared_replacement(history, history_bytes, mode=0o600) as sqlite,
              atomic_file.prepared_replacement(self.path, json.dumps(document) + '\n', mode=mode) as compact,
              self._gate_start_publication_locks('until available')):
            if not _spending_versions_match(inputs.publication):
                raise SpendingInputsChanged('Cost files changed before ledger migration')
            os.replace(sqlite, history)
            sync_folder(self.directory)
            verify_writers()
            if not _spending_versions_match(inputs.publication):
                raise SpendingInputsChanged('Cost files changed before ledger migration')
            os.replace(compact, self.path)
            sync_folder(self.directory)

    def _compare_gate_start_migration(self, staging: Path, settings_path: Path, gate_settings: conf.ConfigRead,
                                      legacy: LedgerEvidence, now: int) -> tuple[dict[str, object], bool]:
        self.migrate_gate_start_copy(self.directory, staging, settings_path, now)
        settings = read_settings(settings_path)
        inputs = self.gate_start_inputs(settings_path)

        def trial_totals(state: LedgerEvidence) -> dict[str, dict[str, str]]:
            trials = {row.trial.trial_id: row.trial for row in state.gate_reservations
                      if isinstance(row.trial, GateTrialBudget)}
            trials.update((row.trial.trial_id, row.trial) for row in state.gpu_closure_copies)
            return {key: _encode_gate_trial_total(_gpu_trial_budget(state, trial, settings.box_minimum_seconds))
                    for key, trial in sorted(trials.items())}

        before_priced = replace(legacy)
        template = _GateStartRecord('', 0, 0, inputs.spending_revision, now, (), {}, {}, {})
        before_record = self._price_gate_start(template, before_priced, settings_path)
        before_totals = mapping(before_record.encode()['spending_totals'])
        before_trials = trial_totals(before_priced)
        lifetime = gate_settings.whole('lifetime_minutes') * 60
        probe = gate_booking(gate_settings, f'migration-{uuid4().hex}', now, now + lifetime)
        exempt = replace(probe, daily_limit=OutsideDailyLimit('migration dry run'))
        day = datetime.fromtimestamp(now, settings.accounting_zone).date()
        month = day.replace(day=1)
        boundaries = (period_bounds(day, settings.accounting_zone)[1], _month_bounds(month, settings.accounting_zone)[1])
        probes = {
            'ordinary': probe,
            'exempt': exempt,
            'day_boundary': replace(probe, expires=max(probe.expires, boundaries[0] + 1)),
            'month_boundary': replace(exempt, expires=max(exempt.expires, boundaries[1] + 1)),
        }
        before = {kind: self.gate_booking_refusal(replace(legacy, gate_reservations=legacy.gate_reservations.copy()),
                                                settings_path, request, record_notice=False)
                  for kind, request in probes.items()}
        if self.gate_start_inputs(settings_path) != inputs:
            raise SpendingInputsChanged('Cost files changed during the migration comparison')

        # Use the same copied pricing inputs for both formats.
        _ = (staging / GATE_BOOKING_HISTORY_NAME).rename(self.directory / GATE_BOOKING_HISTORY_NAME)
        _ = (staging / self.path.name).replace(self.path)
        migrated = self.read_snapshot()
        reader = GateSpendingReader(self.directory)
        after = {kind: reader.gate_booking_refusal(reader.read_snapshot(), settings_path, request)
                 for kind, request in probes.items()}
        record = _GateStartRecord.decode(mapping(cast(object, json.loads(self.path.read_text()))))
        after_totals = mapping(record.encode()['spending_totals'])
        after_trials = trial_totals(self.priced_snapshot(now))
        if (record.spending_inputs != inputs.spending_revision
                or self.gate_start_inputs(settings_path).spending_revision != inputs.spending_revision):
            raise SpendingInputsChanged('Cost files changed during the migration comparison')

        old_rows, new_rows = legacy.gate_reservations, migrated.gate_reservations
        matches = {
            'booking_identities': [(row.attempt, row.placement_claim) for row in old_rows]
                == [(row.attempt, row.placement_claim) for row in new_rows],
            'open_states': [row for row in old_rows if gate_is_open(row)]
                == [row for row in new_rows if gate_is_open(row)],
            'end_facts': [row for row in old_rows if not gate_is_open(row)]
                == [row for row in new_rows if not gate_is_open(row)],
            'account_records': replace(legacy, gate_reservations=[]) == replace(migrated, gate_reservations=[]),
            **{period: before_totals[period] == after_totals[period] for period in ('daily', 'monthly', 'trials')},
            'all_trial_totals': before_trials == after_trials,
            'admission': before == after,
        }
        return ({
            'as_of': now,
            'bookings': len(old_rows),
            'open_bookings': sum(gate_is_open(row) for row in old_rows),
            'matches': matches,
            'version_2_totals': before_totals,
            'version_3_totals': after_totals,
            'version_2_all_trial_totals': before_trials,
            'version_3_all_trial_totals': after_trials,
            'admission': {kind: {'version_2': before[kind] or 'allowed', 'version_3': after[kind] or 'allowed'}
                          for kind in probes},
        }, all(matches.values()))

    def stage_gate_start(self, staging: Path, settings_path: Path, now: int) -> None:
        """Stage the start record and its history without replacing the live ledger."""
        if staging.resolve() == self.directory.resolve():
            raise LedgerUnavailable('the gate start staging directory already has a ledger')
        with self._staging_locks(staging):
            if (staging / self.path.name).exists():
                raise LedgerUnavailable('the gate start staging directory already has a ledger')
            prepared = self._prepare_gate_start(settings_path, now)
            document = self._stage_gate_history(staging, prepared)
            self._publish_staged_gate_start(staging / self.path.name, document, prepared.inputs, settings_path,
                                            _SpendingFileMissing())

    @staticmethod
    def _stage_gate_history(staging: Path, prepared: _PreparedGateStart) -> dict[str, object]:
        history = _GateBookingHistory(staging)
        history.write(prepared.record.epoch, prepared.ended, account=prepared.account)
        document = prepared.record.encode()
        record = _GateStartRecord.decode(document)
        if (record != prepared.record or history.read(record) != prepared.ended
                or history.account(record) != _decode(prepared.account)):
            raise LedgerUnavailable('the staged gate start record does not match its source')
        return document

    def close_staged_gate(self, staging: Path, settings_path: Path, attempt: str,
                          outcome: GateAbsent | GateTerminated, now: int) -> None:
        """Apply a confirmed close to the staged pair before the live switch."""
        if staging.resolve() == self.directory.resolve():
            raise LedgerUnavailable('the gate start record must be staged')
        update = partial(self._update_gate_resolution, attempt=attempt, outcome=outcome, price=False)
        with self._staging_locks(staging):
            self._close_gate_start(staging, settings_path, attempt, now, update)

    @contextmanager
    def _staging_locks(self, staging: Path) -> Generator[None]:
        books = sorted((self, CostLedger(staging)), key=lambda book: book.directory.resolve())
        with ExitStack() as locks:
            for book in books:
                locks.enter_context(ledger_writer(book.directory))
                locks.enter_context(book._gate_start_publication_locks('until available'))
            yield

    def _close_gate_start(self, directory: Path, settings_path: Path, attempt: str, now: int,
                          update: Callable[[LedgerEvidence], bool]) -> None:
        saved = directory / self.path.name
        version = None if saved == self.path else _SpendingFileVersion.from_stat(saved.stat())
        content = saved.read_bytes() if version is None else _read_spending_bytes(saved, version)
        record = _GateStartRecord.decode(mapping(cast(object, json.loads(content))))
        booking = next((row for row in record.bookings if row.reservation.attempt == attempt), None)
        if booking is None:
            return
        history = _GateBookingHistory(directory)
        inputs = self.gate_start_inputs(settings_path)
        state = history.account(record)
        state.gate_quota_refusals = list(record.quota_refusals)
        state.gate_reservations = [booking.reservation]
        if not update(state):
            return
        priced_at = max(now, record.as_of)
        spending = history.for_spending(record, read_settings(settings_path), priced_at, self.read_bills(),
                                        set(_gate_trials(row.reservation for row in record.bookings)), state.reconciliations)
        numbered = sorted((*record.bookings, *spending), key=lambda row: row.number)
        _read_hana_exclusions(state, self.directory)
        ended = history.closed_booking(record.epoch, booking)
        if ended is None:
            reservation = next(row for row in state.gate_reservations if row.attempt == attempt)
            if isinstance(reservation.state, GateTerminated):
                launch = GateSpendingReader(self.directory)._read_launch_history()  # pyright: ignore[reportPrivateUsage]
                readings = self.read_bills()
                priced = replace(state, gate_reservations=[reservation])
                self.price_gates(priced, readings, now, launch_index=_spending_launch_index(launch))
                inputs.with_launch_pricing(launch, (reservation,), readings, now).require_same_pricing(
                    self.gate_start_inputs(settings_path))
                reservation, = priced.gate_reservations
            history.write(record.epoch, (_GateStartBooking(booking.number, reservation),),
                          source=(record.revision, booking))
            ended = history.closed_booking(record.epoch, booking)
            if ended is None:
                raise SpendingInputsChanged('Cost files changed during the spending check')
        state.gate_reservations = [ended.reservation if row.number == booking.number else row.reservation
                                   for row in numbered]
        del numbered
        updated = replace(record, revision=record.revision + 1, spending_inputs=inputs.spending_revision,
                          as_of=priced_at,
                          bookings=tuple(row for row in record.bookings if row.number != booking.number),
                          quota_refusals=tuple(state.gate_quota_refusals))
        if version is None:
            updated, inputs = self._price_live_gate_start(updated, state, settings_path, inputs)
            updated = replace(updated, account_revision=history.keep_reconciliations(record, state.reconciliations))
            self._publish_gate_start_locked(updated, record, inputs, settings_path, closing_booking=booking)
        else:
            updated = self._price_gate_start(updated, state, settings_path).with_shared_evidence(state)
            updated = replace(updated, account_revision=history.keep_reconciliations(record, state.reconciliations))
            self._publish_staged_gate_start(saved, updated.encode(), inputs, settings_path, version)

    def _prepare_gate_start(self, settings_path: Path, now: int, *, keep_booking_facts: bool = False) -> _PreparedGateStart:
        """Prepare the compact record and ended bookings from a stable revision."""
        inputs = self.gate_start_inputs(settings_path)
        if keep_booking_facts:
            state = self._read()
            account = _encode(replace(state, gate_reservations=[]))
            _ = self.reconcile_gpu_closure_copies(state, now)
        else:
            state = self._reconciled_snapshot(now)
            account = _encode(replace(state, gate_reservations=[]))
        saved_bookings = state.gate_reservations
        record = _GateStartRecord(uuid4().hex, 0, len(saved_bookings), inputs.spending_revision, now, (), {}, {}, {})
        record = self._price_gate_start(record, state, settings_path)
        open_bookings: list[_GateStartBooking] = []
        ended: list[_GateStartBooking] = []
        bookings = saved_bookings if keep_booking_facts else state.gate_reservations
        for number, reservation in enumerate(bookings, start=1):
            (open_bookings if gate_is_open(reservation) else ended).append(_GateStartBooking(number, reservation))
        if self.gate_start_inputs(settings_path) != inputs:
            raise SpendingInputsChanged('Cost files changed during the spending check')
        record = replace(record, bookings=tuple(open_bookings), quota_refusals=tuple(state.gate_quota_refusals))
        record = record.with_shared_evidence(state)
        return _PreparedGateStart(inputs, record, tuple(ended), account)

    def _price_live_gate_start(self, record: _GateStartRecord, state: LedgerEvidence, settings_path: Path,
                               inputs: _GateStartInputs) -> tuple[_GateStartRecord, _GateStartInputs]:
        launches = GateSpendingReader(self.directory)._read_launch_history()  # pyright: ignore[reportPrivateUsage]
        readings = self.read_bills()
        now = _gate_start_time(record.as_of, state.gate_reservations)
        inputs = inputs.with_launch_pricing(launches, state.gate_reservations, readings, now)
        priced = self._price_gate_start(record, state, settings_path, readings=readings,
                                       launch_index=_spending_launch_index(launches))
        return priced.with_shared_evidence(state), inputs

    def _price_gate_start(self, record: _GateStartRecord, state: LedgerEvidence, settings_path: Path, *,
                          readings: Sequence[ChargeRead] | None = None,
                          launch_index: _LaunchIndex | None = None) -> _GateStartRecord:
        now = _gate_start_time(record.as_of, state.gate_reservations)
        policy = read_settings(settings_path)
        readings = self.read_bills() if readings is None else readings
        # A bill removes the fixed reserve. Still check the account evidence.
        billed = any(is_billed_day(row) and row.period_end <= now for row in readings)
        costs = _charges(replace(state, gate_reservations=[]) if billed else state,
                         policy, now, current_window=True, require_fresh=False)
        fixed = _fixed_reserve(state, policy, readings, now, costs)
        del costs
        self.price_gates(state, readings, now, launch_index=launch_index, keep_closed_spot=True)
        complete = self.read_complete_day_amounts(policy, now)
        daily, monthly = _gate_start_totals(state, policy, now, fixed, readings, complete)
        trials = _active_gate_trials(state, policy.box_minimum_seconds)
        return replace(record, as_of=now, daily=daily, monthly=monthly, trials=trials)

    def gate_start_inputs(self, settings_path: Path) -> _GateStartInputs:
        watched = (self.path, settings_path, conf.path('cloud_gate'), conf.repository_root() / 'config' / 'cloud_gate.conf',
                   self.launch_history_path, self.directory / 'spot-prices.json', self.directory / 'charges',
                   self.directory / 'hana' / 'provider')
        versions = tuple((path, _spending_file_version(path)) for path in watched)
        charges = self.bill_paths()
        hana = sorted(watched[-1].glob('*.json'))
        files = tuple((path.name, _spending_file_version(path)) for path in (*charges, *hana))
        pricing = tuple((path, version) for path, version in versions[1:] if path != self.launch_history_path)
        if not _spending_versions_match(pricing):
            raise SpendingInputsChanged('Cost files changed during the spending check')
        inputs = (*((path.name, version) for path, version in versions[1:]), *files)
        without_launches = (*((path.name, version) for path, version in pricing), *files)
        return _GateStartInputs(versions[0][1], sha256(repr(inputs).encode()).hexdigest(), versions,
                                self.launch_history_path, sha256(repr(without_launches).encode()).hexdigest())

    def _publish_gate_start_locked(self, record: _GateStartRecord, previous: _GateStartRecord, inputs: _GateStartInputs,
                                   settings_path: Path, *, closing_booking: _GateStartBooking | None = None) -> None:
        inputs.require_same_pricing(self.gate_start_inputs(settings_path))
        version = _SpendingFileVersion.from_stat(self.path.stat())
        current = _GateStartRecord.decode(mapping(cast(object, json.loads(_read_spending_bytes(self.path, version)))))
        current.require_same_spending(previous)
        if closing_booking is not None and closing_booking not in current.bookings:
            # Cleanup uses the current owner, instance and runtime facts of this booking.
            raise SpendingInputsChanged('Cost files changed during the spending check')
        latest = {row.number: row for row in current.bookings}
        record = replace(record, revision=current.revision + 1,
                         bookings=tuple(latest.get(row.number, row) for row in record.bookings))

        def verify_pricing() -> None:
            if _spending_file_version(self.path) != version or not _spending_versions_match(inputs.pricing):
                raise SpendingInputsChanged('Cost files changed during the spending check')
            inputs.require_current_journal()

        write_text_atomic(self.path, json.dumps(record.encode(), separators=(',', ':')) + '\n',
                          before_replace=verify_pricing)

    def _publish_staged_gate_start(self, target: Path, document: dict[str, object], inputs: _GateStartInputs,
                                   settings_path: Path, target_version: _SpendingFileVersion | _SpendingFileMissing) -> None:
        if self.gate_start_inputs(settings_path) != inputs:
            raise SpendingInputsChanged('Cost files changed during the spending check')

        def verify() -> None:
            if _spending_file_version(target) != target_version or not _spending_versions_match(inputs.publication):
                raise SpendingInputsChanged('Cost files changed during the spending check')

        write_text_atomic(target, json.dumps(document, separators=(',', ':')) + '\n', before_replace=verify)

    @contextmanager
    def _existing_launch_journal_lock(self, path: Path) -> Generator[LockResult]:
        with ExitStack() as locks:
            try:
                lock = locks.enter_context(path.open('r'))
            except FileNotFoundError:
                yield LockResult.ACQUIRED
                return
            fcntl.flock(lock, fcntl.LOCK_EX)
            yield LockResult.ACQUIRED

    @contextmanager
    def _gate_start_publication_locks(self, lock_wait: LedgerLockDeadline | Literal['until available', 'no wait'], *,
                                      read_only: bool = False) -> Generator[None]:
        journal_lock = self.directory / LAUNCH_JOURNAL_LOCK
        ledger_lock = self.directory / 'cost-ledger.lock'
        with ExitStack() as handles:
            try:
                lock = handles.enter_context(ledger_lock.open('r' if read_only else 'a'))
            except FileNotFoundError:
                if not read_only:
                    raise
                lock = None
            waiting_since: float | None = None
            while True:
                journal = (self._existing_launch_journal_lock(journal_lock) if read_only
                           else exclusive(journal_lock, wait=lock_wait == 'until available'))
                with journal as publication:
                    if publication is LockResult.ACQUIRED:
                        try:
                            if lock is not None:
                                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                        except BlockingIOError:
                            pass
                        else:
                            try:
                                yield
                            finally:
                                if lock is not None:
                                    fcntl.flock(lock, fcntl.LOCK_UN)
                            return
                if lock_wait == 'no wait':
                    raise BlockingIOError('The AWS ledger is busy')
                if isinstance(lock_wait, LedgerLockDeadline):
                    busy_lock = ledger_lock if publication is LockResult.ACQUIRED else journal_lock
                    waiting_since = lock_wait.wait_after_contention(busy_lock, waiting_since)
                elif lock is not None:
                    fcntl.flock(lock, fcntl.LOCK_EX)
                    fcntl.flock(lock, fcntl.LOCK_UN)

    def refresh_gate_start(self, settings_path: Path, now: int) -> None:
        """Replace expired totals under the spending locks."""
        with ledger_writer(self.directory), self._gate_start_publication_locks('until available'):
            inputs = self.gate_start_inputs(settings_path)
            if not isinstance(inputs.ledger, _SpendingFileVersion):
                raise LedgerUnavailable('the gate start record is unavailable')
            record = _GateStartRecord.decode(mapping(cast(object, json.loads(self.path.read_text()))))
            now = max(now, record.as_of)
            policy = read_settings(settings_path)
            if record.totals_current(inputs.spending_revision, now, policy.accounting_zone):
                return
            history = _GateBookingHistory(self.directory)
            state = history.account(record)
            active = _gate_trials(row.reservation for row in record.bookings)
            ended = history.for_spending(record, policy, now, self.read_bills(), set(active), state.reconciliations)
            numbered = sorted((*record.bookings, *ended), key=lambda row: row.number)
            state.gate_reservations = [row.reservation for row in numbered]
            _read_hana_exclusions(state, self.directory)
            _ = self.reconcile_gpu_closure_copies(state, now)
            updated = replace(record, revision=record.revision + 1, spending_inputs=inputs.spending_revision, as_of=now)
            updated, inputs = self._price_live_gate_start(updated, state, settings_path, inputs)
            self._publish_gate_start_locked(updated, record, inputs, settings_path)

    def _read_cost_read_status(self) -> _CostReadStatus | _CostReadStatusUnavailable:
        """Read the atomic watch record without taking the refresh lock."""
        lock_modified_at = 0
        try:
            try:
                lock_modified_at = self._cost_refresh_lock.stat().st_mtime_ns
            except FileNotFoundError:
                pass
            with self._cost_read_status_path.open('rb') as status_file:
                modified_at = os.fstat(status_file.fileno()).st_mtime_ns
                if modified_at <= lock_modified_at:
                    return _CostReadStatusUnavailable(modified_at)
                return _CostReadStatus.decode(mapping(cast(object, json.load(status_file))))
        except FileNotFoundError:
            return _CostReadStatusUnavailable(lock_modified_at)
        except (OSError, ValueError) as error:
            raise LedgerUnavailable(f'cost read status is unavailable: {error}') from error

    def check_cost_read_overdue(self, settings_path: Path, now: int) -> bool:
        """Check for an overdue read and send one keyed notice per overdue streak."""
        from scripts.alerts import switch
        from scripts.aws_target import key_refusal
        from scripts.lib import user_zone
        from scripts.production import duty_alert

        if not isinstance(aws_switch('claude-aws', 'hana-gpu', 'cargo-aws'), AwsOn):
            return False
        if isinstance(key_refusal.read(self.directory), key_refusal.KeyRefused):
            return False
        status = self._read_cost_read_status()
        if isinstance(status, _CostReadStatusUnavailable) and not settings_path.exists():
            return False
        configuration = conf.read(settings_path)
        settings = read_settings(configuration)
        due = None
        if isinstance(status, _CostReadStatus):
            if not status.last_attempt_at or status.reads_today(now) >= settings.cost_explorer_daily_limit:
                return False
            grace = COST_READ_OVERDUE_GRACE_INTERVALS * configuration.whole('account_refresh_interval_seconds')
            due = status.last_attempt_at + settings.cost_explorer_interval_seconds + grace
            if now < due:
                return False
            key = f'aws-cost-read-overdue:{status.last_attempt_at}'
        else:
            key = f'aws-cost-read-overdue:status:{status.modified_at_ns}'
        if not switch.allowed(COST_READ_OVERDUE_ALERT):
            return True

        from scripts.message.send import once_accepted, record_once

        if once_accepted(key):
            return True
        if due is not None and isinstance(status, _CostReadStatus):
            zone = user_zone.user_zone()

            def shown(at: int) -> str:
                return user_zone.shown_time(datetime.fromtimestamp(at, zone), zone, labeled=True).rsplit(', ', 1)[-1]

            message = f'AWS costs were not read since {shown(status.last_attempt_at)}. A read was due by {shown(due)}.'
            if status.last_success_at:
                message += f' Gate starts use the costs read at {shown(status.last_success_at)}.'
            else:
                message += ' Gate starts have no saved cost read.'
        else:
            message = 'AWS cost read status is missing or stale.'
        message += ' Check that aws-target.service runs.'
        overdue = True

        def still_due() -> bool:
            nonlocal overdue
            current = self._read_cost_read_status()
            overdue = current == status
            if isinstance(current, _CostReadStatus) and (
                    isinstance(status, _CostReadStatusUnavailable) or current.last_attempt_at > status.last_attempt_at):
                record_once(key)
            return overdue

        if not still_due():
            return False
        if not _send_cost_notice(settings, key, message,
                                 resolve_recipient=lambda: duty_alert.configured(configuration, 'notification_recipient'),
                                 still_due=still_due):
            print('aws_target: the overdue Cost Explorer read notice is not sent', file=sys.stderr)
        return overdue

    def gate_claim_reservations(self, claim_id: str) -> tuple[GateReservation, ...]:
        """Read the reservations for a placement claim without the account lock."""
        document = mapping(cast(object, json.loads(self.path.read_text())))
        if document.get('version') == _GATE_START_VERSION:
            record = _GateStartRecord.decode(document)
            matched = tuple(row for row in record.bookings
                            if claim_id in (row.reservation.placement_claim, row.reservation.attempt))
            ended = _GateBookingHistory(self.directory).ended_claims(record, claim_id)
            return tuple(row.reservation for row in sorted((*matched, *ended), key=lambda row: row.number))
        state = _decode(document)
        return tuple(row for row in state.gate_reservations if row.placement_claim == claim_id or row.attempt == claim_id)

    @contextmanager
    def measure_gate_locks(self, step: str, samples: list[GateCostLedgerLock]) -> Generator[None]:
        """Record this step's lock acquisitions in the current context."""
        token = _gate_lock_measurement.set((self, step, samples))
        try:
            yield
        finally:
            _gate_lock_measurement.reset(token)

    @contextmanager
    def _locked(self, *, lock_wait: LedgerLockDeadline | Literal['until available', 'no wait'] = 'until available',
                gate_only: bool = False, account_scope: Literal['account', 'bills'] = 'account',
                ) -> Generator[LedgerEvidence]:
        self.directory.mkdir(parents=True, exist_ok=True)
        path = self.directory / 'cost-ledger.lock'
        with ledger_writer(self.directory), path.open('a') as lock:
            measurement = _gate_lock_measurement.get()
            measure = measurement is not None and measurement[0] is self
            waiting_at = time.monotonic() if measure else 0.0
            if isinstance(lock_wait, LedgerLockDeadline):
                lock_wait.acquire(lock.fileno(), path)
            elif lock_wait == 'no wait':
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            else:
                fcntl.flock(lock, fcntl.LOCK_EX)
            acquired_at = time.monotonic() if measure else 0.0
            outer_updates = _locked_gate_index_updates.get()
            updates = {} if outer_updates is None else outer_updates
            token = _locked_gate_index_updates.set(updates)
            try:
                state = self._read('gate_mutation' if gate_only else account_scope) if self.path.exists() else LedgerEvidence()
                yield state
            except (KeyError, TypeError, ArithmeticError, UnicodeError) as error:
                raise LedgerUnavailable(f"ledger evidence is invalid: {error}") from error
            finally:
                _locked_gate_index_updates.reset(token)
                fcntl.flock(lock, fcntl.LOCK_UN)
                if measurement is not None and measure:
                    released_at = time.monotonic()
                    measurement[2].append(GateCostLedgerLock(
                        measurement[1], acquired_at - waiting_at, released_at - acquired_at))
                if outer_updates is None:
                    for update in updates.values():
                        _ = update()

    def _save(self, state: LedgerEvidence, *, inputs: _GateStartInputs | None = None) -> None:
        self._publish(state, inputs=inputs)

    def _publish(self, state: LedgerEvidence, *, inputs: _GateStartInputs | None = None) -> None:
        """Validate the ledger and replace it atomically."""
        if state.gate_start_record is not None:
            if state.gate_account_loaded:
                self._save_gate_account(state, inputs)
                return
            compact = state.gate_start_record.with_open_evidence(state)
            write_text_atomic(self.path, json.dumps(compact.encode(), separators=(',', ':')) + '\n')
            state.gate_start_record = compact
            return
        document = _encode(state)
        _ = _decode(document)
        write_text_atomic(self.path, json.dumps(document, sort_keys=True) + "\n")

    def _save_cost_read_state(self, state: LedgerEvidence) -> None:
        """Mark the watch record stale before saving a change to its data."""
        self._cost_refresh_lock.touch()
        self._save_charge_fact(state, watch=True)
        self._write_cost_read_status(state)

    def _write_cost_read_status(self, state: LedgerEvidence) -> None:
        """Publish the small watch record while the caller holds the ledger lock."""
        status = _CostReadStatus.from_evidence(state)
        try:
            write_text_atomic(self._cost_read_status_path, json.dumps(asdict(status)) + '\n')
        except OSError as error:
            print(f'aws_target: cannot save the cost read status: {error}', file=sys.stderr)

    def _save_gate_account(self, state: LedgerEvidence, inputs: _GateStartInputs | None, *,
                           journal_locked: bool = False) -> None:
        """Publish the account revision under the ledger lock and invalidate its totals."""
        record = state.gate_start_record
        if record is None:
            raise LedgerUnavailable('the account has no compact ledger record')
        opened = [row for row in state.gate_reservations if gate_is_open(row)]
        changed = record.with_open_evidence(replace(state, gate_reservations=opened))
        document = _encode_gate_account(state)
        with ExitStack() as publication:
            # The account lock is held. A busy journal lock must not wait here.
            if not journal_locked:
                access = publication.enter_context(exclusive(self.directory / LAUNCH_JOURNAL_LOCK, wait=False))
                if access is LockResult.BUSY:
                    raise SpendingInputsChanged('Cost files changed during the account update')
            source = inputs or self.gate_start_inputs(account_settings_path())
            if not _spending_versions_match(source.pricing):
                raise SpendingInputsChanged('Cost files changed during the account update')
            revision = _GateBookingHistory(self.directory).write_account(record.epoch, document)
            compact = replace(changed, account_revision=revision, spending_inputs='stale', shared=None)

            def verify() -> None:
                if not _spending_versions_match(source.pricing):
                    raise SpendingInputsChanged('Cost files changed during the account update')
                source.require_current_journal()

            write_text_atomic(self.path, json.dumps(compact.encode(), separators=(',', ':')) + '\n',
                              before_replace=verify)
        state.gate_start_record = compact

    @contextmanager
    def _pricing_account(self, settings_path: Path) -> Generator[tuple[LedgerEvidence, Callable[[], None]]]:
        """Price and publish account evidence under the spending locks."""
        with ledger_writer(self.directory):
            if not self._has_gate_start():
                with self._locked() as state:
                    yield state, partial(self._save, state)
                return
            with self._gate_start_publication_locks('until available'):
                inputs = self.gate_start_inputs(settings_path)
                priced = self._read()
                previous = priced.gate_start_record
                if previous is None or not _spending_versions_match(inputs.pricing):
                    raise SpendingInputsChanged('Cost files changed before account pricing')

                def publish() -> None:
                    current = self.read_open_gate_evidence().gate_start_record
                    if current is None:
                        raise SpendingInputsChanged('Cost files changed during the account update')
                    current.require_same_spending(previous)
                    latest = {row.reservation.attempt: row.reservation for row in current.bookings}
                    priced.gate_reservations = [_with_open_gate_facts(row, latest[row.attempt]) if gate_is_open(row) else row
                                                for row in priced.gate_reservations]
                    priced.gate_start_record = current
                    self._save_gate_account(priced, inputs, journal_locked=True)

                yield priced, publish

    def bill_paths(self) -> tuple[Path, ...]:
        return tuple(sorted((self.directory / 'charges').glob('*.json')))

    def read_bills(self) -> tuple[ChargeRead, ...]:
        return tuple(read_charge(path) for path in self.bill_paths())

    def _strict_charge_reads(self, *, invalid_files: InvalidChargeFilePolicy) -> Iterator[tuple[str, _ChargeReadHistory]]:
        for path in self.bill_paths():
            try:
                record = _strict_charge_record(path.read_text())
                history = _decode_charge_history(record, _decode_charge(record))
            except (OSError, ValueError, ArithmeticError):
                if invalid_files is InvalidChargeFilePolicy.REJECT:
                    raise
                continue
            yield path.name, history

    def read_settled_bills(self, settings: SpendingSettings, now: int, *,
                           invalid_files: InvalidChargeFilePolicy) -> tuple[ChargeRead, ...]:
        """Read the latest bill for each settled UTC day."""
        readings = self._strict_charge_reads(invalid_files=invalid_files)
        return tuple(history.latest for history in _utc_account_bill_reads(readings, now)
                     if is_billed_day(history.latest) and _bill_is_complete(history, settings, now))

    def unsettled_bill_days(self, settings: SpendingSettings, now: int) -> frozenset[str]:
        """The account bill days that the reads have not settled yet; they show as an estimate."""
        return frozenset(history.latest.day for history in _utc_account_bill_reads(
            self._strict_charge_reads(invalid_files=InvalidChargeFilePolicy.SKIP), now)
            if not _bill_is_complete(history, settings, now))

    def read_complete_day_amounts(self, settings: SpendingSettings, now: int) -> tuple[CompleteDayAmount, ...]:
        """Read amounts that qualify to replace a full UTC day."""
        return _complete_day_amounts(self._strict_charge_reads(invalid_files=InvalidChargeFilePolicy.SKIP), settings, now)

    def read_charge_watch(self, settings: SpendingSettings, now: int) -> tuple[WatchedChargeDay, ...]:
        """Read the settlement status of every recorded account bill day."""
        watched: list[WatchedChargeDay] = []
        for name, history in self._strict_charge_reads(invalid_files=InvalidChargeFilePolicy.SKIP):
            latest = history.latest
            try:
                day = date.fromisoformat(latest.day)
                if latest.account_bill and latest.at <= now and matches_utc_charge_day(name, latest, day):
                    watched.append(WatchedChargeDay(latest.day, latest.at, _charge_settlement(history, settings)))
            except (ValueError, ArithmeticError):
                continue
        return tuple(watched)

    def launches(self) -> tuple[dict[str, object], ...]:
        path = self.launch_history_path
        if not path.exists():
            return ()
        with path.open('rb') as stream:
            return tuple(_journal_row(line) for line in stream)

    @overload
    def report_launch_rows(self, since: float) -> _ReportLaunchRows: ...

    @overload
    def report_launch_rows(self, since: float, *, with_history: Literal[True]) -> _BuildLaunchHistory: ...

    def report_launch_rows(self, since: float, *, with_history: bool = False
                           ) -> _ReportLaunchRows | _BuildLaunchHistory:
        """Read each journal and keep only the fields that the cost report uses.

        The launch index supplies the saved rows, so a read decodes only the new journal rows.
        Builds uses the same journal snapshot for the rows and their prices.
        If the index cannot supply the rows, read the full journal.
        An unreadable row stops the read, as in launches().
        """
        def journal_rows(path: Path) -> Iterator[Mapping[str, object]]:
            try:
                stream = path.open('rb')
            except FileNotFoundError:
                return
            with stream:
                for line in stream:
                    yield _journal_row(line)

        try:
            reader = GateSpendingReader(self.directory)
            bodies, journal = reader._read_report_bodies(with_history)  # pyright: ignore[reportPrivateUsage]
            gate_rows = (mapping(cast(object, json.loads(body))) for body in bodies)
        except (OSError, ValueError, KeyError, TypeError, ArithmeticError, sqlite3.Error):
            journal = ReportDaysNeedFullRead()
            gate_rows = journal_rows(self.launch_history_path)
        selected = _select_report_rows(chain(((True, row) for row in gate_rows),
                                             ((False, row) for row in journal_rows(self.directory / CPU_JOURNAL))), since)
        return (selected, journal) if with_history else selected

    def price_gates(self, state: LedgerEvidence, readings: Sequence[ChargeRead], now: int,
                    *, launch_index: _LaunchIndex | None = None, memory: _GatePricing | None = None,
                    publish_index: bool = False, keep_closed_spot: bool = False,
                    settled_spend_days: frozenset[int] = _NO_SETTLED_UTC_DAYS,
                    known_launches: Mapping[str, _GateLaunch] | None = None,
                    price_settings: _GatePriceSettings | None = None, cache_closed: bool = True,
                    report_spot_prices: tuple[RegionalSpotPrice, ...] | _UseCurrentSpotPrices = _USE_CURRENT_SPOT_PRICES
                    ) -> None:
        if launch_index is None:
            reader = GateSpendingReader(self.directory)
            history = reader.read_pricing_launch_history() if publish_index else reader.read_launch_history()
            launch_index = history.index
        if settled_spend_days and known_launches is None:
            known_launches = launch_index.rows.select(row.attempt for row in state.gate_reservations)
        gate_counts = launch_index.counts
        price_settings = price_settings or _gate_price_settings(state.gate_reservations, readings)
        configured_regions = price_settings.regions or ()
        root_gib = price_settings.root_gib or 0
        keep_closed_spot = keep_closed_spot or state.gate_start_record is not None
        if memory is not None:
            memory.select_pricing_inputs(readings, now, gate_counts, configured_regions, root_gib,
                                         self.directory / 'spot-prices.json', keep_closed_spot)
        # Keep the Spot snapshot even when this check discards booking prices.
        closed = memory.closed if memory is not None and cache_closed else None
        first_reserve = (_spend_reserve_start(state, now, known_launches)
                         if settled_spend_days and known_launches is not None else None)
        paid_days = (settled_spend_days if first_reserve is None
                     else frozenset(day for day in settled_spend_days if day * 86400 < first_reserve))
        floor_periods: list[tuple[int, int]] = []
        if paid_days:
            amounts = {(row.period_start, row.period_end): row.actual_usd for row in _shown_bills(readings, now).values()}
            floor_periods = [(row.period_start, row.period_end) for row in state.reconciliations
                             if _allowance_floor_exceeds_bill(row, amounts)]
        indexes: dict[tuple[str, str], _BillRates] = {}
        allowance_indexes: dict[tuple[str, int], _BillRates] = {}
        priced_days: dict[tuple[str, tuple[str, ...], tuple[str, ...], str, BoxRate | None, bool],
                          tuple[tuple[str, BoxRate], ...]] = {}
        priced: list[GateReservation] = []
        saved_prices = None if memory is None else memory.spot_prices
        if isinstance(report_spot_prices, tuple):
            saved_prices = lowest_spot_prices(report_spot_prices)
        for reservation, launch in launch_index.for_bookings(state.gate_reservations, known_launches):
            end = reservation.state.at if isinstance(reservation.state, GateTerminated) else max(now, reservation.expires)
            # The priced day list changes only when an end passes UTC midnight.
            end_day = (end - 1) // 86400
            if closed is not None and not gate_is_open(reservation):
                saved = closed.get(reservation.attempt)
                if (saved is not None and (saved.original is reservation or saved.original == reservation)
                        and saved.launch == launch and saved.end_day == end_day):
                    priced.append(saved.priced)
                    continue
            terms = launch_index.terms(reservation, launch)
            size, at = terms.instance_type, terms.at
            if isinstance(reservation.state, GateTerminated):
                # Recovery can record the launch after billing stops.
                at = min(at, end)
            if (paid_days and isinstance(reservation.state, GateTerminated)
                    and isinstance(reservation.daily_limit, CountedInDailyLimit)
                    and _gate_fits_settled_days(at, min(now, reservation.state.at), paid_days)
                    and not any(left <= at < right for left, right in floor_periods)):
                # The settled bill supplies these costs. Only the launch time and type affect the report.
                priced.append(reservation if reservation.at == at and reservation.instance_type == size
                              else replace(reservation, at=at, instance_type=size))
                continue
            days = tuple(_utc_day(left // 86400)
                         for left, _right in _days(at, max(at + 1, end), ZoneInfo('UTC')))
            regions = (reservation.region,) if reservation.region else configured_regions
            root = reservation.root_gib or root_gib
            for region in regions:
                if (size, region) not in indexes:
                    indexes[(size, region)] = _bill_rates(readings, size, now, region)
                if isinstance(reservation.state, GateTerminated) and (region, root) not in allowance_indexes:
                    allowance_indexes[(region, root)] = _bill_allowances(
                        readings, now, region, root_gib=root, gate_counts=gate_counts)
            # A closed box with no bill rate costs its saved Spot price; an open box keeps the cap as its reserve.
            opened = gate_is_open(reservation)
            saved_spot = (reservation.rate if not opened and keep_closed_spot
                          and reservation.rate.source == SAVED_SPOT_PRICE and reservation.instance_type == size else None)
            key = (size, regions, days, str(reservation.usd_per_hour), saved_spot, opened)
            rates = priced_days.get(key)
            if rates is None:
                cap = cap_rate(reservation.usd_per_hour)
                fallbacks = dict.fromkeys(regions, cap)
                if saved_spot is not None:
                    fallbacks = dict.fromkeys(regions, saved_spot)
                elif not opened and any(not indexes[(size, region)].days for region in regions):
                    if saved_prices is None:
                        try:
                            saved_prices = lowest_spot_prices(read_spot_prices(self.directory))
                        except (OSError, ValueError):
                            # A snapshot without readable prices leaves the cap in effect.
                            saved_prices = {}
                    fallbacks = {region: BoxRate(saved_prices[(size, region)], SAVED_SPOT_PRICE)
                                 if (size, region) in saved_prices else cap for region in regions}
                rates = tuple((day, max((indexes[(size, region)].for_day(day, fallbacks[region]) for region in regions),
                                       key=lambda rate: rate.usd_per_hour, default=cap)) for day in days)
                priced_days[key] = rates
            allowances = (tuple(allowance_indexes[(region, root)] for region in regions)
                          if isinstance(reservation.state, GateTerminated) else ())
            priced_row = replace(reservation, at=at, instance_type=size, rate=rates[0][1], day_rates=rates,
                                 booked_allowance=_book_allowance(reservation, allowances, at=at))
            if memory is not None and closed is not None and not gate_is_open(reservation):
                intervals = (_gate_compute_charges(priced_row, reservation.state.at, memory.minimum_seconds, reserve=True)
                             if isinstance(reservation.state, GateTerminated) else ())
                closed[reservation.attempt] = _ClosedGateCharge(reservation, launch, end_day, priced_row, intervals)
            priced.append(priced_row)
        state.gate_reservations = priced
        _correct_allowance_estimates(state, readings, now)

    def _reconciled_snapshot(self, now: int) -> LedgerEvidence:
        state = self.read_snapshot()
        _ = self.reconcile_gpu_closure_copies(state, now)
        return state

    def report_day_inputs(self, settings: SpendingSettings, now: int) -> ReportDayInputs:
        try:
            paths = self.bill_paths()
            sources = (*paths, self.directory / 'spot-prices.json')
            versions = tuple((path, _spending_file_version(path)) for path in sources)
            histories = tuple(self._strict_charge_reads(invalid_files=InvalidChargeFilePolicy.REJECT))
            estimate_days = frozenset(history.latest.day for history in _utc_account_bill_reads(histories, now)
                                      if not _bill_is_complete(history, settings, now))
            if not _spending_versions_match(versions) or paths != self.bill_paths():
                raise SpendingInputsChanged('Cost files changed during the report read')
            return ReportDayInputs(settings, now, tuple(history.latest for _, history in histories),
                                   estimate_days, versions)
        except (OSError, ValueError, KeyError, TypeError, ArithmeticError) as error:
            if isinstance(error, SpendingInputsChanged):
                raise
            raise LedgerUnavailable(f'report inputs are unavailable: {error}') from error

    def require_current_report_inputs(self, inputs: ReportDayInputs) -> None:
        """Check the bills and Spot prices after the report calculation."""
        try:
            if (not _spending_versions_match(inputs.versions)
                    or self.bill_paths() != tuple(path for path, _ in inputs.versions[:-1])):
                raise SpendingInputsChanged('Cost files changed during the report read')
        except OSError as error:
            raise LedgerUnavailable(f'report inputs are unavailable: {error}') from error

    def _can_save_report(self, inputs: ReportDayInputs, on_change: _ReportPriceChange) -> bool:
        try:
            self.require_current_report_inputs(inputs)
        except SpendingInputsChanged:
            if on_change is _ReportPriceChange.RETRY:
                raise
            return False
        return True

    def _render_kept_report[Day](self, inputs: ReportDayInputs, launch_index: _LaunchIndex, *,
                                kind: Literal['spend', 'builds'], window: _ReportDayWindow,
                                extra: object, decode: Callable[[object], Day],
                                encode: Callable[[Day], object], day_of: Callable[[Day], str],
                                render: Callable[[_ReportDaySelection[Day]], Sequence[Day]],
                                on_change: _ReportPriceChange,
                                ) -> dict[str, Day] | ReportDaysNeedFullRead:
        try:
            # A replacement leaves the open file and its numbered bookings valid.
            document = mapping(cast(object, json.loads(self.path.read_bytes())))
            if document.get('version') != _GATE_START_VERSION:
                return ReportDaysNeedFullRead()
            record = _GateStartRecord.decode(document)
            history = _GateBookingHistory(self.directory)
            state = history.account(record)
            state.gate_start_record = record
            state.gate_reservations = [row.reservation for row in record.bookings]
            _read_hana_exclusions(state, self.directory)
            now, settings, readings = inputs.now, inputs.settings, inputs.readings
            bills = _shown_bills(readings, now)
            if any(row.at > now for row in (*state.inventories, *state.observations, *state.prices,
                                            *state.compute_requests)):
                return ReportDaysNeedFullRead()
            bills_by_period = {(bill.period_start, bill.period_end): bill for bill in bills.values()}
            day_floors: dict[str, list[Decimal]] = {}
            floor_days: set[str] = set()
            for row in state.reconciliations:
                bill = bills_by_period.get((row.period_start, row.period_end))
                if row.source == 'Cost Explorer' and row.established_days and bill is not None:
                    floor = _established_allowance_floor(row)
                    day_floors.setdefault(bill.day, []).append(floor)
                    if floor > bill.actual_usd:
                        floor_days.add(bill.day)
            _ = self.reconcile_gpu_closure_copies(state, now)
            stored = history.report_bookings(record, window.first, window.attempts, include_absent=kind == 'builds')
            opened = {row.attempt: row for row in state.gate_reservations}
            launch_terms = launch_index.rows.select((*opened, *(row.attempt for row in stored)))
            earliest_open = min(
                (*(min(row.at, launch_terms[row.attempt].at) if row.attempt in launch_terms else row.at
                   for row in opened.values()),
                 *(row.at for row in state.run_exposures(settings.observation_max_age_seconds)
                   if isinstance(row.end, RunEndUnconfirmed))), default=now)
            today = now // 86400
            eligible = {bill.period_start // 86400: day for day, bill in bills.items()
                        if day not in floor_days and day not in inputs.estimate_days
                        and bill.period_end <= earliest_open
                        and bill.period_start % 86400 == 0 and bill.period_end == bill.period_start + 86400
                        and bill.period_start // 86400 < today}
            if not eligible:
                return ReportDaysNeedFullRead()
            # Price settings depend on the entire selected history, including days already kept.
            needs_root = any(row.outcome == 'terminated' for row in stored) and any(
                usage.usage_type.endswith('EBS:VolumeUsage.gp3') and usage.quantity > 0
                for bill in readings for usage in bill.usage_types)
            needs_regions = any(not row.region for row in opened.values()) or any(not row.region for row in stored)
            price_settings = _GatePriceSettings.read(needs_root) if needs_root or needs_regions else _GatePriceSettings()
            spot_prices = read_spot_prices(self.directory)
            context = getcontext()
            # The saved outputs contain one UTC day. The page totals its month after it merges days.
            reconciliations = [replace(row, established_days=()) for row in state.reconciliations]
            shared = _report_digest(kind, today, settings, readings, sorted(inputs.estimate_days),
                tuple(_billed_readings(readings, now)), inputs.versions, spot_prices,
                _encode_gate_account(replace(state, reconciliations=reconciliations, events=[],
                                             decision={}, cost_explorer_reads=[])),
                sorted(state.unstarted_hana_generations), price_settings,
                tuple((day, launch_index.counts.get(day, 0)) for day in sorted(bills)),
                context.prec, context.rounding, context.Emin, context.Emax, context.clamp, context.traps, extra)
            day_parts: dict[int, list[str]] = {day: [] for day in eligible}
            spans: dict[int, range] = {}
            for row in stored:
                launch = launch_terms.get(row.attempt)
                start = min(row.start, launch.at) if launch is not None else row.start
                end = max(row.start, row.end, launch.at) if launch is not None else max(row.start, row.end)
                # A booking can suppress a journal run until its recorded finish.
                end = max(end, window.journal_ends.get(row.attempt, end))
                if end > now:
                    return ReportDaysNeedFullRead()
                span = range(start // 86400, end // 86400 + 1)
                spans[row.number] = span
                for day in span:
                    if day in day_parts:
                        day_parts[day].append(_report_digest(row, launch))
            keys = {name: _report_digest(shared, name, sorted(day_floors.get(name, ())), day_parts[day])
                    for day, name in eligible.items()}
            kept: dict[str, Day] = {}
            missing: dict[str, str] = {}
            for result in history.kept_days(record.epoch, kind, keys, decode):
                if isinstance(result, FinishedReportDay):
                    if day_of(result.value) != result.day:
                        raise LedgerUnavailable('kept report output has the wrong day')
                    kept[result.day] = result.value
                else:
                    missing[result.day] = result.digest
            kept_days = {day for day, name in eligible.items() if name in kept}
            selected: list[_GateStartBooking] = []
            pruned: set[str] = set()
            for row in stored:
                span = spans[row.number]
                if all(day in kept_days for day in span):
                    pruned.add(row.attempt)
                else:
                    selected.append(history._booking(row.number, row.attempt, row.body,  # pyright: ignore[reportPrivateUsage]
                                                     state.gate_archive_allowances.get(row.number)))
            state.gate_reservations = [row.reservation for row in sorted(
                (*record.bookings, *selected), key=lambda row: row.number)]
            calculated = {day_of(day): day for day in render(
                _ReportDaySelection(state, kept, frozenset(pruned), price_settings, launch_terms, spot_prices))}
            if self._can_save_report(inputs, on_change):
                history.save_report_days(record.epoch, kind, {day: (key, json.dumps(encode(calculated[day])))
                    for day, key in missing.items() if day in calculated})
            return {**calculated, **kept}
        except (OSError, ValueError, KeyError, TypeError, ArithmeticError) as error:
            if isinstance(error, SpendingInputsChanged):
                raise
            raise LedgerUnavailable(f'kept report days are unavailable: {error}') from error

    def priced_snapshot(self, now: int) -> LedgerEvidence:
        """Reconcile and price the saved evidence without publishing changes."""
        state = self._reconciled_snapshot(now)
        self.price_gates(state, self.read_bills(), now)
        return state

    def price_build_report(self, state: LedgerEvidence, readings: Sequence[ChargeRead], now: int,
                           journal: GateLaunchHistory | ReportDaysNeedFullRead) -> None:
        """Use the journal that supplied the report rows when the index supplied a history."""
        _ = self.reconcile_gpu_closure_copies(state, now)
        index = journal.index if isinstance(journal, GateLaunchHistory) else None
        self.price_gates(state, readings, now, launch_index=index)

    def kept_build_report[Day](self, inputs: ReportDayInputs, *, extra: object,
                               launches: Sequence[Mapping[str, object]], journal: GateLaunchHistory | ReportDaysNeedFullRead,
                               decode: Callable[[object], Day], day_of: Callable[[Day], str],
                               render: Callable[[LedgerEvidence, Mapping[str, Day], frozenset[str]], Sequence[Day]],
                               ) -> dict[str, Day] | ReportDaysNeedFullRead:
        if isinstance(journal, ReportDaysNeedFullRead):
            return journal
        launch_index = journal.index

        def build_rows(selection: _ReportDaySelection[Day]) -> Sequence[Day]:
            self.price_gates(selection.evidence, inputs.readings, inputs.now, launch_index=launch_index,
                             price_settings=selection.price_settings, known_launches=selection.launches,
                             report_spot_prices=selection.spot_prices)
            return render(selection.evidence, selection.kept, selection.pruned_attempts)

        ends: dict[str, int] = {}
        for row in launches:
            if row.get('result') == 'finished':
                attempt, at = row.get('attempt'), _report_row_time(row)
                if not isinstance(attempt, str) or at is None or not isfinite(at):
                    return ReportDaysNeedFullRead()
                ends[attempt] = int(at)
        window = _ReportDayWindow(0, journal_ends=ends)
        return self._render_kept_report(inputs, launch_index, kind='builds', window=window,
            on_change=_ReportPriceChange.RETRY, extra=(extra, launches), decode=decode, encode=lambda day: day,
            day_of=day_of, render=build_rows)

    def priced_trial_snapshot(self, selection: CpuTrialScope | TrialAttempts, now: int) -> LedgerEvidence:
        """Price only the bookings that the trial uses."""
        try:
            document = mapping(cast(object, json.loads(self.path.read_text())))
            if document.get('version') == _GATE_START_VERSION:
                record = _GateStartRecord.decode(document)
                history = _GateBookingHistory(self.directory)
                state = history.account(record)
                ended = history.selected_trial_bookings(record, selection)
                rows = sorted((*record.bookings, *ended), key=lambda row: row.number)
                state.gate_reservations = [row.reservation for row in rows if selection.includes(row.reservation)]
                state.gate_start_record = record
            else:
                state = _decode(document)
                state.gate_reservations = [row for row in state.gate_reservations if selection.includes(row)]
            self.price_gates(state, self.read_bills(), now)
            return state
        except (OSError, ValueError, KeyError, TypeError, ArithmeticError) as error:
            raise LedgerUnavailable(f'trial booking evidence is unavailable: {error}') from error

    def spend_days(self, settings: SpendingSettings, now: int, *,
                   journal: GateLaunchHistory | None = None) -> tuple[DailySpend, ...]:
        """Retry once. Show the second calculation even if prices change again at the final check."""
        with suppress(SpendingInputsChanged):
            return self._spend_days(settings, now, journal, _ReportPriceChange.RETRY)
        return self._spend_days(settings, now, journal, _ReportPriceChange.SHOW_WITHOUT_SAVING)

    def _spend_days(self, settings: SpendingSettings, now: int, journal: GateLaunchHistory | None,
                    on_change: _ReportPriceChange) -> tuple[DailySpend, ...]:
        inputs = self.report_day_inputs(settings, now)
        readings = inputs.readings
        if journal is None:
            journal = GateSpendingReader(self.directory).read_report_launch_history()
        utc = ZoneInfo('UTC')
        since = min(_gate_spending_start(now, utc), _gate_spending_start(now, settings.accounting_zone))
        bills = _shown_bills(readings, now)
        if bills:
            first_day, _ = period_bounds(date.fromisoformat(min(bills)), utc)
            first_period = min(row.period_start for row in bills.values())
            since = min(since, first_day, first_period - first_period % 86400)
        attempts = tuple(journal.window_attempts(since, inf, ('launched',)))
        launch_index = journal.index_since(since)
        estimate_days = inputs.estimate_days
        logged_runs = Counter(launch_index.counts)
        logged_runs.update(datetime.fromtimestamp(at, utc).date().isoformat()
                           for at in journal.anonymous_relaunch_times(since))

        def render(state: LedgerEvidence, launches: Mapping[str, _GateLaunch],
                   price_settings: _GatePriceSettings | None = None,
                   spot_prices: tuple[RegionalSpotPrice, ...] | _UseCurrentSpotPrices = _USE_CURRENT_SPOT_PRICES,
                   skip_days: frozenset[str] = _NO_KEPT_REPORT_DAYS) -> tuple[DailySpend, ...]:
            self.price_gates(state, readings, now, launch_index=launch_index,
                             settled_spend_days=_settled_utc_days(bills, estimate_days),
                             known_launches=launches, price_settings=price_settings, report_spot_prices=spot_prices)
            gate_charges: dict[str, tuple[ChargedInterval, ...]] = {}
            raw_days = _gate_spend_days(state, settings, readings, now, reserve=False, estimate_days=estimate_days,
                                       gate_charges=gate_charges, skip_days=skip_days)
            days = _spend_parts(state, settings, readings, now, raw_days, estimate_days, gate_charges)
            runs = logged_runs.copy()
            runs.update(datetime.fromtimestamp(row.at, utc).date().isoformat() for row in state.gate_reservations
                        if row.attempt not in launches and isinstance(row.state, (GateRunning, GateTerminated)))
            return tuple(replace(day, runs=runs[day.day]) for day in days)

        def render_selected(selection: _ReportDaySelection[DailySpend]) -> tuple[DailySpend, ...]:
            return render(selection.evidence, selection.launches, selection.price_settings,
                          selection.spot_prices, frozenset(selection.kept))

        kept = self._render_kept_report(inputs, launch_index, kind='spend',
            window=_ReportDayWindow(since, attempts), on_change=on_change,
            extra=tuple((day, logged_runs[day]) for day in sorted(bills)), decode=_decode_kept_spend_day,
            encode=lambda day: cast(object, json.loads(json.dumps(asdict(day), default=str))),
            day_of=lambda day: day.day, render=render_selected)
        if not isinstance(kept, ReportDaysNeedFullRead):
            return tuple(kept[day] for day in sorted(kept))
        state = self._read('report', report_since=since, report_attempts=attempts)
        _ = self.reconcile_gpu_closure_copies(state, now)
        days = render(state, launch_index.rows.select(row.attempt for row in state.gate_reservations))
        _ = self._can_save_report(inputs, on_change)
        return days

    def reserve_gate(self, settings_path: Path, request: GateReservation,
                     notify: Callable[[LimitEvent], bool] | None = None
                     ) -> GateReserved | GateCapReached | GateAttemptEnded:
        """Reserve gate costs against the current spending inputs."""
        with ledger_writer(self.directory):
            result = self._reserve_gate_locked(settings_path, request)
        if isinstance(result, GateCapReached) and result.reason in LIMIT_REASONS:
            self.start_limit_notice_delivery(settings_path, request.at, notify, daemon=False)
        return result

    def _record_gate_limit(self, state: LedgerEvidence, settings_path: Path, previous_record: _GateStartRecord,
                           inputs: _GateStartInputs, breach: LimitBreach, now: int) -> None:
        current = state.gate_start_record
        if current is None:
            raise SpendingInputsChanged('Cost files changed during the spending check')
        current.require_same_spending(previous_record)
        inputs.require_same_pricing(self.gate_start_inputs(settings_path))
        previous = state.events.copy()
        record_limit_event(state, read_settings(settings_path), breach.period, breach.key, breach.count,
                           breach.limit, now)
        if state.events != previous:
            self._save_gate_account(state, inputs, journal_locked=True)

    def reserve_gpu_closure_copy(self, settings_path: Path, request: GpuClosureCopy) -> GpuClosureCopy | GateCapReached:
        """Reserve the transfer before S3 receives the copy request."""
        result = self._reserve_gpu_closure_copy_locked(settings_path, request)
        if isinstance(result, GateCapReached) and result.reason in LIMIT_REASONS:
            self.deliver_limit_notices(settings_path, request.reserved_at)
        return result

    def _reserve_gpu_closure_copy_locked(self, settings_path: Path, request: GpuClosureCopy
                                         ) -> GpuClosureCopy | GateCapReached:
        if not isinstance(request.state, GpuClosureCopyPending) or request.trial.limit_usd <= 0:
            raise LedgerUnavailable('The GPU closure copy reservation is invalid')
        now = request.reserved_at
        with self._pricing_account(settings_path) as (state, publish):
            settings = read_settings(settings_path)
            self.price_gates(state, self.read_bills(), now)
            reconciled = self.reconcile_gpu_closure_copies(state, now)
            if reconciled and not state.gate_account_loaded:
                publish()
            limit, total = _gpu_trial_budget(state, request.trial, settings.box_minimum_seconds)
            if total + request.transfer.usd > limit:
                if reconciled and state.gate_account_loaded:
                    publish()
                return GateCapReached('gpu_size_trial_limit_usd')
            costs = _charges(state, settings, now, current_window=True, require_fresh=False)
            request = replace(request, reserved_at=now, trial=GateTrialBudget(request.trial.trial_id, limit))
            state.gpu_closure_copies.append(request)
            breach = self.reservation_breach(state, settings, now, costs, daily_limit=request.daily_limit)
            if isinstance(breach, LimitBreach):
                _ = state.gpu_closure_copies.pop()
                record_limit_event(state, settings, breach.period, breach.key, breach.count, breach.limit, now)
                publish()
                return GateCapReached(breach.reason)
            publish()
            return request

    @property
    def _gpu_upload_directory(self) -> Path:
        return self.directory / 'gpu-size-trial' / 'uploads'

    def _gpu_input_lock_path(self, region: str, key: str) -> Path:
        name = sha256(f'{region}\0{key}'.encode()).hexdigest()
        return self._gpu_upload_directory.with_name('input-locks') / (name + '.lock')

    @contextmanager
    def gpu_bucket_writes(self, label: str, clock: Callable[[], float], *,
                          wait_policy: _GpuInputWait = _STANDALONE_GPU_INPUT_WAIT) -> Generator[None]:
        """Keep teardown exclusive while workers write to buckets."""
        with (ledger_writer(self.directory),
              _gpu_transfer_lock(self._gpu_upload_directory / 'controller.lock', fcntl.LOCK_SH, label, clock,
                                 lambda: 'an older worker', wait_policy=wait_policy)):
            yield

    @contextmanager
    def gpu_bucket_setup(self, region: str, bucket: str, *, trial: str,
                         clock: Callable[[], float]) -> Generator[None]:
        path = self._gpu_upload_directory.with_name('buckets') / region / 'controller.lock'
        label = f'GPU input bucket {bucket} in {region}'
        with (_gpu_recorded_lock(path, label, clock, trial, 'setup', region, bucket),
              self.gpu_bucket_writes(label + ' controller', clock)):
            yield

    @contextmanager
    def gpu_input_uploads(self, region: str, key: str, *, trial: str, action: Literal['copy', 'upload'],
                          clock: Callable[[], float],
                          wait_file: Path | NoGpuInputWaitRecord = NO_GPU_INPUT_WAIT_RECORD,
                          wait_policy: _GpuInputWait = _STANDALONE_GPU_INPUT_WAIT) -> Generator[None]:
        """Hold one input lock before the account lock."""
        path = self._gpu_input_lock_path(region, key)
        label = f'GPU input {key} in {region}'
        record_lock = Lock() if isinstance(wait_policy, _StandaloneGpuInputWait) else wait_policy.record_lock
        wait_record = (_GpuInputWaitRecord(wait_file, action, region, key, record_lock)
                       if isinstance(wait_file, Path) else wait_file)
        with (_gpu_recorded_lock(path, label, clock, trial, action, region, key,
                                 wait_record=wait_record, wait_policy=wait_policy),
              self.gpu_bucket_writes(label + ' controller', clock, wait_policy=wait_policy)):
            if action == 'copy':
                with self._locked() as state:
                    if self._settle_abandoned_gpu_closure_copies(state, int(clock()), held=(region, key)):
                        self._save(state)
            yield

    def reconcile_gpu_closure_copies(self, state: LedgerEvidence, now: int) -> bool:
        """Settle abandoned copy reservations in the supplied evidence."""
        return self._settle_abandoned_gpu_closure_copies(state, now)

    def _settle_abandoned_gpu_closure_copies(self, state: LedgerEvidence, now: int, *,
                                           held: tuple[str, str] | Literal['probe all'] = 'probe all') -> bool:
        pending = [(index, row) for index, row in enumerate(state.gpu_closure_copies)
                   if isinstance(row.state, GpuClosureCopyPending) and row.reserved_at <= now]
        if not pending:
            return False
        # An older worker uses the controller lock in exclusive mode for every copy.
        with suppress(FileNotFoundError):
            with (self._gpu_upload_directory / 'controller.lock').open('r') as controller:
                try:
                    fcntl.flock(controller, fcntl.LOCK_SH | fcntl.LOCK_NB)
                except BlockingIOError:
                    return False
        changed = False
        for index, row in reversed(pending):
            if isinstance(row.route, GpuClosureCopyRoute):
                target = (row.route.destination, row.key)
                # Under the account lock, probe other inputs without waiting.
                if target != held and probe_existing_exclusive(self._gpu_input_lock_path(*target)) is LockAvailability.HELD:
                    continue
            self._settle_interrupted_copy(state, index, row, now)
            changed = True
        return changed

    @staticmethod
    def _gpu_closure_copy_index(state: LedgerEvidence, identity: GpuClosureCopyIdentity) -> int:
        for index, row in enumerate(state.gpu_closure_copies):
            if row.identity == identity:
                return index
        raise LedgerUnavailable('The GPU closure copy has no matching reservation')

    @staticmethod
    def _settle_interrupted_copy(state: LedgerEvidence, index: int, row: GpuClosureCopy, at: int) -> None:
        if isinstance(row.state, GpuClosureCopyCompleted):
            return
        size = row.state.bytes_at_risk
        if size == 0:
            _ = state.gpu_closure_copies.pop(index)
        else:
            transfer = (row.transfer if size == row.transfer.size_bytes else
                        GpuBundleTransfer(size, row.transfer.usd * size / row.transfer.size_bytes))
            parts = row.part_transfers or (GpuClosureCopyPartTransfer(row.reserved_at, size),)
            state.gpu_closure_copies[index] = replace(row, state=GpuClosureCopyCompleted(at),
                                                      transfer=transfer, part_transfers=parts)

    def start_gpu_closure_copy_part(self, identity: GpuClosureCopyIdentity, end_byte: int, at: int) -> None:
        """Save the bytes and request time before S3 can transfer the part."""
        with self._locked() as state:
            index = self._gpu_closure_copy_index(state, identity)
            row = state.gpu_closure_copies[index]
            if not isinstance(row.state, GpuClosureCopyPending) or not row.state.bytes_at_risk < end_byte <= row.transfer.size_bytes:
                raise LedgerUnavailable('The GPU closure copy part differs from its reservation')
            part = GpuClosureCopyPartTransfer(max(at, row.reserved_at), end_byte - row.state.bytes_at_risk)
            state.gpu_closure_copies[index] = replace(row, state=GpuClosureCopyPending(end_byte),
                                                      part_transfers=(*row.part_transfers, part))
            self._save(state)

    def finish_gpu_closure_copy_part(self, identity: GpuClosureCopyIdentity, end_byte: int, at: int) -> None:
        """Save the transfer time from the part reply."""
        with self._locked() as state:
            index = self._gpu_closure_copy_index(state, identity)
            row = state.gpu_closure_copies[index]
            if (not isinstance(row.state, GpuClosureCopyPending) or row.state.bytes_at_risk != end_byte
                    or not row.part_transfers):
                raise LedgerUnavailable('The GPU closure copy reply differs from the part request')
            part = replace(row.part_transfers[-1], at=max(at, row.reserved_at))
            state.gpu_closure_copies[index] = replace(row, part_transfers=(*row.part_transfers[:-1], part))
            self._save(state)

    def interrupt_gpu_closure_copy(self, identity: GpuClosureCopyIdentity, at: int) -> None:
        with self._locked() as state:
            index = self._gpu_closure_copy_index(state, identity)
            self._settle_interrupted_copy(state, index, state.gpu_closure_copies[index], at)
            self._save(state)

    def complete_gpu_closure_copy(self, identity: GpuClosureCopyIdentity, at: int) -> GpuClosureCopy:
        with self._locked() as state:
            index = self._gpu_closure_copy_index(state, identity)
            row = state.gpu_closure_copies[index]
            if isinstance(row.state, GpuClosureCopyPending):
                row = replace(row, state=GpuClosureCopyCompleted(at))
                state.gpu_closure_copies[index] = row
                self._save(state)
            return row

    def _reserve_gate_locked(self, settings_path: Path, request: GateReservation
                             ) -> GateReserved | GateCapReached | GateAttemptEnded:
        if _GateBookingHistory(self.directory).path.is_file():
            with self._gate_start_publication_locks('until available'):
                reader = _gate_spending_cache.booking_reader(self.directory)
                snapshot = reader.read_snapshot()
                if (record := snapshot.start_record) is not None:
                    return self._reserve_start_record(reader, snapshot, record, settings_path, request)
        with self._locked() as state:
            return self._reserve_gate(state, settings_path, request)

    def _reserve_start_record(self, reader: GateSpendingReader, snapshot: GateSpendingSnapshot, record: _GateStartRecord,
                              settings_path: Path, request: GateReservation) -> GateReserved | GateCapReached | GateAttemptEnded:
        for row in record.bookings:
            if row.reservation.attempt == request.attempt:
                return GateReserved(row.reservation, created=False)
        if _GateBookingHistory(self.directory).ended_attempt(record, request.attempt) is not None:
            return GateAttemptEnded()
        projection = reader.project_start_reservation(snapshot, settings_path, request)
        if projection.reason:
            if projection.breach is not None and projection.inputs is not None:
                self._record_gate_limit(self._read('bills'), settings_path, record, projection.inputs, projection.breach,
                                        request.at)
            return GateCapReached(projection.reason)
        if projection.record is None or projection.inputs is None:
            raise LedgerUnavailable('the proposed gate booking is unavailable')
        self._publish_gate_start_locked(projection.record, record, projection.inputs, settings_path)
        return GateReserved(projection.record.bookings[-1].reservation)

    def _reserve_gate(self, state: LedgerEvidence, settings_path: Path, request: GateReservation
                      ) -> GateReserved | GateCapReached | GateAttemptEnded:
        if self.reconcile_gpu_closure_copies(state, request.at):
            self._save(state)
        for previous in state.gate_reservations:
            if previous.attempt == request.attempt:
                if isinstance(previous.state, (GateAbsent, GateTerminated)):
                    return GateAttemptEnded()
                return GateReserved(previous, created=False)
        settings = read_settings(settings_path)
        if isinstance(request.trial, GateTrialBudget):
            if request.mode != 'gpu-size-trial' or not request.trial.trial_id or request.trial.limit_usd <= 0:
                raise LedgerUnavailable('The GPU trial budget is invalid')
            self.price_gates(state, self.read_bills(), request.at, publish_index=True)
            limit, total = _gpu_trial_budget(state, request.trial, settings.box_minimum_seconds)
            request = replace(request, trial=GateTrialBudget(request.trial.trial_id, limit))
            if total + trial_gate_cost(request, settings.box_minimum_seconds) > limit:
                return GateCapReached('gpu_size_trial_limit_usd')
        breach = _book_gate(self, state, settings, request, publish_index=True)
        if isinstance(breach, LimitBreach):
            record_limit_event(state, settings, breach.period, breach.key, breach.count, breach.limit, request.at)
        self._save(state)
        if isinstance(breach, LimitBreach):
            return GateCapReached(breach.reason)
        return GateReserved(state.gate_reservations[-1])

    def gate_booking_refusal(self, snapshot: LedgerEvidence, settings_path: Path, request: GateReservation, *,
                             record_notice: bool = True, daemon: bool = True) -> str:
        """Project the booking and report a limit refusal; a process that ends soon sends the notice with daemon=False."""
        settings = read_settings(settings_path)
        _ = self.reconcile_gpu_closure_copies(snapshot, request.at)
        breach = _book_gate(self, snapshot, settings, request)
        if record_notice and isinstance(breach, LimitBreach) and self.save_limit_breach(snapshot, settings, request.at, breach):
            self.start_limit_notice_delivery(settings_path, request.at, daemon=daemon)
        return breach_reason(breach)

    def recheck_gate_booking(self, settings_path: Path, attempt: str, now: int) -> str:
        """Check the pending booking against the current account bill."""
        if _GateBookingHistory(self.directory).path.is_file():
            with ExitStack() as locks:
                locks.enter_context(ledger_writer(self.directory))
                locks.enter_context(self._gate_start_publication_locks('until available'))
                reader = _gate_spending_cache.booking_reader(self.directory)
                snapshot = reader.read_snapshot()
                if (record := snapshot.start_record) is not None:
                    booking = self._launchable_gate(snapshot.evidence, attempt)
                    if not isinstance(booking.state, GateLaunchPending):
                        raise LedgerUnavailable('The gate booking cannot launch a box')
                    if booking.expires <= now:
                        raise _GateBookingExpired('The gate booking cannot launch a box')
                    check = reader.recheck_start_record(snapshot, settings_path, booking, now)
                    if check.breach is not None and check.inputs is not None:
                        self._record_gate_limit(self._read('bills'), settings_path, record, check.inputs, check.breach,
                                                now)
                        locks.close()
                        self.start_limit_notice_delivery(settings_path, now, daemon=False)
                    return check.reason
        with self._locked() as state:
            event_count = len(state.events)
            reason, notice_pending = self._recheck_gate_booking(state, settings_path, attempt, now)
            if len(state.events) != event_count:
                self._save(state)
        if notice_pending:
            self.start_limit_notice_delivery(settings_path, now, daemon=False)
        return reason

    def _recheck_gate_booking(self, state: LedgerEvidence, settings_path: Path, attempt: str,
                              now: int) -> tuple[str, bool]:
        if self.reconcile_gpu_closure_copies(state, now):
            self._save(state)
        return self._gate_booking_cap(state, settings_path, attempt, now)

    def _gate_booking_cap(self, state: LedgerEvidence, settings_path: Path, attempt: str,
                          now: int) -> tuple[str, bool]:
        booking = self._launchable_gate(state, attempt)
        if not isinstance(booking.state, GateLaunchPending):
            raise LedgerUnavailable('The gate booking cannot launch a box')
        if booking.expires <= now:
            raise _GateBookingExpired('The gate booking cannot launch a box')
        settings = read_settings(settings_path)
        prior = replace(state, gate_reservations=[row for row in state.gate_reservations if row is not booking])
        costs = _charges(prior, settings, now, current_window=True, require_fresh=False)
        breach = self.reservation_breach(replace(state), settings, now, costs,
                                         daily_limit=booking.daily_limit, publish_index=True)
        if isinstance(breach, WithinLimits):
            return '', False
        record_limit_event(state, settings, breach.period, breach.key, breach.count, breach.limit, now)
        event_id = f'{breach.period}:{breach.key}'
        return breach.reason, any(event.event_id == event_id and event.delivery is DeliveryState.PENDING
                                  for event in state.events)

    @contextmanager
    def gate_booking_transaction(self, settings_path: Path | None = None, *, clock: Callable[[], float] = time.time
                                 ) -> Generator[GateBookingTransaction]:
        """Reserve and check the booking before a gate launch."""
        if self._has_gate_start():
            def owner(attempt: str, saved: GateWorkerOwner, now: float) -> None:
                self.gate_owner(attempt, saved, now=now)

            def refresh(path: Path) -> None:
                _ = self.saved_charges(path)
                # The cap check reads current evidence even if this cache update conflicts.
                with suppress(SpendingInputsChanged):
                    self.refresh_gate_start(path, int(clock()))

            def reserve(path: Path, request: GateReservation) -> GateReserved | GateCapReached | GateAttemptEnded:
                return retry_gate_spending(partial(self.reserve_gate, path, request))

            launch = self._gate_start_launch_steps(settings_path)
            yield GateBookingTransaction(refresh, reserve, owner, launch.check_launch_booking)
            return
        notices: list[tuple[Path, int]] = []
        with self._locked() as state:
            def saved_charges(settings_path: Path) -> None:
                _ = self._recover_saved_bills(state, read_settings(conf.read(settings_path)))

            def close_gate(attempt: str, now: int) -> None:
                if self._update_gate_resolution(state, attempt, GateAbsent(now)):
                    self._save(state)

            def recheck_gate_booking(settings_path: Path, attempt: str, now: int) -> str:
                reason, notice_pending = self._recheck_gate_booking(state, settings_path, attempt, now)
                if notice_pending:
                    notices.append((settings_path, now))
                return reason

            launch = GateLaunchTransaction(close_gate, recheck_gate_booking)
            yield GateBookingTransaction(saved_charges, partial(self._reserve_gate, state),
                partial(self._set_gate_owner, state), launch.check_launch_booking)
        for settings_path, now in notices:
            self.start_limit_notice_delivery(settings_path, now, daemon=False)

    @contextmanager
    def gate_launch_transaction(self, attempt: str, region: str, settings_path: Path | None = None, *,
                                client_token: str = '',
                                ) -> Generator[GateLaunchTransaction]:
        """Save the launch region before the last cap check."""
        if self._has_gate_start():
            with self._locked(gate_only=True) as state:
                self._set_gate_region(state, attempt, region, client_token=client_token)
                self._save(state)
            yield self._gate_start_launch_steps(settings_path, final=True)
            return
        notices: list[tuple[Path, int]] = []
        with self.transaction() as state:
            self._set_gate_region(state, attempt, region)

            def close_gate(attempt: str, now: int) -> None:
                _ = self._update_gate_resolution(state, attempt, GateAbsent(now))

            def recheck_gate_booking(settings_path: Path, attempt: str, now: int) -> str:
                _ = self.reconcile_gpu_closure_copies(state, now)
                try:
                    reason, notice_pending = self._gate_booking_cap(state, settings_path, attempt, now)
                except _GateBookingExpired as error:
                    # Close the booking and save the copy settlements together.
                    return str(error)
                if notice_pending:
                    notices.append((settings_path, now))
                return reason

            yield GateLaunchTransaction(close_gate, recheck_gate_booking)
        for settings_path, now in notices:
            self.start_limit_notice_delivery(settings_path, now, daemon=False)

    def _gate_start_launch_steps(self, settings_path: Path | None, *, final: bool = False) -> GateLaunchTransaction:
        def close(attempt: str, now: int) -> None:
            self.resolve_gate(attempt, GateAbsent(now), settings_path=settings_path)

        def check(path: Path, attempt: str, now: int) -> str:
            try:
                if final:
                    return self.recheck_gate_booking(path, attempt, now)
                return retry_gate_spending(partial(self.recheck_gate_booking, path, attempt, now))
            except _GateBookingExpired as error:
                return str(error)

        return GateLaunchTransaction(close, check)

    @contextmanager
    def locked_snapshot(self) -> Generator[LedgerEvidence]:
        """Read account evidence under its lock without saving it."""
        with self._locked() as state:
            yield state

    @contextmanager
    def transaction(self) -> Generator[LedgerEvidence]:
        """Serialize a controller update with gate reservations and account evidence."""
        with self._locked() as state:
            yield state
            self._save(state)

    @contextmanager
    def gate_cleanup_transaction(self) -> Generator[GateCleanupTransaction]:
        """Sync pending cleanup before the caller can request termination."""
        with self._locked(gate_only=True) as state:
            previous = state.gate_reservations.copy()
            cleanup = GateCleanupTransaction(state)
            yield cleanup
            if state.gate_reservations != previous:
                self._save(state)
            elif cleanup.has_pending_cleanup:
                # A failed directory sync can leave the pending record visible.
                with self.path.open('rb') as stream:
                    os.fsync(stream.fileno())
                sync_folder(self.path.parent)

    def spending_decision(self, state: LedgerEvidence, settings_path: Path, now: int) -> SpendingDecision:
        """Validate account evidence and apply the shared bill cap to a proposed reservation."""
        decision = self._decide(state, settings_path, 'start', now)
        if not isinstance(decision, SpendingAllowed):
            return decision
        policy, costs = decision.evidence.policy, decision.evidence.costs
        if isinstance(policy, SpendingPolicyUnavailable) or isinstance(costs, CostEvidenceUnavailable):
            return SpendingUnavailable(now, 'Spending evidence is unavailable', decision.evidence)
        breach = self.reservation_breach(state, policy, now, costs)
        if isinstance(breach, LimitBreach):
            record_limit_event(state, policy, breach.period, breach.key, breach.count, breach.limit, now)
            return SpendingRefused(now, breach.reason, decision.evidence)
        return decision

    def placement_spending_preview(self, state: LedgerEvidence, settings_path: Path, now: int) -> SpendingDecision:
        """Project spending for placement with one read of the pricing inputs."""
        return self._decide(state, settings_path, 'start', now, placement_preview=True)

    def reservation_breach(self, state: LedgerEvidence, settings: SpendingSettings, now: int, costs: CostEstimate, *,
                           daily_limit: DailyLimitScope = COUNTED_IN_DAILY_LIMIT,
                           publish_index: bool = False) -> LimitBreach | WithinLimits:
        readings = self.read_bills()
        self.price_gates(state, readings, now, publish_index=publish_index)
        complete_days = self.read_complete_day_amounts(settings, now)
        return self.priced_reservation_breach(state, settings, now, _fixed_reserve(state, settings, readings, now, costs),
                                              readings, complete_days, daily_limit=daily_limit)

    @staticmethod
    def priced_reservation_breach(state: LedgerEvidence, settings: SpendingSettings, now: int,
                                  fixed: tuple[Decimal, Decimal], readings: Sequence[ChargeRead],
                                  complete_days: Sequence[CompleteDayAmount], memory: _GatePricing | None = None, *,
                                  daily_limit: DailyLimitScope = COUNTED_IN_DAILY_LIMIT) -> LimitBreach | WithinLimits:
        """Apply the account bill cap to the priced resource reservations.

        daily_limit is the scope of the booking under check: a booking outside the daily limit meets only the
        monthly limit. The daily count of every booking leaves out the runs outside the daily limit.
        """
        totals = _reservation_period_totals(state, settings, now, fixed, readings, complete_days, memory,
                                           daily_limit=daily_limit)
        return _reservation_limit_breach(totals, settings)


    def require_gate_launchable(self, attempt: str) -> GateReservation:
        """Refuse a saved launch while cleanup owns the booking."""
        return self._launchable_gate(self.read_open_gate_evidence(), attempt)

    @staticmethod
    def _launchable_gate(state: LedgerEvidence, attempt: str) -> GateReservation:
        booking = next((row for row in state.gate_reservations if row.attempt == attempt), None)
        if booking is None or not gate_is_open(booking):
            raise LedgerUnavailable('The gate booking is no longer open')
        if isinstance(booking.cleanup, GateCleanupPending):
            raise GateCleanupInProgress('The gate booking is in cleanup')
        return booking

    def gate_region(self, attempt: str, region: str) -> None:
        """Retain the region before AWS can accept a launch."""
        with self._locked(gate_only=True) as state:
            self._set_gate_region(state, attempt, region)
            self._save(state)

    def settle_archive_allowance(self, attempt: str, size_bytes: int, amount: Decimal) -> None:
        """Record the measured archive charge for an open or ended booking."""
        with self.transaction() as state:
            for index, booking in enumerate(state.gate_reservations):
                if booking.attempt != attempt:
                    continue
                if size_bytes > booking.root_gib * 1024**3:
                    raise ValueError('The archive exceeds the booked root volume size')
                record = state.gate_start_record
                if record is not None and not gate_is_open(booking):
                    ended = _GateBookingHistory(self.directory).ended_booking(record, attempt)
                    if ended is None:
                        raise LedgerUnavailable('The Hana archive has no ended booking')
                    state.gate_archive_allowances[ended.number] = amount
                else:
                    priced = (GateAllowance(amount, 'Hana archive measured size')
                              if isinstance(booking.state, GateTerminated) else booking.booked_allowance)
                    state.gate_reservations[index] = replace(booking, allowance_usd=amount, booked_allowance=priced)
                return
            raise ValueError('The Hana archive has no booking')

    def _set_gate_region(self, state: LedgerEvidence, attempt: str, region: str, *, client_token: str = '') -> None:
        booking = self._launchable_gate(state, attempt)
        state.gate_reservations[state.gate_reservations.index(booking)] = replace(
            booking, region=region, client_token=client_token or booking.client_token)

    def gate_owner(self, attempt: str, owner: GateWorkerOwner, *, now: float = 0) -> None:
        """Save the worker identity before an attempt can launch a box."""
        with self._locked(gate_only=True) as state:
            self._set_gate_owner(state, attempt, owner, now)

    def _set_gate_owner(self, state: LedgerEvidence, attempt: str, owner: GateWorkerOwner, now: float) -> None:
        booking = self._launchable_gate(state, attempt)
        if booking.placement_claim and booking.expires <= now:
            raise LedgerUnavailable('The gate booking cannot take a worker')
        state.gate_reservations[state.gate_reservations.index(booking)] = replace(booking, owner=owner)
        self._save(state)

    def record_gate_quota_refusal(self, pool: SpotQuotaPool, now: float) -> None:
        """Save the latest refusal time and live vCPU count for the pool."""
        with self._locked(gate_only=True) as state:
            at = int(now)
            if any(row.pool == pool and row.at > at for row in state.gate_quota_refusals):
                return
            state.gate_quota_refusals = [row for row in state.gate_quota_refusals if row.pool != pool]
            state.gate_quota_refusals.append(GateQuotaRefusal(pool, state.live_gate_vcpus(now).get(pool, 0), at))
            self._save(state)

    def record_gate_runtime(self, attempt: str, instance: str,
                            observation: GateRuntimeObservation | GateGuestRuntime) -> None:
        """Record the runtime evidence for the selected instance."""
        with self._locked(gate_only=True) as state:
            for index, booking in enumerate(state.gate_reservations):
                if booking.attempt != attempt or not (
                        booking.state == GateRunning(instance) or isinstance(booking.state, GateLaunchPending)
                        and isinstance(booking.cleanup, GateCleanupPending)
                        and booking.cleanup.targets.instances == (instance,)):
                    continue
                updated = booking.with_runtime_observation(observation)
                if updated != booking:
                    state.gate_reservations[index] = updated
                    self._save(state)
                return

    def resolve_gate(self, attempt: str, outcome: GateRunning | GateAbsent | GateTerminated, *, instance_type: str = '',
                     expected_owner: GateWorkerOwner | GateOwnerUnknown | NoGateCleanupOwnerCheck = NO_GATE_CLEANUP_OWNER_CHECK,
                     cleanup: GateCleanupTargets | GateCleanupNotStarted = GATE_CLEANUP_NOT_STARTED,
                     launch_sent_at: float | NoGateLaunchSend = NO_GATE_LAUNCH_SEND,
                     observation: GateRuntimeObservation | None = None,
                     instance_not_found: bool = False,
                     unsent_client_token: str | None = None,
                     lock_wait: LedgerLockDeadline | Literal['until available', 'no wait'] = 'until available',
                     settings_path: Path | None = None) -> None:
        """Preserve termination and clear quota refusals only with a later launch send."""
        if not isinstance(outcome, GateRunning) and self._has_gate_start():
            update = partial(self._update_gate_resolution, attempt=attempt, outcome=outcome, instance_type=instance_type,
                expected_owner=expected_owner, cleanup=cleanup, launch_sent_at=launch_sent_at,
                observation=observation, instance_not_found=instance_not_found,
                unsent_client_token=unsent_client_token, price=False)
            with ledger_writer(self.directory), self._gate_start_publication_locks(lock_wait):
                self._close_gate_start(self.directory, settings_path or account_settings_path(), attempt, outcome.at, update)
            return
        with self._locked(lock_wait=lock_wait, gate_only=True) as state:
            if self._update_gate_resolution(state, attempt, outcome, instance_type=instance_type,
                    expected_owner=expected_owner, cleanup=cleanup, launch_sent_at=launch_sent_at,
                    observation=observation, instance_not_found=instance_not_found, unsent_client_token=unsent_client_token,
                    price=state.gate_start_record is None):
                self._save(state)

    def _update_gate_resolution(self, state: LedgerEvidence, attempt: str,
                                outcome: GateRunning | GateAbsent | GateTerminated, *, instance_type: str = '',
                                expected_owner: GateWorkerOwner | GateOwnerUnknown | NoGateCleanupOwnerCheck = NO_GATE_CLEANUP_OWNER_CHECK,
                                cleanup: GateCleanupTargets | GateCleanupNotStarted = GATE_CLEANUP_NOT_STARTED,
                                launch_sent_at: float | NoGateLaunchSend = NO_GATE_LAUNCH_SEND,
                                observation: GateRuntimeObservation | None = None, instance_not_found: bool = False,
                                unsent_client_token: str | None = None, price: bool = True) -> bool:
        booking = next((row for row in state.gate_reservations if row.attempt == attempt), None)
        if not isinstance(expected_owner, NoGateCleanupOwnerCheck) and not (
                isinstance(cleanup, GateCleanupTargets) and booking is not None
                and isinstance(booking.state, GateTerminated)):
            booking = require_gate_cleanup_owner(state, attempt, expected_owner)
        if booking is not None and isinstance(booking.state, GateTerminated):
            if isinstance(cleanup, GateCleanupTargets) and (booking.region != cleanup.region
                    or not booking.state.confirms(cleanup.instances)):
                raise GateCleanupSuperseded(f'Skipped gate cleanup for {attempt}: the selected instances changed')
            return False
        if unsent_client_token is not None and (booking is None or not isinstance(booking.state, GateLaunchPending)
                                                or booking.client_token not in ('', unsent_client_token)):
            raise GateCleanupSuperseded(f'Skipped gate cleanup for {attempt}: the booking has launch evidence')
        now = int(time.time()) if isinstance(outcome, GateRunning) else outcome.at
        billing_stopped_at: int | None = None
        termination_observed_at = outcome.at if isinstance(outcome, GateTerminated) else None
        running_started_at: int | None = None
        instance_last_seen_at: int | None = None
        guest_boot_at: int | None = None
        termination_reason_code = ''
        spot_interruption_observed_at: int | None = None
        if isinstance(cleanup, GateCleanupTargets):
            if (booking is None or not isinstance(booking.cleanup, GateCleanupPending)
                    or booking.cleanup.targets != cleanup or not isinstance(outcome, GateTerminated)
                    or outcome.instance_id not in cleanup.instances):
                raise GateCleanupSuperseded(f'Skipped gate cleanup for {attempt}: the selected instances changed')
            outcome = replace(outcome, additional_instances=tuple(
                sorted(set(cleanup.instances) - {outcome.instance_id})))
        elif booking is not None and isinstance(booking.cleanup, GateCleanupPending):
            raise GateCleanupInProgress('The gate booking is in cleanup')
        if booking is not None:
            same_instance = (outcome == booking.state or
                             isinstance(booking.state, GateRunning) and isinstance(outcome, GateTerminated)
                             and booking.state.instance_id in (outcome.instance_id, *outcome.additional_instances)
                             or isinstance(booking.state, GateLaunchPending) and isinstance(cleanup, GateCleanupTargets))
            if same_instance or isinstance(outcome, GateRunning) and isinstance(booking.state, GateLaunchPending):
                if observation is not None:
                    booking = booking.with_runtime_observation(observation)
                running_started_at = booking.running_started_at
                instance_last_seen_at = booking.instance_last_seen_at
                guest_boot_at = booking.guest_boot_at
                termination_reason_code = booking.termination_reason_code
                billing_stopped_at = booking.billing_stopped_at
                spot_interruption_observed_at = booking.spot_interruption_observed_at
                if booking.termination_observed_at is not None:
                    termination_observed_at = booking.termination_observed_at
                elif instance_not_found:
                    termination_observed_at = next(at for at in (
                        instance_last_seen_at, running_started_at, booking.at) if at is not None)
            if isinstance(outcome, GateTerminated):
                end = outcome.at
                if isinstance(booking.cleanup, GateCleanupPending) and isinstance(booking.cleanup.result_seen_at, int):
                    end = booking.cleanup.result_seen_at
                if billing_stopped_at is not None:
                    end = min(end, billing_stopped_at)
                outcome = replace(outcome, at=end)
        quota_pause_seconds = inf
        if state.gate_quota_refusals:
            try:
                quota_pause_seconds = conf.read_or_repository('cloud_gate').whole('capacity_pause.maximum_seconds')
            except conf.Unusable:
                # Keep refusal marks when the pause duration is unavailable.
                pass
        state.gate_reservations = [replace(row, state=outcome, instance_type=instance_type or row.instance_type,
                                           running_started_at=running_started_at,
                                           termination_observed_at=termination_observed_at,
                                           termination_reason_code=termination_reason_code,
                                           instance_last_seen_at=instance_last_seen_at,
                                           guest_boot_at=guest_boot_at,
                                           spot_interruption_observed_at=spot_interruption_observed_at,
                                           billing_stopped_at=billing_stopped_at,
                                           cleanup=GATE_CLEANUP_NOT_STARTED)
                                   if row.attempt == attempt else row for row in state.gate_reservations]
        if (isinstance(outcome, GateRunning) and booking is not None
            and not isinstance(launch_sent_at, NoGateLaunchSend) and isfinite(launch_sent_at)):
            pool = SpotQuotaPool(booking.region, spot_quota_class(instance_type or booking.instance_type))
            # An integer refusal time cannot establish order within the same second.
            state.gate_quota_refusals = [row for row in state.gate_quota_refusals
                                        if row.pool != pool or launch_sent_at < row.at + 1]
        state.clear_expired_quota_refusals(now, quota_pause_seconds)
        if price:
            self.price_gates(state, self.read_bills(), now)
        return True

    def observe(self, observation: InstanceObservation, *, confirms_transition: bool = False) -> None:
        if observation.state == "unknown":
            raise ObservationRejected("unknown does not confirm an instance lifecycle state")
        with self._locked() as state:
            conflicts = [r for r in state.observations if r.at == observation.at and r.state not in (observation.state, "unknown")]
            if conflicts:
                if not confirms_transition:
                    raise LedgerUnavailable("conflicting instance observations")
                state.observations = [r for r in state.observations if r not in conflicts]
            if observation not in state.observations:
                state.observations.append(observation)
            self._save(state)

    def pending_compute_requests(self) -> tuple[ComputeRequest, ...]:
        if not self.path.exists():
            return ()
        return tuple(r for r in self.read_account_evidence().compute_requests if isinstance(r.resolution, ComputeUnconfirmed))

    def record_compute_request(self, request: ComputeRequest) -> None:
        with self._locked() as state:
            if any(isinstance(r.resolution, ComputeUnconfirmed) for r in state.compute_requests):
                raise LedgerUnavailable('reconcile the outstanding compute request before another deployment')
            state.compute_requests.append(request)
            self._save(state)

    def resolve_compute_request(self, request: ComputeRequest,
                                resolution: ComputeInstanceConfirmed | ComputeResourcesAbsent) -> None:
        with self._locked() as state:
            if request not in state.compute_requests or not isinstance(request.resolution, ComputeUnconfirmed):
                raise LedgerUnavailable('the compute request is no longer outstanding')
            state.compute_requests[state.compute_requests.index(request)] = replace(request, resolution=resolution)
            self._save(state)

    def record_price(self, sample: PriceSample) -> None:
        with self._locked() as state:
            if any(p.at == sample.at and p.usd_per_hour != sample.usd_per_hour for p in state.prices):
                raise LedgerUnavailable("conflicting price observations")
            if sample not in state.prices:
                state.prices.append(sample)
            self._save(state)

    def record_inventory(self, inventory: ResourceInventory) -> None:
        if (not inventory.resources and not inventory.builder_removed
                or len({p.name for p in inventory.resources}) != len(inventory.resources)):
            raise LedgerUnavailable("expected distinct priced resources")
        with self._locked() as state:
            if any(r.at == inventory.at and r != inventory for r in state.inventories):
                raise LedgerUnavailable("conflicting resource inventories")
            if inventory not in state.inventories:
                state.inventories.append(inventory)
            self._save(state)

    def reconcile(self, reading: CostReconciliation) -> None:
        if reading.period_end <= reading.period_start:
            raise LedgerUnavailable("invalid Cost Explorer period")
        with self._locked() as state:
            if reading in state.reconciliations:
                return
            state.reconciliations.append(reading)
            self._save(state)

    def refresh_prices(self, settings_path: Path, now: int,
                       fetch: Callable[[int], Sequence[PriceSample]]) -> bool:
        """Ask the injected source for prices only when the configured interval expires."""
        settings = read_settings(settings_path)
        with self._locked() as state:
            if state.price_refresh_at and now - state.price_refresh_at < settings.price_refresh_seconds:
                return False
            for sample in fetch(now):
                if sample not in state.prices:
                    state.prices.append(sample)
            state.price_refresh_at = now
            self._save(state)
        return True

    def _reconcile_charge(self, state: LedgerEvidence, reading: ChargeRead) -> None:
        key = (reading.period_start, reading.period_end, 'Cost Explorer')
        established: dict[str, Decimal] = {}
        query_usd = reading.query_usd
        request_fees_usd = reading.request_fees_usd
        for saved in state.reconciliations:
            if (saved.period_start, saved.period_end, saved.source) == key:
                if saved.at != reading.at:
                    query_usd += saved.query_usd
                    request_fees_usd += saved.request_fees_usd
                else:
                    query_usd = saved.query_usd
                    request_fees_usd = saved.request_fees_usd
                for day in saved.established_days:
                    established[day.day] = max(established.get(day.day, Decimal(0)), day.usd)
        values = (reading.at, reading.period_start, reading.period_end, reading.actual_usd, 'Cost Explorer', query_usd,
                  tuple(EstablishedDayCost(day, usd) for day, usd in sorted(established.items())), request_fees_usd)
        billed = _billed_request_usd(reading)
        reconciliation = (_ReconciliationWithBilledRequests(*values, billed_request_usd=billed) if billed
                          else CostReconciliation(*values))
        if reconciliation in state.reconciliations and state.charge_refresh_at >= reading.at:
            return
        state.reconciliations = [r for r in state.reconciliations
                                 if (r.period_start, r.period_end, r.source) != key]
        state.reconciliations.append(reconciliation)
        previous_success = state.charge_refresh_at
        state.charge_refresh_at = max(state.charge_refresh_at, reading.at)
        if state.charge_refresh_at != previous_success:
            self._save_cost_read_state(state)
        else:
            self._save_charge_fact(state)

    def _save_charge_fact(self, state: LedgerEvidence, *, watch: bool = False) -> None:
        """Retry publication of the saved read or fee without fetching another bill."""
        save = self._publish if watch else self._save
        for _ in range(2):
            try:
                save(state)
                return
            except SpendingInputsChanged:
                continue
        save(state)

    def _recover_saved_bills(self, state: LedgerEvidence,
                             settings: SpendingSettings) -> tuple[ChargeRead | MeasurementUnavailable, bool]:
        """Reconcile each day of the last query from its saved file; name the last good bill and if all days are saved."""
        newest = max((self.directory / 'charges').glob('*.json'), default=None)
        if newest is None:
            return MeasurementUnavailable('No account bill was read'), False
        previous = read_charge(newest)
        if not previous.account_bill:
            return MeasurementUnavailable('No account bill was read'), False
        complete = True
        for offset in range(settings.cost_explorer_lookback_days):
            saved_day = date.fromisoformat(previous.day) - timedelta(days=offset)
            path = self.directory / 'charges' / f'{saved_day.isoformat()}.json'
            if path.exists():
                reading = read_charge(path)
                if reading.account_bill and reading.at == previous.at:
                    self._reconcile_charge(state, reading)
                else:
                    complete = False
            else:
                complete = False
        return previous, complete

    def saved_charges(self, settings_path: Path) -> ChargeRead | MeasurementUnavailable:
        """Reconcile the saved bills without a paid read."""
        settings = read_settings(conf.read(settings_path))
        with self._locked(account_scope='bills') as state:
            last_good, _complete = self._recover_saved_bills(state, settings)
        return last_good

    @contextmanager
    def _account_refresh_lock(self) -> Generator[None]:
        """Serialize Cost Explorer reads and their results without blocking other ledger users."""
        self.directory.mkdir(parents=True, exist_ok=True)
        with ledger_writer(self.directory), self._cost_refresh_lock.open('a') as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            yield

    def refresh_charges(self, source: Path | SpendingSettings, now: int,
                        fetch: Callable[[int, int], Sequence[ChargeRead]], *,
                        request_clock: Callable[[], float] | None = None) -> ChargeRead | MeasurementUnavailable:
        """Refresh account bills at a time supplied by the caller."""
        clock = request_clock or _notice_clock(now, time.monotonic)
        first_request = (FirstCostExplorerRequest.RESERVE_AT_SEND if request_clock is not None
                         else FirstCostExplorerRequest.SLOT_RESERVED)
        settings_path = source if isinstance(source, Path) else None
        return self._refresh_account_charges(settings_path, source, now, clock=lambda: now, request_clock=clock,
            fetch=lambda start, end, _at, _fee: fetch(start, end), first_request=first_request, seconds_left=lambda: inf)

    def refresh_account_charges(self, settings_path: Path, notice_at: int, *, clock: Callable[[], float],
                                fetch: Callable[[int, int, int, Decimal], Sequence[ChargeRead] | None],
                                seconds_left: Callable[[], float] = lambda: inf,
                                settings: SpendingSettings | None = None,
                                request_clock: Callable[[], float] | None = None,
                                ) -> ChargeRead | MeasurementUnavailable:
        """Refresh account bills. A fetch result of None means the command did not start."""
        return self._refresh_account_charges(settings_path, settings or settings_path, notice_at,
            clock=clock, request_clock=request_clock or clock, fetch=fetch,
            first_request=FirstCostExplorerRequest.RESERVE_AT_SEND, seconds_left=seconds_left)

    def _refresh_account_charges(self, settings_path: Path | None, source: Path | SpendingSettings, notice_at: int, *,
                                 clock: Callable[[], float], request_clock: Callable[[], float],
                                 fetch: Callable[[int, int, int, Decimal], Sequence[ChargeRead] | None],
                                 first_request: FirstCostExplorerRequest, seconds_left: Callable[[], float],
                                 ) -> ChargeRead | MeasurementUnavailable:
        def send_spending_notice(event: LimitEvent) -> bool | None:
            timeout = _notice_timeout(event.timeout_s, seconds_left)
            return send_limit_event(replace(event, timeout_s=timeout)) if timeout else None

        prioritize_notices = settings_path is not None
        if prioritize_notices:
            delivery = self._deliver_pending(settings_path, _notice_clock(notice_at, time.monotonic), send_spending_notice)
            if delivery is not _LimitNoticeDelivery.NO_ATTEMPT:
                return self.saved_charges(settings_path)
        configuration = (conf.read(settings_path) if settings_path is not None
                         else conf.read_or_repository('aws_target', missing_keys_from_repository=True))
        settings = read_settings(configuration) if isinstance(source, Path) else source
        request_retries = configuration.whole('cost_explorer_request_retries')

        with self._account_refresh_lock():
            # Use the sender's lock order to check notices and count the read together.
            notice_lock = (exclusive(self.directory / 'cost-notice.lock', wait=False) if prioritize_notices
                           else nullcontext(LockResult.ACQUIRED))
            with notice_lock as access, self._locked() as state:
                last_good, complete = self._recover_saved_bills(state, settings)
                now = int(clock())
                if seconds_left() <= 0 or access is LockResult.BUSY or (prioritize_notices and any(
                        event.delivery is DeliveryState.PENDING and event.retry_after <= now for event in state.events)):
                    return last_good
                last_attempt = state.last_cost_read_at()
                retry_wait = (last_attempt > state.charge_refresh_at
                              and now < last_attempt + configuration.whole('price_refresh_seconds'))
                due = not retry_wait and not (complete and isinstance(last_good, ChargeRead)
                                             and now < last_good.at + settings.cost_explorer_interval_seconds)
                can_read = due and (first_request is FirstCostExplorerRequest.RESERVE_AT_SEND
                                    or self._count_read(state, settings, now))
                if not can_read:
                    self._write_cost_read_status(state)
                pending_limits = tuple(cap for cap in state.charge_read_limit_notices.values()
                                       if isinstance(cap, ChargeReadLimitPending))
            if not can_read:
                self._retry_read_limit_notices(settings, now, last_good, pending_limits, seconds_left)
                return last_good
            day = charge_period_day(now)
            start, end = period_bounds(day, ZoneInfo('UTC'))
            lookback_day = (day - timedelta(days=settings.cost_explorer_lookback_days - 1)).isoformat()
            start -= (settings.cost_explorer_watch_days - 1) * 86400
            try:
                with self._read_cost_explorer(settings, now, request_clock, last_good, pending_limits,
                                             lambda: fetch(start, end, now, settings.cost_explorer_read_usd),
                                             first_request=first_request, seconds_left=seconds_left,
                                             prioritize_notices=prioritize_notices,
                                             request_retries=request_retries) as result:
                    if result is None:
                        return last_good
                    state, readings = result
                    estimate_state = replace(state)
                    saved_recent = [self._save_account_charge(estimate_state, settings, now, reading)
                                    for reading in readings if reading.day >= lookback_day]
                    for reading in saved_recent:
                        self._reconcile_charge(state, reading)
                    saved_older: list[ChargeRead] = []
                    for reading in readings:
                        if reading.day >= lookback_day:
                            continue
                        try:
                            saved = self._save_account_charge(estimate_state, settings, now, reading)
                            self._reconcile_charge(state, saved)
                            saved_older.append(saved)
                        except (OSError, ValueError, ArithmeticError) as error:
                            print(f'aws_target: cannot save watched bill for {reading.day}: {error!r}', file=sys.stderr)
            except CostExplorerReadStoppedAtLimit:
                raise
            except CostExplorerDailyLimit:
                return last_good
        self._notify_settled_changes(settings, now, seconds_left)
        saved_days = saved_recent or saved_older
        return saved_days[-1] if saved_days else MeasurementUnavailable('No account bills were saved')

    def probe_charges(self, settings_path: Path, clock: Callable[[], float],
                      fetch: Callable[[int, int, int, Decimal], Sequence[ChargeRead]]) -> None:
        """Probe the previous UTC day with the shared count and failure accounting."""
        configuration = conf.read(settings_path)
        settings = read_settings(configuration)
        request_retries = configuration.whole('cost_explorer_request_retries')
        with self._account_refresh_lock():
            with self._locked() as state:
                newest = max((self.directory / 'charges').glob('*.json'), default=None)
                previous = read_charge(newest) if newest is not None else None
                last_good: ChargeRead | MeasurementUnavailable = (
                    previous if previous is not None and previous.account_bill
                    else MeasurementUnavailable('No account bill was read'))
                now = int(clock())
                can_read = self._count_read(state, settings, now, charge_request=True)
                pending_limits = tuple(cap for cap in state.charge_read_limit_notices.values()
                                       if isinstance(cap, ChargeReadLimitPending))
            today = now - now % 86400
            if not can_read:
                self._retry_read_limit_notices(settings, now, last_good, pending_limits, lambda: inf)
                raise CostExplorerDailyLimit(settings.cost_explorer_daily_limit, today + 86400)
            with self._read_cost_explorer(settings, now, clock, last_good, pending_limits,
                                         lambda: fetch(today - 86400, today, now, settings.cost_explorer_read_usd),
                                         first_request=FirstCostExplorerRequest.FEE_RESERVED,
                                         request_retries=request_retries):
                pass

    @contextmanager
    def _read_cost_explorer(self, settings: SpendingSettings, now: int, clock: Callable[[], float],
                            last_good: ChargeRead | MeasurementUnavailable,
                            pending_limits: tuple[ChargeReadLimitPending, ...],
                            fetch: Callable[[], Sequence[ChargeRead] | None], *,
                            first_request: FirstCostExplorerRequest, request_retries: int,
                            seconds_left: Callable[[], float] = lambda: inf,
                            prioritize_notices: bool = False,
                            ) -> Generator[tuple[LedgerEvidence, Sequence[ChargeRead]] | None]:
        """Reserve each request before sending it. Hold the ledger lock while saving the result."""
        attempt_at = now
        first_reserved = first_request is not FirstCostExplorerRequest.RESERVE_AT_SEND
        first_fee_saved = first_request is FirstCostExplorerRequest.FEE_RESERVED
        reserved_attempts = 0
        before_attempt: tuple[list[int], dict[int, ChargeReadLimitPending | ChargeReadNoticeDelivered]] | None = None

        def release_reservation(state: LedgerEvidence, at: int, *, fee_saved: bool) -> None:
            state.cost_explorer_reads.remove(at)
            if fee_saved:
                state.cost_explorer_request_fees.remove(CostExplorerRequestFee(at, settings.cost_explorer_read_usd))
            day_start = at - at % 86400
            if state.charge_read_limit_notices.get(day_start) == ChargeReadLimitPending(at, settings.cost_explorer_daily_limit):
                del state.charge_read_limit_notices[day_start]

        def reserve_attempt(first: bool) -> None:
            nonlocal attempt_at, before_attempt, first_fee_saved, pending_limits, reserved_attempts
            check_notices = first and prioritize_notices and not first_reserved
            notice_lock = (exclusive(self.directory / 'cost-notice.lock', wait=False) if check_notices
                           else nullcontext(LockResult.ACQUIRED))
            with notice_lock as access, self._locked() as state:
                attempt_at = int(clock())
                if first and not first_reserved and (seconds_left() <= 0 or access is LockResult.BUSY
                        or (check_notices and any(event.delivery is DeliveryState.PENDING
                            and event.retry_after <= attempt_at for event in state.events))):
                    raise _CostExplorerReadDeferred
                request_day = attempt_at - attempt_at % 86400
                moving_reservation = first and first_reserved
                if moving_reservation and first_fee_saved and attempt_at == now:
                    reserved_attempts += 1
                    return
                if moving_reservation:
                    release_reservation(state, now, fee_saved=first_fee_saved)
                    first_fee_saved = False
                before_attempt = state.cost_explorer_reads, state.charge_read_limit_notices
                try:
                    allowed = self._count_read(state, settings, attempt_at, charge_request=True,
                                               replaces_reservation=moving_reservation)
                finally:
                    pending_limits = tuple(cap for cap in state.charge_read_limit_notices.values()
                                           if isinstance(cap, ChargeReadLimitPending))
                if moving_reservation and not allowed:
                    self._save_cost_read_state(state)
                if not allowed:
                    limit = CostExplorerDailyLimit if first else CostExplorerReadStoppedAtLimit
                    raise limit(settings.cost_explorer_daily_limit, request_day + 86400)
                reserved_attempts += 1

        def release_unstarted(count: int) -> None:
            nonlocal pending_limits
            if count < reserved_attempts:
                with self._locked() as state:
                    release_reservation(state, attempt_at, fee_saved=True)
                    if before_attempt is not None:
                        state.cost_explorer_reads, state.charge_read_limit_notices = before_attempt
                    self._save_cost_read_state(state)
                    pending_limits = tuple(cap for cap in state.charge_read_limit_notices.values()
                                           if isinstance(cap, ChargeReadLimitPending))

        deferred = False
        scheduled = first_request is not FirstCostExplorerRequest.FEE_RESERVED
        try:
            with paid_calls.count_cost_explorer_attempts(reserve_attempt, request_retries) as attempts:
                try:
                    readings = fetch()
                except _CostExplorerReadDeferred:
                    readings = None
                except BaseException as error:
                    try:
                        release_unstarted(attempts.count)
                        if isinstance(error, Exception) and (
                                reserved_attempts or first_reserved and not isinstance(error, CostExplorerDailyLimit)):
                            paid_requests = attempts.count if reserved_attempts else int(first_fee_saved)
                            request_fees_usd = settings.cost_explorer_read_usd * paid_requests
                            capped = isinstance(error, CostExplorerDailyLimit) or isinstance(
                                error.__cause__, CostExplorerDailyLimit)
                            self._record_read_failure(now, error, request_fees_usd=request_fees_usd,
                                                      counts_for_alert=scheduled and attempts.count > 0 and not capped)
                    except Exception as record_error:
                        print(f'aws_target: Cost Explorer failure accounting failed ({type(record_error).__name__})',
                              file=sys.stderr)
                    raise
            if readings is None:
                deferred = True
                release_unstarted(attempts.count)
                yield None
                return
            if attempts.count and readings:
                fee = settings.cost_explorer_read_usd * attempts.count
                readings = (*readings[:-1], replace(readings[-1], query_usd=fee, request_fees_usd=fee))
            with self._locked() as state:
                if scheduled and attempts.count and readings:
                    if not isinstance(state.charge_read_notice, NoChargeReadNotice):
                        state.charge_read_notice = NoChargeReadNotice()
                        self._save_cost_read_state(state)
                    _record_cost_read_alert(state.charge_read_notice)
                yield state, readings
        finally:
            if not deferred:
                self._retry_read_limit_notices(settings, attempt_at, last_good, pending_limits, seconds_left)

    def _retry_read_limit_notices(self, settings: SpendingSettings, now: int,
                                 last_good: ChargeRead | MeasurementUnavailable,
                                 pending: tuple[ChargeReadLimitPending, ...], seconds_left: Callable[[], float]) -> None:
        for notice in pending:
            timeout = _notice_timeout(settings.notification_timeout_s, seconds_left)
            if timeout == 0:
                return
            try:
                at_cap = replace(settings, cost_explorer_daily_limit=notice.limit, notification_timeout_s=timeout)
                today = now // 86400 == notice.at // 86400
                delivered = (send_read_limit_notice(at_cap, notice.at, notice.limit, last_good) if today else
                             send_read_limit_notice(at_cap, notice.at, notice.limit, last_good, retry_at=now))
                if delivered:
                    with self._locked() as state:
                        day_start = notice.at - notice.at % 86400
                        state.charge_read_limit_notices[day_start] = ChargeReadNoticeDelivered(notice.at)
                        self._save(state)
                    continue
            except Exception:
                pass
            print('aws_target: the Cost Explorer read limit notice remains pending', file=sys.stderr)

    def _record_read_failure(self, now: int, error: Exception, *, request_fees_usd: Decimal,
                             counts_for_alert: bool) -> None:
        query_usd = request_fees_usd or (error.query_usd if isinstance(error, ChargeReadError) else Decimal(0))
        reason = str(error) or type(error).__name__
        with self._locked() as state:
            state.charge_read_failures.append(ChargeReadFailure(now, reason, query_usd, request_fees_usd))
            if counts_for_alert:
                notice = state.charge_read_notice
                state.charge_read_notice = (ChargeReadNoticePending(now, 1) if isinstance(notice, NoChargeReadNotice)
                    else replace(notice, consecutive_failures=notice.consecutive_failures + 1))
            self._save_cost_read_state(state)
            if counts_for_alert:
                _record_cost_read_alert(state.charge_read_notice)

    def deliver_cost_read_notice(self, settings_path: Path) -> None:
        """Send the pending streak outside the ledger lock."""
        from scripts.alerts import switch

        with exclusive(self.directory / 'cost-read-notice.send.lock', wait=False) as access:
            if access is LockResult.BUSY:
                return
            with self._locked() as state:
                notice = state.charge_read_notice
                if not isinstance(notice, ChargeReadNoticePending) or notice.consecutive_failures < 2:
                    return
                if not switch.allowed(COST_READ_FAILED_ALERT):
                    _record_cost_read_alert(notice)
                    return
            recipient = send_read_failure_notice(settings_path, notice.at)
            if not recipient:
                print('aws_target: the Cost Explorer read failure notice remains pending', file=sys.stderr)
                return
            with self._locked() as state:
                current = state.charge_read_notice
                if isinstance(current, ChargeReadNoticePending) and current.at == notice.at:
                    state.charge_read_notice = ChargeReadNoticeDelivered(current.at, recipient, current.consecutive_failures)
                    self._save(state)
                    _record_cost_read_alert(state.charge_read_notice)

    def _count_read(self, state: LedgerEvidence, settings: SpendingSettings, now: int, *,
                    charge_request: bool = False, replaces_reservation: bool = False) -> bool:
        """Save the daily count before the read. Refuse a read past the daily limit."""
        day_start = now - now % 86400
        previous_reads = state.cost_explorer_reads
        previous_notices = state.charge_read_limit_notices
        state.cost_explorer_reads = [at for at in state.cost_explorer_reads if at >= day_start]
        limit = settings.cost_explorer_daily_limit
        if len(state.cost_explorer_reads) >= limit:
            return False
        state.cost_explorer_reads.append(now)
        if charge_request:
            state.cost_explorer_request_fees.append(CostExplorerRequestFee(now, settings.cost_explorer_read_usd))
        state.charge_read_limit_notices = {day: notice for day, notice in state.charge_read_limit_notices.items()
                                           if day >= day_start or isinstance(notice, ChargeReadLimitPending)}
        if len(state.cost_explorer_reads) == limit and day_start not in state.charge_read_limit_notices:
            state.charge_read_limit_notices[day_start] = ChargeReadLimitPending(now, limit)
        try:
            self._save_cost_read_state(state)
        except OSError as error:
            state.cost_explorer_reads = previous_reads
            state.charge_read_limit_notices = previous_notices
            if charge_request:
                _ = state.cost_explorer_request_fees.pop()
            if replaces_reservation or isinstance(error, AtomicDurabilityUnconfirmed):
                try:
                    self._save_cost_read_state(state)
                except OSError as release_error:
                    print(f'aws_target: cannot confirm the Cost Explorer reservation release: {release_error}',
                          file=sys.stderr)
            raise
        return True

    def _save_account_charge(self, state: LedgerEvidence, settings: SpendingSettings, now: int,
                             reading: ChargeRead) -> ChargeRead:
        estimated = Decimal(0)
        if state.inventories and any(inventory.at <= reading.period_end for inventory in state.inventories):
            costs = costs_from_evidence(state, settings, reading.period_end,
                                        window=datetime.fromtimestamp(reading.period_start, settings.accounting_zone).date())
            estimated = period_cost(costs.intervals, reading.period_start, reading.period_end)
        path = self.directory / 'charges' / f'{reading.day}.json'
        return _save_charge_read(path, replace(reading, at=now, estimated_usd=estimated), settings)

    def _notify_settled_changes(self, settings: SpendingSettings, now: int, seconds_left: Callable[[], float]) -> None:
        """Send one notice for all unsent changes to current amounts."""
        pending: list[_UnsentSettledChange] = []
        for path in self.bill_paths():
            try:
                record = _strict_charge_record(path.read_text())
                history = _decode_charge_history(record, _decode_charge(record))
                latest = history.latest
                if (not latest.account_bill or latest.at > now
                        or not matches_utc_charge_day(path.name, latest, date.fromisoformat(latest.day))):
                    continue
                change = _charge_settlement(history, settings)
                if isinstance(change, SettledChargeChanged) and change.newest_usd not in _sent_settled_changes(record):
                    pending.append(_UnsentSettledChange(latest.day, change))
            except (OSError, ValueError, ArithmeticError):
                continue
        if not pending:
            return
        timeout = _notice_timeout(settings.notification_timeout_s, seconds_left)
        if timeout == 0:
            return
        if not send_settled_changes(replace(settings, notification_timeout_s=timeout), pending):
            print('aws_target: settled amount notices remain pending for '
                  + ', '.join(notice.day for notice in pending), file=sys.stderr)
            return
        try:
            with self._locked():
                for notice in pending:
                    self._record_sent_settled_change(notice)
        except (OSError, ValueError, ArithmeticError) as error:
            print(f'aws_target: cannot record settled amount notices: {error!r}', file=sys.stderr)

    def _record_sent_settled_change(self, notice: _UnsentSettledChange) -> None:
        path = self.directory / 'charges' / f'{notice.day}.json'
        try:
            record = _strict_charge_record(path.read_text())
            confirmed = _sent_settled_changes(record)
            if notice.change.newest_usd in confirmed:
                return
            record['settled_change_notices_sent'] = [
                {'actual_usd': str(value)} for value in sorted(confirmed | {notice.change.newest_usd})]
            write_text_atomic(path, json.dumps(record, sort_keys=True) + '\n')
        except (OSError, ValueError, ArithmeticError) as error:
            print(f'aws_target: cannot record settled amount notice for {notice.day}: {error!r}', file=sys.stderr)

    @staticmethod
    def _keep_established_reconciliations(state: LedgerEvidence, costs: CostEstimate) -> None:
        established = {r: r for r in costs.established_reconciliations}
        state.reconciliations = [established.get(r, r) for r in state.reconciliations]

    def estimate(self, settings: SpendingSettings, now: int) -> CostEstimate:
        with self._pricing_account(account_settings_path()) as (state, publish):
            self.price_gates(state, self.read_bills(), now)
            costs = _charges(state, settings, now)
            self._keep_established_reconciliations(state, costs)
            publish()
            return costs

    def decision_is_current(self, decision: SpendingDecision) -> bool:
        """Confirm that durable evidence contains this exact decision."""
        try:
            with self._locked() as state:
                return state.decision == decision_record(decision)
        except (OSError, ValueError):
            return False

    def permission_for_decision(self, decision: SpendingDecision) -> AdmissionPermission:
        if not self.decision_is_current(decision):
            return PermissionUnavailable(decision.at, 'current decision has no durable publication')
        return decode_permission(decision_record(decision))

    def _guard_estimate(self, state: LedgerEvidence, settings: SpendingSettings, now: int,
                        readings: Sequence[ChargeRead]) -> CostEstimate:
        self.price_gates(state, readings, now)
        costs = _charges(state, settings, now, current_window=True)
        latest = max((row for row in readings if is_billed_day(row) and row.period_end <= now),
                     key=lambda row: row.day, default=None)
        if latest is None or not latest.usage_types:
            return costs
        return _add_idle_bill_carry(state, costs, settings, readings, latest)

    def _decide(self, state: LedgerEvidence, settings_path: Path,
                purpose: SpendingPurpose, now: int, *, placement_preview: bool = False) -> SpendingDecision:
        evidence = GuardEvidence(purpose, (), CostEvidenceUnavailable("costs have not been validated"))
        try:
            _ = self.reconcile_gpu_closure_copies(state, now)
            settings = read_settings(settings_path)
            evidence = GuardEvidence(purpose, settings.limits, evidence.costs, settings)
            readings = self.read_bills()
            costs = self._guard_estimate(state, settings, now, readings)
            evidence = GuardEvidence(purpose, settings.limits, costs, settings)
            if purpose != "deployment":
                _require_instance_observation(state)
            complete_days = self.read_complete_day_amounts(settings, now)
            daily_accrual, monthly_accrual = _guard_limit_amounts(state, settings, costs, readings, complete_days)
            daily, monthly = daily_accrual.amount, monthly_accrual.amount
            if daily.adjustment or monthly.adjustment:
                costs = replace(costs, daily=replace(costs.daily, usd=daily.adjusted_usage),
                                monthly=replace(costs.monthly, usd=monthly.adjusted_usage))
            evidence = GuardEvidence(purpose, settings.limits, costs, settings, daily.reserves, monthly.reserves)
            reason = ""
            for period, key, amount, limit in (
                ("daily", costs.daily.day, daily, settings.daily_limit_usd),
                ("monthly", costs.monthly.month, monthly, settings.monthly_limit_usd),
            ):
                if amount.limit_count < limit:
                    continue
                reason = reason or f"{period}_limit"
                record_limit_event(state, settings, period, key, amount.limit_count, limit, now)
            if not reason and placement_preview:
                breach = self.priced_reservation_breach(
                    state, settings, now, _fixed_reserve(state, settings, readings, now, costs), readings, complete_days)
                if isinstance(breach, LimitBreach):
                    reason = breach.reason
                    record_limit_event(state, settings, breach.period, breach.key, breach.count, breach.limit, now)
            return SpendingRefused(now, reason, evidence) if reason else SpendingAllowed(now, evidence)
        except SpendingConfigurationUnavailable as error:
            return SpendingUnavailable(now, str(error), GuardEvidence(purpose, error.limits, evidence.costs))
        except (OSError, ValueError, ArithmeticError) as error:
            return SpendingUnavailable(now, str(error), evidence)

    def save_limit_breach(self, snapshot: LedgerEvidence, settings: SpendingSettings, now: int, breach: LimitBreach,
                          *, ledger_locked: bool = False) -> bool:
        """Save the booking notice and report if it is pending."""
        event_id = f"{breach.period}:{breach.key}"
        if any(event.event_id == event_id and event.delivery is not DeliveryState.PENDING for event in snapshot.events):
            return False
        event = LimitEvent(event_id, now, breach.period, breach.count, breach.limit,
                           settings.notification_recipient, settings.notification_timeout_s)
        return self.save_limit_events((event,), ledger_locked=ledger_locked)

    def save_limit_events(self, events: Sequence[LimitEvent], *, ledger_locked: bool = False) -> bool:
        """Save notices under the ledger lock and report if any are pending."""
        if not events:
            return False
        try:
            ledger = nullcontext(self._read()) if ledger_locked else self._locked()
            with ledger as state:
                by_id = {event.event_id: event for event in state.events}
                added = [event for event in events if event.event_id not in by_id]
                if added:
                    state.events.extend(added)
                    self._save(state)
                return bool(added) or any(by_id[event.event_id].delivery is DeliveryState.PENDING for event in events)
        except (OSError, ValueError, ArithmeticError) as error:
            print(f"AWS limit notice could not be saved: {error}", file=sys.stderr)
            return False

    def deliver_limit_notices(self, settings_path: Path, now: float,
                              notify: Callable[[LimitEvent], bool] | None = None) -> None:
        """Send the pending limit notices after the ledger lock is released."""
        _ = self._deliver_pending(settings_path, _notice_clock(now, time.monotonic), notify or send_limit_event)

    def start_limit_notice_delivery(self, settings_path: Path, now: float,
                                    notify: Callable[[LimitEvent], bool] | None = None, *,
                                    daemon: bool = True) -> None:
        """Start a background sender for the saved limit notices."""
        try:
            Thread(target=self.deliver_limit_notices, args=(settings_path, now, notify or send_limit_event),
                   name="aws-limit-notices", daemon=daemon).start()
        except RuntimeError as error:
            print(f"AWS limit notice remains pending: {error}", file=sys.stderr)

    def _deliver_pending(self, settings_path: Path, clock: Callable[[], float],
                         notify: Callable[[LimitEvent], bool | None]) -> _LimitNoticeDelivery:
        attempted: set[str] = set()
        result = _LimitNoticeDelivery.NO_ATTEMPT

        def attempt_send(event: LimitEvent) -> bool | None:
            nonlocal result
            try:
                sent = notify(event)
            except Exception:
                sent = False
            if sent is not None:
                result = _LimitNoticeDelivery.ATTEMPTED
            return sent

        def pending_ids() -> list[str]:
            if not self.path.exists():
                return []
            return [event.event_id for event in self.read_account_evidence().events
                    if event.delivery is DeliveryState.PENDING and event.event_id not in attempted]

        try:
            pending = pending_ids()
            while pending:
                with exclusive(self.directory / "cost-notice.lock", wait=False) as lock:
                    if lock is LockResult.BUSY:
                        return _LimitNoticeDelivery.BUSY
                    for event_id in pending:
                        attempted.add(event_id)
                        try:
                            self._deliver_notice(event_id, settings_path, clock, attempt_send)
                        except (OSError, ValueError, ArithmeticError) as error:
                            print(f"AWS limit notice {event_id} remains pending: {error}", file=sys.stderr)
                # A caller that saved a notice during delivery may have found the lock busy.
                pending = pending_ids()
        except (OSError, ValueError, ArithmeticError) as error:
            print(f"AWS limit notice remains pending: {error}", file=sys.stderr)
        return result

    def _deliver_notice(self, event_id: str, settings_path: Path, clock: Callable[[], float],
                        notify: Callable[[LimitEvent], bool | None]) -> None:
        owner = DeliveryOwner(uuid4().hex)

        def save_if_owned(state: LedgerEvidence, event: LimitEvent) -> None:
            for index, saved in enumerate(state.events):
                if saved.event_id == event_id and saved.owner == owner:
                    state.events[index] = event
                    self._save(state)
                    return

        configuration = conf.read(settings_path, load=conf.read_bytes)
        for read_number in range(configuration.whole('notification_settings_read_attempts')):
            if read_number:
                configuration = conf.read(settings_path, load=conf.read_bytes)
            settings = read_settings(configuration)
            restore: LimitEvent | None = None
            try:
                with self._locked() as state:
                    index = next(index for index, event in enumerate(state.events) if event.event_id == event_id)
                    event = state.events[index]
                    if event.delivery is not DeliveryState.PENDING:
                        return
                    if configuration.stamp != conf.file_stamp(configuration.source):
                        continue
                    attempt_at = clock()
                    if event.period_has_ended(attempt_at, settings.accounting_zone):
                        state.events[index] = replace(event, delivery=DeliveryState.EXPIRED, owner=DeliveryUnowned())
                        self._save(state)
                        return
                    if event.retry_after > attempt_at:
                        return
                    # Older readers require a whole-second retry deadline.
                    attempt = replace(event, retry_after=ceil(attempt_at + settings.notification_retry_s), owner=owner)
                    state.events[index] = attempt
                    restore = event
                    self._save(state)
                    if configuration.stamp != conf.file_stamp(configuration.source):
                        continue
                    restore = None
            finally:
                if restore is not None:
                    with self._locked() as state:
                        save_if_owned(state, restore)

            notice = replace(attempt, recipient=settings.notification_recipient,
                             timeout_s=settings.notification_timeout_s)
            if attempt.period_has_ended(clock(), settings.accounting_zone):
                with self._locked() as state:
                    save_if_owned(state, replace(attempt, owner=DeliveryUnowned(), delivery=DeliveryState.EXPIRED))
                return
            sent = notify(notice)
            with self._locked() as state:
                if sent is None:
                    save_if_owned(state, event)
                    return
                delivery = DeliveryState.DELIVERED if sent else DeliveryState.PENDING
                save_if_owned(state, replace(attempt, owner=DeliveryUnowned(), delivery=delivery))
            return

    def guard(self, settings_path: Path, purpose: SpendingPurpose, now: float,
              notify: Callable[[LimitEvent], bool] = send_limit_event, *,
              clock: Callable[[], float] = time.monotonic, background: bool = False) -> SpendingDecision:
        delivery_time = _notice_clock(now, clock)
        decision_at = int(now)

        evidence = GuardEvidence(purpose, (), CostEvidenceUnavailable("ledger evidence is unavailable"))
        try:
            with self._pricing_account(settings_path) as (state, publish):
                decision = self._decide(state, settings_path, purpose, decision_at)
                evidence = decision.evidence
                state.decision = decision_record(decision)
                if isinstance(evidence.costs, CostEstimate):
                    self._keep_established_reconciliations(state, evidence.costs)
                publish()
                pending = any(event.delivery is DeliveryState.PENDING for event in state.events)
        except (OSError, ValueError, ArithmeticError) as error:
            return SpendingUnavailable(decision_at, str(error), evidence)
        if not pending:
            return decision
        if background:
            self.start_limit_notice_delivery(settings_path, delivery_time(), notify, daemon=False)
            return decision
        _ = self._deliver_pending(settings_path, delivery_time, notify)
        return decision


@dataclass(frozen=True)
class _SpendingFileVersion:
    device: int
    inode: int
    size: int
    modified_ns: int
    changed_ns: int

    @classmethod
    def from_stat(cls, status: os.stat_result) -> _SpendingFileVersion:
        return cls(status.st_dev, status.st_ino, status.st_size, status.st_mtime_ns, status.st_ctime_ns)

    def grew_from(self, old: _SpendingFileVersion) -> bool:
        return self.size > old.size and (self.device, self.inode) == (old.device, old.inode)


@dataclass(frozen=True)
class _SpendingFileMissing:
    """The file did not exist when the spending check read it."""


@dataclass(frozen=True)
class _GateLaunchPricing:
    version: _SpendingFileVersion | _SpendingFileMissing
    index: _LaunchIndex
    bookings: tuple[GateReservation, ...]
    count_days: tuple[str, ...]

    def require_current(self, path: Path) -> None:
        if _spending_file_version(path) == self.version:
            return
        launches = GateSpendingReader(path.parent)._read_launch_history()  # pyright: ignore[reportPrivateUsage]
        current = _spending_launch_index(launches)
        for group in batched(self.bookings, _BOOKING_GROUP_SIZE):
            attempts = [booking.attempt for booking in group]
            before = self.index.rows.select(attempts)
            after = current.rows.select(attempts)
            if any(current.terms(row, after.get(row.attempt)) != self.index.terms(row, before.get(row.attempt))
                   for row in group):
                raise SpendingInputsChanged('Cost files changed during the spending check')
        if any(current.counts.get(day, 0) != self.index.counts.get(day, 0) for day in self.count_days):
            raise SpendingInputsChanged('Cost files changed during the spending check')


@dataclass(frozen=True)
class _GateStartInputs:
    ledger: _SpendingFileVersion | _SpendingFileMissing
    spending_revision: str
    publication: tuple[tuple[Path, _SpendingFileVersion | _SpendingFileMissing], ...]
    launch_path: Path
    pricing_revision: str
    launch_pricing: _GateLaunchPricing | None = None

    @property
    def pricing(self) -> tuple[tuple[Path, _SpendingFileVersion | _SpendingFileMissing], ...]:
        return tuple(row for row in self.publication[1:] if self.launch_pricing is None or row[0] != self.launch_path)

    def without_ledger(self) -> _GateStartInputs:
        """Drop the ledger file version, the first publication row, for a key that reads the ledger content."""
        return replace(self, ledger=_SpendingFileMissing(), publication=self.publication[1:])

    def with_launch_pricing(self, launches: _SpendingFileRead[GateLaunchHistory] | _SpendingFileMissing,
                            bookings: Sequence[GateReservation], readings: Sequence[ChargeRead],
                            now: int) -> _GateStartInputs:
        index = _spending_launch_index(launches)
        bills = {reading.day: reading for reading in _billed_readings(readings, now)}
        days = sorted(bills)
        # Closed bookings use the launch day's S3 share. The bill rate can carry from another day.
        closed = (booking for booking in bookings if days and isinstance(booking.state, GateTerminated))
        priced_days = {days[max(0, bisect_right(days, datetime.fromtimestamp(
            index.terms(booking, launch).at, UTC).date().isoformat()) - 1)]
            for booking, launch in index.for_bookings(closed)}
        count_days = tuple(day for day in sorted(priced_days) if sum((row.usd for row in _gate_s3_usage(bills[day])), Decimal(0)))
        version = launches.version if isinstance(launches, _SpendingFileRead) else launches
        return replace(self, launch_pricing=_GateLaunchPricing(version, index, tuple(bookings), count_days))

    def require_current_journal(self) -> None:
        if self.launch_pricing is not None:
            self.launch_pricing.require_current(self.launch_path)

    def require_same_pricing(self, current: _GateStartInputs) -> None:
        previous_revision = self.spending_revision if self.launch_pricing is None else self.pricing_revision
        current_revision = current.spending_revision if self.launch_pricing is None else current.pricing_revision
        if previous_revision != current_revision or self.pricing != replace(current, launch_pricing=self.launch_pricing).pricing:
            raise SpendingInputsChanged('Cost files changed during the spending check')
        self.require_current_journal()


def _spending_file_version(path: Path) -> _SpendingFileVersion | _SpendingFileMissing:
    try:
        return _SpendingFileVersion.from_stat(path.stat())
    except FileNotFoundError:
        return _SpendingFileMissing()


def _spending_versions_match(versions: Iterable[tuple[Path, _SpendingFileVersion | _SpendingFileMissing]]) -> bool:
    return all(_spending_file_version(path) == version for path, version in versions)


@dataclass(frozen=True)
class _GateHistoryVersion:
    path: Path
    database: _SpendingFileVersion | _SpendingFileMissing
    wal: _SpendingFileVersion | _SpendingFileMissing

    @classmethod
    def read(cls, path: Path) -> _GateHistoryVersion | None:
        resolved = path.resolve()
        database = _spending_file_version(resolved)
        wal = _spending_file_version(resolved.with_name(resolved.name + '-wal'))
        # A checkpoint can move committed rows from the WAL to the database between reads.
        if database != _spending_file_version(resolved):
            return None
        # SQLite can create an empty WAL during a read.
        if isinstance(wal, _SpendingFileVersion) and wal.size == 0:
            wal = _SpendingFileMissing()
        return cls(resolved, database, wal)


@dataclass(frozen=True)
class _SpendingFileRead[Value]:
    """The value read at one file version."""
    version: _SpendingFileVersion
    value: Value


def _spending_launch_index(launches: _SpendingFileRead[GateLaunchHistory] | _SpendingFileMissing) -> _LaunchIndex:
    return (launches.value if isinstance(launches, _SpendingFileRead) else _EMPTY_GATE_HISTORY).index


def _read_spending_bytes(path: Path, version: _SpendingFileVersion) -> bytes:
    with path.open('rb') as stream:
        content = stream.read()
        if _SpendingFileVersion.from_stat(os.fstat(stream.fileno())) == version:
            return content
    raise SpendingInputsChanged(f'{path.name} changed during the spending check')


@dataclass(frozen=True)
class _GatePriceSettings:
    regions: tuple[str, ...] | None = None
    root_gib: int | None = None

    @classmethod
    def read(cls, needs_root: bool) -> _GatePriceSettings:
        configuration = aws_machines.read_configuration()
        return cls(configuration.words('regions'), configuration.whole('root_gib') if needs_root else None)

    def current(self) -> _GatePriceSettings:
        return self if self.regions is None else self.read(self.root_gib is not None)


def _gate_price_settings(bookings: Sequence[GateReservation], readings: Sequence[ChargeRead]) -> _GatePriceSettings:
    needs_root = (any(isinstance(row.state, GateTerminated) for row in bookings)
                  and any(row.usage_type.endswith('EBS:VolumeUsage.gp3') and row.quantity > 0
                          for reading in readings for row in reading.usage_types))
    if needs_root or any(not row.region for row in bookings):
        return _GatePriceSettings.read(needs_root)
    return _GatePriceSettings()


@dataclass(frozen=True)
class _ClosedGateCharge:
    original: GateReservation
    launch: _GateLaunch | None
    end_day: int
    priced: GateReservation
    intervals: tuple[ChargedInterval, ...]


@dataclass(frozen=True)
class _ClosedBuilderUsage:
    observations: list[InstanceObservation]
    prices: list[PriceSample]
    requests: tuple[ComputeRequest, ...]
    inventory_at: int
    window_start: int
    settings: SpendingSettings
    bills: tuple[ChargeRead, ...]


class _GatePricing:
    """Reuse prices and compute charges for closed gates."""

    def __init__(self) -> None:
        self.minimum_seconds: int = 0
        self.closed: dict[str, _ClosedGateCharge] = {}
        self.bill_key: tuple[tuple[ChargeRead, ...], dict[str, int], tuple[str, ...], int, bool] = ((), {}, (), 0, False)
        self.spot_version: _SpendingFileVersion | _SpendingFileMissing | None = None
        self.spot_prices: dict[tuple[str, str], Decimal] = {}
        self.builder: tuple[_ClosedBuilderUsage, int, tuple[ChargedInterval, ...]] | None = None

    def select_pricing_inputs(self, readings: Sequence[ChargeRead], now: int, counts: Mapping[str, int],
                              regions: tuple[str, ...], root_gib: int, spot_path: Path, keep_closed_spot: bool) -> None:
        eligible = tuple(_billed_readings(readings, now))
        paid_shares = {row.day: counts.get(row.day, 0) for row in eligible
                       if sum((usage.usd for usage in _gate_s3_usage(row)), Decimal(0))}
        key = eligible, paid_shares, regions, root_gib, keep_closed_spot
        spot_version = _spending_file_version(spot_path)
        spot_prices = self.spot_prices
        if spot_version != self.spot_version:
            spot_prices = {}
            if isinstance(spot_version, _SpendingFileVersion):
                try:
                    spot_prices = lowest_spot_prices(_decode_spot_prices(_read_spending_bytes(spot_path, spot_version)))
                except FileNotFoundError as error:
                    raise SpendingInputsChanged(f'{spot_path.name} changed during the spending check') from error
                except SpendingInputsChanged:
                    raise
                except (OSError, ValueError):
                    # The configured cap supplies the rate when prices are unavailable.
                    pass
        if self.bill_key != key or self.spot_prices != spot_prices:
            self.closed.clear()
        self.bill_key = key
        self.spot_prices = spot_prices
        self.spot_version = spot_version

    def gate_charges(self, row: GateReservation, now: int) -> tuple[ChargedInterval, ...]:
        saved = self.closed.get(row.attempt)
        if (isinstance(row.state, GateTerminated) and row.state.at <= now
                and saved is not None and saved.priced is row):
            return saved.intervals
        return _gate_compute_charges(row, now, self.minimum_seconds, reserve=True)

    def builder_usage(self, state: LedgerEvidence, settings: SpendingSettings, readings: Sequence[ChargeRead], now: int
                     ) -> tuple[tuple[ChargedInterval, ...], tuple[ChargedInterval, ...]]:
        if not state.inventories:
            raise LedgerUnavailable("a priced resource inventory is required before spending")
        inventory_at = min(row.at for row in state.inventories)
        start, reconciliations = _charge_window(state, now, 0)
        if any(row.period_end <= row.period_start for row in reconciliations):
            raise LedgerUnavailable("invalid Cost Explorer period")
        explorer = tuple(_explorer_charges(state, start, now, reconciliations))
        key = _ClosedBuilderUsage(state.observations, state.prices, tuple(state.compute_requests),
                                  inventory_at, start, settings, self.bill_key[0])
        saved = self.builder
        if (saved is not None and saved[0] == key and now >= saved[1]
                and all(row.at <= now for row in state.inventories)):
            return saved[2], explorer
        base = _charges(replace(state, gate_reservations=[], hana_compute=[], hana_storage=[]),
                        settings, now, require_fresh=False)
        usage = older_compute_intervals(base.intervals, readings, settings, now)
        # Builder usage cannot grow after confirmed termination and request closure.
        last = max((row for row in reversed(state.observations) if row.state != 'unknown'),
                   key=lambda row: row.at, default=None)
        if (last is not None and last.state == 'terminated'
                and all(not isinstance(row.resolution, ComputeUnconfirmed)
                        and row.resolution.at <= now for row in state.compute_requests)):
            self.builder = (replace(key, observations=state.observations.copy(), prices=state.prices.copy()), now, usage)
        return usage, explorer


@dataclass(frozen=True)
class _ChargeFileRead:
    bill: ChargeRead
    history: tuple[tuple[str, _ChargeReadHistory], ...]


@dataclass(frozen=True, eq=False, slots=True)
class _LaunchRowView(Mapping[str, object]):
    """Give callers private copies of containers in a launch row."""

    _row: Mapping[str, object]

    @classmethod
    def from_row(cls, row: dict[str, object]) -> _LaunchRowView:
        return cls(MappingProxyType({key: cls._freeze_container(value) for key, value in row.items()}))

    @staticmethod
    def _freeze_container(value: object) -> object:
        if isinstance(value, dict):
            return _LaunchRowView.from_row(cast(dict[str, object], value))
        if isinstance(value, list):
            return tuple(_LaunchRowView._freeze_container(item) for item in cast(list[object], value))
        return value

    @override
    def __getitem__(self, key: str) -> object:
        return self._copy_container(self._row[key])

    @staticmethod
    def _copy_container(value: object) -> object:
        if isinstance(value, _LaunchRowView):
            return dict(value)
        if isinstance(value, tuple):
            return [_LaunchRowView._copy_container(item) for item in cast(tuple[object, ...], value)]
        return value

    @override
    def get(self, key: str, default: object = None) -> object:
        if key in self._row:
            return self._copy_container(self._row[key])
        return default

    @override
    def __iter__(self) -> Iterator[str]:
        return iter(self._row)

    @override
    def __len__(self) -> int:
        return len(self._row)

    @override
    def __contains__(self, key: object) -> bool:
        return key in self._row


_JOURNAL_BLOCK_BYTES = 1 << 20
# Index rows read in one query, so a full read keeps no list with a span for each journal row.
_SPAN_ROWS_PER_QUERY = 1 << 12
_RUN_FIELDS = ('time', 'result', 'attempt', 'error_code', 'region', 'instance_type', 'availability_zone',
               'launched_at', 'mode', 'gate_s')
_OUTCOME_RESULTS = ('launched', 'finished', 'expired')
_OUTCOME_FORMAT = '1'


def _journal_lines(stream: BinaryIO, start: int, end: int) -> Iterator[tuple[int, bytes]]:
    """Read the lines in [start, end) in blocks with their offsets. The last line can have no newline."""
    _ = stream.seek(start)
    offset, pending, remaining = start, b'', end - start
    while remaining > 0:
        block = stream.read(min(_JOURNAL_BLOCK_BYTES, remaining))
        if not block:
            break
        remaining -= len(block)
        data = pending + block if pending else block
        first = 0
        while (newline := data.find(b'\n', first)) >= 0:
            yield offset, data[first:newline + 1]
            offset += newline + 1 - first
            first = newline + 1
        pending = data[first:]
    if pending:
        yield offset, pending


# The fields of a launch row that the cost report reads (aws_costs.runs_by_day).
_REPORT_RUN_FIELDS = ('attempt', 'result', 'time', 'instance_type', 'availability_zone', 'region', 'mode', 'gate_job',
                      'unit')


def _report_row_time(row: Mapping[str, object]) -> float | None:
    """The row time as the cost report reads it, or None when the row has no readable time."""
    try:
        return float(str(row['time']))
    except (KeyError, ValueError):
        return None


# The fields that _select_report_rows reads from a row, by result. A row with another result supplies only its reason.
_REPORT_ROW_FIELDS: Mapping[str, tuple[str, ...]] = {
    'launched': _REPORT_RUN_FIELDS, 'finished': ('attempt', 'result', 'time'),
    'fallback': ('attempt', 'result', 'time', 'gate_job')}
_REPORT_ROW_FIELDS_TEXT = str(_REPORT_ROW_FIELDS)


def _report_projection(row: Mapping[str, object]) -> str:
    """Keep the fields that _select_report_rows reads. The function skips a row with no readable time."""
    if _report_row_time(row) is None:
        return '{}'
    result = row.get('result')
    fields = _REPORT_ROW_FIELDS.get(result, ('time',)) if isinstance(result, str) else ('time',)
    return json.dumps({key: row[key] for key in (*fields, 'reason') if key in row}, separators=(',', ':'))


def _select_report_rows(rows: Iterable[tuple[bool, Mapping[str, object]]], since: float) -> tuple[dict[str, object], ...]:
    """Select the cost report rows from pairs of a gate history mark and a journal row.

    Keep the first timed launch and the last timed finish for each attempt.
    Also keep the last timed fallback with a unit name for each attempt.
    Keep each gate reason newer than since.
    """
    launched: dict[str, dict[str, object]] = {}
    finished: dict[str, dict[str, object]] = {}
    fallbacks: dict[str, dict[str, object]] = {}
    reasons: list[dict[str, object]] = []
    for gate_history, row in rows:
        at = _report_row_time(row)
        if at is None:
            continue
        attempt, result = row.get('attempt'), row.get('result')
        if isinstance(attempt, str) and isfinite(at) and int(at) >= 0:
            if result == 'launched' and attempt not in launched:
                launched[attempt] = {key: row[key] for key in _REPORT_RUN_FIELDS if key in row}
            elif result == 'finished':
                finished[attempt] = {'attempt': attempt, 'result': result, 'time': row['time']}
            elif result == 'fallback' and isinstance(job := row.get('gate_job'), dict):
                unit = cast(dict[str, object], job).get('unit')
                if isinstance(unit, str) and unit:
                    fallbacks[attempt] = {key: row[key] for key in ('attempt', 'result', 'time', 'gate_job')}
        if gate_history and 'reason' in row and at > since:
            reasons.append({'time': row['time'], 'reason': row['reason']})
    return (*launched.values(), *finished.values(), *fallbacks.values(), *reasons)


def _journal_row(line: bytes) -> dict[str, object]:
    return _strip_gate_timings(mapping(cast(object, json.loads(line))))


def _line_digest(line: bytes) -> int:
    return int.from_bytes(blake2b(line, digest_size=8).digest(), 'little', signed=True)


# One index row for each journal line, in journal order.
# - start, stop and digest locate and check the journal line.
# - slim holds the run history fields. It is NULL for a row with no readable time.
# - at is NULL for a row with no time or a NaN time, so time windows skip the row.
# - launch_at, launch_type and launch_day mark the first launch of an attempt.
# - cap_kind and cap_at hold a launch or a zone refusal that a capacity pause counts.
_LAUNCH_COLUMNS = ('position', 'start', 'stop', 'digest', 'at', 'slim', 'result', 'attempt', 'launch_at',
                   'launch_type', 'launch_day', 'cap_kind', 'cap_at', 'region', 'instance_type', 'zone')
type _LaunchEntry = tuple[object, ...]
_LAUNCH_SELECT = ', '.join(_LAUNCH_COLUMNS)
_LAUNCH_INSERT = f'INSERT INTO rows VALUES ({", ".join("?" * (len(_LAUNCH_COLUMNS) + 1))})'
_MEMORY_ROWS = '(SELECT * FROM main.rows WHERE position < :count)'
_DISK_ROWS = '(SELECT * FROM base.rows WHERE position < :base_count)'
_BASE_ROWS = f'({_DISK_ROWS[1:-1]} UNION ALL {_MEMORY_ROWS[1:-1]})'
_MEMORY_OUTCOMES = '(SELECT * FROM main.report_outcomes WHERE position >= 0 AND position < :count)'
_DISK_OUTCOMES = '(SELECT * FROM base.report_outcomes WHERE position >= 0 AND position < :base_count)'
_BASE_OUTCOMES = f'({_DISK_OUTCOMES[1:-1]} UNION ALL {_MEMORY_OUTCOMES[1:-1]})'


def _create_launch_rows(connection: sqlite3.Connection) -> None:
    _ = connection.execute('CREATE TABLE rows (position INTEGER PRIMARY KEY, start INTEGER NOT NULL, '
        + 'stop INTEGER NOT NULL, digest INTEGER NOT NULL, at REAL, slim TEXT, result TEXT, attempt TEXT NOT NULL, '
        + 'launch_at INTEGER, launch_type TEXT, launch_day TEXT, cap_kind TEXT, cap_at REAL, region TEXT, '
        + 'instance_type TEXT, zone TEXT, seal INTEGER NOT NULL) STRICT')
    _ = connection.execute('CREATE INDEX rows_at ON rows (at, position) WHERE at IS NOT NULL')
    _ = connection.execute('CREATE INDEX rows_attempt ON rows (attempt, result, position)')
    _ = connection.execute('CREATE INDEX rows_capacity ON rows (region, instance_type, zone, cap_kind, cap_at, '
                           + 'position) WHERE cap_kind IS NOT NULL')
    _ = connection.execute('CREATE TABLE report_outcomes (position INTEGER PRIMARY KEY, '
                           + 'stop INTEGER NOT NULL, body TEXT NOT NULL, seal INTEGER NOT NULL) STRICT')


def _entry_seal(entry: _LaunchEntry) -> int:
    return _line_digest(repr(entry).encode())


def _launch_entry(position: int, start: int, stop: int, digest: int, row: Mapping[str, object],
                  prior: Callable[[str], tuple[bool, bool]]) -> _LaunchEntry:
    """Find the index columns of one journal row.

    prior tells if the attempt has an earlier launch row with a time, and an earlier launch row of any kind."""
    value = row.get('result')
    result = value if isinstance(value, str) else None
    attempt = str(row.get('attempt', ''))
    timed_before, launched_before = prior(attempt) if result == 'launched' else (False, False)
    launch: tuple[int | None, str | None, str | None] = (None, None, None)
    if result == 'launched' and not launched_before:
        first = float(str(row['time']))
        kind = row.get('instance_type')
        launch = (int(first), kind if isinstance(kind, str) else '',
                  datetime.fromtimestamp(first, ZoneInfo('UTC')).date().isoformat())
    try:
        at = float(str(row['time']))
    except (ValueError, KeyError):
        return (position, start, stop, digest, None, None, result, attempt, *launch, None, None, None, None, None)
    slim = json.dumps({key: row[key] for key in _RUN_FIELDS if key in row})
    launched = result == 'launched' and not (attempt and timed_before)
    refused = result == 'refused' and isinstance(code := row.get('error_code'), str) and code in GATE_ZONE_REFUSALS
    region, size, zone = (str(row.get(key, '')) for key in ('region', 'instance_type', 'availability_zone'))
    stamp = at
    if launched and isinstance(launched_at := row.get('launched_at'), (int, float)) and isfinite(launched_at):
        stamp = float(launched_at)
    capacity: tuple[str | None, float | None, str | None, str | None, str | None] = (None, None, None, None, None)
    if (launched or refused) and region and size and zone and isfinite(stamp):
        capacity = ('launched' if launched else 'refused', stamp, region, size, zone)
    return (position, start, stop, digest, None if isnan(at) else at, slim, result, attempt, *launch, *capacity)


def _slim_mapping(slim: object) -> Mapping[str, object]:
    return MappingProxyType(mapping(cast(object, json.loads(str(slim)))))


def _outcome_projection(row: Mapping[str, object]) -> str:
    body = {key: row[key] for key in _RUN_FIELDS if key in row}
    job = row.get('gate_job')
    if isinstance(job, dict) and isinstance(step := cast(dict[str, object], job).get('step'), str):
        body['gate_job'] = {'step': step}
    return json.dumps(body, separators=(',', ':'))


def _outcome_seal(position: int, stop: int, body: str) -> int:
    return _line_digest(repr((position, stop, body)).encode())


def _report_row_seal(position: int, stop: int, body: str) -> int:
    """Seal the body with the field list. A change of the list makes each saved row invalid."""
    return _outcome_seal(position, stop, _REPORT_ROW_FIELDS_TEXT + body)


@dataclass(frozen=True, slots=True)
class _LaunchBase:
    """The committed index rows below count that a history reads."""
    path: Path
    file: tuple[int, int]
    count: int
    immutable: bool
    outcomes: bool

    def alive(self) -> bool:
        try:
            status = self.path.stat()
        except OSError:
            return False
        return (status.st_dev, status.st_ino) == self.file


class _LaunchStore:
    """Query the rows of one history. The shared index holds the older rows and a memory database the newer rows."""

    def __init__(self, base: _LaunchBase | None, memory: sqlite3.Connection | None, count: int) -> None:
        self.base: _LaunchBase | None = base
        self._memory: sqlite3.Connection | None = None
        self.count: int = count
        self._lock: RLock = RLock()
        self._report_connection: sqlite3.Connection | None = None
        if memory is not None:
            self._keep(memory)

    def _keep(self, memory: sqlite3.Connection) -> None:
        self._memory = memory
        _ = finalize(self, memory.close)

    def readable(self) -> bool:
        return self.base is None or self.base.alive()

    def has_outcomes(self) -> bool:
        return self.base is None or self.base.outcomes

    def copied_memory(self) -> sqlite3.Connection:
        """Return a new memory database with the rows of this store that are not in the index."""
        memory = sqlite3.connect(':memory:', uri=True, check_same_thread=False)
        with self._lock:
            if self._memory is None:
                _create_launch_rows(memory)
            else:
                self._memory.backup(memory)
        return memory

    def _connection(self) -> sqlite3.Connection:
        if self._memory is None:
            memory = sqlite3.connect(':memory:', uri=True, check_same_thread=False)
            _create_launch_rows(memory)
            self._keep(memory)
            return memory
        return self._memory

    @contextmanager
    def report_queries(self) -> Generator[None]:
        """Keep one SQLite read transaction and its page cache for a publication."""
        base = self.base
        if base is None or base.immutable:
            yield
            return
        with self._lock:
            db = self._connection()
            try:
                db.execute('ATTACH DATABASE ? AS base', (base.path.as_uri() + '?mode=ro',)).close()
                try:
                    db.execute('PRAGMA base.cache_size = -32768').close()
                    db.execute('BEGIN').close()
                    self._report_connection = db
                    yield
                finally:
                    self._report_connection = None
                    db.rollback()
                    db.execute('DETACH DATABASE base').close()
            except sqlite3.DatabaseError as error:
                raise SpendingInputsChanged(f'{base.path.name} changed after the read: {error}') from error

    def rows(self, sql: str, parameters: Mapping[str, object] | None = None) -> list[tuple[object, ...]]:
        """Run a query on the rows below count. The query names the rows {rows}."""
        base = self.base
        if base is None and self._memory is None:
            return []
        values = {**(parameters or {}), 'count': self.count, 'base_count': base.count if base is not None else 0}
        with self._lock:
            memory = self._connection()
            if base is None:
                return memory.execute(sql.format(rows=_MEMORY_ROWS, outcomes=_MEMORY_OUTCOMES), values).fetchall()
            base_sql = sql.format(rows=_DISK_ROWS, outcomes=_DISK_OUTCOMES) if base.count == self.count else sql.format(
                rows=_BASE_ROWS, outcomes=_BASE_OUTCOMES)
            if self._report_connection is not None:
                return self._report_connection.execute(base_sql, values).fetchall()
            options = '?mode=ro&immutable=1' if base.immutable else '?mode=ro'
            for _ in range(2):
                # An immutable read sees no lock. Repeat it once if a checkpoint changed the file during the read.
                before = _spending_file_version(base.path)
                try:
                    _ = memory.execute('ATTACH DATABASE ? AS base', (base.path.as_uri() + options,))
                    try:
                        found = memory.execute(base_sql, values).fetchall()
                    finally:
                        _ = memory.execute('DETACH DATABASE base')
                except sqlite3.DatabaseError as error:
                    raise SpendingInputsChanged(f'{base.path.name} changed after the read: {error}') from error
                if not base.immutable or (before == _spending_file_version(base.path) and base.alive()):
                    return found
            raise SpendingInputsChanged(f'{base.path.name} changed during the read')

    def outcomes(self, condition: str, values: Mapping[str, object]) -> list[tuple[int, int, str, int]]:
        """Read and check the saved projections for the requested positions."""
        rows = cast(list[tuple[int, int, str, int]], self.rows(
            'SELECT position, stop, body, seal FROM {outcomes} WHERE ' + condition, values))
        if any(seal != _outcome_seal(position, stop, body) for position, stop, body, seal in rows):
            raise SpendingInputsChanged('The launch outcome index changed after the read')
        return rows

    def report_rows(self) -> dict[int, str]:
        """Read the saved report rows by position. Omit a damaged row. An older program can leave no table."""
        if self.base is None:
            return {}
        try:
            found = cast(list[tuple[int, int, str, int]], self.rows(
                'SELECT position, stop, body, seal FROM base.report_rows WHERE position < :base_count'))
        except SpendingInputsChanged:
            return {}
        return {position: body for position, stop, body, seal in found if seal == _report_row_seal(position, stop, body)}

    def entries(self, first: int) -> Iterator[tuple[_LaunchEntry, int]]:
        """Read the index rows from a position with their saved seals."""
        position = first
        while position < self.count:
            last = min(self.count, position + _SPAN_ROWS_PER_QUERY)
            found = self.rows(f'SELECT {_LAUNCH_SELECT}, seal FROM {{rows}} '
                              + 'WHERE position >= :first AND position < :last ORDER BY position',
                              {'first': position, 'last': last})
            if [row[0] for row in found] != list(range(position, last)):
                raise SpendingInputsChanged('Launch index rows are missing')
            for row in found:
                yield row[:-1], cast(int, row[-1])
            position = last


def _json_list(values: Iterable[object]) -> str:
    return json.dumps(list(values))


class _JournalRows(Sequence[Mapping[str, object]]):
    """Read launch rows from the journal by the spans in the index. Keep no rows in memory."""

    def __init__(self, path: Path, file: tuple[int, int], end: int, store: _LaunchStore,
                 tail: Mapping[str, object] | None = None) -> None:
        self.path: Path = path
        self.file: tuple[int, int] = file
        self._end: int = end
        self.store: _LaunchStore = store
        # A last line with no newline can change when a writer repairs it. Keep that one row as read.
        self.tail: Mapping[str, object] | None = tail

    @override
    def __len__(self) -> int:
        return self.store.count

    @overload
    def __getitem__(self, index: int) -> Mapping[str, object]: ...

    @overload
    def __getitem__(self, index: slice) -> Sequence[Mapping[str, object]]: ...

    @override
    def __getitem__(self, index: int | slice) -> Mapping[str, object] | Sequence[Mapping[str, object]]:
        positions = range(len(self))
        if isinstance(index, slice):
            return tuple(self.rows_at(positions[index]))
        row, = self.rows_at((positions[index],))
        return row

    @override
    def __iter__(self) -> Iterator[Mapping[str, object]]:
        return (row for _, _, row in self.spans_from(0))

    def spans_from(self, first: int) -> Iterator[tuple[int, int, Mapping[str, object]]]:
        """Stream the rows from a position with their byte bounds."""
        position = first
        while position < len(self):
            last = min(len(self), position + _SPAN_ROWS_PER_QUERY)
            spans = self.store.rows('SELECT position, start, stop, digest FROM {rows} '
                                    + 'WHERE position >= :first AND position < :last ORDER BY position',
                                    {'first': position, 'last': last})
            if [span[0] for span in spans] != list(range(position, last)):
                raise SpendingInputsChanged(f'{self.path.name} index rows are missing')
            yield from self._read(spans)
            position = last

    def rows_at(self, positions: Iterable[int]) -> Generator[Mapping[str, object]]:
        """Read the rows at the positions, in the given order."""
        yield from (row for _, _, row in self.spans_at(positions))

    def spans_at(self, positions: Iterable[int]) -> Iterator[tuple[int, int, Mapping[str, object]]]:
        """Read the rows at the positions with their byte bounds, in the given order."""
        wanted = tuple(positions)
        if not wanted:
            return
        unique = set(wanted)
        spans = {cast(int, span[0]): span for span in self.store.rows(
            'SELECT position, start, stop, digest FROM {rows} WHERE position IN (SELECT value FROM json_each(:positions))',
            {'positions': _json_list(unique)})}
        if len(spans) != len(unique):
            raise SpendingInputsChanged(f'{self.path.name} index rows are missing')
        yield from self._read(spans[position] for position in wanted)

    def _read(self, spans: Iterable[tuple[object, ...]]) -> Iterator[tuple[int, int, Mapping[str, object]]]:
        tail = len(self) - 1 if self.tail is not None else -1
        with self._open() as stream:
            for span in spans:
                position, start, stop, digest = cast(tuple[int, int, int, int], span)
                if position == tail and self.tail is not None:
                    yield start, self._end, self.tail
                    continue
                _ = stream.seek(start)
                line = stream.read(stop - start)
                if len(line) != stop - start or _line_digest(line) != digest:
                    raise SpendingInputsChanged(f'{self.path.name} changed after the read')
                yield start, stop, _LaunchRowView.from_row(_journal_row(line))

    def _open(self) -> BinaryIO:
        stream = self.path.open('rb')
        status = os.fstat(stream.fileno())
        if (status.st_dev, status.st_ino) != self.file or status.st_size < self._end:
            stream.close()
            raise SpendingInputsChanged(f'{self.path.name} changed after the read')
        return stream


class _LaunchPositions(Mapping[str, int]):
    """Map each attempt to the journal position of its last launch row with a time."""

    def __init__(self, store: _LaunchStore) -> None:
        self._store: _LaunchStore = store

    @override
    def __getitem__(self, key: str) -> int:
        (position,), = self._store.rows("SELECT MAX(position) FROM {rows} WHERE attempt = :attempt "
                                        + "AND result = 'launched' AND slim IS NOT NULL", {'attempt': key}) or [(None,)]
        if position is None:
            raise KeyError(key)
        return cast(int, position)

    @override
    def __iter__(self) -> Iterator[str]:
        return (cast(str, row[0]) for row in self._store.rows(
            "SELECT attempt FROM {rows} WHERE result = 'launched' AND slim IS NOT NULL "
            + 'GROUP BY attempt ORDER BY MIN(position)'))

    @override
    def __len__(self) -> int:
        (count,), = self._store.rows("SELECT COUNT(DISTINCT attempt) FROM {rows} "
                                     + "WHERE result = 'launched' AND slim IS NOT NULL") or [(0,)]
        return cast(int, count)

    def present(self, attempts: Iterable[str]) -> frozenset[str]:
        """Return the attempts that have a launch row with a time."""
        return frozenset(cast(str, row[0]) for row in self._store.rows(
            "SELECT DISTINCT attempt FROM {rows} WHERE attempt IN (SELECT value FROM json_each(:attempts)) "
            + "AND result = 'launched' AND slim IS NOT NULL", {'attempts': _json_list(set(attempts))}))


class _JournalLaunches(Mapping[str, Mapping[str, object]]):
    """Map each attempt to its last launched row. Keep no rows."""

    def __init__(self, records: _JournalRows, positions: _LaunchPositions) -> None:
        self._records: _JournalRows = records
        self.positions: _LaunchPositions = positions

    @override
    def __getitem__(self, key: str) -> Mapping[str, object]:
        return self._records[self.positions[key]]

    @override
    def __iter__(self) -> Iterator[str]:
        return iter(self.positions)

    @override
    def __len__(self) -> int:
        return len(self.positions)

    @override
    def __contains__(self, key: object) -> bool:
        return isinstance(key, str) and key in self.positions


class _FirstLaunches(Mapping[str, _GateLaunch]):
    """Map each attempt to the time and type of its first launch row."""

    def __init__(self, store: _LaunchStore) -> None:
        self._store: _LaunchStore = store

    @override
    def __getitem__(self, key: str) -> _GateLaunch:
        found = self._store.rows('SELECT launch_at, launch_type FROM {rows} '
                                 + 'WHERE attempt = :attempt AND launch_day IS NOT NULL', {'attempt': key})
        if not found:
            raise KeyError(key)
        (at, kind), = found
        return _GateLaunch(cast(int, at), cast(str, kind))

    @override
    def __iter__(self) -> Iterator[str]:
        return (cast(str, row[0]) for row in self._store.rows(
            'SELECT attempt FROM {rows} WHERE launch_day IS NOT NULL ORDER BY position'))

    @override
    def __len__(self) -> int:
        (count,), = self._store.rows('SELECT COUNT(*) FROM {rows} WHERE launch_day IS NOT NULL') or [(0,)]
        return cast(int, count)

    def select(self, attempts: Iterable[str]) -> dict[str, _GateLaunch]:
        """Read the first launches of the attempts in one query."""
        return {cast(str, attempt): _GateLaunch(cast(int, at), cast(str, kind)) for attempt, at, kind in self._store.rows(
            'SELECT attempt, launch_at, launch_type FROM {rows} WHERE attempt IN (SELECT value FROM json_each(:attempts)) '
            + 'AND launch_day IS NOT NULL', {'attempts': _json_list(set(attempts))})}

    def day_counts(self, since: float = -inf) -> Mapping[str, int]:
        """Count first launches on each UTC day."""
        return MappingProxyType({cast(str, day): cast(int, count) for day, count in self._store.rows(
            'SELECT launch_day, COUNT(*) FROM {rows} WHERE at >= :since AND launch_day IS NOT NULL GROUP BY launch_day',
            {'since': since})})


class _JournalAppend:
    """Stream the complete rows of a journal range. Keep the last line and a last line with no newline."""

    def __init__(self, stream: BinaryIO, start: int, end: int) -> None:
        self._lines: Iterator[tuple[int, bytes]] = _journal_lines(stream, start, end)
        self._start: int = start
        self.length: int = 0
        self.last: tuple[int, bytes] = (-1, b'')
        self.tail: tuple[int, bytes] | None = None

    def rows(self) -> Iterator[tuple[int, int, int, dict[str, object]]]:
        for offset, line in self._lines:
            self.length = offset + len(line) - self._start
            self.last = offset, line
            if not line.endswith(b'\n'):
                self.tail = offset, line
                return
            yield offset, offset + len(line), _line_digest(line), _journal_row(line)

    @property
    def ends_line(self) -> bool:
        return self.length > 0 and self.tail is None


@dataclass(frozen=True, slots=True, weakref_slot=True, eq=False)
class GateLaunchHistory:
    """One journal version for spending and outcome-time reports. Rows stay in the journal and the index."""

    records: _JournalRows
    use_saved_outcomes: bool = False

    @contextmanager
    def report_queries(self) -> Generator[None]:
        """Use the same index read transaction for the page queries."""
        with self.records.store.report_queries():
            yield

    @property
    def index(self) -> _LaunchIndex:
        return self.index_since(-inf)

    def index_since(self, since: float) -> _LaunchIndex:
        """Keep indexed attempt lookups and count launches from the given UTC day."""
        launches = _FirstLaunches(self.records.store)
        return _LaunchIndex(launches, launches.day_counts(since))

    @property
    def launches(self) -> _JournalLaunches:
        return _JournalLaunches(self.records, _LaunchPositions(self.records.store))

    def readable(self) -> bool:
        return self.records.store.readable()

    def reads_index(self, database: Path) -> bool:
        base = self.records.store.base
        return base is not None and base.path == database and base.alive()

    def _timed(self, order: str, since: float, through: float) -> list[tuple[object, ...]]:
        return self.records.store.rows(f'SELECT at, position, slim, result FROM {{rows}} '
                                       + f'WHERE at >= :since AND at <= :through ORDER BY {order}',
                                       {'since': since, 'through': through})

    def window(self, since: float, through: float) -> list[tuple[float, Mapping[str, object]]]:
        """Return the closed time window in journal order."""
        found = self._timed('position', since, through)
        return list(zip((cast(float, row[0]) for row in found),
                        self.records.rows_at(cast(int, row[1]) for row in found), strict=True))

    def time_window(self, since: float, through: float, *, results: Sequence[str] = ()
                    ) -> Iterator[tuple[float, Mapping[str, object]]]:
        """Read the closed window in time order. Keep journal order for equal times."""
        found = self.records.store.rows(
            'SELECT at, position FROM {rows} WHERE at >= :since AND at <= :through '
            + ('AND result IN (SELECT value FROM json_each(:results)) ' if results else '')
            + 'ORDER BY at, position', {'since': since, 'through': through, 'results': _json_list(results)})
        yield from zip((cast(float, row[0]) for row in found),
                       self.records.rows_at(cast(int, row[1]) for row in found), strict=True)

    def outcomes_with_launches(self, since: float, end: float, results: Sequence[str]
                               ) -> Iterator[tuple[Mapping[str, object], Mapping[str, object]]]:
        """Read outcomes and their last launches in one pass. Use time order for outcomes."""
        found = cast(list[tuple[int, str]], self.records.store.rows(
            'SELECT position, attempt FROM {rows} WHERE at >= :since AND at < :end '
            + 'AND result IN (SELECT value FROM json_each(:results)) ORDER BY at, position',
            {'since': since, 'end': end, 'results': _json_list(results)}))
        if not found:
            return
        launches = self._latest_launch_positions(attempt for _, attempt in found)
        pairs = [(position, launches.get(attempt)) for position, attempt in found]
        if self.records.store.has_outcomes():
            try:
                saved = self._saved_outcomes({*launches.values(), *(position for position, _ in found)})
            except SpendingInputsChanged:
                # The journal still has the rows that the outcome table lost.
                pass
            else:
                for position, launch in pairs:
                    yield saved[position], saved[launch] if launch is not None else {}
                return
        with closing(self.records.rows_at(position for pair in pairs for position in pair if position is not None)) as rows:
            for _, launch in pairs:
                yield next(rows), next(rows) if launch is not None else {}

    def _latest_launch_positions(self, attempts: Iterable[str]) -> dict[str, int]:
        return dict(cast(list[tuple[str, int]], self.records.store.rows(
            'SELECT attempt, MAX(position) FROM {rows} WHERE attempt IN (SELECT value FROM json_each(:attempts)) '
            + "AND result = 'launched' AND slim IS NOT NULL GROUP BY attempt",
            {'attempts': _json_list(set(attempts))})))

    def _saved_outcomes(self, positions: set[int]) -> dict[int, Mapping[str, object]]:
        """Read the rows at the positions from the outcome table. Refuse a missing or damaged row."""
        saved = {position: _slim_mapping(body) for position, _, body, _ in self.records.store.outcomes(
            'position IN (SELECT value FROM json_each(:positions))', {'positions': _json_list(positions)})}
        if len(saved) != len(positions):
            raise SpendingInputsChanged('The launch outcome index has missing rows')
        return saved

    def page_run_rows(self, since: float, end: float) -> tuple[list[tuple[float, Mapping[str, object]]],
                                                               dict[str, Mapping[str, object]]]:
        """Read the page window and the last launches of its outcomes from the index."""
        found = cast(list[tuple[float, int, str, str | None, str]], self.records.store.rows(
            'SELECT at, position, slim, result, attempt FROM {rows} WHERE at >= :since AND at < :end ORDER BY position',
            {'since': since, 'end': end}))
        completed = [(position, attempt) for _, position, _, result, attempt in found if result in ('finished', 'expired')]
        launches = self._latest_launch_positions(attempt for _, attempt in completed) if completed else {}
        positions = {*launches.values(), *(position for position, _ in completed)}
        saved = self._saved_outcomes(positions) if positions else {}
        rows = [(at, saved[position] if position in saved else _slim_mapping(slim)) for at, position, slim, _, _ in found]
        return rows, {attempt: saved[position] for attempt, position in launches.items()}

    def run_window(self, since: float, through: float) -> Iterator[tuple[float, Mapping[str, object]]]:
        """Stream the closed time window in journal order as slim rows. Read a fallback row in full.

        Read the window in parts, so the window rows are never all in memory."""
        after = -1
        while True:
            found = self.records.store.rows(
                'SELECT at, position, slim, result FROM {rows} WHERE at >= :since AND at <= :through '
                + 'AND position > :after ORDER BY position LIMIT :limit',
                {'since': since, 'through': through, 'after': after, 'limit': _SPAN_ROWS_PER_QUERY})
            fallback_positions = [cast(int, position) for _, position, _, result in found if result == 'fallback']
            fallback_rows = dict(zip(fallback_positions, self.records.rows_at(fallback_positions), strict=True))
            for at, position, slim, _ in found:
                fallback = fallback_rows.get(cast(int, position))
                yield cast(float, at), fallback if fallback is not None else _slim_mapping(slim)
            if len(found) < _SPAN_ROWS_PER_QUERY:
                return
            after = cast(int, found[-1][1])

    def newest_launch_at(self) -> float | None:
        """Return the time of the newest launched row. None means no launched row has a time."""
        found = self.records.store.rows("SELECT at FROM {rows} WHERE at IS NOT NULL AND result = 'launched' "
                                        + 'ORDER BY at DESC LIMIT 1')
        return cast(float, found[0][0]) if found else None

    def attempts_with_results(self, attempts: Iterable[str], results: Iterable[str]) -> frozenset[str]:
        """Return the given attempts that have a row of one of the results anywhere in the journal."""
        return frozenset(cast(str, row[0]) for row in self.records.store.rows(
            'SELECT DISTINCT attempt FROM {rows} WHERE attempt IN (SELECT value FROM json_each(:attempts)) '
            + 'AND result IN (SELECT value FROM json_each(:results))',
            {'attempts': _json_list(set(attempts)), 'results': _json_list(results)}))

    def window_attempts(self, since: float, through: float, results: Iterable[str]) -> frozenset[str]:
        """Return the attempts with a row of one of the results in the closed time window."""
        return frozenset(cast(str, row[0]) for row in self.records.store.rows(
            'SELECT DISTINCT attempt FROM {rows} WHERE at >= :since AND at <= :through '
            + 'AND result IN (SELECT value FROM json_each(:results))',
            {'since': since, 'through': through, 'results': _json_list(results)}))

    def run_time_window(self, since: float, through: float) -> Iterator[tuple[float, Mapping[str, object]]]:
        """Return the closed time window in time order as slim rows."""
        return ((cast(float, at), _slim_mapping(slim)) for at, _, slim, _ in self._timed('at, position', since, through))

    def run_launches(self, attempts: Iterable[str]) -> dict[str, Mapping[str, object]]:
        """Map each attempt to the slim row of its last launch. Read only the given attempts."""
        # SQLite takes the bare slim column from the row with the largest position.
        return {cast(str, attempt): _slim_mapping(slim) for attempt, slim, _ in self.records.store.rows(
            'SELECT attempt, slim, MAX(position) FROM {rows} WHERE attempt IN (SELECT value FROM json_each(:attempts)) '
            + "AND result = 'launched' AND slim IS NOT NULL GROUP BY attempt", {'attempts': _json_list(set(attempts))})}

    def attempt_rows(self, attempt: str) -> Iterator[Mapping[str, object]]:
        """Read the rows of one attempt in journal order."""
        return self.records.rows_at(cast(int, row[0]) for row in self.records.store.rows(
            'SELECT position FROM {rows} WHERE attempt = :attempt ORDER BY position', {'attempt': attempt}))

    def anonymous_relaunch_times(self, since: float = -inf) -> Iterator[float]:
        """Read the times of anonymous launches after the first one."""
        return (cast(float, at) for at, in self.records.store.rows(
            "SELECT at FROM {rows} WHERE attempt = '' AND result = 'launched' "
            + 'AND launch_day IS NULL AND at >= :since', {'since': since}))

    def span(self, since: float, before: float) -> tuple[int, int]:
        """Return the first and last positions that bound the time window in time order."""
        store = self.records.store
        bounds = {'since': since, 'before': before}
        # Select at too. Without it, SQLite sorts the whole window and does not merge the two parts by rows_at.
        first = store.rows('SELECT position, at FROM {rows} WHERE at >= :since AND at < :before '
                           + 'ORDER BY at, position LIMIT 1', bounds)
        last = store.rows('SELECT position, at FROM {rows} WHERE at >= :since AND at < :before '
                          + 'ORDER BY at DESC, position DESC LIMIT 1', bounds)
        return (cast(int, first[0][0]), cast(int, last[0][0])) if first and last else (-1, -1)

    def capacity_refusal_streaks(self, since: float, through: float, limit: int
                                ) -> Iterator[tuple[GateCapacityPair, float, int]]:
        """Return active refusal counts, up to the limit for the configured pause.

        A streak is the zone refusals of a pair after its last launch. Launch rows use launched_at when they have it."""
        store = self.records.store
        window = {'since': since, 'through': through}
        pairs = store.rows("SELECT DISTINCT region, instance_type, zone FROM {rows} WHERE cap_kind = 'refused' "
                           + 'AND at >= :since AND at <= :through ORDER BY region, instance_type, zone', window)
        match = 'region = :region AND instance_type = :size AND zone = :zone AND cap_at <= :through'
        for region, size, zone in pairs:
            pair = {'region': region, 'size': size, 'zone': zone, 'through': through}
            launch = store.rows(f"SELECT cap_at, position FROM {{rows}} WHERE {match} AND cap_kind = 'launched' "
                                + 'ORDER BY cap_at DESC, position DESC LIMIT 1', pair)
            last_at, last_position = launch[0] if launch else (-inf, -1)
            refusals = store.rows(
                f"SELECT cap_at FROM {{rows}} WHERE {match} AND cap_kind = 'refused' "
                + 'AND (cap_at > :last_at OR (cap_at = :last_at AND position > :last_position)) '
                + 'ORDER BY cap_at DESC, position DESC LIMIT :limit',
                {**pair, 'last_at': last_at, 'last_position': last_position, 'limit': limit})
            if refusals and (latest := cast(float, refusals[0][0])) >= since:
                yield (cast(str, region), cast(str, size), cast(str, zone)), latest, len(refusals)

    def with_appended_rows(self, path: Path, file: tuple[int, int], end: int,
                           rows: Iterable[tuple[int, int, int, dict[str, object]]], *, tail: bool = False
                           ) -> GateLaunchHistory:
        """Index the new rows by their journal spans and keep the original snapshot available."""
        records = self.records
        if records.tail is not None or len(records) and (path, file) != (records.path, records.file):
            raise SpendingInputsChanged(f'{path.name} changed during the spending check')
        store = records.store
        memory = store.copied_memory()
        timed: set[str] = set()
        launched: set[str] = set()

        def prior(attempt: str) -> tuple[bool, bool]:
            if attempt in timed:
                return True, True
            found = store.rows("SELECT MAX(slim IS NOT NULL) FROM {rows} WHERE attempt = :attempt "
                               + "AND result = 'launched'", {'attempt': attempt})
            earlier = found[0][0] if found else None
            return earlier == 1, earlier is not None or attempt in launched

        last: dict[str, object] | None = None
        count = len(records)
        try:
            for count, (start, stop, digest, row) in enumerate(rows, len(records) + 1):
                entry = _launch_entry(count - 1, start, stop, digest, row, prior)
                _ = memory.execute(_LAUNCH_INSERT, (*entry, _entry_seal(entry)))
                if entry[5] is not None and entry[6] in _OUTCOME_RESULTS:
                    body = _outcome_projection(row)
                    _ = memory.execute('INSERT INTO report_outcomes VALUES (?, ?, ?, ?)',
                                       (count - 1, stop, body, _outcome_seal(count - 1, stop, body)))
                last = row
                if entry[6] == 'launched':
                    launched.add(cast(str, entry[7]))
                    if entry[5] is not None:
                        timed.add(cast(str, entry[7]))
            memory.commit()
        except BaseException:
            memory.close()
            raise
        view = _LaunchRowView.from_row(last) if tail and last is not None else None
        return GateLaunchHistory(_JournalRows(path, file, end, _LaunchStore(store.base, memory, count), view))


_EMPTY_GATE_HISTORY = GateLaunchHistory(_JournalRows(Path(), (0, 0), 0, _LaunchStore(None, None, 0)))


@dataclass(frozen=True)
class _GateJournalMark:
    version: _SpendingFileVersion
    last_row_offset: int
    last_row_digest: bytes

    @classmethod
    def from_last_line(cls, version: _SpendingFileVersion, offset: int, line: bytes) -> _GateJournalMark:
        if not line.endswith(b'\n'):
            return cls(version, -1, b'')
        return cls(version, offset, sha256(line).digest())

    def append_matches(self, stream: BinaryIO, version: _SpendingFileVersion) -> bool:
        # migrate_gate_words uses a staged file and atomic replacement, which changes the file identity.
        if not 0 <= self.last_row_offset < self.version.size or not version.grew_from(self.version):
            return False
        _ = stream.seek(self.last_row_offset)
        return sha256(stream.read(self.version.size - self.last_row_offset)).digest() == self.last_row_digest

    def digest(self, count: int) -> bytes:
        return sha256(repr((self.version, self.last_row_offset, count)).encode() + self.last_row_digest).digest()


@dataclass(frozen=True)
class _CachedGateJournal:
    history: _SpendingFileRead[GateLaunchHistory]
    mark: _GateJournalMark
    needs_publication: bool = False


class _GateJournalIndex:
    """Share the launch index rows and their journal spans in SQLite."""

    def __init__(self, connection: sqlite3.Connection) -> None:
        self.connection: sqlite3.Connection = connection

    def create(self) -> None:
        _ = self.connection.execute('CREATE TABLE source (id INTEGER PRIMARY KEY CHECK (id = 1), '
            + 'device INTEGER, inode INTEGER, size INTEGER, mtime INTEGER, ctime INTEGER, '
            + 'last_row_offset INTEGER, last_row_digest BLOB, count INTEGER, digest BLOB) STRICT')
        _create_launch_rows(self.connection)

    def source(self) -> tuple[_GateJournalMark, int] | None:
        row = cast(tuple[int, int, int, int, int, int, bytes, int, bytes] | None, self.connection.execute(
            'SELECT device, inode, size, mtime, ctime, last_row_offset, last_row_digest, count, digest FROM source'
        ).fetchone())
        if row is None:
            return None
        device, inode, size, mtime, ctime, offset, row_digest, count, digest = row
        mark = _GateJournalMark(_SpendingFileVersion(device, inode, size, mtime, ctime), offset, row_digest)
        if mark.digest(count) != digest:
            raise ValueError('Invalid launch index source mark')
        return mark, count

    def mark(self) -> _GateJournalMark | None:
        source = self.source()
        return source[0] if source is not None else None

    def history(self, mark: _GateJournalMark, count: int, path: Path, database: Path, *, immutable: bool
                ) -> GateLaunchHistory:
        """Check each index row once and return a history that reads its rows from the index."""
        position, stop = 0, 0
        for row in cast(Iterable[tuple[object, ...]], self.connection.execute(
                f'SELECT {_LAUNCH_SELECT}, seal FROM rows WHERE position < ? ORDER BY position', (count,))):
            entry, seal = row[:-1], row[-1]
            start, end = cast(int, entry[1]), cast(int, entry[2])
            if entry[0] != position or start != stop or end <= start or _entry_seal(entry) != seal:
                raise ValueError('Invalid launch index row')
            position, stop = position + 1, end
        if position != count or stop != mark.version.size:
            raise ValueError('Incomplete launch index')
        return self._read_history(mark, count, path, database, immutable=immutable)

    def recent_history(self, mark: _GateJournalMark, count: int, path: Path, database: Path) -> GateLaunchHistory:
        """Check only the index rows from the newest launch on, and the last row against the journal size.

        Each launch evidence pass needs only these rows. A check of every row read 11 MB each minute (List 2734)."""
        newest = cast(tuple[float, int] | None, self.connection.execute(
            "SELECT at, position FROM rows WHERE position < ? AND at IS NOT NULL AND result = 'launched' "
            + 'ORDER BY at DESC LIMIT 1', (count,)).fetchone())
        first = count - 1 if newest is None else newest[1]
        since = inf if newest is None else newest[0]
        position, stop = first, None
        # Two parts, so each uses its own index: the newest positions, and the rows timed from the newest launch.
        for row in cast(Iterable[tuple[object, ...]], self.connection.execute(
                f'SELECT {_LAUNCH_SELECT}, seal FROM rows WHERE position >= :first AND position < :count UNION '
                + f'SELECT {_LAUNCH_SELECT}, seal FROM rows INDEXED BY rows_at WHERE at >= :since ORDER BY position',
                {'first': first, 'count': count, 'since': since})):
            entry, seal = row[:-1], row[-1]
            if cast(int, entry[0]) >= count:
                break
            row_position, start, end = cast(int, entry[0]), cast(int, entry[1]), cast(int, entry[2])
            if end <= start or _entry_seal(entry) != seal:
                raise ValueError('Invalid launch index row')
            if row_position >= first:
                if row_position != position or (stop is not None and start != stop):
                    raise ValueError('Invalid launch index row')
                position, stop = position + 1, end
        if count and (position != count or stop != mark.version.size):
            raise ValueError('Incomplete launch index')
        return self._read_history(mark, count, path, database, immutable=True)

    def report_history(self, mark: _GateJournalMark, count: int, path: Path, database: Path, *, immutable: bool
                       ) -> GateLaunchHistory:
        """Check the end of the index and leave row selection to the report queries."""
        last = cast(tuple[object, ...] | None, self.connection.execute(
            f'SELECT {_LAUNCH_SELECT}, seal FROM rows WHERE position = ?', (count - 1,)).fetchone())
        if count and (last is None or last[2] != mark.version.size or _entry_seal(last[:-1]) != last[-1]):
            raise ValueError('Invalid launch index end')
        # A publisher must know if the outcome table is current, so that its update keeps the table current.
        return self._read_history(mark, count, path, database, immutable=immutable,
                                  outcomes=False if immutable else None)

    def _read_history(self, mark: _GateJournalMark, count: int, path: Path, database: Path, *, immutable: bool,
                      outcomes: bool | None = None
                      ) -> GateLaunchHistory:
        status = database.stat()
        version = mark.version
        base = _LaunchBase(database, (status.st_dev, status.st_ino), count, immutable,
                           self.outcomes_current(mark, count) if outcomes is None else outcomes)
        return GateLaunchHistory(_JournalRows(path, (version.device, version.inode), version.size,
                                              _LaunchStore(base, None, count)))

    def outcomes_current(self, mark: _GateJournalMark, count: int) -> bool:
        """Check that the outcome table belongs to the committed journal mark."""
        try:
            row = cast(tuple[int, str, int] | None, self.connection.execute(
                'SELECT stop, body, seal FROM report_outcomes WHERE position = -1').fetchone())
        except sqlite3.OperationalError:
            return False
        stop, body = mark.version.size, f'{_OUTCOME_FORMAT}:{mark.digest(count).hex()}'
        return row == (stop, body, _outcome_seal(-1, stop, body))

    def save(self, mark: _GateJournalMark, history: GateLaunchHistory, first: int) -> None:
        """Save the history rows from first and the mark."""
        version = mark.version
        store = history.records.store
        with self.connection:
            for entry, seal in store.entries(first):
                if seal != _entry_seal(entry):
                    raise ValueError('Invalid launch index row')
                _ = self.connection.execute(_LAUNCH_INSERT, (*entry, _entry_seal(entry)))
            count = store.count
            _ = self.connection.execute('INSERT OR REPLACE INTO source VALUES (1, ?, ?, ?, ?, ?, ?, ?, ?, ?)',
                (version.device, version.inode, version.size, version.modified_ns, version.changed_ns,
                 mark.last_row_offset, mark.last_row_digest, count, mark.digest(count)))
            if store.has_outcomes():
                projections = store.outcomes('position >= :first', {'first': first})
                body = f'{_OUTCOME_FORMAT}:{mark.digest(count).hex()}'
                _ = self.connection.executemany('INSERT OR REPLACE INTO report_outcomes VALUES (?, ?, ?, ?)',
                    (*projections, (-1, version.size, body, _outcome_seal(-1, version.size, body))))

    def save_report_rows(self, rows: Iterable[tuple[int, int, str]]) -> None:
        """Save the positions, line ends and bodies of report rows. Older programs do not create or fill this table."""
        with self.connection:
            _ = self.connection.execute('CREATE TABLE IF NOT EXISTS report_rows (position INTEGER PRIMARY KEY, '
                                        + 'stop INTEGER NOT NULL, body TEXT NOT NULL, seal INTEGER NOT NULL) STRICT')
            _ = self.connection.executemany(
                'INSERT OR REPLACE INTO report_rows (position, stop, body, seal) VALUES (?, ?, ?, ?)', (
                (position, stop, body, _report_row_seal(position, stop, body)) for position, stop, body in rows))


def _gate_index_needs_rebuild(error: sqlite3.DatabaseError) -> bool:
    return (error.sqlite_errorcode & 0xff) in (sqlite3.SQLITE_CORRUPT, sqlite3.SQLITE_NOTADB, sqlite3.SQLITE_ERROR)


_GATE_INDEX_GENERATION_PREFIX = '.launch-index-'


def _rebuild_gate_journal(index_path: Path, current: _CachedGateJournal) -> None:
    parent = index_path.parent.resolve()
    previous = index_path.resolve()
    generation = Path(mkdtemp(prefix=_GATE_INDEX_GENERATION_PREFIX, dir=parent))
    try:
        database = generation / index_path.name
        with closing(sqlite3.connect(database, timeout=0)) as connection:
            mode = cast(tuple[str], connection.execute('PRAGMA journal_mode = WAL').fetchone())[0]
            if mode != 'wal':
                raise OSError('Cannot enable WAL for the launch index')
            index = _GateJournalIndex(connection)
            index.create()
            index.save(current.mark, current.history.value, 0)
        # Each database has its own WAL files. Switch the link only after the rebuild commits.
        link = generation / 'next'
        link.symlink_to(database.relative_to(parent))
        _ = link.replace(index_path)
    except BaseException:
        rmtree(generation, ignore_errors=True)
        raise
    if (previous.name == index_path.name and previous.parent.parent == parent
            and previous.parent.name.startswith(_GATE_INDEX_GENERATION_PREFIX)):
        rmtree(previous.parent, ignore_errors=True)


def _publish_gate_journal(path: Path, index_path: Path, current: _CachedGateJournal,
                          base: _GateJournalMark | None, first: int) -> bool:
    """Publish the read result if the index and journal still permit the update. Rows from first are new."""
    updates = _locked_gate_index_updates.get()
    if updates is not None:
        updates[path] = partial(_publish_gate_journal, path, index_path, current, base, first)
        return False
    try:
        with exclusive(path.with_suffix('.index.lock'), wait=False) as lock:
            if lock is LockResult.BUSY or _spending_file_version(path) != current.mark.version:
                return False
            if base is not None:
                try:
                    with closing(sqlite3.connect(index_path.resolve(), timeout=0)) as connection:
                        index = _GateJournalIndex(connection)
                        source = index.source()
                        if source is not None and source == (base, first):
                            index.save(current.mark, current.history.value, first)
                            return True
                    return False
                except sqlite3.DatabaseError as error:
                    if not _gate_index_needs_rebuild(error):
                        return False
            _rebuild_gate_journal(index_path, current)
            return True
    except (OSError, sqlite3.DatabaseError, ValueError, TypeError, SpendingInputsChanged):
        # Keep the journal result if publication fails.
        return False


def _save_report_rows(path: Path, current: _CachedGateJournal, rows: Sequence[tuple[int, int, str]]) -> None:
    """Save new report rows if the index and the journal still match the read. A later call can save them too.

    If damage to the table prevents the save, rebuild the index without the table. The next call fills it."""
    if _locked_gate_index_updates.get() is not None:
        return
    index_path = path.with_suffix('.index.sqlite')
    with (suppress(OSError, sqlite3.DatabaseError, ValueError, TypeError),
          exclusive(path.with_suffix('.index.lock'), wait=False) as lock):
        if lock is LockResult.BUSY or _spending_file_version(path) != current.mark.version:
            return
        with closing(sqlite3.connect(index_path.resolve().as_uri() + '?mode=rw', uri=True, timeout=0)) as connection:
            index = _GateJournalIndex(connection)
            if index.source() != (current.mark, len(current.history.value.records)):
                return
            try:
                index.save_report_rows(rows)
            except sqlite3.DatabaseError as error:
                if _gate_index_needs_rebuild(error):
                    _rebuild_gate_journal(index_path, current)


class _GateSpendingCache(local):
    """Share ledger and journal reads among queue passes on the same thread."""

    def __init__(self) -> None:
        self.snapshot: _SpendingFileRead[LedgerEvidence] | None = None
        self.shared: _SpendingFileRead[LedgerEvidence] | None = None
        self.history: _SpendingHistory | None = None
        self.versions: dict[Path, _CachedGateJournal] = {}
        self.report_versions: dict[Path, _CachedGateJournal] = {}
        self.checked_build_indexes: dict[_GateHistoryVersion, _CachedGateJournal] = {}

        self._booking_readers: dict[Path, GateSpendingReader] = {}

    def booking_reader(self, directory: Path) -> GateSpendingReader:
        """Reuse validated closed prices between reservation and launch on this thread."""
        path = directory.absolute()
        if path not in self._booking_readers:
            self._booking_readers.clear()
            self._booking_readers[path] = GateSpendingReader(path)
        return self._booking_readers[path]

    def spending_rows(self, history: _GateBookingHistory, record: _GateStartRecord, ledger_version: _SpendingFileVersion,
                      shared: dict[str, object] | None, settings: SpendingSettings, now: int,
                      readings: Sequence[ChargeRead], active: set[str]) -> tuple[LedgerEvidence, tuple[_GateStartBooking, ...]]:
        version = _GateHistoryVersion.read(history.path)
        saved = self.history
        if version is None:
            self.history = None
            raise SpendingInputsChanged('Cost files changed during the spending check')
        if (saved is None or saved.version != version or saved.epoch != record.epoch
                or saved.account_revision != record.account_revision):
            saved = _SpendingHistory(version, record.epoch, record.account_revision)
        if shared is not None:
            account = self.shared
            if account is None or account.version != ledger_version:
                account = self.shared = _SpendingFileRead(ledger_version, _decode(shared))
            state = _spending_copy(account.value)
        else:
            if saved.account is None:
                saved.account = history.account(record)
            state = _spending_copy(saved.account)
        ended = history.for_spending(record, settings, now, readings, active, state.reconciliations, saved=saved)
        if version != _GateHistoryVersion.read(history.path):
            self.history = None
            raise SpendingInputsChanged('Cost files changed during the spending check')
        # A writer can commit frames already present in a nonempty WAL.
        self.history = saved if isinstance(version.wal, _SpendingFileMissing) else None
        return state, ended


_gate_spending_cache = _GateSpendingCache()


def forget_spending_reads() -> None:
    """Drop the kept ledger and journal reads. The next spending check reads them again."""
    global _gate_spending_cache
    _gate_spending_cache = _GateSpendingCache()


@dataclass(frozen=True)
class GateSpendingSnapshot:
    """The ledger and launch history for one spending check."""
    evidence: LedgerEvidence
    version: _SpendingFileVersion
    launches: _SpendingFileRead[GateLaunchHistory] | _SpendingFileMissing
    start_record: _GateStartRecord | None = None

    @property
    def launch_history(self) -> GateLaunchHistory:
        return self.launches.value if isinstance(self.launches, _SpendingFileRead) else _EMPTY_GATE_HISTORY

    def recent_launches(self, since: float, through: float) -> Iterator[Mapping[str, object]]:
        return (row for _, row in reversed(self.launch_history.window(since, through)))


@dataclass(frozen=True)
class _AvailabilityKey:
    """The inputs of saved availability totals: the ledger content without heartbeats, the other files and the history."""

    ledger: str
    inputs: _GateStartInputs
    history: _GateHistoryVersion


@dataclass(frozen=True)
class _SpendingCheckKey:
    """The inputs of saved spending check totals: the availability inputs and the bookings that the check adds.

    The times of the added bookings are relative to the request, so they move with it.
    """

    inputs: _AvailabilityKey
    added: tuple[GateReservation, ...]

    @classmethod
    def at_request(cls, inputs: _AvailabilityKey, added: Iterable[GateReservation], request: GateReservation) -> _SpendingCheckKey:
        return cls(inputs, tuple(replace(row, at=row.at - request.at, expires=row.expires - request.at) for row in added))


def _heartbeat_free_digest(document: Mapping[str, object]) -> str:
    """Digest the ledger without the record revision and each gate's instance_last_seen_at (L2074).

    An open gate's heartbeat rewrites only these fields every few seconds, and no price or limit input reads them.
    """
    kept: dict[str, object] = {key: value for key, value in document.items() if key != 'revision'}
    rows = document.get('gate_reservations')
    if isinstance(rows, list):
        kept['gate_reservations'] = [
            {key: value for key, value in cast(Mapping[str, object], row).items() if key != 'instance_last_seen_at'}
            if isinstance(row, dict) else row for row in cast(list[object], rows)]
    return sha256(json.dumps(kept, sort_keys=True, separators=(',', ':')).encode()).hexdigest()


@dataclass(frozen=True)
class _AvailabilityTotals:
    request: GateReservation
    until: int
    periods: tuple[_ReservationPeriod, ...]
    settings: SpendingSettings
    price_settings: _GatePriceSettings

    def matches(self, request: GateReservation) -> bool:
        shift = request.at - self.request.at
        return (self.request.at <= request.at < self.until
                and self.request == replace(request, at=self.request.at, expires=request.expires - shift))

    def reason(self) -> str:
        return breach_reason(_reservation_limit_breach(self.periods, self.settings))


def _availability_totals_until(state: LedgerEvidence, settings: SpendingSettings, now: int, request: GateReservation,
                               added: Sequence[GateReservation], bills: Mapping[str, ChargeRead],
                               readings: Sequence[ChargeRead]) -> int:
    """Find the next time that can change the same preview's spending totals. The added bookings move with the request."""
    moving = (request, *added)
    duration = max(row.expires - row.at for row in moving)
    if not bills or any(row.at != now or row.expires <= now or not isinstance(row.state, GateLaunchPending) for row in moving):
        return request.at + 1

    # A retired builder and closed exposures have no costs that grow as the clock advances.
    observations = state.builder_observations()
    if (not observations or observations[-1].state != 'terminated'
            or any(not isinstance(end := row.run_exposure().end, RunEndConfirmed) or end.at > now
                   for row in state.compute_requests)
            or any(not isinstance(row.state, HanaExposureClosed) or row.state.at > now
                   for row in (*state.hana_compute, *state.hana_storage))):
        return now + 1

    # The moving preview must keep all of its charges in the same UTC and accounting days.
    zone = settings.accounting_zone
    _, local_end = period_bounds(datetime.fromtimestamp(now, zone).date(), zone)
    utc_end = (now // 86400 + 1) * 86400
    until = min(utc_end, local_end) - duration
    gates = [row for row in state.gate_reservations[:-1] if gate_is_open(row)]
    until = min(until, min((row.expires + 1 for row in gates), default=until))

    # Before the minimum time passes, an open box can change the billed outside share.
    if any(isinstance(row.state, GateTerminated) and isinstance(row.daily_limit, OutsideDailyLimit)
           for row in state.gate_reservations):
        billed_end = max(row.period_end for row in bills.values())
        if any(row.at < billed_end and row.at + settings.box_minimum_seconds > now for row in gates):
            return now + 1

    events = (
        *(at for row in readings for at in (row.at, row.period_end)),
        *(row.period_start + 1 for row in state.reconciliations),
        *(row.at for row in state.cost_explorer_request_fees),
        *(row.state.at for row in state.gpu_closure_copies if isinstance(row.state, GpuClosureCopyCompleted)),
        *(part.at for row in state.gpu_closure_copies for part in row.part_transfers),
    )
    return max(now + 1, min(until, min((at for at in events if at > now), default=until)))


def _spending_copy(source: LedgerEvidence) -> LedgerEvidence:
    """Give each check private lists for its proposals and pricing changes."""
    return replace(source, gate_start_record=None, observations=source.observations.copy(), prices=source.prices.copy(),
                   inventories=source.inventories.copy(), reconciliations=source.reconciliations.copy(),
                   events=source.events.copy(), decision=deepcopy(source.decision),
                   compute_requests=source.compute_requests.copy(), gate_reservations=source.gate_reservations.copy(),
                   hana_compute=source.hana_compute.copy(), hana_storage=source.hana_storage.copy(),
                   hana_attempts=source.hana_attempts.copy(), gate_quota_refusals=source.gate_quota_refusals.copy(),
                   charge_read_failures=source.charge_read_failures.copy(), cost_explorer_reads=source.cost_explorer_reads.copy(),
                   cost_explorer_probe_fees=source.cost_explorer_probe_fees.copy(),
                   cost_explorer_request_fees=source.cost_explorer_request_fees.copy(),
                   charge_read_limit_notices=source.charge_read_limit_notices.copy(),
                   gate_archive_allowances=source.gate_archive_allowances.copy(),
                   gpu_closure_copies=source.gpu_closure_copies.copy())


class GateSpendingReader:
    """Read spending evidence without publishing changes to the ledger."""

    def __init__(self, directory: Path) -> None:
        self._book: CostLedger = CostLedger(directory)
        self._snapshot: _SpendingFileRead[LedgerEvidence] | None = None
        self._ledger_rows: _LedgerRows = _LedgerRows()
        self._charge_files: dict[Path, _SpendingFileRead[_ChargeFileRead]] = {}
        self._pricing: _GatePricing = _GatePricing()
        self._availability_totals: tuple[_AvailabilityKey, _AvailabilityTotals] | None = None
        # The queue checks both daily limit scopes in turn, so each scope keeps its own totals.
        self._spending_totals: dict[type[DailyLimitScope], tuple[_SpendingCheckKey, _AvailabilityTotals]] = {}
        self._ledger_content: tuple[_SpendingFileVersion, str] | None = None

    @contextmanager
    def locked_snapshot(self) -> Generator[GateSpendingSnapshot]:
        """Keep the spending inputs stable while the caller checks the snapshot."""
        with self._spending_locks():
            yield self.read_snapshot()

    @contextmanager
    def _spending_locks(self) -> Generator[None]:
        with (ledger_writer(self._book.directory),
              self._book._gate_start_publication_locks('until available')):  # pyright: ignore[reportPrivateUsage]
            yield

    def read_snapshot(self) -> GateSpendingSnapshot:
        try:
            path = self._book.path
            version = _SpendingFileVersion.from_stat(path.stat())
            saved = self._snapshot
            if saved is None or saved.version != version:
                previous = saved.value.gate_start_record if saved is not None else None
                saved = _gate_spending_cache.snapshot
                if saved is None or saved.version != version:
                    document = mapping(cast(object, json.loads(_read_spending_bytes(path, version))))
                    if document.get('version') == _GATE_START_VERSION:
                        state = _GateStartRecord.decode(document).open_evidence()
                    else:
                        state = _decode(document, reuse=self._ledger_rows)
                    saved = _gate_spending_cache.snapshot = _SpendingFileRead(version, state)
                record = saved.value.gate_start_record
                if record is not None:
                    if previous is None:
                        self._ledger_rows = _LedgerRows()
                    if previous is None or previous.epoch != record.epoch:
                        self._pricing.closed.clear()
                else:
                    if previous is not None:
                        self._pricing.closed.clear()
                    attempts = {row.attempt for row in saved.value.gate_reservations}
                    for attempt in self._pricing.closed.keys() - attempts:
                        del self._pricing.closed[attempt]
                self._snapshot = saved
            state = _spending_copy(saved.value)
            _read_hana_exclusions(state, self._book.directory)
            return GateSpendingSnapshot(state, saved.version, self._read_launch_history(), saved.value.gate_start_record)
        except SpendingInputsChanged:
            raise
        except (OSError, ValueError, KeyError, TypeError, ArithmeticError) as error:
            raise LedgerUnavailable(f"ledger evidence is unavailable: {error}") from error

    def read_launch_history(self) -> GateLaunchHistory:
        """Read the journal without publishing its index."""
        saved = self._read_launch_history()
        return saved.value if isinstance(saved, _SpendingFileRead) else _EMPTY_GATE_HISTORY

    def read_recent_launch_history(self) -> GateLaunchHistory:
        """Read the journal when only the rows from the newest launch on decide the result.

        The index check skips older rows. The read keeps no copy for other readers, which check every row."""
        path = self._book.launch_history_path.absolute()
        version = _spending_file_version(path)
        if isinstance(version, _SpendingFileMissing):
            return _EMPTY_GATE_HISTORY
        saved = self._refresh_launch_history(path, version, None, keep_snapshot_on_append=False, for_ranking=False,
                                             publish_index=False, index_check='recent')
        return saved.history.value

    def read_report_launch_history(self) -> GateLaunchHistory:
        """Read indexed report windows without checking unrelated launch rows."""
        saved = self._read_launch_history(for_report=True)
        return saved.value if isinstance(saved, _SpendingFileRead) else _EMPTY_GATE_HISTORY

    def read_page_launch_history(self) -> GateLaunchHistory:
        """Read the page snapshot and update its outcome table from the journal tail."""
        saved = self._read_launch_history(for_report=True, publish_index=True, page=True)
        return saved.value if isinstance(saved, _SpendingFileRead) else _EMPTY_GATE_HISTORY

    def read_pricing_launch_history(self) -> GateLaunchHistory:
        """Read the journal and prepare an index update for launch pricing."""
        saved = self._read_launch_history(publish_index=True)
        return saved.value if isinstance(saved, _SpendingFileRead) else _EMPTY_GATE_HISTORY

    def read_ranking_launch_history(self, expires: int, clock: Callable[[], float]) -> GateLaunchHistory:
        """Read the journal again after growth until the gate request expires."""
        while True:
            try:
                saved = self._read_launch_history(for_ranking=True, publish_index=True)
            except _GateLaunchJournalGrew:
                if clock() >= expires:
                    raise
            else:
                return saved.value if isinstance(saved, _SpendingFileRead) else _EMPTY_GATE_HISTORY

    def _read_report_bodies(self, for_pricing: bool) -> tuple[list[str], GateLaunchHistory]:
        """Read the report projection of each journal row, in journal order.

        Read from the journal only the rows that the index does not supply, and save them in the index."""
        path = self._book.launch_history_path.absolute()
        version = _spending_file_version(path)
        if isinstance(version, _SpendingFileMissing):
            return [], _EMPTY_GATE_HISTORY
        checked = _gate_spending_cache.checked_build_indexes
        index_path = path.with_suffix('.index.sqlite')
        stamp = _GateHistoryVersion.read(index_path) if for_pricing else None
        saved = checked.get(stamp) if stamp is not None else None
        current = self._refresh_launch_history(path, version, saved, keep_snapshot_on_append=False, for_ranking=False,
                                               publish_index=True, index_check='builds' if for_pricing else 'end')
        records = current.history.value.records
        # Reuse checked disk rows. A new memory tail still needs its report rows from the published index.
        base = records.store.base
        if (stamp is not None and not current.needs_publication and base is not None and base.count == len(records)
                and stamp == _GateHistoryVersion.read(index_path)):
            if len(checked) == 4 and stamp not in checked:
                del checked[next(iter(checked))]
            checked[stamp] = current
        bodies = records.store.report_rows()
        added: list[tuple[int, int, str]] = []
        missing = [position for position in range(len(records)) if position not in bodies]
        for positions in batched(missing, _SPAN_ROWS_PER_QUERY):
            for position, (_, stop, row) in zip(positions, records.spans_at(positions), strict=True):
                bodies[position] = _report_projection(row)
                added.append((position, stop, bodies[position]))
        if added:
            _save_report_rows(path, current, added)
        return [bodies[position] for position in range(len(records))], current.history.value

    def startup_launches(self, since: float, through: float) -> Iterator[tuple[float, str]]:
        """Read launch times and attempts in reverse journal order."""
        try:
            saved = self._read_launch_history(keep_snapshot_on_append=True)
        except (ValueError, KeyError, TypeError, ArithmeticError):
            for at, row in gate_launches_newest_first(self._book.directory):
                if at < since:
                    break
                attempt = row.get('attempt')
                if at <= through and row.get('result') == 'launched' and isinstance(attempt, str) and attempt:
                    yield at, attempt
            return
        if isinstance(saved, _SpendingFileRead):
            for at, attempt in saved.value.records.store.rows(
                    "SELECT at, attempt FROM {rows} WHERE at >= :since AND at <= :through AND result = 'launched' "
                    + "AND attempt != '' AND json_type(slim, '$.attempt') = 'text' ORDER BY position DESC",
                    {'since': since, 'through': through}):
                yield cast(float, at), cast(str, attempt)

    def _read_launch_history(
        self, *, keep_snapshot_on_append: bool = False, for_ranking: bool = False, publish_index: bool = False,
        for_report: bool = False, page: bool = False,
    ) -> _SpendingFileRead[GateLaunchHistory] | _SpendingFileMissing:
        path = self._book.launch_history_path.absolute()
        versions = _gate_spending_cache.report_versions if for_report else _gate_spending_cache.versions
        version = _spending_file_version(path)
        if isinstance(version, _SpendingFileMissing):
            _ = versions.pop(path, None)
            return version
        saved = versions.get(path)
        updates = _locked_gate_index_updates.get()
        if (not page and saved is not None and saved.history.version == version and saved.history.value.readable()
                and (not publish_index or not saved.needs_publication or (updates is not None and path in updates))):
            return saved.history
        current = self._refresh_launch_history(path, version, saved,
            keep_snapshot_on_append=keep_snapshot_on_append, for_ranking=for_ranking, publish_index=publish_index,
            index_check='end' if for_report else 'all', page=page)
        if saved is None and len(versions) == 4:
            del versions[next(iter(versions))]
        versions[path] = current
        return current.history

    @staticmethod
    def _refresh_launch_history(path: Path, version: _SpendingFileVersion, saved: _CachedGateJournal | None, *,
                                keep_snapshot_on_append: bool, for_ranking: bool, publish_index: bool,
                                index_check: Literal['all', 'recent', 'end', 'builds'] = 'all', page: bool = False
                                ) -> _CachedGateJournal:
        index_path = path.with_suffix('.index.sqlite')
        base = None
        publish = publish_index
        prior, start = _EMPTY_GATE_HISTORY, 0
        changed = f'{path.name} changed during the spending check'
        if saved is not None and not saved.history.value.readable():
            # A rebuild removed the index generation of the saved history.
            saved = None
        with path.open('rb') as stream:
            try:
                database = index_path.resolve()
                options = '?mode=ro' if publish_index else '?mode=ro&immutable=1'
                index_version = None if publish_index else _spending_file_version(database)
                with closing(sqlite3.connect(database.as_uri() + options, uri=True, timeout=0)) as connection:
                    # Read the mark and the rows from the same committed version.
                    _ = connection.execute('BEGIN')
                    index = _GateJournalIndex(connection)
                    source = index.source()
                    mark, count = source if source is not None else (None, 0)
                    if (mark is not None and (mark.version == version or mark.append_matches(stream, version))
                            and (not page or index.outcomes_current(mark, count))):
                        if (saved is not None and saved.mark == mark and saved.history.value.reads_index(database)
                                and saved.history.value.use_saved_outcomes == page):
                            history = saved.history.value
                        elif index_check == 'recent':
                            history = index.recent_history(mark, count, path, database)
                        elif index_check == 'end':
                            history = index.report_history(mark, count, path, database, immutable=not publish_index)
                        else:
                            history = index.history(mark, count, path, database, immutable=not publish_index)
                        # Immutable reads use the checkpoint without creating WAL files. Discard a concurrent checkpoint.
                        if index_version is None or index_version == _spending_file_version(database):
                            if page and not history.use_saved_outcomes:
                                history = replace(history, use_saved_outcomes=True)
                            saved = _CachedGateJournal(_SpendingFileRead(mark.version, history), mark)
                            base = mark
            except OSError:
                pass
            except sqlite3.DatabaseError as error:
                publish = publish and (_gate_index_needs_rebuild(error) or error.sqlite_errorcode
                                       in (sqlite3.SQLITE_CANTOPEN, sqlite3.SQLITE_READONLY_ROLLBACK))
            except (ValueError, TypeError, KeyError, ArithmeticError):
                # Rebuild a damaged index from the journal.
                pass
            if page and base is None:
                saved = None
            if saved is not None:
                if saved.mark.version == version:
                    current_path = _spending_file_version(path)
                    if current_path == version:
                        if publish and base is None:
                            written = _publish_gate_journal(path, index_path, saved, None, 0)
                            return replace(saved, needs_publication=not written)
                        return saved
                    if isinstance(current_path, _SpendingFileVersion) and current_path.grew_from(version):
                        if for_ranking:
                            raise _GateLaunchJournalGrew(changed)
                        return saved
                    raise SpendingInputsChanged(changed)
                if base is not None or saved.mark.append_matches(stream, version):
                    prior, start = saved.history.value, saved.mark.version.size
            journal_file = version.device, version.inode
            read = _JournalAppend(stream, start, version.size)
            history = prior.with_appended_rows(path, journal_file, version.size, read.rows())
            after = _SpendingFileVersion.from_stat(os.fstat(stream.fileno()))
            current_path = _spending_file_version(path)
            if current_path != after:
                if isinstance(current_path, _SpendingFileMissing) or not current_path.grew_from(after):
                    raise SpendingInputsChanged(changed)
                after = current_path
            if after != version:
                if after.grew_from(version):
                    if keep_snapshot_on_append and saved is not None and start > 0:
                        return saved
                    if for_ranking:
                        raise _GateLaunchJournalGrew(changed)
                    if index_check not in ('end', 'builds') and not read.ends_line:
                        raise SpendingInputsChanged(changed)
                else:
                    raise SpendingInputsChanged(changed)
            if read.length != version.size - start:
                raise SpendingInputsChanged(changed)
        if read.tail is not None:
            tail_offset, tail = read.tail
            try:
                row = _journal_row(tail)
            except (json.JSONDecodeError, UnicodeDecodeError):
                if index_check not in ('end', 'builds'):
                    raise
                # The writer can finish the row after the last file check.
                publish = False
            else:
                history = history.with_appended_rows(path, journal_file, version.size,
                    ((tail_offset, tail_offset + len(tail), _line_digest(tail), row),), tail=True)
        if page:
            history = replace(history, use_saved_outcomes=True)
        current = _CachedGateJournal(_SpendingFileRead(version, history),
                                    _GateJournalMark.from_last_line(version, *read.last), needs_publication=True)
        if publish and _publish_gate_journal(path, index_path, current, base, len(prior.records)):
            return replace(current, needs_publication=False)
        return current

    def _read_bills(self) -> tuple[tuple[ChargeRead, ...], tuple[tuple[str, _ChargeReadHistory], ...]]:
        files: dict[Path, _SpendingFileRead[_ChargeFileRead]] = {}
        for path in self._book.bill_paths():
            version = _SpendingFileVersion.from_stat(path.stat())
            saved = self._charge_files.get(path)
            if saved is None or saved.version != version:
                document = _read_spending_bytes(path, version).decode()
                bill = _decode_charge(cast(object, json.loads(document)))
                try:
                    record = _strict_charge_record(document)
                    history = ((path.name, _decode_charge_history(record, _decode_charge(record))),)
                except (ValueError, ArithmeticError):
                    history = ()
                saved = _SpendingFileRead(version, _ChargeFileRead(bill, history))
            files[path] = saved
        self._charge_files = files
        return (tuple(saved.value.bill for saved in files.values()),
                tuple(row for saved in files.values() for row in saved.value.history))

    def gate_booking_refusal(self, snapshot: GateSpendingSnapshot, settings_path: Path, request: GateReservation, *,
                             now: int | None = None, ledger_locked: bool = False,
                             added: tuple[GateReservation, ...] | None = None) -> str:
        """Price the request; a locked check that names the bookings it added keeps its totals over a heartbeat (L2074)."""
        if added is not None and now is None and ledger_locked and snapshot.start_record is not None:
            return self._kept_spending_refusal(snapshot, settings_path, request, added)
        return self._project_booking(snapshot, settings_path, request, save=False, checked_at=now,
                                     ledger_locked=ledger_locked).reason

    def _kept_spending_refusal(self, snapshot: GateSpendingSnapshot, settings_path: Path, request: GateReservation,
                               added: tuple[GateReservation, ...]) -> str:
        inputs = self._book.gate_start_inputs(settings_path)
        history_version = _GateHistoryVersion.read(self._book.directory / GATE_BOOKING_HISTORY_NAME)
        if history_version is None or inputs.ledger != snapshot.version:
            self._spending_totals.clear()
            return self._project_booking(snapshot, settings_path, request, save=False, ledger_locked=True).reason
        key = _SpendingCheckKey.at_request(
            _AvailabilityKey(self._ledger_content_digest(inputs.ledger), inputs.without_ledger(), history_version), added, request)
        scope = type(request.daily_limit)
        saved = self._spending_totals.pop(scope, None)
        if (saved is not None and saved[0] == key and saved[1].matches(request)
                and saved[1].price_settings == saved[1].price_settings.current()):
            self._spending_totals[scope] = saved
            return saved[1].reason()
        projection = self._project_booking(snapshot, settings_path, request, save=False, availability_inputs=inputs, added=added)
        # The preview path skips the input checks of a full check, so a writer without the locks gives no answer.
        if inputs != self._book.gate_start_inputs(settings_path) or history_version != _GateHistoryVersion.read(
                self._book.directory / GATE_BOOKING_HISTORY_NAME):
            raise SpendingInputsChanged('Cost files changed during the spending check')
        totals = projection.availability_totals
        if (totals is not None and totals.price_settings == totals.price_settings.current()
                and isinstance(history_version.wal, _SpendingFileMissing)):
            self._spending_totals[scope] = key, totals
        return projection.reason

    def availability_booking_refusal(self, settings_path: Path, request: GateReservation) -> str:
        """Price the preview before taking the spending locks to validate it."""
        inputs = self._book.gate_start_inputs(settings_path)
        history = self._book.directory / GATE_BOOKING_HISTORY_NAME
        history_version = _GateHistoryVersion.read(history)
        if history_version is None:
            self._availability_totals = None
            history_version = _GateHistoryVersion.read(history)
            if history_version is None:
                raise SpendingInputsChanged('Cost files changed during the spending check')
        key = _AvailabilityKey(self._ledger_content_digest(inputs.ledger), inputs.without_ledger(), history_version)
        saved = self._availability_totals
        snapshot = None
        if (saved is not None and saved[0] == key and saved[1].matches(request)
                and saved[1].price_settings == saved[1].price_settings.current()):
            projection = _GateBookingProjection(saved[1].reason(), availability_totals=saved[1])
        else:
            self._availability_totals = None
            snapshot = self.read_snapshot()
            projection = self._project_booking(snapshot, settings_path, request, save=False, availability_inputs=inputs)
        notice_settings = read_settings(settings_path) if projection.breach is not None else None
        with self._spending_locks():
            if (inputs != self._book.gate_start_inputs(settings_path)
                    or history_version != _GateHistoryVersion.read(history)):
                self._availability_totals = None
                raise SpendingInputsChanged('Cost files changed during the spending check')
            if projection.breach is not None and notice_settings is not None and snapshot is not None:
                _ = self._book.save_limit_breach(snapshot.evidence, notice_settings, request.at, projection.breach,
                                                 ledger_locked=True)
        totals = projection.availability_totals
        if totals is not None:
            # Git can supply the pricing settings. Resolve them again outside the locks.
            if totals.price_settings != totals.price_settings.current():
                self._availability_totals = None
                raise SpendingInputsChanged('Cost files changed during the spending check')
            if isinstance(history_version.wal, _SpendingFileMissing):
                self._availability_totals = key, totals
        return projection.reason

    def _ledger_content_digest(self, version: _SpendingFileVersion | _SpendingFileMissing) -> str:
        """Digest the ledger of this version without its heartbeat fields; read the file only when the version changes."""
        if isinstance(version, _SpendingFileMissing):
            return 'missing'
        saved = self._ledger_content
        if saved is not None and saved[0] == version:
            return saved[1]
        with self._book.path.open('rb') as stream:
            if _SpendingFileVersion.from_stat(os.fstat(stream.fileno())) != version:
                raise SpendingInputsChanged('Cost files changed during the spending check')
            digest = _heartbeat_free_digest(mapping(cast(object, json.loads(stream.read()))))
        self._ledger_content = version, digest
        return digest

    def recheck_start_record(self, snapshot: GateSpendingSnapshot, settings_path: Path,
                             booking: GateReservation, now: int) -> _GateBookingProjection:
        """Price the current booking with the supplied snapshot."""
        return self._project_booking(snapshot, settings_path, booking, save=False, checked_at=now)

    def project_start_reservation(self, snapshot: GateSpendingSnapshot, settings_path: Path, request: GateReservation
                                  ) -> _GateBookingProjection:
        """Price a proposed booking and prepare its spending totals."""
        return self._project_booking(snapshot, settings_path, request, save=True)

    def _project_booking(self, snapshot: GateSpendingSnapshot, settings_path: Path, request: GateReservation, *,
                         save: bool, checked_at: int | None = None, ledger_locked: bool = False,
                         availability_inputs: _GateStartInputs | None = None, added: tuple[GateReservation, ...] = (),
                         ) -> _GateBookingProjection:
        state = snapshot.evidence
        now = request.at if checked_at is None else checked_at
        record = snapshot.start_record
        if record is not None:
            now = max(now, record.as_of)
        inputs = (availability_inputs or self._book.gate_start_inputs(settings_path)) if record is not None else None
        settings = read_settings(settings_path)
        readings, histories = self._read_bills()
        compact_preview = record is not None and availability_inputs is not None
        if record is not None and inputs is not None:
            pending = state.gate_reservations
            history = _GateBookingHistory(self._book.directory)
            shared = record.shared if record.totals_current(inputs.spending_revision, now, settings.accounting_zone) else None
            numbers = {row.reservation.attempt: row.number for row in record.bookings}
            active = set(_gate_trials(pending))
            if isinstance(request.trial, GateTrialBudget):
                active.add(request.trial.trial_id)
            state, ended = _gate_spending_cache.spending_rows(history, record, snapshot.version, shared, settings,
                                                               now, readings, active)
            if self._pricing.closed:
                ended_attempts = {row.reservation.attempt for row in ended}
                for attempt in self._pricing.closed.keys() - ended_attempts:
                    del self._pricing.closed[attempt]
            numbers.update((row.reservation.attempt, row.number) for row in ended)
            state.gate_reservations = sorted((*pending, *(row.reservation for row in ended)),
                                             key=lambda row: numbers.get(row.attempt, record.last_booking_number + 1))
            del numbers, ended
            now = _gate_start_time(now, state.gate_reservations)
            state.gate_quota_refusals = list(record.quota_refusals)
            _read_hana_exclusions(state, self._book.directory)
        cache_totals = (compact_preview and not isinstance(request.trial, GateTrialBudget)
                        and not any(isinstance(row.state, GpuClosureCopyPending) for row in state.gpu_closure_copies))
        _ = self._book.reconcile_gpu_closure_copies(state, now)
        pricing = self._pricing
        if pricing.minimum_seconds != settings.box_minimum_seconds:
            pricing.closed.clear()
            pricing.minimum_seconds = settings.box_minimum_seconds
        index = snapshot.launch_history.index
        complete = _complete_day_amounts(histories, settings, now)
        if record is None and checked_at is None:
            breach = _book_gate(self._book, state, settings, request, readings=readings, complete_days=complete,
                                launch_index=index, memory=pricing)
            if availability_inputs is not None:
                return _GateBookingProjection(breach_reason(breach), breach=breach if isinstance(breach, LimitBreach) else None)
            self._require_current_inputs(snapshot)
            if isinstance(breach, LimitBreach):
                _ = self._book.save_limit_breach(state, settings, now, breach, ledger_locked=ledger_locked)
            return _GateBookingProjection(breach_reason(breach))
        if inputs is not None and availability_inputs is None:
            bookings = (*state.gate_reservations, request) if checked_at is None else state.gate_reservations
            inputs = inputs.with_launch_pricing(snapshot.launches, bookings, readings, now)
        if inputs is not None and checked_at is None and isinstance(request.trial, GateTrialBudget):
            trial = request.trial
            if request.mode != 'gpu-size-trial' or not trial.trial_id or trial.limit_usd <= 0:
                raise LedgerUnavailable('The GPU trial budget is invalid')
            # Version 2 prices prior trial bookings before it calculates the fixed reserve.
            self._book.price_gates(state, readings, now, launch_index=index, keep_closed_spot=True)
            limit, total = _gpu_trial_budget(state, trial, settings.box_minimum_seconds)
            if total + trial_gate_cost(request, settings.box_minimum_seconds) > limit:
                if availability_inputs is None:
                    self._require_current_inputs(snapshot)
                    inputs.require_same_pricing(self._book.gate_start_inputs(settings_path))
                return _GateBookingProjection('gpu_size_trial_limit_usd')
            request = replace(request, trial=GateTrialBudget(trial.trial_id, limit))

        prior = state if checked_at is None else replace(state, gate_reservations=[
            row for row in state.gate_reservations if row.attempt != request.attempt])
        bills = _shown_bills(readings, now)
        if bills:
            fixed = (Decimal(0), Decimal(0))
        else:
            costs = _charges(prior, settings, now, current_window=True, require_fresh=False)
            fixed = _reserved_fixed_costs(state, settings, costs)
        if checked_at is None:
            proposed_index = len(state.gate_reservations)
            state.gate_reservations.append(request)
        else:
            proposed_index = next(index for index, row in enumerate(state.gate_reservations) if row.attempt == request.attempt)

        launches = index.rows.select(row.attempt for row in state.gate_reservations) if cache_totals else None
        price_settings = _gate_price_settings(state.gate_reservations, readings) if cache_totals else None
        self._book.price_gates(state, readings, now, launch_index=index,
                               memory=pricing, cache_closed=record is None or cache_totals,
                               keep_closed_spot=record is not None, known_launches=launches, price_settings=price_settings)
        if price_settings is not None:
            until = (_availability_totals_until(state, settings, now, request, added, bills, readings)
                     if launches is not None and not any(row.attempt in launches for row in (request, *added))
                     else request.at + 1)
            periods: list[_ReservationPeriod] = []
            amounts = _reservation_period_totals(state, settings, now, fixed, readings, complete, pricing,
                                                  daily_limit=request.daily_limit)
            breach = _reservation_limit_breach(amounts, settings, examined=periods)
            return _GateBookingProjection(breach_reason(breach),
                                          availability_totals=_AvailabilityTotals(request, until, tuple(periods), settings,
                                                                                  price_settings))
        breach = self._book.priced_reservation_breach(state, settings, now, fixed, readings, complete,
            pricing if record is None else None, daily_limit=request.daily_limit)
        reason = breach_reason(breach)
        if availability_inputs is None:
            self._require_current_inputs(snapshot, checked_booking=request if checked_at is not None else None)
            if inputs is not None:
                inputs.require_same_pricing(self._book.gate_start_inputs(settings_path))
        if record is None and reason:
            _ = state.gate_reservations.pop(proposed_index)
            if isinstance(breach, LimitBreach):
                _ = self._book.save_limit_breach(state, settings, now, breach, ledger_locked=ledger_locked)
        if reason and (save or checked_at is not None) and record is not None and isinstance(breach, LimitBreach):
            return _GateBookingProjection(reason, inputs=inputs, breach=breach)
        if not save or record is None or inputs is None or reason:
            return _GateBookingProjection(reason)
        daily, monthly = _gate_start_totals(state, settings, now, fixed, readings, complete)
        trials = _active_gate_trials(state, settings.box_minimum_seconds)
        maximum = record.last_booking_number + 1
        proposed = state.gate_reservations[proposed_index]
        revision = _GateBookingHistory(self._book.directory).keep_reconciliations(record, state.reconciliations)
        updated = replace(record, revision=record.revision + 1, as_of=now, spending_inputs=inputs.spending_revision,
                          account_revision=revision, last_booking_number=maximum,
                          bookings=(*record.bookings, _GateStartBooking(maximum, proposed)),
                          daily=daily, monthly=monthly, trials=trials)
        return _GateBookingProjection('', updated.with_shared_evidence(state), inputs)

    def _require_current_inputs(self, snapshot: GateSpendingSnapshot, *, checked_booking: GateReservation | None = None
                                ) -> None:
        path = self._book.path
        if _spending_file_version(path) != snapshot.version:
            previous = snapshot.start_record
            if previous is None:
                raise SpendingInputsChanged('Cost files changed during the spending check')
            current = _GateStartRecord.decode(mapping(cast(object, json.loads(path.read_text()))))
            current.require_same_spending(previous)
            if checked_booking is not None and all(row.reservation != checked_booking for row in current.bookings):
                raise SpendingInputsChanged('Cost files changed during the spending check')
        if snapshot.start_record is None:
            launches = snapshot.launches
            if (_spending_file_version(self._book.launch_history_path) != (
                    launches.version if isinstance(launches, _SpendingFileRead) else launches)
                    or _spending_file_version(self._book.directory / 'spot-prices.json') != self._pricing.spot_version):
                raise SpendingInputsChanged('Cost files changed during the spending check')
        if (self._book.bill_paths() != tuple(self._charge_files)
                or any(_spending_file_version(path) != saved.version for path, saved in self._charge_files.items())):
            raise SpendingInputsChanged('Cost files changed during the spending check')


def _book_gate(book: CostLedger, state: LedgerEvidence, settings: SpendingSettings, request: GateReservation, *,
               publish_index: bool = False, readings: Sequence[ChargeRead] | None = None,
               complete_days: Sequence[CompleteDayAmount] | None = None,
               launch_index: _LaunchIndex | None = None, memory: _GatePricing | None = None,
               ) -> LimitBreach | WithinLimits:
    """Add a booking to the supplied evidence if it fits the limits."""
    now = request.at
    costs = _charges(state, settings, now, current_window=True, require_fresh=False) if memory is None else None
    readings = book.read_bills() if readings is None else readings
    fixed = _fixed_reserve(state, settings, readings, now, costs)
    state.gate_reservations.append(request)
    book.price_gates(state, readings, now, launch_index=launch_index, memory=memory, publish_index=publish_index)
    complete_days = book.read_complete_day_amounts(settings, now) if complete_days is None else complete_days
    breach = book.priced_reservation_breach(state, settings, now, fixed, readings, complete_days, memory,
                                           daily_limit=request.daily_limit)
    if isinstance(breach, LimitBreach):
        _ = state.gate_reservations.pop()
    return breach


def spending_guard(settings_path: Path, directory: Path, purpose: SpendingPurpose = "admission", *,
                   clock: Callable[[], float] = time.time,
                   notify: Callable[[LimitEvent], bool] = send_limit_event) -> SpendingDecision:
    return CostLedger(directory).guard(settings_path, purpose, clock(), notify, clock=clock, background=True)


@dataclass(frozen=True)
class PermissionAllowed:
    at: int
    evidence: dict[str, object]


@dataclass(frozen=True)
class PermissionRefused:
    at: int
    reason: str
    evidence: dict[str, object]


@dataclass(frozen=True)
class PermissionUnavailable:
    at: int
    reason: str
    evidence: dict[str, object] = field(default_factory=dict)


AdmissionPermission = PermissionAllowed | PermissionRefused | PermissionUnavailable


def permission_status(permission: AdmissionPermission) -> str:
    if isinstance(permission, PermissionAllowed):
        return 'allowed'
    if isinstance(permission, PermissionRefused):
        return 'refused'
    return 'unavailable'


def permission_record(permission: AdmissionPermission) -> dict[str, object]:
    """Encode a permission with the ledger's decision fields."""
    if permission.evidence:
        return permission.evidence
    if isinstance(permission, PermissionAllowed):
        return {}
    return {'at': permission.at, 'purpose': 'admission',
            'status': permission_status(permission),
            'reason': permission.reason}


def decode_permission(value: object) -> AdmissionPermission:
    """Decode the ledger decision without inferring permission from absent costs."""
    try:
        row = mapping(value)
        at = instant(row, 'at')
        if row.get('purpose') != 'admission':
            raise LedgerUnavailable('decision purpose is not admission')
        status = row.get('status')
        if status == 'unavailable':
            return PermissionUnavailable(at, text(row, 'reason'), row)
        if status == 'refused':
            return PermissionRefused(at, text(row, 'reason'), row)
        if status != 'allowed':
            raise LedgerUnavailable('unknown permission state')
        limits = rows(row, 'limits')
        if {r.get('key') for r in limits if r.get('origin') == 'live'} != {'daily_limit_usd', 'monthly_limit_usd'}:
            raise LedgerUnavailable('live spending limits are missing')
        _ = instant(row, 'inventory_at')
        _ = instant(row, 'observation_at')
        for key in ('daily_usd', 'monthly_usd', 'daily_limit_usd', 'monthly_limit_usd'):
            _ = money(text(row, key))
        return PermissionAllowed(at, row)
    except (KeyError, TypeError, ValueError, ArithmeticError) as error:
        return PermissionUnavailable(0, f'invalid decision evidence: {error}')
