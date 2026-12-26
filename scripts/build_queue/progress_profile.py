"""Capture phase counters and anonymous memory in five-percent bins."""
from __future__ import annotations

from collections.abc import Callable, Iterable
from contextlib import nullcontext
from dataclasses import dataclass, field, replace
import hashlib
import json
import math
import os
from pathlib import Path
import re
import time
from typing import BinaryIO, Final, cast

from scripts.lib.atomic_file import atomic_sample
from scripts.lib import conf
from scripts.lib.proc_text import read_proc_text as _read_proc_text
from scripts.buildlog import parse
from scripts.build_queue.snapshot_codec import parse_snapshot_value, snapshot_value

# The (suite, module) of the gate job that only checks types.
TYPE_CHECK_JOB: Final = ("types", "basedpyright")


@dataclass(frozen=True)
class TokenWait:
    """A test step built its tests and waits for jobserver tokens to run them."""
    tokens: int


@dataclass(frozen=True)
class NoTokenWait:
    """The progress counter has no token wait."""


@dataclass(frozen=True)
class NoCounter:
    """The reason explains the absent progress counter and any token wait."""
    reason: str = "no current counter"
    # The counter union stays stable for pinned clients; a token wait is this optional field.
    token_wait: TokenWait | NoTokenWait = NoTokenWait()


TOKEN_WAIT_REASON = "waiting for jobserver tokens"
TOKEN_WAIT_LINE = re.compile(r"\bnextest: waiting for (\d+) more jobserver tokens\b")


def token_wait(counter: ProgressCounter | NoCounter) -> TokenWait | NoTokenWait:
    return counter.token_wait if isinstance(counter, NoCounter) else NoTokenWait()


def token_wait_line(tokens: int) -> str:
    """Print the wait line that CounterParser reads as a token wait."""
    return f"nextest: waiting for {tokens} more jobserver tokens"


@dataclass(frozen=True)
class ProgressCounter:
    """The counter holds a phase and its completed and total work counts."""
    phase: str
    done: int
    total: int

    def __post_init__(self) -> None:
        if not self.phase or self.total <= 0 or not 0 <= self.done <= self.total:
            raise ValueError("invalid progress counter")

    @property
    def percent(self) -> float:
        return 100 * self.done / self.total


@dataclass(frozen=True)
class NoMatchingProfile:
    """The reason explains why no memory profile matches."""
    reason: str = "no matching anonymous profile"


@dataclass(frozen=True)
class UnmeasuredBin:
    """This progress bin has no measured memory value."""


@dataclass(frozen=True)
class ConfiguredProfileRank:
    """Profile selection uses the configured rank."""


CONFIGURED_PROFILE_RANK = ConfiguredProfileRank()


def profile_rank(rank: int | ConfiguredProfileRank = CONFIGURED_PROFILE_RANK) -> int:
    return conf.read("build_admission").whole("progress_profile_rank") if isinstance(rank, ConfiguredProfileRank) else rank


@dataclass(frozen=True)
class ConfiguredPeakShare:
    """Peak selection uses the configured share."""


CONFIGURED_PEAK_SHARE = ConfiguredPeakShare()


def peak_share_percent(share: int | ConfiguredPeakShare = CONFIGURED_PEAK_SHARE) -> int:
    return conf.read("build_admission").whole("peak_history_share_percent") if isinstance(share, ConfiguredPeakShare) else share


def ranked_peak(values: list[int], floor: int, *,
                share_percent: int | ConfiguredPeakShare = CONFIGURED_PEAK_SHARE) -> int:
    """Select a descending rank above the configured share, with a minimum rank."""
    share_rank = len(values) * peak_share_percent(share_percent) // 100 + 1
    rank = min(len(values), max(floor, share_rank))
    values.sort()
    return values[len(values) - rank]


@dataclass(frozen=True)
class ScopeReading:
    """The memory reading comes from this scope directory."""
    directory: Path


@dataclass(frozen=True)
class ProcessTreeReading:
    """The memory reading comes from these process identifiers."""
    pids: tuple[int, ...]


@dataclass(frozen=True)
class ReadingSourceNotRecorded:
    """The reason explains why the reading source was not recorded."""
    reason: str = "reading source not recorded"


ReadingSource = ScopeReading | ProcessTreeReading | ReadingSourceNotRecorded


@dataclass(frozen=True)
class ProcessCommandUnavailable:
    """The reason explains why the process command is unavailable."""
    reason: str


@dataclass(frozen=True)
class ProcessRssAnonUnavailable:
    """The reason explains why the process anonymous resident memory is unavailable."""
    reason: str


@dataclass(frozen=True)
class ProfileProcess:
    """The process evidence holds its identifier, command, and anonymous resident memory."""
    pid: int
    command: tuple[str, ...] | ProcessCommandUnavailable
    rss_anon: int | ProcessRssAnonUnavailable


@dataclass(frozen=True)
class PeakProcessesNotRecorded:
    """The reason explains why peak process evidence was not recorded."""
    reason: str = "process evidence not recorded"


@dataclass(frozen=True)
class PeakProcesses:
    """The peak evidence holds its phase, bin, anonymous bytes, and processes."""
    phase: str
    bin: int
    anonymous_bytes: int
    processes: tuple[ProfileProcess, ...]


READING_SOURCE_NOT_RECORDED = ReadingSourceNotRecorded()
PEAK_PROCESSES_NOT_RECORDED = PeakProcessesNotRecorded()


def read_processes(pids: Iterable[int], proc: Path) -> tuple[ProfileProcess, ...]:
    """Read process evidence only when the caller records a new peak."""
    result: list[ProfileProcess] = []
    for pid in sorted(pids):
        directory = proc / str(pid)
        try:
            command: tuple[str, ...] | ProcessCommandUnavailable = tuple(
                part for part in _read_proc_text(directory / "cmdline").split("\0") if part)
        except OSError as error:
            command = ProcessCommandUnavailable(str(error))
        try:
            status = directory / "status"
            fields = next((line.split() for line in _read_proc_text(status).splitlines() if line.startswith("RssAnon:")),
                          list[str]())
            rss_anon: int | ProcessRssAnonUnavailable = int(fields[1]) * 1024
        except (OSError, UnicodeError, ValueError, IndexError) as error:
            rss_anon = ProcessRssAnonUnavailable(str(error))
        result.append(ProfileProcess(pid, command, rss_anon))
    return tuple(result)


def _no_peak_processes() -> PeakProcessesNotRecorded:
    return PeakProcessesNotRecorded("process evidence not supplied")


@dataclass(frozen=True)
class PhaseProfile:
    """The phase profile holds measured or unmeasured memory bins."""
    phase: str
    bins: tuple[int | UnmeasuredBin, ...]

    def __post_init__(self) -> None:
        if len(self.bins) != BINS or any(isinstance(value, int) and value < 0 for value in self.bins):
            raise ValueError("invalid phase profile")


@dataclass(frozen=True)
class ProgressProfile:
    """The memory profile holds the ordered phase profiles."""
    phases: tuple[PhaseProfile, ...]


@dataclass(frozen=True)
class WindowPeak:
    """The window holds a peak byte count and progress lookahead percentage."""
    bytes: int
    lookahead_percent: float


BINS = 20
GATE_FIRST_PASS = "suites:1"
FRAME_SPLIT = re.compile(r"[\r\n]")
PHASE_END = re.compile(r"\bFinished\b|\bSummary\b|Blocking waiting for")
CARGO_COUNTER = re.compile(r"\b(?:Building|Checking|Compiling)\s+\[[^\]]*\]\s*(\d+)\s*/\s*(\d+)")
TEST_COUNTER = re.compile(r"\b(?:" + "|".join(sorted(parse.PASSED | parse.TIMED_OUT | {"FAIL"})) + r")\b.*?\(\s*(\d+)\s*/\s*(\d+)\s*\)")
TEST_START = re.compile(r"\bStarting\s+(\d+)\s+tests?\b")
TEST_BAR = re.compile(r"\bRunning\s+\[[^\]]*\].*?\b(\d+)\s*/\s*(\d+)\s*:")


@dataclass(frozen=True)
class CompilingCrateUnavailable:
    pass


@dataclass(frozen=True)
class TraceFrames:
    """Keep the facts from complete Cargo and nextest output frames."""
    last_compiling: str | CompilingCrateUnavailable = CompilingCrateUnavailable()
    test_started: bool = False
    test_completed: bool = False

    def observe(self, frame: str, *, phase_allowed: bool = True) -> TraceFrames:
        frame = frame.lstrip()
        if frame.startswith("Compiling ") and (crate := parse.CRATE.match(frame)):
            return replace(self, last_compiling=crate["crate"])
        if not phase_allowed:
            return self
        if not self.test_started and (frame.startswith("Nextest run ID") or TEST_START.match(frame)):
            return replace(self, test_started=True)
        if not self.test_completed and parse.SUMMARY.match(frame):
            return replace(self, test_completed=True)
        return self


@dataclass(frozen=True)
class TraceFramesNotTracked:
    pass


@dataclass
class CounterParser:
    """The parser retains counts, the current counter, and incomplete output text."""
    counts: dict[str, int] = field(default_factory=dict)
    current: ProgressCounter | NoCounter = field(default_factory=NoCounter)
    previous_kind: str = ""
    tail: str = ""
    trace_frames: TraceFrames | TraceFramesNotTracked = TraceFramesNotTracked()
    tail_phase_allowed: bool = True

    def consume(self, text: str, *, complete: bool = True, phase_allowed: bool = True) -> ProgressCounter | NoCounter:
        first_phase_allowed = phase_allowed and (not self.tail or self.tail_phase_allowed)
        frames = FRAME_SPLIT.split(self.tail + text)
        self.tail = "" if complete else frames.pop()[-65536:]
        self.tail_phase_allowed = phase_allowed and (bool(frames) or first_phase_allowed)
        for index, frame in enumerate(frames):
            frame = parse.ANSI.sub("", frame)
            if isinstance(self.trace_frames, TraceFrames):
                self.trace_frames = self.trace_frames.observe(
                    frame, phase_allowed=first_phase_allowed if index == 0 else phase_allowed)
            match = CARGO_COUNTER.search(frame)
            kind = "build"
            starting = False
            if match is None:
                kind = "test"
                match = TEST_COUNTER.search(frame) or TEST_BAR.search(frame)
            if match is None:
                match = TEST_START.search(frame)
                starting = True
            if match is None:
                wait = TOKEN_WAIT_LINE.search(frame)
                if wait is not None:
                    self.current = NoCounter(TOKEN_WAIT_REASON, TokenWait(int(wait[1])))
                    self.previous_kind = ""
                elif PHASE_END.search(frame) or frame.strip() and isinstance(token_wait(self.current), TokenWait):
                    # The first line after the wait line reports the tokens taken.
                    self.current = NoCounter("phase ended or waiting")
                    self.previous_kind = ""
                continue
            done, total = ((0, int(match[1])) if starting else (int(match[1]), int(match[2])))
            if total <= 0 or done > total:
                self.current = NoCounter("invalid counter")
                continue
            if (kind != self.previous_kind or isinstance(self.current, ProgressCounter)
                    and (done < self.current.done or total != self.current.total)):
                self.counts[kind] = self.counts.get(kind, 0) + 1
            self.current = ProgressCounter(f"{kind}:{self.counts[kind]}", done, total)
            self.previous_kind = kind
        if not complete and self.tail:
            preview = CounterParser(self.counts.copy(), self.current, self.previous_kind)
            return preview.consume(self.tail)
        return self.current


def parse_progress(text: str) -> ProgressCounter | NoCounter:
    """Treat a reset or a return to compilation as a new phase."""
    return CounterParser().consume(text)


def window_peak(profile: ProgressProfile | NoMatchingProfile, counter: ProgressCounter | NoCounter,
                lookahead_percent: float) -> WindowPeak | NoMatchingProfile:
    """Cross cargo phases, stop after the gate first pass, and require measured bins."""
    if isinstance(profile, NoMatchingProfile):
        return profile
    if isinstance(counter, NoCounter):
        return NoMatchingProfile(counter.reason)
    if not math.isfinite(lookahead_percent) or not 0 < lookahead_percent <= 100:
        raise ValueError("invalid progress look-ahead")
    phases = [phase.phase for phase in profile.phases]
    if counter.phase not in phases:
        return NoMatchingProfile("phase reset or unmatched phase")
    remaining = lookahead_percent
    at = counter.percent
    peak = 0
    for phase in profile.phases[phases.index(counter.phase):]:
        end = min(100.0, at + remaining)
        first = bin_index(at)
        last = bin_index(end)
        for value in phase.bins[first:last + 1]:
            if isinstance(value, UnmeasuredBin):
                return NoMatchingProfile("unmeasured progress window")
            peak = max(peak, value)
        remaining -= end - at
        if remaining <= 0 or phase.phase == GATE_FIRST_PASS:
            break
        at = 0
    return WindowPeak(peak, lookahead_percent)


def bin_index(percent: float) -> int:
    return min(BINS - 1, int(percent * BINS // 100))


@dataclass
class ProfileRecorder:
    """The recorder holds memory samples by phase and progress bin."""
    phases: dict[str, list[int | UnmeasuredBin]] = field(default_factory=dict)

    def observe(self, counter: ProgressCounter | NoCounter, anonymous_bytes: int) -> bool:
        if isinstance(counter, NoCounter):
            return False
        bins = self.phases.setdefault(counter.phase, [UnmeasuredBin()] * BINS)
        index = bin_index(counter.percent)
        previous = bins[index]
        if isinstance(previous, int) and previous >= anonymous_bytes:
            return False
        bins[index] = anonymous_bytes
        return True

    def profile(self) -> ProgressProfile:
        return ProgressProfile(tuple(PhaseProfile(name, tuple(bins)) for name, bins in self.phases.items()))


def merge_profiles(profiles: Iterable[ProgressProfile], rank: int | ConfiguredProfileRank = CONFIGURED_PROFILE_RANK, *,
                   share_percent: int | ConfiguredPeakShare = CONFIGURED_PEAK_SHARE
                   ) -> ProgressProfile | NoMatchingProfile:
    """Keep phase order and select the configured highest run in each bin."""
    selected_rank = profile_rank(rank)
    selected_share = peak_share_percent(share_percent)
    recorder = ProfileRecorder()
    samples: dict[tuple[str, int], list[int]] = {}
    before: dict[str, set[str]] = {}
    for profile in profiles:
        previous: list[str] = []
        run_samples: dict[tuple[str, int], int] = {}
        for phase in profile.phases:
            before.setdefault(phase.phase, set()).update(previous)
            previous.append(phase.phase)
            for index, value in enumerate(phase.bins):
                if isinstance(value, int):
                    key = (phase.phase, index)
                    run_samples[key] = max(value, run_samples.get(key, 0))
            _ = recorder.phases.setdefault(phase.phase, [UnmeasuredBin()] * BINS)
        for key, value in run_samples.items():
            samples.setdefault(key, []).append(value)
    if not before:
        return NoMatchingProfile()
    for (phase, index), values in samples.items():
        recorder.phases[phase][index] = ranked_peak(values, selected_rank, share_percent=selected_share)
    for name, predecessors in before.items():
        kind, separator, number = name.rpartition(":")
        if separator and number.isdecimal():
            predecessors.update(other for other in before if other.rpartition(":")[0] == kind
                and other.rpartition(":")[2].isdecimal() and int(other.rpartition(":")[2]) < int(number))
    ordered: dict[str, list[int | UnmeasuredBin]] = {}
    while before:
        ready = sorted(name for name, predecessors in before.items() if predecessors <= ordered.keys())
        if not ready:
            return NoMatchingProfile("conflicting phase order")
        for name in ready:
            ordered[name] = recorder.phases[name]
            del before[name]
    recorder.phases = ordered
    return recorder.profile()


def profile_key(parts: tuple[object, ...]) -> str:
    return hashlib.sha256(json.dumps(parts, separators=(",", ":")).encode()).hexdigest()


@dataclass(frozen=True)
class RecordedProfile:
    """The saved profile holds its time, reading source, and peak process evidence."""
    profile: ProgressProfile
    at: float
    reading_source: ReadingSource = ReadingSourceNotRecorded()
    peak_processes: PeakProcesses | PeakProcessesNotRecorded = PeakProcessesNotRecorded()


def save_profile(path: Path, profile: ProgressProfile, at: float, *,
                 reading_source: ReadingSource = READING_SOURCE_NOT_RECORDED,
                 peak_processes: PeakProcesses | PeakProcessesNotRecorded = PEAK_PROCESSES_NOT_RECORDED) -> None:
    """Publish attributed anonymous samples in the tagged record format; the modification time is the record's time."""
    atomic_sample(path, json.dumps({"measurement": "attributed_anonymous",
        "record": snapshot_value(RecordedProfile(profile, at, reading_source, peak_processes))}, separators=(",", ":")))
    # The history sweep compares this time with the end time of the record.
    os.utime(path, (at, at))


def read_profile_record(path: Path) -> RecordedProfile | NoMatchingProfile:
    try:
        raw = cast(object, json.loads(path.read_text()))
        if isinstance(raw, dict):
            envelope = cast(dict[str, object], raw)
            if envelope.get("measurement") == "attributed_anonymous":
                return cast(RecordedProfile, parse_snapshot_value(envelope.get("record"), RecordedProfile))
    except (OSError, ValueError, TypeError):
        pass
    return NoMatchingProfile()


@dataclass(frozen=True)
class HistoryEntry:
    """Keep only what the history merge reads; a peak process list can hold megabytes."""
    profile: ProgressProfile
    at: float


# save_profile writes the profile and the time before the peak process list, which can hold megabytes.
_RECORD_START = '{"measurement":"attributed_anonymous","record":{"kind":"RecordedProfile","profile":'
_RECORD_TIME = ',"at":'
_RECORD_HEAD_CHARACTERS = 65536


def _read_record_head(text: str) -> HistoryEntry | NoMatchingProfile:
    """Decode the profile and the time from the start of a record; a different layout gives no match."""
    if not text.startswith(_RECORD_START):
        return NoMatchingProfile()
    decoder = json.JSONDecoder()
    try:
        profile, end = cast(tuple[object, int], decoder.raw_decode(text, len(_RECORD_START)))
        if not text.startswith(_RECORD_TIME, end):
            return NoMatchingProfile()
        at, end = cast(tuple[object, int], decoder.raw_decode(text, end + len(_RECORD_TIME)))
        # A number at the end of the text can be incomplete.
        if end == len(text):
            return NoMatchingProfile()
        return HistoryEntry(cast(ProgressProfile, parse_snapshot_value(profile, ProgressProfile)),
                            cast(float, parse_snapshot_value(at, float)))
    except (ValueError, TypeError):
        return NoMatchingProfile()


def read_history_entry(path: Path) -> HistoryEntry | NoMatchingProfile:
    """Read a record's profile and time without the peak process list."""
    try:
        with path.open() as source:
            text = source.read(_RECORD_HEAD_CHARACTERS)
            if isinstance(head := _read_record_head(text), HistoryEntry):
                return head
            raw = cast(object, json.loads(text + source.read()))
        if isinstance(raw, dict):
            envelope = cast(dict[str, object], raw)
            record = envelope.get("record")
            if envelope.get("measurement") == "attributed_anonymous" and isinstance(record, dict):
                fields = cast(dict[str, object], record)
                if fields.get("kind") == "RecordedProfile":
                    return HistoryEntry(cast(ProgressProfile, parse_snapshot_value(fields.get("profile"), ProgressProfile)),
                                        cast(float, parse_snapshot_value(fields.get("at"), float)))
    except (OSError, ValueError, TypeError):
        pass
    return NoMatchingProfile()


def read_profile(path: Path, cutoff: float) -> ProgressProfile | NoMatchingProfile:
    record = read_profile_record(path)
    return record.profile if isinstance(record, RecordedProfile) and record.at >= cutoff else NoMatchingProfile()


def progress_path(sidecar: Path, suffix: str) -> Path:
    return sidecar.with_suffix(".progress." + suffix)


def written_since(stat: os.stat_result, scope_started_at: float) -> bool:
    return stat.st_mtime >= scope_started_at


def publish_counter(sidecar: Path, counter: ProgressCounter) -> None:
    atomic_sample(progress_path(sidecar, "json"), json.dumps(snapshot_value(counter), separators=(",", ":")))


def clear_counter(sidecar: Path) -> None:
    progress_path(sidecar, "json").unlink(missing_ok=True)


def read_counter(sidecar: Path) -> ProgressCounter | NoCounter:
    try:
        return cast(ProgressCounter, parse_snapshot_value(
            cast(object, json.loads(progress_path(sidecar, "json").read_text())), ProgressCounter))
    except (OSError, ValueError, TypeError):
        return NoCounter()


@dataclass
class CaptureCursor:
    """The cursor holds a capture file identity, read offset, parser, and current result."""
    identity: tuple[int, int]
    offset: int = 0
    parser: CounterParser = field(default_factory=CounterParser)
    result: ProgressCounter | NoCounter = field(default_factory=NoCounter)
    caught_up: bool = False
    phase_offset: int = 0


@dataclass(frozen=True)
class NoTraceCapture:
    pass


@dataclass(frozen=True)
class TraceCaptureReading:
    frames: TraceFrames
    counter: ProgressCounter | NoCounter
    caught_up: bool


@dataclass(frozen=True)
class RetainedTraceLog:
    path: Path
    stream: BinaryIO


_LOG_CHUNK_BYTES = 65536


@dataclass
class CaptureReader:
    """The reader retains capture cursors and paths used during the current pass."""
    root: Path
    touched: set[Path] = field(default_factory=set)
    cursors: dict[Path, CaptureCursor] = field(default_factory=dict)
    track_trace: bool = False
    retained: RetainedTraceLog | NoTraceCapture = field(default_factory=NoTraceCapture)
    scope_started_at: float | None = None
    resuming: bool = False

    def bind_trace_log(self, path: Path) -> None:
        """Keep the log open and record where phase evidence starts."""
        if self._retain_trace_log(path) and isinstance(retained := self.retained, RetainedTraceLog):
            try:
                _ = self._log_cursor(path, os.fstat(retained.stream.fileno()))
            except OSError:
                self.close_trace_log()

    def _log_cursor(self, path: Path, stat: os.stat_result) -> CaptureCursor:
        identity = (stat.st_dev, stat.st_ino)
        cursor = self.cursors.get(path)
        if cursor is None or cursor.identity != identity or stat.st_size < max(cursor.offset, cursor.phase_offset):
            skip_phase_prefix = self.resuming or (cursor is None and self.scope_started_at is not None
                                                    and not written_since(stat, self.scope_started_at))
            offset = max(0, stat.st_size - _LOG_CHUNK_BYTES) if self.resuming else 0
            cursor = CaptureCursor(identity, offset=offset, parser=CounterParser(
                trace_frames=TraceFrames() if self.track_trace else TraceFramesNotTracked()),
                phase_offset=stat.st_size if skip_phase_prefix else 0)
            self.cursors[path] = cursor
        return cursor

    def log_counter(self, path: Path, *, final: bool = False, replay_bytes: int = _LOG_CHUNK_BYTES
                    ) -> ProgressCounter | NoCounter:
        self.touched.add(path)
        try:
            retained = self.retained
            held = isinstance(retained, RetainedTraceLog) and retained.path == path
            if held and self.scope_started_at is not None:
                _ = self._retain_trace_log(path, refresh=True)
                retained = self.retained
            with (nullcontext(retained.stream) if isinstance(retained, RetainedTraceLog) and held
                  else path.open("rb")) as log:
                stat = os.fstat(log.fileno()) if self.track_trace else path.stat()
                cursor = self._log_cursor(path, stat)
                _ = log.seek(cursor.offset)
                while replay_bytes > 0:
                    # Keep compile details from the prefix. Skip its test markers.
                    prefix_bytes = cursor.phase_offset - cursor.offset
                    chunk_size = min(replay_bytes, _LOG_CHUNK_BYTES)
                    if prefix_bytes > 0:
                        chunk_size = min(chunk_size, prefix_bytes)
                    data = log.read(chunk_size)
                    cursor.offset += len(data)
                    replay_bytes -= len(data)
                    if self.track_trace and len(data) == chunk_size:
                        stat = os.fstat(log.fileno())
                    cursor.caught_up = cursor.offset >= stat.st_size
                    if data or final and cursor.caught_up:
                        cursor.result = cursor.parser.consume(data.decode(errors="replace"),
                                                              complete=final and cursor.caught_up,
                                                              phase_allowed=prefix_bytes <= 0)
                    if cursor.caught_up or len(data) < chunk_size:
                        break
            return cursor.result if cursor.caught_up else NoCounter("capture replay incomplete")
        except OSError:
            if self.track_trace and (cursor := self.cursors.get(path)) is not None:
                cursor.caught_up = False
            return NoCounter("capture unavailable")

    def counter(self, identities: dict[int, str], boot_id: str) -> ProgressCounter | NoCounter:
        """Read bounded capture increments after checking process birth identities."""
        found: list[ProgressCounter] = []
        try:
            accounts = tuple(self.root.iterdir())
        except OSError:
            return NoCounter()
        for account in accounts:
            if not account.name.isdecimal():
                continue
            try:
                registrations = tuple((account / "state/pids").iterdir())
            except OSError:
                continue
            for path in registrations:
                pid_text, separator, generation = path.name.partition(".")
                if not separator or not pid_text.isdecimal() or int(pid_text) not in identities:
                    continue
                try:
                    with path.open("rb") as source:
                        data = source.read(65537)
                    fields = data.split(b"\0")
                    if len(data) > 65536 or len(fields) < 7 or fields[0] != b"cargo-tile-v3":
                        continue
                    if (fields[1].decode() != generation or fields[2].decode() != boot_id
                            or fields[3].decode() != identities[int(pid_text)]):
                        continue
                    name = fields[4].decode()
                    if Path(name).name != name or name in (".", ".."):
                        continue
                    log_path = account / name
                    if self.track_trace and log_path in self.touched:
                        continue
                    counter = self.log_counter(log_path)
                    if isinstance(counter, ProgressCounter):
                        found.append(counter)
                except (OSError, UnicodeError, ValueError):
                    continue
        return found[0] if len(found) == 1 else NoCounter("missing or competing Cargo captures")


    def _retain_trace_log(self, path: Path, *, refresh: bool = False) -> bool:
        retained = self.retained
        if isinstance(retained, RetainedTraceLog) and retained.path == path:
            if not refresh:
                return True
            try:
                if os.path.samestat(path.stat(), os.fstat(retained.stream.fileno())):
                    return True
            except OSError:
                return True
        try:
            stream = path.open("rb")
        except OSError:
            return False
        self.close_trace_log()
        self.retained = RetainedTraceLog(path, stream)
        return True

    def _trace_reading(self, path: Path) -> TraceCaptureReading | NoTraceCapture:
        cursor = self.cursors.get(path)
        if cursor is None or isinstance(cursor.parser.trace_frames, TraceFramesNotTracked):
            return NoTraceCapture()
        return TraceCaptureReading(cursor.parser.trace_frames, cursor.parser.current, cursor.caught_up)

    def trace_log(self, path: Path, *, final: bool = False, replay_bytes: int = _LOG_CHUNK_BYTES
                  ) -> TraceCaptureReading | NoTraceCapture:
        """Keep one capture open so release can read output after unlink."""
        if not self._retain_trace_log(path):
            return NoTraceCapture()
        _ = self.log_counter(path, final=final, replay_bytes=replay_bytes)
        return self._trace_reading(path)

    def trace_terminal(self, identities: dict[int, str], boot_id: str) -> TraceCaptureReading | NoTraceCapture:
        """Read the single terminal capture that matches the scope's process identities."""
        self.touched.clear()
        _ = self.counter(identities, boot_id)
        if len(self.touched) == 1:
            path = next(iter(self.touched))
            reading = self._trace_reading(path) if self._retain_trace_log(path) else NoTraceCapture()
        else:
            reading = self.trace_tail() if not self.touched else NoTraceCapture()
        if isinstance(self.retained, RetainedTraceLog):
            self.touched.add(self.retained.path)
        self.end_pass()
        return reading

    def trace_tail(self, *, final: bool = False, replay_bytes: int = _LOG_CHUNK_BYTES
                   ) -> TraceCaptureReading | NoTraceCapture:
        if isinstance(self.retained, RetainedTraceLog):
            return self.trace_log(self.retained.path, final=final, replay_bytes=replay_bytes)
        return NoTraceCapture()

    def close_trace_log(self) -> None:
        if isinstance(self.retained, RetainedTraceLog):
            self.retained.stream.close()
            self.retained = NoTraceCapture()


    def end_pass(self) -> None:
        self.cursors = {path: cursor for path, cursor in self.cursors.items() if path in self.touched}
        self.touched.clear()

    def remove(self, sidecar: Path) -> None:
        _ = self.cursors.pop(progress_path(sidecar, "log"), None)


@dataclass
class PendingProfile:
    """The pending profile holds its path, recorder, changes, and reading evidence."""
    path: Path
    recorder: ProfileRecorder
    dirty: bool = False
    reading_source: ReadingSource = ReadingSourceNotRecorded()
    peak_processes: PeakProcesses | PeakProcessesNotRecorded = PeakProcessesNotRecorded()


@dataclass(frozen=True)
class MergedHistory:
    """The merged history holds its profile, oldest time, rank, and peak share."""
    profile: ProgressProfile | NoMatchingProfile
    oldest: float
    rank: int
    share_percent: int


def _key_folders(root: Path) -> list[Path]:
    """List the key folders by directory entry type, with no stat call for each folder."""
    try:
        with os.scandir(root) as entries:
            return [Path(entry.path) for entry in entries if entry.is_dir(follow_symlinks=False)]
    except FileNotFoundError:
        return []


@dataclass
class ProfileHistory:
    """The history holds active recorders and cached and merged profiles."""
    root: Path
    recorders: dict[tuple[str, str], PendingProfile] = field(default_factory=dict)
    cached: dict[Path, HistoryEntry | NoMatchingProfile] = field(default_factory=dict)
    merged: dict[str, MergedHistory] = field(default_factory=dict)
    # A time that is not after the oldest file of each key folder; the sweep skips a folder until this time ends.
    oldest_files: dict[str, float] = field(default_factory=dict)
    # The key folders of the last list, and the change time of the root before that list.
    folders: list[Path] = field(default_factory=list)
    folders_changed_at: int = -1
    # The .active files from an earlier service, by episode; finish reads no folder (one read here at start).
    leftover_active: dict[str, set[Path]] = field(init=False)

    def __post_init__(self) -> None:
        self.leftover_active = {}
        for directory in _key_folders(self.root):
            try:
                with os.scandir(directory) as entries:
                    names = [entry.name for entry in entries if entry.name.endswith(".active")]
            except FileNotFoundError:
                continue
            for name in names:
                self.leftover_active.setdefault(name.removesuffix(".active"), set()).add(directory / name)

    def _record(self, path: Path) -> HistoryEntry | NoMatchingProfile:
        if path not in self.cached:
            self.cached[path] = read_history_entry(path)
        return self.cached[path]

    def _history(self, key: str, cutoff: float, rank: int, share_percent: int) -> MergedHistory:
        profiles: list[ProgressProfile] = []
        oldest = math.inf
        directory = self.root / key
        for path in directory.glob("*"):
            if path.suffix not in (".json", ".active"):
                continue
            record = self._record(path)
            if not isinstance(record, HistoryEntry) or record.at < cutoff:
                path.unlink(missing_ok=True)
                _ = self.cached.pop(path, None)
                continue
            oldest = min(oldest, record.at)
            if path.suffix == ".json":
                profiles.append(record.profile)
        history = MergedHistory(merge_profiles(profiles, rank, share_percent=share_percent), oldest, rank, share_percent)
        self.merged[key] = history
        return history

    def prune(self, cutoff: float, sweep_seconds: float) -> None:
        """Remove expired files by their modification time until the sweep time ends; the sweep reads no record."""
        deadline = time.monotonic() + sweep_seconds
        for directory in self._current_folders():
            if self.oldest_files.get(directory.name, -math.inf) < cutoff:
                self._remove_expired(directory, cutoff)
                if time.monotonic() >= deadline:
                    return

    def _current_folders(self) -> list[Path]:
        """List the key folders again only after a folder was added to the root or removed from it."""
        try:
            changed_at = self.root.stat().st_mtime_ns
        except FileNotFoundError:
            changed_at = -1
        if changed_at != self.folders_changed_at:
            self.folders, self.folders_changed_at = _key_folders(self.root), changed_at
        return self.folders

    def _remove_expired(self, directory: Path, cutoff: float) -> None:
        oldest = math.inf
        try:
            with os.scandir(directory) as entries:
                saved = [(Path(entry.path), entry.stat(follow_symlinks=False).st_mtime) for entry in entries
                         if entry.name.endswith((".json", ".active"))]
        except FileNotFoundError:
            return
        for path, modified in saved:
            if modified >= cutoff:
                oldest = min(oldest, modified)
                continue
            path.unlink(missing_ok=True)
            _ = self.cached.pop(path, None)
            # The next placement that needs this key merges the files that remain.
            _ = self.merged.pop(directory.name, None)
        self.oldest_files[directory.name] = oldest

    def matching(self, key: str, cutoff: float, *, rank: int | ConfiguredProfileRank = CONFIGURED_PROFILE_RANK,
                 share_percent: int | ConfiguredPeakShare = CONFIGURED_PEAK_SHARE
                 ) -> ProgressProfile | NoMatchingProfile:
        selected_rank = profile_rank(rank)
        selected_share = peak_share_percent(share_percent)
        history = self.merged.get(key)
        if (history is None or history.oldest < cutoff or history.rank != selected_rank
                or history.share_percent != selected_share):
            history = self._history(key, cutoff, selected_rank, selected_share)
        return history.profile

    def observe(self, episode: str, key: str, counter: ProgressCounter | NoCounter,
                anonymous_bytes: int, at: float, *, reading_source: ReadingSource = READING_SOURCE_NOT_RECORDED,
                read_processes: Callable[[], tuple[ProfileProcess, ...] | PeakProcessesNotRecorded] = _no_peak_processes) -> None:
        if isinstance(counter, NoCounter):
            return
        identity = (episode, key)
        pending = self.recorders.get(identity)
        if pending is None:
            directory = self.root / key
            directory.mkdir(parents=True, exist_ok=True)
            active = directory / f"{episode}.active"
            recorder = ProfileRecorder()
            restored = read_profile_record(active)
            if isinstance(restored, RecordedProfile):
                recorder.phases = {phase.phase: list(phase.bins) for phase in restored.profile.phases}
            pending = PendingProfile(active, recorder)
            if isinstance(restored, RecordedProfile):
                pending.reading_source, pending.peak_processes = restored.reading_source, restored.peak_processes
            self.recorders[identity] = pending
        highest = max((value for phase in pending.recorder.phases.values() for value in phase if isinstance(value, int)), default=-1)
        if anonymous_bytes > highest:
            processes = read_processes()
            pending.reading_source = reading_source
            pending.peak_processes = (processes if isinstance(processes, PeakProcessesNotRecorded) else
                PeakProcesses(counter.phase, bin_index(counter.percent), anonymous_bytes, processes))
        changed = pending.recorder.observe(counter, anonymous_bytes)
        pending.dirty = pending.dirty or changed
        if pending.dirty:
            save_profile(pending.path, pending.recorder.profile(), at,
                reading_source=pending.reading_source, peak_processes=pending.peak_processes)
            pending.dirty = False
            _ = self.cached.pop(pending.path, None)
            if key in self.oldest_files:
                self.oldest_files[key] = min(self.oldest_files[key], at)
            history = self.merged.get(key)
            if history is not None:
                self.merged[key] = MergedHistory(history.profile, min(history.oldest, at), history.rank, history.share_percent)

    def finish(self, episode: str, at: float, cutoff: float) -> None:
        paths = set(self.leftover_active.get(episode, ()))
        paths.update(pending.path for identity, pending in self.recorders.items() if identity[0] == episode)
        for active in sorted(paths):
            key = active.parent.name
            identity = (episode, key)
            pending = self.recorders.get(identity)
            record = (RecordedProfile(pending.recorder.profile(), at, pending.reading_source, pending.peak_processes)
                      if pending is not None else read_profile_record(active))
            if isinstance(record, RecordedProfile):
                save_profile(active.with_suffix(".json"), record.profile, at,
                    reading_source=record.reading_source, peak_processes=record.peak_processes)
            active.unlink(missing_ok=True)
            _ = self.recorders.pop(identity, None)
            _ = self.cached.pop(active, None)
            _ = self.cached.pop(active.with_suffix(".json"), None)
            previous = self.merged.pop(key, None)
            if previous is not None:
                _ = self._history(key, cutoff, previous.rank, previous.share_percent)
        _ = self.leftover_active.pop(episode, None)
