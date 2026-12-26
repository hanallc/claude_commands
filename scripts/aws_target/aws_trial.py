"""Compare local revisions on disposable gate instances."""
from __future__ import annotations
try:
    with open(__file__[:__file__.rfind("/") + 1] + "../lib/package_root.py") as _package_root: exec(_package_root.read(), {"__file__": _package_root.name})
except FileNotFoundError:
    pass

import argparse
from collections.abc import Callable, Sequence
from contextlib import redirect_stdout, suppress
from dataclasses import asdict, dataclass, replace
from decimal import Decimal
from datetime import UTC, datetime
from hashlib import sha256
import json
import multiprocessing
import os
import re
import sys
from multiprocessing.connection import wait
from multiprocessing.process import BaseProcess
from pathlib import Path
import signal
import statistics
import subprocess
import time
from typing import Protocol, cast
from uuid import uuid4

from scripts.aws_target.gate_box import (
    GUEST as GUEST, user_data as user_data,
    boot_trap as boot_trap, log_push_loop as log_push_loop,
    RUN_FIELDS as RUN_FIELDS, validate_paired_result as validate_paired_result,
)
from scripts.aws_target import cargo_box, cloud_gate, cloud_gate_run, gate_source, key_refusal, launch_watch, ledger, style_tools
from scripts.aws_target.s3_presign import SigningKey as SigningKey, presign as presign
from scripts.aws_target.aws_target import AwsCli, AwsUnavailable
from scripts.aws_target.config import read_settings, account_settings_path, gate_deployment, gate_regions, trial_spot_policy
from scripts.aws_target.gate_pin import BOX_TYPE_PIN
from scripts.lib import conf, origin_deletion
from scripts.build_queue import snapshot_codec
from scripts.build_queue.admission_jobs import StepJob
from scripts.lib.process_group import send_process_group
from scripts.lib import cancellation, process_stop
from scripts.build_queue.admission_records import process_start_time
from scripts.build_queue.admission_wire import CloudGroup, Owner
from scripts.build_targets import target_config
from scripts.production import gate
from scripts.production.gate_modules import GateRefused

from scripts.aws_target.controller_lock import ledger_writer

LEDGER_WRITER_PROTOCOL = 3


def host_nixpkgs_revision() -> str:
    """Read the nixpkgs revision of the running system."""
    result = subprocess.run(['/run/current-system/sw/bin/nixos-version', '--json'], capture_output=True, text=True)
    if result.returncode:
        raise ValueError(f'nixos-version exited with status {result.returncode}')
    version = ledger.mapping(cast(object, json.loads(result.stdout)))
    return ledger.text(version, 'nixpkgsRevision')


TRIAL_SIGNALS = (signal.SIGINT, signal.SIGTERM, signal.SIGHUP)
PAIRED_TRIAL_JOB = StepJob('test-modules', modules=1)
CPU_TRIAL_TYPE = 'cpu_trial_type'
CPU_TRIAL_ID = 'cpu_trial_id'
CPU_TRIAL_LIMIT = Decimal('2')


def cpu_trial_scope(trial_id: str) -> str:
    if not re.fullmatch(r'[a-zA-Z0-9][a-zA-Z0-9_-]{0,63}', trial_id):
        raise GateRefused('Use 1 to 64 letters, digits, underscores or hyphens for the CPU trial ID. Start with a letter or digit.')
    return cloud_gate.CPU_TRIAL_MODE + '-' + trial_id


def main(argv: Sequence[str], settings_path: Path, directory: Path) -> int:
    with ledger_writer(directory):
        if '--paired-cleanup' in argv:
            return paired_cleanup_main(argv, settings_path, directory)
        if '--paired-worker' in argv:
            return paired_worker_main(argv, settings_path, directory)
        return paired_main(argv, directory)


@dataclass(frozen=True)
class TrialRevision:
    commit: str
    tree: str


@dataclass(frozen=True)
class PairedTrialRequest:
    base: TrialRevision
    changed: TrialRevision
    modules: tuple[str, ...]
    rounds: int
    clone_url: str


def checked_git(repo: Path, *arguments: str) -> str:
    if arguments and arguments[0] in ('push', 'ls-remote'):
        return network_git(repo, *arguments)
    return subprocess.check_output(['git', '-C', str(repo), *arguments], text=True, stderr=subprocess.PIPE).strip()


def network_git(repo: Path, *arguments: str) -> str:
    """Bound network Git calls and stop unreaped Git groups on failure."""
    command = ['git', '-C', str(repo), *arguments]
    timeout = cloud_gate.settings().number('git_network_timeout_s')
    with subprocess.Popen(command, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                          text=True, start_new_session=True) as process:
        try:
            output, errors = process.communicate(timeout=timeout)
        except BaseException:
            if process.returncode is None:
                with cancellation.defer_cleanup_signals():
                    try:
                        send_process_group(process.pid, signal.SIGKILL)
                    except ProcessLookupError:
                        pass
                    _ = process.wait()
            raise
        if process.returncode:
            raise subprocess.CalledProcessError(process.returncode, command, output=output, stderr=errors)
        return output.strip()


def trial_request(repo: Path, base: str, changed: str, modules: Sequence[str], rounds: int) -> PairedTrialRequest:
    """Resolve local commits without changing the source checkout."""
    from urllib.parse import urlsplit
    if rounds <= 0 or not modules or len(set(modules)) != len(modules):
        raise ValueError('Use positive rounds and distinct modules')
    for module in modules:
        path = Path(module)
        if path.is_absolute() or '..' in path.parts or len(path.parts) != 2 or not path.name.endswith('.py'):
            raise ValueError('Use modules as <folder>/<file.py>')
    url = cloud_gate.settings().text('clone_url')
    parsed = urlsplit(url)
    if parsed.username or parsed.password or parsed.query:
        raise ValueError('The clone URL must contain no credential')
    revisions: list[TrialRevision] = []
    for ref in (base, changed):
        commit = checked_git(repo, 'rev-parse', '--verify', ref + '^{commit}')
        tree = checked_git(repo, 'rev-parse', commit + '^{tree}')
        for module in modules:
            if checked_git(repo, 'cat-file', '-t', commit + ':scripts/' + module) != 'blob':
                raise ValueError('The module is absent from a requested tree')
        revisions.append(TrialRevision(commit, tree))
    return PairedTrialRequest(revisions[0], revisions[1], tuple(modules), rounds, url)


def delete_trial_branches(repo: Path, clone_url: str, prefix: str, expires: int, trial_id: str) -> None:
    """Find and delete remote branches in this trial's unique namespace."""
    namespace = f'refs/heads/{prefix}-{expires}-{trial_id}-'
    try:
        remote = checked_git(repo, 'ls-remote', '--heads', clone_url, namespace + '*')
    except (OSError, ValueError, subprocess.SubprocessError):
        print(f'paired trial: could not list branches for trial {trial_id}', file=sys.stderr)
        return
    for line in remote.splitlines():
        fields = line.split()
        if len(fields) != 2 or not fields[1].startswith(namespace):
            continue
        delete_trial_ref(repo, clone_url, fields[1], fields[0])


def delete_trial_ref(repo: Path, clone_url: str, ref: str, commit: str) -> None:
    result = origin_deletion.delete(repo, clone_url, ref, commit,
                                    timeout=cloud_gate.settings().number('git_network_timeout_s'))
    if isinstance(result, origin_deletion.Kept):
        print(f'paired trial: kept {ref}: {result.reason}', file=sys.stderr)


def sweep_trial_branches(repo: Path, clone_url: str, prefix: str, now: int) -> None:
    """Delete expired trial branches without blocking a new trial on failure."""
    namespace = f'refs/heads/{prefix}-'
    try:
        remote = checked_git(repo, 'ls-remote', '--heads', clone_url, namespace + '*')
        for line in remote.splitlines():
            fields = line.split()
            if len(fields) != 2 or not fields[1].startswith(namespace):
                continue
            name = fields[1].removeprefix(namespace)
            match = re.fullmatch(r'([0-9]{1,12})-([0-9a-f]{32})-(base|changed)', name)
            if match and int(match[1]) < now:
                delete_trial_ref(repo, clone_url, fields[1], fields[0])
    except (OSError, ValueError, subprocess.SubprocessError):
        print(f'paired trial: could not sweep old branches for {prefix}', file=sys.stderr)


def module_request(trial: PairedTrialRequest, module: str, attempt: str, expires: int, *, unit: str = "") -> dict[str, object]:
    return {'task': 'paired', 'attempt': attempt, 'base': asdict(trial.base), 'changed': asdict(trial.changed),
            'commit': trial.changed.commit, 'tree': trial.changed.tree, 'head': trial.changed.commit,
            'origin': trial.clone_url, 'clone_url': trial.clone_url, 'mode': 'test-affected',
            'module': module, 'modules': ['scripts/' + module], 'rounds': trial.rounds, 'source_key': '',
            'expires': expires, 'gate_job': snapshot_codec.snapshot_value(replace(PAIRED_TRIAL_JOB, unit=unit)),
            'module_time_limit_s': cloud_gate.settings().number('module_time_limit_s'),
            'delivery_s': cloud_gate.settings().number('termination_timeout_s') + 2 * cloud_gate.settings().number('api_timeout_s')}


def cpu_gate_request(repo: Path, folder: Path, trial: PairedTrialRequest, size: str, trial_id: str, expires: int,
                     source: gate_source.CurrentFilesSource | gate_source.PublicCloneSource) -> dict[str, object]:
    commit = trial.changed.commit
    origin_main = checked_git(repo, 'rev-parse', '--verify', 'refs/remotes/origin/main^{commit}')
    values = cloud_gate.settings()
    request: dict[str, object] = {
        CPU_TRIAL_TYPE: size, CPU_TRIAL_ID: trial_id, BOX_TYPE_PIN: size,
        'attempt': folder.name, 'commit': commit, 'head': commit, 'tree': trial.changed.tree, 'dirty_paths': [],
        'origin': trial.clone_url, 'clone_url': trial.clone_url, 'origin_main': origin_main,
        'mode': 'test-affected', 'modules': ['scripts/' + module for module in trial.modules],
        'expires': expires, 'source_key': '', 'split': True, 'named_modules': True,
        'module_time_limit_s': values.whole('lifetime_minutes') * 60,
        'gate_job': snapshot_codec.snapshot_value(StepJob('test-modules', unit=gate.aws_run_unit(repo), modules=len(trial.modules))),
    }
    if isinstance(source, gate_source.CurrentFilesSource):
        gate_source.archive(repo, folder, (commit, origin_main))
        request.update(source_form=gate_source.SOURCE_FORM,
                       origin_main_tree=checked_git(repo, 'rev-parse', origin_main + '^{tree}'))
    elif int(checked_git(repo, 'rev-list', '--count', commit, '--not', origin_main)):
        bundle = folder / 'source.bundle'
        cloud_gate_run.create_source_bundle(repo, bundle, (commit,), exclude=origin_main)
        request['source_key'] = 'source/' + sha256(bundle.read_bytes()).hexdigest() + '.bundle'
    return request


def module_summary(module: str, rounds: int, runs: Sequence[dict[str, object]]) -> dict[str, object]:
    def median(variant: str, field: str) -> float | None:
        values = [float(str(row[field])) for row in runs if row['variant'] == variant and row.get(field) is not None]
        return statistics.median(values) if values else None
    pairs = {(str(row['variant']), int(str(row['round']))): row for row in runs}
    savings: list[float] = []
    for number in range(1, rounds + 1):
        base, changed = pairs.get(('base', number), {}), pairs.get(('changed', number), {})
        if base.get('cpu_s') is not None and changed.get('cpu_s') is not None:
            savings.append(float(str(base['cpu_s'])) - float(str(changed['cpu_s'])))
    complete = len(pairs) == 2 * rounds
    counts = {row.get('tests') for row in runs}
    return {'module': module, 'rounds': rounds, 'base_median_cpu_s': median('base', 'cpu_s'),
            'changed_median_cpu_s': median('changed', 'cpu_s'),
            'paired_median_saving_cpu_s': statistics.median(savings) if savings else None,
            'base_median_peak_mib': median('base', 'peak_mib'), 'changed_median_peak_mib': median('changed', 'peak_mib'),
            'same_test_count': complete and len(counts) == 1 and None not in counts,
            'all_passed': complete and all(row['status'] == 0 and row.get('tests') is not None
                                          and row.get('failures') == 0 and row.get('errors') == 0 for row in runs)}


def reserve_trial(worker: cloud_gate.GateWorker, requests: Sequence[dict[str, object]],
                  *,
                  check_workers: Callable[[], None] = lambda: None) -> None:
    """Reserve every box before the coordinator permits any launch."""
    check_workers()
    worker.reconcile()
    check_workers()
    worker.charges()
    check_workers()
    values = cloud_gate.settings()
    cpu_scope = ''
    if len(requests) == 1 and CPU_TRIAL_TYPE in requests[0]:
        cpu_scope = cpu_trial_scope(ledger.text(requests[0], CPU_TRIAL_ID))
        trial_policy = cloud_gate.cpu_trial_policy(values, ledger.text(requests[0], CPU_TRIAL_TYPE))
    else:
        trial_policy = trial_spot_policy(values)
    if not trial_policy.types:
        raise GateRefused('No GPU type is available in test_machines for the trial')
    fallback = trial_policy.cap
    now = int(worker.clock())
    if cpu_scope:
        rate, reserved_type = fallback, trial_policy.types[0]
    else:
        readings = worker.book.read_bills()
        day = datetime.fromtimestamp(now, UTC).date().isoformat()
        rate, reserved_type = max((ledger.gate_rate(readings, size, fallback, now, day).usd_per_hour, size)
                                  for size in trial_policy.types)
    policy = read_settings(worker.settings_path)
    allowance = Decimal(str(values.number('attempt_allowance_usd')))
    estimate = sum((ledger.box_cost(ledger.BoxRate(rate, 'trial reserve'), ledger.instant(row, 'expires') - now,
                   policy.box_minimum_seconds) + allowance
                    for row in requests), Decimal(0))
    if cpu_scope:
        stop = worker.book.directory / 'paired-trials' / ('.' + cpu_scope + '.limit')
        if stop.exists():
            raise GateRefused('This CPU trial stopped at the $2 spend limit')
        booked = cpu_trial_total(worker.book, cpu_scope, policy.box_minimum_seconds, now)
        print(f'CPU trial booked ${booked}. New reservation ${estimate}. Limit ${CPU_TRIAL_LIMIT}.', file=sys.stderr)
        if booked + estimate > CPU_TRIAL_LIMIT:
            cloud_gate.save(stop, {'booked_usd': str(booked), 'new_reservation_usd': str(estimate)})
            raise GateRefused('The new reservation would exceed the $2 CPU trial spend limit')
    else:
        state = worker.book.read_spend_evidence(policy, now)
        costs = ledger.costs_from_evidence(state, policy, now)
        daily_future, monthly_future = ledger.gate_future_costs(state, policy, now)
        daily_room = policy.daily_limit_usd - costs.daily.usd - daily_future
        monthly_room = policy.monthly_limit_usd - costs.monthly.usd - monthly_future
        print(f'Paired trial estimate: ${estimate}; daily room: ${daily_room}; monthly room: ${monthly_room}', file=sys.stderr)
    reserved: list[str] = []
    try:
        for request in requests:
            check_workers()
            attempt = ledger.text(request, 'attempt')
            # Use the highest rate until AWS confirms the actual type.
            reply = worker.book.reserve_gate(worker.settings_path, ledger.GateReservation(
                attempt, now if cpu_scope else int(worker.clock()), ledger.instant(request, 'expires'), fallback, allowance,
                instance_type=reserved_type, mode=cpu_scope))
            if isinstance(reply, (ledger.GateCapReached, ledger.GateAttemptEnded)):
                raise GateRefused(reply.reason)
            reserved.append(attempt)
        check_workers()
    except BaseException:
        for attempt in reserved:
            worker.book.resolve_gate(attempt, ledger.GateAbsent(int(worker.clock())))
        raise


def cpu_trial_charge(reservation: ledger.GateReservation, minimum_seconds: int, now: int) -> Decimal:
    if isinstance(reservation.state, ledger.GateAbsent):
        return Decimal(0)
    rate = ledger.cap_rate(reservation.usd_per_hour)
    started = reservation.at
    ended = max(reservation.expires, now)
    if isinstance(reservation.state, ledger.GateTerminated):
        ended = reservation.state.at
        if isinstance(reservation.owner, ledger.GateWorkerOwner):
            path = Path(reservation.owner.folder) / 'launch.json'
            launch = cloud_gate.read(path) if path.is_file() else {}
            if cloud_gate.CPU_TRIAL_OFFER_RATE in launch:
                price = conf.decimal(ledger.text(launch, cloud_gate.CPU_TRIAL_OFFER_RATE))
                if not 0 <= price <= rate.usd_per_hour:
                    raise ValueError('The saved CPU trial offer price is invalid')
                rate = ledger.BoxRate(price, 'live Spot offer')
            launched_at = launch.get('launched_at')
            if isinstance(launched_at, (int, float)):
                started = min(int(launched_at), ended)
    return ledger.box_cost(rate, ended - started, minimum_seconds) + ledger.gate_allowance(reservation).usd


def cpu_trial_total(book: ledger.CostLedger, scope: str, minimum_seconds: int, now: int) -> Decimal:
    state = book.priced_trial_snapshot(ledger.CpuTrialScope(scope), now)
    return sum((cpu_trial_charge(row, minimum_seconds, now) for row in state.gate_reservations),
               Decimal(0))


def trial_cost(book: ledger.CostLedger, attempts: set[str], settings_path: Path, now: int) -> tuple[Decimal, bool]:
    """Price only this trial; retain uncertain launch costs."""
    policy = read_settings(settings_path)
    total = Decimal(0)
    complete = True
    state = book.priced_trial_snapshot(ledger.TrialAttempts(frozenset(attempts)), now)
    intervals = ledger.gate_compute_intervals(state, now, policy.box_minimum_seconds, reserve=True)
    for reservation in state.gate_reservations:
        if isinstance(reservation.state, ledger.GateAbsent):
            continue
        confirmed = isinstance(reservation.state, ledger.GateTerminated)
        complete = complete and confirmed
        if reservation.mode.startswith(cloud_gate.CPU_TRIAL_MODE + '-'):
            total += cpu_trial_charge(reservation, policy.box_minimum_seconds, now)
            continue
        total += sum((row.usd for row in intervals if row.source == ledger.gate_charge_source(reservation.attempt)), Decimal(0))
        total += ledger.gate_allowance(reservation).usd
    return total, complete


def cpu_trial_result(folder: Path, request: dict[str, object], book: ledger.CostLedger,
                     settings_path: Path) -> dict[str, object]:
    row: dict[str, object] = {'attempt': folder.name, 'instance_type': request[CPU_TRIAL_TYPE],
                              'verdict': 'incomplete'}
    outcome_path = folder / 'outcome.json'
    outcome = cloud_gate.read(outcome_path) if outcome_path.is_file() else {}
    if request.get('task') == 'cargo':
        verdict = cargo_box.outcome(folder, request, outcome)
        if isinstance(verdict, cargo_box.GuestError):
            row['reason'] = verdict.reason
        elif isinstance(verdict, cargo_box.NotRun):
            return {**row, 'verdict': 'error', 'reason': verdict.reason}
        result = verdict.report
        row.update({key: result[key] for key in ('cargo_commit', 'exit_code', 'crates', 'passed', 'failed', 'skipped',
                                                  'preparation_s', 'build_s', 'test_s', 'memory_peak_bytes') if key in result})
    else:
        if not outcome_path.is_file():
            return row
        if outcome.get('status') != 'complete':
            return {**row, 'reason': outcome.get('reason', outcome.get('status'))}
        result = cloud_gate_run.outcome_result(folder, outcome)
    launch = cloud_gate.read(folder / 'launch.json')
    row.update(verdict=result['verdict'], region=launch['region'], gate_seconds=result['gate_s'])
    launched = launch.get('launched_at')
    started, finished = result.get('gate_started_at'), result.get('gate_finished_at')
    if isinstance(launched, (int, float)) and isinstance(started, (int, float)) and isinstance(finished, (int, float)):
        row.update(setup_seconds=max(0, started - launched), wall_seconds=max(0, finished - launched))
    reservation = book.read_gate_booking(folder.name)
    if reservation is not None and isinstance(reservation.state, ledger.GateTerminated):
        minimum = read_settings(settings_path).box_minimum_seconds
        started = int(launched) if isinstance(launched, (int, float)) else reservation.at
        row['estimated_billed_seconds'] = max(minimum, reservation.state.at - started)
    row[cloud_gate.CPU_TRIAL_OFFER_RATE] = launch.get(cloud_gate.CPU_TRIAL_OFFER_RATE)
    return row


def trial_query_cost(folder: Path) -> Decimal:
    path = folder / 'query-cost.json'
    return Decimal(str(cloud_gate.read(path)['usd'])) if path.exists() else Decimal(0)


def cleanup_trial(folder: Path, worker: cloud_gate.GateWorker) -> bool:
    return cloud_gate.cleanup_folder(folder, worker)


def sweep_trial_resources(folder: Path, worker: cloud_gate.GateWorker) -> None:
    """Clean expired trials before a new trial reserves boxes."""
    previous_trials = [path for path in sorted(folder.parent.iterdir()) if path != folder and path.is_dir()]
    for previous in previous_trials:
        cloud_gate_run.recover_attempt_controllers(previous)
    unresolved = {row.attempt for row in worker.book.read_open_gate_evidence().gate_reservations if worker.cleanup_due(row)}
    for previous in previous_trials:
        requests = [(path, cloud_gate.read(path)) for path in sorted(previous.glob('*/request.json'))]
        if requests and all(ledger.instant(row, 'expires') <= worker.clock() for _, row in requests):
            due = [path for path, row in requests if ledger.text(row, 'attempt') in unresolved]
            if due:
                _ = cloud_gate.cleanup_requests(due, worker)
            if (previous / gate_source.SOURCE_ARCHIVE).is_file():
                discard_unowned_trial_archive(previous, worker.book.directory)


def paired_cleanup_main(argv: Sequence[str], settings_path: Path, directory: Path) -> int:
    parser = argparse.ArgumentParser()
    _ = parser.add_argument('--paired-cleanup', type=Path, required=True)
    class CleanupArguments(argparse.Namespace):
        paired_cleanup: Path = Path()
    args = parser.parse_args(list(argv), namespace=CleanupArguments())
    policy = conf.read(settings_path)
    worker = cloud_gate.GateWorker(AwsCli(policy.text('credentials_profile'), policy.text('region'),
        cloud_gate.settings().number('api_timeout_s')), ledger.CostLedger(directory), settings_path,
        args.paired_cleanup / 'reservation.cgroup', clock=time.time, start_launch_watch=launch_watch.start)
    with cancellation.defer_cleanup_signals():
        if not cleanup_trial(args.paired_cleanup, worker):
            return 1
        process_stop.record_gate_controller_cleanup()
        return 0


class LaunchBarrier(Protocol):
    def send(self, obj: object, /) -> None: ...
    def recv(self) -> object: ...
    def close(self) -> None: ...


def paired_module(folder: Path, directory: Path, settings_path: Path, connection: LaunchBarrier, *,
                  group: CloudGroup) -> None:
    """Keep one queue slot while the shared worker owns its box."""
    policy = conf.read(settings_path)
    try:
        initial = cloud_gate.read(folder / 'request.json')
        size = str(initial.get(CPU_TRIAL_TYPE, ''))
        job = (StepJob('test-modules', modules=len(cast(list[str], initial['modules'])))
               if size and initial.get('task') != 'cargo' else PAIRED_TRIAL_JOB)
        worker = cloud_gate.GateWorker(AwsCli(policy.text('credentials_profile'), policy.text('region'),
            cloud_gate.settings().number('api_timeout_s')), ledger.CostLedger(directory), settings_path,
            folder / 'reservation.cgroup', clock=time.time, cpu_trial_type=size, start_launch_watch=launch_watch.start)
        with redirect_stdout(sys.stderr), cloud_gate_run.cloud_reservation(
                folder, worker.sidecar, job, group=group) as slot:
            try:
                connection.send('ready')
                try:
                    decision = connection.recv()
                except EOFError:
                    return
                if decision != 'launch':
                    return
                if (folder / 'outcome.json').exists():
                    return
                # The coordinator sets the box expiry at launch, so read the request now.
                request = cloud_gate.read(folder / 'request.json')
                deployment = cloud_gate.read(folder / 'deployment.json')
                outcome = worker.execute(folder, request, deployment)
                cloud_gate.save(folder / 'outcome.json', outcome)
                slot.status = int(outcome.get('status') != 'complete')
            finally:
                with cancellation.defer_cleanup_signals():
                    if not cleanup_trial(folder, worker):
                        slot.status = 1
    except BaseException as error:
        cloud_gate.save(folder / 'outcome.json', {'status': 'fallback', 'reason': str(error)})
    finally:
        connection.close()


def _start_paired_module(folder: Path, directory: Path, settings_path: Path, connection: LaunchBarrier, *,
                         group: CloudGroup, coordinator_ends: tuple[LaunchBarrier, ...]) -> None:
    # Only the coordinator keeps these ends so its exit sends EOF to each worker.
    for end in coordinator_ends:
        end.close()
    paired_module(folder, directory, settings_path, connection, group=group)


@dataclass(frozen=True)
class CoordinatorIsCaller:
    """The caller runs the coordinator in its own process."""


COORDINATOR_IS_CALLER = CoordinatorIsCaller()


def module_cleanup_deadline() -> float:
    """Give a stopped module the time to terminate its box."""
    limits = cloud_gate.settings()
    return time.monotonic() + limits.number('termination_timeout_s') + 2 * limits.number('api_timeout_s')


def coordinate_trial(folder: Path, directory: Path, settings_path: Path, *,
                     caller: Owner | CoordinatorIsCaller = COORDINATOR_IS_CALLER) -> int:
    """Launch all modules after every slot and cost reservation succeeds."""
    if isinstance(key_refusal.read(directory), key_refusal.KeyRefused):
        print('paired trial: ' + key_refusal.REFUSED_REASON, file=sys.stderr)
        return 1
    from scripts.aws_target.aws_target import control_lock
    started_at = time.time()
    policy = conf.read(settings_path)
    book = ledger.CostLedger(directory)
    worker = cloud_gate.GateWorker(AwsCli(policy.text('credentials_profile'), policy.text('region'),
        cloud_gate.settings().number('api_timeout_s')), book, settings_path, folder / 'reservation.cgroup',
        clock=time.time, start_launch_watch=launch_watch.start if isinstance(caller, Owner) else lambda _: None)
    requests = [cloud_gate.read(path) for path in sorted(folder.glob('*/request.json'))]
    children: list[tuple[BaseProcess, LaunchBarrier]] = []
    workers: dict[int, tuple[str, LaunchBarrier]] = {}
    waiting: set[int] = set()
    launched_count = 0
    abort_sent = False
    failed = False
    # A trial makes no Cost Explorer read now; an older trial keeps the fee it saved.
    query_fee = trial_query_cost(folder)

    def check_workers() -> None:
        # A worker sends no more messages after it reports ready.
        for descriptor in wait(list(workers), timeout=0):
            assert isinstance(descriptor, int)
            attempt, _connection = workers[descriptor]
            raise GateRefused(f'{attempt}: The module ended before launch')

    def check_caller(owner: Owner) -> None:
        if process_start_time(owner.pid) != owner.start_time:
            raise GateRefused('The trial caller is no longer live')

    def abort_unlaunched() -> None:
        nonlocal abort_sent
        if abort_sent or launched_count == len(children):
            return
        abort_sent = True
        pending = children[launched_count:]
        for process, connection in pending:
            if process.is_alive():
                try:
                    connection.send('abort')
                except (OSError, ValueError, EOFError):
                    pass
        if not waiting:
            deadline = module_cleanup_deadline()
            for process, _connection in pending:
                process.join(timeout=max(0, deadline - time.monotonic()))
        for process, _connection in pending:
            if process.is_alive():
                process.terminate()

    try:
        sweep_trial_resources(folder, worker)
        pid = os.getpid()
        start = process_start_time(pid)
        if start is None:
            raise GateRefused('The trial coordinator has no live process identity')
        coordinator = Owner(pid, start)
        trial_caller = caller if isinstance(caller, Owner) else coordinator
        context = multiprocessing.get_context('fork')
        for request in requests:
            attempt = ledger.text(request, 'attempt')
            parent, child = context.Pipe()
            coordinator_ends = tuple(connection for _, connection in children) + (parent,)
            process = context.Process(target=_start_paired_module,
                args=(folder / attempt, directory, settings_path, child),
                kwargs={'group': CloudGroup(folder.name, len(requests), started_at, coordinator),
                        'coordinator_ends': coordinator_ends})
            try:
                with child:
                    process.start()
            except BaseException:
                parent.close()
                raise
            children.append((process, parent))
            descriptor = parent.fileno()
            workers[descriptor] = (attempt, parent)
            waiting.add(descriptor)
        while waiting:
            for descriptor in wait(list(workers)):
                assert isinstance(descriptor, int)
                attempt, connection = workers[descriptor]
                if descriptor not in waiting:
                    raise GateRefused(f'{attempt}: The module ended before launch')
                try:
                    if connection.recv() == 'ready':
                        waiting.remove(descriptor)
                        continue
                except EOFError:
                    pass
                outcome = folder / attempt / 'outcome.json'
                reason = cloud_gate.read(outcome).get('reason') if outcome.exists() else None
                raise GateRefused(f'{attempt}: {reason or "The module exited before cloud admission"}')
        # The lock protects the batch of cost reservations across trials.
        with control_lock(directory / 'paired-trial-slots'):
            pending = [request for request in requests
                       if not (folder / ledger.text(request, 'attempt') / 'outcome.json').exists()]
            # The box lifetime starts at launch, so a queue wait does not shorten the run budget.
            expires = int(worker.clock()) + cloud_gate.settings().whole('lifetime_minutes') * 60
            for request in pending:
                request['expires'] = expires
                cloud_gate.save(folder / ledger.text(request, 'attempt') / 'request.json', request)
            check_caller(trial_caller)
            reserve_trial(worker, pending, check_workers=check_workers)
        check_workers()
        try:
            for _process, connection in children:
                check_caller(trial_caller)
                connection.send('launch')
                launched_count += 1
        except (OSError, ValueError, EOFError, GateRefused) as error:
            failed = True
            # Let launched modules finish if the caller closed stderr.
            with suppress(OSError):
                print('paired trial: ' + str(error), file=sys.stderr)
            with cancellation.defer_cleanup_signals():
                abort_unlaunched()
        for process, _connection in children[:launched_count]:
            process.join()
    except (OSError, ValueError, EOFError, GateRefused, AwsUnavailable, subprocess.SubprocessError,
            KeyboardInterrupt) as error:
        print('paired trial: ' + str(error), file=sys.stderr)
        failed = True
    finally:
        with cancellation.defer_cleanup_signals():
            abort_unlaunched()
            for process, connection in children:
                if process.is_alive():
                    process.terminate()
                connection.close()
            deadline = module_cleanup_deadline()
            for process, _connection in children:
                process.join(timeout=max(0, deadline - time.monotonic()))
                if process.is_alive():
                    # cleanup_trial ends the box that this module did not end.
                    process.kill()
                    process.join()
            failed = not cleanup_trial(folder, worker) or failed
    summaries: list[dict[str, object]] = []
    cursor = folder / 'emitted.json'
    emitted = cloud_gate.read(cursor) if cursor.exists() else {}
    for request in requests:
        attempt = ledger.text(request, 'attempt')
        path = folder / attempt
        if CPU_TRIAL_TYPE in request:
            result = cpu_trial_result(path, request, book, settings_path)
            print(json.dumps(result), flush=True)
            failed = failed or result['verdict'] != 'pass'
            continue
        runs: list[dict[str, object]] = []
        if (path / cloud_gate.RESULT_FILE).exists():
            row = cloud_gate.read(path / cloud_gate.RESULT_FILE)
            launch = cloud_gate.read(path / 'launch.json')
            try:
                validate_paired_result(row, request, ledger.text(launch, 'instance'))
                runs = list(ledger.rows(row, 'runs'))
            except (ValueError, KeyError, TypeError) as error:
                print('paired trial: ' + str(error), file=sys.stderr)
        elif (path / 'outcome.json').is_file():
            outcome = cloud_gate.read(path / 'outcome.json')
            if outcome.get('status') != 'complete':
                print(f"paired trial: {attempt}: {outcome.get('reason', outcome.get('status'))}", file=sys.stderr)
                failed = True
        if not runs and (path / 'gate.log').exists():
            # A stopped guest can leave complete samples before its final reply.
            for line in (path / 'gate.log').read_text().splitlines():
                try:
                    sample = ledger.mapping(cast(object, json.loads(line)))
                    partial = {**request, 'runs': [*runs, sample], 'verdict': 'fail'}
                    launch = cloud_gate.read(path / 'launch.json')
                    validate_paired_result(partial, request, ledger.text(launch, 'instance'))
                    runs.append(sample)
                except (ValueError, KeyError, TypeError):
                    continue
        for sample in runs:
            identity = f"{attempt}:{sample['variant']}:{sample['round']}"
            if identity not in emitted:
                print(json.dumps(sample), flush=True)
                emitted[identity] = True
                cloud_gate.save(cursor, emitted)
        summary = module_summary(ledger.text(request, 'module'), ledger.instant(request, 'rounds'), runs)
        failed = failed or summary['all_passed'] is not True
        summaries.append(summary)
    for summary in summaries:
        print(json.dumps(summary), flush=True)
    now = int(time.time())
    cost, cleanup = trial_cost(book, {ledger.text(row, 'attempt') for row in requests}, settings_path, now)
    cost += query_fee
    summary = {'total_cost_usd': float(cost), 'cost_basis': 'estimate', 'cleanup_complete': cleanup}
    if len(requests) == 1 and CPU_TRIAL_TYPE in requests[0]:
        scope = cpu_trial_scope(ledger.text(requests[0], CPU_TRIAL_ID))
        minimum = read_settings(settings_path).box_minimum_seconds
        summary['cpu_trial_total_usd'] = float(cpu_trial_total(book, scope, minimum, now))
    print(json.dumps(summary), flush=True)
    return int(failed or not cleanup)


def paired_worker_main(argv: Sequence[str], settings_path: Path, directory: Path) -> int:
    parser = argparse.ArgumentParser()
    _ = parser.add_argument('--paired-worker', type=Path, required=True)
    _ = parser.add_argument('--caller-pid', type=int, required=True)
    _ = parser.add_argument('--caller-start-time', required=True)
    class WorkerArguments(argparse.Namespace):
        paired_worker: Path = Path()
        caller_pid: int = 0
        caller_start_time: str = ''
    args = parser.parse_args(list(argv), namespace=WorkerArguments())
    if not process_stop.start_gate_controller():
        return 1
    return coordinate_trial(args.paired_worker, directory, settings_path,
                            caller=Owner(args.caller_pid, args.caller_start_time))


def paired_service(command: Sequence[str], folder: Path, stop_timeout: float) -> int:
    """Run the paired controller and stop it after an interrupt."""
    try:
        return cloud_gate_run.run_gate_controller(command, paired_unit(folder), folder, stop_timeout,
                                              cloud_gate_run.run_user_service)
    except KeyboardInterrupt as interrupted:
        if isinstance(interrupted.__cause__, process_stop.GateControllerStopFailed):
            raise interrupted.__cause__ from None
        return 1


def paired_unit(folder: Path) -> str:
    return 'cloud-paired-trial-' + folder.name


def discard_unowned_trial_archive(folder: Path, directory: Path) -> None:
    """Remove the package after systemd and the ledger confirm that it has no owner."""
    try:
        unit = process_stop.read_user_unit(paired_unit(folder), cloud_gate.settings().number('api_timeout_s'))
        if unit.state is not process_stop.UserUnitState.GONE:
            return
        attempts = {path.parent.name for path in folder.glob('*/request.json')}
        book = ledger.CostLedger(directory)
        rows = book.read_open_gate_evidence().gate_reservations if book.path.exists() else ()
        if not any(row.attempt in attempts and ledger.gate_is_open(row) for row in rows):
            cloud_gate.discard_source_archive(folder)
            for attempt in attempts:
                cloud_gate.discard_source_archive(folder / attempt)
    except (OSError, ValueError, subprocess.SubprocessError) as error:
        print(f'Paired source archive cleanup could not confirm ownership. {error}', file=sys.stderr)


def paired_main(argv: Sequence[str], directory: Path) -> int:
    parser = argparse.ArgumentParser(description='Compare two local revisions on disposable gate boxes',
                                     epilog='Legacy deployments manage their own trial branches.')
    _ = parser.add_argument('--base')
    _ = parser.add_argument('--changed')
    _ = parser.add_argument('--commit', help='Run one CPU gate on this commit.')
    _ = parser.add_argument('--cpu-box-type', help='Select the CPU instance type for --commit.')
    _ = parser.add_argument('--cpu-trial-id', help='Use the same ID for all runs in the $2 CPU trial.')
    work = parser.add_mutually_exclusive_group(required=True)
    _ = work.add_argument('--modules', nargs='+')
    _ = work.add_argument('--nextest', action='store_true', help='End a CPU trial command with nextest arguments.')
    _ = parser.add_argument('--rounds', type=int, help='Set the repeat count for a paired trial.')
    _ = parser.add_argument('--repo', type=Path)
    class PairedArguments(argparse.Namespace):
        base: str | None = None
        changed: str | None = None
        commit: str | None = None
        cpu_box_type: str | None = None
        cpu_trial_id: str | None = None
        modules: list[str] = []
        rounds: int | None = None
        repo: Path | None = None
    options = list(argv)
    end = options.index('--nextest') + 1 if '--nextest' in options else len(options)
    args = parser.parse_args(options[:end], namespace=PairedArguments())
    nextest = options[end:] if '--nextest' in options else None
    if nextest is not None and (not nextest or not args.commit
            or any(word.partition('=')[0] == '--modules' for word in nextest)
            or args.repo is None):
        parser.error('Use --nextest last with --repo and --commit, without --modules.')
    if args.repo is None:
        args.repo = Path.home() / '.claude'
    if args.cpu_box_type or args.commit or args.cpu_trial_id:
        if (not args.commit or not args.cpu_box_type or not args.cpu_trial_id
                or args.base is not None or args.changed is not None
                or args.rounds is not None):
            parser.error('Use --commit, --cpu-box-type and --cpu-trial-id without --base, --changed or --rounds.')
        base = changed = args.commit
    else:
        if args.base is None or args.changed is None:
            parser.error('Use --base and --changed for a paired trial.')
        base, changed = args.base, args.changed
    trial_id = ''
    prefix = ''
    clone_url = ''
    expires = 0
    folder = directory / 'paired-trials' / uuid4().hex
    unit = paired_unit(folder)
    folder_created = False
    submission_attempted = False
    attempts: set[str] = set()
    status = 1
    try:
        pid = os.getpid()
        start = process_start_time(pid)
        if start is None:
            raise GateRefused('The trial caller has no live process identity')
        modules = args.modules
        if not args.cpu_box_type and len(modules) > cloud_gate.settings().whole('trial_module_limit'):
            raise GateRefused('The trial has more modules than trial_module_limit allows')
        trial = (nextest if nextest is not None else
                 trial_request(args.repo, base, changed, modules, 3 if args.rounds is None else args.rounds))
        home = conf.read(account_settings_path()).text('region')
        _ = gate_regions(home)
        deployment = gate_deployment(directory / 'gate-deployment.json', home)
        if args.cpu_box_type:
            assert args.cpu_trial_id
            _ = cpu_trial_scope(args.cpu_trial_id)
            _ = cloud_gate.cpu_trial_policy(cloud_gate.settings(), args.cpu_box_type)
            if not cloud_gate.cpu_trial_variants(deployment, args.cpu_box_type):
                raise GateRefused(f'The gate stack allows no US or EU subnet for {args.cpu_box_type}')
        source = gate_source.deployment_source(deployment)
        source_fields: dict[str, object] = {}
        if isinstance(trial, PairedTrialRequest):
            pins = style_tools.commits(args.repo, trial.changed.commit, '' if args.cpu_box_type else trial.base.commit)
            if style_tools.BASE in pins and pins[style_tools.BASE] is None:
                print(f'Base {trial.base.commit} has no {style_tools.KEY}. Its tests run without cargo-style.', flush=True)
                source_fields['style_base_missing'] = True
            packs = {name: pin for name, pin in pins.items() if pin is not None}
            for pin in packs.values():
                _ = style_tools.pack(directory, pin)
            source_fields['style_commits'] = packs
        expires = int(time.time()) + cloud_gate.settings().whole('lifetime_minutes') * 60
        folder.mkdir(parents=True)
        folder_created = True
        if args.cpu_box_type:
            assert args.cpu_trial_id
            path = folder / uuid4().hex
            path.mkdir()
            if isinstance(trial, list):
                if not isinstance(source, gate_source.CurrentFilesSource):
                    raise GateRefused('The Cargo trial requires a current-files deployment')
                request = cargo_box.request(args.repo, changed, path, trial, {})
                request.update(cpu_trial_type=args.cpu_box_type, cpu_trial_id=args.cpu_trial_id, expires=expires,
                               module_time_limit_s=cloud_gate.settings().number('module_time_limit_s'))
                request[BOX_TYPE_PIN] = args.cpu_box_type
            else:
                request = cpu_gate_request(args.repo, path, trial, args.cpu_box_type, args.cpu_trial_id, expires, source)
                request.update(source_fields)
            cloud_gate.save(path / 'request.json', request)
            cloud_gate.save(path / 'deployment.json', deployment)
            attempts.add(path.name)
        else:
            assert isinstance(trial, PairedTrialRequest)
            if isinstance(source, gate_source.CurrentFilesSource):
                origin_main = checked_git(args.repo, 'rev-parse', '--verify', 'refs/remotes/origin/main^{commit}')
                gate_source.archive(args.repo, folder, (trial.base.commit, trial.changed.commit, origin_main))
                source_fields.update({'source_form': gate_source.SOURCE_FORM, 'origin_main': origin_main,
                                 'origin_main_tree': gate_source.git(args.repo, 'rev-parse', origin_main + '^{tree}')})
            else:
                clone_url = trial.clone_url
                prefix = cloud_gate.settings().text('trial_branch_prefix')
                sweep_trial_branches(args.repo, clone_url, prefix, int(time.time()))
                trial_id = folder.name
                for variant, revision in (('base', trial.base), ('changed', trial.changed)):
                    branch = f'{prefix}-{expires}-{folder.name}-{variant}'
                    _ = checked_git(args.repo, 'check-ref-format', 'refs/heads/' + branch)
                    _ = checked_git(args.repo, 'push', clone_url, revision.commit + ':refs/heads/' + branch)
            team = gate.aws_run_unit(args.repo)
            for module in trial.modules:
                path = folder / uuid4().hex
                path.mkdir()
                cloud_gate.save(path / 'request.json', {**module_request(trial, module, path.name, expires, unit=team), **source_fields})
                cloud_gate.save(path / 'deployment.json', deployment)
                attempts.add(path.name)
        stop_timeout = cloud_gate.controller_stop_timeout(cloud_gate.settings())
        arguments = ['--paired-worker', str(folder), '--caller-pid', str(pid), '--caller-start-time', start]
        command = cloud_gate.controller_service_command('scripts.aws_target.aws_trial', arguments,
                                                        unit, paired=True, stop_timeout=stop_timeout)
        submission_attempted = True
        status = paired_service(command, folder, stop_timeout)
        return status
    except (OSError, ValueError, GateRefused, subprocess.SubprocessError, KeyboardInterrupt) as error:
        print('paired trial: ' + str(error), file=sys.stderr)
        cost: float | None = 0
        cleanup = not submission_attempted
        if submission_attempted:
            try:
                recorded, settled = trial_cost(ledger.CostLedger(directory), attempts, account_settings_path(), int(time.time()))
                cost = float(recorded + trial_query_cost(folder))
                cleanup = settled and not (isinstance(error, process_stop.GateControllerStopFailed)
                                           or isinstance(error.__cause__, process_stop.GateControllerStopFailed))
            except (OSError, ValueError, KeyError, TypeError, ArithmeticError) as cost_error:
                print(f'Paired trial costs are unavailable. {cost_error}', file=sys.stderr)
                cost = None
        print(json.dumps({'total_cost_usd': cost, 'cost_basis': 'estimate', 'cleanup_complete': cleanup}))
        return 1
    finally:
        with cancellation.defer_cleanup_signals():
            if folder_created and status and any(folder.glob('**/' + gate_source.SOURCE_ARCHIVE)):
                if submission_attempted:
                    discard_unowned_trial_archive(folder, directory)
                else:
                    cloud_gate.discard_source_archive(folder)
                    for path in folder.glob('*/' + gate_source.SOURCE_ARCHIVE):
                        cloud_gate.discard_source_archive(path.parent)
            if trial_id:
                delete_trial_branches(args.repo, clone_url, prefix, expires, trial_id)


if __name__ == '__main__':
    raise SystemExit(main(sys.argv[1:], account_settings_path(), target_config.ssh_target_state_directory('aws')))
