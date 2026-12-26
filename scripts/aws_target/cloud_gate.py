"""Run cloud gates through a scaler service and retain each attempt locally."""
from __future__ import annotations
try:
    with open(__file__[:__file__.rfind("/") + 1] + "../lib/package_root.py") as _package_root: exec(_package_root.read(), {"__file__": _package_root.name})
except FileNotFoundError:
    pass

import argparse
from collections import Counter
from collections.abc import Callable, Generator, Iterable, Mapping, Sequence
from concurrent.futures import ThreadPoolExecutor, wait
from contextlib import AbstractContextManager, ExitStack, closing, contextmanager, nullcontext, suppress
from copy import copy
from dataclasses import asdict, dataclass, field, replace
from datetime import UTC, datetime
from decimal import Decimal
from enum import StrEnum
from functools import cache, partial
import gzip
import json
from math import ceil, nextafter
import os
from pathlib import Path
import shlex
import shutil
import sqlite3
import stat
from statistics import median
import subprocess
import sys
from tempfile import TemporaryDirectory
import time
import zlib
from typing import Final, Literal, TextIO, cast, final, get_args

from scripts.aws_target import (admin_secrets, gate_box, gate_dispatch, gate_source, gate_wait, key_refusal, launch_watch, ledger,
    machines, run_cost, s3_presign, style_tools)
from scripts.aws_target.aws_cli import AwsCli, AwsUnavailable, aws_error_code
from scripts.aws_target.s3_presign import AwsServiceFailure as AwsServiceFailure, aws_down as aws_down
from scripts.aws_target.box_log import (BoxLog as BoxLog, BoxPage, ModuleProgress as ModuleProgress, log_box_use as log_box_use,
    log_cloud_progress as log_cloud_progress, log_progress as log_progress)
from scripts.aws_target.spot_notice import spot_notice_code as spot_notice_code
from scripts.aws_target.controller_lock import control_lock
from scripts.aws_target.config import (AwsOn, SpotPolicy, account_settings_path, cloud_gate_launch_switch,
    cloud_gate_off_reason, default_gate_types, gate_spot_policy, lane_spot_policy, read_settings, trial_spot_policy)
from scripts.aws_target.daily_limit import COUNTED_IN_DAILY_LIMIT, OUTSIDE_DAILY_LIMIT, daily_limit_scope
from scripts.aws_target.gate_pin import saved_pin
from scripts.aws_target.launch_watch import (NO_CLOUD_CAPACITY_CHOICE as NO_CLOUD_CAPACITY_CHOICE,
    NO_LIVE_SPOT_OFFER as NO_LIVE_SPOT_OFFER, NO_REGIONAL_SPOT_CAPACITY as NO_REGIONAL_SPOT_CAPACITY,
    capacity_error as capacity_error, launch_error_code as launch_error_code)
from scripts.aws_target.ledger import SPOT_INTERRUPTION_CODES as SPOT_INTERRUPTION_CODES
from scripts.aws_target.run_cost import GateLaunchVariant as GateLaunchVariant
from scripts.build_queue import cloud_progress, placement, remote_use, snapshot_codec
from scripts.lib import cancellation, limit_stops, process_stop, user_zone
from scripts.build_targets import target_config
from scripts.buildlog import index as buildlog_index, store
from scripts.message import send_budget, send_result, session_send
from scripts.lib import conf
from scripts.build_queue.admission_jobs import GATE_JOB_NOT_RECORDED, GateJobNotRecorded, StepJob
from scripts.lib.process_start import process_start, Started, Unreadable
from scripts.lib.atomic_file import prepared_replacement, sync_folder, write_text_atomic
from scripts.lib import file_lock
from scripts.lib.file_lock import LockResult, exclusive, exclusive_within
from scripts.lib.free_memory import release_free_memory
from scripts.build_queue import admission_records
from scripts.production.gate_modules import GateRefused
from scripts.test_times import gate_record
from scripts.production import gate_routes
from scripts.aws_target.gate_availability import (CPU_TRIAL_VCPUS as CPU_TRIAL_VCPUS,
    GateQuotaCapacity, gate_quota_capacity as gate_quota_capacity, read as read, settings as settings)

from scripts.aws_target.controller_lock import ledger_writer

LEDGER_WRITER_PROTOCOL = 3


@dataclass(frozen=True)
class CloudDeclined:
    """AWS took no run; the decline kind says what the decline closes."""
    reason: str
    decline_kind: placement.DeclineKind = 'temporary'


class _CargoUploadDeclined(Exception):
    def __init__(self, decline: CloudDeclined) -> None:
        super().__init__(decline.reason)
        self.decline: CloudDeclined = decline


def alert_gate_fault(key: str, message: str) -> None:
    """Send one alert for this AWS gate fault."""
    from scripts.production import duty_alert, staff

    try:
        values = conf.read_or_repository('lint')
        recipient = duty_alert.recipient(staff.Duty.AWS_GATE_FAULTS)
        command = session_send.session_send_argv(recipient.address, sender='AWS gate', lint_settings=values, once_key=key,
                                                 urgent=False)
        result = subprocess.run(command, input=recipient.message(message), capture_output=True, text=True, check=False,
                                timeout=send_budget.seconds(values.number('sweep_sender_timeout_seconds')))
        outcome = send_result.send_outcome(result.returncode, result.stdout)
        if isinstance(outcome, send_result.ConfirmedSendOutcome) and outcome.header.outcome in (
                'sent', 'kept', 'queued', 'skipped'):
            return
        diagnostic = f'AWS gate alert did not reach {recipient.address} (exit {result.returncode})'
    except (OSError, ValueError, subprocess.SubprocessError) as error:
        diagnostic = f'AWS gate alert failed ({type(error).__name__})'
    if sys.stderr is not None:
        with suppress(OSError, ValueError):
            print(diagnostic, file=sys.stderr, flush=True)


def worker_declined(declined: CloudDeclined) -> dict[str, object]:
    """Save the worker decline so the queue reads its kind even when an old tree relays only the reason."""
    status = {'temporary': 'fallback', 'aws_closed': gate_dispatch.AWS_CLOSED,
              'run_ends': gate_dispatch.RUN_WORD_REFUSED}[declined.decline_kind]
    return {'status': status, 'reason': declined.reason}


@dataclass(frozen=True)
class UnassignedCloudGate:
    """The cloud gate obtains a slot through legacy admission."""


UNASSIGNED_CLOUD_GATE = UnassignedCloudGate()


@dataclass(frozen=True)
class RegionalLiveSpotRead:
    region: str
    seconds: float
    used: bool
    prices: tuple[ledger.RegionalSpotPrice, ...] = ()


# The downloaded box result; outcome.json names this file and holds no second copy.
RESULT_FILE = 'remote-result.json'
RESULT_READ_CHARACTERS = 256 * 1024
GATE_SOURCE_UPLOAD_LOCK = 'cloud-gate-source-upload.lock'
GATE_REQUEST_EXPIRED_BEFORE_LAUNCH = 'The gate request expired before launch'
NO_SCALER_RESULT = 'The scaler service has no final result'


@dataclass(frozen=True)
class Upload:
    key: str
    path: Path
    kind: Literal['input', 'cargo-style'] = 'input'


class StylePackFailed(ValueError):
    pass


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


CPU_TRIAL_MODE: Final = 'cpu-gate-trial'
CPU_TRIAL_OFFER_RATE: Final = 'spot_offer_usd_per_hour'


LIFETIME_LIMIT = limit_stops.ConfigLimit('cloud_gate', 'lifetime_minutes')
ESTIMATE_HEADROOM_PERCENT_KEY: Final = 'estimate_headroom_percent'


def record_gate_stop(attempt: str, limit: limit_stops.ConfigLimit, value: Callable[[], float], work: str) -> None:
    """Record the stop and alert the builds team if the record fails."""
    try:
        amount = value()
    except (OSError, ValueError) as error:
        result = limit_stops.StopNotSaved(str(error))
    else:
        result = limit_stops.save_stop(limit, amount, work)
    if isinstance(result, limit_stops.StopNotSaved):
        result.report(limit, work)
        alert_gate_fault(f'aws-gate-stop-record-{attempt}',
                         f'AWS gate {attempt} could not save the stop record for {limit.name()}: {result.reason}')


def record_lifetime_stop(request: dict[str, object], stop: str) -> None:
    """Record when the lifetime limit stops work or prevents a gate launch."""
    attempt = ledger.text(request, 'attempt')
    record_gate_stop(attempt, LIFETIME_LIMIT, lambda: settings().whole(LIFETIME_LIMIT.key),
                     f"cloud gate attempt {attempt}: {stop}")


def rank_live_gate_offers(
    variants: Sequence[GateLaunchVariant], prices: Mapping[GateLaunchVariant, Decimal],
    offer_policy: SpotPolicy, placement: run_cost.GatePlacement,
    pauses: Mapping[ledger.GateCapacityPair, run_cost.CapacityPause], quotas: GateQuotaCapacity, values: conf.ConfigRead, *,
    launch_placements: dict[GateLaunchVariant, dict[str, object]] | None = None,
    dropped_offers: dict[tuple[str, str, str], dict[str, object]] | None = None,
) -> list[GateLaunchVariant]:
    """Rank priced offers within the cap. Put offers in a capacity pause last."""
    ranked = machines.ranked_offers(prices, offer_policy.types, offer_policy.cap,
        instance_type=lambda variant: variant.instance_type, price=prices.__getitem__)
    quota_fit = {variant for variant in placement.eligible(variants) if variant in prices
                 and (variant.region, variant.zone) not in placement.interrupted_zones
                 and not quotas.fit(variant, values).full}
    if dropped_offers is not None:
        ranked_keys = {(row.region, row.instance_type, row.zone) for row in ranked if row in quota_fit}
        for variant in variants:
            region, size, zone = variant.region, variant.instance_type, variant.zone
            key = (region, size, zone)
            if key in ranked_keys or key in dropped_offers:
                continue
            if (size, region) in placement.expired_types:
                reason = 'expired_run'
            elif (size, region) in placement.slow_box_seconds:
                reason = 'slow_median'
            elif (region, zone) in placement.interrupted_zones:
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


def save(path: Path, row: dict[str, object]) -> None:
    write_text_atomic(path, json.dumps(row, sort_keys=True) + '\n')


@final
class _GateResultReader:
    """Decode a gate result one row at a time. Leave out the test output and the module records.

    The outputs and the records are most of the file. Each row is decoded, so a damaged row is an error.
    """

    def __init__(self, stream: TextIO) -> None:
        self._stream: TextIO = stream
        self._text: str = ''
        self._at: int = 0
        self._decoder: json.JSONDecoder = json.JSONDecoder()

    def read(self) -> dict[str, object]:
        gate = {'jobs': partial(self._rows, _job_without_output), 'executions': partial(self._rows, _job_without_output)}
        record = {'modules': partial(self._rows, None)}
        result = ledger.mapping(self._object({'gate': partial(self._object, gate), 'record': partial(self._object, record)}))
        if self._next():
            raise ValueError('The cloud gate result has data after its end')
        return result

    def _fill(self) -> bool:
        # A longer read each time keeps the decode of one long row linear.
        more = self._stream.read(max(RESULT_READ_CHARACTERS, len(self._text) - self._at))
        self._text = self._text[self._at:] + more
        self._at = 0
        return bool(more)

    def _next(self) -> str:
        """Return the next character that is not a space. Return no text at the end."""
        while True:
            while self._at < len(self._text):
                if (character := self._text[self._at]) not in ' \t\r\n':
                    return character
                self._at += 1
            if not self._fill():
                return ''

    def _take(self, expected: str) -> str:
        character = self._next()
        if not character or character not in expected:
            raise ValueError(f'The cloud gate result is damaged: expected {" or ".join(expected)}')
        self._at += 1
        return character

    def _value(self) -> object:
        _ = self._next()
        while True:
            damage: json.JSONDecodeError | None = None
            try:
                value, end = cast(tuple[object, int], self._decoder.raw_decode(self._text, self._at))
            except json.JSONDecodeError as error:
                damage = error
            else:
                # A number can continue in the next read, also after a point or an exponent mark.
                if end < len(self._text) and self._text[end] in ' \t\r\n,:]}':
                    self._at = end
                    return value
            if not self._fill():
                raise ValueError('The cloud gate result is damaged or incomplete') from damage

    def _object(self, readers: Mapping[str, Callable[[], object]]) -> object:
        if self._next() != '{':
            return self._value()
        self._at += 1
        fields: dict[str, object] = {}
        if self._next() == '}':
            self._at += 1
            return fields
        while True:
            key = self._value()
            if not isinstance(key, str):
                raise ValueError('The cloud gate result is damaged: expected a field name')
            _ = self._take(':')
            fields[key] = readers.get(key, self._value)()
            if self._take(',}') == '}':
                return fields

    def _rows(self, keep: Callable[[object], object] | None) -> object:
        if self._next() != '[':
            return self._value()
        self._at += 1
        kept: list[object] = []
        if self._next() == ']':
            self._at += 1
            return kept
        while True:
            row = self._value()
            if keep is not None:
                kept.append(keep(row))
            if self._take(',]') == ']':
                return kept


def _job_without_output(value: object) -> object:
    """Keep the fields that prove one job. Leave out its output and its test times."""
    if not isinstance(value, dict):
        return value
    row = cast(dict[str, object], value)
    if 'output' in row:
        row['output'] = ''
    if isinstance(times := row.get('times'), dict):
        row['times'] = {key: field for key, field in cast(dict[str, object], times).items() if key in ('tests_run', 'reason')}
    return row


def read_gate_result(path: Path) -> dict[str, object]:
    """Read the fields that prove a gate result. The file keeps the outputs and the records."""
    with path.open(encoding='utf-8') as stream:
        return _GateResultReader(stream).read()


def save_result_receipt(path: Path, received_at: float) -> None:
    """Add the receipt time to a saved result without a decode of the result."""
    with (path.open('rb') as source,
          prepared_replacement(path, b'', mode=stat.S_IMODE(os.fstat(source.fileno()).st_mode)) as pending):
        with pending.open('r+b') as target:
            shutil.copyfileobj(source, target)
            end = target.tell()
            while end and (target.seek(end - 1), target.read(1))[1] in b' \t\r\n':
                end -= 1
            _ = target.seek(max(0, end - 1))
            if target.read(1) != b'}':
                raise ValueError('The saved cloud gate result has no end')
            _ = target.seek(end - 1)
            _ = target.write(f', "result_received_at": {json.dumps(received_at)}}}\n'.encode())
            _ = target.truncate()
            target.flush()
            os.fsync(target.fileno())
        _ = pending.replace(path)
        sync_folder(path.parent)


def read_guest_result(path: Path, limit: int = 512 * 1024 * 1024, *,
                      decode: Callable[[Path], dict[str, object]] = read) -> dict[str, object]:
    """Read legacy JSON or a gzip stream. Keep the local result in JSON for recovery.

    >>> with TemporaryDirectory() as directory:
    ...     path = Path(directory) / RESULT_FILE
    ...     raw = b'{"tests": 3}'
    ...     for data in (raw, gzip.compress(raw)):
    ...         _ = path.write_bytes(data)
    ...         assert read_guest_result(path, len(raw)) == {"tests": 3}
    ...         assert path.read_bytes() == raw
    ...     _ = path.write_bytes(gzip.compress(raw))
    ...     read_guest_result(path, len(raw) - 1)
    Traceback (most recent call last):
    ...
    ValueError: The cloud gate result exceeds the size limit
    """
    with path.open('rb') as source:
        if source.peek(2)[:2] != b'\x1f\x8b':
            return decode(path)
        mode = stat.S_IMODE(os.fstat(source.fileno()).st_mode)
        with prepared_replacement(path, b'', mode=0o600) as pending:
            try:
                with gzip.GzipFile(fileobj=source, mode='rb') as stream, pending.open('wb') as target:
                    remaining = limit
                    while block := stream.read(min(1 << 20, remaining + 1)):
                        remaining -= len(block)
                        if remaining < 0:
                            raise ValueError('The cloud gate result exceeds the size limit')
                        _ = target.write(block)
                    target.flush()
                    os.fchmod(target.fileno(), mode)
                    os.fsync(target.fileno())
            except (gzip.BadGzipFile, EOFError, zlib.error) as error:
                raise ValueError('Invalid compressed cloud gate result') from error
            result = decode(pending)
            _ = pending.replace(path)
            sync_folder(path.parent)
            return result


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
    transition = row.get('StateTransitionReason')
    stop_started_at = None
    if isinstance(transition, str) and '(' in transition:
        with suppress(ValueError):
            stamp = datetime.strptime(transition.rpartition('(')[2], '%Y-%m-%d %H:%M:%S GMT)')
            stop_started_at = int(stamp.replace(tzinfo=UTC).timestamp())
    return ledger.GateRuntimeObservation(at, cast(ledger.InstanceState, state), reason, stop_started_at)


def termination_observations(reply: dict[str, object], at: int) -> dict[str, ledger.GateRuntimeObservation]:
    """Read shutdown and termination observations from the AWS reply."""
    observations: dict[str, ledger.GateRuntimeObservation] = {}
    with suppress(ledger.LedgerUnavailable):
        for row in ledger.rows({'TerminatingInstances': reply.get('TerminatingInstances', [])}, 'TerminatingInstances'):
            observed = runtime_observation(row, at, state_field='CurrentState')
            if observed is not None and observed.state in ('shutting-down', 'terminated'):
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


def _is_full_gate(gate_job: StepJob | GateJobNotRecorded, mode: str) -> bool:
    return run_cost.is_full_gate_step(gate_job.step) if isinstance(gate_job, StepJob) else mode == 'gate'


def saved_gate_job(record: dict[str, object]) -> StepJob | GateJobNotRecorded:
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
    journal = ledger.CPU_JOURNAL if row.get('mode') == CPU_TRIAL_MODE else launch_watch.JOURNAL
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
        self.gate_job: StepJob | GateJobNotRecorded = saved_gate_job(request)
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

    def calls(self) -> tuple[ledger.GateAwsCliCall, ...]:
        return tuple(self._pending)

    def facts(self, evidence: str) -> _WaitFacts:
        return _WaitFacts(self.started_at, tuple(self._steps), tuple(self._cost_locks), evidence)

    def restore(self, calls: Iterable[ledger.GateAwsCliCall], facts: _WaitFacts) -> None:
        """Continue the timings of the program that this process ran before its wait."""
        self.started_at = facts.started_at
        self._pending[:0] = calls
        self._steps[:0] = facts.steps
        self._cost_locks[:0] = facts.cost_locks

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


def not_sent(reason: str) -> bool:
    """A connect failure means AWS never received the request."""
    return any(code in reason for code in ('Could not connect to the endpoint', 'EndpointConnectionError'))


def definite_refusal(reason: str) -> bool:
    return 'An error occurred (' in reason and not aws_down(reason)


def safe_launch_reason(reason: str, links: dict[str, str]) -> str:
    for url in gate_box.signed_urls(links):
        query = url.partition('?')[2].partition('#')[0]
        reason = reason.replace(url, '[URL removed]').replace(query, '[URL removed]')
    return reason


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
    booking_pending: bool = False

    @property
    def termination_confirmed(self) -> bool:
        return not self.pending and not self.skipped


@dataclass(frozen=True)
class GateCleanupAttempt:
    reservation: ledger.GateReservation
    launch: dict[str, object]
    launch_record_checked: bool
    launch_record_read: bool = False


@dataclass(frozen=True)
class UncertainGateLaunch:
    reservation: ledger.GateReservation
    regions: tuple[str, ...]
    filter: str


def cleanup_service_error_code(error: AwsUnavailable) -> str:
    return error.code if isinstance(error, AwsServiceFailure) else aws_error_code(error)


def instance_not_found(error: AwsUnavailable) -> bool:
    code = cleanup_service_error_code(error) or str(error).partition(':')[0]
    return code == 'InvalidInstanceID.NotFound'


def cleanup_error_message(operation: str, error: Exception) -> str:
    code = cleanup_service_error_code(error) if isinstance(error, AwsUnavailable) else ''
    return f'paired cleanup: {operation}: {code or type(error).__name__}'


def booking_close_pending_message(cause: str) -> str:
    return f'AWS cleanup is confirmed. The booking close is pending: {cause}.'


def report_empty_launch(expires: int) -> None:
    with suppress(OSError, ValueError, OverflowError):
        end = datetime.fromtimestamp(expires, user_zone.user_zone())
        process_stop.GateCleanupNotice.save(expires, f'No machine was found. The booking stays until {end:%H:%M}.')


def cleanup_folder(folder: Path, worker: GateWorker, *,
                   on_empty: Callable[[int], None] = lambda _: None) -> bool:
    """Clean one gate folder or all module folders in a trial."""
    paths = [folder / 'request.json'] if (folder / 'request.json').exists() else sorted(folder.glob('*/request.json'))
    complete = cleanup_requests(paths, worker, on_empty=on_empty)
    if complete and paths:
        discard_source_archive(folder)
    return complete


def queued_cargo(request: dict[str, object]) -> bool:
    return request.get('task') == 'cargo' and 'placement_claim' in request


def python_gate(request: dict[str, object]) -> bool:
    return request.get('task') not in ('paired', 'cargo')


def discard_source_archive(folder: Path) -> None:
    try:
        (folder / 'cargo' / gate_source.SOURCE_ARCHIVE).unlink(missing_ok=True)
        (folder / gate_source.SOURCE_ARCHIVE).unlink(missing_ok=True)
    except OSError as error:
        print(f'Gate source archive cleanup failed. {error}', file=sys.stderr)


def discard_settled_source_archive(folder: Path, book: ledger.CostLedger, attempt: str) -> None:
    try:
        if ((folder / gate_source.SOURCE_ARCHIVE).is_file()
                and (row := book.read_gate_booking(attempt)) is not None and not ledger.gate_is_open(row)):
            discard_source_archive(folder)
    except (OSError, ledger.LedgerUnavailable) as error:
        print(f'Gate source archive cleanup failed. {error}', file=sys.stderr)


def cleanup_requests(paths: Sequence[Path], worker: GateWorker, *,
                     on_empty: Callable[[int], None] = lambda _: None) -> bool:
    """Clean only the attempts in the selected request files."""
    attempts: list[GateCleanupAttempt] = []
    complete = True
    for path in paths:
        try:
            attempt = ledger.text(read(path), 'attempt')
            reservation = worker.book.read_gate_booking(attempt)
            if reservation is not None:
                launch: dict[str, object] = {}
                launch_record_read = False
                if isinstance(reservation.cleanup, ledger.GateCleanupNotStarted):
                    with suppress(FileNotFoundError):
                        launch = read(path.parent / 'launch.json')
                        launch_record_read = True
                attempts.append(GateCleanupAttempt(reservation, launch, True, launch_record_read))
        except (OSError, ValueError, KeyError, TypeError) as error:
            print('gate cleanup: ' + str(error), file=sys.stderr)
            complete = False
    if len(paths) == 1 and complete:
        return cleanup_attempts(attempts, worker, on_empty=on_empty)
    return cleanup_attempts(attempts, worker) and complete


def cleanup_attempts(attempts: Sequence[GateCleanupAttempt], worker: GateWorker, *,
                     on_empty: Callable[[int], None] = lambda _: None) -> bool:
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
            elif 'arguments' in launch or (reservation.client_token and not item.launch_record_read):
                token = (ledger.text(ledger.mapping(launch['arguments']), 'ClientToken') if 'arguments' in launch
                         else reservation.client_token)
                uncertain.append(UncertainGateLaunch(reservation, (region,), 'Name=client-token,Values=' + token))
            elif item.launch_record_read or item.launch_record_checked:
                worker.book.resolve_gate(reservation.attempt, ledger.GateAbsent(int(worker.clock())),
                    expected_owner=reservation.owner, settings_path=worker.settings_path,
                    unsent_client_token=reservation.client_token if item.launch_record_read else None)
            else:
                regions = (reservation.region,) if reservation.region else tuple(settings().words('regions'))
                uncertain.append(UncertainGateLaunch(reservation, regions, 'Name=tag:GateAttempt,Values=' + reservation.attempt))
        except (OSError, ValueError, KeyError, TypeError, subprocess.SubprocessError) as error:
            print('gate cleanup: ' + str(error), file=sys.stderr)
            complete = False
    progress = worker.request_terminations(boxes, deadline)
    boxes = progress.pending
    complete = complete and not progress.skipped
    booking_pending = progress.booking_pending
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
                    booking_pending = booking_pending or progress.booking_pending
                    found = True
                    break
            else:
                if launch.regions and not all_lookups_after_expiry:
                    on_empty(reservation.expires)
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
    return complete and confirmed.termination_confirmed and not (booking_pending or confirmed.booking_pending)


@dataclass(frozen=True)
class GateStartupUnmeasured:
    """No saved run measures the time from a launch reply to the tests."""


def _gate_history() -> sqlite3.Connection:
    """Open the current index, else the newest older complete one with the same gate tables.

    A schema change starts a rebuild of about one hour. The older complete index keeps the times in that hour.
    With no such index, the callers have no known times.
    """
    def newest() -> Path:
        path = buildlog_index.complete_gate_index_in(store.root())
        if not isinstance(path, Path):
            raise sqlite3.OperationalError('No complete build log index has the gate tables')
        return path

    return buildlog_index.open_selected(newest)


def gate_startup_seconds(directory: Path, now: float, window_seconds: int) -> float | GateStartupUnmeasured:
    """Measure the median time from a launch reply to the start of tests."""
    try:
        launched: dict[str, float] = {}
        for at, attempt in ledger.GateSpendingReader(directory).startup_launches(now - window_seconds, now):
            _ = launched.setdefault('gate-' + attempt, at)
        if not launched:
            return GateStartupUnmeasured()
        with closing(_gate_history()) as connection:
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
        with closing(_gate_history()) as connection:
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
        with closing(_gate_history()) as connection:
            rows = cast(list[tuple[float | None]], connection.execute(_SLOW_MODULE_SECONDS_SQL,
                {'keys': json.dumps(keys), 'vcpus': vcpus, 'count': count}).fetchall())
    except (OSError, sqlite3.Error):
        return {}
    return {module: wall for module, (wall,) in zip(modules, rows, strict=True) if wall is not None}


def _full_gate_seconds(vcpus: int, affected: dict[str, float]) -> float:
    """Measure whole AWS test runs. Exclude type checks alone and results from earlier boxes."""
    jobs = gate_routes.whole_machine_jobs(conf.read('gate').number('whole_machine_jobs_per_cpu'), vcpus)
    count = conf.read_or_repository('test_times').whole('slowest.claude_commands.runs')
    try:
        with closing(_gate_history()) as connection:
            rows = cast(list[tuple[str, float]], connection.execute("""
                SELECT r.id, r.wall_s FROM gate_runs AS r
                WHERE r.vcpus = ? AND r.max_jobs = ? AND r.status = 0 AND r.aborted = 0
                  AND r.selection = 'full' AND r.step = 'gate' AND r.wall_s > 0 AND r.modules_run > 0
                  AND r.src LIKE ?
                  AND EXISTS (SELECT 1 FROM gate_modules WHERE run_id = r.id AND suite != 'types')
                  AND NOT EXISTS (SELECT 1 FROM gate_modules WHERE run_id = r.id AND module_started_at IS NULL)
                ORDER BY r.started_at DESC, r.id DESC LIMIT ?
            """, (vcpus, jobs, f'{store.CLOUD_GATE_PLACE}/%', count)).fetchall())
            if not rows:
                return 0.0
            duration = median(wall for _, wall in rows)
            if not affected:
                return duration
            modules = cast(list[tuple[str]], connection.execute("""
                SELECT DISTINCT 'scripts/' || suite || '/' || module FROM gate_modules
                WHERE run_id IN (SELECT value FROM json_each(?))
            """, (json.dumps([run for run, _ in rows]),)).fetchall())
    except (OSError, sqlite3.Error):
        return 0.0
    # Include new selected modules in both totals. Use the same peak history for both groups.
    omitted = [module for module, in modules if module not in affected]
    if len(omitted) == len(modules):
        return 0.0
    other = slow_module_seconds(omitted, vcpus)
    if len(other) != len(omitted):
        return 0.0
    selected_s = sum(affected.values())
    return duration * selected_s / (selected_s + sum(other.values()))


def module_run_estimate(seconds: Sequence[float], vcpus: int, factor: float, *, full_run_s: float = 0.0) -> float:
    estimate_s = max(max(seconds), full_run_s or sum(seconds) / vcpus) if seconds else 0.0
    return estimate_s * factor


@dataclass(frozen=True)
class InlineCleanup:
    """The launch cleans due attempts in its own process before it reserves."""


@dataclass(frozen=True)
class ServiceCleanup:
    """The launch starts the reconcile service for due attempts and does not wait for it (List 781)."""


INLINE_CLEANUP: Final = InlineCleanup()
SERVICE_CLEANUP: Final = ServiceCleanup()
type LaunchCleanup = InlineCleanup | ServiceCleanup


@dataclass(frozen=True)
class _LaunchInputs:
    candidates: tuple[GateLaunchVariant, ...]
    prices: tuple[RegionalLiveSpotRead, ...]
    credentials: s3_presign.SigningKey = field(repr=False)


@dataclass
class _GateStart:
    owner: ledger.GateWorkerOwner | ledger.GateOwnerUnknown | None = None
    client_token: str = ''
    inputs: _LaunchInputs | Literal['serial'] = 'serial'
    uploads_pending: bool = False


_GATE_ATTEMPT_ERRORS = (OSError, ValueError, KeyError, TypeError, AwsUnavailable, subprocess.SubprocessError)


@dataclass(frozen=True)
class _WaitFacts:
    """The controller facts that the wait program carries as text for the resumed controller."""
    started_at: float
    steps: tuple[ledger.GateLocalStep, ...]
    cost_locks: tuple[ledger.GateCostLedgerLock, ...]
    # The JSON object that a failed outcome adds.
    evidence: str


@dataclass
class _GatePoll:
    watch: gate_wait.BoxWatch
    owner: ledger.GateWorkerOwner
    interruption_code: str = ''
    result_seen_at: int | None = None
    guest_error: bool = False
    running_seen: bool = False
    outcome: dict[str, object] | None = None

    def completed(self) -> dict[str, object]:
        return {'status': 'complete', 'instance': self.watch.instance, 'result_file': RESULT_FILE}

    def failure(self, error: Exception, *, paired: bool) -> dict[str, object]:
        if isinstance(error, ledger.GateCleanupInProgress):
            if not paired and self.guest_error:
                return self.completed()
        else:
            if not paired and self.result_seen_at is not None:
                return self.completed()
            if self.interruption_code:
                return {'status': 'interrupted', 'reason': str(error), 'interruption_code': self.interruption_code}
            if not paired and isinstance(error, (GateMachineLost, OSError, AwsUnavailable, subprocess.SubprocessError)):
                return {'status': RetryableCloudFailure.LOST.value, 'reason': admin_secrets.redact(str(error))}
        return {'status': 'fallback', 'reason': str(error)}


@final
class GateWorker:
    """Own one durable launch, result transfer, and confirmed termination."""
    def __init__(self, api: AwsCli, book: ledger.CostLedger, settings_path: Path, sidecar: Path, *,
                 clock: Callable[[], float] = time.time, pause: Callable[[float], None] = time.sleep,
                 dispatch: gate_dispatch.GateDispatchRecord | UnassignedCloudGate = UNASSIGNED_CLOUD_GATE,
                 launch_cleanup: LaunchCleanup = INLINE_CLEANUP, cpu_trial_type: str = '',
                 handoff: gate_wait.Handoff | gate_wait.LoopInProcess = gate_wait.LOOP_IN_PROCESS,
                 start_launch_watch: Callable[[Path], None] = lambda _: None) -> None:
        self.api = api
        self.artifacts = s3_presign.Reader(api, self._credentials)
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
        self.handoff = handoff
        self.cpu_trial_type = cpu_trial_type
        self.start_launch_watch = start_launch_watch
        self.size_vcpus: int = 0
        self.spot: remote_use.SpotRetry | remote_use.NoSpotRetry = remote_use.NoSpotRetry()
        self.kept_modules: int = 0
        self.price_read_evidence: tuple[dict[str, object], ...] = ()
        self.dropped_offer_evidence: dict[tuple[str, str, str], dict[str, object]] = {}
        self.launch_unknown: dict[str, object] | None = None
        # A resumed controller has this evidence from the program that launched the box.
        self.launch_evidence: dict[str, object] | None = None
        self._cli_timing: _GateAttemptCliTimings | _NoGateCliTiming = _NoGateCliTiming()

    def regional_api(self, region: str) -> AwsCli:
        if region not in self.apis:
            self.apis[region] = self.api.in_region(region)
        return self.apis[region]

    def page(self) -> BoxPage:
        return BoxPage(str(self.sidecar), self.size_vcpus, self.box_region, self.box_zone, self.spot, self.kept_modules)

    def publish_log(self, folder: Path) -> BoxLog:
        return self.page().publish_log(folder, self.clock())

    def publish_use(self) -> None:
        self.page().publish_use(BoxLog(), self.clock())

    def charges(self) -> None:
        """Use the saved bills; a gate makes no Cost Explorer read, so the hourly refresh is the only paid read."""
        _ = self.book.saved_charges(self.settings_path)

    def upload(self, bucket: str, item: Upload, remaining_s: float) -> None:
        """Give the large cargo-style pack the remaining launch time. Keep the usual limit for each other input."""
        style = item.kind == 'cargo-style'
        if style and remaining_s <= 0:
            raise AwsUnavailable('No launch time remains for the cargo-style upload')
        try:
            _ = self.api.call('put-object', '--bucket', bucket, '--key', item.key, '--body', str(item.path), service='s3api',
                              timeout_s=remaining_s if style else self.api.timeout_s)
        except _GATE_ATTEMPT_ERRORS as error:
            if style:
                # An AWS error does not name the object. Keep its text first, because launch_error_code reads the start.
                raise AwsUnavailable(f'{error} (cargo-style upload)') from error
            raise

    def upload_all(self, bucket: str, uploads: Sequence[Upload], remaining_s: float) -> None:
        """Write the launch inputs at the same time; the box reads them only after run-instances."""
        with ThreadPoolExecutor(max_workers=max(1, len(uploads))) as pool:
            writes = [pool.submit(self.upload, bucket, item, remaining_s) for item in uploads]
        for write in writes:
            write.result()

    def upload_current_files(self, folder: Path, request: dict[str, object], deployment: dict[str, object],
                             remaining: Callable[[], float]) -> bool:
        """Return False if the pack has no upload time left."""
        bucket = ledger.text(deployment, 'bucket')
        uploads = self._uploads(folder, request)
        pack_count = 2 if request.get('task') == 'cargo' else 1
        packs, inputs = uploads[:pack_count], uploads[pack_count:]
        remaining_s = remaining()

        def check_cargo_upload() -> None:
            if queued_cargo(request):
                permission = self.launch_switch(request)
                if isinstance(permission, CloudDeclined):
                    raise _CargoUploadDeclined(permission)

        def upload_input(item: Upload) -> None:
            with self._launch_access(request, deployment):
                check_cargo_upload()
                self.upload(bucket, item, remaining_s)

        def upload_pack(key: str, path: Path) -> bool:
            state = target_config.build_targets_state_root()
            state.mkdir(parents=True, exist_ok=True)
            # A smaller result margin can extend the deadline during the wait.
            while (wait_s := remaining()) > 0:
                with exclusive_within(state / GATE_SOURCE_UPLOAD_LOCK, wait_s) as access:
                    if access is LockResult.BUSY:
                        continue
                    with self._launch_access(request, deployment):
                        seconds = remaining()
                        if seconds <= 0:
                            return False
                        check_cargo_upload()
                        _ = self.api.call('put-object', '--bucket', bucket, '--key', key, '--body', str(path),
                                          service='s3api', timeout_s=max(self.api.timeout_s, seconds))
                    return True
            return False

        def upload_packs() -> bool:
            return all(upload_pack(item.key, item.path) for item in packs)

        with ThreadPoolExecutor(max_workers=1 + len(inputs)) as pool:
            writes = [pool.submit(upload_input, item) for item in inputs]
            source = pool.submit(upload_packs)
        for write in writes:
            write.result()
        return source.result()

    def download(self, bucket: str, key: str, path: Path) -> bool:
        return self.artifacts.download(bucket, key, path)

    def terminate(self, attempt: str, instance: str, owner: ledger.GateWorkerOwner, *,
                  result_seen_at: int | ledger.GateResultNotReceived = ledger.GATE_RESULT_NOT_RECEIVED) -> str | None:
        targets = ledger.GateCleanupTargets(self.box_region, (instance,))
        with self.book.gate_cleanup_transaction() as transaction:
            cleanup = transaction.mark(attempt, owner, targets, result_seen_at=result_seen_at)
        if isinstance(cleanup, ledger.GateTerminated):
            return None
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
                            response = termination_observations(reply, int(self.clock())).get(instance)
                            if response is not None:
                                self.record_spot_pause(attempt, owner, response.reason_code)
                                record_gate_runtime(self.book, attempt, instance, response)
                                if response.state == 'terminated':
                                    termination = response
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
                            return None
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
                    return None
                if failure is not None:
                    raise GateTerminationUnconfirmed(cleanup_error_message(operation, failure)) from None
                raise GateTerminationUnconfirmed('Termination is unconfirmed; the expiry function still owns cleanup') from None
        finally:
            if not confirmed:
                self.report_unconfirmed_termination(self.box_region, {state})
        return self.settle_gate(attempt, ledger.GateTerminated(int(self.clock()), instance), owner, deadline,
                                cleanup=targets, observation=termination, instance_not_found=not_found)

    def settle_gate(self, attempt: str, outcome: ledger.GateAbsent | ledger.GateTerminated,
                    owner: ledger.GateWorkerOwner | ledger.GateOwnerUnknown, deadline: float, *,
                    cleanup: ledger.GateCleanupTargets | ledger.GateCleanupNotStarted = ledger.GATE_CLEANUP_NOT_STARTED,
                    observation: ledger.GateRuntimeObservation | None = None, instance_not_found: bool = False,
                    unsent_launch_path: Path | None = None, unsent_client_token: str = '') -> str | None:
        """Retry the local close with the same owner and end evidence."""
        pause_s = settings().number('result_poll_s')
        lock_wait = ledger.LedgerLockDeadline(time.monotonic() + max(0, deadline - self.clock()), pause_s)
        while True:
            try:
                if unsent_launch_path is not None:
                    with suppress(FileNotFoundError):
                        launch = read(unsent_launch_path)
                        if 'arguments' in launch or 'instance' in launch:
                            return 'the launch may have reached AWS'
                elif self.clock() >= deadline:
                    return 'the cleanup deadline expired before the booking could close'
                self.book.resolve_gate(attempt, outcome, expected_owner=owner, cleanup=cleanup, observation=observation,
                    instance_not_found=instance_not_found,
                    unsent_client_token=unsent_client_token if unsent_launch_path is not None else None,
                    lock_wait=lock_wait, settings_path=self.settings_path)
                return None
            except (ledger.GateCleanupSuperseded, ledger.GateCleanupInProgress):
                if unsent_launch_path is not None:
                    return 'another worker owns the booking cleanup'
                raise
            except ledger.LedgerLockBusy as error:
                return str(error)
            except ledger.SpendingInputsChanged:
                cause = 'spending inputs changed through the cleanup deadline'
                remaining = deadline - self.clock()
                if remaining <= 0:
                    return cause
                self.pause(min(pause_s, remaining))
                if self.clock() >= deadline:
                    return cause

    def settle_unlaunched(self, folder: Path, request: dict[str, object], start: _GateStart) -> None:
        """Preserve the original decline if the booking cannot close."""
        if start.owner is None:
            return
        try:
            _ = self.settle_gate(ledger.text(request, 'attempt'), ledger.GateAbsent(int(self.clock())),
                start.owner, ledger.instant(request, 'expires'), unsent_launch_path=folder / 'launch.json',
                unsent_client_token=start.client_token)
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
        booking_pending = False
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
                    cause = self.settle_gate(box.attempt, ledger.GateTerminated(int(self.clock()), primary),
                        box.owner, deadline, cleanup=box.targets, observation=observation,
                        instance_not_found=len(box.targets.instances) == 1 and
                        (observation is None or observation.state != 'terminated'))
                    if cause is not None:
                        message = booking_close_pending_message(cause)
                        print(f'gate cleanup for {box.attempt}: {message}', file=sys.stderr)
                        booking_pending = True
                    continue
                except ledger.GateCleanupSuperseded as error:
                    print('gate cleanup: ' + str(error), file=sys.stderr)
                    skipped = True
                    continue
                except (OSError, ValueError, KeyError, TypeError) as error:
                    print('paired cleanup: ' + str(error), file=sys.stderr)
            pending.append(box)
        return GateTerminationProgress(pending, skipped, booking_pending)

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
        booking_pending = False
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
            booking_pending = booking_pending or progress.booking_pending
        return GateTerminationProgress(pending, skipped, booking_pending)

    def confirm_terminations(self, boxes: Sequence[GateTermination], deadline: float) -> GateTerminationProgress:
        """Record confirmed terminations under one shared deadline."""
        values = settings()
        poll_seconds = values.number('result_poll_s')
        confirmed: dict[str, set[str]] = {box.targets.region: set() for box in boxes}
        observations: dict[str, dict[str, ledger.GateRuntimeObservation]] = {region: {} for region in confirmed}
        pending = list(boxes)
        skipped = False
        booking_pending = False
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
                booking_pending = booking_pending or progress.booking_pending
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
        return GateTerminationProgress(pending, skipped, booking_pending)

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
        if isinstance(key_refusal.read(self.book.directory), key_refusal.KeyRefused):
            raise AwsUnavailable(key_refusal.REFUSED_REASON)
        with ledger_writer(self.book.directory):
            _ = cleanup_attempts(self._due_cleanup_attempts(), self)

    def _due_cleanup_attempts(self) -> list[GateCleanupAttempt]:
        attempts: list[GateCleanupAttempt] = []
        for reservation in self.book.read_open_gate_evidence().gate_reservations:
            if not self.cleanup_due(reservation):
                continue
            launch: dict[str, object] = {}
            checked = False
            launch_record_read = False
            if (isinstance(reservation.cleanup, ledger.GateCleanupNotStarted)
                    and isinstance(reservation.owner, ledger.GateWorkerOwner)):
                folder = Path(reservation.owner.folder)
                launch_path = folder / 'launch.json'
                try:
                    with suppress(FileNotFoundError):
                        launch = read(launch_path)
                        launch_record_read = True
                    checked = (folder / 'request.json').exists()
                except (OSError, ValueError, RecursionError) as error:
                    detail = ' '.join(str(error).split())
                    print(f'Gate cleanup could not read {launch_path}: {detail}', file=sys.stderr)
                    continue
            attempts.append(GateCleanupAttempt(reservation, launch, checked, launch_record_read))
        return attempts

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
            append_launch(self.book.directory, row, gate_job=saved_gate_job(request))

    def record_launch(self, request: dict[str, object], size: str, zone: str,
                      result: Literal['launched', 'refused', 'finished', 'expired'],
                      reason: str = '', *, gate_s: float = 0, launch: dict[str, object] | None = None,
                      launched_at: float | None = None, launch_confirmed: bool = False) -> None:
        error_code = launch_error_code(reason)
        now = self.clock()
        row: dict[str, object] = {'time': now, 'attempt': request['attempt'], 'instance_type': size,
            'vcpus': self.size_vcpus, 'result': result,
            'mode': CPU_TRIAL_MODE if self.cpu_trial_type else str(request['mode']), 'region': self.box_region,
            **saved_pin(request).fields()}
        if request.get('unit'):
            from scripts.buildlog.aws_costs import recorded_unit
            row['unit'] = recorded_unit(request['unit'])
        if result != 'finished' and self.price_read_evidence:
            row['spot_price_reads'] = self.price_read_evidence
        if result == 'finished':
            row['gate_s'] = gate_s
        else:
            row.update({'availability_zone': zone, 'error_code': error_code, 'reason': reason})
        if launch is not None:
            row.update({key: launch[key] for key in ('cheapest_zone', 'skipped_capacity_pauses', 'dropped_offers') if key in launch})
        if launched_at is not None:
            row['launched_at'] = launched_at
        if result == 'launched':
            row['launch_confirmed'] = launch_confirmed
        self.append_launch_event(request, row)
        if result == 'refused' or launch_confirmed:
            try:
                self.start_launch_watch(self.book.directory)
            except (OSError, subprocess.SubprocessError) as error:
                print(f'Cloud gate could not start the launch watch ({type(error).__name__})', file=sys.stderr)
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
                      dropped_offers: dict[tuple[str, str, str], dict[str, object]] | None = None,
                      placement: run_cost.GatePlacement | None = None) -> list[GateLaunchVariant]:
        """Prefer available capacity, then a type with few runs, then the lowest Spot USD per hour, then the type order.

        Live offers use the configured price cap. Other full runs prefer types with too few finished full runs.
        Named runs and runs outside the daily limit keep the price order.
        Skip variants with a latest expiry or a median box time above max_gate_minutes.
        Without a placement from the controller, read it from the launch history."""
        values = settings()
        types = default_gate_types(values)
        def type_rank(variant: GateLaunchVariant) -> int:
            return types.index(variant.instance_type) if variant.instance_type in types else len(types)
        policy = conf.read(self.settings_path)
        max_age = policy.whole('price_max_age_seconds')
        quota_pause_seconds = values.whole('capacity_pause.maximum_seconds')
        cap = values.whole('max_gate_minutes')
        if placement is None:
            with self._cli_timing.step('read_launch_history'):
                reader = ledger.GateSpendingReader(self.book.directory)
                source = (reader.read_launch_history() if request_expiry is None else
                          reader.read_ranking_launch_history(request_expiry, self.clock))
            placement = read_gate_placement(source, variants, mode, values, policy, self.api.region, self.clock())
        now = self.clock()
        # A saved placement can be older than the request, so an ended pause no longer counts.
        pauses = {pair: pause for pair, pause in placement.capacity_pauses.items() if pause.ends_at > now}
        eligible: list[GateLaunchVariant] = []
        for variant in placement.eligible(variants):
            if (variant.region, variant.zone) not in placement.interrupted_zones:
                eligible.append(variant)
            elif deferred_spot_variants is not None:
                deferred_spot_variants.append(variant)
        offered = {(variant.instance_type, variant.region) for variant in variants}
        for size, region in sorted(placement.expired_types & offered):
            print(f'Cloud gate skips {size} in {region}: its latest run expired without a final result.', flush=True)
        for (size, region), box in sorted(placement.slow_box_seconds.items()):
            if (size, region) in offered:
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
            ranked = rank_live_gate_offers(variants, prices, live_policy, placement, pauses, quotas, values,
                                           launch_placements=launch_placements, dropped_offers=dropped_offers)
            for variant in ranked:
                if (variant.region, variant.instance_type, variant.zone) in pauses:
                    print(f'Cloud gate tries {variant.instance_type} in {variant.zone} last during the capacity pause.',
                          flush=True)
            return ranked
        full_run = _is_full_gate(gate_job, mode)
        min_runs = values.whole('min_runs_per_instance_type') if full_run and not outside_daily_limit else 0
        type_runs = Counter(placement.finished_runs)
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
        if queued_cargo(request):
            from scripts.build_targets import target_config

            if isinstance(key_refusal.read(self.book.directory), key_refusal.KeyRefused):
                return CloudDeclined(key_refusal.REFUSED_REASON, 'aws_closed')

            try:
                lane = target_config.enabled_lane_limit(conf.read('build_targets'), 'cargo-aws', 'cargo-liner')
                if not target_config.lane_count(lane):
                    return CloudDeclined('The Cargo lane is closed', 'aws_closed')
            except conf.Unusable as error:
                return CloudDeclined(str(error), 'aws_closed')
            return AwsOn()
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
        self.record_launch(request, size, self.box_zone, 'launched', launch=launch, launched_at=launch_epoch(launch_time),
                           launch_confirmed=True)
        save_launched_instance(path, launch, instance, launch_time)
        self.book.resolve_gate(attempt, ledger.GateRunning(instance), instance_type=size)
        if observation := runtime_observation(instances[0], int(self.clock())):
            record_gate_runtime(self.book, attempt, instance, observation)
        return instance

    def launch(self, folder: Path, request: dict[str, object], deployment: dict[str, object]) -> str | CloudDeclined:
        start = _GateStart()
        try:
            outcome = self._launch(folder, request, deployment, start)
        except Exception:
            self.settle_unlaunched(folder, request, start)
            raise
        if isinstance(outcome, CloudDeclined):
            self.settle_unlaunched(folder, request, start)
        return outcome

    def _launch(self, folder: Path, request: dict[str, object], deployment: dict[str, object],
                start: _GateStart) -> str | CloudDeclined:
        attempt = ledger.text(request, 'attempt')
        mode = ledger.text(request, 'mode')
        booking = self.book.require_gate_launchable(attempt)
        if start.owner is None:
            start.owner = booking.owner
        expires = ledger.instant(request, 'expires')
        # The launch deadline includes its endpoint. The booking and request exclude theirs.
        last_valid_send = nextafter(min(expires, booking.expires), -float('inf'))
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
        if refusal := pin.off_box_refusal(values):
            return CloudDeclined(refusal, 'aws_closed')
        paired = request.get('task') == 'paired'
        if self.cpu_trial_type:
            offer_policy = cpu_trial_policy(values, self.cpu_trial_type)
        elif queued_cargo(request):
            offer_policy = lane_spot_policy('cargo-aws.cargo-liner', values)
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
                return CloudDeclined('The stack allows no configured gate type; run deploy.py up', 'aws_closed')
        allowed = cpu_trial_variants(deployment, self.cpu_trial_type) if self.cpu_trial_type else deployed.variants
        variants: Sequence[GateLaunchVariant] = tuple(variant for variant in allowed if pin.admits(variant))
        if not variants and not resuming:
            return CloudDeclined(f'No deployed gate subnet matches {pin.words()}', 'aws_closed')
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
        history_mode = CPU_TRIAL_MODE if self.cpu_trial_type else mode
        saved_placement = request.get(GATE_PLACEMENT)
        gate_job = saved_gate_job(request)
        unauthorized = list(cast(list[str], launch.get('unauthorized_types', [])))

        @cache
        def startup_seconds() -> float | GateStartupUnmeasured:
            window = conf.read(self.settings_path).whole('run_cost_days') * 86400
            with self._cli_timing.step('startup_history'):
                return gate_startup_seconds(self.book.directory, self.clock(), window)

        @cache
        def history_limit(vcpus: int) -> gate_record.GateTimeLimit | gate_record.NoGateTimeLimit:
            if not python_gate(request):
                return gate_record.NoGateTimeLimit(str(request['task']) + ' trial')
            if request.get('named_modules') is True:
                return gate_record.NoGateTimeLimit('named modules')
            targeted = mode == gate_routes.SuiteMode.TARGETED.value and not request.get('full', False)
            with self._cli_timing.step(f'history_limit_{vcpus}'):
                jobs = gate_routes.whole_machine_jobs(conf.read('gate').number('whole_machine_jobs_per_cpu'), vcpus)
                return gate_record.read_time_limit(vcpus, cast(list[str], request['modules']), jobs, targeted)

        modules = cast(list[str], request.get('modules', []))

        @cache
        def slow_history(vcpus: int) -> dict[str, float]:
            with self._cli_timing.step(f'slow_history_{vcpus}'):
                return slow_module_seconds(modules, vcpus)

        full_run = _is_full_gate(gate_job, history_mode)
        affected = (gate_job.step if isinstance(gate_job, StepJob) else history_mode) == gate_routes.SuiteMode.TARGETED.value

        @cache
        def full_history(vcpus: int) -> float:
            with self._cli_timing.step(f'full_history_{vcpus}'):
                return _full_gate_seconds(vcpus, slow_history(vcpus) if affected else {})

        def run_estimate(vcpus: int, estimate_factor: float) -> tuple[float, float, float]:
            budget = history_limit(vcpus)
            use_slow_history = python_gate(request) and request.get('named_modules') is not True
            slow = slow_history(vcpus) if use_slow_history and self.clock() < expires else {}
            seconds = budget.seconds if isinstance(budget, gate_record.GateTimeLimit) else 0.0
            factor = 0.0
            if isinstance(budget, gate_record.GateTimeLimit) and seconds > 0:
                assert isinstance(budget.history_factor, float)
                factor = budget.history_factor
            history_run_s = seconds / factor if factor else 0.0
            missing_s = min(history_run_s, history_run_s * vcpus / len(modules)) if modules else 0.0
            times = {module: slow.get(module, missing_s) for module in modules} if slow or missing_s else {}
            full_run_s = 0.0
            if ((full_run or affected) and self.clock() < expires and not request.get('split')
                    and slow and len(slow) == len(modules)):
                full_run_s = full_history(vcpus)
            expected_run_s = (module_run_estimate(list(times.values()), vcpus, estimate_factor, full_run_s=full_run_s)
                              if slow else history_run_s)
            return seconds, factor, expected_run_s

        def estimate_refusal(estimate: float, reserve: float) -> CloudDeclined:
            lifetime = values.whole('lifetime_minutes') * 60
            remaining = max(0, int(expires - self.clock()))
            return CloudDeclined(
                f'The one-box estimate is {ceil(estimate)} s plus {ceil(reserve)} s of reserve. '
                + f'The box lifetime is {lifetime} s with {remaining} s left.', 'run_ends')

        placement = None if saved_placement is None else run_cost.GatePlacement.from_payload(ledger.mapping(saved_placement))
        if private_source and not queued_cargo(request) and (start.uploads_pending or launch.get('uploads_pending') is True):
            if placement is None:
                with self._cli_timing.step('read_launch_history'):
                    history = ledger.GateSpendingReader(self.book.directory).read_ranking_launch_history(expires, self.clock)
                placement = read_gate_placement(history, candidates, history_mode, values, conf.read(self.settings_path),
                                                self.api.region, self.clock())
            # Any eligible offer can launch without headroom after the first pass.
            sizes_to_time = {row.instance_type for row in placement.eligible(candidates)
                             if row.instance_type not in unauthorized and (row.region, row.zone) not in placement.interrupted_zones}
            if self.clock() > last_valid_send:
                return CloudDeclined(GATE_REQUEST_EXPIRED_BEFORE_LAUNCH)
            if not sizes_to_time:
                # Use the normal ranking evidence even when no offer needs a price.
                _ = self.rank_variants(candidates, history_mode, request_expiry=expires, gate_job=gate_job,
                                       live_policy=offer_policy, dropped_offers=self.dropped_offer_evidence,
                                       placement=placement)
                return CloudDeclined(NO_LIVE_SPOT_OFFER)
            shortest = float('inf')
            for size in sizes_to_time:
                cpus = ledger.gate_vcpus(size, values) or CPU_TRIAL_VCPUS.get(size, 0)
                shortest = min(shortest, run_estimate(cpus, 1.0)[2])
                if self.clock() > last_valid_send:
                    record_lifetime_stop(request, 'launch refused')
                    return CloudDeclined(GATE_REQUEST_EXPIRED_BEFORE_LAUNCH)
            startup_before = startup_seconds() if shortest else GateStartupUnmeasured()

            def reserve_seconds() -> float:
                if not shortest:
                    return 0.0
                startup_s = 0.0 if isinstance(startup_before, GateStartupUnmeasured) else startup_before
                return self.api.timeout_s + settings().number('result_margin_s') + startup_s

            def remaining() -> float:
                return min(booking.expires, expires - reserve_seconds() - shortest) - self.clock()

            def upload_refusal() -> CloudDeclined:
                if self.clock() <= last_valid_send:
                    refusal = estimate_refusal(shortest, reserve_seconds())
                else:
                    refusal = CloudDeclined(GATE_REQUEST_EXPIRED_BEFORE_LAUNCH)
                record_lifetime_stop(request, 'launch refused')
                return refusal

            if remaining() <= 0:
                return upload_refusal()
            if not self.upload_current_files(folder, request, deployment, remaining):
                if self.clock() > last_valid_send:
                    return CloudDeclined('The gate request expired before the source pack upload')
                return upload_refusal()
            start.uploads_pending = False
            _ = launch.pop('uploads_pending', None)
            if self.clock() > last_valid_send:
                return CloudDeclined(GATE_REQUEST_EXPIRED_BEFORE_LAUNCH)
            if request.get('placement_claim') is not None:
                with self._cli_timing.step('check_booking_after_upload'):
                    reason = self.book.recheck_gate_booking(self.settings_path, attempt, int(self.clock()))
                if reason:
                    return CloudDeclined(reason)
            booking = self.book.require_gate_launchable(attempt)
            startup_seconds.cache_clear()
            if shortest:
                if self.clock() > last_valid_send:
                    return CloudDeclined(GATE_REQUEST_EXPIRED_BEFORE_LAUNCH)
                startup_before = startup_seconds()
                reserve = reserve_seconds()
                if self.clock() > last_valid_send:
                    return CloudDeclined(GATE_REQUEST_EXPIRED_BEFORE_LAUNCH)
                if self.clock() > expires - reserve - shortest:
                    post_upload_refusal = estimate_refusal(shortest, reserve)
                    record_lifetime_stop(request, 'launch refused')
                    return post_upload_refusal

        prepared = start.inputs
        readings = (prepared.prices if isinstance(prepared, _LaunchInputs) and prepared.candidates == candidates
                    else self.live_spot_prices(candidates))
        current = offer_policy
        if private_source or resuming:
            values = settings()
            if queued_cargo(request):
                current = lane_spot_policy('cargo-aws.cargo-liner', values)
            else:
                current = trial_spot_policy(values) if paired else gate_spot_policy(values)
        offer_policy = replace(offer_policy, cap=min(current.cap, booking.usd_per_hour))
        self.price_read_evidence = tuple({'region': row.region, 'seconds': row.seconds, 'used': row.used}
                                         for row in readings)
        live_prices = [price for reading in readings if reading.used for price in reading.prices]
        deferred_spot_variants: list[GateLaunchVariant] = []
        launch_placements: dict[GateLaunchVariant, dict[str, object]] = {}
        eligible = self.rank_variants(candidates, history_mode, live_prices, request_expiry=expires,
            gate_job=gate_job, live_policy=offer_policy, deferred_spot_variants=deferred_spot_variants,
            launch_placements=launch_placements,
            dropped_offers=self.dropped_offer_evidence,
            placement=placement)
        if not eligible:
            if self.clock() >= expires:
                return CloudDeclined(GATE_REQUEST_EXPIRED_BEFORE_LAUNCH)
            return CloudDeclined(NO_LIVE_SPOT_OFFER)
        # Preserve sent indices and keep cooled variants for the next retry.
        variants = (*variants[:next_variant], *eligible, *deferred_spot_variants)
        launch_end = next_variant + len(eligible)
        launch.update(variants=[asdict(row) for row in variants], spot_price_reads=self.price_read_evidence)
        saved_order = {key: launch[key] for key in ('variants', 'spot_price_reads', 'unauthorized_types') if key in launch}

        # A saved ranking can precede the first upload. Keep that fact across a restart.
        if start.uploads_pending or launch.get('uploads_pending') is True:
            saved_order['uploads_pending'] = True

        def launch_order(offset: int) -> dict[str, object]:
            return {**saved_order, 'variant': offset, 'dropped_offers': list(self.dropped_offer_evidence.values())}

        launch.update(launch_order(next_variant))
        save(path, launch)
        offer_prices = {(row.region, row.instance_type, row.zone): row.usd_per_hour for row in live_prices}
        # Cargo saves the offer order before upload. A key refusal must leave no send record.
        if queued_cargo(request) and private_source and saved_order.get('uploads_pending'):
            def cargo_remaining() -> float:
                return min(booking.expires, expires) - self.clock()

            permission = self.launch_switch(request)
            if isinstance(permission, CloudDeclined):
                return permission
            try:
                if not self.upload_current_files(folder, request, deployment, cargo_remaining):
                    return CloudDeclined(GATE_REQUEST_EXPIRED_BEFORE_LAUNCH)
            except _CargoUploadDeclined as error:
                return error.decline
            del saved_order['uploads_pending']
            save(path, launch_order(next_variant))
            permission = self.launch_switch(request)
            if isinstance(permission, CloudDeclined):
                return permission
            with self._cli_timing.step('check_booking_after_upload'):
                reason = self.book.recheck_gate_booking(self.settings_path, attempt, int(self.clock()))
            if reason:
                return CloudDeclined(reason)
            booking = self.book.require_gate_launchable(attempt)
            current = lane_spot_policy('cargo-aws.cargo-liner', settings())
            if current.cap < offer_policy.cap:
                offer_policy = replace(offer_policy, cap=current.cap)
                affordable: list[GateLaunchVariant] = []
                for row in eligible:
                    if offer_prices[row.region, row.instance_type, row.zone] <= offer_policy.cap:
                        affordable.append(row)
                    else:
                        self.dropped_offer_evidence[row.region, row.instance_type, row.zone] = {
                            'region': row.region, 'instance_type': row.instance_type, 'zone': row.zone, 'reason': 'price_cap'}
                variants = (*variants[:next_variant], *affordable, *deferred_spot_variants)
                launch_end = next_variant + len(affordable)
                saved_order['variants'] = [asdict(row) for row in variants]
                save(path, launch_order(next_variant))
                if not affordable:
                    return CloudDeclined(NO_LIVE_SPOT_OFFER)
        regional_rows = {ledger.text(row, 'region'): row for row in ledger.rows(deployment, 'regions')}
        unreachable: set[str] = set()
        refused_pools = {
            ledger.SpotQuotaPool(ledger.text(row, 'region'), ledger.spot_quota_class(ledger.text(row, 'instance_type')))
            for row in (ledger.GateSpendingReader(self.book.directory).read_launch_history().attempt_rows(attempt)
                        if resuming else ())
            if row.get('result') == 'refused'
            and row.get('error_code') in run_cost.QUOTA_REFUSALS
        }
        fresh_assignment = request.get('placement_claim') is not None

        def record_deadline(offers: Sequence[GateLaunchVariant]) -> None:
            for offer in offers:
                key = (offer.region, offer.instance_type, offer.zone)
                _ = self.dropped_offer_evidence.setdefault(key, {'region': offer.region,
                    'instance_type': offer.instance_type, 'zone': offer.zone, 'reason': 'launch_deadline'})

        # Only offers skipped for time can benefit from a second pass.
        without_headroom: list[int] = []
        capacity_refused = False
        permission_refusal: CloudDeclined | None = None

        def place(estimate_factor: float) -> str | CloudDeclined | None:
            nonlocal capacity_refused, permission_refusal
            with_headroom = estimate_factor > 1.0
            shortest_s = float('inf')
            time_refusal = CloudDeclined(GATE_REQUEST_EXPIRED_BEFORE_LAUNCH)

            def record_estimate(offset: int, estimate: float, reserve: float) -> None:
                nonlocal shortest_s, time_refusal
                if with_headroom:
                    without_headroom.append(offset)
                    return
                if estimate + reserve < shortest_s:
                    shortest_s = estimate + reserve
                    time_refusal = estimate_refusal(estimate, reserve)

            skipped_for_time = False
            offsets = without_headroom if not with_headroom and without_headroom else range(next_variant, launch_end)
            for offset in offsets:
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
                    record_deadline(variants[offset:launch_end])
                    break
                seconds, factor, expected_run_s = run_estimate(vcpus, estimate_factor)
                if self.clock() >= expires:
                    skipped_for_time = True
                    record_deadline(variants[offset:launch_end])
                    break
                latest_launch = last_valid_send
                reserve_s = 0.0
                if expected_run_s:
                    reserve_s = self.api.timeout_s + settings().number('result_margin_s')
                    startup = startup_seconds()
                    if not isinstance(startup, GateStartupUnmeasured):
                        reserve_s += startup
                    latest_launch = min(last_valid_send, expires - reserve_s - expected_run_s)
                    if self.clock() > latest_launch:
                        record_deadline((variant,))
                        skipped_for_time = True
                        record_estimate(offset, expected_run_s, reserve_s)
                        continue
                links['gate_time_limit_s'] = str(seconds)
                if isinstance(start.inputs, _LaunchInputs):
                    credentials = start.inputs.credentials
                    start.inputs = 'serial'
                else:
                    credentials = self._credentials()
                signing = self.artifacts.signing = credentials
                at = int(self.clock())
                def url(method: str, key: str) -> str:
                    return s3_presign.presign(method, ledger.text(deployment, 'bucket') + '.s3.' + self.api.region + '.amazonaws.com',
                        key, self.api.region, signing, datetime.fromtimestamp(at, UTC), max(1, ledger.instant(request, 'expires') - at))
                links.update(production='true', step='size', transfer_version='2', expires=str(request['expires']),
                             guest=url('GET', 'requests/' + ledger.text(request, 'attempt') + '.guest.py'),
                             request=url('GET', 'requests/' + ledger.text(request, 'attempt') + '.json'),
                             log=url('PUT', prefix + '/gate.log'), result=url('PUT', prefix + '/result.json'),
                             boot_error=url('PUT', prefix + '/boot-error.json'))
                for style_name, item in self._style_inputs(request).items():
                    links[style_name] = url('GET', item.key)
                    links[style_name + '_sha256'] = gate_source.archive_sha256(item.path)
                if private_source:
                    links['source'] = url('GET', gate_source.object_key(request))
                    links['source_sha256'] = gate_source.archive_sha256(gate_source.archive_path(folder, request))
                    if request.get('task') == 'cargo':
                        links['cargo_source'] = url('GET', gate_source.cargo_key(request))
                        links['cargo_sha256'] = gate_source.archive_sha256(folder / 'cargo' / gate_source.SOURCE_ARCHIVE)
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
                                    start.client_token = client_token
                                    launch_booking = hold.enter_context(
                                        self.book.gate_launch_transaction(attempt, self.box_region, self.settings_path,
                                                                          client_token=client_token))
                                    self.size_vcpus = vcpus
                                    if not fresh_assignment and self.clock() >= expires:
                                        if not self.book.requires_gate_history():
                                            launch_booking.close_gate(attempt, int(self.clock()))
                                            start.owner = None
                                        hold.close()
                                        record_deadline(variants[offset:launch_end])
                                        record_lifetime_stop(request, 'launch refused')
                                        return CloudDeclined(GATE_REQUEST_EXPIRED_BEFORE_LAUNCH)
                                    launch_json = json.dumps(arguments)
                                    cloud_progress.publish(self.sidecar, cloud_progress.CloudProgress(
                                        'requesting', self.size_vcpus, 0, self.clock(), stage='launch'))
                                    self.publish_use()
                                # The stack lock does not wait. Keep it through the AWS call.
                                _ = access.enter_context(
                                    gate_source.source_write_access(self.book.directory, ledger.text(deployment, 'deployment_id'))
                                    if cpu_image or self.cpu_trial_type else self._launch_access(request, deployment))
                                if cpu_image or self.cpu_trial_type:
                                    live = read(self.book.directory / 'gate-deployment.json')
                                    if self.cpu_trial_type and variant not in cpu_trial_variants(live, self.cpu_trial_type):
                                        return CloudDeclined('The gate stack no longer allows the CPU trial launch', 'aws_closed')
                                    if cpu_image and not any(row.get('region') == self.box_region and row.get('cpu_image') == cpu_image
                                                             for row in ledger.rows(live, 'regions')):
                                        return CloudDeclined('The CPU gate image changed. Submit the gate again.', 'aws_closed')
                                permission = self.launch_switch(request)
                                if isinstance(permission, CloudDeclined):
                                    return permission
                                if launch_booking is not None:
                                    if fresh_assignment:
                                        checked_at = int(self.clock())
                                        reason = launch_booking.check_launch_booking(self.settings_path, attempt,
                                            checked_at, close_before=lambda: not self.book.requires_gate_history())
                                        if reason:
                                            if checked_at >= expires:
                                                record_deadline(variants[offset:launch_end])
                                            return CloudDeclined(reason)
                                    hold.close()
                                _ = self.book.require_gate_launchable(attempt)
                                if retry == 0:
                                    if self.clock() > latest_launch:
                                        break
                                    if saved_order.get('uploads_pending'):
                                        try:
                                            self.upload_all(ledger.text(deployment, 'bucket'), self._uploads(folder, request),
                                                            latest_launch - self.clock())
                                        except (AwsUnavailable, subprocess.SubprocessError) as error:
                                            return CloudDeclined(str(error))
                                        del saved_order['uploads_pending']
                                        del launch['uploads_pending']
                                        if self.clock() > latest_launch:
                                            break
                                        # The account bill or cap can change during the uploads.
                                        with self._cli_timing.step('check_booking_after_upload'):
                                            reason = self.book.recheck_gate_booking(
                                                self.settings_path, attempt, int(self.clock()))
                                        if reason:
                                            return CloudDeclined(reason)
                                        _ = self.book.require_gate_launchable(attempt)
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
                                if queued_cargo(request) and isinstance(key_refusal.read(self.book.directory), key_refusal.KeyRefused):
                                    if not earlier_call_may_have_launched:
                                        save(path, launch_order(offset))
                                    return CloudDeclined(key_refusal.REFUSED_REASON, 'aws_closed')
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
                                    candidate = instances[0].get('InstanceId') if len(instances) == 1 else None
                                    self.record_launch(request, size, zone, 'launched', launch=launch,
                                                       launched_at=launch_epoch(launch_time),
                                                       launch_confirmed=isinstance(candidate, str) and bool(candidate))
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
                        capacity_refused = True
                        if code in run_cost.QUOTA_REFUSALS:
                            refused_pools.add(pool)
                        save(path, launch_order(offset + 1))
                        continue
                    remaining = variants[offset + 1:launch_end]
                    if not_sent(reason) and any(row.region != self.box_region for row in remaining):
                        # No box exists, so the next region can launch; this region's other variants would fail the same way.
                        print(f'Cloud gate skips {self.box_region}: {code or reason}', flush=True)
                        unreachable.add(self.box_region)
                        save(path, launch_order(offset + 1))
                        continue
                    if code == 'UnauthorizedOperation':
                        # The stack policy names its types, so another type can still launch.
                        unauthorized.append(size)
                        saved_order['unauthorized_types'] = unauthorized
                        permission_refusal = CloudDeclined(f'{size} in {zone}: {code}', 'aws_closed')
                        save(path, launch_order(offset + 1))
                        continue
                    if not definite_refusal(reason):
                        raise
                    save(path, launch_order(offset + 1))
                    return CloudDeclined(f'{size} in {zone}: {code}', 'aws_closed')
                else:
                    # The time check stopped the send. Clear the launch marker before the next variant.
                    record_deadline((variant,))
                    skipped_for_time = True
                    record_estimate(offset, expected_run_s, reserve_s)
                    # Keep the original cursor for a time-only second pass.
                    cursor = next_variant if with_headroom and not capacity_refused and not unauthorized else offset + 1
                    save(path, launch_order(cursor))
            if with_headroom and without_headroom and self.clock() <= last_valid_send:
                return None
            if skipped_for_time:
                if capacity_refused or self.clock() > last_valid_send:
                    time_refusal = CloudDeclined(GATE_REQUEST_EXPIRED_BEFORE_LAUNCH)
                record_lifetime_stop(request, 'launch refused')
                return time_refusal
            if permission_refusal and not capacity_refused:
                return permission_refusal
            return CloudDeclined(NO_REGIONAL_SPOT_CAPACITY)

        estimate_factor = 1.0
        if python_gate(request) and request.get('named_modules') is not True:
            percent = conf.read_or_repository('cloud_gate', missing_keys_from_repository=True).number(
                ESTIMATE_HEADROOM_PERCENT_KEY)
            estimate_factor += percent / 100
        outcome = place(estimate_factor)
        if outcome is None:
            outcome = place(1.0)
            assert outcome is not None
        return outcome

    def artifact_etags(self, bucket: str, prefix: str) -> dict[str, str]:
        return self.artifacts.etags(bucket, prefix)

    def _credentials(self) -> s3_presign.SigningKey:
        return s3_presign.signing_key(self.api.call('export-credentials', '--format', 'process', service='configure'))

    def _style_inputs(self, request: dict[str, object]) -> dict[str, Upload]:
        if request.get('task') == 'cargo':
            return {}
        try:
            pins = ledger.mapping(request['style_commits'])
            allowed = style_tools.NAMES if request.get('task') == 'paired' else (style_tools.STYLE,)
            if style_tools.STYLE not in pins or set(pins).difference(allowed):
                raise ValueError('invalid pack names')
            attempt = ledger.text(request, 'attempt')
            return {name: Upload(f'source/{attempt}.{name}.tar.gz',
                                 style_tools.path(self.book.directory, ledger.text(pins, name)), 'cargo-style')
                    for name in pins}
        except (KeyError, TypeError, ValueError) as error:
            raise StylePackFailed(f'Invalid cargo-style request: {error}') from error

    def _uploads(self, folder: Path, request: dict[str, object]) -> list[Upload]:
        attempt = ledger.text(request, 'attempt')
        uploads: list[Upload] = []
        if request.get('source_form') == gate_source.SOURCE_FORM:
            uploads.append(Upload(gate_source.object_key(request), gate_source.archive_path(folder, request)))
            if request.get('task') == 'cargo':
                uploads.append(Upload(gate_source.cargo_key(request), folder / 'cargo' / gate_source.SOURCE_ARCHIVE))
        elif request['source_key']:
            uploads.append(Upload(ledger.text(request, 'source_key'), folder / 'source.bundle'))
        uploads += [Upload('requests/' + attempt + '.json', folder / 'request.json'),
                    Upload('requests/' + attempt + '.guest.py', folder / 'guest.py')]
        timings = folder / 'module_seconds.json'
        if timings.is_file():
            uploads.append(Upload('requests/' + attempt + '.module_seconds.json', timings))
        uploads.extend(self._style_inputs(request).values())
        return uploads

    def _prepare_inputs(self, folder: Path, request: dict[str, object], deployment: dict[str, object], *,
                        new_launch: bool, parallel: bool) -> _LaunchInputs | CloudDeclined | Literal['serial']:
        with ExitStack() as stack:
            with self._cli_timing.step('launch_access'):
                _ = stack.enter_context(self._launch_access(request, deployment))
            if new_launch:
                bucket = ledger.text(deployment, 'bucket')
                guest = folder / 'guest.py'
                _ = guest.write_text(gate_box.GUEST)
                if request.get('source_form') == gate_source.SOURCE_FORM:
                    with self._cli_timing.step('launch_switch'):
                        permission = self.launch_switch(request)
                    if isinstance(permission, CloudDeclined):
                        return permission
                with self._cli_timing.step('module_seconds'):
                    seconds = recorded_module_seconds(cast(list[str], request['modules'])) if request.get('task') != 'cargo' else {}
                if seconds:
                    timings = folder / 'module_seconds.json'
                    _ = timings.write_text(json.dumps(seconds, sort_keys=True))
                if parallel:
                    policy = (lane_spot_policy('cargo-aws.cargo-liner', settings()) if queued_cargo(request)
                              else gate_spot_policy(settings()))
                    candidates = tuple(run_cost.deployed_gate_variants(deployment, policy.types).variants)
                    with ThreadPoolExecutor(max_workers=2) as pool:
                        prices = pool.submit(self.live_spot_prices, candidates)
                        credentials = pool.submit(self._credentials)
                    return _LaunchInputs(candidates, prices.result(), credentials.result())
                if request.get('placement_claim') is None and request.get('source_form') != gate_source.SOURCE_FORM:
                    self.upload_all(bucket, self._uploads(folder, request),
                                    ledger.instant(request, 'expires') - self.clock())
        return 'serial'

    def _start(self, folder: Path, request: dict[str, object], deployment: dict[str, object], *,
               new_launch: bool, start: _GateStart) -> str | CloudDeclined:
        if start.inputs == 'serial':
            prepared = self._prepare_inputs(folder, request, deployment, new_launch=new_launch, parallel=False)
            if isinstance(prepared, CloudDeclined):
                return prepared
        if new_launch and request.get('source_form') == gate_source.SOURCE_FORM:
            start.uploads_pending = True
        return self._launch(folder, request, deployment, start)

    @contextmanager
    def timed_attempt(self, request: dict[str, object]) -> Generator[_GateAttemptCliTimings]:
        timing = _GateAttemptCliTimings(self.book, request, self.clock)
        self.spot = request_spot_retry(request)
        self.kept_modules = len(kept_passes(request)) if python_gate(request) else 0
        self.price_read_evidence = ()
        self.dropped_offer_evidence.clear()
        self.launch_unknown = None
        api, apis = self.api, self.apis
        self._cli_timing = timing
        self.api = timing.timed_api(api)
        self.apis = {region: timing.timed_api(regional) for region, regional in apis.items()}
        try:
            with ledger_writer(self.book.directory):
                yield timing
        finally:
            self.artifacts.close()
            self.api, self.apis = api, apis
            self._cli_timing = _NoGateCliTiming()

    def outcome_evidence(self) -> dict[str, object]:
        """Return the launch facts that a failed outcome names."""
        if self.launch_evidence is not None:
            return self.launch_evidence
        evidence: dict[str, object] = {'spot_price_reads': self.price_read_evidence,
                                       'dropped_offers': list(self.dropped_offer_evidence.values())}
        if self.launch_unknown is not None:
            evidence['launch_unknown'] = self.launch_unknown
        return evidence

    def save_outcome(self, path: Path, outcome: Mapping[str, object], timing: _GateAttemptCliTimings) -> None:
        saved = {**outcome, **timing.cost_ledger_fields()}
        if outcome.get('status') != 'complete':
            saved.update(self.outcome_evidence())
        save(path, saved)

    def execute(self, folder: Path, request: dict[str, object], deployment: dict[str, object], *,
                outcome_path: Path | None = None) -> dict[str, object]:
        with self.timed_attempt(request) as timing:
            outcome = self._execute(folder, request, deployment)
            if outcome_path is not None:
                self.save_outcome(outcome_path, outcome, timing)
            return outcome

    def _execute(self, folder: Path, request: dict[str, object], deployment: dict[str, object]) -> dict[str, object]:
        try:
            resumed = self.resume_poll(folder, request)
            poll = resumed or self.begin_poll(folder, request, deployment)
            if isinstance(poll, dict):
                return poll
            try:
                if resumed is None:
                    self.announce_poll(folder, request, poll)
                # The wait needs no spending history. The next launch check in this process reads it again.
                ledger.forget_spending_reads()
                release_free_memory()
                while poll.outcome is None:
                    poll.outcome = self.observe_box(folder, request, poll)
                    if poll.outcome is None:
                        # The ledger keeps the time of the first running reply, so this program waits for that reply.
                        if (isinstance(self.handoff, gate_wait.Handoff) and not self.handoff.resumed and poll.running_seen
                                and request.get('task') != 'paired'):
                            self.start_wait(folder, request, poll, self.handoff)
                        self.pause(settings().number('result_poll_s'))
            except _GATE_ATTEMPT_ERRORS as error:
                poll.outcome = poll.failure(error, paired=request.get('task') == 'paired')
            finally:
                self.finish_poll(folder, request, poll)
            assert poll.outcome is not None
            return poll.outcome
        finally:
            if request.get('source_form') == gate_source.SOURCE_FORM and request.get('task') != 'paired':
                discard_settled_source_archive(folder, self.book, ledger.text(request, 'attempt'))

    def begin_poll(self, folder: Path, request: dict[str, object], deployment: dict[str, object]) -> _GatePoll | dict[str, object]:
        attempt = ledger.text(request, 'attempt')
        paired = request.get('task') == 'paired'
        start = _GateStart()
        try:
            expires = ledger.instant(request, 'expires')
            step = self._cli_timing.step
            if queued_cargo(request) or (isinstance(self.dispatch, gate_dispatch.GateDispatchRecord) and not (folder / 'launch.json').exists()):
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
            # Only a box with a saved launch can still use the old request format.
            if new_launch:
                for item in self._style_inputs(request).values():
                    if not item.path.is_file():
                        raise StylePackFailed(f'Missing cargo-style pack: {item.path}')
            if self.cpu_trial_type and previous is None:
                return {'status': 'fallback', 'reason': 'The CPU gate trial has no cost reservation'}
            owner_pid = os.getpid()
            identity = process_start(owner_pid)
            if not isinstance(identity, Started):
                raise ValueError('The worker has no readable process identity')
            owner = ledger.GateWorkerOwner(owner_pid, identity.start, str(folder.resolve()))
            created = False
            with ExitStack() as hold:
                _ = hold.enter_context(self._cli_timing.cost_ledger_step('prepare_gate_booking'))
                booking = hold.enter_context(self.book.gate_booking_transaction(self.settings_path, clock=self.clock))
                if new_launch and previous is None:
                    if not paired:
                        with step('charges'):
                            booking.saved_charges(self.settings_path)
                    values = settings()
                    offer_policy = (lane_spot_policy('cargo-aws.cargo-liner', values) if queued_cargo(request)
                                    else trial_spot_policy(values) if paired else None)
                    offered = ledger.gate_booking(values, attempt, int(self.clock()), expires, policy=offer_policy)
                    with step('reserve_gate'):
                        start.owner = owner
                        reservation = booking.reserve_gate(self.settings_path, replace(offered,
                            owner=owner, placement_claim=str(claim or ''),
                            daily_limit=daily_limit_scope(ledger.text(request, OUTSIDE_DAILY_LIMIT))
                            if OUTSIDE_DAILY_LIMIT in request else COUNTED_IN_DAILY_LIMIT))
                    if isinstance(reservation, (ledger.GateCapReached, ledger.GateAttemptEnded)):
                        start.owner = None
                        hold.close()
                        if isinstance(reservation, ledger.GateCapReached) and reservation.reason in ledger.LIMIT_REASONS:
                            with self._cli_timing.cost_ledger_step('deliver_limit_notices'):
                                self.book.deliver_limit_notices(self.settings_path, offered.at)
                        return {'status': 'fallback', 'reason': reservation.reason}
                    created = reservation.created
                if not created or claim is not None:
                    with step('gate_owner'):
                        start.owner = owner
                        booking.gate_owner(attempt, owner, self.clock())
                if new_launch and claim is not None:
                    if previous is not None:
                        with step('charges'):
                            booking.saved_charges(self.settings_path)
                    # The compact ledger releases its reservation lock before this check.
                    start.uploads_pending = True
                    parallel = (request.get('source_form') != gate_source.SOURCE_FORM
                                and not paired and not self.cpu_trial_type and 'retry_launch' not in request
                                and not saved_pin(request).pinned and self.book.requires_gate_history())
                    with ExitStack() as work:
                        preparation = None
                        if parallel:
                            pool = work.enter_context(ThreadPoolExecutor(max_workers=1))
                            preparation = pool.submit(self._prepare_inputs, folder, request, deployment,
                                                      new_launch=True, parallel=True)
                        with step('check_launch_booking'):
                            reason = booking.check_launch_booking(self.settings_path, attempt, int(self.clock()),
                                close_before=lambda: not self.book.requires_gate_history())
                        if preparation is not None and not reason:
                            prepared = preparation.result()
                            if isinstance(prepared, CloudDeclined):
                                hold.close()
                                self.settle_unlaunched(folder, request, start)
                                return worker_declined(prepared)
                            start.inputs = prepared
                    if reason:
                        hold.close()
                        self.settle_unlaunched(folder, request, start)
                        return {'status': 'fallback', 'reason': reason}
            launched = self._start(folder, request, deployment, new_launch=new_launch, start=start)
            if isinstance(launched, CloudDeclined):
                self.settle_unlaunched(folder, request, start)
                return worker_declined(launched)
            start.owner = None
            now = time.monotonic()
            return _GatePoll(gate_wait.BoxWatch(
                instance=launched, region=self.box_region, zone=self.box_zone, bucket=ledger.text(deployment, 'bucket'),
                unreachable_wait_s=unreachable_wait_s, next_instance_check=now, last_answer=now), owner)
        except _GATE_ATTEMPT_ERRORS as error:
            self.settle_unlaunched(folder, request, start)
            if isinstance(error, StylePackFailed):
                return worker_declined(CloudDeclined(str(error), 'run_ends'))
            return {'status': 'fallback', 'reason': str(error)}

    def resume_poll(self, folder: Path, request: dict[str, object]) -> _GatePoll | None:
        """Continue the wait that this process started as another program. Return None when no such wait is saved."""
        if not isinstance(self.handoff, gate_wait.Handoff) or not self.handoff.resumed:
            return None
        try:
            record = gate_wait.read_record(folder)
            facts = cast(_WaitFacts, snapshot_codec.parse_snapshot_value(cast(object, json.loads(record.controller)), _WaitFacts))
        except (OSError, ValueError, TypeError) as error:
            print(f'Cloud gate wait: the saved wait is not readable ({error}); the controller adopts the box again.',
                  file=sys.stderr, flush=True)
            return None
        if process_start(record.pid) != Started(record.start) or record.pid != os.getpid():
            return None
        if isinstance(self._cli_timing, _GateAttemptCliTimings):
            self._cli_timing.restore(record.calls, facts)
        self.launch_evidence = ledger.mapping(cast(object, json.loads(facts.evidence)))
        if record.running_seen_at:
            record_gate_runtime(self.book, ledger.text(request, 'attempt'), record.watch.instance,
                                ledger.GateRuntimeObservation(record.running_seen_at, 'running'))
        return _GatePoll(record.watch, ledger.GateWorkerOwner(record.pid, record.start, str(folder.resolve())))

    def poll_launch(self, folder: Path, poll: _GatePoll) -> dict[str, object]:
        self.box_region, self.box_zone = poll.watch.region, poll.watch.zone
        launch = read(folder / 'launch.json')
        size = ledger.text(ledger.mapping(launch['arguments']), 'InstanceType')
        self.size_vcpus = ledger.gate_vcpus(size) or CPU_TRIAL_VCPUS.get(size, 0)
        return launch

    def start_wait(self, folder: Path, request: dict[str, object], poll: _GatePoll, handoff: gate_wait.Handoff) -> None:
        """Replace this program with the small wait program. Return when the wait must stay in this program."""
        launch = read(folder / 'launch.json')
        timing = self._cli_timing
        if 'launched_at' not in launch or not isinstance(timing, _GateAttemptCliTimings):
            return
        facts = timing.facts(json.dumps(self.outcome_evidence()))
        try:
            gate_wait.save_record(folder, gate_wait.WaitRecord(
                poll.owner.pid, poll.owner.start, ledger.text(request, 'attempt'), ledger.instant(request, 'expires'), float(str(launch.get('gate_time_limit_s', 0))),
                self.api.profile, self.api.region, self.api.timeout_s, poll.watch, self.page(), timing.calls(), 0,
                json.dumps(snapshot_codec.snapshot_value(facts))))
            gate_wait.replace_program(gate_wait.WAIT_MODULE, [str(folder), str(handoff.status), *handoff.arguments],
                                      handoff.status, file_lock.held_fds_value())
        except OSError as error:
            self.handoff = gate_wait.LOOP_IN_PROCESS
            print(f'Cloud gate wait: the small program did not start ({error}); the wait stays in the controller.',
                  file=sys.stderr, flush=True)

    def announce_poll(self, folder: Path, request: dict[str, object], poll: _GatePoll) -> None:
        launch = self.poll_launch(folder, poll)
        cloud_progress.publish(self.sidecar, cloud_progress.CloudProgress('requesting', self.size_vcpus, 0, self.clock(),
            stage='launch', region=self.box_region, zone=self.box_zone))
        self.publish_use()
        if not float(str(launch.get('gate_time_limit_s', 0))) and python_gate(request):
            print(f'Gate time limit disabled: no passing history for {self.size_vcpus} vCPUs', flush=True)

    def observe_box(self, folder: Path, request: dict[str, object], poll: _GatePoll) -> dict[str, object] | None:
        launch_path = folder / 'launch.json'
        launch = self.poll_launch(folder, poll)
        arguments = ledger.mapping(launch['arguments'])
        limit = float(str(launch.get('gate_time_limit_s', 0)))
        attempt = ledger.text(request, 'attempt')
        prefix = 'artifacts/' + attempt + '/'
        log_key = prefix + 'gate.log'
        boot_error_key = prefix + 'boot-error.json'
        result_key = prefix + 'result.json'
        instance = poll.watch.instance
        bucket = poll.watch.bucket
        paired = request.get('task') == 'paired'
        watch_silence = not paired
        expires = ledger.instant(request, 'expires')
        values = settings()
        instance_check_s = values.whole('instance_check_s')
        result_margin_s = values.number('result_margin_s')
        unreachable_wait_s = poll.watch.unreachable_wait_s
        # Read the artifacts once at expiry in case the last poll missed the result.
        expired = self.clock() >= expires
        now = time.monotonic()
        result_deadline_reached = poll.watch.result_deadline is not None and now >= poll.watch.result_deadline
        stop_reason = ''
        notice_code = ''
        silent_s = 0.0
        ec2_error: AwsUnavailable | None = None
        transfer_error: AwsUnavailable | subprocess.TimeoutExpired | None = None
        if not expired and (result_deadline_reached or now >= poll.watch.next_instance_check):
            poll.watch.next_instance_check = now + instance_check_s
            try:
                regional_api = self.regional_api(self.box_region)
                reply = regional_api.call('describe-instances', '--instance-ids', instance)
                observed, state = gate_instance(reply, instance)
                launch_time = observed.get('LaunchTime')
                if isinstance(launch_time, str):
                    fill_launch_time(launch_path, launch, launch_time)
                if observation := runtime_observation(observed, int(self.clock())):
                    record_gate_runtime(self.book, attempt, instance, observation)
                    poll.running_seen |= observation.state == 'running'
                    if observation.reason_code in SPOT_INTERRUPTION_CODES:
                        poll.interruption_code = observation.reason_code
                        self.record_spot_pause(attempt, poll.owner, poll.interruption_code)
                        stop_reason = instance_stop_reason(observed)
                if state not in ('pending', 'running'):
                    reply = regional_api.call('describe-instances', '--instance-ids', instance)
                    stopped, _ = gate_instance(reply, instance)
                    if observation := runtime_observation(stopped, int(self.clock())):
                        record_gate_runtime(self.book, attempt, instance, observation)
                    if not stop_reason:
                        stop_code = instance_state_reason(stopped)
                        if stop_code in SPOT_INTERRUPTION_CODES:
                            poll.interruption_code = stop_code
                            self.record_spot_pause(attempt, poll.owner, stop_code)
                        stop_reason = instance_stop_reason(stopped)
                poll.watch.ec2_outage.reset()
            except subprocess.TimeoutExpired:
                pass
            except AwsUnavailable as error:
                if not poll.watch.ec2_outage.retry_after_failure(error, self.clock()):
                    ec2_error = error
        try:
            etags = self.artifact_etags(bucket, prefix)
            log_etag = etags.get(log_key, '')
            log_changed = bool(log_etag and log_etag != poll.watch.downloaded_log_etag)
            poll.watch.saw_log(log_etag, now)
            if watch_silence:
                silent_s = poll.watch.silent_s(now)
            if (not expired and boot_error_key in etags
                    and self.download(bucket, boot_error_key, folder / 'boot-error.json')):
                reason = ledger.text(read(folder / 'boot-error.json'), 'error')
                if log_changed:
                    try:
                        if self.download(bucket, log_key, folder / 'gate.log'):
                            _ = self.publish_log(folder)
                    except subprocess.TimeoutExpired:
                        pass
                if reason.startswith('The box failed at stage cargo-style '):
                    return worker_declined(CloudDeclined(reason, 'run_ends'))
                return {'status': RetryableCloudFailure.BOX.value, 'reason': reason}
            final_log = False
            if (not expired and result_key not in etags and log_changed
                    and self.download(bucket, log_key, folder / 'gate.log')):
                poll.watch.downloaded_log_etag = log_etag
                log = self.publish_log(folder)
                final_log = not paired and log.final
                if (not poll.interruption_code and not paired
                        and (notice_code := log.notice)):
                    # AWS ends the box in two minutes, so the next box starts now.
                    stop_reason = f'The box received the AWS Spot interruption notice ({notice_code})'
                if limit and poll.watch.test_deadline is None and log.runner:
                    poll.watch.start_tests(time.monotonic(), limit, result_margin_s)
            # The final log can arrive between the list and the result PUT.
            # Read the result immediately in that case. A missing key leaves the normal poll active.
            receipt = None
            if result_key in etags or final_log:
                with TemporaryDirectory(dir=folder) as directory:
                    # The trial coordinator reads only complete JSON during recovery.
                    pending = Path(directory) / RESULT_FILE
                    if self.download(bucket, result_key, pending):
                        received_at = self.clock()
                        try:
                            # A paired result is saved again, and a Cargo result is small: both keep the whole read.
                            result = read_guest_result(pending, decode=read_gate_result if python_gate(request) else read)
                        except (ValueError, KeyError, TypeError) as error:
                            raise GateMachineLost(str(error)) from error
                        _ = pending.replace(folder / RESULT_FILE)
                        receipt = received_at, result
            if receipt is not None:
                received_at, result = receipt
                try:
                    validate_result(result, request, instance=instance)
                except LogUploadFailed as error:
                    return {'status': RetryableCloudFailure.BOX.value, 'reason': str(error)}
                except (ValueError, KeyError, TypeError) as error:
                    raise GateMachineLost(str(error)) from error
                guest_error = not paired and result.get('verdict') == 'error'

                def read_final_log() -> bool:
                    return final_log or self.download(bucket, log_key, folder / 'gate.log')

                cargo = request.get('task') == 'cargo'
                if guest_error or cargo:
                    with suppress(AwsUnavailable, OSError, subprocess.SubprocessError):
                        _ = read_final_log()
                elif not read_final_log():
                    raise GateMachineLost('The final log is absent')
                if paired:
                    if any(sample['instance_type'] != arguments['InstanceType']
                           for sample in ledger.rows(result, 'runs')):
                        raise ValueError('The sample instance type differs from the launch')
                    # Validation names the box in each sample; the outcome reads this file.
                    save(folder / RESULT_FILE, result)
                poll.guest_error = guest_error
                poll.result_seen_at = int(received_at)
                if not paired and 'result_put_started_at' in result:
                    try:
                        save_result_receipt(folder / RESULT_FILE, received_at)
                    except (OSError, ValueError) as error:
                        with suppress(OSError):
                            detail = ' '.join(str(error).split())
                            print(f'Cannot save the cloud gate result receipt. {detail}',
                                  file=sys.stderr, flush=True)
                if not guest_error:
                    self.record_launch(request, ledger.text(arguments, 'InstanceType'), '', 'finished',
                                       gate_s=float(str(result['gate_s'])))
                history_stop = limit > 0 and result.get('history_limit_stopped') is True
                lifetime_stop = not history_stop and python_gate(request) and bool(ledger.mapping(result['gate']).get('time_limit_report'))
                del receipt, result
                if not guest_error and not final_log and not cargo:
                    _ = self.publish_log(folder)
                if history_stop:
                    record_history_limit_stop(request, launch)
                elif lifetime_stop:
                    record_lifetime_stop(request, 'box stopped with a final result')
                return poll.completed()
            poll.watch.s3_outage.reset()
        except subprocess.TimeoutExpired as error:
            # Time when S3 cannot be read is not silence from the box.
            poll.watch.last_answer = now
            transfer_error = error
        except AwsUnavailable as error:
            poll.watch.last_answer = now
            if not expired and not poll.watch.s3_outage.retry_after_failure(error, self.clock()):
                raise
            transfer_error = error
        if expired:
            print(f'Cloud gate attempt {attempt} stopped at the request lifetime.', flush=True)
            self.record_launch(request, ledger.text(arguments, 'InstanceType'), '', run_cost.EXPIRED_RESULT,
                               'The instance expired without a final result')
            record_lifetime_stop(request, 'box stopped without a final result')
            raise GateMachineLost('The instance expired without a final result')
        if ec2_error is not None and not poll.interruption_code:
            raise ec2_error
        if stop_reason:
            if notice_code:
                poll.interruption_code = notice_code
            raise GateMachineLost(stop_reason)
        if silent_s >= unreachable_wait_s:
            raise GateMachineLost(f'unreachable: the box sent no log for {silent_s:.0f} seconds '
                             + f'({target_config.UNREACHABLE_WAIT_KEY}={unreachable_wait_s})')
        if result_deadline_reached:
            print(f'Cloud gate attempt {attempt} stopped at the history limit.', flush=True)
            if transfer_error is not None:
                raise GateMachineLost('Artifact transfer failed at the gate deadline') from transfer_error
            record_history_limit_stop(request, launch)
            raise GateMachineLost('The gate reached its time limit without a complete result')
        return None

    def finish_poll(self, folder: Path, request: dict[str, object], poll: _GatePoll) -> None:
        attempt = ledger.text(request, 'attempt')
        paired = request.get('task') == 'paired'
        self.box_region = poll.watch.region
        seen_at = poll.result_seen_at if poll.result_seen_at is not None else ledger.GATE_RESULT_NOT_RECEIVED
        try:
            with cancellation.defer_cleanup_signals():
                try:
                    if poll.result_seen_at is not None and not paired:
                        save(folder / 'outcome.json', poll.completed())
                finally:
                    try:
                        cause = self.terminate(attempt, poll.watch.instance, poll.owner, result_seen_at=seen_at)
                        if cause is not None:
                            print(booking_close_pending_message(cause), file=sys.stderr)
                    except GateTerminationUnconfirmed as error:
                        if paired:
                            raise
                        print(str(error), file=sys.stderr, flush=True)
                        alert_gate_fault(f'aws-gate-stop-{attempt}',
                            f'AWS gate {attempt}: termination of {poll.watch.instance} in {self.box_region} is unconfirmed.')
        except _GATE_ATTEMPT_ERRORS as error:
            poll.outcome = poll.failure(error, paired=paired)


def record_history_limit_stop(request: dict[str, object], launch: dict[str, object]) -> None:
    factor = launch.get('gate_time_limit_factor')
    if request.get('task') != 'paired' and isinstance(factor, float) and factor > 0:
        work = f"{ledger.text(request, 'mode')} {ledger.text(request, 'commit')[:12]}"
        record_gate_stop(ledger.text(request, 'attempt'), limit_stops.ConfigLimit('gate', 'gate_time_limit_factor'),
                         lambda: factor, work)


def validate_run_modules(run: gate_routes.GateRun, request: dict[str, object]) -> None:
    """Only a failed test in a fail-fast run permits missing modules or a missing import check."""
    tests = [job for job in run.jobs if job.kind is gate_routes.GateJobKind.TEST_MODULE]
    checks = [job for job in run.jobs if job.kind is gate_routes.GateJobKind.TYPE_CHECK]
    allow_missing = request.get('fail_fast') is True and any(job.returncode for job in tests)
    with_imports = bool(request.get('imports')) and (
        not allow_missing or any(job.kind is gate_routes.GateJobKind.IMPORT_CHECK for job in run.jobs))
    gate_routes.validate_import_job(run, expected=with_imports)
    modules = {'scripts/' + job.suite + '/' + job.module for job in tests}
    requested = set(cast(list[str], request['modules']))
    if (len(tests) + len(checks) + int(with_imports) != len(run.jobs)
            or len(checks) > (1 if request.get('type_dirs') else 0)
            or len(modules) != len(tests) or not modules <= requested
            or (not allow_missing and modules != requested)):
        raise ValueError('The result has a different module list')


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
    if request.get('task') == 'cargo':
        gate_box.validate_cargo_result(row, request)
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
    record = ledger.mapping(row['record'])
    if (record.get('id') != 'gate-' + ledger.text(request, 'attempt') or record.get('tree') != request['tree']
            or record.get('sha') != request['commit'] or record.get('host') != row.get('host')
            or record.get('kind') != 'gate_run' or record.get('status') != int(not run.passed)):
        raise ValueError('The buildlog record differs from the result')


# Each box that ended with no gate result: its times, whether AWS ended it, and its kept passes.
LOST_BOXES = 'lost_boxes'
# The controller saves the placement facts in the request, so a worker reads no launch history.
GATE_PLACEMENT = 'gate_placement'


def read_gate_placement(history: ledger.GateLaunchHistory, variants: Sequence[GateLaunchVariant], mode: str,
                        values: conf.ConfigRead, policy: conf.ConfigRead, home: str, now: float) -> run_cost.GatePlacement:
    """Read the placement facts of one run kind from the launch history."""
    placement = run_cost.read_placement_run_history(history, now, values, policy, home)
    timing = run_cost.read_gate_timing(history, now, policy)
    return run_cost.gate_placement(placement, timing, variants, mode, max_gate_minutes=values.whole('max_gate_minutes'))


def controller_placement(directory: Path, deployment: dict[str, object], mode: str, settings_path: Path,
                         now: float) -> run_cost.GatePlacement:
    """Read the placement facts of every deployed gate variant once in the controller."""
    values = settings()
    policy = conf.read(settings_path)
    try:
        variants = run_cost.deployed_gate_variants(deployment, gate_spot_policy(values).types).variants
    except (KeyError, TypeError, ValueError):
        # The worker declines a broken deployment with its own reason.
        variants = ()
    history = ledger.GateSpendingReader(directory).read_launch_history()
    return read_gate_placement(history, variants, mode, values, policy, policy.text('region'), now)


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


def request_spot_retry(request: dict[str, object]) -> remote_use.SpotRetry | remote_use.NoSpotRetry:
    """Read the Spot retry facts that the retry loop saved in the attempt request."""
    boxes = ledger.rows(request, 'lost_boxes') if 'lost_boxes' in request else ()
    lost = tuple(remote_use.LostMachine(float(str(box.get('launched_at', 0))), float(str(box.get('ended_at', 0))),
                                        box.get('aws_ended') is True) for box in boxes)
    if not lost:
        return remote_use.NoSpotRetry()
    return remote_use.SpotRetry(lost, float(str(request.get('box_started_at', 0))))


def reconcile_command(directory: Path, *, start_only: bool = False, account: Path | None = None) -> list[str]:
    """Use one unit name so only one reconcile service runs at a time."""
    return controller_service_command('scripts.aws_target.cloud_gate',
        ['--reconcile', '--directory', str(directory), '--settings', str(account or account_settings_path())],
        'cloud-gate-reconcile', start_only=start_only, stop_timeout=controller_stop_timeout(settings()))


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


def controller_stop_timeout(values: conf.ConfigRead) -> float:
    return values.number('termination_timeout_s') + 2 * values.number('api_timeout_s')


def controller_service_command(module: str, arguments: Sequence[str], unit: str, *, stop_timeout: float,
                               paired: bool = False, start_only: bool = False) -> list[str]:
    """Use the installed scaler environment for each gate controller."""
    credential = str(admin_secrets.credentials_file())
    configuration = ['--setenv=CONF_DIR=' + os.environ['CONF_DIR']] if 'CONF_DIR' in os.environ else []
    if 'BUILD_TARGETS_STATE_DIR' in os.environ:
        configuration.append('--setenv=BUILD_TARGETS_STATE_DIR=' + str(target_config.build_targets_state_root()))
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
            '--working-directory=' + str(Path(__file__).resolve().parents[2]), *controller_argv(module, arguments)]


def controller_argv(module: str, arguments: Sequence[str]) -> list[str]:
    """Run a gate worker or cleanup through the shared fork server, which holds the imported code once."""
    if module != 'scripts.aws_target.cloud_gate' or not {'--worker', '--cleanup'} & set(arguments):
        return [sys.executable, '-m', module, *arguments]
    waiter = Path(__file__).with_name('gate_fork_waiter.py')
    return [sys.executable, '-I', '-S', str(waiter), '--memory-max-mib',
            str(settings().whole('fork_server_memory_max_mib')), module, *arguments]


def main(handoff: gate_wait.Handoff | gate_wait.LoopInProcess = gate_wait.LOOP_IN_PROCESS) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    group = parser.add_mutually_exclusive_group(required=True)
    _ = group.add_argument('--worker', type=Path)
    _ = group.add_argument('--cleanup', type=Path)
    _ = group.add_argument('--reconcile', action='store_true')
    _ = parser.add_argument('--directory', required=True, type=Path)
    _ = parser.add_argument('--sidecar', type=Path, help='required with --worker and --cleanup')
    _ = parser.add_argument('--settings', type=Path, default=account_settings_path())
    _ = parser.add_argument('--placement-journal', type=Path)
    _ = parser.add_argument('--cleanup-submission', action='store_true', help=argparse.SUPPRESS)
    args = parser.parse_args()
    directory = cast(Path, args.directory)
    settings_path = cast(Path, args.settings)
    sidecar = cast(Path | None, args.sidecar)
    reconcile = cast(bool, args.reconcile)
    if sidecar is None and not reconcile:
        parser.error('--worker and --cleanup require --sidecar')

    def gate_worker(dispatch: gate_dispatch.GateDispatchRecord | UnassignedCloudGate = UNASSIGNED_CLOUD_GATE) -> GateWorker:
        configuration = conf.read(settings_path)
        api = AwsCli(configuration.text('credentials_profile'), configuration.text('region'), settings().number('api_timeout_s'))
        # The reconcile step publishes no progress, so it has no sidecar.
        return GateWorker(api, ledger.CostLedger(directory), settings_path, sidecar or Path(os.devnull), dispatch=dispatch,
                          launch_cleanup=SERVICE_CLEANUP, start_launch_watch=launch_watch.start, handoff=handoff)

    if reconcile:
        try:
            gate_worker().reconcile()
        except AwsUnavailable as error:
            print(error, file=sys.stderr)
            return 1
        return 0
    cleanup = cast(Path | None, args.cleanup)
    cleanup_submission = cast(bool, args.cleanup_submission)
    folder = cleanup or cast(Path, args.worker)

    with ledger_writer(directory), control_lock(folder):
        if (cleanup is None or cleanup_submission) and not process_stop.start_gate_controller():
            return 1
        if cleanup is not None:
            with cancellation.defer_cleanup_signals():
                process_stop.GateCleanupNotice.discard()
                if not cleanup_folder(folder, gate_worker(), on_empty=report_empty_launch):
                    return 1
                process_stop.record_gate_controller_cleanup()
                return 0
        journal_path = cast(Path | None, args.placement_journal)
        if journal_path is None:
            return execute_gate_worker(folder, gate_worker, handoff)
        journal = gate_dispatch.GateDispatchJournal(journal_path)
        with journal.lock():
            dispatch = journal.read()
            if (dispatch.state != "prelaunch" or folder not in dispatch.folders
                    or (directory, settings_path) != (dispatch.binding.directory, dispatch.binding.account_settings)):
                return 0
            return execute_gate_worker(folder, lambda: gate_worker(dispatch), handoff)


def gate_worker_request(folder: Path) -> dict[str, object] | None:
    outcome_path = folder / 'outcome.json'
    if outcome_path.exists() and read(outcome_path).get('status') != 'pending':
        return None
    request = read(folder / 'request.json')
    word = request.get('mode', '')
    try:
        _ = gate_routes.SuiteMode(word)
    except ValueError:
        reason = f"The tested commit sends the run word '{word}', which main does not read. Merge main first."
        save(outcome_path, {'status': gate_dispatch.RUN_WORD_REFUSED, 'reason': reason})
        print(reason, file=sys.stderr, flush=True)
        return None
    if (request.get('source_form') == gate_source.SOURCE_FORM and not (folder / 'launch.json').exists()
            and not (folder / gate_source.SOURCE_ARCHIVE).is_file()):
        save(outcome_path, {'status': 'fallback', 'reason': 'The gate source archive is absent'})
        return None
    return request


def execute_gate_worker(folder: Path, worker: Callable[[], GateWorker],
                        handoff: gate_wait.Handoff | gate_wait.LoopInProcess = gate_wait.LOOP_IN_PROCESS) -> int:
    if (request := gate_worker_request(folder)) is not None:
        # A resumed controller retained the claim before its wait.
        if queued_cargo(request) and not (isinstance(handoff, gate_wait.Handoff) and handoff.resumed):
            from scripts.aws_target import gpu_trial_records

            gpu_trial_records.retain_cargo_claim(ledger.text(request, 'placement_claim'), folder)
        _ = worker().execute(folder, request, read(folder / 'deployment.json'), outcome_path=folder / 'outcome.json')
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
