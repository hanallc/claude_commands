"""Select the default build targets for an unassigned gate."""
from collections.abc import Sequence
from dataclasses import dataclass, replace
from pathlib import Path

from scripts.build_hold.owning_session import NoOwningSession
from scripts.build_queue import admission_protocol as wire, execution_identity, placement
from scripts.build_queue.admission_client import OuterReservation, outer_reservation, placement_constraint_builder
from scripts.build_targets import target_config
from scripts.direct.step_selection import Pinned
from scripts.lib import build_folders, conf
from scripts.lib.build_steps import (
    OtherCommand, StepJob, command_job, gate_natedev_only_flag, gate_target_kind, parse_command_program,
)
from scripts.mac_test.claim_state import WHOLE_MAC

PARENT_RESERVATION = "runs on the machine of its main run"
# A switched-off scaler stays in a gate request; the queue reads its switch at each pass.
SWITCH_OFF_REASONS = ("off", placement.CLOUD_GATE_OFF_REASON)
TARGET_NOT_CONFIGURED = "the target is not configured"
# List 2521: natedev and Mac Linux take Claude gates only while AWS is off. nate rejected the short form (Dec 9 15:30),
# so the wait note keeps the text it had before the per-pass rule.
AWS_FIRST_REASON = "AWS is on; natedev and Mac Linux take Claude gates only while AWS is off"
# Dec 9: a gate asked before the queue applied AWS first kept this exclusion and had no natedev or Mac Linux candidate.
KEPT_AWS_FIRST_REASON = "AWS is on; natedev and Mac Linux take Claude gates only while AWS is off"


SSH_CONNECT_TIMEOUT_SECONDS = 8
SSH_OPTIONS = ("-T", "-o", "BatchMode=yes", "-o", "StrictHostKeyChecking=yes", "-o", "ForwardAgent=no")


@dataclass(frozen=True)
class NoEnabledTarget:
    """No enabled target can run the requested Claude gate."""

    reason: str = "No enabled build target can run this Claude gate. Check enabled.* in build_targets.conf."


def parent_reservation(command: tuple[str, ...]) -> wire.ParentReservation | wire.NoParentReservation:
    """The parent reservation of a nested named module, from the reserved-step marker (List 2760)."""
    job = command_job(command)
    parent = outer_reservation(match_cpu_pool=True) if isinstance(job, StepJob) and job.step == "test-modules" else None
    return wire.ParentReservation(parent.reservation) if isinstance(parent, OuterReservation) else wire.NO_PARENT_RESERVATION


def scaler_gate_exclusion(registry: conf.ConfigRead, target: target_config.ScalerTarget) -> str:
    """Read the reason when a scaler cannot start a gate."""
    from scripts.aws_target.config import AwsOn, cloud_gate_launch_switch, cloud_gate_off_reason

    try:
        if not target_config.target_enabled(registry, target.name, missing=conf.UseConfiguredValue.CURRENT):
            return target_config.CLOUD_GATE_OFF_REASON
    except conf.Unusable as error:
        return str(error)
    switch = cloud_gate_launch_switch(registry, target.name)
    return "" if isinstance(switch, AwsOn) else cloud_gate_off_reason(switch)


def scaler_candidate(registry: conf.ConfigRead, target: target_config.ScalerTarget) -> placement.PlacementCandidate:
    destination = placement.PlacementDestination("scaler", target.name, target.name, WHOLE_MAC)
    reason = scaler_gate_exclusion(registry, target)
    return placement.PlacementCandidate(destination,
        placement.FixedExclusion(reason) if reason else placement.AllowedHost(),
        placement.ExplicitProviderSettings(target.settings))


def requested_scaler_candidate(registry: conf.ConfigRead, target: target_config.ScalerTarget
                               ) -> placement.PlacementCandidate:
    """A gate request carries a switched-off scaler too; each queue pass reads the switch."""
    candidate = scaler_candidate(registry, target)
    if isinstance(candidate.eligibility, placement.FixedExclusion) and candidate.eligibility.reason in SWITCH_OFF_REASONS:
        return replace(candidate, eligibility=placement.AllowedHost())
    return candidate


def configured_scaler_gate(registry: conf.ConfigRead, name: str) -> placement.PlacementCandidate:
    """Read the named scaler in the current registry."""
    for target in target_config.read_registered_targets(selected=name,
            purpose=target_config.RegistryRead.PLACEMENT, configuration=registry):
        if isinstance(target, target_config.ScalerTarget):
            return scaler_candidate(registry, target)
    raise conf.Unusable(f"The scaler {name} is absent from the target registry")


def aws_first_holds(registry: conf.ConfigRead, targets: placement.GateTargets, scalers: Sequence[str]) -> bool:
    """A Claude gate waits for AWS while one of its AWS targets is on (List 2521); a caller's own targets are kept."""
    if targets.caller_supplied:
        return False
    try:
        return any(isinstance(configured_scaler_gate(registry, name).eligibility, placement.AllowedHost)
                   for name in scalers)
    except conf.Unusable:
        return False


def with_current_gate_targets(request: wire.PlacementRequest) -> wire.PlacementRequest:
    """Give a gate asked before Dec 9 every target that its request left out for a switch.

    A request asked while AWS was on lacks natedev and Mac Linux; one asked while AWS was off lacks AWS.
    Each pass then reads the live switches, so the placement and the Because text never use a kept reading.
    """
    targets = request.identity.gate_targets
    if targets is None or targets.caller_supplied:
        return request
    constraints = request.constraints
    has_scaler = any(candidate.destination.provider == "scaler" for candidate in constraints.candidates)

    def switch_reading(machine: str, reason: str) -> bool:
        return reason == KEPT_AWS_FIRST_REASON or (machine == "aws" and reason in SWITCH_OFF_REASONS and not has_scaler)

    kept = tuple(machine for machine, reason in targets.exclusions if switch_reading(machine, reason))
    if not kept:
        return request
    present = {candidate.destination.target for candidate in constraints.candidates}
    added: list[placement.PlacementCandidate] = []
    builder = placement_constraint_builder()
    names = list(targets.names)
    try:
        if "aws" in kept:
            registry = conf.read("build_targets")
            scalers = tuple(requested_scaler_candidate(registry, target) for target in
                target_config.read_registered_targets(purpose=target_config.RegistryRead.PLACEMENT, configuration=registry)
                if isinstance(target, target_config.ScalerTarget))
            added.extend(scalers)
            names[:0] = [candidate.destination.target for candidate in scalers]
        for name in (machine for machine in kept if machine != "aws" and machine not in present):
            fixed = builder(Path(constraints.repository), "", "final", constraints.command, constraints.session,
                constraints.source_key, target_config.ANY_ELIGIBLE_TARGET, Pinned(name), writes_tree=False)
            added.extend(candidate for candidate in fixed.candidates if candidate.destination.target == name)
    except (OSError, conf.Unusable):
        return request
    selection = replace(targets, names=tuple(dict.fromkeys((*names, *(machine for machine in kept if machine != "aws")))),
        exclusions=tuple(item for item in targets.exclusions if item[0] not in kept))
    scalers_first = sorted((*constraints.candidates, *added), key=lambda candidate: candidate.destination.provider != "scaler")
    return replace(request, constraints=replace(constraints, candidates=tuple(scalers_first)),
                   identity=replace(request.identity, gate_targets=selection))


def natedev_only_flag(command: tuple[str, ...]) -> str | None:
    program = parse_command_program(command)
    return None if isinstance(program, OtherCommand) else gate_natedev_only_flag(program[1])


def home_only_reason(flag: str) -> str:
    return f"gate.py {flag} runs only on natedev"


def caller_gate_targets(names: tuple[str, ...]) -> placement.GateTargets:
    machines = set(names)
    if "aws" not in machines and machines.difference(placement.GATE_MACHINES):
        try:
            configured = target_config.read_registered_targets(purpose=target_config.RegistryRead.PLACEMENT)
        except (OSError, conf.Unusable):
            configured = ()
        if any(isinstance(target, target_config.ScalerTarget) and target.name in machines for target in configured):
            machines.add("aws")
    return placement.GateTargets(names, tuple((machine, placement.GATE_CALLER_EXCLUSION)
        for machine in placement.GATE_MACHINES if machine not in machines), caller_supplied=True)


def is_claude_gate_source(repo_root: Path) -> bool:
    try:
        return build_folders.repo_word(repo_root) == "claude"
    except build_folders.InvalidFolderForm:
        return False


def eligible_gate_targets(repo_root: Path, command: tuple[str, ...]) -> placement.GateTargets | NoEnabledTarget:
    """Select the enabled targets that can run a Claude gate.

    The queue applies the AWS-first rule (List 2521) at each pass from the live switch, so a request keeps every target.
    """
    if (flag := natedev_only_flag(command)) is not None:
        return placement.GateTargets((), tuple((machine, home_only_reason(flag))
            for machine in placement.GATE_MACHINES if machine != "natedev"))
    if not is_claude_gate_source(repo_root):
        return placement.GateTargets((), tuple((machine, "repo") for machine in placement.GATE_MACHINES))
    registry = conf.read("build_targets")
    builder = placement_constraint_builder()
    names: list[str] = []
    configuration_errors: list[str] = []
    eligible: set[str] = set()
    configured = target_config.read_registered_targets(purpose=target_config.RegistryRead.PLACEMENT,
                                                       configuration=registry)
    entries = {name.strip() for name in registry.text("targets").split(",")}
    reasons = {machine: placement.TARGET_READING_UNAVAILABLE if machine in entries else TARGET_NOT_CONFIGURED
               for machine in placement.GATE_MACHINES}
    for target in configured:
        if isinstance(target, target_config.ScalerTarget):
            if (reason := scaler_gate_exclusion(registry, target)) and reason not in SWITCH_OFF_REASONS:
                reasons["aws"] = reason
                configuration_errors.append(reason)
            else:
                names.append(target.name)
                eligible.add("aws")
            continue
        kind = gate_target_kind(target.name)
        if kind is None:
            continue
        try:
            limit = target_config.enabled_lane_limit(registry, target.name, "claude_commands", required=True)
        except conf.Unusable as error:
            reasons[kind] = str(error)
            configuration_errors.append(str(error))
            continue
        if isinstance(limit, target_config.ClosedLane):
            reasons[kind] = "off"
            continue
        fixed = builder(repo_root, "", "final", command, NoOwningSession(),
            execution_identity.SourceKeyUnavailable("candidate check"), target_config.ANY_ELIGIBLE_TARGET,
            Pinned(target.name), writes_tree=False)
        for candidate in fixed.candidates:
            if candidate.destination.target != target.name:
                continue
            if isinstance(candidate.eligibility, placement.AllowedHost):
                names.append(target.name)
                if kind != "aws":
                    eligible.add(kind)
                break
            reasons[kind] = candidate.eligibility.reason
    if not names:
        return NoEnabledTarget(". ".join(configuration_errors)) if configuration_errors else NoEnabledTarget()
    return placement.GateTargets(tuple(names), tuple((machine, reason)
        for machine, reason in reasons.items() if machine not in eligible))
