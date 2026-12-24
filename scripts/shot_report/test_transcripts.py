"""Fixture tests for transcript call classification."""

from __future__ import annotations

import fcntl
import json
import os
import pickle
import sqlite3
import subprocess
import tempfile
import time
import tracemalloc
import unittest
from weakref import WeakSet
from concurrent.futures import ProcessPoolExecutor, ThreadPoolExecutor
from threading import Event
from contextlib import AbstractContextManager, closing, redirect_stderr
from dataclasses import asdict, replace
from datetime import datetime, timedelta, timezone
from io import StringIO
from pathlib import Path
from time import monotonic
from typing import BinaryIO, TypedDict, cast
from unittest.mock import patch

from scripts.lib.transcript_test_support import compressed_copy
from scripts.lint.memory_test_support import write_config_fixture
from scripts.shot_report import episodes as episode_module, transcripts

from scripts.shot_report.episodes import (
    AttributedEpisodeGap, EpisodeTimeline, GapCategory, NoObservablePath, NoneCited, OneCitedShot, SeveralCitedShots,
    TimelineUnavailable, read_episodes, split_episodes, write_episodes,
)
from scripts.shot_report.transcripts import (
    AttemptCountInferredFromImages, AvailableTimingSource, ExactAttemptCountFromOrderedCaptures, ExactOrderedCaptureAttempts,
    FailedCapture, HanaShotDurationUnavailable, MeasuredHanaShotDuration, NamedCaptureView, NO_SCAN_CACHE, PersistentScanCache,
    ProjectAttribution, ReadableScriptText, RememberedScript, SelectedCaptureTarget, SuccessfulCapture, ToolCall, TranscriptScan, TranscriptToolEvent,
    parsed_tool_event_category, scan_calls,
)
from scripts.shot_report.transcripts import _classify, _claude_encoded, _parse_lines, _remember, _shell_classification  # pyright: ignore[reportPrivateUsage]
from scripts.shot_report.transcripts import CachedScanEvidence, CachedTranscriptEvidence, ScanIndex, _RecordWriter, _restore, _signature, _writer  # pyright: ignore[reportPrivateUsage]


class _Stop(BaseException):
    """Stop a scan as a kill does."""


def _saved_texts(record: Path) -> dict[str, str]:
    with closing(sqlite3.connect(record.with_suffix(".events"))) as db:
        rows = cast(list[tuple[bytes, bytes]], db.execute("SELECT path,content FROM scripts").fetchall())
    return {path.decode("utf-8", "surrogatepass"): content.decode("utf-8", "surrogatepass") for path, content in rows}


def _old_state(record: Path) -> CachedTranscriptEvidence:
    """Put the script texts back in the state, as older versions saved them."""
    entry = _restore(record)
    texts = _saved_texts(record)
    for path, script in entry.progress.remembered_scripts.items():
        fields = cast(dict[str, object], vars(script))
        del fields["text"]
        fields["content"] = texts[path]
    return entry


def _saved_record(cache: PersistentScanCache, path: Path) -> Path:
    index = cast(ScanIndex, pickle.loads(cache.path.read_bytes()))
    return cache.path.with_name(cache.path.name + ".records") / index.files[str(path)].record


def _save_old_state(cache: PersistentScanCache, path: Path) -> None:
    record = _saved_record(cache, path)
    _ = record.write_bytes(pickle.dumps(_old_state(record), protocol=5))
    with closing(sqlite3.connect(record.with_suffix(".events"))) as db:
        _ = db.execute("DROP TABLE scripts")
    index = cast(ScanIndex, pickle.loads(cache.path.read_bytes()))
    index.files[str(path)] = replace(index.files[str(path)], signature=_signature(record))
    _ = cache.path.write_bytes(pickle.dumps(index))


def _scan_stops() -> dict[str, AbstractContextManager[object]]:
    flush = _RecordWriter.flush

    def stop_after_flush(writer: _RecordWriter) -> None:
        flush(writer)
        raise _Stop

    def stop_in_state(_entry: object, target: BinaryIO, protocol: int) -> None:
        _ = target.write(bytes([128, protocol]))
        raise _Stop

    return {
        "before the table write": patch.object(_RecordWriter, "save_scripts", side_effect=_Stop),
        "in the table write": patch.object(_RecordWriter, "flush", side_effect=_Stop),
        "after the table write": patch.object(_RecordWriter, "flush", stop_after_flush),
        "in the state write": patch.object(pickle, "dump", stop_in_state),
        "after the state write": patch.object(transcripts, "_save_cache", side_effect=_Stop),
    }


def _legacy_cache(cache: PersistentScanCache) -> CachedScanEvidence:
    index = cast(ScanIndex, pickle.loads(cache.path.read_bytes()))
    directory = cache.path.with_name(cache.path.name + ".records")
    files = {name: replace(_old_state(directory / item.record), device=item.device, inode=item.inode,
                           observed_size=item.observed_size, modified_ns=item.modified_ns, cursor=item.cursor)
             for name, item in index.files.items()}
    for name, entry in files.items():
        events = transcripts.EpisodeEvents(directory / index.files[name].record, name.removesuffix(".zst"),
                                          entry.agent, entry.source_host)
        entry.evidence.tool_events.extend(events.all_events())
    return CachedScanEvidence(7, index.roots, files, index.timings, index.scratchpad_roots)


def setUpModule() -> None:
    config = Path(unittest.enterModuleContext(tempfile.TemporaryDirectory())) / "config"
    _ = write_config_fixture(config / "shot_report.conf", "# whole: 1..\ntranscripts.parallel_scan_bytes=1000000000\n")
    _ = write_config_fixture(config / "user_zone.conf")
    _ = unittest.enterModuleContext(cast(AbstractContextManager[object], patch.dict(os.environ, {"CONF_DIR": str(config)})))


class ShellCases(TypedDict):
    piped_hana: str
    piped_curl: str
    search_hana: str
    search_brp: str
    heredoc: str
    move: str
    skip: str


CASES = cast(ShellCases, json.loads(
    (Path(__file__).parent / "fixtures" / "classify" / "shell_cases.json").read_text(encoding="utf-8")
))
EXECUTION_CASES = cast(dict[str, list[str]], json.loads(
    (Path(__file__).parent / "fixtures" / "classify" / "execution_cases.json").read_text(encoding="utf-8")
))
START = datetime(2026, 10, 1, tzinfo=timezone.utc)
CLASSIFY = Path(__file__).parent / "fixtures" / "classify"
TIMELINE = Path(__file__).parent / "fixtures" / "timeline"


def _claude_case(path: Path, calls: list[tuple[str, str, object]], cwd: str = "/fictional/studio") -> None:
    rows: list[dict[str, object]] = []
    for number, (name, command, result) in enumerate(calls):
        start = START + timedelta(seconds=number * 30)
        for stamp, kind, content in (
            (start, "tool_use", {"type": "tool_use", "id": str(number), "name": name, "input": {"command": command}}),
            (start + timedelta(seconds=5), "tool_result", {"type": "tool_result", "tool_use_id": str(number), "content": result}),
        ):
            rows.append({
                "timestamp": stamp.isoformat(), "cwd": cwd, "sessionId": path.stem,
                "message": {"content": [content]}, "type": kind,
            })
    path.parent.mkdir(parents=True, exist_ok=True)
    _ = path.write_text("".join(json.dumps(row) + "\n" for row in rows), encoding="utf-8")


def _codex_case(path: Path, commands: list[str], packed: bool = False, *, cwd: str = "/fictional/studio") -> None:
    rows: list[dict[str, object]] = [{
        "timestamp": START.isoformat(), "type": "session_meta",
        "payload": {"id": path.stem, "cwd": cwd},
    }]
    for number, command in enumerate(commands):
        stamp = START + timedelta(seconds=number * 30)
        wrapper = 'const r=await tools.exec_command({cmd:' + json.dumps(command) + '});text(r.output);'
        call_input: dict[str, object] = {"arguments": json.dumps({"input": wrapper})} if packed else {"input": wrapper}
        rows.extend((
            {"timestamp": stamp.isoformat(), "type": "response_item", "payload": {
                "type": "function_call", "name": "functions.exec", "call_id": str(number), **call_input,
            }},
            {"timestamp": (stamp + timedelta(seconds=5)).isoformat(), "type": "response_item", "payload": {
                "type": "function_call_output", "call_id": str(number), "output": "done",
            }},
        ))
    path.parent.mkdir(parents=True, exist_ok=True)
    _ = path.write_text("".join(json.dumps(row) + "\n" for row in rows), encoding="utf-8")


def _project_cases(root: Path, cwd: Path) -> None:
    _claude_case(root / "claude" / "project.jsonl", [
        ("mcp__brp__brp_extras_screenshot", "", "saved /tmp/view.png"),
    ], str(cwd))
    _codex_case(root / "codex" / "project.jsonl", ["python3 hana_shot.py shot --view front"], cwd=str(cwd))


def _claude_tools(path: Path, tools: list[tuple[str, dict[str, object], bool]], cwd: str) -> None:
    rows: list[dict[str, object]] = []
    for number, (name, value, error) in enumerate(tools):
        for seconds, kind, part in (
            (0, "tool_use", {"type": "tool_use", "id": str(number), "name": name, "input": value}),
            (5, "tool_result", {"type": "tool_result", "tool_use_id": str(number),
                                "content": "done", "is_error": error}),
        ):
            rows.append({"timestamp": (START + timedelta(seconds=number * 30 + seconds)).isoformat(),
                         "cwd": cwd, "sessionId": path.stem, "message": {"content": [part]}, "type": kind})
    path.parent.mkdir(parents=True, exist_ok=True)
    _ = path.write_text("".join(json.dumps(row) + "\n" for row in rows), encoding="utf-8")


def _fixture_rows(path: Path, rows: list[dict[str, object]]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    _ = path.write_text("".join(json.dumps(row) + "\n" for row in rows), encoding="utf-8")


def _claude_part(seconds: int, session: str, row_type: str, part: dict[str, object]) -> dict[str, object]:
    return {"timestamp": (START + timedelta(seconds=seconds)).isoformat(), "type": row_type,
            "cwd": "/fictional/studio", "sessionId": session,
            "message": {"role": "assistant" if row_type == "assistant" else "user", "content": [part]}}


def _codex_part(seconds: int, part: dict[str, object]) -> dict[str, object]:
    return {"timestamp": (START + timedelta(seconds=seconds)).isoformat(),
            "type": "response_item", "payload": part}


def alternating_events(root: Path, count: int) -> tuple[ToolCall, transcripts.EpisodeEvents]:
    step = timedelta(microseconds=1_000)
    cache = PersistentScanCache(root / "stress.pickle")
    with _writer(cache) as writer:
        for number in range(count):
            begin = START + (number + 1) * step
            read = number % 2 == 0
            writer.add(TranscriptToolEvent(
                begin, begin + step, "session", "test.jsonl", "Claude", "Read" if read else "Bash",
                "file_reads_searches_and_edits" if read else "other_tool_calls", False, tool_use_id=str(number),
            ))
        writer.flush()
        events = transcripts.EpisodeEvents(writer.path, "test.jsonl", "Claude", "local")
    shot = ToolCall(START, START + (count + 1) * step, "session", "test.jsonl", "Claude",
                    "studio", "shot", "mcp_brp", tool_use_id="shot")
    return shot, events


def write_alternating_gaps(root: Path, count: int, output: Path) -> None:
    shot, events = alternating_events(root, count)
    write_episodes(output, split_episodes([shot], 300, tool_events=events))


class TranscriptTest(unittest.TestCase):
    def _assert_cwd_attribution(self, root: Path, cwd: Path, scratchpad_roots: tuple[Path, ...],
                                project: str, attribution: ProjectAttribution) -> None:
        _project_cases(root, cwd)
        persistent = PersistentScanCache(root / "scan.pickle")
        for mode, cache in (("full", NO_SCAN_CACHE), ("cold", persistent), ("warm", persistent)):
            with self.subTest(mode=mode):
                calls = scan_calls(root / "claude", root / "codex", cache=cache, scratchpad_roots=scratchpad_roots)
                self.assertEqual(sorted((call.agent, call.project, call.project_attribution, call.cwd) for call in calls), [
                    ("Claude", project, attribution, str(cwd)),
                    ("Codex", project, attribution, str(cwd)),
                ])
                if mode == "warm":
                    self.assertEqual(calls.bytes_read, 0)

    def test_split_episodes_scales_by_transcript_instead_of_all_tool_events(self) -> None:
        calls: list[ToolCall] = []
        events: list[TranscriptToolEvent] = []
        for transcript_number in range(2_000):
            session = f"session-{transcript_number}"
            transcript_path = f"transcript-{transcript_number}.jsonl"
            for event_number in range(200):
                start = START + timedelta(seconds=event_number * 2)
                events.append(TranscriptToolEvent(
                    start, start + timedelta(seconds=1), session, transcript_path,
                    "Claude", "Read", "file_reads_searches_and_edits", False,
                    tool_use_id=f"event-{event_number}",
                ))
            if transcript_number < 300:
                start = START + timedelta(seconds=200)
                calls.append(ToolCall(
                    start, start + timedelta(seconds=1), session, transcript_path,
                    "Claude", "studio", "shot", "mcp_brp", tool_use_id="event-100",
                ))

        started = monotonic()
        episodes = split_episodes(calls, 300, tool_events=events)
        elapsed = monotonic() - started

        self.assertEqual(len(episodes), 300)
        self.assertLess(elapsed, 5.0, f"split_episodes took {elapsed:.3f}s")

    def test_episode_attempt_count_provenance_round_trips_and_reads_legacy_state(self) -> None:
        path = "/fictional/shots/front.png"
        exact_call = ToolCall(
            START, START + timedelta(seconds=5), "exact", "exact.jsonl", "Claude", "studio", "shot", "hana_shot",
            image_count=1, image_paths=(path,), cited_image_paths=(path,),
            attempt_evidence=ExactOrderedCaptureAttempts((SuccessfulCapture((path,)),)),
        )
        exact = split_episodes([exact_call], 300)[0]
        inferred = replace(exact, session_id="inferred", attempt_count_evidence=AttemptCountInferredFromImages())
        self.assertIsInstance(exact.attempt_count_evidence, ExactAttemptCountFromOrderedCaptures)
        with tempfile.TemporaryDirectory() as directory:
            saved = Path(directory) / "episodes.jsonl"
            write_episodes(saved, [exact, inferred])
            loaded = read_episodes(saved)
            self.assertEqual(loaded, [exact, inferred])
            self.assertIsInstance(loaded[0].attempt_count_evidence, ExactAttemptCountFromOrderedCaptures)
            self.assertIsInstance(loaded[1].attempt_count_evidence, AttemptCountInferredFromImages)
            rows = [cast(dict[str, object], json.loads(line)) for line in saved.read_text(encoding="utf-8").splitlines()]
            self.assertEqual([row["attempt_count_evidence_state"] for row in rows],
                             ["ExactAttemptCountFromOrderedCaptures", "AttemptCountInferredFromImages"])
            rows[0]["attempt_count_evidence_state"] = "ExactOrderedCaptureAttempts"
            _ = rows[1].pop("attempt_count_evidence_state")
            _ = rows[0].pop("timeline")
            _ = rows[1].pop("timeline")
            _ = saved.write_text("".join(json.dumps(row) + "\n" for row in rows), encoding="utf-8")
            legacy = read_episodes(saved)
            self.assertIsInstance(legacy[0].attempt_count_evidence, ExactAttemptCountFromOrderedCaptures)
            self.assertIsInstance(legacy[1].attempt_count_evidence, AttemptCountInferredFromImages)
            self.assertTrue(all(isinstance(episode.timeline, TimelineUnavailable) for episode in legacy))

    def test_write_episodes_is_byte_identical_to_the_pre_repair_format_with_and_without_a_timeline(self) -> None:
        call = ToolCall(
            START, START + timedelta(seconds=5), "format", "format.jsonl", "Claude", "studio",
            "shot", "mcp_brp", tool_use_id="shot",
        )
        with_timeline = split_episodes([call], 300)[0]
        episodes = [with_timeline, replace(with_timeline, session_id="legacy", timeline=TimelineUnavailable())]
        expected_lines: list[str] = []
        for episode in episodes:
            record = asdict(episode)
            record["source"] = sorted(episode.source)
            record["start"] = episode.start.isoformat()
            record["end"] = episode.end.isoformat()
            if isinstance(episode.timeline, EpisodeTimeline):
                record["timeline"] = [
                    {"start": gap.start.isoformat(), "end": gap.end.isoformat(), "category": gap.category}
                    for gap in episode.timeline.gaps
                ]
            else:
                del record["timeline"]
            del record["kept_shot"]
            del record["attempt_count_evidence"]
            record["kept_shot_state"] = "no_observable_path"
            record["attempt_count_evidence_state"] = "AttemptCountInferredFromImages"
            expected_lines.append(json.dumps(record, sort_keys=True) + "\n")
        with tempfile.TemporaryDirectory() as directory:
            saved = Path(directory) / "episodes.jsonl"
            write_episodes(saved, episodes)
            actual = saved.read_text(encoding="utf-8")
        self.assertEqual(actual, "".join(expected_lines))

    def test_parsed_tool_events_store_the_category_from_name_and_command_rules(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            _claude_case(root / "claude" / "categories.jsonl", [
                ("Bash", "cargo build", "built"),
                ("mcp__brp__world_query", "", "{}"),
                ("Read", "", "contents"),
                ("Bash", "echo ready", "ready"),
            ])
            scan = scan_calls(root / "claude", root / "codex")
        self.assertEqual([event.category for event in scan.tool_events], [
            "builds_and_app_launches",
            "other_brp",
            "file_reads_searches_and_edits",
            "other_tool_calls",
        ])

    def test_hana_source_paths_are_file_work_and_hana_methods_are_brp_calls(self) -> None:
        for name, command, expected in (
            ("Bash", "rg camera crates/hana/src", "file_reads_searches_and_edits"),
            ("Bash", "cat crates/hana/src/x.rs", "file_reads_searches_and_edits"),
            ("Bash", "rg -n 'hana/' crates/hana/src", "file_reads_searches_and_edits"),
            ("Bash", 'cat "/work tree/crates/hana/src/x.rs"', "file_reads_searches_and_edits"),
            ("Bash", "cat hana/src/x.rs", "file_reads_searches_and_edits"),
            ("Bash", "cat hana/src.rs", "file_reads_searches_and_edits"),
            ("Bash", "cat myhana/invoke_command", "file_reads_searches_and_edits"),
            ("Bash", "cat .hana/invoke_command", "file_reads_searches_and_edits"),
            ("Bash", "cat my-hana/invoke_command", "file_reads_searches_and_edits"),
            ("Bash", "curl -d '{\"method\":\"hana/invoke_command\"}' http://localhost:15797", "other_brp"),
            ("Bash", "curl --data '{\"method\": \"hana/invoke_command\"}' http://localhost:15797", "other_brp"),
            ("mcp__brp__hana_invoke_command", "", "other_brp"),
            ("mcp__brp__world_query", "", "other_brp"),
        ):
            with self.subTest(name=name, command=command):
                self.assertEqual(parsed_tool_event_category(name, command), expected)

    def test_hana_methods_with_shell_escapes_or_rpc_calls_remain_brp_work(self) -> None:
        for command in (
            r'curl -d "{\"method\":\"hana/invoke_command\"}" http://localhost:15797',
            """python3 -c 'rpc("hana/invoke_command", {})'""",
        ):
            with self.subTest(command=command):
                self.assertEqual(parsed_tool_event_category("Bash", command), "other_brp")

    def test_timeline_fixture_extracts_all_tools_and_attributes_exact_minutes(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            scan = scan_calls(
                TIMELINE / "claude", Path(directory) / "codex",
                AvailableTimingSource(TIMELINE / "timings.jsonl", "local"),
            )
        self.assertEqual([event.name for event in scan.tool_events], [
            "Bash", "Bash", "mcp__brp__world_get_components", "Bash", "Read", "WebSearch", "Bash", "Bash",
        ])
        self.assertEqual([event.failed for event in scan.tool_events],
                         [True, False, False, False, False, False, False, False])
        self.assertEqual([event.unfinished for event in scan.tool_events],
                         [False, False, False, False, False, False, True, False])
        measured = [call.hana_shot_duration for call in scan if call.source == "hana_shot"]
        self.assertEqual(measured, [
            HanaShotDurationUnavailable(), MeasuredHanaShotDuration(30000.0),
            MeasuredHanaShotDuration(30000.0),
        ])
        expected = {
            "hana_shot": 1.0,
            "retry": 1.0,
            "other_brp": 0.5,
            "builds_and_app_launches": 0.5,
            "file_reads_searches_and_edits": 0.5,
            "other_tool_calls": 0.5,
            "agent_time": 3.0,
            "unattributed": 1.0,
        }
        for split in (300, 900):
            episodes = split_episodes(scan, split, tool_events=scan.tool_events)
            self.assertEqual(len(episodes), 1)
            timeline = episodes[0].timeline
            self.assertIsInstance(timeline, EpisodeTimeline)
            assert isinstance(timeline, EpisodeTimeline)
            minutes = {
                category: sum(gap.minutes for gap in timeline.gaps if gap.category == category)
                for category in expected
            }
            self.assertEqual(minutes, expected)
            self.assertEqual(sum(minutes.values()), episodes[0].minutes)

    def test_unfinished_tool_call_gap_is_unattributed(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            scan = scan_calls(TIMELINE / "claude", Path(directory) / "codex")
        unfinished = [event for event in scan.tool_events if event.unfinished]
        self.assertEqual([(event.tool_use_id, event.start, event.end) for event in unfinished], [(
            "unfinished", START + timedelta(minutes=6, seconds=30),
            START + timedelta(minutes=6, seconds=30),
        )])
        episode = split_episodes(scan, 900, tool_events=scan.tool_events)[0]
        timeline = episode.timeline
        self.assertIsInstance(timeline, EpisodeTimeline)
        assert isinstance(timeline, EpisodeTimeline)
        self.assertIn((
            START + timedelta(minutes=6, seconds=30), START + timedelta(minutes=7, seconds=30),
            "unattributed",
        ), [(gap.start, gap.end, gap.category) for gap in timeline.gaps])

    def test_episode_without_saved_timeline_is_unavailable(self) -> None:
        call = ToolCall(
            START, START + timedelta(seconds=5), "legacy", "legacy.jsonl", "Claude", "studio",
            "shot", "hana_shot",
        )
        episode = split_episodes([call], 300)[0]
        with tempfile.TemporaryDirectory() as directory:
            saved = Path(directory) / "episodes.jsonl"
            write_episodes(saved, [episode])
            record = cast(dict[str, object], json.loads(saved.read_text(encoding="utf-8")))
            _ = record.pop("timeline")
            _ = saved.write_text(json.dumps(record) + "\n", encoding="utf-8")
            loaded = read_episodes(saved)
        self.assertIsInstance(loaded[0].timeline, TimelineUnavailable)

    def test_tool_use_ids_join_calls_that_share_transcript_timestamps(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            path = root / "claude" / "same-row.jsonl"
            _fixture_rows(path, [
                {"timestamp": START.isoformat(), "type": "assistant", "cwd": "/fictional/studio",
                 "sessionId": "same-row", "message": {"role": "assistant", "content": [
                     {"type": "tool_use", "id": "brp", "name": "mcp__brp__world_get_components",
                      "input": {"entity": 1}},
                     {"type": "tool_use", "id": "shot", "name": "Bash",
                      "input": {"command": "python3 hana_shot.py shot --view front"}},
                 ]}},
                {"timestamp": (START + timedelta(seconds=30)).isoformat(), "type": "user",
                 "cwd": "/fictional/studio", "sessionId": "same-row",
                 "message": {"role": "user", "content": [
                     {"type": "tool_result", "tool_use_id": "brp", "content": "{}"},
                     {"type": "tool_result", "tool_use_id": "shot", "content": "saved /tmp/front.png"},
                 ]}},
            ])
            scan = scan_calls(root / "claude", root / "codex")
        self.assertEqual([call.tool_use_id for call in scan], ["brp", "shot"])
        self.assertEqual([event.tool_use_id for event in scan.tool_events], ["brp", "shot"])
        episode = split_episodes(scan, 300, tool_events=scan.tool_events)[0]
        timeline = episode.timeline
        self.assertIsInstance(timeline, EpisodeTimeline)
        assert isinstance(timeline, EpisodeTimeline)
        self.assertEqual([(gap.minutes, gap.category) for gap in timeline.gaps], [(0.5, "other_brp")])

    def test_compressed_sources_keep_calls_and_cached_results_for_both_agents(self) -> None:
        for agent in ("claude", "codex"):
            with self.subTest(agent=agent), tempfile.TemporaryDirectory() as directory:
                root = Path(directory)
                path = root / agent / "session.jsonl"
                if agent == "claude":
                    _claude_case(path, [("Bash", "python3 hana_shot.py shot", "saved /tmp/front.png")])
                else:
                    _codex_case(path, ["python3 hana_shot.py shot"])
                expected = scan_calls(root / "claude", root / "codex")
                _ = compressed_copy(path)
                cache = PersistentScanCache(root / "cache.pickle")
                for mode in (NO_SCAN_CACHE, cache, cache):
                    with self.subTest(cache=type(mode).__name__):
                        actual = scan_calls(root / "claude", root / "codex", cache=mode)
                        self.assertEqual(list(actual), list(expected))
                        self.assertEqual(actual.tool_events, expected.tool_events)

    def test_configured_parallel_scan_threshold_keeps_transcript_evidence(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            claude, codex = root / "claude", root / "codex"
            _claude_case(claude / "session.jsonl", [("Bash", "python3 hana_shot.py shot", "saved /tmp/front.png")])
            expected = scan_calls(claude, codex)
            config = root / "config/shot_report.conf"
            for threshold in (1, 0):
                _ = write_config_fixture(config, f"# whole: 1..\ntranscripts.parallel_scan_bytes={threshold}\n")
                cache = PersistentScanCache(root / f"scan-{threshold}.pickle")
                for mode in (NO_SCAN_CACHE, cache):
                    with (self.subTest(threshold=threshold, cache=type(mode).__name__),
                          patch.dict(os.environ, {"CONF_DIR": str(config.parent)}),
                          patch.object(transcripts, "ProcessPoolExecutor", wraps=ProcessPoolExecutor) as pool):
                        errors = StringIO()
                        with redirect_stderr(errors):
                            actual = scan_calls(claude, codex, cache=mode)
                        self.assertEqual(list(actual), list(expected))
                        self.assertEqual(actual.tool_events, expected.tool_events)
                        if threshold == 1:
                            pool.assert_called_once()
                            self.assertEqual(errors.getvalue(), "")
                        else:
                            pool.assert_not_called()
                            self.assertIn("transcripts.parallel_scan_bytes", errors.getvalue())
                            self.assertIn("no usable committed value", errors.getvalue())

    def test_version_seven_cache_keeps_citations_across_compression_without_parsing(self) -> None:
        for agent in ("claude", "codex"):
            for host in ("natedev", "mac"):
                with self.subTest(agent=agent, host=host), tempfile.TemporaryDirectory() as directory:
                    root = Path(directory)
                    path = root / agent / "session.jsonl"
                    if agent == "claude":
                        _claude_case(path, [
                            ("Bash", "python3 hana_shot.py shot", "saved /tmp/front.png"),
                            ("Bash", "python3 send.py --text 'Use /tmp/front.png'", "sent"),
                        ])
                    else:
                        _fixture_rows(path, [
                            _codex_part(0, {"type": "function_call", "name": "exec_command", "call_id": "shot",
                                "arguments": json.dumps({"cmd": "python3 hana_shot.py shot"})}),
                            _codex_part(5, {"type": "function_call_output", "call_id": "shot",
                                "output": "saved /tmp/front.png"}),
                            _codex_part(30, {"type": "function_call", "name": "exec_command", "call_id": "send",
                                "arguments": json.dumps({"cmd": "python3 send.py --text 'Use /tmp/front.png'"})}),
                        ])
                    with path.open("a", encoding="utf-8") as output:
                        _ = output.write(json.dumps({"padding": "x" * 2048}) + "\n")
                    cache = PersistentScanCache(root / ("scan-cache-mac.pickle" if host == "mac" else "scan-cache.pickle"))
                    first = scan_calls(root / "claude", root / "codex", cache=cache, source_host=host)
                    self.assertEqual([call.cited_image_paths for call in first], [("/tmp/front.png",)])
                    before = _legacy_cache(cache)
                    self.assertEqual(before.format_version, 7)
                    archive = compressed_copy(path)
                    for _ in range(2):
                        with (patch("scripts.shot_report.transcripts._parse_lines", side_effect=AssertionError("parsed")),
                              patch("scripts.shot_report.transcripts.open_transcript", side_effect=AssertionError("read"))):
                            actual = scan_calls(root / "claude", root / "codex", cache=cache, source_host=host)
                        self.assertEqual(list(actual), list(first))
                        self.assertEqual(actual.tool_events, first.tool_events)
                        self.assertEqual(actual.bytes_read, 0)
                        self.assertEqual([episode.kept_shot for episode in split_episodes(actual, 300)], [OneCitedShot(0)])
                    after = _legacy_cache(cache)
                    self.assertEqual(after.format_version, 7)
                    self.assertNotIn(str(path), after.files)
                    entry = after.files[str(archive)]
                    self.assertEqual(entry.evidence, before.files[str(path)].evidence)
                    self.assertEqual(entry.source_host, host)
                    stat = archive.stat()
                    self.assertEqual((entry.device, entry.inode, entry.observed_size, entry.modified_ns),
                                     (stat.st_dev, stat.st_ino, stat.st_size, stat.st_mtime_ns))

    def test_unproved_compressed_transcript_is_parsed_from_the_start(self) -> None:
        for change in ("mtime", "size", "partial", "unknown-size", "extra-frame", "changed-archive"):
            with self.subTest(change=change), tempfile.TemporaryDirectory() as directory:
                root = Path(directory)
                path = root / "claude" / "session.jsonl"
                _claude_case(path, [("Bash", "python3 hana_shot.py shot", "saved /tmp/front.png")])
                if change == "partial":
                    with path.open("ab") as output:
                        _ = output.write(b'{"unfinished":')
                if change == "changed-archive":
                    path = compressed_copy(path)
                cache = PersistentScanCache(root / "scan-cache.pickle")
                _ = scan_calls(root / "claude", root / "codex", cache=cache)
                if change == "size":
                    with path.open("ab") as output:
                        _ = output.write(b"\n")
                if change == "unknown-size":
                    stat = path.stat()
                    archive = path.with_suffix(".jsonl.zst")
                    with archive.open("wb") as output:
                        _ = subprocess.run(["zstd", "-q", "--no-content-size", "-c", "--", str(path)],
                                           stdout=output, check=True)
                    os.utime(archive, ns=(stat.st_atime_ns, stat.st_mtime_ns))
                    path.unlink()
                else:
                    archive = path if change == "changed-archive" else compressed_copy(path)
                if change == "mtime":
                    stat = archive.stat()
                    os.utime(archive, ns=(stat.st_atime_ns, stat.st_mtime_ns + 1))
                if change in ("extra-frame", "changed-archive"):
                    stat = archive.stat()
                    extra = root / "extra.jsonl"
                    _ = extra.write_bytes(b"\n")
                    with archive.open("ab") as output:
                        _ = subprocess.run(["zstd", "-q", "-c", "--", str(extra)], stdout=output, check=True)
                    os.utime(archive, ns=(stat.st_atime_ns, stat.st_mtime_ns))
                expected = scan_calls(root / "claude", root / "codex")
                with patch("scripts.shot_report.transcripts._parse_lines", wraps=_parse_lines) as parse:
                    actual = scan_calls(root / "claude", root / "codex", cache=cache)
                parse.assert_called_once()
                self.assertEqual(list(actual), list(expected))
                self.assertEqual(actual.bytes_read, archive.stat().st_size)

    def test_transcript_scan_copies_tool_events_from_any_iterable(self) -> None:
        event = TranscriptToolEvent(
            START, START, "session", "transcript.jsonl", "Claude", "Read",
            "file_reads_searches_and_edits", False,
            tool_use_id="read",
        )
        scan = TranscriptScan([], 0, 0, tool_events=(item for item in (event,)))
        self.assertEqual(scan.tool_events, [event])
        self.assertEqual(TranscriptScan([], 0, 0).tool_events, [])

    def test_related_codex_write_can_make_cached_file_a_candidate(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            path = root / "codex" / "related.jsonl"
            path.parent.mkdir()
            meta = {"timestamp": START.isoformat(), "type": "session_meta",
                    "payload": {"id": "related", "cwd": "/fictional/studio"}}
            _ = path.write_text(json.dumps(meta) + "\n")
            cache = PersistentScanCache(root / "scan.pickle")
            first = scan_calls(root / "claude", root / "codex", cache=cache)
            self.assertEqual(first.candidate_file_count, 0)
            patch = "*** Begin Patch\n*** Add File: /fictional/studio/worker.py\n+rpc('world.query')\n*** End Patch"
            written = _codex_part(10, {"type": "function_call", "name": "functions.apply_patch",
                                       "call_id": "write", "arguments": patch})
            with path.open("a") as target:
                _ = target.write(json.dumps(written) + "\n")
            cached = scan_calls(root / "claude", root / "codex", cache=cache)
            complete = scan_calls(root / "claude", root / "codex")
            self.assertEqual((cached.candidate_file_count, cached.bytes_read), (1, path.stat().st_size))
            self.assertEqual(cached.candidate_file_count, complete.candidate_file_count)
            self.assertEqual(cached, complete)

    def test_first_screenshot_replays_earlier_session_context(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            repo = root / "widget"
            repo.mkdir()
            _ = subprocess.run(["git", "init", "-q", str(repo)], check=True)
            encoded = _claude_encoded(repo)
            scratchpad = str(root / "claude-live" / encoded / "scratchpad")
            claude_rows = [
                {"timestamp": START.isoformat(), "type": "system", "cwd": str(repo), "sessionId": "claude-main",
                 "message": {"content": "session opened"}},
                _claude_part(1, "claude-main", "assistant", {"type": "tool_use", "id": "plain",
                            "name": "Bash", "input": {"command": "echo browser"}}),
                _claude_part(2, "claude-main", "user", {"type": "tool_result", "tool_use_id": "plain",
                            "content": "done"}),
                _claude_part(10, "claude-main", "assistant", {"type": "tool_use", "id": "shot",
                            "name": "Bash", "input": {"command": "python3 hana_shot.py shot --view front"}}),
                _claude_part(15, "claude-main", "user", {"type": "tool_result", "tool_use_id": "shot",
                            "content": "saved /tmp/front.png"}),
            ]
            for row in claude_rows[1:3]:
                row["cwd"] = str(repo)
            for row in claude_rows[3:]:
                row["cwd"] = scratchpad
            thread_id = "01a11402-04d7-7440-890c-cceb61ba833b"
            codex_rows = [
                {"timestamp": START.isoformat(), "type": "event_msg", "payload": {"type": "turn_context"}},
                {"timestamp": START.isoformat(), "type": "session_meta",
                 "payload": {"id": thread_id, "cwd": str(repo)}},
                _codex_part(1, {"type": "function_call", "name": "exec_command", "call_id": "plain",
                                "arguments": json.dumps({"cmd": "pwd"})}),
                _codex_part(2, {"type": "function_call_output", "call_id": "plain", "output": "done"}),
                _codex_part(10, {"type": "function_call", "name": "exec_command", "call_id": "shot",
                                 "arguments": json.dumps({"cmd": "python3 hana_shot.py shot --view front"})}),
                _codex_part(15, {"type": "function_call_output", "call_id": "shot",
                                 "output": "saved /tmp/front.png"}),
            ]
            # The runner's temporary path can hold a hint ("chana/" holds "hana/"). Only the rows decide a candidate here.
            ambient = directory + os.sep
            claude_hints = tuple(hint for hint in transcripts.PREFILTER if hint not in ambient)
            codex_hints = tuple(hint for hint in transcripts.CODEX_PREFILTER if hint not in ambient)
            for name, hints in (("PREFILTER", claude_hints), ("CODEX_PREFILTER", codex_hints),
                                ("CLAUDE_CANDIDATE_BYTES", tuple(hint.encode() for hint in claude_hints)),
                                ("CODEX_CANDIDATE_BYTES", tuple(hint.encode() for hint in codex_hints))):
                _ = self.enterContext(patch.object(transcripts, name, hints))
            for agent, rows, cuts in (("claude", claude_rows, (1, 3, 4, 5)),
                                      ("codex", codex_rows, (1, 4, 5, 6))):
                with self.subTest(agent=agent):
                    scan_root = root / f"{agent}-scan"
                    path = scan_root / agent / f"{agent}-session.jsonl"
                    path.parent.mkdir(parents=True)
                    cache = PersistentScanCache(scan_root / "cache.pickle")
                    lines = [json.dumps(row) + "\n" for row in rows]
                    previous = 0
                    for stage, cut in enumerate(cuts):
                        with path.open("a") as target:
                            _ = target.write("".join(lines[previous:cut]))
                        previous = cut
                        cached = scan_calls(scan_root / "claude", scan_root / "codex", cache=cache,
                                            scratchpad_roots=(root,))
                        complete = scan_calls(scan_root / "claude", scan_root / "codex", scratchpad_roots=(root,))
                        cached_fields = [(call.project, call.project_attribution, call.cwd,
                                          call.session_id, call.kind, call.image_paths) for call in cached]
                        complete_fields = [(call.project, call.project_attribution, call.cwd,
                                            call.session_id, call.kind, call.image_paths) for call in complete]
                        self.assertEqual(cached_fields, complete_fields)
                        self.assertEqual(cached.candidate_file_count, complete.candidate_file_count)
                        self.assertEqual(cached.candidate_file_count, int(stage >= 2))
                        if stage == 2:
                            self.assertEqual(cached.bytes_read, path.stat().st_size)
                    final_cached = scan_calls(scan_root / "claude", scan_root / "codex", cache=cache,
                                              scratchpad_roots=(root,))
                    self.assertEqual((len(final_cached), final_cached.bytes_read), (1, 0))
                    self.assertEqual((final_cached[0].project, final_cached[0].image_paths),
                                     ("widget", ("/tmp/front.png",)))
                    self.assertEqual(final_cached[0].project_attribution,
                                     "scratchpad" if agent == "claude" else "repository")

    def test_cached_state_omits_transcript_lines_and_image_payload(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            transcript = root / "claude" / "large.jsonl"
            payload = "A" * 2_000_000
            _claude_case(transcript, [("Bash", "python3 hana_shot.py shot", "saved /tmp/view.png " + payload)])
            cache = PersistentScanCache(root / "scan.pickle")
            first = scan_calls(root / "claude", root / "codex", cache=cache)
            self.assertEqual(len(first), 1)
            self.assertEqual(first.bytes_read, transcript.stat().st_size)
            self.assertLess(cache.path.stat().st_size, 100_000)
            self.assertNotIn(payload[:100].encode(), cache.path.read_bytes())
            for change in ("unchanged", "mtime"):
                with self.subTest(change=change):
                    if change == "mtime":
                        stat = transcript.stat()
                        os.utime(transcript, ns=(stat.st_atime_ns, stat.st_mtime_ns + 1_000_000_000))
                    again = scan_calls(root / "claude", root / "codex", cache=cache)
                    self.assertEqual(again.bytes_read, 0)
                    self.assertEqual(list(again), list(first))
            line = b'{"type":"system","message":"done"}\n'
            with transcript.open("ab") as output:
                _ = output.write(line)
            appended = scan_calls(root / "claude", root / "codex", cache=cache)
            self.assertEqual(appended.bytes_read, len(line))

    def test_truncated_record_rebuilds_only_once(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            path = root / "claude" / "session.jsonl"
            _claude_case(path, [("Bash", "python3 hana_shot.py shot", "saved /tmp/front.png")])
            cache = PersistentScanCache(root / "scan.pickle")
            expected = scan_calls(path.parent, root / "codex", cache=cache)
            for damage in ("truncate", "delete", "events"):
                index = cast(ScanIndex, pickle.loads(cache.path.read_bytes()))
                record = root / "scan.pickle.records" / index.files[str(path)].record
                if damage == "delete":
                    record.unlink()
                else:
                    if damage == "events":
                        record = record.with_suffix(".events")
                    _ = record.write_bytes(b"partial")
                repaired = scan_calls(path.parent, root / "codex", cache=cache)
                again = scan_calls(path.parent, root / "codex", cache=cache)
                self.assertEqual((repaired.bytes_read, again.bytes_read), (path.stat().st_size, 0))
                self.assertEqual(repaired.tool_events, expected.tool_events)
                self.assertEqual(again, expected)

    def _assert_append_matches_full_scan(self, root: Path, path: Path, cache: PersistentScanCache) -> None:
        actual = scan_calls(path.parent, root / "codex", cache=cache)
        full = scan_calls(path.parent, root / "codex")
        self.assertEqual(actual, full)
        self.assertEqual(actual.tool_events, full.tool_events)
        self.assertEqual(split_episodes(actual, 300, tool_events=actual.tool_events),
                         split_episodes(full, 300, tool_events=full.tool_events))

    def test_script_texts_survive_a_stop_at_each_write(self) -> None:
        cwd = "/fictional/studio"
        # A second use of this edit on its own result adds one more line.
        edit: dict[str, object] = {"file_path": "shot.sh", "old_string": "grim", "new_string": "grim /tmp/more.png\ngrim"}
        for form in ("old", "new"):
            for name, stop in (("no stop", None), *_scan_stops().items()):
                with self.subTest(form=form, stop=name), tempfile.TemporaryDirectory() as directory:
                    root = Path(directory)
                    path = root / "claude" / "session.jsonl"
                    _claude_tools(path, [
                        ("Write", {"file_path": "shot.sh", "content": "grim /tmp/first.png\n"}, False),
                        ("Write", {"file_path": "keep.sh", "content": "grim /tmp/keep.png # keep text\n"}, False),
                        ("Edit", edit, False),
                        ("Bash", {"command": "bash shot.sh"}, False),
                    ], cwd)
                    rows = path.read_text().splitlines(keepends=True)
                    _ = path.write_text("".join(rows[:4]))
                    cache = PersistentScanCache(root / "scan.pickle")
                    _ = scan_calls(path.parent, root / "codex", cache=cache)
                    if form == "old":
                        _save_old_state(cache, path)
                        self.assertIn(b"# keep text", _saved_record(cache, path).read_bytes())
                    with path.open("a") as target:
                        _ = target.write("".join(rows[4:]))
                    if stop is not None:
                        with stop, self.assertRaises(_Stop):
                            _ = scan_calls(path.parent, root / "codex", cache=cache)
                    self._assert_append_matches_full_scan(root, path, cache)
                    record = _saved_record(cache, path)
                    self.assertEqual(_saved_texts(record), {
                        cwd + "/shot.sh": "grim /tmp/more.png\ngrim /tmp/first.png\n",
                        cwd + "/keep.sh": "grim /tmp/keep.png # keep text\n",
                    })
                    self.assertNotIn(b"# keep text", record.read_bytes())
                    self.assertEqual(scan_calls(path.parent, root / "codex", cache=cache).bytes_read, 0)

    def test_script_text_is_read_on_use_and_written_on_change(self) -> None:
        script, first = "/fictional/studio/shot.sh", "grim /tmp/first.png\n"
        # Half of a surrogate pair is valid in transcript JSON.
        changed = "grim /tmp/second.png\necho " + chr(0xD83D) + "\n"
        cases: list[tuple[str, dict[str, object], list[str], int, dict[str, str]]] = [
            ("Bash", {"command": "ls"}, [], 0, {script: first}),
            ("Bash", {"command": "bash shot.sh"}, [script], 0, {script: first}),
            ("Write", {"file_path": "shot.sh", "content": first}, [script], 0, {script: first}),
            ("Write", {"file_path": "shot.sh", "content": changed}, [script], 1, {script: changed}),
            ("Bash", {"command": "bash shot.sh"}, [script], 0, {script: changed}),
            ("Bash", {"command": "rm shot.sh"}, [], 1, {}),
        ]
        read, save = ReadableScriptText.read, _RecordWriter.save_scripts
        reads: list[str] = []
        writes: list[int] = []

        def track_read(text: ReadableScriptText) -> str:
            reads.append(text.path)
            return read(text)

        def track_save(writer: _RecordWriter, scripts: dict[str, RememberedScript]) -> None:
            before = writer.db.total_changes
            save(writer, scripts)
            writes.append(writer.db.total_changes - before)

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            path = root / "claude" / "session.jsonl"
            _claude_tools(path, [("Write", {"file_path": "shot.sh", "content": first}, False),
                                 *((name, value, False) for name, value, _, _, _ in cases)], "/fictional/studio")
            rows = path.read_text().splitlines(keepends=True)
            _ = path.write_text("".join(rows[:2]))
            cache = PersistentScanCache(root / "scan.pickle")
            _ = scan_calls(path.parent, root / "codex", cache=cache)
            for number, (name, value, expected_reads, expected_writes, texts) in enumerate(cases, 1):
                with self.subTest(number=number, name=name, value=value):
                    with path.open("a") as target:
                        _ = target.write("".join(rows[number * 2:number * 2 + 2]))
                    reads.clear()
                    writes.clear()
                    with (patch.object(ReadableScriptText, "read", track_read),
                          patch.object(_RecordWriter, "save_scripts", track_save)):
                        self._assert_append_matches_full_scan(root, path, cache)
                    self.assertEqual((reads, writes), (expected_reads, [expected_writes]))
                    self.assertEqual(_saved_texts(_saved_record(cache, path)), texts)

    def test_second_scan_waits_for_store_lock(self) -> None:
        with tempfile.TemporaryDirectory() as directory, ThreadPoolExecutor(max_workers=1) as pool:
            root = Path(directory)
            cache = PersistentScanCache(root / "scan.pickle")
            attempted = Event()
            lock = fcntl.flock

            def observe(fd: int, operation: int) -> None:
                attempted.set()
                lock(fd, operation)

            with transcripts.scan_lock(root), patch.object(fcntl, "flock", observe):
                second = pool.submit(scan_calls, root / "claude", root / "codex", cache=cache)
                self.assertTrue(attempted.wait(timeout=5))
                self.assertFalse(second.done())
            self.assertEqual(second.result(timeout=5), [])

    def test_migration_discards_remembered_html_before_append(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            path = root / "claude" / "session.jsonl"
            _claude_tools(path, [
                ("Write", {"file_path": "page.html", "content": "grim /tmp/front.png"}, False),
                ("Bash", {"command": "bash page.html"}, False),
            ], "/fictional/studio")
            rows = path.read_text().splitlines(keepends=True)
            _ = path.write_text("".join(rows[:2]))
            cache = PersistentScanCache(root / "scan.pickle")
            _ = scan_calls(path.parent, root / "codex", cache=cache)
            old = _legacy_cache(cache)
            scripts = old.files[str(path)].progress.remembered_scripts
            scripts["/fictional/studio/page.html"] = RememberedScript("grim /tmp/front.png")
            _ = cache.path.write_bytes(pickle.dumps(old))
            with path.open("a") as target:
                _ = target.write("".join(rows[2:]))
            result = scan_calls(path.parent, root / "codex", cache=cache)
            self.assertEqual(result, scan_calls(path.parent, root / "codex"))
            self.assertEqual(result, [])
            self.assertFalse(_legacy_cache(cache).files[str(path)].progress.remembered_scripts)

    def test_migration_drops_pending_html_use_before_result(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            path = root / "claude" / "session.jsonl"
            cwd = "/fictional/studio"
            _claude_tools(path, [
                ("Write", {"file_path": "page.html", "content": "grim /tmp/front.png"}, False),
                ("Bash", {"command": "bash page.html"}, False),
            ], cwd)
            rows = path.read_text().splitlines(keepends=True)
            _ = path.write_text("".join(rows[:3]))
            cache = PersistentScanCache(root / "scan.pickle")
            _ = scan_calls(path.parent, root / "codex", cache=cache)
            old = _legacy_cache(cache)
            progress = old.files[str(path)].progress
            assert isinstance(progress, transcripts.ClaudeTranscriptProgress)
            script = cwd + "/page.html"
            progress.remembered_scripts[script] = RememberedScript("grim /tmp/front.png")
            progress.pending_uses["1"] = transcripts.ClaudeToolUseAwaitingResult(
                START + timedelta(seconds=30), path.stem, "studio", "last_path", "shot", "grim",
                "bash page.html", script, 1, (script,), cwd,
            )
            _ = cache.path.write_bytes(pickle.dumps(old))
            migrated = scan_calls(path.parent, root / "codex", cache=cache)
            self.assertEqual(migrated.bytes_read, 0)
            self.assertFalse(_legacy_cache(cache).files[str(path)].progress.pending_uses)
            with path.open("a") as target:
                _ = target.write(rows[3])
            result = scan_calls(path.parent, root / "codex", cache=cache)
            fresh = scan_calls(path.parent, root / "codex")
            self.assertEqual(result, fresh)
            self.assertEqual(result, [])
            self.assertEqual(result.tool_events, fresh.tool_events)
            self.assertEqual(result.bytes_read, len(rows[3].encode()))

    def test_migration_rechecks_pending_wrapper_with_and_without_a_real_shot(self) -> None:
        for extra in ("", "grim /tmp/real.png\n"):
            with self.subTest(extra=extra), tempfile.TemporaryDirectory() as directory:
                root = Path(directory)
                path = root / "claude" / "session.jsonl"
                _claude_tools(path, [
                    ("Write", {"file_path": "page.html", "content": "grim /tmp/front.png"}, False),
                    ("Write", {"file_path": "wrapper.sh", "content": extra + "bash page.html"}, False),
                    ("Bash", {"command": "bash wrapper.sh"}, False),
                ], "/fictional/studio")
                rows = path.read_text().splitlines(keepends=True)
                _ = path.write_text("".join(rows[:-1]))
                cache = PersistentScanCache(root / "scan.pickle")
                with patch.object(transcripts, "NON_SCRIPT_SUFFIXES", transcripts.NON_SCRIPT_SUFFIXES - {".html"}):
                    _ = scan_calls(path.parent, root / "codex", cache=cache)
                legacy = _legacy_cache(cache)
                use = legacy.files[str(path)].progress.pending_uses["2"]
                self.assertTrue(use.script_path.endswith("wrapper.sh"))
                self.assertIn("/fictional/studio/page.html", use.script_paths)
                _ = cache.path.write_bytes(pickle.dumps(legacy))
                migrated = scan_calls(path.parent, root / "codex", cache=cache)
                self.assertEqual(migrated.bytes_read, 0)
                with path.open("a") as output:
                    _ = output.write(rows[-1])
                actual = scan_calls(path.parent, root / "codex", cache=cache)
                expected = scan_calls(path.parent, root / "codex")
                self.assertEqual(actual, expected)
                self.assertEqual(len(actual), int(bool(extra)))
                self.assertEqual(actual.tool_events, expected.tool_events)

    def test_compression_before_migration_reparses_completed_html_call(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            path = root / "claude" / "session.jsonl"
            _claude_tools(path, [
                ("Write", {"file_path": "page.html", "content": "grim /tmp/front.png"}, False),
                ("Bash", {"command": "bash page.html"}, False),
            ], "/fictional/studio")
            cache = PersistentScanCache(root / "scan.pickle")
            with patch.object(transcripts, "NON_SCRIPT_SUFFIXES", transcripts.NON_SCRIPT_SUFFIXES - {".html"}):
                before = scan_calls(path.parent, root / "codex", cache=cache)
            self.assertEqual(len(before), 1)
            _ = cache.path.write_bytes(pickle.dumps(_legacy_cache(cache)))
            archive = compressed_copy(path)
            actual = scan_calls(path.parent, root / "codex", cache=cache)
            fresh = scan_calls(path.parent, root / "codex")
            self.assertEqual(actual.bytes_read, archive.stat().st_size)
            self.assertEqual(actual, fresh)
            self.assertEqual(actual, [])
            self.assertEqual(actual.tool_events, fresh.tool_events)
            self.assertEqual(scan_calls(path.parent, root / "codex", cache=cache).bytes_read, 0)

    def test_stream_alternating_gaps(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            count = 300_000
            output = root / "episodes.jsonl"
            live: WeakSet[AttributedEpisodeGap] = WeakSet()

            def track(start: datetime, end: datetime, category: GapCategory) -> AttributedEpisodeGap:
                gap = AttributedEpisodeGap(start, end, category)
                live.add(gap)
                # Allow the writer and iterator to hold the previous and next gaps.
                self.assertLessEqual(len(live), 2, "The report retained completed gaps")
                return gap

            with patch.object(episode_module, "AttributedEpisodeGap", track):
                write_alternating_gaps(root, count, output)
            with output.open("rb") as source:
                # The category follows the opening brace of each gap.
                self.assertEqual(sum(chunk.count(b"{") for chunk in iter(lambda: source.read(65536), b"")),
                                 count + 2)

            for event_count in (10_000, 40_000):
                with self.subTest(event_count=event_count):
                    shot, events = alternating_events(root, event_count)
                    groups = {shot.transcript_path: [shot]}
                    stores = {shot.transcript_path: events}
                    expected = episode_module.write_scan_episodes(output, groups, {"mcp_brp"}, stores)
                    tracemalloc.start()
                    try:
                        reused = episode_module.write_scan_episodes(output, groups, {"mcp_brp"}, stores)
                        peak = tracemalloc.get_traced_memory()[1]
                    finally:
                        tracemalloc.stop()
                    self.assertEqual(reused, expected)
                    self.assertLess(peak, 2 * 1024 * 1024, f"Reused {output.stat().st_size} report bytes")

    def test_append_does_not_read_previous_event_stream(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            path = root / "claude" / "session.jsonl"
            _claude_case(path, [("Bash", "grim /tmp/front.png", "done"), ("Read", "", "text"),
                                ("Bash", "grim /tmp/back.png", "done")])
            rows = path.read_text().splitlines(keepends=True)
            _ = path.write_text("".join(rows[:2]))
            cache = PersistentScanCache(root / "scan.pickle")
            _ = scan_calls(path.parent, root / "codex", cache=cache)
            with path.open("a") as target:
                _ = target.write("".join(rows[2:]))
            with transcripts.scan_lock(root), patch.object(transcripts.EpisodeEvents, "_read", side_effect=AssertionError):
                result = scan_calls(path.parent, root / "codex", cache=cache, defer_events=True)
            self.assertEqual(len(result), 2)
            self.assertEqual(result.bytes_read, len("".join(rows[2:]).encode()))
            full = scan_calls(path.parent, root / "codex")
            output = root / "episodes.jsonl"
            write_episodes(output, split_episodes(result, 300, tool_events=result.event_records[str(path)]))
            self.assertEqual(read_episodes(output), split_episodes(full, 300, tool_events=full.tool_events))

            with transcripts.scan_lock(root):
                reused = scan_calls(path.parent, root / "codex", cache=cache, source_host="mac", defer_events=True)
            events = reused.event_records[str(path)]
            self.assertEqual([(event.agent, event.source_host) for event in events.all_events()],
                             [(event.agent, event.source_host) for event in full.tool_events])
            with events.windows() as windows:
                for split in (300, 900):
                    with self.subTest(split=split):
                        write_episodes(output, split_episodes(result, split, tool_events=windows))
                        self.assertEqual(read_episodes(output), split_episodes(full, split, tool_events=full.tool_events))

            for zone, reader_zone in ((timezone.utc, "UTC"), (None, "UTC"), (None, "America/New_York")):
                with self.subTest(zone=zone, reader_zone=reader_zone):
                    earlier = START - timedelta(days=2)
                    replacement = root / path.name
                    _claude_case(replacement, [("Read", "", "earlier")])
                    prefix = replacement.read_text().replace('"0"', '"earlier"')
                    for seconds in (0, 5):
                        stamp = START + timedelta(seconds=seconds)
                        local = (earlier + timedelta(seconds=seconds)).replace(tzinfo=zone)
                        prefix = prefix.replace(stamp.isoformat(), local.isoformat())
                    _ = replacement.write_text(prefix + "".join(rows))
                    _ = replacement.replace(path)
                    try:
                        with patch.dict(os.environ, {"TZ": "UTC"}):
                            time.tzset()
                            with transcripts.scan_lock(root):
                                mixed = scan_calls(path.parent, root / "codex", cache=cache, defer_events=True)
                            stored = mixed.event_records[str(path)]
                            os.environ["TZ"] = reader_zone
                            time.tzset()
                            with stored.windows() as windows:
                                self.assertEqual(list(windows.between(path.stem, START, START + timedelta(minutes=2))),
                                                 list(stored.between(path.stem, START, START + timedelta(minutes=2))))
                                for reader in (stored, windows):
                                    matches = reader.between(path.stem, earlier, earlier + timedelta(seconds=10))
                                    self.assertEqual([event.tool_use_id for event in matches], ["earlier"])
                    finally:
                        time.tzset()

    def test_cache_version_and_damage_trigger_cold_rebuild(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            transcript = root / "claude" / "version.jsonl"
            _claude_case(transcript, [("Bash", "python3 hana_shot.py shot", "saved /tmp/view.png")])
            cache = PersistentScanCache(root / "scan.pickle")
            self.assertEqual(len(scan_calls(root / "claude", root / "codex", cache=cache)), 1)
            state = _legacy_cache(cache)
            state.format_version -= 1
            _ = cache.path.write_bytes(pickle.dumps(state))
            rebuilt = scan_calls(root / "claude", root / "codex", cache=cache)
            self.assertEqual((len(rebuilt), rebuilt.bytes_read), (1, transcript.stat().st_size))
            _ = cache.path.write_bytes(b"\x80\x04invalid")
            repaired = scan_calls(root / "claude", root / "codex", cache=cache)
            self.assertEqual((len(repaired), repaired.bytes_read), (1, transcript.stat().st_size))

    def test_warm_cache_rebuilds_attribution_when_scratchpad_roots_change(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            repo = root / "widget"
            _ = subprocess.run(["git", "init", "-q", str(repo)], check=True)
            cwd = root / "claude-cache" / _claude_encoded(repo) / "session" / "scratchpad" / "probe"
            _project_cases(root, cwd)
            with (root / "codex" / "project.jsonl").open("a", encoding="utf-8") as output:
                _ = output.write(json.dumps({"padding": "x" * 2048}) + "\n")
            cache = PersistentScanCache(root / "scan.pickle")
            first = scan_calls(root / "claude", root / "codex", cache=cache, scratchpad_roots=(root,))
            self.assertEqual(sorted((call.agent, call.project, call.project_attribution) for call in first), [
                ("Claude", "widget", "scratchpad"), ("Codex", "widget", "scratchpad"),
            ])
            self.assertGreater(first.bytes_read, 0)
            self.assertEqual(scan_calls(root / "claude", root / "codex", cache=cache,
                                        scratchpad_roots=(root,)).bytes_read, 0)

            other_root = root / "other-temp-parent"
            other_root.mkdir()
            changed = scan_calls(root / "claude", root / "codex", cache=cache, scratchpad_roots=(other_root,))
            fresh = scan_calls(root / "claude", root / "codex", scratchpad_roots=(other_root,))
            self.assertEqual(sorted((call.agent, call.project, call.project_attribution) for call in changed), [
                ("Claude", "probe", "last_path"), ("Codex", "probe", "last_path"),
            ])
            self.assertEqual(changed, fresh)
            self.assertEqual(changed.bytes_read, first.bytes_read)
            self.assertEqual(scan_calls(root / "claude", root / "codex", cache=cache,
                                        scratchpad_roots=(other_root,)).bytes_read, 0)

    def test_saved_cache_without_scratchpad_roots_reuses_default_attribution_without_rereading(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            _project_cases(root, Path("/fictional/studio"))
            cache = PersistentScanCache(root / "scan.pickle")
            first = scan_calls(root / "claude", root / "codex", cache=cache)
            self.assertEqual(sorted((call.agent, call.project, call.project_attribution) for call in first), [
                ("Claude", "studio", "last_path"), ("Codex", "studio", "last_path"),
            ])
            self.assertGreater(first.bytes_read, 0)
            state = _legacy_cache(cache)
            _ = cast(dict[str, object], vars(state)).pop("scratchpad_roots", None)
            _ = cache.path.write_bytes(pickle.dumps(state))

            reused = scan_calls(root / "claude", root / "codex", cache=cache)

            self.assertEqual(reused, first)
            self.assertEqual(reused.bytes_read, 0)
            self.assertIsInstance(cast(object, pickle.loads(cache.path.read_bytes())), ScanIndex)
            with patch.object(transcripts, "_migrate", side_effect=AssertionError):
                again = scan_calls(root / "claude", root / "codex", cache=cache)
            self.assertEqual(again.tool_events, first.tool_events)
            self.assertEqual(again.bytes_read, 0)

    def test_previous_cache_version_reparses_hana_source_searches(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            transcript = root / "claude" / "source-search.jsonl"
            _claude_case(transcript, [("Bash", "rg camera crates/hana/src", "found camera")])
            cache = PersistentScanCache(root / "scan.pickle")
            self.assertEqual(scan_calls(root / "claude", root / "codex", cache=cache).bytes_read,
                             transcript.stat().st_size)
            state = _legacy_cache(cache)
            state.format_version = 6
            for saved_transcript in state.files.values():
                saved_transcript.evidence.tool_events[:] = [
                    replace(event, category="other_brp") for event in saved_transcript.evidence.tool_events
                ]
            _ = cache.path.write_bytes(pickle.dumps(state))

            rebuilt = scan_calls(root / "claude", root / "codex", cache=cache)

            self.assertEqual([event.category for event in rebuilt.tool_events], ["file_reads_searches_and_edits"])
            self.assertEqual(rebuilt.bytes_read, transcript.stat().st_size)
            self.assertEqual(scan_calls(root / "claude", root / "codex", cache=cache).bytes_read, 0)

    def test_uncached_nonlocal_timing_matches_nonlocal_call(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            _claude_case(root / "claude" / "remote.jsonl", [
                ("Bash", "python3 hana_shot.py shot --view front", "saved /tmp/front.png"),
            ])
            timings = root / "timings.jsonl"
            _ = timings.write_text(json.dumps({
                "time": (START + timedelta(seconds=3)).isoformat(), "status": "success", "exit_code": 0,
                "session": {"state": "present", "value": "remote"}, "attempts": [
                    {"status": "success", "image_paths": ["/tmp/front.png"]},
                ],
            }) + "\n")
            calls = scan_calls(root / "claude", root / "codex", AvailableTimingSource(timings, "mac"),
                               source_host="mac")
            self.assertEqual(len(calls), 1)
            self.assertEqual(calls[0].source_host, "mac")
            self.assertIsInstance(calls[0].attempt_evidence, ExactOrderedCaptureAttempts)
            self.assertEqual(calls.invocations[0].identity.source_host, "mac")

    def test_cached_partial_json_line_completes_once(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            path = root / "claude" / "partial.jsonl"
            path.parent.mkdir()
            cache = PersistentScanCache(root / "scan.pickle")
            use = _claude_part(0, "partial", "assistant", {"type": "tool_use", "id": "shot",
                              "name": "Bash", "input": {"command": "python3 hana_shot.py shot"}})
            result = _claude_part(5, "partial", "user", {"type": "tool_result", "tool_use_id": "shot",
                                 "content": "saved /tmp/view.png"})
            encoded = json.dumps(use) + "\n"
            _ = path.write_text(encoded[:len(encoded) // 2])
            self.assertEqual(len(scan_calls(root / "claude", root / "codex", cache=cache)), 0)
            self.assertEqual(scan_calls(root / "claude", root / "codex", cache=cache).bytes_read, 0)
            with path.open("a") as target:
                _ = target.write(encoded[len(encoded) // 2:] + json.dumps(result) + "\n")
            calls = scan_calls(root / "claude", root / "codex", cache=cache)
            self.assertEqual(len(calls), 1)
            self.assertEqual(scan_calls(root / "claude", root / "codex", cache=cache).bytes_read, 0)

    def test_cached_script_write_and_removal(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            path = root / "claude" / "script.jsonl"
            _claude_tools(path, [
                ("Write", {"file_path": "shot.sh", "content": "grim /tmp/view.png"}, False),
                ("Bash", {"command": "bash shot.sh"}, False),
                ("Bash", {"command": "rm shot.sh"}, False),
                ("Bash", {"command": "bash shot.sh"}, False),
            ], "/fictional/studio")
            rows = path.read_text().splitlines(keepends=True)
            cache = PersistentScanCache(root / "scan.pickle")
            _ = path.write_text("".join(rows[:2]))
            first = scan_calls(root / "claude", root / "codex", cache=cache)
            self.assertEqual(len(first), 0)
            for end, expected in ((4, 1), (6, 1), (8, 1)):
                with path.open("a") as target:
                    _ = target.write("".join(rows[end - 2:end]))
                incremental = scan_calls(root / "claude", root / "codex", cache=cache)
                full = scan_calls(root / "claude", root / "codex")
                self.assertEqual(len(incremental), expected)
                self.assertEqual(incremental, full)
            self.assertEqual(scan_calls(root / "claude", root / "codex", cache=cache).bytes_read, 0)

    def test_cached_use_result_timing_and_later_citation(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            path = root / "claude" / "session.jsonl"
            path.parent.mkdir()
            cache = PersistentScanCache(root / "state" / "scan.pickle")
            timings = root / "timings.jsonl"
            use = {"timestamp": START.isoformat(), "cwd": "/fictional/studio", "sessionId": "session",
                   "type": "assistant", "message": {"content": [{"type": "tool_use", "id": "one", "name": "Bash",
                   "input": {"command": "python3 hana_shot.py shot --view front"}}]}}
            result = {"timestamp": (START + timedelta(seconds=20)).isoformat(), "cwd": "/fictional/studio",
                      "sessionId": "session", "type": "user", "message": {"content": [{"type": "tool_result",
                      "tool_use_id": "one", "content": "saved /tmp/kept.png"}]}}
            citation = {"timestamp": (START + timedelta(seconds=25)).isoformat(), "cwd": "/fictional/studio",
                        "sessionId": "session", "type": "assistant", "message": {"content": [{"type": "text",
                        "text": "Using /tmp/kept.png"}]}}
            _ = path.write_text(json.dumps(use) + "\n")
            first = scan_calls(root / "claude", root / "codex", cache=cache)
            self.assertEqual((len(first), first.bytes_read > 0), (0, True))
            timing: dict[str, object] = {"time": (START + timedelta(seconds=15)).isoformat(), "status": "success", "exit_code": 0,
                      "invocation_kind": "shot", "session": {"state": "present", "value": "session"},
                      "attempts": [{"status": "failure", "failure_reason": "black_capture", "image_paths": []},
                                   {"status": "success", "image_paths": ["/tmp/kept.png"]}]}
            _ = timings.write_text(json.dumps(timing) + "\n")
            second = scan_calls(root / "claude", root / "codex", AvailableTimingSource(timings, "local"), cache)
            self.assertEqual((len(second), len(second.invocations)), (0, 1))
            with path.open("a") as target:
                _ = target.write(json.dumps(result) + "\n")
            third = scan_calls(root / "claude", root / "codex", AvailableTimingSource(timings, "local"), cache)
            self.assertEqual((len(third), len(third[0].attempt_evidence.captures)
                              if isinstance(third[0].attempt_evidence, ExactOrderedCaptureAttempts) else -1), (1, 2))
            with path.open("a") as target:
                _ = target.write(json.dumps(citation) + "\n")
            fourth = scan_calls(root / "claude", root / "codex", AvailableTimingSource(timings, "local"), cache)
            episodes = split_episodes(fourth, 300)
            self.assertEqual([episode.kept_shot for episode in episodes], [OneCitedShot(1)])
            self.assertIsInstance(episodes[0].attempt_count_evidence, ExactAttemptCountFromOrderedCaptures)
            saved = root / "episodes.jsonl"
            write_episodes(saved, episodes)
            self.assertIsInstance(read_episodes(saved)[0].attempt_count_evidence, ExactAttemptCountFromOrderedCaptures)
            quiet = scan_calls(root / "claude", root / "codex", AvailableTimingSource(timings, "local"), cache)
            self.assertEqual((len(quiet), quiet.bytes_read), (1, 0))

    def _script_calls(self, session: str) -> list[ToolCall]:
        calls = scan_calls(CLASSIFY / "claude" / "projects", CLASSIFY / "codex" / "sessions")
        return [call for call in calls if call.session_id == session]

    def test_source_mention_does_not_enter_script_name_filter(self) -> None:
        scripts: dict[str, RememberedScript] = {}
        _remember("/fictional/studio/main.py", 'print("world.query")\n', scripts)
        self.assertEqual(scripts, {})
        _remember("/fictional/studio/HANDOFF.md", "```sh\ngrim /tmp/view.png\n```\n", scripts)
        self.assertEqual(scripts, {})
        _remember("/fictional/studio/shot.sh", "grim /tmp/view.png\n", scripts)
        _remember("/fictional/studio/wrapper.sh", "bash shot.sh\n", scripts)
        self.assertEqual(set(scripts), {"/fictional/studio/shot.sh", "/fictional/studio/wrapper.sh"})
        _remember("/fictional/studio/wrapper.sh", "echo done\n", scripts)
        self.assertEqual(set(scripts), {"/fictional/studio/shot.sh"})
        _remember("/fictional/studio/shot.sh", "grim /tmp/view.png\necho changed\n", scripts)
        self.assertIn("/fictional/studio/shot.sh", scripts)
        _remember("/fictional/studio/shot.sh", 'echo "world.query"\n', scripts)
        self.assertEqual(scripts, {})

    def test_status_subcommand_of_shot_helper_is_related_call(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            content = 'import sys\nif sys.argv[1] == "shot":\n    rpc("brp_extras/screenshot")\nelse:\n    rpc("world.get")\n'
            _claude_tools(root / "claude" / "dispatch.jsonl", [
                ("Write", {"file_path": "helper.py", "content": content}, False),
                ("Bash", {"command": "python3 helper.py status"}, False),
                ("Bash", {"command": "python3 helper.py shot"}, False),
            ], "/fictional/studio")
            calls = scan_calls(root / "claude", root / "codex")
        self.assertEqual([(call.kind, call.image_count) for call in calls], [("other", 0), ("shot", 1)])
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            shell = 'case "$1" in\nshot) grim /tmp/view.png ;;\nquery) curl -d \'{"method":"world.get"}\' localhost ;;\nesac\n'
            _claude_tools(root / "claude" / "shell-dispatch.jsonl", [
                ("Write", {"file_path": "helper.sh", "content": shell}, False),
                ("Bash", {"command": "bash helper.sh query"}, False),
                ("Bash", {"command": "bash helper.sh shot"}, False),
            ], "/fictional/studio")
            calls = scan_calls(root / "claude", root / "codex")
        self.assertEqual([call.kind for call in calls], ["other", "shot"])
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            helper = ('import sys\n'
                      'def shot():\n    rpc("brp_extras/screenshot")\n'
                      'def shutdown():\n    rpc("brp_extras/shutdown")\n'
                      'if __name__ == "__main__":\n    exec(sys.argv[1])\n')
            _claude_tools(root / "claude" / "expression.jsonl", [
                ("Write", {"file_path": "helper.py", "content": helper}, False),
                ("Bash", {"command": "python3 helper.py 'shutdown()'"}, False),
                ("Bash", {"command": "python3 helper.py 'shot()'"}, False),
            ], "/fictional/studio")
            calls = scan_calls(root / "claude", root / "codex")
        self.assertEqual([call.kind for call in calls], ["shot"])
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            library = ('# usage: pose_shot <path>\n'
                       'rpc() { curl -d "$2" localhost; }\n'
                       'shot() { rpc brp_extras/screenshot "{}"; }\n'
                       'query() { rpc world.query "{}"; }\n'
                       'pose_shot() {\n  query\n  shot\n}\n')
            _claude_tools(root / "claude" / "sourced.jsonl", [
                ("Write", {"file_path": "brp.sh", "content": library}, False),
                ("Bash", {"command": "source brp.sh; query"}, False),
                ("Bash", {"command": "source brp.sh; shot"}, False),
            ], "/fictional/studio")
            calls = scan_calls(root / "claude", root / "codex")
        self.assertEqual([call.kind for call in calls], ["other", "shot"])
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            python = ('import argparse\nparser = argparse.ArgumentParser()\n'
                      'parser.add_argument("action", choices=["shot", "status"])\n'
                      'args = parser.parse_args()\n'
                      'if __name__ == "__main__":\n'
                      '    if args.action == "shot":\n'
                      '        rpc("brp_extras/screenshot")\n'
                      '    else:\n'
                      '        rpc("world.get")\n')
            _claude_tools(root / "claude" / "argparse.jsonl", [
                ("Write", {"file_path": "helper.py", "content": python}, False),
                ("Bash", {"command": "python3 helper.py status"}, False),
            ], "/fictional/studio")
            calls = scan_calls(root / "claude", root / "codex")
        self.assertEqual([call.kind for call in calls], ["other"])
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            helper = ('import sys\n'
                      'def shot():\n    rpc("brp_extras/screenshot")\n'
                      'def query():\n    rpc("world.get")\n'
                      'def main():\n'
                      '    args = sys.argv[1:]\n'
                      '    command = args[0]\n'
                      '    if command == "shot":\n        shot()\n'
                      '    elif command == "query":\n        query()\n'
                      'if __name__ == "__main__":\n    main()\n')
            _claude_tools(root / "claude" / "functions.jsonl", [
                ("Write", {"file_path": "helper.py", "content": helper}, False),
                ("Bash", {"command": "python3 helper.py query"}, False),
                ("Bash", {"command": "python3 helper.py shot"}, False),
            ], "/fictional/studio")
            calls = scan_calls(root / "claude", root / "codex")
        self.assertEqual([call.kind for call in calls], ["other", "shot"])

    def test_option_values_shell_positions_and_command_words_select_branches(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            python = ('import argparse\nparser = argparse.ArgumentParser()\n'
                      'parser.add_argument("--mode", "-m")\nargs = parser.parse_args()\n'
                      'if args.mode == "shot":\n    rpc("brp_extras/screenshot")\n'
                      'else:\n    rpc("world.get")\n')
            _claude_tools(root / "claude" / "options.jsonl", [
                ("Write", {"file_path": "helper.py", "content": python}, False),
                *(("Bash", {"command": f"python3 helper.py {option}"}, False)
                  for option in ("--mode shot", "-m shot", "--mode=shot", "--mode status", "-m status", "--mode=status")),
            ], "/fictional/studio")
            shell = ('if [[ "$2" == shot ]]; then\n'
                     '  grim /tmp/view.png\nelse\n'
                     '  curl -d \'{"method":"world.get"}\' localhost\nfi\n')
            _claude_tools(root / "claude" / "positions.jsonl", [
                ("Write", {"file_path": "helper.sh", "content": shell}, False),
                ("Bash", {"command": "bash helper.sh ignored status"}, False),
                ("Bash", {"command": "bash helper.sh ignored shot"}, False),
                ("Write", {"file_path": "single.sh", "content":
                           'if [ $1 = shot ]; then grim /tmp/view.png; else curl -d \'{"method":"world.get"}\' localhost; fi'}, False),
                ("Bash", {"command": "bash single.sh status"}, False),
                ("Bash", {"command": "bash single.sh shot"}, False),
                ("Write", {"file_path": "double.sh", "content":
                           'if [[ $1 = "shot" ]]; then grim /tmp/view.png; else curl -d \'{"method":"world.get"}\' localhost; fi'}, False),
                ("Bash", {"command": "bash double.sh status"}, False),
                ("Bash", {"command": "bash double.sh shot"}, False),
            ], "/fictional/studio")
            library = ('shot() { grim /tmp/view.png; }\n'
                       'query() { curl -d \'{"method":"world.get"}\' localhost; }\n')
            _claude_tools(root / "claude" / "library.jsonl", [
                ("Write", {"file_path": "brp.sh", "content": library}, False),
                ("Bash", {"command": "source brp.sh; echo shot; query"}, False),
                ("Bash", {"command": "source brp.sh; shot"}, False),
            ], "/fictional/studio")
            calls = scan_calls(root / "claude", root / "codex")
        by_session = {session: [call.kind for call in calls if call.session_id == session]
                      for session in ("options", "positions", "library")}
        self.assertEqual(by_session, {
            "options": ["shot", "shot", "shot", "other", "other", "other"],
            "positions": ["other", "shot", "other", "shot", "other", "shot"],
            "library": ["other", "shot"],
        })

    def test_each_script_run_contributes_images_and_paths(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            shot = "curl -d '{\"method\":\"brp_extras/screenshot\"}' localhost\n"
            _claude_tools(root / "claude" / "multiple.jsonl", [
                ("Write", {"file_path": "a.sh", "content": shot}, False),
                ("Write", {"file_path": "b.sh", "content": shot}, False),
                ("Bash", {"command": "bash a.sh; bash b.sh; bash a.sh"}, False),
            ], "/fictional/studio")
            calls = scan_calls(root / "claude", root / "codex")
        self.assertEqual([(call.image_count, call.script_paths) for call in calls], [
            (3, ("/fictional/studio/a.sh", "/fictional/studio/b.sh", "/fictional/studio/a.sh")),
        ])

    def test_scratchpad_decodes_punctuation_and_missing_worktree(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            repo = root / "hana_catalyst"
            repo.mkdir()
            _ = subprocess.run(["git", "init", "-q", str(repo)], check=True)
            missing = root / "hana_catalyst-feature"
            encoded_live = _claude_encoded(repo)
            encoded_missing = _claude_encoded(missing)
            for label, encoded in (("live", encoded_live), ("missing", encoded_missing)):
                _claude_case(root / "claude" / f"{label}.jsonl", [
                    ("mcp__brp__brp_extras_screenshot", "", "saved x.png"),
                ], f"{root}/claude-1/{encoded}/session/scratchpad")
            _claude_case(root / "claude" / "main.jsonl", [
                ("mcp__brp__brp_extras_screenshot", "", "saved y.png"),
            ], str(repo))
            calls = scan_calls(root / "claude", root / "codex", scratchpad_roots=(root,))
        by_name = {Path(call.transcript_path).stem: call for call in calls}
        self.assertEqual(by_name["live"].project, "hana_catalyst")
        self.assertEqual(by_name["live"].project_attribution, "scratchpad")
        self.assertEqual(by_name["missing"].project, "hana_catalyst")
        self.assertEqual(by_name["missing"].project_attribution, "removed_worktree")

    def test_scratchpad_removed_worktree_matches_repository_outside_parent(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            repositories = root / "repositories"
            worktrees = root / "worktrees"
            repositories.mkdir()
            worktrees.mkdir()
            for name in ("hana_catalyst", "render.engine"):
                repo = repositories / name
                repo.mkdir()
                _ = subprocess.run(["git", "init", "-q", str(repo)], check=True)
                _claude_case(root / "claude" / f"repo-{name}.jsonl", [
                    ("mcp__brp__brp_extras_screenshot", "", "saved a.png"),
                ], str(repo))
            for name in ("hana_catalyst-feature", "render.engine-feature", "absent-project-feature"):
                target = worktrees / name
                encoded = _claude_encoded(target)
                _claude_case(root / "claude" / f"missing-{name}.jsonl", [
                    ("mcp__brp__brp_extras_screenshot", "", "saved b.png"),
                ], f"{root}/claude-1/{encoded}/session/scratchpad")
            calls = scan_calls(root / "claude", root / "codex", scratchpad_roots=(root,))
        by_name = {Path(call.transcript_path).stem: call for call in calls}
        self.assertEqual((by_name["missing-hana_catalyst-feature"].project,
                          by_name["missing-hana_catalyst-feature"].project_attribution),
                         ("hana_catalyst", "removed_worktree"))
        self.assertEqual((by_name["missing-render.engine-feature"].project,
                          by_name["missing-render.engine-feature"].project_attribution),
                         ("render.engine", "removed_worktree"))
        self.assertEqual((by_name["missing-absent-project-feature"].project,
                          by_name["missing-absent-project-feature"].project_attribution),
                         ("absent-project-feature", "scratchpad_target_missing"))

    def test_repository_under_scratchpad_shape_outside_configured_root_keeps_repository_attribution(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            repo = root / "claude-9" / _claude_encoded(Path("/x/y")) / "s" / "scratchpad" / "repo"
            repo.mkdir(parents=True)
            _ = subprocess.run(["git", "init", "-q", str(repo)], check=True)
            other_root = root / "other-temp-parent"
            other_root.mkdir()
            self._assert_cwd_attribution(root, repo, (other_root,), "repo", "repository")

    def test_scratchpad_decodes_nested_repository_without_decoding_outer_project(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            outer = root / "outer"
            _ = subprocess.run(["git", "init", "-q", str(outer)], check=True)
            repo = root / "claude-9" / _claude_encoded(outer) / "s" / "scratchpad" / "repo"
            repo.mkdir(parents=True)
            _ = subprocess.run(["git", "init", "-q", str(repo)], check=True)
            cwd = root / "claude-1" / _claude_encoded(repo) / "session" / "scratchpad"
            self._assert_cwd_attribution(root, cwd, (root,), "repo", "scratchpad")

    def test_python_wrapper_runs_remembered_shell_shot(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            _claude_tools(root / "claude" / "nested.jsonl", [
                ("Write", {"file_path": "shot.sh", "content": "curl -d '{\"method\":\"brp_extras/screenshot\"}' localhost"}, False),
                ("Write", {"file_path": "wrapper.py", "content": 'import subprocess\nsubprocess.run(["bash", "shot.sh"])\n'}, False),
                ("Bash", {"command": "python3 wrapper.py"}, False),
            ], "/fictional/studio")
            calls = scan_calls(root / "claude", root / "codex")
        self.assertEqual([(call.kind, call.image_count) for call in calls], [("shot", 1)])

    def test_exec_family_and_subprocess_run_link_script_arguments(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            wrappers = [
                *(f'os.{name}("/bin/bash", ["bash", "shot.sh"]{", {}" if name.endswith("e") else ""})'
                  for name in ("execv", "execve", "execvp", "execvpe")),
                *(f'os.{name}("/bin/bash", "bash", "shot.sh"{", {}" if name.endswith("e") else ""})'
                  for name in ("execl", "execle", "execlp", "execlpe")),
                'subprocess.run(["bash", "shot.sh"])',
            ]
            tools: list[tuple[str, dict[str, object], bool]] = [
                ("Write", {"file_path": "shot.sh", "content": "grim /tmp/view.png"}, False),
            ]
            for index, wrapper in enumerate(wrappers):
                tools.extend((
                    ("Write", {"file_path": f"wrapper{index}.py", "content": f"import os, subprocess\n{wrapper}\n"}, False),
                    ("Bash", {"command": f"python3 wrapper{index}.py"}, False),
                ))
            _claude_tools(root / "claude" / "exec-family.jsonl", tools, "/fictional/studio")
            calls = scan_calls(root / "claude", root / "codex")
        self.assertEqual([(call.kind, call.image_count) for call in calls], [("shot", 1)] * len(wrappers))

    def test_heredoc_write_after_cd_uses_new_directory(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            _claude_case(root / "claude" / "cd-write.jsonl", [
                ("Bash", "cd shots && cat > shot.sh <<'EOF'\ncurl -d '{\"method\":\"brp_extras/screenshot\"}' localhost\nEOF", "done"),
                ("Bash", "bash shots/shot.sh", "done"),
            ])
            calls = scan_calls(root / "claude", root / "codex")
        self.assertEqual([call.script_path for call in calls], ["/fictional/studio/shots/shot.sh"])

    def test_failed_edit_keeps_last_successful_script(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            content = "curl -d '{\"method\":\"brp_extras/screenshot\"}' localhost"
            _claude_tools(root / "claude" / "failed-edit.jsonl", [
                ("Write", {"file_path": "shot.sh", "content": content}, False),
                ("Edit", {"file_path": "shot.sh", "old_string": content, "new_string": "echo done"}, True),
                ("Bash", {"command": "bash shot.sh"}, False),
            ], "/fictional/studio")
            calls = scan_calls(root / "claude", root / "codex")
        self.assertEqual([(call.kind, call.image_count) for call in calls], [("shot", 1)])

    def test_only_executed_calls_inside_loops_multiply(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            shell = "# brp_extras/screenshot\nfor i in 1 2 3; do echo ready; done\ncurl -d '{\"method\":\"brp_extras/screenshot\"}' localhost\n"
            python = 'for i in [1, 2, 3]:\n    rpc("brp_extras/screenshot")\n'
            _claude_tools(root / "claude" / "loops.jsonl", [
                ("Write", {"file_path": "one.sh", "content": shell}, False),
                ("Write", {"file_path": "three.py", "content": python}, False),
                ("Bash", {"command": "bash one.sh"}, False),
                ("Bash", {"command": "python3 three.py"}, False),
            ], "/fictional/studio")
            calls = scan_calls(root / "claude", root / "codex")
        self.assertEqual([call.image_count for call in calls], [1, 3])

    def test_python_ranges_and_called_functions_set_image_counts(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            bodies = [
                'for _ in range(3):\n    rpc("brp_extras/screenshot")\n',
                'for _ in range(2, 5):\n    rpc("brp_extras/screenshot")\n',
                'for _ in range(1, 7, 2):\n    rpc("brp_extras/screenshot")\n',
                'for _ in range(limit):\n    rpc("brp_extras/screenshot")\n',
                'def shot():\n    rpc("brp_extras/screenshot")\nshot()\nshot()\n',
                'def unused():\n    rpc("brp_extras/screenshot")\nprint("ready")\n',
            ]
            tools: list[tuple[str, dict[str, object], bool]] = []
            for index, body in enumerate(bodies):
                tools.extend((
                    ("Write", {"file_path": f"count{index}.py", "content": body}, False),
                    ("Bash", {"command": f"python3 count{index}.py"}, False),
                ))
            _claude_tools(root / "claude" / "python-counts.jsonl", tools, "/fictional/studio")
            calls = scan_calls(root / "claude", root / "codex")
        self.assertEqual([call.image_count for call in calls], [3, 3, 3, 1, 2])

    def test_python_function_references_and_decorators_count_screenshots(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            shot = 'def shoot():\n    rpc("brp_extras/screenshot")\n'
            bodies = [
                shot + 'threading.Thread(target=shoot).start()\n',
                shot + 'for _ in range(3):\n    executor.submit(shoot, view)\n',
                shot + 'list(map(shoot, views))\n',
                shot + 'handler = shoot\n',
                '@app.command()\n' + shot,
            ]
            tools: list[tuple[str, dict[str, object], bool]] = []
            for index, body in enumerate(bodies):
                tools.extend((
                    ("Write", {"file_path": f"reference{index}.py", "content": body}, False),
                    ("Bash", {"command": f"python3 reference{index}.py"}, False),
                ))
            _claude_tools(root / "claude" / "references.jsonl", tools, "/fictional/studio")
            calls = scan_calls(root / "claude", root / "codex")
        self.assertEqual([call.image_count for call in calls], [1, 3, 1, 1, 1])

    def test_written_executable_with_other_suffix_is_remembered(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            _claude_tools(root / "claude" / "suffix.jsonl", [
                ("Write", {"file_path": "shot.command", "content": "grim /tmp/view.png"}, False),
                ("Bash", {"command": "./shot.command"}, False),
            ], "/fictional/studio")
            calls = scan_calls(root / "claude", root / "codex")
        self.assertEqual([(call.kind, call.script_path) for call in calls], [("shot", "/fictional/studio/shot.command")])

    def test_existing_non_repository_prefix_keeps_last_path(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            repo = root / "hana"
            repo.mkdir()
            _ = subprocess.run(["git", "init", "-q", str(repo)], check=True)
            notes = root / "hana-notes"
            notes.mkdir()
            for name, cwd in (("repo", repo), ("notes", notes)):
                _claude_case(root / "claude" / f"{name}.jsonl", [
                    ("mcp__brp__brp_extras_screenshot", "", "saved x.png"),
                ], str(cwd))
            calls = scan_calls(root / "claude", root / "codex", scratchpad_roots=(root,))
        notes_call = next(call for call in calls if Path(call.transcript_path).stem == "notes")
        self.assertEqual((notes_call.project, notes_call.project_attribution), ("hana-notes", "last_path"))

    def test_shell_rm_forgets_remembered_script_after_cd(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            _claude_tools(root / "claude" / "removed.jsonl", [
                ("Write", {"file_path": "shots/shot.sh", "content": "grim /tmp/view.png"}, False),
                ("Bash", {"command": "cd shots && rm -f shot.sh"}, False),
                ("Bash", {"command": "bash shots/shot.sh"}, False),
            ], "/fictional/studio")
            calls = scan_calls(root / "claude", root / "codex")
        self.assertEqual(calls, [])

    def test_same_command_removal_precedes_later_script_run(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            for session, command in (("before", "rm shot.sh; bash shot.sh"),
                                     ("after", "bash shot.sh; rm shot.sh")):
                _claude_tools(root / "claude" / f"{session}.jsonl", [
                    ("Write", {"file_path": "shot.sh", "content": "grim /tmp/view.png"}, False),
                    ("Bash", {"command": command}, False),
                ], "/fictional/studio")
            calls = scan_calls(root / "claude", root / "codex")
        self.assertEqual([(call.session_id, call.kind) for call in calls], [("after", "shot")])

    def test_html_skips_shell_parsing_and_keeps_citations(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            document = '<!doctype html><img src="/tmp/front.png"><div title="hana/' + "a " * 500_000 + '">'
            _claude_tools(root / "claude/session.jsonl", [
                ("Bash", {"command": "python3 hana_shot.py shot --output /tmp/front.png"}, False),
                ("Write", {"file_path": "page.HTML", "content": document}, False),
            ], "/fictional/studio")
            path = root / "claude/session.jsonl"
            _ = path.write_text(path.read_text().replace('"done"', '"saved /tmp/front.png"', 1))
            with patch.object(transcripts, "_shell_classification", wraps=_shell_classification) as classify:
                calls = scan_calls(root / "claude", root / "codex")
            self.assertFalse(any(call.args[0] == document for call in classify.call_args_list))
            self.assertEqual([call.cited_image_paths for call in calls], [("/tmp/front.png",)])

    def test_claude_write_then_later_relative_python_run_counts(self) -> None:
        calls = self._script_calls("write-run")
        self.assertEqual([(call.kind, call.source, call.image_count) for call in calls], [
            ("shot", "bash_brp", 1),
        ])
        self.assertEqual([call.script_path for call in calls], ["/fictional/studio/shot.py"])

    def test_cat_heredoc_then_later_direct_run_counts(self) -> None:
        calls = self._script_calls("cat-run")
        self.assertEqual([(call.kind, call.source) for call in calls], [("shot", "bash_brp")])

    def test_codex_apply_patch_then_later_python_run_counts(self) -> None:
        calls = self._script_calls("patch-run")
        self.assertEqual([(call.agent, call.kind, call.source) for call in calls], [
            ("Codex", "shot", "bash_brp"),
        ])

    def test_script_sourcing_remembered_screenshot_script_counts(self) -> None:
        calls = self._script_calls("source-run")
        self.assertEqual([(call.kind, call.source) for call in calls], [("shot", "bash_brp")])

    def test_written_script_without_run_does_not_count(self) -> None:
        self.assertEqual(self._script_calls("write-only"), [])

    def test_edit_removing_screenshot_call_prevents_later_run(self) -> None:
        self.assertEqual(self._script_calls("edit-remove"), [])

    def test_cat_append_adds_screenshot_call_to_later_run(self) -> None:
        calls = self._script_calls("cat-append")
        self.assertEqual([(call.kind, call.source) for call in calls], [("shot", "bash_brp")])

    def test_write_replacement_removes_screenshot_call(self) -> None:
        self.assertEqual(self._script_calls("write-replace"), [])

    def test_patch_deletion_removes_screenshot_call(self) -> None:
        self.assertEqual(self._script_calls("patch-delete"), [])

    def test_loop_with_three_screenshot_calls_counts_three_images(self) -> None:
        calls = self._script_calls("loop-three")
        self.assertEqual([(call.kind, call.image_count) for call in calls], [("shot", 3)])

    def test_script_result_with_two_distinct_png_paths_counts_two_images(self) -> None:
        calls = self._script_calls("two-png")
        self.assertEqual([(call.kind, call.image_count) for call in calls], [("shot", 2)])

    def test_script_with_two_screenshot_calls_and_no_paths_counts_two_images(self) -> None:
        calls = self._script_calls("two-in-script")
        self.assertEqual([(call.kind, call.image_count) for call in calls], [("shot", 2)])

    def test_later_run_of_related_brp_script_is_related_call(self) -> None:
        calls = self._script_calls("related-run")
        self.assertEqual([(call.kind, call.source, call.image_count) for call in calls], [
            ("other", "bash_brp", 0),
        ])

    def test_second_pending_id_on_multi_result_line_is_read(self) -> None:
        calls = self._script_calls("multi-result")
        self.assertEqual([(call.kind, call.image_count) for call in calls], [("shot", 1)])

    def test_scratchpad_cwd_uses_encoded_project(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            repo = root / "widget"
            worktree = root / "widget-enhancements"
            _ = subprocess.run(["git", "init", "-q", str(repo)], check=True)
            _ = subprocess.run([
                "git", "-C", str(repo), "-c", "user.name=Test", "-c", "user.email=test@example.invalid",
                "commit", "-q", "--allow-empty", "-m", "initial",
            ], check=True)
            _ = subprocess.run([
                "git", "-C", str(repo), "worktree", "add", "-q", "-b", "enhancements", str(worktree),
            ], check=True)
            encoded = _claude_encoded(worktree)
            cwd = str(root / "claude-1000" / encoded / "session" / "scratchpad" / "run")
            _claude_case(root / "claude" / "scratchpad.jsonl", [
                ("mcp__brp__brp_extras_screenshot", "", "saved /tmp/pad.png"),
            ], cwd)
            calls = scan_calls(root / "claude", root / "codex", scratchpad_roots=(root,))
        self.assertEqual([call.project for call in calls], ["widget"])
        self.assertEqual([call.project_attribution for call in calls], ["scratchpad"])

    def test_timeout_wrapper_runs_remembered_script(self) -> None:
        calls = self._script_calls("wrapper-run")
        self.assertEqual([(call.kind, call.source) for call in calls], [("shot", "bash_brp")])

    def test_scripted_scan_saves_episodes_and_survey(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            state_dir = Path(directory)
            result = subprocess.run(
                [
                    str(Path(__file__).resolve().parents[1] / "lib/py"), str(Path(__file__).parent / "shot_report.py"), "scan",
                    "--state-dir", str(state_dir),
                    "--claude-root", str(CLASSIFY / "claude" / "projects"),
                    "--codex-root", str(CLASSIFY / "codex" / "sessions"),
                    "--timings-path", str(state_dir / "fixture-timings.jsonl"),
                ],
                capture_output=True, text=True, check=False,
            )
            self.assertEqual(result.returncode, 0, result.stderr)
            episodes = [cast(dict[str, object], json.loads(line)) for line in
                        (state_dir / "episodes.jsonl").read_text(encoding="utf-8").splitlines()]
            survey = cast(dict[str, list[int]], json.loads(
                (state_dir / "survey.json").read_text(encoding="utf-8")
            ))
        by_session = {
            str(episode["session_id"]): episode for episode in episodes
            if episode["split"] == 300
        }
        self.assertEqual(by_session["write-run"]["screenshot_count"], 1)
        self.assertEqual(by_session["patch-run"]["screenshot_count"], 1)
        self.assertEqual(by_session["loop-three"]["image_count"], 3)
        self.assertEqual(by_session["two-png"]["image_count"], 2)
        self.assertNotIn("write-only", by_session)
        self.assertNotIn("edit-remove", by_session)
        self.assertEqual(survey["bash_brp"], [10, 10, 1])

    def _assert_shell_cases(self, group: str, kind: str, source: str) -> None:
        for command in EXECUTION_CASES[group]:
            with self.subTest(command=command):
                classified = _classify("Bash", {"command": command})
                self.assertIsNotNone(classified)
                if classified is not None:
                    self.assertEqual(classified[:2], (kind, source))

    def test_positional_method_arguments_count(self) -> None:
        self._assert_shell_cases("positional", "shot", "bash_brp")

    def test_python_call_literal_counts(self) -> None:
        self._assert_shell_cases("python_call", "shot", "bash_brp")

    def test_interpreter_heredoc_and_written_script_run_count(self) -> None:
        self._assert_shell_cases("heredoc", "shot", "bash_brp")

    def test_compound_shell_commands_count(self) -> None:
        self._assert_shell_cases("compound", "shot", "bash_brp")

    def test_wrapped_and_nested_commands_count(self) -> None:
        for command in EXECUTION_CASES["wrapped"]:
            with self.subTest(command=command):
                classified = _classify("Bash", {"command": command})
                self.assertIsNotNone(classified)
                if classified is not None:
                    self.assertEqual(classified[0], "shot")

    def test_text_and_unrun_script_mentions_do_not_count(self) -> None:
        for command in EXECUTION_CASES["text_only"]:
            with self.subTest(command=command):
                self.assertIsNone(_classify("Bash", {"command": command}))

    def test_other_positional_and_python_methods_are_related_calls(self) -> None:
        self._assert_shell_cases("other", "other", "bash_brp")

    def test_codex_exec_patch_without_shell_call_is_not_a_command(self) -> None:
        patch = "const patch=\"*** Begin Patch\\n+rpc('brp_extras/screenshot', {})\"; await tools.apply_patch(patch)"
        self.assertIsNone(_classify("functions.exec", {"input": patch}))

    def test_later_screenshot_takes_priority_over_related_call(self) -> None:
        for command in EXECUTION_CASES["later_shot"]:
            with self.subTest(command=command):
                classified = _classify("Bash", {"command": command})
                self.assertIsNotNone(classified)
                if classified is not None:
                    self.assertEqual(classified[0], "shot")

    def test_variable_program_can_pass_positional_method(self) -> None:
        self._assert_shell_cases("variable_runner", "shot", "bash_brp")

    def test_compound_heredoc_and_written_script_run_count(self) -> None:
        self._assert_shell_cases("compound_heredoc", "shot", "bash_brp")

    def test_assigned_request_sent_by_curl_counts(self) -> None:
        self._assert_shell_cases("assigned_request", "shot", "bash_brp")

    def test_interpreter_options_import_and_parameter_expansion_count(self) -> None:
        self._assert_shell_cases("script_execution", "shot", "bash_brp")

    def test_piped_hana_shot_counts_with_distinct_result_images(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            _claude_case(root / "claude" / "hana.jsonl", [(
                "Bash", CASES["piped_hana"],
                "saved /tmp/a.png and /tmp/b.png; again /tmp/a.png and scene.png",
            )])
            calls = scan_calls(root / "claude", root / "codex")
            self.assertEqual([(call.source, call.image_count) for call in calls], [("hana_shot", 3)])

    def test_piped_curl_shot_counts_one_image(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            _claude_case(root / "claude" / "curl.jsonl", [(
                "Bash", CASES["piped_curl"], "saved /tmp/shot.png",
            )])
            calls = scan_calls(root / "claude", root / "codex")
            self.assertEqual([(call.source, call.image_count) for call in calls], [("bash_brp", 1)])

    def test_searches_do_not_take_screenshots_in_shell_or_codex_wrapper(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            searches = [CASES["search_hana"], CASES["search_brp"]]
            _claude_case(root / "claude" / "search.jsonl", [("Bash", command, "matches") for command in searches])
            _codex_case(root / "codex" / "search.jsonl", searches)
            _codex_case(root / "codex" / "packed.jsonl", searches, packed=True)
            self.assertEqual(scan_calls(root / "claude", root / "codex"), [])

    def test_codex_exec_wrapper_counts_only_its_shell_shot(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            _codex_case(root / "codex" / "shot.jsonl", [CASES["piped_curl"]], packed=True)
            calls = scan_calls(root / "claude", root / "codex")
            self.assertEqual([(call.source, call.image_count) for call in calls], [("bash_brp", 1)])

    def test_search_segment_does_not_hide_a_later_shot(self) -> None:
        command = CASES["search_brp"] + " | head -3; cd /tmp && env MODE=shot python3 /tools/hana_shot.py shot --view main"
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            _claude_case(root / "claude" / "segments.jsonl", [("Bash", command, "saved /tmp/a.png")])
            calls = scan_calls(root / "claude", root / "codex")
            self.assertEqual([call.source for call in calls], ["hana_shot"])

    def test_heredoc_body_does_not_take_screenshot(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            _claude_case(root / "claude" / "heredoc.jsonl", [("Bash", CASES["heredoc"], "ok")])
            self.assertEqual(scan_calls(root / "claude", root / "codex"), [])

    def test_python_heredoc_posting_brp_method_is_a_shot(self) -> None:
        command = "python3 - <<'PY'\nimport requests\nrequests.post('http://localhost:15702', json={'method': 'brp_extras/screenshot'})\nPY"
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            _claude_case(root / "claude" / "python.jsonl", [("Bash", command, "saved /tmp/a.png")])
            calls = scan_calls(root / "claude", root / "codex")
            self.assertEqual([(call.kind, call.source) for call in calls], [("shot", "bash_brp")])

    def test_bash_move_starts_episode_before_curl_shot(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            _claude_case(root / "claude" / "move.jsonl", [
                ("Bash", CASES["move"], "ok"),
                ("Bash", CASES["skip"], "ok"),
                ("Bash", CASES["piped_curl"], "saved /tmp/shot.png"),
            ])
            calls = scan_calls(root / "claude", root / "codex")
            self.assertEqual([(call.kind, call.source) for call in calls], [
                ("other", "bash_brp"), ("shot", "bash_brp"),
            ])
            episodes = split_episodes(calls, 300)
            self.assertEqual(len(episodes), 1)
            self.assertEqual(episodes[0].start, START)
            self.assertEqual(episodes[0].other_call_count, 1)

    def test_browser_snapshot_alone_makes_no_episode(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            _claude_case(root / "claude" / "browser.jsonl", [
                ("mcp__playwright__browser_snapshot", "", "accessibility tree"),
            ])
            calls = scan_calls(root / "claude", root / "codex")
            self.assertEqual([(call.kind, call.image_count) for call in calls], [("other", 0)])
            self.assertEqual(split_episodes(calls, 300), [])

    def test_deleted_worktree_uses_live_repository_name(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            repo = root / "studio"
            repo.mkdir()
            _ = subprocess.run(["git", "init", "-q", str(repo)], check=True)
            missing = root / "studio-feature-old"
            _claude_case(root / "claude" / "missing.jsonl", [
                ("mcp__brp__brp_extras_screenshot", "", "saved /tmp/a.png"),
            ], str(missing))
            _claude_case(root / "claude" / "live.jsonl", [
                ("mcp__brp__brp_extras_screenshot", "", "saved /tmp/b.png"),
            ], str(repo))
            calls = scan_calls(root / "claude", root / "codex", scratchpad_roots=(root,))
            self.assertEqual({call.project for call in calls}, {"studio"})
            live = next(call for call in calls if Path(call.transcript_path).stem == "live")
            self.assertEqual(live.project_attribution, "repository")

    def test_deleted_worktree_uses_longest_live_repository_name(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            for name in ("studio", "studio-feature"):
                repo = root / name
                repo.mkdir()
                _ = subprocess.run(["git", "init", "-q", str(repo)], check=True)
                _claude_case(root / "claude" / f"{name}.jsonl", [
                    ("mcp__brp__brp_extras_screenshot", "", "saved /tmp/a.png"),
                ], str(repo))
            _claude_case(root / "claude" / "missing.jsonl", [
                ("mcp__brp__brp_extras_screenshot", "", "saved /tmp/b.png"),
            ], str(root / "studio-feature-old"))
            calls = scan_calls(root / "claude", root / "codex", scratchpad_roots=(root,))
            missing = next(call for call in calls if Path(call.transcript_path).stem == "missing")
            self.assertEqual(missing.project, "studio-feature")

    def test_later_claude_citations_link_to_result_paths(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            path = root / "claude" / "kept.jsonl"
            path.parent.mkdir()
            rows: list[dict[str, object]] = []

            def add(seconds: int, row_type: str, content: list[dict[str, object]], subtype: str = "") -> None:
                row: dict[str, object] = {
                    "timestamp": (START + timedelta(seconds=seconds)).isoformat(),
                    "cwd": "/fictional/studio", "sessionId": "kept", "type": row_type,
                    "message": {"role": "assistant" if row_type == "assistant" else "user", "content": content},
                }
                if subtype:
                    row["subtype"] = subtype
                rows.append(row)

            def shot(seconds: int, name: str, result: str) -> None:
                add(seconds, "assistant", [{"type": "tool_use", "id": name,
                                             "name": "mcp__brp__brp_extras_screenshot", "input": {}}])
                add(seconds + 5, "user", [{"type": "tool_result", "tool_use_id": name, "content": result}])

            shot(0, "a", "saved /tmp/a.png")
            shot(30, "b", "saved /tmp/b.png")
            add(40, "assistant", [{"type": "text", "text": "Using /tmp/b.png"}])
            add(50, "assistant", [{"type": "tool_use", "id": "write", "name": "Write",
                                    "input": {"file_path": "/tmp/report.md", "content": "See /tmp/a.png"}}])
            add(55, "user", [{"type": "tool_result", "tool_use_id": "write", "content": "saved"}])
            shot(1200, "c", "saved /tmp/c.png")
            add(1210, "user", [{"type": "text", "text": "What about /tmp/c.png?"}])
            add(1220, "assistant", [{"type": "tool_use", "id": "failed-write", "name": "Write",
                                      "input": {"file_path": "/tmp/report.md", "content": "See /tmp/c.png"}}])
            add(1225, "user", [{"type": "tool_result", "tool_use_id": "failed-write",
                                "content": "permission denied", "is_error": True}])
            add(1230, "assistant", [{"type": "tool_use", "id": "copy", "name": "Bash",
                                      "input": {"command": "cat /tmp/c.png > /tmp/copy.png"}}])
            add(1235, "user", [{"type": "tool_result", "tool_use_id": "copy", "content": "done"}])
            shot(2400, "d", "capture complete")
            add(2410, "assistant", [{"type": "text", "text": "Using /tmp/d.png"}])
            shot(3600, "e", "saved /tmp/e.png")
            add(3610, "system", [{"type": "text", "text": "checkpoint /tmp/e.png"}], "checkpoint")
            shot(4800, "f", "saved /tmp/f-first.png and /tmp/f-second.png")
            add(4810, "assistant", [{"type": "text", "text": "Using /tmp/f-first.png and /tmp/f-second.png"}])
            shot(6000, "g", "saved /tmp/g.png")
            shot(6030, "h", "saved /tmp/h.png")
            add(6040, "assistant", [{"type": "text", "text": "Using /tmp/h.png"}])
            shot(7200, "j", "saved /tmp/reused.png")
            shot(7230, "k", "saved /tmp/reused.png")
            add(7240, "assistant", [{"type": "text", "text": "Using /tmp/reused.png"}])
            shot(8400, "l", "saved /tmp/shell.png")
            add(8410, "assistant", [{"type": "tool_use", "id": "shell-write", "name": "Bash",
                                      "input": {"command": "echo 'See /tmp/shell.png' > /tmp/report.md"}}])
            add(8415, "user", [{"type": "tool_result", "tool_use_id": "shell-write", "content": "done"}])
            _ = path.write_text("".join(json.dumps(row) + "\n" for row in rows), encoding="utf-8")
            calls = scan_calls(root / "claude", root / "codex")
            episodes = split_episodes(calls, 300)
        self.assertEqual([call.image_paths for call in calls], [
            ("/tmp/a.png",), ("/tmp/b.png",), ("/tmp/c.png",), (), ("/tmp/e.png",),
            ("/tmp/f-first.png", "/tmp/f-second.png"),
            ("/tmp/g.png",), ("/tmp/h.png",),
            ("/tmp/reused.png",), ("/tmp/reused.png",),
            ("/tmp/shell.png",),
        ])
        self.assertEqual([call.cited_image_paths for call in calls], [
            ("/tmp/a.png",), ("/tmp/b.png",), (), (), ("/tmp/e.png",),
            ("/tmp/f-first.png", "/tmp/f-second.png"),
            (), ("/tmp/h.png",),
            (), ("/tmp/reused.png",),
            ("/tmp/shell.png",),
        ])
        self.assertEqual([episode.kept_shot for episode in episodes], [
            SeveralCitedShots(0, 2), NoneCited(), NoObservablePath(), OneCitedShot(0),
            SeveralCitedShots(0, 2),
            OneCitedShot(1),
            OneCitedShot(1),
            OneCitedShot(0),
        ])

    def test_codex_script_run_path_is_cited_by_later_message(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            path = root / "codex" / "kept.jsonl"
            path.parent.mkdir()
            rows: list[dict[str, object]] = [{
                "timestamp": START.isoformat(), "type": "session_meta",
                "payload": {"id": "kept-codex", "cwd": "/fictional/studio"},
            }]
            patch = "*** Begin Patch\n*** Add File: /fictional/studio/shot.py\n+rpc('brp_extras/screenshot', {})\n*** End Patch"
            for seconds, kind, call_id, value in (
                (0, "function_call", "write", {"name": "functions.apply_patch", "arguments": json.dumps({"input": patch})}),
                (5, "function_call_output", "write", {"output": "Success"}),
                (30, "function_call", "run", {"name": "functions.exec_command", "arguments": json.dumps({"cmd": "python3 shot.py"})}),
                (35, "function_call_output", "run", {"output": "saved /tmp/script.png"}),
            ):
                rows.append({"timestamp": (START + timedelta(seconds=seconds)).isoformat(),
                             "type": "response_item", "payload": {"type": kind, "call_id": call_id, **value}})
            rows.append({"timestamp": (START + timedelta(seconds=40)).isoformat(), "type": "response_item",
                         "payload": {"type": "message", "role": "assistant",
                                     "content": [{"type": "output_text", "text": "![shot](/tmp/script.png)"}]}})
            _ = path.write_text("".join(json.dumps(row) + "\n" for row in rows), encoding="utf-8")
            calls = scan_calls(root / "claude", root / "codex")
        self.assertEqual(len(calls), 1)
        self.assertEqual(calls[0].script_path, "/fictional/studio/shot.py")
        self.assertEqual(calls[0].image_paths, ("/tmp/script.png",))
        self.assertEqual(calls[0].cited_image_paths, ("/tmp/script.png",))

    def test_codex_patch_cites_added_text_only(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            path = root / "codex" / "patch-citation.jsonl"
            path.parent.mkdir()
            rows: list[dict[str, object]] = [{
                "timestamp": START.isoformat(), "type": "session_meta",
                "payload": {"id": "patch-citation", "cwd": "/fictional/studio"},
            }]
            for index, image in enumerate(("/tmp/a.png", "/tmp/b.png")):
                start = START + timedelta(seconds=index * 30)
                rows.extend((
                    {"timestamp": start.isoformat(), "type": "response_item", "payload": {
                        "type": "function_call", "name": "functions.exec_command", "call_id": str(index),
                        "arguments": json.dumps({"cmd": "python3 hana_shot.py shot --view demo"}),
                    }},
                    {"timestamp": (start + timedelta(seconds=5)).isoformat(), "type": "response_item", "payload": {
                        "type": "function_call_output", "call_id": str(index), "output": f"saved {image}",
                    }},
                ))
            rejected = "*** Begin Patch\n*** Update File: /tmp/report.md\n@@\n+See /tmp/a.png\n*** End Patch"
            rows.extend((
                {"timestamp": (START + timedelta(seconds=37)).isoformat(), "type": "response_item", "payload": {
                    "type": "function_call", "name": "functions.apply_patch", "call_id": "rejected",
                    "arguments": json.dumps({"input": rejected}),
                }},
                {"timestamp": (START + timedelta(seconds=38)).isoformat(), "type": "response_item", "payload": {
                    "type": "function_call_output", "call_id": "rejected", "output": "Failed to find expected lines",
                }},
            ))
            patch = "*** Begin Patch\n*** Update File: /tmp/a.png\n@@\n+See /tmp/b.png\n*** End Patch"
            rows.extend((
                {"timestamp": (START + timedelta(seconds=40)).isoformat(), "type": "response_item", "payload": {
                    "type": "function_call", "name": "functions.apply_patch", "call_id": "patch",
                    "arguments": json.dumps({"input": patch}),
                }},
                {"timestamp": (START + timedelta(seconds=45)).isoformat(), "type": "response_item", "payload": {
                    "type": "function_call_output", "call_id": "patch", "output": "Success",
                }},
            ))
            _ = path.write_text("".join(json.dumps(row) + "\n" for row in rows), encoding="utf-8")
            calls = scan_calls(root / "claude", root / "codex")
            episodes = split_episodes(calls, 300)
        self.assertEqual([call.cited_image_paths for call in calls], [(), ("/tmp/b.png",)])
        self.assertEqual([episode.kept_shot for episode in episodes], [OneCitedShot(1)])

    def test_timing_attempts_include_failed_views_before_a_kept_path(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            path = root / "claude" / "timed.jsonl"
            path.parent.mkdir()
            rows: list[dict[str, object]] = [
                {"timestamp": START.isoformat(), "type": "assistant", "cwd": "/fictional/studio",
                 "sessionId": "timed", "message": {"role": "assistant", "content": [{
                     "type": "tool_use", "id": "all", "name": "Bash",
                     "input": {"command": "python3 hana_shot.py shot --view all"},
                 }]}},
                {"timestamp": (START + timedelta(seconds=20)).isoformat(), "type": "user", "cwd": "/fictional/studio",
                 "sessionId": "timed", "message": {"role": "user", "content": [{
                     "type": "tool_result", "tool_use_id": "all", "content": "one view failed; one saved",
                 }]}},
                {"timestamp": (START + timedelta(seconds=30)).isoformat(), "type": "assistant", "cwd": "/fictional/studio",
                 "sessionId": "timed", "message": {"role": "assistant", "content": [{
                     "type": "text", "text": "Using /tmp/kept.png",
                 }]}},
            ]
            _ = path.write_text("".join(json.dumps(row) + "\n" for row in rows), encoding="utf-8")
            timing_path = root / "timings.jsonl"
            record: dict[str, object] = {
                "time": (START + timedelta(seconds=15)).isoformat(), "status": "failure", "exit_code": 1,
                "failure_reason": "black_capture", "session": {"state": "present", "value": "timed"},
                "attempts": [
                    {"status": "failure", "label": "front", "view": "front", "image_paths": [],
                     "failure_reason": "black_capture"},
                    {"status": "success", "label": "side", "view": "side", "image_paths": ["/tmp/kept.png"]},
                ],
            }
            old = {"time": START.replace(tzinfo=None).isoformat(), "label": "old", "total_ms": 10}
            for status, session in (("failure", {"state": "present", "value": "timed"}),
                                    ("success", {"state": "absent"})):
                with self.subTest(status=status):
                    record["status"] = status
                    record["exit_code"] = 1 if status == "failure" else 0
                    record["session"] = session
                    _ = timing_path.write_text(json.dumps(old) + "\n{bad json\n" + json.dumps(record) + "\n",
                                               encoding="utf-8")
                    calls = scan_calls(root / "claude", root / "codex", timing_path)
                    episodes = split_episodes(calls, 300)
                    self.assertEqual(len(calls), 1)
                    self.assertIsInstance(calls[0].attempt_evidence, ExactOrderedCaptureAttempts)
                    self.assertEqual(calls[0].image_paths, ("/tmp/kept.png",))
                    self.assertEqual(calls[0].cited_image_paths, ("/tmp/kept.png",))
                    self.assertEqual([episode.kept_shot for episode in episodes], [OneCitedShot(1)])

    def test_each_failed_or_uncited_attempt_identity_can_trigger_and_clear_a_retry(self) -> None:
        captures = (
            FailedCapture((), "black_capture", NamedCaptureView("front"), SelectedCaptureTarget("enemy")),
            SuccessfulCapture(("/tmp/side.png",), NamedCaptureView("side"), SelectedCaptureTarget("player")),
            SuccessfulCapture(("/tmp/top.png",), NamedCaptureView("top"), SelectedCaptureTarget("tower")),
        )
        attempts = (
            (captures, ("/tmp/side.png",)),
            ((SuccessfulCapture(("/tmp/front.png",), NamedCaptureView("front"),
                                SelectedCaptureTarget("other")),), ("/tmp/front.png",)),
            ((SuccessfulCapture(("/tmp/enemy.png",), NamedCaptureView("rear"),
                                SelectedCaptureTarget("enemy")),), ("/tmp/enemy.png",)),
            ((SuccessfulCapture(("/tmp/tower.png",), NamedCaptureView("overhead"),
                                SelectedCaptureTarget("tower")),), ("/tmp/tower.png",)),
            ((SuccessfulCapture(("/tmp/final.png",), NamedCaptureView("front"),
                                SelectedCaptureTarget("other")),), ("/tmp/final.png",)),
        )
        calls: list[ToolCall] = []
        events: list[TranscriptToolEvent] = []
        for index, (ordered_attempts, cited_paths) in enumerate(attempts):
            start = START + timedelta(seconds=index * 20)
            end = start + timedelta(seconds=10)
            use_id = f"shot-{index}"
            paths = tuple(path for attempt in ordered_attempts for path in attempt.image_paths)
            calls.append(ToolCall(
                start, end, "retry-identities", "retry-identities.jsonl", "Claude", "studio",
                "shot", "hana_shot", image_count=len(paths), image_paths=paths,
                cited_image_paths=cited_paths, attempt_evidence=ExactOrderedCaptureAttempts(ordered_attempts),
                tool_use_id=use_id,
            ))
            events.append(TranscriptToolEvent(
                start, end, "retry-identities", "retry-identities.jsonl", "Claude", "Bash",
                "other_tool_calls", False,
                tool_use_id=use_id,
            ))
        episode = split_episodes(calls, 300, tool_events=events)[0]
        timeline = episode.timeline
        self.assertIsInstance(timeline, EpisodeTimeline)
        assert isinstance(timeline, EpisodeTimeline)
        category_at_call = {gap.start: gap.category for gap in timeline.gaps if gap.start in {call.start for call in calls}}
        self.assertEqual([category_at_call[call.start] for call in calls], [
            "hana_shot", "retry", "retry", "retry", "hana_shot",
        ])

    def test_hana_shot_duration_sums_only_single_attempt_success_records(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            for session in ("summed", "multi", "failed"):
                _fixture_rows(root / "claude" / f"{session}.jsonl", [
                    _claude_part(0, session, "assistant", {"type": "tool_use", "id": "shot", "name": "Bash",
                        "input": {"command": "python3 hana_shot.py shot --view all"}}),
                    _claude_part(20, session, "user", {"type": "tool_result", "tool_use_id": "shot",
                        "content": f"saved /tmp/{session}.png"}),
                ])
            records: list[dict[str, object]] = [
                {"time": (START + timedelta(seconds=5)).isoformat(), "status": "success", "exit_code": 0,
                 "total_ms": 1000, "session": {"state": "present", "value": "summed"},
                 "attempts": [{"status": "success", "label": "first", "view": "first",
                               "image_paths": ["/tmp/first.png"]}]},
                {"time": (START + timedelta(seconds=15)).isoformat(), "status": "success", "exit_code": 0,
                 "total_ms": 2000, "session": {"state": "present", "value": "summed"},
                 "attempts": [{"status": "success", "label": "second", "view": "second",
                               "image_paths": ["/tmp/summed.png"]}]},
                {"time": (START + timedelta(seconds=10)).isoformat(), "status": "success", "exit_code": 0,
                 "total_ms": 5000, "session": {"state": "present", "value": "multi"},
                 "attempts": [
                     {"status": "failure", "label": "first", "view": "first", "image_paths": [],
                      "failure_reason": "black_capture"},
                     {"status": "success", "label": "second", "view": "second",
                      "image_paths": ["/tmp/multi.png"]},
                 ]},
                {"time": (START + timedelta(seconds=10)).isoformat(), "status": "failure", "exit_code": 1,
                 "failure_reason": "black_capture", "session": {"state": "present", "value": "failed"},
                 "attempts": [{"status": "failure", "label": "only", "view": "only", "image_paths": [],
                               "failure_reason": "black_capture"}]},
            ]
            timing_path = root / "timings.jsonl"
            _ = timing_path.write_text("".join(json.dumps(record) + "\n" for record in records), encoding="utf-8")
            scan = scan_calls(root / "claude", root / "codex", timing_path)
        durations = {call.session_id: call.hana_shot_duration for call in scan}
        self.assertEqual(durations, {
            "summed": MeasuredHanaShotDuration(3000.0),
            "multi": HanaShotDurationUnavailable(),
            "failed": HanaShotDurationUnavailable(),
        })
        for session in ("multi", "failed"):
            calls = [call for call in scan if call.session_id == session]
            events = [event for event in scan.tool_events if event.session_id == session]
            timeline = split_episodes(calls, 300, tool_events=events)[0].timeline
            self.assertIsInstance(timeline, EpisodeTimeline)
            assert isinstance(timeline, EpisodeTimeline)
            self.assertEqual([(gap.minutes, gap.category) for gap in timeline.gaps], [(1 / 3, "hana_shot")])

    def test_rollout_filename_and_timing_use_full_thread_id(self) -> None:
        thread_id = "01a11402-04d7-7440-890c-cceb61ba833b"
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            path = root / "codex" / "2026" / "10" / "06" / f"rollout-2026-10-06T21-37-19-{thread_id}.jsonl"
            _fixture_rows(path, [
                _codex_part(0, {"type": "function_call", "name": "exec_command", "call_id": "shot",
                                "arguments": json.dumps({"cmd": "python3 hana_shot.py shot --view front"})}),
                _codex_part(20, {"type": "function_call_output", "call_id": "shot", "output": "saved /tmp/front.png"}),
                _codex_part(25, {"type": "message", "role": "assistant",
                                 "content": [{"type": "output_text", "text": "Using /tmp/front.png"}]}),
            ])
            timing_path = root / "timings.jsonl"
            _ = timing_path.write_text(json.dumps({
                "time": (START + timedelta(seconds=15)).isoformat(), "status": "success", "exit_code": 0,
                "session": {"state": "present", "value": thread_id}, "attempts": [
                    {"status": "failure", "label": "first", "view": "first", "image_paths": [],
                     "failure_reason": "black_capture"},
                    {"status": "success", "label": "front", "view": "front", "image_paths": ["/tmp/front.png"]},
                ],
            }) + "\n", encoding="utf-8")
            calls = scan_calls(root / "claude", root / "codex", timing_path)
            episodes = split_episodes(calls, 300)
        self.assertEqual([call.session_id for call in calls], [thread_id])
        self.assertEqual([episode.kept_shot for episode in episodes], [OneCitedShot(1)])

    def test_send_message_input_cites_shots_from_message_and_summary(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            rows: list[dict[str, object]] = []
            for index, name in enumerate(("front", "side", "string")):
                seconds = index * 30
                rows.extend((
                    _claude_part(seconds, "notice", "assistant", {"type": "tool_use", "id": name,
                        "name": "mcp__brp__brp_extras_screenshot", "input": {}}),
                    _claude_part(seconds + 5, "notice", "user", {"type": "tool_result", "tool_use_id": name,
                        "content": f"saved /tmp/{name}.png"}),
                ))
            rows.extend((
                _claude_part(100, "notice", "assistant", {"type": "tool_use", "id": "notice-object",
                    "name": "SendMessage", "input": {"message": {"text": "Use /tmp/front.png"},
                                                       "summary": "See /tmp/side.png"}}),
                _claude_part(110, "notice", "assistant", {"type": "tool_use", "id": "notice-string",
                    "name": "SendMessage", "input": {"message": "Use /tmp/string.png"}}),
            ))
            _fixture_rows(root / "claude" / "notice.jsonl", rows)
            calls = scan_calls(root / "claude", root / "codex")
        self.assertEqual([call.cited_image_paths for call in calls], [
            ("/tmp/front.png",), ("/tmp/side.png",), ("/tmp/string.png",),
        ])

    def test_outgoing_message_cites_shot_without_read_only_command_citation(self) -> None:
        for command in ("send.py --to worker --text",):
            with self.subTest(command=command), tempfile.TemporaryDirectory() as directory:
                root = Path(directory)
                claude_rows: list[dict[str, object]] = []
                codex_rows: list[dict[str, object]] = []
                for index, label in enumerate(("skip", "kept")):
                    seconds = index * 30
                    claude_rows.extend((
                        _claude_part(seconds, "claude-send", "assistant", {"type": "tool_use", "id": label,
                            "name": "mcp__brp__brp_extras_screenshot", "input": {}}),
                        _claude_part(seconds + 5, "claude-send", "user", {"type": "tool_result",
                            "tool_use_id": label, "content": f"saved /tmp/claude-{label}.png"}),
                    ))
                    codex_rows.extend((
                        _codex_part(seconds, {"type": "function_call", "name": "exec_command", "call_id": label,
                            "arguments": json.dumps({"cmd": "python3 hana_shot.py shot --view front"})}),
                        _codex_part(seconds + 5, {"type": "function_call_output", "call_id": label,
                            "output": f"saved /tmp/codex-{label}.png"}),
                    ))
                claude_rows.extend((
                    _claude_part(70, "claude-send", "assistant", {"type": "tool_use", "id": "read",
                        "name": "Bash", "input": {"command": "ls /tmp/claude-skip.png"}}),
                    _claude_part(80, "claude-send", "assistant", {"type": "tool_use", "id": "send",
                        "name": "Bash", "input": {"command": f"python3 {command} 'Use /tmp/claude-kept.png'"}}),
                ))
                codex_rows.extend((
                    _codex_part(70, {"type": "function_call", "name": "exec_command", "call_id": "copy",
                        "arguments": json.dumps({"cmd": "cp /tmp/codex-skip.png /tmp/copy.png"})}),
                    _codex_part(80, {"type": "function_call", "name": "exec_command", "call_id": "send",
                        "arguments": json.dumps({"cmd": f"python3 {command} 'Use /tmp/codex-kept.png'"})}),
                ))
                _fixture_rows(root / "claude" / "send.jsonl", claude_rows)
                _fixture_rows(root / "codex" / "send.jsonl", codex_rows)
                calls = scan_calls(root / "claude", root / "codex")
            cited = {(call.agent, path): call.cited_image_paths for call in calls for path in call.image_paths}
            self.assertEqual(cited[("Claude", "/tmp/claude-skip.png")], ())
            self.assertEqual(cited[("Claude", "/tmp/claude-kept.png")], ("/tmp/claude-kept.png",))
            self.assertEqual(cited[("Codex", "/tmp/codex-skip.png")], ())
            self.assertEqual(cited[("Codex", "/tmp/codex-kept.png")], ("/tmp/codex-kept.png",))

    def test_two_invocations_in_one_tool_call_keep_attempt_order(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            _fixture_rows(root / "claude" / "two-shots.jsonl", [
                _claude_part(0, "two-shots", "assistant", {"type": "tool_use", "id": "shots", "name": "Bash",
                    "input": {"command": "python3 hana_shot.py shot --view first; python3 hana_shot.py shot --view second"}}),
                _claude_part(20, "two-shots", "user", {"type": "tool_result", "tool_use_id": "shots",
                    "content": "saved /tmp/first.png and /tmp/second.png"}),
                _claude_part(30, "two-shots", "assistant", {"type": "text", "text": "Using /tmp/second.png"}),
            ])
            records = [
                {"time": (START + timedelta(seconds=seconds)).isoformat(), "status": "success", "exit_code": 0,
                 "session": {"state": "present", "value": "two-shots"}, "attempts": [{
                     "status": "success", "label": name, "view": name, "image_paths": [f"/tmp/{name}.png"],
                 }]}
                for seconds, name in ((5, "first"), (15, "second"))
            ]
            timing_path = root / "timings.jsonl"
            _ = timing_path.write_text("".join(json.dumps(record) + "\n" for record in records), encoding="utf-8")
            calls = scan_calls(root / "claude", root / "codex", timing_path)
            episodes = split_episodes(calls, 300)
        self.assertEqual(len(calls), 1)
        self.assertEqual([episode.kept_shot for episode in episodes], [OneCitedShot(1)])
        evidence = calls[0].attempt_evidence
        assert isinstance(evidence, ExactOrderedCaptureAttempts)
        self.assertEqual(len(evidence.captures), 2)

    def test_recorded_path_with_spaces_needs_whole_path_boundary(self) -> None:
        path_with_spaces = "/tmp/My Shots/front.png"
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            records: list[dict[str, object]] = []
            for session, text_value in (("exact", f"Using ({path_with_spaces})"),
                                        ("longer", "/tmp/other/My Shots/front.png and /tmp/My Shots/front.png.bak")):
                _fixture_rows(root / "claude" / f"{session}.jsonl", [
                    _claude_part(0, session, "assistant", {"type": "tool_use", "id": "shot", "name": "Bash",
                        "input": {"command": "python3 hana_shot.py shot --view front"}}),
                    _claude_part(10, session, "user", {"type": "tool_result", "tool_use_id": "shot",
                        "content": "saved"}),
                    _claude_part(20, session, "assistant", {"type": "text", "text": text_value}),
                ])
                records.append({"time": (START + timedelta(seconds=5)).isoformat(), "status": "success",
                    "exit_code": 0, "session": {"state": "present", "value": session},
                    "attempts": [{"status": "success", "label": "front", "view": "front",
                                  "image_paths": [path_with_spaces]}]})
            timing_path = root / "timings.jsonl"
            _ = timing_path.write_text("".join(json.dumps(record) + "\n" for record in records), encoding="utf-8")
            calls = scan_calls(root / "claude", root / "codex", timing_path)
        by_session = {call.session_id: call.cited_image_paths for call in calls}
        self.assertEqual(by_session["exact"], (path_with_spaces,))
        self.assertEqual(by_session["longer"], ())

    def test_attempt_evidence_names_state_count_guarantee(self) -> None:
        from scripts.shot_report.transcripts import AttemptCountInferredFromImages, ExactOrderedCaptureAttempts, SuccessfulCapture

        call = ToolCall(START, START, "fixture", "fixture.jsonl", "Claude", "studio", "shot", "hana_shot")
        self.assertIsInstance(call.attempt_evidence, AttemptCountInferredFromImages)
        capture = SuccessfulCapture(("/tmp/one.png",))
        self.assertEqual(ExactOrderedCaptureAttempts((capture,)).captures, (capture,))


if __name__ == "__main__":
    _ = unittest.main()
