"""Split tool calls into screenshot episodes and store their results."""

from __future__ import annotations

import hashlib
import json
import pickle
import os
import re
import tempfile
import sys
import time
from bisect import bisect_left, bisect_right
from collections.abc import Callable, Iterable, Iterator
from dataclasses import dataclass, replace
from datetime import datetime, timedelta
from heapq import merge
from pathlib import Path
from typing import BinaryIO, Literal, TextIO, cast

from scripts.lib.atomic_file import write_bytes_atomic
from scripts.shot_report.transcripts import (AttemptCountInferredFromImages, ExactAttemptCountFromOrderedCaptures,
                          CACHE_FORMAT_VERSION, EpisodeEvents, RecordWindows, ExactOrderedCaptureAttempts, FailedCapture, MeasuredHanaShotDuration, NamedCaptureView,
                          SelectedCaptureTarget, SuccessfulCapture, ToolCall, TranscriptToolEvent,
                          parsed_tool_event_category, release_cache_pages)

Method = Literal["by hand", "/hana_shot"]
ScreenshotSource = Literal[
    "mcp_brp", "bash_brp", "hana_shot", "grim", "spectacle", "screencapture", "import", "browser",
]
ScreenshotSources = frozenset[ScreenshotSource]
SURVEY_SOURCES = {"grim", "spectacle", "screencapture", "import", "browser"}
DEFAULT_SOURCES = frozenset({"mcp_brp", "bash_brp", "hana_shot", *SURVEY_SOURCES})
type GapCategory = Literal[
    "hana_shot", "retry", "other_brp", "builds_and_app_launches",
    "file_reads_searches_and_edits", "other_tool_calls", "agent_time", "unattributed",
]
GAP_CATEGORIES: tuple[GapCategory, ...] = (
    "hana_shot", "retry", "other_brp", "builds_and_app_launches",
    "file_reads_searches_and_edits", "other_tool_calls", "agent_time", "unattributed",
)


@dataclass(frozen=True)
class AttributedEpisodeGap:
    start: datetime
    end: datetime
    category: GapCategory

    @property
    def minutes(self) -> float:
        return (self.end - self.start).total_seconds() / 60


@dataclass(frozen=True)
class EpisodeTimeline:
    gaps: Iterable[AttributedEpisodeGap]


@dataclass(frozen=True)
class _StoredEpisodeGaps:
    """Read the ordered events only when the report needs the timeline."""

    start: datetime
    end: datetime
    calls: list[ToolCall]
    events: EpisodeEvents | RecordWindows

    def __iter__(self) -> Iterator[AttributedEpisodeGap]:
        return _episode_gaps(self.start, self.end, self.calls, self.events)


@dataclass(frozen=True)
class TimelineUnavailable:
    pass


@dataclass(frozen=True)
class ShotIdentity:
    value: str


ToolUseIdentity = tuple[str, str, str]
TranscriptIdentity = tuple[str, str, str]


@dataclass(frozen=True)
class TranscriptToolEventWindow:
    """Start-ordered tool events and overlap bounds for one transcript."""

    events: tuple[TranscriptToolEvent, ...]
    starts: tuple[datetime, ...]
    latest_relevant_ends: tuple[datetime, ...]


ToolEventsByTranscript = dict[TranscriptIdentity, TranscriptToolEventWindow]


@dataclass(frozen=True)
class MatchingEpisodeCall:
    call: ToolCall


@dataclass(frozen=True)
class NoMatchingEpisodeCall:
    pass


EpisodeCallMatch = MatchingEpisodeCall | NoMatchingEpisodeCall


@dataclass(frozen=True)
class OneCitedShot:
    attempts_before_first_kept_shot: int


@dataclass(frozen=True)
class SeveralCitedShots:
    attempts_before_first_kept_shot: int
    cited_attempt_count: int


@dataclass(frozen=True)
class NoneCited:
    pass


@dataclass(frozen=True)
class NoObservablePath:
    pass


@dataclass(frozen=True)
class LegacyEvidenceUnavailable:
    pass


KeptShotEvidence = OneCitedShot | SeveralCitedShots | NoneCited | NoObservablePath | LegacyEvidenceUnavailable


@dataclass(frozen=True)
class Episode:
    split: int
    agent: str
    project: str
    method: Method
    source: ScreenshotSources
    start: datetime
    end: datetime
    screenshot_count: int
    image_count: int
    hana_shot_call_count: int
    other_call_count: int
    transcript_path: str
    session_id: str
    kept_shot: KeptShotEvidence
    attempt_count_evidence: ExactAttemptCountFromOrderedCaptures | AttemptCountInferredFromImages = AttemptCountInferredFromImages()
    source_host: str = "local"
    timeline: EpisodeTimeline | TimelineUnavailable = TimelineUnavailable()

    @property
    def minutes(self) -> float:
        return (self.end - self.start).total_seconds() / 60


def _transcript_identity(event: TranscriptToolEvent) -> TranscriptIdentity:
    return event.source_host, event.transcript_path, event.session_id


def _latest_relevant_end(event: TranscriptToolEvent) -> datetime:
    if event.unfinished:
        return datetime.max.replace(tzinfo=event.start.tzinfo)
    return event.end


def _index_tool_events(tool_events: Iterable[TranscriptToolEvent]) -> ToolEventsByTranscript:
    grouped: dict[TranscriptIdentity, list[TranscriptToolEvent]] = {}
    for event in tool_events:
        grouped.setdefault(_transcript_identity(event), []).append(event)
    index: ToolEventsByTranscript = {}
    for identity, grouped_events in grouped.items():
        grouped_events.sort(key=lambda event: (event.start, event.end, event.name, event.tool_use_id))
        starts: list[datetime] = []
        latest_relevant_ends: list[datetime] = []
        latest_end: datetime | None = None
        for event in grouped_events:
            starts.append(event.start)
            event_end = _latest_relevant_end(event)
            latest_end = event_end if latest_end is None else max(latest_end, event_end)
            latest_relevant_ends.append(latest_end)
        index[identity] = TranscriptToolEventWindow(
            tuple(grouped_events), tuple(starts), tuple(latest_relevant_ends),
        )
    return index


def split_episodes(
    calls: Iterable[ToolCall], gap_seconds: int,
    counted_sources: set[str] | frozenset[str] = DEFAULT_SOURCES,
    tool_events: Iterable[TranscriptToolEvent] | EpisodeEvents | RecordWindows = (),
) -> list[Episode]:
    """Group calls within one transcript using the previous result time."""
    by_transcript: dict[tuple[str, str], list[ToolCall]] = {}
    for call in calls:
        if call.kind == "shot" and call.source not in counted_sources:
            continue
        if call.kind == "other" and call.source == "browser" and "browser" not in counted_sources:
            continue
        by_transcript.setdefault((call.transcript_path, call.session_id), []).append(call)

    events_by_transcript = tool_events if isinstance(tool_events, EpisodeEvents | RecordWindows) else _index_tool_events(tool_events)
    result: list[Episode] = []
    for transcript_calls in by_transcript.values():
        transcript_calls.sort(key=lambda call: (call.start, call.end))
        current: list[ToolCall] = []
        last_result: datetime | None = None
        for call in transcript_calls:
            if current and last_result is not None and (call.start - last_result).total_seconds() > gap_seconds:
                episode = _episode(current, gap_seconds, events_by_transcript)
                if episode is not None:
                    result.append(episode)
                current = []
            current.append(call)
            last_result = max(last_result, call.end) if last_result is not None else call.end
        if current:
            episode = _episode(current, gap_seconds, events_by_transcript)
            if episode is not None:
                result.append(episode)
    return sorted(result, key=lambda episode: (episode.start, episode.transcript_path))


def _episode(calls: list[ToolCall], gap_seconds: int,
             events_by_transcript: ToolEventsByTranscript | EpisodeEvents | RecordWindows) -> Episode | None:
    shots = [call for call in calls if call.kind == "shot"]
    if not shots:
        return None
    first = calls[0]
    method: Method = "/hana_shot" if any(call.source == "hana_shot" for call in shots) else "by hand"
    sources = cast(ScreenshotSources, frozenset(call.source for call in shots))
    cited_shots = [call for call in shots if call.cited_image_paths]
    exact = False
    if cited_shots:
        first_kept = cited_shots[0]
        before = sum(len(_capture_paths(call)) for call in shots[:shots.index(first_kept)])
        kept_indices = _cited_attempt_indices(first_kept)
        before += min(kept_indices) if kept_indices else 0
        cited_attempt_count = sum(len(_cited_attempt_indices(call)) for call in cited_shots)
        evidence: KeptShotEvidence = (OneCitedShot(before) if cited_attempt_count == 1
                                     else SeveralCitedShots(before, cited_attempt_count))
        exact = all(isinstance(call.attempt_evidence, ExactOrderedCaptureAttempts)
                    for call in shots[:shots.index(first_kept) + 1])
    elif any(call.image_paths for call in shots):
        evidence = NoneCited()
    else:
        evidence = NoObservablePath()
    end = max(call.end for call in shots)
    timeline = _episode_timeline(first.start, end, calls, events_by_transcript)
    return Episode(
        split=gap_seconds, agent=first.agent, project=first.project, method=method,
        source=sources, start=first.start, end=end,
        screenshot_count=len(shots), image_count=sum(call.image_count for call in shots),
        hana_shot_call_count=sum(call.source == "hana_shot" for call in shots),
        other_call_count=sum(call.kind == "other" for call in calls),
        transcript_path=first.transcript_path, session_id=first.session_id,
        kept_shot=evidence,
        attempt_count_evidence=(ExactAttemptCountFromOrderedCaptures() if exact else AttemptCountInferredFromImages()),
        source_host=first.source_host, timeline=timeline,
    )


def _tool_use_identity(transcript_path: str, session_id: str, tool_use_id: str,
                       start: datetime, end: datetime) -> ToolUseIdentity:
    stable_id = tool_use_id or f"{start.isoformat()}/{end.isoformat()}"
    return transcript_path, session_id, stable_id


def _call_key(call: ToolCall) -> ToolUseIdentity:
    return _tool_use_identity(call.transcript_path, call.session_id, call.tool_use_id, call.start, call.end)


def _event_key(event: TranscriptToolEvent) -> ToolUseIdentity:
    return _tool_use_identity(
        event.transcript_path, event.session_id, event.tool_use_id, event.start, event.end,
    )


def _command_shot_identities(command: str) -> set[ShotIdentity]:
    identities: set[ShotIdentity] = set()
    for option in ("target", "view"):
        match = re.search(rf"(?:^|\s)--{option}(?:=|\s+)(['\"]?)([^\s'\"]+)\1", command)
        if match is not None:
            identities.add(ShotIdentity(f"{option}:{match.group(2)}"))
    return identities


def _attempt_shot_identities(call: ToolCall, attempt: SuccessfulCapture | FailedCapture) -> set[ShotIdentity]:
    identities = _command_shot_identities(call.command)
    if isinstance(attempt.view, NamedCaptureView):
        identities.add(ShotIdentity("view:" + attempt.view.name))
    if isinstance(attempt.target, SelectedCaptureTarget):
        identities.add(ShotIdentity("target:" + attempt.target.selector))
    return identities


def _retry_call_keys(calls: list[ToolCall]) -> set[ToolUseIdentity]:
    needs_retry: set[ShotIdentity] = set()
    retries: set[ToolUseIdentity] = set()
    for call in sorted((item for item in calls if item.kind == "shot"), key=lambda item: (item.start, item.end)):
        prior_needs_retry = needs_retry.copy()
        if isinstance(call.attempt_evidence, ExactOrderedCaptureAttempts):
            for attempt in call.attempt_evidence.captures:
                identities = _attempt_shot_identities(call, attempt)
                if prior_needs_retry & identities:
                    retries.add(_call_key(call))
                cited_success = (isinstance(attempt, SuccessfulCapture)
                                 and bool(set(attempt.image_paths) & set(call.cited_image_paths)))
                if cited_success:
                    needs_retry.difference_update(identities)
                else:
                    needs_retry.update(identities)
        else:
            identities = _command_shot_identities(call.command)
            if needs_retry & identities:
                retries.add(_call_key(call))
            if call.cited_image_paths:
                needs_retry.difference_update(identities)
            else:
                needs_retry.update(identities)
    return retries


def _tool_category(event: TranscriptToolEvent, call_match: EpisodeCallMatch,
                   retry_keys: set[ToolUseIdentity]) -> GapCategory:
    if isinstance(call_match, MatchingEpisodeCall):
        call = call_match.call
        if _call_key(call) in retry_keys:
            return "retry"
        if call.source == "hana_shot":
            return "hana_shot"
        if call.source in {"mcp_brp", "bash_brp"}:
            return "other_brp"
    return event.category


def _matching_tool_events(start: datetime, end: datetime, calls: list[ToolCall],
                          index: ToolEventsByTranscript | EpisodeEvents | RecordWindows) -> Iterator[TranscriptToolEvent]:
    first = calls[0]
    if isinstance(index, EpisodeEvents | RecordWindows):
        yield from index.between(first.session_id, start, end)
        return
    window = index.get((first.source_host, first.transcript_path, first.session_id))
    if window is not None:
        first_relevant = bisect_right(window.latest_relevant_ends, start)
        after_window = bisect_left(window.starts, end)
        for position in range(first_relevant, after_window):
            event = window.events[position]
            if event.unfinished or event.end > start:
                yield event


def _ordered_events(start: datetime, end: datetime, calls: list[ToolCall],
                    index: ToolEventsByTranscript | EpisodeEvents | RecordWindows) -> Iterator[TranscriptToolEvent]:
    # A tool result and its call share a start time. Prefer the result at that time.
    pending = {_call_key(call) for call in calls}
    def observed() -> Iterator[TranscriptToolEvent]:
        for event in _matching_tool_events(start, end, calls, index):
            pending.discard(_event_key(event))
            yield event

    def fallback() -> Iterator[TranscriptToolEvent]:
        for call in calls:
            if call.end > start and call.start < end:
                yield TranscriptToolEvent(
                    call.start, call.end, call.session_id, call.transcript_path, call.agent,
                    call.source, parsed_tool_event_category(call.source, call.command), False,
                    call.source_host, tool_use_id=call.tool_use_id,
                )

    actual = ((event, True) for event in observed())
    inferred = ((event, False) for event in fallback())
    for event, recorded in merge(actual, inferred, key=lambda pair: pair[0].start):
        if recorded or _event_key(event) in pending:
            yield event


def _episode_timeline(start: datetime, end: datetime, calls: list[ToolCall],
                      events_by_transcript: ToolEventsByTranscript | EpisodeEvents | RecordWindows) -> EpisodeTimeline:
    if isinstance(events_by_transcript, EpisodeEvents | RecordWindows):
        return EpisodeTimeline(_StoredEpisodeGaps(start, end, calls, events_by_transcript))
    return EpisodeTimeline(tuple(_episode_gaps(start, end, calls, events_by_transcript)))


def _episode_gaps(start: datetime, end: datetime, calls: list[ToolCall],
                  events_by_transcript: ToolEventsByTranscript | EpisodeEvents | RecordWindows) -> Iterator[AttributedEpisodeGap]:
    if end <= start:
        return
    calls_by_key = {_call_key(call): call for call in calls}
    retry_keys = _retry_call_keys(calls)
    events = _ordered_events(start, end, calls, events_by_transcript)
    following = next(events, None)
    # A later event hides every earlier event that ends before it.
    active: list[TranscriptToolEvent] = []
    gap_start = start
    previous: GapCategory | None = None
    interval_start = start
    unfinished = False
    had_result = False
    while interval_start < end:
        while following is not None and following.start <= interval_start:
            stamp = following.start
            count = 0
            unfinished = False
            while following is not None and following.start == stamp:
                event = following
                following = next(events, None)
                count += 1
                if event.unfinished:
                    unfinished = count == 1
                    continue
                unfinished = False
                while active and active[-1].end <= event.end:
                    if active[-1].start == stamp and (active[-1].end, active[-1].name) >= (event.end, event.name):
                        break
                    _ = active.pop()
                if not active or active[-1].start != stamp:
                    active.append(event)
        while active and active[-1].end <= interval_start:
            _ = active.pop()
            had_result = True
        interval_end = min(end, following.start) if following is not None else end
        if active:
            interval_end = min(interval_end, active[-1].end)
        if unfinished:
            category: GapCategory = "unattributed"
        elif active:
            event = active[-1]
            call = calls_by_key.get(_event_key(event))
            call_match: EpisodeCallMatch = (MatchingEpisodeCall(call)
                                            if call is not None else NoMatchingEpisodeCall())
            category = _tool_category(event, call_match, retry_keys)
            if call is not None and isinstance(call.hana_shot_duration, MeasuredHanaShotDuration):
                measured_start = event.end - timedelta(milliseconds=call.hana_shot_duration.milliseconds)
                if interval_start < measured_start:
                    interval_end = min(interval_end, measured_start)
                    category = "unattributed"
        else:
            category = "agent_time" if had_result and following is not None else "unattributed"
        if previous is not None and previous != category:
            yield AttributedEpisodeGap(gap_start, interval_start, previous)
            gap_start = interval_start
        previous = category
        interval_start = interval_end
    if previous is not None:
        yield AttributedEpisodeGap(gap_start, end, previous)


def _capture_paths(call: ToolCall) -> tuple[tuple[str, ...], ...]:
    if isinstance(call.attempt_evidence, ExactOrderedCaptureAttempts):
        return tuple(attempt.image_paths for attempt in call.attempt_evidence.captures)
    paths = tuple((path,) for path in call.image_paths)
    if paths:
        return paths + tuple(() for _ in range(max(0, call.image_count - len(paths))))
    return tuple(() for _ in range(max(1, call.image_count)))


def _cited_attempt_indices(call: ToolCall) -> set[int]:
    attempts = _capture_paths(call)
    return {max((index for index, paths in enumerate(attempts) if path in paths), default=0)
            for path in call.cited_image_paths}


def _write_timeline(target: TextIO, timeline: EpisodeTimeline) -> None:
    _ = target.write("[")
    for number, gap in enumerate(timeline.gaps):
        if number:
            _ = target.write(", ")
        _ = target.write(json.dumps({"category": gap.category, "end": gap.end.isoformat(),
                                     "start": gap.start.isoformat()}))
        if sys.platform == "linux" and (number + 1) % 65_536 == 0:
            target.flush()
            os.fdatasync(target.fileno())
            release_cache_pages(target.fileno())
    _ = target.write("]")


def write_episodes(path: Path, episodes: Iterable[Episode]) -> None:
    """Replace the JSONL file after writing every episode to a sibling file."""
    path.parent.mkdir(parents=True, exist_ok=True)
    descriptor, temp_name = tempfile.mkstemp(prefix=f".{path.name}.", dir=path.parent)
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8") as target:
            for episode in episodes:
                _write_episode(target, episode)
        os.replace(temp_name, path)
    finally:
        if os.path.exists(temp_name):
            os.unlink(temp_name)


def _write_episode(target: TextIO, episode: Episode) -> None:
    record: dict[str, object] = {
        "split": episode.split,
        "agent": episode.agent,
        "project": episode.project,
        "method": episode.method,
        "source": sorted(episode.source),
        "start": episode.start.isoformat(),
        "end": episode.end.isoformat(),
        "screenshot_count": episode.screenshot_count,
        "image_count": episode.image_count,
        "hana_shot_call_count": episode.hana_shot_call_count,
        "other_call_count": episode.other_call_count,
        "transcript_path": episode.transcript_path,
        "session_id": episode.session_id,
        "source_host": episode.source_host,
        "kept_shot_state": _evidence_name(episode.kept_shot),
        "attempt_count_evidence_state": type(episode.attempt_count_evidence).__name__,
    }
    if isinstance(episode.timeline, EpisodeTimeline):
        record["timeline"] = None
    if isinstance(episode.kept_shot, (OneCitedShot, SeveralCitedShots)):
        record["attempts_before_first_kept_shot"] = episode.kept_shot.attempts_before_first_kept_shot
    if isinstance(episode.kept_shot, SeveralCitedShots):
        record["cited_attempt_count"] = episode.kept_shot.cited_attempt_count
    _ = target.write("{")
    for position, key in enumerate(sorted(record)):
        if position:
            _ = target.write(", ")
        _ = target.write(json.dumps(key) + ": ")
        if key == "timeline" and isinstance(episode.timeline, EpisodeTimeline):
            _write_timeline(target, episode.timeline)
        else:
            _ = target.write(json.dumps(record[key], sort_keys=True))
    _ = target.write("}\n")


_SPLITS = (300, 900)
_SEED_SOURCES = frozenset(("mcp_brp", "hana_shot"))
_EPISODE_VERSION = 4


@dataclass(frozen=True)
class _WrittenEpisode:
    summary: Episode
    offset: int
    length: int


@dataclass(frozen=True)
class _TranscriptEpisodes:
    key: bytes
    rows: list[_WrittenEpisode]
    seed: list[Episode]


@dataclass(frozen=True)
class _EpisodeIndex:
    output: tuple[int, int, int, int]
    digest: bytes
    records: dict[str, _TranscriptEpisodes]


def _output_identity(fd: int) -> tuple[int, int, int, int]:
    state = os.fstat(fd)
    return state.st_dev, state.st_ino, state.st_size, state.st_ctime_ns


def _copy_report_bytes(source: BinaryIO, target: BinaryIO, length: int, update_digest: Callable[[bytes], None]) -> None:
    # Release completed pages even when one episode spans many blocks.
    interval = 8 * 1024 * 1024
    while length:
        chunk = source.read(min(length, 256 * 1024))
        if not chunk:
            raise OSError("incomplete episode record")
        update_digest(chunk)
        _ = target.write(chunk)
        length -= len(chunk)
        if sys.platform == "linux" and target.tell() % interval < len(chunk):
            target.flush()
            os.fdatasync(target.fileno())
            release_cache_pages(target.fileno())
            release_cache_pages(source.fileno(), source.tell())


def _previous_report(path: Path, index: Path, snapshot: BinaryIO) -> dict[str, _TranscriptEpisodes]:
    try:
        data = index.read_bytes()
        if hashlib.sha256(data[32:]).digest() != data[:32]:
            return {}
        saved = cast(object, pickle.loads(data[32:]))
        with path.open("rb") as source:
            if not isinstance(saved, _EpisodeIndex) or saved.output != _output_identity(source.fileno()):
                return {}
            digest = hashlib.sha256()
            _copy_report_bytes(source, snapshot, saved.output[2], digest.update)
            snapshot.flush()
            if saved.digest == digest.digest():
                return saved.records
    except (OSError, ValueError, EOFError, ImportError, AttributeError, pickle.UnpicklingError):
        pass
    return {}


def _episode_key(events: EpisodeEvents, group: list[ToolCall], counted: set[str]) -> bytes:
    # Only a source that occurs in this transcript can change its split.
    zone = (os.environ.get("TZ"), time.tzname, time.timezone, time.altzone, time.daylight)
    inputs = (_EPISODE_VERSION, CACHE_FORMAT_VERSION, zone, events.path.name, events.signature,
              events.transcript, events.agent, events.host, _SPLITS, sorted(_SEED_SOURCES),
              sorted(counted.intersection(call.source for call in group)))
    digest = hashlib.sha256(repr(inputs).encode())
    for call in group:
        # Include the result of timing, citation and project attribution across transcripts.
        digest.update(repr(call).encode())
    return digest.digest()


def _write_record(target: TextIO, key: bytes, events: EpisodeEvents, group: list[ToolCall],
                  counted: set[str]) -> _TranscriptEpisodes:
    rows: list[_WrittenEpisode] = []
    with events.windows() as windows:
        for gap in _SPLITS:
            for episode in split_episodes(group, gap, counted, windows):
                offset = target.tell()
                _write_episode(target, episode)
                rows.append(_WrittenEpisode(replace(episode, timeline=TimelineUnavailable()), offset, target.tell() - offset))
        # The baseline uses only durations. It never consumes a timeline.
        seed = [call for call in group if call.agent == "Claude" and call.source in (*_SEED_SOURCES, "brp")]
        baseline = [replace(episode, timeline=TimelineUnavailable())
                    for episode in split_episodes(seed, _SPLITS[0], _SEED_SOURCES, windows)]
    return _TranscriptEpisodes(key, rows, baseline)


def _publish_rows(path: Path, rows: list[_WrittenEpisode], changed: set[str], fresh: BinaryIO,
                  snapshot: BinaryIO, records: dict[str, _TranscriptEpisodes]) -> _EpisodeIndex:
    digest = hashlib.sha256()
    descriptor, temp_name = tempfile.mkstemp(prefix=f".{path.name}.", dir=path.parent)
    try:
        with os.fdopen(descriptor, "wb") as target:
            for row in rows:
                source = fresh if row.summary.transcript_path in changed else snapshot
                _ = source.seek(row.offset)
                _copy_report_bytes(source, target, row.length, digest.update)
            target.flush()
            os.replace(temp_name, path)
            return _EpisodeIndex(_output_identity(target.fileno()), digest.digest(), records)
    finally:
        Path(temp_name).unlink(missing_ok=True)


def write_scan_episodes(path: Path, groups: dict[str, list[ToolCall]], counted: set[str],
                        events: dict[str, EpisodeEvents]) -> tuple[list[Episode], list[Episode]]:
    """Reuse ranges of the last complete report. Stage only the records that changed."""
    index = path.with_suffix(".index")
    current: dict[str, _TranscriptEpisodes] = {}
    changed: set[str] = set()
    with (tempfile.TemporaryFile(mode="w+", encoding="utf-8", dir=path.parent) as fresh,
          tempfile.TemporaryFile(dir=path.parent) as snapshot):
        previous = _previous_report(path, index, snapshot)
        for name, group in groups.items():
            if not any(call.kind == "shot" and call.source in counted for call in group):
                continue
            key = _episode_key(events[name], group, counted)
            record = previous.get(name)
            if record is None or record.key != key:
                changed.add(name)
                record = _write_record(fresh, key, events[name], group, counted)
            current[name] = record
        rows = [row for record in current.values() for row in record.rows]
        rows.sort(key=lambda row: (row.summary.split, row.summary.start, row.summary.transcript_path))
        if changed or previous.keys() != current.keys() or not previous:
            fresh.flush()
            published = _publish_rows(path, rows, changed, cast(BinaryIO, fresh.buffer), snapshot, current)
            for record in current.values():
                record.rows.clear()
            offset = 0
            for row in rows:
                current[row.summary.transcript_path].rows.append(replace(row, offset=offset))
                offset += row.length
            data = pickle.dumps(published, protocol=5)
            write_bytes_atomic(index, hashlib.sha256(data).digest() + data)
    return [row.summary for row in rows], [episode for record in current.values() for episode in record.seed]


def read_episodes(path: Path) -> list[Episode]:
    if not path.exists():
        return []
    episodes: list[Episode] = []
    with path.open(encoding="utf-8") as source:
        for line in source:
            try:
                raw = cast(object, json.loads(line))
            except json.JSONDecodeError:
                continue
            if not isinstance(raw, dict):
                continue
            record = cast(dict[str, object], raw)
            start = record.get("start")
            end = record.get("end")
            if not isinstance(start, str) or not isinstance(end, str):
                continue
            method = record.get("method")
            if method not in ("by hand", "/hana_shot"):
                continue
            raw_sources = record.get("source", [])
            if isinstance(raw_sources, str):
                source_names: list[object] = cast(list[object], raw_sources.split(","))
            elif isinstance(raw_sources, list):
                source_names = cast(list[object], raw_sources)
            else:
                continue
            if not all(isinstance(name, str) and name in DEFAULT_SOURCES for name in source_names):
                continue
            sources = cast(ScreenshotSources, frozenset(source_names))
            try:
                screenshot_count = int(str(record["screenshot_count"]))
                evidence = _read_evidence(record)
                episodes.append(Episode(
                    split=int(str(record["split"])), agent=str(record["agent"]),
                    project=str(record["project"]), method=method,
                    source=sources,
                    start=datetime.fromisoformat(start.replace("Z", "+00:00")),
                    end=datetime.fromisoformat(end.replace("Z", "+00:00")),
                    screenshot_count=screenshot_count,
                    image_count=int(str(record.get("image_count", screenshot_count))),
                    hana_shot_call_count=int(str(record.get(
                        "hana_shot_call_count", screenshot_count if "hana_shot" in sources else 0,
                    ))),
                    other_call_count=int(str(record["other_call_count"])),
                    transcript_path=str(record["transcript_path"]),
                    session_id=str(record["session_id"]),
                    kept_shot=evidence,
                    attempt_count_evidence=(ExactAttemptCountFromOrderedCaptures()
                                            if record.get("attempt_count_evidence_state") in
                                            ("ExactAttemptCountFromOrderedCaptures", "ExactOrderedCaptureAttempts")
                                            else AttemptCountInferredFromImages()),
                    source_host=str(record.get("source_host", "local")),
                    timeline=_read_timeline(record),
                ))
            except (KeyError, TypeError, ValueError, OverflowError):
                continue
    return episodes


def _evidence_name(evidence: KeptShotEvidence) -> str:
    if isinstance(evidence, OneCitedShot):
        return "cited"
    if isinstance(evidence, SeveralCitedShots):
        return "several_cited"
    if isinstance(evidence, NoneCited):
        return "none_cited"
    if isinstance(evidence, NoObservablePath):
        return "no_observable_path"
    return "legacy_unassessed"


def _read_evidence(record: dict[str, object]) -> KeptShotEvidence:
    state = record.get("kept_shot_state")
    if state == "cited":
        return OneCitedShot(int(str(record["attempts_before_first_kept_shot"])))
    if state == "several_cited":
        return SeveralCitedShots(int(str(record["attempts_before_first_kept_shot"])),
                                 int(str(record["cited_attempt_count"])))
    if state == "none_cited":
        return NoneCited()
    if state == "no_observable_path":
        return NoObservablePath()
    return LegacyEvidenceUnavailable()


def _read_timeline(record: dict[str, object]) -> EpisodeTimeline | TimelineUnavailable:
    raw = record.get("timeline")
    if not isinstance(raw, list):
        return TimelineUnavailable()
    gaps: list[AttributedEpisodeGap] = []
    for item in cast(list[object], raw):
        if not isinstance(item, dict):
            return TimelineUnavailable()
        gap = cast(dict[str, object], item)
        category = gap.get("category")
        start, end = gap.get("start"), gap.get("end")
        if category not in GAP_CATEGORIES or not isinstance(start, str) or not isinstance(end, str):
            return TimelineUnavailable()
        gaps.append(AttributedEpisodeGap(
            datetime.fromisoformat(start.replace("Z", "+00:00")),
            datetime.fromisoformat(end.replace("Z", "+00:00")),
            category,
        ))
    return EpisodeTimeline(tuple(gaps))
