#!/usr/bin/env python3
"""Build and render a unit run's plan-phase table from durable events."""

from __future__ import annotations

try:
    with open(__file__[:__file__.rfind("/") + 1] + "../lib/package_root.py") as _package_root: exec(_package_root.read(), {"__file__": _package_root.name})
except FileNotFoundError:
    pass

from scripts.production.development_roles import base_kind, is_test_kind, staff_kind
from scripts.direct import pass_record as pass_recorder

import argparse
import fcntl
import json
import os
import statistics
import subprocess
import sys
import tempfile
from collections.abc import Generator
from contextlib import contextmanager, suppress
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import TYPE_CHECKING, NamedTuple, cast
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError


from scripts.direct import plan_history, recorder_state
from scripts.lib import unit_runs
from scripts.lib.user_zone import user_zone
from scripts.production import session_staff, staff, unit_config, unit_names
from scripts.production.production_doc import Refusal
from scripts.agents import remote

if TYPE_CHECKING:
    from scripts.message.session_records import SessionRecord

# The finding_opened event schema uses these severities. Importing findings to
# read its SEVERITIES also validates command-only convergence configuration.
FINDING_SEVERITIES = ("blocker", "minor", "nit")


class Production(NamedTuple):
    doc: Path
    name: str
    zone: ZoneInfo


def read_production(path: Path, *, resolver: session_staff.RowResolver | None = None) -> Production:
    from scripts.production import unit_lookup
    from scripts.production.production_doc import EnrolledPaths, ProductionPathsError, resolve_production_paths

    resolver = resolver if resolver is not None else session_staff.RowResolver(staff.snapshot())
    try:
        owner = unit_lookup.doc_owner(path.expanduser(), resolver.record)
    except staff.StaffUnreadable as error:
        raise Refusal(f"cannot read production doc: {error}") from error
    doc = resolver.production_doc(owner)
    if not isinstance(doc, session_staff.ProductionDoc):
        raise Refusal(f"cannot read production doc: {path}: {owner.name}: {doc.reason}")
    branch = resolver.merge_branch(owner)
    if isinstance(branch, session_staff.BranchUnreadable):
        raise Refusal(f"{doc.path}: {branch.reason}")
    try:
        enrolled = doc.machine == remote.local_machine() and isinstance(resolve_production_paths(doc.path), EnrolledPaths)
    except ProductionPathsError as error:
        raise Refusal(str(error)) from error
    if not enrolled:
        binding = session_staff.showrunner_log_binding(doc.path, owner.showrunner_log)
        if doc.machine == remote.local_machine():
            _ = session_staff.showrunner_log(doc.path, binding, session_staff.showrunner_folder(doc.path))
    return Production(doc.path, owner.name, user_zone())


class ProjectedEta(NamedTuple):
    """A progress report's projected finish and uncertainty band."""

    time: datetime
    earliest: datetime
    latest: datetime
    as_of: datetime


class EtaRange(NamedTuple):
    """The earliest and latest targets stated with an ETA."""

    earliest: datetime
    latest: datetime


class NoEtaRange(NamedTuple):
    """A stated ETA was an exact target without a range."""


class StatedEta(NamedTuple):
    """A running phase's stated schedule, advanced to now when overdue.

    The original promises remain in the phase's ETA trail.
    """

    time: datetime
    range: EtaRange | NoEtaRange
    stated_at: datetime
    basis: str


class EtaUnavailable(NamedTuple):
    """No current stated or projected finish can be shown."""


class ReportedPhaseProgress(NamedTuple):
    """The last progress report written for a running phase."""

    percent: int


class PhaseProgressNotReported(NamedTuple):
    """A running phase has no valid progress report."""


class FirstStatedEtaTarget(NamedTuple):
    """The target promised by a phase instance's first stated ETA."""

    time: datetime
    repair_rounds: int


class EtaNeverStated(NamedTuple):
    """A phase instance has never had a stated ETA."""


class CompletedPhaseTiming(NamedTuple):
    """Recorded timing for the completed instance family of a done phase."""

    start: datetime
    finish: datetime
    seconds: int


class PhaseTimingNotRecorded(NamedTuple):
    """A done plan phase has no completed instance on record."""


class PredictedPhaseTiming(NamedTuple):
    """Projected timing for a future plan phase."""

    start: datetime
    finish: datetime


class PhaseTimingNotPredicted(NamedTuple):
    """A future plan phase cannot yet be projected."""


class PhaseNotFinished(NamedTuple):
    """This phase has no recorded completion time."""


class FinishDeltaUnavailable(NamedTuple):
    """A finish cannot be compared with a stated ETA."""


@dataclass(frozen=True, kw_only=True)
class PhaseHistory:
    """Promises and work recorded across a plan phase's instances."""

    first_eta: datetime | EtaNeverStated = EtaNeverStated()
    moves: int = 0
    eta_trail: list[tuple[datetime, datetime]] = field(default_factory=list)
    finished_at: datetime | PhaseNotFinished = PhaseNotFinished()
    delta_minutes: float | FinishDeltaUnavailable = FinishDeltaUnavailable()
    fix_done: int = 0
    fix_open_passes: int = 0
    findings: dict[str, int] = field(default_factory=lambda: dict.fromkeys(FINDING_SEVERITIES, 0))

    @property
    def fix_running(self) -> int:
        """Whether any fix pass is still open."""
        return int(self.fix_open_passes > 0)

    @property
    def fix_rounds(self) -> int:
        """All fix passes started, including parallel open passes."""
        return self.fix_done + self.fix_open_passes


@dataclass(frozen=True)
class DonePhase(PhaseHistory):
    """A plan phase marked done in the current plan."""

    phase: str
    title: str
    times: CompletedPhaseTiming | PhaseTimingNotRecorded


@dataclass(frozen=True)
class OpenPhase(PhaseHistory):
    """A phase started but not finished in the newest run's events.

    This says nothing about whether the unit's session is still alive.
    """

    phase: str
    title: str
    started: datetime
    progress: ReportedPhaseProgress | PhaseProgressNotReported
    eta: StatedEta | ProjectedEta | EtaUnavailable
    first_stated: FirstStatedEtaTarget | EtaNeverStated
    instance_id: str
    schedule_end: datetime | EtaUnavailable = EtaUnavailable()


@dataclass(frozen=True)
class TodoPhase(PhaseHistory):
    """An unfinished plan phase that is not currently running."""

    phase: str
    title: str
    times: PredictedPhaseTiming | PhaseTimingNotPredicted


class NoOpenPhase(NamedTuple):
    """The newest recorded run has no unfinished phase instance."""


class FinishedAt(NamedTuple):
    """The plan's recorded completion time."""

    at: datetime


class PredictedFinish(NamedTuple):
    """The plan's projected completion time."""

    at: datetime


class UnknownFinish(NamedTuple):
    """The plan's completion time cannot yet be determined."""


class PhaseRecord(NamedTuple):
    """The complete read-only phase view for one worker session."""

    plan: Path
    updated: datetime
    current: OpenPhase | NoOpenPhase
    phases: list[DonePhase | OpenPhase | TodoPhase]
    plan_finish: FinishedAt | PredictedFinish | UnknownFinish


class InstanceFinished(NamedTuple):
    """The finish event written for one phase instance."""

    at: datetime
    status: str
    seconds: int
    written_at: int


class PhaseInstanceWithoutFinish(NamedTuple):
    """No finish event was written for this phase instance."""


class PhaseInstance(NamedTuple):
    """One recorded attempt at a phase, independent of its current plan id."""

    instance_id: str
    phase: str
    title: str
    start: datetime
    finish: InstanceFinished | PhaseInstanceWithoutFinish


class OpenPhaseInstance(NamedTuple):
    """The unfinished event-backed instance carried through the builder."""

    phase: PhaseInstance
    progress: ReportedPhaseProgress | PhaseProgressNotReported
    eta: StatedEta | ProjectedEta | EtaUnavailable
    first_stated: FirstStatedEtaTarget | EtaNeverStated


class ProgressReportTimeNotRecorded(NamedTuple):
    """A progress event has no usable report time."""


class ProgressElapsedTimeNotRecorded(NamedTuple):
    """A progress event has no recorded elapsed duration."""


class LastPhaseProgressEvent(NamedTuple):
    """The latest valid progress event for one phase instance."""

    percent: int
    reported_at: datetime | ProgressReportTimeNotRecorded
    elapsed: int | ProgressElapsedTimeNotRecorded
    spread: float


class PhaseProgressEventNotRecorded(NamedTuple):
    """A phase instance has no valid progress event."""


class LatestStatedEtaEvent(NamedTuple):
    """The latest stated ETA and the first target for one phase instance."""

    eta: StatedEta
    first: FirstStatedEtaTarget


class NoStatedEtaEvent(NamedTuple):
    """A phase instance has no valid stated ETA event."""


class TypicalDuration(NamedTuple):
    """The duration used to project unfinished phases."""

    seconds: int


class UnknownDuration(NamedTuple):
    """History cannot yet supply a typical phase duration."""


class PlanPhasePosition(NamedTuple):
    """The active phase's row in the current plan."""

    offset: int


class OutsidePlan(NamedTuple):
    """The active phase has no heading in the current plan."""


class ProductionReference(NamedTuple):
    """The production and unit named by a worker plan."""

    name: str
    unit: str
    document: str


class ProductionUnitPlan(NamedTuple):
    """A live production unit and the plan inside its own worktree."""

    unit: str
    plan: Path


class PlanOutsideProduction(NamedTuple):
    """The plan does not belong to a production."""


class NoteOwnership(NamedTuple):
    """The identity keys on a generated phase note."""

    production: str
    unit: str


class NoteWithoutPhaseTableOwnership(NamedTuple):
    """A note cannot be identified as this script's output."""


class MostRecentOwnedPhaseNote(NamedTuple):
    """The newest generated note found for one production unit."""

    path: Path


class NoOwnedPhaseNote(NamedTuple):
    """The vault has no generated note for one production unit."""


class NoState(Exception):
    """The requested worker session has no readable progress state."""


class NoPlan(Exception):
    """The requested worker session does not identify a readable plan."""


class RemovedPlan(NoPlan):
    """The run names a plan file that no longer exists, as after its as-built."""

    def __init__(self, plan_path: Path) -> None:
        super().__init__(f"Unable to read plan {plan_path}")
        self.plan_path: Path = plan_path


def _object_dict(value: object) -> dict[str, object] | None:
    if not isinstance(value, dict):
        return None
    return cast(dict[str, object], value)


def _text(value: object, default: str = "") -> str:
    return value if isinstance(value, str) else default


def _state(session_dir: Path) -> dict[str, object]:
    state_path = session_dir / plan_history.STATE_FILENAME
    try:
        return recorder_state.read_state(state_path)
    except (OSError, UnicodeError) as error:
        raise NoState(f"No progress state in {session_dir}") from error
    except ValueError as error:
        raise NoState(f"Invalid progress state in {session_dir}") from error


def _epoch(value: object) -> float | None:
    if isinstance(value, bool) or not isinstance(value, int | float):
        return None
    return float(value)


def _moment(value: object) -> datetime | None:
    epoch = _epoch(value)
    return None if epoch is None else datetime.fromtimestamp(epoch, UTC)


def _duration(value: object) -> int | None:
    if isinstance(value, bool) or not isinstance(value, int | float):
        return None
    return max(0, int(value))


def _phase_instances(
    runs: list[list[dict[str, object]]],
) -> list[PhaseInstance]:
    instances: dict[str, PhaseInstance] = {}
    written_at = 0
    for events in runs:
        for event in events:
            written_at += 1
            instance_id = _text(event.get("phase_instance_id"))
            if not instance_id:
                continue
            event_type = _text(event.get("event_type"))
            existing = instances.get(instance_id)
            started = _moment(event.get("phase_started_at"))
            if started is None and event_type == "phase_started":
                started = _moment(event.get("timestamp_epoch"))
            if existing is None:
                if event_type != "phase_started" or started is None:
                    continue
                instance = PhaseInstance(
                    instance_id=instance_id,
                    phase=_text(event.get("phase_id")),
                    title=_text(event.get("phase_title")),
                    start=started,
                    finish=PhaseInstanceWithoutFinish(),
                )
            else:
                instance = PhaseInstance(
                    instance_id=instance_id,
                    phase=existing.phase or _text(event.get("phase_id")),
                    title=existing.title or _text(event.get("phase_title")),
                    start=existing.start,
                    finish=existing.finish,
                )
            if event_type == "phase_finished":
                finished = _moment(event.get("timestamp_epoch"))
                seconds = _duration(event.get("phase_elapsed_seconds"))
                if finished is not None and seconds is not None:
                    instance = instance._replace(
                        finish=InstanceFinished(
                            at=finished,
                            status=_text(event.get("status")),
                            seconds=seconds,
                            written_at=written_at,
                        )
                    )
            instances[instance_id] = instance
    return list(instances.values())


def _open_instances(
    runs: list[list[dict[str, object]]], open_instance_ids: set[str],
) -> list[OpenPhaseInstance]:
    """Read the events for open phase instances."""
    if not runs:
        return []
    events = runs[-1]
    started: list[PhaseInstance] = []
    closed: set[str] = set()
    for event in events:
        event_type = _text(event.get("event_type"))
        instance_id = _text(event.get("phase_instance_id"))
        if instance_id not in open_instance_ids:
            continue
        if event_type == "phase_finished":
            closed.add(instance_id)
            continue
        if event_type != "phase_started":
            continue
        start = _moment(event.get("phase_started_at")) or _moment(
            event.get("timestamp_epoch")
        )
        if start is None:
            continue
        started.append(
            PhaseInstance(
                instance_id=instance_id,
                phase=_text(event.get("phase_id")),
                title=_text(event.get("phase_title")),
                start=start,
                finish=PhaseInstanceWithoutFinish(),
            )
        )
    return [_open_instance(runs, instance) for instance in started if instance.instance_id not in closed]


def _open_instance(
    runs: list[list[dict[str, object]]], instance: PhaseInstance
) -> OpenPhaseInstance:
    """Read progress and promises for one unfinished phase instance."""
    progress_event = _last_progress(runs, instance.instance_id)
    stated_event = _latest_stated_eta(runs, instance)
    projection = _reported_eta(progress_event, instance.start)
    if isinstance(stated_event, LatestStatedEtaEvent):
        first_stated: FirstStatedEtaTarget | EtaNeverStated = (
            stated_event.first
        )
        eta: StatedEta | ProjectedEta | EtaUnavailable
        eta = stated_event.eta
        now = datetime.fromtimestamp(pass_recorder.now_epoch(), UTC)
        if eta.time < now:
            delay = now - eta.time
            eta_range = eta.range
            if isinstance(eta_range, EtaRange):
                eta_range = EtaRange(
                    earliest=eta_range.earliest + delay,
                    latest=eta_range.latest + delay,
                )
            eta = eta._replace(time=now, range=eta_range)
    else:
        first_stated = EtaNeverStated()
        eta = projection
    return OpenPhaseInstance(
        phase=instance,
        progress=_reported_progress(progress_event),
        eta=eta,
        first_stated=first_stated,
    )


def _normalized_title(title: str) -> str:
    return " ".join(title.replace("`", "").casefold().split())


def _instances_by_phase(
    phases: list[plan_history.PlanPhase],
    instances: list[PhaseInstance],
) -> list[list[PhaseInstance]]:
    by_title: dict[str, list[int]] = {}
    by_id = {phase["id"]: index for index, phase in enumerate(phases)}
    for index, phase in enumerate(phases):
        by_title.setdefault(_normalized_title(phase["title"]), []).append(index)
    assigned: list[list[PhaseInstance]] = [[] for _ in phases]
    for instance in instances:
        title_matches = by_title.get(_normalized_title(instance.title), [])
        if len(title_matches) == 1:
            index = title_matches[0]
        else:
            index = by_id.get(instance.phase, -1)
        if index >= 0:
            assigned[index].append(instance)
    return assigned


def _gap_samples(runs: list[list[dict[str, object]]]) -> list[int]:
    samples: list[int] = []
    for events in runs:
        pending_finishes: list[float] = []
        for event in events:
            at = _epoch(event.get("timestamp_epoch"))
            # A phase recorded after the fact is written out of time order, so
            # the gap before it measures nothing.
            if at is None or event.get("backfilled") is True:
                continue
            event_type = _text(event.get("event_type"))
            if (
                event_type == "phase_finished"
                and _text(event.get("status")) == "completed"
            ):
                pending_finishes.append(at)
            elif event_type == "phase_started" and pending_finishes:
                samples.extend(max(0, int(at - finish)) for finish in pending_finishes)
                pending_finishes.clear()
    return samples


def _last_progress(
    runs: list[list[dict[str, object]]], instance_id: str
) -> LastPhaseProgressEvent | PhaseProgressEventNotRecorded:
    last_event: dict[str, object] | None = None
    for events in runs:
        for event in events:
            if (
                _text(event.get("event_type")) == "progress_reported"
                and _text(event.get("phase_instance_id")) == instance_id
            ):
                last_event = event
    if last_event is None:
        return PhaseProgressEventNotRecorded()
    percent_value = last_event.get("phase_percent")
    if isinstance(percent_value, bool) or not isinstance(percent_value, int):
        return PhaseProgressEventNotRecorded()
    reported_at = _moment(last_event.get("timestamp_epoch"))
    elapsed = _duration(last_event.get("phase_elapsed_seconds"))
    calibration = _object_dict(last_event.get("phase_calibration"))
    if calibration is None:
        calibration = _object_dict(last_event.get("calibration"))
    return LastPhaseProgressEvent(
        percent=percent_value,
        reported_at=(
            reported_at
            if reported_at is not None
            else ProgressReportTimeNotRecorded()
        ),
        elapsed=(
            elapsed if elapsed is not None else ProgressElapsedTimeNotRecorded()
        ),
        spread=plan_history.percent_spread(calibration),
    )


def _reported_progress(
    report: LastPhaseProgressEvent | PhaseProgressEventNotRecorded,
) -> ReportedPhaseProgress | PhaseProgressNotReported:
    if isinstance(report, PhaseProgressEventNotRecorded):
        return PhaseProgressNotReported()
    return ReportedPhaseProgress(percent=report.percent)


def _reported_eta(
    report: LastPhaseProgressEvent | PhaseProgressEventNotRecorded,
    started: datetime,
) -> ProjectedEta | EtaUnavailable:
    if isinstance(report, PhaseProgressEventNotRecorded) or isinstance(
        report.reported_at, ProgressReportTimeNotRecorded
    ):
        return EtaUnavailable()
    as_of = report.reported_at
    elapsed = report.elapsed
    if isinstance(elapsed, ProgressElapsedTimeNotRecorded):
        elapsed_seconds = max(0, int((as_of - started).total_seconds()))
    else:
        elapsed_seconds = elapsed
    band = plan_history.eta_band_seconds(
        report.percent,
        elapsed_seconds,
        report.spread,
    )
    if isinstance(band, plan_history.EtaProjectionUnavailable):
        return EtaUnavailable()
    return ProjectedEta(
        time=as_of + timedelta(seconds=band.remaining),
        earliest=as_of + timedelta(seconds=band.earliest),
        latest=as_of + timedelta(seconds=band.latest),
        as_of=as_of,
    )


def _repair_rounds_started_after(
    runs: list[list[dict[str, object]]],
    instance_id: str,
    stated_at: datetime,
) -> int:
    starts: dict[int, datetime] = {}
    for events in runs:
        for event in events:
            fix_pass = event.get("fix_pass")
            if (
                _text(event.get("event_type")) != "pass_started"
                or _text(event.get("phase_instance_id")) != instance_id
                or isinstance(fix_pass, bool)
                or not isinstance(fix_pass, int)
                or fix_pass < 1
            ):
                continue
            started = _moment(event.get("timestamp_epoch"))
            if started is not None and (fix_pass not in starts or started < starts[fix_pass]):
                starts[fix_pass] = started
    return sum(started > stated_at for started in starts.values())


def _instance_eta_events(
    runs: list[list[dict[str, object]]], instance: PhaseInstance
) -> list[dict[str, object]]:
    """Keep promises before and during an instance, within its run."""
    for events in runs:
        start = next(
            (
                index
                for index, event in enumerate(events)
                if _text(event.get("event_type")) == "phase_started"
                and _text(event.get("phase_instance_id")) == instance.instance_id
            ),
            -1,
        )
        last = len(events)
        if start < 0:
            # Run records also retain completions whose start event is absent.
            start = next(
                (index for index, event in enumerate(events)
                 if _text(event.get("event_type")) == "phase_finished"
                 and _text(event.get("phase_instance_id")) == instance.instance_id),
                -1,
            )
            if start < 0:
                continue
            last = start + 1
        first = 0
        for index, event in enumerate(events[:start]):
            if (
                _text(event.get("phase_id")) == instance.phase
                and _text(event.get("event_type")) in ("phase_started", "phase_finished")
            ):
                first = index + 1
        for index in range(start + 1, last):
            event = events[index]
            if (
                (_text(event.get("event_type")) == "phase_started"
                 and _text(event.get("phase_id")) == instance.phase)
                or (_text(event.get("event_type")) == "phase_finished"
                    and _text(event.get("phase_instance_id")) == instance.instance_id)
            ):
                last = index
                break
        return [
            event
            for event in events[first:last]
            if _text(event.get("event_type")) == "eta_stated"
            and _text(event.get("eta_phase_id", event.get("phase_id"))) == instance.phase
        ]
    return []


def _latest_stated_eta(
    runs: list[list[dict[str, object]]], instance: PhaseInstance
) -> LatestStatedEtaEvent | NoStatedEtaEvent:
    first: FirstStatedEtaTarget | EtaNeverStated = EtaNeverStated()
    latest: StatedEta | NoStatedEtaEvent = NoStatedEtaEvent()
    for event in _instance_eta_events(runs, instance):
        time = _moment(event.get("eta_at"))
        stated_at = _moment(event.get("timestamp_epoch"))
        if time is None or stated_at is None:
            continue
        earliest = _moment(event.get("eta_earliest_at"))
        latest_range = _moment(event.get("eta_latest_at"))
        eta_range: EtaRange | NoEtaRange
        if earliest is not None and latest_range is not None:
            eta_range = EtaRange(earliest=earliest, latest=latest_range)
        else:
            eta_range = NoEtaRange()
        stated = StatedEta(
            time=time,
            range=eta_range,
            stated_at=stated_at,
            basis=_text(event.get("basis")),
        )
        if isinstance(first, EtaNeverStated):
            first = FirstStatedEtaTarget(
                time=stated.time,
                repair_rounds=_repair_rounds_started_after(
                    runs, instance.instance_id, stated.stated_at
                ),
            )
        latest = stated
    if isinstance(latest, NoStatedEtaEvent) or isinstance(first, EtaNeverStated):
        return NoStatedEtaEvent()
    return LatestStatedEtaEvent(eta=latest, first=first)


def _done_phase(
    phase: plan_history.PlanPhase,
    instances: list[PhaseInstance],
) -> DonePhase:
    completed: list[tuple[PhaseInstance, InstanceFinished]] = []
    for instance in instances:
        finish = instance.finish
        if isinstance(finish, InstanceFinished) and finish.status == "completed":
            completed.append((instance, finish))
    if not completed:
        return DonePhase(
            phase=phase["id"],
            title=phase["title"],
            times=PhaseTimingNotRecorded(),
        )
    last_finish = max(completed, key=lambda pair: pair[1].written_at)[1]
    seconds = sum(
        instance.finish.seconds
        for instance in instances
        if isinstance(instance.finish, InstanceFinished)
    )
    return DonePhase(
        phase=phase["id"],
        title=phase["title"],
        times=CompletedPhaseTiming(
            start=min(instance.start for instance in instances),
            finish=last_finish.at,
            seconds=seconds,
        ),
    )


def _plan_finish(
    phases: list[DonePhase | OpenPhase | TodoPhase],
) -> FinishedAt | PredictedFinish | UnknownFinish:
    if not phases:
        return UnknownFinish()
    if all(isinstance(phase, DonePhase) for phase in phases):
        finishes = [
            phase.times.finish
            for phase in phases
            if isinstance(phase, DonePhase)
            and isinstance(phase.times, CompletedPhaseTiming)
        ]
        if finishes:
            return FinishedAt(max(finishes))
        return UnknownFinish()
    projections = [
        phase.eta.time
        for phase in phases
        if isinstance(phase, OpenPhase)
        and isinstance(phase.eta, StatedEta | ProjectedEta)
    ]
    projections.extend(
        phase.times.finish
        for phase in phases
        if isinstance(phase, TodoPhase)
        and isinstance(phase.times, PredictedPhaseTiming)
    )
    projections.extend(
        phase.eta_trail[-1][0]
        for phase in phases
        if isinstance(phase, OpenPhase | TodoPhase) and phase.eta_trail
    )
    if projections:
        return PredictedFinish(max(projections))
    return UnknownFinish()


def _phase_history(
    runs: list[list[dict[str, object]]],
    instances: list[PhaseInstance],
    row: DonePhase | OpenPhase | TodoPhase,
) -> PhaseHistory:
    instance_ids = {instance.instance_id for instance in instances}
    prior_instances = [instance for instance in _phase_instances(runs)
                       if instance.phase == row.phase] if not instances else []
    prior_eta_events = {id(event) for instance in prior_instances
                        for event in _instance_eta_events(runs, instance)}
    eta_events = {
        id(event)
        for instance in instances
        for event in _instance_eta_events(runs, instance)
    }
    trail: list[tuple[datetime, datetime]] = []
    fix_passes: set[str] = set()
    finished_fixes: set[str] = set()
    findings: dict[str, int] = dict.fromkeys(FINDING_SEVERITIES, 0)
    for events in runs:
        for index, event in enumerate(events):
            if id(event) in eta_events or (
                not instances
                and event.get("event_type") == "eta_stated"
                and event.get("eta_phase_id") == row.phase
            ):
                target = _moment(event.get("eta_at"))
                stated = _moment(event.get("timestamp_epoch"))
                if target is not None and stated is not None and id(event) not in prior_eta_events and all(
                    not isinstance(instance.finish, InstanceFinished) or instance.finish.at <= stated
                    for instance in prior_instances
                ):
                    trail.append((target, stated))
            if _text(event.get("phase_instance_id")) not in instance_ids:
                continue
            event_type = _text(event.get("event_type"))
            if event_type == "pass_started" and event.get("pass_kind") == "fix":
                fix_passes.add(_text(event.get("pass_instance_id")) or f"{id(events)}:{index}")
            if event_type == "pass_finished":
                finished_fixes.add(_text(event.get("pass_instance_id")))
            if event_type == "finding_opened":
                severity = _text(event.get("severity"))
                if severity in findings:
                    findings[severity] += 1
    finished: datetime | PhaseNotFinished = PhaseNotFinished()
    delta: float | FinishDeltaUnavailable = FinishDeltaUnavailable()
    if isinstance(row, DonePhase) and isinstance(row.times, CompletedPhaseTiming):
        finished = row.times.finish
        if trail:
            delta = (finished - trail[-1][0]).total_seconds() / 60
    return PhaseHistory(
        first_eta=trail[0][0] if trail else EtaNeverStated(),
        moves=sum(previous[0] != current[0] for previous, current in zip(trail, trail[1:])),
        eta_trail=trail,
        finished_at=finished,
        delta_minutes=delta,
        fix_done=len(fix_passes & finished_fixes),
        fix_open_passes=len(fix_passes - finished_fixes),
        findings=findings,
    )


def _with_history(
    row: DonePhase | OpenPhase | TodoPhase,
    runs: list[list[dict[str, object]]],
    instances: list[PhaseInstance],
) -> DonePhase | OpenPhase | TodoPhase:
    history = _phase_history(runs, instances, row)
    return replace(
        row,
        first_eta=history.first_eta,
        moves=history.moves,
        eta_trail=history.eta_trail,
        finished_at=history.finished_at,
        delta_minutes=history.delta_minutes,
        fix_done=history.fix_done,
        fix_open_passes=history.fix_open_passes,
        findings=history.findings,
    )


def with_run_promises(record: PhaseRecord, events: list[dict[str, object]]) -> PhaseRecord:
    """Use one run's promise trails and preserve the plan's duration predictions."""
    runs = [events]
    instances = _phase_instances(runs)
    phases: list[plan_history.PlanPhase] = [
        {"id": row.phase, "title": row.title, "done": isinstance(row, DonePhase)}
        for row in record.phases
    ]
    assigned = _instances_by_phase(phases, instances)
    rows: list[DonePhase | OpenPhase | TodoPhase] = []
    current = record.current
    for row, related in zip(record.phases, assigned, strict=True):
        history = _phase_history(runs, related, row)
        enriched = replace(row, eta_trail=history.eta_trail)
        rows.append(enriched)
        if isinstance(current, OpenPhase) and current.phase == row.phase:
            current = replace(current, eta_trail=history.eta_trail)
    if isinstance(current, OpenPhase) and current.phase not in {row.phase for row in rows}:
        related = [instance for instance in instances if instance.instance_id == current.instance_id]
        current = replace(current, eta_trail=_phase_history(runs, related, current).eta_trail)
    return record._replace(current=current, phases=rows, plan_finish=_plan_finish(rows))


def _current_run_events(
    runs: list[list[dict[str, object]]], record: staff.StaffSnapshot,
) -> tuple[list[list[dict[str, object]]], set[str]]:
    """Select the run that its owner's staff pointer names."""
    opened: dict[str, Path] = {}
    for row in record.rows:
        if isinstance(row.run, staff.OpenRun):
            with suppress(OSError, ValueError, recorder_state.OldRecorderState):
                opened[recorder_state.run_id(row.run.path)] = row.run.path
    for events in runs:
        start = next((event for event in events if event.get("event_type") == "run_started"), dict[str, object]())
        folder = opened.get(_text(start.get("run_id")))
        if folder is not None and unit_runs.run_is_open(folder, record=record):
            phases = recorder_state.read_open_phases(folder)
            return [events], recorder_state.open_instance_ids(phases)
    return [], set()


def build_plan(plan_path: Path, *, resolver: session_staff.RowResolver | None = None) -> PhaseRecord:
    """Build one plan's phase view entirely from its durable events."""
    plan_path = plan_path.expanduser().resolve()
    if resolver is None:
        try:
            record = staff.snapshot()
        except OSError as error:
            print(f"phase_table: {plan_path}: {error}", file=sys.stderr)
            record = staff.StaffSnapshot(())
        resolver = session_staff.RowResolver(record)
    try:
        phases = plan_history.plan_phases(plan_path)
    except FileNotFoundError as error:
        raise RemovedPlan(plan_path) from error
    except (OSError, UnicodeError) as error:
        raise NoPlan(f"Unable to read plan {plan_path}") from error

    run_events = [plan_history.read_run_events(path)
                  for path in plan_history.plan_runs(plan_path, record=resolver.record)]
    instances = _phase_instances(run_events)
    current_run, open_instance_ids = _current_run_events(run_events, resolver.record)
    return _build_phase_record(
        plan_path, phases, run_events, _instances_by_phase(phases, instances),
        _open_instances(current_run, open_instance_ids),
    )


def build_run(plan_path: Path, events: list[dict[str, object]], *,
              open_instance_ids: set[str] | None = None) -> PhaseRecord:
    """Build a phase record from one run after its plan headings are gone.

    Each recorded instance keeps its own row, including unfinished phases in
    a closed run. Event titles and completion events replace plan headings.
    """
    run_events = [[event for event in events if event.get("event_type") != "run_finished"]]
    instances = _phase_instances(run_events)
    by_instance = {instance.instance_id: instance for instance in instances}
    started_ids: set[str] = set()
    finished_ids: set[str] = set()
    finished: list[PhaseInstance] = []
    for index, event in enumerate(run_events[0]):
        instance_id = _text(event.get("phase_instance_id"))
        event_type = _text(event.get("event_type"))
        if event_type == "phase_started":
            started_ids.add(instance_id)
        if event_type != "phase_finished":
            continue
        finished_ids.add(instance_id)
        at = _moment(event.get("timestamp_epoch"))
        if at is None:
            continue
        seconds = _duration(event.get("phase_elapsed_seconds")) or 0
        instance = by_instance.get(instance_id) if instance_id in started_ids else None
        finished.append(PhaseInstance(
            instance_id=instance_id,
            phase=_text(event.get("phase_id")) or (instance.phase if instance else ""),
            title=_text(event.get("phase_title")) or (instance.title if instance else ""),
            start=instance.start if instance else at - timedelta(seconds=seconds),
            finish=InstanceFinished(at=at, status=_text(event.get("status")), seconds=seconds, written_at=index),
        ))
    opened = [instance for instance in instances if instance.instance_id not in finished_ids
              and (open_instance_ids is None or instance.instance_id in open_instance_ids)]
    ordered = finished + opened
    phases: list[plan_history.PlanPhase] = [
        {"id": instance.phase, "title": instance.title,
         "done": isinstance(instance.finish, InstanceFinished) and instance.finish.status == "completed"}
        for instance in ordered
    ]
    return _build_phase_record(
        plan_path.expanduser().resolve(), phases, run_events,
        [[instance] for instance in ordered],
        [_open_instance(run_events, instance) for instance in opened],
    )


def _build_phase_record(
    plan_path: Path,
    phases: list[plan_history.PlanPhase],
    run_events: list[list[dict[str, object]]],
    assigned: list[list[PhaseInstance]],
    open_instances: list[OpenPhaseInstance],
) -> PhaseRecord:
    """Apply the same timing and history rules to plan and run phase rows."""
    open_instance = open_instances[-1] if open_instances else NoOpenPhase()
    current: OpenPhase | NoOpenPhase = NoOpenPhase()
    current_position: PlanPhasePosition | OutsidePlan = OutsidePlan()
    if isinstance(open_instance, OpenPhaseInstance):
        for index, phase_instances in enumerate(assigned):
            if any(
                instance.instance_id == open_instance.phase.instance_id
                for instance in phase_instances
            ):
                current_position = PlanPhasePosition(offset=index)
                break
    rows: list[DonePhase | OpenPhase | TodoPhase] = []
    row_instances: list[list[PhaseInstance]] = []
    for index, phase in enumerate(phases):
        title = _normalized_title(phase["title"])
        if (
            isinstance(current_position, PlanPhasePosition)
            and index == current_position.offset
            and isinstance(open_instance, OpenPhaseInstance)
        ):
            title = _normalized_title(open_instance.phase.title)
        elif phase["done"]:
            completed = [
                (instance, instance.finish) for instance in assigned[index]
                if isinstance(instance.finish, InstanceFinished)
                and instance.finish.status == "completed"
            ]
            if completed:
                last = max(completed, key=lambda pair: pair[1].written_at)[0]
                title = _normalized_title(last.title)
        related = [
            instance for instance in assigned[index]
            if _normalized_title(instance.title) == title
        ]
        row_instances.append(related)
        row_open = next(
            (candidate for candidate in reversed(open_instances) if any(
                instance.instance_id == candidate.phase.instance_id for instance in assigned[index]
            )),
            NoOpenPhase(),
        )
        if isinstance(row_open, OpenPhaseInstance):
            earliest = min(
                (instance.start for instance in related),
                default=row_open.phase.start,
            )
            opened = OpenPhase(
                phase=phase["id"],
                title=phase["title"],
                started=earliest,
                progress=row_open.progress,
                eta=row_open.eta,
                first_stated=row_open.first_stated,
                instance_id=row_open.phase.instance_id,
            )
            rows.append(opened)
            if row_open is open_instance:
                current = opened
        elif phase["done"]:
            rows.append(_done_phase(phase, related))
        else:
            rows.append(
                TodoPhase(
                    phase=phase["id"],
                    title=phase["title"],
                    times=PhaseTimingNotPredicted(),
                )
            )

    if isinstance(open_instance, OpenPhaseInstance) and isinstance(
        current_position, OutsidePlan
    ):
        current = OpenPhase(
            phase=open_instance.phase.phase,
            title=open_instance.phase.title or "Untitled phase",
            started=open_instance.phase.start,
            progress=open_instance.progress,
            eta=open_instance.eta,
            first_stated=open_instance.first_stated,
            instance_id=open_instance.phase.instance_id,
        )

    durations = [
        row.times.seconds
        for row in rows
        if isinstance(row, DonePhase)
        and isinstance(row.times, CompletedPhaseTiming)
    ]
    typical: TypicalDuration | UnknownDuration
    if durations:
        typical = TypicalDuration(int(statistics.median(durations)))
    elif isinstance(current, OpenPhase) and isinstance(
        current.eta, StatedEta | ProjectedEta
    ):
        typical = TypicalDuration(
            max(0, int((current.eta.time - current.started).total_seconds()))
        )
    else:
        typical = UnknownDuration()
    gap_samples = _gap_samples(run_events)
    gap = int(statistics.median(gap_samples)) if gap_samples else 0
    now = datetime.fromtimestamp(pass_recorder.now_epoch(), UTC)
    gap_before_first = isinstance(current, OpenPhase)
    previous_finish = now
    if isinstance(current, OpenPhase):
        if isinstance(current.eta, StatedEta | ProjectedEta):
            previous_finish = current.eta.time
        elif isinstance(typical, TypicalDuration):
            previous_finish = max(
                now,
                current.started + timedelta(seconds=typical.seconds),
            )
    if isinstance(current, OpenPhase) and (
        isinstance(current.eta, StatedEta | ProjectedEta)
        or isinstance(typical, TypicalDuration)
    ):
        scheduled = replace(current, schedule_end=previous_finish)
        rows = [scheduled if row is current else row for row in rows]
        current = scheduled
    for index, row in enumerate(rows):
        if not isinstance(row, TodoPhase):
            continue
        if isinstance(typical, UnknownDuration):
            continue
        start = previous_finish
        if gap_before_first:
            start += timedelta(seconds=gap)
        finish = start + timedelta(seconds=typical.seconds)
        rows[index] = replace(row, times=PredictedPhaseTiming(start=start, finish=finish))
        previous_finish = finish
        gap_before_first = True

    for index, row in enumerate(rows):
        enriched = _with_history(row, run_events, row_instances[index])
        rows[index] = enriched
        if row is current and isinstance(enriched, OpenPhase):
            current = enriched
    if (
        isinstance(current, OpenPhase)
        and isinstance(current_position, OutsidePlan)
        and isinstance(open_instance, OpenPhaseInstance)
    ):
        enriched = _with_history(current, run_events, [open_instance.phase])
        if isinstance(enriched, OpenPhase):
            current = enriched

    return PhaseRecord(
        plan=plan_path,
        updated=datetime.fromtimestamp(
            pass_recorder.now_epoch(), UTC
        ),
        current=current,
        phases=rows,
        plan_finish=_plan_finish(rows),
    )


def build(session_dir: Path, *, resolver: session_staff.RowResolver | None = None) -> PhaseRecord:
    """Build a session's phase view without changing its state or history."""
    state = _state(session_dir)
    working_dir_text = _text(state.get("working_dir"))
    plan_doc = _text(state.get("project_plan_doc")) or _text(state.get("plan_doc"))
    if not plan_doc:
        raise NoState(f"Progress state does not name a plan in {session_dir}")
    if not working_dir_text:
        try:
            resolver = resolver if resolver is not None else session_staff.RowResolver(staff.initial_snapshot())
            owner = unit_runs.run_owner(state, resolver.record)
        except staff.StaffUnreadable as error:
            raise NoState(f"Progress state has no available owner folder in {session_dir}: {error}") from error
        if isinstance(owner, unit_runs.RunOwnerUnrecorded) or isinstance(owner.worktree, staff.WorktreeUnfilled):
            raise NoState(f"Progress state has no recorded folder or unit staff owner in {session_dir}")
        working_dir_text = str(owner.worktree.path)
    return build_plan(plan_history.resolve_plan_path(Path(working_dir_text), plan_doc), resolver=resolver)


def _clock(moment: datetime, zone: ZoneInfo) -> str:
    return moment.astimezone(zone).strftime("%m-%d %H:%M")


def _time(moment: datetime, zone: ZoneInfo) -> str:
    return moment.astimezone(zone).strftime("%H:%M")


def _cell_text(text: str) -> str:
    return " ".join(text.split()).replace("|", "\\|")


def _elapsed(seconds: int) -> str:
    hours, remainder = divmod(seconds, 3600)
    return f"{hours}:{remainder // 60:02d}"


def _row_status(row: DonePhase | OpenPhase | TodoPhase) -> str:
    if isinstance(row, DonePhase):
        if isinstance(row.times, CompletedPhaseTiming):
            return f"done in {_elapsed(row.times.seconds)}"
        return "done"
    if isinstance(row, OpenPhase):
        if isinstance(row.progress, ReportedPhaseProgress):
            return f"running, {row.progress.percent}%"
        return "running"
    return (
        "predicted"
        if isinstance(row.times, PredictedPhaseTiming)
        else "todo"
    )


def _row_clocks(
    row: DonePhase | OpenPhase | TodoPhase, zone: ZoneInfo
) -> tuple[str, str]:
    if isinstance(row, DonePhase):
        if isinstance(row.times, CompletedPhaseTiming):
            return _clock(row.times.start, zone), _clock(row.times.finish, zone)
        return "—", "—"
    if isinstance(row, OpenPhase):
        finish = "—"
        if isinstance(row.eta, StatedEta | ProjectedEta):
            finish = _clock(row.eta.time, zone)
        return _clock(row.started, zone), finish
    if isinstance(row.times, PredictedPhaseTiming):
        return _clock(row.times.start, zone), _clock(row.times.finish, zone)
    return "—", "—"


def _heading_text(record: PhaseRecord) -> str:
    current = record.current
    if isinstance(current, NoOpenPhase):
        done = sum(isinstance(row, DonePhase) for row in record.phases)
        return f"No phase running — {done} of {len(record.phases)} done"
    if not any(row is current for row in record.phases):
        # A phase from another plan has no place in this plan's count.
        return f"Phase {current.phase} — {current.title} · not in this plan"
    return f"Phase {current.phase} of {len(record.phases)} — {current.title}"


def render(record: PhaseRecord, zone: ZoneInfo) -> str:
    """Render a phase record as the compact Markdown report."""
    current = record.current
    heading = f"**{_heading_text(record)}**"

    started = "—"
    percent = "—"
    if isinstance(current, OpenPhase):
        started = _clock(current.started, zone)
        if isinstance(current.progress, ReportedPhaseProgress):
            percent = f"{current.progress.percent}%"
    summary = [
        "| | |",
        "| --- | --- |",
        f"| Started | {started} |",
        f"| Done | {percent} |",
    ]
    if isinstance(current, OpenPhase):
        eta_cell = "—"
        eta_from = "—"
        if isinstance(current.eta, ProjectedEta):
            eta = current.eta
            eta_cell = (
                f"{_clock(eta.time, zone)} "
                + f"({_time(eta.earliest, zone)} to {_time(eta.latest, zone)})"
            )
            if isinstance(current.progress, ReportedPhaseProgress):
                eta_from = f"projected from {current.progress.percent}% done"
        elif isinstance(current.eta, StatedEta):
            eta = current.eta
            eta_cell = _clock(eta.time, zone)
            if isinstance(eta.range, EtaRange):
                eta_cell += (
                    f" ({_time(eta.range.earliest, zone)} "
                    + f"to {_time(eta.range.latest, zone)})"
                )
            eta_from = (
                f"stated {_time(eta.stated_at, zone)}: {_cell_text(eta.basis)}"
            )
        summary.append(f"| ETA | {eta_cell} |")
        summary.append(f"| ETA from | {eta_from} |")
    plan_finish = "—"
    if isinstance(record.plan_finish, FinishedAt):
        plan_finish = _clock(record.plan_finish.at, zone)
    elif isinstance(record.plan_finish, PredictedFinish):
        plan_finish = f"{_clock(record.plan_finish.at, zone)}, predicted"
    summary.extend(
        [
            f"| Plan finish | {plan_finish} |",
            f"| Updated | {_clock(record.updated, zone)} "
            + f"{record.updated.astimezone(zone):%Z} |",
        ]
    )

    phase_table = [
        "| Phase | What it delivers | Status | Start | Finish |",
        "| --- | --- | --- | --- | --- |",
    ]
    for row in reversed(record.phases):
        start, finish = _row_clocks(row, zone)
        phase_table.append(
            f"| {row.phase} | {row.title} | {_row_status(row)} | "
            + f"{start} | {finish} |"
        )
    return "\n".join([heading, "", *summary, "", *phase_table])


def _iso(moment: datetime, zone: ZoneInfo) -> str:
    return moment.astimezone(zone).isoformat(timespec="seconds")


def _json_phase(
    row: DonePhase | OpenPhase | TodoPhase, zone: ZoneInfo
) -> dict[str, object]:
    start: str | None = None
    finish: str | None = None
    seconds: int | None = None
    if isinstance(row, DonePhase):
        status = "done"
        if isinstance(row.times, CompletedPhaseTiming):
            start = _iso(row.times.start, zone)
            finish = _iso(row.times.finish, zone)
            seconds = row.times.seconds
    elif isinstance(row, OpenPhase):
        status = "running"
        start = _iso(row.started, zone)
        if isinstance(row.eta, StatedEta | ProjectedEta):
            finish = _iso(row.eta.time, zone)
    else:
        status = "todo"
        if isinstance(row.times, PredictedPhaseTiming):
            start = _iso(row.times.start, zone)
            finish = _iso(row.times.finish, zone)
    return {
        "phase": row.phase,
        "title": row.title,
        "status": status,
        "start": start,
        "finish": finish,
        "seconds": seconds,
        "first_eta": _iso(row.first_eta, zone) if isinstance(row.first_eta, datetime) else None,
        "moves": row.moves,
        "eta_trail": [[_iso(target, zone), _iso(stated, zone)] for target, stated in row.eta_trail],
        "finished_at": _iso(row.finished_at, zone) if isinstance(row.finished_at, datetime) else None,
        "delta_minutes": row.delta_minutes if isinstance(row.delta_minutes, float) else None,
        "fix_rounds": row.fix_rounds,
        "findings": row.findings,
    }


def _json_record(record: PhaseRecord, zone: ZoneInfo) -> dict[str, object]:
    current_json: dict[str, object] | None = None
    if isinstance(record.current, OpenPhase):
        current = record.current
        eta_json: dict[str, object] | None = None
        percent: int | None = None
        if isinstance(current.progress, ReportedPhaseProgress):
            percent = current.progress.percent
        first_stated_eta_target: str | None = None
        repair_rounds_since_first_stated_eta: int | None = None
        if isinstance(current.first_stated, FirstStatedEtaTarget):
            first_stated_eta_target = _iso(current.first_stated.time, zone)
            repair_rounds_since_first_stated_eta = current.first_stated.repair_rounds
        if isinstance(current.eta, ProjectedEta):
            eta = current.eta
            eta_json = {
                "time": _iso(eta.time, zone),
                "earliest": _iso(eta.earliest, zone),
                "latest": _iso(eta.latest, zone),
                "source": "projected",
                "stated_at": None,
                "basis": None,
                "as_of": _iso(eta.as_of, zone),
            }
        elif isinstance(current.eta, StatedEta):
            eta = current.eta
            earliest: str | None = None
            latest: str | None = None
            if isinstance(eta.range, EtaRange):
                earliest = _iso(eta.range.earliest, zone)
                latest = _iso(eta.range.latest, zone)
            eta_json = {
                "time": _iso(eta.time, zone),
                "earliest": earliest,
                "latest": latest,
                "source": "stated",
                "stated_at": _iso(eta.stated_at, zone),
                "basis": eta.basis,
                "as_of": None,
            }
        current_json = {
            "phase": current.phase,
            "of": len(record.phases),
            "title": current.title,
            "started": _iso(current.started, zone),
            "percent": percent,
            "eta": eta_json,
            "first_stated_eta_target": first_stated_eta_target,
            "repair_rounds_since_first_stated_eta": repair_rounds_since_first_stated_eta,
        }
    plan_finish: str | None = None
    if isinstance(record.plan_finish, FinishedAt | PredictedFinish):
        plan_finish = _iso(record.plan_finish.at, zone)
    return {
        "plan": str(record.plan),
        "updated": _iso(record.updated, zone),
        "plan_finish": plan_finish,
        "current": current_json,
        "phases": [_json_phase(row, zone) for row in record.phases],
    }


def show(session_dir: Path, zone: ZoneInfo, json_output: bool = False) -> str:
    """Return one session's Markdown or JSON phase table."""
    record = build(session_dir)
    if json_output:
        return json.dumps(_json_record(record, zone), indent=2)
    return render(record, zone)


class UnitPlanUnavailable(NamedTuple):
    unit: str
    reason: str


def _production_unit_plans(production: Production, *, resolver: session_staff.RowResolver | None = None) -> list[ProductionUnitPlan | UnitPlanUnavailable]:
    resolver = resolver if resolver is not None else session_staff.RowResolver(staff.snapshot())
    owner = resolver.record.by_doc(remote.local_machine(), production.doc)
    if owner is None:
        raise Refusal(f"{production.doc}: no staff owner binds the document")
    plans: list[ProductionUnitPlan | UnitPlanUnavailable] = []
    unit_kind = staff_kind("unit", test=is_test_kind(owner.kind))
    for row in staff.active(resolver.record, unit_kind):
        if not row.reports_to(owner.id):
            continue
        tree = resolver.unit_worktree(row)
        try:
            config = resolver.unit_config(row)
        except ValueError as error:
            config = session_staff.ConfigMissing(str(error))
        reason = ""
        if not isinstance(tree, staff.PresentWorktree):
            reason = "the worktree is not recorded"
        elif not isinstance(config, unit_config.UnitConfig):
            reason = getattr(config, "reason", "configuration is unavailable")
        elif isinstance(config.plan, unit_config.PlanFile):
            plans.append(ProductionUnitPlan(row.name, (tree.path / config.plan.path).resolve()))
        if reason:
            print(f"phase_table: {row.name}: {reason}", file=sys.stderr)
            plans.append(UnitPlanUnavailable(row.name, reason))
    return plans


def show_production(production_doc: Path) -> str:
    """Return every live unit's phase record as one JSON object."""
    resolver = session_staff.RowResolver(plan_history.staff_record())
    production = read_production(production_doc, resolver=resolver)
    records: dict[str, object] = {}
    for unit_plan in _production_unit_plans(production, resolver=resolver):
        if isinstance(unit_plan, UnitPlanUnavailable):
            records[unit_plan.unit] = {"unavailable": unit_plan.reason}
            continue
        try:
            record: object = _json_record(
                build_plan(unit_plan.plan, resolver=resolver), production.zone
            )
        except NoPlan as error:
            record = {"unavailable": str(error)}
        records[unit_plan.unit] = record
    return json.dumps(records, indent=2)


def plan_member(plan_path: Path, *, resolver: session_staff.RowResolver | None = None
                ) -> session_staff.MemberFound | session_staff.NoSuchMember:
    """Use the plan folder first, then check absolute plan paths of local units."""
    resolver = resolver if resolver is not None else session_staff.RowResolver(staff.snapshot())
    member = plan_history.plan_member(plan_path, resolver=resolver)
    if isinstance(member, session_staff.MemberFound) and base_kind(member.row.kind) == "unit":
        return member
    machine = remote.local_machine()
    matches: list[staff.StaffRow] = []
    for row in staff.active(resolver.record, "unit") + staff.active(resolver.record, "test_unit"):
        if not isinstance(row.worktree, staff.PresentWorktree) or row.worktree.machine != machine:
            continue
        try:
            config = resolver.unit_config(row)
        except unit_config.ConfigRefused:
            continue
        if (isinstance(config, unit_config.UnitConfig) and isinstance(config.plan, unit_config.PlanFile)
                and config.plan.path.is_absolute() and config.plan.path.resolve() == plan_path):
            if matches:
                return session_staff.NoSuchMember(session_staff.FolderMember(machine, plan_path.parent))
            matches.append(row)
    return session_staff.MemberFound(matches[0]) if matches else member


def _production_reference(plan_path: Path, *, resolver: session_staff.RowResolver | None = None) -> ProductionReference | PlanOutsideProduction:
    resolver = resolver if resolver is not None else session_staff.RowResolver(staff.snapshot())
    member = plan_member(plan_path, resolver=resolver)
    if isinstance(member, session_staff.NoSuchMember) or base_kind(member.row.kind) != "unit":
        return PlanOutsideProduction()
    doc = resolver.production_doc(member.row)
    if not isinstance(doc, session_staff.ProductionDoc):
        print(f"phase_table: {member.row.name}: {doc.reason}", file=sys.stderr)
        return PlanOutsideProduction()
    unit = member.row.name
    return ProductionReference(doc.owner.name, unit, str(doc.path))


def _git_output(directory: Path, *arguments: str) -> str:
    try:
        result = subprocess.run(
            ["git", "-C", str(directory), *arguments],
            capture_output=True,
            text=True,
            check=False,
            timeout=5,
        )
    except (OSError, subprocess.TimeoutExpired) as error:
        raise Refusal(f"cannot inspect Git checkout: {error}") from error
    if result.returncode != 0:
        reason = result.stderr.strip() or f"git exited {result.returncode}"
        raise Refusal(f"cannot inspect Git checkout: {reason}")
    return result.stdout.strip()


def _production_document(plan_path: Path, reference: ProductionReference) -> Path:
    document = Path(reference.document).expanduser()
    if document.is_absolute():
        return document.resolve()
    root = Path(_git_output(plan_path.parent, "rev-parse", "--show-toplevel"))
    return (root / document).resolve()


def _phase_note_name(production: str, unit: str, *, resolver: session_staff.RowResolver | None = None) -> str:
    resolver = resolver if resolver is not None else session_staff.RowResolver(staff.snapshot())
    name = unit
    for owner in staff.active(resolver.record, "showrunner") + staff.active(resolver.record, "test_showrunner"):
        if owner.name != production:
            continue
        row = next((item for item in resolver.record.children(owner.id, "unit")
                    if unit_names.name(item.name) == unit_names.name(unit)), None)
        if row is not None:
            name = row.name
        break
    cleaned = name.replace("/", "-").replace("\0", "-").lstrip(".")
    return cleaned or unit


def _note_ownership(path: Path, record: staff.StaffSnapshot) -> NoteOwnership | NoteWithoutPhaseTableOwnership:
    try:
        text = path.read_text(encoding="utf-8")
    except (OSError, UnicodeError):
        return NoteWithoutPhaseTableOwnership()
    return phase_note_ownership(text, record)


def phase_note_ownership(text: str, record: staff.StaffSnapshot) -> NoteOwnership | NoteWithoutPhaseTableOwnership:
    """Read the writer's ownership marker and identity from note content."""
    lines = text.splitlines()
    if not lines or lines[0] != "---":
        return NoteWithoutPhaseTableOwnership()
    fields: dict[str, str] = {}
    closed = False
    for line in lines[1:]:
        if line == "---":
            closed = True
            break
        key, separator, value = line.partition(":")
        if separator:
            fields[key.strip()] = value.strip()
    if not closed or fields.get("phase_table") != "true":
        return NoteWithoutPhaseTableOwnership()
    unit = fields.get("unit", "")
    row = record.by_id(staff.StaffId(unit))
    if row is None or base_kind(row.kind) != "unit" or not isinstance(row.parent, staff.ReportsTo):
        return NoteWithoutPhaseTableOwnership()
    owner = record.by_id(row.parent.id)
    if owner is None:
        return NoteWithoutPhaseTableOwnership()
    return NoteOwnership(production=owner.name, unit=row.id)


def _owns_note(
    ownership: NoteOwnership | NoteWithoutPhaseTableOwnership,
    production: str,
    unit: str,
    record: staff.StaffSnapshot,
) -> bool:
    if not isinstance(ownership, NoteOwnership):
        return False
    row = record.by_id(staff.StaffId(ownership.unit))
    return (row is not None
            and (unit == row.id or unit_names.name(unit) == row.name)
            and ownership.production == production)


def _most_recent_owned_note(
    vault_root: Path, production: str, unit: str, record: staff.StaffSnapshot
) -> MostRecentOwnedPhaseNote | NoOwnedPhaseNote:
    matches = [
        path
        for path in vault_root.glob("*/*.md")
        if _owns_note(_note_ownership(path, record), production, unit, record)
    ]
    if not matches:
        return NoOwnedPhaseNote()
    try:
        newest = max(
            matches,
            key=lambda path: (path.stat().st_mtime_ns, path.as_posix()),
        )
    except OSError as error:
        raise Refusal(f"cannot inspect phase notes in {vault_root}: {error}") from error
    return MostRecentOwnedPhaseNote(path=newest)


def _note_text(
    name: str,
    unit: str,
    record: PhaseRecord,
) -> str:
    """Keep phase changes in the vault without clocks or progress updates."""
    rows = ["| Phase | What it delivers | Status |", "| --- | --- | --- |"]
    for row in reversed(record.phases):
        if isinstance(row, DonePhase):
            status = "done"
        elif isinstance(row, OpenPhase):
            status = "running"
        else:
            status = "todo"
        rows.append(f"| {row.phase} | {_cell_text(row.title)} | {status} |")
    return "\n".join(
        (
            "---",
            "phase_table: true",
            f"unit: {unit}",
            f"now: {json.dumps(_heading_text(record), ensure_ascii=False)}",
            "---",
            "",
            f"# {name}",
            "",
            f"**{_heading_text(record)}**",
            "",
            *rows,
            "",
        )
    )


@contextmanager
def _phase_note_lock(folder: Path) -> Generator[None]:
    """Hold the folder lock while checking and writing a phase note."""
    descriptor = os.open(folder, os.O_RDONLY)
    try:
        fcntl.flock(descriptor, fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(descriptor, fcntl.LOCK_UN)
    finally:
        os.close(descriptor)


def _write_note(target: Path, content: str, production: str, unit: str, record: staff.StaffSnapshot) -> None:
    temporary: Path | None = None
    try:
        target.parent.mkdir(parents=True, exist_ok=True)
        with _phase_note_lock(target.parent):
            target_existed = target.exists()
            if target_existed and not _owns_note(_note_ownership(target, record), production, unit, record):
                raise Refusal(
                    "phase note target is not owned by "
                    + f"{production}/{unit}: {target}"
                )
            if target_existed and target.read_text(encoding="utf-8") == content:
                return
            with tempfile.NamedTemporaryFile(
                "w",
                encoding="utf-8",
                dir=target.parent,
                prefix=f".{target.name}.",
                delete=False,
            ) as handle:
                _ = handle.write(content)
                os.fchmod(handle.fileno(), 0o644)
                temporary = Path(handle.name)
            if target_existed:
                os.replace(temporary, target)
            else:
                try:
                    os.link(temporary, target)
                except FileExistsError as error:
                    raise Refusal(
                        f"phase note appeared before publication: {target}"
                    ) from error
    except OSError as error:
        raise Refusal(f"cannot write phase note {target}: {error}") from error
    finally:
        if temporary is not None:
            try:
                temporary.unlink(missing_ok=True)
            except OSError:
                pass


def _remove_stale_notes(
    vault_root: Path, target: Path, production: str, unit: str, record: staff.StaffSnapshot
) -> None:
    for candidate in vault_root.glob("*/*.md"):
        if candidate == target or not _owns_note(_note_ownership(candidate, record), production, unit, record):
            continue
        try:
            candidate.unlink()
            candidate.parent.rmdir()
        except OSError as error:
            if candidate.exists():
                raise Refusal(
                    f"cannot remove stale phase note {candidate}: {error}"
                ) from error


def _vault_root() -> Path:
    return Path(
        os.environ.get("PHASE_TABLE_VAULT")
        or Path.home() / "rust" / "hanadocs" / "showrunners"
    ).expanduser()


def vault_present() -> bool:
    """Report whether the folder that holds the vault exists; without it no phase note is written."""
    return _vault_root().parent.exists()


def _archive_note(candidate: Path, vault_root: Path, name: str) -> Path:
    """Move one generated phase note into the vault's archive and return its new path."""
    # Outside showrunners, the archive stays out of every scan and in the vault's Git history.
    folder = vault_root.parent / "archive" / candidate.parent.name / name
    try:
        folder.mkdir(parents=True, exist_ok=True)
    except OSError as error:
        raise Refusal(f"cannot archive phase note {candidate}: {error}") from error

    target = folder / candidate.name
    suffix = 2
    while True:
        try:
            os.link(candidate, target)
            break
        except FileExistsError:
            target = folder / f"{candidate.stem}-{suffix}.md"
            suffix += 1
        except OSError as error:
            raise Refusal(f"cannot archive phase note {candidate}: {error}") from error

    try:
        candidate.unlink()
    except OSError as error:
        try:
            os.unlink(target)
        except OSError:
            pass
        raise Refusal(f"cannot archive phase note {candidate}: {error}") from error

    try:
        candidate.parent.rmdir()
    except OSError as error:
        try:
            if any(candidate.parent.iterdir()):
                return target
        except OSError:
            pass
        raise Refusal(
            f"cannot remove empty phase note directory {candidate.parent}: {error}"
        ) from error
    return target


def archive(production_doc: Path) -> list[Path]:
    """Move a production's generated phase notes into the vault's archive."""
    resolver = session_staff.RowResolver(staff.snapshot())
    production = read_production(production_doc, resolver=resolver)
    if not vault_present():
        return []
    vault_root = _vault_root()
    archived: list[Path] = []
    for candidate in sorted(vault_root.glob("*/*.md")):
        ownership = _note_ownership(candidate, resolver.record)
        if (
            not isinstance(ownership, NoteOwnership)
            or not _owns_note(ownership, production.name, ownership.unit, resolver.record)
        ):
            continue
        archived.append(_archive_note(candidate, vault_root, production.name))
    return archived


def prune(production_doc: Path) -> None:
    """Archive generated notes for units no longer live in a production."""
    resolver = session_staff.RowResolver(staff.snapshot())
    production = read_production(production_doc, resolver=resolver)
    live_units = {
        unit_plan.unit for unit_plan in _production_unit_plans(production, resolver=resolver)
    }
    live_unit_ids = {
        row.id for row in resolver.record.find() if base_kind(row.kind) == "unit" and row.name in live_units
    }
    vault_root = _vault_root()
    for candidate in vault_root.glob("*/*.md"):
        ownership = _note_ownership(candidate, resolver.record)
        if (
            not isinstance(ownership, NoteOwnership)
            or not _owns_note(ownership, production.name, ownership.unit, resolver.record)
            or ownership.unit in live_unit_ids
        ):
            continue
        _ = _archive_note(candidate, vault_root, production.name)


def owned_notes(production: str, unit: str) -> list[Path]:
    """List the generated notes for the staff production name and unit."""
    record = staff.snapshot()
    return [candidate for candidate in sorted(_vault_root().glob("*/*.md"))
            if _owns_note(_note_ownership(candidate, record), production, unit, record)]


def _may_be_running(showrunner: staff.StaffRow, live: list[SessionRecord]) -> bool:
    """Read the program of the showrunner. A failed Codex read does not show that it stopped."""
    from scripts.lib import models_registry
    if models_registry.conversation_family(showrunner) != "codex":
        return any(item["sessionId"] == showrunner.current_session for item in live)
    from scripts.herdr import herdr
    return not isinstance(herdr.read_conversation(showrunner.current_session, "codex"), herdr.StoppedConversation)


def refresh(session_dir: Path) -> None:
    """Rewrite a production unit's generated phase note, when it has one."""
    resolver = session_staff.RowResolver(staff.snapshot())
    try:
        record = build(session_dir, resolver=resolver)
    except RemovedPlan:
        # Ad hoc work after the as-built: the removed plan has no phase note to rewrite.
        return
    reference = _production_reference(record.plan, resolver=resolver)
    if isinstance(reference, PlanOutsideProduction):
        return
    if not vault_present():
        return
    vault_root = _vault_root()
    production = read_production(_production_document(record.plan, reference), resolver=resolver)
    owner = resolver.record.by_doc(remote.local_machine(), production.doc)
    from scripts.message import sessions
    try:
        live = sessions.live_sessions()
        showrunner = owner.name if owner is not None and _may_be_running(owner, live) else ""
    except OSError as error:
        raise Refusal(f"cannot look up the showrunner of {production.name}: {error}") from error
    if showrunner:
        if showrunner in {".", ".."} or "/" in showrunner or "\0" in showrunner:
            raise Refusal("showrunner name must be one directory name")
        folder = vault_root / showrunner
    else:
        previous = _most_recent_owned_note(vault_root, production.name, reference.unit, resolver.record)
        if isinstance(previous, NoOwnedPhaseNote):
            raise Refusal(f"the showrunner of {production.name} is not running")
        folder = previous.path.parent
    name = _phase_note_name(production.name, reference.unit, resolver=resolver)
    target = folder / f"{name}.md"
    if target.exists() and not _owns_note(_note_ownership(target, resolver.record), production.name, reference.unit, resolver.record):
        raise Refusal(
            "phase note target is not owned by "
            + f"{production.name}/{reference.unit}: {target}"
        )
    units = (resolver.record.children(owner.id, "unit") if owner else
             [row for row in resolver.record.find() if base_kind(row.kind) == "unit"])
    unit = next(row for row in units if row.name == unit_names.name(reference.unit))
    display_name = next((item["name"] for item in live if item["sessionId"] == unit.current_session), name)
    display_name = display_name.replace("/", "-").replace("\0", "-").lstrip(".") or reference.unit
    _write_note(
        target,
        _note_text(
            display_name,
            unit.id,
            record,
        ),
        production.name,
        reference.unit,
        resolver.record,
    )
    _remove_stale_notes(vault_root, target, production.name, reference.unit, resolver.record)


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Show or refresh a unit run's plan phases."
    )
    commands = parser.add_subparsers(dest="command", required=True)
    show_parser = commands.add_parser("show")
    show_target = show_parser.add_mutually_exclusive_group(required=True)
    _ = show_target.add_argument("--session-dir", type=Path)
    _ = show_target.add_argument("--production-doc", type=Path)
    _ = show_parser.add_argument("--zone", default="")
    _ = show_parser.add_argument("--json", action="store_true")
    refresh_parser = commands.add_parser("refresh")
    _ = refresh_parser.add_argument("--session-dir", type=Path, required=True)
    prune_parser = commands.add_parser("prune")
    _ = prune_parser.add_argument("--production-doc", type=Path, required=True)
    archive_parser = commands.add_parser("archive")
    _ = archive_parser.add_argument("--production-doc", type=Path, required=True)
    return parser


def main() -> int:
    args = _build_parser().parse_args()
    command_value: object = getattr(args, "command", "")
    session_value: object = getattr(args, "session_dir", Path())
    production_value: object = getattr(args, "production_doc", None)
    zone_value: object = getattr(args, "zone", "")
    json_value: object = getattr(args, "json", False)
    command = command_value if isinstance(command_value, str) else ""
    session_dir = session_value if isinstance(session_value, Path) else Path()
    production_doc = production_value if isinstance(production_value, Path) else None
    zone_name = zone_value if isinstance(zone_value, str) else ""
    try:
        if command == "refresh":
            refresh(session_dir.expanduser().resolve())
            return 0
        if command == "prune":
            if production_doc is None:
                raise Refusal("prune requires a production document")
            prune(production_doc.expanduser().resolve())
            return 0
        if command == "archive":
            if production_doc is None:
                raise Refusal("archive requires a production document")
            for archived_path in archive(production_doc.expanduser().resolve()):
                print(archived_path)
            return 0
        if production_doc is not None:
            output = show_production(production_doc.expanduser().resolve())
            print(output)
            return 0
        zone = ZoneInfo(zone_name) if zone_name else user_zone()
        output = show(session_dir.expanduser().resolve(), zone, json_value is True)
    except (NoState, NoPlan, Refusal, ZoneInfoNotFoundError, recorder_state.OldRecorderState) as error:
        print(str(error), file=sys.stderr)
        return 1
    print(output)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
