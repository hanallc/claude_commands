"""Select the default build targets for an unassigned gate."""
from collections.abc import Sequence
from dataclasses import dataclass, replace
from pathlib import Path

from scripts.aws_target import gate_pin
from scripts.build_hold.owning_session import NoOwningSession
from scripts.build_queue import admission_protocol as wire, execution_identity, placement
from scripts.build_queue.admission_client import OuterReservation, outer_reservation, placement_constraint_builder
from scripts.build_queue.execution_identity import SourceIdentity
from scripts.build_queue.placement import SubmittingSession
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
# gate.py and copies.py send the no-handoff fact for a gate without a prepared handoff (L2760 C2).
NO_HANDOFF_REASON = "a gate without a prepared handoff runs only on natedev or mac-linux"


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


def aws_first_holds(registry: conf.ConfigRead, asked: wire.AskedMachines | wire.NoAskedMachine,
                    scalers: Sequence[str]) -> bool:
    """A Claude gate waits for AWS while one of its AWS targets is on (List 2521); a gate that asked for machines keeps them.

    The asked field alone says whether the caller chose the targets (List 2760).
    """
    if isinstance(asked, wire.AskedMachines):
        return False
    try:
        return any(isinstance(configured_scaler_gate(registry, name).eligibility, placement.AllowedHost)
                   for name in scalers)
    except conf.Unusable:
        return False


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


def aws_only_targets(selected: placement.GateTargets, pin: gate_pin.GatePin) -> placement.GateTargets | str:
    """Keep only the AWS targets for a pinned run, or the reason that no AWS target can take the pin (List 931)."""
    if (refusal := gate_pin.read_pin_refusal(pin)) is not None:
        return refusal
    reason = f"gate.py {pin.words()} runs only on AWS"
    previous = dict(selected.exclusions)
    names = tuple(name for name in selected.names if gate_target_kind(name) not in ("natedev", "mac-linux"))
    if not names:
        return f"{reason}: {previous.get('aws', 'AWS is not a target of this run')}"
    return placement.GateTargets(names, tuple((machine, previous.get(machine, reason))
        for machine in placement.GATE_MACHINES if machine != "aws"), selected.caller_supplied)


def gate_placement(source: Path, command: tuple[str, ...], targets: placement.GateTargets, session: SubmittingSession,
                   source_key: SourceIdentity
                   ) -> tuple[tuple[placement.PlacementCandidate, ...], placement.GateTargets] | str:
    """The candidates of each gate target in registry order, and the targets they keep, or the reason of a missing target."""
    registry = conf.read("build_targets")
    configured = target_config.read_registered_targets(purpose=target_config.RegistryRead.PLACEMENT,
                                                       configuration=registry)
    # Keep the registry order when more than one named target can start.
    ordered_names = dict.fromkeys((*(target.name for target in configured if target.name in targets.names), *targets.names))
    builder = placement_constraint_builder()
    scalers = {target.name: target for target in configured if isinstance(target, target_config.ScalerTarget)}
    candidates: list[placement.PlacementCandidate] = []
    for name in ordered_names:
        if name in scalers:
            named = (requested_scaler_candidate(registry, scalers[name]),)
        else:
            fixed = builder(source, "", "final", command, session, source_key, target_config.ANY_ELIGIBLE_TARGET,
                Pinned(name), writes_tree=False)
            named = tuple(candidate for candidate in fixed.candidates if candidate.destination.target == name)
        if not named:
            return f"gate target {name} is not configured"
        candidates.extend(named)
    has_scaler = any(candidate.destination.provider == "scaler" for candidate in candidates)
    exclusions = tuple((machine, reason) for machine, reason in targets.exclusions if machine != "aws" or not has_scaler)
    return tuple(candidates), replace(targets, names=tuple(ordered_names), exclusions=exclusions)


def queue_gate_request(request: wire.PlacementRequest) -> wire.PlacementRequest | str:
    """The gate with the targets and candidates of the queue's own configuration, or the reason it has none (List 2760).

    The asked field gives the caller's own targets. With none, the queue reads the enabled targets.
    The aws_only pin keeps only AWS. A local-only gate keeps natedev with the exclusions that its client sent.
    A gate under its parent's reservation keeps no target, as its client sent it.
    A no-handoff gate keeps only natedev and mac-linux, because only they run a gate without a prepared handoff.
    """
    targets, constraints, identity = request.identity.gate_targets, request.constraints, request.identity
    if targets is None or isinstance(identity.reservation, wire.ParentReservation):
        return request
    source = Path(constraints.repository)
    if "local-only" in identity.facts:
        selected = placement.GateTargets(("natedev",), targets.exclusions)
    elif isinstance(identity.asked, wire.AskedMachines):
        selected = caller_gate_targets(identity.asked.names)
    else:
        try:
            eligible = eligible_gate_targets(source, constraints.command)
        except (OSError, conf.Unusable) as error:
            return f"the queue cannot read the gate targets: {error}"
        if isinstance(eligible, NoEnabledTarget):
            return eligible.reason
        selected = eligible
    if "no-handoff" in identity.facts:
        direct = tuple(name for name in selected.names if gate_target_kind(name) in ("natedev", "mac-linux"))
        if not direct:
            return NO_HANDOFF_REASON.capitalize()
        selected = selected.restrict(direct, NO_HANDOFF_REASON)
    if constraints.aws_only.pinned:
        pinned = aws_only_targets(selected, constraints.aws_only)
        if isinstance(pinned, str):
            return pinned
        selected = pinned
    try:
        built = gate_placement(source, constraints.command, selected, constraints.session, constraints.source_key)
    except (OSError, conf.Unusable) as error:
        return f"the queue cannot read the gate targets: {error}"
    if isinstance(built, str):
        return built
    candidates, selected = built
    return replace(request, constraints=replace(constraints, candidates=candidates),
                   identity=replace(identity, gate_targets=selected))
