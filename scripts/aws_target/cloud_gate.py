"""Run cloud gates through a scaler service and retain each attempt locally."""
from __future__ import annotations
try:
    with open(__file__[:__file__.rfind("/") + 1] + "../lib/package_root.py") as _package_root: exec(_package_root.read(), {"__file__": _package_root.name})
except FileNotFoundError:
    pass

import argparse
import ast
from collections.abc import Callable, Generator, Mapping, Sequence
from concurrent.futures import ThreadPoolExecutor, wait
from contextlib import AbstractContextManager, ExitStack, closing, contextmanager, nullcontext, suppress
from copy import copy
from dataclasses import asdict, dataclass, replace
from datetime import UTC, datetime
from decimal import Decimal
from enum import StrEnum
from functools import cache, partial
from hashlib import sha256
from itertools import chain
import json
import os
from pathlib import Path
import re
import shlex
import sqlite3
import stat
from statistics import median
import subprocess
import sys
import tempfile
from threading import Lock, local
import time
from typing import BinaryIO, Final, Literal, cast, final, get_args, override
from uuid import uuid4

from scripts.aws_target import admin_secrets, gate_box, gate_dispatch, gate_source, key_refusal, ledger, machines, run_cost, s3_presign
from scripts.aws_target.aws_cli import aws_error_code
from scripts.aws_target.aws_target import AwsCli, AwsUnavailable, control_lock
from scripts.aws_target.config import (
    AwsOn, CloudGateSwitch, SpotPolicy, account_settings_path, cloud_gate_launch_switch, cloud_gate_off_reason,
    default_gate_types, gate_deployment, gate_regions, gate_spot_policy, read_settings, trial_spot_policy,
)
from scripts.aws_target.daily_limit import (COUNTED_IN_DAILY_LIMIT, OUTSIDE_DAILY_LIMIT, DailyLimitScope, OutsideDailyLimit,
                                           daily_limit_scope)
from scripts.aws_target.gate_pin import BOX_TYPE_PIN, NO_PIN, REGION_PIN, GatePin, saved_pin
from scripts.aws_target.ledger import SPOT_INTERRUPTION_CODES as SPOT_INTERRUPTION_CODES
from scripts.aws_target.run_cost import GateLaunchVariant as GateLaunchVariant
from scripts.build_queue import (admission_client, admission_protocol as wire, cloud_progress, execution_identity, placement, progress_profile,
    queue_place, remote_use, snapshot_codec)
from scripts.build_queue.admission_wire import CloudGroup, NoCloudGroup, NO_CLOUD_GROUP
from scripts.build_queue.placement import Available as Available, Unavailable as Unavailable
from scripts.lib import cancellation, git_index, limit_stops, process_stop
from scripts.lib.build_steps import GATE_MACHINE_FAILURE_STATUS
from scripts.build_targets import target_config
from scripts.buildlog import index as buildlog_index, store
from scripts.message import send_budget, send_result, session_send
from scripts.lib import conf
from scripts.build_queue.admission_jobs import GATE_JOB_NOT_RECORDED, GateJobNotRecorded, StepJob
from scripts.lib.process_start import process_start, Started, Unreadable
from scripts.lib.atomic_file import prepared_replacement, sync_folder, write_text_atomic
from scripts.lib.file_lock import LockResult, exclusive
from scripts.build_queue import admission_records
from scripts.production import affected_modules, duty_alert, staff
from scripts.production.gate_modules import GateRefused, is_test_module
from scripts.production.gate_routes import (
    GatePlacementIncomplete, GateStoppedOnRed, ModuleOutcome, read_module_outcomes, report_module_outcomes,
)
from scripts.production import gate
from scripts.style.git_process import parse_tree_listing
from scripts.test_times import gate_record

from scripts.aws_target.controller_lock import ledger_writer

LEDGER_WRITER_PROTOCOL = 3


@dataclass(frozen=True)
class CloudDeclined:
    """AWS took no run; the decline kind says what the decline closes."""
    reason: str
    decline_kind: placement.DeclineKind = 'temporary'


@dataclass(frozen=True)
class CloudMachineFailure(CloudDeclined):
    """A known AWS fault prevented a test verdict."""


SPLIT_REQUIRED = 'split-required'
type GateParts = tuple[tuple[str, ...], tuple[str, ...]]


@dataclass(frozen=True, kw_only=True)
class CloudSplitRequired(CloudDeclined):
    reason: str = 'The slow-box estimate needs two boxes'
    parts: GateParts


class AwsGateUnavailable(GatePlacementIncomplete):
    """AWS could not complete the run within its retry limits."""

    @property
    @override
    def status(self) -> int:
        return GATE_MACHINE_FAILURE_STATUS


def gate_fault_owner() -> str:
    """Name the console default owner, who gets each AWS gate fault that no duty names."""
    return conf.read('console').text('owner.default')


def alert_gate_fault(key: str, message: str, *, recipient: str | None = None) -> None:
    """Send one alert for this AWS gate fault, by default to the console default owner."""
    try:
        if recipient is None:
            recipient = gate_fault_owner()
        values = conf.read_or_repository('lint')
        command = session_send.session_send_argv(recipient, sender='AWS gate', lint_settings=values, once_key=key,
                                                 urgent=False)
        result = subprocess.run(command, input=message, capture_output=True, text=True, check=False,
                                timeout=send_budget.seconds(values.number('sweep_sender_timeout_seconds')))
        outcome = send_result.send_outcome(result.returncode, result.stdout)
        if not isinstance(outcome, send_result.ConfirmedSendOutcome) or outcome.header.outcome not in (
                'sent', 'kept', 'queued', 'skipped'):
            print(f'AWS gate alert did not reach {recipient} (exit {result.returncode})', file=sys.stderr, flush=True)
    except (OSError, ValueError, conf.Unusable, subprocess.SubprocessError) as error:
        print(f'AWS gate alert did not reach {recipient or "the default owner"} ({type(error).__name__})',
              file=sys.stderr, flush=True)


class GateRequestRefused(GateRefused):
    """The request or the tested tree is at fault, so the run ends."""


def worker_declined(declined: CloudDeclined) -> dict[str, object]:
    """Save the worker decline so the queue reads its kind even when an old tree relays only the reason."""
    if isinstance(declined, CloudSplitRequired):
        return {'status': SPLIT_REQUIRED, 'reason': declined.reason,
                'parts': [{'modules': part} for part in declined.parts]}
    status = {'temporary': 'fallback', 'aws_closed': gate_dispatch.AWS_CLOSED,
              'run_ends': gate_dispatch.RUN_WORD_REFUSED}[declined.decline_kind]
    return {'status': status, 'reason': declined.reason}


@dataclass(frozen=True)
class CloudRunIncomplete:
    reason: str = 'The AWS gate ended without a verdict'


@dataclass(frozen=True)
class CloudCompleted:
    run: gate.GateRun


@dataclass(frozen=True)
class CloudPartCompleted(CloudCompleted):
    folder: Path
    record: dict[str, object]


@dataclass(frozen=True)
class UnassignedCloudGate:
    """The cloud gate obtains a slot through legacy admission."""


UNASSIGNED_CLOUD_GATE = UnassignedCloudGate()


@dataclass
class AssignedCloudGate:
    """The queue has granted this gate a cloud slot."""
    binding: gate_dispatch.GateDispatchBinding
    holder: placement.ClaimHolderIdentity
    outcome: CloudRunIncomplete | CloudDeclined | CloudCompleted = CloudRunIncomplete()
    item: admission_records.ItemRecord = admission_records.MISSING_ITEM

    @property
    def journal(self) -> gate_dispatch.GateDispatchJournal:
        return gate_dispatch.GateDispatchJournal(self.binding.journal)

    def bind_request(self, request: dict[str, object]) -> None:
        """Add the coordinator's claim and List item to the guest request."""
        request['placement_claim'] = self.binding.claim.claim_id
        request['item'] = self.item.payload()


@dataclass
class CloudAttempt:
    directory: Path
    mode: gate.SuiteMode
    identifier: str = ''
    interruptions: int = 0
    gate_job: StepJob | GateJobNotRecorded = GATE_JOB_NOT_RECORDED
    dispatch: AssignedCloudGate | UnassignedCloudGate = UNASSIGNED_CLOUD_GATE
    daily_limit: DailyLimitScope = COUNTED_IN_DAILY_LIMIT
    lost_verdict: bool = False
    outcome_path: Path | None = None
    reuse_saved_passes: bool = True


@dataclass(frozen=True)
class RegionalLiveSpotRead:
    region: str
    seconds: float
    used: bool
    prices: tuple[ledger.RegionalSpotPrice, ...] = ()


NO_GATE_RUN_TIME_VARIANT = 'Every gate variant has a recent expiry or a median box time above max_gate_minutes'
# The downloaded box result; outcome.json names this file and holds no second copy.
RESULT_FILE = 'remote-result.json'
GATE_REQUEST_EXPIRED_BEFORE_LAUNCH = 'The gate request expired before launch'


class LogUploadFailed(ValueError):
    """The box published a result after its final log upload failed."""


class GateMachineLost(ValueError):
    """The box or its result transfer failed before a verdict was available."""


class GateTerminationUnconfirmed(AwsUnavailable):
    """The worker could not prove that its instance terminated."""


class RetryableCloudFailure(StrEnum):
    SPOT = 'interrupted'
    LOST = 'machine-lost'
    BOX = 'box-failed'
    NONE = 'no retry'


def spot_notice_code(text: str) -> str:
    """Return the Spot interruption code of the AWS notice in a box log, or an empty text when the log has none."""
    for line in text.splitlines():
        if not line.startswith(gate_box.SPOT_NOTICE_PREFIX):
            continue
        try:
            notice = cast(object, json.loads(line.removeprefix(gate_box.SPOT_NOTICE_PREFIX)))
        except ValueError:
            continue
        if isinstance(notice, dict):
            action = cast(dict[str, object], notice).get('action')
            return 'Server.SpotInstanceTermination' if action == 'terminate' else 'Server.SpotInstanceShutdown'
    return ''


def retryable_cloud_failure(outcome: dict[str, object]) -> RetryableCloudFailure:
    status = outcome.get('status')
    if status == RetryableCloudFailure.SPOT and outcome.get('interruption_code') in SPOT_INTERRUPTION_CODES:
        return RetryableCloudFailure.SPOT
    if status == RetryableCloudFailure.BOX or status == RetryableCloudFailure.LOST:
        return RetryableCloudFailure(status)
    return RetryableCloudFailure.NONE


CPU_TRIAL_VCPUS: Final = {'c7a.large': 2, 'c7a.xlarge': 4}
CPU_TRIAL_MODE: Final = 'cpu-gate-trial'
CPU_TRIAL_OFFER_RATE: Final = 'spot_offer_usd_per_hour'


def settings() -> conf.ConfigRead:
    return conf.read_or_repository('cloud_gate')


LIFETIME_LIMIT = limit_stops.ConfigLimit('cloud_gate', 'lifetime_minutes')
ESTIMATE_HEADROOM_PERCENT_KEY: Final = 'estimate_headroom_percent'


def record_lifetime_stop(request: dict[str, object], stop: str) -> None:
    """Write one limit stop line: the lifetime of this gate attempt stopped or refused its work."""
    limit_stops.record(LIFETIME_LIMIT, settings().whole('lifetime_minutes'),
                       f"cloud gate attempt {ledger.text(request, 'attempt')}: {stop}")


@dataclass(frozen=True)
class GateQuotaFit:
    known: bool
    full: bool
    recently_refused: bool


@dataclass(frozen=True)
class GateQuotaCapacity:
    quotas: dict[str, ledger.SpotQuota]
    live: dict[ledger.SpotQuotaPool, int]
    refused: frozenset[ledger.SpotQuotaPool]

    def fit(self, variant: GateLaunchVariant, values: conf.ConfigRead | None = None) -> GateQuotaFit:
        pool = ledger.SpotQuotaPool(variant.region, ledger.spot_quota_class(variant.instance_type, values))
        quota = self.quotas.get(pool.region)
        limit = quota.limit(pool.quota_class) if quota is not None else ledger.NoSpotQuota()
        vcpus = ledger.gate_vcpus(variant.instance_type, values) or CPU_TRIAL_VCPUS.get(variant.instance_type, 0)
        full = isinstance(limit, Decimal) and self.live.get(pool, 0) + vcpus > limit
        return GateQuotaFit(isinstance(limit, Decimal), full, pool in self.refused)


def gate_quota_capacity(directory: Path, snapshot: ledger.LedgerEvidence, now: float, *,
                        max_age: int, pause_seconds: int) -> GateQuotaCapacity:
    try:
        quotas = {row.region: row for row in ledger.read_spot_quotas(directory) if 0 <= now - row.read_at <= max_age}
    except (OSError, ValueError, KeyError, TypeError, ArithmeticError):
        quotas = {}
    live = snapshot.live_gate_vcpus(now)
    for row in snapshot.gate_reservations:
        if (row.instance_type in CPU_TRIAL_VCPUS and isinstance(row.state, ledger.GateRunning)
                and row.region and row.expires > now and not ledger.gate_vcpus(row.instance_type)):
            pool = ledger.SpotQuotaPool(row.region, ledger.SpotQuotaClass.STANDARD)
            live[pool] = live.get(pool, 0) + CPU_TRIAL_VCPUS[row.instance_type]
    refused = frozenset(row.pool for row in snapshot.gate_quota_refusals if row.within_pause(now, pause_seconds))
    return GateQuotaCapacity(quotas, live, refused)


def rank_live_gate_offers(
    variants: Sequence[GateLaunchVariant], prices: Mapping[GateLaunchVariant, Decimal],
    offer_policy: SpotPolicy, eligibility: run_cost.GateVariantEligibility,
    placement_history: run_cost.PlacementRunHistory, quotas: GateQuotaCapacity, values: conf.ConfigRead, *,
    launch_placements: dict[GateLaunchVariant, dict[str, object]] | None = None,
    dropped_offers: dict[tuple[str, str, str], dict[str, object]] | None = None,
) -> list[GateLaunchVariant]:
    """Rank priced offers within the cap. Put offers in a capacity pause last."""
    ranked = machines.ranked_offers(prices, offer_policy.types, offer_policy.cap,
        instance_type=lambda variant: variant.instance_type, price=prices.__getitem__)
    pauses = placement_history.capacity_pauses
    quota_fit = {variant for variant in eligibility.variants if variant in prices
                 and (variant.region, variant.zone) not in placement_history.interrupted_zones
                 and not quotas.fit(variant, values).full}
    if dropped_offers is not None:
        ranked_keys = {(row.region, row.instance_type, row.zone) for row in ranked if row in quota_fit}
        for variant in variants:
            region, size, zone = variant.region, variant.instance_type, variant.zone
            key = (region, size, zone)
            if key in ranked_keys or key in dropped_offers:
                continue
            if (size, region) in eligibility.expired_types:
                reason = 'expired_run'
            elif (size, region) in eligibility.slow_box_seconds:
                reason = 'slow_median'
            elif (region, zone) in placement_history.interrupted_zones:
                reason = 'interrupted_zone'
            elif variant not in prices:
                reason = 'no_live_price'
            elif variant not in quota_fit:
                reason = 'quota'
            elif size not in offer_policy.types:
                reason = 'type_disabled'
            else:
                reason = 'price_cap'
            reading: dict[str, object] = {'region': region, 'instance_type': size, 'zone': zone, 'reason': reason}
            if key in pauses:
                reading['capacity_cooldown'] = True
            dropped_offers[key] = reading
    ready: list[GateLaunchVariant] = []
    paused: list[GateLaunchVariant] = []
    skipped: dict[ledger.GateCapacityPair, dict[str, object]] = {}
    for variant in ranked:
        if variant not in quota_fit:
            continue
        pair = variant.region, variant.instance_type, variant.zone
        pause = pauses.get(pair)
        if launch_placements is not None:
            launch_placements[variant] = {'cheapest_zone': ranked[0].zone,
                'skipped_capacity_pauses': [] if pause else list(skipped.values())}
        if pause is not None:
            skipped[pair] = {'region': variant.region, 'instance_type': variant.instance_type,
                'availability_zone': variant.zone, 'pause_seconds': pause.seconds, 'pause_ends_at': pause.ends_at}
            paused.append(variant)
        else:
            ready.append(variant)
    return ready + paused


def cpu_trial_policy(values: conf.ConfigRead, size: str) -> SpotPolicy:
    policy = gate_spot_policy(values)
    if size not in policy.types and (size not in CPU_TRIAL_VCPUS or machines.spec(size, values) is not None):
        raise GateRefused(f'{size} is not a CPU gate trial type')
    return SpotPolicy((size,), policy.cap)


def cpu_trial_variants(deployment: dict[str, object], size: str) -> tuple[GateLaunchVariant, ...]:
    if 'instance_types' not in deployment:
        return ()
    variants = run_cost.deployed_gate_variants(deployment, (size,)).variants
    return tuple(variant for variant in variants if variant.region.startswith(('us-', 'eu-')))


class _AvailabilitySpending(local):
    def __init__(self) -> None:
        self.readers: dict[Path, ledger.GateSpendingReader] = {}

    def reader(self, directory: Path) -> ledger.GateSpendingReader:
        if directory not in self.readers:
            self.readers = {directory: ledger.GateSpendingReader(directory)}
        return self.readers[directory]


_availability_spending = _AvailabilitySpending()


def availability(mode: gate.SuiteMode = gate.SuiteMode.GATE, daily_limit: DailyLimitScope = COUNTED_IN_DAILY_LIMIT,
                 pin: GatePin = NO_PIN) -> Available | Unavailable | placement.EvidenceNeeded:
    """Check local deployment, capacity and spending evidence without reserving resources.

    A run outside the daily limit gets the spending answer of its own booking.
    A pinned run checks only the rows of its pin, so it waits until its own type and region have room.

    A cost file that changes during the spending check gives no answer, so the next reading reads the files again.
    """
    try:
        values = settings()
        switch = cloud_gate_launch_switch()
        if not isinstance(switch, AwsOn):
            return Unavailable(cloud_gate_off_reason(switch))
        if refusal := pin.off_box_refusal(values):
            return Unavailable(refusal)
        directory = target_config.ssh_target_state_directory('aws')
        path = directory / 'gate-deployment.json'
        if not path.is_file():
            return Unavailable('image or stack is absent')
        policy_path = account_settings_path()
        policy = conf.read(policy_path)
        deployment = read(path)
        if 'regions' not in deployment:
            deployment = {**deployment, 'regions': [{**deployment, 'region': deployment.get('region', policy.text('region'))}]}
        regions = [{**row, 'subnets': row.get('subnets', [])} for row in ledger.rows(deployment, 'regions')
                   if row.get('image') and row.get('template')]
        variants = run_cost.deployed_gate_variants({**deployment, 'regions': regions}, pin.gate_types(values)).variants
        if not variants:
            return Unavailable('image or stack is absent for configured gate types')
        variants = tuple(variant for variant in variants if pin.admits(variant))
        if not variants:
            return Unavailable(f'No deployed gate subnet matches {pin.words()}')
        reader = _availability_spending.reader(directory)
        snapshot = reader.read_snapshot()
        checked_at = time.time()
        now = int(checked_at)
        quota_pause_seconds = values.whole('capacity_pause.maximum_seconds')
        journal = snapshot.launch_history
        timing = run_cost.read_gate_timing(journal, checked_at, policy)
        eligible = run_cost.gate_variant_eligibility(variants, timing.evidence, mode.value,
                                                    max_gate_minutes=values.whole('max_gate_minutes'))
        if not eligible.variants:
            return Unavailable(NO_GATE_RUN_TIME_VARIANT)
        quotas = gate_quota_capacity(directory, snapshot.evidence, checked_at,
                                     max_age=policy.whole('price_max_age_seconds'), pause_seconds=quota_pause_seconds)
        ready = [variant for variant in eligible.variants if (fit := quotas.fit(variant)).known
                 and not fit.full and not fit.recently_refused]
        if not ready:
            return Unavailable('No gate variant has current Spot quota room')
        placement_history = run_cost.read_placement_run_history(journal, checked_at, values, policy,
                                                                policy.text('region'))
        if all((variant.region, variant.instance_type, variant.zone) in placement_history.capacity_pauses
               or (variant.region, variant.zone) in placement_history.interrupted_zones for variant in ready):
            return Unavailable('All gate variants with Spot quota room are in a zone pause')
        proposed = replace(ledger.gate_booking(values, 'placement-preview', now, now + values.whole('lifetime_minutes') * 60),
                           daily_limit=daily_limit)
        try:
            reason = reader.gate_booking_refusal(snapshot, policy_path, proposed)
        except ledger.SpendingInputsChanged:
            raise
        except (OSError, ValueError, ArithmeticError) as error:
            return Unavailable(str(error) or 'The gate booking cost is unavailable')
        return Unavailable(reason) if reason else Available()
    except ledger.SpendingInputsChanged as error:
        return placement.EvidenceNeeded(str(error))
    except (OSError, ValueError, KeyError, TypeError, ArithmeticError, RecursionError):
        return Unavailable('The local AWS gate evidence is unavailable')


def _claim_bookings(episode: str, attempt: int) -> tuple[Path, tuple[ledger.GateReservation, ...]]:
    claim_id = execution_identity.assigned_claim_id(episode, f'{attempt:032x}')
    directory = target_config.ssh_target_state_directory('aws')
    return directory, ledger.CostLedger(directory).gate_claim_reservations(claim_id)


def settlement(episode: str, attempt: int) -> placement.Settled | placement.Pending:
    """Read settlement for the exact claim from the ledger."""
    try:
        _, rows = _claim_bookings(episode, attempt)
    except (OSError, ValueError, KeyError, TypeError, ArithmeticError):
        return placement.Pending('The AWS gate ledger is unavailable')
    if any(ledger.gate_is_open(row) for row in rows):
        return placement.Pending('AWS launch settlement remains pending')
    return placement.Settled()


def cleanup_due(reservation: ledger.GateReservation, now: int) -> bool:
    """Select pending cleanup, dead workers, and expired bookings without a known owner."""
    if not ledger.gate_is_open(reservation):
        return False
    if isinstance(reservation.cleanup, ledger.GateCleanupPending):
        return True
    if isinstance(reservation.owner, ledger.GateWorkerOwner):
        current = process_start(reservation.owner.pid)
        return not (isinstance(current, Unreadable)
            or isinstance(current, Started) and current.start == reservation.owner.start)
    return reservation.expires <= now


def read(path: Path) -> dict[str, object]:
    return ledger.mapping(cast(object, json.loads(path.read_text())))


def save(path: Path, row: dict[str, object]) -> None:
    write_text_atomic(path, json.dumps(row, sort_keys=True) + '\n')


def saved_spot_price_reads(launch: dict[str, object]) -> tuple[dict[str, object], ...]:
    with suppress(ledger.LedgerUnavailable):
        readings = ledger.rows(launch, 'spot_price_reads')
        for row in readings:
            _ = ledger.text(row, 'region')
            seconds = row.get('seconds')
            if (not isinstance(seconds, (int, float)) or isinstance(seconds, bool)
                    or not 0 <= seconds < float('inf') or not isinstance(row.get('used'), bool)):
                return ()
        return readings
    return ()


def saved_dropped_offers(launch: dict[str, object]) -> dict[tuple[str, str, str], dict[str, object]]:
    rows = launch.get('dropped_offers')
    offers: dict[tuple[str, str, str], dict[str, object]] = {}
    if isinstance(rows, list):
        for value in cast(list[object], rows):
            with suppress(ledger.LedgerUnavailable):
                row = ledger.mapping(value)
                if ledger.text(row, 'reason').strip():
                    key = (ledger.text(row, 'region'), ledger.text(row, 'instance_type'), ledger.text(row, 'zone'))
                    offers[key] = row
    return offers


def launch_epoch(launch_time: object) -> float | None:
    if isinstance(launch_time, str) and launch_time:
        with suppress(ValueError, OverflowError, OSError):
            launched = datetime.fromisoformat(launch_time)
            if launched.utcoffset() is not None:
                return launched.timestamp()
    return None


def gate_instance(reply: dict[str, object], instance: str) -> tuple[dict[str, object], ledger.InstanceState]:
    """Read the EC2 state of the selected instance."""
    try:
        rows = [row for group in ledger.rows(reply, 'Reservations') for row in ledger.rows(group, 'Instances')]
        if len(rows) != 1 or rows[0].get('InstanceId') != instance:
            raise AwsUnavailable('instance identity does not match')
        row = rows[0]
        state = ledger.mapping(row.get('State')).get('Name')
    except ValueError as error:
        raise AwsUnavailable('instance lifecycle reply is malformed') from error
    if state == 'unknown' or state not in get_args(ledger.InstanceState):
        raise AwsUnavailable('instance lifecycle evidence is incomplete')
    return row, cast(ledger.InstanceState, state)


def instance_state_reason(instance: dict[str, object]) -> str:
    reason = instance.get('StateReason')
    code = ledger.mapping(cast(object, reason)).get('Code') if isinstance(reason, dict) else None
    return code if isinstance(code, str) else ''


def instance_stop_reason(instance: dict[str, object]) -> str:
    reason = ledger.mapping(instance.get('StateReason', {}))
    detail = ': '.join(ledger.text(reason, key) for key in ('Code', 'Message') if reason.get(key))
    return 'The instance stopped without a final result' + (f' ({detail})' if detail else '')


def runtime_observation(row: dict[str, object], at: int, *,
                        state_field: str = 'State') -> ledger.GateRuntimeObservation | None:
    fields = row.get(state_field)
    state = ledger.mapping(cast(object, fields)).get('Name') if isinstance(fields, dict) else None
    if state == 'unknown' or state not in get_args(ledger.InstanceState):
        return None
    reason = instance_state_reason(row) if state in ('stopping', 'stopped', 'shutting-down', 'terminated') else ''
    return ledger.GateRuntimeObservation(at, cast(ledger.InstanceState, state), reason)


def termination_observations(reply: dict[str, object], at: int) -> dict[str, ledger.GateRuntimeObservation]:
    """Read the terminated instances in the termination reply."""
    observations: dict[str, ledger.GateRuntimeObservation] = {}
    with suppress(ledger.LedgerUnavailable):
        for row in ledger.rows({'TerminatingInstances': reply.get('TerminatingInstances', [])}, 'TerminatingInstances'):
            observed = runtime_observation(row, at, state_field='CurrentState')
            if observed is not None and observed.state == 'terminated':
                observations[ledger.text(row, 'InstanceId')] = observed
    return observations


def record_gate_runtime(book: ledger.CostLedger, attempt: str, instance: str,
                        observation: ledger.GateRuntimeObservation | ledger.GateGuestRuntime) -> None:
    try:
        book.record_gate_runtime(attempt, instance, observation)
    except (OSError, ValueError) as error:
        print(f'Cloud gate could not record runtime for {attempt}: {error}', file=sys.stderr, flush=True)


def save_launched_instance(path: Path, launch: dict[str, object], instance: str, launch_time: object) -> None:
    record = {**launch, 'instance': instance}
    if (launched_at := launch_epoch(launch_time)) is not None:
        record['launched_at'] = launched_at
    save(path, record)


def fill_launch_time(path: Path, launch: dict[str, object], launch_time: str) -> None:
    if 'launched_at' in launch or (launched_at := launch_epoch(launch_time)) is None:
        return
    # Keep the acceptance time that lost_box reads from the file.
    with suppress(OSError):
        info = path.stat()
        text = json.dumps({**launch, 'launched_at': launched_at}, sort_keys=True) + '\n'
        with prepared_replacement(path, text, mode=stat.S_IMODE(info.st_mode)) as temporary:
            os.utime(temporary, ns=(info.st_atime_ns, info.st_mtime_ns))
            os.replace(temporary, path)
            sync_folder(path.parent)
        launch['launched_at'] = launched_at


def _saved_gate_job(record: dict[str, object]) -> StepJob | GateJobNotRecorded:
    """Read the saved job for an attempt."""
    try:
        return cast(StepJob | GateJobNotRecorded,
            snapshot_codec.parse_snapshot_value(record.get('gate_job'), StepJob | GateJobNotRecorded))
    except (ValueError, OverflowError):
        return GATE_JOB_NOT_RECORDED


def append_launch(directory: Path, row: dict[str, object], *, gate_job: StepJob | GateJobNotRecorded) -> None:
    """Append one launch event with the queue's job record."""
    _ = write_launch_row(directory, row, gate_job=gate_job)


def write_launch_row(directory: Path, row: dict[str, object], *, gate_job: StepJob | GateJobNotRecorded) -> bool:
    """Write a launch row. Return False for a duplicate Spot interruption."""
    journal = 'cpu-gate-trial-launches.jsonl' if row.get('mode') == CPU_TRIAL_MODE else 'cloud-gate-launches.jsonl'
    path = directory / journal
    directory.mkdir(parents=True, exist_ok=True)
    with ledger_writer(directory), exclusive(directory / ledger.LAUNCH_JOURNAL_LOCK):
        if row.get('result') == run_cost.SPOT_INTERRUPTED_RESULT:
            result = run_cost.SPOT_INTERRUPTED_RESULT.encode()
            for event in store.streamed_rows(path, lambda line: result in line):
                if event.get('result') == run_cost.SPOT_INTERRUPTED_RESULT and event.get('attempt') == row['attempt']:
                    return False
        with store.locked_append(path) as handle:
            store.append_locked(handle, {**row, 'gate_job': snapshot_codec.snapshot_value(gate_job)})
    return True


class _GateAttemptCliTimings:
    """Keep an attempt's timings until its next launch record."""

    def __init__(self, book: ledger.CostLedger, request: dict[str, object], clock: Callable[[], float]) -> None:
        self.book: ledger.CostLedger = book
        self.attempt: str = ledger.text(request, 'attempt')
        self.gate_job: StepJob | GateJobNotRecorded = _saved_gate_job(request)
        self.clock: Callable[[], float] = clock
        self.started_at: float = clock()
        self._pending: list[ledger.GateAwsCliCall] = []
        self._steps: list[ledger.GateLocalStep] = []
        self._cost_locks: list[ledger.GateCostLedgerLock] = []

    @contextmanager
    def step(self, name: str) -> Generator[None]:
        started_at = self.clock()
        started = time.monotonic()
        try:
            with self.cost_ledger_step(name):
                yield
        finally:
            self._steps.append(ledger.GateLocalStep(name, started_at, started_at + (time.monotonic() - started)))

    def cost_ledger_step(self, name: str) -> AbstractContextManager[None]:
        return self.book.measure_gate_locks(name, self._cost_locks)

    def cost_ledger_fields(self) -> dict[str, object]:
        if not self._cost_locks:
            return {}
        return {ledger.GATE_COST_LEDGER_LOCKS_FIELD: [
            {'step': lock.step, 'wait_s': lock.wait_s, 'hold_s': lock.hold_s} for lock in self._cost_locks]}

    def timed_api(self, api: AwsCli) -> AwsCli:
        def execute(arguments: Sequence[str], *, capture_output: bool, text: bool,
                    timeout: float, check: bool, env: dict[str, str] | None = None) -> subprocess.CompletedProcess[str]:
            started_at = self.clock()
            started = time.monotonic()
            try:
                if env is None:
                    return api.execute(arguments, capture_output=capture_output, text=text, timeout=timeout, check=check)
                return api.execute(arguments, capture_output=capture_output, text=text, timeout=timeout, check=check, env=env)
            finally:
                if len(arguments) >= 7 and arguments[0] == 'aws' and arguments[1] == '--profile' and arguments[3] == '--region':
                    ended_at = started_at + (time.monotonic() - started)
                    # CPython list append is atomic across the parallel price readers.
                    self._pending.append(ledger.GateAwsCliCall(arguments[5], arguments[6], started_at, ended_at))

        timed = copy(api)
        timed.execute = execute
        return timed

    def append(self, row: dict[str, object]) -> None:
        # Only the worker removes calls. Keep calls that complete during this append.
        calls = self._pending[:]
        row[ledger.GATE_ATTEMPT_STARTED_FIELD] = self.started_at
        if calls:
            row[ledger.GATE_CLI_CALLS_FIELD] = [
                {'service': call.service, 'operation': call.operation,
                 'started_at': call.started_at, 'ended_at': call.ended_at}
                for call in sorted(calls, key=lambda call: call.started_at)]
        steps = self._steps[:]
        if steps:
            row[ledger.GATE_LOCAL_STEPS_FIELD] = [
                {'name': step.name, 'started_at': step.started_at, 'ended_at': step.ended_at} for step in steps]
        row.update(self.cost_ledger_fields())
        if write_launch_row(self.book.directory, row, gate_job=self.gate_job):
            del self._pending[:len(calls)]
            del self._steps[:len(steps)]
            self._cost_locks.clear()


@dataclass(frozen=True)
class _NoGateCliTiming:
    """This worker has no active execution to record."""

    def step(self, _name: str) -> AbstractContextManager[None]:
        return nullcontext()

    def cost_ledger_step(self, _name: str) -> AbstractContextManager[None]:
        return nullcontext()


def capacity_error(reason: str) -> bool:
    return any(code in reason for code in ('InsufficientInstanceCapacity', 'InsufficientSpotCapacity',
                                           'MaxSpotInstanceCountExceeded', 'VcpuLimitExceeded', 'SpotMaxPriceTooLow',
                                           '(Unsupported)', '(InvalidInstanceType)', '(InvalidInstanceType.NotFound)'))


def aws_down(reason: str) -> bool:
    return any(code in reason for code in ('Could not connect to the endpoint', 'EndpointConnectionError',
                                           'ServiceUnavailable', 'InternalError', 'RequestTimeout', 'Connection timed out',
                                           'InternalFailure', 'ServerInternal', '(Unavailable)'))


class _PollOutage:
    def __init__(self) -> None:
        self._started_at: float = float('inf')

    def reset(self) -> None:
        self._started_at = float('inf')

    def retry_after_failure(self, error: AwsUnavailable, now: float) -> bool:
        if not aws_down(str(error)):
            return False
        if self._started_at == float('inf'):
            self._started_at = now
        if now - self._started_at >= settings().number('observe_outage_s'):
            return False
        print(f'Cloud gate poll skipped: {error}', flush=True)
        return True


def not_sent(reason: str) -> bool:
    """A connect failure means AWS never received the request."""
    return any(code in reason for code in ('Could not connect to the endpoint', 'EndpointConnectionError'))


def definite_refusal(reason: str) -> bool:
    return 'An error occurred (' in reason and not aws_down(reason)


def launch_error_code(reason: str) -> str:
    code = re.search(r'\(([A-Za-z0-9_.-]+)\)', reason) or re.match(r'[A-Za-z0-9_.-]+', reason)
    return code[1] if code and code.lastindex else code[0] if code else ''


def safe_launch_reason(reason: str, links: dict[str, str]) -> str:
    for url in gate_box.signed_urls(links):
        query = url.partition('?')[2].partition('#')[0]
        reason = reason.replace(url, '[URL removed]').replace(query, '[URL removed]')
    return reason


@final
class ModuleProgress:
    """Keep the module total and the names of completed test modules."""
    _header = re.compile(r'Runner: ([0-9]{1,9}) modules, whole machine, [0-9]{1,9} CPUs')
    _result = re.compile(r'(.+) exit=(-?[0-9]{1,9}) seconds=([0-9]{1,12}\.[0-9]{1,9})( stopped)?')
    _reused = re.compile(r'Gate module: (.+) reused from \S+')

    def __init__(self) -> None:
        self.total = 0
        self.finished: set[str] = set()
        self.passed: dict[str, float] = {}
        self.failed: set[str] = set()
        self.stopped: set[str] = set()

    def observe(self, line: str) -> None:
        start = self._header.fullmatch(line)
        if start:
            self.total = int(start[1])
        elif reused := self._reused.fullmatch(line):
            self.finished.add(reused[1])
        else:
            result = self._result.fullmatch(line)
            if result and result[1] != '/'.join(gate_record.TYPE_CHECK_JOB):
                name, status, seconds, stopped = result.groups()
                self.finished.add(name)
                if stopped or int(status):
                    _ = self.passed.pop(name, None)
                    (self.stopped if stopped else self.failed).add(name)
                elif name not in self.failed and name not in self.stopped:
                    self.passed[name] = float(seconds)

    def counter(self) -> progress_profile.ProgressCounter | progress_profile.NoCounter:
        if not self.total:
            return progress_profile.NoCounter('The box has no module counter yet')
        return progress_profile.ProgressCounter('modules', min(len(self.finished), self.total), self.total)


def log_progress(text: str) -> progress_profile.ProgressCounter | progress_profile.NoCounter:
    """Read module progress from the current box log."""
    progress = ModuleProgress()
    for line in text.splitlines():
        progress.observe(line)
    return progress.counter()


def log_cloud_progress(text: str, size_vcpus: int, updated_at: float) -> cloud_progress.CloudProgress:
    """Read the current phase and each module's latest result."""
    state: cloud_progress.CloudState = 'setup' if text.strip() else 'requesting'
    stage = '' if text.strip() else 'launch'
    modules_started = False
    failed: set[str] = set()
    for line in text.splitlines():
        named_stage = re.fullmatch(r'(?:\S+ )?stage=(.+)', line)
        if named_stage and not modules_started:
            stage = named_stage[1]
            if stage.startswith('round '):
                state = 'running'
        start = re.fullmatch(r'Runner: \d+ modules, whole machine, (\d+) CPUs', line)
        if start:
            state, size_vcpus = 'running', int(start[1])
            stage, modules_started = '', True
        result = re.fullmatch(r'(\S+) exit=(-?\d+) seconds=\d+\.\d+(?: stopped)?', line)
        if result:
            if int(result[2]):
                failed.add(result[1])
            else:
                failed.discard(result[1])
        if line == 'Cloud gate: uploading':
            state, stage = 'uploading', 'uploading'
    return cloud_progress.CloudProgress(state, size_vcpus, len(failed), updated_at, stage=stage)


def log_box_use(text: str) -> tuple[int | remote_use.UnknownUse, int | remote_use.PidNotReported,
                                     remote_use.BoxCpu | remote_use.CpuNotReported]:
    """Read the newest box memory use in bytes, the gate pid and the box CPU busy percent from the pushed log.

    The CPU gives the newest sample and the mean of all samples on this box.
    """
    used: list[str] = re.findall(r' cpu_busy_percent=\S+ memory_used_bytes=(\d+)$', text, re.MULTILINE)
    pid: list[str] = re.findall(r'^gate_pid=(\d+)$', text, re.MULTILINE)
    samples: list[str] = re.findall(r' cpu_busy_percent=(\d+(?:\.\d+)?) memory_used_bytes=\d+$', text, re.MULTILINE)
    busy = [float(value) for value in samples]
    cpu = remote_use.BoxCpu(busy[-1], sum(busy) / len(busy)) if busy else remote_use.CpuNotReported()
    return (int(used[-1]) if used else remote_use.UnknownUse(),
            int(pid[-1]) if pid else remote_use.PidNotReported(), cpu)


@dataclass(frozen=True)
class GateTermination:
    attempt: str
    targets: ledger.GateCleanupTargets
    owner: ledger.GateWorkerOwner | ledger.GateOwnerUnknown
    observation: ledger.GateRuntimeObservation | None = None


@dataclass(frozen=True)
class GateTerminationProgress:
    pending: list[GateTermination]
    skipped: bool


@dataclass(frozen=True)
class GateCleanupAttempt:
    reservation: ledger.GateReservation
    launch: dict[str, object]
    launch_record_checked: bool


@dataclass(frozen=True)
class UncertainGateLaunch:
    reservation: ledger.GateReservation
    regions: tuple[str, ...]
    filter: str


@final
class AwsServiceFailure(AwsUnavailable):
    """The AWS CLI reports a service error code for the operation."""
    def __init__(self, operation: str, code: str, *, first_attempt: bool) -> None:
        super().__init__(f'{operation}: {code}')
        self.code = code
        self.first_attempt = first_attempt


def cleanup_service_error_code(error: AwsUnavailable) -> str:
    return error.code if isinstance(error, AwsServiceFailure) else aws_error_code(error)


def instance_not_found(error: AwsUnavailable) -> bool:
    code = cleanup_service_error_code(error) or str(error).partition(':')[0]
    return code == 'InvalidInstanceID.NotFound'


def cleanup_error_message(operation: str, error: Exception) -> str:
    code = cleanup_service_error_code(error) if isinstance(error, AwsUnavailable) else ''
    return f'paired cleanup: {operation}: {code or type(error).__name__}'


def cleanup_folder(folder: Path, worker: GateWorker) -> bool:
    """Clean one gate folder or all module folders in a trial."""
    paths = [folder / 'request.json'] if (folder / 'request.json').exists() else sorted(folder.glob('*/request.json'))
    complete = cleanup_requests(paths, worker)
    if complete and paths:
        discard_source_archive(folder)
    return complete


def discard_source_archive(folder: Path) -> None:
    try:
        (folder / gate_source.SOURCE_ARCHIVE).unlink(missing_ok=True)
    except OSError as error:
        print(f'Gate source archive cleanup failed. {error}', file=sys.stderr)


def discard_settled_source_archive(folder: Path, book: ledger.CostLedger, attempt: str) -> None:
    try:
        if (folder / gate_source.SOURCE_ARCHIVE).is_file() and any(
                row.attempt == attempt and not ledger.gate_is_open(row) for row in book.read_snapshot().gate_reservations):
            discard_source_archive(folder)
    except (OSError, ledger.LedgerUnavailable) as error:
        print(f'Gate source archive cleanup failed. {error}', file=sys.stderr)


def cleanup_requests(paths: Sequence[Path], worker: GateWorker) -> bool:
    """Clean only the attempts in the selected request files."""
    attempts: list[GateCleanupAttempt] = []
    complete = True
    for path in paths:
        try:
            attempt = ledger.text(read(path), 'attempt')
            reservation = next((row for row in worker.book.read_snapshot().gate_reservations if row.attempt == attempt), None)
            if reservation is not None:
                launch_path = path.parent / 'launch.json'
                launch = (read(launch_path)
                          if isinstance(reservation.cleanup, ledger.GateCleanupNotStarted) and launch_path.exists() else {})
                attempts.append(GateCleanupAttempt(reservation, launch, True))
        except (OSError, ValueError, KeyError, TypeError) as error:
            print('gate cleanup: ' + str(error), file=sys.stderr)
            complete = False
    return cleanup_attempts(attempts, worker) and complete


def cleanup_attempts(attempts: Sequence[GateCleanupAttempt], worker: GateWorker) -> bool:
    """Request terminations before discovery and retain unconfirmed bookings."""
    complete = True
    deadline = worker.clock() + settings().number('termination_timeout_s')
    boxes: list[GateTermination] = []
    uncertain: list[UncertainGateLaunch] = []
    for item in attempts:
        reservation, launch = item.reservation, item.launch
        if isinstance(reservation.state, (ledger.GateAbsent, ledger.GateTerminated)):
            continue
        if isinstance(reservation.cleanup, ledger.GateCleanupPending):
            worker.record_spot_pause(reservation.attempt, reservation.owner, reservation.termination_reason_code)
            boxes.append(GateTermination(reservation.attempt, reservation.cleanup.targets, reservation.owner))
            continue
        try:
            region = str(launch.get('region', reservation.region or worker.api.region))
            instance = str(launch.get('instance', ''))
            if not instance and isinstance(reservation.state, ledger.GateRunning):
                instance = reservation.state.instance_id
            if instance:
                boxes.append(GateTermination(reservation.attempt, ledger.GateCleanupTargets(region, (instance,)),
                                             reservation.owner))
            elif 'arguments' in launch or reservation.client_token:
                token = (ledger.text(ledger.mapping(launch['arguments']), 'ClientToken') if 'arguments' in launch
                         else reservation.client_token)
                uncertain.append(UncertainGateLaunch(reservation, (region,), 'Name=client-token,Values=' + token))
            elif item.launch_record_checked:
                worker.book.resolve_gate(reservation.attempt, ledger.GateAbsent(int(worker.clock())),
                                         expected_owner=reservation.owner, settings_path=worker.settings_path)
            else:
                regions = (reservation.region,) if reservation.region else tuple(settings().words('regions'))
                uncertain.append(UncertainGateLaunch(reservation, regions, 'Name=tag:GateAttempt,Values=' + reservation.attempt))
        except (OSError, ValueError, KeyError, TypeError, subprocess.SubprocessError) as error:
            print('gate cleanup: ' + str(error), file=sys.stderr)
            complete = False
    progress = worker.request_terminations(boxes, deadline)
    boxes = progress.pending
    complete = complete and not progress.skipped
    for launch in uncertain:
        reservation = launch.reservation
        try:
            found = False
            all_lookups_after_expiry = True
            for region in launch.regions:
                lookup_started = worker.clock()
                reply = worker.cleanup_call(region, 'describe-instances', '--filters', launch.filter, deadline=deadline)
                if reply == 'deadline reached':
                    all_lookups_after_expiry = False
                    break
                all_lookups_after_expiry = all_lookups_after_expiry and lookup_started >= reservation.expires
                instances = [row for group in ledger.rows(reply, 'Reservations') for row in ledger.rows(group, 'Instances')]
                if instances:
                    targets = tuple(sorted({ledger.text(row, 'InstanceId') for row in instances}))
                    observation = runtime_observation(instances[0], int(worker.clock())) if len(instances) == 1 else None
                    discovered = GateTermination(reservation.attempt, ledger.GateCleanupTargets(region, targets),
                                                 reservation.owner, observation)
                    progress = worker.request_terminations((discovered,), deadline)
                    boxes.extend(progress.pending)
                    complete = complete and not progress.skipped
                    found = True
                    break
            if not found:
                if not launch.regions or not all_lookups_after_expiry:
                    complete = False
                else:
                    worker.book.resolve_gate(reservation.attempt, ledger.GateAbsent(int(worker.clock())),
                                             expected_owner=reservation.owner, settings_path=worker.settings_path)
        except (OSError, ValueError, KeyError, TypeError, AwsUnavailable, subprocess.SubprocessError) as error:
            print(cleanup_error_message('describe-instances', error), file=sys.stderr)
            complete = False
    confirmed = worker.confirm_terminations(boxes, deadline)
    for item in attempts:
        reservation = item.reservation
        if isinstance(reservation.owner, ledger.GateWorkerOwner):
            discard_settled_source_archive(Path(reservation.owner.folder), worker.book, reservation.attempt)
    return confirmed and complete


@dataclass
class CloudReservation:
    sidecar: Path
    status: int = 1


@contextmanager
def cloud_reservation(repo: Path, sidecar: Path, work: gate.SuiteMode | StepJob, *,
                      gate_job: StepJob | GateJobNotRecorded = GATE_JOB_NOT_RECORDED,
                      group: CloudGroup | NoCloudGroup = NO_CLOUD_GROUP) -> Generator[CloudReservation]:
    """Keep the route's cloud slot until its result or fallback returns."""
    pid = os.getpid()
    start = admission_records.process_start_time(pid)
    if start is None:
        raise GateRefused('The cloud route has no live process identity')
    owner, episode, since = wire.Owner(pid, start), uuid4().hex, time.time()
    step = work.step if isinstance(work, StepJob) else work.value
    job = work if isinstance(work, StepJob) else gate_job
    profile = admission_records.ProgramProfile(step, str(Path(__file__).resolve().parents[2]), str(repo.resolve()),
        admission_records.HistoryPeakSizing(0, admission_records.FirstProgramPeak(0), 0.0))
    def refresh() -> wire.AdmitRequest:
        request = admission_client.step_request([step], str(repo), owner, since, str(sidecar), episode,
            profile)
        run = request.run if isinstance(request.plan, admission_records.StepPlan) else wire.RunIdentity(pid, start)
        return replace(request, place=wire.CloudPlace('aws', group), identity=replace(request.identity, job=job), run=run)
    with ExitStack() as held_slot:
        try:
            held = held_slot.enter_context(queue_place.held_reservation(queue_place.RefreshedRequest(refresh)))
        except queue_place.QueuePlaceRefused as error:
            raise GateRefused(str(error)) from error
        reservation = CloudReservation(sidecar)
        try:
            yield reservation
        finally:
            held.status = reservation.status


@dataclass(frozen=True)
class GateStartupUnmeasured:
    """No saved run measures the time from a launch reply to the tests."""


def gate_startup_seconds(directory: Path, now: float, window_seconds: int) -> float | GateStartupUnmeasured:
    """Measure the median time from a launch reply to the start of tests."""
    from scripts.buildlog import index

    try:
        launched: dict[str, float] = {}
        for at, row in ledger.GateSpendingReader(directory).startup_launches(now - window_seconds, now):
            if row.get('result') == 'launched' and isinstance(attempt := row.get('attempt'), str) and attempt:
                _ = launched.setdefault('gate-' + attempt, at)
        if not launched:
            return GateStartupUnmeasured()
        with closing(sqlite3.connect(index.read_only_path_uri(index.index_path()), uri=True)) as connection:
            starts = cast(list[tuple[str, object]], connection.execute(
                'SELECT id, started_at FROM gate_runs WHERE id IN (SELECT value FROM json_each(?))',
                (json.dumps(list(launched)),)).fetchall())
    except (OSError, sqlite3.Error, ledger.LedgerUnavailable, UnicodeError):
        return GateStartupUnmeasured()
    seconds: list[float] = []
    for run, started_at in starts:
        if not isinstance(started_at, str):
            continue
        try:
            started = datetime.fromisoformat(started_at)
            if started.utcoffset() is not None and launched[run] < (began := started.timestamp()) <= now:
                seconds.append(began - launched[run])
        except (ValueError, OverflowError):
            continue
    return median(seconds) if seconds else GateStartupUnmeasured()


def recorded_module_seconds(modules: Sequence[str]) -> dict[str, float]:
    """Read each module's median wall time from earlier AWS gate runs, so the box starts the slowest module first.

    No readable record gives an empty map, and the box then starts the modules in name order.
    """
    try:
        with closing(sqlite3.connect(buildlog_index.read_only_path_uri(buildlog_index.index_path()), uri=True)) as connection:
            return gate_record.module_seconds(connection, modules, store.CLOUD_GATE_PLACE)
    except (OSError, sqlite3.Error):
        return {}


_SLOW_MODULE_SECONDS_SQL = """SELECT (
    SELECT max(wall_s) FROM (
        SELECT m.wall_s FROM gate_modules AS m
        CROSS JOIN gate_runs AS r ON r.id = m.run_id
        WHERE m.suite = json_extract(requested.value, '$[0]')
          AND m.module = json_extract(requested.value, '$[1]')
          AND m.status = 0 AND m.restart = '' AND m.wall_s > 0
          AND r.vcpus = :vcpus AND r.status = 0 AND r.aborted = 0 AND r.selection != 'reused'
        ORDER BY m.started_at DESC, m.run_id DESC, m.attempt DESC LIMIT :count
    )
) FROM json_each(:keys) AS requested"""


def slow_module_seconds(modules: Sequence[str], vcpus: int) -> dict[str, float]:
    """Read the slowest recent pass of each module at this vCPU count."""
    if not modules or not vcpus:
        return {}
    count = conf.read_or_repository('test_times').whole('slowest.claude_commands.runs')
    keys = [module.removeprefix('scripts/').split('/', 1) for module in modules]
    try:
        with closing(sqlite3.connect(buildlog_index.read_only_path_uri(buildlog_index.index_path()), uri=True)) as connection:
            rows = cast(list[tuple[float | None]], connection.execute(_SLOW_MODULE_SECONDS_SQL,
                {'keys': json.dumps(keys), 'vcpus': vcpus, 'count': count}).fetchall())
    except (OSError, sqlite3.Error):
        return {}
    return {module: wall for module, (wall,) in zip(modules, rows, strict=True) if wall is not None}


def module_run_estimate(seconds: Sequence[float], vcpus: int, factor: float) -> float:
    estimate_s = max(max(seconds), sum(seconds) / vcpus) if seconds else 0.0
    return estimate_s * factor


def balance_module_times(times: dict[str, float]) -> GateParts:
    parts: tuple[list[str], list[str]] = ([], [])
    totals = [0.0, 0.0]
    for module, seconds in sorted(times.items(), key=lambda item: -item[1]):
        part = min(range(len(parts)), key=lambda index: (totals[index], len(parts[index])))
        parts[part].append(module)
        totals[part] += seconds
    return tuple(parts[0]), tuple(parts[1])


@dataclass(frozen=True)
class InlineCleanup:
    """The launch cleans due attempts in its own process before it reserves."""


@dataclass(frozen=True)
class ServiceCleanup:
    """The launch starts the reconcile service for due attempts and does not wait for it (List 781)."""


INLINE_CLEANUP: Final = InlineCleanup()
SERVICE_CLEANUP: Final = ServiceCleanup()
type LaunchCleanup = InlineCleanup | ServiceCleanup


@final
class GateWorker:
    """Own one durable launch, result transfer, and confirmed termination."""
    def __init__(self, api: AwsCli, book: ledger.CostLedger, settings_path: Path, sidecar: Path, *,
                 clock: Callable[[], float] = time.time, pause: Callable[[float], None] = time.sleep,
                 dispatch: gate_dispatch.GateDispatchRecord | UnassignedCloudGate = UNASSIGNED_CLOUD_GATE,
                 launch_cleanup: LaunchCleanup = INLINE_CLEANUP, cpu_trial_type: str = '') -> None:
        self.api = api
        self.box_region = api.region
        self.box_zone: str = ''
        self.apis: dict[str, AwsCli] = {api.region: api}
        self.book = book
        self.settings_path = settings_path
        self.sidecar = sidecar
        self.clock = clock
        self.pause = pause
        self.dispatch = dispatch
        self.launch_cleanup = launch_cleanup
        self.cpu_trial_type = cpu_trial_type
        self.size_vcpus: int = 0
        self.spot: remote_use.SpotRetry | remote_use.NoSpotRetry = remote_use.NoSpotRetry()
        self.kept_modules: int = 0
        self.price_read_evidence: tuple[dict[str, object], ...] = ()
        self.dropped_offer_evidence: dict[tuple[str, str, str], dict[str, object]] = {}
        self.launch_unknown: dict[str, object] | None = None
        self._cli_timing: _GateAttemptCliTimings | _NoGateCliTiming = _NoGateCliTiming()

    def regional_api(self, region: str) -> AwsCli:
        if region not in self.apis:
            self.apis[region] = self.api.in_region(region)
        return self.apis[region]

    def publish_log(self, folder: Path) -> None:
        text = (folder / 'gate.log').read_text()
        counter = log_progress(text)
        if isinstance(counter, progress_profile.ProgressCounter):
            # The modules that passed on a box that AWS ended stay counted, so the row does not go back to 0.
            progress_profile.publish_counter(self.sidecar, replace(counter, done=counter.done + self.kept_modules,
                                                                   total=counter.total + self.kept_modules))
        cloud_progress.publish(self.sidecar, replace(log_cloud_progress(text, self.size_vcpus, self.clock()),
            region=self.box_region, zone=self.box_zone))
        self.publish_use(text)

    def publish_use(self, log: str = '') -> None:
        """Give the Builds page row the box vCPU count, memory use, gate pid, AWS region and CPU, as a natedev row has its own.

        The memory use, the pid and the CPU come from the pushed box log; before the first push they are unknown.
        """
        vcpus: int | remote_use.UnknownVcpus = self.size_vcpus if self.size_vcpus > 0 else remote_use.UnknownVcpus()
        used, pid, cpu = log_box_use(log)
        remote_use.publish(self.sidecar, remote_use.RemoteUse(vcpus, used, pid, self.clock(), region=self.box_region,
                                                               spot=self.spot, cpu=cpu))

    def charges(self) -> None:
        """Use the saved bills; a gate makes no Cost Explorer read, so the hourly refresh is the only paid read."""
        _ = self.book.saved_charges(self.settings_path)

    def upload(self, bucket: str, key: str, path: Path) -> None:
        _ = self.api.call('put-object', '--bucket', bucket, '--key', key, '--body', str(path), service='s3api')

    def upload_all(self, bucket: str, uploads: Sequence[tuple[str, Path]]) -> None:
        """Write the launch inputs at the same time; the box reads them only after run-instances."""
        with ThreadPoolExecutor(max_workers=max(1, len(uploads))) as pool:
            writes = [pool.submit(self.upload, bucket, key, path) for key, path in uploads]
        for write in writes:
            write.result()

    def download(self, bucket: str, key: str, path: Path) -> bool:
        try:
            _ = self.api.call('get-object', '--bucket', bucket, '--key', key, str(path), service='s3api')
            return True
        except AwsServiceFailure as error:
            if error.code in ('404', 'NoSuchKey'):
                return False
            raise
        except AwsUnavailable as error:
            if any(code in str(error) for code in ('NoSuchKey', '(404)', 'Not Found')):
                return False
            raise

    def terminate(self, attempt: str, instance: str, owner: ledger.GateWorkerOwner, *,
                  result_seen_at: int | ledger.GateResultNotReceived = ledger.GATE_RESULT_NOT_RECEIVED) -> None:
        targets = ledger.GateCleanupTargets(self.box_region, (instance,))
        with self.book.gate_cleanup_transaction() as transaction:
            cleanup = transaction.mark(attempt, owner, targets, result_seen_at=result_seen_at)
        if isinstance(cleanup, ledger.GateTerminated):
            return
        values = settings()
        deadline = self.clock() + values.number('termination_timeout_s')
        poll_seconds = values.number('result_poll_s')
        requested = False
        confirmed = False
        state: ledger.InstanceState = 'unknown'
        termination: ledger.GateRuntimeObservation | None = None
        not_found = False
        operation = 'terminate-instances'
        failure: AwsUnavailable | OSError | subprocess.SubprocessError | None = None

        def saved_termination() -> bool:
            with suppress(ledger.LedgerUnavailable):
                row = self.book.read_gate_booking(attempt)
                return (row is not None and row.region == targets.region and isinstance(row.state, ledger.GateTerminated)
                        and row.state.confirms(targets.instances))
            return False

        try:
            try:
                while self.clock() < deadline:
                    try:
                        if not requested:
                            timeout = self.cleanup_timeout('terminate-instances', deadline)
                            if timeout == 'deadline reached':
                                break
                            reply = self.regional_api(self.box_region).call('terminate-instances', '--instance-ids',
                                                                          instance, timeout_s=timeout)
                            termination = termination_observations(reply, int(self.clock())).get(instance)
                            if termination is not None:
                                self.record_spot_pause(attempt, owner, termination.reason_code)
                                record_gate_runtime(self.book, attempt, instance, termination)
                            requested = True
                        operation = 'describe-instances'
                        api = self.regional_api(self.box_region)
                        timeout = self.cleanup_timeout('describe-instances', deadline)
                        if timeout == 'deadline reached':
                            break
                        observed, state = gate_instance(api.call('describe-instances', '--instance-ids', instance,
                                                                timeout_s=timeout), instance)
                        observation = runtime_observation(observed, int(self.clock()))
                        assert observation is not None
                        self.record_spot_pause(attempt, owner, observation.reason_code)
                        if state == 'terminated':
                            if termination is not None:
                                observation = replace(observation, at=min(termination.at, observation.at),
                                                      reason_code=observation.reason_code or termination.reason_code)
                            termination = observation
                            confirmed = True
                            break
                        record_gate_runtime(self.book, attempt, instance, observation)
                    except AwsUnavailable as error:
                        if instance_not_found(error):
                            not_found = True
                            confirmed = True
                            break
                        if not aws_down(str(error)):
                            raise
                        print(cleanup_error_message(operation, error), file=sys.stderr, flush=True)
                    except subprocess.TimeoutExpired as error:
                        failure = error
                        if saved_termination():
                            confirmed = True
                            return
                        print(cleanup_error_message(operation, error), file=sys.stderr, flush=True)
                        if operation == 'terminate-instances':
                            # A timed-out call may have reached AWS. Check before the next request.
                            observations: dict[str, ledger.GateRuntimeObservation] = {}
                            ended = self.confirmed_ends(self.box_region, 'describe-instances', (instance,), deadline,
                                                        observations)
                            observation = observations.get(instance)
                            if observation is not None:
                                self.record_spot_pause(attempt, owner, observation.reason_code)
                                record_gate_runtime(self.book, attempt, instance, observation)
                            if instance in ended:
                                termination = observation
                                not_found = observation is None
                                confirmed = True
                                break
                    if deadline - self.clock() < poll_seconds:
                        break
                    self.pause(poll_seconds)
            except (AwsUnavailable, OSError, subprocess.SubprocessError) as error:
                failure = error
            if not confirmed:
                confirmed = saved_termination()
                if confirmed:
                    return
                if failure is not None:
                    raise GateTerminationUnconfirmed(cleanup_error_message(operation, failure)) from None
                raise GateTerminationUnconfirmed('Termination is unconfirmed; the expiry function still owns cleanup') from None
        finally:
            if not confirmed:
                self.report_unconfirmed_termination(self.box_region, {state})
        _ = self.settle_gate(attempt, ledger.GateTerminated(int(self.clock()), instance), owner, deadline,
                             cleanup=targets, observation=termination, instance_not_found=not_found)

    def can_close_unsent_booking(self, deadline: float) -> bool:
        """Allow the old ledger format to close an unsent booking after expiry."""
        return self.clock() < deadline or not self.book.requires_gate_history()

    def settle_gate(self, attempt: str, outcome: ledger.GateAbsent | ledger.GateTerminated,
                    owner: ledger.GateWorkerOwner | ledger.GateOwnerUnknown, deadline: float, *,
                    cleanup: ledger.GateCleanupTargets | ledger.GateCleanupNotStarted = ledger.GATE_CLEANUP_NOT_STARTED,
                    observation: ledger.GateRuntimeObservation | None = None, instance_not_found: bool = False,
                    unsent_launch_path: Path | None = None, unsent_client_token: str = '') -> bool:
        """Retry the local close with the same owner and end evidence."""
        pause_s = settings().number('result_poll_s')
        lock_wait = ledger.LedgerLockDeadline(time.monotonic() + max(0, deadline - self.clock()), pause_s)
        while True:
            try:
                if unsent_launch_path is not None:
                    with suppress(FileNotFoundError):
                        launch = read(unsent_launch_path)
                        if 'arguments' in launch or 'instance' in launch:
                            return False
                can_close = (self.clock() < deadline if unsent_launch_path is None
                             else self.can_close_unsent_booking(deadline))
                if not can_close:
                    return False
                self.book.resolve_gate(attempt, outcome, expected_owner=owner, cleanup=cleanup, observation=observation,
                    instance_not_found=instance_not_found,
                    unsent_client_token=unsent_client_token if unsent_launch_path is not None else None,
                    lock_wait=lock_wait, settings_path=self.settings_path)
                return True
            except (ledger.GateCleanupSuperseded, ledger.GateCleanupInProgress):
                if unsent_launch_path is not None:
                    return False
                raise
            except ledger.LedgerLockBusy:
                return False
            except ledger.SpendingInputsChanged:
                remaining = deadline - self.clock()
                if remaining <= 0:
                    return False
                self.pause(min(pause_s, remaining))
                if self.clock() >= deadline:
                    return False

    def settle_unlaunched(self, folder: Path, request: dict[str, object],
                          owner: ledger.GateWorkerOwner | ledger.GateOwnerUnknown, *, client_token: str = '') -> None:
        """Preserve the original decline if the booking cannot close."""
        try:
            _ = self.settle_gate(ledger.text(request, 'attempt'), ledger.GateAbsent(int(self.clock())),
                owner, ledger.instant(request, 'expires'), unsent_launch_path=folder / 'launch.json',
                unsent_client_token=client_token)
        except (OSError, ValueError, KeyError, TypeError) as error:
            print('Gate settlement remains pending. ' + str(error), file=sys.stderr)

    def cleanup_timeout(self, operation: Literal['terminate-instances', 'describe-instances'],
                        deadline: float) -> float | Literal['deadline reached']:
        values = settings()
        remaining = deadline - self.clock()
        if remaining <= 0 or (operation == 'describe-instances' and remaining < values.number('result_poll_s')):
            return 'deadline reached'
        return min(values.number('api_timeout_s'), remaining)

    def cleanup_call(self, region: str, operation: Literal['terminate-instances', 'describe-instances'],
                     *arguments: str, deadline: float) -> dict[str, object] | Literal['deadline reached']:
        api = self.regional_api(region)
        timeout = self.cleanup_timeout(operation, deadline)
        if timeout == 'deadline reached':
            return 'deadline reached'
        return api.call(operation, *arguments, timeout_s=timeout)

    def report_unconfirmed_termination(self, region: str, states: set[ledger.InstanceState]) -> None:
        timeout = settings().number('termination_timeout_s')
        print(f'gate cleanup: termination not confirmed in {timeout:g} s in {region}; '
              + f'last state: {", ".join(sorted(states))}', file=sys.stderr)

    def confirmed_ends(self, region: str, operation: Literal['terminate-instances', 'describe-instances'],
                       instances: Sequence[str], deadline: float,
                       observations: dict[str, ledger.GateRuntimeObservation]) -> set[str]:
        try:
            reply = self.cleanup_call(region, operation, '--instance-ids', *instances, deadline=deadline)
            if reply == 'deadline reached':
                return set()
            at = int(self.clock())
            if operation == 'terminate-instances':
                observations.update(termination_observations(reply, at))
                return set()
            ended: set[str] = set()
            for group in ledger.rows(reply, 'Reservations'):
                for row in ledger.rows(group, 'Instances'):
                    instance = ledger.text(row, 'InstanceId')
                    observed = runtime_observation(row, at)
                    if instance in instances and observed is not None:
                        observations[instance] = observed
                        if observed.state == 'terminated':
                            ended.add(instance)
            return ended
        except (AwsUnavailable, OSError, ValueError, KeyError, TypeError, subprocess.SubprocessError) as error:
            if isinstance(error, AwsUnavailable) and instance_not_found(error):
                if len(instances) == 1:
                    return set(instances)
                # A batch refusal does not identify the absent instances.
                return {ended for instance in instances for ended in self.confirmed_ends(
                    region, operation, (instance,), deadline, observations)}
            print(cleanup_error_message(operation, error), file=sys.stderr)
        return set()

    def record_ends(self, boxes: Sequence[GateTermination], region: str, ended: set[str],
                    observations: dict[str, ledger.GateRuntimeObservation], deadline: float) -> GateTerminationProgress:
        pending: list[GateTermination] = []
        skipped = False
        for box in boxes:
            if box.targets.region != region:
                pending.append(box)
                continue
            primary = box.targets.instances[0]
            observation = observations.get(primary) if len(box.targets.instances) == 1 else None
            if observation is not None:
                self.record_spot_pause(box.attempt, box.owner, observation.reason_code)
            if ended.issuperset(box.targets.instances):
                try:
                    settled = self.settle_gate(box.attempt, ledger.GateTerminated(int(self.clock()), primary),
                        box.owner, deadline, cleanup=box.targets, observation=observation,
                        instance_not_found=len(box.targets.instances) == 1 and
                        (observation is None or observation.state != 'terminated'))
                    if not settled:
                        print('gate cleanup: termination is confirmed. Gate settlement remains pending.', file=sys.stderr)
                        skipped = True
                    continue
                except ledger.GateCleanupSuperseded as error:
                    print('gate cleanup: ' + str(error), file=sys.stderr)
                    skipped = True
                    continue
                except (OSError, ValueError, KeyError, TypeError) as error:
                    print('paired cleanup: ' + str(error), file=sys.stderr)
            pending.append(box)
        return GateTerminationProgress(pending, skipped)

    def record_cleanup_observations(self, boxes: Sequence[GateTermination], region: str,
                                    observations: dict[str, ledger.GateRuntimeObservation]) -> None:
        for box in boxes:
            if box.targets.region == region and len(box.targets.instances) == 1:
                instance, = box.targets.instances
                if observed := observations.get(instance):
                    record_gate_runtime(self.book, box.attempt, instance, observed)

    def request_terminations(self, boxes: Sequence[GateTermination], deadline: float) -> GateTerminationProgress:
        """Save the cleanup state before requesting termination."""
        pending: list[GateTermination] = []
        skipped = False
        for region in dict.fromkeys(box.targets.region for box in boxes):
            current: list[GateTermination] = []
            superseded: list[str] = []
            try:
                with self.book.gate_cleanup_transaction() as transaction:
                    for box in boxes:
                        if box.targets.region != region:
                            continue
                        try:
                            cleanup = transaction.mark(box.attempt, box.owner, box.targets,
                                                       observation=box.observation)
                        except ledger.GateCleanupSuperseded as error:
                            superseded.append(str(error))
                        else:
                            if isinstance(cleanup, ledger.GateCleanupPending):
                                current.append(box)
            except (OSError, ValueError, KeyError, TypeError) as error:
                print('gate cleanup: ' + str(error), file=sys.stderr)
                skipped = True
                continue
            for reason in superseded:
                print('gate cleanup: ' + reason, file=sys.stderr)
                skipped = True
            if not current:
                continue
            for box in current:
                if box.observation is not None:
                    self.record_spot_pause(box.attempt, box.owner, box.observation.reason_code)
            instances = tuple(dict.fromkeys(instance for box in current for instance in box.targets.instances))
            observations: dict[str, ledger.GateRuntimeObservation] = {}
            ended = self.confirmed_ends(region, 'terminate-instances', instances, deadline, observations)
            self.record_cleanup_observations(current, region, observations)
            progress = self.record_ends(current, region, ended, observations, deadline)
            pending.extend(progress.pending)
            skipped = skipped or progress.skipped
        return GateTerminationProgress(pending, skipped)

    def confirm_terminations(self, boxes: Sequence[GateTermination], deadline: float) -> bool:
        """Record confirmed terminations under one shared deadline."""
        values = settings()
        poll_seconds = values.number('result_poll_s')
        confirmed: dict[str, set[str]] = {box.targets.region: set() for box in boxes}
        observations: dict[str, dict[str, ledger.GateRuntimeObservation]] = {region: {} for region in confirmed}
        pending = list(boxes)
        skipped = False
        while pending and deadline - self.clock() >= poll_seconds:
            for region, known in confirmed.items():
                instances = tuple(dict.fromkeys(instance for box in pending if box.targets.region == region
                                                for instance in box.targets.instances if instance not in known))
                if instances:
                    known.update(self.confirmed_ends(region, 'describe-instances', instances, deadline, observations[region]))
                progress = self.record_ends(pending, region, known, observations[region], deadline)
                pending = progress.pending
                self.record_cleanup_observations(pending, region, observations[region])
                skipped = skipped or progress.skipped
            if pending:
                remaining = deadline - self.clock()
                if remaining < poll_seconds:
                    break
                self.pause(poll_seconds)
        for region in dict.fromkeys(box.targets.region for box in pending):
            last_states: set[ledger.InstanceState] = {
                observations[region][instance].state if instance in observations[region] else 'unknown'
                for box in pending if box.targets.region == region for instance in box.targets.instances}
            self.report_unconfirmed_termination(region, last_states)
        return not pending and not skipped

    def cleanup_due(self, reservation: ledger.GateReservation) -> bool:
        return cleanup_due(reservation, int(self.clock()))

    def start_reconcile(self) -> None:
        """Hand due cleanups to the reconcile service, so a launch does not wait for an old box to end (List 781).

        A failed service start cleans up in this process, as before.
        """
        now = int(self.clock())
        if not any(cleanup_due(row, now) for row in self.book.read_open_gate_evidence().gate_reservations):
            return
        try:
            start_reconcile_service(reconcile_command(self.book.directory, start_only=True, account=self.settings_path),
                                    settings().number('api_timeout_s'), existing_unit='cloud-gate-reconcile')
        except (OSError, ValueError, subprocess.SubprocessError) as error:
            print('The cloud gate reconcile did not start: ' + ' '.join(str(error).split()), file=sys.stderr, flush=True)
            self.reconcile()

    def reconcile(self) -> None:
        """Clean expired or dead attempts while preserving live workers."""
        attempts: list[GateCleanupAttempt] = []
        for reservation in self.book.read_open_gate_evidence().gate_reservations:
            if not self.cleanup_due(reservation):
                continue
            launch: dict[str, object] = {}
            checked = False
            if (isinstance(reservation.cleanup, ledger.GateCleanupNotStarted)
                    and isinstance(reservation.owner, ledger.GateWorkerOwner)):
                folder = Path(reservation.owner.folder)
                launch_path = folder / 'launch.json'
                try:
                    with suppress(FileNotFoundError):
                        launch = read(launch_path)
                    checked = (folder / 'request.json').exists()
                except (OSError, ValueError, RecursionError) as error:
                    detail = ' '.join(str(error).split())
                    print(f'Gate cleanup could not read {launch_path}: {detail}', file=sys.stderr)
                    continue
            attempts.append(GateCleanupAttempt(reservation, launch, checked))
        _ = cleanup_attempts(attempts, self)

    def record_spot_pause(self, attempt: str, owner: ledger.GateWorkerOwner | ledger.GateOwnerUnknown,
                          code: str) -> None:
        """Record an EC2 Spot stop using the saved launch placement."""
        if code not in SPOT_INTERRUPTION_CODES or not isinstance(owner, ledger.GateWorkerOwner):
            return
        try:
            folder = Path(owner.folder)
            request = read(folder / 'request.json')
            if request.get('attempt') != attempt:
                raise ValueError('The saved request names a different attempt')
            launch = read(folder / 'launch.json')
            size = ledger.text(ledger.mapping(launch.get('arguments')), 'InstanceType')
            mode = CPU_TRIAL_MODE if CPU_TRIAL_OFFER_RATE in launch else ledger.text(request, 'mode')
            row: dict[str, object] = {'time': self.clock(), 'attempt': attempt, 'instance_type': size,
                'vcpus': ledger.gate_vcpus(size) or CPU_TRIAL_VCPUS.get(size, 0), 'mode': mode,
                'region': ledger.text(launch, 'region'), 'availability_zone': ledger.text(launch, 'zone'),
                'result': run_cost.SPOT_INTERRUPTED_RESULT, 'error_code': code, 'reason': code,
                **saved_pin(request).fields()}
            if readings := saved_spot_price_reads(launch):
                row['spot_price_reads'] = readings
            self.append_launch_event(request, row)
        except (OSError, ValueError, KeyError, TypeError, RecursionError) as error:
            with suppress(OSError):
                print(f'Cloud gate could not record the Spot pause for {attempt}: {error}', file=sys.stderr, flush=True)

    def append_launch_event(self, request: dict[str, object], row: dict[str, object]) -> None:
        if isinstance(self._cli_timing, _GateAttemptCliTimings) and self._cli_timing.attempt == request.get('attempt'):
            self._cli_timing.append(row)
        else:
            append_launch(self.book.directory, row, gate_job=_saved_gate_job(request))

    def record_launch(self, request: dict[str, object], size: str, zone: str,
                      result: Literal['launched', 'refused', 'finished', 'expired'],
                      reason: str = '', *, gate_s: float = 0, launch: dict[str, object] | None = None,
                      launched_at: float | None = None) -> None:
        error_code = launch_error_code(reason)
        now = self.clock()
        row: dict[str, object] = {'time': now, 'attempt': request['attempt'], 'instance_type': size,
            'vcpus': self.size_vcpus, 'result': result,
            'mode': CPU_TRIAL_MODE if self.cpu_trial_type else str(request['mode']), 'region': self.box_region,
            **saved_pin(request).fields()}
        if result != 'finished' and self.price_read_evidence:
            row['spot_price_reads'] = self.price_read_evidence
        if result == 'finished':
            row['gate_s'] = gate_s
        else:
            row.update({'availability_zone': zone, 'error_code': error_code, 'reason': reason})
        if launch is not None:
            row.update({key: launch[key] for key in ('cheapest_zone', 'skipped_capacity_pauses') if key in launch})
        if launched_at is not None:
            row['launched_at'] = launched_at
        self.append_launch_event(request, row)
        if result == 'refused':
            if error_code in run_cost.QUOTA_REFUSALS and not self.cpu_trial_type:
                pool = ledger.SpotQuotaPool(self.box_region, ledger.spot_quota_class(size))
                try:
                    with self._cli_timing.cost_ledger_step('record_gate_quota_refusal'):
                        self.book.record_gate_quota_refusal(pool, now)
                except (OSError, ledger.LedgerUnavailable) as error:
                    print(f'Cloud gate could not record quota use in {self.box_region}: {error}', file=sys.stderr)
            print(f'Cloud gate refused: {size} in {zone}: {error_code}', flush=True)

    def live_spot_prices(self, variants: Sequence[GateLaunchVariant]) -> tuple[RegionalLiveSpotRead, ...]:
        """Read deployed regions concurrently under one launch deadline."""
        if not variants:
            return ()
        values = settings()
        sizes = tuple(dict.fromkeys(row.instance_type for row in variants))
        regions = tuple(dict.fromkeys(row.region for row in variants))
        deployed = {(row.region, row.instance_type, row.zone) for row in variants}
        started = time.monotonic()
        deadline = started + values.number('spot_price_live_read_timeout_s')
        read_at = int(self.clock())
        call_started: dict[str, float] = {}
        api = self.api

        def fetch(region: str) -> RegionalLiveSpotRead:
            begin = time.monotonic()
            call_started[region] = begin
            try:
                remaining = deadline - begin
                if remaining <= 0:
                    return RegionalLiveSpotRead(region, 0, False)
                reply = api.in_region(region).call('describe-spot-price-history', '--instance-types', *sizes,
                    '--product-descriptions', 'Linux/UNIX', '--start-time', datetime.fromtimestamp(read_at, UTC).isoformat(),
                    '--no-paginate', '--max-results', '1000', timeout_s=min(api.timeout_s, remaining))
                prices = tuple(row for row in ledger.regional_spot_prices(region, reply, sizes, read_at)
                               if (row.region, row.instance_type, row.zone) in deployed)
                ended = time.monotonic()
                used = bool(prices) and ended <= deadline
                return RegionalLiveSpotRead(region, ended - begin, used, prices if used else ())
            except (AwsUnavailable, OSError, ValueError, KeyError, TypeError, ArithmeticError,
                    subprocess.SubprocessError):
                return RegionalLiveSpotRead(region, time.monotonic() - begin, False)

        pool = ThreadPoolExecutor(max_workers=len(regions))
        try:
            pending = {region: pool.submit(fetch, region) for region in regions}
            done, _ = wait(pending.values(), timeout=max(0, deadline - time.monotonic()))
            ended = time.monotonic()
            return tuple(future.result() if future in done else
                         RegionalLiveSpotRead(region, ended - call_started.get(region, started), False)
                         for region, future in pending.items())
        finally:
            pool.shutdown(wait=False, cancel_futures=True)

    def rank_variants(self, variants: Sequence[GateLaunchVariant], mode: str,
                      live_prices: Sequence[ledger.RegionalSpotPrice] = (), *,
                      outside_daily_limit: bool = False,
                      request_expiry: int | None = None,
                      gate_job: StepJob | GateJobNotRecorded = GATE_JOB_NOT_RECORDED,
                      live_policy: SpotPolicy | None = None,
                      deferred_spot_variants: list[GateLaunchVariant] | None = None,
                      launch_placements: dict[GateLaunchVariant, dict[str, object]] | None = None,
                      dropped_offers: dict[tuple[str, str, str], dict[str, object]] | None = None) -> list[GateLaunchVariant]:
        """Prefer available capacity, then a type with few runs, then the lowest Spot USD per hour, then the type order.

        Live offers use the configured price cap. Other full runs prefer types with too few finished full runs.
        Named runs and runs outside the daily limit keep the price order.
        Skip variants with a latest expiry or a median box time above max_gate_minutes."""
        values = settings()
        types = default_gate_types(values)
        def type_rank(variant: GateLaunchVariant) -> int:
            return types.index(variant.instance_type) if variant.instance_type in types else len(types)
        policy = conf.read(self.settings_path)
        max_age = policy.whole('price_max_age_seconds')
        quota_pause_seconds = values.whole('capacity_pause.maximum_seconds')
        with self._cli_timing.step('read_launch_history'):
            reader = ledger.GateSpendingReader(self.book.directory)
            journal = (reader.read_launch_history() if request_expiry is None else
                       reader.read_ranking_launch_history(request_expiry, self.clock))
        now = self.clock()
        history = run_cost.read_gate_timing(journal, now, policy)
        placement_history = run_cost.read_placement_run_history(journal, now, values, policy, self.api.region)
        pauses = placement_history.capacity_pauses
        cap = values.whole('max_gate_minutes')
        eligibility = run_cost.gate_variant_eligibility(variants, history.evidence, mode, max_gate_minutes=cap)
        if deferred_spot_variants is not None:
            deferred_spot_variants.extend(variant for variant in eligibility.variants
                if (variant.region, variant.zone) in placement_history.interrupted_zones)
        for size, region in sorted(eligibility.expired_types):
            print(f'Cloud gate skips {size} in {region}: its latest run expired without a final result.', flush=True)
        for (size, region), box in sorted(eligibility.slow_box_seconds.items()):
            print(f'Cloud gate skips {size} in {region}: its median gate time {run_cost.median_run_time([box])} '
                  + f'is above max_gate_minutes={cap}.', flush=True)
        try:
            snapshot = self.book.read_open_gate_evidence()
        except ledger.LedgerUnavailable:
            snapshot = ledger.LedgerEvidence()
        quotas = gate_quota_capacity(self.book.directory, snapshot, now,
                                     max_age=max_age, pause_seconds=quota_pause_seconds)
        if live_policy is not None:
            live = {(row.region, row.instance_type, row.zone): row.usd_per_hour for row in live_prices}
            prices = run_cost.deployed_gate_prices(variants, live)
            ranked = rank_live_gate_offers(variants, prices, live_policy, eligibility, placement_history, quotas, values,
                                           launch_placements=launch_placements, dropped_offers=dropped_offers)
            for variant in ranked:
                if (variant.region, variant.instance_type, variant.zone) in pauses:
                    print(f'Cloud gate tries {variant.instance_type} in {variant.zone} last during the capacity pause.',
                          flush=True)
            return ranked
        eligible = [variant for variant in eligibility.variants
                    if (variant.region, variant.zone) not in placement_history.interrupted_zones]
        full_run = run_cost.is_full_gate_step(gate_job.step) if isinstance(gate_job, StepJob) else mode == 'gate'
        min_runs = values.whole('min_runs_per_instance_type') if full_run and not outside_daily_limit else 0
        type_runs = history.full_runs_by_type
        def capacity_order(variant: GateLaunchVariant) -> tuple[bool, bool, bool, bool]:
            key = (variant.region, variant.instance_type, variant.zone)
            fit = quotas.fit(variant)
            return fit.recently_refused, fit.full, key in pauses, type_runs[variant.instance_type] >= min_runs
        zone_prices = run_cost.current_zone_prices(self.book.directory, now, max_age)
        zone_prices.update({(row.region, row.instance_type, row.zone): row.usd_per_hour for row in live_prices})
        prices = run_cost.deployed_gate_prices(eligible, zone_prices)
        # The lowest Spot USD per hour wins; a full or refused region falls to the next cheapest.
        def order(item: tuple[int, GateLaunchVariant]) -> tuple[tuple[bool, bool, bool, bool], bool, Decimal, int, int]:
            position, variant = item
            price = prices.get(variant)
            return capacity_order(variant), price is None, price or Decimal(0), type_rank(variant), position
        ranked = ([variant for _, variant in sorted(enumerate(eligible), key=order)] if prices
                  else sorted(eligible, key=capacity_order))
        if ranked and type_runs[first := ranked[0].instance_type] < min_runs:
            print(f'Cloud gate places this run on {first}: it has {type_runs[first]} finished test all runs '
                  + f'in run_cost_days; min_runs_per_instance_type={min_runs}.', flush=True)
        return ranked

    def launch_switch(self, request: dict[str, object]) -> AwsOn | CloudDeclined:
        """Read the live switches before a worker sends a launch."""
        if request.get('task') == 'paired':
            return AwsOn()
        if isinstance(self.dispatch, gate_dispatch.GateDispatchRecord):
            from scripts.build_targets.gate_targets import configured_scaler_gate

            binding = self.dispatch.binding
            try:
                candidate = configured_scaler_gate(conf.read(binding.registry), binding.claim.target)
            except conf.Unusable as error:
                return CloudDeclined(str(error))
            if not isinstance(candidate.eligibility, placement.AllowedHost):
                # A target switched off in the registry closes AWS for the run, as the main switch does.
                return CloudDeclined(f'The AWS scaler is {candidate.eligibility.reason}', 'aws_closed')
            # The candidate read the switch and the lane in the queue's registry.
            return AwsOn()
        switch = cloud_gate_launch_switch()
        return switch if isinstance(switch, AwsOn) else CloudDeclined(cloud_gate_off_reason(switch), 'aws_closed')

    def _launch_access(self, request: dict[str, object], deployment: dict[str, object]) -> AbstractContextManager[None]:
        if request.get('source_form') == gate_source.SOURCE_FORM:
            return gate_source.source_write_access(self.book.directory, ledger.text(deployment, 'deployment_id'))
        return nullcontext()

    def _recover_launch(self, path: Path, launch: dict[str, object], request: dict[str, object]) -> str:
        """Find the box without sending a new launch request."""
        arguments = ledger.mapping(launch['arguments'])
        token = ledger.text(arguments, 'ClientToken')
        size = ledger.text(arguments, 'InstanceType')
        attempt = ledger.text(request, 'attempt')
        with self._cli_timing.cost_ledger_step('gate_region'):
            self.book.gate_region(attempt, self.box_region)
        reply = self.regional_api(self.box_region).call('describe-instances', '--filters', 'Name=client-token,Values=' + token)
        instances = [instance for group in ledger.rows(reply, 'Reservations')
                     for instance in ledger.rows(group, 'Instances')]
        if len(instances) != 1:
            expired = self.clock() >= ledger.instant(request, 'expires')
            raise AwsUnavailable('The expired launch remains unconfirmed' if expired else 'The launch remains unconfirmed')
        instance = ledger.text(instances[0], 'InstanceId')
        self.size_vcpus = ledger.gate_vcpus(size)
        self.price_read_evidence = ledger.rows(launch, 'spot_price_reads') if 'spot_price_reads' in launch else ()
        launch_time = instances[0].get('LaunchTime')
        self.record_launch(request, size, self.box_zone, 'launched', launch=launch, launched_at=launch_epoch(launch_time))
        save_launched_instance(path, launch, instance, launch_time)
        self.book.resolve_gate(attempt, ledger.GateRunning(instance), instance_type=size)
        if observation := runtime_observation(instances[0], int(self.clock())):
            record_gate_runtime(self.book, attempt, instance, observation)
        return instance

    def launch(self, folder: Path, request: dict[str, object], deployment: dict[str, object]) -> str | CloudDeclined:
        attempt = ledger.text(request, 'attempt')
        mode = ledger.text(request, 'mode')
        booking = self.book.require_gate_launchable(attempt)
        expires = ledger.instant(request, 'expires')
        path = folder / 'launch.json'
        resuming = path.exists()
        launch: dict[str, object] = read(path) if resuming else {}
        self.price_read_evidence = saved_spot_price_reads(launch)
        self.dropped_offer_evidence = saved_dropped_offers(launch)
        if 'arguments' in launch:
            arguments = ledger.mapping(launch['arguments'])
            # Keep the marker the dispatch journal uses. Remove user data from old records.
            metadata = {key: arguments[key] for key in ('ClientToken', 'InstanceType') if key in arguments}
            if arguments != metadata:
                launch['arguments'] = metadata
                save(path, launch)
        if launch.get('instance') or 'arguments' in launch:
            self.box_region = str(launch.get('region', self.api.region))
            self.box_zone = str(launch.get('zone', ''))
            return ledger.text(launch, 'instance') if launch.get('instance') else self._recover_launch(path, launch, request)
        private_source = request.get('source_form') == gate_source.SOURCE_FORM
        pin = saved_pin(request)
        values = settings()
        def decline_without_launch(decline: CloudDeclined) -> CloudDeclined:
            self.settle_unlaunched(folder, request, booking.owner)
            return decline

        if refusal := pin.off_box_refusal(values):
            return decline_without_launch(CloudDeclined(refusal, 'aws_closed'))
        paired = request.get('task') == 'paired'
        if self.cpu_trial_type:
            offer_policy = cpu_trial_policy(values, self.cpu_trial_type)
            offer_policy = replace(offer_policy, cap=min(offer_policy.cap, booking.usd_per_hour))
        else:
            offer_policy = trial_spot_policy(values) if paired else gate_spot_policy(values)
        sizes = offer_policy.types
        if paired:
            deployment = {**deployment, 'instance_types': deployment.get('gpu_instance_types', [])}
        deployed = run_cost.deployed_gate_variants(deployment, sizes)
        if 'instance_types' in deployment:
            if deployed.unsupported_types:
                print(f'Cloud gate skips {" ".join(deployed.unsupported_types)}: the stack does not allow it. Run deploy.py up.',
                      flush=True)
            if len(deployed.unsupported_types) == len(sizes) and not resuming:
                return decline_without_launch(CloudDeclined(
                    'The stack allows no configured gate type; run deploy.py up', 'aws_closed'))
        allowed = cpu_trial_variants(deployment, self.cpu_trial_type) if self.cpu_trial_type else deployed.variants
        variants: Sequence[GateLaunchVariant] = tuple(variant for variant in allowed if pin.admits(variant))
        if not variants and not resuming:
            return decline_without_launch(CloudDeclined(f'No deployed gate subnet matches {pin.words()}', 'aws_closed'))
        if not resuming and 'retry_launch' in request:
            launch = ledger.mapping(request['retry_launch'])
            self.dropped_offer_evidence = saved_dropped_offers(launch)
        if 'variants' in launch:
            variants = [GateLaunchVariant(ledger.text(row, 'region'), ledger.text(row, 'instance_type'),
                ledger.text(row, 'subnet_id'), ledger.text(row, 'zone')) for row in ledger.rows(launch, 'variants')]
        next_variant = ledger.instant(launch, 'variant') if launch else 0
        current_variants = set(allowed)
        candidates = tuple(variant for variant in variants[next_variant:] if variant in current_variants and pin.admits(variant))
        for variant in candidates:
            _ = self.dropped_offer_evidence.pop((variant.region, variant.instance_type, variant.zone), None)
        readings = self.live_spot_prices(candidates)
        self.price_read_evidence = tuple({'region': row.region, 'seconds': row.seconds, 'used': row.used}
                                         for row in readings)
        live_prices = [price for reading in readings if reading.used for price in reading.prices]
        history_mode = CPU_TRIAL_MODE if self.cpu_trial_type else mode
        deferred_spot_variants: list[GateLaunchVariant] = []
        launch_placements: dict[GateLaunchVariant, dict[str, object]] = {}
        eligible = self.rank_variants(candidates, history_mode, live_prices, request_expiry=expires,
                                      live_policy=offer_policy, deferred_spot_variants=deferred_spot_variants,
                                      launch_placements=launch_placements, dropped_offers=self.dropped_offer_evidence)
        if not eligible:
            if self.clock() >= expires:
                return decline_without_launch(CloudDeclined(GATE_REQUEST_EXPIRED_BEFORE_LAUNCH))
            return decline_without_launch(CloudDeclined(
                'No gate variant has a live Spot offer within the cap and available capacity'))
        # Preserve sent indices and keep cooled variants for the next retry.
        variants = (*variants[:next_variant], *eligible, *deferred_spot_variants)
        launch_end = next_variant + len(eligible)
        launch.update(variants=[asdict(row) for row in variants], spot_price_reads=self.price_read_evidence)
        saved_order = {key: launch[key] for key in ('variants', 'spot_price_reads', 'unauthorized_types') if key in launch}

        def launch_order(offset: int) -> dict[str, object]:
            return {**saved_order, 'variant': offset, 'dropped_offers': list(self.dropped_offer_evidence.values())}

        launch.update(launch_order(next_variant))
        save(path, launch)
        unauthorized = list(cast(list[str], launch.get('unauthorized_types', [])))
        regional_rows = {ledger.text(row, 'region'): row for row in ledger.rows(deployment, 'regions')}
        offer_prices = {(row.region, row.instance_type, row.zone): row.usd_per_hour for row in live_prices}
        unreachable: set[str] = set()
        refused_pools = {
            ledger.SpotQuotaPool(ledger.text(row, 'region'), ledger.spot_quota_class(ledger.text(row, 'instance_type')))
            for row in (ledger.GateSpendingReader(self.book.directory).read_launch_history().records if resuming else ())
            if row.get('attempt') == attempt and row.get('result') == 'refused'
            and row.get('error_code') in run_cost.QUOTA_REFUSALS
        }
        fresh_assignment = request.get('placement_claim') is not None

        @cache
        def startup_seconds() -> float | GateStartupUnmeasured:
            window = conf.read(self.settings_path).whole('run_cost_days') * 86400
            return gate_startup_seconds(self.book.directory, self.clock(), window)

        @cache
        def history_limit(vcpus: int) -> gate_record.GateTimeLimit | gate_record.NoGateTimeLimit:
            if request.get('task') == 'paired':
                return gate_record.NoGateTimeLimit('paired trial')
            if mode == gate.SuiteMode.EVIDENCE.value:
                return gate_record.NoGateTimeLimit('evidence run')
            if request.get('named_modules') is True:
                return gate_record.NoGateTimeLimit('named modules')
            targeted = (request.get('deadline_part') is True
                        or mode == gate.SuiteMode.TARGETED.value and not request.get('full', False))
            return gate.read_time_limit(vcpus, cast(list[str], request['modules']), vcpus, targeted)

        def record_deadline(offers: Sequence[GateLaunchVariant]) -> None:
            for offer in offers:
                key = (offer.region, offer.instance_type, offer.zone)
                _ = self.dropped_offer_evidence.setdefault(key, {'region': offer.region,
                    'instance_type': offer.instance_type, 'zone': offer.zone, 'reason': 'launch_deadline'})

        modules = cast(list[str], request.get('modules', []))
        can_split = (mode != gate.SuiteMode.EVIDENCE.value and len(modules) > 1
                     and not request.get('deadline_part') and not request.get('retry_launch'))
        slow_history = cache(partial(slow_module_seconds, modules))
        prepared_token = ''

        def place(estimate_factor: float) -> str | CloudDeclined | None:
            nonlocal prepared_token
            with_headroom = estimate_factor > 1.0
            fallback_variants: list[tuple[int, bool]] = []
            split: CloudSplitRequired | None = None

            def defer_launch(offset: int, vcpus: int, times: dict[str, float], reserve_s: float,
                             split: CloudSplitRequired | None, *, use_history_only: bool,
                             has_slow_estimate: bool) -> CloudSplitRequired | None:
                if use_history_only:
                    return split
                if can_split and times and split is None:
                    parts = balance_module_times(times)
                    part_budget = values.whole('lifetime_minutes') * 60 - reserve_s
                    if all(module_run_estimate([times[module] for module in part], vcpus, estimate_factor) <= part_budget
                           for part in parts):
                        split = CloudSplitRequired(parts=parts)
                if has_slow_estimate and not with_headroom:
                    fallback_variants.append((offset, True))
                return split

            skipped_for_time = False
            offer_refused = False
            fallback_logged = False
            launch_refusal: CloudDeclined | None = None
            ranked_variants = ((choice, False) for choice in range(next_variant, launch_end))
            for offset, use_history_only in chain(ranked_variants, fallback_variants):
                if use_history_only and split is not None:
                    break
                if launch_refusal is not None and not use_history_only:
                    continue
                earlier_call_may_have_launched = False
                variant = variants[offset]
                pool = ledger.SpotQuotaPool(variant.region, ledger.spot_quota_class(variant.instance_type))
                offer_key = (variant.region, variant.instance_type, variant.zone)
                offer: dict[str, object] = {'region': variant.region, 'instance_type': variant.instance_type,
                                            'zone': variant.zone}
                if variant.instance_type in unauthorized:
                    self.dropped_offer_evidence[offer_key] = {**offer, 'reason': 'UnauthorizedOperation'}
                    continue
                if variant.region in unreachable:
                    self.dropped_offer_evidence[offer_key] = {**offer, 'reason': 'endpoint_unreachable'}
                    continue
                if pool in refused_pools:
                    self.dropped_offer_evidence[offer_key] = {**offer, 'reason': 'quota'}
                    continue
                _ = self.dropped_offer_evidence.pop(offer_key, None)
                regional = regional_rows[variant.region]
                cpu_image = (regional.get('cpu_image') if not paired
                             and deployment.get('cpu_gate_packages') == list(values.words('packages')) else None)
                size = variant.instance_type
                subnet = {'id': variant.subnet_id, 'zone': variant.zone}
                self.box_region = ledger.text(regional, 'region')
                zone = variant.zone
                tools: tuple[str, ...] = ()
                if private_source and not cpu_image:
                    source = gate_source.deployment_source(deployment)
                    if not isinstance(source, gate_source.CurrentFilesSource):
                        raise gate_source.GateToolsUnavailable('GateToolsUnavailable: the saved deployment has no gate tool paths')
                    tools = source.tool_paths
                lifetime = max(1, (ledger.instant(request, 'expires') - int(self.clock()) + 59) // 60)
                prefix = 'artifacts/' + ledger.text(request, 'attempt')
                links = {key: ledger.text(request, key) for key in ('attempt', 'commit', 'tree', 'mode', 'origin')}
                vcpus = ledger.gate_vcpus(size, values) or CPU_TRIAL_VCPUS.get(size, 0)
                if self.clock() >= expires:
                    skipped_for_time = True
                    record_deadline(variants[offset:launch_end] if not use_history_only else (variant,))
                    break
                if use_history_only and not fallback_logged:
                    print('The slow-box estimate exceeds the launch budget. Use the previous admission check.', flush=True)
                    fallback_logged = True
                budget = history_limit(vcpus)
                use_slow_history = not (use_history_only or paired or request.get('named_modules') is True)
                slow = slow_history(vcpus) if use_slow_history and self.clock() < expires else {}
                if self.clock() >= expires:
                    skipped_for_time = True
                    record_deadline(variants[offset:launch_end] if not use_history_only else (variant,))
                    break
                seconds = budget.seconds if isinstance(budget, gate_record.GateTimeLimit) else 0.0
                latest_launch = float('inf')
                factor = 0.0
                if isinstance(budget, gate_record.GateTimeLimit) and seconds > 0:
                    assert isinstance(budget.history_factor, float)
                    factor = budget.history_factor
                history_run_s = seconds / factor if factor else 0.0
                missing_s = min(history_run_s, history_run_s * vcpus / len(modules)) if modules else 0.0
                times = {module: slow.get(module, missing_s) for module in modules} if slow or missing_s else {}
                expected_run_s = module_run_estimate(list(times.values()), vcpus, estimate_factor) if slow else history_run_s
                reserve_s = 0.0
                if expected_run_s:
                    reserve_s = self.api.timeout_s + values.number('result_margin_s')
                    startup = startup_seconds()
                    if not isinstance(startup, GateStartupUnmeasured):
                        reserve_s += startup
                    latest_launch = expires - reserve_s - expected_run_s
                    if self.clock() > latest_launch:
                        record_deadline((variant,))
                        skipped_for_time = True
                        split = defer_launch(offset, vcpus, times, reserve_s, split,
                                             use_history_only=use_history_only, has_slow_estimate=bool(slow))
                        continue
                links['gate_time_limit_s'] = str(seconds)
                credentials = self.api.call('export-credentials', '--format', 'process', service='configure')
                signing = s3_presign.SigningKey(ledger.text(credentials, 'AccessKeyId'), ledger.text(credentials, 'SecretAccessKey'),
                    ledger.text(credentials, 'SessionToken') if 'SessionToken' in credentials else '')
                at = int(self.clock())
                def url(method: str, key: str) -> str:
                    return s3_presign.presign(method, ledger.text(deployment, 'bucket') + '.s3.' + self.api.region + '.amazonaws.com',
                        key, self.api.region, signing, datetime.fromtimestamp(at, UTC), max(1, ledger.instant(request, 'expires') - at))
                links.update(production='true', step='size', expires=str(request['expires']),
                             guest=url('GET', 'requests/' + ledger.text(request, 'attempt') + '.guest.py'),
                             request=url('GET', 'requests/' + ledger.text(request, 'attempt') + '.json'),
                             log=url('PUT', prefix + '/gate.log'), result=url('PUT', prefix + '/result.json'),
                             boot_error=url('PUT', prefix + '/boot-error.json'))
                if private_source:
                    links['source'] = url('GET', gate_source.object_key(request))
                    links['source_sha256'] = gate_source.archive_sha256(gate_source.archive_path(folder, request))
                elif request['source_key']:
                    links['source'] = url('GET', ledger.text(request, 'source_key'))
                if request.get('task') == 'paired':
                    links['paired'] = 'true'
                if cpu_image:
                    links['image_tools'] = 'true'
                if (folder / 'module_seconds.json').is_file():
                    links['module_seconds'] = url('GET', 'requests/' + ledger.text(request, 'attempt') + '.module_seconds.json')
                policy = read_settings(self.settings_path)
                tags = [{'Key': 'GateDeployment', 'Value': ledger.text(deployment, 'deployment_id')},
                        {'Key': 'Workload', 'Value': 'cloud-claude-gate'}, {'Key': 'Name', 'Value': 'cloud-claude-gate'}, {'Key': 'GateAttempt', 'Value': ledger.text(request, 'attempt')},
                        {'Key': 'ExpiresAt', 'Value': str(request['expires'])},
                        {'Key': policy.cost_explorer_tag_key, 'Value': policy.cost_explorer_tag_value}]
                client_token = ledger.text(request, 'attempt') + '-' + str(offset)
                arguments: dict[str, object] = {
                    'LaunchTemplate': {'LaunchTemplateId': regional['template'], 'Version': regional['version']},
                    'MinCount': 1, 'MaxCount': 1, 'ClientToken': client_token,
                    'InstanceType': size,
                    'InstanceMarketOptions': {'MarketType': 'spot', 'SpotOptions': {
                        'MaxPrice': str(offer_policy.cap), 'SpotInstanceType': 'one-time',
                        'InstanceInterruptionBehavior': 'terminate'}},
                    'NetworkInterfaces': [{'DeviceIndex': 0, 'SubnetId': subnet['id'],
                                           'Groups': [regional['security_group']], 'AssociatePublicIpAddress': True}],
                    'TagSpecifications': [{'ResourceType': kind, 'Tags': tags} for kind in ('instance', 'volume')],
                    'UserData': gate_box.user_data({**links, 'instance_type': size}, ledger.text(deployment, 'revision'), lifetime,
                              settings().number('log_push_s'), float(str(request['module_time_limit_s'])), tool_paths=tools)}
                if cpu_image:
                    arguments['ImageId'] = ledger.text(regional, 'cpu_image')
                elif regional.get('image'):
                    arguments['ImageId'] = ledger.text(regional, 'image')
                launch = {**launch_order(offset), 'region': self.box_region, 'zone': zone, 'gate_time_limit_s': seconds,
                          'gate_time_limit_factor': factor, 'source_commit': links['commit'], 'source_tree': links['tree'],
                          'arguments': {'ClientToken': arguments['ClientToken'], 'InstanceType': size},
                          **launch_placements[variant]}
                if self.cpu_trial_type and (price := offer_prices.get((variant.region, size, zone))) is not None:
                    launch[CPU_TRIAL_OFFER_RATE] = str(price)
                api = self.regional_api(self.box_region)
                launch_json = ''
                try:
                    for retry in range(settings().whole('launch_reply_tries')):
                        try:
                            with ExitStack() as access, ExitStack() as hold:
                                launch_booking = None
                                if retry == 0:
                                    _ = hold.enter_context(self._cli_timing.step('prepare_gate_launch'))
                                    launch_booking = hold.enter_context(
                                        self.book.gate_launch_transaction(attempt, self.box_region, self.settings_path,
                                                                          client_token=client_token))
                                    prepared_token = client_token
                                    self.size_vcpus = vcpus
                                    if not fresh_assignment and self.clock() >= expires:
                                        if not self.book.requires_gate_history():
                                            launch_booking.close_gate(attempt, int(self.clock()))
                                        hold.close()
                                        record_deadline(variants[offset:launch_end])
                                        record_lifetime_stop(request, 'launch refused')
                                        return CloudDeclined(GATE_REQUEST_EXPIRED_BEFORE_LAUNCH)
                                    launch_json = json.dumps(arguments)
                                    cloud_progress.publish(self.sidecar, cloud_progress.CloudProgress(
                                        'requesting', self.size_vcpus, 0, self.clock(), stage='launch'))
                                    self.publish_use()
                                def close_unsent_booking() -> None:
                                    if earlier_call_may_have_launched:
                                        return
                                    hold.close()
                                    access.close()
                                    self.settle_unlaunched(folder, request, booking.owner, client_token=prepared_token)
                                # The stack lock does not wait. Keep it through the AWS call.
                                _ = access.enter_context(
                                    gate_source.source_write_access(self.book.directory, ledger.text(deployment, 'deployment_id'))
                                    if cpu_image or self.cpu_trial_type else self._launch_access(request, deployment))
                                if cpu_image or self.cpu_trial_type:
                                    live = read(self.book.directory / 'gate-deployment.json')
                                    if self.cpu_trial_type and variant not in cpu_trial_variants(live, self.cpu_trial_type):
                                        close_unsent_booking()
                                        return CloudDeclined('The gate stack no longer allows the CPU trial launch', 'aws_closed')
                                    if cpu_image and not any(row.get('region') == self.box_region and row.get('cpu_image') == cpu_image
                                                             for row in ledger.rows(live, 'regions')):
                                        close_unsent_booking()
                                        return CloudDeclined('The CPU gate image changed. Submit the gate again.', 'aws_closed')
                                permission = self.launch_switch(request)
                                if isinstance(permission, CloudDeclined):
                                    close_unsent_booking()
                                    return permission
                                if launch_booking is not None:
                                    if fresh_assignment:
                                        checked_at = int(self.clock())
                                        reason = launch_booking.check_launch_booking(self.settings_path, attempt,
                                            checked_at, close_before=lambda: self.can_close_unsent_booking(expires))
                                        if reason:
                                            if checked_at >= expires:
                                                record_deadline(variants[offset:launch_end])
                                            return CloudDeclined(reason)
                                    hold.close()
                                _ = self.book.require_gate_launchable(attempt)
                                if retry == 0:
                                    if self.clock() > latest_launch:
                                        break
                                    # Save the send before calling AWS. The reply can be lost.
                                    save(path, launch)
                                sent_at = self.clock()
                                if sent_at > latest_launch:
                                    if earlier_call_may_have_launched:
                                        self.launch_unknown = offer
                                        record_lifetime_stop(request, 'launch refused')
                                        return CloudDeclined(GATE_REQUEST_EXPIRED_BEFORE_LAUNCH)
                                    break
                                try:
                                    reply = api.call('run-instances', '--cli-input-json', launch_json)
                                except subprocess.TimeoutExpired as error:
                                    raise subprocess.TimeoutExpired('ec2 run-instances', error.timeout) from None
                                except subprocess.CalledProcessError as error:
                                    raise subprocess.CalledProcessError(error.returncode, 'ec2 run-instances') from None
                                instances: tuple[dict[str, object], ...] = ()
                                try:
                                    instances = ledger.rows(reply, 'Instances')
                                finally:
                                    launch_time = instances[0].get('LaunchTime') if len(instances) == 1 else None
                                    self.record_launch(request, size, zone, 'launched', launch=launch,
                                                       launched_at=launch_epoch(launch_time))
                                if len(instances) != 1:
                                    raise AwsUnavailable('The launch reply has no unique instance')
                                instance = ledger.text(instances[0], 'InstanceId')
                                save_launched_instance(path, launch, instance, launch_time)
                                # A retry of an uncertain call can return the earlier launch.
                                self.book.resolve_gate(attempt, ledger.GateRunning(instance), instance_type=size,
                                    launch_sent_at=ledger.NO_GATE_LAUNCH_SEND
                                    if earlier_call_may_have_launched or self.cpu_trial_type else sent_at)
                                if observation := runtime_observation(instances[0], int(self.clock())):
                                    record_gate_runtime(self.book, attempt, instance, observation)
                                self.box_zone = zone
                                return instance
                        except AwsUnavailable as error:
                            offer_refused = True
                            reason = safe_launch_reason(str(error), links)
                            if not (not_sent(reason) or definite_refusal(reason) or capacity_error(reason)):
                                earlier_call_may_have_launched = True
                            self.record_launch(request, size, zone, 'refused', reason, launch=launch)
                            if not aws_down(reason) or retry + 1 == settings().whole('launch_reply_tries'):
                                raise AwsUnavailable(reason) from None
                        except subprocess.SubprocessError as error:
                            reason = safe_launch_reason(str(error), links)
                            self.record_launch(request, size, zone, 'refused', type(error).__name__ + ': ' + reason,
                                               launch=launch)
                            if reason != str(error):
                                raise subprocess.SubprocessError(reason) from None
                            raise
                    else:
                        raise AssertionError('The launch retry count must be positive')
                except AwsUnavailable as error:
                    # A later refusal cannot settle an earlier uncertain call.
                    if earlier_call_may_have_launched:
                        raise
                    reason = str(error)
                    code = launch_error_code(reason)
                    if capacity_error(reason) or definite_refusal(reason) or not_sent(reason):
                        self.dropped_offer_evidence[offer_key] = {
                            **offer, 'reason': 'endpoint_unreachable' if not_sent(reason) else code}
                    if capacity_error(reason):
                        if code in run_cost.QUOTA_REFUSALS:
                            refused_pools.add(pool)
                        save(path, launch_order(offset + 1))
                        continue
                    remaining = variants[offset + 1:launch_end] if not use_history_only else ()
                    deferred = (variants[choice] for choice, _ in fallback_variants
                                if split is None and (not use_history_only or choice > offset))
                    if not_sent(reason) and any(row.region != self.box_region for row in chain(remaining, deferred)):
                        # No box exists, so the next region can launch; this region's other variants would fail the same way.
                        print(f'Cloud gate skips {self.box_region}: {code or reason}', flush=True)
                        unreachable.add(self.box_region)
                        save(path, launch_order(offset + 1))
                        continue
                    if code == 'UnauthorizedOperation':
                        # The stack policy names its types, so another type can still launch.
                        unauthorized.append(size)
                        saved_order['unauthorized_types'] = unauthorized
                        if any(row.instance_type not in unauthorized for row in remaining):
                            save(path, launch_order(offset + 1))
                            continue
                    if not definite_refusal(reason):
                        raise
                    launch_refusal = CloudDeclined(f'{size} in {zone}: {code}', 'aws_closed')
                    save(path, launch_order(offset + 1))
                else:
                    # The time check stopped the send. Clear the launch marker before the next variant.
                    record_deadline((variant,))
                    skipped_for_time = True
                    split = defer_launch(offset, vcpus, times, reserve_s, split,
                                         use_history_only=use_history_only, has_slow_estimate=bool(slow))
                    # Keep the original cursor for a time-only second pass.
                    cursor = next_variant if with_headroom and not offer_refused else offset + 1
                    save(path, launch_order(cursor))
            if with_headroom and skipped_for_time and split is None and not offer_refused and self.clock() < expires:
                return None
            self.settle_unlaunched(folder, request, booking.owner, client_token=prepared_token)
            if launch_refusal is not None and split is None:
                return launch_refusal
            if skipped_for_time:
                record_lifetime_stop(request, 'launch refused')
                if split is not None:
                    return split
                return CloudDeclined(GATE_REQUEST_EXPIRED_BEFORE_LAUNCH)
            return CloudDeclined('Spot capacity is unavailable in every configured region')

        estimate_factor = 1.0
        if not paired and request.get('named_modules') is not True:
            percent = conf.read_or_repository('cloud_gate', missing_keys_from_repository=True).number(
                ESTIMATE_HEADROOM_PERCENT_KEY)
            estimate_factor += percent / 100
        outcome = place(estimate_factor)
        if outcome is None:
            outcome = place(1.0)
            assert outcome is not None
        return outcome

    def artifact_etags(self, bucket: str, prefix: str) -> dict[str, str]:
        listing = self.api.call('list-objects-v2', '--bucket', bucket, '--prefix', prefix,
                                '--no-paginate', service='s3api')
        return {ledger.text(row, 'Key'): ledger.text(row, 'ETag')
                for row in ledger.rows({'Contents': listing.get('Contents', [])}, 'Contents')}

    def _start(self, folder: Path, request: dict[str, object], deployment: dict[str, object], *,
               new_launch: bool, owner: ledger.GateWorkerOwner) -> str | CloudDeclined:
        with ExitStack() as stack:
            with self._cli_timing.step('launch_access'):
                _ = stack.enter_context(self._launch_access(request, deployment))
            if new_launch:
                bucket = ledger.text(deployment, 'bucket')
                attempt = ledger.text(request, 'attempt')
                guest = folder / 'guest.py'
                _ = guest.write_text(gate_box.GUEST)
                if request.get('source_form') == gate_source.SOURCE_FORM:
                    with self._cli_timing.step('launch_switch'):
                        permission = self.launch_switch(request)
                    if isinstance(permission, CloudDeclined):
                        stack.close()
                        self.settle_unlaunched(folder, request, owner)
                        return permission
                    uploads = [(gate_source.object_key(request), gate_source.archive_path(folder, request))]
                elif request['source_key']:
                    uploads = [(ledger.text(request, 'source_key'), folder / 'source.bundle')]
                else:
                    uploads = []
                uploads += [('requests/' + attempt + '.json', folder / 'request.json'),
                            ('requests/' + attempt + '.guest.py', guest)]
                with self._cli_timing.step('module_seconds'):
                    seconds = recorded_module_seconds(cast(list[str], request['modules']))
                if seconds:
                    timings = folder / 'module_seconds.json'
                    _ = timings.write_text(json.dumps(seconds, sort_keys=True))
                    uploads.append(('requests/' + attempt + '.module_seconds.json', timings))
                self.upload_all(bucket, uploads)
        return self.launch(folder, request, deployment)

    def execute(self, folder: Path, request: dict[str, object], deployment: dict[str, object], *,
                outcome_path: Path | None = None) -> dict[str, object]:
        timing = _GateAttemptCliTimings(self.book, request, self.clock)
        self.spot = request_spot_retry(request)
        self.price_read_evidence = ()
        self.dropped_offer_evidence.clear()
        self.launch_unknown = None
        api, apis = self.api, self.apis
        self._cli_timing = timing
        self.api = timing.timed_api(api)
        self.apis = {region: timing.timed_api(regional) for region, regional in apis.items()}
        try:
            with ledger_writer(self.book.directory):
                outcome = self._execute(folder, request, deployment)
                if outcome_path is not None:
                    saved = {**outcome, **timing.cost_ledger_fields()}
                    if outcome.get('status') != 'complete':
                        saved.update(spot_price_reads=self.price_read_evidence,
                                     dropped_offers=list(self.dropped_offer_evidence.values()))
                        if self.launch_unknown is not None:
                            saved['launch_unknown'] = self.launch_unknown
                    save(outcome_path, saved)
                return outcome
        finally:
            self.api, self.apis = api, apis
            self._cli_timing = _NoGateCliTiming()

    def _execute(self, folder: Path, request: dict[str, object], deployment: dict[str, object]) -> dict[str, object]:
        attempt = ledger.text(request, 'attempt')
        if request.get('task') != 'paired':
            self.kept_modules = len(kept_passes(request))
        row: dict[str, object] = {}
        interruption_code = ''
        result_seen_at: int | ledger.GateResultNotReceived = ledger.GATE_RESULT_NOT_RECEIVED
        paired = request.get('task') == 'paired'
        instance = ''
        owner = None
        try:
            expires = ledger.instant(request, 'expires')
            step = self._cli_timing.step
            if isinstance(self.dispatch, gate_dispatch.GateDispatchRecord) and not (folder / 'launch.json').exists():
                with step('launch_switch'):
                    switch = self.launch_switch(request)
                if isinstance(switch, CloudDeclined):
                    return worker_declined(switch)
            # Read the wait before any launch, so a bad value costs no box.
            unreachable_wait_s = target_config.unreachable_wait_seconds(conf.read_or_repository('build_targets'))
            with step('reconcile'):
                if isinstance(self.launch_cleanup, ServiceCleanup):
                    self.start_reconcile()
                else:
                    self.reconcile()
            with step('read_snapshot'):
                previous = self.book.read_gate_booking(attempt)
            if previous is not None and isinstance(previous.state, (ledger.GateAbsent, ledger.GateTerminated)):
                return {'status': 'fallback', 'reason': 'The saved attempt has ended'}
            claim = request.get('placement_claim')
            if isinstance(self.dispatch, gate_dispatch.GateDispatchRecord) and claim != self.dispatch.binding.claim.claim_id:
                return {'status': 'fallback', 'reason': 'The worker request names a different placement claim'}
            if claim is not None and previous is not None and previous.placement_claim != claim:
                return {'status': 'fallback', 'reason': 'The worker has no matching placement booking'}
            new_launch = not (folder / 'launch.json').exists()
            if self.cpu_trial_type and previous is None:
                return {'status': 'fallback', 'reason': 'The CPU gate trial has no cost reservation'}
            with ExitStack() as hold:
                _ = hold.enter_context(self._cli_timing.cost_ledger_step('prepare_gate_booking'))
                booking = hold.enter_context(self.book.gate_booking_transaction(self.settings_path, clock=self.clock))
                if new_launch and previous is None:
                    if not paired:
                        with step('charges'):
                            booking.saved_charges(self.settings_path)
                    values = settings()
                    offer_policy = trial_spot_policy(values) if paired else None
                    offered = ledger.gate_booking(values, attempt, int(self.clock()), ledger.instant(request, 'expires'),
                                                  policy=offer_policy)
                    with step('reserve_gate'):
                        reservation = booking.reserve_gate(self.settings_path, replace(offered, placement_claim=str(claim or ''),
                            daily_limit=daily_limit_scope(ledger.text(request, OUTSIDE_DAILY_LIMIT)) if OUTSIDE_DAILY_LIMIT in request
                            else COUNTED_IN_DAILY_LIMIT))
                    if isinstance(reservation, (ledger.GateCapReached, ledger.GateAttemptEnded)):
                        hold.close()
                        if isinstance(reservation, ledger.GateCapReached) and reservation.reason in ledger.LIMIT_REASONS:
                            with self._cli_timing.cost_ledger_step('deliver_limit_notices'):
                                self.book.deliver_limit_notices(self.settings_path, offered.at)
                        return {'status': 'fallback', 'reason': reservation.reason}
                identity = process_start(os.getpid())
                if not isinstance(identity, Started):
                    raise ValueError('The worker has no readable process identity')
                worker_owner = ledger.GateWorkerOwner(os.getpid(), identity.start, str(folder.resolve()))
                with step('gate_owner'):
                    booking.gate_owner(attempt, worker_owner, self.clock())
                owner = worker_owner
                if new_launch and claim is not None:
                    if previous is not None:
                        with step('charges'):
                            booking.saved_charges(self.settings_path)
                    with step('check_launch_booking'):
                        reason = booking.check_launch_booking(self.settings_path, attempt, int(self.clock()),
                            close_before=lambda: self.can_close_unsent_booking(expires))
                    if reason:
                        return {'status': 'fallback', 'reason': reason}
            launched = self._start(folder, request, deployment, new_launch=new_launch, owner=owner)
            if isinstance(launched, CloudDeclined):
                return worker_declined(launched)
            instance = launched
            prefix = 'artifacts/' + attempt + '/'
            log_key = prefix + 'gate.log'
            boot_error_key = prefix + 'boot-error.json'
            result_key = prefix + 'result.json'
            try:
                launch_path = folder / 'launch.json'
                launch = read(launch_path)
                arguments = ledger.mapping(launch['arguments'])
                size = ledger.text(arguments, 'InstanceType')
                self.size_vcpus = ledger.gate_vcpus(size) or CPU_TRIAL_VCPUS.get(size, 0)
                cloud_progress.publish(self.sidecar, cloud_progress.CloudProgress('requesting', self.size_vcpus, 0, self.clock(),
                    stage='launch', region=self.box_region, zone=self.box_zone))
                self.publish_use()
                limit = float(str(launch.get('gate_time_limit_s', 0)))
                if not limit and request.get('task') != 'paired':
                    print(f'Gate time limit disabled: no passing history for {self.size_vcpus} vCPUs', flush=True)
                test_deadline = float('inf')
                result_deadline = float('inf')
                ec2_outage = _PollOutage()
                s3_outage = _PollOutage()
                bucket = ledger.text(deployment, 'bucket')
                downloaded_log_etag = ''
                values = settings()
                instance_check_s = values.whole('instance_check_s')
                result_margin_s = values.number('result_margin_s')
                next_instance_check = time.monotonic()
                # The box pushes gate.log every log_push_s; no new log for unreachable_wait_s means it is unreachable.
                # A paired trial pauses the pushes while it measures, so only the EC2 state shows that it lives.
                watch_silence = request.get('task') != 'paired'
                seen_log_etag = ''
                last_answer = time.monotonic()
                expires = ledger.instant(request, 'expires')
                while True:
                    # Read the artifacts once at expiry in case the last poll missed the result.
                    expired = self.clock() >= expires
                    now = time.monotonic()
                    result_deadline_reached = now >= result_deadline
                    stop_reason = ''
                    notice_code = ''
                    silent_s = 0.0
                    ec2_error: AwsUnavailable | None = None
                    transfer_error: AwsUnavailable | subprocess.TimeoutExpired | None = None
                    if not expired and (result_deadline_reached or now >= next_instance_check):
                        next_instance_check = now + instance_check_s
                        try:
                            regional_api = self.regional_api(self.box_region)
                            reply = regional_api.call('describe-instances', '--instance-ids', instance)
                            observed, state = gate_instance(reply, instance)
                            launch_time = observed.get('LaunchTime')
                            if isinstance(launch_time, str):
                                fill_launch_time(launch_path, launch, launch_time)
                            if observation := runtime_observation(observed, int(self.clock())):
                                record_gate_runtime(self.book, attempt, instance, observation)
                                if observation.reason_code in SPOT_INTERRUPTION_CODES:
                                    interruption_code = observation.reason_code
                                    self.record_spot_pause(attempt, owner, interruption_code)
                                    stop_reason = instance_stop_reason(observed)
                            if state not in ('pending', 'running'):
                                reply = regional_api.call('describe-instances', '--instance-ids', instance)
                                stopped, _ = gate_instance(reply, instance)
                                if observation := runtime_observation(stopped, int(self.clock())):
                                    record_gate_runtime(self.book, attempt, instance, observation)
                                if not stop_reason:
                                    stop_code = instance_state_reason(stopped)
                                    if stop_code in SPOT_INTERRUPTION_CODES:
                                        interruption_code = stop_code
                                        self.record_spot_pause(attempt, owner, stop_code)
                                    stop_reason = instance_stop_reason(stopped)
                            ec2_outage.reset()
                        except subprocess.TimeoutExpired:
                            pass
                        except AwsUnavailable as error:
                            if not ec2_outage.retry_after_failure(error, self.clock()):
                                ec2_error = error
                    try:
                        etags = self.artifact_etags(bucket, prefix)
                        log_etag = etags.get(log_key, '')
                        log_changed = bool(log_etag and log_etag != downloaded_log_etag)
                        if log_etag != seen_log_etag:
                            seen_log_etag = log_etag
                            last_answer = now
                        elif watch_silence:
                            silent_s = now - last_answer
                        if (not expired and boot_error_key in etags
                                and self.download(bucket, boot_error_key, folder / 'boot-error.json')):
                            reason = ledger.text(read(folder / 'boot-error.json'), 'error')
                            if log_changed:
                                try:
                                    if self.download(bucket, log_key, folder / 'gate.log'):
                                        self.publish_log(folder)
                                except subprocess.TimeoutExpired:
                                    pass
                            return {'status': RetryableCloudFailure.BOX.value, 'reason': reason}
                        if result_key in etags and self.download(bucket, result_key, folder / RESULT_FILE):
                            received_at = self.clock()
                            try:
                                result = read(folder / RESULT_FILE)
                                validate_result(result, request, instance=instance)
                            except LogUploadFailed as error:
                                return {'status': RetryableCloudFailure.BOX.value, 'reason': str(error)}
                            except (ValueError, KeyError, TypeError) as error:
                                raise GateMachineLost(str(error)) from error
                            guest_error = not paired and result.get('verdict') == 'error'
                            if guest_error:
                                with suppress(AwsUnavailable, OSError, subprocess.SubprocessError):
                                    _ = self.download(bucket, log_key, folder / 'gate.log')
                            elif not self.download(bucket, log_key, folder / 'gate.log'):
                                raise GateMachineLost('The final log is absent')
                            if paired:
                                if any(sample['instance_type'] != arguments['InstanceType']
                                       for sample in ledger.rows(result, 'runs')):
                                    raise ValueError('The sample instance type differs from the launch')
                                # Validation names the box in each sample; the outcome reads this file.
                                save(folder / RESULT_FILE, result)
                            row = result
                            result_seen_at = int(received_at)
                            if not paired and 'result_put_started_at' in result:
                                try:
                                    save(folder / RESULT_FILE, {**result, 'result_received_at': received_at})
                                except OSError as error:
                                    with suppress(OSError):
                                        detail = ' '.join(str(error).split())
                                        print(f'Cannot save the cloud gate result receipt. {detail}',
                                              file=sys.stderr, flush=True)
                            if not guest_error:
                                self.record_launch(request, ledger.text(arguments, 'InstanceType'), '', 'finished',
                                                   gate_s=float(str(result['gate_s'])))
                                self.publish_log(folder)
                            break
                        if (not expired and result_key not in etags and log_changed
                                and self.download(bucket, log_key, folder / 'gate.log')):
                            downloaded_log_etag = log_etag
                            self.publish_log(folder)
                            if (not interruption_code and not paired
                                    and (notice_code := spot_notice_code((folder / 'gate.log').read_text()))):
                                # AWS ends the box in two minutes, so the next box starts now.
                                stop_reason = f'The box received the AWS Spot interruption notice ({notice_code})'
                            if limit and test_deadline == float('inf') and 'Runner: ' in (folder / 'gate.log').read_text():
                                test_deadline = time.monotonic() + limit
                                # The guest needs time to stop its tests and upload the final log and result.
                                result_deadline = test_deadline + result_margin_s
                                next_instance_check = min(next_instance_check, test_deadline)
                        s3_outage.reset()
                    except subprocess.TimeoutExpired as error:
                        # Time when S3 cannot be read is not silence from the box.
                        last_answer = now
                        transfer_error = error
                    except AwsUnavailable as error:
                        last_answer = now
                        if not expired and not s3_outage.retry_after_failure(error, self.clock()):
                            raise
                        transfer_error = error
                    if expired:
                        break
                    if ec2_error is not None and not interruption_code:
                        raise ec2_error
                    if stop_reason:
                        if notice_code:
                            interruption_code = notice_code
                        raise GateMachineLost(stop_reason)
                    if now < test_deadline and silent_s >= unreachable_wait_s:
                        raise GateMachineLost(f'unreachable: the box sent no log for {silent_s:.0f} seconds '
                                         + f'({target_config.UNREACHABLE_WAIT_KEY}={unreachable_wait_s})')
                    if result_deadline_reached:
                        print(f'Cloud gate attempt {attempt} stopped at the history limit.', flush=True)
                        if transfer_error is not None:
                            raise GateMachineLost('Artifact transfer failed at the gate deadline') from transfer_error
                        record_history_limit_stop(request, launch)
                        raise GateMachineLost('The gate reached its time limit without a complete result')
                    self.pause(settings().number('result_poll_s'))
                if not row:
                    print(f'Cloud gate attempt {attempt} stopped at the request lifetime.', flush=True)
                    self.record_launch(request, ledger.text(arguments, 'InstanceType'), '', run_cost.EXPIRED_RESULT,
                                       'The instance expired without a final result')
                    record_lifetime_stop(request, 'box stopped without a final result')
                    raise GateMachineLost('The instance expired without a final result')
                if limit > 0 and row.get('history_limit_stopped') is True:
                    record_history_limit_stop(request, launch)
                elif not paired and ledger.mapping(row['gate']).get('time_limit_report'):
                    record_lifetime_stop(request, 'box stopped with a final result')
            finally:
                with cancellation.defer_cleanup_signals():
                    try:
                        if row and not paired:
                            save(folder / 'outcome.json', {'status': 'complete', 'instance': instance,
                                                          'result_file': RESULT_FILE})
                    finally:
                        try:
                            self.terminate(attempt, instance, owner, result_seen_at=result_seen_at)
                        except GateTerminationUnconfirmed as error:
                            if paired:
                                raise
                            print(str(error), file=sys.stderr, flush=True)
                            alert_gate_fault(f'aws-gate-stop-{attempt}',
                                f'AWS gate {attempt}: termination of {instance} in {self.box_region} is unconfirmed.')
            return {'status': 'complete', 'instance': instance, 'result_file': RESULT_FILE}
        except ledger.GateCleanupInProgress as error:
            if not paired and row.get('verdict') == 'error':
                return {'status': 'complete', 'instance': instance, 'result_file': RESULT_FILE}
            return {'status': 'fallback', 'reason': str(error)}
        except (OSError, ValueError, KeyError, TypeError, AwsUnavailable, subprocess.SubprocessError) as error:
            if row and not paired:
                return {'status': 'complete', 'instance': instance, 'result_file': RESULT_FILE}
            if interruption_code:
                return {'status': 'interrupted', 'reason': str(error), 'interruption_code': interruption_code}
            if instance and not paired and isinstance(error, (GateMachineLost, OSError, AwsUnavailable, subprocess.SubprocessError)):
                return {'status': RetryableCloudFailure.LOST.value, 'reason': admin_secrets.redact(str(error))}
            if owner is not None:
                self.settle_unlaunched(folder, request, owner)
            return {'status': 'fallback', 'reason': str(error)}
        finally:
            if request.get('source_form') == gate_source.SOURCE_FORM and request.get('task') != 'paired':
                discard_settled_source_archive(folder, self.book, attempt)


def record_history_limit_stop(request: dict[str, object], launch: dict[str, object]) -> None:
    factor = launch.get('gate_time_limit_factor')
    if request.get('task') != 'paired' and isinstance(factor, float) and factor > 0:
        work = f"{ledger.text(request, 'mode')} {ledger.text(request, 'commit')[:12]}"
        limit_stops.record(limit_stops.ConfigLimit('gate', 'gate_time_limit_factor'), factor, work)


def outcome_result(folder: Path, outcome: dict[str, object]) -> dict[str, object]:
    """Read a complete outcome's result: its named file, or the result an older outcome holds."""
    return read(folder / RESULT_FILE) if outcome.get('result_file') == RESULT_FILE else ledger.mapping(outcome['result'])


def retry_missing_verdict(folder: Path, book: ledger.CostLedger, reason: str) -> CloudDeclined:
    """Record a lost verdict when the launch ID or the settled token identifies a box."""
    path = folder / 'launch.json'
    launch = read(path) if path.exists() else {}
    arguments = ledger.mapping(launch.get('arguments', {}))
    if launch.get('instance') or (arguments.get('ClientToken') and booking_terminated(folder, book)):
        save(folder / 'outcome.json', {'status': RetryableCloudFailure.LOST.value, 'reason': reason})
        return CloudMachineFailure(reason)
    return CloudDeclined(reason)


def _outcome_imported(folder: Path) -> bool:
    # The attempt fixes the record ID. The import can remove the result file.
    try:
        return read(folder / 'imported.json').get('id') == 'gate-' + folder.name
    except (FileNotFoundError, ValueError):
        return False


def validate_run_modules(run: gate.GateRun, request: dict[str, object]) -> None:
    """Accept each requested module once, and one type check only when the request names type_dirs."""
    tests = [job for job in run.jobs if job.kind is gate.GateJobKind.TEST_MODULE]
    checks = [job for job in run.jobs if job.kind is gate.GateJobKind.TYPE_CHECK]
    waiting_checks = sum(job.kind is gate.GateJobKind.TYPE_CHECK for job in run.unstarted_modules)
    modules = run.test_module_paths()
    if (len(tests) + len(checks) != len(run.jobs) or len(checks) + waiting_checks > (1 if request.get('type_dirs') else 0)
            or len(modules) != len(set(modules)) or set(modules) != set(cast(list[str], request['modules']))):
        raise ValueError('The result has a different module list')
    executed = {(job.kind, job.suite, job.module): (job.returncode, job.outcome) for job in run.executions}
    if any(executed.get((job.kind, job.suite, job.module)) != (job.returncode, job.outcome) for job in run.jobs):
        raise ValueError('The result lists a job without an execution that matches its status')
    if request.get('mode') == gate.SuiteMode.EVIDENCE.value:
        if run.reused_modules or run.tests_reused or isinstance(run.red_stop, GateStoppedOnRed):
            raise ValueError('The evidence run reused modules or stopped at a red module')
        if run.false_evidence:
            offered_evidence = {entry.module for entry in gate_box.requested_module_passes(request)}
            outcomes = run.module_outcomes()
            if (len({match.name for match in run.false_evidence}) != len(run.false_evidence)
                    or not set(run.false_evidence) <= offered_evidence
                    or any(outcomes.get(match.name) is not ModuleOutcome.RED for match in run.false_evidence)):
                raise ValueError('The evidence run reported a different saved pass')
    elif run.false_evidence:
        raise ValueError('Only the evidence run can report false evidence')
    if run.reused_modules:
        offered: set[gate_record.ReusedModule] = {
            gate_record.reused_module(row) for row in ledger.rows(request, 'module_passes')
        } if 'module_passes' in request else set()
        completed = {job.name for job in tests}
        if (request.get('dirty_paths') or not set(run.reused_modules) <= offered
                or any(job.kind is gate.GateJobKind.TEST_MODULE and job.name not in completed
                       for job in run.executions)):
            raise ValueError('The result changed the offered module passes')


def result_record(row: dict[str, object], run: gate.GateRun) -> dict[str, object]:
    """Remove the old placeholder rows for modules that did not start."""
    record = ledger.mapping(row['record'])
    old_reply = 'deadline_waiting' not in ledger.mapping(row['gate'])
    waiting = {module.name for module in run.deadline_waiting if old_reply or module.kind is gate.GateJobKind.TYPE_CHECK}
    if not waiting:
        return record
    modules = [module for module in ledger.rows(record, 'modules')
               if not (f"{module.get('suite')}/{module.get('module')}" in waiting
                       and module.get('status') == 124 and module.get('wall_s') == 0)]
    return {**record, 'modules': modules}


def validate_result(row: dict[str, object], request: dict[str, object], *, instance: str = '') -> None:
    if request.get('task') == 'paired':
        gate_box.validate_paired_result(row, request, instance)
        return
    for key in ('attempt', 'commit', 'tree'):
        if row.get(key) != request[key]:
            raise GateMachineLost('The result differs from the current ' + key)
    if row.get('verdict') == 'error':
        _ = ledger.text(row, 'error')
        return
    if row.get('log_error'):
        raise LogUploadFailed('The final log upload failed')
    run = gate_box.decode_run(row['gate'])
    if row.get('verdict') != ('pass' if run.passed else 'fail'):
        raise ValueError('The result has no complete verdict and log')
    validate_run_modules(run, request)
    host = ledger.text(row, 'host')
    if not host or Path(host).name != host or host in ('.', '..'):
        raise ValueError('Invalid remote host')
    record = result_record(row, run)
    if (record.get('id') != 'gate-' + ledger.text(request, 'attempt') or record.get('tree') != request['tree']
            or record.get('sha') != request['commit'] or record.get('host') != row.get('host')
            or record.get('kind') != 'gate_run' or record.get('status') != int(not run.passed)):
        raise ValueError('The buildlog record differs from the result')
    if gate_box.reused_module_results(record) != run.reused_modules:
        raise ValueError('The buildlog record has different reused modules')
    no_attempt = {module.name for module in run.unstarted_modules}
    no_attempt.update(module.name for module in run.reused_modules)
    if no_attempt and any(f"{module.get('suite')}/{module.get('module')}" in no_attempt
                          for module in ledger.rows(record, 'modules')):
        raise ValueError('The buildlog record includes a module that did not run')


def _import_already_appended(marker: Path, handle: BinaryIO, destination: Path, record_id: str) -> bool:
    """Search the bytes that another import could have appended for this record."""
    try:
        saved = read(marker)
    except FileNotFoundError:
        return False
    if saved.get('id') != record_id or saved.get('destination') != str(destination):
        return False
    offset = saved.get('offset')
    if not isinstance(offset, int) or isinstance(offset, bool) or offset < 0:
        raise ValueError('The gate import marker has an invalid file offset')
    _ = handle.seek(offset)
    with open(handle.fileno(), 'rb', closefd=False) as tail:
        for line in tail:
            try:
                previous = cast(object, json.loads(line))
            except ValueError:
                continue
            if isinstance(previous, dict) and cast(dict[str, object], previous).get('id') == record_id:
                return True
    return False


def import_record(folder: Path, row: dict[str, object]) -> None:
    run = gate_box.decode_run(row['gate'])
    record = result_record(row, run)
    if record is not row['record']:
        row = {**row, 'record': record, 'gate': gate_box.encode_run(run)}
    host = ledger.text(record, 'host')
    if not host or Path(host).name != host or host in ('.', '..'):
        raise ValueError('Invalid remote host')
    at = datetime.fromisoformat(ledger.text(record, 'started_at')).timestamp()
    record_id = ledger.text(record, 'id')
    # The record keeps the box host; the file is the one AWS place.
    destination = store.host_file(store.CLOUD_GATE_PLACE, at).absolute()
    marker = folder / 'import-boundary.json'
    with store.locked_append(destination) as handle:
        # The lock repairs a partial row before it gives us the offset.
        offset = handle.tell()
        if not _import_already_appended(marker, handle, destination, record_id):
            save(marker, {'id': record_id, 'destination': str(destination), 'offset': offset})
            modules = cast(list[gate_record.ModuleRun], record['modules'])
            executions = gate_box.execution_records(run)
            if len(modules) < len(executions):
                # Restore omitted stop rows and keep the timing data from the box.
                gate_record.validate_attempts(modules, [job for job in executions if not job.stop_reason])
                restored = gate_record.module_runs(executions, gate_record.slow_test_s())
                kept = (module for module in restored if not module.get('stop_reason'))
                for module, saved in zip(kept, modules, strict=True):
                    attempt = module['attempt']
                    module.update(saved)
                    module['attempt'] = attempt
                modules = restored
                record['modules'] = modules
                record['tests_run'] = sum(module['tests_run'] for module in modules)
            gate_record.validate_attempts(modules, executions)
            if run.false_evidence:
                rejected_keys = {(match.suite, match.module): match.input_key for match in run.false_evidence}
                for module, execution in zip(modules, executions, strict=True):
                    key = rejected_keys.get((execution.suite, execution.module))
                    if key is not None and execution.status and not execution.stop_reason:
                        module['input_key'] = key
                        module['reuse_evidence'] = 'unstable'
            gate_record.keep_failure_logs(record_id, store.CLOUD_GATE_PLACE, at, modules, executions)
            store.append_locked(handle, gate_record.row_with_kept_read_sets(record, destination.parent))
    if record.get('step') == gate.SuiteMode.EVIDENCE.value:
        if run.false_evidence:
            try:
                _ = buildlog_index.update()
            except Exception as error:
                gate_record.report_not_written(error, record_name='build log index')
        report_evidence_result(run, record_id, ledger.text(record, 'sha'))
    from scripts.buildlog.record import keep_result
    imported: dict[str, object] = {'id': record_id}
    try:
        # The result leaves the checkout: a gate copy is a reused slot.
        imported['result'] = keep_result(json.dumps(row).encode(), store.CLOUD_GATE_PLACE, at, record_id)
    except OSError as error:
        gate_record.report_not_written(error)
    save(folder / 'imported.json', imported)
    if 'result' in imported:
        try:
            (folder / RESULT_FILE).unlink(missing_ok=True)
        except OSError as error:
            gate_record.report_not_written(error)


def report_evidence_result(run: gate.GateRun, record_id: str, commit: str) -> None:
    """Report invalid saved passes after the evidence run enters the build log."""
    from scripts.alerts import active, registry

    if run.false_evidence:
        first, *other = sorted(match.name for match in run.false_evidence)
        modules = f'{first} and {len(other)} more' if other else first
        message = f'The evidence run found a red with the same input key as a saved pass: {modules}.'
        detail = f'Run {record_id} tested main at {commit[:12]}.'
        try:
            recipient = duty_alert.recipient(staff.Duty.AWS_NOTICES)
            address, sent_to, text = recipient.address, str(recipient.staff_id), recipient.message(f'{message}\n{detail}')
        except (OSError, ValueError, conf.Unusable, staff.StaffRefused) as error:
            # The alert still reaches the console default owner and the alerts page.
            address = None
            try:
                sent_to = gate_fault_owner()
            except (OSError, ValueError, conf.Unusable):
                sent_to = ''
            text = f'No {staff.Duty.AWS_NOTICES} recipient ({" ".join(str(error).split())}).\n{message}\n{detail}'
        alert_gate_fault(f'evidence-run:{record_id}', text, recipient=address)
        try:
            active.record(registry.EVIDENCE_RUN_ALERT, active.ActiveAlert(
                message, time.time(), 'Read the evidence run in the build log.', detail, sent_to,
                'The next passing evidence run clears this alert.'))
        except OSError as error:
            gate_record.report_not_written(error, record_name='evidence alert')
    elif run.passed:
        try:
            active.clear(registry.EVIDENCE_RUN_ALERT)
        except OSError as error:
            gate_record.report_not_written(error, record_name='evidence alert')


@dataclass(frozen=True)
class MissingGateIndex:
    """The checkout has no index file."""


@dataclass(frozen=True)
class GateIndexStamp:
    device: int
    inode: int
    changed_ns: int
    modified_ns: int

    @classmethod
    def read(cls, path: Path) -> GateIndexStamp | MissingGateIndex:
        try:
            info = path.stat()
        except FileNotFoundError:
            return MissingGateIndex()
        return cls(info.st_dev, info.st_ino, info.st_ctime_ns, info.st_mtime_ns)


@contextmanager
def stable_gate_index(source: Path) -> Generator[Path]:
    def contents(path: Path) -> bytes:
        with suppress(FileNotFoundError):
            return path.read_bytes()
        return b''

    with tempfile.TemporaryDirectory(prefix='cloud-gate-index-') as temporary:
        index = Path(temporary) / 'index'
        stamp = GateIndexStamp.read(source)
        # Keep the stat cache and its timestamp for Git's racy-entry check.
        with suppress(FileNotFoundError):
            git_index.private_copy(source, index)
        copied = contents(index)
        yield index
        if contents(source) != copied or GateIndexStamp.read(source) != stamp:
            raise GateRefused('The Git index changed during the checkout read')


def working_tree(repo: Path) -> tuple[str, set[str]]:
    head, index_path = gate.checked_git(
        repo, 'rev-parse', '--path-format=absolute', 'HEAD^{tree}', '--git-path', 'index').split('\n', 1)
    routed = gate.routed_gate_tree(repo)
    bound = routed.tree if isinstance(routed, gate.RoutedGateTree) else head

    def git(index: Path, *arguments: str, input: bytes = b'') -> bytes:
        environment = {**os.environ, 'GIT_INDEX_FILE': str(index)}
        return subprocess.run(['git', *arguments], cwd=repo, env=environment, input=input,
                              check=True, capture_output=True).stdout

    with stable_gate_index(Path(index_path)) as index:
        index_changes = git(index, 'diff-index', '--cached', '--no-renames', '--ignore-submodules=none',
                            '--name-status', '-z', head)
        files = git(index, 'ls-files', '-v', '-z', '--cached', '--modified', '--others', '--exclude-standard')
        states = {entry[:1] for entry in files.split(b'\0') if entry}
        # H marks tracked entries. Other tags can indicate changes or skipped checks.
        if bound == head and not index_changes and states <= {b'H'}:
            return head, set()
        staged = index_changes.split(b'\0')
        skipped = any(state == b'S' or state.islower() for state in states)
        if bound != head or b'D' in staged[::2] or skipped:
            # Keep removed paths and read files that the copied index marks to skip.
            entries = git(index, 'ls-files', '--stage', '-z')
            index = index.with_name('working')
            _ = git(index, 'read-tree', bound, head)
            _ = git(index, 'update-index', '--replace', '-z', '--index-info', input=entries)
        _ = git(index, 'add', '-A')
        tree = git(index, 'write-tree').decode('ascii').strip()
        working_changes = (git(index, 'diff-tree', '--no-renames', '--ignore-submodules=none', '--name-only', '-r',
                               '-z', head, tree).split(b'\0') if tree != head else [])
    dirty = {path.decode('utf-8', errors='replace') for path in (*staged[1::2], *working_changes)}
    dirty.discard('')
    return tree, dirty


def create_source_bundle(repo: Path, bundle: Path, commits: Sequence[str], *, exclude: str = '') -> None:
    """Write one bundle for the requested tips and an optional common base."""
    refs: list[str] = []
    try:
        for index, commit in enumerate(dict.fromkeys(commits)):
            suffix = f'-{index}' if index else ''
            ref = f'refs/cloud-gates/{bundle.parent.name}{suffix}'
            refs.append(ref)
            _ = gate.checked_git(repo, 'update-ref', ref, commit)
        prerequisite = ('^' + exclude,) if exclude else ()
        _ = gate.checked_git(repo, 'bundle', 'create', str(bundle), *refs, *prerequisite)
    finally:
        for ref in refs:
            _ = gate.checked_git(repo, 'update-ref', '-d', ref)


def require_selected_tree(repo: Path, tree: str, selected: gate.AllModules | gate.TreeSelection) -> None:
    if ((isinstance(selected, gate.TreeSelection) and tree != selected.tree)
            or not gate.matches_routed_gate_tree(repo, tree)):
        raise GateRefused('The checkout changed after the test selection')


def request_test_modules(repo: Path, tree: str, selected: gate.AllModules | gate.TreeSelection) -> list[str]:
    listing = gate.checked_git(repo, 'ls-tree', '-rz', '--full-tree', tree, '--', 'scripts/')
    modules: list[str] = []
    for name, entry in parse_tree_listing(listing).items():
        path = Path(name)
        if entry.kind != 'blob' or not is_test_module(name) or '__pycache__' in path.parts[:-1]:
            continue
        if len(path.parts) < 3:
            raise GateRequestRefused(f'test module must be in a suite folder under scripts/: {path.name}')
        modules.append(name)
    if isinstance(selected, gate.TreeSelection):
        paths = set(selected.paths)
        if not paths <= set(modules):
            raise GateRequestRefused('selected modules are absent from the tested tree')
        modules = [name for name in modules if name in paths]
    return sorted(modules, key=lambda name: Path(name).parts)


# Each box that ended with no gate result: its times, whether AWS ended it, and its kept passes.
LOST_BOXES = 'lost_boxes'


def lost_box_passes(text: str, modules: Sequence[str]) -> dict[str, float]:
    """Return the seconds of each requested module that passed on a box that AWS ended.

    A module with a red or stopped result on that box runs again on the next box with the first-run rules.
    """
    requested = set(modules)
    passed: dict[str, float] = {}
    red: set[str] = set()
    for line in text.splitlines():
        result = re.fullmatch(r'(\S+) exit=(-?\d+) seconds=(\d+\.\d+)( stopped)?', line)
        if result is None or 'scripts/' + result[1] not in requested:
            continue
        module = 'scripts/' + result[1]
        if int(result[2]) or result[4]:
            red.add(module)
        else:
            passed[module] = float(result[3])
    return {module: seconds for module, seconds in passed.items() if module not in red}


def spot_pass_source(repo: Path, folder: Path, head: str, tree: str) -> dict[str, object]:
    """Check the launch token and the Git source of a Spot log."""
    with suppress(OSError, ValueError, KeyError, TypeError):
        request = read(folder / 'request.json')
        launch = read(folder / 'launch.json')
        arguments = ledger.mapping(launch.get('arguments', {}))
        if (request.get('attempt') != folder.name or request.get('head') != head or request.get('tree') != tree
                or arguments.get('ClientToken') != f"{folder.name}-{launch.get('variant')}"):
            return {}
        commit = ledger.text(request, 'commit')
        if ('source_commit' in launch or 'source_tree' in launch or commit != head) and (
                launch.get('source_commit') != commit or launch.get('source_tree') != tree):
            return {}
        source = gate.git(repo, 'show', '-s', '--format=%H%n%T%n%P', '--end-of-options', commit)
        lines = source.stdout.strip().splitlines()
        if source.returncode or lines[:2] != [commit, tree] or (commit != head and lines[2:] != [head]):
            return {}
        result_path = folder / RESULT_FILE
        if result_path.exists():
            result = read(result_path)
            if any(result.get(key) != request[key] for key in ('attempt', 'commit', 'tree')):
                return {}
        return request
    return {}


def lost_box(repo: Path, folder: Path, *, aws_ended: bool, head: str, tree: str) -> dict[str, object]:
    """Describe a box that ended with no gate result.

    A box that AWS ended keeps its passed modules, so the next box does not run them again.
    A box that failed for another cause keeps none.
    """
    launch = folder / 'launch.json'
    log = folder / 'gate.log'
    outcome = folder / 'outcome.json'
    saved = read(launch)
    passes: dict[str, float] = {}
    source: dict[str, object] = {}
    if log.exists():
        verified = spot_pass_source(repo, folder, head, tree) if aws_ended else {}
        text = ''
        with suppress(OSError):
            text = log.read_text()
        if isinstance(verified.get('modules'), list) and verified.get('mode') != gate.SuiteMode.EVIDENCE.value:
            passes = lost_box_passes(text, cast(list[str], verified['modules']))
            source = {key: verified[key] for key in ('commit', 'tree')}
        with suppress(OSError, ValueError, TypeError):
            request = verified or read(folder / 'request.json')
            paths = request.get('modules')
            if isinstance(paths, list):
                progress = ModuleProgress()
                for line in text.splitlines():
                    progress.observe(line)
                names = {path.removeprefix('scripts/') for path in cast(list[object], paths)
                         if isinstance(path, str) and path.startswith('scripts/')}
                failures = (name.partition('/') for name in progress.failed & names)
                gate_record.write_pass_invalidations(
                    ((suite, module) for suite, _, module in failures if module),
                    tree=tree if request.get('tree') == tree else '', at=log.stat().st_mtime,
                )
    # The worker writes launch.json when AWS accepts the box, and gate.log when it reads a new push.
    ended = log if log.exists() else outcome
    return {'attempt': folder.name, 'region': saved.get('region', ''), 'zone': saved.get('zone', ''),
            'launched_at': int(launch.stat().st_mtime) if launch.exists() else 0,
            'ended_at': int(ended.stat().st_mtime) if ended.exists() else 0, 'aws_ended': aws_ended, **source,
            'kept': [{'module': module, 'seconds': seconds} for module, seconds in sorted(passes.items())]}


def verified_lost_boxes(repo: Path, root: Path, boxes: Sequence[dict[str, object]],
                        head: str, tree: str) -> list[dict[str, object]]:
    """Keep a saved pass only if its original request still matches the run."""
    verified: list[dict[str, object]] = []
    for box in boxes:
        if box.get('kept'):
            name = box.get('attempt')
            source = (spot_pass_source(repo, root / name, head, tree)
                      if box.get('aws_ended') is True and isinstance(name, str) and re.fullmatch(r'[0-9a-f]{32}', name) else {})
            if not source or any(box.get(key) != source[key] for key in ('commit', 'tree')):
                no_passes: list[dict[str, object]] = []
                box = {**box, 'kept': no_passes}
        verified.append(box)
    return verified


def kept_passes(request: dict[str, object]) -> dict[str, tuple[str, float]]:
    """Return the attempt and seconds of each module that passed on a lost box and that this box does not run."""
    open_modules = set(cast(list[str], request['modules']))
    kept: dict[str, tuple[str, float]] = {}
    for box in ledger.rows(request, LOST_BOXES) if LOST_BOXES in request else ():
        for entry in ledger.rows(box, 'kept'):
            module = ledger.text(entry, 'module')
            if module not in open_modules and module not in kept:
                kept[module] = (ledger.text(box, 'attempt'), float(str(entry['seconds'])))
    return kept


def keep_lost_passes(request: dict[str, object], lost_boxes: Sequence[dict[str, object]]) -> None:
    """Remove the modules that passed on the lost boxes from the next box's request.

    When every module passed, the next box runs them all, so a gate result always comes from a box.
    """
    if not lost_boxes:
        return
    request[LOST_BOXES] = list(lost_boxes)
    if request.get('mode') == gate.SuiteMode.EVIDENCE.value:
        return
    modules = cast(list[str], request['modules'])
    passed = {ledger.text(entry, 'module') for box in lost_boxes for entry in ledger.rows(box, 'kept')}
    open_modules = [module for module in modules if module not in passed]
    if open_modules:
        request['modules'] = open_modules
        if 'module_passes' in request:
            remaining = set(open_modules)
            request['module_passes'] = [row for row in ledger.rows(request, 'module_passes')
                                        if gate_record.reused_module(row).path in remaining]


def kept_jobs(request: dict[str, object]) -> tuple[gate.GateJobResult, ...]:
    """Return a passed result for each module that a lost box passed."""
    jobs: list[gate.GateJobResult] = []
    for module, (attempt, seconds) in sorted(kept_passes(request).items()):
        _, suite, name = module.split('/', 2)
        jobs.append(gate.GateJobResult(suite, name, 0, seconds, f'Passed on AWS box {attempt} before AWS ended that box.\n',
                                       times=gate_record.NoModuleTimes(f'passed on AWS box {attempt}, which AWS ended')))
    return tuple(jobs)


def join_kept_passes(request: dict[str, object], run: gate.GateRun,
                     record: dict[str, object]) -> tuple[gate.GateRun, dict[str, object]]:
    """Add the lost boxes' passed modules to the run and to its buildlog record."""
    if not request.get(LOST_BOXES):
        return run, record

    def forget_pass_key(job: gate.GateJobResult) -> gate.GateJobResult:
        if job.returncode or not isinstance(job.times, dict) or 'input_key' not in job.times:
            return job
        times = job.times.copy()
        _ = times.pop('input_key')
        return replace(job, times=times)

    # A lost box can have failed attempts without a result.
    modules: list[gate_record.ModuleRun] = []
    for module in cast(list[gate_record.ModuleRun], record['modules']):
        saved = module.copy()
        if saved['status'] == 0:
            _ = saved.pop('input_key', None)
            if saved.get('reuse_evidence') == 'clean':
                _ = saved.pop('reuse_evidence')
        modules.append(saved)
    record = {**record, 'modules': modules}
    run = replace(run, jobs=tuple(map(forget_pass_key, run.jobs)), executions=tuple(map(forget_pass_key, run.executions)))
    kept = kept_jobs(request)
    if not kept:
        return run, record
    joined = replace(run, jobs=kept + run.jobs, executions=kept + (run.executions or run.jobs))
    added = gate_record.module_runs(gate_box.execution_records(gate.GateRun(kept, 0.0, 0.0)), gate_record.slow_test_s())
    suites = cast(list[dict[str, object]], record.get('suites', []))
    named = {str(suite['suite']) for suite in suites}
    new_suites = [{'suite': suite, 'wall_s': max(job.seconds for job in kept if job.suite == suite), 'status': 0}
                  for suite in sorted({job.suite for job in kept} - named)]
    return joined, {**record, 'modules': [*added, *modules], 'suites': sorted([*suites, *new_suites], key=lambda suite: str(suite['suite']))}


def publish_first_counter(sidecar: Path, request: dict[str, object]) -> None:
    """Give the Builds page row a module count from the start, as a natedev run has.

    A retry keeps the count that the earlier box published. A failed write does not stop the run.
    """
    modules = request.get('modules')
    if not isinstance(modules, list) or not modules or not isinstance(progress_profile.read_counter(sidecar), progress_profile.NoCounter):
        return
    try:
        progress_profile.publish_counter(sidecar, progress_profile.ProgressCounter('modules', 0, len(cast(list[str], modules))))
    except OSError as error:
        print('Cloud gate module count was not written: ' + ' '.join(str(error).split()), file=sys.stderr, flush=True)


def prepare_request(repo: Path, folder: Path, mode: gate.SuiteMode, limit: float, *,
                    full: bool = False,
                    selected: gate.AllModules | gate.TreeSelection = gate.ALL_MODULES,
                    type_dirs: Sequence[str] = (),
                    check_reuse: Callable[[], bool] | None = gate.gate_reuse_allowed,
                    evidence_passes: tuple[gate_record.ModulePass, ...] | None = None) -> dict[str, object]:
    head = gate.checked_git(repo, 'rev-parse', 'HEAD')
    tree, dirty = working_tree(repo)
    require_selected_tree(repo, tree, selected)
    if not dirty and gate.checked_git(repo, 'rev-parse', f'{head}^{{tree}}') != tree:
        raise GateRefused('The checkout changed during cloud request preparation')
    commit = gate.checked_git(repo, 'commit-tree', tree, '-p', head, '-m', 'Cloud gate snapshot') if dirty else head
    modules = request_test_modules(repo, tree, selected)
    origin_main = gate.checked_git(repo, 'rev-parse', 'refs/remotes/origin/main')
    if mode is gate.SuiteMode.EVIDENCE and (dirty or head != origin_main or not isinstance(selected, gate.AllModules)):
        raise GateRequestRefused('The evidence run requires a clean full checkout of origin/main')
    origin = gate.checked_git(repo, 'remote', 'get-url', 'origin')
    from urllib.parse import urlsplit
    if urlsplit(origin).password or urlsplit(origin).query or ('://' in origin and urlsplit(origin).username):
        raise GateRequestRefused('The origin URL must contain no credential')
    folder.mkdir(parents=True, exist_ok=True)
    request: dict[str, object] = {'attempt': folder.name, 'commit': commit, 'head': head, 'tree': tree, 'dirty_paths': sorted(dirty), 'origin': origin,
        'origin_main': origin_main, 'clone_url': settings().text('clone_url'),
        'mode': mode.value, 'modules': modules, 'source_key': '',
        'expires': int(time.time()) + settings().whole('lifetime_minutes') * 60,
        'module_time_limit_s': min(limit, settings().number('module_time_limit_s'))}
    if type_dirs and (checker := gate.type_checker_requirement()):
        # The box installs natedev's type checker and runs the check; natedev runs it when the result has none.
        request['type_dirs'] = list(type_dirs)
        request['type_checker'] = checker
    if mode is gate.SuiteMode.GATE and gate.used_reads_due():
        # bob, List 643, Dec 1: used reads cost about 14% of the test CPU, so one merge gate each day records them.
        request['record_used_reads'] = True
        print('used reads: this run records them (no green merge gate run yet today)', flush=True)
    if mode is gate.SuiteMode.EVIDENCE:
        request['record_used_reads'] = True
        proof = (gate.recorded_module_passes(modules, store.CLOUD_GATE_PLACE, refresh=True)
                 if evidence_passes is None else evidence_passes)
        if proof:
            request['evidence_passes'] = [entry.row() for entry in proof]
    if (not full and check_reuse is not None and mode is gate.SuiteMode.GATE and isinstance(selected, gate.AllModules)
            and not dirty and isinstance(gate.full_required(), gate.NoFullRunRequired)):
        proof = gate.recorded_module_passes(modules, store.CLOUD_GATE_PLACE, refresh=True)
        if proof and check_reuse():
            request['module_passes'] = [entry.row() for entry in proof]
    return request


class IncompatibleSavedGateRequest(ValueError):
    """The saved request cannot run the selected modules."""


def read_saved_request(repo: Path, path: Path, head: str, tree: str,
                       selected: gate.AllModules | gate.TreeSelection, *,
                       check_reuse: Callable[[], bool] | None = gate.gate_reuse_allowed,
                       completed: bool = False) -> dict[str, object]:
    request = read(path)
    if request.get('attempt', path.parent.name) != path.parent.name:
        raise ValueError('The saved request differs from the current cloud attempt')
    if LOST_BOXES in request:
        request[LOST_BOXES] = verified_lost_boxes(repo, path.parent.parent, ledger.rows(request, LOST_BOXES), head, tree)
    modules = request_test_modules(repo, tree, selected)
    kept = kept_passes(request) if isinstance(request.get('modules'), list) else {}
    if kept and request.get('mode') == gate.SuiteMode.EVIDENCE.value:
        raise IncompatibleSavedGateRequest('The evidence run cannot keep passes from a lost box')
    if not set(kept) <= set(modules) or request.get('modules') != [module for module in modules if module not in kept]:
        raise IncompatibleSavedGateRequest('The saved request has a different module list')
    if request.get('module_passes') and request.get('full') is True:
        raise IncompatibleSavedGateRequest('A forced full run cannot reuse saved module passes')
    if request.get('module_passes') and not isinstance(gate.full_required(), gate.NoFullRunRequired):
        raise IncompatibleSavedGateRequest('The nightly marker requires a full run')
    if request.get('module_passes') and (check_reuse is None or (not completed and not check_reuse())):
        raise IncompatibleSavedGateRequest('A recent evidence run is required for reuse')
    return request


def request_spot_retry(request: dict[str, object]) -> remote_use.SpotRetry | remote_use.NoSpotRetry:
    """Read the Spot retry facts that the retry loop saved in the attempt request."""
    boxes = ledger.rows(request, 'lost_boxes') if 'lost_boxes' in request else ()
    lost = tuple(remote_use.LostMachine(float(str(box.get('launched_at', 0))), float(str(box.get('ended_at', 0))),
                                        box.get('aws_ended') is True) for box in boxes)
    if not lost:
        return remote_use.NoSpotRetry()
    return remote_use.SpotRetry(lost, float(str(request.get('box_started_at', 0))))


def gate_attempt_command(operation: Literal['--worker', '--cleanup'], folder: Path,
                         directory: Path, sidecar: Path, *, stop_timeout: float,
                         dispatch: AssignedCloudGate | UnassignedCloudGate = UNASSIGNED_CLOUD_GATE) -> list[str]:
    account = dispatch.binding.account_settings if isinstance(dispatch, AssignedCloudGate) else account_settings_path()
    arguments = [operation, str(folder), '--directory', str(directory), '--sidecar', str(sidecar),
                 '--settings', str(account)]
    if operation == '--cleanup':
        arguments.append('--cleanup-submission')
    if isinstance(dispatch, AssignedCloudGate):
        arguments.extend(('--placement-journal', str(dispatch.journal.path)))
    return controller_service_command('scripts.aws_target.cloud_gate', arguments, gate_unit(folder),
                                      stop_timeout=stop_timeout)


def gate_unit(folder: Path) -> str:
    return 'cloud-gate-' + folder.name


def submit_attempt_cleanup(folder: Path, directory: Path, service: Callable[[Sequence[str]], int], *,
                           dispatch: AssignedCloudGate | UnassignedCloudGate = UNASSIGNED_CLOUD_GATE) -> bool:
    stop_timeout = controller_stop_timeout(settings())
    command = gate_attempt_command('--cleanup', folder, directory, folder / 'reservation.cgroup',
                                   dispatch=dispatch, stop_timeout=stop_timeout)
    try:
        return run_gate_controller(command, gate_unit(folder), folder, stop_timeout, service, dispatch=dispatch) == 0
    except process_stop.GateControllerBusy:
        return False
    except (process_stop.GateControllerRegistrationFailed, process_stop.GateControllerStopFailed) as error:
        print(str(error), file=sys.stderr, flush=True)
        return False


def reconcile_command(directory: Path, *, start_only: bool = False, account: Path | None = None) -> list[str]:
    """Use one unit name so only one reconcile service runs at a time."""
    return controller_service_command('scripts.aws_target.cloud_gate',
        ['--reconcile', '--directory', str(directory), '--settings', str(account or account_settings_path())],
        'cloud-gate-reconcile', start_only=start_only, stop_timeout=controller_stop_timeout(settings()))


def _start_reconcile_if_due(directory: Path, rows: Sequence[ledger.GateReservation],
                            service: Callable[[Sequence[str]], int]) -> None:
    now = int(time.time())
    if any(cleanup_due(row, now) for row in rows):
        _ = service(reconcile_command(directory))


def start_reconcile_service(command: Sequence[str], timeout: float, *, existing_unit: str = '') -> None:
    """Submit a service and accept an existing submission of the named unit."""
    result = subprocess.run(command, env=process_stop.user_systemd_environment(), check=False,
                            capture_output=True, text=True, timeout=timeout)
    if result.returncode:
        detail = result.stderr.strip()
        if existing_unit and detail == (f'Failed to start transient service unit: Unit {existing_unit}.service '
                                        + 'was already loaded or has a fragment file.'):
            return
        raise OSError(detail or f'systemd-run exited with status {result.returncode}')


type ReconcileStartWarningKey = tuple[str, int] | str


_reconcile_start_warnings: set[ReconcileStartWarningKey] = set()
_reconcile_start_warnings_lock = Lock()


def warn_reconcile_start_once(key: ReconcileStartWarningKey, error: Exception) -> None:
    """Warn once per CPU episode and attempt or GPU trial."""
    with _reconcile_start_warnings_lock:
        if key in _reconcile_start_warnings:
            return
        _reconcile_start_warnings.add(key)
    detail = ' '.join(str(error).split())
    with suppress(OSError):
        print(f'The cloud gate reconcile did not start: {detail}', file=sys.stderr, flush=True)


def reconcile_expired(episode: str, attempt: int) -> None:
    """Request reconciliation for an expired claim when cleanup is due."""
    try:
        directory, rows = _claim_bookings(episode, attempt)
    except (OSError, ValueError, KeyError, TypeError, ArithmeticError):
        return
    try:
        now = int(time.time())
        if not any(row.expires <= now and cleanup_due(row, now) for row in rows):
            return
        command = reconcile_command(directory, start_only=True)
        timeout = settings().number('api_timeout_s')
        _, current = _claim_bookings(episode, attempt)
        if not any(row.expires <= now and ledger.gate_is_open(row) for row in current):
            return
        start_reconcile_service(command, timeout)
    except (OSError, ValueError, KeyError, TypeError, ArithmeticError, subprocess.SubprocessError) as error:
        warn_reconcile_start_once((episode, attempt), error)


def _dispatch_holder_ended(holder: placement.ClaimHolderIdentity) -> bool:
    if holder.host != store.host_name():
        return False
    current = process_start(holder.pid)
    return not (isinstance(current, Unreadable)
                or isinstance(current, Started) and current.start == holder.start_time)


def recover_attempt_controllers(folder: Path) -> None:
    """Stop pending controllers when the submission lock is free."""
    try:
        for controller in process_stop.GateController.pending_in(folder):
            try:
                controller.stop()
            except process_stop.GateControllerBusy:
                continue
            except process_stop.GateControllerStopFailed as error:
                print(str(error), file=sys.stderr, flush=True)
    except (OSError, ValueError, RecursionError) as error:
        print(str(error), file=sys.stderr, flush=True)


def reconcile_dispatch(binding: gate_dispatch.GateDispatchBinding) -> None:
    """Recover ended callers and start reconciliation for expired bookings."""
    try:
        record = gate_dispatch.GateDispatchJournal(binding.journal).read()
        if record.binding != binding or record.state != 'prelaunch':
            return
        if _dispatch_holder_ended(record.holder):
            for folder in record.folders:
                recover_attempt_controllers(folder)
        attempts = {folder.name for folder in record.folders}
        book = ledger.CostLedger(binding.directory)
        now = int(time.time())
        if not book.path.exists() or not any(
                row.attempt in attempts and row.expires <= now and cleanup_due(row, now)
                for row in book.read_snapshot().gate_reservations):
            return
        command = reconcile_command(binding.directory, start_only=True, account=binding.account_settings)
        start_reconcile_service(command, settings().number('api_timeout_s'), existing_unit='cloud-gate-reconcile')
    except (OSError, ValueError, KeyError, TypeError, ArithmeticError, subprocess.SubprocessError) as error:
        key = (binding.claim.episode, placement.scaler_attempt_number(binding.claim.attempt))
        warn_reconcile_start_once(key, error)


def end_open_gates(directory: Path, service: Callable[[Sequence[str]], int]) -> None:
    """Start reconciliation for gates due for cleanup when the switch is off."""
    try:
        book = ledger.CostLedger(directory)
        if book.path.exists():
            _start_reconcile_if_due(directory, book.read_snapshot().gate_reservations, service)
    except (OSError, ValueError, KeyError, TypeError, subprocess.SubprocessError) as error:
        print(f'The cloud gate reconcile did not start: {error}', file=sys.stderr, flush=True)


def settle_incompatible_attempt(folder: Path, book: ledger.CostLedger,
                                service: Callable[[Sequence[str]], int]) -> bool:
    def settled(*, cleanup_finished: bool) -> bool:
        rows = book.read_snapshot().gate_reservations if book.path.exists() else ()
        for row in rows:
            if row.attempt == folder.name:
                return not ledger.gate_is_open(row)
        return cleanup_finished and not (folder / 'launch.json').exists()

    if settled(cleanup_finished=False):
        return True
    # Use the old unit name so systemd refuses cleanup while its worker runs.
    return submit_attempt_cleanup(folder, book.directory, service) and settled(cleanup_finished=True)


def prepare(repo: Path, folder: Path, mode: gate.SuiteMode, limit: float, *,
            full: bool = False,
            selected: gate.AllModules | gate.TreeSelection = gate.ALL_MODULES,
            gate_job: StepJob | GateJobNotRecorded = GATE_JOB_NOT_RECORDED,
            source: gate_source.CurrentFilesSource | gate_source.PublicCloneSource = gate_source.PUBLIC_CLONE_SOURCE,
            type_dirs: Sequence[str] = (),
            check_reuse: Callable[[], bool] | None = gate.gate_reuse_allowed,
            evidence_passes: tuple[gate_record.ModulePass, ...] | None = None) -> dict[str, object]:
    request = prepare_request(repo, folder, mode, limit, full=full, selected=selected, type_dirs=type_dirs,
                              check_reuse=check_reuse, evidence_passes=evidence_passes)
    commit, base = (ledger.text(request, key) for key in ('commit', 'origin_main'))
    if isinstance(source, gate_source.CurrentFilesSource):
        request['source_form'] = gate_source.SOURCE_FORM
        request['origin_main_tree'] = gate_source.git(repo, 'rev-parse', base + '^{tree}')
    elif int(gate.checked_git(repo, 'rev-list', '--count', commit, '--not', base)):
        bundle = folder / 'source.bundle'
        create_source_bundle(repo, bundle, (commit,), exclude=base)
        digest = sha256(bundle.read_bytes()).hexdigest()
        request['source_key'] = 'source/' + digest + '.bundle'
    if isinstance(gate_job, StepJob):
        request['gate_job'] = snapshot_codec.snapshot_value(gate_job)
    save(folder / 'request.json', request)
    return request


def accepts_suite_mode(repo: Path, commit: str, mode: gate.SuiteMode) -> bool:
    """Read the tested enum without executing code from the tested commit.

    The commit must have the value that prepare sends as a SuiteMode member value.
    """
    for path in ('scripts/production/gate_routes.py', 'scripts/production/gate.py'):
        source = subprocess.run(['git', 'show', f'{commit}:{path}'], cwd=repo,
                                capture_output=True, text=True, check=False)
        if source.returncode:
            continue
        try:
            module = ast.parse(source.stdout)
        except SyntaxError:
            return False
        for definition in module.body:
            if isinstance(definition, ast.ClassDef) and definition.name == 'SuiteMode':
                return any(isinstance(row, (ast.Assign, ast.AnnAssign)) and isinstance(row.value, ast.Constant)
                           and row.value.value == mode.value for row in definition.body)
    return False


def old_candidate_reason(mode: gate.SuiteMode) -> str:
    """Tell the owner of a commit without the current SuiteMode values to merge main."""
    return f'The tested commit does not read SuiteMode value {mode.value!r}. Merge main first.'


def run_user_service(command: Sequence[str]) -> int:
    return subprocess.call(command, env=process_stop.user_systemd_environment())


def run(repo: Path, *, mode: gate.SuiteMode, full: bool, module_time_limit_s: float,
        selected: gate.AllModules | gate.TreeSelection = gate.ALL_MODULES,
        gate_job: StepJob | GateJobNotRecorded = GATE_JOB_NOT_RECORDED,
        service: Callable[[Sequence[str]], int] = run_user_service,
        dispatch: AssignedCloudGate | UnassignedCloudGate = UNASSIGNED_CLOUD_GATE,
        type_dirs: Sequence[str] = (), daily_limit: DailyLimitScope = COUNTED_IN_DAILY_LIMIT,
        reuse_saved_passes: bool = True) -> CloudDeclined | CloudCompleted:
    # Record the final failure here so worker replies and service errors produce one row.
    directory = (dispatch.binding.directory if isinstance(dispatch, AssignedCloudGate)
                 else target_config.ssh_target_state_directory('aws'))
    attempt = CloudAttempt(directory, mode, gate_job=gate_job, dispatch=dispatch, daily_limit=daily_limit,
                           reuse_saved_passes=reuse_saved_passes)
    try:
        outcome = run_cloud(repo, mode=mode, full=full, module_time_limit_s=module_time_limit_s,
                            selected=selected, service=service, attempt=attempt, type_dirs=type_dirs)
    except gate.AwsGateLaunchPending:
        raise
    except (OSError, ValueError, KeyError, TypeError, AwsUnavailable, subprocess.SubprocessError,
            GateRefused, affected_modules.GraphError) as error:
        if isinstance(dispatch, AssignedCloudGate) and isinstance(dispatch.outcome, CloudCompleted):
            detail = ' '.join(str(error).split())
            print(f'Warning: AWS gate result handling failed. {detail}', file=sys.stderr, flush=True)
            return dispatch.outcome
        outcome = CloudDeclined(str(error), 'run_ends' if isinstance(error, GateRequestRefused) else 'temporary')
    if isinstance(outcome, CloudDeclined):
        if attempt.interruptions:
            cause = 'AWS machine loss' if attempt.lost_verdict else 'Spot interruption'
            outcome = replace(outcome, reason=f'{cause} on {attempt.interruptions} attempts; ' + outcome.reason)
        row: dict[str, object] = {'time': time.time(), 'attempt': attempt.identifier,
            'instance_type': '', 'vcpus': 0, 'result': 'fallback', 'mode': attempt.mode.value, 'region': '',
            'availability_zone': '', 'error_code': launch_error_code(outcome.reason), 'reason': outcome.reason,
            'spot_price_reads': [], 'dropped_offers': []}
        if attempt.outcome_path is not None:
            with suppress(OSError, ValueError, KeyError, TypeError):
                worker_outcome = read(attempt.outcome_path)
                for key in (ledger.GATE_COST_LEDGER_LOCKS_FIELD, 'spot_price_reads', 'dropped_offers'):
                    if key in worker_outcome:
                        with suppress(ValueError, KeyError, TypeError):
                            row[key] = ledger.rows(worker_outcome, key)
                if 'launch_unknown' in worker_outcome:
                    row['launch_unknown'] = ledger.mapping(worker_outcome['launch_unknown'])
        try:
            append_launch(attempt.directory, row, gate_job=attempt.gate_job)
        except OSError as error:
            detail = ' '.join(str(error).split())
            print('Cloud gate fallback row was not written: ' + detail, file=sys.stderr, flush=True)
    return outcome


def cloud_attempt_slot(repo: Path, sidecar: Path, attempt: CloudAttempt,
                       gate_job: StepJob | GateJobNotRecorded) -> AbstractContextManager[CloudReservation]:
    if isinstance(attempt.dispatch, AssignedCloudGate):
        path = os.environ.get('BUILDLOG_PLACEMENT_SIDECAR')
        return nullcontext(CloudReservation(Path(path) if path else sidecar))
    return cloud_reservation(repo, sidecar, attempt.mode, gate_job=gate_job)


def reconcile_previous_dispatch(record: gate_dispatch.GateDispatchRecord, service: Callable[[Sequence[str]], int]) -> bool:
    """Use the saved journal to reconcile an ended caller's bookings."""
    binding = record.binding
    journal = gate_dispatch.GateDispatchJournal(binding.journal)
    holder = record.holder
    for folder in record.folders:
        recover_attempt_controllers(folder)
    if not isinstance(journal.settle(binding.claim, holder), placement.DispatchPathPending):
        return True
    with journal.lock(wait=False) as access:
        if access is LockResult.BUSY:
            return False
    book = ledger.CostLedger(binding.directory)
    if not book.path.exists():
        return False
    open_attempts = {row.attempt for row in book.read_snapshot().gate_reservations if ledger.gate_is_open(row)}
    dispatch = AssignedCloudGate(binding, holder)
    for folder in record.folders:
        if folder.name in open_attempts:
            _ = submit_attempt_cleanup(folder, binding.directory, service, dispatch=dispatch)
    return not isinstance(journal.settle(binding.claim, holder), placement.DispatchPathPending)


@dataclass(frozen=True)
class AwsGateRequestWait:
    claim_id: str
    record_path: Path


def check_aws_gate_request(state: AwsGateRequestWait) -> tuple[
        gate_dispatch.GateDispatchRecord, CloudCompleted | Literal['still live', 'ended with no result']]:
    """Check the saved holder and its result without taking a lock."""
    journal = gate_dispatch.GateDispatchJournal(state.record_path)
    record = journal.read()
    ended = record.state != 'prelaunch' or _dispatch_holder_ended(record.holder)
    if ended and record.state == 'prelaunch':
        # Read the final folder list after the caller exits.
        record = journal.read()
    if record.binding.claim.claim_id != state.claim_id:
        raise ledger.LedgerUnavailable('The saved AWS request names a different dispatch')
    if record.folders:
        current = record.folders[0].parent / f'{state.claim_id}.json'
        with suppress(FileNotFoundError):
            result = read(current).get('result')
            if result is not None:
                return record, CloudCompleted(gate_box.decode_run(result))
    return record, 'ended with no result' if ended else 'still live'


def wait_for_aws_gate_result(state: AwsGateRequestWait, service: Callable[[Sequence[str]], int],
                             deadline: float, poll_s: float) -> CloudCompleted | None:
    """Wait for a verdict or for the prior dispatch to close."""
    while True:
        record, outcome = check_aws_gate_request(state)
        if isinstance(outcome, CloudCompleted):
            return outcome
        if outcome == 'ended with no result' and (record.state != 'prelaunch' or reconcile_previous_dispatch(record, service)):
            return None
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise gate.AwsGateLaunchPending('The gate request expired while the earlier AWS dispatch was open')
        time.sleep(min(poll_s, remaining))


def claim_aws_gate_request(dispatch: AssignedCloudGate, identity: dict[str, object],
                           service: Callable[[Sequence[str]], int]) -> CloudCompleted | None:
    """Claim the request or receive the current holder's verdict."""
    key = sha256(json.dumps(identity, sort_keys=True).encode()).hexdigest()
    path = dispatch.journal.path.parent / f'aws-gate-request-{key}.json'
    values = settings()
    deadline = time.monotonic() + values.whole('lifetime_minutes') * 60
    poll_s = values.number('result_poll_s')
    while True:
        with exclusive(path.with_suffix('.lock')):
            try:
                prior = gate_dispatch.GateDispatchBinding.read(path)
            except FileNotFoundError:
                prior = None
            if (prior is None or prior.claim == dispatch.binding.claim
                    or gate_dispatch.GateDispatchJournal(prior.journal).previous_dispatch_closed(prior)):
                save(path, ledger.mapping(snapshot_codec.snapshot_value(dispatch.binding)))
                return None
        state = AwsGateRequestWait(prior.claim.claim_id, prior.journal)
        outcome = wait_for_aws_gate_result(state, service, deadline, poll_s)
        if outcome is not None:
            return outcome


def save_aws_gate_result(current: Path, dispatch: AssignedCloudGate) -> None:
    # The caller may have a verified result even if the buildlog import fails.
    if isinstance(dispatch.outcome, CloudCompleted):
        save(current, {**read(current), 'result': gate_box.encode_run(dispatch.outcome.run)})


def read_split(folder: Path, outcome: dict[str, object]) -> CloudSplitRequired:
    # Older controllers saved the lists separately from the worker outcome.
    plan = outcome if 'parts' in outcome else read(folder / 'split-plan.json')
    first, second = ledger.rows(plan, 'parts')
    return CloudSplitRequired(parts=(tuple(cast(list[str], first['modules'])),
                                     tuple(cast(list[str], second['modules']))))


def split_gate_finished(root: Path, folder: Path) -> bool:
    if _outcome_imported(folder):
        return True
    # Older controllers marked the failed part instead of the plan.
    for number in (1, 2):
        with suppress(FileNotFoundError):
            part = read(folder / f'part-{number}.json')
            if _outcome_imported(root / ledger.text(part, 'attempt')):
                save(folder / 'imported.json', {'id': 'gate-' + folder.name})
                return True
    return False


def complete_split_gate(folder: Path, first: CloudPartCompleted, second: CloudPartCompleted, mode: gate.SuiteMode,
                        dispatch: AssignedCloudGate | UnassignedCloudGate) -> CloudCompleted:
    parts = (first, second)
    starts = [datetime.fromisoformat(ledger.text(part.record, 'started_at')).timestamp() for part in parts]
    ends = [datetime.fromisoformat(ledger.text(part.record, 'ended_at')).timestamp() for part in parts]
    start, end = min(starts), max(ends)
    run = gate.combine_gate_runs(first.run, second.run, seconds=end - start)
    boxes: list[dict[str, object]] = []
    for number, part in enumerate(parts, 1):
        launch = read(part.folder / 'launch.json')
        instance = ledger.text(launch, 'instance')
        size = ledger.text(ledger.mapping(launch['arguments']), 'InstanceType')
        zone = ledger.text(launch, 'zone')
        verdict = 'green' if part.run.passed else 'red'
        box = f'{instance} ({size}, {zone})'
        print(f'AWS gate part {number} ran on {box} in {part.run.seconds:.2f} s. The result is {verdict}.', flush=True)
        boxes.append({'attempt': part.folder.name, 'instance': instance, 'instance_type': size,
                      'zone': zone, 'seconds': part.run.seconds, 'verdict': verdict})
    commit, tree = (ledger.text(first.record, key) for key in ('sha', 'tree'))
    host = store.host_name()
    record = gate_box.completion_record(run, folder.name, commit, tree, host, start, end, mode.value)
    # This record represents two boxes. Do not use it as timing for one vCPU count.
    del record['vcpus']
    record.update({key: first.record[key] for key in ('head', 'dirty', 'dirty_paths', 'dirty_path_count') if key in first.record})
    record.update(max_jobs=0, modules=[module for part in parts for module in ledger.rows(part.record, 'modules')],
                  tests_run=sum(ledger.instant(part.record, 'tests_run') for part in parts))
    result: dict[str, object] = {'attempt': folder.name, 'commit': commit, 'tree': tree, 'host': host,
                                'verdict': 'pass' if run.passed else 'fail', 'gate_s': run.seconds,
                                'gate': gate_box.encode_run(run), 'record': record, 'boxes': boxes}
    completed = CloudCompleted(run)
    if isinstance(dispatch, AssignedCloudGate):
        dispatch.outcome = completed
    import_record(folder, result)
    return completed


def attempt_launch_switch(dispatch: AssignedCloudGate | UnassignedCloudGate) -> CloudGateSwitch:
    """Read the switch of the registry that placed the gate.

    The queue service writes its live registry into the binding of an assigned gate.
    The command's CONF_DIR can name a private registry, which cannot turn AWS off for its own run (List 2576).
    """
    if isinstance(dispatch, AssignedCloudGate):
        return cloud_gate_launch_switch(conf.read(dispatch.binding.registry))
    return cloud_gate_launch_switch()


def run_cloud(repo: Path, *, mode: gate.SuiteMode, full: bool, module_time_limit_s: float,
              service: Callable[[Sequence[str]], int], attempt: CloudAttempt,
              selected: gate.AllModules | gate.TreeSelection = gate.ALL_MODULES,
              type_dirs: Sequence[str] = ()) -> CloudDeclined | CloudCompleted:
    switch = attempt_launch_switch(attempt.dispatch)
    if not isinstance(switch, AwsOn):
        reason = cloud_gate_off_reason(switch)
        end_open_gates(attempt.directory, service)
        return CloudDeclined(reason, 'aws_closed')
    if isinstance(key_refusal.read(attempt.directory), key_refusal.KeyRefused):
        return CloudDeclined(key_refusal.REFUSED_REASON, 'aws_closed')
    dispatch = attempt.dispatch
    root = Path(gate.checked_git(repo, 'rev-parse', '--path-format=absolute', '--git-path', 'cloud-gates'))
    with ExitStack() as locks:
        if not isinstance(dispatch, AssignedCloudGate):
            _ = locks.enter_context(control_lock(root))
        current = root / 'current.json'
        if not (attempt.directory / 'gate-deployment.json').exists() and (
                isinstance(dispatch, AssignedCloudGate) or not current.exists()):
            return CloudDeclined('image or stack is absent', 'aws_closed')
        tree, _dirty = working_tree(repo)
        require_selected_tree(repo, tree, selected)
        head = gate.checked_git(repo, 'rev-parse', 'HEAD')
        identity: dict[str, object] = {'tree': tree, 'commit': head,
                                      'mode': mode.value, 'full': full, 'module_time_limit_s': module_time_limit_s,
                                      'modules': list(selected.paths) if isinstance(selected, gate.TreeSelection) else 'all',
                                      'selection_tree': selected.tree if isinstance(selected, gate.TreeSelection) else 'all'}
        if isinstance(dispatch, AssignedCloudGate):
            shared = claim_aws_gate_request(dispatch, identity, service)
            if shared is not None:
                dispatch.outcome = shared
                return shared
            _ = locks.enter_context(control_lock(root))
            current = root / f'{dispatch.binding.claim.claim_id}.json'
            _ = locks.callback(save_aws_gate_result, current, dispatch)
        check_reuse = cache(gate.gate_reuse_allowed) if attempt.reuse_saved_passes and not full else None
        submit = partial(run_cloud_request, repo, root, mode=mode, full=full, check_reuse=check_reuse,
                         module_time_limit_s=module_time_limit_s, service=service, attempt=attempt)
        outcome = submit(current, identity, selected=selected, type_dirs=type_dirs)
        if not isinstance(outcome, CloudSplitRequired):
            return outcome

        folder = root / attempt.identifier
        modules = request_test_modules(repo, tree, selected)
        parts = outcome.parts
        if not all(parts) or sorted(module for part in parts for module in part) != sorted(modules):
            raise ValueError('The saved AWS split has a different module list')
        completed: list[CloudPartCompleted] = []
        print('The slow-box estimate exceeds the launch budget. Run the gate on two boxes.', flush=True)
        for number, part in enumerate(parts, 1):
            part_current = folder / f'part-{number}.json'
            part_selection = gate.TreeSelection(part, tree)
            part_identity = {**identity, 'modules': list(part), 'selection_tree': tree}
            outcome = submit(part_current, part_identity, selected=part_selection,
                             type_dirs=type_dirs if number == 1 else (), deadline_part=True,
                             previous_part=folder / 'part-1.json' if number == 2 else None)
            if isinstance(outcome, CloudDeclined):
                reason = f'AWS gate part {number} did not complete. {outcome.reason}'
                if completed or isinstance(outcome, CloudMachineFailure):
                    return CloudMachineFailure(reason, outcome.decline_kind)
                return replace(outcome, reason=reason)
            if not isinstance(outcome, CloudPartCompleted):
                save(folder / 'imported.json', {'id': 'gate-' + folder.name})
                return outcome
            completed.append(outcome)
        first, second = completed
        return complete_split_gate(folder, first, second, mode, dispatch)


def run_cloud_request(repo: Path, root: Path, current: Path, identity: dict[str, object], *,
                      mode: gate.SuiteMode, full: bool, module_time_limit_s: float,
                      service: Callable[[Sequence[str]], int], attempt: CloudAttempt,
                      selected: gate.AllModules | gate.TreeSelection, type_dirs: Sequence[str],
                      check_reuse: Callable[[], bool] | None,
                      deadline_part: bool = False, previous_part: Path | None = None) -> CloudDeclined | CloudCompleted:
    directory = attempt.directory
    command_job = attempt.gate_job
    dispatch = attempt.dispatch
    attempt.outcome_path = None
    assigned = isinstance(dispatch, AssignedCloudGate)
    deployment_path = directory / 'gate-deployment.json'
    head, tree = (ledger.text(identity, key) for key in ('commit', 'tree'))
    previous = read(current) if current.exists() else {}
    same_request = all(previous.get(key) == value for key, value in identity.items())
    resumed_part = previous if deadline_part and same_request else {}
    book = ledger.CostLedger(directory)
    folder = root / ledger.text(previous, 'attempt') if same_request else root / uuid4().hex
    result_path = folder / 'outcome.json'
    try:
        saved_result = read(result_path) if result_path.exists() else {}
    except (ValueError, KeyError, TypeError) as error:
        if not same_request or not isinstance(retry_missing_verdict(folder, book, str(error)), CloudMachineFailure):
            raise
        saved_result = read(result_path)
    if (same_request and saved_result.get('status') == SPLIT_REQUIRED
            and ('parts' in saved_result or (folder / 'split-plan.json').exists())
            and not split_gate_finished(root, folder)):
        attempt.identifier = folder.name
        return read_split(folder, saved_result)
    ended = same_request and saved_result.get('status') != 'complete' and book.path.exists() and any(
        row.attempt == folder.name and not ledger.gate_is_open(row)
        for row in book.read_snapshot().gate_reservations)
    launch_path = folder / 'launch.json'
    track_send = (same_request and saved_result.get('status') != 'complete'
                  and (deadline_part or bool(previous.get('retry_launch'))))
    launch = read(launch_path) if track_send and launch_path.is_file() else {}
    sent = 'arguments' in launch or 'instance' in launch
    no_verdict = saved_result.get('status') in (None, 'pending', 'fallback', gate_dispatch.AWS_CLOSED)
    lost_send = folder if sent and ended and no_verdict else None
    saved_request: dict[str, object] = {}
    if (same_request and lost_send is None and (not assigned or saved_result.get('status') == 'complete')
            and (folder / 'request.json').exists()):
        try:
            saved_request = read_saved_request(repo, folder / 'request.json', head, tree, selected,
                                              check_reuse=check_reuse, completed=saved_result.get('status') == 'complete')
        except IncompatibleSavedGateRequest:
            if not assigned and not settle_incompatible_attempt(folder, book, service):
                attempt.identifier = folder.name
                attempt.gate_job = _saved_gate_job(previous)
                return CloudDeclined('The incompatible cloud attempt has not ended')
            same_request = False
            ended = False
            folder = root / uuid4().hex
            result_path = folder / 'outcome.json'
            saved_result = {}
        except (OSError, ValueError, KeyError, TypeError):
            if not ended and saved_result.get('status') in (None, 'pending'):
                raise
    if same_request and saved_result.get('status') == 'complete' and not _outcome_imported(folder):
        try:
            request = saved_request
            saved_attempt = request.setdefault('attempt', folder.name)
            if (request.get('tree') != identity['tree'] or request.get('head') != identity['commit']
                    or saved_attempt != folder.name):
                raise ValueError('The saved request differs from the current cloud attempt')
            row = outcome_result(folder, saved_result)
        except (OSError, ValueError, KeyError, TypeError) as error:
            if isinstance(retry_missing_verdict(folder, book, str(error)), CloudMachineFailure):
                saved_result = read(result_path)
        else:
            attempt.identifier = folder.name
            attempt.gate_job = _saved_gate_job(previous)
            with cloud_attempt_slot(repo, folder / 'reservation.cgroup', attempt, command_job) as reservation:
                outcome = _complete_outcome(repo, folder, request, row, book, dispatch=dispatch)
                reservation.status = int(isinstance(outcome, CloudCompleted) and not outcome.run.passed)
            if not isinstance(outcome, CloudMachineFailure):
                return outcome
            saved_result = read(result_path)
    if not deployment_path.exists():
        return CloudDeclined('image or stack is absent', 'aws_closed')
    account = dispatch.binding.account_settings if isinstance(dispatch, AssignedCloudGate) else account_settings_path()
    home = conf.read(account).text('region')
    _ = gate_regions(home)
    deployment = gate_deployment(deployment_path, home)
    regional = ledger.rows(deployment, 'regions')[0]
    if not regional.get('image') or not regional.get('template'):
        return CloudDeclined('image or stack is absent', 'aws_closed')
    retrying = lost_send is not None or (same_request and saved_result.get('status') not in (
        'complete', 'fallback', gate_dispatch.AWS_CLOSED, gate_dispatch.RUN_WORD_REFUSED) and (
        bool(previous.get('retry_launch')) or retryable_cloud_failure(saved_result) is not RetryableCloudFailure.NONE))
    if not retrying and (ended or result_path.exists() and saved_result.get('status') != 'pending'):
        if same_request and sent and not ended:
            reason = ('The earlier AWS gate part box has not ended' if deadline_part
                      else 'The earlier AWS gate box has not ended')
            return CloudMachineFailure(reason)
        folder = root / uuid4().hex
        saved_request = {}
    elif same_request:
        attempt.gate_job = _saved_gate_job(previous)
    attempt.identifier = folder.name
    folder.mkdir(parents=True, exist_ok=True)
    retry_launch = ledger.mapping(previous.get('retry_launch', {})) if retrying else {}
    first_part = read(previous_part) if previous_part is not None else {}
    retry_state = previous if retrying else resumed_part
    retry_counts = retry_state or first_part
    attempt.interruptions = int(str(retry_counts.get('spot_interruptions', 0)))
    counted_interruption = str(retry_state.get('counted_interruption', ''))
    box_failures = int(str(retry_counts.get('box_failures', 0)))
    counted_box_failure = str(retry_state.get('counted_box_failure', ''))
    last_box_failure = str(retry_state.get('last_box_failure', ''))
    lost_boxes = (verified_lost_boxes(repo, root, ledger.rows(retry_state, LOST_BOXES), head, tree)
                  if LOST_BOXES in retry_state else [])
    evidence_passes = (gate_box.requested_module_passes(retry_state)
                       if mode is gate.SuiteMode.EVIDENCE and 'evidence_passes' in retry_state else None)
    first_part_losses = ledger.rows(first_part, LOST_BOXES) if LOST_BOXES in first_part else ()
    attempt.lost_verdict = any(box.get('missing_verdict') is True for box in (*first_part_losses, *lost_boxes))
    values = settings()
    retry_limit = values.whole('spot_interruption_retries')
    box_retry_limit = values.whole('box_failure_retries')
    retry_limit = min(retry_limit, int(str(retry_counts.get('spot_retry_limit', retry_limit))))
    box_retry_limit = min(box_retry_limit, int(str(retry_counts.get('box_retry_limit', box_retry_limit))))
    with cloud_attempt_slot(repo, folder / 'reservation.cgroup', attempt, command_job) as reservation:
        while True:
            state: dict[str, object] = {'attempt': folder.name, **identity,
                'gate_job': snapshot_codec.snapshot_value(attempt.gate_job),
                'spot_interruptions': attempt.interruptions, 'counted_interruption': counted_interruption,
                'retry_launch': retry_launch, 'spot_retry_limit': retry_limit,
                'box_failures': box_failures, 'counted_box_failure': counted_box_failure,
                'box_retry_limit': box_retry_limit, 'last_box_failure': last_box_failure, LOST_BOXES: lost_boxes}
            if evidence_passes is not None:
                state['evidence_passes'] = [entry.row() for entry in evidence_passes]
            save(current, state)
            result_path = folder / 'outcome.json'
            attempt.outcome_path = result_path
            result = read(result_path) if result_path.exists() else {}
            failure = retryable_cloud_failure(result)
            if folder == lost_send:
                # Reconciliation ended this send without a verdict. A new send needs another retry.
                failure = RetryableCloudFailure.LOST
                outcome = CloudMachineFailure('The AWS launch ended without a trusted verdict')
            elif failure is not RetryableCloudFailure.NONE:
                outcome = CloudMachineFailure(ledger.text(result, 'reason'))
            else:
                if not (folder / 'launch.json').exists():
                    if attempt.interruptions > retry_limit:
                        reservation.status = 0
                        return CloudMachineFailure('The Spot interruption retry limit is reached', 'aws_closed')
                    if box_failures > box_retry_limit:
                        reservation.status = 0
                        return CloudMachineFailure(f'The box failure retry limit is reached: {last_box_failure}', 'aws_closed')
                    # A retry launches a new box, so it reads the switch again.
                    switch = attempt_launch_switch(dispatch)
                    if not isinstance(switch, AwsOn):
                        reservation.status = 0
                        decline = CloudMachineFailure if attempt.interruptions or box_failures else CloudDeclined
                        return decline(cloud_gate_off_reason(switch), 'aws_closed')
                stop_timeout = controller_stop_timeout(values)
                command = gate_attempt_command('--worker', folder, directory, reservation.sidecar,
                                               dispatch=dispatch, stop_timeout=stop_timeout)
                saved_deployment = folder / 'deployment.json'
                attempt_deployment = read(saved_deployment) if saved_request and saved_deployment.is_file() else deployment
                request = saved_request or prepare(repo, folder, mode, module_time_limit_s, full=full,
                    selected=selected, gate_job=attempt.gate_job, source=gate_source.deployment_source(attempt_deployment),
                    type_dirs=type_dirs, check_reuse=check_reuse, evidence_passes=evidence_passes)
                if not saved_request:
                    keep_lost_passes(request, lost_boxes)
                if request['tree'] != identity['tree'] or request['head'] != identity['commit']:
                    raise GateRefused('The checkout changed between cloud attempts')
                if not accepts_suite_mode(repo, ledger.text(request, 'commit'), mode):
                    reservation.status = 0
                    return CloudDeclined(old_candidate_reason(mode), 'run_ends')
                if _saved_gate_job(request) != attempt.gate_job:
                    request['gate_job'] = state['gate_job']
                request['mode'] = mode.value
                request['full'] = full
                if isinstance(command_job, StepJob) and command_job.step == 'test-modules':
                    request['named_modules'] = True
                    request['split'] = True
                    request['module_time_limit_s'] = values.whole('lifetime_minutes') * 60
                if deadline_part:
                    request.update(split=True, deadline_part=True)
                if retry_launch:
                    request['retry_launch'] = retry_launch
                if lost_boxes:
                    # The Builds page tooltip shows the run time on each machine; this is when the new one began.
                    _ = request.setdefault('box_started_at', time.time())
                if isinstance(dispatch, AssignedCloudGate):
                    dispatch.bind_request(request)
                if isinstance(attempt.daily_limit, OutsideDailyLimit):
                    request[OUTSIDE_DAILY_LIMIT] = attempt.daily_limit.words
                for key in (BOX_TYPE_PIN, REGION_PIN):
                    _ = request.pop(key, None)
                publish_first_counter(reservation.sidecar, request)
                save(folder / 'request.json', request)
                save(saved_deployment, attempt_deployment)
                if isinstance(dispatch, AssignedCloudGate):
                    dispatch.journal.register(dispatch.binding.claim, dispatch.holder, folder)
                submit = partial(run_gate_controller, unit=gate_unit(folder), folder=folder,
                                 stop_timeout=stop_timeout, service=service, dispatch=dispatch)
                outcome = run_service(repo, folder, request, command, submit, book, dispatch=dispatch)
                if isinstance(outcome, CloudCompleted):
                    reservation.status = int(not outcome.run.passed)
                    return outcome
                result = read(result_path) if result_path.exists() else {}
                failure = retryable_cloud_failure(result)
            reservation.status = 0
            launch_path = folder / 'launch.json'
            if failure is RetryableCloudFailure.NONE:
                if (attempt.interruptions or box_failures) and (
                        not launch_path.exists() or not read(launch_path).get('instance')):
                    return CloudMachineFailure(outcome.reason, outcome.decline_kind)
                return outcome
            if folder != lost_send and not booking_terminated(folder, book):
                return CloudMachineFailure(outcome.reason)
            if not launch_path.is_file():
                return CloudMachineFailure(outcome.reason, 'aws_closed')
            if mode is gate.SuiteMode.EVIDENCE and evidence_passes is None:
                evidence_passes = gate_box.requested_module_passes(read(folder / 'request.json'))
                state['evidence_passes'] = [entry.row() for entry in evidence_passes]
            if failure in (RetryableCloudFailure.SPOT, RetryableCloudFailure.LOST):
                if counted_interruption != folder.name:
                    attempt.interruptions += 1
                    counted_interruption = folder.name
                    lost_boxes.append(box := lost_box(repo, folder, aws_ended=failure is RetryableCloudFailure.SPOT,
                                                     head=head, tree=tree))
                    if failure is RetryableCloudFailure.SPOT:
                        print(f'AWS ended a box; its passes were kept: {len(ledger.rows(box, "kept"))} modules.', flush=True)
                    else:
                        box['missing_verdict'] = True
                        attempt.lost_verdict = True
                        print(f'AWS gate lost a box without a trusted verdict. {outcome.reason}', flush=True)
            else:
                last_box_failure = outcome.reason
                if counted_box_failure != folder.name:
                    box_failures += 1
                    counted_box_failure = folder.name
                    lost_boxes.append(lost_box(repo, folder, aws_ended=False, head=head, tree=tree))
            launch = read(launch_path)
            next_variant = ledger.instant(launch, 'variant') + 1
            retry_launch = {key: launch[key] for key in ('variants', 'spot_price_reads', 'dropped_offers') if key in launch}
            retry_launch['variant'] = next_variant
            save(current, {**state, 'spot_interruptions': attempt.interruptions,
                           'counted_interruption': counted_interruption, 'retry_launch': retry_launch,
                           'box_failures': box_failures, 'counted_box_failure': counted_box_failure,
                           'last_box_failure': last_box_failure, LOST_BOXES: lost_boxes})
            if attempt.interruptions > retry_limit:
                return CloudMachineFailure('The Spot interruption retry limit is reached', 'aws_closed')
            if box_failures > box_retry_limit:
                return CloudMachineFailure(f'The box failure retry limit is reached: {last_box_failure}', 'aws_closed')
            if next_variant >= len(ledger.rows(launch, 'variants')):
                if failure is RetryableCloudFailure.BOX:
                    return CloudMachineFailure(f'Box failure: {last_box_failure}. No cloud capacity choice remains')
                return CloudMachineFailure('No cloud capacity choice remains')
            folder = root / uuid4().hex
            saved_request = {}
            attempt.identifier = folder.name
            attempt.gate_job = command_job
            attempt.outcome_path = None
            folder.mkdir()


def controller_stop_timeout(values: conf.ConfigRead) -> float:
    return values.number('termination_timeout_s') + 2 * values.number('api_timeout_s')


def service_command(module: str, arguments: Sequence[str], unit: str) -> list[str]:
    """Build the GPU trial command with its configured timeout."""
    return controller_service_command(module, arguments, unit, stop_timeout=controller_stop_timeout(settings()))


def controller_service_command(module: str, arguments: Sequence[str], unit: str, *, stop_timeout: float,
                               paired: bool = False, start_only: bool = False) -> list[str]:
    """Use the installed scaler environment for each gate controller."""
    credential = str(admin_secrets.credentials_file())
    configuration = ['--setenv=CONF_DIR=' + os.environ['CONF_DIR']] if 'CONF_DIR' in os.environ else []
    owner = ['--setenv=' + name + '=' + value for name, value in admission_records.owner_environment().items()]
    cleanup: list[str] = []
    if '--cleanup' not in arguments and '--reconcile' not in arguments:
        if paired:
            folder = arguments[arguments.index('--paired-worker') + 1]
            cleanup_arguments = ['--paired-cleanup', folder]
        else:
            cleanup_arguments = ['--cleanup' if value == '--worker' else value for value in arguments]
        command = shlex.join(controller_argv(module, cleanup_arguments))
        cleanup = ['--property=ExecStopPost=' + command.replace('%', '%%').replace('$', '$$')]
    launch = ['--no-block'] if start_only else ['--wait', '--pipe']
    return ['systemd-run', '--user', *launch, '--collect', '--unit=' + unit,
            '--setenv=AWS_SHARED_CREDENTIALS_FILE=' + credential,
            *configuration, *owner, *cleanup,
            '--property=KillMode=' + ('mixed' if paired else 'control-group'), '--property=UMask=0077',
            '--property=TimeoutStopSec=' + str(stop_timeout),
            '--property=UnsetEnvironment=AWS_ACCESS_KEY_ID AWS_SECRET_ACCESS_KEY AWS_SESSION_TOKEN AWS_CONFIG_FILE AWS_PROFILE',
            '--working-directory=' + str(Path.home() / '.claude'), *controller_argv(module, arguments)]


def controller_argv(module: str, arguments: Sequence[str]) -> list[str]:
    """Run a gate worker or cleanup through the shared fork server, which holds the imported code once."""
    if module != 'scripts.aws_target.cloud_gate' or not {'--worker', '--cleanup'} & set(arguments):
        return [sys.executable, '-m', module, *arguments]
    waiter = Path(__file__).with_name('gate_fork_waiter.py')
    return [sys.executable, '-I', '-S', str(waiter), '--memory-max-mib',
            str(settings().whole('fork_server_memory_max_mib')), module, *arguments]


def run_gate_controller(command: Sequence[str], unit: str, folder: Path, stop_timeout: float,
                        service: Callable[[Sequence[str]], int], *,
                        dispatch: AssignedCloudGate | UnassignedCloudGate = UNASSIGNED_CLOUD_GATE) -> int:
    @contextmanager
    def registration() -> Generator[None]:
        if isinstance(dispatch, AssignedCloudGate):
            with dispatch.journal.lock(wait=False) as access:
                if access is LockResult.BUSY:
                    raise process_stop.GateControllerBusy('The AWS worker holds the dispatch lock')
                try:
                    _ = dispatch.journal.require_open(dispatch.binding.claim, dispatch.holder)
                except ledger.LedgerUnavailable as error:
                    raise process_stop.GateControllerBusy(str(error)) from error
                yield
        else:
            yield

    def start(controller: process_stop.GateController) -> int:
        registration = [f'--setenv={process_stop.GATE_CONTROLLER_ENV}={controller.record}',
                        f'--description={controller.description}']
        return service([*command[:2], *registration, *command[2:]])

    return process_stop.GateController.submit(unit, stop_timeout, folder, start, registration=registration())


NO_SCALER_RESULT = 'The scaler service has no final result'


def booking_terminated(folder: Path, book: ledger.CostLedger) -> bool:
    return book.path.exists() and any(row.attempt == folder.name and isinstance(row.state, ledger.GateTerminated)
                                      for row in book.read_snapshot().gate_reservations)


def run_service(repo: Path, folder: Path, request: dict[str, object], command: Sequence[str],
                service: Callable[[Sequence[str]], int], book: ledger.CostLedger, *,
                dispatch: AssignedCloudGate | UnassignedCloudGate = UNASSIGNED_CLOUD_GATE) -> CloudDeclined | CloudCompleted:
    launch = folder / 'launch.json'
    result = folder / 'outcome.json'
    archive = folder / gate_source.SOURCE_ARCHIVE
    private_source = request.get('source_form') == gate_source.SOURCE_FORM

    def discard_unstarted_archive() -> None:
        if not archive.is_file():
            return
        try:
            with exclusive(folder / 'controller.lock', wait=False) as access:
                if access is LockResult.BUSY or launch.exists():
                    return
                rows = book.read_snapshot().gate_reservations if book.path.exists() else ()
                if not any(row.attempt == folder.name and ledger.gate_is_open(row) for row in rows):
                    discard_source_archive(folder)
        except (OSError, ledger.LedgerUnavailable) as error:
            print(f'Gate source archive cleanup failed. {error}', file=sys.stderr)

    # The service owns every AWS call. The session only reads local evidence.
    try:
        if private_source and not launch.exists() and not archive.is_file():
            gate_source.archive(repo, folder, gate_source.request_commits(request))
        _ = service(command)
    except (process_stop.GateControllerRegistrationFailed, process_stop.GateControllerStopFailed) as error:
        print(str(error), file=sys.stderr, flush=True)
        if not isinstance(error, process_stop.GateControllerCleanupUnconfirmed):
            if not result.exists() or read(result).get('status') != 'complete':
                if booking_terminated(folder, book):
                    return retry_missing_verdict(folder, book, NO_SCALER_RESULT)
                raise GateRefused(NO_SCALER_RESULT) from None
    finally:
        if private_source:
            with cancellation.defer_cleanup_signals():
                discard_unstarted_archive()
    if not result.exists():
        if booking_terminated(folder, book):
            return retry_missing_verdict(folder, book, NO_SCALER_RESULT)
        return CloudDeclined(NO_SCALER_RESULT)
    try:
        outcome = read(result)
    except (ValueError, KeyError, TypeError) as error:
        return retry_missing_verdict(folder, book, str(error))
    if outcome.get('status') == SPLIT_REQUIRED:
        return read_split(folder, outcome)
    if outcome.get('status') == gate_dispatch.RUN_WORD_REFUSED:
        return CloudDeclined(ledger.text(outcome, 'reason'), 'run_ends')
    if outcome.get('status') == gate_dispatch.AWS_CLOSED:
        return CloudDeclined(ledger.text(outcome, 'reason'), 'aws_closed')
    if outcome.get('status') != 'complete':
        reason = ledger.text(outcome, 'reason')
        if retryable_cloud_failure(outcome) is not RetryableCloudFailure.NONE:
            return CloudMachineFailure(reason)
        if booking_terminated(folder, book):
            return retry_missing_verdict(folder, book, reason)
        return CloudDeclined(reason)
    try:
        row = outcome_result(folder, outcome)
    except (OSError, ValueError, KeyError, TypeError) as error:
        return retry_missing_verdict(folder, book, str(error))
    return _complete_outcome(repo, folder, request, row, book, dispatch=dispatch)


def _complete_outcome(repo: Path, folder: Path, request: dict[str, object],
                      row: dict[str, object], book: ledger.CostLedger, *,
                      dispatch: AssignedCloudGate | UnassignedCloudGate = UNASSIGNED_CLOUD_GATE) -> CloudDeclined | CloudCompleted:
    try:
        validate_result(row, request)
        head = ledger.text(request, 'head')
        mode = ledger.text(request, 'mode')
        guest_error = ledger.text(row, 'error') if row.get('verdict') == 'error' else ''
        record = None
        if guest_error:
            job = gate.GateJobResult('runner', 'aws-guest', 1, 0, guest_error, kind=gate.GateJobKind.RUNNER_FAILURE)
            run = gate.GateRun((*kept_jobs(request), job), 0, 0)
        else:
            selection = gate_box.completion_selection(mode, split=request.get('split') is True)
            run = gate_box.decode_run(row['gate'])
            run, box_record = join_kept_passes(request, run, result_record(row, run))
            record = {**box_record, 'selection': selection}
        completed = CloudCompleted(run)
    except (OSError, ValueError, KeyError, TypeError) as error:
        return retry_missing_verdict(folder, book, str(error))
    if gate.checked_git(repo, 'rev-parse', 'HEAD') != head:
        return CloudDeclined('The checkout changed during the cloud attempt')
    if run.reused_modules or mode == gate.SuiteMode.EVIDENCE.value:
        try:
            tree, dirty = working_tree(repo)
            if tree != request['tree'] or dirty:
                return CloudDeclined('Module inputs changed during the cloud attempt')
        except (GateRefused, OSError, ValueError, subprocess.SubprocessError) as error:
            return CloudDeclined(str(error))
    if isinstance(dispatch, AssignedCloudGate):
        if request.get('placement_claim') != dispatch.binding.claim.claim_id:
            return CloudDeclined('The verdict names a different AWS claim')
    if record is not None and request.get('deadline_part') is True:
        print((folder / 'gate.log').read_text(), end='', flush=True)
        return CloudPartCompleted(run, folder, record)
    if isinstance(dispatch, AssignedCloudGate):
        dispatch.outcome = completed
    if record is None:
        # The caller marks the whole split plan after a part ends the gate.
        if request.get('deadline_part') is not True:
            save(folder / 'imported.json', {'id': 'gate-' + folder.name})
        print(f'AWS gate failed: {guest_error}', file=sys.stderr, flush=True)
        return completed
    if mode == gate.SuiteMode.EVIDENCE.value:
        record['step'] = mode
        if not run.time_limit_report:
            record['reason'] = 'evidence run'
    import_record(folder, {**row, 'record': record, 'gate': gate_box.encode_run(completed.run)})
    log = (folder / 'gate.log').read_text()
    print(log, end='', flush=True)
    if mode == gate.SuiteMode.EVIDENCE.value and run.deadline_waiting:
        names = ', '.join(sorted(module.name for module in run.deadline_waiting))
        print(f'The evidence run is incomplete.\nModules that did not run\n{names}', flush=True)
    if mode == gate.SuiteMode.GATE.value and not request.get('split'):
        for job in kept_jobs(request):
            print(f'Gate module: {job.name} run', flush=True)
    if not run.passed or any(job.returncode for job in run.executions):
        outcomes = run.module_outcomes()
        if outcomes and outcomes != read_module_outcomes(log):
            print('\n' + report_module_outcomes(outcomes), flush=True)
    return completed


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    group = parser.add_mutually_exclusive_group(required=True)
    _ = group.add_argument('--worker', type=Path)
    _ = group.add_argument('--cleanup', type=Path)
    _ = group.add_argument('--reconcile', action='store_true')
    _ = group.add_argument('--check-request', nargs=2, metavar=('JOURNAL', 'CLAIM_ID'),
                           help='print the state of the saved request holder')
    _ = parser.add_argument('--directory', type=Path)
    _ = parser.add_argument('--sidecar', type=Path, help='required with --worker and --cleanup')
    _ = parser.add_argument('--settings', type=Path)
    _ = parser.add_argument('--placement-journal', type=Path)
    _ = parser.add_argument('--cleanup-submission', action='store_true', help=argparse.SUPPRESS)
    args = parser.parse_args()
    check = cast(list[str] | None, args.check_request)
    if check is not None:
        record_path, claim_id = check
        try:
            _, outcome = check_aws_gate_request(AwsGateRequestWait(claim_id, Path(record_path)))
        except (OSError, ValueError, KeyError, TypeError) as error:
            parser.error(str(error))
        print('result ready' if isinstance(outcome, CloudCompleted) else outcome)
        return 0
    directory = cast(Path | None, args.directory)
    if directory is None:
        parser.error('the following arguments are required: --directory')
    settings_path = cast(Path | None, args.settings) or account_settings_path()
    sidecar = cast(Path | None, args.sidecar)
    reconcile = cast(bool, args.reconcile)
    if sidecar is None and not reconcile:
        parser.error('--worker and --cleanup require --sidecar')

    def gate_worker(dispatch: gate_dispatch.GateDispatchRecord | UnassignedCloudGate = UNASSIGNED_CLOUD_GATE) -> GateWorker:
        configuration = conf.read(settings_path)
        api = AwsCli(configuration.text('credentials_profile'), configuration.text('region'), settings().number('api_timeout_s'))
        # The reconcile step publishes no progress, so it has no sidecar.
        return GateWorker(api, ledger.CostLedger(directory), settings_path, sidecar or Path(os.devnull), dispatch=dispatch,
                          launch_cleanup=SERVICE_CLEANUP)

    if reconcile:
        with ledger_writer(directory):
            gate_worker().reconcile()
        return 0
    cleanup = cast(Path | None, args.cleanup)
    cleanup_submission = cast(bool, args.cleanup_submission)
    folder = cleanup if cleanup is not None else cast(Path, args.worker)
    with ledger_writer(directory), control_lock(folder):
        if (cleanup is None or cleanup_submission) and not process_stop.start_gate_controller():
            return 1
        if cleanup is not None:
            with cancellation.defer_cleanup_signals():
                if not cleanup_folder(folder, gate_worker()):
                    return 1
                process_stop.record_gate_controller_cleanup()
                return 0
        journal_path = cast(Path | None, args.placement_journal)
        if journal_path is None:
            return execute_gate_worker(folder, gate_worker)
        journal = gate_dispatch.GateDispatchJournal(journal_path)
        with journal.lock():
            dispatch = journal.read()
            if (dispatch.state != "prelaunch" or folder not in dispatch.folders
                    or (directory, settings_path) != (dispatch.binding.directory, dispatch.binding.account_settings)):
                return 0
            return execute_gate_worker(folder, lambda: gate_worker(dispatch))


def execute_gate_worker(folder: Path, worker: Callable[[], GateWorker]) -> int:
    outcome_path = folder / 'outcome.json'
    if outcome_path.exists() and read(outcome_path).get('status') != 'pending':
        return 0
    request = read(folder / 'request.json')
    word = request.get('mode', '')
    try:
        _ = gate.SuiteMode(word)
    except ValueError:
        reason = f"The tested commit sends the run word '{word}', which main does not read. Merge main first."
        save(outcome_path, {'status': gate_dispatch.RUN_WORD_REFUSED, 'reason': reason})
        print(reason, file=sys.stderr, flush=True)
        return 0
    if (request.get('source_form') == gate_source.SOURCE_FORM and not (folder / 'launch.json').exists()
            and not (folder / gate_source.SOURCE_ARCHIVE).is_file()):
        save(outcome_path, {'status': 'fallback', 'reason': 'The gate source archive is absent'})
    else:
        _ = worker().execute(folder, request, read(folder / 'deployment.json'), outcome_path=outcome_path)
    return 0


def begin_assigned_gate(assignment: placement.PlacementAssignment) -> AssignedCloudGate:
    """Record the caller in the journal that the queue supplied."""
    start = process_start(os.getpid())
    if not isinstance(start, Started):
        raise gate.AwsGateTookNoRun('The AWS gate caller has no readable process identity')
    holder = placement.ClaimHolderIdentity(store.host_name(), os.getpid(), start.start)
    sidecar = os.environ.get('BUILDLOG_PLACEMENT_SIDECAR')
    if not sidecar:
        raise gate.AwsGateTookNoRun('The AWS gate placement has no sidecar')
    try:
        binding = gate_dispatch.GateDispatchBinding.read(gate_dispatch.gate_dispatch_binding_path(Path(sidecar)))
        if binding.claim != placement.assigned_claim_reference(assignment):
            raise ValueError('The AWS binding names a different claim')
        dispatch = AssignedCloudGate(binding, holder)
        dispatch.journal.begin(binding, holder)
        return dispatch
    except (OSError, ValueError) as error:
        raise gate.AwsGateTookNoRun(f'The AWS prelaunch record is unavailable. {error}') from error


def authorize_assigned_gate(assignment: placement.PlacementAssignment, dispatch: AssignedCloudGate) -> None:
    claim = dispatch.binding.claim
    try:
        authorization = admission_client.consume_permission(
            wire.ConsumePermission(admission_client.request_id(), assignment, claim, dispatch.holder))
    except (OSError, wire.AdmissionUnavailable) as error:
        raise gate.AwsGateTookNoRun(f'The AWS launch permission is unavailable. {error}') from error
    if isinstance(authorization, wire.DispatchStatus):
        if isinstance(authorization.permission, placement.PermissionConsumed):
            raise gate.AwsGateLaunchPending(f'The AWS launch permission was consumed. {authorization.reason}')
        settled = dispatch.journal.settle(claim, dispatch.holder)
        if isinstance(settled, placement.DispatchPathPending):
            raise gate.AwsGateLaunchPending(settled.reason)
        raise gate.AwsGateTookNoRun(f'The queue refused AWS launch permission. {authorization.reason}')
    if (authorization.assignment, authorization.claim) != (assignment, claim):
        raise gate.AwsGateTookNoRun('The AWS launch permission differs from the request')
    dispatch.item = authorization.item or admission_records.MISSING_ITEM


def alert_unknown_verdict(dispatch: AssignedCloudGate) -> None:
    claim = dispatch.binding.claim.claim_id
    alert_gate_fault(f'aws-gate-unknown-{claim}', f'AWS gate claim {claim} ended without a classified verdict.')


def route(repo: Path, *, mode: gate.SuiteMode, full: bool, module_time_limit_s: float,
                   assignment: placement.PlacementAssignment, selected: gate.AllModules | gate.TreeSelection = gate.ALL_MODULES,
                   gate_job: StepJob | GateJobNotRecorded = GATE_JOB_NOT_RECORDED,
                   type_dirs: Sequence[str] = (), daily_limit: DailyLimitScope = COUNTED_IN_DAILY_LIMIT,
                   reuse_saved_passes: bool = True) -> gate.GateRun:
    """Use the assignment once and report its verdict or its lack of a verdict."""
    dispatch = begin_assigned_gate(assignment)
    settlement = None
    with gate.unwind_aws_gate_on_interrupt(), ExitStack() as settlement_signals:
        report = True
        try:
            try:
                authorize_assigned_gate(assignment, dispatch)
            except gate.AwsGateLaunchPending:
                report = False
                alert_unknown_verdict(dispatch)
                raise
            except gate.AwsGateTookNoRun:
                report = False
                raise
            outcome = run(repo, mode=mode, full=full, module_time_limit_s=module_time_limit_s,
                          selected=selected, gate_job=gate_job, dispatch=dispatch, type_dirs=type_dirs,
                          daily_limit=daily_limit, reuse_saved_passes=reuse_saved_passes)
            # Enter the mask inside the try so a signal during entry still reports.
            settlement_signals.enter_context(cancellation.defer_cleanup_signals())
            if not isinstance(dispatch.outcome, CloudCompleted):
                dispatch.outcome = outcome
        finally:
            if report:
                settlement = report_assigned_gate(assignment, dispatch)
    assert settlement is not None
    outcome = dispatch.outcome
    if isinstance(outcome, CloudMachineFailure) and settlement != 'no launch':
        raise AwsGateUnavailable(f'The AWS gate could not complete. {outcome.reason}')
    if isinstance(settlement, placement.DispatchPathPending):
        if isinstance(outcome, CloudCompleted):
            reason = ' '.join(settlement.reason.split())
            print(f'AWS gate settlement remains open. {reason}', file=sys.stderr, flush=True)
            return outcome.run
        alert_unknown_verdict(dispatch)
        raise gate.AwsGateLaunchPending(f'{settlement.reason}. {outcome.reason}')
    if isinstance(outcome, CloudCompleted):
        return outcome.run
    if settlement == 'no launch':
        if outcome.decline_kind == 'run_ends':
            raise GateRequestRefused(outcome.reason)
        raise gate.AwsGateTookNoRun(f'AWS gate took no run. {outcome.reason}')
    alert_unknown_verdict(dispatch)
    raise gate.AwsGateLaunchPending(f'The AWS gate result is unknown. {outcome.reason}')


@cancellation.defer_cleanup_signals()
def report_assigned_gate(assignment: placement.PlacementAssignment, dispatch: AssignedCloudGate
                         ) -> gate_dispatch.GateDispatchSettlement | placement.DispatchPathPending:
    claim = dispatch.binding.claim
    outcome = dispatch.outcome
    settled = dispatch.journal.settle(claim, dispatch.holder)
    path = settled if isinstance(settled, placement.DispatchPathPending) else placement.DispatchPathSettled()
    evidence = (execution_identity.ExecutionNotStarted() if settled == 'no launch'
                else execution_identity.ExecutionEvidenceUnavailable('AWS gate dispatch', time.time()))
    run_ends = isinstance(outcome, CloudDeclined) and outcome.decline_kind == 'run_ends'
    if isinstance(outcome, CloudCompleted):
        disposition = placement.AttemptCompleted(int(not outcome.run.passed))
    elif run_ends:
        disposition = placement.AttemptCancelled(outcome.reason)
    elif settled == 'no launch':
        kind = outcome.decline_kind if isinstance(outcome, CloudDeclined) else 'temporary'
        disposition = placement.PrelaunchRefused(f'AWS gate took no run. {outcome.reason}', kind)
    elif isinstance(outcome, CloudMachineFailure):
        disposition = placement.AWS_GATE_MACHINE_FAILURE
    elif isinstance(settled, placement.DispatchPathPending):
        disposition = placement.AttemptDeclined(outcome.reason)
    else:
        disposition = placement.AttemptCancelled(outcome.reason)
    try:
        _ = admission_client.report_execution(wire.ExecutionReport(
            admission_client.request_id(), assignment, claim, evidence, disposition, path,
            aws_run_word_refused=run_ends))
    except (OSError, wire.AdmissionUnavailable) as error:
        print(f'Cannot report the AWS gate result to the queue. {error}', file=sys.stderr, flush=True)
    return settled


if __name__ == '__main__':
    raise SystemExit(main())
