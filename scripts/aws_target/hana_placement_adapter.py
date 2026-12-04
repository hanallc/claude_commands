"""Implement Hana placement behind the guest-safe boundary types."""
from __future__ import annotations

from collections.abc import Iterable, Sequence
from dataclasses import dataclass, replace
from decimal import Decimal
import json
import re
from pathlib import Path
from typing import TYPE_CHECKING, Literal, cast

from scripts.build_targets.execution_transport import HanaGpuNextestTransport
from scripts.aws_target import machines
from scripts.aws_target.config import SpotPolicy, lane_spot_policy
from scripts.aws_target.daily_limit import COUNTED_IN_DAILY_LIMIT, DailyLimitScope
from scripts.aws_target.gate_pin import NO_PIN, GatePin
from scripts.aws_target.gpu_command_policy import nextest_name_filters, refuse_gpu_command_overrides

from scripts.aws_target.hana_placement import (
    ExecutionTransport, HanaControlTransport, HanaHostGeneration,
    DisabledHanaRoute, EnabledHanaRoute, HanaRouteSettings, HanaCheck, HanaClippyJudgment,
    HanaStepRefused, HanaStepPolicy, HanaClaimResult, HanaClaimPending, HanaClaimAdopted,
    HanaClaimRefused, HanaClaimRetained, HanaClaimResourcesHeld, HanaClaimRelease, HanaClaimReleased,
    HanaClaimReleaseRefused, generation_text,
)
from scripts.build_queue import execution_identity, placement
from scripts.lib import cancellation
if TYPE_CHECKING:
    from collections.abc import Callable
    from scripts.aws_target import gpu_size_trial
    from scripts.aws_target import hana_box as box
    from scripts.aws_target.hana_execution import HanaSettlement
    from scripts.aws_target.hana_placement import HanaEvidenceRequest
    from scripts.build_queue import admission_records as records
    from scripts.build_targets.target_config import SshTarget
    from scripts.lib import conf
    from scripts.mac_test import claim_state

def read_execution_transport(target: SshTarget) -> ExecutionTransport:
    """Select the configured transport before reading SSH settings."""
    from scripts.build_targets import target_config

    return target_config.read_execution_transport(target)

def _repository_and_kinds(configuration: conf.ConfigRead) -> tuple[str, tuple[placement.CommandKind, ...]]:
    from scripts.buildlog.repository import remote_identity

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

    return configuration.value('repository_identity', repository_key), configuration.value('kinds', permitted_kinds)


def read_settings(configuration: conf.ConfigRead) -> HanaRouteSettings:
    """Read the workload without reading credentials or deployment records."""
    from scripts.build_targets import target_config
    from scripts.lib import conf

    registry = conf.read("build_targets")
    try:
        enabled = target_config.target_enabled(registry, "hana-aws")
    except conf.Unusable:
        return DisabledHanaRoute()
    if not enabled:
        return DisabledHanaRoute()
    limit = target_config.lane_limit(registry, "hana-aws", "hana")
    if not isinstance(limit, target_config.CappedLane):
        return DisabledHanaRoute()
    key, kinds = _repository_and_kinds(configuration)
    floor = configuration.value('free_floor_gib', conf.positive_whole)
    return EnabledHanaRoute(key, kinds, limit.count, floor)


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
        with cancellation.deferred_stops():
            for old in held:
                cancellation.check()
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
        if isinstance(snapshot, (box.HanaUnprovisioned, box.HanaLifecycleUnavailable, box.HanaResourcesHeld)):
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
    if isinstance(snapshot, box.HanaUnprovisioned):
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
    if isinstance(snapshot, box.HanaUnprovisioned):
        return HanaClaimReleaseRefused('No Hana deployment is available for release')
    if isinstance(snapshot, box.HanaLifecycleUnavailable):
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


def _step_refusal(repository_key: str, kind: str, allowed_key: str, kinds: tuple[placement.CommandKind, ...]) -> str:
    if repository_key != allowed_key:
        return 'repo'
    return '' if kind in kinds else 'command'


def fixed_step_refusal(configuration: conf.ConfigRead, repository_key: str, kind: str) -> str:
    """Check the repository and command without reading the current lane."""
    allowed_key, kinds = _repository_and_kinds(configuration)
    return _step_refusal(repository_key, kind, allowed_key, kinds)


def configured_route(configuration: conf.ConfigRead, repository: str, kind: str) -> HanaStepRefused | EnabledHanaRoute:
    from scripts.mac_test import eligibility

    settings = read_settings(configuration)
    if isinstance(settings, DisabledHanaRoute):
        return HanaStepRefused('off')
    identity = eligibility.repository_identity(Path(repository))
    key = identity.key if isinstance(identity, eligibility.KnownRepository) else ''
    refusal = _step_refusal(key, kind, settings.repository_key, settings.kinds)
    return HanaStepRefused(refusal) if refusal else settings


def read_evidence(key: placement.HostEvidenceKey, request: HanaEvidenceRequest, *,
                  transport: HanaControlTransport, workload: conf.ConfigRead) -> placement.HostEvidence:
    """Read Hana evidence and release claims for ended local holders when safe."""
    from functools import partial
    import time
    from scripts.aws_target import hana_box as box, hana_spend, ledger
    from scripts.aws_target.hana_execution import (
        HanaSettled, claim_admission_refused, dispatch_claim_boot_matches, read_claim_execution, settle_unpublished_claim,
    )
    from scripts.build_queue import placement
    from scripts.mac_test import claim_state, mac_test
    from scripts.build_hold.owning_session import NoOwningSession, OwningSession
    from scripts.buildlog import store

    now = time.time()
    target_name = key.destination.target
    policy = configured_route(workload, request.constraints.repository,
        request.constraints.command_kind if isinstance(request.constraints.command_kind, str) else '')
    if isinstance(policy, HanaStepRefused):
        return placement.FreshHostEvidence(key, now, '', placement.FixedExclusion(policy.reason))
    step = classify_step(request.profile, request.constraints)
    if isinstance(step, HanaStepRefused):
        return placement.FreshHostEvidence(key, now, '', placement.FixedExclusion('command'))
    controller = controller_for(transport, read_only=True)
    paths = claim_state.state_paths(target_name)
    with claim_state.locked(paths.lock):
        blocked = not isinstance(mac_test.blocking_claim_block(paths, key.session), mac_test.NoMacBlock)
        snapshot = controller.inspect()
        resources_held = False
        if isinstance(snapshot, box.HanaResourcesHeld):
            snapshot = controller.inspect_for_settlement()
            if not isinstance(snapshot, box.HanaLifecycleEvidence):
                return placement.FreshHostEvidence(key, now, '',
                    placement.TemporaryExclusion('blocked' if blocked else 'busy'))
            resources_held = True
        if isinstance(snapshot, box.HanaUnprovisioned):
            return placement.FreshHostEvidence(key, now, '', placement.TemporaryExclusion('unprovisioned'))
        if isinstance(snapshot, box.HanaLifecycleUnavailable):
            return placement.HostEvidenceUnavailable(key, snapshot.observed_at, snapshot.reason)
        held: list[claim_state.HeldClaim] = []
        for claim in claim_state.read_claims(paths):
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
                                return placement.HostEvidenceUnavailable(key, now, 'The Hana lifecycle evidence is unavailable')
                            snapshot = refreshed
                        continue
            held.append(claim)
        if resources_held:
            return placement.FreshHostEvidence(key, now, '',
                placement.TemporaryExclusion('blocked' if blocked else 'busy'))
    adopted: list[placement.AdoptedProviderClaim] = []
    cleanup: list[placement.RetainedCleanupClaim] = []
    executions: list[tuple[placement.ProviderClaimReference, execution_identity.ExecutionEvidence]] = []
    generation = (generation_text(HanaHostGeneration(snapshot.deployment.deployment,
        snapshot.boot.start_token, snapshot.boot.boot_id)) if isinstance(snapshot.boot, box.VerifiedBoot) else '')
    holder: placement.ResourceHolder = placement.ResourceHolderUnknown()
    diagnostic: placement.BusyProviderDiagnostic | placement.NoProviderDiagnostic = placement.NO_PROVIDER_DIAGNOSTIC
    own_claim = False
    for held_claim in held:
        record = held_claim.record
        reference = placement.ProviderClaimReference('ssh', target_name, held_claim.scope,
            record['claim_id'], record['episode'], record['attempt'])
        own_claim = own_claim or record['episode'] == request.episode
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
        return placement.HostEvidenceUnavailable(key, snapshot.observed_at, 'A lifecycle claim has no readable target claim')
    eligibility: placement.HostEligibility = placement.AllowedHost()
    if not controller.image_is_current(snapshot.deployment, workload=workload):
        eligibility = placement.FixedExclusion(placement.HANA_IMAGE_STALE)
    elif blocked:
        eligibility = placement.TemporaryExclusion('blocked')
    elif (held or snapshot.claims) and not own_claim:
        eligibility = placement.TemporaryExclusion('busy')
    elif snapshot.state == box.Lifecycle.STARTING:
        eligibility = placement.TemporaryExclusion('starting')
    elif snapshot.state not in (box.Lifecycle.IDLE_STOPPED, box.Lifecycle.READY):
        eligibility = placement.TemporaryExclusion('recovery')
    elif isinstance(snapshot.operation, box.PendingOperation) and snapshot.operation.action == box.Action.STOP:
        eligibility = placement.TemporaryExclusion('recovery')
    elif snapshot.state == box.Lifecycle.READY and not generation:
        eligibility = placement.TemporaryExclusion('starting')
    elif snapshot.state == box.Lifecycle.IDLE_STOPPED:
        preview = hana_spend.preview_placement_start(ledger.CostLedger(controller.directory),
            controller.settings_path, workload, controller.path)
        if isinstance(preview, hana_spend.PermitRefused):
            eligibility = placement.TemporaryExclusion(preview.reason)
    return placement.FreshHostEvidence(key, snapshot.observed_at, generation, eligibility,
        tuple(adopted), tuple(cleanup), tuple(executions), holder, diagnostic)


GPU_SETUP_REQUIRED = 'Hana GPU setup is required. On natedev, run deploy.py up --workload gates --approve-resources'
GPU_COMMAND_REQUIRED = 'This target requires a Hana verify command'
GPU_MEND_REFUSED = 'cargo-mend is not on the Hana GPU box'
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


def hana_spot_policy(settings: conf.ConfigRead, *, gpu_tests: bool) -> SpotPolicy:
    """Read the Hana lane that runs this step."""
    lane = 'hana-gpu.hana.gpu_tests' if gpu_tests else 'hana-gpu.hana'
    policy = lane_spot_policy(lane, settings)
    if gpu_tests:
        for size in policy.types:
            machine = machines.spec(size, settings)
            if (machine is None or machine.list_name != 'test_machines' or machine.vcpus < 8
                    or not re.fullmatch(r'(?:g4dn|g5|g6|g6e)\.[1-9][0-9]*xlarge', size)):
                raise ValueError(f'{size}: Hana GPU tests need a supported test machine with at least 8 vCPUs')
    return policy


def hana_cpu_spot_caps(settings: conf.ConfigRead) -> dict[str, Decimal]:
    """Read the caps for Hana Standard Spot types."""
    from scripts.aws_target import ledger

    caps = settings.value('hana_cpu_spot_max_usd_per_hour', price_caps, default={}, recover_invalid=False)
    for size in caps:
        if (ledger.spot_quota_class(size, settings) is not ledger.SpotQuotaClass.STANDARD
                or not ledger.gate_vcpus(size, settings)):
            raise ValueError('Unsupported Hana standard Spot type: ' + size)
    return caps


def hana_spot_prices(settings: conf.ConfigRead, *, gpu_tests: bool) -> dict[str, Decimal]:
    """Apply the lane cap and the configured cap for each type."""
    policy = hana_spot_policy(settings, gpu_tests=gpu_tests)
    caps = (settings.value('hana_gpu_spot_max_usd_per_hour', price_caps, default={}, recover_invalid=False)
            if gpu_tests else hana_cpu_spot_caps(settings))
    if not caps:
        return dict.fromkeys(policy.types, policy.cap)
    return {size: min(policy.cap, caps[size]) for size in policy.types if size in caps}


def gpu_setup(transport: HanaGpuNextestTransport, *, standard_spot: bool = False,
              configuration: conf.ConfigRead | None = None
              ) -> tuple[str, ...] | HanaStepRefused:
    """Read the Hana GPU lane and the saved gate grants without calling AWS."""
    if reason := _gpu_lane_refusal(gpu_tests=not standard_spot):
        return HanaStepRefused(reason)
    return _gpu_granted_sizes(transport, standard_spot=standard_spot, configuration=configuration)


def _gpu_lane_refusal(*, gpu_tests: bool = False) -> str:
    from scripts.build_targets import target_config
    from scripts.lib import conf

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
    from scripts.build_queue.step_estimator import gpu_trial_root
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
                        if isinstance(row.trial, ledger.GateTrialBudget) and row.trial.trial_id in trials]
        booked_attempts = {row.attempt for row in bookings}
        launch_attempts: set[str] = set()
        for trial in trials:
            for launch in (gpu_trial_root() / trial / 'boxes').glob('**/launch.json'):
                request = ledger.mapping(cast(object, json.loads(launch.with_name('request.json').read_text())))
                attempt = ledger.text(request, 'attempt')
                if attempt not in booked_attempts:
                    raise ValueError('missing ledger row for GPU attempt ' + attempt)
                launch_attempts.add(attempt)

        boxes = [row for row in bookings if isinstance(row.state, (ledger.GateRunning, ledger.GateTerminated))
                 or (isinstance(row.state, ledger.GateLaunchPending) and row.attempt in launch_attempts)]
        if completed and not any(isinstance(row.trial, ledger.GateTrialBudget) and row.trial.trial_id == trials[-1]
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

    return any(held.record['claim_id'] == claim_id for held in claim_state.read_claims(claim_state.state_paths(target)))


def gpu_claim_is_held(assignment: placement.PlacementAssignment, holder: placement.ClaimHolderIdentity) -> bool:
    """Read the exact claim again before its holder skips the memory line."""
    from scripts.mac_test import claim_state, mac_test

    destination = assignment.destination
    reference = placement.assigned_claim_reference(assignment)
    scope = destination.scope
    if not isinstance(scope, claim_state.RepositoryScope):
        return False
    identity = (reference.claim_id, assignment.episode, assignment.attempt, holder.pid, holder.start_time,
                claim_state.session_id(assignment.session), destination.host, destination.slot, scope.name, scope.key)
    try:
        path = mac_test.claim_path(claim_state.state_paths(destination.target), scope)
        with cancellation.deferred_stops():
            for claim_path in (path, path.with_name(f'{path.stem}.{reference.claim_id}.json')):
                cancellation.check()
                record = claim_state.read_run(claim_path)
                if (not isinstance(record, claim_state.NoRun) and 'remote_host' in record
                        and not record.get('cleanup_pending')
                        and (record['claim_id'], record['episode'], record['attempt'], record['pid'], record['proc_start'],
                             record['submitting_session'], record['remote_host'], record.get('slot'),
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
    if not enabled or (total_limit is not None and len(claim_jobs) >= total_limit):
        return placement.HANA_GPU_RUN_LIMIT_WAIT
    if gpu_tests:
        test_limit = target_config.lane_count(target_config.lane_limit(registry, 'hana-gpu', 'hana', gpu_tests=True))
        test_claims = count_hana_gpu_test_claims(claim_jobs)
        if test_limit is not None and test_claims >= test_limit:
            return HANA_GPU_TEST_LIMIT_WAIT
    return ''


@dataclass(frozen=True)
class HanaGpuLaneEvidence(placement.HanaGpuHostEvidence):
    """Retain the job of each provider claim for the lane count."""

    claim_jobs: tuple[tuple[str, str], ...] = ()


def read_gpu_evidence(transport: HanaGpuNextestTransport, key: placement.HostEvidenceKey,
                      request: HanaEvidenceRequest, *, configuration: conf.ConfigRead | None = None
                      ) -> placement.FreshHostEvidence:
    """Publish exact adopted claims and retain any unconfirmed GPU cleanup."""
    import time
    from scripts.aws_target import gpu_size_trial
    from scripts.aws_target.gate_pin import Pinned
    from scripts.build_hold.owning_session import NoOwningSession, OwningSession
    from scripts.build_queue import placement
    from scripts.buildlog import store
    from scripts.mac_test import claim_state, eligibility, mac_test

    destination = key.destination
    repo = eligibility.repository_identity(Path(request.constraints.repository))
    policy = gpu_step(transport, repo.key if isinstance(repo, eligibility.KnownRepository) else '',
                      key.package, key.command_kind if isinstance(key.command_kind, str) else '', key.command, configuration=configuration)
    if not key.command:
        policy = placement.FixedExclusion(GPU_COMMAND_REQUIRED)
    if (not isinstance(request.constraints.selection, placement.PinnedHost)
            or request.constraints.selection.target != destination.target):
        policy = placement.FixedExclusion('This target requires --target hana-gpu')
    generation = gpu_command_generation(key.command)
    paths = claim_state.state_paths(destination.target)
    adopted: list[placement.AdoptedProviderClaim] = []
    cleanup: list[placement.RetainedCleanupClaim] = []
    claim_regions: list[tuple[str, Pinned]] = []
    reconcile_trials: set[str] = set()
    with claim_state.locked(paths.lock), cancellation.deferred_stops():
        claims = gpu_size_trial.live_gpu_claims(paths)
        for held in claims:
            cancellation.check()
            record = held.record
            cleanup_pending = record.get('cleanup_pending')
            reference = placement.ProviderClaimReference('ssh', destination.target, held.scope,
                record['claim_id'], record['episode'], record['attempt'])
            if region := record.get('gpu_region'):
                claim_regions.append((reference.claim_id, Pinned(region)))
            if cleanup_pending:
                cleanup.append(placement.RetainedCleanupClaim(reference, 'Hana GPU cleanup is pending'))
                if gpu_size_trial.gpu_claim_owner_ended(record):
                    reconcile_trials.add(record['claim_id'])
            elif 'remote_host' in record:
                sid = record['submitting_session']
                adopted.append(placement.AdoptedProviderClaim(reference,
                    placement.ClaimHolderIdentity(store.host_name(), record['pid'], record['proc_start']),
                    OwningSession(sid) if sid else NoOwningSession(), record['remote_host'],
                    record.get('instance_generation', '')))
    for trial in reconcile_trials:
        gpu_size_trial.request_assigned_gpu_cleanup(trial)
    if isinstance(policy, placement.AllowedHost):
        if not isinstance(mac_test.blocking_claim_block(paths, request.constraints.session), mac_test.NoMacBlock):
            policy = placement.TemporaryExclusion('blocked')
        elif any(held.record.get('cleanup_pending') and not held.record.get('gpu_region') for held in claims):
            policy = placement.TemporaryExclusion('busy')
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
    import signal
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
    handlers = {sig: signal.getsignal(sig) for sig in cancellation.CANCELLATION_SIGNALS}

    def stop(signum: int, _frame: object) -> None:
        cancellation.stop(SystemExit(128 + signum))

    def before_admission() -> None:
        hold.wait_until_free()
        check()

    try:
        for sig in handlers:
            _ = signal.signal(sig, stop)
        with queue_place(lint.argv, worktree, before_check=before_admission,
                         cargo_folder=CargoFolder(folder)) as place:
            before_admission()
            print(f'+ {shlex.join(lint.argv)}', flush=True)
            status = place.popen(lint.argv, cwd=worktree, env=environment).wait()
            return status if status >= 0 else 128 - status
    except QueuePlaceRefused as error:
        raise GateRefused(str(error)) from error
    finally:
        for sig, handler in handlers.items():
            _ = signal.signal(sig, handler)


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
    identity = eligibility.repository_identity(repo)
    scope = destination.scope
    if (destination.target != 'hana-gpu' or destination.provider != 'ssh'
            or destination.slot != 1 or not isinstance(scope, claim_state.RepositoryScope)
            or not isinstance(identity, eligibility.KnownRepository) or scope.key != identity.key or scope.name != identity.name
            or not isinstance(assignment.source_key, execution_identity.SourceKeyKnown) or not command):
        raise ValueError('The assignment does not identify the Hana GPU step')
    source_key = assignment.source_key.key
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
    region_pin = pin.region.value if isinstance(pin.region, Pinned) else ''
    cargo = gpu_cargo_command(kind, command)
    gpu_tests = isinstance(cargo, GpuCargoCommand) and not cargo.standard_spot
    claim_kind = ('test' if gpu_tests else 'standard Spot test'
                  if isinstance(cargo, GpuCargoCommand) and cargo.verb == 'nextest'
                  else 'check' if kind == 'final' else kind)
    record: claim_state.RemoteJobClaim = {
        'claim_id': claim_id, 'episode': assignment.episode, 'attempt': assignment.attempt,
        'submitting_session': claim_state.session_id(assignment.session), 'pid': holder.pid,
        'proc_start': holder.start_time, 'what': f'Hana GPU {claim_kind}', 'worktree': str(repo),
        'since': datetime.now(UTC).isoformat(), 'repo_name': scope.name, 'repo_key': scope.key,
        'slot': 1, 'remote_host': transport.host, 'instance_generation': gpu_command_generation(command),
        'gpu_region': region_pin, 'gpu_region_pin': region_pin,
    }

    def check_step() -> tuple[str, ...]:
        settings = conf.read(transport.settings)
        if refusal := pin.off_box_refusal(settings):
            raise ValueError(refusal)
        setup = _gpu_step_types(transport, identity.key, package, kind, command, settings)
        if isinstance(setup, HanaStepRefused):
            raise ValueError(setup.reason)
        if reason := _gpu_lane_refusal(gpu_tests=gpu_tests):
            raise ValueError(reason)
        if not isinstance(mac_test.blocking_claim_block(paths, assignment.session), mac_test.NoMacBlock):
            raise ValueError('The Hana GPU target is held')
        return setup

    def check_claim() -> None:
        with claim_state.locked(paths.lock):
            _ = check_step()
            current = claim_state.read_run(path)
            if isinstance(current, claim_state.NoRun) or current != record:
                raise ValueError('The assigned Hana GPU claim changed')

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
            claims = gpu_size_trial.live_gpu_claims(paths)
            if any(held.record['claim_id'] == claim_id for held in claims):
                raise ValueError('This Hana GPU claim already exists')
            if refusal := hana_claim_refusal(tuple(held.record['what'] for held in claims), gpu_tests=gpu_tests):
                raise ValueError(refusal)
            if record['gpu_region'] and record['gpu_region'] in gpu_size_trial.full_gpu_regions(claims, claim_id):
                raise ValueError(f"The Hana GPU region {record['gpu_region']} is busy")
            if any('gpu_region' not in held.record for held in claims):
                raise ValueError('An earlier Hana GPU claim has no saved region')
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
            raise ValueError('The queue did not authorize the Hana GPU step')
        if lint is not None:
            def check_lint_source() -> None:
                nonlocal source_changed
                check_claim()
                if treekey.tree_key(str(repo)) != source_key:
                    source_changed = True
                    raise ValueError('The caller source changed before local lint')

            result = run_local_gpu_lint(repo, lint, check_lint_source)
        else:
            request = gpu_request(kind, command, sizes, pin, daily_limit)
            if isinstance(request.step, gpu_size_trial.NextestStep):
                names = os.environ.get('VERIFY_TEST_ENV_NAMES', '').split()
                environment = gpu_size_trial.read_test_environment({name: os.environ.get(name) for name in names})
                request = replace(request, test_environment=tuple(environment.items()))
            commit = copies.capture_source(repo)
            if treekey.tree_key(str(repo)) != source_key:
                source_changed = True
                raise ValueError('The caller source changed during capture')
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
                                         and gpu_size_trial.assigned_gpu_cleanup_confirmed(claim_id))
                    release_allowed = current == record or cleanup_confirmed
                    if release_allowed:
                        path.unlink()
                settled = release_allowed
            except Exception as error:
                claim_release_error = error
    pending_reason = 'The Hana GPU claim release remains pending'
    if claim_release_error is not None:
        pending_reason += f': {type(claim_release_error).__name__}: {claim_release_error}'
    dispatch = (placement.DispatchPathSettled() if settled else
                placement.DispatchPathPending(pending_reason))
    if isinstance(result, HanaStepRefused):
        print('Hana GPU infrastructure failure: ' + result.reason, file=sys.stderr)
        evidence: execution_identity.ExecutionEvidence
        outcome: placement.AttemptOutcome
        detail = ' '.join(result.reason.splitlines()) or 'The Hana GPU step was refused'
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
            evidence = execution_identity.ExecutionNotStarted()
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
            raise wire.AdmissionUnavailable('The queue did not confirm the Hana GPU result')
    except (OSError, wire.AdmissionUnavailable) as error:
        print('Hana GPU queue report failed: ' + str(error), file=sys.stderr)
    return status
