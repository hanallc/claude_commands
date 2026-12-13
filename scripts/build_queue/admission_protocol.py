"""Admission wire types with the queue records used by view replies."""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import cast

from scripts.build_queue.admission_code import (
    ADMISSION_CODE_PATHS as ADMISSION_CODE_PATHS,
    admission_code_version as admission_code_version,
)
from scripts.build_queue import admission_records as records
from scripts.build_queue import cloud_progress, progress_profile
from scripts.build_queue.placement import (
    ClaimHolderIdentity as ClaimHolderIdentity,
    ClaimHolderUnconfirmed as ClaimHolderUnconfirmed,
    TokenRequired as TokenRequired,
    TokenHeld as TokenHeld,
    TokenNotRequired as TokenNotRequired,
    LocalExecutionPrerequisite as LocalExecutionPrerequisite,
    NormalStep as NormalStep,
    SpeculativeCopy as SpeculativeCopy,
    PlacementPurpose as PlacementPurpose,
    AttemptRunning as AttemptRunning,
    AttemptCompleted as AttemptCompleted,
    PrelaunchRefused as PrelaunchRefused,
    AttemptDeclined as AttemptDeclined,
    AttemptCancelled as AttemptCancelled,
    AttemptOutcomeUnavailable as AttemptOutcomeUnavailable,
    AttemptOutcome as AttemptOutcome,
    RetryAt as RetryAt,
    DoNotRetry as DoNotRetry,
    RetryDecision as RetryDecision,
    DispatchPathSettled as DispatchPathSettled,
    DispatchPathPending as DispatchPathPending,
)
from scripts.build_queue.admission_wire import (
    AdmissionUnavailable as AdmissionUnavailable,
    UnsupportedVersion as UnsupportedVersion,
    Owner as Owner,
    RunIdentity as RunIdentity,
    NoRun as NoRun,
    LocalPlace as LocalPlace,
    CloudPlace as CloudPlace,
    RunPlace as RunPlace,
    Identity as Identity,
    AskedMachines as AskedMachines,
    NoAskedMachine as NoAskedMachine,
    NO_ASKED_MACHINE as NO_ASKED_MACHINE,
    StepFactWord as StepFactWord,
    ParentReservation as ParentReservation,
    NoParentReservation as NoParentReservation,
    NO_PARENT_RESERVATION as NO_PARENT_RESERVATION,
    CallerCode as CallerCode,
    AdmitRequest as AdmitRequest,
    EndStepPlanRequest as EndStepPlanRequest,
    ScopeTraceSampling as ScopeTraceSampling,
    ProcessTreeTraceSampling as ProcessTreeTraceSampling,
    TraceSampling as TraceSampling,
    SessionNotSent as SessionNotSent,
    ServiceEstimateRequest as ServiceEstimateRequest,
    VerifyRunSlotRequest as VerifyRunSlotRequest,
    VerifyRunSlotWaiting as VerifyRunSlotWaiting,
    LaunchRequest as LaunchRequest,
    ReleaseRequest as ReleaseRequest,
    ReleaseEnding as ReleaseEnding,
    WidthRequest as WidthRequest,
    BuildHistoryRequest as BuildHistoryRequest,
    ViewRequest as ViewRequest,
    ExplainRequest as ExplainRequest,
    MineRequest as MineRequest,
    QueueMoveRequest as QueueMoveRequest,
    QueueDrop as QueueDrop,
    QueueHeadDrop as QueueHeadDrop,
    QueueUndoRequest as QueueUndoRequest,
    KeptPlaceEndRequest as KeptPlaceEndRequest,
    ServiceReloadRequest as ServiceReloadRequest,
    MachinePermissionRequest as MachinePermissionRequest,
    MachinePermission as MachinePermission,
    RunSteps as RunSteps,
    StepResult as StepResult,
    MachinePermissionGranted as MachinePermissionGranted,
    MachineAsk as MachineAsk,
    MachineRefusalRequest as MachineRefusalRequest,
    MachineRefused as MachineRefused,
    MachinePin as MachinePin,
    MachinePinRequest as MachinePinRequest,
    RunWithdrawRequest as RunWithdrawRequest,
    QueueMoved as QueueMoved,
    QueueMoveConflict as QueueMoveConflict,
    PrioritySetRequest as PrioritySetRequest,
    PriorityClearRequest as PriorityClearRequest,
    WordsNotGiven as WordsNotGiven,
    WORDS_NOT_GIVEN as WORDS_NOT_GIVEN,
    TokenWaitRequest as TokenWaitRequest,
    CloudSlotWait as CloudSlotWait,
    Wait as Wait,
    AcquisitionTiming as AcquisitionTiming,
    CleanupTiming as CleanupTiming,
    Admitted as Admitted,
    RunnerExecutionTiming as RunnerExecutionTiming,
    RunnerAdmitted as RunnerAdmitted,
    LaunchAdmitted as LaunchAdmitted,
    Refused as Refused,
    PLACEMENT_REQUEST_MISSING_REASON as PLACEMENT_REQUEST_MISSING_REASON,
    Ok as Ok,
    BuildHistoryReply as BuildHistoryReply,
    PlacementRequest as PlacementRequest,
    LocalAdmissionContext as LocalAdmissionContext,
    LocalAdmissionUnavailable as LocalAdmissionUnavailable,
    PrerequisiteReport as PrerequisiteReport,
    CancelPlacement as CancelPlacement,
    ClaimFailure as ClaimFailure,
    ConsumePermission as ConsumePermission,
    ExecutionReport as ExecutionReport,
    SettlementRequest as SettlementRequest,
    PlacementWait as PlacementWait,
    PlacementResourceWait as PlacementResourceWait,
    PlacementEvidenceWait as PlacementEvidenceWait,
    Assignment as Assignment,
    LocalPlacementGranted as LocalPlacementGranted,
    FirstAuthorization as FirstAuthorization,
    DispatchStatus as DispatchStatus,
    VERSION as VERSION,
    NO_RUN as NO_RUN,
    PROTOCOL_ACQUISITION_TIMING as PROTOCOL_ACQUISITION_TIMING,
    PROTOCOL_CLEANUP_TIMING as PROTOCOL_CLEANUP_TIMING,
    CLEANUP_STRING_MAX as CLEANUP_STRING_MAX,
    CLEANUP_STATUS_MIN as CLEANUP_STATUS_MIN,
    CLEANUP_STATUS_MAX as CLEANUP_STATUS_MAX,
    CLEANUP_REQUEST_MAX_BYTES as CLEANUP_REQUEST_MAX_BYTES,
    Request as Request,
    Reply as WireReply,
    admission_socket_path as admission_socket_path,
    encode_record as encode_record,
    parse_record as parse_record,
    encode_envelope,
    parse_envelope,
    encode_request as encode_request,
    parse_request as parse_request,
    parse_request_envelope as parse_request_envelope,
    noncleanup_request_started as noncleanup_request_started,
    REPLY_TYPES,
)

Profile = records.StepProfile | records.ProgramProfile


@dataclass(frozen=True)
class CloudRow:
    """The cloud queue row holds caller identity, placement, progress, and wait state."""
    owner: Owner
    identity: Identity
    place: CloudPlace
    since: float
    started_at: float
    progress: cloud_progress.CloudProgress | cloud_progress.NoCloudProgress
    counter: progress_profile.ProgressCounter | progress_profile.NoCounter
    wait: CloudSlotWait | records.ReadyForAdmission


@dataclass(frozen=True)
class CloudQueueRead(records.QueueRead):
    """The queue reading includes cloud rows, slot capacity, used slots, and stale push counts."""
    cloud: tuple[CloudRow, ...] = ()
    cloud_slots: int = 0
    cloud_gate_stale_pushes: int = field(kw_only=True)
    # Used slots count cloud places and current scaler assignments, as admission counts them.
    cloud_slots_used: int = field(default=0, kw_only=True)


@dataclass(frozen=True)
class ViewReply:
    """The reply holds the local or cloud queue reading."""
    reading: records.QueueRead | CloudQueueRead


@dataclass(frozen=True)
class ExplainReply:
    """The reply holds the queue explanation and configuration diagnostics."""
    explanation: records.QueueExplanation
    diagnostics: tuple[records.ConfigurationDiagnostic, ...] = ()


@dataclass(frozen=True)
class MineReply:
    """The reply holds the queue reading requested by a session."""
    reading: records.QueueRead | CloudQueueRead


Reply = WireReply | ViewReply | ExplainReply | MineReply

_REPLIES: dict[str, type] = {**REPLY_TYPES, "view": ViewReply, "explain": ExplainReply, "mine": MineReply}


def encode_reply(reply: Reply, *, version: int = VERSION) -> str:
    if version == 1 and isinstance(reply, (ViewReply, MineReply)) and isinstance(reply.reading, CloudQueueRead):
        reading = reply.reading
        local = records.QueueRead(reading.view, reading.explanation, reading.ordered, reading.diagnostics)
        reply = type(reply)(local)
    return encode_envelope(reply, _REPLIES, version)


def parse_reply(line: str | bytes, request: Request | None = None) -> Reply:
    reply = cast(Reply, parse_envelope(line, _REPLIES)[1])
    if (isinstance(request, LaunchRequest) and isinstance(reply, Admitted)
            or isinstance(request, (AdmitRequest, ServiceEstimateRequest)) and isinstance(reply, LaunchAdmitted)):
        raise ValueError("admission outcome does not match request")
    return reply
