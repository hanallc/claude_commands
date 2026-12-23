"""Read the admission service state and its saved records."""
from __future__ import annotations

from dataclasses import dataclass, field, replace
import json
from pathlib import Path
import sys
from typing import Literal, cast

from scripts.build_queue import admission_protocol as wire, admission_records as records
from scripts.build_queue import admission_wire as status_wire
from scripts.build_queue import approved_moves, person_actions, placement
from scripts.build_queue.admission_jobs import GATE_JOB_NOT_RECORDED, GateJobNotRecorded, StepJob
from scripts.lib import test_phase
from scripts.lint import memory_admit as gate
from scripts.production import staff


@dataclass(frozen=True)
class SourceAlert:
    key: str
    message: str

    @property
    def prefix(self) -> str:
        return self.key.rpartition(":")[0] + ":"


@dataclass(frozen=True)
class SourceAlertClear:
    prefix: str
    observed_at: float


@dataclass(frozen=True)
class OrderNotStarted:
    pass


@dataclass(frozen=True)
class NoLostLaunch:
    """The queue has no lost launch for this episode."""


@dataclass(frozen=True)
class TokenNotLeft:
    pass


@dataclass(frozen=True)
class WaiterPlace:
    owner: wire.Owner
    since: float
    episode: str
    priority_since: float | OrderNotStarted = OrderNotStarted()
    token_left_at: float | TokenNotLeft = TokenNotLeft()
    queue_identity: records.QueueLifeIdentity = field(kw_only=True)
    landing_merge: bool = field(default=False, kw_only=True)
    move_id: str = field(default="", kw_only=True)
    ci_runner: str = field(default="", kw_only=True)
    run: wire.RunIdentity | wire.NoRun = field(default=wire.NO_RUN, kw_only=True)
    # The saved job start keeps the place of a CI step through a service restart.
    ci_job_start: records.CiJobStart = field(default=records.NO_JOB_START, kw_only=True)
    lost_launch_at: float | NoLostLaunch = field(default=NoLostLaunch(), kw_only=True)
    item: records.ItemRecord | None = field(default=None, kw_only=True)
    run_kind: placement.RunKind = field(default=placement.STANDARD_RUN, kw_only=True)


@dataclass(frozen=True)
class NotEnding:
    pass


@dataclass(frozen=True)
class ReleaseStatus:
    request_id: str
    status: int


@dataclass(frozen=True)
class FirstStepHandOff:
    """The caller gave its first-step grant to its command, which sends its own first step; no step ended."""
    request_id: str


@dataclass(frozen=True)
class OwnerExited:
    pass


@dataclass(frozen=True)
class LocalGrantReturned:
    """The caller gave back its local placement grant."""


@dataclass(frozen=True)
class NoFinalizationIntent:
    pass


@dataclass(frozen=True)
class TokenWaiting:
    request_id: str
    left_at: float


ReservationEnding = NotEnding | ReleaseStatus | FirstStepHandOff | OwnerExited | LocalGrantReturned | TokenWaiting


CallerRelease = ReleaseStatus | FirstStepHandOff


@dataclass(frozen=True)
class VerifySlotNotRecorded:
    """The service granted the reservation before it recorded slot ownership."""


@dataclass(frozen=True)
class NoVerifySlot:
    """The reservation took no Verify slot."""


@dataclass(frozen=True)
class VerifySlotGrant:
    """The reservation uses this Verify slot."""

    key: str


@dataclass(frozen=True)
class ReservationRecord:
    """Service-owned reservation: width and call absence have domain names."""
    episode: str
    path: str
    owner: wire.Owner
    need: int
    repo: str
    step: str
    worktree: str
    admitted_at: str
    sidecar: str
    test_width: records.TestWidth
    call: records.Call
    reservation_id: str
    queue_waiter: records.Waiter
    repo_identity: str = ""
    test_scope: records.TestScope = "full"
    package: str = ""
    filters: tuple[str, ...] = ()
    shape: str = ""
    test_phase_need: records.TestPhaseNeed | gate.NoTestPhaseNeed = gate.NoTestPhaseNeed("not_recorded")
    ending: ReservationEnding = NotEnding()
    finalization: records.FinalizationIntent | NoFinalizationIntent = NoFinalizationIntent()
    charge_use: test_phase.TestPhaseChargeUse | test_phase.NoTestPhaseChargeUse = test_phase.NoTestPhaseChargeUse()
    run: wire.RunIdentity | wire.NoRun = wire.NO_RUN
    place: wire.LocalPlace | wire.CloudPlace = wire.LocalPlace()
    slot_staff: staff.StaffId | records.NoEndedStepStaff = records.NoEndedStepStaff()
    cargo_folder: placement.CargoFolder | placement.NoCargoFolder = placement.NoCargoFolder()
    gate_job: StepJob | GateJobNotRecorded = GATE_JOB_NOT_RECORDED
    cloud_launch_seen: bool = False
    trace_sampling: wire.TraceSampling = wire.ScopeTraceSampling()
    verify_slot: VerifySlotGrant | NoVerifySlot | VerifySlotNotRecorded = VerifySlotNotRecorded()
    plan: records.StepPlan | records.NoStepPlan = records.NoStepPlan()
    plan_ended: bool = False
    landing_merge: bool = field(default=False, kw_only=True)


@dataclass(frozen=True)
class LiveGrant:
    pass


@dataclass(frozen=True)
class NoQueueUndoAnchor:
    """The replay entry has no saved queue anchor."""


@dataclass(frozen=True)
class ReplayEntry:
    reply: wire.Reply
    ended_at: float | LiveGrant
    reservation: str = ""
    undo_anchor: QueueAnchor | NoQueueUndoAnchor = NoQueueUndoAnchor()


@dataclass(frozen=True)
class ClientReplayEntry(ReplayEntry):
    """Identify a client reply that has the shape of an old clear."""


@dataclass(frozen=True)
class AdmissionFit:
    room: int
    loan: int
    fit: Literal["free", "loan"]


@dataclass(frozen=True)
class PendingAdmission:
    episode: str
    need_source: records.NeedSource
    # The step was the first queued row in queue order.
    is_head: bool
    wait_seconds: float
    # The default exists only so that outbox entries saved before this field decode.
    passed: gate.PassedRows | gate.PassedNotRecorded = gate.PassedNotRecorded()
    memory_fit: AdmissionFit | None = None
    aws_gate_refusal: records.AwsGateRefusal = records.NoAwsGateRefusal()


@dataclass(frozen=True)
class PendingLeft:
    identity: records.QueueLifeIdentity
    episode: str
    reason: gate.LeftReason
    ended_at: float
    landing_merge: bool = False


@dataclass(frozen=True)
class PendingCloudGroup:
    """Keep the group's place and first caller until admission or coordinator exit."""
    target: str
    group: status_wire.CloudGroup
    unit: str = ""
    session_id: str = ""


@dataclass(frozen=True)
class PendingVerifyGrants:
    """The reservations can still return the slot before execution."""
    reservations: frozenset[str]


@dataclass(frozen=True)
class UsedVerifySlot:
    """A local step used the slot, so the run keeps it until exit."""


@dataclass(frozen=True)
class QueueHeadAnchor:
    """Place a pinned row at the head of the full order."""


@dataclass(frozen=True)
class QueueRowAnchor:
    """Place a pinned row directly after this row."""

    row_id: str


QueueAnchor = QueueHeadAnchor | QueueRowAnchor


@dataclass(frozen=True)
class QueuePin:
    row_id: str
    anchor: QueueAnchor


QueuePins = tuple[QueuePin, ...]


@dataclass(frozen=True)
class VerifyRunSlot:
    """Hold one repository slot for the local part of a Verify run."""
    repository: str
    owner: wire.Owner
    use: PendingVerifyGrants | UsedVerifySlot = UsedVerifySlot()

    @property
    def run_key(self) -> str:
        return records.run_owner(self.owner.pid, self.owner.start_time)

    @property
    def key(self) -> str:
        return f"{self.run_key}:{self.repository}"


@dataclass(frozen=True)
class RemoteVerifyLineage:
    """Save the verified owners before any of them takes a slot."""

    slot_keys: frozenset[str]


@dataclass(frozen=True)
class MacOutageFence:
    """Require a probe answer from after the outage guard starts."""

    reported_at: float
    recovery_observed: bool = False


@dataclass(frozen=True)
class NoMacOffReading:
    """No off-switch Mac probe result is saved."""


@dataclass(frozen=True)
class MacOffReading:
    """The last probe of the physical Mac while its switch was off."""

    host: str
    finished_at: float
    answered: bool
    pending_alert: bool = False


@dataclass(frozen=True)
class ServiceState:
    reservations: dict[str, ReservationRecord]
    places: dict[str, WaiterPlace]
    ledger: dict[str, ClientReplayEntry | ReplayEntry]
    spacing: records.StartSpacing
    priority: records.QueuePriority | records.NoQueuePriority = records.NO_QUEUE_PRIORITY
    build_history_generation: int = 0

    run_places: dict[str, wire.RunPlace] = field(default_factory=dict)
    caller_versions: dict[str, str] = field(default_factory=dict)
    lifecycle_outbox: tuple[PendingAdmission | PendingLeft | SourceAlert | SourceAlertClear, ...] = ()
    placement_requests: dict[str, wire.PlacementRequest] = field(default_factory=dict)
    assignments: dict[str, records.SavedPlacementAssignment] = field(default_factory=dict)
    current_assignments: dict[str, str] = field(default_factory=dict)
    pending_cloud_groups: dict[str, PendingCloudGroup] = field(default_factory=dict)
    queue_pins: QueuePins = ()
    bumps: person_actions.BumpProgress = field(default_factory=person_actions.BumpProgress)
    moves: approved_moves.MoveProgress = field(default_factory=approved_moves.MoveProgress, kw_only=True)
    verify_run_slots: dict[str, VerifyRunSlot] = field(default_factory=dict, kw_only=True)
    remote_verify_slots: dict[str, str | RemoteVerifyLineage] = field(default_factory=dict, kw_only=True)
    held_places: tuple[records.HeldPlace, ...] = field(default=(), kw_only=True)
    placement_replacements: dict[str, ReplayEntry] = field(default_factory=dict, kw_only=True)
    mac_outages: dict[str, MacOutageFence] = field(default_factory=dict, kw_only=True)
    planned_slots: dict[str, records.BetweenStepsSlot] = field(default_factory=dict, kw_only=True)
    ended_step_plans: dict[str, wire.RunIdentity] = field(default_factory=dict, kw_only=True)
    machine_permissions: dict[str, wire.MachinePermission] = field(default_factory=dict, kw_only=True)
    # The assignment takes the permission of the member who pinned the episode.
    pinned_episodes: dict[str, str] = field(default_factory=dict, kw_only=True)
    run_steps: dict[str, wire.RunSteps] = field(default_factory=dict, kw_only=True)
    # The hex digest of the bytes of each episode's first send; a reload keeps the repeat-send check (producer 00:54, point 3).
    placement_request_digests: dict[str, str] = field(default_factory=dict, kw_only=True)
    pending_guest_cleanup_actions: tuple[str, ...] = field(default=(), kw_only=True)
    mac_off_reading: MacOffReading | NoMacOffReading = field(default_factory=NoMacOffReading, kw_only=True)
    guest_reconcile_starts: dict[str, float] = field(default_factory=dict, kw_only=True)


GUEST_SETTLEMENT_REQUESTED = placement.AttemptDeclined("Mac Linux settlement requested")


CLOUD_SLOTS_FULL = placement.TemporaryExclusion(placement.CLOUD_SLOTS_FULL_REASON)


GUEST_CLEANUP_UNCONFIRMED = "cleanup unconfirmed"


def is_mac_linux_guest(destination: placement.PlacementDestination) -> bool:
    return placement.is_saved_gate_guest_destination(destination)


def read_state(directory: Path) -> ServiceState:
    return parse_service_state((directory / "state.json").read_text())


def read_state_without_replies(directory: Path) -> ServiceState:
    """Read the saved state without the replies for repeated requests, which hold most of the file."""
    raw = cast(dict[str, object], json.loads((directory / "state.json").read_text()))
    return parse_service_state(json.dumps({**raw, "ledger": {}}))


def _valid_current_assignments(state: ServiceState) -> dict[str, str]:
    """Keep valid index entries and retain all assignment records."""
    valid: dict[str, str] = {}
    for episode, key in state.current_assignments.items():
        saved = state.assignments.get(key)
        if (saved is not None and saved.assignment.episode == episode
                and isinstance(saved.state, placement.CurrentAssignment)):
            valid[episode] = key
    return valid


def parse_service_state(text: str, *, warn_missing_folders: bool = False) -> ServiceState:
    def check_placement_shape(value: object) -> None:
        if isinstance(value, list):
            for child in cast(list[object], value):
                check_placement_shape(child)
        elif isinstance(value, dict):
            row = cast(dict[str, object], value)
            required = ({"holder", "retry", "terminal_report"} if row.get("kind") == "SavedPlacementAssignment" else
                {"identity", "run", "local", "prerequisite", "purpose"} if row.get("kind") == "PlacementRequest" else set[str]())
            if not required.issubset(row):
                raise ValueError("stored placement records require external conversion")
            for child in row.values():
                check_placement_shape(child)

    raw_state = cast(dict[str, object], json.loads(text))
    check_placement_shape(raw_state)
    # Discard saved events from the removed promotion rule.
    outbox = raw_state.get("lifecycle_outbox")
    if isinstance(outbox, list):
        entries = cast(list[object], outbox)
        retained: list[object] = [entry for entry in entries if not (
            isinstance(entry, dict) and cast(dict[str, object], entry).get("kind") == "PendingLandingPass")]
        if len(retained) != len(entries):
            raw_state["lifecycle_outbox"] = retained
            text = json.dumps(raw_state)
    state = wire.parse_record(text, ServiceState)
    state = replace(state, current_assignments=_valid_current_assignments(state))
    if "pending_guest_cleanup_actions" not in raw_state:
        pending = tuple(key for key, saved in state.assignments.items()
                        if isinstance(saved.state, placement.ClosedAssignment)
                        and isinstance(saved.permission, placement.PermissionConsumed)
                        and is_mac_linux_guest(saved.assignment.destination))
        state = replace(state, pending_guest_cleanup_actions=pending)
    saved_slots = cast(dict[str, dict[str, object]], raw_state.get("verify_run_slots", {}))
    for key, row in saved_slots.items():
        attempts = row.get("remote_attempts")
        if isinstance(attempts, list):
            for attempt in cast(list[object], attempts):
                if isinstance(attempt, str):
                    _ = state.remote_verify_slots.setdefault(attempt, state.verify_run_slots[key].key)
    for key in state.current_assignments.values():
        saved = state.assignments[key]
        report = saved.terminal_report
        if (is_mac_linux_guest(saved.assignment.destination) and isinstance(saved.permission, placement.PermissionAvailable)
                and isinstance(report, placement.TerminalAttemptReport) and report.outcome == GUEST_SETTLEMENT_REQUESTED):
            state.assignments[key] = replace(saved, terminal_report=placement.NoTerminalReport())
    saved_reservations = cast(dict[str, dict[str, object]], raw_state["reservations"])
    for episode, row in saved_reservations.items():
        key = row.get("verify_slot_key")
        if "verify_slot" not in row and isinstance(key, str):
            record = state.reservations[episode]
            state.reservations[episode] = replace(record,
                verify_slot=VerifySlotGrant(key) if key else NoVerifySlot())
    legacy_episodes = {episode for episode, record in saved_reservations.items() if "cargo_folder" not in record}
    if not legacy_episodes:
        return state
    # A consumed local assignment proves that the service granted this owner a local start.
    local_grants = {(assignment.episode, assignment.owner.pid, assignment.owner.start_time)
                    for saved in state.assignments.values() for assignment in (saved.assignment,)
                    if assignment.destination.provider == "local"
                    and isinstance(saved.permission, placement.PermissionConsumed)}
    for episode in legacy_episodes:
        record = state.reservations[episode]
        if not isinstance(record.place, wire.LocalPlace):
            continue
        submitted = state.placement_requests.get(episode)
        grant = (episode, record.owner.pid, record.owner.start_time)
        if (submitted is not None and grant in local_grants
                and (submitted.owner.pid, submitted.owner.start_time) == (record.owner.pid, record.owner.start_time)):
            state.reservations[episode] = replace(record, cargo_folder=submitted.constraints.cargo_folder)
        elif warn_missing_folders:
            print(f"memory admission: cannot recover the Cargo folder for reservation {record.reservation_id}",
                  file=sys.stderr)
    return state
