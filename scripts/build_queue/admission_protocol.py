"""Admission wire types with the queue records used by view replies.

The view replies live in admission_view, which loads the admission records.
This module loads that module on first use, so admission and release callers start without the records.
"""
from __future__ import annotations

from typing import TYPE_CHECKING, cast

from scripts.build_queue.admission_code import (
    ADMISSION_CODE_PATHS as ADMISSION_CODE_PATHS,
    admission_code_version as admission_code_version,
)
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
    CallerCode as CallerCode,
    AdmitRequest as AdmitRequest,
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

if TYPE_CHECKING:
    from scripts.build_queue.admission_view import (
        CloudRow as CloudRow,
        CloudQueueRead as CloudQueueRead,
        ViewReply as ViewReply,
        ExplainReply as ExplainReply,
        MineReply as MineReply,
        Profile as Profile,
    )

    Reply = WireReply | ViewReply | ExplainReply | MineReply

_VIEW_NAMES = frozenset(("CloudRow", "CloudQueueRead", "ViewReply", "ExplainReply", "MineReply", "Profile"))


def __getattr__(name: str) -> object:
    """Load the view replies on first use."""
    from scripts.build_queue import admission_view as view

    if name in _VIEW_NAMES:
        return cast(object, getattr(view, name))
    if name == "Reply":
        return WireReply | view.ViewReply | view.ExplainReply | view.MineReply
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


def encode_reply(reply: Reply, *, version: int = VERSION) -> str:
    if type(reply) in REPLY_TYPES.values():
        return encode_envelope(reply, REPLY_TYPES, version)
    from scripts.build_queue import admission_records as records, admission_view as view

    if version == 1 and isinstance(reply, (view.ViewReply, view.MineReply)) and isinstance(reply.reading, view.CloudQueueRead):
        reading = reply.reading
        local = records.QueueRead(reading.view, reading.explanation, reading.ordered, reading.diagnostics)
        reply = type(reply)(local)
    return encode_envelope(reply, view.ALL_REPLIES, version)


def parse_reply(line: str | bytes, request: Request | None = None) -> Reply:
    try:
        parsed = parse_envelope(line, REPLY_TYPES)[1]
    except ValueError:
        from scripts.build_queue import admission_view as view

        parsed = parse_envelope(line, view.ALL_REPLIES)[1]
    reply = cast("Reply", parsed)
    if (isinstance(request, LaunchRequest) and isinstance(reply, Admitted)
            or isinstance(request, (AdmitRequest, ServiceEstimateRequest)) and isinstance(reply, LaunchAdmitted)):
        raise ValueError("admission outcome does not match request")
    return reply
