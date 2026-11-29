#!/usr/bin/env -S ${HOME}/.claude/scripts/lib/py
"""Expected process-memory peaks and atomic build admission."""

from __future__ import annotations
try:
    with open(__file__[:__file__.rfind("/") + 1] + "../lib/package_root.py") as _package_root: exec(_package_root.read(), {"__file__": _package_root.name})
except FileNotFoundError:
    pass

import errno
from contextlib import closing
import importlib
import json
import math
import mmap
import os
import re
import subprocess
import sys
import uuid
from collections import deque
from collections.abc import Callable, Collection, Generator, Iterable, Iterator, Mapping, Sequence
from dataclasses import dataclass, field, replace
from datetime import datetime, timedelta
from pathlib import Path

from typing import BinaryIO, Literal, Protocol, TypedDict, cast
from itertools import chain

from scripts.build_queue import admission_records as records, placement, progress_profile as progress, snapshot_codec as codec, step_estimator
from scripts.build_queue.scope_activity import (EmptyBuildScope, IdleService, LiveBuildRun, NoLiveBuildRun,
    NotServiceSlice, RunningServiceJob, WaitingServiceJob, UnmatchedServiceJob, ServiceJobState, ScopeActivityReader, ScopeProcesses,
    SESSION_KEYS, environment_values)


from scripts.lint.build_shape import (BuildShape, recorded_build_shape)
from scripts.lib.atomic_file import write_text_atomic
from scripts.build_queue.admission_jobs import GATE_JOB_NOT_RECORDED, StepJob
from scripts.build_targets.target_config import ANY_ELIGIBLE_TARGET, MacOnly, PinnedTarget
from scripts.build_hold.override_guard import require_shared_state_write
from scripts.lib import conf
from scripts.lib.proc_text import read_proc_text as _read_proc_text

from scripts.lib.test_phase import (
    CallRecord,
    NoCallRecord,
    TestPhaseChargeUse,
    NoTestPhaseChargeUse,
    parse_test_phase_charge_use,
    ObservedTestPhase,
    UnobservedTestPhase,
)

from scripts.buildlog import record, store


from scripts.build_queue.admission_records import (
    AdmissionDecision,
    AdmissionPolicy,
    AdmissionTimeNotRecorded,
    AnonymousRunUse,
    BasisNotRecorded,
    BehindHead,
    BetweenStepsSlot,
    CallerRun,
    CapNotRecorded,
    CapUnavailable,
    CappedAtBudget,
    CompilerJob,
    CompilerServiceMemory,
    ContinuationSlot,
    DevSizeHeadroom,
    DoesNotFit,
    EstimateExpired,
    ExplainedRunningStep,
    FailedPeakFloor,
    FinalOutcomeName,
    FinalizationIntent,
    Fits,
    FoundRun,
    FreeCheck,
    GIB,
    GoneMemory,
    GpuSlotFree,
    GpuSlotWait,
    GpuTestSlots,
    HeadAdmissionStatus,
    HeadCause,
    HeadExplanation,
    HeadroomRule,
    HeldBehindHead,
    HostAvailable,
    HostMemory,
    LegacyDevMultiplierHeadroom,
    LifetimePromise,
    LineWaiter,
    MeasuredMemory,
    MemoryConfig,
    MemoryPressure,
    MemoryPromise,
    MemoryRoom,
    NO_PRESSURE_HOLD,
    NO_QUEUE_PRIORITY,
    NeedBasis,
    NeedSource,
    NeedSourceNotRecorded,
    NeedsMemory,
    NextStartAt,
    NoFloor,
    NoHeadroom,
    NoOrderHold,
    NoPeakRecorded,
    NoPressureHold,
    NoPromise,
    NoQueuePriority,
    NoTestWidth,
    NoWaiter,
    NormalOrder,
    PackageNotRecorded,
    PeakDecayed,
    PeakFileUnreadable,
    PeakHistory,
    PeakSoFar,
    PendingPriorityTransition,
    PidNotRecorded,
    Pressure,
    PressureUnavailable,
    PriorityUnit,
    ProcessAnonymousUse,
    ProcessSource,
    ProgressAdjustedMemory,
    PromisedMemory,
    QueueExplanation,
    QueueInputs,
    QueueLifeIdentity,
    QueueMemoryTotals,
    QueuePriority,
    QueueRead,
    QueueView,
    RankedWaiter,
    ReadingUnavailable,
    ReadyForAdmission,
    RecordedNeed,
    ReleaseHeadroom,
    RequestedTestWidth,
    Reservation,
    RoomCheck,
    RunKeepAside,
    RunMemory,
    RunSlot,
    RunUseUnavailable,
    RunningStep,
    ScopeSource,
    SettledPriority,
    ShapeFallback,
    ShapeLargest,
    ShapeRankedPeak,
    StartBasis,
    StartSpacing,
    StartSpacingWait,
    StartsAlone,
    StepMemory,
    TestPhaseNeed,
    TestPhaseNeedForm,
    TestPhaseStarted,
    TokenWaitersOnly,
    TokenWaitingWaiter,
    UnderBudget,
    UnknownHostTotal,
    UnownedSliceMemory,
    UnspecifiedTestWidth,
    WaitReason,
    Waiter,
    WaiterIdentity,
    WaitingLine,
    WaitingStep,
    WidthNotRecorded,
    WithinSlot,
    format_percent,
)
from scripts.build_queue.step_estimator import (
    Completed,
    FILTERED_FLOOR,
    Failed,
    FinalOutcome,
    HISTORY_DAYS,
    Killed,
    OutcomeNotRecorded,
)

GATE_TESTS = "tests"
GATE_TYPES = "types"


def merge_gate_shape(argv: Sequence[str]) -> str:
    """Separate type-check profiles from test-only profiles."""
    return GATE_TYPES if "--type-dirs" in argv else GATE_TESTS


PROC = Path("/proc")
# These cargo subcommands compile; arbitrary programs and merge gates run.


HEADROOM_FACTOR_CLASSES: dict[str, type[ReleaseHeadroom | LegacyDevMultiplierHeadroom | DevSizeHeadroom]] = {
    "release": ReleaseHeadroom,
    "dev": LegacyDevMultiplierHeadroom,
    "dev_size": DevSizeHeadroom,
}


@dataclass(frozen=True)
class NoTestPhaseNeed:
    reason: Literal["no_width", "no_history", "not_recorded"]


OUTCOME_NOT_RECORDED = OutcomeNotRecorded()


@dataclass(frozen=True)
class StepEnd:
    pass


@dataclass(frozen=True)
class TokenReturn:
    pass


@dataclass(frozen=True)
class PeakSampled:
    bytes: int


@dataclass(frozen=True)
class NoPositiveSample:
    pass


LeftReason = Literal["cancelled", "owner_gone"]


class LifecycleEventIdentity[Kind: Literal["admitted", "left", "ended"]](QueueLifeIdentity):
    kind: Kind
    event_id: str


class AdmittedEvent(QueueLifeIdentity):
    kind: Literal["admitted"]
    event_id: str
    reservation_id: str
    repo: str
    admitted_at: float
    wait_seconds: float
    need: int
    need_source: NeedSource
    is_head: bool


class LeftEvent(QueueLifeIdentity):
    kind: Literal["left"]
    event_id: str
    ended_at: float
    reason: LeftReason


class EndedEvent(QueueLifeIdentity):
    kind: Literal["ended"]
    event_id: str
    reservation_id: str
    ended_at: float
    outcome: FinalOutcomeName
    end_kind: StepEnd | TokenReturn
    peak: PeakSampled | NoPositiveSample


@dataclass(frozen=True)
class HistoryRecorded:
    pass


@dataclass(frozen=True)
class NoHistoryRecorded:
    pass


def rank_waiter(row: Waiter, order: PriorityUnit | NormalOrder) -> RankedWaiter:
    return {**row, "order": order}


@dataclass(frozen=True)
class QueuedWaiter:
    waiter: Waiter


def waiter_state(row: Waiter) -> QueuedWaiter | TokenWaitingWaiter:
    """Decode the durable token-wait marker at the policy boundary."""
    if "token_left_at" in row and ("token_back_at" not in row or row["token_back_at"] < row["token_left_at"]):
        return TokenWaitingWaiter(row["token_left_at"])
    return QueuedWaiter(row)


def first_queued_waiter(rows: Iterable[Waiter], pending_remote_starts: frozenset[str]) -> QueuedWaiter | NoWaiter:
    for row in rows:
        if records.waiter_owner(row) in pending_remote_starts:
            return QueuedWaiter(row)
        state = waiter_state(row)
        if isinstance(state, QueuedWaiter):
            return state
    return NoWaiter()


def queue_priority_path(directory: Path) -> Path:
    return directory / "queue_priority.json"


def load_queue_priority(directory: Path) -> QueuePriority | NoQueuePriority:
    path = queue_priority_path(directory)
    try:
        value = cast(object, json.loads(path.read_text()))
        if not isinstance(value, dict):
            raise ValueError("priority is not an object")
        row = records.upgrade_queue_priority(cast(dict[str, object], value))
        return cast(QueuePriority, codec.parse_snapshot_value(row, QueuePriority))
    except FileNotFoundError:
        return NO_QUEUE_PRIORITY
    except (OSError, ValueError, TypeError, OverflowError):
        print(f"memory admission: invalid queue priority {path}; ignored", file=sys.stderr)
        return NO_QUEUE_PRIORITY


def finish_priority_transition(priority: QueuePriority) -> None:
    transition = priority.transition
    if isinstance(transition, SettledPriority):
        return
    require_shared_state_write(Path(__file__), "lint/memory_admit.py", store.root())
    record.queue_priority(transition.action, transition.unit, transition.why,
                          transition.set_by, transition.at, transition_id=transition.id, start=transition.month_row_end)


def read_queue_priority(directory: Path, *, finish: bool = False) -> QueuePriority | NoQueuePriority:
    priority = load_queue_priority(directory)
    if isinstance(priority, NoQueuePriority):
        return priority
    transition = priority.transition
    if isinstance(transition, PendingPriorityTransition):
        if finish:
            finish_priority_transition(priority)
    return priority if priority.entries else NO_QUEUE_PRIORITY


class UnitMembership(Protocol):
    @property
    def unit(self) -> str: ...


@dataclass(frozen=True)
class RosterUnits:
    pass


class PriorityRosterRows(Protocol):
    @property
    def entries(self) -> Iterable[object]: ...


def queue_unit(unit: str, session_id: str, labels: Mapping[str, UnitMembership]) -> str:
    """Use the caller's unit before the session's unit."""
    label = labels.get(session_id)
    return unit or (label.unit if label is not None else "")


class PriorityRoster(Protocol):
    def UnitLabels(self, session: str) -> UnitMembership: ...
    def ThisMachine(self) -> object: ...
    def roster(self, environment: Mapping[str, str], scope: object) -> PriorityRosterRows: ...
    def unit_labels(self, entries: Iterable[object]) -> Mapping[str, UnitMembership]: ...
    def unit_labels_for(self, session_ids: list[str], environment: Mapping[str, str]) -> Mapping[str, UnitMembership]: ...


def priority_labels(session_ids: list[str] | RosterUnits) -> Mapping[str, UnitMembership]:
    roster = cast(PriorityRoster, cast(object, importlib.import_module("scripts.message.roster")))
    if isinstance(session_ids, RosterUnits):
        labels = roster.unit_labels(roster.roster(os.environ, roster.ThisMachine()).entries)
    else:
        from scripts.message import unit_labels
        from scripts.production import staff

        recorded: dict[str, UnitMembership] = {}
        try:
            recorded.update(unit_labels.recorded_owner_labels(set(session_ids), staff.snapshot()))
        except (OSError, ValueError):
            pass
        missing = [session for session in session_ids if session not in recorded]
        if missing:
            recorded.update(roster.unit_labels_for(missing, os.environ))
        labels = recorded
    no_unit = roster.UnitLabels("").unit
    return {session: label for session, label in labels.items() if label.unit and label.unit != no_unit}


@dataclass(frozen=True)
class QueueOrderContext:
    priority: QueuePriority | NoQueuePriority
    labels: Mapping[str, UnitMembership]


@dataclass(frozen=True)
class QueueOrderNotResolved:
    pass


QUEUE_ORDER_NOT_RESOLVED = QueueOrderNotResolved()


def resolve_queue_order(directory: Path, rows: list[tuple[Path, Waiter]], *, finish: bool = False,
                        readings: QueueSnapshotReadings | QueueOrderNotResolved = QUEUE_ORDER_NOT_RESOLVED
                        ) -> tuple[list[tuple[Path, RankedWaiter]], QueuePriority | NoQueuePriority]:
    context = readings.order if isinstance(readings, QueueSnapshotReadings) else QUEUE_ORDER_NOT_RESOLVED
    if isinstance(context, QueueOrderNotResolved):
        priority = read_queue_priority(directory, finish=finish)
        labels: Mapping[str, UnitMembership] = (priority_labels([row.get("session_id", "") for _, row in rows])
                                                if not isinstance(priority, NoQueuePriority) else {})
        context = QueueOrderContext(priority, labels)
        if isinstance(readings, QueueSnapshotReadings):
            readings.order = context
    return apply_queue_priority(rows, context)


def apply_queue_priority(rows: Iterable[tuple[Path, Waiter]], context: QueueOrderContext
                         ) -> tuple[list[tuple[Path, RankedWaiter]], QueuePriority | NoQueuePriority]:
    ranked: list[tuple[Path, RankedWaiter]] = []
    for path, row in rows:
        unit = queue_unit(row.get("unit", ""), row.get("session_id", ""), context.labels)
        entries = context.priority.entries if isinstance(context.priority, QueuePriority) else ()
        position = next((index for index, entry in enumerate(entries) if unit == entry["unit"]), -1)
        order = PriorityUnit(unit, position) if position >= 0 else NormalOrder()
        ranked.append((path, rank_waiter(row, order)))
    return sort_waiters(ranked), context.priority


def sort_waiters(rows: Iterable[tuple[Path, RankedWaiter]]) -> list[tuple[Path, RankedWaiter]]:
    return sorted(rows, key=lambda item: waiter_order(item[1]))













def estimate_expired(waiter: Waiter, now: float, policy: AdmissionPolicy) -> bool:
    return (not waiter.get("build_history_current", True) or now - waiter.get("estimated_at", now) >= (policy.timing.fresh_test_seconds
                 if waiter.get("fresh_test", False) else policy.timing.estimate_refresh_seconds))


def ranked_queue_waiters(inputs: QueueInputs) -> list[tuple[Path, RankedWaiter]]:
    """Resolve order metadata without adding it to captured waiter rows."""
    rows = [(path, rank_waiter(row, inputs.waiter_orders[records.waiter_owner(row)]))
            for path, row in inputs.ordered]
    return rows if inputs.order_captured else sort_waiters(rows)






@dataclass(frozen=True)
class BlockingIndex:
    index: int


@dataclass(frozen=True)
class BlockerNotRequested:
    pass


@dataclass(frozen=True)
class ProposedAdmission:
    rank: int
    spacing: StartSpacing


@dataclass(frozen=True)
class NotAdmitted:
    pass


@dataclass(frozen=True)
class PassRow:
    owner: str
    decision: AdmissionDecision
    reason: WaitReason
    blocker: BlockingIndex | NoSingleBlocker | BlockerNotRequested
    admission: ProposedAdmission | NotAdmitted
    holder: records.WaitHolder = field(default_factory=records.NoHolder)


@dataclass(frozen=True)
class PassResult:
    rows: tuple[PassRow, ...]
    policy: HeadPolicy


@dataclass(frozen=True)
class HeadAdmitsAfterEnd:
    ended: tuple[int, ...]
    decision: AdmissionDecision
    charge_drop: int
    freed: int
    growth_drop: int


@dataclass(frozen=True)
class HeadStartsAt:
    at: float
    ended: tuple[int, ...]
    charge_drop: int
    freed: int
    growth_drop: int


@dataclass(frozen=True)
class HeadStillHeld:
    decision: AdmissionDecision
    causes: tuple[Literal["free memory", "GPU test slot", "pressure", "queue order", "start spacing", "build space",
                          "repository run limit"], ...]


HeadRelease = HeadAdmitsAfterEnd | HeadStartsAt
HeadAfterEnd = HeadRelease | HeadStillHeld | EstimateExpired | TokenWaitersOnly | NoWaiter | ReadingUnavailable


@dataclass(frozen=True)
class ProcessIdentity:
    parent: int
    start: str


@dataclass(frozen=True)
class BlockerSessionNameUnknown:
    unreadable_registry: tuple[Path, ...]


@dataclass(frozen=True)
class ReservationBlocker:
    session_id: str
    session_name: str | BlockerSessionNameUnknown
    pool: Literal["memory"] = "memory"


@dataclass(frozen=True)
class UnitBlocker:
    unit: str


@dataclass(frozen=True)
class NoSingleBlocker:
    pass


Blocker = ReservationBlocker | UnitBlocker | NoSingleBlocker


def blocker_fields(blocker: Blocker) -> dict[str, str]:
    if isinstance(blocker, ReservationBlocker):
        name = blocker.session_name
        if isinstance(name, BlockerSessionNameUnknown):
            from scripts.message import session_records

            return {"session_id": blocker.session_id, "session_name": "", "pool": blocker.pool,
                    "session_name_unknown": session_records.registry_unreadable_reason(name.unreadable_registry)}
        return {"session_id": blocker.session_id, "session_name": name, "pool": blocker.pool}
    if isinstance(blocker, UnitBlocker):
        return {"unit": blocker.unit}
    return {}


@dataclass(frozen=True)
class UsableAdmissionConfiguration:
    config: MemoryConfig
    cloud_gate_slots: int
    cloud_gate_stale_pushes: int
    progress_profile_rank: int
    peak_history_share_percent: int
    progress_profile_sweep_seconds: float
    remote_start_hold_seconds: int


@dataclass(frozen=True)
class UnusableAdmissionConfiguration:
    reason: str


def read_admission_configuration() -> UsableAdmissionConfiguration | UnusableAdmissionConfiguration:
    """Resolve one pass without preventing cleanup when a setting is unavailable."""
    try:
        with conf.diagnostics(report=False) as messages:
            settings = conf.read("build_admission")
            cloud_gate_slots = settings.whole("cloud_gate_slots")
            cloud_gate_stale_pushes = settings.whole("cloud_gate_stale_pushes")
            progress_profile_rank = settings.whole("progress_profile_rank")
            peak_history_share_percent = settings.whole("peak_history_share_percent")
            progress_profile_sweep_seconds = settings.number("progress_profile_sweep_seconds")
            remote_start_hold_seconds = settings.whole("remote_start_hold_seconds")
        config = records.read_memory_config(report=False)
        return UsableAdmissionConfiguration(replace(config,
            diagnostics=(*config.diagnostics, *records.configuration_diagnostics(messages))),
            cloud_gate_slots, cloud_gate_stale_pushes, progress_profile_rank, peak_history_share_percent,
            progress_profile_sweep_seconds, remote_start_hold_seconds)
    except conf.Unusable as error:
        return UnusableAdmissionConfiguration(str(error))


def memory_room(host: HostMemory | ReadingUnavailable, runs: Sequence[RunMemory],
                policy: AdmissionPolicy, *,
                ci_use: int = 0) -> MemoryRoom | ReadingUnavailable:
    """Calculate room once from swap-backed use and accepted promises."""
    if isinstance(host, ReadingUnavailable):
        return host
    if isinstance(host.build_and_ci_swap, ReadingUnavailable):
        return host.build_and_ci_swap
    swapped_outside = max(0, host.swap_total - host.swap_free - host.build_and_ci_swap)
    returning_swap = min(swapped_outside, host.swap_in_window_bytes)
    agent_swap_demand = (returning_swap * policy.agent_swap_share_percent + 99) // 100
    safety = policy.safety_bytes
    holds = tuple(RunKeepAside(run,
                  max(0, run.need - run.use.bytes) + run.held
                  if isinstance(run.use, AnonymousRunUse) else run.need + run.held) for run in runs)
    used = sum(run.use.bytes for run in runs if isinstance(run.use, AnonymousRunUse))
    kept = sum(run.bytes for run in holds)
    unavailable = tuple(run for run in runs if isinstance(run.use, RunUseUnavailable))
    # Reserve RAM for the measured swap-in burst while MemAvailable tracks current use.
    cap: int | CapUnavailable = (CapUnavailable(unavailable) if unavailable
                                 else max(0, used + ci_use + host.available - safety - agent_swap_demand))
    return MemoryRoom(host.available, safety, used, kept,
                      host.available - safety - kept - agent_swap_demand, cap, holds, total=host.total,
                      ci_use=ci_use, agent_swap_demand=agent_swap_demand)


def has_running_step(running: list[StepMemory]) -> bool:
    return any(not isinstance(row, (CompilerServiceMemory, GoneMemory))
               and not (isinstance(row, UnownedSliceMemory)
                        and not isinstance(row.job_state, NotServiceSlice)
                        and isinstance(row.activity, EmptyBuildScope)
                        and row.bytes == 0)
               for row in running)


def _need_record(basis: NeedBasis | BasisNotRecorded | TestPhaseNeed | NoTestPhaseNeed) -> dict[str, object]:
    if isinstance(basis, TestPhaseNeed):
        return {"kind": "test_phase_need", "bytes": basis.bytes, "runs": basis.runs,
                "width": basis.width, "recorded_width": basis.recorded_width, "form": basis.form,
                "margin": basis.margin}
    if isinstance(basis, NoTestPhaseNeed):
        return {"kind": "no_test_phase_need", "reason": basis.reason}
    if isinstance(basis, (BasisNotRecorded, str)):
        return {"kind": basis if isinstance(basis, str) else "not_recorded"}
    cap: dict[str, object] = {"kind": "none"}
    if isinstance(basis.cap, CappedAtBudget):
        cap = {"kind": "budget", "uncapped": basis.cap.uncapped}
        if isinstance(basis.cap.cap, int):
            cap["cap"] = basis.cap.cap
    if isinstance(basis, ShapeFallback):
        return {"kind": "shape_fallback", "cap": cap}
    floor: dict[str, object] = ({"kind": "failed_peak", "peak": basis.floor.peak, "ended_at": basis.floor.ended_at}
                                if isinstance(basis.floor, FailedPeakFloor) else {"kind": "none"})
    factor: dict[str, object] = {"kind": "none"}
    for factor_kind, factor_class in HEADROOM_FACTOR_CLASSES.items():
        if isinstance(basis.factor, factor_class):
            factor = {"kind": factor_kind, "factor": basis.factor.factor}
            if isinstance(basis.factor, DevSizeHeadroom):
                factor["margin_bytes"] = basis.factor.margin_bytes
            break
    if isinstance(basis, ShapeRankedPeak):
        return {"kind": "shape_ranked_peak", "runs": basis.runs, "share_percent": basis.share_percent,
                "floor": floor, "factor": factor, "cap": cap}
    return {"kind": "shape_largest", "runs": basis.runs, "floor": floor, "factor": factor, "cap": cap}


def _read_need_record(raw: object) -> NeedBasis | BasisNotRecorded | TestPhaseNeed | NoTestPhaseNeed:
    """One boundary for cached estimates and queue explanations."""
    if not isinstance(raw, dict):
        return BasisNotRecorded()
    row = cast(dict[str, object], raw)
    kind = row.get("kind")
    if kind == "shape_p90":
        # Phase 33: older shape estimates always used a ten-percent share.
        row = {**row, "kind": "shape_ranked_peak", "share_percent": 10}
        kind = "shape_ranked_peak"
    if kind == "no_test_phase_need" and row.get("reason") in ("no_width", "no_history", "not_recorded"):
        return NoTestPhaseNeed(cast(Literal["no_width", "no_history", "not_recorded"], row["reason"]))
    if kind == "test_phase_need":
        numbers = [row.get(name) for name in ("bytes", "runs", "width", "recorded_width")]
        if (all(type(number) is int and number > 0 for number in numbers)
                and row.get("form") in ("same_width", "wider_unscaled", "scaled_up")):
            margin = row.get("margin")
            if type(margin) is not float or not math.isfinite(margin) or margin < 1.0:
                return NoTestPhaseNeed("not_recorded")
            return TestPhaseNeed(cast(int, numbers[0]), cast(int, numbers[1]),
                                 cast(int, numbers[2]), cast(int, numbers[3]),
                                 cast(TestPhaseNeedForm, row["form"]), margin)
        return BasisNotRecorded()
    if kind in ("measured", "buildlog", "pooled", "fallback"):
        return kind
    if kind not in ("shape_ranked_peak", "shape_largest", "shape_fallback"):
        return BasisNotRecorded()
    try:
        cap_row = cast(dict[str, object], row["cap"])
        cap: CappedAtBudget | UnderBudget = UnderBudget()
        if cap_row["kind"] == "budget":
            uncapped = cap_row["uncapped"]
            if type(uncapped) is not int or uncapped <= 0:
                return BasisNotRecorded()
            saved_cap: int | CapNotRecorded = CapNotRecorded()
            if "cap" in cap_row:
                cap_bytes = cap_row["cap"]
                if type(cap_bytes) is not int or not 0 < cap_bytes < uncapped:
                    return BasisNotRecorded()
                saved_cap = cap_bytes
            cap = CappedAtBudget(uncapped, saved_cap)
        elif cap_row["kind"] != "none":
            return BasisNotRecorded()
        if kind == "shape_fallback":
            if "floor" in row or "factor" in row:
                return BasisNotRecorded()
            return ShapeFallback(cap)
        floor_row = cast(dict[str, object], row["floor"])
        factor_row = cast(dict[str, object], row["factor"])
        floor: FailedPeakFloor | NoFloor = NoFloor()
        if floor_row["kind"] == "failed_peak":
            peak, ended_at = floor_row["peak"], floor_row["ended_at"]
            if not isinstance(peak, int) or peak <= 0 or not isinstance(ended_at, str):
                return BasisNotRecorded()
            _ = datetime.fromisoformat(ended_at)
            floor = FailedPeakFloor(peak, ended_at)
        elif floor_row["kind"] != "none":
            return BasisNotRecorded()
        factor: HeadroomRule = NoHeadroom()
        factor_kind = factor_row["kind"]
        factor_class = HEADROOM_FACTOR_CLASSES.get(factor_kind) if isinstance(factor_kind, str) else None
        if factor_class is not None:
            saved_factor = factor_row.get("factor")
            if isinstance(saved_factor, bool) or not isinstance(saved_factor, (float, int)):
                return BasisNotRecorded()
            try:
                value = float(saved_factor)
            except OverflowError:
                return BasisNotRecorded()
            if not math.isfinite(value) or value < 1:
                return BasisNotRecorded()
            if factor_class is DevSizeHeadroom:
                margin = factor_row.get("margin_bytes")
                if type(margin) is not int or margin < 0:
                    return BasisNotRecorded()
                factor = DevSizeHeadroom(value, margin)
            else:
                factor = cast(type[ReleaseHeadroom | LegacyDevMultiplierHeadroom], factor_class)(value)
        elif factor_kind != "none":
            return BasisNotRecorded()
        runs = row["runs"]
        if not isinstance(runs, int) or runs < 0:
            return BasisNotRecorded()
        if kind == "shape_ranked_peak" and runs >= 10:
            share_percent = row["share_percent"]
            if type(share_percent) is int and 0 <= share_percent <= 50:
                return ShapeRankedPeak(runs, share_percent, floor, factor, cap)
        if kind == "shape_largest" and 1 <= runs < 10:
            return ShapeLargest(runs, floor, factor, cap)
    except (KeyError, TypeError, ValueError):
        pass
    return BasisNotRecorded()


def need_basis_record(basis: NeedBasis | BasisNotRecorded) -> dict[str, object]:
    return _need_record(basis)


def read_need_basis(raw: object) -> NeedBasis | BasisNotRecorded:
    value = _read_need_record(raw)
    return BasisNotRecorded() if isinstance(value, (TestPhaseNeed, NoTestPhaseNeed)) else value


def test_phase_need_record(need: TestPhaseNeed | NoTestPhaseNeed) -> dict[str, object]:
    return _need_record(need)


def read_test_phase_need(raw: object) -> TestPhaseNeed | NoTestPhaseNeed:
    value = _read_need_record(raw)
    return value if isinstance(value, (TestPhaseNeed, NoTestPhaseNeed)) else NoTestPhaseNeed("not_recorded")


def test_phase_need_from_rows(rows: Iterable[Mapping[str, object]],
                             row: Mapping[str, object], host: str, now: datetime, margin: float, *,
                             share_percent: int | progress.ConfiguredPeakShare = progress.CONFIGURED_PEAK_SHARE
                             ) -> TestPhaseNeed | NoTestPhaseNeed:
    """Choose narrow-family history at the closest usable width."""
    recorded = row.get("test_threads")
    width = recorded.threads if isinstance(recorded, RequestedTestWidth) else recorded
    if type(width) is not int or width <= 0:
        return NoTestPhaseNeed("no_width")
    repository = row.get("repo_identity")
    if not isinstance(repository, str) or not repository:
        return NoTestPhaseNeed("no_history")
    cutoff = now - timedelta(days=HISTORY_DAYS)
    by_width: dict[int, list[int]] = {}
    for item in rows:
        if (item.get("host") != host or item.get("step") != "nextest"
                or item.get("repo_identity") != repository
                or item.get("test_scope", "full") != row.get("test_scope", "full")
                or item.get("package", "") != row.get("package", "")
                or sorted(step_estimator.history_arguments(item.get("filters"))) != sorted(step_estimator.history_arguments(row.get("filters")))):
            continue
        peak, recorded_width = item.get("test_phase_peak_bytes"), item.get("test_threads")
        if type(peak) is not int or peak <= 0 or type(recorded_width) is not int or recorded_width <= 0:
            continue
        try:
            ended = datetime.fromisoformat(str(item.get("ended_at", "")).replace("Z", "+00:00"))
            if not cutoff <= ended < now:
                continue
        except (ValueError, TypeError):
            continue
        by_width.setdefault(recorded_width, []).append(peak)
    if not by_width:
        return NoTestPhaseNeed("no_history")
    form: TestPhaseNeedForm
    if width in by_width:
        recorded_width, form = width, "same_width"
    elif wider := [candidate for candidate in by_width if candidate > width]:
        recorded_width, form = min(wider), "wider_unscaled"
    else:
        recorded_width, form = max(by_width), "scaled_up"
    peaks = by_width[recorded_width]
    need = progress.ranked_peak(peaks, 1, share_percent=share_percent)
    if form == "scaled_up":
        need = (need * width + recorded_width - 1) // recorded_width
    return TestPhaseNeed(max(FILTERED_FLOOR, need), len(peaks), width, recorded_width, form, margin)


def test_phase_need(row: Mapping[str, object], host: str, now: datetime, root: Path, *,
                    history_path: Path | None = None,
                    config: MemoryConfig,
                    share_percent: int | progress.ConfiguredPeakShare = progress.CONFIGURED_PEAK_SHARE
                    ) -> TestPhaseNeed | NoTestPhaseNeed:
    """Freeze the history need and margin when the reservation need is written."""
    try:
        path = history_path if history_path is not None else root / "admission/anon_peaks.jsonl"
        return test_phase_need_from_rows(step_estimator.anonymous_history_rows(path), row, host, now, config.test_phase_margin,
                                         share_percent=share_percent)
    except OSError:
        return NoTestPhaseNeed("no_history")


@dataclass(frozen=True)
class CompleteRead:
    """The read found all required evidence."""


@dataclass(frozen=True)
class IncompleteRead:
    """The evidence cannot support a lower need or a history sample."""
    reason: str


type ReadCompleteness = CompleteRead | IncompleteRead
COMPLETE_READ = CompleteRead()


TOOLCHAIN_VERSION = re.compile(rb"-[0-9]+(?:\.[0-9]+)*$")
TOOLCHAIN_NAME = re.compile(
    rb"(?:[a-z0-9_]+-(?:[a-z0-9_.]+-){2,3})?"
    + rb"(?P<program>as|ld|cc|c\+\+|collect2|mold|ar|ranlib|rustc|sccache"
    + rb"|(?:clang|gcc|g\+\+|cc1|lld|ld\.).*|.+-(?:ld|lld|link)"
    + rb"|(?:build-script-build|build_script_build)(?:-[0-9a-f]+)?)"
)


def toolchain_program(name: bytes) -> bytes:
    """Match a tool family after removing its target prefix and version."""
    match = TOOLCHAIN_NAME.fullmatch(TOOLCHAIN_VERSION.sub(b"", name))
    return match["program"] if match else b""


class ProcessTable(dict[int, ProcessIdentity]):
    """The process scan records whether a live process could be missing."""

    def __init__(self) -> None:
        super().__init__()
        self.incomplete: bool = False


class EndedProcessStat(Exception):
    """The stat record describes an ended process."""


def process_stat(path: str) -> tuple[ProcessIdentity, bytes]:
    """Read the process start time, parent and program name from one stat record."""
    with open(path, "rb", buffering=0) as handle:
        head, stat = handle.read().rsplit(b") ", 1)
    fields = stat.split()
    _, separator, program = head.partition(b" (")
    if not separator or not program:
        raise ValueError("missing process name")
    if fields[0] in (b"Z", b"X"):
        raise EndedProcessStat(path)
    return ProcessIdentity(int(fields[1]), fields[19].decode()), program


def process_table(proc: Path = PROC) -> ProcessTable:
    """Read the process ancestry before selecting members of each tree."""
    processes = ProcessTable()
    root = os.fspath(proc)
    for name in os.listdir(root):
        if not name.isdecimal():
            continue
        try:
            processes[int(name)], _ = process_stat(f"{root}/{name}/stat")
        except EndedProcessStat:
            pass
        except (FileNotFoundError, ProcessLookupError):
            if os.path.exists(f"{root}/{name}"):
                processes.incomplete = True
        except (OSError, ValueError, IndexError):
            processes.incomplete = True
    return processes


@dataclass(frozen=True)
class ExecutableUnreadable:
    """The process executable link could not be read."""


@dataclass(frozen=True)
class MemberIdentity:
    """The start time and executable identify one process in a membership read."""
    start: str
    program: bytes
    executable: str | ExecutableUnreadable

    def executable_name(self) -> bytes:
        if isinstance(self.executable, ExecutableUnreadable):
            return b""
        return os.fsencode(os.path.basename(self.executable).removesuffix(" (deleted)"))

    def build_tool(self) -> bool:
        return bool(toolchain_program(self.program) or toolchain_program(self.executable_name()))

    def sccache_daemon(self) -> bool:
        return toolchain_program(self.executable_name()) == b"sccache"


@dataclass(frozen=True)
class MemberIdentityUnavailable:
    """The process stat record did not identify a live process."""


def member_identity(pid: int, proc: Path) -> MemberIdentity | MemberIdentityUnavailable:
    """Capture the identity of one process selected by PID."""
    folder = proc / str(pid)
    try:
        identity, program = process_stat(str(folder / "stat"))
    except (OSError, ValueError, IndexError, EndedProcessStat):
        return MemberIdentityUnavailable()
    executable: str | ExecutableUnreadable
    try:
        executable = os.readlink(folder / "exe")
    except OSError:
        executable = ExecutableUnreadable()
    return MemberIdentity(identity.start, program, executable)


def process_tree(roots: Mapping[int, str], processes: dict[int, ProcessIdentity]) -> set[int]:
    """Find live roots and their descendants from one process table reading."""
    children: dict[int, list[int]] = {}
    for child, identity in processes.items():
        children.setdefault(identity.parent, []).append(child)
    pending = [pid for pid, start in roots.items() if pid in processes and processes[pid].start == start]
    seen: set[int] = set()
    while pending:
        child = pending.pop()
        if child in seen:
            continue
        seen.add(child)
        pending.extend(children.get(child, []))
    return seen


@dataclass(frozen=True)
class PopulatedStepScope:
    directory: Path


@dataclass(frozen=True)
class LiveOwnerProcess:
    pass


@dataclass(frozen=True)
class ScopeDirectoryMembers:
    """Keep a scope's own PIDs and child directories."""

    pids: set[int]
    children: tuple[Path, ...]


class ScopeMembershipPass:
    """Read each scope once within one membership sample."""

    def __init__(self, *, require_complete: bool = False) -> None:
        self.require_complete: bool = require_complete
        self.direct: dict[Path, ScopeDirectoryMembers | OSError | ValueError] = {}
        self.members: dict[Path, frozenset[int]] = {}

    def read(self, directory: Path) -> frozenset[int]:
        if directory not in self.members:
            members: set[int] = set()
            pending = [directory]
            while pending:
                scope = pending.pop()
                if scope in self.members:
                    members.update(self.members[scope])
                    continue
                sample = self.read_directory(scope)
                members.update(sample.pids)
                pending.extend(sample.children)
            self.members[directory] = frozenset(members)
        return self.members[directory]

    def read_directory(self, directory: Path) -> ScopeDirectoryMembers:
        if directory not in self.direct:
            try:
                self.direct[directory] = self._read(directory)
            except (OSError, ValueError) as error:
                self.direct[directory] = error
        sample = self.direct[directory]
        if isinstance(sample, (OSError, ValueError)):
            raise sample
        return sample

    def _read(self, directory: Path) -> ScopeDirectoryMembers:
        members: set[int] = set()
        try:
            path = directory / "cgroup.procs"
            check_memory_reading(path)
            members.update(int(pid) for pid in path.read_text().split())
            children = tuple(child for child in directory.iterdir() if child.is_dir())
        except OSError as error:
            if (error.errno not in (errno.ENOENT, errno.ESRCH, errno.ENODEV)
                    or (self.require_complete and directory.exists())):
                raise
            children = ()
        return ScopeDirectoryMembers(members, children)


def scope_members(directory: Path, *, require_complete: bool = False) -> set[int]:
    """Read nested scope members and skip scopes removed during the walk."""
    return set(ScopeMembershipPass(require_complete=require_complete).read(directory))


def scope_memory(directory: Path, membership: ScopeMembershipPass) -> MeasuredMemory:
    """Read a scope's memory counters and use the caller's membership sample."""
    reading = slice_working_set(directory)
    try:
        members = membership.read(directory)
    except (OSError, ValueError) as error:
        return replace(reading, anonymous=RunUseUnavailable(f"{directory}: {error}"),
                       anonymous_source=ScopeSource(directory, frozenset()))
    return replace(reading, anonymous_source=ScopeSource(directory, members))


@dataclass(frozen=True)
class MemberSnapshot:
    identities: Mapping[int, MemberIdentity | MemberIdentityUnavailable]
    jobs: Mapping[int, Path] = field(default_factory=dict[int, Path])
    membership: ReadCompleteness = COMPLETE_READ
    unreadable_scopes: frozenset[int] = frozenset()

    def membership_read(self) -> ReadCompleteness:
        if isinstance(self.membership, IncompleteRead):
            return self.membership
        for pid, identity in self.identities.items():
            if isinstance(identity, MemberIdentityUnavailable):
                return IncompleteRead(f"process {pid}: identity unavailable")
            if isinstance(identity.executable, ExecutableUnreadable):
                return IncompleteRead(f"process {pid}: executable unavailable")
        return self.membership

    def compiling(self) -> bool:
        return bool(self.jobs) or any(isinstance(identity, MemberIdentity) and identity.build_tool()
                                     for identity in self.identities.values())


@dataclass(frozen=True)
class MemorySnapshot:
    members: MemberSnapshot
    compiler_jobs: MemberSnapshot

    def compiling(self) -> bool:
        return self.members.compiling() or self.compiler_jobs.compiling()


@dataclass(frozen=True)
class MemberEvidence:
    before: MemorySnapshot
    after: MemorySnapshot

    def stable_pids(self) -> frozenset[int]:
        """Keep only processes whose start time still matches."""
        return frozenset(pid for pid, first in self.before.members.identities.items()
                         if isinstance(first, MemberIdentity)
                         and isinstance(last := self.after.members.identities.get(pid), MemberIdentity)
                         and first.start == last.start)

    def membership_complete(self, stable: frozenset[int]) -> bool:
        return all(isinstance(snapshot.members.membership, CompleteRead) and frozenset(snapshot.members.identities) == stable
                   for snapshot in (self.before, self.after))

    def completeness(self) -> ReadCompleteness:
        for snapshot in (self.before, self.after):
            for members in (snapshot.members, snapshot.compiler_jobs):
                membership = members.membership_read()
                if isinstance(membership, IncompleteRead):
                    return membership
        if self.before != self.after:
            return IncompleteRead("process members, identities, or compiler jobs changed")
        return COMPLETE_READ

    def compiler_evidence(self) -> records.CompilerEvidence:
        completeness = self.completeness()
        if isinstance(completeness, IncompleteRead):
            return records.CompilerEvidenceIncomplete(completeness.reason)
        return records.CompilerSeen() if self.before.compiling() else records.NoCompilerSeen()


@dataclass(frozen=True)
class SkipCompilerJobs:
    """This read does not need a separate compiler service snapshot."""


@dataclass(frozen=True)
class MatchTreeCompilerJobs:
    """Match jobs to the cgroups of the live tree members."""


SKIP_COMPILER_JOBS = SkipCompilerJobs()


def scope_contains_job(scope: Path, job_scope: Path) -> bool:
    """Match a job in the scope or any of its descendants."""
    return job_scope.is_relative_to(scope)


def tree_member_cgroups(members: MemberSnapshot, proc: Path) -> set[Path] | IncompleteRead:
    """Read the unified cgroup of each live tree member."""
    cgroups: set[Path] = set()
    for pid, identity in members.identities.items():
        if isinstance(identity, MemberIdentityUnavailable):
            continue
        path = proc / str(pid) / "cgroup"
        try:
            for line in _read_proc_text(path).splitlines():
                if line.startswith("0::/"):
                    cgroups.add(Path("/sys/fs/cgroup") / line[4:].lstrip("/"))
                    break
            else:
                return IncompleteRead(f"{path}: unified cgroup unavailable")
        except OSError as error:
            return IncompleteRead(f"{path}: {error}")
    return cgroups


def read_with_members[T](members: Callable[[], MemberSnapshot], read: Callable[[MemberSnapshot], T],
                         proc: Path, compiler_scope: Path | MatchTreeCompilerJobs | SkipCompilerJobs = SKIP_COMPILER_JOBS
                         ) -> tuple[T, MemberEvidence]:
    """Check the same member and compiler job sets around a memory read."""
    def capture() -> MemorySnapshot:
        selected = members()
        if isinstance(compiler_scope, SkipCompilerJobs):
            return MemorySnapshot(selected, MemberSnapshot({}))
        snapshot = compiler_members(proc)
        if not snapshot.jobs or isinstance(snapshot.membership, IncompleteRead):
            return MemorySnapshot(selected, MemberSnapshot({}, membership=snapshot.membership))
        scopes = ({compiler_scope} if isinstance(compiler_scope, Path)
                  else tree_member_cgroups(selected, proc))
        if isinstance(scopes, IncompleteRead):
            return MemorySnapshot(selected, MemberSnapshot({}, membership=scopes))
        matching = {pid: job_scope for pid, job_scope in snapshot.jobs.items()
                    if any(scope_contains_job(scope, job_scope) for scope in scopes)}
        jobs = MemberSnapshot({pid: snapshot.identities[pid] for pid in matching}, matching)
        return MemorySnapshot(selected, jobs)

    before = capture()
    reading = read(before.members)
    return reading, MemberEvidence(before, capture())


def capture_members(pids: set[int] | Mapping[int, str], proc: Path) -> MemberSnapshot:
    identities: dict[int, MemberIdentity | MemberIdentityUnavailable] = {}
    for pid in pids:
        identity = member_identity(pid, proc)
        if isinstance(identity, MemberIdentity) and isinstance(pids, Mapping) and identity.start != pids[pid]:
            identity = MemberIdentityUnavailable()
        identities[pid] = identity
    return MemberSnapshot(identities)


def scope_snapshot(directory: Path, proc: Path) -> MemberSnapshot:
    try:
        return capture_members(scope_members(directory, require_complete=True), proc)
    except (OSError, ValueError) as error:
        return MemberSnapshot({}, membership=IncompleteRead(f"{directory}: {error}"))


def scoped_memory(directory: Path, proc: Path) -> MeasuredMemory:
    reading, evidence = read_with_members(lambda: scope_snapshot(directory, proc),
                                          lambda _: slice_working_set(directory), proc, directory)
    stable = evidence.stable_pids()
    anonymous = reading.anonymous if evidence.membership_complete(stable) else RunUseUnavailable("scope members changed")
    compilers = evidence.compiler_evidence()
    if isinstance(anonymous, RunUseUnavailable):
        compilers = records.CompilerEvidenceIncomplete(anonymous.reason)
    elif isinstance(compilers, records.NoCompilerSeen) and not evidence.before.members.identities:
        compilers = records.CompilerEvidenceIncomplete(f"{directory}: scope has no members")
    return replace(reading, anonymous=anonymous,
                   anonymous_source=ScopeSource(directory, stable, compiler_evidence=compilers))


def live_process_starts(pids: Iterable[int], proc: Path) -> dict[int, str]:
    starts: dict[int, str] = {}
    for pid in pids:
        try:
            identity, _ = process_stat(str(proc / str(pid) / "stat"))
        except (OSError, ValueError, IndexError, EndedProcessStat):
            continue
        starts[pid] = identity.start
    return starts


def matching_process_starts(starts: Mapping[int, str], proc: Path) -> frozenset[int]:
    return frozenset(pid for pid, current in live_process_starts(starts, proc).items() if current == starts[pid])


def process_memory(source: set[int] | Mapping[int, str] | PopulatedStepScope, proc: Path = PROC, *,
                   track_compilers: bool = False, membership_incomplete: bool = False,
                   read_members_again: Callable[[], Mapping[int, str]] | None = None) -> MeasuredMemory:
    """Read resident memory and swap from a scope or its processes."""
    if isinstance(source, PopulatedStepScope):
        if track_compilers:
            return scoped_memory(source.directory, proc)
        return scope_memory(source.directory, ScopeMembershipPass(require_complete=True))
    starts = live_process_starts(source, proc) if isinstance(source, set) else source
    samples = read_process_samples(source, proc)
    current = None
    if read_members_again is not None:
        try:
            current = read_members_again()
        except OSError:
            membership_incomplete = True
    if current is None:
        stable = matching_process_starts(starts, proc)
    else:
        stable = frozenset(pid for pid, start in starts.items() if current.get(pid) == start)
        membership_incomplete = membership_incomplete or starts != current
    return measured_processes(samples, stable, proc,
                              compilers=records.CompilerEvidenceNotRecorded(),
                              membership_incomplete=membership_incomplete)


def read_process_samples(pids: Iterable[int], proc: Path) -> dict[int, str | OSError]:
    samples: dict[int, str | OSError] = {}
    for pid in sorted(pids):
        try:
            samples[pid] = _read_proc_text(proc / str(pid) / "status")
        except OSError as error:
            samples[pid] = error
    return samples


def measured_processes(samples: Mapping[int, str | OSError], stable: Collection[int], proc: Path, *,
                       compilers: records.CompilerEvidence | records.CompilerEvidenceNotRecorded,
                       membership_incomplete: bool = False) -> MeasuredMemory:
    """Count memory only for processes with a matching start time."""
    used, swapped = 0, 0
    memory_read_incomplete = membership_incomplete
    process_uses: list[ProcessAnonymousUse] = []
    for child, sample in samples.items():
        path = proc / str(child) / "status"
        if not isinstance(sample, str):
            memory_read_incomplete = True
            use = (AnonymousRunUse(0) if sample.errno in (errno.ENOENT, errno.ESRCH)
                   else RunUseUnavailable(f"{path}: {sample}"))
            process_uses.append(ProcessAnonymousUse(child, use))
            continue
        if child not in stable:
            memory_read_incomplete = True
            process_uses.append(ProcessAnonymousUse(child, RunUseUnavailable(f"{path}: process identity changed")))
            continue
        rss_present = False
        swap_backed_seen: set[str] = set()
        swap_backed_fields: dict[str, int] = {}
        for line in sample.splitlines():
            parts = line.split()
            if not parts:
                continue
            if parts[0] == "VmRSS:":
                rss = kib_fields(parts).get("VmRSS")
                if rss is None:
                    memory_read_incomplete = True
                else:
                    rss_present = True
                    used += rss
            elif parts[0] == "VmSwap:":
                try:
                    swapped += int(parts[1]) * 1024
                except (ValueError, IndexError):
                    pass
            elif parts[0] in ("RssAnon:", "RssShmem:") and parts[0] not in swap_backed_seen:
                swap_backed_seen.add(parts[0])
                swap_backed_fields.update(kib_fields(parts))
        if not rss_present:
            memory_read_incomplete = True
            use = AnonymousRunUse(0)
        elif "RssAnon" in swap_backed_fields and "RssShmem" in swap_backed_fields:
            use = AnonymousRunUse(swap_backed_fields["RssAnon"] + swap_backed_fields["RssShmem"])
        else:
            use = RunUseUnavailable(f"{path}: swap-backed memory unavailable (RssAnon or RssShmem missing or invalid)")
        process_uses.append(ProcessAnonymousUse(child, use))
    anonymous = sum_swap_backed_use(item.use for item in process_uses)
    source = ProcessSource(tuple(process_uses), memory_read_incomplete=memory_read_incomplete,
                           compiler_evidence=compilers)
    reading = MeasuredMemory(used, swap_bytes=swapped, anonymous=anonymous, anonymous_source=source)
    if not isinstance(compilers, (records.CompilerEvidenceNotRecorded, records.CompilerEvidenceIncomplete)):
        completeness = memory_completeness(reading)
        if isinstance(completeness, IncompleteRead):
            return replace(reading, anonymous_source=replace(
                source, compiler_evidence=records.CompilerEvidenceIncomplete(completeness.reason)))
    return reading


def sum_swap_backed_use(readings: Iterable[AnonymousRunUse | RunUseUnavailable]) -> AnonymousRunUse | RunUseUnavailable:
    total = 0
    for use in readings:
        if isinstance(use, RunUseUnavailable):
            return use
        total += use.bytes
    return AnonymousRunUse(total)


def swap_backed_use_less(use: AnonymousRunUse | RunUseUnavailable,
                         charged: Iterable[AnonymousRunUse | RunUseUnavailable]) -> AnonymousRunUse | RunUseUnavailable:
    """Remove the swap-backed use that other readings already charge from one group's use."""
    taken = sum_swap_backed_use(charged)
    if isinstance(use, RunUseUnavailable):
        return use
    if isinstance(taken, RunUseUnavailable):
        return taken
    return AnonymousRunUse(max(0, use.bytes - taken.bytes))


def tree_memory(pid: int, start: str, processes: dict[int, ProcessIdentity],
                proc: Path = PROC, *, track_compilers: bool = False) -> MeasuredMemory | GoneMemory:
    """Read tree memory and capture compiler evidence for a decayed test."""
    owner = processes.get(pid)
    if owner is None or owner.start != start:
        return GoneMemory()
    roots = {pid: start}

    def tree_starts(table: dict[int, ProcessIdentity]) -> dict[int, str]:
        return {member: table[member].start for member in process_tree(roots, table)}

    if not track_compilers:
        def current_starts() -> dict[int, str]:
            table = process_table(proc)
            if table.incomplete:
                raise OSError("process tree is incomplete")
            return tree_starts(table)

        return process_memory(tree_starts(processes), proc, read_members_again=current_starts,
                              membership_incomplete=isinstance(processes, ProcessTable) and processes.incomplete)

    def members() -> MemberSnapshot:
        try:
            table = process_table(proc)
        except OSError as error:
            return MemberSnapshot({}, membership=IncompleteRead(str(error)))
        descendants = process_tree(roots, table)
        starts = {member: processes.get(member, table[member]).start for member in descendants}
        snapshot = capture_members(starts, proc)
        if not descendants or table.incomplete:
            return replace(snapshot, membership=IncompleteRead("process tree is incomplete"))
        return snapshot

    samples, evidence = read_with_members(members, lambda snapshot: read_process_samples(snapshot.identities, proc),
                                          proc, MatchTreeCompilerJobs())
    stable = evidence.stable_pids()
    return measured_processes(samples, stable, proc, compilers=evidence.compiler_evidence(),
                              membership_incomplete=not evidence.membership_complete(stable))


@dataclass(frozen=True)
class EndedStep:
    pass


StepLifetime = PopulatedStepScope | LiveOwnerProcess | EndedStep


def reservation_lifetime(row: Reservation, owner_live: bool) -> StepLifetime:
    """A scope outlives its shell while any of its processes remain."""
    sidecar = row.get("sidecar", "")
    if sidecar:
        try:
            scope_name = Path(sidecar).read_text().strip()
        except FileNotFoundError:
            scope_name = ""
        if scope_name:
            scope = Path(scope_name)
            events = scope / "cgroup.events"
            check_memory_reading(events)
            try:
                if any(line.split() == ["populated", "1"] for line in events.read_text().splitlines()):
                    return PopulatedStepScope(scope)
            except FileNotFoundError:
                pass
            except OSError as error:
                if error.errno != errno.ENODEV:
                    raise
    return LiveOwnerProcess() if owner_live else EndedStep()


def step_memory(row: Reservation, processes: dict[int, ProcessIdentity],
                proc: Path = PROC, *, track_compilers: bool = False) -> StepMemory:
    identity = processes.get(row["pid"])
    owner_live = identity is not None and identity.start == row["start_time"]
    lifetime = reservation_lifetime(row, owner_live)
    if isinstance(lifetime, EndedStep):
        return GoneMemory()
    if isinstance(lifetime, PopulatedStepScope):
        try:
            reading = process_memory(lifetime, proc, track_compilers=track_compilers)
        except FileNotFoundError:
            if not owner_live:
                return GoneMemory()
        else:
            return step_promise(row, reading)
    if track_compilers:
        reading = tree_memory(row["pid"], row["start_time"], processes, proc, track_compilers=True)
    else:
        reading = tree_memory(row["pid"], row["start_time"], processes, proc)
    return step_promise(row, reading)


def step_promise(row: Reservation, reading: StepMemory) -> StepMemory:
    """Keep the accepted need until the reservation ends."""
    return replace(reading, promise=LifetimePromise(row["need"])) if isinstance(reading, MeasuredMemory) else reading

def release_build(row: Reservation) -> bool:
    shape = recorded_build_shape(row.get("shape"))
    return row.get("step") == "build" and isinstance(shape, BuildShape) and shape.profile == "release"


def test_phase_history(row: Reservation, reading: StepMemory,
                       phase: ObservedTestPhase | UnobservedTestPhase
                       ) -> TestPhaseStarted | NoPeakRecorded:
    """Use the frozen test-phase need only after the sampler observes tests."""
    need = read_test_phase_need(row.get("test_phase_need"))
    if (row["step"] == "nextest" and isinstance(reading, MeasuredMemory)
            and isinstance(need, TestPhaseNeed) and isinstance(phase, ObservedTestPhase)):
        return TestPhaseStarted(phase.started_at, phase.peak_bytes, need)
    return NoPeakRecorded()


@dataclass(frozen=True)
class MissingSample:
    """The sampler has not written this file."""


PEAK_SAMPLE_VERSION = 1


@dataclass(frozen=True)
class PeakSample:
    peak: int
    peak_at: float
    wave_at: float
    sampled_at: float
    phase: ObservedTestPhase | UnobservedTestPhase = UnobservedTestPhase()
    buildlog_reservation: str = ""
    legacy: bool = False


@dataclass(frozen=True)
class PeakPublicationPending(IncompleteRead):
    """A sampler has an unpublished peak record."""


type PeakReading = PeakSample | MissingSample | IncompleteRead


def read_peak_record(path: Path) -> str | PeakPublicationPending:
    """Read the record and check the freshness mark on the same inode."""
    with path.open(encoding="utf-8") as stream:
        content = stream.read()
        if os.fstat(stream.fileno()).st_mtime_ns == 0:
            return PeakPublicationPending("peak record predates the latest publication attempt")
    return content


def read_peak_sample(path: Path, *, legacy: bool = False, strict_io: bool = False) -> PeakReading:
    """Read one record or a maximum from a known legacy writer."""
    try:
        _ = path.with_suffix(".sample.pending").lstat()
        return PeakPublicationPending("peak publication pending")
    except FileNotFoundError:
        pass
    except OSError as error:
        if strict_io:
            raise
        return IncompleteRead(str(error))
    try:
        content = read_peak_record(path.with_suffix(".sample"))
        if isinstance(content, PeakPublicationPending):
            return content
        raw = cast(object, json.loads(content))
        if not isinstance(raw, dict):
            raise ValueError("peak sample is not an object")
        fields = cast(dict[str, object], raw)
        version, peak, peak_at, wave_at, sampled_at = (
            fields[key] for key in ("version", "peak_bytes", "peak_at", "wave_at", "sampled_at"))
        if (type(version) is not int or version != PEAK_SAMPLE_VERSION or type(peak) is not int or peak < 0
                or not isinstance(peak_at, (int, float)) or isinstance(peak_at, bool)
                or not isinstance(wave_at, (int, float)) or isinstance(wave_at, bool)
                or not isinstance(sampled_at, (int, float)) or isinstance(sampled_at, bool)
                or not 0 <= peak_at <= wave_at <= sampled_at < math.inf):
            raise ValueError("invalid peak sample")
        phase_peak, started = fields["test_phase_peak_bytes"], fields["test_phase_started_at"]
        phase: ObservedTestPhase | UnobservedTestPhase
        if phase_peak is None and started is None:
            phase = UnobservedTestPhase()
        elif (type(phase_peak) is int and 0 <= phase_peak <= peak and isinstance(started, (int, float))
                and not isinstance(started, bool) and 0 < started <= sampled_at):
            phase = ObservedTestPhase(phase_peak, float(started))
        else:
            raise ValueError("invalid test phase")
        reservation = fields.get("reservation_id", "")
        if not isinstance(reservation, str):
            raise ValueError("invalid reservation identity")
        return PeakSample(peak, peak_at, wave_at, sampled_at, phase, reservation)
    except FileNotFoundError:
        pass
    except OSError as error:
        if strict_io:
            raise
        return IncompleteRead(str(error))
    except (ValueError, KeyError, OverflowError) as error:
        return IncompleteRead(str(error))
    try:
        _ = path.with_suffix(".wave").stat()
    except FileNotFoundError:
        pass
    except OSError as error:
        if strict_io:
            raise
        return IncompleteRead(str(error))
    else:
        return IncompleteRead("wave without a peak sample")
    maximum = path.with_suffix(".max")
    try:
        if legacy:
            with maximum.open() as file:
                peak = int(file.read())
                peak_at = os.fstat(file.fileno()).st_mtime
            if peak > 0:
                return PeakSample(peak, peak_at, peak_at, peak_at, legacy=True)
            return IncompleteRead("invalid legacy maximum")
        _ = maximum.stat()
        return IncompleteRead("maximum without a peak sample")
    except FileNotFoundError:
        pass
    except OSError as error:
        if strict_io:
            raise
        return IncompleteRead(str(error))
    except ValueError as error:
        return IncompleteRead(str(error))
    return MissingSample()


def publish_peak_sample(publish: Callable[[Path, str], None], path: Path, sample: PeakSample) -> None:
    """Replace the whole peak record."""
    destination = path.with_suffix(".sample")
    # Mark the old record before an attempt to create the staging file.
    try:
        os.utime(destination, ns=(0, 0))
    except FileNotFoundError:
        pass
    phase = sample.phase
    publish(destination, json.dumps({
        "version": PEAK_SAMPLE_VERSION, "peak_bytes": sample.peak,
        "peak_at": sample.peak_at, "wave_at": sample.wave_at, "sampled_at": sample.sampled_at,
        "test_phase_peak_bytes": phase.peak_bytes if isinstance(phase, ObservedTestPhase) else None,
        "test_phase_started_at": phase.started_at if isinstance(phase, ObservedTestPhase) else None,
        **({"reservation_id": sample.buildlog_reservation} if sample.buildlog_reservation else {}),
    }) + "\n")


def reservation_peak_history(row: Reservation, sample: PeakReading,
                             now: float, policy: AdmissionPolicy) -> tuple[int, PeakHistory]:
    """Use the peak and wave from the same record."""
    if isinstance(sample, IncompleteRead):
        return 0, PeakFileUnreadable(row["need"])
    if isinstance(sample, MissingSample) or sample.peak == 0:
        return 0, NoPeakRecorded()
    step = row["step"]
    hold = policy.peak_hold.seconds_for(LEGACY_TEST_STEP_NAMES.get(step, step))
    if not release_build(row) and now - sample.wave_at >= hold:
        return 0, PeakDecayed(0, sample.peak, sample.wave_at, sample.wave_at + hold, sample.legacy)
    return sample.peak, PeakSoFar(sample.peak, sample.peak_at, sample.wave_at, sample.legacy,
                                 near_peak_is_fresh=step in DECAYING_TEST_STEPS and now - sample.wave_at < hold)


def reservation_memory(path: Path, row: Reservation, now: datetime,
                       processes: dict[int, ProcessIdentity], proc: Path, policy: AdmissionPolicy) -> StepMemory:
    reading = step_memory(row, processes, proc, track_compilers=row["step"] in DECAYING_TEST_STEPS)
    return reservation_peak_charge(row, reading, read_peak_sample(path, legacy=True), now.timestamp(), policy)


def reservation_peak_charge(row: Reservation, reading: StepMemory, sample: PeakReading,
                            now: float, policy: AdmissionPolicy) -> StepMemory:
    """Select the peak charge from the captured record."""
    peak, history = reservation_peak_history(row, sample, now, policy)
    if isinstance(reading, MeasuredMemory):
        source = reading.anonymous_source
        if isinstance(source, (ScopeSource, ProcessSource)):
            if isinstance(history, PeakDecayed):
                reading = replace(reading, compiler_evidence=source.compiler_evidence)
            elif not isinstance(source.compiler_evidence, records.CompilerEvidenceNotRecorded):
                reading = replace(reading, anonymous_source=replace(
                    source, compiler_evidence=records.CompilerEvidenceNotRecorded()))
        if isinstance(history, PeakFileUnreadable):
            return replace(reading, unknown_peak_promise=row["need"], peak_history=history)
        if (isinstance(sample, PeakSample) and isinstance(sample.phase, ObservedTestPhase)
                and sample.wave_at < sample.phase.started_at and not isinstance(history, PeakDecayed)):
            phase = test_phase_history(row, reading, sample.phase)
            if isinstance(phase, TestPhaseStarted):
                return replace(reading, peak_history=phase)
        return replace(reading, observed_peak=peak, peak_history=history)
    if isinstance(reading, PromisedMemory):
        return PromisedMemory(max(reading.bytes, peak))
    return reading


def member_programs(members: Iterable[int], proc: Path, *, skip_unreadable: bool = False) -> dict[int, str]:
    """Read each member's program name once."""
    programs: dict[int, str] = {}
    for pid in members:
        try:
            programs[pid] = _read_proc_text(proc / str(pid) / "comm").strip()
        except OSError as error:
            if not skip_unreadable and error.errno != errno.ENOENT:
                raise
    return programs


STEP_SCOPE_ENTRY = b"BUILDLOG_STEP_SCOPE="


@dataclass(frozen=True)
class NoStepScope:
    """The process names no step scope."""

    read_error: str = ""


def named_step_scope(pid: int, proc: Path) -> Path | NoStepScope:
    """Read the step scope from the compiler environment."""
    path = proc / str(pid) / "environ"
    try:
        environment = path.read_bytes()
    except OSError as error:
        return NoStepScope(f"{path}: {error}")
    for entry in environment.split(b"\0"):
        if entry.startswith(STEP_SCOPE_ENTRY):
            scope = Path(os.fsdecode(entry.removeprefix(STEP_SCOPE_ENTRY)))
            return scope if scope.is_absolute() else NoStepScope()
    return NoStepScope()


def compiler_members(proc: Path, *, directory: Path | None = None) -> MemberSnapshot:
    """Capture the members and job scopes of the compiler service."""
    require_service = directory is not None
    if directory is None:
        directory = builds_slice_cgroup() / "sccache.service"
    try:
        _ = directory.stat()
    except OSError as error:
        if not require_service and isinstance(error, FileNotFoundError):
            return MemberSnapshot({})
        return MemberSnapshot({}, membership=IncompleteRead(str(error)))
    snapshot = scope_snapshot(directory, proc)
    membership = snapshot.membership
    jobs: dict[int, Path] = {}
    unreadable: set[int] = set()
    for pid, identity in snapshot.identities.items():
        scope = named_step_scope(pid, proc)
        if isinstance(scope, Path):
            jobs[pid] = scope
        elif scope.read_error:
            unreadable.add(pid)
            membership = IncompleteRead(scope.read_error)
        if (not isinstance(identity, MemberIdentity) or isinstance(identity.executable, ExecutableUnreadable)
                or not isinstance(scope, Path) and identity.build_tool() and not identity.sccache_daemon()):
            membership = IncompleteRead("compiler service job identity is incomplete")
    return replace(snapshot, jobs=jobs, membership=membership, unreadable_scopes=frozenset(unreadable))


def sccache_memory(proc: Path = PROC) -> list[StepMemory]:
    """Charge each verified compiler job once inside the compiler service."""
    directory = builds_slice_cgroup() / "sccache.service"

    def read(members: MemberSnapshot) -> tuple[MeasuredMemory, dict[int, str | OSError]]:
        return slice_working_set(directory), read_process_samples(members.jobs, proc)

    try:
        try:
            _ = directory.stat()
        except FileNotFoundError:
            check_memory_reading(directory / "memory.current")
            return []
        (reading, samples), evidence = read_with_members(lambda: compiler_members(proc, directory=directory), read, proc)
    except (OSError, ValueError) as error:
        return [CompilerServiceMemory(0, pid=PidNotRecorded(),
                                      compiler_evidence=records.CompilerEvidenceIncomplete(str(error)))]

    before, after = evidence.before.members, evidence.after.members
    pids = before.identities.keys() & after.identities.keys()
    stable = evidence.stable_pids()
    programs = member_programs(pids, proc, skip_unreadable=True)
    servers = [pid for pid in pids if pid not in before.jobs and pid not in after.jobs and (
        (pid in stable and isinstance(identity := before.identities[pid], MemberIdentity)
         and identity == after.identities[pid] and identity.sccache_daemon())
        or (isinstance(before.identities[pid], MemberIdentityUnavailable)
            and isinstance(after.identities[pid], MemberIdentityUnavailable) and programs.get(pid) == "sccache"))]
    source: ScopeSource | records.NoSource = records.NoSource()
    if (before.identities.keys() == after.identities.keys()
            and not before.unreadable_scopes and not after.unreadable_scopes
            and (pids or isinstance(before.membership, CompleteRead)
                 and isinstance(after.membership, CompleteRead))):
        source = ScopeSource(directory, frozenset(stable.union(servers)))

    completeness = evidence.completeness()
    if isinstance(completeness, CompleteRead):
        completeness = memory_completeness(reading)
    scopes: dict[Path, dict[int, str | OSError]] = {}
    for pid, scope in before.jobs.items():
        if pid in stable and before.identities[pid] == after.identities[pid] and after.jobs.get(pid) == scope:
            scopes.setdefault(scope, {})[pid] = samples[pid]
    jobs: list[CompilerJob] = []
    for scope, processes in sorted(scopes.items()):
        measured = measured_processes(processes, stable, proc, compilers=records.CompilerEvidenceNotRecorded())
        job_read = memory_completeness(measured)
        use = RunUseUnavailable(job_read.reason) if isinstance(job_read, IncompleteRead) else measured.anonymous
        jobs.append(CompilerJob(scope, use))
    compilers: records.CompilerEvidence | records.CompilerEvidenceNotRecorded
    if isinstance(completeness, IncompleteRead):
        compilers = records.CompilerEvidenceIncomplete(completeness.reason)
    elif not before.jobs and not after.jobs and before.identities.keys() | after.identities.keys() == set(servers):
        compilers = records.CompilerEvidenceNotRecorded()
    else:
        compilers = records.CompilerSeen() if evidence.before.compiling() else records.NoCompilerSeen()
    charged = sum(job.use.bytes for job in jobs if isinstance(job.use, AnonymousRunUse))
    return [CompilerServiceMemory(max(0, reading.bytes - charged), swap_bytes=reading.swap_bytes,
        pid=min(servers) if servers else PidNotRecorded(), jobs=tuple(jobs), anonymous_source=source,
        compiler_evidence=compilers)]


class LiveMemoryReading(RuntimeError):
    """A test tried to read the host's memory state."""


def check_memory_reading(path: Path) -> None:
    record_path = os.environ.get("BUILDLOG_LIVE_MEMORY_TRIPWIRE", "")
    if not record_path:
        return
    live_path = os.path.realpath(path)
    cgroup = Path(live_path).is_relative_to("/sys/fs/cgroup")
    if live_path not in ("/proc/meminfo", "/proc/pressure/memory", "/proc/vmstat") and not cgroup:
        return
    try:
        with Path(record_path).open("ab", buffering=0) as output:
            _ = output.write((json.dumps({"reading": live_path, "argv": sys.argv, "pid": os.getpid()}) + "\n").encode())
    except OSError:
        pass  # The refusal below still stops the read; callers swallow OSError.
    if cgroup:
        raise LiveMemoryReading(f"live memory reading {live_path} in a test; fake BUILDLOG_BUILDS_CGROUP (scripts/lint/memory_test_support.py)")
    if live_path == "/proc/vmstat":
        raise LiveMemoryReading(f"live memory reading {live_path} in a test; fake BUILDLOG_VMSTAT (scripts/lint/memory_test_support.py)")
    raise LiveMemoryReading(
        f"live memory reading {live_path} in a test; fake BUILDLOG_MEMINFO and "
        + "BUILDLOG_MEMORY_PRESSURE (scripts/lint/memory_test_support.py)"
    )


def kib_fields(parts: list[str]) -> dict[str, int]:
    """Read a nonnegative byte value with an explicit kB unit."""
    if len(parts) == 3 and parts[2] == "kB" and parts[1].isdecimal():
        return {parts[0].removesuffix(":"): int(parts[1]) * 1024}
    return {}


@dataclass(frozen=True)
class SwapInSample:
    """A sample holds the cumulative swapped-in page count and its monotonic time."""

    at: float
    pages: int


class SwapInHistory:
    """The service reader retains swap-in counters within one window."""

    def __init__(self) -> None:
        self.samples: deque[SwapInSample] = deque()

    def read(self, path: Path, now: float, window_seconds: int) -> int | ReadingUnavailable:
        """Return swap-in bytes between the newest and oldest samples inside the window."""
        check_memory_reading(path)
        try:
            rows = [line.split() for line in _read_proc_text(path).splitlines()]
            counters = [parts for parts in rows if parts and parts[0] == "pswpin"]
            if len(counters) != 1 or len(counters[0]) != 2 or not counters[0][1].isdecimal():
                raise ValueError("expected one nonnegative pswpin page count")
            pages = int(counters[0][1])
            page_size = int(os.sysconf("SC_PAGE_SIZE"))
            if window_seconds < 1 or page_size < 1:
                raise ValueError("the swap-in window and page size must be positive")
        except (OSError, ValueError) as error:
            return ReadingUnavailable(f"{path}: swap-in reading unavailable: {error}")
        if self.samples and (pages < self.samples[-1].pages or now < self.samples[-1].at):
            self.samples.clear()
        while self.samples and self.samples[0].at < now - window_seconds:
            del self.samples[0]
        self.samples.append(SwapInSample(now, pages))
        return (pages - self.samples[0].pages) * page_size


def read_meminfo(path: Path) -> HostMemory:
    check_memory_reading(path)
    values: dict[str, int] = {}
    try:
        text = _read_proc_text(path)
    except (OSError, UnicodeError) as error:
        raise ValueError(f"cannot read MemAvailable from {path}") from error
    for line in text.splitlines():
        values.update(kib_fields(line.split()))
    if "MemAvailable" not in values:
        raise ValueError(f"cannot read MemAvailable from {path}")
    swap_total, swap_free = values.get("SwapTotal", 0), values.get("SwapFree", 0)
    excluded = read_build_and_ci_swap() if swap_total > swap_free else 0
    return HostMemory(values["MemAvailable"], values.get("MemTotal", UnknownHostTotal()),
                      swap_total, swap_free, build_and_ci_swap=excluded)


NO_HOST_SWAP = HostMemory(0, UnknownHostTotal())


def read_pressure(host: HostMemory = NO_HOST_SWAP, *, policy: AdmissionPolicy,
                  pressure_path: Path | None = None) -> Pressure:
    """Read PSI once and retain missing evidence for scheduling and display.

    Without pressure_path, BUILDLOG_MEMORY_PRESSURE or the live PSI file supplies the path.
    """
    readings: dict[str, float] = {}
    path = (pressure_path if pressure_path is not None
            else Path(os.environ.get("BUILDLOG_MEMORY_PRESSURE", "/proc/pressure/memory")))
    check_memory_reading(path)
    try:
        for line in _read_proc_text(path).splitlines():
            parts = line.split()
            if parts and parts[0] in ("full", "some"):
                value = next(float(part.removeprefix("avg10=")) for part in parts[1:] if part.startswith("avg10="))
                if math.isfinite(value) and value >= 0:
                    readings[parts[0]] = value
    except OSError as error:
        detail = f" ({error.strerror})" if error.strerror and len(error.strerror) <= 60 else ""
        return PressureUnavailable(f"pressure unreadable: {path}{detail}")
    except (ValueError, StopIteration):
        return PressureUnavailable(f"pressure unreadable: {path} (incomplete)")
    if "full" not in readings or "some" not in readings:
        return PressureUnavailable(f"pressure unreadable: {path} (incomplete)")
    full, some = readings.get("full", 0.0), readings.get("some", 0.0)
    swap = 100 * max(0, host.swap_total - host.swap_free) / host.swap_total if host.swap_total else 0.0
    return pressure_from_readings(full, some, swap, policy)


def pressure_from_readings(full: float, some: float, swap: float, policy: AdmissionPolicy) -> Pressure:
    """Use one pressure predicate for live admission and replay estimates."""
    if full > policy.pressure.full_avg10_limit:
        return MemoryPressure(full, some, swap, condition="full")
    return MemoryPressure(full, some, swap, condition="some") if some > policy.pressure.some_avg10_limit else NO_PRESSURE_HOLD


def admission_dir(root: Path) -> Path:
    directory = root / "admission"
    directory.mkdir(parents=True, exist_ok=True)
    return directory


def read_reservation(path: Path) -> Reservation:
    """Read one reservation; reject bad fields before a caller uses them."""
    value = cast(object, json.loads(path.read_text()))
    if not isinstance(value, dict):
        raise ValueError("reservation must be an object")
    row = cast(dict[str, object], value)
    if (not isinstance(row.get("pid"), int) or isinstance(row.get("pid"), bool)
            or not isinstance(row.get("need"), int) or isinstance(row.get("need"), bool)
            or not all(isinstance(row.get(key), str) for key in
                       ("start_time", "repo", "step", "worktree", "admitted_at", "sidecar"))):
        raise ValueError("reservation has invalid required fields")
    if (row.get("test_threads") is not None and not isinstance(row["test_threads"], int)
            or row.get("call_id") is not None and not isinstance(row["call_id"], str)):
        raise ValueError("reservation has invalid test threads or call id")
    if "finalization" in row:
        saved = row["finalization"]
        if not isinstance(saved, dict):
            raise ValueError("finalization intent must be an object")
        intent = cast(dict[str, object], saved)
        if (not all(isinstance(intent.get(key), str) for key in ("reservation_id", "ended_at"))
                or not isinstance(intent.get("peak"), int) or isinstance(intent.get("peak"), bool)
                or not isinstance(intent.get("scoped"), bool)
                or intent.get("outcome") not in ("completed", "failed", "killed", "owner_gone")
                or "status" in intent and (not isinstance(intent["status"], int)
                                           or isinstance(intent["status"], bool))):
            raise ValueError("finalization intent has invalid fields")
    width, call = row["test_threads"], row["call_id"]
    row["test_threads"] = (RequestedTestWidth(width) if isinstance(width, int) else
                           UnspecifiedTestWidth() if row["step"] == "nextest" else NoTestWidth())
    row["call_id"] = CallRecord(call) if isinstance(call, str) else NoCallRecord()
    if "job" in row:
        row["job"] = codec.parse_snapshot_value(row["job"], StepJob)
    return cast(Reservation, cast(object, row))


def reservation_rows(directory: Path) -> list[tuple[Path, Reservation]]:
    rows: list[tuple[Path, Reservation]] = []
    for path in directory.glob("*.reservation"):
        try:
            rows.append((path, read_reservation(path)))
        except (OSError, ValueError, KeyError, TypeError):
            pass
    return rows


class TokenWaitIntent(TypedDict):
    reservation: str
    waiter: Waiter


def read_token_wait(path: Path) -> TokenWaitIntent:
    value = cast(object, json.loads(path.read_text()))
    return cast(TokenWaitIntent, codec.parse_snapshot_value(value, TokenWaitIntent))


def read_waiter(path: Path) -> Waiter:
    """Validate persisted waiter fields with the same schema used by snapshots."""
    value = cast(object, json.loads(path.read_text()))
    return records.stored_waiter(cast(Waiter, codec.parse_snapshot_value(value, Waiter)))


def waiter_label(row: Waiter) -> str:
    label = row.get("label", "")
    if label:
        return label
    # Old callers wrote only a pid. Read their label without changing the record.
    process = Path("/proc") / str(row["pid"])
    try:
        folder = (process / "cwd").readlink().name
        argv = _read_proc_text(process / "cmdline").split("\0")
        caller = "verify" if any(item.endswith("/verify.sh") for item in argv) else Path(argv[0]).name
        return f"{folder} ({caller} pid {row['pid']})"
    except (OSError, IndexError):
        return f"caller pid {row['pid']}"


def waiter_order(row: Waiter) -> tuple[int, float, float, int]:
    order = records.waiter_priority(row)
    rank = order.position if isinstance(order, PriorityUnit) else sys.maxsize
    return rank, row.get("order_since", row["since"]), row["since"], row["pid"]


@dataclass(frozen=True)
class WaiterAdmission:
    waiter: Waiter
    decision: AdmissionDecision
    state: QueuedWaiter | TokenWaitingWaiter
    cargo_folder: placement.CargoFolderFree | placement.CargoFolderWait = placement.CargoFolderFree()




def queue_life_identity(row: Waiter) -> QueueLifeIdentity:
    """Identify one logical step across its reservation intervals."""
    return {"pid": row["pid"], "start_time": row["start_time"], "since": row["since"], "unit": "",
            **RecordedQueueIdentities().identity(row["pid"], cast(dict[str, object], cast(object, row)))}


def lifecycle_event[Kind: Literal["admitted", "left", "ended"]](
        identity: QueueLifeIdentity, kind: Kind, key: str) -> LifecycleEventIdentity[Kind]:
    """Give lifecycle events one identity and one retry key."""
    return {**identity, "kind": kind, "event_id": kind + ":" + key}


def queue_times_backward(handle: BinaryIO) -> Generator[dict[str, object]]:
    """Read complete queue events from the tail of an already locked file."""
    if not handle.seek(0, os.SEEK_END):
        return
    with mmap.mmap(handle.fileno(), 0, access=mmap.ACCESS_READ) as contents:
        end = len(contents) - 1  # locked_append has repaired any unfinished tail.
        while end > 0:
            start = contents.rfind(b"\n", 0, end) + 1
            try:
                value = cast(object, json.loads(contents[start:end]))
            except ValueError:
                value = None
            if isinstance(value, dict):
                yield cast(dict[str, object], value)
            end = start - 1


def token_gap_recorded(rows: Iterator[dict[str, object]], event: dict[str, object]) -> bool:
    """Stop the duplicate lookup before this token wait began."""
    left = event.get("token_left_at")
    if not isinstance(left, (int, float)):
        return False
    keys = ("kind", "pid", "start_time", "token_left_at", "episode") if "episode" in event else (
        "kind", "pid", "start_time", "token_left_at")
    for row in rows:
        at = row.get("at")
        if isinstance(at, (int, float)) and at < left:
            return False
        if all(row.get(key) == event.get(key) for key in keys):
            return True
    return False


def append_queue_time(directory: Path, event: dict[str, object], now: float) -> None:
    """Append under the history lock; a token gap can be retried after a stop."""
    path = directory / "queue_times.jsonl"
    require_shared_state_write(Path(__file__), "lint/memory_admit.py", path)
    with store.locked_append(path) as handle:
        with closing(queue_times_backward(handle)) as rows:
            last = next(rows, cast(dict[str, object], {}))
            previous = chain((last,), rows)
            if event.get("kind") == "token_gap":
                if token_gap_recorded(previous, event):
                    return
            elif "event_id" in event:
                event_at = event.get("admitted_at", event.get("ended_at", now))
                lower_bound = event_at if isinstance(event_at, (int, float)) else now
                for row in previous:
                    if isinstance(stamp := row.get("at"), (int, float)) and stamp < lower_bound:
                        break
                    if row.get("event_id") == event["event_id"]:
                        return
            last_at = last.get("at", now)
            at = max(now, float(last_at)) if isinstance(last_at, (int, float)) else now
        store.append_locked(handle, {**event, "at": at})
        if os.fstat(handle.fileno()).st_size > 8 * 1024 * 1024:
            cutoff = now - HISTORY_DAYS * 86400
            kept = [row for row in store.whole_rows(handle, 0)
                    if isinstance(stamp := row.get("at"), (float, int)) and stamp >= cutoff]
            newest: list[str] = []
            size = 0
            for row in reversed(kept):
                line = json.dumps(row, separators=(",", ":")) + "\n"
                size += len(line.encode())
                if size >= 6 * 1024 * 1024:
                    break
                newest.append(line)
            write_text_atomic(path, "".join(reversed(newest)))


@dataclass(frozen=True)
class StepStillOpen:
    pass


@dataclass(frozen=True)
class ReservationEnded:
    ended_at: float
    outcome: FinalOutcomeName
    end_kind: StepEnd | TokenReturn
    peak: PeakSampled | NoPositiveSample


@dataclass(frozen=True)
class LeftQueue:
    ended_at: float
    reason: LeftReason


@dataclass(frozen=True)
class QueueTokenGap:
    token_left_at: float
    token_back_at: float


@dataclass(frozen=True)
class ReservationInterval:
    reservation_id: str
    admitted_at: float
    need: int
    need_source: NeedSource
    is_head: bool
    end: ReservationEnded | StepStillOpen


@dataclass(frozen=True)
class MemoryWaitIncomplete:
    """A later admission has no recorded token return time."""


@dataclass(frozen=True)
class QueueStepLifetime:
    pid: int
    start_time: str
    since: float
    step: str
    repo: str
    intervals: tuple[ReservationInterval, ...]
    token_gaps: tuple[QueueTokenGap, ...]
    end: ReservationEnded | LeftQueue | StepStillOpen
    memory_wait_s: float | MemoryWaitIncomplete


def read_queue_lifetimes(directory: Path) -> tuple[QueueStepLifetime, ...]:
    """Join retained lifecycle records into logical steps under a shared read lock."""
    try:
        events = list(step_estimator.anonymous_history_rows(directory / "queue_times.jsonl"))
    except FileNotFoundError:
        return ()
    grouped: dict[tuple[int, str, float], list[dict[str, object]]] = {}
    for event in events:
        pid, start, since = event.get("pid"), event.get("start_time"), event.get("since")
        if type(pid) is not int or not isinstance(start, str) or type(since) not in (int, float):
            continue
        arrival = float(cast(int | float, since))
        if not math.isfinite(arrival):
            continue
        grouped.setdefault((pid, start, arrival), []).append(event)
    steps: list[QueueStepLifetime] = []
    for (pid, start, since), rows in grouped.items():
        intervals: dict[str, ReservationInterval] = {}
        gaps: list[QueueTokenGap] = []
        end: ReservationEnded | LeftQueue | StepStillOpen = StepStillOpen()
        step, repo = "", ""
        # The append path preserves event order, including equal timestamps.
        for row in rows:
            try:
                kind = row.get("kind")
                step = str(row.get("step", step))
                repo = str(row.get("repo", repo))
                if kind == "admitted":
                    admitted = cast(AdmittedEvent, codec.parse_snapshot_value(row, AdmittedEvent))
                    reservation = admitted["reservation_id"]
                    intervals[reservation] = ReservationInterval(reservation, admitted["admitted_at"],
                        admitted["need"], admitted["need_source"], admitted["is_head"], StepStillOpen())
                    end = StepStillOpen()
                elif kind == "ended":
                    ended = cast(EndedEvent, codec.parse_snapshot_value(row, EndedEvent))
                    reservation = ended["reservation_id"]
                    ending = ReservationEnded(ended["ended_at"], ended["outcome"], ended["end_kind"], ended["peak"])
                    if reservation in intervals:
                        intervals[reservation] = replace(intervals[reservation], end=ending)
                    end = ending if isinstance(ending.end_kind, StepEnd) else StepStillOpen()
                elif kind == "left":
                    left = cast(LeftEvent, codec.parse_snapshot_value(row, LeftEvent))
                    end = LeftQueue(left["ended_at"], left["reason"])
                elif kind == "token_gap":
                    gaps.append(QueueTokenGap(
                        cast(float, codec.parse_snapshot_value(row["token_left_at"], float)),
                        cast(float, codec.parse_snapshot_value(row["token_back_at"], float))))
                    end = StepStillOpen()
            except (KeyError, ValueError, TypeError):
                continue
        ordered = tuple(sorted(intervals.values(), key=lambda interval: interval.admitted_at))
        wait: float | MemoryWaitIncomplete = 0.0
        if ordered:
            wait = max(0.0, ordered[0].admitted_at - since)
            for before, after in zip(ordered, ordered[1:]):
                returns = [gap.token_back_at for gap in gaps
                           if before.admitted_at <= gap.token_left_at <= gap.token_back_at <= after.admitted_at]
                if not returns:
                    wait = MemoryWaitIncomplete()
                    break
                wait += max(0.0, after.admitted_at - max(returns))
        elif isinstance(end, LeftQueue):
            wait = max(0.0, end.ended_at - since)
        else:
            wait = MemoryWaitIncomplete()
        steps.append(QueueStepLifetime(pid, start, since, step, repo, ordered, tuple(gaps), end, wait))
    return tuple(sorted(steps, key=lambda step: (step.since, step.pid, step.start_time)))


@dataclass(frozen=True)
class QueueSourceCounts:
    """Admission sources, logical memory waits, and missing lifecycle evidence."""

    admissions: Mapping[NeedSource, int]
    memory_waits: tuple[float, ...]
    incomplete_memory_waits: int
    unsampled_intervals: int
    open_intervals: int
    completed_steps: int


def count_queue_sources(lifetimes: Sequence[QueueStepLifetime]) -> QueueSourceCounts:
    """Count interval sources and each logical step's memory wait once."""
    admissions: dict[NeedSource, int] = {}
    waits: list[float] = []
    incomplete = 0
    unsampled = 0
    opened = 0
    completed = 0
    for lifetime in lifetimes:
        if isinstance(lifetime.memory_wait_s, MemoryWaitIncomplete):
            incomplete += 1
        else:
            waits.append(lifetime.memory_wait_s)
        if isinstance(lifetime.end, ReservationEnded) and isinstance(lifetime.end.end_kind, StepEnd):
            completed += 1
        for interval in lifetime.intervals:
            source = interval.need_source
            admissions[source] = admissions.get(source, 0) + 1
            if isinstance(interval.end, StepStillOpen):
                opened += 1
            elif isinstance(interval.end.peak, NoPositiveSample):
                unsampled += 1
    return QueueSourceCounts(admissions=admissions, memory_waits=tuple(waits),
                             incomplete_memory_waits=incomplete, unsampled_intervals=unsampled,
                             open_intervals=opened, completed_steps=completed)


def reservation_stem(directory: Path, pid: int, start_time: str, admitted_ns: int) -> Path:
    return directory / f"{pid}-{start_time}-{admitted_ns}"


def waiter_unit_name(identity: WaiterIdentity) -> str:
    return codec.wait_line_name(identity.get("unit", ""), identity["session_name"], identity["folder"], "")


class QueueIdentityReader:
    def __init__(self, processes: dict[int, ProcessIdentity], proc: Path = PROC) -> None:
        self.processes: dict[int, ProcessIdentity] = processes
        self.proc: Path = proc
        self.environments: dict[int, dict[str, str]] = {}
        self.names: dict[str, str] = {}
        from scripts.message import session_records

        registry = session_records.read_registry()
        self.unreadable_registry_paths: tuple[Path, ...] = registry.unreadable
        if self.unreadable_registry_paths:
            print(f"memory queue: {session_records.registry_unreadable_reason(self.unreadable_registry_paths)}",
                  file=sys.stderr)
        for observation in registry.entries:
            record = observation.record
            self.names[record["sessionId"]] = record["name"]

    def identity(self, pid: int, row: dict[str, object]) -> WaiterIdentity:
        session = str(row.get("session_id", ""))
        name = codec.public_queue_text(row.get("session_name"))
        folder = str(row.get("folder") or row.get("worktree") or "")
        step = str(row.get("step", ""))
        owner = self.processes.get(pid)
        if owner is None or owner.start != row.get("start_time"):
            return {"session_id": session, "session_name": name, "step": step, "folder": folder}
        if not folder:
            try:
                folder = str((self.proc / str(pid) / "cwd").readlink())
            except OSError:
                pass
        current, seen = pid, set[int]()
        while not session and current in self.processes and current not in seen:
            seen.add(current)
            if current not in self.environments:
                self.environments[current] = environment_values(self.proc / str(current) / "environ", SESSION_KEYS)
            env = self.environments[current]
            session = env.get("CODEX_THREAD_ID") or env.get("CLAUDE_CODE_SESSION_ID", "")
            name = name or codec.public_queue_text(env.get("CLAUDE_SESSION_NAME"))
            current = self.processes[current].parent
        if not step:
            try:
                argv = _read_proc_text(self.proc / str(pid) / "cmdline").split("\0")
                verb = next((item for item in argv if item in ("test", "lint", "check", "build", "doc", "clippy")), "build")
                step = verb
            except OSError:
                step = "build"
        return {"session_id": session, "session_name": name or codec.public_queue_text(self.names.get(session)),
                "step": step, "folder": folder}


def queue_order_reason(decision: AdmissionDecision, identities: QueueIdentities) -> BehindHead | ReadyForAdmission:
    hold = decision.order_hold
    if isinstance(hold, NoOrderHold):
        return ReadyForAdmission()
    waiter = hold.waiter
    identity = identities.identity(waiter["pid"], cast(dict[str, object], cast(object, waiter)))
    name = waiter_unit_name(identity)
    return BehindHead(name, waiter["since"], identity["session_id"])


def queue_wait_reason(decision: AdmissionDecision, need: int, available: int,
                       identities: QueueIdentities) -> WaitReason:
    order = queue_order_reason(decision, identities)
    if not isinstance(order, ReadyForAdmission):
        return order
    if not isinstance(decision.pressure, NoPressureHold):
        return decision.pressure
    if isinstance(decision.gpu, GpuSlotWait):
        return decision.gpu
    if isinstance(decision.run_limit, records.RunLimitWait):
        return decision.run_limit
    if decision.starts_at:
        return StartSpacingWait(decision.starts_at)
    if not decision.free_passes:
        return NeedsMemory(need, available, decision.threshold, decision.promised, decision.reserve)
    return ReadyForAdmission()


@dataclass(frozen=True)
class QueuedHead:
    waiter: Waiter


@dataclass(frozen=True)
class NoQueuedHead:
    pass


@dataclass(frozen=True)
class HeadPolicy:
    walk: tuple[WaiterAdmission, ...]
    queued_head: QueuedHead | NoQueuedHead
    totals: AdmissionDecision
    room: MemoryRoom | ReadingUnavailable
    returned_claims: frozenset[str]


def reservation_run(row: Reservation, step: RunningStep) -> LiveBuildRun | NoLiveBuildRun:
    """Use the recorded run before the captured ancestor run."""
    return row.get("build_run", step.run)


def reservation_owner(row: Reservation | NoReservation, step: RunningStep) -> str:
    """Use the recorded run identity or the standalone reservation identity."""
    run = reservation_run(row, step) if not isinstance(row, NoReservation) else step.run
    if isinstance(run, LiveBuildRun):
        return records.run_owner(run.pid, run.start_time)
    return row.get("reservation_id", records.run_owner(row["pid"], row["start_time"])) if not isinstance(row, NoReservation) else ""


@dataclass(frozen=True)
class NoReservation:
    """This running row has no reservation."""


@dataclass(frozen=True)
class NoEndedStepSlot:
    """The ended step has no live caller run."""


def ended_step_slot(row: Reservation, ended_at: float,
                    policy: AdmissionPolicy) -> BetweenStepsSlot | NoEndedStepSlot:
    """Keep a live caller's accepted need during the gap after its step ends."""
    origin = row.get("run_origin", FoundRun(row.get("build_run", NoLiveBuildRun())))
    if not isinstance(origin, CallerRun) or not isinstance(origin.run, LiveBuildRun):
        return NoEndedStepSlot()
    waiter = row.get("queue_waiter", {})
    identity = reservation_identity(row)
    absent = records.EndedStepFactNotRecorded()
    job = row.get("job", GATE_JOB_NOT_RECORDED)
    facts = records.EndedStepFacts(job.step if isinstance(job, StepJob) else identity["step"] or absent,
        row.get("package") or waiter.get("package") or PackageNotRecorded(),
        step_project(waiter.get("repository_name", ""), row["repo"]) or absent,
        identity["folder"] or absent, row.get("slot_staff", records.NoEndedStepStaff()), job=job,
        caller_name=identity["session_name"] or absent)
    return BetweenStepsSlot(origin.run, row.get("reservation_id", ""), row["need"],
                            ended_at + policy.timing.slot_gap_seconds, facts)


def between_steps(slot: RunSlot) -> BetweenStepsSlot:
    """Read the held slot from either slot state."""
    return slot.slot if isinstance(slot, ContinuationSlot) else slot


def slot_in_force(slot: RunSlot, now: float) -> bool:
    """Keep a claimed slot until its waiter leaves or its run ends."""
    return isinstance(slot, ContinuationSlot) or now < slot.expires_at


def test_phase_charge(phase: TestPhaseStarted) -> int:
    """Use one margin calculation for the pass and its recorded explanation."""
    return math.ceil(max(phase.peak_so_far, phase.need.bytes) * phase.need.margin)


# Saved queue records can still use the former gate and targeted-test names.
LEGACY_TEST_STEP_NAMES = {"merge-gate": "gate", "targeted-test": "test-affected"}
DECAYING_TEST_STEPS = frozenset({"gate", "test-affected", "nextest", "test", *LEGACY_TEST_STEP_NAMES})


def test_need_override(row: Reservation, reading: StepMemory, compiling_scopes: Collection[Path]
                       ) -> records.TestNeedOverride | records.NoTestNeedOverride:
    """Select the test need for a complete reading."""
    if row["step"] not in DECAYING_TEST_STEPS or not isinstance(reading, MeasuredMemory):
        return records.NoTestNeedOverride()
    history = reading.peak_history
    source = reading.anonymous_source
    accepted = row["need"]
    if (isinstance(reading.compiler_evidence, records.CompilerSeen)
            or (isinstance(source, (ScopeSource, ProcessSource))
                and isinstance(source.compiler_evidence, records.CompilerSeen))
            or isinstance(source, ScopeSource)
            and any(scope_contains_job(source.directory, job_scope) for job_scope in compiling_scopes)):
        return records.TestNeedOverride(accepted, "compiler")
    if isinstance(history, PeakSoFar) and history.near_peak_is_fresh:
        return records.TestNeedOverride(accepted, "near-peak sample")
    if isinstance(history, PeakDecayed):
        if not isinstance(reading.compiler_evidence, records.NoCompilerSeen):
            return records.TestNeedOverride(accepted, "compiler evidence unavailable")
        # Older records used zero to mark a missing sample.
        if (history.sampled or history.bytes > 0) and isinstance(source, (ScopeSource, ProcessSource)):
            return records.TestNeedOverride(min(accepted, math.ceil(history.bytes * history.margin)), "peak after decay")
        return records.TestNeedOverride(accepted, "post-decay sample unavailable")
    return records.NoTestNeedOverride()


def memory_completeness(reading: MeasuredMemory, *, compiler: ReadCompleteness = COMPLETE_READ,
                        attributed: AnonymousRunUse | RunUseUnavailable | None = None) -> ReadCompleteness:
    """Check the memory evidence for a lower need or a history sample."""
    if isinstance(reading.peak_history, PeakFileUnreadable):
        return IncompleteRead("peak evidence unavailable")
    source = reading.anonymous_source
    if isinstance(source, ProcessSource) and source.memory_read_incomplete:
        return IncompleteRead("process memory reading is incomplete")
    if (isinstance(compiler, IncompleteRead) or isinstance(reading.compiler_evidence, records.CompilerEvidenceIncomplete)
            or (isinstance(source, (ScopeSource, ProcessSource))
                and isinstance(source.compiler_evidence, records.CompilerEvidenceIncomplete))):
        return IncompleteRead("compiler evidence unavailable")
    if isinstance(reading.anonymous, RunUseUnavailable) or isinstance(attributed, RunUseUnavailable):
        return IncompleteRead("swap-backed use unavailable")
    return COMPLETE_READ


def need_with_test_override(row: Reservation, reading: MeasuredMemory,
                            override: records.TestNeedOverride | records.NoTestNeedOverride) -> int:
    if isinstance(override, records.TestNeedOverride):
        return override.bytes
    if isinstance(reading, ProgressAdjustedMemory):
        return reading.remaining_need
    if row["step"] == "nextest" and isinstance(reading.peak_history, TestPhaseStarted):
        return test_phase_charge(reading.peak_history)
    return row["need"]


def reservation_need(row: Reservation, reading: StepMemory, *, compiling_scopes: Collection[Path] = (),
                     compiler: ReadCompleteness = COMPLETE_READ,
                     attributed: AnonymousRunUse | RunUseUnavailable | None = None) -> int:
    """Select the need from the accepted need and current memory evidence."""
    if (not isinstance(reading, MeasuredMemory)
            or isinstance(memory_completeness(reading, compiler=compiler, attributed=attributed), IncompleteRead)):
        return row["need"]
    return need_with_test_override(row, reading, test_need_override(row, reading, compiling_scopes))


@dataclass(frozen=True)
class AttributedStepUse:
    use: AnonymousRunUse | RunUseUnavailable
    owns_source: bool


@dataclass(frozen=True)
class CompilerAttribution:
    uses: Mapping[Path, AnonymousRunUse | RunUseUnavailable]
    completeness: ReadCompleteness


def compiler_job_uses(running: Iterable[RunningStep]) -> CompilerAttribution:
    """Sum verified jobs by scope and retain the compiler service read result."""
    uses: dict[Path, AnonymousRunUse | RunUseUnavailable] = {}
    completeness: ReadCompleteness = COMPLETE_READ
    for step in running:
        if isinstance(step.measured, CompilerServiceMemory):
            if isinstance(step.measured.compiler_evidence, records.CompilerEvidenceIncomplete):
                completeness = IncompleteRead(step.measured.compiler_evidence.reason)
                continue
            for job in step.measured.jobs:
                uses[job.scope] = sum_swap_backed_use((uses.get(job.scope, AnonymousRunUse(0)), job.use))
    return CompilerAttribution(uses, completeness)


def attributed_step_uses(inputs: QueueInputs, *,
                         compiler_uses: Mapping[Path, AnonymousRunUse | RunUseUnavailable]
                         ) -> tuple[tuple[Reservation, RunningStep, AttributedStepUse], ...]:
    """Assign each scope, process and compiler job to one step before any grouping."""
    attributed: list[tuple[Reservation, RunningStep, AttributedStepUse]] = []
    active = tuple(zip(inputs.reservations, (step for step in inputs.running if running_has_reservation(step)), strict=True))
    scope_holders: dict[Path, tuple[str, int, MeasuredMemory]] = {}
    process_holders: dict[int, tuple[int, str, int]] = {}
    for index, (row, step) in enumerate(active):
        if not isinstance(step.measured, MeasuredMemory):
            continue
        source = step.measured.anonymous_source
        key = row.get("reservation_id", records.run_owner(row["pid"], row["start_time"]))
        if isinstance(source, ScopeSource):
            previous_scope = scope_holders.get(source.directory)
            if previous_scope is None or key < previous_scope[0]:
                scope_holders[source.directory] = (key, index, step.measured)
        elif isinstance(source, ProcessSource):
            priority = (len(source.processes), key, index)
            for item in source.processes:
                previous_process = process_holders.get(item.pid)
                if previous_process is None or priority[:2] < previous_process[:2]:
                    process_holders[item.pid] = priority
    scope_compilers: dict[Path, AnonymousRunUse | RunUseUnavailable] = {}
    for job_scope, job_use in compiler_uses.items():
        owner_scope = max((scope for scope in scope_holders if scope_contains_job(scope, job_scope)),
                          key=lambda scope: len(scope.parts), default=None)
        if owner_scope is not None:
            scope_compilers[owner_scope] = sum_swap_backed_use((
                scope_compilers.get(owner_scope, AnonymousRunUse(0)), job_use))
    scopes = set(scope_holders)
    roots = {scope for scope in scopes if scopes.isdisjoint(scope.parents)}
    children: dict[Path, list[Path]] = {}
    for scope in scopes - roots:
        parent = next(parent for parent in scope.parents if parent in scopes)
        children.setdefault(parent, []).append(scope)
    scoped_pids: set[int] = set()
    for entry in scope_holders.values():
        source = entry[2].anonymous_source
        if isinstance(source, ScopeSource):
            scoped_pids.update(source.members)
    unclaimed = set(process_holders) - scoped_pids
    for index, (row, step) in enumerate(active):
        use = step.measured.anonymous if isinstance(step.measured, MeasuredMemory) else RunUseUnavailable("scope not measured")
        owns_source = True
        if isinstance(step.measured, MeasuredMemory):
            source = step.measured.anonymous_source
            if isinstance(source, ScopeSource):
                if scope_holders[source.directory][1] != index:
                    use = AnonymousRunUse(0)
                    owns_source = False
                elif isinstance(use, AnonymousRunUse):
                    nested = sum_swap_backed_use(scope_holders[child][2].anonymous
                                               for child in children.get(source.directory, ()))
                    use = (AnonymousRunUse(max(0, use.bytes - nested.bytes))
                           if isinstance(nested, AnonymousRunUse) else nested)
                if owns_source and source.directory in scope_compilers:
                    use = sum_swap_backed_use((use, scope_compilers[source.directory]))
            elif isinstance(source, ProcessSource):
                assigned = tuple(item for item in source.processes
                                 if item.pid in unclaimed and process_holders[item.pid][2] == index)
                owns_source = bool(assigned)
                use = sum_swap_backed_use(item.use for item in assigned)
                unclaimed.difference_update(item.pid for item in assigned)
        attributed.append((row, step, AttributedStepUse(use, owns_source)))
    return tuple(attributed)


def run_memories(inputs: QueueInputs) -> tuple[RunMemory, ...]:
    """Group attributed steps and ephemeral handoffs inside the pure pass."""
    groups: dict[str, RunMemory] = {}
    compiled = compiler_job_uses(inputs.running)
    for row, step, attributed in attributed_step_uses(inputs, compiler_uses=compiled.uses):
        run = reservation_run(row, step)
        owner = reservation_owner(row, step)
        need = reservation_need(row, step.measured, compiling_scopes=compiled.uses,
                                compiler=compiled.completeness, attributed=attributed.use)
        use = attributed.use
        previous = groups.get(owner)
        if previous is None:
            groups[owner] = RunMemory(owner, need, use, run=run)
        else:
            combined = sum_swap_backed_use((previous.use, use))
            groups[owner] = replace(previous, need=previous.need + need, use=combined)
    for slot in inputs.slots:
        if not slot_in_force(slot, inputs.now):
            continue
        held = between_steps(slot)
        owner = records.run_owner(held.run.pid, held.run.start_time)
        previous = groups.get(owner, RunMemory(owner, 0, AnonymousRunUse(0), run=held.run))
        groups[owner] = replace(previous, held=previous.held + held.bytes)
    return tuple(groups.values())


PROGRESS_STEPS = DECAYING_TEST_STEPS | {"build", "check", "clippy", "mend", "t", "cargo"}


def reservation_profile_key(row: Reservation, host: str) -> str:
    """Use the history identity for each step rather than its run owner."""
    if row["step"] == "gate":
        return progress.profile_key((host, row["step"], row.get("shape", GATE_TESTS)))
    width = row["test_threads"].threads if isinstance(row["test_threads"], RequestedTestWidth) else "unknown"
    return progress.profile_key((host, row.get("repo_identity", row["repo"]), row["step"],
        row.get("shape", ""), row.get("test_scope", "full"), row.get("package", ""),
        sorted(step_estimator.history_arguments(row.get("filters"))), width))


def progress_memory(row: Reservation, reading: MeasuredMemory, attributed: AttributedStepUse,
                    counter: progress.ProgressCounter | progress.NoCounter,
                    profile: progress.ProgressProfile | progress.NoMatchingProfile,
                    policy: AdmissionPolicy, *, compiling_scopes: Collection[Path] = (),
                    completeness: ReadCompleteness | None = None) -> ProgressAdjustedMemory:
    """Use a profile only with a current attributed swap-backed reading."""
    if completeness is None:
        completeness = memory_completeness(reading, attributed=attributed.use)
    override: records.TestNeedOverride | records.NoTestNeedOverride = records.NoTestNeedOverride()
    if isinstance(completeness, IncompleteRead):
        window: progress.WindowPeak | progress.NoMatchingProfile = progress.NoMatchingProfile(completeness.reason)
        full_need = row["need"]
    else:
        override = test_need_override(row, reading, compiling_scopes)
        full_need = need_with_test_override(row, reading, override)
        window = (progress.NoMatchingProfile(override.reason) if isinstance(override, records.TestNeedOverride)
                  else progress.window_peak(profile, counter, policy.progress_lookahead_percent))
    need = full_need
    if isinstance(window, progress.WindowPeak):
        basis = read_need_basis(row.get("queue_waiter", {}).get("need_basis"))
        need = step_estimator.shape_headroom_bytes(window.bytes, basis.factor) if isinstance(basis, (ShapeRankedPeak, ShapeLargest)) else window.bytes
        if row["step"] == "nextest" and isinstance(reading.peak_history, TestPhaseStarted):
            phase = reading.peak_history
            if isinstance(counter, progress.ProgressCounter) and counter.phase == "test:1":
                need = test_phase_charge(replace(phase, need=replace(phase.need, bytes=window.bytes)))
            else:
                window = progress.NoMatchingProfile("test phase reset or unmatched phase")
                need = full_need
    return ProgressAdjustedMemory(reading.bytes, anonymous=reading.anonymous,
        anonymous_source=reading.anonymous_source, promise=reading.promise,
        swap_bytes=reading.swap_bytes, observed_peak=reading.observed_peak,
        unknown_peak_promise=reading.unknown_peak_promise, peak_history=reading.peak_history,
        compiler_evidence=reading.compiler_evidence, counter=counter, window=window, remaining_need=need,
        test_need_override=override)


def test_need_text(need: records.TestNeedOverride) -> str:
    """Explain the test evidence that selected the need."""
    if need.reason == "peak after decay":
        return "peak after decay with the test margin"
    if need.reason == "compiler":
        return "full need: compiler running"
    return f"full need: {need.reason}"


def progress_text(reading: StepMemory) -> str:
    """Explain the captured progress decision without reading current files."""
    if not isinstance(reading, ProgressAdjustedMemory):
        return ""
    counter = reading.counter
    phase = (f"{counter.phase}, {format_percent(counter.percent, complete=counter.done == counter.total)} done" if isinstance(counter, progress.ProgressCounter)
             else counter.reason)
    if isinstance(reading.test_need_override, records.TestNeedOverride):
        reason = test_need_text(reading.test_need_override)
    elif isinstance(reading.window, progress.WindowPeak):
        reason = f"highest anonymous use in the next {format_percent(reading.window.lookahead_percent)}"
    else:
        reason = f"full need: {reading.window.reason}"
    return f"{phase}; need {reading.remaining_need / GIB:.1f} GiB; {reason}"


def ci_readings(readings: Iterable[StepMemory]) -> tuple[UnownedSliceMemory, ...]:
    """Select the CI service readings that the queue cap counts."""
    return tuple(reading for reading in readings
                 if isinstance(reading, UnownedSliceMemory) and not isinstance(reading.job_state, NotServiceSlice))


def ci_cap_use(readings: Iterable[StepMemory]) -> int:
    """Return the CI use that the queue cap counts: swap-backed use, as for queued builds.

    The CI file cache is in available RAM already, so the cap does not count it twice.
    A reading without its swap-backed use counts its working set.
    """
    return sum(reading.anonymous.bytes if isinstance(reading.anonymous, AnonymousRunUse) else reading.bytes
               for reading in ci_readings(readings))


def inputs_room(inputs: QueueInputs, policy: AdmissionPolicy) -> MemoryRoom | ReadingUnavailable:
    """Calculate room from the captured run and CI readings."""
    ci_use = ci_cap_use(step.measured for step in inputs.running)
    return memory_room(inputs.host, run_memories(inputs), policy, ci_use=ci_use)


def head_policy(inputs: QueueInputs, now: float, policy: AdmissionPolicy, next_start: NextStartAt) -> HeadPolicy:
    ordered = ranked_queue_waiters(inputs)
    candidate = first_queued_waiter((row for _, row in ordered), inputs.pending_remote_starts)
    queued_head: QueuedHead | NoQueuedHead = QueuedHead(candidate.waiter) if isinstance(candidate, QueuedWaiter) else NoQueuedHead()
    safety = policy.safety_bytes
    returned_claims: set[str] = set()
    while True:
        room = inputs_room(inputs, policy)
        kept, used = (room.kept, room.used) if isinstance(room, MemoryRoom) else (0, 0)
        admissions = admission_walk(inputs, ordered, room, now, policy, kept, used, safety, next_start)
        if not inputs.slots:
            break
        held_owners = {records.waiter_owner(entry.waiter) for entry in admissions
                       if entry.decision.reused_slot and isinstance(entry.decision.order_hold, HeldBehindHead)}
        if not held_owners:
            break
        # Return the claim before checking the earlier row's room again.
        returned_claims.update(slot.slot.reservation for slot in inputs.slots
                               if isinstance(slot, ContinuationSlot) and slot.owner in held_owners)
        inputs = replace(inputs, slots=tuple(slot for slot in inputs.slots
            if not isinstance(slot, ContinuationSlot) or slot.owner not in held_owners))
    clear = (isinstance(room, MemoryRoom) and isinstance(inputs.pressure, NoPressureHold)
             and isinstance(inputs.build_space, records.NoBuildSpaceHold))
    totals = AdmissionDecision("admit" if clear else "hold",
        kept + safety, kept, safety, used, inputs.pressure, used + kept)
    return HeadPolicy(tuple(admissions), queued_head, totals, room, frozenset(returned_claims))


def start_spacing_after(now: float, policy: AdmissionPolicy) -> NextStartAt:
    return NextStartAt(now + policy.timing.recovery_start_seconds)


def gpu_test_reservation(row: Reservation, gpu: GpuTestSlots) -> bool:
    """Count an admitted local step of a GPU repository that runs tests."""
    waiter = row.get("queue_waiter")
    repository = waiter.get("repository_name", row["repo"]) if waiter is not None else row["repo"]
    return gpu.holds(repository, row["step"])


def repository_run_owner(row: Reservation | Waiter) -> str:
    run = row.get("build_run")
    if isinstance(run, LiveBuildRun):
        return records.run_owner(run.pid, run.start_time)
    return records.run_owner(row["pid"], row["start_time"])


def reserved_repository_runs(inputs: QueueInputs, limits: records.RepositoryRunLimits) -> dict[str, set[str]]:
    """Count distinct runs from local reservations and Verify slots."""
    runs = {repository: set(owners) for repository, owners in inputs.verify_run_owners.items()}
    for row in inputs.reservations:
        waiter = row.get("queue_waiter")
        repository = waiter.get("repository_name", row["repo"]) if waiter is not None else row["repo"]
        if isinstance(limits.for_step(inputs.local_machine, repository, row["step"]), records.RepositoryRunLimit):
            runs.setdefault(repository, set()).add(repository_run_owner(row))
    return runs


# A. A zero-need step can pass earlier rows when this switch is on.
ZERO_NEED_MAY_PASS = False

# B. A non-GPU step can pass a waiter for a GPU slot when this switch is on.
GPU_WAIT_MAY_PASS = False

# C. A continuation within its claim can pass earlier rows when this switch is on.
CONTINUATION_MAY_PASS = False


def can_use_natedev(row: Waiter) -> bool:
    route = records.waiter_route(row)
    return not isinstance(route, MacOnly) and (not isinstance(route, PinnedTarget) or route.target == "natedev")


def admission_walk(inputs: QueueInputs, ordered: list[tuple[Path, RankedWaiter]],
                   room: MemoryRoom | ReadingUnavailable,
                   now: float, policy: AdmissionPolicy, kept: int, used: int, safety: int,
                   next_start: NextStartAt) -> list[WaiterAdmission]:
    """Admit local steps in order and name the first local step that waits."""
    if isinstance(room, MemoryRoom):
        remaining, readable = room.signed_room, True
    else:
        remaining, readable = 0, False
    claims = {slot.owner: slot for slot in inputs.slots if isinstance(slot, ContinuationSlot)}
    decisions: list[WaiterAdmission] = []
    clear = isinstance(inputs.pressure, NoPressureHold)
    disk_allows_start = isinstance(inputs.build_space, records.NoBuildSpaceHold)
    due = not isinstance(inputs.spacing, NextStartAt) or now >= inputs.spacing.at
    active_slots = tuple(slot for slot in inputs.slots if slot_in_force(slot, inputs.now))
    # A repository limit does not take the start-alone place.
    memory_head_seen = False
    new_started = False
    gpu = policy.gpu_tests
    # The reservation is the slot: it ends at release or when its owner exits.
    gpu_used = sum(gpu_test_reservation(row, gpu) for row in inputs.reservations)
    limits = policy.repository_runs
    repository_runs = reserved_repository_runs(inputs, limits)
    run_limit_waiters: dict[str, str] = {}
    first_held_by_run_limit: dict[str, RankedWaiter] = {}
    first_for_folder: dict[placement.CargoFolder, Waiter] = {}
    folder_slot_bytes: dict[placement.CargoFolder, int] = {}
    for owner, claim in claims.items():
        folder = inputs.cargo_folders.get(owner)
        if folder is not None:
            folder_slot_bytes[folder] = folder_slot_bytes.get(folder, 0) + claim.slot.bytes
    first_folder_wait: Waiter | NoWaiter = NoWaiter()
    first_held: RankedWaiter | NoWaiter = NoWaiter()
    first_held_other_than_gpu: RankedWaiter | NoWaiter = NoWaiter()
    positions = ({records.waiter_owner(row): position for position, (_, row) in enumerate(ordered)}
                 if limits.by_machine_and_repository else {})
    for _, row in ordered:
        owner = records.waiter_owner(row)
        claim = claims.get(owner)
        held = claim.slot.bytes if claim is not None else 0
        need = row["need"]
        extra = max(0, need - held)
        reused = claim is not None
        within = reused and need <= held
        remote_start_pending = owner in inputs.pending_remote_starts
        state = QueuedWaiter(row) if remote_start_pending else waiter_state(row)
        fresh = not estimate_expired(row, now, policy)
        local_route = can_use_natedev(row)
        local = local_route and isinstance(state, QueuedWaiter)
        repository = row.get("repository_name", "")
        verify_owner = inputs.verify_slot_requests.get(owner)
        limit: records.RepositoryRunLimit | records.NoRepositoryRunLimit = records.NoRepositoryRunLimit()
        if local and not remote_start_pending:
            limit = (limits.for_repository(inputs.local_machine, repository) if verify_owner is not None
                     else limits.for_step(inputs.local_machine, repository, row.get("step", "")))
        runs = repository_runs.setdefault(repository, set()) if isinstance(limit, records.RepositoryRunLimit) else None
        run_owner = verify_owner if verify_owner is not None else repository_run_owner(row)
        exempt = bool(limits.exempt_unit and
                      (row.get("unit") == limits.exempt_unit or owner in inputs.run_limit_exempt_owners))
        # A run that already holds a place does not wait behind a new run of its repository (rule 7).
        follows_run_limit = runs is not None and not exempt and run_owner not in runs
        run_wait: records.RunLimitFree | records.RunLimitWait = records.RunLimitFree()
        if (follows_run_limit and isinstance(limit, records.RepositoryRunLimit)
                and runs is not None and run_owner not in runs and len(runs) >= limit.maximum):
            run_wait = records.RunLimitWait(len(runs), limit.maximum, repository, inputs.local_machine)
        folder = inputs.cargo_folders.get(owner) if local_route else None
        folder_busy = folder in inputs.occupied_cargo_folders
        earlier = first_for_folder.get(folder, NoWaiter()) if folder is not None else NoWaiter()
        if not isinstance(earlier, NoWaiter):
            earlier_limit = run_limit_waiters.get(records.waiter_owner(earlier))
            if earlier_limit is not None and (not follows_run_limit or earlier_limit != repository):
                earlier = NoWaiter()
        # A grant returns the other continuation claims for this folder.
        released = (folder_slot_bytes.get(folder, 0) - held
                    if folder is not None and not folder_busy and isinstance(earlier, NoWaiter) else 0)
        checked_room = remaining + released
        alone = local and not memory_head_seen and not inputs.reservations and all(
            isinstance(slot, ContinuationSlot) and slot.owner == owner for slot in active_slots)
        fits = extra <= checked_room
        basis: StartBasis = (WithinSlot() if within else Fits() if fits else
                             StartsAlone() if alone else DoesNotFit())
        room_passes = not isinstance(basis, DoesNotFit)
        spacing = (inputs.spacing.at if isinstance(inputs.spacing, NextStartAt) and not due else
                   next_start.at if new_started and now < next_start.at else 0.0)
        wait = inputs.local_waits.get(owner)
        ready = (local and disk_allows_start and wait is None and not remote_start_pending and fresh
                 and (within or readable and clear and room_passes) and (reused or not spacing))
        gpu_step = gpu.holds(row.get("repository_name", ""), row.get("step", ""))
        gpu_wait = GpuSlotWait(gpu_used, gpu.slots) if gpu_step and gpu_used >= gpu.slots else GpuSlotFree()
        order_hold: NoOrderHold | HeldBehindHead = NoOrderHold()
        ahead = first_held_other_than_gpu if GPU_WAIT_MAY_PASS and not gpu_step else first_held
        if follows_run_limit and (limited := first_held_by_run_limit.get(repository)) is not None:
            if isinstance(ahead, NoWaiter) or positions[records.waiter_owner(limited)] < positions[records.waiter_owner(ahead)]:
                ahead = limited
        may_pass = (ZERO_NEED_MAY_PASS and need == 0) or (CONTINUATION_MAY_PASS and within)
        if local and not may_pass and not isinstance(ahead, NoWaiter):
            order_hold = HeldBehindHead(records.stored_waiter(ahead))
        elif local and not isinstance(first_folder_wait, NoWaiter):
            order_hold = HeldBehindHead(first_folder_wait)
        elif ready and not isinstance(earlier, NoWaiter):
            order_hold = HeldBehindHead(earlier)
        if folder is not None and isinstance(earlier, NoWaiter):
            first_for_folder[folder] = records.stored_waiter(row)
        can_start = (ready and not folder_busy and isinstance(gpu_wait, GpuSlotFree)
                     and isinstance(run_wait, records.RunLimitFree)
                     and isinstance(order_hold, NoOrderHold))
        decision = AdmissionDecision("admit" if can_start else "hold",
            extra + kept + safety, kept, safety, used,
            NO_PRESSURE_HOLD if within else inputs.pressure,
            used + kept,
            room_passes, order_hold, 0.0 if reused else spacing,
            reused_slot=reused, room=RoomCheck(extra, checked_room, room_passes, basis=basis),
            gpu=gpu_wait, run_limit=run_wait)
        cargo_folder = placement.CargoFolderWait() if folder_busy else placement.CargoFolderFree()
        decisions.append(WaiterAdmission(row, decision, state, cargo_folder))
        if can_start:
            memory_head_seen = True
            remaining += held + released - need
            gpu_used += gpu_step
            if runs is not None:
                runs.add(run_owner)
            if not reused:
                new_started = True
        elif local or folder_busy:
            if folder_busy and isinstance(first_folder_wait, NoWaiter):
                first_folder_wait = records.stored_waiter(row)
            # A row that waits for its own repository limit, or behind such a row, holds back no
            # other repository, also when it is not ready or does not fit in memory. Its place as
            # memory head starts only when its limit no longer holds it (rule 8).
            if not folder_busy and isinstance(gpu_wait, GpuSlotFree) and (
                    records.waiter_owner(order_hold.waiter) in run_limit_waiters
                    if isinstance(order_hold, HeldBehindHead) else isinstance(run_wait, records.RunLimitWait)):
                run_limit_waiters[owner] = repository
                _ = first_held_by_run_limit.setdefault(repository, row)
            else:
                memory_head_seen |= local
                if isinstance(first_held, NoWaiter):
                    first_held = row
                if GPU_WAIT_MAY_PASS and isinstance(first_held_other_than_gpu, NoWaiter) and not (
                        ready and not folder_busy and isinstance(gpu_wait, GpuSlotWait)):
                    first_held_other_than_gpu = row
    return decisions


def wait_holder_identity(session_id: str, session_name: str, unit: str) -> records.WaitHolder:
    """Prefer the recorded session, then the recorded unit."""
    if session_id:
        return records.SessionHolder(session_id, session_name)
    if unit:
        return records.UnitHolder(unit)
    return records.NoHolder()


def admission_wait_holder(decision: AdmissionDecision, reason: WaitReason,
                          inputs: QueueInputs, room: MemoryRoom | ReadingUnavailable) -> records.WaitHolder:
    """Name the recorded order hold or the largest grouped charge."""
    cause = reason.cause if isinstance(reason, HeadAdmissionStatus) else reason
    if isinstance(cause, BehindHead) and isinstance(decision.order_hold, HeldBehindHead):
        waiter = decision.order_hold.waiter
        return wait_holder_identity(waiter.get("session_id", ""), waiter.get("session_name", ""), waiter.get("unit", ""))
    if decision.state != "hold" or not isinstance(cause, NeedsMemory) or not isinstance(room, MemoryRoom) or not room.runs:
        return records.NoHolder()
    largest = max(room.runs, key=lambda held: (
        held.bytes + (held.memory.use.bytes if isinstance(held.memory.use, AnonymousRunUse) else 0),
        held.memory.owner))
    identities: list[tuple[str, str, str]] = []
    reservations = iter(inputs.reservations)
    for step in inputs.running:
        row = next(reservations) if running_has_reservation(step) else NoReservation()
        if reservation_owner(row, step) == largest.memory.owner:
            identities.append((step.session_id, step.session_name, step.unit))
    if not identities:
        return records.NoHolder()
    session_id, session_name, unit = max(identities, key=lambda identity: (bool(identity[0]), bool(identity[2]), identity))
    return wait_holder_identity(session_id, session_name, unit)


def admission_pass(inputs: QueueInputs, now: float, policy: AdmissionPolicy) -> PassResult:
    next_start = start_spacing_after(now, policy)
    resolved = head_policy(inputs, now, policy, next_start)
    candidate = resolved.queued_head
    head_owner = records.waiter_owner(candidate.waiter) if isinstance(candidate, QueuedHead) else ""
    available = inputs.host.available if isinstance(inputs.host, HostMemory) else 0
    rows: list[PassRow] = []
    endings: tuple[PassResult, ...] = ()
    rank = 0
    spacing_waits: dict[str, float] = {}
    for entry in resolved.walk:
        row, decision = entry.waiter, entry.decision
        owner = records.waiter_owner(row)
        first = head_owner == owner
        within = isinstance(decision.room.basis, WithinSlot)
        remote_start_pending = owner in inputs.pending_remote_starts
        local_wait = inputs.local_waits.get(owner)
        if isinstance(entry.state, TokenWaitingWaiter) and not isinstance(entry.cargo_folder, placement.CargoFolderWait):
            reason: WaitReason = entry.state
        else:
            expired = estimate_expired(row, now, policy)
            if (not remote_start_pending and can_use_natedev(row)
                    and isinstance(inputs.build_space, records.BuildSpaceHold)):
                if expired:
                    cause: HeadCause = EstimateExpired(row.get("estimated_at", now))
                elif isinstance(decision.order_hold, HeldBehindHead):
                    cause = queue_order_reason(decision, RecordedQueueIdentities())
                else:
                    cause = inputs.build_space
            elif isinstance(entry.cargo_folder, placement.CargoFolderWait):
                cause = entry.cargo_folder
            elif isinstance(resolved.room, ReadingUnavailable) and not within:
                cause = resolved.room
            elif isinstance(decision.order_hold, HeldBehindHead):
                ahead = records.waiter_owner(decision.order_hold.waiter)
                folder = inputs.cargo_folders.get(owner)
                if (decision.starts_at and spacing_waits.get(ahead) == decision.starts_at
                        and folder is not None and folder == inputs.cargo_folders.get(ahead)
                        and isinstance(decision.pressure, NoPressureHold)
                        and isinstance(decision.gpu, GpuSlotFree)
                        and isinstance(decision.run_limit, records.RunLimitFree) and not expired):
                    cause = StartSpacingWait(decision.starts_at)
                else:
                    cause = queue_order_reason(decision, RecordedQueueIdentities())
            elif remote_start_pending:
                cause = BehindHead("remote startup", row["since"], "")
            elif isinstance(local_wait, placement.EvidenceNeeded):
                cause = ReadingUnavailable(local_wait.reason)
            elif expired:
                cause = EstimateExpired(row.get("estimated_at", now))
            else:
                cause = cast(HeadCause, queue_wait_reason(decision, row["need"], available, RecordedQueueIdentities()))
            if isinstance(cause, StartSpacingWait):
                spacing_waits[owner] = cause.at
            reason = HeadAdmissionStatus(decision, row["need"], available, cause=cause) if first else cause
        proposal: ProposedAdmission | NotAdmitted = NotAdmitted()
        if decision.state == "admit":
            spacing = inputs.spacing if decision.reused_slot else next_start
            rank += 1
            proposal = ProposedAdmission(rank, spacing)
        blocker: BlockingIndex | NoSingleBlocker | BlockerNotRequested = BlockerNotRequested()
        if owner in inputs.blockers_for and decision.state == "hold" and isinstance(entry.state, QueuedWaiter):
            if not endings:
                endings = tuple(admission_pass(inputs_after_steps_end(inputs, frozenset((ended,)), policy), now, policy)
                                for ended in range(len(inputs.running)))
            blocker = blocking_index(owner, endings)
        rows.append(PassRow(owner, decision, reason, blocker, proposal,
                            admission_wait_holder(decision, reason, inputs, resolved.room)))
    return PassResult(tuple(rows), resolved)

def released_resident_bytes(running: tuple[RunningStep, ...], ended: frozenset[int]) -> int:
    """Only measured resident memory of ended rows becomes available RAM."""
    builds = builds_slice_cgroup()
    return sum(queue_resident_bytes(step.measured, builds)
               for index, step in enumerate(running) if index in ended)


def running_has_reservation(step: RunningStep) -> bool:
    """Identify running rows that consume one reservation in the same order."""
    return not isinstance(step.measured, (CompilerServiceMemory, UnownedSliceMemory, records.RemoteMemoryUnavailable))


def inputs_after_steps_end(inputs: QueueInputs, ended: frozenset[int], policy: AdmissionPolicy) -> QueueInputs:
    """Keep the same evidence, removing ended rows and returning their resident bytes."""
    freed = released_resident_bytes(inputs.running, ended)
    host = replace(inputs.host, available=inputs.host.available + freed) if isinstance(inputs.host, HostMemory) else inputs.host
    reservations: list[Reservation] = []
    slots = list(inputs.slots)
    reservation_index = 0
    for index, step in enumerate(inputs.running):
        if running_has_reservation(step):
            reservation = inputs.reservations[reservation_index]
            if index not in ended:
                reservations.append(reservation)
            else:
                slot = ended_step_slot(reservation, inputs.now, policy)
                if isinstance(slot, BetweenStepsSlot):
                    slots.append(slot)
            reservation_index += 1
    return replace(inputs, host=host,
        running=tuple(step for index, step in enumerate(inputs.running) if index not in ended),
        reservations=tuple(reservations), slots=tuple(slots), blockers_for=frozenset())


def blocking_index(owner: str, endings: tuple[PassResult, ...]) -> BlockingIndex | NoSingleBlocker:
    """Find a unique ending among scenarios shared by every requested row."""
    blockers = [index for index, result in enumerate(endings)
                if any(row.owner == owner and isinstance(row.admission, ProposedAdmission) for row in result.rows)]
    return BlockingIndex(blockers[0]) if len(blockers) == 1 else NoSingleBlocker()


def blocker_identity(index: BlockingIndex | NoSingleBlocker | BlockerNotRequested,
                     reservations: list[Reservation], processes: dict[int, ProcessIdentity], proc: Path) -> Blocker:
    """Resolve a pass's unique blocker only at the process/sidecar boundary."""
    if not isinstance(index, BlockingIndex):
        return NoSingleBlocker()
    if index.index >= len(reservations):
        return UnitBlocker("sccache.service")
    row = reservations[index.index]
    reader = QueueIdentityReader(processes, proc)
    identity = reader.identity(row["pid"], cast(dict[str, object], cast(object, row)))
    if identity["session_id"]:
        name = identity["session_name"]
        if not name and reader.unreadable_registry_paths:
            return ReservationBlocker(identity["session_id"], BlockerSessionNameUnknown(reader.unreadable_registry_paths))
        return ReservationBlocker(identity["session_id"], name)
    if row["sidecar"]:
        try:
            unit = Path(Path(row["sidecar"]).read_text().strip()).name
            if unit.endswith((".scope", ".service")):
                return UnitBlocker(unit)
        except OSError:
            pass
    return NoSingleBlocker()


NO_MEMORY_READINGS: Mapping[Path, StepMemory] = {}


@dataclass(frozen=True)
class ReadingNotTaken:
    pass


READING_NOT_TAKEN = ReadingNotTaken()


class RecordedQueueIdentities:
    """Identity evidence already resolved by gather_queue_inputs."""

    def identity(self, _pid: int, row: dict[str, object]) -> WaiterIdentity:
        identity: WaiterIdentity = {"session_id": str(row.get("session_id", "")),
            "session_name": str(row.get("session_name", "")),
            "step": str(row.get("step", "")), "folder": str(row.get("folder", ""))}
        if row.get("unit"):
            identity["unit"] = str(row["unit"])
        return identity


class QueueIdentities(Protocol):
    def identity(self, pid: int, row: dict[str, object], /) -> WaiterIdentity: ...


def decision_checks(decision: AdmissionDecision, need: int, available: int) -> tuple[RoomCheck, FreeCheck]:
    return (decision.room,
            FreeCheck(available, need, decision.reserve, decision.promised, decision.threshold, decision.free_passes))


def queue_read_from(inputs: QueueInputs, policy: AdmissionPolicy) -> QueueRead:
    return queue_read_from_pass(inputs, policy, admission_pass(inputs, inputs.now, policy))


def queue_read_from_pass(inputs: QueueInputs, policy: AdmissionPolicy,
                         result: PassResult) -> QueueRead:
    ordered = ranked_queue_waiters(inputs)
    candidate = result.policy.queued_head
    identities = RecordedQueueIdentities()
    available = inputs.host.available if isinstance(inputs.host, HostMemory) else 0
    totals = result.policy.totals
    builds = builds_slice_cgroup()
    explained: list[ExplainedRunningStep] = []
    compiled = compiler_job_uses(inputs.running)
    reservations = iter(attributed_step_uses(inputs, compiler_uses=compiled.uses))
    for step in inputs.running:
        reading = step.measured
        admitted_at: float | AdmissionTimeNotRecorded = AdmissionTimeNotRecorded()
        need = 0
        owner = reservation_owner(NoReservation(), step)
        if running_has_reservation(step):
            row, _, attributed = next(reservations)
            admitted_at = step_estimator.epoch(row["admitted_at"])
            need = reservation_need(row, reading, compiling_scopes=compiled.uses,
                                    compiler=compiled.completeness, attributed=attributed.use)
            owner = reservation_owner(row, step)
        measured = queue_resident_bytes(reading, builds)
        charge = max(need, measured)
        explained.append(ExplainedRunningStep(step, admitted_at, need, measured, charge, owner=owner))
    waiting: list[WaitingStep] = []
    first: HeadExplanation | TokenWaitersOnly | NoWaiter = NoWaiter()
    line: list[LineWaiter] = []
    for (_, row), admission in zip(ordered, result.rows, strict=True):
        own = admission.decision
        identity = identities.identity(row["pid"], cast(dict[str, object], cast(object, row)))
        step = WaitingStep(row["pid"], identity["session_id"], identity["session_name"], identity["step"],
                           identity["folder"], row["since"], row["need"], admission.reason, row.get("unit", ""),
                           project=step_project(row.get("repository_name", "")),
                           run=row.get("build_run", NoLiveBuildRun()),
                           package=row["package"] if "package" in row else PackageNotRecorded(),
                           job=row.get("job", GATE_JOB_NOT_RECORDED),
                           route=records.waiter_route(row), ci_runner=row.get("ci_runner", ""),
                           ci_job_start=records.waiter_job_start(row), what=row.get("what", ""))
        waiting.append(step)
        if isinstance(candidate, QueuedHead) and records.waiter_owner(row) == records.waiter_owner(candidate.waiter):
            width = row.get("test_threads")
            source: RecordedNeed | NeedSourceNotRecorded = NeedSourceNotRecorded()
            if "need_source" in row:
                source = RecordedNeed(row["need_source"], row.get("need_runs", 0), HISTORY_DAYS,
                    row.get("test_scope", "full"), row.get("package", ""), tuple(row.get("filters", [])),
                    width if width is not None else WidthNotRecorded(), read_need_basis(row.get("need_basis")))
            first = HeadExplanation(step, source, own, *decision_checks(own, step.need, available),
                                    isinstance(records.waiter_priority(row), PriorityUnit),
                                    cause=cast(HeadAdmissionStatus, admission.reason).cause)
        else:
            line.append(LineWaiter(step, own.state == "admit", own, *decision_checks(own, step.need, available)))
    if waiting and isinstance(first, NoWaiter):
        first = TokenWaitersOnly()
    # The compiler source records scan evidence for the alert. The queue view uses sources for swap ownership.
    running = tuple(replace(step, measured=replace(step.measured, anonymous_source=records.NoSource()))
                    if isinstance(step.measured, CompilerServiceMemory) and isinstance(step.measured.anonymous_source, ScopeSource)
                    else step for step in inputs.running)
    view = QueueView(tuple(waiting), running, available, totals.promised, totals.reserve, inputs.now)
    host = (HostAvailable(inputs.host.available, inputs.host.total, policy.safety_bytes, inputs.pressure)
            if isinstance(inputs.host, HostMemory) else inputs.host)
    explanation = QueueExplanation(inputs.now, host, tuple(explained),
        QueueMemoryTotals(sum(item.charged for item in explained), sum(item.measured for item in explained),
                          sum(max(0, item.charged - item.measured) for item in explained)), first,
        WaitingLine(tuple(line), len(line), sum(item.fits_now for item in line),
                    min((item.waiter.need for item in line), default=0), max((item.waiter.need for item in line), default=0),
                    min((item.waiter.since for item in line), default=inputs.now)),
        inputs, tuple(row for _, row in ordered), inputs.reservations,
        inputs.spacing, inputs.priority, room=result.policy.room, policy=policy)
    return QueueRead(view, explanation, ordered)


@dataclass(frozen=True)
class ProcessesNotRead:
    pass


@dataclass
class QueueSnapshotReadings:
    policy: AdmissionPolicy = field(kw_only=True)
    processes: dict[int, ProcessIdentity] | ProcessesNotRead
    memory: dict[Path, StepMemory]
    host: HostMemory | ReadingUnavailable | ReadingNotTaken = ReadingNotTaken()
    pressure: Pressure | ReadingNotTaken = ReadingNotTaken()
    spacing: StartSpacing | ReadingNotTaken = ReadingNotTaken()
    compilers: list[StepMemory] | ReadingNotTaken = ReadingNotTaken()
    order: QueueOrderContext | QueueOrderNotResolved = QUEUE_ORDER_NOT_RESOLVED


def step_matches(selector: str, step: WaitingStep | RunningStep) -> bool:
    return selector in (step.session_id, step.session_name, step.folder, Path(step.folder).name)


def match_waiters(selector: str, view: QueueView) -> list[int]:
    if selector.isdecimal():
        place = int(selector)
        return [place] if 1 <= place <= len(view.waiting) else []
    return [place for place, step in enumerate(view.waiting, 1) if step_matches(selector, step)]


def queue_view() -> QueueView:
    return queue_read().view


def explain_queue() -> QueueExplanation:
    """Explain admission under the queue's shared lock without history or SQLite reads."""
    return queue_read().explanation


def head_after_steps_end(explanation: QueueExplanation, ended: tuple[int, ...]) -> HeadAfterEnd:
    """Reapply admission to this snapshot after the named running rows end; read no files."""
    head = explanation.head
    if isinstance(head, (NoWaiter, TokenWaitersOnly)):
        return head
    indices = frozenset(ended)
    released = [row for index, row in enumerate(explanation.running) if index in indices]
    inputs = inputs_after_steps_end(explanation.decided_from, indices, explanation.policy)
    result = admission_pass(inputs, explanation.now, explanation.policy)
    candidate = result.policy.queued_head
    if isinstance(candidate, NoQueuedHead):
        return NoWaiter()
    owner = records.waiter_owner(candidate.waiter)
    row = next(row for row in result.rows if row.owner == owner)
    cause = cast(HeadAdmissionStatus, row.reason).cause
    if isinstance(cause, (EstimateExpired, ReadingUnavailable)):
        return cause
    decision = row.decision
    freed = released_resident_bytes(explanation.decided_from.running, indices)
    before_room = explanation.room
    after_room = result.policy.room
    growth_drop = (before_room.kept - after_room.kept
                   if isinstance(before_room, MemoryRoom) and isinstance(after_room, MemoryRoom) else 0)
    charge_drop = sum(row.charged for row in released)
    if isinstance(cause, ReadyForAdmission):
        return HeadAdmitsAfterEnd(ended, decision, charge_drop, freed, growth_drop)
    if isinstance(cause, StartSpacingWait):
        return HeadStartsAt(cause.at, ended, charge_drop, freed, growth_drop)
    if isinstance(cause, NeedsMemory):
        return HeadStillHeld(decision, ("free memory",))
    if isinstance(cause, records.BuildSpaceHold):
        return HeadStillHeld(decision, ("build space",))
    if isinstance(cause, GpuSlotWait):
        return HeadStillHeld(decision, ("GPU test slot",))
    if isinstance(cause, records.RunLimitWait):
        return HeadStillHeld(decision, ("repository run limit",))
    if isinstance(cause, (MemoryPressure, PressureUnavailable)):
        return HeadStillHeld(decision, ("pressure",))
    return HeadStillHeld(decision, ("queue order",))


def smallest_head_release(explanation: QueueExplanation) -> HeadAfterEnd:
    """Fewest endings, then least charge, then running-row order, using admission's verdict."""
    current = head_after_steps_end(explanation, ())
    if not isinstance(current, HeadStillHeld):
        return current
    count = len(explanation.running)
    all_ended = head_after_steps_end(explanation, tuple(range(count)))
    if not isinstance(all_ended, HeadRelease):
        return all_ended
    head = explanation.head
    if not isinstance(head, HeadExplanation):
        return current
    # Use captured room for the bound. Rendered free checks can retain older evidence.
    # A branch that ends every admitted step can use the alone rule.
    free_gap = (head.waiter.need - explanation.room.signed_room
                if isinstance(explanation.room, MemoryRoom) else 0)
    charges = [row.charged for row in explanation.running]
    free_releases: list[int] = []
    for index in range(count):
        hypothetical = inputs_after_steps_end(explanation.decided_from, frozenset((index,)), explanation.policy)
        after_room = inputs_room(hypothetical, explanation.policy)
        free_releases.append(after_room.signed_room - explanation.room.signed_room
            if isinstance(after_room, MemoryRoom) and isinstance(explanation.room, MemoryRoom) else 0)
    builds = frozenset(index for index, row in enumerate(explanation.running)
                       if running_has_reservation(row.step))
    min_charge: list[list[int]] = []
    max_free: list[list[int]] = []
    for start in range(count + 1):
        charge_order = sorted(charges[start:])
        free_order = sorted(free_releases[start:], reverse=True)
        min_charge.append([sum(charge_order[:size]) for size in range(count - start + 1)])
        max_free.append([sum(free_order[:size]) for size in range(count - start + 1)])
    for size in range(1, count + 1):
        best: HeadRelease | HeadStillHeld = current
        def search(start: int, slots: int, selected: tuple[int, ...], charge: int, freed: int) -> None:
            nonlocal best
            if slots > count - start:
                return
            if isinstance(best, HeadRelease) and charge + min_charge[start][slots] >= best.charge_drop:
                return
            missing_builds = builds.difference(selected)
            can_empty = len(missing_builds) <= slots and all(index >= start for index in missing_builds)
            if not can_empty and freed + max_free[start][slots] < free_gap:
                return
            if slots == 0:
                result = head_after_steps_end(explanation, selected)
                if isinstance(result, HeadRelease):
                    best = result
                return
            for index in range(start, count - slots + 1):
                search(index + 1, slots - 1, (*selected, index), charge + charges[index], freed + free_releases[index])
        search(0, size, (), 0, 0)
        if isinstance(best, HeadRelease):
            return best
    return all_ended


def read_test_phase_charge_use(path: Path, reservation_id: str) -> TestPhaseChargeUse | NoTestPhaseChargeUse:
    """Read saved decision evidence; absence never becomes inferred use."""
    try:
        raw = cast(object, json.loads(path.with_suffix(".test-phase-charge.json").read_text()))
        if not isinstance(raw, dict):
            return NoTestPhaseChargeUse()
        evidence = parse_test_phase_charge_use(cast(dict[str, object], raw))
        need = read_test_phase_need(evidence["need"])
        if evidence["reservation_id"] == reservation_id and isinstance(need, TestPhaseNeed):
            return {**evidence, "need": test_phase_need_record(need)}
    except (OSError, ValueError, TypeError):
        pass
    return NoTestPhaseChargeUse()


class FinalizationIntents(Protocol):
    def save(self, row: Reservation, intent: FinalizationIntent) -> None: ...
    def published(self, row: Reservation) -> None: ...
    def clear(self, row: Reservation) -> None: ...


def finalize_reservation(path: Path, row: Reservation, outcome: FinalOutcome, now: datetime,
                         status: int | OutcomeNotRecorded = OUTCOME_NOT_RECORDED, *,
                         intents: FinalizationIntents,
                         end_kind: StepEnd | TokenReturn, sample: PeakReading | None = None,
                         legacy: bool = True) -> HistoryRecorded | NoHistoryRecorded:
    """Save the peak before removing evidence; the service owns reservation state."""
    sample_path = path.with_suffix(".sample")
    obsolete_paths = (path.with_suffix(".sample.pending"), path.with_suffix(".max"), path.with_suffix(".wave"))
    history_path = path.parent / "anon_peaks.jsonl"
    targets = [path, sample_path, *obsolete_paths, history_path, path.parent / "queue_times.jsonl"]
    if row["sidecar"]:
        sidecar = Path(row["sidecar"])
        targets.extend((progress.progress_path(sidecar, "json"), progress.progress_path(sidecar, "log"),
                        Path(str(sidecar) + ".cloud.json"), sidecar))
    require_shared_state_write(Path(__file__), "lint/memory_admit.py", *targets)
    if sample is None:
        sample = read_peak_sample(path, legacy=legacy, strict_io=True)
    recovering = "finalization" in row
    if not recovering:
        peak = sample.peak if isinstance(sample, PeakSample) else 0
        intent: FinalizationIntent = {
            "reservation_id": row.get("reservation_id") or uuid.uuid4().hex,
            "peak": peak,
            "scoped": row.get("scoped", bool(row["sidecar"] and Path(row["sidecar"]).is_file())),
            "outcome": ("completed" if isinstance(outcome, Completed) else "failed" if isinstance(outcome, Failed)
                        else "killed" if isinstance(outcome, Killed) else "owner_gone"),
            "ended_at": store.utc_iso(now.timestamp()),
            "end_kind": "token_return" if isinstance(end_kind, TokenReturn) else "step_end",
        }
        if "queue_waiter" in row:
            waiter = row["queue_waiter"]
            intent["queue_identity"] = queue_life_identity(waiter)
        if isinstance(status, int):
            intent["status"] = status
        if isinstance(sample, PeakSample) and isinstance(sample.phase, ObservedTestPhase):
            intent["test_phase_peak_bytes"] = sample.phase.peak_bytes
            intent["test_phase_started_at"] = sample.phase.started_at
        if "test_phase_need" in row:
            intent["test_phase_need"] = test_phase_need_record(read_test_phase_need(row["test_phase_need"]))
        charge_use = row.get("test_phase_charge_use", NoTestPhaseChargeUse())
        if isinstance(charge_use, dict):
            intent["test_phase_charge_use"] = charge_use
        if peak > 0 and intent["scoped"]:
            intent["history_start"] = store.read_last_whole_row_end(history_path)
        row["finalization"] = intent
        intents.save(row, intent)
    intent = row["finalization"]
    result: HistoryRecorded | NoHistoryRecorded = NoHistoryRecorded()
    if intent["peak"] > 0 and intent["scoped"]:
        # The store repairs an unfinished tail before the identity lookup.
        with store.locked_append(history_path) as handle:
            recorded = recovering and any(previous.get("reservation_id") == intent["reservation_id"]
                                          for previous in store.whole_rows(handle, intent.get("history_start", 0)))
            if not recorded:
                history: dict[str, object] = {
                    "host": store.host_name(), "repo": row["repo"], "step": row["step"],
                    "reservation_id": intent["reservation_id"],
                    "worktree": row["worktree"], "anon_peak_bytes": intent["peak"], "outcome": intent["outcome"], "need": row["need"],
                    "test_threads": row["test_threads"].threads if isinstance(row["test_threads"], RequestedTestWidth) else None,
                    "call_id": row["call_id"].call_id if isinstance(row["call_id"], CallRecord) else None,
                    "repo_identity": row.get("repo_identity"), "test_scope": row.get("test_scope", "full"),
                    "package": row.get("package", ""), "filters": row.get("filters", []),
                    "ended_at": intent["ended_at"],
                }
                if "status" in intent:
                    history["status"] = intent["status"]
                if "shape" in row:
                    history["shape"] = row["shape"]
                for name in ("test_phase_peak_bytes", "test_phase_started_at", "test_phase_need", "test_phase_charge_use"):
                    if name in intent:
                        history[name] = cast(Mapping[str, object], intent)[name]
                store.append_locked(handle, history)
        result = HistoryRecorded()
        intents.published(row)
    if "queue_identity" in intent:
        ended_at = step_estimator.epoch(intent["ended_at"])
        event: EndedEvent = {
            **lifecycle_event(intent["queue_identity"], "ended", intent["reservation_id"]),
            "reservation_id": intent["reservation_id"], "ended_at": ended_at, "outcome": intent["outcome"],
            "end_kind": TokenReturn() if intent.get("end_kind") == "token_return" else StepEnd(),
            "peak": PeakSampled(intent["peak"]) if intent["peak"] > 0 else NoPositiveSample(),
        }
        append_queue_time(path.parent, cast(dict[str, object], codec.snapshot_value(event)), ended_at)
    buildlog_sample = isinstance(sample, PeakSample) and bool(sample.buildlog_reservation)
    if not (buildlog_sample and (isinstance(status, int) or isinstance(end_kind, TokenReturn))):
        sample_path.unlink(missing_ok=True)
    for obsolete in obsolete_paths:
        obsolete.unlink(missing_ok=True)
    if row["sidecar"]:
        sidecar = Path(row["sidecar"])
        for source in (progress.progress_path(sidecar, "json"), progress.progress_path(sidecar, "log"),
                       Path(str(sidecar) + ".cloud.json"), sidecar):
            try:
                source.unlink(missing_ok=True)
            except PermissionError:
                pass
    intents.clear(row)
    return result


def main() -> None:
    try:
        if len(sys.argv) == 3 and sys.argv[1] == "tripwire":
            check_memory_reading(Path(sys.argv[2]))
        else:
            raise ValueError("admission actions use queue_place.py")
    except LiveMemoryReading as error:
        print(str(error), file=sys.stderr)
        sys.exit(2)


if __name__ == "__main__":
    main()


def step_project(repository_name: str, repo: str = "") -> str:
    """Use a recorded project name without showing an absolute repository path."""
    name = repository_name or repo
    return "" if Path(name).is_absolute() else name


def reservation_identity(row: Reservation) -> WaiterIdentity:
    """Keep recorded holder names when a legacy row has no queue waiter."""
    identity = RecordedQueueIdentities().identity(row["pid"],
        cast(dict[str, object], cast(object, row.get("queue_waiter", row))))
    return {**identity, "step": identity["step"] or row["step"],
            "folder": identity["folder"] or row["worktree"]}


def build_queue_inputs(ordered: list[tuple[Path, RankedWaiter]],
                       reservations: list[tuple[Reservation, StepMemory]],
                       readings: QueueSnapshotReadings,
                       now: float, priority: QueuePriority | NoQueuePriority = NO_QUEUE_PRIORITY,
                       unowned: tuple[UnownedSliceMemory, ...] = ()) -> QueueInputs:
    """Build evidence from the ordered rows and supplied readings."""
    if (not isinstance(readings.host, (HostMemory, ReadingUnavailable))
            or isinstance(readings.pressure, ReadingNotTaken)
            or isinstance(readings.spacing, ReadingNotTaken) or isinstance(readings.compilers, ReadingNotTaken)):
        raise ValueError("queue inputs require complete pass readings")
    running: list[RunningStep] = []
    rows: list[Reservation] = []
    for row, memory in reservations:
        if isinstance(memory, GoneMemory):
            continue
        identity = reservation_identity(row)
        running.append(RunningStep(identity["session_id"], identity["session_name"],
                                   identity["step"], identity["folder"], row["need"], memory,
                                   run=row.get("build_run", NoLiveBuildRun()), started_at=step_estimator.epoch(row["admitted_at"]),
                                   unit=identity.get("unit", ""), pid=row["pid"],
                                   project=step_project(row.get("queue_waiter", {}).get("repository_name", ""), row["repo"]),
                                   package=row["package"] if "package" in row else PackageNotRecorded(),
                                   job=row.get("job", GATE_JOB_NOT_RECORDED),
                                   ci_runner=row.get("queue_waiter", {}).get("ci_runner", ""),
                                   route=(records.waiter_route(row["queue_waiter"]) if "queue_waiter" in row
                                          else ANY_ELIGIBLE_TARGET),
                                   what=row.get("queue_waiter", {}).get("what", "")))
        rows.append(row)
    running.extend(RunningStep("", "sccache.service", "compile", "builds.slice", 0, value,
                   pid=value.pid if isinstance(value, CompilerServiceMemory) else PidNotRecorded())
                   for value in readings.compilers)
    for value in unowned:
        activity = value.activity
        state = records.recorded_service_state(value)
        if not isinstance(state, NotServiceSlice):
            running.append(RunningStep("", value.owner, "service", value.cgroup, 0, value,
                pid=value.pid,
                started_at=state.started_at if isinstance(state, (RunningServiceJob, WaitingServiceJob, UnmatchedServiceJob)) else 0.0))
            continue
        running.append(RunningStep(
            activity.session_id if isinstance(activity, ScopeProcesses) else "",
            activity.session_name if isinstance(activity, ScopeProcesses) else value.owner,
            "between steps" if isinstance(activity, ScopeProcesses) and isinstance(activity.run, LiveBuildRun) else "unowned",
            activity.folder if isinstance(activity, ScopeProcesses) else value.cgroup, 0, value,
            pid=value.pid,
            run=activity.run if isinstance(activity, ScopeProcesses) else NoLiveBuildRun(),
            started_at=activity.started_at if isinstance(activity, ScopeProcesses) else 0.0))
    return QueueInputs(ordered, tuple(running), tuple(rows), readings.host, readings.pressure,
                       readings.spacing, now, priority, order_captured=True)


def inputs_after_reservations_end(inputs: QueueInputs, live_reservations: set[str]) -> QueueInputs:
    """Remove ended reservations by identity without reading memory or configuration."""
    paired = {row.get("reservation_id", ""): step for row, step in zip(
        inputs.reservations, (step for step in inputs.running if running_has_reservation(step)), strict=True)}
    kept_steps = {id(step) for reservation, step in paired.items() if reservation in live_reservations}
    return replace(inputs,
        reservations=tuple(row for row in inputs.reservations if row.get("reservation_id") in live_reservations),
        running=tuple(step for step in inputs.running if not running_has_reservation(step) or id(step) in kept_steps))


def user_manager_cgroup() -> Path:
    return Path(os.environ.get("BUILDLOG_USER_CGROUP",
        f"/sys/fs/cgroup/user.slice/user-{os.getuid()}.slice/user@{os.getuid()}.service"))


def builds_slice_cgroup() -> Path:
    return Path(os.environ.get("BUILDLOG_BUILDS_CGROUP", str(user_manager_cgroup() / "builds.slice")))


def detached_tool_memory(memory: StepMemory, builds: Path) -> bool:
    """Identify an unowned tool scope below the detached builds slice."""
    if (not isinstance(memory, UnownedSliceMemory) or not memory.cgroup or memory.diagnostic
            or not isinstance(records.recorded_service_state(memory), NotServiceSlice)):
        return False
    path = Path(memory.cgroup)
    return path.is_relative_to(builds / "builds-detached.slice") or any(
        parent.name == "builds-detached.slice" and parent.parent.name == "builds.slice" for parent in path.parents)


def queue_resident_bytes(memory: StepMemory, builds: Path) -> int:
    """Count resident bytes in the queue. The host tool budget already counts detached tools."""
    return memory.bytes if isinstance(memory, MeasuredMemory) and not detached_tool_memory(memory, builds) else 0


def desktop_guarantee() -> int | ReadingUnavailable:
    """Read the memory the desktop session keeps protected (session.slice memory.min)."""
    path = user_manager_cgroup() / "session.slice" / "memory.min"
    try:
        check_memory_reading(path)
        amount = int(path.read_text())
    except (OSError, UnicodeError, ValueError) as error:
        return ReadingUnavailable(f"{path}: desktop guarantee unavailable: {error}")
    return amount if amount >= 0 else ReadingUnavailable(f"{path}: negative desktop guarantee")


def agents_memory() -> MeasuredMemory | ReadingUnavailable:
    """Read the agents' working set and swap (app.slice/app-agents.slice)."""
    directory = user_manager_cgroup() / "app.slice" / "app-agents.slice"
    try:
        return slice_working_set(directory)
    except (OSError, UnicodeError, ValueError) as error:
        return ReadingUnavailable(f"{directory}: agents' memory unavailable: {error}")


def desktop_memory() -> MeasuredMemory | ReadingUnavailable:
    """Read the desktop session's working set and swap (session.slice)."""
    directory = user_manager_cgroup() / "session.slice"
    try:
        return slice_working_set(directory)
    except (OSError, UnicodeError, ValueError) as error:
        return ReadingUnavailable(f"{directory}: desktop memory unavailable: {error}")


def slice_swap_current(directory: Path) -> int:
    """Read one required slice swap counter."""
    path = directory / "memory.swap.current"
    check_memory_reading(path)
    amount = int(path.read_text())
    if amount < 0:
        raise ValueError(f"{path}: negative swap bytes")
    return amount


@dataclass(frozen=True)
class InactiveSlice:
    """systemd names no cgroup for a slice that holds no process."""


def read_build_and_ci_swap() -> int | ReadingUnavailable:
    """Read the build and CI slice swap that is not agent demand; an absent slice holds none."""
    try:
        name = conf.read("build_admission").text("ci_memory_slice")
        ci = systemd_slice_group(name) if name else InactiveSlice()
        if isinstance(ci, ReadingUnavailable):
            return ci
        groups = [builds_slice_cgroup()] if isinstance(ci, InactiveSlice) else [builds_slice_cgroup(), ci]
        return sum(slice_swap_current(group) for group in groups if group.is_dir())
    except (OSError, UnicodeError, ValueError, conf.Unusable) as error:
        return ReadingUnavailable(f"swap demand unavailable: {error}")


def systemd_slice_group(name: str) -> Path | InactiveSlice | ReadingUnavailable:
    private = os.environ.get("BUILDLOG_CI_CGROUP", "")
    if private:
        return Path(private)
    try:
        reply = subprocess.run(["systemctl", "show", "--property=ControlGroup", "--value", name],
                               capture_output=True, text=True, check=True, timeout=5)
        group = reply.stdout.strip()
        if not group:
            return InactiveSlice()
        if not group.startswith("/") or group == "/" or ".." in Path(group).parts:
            raise ValueError("systemd returns no slice cgroup")
        return Path("/sys/fs/cgroup") / group.lstrip("/")
    except (OSError, ValueError, subprocess.SubprocessError) as error:
        return ReadingUnavailable(f"{name}: cannot read ControlGroup: {error}")


def ci_slice_cgroup(name: str) -> Path | ReadingUnavailable:
    group = systemd_slice_group(name)
    if isinstance(group, InactiveSlice):
        return ReadingUnavailable(f"{name}: cannot read ControlGroup: systemd returns no slice cgroup")
    return group

def slice_working_set(directory: Path) -> MeasuredMemory:
    """Read the working set, anonymous plus shared memory, and swap separately."""
    current = directory / "memory.current"
    check_memory_reading(current)
    amount = int(current.read_text())
    stat = directory / "memory.stat"
    check_memory_reading(stat)
    contents = stat.read_text()
    try:
        fields = dict(line.split() for line in contents.splitlines())
        inactive_file = int(fields["inactive_file"])
    except (KeyError, ValueError) as error:
        raise ValueError(f"{stat}: expected inactive_file bytes") from error
    swap = directory / "memory.swap.current"
    check_memory_reading(swap)
    swapped = slice_swap_current(directory) if swap.exists() else 0
    try:
        anon = int(fields["anon"])
        shmem = int(fields["shmem"])
        if anon < 0 or shmem < 0:
            raise ValueError("negative anon or shmem")
        use: AnonymousRunUse | RunUseUnavailable = AnonymousRunUse(anon + shmem)
    except (KeyError, ValueError):
        use = RunUseUnavailable(f"{stat}: swap-backed memory unavailable")
    return MeasuredMemory(max(0, amount - inactive_file), swap_bytes=swapped, anonymous=use)


def owned_scope_roots(scopes: Iterable[Path], parent: Path) -> set[Path]:
    """Select owned scopes inside a slice without counting nested scopes twice."""
    inside = {scope for scope in scopes if scope == parent or parent in scope.parents}
    return {scope for scope in inside if inside.isdisjoint(scope.parents)}


def service_job_state(workers: Iterable[int], processes: dict[int, ProcessIdentity],
                      reserved_pids: set[int], waiters: Sequence[Waiter], started_at: float = 0.0) -> ServiceJobState:
    """Match worker process trees to admitted and waiting step identities."""
    trees = [process_tree({pid: processes[pid].start}, processes) for pid in workers if pid in processes]
    if not trees:
        return IdleService()
    if any(tree.intersection(reserved_pids) for tree in trees):
        return RunningServiceJob(started_at)
    waiting_pids = process_tree({row["pid"]: row["start_time"] for row in waiters}, processes)
    if any(tree.intersection(waiting_pids) for tree in trees):
        return WaitingServiceJob(started_at)
    return UnmatchedServiceJob(started_at)


def unowned_slice_memory(rows: list[Reservation], processes: dict[int, ProcessIdentity], proc: Path,
                         *, membership: ScopeMembershipPass, activity_reader: ScopeActivityReader | None = None,
                         ci_memory_slice: str = "", waiters: Sequence[Waiter] = ()) -> tuple[UnownedSliceMemory, ...]:
    """Count child scopes that no reservation owns, without duplicate process charges."""
    directory = builds_slice_cgroup()
    owned: set[Path] = set()
    tree_pids: set[int] = set()
    for row in rows:
        try:
            scope = Path(row["sidecar"]).read_text().strip() if row["sidecar"] else ""
        except OSError:
            scope = ""
        if scope:
            owned.add(Path(scope))
        else:
            tree_pids.update(process_tree({row["pid"]: row["start_time"]}, processes))
    result: list[UnownedSliceMemory] = []
    activity_reader = activity_reader or ScopeActivityReader(processes, proc)
    try:
        children = list(directory.iterdir())
    except OSError:
        children = []
    ci_group = ci_slice_cgroup(ci_memory_slice) if ci_memory_slice else ReadingUnavailable("CI slice not configured")
    ci_groups = (ci_group,) if isinstance(ci_group, Path) else ()
    if ci_memory_slice and isinstance(ci_group, ReadingUnavailable):
        result.append(UnownedSliceMemory(0, pid=PidNotRecorded(), owner=ci_memory_slice, diagnostic=ci_group.reason))
    children.extend(group for group in ci_groups if group not in children)
    for child in children:
        required = child in ci_groups
        # The Builds feed reads detached tool use from the host tool budget.
        if not required and (child in owned or child.name in ("builds-detached.slice", "sccache.service")
                             or not child.is_dir()):
            continue
        try:
            working_set = slice_working_set(child)
            amount = working_set.bytes
            swapped = working_set.swap_bytes
            members = membership.read(child)
            scoped = [scope_memory(scope, membership)
                      for scope in owned_scope_roots(owned, child)] if required else []
            scoped_pids = {pid for memory in scoped if isinstance(memory.anonymous_source, ScopeSource)
                           for pid in memory.anonymous_source.members}
            duplicate = process_memory((tree_pids & members) - scoped_pids, proc)
            duplicate_use = (duplicate.anonymous.bytes if required
                and isinstance(duplicate.anonymous, AnonymousRunUse) else duplicate.bytes)
            duplicate_use += sum(memory.anonymous.bytes for memory in scoped
                                 if isinstance(memory.anonymous, AnonymousRunUse))
            amount = max(0, amount - duplicate_use)
            anonymous = swap_backed_use_less(working_set.anonymous,
                                             (duplicate.anonymous, *(memory.anonymous for memory in scoped)))
            swapped = max(0, swapped - duplicate.swap_bytes - sum(memory.swap_bytes for memory in scoped))
            promise: MemoryPromise = NoPromise()
            activity = activity_reader.scope(set(members), child.name)
            row_pid: int | PidNotRecorded = (activity.members[0].pid
                if isinstance(activity, ScopeProcesses) and activity.members else PidNotRecorded())
            job_state: RunningServiceJob | IdleService | NotServiceSlice = NotServiceSlice()
            current_state: ServiceJobState = NotServiceSlice()
            if required:
                job_state = IdleService()
                current_state = IdleService()
                programs = member_programs(members.intersection(processes), proc)
                workers = [pid for pid, program in programs.items() if program == "Runner.Worker"]
                listeners = [pid for pid, program in programs.items() if program == "Runner.Listener"]
                candidates = workers or listeners
                if candidates:
                    oldest = min(candidates, key=lambda pid: (int(processes[pid].start), pid))
                    row_pid = oldest
                    current_state = service_job_state(workers, processes, tree_pids | scoped_pids, waiters,
                                                      activity_reader.started_at(oldest))
                    unregistered = [pid for pid in workers
                        if not process_tree({pid: processes[pid].start}, processes).intersection(tree_pids | scoped_pids)]
                    if unregistered:
                        first = min(unregistered, key=lambda pid: (int(processes[pid].start), pid))
                        job_state = RunningServiceJob(activity_reader.started_at(first))
            if required or amount or members:
                result.append(UnownedSliceMemory(amount, promise=promise,
                                                 swap_bytes=swapped, anonymous=anonymous,
                                                 cgroup=str(child), owner=child.name,
                                                 activity=activity, pid=row_pid,
                                                 job_state=job_state, service_job_state=current_state))
        except (OSError, ValueError) as error:
            if required:
                result.append(UnownedSliceMemory(0, pid=PidNotRecorded(), cgroup=str(child),
                                                 owner=ci_memory_slice, diagnostic=str(error)))
            continue
    return tuple(result)


def sampling_context(row: Reservation) -> dict[str, object]:
    """Copy the grant context for the build-log sampler."""
    return {"reservation_id": row.get("reservation_id", ""), "need": row["need"],
            "repo_identity": row.get("repo_identity", ""), "package": row.get("package", ""),
            "filters": row.get("filters", []), "test_scope": row.get("test_scope", "full"),
            "test_threads": codec.snapshot_value(row["test_threads"]),
            "call_id": codec.snapshot_value(row["call_id"]),
            "test_phase_need": test_phase_need_record(read_test_phase_need(row.get("test_phase_need"))),
            "test_phase_charge_use": codec.snapshot_value(row.get("test_phase_charge_use", NoTestPhaseChargeUse()))}


class QueueServiceReader(Protocol):
    def view(self) -> QueueRead: ...


def queue_read() -> QueueRead:
    client = cast(QueueServiceReader, cast(object, importlib.import_module("scripts.build_queue.admission_client")))
    return client.view()
