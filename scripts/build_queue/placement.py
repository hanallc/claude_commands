"""Placement decisions keep submitting owners separate from remote executions."""
from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from enum import Enum, auto
import json
from pathlib import Path
import re
from typing import Literal, cast

from scripts.aws_target.gate_pin import NO_PIN, UNPINNED, GatePin, Pinned, Unpinned
from scripts.build_queue import execution_identity
from scripts.build_hold.owning_session import NoOwningSession, OwningSession
from scripts.build_targets.target_config import CLOUD_GATE_OFF_REASON as CLOUD_GATE_OFF_REASON, MacSwitchCheck
from scripts.mac_test.claim_scope import ClaimScope, RepositoryScope
from scripts.build_targets.target_config import AnyEligibleTarget, LocalRequired, StepRoute

SubmittingSession = OwningSession | NoOwningSession

# These labels are part of saved gate records and the Builds page.
LOCAL_GATE_REASON_LABEL = "natedev"
GUEST_GATE_REASON_LABEL = "mac-linux"
SCALER_GATE_REASON_LABEL = "aws"
GATE_REASON_LABELS = (LOCAL_GATE_REASON_LABEL, GUEST_GATE_REASON_LABEL, SCALER_GATE_REASON_LABEL)
CLOUD_SLOTS_FULL_REASON = "cloud slots full"
AWS_SPENDING_CHECK_WAIT = "waiting for the AWS spending check"
MAC_ASSIGNMENT_HOLD_PREFIX = "held by "
LOST_MAC_CLAIM_PREFIX = "Mac held by a lost run of "
HANA_GPU_RUN_LIMIT_WAIT = "All Hana GPU claims are in use"
TARGET_READING_UNAVAILABLE = "the target reading is unavailable"


@dataclass(frozen=True)
class StandardRun:
    """The run follows the standard placement rules."""


@dataclass(frozen=True)
class NotMergeFirst:
    """No order of nate puts the tests of this merge first."""


@dataclass(frozen=True)
class MergeFirst:
    """nate's order puts the tests of this merge at place 1 of the build line (List 408)."""
    words: str
    session: str

    def environment(self) -> dict[str, str]:
        """Give the order to each step that the merge starts."""
        return {MERGE_FIRST_ENV: json.dumps([self.words, self.session])}


@dataclass(frozen=True)
class MergeTestRun:
    """The run tests an integration merge."""
    first: MergeFirst | NotMergeFirst = NotMergeFirst()


RunKind = StandardRun | MergeTestRun
STANDARD_RUN = StandardRun()
MERGE_TEST_RUN = MergeTestRun()
MERGE_TEST_RUN_ENV = "BUILDLOG_MERGE_TEST_RUN"
MERGE_FIRST_ENV = "BUILDLOG_MERGE_FIRST"


def merge_test_run(environment: Mapping[str, str]) -> MergeTestRun:
    """Read the run kind of a merge test, with the order of a Merge first run."""
    if not (saved := environment.get(MERGE_FIRST_ENV)):
        return MERGE_TEST_RUN
    words, session = cast(list[str], json.loads(saved))
    return MergeTestRun(MergeFirst(words, session))


@dataclass(frozen=True)
class GateTargets:
    """Keep the ordered target names and the reasons for excluded machines."""

    names: tuple[str, ...]
    exclusions: tuple[tuple[str, str], ...]

    def restrict(self, names: tuple[str, ...], reason: str, *, retained_labels: frozenset[str]) -> GateTargets:
        """Keep prior reasons and record the reason for each new exclusion."""
        previous = dict(self.exclusions)
        return GateTargets(names, tuple((label, previous.get(label, reason))
            for label in GATE_REASON_LABELS if label not in retained_labels))


@dataclass(frozen=True)
class SubmittingOwner:
    """The owner identity holds the submitting host, process identifier, and start time."""
    host: str
    pid: int
    start_time: str


@dataclass(frozen=True)
class ClaimHolderIdentity:
    """The claim holder identity holds its host, process identifier, and start time."""
    host: str
    pid: int
    start_time: str


@dataclass(frozen=True)
class ClaimHolderUnconfirmed:
    """The reason explains why the claim holder is unconfirmed."""
    reason: str


@dataclass(frozen=True)
class TokenReadinessUnchecked:
    """The caller has not checked whether the local token is ready."""


@dataclass(frozen=True)
class TokenUnavailable:
    """The required local token is unavailable."""


@dataclass(frozen=True)
class TokenRequired:
    """Local execution requires a token with this readiness state."""
    readiness: TokenReadinessUnchecked | TokenUnavailable = TokenUnavailable()


@dataclass(frozen=True)
class TokenHeld:
    """The caller holds the token required for local execution."""


@dataclass(frozen=True)
class TokenNotRequired:
    """Local execution does not require a token."""


LocalExecutionPrerequisite = TokenRequired | TokenHeld | TokenNotRequired


@dataclass(frozen=True)
class NormalStep:
    """The placement serves a normal step."""


@dataclass(frozen=True)
class SpeculativeCopy:
    """The speculative copy holds its parent episode and original call time."""
    parent_episode: str
    call_started: float


PlacementPurpose = NormalStep | SpeculativeCopy


@dataclass(frozen=True)
class AttemptRunning:
    """The execution attempt is still running."""


@dataclass(frozen=True)
class AttemptCompleted:
    """The execution attempt completed with this exit status."""
    status: int


# What a decline before launch closes. "temporary": the target can take the run again after the decline wait.
# "aws_closed": AWS cannot take this run, and the other targets still can. "run_ends": the request or the
# tested tree is at fault, so the run ends.
DeclineKind = Literal["temporary", "aws_closed", "run_ends"]


@dataclass(frozen=True)
class PrelaunchRefused:
    """The reason explains why the attempt was refused before launch; the decline kind says what the refusal closes."""
    reason: str
    decline_kind: DeclineKind = "temporary"


@dataclass(frozen=True)
class AttemptDeclined:
    """The reason explains why the attempt was declined."""
    reason: str


AWS_GATE_MACHINE_FAILURE = AttemptDeclined("The AWS gate lost a machine or launch")
HANA_IMAGE_STALE = "The Hana image is stale."


@dataclass(frozen=True)
class AttemptCancelled:
    """The reason explains why the attempt was cancelled."""
    reason: str


@dataclass(frozen=True)
class AttemptOutcomeUnavailable:
    """The reason explains why the attempt outcome is unavailable."""
    reason: str


class MacOutage(Enum):
    """The outage evidence identifies the missing Mac or guest result."""

    MAC_STATUS_MISSING = auto()
    GUEST_END_UNPROVEN = auto()


@dataclass(frozen=True)
class AttemptLost:
    """The attempt has no verdict after the Mac outage wait."""

    evidence: MacOutage
    outage_since: float


MAC_OUTAGE_WAIT = "the Mac must answer before the run can start"
RETRY_DEADLINE_WAIT = "retry deadline has not passed"


TerminalAttemptOutcome = (AttemptCompleted | PrelaunchRefused | AttemptDeclined
                          | execution_identity.HanaCommandAdmissionRefused | AttemptCancelled | AttemptLost)
AttemptOutcome = AttemptRunning | TerminalAttemptOutcome | AttemptOutcomeUnavailable


@dataclass(frozen=True)
class RetryAt:
    """The attempt can retry at this deadline."""
    deadline: float


@dataclass(frozen=True)
class DoNotRetry:
    """The reason explains why the attempt must not retry."""
    reason: str


RetryDecision = RetryAt | DoNotRetry


@dataclass(frozen=True)
class AssignedSettingsGeneration:
    """The digest identifies the provider settings that qualified the assignment."""
    digest: str


@dataclass(frozen=True)
class UnknownAssignedSettingsGeneration:
    """An older assignment has no saved settings digest."""


SETTINGS_REFUSAL_REASONS = frozenset({"off", "repo"})
LANE_CLOSED = "repository lane is closed"
# List 2521 uses this reason for AWS-first waits.
AWS_FIRST_REASON = "AWS is on; natedev and Mac Linux take Claude gates only while AWS is off"
# The reason of the Mac for a run whose Mac permission cannot apply, in the run log, on the page and to the producer (List 6427).
MAC_PERMISSION_WITHOUT_PLACE = "This repository has no place on the Mac, so the permission has no effect."
# The live settings give the machine no place for new work.
CLOSED_MACHINE_REASONS = frozenset({"off", "mac_linux_off", LANE_CLOSED})
# The claim failure reason when the assigned Mac Linux guest took no run.
MAC_LINUX_NO_ANSWER = "mac_linux_no_answer"
MAC_LINUX_START_UNCONFIRMED = "mac_linux_start_unconfirmed"


@dataclass(frozen=True)
class DispatchPathSettled:
    """The dispatch path has settled."""


@dataclass(frozen=True)
class DispatchPathPending:
    """The reason explains why the dispatch path remains pending."""
    reason: str


DispatchPathState = DispatchPathSettled | DispatchPathPending


@dataclass(frozen=True)
class Available:
    """The scaler can take a gate in this pass."""


@dataclass(frozen=True)
class Unavailable:
    """The scaler cannot take a gate in this pass."""
    reason: str


@dataclass(frozen=True)
class Settled:
    """The scaler no longer holds the attempt."""


@dataclass(frozen=True)
class Pending:
    """The scaler still holds the attempt."""
    reason: str


def scaler_attempt_number(attempt: str) -> int:
    """Convert the queue's hexadecimal attempt ID to the scaler's integer ID."""
    return int(attempt, 16)


@dataclass(frozen=True)
class NoTerminalReport:
    """The attempt has no final report."""


@dataclass(frozen=True)
class TerminalAttemptReport:
    """The final report holds the outcome, dispatch path state, and receipt time."""
    outcome: TerminalAttemptOutcome
    path: DispatchPathState
    received_at: float


@dataclass(frozen=True)
class ConfiguredOrder:
    """Host selection follows the configured order."""


@dataclass(frozen=True)
class PinnedHost:
    """Host selection requires this target."""
    target: str


@dataclass(frozen=True)
class MacOnlyHost:
    """Host selection requires a Mac target."""


@dataclass(frozen=True)
class ScalerGateOrder:
    """Host selection follows the scaler gate order."""


HostSelection = ConfiguredOrder | PinnedHost | MacOnlyHost | ScalerGateOrder


@dataclass(frozen=True)
class AllowedHost:
    """The host is eligible for this step."""


@dataclass(frozen=True)
class FixedExclusion:
    """The reason excludes the host independently of temporary resource state."""
    reason: str


@dataclass(frozen=True)
class TemporaryExclusion:
    """The reason temporarily excludes the host."""
    reason: str


@dataclass(frozen=True)
class EvidenceNeeded:
    """The reason describes the evidence needed to judge host eligibility."""
    reason: str


HostEligibility = AllowedHost | FixedExclusion | TemporaryExclusion | EvidenceNeeded


PlacementProvider = Literal["local", "mac", "ssh", "scaler"]


@dataclass(frozen=True)
class PlacementDestination:
    """The destination holds its provider, target, host, and claim scope."""
    provider: PlacementProvider
    target: str
    host: str
    scope: ClaimScope


def is_gate_guest_destination(destination: PlacementDestination) -> bool:
    """Recognize the Claude guest scope in an SSH assignment. A Hana GPU or Cargo scope has a repository key."""
    return destination.provider == "ssh" and destination.scope == RepositoryScope("claude")


def is_saved_gate_guest_destination(destination: PlacementDestination) -> bool:
    """Recognize the guest scope and the older unscoped guest assignment."""
    return (is_gate_guest_destination(destination)
            or (destination.provider == "ssh" and is_legacy_gate_guest_target(destination.target)))


def is_legacy_gate_guest_target(name: str) -> bool:
    """Read the old guest name in a saved row without a guest scope."""
    return name == "mac-linux"


@dataclass(frozen=True)
class ConfiguredProviderSettings:
    """The provider uses its configured settings."""


@dataclass(frozen=True)
class ExplicitProviderSettings:
    """The provider reads settings from this explicit path."""
    path: Path


ProviderSettings = ConfiguredProviderSettings | ExplicitProviderSettings


@dataclass(frozen=True)
class PlacementCandidate:
    """The candidate holds a destination, eligibility, and provider settings."""
    destination: PlacementDestination
    eligibility: AllowedHost | FixedExclusion = AllowedHost()
    settings: ProviderSettings = ConfiguredProviderSettings()


StepCommandKind = Literal["check", "lint", "doc", "test", "build", "example", "final"]
MacRunKind = Literal["shot", "install", "probe", "run"]
CommandKind = StepCommandKind | MacRunKind
STEP_COMMAND_KINDS: tuple[StepCommandKind, ...] = ("check", "lint", "doc", "test", "build", "example", "final")
MAC_RUN_KINDS: tuple[MacRunKind, ...] = ("shot", "install", "probe", "run")
# The command kind of a hand made run. The Mac takes it as a Mac run, and the guest line takes it as a gate step.
HAND_MADE_KIND: MacRunKind = "run"


@dataclass(frozen=True)
class CommandKindNotSent:
    """An older client sends no command kind, so the service reads it from the recorded step."""


@dataclass(frozen=True)
class NoCargoFolder:
    """The step does not require exclusive use of a Cargo build folder."""


@dataclass(frozen=True, order=True)
class CargoFolder:
    """The path identifies a Cargo build folder on the local host."""
    path: Path

    def __post_init__(self) -> None:
        if self.path.anchor != "/" or ".." in self.path.parts or "\0" in str(self.path):
            raise ValueError("the Cargo folder must be an absolute, resolved path")


CARGO_FOLDER_WAIT_REASON = "waits for the build in the same Cargo folder"


@dataclass(frozen=True)
class CargoFolderWait:
    """Another step holds the Cargo build folder; holders names each such step as session and step."""
    holders: tuple[str, ...] = field(default=(), compare=False)


@dataclass(frozen=True)
class CargoFolderFree:
    """The Cargo build folder does not prevent admission."""


@dataclass(frozen=True)
class PlacementConstraints:
    """The constraints hold source identity, command, caller, candidates, and selection rules."""
    source_key: execution_identity.SourceIdentity
    command: tuple[str, ...]
    repository: str
    package: str
    session: SubmittingSession
    candidates: tuple[PlacementCandidate, ...]
    selection: HostSelection = ConfiguredOrder()
    command_kind: CommandKind | CommandKindNotSent = CommandKindNotSent()
    cargo_folder: CargoFolder | NoCargoFolder = NoCargoFolder()
    hana_gpu_region: Pinned | Unpinned = UNPINNED
    # The gate.py --box-type and --region pin (List 931): the run takes only AWS. The client sends it; the queue reads no argv (List 2760).
    aws_only: GatePin = NO_PIN


@dataclass(frozen=True)
class PlacementAssignment:
    """The assignment binds an attempt to its destination, source, and submitting owner."""
    episode: str
    attempt: str
    destination: PlacementDestination
    source_key: execution_identity.SourceIdentity
    owner: SubmittingOwner
    session: SubmittingSession
    since: float


@dataclass(frozen=True)
class CurrentAssignment:
    """The placement assignment is current."""


@dataclass(frozen=True)
class ClosedAssignment:
    """The reason explains why the assignment closed."""
    reason: str


AssignmentState = CurrentAssignment | ClosedAssignment


@dataclass(frozen=True)
class PermissionAvailable:
    """The assignment retains permission to launch."""


@dataclass(frozen=True)
class PermissionConsumed:
    """The launch permission was consumed at this time."""
    consumed_at: float


LaunchPermission = PermissionAvailable | PermissionConsumed


@dataclass(frozen=True)
class ProviderClaimReference:
    """The reference identifies a provider claim for one episode and attempt."""
    provider: Literal["local", "mac", "ssh", "scaler"]
    target: str
    scope: ClaimScope
    claim_id: str
    episode: str
    attempt: str


@dataclass(frozen=True)
class NoProviderClaim:
    """The assignment has no provider claim."""


@dataclass(frozen=True)
class AdoptedProviderClaim:
    """The adopted claim holds its holder, session, host, and generation."""
    reference: ProviderClaimReference
    holder: ClaimHolderIdentity | ClaimHolderUnconfirmed
    session: SubmittingSession
    host: str
    generation: str


class CleanupOwner(Enum):
    """The saved owner of a retained cleanup claim runs or has ended."""

    LIVE = auto()
    ENDED = auto()


@dataclass(frozen=True)
class RetainedCleanupClaim:
    """The claim remains retained for cleanup for this reason.

    An owner that ended lets one step through to take over the cleanup.
    """
    reference: ProviderClaimReference
    reason: str
    owner: CleanupOwner = CleanupOwner.LIVE


@dataclass(frozen=True)
class ReservedHost:
    """The reserved host holds its placement assignment and adopted claim."""
    assignment: PlacementAssignment
    claim: AdoptedProviderClaim


@dataclass(frozen=True)
class NoLocalHoldOwner:
    """This provider needs no local process identity for hold or block checks."""


@dataclass(frozen=True)
class HostEvidenceKey:
    """The key identifies host evidence for a command, caller, destination, and configuration."""
    destination: PlacementDestination
    session: SubmittingSession
    command: tuple[str, ...]
    configuration_generation: str
    repository: str = ""
    package: str = ""
    step: str = ""
    settings: ProviderSettings = ConfiguredProviderSettings()
    local_hold_owner: SubmittingOwner | NoLocalHoldOwner = NoLocalHoldOwner()
    command_kind: CommandKind | CommandKindNotSent = CommandKindNotSent()
    mac_switch_check: MacSwitchCheck = MacSwitchCheck.BEFORE_CLAIM
    aws_only: GatePin = NO_PIN
    mac_berth_installer: bool = False


@dataclass(frozen=True)
class ResourceHolderSession:
    """This session holds the required resource."""
    session_id: str


@dataclass(frozen=True)
class ResourceHolderUnknown:
    """The resource holder is unknown."""


@dataclass(frozen=True)
class ResourceHolderUnit:
    """This unit holds the required resource."""
    unit: str


ResourceHolder = ResourceHolderSession | ResourceHolderUnit | ResourceHolderUnknown


@dataclass(frozen=True)
class BusyProviderDiagnostic:
    """The diagnostic holds the busy target, its activity, and its start time."""
    target: str
    what: str
    since: str


@dataclass(frozen=True)
class ProviderRetryNotice:
    """The notice holds the target, retry reason, and delay."""
    target: str
    reason: str
    delay_seconds: float


@dataclass(frozen=True)
class NoProviderDiagnostic:
    """The provider has no busy diagnostic."""


NO_PROVIDER_DIAGNOSTIC = NoProviderDiagnostic()


@dataclass(frozen=True)
class FreshHostEvidence:
    """The current evidence holds eligibility, claims, executions, and resource diagnostics."""
    key: HostEvidenceKey
    observed_at: float
    generation: str
    eligibility: HostEligibility
    claims: tuple[AdoptedProviderClaim, ...] = ()
    cleanup_claims: tuple[RetainedCleanupClaim, ...] = ()
    executions: tuple[tuple[ProviderClaimReference, execution_identity.ExecutionEvidence], ...] = ()
    holder: ResourceHolder = ResourceHolderUnknown()
    provider_diagnostic: BusyProviderDiagnostic | NoProviderDiagnostic = NO_PROVIDER_DIAGNOSTIC
    probe_answered: bool = field(default=False, kw_only=True)


@dataclass(frozen=True)
class HanaGpuHostEvidence(FreshHostEvidence):
    """The Hana GPU claim IDs and their current regions."""

    claim_regions: tuple[tuple[str, Pinned], ...] = ()


@dataclass(frozen=True)
class StaleHostEvidence:
    """The stale evidence holds its key, observation time, and reason."""
    key: HostEvidenceKey
    observed_at: float
    reason: str


@dataclass(frozen=True)
class HostEvidenceUnavailable:
    """The unavailable evidence holds its key, observation time, and reason."""
    key: HostEvidenceKey
    observed_at: float
    reason: str


HostEvidence = FreshHostEvidence | StaleHostEvidence | HostEvidenceUnavailable


@dataclass(frozen=True)
class CandidateEligibility:
    """The result pairs a placement destination with its eligibility."""
    destination: PlacementDestination
    eligibility: HostEligibility


def candidate_runs_on(candidates: Sequence[CandidateEligibility]) -> tuple[str, ...]:
    """The machines of the queue's own placement reading that no fixed reason excludes, in the queue's order (L2918)."""
    names = (candidate.destination.target for candidate in candidates
             if not isinstance(candidate.eligibility, FixedExclusion))
    return tuple(dict.fromkeys(names))


def closed_by_settings(eligibility: HostEligibility) -> bool:
    """AWS comes first for this gate, or the machine has no lane for its repository. An error text can follow the lane reason."""
    return isinstance(eligibility, TemporaryExclusion) and (
        eligibility.reason == AWS_FIRST_REASON or eligibility.reason.startswith(LANE_CLOSED))


@dataclass(frozen=True)
class UnknownAssignment:
    """The episode and attempt have no known assignment."""
    episode: str
    attempt: str


@dataclass(frozen=True)
class NoLaunchPermission:
    """The reason explains why the assignment has no launch permission."""
    reason: str


def assigned_claim_reference(assignment: PlacementAssignment) -> ProviderClaimReference:
    """Identify the provider claim whose key derives from the assignment."""
    destination = assignment.destination
    return ProviderClaimReference(destination.provider, destination.target, destination.scope,
        execution_identity.assigned_claim_id(assignment.episode, assignment.attempt), assignment.episode, assignment.attempt)


PLACEMENT_REASON_TEXT = {
    "mac_linux_off": "the guest is off",
    "mac_linux_unregistered": "the guest has no queue registration",
    "mac_linux_settings_unreadable": "the guest settings are unreadable or invalid",
    "mac_linux_backoff_unreadable": "the guest backoff record is unreadable or invalid",
    "mac_linux_backoff": "the guest is in retry backoff",
    "mac_linux_reading_required": "the queue needs a newer guest reading",
    MAC_LINUX_NO_ANSWER: "the Mac does not answer",
    MAC_LINUX_START_UNCONFIRMED: "the Mac Linux guest did not confirm a start",
    "busy": "the target is busy",
    "off": "the target is off",
    "disk": "the target needs more disk space",
    "command": "the target does not support this command",
    "repo": "the target does not support this repository",
    "linux_only": "this step runs only on Linux",
    "offload_exclude": "the target excludes this step",
}
GATE_SPENDING_REASONS = {"daily_limit": "the daily spending limit has no room for this gate now",
                         "monthly_limit": "the monthly spending limit has no room for this gate now"}


# An absent Mac changes between the first four reasons, and the run log names that wait one time.
_MAC_WAIT_TEXT = {**dict.fromkeys(("unreachable", "backoff", RETRY_DEADLINE_WAIT, MAC_OUTAGE_WAIT), "the Mac does not answer"),
                  "blocked": "the Mac is blocked"}


def machine_wait_text(target: str, reason: str) -> str:
    """Give the run log words for a wait on one machine, or an empty text when the reason has no words."""
    return _MAC_WAIT_TEXT.get(reason, "") if target == "mac" else ""


def candidate_reason_words(reason: str) -> str:
    """Give the display words for a placement reason."""
    return PLACEMENT_REASON_TEXT.get(reason, GATE_SPENDING_REASONS.get(reason, reason))


def placement_end_text(reason: str, targets: GateTargets | None) -> str:
    """Explain each known gate refusal once. Keep other messages as the queue sent them."""
    if targets is None:
        return reason
    extra = {"no_tests": "no test matched on the target", "local_flag": "the command requires a local run"}
    parts = reason.split("; ")
    causes = [extra.get(part, candidate_reason_words(part)) for part in parts]
    if causes == parts:
        return reason
    return ("The queue cannot place the gate because " + " and ".join(dict.fromkeys(causes))
            + ". Check the command and target settings before you retry the gate.")


@dataclass(frozen=True)
class TargetExclusion:
    target: str
    reason: str


@dataclass(frozen=True)
class AllTargetsExcluded:
    exclusions: tuple[TargetExclusion, ...]

    def text(self) -> str:
        details = " · ".join(f"{item.target}: {candidate_reason_words(item.reason)}" for item in self.exclusions)
        return f"all targets excluded · {details}"


def waits_for_capacity(reason: str) -> bool:
    """The queue can send either a reason code or its display text."""
    return (reason in ("busy", PLACEMENT_REASON_TEXT["busy"], "starting", "blocked", TARGET_HELD,
                       HANA_GPU_RUN_LIMIT_WAIT, CLOUD_SLOTS_FULL_REASON, AWS_SPENDING_CHECK_WAIT,
                       "waiting for an earlier request",
                       "a newer copy has priority")
            or reason.startswith((MAC_ASSIGNMENT_HOLD_PREFIX, LOST_MAC_CLAIM_PREFIX, "GPU test slot", CARGO_FOLDER_WAIT_REASON))
            or reason.startswith("Hana GPU region ") and reason.endswith(" is busy")
            or re.match(r"\d+ of [1-9]\d* .+ runs on ", reason) is not None)


def all_targets_excluded(candidates: tuple[CandidateEligibility, ...], *, name_full_cloud_slots: bool = False
                         ) -> AllTargetsExcluded | None:
    """An empty reading or pending evidence cannot establish that every target is excluded.

    A capacity wait gives no answer. name_full_cloud_slots also names full AWS gate slots, so a run log shows
    that wait in place of the reason before it.
    """
    exclusions: list[TargetExclusion] = []
    for candidate in candidates:
        state = candidate.eligibility
        if not isinstance(state, (FixedExclusion, TemporaryExclusion)):
            return None
        if waits_for_capacity(state.reason) and not (name_full_cloud_slots and state.reason == CLOUD_SLOTS_FULL_REASON):
            return None
        exclusions.append(TargetExclusion(candidate.destination.target, state.reason))
    return AllTargetsExcluded(tuple(dict.fromkeys(exclusions))) if exclusions else None


TARGET_HELD = "build hold"
# The launch asks again on the next pass while a target hold changes.
TARGET_HOLD_CHANGING = "build hold changing"


class SpendingRun(Enum):
    """The kind of AWS run whose booking a spending check adds."""
    GATE = "gate"
    HANA = "hana"


def spending_refusal(destination: PlacementDestination, reason: str) -> bool:
    """The AWS place of a Hana step refused for a spending limit. A new cost day or month can give room again."""
    if destination.provider != "ssh" or destination.target not in ("hana-gpu", "cargo-aws"):
        return False
    from scripts.aws_target.ledger import LIMIT_REASONS

    return reason in LIMIT_REASONS


def _retry_closed_scaler(reason: str) -> bool:
    from scripts.aws_target.ledger import LIMIT_REASONS

    # The worker uses aws_closed for both a temporary closure and a settings refusal.
    words = reason.removeprefix("AWS gate took no run. ").removeprefix("The AWS scaler is ")
    return words in LIMIT_REASONS or words in ("off", CLOUD_GATE_OFF_REASON, "AWS daily limit reached",
                     "Spot capacity is unavailable in every configured region") or words.startswith((
                         "The Spot interruption retry limit is reached", "The box failure retry limit is reached"))


def retry_decision(destination: PlacementDestination, reason: str | execution_identity.HanaCommandAdmissionRefused,
                   now: float, wait_seconds: float, kind: DeclineKind = "temporary", *,
                   gate_pin: GatePin = NO_PIN, pinned_host: bool = False) -> RetryDecision:
    """Keep the remote decline wait separate from evidence age.

    An AWS decline can close the target for wait_seconds. The run uses another target or waits.
    """
    if isinstance(reason, execution_identity.HanaCommandAdmissionRefused):
        return DoNotRetry(reason.reason)
    if kind == "run_ends":
        return DoNotRetry(reason)
    if spending_refusal(destination, reason) and not pinned_host:
        return RetryAt(now + wait_seconds)
    if destination.target == "cargo-aws":
        return DoNotRetry(reason)
    if destination.target == "hana-gpu" and reason not in ("busy", "blocked", HANA_GPU_RUN_LIMIT_WAIT):
        return DoNotRetry(reason)
    if kind == "aws_closed":
        if destination.provider == "scaler" and not gate_pin.pinned and _retry_closed_scaler(reason):
            return RetryAt(now + wait_seconds)
        return DoNotRetry(reason)
    if reason in SETTINGS_REFUSAL_REASONS or reason in ("no_tests", "linux_only", "local_flag", "command"):
        return DoNotRetry(reason)
    if destination.provider == "scaler":
        return RetryAt(now + wait_seconds)
    remote_decline = destination.provider == "mac"
    delay = wait_seconds if remote_decline and reason not in ("busy", "blocked", "disk", TARGET_HELD) else 0
    return RetryAt(now + delay)


def copy_order(purpose: SpeculativeCopy, episode: str) -> tuple[float, str]:
    return purpose.call_started, episode


def constrained_step_route(route: StepRoute, constraints: PlacementConstraints) -> StepRoute:
    """Show the fixed local reason when every remote candidate is excluded."""
    if not isinstance(route, AnyEligibleTarget):
        return route
    remote = tuple(candidate for candidate in constraints.candidates if candidate.destination.provider != "local")
    if not remote or any(not isinstance(candidate.eligibility, FixedExclusion) for candidate in remote):
        return route
    reasons = dict.fromkeys(candidate.eligibility.reason for candidate in remote
                            if isinstance(candidate.eligibility, FixedExclusion))
    return LocalRequired("; ".join(reasons))
