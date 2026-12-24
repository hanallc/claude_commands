"""Implement the Hana GPU route behind the hana_placement boundary types."""
from __future__ import annotations

from collections.abc import Iterable, Sequence
from dataclasses import dataclass, replace
from decimal import Decimal
import json
import re
from pathlib import Path
from typing import TYPE_CHECKING, Literal, Protocol, cast

from scripts.aws_target import gpu_trial_records
from scripts.build_targets.execution_transport import BoxTransport, CargoNextestTransport, HanaGpuNextestTransport, is_box_target
from scripts.aws_target import config as aws_config, machines
from scripts.aws_target.config import SpotPolicy, lane_spot_policy
from scripts.aws_target.daily_limit import COUNTED_IN_DAILY_LIMIT, DailyLimitScope
from scripts.aws_target.gate_pin import NO_PIN, GatePin
from scripts.aws_target.gpu_command_policy import nextest_name_filters, refuse_gpu_command_overrides

from scripts.aws_target.hana_placement import ExecutionTransport, HanaStepRefused
from scripts.build_queue import execution_identity, placement
from scripts.lib import cancellation
if TYPE_CHECKING:
    from collections.abc import Callable
    from scripts.aws_target import gpu_size_trial
    from scripts.build_queue import admission_records as records
    from scripts.build_targets.target_config import SshTarget
    from scripts.lib import conf
    from scripts.mac_test import claim_state

def read_execution_transport(target: SshTarget) -> ExecutionTransport:
    """Select the configured transport before reading SSH settings."""
    from scripts.build_targets import target_config

    return target_config.read_execution_transport(target)

class HanaEvidenceRequest(Protocol):
    """The request fields needed to read Hana GPU placement evidence."""

    @property
    def episode(self) -> str: ...

    @property
    def profile(self) -> records.StepProfile | records.ProgramProfile: ...

    @property
    def constraints(self) -> placement.PlacementConstraints: ...


GPU_SETUP_REQUIRED = 'Hana GPU setup is required. On natedev, run deploy.py up --workload gates --approve-resources'
GPU_COMMAND_REQUIRED = 'This target requires a Hana verify command'
GPU_MEND_REFUSED = 'cargo-mend is not on the Hana GPU box'
GPU_PIN_REQUIRED = "This target requires a producer's hana-gpu permission"
# A Hana step with no hana-gpu pin can take an AWS place for this kind only (List 132).
ROUTED_GPU_KIND = 'check'
GPU_CARGO_KINDS = {'check': 'check', 'build': 'build', 'doc': 'doc', 'lint': 'clippy', 'example': 'clippy',
                   'test': 'nextest'}
# The verify.sh doc command starts with this prefix; the guest sets the same RUSTDOCFLAGS.
GPU_DOC_PREFIX = ('env', '-u', 'CARGO_MAKEFLAGS', '-u', 'MAKEFLAGS', '-u', 'MFLAGS', 'RUSTDOCFLAGS=-D warnings')
GPU_CLIPPY_REPAIR_PREFIX = ('env', '-u', 'CARGO_MAKEFLAGS', '-u', 'MAKEFLAGS', '-u', 'MFLAGS')


@dataclass(frozen=True)
class GpuLocalLint:
    """A Verify lint step that uses an AWS claim and runs on natedev."""
    argv: tuple[str, ...]


def gpu_local_lint(kind: str, command: tuple[str, ...]) -> GpuLocalLint | None:
    if kind != 'lint':
        return None
    if command[:5] == ('env', 'RUSTC_WRAPPER=', 'cargo', 'mend', '--all-targets'):
        return GpuLocalLint(command[2:])
    if command[:9] == (*GPU_CLIPPY_REPAIR_PREFIX, 'cargo', 'clippy'):
        options = command[9:]
        if '--' in options:
            options = options[:options.index('--')]
        if '--fix' in options:
            return GpuLocalLint(command[7:])
    return None


def routed_gpu_refusal(kind: str) -> str:
    """Give the reason that a step with no hana-gpu pin stays off the box, or '' for a check (List 132)."""
    return '' if kind == ROUTED_GPU_KIND else GPU_PIN_REQUIRED


@dataclass(frozen=True)
class GpuCargoCommand:
    """A cargo judgment for a Hana GPU box: the subcommand and the words after it."""
    verb: str
    arguments: tuple[str, ...]
    gpu_test_mode: Literal['all', 'only', 'none'] = 'all'

    @property
    def standard_spot(self) -> bool:
        return self.verb != 'nextest' or self.gpu_test_mode == 'none'


def gpu_cargo_command(kind: str, command: tuple[str, ...]) -> GpuCargoCommand | HanaStepRefused:
    """Accept the cargo command for the requested Hana GPU step."""
    mode: Literal['all', 'only', 'none'] = 'all'
    if command[:1] == ('env',) and len(command) > 1 and command[1].startswith('HANA_GPU_TEST_MODE='):
        value = command[1].split('=', 1)[1]
        if value != 'only' and value != 'none':
            return HanaStepRefused('The Hana GPU test mode must be only or none')
        mode = value
        command = command[2:]
    if kind == 'final':
        kind = 'test' if command[1:3] == ('nextest', 'run') else 'check'
    verb = GPU_CARGO_KINDS.get(kind)
    if verb is None:
        return HanaStepRefused(GPU_COMMAND_REQUIRED)
    if mode != 'all' and verb != 'nextest':
        return HanaStepRefused('The Hana GPU test mode requires a nextest command')
    if any(Path(program).name == 'cargo' and word == 'mend' for program, word in zip(command[:3], command[1:4])):
        return HanaStepRefused(GPU_MEND_REFUSED)
    words = command[len(GPU_DOC_PREFIX):] if verb == 'doc' and command[:len(GPU_DOC_PREFIX)] == GPU_DOC_PREFIX else command
    subcommand = (verb, 'run') if verb == 'nextest' else (verb,)
    start = 1 + len(subcommand)
    if not words or Path(words[0]).name != 'cargo' or words[1:start] != subcommand:
        return HanaStepRefused(f'The Hana GPU box runs {kind} only as a direct cargo {" ".join(subcommand)} command')
    arguments = words[start:]
    try:
        if verb == 'nextest':
            _ = nextest_name_filters(arguments)
        else:
            refuse_gpu_command_overrides(arguments)
    except ValueError as error:
        return HanaStepRefused(str(error))
    return GpuCargoCommand(verb, arguments, mode)


def price_caps(text: str) -> dict[str, Decimal]:
    """Read the price cap for each instance type."""
    from scripts.lib import conf

    prices = cast(object, json.loads(text))
    if not isinstance(prices, dict):
        raise ValueError('Expected an object with text keys')
    maximums: dict[str, Decimal] = {}
    for name, value in cast(dict[str, object], prices).items():
        price = conf.decimal(str(value))
        if not 0 < price <= 10:
            raise ValueError('GPU trial prices must be greater than zero and at most 10 USD/hour')
        maximums[name] = price
    if not maximums:
        raise ValueError('The GPU trial needs at least one type')
    return maximums


def supports_hana_gpu_tests(size: str, vcpus: int) -> bool:
    return vcpus >= 8 and re.fullmatch(r'(?:g4dn|g5|g6|g6e)\.[1-9][0-9]*xlarge', size) is not None


def hana_spot_policy(settings: conf.ConfigRead, *, gpu_tests: bool) -> SpotPolicy:
    """Read the Hana lane that runs this step."""
    lane = 'hana-gpu.hana.gpu_tests' if gpu_tests else 'hana-gpu.hana'
    policy = lane_spot_policy(lane, settings)
    if gpu_tests:
        for size in policy.types:
            machine = machines.spec(size, settings)
            if (machine is None or machine.list_name != 'test_machines' or not supports_hana_gpu_tests(size, machine.vcpus)):
                raise ValueError(f'{size}: Hana GPU tests need a supported test machine with at least 8 vCPUs')
    return policy


@dataclass(frozen=True)
class LaneCapForAllTypes:
    """The configuration has no map of type caps, so the lane cap applies to all types."""


@dataclass(frozen=True)
class HanaLaneCaps:
    """The cap of a Hana lane and the real cap of each type that the lane can use."""
    lane: Decimal
    types: dict[str, Decimal]


def hana_type_caps(settings: conf.ConfigRead, *, gpu_tests: bool) -> dict[str, Decimal] | LaneCapForAllTypes:
    """Read the map of type caps for a Hana lane. A map with no type left permits no type."""
    from scripts.aws_target import ledger

    key = 'hana_gpu_spot_max_usd_per_hour' if gpu_tests else 'hana_cpu_spot_max_usd_per_hour'
    absent: dict[str, Decimal] | LaneCapForAllTypes = LaneCapForAllTypes()
    caps = settings.value(key, price_caps, default=absent, recover_invalid=False)
    if gpu_tests or isinstance(caps, LaneCapForAllTypes):
        return caps
    caps = {size: cap for size, cap in caps.items() if machines.spec(size, settings) is not None}
    for size in caps:
        if (ledger.spot_quota_class(size, settings) is not ledger.SpotQuotaClass.STANDARD
                or not ledger.gate_vcpus(size, settings)):
            raise ValueError('Unsupported Hana standard Spot type: ' + size)
    return caps


def hana_cpu_spot_caps(settings: conf.ConfigRead) -> dict[str, Decimal]:
    """Read the caps for Hana Standard Spot types."""
    caps = hana_type_caps(settings, gpu_tests=False)
    return {} if isinstance(caps, LaneCapForAllTypes) else caps


def hana_types_outside_map(settings: conf.ConfigRead) -> frozenset[str]:
    """Find the listed types, on or off, that the map of their Hana lane does not permit."""
    outside: set[str] = set()
    for gpu_tests in (False, True):
        caps = hana_type_caps(settings, gpu_tests=gpu_tests)
        if not isinstance(caps, LaneCapForAllTypes):
            kind = 'gpu' if gpu_tests else 'cpu'
            outside.update(name for name, machine in machines.read_lists(settings).items()
                           if machine.kind == kind and name not in caps)
    return frozenset(outside)


def hana_lane_caps(settings: conf.ConfigRead, *, gpu_tests: bool) -> HanaLaneCaps:
    """Apply the lower of the lane cap and the type cap to each type that the lane can use."""
    policy = hana_spot_policy(settings, gpu_tests=gpu_tests)
    caps = hana_type_caps(settings, gpu_tests=gpu_tests)
    if isinstance(caps, LaneCapForAllTypes):
        return HanaLaneCaps(policy.cap, dict.fromkeys(policy.types, policy.cap))
    return HanaLaneCaps(policy.cap, {size: min(policy.cap, caps[size]) for size in policy.types if size in caps})


def hana_spot_prices(settings: conf.ConfigRead, *, gpu_tests: bool) -> dict[str, Decimal]:
    """Give the real cap of each type that the Hana lane can use."""
    return hana_lane_caps(settings, gpu_tests=gpu_tests).types


def gpu_setup(transport: HanaGpuNextestTransport, *, standard_spot: bool = False,
              configuration: conf.ConfigRead | None = None
              ) -> tuple[str, ...] | HanaStepRefused:
    """Read the Hana GPU lane and the saved gate grants without calling AWS."""
    if reason := _gpu_lane_refusal(gpu_tests=not standard_spot):
        return HanaStepRefused(reason)
    return _gpu_granted_sizes(transport, standard_spot=standard_spot, configuration=configuration)


def open_setup(transport: HanaGpuNextestTransport) -> tuple[str, ...] | HanaStepRefused:
    """Read the setup of the Hana checks when the GPU test lane is closed, else the setup of the GPU tests."""
    from scripts.build_targets import target_config
    from scripts.lib import conf

    try:
        checks_only = isinstance(target_config.lane_limit(conf.read('build_targets'), 'hana-gpu', 'hana', gpu_tests=True,
                                                          required=True), target_config.ClosedLane)
    except conf.Unusable:
        checks_only = False  # gpu_setup returns the refusal that names this key
    return gpu_setup(transport, standard_spot=checks_only)


def _gpu_lane_refusal(*, gpu_tests: bool = False) -> str:
    from scripts.aws_target import key_refusal
    from scripts.build_targets import target_config
    from scripts.lib import conf

    if isinstance(key_refusal.read(target_config.ssh_target_state_directory('aws')), key_refusal.KeyRefused):
        return key_refusal.REFUSED_REASON
    registry = conf.read('build_targets')
    try:
        if isinstance(target_config.enabled_lane_limit(registry, 'hana-gpu', 'hana', required=True), target_config.ClosedLane):
            return GPU_SETUP_REQUIRED
        if gpu_tests and isinstance(target_config.lane_limit(registry, 'hana-gpu', 'hana', gpu_tests=True, required=True),
                                    target_config.ClosedLane):
            return GPU_SETUP_REQUIRED
    except conf.Unusable as error:
        return str(error)
    return ''


def _gpu_granted_sizes(transport: HanaGpuNextestTransport, *, standard_spot: bool,
                       configuration: conf.ConfigRead | None = None
                       ) -> tuple[str, ...] | HanaStepRefused:
    from scripts.build_targets.target_config import ssh_target_state_directory
    from scripts.mac_test import claim_state
    from scripts.lib import conf

    settings = conf.read(transport.settings) if configuration is None else configuration
    try:
        sizes = tuple(hana_spot_prices(settings, gpu_tests=not standard_spot))
        key = 'instance_types' if standard_spot else 'gpu_instance_types'
        record = claim_state.read_json_object(ssh_target_state_directory('aws') / 'gate-deployment.json')
        granted = record.get(key) if record else None
        if sizes and isinstance(granted, list) and all(size in granted for size in sizes):
            return sizes
    except (OSError, ValueError) as error:
        return HanaStepRefused(str(error))
    return HanaStepRefused(GPU_SETUP_REQUIRED)


def gpu_step(transport: HanaGpuNextestTransport, repository: str, package: str, kind: str,
             command: tuple[str, ...], *, configuration: conf.ConfigRead | None = None
             ) -> placement.AllowedHost | placement.FixedExclusion:
    """Check the command and the current GPU setup."""
    from scripts.build_queue import placement

    policy = fixed_gpu_step(transport, repository, package, kind, command, configuration=configuration)
    cargo = gpu_cargo_command(kind, command) if command else None
    gpu_tests = not cargo.standard_spot if isinstance(cargo, GpuCargoCommand) else kind in ('test', 'final')
    if isinstance(policy, placement.AllowedHost) and (reason := _gpu_lane_refusal(gpu_tests=gpu_tests)):
        return placement.FixedExclusion(reason)
    return policy


def fixed_gpu_step(transport: HanaGpuNextestTransport, repository: str, package: str, kind: str,
                   command: tuple[str, ...], *, configuration: conf.ConfigRead | None = None
                   ) -> placement.AllowedHost | placement.FixedExclusion:
    """Allow the configured repository and a supported verify command."""
    from scripts.build_queue import placement
    from scripts.lib import conf

    settings = conf.read(transport.settings) if configuration is None else configuration
    setup = _gpu_step_types(transport, repository, package, kind, command, settings)
    return placement.FixedExclusion(setup.reason) if isinstance(setup, HanaStepRefused) else placement.AllowedHost()


def _gpu_step_types(transport: HanaGpuNextestTransport, repository: str, package: str, kind: str,
                    command: tuple[str, ...], settings: conf.ConfigRead) -> tuple[str, ...] | HanaStepRefused:
    if repository != settings.text('hana_gpu_repository'):
        return HanaStepRefused('This target requires the Hana repository')
    if kind not in GPU_CARGO_KINDS and kind != 'final':
        return HanaStepRefused(f'{GPU_COMMAND_REQUIRED} for {package}' if package else GPU_COMMAND_REQUIRED)
    if gpu_local_lint(kind, command) is not None:
        standard_spot = True
    elif command:
        cargo = gpu_cargo_command(kind, command)
        if isinstance(cargo, HanaStepRefused):
            return cargo
        standard_spot = cargo.standard_spot
    else:
        standard_spot = kind not in ('test', 'final')
    return _gpu_granted_sizes(transport, standard_spot=standard_spot, configuration=settings)


def assigned_gpu_cost(trials: Sequence[str], *, completed: bool = False) -> str:
    """Read the cost of all bookings for one verify step at its end."""
    from decimal import Decimal
    import json
    import time
    from typing import cast

    from scripts.aws_target import ledger
    from scripts.aws_target.config import read_settings
    from scripts.build_targets import target_config
    from scripts.lib import conf
    from scripts.lib.display_text import display_field

    if not trials:
        return '0 USD, no box launched'
    try:
        book = ledger.CostLedger(target_config.ssh_target_state_directory('aws'))
        try:
            _ = book.path.lstat()
        except FileNotFoundError:
            bookings: list[ledger.GateReservation] = []
        else:
            bookings = [row for row in book.read_snapshot().gate_reservations
                        if row.placement_claim in trials or isinstance(row.trial, ledger.GateTrialBudget) and row.trial.trial_id in trials]
        booked_attempts = {row.attempt: row.state for row in bookings}
        launch_attempts: dict[str, str] = {}
        with cancellation.deferred_stops():
            for trial in trials:
                cancellation.check()
                folder = aws_config.gpu_trial_root() / trial
                launches = list((folder / 'boxes').glob('**/launch.json'))
                if (folder / 'launch.json').is_file():
                    launches.append(folder / 'launch.json')
                for launch in launches:
                    cancellation.check()
                    request = ledger.mapping(cast(object, json.loads(launch.with_name('request.json').read_text())))
                    attempt = ledger.text(request, 'attempt')
                    if attempt not in booked_attempts:
                        raise ValueError('missing ledger row for GPU attempt ' + attempt)
                    if isinstance(booked_attempts[attempt], ledger.GateAbsent):
                        continue
                    launch_attempts[attempt] = ''
                    if launch.parent == folder:
                        record = ledger.mapping(cast(object, json.loads(launch.read_text())))
                        launch_attempts[attempt] = ledger.text(ledger.mapping(record['arguments']), 'InstanceType')

        boxes = [replace(row, instance_type=launch_attempts[row.attempt])
                 if isinstance(row.state, ledger.GateLaunchPending) and launch_attempts.get(row.attempt) else row
                 for row in bookings if isinstance(row.state, (ledger.GateRunning, ledger.GateTerminated))
                 or (isinstance(row.state, ledger.GateLaunchPending) and row.attempt in launch_attempts)]
        if completed and not any(row.placement_claim == trials[-1] or isinstance(row.trial, ledger.GateTrialBudget) and row.trial.trial_id == trials[-1]
                                 for row in boxes):
            raise ValueError('missing ledger row for the completed GPU step')
        if not boxes:
            return '0 USD, no box launched'
        if any(not row.instance_type or not row.region for row in boxes):
            raise ValueError('the GPU booking has no instance type or region')
        now = int(time.time())
        minimum = read_settings(conf.path('aws_target')).box_minimum_seconds
        compute = ledger.gate_compute_intervals(ledger.LedgerEvidence(gate_reservations=boxes), now, minimum)
        usd = sum((interval.usd for interval in compute), Decimal(0))
        usd += sum((ledger.gate_allowance(row).usd for row in boxes), Decimal(0))
        seconds = sum(max(0, (row.state.at if isinstance(row.state, ledger.GateTerminated) else now) - row.at)
                      for row in boxes)
        locations = ', '.join(f'{row.instance_type} in {row.region}' for row in boxes)
        basis = 'estimate' if any(ledger.gate_is_open(row) for row in boxes) else 'final'
        return f'{usd:.4f} USD, {locations}, {seconds / 60:.1f} min box time ({basis})'
    except (OSError, ValueError, KeyError, ArithmeticError) as error:
        return f'unknown ({display_field(str(error))})'


def gpu_claim_pending(target: str, claim_id: str) -> bool:
    """Keep ownership while the matching claim remains on disk."""
    from scripts.mac_test import claim_state

    paths = claim_state.state_paths(target)
    if target != 'cargo-aws':
        return any(held.record['claim_id'] == claim_id for held in claim_state.read_claims(paths))
    with claim_state.locked(paths.lock):
        claims = gpu_trial_records.live_gpu_claims(paths)
    for held in claims:
        if held.record['claim_id'] == claim_id:
            if gpu_trial_records.gpu_claim_owner_ended(held.record):
                request_box_cleanup(target, claim_id)
            return True
    return False


def request_box_cleanup(target: str, trial: str) -> None:
    from scripts.aws_target import cargo_placement, gpu_size_trial

    unit = cargo_placement.controller_unit(trial) if target == 'cargo-aws' else gpu_size_trial.gpu_service_name(trial)
    gpu_trial_records.stop_active_controller(trial, unit)
    gpu_size_trial.request_assigned_gpu_cleanup(trial)


def gpu_claim_is_held(assignment: placement.PlacementAssignment, holder: placement.ClaimHolderIdentity) -> bool:
    """Read the exact claim again before its holder skips the memory line."""
    from scripts.mac_test import claim_state, mac_test

    destination = assignment.destination
    reference = placement.assigned_claim_reference(assignment)
    scope = destination.scope
    if not isinstance(scope, claim_state.RepositoryScope):
        return False
    identity = (reference.claim_id, assignment.episode, assignment.attempt, holder.pid, holder.start_time,
                claim_state.session_id(assignment.session), destination.host, scope.name, scope.key)
    try:
        path = mac_test.claim_path(claim_state.state_paths(destination.target), scope)
        with cancellation.deferred_stops():
            for claim_path in (path, path.with_name(f'{path.stem}.{reference.claim_id}.json')):
                cancellation.check()
                record = claim_state.read_run(claim_path)
                if (not isinstance(record, claim_state.NoRun) and 'remote_host' in record
                        and not record.get('cleanup_pending')
                        and (record['claim_id'], record['episode'], record['attempt'], record['pid'], record['proc_start'],
                             record['submitting_session'], record['remote_host'],
                             record.get('repo_name'), record.get('repo_key', '')) == identity):
                    return True
    except (OSError, ValueError):
        return False
    return False


def count_hana_gpu_test_claims(jobs: Iterable[str]) -> int:
    # An old final claim can be either step. Count it until it ends.
    return sum(job in ('Hana GPU test', 'Hana GPU final') for job in jobs)


HANA_GPU_TEST_LIMIT_WAIT = 'All Hana GPU test claims are in use'


def hana_claim_refusal(claim_jobs: Sequence[str], *, gpu_tests: bool) -> str:
    """Count every claim in the Hana lane and GPU tests in its test lane."""
    from scripts.build_targets import target_config
    from scripts.lib import conf

    registry = conf.read('build_targets')
    enabled = target_config.target_enabled(registry, 'hana-gpu')
    total_limit = target_config.lane_count(target_config.lane_limit(registry, 'hana-gpu', 'hana'))
    if not enabled or len(claim_jobs) >= total_limit:
        return placement.HANA_GPU_RUN_LIMIT_WAIT
    if gpu_tests:
        test_limit = target_config.lane_count(target_config.lane_limit(registry, 'hana-gpu', 'hana', gpu_tests=True))
        test_claims = count_hana_gpu_test_claims(claim_jobs)
        if test_claims >= test_limit:
            return HANA_GPU_TEST_LIMIT_WAIT
    return ''


@dataclass(frozen=True)
class HanaGpuLaneEvidence(placement.HanaGpuHostEvidence):
    """Retain the job of each provider claim for the lane count."""

    claim_jobs: tuple[tuple[str, str], ...] = ()


def read_gpu_evidence(transport: BoxTransport, key: placement.HostEvidenceKey,
                      request: HanaEvidenceRequest, *, configuration: conf.ConfigRead | None = None
                      ) -> placement.FreshHostEvidence:
    """Publish exact adopted claims and retain any unconfirmed GPU cleanup."""
    import time
    from scripts.aws_target.gate_pin import Pinned
    from scripts.build_hold.owning_session import NoOwningSession, OwningSession
    from scripts.build_queue import placement
    from scripts.buildlog import store
    from scripts.mac_test import claim_state, eligibility, mac_test

    destination = key.destination
    repo = eligibility.repository_identity(Path(request.constraints.repository))
    if isinstance(transport, CargoNextestTransport):
        from scripts.aws_target.cargo_placement import cargo_policy

        policy = cargo_policy(repo, key.command_kind if isinstance(key.command_kind, str) else '', key.command)
    else:
        kind = key.command_kind if isinstance(key.command_kind, str) else ''
        policy = gpu_step(transport, repo.key if isinstance(repo, eligibility.KnownRepository) else '',
                          key.package, kind, key.command, configuration=configuration)
        if not key.command:
            policy = placement.FixedExclusion(GPU_COMMAND_REQUIRED)
        selection = request.constraints.selection
        if not isinstance(selection, placement.PinnedHost):
            if reason := routed_gpu_refusal(kind):
                policy = placement.FixedExclusion(reason)
        elif selection.target != destination.target:
            policy = placement.FixedExclusion(GPU_PIN_REQUIRED)
    generation = gpu_command_generation(key.command)
    paths = claim_state.state_paths(destination.target)
    adopted: list[placement.AdoptedProviderClaim] = []
    cleanup: list[placement.RetainedCleanupClaim] = []
    claim_regions: list[tuple[str, Pinned]] = []
    reconcile_trials: set[str] = set()
    with claim_state.locked(paths.lock), cancellation.deferred_stops():
        claims = gpu_trial_records.live_gpu_claims(paths)
        for held in claims:
            cancellation.check()
            record = held.record
            cleanup_pending = record.get('cleanup_pending')
            reference = placement.ProviderClaimReference('ssh', destination.target, held.scope,
                record['claim_id'], record['episode'], record['attempt'])
            if region := record.get('gpu_region'):
                claim_regions.append((reference.claim_id, Pinned(region)))
            if cleanup_pending:
                label = 'Cargo' if isinstance(transport, CargoNextestTransport) else 'Hana GPU'
                cleanup.append(placement.RetainedCleanupClaim(reference, f'{label} cleanup is pending'))
                if gpu_trial_records.gpu_claim_owner_ended(record):
                    reconcile_trials.add(record['claim_id'])
            elif 'remote_host' in record:
                sid = record['submitting_session']
                adopted.append(placement.AdoptedProviderClaim(reference,
                    placement.ClaimHolderIdentity(store.host_name(), record['pid'], record['proc_start']),
                    OwningSession(sid) if sid else NoOwningSession(), record['remote_host'],
                    record.get('instance_generation', '')))
    for trial in reconcile_trials:
        request_box_cleanup(destination.target, trial)
    if isinstance(policy, placement.AllowedHost):
        from scripts.lib import process_lineage
        from scripts.lib.process_stat import PROC_ROOT

        owner = key.local_hold_owner
        lineage = (process_lineage.read_caller_lineage(PROC_ROOT, owner.pid, owner.start_time)
                   if isinstance(owner, placement.SubmittingOwner) and owner.host == store.host_name()
                   else process_lineage.UnavailableCallerLineage("the caller identity is unavailable"))
        if not isinstance(mac_test.blocking_claim_block(paths, request.constraints.session, lineage), mac_test.NoMacBlock):
            policy = placement.TemporaryExclusion('blocked')
        elif isinstance(transport, HanaGpuNextestTransport) and any(
                held.record.get('cleanup_pending') and not held.record.get('gpu_region') for held in claims):
            policy = placement.TemporaryExclusion('busy')
    if isinstance(transport, CargoNextestTransport):
        return placement.FreshHostEvidence(key, time.time(), generation, policy, tuple(adopted), tuple(cleanup))
    return HanaGpuLaneEvidence(key, time.time(), generation, policy, tuple(adopted), tuple(cleanup),
        claim_regions=tuple(claim_regions), claim_jobs=tuple((held.record['claim_id'], held.record['what']) for held in claims))


def gpu_command_generation(command: tuple[str, ...]) -> str:
    """Bind the adopted claim to the queued command."""
    import hashlib
    import json

    return hashlib.sha256(json.dumps(command).encode()).hexdigest()


def pinned_gpu_types(sizes: tuple[str, ...], pin: GatePin) -> tuple[str, ...]:
    """Keep the pinned box type alone; a pin outside the granted Hana GPU types is refused."""
    from scripts.aws_target.gate_pin import BOX_TYPE_FLAG, Pinned

    if not isinstance(pin.box_type, Pinned):
        return sizes
    if pin.box_type.value not in sizes:
        raise ValueError(f'{BOX_TYPE_FLAG} {pin.box_type.value} is not a granted Hana GPU type ({", ".join(sizes)})')
    return (pin.box_type.value,)


def gpu_request(kind: str, command: tuple[str, ...], sizes: tuple[str, ...], pin: GatePin,
                daily_limit: DailyLimitScope) -> gpu_size_trial.HanaGpuRequest:
    """Build the GPU box request: the nextest arguments of a test, else the cargo judgment."""
    from scripts.aws_target import gpu_size_trial

    cargo = gpu_cargo_command(kind, command)
    if isinstance(cargo, HanaStepRefused):
        raise ValueError(cargo.reason)
    step = (gpu_size_trial.NextestStep(cargo.gpu_test_mode) if cargo.verb == 'nextest'
            else gpu_size_trial.CargoStep(cargo.verb))
    return gpu_size_trial.HanaGpuRequest(cargo.arguments, sizes, pin.region, daily_limit, step)


def run_local_gpu_lint(repo: Path, lint: GpuLocalLint, check: Callable[[], None]) -> int:
    """Compile under the claim holder's reservation and keep the local hold checks."""
    import os
    import shlex
    from scripts.build_queue.placement import CargoFolder
    from scripts.build_queue.queue_place import QueuePlaceRefused, queue_place
    from scripts.lib import build_folders, cargo_target_config
    from scripts.production.gate import BuildHoldWait
    from scripts.production.gate_modules import GateRefused

    if not isinstance(build_folders.build_folder_form('natedev'), build_folders.PerUnitBuildFolders):
        raise ValueError('forms.build.natedev: the build folder form must be per-unit')
    worktree = Path.cwd()
    if not worktree.is_relative_to(repo.resolve()):
        worktree = repo
    environment = dict(os.environ)
    if lint.argv[1] == 'mend':
        environment['RUSTC_WRAPPER'] = ''
    else:
        for name in ('CARGO_MAKEFLAGS', 'MAKEFLAGS', 'MFLAGS'):
            _ = environment.pop(name, None)
    words = list(lint.argv)
    boundary = words.index('--') if '--' in words else len(words)
    options = words[:boundary]
    cwd = str(worktree)
    target = cargo_target_config.cargo_folder_settings(options, cwd, environment,
        policy=cargo_target_config.CargoConfigPolicy.CURRENT_STRICT).get('target-dir')
    if target is None:
        manifest = cargo_target_config.cargo_workspace_manifest(options, cwd,
            cargo_target_config.cargo_home_folder(cwd, environment))
        folder = (manifest.parent / 'target').resolve()
    else:
        folder = (target.base / target.value).resolve()
    environment['CARGO_TARGET_DIR'] = str(folder)
    hold = BuildHoldWait()

    def before_admission() -> None:
        hold.wait_until_free()
        check()

    try:
        with (cancellation.exit_on_signal(),
              queue_place(lint.argv, worktree, before_check=before_admission,
                          cargo_folder=CargoFolder(folder)) as place):
            before_admission()
            print(f'+ {shlex.join(lint.argv)}', flush=True)
            status = place.popen(lint.argv, cwd=worktree, env=environment).wait()
            return status if status >= 0 else 128 - status
    except QueuePlaceRefused as error:
        raise GateRefused(str(error)) from error


def run_gpu_assignment(assignment: placement.PlacementAssignment, repo: Path, package: str,
                       command: tuple[str, ...], result_file: Path, *, kind: str = 'test', pin: GatePin = NO_PIN,
                       daily_limit: DailyLimitScope = COUNTED_IN_DAILY_LIMIT) -> int:
    """Run the exact queued step and publish its caller-facing result."""
    from datetime import UTC, datetime
    import json
    import os
    import subprocess
    import sys
    import time

    from scripts.aws_target import gpu_size_trial
    from scripts.aws_target.gate_pin import BOX_TYPE_FLAG, Pinned
    from scripts.build_queue import admission_client, admission_protocol as wire, placement
    from scripts.build_targets import target_config
    from scripts.buildlog import store, treekey
    from scripts.copies import copies
    from scripts.lib import conf, process_start
    from scripts.lib.atomic_file import write_text_atomic
    from scripts.mac_test import claim_state, eligibility, mac_test
    from scripts.production.gate_modules import GateRefused

    started = time.monotonic()
    destination = assignment.destination
    label = 'Cargo' if destination.target == 'cargo-aws' else 'Hana GPU'
    identity = eligibility.repository_identity(repo)
    scope = destination.scope
    if (not is_box_target(destination.target) or destination.provider != 'ssh'
            or not isinstance(scope, claim_state.RepositoryScope)
            or not isinstance(identity, eligibility.KnownRepository) or scope.key != identity.key or scope.name != identity.name
            or not isinstance(assignment.source_key, execution_identity.SourceKeyKnown) or not command):
        raise ValueError(f'The assignment does not identify the {label} step')
    source_key = assignment.source_key.key
    target = target_config.configured_ssh_target(destination.target)
    transport = read_execution_transport(target)
    if not isinstance(transport, BoxTransport) or transport.host != destination.host:
        raise ValueError(f'The assigned target does not use the {label} transport')

    reference = placement.assigned_claim_reference(assignment)
    claim_id = reference.claim_id
    paths = claim_state.state_paths(target.name)
    path = mac_test.claim_path(paths, scope)
    pid = os.getpid()
    process = process_start.process_start(pid)
    if not isinstance(process, process_start.Started):
        raise ValueError(f'The {label} claim holder is unavailable')
    holder = placement.ClaimHolderIdentity(store.host_name(), pid, process.start)
    region_pin = pin.region.value if isinstance(pin.region, Pinned) else ''
    from scripts.aws_target import cargo_placement

    cargo_box = isinstance(transport, CargoNextestTransport)
    cargo = gpu_cargo_command(kind, command) if not cargo_box else None
    gpu_tests = isinstance(cargo, GpuCargoCommand) and not cargo.standard_spot
    claim_kind = ('test' if gpu_tests else 'standard Spot test'
                  if isinstance(cargo, GpuCargoCommand) and cargo.verb == 'nextest'
                  else 'check' if kind == 'final' else kind)
    record: claim_state.RemoteJobClaim = {
        'claim_id': claim_id, 'episode': assignment.episode, 'attempt': assignment.attempt,
        'submitting_session': claim_state.session_id(assignment.session), 'pid': holder.pid,
        'proc_start': holder.start_time, 'what': f'{label} {claim_kind}', 'worktree': str(repo),
        'since': datetime.now(UTC).isoformat(), 'repo_name': scope.name, 'repo_key': scope.key,
        'slot': 1, 'remote_host': transport.host, 'instance_generation': gpu_command_generation(command),
        'gpu_region': region_pin, 'gpu_region_pin': region_pin,
    }

    def check_step() -> tuple[str, ...]:
        if isinstance(transport, CargoNextestTransport):
            policy = cargo_placement.cargo_policy(identity, kind, command)
            if isinstance(policy, placement.FixedExclusion):
                raise ValueError(policy.reason)
            if pin != NO_PIN or daily_limit != COUNTED_IN_DAILY_LIMIT:
                raise ValueError('Cargo requires the normal price and daily limit')
            if not isinstance(mac_test.blocking_claim_block(paths, assignment.session, claim_state.local_lineage(pid)), mac_test.NoMacBlock):
                raise ValueError('The Cargo target is held')
            return ()
        settings = conf.read(transport.settings)
        if refusal := pin.off_box_refusal(settings):
            raise ValueError(refusal)
        setup = _gpu_step_types(transport, identity.key, package, kind, command, settings)
        if isinstance(setup, HanaStepRefused):
            raise ValueError(setup.reason)
        if reason := _gpu_lane_refusal(gpu_tests=gpu_tests):
            raise ValueError(reason)
        if not isinstance(mac_test.blocking_claim_block(paths, assignment.session, claim_state.local_lineage(pid)), mac_test.NoMacBlock):
            raise ValueError(f'The {label} target is held')
        return setup

    def check_claim() -> None:
        with claim_state.locked(paths.lock):
            _ = check_step()
            current = claim_state.read_run(path)
            if isinstance(current, claim_state.NoRun) or current != record:
                raise ValueError(f'The assigned {label} claim changed')

    lint = gpu_local_lint(kind, command)
    result: gpu_size_trial.HanaGpuNextestResult | HanaStepRefused | int
    claimed = False
    source_changed = False
    try:
        if isinstance(pin.box_type, Pinned) and 'final' in (kind, os.environ.get('BUILDLOG_VERIFY_VERB')):
            raise ValueError(f'Hana final cannot use {BOX_TYPE_FLAG} because it runs two steps')
        sizes = pinned_gpu_types(check_step(), pin)
        if treekey.tree_key(str(repo)) != source_key:
            source_changed = True
            raise ValueError('The caller source changed before capture')
        with claim_state.locked(paths.lock):
            claims = gpu_trial_records.live_gpu_claims(paths)
            if any(held.record['claim_id'] == claim_id for held in claims):
                raise ValueError(f'This {label} claim already exists')
            if cargo_box:
                if len(claims) >= cargo_placement.cargo_slots(conf.read('build_targets')):
                    raise ValueError('The Cargo lane is full')
            elif refusal := hana_claim_refusal(tuple(held.record['what'] for held in claims), gpu_tests=gpu_tests):
                raise ValueError(refusal)
            if record['gpu_region'] and record['gpu_region'] in gpu_size_trial.full_gpu_regions(claims, claim_id):
                raise ValueError(f"The Hana GPU region {record['gpu_region']} is busy")
            if any('gpu_region' not in held.record for held in claims):
                raise ValueError(f'An earlier {label} claim has no saved region')
            if any(held.path == path for held in claims):
                path = path.with_name(f'{path.stem}.{claim_id}.json')
            write_text_atomic(path, json.dumps(record) + '\n')
            claimed = True
        deadline = time.monotonic() + conf.read(transport.settings).number('api_timeout_s')
        consume = wire.ConsumePermission(admission_client.request_id(), assignment, reference, holder)
        permission = admission_client.consume_permission(consume)
        with cancellation.deferred_stops():
            while (isinstance(permission, wire.DispatchStatus)
                    and isinstance(permission.permission, placement.PermissionAvailable)
                    and permission.reason in ('adoption evidence is unavailable or stale', 'the exact claim is not adopted',
                        'claim holder is not a live coordinator descendant')
                    and time.monotonic() < deadline):
                cancellation.check()
                time.sleep(0.25)
                permission = admission_client.consume_permission(consume)
        if not isinstance(permission, wire.FirstAuthorization):
            raise ValueError(f'The queue did not authorize the {label} step')
        if lint is not None:
            def check_lint_source() -> None:
                nonlocal source_changed
                check_claim()
                if treekey.tree_key(str(repo)) != source_key:
                    source_changed = True
                    raise ValueError('The caller source changed before local lint')

            result = run_local_gpu_lint(repo, lint, check_lint_source)
        else:
            request = None if cargo_box else gpu_request(kind, command, sizes, pin, daily_limit)
            environment: dict[str, str] = {}
            if request is None or isinstance(request.step, gpu_size_trial.NextestStep):
                names = os.environ.get('VERIFY_TEST_ENV_NAMES', '').split()
                environment = gpu_size_trial.read_test_environment({name: os.environ.get(name) for name in names})
                if request is not None:
                    request = replace(request, test_environment=tuple(environment.items()))
            commit = copies.capture_source(repo)
            if treekey.tree_key(str(repo)) != source_key:
                source_changed = True
                raise ValueError('The caller source changed during capture')
            if request is None:
                check_claim()
                result = cargo_placement.run(repo, commit, command[3:], environment, claim_id, permission.sidecar)
            else:
                sidecar = Path(permission.sidecar) if permission.sidecar else gpu_size_trial.NO_GPU_PROGRESS_SIDECAR
                result = gpu_size_trial.run_nextest(repo, commit, request,
                    launch=gpu_size_trial.AssignedHanaGpuLaunch(reference.claim_id, check_claim, sidecar))
    except (OSError, ValueError, KeyError, wire.AdmissionUnavailable, subprocess.SubprocessError, copies.CopyError,
            GateRefused) as error:
        source_changed |= isinstance(error, copies.PreparationError) and str(error).startswith('SourceChanged:')
        result = HanaStepRefused(str(error))
    finally:
        service_started = False
        settled = not claimed
        cleanup_confirmed = False
        claim_release_error: Exception | None = None
        if claimed:
            # Keep the assignment pending if the exact claim cannot be read or released.
            service_started = True
            try:
                with claim_state.locked(paths.lock):
                    current = claim_state.read_run(path)
                    if not isinstance(current, claim_state.NoRun) and 'gpu_region' in current:
                        record['gpu_region'] = current['gpu_region']
                    service_started = current != record
                    cleanup_confirmed = (current == dict(record, cleanup_pending=True)
                                         and gpu_trial_records.assigned_gpu_cleanup_confirmed(claim_id))
                    release_allowed = current == record or cleanup_confirmed
                    if release_allowed:
                        path.unlink()
                settled = release_allowed
            except Exception as error:
                claim_release_error = error
    pending_reason = f'The {label} claim release remains pending'
    if claim_release_error is not None:
        pending_reason += f': {type(claim_release_error).__name__}: {claim_release_error}'
    dispatch = (placement.DispatchPathSettled() if settled else
                placement.DispatchPathPending(pending_reason))
    if isinstance(result, HanaStepRefused):
        print(f'{label} infrastructure failure: ' + result.reason, file=sys.stderr)
        evidence: execution_identity.ExecutionEvidence
        outcome: placement.AttemptOutcome
        detail = ' '.join(result.reason.splitlines()) or f'The {label} step was refused'
        reason = detail
        word, status = 'declined', gpu_size_trial.NEXTEST_INFRASTRUCTURE_EXIT
        if service_started:
            evidence = execution_identity.ExecutionEvidenceUnavailable(result.reason, time.time())
            outcome = (placement.AttemptDeclined(result.reason)
                       if settled or result.reason.startswith(gpu_size_trial.SPOT_RECLAIMED_PREFIX)
                       else placement.AttemptOutcomeUnavailable(result.reason))
            if not settled and claim_release_error is None:
                dispatch = placement.DispatchPathPending(result.reason)
        else:
            evidence = execution_identity.ExecutionNotStarted()
            if source_changed:
                outcome = placement.PrelaunchRefused(result.reason)
                reason = 'source_changed'
            elif cargo_box:
                outcome = placement.PrelaunchRefused(detail)
            elif detail in (placement.HANA_GPU_RUN_LIMIT_WAIT, HANA_GPU_TEST_LIMIT_WAIT):
                # The queue uses busy to retry when the test lane is full.
                refusal = 'busy' if detail == HANA_GPU_TEST_LIMIT_WAIT else detail
                outcome = placement.PrelaunchRefused(refusal)
                reason = 'busy'
                status = 75
            else:
                outcome = execution_identity.HanaCommandAdmissionRefused(detail)
                word, status = 'hana_command_admission_refused', 75
        write_text_atomic(result_file, f'outcome={word}\nreason={reason}\n')
        report = wire.ExecutionReport(admission_client.request_id(), assignment, reference,
            evidence, outcome, dispatch)
    else:
        if isinstance(result, int):
            status = result
            evidence = (execution_identity.ExecutionEvidenceUnavailable('The Cargo step ended', time.time())
                        if cargo_box else execution_identity.ExecutionNotStarted())
        else:
            print(result.stdout, end='', flush=True)
            print(result.stderr, end='', file=sys.stderr, flush=True)
            status = result.exit_code
            evidence_message = ('The GPU box has terminated' if cleanup_confirmed else
                                'The GPU command ended; the end of the machine is not yet confirmed')
            evidence = execution_identity.ExecutionEvidenceUnavailable(evidence_message, time.time())
        word = 'passed' if status == 0 else 'failed'
        write_text_atomic(result_file, f'outcome={word}\nseconds={time.monotonic() - started:.3f}\n')
        report = wire.ExecutionReport(admission_client.request_id(), assignment, reference,
            evidence, placement.AttemptCompleted(status), dispatch)
    try:
        response = admission_client.report_execution(report)
        if response.assignment != assignment or (settled and isinstance(report.outcome, placement.AttemptCompleted)
                and response.state != placement.ClosedAssignment('completed')):
            raise wire.AdmissionUnavailable(f'The queue did not confirm the {label} result')
    except (OSError, wire.AdmissionUnavailable) as error:
        print(f'{label} queue report failed: ' + str(error), file=sys.stderr)
    return status
