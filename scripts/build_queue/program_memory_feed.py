"""Read and display program memory traces for the Builds feed."""
from __future__ import annotations

import json
import os
import re
import sys
from collections.abc import Collection, Iterable
from dataclasses import dataclass
from io import BytesIO
from pathlib import Path
from typing import Literal, NotRequired, TypedDict

from scripts.buildlog.store import root as buildlog_root
from scripts.build_queue import admission_records, memory_trace
from scripts.build_queue.memory_files import CHART_FOLDER
from scripts.lib.atomic_file import write_rebuildable_locked_atomic
from scripts.lib.build_steps import GATE_STEPS, MEMORY_CHART_STEPS


type ReservationsByOwner = dict[str, list[tuple[admission_records.Reservation, admission_records.ExplainedRunningStep]]]


type ProgramMemoryPoint = tuple[int, int]
type ProgramMemoryPhaseState = Literal["sampling", "complete", "not_started", "no_samples", "stopped"]


class ProgramMemoryPhase(TypedDict):
    state: ProgramMemoryPhaseState
    duration_ms: int
    segments: tuple[tuple[ProgramMemoryPoint, ...], ...]
    peak: ProgramMemoryPoint | None


class ProgramMemoryRun(TypedDict):
    compile: ProgramMemoryPhase
    test: ProgramMemoryPhase | None
    hana_crate_bands: tuple[tuple[int, int], ...]
    hana_compile_ms: int


class ProgramMemoryReserve(TypedDict):
    bytes: int
    source: Literal["live", "past"]


class ProgramMemoryPeakRun(TypedDict):
    kind: Literal["saved"]
    started_at_ms: int


class ProgramMemoryView(TypedDict):
    whole_machine: NotRequired[Literal[True]]
    live: ProgramMemoryRun
    past: ProgramMemoryRun | None
    peak_run: ProgramMemoryPeakRun | None
    part_name: Literal["Compile", "Test"]
    compile_reserve: ProgramMemoryReserve | None
    test_reserve: ProgramMemoryReserve | None


@dataclass(frozen=True)
class _TraceFileStamp:
    identity: tuple[int, int]
    size: int
    modified_ns: int
    changed_ns: int

    @classmethod
    def from_stat(cls, info: os.stat_result) -> _TraceFileStamp:
        return cls((info.st_dev, info.st_ino), info.st_size, info.st_mtime_ns, info.st_ctime_ns)


def _trace_file_stamp(path: Path) -> _TraceFileStamp | None:
    try:
        return _TraceFileStamp.from_stat(path.stat())
    except OSError:
        return None


@dataclass(frozen=True)
class _LiveTraceRead:
    stamp: _TraceFileStamp
    offset: int
    trace: memory_trace.MemoryTrace


@dataclass(frozen=True)
class _PastRun:
    file: memory_trace.SealedTraceFile
    started_at_ms: int
    peak_bytes: int
    test_reserve_bytes: int | None
    run: ProgramMemoryRun

    @property
    def ended_at_ms(self) -> int:
        return self.file.ended_at_ms


@dataclass(frozen=True)
class _ShapeHistory:
    """The finished runs of a shape that this process read."""
    folder: _TraceFileStamp | None
    files: frozenset[memory_trace.SealedTraceFile]
    # Newest first. Each run has a higher peak than all newer runs, so the last run inside the age limit is the peak run.
    runs: tuple[_PastRun, ...]


def _program_memory_phase(chart: memory_trace.PhaseChart | memory_trace.NoPhaseSamples, state: ProgramMemoryPhaseState,
                          duration_ms: int = 0) -> ProgramMemoryPhase:
    if isinstance(chart, memory_trace.NoPhaseSamples):
        return {"state": "no_samples" if state == "sampling" else state, "duration_ms": duration_ms,
                "segments": (), "peak": None}
    return {"state": state, "duration_ms": chart.duration_ms,
            "segments": tuple(tuple((point.elapsed_ms, point.program_bytes) for point in segment)
                              for segment in chart.segments),
            "peak": (chart.peak.elapsed_ms, chart.peak.program_bytes)}


def _test_reserve_bytes(trace: memory_trace.MemoryTrace) -> int | None:
    start = trace.test_start
    return start.reserve_bytes if isinstance(start, memory_trace.TestStarted) and isinstance(start.reserve_bytes, int) else None


def _program_memory_run(trace: memory_trace.MemoryTrace, policy: memory_trace.MemoryTracePolicy,
                        now_ms: int, *, run: Literal["local", "remote", "past"]) -> ProgramMemoryRun:
    charts = memory_trace.project_trace(trace, policy)
    test_start = trace.test_start
    started = isinstance(test_start, memory_trace.TestStarted)
    test_ms = test_start.elapsed_ms if isinstance(test_start, memory_trace.TestStarted) else 0
    samples = trace.test_samples or trace.compile_samples
    last_ms = max(test_ms, samples[-1].elapsed_ms if samples else 0)
    state: ProgramMemoryPhaseState = "sampling"
    if isinstance(trace.state, memory_trace.TraceEnd):
        state = "complete" if isinstance(trace.state.coverage, memory_trace.WholeRun) else "stopped"
    elif (isinstance(trace.state, memory_trace.TraceLimit)
          or now_ms > trace.header.scope_started_at_ms + last_ms + trace.header.max_gap_ms):
        state = "stopped"
    compile_phase = _program_memory_phase(charts.compile, "complete" if started else state, test_ms)
    test_phase = (_program_memory_phase(charts.test, state if started else "not_started")
                  if trace.header.records_tests else None)
    if run == "remote" and state == "sampling":
        active = test_phase if started and test_phase is not None else compile_phase
        active["duration_ms"] = max(active["duration_ms"], now_ms - trace.header.scope_started_at_ms - test_ms)
    return {"compile": compile_phase, "test": test_phase,
            "hana_crate_bands": tuple((band.start_ms, band.end_ms) for band in charts.hana_crate_bands) if run == "past" else (),
            "hana_compile_ms": charts.hana_compile_ms if run == "past" else 0}


class ProgramMemoryFeed:
    """Keep trace reads for this feed process."""

    def __init__(self, store: memory_trace.TraceStore) -> None:
        self.store: memory_trace.TraceStore = store
        self.live: dict[str, _LiveTraceRead] = {}
        self.past: dict[str, _ShapeHistory] = {}

    def _read_live(self, reservation_id: str) -> memory_trace.MemoryTrace | None:
        if re.fullmatch(r"[A-Za-z0-9_-]+", reservation_id) is None:
            return None
        path = self.store.root / "live" / f"{reservation_id}.jsonl"
        previous = self.live.pop(reservation_id, None)
        try:
            with path.open("rb") as stream:
                stamp = _TraceFileStamp.from_stat(os.fstat(stream.fileno()))
                if stamp.size > self.store.policy.max_bytes_per_run:
                    return None
                if previous is not None and previous.stamp.identity == stamp.identity:
                    if previous.stamp == stamp:
                        self.live[reservation_id] = previous
                        return previous.trace
                    if (stamp.size > previous.stamp.size
                            and isinstance(previous.trace.state, (memory_trace.TraceRecording, memory_trace.TraceTailIncomplete))):
                        _ = stream.seek(previous.offset)
                        tail = stream.read(stamp.size - previous.offset)
                        complete = tail.rfind(b"\n") + 1
                        trace = previous.trace.read_body(BytesIO(tail), self.store.policy)
                        if _trace_file_stamp(path) == stamp:
                            self.live[reservation_id] = _LiveTraceRead(stamp, previous.offset + complete, trace)
                            return trace
                trace = self.store.read_live(reservation_id)
                if isinstance(trace, memory_trace.TraceUnavailable):
                    return None
                offset = stamp.size
                if isinstance(trace.state, memory_trace.TraceTailIncomplete):
                    _ = stream.seek(0)
                    offset = stream.read(stamp.size).rfind(b"\n") + 1
                if _trace_file_stamp(path) == stamp:
                    self.live[reservation_id] = _LiveTraceRead(stamp, offset, trace)
                return trace
        except (OSError, ValueError, RecursionError):
            return None

    def _peak_run(self, live: memory_trace.TraceHeader, now_ms: int, failed_scans: set[str]) -> _PastRun | None:
        """Return the run of this shape with the highest memory peak inside the age limit."""
        key = live.shape_key
        if key in failed_scans:
            return None
        cutoff = now_ms - self.store.policy.past_run_max_age_days * 86_400_000
        folder = _trace_file_stamp(self.store.shape_folder(key))
        history = self.past.get(key, _ShapeHistory(None, frozenset(), ()))
        if history.folder != folder:
            try:
                files = self.store.finished_files(key, ended_since_ms=cutoff)
            except OSError as error:
                failed_scans.add(key)
                print(f"builds: cannot scan {self.store.shape_folder(key)}: {error}", file=sys.stderr)
                return None
            # A removed peak can expose an older run that the cache discarded.
            if any(run.ended_at_ms >= cutoff and run.file not in files for run in history.runs):
                runs, failed = self._rising_peaks(key, files, ())
            else:
                runs, failed = self._rising_peaks(key, files - history.files, history.runs)
            # The next refresh reads the failed files again.
            history = self.past[key] = _ShapeHistory(None if failed else folder, files - failed, runs)
        return next((run for run in reversed(history.runs)
                     if run.ended_at_ms >= cutoff and run.file.reservation_id != live.reservation_id), None)

    def _rising_peaks(self, key: str, unread: Iterable[memory_trace.SealedTraceFile], runs: tuple[_PastRun, ...]
                      ) -> tuple[tuple[_PastRun, ...], frozenset[memory_trace.SealedTraceFile]]:
        """Read each new file one time. Drop each run that a newer run with the same or a higher peak replaces.

        Return the runs and the files that this process could not read.
        """
        rising: list[_PastRun] = []
        failed: set[memory_trace.SealedTraceFile] = set()
        highest = -1
        for entry in sorted((*unread, *runs), key=lambda entry: entry.ended_at_ms, reverse=True):
            try:
                run = entry if isinstance(entry, _PastRun) else self._read_past_run(entry, key, highest)
            except OSError:
                assert isinstance(entry, memory_trace.SealedTraceFile)
                failed.add(entry)
                continue
            if run is not None and run.peak_bytes > highest:
                rising.append(run)
                highest = run.peak_bytes
        return tuple(rising), frozenset(failed)

    def _read_past_run(self, file: memory_trace.SealedTraceFile, key: str, above_bytes: int) -> _PastRun | None:
        """Read a whole run and draw its chart when its peak is above this value."""
        trace = self.store.read_whole_run(file, key)
        # Without a test start, the tests of the run would show as compile memory.
        if trace is not None and trace.header.records_tests and isinstance(trace.test_start, memory_trace.TestNotStarted):
            return None
        if trace is None or (peak := trace.peak_bytes) is None or peak <= above_bytes:
            return None
        return _PastRun(file, trace.header.scope_started_at_ms, peak, _test_reserve_bytes(trace),
                        _program_memory_run(trace, self.store.policy, file.ended_at_ms, run="past"))

    def views(self, owners: Iterable[str | admission_records.RunningStep], reservations: ReservationsByOwner,
              now: float, local_host: str, *, refreshed_at: float) -> list[tuple[int, str, ProgramMemoryView]]:
        """Return the row index, the reservation id and the chart of each row that has a trace."""
        now_ms = int(now * 1000)
        refresh_ms = int(refreshed_at * 1000)
        active: set[str] = set()
        failed_scans: set[str] = set()
        views: list[tuple[int, str, ProgramMemoryView]] = []
        for index, owner in enumerate(owners):
            if isinstance(owner, admission_records.RunningStep):
                reservation_id = owner.trace_id
                gate_test = owner.step in GATE_STEPS
                need = 0
                started = owner.started_at
            else:
                entries = reservations.get(owner, ())
                if len(entries) != 1:
                    continue
                reservation, entry = entries[0]
                reservation_id = reservation.get("reservation_id", "")
                step = reservation["step"]
                job = reservation.get("job")
                gate_test = step in GATE_STEPS and job is not None and job.step in admission_records.GATE_CHART_JOBS
                if step not in MEMORY_CHART_STEPS and not gate_test:
                    continue
                if (not reservation.get("scoped", False) or not reservation_id
                        or admission_records.execution_host(entry.step, local_host) != local_host
                        or isinstance(entry.admitted_at, admission_records.AdmissionTimeNotRecorded)):
                    continue
                need = reservation["need"]
                started = entry.admitted_at
            active.add(reservation_id)
            live = self._read_live(reservation_id)
            if (live is None or live.header.compile_reserve_bytes != need
                    or not int(started * 1000) <= live.header.scope_started_at_ms <= now_ms):
                continue
            peak_run = self._peak_run(live.header, now_ms, failed_scans)
            test_reserve: ProgramMemoryReserve | None = None
            if (known := _test_reserve_bytes(live)) is not None:
                test_reserve = {"bytes": known, "source": "live"}
            elif (isinstance(live.test_start, memory_trace.TestNotStarted) and peak_run is not None
                  and peak_run.test_reserve_bytes is not None):
                test_reserve = {"bytes": peak_run.test_reserve_bytes, "source": "past"}
            view: ProgramMemoryView = {
                "live": (_program_memory_run(live, self.store.policy, refresh_ms, run="remote")
                         if isinstance(owner, admission_records.RunningStep)
                         else _program_memory_run(live, self.store.policy, now_ms, run="local")),
                "past": peak_run.run if peak_run is not None else None,
                "peak_run": {"kind": "saved", "started_at_ms": peak_run.started_at_ms} if peak_run is not None else None,
                "part_name": "Test" if gate_test else "Compile",
                "compile_reserve": {"bytes": need, "source": "live"} if need else None,
                "test_reserve": test_reserve}
            if isinstance(owner, admission_records.RunningStep) and not owner.mac_placement:
                view["whole_machine"] = True
            views.append((index, reservation_id, view))
        self.live = {key: value for key, value in self.live.items() if key in active}
        return views


def write_chart(folder: Path, reservation_id: str, view: ProgramMemoryView) -> str:
    """Write the chart of a run when it changed. Return its path in the page folder. One feed owns the chart folder."""
    name = f"{CHART_FOLDER}/{reservation_id}.json"
    path, content = folder / name, json.dumps(view).encode()
    try:
        if path.read_bytes() == content:
            return name
    except FileNotFoundError:
        pass
    write_rebuildable_locked_atomic(path, content, mode=0o644)
    return name


def remove_other_charts(folder: Path, named: Collection[str]) -> None:
    """Remove each chart file that the published page data does not name."""
    for path in (folder / CHART_FOLDER).glob("*"):
        if f"{CHART_FOLDER}/{path.name}" not in named:
            try:
                path.unlink(missing_ok=True)
            except OSError as error:
                print(f"builds: cannot remove a program memory chart: {error}", file=sys.stderr)


def configured_feed() -> ProgramMemoryFeed | None:
    policy = memory_trace.read_policy()
    if isinstance(policy, memory_trace.MemoryTracePolicy):
        return ProgramMemoryFeed(memory_trace.TraceStore(buildlog_root() / "admission" / "memory_traces", policy))
    return None
