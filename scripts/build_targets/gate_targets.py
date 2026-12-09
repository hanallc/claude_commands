"""Select the default build targets for an unassigned gate."""
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path

from scripts.build_hold.owning_session import NoOwningSession
from scripts.build_queue import execution_identity, placement
from scripts.build_queue.admission_client import OuterReservation, outer_reservation, placement_constraint_builder
from scripts.build_targets import target_config
from scripts.direct.step_selection import Pinned
from scripts.lib import build_folders, conf
from scripts.lib.build_steps import (
    OtherCommand, StepJob, command_job, gate_natedev_only_flag, gate_target_kind, parse_command_program,
)
from scripts.mac_test.claim_state import WHOLE_MAC

PARENT_RESERVATION = "runs on the machine of its main run"
TARGET_NOT_CONFIGURED = "the target is not configured"
# List 2521: natedev and Mac Linux take Claude gates only while AWS is off. A short reason keeps the wait note in its cell.
AWS_FIRST_REASON = "AWS is on"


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
            if reason := scaler_gate_exclusion(registry, target):
                reasons["aws"] = reason
                if reason not in ("off", placement.CLOUD_GATE_OFF_REASON):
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
