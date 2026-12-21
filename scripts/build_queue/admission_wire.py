"""Admission socket shapes and encoding without queue records at startup."""
from __future__ import annotations

from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
import hashlib
import json
import math
import os
from pathlib import Path
from stat import S_ISREG
import sys
from scripts.build_queue import execution_identity
from scripts.build_hold.owning_session import NoOwningSession, OwningSession
from scripts.build_hold.shared_state_defaults import DEFAULT_ADMISSION_SOCKET as DEFAULT_ADMISSION_SOCKET
from typing import TYPE_CHECKING, Literal, TypeVar, cast

from scripts.build_queue import snapshot_codec as codec
from scripts.build_queue.execution_identity import RunIdentity as RunIdentity
from scripts.lib.atomic_file import write_text_atomic
from scripts.build_queue.admission_jobs import (GATE_JOB_NOT_RECORDED, GateJobNotRecorded, ItemRecord, NotVerifyCall,
    StepJob, VerifyStep)
from scripts.build_targets import target_config

if TYPE_CHECKING:
    from scripts.build_queue import admission_records as records
    from scripts.build_queue import placement
else:
    class _DeferredAdmissionRecords:
        """Load domain types when an annotation or a default needs them."""

        def __getattr__(self, name: str) -> object:
            from scripts.build_queue import admission_records
            return cast(object, getattr(admission_records, name))

    records = _DeferredAdmissionRecords()

    class _DeferredPlacement:
        """Load placement types only for version 3 messages."""

        def __getattr__(self, name: str) -> object:
            from scripts.build_queue import placement
            return cast(object, getattr(placement, name))

    placement = _DeferredPlacement()

VERSION = 3
ASSIGNMENT_MAX_BYTES = 1024 * 1024


def _no_test_width() -> records.NoTestWidth:
    return records.NoTestWidth()


def _no_job_start() -> records.NoJobStart:
    return records.NO_JOB_START


class AdmissionUnavailable(RuntimeError):
    """A bounded queue query has no answer."""

    def __init__(self, reason: str) -> None:
        self.reason: str = reason
        super().__init__(reason)


class UnsupportedVersion(ValueError):
    def __init__(self, version: object) -> None:
        super().__init__(f"client version {version}, service supports 1..{VERSION}")


@dataclass(frozen=True)
class Owner:
    """The owner identity holds a process identifier and start time."""
    pid: int
    start_time: str


@dataclass(frozen=True)
class NoRun:
    """The request has no named build run."""


@dataclass(frozen=True)
class LocalPlace:
    """The admission request runs locally."""


@dataclass(frozen=True)
class NoCloudGroup:
    """The cloud request needs one slot."""


NO_CLOUD_GROUP = NoCloudGroup()


@dataclass(frozen=True)
class CloudGroup:
    """All members of this trial need slots in the same pass."""
    key: str
    size: int
    started_at: float
    coordinator: Owner

    def __post_init__(self) -> None:
        if not self.key or self.size < 1:
            raise ValueError("a cloud group needs a key and a positive size")
        if not math.isfinite(self.started_at) or self.started_at <= 0:
            raise ValueError("a cloud group needs a valid start time")
        if self.coordinator.pid < 1 or not self.coordinator.start_time:
            raise ValueError("a cloud group needs a coordinator identity")


@dataclass(frozen=True)
class CloudPlace:
    """The admission request runs on this cloud target."""
    target: str
    group: CloudGroup | NoCloudGroup = NO_CLOUD_GROUP


def cloud_queue_time(place: CloudPlace, since: float) -> tuple[float, int, str]:
    """Use the trial start time for grouped requests."""
    if isinstance(group := place.group, CloudGroup):
        return group.started_at, 0, group.key
    return since, 1, ""


@dataclass(frozen=True)
class NoFirstStatus:
    """The first step of the run has sent no release status."""


NO_FIRST_STATUS = NoFirstStatus()


@dataclass(frozen=True)
class NotReplaced:
    """No newer run of the unit took the place of this run."""


NOT_REPLACED = NotReplaced()

# The kind of run whose place a new run took: a run that failed (rule 20), or a run that waited (rule 13).
TookPlace = Literal["", "failed", "waiting"]


@dataclass(frozen=True)
class UnitPlace:
    """The run's place in the line of its unit and repository, which rules 13 and 20 use."""
    repository: str
    # The job of the run's first request; records.place_kind matches it.
    job: str
    machines: tuple[str, ...] = ()
    # Granted reservations; a new grant of the first step, after a token gap, does not count again.
    reservations: int = 0
    first_step: str = ""
    first_status: int | NoFirstStatus = NO_FIRST_STATUS
    # A step that runs test binaries got a grant. After that, a failed step holds no place.
    tests_started: bool = False
    # The step key of the latest step that failed before the tests started; "" when no step failed.
    failed_step: str = ""
    # How many times a place of a failed run moved to a newer run of the unit.
    replaces: int = 0
    replaced_by: RunIdentity | NotReplaced = NOT_REPLACED
    took_place: TookPlace = ""


@dataclass(frozen=True)
class OutsideUnitRules:
    """Rules 13 and 20 do not apply: the run has no unit, or its unit is exempt."""


OUTSIDE_UNIT_RULES = OutsideUnitRules()


@dataclass(frozen=True)
class RunPlace:
    """Keep the first place of a live run."""
    run: RunIdentity
    since: float
    first_owner: Owner
    unit: str = ""
    move_id: str = ""
    repository: str = ""
    unit_place: UnitPlace | OutsideUnitRules = field(default=OUTSIDE_UNIT_RULES, kw_only=True)
    # The caller of the run's first step. A kept place of the run names it.
    session_id: str = field(default="", kw_only=True)
    folder: str = field(default="", kw_only=True)
    item: ItemRecord | None = field(default=None, kw_only=True)


# What a step needs, from the code of the step: --needs, --writes-tree, --gpu-targets, the gate.py local-machine flags
# and a gate without a prepared handoff (List 2760).
StepFactWord = Literal["macos", "linux-only", "gpu", "tree-write", "local-only", "no-handoff"]


@dataclass(frozen=True)
class ParentReservation:
    """The step runs under its parent's reservation: a named module of a gate that the parent placed (List 2760)."""
    reservation: str


@dataclass(frozen=True)
class NoParentReservation:
    """The step has no parent reservation (List 2760)."""


NO_PARENT_RESERVATION = NoParentReservation()


@dataclass(frozen=True)
class Identity:
    """The caller identity holds its session, step, folder, and unit, and the caller's own text for the work."""
    session_id: str
    name: str
    step: str
    folder: str
    unit: str = ""
    verify: VerifyStep = field(default=NotVerifyCall(), kw_only=True)
    job: StepJob | GateJobNotRecorded = GATE_JOB_NOT_RECORDED
    what: str = field(default="", kw_only=True)
    gate_targets: placement.GateTargets | None = field(default=None, kw_only=True)
    # What the step needs, as the code of the step says it; the queue reads no fact from a route or argv (List 2760).
    facts: tuple[StepFactWord, ...] = field(default=(), kw_only=True)
    reservation: ParentReservation | NoParentReservation = field(default=NO_PARENT_RESERVATION, kw_only=True)
    # The waiting runs of the unit that this new run replaces; it takes the earliest of their places (List 590).
    replaces: tuple[RunIdentity, ...] = field(default=(), kw_only=True)
    item: ItemRecord | None = field(default=None, kw_only=True)
    run_kind: placement.RunKind = field(default_factory=lambda: placement.STANDARD_RUN, kw_only=True)


@dataclass(frozen=True, kw_only=True)
class CallerCode:
    """The request carries the caller code version."""
    code_version: str = ""


NO_RUN = NoRun()


@dataclass(frozen=True)
class SessionNotSent:
    """A client from before the session field sent no owning session."""


@dataclass(frozen=True)
class ScopeTraceSampling:
    """Sample memory in the scope published by the caller."""


@dataclass(frozen=True)
class ProcessTreeTraceSampling:
    """Sample the reservation owner and its descendants across scopes."""


TraceSampling = ScopeTraceSampling | ProcessTreeTraceSampling


@dataclass(frozen=True)
class AdmitRequest(CallerCode):
    """The request holds the command, caller, run, and memory profile for admission."""
    episode: str
    owner: Owner
    argv: tuple[str, ...]
    cwd: str
    since: float
    sidecar: str
    identity: Identity
    call: records.Call
    test_width: records.TestWidth
    profile: records.StepProfile | records.ProgramProfile
    fresh_test: bool
    token_back_at: float = 0.0
    run: RunIdentity | NoRun = NO_RUN
    place: LocalPlace | CloudPlace = LocalPlace()
    route: target_config.StepRoute = field(default_factory=lambda: records.DIRECT_CARGO, kw_only=True)
    # The session that owns the run; a natedev hold of this session does not hold the step.
    session: OwningSession | NoOwningSession | SessionNotSent = field(default=SessionNotSent(), kw_only=True)
    trace_sampling: TraceSampling = field(default=ScopeTraceSampling(), kw_only=True)
    # A memory stop killed the first attempt of this step: the retry takes no slot loan (List 888).
    memory_kill_retry: bool = field(default=False, kw_only=True)
    plan: records.StepPlan | records.NoStepPlan = field(default_factory=lambda: records.NoStepPlan(), kw_only=True)


@dataclass(frozen=True)
class VerifyRunSlotRequest(CallerCode):
    """Request one slot for the lifetime of the Verify process."""
    owner: Owner
    repository: str
    session_id: str
    unit: str = ""
    worktree: str = field(default="", kw_only=True)
    verify: VerifyStep = field(default=NotVerifyCall(), kw_only=True)
    placement_episode: str = field(default="", kw_only=True)


@dataclass(frozen=True)
class VerifyRunSlotWaiting:
    """The repository has no free slot for a new Verify run."""
    reason: records.RunLimitWait


@dataclass(frozen=True)
class ServiceEstimateRequest(CallerCode):
    """Ask the service to estimate a cargo call from its own history."""
    episode: str
    owner: Owner
    argv: tuple[str, ...]
    cwd: str
    since: float
    sidecar: str
    repository: records.Repository
    worktree: str
    runner: str
    job: str
    test_width: records.TestWidth = field(default_factory=_no_test_width)
    route: target_config.StepRoute = field(default_factory=lambda: records.DIRECT_CARGO, kw_only=True)
    # An older client sends no job start, and the service reads that as NoJobStart.
    job_start: records.CiJobStart = field(default_factory=_no_job_start, kw_only=True)
    item: ItemRecord | None = field(default=None, kw_only=True)


@dataclass(frozen=True)
class LaunchRequest(CallerCode):
    """The launch request holds the episode, owner, caller identity, and memory profile."""
    episode: str
    owner: Owner
    since: float
    identity: Identity
    profile: records.StepProfile | records.ProgramProfile


ReleaseEnding = Literal["result", "handed_off"]


@dataclass(frozen=True)
class ReleaseRequest(CallerCode):
    """The request releases a reservation with its final status."""
    request_id: str
    reservation: str
    status: int
    # "handed_off": the grant only held the place until the command sent its own first step.
    ending: ReleaseEnding = "result"


@dataclass(frozen=True)
class WidthRequest(CallerCode):
    """The request updates the test width of a reservation."""
    request_id: str
    reservation: str
    width: int


@dataclass(frozen=True)
class ParentGateTargets:
    """Show a nested gate's targets on the live parent reservation."""

    reservation: str
    gate_targets: placement.GateTargets


@dataclass(frozen=True)
class BuildHistoryRequest(CallerCode):
    """The request asks for the build history generation."""


@dataclass(frozen=True)
class ViewRequest(CallerCode):
    """The request asks for the queue view."""


@dataclass(frozen=True)
class ExplainRequest(CallerCode):
    """The request asks for the queue explanation."""


@dataclass(frozen=True)
class MineRequest(CallerCode):
    """The request asks for the queue reading for this session."""
    session_id: str


@dataclass(frozen=True)
class WordsNotGiven:
    """The caller gave no --words; the service refuses unless a plain shell asked."""


WORDS_NOT_GIVEN = WordsNotGiven()


@dataclass(frozen=True)
class PrioritySetRequest(CallerCode):
    """Set queue priority for a unit and record the actor and the user's words."""
    request_id: str
    unit: str
    why: str | WordsNotGiven
    actor: str


@dataclass(frozen=True)
class PriorityClearRequest(CallerCode):
    """The request clears queue priority with an actor, optional unit, and the user's words."""
    request_id: str
    actor: str
    unit: str = ""
    why: str | WordsNotGiven = WORDS_NOT_GIVEN


@dataclass(frozen=True)
class QueueDrop:
    neighbor: str
    side: Literal["before", "after"]


@dataclass(frozen=True)
class QueueHeadDrop:
    """Place the step at the head of the full wait order."""


@dataclass(frozen=True)
class QueueMoveRequest(CallerCode):
    request_id: str
    row_id: str
    revision: str
    destination: QueueDrop | QueueHeadDrop


@dataclass(frozen=True)
class QueueUndoRequest(CallerCode):
    request_id: str
    row_id: str
    revision: str
    move_request_id: str


@dataclass(frozen=True)
class KeptPlaceEndRequest(CallerCode):
    """End one kept place from the Builds page and record who ended it, with the words (List 1010)."""
    request_id: str
    kept_id: str
    actor: str
    words: str


@dataclass(frozen=True)
class ServiceReloadRequest(CallerCode):
    """A producer or a showrunner reloads the service in place; the service records who and why (List 1066)."""
    request_id: str
    session: str
    words: str


@dataclass(frozen=True)
class MachinePermissionRequest(CallerCode):
    """A producer pins the next run of one staff member to one machine until a time (List 2602)."""
    request_id: str
    member: str
    machine: str
    until: float
    words: str




@dataclass(frozen=True)
class MachinePinRequest(CallerCode):
    """verify.sh asks which machine a producer pinned the caller's next run to (List 2602).

    `run` is the verify run that asks; a run that was in line at the grant gets no pin (L3152).
    """
    request_id: str
    run: RunIdentity | NoRun = field(default=NO_RUN, kw_only=True)


def parse_run_identity(value: str) -> RunIdentity | NoRun:
    """Parse the run identity (BUILDLOG_RUN: pid and start time) at the client boundary."""
    if sys.platform == "darwin":
        return NO_RUN
    pid, separator, start = value.partition(":")
    if separator and pid.isascii() and pid.isdecimal() and int(pid) > 0 and start.isascii() and start.isdecimal():
        return RunIdentity(int(pid), start)
    return NO_RUN


@dataclass(frozen=True)
class MachinePermission:
    """A producer pins one run of a staff member to one machine (List 2602).

    The next run of the member takes the permission before `until`. Later steps of that run keep the pin until the run ends.
    A run or step that was in line at the grant never takes it: `older` names their run keys and episodes (L2602 part b).
    `pinned` names the run that the permission pinned before its assignment: it keeps the permission past `until`.
    `member_id` is the holder (the unit of a worker). `named_id` is the staff member that the producer named.
    A permission that names a worker covers only that worker; one that names its holder covers the holder's workers (L3152).
    An empty `named_id` is a permission saved before L3152, and it covers the holder's workers.
    """
    member_id: str
    member: str
    producer: str
    machine: str
    words: str
    until: float
    run: RunIdentity | NoRun = NO_RUN
    older: tuple[str, ...] = ()
    pinned: RunIdentity | NoRun = NO_RUN
    named_id: str = ""


@dataclass(frozen=True)
class StepResult:
    """A completed step of a run: its command kind, its target, and its exit status (List 2602)."""
    step: str
    target: str
    macos: bool
    status: int


@dataclass(frozen=True)
class RunSteps:
    """The completed steps of one run. The queue reads them to prove a step fact (List 2602)."""
    run: RunIdentity
    steps: tuple[StepResult, ...] = ()


@dataclass(frozen=True)
class RunWithdrawRequest(CallerCode):
    """A unit removes one of its own waiting runs from the line (List 590)."""
    request_id: str
    run: RunIdentity
    unit: str


@dataclass(frozen=True)
class EndStepPlanRequest(CallerCode):
    """End the caller's plan before its last step."""
    run: RunIdentity


@dataclass(frozen=True)
class QueueMoved:
    row_id: str
    line: records.QueueMoveLine
    old_place: int
    new_place: int
    notice: str = ""


@dataclass(frozen=True)
class QueueMoveConflict:
    line: records.QueueMoveLine
    reason: str


@dataclass(frozen=True)
class TokenWaitRequest(CallerCode):
    """The request marks a reservation as waiting for the Cargo token."""
    request_id: str
    reservation: str


@dataclass(frozen=True)
class WaitingForCloudSlot:
    """The request has no cloud reservation."""


@dataclass(frozen=True)
class ReservedCloudSlot:
    """The request has a reservation and waits for its box launch."""


@dataclass(frozen=True)
class CloudSlotWait:
    """The queued cloud row states whether it holds a slot."""
    used: int
    slots: int
    state: WaitingForCloudSlot | ReservedCloudSlot = field(default_factory=WaitingForCloudSlot)

    @property
    def text(self) -> str:
        if isinstance(self.state, ReservedCloudSlot):
            return "waits for launch"
        return f"waits for a cloud slot: {self.used} of {self.slots} in use"


@dataclass(frozen=True)
class Wait:
    """The wait reply holds its reason, queue position, text, and admission snapshot."""
    reason: records.WaitReason | CloudSlotWait
    position: int
    head: str
    text: str
    snapshot: records.AdmissionWaitSnapshot


@dataclass(frozen=True)
class AcquisitionTiming:
    """Bound acquisition without reading the client account's configuration."""
    silence_seconds: float
    reconnect_seconds: float
    unreachable_limit_seconds: float
    wait_reply_seconds: float = 60.0


PROTOCOL_ACQUISITION_TIMING = AcquisitionTiming(120.0, 2.0, 300.0)


@dataclass(frozen=True)
class CleanupTiming:
    """The timing limits control silence detection and reconnection during cleanup."""
    silence_seconds: float
    reconnect_seconds: float


# These protocol intervals permit cleanup before any configuration is usable.
PROTOCOL_CLEANUP_TIMING = CleanupTiming(120.0, 2.0)
CLEANUP_STRING_MAX = 4096
CLEANUP_STATUS_MIN = -(2 ** 63)
CLEANUP_STATUS_MAX = 2 ** 63 - 1


@dataclass(frozen=True)
class Admitted:
    """The admission grant holds its reservation, memory need, and sampling settings."""
    reservation: str
    need: int
    source: str
    max_path: str
    wave_path: str
    sampling_context: dict[str, object]
    cleanup_timing: CleanupTiming = PROTOCOL_CLEANUP_TIMING


@dataclass(frozen=True)
class RunnerExecutionTiming:
    """The runner timings control program sampling, stop checks, and peak waves."""
    program_sample_seconds: float
    program_stop_seconds: float
    peak_wave_seconds: float


@dataclass(frozen=True)
class RunnerAdmitted(Admitted):
    """The runner admission grant includes execution timings."""
    execution: RunnerExecutionTiming = field(kw_only=True)


@dataclass(frozen=True)
class LaunchAdmitted:
    """The launch grant holds its memory need and estimate source."""
    need: int
    source: str


@dataclass(frozen=True)
class Refused:
    """The reply gives the reason for refusal."""
    reason: str


PLACEMENT_REQUEST_MISSING_REASON = "placement request is missing"
REPLACED_REASON = "a newer run of this unit took its place"
# A withdrawn run records itself as the run that took its place, so this reason needs no saved field (List 590).
WITHDRAWN_REASON = "its unit withdrew this waiting run"
# A refusal under the List 845 rule starts with this text; the client prints it as a rule, not an outage.
# nate via the producer, Dec 9 08:44 HKT (List 2602): one line, first, so the refusal never reads as a missing argument.
NAMED_MACHINES_RULE = "You may not ask for a machine; only a producer can authorize a named machine."


@dataclass(frozen=True)
class Ok:
    """The reply confirms that the request succeeded."""


@dataclass(frozen=True)
class MachinePermissionGranted:
    """The reply names the member, the machine and the time at which the permission ends if no run uses it."""
    member: str
    machine: str
    until: float


@dataclass(frozen=True)
class MachinePin:
    """The machine a producer pinned the caller's next run to; empty when no permission waits (List 2602)."""
    machine: str
    producer: str = ""
    words: str = ""


@dataclass(frozen=True)
class BuildHistoryReply:
    """The reply holds the current build history generation."""
    generation: int


@dataclass(frozen=True)
class LocalAdmissionContext:
    """The context holds the local command, test width, and admission options."""
    argv: tuple[str, ...]
    cwd: str
    sidecar: str
    call: records.Call
    test_width: records.TestWidth
    fresh_test: bool
    token_back_at: float = 0.0
    trace_sampling: TraceSampling = field(default=ScopeTraceSampling(), kw_only=True)
    memory_kill_retry: bool = field(default=False, kw_only=True)
    # The check-once admit of a cargo wrapper step (List 2710 phase 5). It replaces an AdmitRequest, so the queue
    # gives it only the local machine, as it gives an AdmitRequest (L5641).
    admit_only: bool = field(default=False, kw_only=True)


@dataclass(frozen=True)
class LocalAdmissionUnavailable:
    """The reason explains why local admission context is unavailable."""
    reason: str


@dataclass(frozen=True)
class PlacementRequest(CallerCode):
    """The request holds placement constraints, caller identity, and local prerequisites."""
    episode: str
    owner: placement.SubmittingOwner
    since: float
    profile: records.StepProfile | records.ProgramProfile
    constraints: placement.PlacementConstraints
    identity: Identity = field(default_factory=lambda: Identity("", "", "", ""))
    run: RunIdentity | NoRun = NO_RUN
    local: LocalAdmissionContext | LocalAdmissionUnavailable = LocalAdmissionUnavailable("not supplied")
    prerequisite: placement.LocalExecutionPrerequisite = field(default_factory=lambda: placement.TokenNotRequired())
    purpose: placement.PlacementPurpose = field(default_factory=lambda: placement.NormalStep())
    # Where the caller lets the step run. The queue stores it on the waiter for the Builds page.
    route: target_config.StepRoute = target_config.ANY_ELIGIBLE_TARGET
    plan: records.StepPlan | records.NoStepPlan = field(default_factory=lambda: records.NoStepPlan(), kw_only=True)


@dataclass(frozen=True)
class PlacementStatusRequest(CallerCode):
    """The request asks for the status of an episode and attempt."""
    episode: str
    attempt: str
    include_permission: bool = False


@dataclass(frozen=True)
class LaunchPermissionNotReported:
    """The status reply does not identify the launch permission."""


LAUNCH_PERMISSION_NOT_REPORTED = LaunchPermissionNotReported()


@dataclass(frozen=True)
class KnownPlacementStatus:
    """The status holds a known assignment, its state, and provider claim.

    A permission request also gets the final report. A reply from an older service has no report.
    """
    assignment: placement.PlacementAssignment
    state: placement.AssignmentState
    claim: placement.ProviderClaimReference | placement.NoProviderClaim
    permission: placement.LaunchPermission | LaunchPermissionNotReported = LAUNCH_PERMISSION_NOT_REPORTED
    report: placement.TerminalAttemptReport | placement.NoTerminalReport = placement.NoTerminalReport()


@dataclass(frozen=True)
class UnknownPlacementStatus:
    """The requested episode and attempt have no known placement status."""
    episode: str
    attempt: str


@dataclass(frozen=True)
class PlacementStatusReply:
    """The reply holds the known or unknown placement status."""
    status: KnownPlacementStatus | UnknownPlacementStatus


@dataclass(frozen=True)
class PrerequisiteReport(CallerCode):
    """The report updates local execution prerequisites for an episode and owner."""
    request_id: str
    episode: str
    owner: placement.SubmittingOwner
    prerequisite: placement.LocalExecutionPrerequisite


@dataclass(frozen=True)
class CancelPlacement(CallerCode):
    """The request cancels an episode for its owner with a reason."""
    request_id: str
    episode: str
    owner: placement.SubmittingOwner
    reason: str


def placement_configuration_digest(target_name: str, settings: placement.ProviderSettings, *,
                                   targets: Iterable[target_config.Target],
                                   read_bytes: Callable[[Path], bytes]) -> str:
    """Hash the configuration for placement or an adapter refusal."""
    from scripts.lib import conf

    paths = {conf.path("build_targets"), conf.path("build_admission"), conf.path("mac_test")}
    if isinstance(settings, placement.ExplicitProviderSettings):
        paths.add(settings.path)
    for target in targets:
        if isinstance(target, target_config.SshTarget) and target.name == target_name:
            paths.add(target.settings)
    digest = hashlib.sha256()
    for path in sorted(paths):
        digest.update(str(path).encode())
        try:
            contents = read_bytes(path)
        except FileNotFoundError:
            contents = b"missing"
        except OSError as error:
            # The provider reads and reports its own settings error.
            digest.update(b"\0unreadable\0")
            contents = type(error).__name__.encode()
        digest.update(contents)
    return digest.hexdigest()


@dataclass(frozen=True)
class ClaimFailure(CallerCode):
    """The report holds an assignment, failed provider claim, and reason."""
    request_id: str
    assignment: placement.PlacementAssignment
    reason: str
    claim: placement.ProviderClaimReference | placement.NoProviderClaim = field(
        default_factory=lambda: placement.NoProviderClaim())
    refusal_settings: records.RefusalSettings | records.NoRefusalSettings = field(
        default_factory=lambda: records.NoRefusalSettings())


@dataclass(frozen=True)
class ConsumePermission(CallerCode):
    """The request consumes launch permission for an assignment and claim holder."""
    request_id: str
    assignment: placement.PlacementAssignment
    claim: placement.ProviderClaimReference
    holder: placement.ClaimHolderIdentity | placement.ClaimHolderUnconfirmed = field(
        default_factory=lambda: placement.ClaimHolderUnconfirmed("not supplied"))
    guest_proof_required: bool = False


@dataclass(frozen=True)
class ExecutionReport(CallerCode):
    """The report holds assignment, claim, execution evidence, outcome, and path state."""
    request_id: str
    assignment: placement.PlacementAssignment
    claim: placement.ProviderClaimReference | placement.NoProviderClaim
    evidence: execution_identity.ExecutionEvidence
    outcome: placement.AttemptOutcome = field(default_factory=lambda: placement.AttemptOutcomeUnavailable("not supplied"))
    path: placement.DispatchPathState = field(default_factory=lambda: placement.DispatchPathPending("not confirmed"))
    # True when the request or the tested tree is at fault, so the run ends. The name is kept for old trees.
    aws_run_word_refused: bool = False


@dataclass(frozen=True)
class SettlementRequest:
    """Ask the queue to confirm settlement for an exact gate attempt."""
    assignment: placement.PlacementAssignment


@dataclass(frozen=True)
class PlacementEvidenceWait:
    """Placement waits for host evidence."""


@dataclass(frozen=True)
class PlacementResourceWait:
    """Placement waits for this resource with a reason and holder."""
    resource: str
    reason: str
    holder: placement.ResourceHolder = field(default_factory=lambda: placement.ResourceHolderUnknown())
    aws_gate_refusal: records.AwsGateRefusal = field(default_factory=lambda: records.NoAwsGateRefusal(), kw_only=True)


@dataclass(frozen=True)
class PlacementWait:
    """The wait holds candidate eligibility, queue position, and provider diagnostics."""
    episode: str
    since: float
    position: int
    eligibility: tuple[placement.CandidateEligibility, ...]
    wait: Wait | PlacementEvidenceWait | PlacementResourceWait = field(default_factory=PlacementEvidenceWait)
    provider_diagnostics: tuple[placement.BusyProviderDiagnostic, ...] = ()
    mac_disk_exclusions: tuple[str, ...] = ()
    retry_notices: tuple[placement.ProviderRetryNotice, ...] = ()


@dataclass(frozen=True)
class Assignment:
    """The reply holds a placement assignment and provider diagnostics."""
    assignment: placement.PlacementAssignment
    provider_diagnostics: tuple[placement.BusyProviderDiagnostic, ...] = ()
    mac_disk_exclusions: tuple[str, ...] = ()
    hana_image_stale: bool = False
    item: ItemRecord | None = field(default=None, kw_only=True)


@dataclass(frozen=True)
class LocalPlacementGranted:
    """The reply pairs a local assignment with its memory admission grant."""
    assignment: placement.PlacementAssignment
    grant: Admitted
    provider_diagnostics: tuple[placement.BusyProviderDiagnostic, ...] = ()
    mac_disk_exclusions: tuple[str, ...] = ()
    hana_image_stale: bool = False
    item: ItemRecord | None = field(default=None, kw_only=True)


@dataclass(frozen=True)
class FirstAuthorization:
    """Authorize the claim and give Hana GPU its saved sidecar, if supplied."""
    assignment: placement.PlacementAssignment
    claim: placement.ProviderClaimReference
    sidecar: str = ""
    item: ItemRecord | None = field(default=None, kw_only=True)


@dataclass(frozen=True)
class DispatchStatus:
    """The dispatch status holds assignment state, launch permission, and retry decision."""
    assignment: placement.PlacementAssignment | placement.UnknownAssignment
    state: placement.AssignmentState
    permission: placement.LaunchPermission | placement.NoLaunchPermission
    reason: str = ""
    retry: placement.RetryDecision = field(default_factory=lambda: placement.DoNotRetry("attempt is not settled"))


Request = (VerifyRunSlotRequest | ServiceEstimateRequest | AdmitRequest | LaunchRequest
           | ReleaseRequest | WidthRequest | ParentGateTargets | ViewRequest
           | BuildHistoryRequest | ExplainRequest | MineRequest | PrioritySetRequest | PriorityClearRequest
           | QueueMoveRequest | QueueUndoRequest | KeptPlaceEndRequest | ServiceReloadRequest | RunWithdrawRequest
           | MachinePermissionRequest | MachinePinRequest | TokenWaitRequest | EndStepPlanRequest
           | PlacementRequest | PlacementStatusRequest | ClaimFailure | ConsumePermission | ExecutionReport
           | SettlementRequest | PrerequisiteReport | CancelPlacement)

Reply = (VerifyRunSlotWaiting
         | Wait | RunnerAdmitted | Admitted | LaunchAdmitted | Refused | Ok | MachinePermissionGranted | MachinePin | BuildHistoryReply
         | PlacementWait | Assignment | LocalPlacementGranted | FirstAuthorization | DispatchStatus | PlacementStatusReply
         | QueueMoved | QueueMoveConflict)

_GROUPED_CLOUD_ADMIT = "cloud_group_admit"
_UNIT_PRIORITY_ONLY = "priority applies to a unit"
_REQUESTS: dict[str, type] = {
    "verify_run_slot": VerifyRunSlotRequest,
    "service_estimate": ServiceEstimateRequest, "admit": AdmitRequest, "launch": LaunchRequest, "release": ReleaseRequest,
    "width": WidthRequest, "parent_gate_targets": ParentGateTargets, "view": ViewRequest, "explain": ExplainRequest,
    "build_history": BuildHistoryRequest, "mine": MineRequest,
    "queue_move": QueueMoveRequest, "queue_undo": QueueUndoRequest, "kept_place_end": KeptPlaceEndRequest,
    "service_reload": ServiceReloadRequest, "run_withdraw": RunWithdrawRequest,
    "machine_permission": MachinePermissionRequest,
    "machine_pin": MachinePinRequest,
    "end_step_plan": EndStepPlanRequest,
    "priority_set": PrioritySetRequest, "priority_clear": PriorityClearRequest, "token_wait": TokenWaitRequest,
    "placement": PlacementRequest, "placement_status": PlacementStatusRequest, "claim_failure": ClaimFailure,
    "consume_permission": ConsumePermission, "execution_report": ExecutionReport, "settlement": SettlementRequest,
    "prerequisite": PrerequisiteReport, "cancel_placement": CancelPlacement,
    _GROUPED_CLOUD_ADMIT: AdmitRequest,
}
REPLY_TYPES: dict[str, type] = {
    "verify_run_slot_waiting": VerifyRunSlotWaiting,
    "wait": Wait, "runner_admitted": RunnerAdmitted, "admitted": Admitted, "launch_admitted": LaunchAdmitted,
    "queue_moved": QueueMoved, "queue_move_conflict": QueueMoveConflict,
    "build_history": BuildHistoryReply, "refused": Refused, "ok": Ok,
    "machine_permission_granted": MachinePermissionGranted,
    "machine_pin": MachinePin,
    "placement_wait": PlacementWait, "assignment": Assignment,
    "first_authorization": FirstAuthorization, "dispatch_status": DispatchStatus,
    "local_placement_granted": LocalPlacementGranted, "placement_status": PlacementStatusReply,
}
_PLACEMENT_TYPES = (PlacementStatusRequest, PlacementStatusReply, PlacementRequest, ClaimFailure, ConsumePermission,
                    ExecutionReport, SettlementRequest, PrerequisiteReport, CancelPlacement,
                    PlacementWait, Assignment, LocalPlacementGranted, FirstAuthorization, DispatchStatus)
T = TypeVar("T")


def admission_socket_path() -> Path:
    from scripts.build_hold.override_guard import refuse_overrides
    refuse_overrides(Path(__file__).with_name("admission_protocol.py"), "build_queue/admission_protocol.py")
    return Path(os.environ.get("ADMISSION_SOCKET") or DEFAULT_ADMISSION_SOCKET)


def encode_record(value: object) -> str:
    """State and message payloads have exactly the domain codec's representation."""
    return _encode_plain(codec.snapshot_value(value))


def _encode_plain(value: object) -> str:
    """Encode a value that the domain codec already converted."""
    return json.dumps(value, separators=(",", ":"), ensure_ascii=False, allow_nan=False)


def _read_wire_record(record: dict[str, object]) -> dict[str, object]:
    # Phase 33: older clients sent ShapeP90 with a fixed ten-percent share.
    if record.get("kind") == "ShapeP90":
        return {**record, "kind": "ShapeRankedPeak", "share_percent": 10}
    priority = record.get("priority")
    if isinstance(priority, dict):
        record["priority"] = records.upgrade_queue_priority(cast(dict[str, object], priority))
    return record


def _placement_wire_defaults(record: dict[str, object]) -> dict[str, object]:
    """Decode older placement messages into semantic recovery states."""
    record = _read_wire_record(record)
    if record.get("kind") == "AdoptedProviderClaim" and "holder" not in record:
        return {**record, "holder": {"kind": "ClaimHolderUnconfirmed", "reason": "older holder evidence"}}
    if record.get("kind") == "ExecutionReport" and isinstance(record.get("outcome"), str):
        return {**record, "outcome": {"kind": "AttemptOutcomeUnavailable", "reason": record["outcome"] or "older outcome"}}
    return record


# Only these record kinds have a field that the wire form leaves out or renames.
_WIRE_SHAPED_KINDS = frozenset({"AdmitRequest", "PlacementRequest", "ServiceEstimateRequest", "LocalAdmissionContext",
                                "ConsumePermission", "CloudPlace", "CloudSlotWait", "ShapeRankedPeak"})


def _write_wire_record(value: object) -> object:
    # The codec output holds only plain lists, dicts and scalars, so a scalar needs no call.
    if type(value) is list:
        return [_write_wire_record(item) if type(item) in (list, dict) else item
                for item in cast(list[object], value)]
    if type(value) is not dict:
        return value
    record = {key: _write_wire_record(item) if type(item) in (list, dict) else item
              for key, item in cast(dict[str, object], value).items()}
    if "gate_targets" in record and record["gate_targets"] is None:
        del record["gate_targets"]
    if "item" in record and record["item"] is None:
        del record["item"]
    if record.get("kind") == "Identity" and record.get("run_kind") == {"kind": "StandardRun"}:
        del record["run_kind"]
    if record.get("kind") == "QueueMoved" and record.get("notice") == "":
        del record["notice"]
    if record.get("kind") not in _WIRE_SHAPED_KINDS:
        return record
    if record.get("plan") == {"kind": "NoStepPlan"}:
        del record["plan"]
    if (record.get("kind") in ("AdmitRequest", "ServiceEstimateRequest")
            and record.get("route") == codec.snapshot_value(records.DIRECT_CARGO)):
        del record["route"]
    # An older reader has no session field; a request with no session leaves it out.
    if record.get("kind") == "AdmitRequest" and record.get("session") == {"kind": "SessionNotSent"}:
        del record["session"]
    if (record.get("kind") in ("AdmitRequest", "LocalAdmissionContext")
            and record.get("trace_sampling") == {"kind": "ScopeTraceSampling"}):
        del record["trace_sampling"]
    # An older reader has no retry mark; a first attempt leaves it out (List 888).
    if record.get("kind") in ("AdmitRequest", "LocalAdmissionContext") and record.get("memory_kill_retry") is False:
        del record["memory_kill_retry"]
    # An older reader has no admit mark; a placement that is not an admit leaves it out (L5641).
    if record.get("kind") == "LocalAdmissionContext" and record.get("admit_only") is False:
        del record["admit_only"]
    if record.get("kind") == "ConsumePermission" and record.get("guest_proof_required") is False:
        del record["guest_proof_required"]
    if record.get("kind") == "CloudPlace" and record.get("group") == codec.snapshot_value(NO_CLOUD_GROUP):
        del record["group"]
    if record.get("kind") == "CloudSlotWait" and record.get("state") == {"kind": "WaitingForCloudSlot"}:
        del record["state"]
    # Phase 33: a config change introduces other shares after deployment of the new service.
    if record.get("kind") == "ShapeRankedPeak" and record.get("share_percent") == 10:
        record["kind"] = "ShapeP90"
        del record["share_percent"]
    return record


def parse_record(text: str, schema: type[T]) -> T:
    value = cast(object, json.loads(text, object_hook=_read_wire_record))
    if getattr(schema, "__name__", "") == "QueuePriority" and isinstance(value, dict):
        value = records.upgrade_queue_priority(cast(dict[str, object], value))
    return _parse_value(value, schema)


def _parse_value(value: object, schema: type[T]) -> T:
    if schema is PrioritySetRequest and isinstance(value, dict):
        value = cast(dict[str, object], value)
        if "target" in value:
            raise ValueError(_UNIT_PRIORITY_ONLY)
    if schema in (QueueMoveRequest, QueueUndoRequest):
        if not isinstance(value, dict):
            raise ValueError("Invalid queue move request.")
        value = cast(dict[str, object], value)
        allowed = set(codec.record_field_names(schema)) | {"kind"}
        if value.keys() - allowed:
            raise ValueError("Unexpected queue move request field.")
    return cast(T, codec.parse_snapshot_value(value, schema))


def encode_envelope(value: object, variants: dict[str, type], version: int = VERSION) -> str:
    name = next((name for name, schema in variants.items() if type(value) is schema), None)
    if name is None:
        raise ValueError("unknown admission message")
    if version < 3 and type(value) in _PLACEMENT_TYPES:
        raise ValueError("placement requires version 3")
    # The codec converts the payload one time; a second walk of the plain result gives the same value.
    data = _write_wire_record(codec.snapshot_value(value))
    return _encode_plain({"v": version, "type": name, "data": data}) + "\n"


def parse_envelope(line: str | bytes, variants: dict[str, type]) -> tuple[int, object]:
    try:
        value = cast(object, json.loads(line, object_hook=_placement_wire_defaults))
        if not isinstance(value, dict):
            raise ValueError("invalid admission envelope")
        envelope = cast(dict[str, object], value)
        version = envelope.get("v")
        if type(version) is not int or not 1 <= version <= VERSION:
            raise UnsupportedVersion(version)
        name = envelope.get("type")
        if not isinstance(name, str) or set(envelope) != {"v", "type", "data"}:
            raise ValueError("invalid admission envelope")
        if variants is _REQUESTS and name == "priority_run_set":
            raise ValueError(_UNIT_PRIORITY_ONLY)
        schema = variants.get(name)
        if schema is None:
            raise ValueError("invalid admission envelope")
        if version < 3 and schema in _PLACEMENT_TYPES:
            raise ValueError("placement requires version 3")
        return version, cast(object, _parse_value(envelope["data"], schema))
    except (ArithmeticError, KeyError, RecursionError, TypeError, UnicodeError) as error:
        raise ValueError("invalid admission message") from error


def _validate_cleanup(request: Request) -> None:
    if not isinstance(request, (ReleaseRequest, TokenWaitRequest)):
        return
    fields = (request.request_id, request.reservation, request.code_version)
    if any(len(value) > CLEANUP_STRING_MAX for value in fields):
        raise ValueError(f"cleanup string exceeds {CLEANUP_STRING_MAX} characters")
    if isinstance(request, ReleaseRequest) and not CLEANUP_STATUS_MIN <= request.status <= CLEANUP_STATUS_MAX:
        raise ValueError("cleanup status exceeds signed 64-bit range")


def encode_request(request: Request) -> str:
    _validate_cleanup(request)
    if (isinstance(request, AdmitRequest) and isinstance(request.place, CloudPlace)
            and isinstance(request.place.group, CloudGroup)):
        # An older service must refuse the request before it can grant one slot.
        return encode_envelope(request, {_GROUPED_CLOUD_ADMIT: AdmitRequest})
    return encode_envelope(request, _REQUESTS)


def parse_request(line: str | bytes) -> Request:
    return parse_request_envelope(line)[1]


def parse_request_envelope(line: str | bytes) -> tuple[int, Request]:
    version, value = parse_envelope(line, _REQUESTS)
    request = cast(Request, value)
    _validate_cleanup(request)
    return version, request


def noncleanup_request_started(data: bytes) -> bool:
    """Identify a noncleanup header before its request body is complete."""
    source = data.decode("utf-8", errors="replace").lstrip()
    if not source.startswith("{"):
        return False
    decoder = json.JSONDecoder()
    rest = source[1:].lstrip()
    try:
        while rest:
            key, end = cast(tuple[object, int], decoder.raw_decode(rest))
            rest = rest[end:].lstrip()
            if not rest.startswith(":"):
                return False
            value, end = cast(tuple[object, int], decoder.raw_decode(rest[1:].lstrip()))
            if key == "type":
                return isinstance(value, str) and _REQUESTS.get(value) not in (ReleaseRequest, TokenWaitRequest)
            rest = rest[1:].lstrip()[end:].lstrip()
            if not rest.startswith(","):
                return False
            rest = rest[1:].lstrip()
    except ValueError:
        pass
    return False


def parse_reply(line: str | bytes, request: Request | None = None) -> Reply:
    reply = cast(Reply, parse_envelope(line, REPLY_TYPES)[1])
    if (isinstance(request, LaunchRequest) and isinstance(reply, Admitted)
            or isinstance(request, (AdmitRequest, ServiceEstimateRequest)) and isinstance(reply, LaunchAdmitted)):
        raise ValueError("admission outcome does not match request")
    return reply


def encode_reply(reply: Reply, *, version: int = VERSION) -> str:
    return encode_envelope(reply, REPLY_TYPES, version)


def read_assignment_text(path: Path) -> str:
    def open_assignment(name: str, flags: int) -> int:
        return os.open(name, flags | os.O_NONBLOCK)

    with open(path, "rb", opener=open_assignment) as stream:
        if not S_ISREG(os.fstat(stream.fileno()).st_mode):
            raise AdmissionUnavailable("the assignment file must be a regular file")
        data = stream.read(ASSIGNMENT_MAX_BYTES + 1)
    if len(data) > ASSIGNMENT_MAX_BYTES:
        raise AdmissionUnavailable("the assignment file exceeds its size limit")
    return data.decode("utf-8")


def read_assignment(path: Path) -> Assignment | LocalPlacementGranted:
    reply = parse_reply(read_assignment_text(path))
    if isinstance(reply, (Assignment, LocalPlacementGranted)):
        return reply
    raise AdmissionUnavailable("file contains no assigned attempt")


def assignment_what(path: Path) -> str:
    """The `what` text that a caller writes in the assignment file before placement; empty when it gave none.

    mac_queue_run writes `episode`, `pid` and `what`. A placement replaces the file only after its request
    carries the text to the queue, and the queue record keeps the text."""
    try:
        value = cast(object, json.loads(read_assignment_text(path)))
    except (OSError, ValueError, AdmissionUnavailable):
        return ""
    what = cast(dict[str, object], value).get("what") if isinstance(value, dict) else ""
    return what if isinstance(what, str) else ""


def write_assignment(path: Path, reply: Assignment | LocalPlacementGranted) -> None:
    write_text_atomic(path, encode_reply(reply))


# JSON escapes one character into at most six ASCII bytes; include the newline.
CLEANUP_REQUEST_MAX_BYTES = max(len(encode_request(ReleaseRequest(
    "\0" * CLEANUP_STRING_MAX, "\0" * CLEANUP_STRING_MAX, status, "handed_off",
    code_version="\0" * CLEANUP_STRING_MAX)).encode())
    for status in (CLEANUP_STATUS_MIN, CLEANUP_STATUS_MAX))
