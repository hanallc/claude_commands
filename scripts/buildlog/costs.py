"""Rank recorded build costs without changing the index or progress history."""

from __future__ import annotations

import sqlite3
import json
from collections import defaultdict
from collections.abc import Iterable, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from enum import StrEnum
from typing import Literal, cast
from pathlib import Path

from scripts.buildlog import index
from scripts.buildlog import mac_outcome
from scripts.buildlog import moments
from scripts.buildlog import store
from scripts.lib.intervals import merged_spans


type Cause = Literal["Memory wait", "Cold rebuilds", "Reruns after a pass", "Failed runs", "Cancelled CI", "Mac idle while natedev waits"]


@dataclass(frozen=True)
class CostUnavailable:
    reason: str


@dataclass(frozen=True)
class RankedCost:
    machine: str
    cause: Cause
    seconds: float
    unknown_seconds: float = 0.0
    missing_waits: int = 0


@dataclass(frozen=True)
class MacIdleEstimate:
    candidate_wait_seconds: float
    execution_overlap_seconds: float
    recorded_hold_seconds: float
    upper_bound_seconds: float
    unknown_seconds: float


@dataclass(frozen=True)
class MacHoldEvents:
    recorded: list[tuple[float, int, int]]
    unknown: list[tuple[float, int, int]]


@dataclass(frozen=True)
class BuildCosts:
    start: datetime
    end: datetime
    phases: tuple[moments.ProgressFinish, ...]
    ranked: tuple[RankedCost, ...]
    mac_idle: MacIdleEstimate


def machine_name(target: str | None, host: str | None, legacy_hosts: dict[str, str]) -> str:
    if target:
        return target
    if not legacy_hosts:
        from scripts.buildlog import record

        values = record.sync_config()
        targets = set(record.configured_targets()) | {
            key.removeprefix("sync.hosts.") for key in values if key.startswith("sync.hosts.")
        }
        legacy_hosts.update((name, target) for target in targets for name in record._target_hosts(values, target))
    return legacy_hosts.get(host or "", host or "unknown")


def finished_phases(start: datetime, end: datetime) -> tuple[moments.ProgressFinish, ...]:
    lower, upper = start.timestamp(), end.timestamp()
    return tuple(event for event in moments.progress_events() if lower <= event.timestamp_epoch < upper)


def mac_hold_events(connection: sqlite3.Connection, start: datetime, end: datetime) -> MacHoldEvents:
    from scripts.buildlog import holds

    current = holds.CurrentHolds("", holds.NatedevHoldsNow(()), holds.MacHoldsNow(()))
    history = holds.read_hold_history(connection, current, end)
    recorded: list[tuple[float, int, int]] = []
    unknown: list[tuple[float, int, int]] = []
    for interval in history.intervals:
        if interval.target != "mac":
            continue
        began = interval.began if isinstance(interval.began, datetime) else interval.began.earliest
        complete = isinstance(interval.began, datetime) and isinstance(interval.ended, datetime)
        if isinstance(interval.ended, datetime):
            through = interval.ended
        elif isinstance(interval.ended, holds.OpenHold):
            through = interval.ended.through
        elif isinstance(interval.ended.next_event, holds.NextHoldEvent):
            through = interval.ended.next_event.at
        else:
            through = end
        low, high = max(start, began), min(end, through)
        if high > low:
            events = recorded if complete else unknown
            events.extend(((low.timestamp(), 0, 1), (high.timestamp(), 0, -1)))
    return MacHoldEvents(recorded, unknown)


def idle_seconds(events: list[tuple[float, int, int]]) -> float:
    """Count each wall second once, with a local waiter and no recorded Mac step."""
    waiting = running = 0
    previous = total = 0.0
    for at, wait_delta, run_delta in sorted(events):
        if waiting > 0 and running == 0:
            total += at - previous
        waiting += wait_delta
        running += run_delta
        previous = at
    return total


@dataclass(frozen=True)
class StepKind:
    """A step program in one repository, such as hana nextest."""
    repo: str
    step: str

    @property
    def name(self) -> str:
        return f"{self.repo} {self.step}" if self.repo else self.step


def repository_name(folder: str | None, identity: str | None) -> str:
    """The repository's name: the last part of its origin URL, else its folder name.

    A verify gate copy has its own folder, such as checkout, and the origin of the repository it copies.
    """
    if identity and identity.startswith("https://"):
        return identity.rsplit("/", 1)[-1]
    return folder or ""


class NoStep(StrEnum):
    """A CI run or a gate run pays its cost without a build step."""
    VALUE = "no step"


@dataclass(frozen=True)
class CostContribution:
    at: float
    machine: str
    cause: Cause
    seconds: float | CostUnavailable
    kind: StepKind | NoStep


@dataclass(frozen=True)
class SourceObservation:
    at: float
    machine: str


@dataclass(frozen=True)
class IndexedSourceCoverage:
    machine: str
    start: float
    end: float


@dataclass(frozen=True)
class IndexedMonthlySource:
    machine: str
    start: float
    end: float
    complete: bool
    path: str


def indexed_monthly_sources(connection: sqlite3.Connection) -> tuple[IndexedMonthlySource, ...]:
    """Keep nonempty indexed sources, including missing or incomplete files.

    A file of cloud gate runs is the AWS place, also when an older import named it after its box.
    """
    rows = cast(list[tuple[str, int]], connection.execute("SELECT path, offset FROM files").fetchall())
    cloud_gate_files = {path for (path,) in cast(list[tuple[str]], connection.execute(
        "SELECT DISTINCT src FROM gate_runs WHERE " + index.CLOUD_GATE_RUNS).fetchall())}
    sources: list[IndexedMonthlySource] = []
    legacy_hosts: dict[str, str] = {}
    for name, offset in rows:
        path = Path(name)
        if len(path.parts) != 2 or offset == 0:
            continue
        try:
            low = datetime.strptime(path.name, "%Y-%m.jsonl").replace(tzinfo=UTC)
            high = (low.replace(day=28)+timedelta(days=4)).replace(day=1)
        except ValueError:
            continue
        try:
            complete = (store.root()/path).stat().st_size == offset
        except OSError:
            complete = False
        machine = ("CI" if path.parent.name == "ci" else store.CLOUD_GATE_PLACE if name in cloud_gate_files
                   else machine_name(None, path.parent.name, legacy_hosts))
        sources.append(IndexedMonthlySource(machine, low.timestamp(), high.timestamp(), complete, name))
    return tuple(sources)


@dataclass
class FirstSourceTimes:
    """Keep the first event of each monthly log for one open index."""
    by_path: dict[str, float] = field(default_factory=dict)


def first_source_times(connection: sqlite3.Connection, sources: Sequence[IndexedMonthlySource],
                       history: FirstSourceTimes) -> dict[str, float]:
    """Find each machine's first indexed event through the source indexes."""
    event_queries: list[str] = []
    for kind in index.ADDERS:
        table = kind if kind in index.TABLES else kind + "s"
        columns = index.TABLES[table][0]
        names = {name for name, _, _ in columns}
        stamp = "at" if "at" in names else "started_at" if "started_at" in names else ""
        if stamp:
            event_queries.append(f"SELECT min(unixepoch({stamp},'subsec')) AS at FROM {table} WHERE src = :src")
    query = "SELECT min(at) FROM (" + " UNION ALL ".join(event_queries) + ")"
    first: dict[str, float] = {}
    for source in sorted(sources, key=lambda item: item.start):
        if source.machine in first and source.start >= first[source.machine]:
            continue
        if source.path not in history.by_path:
            row = cast(tuple[float | None], connection.execute(query, {"src": source.path}).fetchone())
            if row[0] is None:
                continue
            history.by_path[source.path] = row[0]
        at = history.by_path[source.path]
        first[source.machine] = min(first.get(source.machine, at), at)
    return first


def source_coverage(sources: Sequence[IndexedMonthlySource], observations: Sequence[SourceObservation]) -> tuple[IndexedSourceCoverage, ...]:
    """Recognize complete indexed monthly logs through their latest recorded event."""
    latest: dict[str, float] = {}
    for observation in observations:
        latest[observation.machine] = max(latest.get(observation.machine, 0), observation.at)
    coverage: dict[str, list[tuple[float, float]]] = defaultdict(list)
    for source in sources:
        seen = latest.get(source.machine, 0)
        if source.complete and seen > source.start:
            coverage[source.machine].append((source.start, min(source.end, seen)))
    return tuple(IndexedSourceCoverage(machine, start, end)
                 for machine, spans in sorted(coverage.items())
                 for start, end in merged_spans(spans))


@dataclass(frozen=True)
class IdleSpan:
    start: float
    end: float
    part: Literal["execution", "hold", "unknown", "known"]


@dataclass(frozen=True)
class CostReading:
    contributions: tuple[CostContribution, ...]
    observations: tuple[SourceObservation, ...]
    idle_spans: tuple[IdleSpan, ...]
    phases: tuple[moments.ProgressFinish, ...]
    coverage: tuple[IndexedSourceCoverage, ...] = ()
    first_sources: dict[str, float] = field(default_factory=dict)


def sweep_idle(events: list[tuple[float, int, int, int, int]],
               coverage: Sequence[IndexedSourceCoverage]) -> tuple[IdleSpan, ...]:
    """Sweep the full timeline before any bucket clips its disjoint spans."""
    waiting = running = held = unknown = covered = 0
    timeline = [(*event, 0) for event in events]
    for span in coverage:
        if span.machine == "mac":
            timeline.extend(((span.start, 0, 0, 0, 0, 1), (span.end, 0, 0, 0, 0, -1)))
    previous = 0.0
    spans: list[IdleSpan] = []
    for at, wait_delta, run_delta, hold_delta, unknown_delta, coverage_delta in sorted(timeline):
        if waiting > 0 and at > previous:
            part: Literal["execution", "hold", "unknown", "known"] = "execution" if running else "hold" if held else "unknown" if unknown or not covered else "known"
            spans.append(IdleSpan(previous, at, part))
        waiting += wait_delta
        running += run_delta
        held += hold_delta
        unknown += unknown_delta
        covered += coverage_delta
        previous = at
    return tuple(spans)


def step_selection(boundary_context: bool) -> str:
    """Define selected_steps: the window steps, and the earlier runs or later waits that affect them.

    A full step row is large. Read the cost fields from the covering index.
    Read only the few context keys from the table.
    """
    window_sql = " FROM steps WHERE " + moments.window_bounds("started_at")
    fields_sql = "SELECT " + ",".join(index.COST_STEP_COLUMNS)
    selected_sql = "selected_steps AS (" + fields_sql + window_sql
    if not boundary_context:
        return "WITH " + selected_sql + ")"
    machine_sql = "coalesce(nullif(target,''), json_extract(:legacy_hosts, '$.' || json_quote(host)), host, 'unknown')"
    outside_window = " EXCEPT SELECT table_row FROM window_steps"
    return (
        "WITH window_steps AS MATERIALIZED (SELECT rowid AS table_row,target,host,session,step" + window_sql + ")"
        + ", seed_keys AS (SELECT DISTINCT session, " + machine_sql
        + " AS machine FROM window_steps WHERE step='nextest' AND session IS NOT NULL)"
        # The index of the step ends gives the row numbers. Read the start only for a row outside the window.
        + ", later_ends AS (SELECT rowid AS table_row FROM steps WHERE duration_s > 0"
        + " AND unixepoch(started_at,'subsec')+duration_s > :lower_epoch" + outside_window + ")"
        + ", context_rows AS (SELECT (SELECT rowid FROM steps AS prior"
        + " WHERE step='nextest' AND session=seed_keys.session AND started_at_us < :lower_us"
        + " AND " + machine_sql + " = seed_keys.machine"
        + " ORDER BY started_at_us DESC, id DESC LIMIT 1) AS table_row FROM seed_keys"
        + " UNION SELECT rowid FROM steps WHERE rowid IN (SELECT table_row FROM later_ends)"
        + " AND unixepoch(started_at,'subsec') < :lower_epoch"
        + " UNION SELECT rowid FROM steps WHERE mem_wait_s > 0"
        + " AND unixepoch(started_at,'subsec') >= :upper_epoch"
        + " AND unixepoch(started_at,'subsec')-mem_wait_s < :upper_epoch" + outside_window + ")"
        # The time and the id find the context rows in the covering index too.
        + ", " + selected_sql + " UNION ALL " + fields_sql + " FROM steps WHERE (started_at, id) IN"
        + " (SELECT started_at, id FROM steps WHERE rowid IN (SELECT table_row FROM context_rows)))"
    )


def read_costs(connection: sqlite3.Connection, start: datetime, end: datetime, *,
               boundary_context: bool = False, include_phases: bool = True,
               history: FirstSourceTimes | None = None, step_index: sqlite3.Connection | None = None) -> CostReading:
    """Read and pair costs once; retain timestamps for either presentation."""
    if end <= start:
        raise ValueError("cost window must have positive duration")
    sources = indexed_monthly_sources(connection)
    first_sources = first_source_times(connection, sources, history or FirstSourceTimes())
    parameters: dict[str, str | int | float] = dict(moments.window_parameters(start, end))
    lower, upper = start.timestamp(), end.timestamp()
    parameters.update(lower_epoch=lower, upper_epoch=upper, lower_us=int(lower * 1_000_000))
    legacy_hosts: dict[str, str] = {}
    if boundary_context:
        _ = machine_name(None, None, legacy_hosts)
        parameters["legacy_hosts"] = json.dumps(legacy_hosts)
    rows = cast(Iterable[tuple[str | None, str | None, str, float | None, float | None, int | None,
                               int | None, str | None, str | None, str | None, str | None,
                               str | None, float, int, str | None, str | None, str | None, float | None, str | None,
                               str | None]],
        (step_index or connection).execute(
            step_selection(boundary_context)
            + " SELECT target, host, step, duration_s, mem_wait_s, status, crates_compiled, session,"
            + " worktree, repo, build_base, tree_key, unixepoch(started_at, 'subsec'),"
            + " CASE WHEN unixepoch(started_at,'subsec') >= :lower_epoch THEN (" + index.COUNTED_FAILURE + ") ELSE 0 END,"
            + " c.mac,c.mac_reason,c.local_reason,c.mac_s,c.outcome,repo_identity"
            + " FROM selected_steps AS steps LEFT JOIN"
            + " (SELECT id,mac,mac_reason,local_reason,mac_s,outcome FROM main.calls) c"
            + " ON c.id = steps.call_id AND unixepoch(started_at,'subsec') >= :lower_epoch"
            + " ORDER BY unixepoch(started_at, 'subsec'), steps.id", parameters))
    contributions: list[CostContribution] = []
    observations: list[SourceObservation] = []
    sessions: dict[tuple[str, str], tuple[moments.PreviousNextest, moments.RecordedBuildTree | moments.UnrecordedIdentity]] = {}
    intervals: list[tuple[float, int, int]] = []
    for target, host, kind, duration, wait, status, crates, session, worktree, repo, base, tree, at, failed, mac, reason, local_reason, mac_s, outcome_text, identity in rows:
        machine = machine_name(target, host, legacy_hosts)
        seconds, wait_s = max(0.0, duration or 0.0), max(0.0, wait or 0.0)
        selected = lower <= at < upper
        step_kind = StepKind(repository_name(repo, identity), kind)
        if selected:
            observations.append(SourceObservation(at, machine))
            if kind != "launch":
                wait_value = CostUnavailable("memory wait not recorded") if wait is None else wait_s
                contributions.append(CostContribution(at, machine, "Memory wait", wait_value, step_kind))
            if crates is not None and crates >= moments.COLD_BUILD_MIN_CRATES:
                contributions.append(CostContribution(at, machine, "Cold rebuilds", seconds, step_kind))
            if failed:
                contributions.append(CostContribution(at, machine, "Failed runs", seconds, step_kind))
        if machine == "mac" and seconds and at < upper and at + seconds > lower:
            intervals.extend(((max(lower, at), 0, 1), (min(upper, at + seconds), 0, -1)))
        if machine == "natedev" and wait_s and at > lower and at - wait_s < upper:
            decision = mac_outcome.offload_record(mac, reason, local_reason, mac_s, outcome_text)
            if mac_outcome.is_mac_candidate(decision):
                intervals.extend(((max(lower, at - wait_s), 1, 0), (min(upper, at), -1, 0)))
        if kind != "nextest" or session is None:
            continue
        key = (moments.RecordedBuildTree(repo or "", worktree, base, tree)
               if worktree and base and tree else moments.UnrecordedIdentity())
        preceding = sessions.get((machine, session))
        if (selected and preceding is not None
                and moments.passed_tree_rerun(preceding[0], moments.nextest_outcome(status), at - wait_s, preceding[1], key)):
            contributions.append(CostContribution(at, machine, "Reruns after a pass", seconds, step_kind))
        sessions[machine, session] = (moments.previous_nextest(at, duration, moments.nextest_outcome(status)), key)
    timeline = [(at, wait, run, 0, 0) for at, wait, run in intervals]
    if idle_seconds(intervals) > 0:
        holds = mac_hold_events(connection, start, end)
        timeline.extend((event[0], 0, 0, event[2], 0) for event in holds.recorded)
        timeline.extend((event[0], 0, 0, 0, event[2]) for event in holds.unknown)
    ci_rows = cast(Sequence[tuple[str | None, float, float]], connection.execute(
        "SELECT r.conclusion, coalesce((SELECT sum(j.duration_s) FROM ci_jobs j"
        + " WHERE j.run_id = r.run_id AND j.attempt = r.attempt AND j.run_state = 'ran'), r.duration_s, 0),"
        + " unixepoch(r.started_at,'subsec') FROM ci_runs r WHERE " + moments.window_bounds("r.started_at"),
        parameters).fetchall())
    for conclusion, seconds, at in ci_rows:
        observations.append(SourceObservation(at, "CI"))
        if conclusion in ("cancelled", "failure"):
            contributions.append(CostContribution(at, "CI", "Cancelled CI" if conclusion == "cancelled" else "Failed runs", max(0, seconds),
                                                 NoStep.VALUE))
    # A gate run is a recorded event of the place that holds its file; AWS records nothing else.
    source_machines = {source.path: source.machine for source in sources}
    gate_rows = cast(Sequence[tuple[str, int | None, float | None, float]], connection.execute(
        "SELECT src, status, wall_s, unixepoch(started_at,'subsec') FROM gate_runs WHERE "
        + moments.window_bounds("started_at"), parameters).fetchall())
    for src, status, wall, at in gate_rows:
        machine = source_machines.get(src) or machine_name(None, Path(src).parent.name, legacy_hosts)
        observations.append(SourceObservation(at, machine))
        if status:
            contributions.append(CostContribution(at, machine, "Failed runs", max(0.0, wall or 0.0), NoStep.VALUE))
    coverage = source_coverage(sources, observations)
    return CostReading(tuple(contributions), tuple(observations), sweep_idle(timeline, coverage),
                       finished_phases(start, end) if include_phases else (), coverage,
                       first_sources)


def aggregate_costs(reading: CostReading, start: datetime, end: datetime) -> BuildCosts:
    totals: defaultdict[tuple[str, Cause], float] = defaultdict(float)
    lower, upper = start.timestamp(), end.timestamp()
    missing: defaultdict[tuple[str, Cause], int] = defaultdict(int)
    for row in reading.contributions:
        if lower <= row.at < upper:
            key = row.machine, row.cause
            if isinstance(row.seconds, CostUnavailable):
                missing[key] += 1
                totals[key] += 0
            else:
                totals[key] += row.seconds
    parts: defaultdict[str, float] = defaultdict(float)
    for span in reading.idle_spans:
        parts[span.part] += max(0.0, min(upper, span.end)-max(lower, span.start))
    idle = parts["known"] + parts["unknown"]
    mac_idle = MacIdleEstimate(sum(parts.values()), parts["execution"], parts["hold"], idle, parts["unknown"])
    totals["mac", "Mac idle while natedev waits"] = idle
    ranked = tuple(sorted((RankedCost(host, cause, seconds, parts["unknown"] if cause == "Mac idle while natedev waits" else 0.0, missing[host, cause])
                           for (host, cause), seconds in totals.items() if seconds > 0 or missing[host, cause]),
                          key=lambda row: (-row.seconds, row.machine, row.cause)))
    phases = tuple(phase for phase in reading.phases if lower <= phase.timestamp_epoch < upper)
    return BuildCosts(start, end, phases, ranked, mac_idle)


def collect_costs(connection: sqlite3.Connection, start: datetime, end: datetime) -> BuildCosts:
    return aggregate_costs(read_costs(connection, start, end), start, end)
