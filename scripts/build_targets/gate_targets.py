"""Select the default build targets for an unassigned gate."""
from collections.abc import Sequence
from dataclasses import dataclass, replace
from functools import cache
from inspect import signature
from pathlib import Path
from typing import cast

from scripts.build_hold.owning_session import NoOwningSession
from scripts.build_queue import admission_protocol as wire, execution_identity, placement
from scripts.build_queue.admission_client import OuterReservation, outer_reservation, placement_constraint_builder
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
KEPT_AWS_FIRST_REASON = "AWS is on; natedev and Mac Linux take Claude gates only while AWS is off"
LEGACY_AWS_FIRST_REASONS = (KEPT_AWS_FIRST_REASON, "AWS is on. Default Claude gates use only AWS.")


SSH_CONNECT_TIMEOUT_SECONDS = 8
SSH_OPTIONS = ("-T", "-o", "BatchMode=yes", "-o", "StrictHostKeyChecking=yes", "-o", "ForwardAgent=no")


@dataclass(frozen=True)
class NoEnabledTarget:
    """No enabled target can run the requested Claude gate."""

    reason: str = "No enabled build target can run this Claude gate. Check enabled.* in build_targets.conf."


def uses_parent_reservation(command: tuple[str, ...]) -> bool:
    """Keep a nested named module under its parent reservation."""
    job = command_job(command)
    return (isinstance(job, StepJob) and job.step == "test-modules"
            and isinstance(outer_reservation(match_cpu_pool=True), OuterReservation))


@cache
def aws_gate_target_name() -> str:
    """Read the target used by the AWS gate worker's launch switch."""
    from scripts.aws_target.config import cloud_gate_launch_switch

    name = cast(object, signature(cloud_gate_launch_switch).parameters["target"].default)
    if not isinstance(name, str):
        raise RuntimeError("The AWS gate launch switch has no default target")
    return name


def is_gate_scaler(target: target_config.RegisteredTarget) -> bool:
    return isinstance(target, target_config.ScalerTarget) and target.name == aws_gate_target_name()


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
    reason = (scaler_gate_exclusion(registry, target) if is_gate_scaler(target)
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


def aws_first_holds(registry: conf.ConfigRead, targets: placement.GateTargets, scalers: Sequence[str]) -> bool:
    """Keep a default Claude gate on AWS while the AWS gate switch is on."""
    name = aws_gate_target_name()
    if targets.caller_supplied or name not in scalers:
        return False
    try:
        return isinstance(configured_scaler_gate(registry, name).eligibility, placement.AllowedHost)
    except conf.Unusable:
        return False


def with_current_gate_targets(request: wire.PlacementRequest) -> wire.PlacementRequest:
    """Restore targets that an older gate request omitted because of a switch."""
    targets = request.identity.gate_targets
    if targets is None:
        return request
    constraints = request.constraints
    candidates = tuple(replace(candidate, eligibility=placement.AllowedHost())
        if candidate.destination.provider == "scaler"
        and isinstance(candidate.eligibility, placement.FixedExclusion)
        and candidate.eligibility.reason in SWITCH_OFF_REASONS else candidate
        for candidate in constraints.candidates)
    if candidates != constraints.candidates:
        constraints = replace(constraints, candidates=candidates)
        request = replace(request, constraints=constraints)
    if targets.caller_supplied:
        return request

    omitted = {label for label, reason in targets.exclusions
               if reason in LEGACY_AWS_FIRST_REASONS or reason in SWITCH_OFF_REASONS}
    if not omitted:
        return request
    by_name = {candidate.destination.target: candidate for candidate in candidates}
    restored_labels: set[str] = set()
    try:
        registry = conf.read("build_targets")
        configured = target_config.read_registered_targets(purpose=target_config.RegistryRead.PLACEMENT,
                                                           configuration=registry)
        for target in configured:
            label = gate_reason_label(target)
            if label is None or label not in omitted:
                continue
            name = target.name
            if name not in by_name:
                if isinstance(target, target_config.ScalerTarget):
                    by_name[name] = requested_scaler_candidate(registry, target)
                else:
                    fixed = placement_constraint_builder()(Path(constraints.repository), "", "final",
                        constraints.command, constraints.session, constraints.source_key,
                        target_config.ANY_ELIGIBLE_TARGET, Pinned(name), writes_tree=False)
                    by_name.update((name, candidate) for candidate in fixed.candidates
                                   if candidate.destination.target == name)
            if name in by_name:
                restored_labels.add(label)
    except (OSError, conf.Unusable):
        return request
    if not restored_labels:
        return request
    ordered = tuple(dict.fromkeys((*(target.name for target in configured if target.name in by_name), *by_name)))
    selection = replace(targets, names=ordered,
        exclusions=tuple(item for item in targets.exclusions if item[0] not in restored_labels))
    route = target_config.ANY_ELIGIBLE_TARGET if len(ordered) > 1 else request.route
    return replace(request, constraints=replace(constraints, candidates=tuple(by_name[name] for name in ordered)),
                   route=route,
                   identity=replace(request.identity, gate_targets=selection))


def local_only_flag(command: tuple[str, ...]) -> str | None:
    program = parse_command_program(command)
    return None if isinstance(program, OtherCommand) else gate_local_only_flag(program[1])


def local_gate_name() -> str:
    """Name the configured local provider for a gate that runs here."""
    registry = target_config.read_registry(repository_if_fixture_missing=True)
    return target_config.local_gate_target(registry).name


def local_only_reason(flag: str, local_name: str) -> str:
    return f"gate.py {flag} runs only on {local_name}"


def gate_reason_label(target: target_config.RegisteredTarget) -> str | None:
    """Label each provider that can run a gate in saved records."""
    match target:
        case target_config.LocalTarget():
            return placement.LOCAL_GATE_REASON_LABEL
        case target_config.ScalerTarget():
            return placement.SCALER_GATE_REASON_LABEL if is_gate_scaler(target) else None
        # Other SSH targets do not implement the guest launch and settlement protocol.
        case target_config.SshTarget():
            return placement.GUEST_GATE_REASON_LABEL if target_config.is_gate_guest(target) else None


def caller_gate_registry() -> tuple[target_config.RegisteredTarget, ...]:
    """Read the provider types for a caller's target names."""
    registry = target_config.read_registry(repository_if_fixture_missing=True)
    try:
        return target_config.read_registered_targets(purpose=target_config.RegistryRead.PLACEMENT,
                                                     configuration=registry)
    except (OSError, conf.Unusable):
        return ()


def gate_reason_labels(names: tuple[str, ...]) -> frozenset[str]:
    """Return the reason labels for the named targets in the registry."""
    return frozenset(label for target in caller_gate_registry() if target.name in names
                     if (label := gate_reason_label(target)) is not None)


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
    labels = {label for target in configured if (label := gate_reason_label(target)) is not None}
    reasons = {label: placement.TARGET_READING_UNAVAILABLE if label in labels else TARGET_NOT_CONFIGURED
               for label in placement.GATE_REASON_LABELS}
    for target in configured:
        label = gate_reason_label(target)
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
