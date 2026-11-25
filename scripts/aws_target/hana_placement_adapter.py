"""Implement Hana placement behind the guest-safe boundary types."""
from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
import re
from typing import TYPE_CHECKING

from scripts.build_targets.execution_transport import HanaGpuNextestTransport

from scripts.aws_target.hana_placement import (
    ExecutionTransport, HanaControlTransport, HanaHostGeneration,
    DisabledHanaRoute, EnabledHanaRoute, HanaRouteSettings, HanaCheck, HanaClippyJudgment,
    HanaStepRefused, HanaStepPolicy, HanaUnprovisioned,
    HanaLifecycleUnavailable, HanaClaimResult, HanaClaimPending, HanaClaimAdopted,
    HanaClaimRefused, HanaClaimRetained, HanaClaimResourcesHeld, HanaClaimRelease, HanaClaimReleased,
    HanaClaimReleaseRefused, generation_text,
)
from scripts.build_queue import execution_identity
if TYPE_CHECKING:
    from collections.abc import Callable, Iterable
    from scripts.aws_target import hana_box as box
    from scripts.aws_target.hana_execution import HanaSettlement
    from scripts.aws_target.hana_placement import HanaEvidenceRequest
    from scripts.build_queue import admission_records as records, placement
    from scripts.build_targets.target_config import SshTarget
    from scripts.lib import conf
    from scripts.mac_test import claim_state
    from scripts.build_queue.placement import SubmittingSession

def read_execution_transport(target: SshTarget) -> ExecutionTransport:
    """Select the configured transport before reading SSH settings."""
    from scripts.build_targets import target_config

    return target_config.read_execution_transport(target)

def read_settings(configuration: conf.ConfigRead) -> HanaRouteSettings:
    """Read the workload without reading credentials or deployment records."""
    from scripts.aws_target.config import AwsOn, aws_switch
    from scripts.buildlog.repository import remote_identity
    from scripts.lib import conf

    def repository_key(value: str) -> str:
        if value != remote_identity(value, str(configuration.source.parent)):
            raise ValueError('expected a normalized repository identity')
        return value

    def permitted_kinds(value: str) -> tuple[placement.CommandKind, ...]:
        from typing import cast

        kinds = tuple(part.strip() for part in value.split(','))
        if len(set(kinds)) != len(kinds) or any(kind not in ('check', 'lint') for kind in kinds):
            raise ValueError('Hana permits only check and lint judgments')
        return cast('tuple[placement.CommandKind, ...]', kinds)

    if not isinstance(aws_switch(configuration), AwsOn):
        return DisabledHanaRoute()
    key = configuration.value('repository_identity', repository_key)
    kinds = configuration.value('kinds', permitted_kinds)
    def single_step(value: str) -> int:
        if conf.positive_whole(value) != 1:
            raise ValueError('Hana requires one step')
        return 1

    maximum = configuration.value('max_steps', single_step)
    floor = configuration.value('free_floor_gib', conf.positive_whole)
    return EnabledHanaRoute(key, kinds, maximum, floor)


def classify_command(step: str, kind: str, command: tuple[str, ...]) -> HanaStepPolicy:
    """Permit direct Cargo judgments without repair or command wrappers."""
    if step not in ('check', 'clippy', 'lint') or kind not in ('check', 'lint'):
        return HanaStepRefused('Hana permits only check and clippy judgments')
    if len(command) < 2 or Path(command[0]).name != 'cargo':
        return HanaStepRefused('Hana requires a direct Cargo judgment')
    arguments = command[1:]
    if arguments[0].startswith('+'):
        arguments = arguments[1:]
    verb = 'check' if kind == 'check' else 'clippy'
    if not arguments or arguments[0] != verb:
        return HanaStepRefused('The Cargo command differs from the judgment kind')
    forbidden = ('--fix', '--allow-dirty', '--allow-staged', '--broken-code', '--manifest-path', '--config', '--target-dir')
    if any(arg == flag or arg.startswith(flag + '=') for arg in arguments for flag in forbidden):
        return HanaStepRefused('Hana refuses repair flags and command path overrides')
    if verb == 'check' and step != 'check' or verb == 'clippy' and step not in ('clippy', 'lint'):
        return HanaStepRefused('The recorded step differs from the Cargo judgment')
    return HanaCheck(command, step) if verb == 'check' else HanaClippyJudgment(command, step)


def classify_step(profile: records.StepProfile | records.ProgramProfile,
                  constraints: placement.PlacementConstraints) -> HanaStepPolicy:
    kind = constraints.command_kind
    return classify_command(profile.step, kind if isinstance(kind, str) else '', constraints.command)


def controller_for(transport: HanaControlTransport, *, read_only: bool = False) -> box.HanaController:
    """Use the existing account directory and lifecycle controller."""
    from scripts.aws_target import hana_box as box
    from scripts.build_targets import target_config
    from scripts.lib import conf

    directory = target_config.ssh_target_state_directory('aws')
    if read_only:
        provider: box.HanaProvider = box.ProviderNotInstalled()
    else:
        from scripts.aws_target.hana_provider import AwsHanaProvider
        provider = AwsHanaProvider.from_settings(conf.path('aws_target'), directory, transport.settings)
    return box.HanaController(directory, conf.path('aws_target'), transport.settings, provider)


def validate_assignment(assignment: placement.PlacementAssignment, holder: placement.ClaimHolderIdentity
                        ) -> HanaControlTransport | HanaClaimRefused:
    """Check the configured destination, scope, source, and live local holder."""
    from scripts.build_targets import target_config
    from scripts.lib import conf, process_start
    from scripts.mac_test import claim_state
    from scripts.buildlog import store

    destination = assignment.destination
    target = target_config.configured_ssh_target(destination.target)
    transport = read_execution_transport(target)
    if not isinstance(transport, HanaControlTransport):
        return HanaClaimRefused('The assigned target does not use Hana control')
    settings = read_settings(conf.read(transport.settings))
    if isinstance(settings, DisabledHanaRoute):
        return HanaClaimRefused('Hana is disabled')
    if (destination.provider != 'ssh' or destination.host != transport.host or destination.slot != 1
            or not isinstance(destination.scope, claim_state.RepositoryScope)
            or destination.scope.key != settings.repository_key
            or not isinstance(assignment.source_key, execution_identity.SourceKeyKnown)
            or not assignment.source_key.key or not assignment.episode or not assignment.attempt):
        return HanaClaimRefused('The assignment differs from the configured Hana scope')
    if (holder.host != store.host_name() or holder.pid <= 0
            or process_start.process_start(holder.pid) != process_start.Started(holder.start_time)):
        return HanaClaimRefused('The local claim holder is not current')
    return transport


def claim_assigned(assignment: placement.PlacementAssignment, holder: placement.ClaimHolderIdentity,
                   controller: box.HanaController, *, worktree: str = '') -> HanaClaimResult:
    """Commit or inspect only the claim for this exact assignment."""
    from datetime import UTC, datetime
    import json
    from scripts.aws_target import hana_box as box
    from scripts.aws_target.hana_execution import execution_command_settled
    from scripts.build_queue import placement
    from scripts.lib.atomic_file import write_text_atomic
    from scripts.lib import conf
    from scripts.mac_test import claim_state, mac_test

    transport = validate_assignment(assignment, holder)
    if isinstance(transport, HanaClaimRefused):
        return transport
    if controller.workload_path.resolve() != transport.settings.resolve():
        return HanaClaimRefused('The lifecycle controller differs from the assigned workload')
    destination = assignment.destination
    execution = execution_identity.assigned_claim_id(assignment.episode, assignment.attempt)
    reference = placement.ProviderClaimReference('ssh', destination.target, destination.scope,
        execution, assignment.episode, assignment.attempt)
    paths = claim_state.state_paths(destination.target)
    with claim_state.locked(paths.lock):
        held = claim_state.read_claims(paths)
        for old in held:
            previous = old.record
            if (old.scope != destination.scope or previous['claim_id'] != execution
                    or previous['episode'] != assignment.episode or previous['attempt'] != assignment.attempt
                    or previous['pid'] != holder.pid or previous['proc_start'] != holder.start_time
                    or previous['submitting_session'] != claim_state.session_id(assignment.session)):
                return HanaClaimRefused(box.HANA_CLAIM_BUSY)
        if execution_command_settled(controller.directory, execution):
            return HanaClaimRefused('The Hana attempt already has a settled command path')
        if held:
            # An existing target claim never creates another demand start for this assignment.
            status = controller.claim_status(execution)
            result = box.ClaimCommitted(status.claim) if isinstance(status, box.ClaimWaiting) else status
        else:
            result = controller.request(execution, assigned=True)
        if isinstance(result, box.HanaResourcesHeld):
            return HanaClaimResourcesHeld()
        if isinstance(result, box.ClaimRefused):
            return HanaClaimRefused(result.reason)
        snapshot = controller.inspect()
        if isinstance(snapshot, (HanaUnprovisioned, HanaLifecycleUnavailable, box.HanaResourcesHeld)):
            return HanaClaimRetained(reference, 'The Hana lifecycle evidence is unavailable')
        generation = (HanaHostGeneration(snapshot.deployment.deployment, snapshot.boot.start_token, snapshot.boot.boot_id)
            if isinstance(snapshot.boot, box.VerifiedBoot) else HanaHostGeneration(snapshot.deployment.deployment, '', ''))
        record: claim_state.RemoteJobClaim = {
            'claim_id': execution, 'episode': assignment.episode, 'attempt': assignment.attempt,
            'submitting_session': claim_state.session_id(assignment.session), 'pid': holder.pid,
            'proc_start': holder.start_time, 'what': 'Hana judgment', 'worktree': worktree,
            'since': datetime.fromtimestamp(result.claim.requested_at, UTC).isoformat(),
            'repo_name': destination.scope.name if isinstance(destination.scope, claim_state.RepositoryScope) else '',
            'repo_key': destination.scope.key if isinstance(destination.scope, claim_state.RepositoryScope) else '',
            'slot': 1, 'remote_host': transport.host,
        }
        path = held[0].path if held else mac_test.claim_path(paths, destination.scope)
        if generation.boot_id:
            record['instance_generation'] = generation_text(generation)
        if not (snapshot.state == box.Lifecycle.READY and result.claim.active and generation.boot_id
                and isinstance(snapshot.permit, box.DeliveredPermit) and snapshot.permit.execution == execution
                and snapshot.permit.expires > int(controller.clock())):
            record['cleanup_pending'] = True
            write_text_atomic(path, json.dumps(record) + '\n')
            deadline = result.claim.requested_at + conf.read(transport.settings).whole('start_timeout_seconds')
            return HanaClaimPending(reference, result.claim, deadline)
        write_text_atomic(path, json.dumps(record) + '\n')
        adopted = placement.AdoptedProviderClaim(reference, holder, assignment.session, transport.host, generation_text(generation))
        return HanaClaimAdopted(placement.ReservedHost(assignment, adopted), generation)


def read_assigned_adoption(assignment: placement.PlacementAssignment, holder: placement.ClaimHolderIdentity,
                           transport: HanaControlTransport) -> placement.AdoptedProviderClaim | HanaClaimRefused:
    """Read the exact target claim and lifecycle row without locks or provider calls."""
    from scripts.aws_target import hana_box as box
    from scripts.build_queue import placement
    from scripts.mac_test import claim_state, mac_test

    destination = assignment.destination
    scope = destination.scope
    reference = placement.assigned_claim_reference(assignment)
    if destination.host != transport.host or not isinstance(scope, claim_state.RepositoryScope):
        return HanaClaimRefused('adoption evidence is stale: the configured Hana destination differs')
    try:
        path = mac_test.claim_path(claim_state.state_paths(destination.target), scope)
        record = claim_state.read_run(path)
        if isinstance(record, claim_state.NoRun):
            record = claim_state.read_run(path.with_name(f'{path.stem}.slot-1.json'))
        if isinstance(record, claim_state.NoRun):
            return HanaClaimRefused('adoption evidence is unavailable: the Hana claim record is missing')
        controller = controller_for(transport, read_only=True)
        snapshot = controller.read_saved_lifecycle()
    except (OSError, ValueError, KeyError, TypeError) as error:
        return HanaClaimRefused(f'adoption evidence is unavailable: {error}')
    if isinstance(snapshot, HanaUnprovisioned):
        return HanaClaimRefused('adoption evidence is unavailable: the Hana lifecycle row is missing')
    if (record['claim_id'] != reference.claim_id or record['episode'] != reference.episode
            or record['attempt'] != reference.attempt or record.get('repo_name') != scope.name
            or record.get('repo_key') != scope.key
            or record['pid'] != holder.pid or record['proc_start'] != holder.start_time
            or record['submitting_session'] != claim_state.session_id(assignment.session)
            or record.get('remote_host') != destination.host or record.get('cleanup_pending')):
        return HanaClaimRefused('the exact claim is not adopted')
    if (snapshot.state != box.Lifecycle.READY or not isinstance(snapshot.boot, box.VerifiedBoot)
            or not any(claim.active and claim.execution == reference.claim_id for claim in snapshot.claims)
            or not isinstance(snapshot.permit, box.DeliveredPermit)
            or snapshot.permit.execution != reference.claim_id or snapshot.permit.expires <= controller.clock()):
        return HanaClaimRefused('adoption evidence is stale: the Hana lifecycle has no active permit for this claim')
    generation = generation_text(HanaHostGeneration(snapshot.deployment.deployment,
        snapshot.boot.start_token, snapshot.boot.boot_id))
    if record.get('instance_generation') != generation:
        return HanaClaimRefused('adoption evidence is stale: the Hana claim belongs to a different boot')
    return placement.AdoptedProviderClaim(reference, holder, assignment.session, destination.host, generation)


def release_assigned(assignment: placement.PlacementAssignment, holder: placement.ClaimHolderIdentity,
                     controller: box.HanaController) -> HanaClaimRelease:
    """Release the exact target claim after durable execution and lifecycle settlement."""
    from scripts.aws_target.hana_execution import execution_command_settled
    from scripts.build_targets import target_config
    from scripts.mac_test import claim_state

    destination = assignment.destination
    execution = execution_identity.assigned_claim_id(assignment.episode, assignment.attempt)
    if not execution_command_settled(controller.directory, execution):
        return HanaClaimReleaseRefused('The Hana command settlement is unconfirmed')
    target = target_config.configured_ssh_target(destination.target)
    transport = read_execution_transport(target)
    if (not isinstance(transport, HanaControlTransport) or destination.host != transport.host
            or transport.settings.resolve() != controller.workload_path.resolve()):
        return HanaClaimReleaseRefused('The assigned Hana transport differs from the lifecycle controller')
    paths = claim_state.state_paths(destination.target)
    with claim_state.locked(paths.lock):
        held = claim_state.read_claims(paths)
        matching = tuple(claim for claim in held if claim.record['claim_id'] == execution
            and _matches_assigned_claim(claim, assignment, holder))
        if held and not matching and any(claim.record['claim_id'] == execution for claim in held):
            return HanaClaimReleaseRefused('The local Hana claim differs from the assignment or holder')
        return _release_claims(controller, execution, matching)


def _matches_assigned_claim(claim: claim_state.HeldClaim, assignment: placement.PlacementAssignment,
                           holder: placement.ClaimHolderIdentity) -> bool:
    from scripts.mac_test import claim_state

    record = claim.record
    return (claim.scope == assignment.destination.scope and record['episode'] == assignment.episode
            and record['attempt'] == assignment.attempt and record['pid'] == holder.pid
            and record['proc_start'] == holder.start_time
            and record['submitting_session'] == claim_state.session_id(assignment.session))


def _holder_ended(pid: int, start_time: str) -> bool:
    from scripts.lib import process_start

    owner = process_start.process_start(pid)
    return (isinstance(owner, (process_start.Gone, process_start.Zombie))
            or isinstance(owner, process_start.Started) and owner.start != start_time)


def recover_assigned_execution(assignment: placement.PlacementAssignment, holder: placement.ClaimHolderIdentity,
                               controller: box.HanaController) -> HanaSettlement:
    """Settle a dead local holder's exact dispatch without contacting the guest."""
    from functools import partial
    from scripts.aws_target import hana_box as box
    from scripts.aws_target.hana_execution import HanaSettlementPending, replay_execution_settlement
    from scripts.build_queue import placement
    from scripts.buildlog import store
    from scripts.mac_test import claim_state

    if holder.host != store.host_name() or not _holder_ended(holder.pid, holder.start_time):
        return HanaSettlementPending('The Hana claim holder has not ended')
    reference = placement.assigned_claim_reference(assignment)
    paths = claim_state.state_paths(reference.target)
    with claim_state.locked(paths.lock):
        claims = tuple(claim for claim in claim_state.read_claims(paths) if claim.record['claim_id'] == reference.claim_id)
        if claims:
            claim = claims[0]
            if (len(claims) != 1 or not _matches_assigned_claim(claim, assignment, holder)
                    or claim.record.get('remote_host') != assignment.destination.host):
                return HanaSettlementPending('The Hana claim differs from the assignment or holder')
            generation: str | placement.NoProviderClaim = claim.record.get('instance_generation', '')
            release: Callable[[], HanaClaimRelease] = partial(release_assigned, assignment, holder, controller)
        else:
            snapshot = controller.inspect_for_settlement()
            if (not isinstance(snapshot, box.HanaLifecycleEvidence)
                    or any(claim.execution == reference.claim_id for claim in snapshot.claims)
                    or isinstance(snapshot.operation, box.PendingOperation) and snapshot.operation.execution == reference.claim_id):
                return HanaSettlementPending('The Hana lifecycle claim remains unresolved')
            generation = placement.NoProviderClaim()
            release = HanaClaimReleased
    return replay_execution_settlement(controller.directory, assignment, retained_generation=generation,
        release_claim=release)


def _release_claims(controller: box.HanaController, execution: str, matching: tuple[claim_state.HeldClaim, ...],
                    *, detached_only: bool = False) -> HanaClaimRelease:
    from scripts.aws_target import hana_box as box

    snapshot = controller.inspect_for_settlement()
    if isinstance(snapshot, HanaUnprovisioned):
        return HanaClaimReleaseRefused('No Hana deployment is available for release')
    if isinstance(snapshot, HanaLifecycleUnavailable):
        return HanaClaimReleaseRefused(f'The Hana lifecycle evidence is unavailable ({snapshot.reason})')
    current = any(claim.execution == execution for claim in snapshot.claims)
    pending = isinstance(snapshot.operation, box.PendingOperation) and snapshot.operation.execution == execution
    if detached_only:
        if current:
            return HanaClaimReleaseRefused('Hana still holds the lifecycle claim')
        if pending or snapshot.state in (box.Lifecycle.STARTING, box.Lifecycle.STOPPING):
            return box.lifecycle_release_block(snapshot.state, snapshot.operation)
    elif not matching and not current:
        return box.lifecycle_release_block(snapshot.state, snapshot.operation) if pending else HanaClaimReleased()
    elif snapshot.claims:
        if len(snapshot.claims) != 1 or not current:
            return HanaClaimReleaseRefused('The Hana lifecycle claim differs from the assignment')
        released = controller.release(execution)
        if isinstance(released, HanaClaimReleaseRefused):
            return released
    else:
        blocked = box.lifecycle_release_block(snapshot.state, snapshot.operation)
        if isinstance(blocked, HanaClaimReleaseRefused):
            return blocked
    for claim in matching:
        claim.path.unlink(missing_ok=True)
    return HanaClaimReleased()


def fixed_policy(transport: HanaControlTransport, repository: str, kind: str) -> HanaStepRefused | EnabledHanaRoute:
    """Apply configuration and repository capabilities without lifecycle reads."""
    from scripts.lib import conf
    return configured_route(conf.read(transport.settings), repository, kind)


def configured_route(configuration: conf.ConfigRead, repository: str, kind: str) -> HanaStepRefused | EnabledHanaRoute:
    from scripts.mac_test import eligibility

    settings = read_settings(configuration)
    if isinstance(settings, DisabledHanaRoute):
        return HanaStepRefused('off')
    identity = eligibility.repository_identity(Path(repository))
    return check_hana_route(settings, identity.key if isinstance(identity, eligibility.KnownRepository) else '', kind)


def check_hana_route(route: EnabledHanaRoute, repository_key: str, kind: str) -> HanaStepRefused | EnabledHanaRoute:
    if not repository_key or repository_key != route.repository_key:
        return HanaStepRefused('repo')
    if kind not in route.kinds:
        return HanaStepRefused('command')
    return route


@dataclass(frozen=True)
class HanaReadFailure:
    reason: str
    observed_at: float


@dataclass(frozen=True)
class HanaHeldCapacity:
    block: claim_state.MacBlockState


@dataclass(frozen=True)
class HanaStartPreviewNeeded:
    pass


@dataclass(frozen=True)
class HanaPreviewError:
    error: OSError | ValueError


@dataclass(frozen=True)
class HanaCapacity:
    observed_at: int
    generation: str
    block: claim_state.MacBlockState
    image_current: bool
    claim_episodes: frozenset[str]
    launch: placement.AllowedHost | placement.TemporaryExclusion | HanaStartPreviewNeeded | HanaPreviewError
    adopted: tuple[placement.AdoptedProviderClaim, ...]
    cleanup: tuple[placement.RetainedCleanupClaim, ...]
    executions: tuple[tuple[placement.ProviderClaimReference, execution_identity.ExecutionEvidence], ...]
    holder: placement.ResourceHolder
    diagnostic: placement.BusyProviderDiagnostic | placement.NoProviderDiagnostic


@dataclass(frozen=True)
class HanaTargetReading:
    route: EnabledHanaRoute
    started_at: float
    capacity: (HanaCapacity | HanaHeldCapacity | HanaUnprovisioned | HanaLifecycleUnavailable | HanaReadFailure
               | OSError | claim_state.StateReadError)


def read_hana_target(transport: HanaControlTransport, workload: conf.ConfigRead, route: EnabledHanaRoute,
                     target_name: str, now: float, *,
                     runs: Iterable[tuple[placement.HostEvidenceKey, HanaEvidenceRequest, str]] = ()) -> HanaTargetReading:
    """Read Hana capacity. Read start limits when a supplied run can use them."""
    from functools import partial
    from scripts.aws_target import hana_box as box
    from scripts.aws_target.hana_execution import (
        HanaSettled, claim_admission_refused, dispatch_claim_boot_matches, read_claim_execution, settle_unpublished_claim,
    )
    from scripts.build_queue import placement
    from scripts.mac_test import claim_state, mac_test
    from scripts.build_hold.owning_session import NoOwningSession, OwningSession
    from scripts.buildlog import store

    def reading(capacity: HanaCapacity | HanaHeldCapacity | HanaUnprovisioned | HanaLifecycleUnavailable
                | HanaReadFailure | OSError | claim_state.StateReadError) -> HanaTargetReading:
        return HanaTargetReading(route, now, capacity)

    controller = controller_for(transport, read_only=True)
    paths = claim_state.state_paths(target_name)
    with claim_state.locked(paths.lock):
        try:
            block = mac_test.read_claim_block(paths)
        except (OSError, claim_state.StateReadError) as error:
            return reading(error)
        snapshot = controller.inspect()
        resources_held = False
        if isinstance(snapshot, box.HanaResourcesHeld):
            snapshot = controller.inspect_for_settlement()
            if not isinstance(snapshot, box.HanaLifecycleEvidence):
                return reading(HanaHeldCapacity(block))
            resources_held = True
        if isinstance(snapshot, (HanaUnprovisioned, HanaLifecycleUnavailable)):
            return reading(snapshot)
        try:
            claims = claim_state.read_claims(paths)
        except (OSError, claim_state.StateReadError) as error:
            return reading(error)
        held: list[claim_state.HeldClaim] = []
        for claim in claims:
            record = claim.record
            execution = record['claim_id']
            if ('remote_host' not in record or record['remote_host'] != transport.host
                    or execution != execution_identity.assigned_claim_id(record['episode'], record['attempt'])
                    or snapshot.state in (box.Lifecycle.STARTING, box.Lifecycle.STOPPING)
                    or isinstance(snapshot.operation, box.PendingOperation) and snapshot.operation.execution == execution):
                held.append(claim)
                continue
            if _holder_ended(record['pid'], record['proc_start']):
                reference = placement.ProviderClaimReference('ssh', target_name, claim.scope,
                    execution, record['episode'], record['attempt'])
                if not dispatch_claim_boot_matches(controller.directory, reference, record.get('instance_generation', '')):
                    held.append(claim)
                    continue
                attached = any(row.execution == execution for row in snapshot.claims)
                release = partial(_release_claims, controller, execution, (claim,), detached_only=not attached)
                if claim_admission_refused(controller.directory, reference):
                    if not attached and isinstance(release(), HanaClaimReleased):
                        continue
                # The lifecycle controller owns a start until a journal proves that dispatch did not occur.
                elif not attached or isinstance(read_claim_execution(controller.directory, reference),
                                                execution_identity.ExecutionNotStarted):
                    closed = settle_unpublished_claim(controller.directory, reference, release_claim=release,
                        reason='The Hana start owner exited')
                    if isinstance(closed, HanaSettled):
                        if attached:
                            refreshed = controller.inspect_for_settlement() if resources_held else controller.inspect()
                            if not isinstance(refreshed, box.HanaLifecycleEvidence):
                                return reading(HanaReadFailure('The Hana lifecycle evidence is unavailable', now))
                            snapshot = refreshed
                        continue
            held.append(claim)
        if resources_held:
            return reading(HanaHeldCapacity(block))
    adopted: list[placement.AdoptedProviderClaim] = []
    cleanup: list[placement.RetainedCleanupClaim] = []
    executions: list[tuple[placement.ProviderClaimReference, execution_identity.ExecutionEvidence]] = []
    generation = (generation_text(HanaHostGeneration(snapshot.deployment.deployment,
        snapshot.boot.start_token, snapshot.boot.boot_id)) if isinstance(snapshot.boot, box.VerifiedBoot) else '')
    holder: placement.ResourceHolder = placement.ResourceHolderUnknown()
    diagnostic: placement.BusyProviderDiagnostic | placement.NoProviderDiagnostic = placement.NO_PROVIDER_DIAGNOSTIC
    for held_claim in held:
        record = held_claim.record
        reference = placement.ProviderClaimReference('ssh', target_name, held_claim.scope,
            record['claim_id'], record['episode'], record['attempt'])
        diagnostic = placement.BusyProviderDiagnostic(target_name, record['what'], record['since'])
        session = OwningSession(record['submitting_session']) if record['submitting_session'] else NoOwningSession()
        if isinstance(session, OwningSession):
            holder = placement.ResourceHolderSession(session.session_id)
        current = any(claim.execution == record['claim_id'] for claim in snapshot.claims)
        if (not current or record.get('cleanup_pending') or not generation
                or record.get('instance_generation') != generation or 'remote_host' not in record):
            cleanup.append(placement.RetainedCleanupClaim(reference, 'Hana startup or execution settlement remains pending'))
        else:
            adopted.append(placement.AdoptedProviderClaim(reference,
                placement.ClaimHolderIdentity(store.host_name(), record['pid'], record['proc_start']), session,
                transport.host, generation))
        executions.append((reference, read_claim_execution(controller.directory, reference)))
    if any(not any(row.record['claim_id'] == claim.execution for row in held) for claim in snapshot.claims):
        return reading(HanaLifecycleUnavailable('A lifecycle claim has no readable target claim', snapshot.observed_at))
    image_current = controller.image_is_current(snapshot.deployment, workload=workload)
    episodes = frozenset(claim.record['episode'] for claim in held)
    launch = _hana_launch_state(snapshot, generation)
    if image_current and isinstance(launch, HanaStartPreviewNeeded) and any(
            _hana_run_refusal(route, request, repository_key) is None
            and _hana_claim_exclusion(block, episodes, key.session, request.episode) is None
            for key, request, repository_key in runs):
        launch = _read_hana_start_preview(controller, workload)
    return reading(HanaCapacity(snapshot.observed_at, generation, block, image_current,
        episodes, launch, tuple(adopted), tuple(cleanup), tuple(executions), holder, diagnostic))


def _hana_launch_state(snapshot: box.HanaLifecycleEvidence, generation: str
                       ) -> placement.AllowedHost | placement.TemporaryExclusion | HanaStartPreviewNeeded:
    from scripts.aws_target import hana_box as box
    from scripts.build_queue import placement

    if snapshot.state == box.Lifecycle.STARTING:
        return placement.TemporaryExclusion('starting')
    if (snapshot.state not in (box.Lifecycle.IDLE_STOPPED, box.Lifecycle.READY)
            or isinstance(snapshot.operation, box.PendingOperation) and snapshot.operation.action == box.Action.STOP):
        return placement.TemporaryExclusion('recovery')
    if snapshot.state == box.Lifecycle.READY and not generation:
        return placement.TemporaryExclusion('starting')
    if snapshot.state == box.Lifecycle.IDLE_STOPPED:
        return HanaStartPreviewNeeded()
    return placement.AllowedHost()


def _read_hana_start_preview(controller: box.HanaController, workload: conf.ConfigRead
                             ) -> placement.AllowedHost | placement.TemporaryExclusion | HanaPreviewError:
    from scripts.aws_target import hana_spend, ledger
    from scripts.build_queue import placement

    try:
        preview = hana_spend.preview_placement_start(ledger.CostLedger(controller.directory),
            controller.settings_path, workload, controller.path)
    except (OSError, ValueError) as error:
        return HanaPreviewError(error)
    if isinstance(preview, hana_spend.PermitRefused):
        return placement.TemporaryExclusion(preview.reason)
    return placement.AllowedHost()


def _hana_run_refusal(route: EnabledHanaRoute, request: HanaEvidenceRequest, repository_key: str) -> HanaStepRefused | None:
    kind = request.constraints.command_kind
    policy = check_hana_route(route, repository_key, kind if isinstance(kind, str) else '')
    if isinstance(policy, HanaStepRefused):
        return policy
    step = classify_step(request.profile, request.constraints)
    return HanaStepRefused('command') if isinstance(step, HanaStepRefused) else None


def _hana_claim_exclusion(block: claim_state.MacBlockState, episodes: frozenset[str],
                          session: SubmittingSession, episode: str) -> placement.TemporaryExclusion | None:
    from scripts.build_queue import placement
    from scripts.mac_test import mac_test

    if not isinstance(block, mac_test.NoMacBlock) and not mac_test.block_belongs_to(block, session):
        return placement.TemporaryExclusion('blocked')
    if episodes and episode not in episodes:
        return placement.TemporaryExclusion('busy')
    return None


def check_hana_run(reading: HanaTargetReading, key: placement.HostEvidenceKey, request: HanaEvidenceRequest,
                   repository_key: str) -> placement.HostEvidence:
    """Check one request against the Hana reading."""
    from scripts.build_queue import placement
    from scripts.mac_test import claim_state

    refusal = _hana_run_refusal(reading.route, request, repository_key)
    if refusal is not None:
        return placement.FreshHostEvidence(key, reading.started_at, '', placement.FixedExclusion(refusal.reason))
    capacity = reading.capacity
    if isinstance(capacity, (OSError, claim_state.StateReadError)):
        raise capacity
    if isinstance(capacity, (HanaLifecycleUnavailable, HanaReadFailure)):
        return placement.HostEvidenceUnavailable(key, capacity.observed_at, capacity.reason)
    if isinstance(capacity, HanaUnprovisioned):
        return placement.FreshHostEvidence(key, reading.started_at, '', placement.TemporaryExclusion('unprovisioned'))
    if isinstance(capacity, HanaHeldCapacity):
        exclusion = _hana_claim_exclusion(capacity.block, frozenset(), key.session, request.episode)
        return placement.FreshHostEvidence(key, reading.started_at, '', exclusion or placement.TemporaryExclusion('busy'))
    exclusion = _hana_claim_exclusion(capacity.block, capacity.claim_episodes, key.session, request.episode)
    eligibility: placement.HostEligibility
    if not capacity.image_current:
        eligibility = placement.FixedExclusion(placement.HANA_IMAGE_STALE)
    elif exclusion is not None:
        eligibility = exclusion
    elif isinstance(capacity.launch, HanaPreviewError):
        raise capacity.launch.error
    elif isinstance(capacity.launch, HanaStartPreviewNeeded):
        return placement.HostEvidenceUnavailable(key, capacity.observed_at, 'Hana start spending was not read')
    else:
        eligibility = capacity.launch
    return placement.FreshHostEvidence(key, capacity.observed_at, capacity.generation, eligibility,
        capacity.adopted, capacity.cleanup, capacity.executions, capacity.holder, capacity.diagnostic)


def read_evidence(key: placement.HostEvidenceKey, request: HanaEvidenceRequest, *,
                  transport: HanaControlTransport, workload: conf.ConfigRead) -> placement.HostEvidence:
    """Apply the request policy before reading the Hana target."""
    import time
    from scripts.build_queue import placement
    from scripts.mac_test import eligibility

    now = time.time()
    settings = read_settings(workload)
    if isinstance(settings, DisabledHanaRoute):
        return placement.FreshHostEvidence(key, now, '', placement.FixedExclusion('off'))
    identity = eligibility.repository_identity(Path(request.constraints.repository))
    repository_key = identity.key if isinstance(identity, eligibility.KnownRepository) else ''
    refusal = _hana_run_refusal(settings, request, repository_key)
    if refusal is not None:
        return placement.FreshHostEvidence(key, now, '', placement.FixedExclusion(refusal.reason))
    reading = read_hana_target(transport, workload, settings, key.destination.target, now,
        runs=((key, request, repository_key),))
    return check_hana_run(reading, key, request, repository_key)


GPU_SETUP_REQUIRED = 'Hana GPU setup is required. On natedev, run deploy.py up --workload merge-gates --approve-resources'
GPU_SELECTION_REQUIRED = 'This target requires a configured Hana package and integration test'


def gpu_setup(transport: HanaGpuNextestTransport, *, configuration: conf.ConfigRead | None = None
              ) -> tuple[str, ...] | HanaStepRefused:
    """Read the cloud gate switch, the enabled route and the saved gate grants without calling AWS."""
    from scripts.aws_target.config import AwsOn, aws_switch, cloud_gate_off_reason
    from scripts.build_targets.target_config import ssh_target_state_directory
    from scripts.mac_test import claim_state
    from scripts.lib import conf

    settings = conf.read(transport.settings) if configuration is None else configuration
    switch = aws_switch(settings)
    if not isinstance(switch, AwsOn):
        return HanaStepRefused(cloud_gate_off_reason(switch))
    try:
        if settings.text('hana_gpu_route_enabled') != 'on':
            return HanaStepRefused(GPU_SETUP_REQUIRED)
        sizes = tuple(settings.words('hana_gpu_instance_types'))
        record = claim_state.read_json_object(ssh_target_state_directory('aws') / 'gate-deployment.json')
        granted = record.get('gpu_instance_types') if record else None
        if sizes and isinstance(granted, list) and all(size in granted for size in sizes):
            return sizes
    except (OSError, ValueError):
        pass
    return HanaStepRefused(GPU_SETUP_REQUIRED)


def gpu_step(transport: HanaGpuNextestTransport, repository: str, package: str, kind: str,
             command: tuple[str, ...], *, configuration: conf.ConfigRead | None = None
             ) -> placement.AllowedHost | placement.FixedExclusion:
    """Allow the configured repository and exact nextest selection."""
    from scripts.build_queue import placement
    from scripts.lib import conf

    settings = conf.read(transport.settings) if configuration is None else configuration
    if repository != settings.text('hana_gpu_repository'):
        return placement.FixedExclusion('This target requires the Hana repository')
    if not gpu_selection_matches(settings.words('hana_gpu_selections'), package, kind, command):
        return placement.FixedExclusion(GPU_SELECTION_REQUIRED)
    setup = gpu_setup(transport, configuration=settings)
    return placement.FixedExclusion(setup.reason) if isinstance(setup, HanaStepRefused) else placement.AllowedHost()


def gpu_selection_matches(selections: tuple[str, ...], package: str, kind: str, command: tuple[str, ...]) -> bool:
    targets = tuple(test for member, separator, test in (item.partition(':') for item in selections)
                    if separator and member == package and test)
    return kind == 'test' and bool(targets) and (
        not command or any(gpu_command_matches(command, package, test) for test in targets))


def gpu_command_matches(command: tuple[str, ...], package: str, test: str) -> bool:
    """Accept the verify.sh command with an optional explicit nextest profile."""
    if command[:3] != ('cargo', 'nextest', 'run'):
        return False
    arguments = command[3:]
    if arguments[:1] == ('--profile',) and len(arguments) >= 2 and re.fullmatch(r'[A-Za-z0-9_-]+', arguments[1]):
        arguments = arguments[2:]
    return arguments == ('--no-fail-fast', '--workspace', '--test', test, '-E', 'package(' + package + ')')


def gpu_claim_pending(target: str, claim_id: str) -> bool:
    """Keep ownership while the matching claim remains on disk."""
    from scripts.mac_test import claim_state

    return any(held.record['claim_id'] == claim_id for held in claim_state.read_claims(claim_state.state_paths(target)))


@dataclass(frozen=True)
class HanaGpuCapacity:
    observed_at: float
    block: claim_state.MacBlockState | OSError | claim_state.StateReadError
    adopted: tuple[placement.AdoptedProviderClaim, ...]
    cleanup: tuple[placement.RetainedCleanupClaim, ...]


@dataclass(frozen=True)
class HanaGpuTargetReading:
    repository_key: str
    selections: tuple[str, ...] | conf.Unusable
    setup: tuple[str, ...] | HanaStepRefused | OSError | ValueError
    capacity: HanaGpuCapacity


def _read_gpu_capacity(target_name: str, *, read_block: bool) -> HanaGpuCapacity:
    import time
    from scripts.aws_target import gpu_size_trial
    from scripts.build_hold.owning_session import NoOwningSession, OwningSession
    from scripts.build_queue import placement
    from scripts.buildlog import store
    from scripts.lib import process_start
    from scripts.mac_test import claim_state, mac_test

    paths = claim_state.state_paths(target_name)
    adopted: list[placement.AdoptedProviderClaim] = []
    cleanup: list[placement.RetainedCleanupClaim] = []
    with claim_state.locked(paths.lock):
        for held in claim_state.read_claims(paths):
            record = held.record
            running = process_start.process_start(record['pid'])
            if (not isinstance(running, process_start.Unreadable)
                    and running != process_start.Started(record['proc_start'])
                    and (not record.get('cleanup_pending') or gpu_size_trial.assigned_gpu_cleanup_confirmed(record['claim_id']))):
                held.path.unlink()
                continue
            reference = placement.ProviderClaimReference('ssh', target_name, held.scope,
                record['claim_id'], record['episode'], record['attempt'])
            if record.get('cleanup_pending'):
                cleanup.append(placement.RetainedCleanupClaim(reference, 'Hana GPU cleanup is pending'))
            elif 'remote_host' in record:
                sid = record['submitting_session']
                adopted.append(placement.AdoptedProviderClaim(reference,
                    placement.ClaimHolderIdentity(store.host_name(), record['pid'], record['proc_start']),
                    OwningSession(sid) if sid else NoOwningSession(), record['remote_host'],
                    record.get('instance_generation', '')))
    try:
        block = mac_test.read_claim_block(paths) if read_block else mac_test.NoMacBlock()
    except (OSError, claim_state.StateReadError) as error:
        block = error
    return HanaGpuCapacity(time.time(), block, tuple(adopted), tuple(cleanup))


def read_hana_gpu_target(transport: HanaGpuNextestTransport, target_name: str, *,
                         configuration: conf.ConfigRead | None = None) -> HanaGpuTargetReading:
    """Read GPU route settings and claims once."""
    from scripts.lib import conf

    settings = conf.read(transport.settings) if configuration is None else configuration
    repository_key = settings.text('hana_gpu_repository')
    selections: tuple[str, ...] | conf.Unusable
    setup: tuple[str, ...] | HanaStepRefused | OSError | ValueError
    try:
        selections = settings.words('hana_gpu_selections')
    except conf.Unusable as error:
        selections = error
        setup = error
    else:
        try:
            setup = gpu_setup(transport, configuration=settings)
        except (OSError, ValueError) as error:
            setup = error
    return HanaGpuTargetReading(repository_key, selections, setup, _read_gpu_capacity(target_name, read_block=True))


def _gpu_run_policy(policy: placement.AllowedHost | placement.FixedExclusion, key: placement.HostEvidenceKey,
                    request: HanaEvidenceRequest) -> placement.AllowedHost | placement.FixedExclusion:
    from scripts.build_queue import placement

    selection = request.constraints.selection
    if not isinstance(selection, placement.PinnedHost) or selection.target != key.destination.target:
        return placement.FixedExclusion('This target requires --target hana-gpu')
    if not key.command:
        return placement.FixedExclusion(GPU_SELECTION_REQUIRED)
    return policy


def _check_gpu_capacity(capacity: HanaGpuCapacity, key: placement.HostEvidenceKey, request: HanaEvidenceRequest,
                        policy: placement.AllowedHost | placement.FixedExclusion) -> placement.FreshHostEvidence:
    from scripts.build_queue import placement
    from scripts.mac_test import claim_state, mac_test

    eligibility: placement.HostEligibility = policy
    if isinstance(policy, placement.AllowedHost):
        if isinstance(capacity.block, (OSError, claim_state.StateReadError)):
            raise capacity.block
        if not isinstance(capacity.block, mac_test.NoMacBlock) and not mac_test.block_belongs_to(
                capacity.block, request.constraints.session):
            eligibility = placement.TemporaryExclusion('blocked')
        elif capacity.cleanup or any(claim.reference.episode != request.episode for claim in capacity.adopted):
            eligibility = placement.TemporaryExclusion('busy')
    return placement.FreshHostEvidence(key, capacity.observed_at, gpu_command_generation(key.command),
        eligibility, capacity.adopted, capacity.cleanup)


def check_hana_gpu_run(reading: HanaGpuTargetReading, key: placement.HostEvidenceKey, request: HanaEvidenceRequest,
                       repository_key: str) -> placement.FreshHostEvidence:
    """Check one GPU request against the target reading."""
    from scripts.build_queue import placement
    from scripts.lib import conf

    kind = key.command_kind if isinstance(key.command_kind, str) else ''
    policy: placement.FixedExclusion | placement.AllowedHost
    if repository_key != reading.repository_key:
        policy = placement.FixedExclusion('This target requires the Hana repository')
    elif isinstance(reading.selections, conf.Unusable):
        raise reading.selections
    elif not gpu_selection_matches(reading.selections, key.package, kind, key.command):
        policy = placement.FixedExclusion(GPU_SELECTION_REQUIRED)
    elif isinstance(reading.setup, (OSError, ValueError)):
        raise reading.setup
    elif isinstance(reading.setup, HanaStepRefused):
        policy = placement.FixedExclusion(reading.setup.reason)
    else:
        policy = placement.AllowedHost()
    return _check_gpu_capacity(reading.capacity, key, request, _gpu_run_policy(policy, key, request))


def read_gpu_evidence(transport: HanaGpuNextestTransport, key: placement.HostEvidenceKey,
                      request: HanaEvidenceRequest, *, configuration: conf.ConfigRead | None = None
                      ) -> placement.FreshHostEvidence:
    """Publish exact adopted claims and retain any unconfirmed GPU cleanup."""
    from scripts.build_queue import placement
    from scripts.mac_test import eligibility

    repo = eligibility.repository_identity(Path(request.constraints.repository))
    policy = gpu_step(transport, repo.key if isinstance(repo, eligibility.KnownRepository) else '',
                      key.package, key.command_kind if isinstance(key.command_kind, str) else '', key.command,
                      configuration=configuration)
    policy = _gpu_run_policy(policy, key, request)
    capacity = _read_gpu_capacity(key.destination.target, read_block=isinstance(policy, placement.AllowedHost))
    return _check_gpu_capacity(capacity, key, request, policy)


def gpu_command_generation(command: tuple[str, ...]) -> str:
    """Bind the adopted claim to the queued command."""
    import hashlib
    import json

    return hashlib.sha256(json.dumps(command).encode()).hexdigest()


def run_gpu_assignment(assignment: placement.PlacementAssignment, repo: Path, package: str,
                       command: tuple[str, ...], result_file: Path) -> int:
    """Run the exact queued step and publish its caller-facing result."""
    from datetime import UTC, datetime
    import json
    import os
    import subprocess
    import sys
    import time

    from scripts.aws_target import gpu_size_trial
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
    identity = eligibility.repository_identity(repo)
    scope = destination.scope
    if (destination.target != 'hana-gpu' or destination.provider != 'ssh'
            or destination.slot != 1 or not isinstance(scope, claim_state.RepositoryScope)
            or not isinstance(identity, eligibility.KnownRepository) or scope.key != identity.key or scope.name != identity.name
            or not isinstance(assignment.source_key, execution_identity.SourceKeyKnown) or not command):
        raise ValueError('The assignment does not identify the Hana GPU step')
    target = target_config.configured_ssh_target(destination.target)
    transport = read_execution_transport(target)
    if not isinstance(transport, HanaGpuNextestTransport) or transport.host != destination.host:
        raise ValueError('The assigned target does not use the Hana GPU transport')

    reference = placement.assigned_claim_reference(assignment)
    claim_id = reference.claim_id
    paths = claim_state.state_paths(target.name)
    path = mac_test.claim_path(paths, scope)
    pid = os.getpid()
    process = process_start.process_start(pid)
    if not isinstance(process, process_start.Started):
        raise ValueError('The Hana GPU claim holder is unavailable')
    holder = placement.ClaimHolderIdentity(store.host_name(), pid, process.start)
    record: claim_state.RemoteJobClaim = {
        'claim_id': claim_id, 'episode': assignment.episode, 'attempt': assignment.attempt,
        'submitting_session': claim_state.session_id(assignment.session), 'pid': holder.pid,
        'proc_start': holder.start_time, 'what': 'Hana GPU nextest', 'worktree': str(repo),
        'since': datetime.now(UTC).isoformat(), 'repo_name': scope.name, 'repo_key': scope.key,
        'slot': 1, 'remote_host': transport.host, 'instance_generation': gpu_command_generation(command),
    }

    def check_step() -> tuple[str, ...]:
        policy = gpu_step(transport, identity.key, package, 'test', command)
        if isinstance(policy, placement.FixedExclusion):
            raise ValueError(policy.reason)
        setup = gpu_setup(transport)
        if isinstance(setup, HanaStepRefused):
            raise ValueError(setup.reason)
        if not isinstance(mac_test.blocking_claim_block(paths, assignment.session), mac_test.NoMacBlock):
            raise ValueError('The Hana GPU target is held')
        return setup

    def before_service() -> None:
        with claim_state.locked(paths.lock):
            _ = check_step()
            current = claim_state.read_run(path)
            if isinstance(current, claim_state.NoRun) or current != record:
                raise ValueError('The assigned Hana GPU claim changed')

    result: gpu_size_trial.HanaGpuNextestResult | HanaStepRefused
    claimed = False
    source_changed = False
    try:
        sizes = check_step()
        if treekey.tree_key(str(repo)) != assignment.source_key.key:
            source_changed = True
            raise ValueError('The caller source changed before capture')
        commit = copies.capture_source(repo)
        if treekey.tree_key(str(repo)) != assignment.source_key.key:
            source_changed = True
            raise ValueError('The caller source changed during capture')
        with claim_state.locked(paths.lock):
            if claim_state.read_claims(paths):
                raise ValueError('The Hana GPU slot is busy')
            write_text_atomic(path, json.dumps(record) + '\n')
            claimed = True
        deadline = time.monotonic() + conf.read(transport.settings).number('api_timeout_s')
        consume = wire.ConsumePermission(admission_client.request_id(), assignment, reference, holder)
        permission = admission_client.consume_permission(consume)
        while (isinstance(permission, wire.DispatchStatus)
                and isinstance(permission.permission, placement.PermissionAvailable)
                and permission.reason in ('adoption evidence is unavailable or stale', 'the exact claim is not adopted',
                    'claim holder is not a live coordinator descendant')
                and time.monotonic() < deadline):
            time.sleep(0.25)
            permission = admission_client.consume_permission(consume)
        if not isinstance(permission, wire.FirstAuthorization):
            raise ValueError('The queue did not authorize the Hana GPU step')
        result = gpu_size_trial.run_nextest(repo, commit, gpu_size_trial.HanaGpuNextestRequest(command[3:], sizes),
            launch=gpu_size_trial.AssignedHanaGpuLaunch(claim_id, before_service))
    except (OSError, ValueError, KeyError, wire.AdmissionUnavailable, subprocess.SubprocessError, copies.CopyError,
            GateRefused) as error:
        source_changed |= isinstance(error, copies.PreparationError) and str(error).startswith('SourceChanged:')
        result = HanaStepRefused(str(error))
    service_started = False
    settled = not claimed
    if claimed:
        # Keep the assignment pending if the exact claim cannot be read or released.
        service_started = True
        try:
            with claim_state.locked(paths.lock):
                current = claim_state.read_run(path)
                service_started = current != record
                if current == record or (current == dict(record, cleanup_pending=True)
                        and gpu_size_trial.assigned_gpu_cleanup_confirmed(claim_id)):
                    path.unlink()
                    settled = True
        except (OSError, claim_state.StateReadError):
            pass
    dispatch = (placement.DispatchPathSettled() if settled else
                placement.DispatchPathPending('The Hana GPU claim release remains pending'))
    if isinstance(result, HanaStepRefused):
        print('Hana GPU infrastructure failure: ' + result.reason, file=sys.stderr)
        evidence: execution_identity.ExecutionEvidence
        outcome: placement.AttemptOutcome
        detail = ' '.join(result.reason.splitlines()) or 'The Hana GPU step was refused'
        word, status = 'declined', gpu_size_trial.NEXTEST_INFRASTRUCTURE_EXIT
        if service_started:
            evidence = execution_identity.ExecutionEvidenceUnavailable(result.reason, time.time())
            outcome = (placement.AttemptDeclined(result.reason) if settled
                       else placement.AttemptOutcomeUnavailable(result.reason))
            if not settled:
                dispatch = placement.DispatchPathPending(result.reason)
        else:
            evidence = execution_identity.ExecutionNotStarted()
            if source_changed:
                outcome = placement.PrelaunchRefused(result.reason)
            else:
                outcome = execution_identity.HanaCommandAdmissionRefused(detail)
                word, status = 'hana_command_admission_refused', 75
        reason = 'source_changed' if source_changed else detail
        write_text_atomic(result_file, f'outcome={word}\nreason={reason}\n')
        report = wire.ExecutionReport(admission_client.request_id(), assignment, reference,
            evidence, outcome, dispatch)
    else:
        print(result.stdout, end='', flush=True)
        print(result.stderr, end='', file=sys.stderr, flush=True)
        word = 'passed' if result.exit_code == 0 else 'failed'
        write_text_atomic(result_file, f'outcome={word}\nseconds={time.monotonic() - started:.3f}\n')
        report = wire.ExecutionReport(admission_client.request_id(), assignment, reference,
            execution_identity.ExecutionEvidenceUnavailable('The GPU box has terminated', time.time()),
            placement.AttemptCompleted(result.exit_code), dispatch)
        status = result.exit_code
    try:
        response = admission_client.report_execution(report)
        if response.assignment != assignment or (settled and isinstance(report.outcome, placement.AttemptCompleted)
                and response.state != placement.ClosedAssignment('completed')):
            raise wire.AdmissionUnavailable('The queue did not confirm the Hana GPU result')
    except (OSError, wire.AdmissionUnavailable) as error:
        print('Hana GPU queue report failed: ' + str(error), file=sys.stderr)
    return status
