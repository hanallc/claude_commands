"""Select the default build targets for an unassigned gate."""
from dataclasses import dataclass, replace
from pathlib import Path
from collections.abc import Sequence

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
    OtherCommand, StepJob, command_job, gate_local_only_flag, parse_command_program,
)
from scripts.mac_test.claim_state import WHOLE_MAC

PARENT_RESERVATION = "runs on the machine of its main run"
SWITCH_OFF_REASONS = ("off", placement.CLOUD_GATE_OFF_REASON)
TARGET_NOT_CONFIGURED = "the target is not configured"
# List 2521 uses this reason for AWS-first waits.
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


def is_gate_scaler(registry: conf.ConfigRead, target: target_config.RegisteredTarget) -> bool:
    """A scaler can take Claude gates when its registry entry has a Claude lane."""
    return (isinstance(target, target_config.ScalerTarget)
            and not target_config.lane_key_is_missing(registry, target_config.lane_key(target.name, "claude_commands")))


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
    """Check whether the AWS provider can take a new request for this target."""
    reason = (scaler_gate_exclusion(registry, target) if is_gate_scaler(registry, target)
              else f"The AWS gate provider does not own the {target.name} target")
    return _scaler_candidate(target, reason)


def _scaler_candidate(target: target_config.ScalerTarget, reason: str) -> placement.PlacementCandidate:
    destination = placement.PlacementDestination("scaler", target.name, target.name, WHOLE_MAC)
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
    """Read the live registry for an existing placement candidate or assignment."""
    for target in target_config.read_registered_targets(selected=name,
            purpose=target_config.RegistryRead.PLACEMENT, configuration=registry):
        if isinstance(target, target_config.ScalerTarget):
            return _scaler_candidate(target, scaler_gate_exclusion(registry, target))
    raise conf.Unusable(f"The scaler {name} is absent from the target registry")


def gate_scalers(registry: conf.ConfigRead) -> tuple[target_config.ScalerTarget, ...]:
    """Find the configured scalers that have a Claude gate lane."""
    return tuple(target for target in target_config.read_registered_targets(
        purpose=target_config.RegistryRead.PLACEMENT, configuration=registry)
        if isinstance(target, target_config.ScalerTarget) and is_gate_scaler(registry, target))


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


def local_only_flag(command: tuple[str, ...]) -> str | None:
    program = parse_command_program(command)
    return None if isinstance(program, OtherCommand) else gate_local_only_flag(program[1])


def local_gate_name() -> str:
    """Name the configured local provider for a gate that runs here."""
    registry = target_config.read_registry(repository_if_fixture_missing=True)
    return target_config.local_gate_target(registry).name


def local_only_reason(flag: str, local_name: str) -> str:
    return f"gate.py {flag} runs only on {local_name}"


def gate_reason_label(registry: conf.ConfigRead, target: target_config.RegisteredTarget) -> str | None:
    """Label each provider that can run a gate in saved records."""
    match target:
        case target_config.LocalTarget():
            return placement.LOCAL_GATE_REASON_LABEL
        case target_config.ScalerTarget():
            return placement.SCALER_GATE_REASON_LABEL if is_gate_scaler(registry, target) else None
        # Other SSH targets do not implement the guest launch and settlement protocol.
        case target_config.SshTarget():
            return placement.GUEST_GATE_REASON_LABEL if target_config.is_gate_guest(target) else None


def caller_gate_registry(registry: conf.ConfigRead) -> tuple[target_config.RegisteredTarget, ...]:
    """Read the provider types for a caller's target names."""
    try:
        return target_config.read_registered_targets(purpose=target_config.RegistryRead.PLACEMENT,
                                                     configuration=registry)
    except (OSError, conf.Unusable):
        return ()


def direct_gate_targets(names: tuple[str, ...] | None = None, *,
                        registry: conf.ConfigRead | None = None) -> tuple[str, ...]:
    """Read the local and guest targets that can run a gate without a prepared handoff."""
    if registry is None:
        registry = target_config.read_registry(repository_if_fixture_missing=True)
    configured = caller_gate_registry(registry)
    local = tuple(target.name for target in configured if isinstance(target, target_config.LocalTarget))
    guests = tuple(target.name for target in configured if target_config.is_gate_guest(target))
    direct = local + guests
    return direct if names is None else tuple(name for name in names if name in direct)


def gate_reason_labels(names: tuple[str, ...]) -> frozenset[str]:
    """Return the reason labels for the named targets in the registry."""
    registry = target_config.read_registry(repository_if_fixture_missing=True)
    return frozenset(label for target in caller_gate_registry(registry) if target.name in names
                     if (label := gate_reason_label(registry, target)) is not None)


def caller_gate_targets(names: tuple[str, ...]) -> placement.GateTargets:
    return placement.GateTargets((), (), caller_supplied=True).restrict(names, placement.GATE_CALLER_EXCLUSION,
                                                                       retained_labels=gate_reason_labels(names))


def is_claude_gate_source(repo_root: Path) -> bool:
    try:
        return build_folders.repo_word(repo_root) == "claude"
    except build_folders.InvalidFolderForm:
        return False


def eligible_gate_targets(repo_root: Path, command: tuple[str, ...]) -> placement.GateTargets | NoEnabledTarget:
    """Keep configured gate targets even when their switches are off."""
    if (flag := local_only_flag(command)) is not None:
        return placement.GateTargets((), ()).restrict((), local_only_reason(flag, local_gate_name()),
            retained_labels=frozenset({placement.LOCAL_GATE_REASON_LABEL}))
    if not is_claude_gate_source(repo_root):
        return placement.GateTargets((), ()).restrict((), "repo", retained_labels=frozenset())
    registry = conf.read("build_targets")
    builder = placement_constraint_builder()
    names: list[str] = []
    configuration_errors: list[str] = []
    available = False
    configured = target_config.read_registered_targets(purpose=target_config.RegistryRead.STRICT_PLACEMENT,
                                                       configuration=registry)
    labels = {label for target in configured if (label := gate_reason_label(registry, target)) is not None}
    reasons = {label: placement.TARGET_READING_UNAVAILABLE if label in labels else TARGET_NOT_CONFIGURED
               for label in placement.GATE_REASON_LABELS}
    for target in configured:
        label = gate_reason_label(registry, target)
        if label is None:
            continue
        if isinstance(target, target_config.ScalerTarget):
            reason = scaler_gate_exclusion(registry, target)
            if reason and reason not in SWITCH_OFF_REASONS:
                reasons[label] = reason
                configuration_errors.append(reason)
                continue
            names.append(target.name)
            _ = reasons.pop(label, None)
            available = available or not reason
            continue
        try:
            limit = target_config.enabled_lane_limit(registry, target.name, "claude_commands", required=True)
        except conf.Unusable as error:
            reasons[label] = str(error)
            configuration_errors.append(str(error))
            continue
        fixed = builder(repo_root, "", "final", command, NoOwningSession(),
            execution_identity.SourceKeyUnavailable("candidate check"), target_config.ANY_ELIGIBLE_TARGET,
            Pinned(target.name), writes_tree=False)
        for candidate in fixed.candidates:
            if candidate.destination.target != target.name:
                continue
            if isinstance(candidate.eligibility, placement.AllowedHost):
                names.append(target.name)
                _ = reasons.pop(label, None)
                available = available or not isinstance(limit, target_config.ClosedLane)
                break
            reasons[label] = candidate.eligibility.reason
            if candidate.eligibility.reason in ("mac_linux_settings_unreadable", "state unreadable"):
                configuration_errors.append(placement.PLACEMENT_REASON_TEXT.get(candidate.eligibility.reason,
                                                                                 candidate.eligibility.reason))
    if not names or (not available and configuration_errors):
        return NoEnabledTarget(". ".join(configuration_errors)) if configuration_errors else NoEnabledTarget()
    return placement.GateTargets(tuple(names), tuple(reasons.items()))


def aws_only_targets(selected: placement.GateTargets, pin: gate_pin.GatePin) -> placement.GateTargets | str:
    """Keep only the AWS targets for a pinned run, or the reason that no AWS target can take the pin (List 931)."""
    if (refusal := gate_pin.read_pin_refusal(pin)) is not None:
        return refusal
    reason = f"gate.py {pin.words()} runs only on AWS"
    registry = target_config.read_registry(repository_if_fixture_missing=True)
    scaler_names = {target.name for target in caller_gate_registry(registry) if is_gate_scaler(registry, target)}
    names = tuple(name for name in selected.names if name in scaler_names)
    if not names:
        previous = dict(selected.exclusions)
        detail = previous.get(placement.SCALER_GATE_REASON_LABEL, "AWS is not a target of this run")
        return f"{reason}: {detail}"
    return selected.restrict(names, reason, retained_labels=frozenset({placement.SCALER_GATE_REASON_LABEL}))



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
    has_scaler = any(is_gate_scaler(registry, target) for target in configured if target.name in ordered_names)
    exclusions = tuple((machine, reason) for machine, reason in targets.exclusions if machine != placement.SCALER_GATE_REASON_LABEL or not has_scaler)
    return tuple(candidates), replace(targets, names=tuple(ordered_names), exclusions=exclusions)


def queue_gate_request(request: wire.PlacementRequest) -> wire.PlacementRequest | str:
    """The gate with the targets and candidates of the queue's own configuration, or the reason it has none (List 2760).

    The asked field gives the caller's own targets. With none, the queue reads the enabled targets.
    The aws_only pin keeps only AWS. A local-only gate keeps natedev with the exclusions that its client sent.
    A gate under its parent's reservation keeps no target, as its client sent it.
    A no-handoff gate keeps only the local and guest targets.
    """
    targets, constraints, identity = request.identity.gate_targets, request.constraints, request.identity
    if targets is None or isinstance(identity.reservation, wire.ParentReservation):
        return request
    source = Path(constraints.repository)
    if "local-only" in identity.facts:
        try:
            local = local_gate_name()
        except (OSError, conf.Unusable) as error:
            return f"the queue cannot read the local target: {error}"
        selected = placement.GateTargets((local,), targets.exclusions)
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
        try:
            registry = conf.read("build_targets")
            direct = direct_gate_targets(selected.names, registry=registry)
            direct_enabled = any(target_config.target_enabled(registry, name, missing=conf.UseConfiguredValue.CURRENT)
                                 for name in direct)
        except (OSError, conf.Unusable) as error:
            return f"the queue cannot read the gate targets: {error}"
        if not direct_enabled:
            return NO_HANDOFF_REASON.capitalize()
        selected = selected.restrict(direct, NO_HANDOFF_REASON, retained_labels=gate_reason_labels(direct))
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
