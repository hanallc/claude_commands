"""Hold first-step admission while a caller prepares its numbered copy."""
from __future__ import annotations

from collections.abc import Callable, Generator, Sequence
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass, field, replace
import os
from socket import AF_UNIX, SOCK_STREAM, socket
from pathlib import Path
import subprocess
import sys
import time
from importlib import import_module
from typing import Protocol, cast
from uuid import uuid4

from scripts.build_queue import admission_client as client, admission_protocol as wire
from scripts.build_queue import admission_records as records
from scripts.build_queue import execution_identity, placement, queue_place
from scripts.build_targets import target_config
from scripts.buildlog import store, treekey
from scripts.direct.step_selection import Pinned
from scripts.lib import build_folders, conf
from scripts.lib.build_copies import CopyQueuePosition
from scripts.build_queue.admission_jobs import GATE_JOB_NOT_RECORDED, StepJob
from scripts.build_queue.admission_wire import (
    DEFAULT_ADMISSION_SOCKET, KnownPlacementStatus, ParentGateTargets, read_assignment,
)
from scripts.build_queue.placement import MAC_LINUX_START_UNCONFIRMED
from scripts.lib.build_steps import (
    CLAIM_FAILURE_SUFFIX, GATE_MACHINE_FAILURE_STATUS, GATE_PRELAUNCH_REFUSED_STATUS, GATE_SCRIPTS,
    GATE_UNSETTLED_LAUNCH_STATUS,
    OtherCommand, VerifyCommand, command_job, command_program, gate_job_from_process, parse_command_program,
    read_step_names, verify_command,
)
from scripts.lib.process_stat import PROC_ROOT
from scripts.mac_test import claim_state


class RunPin(Protocol):
    """The gate.py box type and region pin of one run (List 931)."""

    @property
    def pinned(self) -> bool: ...

    def words(self) -> str: ...


class _GatePinModule(Protocol):
    BOX_TYPE_FLAG: str
    REGION_FLAG: str

    def command_pin(self, command: Sequence[str]) -> RunPin: ...

    def read_pin_refusal(self, pin: RunPin) -> str | None: ...


def _gate_pin_module() -> _GatePinModule:
    # gate_pin reaches this module through run_cost and copies, so a static import makes a cycle.
    # The Hana guest runs this module without gate_pin.py, so only a pin command loads it.
    return cast(_GatePinModule, cast(object, import_module('scripts.aws_target.gate_pin')))


class FirstStepRefused(RuntimeError):
    """The command did not receive permission to take a copy."""

    def __init__(self, reason: str, exit_code: int = 2) -> None:
        super().__init__(reason)
        self.exit_code: int = exit_code


@dataclass(frozen=True)
class HandedOff:
    """The command now owns the next admission of this run."""


@dataclass(frozen=True)
class OwnedGatePlacement:
    """This caller owns placement, retry, and cleanup."""

    grant: wire.LocalPlacementGranted | wire.Assignment
    request: wire.PlacementRequest


@dataclass(frozen=True)
class InheritedGatePlacement:
    """The live wrapper owns retry and cleanup."""

    grant: wire.LocalPlacementGranted | wire.Assignment


GatePlacement = OwnedGatePlacement | InheritedGatePlacement


SETTLEMENT_BLOCKED = 'Gate placement blocked during launch settlement.'


def is_gate_placement_exit(status: int) -> bool:
    return status in (GATE_MACHINE_FAILURE_STATUS, GATE_PRELAUNCH_REFUSED_STATUS, GATE_UNSETTLED_LAUNCH_STATUS)


def close_gate_preserving_status(cleanup: Callable[[], None]) -> None:
    """Log cleanup errors after a gate placement exit."""
    try:
        cleanup()
    except Exception as error:
        print(f'Gate cleanup failed. {error}', file=sys.stderr, flush=True)


@dataclass
class FirstStepAdmission:
    """Keep the preparation grant until the command can start."""

    queue_position: CopyQueuePosition
    grant: wire.Admitted | wire.LocalPlacementGranted | wire.Assignment | GatePlacement | HandedOff
    assignment_file: Path
    preserve_exit_status: bool = field(default=False, init=False)

    def handoff(self, tree: Path) -> None:
        """End preparation or pass the assignment to the command."""
        os.environ['BUILDLOG_PREPARED_COPY'] = str(tree)
        grant = self.grant
        if isinstance(grant, GatePlacement):
            self._hand_gate(grant)
            return
        if isinstance(grant, wire.Admitted):
            answer = queue_place.release_place(grant.reservation, 0, grant.cleanup_timing, 'handed_off')
            if isinstance(answer, wire.Refused):
                raise FirstStepRefused(answer.reason)
        elif isinstance(grant, wire.LocalPlacementGranted):
            _ = client.finish_step(self.assignment_file, 0, ending='handed_off')
        elif isinstance(grant, wire.Assignment):
            destination = grant.assignment.destination
            os.environ['BUILDLOG_FIRST_STEP_ASSIGNMENT'] = str(self.assignment_file)
            os.environ['BUILDLOG_FIRST_STEP_SINCE'] = str(self.queue_position.since)
            os.environ['BUILDLOG_FIRST_STEP_ROUTE'] = '\t'.join((destination.provider, destination.target,
                destination.host, str(destination.slot), grant.assignment.episode, grant.assignment.attempt))
            return
        self.grant = HandedOff()

    def _hand_gate(self, grant: GatePlacement) -> None:
        # A local grant keeps its reservation, so the queue reads the assignment as current when the gate checks it.
        # The gate uses the reservation for its suites. The cancel returns an unused reservation.
        os.environ['BUILDLOG_PLACEMENT_FILE'] = str(self.assignment_file)
        os.environ['BUILDLOG_PLACEMENT_EPISODE'] = grant.grant.assignment.episode
        if isinstance(grant, OwnedGatePlacement) and isinstance(grant.request.local, wire.LocalAdmissionContext):
            os.environ['BUILDLOG_PLACEMENT_SIDECAR'] = grant.request.local.sidecar

    def place_again(self, request: wire.PlacementRequest) -> None:
        """Place the gate again with its original request and pass the new assignment to the next run."""
        grant = self.grant
        if not isinstance(grant, OwnedGatePlacement) or grant.request != request:
            raise wire.AdmissionUnavailable('only the original gate request can be placed again')
        self.grant = OwnedGatePlacement(_placement_grant(request), request)
        client.write_assignment(self.assignment_file, self.grant.grant)
        self._hand_gate(self.grant)

    def run_gate(self, run: Callable[[], subprocess.CompletedProcess[str]], *,
                 machine_failure_only: bool = False,
                 settlement_request_failure: str = SETTLEMENT_BLOCKED) -> subprocess.CompletedProcess[str]:
        """Run the gate and retry only when the queue permits a new attempt."""
        grant = self.grant
        result = (run_gate_with_placement(run, self.assignment_file, grant.request, self.place_again,
                                         machine_failure_only=machine_failure_only,
                                         settlement_request_failure=settlement_request_failure)
                  if isinstance(grant, OwnedGatePlacement) else run())
        self.preserve_exit_status = is_gate_placement_exit(result.returncode)
        return result

    def close(self) -> None:
        """Release preparation after an error before command startup."""
        grant = self.grant
        if isinstance(grant, wire.Admitted):
            _ = queue_place.release_place(grant.reservation, 1, grant.cleanup_timing)
        elif isinstance(grant, wire.LocalPlacementGranted):
            _ = client.finish_step(self.assignment_file, 1, 'copy preparation failed')
        elif isinstance(grant, (wire.Assignment, OwnedGatePlacement)):
            assignment = grant.grant.assignment if isinstance(grant, OwnedGatePlacement) else grant.assignment
            reason = 'the gate caller ended' if isinstance(grant, OwnedGatePlacement) else 'copy preparation failed'
            try:
                _ = client.cancel_placement(wire.CancelPlacement(uuid4().hex, assignment.episode,
                    assignment.owner, reason))
            except wire.AdmissionUnavailable as error:
                if error.reason != wire.PLACEMENT_REQUEST_MISSING_REASON:
                    raise
        self.grant = HandedOff()


def _verify_request(command: VerifyCommand, source: Path, folder: Path, owner: wire.Owner,
                    position: CopyQueuePosition) -> wire.PlacementRequest:
    request_file = folder / 'request.json'
    environment = {**os.environ, 'UNIT_DETACHED_RUN': '1',
        'BUILDLOG_FIRST_STEP_REQUEST': str(request_file), 'BUILDLOG_FIRST_STEP_PID': str(owner.pid),
        'BUILDLOG_FIRST_STEP_EPISODE': position.episode, 'BUILDLOG_FIRST_STEP_SINCE': str(position.since),
        'BUILDLOG_MEM_ADMIT_SCRIPT': str(Path(__file__).with_name('admission_client.py'))}
    script = Path(__file__).resolve().parents[1] / 'direct/verify.sh'
    arguments = [word.replace('{tree}', str(source)) for word in command.arguments]
    result = subprocess.run(['bash', str(script), *arguments], cwd=source, env=environment)
    if result.returncode:
        raise FirstStepRefused('the first verify step could not prepare its admission request', result.returncode)
    if not request_file.is_file():
        raise FirstStepRefused('verify did not produce a first-step admission request')
    request = wire.parse_request(request_file.read_text())
    if not isinstance(request, wire.PlacementRequest):
        raise FirstStepRefused('verify produced an invalid first-step admission request')
    return request


def _placement_grant(request: wire.PlacementRequest) -> wire.LocalPlacementGranted | wire.Assignment:
    hint = client.TeamRunsHint(request.run) if isinstance(request.run, wire.RunIdentity) else client.NO_TEAM_RUNS_HINT
    answer = queue_place.wait_for_placement(request, 'the caller left before first-step admission', team_hint=hint)
    if isinstance(answer, client.LeftQueue):
        raise FirstStepRefused('the caller left before first-step admission', 75)
    if isinstance(answer, wire.DispatchStatus):
        raise FirstStepRefused(answer.reason or 'the first placement ended before admission')
    return answer


def _program_request(command: Sequence[str], source: Path, owner: wire.Owner,
                     position: CopyQueuePosition, run: wire.RunIdentity,
                     targets: placement.GateTargets | None = None,
                     replaces: tuple[wire.RunIdentity, ...] = ()) -> queue_place.RefreshedRequest:
    program = parse_command_program(command)
    script_arguments = () if isinstance(program, OtherCommand) else program[1]
    name = 'test-affected' if '--affected' in script_arguments else 'gate'
    resolved_job = command_job(command)
    job = resolved_job if isinstance(resolved_job, StepJob) else GATE_JOB_NOT_RECORDED
    what = read_step_names().shown(job.step) if isinstance(job, StepJob) else ""
    config = records.read_memory_config()
    first = config.program_first_peaks.get(name)
    if first is None:
        raise FirstStepRefused(f'the first memory peak for {name} is not configured')
    profile = records.ProgramProfile(name, str(Path.home() / '.claude'), str(source),
        records.HistoryPeakSizing(first, records.FirstProgramPeak(first), 0.0))
    arguments = [name]
    for index, word in enumerate(script_arguments):
        if word in ('--type-dirs', '--type-dir'):
            arguments.append('--type-dirs')
            for directory in script_arguments[index + 1:]:
                if directory.startswith('-'):
                    break
                arguments.append(directory)
            break
        if word.startswith(('--type-dirs=', '--type-dir=')):
            arguments.extend(('--type-dirs', word.partition('=')[2]))
            break
    def refresh() -> wire.AdmitRequest:
        request = client.step_request(arguments, str(source), owner, position.since, '', position.episode, profile, run=run)
        return replace(request, identity=replace(request.identity, job=job, what=what, gate_targets=targets, replaces=replaces))
    return queue_place.RefreshedRequest(refresh)


def _program_grant(command: Sequence[str], source: Path, owner: wire.Owner,
                   position: CopyQueuePosition, run: wire.RunIdentity,
                   targets: placement.GateTargets | None = None,
                   replaces: tuple[wire.RunIdentity, ...] = ()) -> wire.Admitted:
    program = _program_request(command, source, owner, position, run, targets, replaces)
    unit = ''
    def refresh() -> wire.AdmitRequest:
        nonlocal unit
        request = program.refresh()
        unit = request.identity.unit
        return request
    output = client.WaitOutput(team_hint=client.TeamRunsHint(run))
    answer = queue_place.request_place(queue_place.RefreshedRequest(refresh), output)
    if isinstance(answer, wire.Refused):
        raise FirstStepRefused(client.replaced_line(answer.reason, unit) or answer.reason)
    if not isinstance(answer, wire.Admitted):
        raise FirstStepRefused('the caller left before first-step admission', 75)
    output.finished()
    return answer


def run_gate_with_placement(
    run: Callable[[], subprocess.CompletedProcess[str]],
    assignment_file: Path,
    request: wire.PlacementRequest,
    place_again: Callable[[wire.PlacementRequest], None],
    *,
    machine_failure_only: bool = False,
    settlement_request_failure: str = SETTLEMENT_BLOCKED,
) -> subprocess.CompletedProcess[str]:
    """Retry a gate within the scope that owns its original placement request.

    The placement callback installs the new assignment before the next run.
    """
    while True:
        result = run()
        if (not is_gate_placement_exit(result.returncode)
                or machine_failure_only and result.returncode != GATE_MACHINE_FAILURE_STATUS):
            return result
        settlement_failure = SETTLEMENT_BLOCKED
        try:
            previous = read_assignment(assignment_file).assignment
            if not assignment_matches_request(previous, request):
                raise wire.AdmissionUnavailable('the gate assignment does not match the request')
            destination = previous.destination
            if result.returncode == GATE_MACHINE_FAILURE_STATUS and destination.provider != 'scaler':
                return result
            mac_linux = placement.is_saved_gate_guest_destination(destination)
            if destination.provider == "ssh" and not mac_linux:
                return result
            retry_notice = ''
            if result.returncode == GATE_PRELAUNCH_REFUSED_STATUS:
                refusal = read_gate_claim_failure(assignment_file, request)
                settled = client.claim_failure(refusal)
                unconfirmed_start = refusal.reason == MAC_LINUX_START_UNCONFIRMED
                waiting_for_settlement = isinstance(settled.state, placement.CurrentAssignment) and (
                    destination.provider == 'scaler' or
                    (mac_linux and isinstance(settled.permission, placement.PermissionConsumed)))
                closed_as_reported = settled.state == placement.ClosedAssignment(refusal.reason)
                if destination.provider == 'scaler' and isinstance(settled.state, placement.ClosedAssignment):
                    # The worker can save the reason without the prefix that the caller adds.
                    prefix = 'AWS gate took no run. '
                    closed_as_reported = settled.state.reason.removeprefix(prefix) == refusal.reason.removeprefix(prefix)
                # Ask the queue again after a fixed AWS refusal. The queue can grant another target or end the run.
                check_other_targets = destination.provider == 'scaler' and isinstance(settled.retry, placement.DoNotRetry)
                if (settled.assignment != refusal.assignment
                        or not isinstance(settled.permission, (placement.PermissionAvailable, placement.PermissionConsumed))
                        or not isinstance(settled.retry, placement.RetryAt) and not check_other_targets
                        or unconfirmed_start and (not mac_linux or settled.reason
                            or not isinstance(settled.permission, placement.PermissionConsumed))
                        or (not closed_as_reported and not waiting_for_settlement)):
                    raise wire.AdmissionUnavailable('the queue did not permit a retry for the gate attempt')
                if unconfirmed_start:
                    waiting_for_settlement = False
                reason = 'did not answer' if refusal.reason == placement.MAC_LINUX_NO_ANSWER else refusal.reason
                if unconfirmed_start:
                    reason = 'did not confirm a start'
                retry_notice = (f'placement: retry — {destination.host} ({destination.target}) {reason}. '
                                + 'Received a replacement assignment.')
            else:
                settlement_failure = settlement_request_failure
                client.request_settlement(wire.SettlementRequest(previous))
                settlement_failure = SETTLEMENT_BLOCKED
                if mac_linux:
                    return result
                waiting_for_settlement = True
            if mac_linux and waiting_for_settlement:
                print(f'waiting for Mac Linux to confirm the end of attempt {previous.attempt}', flush=True)
            place_again(request)
            replacement = read_assignment(assignment_file).assignment
            if (not assignment_matches_request(replacement, request)
                    or replacement.attempt == previous.attempt):
                raise wire.AdmissionUnavailable('the queue did not provide a replacement assignment')
            if retry_notice:
                print(retry_notice, flush=True)
        except Exception as error:
            if result.returncode in (GATE_MACHINE_FAILURE_STATUS, GATE_UNSETTLED_LAUNCH_STATUS):
                detail = f'{settlement_failure} {error}\n'
                stderr = f'{result.stderr.rstrip()}\n{detail}' if result.stderr else detail
                return subprocess.CompletedProcess(request.constraints.command, result.returncode, result.stdout, stderr)
            if not isinstance(error, (OSError, ValueError, wire.AdmissionUnavailable, FirstStepRefused)):
                raise
            return subprocess.CompletedProcess(request.constraints.command, GATE_PRELAUNCH_REFUSED_STATUS, '',
                                               f'Gate placement blocked. {error}\n')


def assignment_matches_request(assignment: placement.PlacementAssignment, request: wire.PlacementRequest) -> bool:
    destination = assignment.destination
    return (assignment.episode == request.episode and assignment.owner == request.owner
            and assignment.since == request.since and assignment.source_key == request.constraints.source_key
            and assignment.session == request.constraints.session
            and any(candidate.destination.target == destination.target
                    and candidate.destination.provider == destination.provider
                    for candidate in request.constraints.candidates))


def read_gate_claim_failure(assignment_file: Path, request: wire.PlacementRequest) -> wire.ClaimFailure:
    assignment = read_assignment(assignment_file).assignment
    report_file = assignment_file.with_name(assignment_file.name + CLAIM_FAILURE_SUFFIX)
    refusal = wire.parse_request(report_file.read_bytes())
    if (not isinstance(refusal, wire.ClaimFailure) or not refusal.request_id or not refusal.reason
            or refusal.assignment != assignment
            or not assignment_matches_request(assignment, request)):
        raise wire.AdmissionUnavailable('the gate report does not match the assignment')
    return refusal


def canonical_gate_command(command: Sequence[str], source: Path) -> bool:
    """Check for a direct call to the checkout's gate script."""
    program = parse_command_program(command, keep_path=True)
    if isinstance(program, OtherCommand) or Path(command[0]).name in {"bash", "sh"}:
        return False
    root = source.resolve()
    path = root / program[0]
    canonical = root / "scripts/production/gate.py"
    return path == canonical and path.resolve() == canonical


def gate_module_mode_error(*, has_modules: bool, tests_only: bool, affected: bool) -> str:
    """Return the error for named modules in an incompatible gate mode."""
    if has_modules and not (tests_only or affected):
        return "--module needs --tests-only or --affected"
    return ""


def nightly_launch_command(command: Sequence[str]) -> bool:
    """A nightly launcher fetches its test checkout before it requests placement."""
    program = parse_command_program(command)
    if isinstance(program, OtherCommand) or program[0] not in GATE_SCRIPTS:
        return False
    arguments = program[1]
    return '--nightly' in arguments and not any(word == '--nightly-copy-commit'
        or word.startswith('--nightly-copy-commit=') for word in arguments)


def gate_targets(command: Sequence[str], source: Path, requested: str = "", *,
                 registry_default: bool = False, aws_first: bool = True) -> placement.GateTargets:
    """Read the caller's gate targets or the source repository's default."""
    program = parse_command_program(command)
    if isinstance(program, OtherCommand) or program[0] not in GATE_SCRIPTS:
        return placement.GateTargets((), ())
    from scripts.build_targets.gate_targets import (
        NoEnabledTarget, caller_gate_targets, eligible_gate_targets, uses_parent_reservation,
    )

    arguments = tuple(command)
    if uses_parent_reservation(arguments):
        return placement.GateTargets((), ())
    registry_default = registry_default or '--nightly' in program[1]
    pin = None if registry_default else _gate_pin_module().command_pin(arguments)
    names = '' if registry_default else requested or os.environ.get('BUILDLOG_GATE_TARGETS', '')
    if names:
        selected = caller_gate_targets(tuple(dict.fromkeys(name for value in names.split(',') if (name := value.strip()))))
    else:
        try:
            eligible = eligible_gate_targets(source, arguments, aws_first=aws_first,
                                             keep_closed=pin is None or not pin.pinned)
        except conf.Unusable as error:
            raise FirstStepRefused(str(error)) from error
        if isinstance(eligible, NoEnabledTarget):
            raise FirstStepRefused(eligible.reason)
        selected = eligible
    return selected if pin is None or not pin.pinned else pinned_gate_targets(selected, pin)


def pinned_gate_targets(selected: placement.GateTargets, pin: RunPin) -> placement.GateTargets:
    """Keep only the AWS targets for a pinned run, or refuse a pin that no AWS target can take (List 931)."""
    from scripts.build_targets.gate_targets import caller_gate_registry, is_gate_scaler

    if (refusal := _gate_pin_module().read_pin_refusal(pin)) is not None:
        raise FirstStepRefused(refusal)
    reason = f'gate.py {pin.words()} runs only on AWS'
    scaler_names = {target.name for target in caller_gate_registry() if is_gate_scaler(target)}
    names = tuple(name for name in selected.names if name in scaler_names)
    if not names:
        detail = dict(selected.exclusions).get(placement.SCALER_GATE_REASON_LABEL, 'AWS is not a target of this run')
        raise FirstStepRefused(f"{reason}: {detail}")
    return selected.restrict(names, reason, retained_labels=frozenset({placement.SCALER_GATE_REASON_LABEL}))


def local_gate_name() -> str:
    """Read the local provider or refuse the gate with the registry error."""
    from scripts.build_targets import gate_targets as gate_selection

    try:
        return gate_selection.local_gate_name()
    except conf.Unusable as error:
        raise FirstStepRefused(str(error)) from error


def restrict_local_gate_targets(targets: placement.GateTargets, flag: str) -> placement.GateTargets:
    """Require the configured local provider for a local-only gate."""
    from scripts.build_targets.gate_targets import local_only_reason

    local = local_gate_name()
    reason = local_only_reason(flag, local)
    if local not in targets.names:
        raise FirstStepRefused(reason)
    return targets.restrict((local,), reason, retained_labels=frozenset({placement.LOCAL_GATE_REASON_LABEL}))


@contextmanager
def report_parent_gate_targets(parent: client.OuterReservation) -> Generator[None]:
    """Publish the targets while the gate runs under its parent reservation."""
    from scripts.build_targets.gate_targets import PARENT_RESERVATION

    marker = os.environ.get(client.RESERVED_STEP_ENV, "").split("\t")
    with ExitStack() as scope:
        if len(marker) >= 3 and marker[0] == parent.reservation:
            _, _, _, *resources = marker
            path = ((resources[0] or DEFAULT_ADMISSION_SOCKET) if resources
                    else str(wire.admission_socket_path()))
            try:
                connection = scope.enter_context(socket(AF_UNIX, SOCK_STREAM))
                connection.settimeout(records.read_memory_config(report=False).query_timeout_seconds)
                connection.connect(str(path))
                try:
                    local = local_gate_name()
                except FirstStepRefused:
                    local = placement.LOCAL_GATE_REASON_LABEL
                targets = placement.GateTargets((), ()).restrict((local,), PARENT_RESERVATION,
                    retained_labels=frozenset({placement.LOCAL_GATE_REASON_LABEL}))
                request = ParentGateTargets(parent.reservation, targets)
                connection.sendall(wire.encode_request(request).encode())
                with connection.makefile("rb") as stream:
                    if not isinstance(wire.parse_reply(stream.readline()), wire.Ok):
                        scope.close()
            except (OSError, ValueError):
                scope.close()
        yield


def _gate_placement_command(command: Sequence[str]) -> tuple[str, ...]:
    """Remove box type and region pins from a nightly placement request."""
    program = parse_command_program(command)
    if isinstance(program, OtherCommand) or '--nightly' not in program[1]:
        return tuple(command)
    pins = _gate_pin_module()
    flags = (pins.BOX_TYPE_FLAG, pins.REGION_FLAG)
    words = iter(command)
    arguments: list[str] = []
    for word in words:
        name, equals, _ = word.partition('=')
        if name in flags:
            if not equals:
                _ = next(words, None)
        else:
            arguments.append(word)
    return tuple(arguments)


def _gate_request(command: Sequence[str], source: Path, targets: placement.GateTargets,
                  owner: wire.Owner, position: CopyQueuePosition, run: wire.RunIdentity,
                  sidecar: Path, replaces: tuple[wire.RunIdentity, ...] = ()) -> wire.PlacementRequest:
    from scripts.build_targets.gate_targets import is_gate_scaler, local_only_flag, scaler_candidate

    arguments = _gate_placement_command(command)
    if (flag := local_only_flag(arguments)) is not None:
        targets = restrict_local_gate_targets(targets, flag)
    local = replace(_program_request(command, source, owner, position, run, replaces=replaces).refresh(), sidecar=str(sidecar),
                    trace_sampling=wire.ProcessTreeTraceSampling())
    tree_key = treekey.tree_key(str(source))
    source_key = (execution_identity.SourceKeyKnown(tree_key) if tree_key
                  else execution_identity.SourceKeyUnavailable('source key is unavailable'))
    session = claim_state.submitting_session(claim_state.CALLING_SESSION)
    # Keep the registry order when more than one named target can start.
    registry = conf.read("build_targets")
    configured = target_config.read_registered_targets(purpose=target_config.RegistryRead.PLACEMENT,
                                                        configuration=registry)
    ordered_names = dict.fromkeys((*(target.name for target in configured if target.name in targets.names), *targets.names))
    builder = client.placement_constraint_builder()
    scalers = {target.name: target for target in configured if isinstance(target, target_config.ScalerTarget)}
    candidates: list[placement.PlacementCandidate] = []
    for name in ordered_names:
        if name in scalers:
            named = (scaler_candidate(registry, scalers[name]),)
        else:
            fixed = builder(source, '', 'final', arguments, session, source_key, target_config.ANY_ELIGIBLE_TARGET,
                Pinned(name), writes_tree=False)
            named = tuple(candidate for candidate in fixed.candidates if candidate.destination.target == name)
        if not named:
            raise FirstStepRefused(f'gate target {name} is not configured')
        candidates.extend(named)
    constraints = placement.PlacementConstraints(source_key, arguments, str(source), '', session,
        tuple(candidates), command_kind='final')
    has_scaler = any(is_gate_scaler(scalers[name]) for name in ordered_names if name in scalers)
    exclusions = tuple((label, reason) for label, reason in targets.exclusions
                       if label != placement.SCALER_GATE_REASON_LABEL or not has_scaler)
    identity = replace(local.identity, gate_targets=replace(targets, names=tuple(ordered_names), exclusions=exclusions))
    route = (target_config.PinnedTarget(targets.names[0]) if len(targets.names) == 1
             else target_config.ANY_ELIGIBLE_TARGET)
    return wire.PlacementRequest(position.episode, placement.SubmittingOwner(store.host_name(), owner.pid, owner.start_time),
        position.since, local.profile, constraints, identity=identity, run=local.run, route=route,
        local=queue_place.local_context(local))


def source_mismatch(assignment: placement.PlacementAssignment, source: Path) -> str | None:
    """Check the current checkout against the assignment source key.

    A mismatch gives both keys and the read result, so the refusal saves them; a match gives None.
    """
    key = treekey.tree_key(str(source))
    if key is not None and assignment.source_key == execution_identity.SourceKeyKnown(key):
        return None
    placed = assignment.source_key
    placed_text = (f'placement key {placed.key}' if isinstance(placed, execution_identity.SourceKeyKnown)
                   else f'placement key unavailable ({placed.reason})')
    read_text = f'checkout key {key}' if key is not None else 'checkout key read failed'
    return f'{placed_text}, {read_text}'


def checked_gate_assignment(command: Sequence[str], source: Path, file: Path, targets: tuple[str, ...]
                            ) -> wire.Assignment | wire.LocalPlacementGranted:
    """Check that a live wrapper owns the current assignment for this gate."""
    from scripts.build_hold import build_hold

    grant = read_assignment(file)
    assignment = grant.assignment
    owner = assignment.owner
    pid = os.getpid()
    if assignment.episode != os.environ.get('BUILDLOG_PLACEMENT_EPISODE'):
        raise FirstStepRefused('the placement episode does not match the assignment file')
    caller = build_hold.ProcessIdentity(owner.pid, owner.start_time)
    if owner.host != store.host_name() or caller not in build_hold.caller_processes(build_hold.PROC_ROOT, pid):
        raise FirstStepRefused('the placement owner is not this process or a live ancestor')
    if owner.pid != pid and command_job(command) != gate_job_from_process(
            'gate', build_hold.PROC_ROOT / str(owner.pid), start_time=owner.start_time):
        raise FirstStepRefused('the placement owner has a different gate job')
    if targets and assignment.destination.target not in targets:
        raise FirstStepRefused('the placement target is outside the caller target list')
    if (mismatch := source_mismatch(assignment, source)) is not None:
        raise FirstStepRefused(f'the requested source does not match the placement source: {mismatch}')
    status = client.placement_status(assignment.episode, assignment.attempt).status
    if (not isinstance(status, KnownPlacementStatus) or status.assignment != assignment
            or not isinstance(status.state, placement.CurrentAssignment)):
        raise FirstStepRefused('the placement assignment is no longer current')
    return grant


@contextmanager
def admitted_run(command: Sequence[str], source: Path, *,
                 targets: placement.GateTargets | tuple[str, ...] | None = None,
                 place_unnamed_gate: bool = True,
                 inherit_placement: bool = True,
                 replaces: tuple[wire.RunIdentity, ...] = ()) -> Generator[FirstStepAdmission]:
    """Admit the first step before any caller takes or prepares a copy.

    replaces names waiting runs of the caller's unit; this run takes the earliest of their places (List 590).
    """
    gate = command_program(command) in GATE_SCRIPTS
    from scripts.build_targets.gate_targets import caller_gate_targets, is_claude_gate_source, local_only_flag

    selection = caller_gate_targets(targets) if isinstance(targets, tuple) else targets
    names = selection.names if selection is not None else ()
    if names and not gate:
        raise FirstStepRefused('named gate targets require a gate command')
    if gate and not PROC_ROOT.is_dir():
        raise FirstStepRefused('gate.py runs only on Linux; this host has no /proc')
    inherited = (os.environ.get('BUILDLOG_PLACEMENT_FILE')
                 if gate and inherit_placement and not nightly_launch_command(command) else None)
    if inherited is not None:
        try:
            file = Path(inherited)
            grant = checked_gate_assignment(command, source, file, names)
        except (OSError, ValueError, wire.AdmissionUnavailable) as error:
            raise FirstStepRefused(str(error)) from error
        assignment = grant.assignment
        yield FirstStepAdmission(CopyQueuePosition(assignment.episode, assignment.since), InheritedGatePlacement(grant), file)
        return
    if gate and place_unnamed_gate and not names:
        selection = gate_targets(command, source)
        if not selection.names and local_only_flag(tuple(command)) is not None and is_claude_gate_source(source):
            selection = replace(selection, names=(local_gate_name(),))
    start = records.process_start_time(os.getpid())
    if start is None:
        raise FirstStepRefused('the command has no live process identity')
    owner = wire.Owner(os.getpid(), start)
    run = wire.RunIdentity(owner.pid, owner.start_time)
    position = CopyQueuePosition(uuid4().hex, time.time())
    keys = ('BUILDLOG_RUN', 'BUILDLOG_FIRST_STEP_ASSIGNMENT', 'BUILDLOG_FIRST_STEP_ROUTE',
            'BUILDLOG_FIRST_STEP_SINCE', 'BUILDLOG_PLACEMENT_FILE', 'BUILDLOG_PLACEMENT_EPISODE',
            'BUILDLOG_PLACEMENT_SIDECAR',
            'BUILDLOG_PREPARED_COPY', 'UNIT_DETACHED_RUN')
    previous = {key: os.environ.get(key) for key in keys}
    os.environ['BUILDLOG_RUN'] = f'{owner.pid}:{owner.start_time}'
    os.environ['UNIT_DETACHED_RUN'] = '1'
    for key in ('BUILDLOG_FIRST_STEP_ASSIGNMENT', 'BUILDLOG_FIRST_STEP_ROUTE',
                'BUILDLOG_FIRST_STEP_SINCE', 'BUILDLOG_PREPARED_COPY'):
        _ = os.environ.pop(key, None)
    if gate:
        _ = os.environ.pop('BUILDLOG_PLACEMENT_FILE', None)
        _ = os.environ.pop('BUILDLOG_PLACEMENT_EPISODE', None)
        _ = os.environ.pop('BUILDLOG_PLACEMENT_SIDECAR', None)
    try:
        with ExitStack() as cleanup:
            folder = cleanup.enter_context(build_folders.tool_folder('copies-admission'))
            assignment_file = folder / 'assignment.json'
            verify = verify_command(command)
            grant: wire.Admitted | wire.LocalPlacementGranted | wire.Assignment | GatePlacement
            if isinstance(verify, VerifyCommand):
                request = _verify_request(verify, source, folder, owner, position)
                request = replace(request, identity=replace(request.identity, replaces=replaces))
                grant = _placement_grant(request)
            elif selection is not None and selection.names:
                gate_request = _gate_request(command, source, selection, owner, position, run,
                                             folder / 'placement.cgroup', replaces)
                grant = OwnedGatePlacement(_placement_grant(gate_request), gate_request)
            else:
                grant = _program_grant(command, source, owner, position, run, selection if gate else None, replaces)
            admitted = FirstStepAdmission(position, grant, assignment_file)
            try:
                if isinstance(grant, OwnedGatePlacement):
                    client.write_assignment(assignment_file, grant.grant)
                elif isinstance(grant, (wire.LocalPlacementGranted, wire.Assignment)):
                    client.write_assignment(assignment_file, grant)
                yield admitted
            finally:
                if admitted.preserve_exit_status:
                    close_gate_preserving_status(admitted.close)
                    close_gate_preserving_status(cleanup.close)
                else:
                    admitted.close()
    except wire.AdmissionUnavailable as error:
        raise FirstStepRefused(str(error)) from error
    finally:
        for key, value in previous.items():
            if value is None:
                _ = os.environ.pop(key, None)
            else:
                os.environ[key] = value
