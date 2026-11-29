#!/usr/bin/env -S ${HOME}/.claude/scripts/lib/py
"""Memory admission with only temporary history, cgroups, and ledgers."""

from __future__ import annotations

from scripts.buildlog import repository
from scripts.lib import test_phase

from scripts.build_queue import admission_records, memory_feed, placement, snapshot_codec as codec, step_estimator

from scripts.lint.memory_test_support import admission_configuration_fixture, admission_policy_fixture

import fcntl
import io
import inspect
import json
import math
import os
import re
import shlex
import sqlite3
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from collections.abc import Callable, Generator, Iterable, Iterator, Mapping
import contextlib
from contextlib import closing
from dataclasses import replace
from functools import cached_property
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import BinaryIO, ClassVar, Literal, NotRequired, TypedDict, cast, override
from unittest.mock import patch
from zoneinfo import ZoneInfo


from scripts.lint import memory_admit as gate, tmp_sweep
from scripts.lib.cargo_output import CargoOutputRoots, CargoOutputUnavailable
from scripts.lib.cargo_output_test_support import fake_cargo_output_roots
from scripts.lib.helper_tree_test_support import verify_test_environment
from scripts.lib import conf
from scripts.lib.atomic_file import atomic_sample
from scripts.build_queue.scope_activity import IdleService, RunningServiceJob, WaitingServiceJob, UnmatchedServiceJob, LiveBuildRun, NoLiveBuildRun
from scripts.build_queue import progress_profile as progress
from scripts.build_queue import admission_client as client, admission_protocol as wire, admission_service as service, queue_view, queue_evidence
from scripts.build_queue import queue_place as shell_place
from scripts.build_targets.target_config import MAC_ONLY, PinnedTarget
from scripts.build_queue.admission_test_support import queue_decision, AdmissionFixture, InjectedCrash, only_admitted, caller_admission
from scripts.build_queue.queue_fixture import write_memory_config as write_memory_config, fixture_queue_inputs, fixture_reservation, write_process, write_scope, ci_step
from scripts.direct.verify_examples_test_support import SeededExampleWorkspaceFixture, VERIFY, workspace_metadata
from scripts.lint.build_shape import BuildShape, CompiledCrates, build_shape
from scripts.lint.memory_test_support import (
    commit_config_fixture, fake_memory_readings, gate_isolation_environment, memory_gate_shell_environment,
    write_config_fixture,
)
from scripts.buildlog import store
from scripts.buildlog import record as buildlog_record
from scripts.buildlog import index as file_marks
from scripts.lib import test_hang_guard
from scripts.message.roster import UnitLabels

READY_FOR_ADMISSION = admission_records.ReadyForAdmission()


class SnapshotCompatibilityTests(unittest.TestCase):
    def test_older_record_uses_field_default(self) -> None:
        self.assertEqual(codec.parse_snapshot_value(
            {"kind": "MeasuredMemory", "bytes": 12}, admission_records.MeasuredMemory),
            admission_records.MeasuredMemory(12))

    def test_memory_room_without_ci_use_decodes_with_zero_ci_use(self) -> None:
        room = gate.memory_room(admission_records.HostMemory(20 * GIB, 64 * GIB), (), admission_policy_fixture())
        assert isinstance(room, admission_records.MemoryRoom)
        record = cast(dict[str, object], codec.snapshot_value(room))
        del record["ci_use"]
        decoded = codec.parse_snapshot_value(record, admission_records.MemoryRoom)
        assert isinstance(decoded, admission_records.MemoryRoom)
        self.assertEqual(decoded.ci_use, 0)
        self.assertEqual(decoded, room)

    def test_newer_record_ignores_unknown_field(self) -> None:
        self.assertEqual(codec.parse_snapshot_value(
            {"kind": "MeasuredMemory", "bytes": 12, "future": {"kind": "UnknownRecord"}},
            admission_records.MeasuredMemory), admission_records.MeasuredMemory(12))

    def test_older_record_uses_default_factory(self) -> None:
        self.assertEqual(codec.parse_snapshot_value(
            {"kind": "PeakHold", "default_seconds": 30}, admission_records.PeakHold), admission_records.PeakHold(30))


    def test_wrong_or_missing_tag_is_refused(self) -> None:
        for record in ({"bytes": 12}, {"kind": "GoneMemory", "bytes": 12}):
            with self.subTest(record=record), self.assertRaisesRegex(ValueError, "invalid snapshot record tag"):
                _ = codec.parse_snapshot_value(record, admission_records.MeasuredMemory)

    def test_nested_records_use_defaults_and_ignore_unknown_fields(self) -> None:
        record: dict[str, object] = {
            "kind": "RunningStep", "session_id": "session", "session_name": "worker",
            "step": "nextest", "folder": "/tmp/tree", "promise": 12,
            "pid": {"kind": "PidNotRecorded"},
            "measured": {"kind": "MeasuredMemory", "bytes": 5, "future": False},
            "future": {"kind": "UnknownRecord"},
        }
        self.assertEqual(codec.parse_snapshot_value(record, admission_records.RunningStep),
                         admission_records.RunningStep("session", "worker", "nextest", "/tmp/tree", 12,
                                          admission_records.MeasuredMemory(5), pid=admission_records.PidNotRecorded()))

    def test_former_schema_shims_use_dataclass_defaults(self) -> None:
        records: tuple[object, ...] = (
            admission_records.StepProfile("repo", "nextest", "tree", admission_records.ExpectedPeak(12, "measured", 1)),
            admission_records.MemoryPressure(8),
            admission_records.RunningStep("session", "worker", "nextest", "/tmp/tree", 12, admission_records.MeasuredMemory(5), pid=admission_records.PidNotRecorded()),
            admission_records.UnownedSliceMemory(5, pid=admission_records.PidNotRecorded()),
        )
        omitted = ("build_history_generation", "condition", "run", "started_at", "activity")
        for original in records:
            with self.subTest(schema=type(original).__name__):
                record = {name: value for name, value in
                          cast(dict[str, object], codec.snapshot_value(original)).items() if name not in omitted}
                record["future"] = "ignored"
                self.assertEqual(codec.parse_snapshot_value(record, type(original)), original)

    def test_nested_required_field_and_tag_are_checked(self) -> None:
        for memory in ({"kind": "MeasuredMemory"}, {"bytes": 5}, {"kind": "UnknownRecord", "bytes": 5}):
            with self.subTest(memory=memory), self.assertRaises(ValueError):
                _ = codec.parse_snapshot_value({
                    "kind": "RunningStep", "session_id": "session", "session_name": "worker",
                    "step": "nextest", "folder": "/tmp/tree", "promise": 12, "measured": memory,
                    "pid": {"kind": "PidNotRecorded"},
                }, admission_records.RunningStep)

GIB = admission_records.GIB
NOW = datetime(2026, 10, 6, 22, 0, tzinfo=UTC)
NOW_EPOCH = NOW.timestamp()
HISTORY_AT = NOW - timedelta(seconds=1)
FRESH_HISTORY_AT = NOW - timedelta(minutes=5)
LAST_TEST_BUILD_AT = NOW - timedelta(minutes=1)
INVOKE = Path(__file__).with_name("invoke.sh")
MEMORY_GATE = Path(__file__).with_name("memory_gate.sh")
HANA = admission_records.RepositoryIdentity("https://example.org/nate/hana", "hana", "hana")
CARGO_LINER = admission_records.RepositoryIdentity("cargo-liner", "cargo-liner", "cargo-liner")
RELEASE_BUILD = ["cargo", "build", "--release", "--features=bevy/trace_chrome", "--bin", "hana"]
RELEASE_SHAPE = build_shape(RELEASE_BUILD)
HistoryAppendStop = Literal["before newline", "inside UTF-8"]
HISTORY_APPEND_STOPS: tuple[HistoryAppendStop, ...] = ("before newline", "inside UTF-8")


def write_peak(path: Path, peak: int, at: float, *, wave_at: float | None = None,
               phase: Mapping[str, object] | None = None) -> None:
    fields: dict[str, object] = {
        "version": gate.PEAK_SAMPLE_VERSION, "peak_bytes": peak, "peak_at": at if wave_at is None else wave_at,
        "wave_at": at if wave_at is None else wave_at, "sampled_at": at,
        "test_phase_peak_bytes": None, "test_phase_started_at": None,
    }
    _ = path.with_suffix(".sample").write_text(wire.encode_record({**fields, **(phase or {})}))


def sampled_peak(path: Path) -> gate.PeakSample:
    sample = gate.read_peak_sample(path)
    assert isinstance(sample, gate.PeakSample), sample
    return sample


def sample_anon_once(sidecar: Path, maximum: Path) -> subprocess.CompletedProcess[str]:
    program = INVOKE.read_text().split("buildlog_sample_anon() {", 1)[1].split("\n}\n", 1)[0]
    return subprocess.run(["bash", "-c", "buildlog_sample_anon() {" + program +
        '\n}\nsleep() { exit 0; }\nbuildlog_sample_anon "$1" "$2" "$$"',
        "sampler-test", str(sidecar), str(maximum)], env=verify_test_environment(), capture_output=True, text=True,
        timeout=test_hang_guard.TEST_HANG_GUARD_SECS, check=False)


def buildlog_rows(root: Path) -> list[dict[str, object]]:
    return [cast(dict[str, object], json.loads(line)) for path in root.glob("*/*.jsonl")
            for line in path.read_text().splitlines()]


def write_history_rows(root: Path, rows: Iterable[dict[str, object]], *,
                       indexed: bool = False, crates: int | None = 1, arguments: tuple[str, ...] = ()) -> None:
    """Write anonymous samples and optional matching Cargo step evidence.

    The evidence argv is `arguments`, or `cargo <step>` when none is given.
    """
    path = gate.admission_dir(root) / "anon_peaks.jsonl"
    with path.open("a") as output:
        for original in rows:
            row = dict(original)
            if indexed:
                with closing(sqlite3.connect(file_marks.index_path_in(root))) as db, db:
                    _ = db.execute("CREATE TABLE IF NOT EXISTS steps(host TEXT, repo TEXT, step TEXT, "
                                   + "started_at TEXT, peak_mem_bytes INTEGER, argv TEXT, call_id TEXT, "
                                   + "crates_compiled INTEGER DEFAULT 1, repo_identity TEXT)")
                    columns = {str(value[1]) for value in cast(list[tuple[object, ...]],
                               db.execute("PRAGMA table_info(steps)").fetchall())}
                    for name, kind in (("argv", "TEXT"), ("call_id", "TEXT"),
                                       ("crates_compiled", "INTEGER")):
                        if name not in columns:
                            _ = db.execute(f"ALTER TABLE steps ADD COLUMN {name} {kind}")
                    call_id = row.get("call_id")
                    if not call_id:
                        call_id = f"sample-{output.tell()}"
                        row["call_id"] = call_id
                    _ = db.execute("INSERT INTO steps(host,repo,step,started_at,peak_mem_bytes,argv,"
                                   + "call_id,crates_compiled) VALUES (?,?,?,?,?,?,?,?)",
                                   (row.get("host"), row.get("repo"), row.get("step"),
                                    store.utc_iso((datetime.fromisoformat(str(row["ended_at"])) - timedelta(seconds=1)).timestamp()),
                                    0, json.dumps(list(arguments) or ["cargo", row.get("step")]), call_id, crates))
            _ = output.write(json.dumps(row) + "\n")


def assert_history_decoded_once[Result](test: unittest.TestCase, path: Path,
                                        read: Callable[[], Result]) -> Result:
    with patch.object(step_estimator, "anonymous_history_rows", wraps=step_estimator.anonymous_history_rows) as decode:
        result = read()
    test.assertEqual(decode.call_count, 1)
    test.assertEqual(decode.call_args_list[0].args, (path,))
    return result


def assert_unfinished_history_ignored(test: unittest.TestCase, path: Path,
                                     read: Callable[[], object]) -> None:
    """Every estimate must retain its whole samples and leave repair to the writer."""
    whole = path.read_bytes()
    sample = cast(dict[str, object], json.loads(whole.splitlines()[-1]))
    sample["note"] = "build stopped at \u0394"
    encoded = json.dumps(sample, ensure_ascii=False).encode()
    expected = read()
    for name, tail in (("before newline", encoded),
                       ("inside UTF-8", encoded[:encoded.index("\u0394".encode()) + 1])):
        with test.subTest(tail=name):
            contents = whole + tail
            _ = path.write_bytes(contents)
            try:
                test.assertEqual(read(), expected, "an unfinished row is not another history sample")
                test.assertEqual(path.read_bytes(), contents, "an estimate must not repair history")
            finally:
                _ = path.write_bytes(whole)


@contextlib.contextmanager
def stop_history_append(history_store: object, tail: HistoryAppendStop
                        ) -> Generator[None]:
    """Stop the real serializer's write; admission and sweep share this fixture."""
    append = cast(Callable[[BinaryIO, object], None], getattr(history_store, "append_locked"))

    def interrupted_append(handle: BinaryIO, row: object) -> None:
        def write_prefix(fd: int, data: bytes) -> None:
            end = len(data) - 1 if tail == "before newline" else data.index("\u0394".encode()) + 1
            _ = os.write(fd, data[:end])
            raise OSError("injected stop inside history append")

        with patch.object(history_store, "_write_all", side_effect=write_prefix):
            append(handle, row)

    with patch.object(history_store, "append_locked", side_effect=interrupted_append):
        yield


def setUpModule() -> None:
    root = Path(unittest.enterModuleContext(tempfile.TemporaryDirectory()))
    _ = unittest.enterModuleContext(fake_cargo_output_roots())
    _ = write_config_fixture(root / "build_admission.conf", "build_budget_gib=21")
    _ = (root / "meminfo").write_text("MemTotal: 67108864 kB\nMemAvailable: 67108864 kB\n")
    _ = (root / "pressure").write_text(
        "some avg10=0.00 avg60=0.00 avg300=0.00 total=0\n"
        + "full avg10=0.00 avg60=0.00 avg300=0.00 total=0\n"
    )
    _ = cast(object, unittest.enterModuleContext(patch.dict(os.environ, {
        "BUILDLOG_DIR": str(root / "buildlog"),
        "BUILDLOG_MEMINFO": str(root / "meminfo"),
        "BUILDLOG_MEMORY_PRESSURE": str(root / "pressure"),
        "BUILDLOG_LIVE_MEMORY_TRIPWIRE": os.environ.get(
            "BUILDLOG_LIVE_MEMORY_TRIPWIRE", str(root / "live-memory-reads.jsonl")
        ),
        "LINT_CONFIG_FILE": str(root / "lint.conf"), "CONF_DIR": str(Path(root / "build_admission.conf").parent),
        "BUILDLOG_BUILDS_CGROUP": str(root / "builds.slice"),
        "USER_ZONE": "America/New_York",
    })))


class MemoryTestSupportTests(unittest.TestCase):
    def test_fake_readings_preserve_an_empty_or_set_tripwire_and_default_only_when_absent(self) -> None:
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            shared_record = str(root / "shared-tripwire.jsonl")
            for setting, expected in ((None, str(root / "live-memory-reads.jsonl")),
                                      ("", ""), (shared_record, shared_record)):
                with self.subTest(tripwire=setting), patch.dict(os.environ):
                    if setting is None:
                        _ = os.environ.pop("BUILDLOG_LIVE_MEMORY_TRIPWIRE", None)
                    else:
                        os.environ["BUILDLOG_LIVE_MEMORY_TRIPWIRE"] = setting
                    environment = fake_memory_readings(root)
                    self.assertEqual(environment["BUILDLOG_LIVE_MEMORY_TRIPWIRE"], expected)


class BuildBudgetTests(unittest.TestCase):
    config: Path = Path()

    @override
    def setUp(self) -> None:
        self.config = Path(self.enterContext(tempfile.TemporaryDirectory())) / "build_admission.conf"
        _ = cast(object, self.enterContext(patch.dict(os.environ, {"LINT_CONFIG_FILE": str(self.config.with_name("lint.conf")), "CONF_DIR": str(Path(self.config).parent)})))
        _ = write_config_fixture(self.config, "build_budget_gib=21")
        commit_config_fixture(self.config)


    def test_running_pass_interval_uses_fallback_and_reads_config_at_each_use(self) -> None:
        self.assertEqual(admission_records.read_memory_config().running_pass_seconds, 5)
        for raw in ("", "abc", "-5", "nan"):
            with self.subTest(raw=raw):
                write_memory_config(self.config, running_pass_seconds=raw)
                self.assertEqual(admission_records.read_memory_config().running_pass_seconds, 5)
        for seconds in (3, 7.5):
            write_memory_config(self.config, running_pass_seconds=str(seconds))
            self.assertEqual(admission_records.read_memory_config().running_pass_seconds, seconds)

    def test_service_intervals_use_positive_finite_config_and_read_each_use(self) -> None:
        readers = (
            ("waiting_pass_seconds", lambda: admission_records.read_memory_config().waiting_pass_seconds, 1),
            ("wait_reply_seconds", lambda: admission_records.read_memory_config().wait_reply_seconds, 60),
            ("query_timeout_seconds", lambda: admission_records.read_memory_config().query_timeout_seconds, 0.5),
            ("replay_retention_seconds", lambda: admission_records.read_memory_config().replay_retention_seconds, 86400),
            ("ended_placement_seconds", lambda: admission_records.read_memory_config().ended_placement_seconds, 600),
            ("reconnect_seconds", lambda: admission_records.read_memory_config().reconnect_seconds, 2),
            ("silence_seconds", lambda: admission_records.read_memory_config().silence_seconds, 120),
            ("outage_notice_seconds", lambda: admission_records.read_memory_config().outage_notice_seconds, 60),
            ("source_check_seconds", lambda: admission_records.read_memory_config().source_check_seconds, 1),
            ("source_settle_seconds", lambda: admission_records.read_memory_config().source_settle_seconds, 2),
        )
        for key, reader, fallback in readers:
            with self.subTest(key=key):
                write_memory_config(self.config, **{key: None})
                self.assertEqual(reader(), fallback)
                for raw in ("abc", "-5", "nan", "inf", "0"):
                    write_memory_config(self.config, **{key: raw})
                    self.assertEqual(reader(), fallback)
                for seconds in (3, 7.5):
                    write_memory_config(self.config, **{key: str(seconds)})
                    self.assertEqual(reader(), seconds)

    def test_request_size_limit_uses_positive_integer_config_at_each_use(self) -> None:
        self.assertEqual(admission_records.read_memory_config().request_max_bytes, 1048576)
        for raw in ("", "abc", "-5", "nan", "inf", "0", "1.5"):
            with self.subTest(raw=raw):
                write_memory_config(self.config, request_max_bytes=raw)
                self.assertEqual(admission_records.read_memory_config().request_max_bytes, 1048576)
        for size in (70000, 2097152):
            write_memory_config(self.config, request_max_bytes=str(size))
            self.assertEqual(admission_records.read_memory_config().request_max_bytes, size)


class CloudFinalizationTests(unittest.TestCase):
    def test_release_removes_cloud_progress_and_module_counter_files(self) -> None:
        from scripts.build_queue import cloud_progress

        with AdmissionFixture() as fixture:
            sidecar = fixture.root / "cloud.cgroup"
            _ = sidecar.write_text("")
            request = replace(fixture.request(step="gate"),
                place=wire.CloudPlace("aws"), sidecar=str(sidecar))
            grant = only_admitted(fixture.server.handle_request(request))
            cloud_progress.publish(sidecar, cloud_progress.CloudProgress("running", 16, 0, fixture.clock.now()))
            progress.publish_counter(sidecar, progress.ProgressCounter("modules", 4, 10))
            cloud_file = Path(str(sidecar) + ".cloud.json")
            self.assertTrue(cloud_file.exists())
            fixture.release(grant)
            for path in (sidecar, cloud_file, progress.progress_path(sidecar, "json")):
                with self.subTest(path=path.name):
                    self.assertFalse(path.exists())
            self.assertFalse(fixture.server.reservations)


class MemoryRoomRulesTests(unittest.TestCase):
    def test_room_and_keep_aside_never_become_negative(self) -> None:
        policy = admission_policy_fixture()
        for used, kept, room in ((0, 12, 0), (2, 10, 0), (12, 0, 10), (14, 0, 10)):
            with self.subTest(used=used):
                reading = gate.memory_room(admission_records.HostMemory(13 * GIB, 60 * GIB), [admission_records.RunMemory("run", 12 * GIB, admission_records.AnonymousRunUse(used * GIB))], policy)
                assert isinstance(reading, admission_records.MemoryRoom)
                self.assertEqual(reading.kept, kept * GIB)
                self.assertEqual(reading.room, room * GIB)
                self.assertEqual(reading.runs[0].bytes, kept * GIB)

    def test_room_uses_free_memory_minus_safety_and_each_runs_remaining_need(self) -> None:
        reading = gate.memory_room(admission_records.HostMemory(20 * GIB, 64 * GIB), [
            admission_records.RunMemory("first", 8 * GIB, admission_records.AnonymousRunUse(3 * GIB)),
            admission_records.RunMemory("second", 6 * GIB, admission_records.AnonymousRunUse(2 * GIB)),
        ], admission_policy_fixture())
        assert isinstance(reading, admission_records.MemoryRoom)
        self.assertEqual(reading.used, 5 * GIB)
        self.assertEqual(reading.kept, 9 * GIB)
        self.assertEqual(reading.room, 8 * GIB)
        self.assertEqual(reading.cap, 22 * GIB)

    def test_ci_use_increases_the_cap_without_changing_room_or_admission(self) -> None:
        policy = admission_policy_fixture()
        run = admission_records.RunningStep("run", "run", "check", "/run", 8 * GIB,
            admission_records.MeasuredMemory(3 * GIB, anonymous=admission_records.AnonymousRunUse(3 * GIB)), pid=100)
        ci = ci_step(4 * GIB, RunningServiceJob(NOW_EPOCH - 60))
        reading = ci.measured
        assert isinstance(reading, admission_records.UnownedSliceMemory)
        baseline_ci = replace(ci, measured=replace(reading, bytes=0))
        for need, state in ((12, "admit"), (13, "hold")):
            with self.subTest(need=need):
                waiter: admission_records.Waiter = {"pid": 200, "start_time": "200", "need": need * GIB,
                                       "since": NOW_EPOCH}
                inputs = admission_records.QueueInputs([(Path("200.waiting"), waiter)], (run, ci),
                    (fixture_reservation(100, 8 * GIB),), admission_records.HostMemory(20 * GIB, 64 * GIB),
                    admission_records.NoPressureHold(), admission_records.ReadyToStart(), NOW_EPOCH)
                baseline = replace(inputs, running=(run, baseline_ci))
                before = gate.admission_pass(baseline, NOW_EPOCH, policy).rows[0].decision
                after = gate.admission_pass(inputs, NOW_EPOCH, policy).rows[0].decision
                self.assertEqual(after.state, state)
                self.assertEqual(after, before)

    def test_negative_room_shows_zero_and_keeps_the_exact_shortfall(self) -> None:
        reading = gate.memory_room(admission_records.HostMemory(5 * GIB, 64 * GIB), [admission_records.RunMemory("run", 18 * GIB, admission_records.AnonymousRunUse(10 * GIB))], admission_policy_fixture())
        assert isinstance(reading, admission_records.MemoryRoom)
        self.assertEqual(reading.room, 0)
        self.assertEqual(reading.shortfall, 6 * GIB)
        self.assertEqual(reading.cap, 12 * GIB)
        self.assertEqual(reading.kept, 8 * GIB)

    def test_initial_total_charge_is_need_not_need_plus_use(self) -> None:
        reading = gate.memory_room(admission_records.HostMemory(20 * GIB, 64 * GIB), [admission_records.RunMemory("run", 12 * GIB, admission_records.AnonymousRunUse(5 * GIB))], admission_policy_fixture())
        assert isinstance(reading, admission_records.MemoryRoom)
        self.assertEqual(reading.used + reading.kept, 12 * GIB)
        self.assertEqual(reading.kept, 7 * GIB)

    def test_missing_anonymous_use_keeps_the_full_need_and_marks_the_cap_unavailable(self) -> None:
        missing = admission_records.RunUseUnavailable("scope memory.stat is missing")
        reading = gate.memory_room(admission_records.HostMemory(20 * GIB, 64 * GIB), [admission_records.RunMemory("run", 12 * GIB, missing)], admission_policy_fixture())
        assert isinstance(reading, admission_records.MemoryRoom)
        self.assertEqual(reading.kept, 12 * GIB)
        self.assertEqual(reading.room, 5 * GIB)
        self.assertEqual(reading.runs[0].memory.use, missing)
        self.assertIsInstance(reading.cap, admission_records.CapUnavailable)

    def test_a_gap_keeps_its_bytes_without_subtracting_another_steps_use(self) -> None:
        reading = gate.memory_room(admission_records.HostMemory(20 * GIB, 64 * GIB), [admission_records.RunMemory("run", 8 * GIB, admission_records.AnonymousRunUse(3 * GIB), held=6 * GIB)], admission_policy_fixture())
        assert isinstance(reading, admission_records.MemoryRoom)
        self.assertEqual(reading.kept, 11 * GIB)
        self.assertEqual(reading.room, 6 * GIB)
        self.assertEqual(reading.used, 3 * GIB)

    def test_unavailable_host_memory_cannot_publish_room(self) -> None:
        missing = admission_records.ReadingUnavailable("meminfo is missing")
        reading = gate.memory_room(missing, [], admission_policy_fixture())
        self.assertEqual(reading, missing)

    def test_swap_outside_the_build_and_ci_slices_is_demand(self) -> None:
        policy = admission_policy_fixture()
        for case, swap_used, build_and_ci, returned, share, demand in (
            ("agents idle in swap", 15, 0, 0, 100, 0),
            ("build and CI swap excluded", 15, 4, 15, 100, 11),
            ("only build and CI swapped", 4, 4, 4, 100, 0),
            ("share 0", 15, 0, 4, 0, 0),
            ("share 50", 15, 0, 4, 50, 2),
            ("swapped past the cap", 30, 0, 30, 100, 30),
            ("burst below swapped total", 15, 0, 2, 100, 2),
            ("burst exceeds current swap", 2, 0, 15, 100, 2),
        ):
            with self.subTest(case=case):
                host = admission_records.HostMemory(20 * GIB, 64 * GIB, 32 * GIB, int((32 - swap_used) * GIB),
                                                    build_and_ci_swap=build_and_ci * GIB,
                                                    swap_in_window_bytes=returned * GIB)
                reading = gate.memory_room(host, [], replace(policy, agent_swap_share_percent=share))
                assert isinstance(reading, admission_records.MemoryRoom)
                self.assertEqual(reading.agent_swap_demand, int(demand * GIB))
                self.assertEqual(reading.signed_room, 17 * GIB - int(demand * GIB))
                # The measured return reserve reduces the cap.
                cap = reading.cap
                assert isinstance(cap, int)
                self.assertEqual(cap, max(0, 17 * GIB - int(demand * GIB)))
                self.assertEqual(reading.room, max(0, cap - reading.cap_use - reading.kept))
                self.assertLessEqual(cap, max(0, host.available - policy.safety_bytes))

    def test_swap_in_window_sums_samples_and_expires_the_burst(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "vmstat"
            history = gate.SwapInHistory()
            page_size = int(os.sysconf("SC_PAGE_SIZE"))
            for now, pages, demand_pages in (
                (0, 100, 0), (1, 100, 0), (2, 110, 10), (3, 115, 15),
                (600, 115, 15), (602, 115, 5), (603, 115, 0),
                (604, 3, 0), (605, 5, 2), (604, 5, 0),
            ):
                with self.subTest(now=now, pages=pages):
                    _ = path.write_text(f"pswpin {pages}\npswpout 900\n")
                    self.assertEqual(history.read(path, now, 600), demand_pages * page_size)

    def test_swap_in_window_is_independent_of_the_sample_interval(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "vmstat"
            for interval in (1, 5, 10):
                with self.subTest(interval=interval):
                    history = gate.SwapInHistory()
                    amount: int | admission_records.ReadingUnavailable = 0
                    for now in range(0, 101, interval):
                        _ = path.write_text(f"pswpin {1000 + now * 2}\n")
                        amount = history.read(path, now, 600)
                    self.assertEqual(amount, 200 * int(os.sysconf("SC_PAGE_SIZE")))

    def test_missing_or_invalid_swap_in_never_becomes_zero_demand(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "vmstat"
            history = gate.SwapInHistory()
            for content in (None, "pswpout 100\n", "pswpin -1\n", "pswpin invalid\n", "pswpin 1\npswpin 2\n"):
                with self.subTest(content=content):
                    if content is not None:
                        _ = path.write_text(content)
                    reading = history.read(path, 100, 600)
                    self.assertIsInstance(reading, admission_records.ReadingUnavailable)
                    assert isinstance(reading, admission_records.ReadingUnavailable)
                    self.assertIn(str(path), reading.reason)

    def test_unavailable_slice_swap_cannot_publish_room(self) -> None:
        missing = admission_records.ReadingUnavailable("builds.slice: memory.swap.current is missing")
        host = admission_records.HostMemory(20 * GIB, 64 * GIB, 32 * GIB, 17 * GIB, build_and_ci_swap=missing)
        self.assertEqual(gate.memory_room(host, [], admission_policy_fixture()), missing)

    def test_swapped_agents_leave_one_build_to_start_alone(self) -> None:
        policy = admission_policy_fixture()
        host = admission_records.HostMemory(20 * GIB, 64 * GIB, 32 * GIB, 17 * GIB)
        run = admission_records.RunningStep("run", "run", "check", "/run", 2 * GIB,
            admission_records.MeasuredMemory(2 * GIB, anonymous=admission_records.AnonymousRunUse(2 * GIB)), pid=100)
        waiter: admission_records.Waiter = {"pid": 200, "start_time": "200", "need": 8 * GIB, "since": NOW_EPOCH}
        for case, running, reservations, state in (
            ("no build runs", (), (), "admit"),
            ("one build runs", (run,), (fixture_reservation(100, 2 * GIB),), "admit"),
        ):
            with self.subTest(case=case):
                inputs = admission_records.QueueInputs([(Path("200.waiting"), waiter)], running, reservations, host,
                    admission_records.NoPressureHold(), admission_records.ReadyToStart(),
                    NOW_EPOCH)
                decision = gate.admission_pass(inputs, NOW_EPOCH, policy).rows[0].decision
                self.assertEqual(decision.state, state)

    def test_slice_swap_reads_only_live_slices_and_only_when_the_host_swaps(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            builds, ci = root / "builds.slice", root / "ci.slice"
            meminfo = root / "meminfo"
            _ = meminfo.write_text("MemAvailable: 1048576 kB\nSwapTotal: 8388608 kB\nSwapFree: 4194304 kB\n")
            environment = {"BUILDLOG_BUILDS_CGROUP": str(builds), "BUILDLOG_CI_CGROUP": str(ci)}
            with patch.dict(os.environ, environment):
                self.assertEqual(gate.read_meminfo(meminfo).build_and_ci_swap, 0)
                for group, amount in ((builds, GIB), (ci, 2 * GIB)):
                    group.mkdir()
                    _ = (group / "memory.swap.current").write_text(f"{amount}\n")
                self.assertEqual(gate.read_meminfo(meminfo).build_and_ci_swap, 3 * GIB)
                (ci / "memory.swap.current").unlink()
                self.assertIsInstance(gate.read_meminfo(meminfo).build_and_ci_swap, admission_records.ReadingUnavailable)
                _ = meminfo.write_text("MemAvailable: 1048576 kB\nSwapTotal: 8388608 kB\nSwapFree: 8388608 kB\n")
                self.assertEqual(gate.read_meminfo(meminfo).build_and_ci_swap, 0)
            with patch.dict(os.environ, {"BUILDLOG_CI_CGROUP": ""}), patch.object(
                    subprocess, "run", return_value=subprocess.CompletedProcess([], 0, "\n", "")):
                self.assertIsInstance(gate.systemd_slice_group("hana-ci.slice"), gate.InactiveSlice)
                self.assertIsInstance(gate.ci_slice_cgroup("hana-ci.slice"), admission_records.ReadingUnavailable)

    def test_overlapping_grants_count_each_anonymous_scope_once(self) -> None:
        from scripts.build_queue.scope_activity import LiveBuildRun
        run = LiveBuildRun(900, "900", NOW_EPOCH - 60)
        for scopes in (("/run", "/run"), ("/run", "/run/child"), ("/run/child", "/run")):
            with self.subTest(scopes=scopes):
                rows: list[admission_records.Reservation] = []
                steps: list[admission_records.RunningStep] = []
                for index, scope in enumerate(scopes, 1):
                    amount = 4 * GIB if scope == "/run" else GIB
                    rows.append({"pid": index, "start_time": str(index), "need": 6 * GIB,
                        "repo": "test", "step": "nextest", "worktree": "/tree", "admitted_at": "",
                        "sidecar": "", "test_threads": admission_records.NoTestWidth(), "call_id": test_phase.NoCallRecord(),
                        "build_run": run})
                    steps.append(admission_records.RunningStep("run", "run", "nextest", "/tree", 6 * GIB,
                        admission_records.MeasuredMemory(amount, anonymous=admission_records.AnonymousRunUse(amount), anonymous_source=admission_records.ScopeSource(Path(scope), frozenset())), run=run, pid=index))
                inputs = admission_records.QueueInputs([], tuple(steps), tuple(rows), admission_records.HostMemory(20 * GIB, 64 * GIB),
                    admission_records.NoPressureHold(), admission_records.ReadyToStart(), NOW_EPOCH)
                reading = gate.queue_read_from(inputs, admission_policy_fixture())
                room = reading.explanation.room
                assert isinstance(room, admission_records.MemoryRoom)
                self.assertEqual(room.used, 4 * GIB)
                self.assertEqual(room.kept, 8 * GIB)
                self.assertEqual(room.room, 9 * GIB)


class WaitHolderRulesTests(unittest.TestCase):
    ZERO_ANONYMOUS_USE: admission_records.AnonymousRunUse = admission_records.AnonymousRunUse(0)
    NO_LIVE_RUN: NoLiveBuildRun = NoLiveBuildRun()

    def waiter(self, pid: int, *, session: str = "waiting", unit: str = "", need: int = 20 * GIB) -> admission_records.Waiter:
        return {"pid": pid, "start_time": str(pid), "need": need, "since": NOW_EPOCH,
                "session_id": session, "session_name": session, "unit": unit,
                "step": "check", "folder": "/tree"}

    def inputs(self, *steps: admission_records.RunningStep) -> admission_records.QueueInputs:
        reservations: list[admission_records.Reservation] = []
        for step in steps:
            if not gate.running_has_reservation(step):
                continue
            assert isinstance(step.pid, int)
            row = fixture_reservation(step.pid, step.promise, step=step.step, folder=step.folder)
            row.update(session_id=step.session_id, session_name=step.session_name,
                       unit=step.unit, build_run=step.run)
            reservations.append(row)
        return admission_records.QueueInputs([(Path("waiting"), self.waiter(999))], tuple(steps), tuple(reservations),
            admission_records.HostMemory(4 * GIB, 64 * GIB), admission_records.NoPressureHold(), admission_records.ReadyToStart(),
            NOW_EPOCH)

    def running(self, pid: int, need: int, *, session: str = "runner", unit: str = "",
                use: admission_records.AnonymousRunUse | admission_records.RunUseUnavailable = ZERO_ANONYMOUS_USE,
                run: LiveBuildRun | NoLiveBuildRun = NO_LIVE_RUN) -> admission_records.RunningStep:
        return admission_records.RunningStep(session, session, "check", "/tree", need,
            admission_records.MeasuredMemory(0, anonymous=use), run=run, pid=pid, unit=unit)

    def test_room_wait_names_the_largest_grouped_run_instead_of_the_largest_step(self) -> None:
        run = LiveBuildRun(900, "900", NOW_EPOCH - 60)
        inputs = self.inputs(self.running(1, 5 * GIB, session="group", run=run),
                             self.running(2, 5 * GIB, session="group", run=run),
                             self.running(3, 8 * GIB, session="single"))
        result = gate.admission_pass(inputs, inputs.now, admission_policy_fixture())
        self.assertEqual(result.rows[0].holder, admission_records.SessionHolder("group", "group"))
        self.assertEqual(result.rows[0].decision.state, "hold")

    def test_room_wait_uses_the_progress_charge_instead_of_the_full_reservation(self) -> None:
        inputs = self.inputs(self.running(1, 20 * GIB, session="late"),
                             self.running(2, 6 * GIB, session="larger"))
        first = inputs.running[0]
        reading = admission_records.ProgressAdjustedMemory(0, anonymous=admission_records.AnonymousRunUse(0),
            counter=progress.ProgressCounter("build:1", 90, 100),
            window=progress.WindowPeak(GIB, 20), remaining_need=GIB)
        inputs = replace(inputs, running=(replace(first, measured=reading), inputs.running[1]))
        result = gate.admission_pass(inputs, inputs.now, admission_policy_fixture())
        self.assertEqual(result.rows[0].holder, admission_records.SessionHolder("larger", "larger"))

    def test_unavailable_run_use_keeps_its_full_charge_when_selecting_the_holder(self) -> None:
        inputs = self.inputs(self.running(1, 12 * GIB, session="unreadable",
            use=admission_records.RunUseUnavailable("anonymous reading missing")),
            self.running(2, 8 * GIB, session="measured", use=admission_records.AnonymousRunUse(7 * GIB)))
        result = gate.admission_pass(inputs, inputs.now, admission_policy_fixture())
        self.assertEqual(result.rows[0].holder, admission_records.SessionHolder("unreadable", "unreadable"))

    def test_a_running_unit_without_a_session_is_the_holder(self) -> None:
        inputs = self.inputs(self.running(1, 8 * GIB, session="", unit="compiler"))
        result = gate.admission_pass(inputs, inputs.now, admission_policy_fixture())
        self.assertEqual(result.rows[0].holder, admission_records.UnitHolder("compiler"))

    def test_a_waiter_behind_the_protected_head_names_that_head(self) -> None:
        inputs = self.inputs(self.running(1, 8 * GIB, session="unrelated"))
        inputs = replace(inputs, ordered=[(Path("head"), self.waiter(100, session="head")),
                                         (Path("tail"), self.waiter(200, session="tail"))])
        result = gate.admission_pass(inputs, inputs.now, admission_policy_fixture())
        self.assertEqual(result.rows[1].holder, admission_records.SessionHolder("head", "head"))
        self.assertIsInstance(result.rows[1].decision.order_hold, admission_records.HeldBehindHead)

    def test_a_protected_head_without_a_session_names_its_unit(self) -> None:
        inputs = self.inputs(self.running(1, 8 * GIB))
        inputs = replace(inputs, ordered=[(Path("head"), self.waiter(100, session="", unit="head-unit")),
                                         (Path("tail"), self.waiter(200))])
        result = gate.admission_pass(inputs, inputs.now, admission_policy_fixture())
        self.assertEqual(result.rows[1].holder, admission_records.UnitHolder("head-unit"))

    def test_a_continuation_extra_protects_its_waiter_before_the_ordinary_head(self) -> None:
        run = LiveBuildRun(900, "900", NOW_EPOCH - 60)
        head = self.waiter(100, session="ordinary")
        continuation = self.waiter(200, session="continuation", need=10 * GIB)
        continuation["build_run"] = run
        continuation["order_since"] = run.started_at
        inputs = self.inputs(self.running(1, GIB, session="other"))
        absent = admission_records.EndedStepFactNotRecorded()
        identity = admission_records.EndedStepFacts("check", admission_records.PackageNotRecorded(),
                                                    absent, absent, admission_records.NoEndedStepStaff())
        slot = admission_records.BetweenStepsSlot(run, "previous", 2 * GIB, NOW_EPOCH + 10, identity)
        inputs = replace(inputs, ordered=[(Path("head"), head), (Path("continuation"), continuation)],
            slots=(admission_records.ContinuationSlot(slot, admission_records.waiter_owner(continuation)),))
        result = gate.admission_pass(inputs, inputs.now, admission_policy_fixture())
        ordinary = next(row for row in result.rows if row.owner == admission_records.waiter_owner(head))
        self.assertEqual(ordinary.holder, admission_records.SessionHolder("continuation", "continuation"))

    def test_pressure_unreadable_reading_spacing_and_refresh_name_no_holder(self) -> None:
        inputs = self.inputs(self.running(1, 12 * GIB))
        expired = self.waiter(999)
        expired["estimated_at"] = NOW_EPOCH - 10000
        cases = (
            replace(inputs, pressure=admission_records.MemoryPressure(10, 20, 0)),
            replace(inputs, pressure=admission_records.PressureUnavailable("PSI missing")),
            replace(inputs, host=admission_records.ReadingUnavailable("meminfo missing")),
            replace(inputs, spacing=admission_records.NextStartAt(NOW_EPOCH + 5)),
            replace(inputs, ordered=[(Path("waiting"), expired)]),
        )
        for current in cases:
            with self.subTest(pressure=current.pressure, host=current.host, spacing=current.spacing,
                              waiter=current.ordered[0][1]):
                result = gate.admission_pass(current, current.now, admission_policy_fixture())
                self.assertEqual(result.rows[0].holder, admission_records.NoHolder())
                self.assertEqual(result.rows[0].decision.state, "hold")

    def test_an_unregistered_ci_job_is_never_the_holder(self) -> None:
        ci = ci_step(30 * GIB, RunningServiceJob(NOW_EPOCH - 60))
        inputs = self.inputs(self.running(1, 4 * GIB, session="build"), ci)
        result = gate.admission_pass(inputs, inputs.now, admission_policy_fixture())
        self.assertEqual(result.rows[0].holder, admission_records.SessionHolder("build", "build"))

    def test_overlapping_processes_select_the_same_holder_in_both_reservation_orders(self) -> None:
        run = LiveBuildRun(900, "900", NOW_EPOCH - 60)
        shared = admission_records.ProcessAnonymousUse(700, admission_records.AnonymousRunUse(10 * GIB))
        steps = [self.running(1, GIB, session="shared", run=run),
                 self.running(2, GIB, session="shared", run=run)]
        steps = [replace(step, measured=admission_records.MeasuredMemory(10 * GIB,
            anonymous=admission_records.AnonymousRunUse(10 * GIB), anonymous_source=admission_records.ProcessSource((shared,))))
            for step in steps]
        for ordered in (steps, list(reversed(steps))):
            with self.subTest(order=[step.pid for step in ordered]):
                inputs = self.inputs(*ordered, self.running(3, 12 * GIB, session="larger"))
                result = gate.admission_pass(inputs, inputs.now, admission_policy_fixture())
                self.assertEqual(result.rows[0].holder, admission_records.SessionHolder("larger", "larger"))
                room = result.policy.room
                assert isinstance(room, admission_records.MemoryRoom)
                self.assertEqual(room.used, 10 * GIB)


class DecisionTests(unittest.TestCase):
    def test_alone_covers_need_and_earlyoom_reserve(self) -> None:
        result = queue_decision(23 * GIB, 60 * GIB, 20 * GIB, [])
        self.assertEqual((result.state, result.threshold, result.reserve), ("admit", 23 * GIB, 3 * GIB))
        self.assertEqual(queue_decision(23 * GIB - 1, 60 * GIB, 20 * GIB, []).state, "hold")

    def test_measured_use_is_not_charged_again_but_remaining_need_is_kept(self) -> None:
        running: list[admission_records.StepMemory] = [admission_records.MeasuredMemory(3 * GIB, admission_records.LifetimePromise(3 * GIB), anonymous=admission_records.AnonymousRunUse(3 * GIB)), admission_records.PromisedMemory(2 * GIB)]
        result = queue_decision(10 * GIB, 60 * GIB, 5 * GIB, running)
        self.assertEqual((result.promised, result.measured, result.threshold, result.state),
                         (2 * GIB, 3 * GIB, 10 * GIB, "admit"))
        self.assertEqual(queue_decision(10 * GIB - 1, 60 * GIB, 5 * GIB, running).state, "hold")


    def test_no_total_has_no_reserve(self) -> None:
        result = queue_decision(5 * GIB, admission_records.UnknownHostTotal(), 5 * GIB, [])
        self.assertEqual((result.reserve, result.threshold, result.state), (3 * GIB, 8 * GIB, "hold"))


    def test_psi_11_holds_a_step_that_fits_memory_and_budget(self) -> None:
        decision = queue_decision(40 * GIB, 60 * GIB, GIB, [], pressure=admission_records.MemoryPressure(11, condition="full"))
        self.assertEqual(decision.state, "hold")


class HistoryTests(unittest.TestCase):
    root: Path = Path()
    admission: Path = Path()
    host: str = ""

    @override
    def setUp(self) -> None:
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch.dict(os.environ, fake_memory_readings(self.root)))
        self.admission = self.root / "admission"
        self.admission.mkdir()
        self.host = "test-host"

    def add_measured(self, count: int, *, host: str = "test-host", repo: str = "hana",
                     at: datetime = HISTORY_AT, test_threads: int | None = None,
                     start_gib: int = 1) -> None:
        rows: list[dict[str, object]] = []
        for index in range(count):
            row: dict[str, object] = {
                "host": host, "repo": repo, "step": "nextest",
                "ended_at": store.utc_iso(at.timestamp()),
                "anon_peak_bytes": (start_gib + index) * GIB,
            }
            if test_threads is not None:
                row["test_threads"] = test_threads
            rows.append(row)
        write_history_rows(self.root, rows, indexed=True)

    def add_index(self, *, at: datetime = HISTORY_AT) -> None:
        with closing(sqlite3.connect(file_marks.index_path_in(self.root))) as db, db:
            _ = db.execute("CREATE TABLE IF NOT EXISTS steps(host TEXT, repo TEXT, step TEXT, started_at TEXT, peak_mem_bytes INTEGER, crates_compiled INTEGER DEFAULT 1)")
            for index in range(5):
                _ = db.execute("INSERT INTO steps(host,repo,step,started_at,peak_mem_bytes) VALUES (?, ?, ?, ?, ?)",
                               (self.host, "hana", "nextest", store.utc_iso(at.timestamp()), (index + 1) * GIB))

    def peak(self) -> admission_records.ExpectedPeak:
        return step_estimator.expected_peak(HANA, "nextest", self.host, NOW, self.root, first_peak_bytes=admission_configuration_fixture().program_first_peaks["cargo"])

    def test_unfinished_rows_do_not_change_the_full_suite_estimate(self) -> None:
        self.add_measured(5)
        assert_unfinished_history_ignored(self, self.admission / "anon_peaks.jsonl", self.peak)

    def test_the_history_window_decodes_no_row_that_ended_a_day_before_it(self) -> None:
        window_start = NOW - timedelta(days=step_estimator.HISTORY_DAYS)
        self.add_measured(40, at=window_start - timedelta(days=3))
        self.add_measured(1, at=window_start + timedelta(minutes=10), start_gib=20)
        # This row came late: it follows a newer row, but it ended before the window.
        self.add_measured(1, at=window_start - timedelta(hours=5), start_gib=30)
        self.add_measured(5, at=window_start + timedelta(hours=1), start_gib=3)
        with patch.object(json, "loads", wraps=json.loads) as decode:
            history = step_estimator.read_estimate_history(self.root, self.host, ("nextest",), NOW)
        self.assertEqual(sorted(cast(int, row["anon_peak_bytes"]) // GIB for row in history.rows["nextest"]),
                         [3, 4, 5, 6, 7, 20])
        self.assertLess(decode.call_count, 40)

    def test_the_history_window_decodes_no_row_of_another_host_or_step(self) -> None:
        self.add_measured(30, host="other-host")
        self.add_measured(5)
        with patch.object(json, "loads", wraps=json.loads) as decode:
            history = step_estimator.read_estimate_history(self.root, self.host, ("nextest",), NOW)
            program = step_estimator.program_peak_estimate("clippy", self.host, NOW, self.root, 1)
        self.assertEqual(len(history.rows["nextest"]), 5)
        self.assertEqual(program, admission_records.FirstProgramPeak(1))
        self.assertLess(decode.call_count, 30)

    def test_measured_overrides_index_at_five(self) -> None:
        self.add_index()
        self.add_measured(4)
        self.assertEqual(self.peak(), admission_records.ExpectedPeak(int(5 * GIB * step_estimator.ANON_SHARE), "buildlog", 5))
        self.add_measured(1)
        self.assertEqual(self.peak(), admission_records.ExpectedPeak(4 * GIB, "measured", 5))

    def test_stale_and_other_host_are_excluded(self) -> None:
        self.add_measured(5, at=NOW - timedelta(days=15))
        self.add_measured(5, host="other-host")
        self.assertEqual(self.peak(), admission_records.ExpectedPeak(12 * GIB, "fallback", 0))

    def test_a_repo_with_few_runs_keeps_its_largest_peak_below_the_pool(self) -> None:
        self.add_measured(3, repo="other")
        self.add_measured(4, start_gib=10)
        self.assertEqual(self.peak(), admission_records.ExpectedPeak(13 * GIB, "measured", 4))

    def test_own_buildlog_history_comes_before_the_pooled_p90(self) -> None:
        self.add_index()
        self.add_measured(5, repo="other")
        self.assertEqual(self.peak(), admission_records.ExpectedPeak(int(5 * GIB * step_estimator.ANON_SHARE), "buildlog", 5))

    def test_missing_index_or_history_is_fallback(self) -> None:
        self.assertEqual(self.peak().source, "fallback")
        self.add_index()
        self.assertEqual(self.peak().source, "buildlog")

    def test_legacy_index_without_compile_counts_keeps_its_clippy_peaks(self) -> None:
        with closing(sqlite3.connect(file_marks.index_path_in(self.root))) as db, db:
            _ = db.execute("CREATE TABLE steps(host TEXT, repo TEXT, step TEXT, started_at TEXT, "
                           + "peak_mem_bytes INTEGER, argv TEXT)")
            _ = db.executemany("INSERT INTO steps VALUES (?, ?, ?, ?, ?, ?)", [
                (self.host, "hana", "clippy", HISTORY_AT.isoformat(), 4 * GIB,
                 json.dumps(["cargo", "clippy"]))
            ] * 5)
        config = admission_configuration_fixture()
        peak = step_estimator.expected_peak(HANA, "clippy", self.host, NOW, self.root,
                                  first_peak_bytes=config.program_first_peaks["cargo"])
        self.assertEqual(peak, admission_records.ExpectedPeak(int(4 * GIB * step_estimator.ANON_SHARE), "buildlog", 5))

    def test_a_check_takes_its_need_only_from_checks_with_the_same_targets(self) -> None:
        # verify.sh check moved to --all-targets (2026-11-23); test code raises the hana check peak.
        for targets, start_gib in ((("--lib", "--bins"), 1), (("--all-targets",), 10)):
            write_history_rows(self.root, [{
                "host": self.host, "repo": "hana", "step": "check",
                "ended_at": store.utc_iso(HISTORY_AT.timestamp()), "anon_peak_bytes": (start_gib + index) * GIB,
            } for index in range(5)], indexed=True, arguments=("cargo", "check", "--workspace", *targets))
        # A peak that the index has not joined yet has unknown targets; neither estimate uses it.
        unjoined: dict[str, object] = {
            "host": self.host, "repo": "hana", "step": "check",
            "ended_at": store.utc_iso(HISTORY_AT.timestamp()), "anon_peak_bytes": 30 * GIB,
        }
        write_history_rows(self.root, [unjoined] * 5)
        first_peak = admission_configuration_fixture().program_first_peaks["cargo"]
        for argv, expected in ((["cargo", "check", "--workspace", "--lib", "--bins"], 5 * GIB),
                               (["cargo", "check", "--workspace", "--all-targets"], 14 * GIB)):
            with self.subTest(argv=argv):
                peak = step_estimator.expected_peak(HANA, "check", self.host, NOW, self.root,
                                                    targets=step_estimator.check_targets(argv),
                                                    first_peak_bytes=first_peak)
                self.assertEqual(peak, admission_records.ExpectedPeak(expected, "measured", 5))

    def test_indexed_check_peaks_keep_the_same_targets(self) -> None:
        with closing(sqlite3.connect(file_marks.index_path_in(self.root))) as db, db:
            _ = db.execute("CREATE TABLE steps(host TEXT, repo TEXT, step TEXT, started_at TEXT, "
                           + "peak_mem_bytes INTEGER, argv TEXT)")
            _ = db.executemany("INSERT INTO steps VALUES (?, ?, ?, ?, ?, ?)", [
                (self.host, "hana", "check", HISTORY_AT.isoformat(), gib * GIB,
                 json.dumps(["cargo", "check", "--workspace", *targets]))
                for targets, gib in ((("--lib", "--bins"), 2), (("--all-targets",), 8)) for _ in range(5)])
        first_peak = admission_configuration_fixture().program_first_peaks["cargo"]
        cases: tuple[tuple[step_estimator.CheckTargets, int], ...] = (("named", 2), ("all-targets", 8))
        for targets, gib in cases:
            with self.subTest(targets=targets):
                peak = step_estimator.expected_peak(HANA, "check", self.host, NOW, self.root, targets=targets,
                                                    first_peak_bytes=first_peak)
                self.assertEqual(peak, admission_records.ExpectedPeak(int(gib * GIB * step_estimator.ANON_SHARE),
                                                                      "buildlog", 5))

    def test_measured_history_pools_every_width_unless_one_is_named(self) -> None:
        self.add_measured(5, test_threads=16)
        self.add_measured(5, test_threads=4, start_gib=6)
        self.assertEqual(
            step_estimator.expected_peak(HANA, "nextest", self.host, NOW, self.root, test_threads=16, first_peak_bytes=admission_configuration_fixture().program_first_peaks["cargo"]),
            admission_records.ExpectedPeak(5 * GIB, "measured", 5),
        )
        self.assertEqual(
            step_estimator.expected_peak(HANA, "nextest", self.host, NOW, self.root, first_peak_bytes=admission_configuration_fixture().program_first_peaks["cargo"]),
            admission_records.ExpectedPeak(9 * GIB, "measured", 10),
        )

    def test_future_measured_records_do_not_override_prior_index_history(self) -> None:
        """F002: a historical report excludes measured records beyond its end."""
        self.add_index()
        self.add_measured(5, at=NOW + timedelta(seconds=1), start_gib=10)
        self.assertEqual(self.peak(), admission_records.ExpectedPeak(int(5 * GIB * step_estimator.ANON_SHARE), "buildlog", 5))

    def test_future_index_rows_do_not_supply_buildlog_history(self) -> None:
        """F002: a historical report excludes index rows beyond its end."""
        self.add_index(at=NOW + timedelta(seconds=1))
        self.assertEqual(self.peak(), admission_records.ExpectedPeak(12 * GIB, "fallback", 0))

    def test_buildlog_tier_keeps_filtered_runs_separate(self) -> None:
        self.add_index()
        with closing(sqlite3.connect(file_marks.index_path_in(self.root))) as db, db:
            _ = db.execute("ALTER TABLE steps ADD COLUMN argv TEXT")
            _ = db.execute("UPDATE steps SET argv = ?", (json.dumps(["cargo", "nextest", "run"]),))
            for _ in range(5):
                _ = db.execute("INSERT INTO steps(host,repo,step,started_at,peak_mem_bytes,argv) VALUES (?, ?, ?, ?, ?, ?)",
                               (self.host, "hana", "nextest", store.utc_iso(HISTORY_AT.timestamp()), 2 * GIB,
                                json.dumps(["cargo", "nextest", "run", "-E", "test(one)"])))
        self.assertEqual(self.peak(), admission_records.ExpectedPeak(int(5 * GIB * step_estimator.ANON_SHARE), "buildlog", 5))
        self.assertEqual(step_estimator.expected_peak(HANA, "nextest", self.host, NOW, self.root, scope="filtered", first_peak_bytes=admission_configuration_fixture().program_first_peaks["cargo"]),
                         admission_records.ExpectedPeak(int(2 * GIB * step_estimator.ANON_SHARE), "buildlog", 5))

    def test_scratch_checkout_cannot_take_legacy_buildlog_samples_by_repository_name(self) -> None:
        self.add_index()
        scratch = admission_records.RepositoryIdentity(HANA.key, HANA.name)
        self.assertEqual(step_estimator.expected_peak(scratch, "nextest", self.host, NOW, self.root, first_peak_bytes=admission_configuration_fixture().program_first_peaks["cargo"]).source,
                         "fallback")


class FilteredPromiseTests(unittest.TestCase):
    root: Path = Path()
    host: str = "test-host"

    @override
    def setUp(self) -> None:
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch.dict(os.environ, fake_memory_readings(self.root)))
        (self.root / "admission").mkdir()


    def test_shared_call_keeps_compile_results_and_nextest_selection_separate(self) -> None:
        rows: list[dict[str, object]] = [{
            "host": self.host, "repo": HANA.name, "repo_identity": HANA.key,
            "step": step, "call_id": "shared", "anon_peak_bytes": peak,
            "ended_at": store.utc_iso(HISTORY_AT.timestamp()),
        } for step, peak in (("build", 8 * GIB), ("nextest", 3 * GIB))]
        write_history_rows(self.root, rows, indexed=True)
        arguments = ["cargo", "nextest", "run", "-E", "package(hana) & test(native_rate)"]
        with closing(sqlite3.connect(file_marks.index_path_in(self.root))) as db, db:
            _ = db.execute("UPDATE steps SET crates_compiled=0 WHERE step='build'")
            _ = db.execute("UPDATE steps SET crates_compiled=7, argv=? WHERE step='nextest'",
                           (json.dumps(arguments),))
        history = step_estimator.read_estimate_history(self.root, self.host, ("build", "nextest"), NOW)
        grouped = step_estimator.compiling_history(history)
        self.assertEqual(grouped["build"], [])
        self.assertEqual(len(grouped["nextest"]), 1)
        item, evidence = grouped["nextest"][0]
        self.assertEqual(evidence.compilation, CompiledCrates(7))
        self.assertEqual(step_estimator.history_selection(item, evidence),
                         step_estimator.HistorySelection("hana", "filtered", ("native_rate",)))
        self.assertEqual(self.promise(), admission_records.ExpectedPeak(3 * GIB, "measured", 1))

    def test_package_check_keeps_legacy_measured_peaks_without_package_fields(self) -> None:
        arguments = ["cargo", "check", "-p", "hana"]
        rows: list[dict[str, object]] = [{
            "host": self.host, "repo": HANA.legacy_name, "repo_identity": HANA.key,
            "step": "check", "anon_peak_bytes": 2 * GIB,
            "ended_at": store.utc_iso(HISTORY_AT.timestamp()),
        }] * 5
        write_history_rows(self.root, rows, indexed=True)
        with closing(sqlite3.connect(file_marks.index_path_in(self.root))) as db, db:
            _ = db.execute("UPDATE steps SET argv=?", (json.dumps(arguments),))
        config = admission_configuration_fixture()
        estimate = step_estimator.expected_peak(
            HANA, "check", self.host, NOW, self.root,
            package=step_estimator.test_package(arguments), scope=step_estimator.test_scope(arguments),
            first_peak_bytes=config.program_first_peaks["cargo"])
        self.assertEqual(estimate, admission_records.ExpectedPeak(2 * GIB, "measured", 5))

    def samples(self, peaks: list[int], *, package: str = "hana", filters: tuple[str, ...] = (),
                scope: admission_records.TestScope = "filtered", step: str = "nextest",
                repository: admission_records.RepositoryIdentity = HANA, host: str = "test-host",
                at: datetime = HISTORY_AT, crates: int | None = 1,
                keyed: bool = True, indexed: bool = True) -> None:
        write_history_rows(self.root, ({
            "host": host, "repo": repository.name, "repo_identity": repository.key if keyed else "",
            "step": step, "test_scope": scope, "package": package,
            "filters": list(filters), "anon_peak_bytes": peak,
            "ended_at": store.utc_iso(at.timestamp()),
        } for peak in peaks), indexed=indexed, crates=crates)

    def legacy_selection_sample(self, call_id: str, anonymous_peak: int,
                                indexed_peak: int, expression: str) -> None:
        """Keep the selection only in argv, as the older recorder did."""
        write_history_rows(self.root, [{
            "host": self.host, "repo": CARGO_LINER.legacy_name, "step": "nextest",
            "call_id": call_id, "anon_peak_bytes": anonymous_peak,
            "ended_at": store.utc_iso(HISTORY_AT.timestamp()),
        }], indexed=True)
        arguments = ["cargo", "nextest", "run", "-E", expression]
        with closing(sqlite3.connect(file_marks.index_path_in(self.root))) as db, db:
            _ = db.execute("UPDATE steps SET argv=?, peak_mem_bytes=? WHERE call_id=?",
                           (json.dumps(arguments), indexed_peak, call_id))

    def test_legacy_exact_selection_uses_its_anonymous_peak_before_the_indexed_peak(self) -> None:
        # The cargo-tile row supplied the indexed_exact tier on 2026-10-22.
        # Its exact and package histories contain the same anonymous row.
        names = ("an_excluded_command_after_a_valued_global_option_is_excluded",
                 "cargo_offline_port_passes_straight_through_the_shim",
                 "the_installed_shim_skips_every_valued_global_option")
        expression = "package(cargo-tile) & (" + " | ".join(f"test({name})" for name in names) + ")"
        self.legacy_selection_sample("v20261018T004601-3696591-31646",
                                     1_114_603_520, 2_897_424_384, expression)
        estimate = self.promise(names, repository=CARGO_LINER, package="cargo-tile")
        self.assertEqual(estimate, admission_records.ExpectedPeak(1_114_603_520, "measured", 1))

    def test_legacy_package_selection_recovers_anonymous_peaks_for_an_unseen_filter(self) -> None:
        # These cargo-handler rows supplied the indexed tier on 2026-10-21.
        # No exact row matches the new filter, so the package ranked peak sets the promise.
        samples = (
            ("v20261021T155249-4110155-296", 833_626_112, 3_038_146_560,
             "light_running_and_waiting_stems"),
            ("v20261021T152015-1436029-2533", 828_477_440, 2_620_203_008,
             "shell_running_uses_agent_running_ink"),
            ("v20261021T141843-3388864-5330", 1_114_439_680, 3_182_821_376,
             "default_tree_sort_preserves"),
            ("v20261021T140931-2292796-12929", 1_125_695_488, 3_289_464_832,
             "shell_rows_draw_running"),
            ("v20261021T130628-2237327-5786", 530_890_752, 2_714_832_896,
             "unassigned_and_unlabeled_role_cells"),
        )
        for call_id, anonymous_peak, indexed_peak, name in samples:
            self.legacy_selection_sample(call_id, anonymous_peak, indexed_peak,
                                         f"package(cargo-handler) & test({name})")
        estimate = self.promise(("new_filter",), repository=CARGO_LINER, package="cargo-handler")
        self.assertEqual(estimate, admission_records.ExpectedPeak(1_125_695_488, "measured", 5))

    def test_full_package_selection_excludes_other_packages_from_legacy_anonymous_history(self) -> None:
        # The full cargo-handler tier mixed these packages on 2026-10-21.
        samples = (
            ("cargo-handler", "v20261021T153138-2292084-16164", 671_563_776, 2_940_760_064),
            ("cargo-handler", "v20261021T150957-577237-15636", 709_586_944, 3_062_943_744),
            ("cargo-handler", "v20261021T144821-2738321-14641", 670_871_552, 3_004_026_880),
            ("cargo-handler", "v20261021T143045-736918-24002", 1_101_647_872, 2_983_149_568),
            ("cargo-handler", "v20261021T134700-3850863-2816", 1_168_596_992, 2_912_776_192),
            ("cargo-berth", "v20261021T115802-2170238-2089", 1_721_237_504, 4_158_533_632),
            ("cargo-berth", "v20261021T115036-1012290-20085", 1_943_429_120, 4_275_789_824),
            ("cargo-berth", "v20261021T114640-618929-30845", 952_893_440, 3_459_043_328),
            ("cargo-berth", "v20261021T114115-4061014-30821", 1_681_874_944, 4_025_790_464),
            ("cargo-berth", "v20261021T113635-3464735-28770", 1_779_761_152, 4_688_084_992),
        )
        for package, call_id, anonymous_peak, indexed_peak in samples:
            self.legacy_selection_sample(call_id, anonymous_peak, indexed_peak,
                                         f"package({package})")
        estimate = self.promise((), repository=CARGO_LINER, package="cargo-handler", scope="full")
        self.assertEqual(estimate, admission_records.ExpectedPeak(1_168_596_992, "measured", 5))

    def test_a_larger_package_peak_protects_a_lower_exact_filter_peak(self) -> None:
        # These rows appear in promise_sources.json as anon:30269 and anon:30112.
        self.legacy_selection_sample(
            "v20261021T155249-4110155-296", 833_626_112, 3_038_146_560,
            "package(cargo-handler) & test(light_running_and_waiting_stems)")
        self.legacy_selection_sample(
            "v20261021T140931-2292796-12929", 1_125_695_488, 3_289_464_832,
            "package(cargo-handler) & (test(shell_rows_draw_running) | test(shell_timer_status_keeps)"
            + " | test(status_cells_keep_glyph) | test(showrunner_session_sort_ignores)"
            + " | test(unassigned_session_sort_ignores) | test(summary_name_sort_ignores))")
        estimate = self.promise(("light_running_and_waiting_stems",),
                                repository=CARGO_LINER, package="cargo-handler")
        self.assertEqual(estimate, admission_records.ExpectedPeak(1_125_695_488, "measured", 2))

    def test_five_keyed_runs_exclude_older_unkeyed_peaks(self) -> None:
        self.samples([19 * GIB] * 10, scope="full", keyed=False)
        self.samples([2 * GIB] * 4, scope="full")
        before = step_estimator.expected_peak(HANA, "nextest", self.host, NOW, self.root,
                                    first_peak_bytes=admission_configuration_fixture().program_first_peaks["cargo"])
        self.assertEqual((before.bytes, before.count), (19 * GIB, 14))
        self.samples([2 * GIB], scope="full")
        after = step_estimator.expected_peak(HANA, "nextest", self.host, NOW, self.root,
                                   first_peak_bytes=admission_configuration_fixture().program_first_peaks["cargo"])
        self.assertEqual((after.bytes, after.count), (2 * GIB, 5))

    def test_sparse_repository_history_uses_own_largest_or_a_lower_pool(self) -> None:
        parent = self.root
        other = admission_records.RepositoryIdentity("https://example.org/nate/other", "other", "other")
        for count in range(1, 5):
            for pool, expected in ((18, 6), (2, 2)):
                with self.subTest(own_runs=count, pool=pool):
                    self.root = parent / f"{count}-{pool}"
                    (self.root / "admission").mkdir(parents=True)
                    self.samples([6 * GIB] * count, scope="full")
                    self.samples([pool * GIB] * 50, scope="full", repository=other)
                    peak = step_estimator.expected_peak(HANA, "nextest", self.host, NOW, self.root,
                                              first_peak_bytes=admission_configuration_fixture().program_first_peaks["cargo"])
                    self.assertEqual(peak.bytes, expected * GIB)
        self.root = parent

    def test_compile_history_excludes_known_zero_counts_and_keeps_unknown_counts(self) -> None:
        self.samples([7 * GIB], filters=("native_rate",), crates=3)
        self.samples([20 * GIB] * 10, filters=("native_rate",), crates=0)
        self.assertEqual(self.promise(), admission_records.ExpectedPeak(7 * GIB, "measured", 1))
        self.samples([21 * GIB] * 10, filters=("native_rate",), crates=None)
        self.assertEqual(self.promise(), admission_records.ExpectedPeak(21 * GIB, "measured", 11))

    def test_unknown_attempt_between_zero_attempts_keeps_its_compile_peak(self) -> None:
        self.samples([7 * GIB], filters=("native_rate",), crates=0)
        with closing(sqlite3.connect(file_marks.index_path_in(self.root))) as db, db:
            for count in (None, 0):
                _ = db.execute("INSERT INTO steps(host,repo,step,started_at,call_id,crates_compiled) "
                               + "SELECT host,repo,step,started_at,call_id,? FROM steps LIMIT 1", (count,))
        self.assertEqual(self.promise(), admission_records.ExpectedPeak(7 * GIB, "measured", 1))

    def test_legacy_index_without_compile_counts_keeps_its_filtered_nextest_peaks(self) -> None:
        arguments = ["cargo", "nextest", "run", "-E", "package(hana) & test(native_rate)"]
        with closing(sqlite3.connect(file_marks.index_path_in(self.root))) as db, db:
            _ = db.execute("CREATE TABLE steps(host TEXT, repo TEXT, step TEXT, started_at TEXT, "
                           + "peak_mem_bytes INTEGER, argv TEXT)")
            _ = db.executemany("INSERT INTO steps VALUES (?, ?, ?, ?, ?, ?)", [
                (self.host, "hana", "nextest", HISTORY_AT.isoformat(), 8 * GIB, json.dumps(arguments))
            ] * 5)
        peak = self.promise()
        self.assertEqual(peak, admission_records.ExpectedPeak(int(8 * GIB * step_estimator.ANON_SHARE), "buildlog", 5))

    def test_missing_call_and_step_matches_keep_peaks_until_classification(self) -> None:
        self.samples([3 * GIB], filters=("native_rate",))
        self.samples([20 * GIB] * 10, filters=("native_rate",), indexed=False)
        write_history_rows(self.root, [{
            "host": self.host, "repo": "hana", "repo_identity": HANA.key,
            "step": "nextest", "test_scope": "filtered", "package": "hana",
            "filters": ["native_rate"], "anon_peak_bytes": 21 * GIB,
            "call_id": "different-step", "ended_at": store.utc_iso(HISTORY_AT.timestamp()),
        }])
        with closing(sqlite3.connect(file_marks.index_path_in(self.root))) as db, db:
            _ = db.execute("INSERT INTO steps(host,repo,step,started_at,call_id,crates_compiled) "
                           + "VALUES (?,?,?,?,?,?)",
                           (self.host, "hana", "check", HISTORY_AT.isoformat(), "different-step", 5))
        self.assertEqual(self.promise(), admission_records.ExpectedPeak(20 * GIB, "measured", 12))

    def test_gate_history_remains_saved_without_entering_cargo_estimates(self) -> None:
        self.samples([3 * GIB] * 5, scope="full")
        self.samples([20 * GIB] * 10, scope="full", step="gate", indexed=False)
        path = self.root / "admission/anon_peaks.jsonl"
        before = path.read_bytes()
        peak = step_estimator.expected_peak(HANA, "nextest", self.host, NOW, self.root,
                                  first_peak_bytes=admission_configuration_fixture().program_first_peaks["cargo"])
        self.assertEqual(peak, admission_records.ExpectedPeak(3 * GIB, "measured", 5))
        self.assertEqual(path.read_bytes(), before)
        self.assertEqual(sum(row["step"] == "gate" for row in step_estimator.anonymous_history_rows(path)), 10)

    def promise(self, filters: tuple[str, ...] = ("native_rate",), *,
                repository: admission_records.RepositoryIdentity = HANA, package: str = "hana",
                scope: admission_records.TestScope = "filtered") -> admission_records.ExpectedPeak:
        config = admission_configuration_fixture()
        return step_estimator.expected_peak(repository, "nextest", self.host, NOW, self.root,
                                  scope=scope, package=package, filters=filters,
                                  first_peak_bytes=config.program_first_peaks["cargo"])

    def test_unfinished_rows_do_not_change_the_filtered_estimate(self) -> None:
        self.samples([3 * GIB], filters=("native_rate",))
        assert_unfinished_history_ignored(
            self, self.root / "admission/anon_peaks.jsonl",
            self.promise)

    def test_filter_name_order_keeps_the_larger_exact_p90(self) -> None:
        self.samples([number * GIB for number in range(11, 21)], filters=("render", "native_rate"))
        self.samples([14 * GIB] * 10, filters=("other",))
        self.samples([19 * GIB] * 10, scope="full")
        for filters in (("native_rate", "render"), ("render", "native_rate")):
            with self.subTest(filters=filters):
                self.assertEqual(self.promise(filters), admission_records.ExpectedPeak(19 * GIB, "measured", 10))

    def test_a_lower_exact_sample_keeps_the_larger_package_p90(self) -> None:
        self.samples([2 * GIB], filters=("native_rate",))
        self.samples([9 * GIB] * 10, filters=("render",))
        self.assertEqual(self.promise(), admission_records.ExpectedPeak(9 * GIB, "measured", 11))

    def test_unseen_filter_set_uses_all_filtered_runs_of_the_same_package(self) -> None:
        self.samples([number * GIB for number in range(1, 6)], filters=("render",))
        self.samples([number * GIB for number in range(6, 11)], filters=("audio",))
        self.samples([17 * GIB] * 10, filters=("native_rate",), package="hana-ui")
        other = admission_records.RepositoryIdentity("https://example.org/nate/other", "other", "other")
        self.samples([18 * GIB] * 10, filters=("native_rate",), repository=other)
        self.samples([19 * GIB] * 10, scope="full")
        self.assertEqual(self.promise(), admission_records.ExpectedPeak(9 * GIB, "measured", 10))

    def test_measured_compile_peak_below_the_floor_keeps_its_promise(self) -> None:
        compile_peak = step_estimator.FILTERED_FLOOR // 2
        self.samples([compile_peak] * 5, step="check", scope="full")
        self.samples([19 * GIB] * 5, scope="full")
        self.assertEqual(self.promise().bytes, compile_peak)

    def test_no_filtered_history_keeps_compile_peak_above_the_floor(self) -> None:
        compile_peak = 2 * step_estimator.FILTERED_FLOOR
        self.samples([compile_peak] * 5, step="check", scope="full")
        self.samples([4 * compile_peak] * 5, step="check", scope="full", package="hana-ui")
        self.samples([5 * compile_peak] * 5, scope="full")
        self.assertEqual(self.promise().bytes, compile_peak)

    def test_no_compile_or_filtered_history_uses_floor_instead_of_full_suite(self) -> None:
        self.samples([19 * GIB] * 5, scope="full")
        self.samples([18 * GIB] * 5, package="hana-ui", filters=("native_rate",))
        self.assertEqual(self.promise().bytes, step_estimator.FILTERED_FLOOR)

    def test_compile_fallback_can_use_same_package_buildlog_history(self) -> None:
        with closing(sqlite3.connect(file_marks.index_path_in(self.root))) as db, db:
            _ = db.execute("CREATE TABLE IF NOT EXISTS steps(host TEXT, repo TEXT, step TEXT, started_at TEXT, "
                           + "peak_mem_bytes INTEGER, argv TEXT, crates_compiled INTEGER DEFAULT 1)")
            for package, peak in (("hana", 8 * GIB), ("hana-ui", 20 * GIB)):
                _ = db.executemany("INSERT INTO steps(host,repo,step,started_at,peak_mem_bytes,argv) VALUES (?, ?, ?, ?, ?, ?)", [
                    (self.host, "hana", "check", store.utc_iso(HISTORY_AT.timestamp()), peak,
                     json.dumps(["cargo", "check", "-p", package]))
                ] * 5)
        self.assertEqual(self.promise().bytes, max(step_estimator.FILTERED_FLOOR, int(8 * GIB * step_estimator.ANON_SHARE)))

    def test_package_anonymous_history_precedes_exact_indexed_history(self) -> None:
        self.samples([19 * GIB] * 10, filters=("other",))
        with closing(sqlite3.connect(file_marks.index_path_in(self.root))) as db, db:
            _ = db.execute("CREATE TABLE IF NOT EXISTS steps(host TEXT, repo TEXT, step TEXT, started_at TEXT, "
                           + "peak_mem_bytes INTEGER, argv TEXT, crates_compiled INTEGER DEFAULT 1)")
            for package, names, peaks in (
                ("hana", "test(render) | test(native_rate)", list(range(1, 11))),
                ("hana-ui", "test(render) | test(native_rate)", [20] * 10),
                ("hana", "test(other)", [21] * 10),
            ):
                argv = ["cargo", "nextest", "run", "-E", f"package({package}) & ({names})"]
                _ = db.executemany("INSERT INTO steps(host,repo,step,started_at,peak_mem_bytes,argv) VALUES (?, ?, ?, ?, ?, ?)", [
                    (self.host, "hana", "nextest", store.utc_iso(HISTORY_AT.timestamp()), peak * GIB,
                     json.dumps(argv)) for peak in peaks
                ])
        self.assertEqual(self.promise(("native_rate", "render")),
                         admission_records.ExpectedPeak(19 * GIB, "measured", 10))

    def test_verify_nextest_expression_supplies_package_and_canonical_filter_set(self) -> None:
        cases = (
            ("package(hana) & test(native_rate)", ("native_rate",)),
            ("package(hana) & (test(render) | test(native_rate))", ("native_rate", "render")),
            ("package(hana) & (test(render) | test(native_rate) | test(render))", ("native_rate", "render")),
            ("package(hana)", ()),
        )
        for expression, filters in cases:
            for arguments in (["-E", expression], ["--filterset=" + expression]):
                with self.subTest(arguments=arguments):
                    argv = ["cargo", "nextest", "run", "--workspace", "--test-threads", "16", *arguments]
                    self.assertEqual(step_estimator.test_package(argv), "hana")
                    self.assertEqual(step_estimator.test_filters(argv), filters)

    def test_filtered_history_respects_host_and_time_window(self) -> None:
        self.samples([19 * GIB] * 5, filters=("native_rate",), host="other-host")
        self.samples([19 * GIB] * 5, filters=("native_rate",), at=NOW - timedelta(days=15))
        self.samples([19 * GIB] * 5, filters=("native_rate",), at=NOW + timedelta(seconds=1))
        self.assertEqual(self.promise().bytes, step_estimator.FILTERED_FLOOR)

    def test_unfiltered_p90_is_unchanged_by_filtered_and_compile_history(self) -> None:
        self.samples([number * GIB for number in range(1, 11)], scope="full")
        self.samples([19 * GIB] * 10, filters=("native_rate",))
        self.samples([20 * GIB] * 10, step="check", scope="full")
        self.assertEqual(step_estimator.expected_peak(HANA, "nextest", self.host, NOW, self.root, first_peak_bytes=admission_configuration_fixture().program_first_peaks["cargo"]),
                         admission_records.ExpectedPeak(9 * GIB, "measured", 10))

    def test_non_verify_expressions_have_no_exact_package_or_filter_key(self) -> None:
        expressions = (
            "package(hana) & not test(native_rate)",
            "package(hana) & !test(native_rate)",
            "package(hana) & (test(native_rate) & test(render))",
            "package(hana) | test(native_rate)",
            "package(hana) & (test(native_rate) | not test(render))",
            "package(hana) & test(native_rate) & kind(lib)",
            "not package(hana) & test(native_rate)",
            "package(hana) & test(/native.*/)",
            "test(native_rate)",
        )
        for expression in expressions:
            for option in ("-E", "--filterset="):
                arguments = [option, expression] if option == "-E" else [option + expression]
                for package_arguments in ([], ["-p", "hana"]):
                    with self.subTest(expression=expression, option=option, package_arguments=package_arguments):
                        argv = ["cargo", "nextest", "run", *package_arguments, *arguments]
                        self.assertEqual(step_estimator.test_filters(argv), ())
                        self.assertEqual(step_estimator.test_package(argv), "")

    def test_multiple_filter_expressions_cannot_claim_a_verify_exact_key(self) -> None:
        for second in ("test(render)", "not test(native_rate)", "package(hana) & test(render)"):
            with self.subTest(second=second):
                argv = ["cargo", "nextest", "run", "-E", "package(hana) & test(native_rate)", "-E", second]
                self.assertEqual(step_estimator.test_filters(argv), ())
                self.assertEqual(step_estimator.test_package(argv), "")

    def test_non_verify_expression_keeps_the_broad_filtered_memory_estimate(self) -> None:
        self.samples([15 * GIB] * 5, package="")
        self.samples([2 * GIB] * 5, filters=("native_rate",))
        argv = ["cargo", "nextest", "run", "-E", "package(hana) & not test(native_rate)"]
        self.assertEqual(
            step_estimator.expected_peak(HANA, "nextest", self.host, NOW, self.root, scope=step_estimator.test_scope(argv),
                               package=step_estimator.test_package(argv), filters=step_estimator.test_filters(argv), first_peak_bytes=admission_configuration_fixture().program_first_peaks["cargo"]),
            admission_records.ExpectedPeak(15 * GIB, "measured", 10),
        )

    def test_negated_index_expression_cannot_supply_a_positive_exact_promise(self) -> None:
        self.samples([9 * GIB] * 5, filters=("other",))
        with closing(sqlite3.connect(file_marks.index_path_in(self.root))) as db, db:
            _ = db.execute("CREATE TABLE IF NOT EXISTS steps(host TEXT, repo TEXT, step TEXT, started_at TEXT, "
                           + "peak_mem_bytes INTEGER, argv TEXT, crates_compiled INTEGER DEFAULT 1)")
            for expression in ("package(hana) & not test(native_rate)", "package(hana) & !test(native_rate)"):
                _ = db.execute("INSERT INTO steps(host,repo,step,started_at,peak_mem_bytes,argv) VALUES (?, ?, ?, ?, ?, ?)",
                               (self.host, "hana", "nextest", store.utc_iso(HISTORY_AT.timestamp()), GIB,
                                json.dumps(["cargo", "nextest", "run", "-E", expression])))
        self.assertEqual(self.promise(), admission_records.ExpectedPeak(9 * GIB, "measured", 5))

    def test_unscoped_filtered_run_without_history_retains_the_legacy_fallback(self) -> None:
        argv = ["cargo", "nextest", "run", "--workspace", "-E", "test(native_rate)"]
        self.assertEqual(
            step_estimator.expected_peak(HANA, "nextest", self.host, NOW, self.root, scope=step_estimator.test_scope(argv),
                               package=step_estimator.test_package(argv), filters=step_estimator.test_filters(argv), first_peak_bytes=admission_configuration_fixture().program_first_peaks["cargo"]),
            admission_records.ExpectedPeak(12 * GIB, "fallback", 0),
        )

    def test_unscoped_filtered_run_uses_its_single_measured_peak(self) -> None:
        self.samples([2 * GIB], package="", filters=("native_rate",))
        self.assertEqual(
            step_estimator.expected_peak(HANA, "nextest", self.host, NOW, self.root,
                               scope="filtered", filters=("native_rate",), first_peak_bytes=admission_configuration_fixture().program_first_peaks["cargo"]),
            admission_records.ExpectedPeak(2 * GIB, "measured", 1),
        )

    def test_unscoped_filtered_run_keeps_its_own_peaks_below_the_pool(self) -> None:
        self.samples([2 * GIB] * 3, package="")
        other = admission_records.RepositoryIdentity("https://example.org/nate/other", "other", "other")
        self.samples([9 * GIB] * 5, package="", repository=other)
        self.assertEqual(
            step_estimator.expected_peak(HANA, "nextest", self.host, NOW, self.root, scope="filtered", first_peak_bytes=admission_configuration_fixture().program_first_peaks["cargo"]),
            admission_records.ExpectedPeak(2 * GIB, "measured", 3),
        )

    def test_no_filtered_history_uses_same_package_build_measurements(self) -> None:
        self.samples([8 * GIB] * 5, step="build", scope="full")
        self.samples([20 * GIB] * 5, step="build", scope="full", package="hana-ui")
        self.assertEqual(self.promise(), admission_records.ExpectedPeak(8 * GIB, "measured", 5))

    def test_build_measurements_precede_compile_index_history(self) -> None:
        self.samples([8 * GIB] * 5, step="build", scope="full")
        with closing(sqlite3.connect(file_marks.index_path_in(self.root))) as db, db:
            _ = db.execute("CREATE TABLE IF NOT EXISTS steps(host TEXT, repo TEXT, step TEXT, started_at TEXT, "
                           + "peak_mem_bytes INTEGER, argv TEXT, crates_compiled INTEGER DEFAULT 1)")
            _ = db.executemany("INSERT INTO steps(host,repo,step,started_at,peak_mem_bytes,argv) VALUES (?, ?, ?, ?, ?, ?)", [
                (self.host, "hana", "check", store.utc_iso(HISTORY_AT.timestamp()), 20 * GIB,
                 json.dumps(["cargo", "check", "-p", "hana"]))
            ] * 5)
        self.assertEqual(self.promise(), admission_records.ExpectedPeak(8 * GIB, "measured", 5))

    def test_no_filtered_history_uses_same_package_build_index_measurements(self) -> None:
        with closing(sqlite3.connect(file_marks.index_path_in(self.root))) as db, db:
            _ = db.execute("CREATE TABLE IF NOT EXISTS steps(host TEXT, repo TEXT, step TEXT, started_at TEXT, "
                           + "peak_mem_bytes INTEGER, argv TEXT, crates_compiled INTEGER DEFAULT 1)")
            for package, peak in (("hana", 8 * GIB), ("hana-ui", 20 * GIB)):
                _ = db.executemany("INSERT INTO steps(host,repo,step,started_at,peak_mem_bytes,argv) VALUES (?, ?, ?, ?, ?, ?)", [
                    (self.host, "hana", "build", store.utc_iso(HISTORY_AT.timestamp()), peak,
                     json.dumps(["cargo", "build", "-p", package]))
                ] * 5)
        self.assertEqual(self.promise(), admission_records.ExpectedPeak(int(8 * GIB * step_estimator.ANON_SHARE), "buildlog", 5))

    def test_indexed_member_compile_promise_can_exceed_the_full_suite(self) -> None:
        self.samples([12 * GIB] * 5, scope="full")
        with closing(sqlite3.connect(file_marks.index_path_in(self.root))) as db, db:
            _ = db.execute("CREATE TABLE IF NOT EXISTS steps(host TEXT, repo TEXT, step TEXT, started_at TEXT, "
                           + "peak_mem_bytes INTEGER, argv TEXT, crates_compiled INTEGER DEFAULT 1)")
            _ = db.executemany("INSERT INTO steps(host,repo,step,started_at,peak_mem_bytes,argv) VALUES (?, ?, ?, ?, ?, ?)", [
                (self.host, "hana", "nextest", store.utc_iso(HISTORY_AT.timestamp()), 30 * GIB,
                 json.dumps(["cargo", "nextest", "run", "-E",
                             "package(hana_diegetic) & test(native_rate)"]))
            ] * 66)
        for filters in (("native_rate",), ("another_test",)):
            with self.subTest(filters=filters):
                self.assertEqual(
                    step_estimator.expected_peak(HANA, "nextest", self.host, NOW, self.root,
                                       scope="filtered", package="hana_diegetic", filters=filters, first_peak_bytes=admission_configuration_fixture().program_first_peaks["cargo"]),
                    admission_records.ExpectedPeak(int(30 * GIB * step_estimator.ANON_SHARE), "buildlog", 66),
                )
        self.assertEqual(step_estimator.expected_peak(HANA, "nextest", self.host, NOW, self.root, first_peak_bytes=admission_configuration_fixture().program_first_peaks["cargo"]),
                         admission_records.ExpectedPeak(12 * GIB, "measured", 5))

    def test_exact_compile_measurements_can_exceed_the_full_suite_promise(self) -> None:
        self.samples([7 * GIB] * 5, scope="full")
        self.samples([20 * GIB], filters=("native_rate",))
        self.samples([2 * GIB], filters=("small_test",))
        self.assertEqual(self.promise(), admission_records.ExpectedPeak(20 * GIB, "measured", 1))
        self.assertEqual(self.promise(("small_test",)), admission_records.ExpectedPeak(20 * GIB, "measured", 2))

    def test_compile_fallback_can_exceed_the_full_suite_promise(self) -> None:
        self.samples([4 * GIB] * 5, scope="full")
        self.samples([8 * GIB] * 5, step="build", scope="full")
        self.assertEqual(self.promise(), admission_records.ExpectedPeak(8 * GIB, "measured", 5))

    def test_compile_estimate_uses_the_requested_test_width(self) -> None:
        for scope, width, peak, count in (("full", 16, 6 * GIB, 5),
                                           ("full", 4, 30 * GIB, 5),
                                           ("filtered", 16, 20 * GIB, 1),
                                           ("filtered", 4, 30 * GIB, 1)):
            for _ in range(count):
                write_history_rows(self.root, [{
                    "host": self.host, "repo": HANA.name, "repo_identity": HANA.key,
                    "step": "nextest", "test_scope": scope, "test_threads": width,
                    "package": "hana", "filters": ["native_rate"], "anon_peak_bytes": peak,
                    "ended_at": store.utc_iso(HISTORY_AT.timestamp()),
                }], indexed=True)
        self.assertEqual(
            step_estimator.expected_peak(HANA, "nextest", self.host, NOW, self.root, test_threads=16,
                               scope="filtered", package="hana", filters=("native_rate",), first_peak_bytes=admission_configuration_fixture().program_first_peaks["cargo"]),
            admission_records.ExpectedPeak(20 * GIB, "measured", 1),
        )


class FreshTestPromiseTests(unittest.TestCase):
    root: Path = Path()
    worktree: Path = Path()
    state: Path = Path()
    sample_id: int = 0
    host: str = "test-host"

    @override
    def setUp(self) -> None:
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch.dict(os.environ, fake_memory_readings(self.root)))
        self.worktree = self.root / "checkout"
        (self.worktree / "target").mkdir(parents=True)
        self.state = self.root / "sweep-state"
        self.state.mkdir()
        _ = cast(object, self.enterContext(patch.dict(os.environ, {tmp_sweep.STATE_ENV: str(self.state)})))
        (self.root / "admission").mkdir()
        with closing(sqlite3.connect(file_marks.index_path_in(self.root))) as db, db:
            _ = db.execute("CREATE TABLE steps(host TEXT, repo TEXT, step TEXT, started_at TEXT, "
                           + "ended_at TEXT, peak_mem_bytes INTEGER, argv TEXT, call_id TEXT, "
                           + "worktree TEXT, tree_key TEXT, status INTEGER, tests_run INTEGER, "
                           + "crates_compiled INTEGER, sweep_freed_bytes INTEGER)")
        self.sample_id = 0
        self.samples([12 * GIB] * 10, scope="full", crates=1)
        self.samples([10 * GIB] * 10, crates=1)

    def samples(self, peaks: list[int], *, package: str = "hana", scope: admission_records.TestScope = "filtered",
                filters: tuple[str, ...] = ("native_rate",), crates: int | None = 0,
                host: str = "test-host", at: datetime = FRESH_HISTORY_AT,
                status: int = 0, tests_run: int = 1, measured: bool = True) -> None:
        expression = f"package({package})"
        if scope == "filtered":
            selection = " | ".join(f"test({name})" for name in filters)
            expression += " & " + (selection if len(filters) == 1 else f"({selection})")
        with closing(sqlite3.connect(file_marks.index_path_in(self.root))) as db, db:
            for peak in peaks:
                self.sample_id += 1
                call = f"call-{self.sample_id}"
                timestamp = store.utc_iso(at.timestamp())
                _ = db.execute("INSERT INTO steps VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                               (host, "hana", "nextest", timestamp, timestamp, 20 * GIB,
                                json.dumps(["cargo", "nextest", "run", "-E", expression]), call,
                                "/another/history-worktree", "historical-key", status, tests_run, crates, 0))
                if measured:
                    write_history_rows(self.root, [{
                        "host": host, "repo": "hana", "repo_identity": HANA.key, "step": "nextest",
                        "package": package, "test_scope": scope, "filters": list(filters),
                        "ended_at": timestamp, "anon_peak_bytes": peak, "call_id": call,
                    }])

    def previous_build(self, *, key: str = "current-key", worktree: str = "", package: str = "hana",
                       scope: admission_records.TestScope = "filtered", status: int = 0, tests_run: int = 1,
                       at: datetime = LAST_TEST_BUILD_AT, finished: bool = True,
                       indexed: bool = True, recorded_build_key: bool = True) -> None:
        expression = f"package({package})" + (" & test(other_filter)" if scope == "filtered" else "")
        timestamp = store.utc_iso(at.timestamp())
        arguments = ["cargo", "nextest", "run", "-E", expression]
        if indexed:
            with closing(sqlite3.connect(file_marks.index_path_in(self.root))) as db, db:
                _ = db.execute("INSERT INTO steps VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                               (self.host, "hana", "nextest", timestamp, timestamp if finished else None, None,
                                json.dumps(arguments), "last-build", worktree or str(self.worktree),
                                key, status, tests_run, 3, 0))
        record: dict[str, object] = {
            "kind": "step", "host": self.host, "repo": "hana", "step": "nextest",
            "started_at": timestamp, "ended_at": timestamp if finished else None,
            "argv": arguments, "worktree": worktree or str(self.worktree), "tree_key": key,
            "status": status, "tests_run": tests_run, "crates_compiled": 3,
        }
        if recorded_build_key:
            record["test_build_key"] = key
        self.append_step(record, at)

    def append_step(self, record: dict[str, object], at: datetime) -> None:
        store.append_line(self.root / self.host / f"{at:%Y-%m}.jsonl", record)

    def index_current_prefix(self) -> Path:
        path = self.root / self.host / f"{NOW:%Y-%m}.jsonl"
        offset = path.stat().st_size
        with path.open("rb") as handle:
            marks = file_marks.marks(handle, offset)
        source = path.relative_to(self.root).as_posix()
        with closing(sqlite3.connect(file_marks.index_path_in(self.root))) as db, db:
            _ = db.execute("ALTER TABLE steps ADD COLUMN test_build_key TEXT")
            _ = db.execute("ALTER TABLE steps ADD COLUMN src TEXT")
            _ = db.execute("UPDATE steps SET test_build_key = tree_key, src = ? WHERE worktree = ?",
                           (source, str(self.worktree)))
            _ = db.execute("CREATE TABLE files(path TEXT PRIMARY KEY, offset INTEGER, marks TEXT)")
            _ = db.execute("INSERT INTO files VALUES (?, ?, ?)", (source, offset, marks))
        return path

    def fresh(self, *, key: str = "current-key", scope: admission_records.TestScope = "filtered",
              target_dir: str = "target", build_dir: str = "") -> bool:
        roots = (CargoOutputUnavailable("the target root is unknown")
                 if target_dir in ("", "unknown", "unset")
                 else CargoOutputRoots(self.worktree.resolve(),
                                       (self.worktree / target_dir).resolve(),
                                       (self.worktree / (build_dir or target_dir)).resolve()))
        return step_estimator.is_fresh_test(self.root, self.host, str(self.worktree), "hana", scope, key, NOW,
                                  roots)

    def promise(self, *, key: str = "current-key", scope: admission_records.TestScope = "filtered",
                filters: tuple[str, ...] = ("native_rate",)) -> admission_records.ExpectedPeak:
        return step_estimator.expected_peak(HANA, "nextest", self.host, NOW, self.root, scope=scope,
                                  package="hana", filters=filters, fresh=self.fresh(key=key, scope=scope), first_peak_bytes=admission_configuration_fixture().program_first_peaks["cargo"])

    def test_fresh_and_compile_estimates_share_the_precise_window_edge(self) -> None:
        now = NOW.replace(microsecond=123456)
        cutoff = now - timedelta(days=step_estimator.HISTORY_DAYS)
        for crates in (0, 1):
            self.samples([3 * GIB], package="edge-package", crates=crates,
                         at=cutoff + timedelta(seconds=1))
            self.samples([19 * GIB], package="edge-package", crates=crates,
                         at=cutoff + timedelta(seconds=1))
        path = self.root / "admission/anon_peaks.jsonl"
        rows = list(step_estimator.anonymous_history_rows(path))
        for row in rows:
            if row.get("package") == "edge-package":
                delta = 44 if row["anon_peak_bytes"] == 3 * GIB else -44
                row["ended_at"] = (cutoff + timedelta(microseconds=delta)).isoformat()
        _ = path.write_text("")
        write_history_rows(self.root, rows)
        for fresh in (False, True):
            with self.subTest(fresh=fresh):
                estimate = step_estimator.expected_peak(
                    HANA, "nextest", self.host, now, self.root, scope="filtered",
                    package="edge-package", filters=("native_rate",), fresh=fresh,
                    first_peak_bytes=admission_configuration_fixture().program_first_peaks["cargo"])
                self.assertEqual(estimate, admission_records.ExpectedPeak(3 * GIB, "measured", 1))


    def test_same_tree_native_rate_run_uses_zero_compile_anon_p90_joined_by_call(self) -> None:
        self.samples([number * GIB // 4 for number in range(1, 11)])
        self.samples([11 * GIB] * 10, crates=2)
        self.previous_build()
        self.assertTrue(self.fresh())
        self.assertEqual(self.promise(), admission_records.ExpectedPeak(9 * GIB // 4, "measured", 10))

    def test_unfinished_rows_do_not_change_the_fresh_test_estimate(self) -> None:
        self.samples([3 * GIB])
        assert_unfinished_history_ignored(
            self, self.root / "admission/anon_peaks.jsonl",
            lambda: step_estimator.fresh_test_peak(HANA, "nextest", self.host, NOW, self.root, None,
                                         "filtered", ("native_rate",), "hana",
                                         step_estimator.read_estimate_history(self.root, self.host, ("nextest",), NOW)))

    def test_fresh_exact_filter_set_is_sorted_and_precedes_broader_package_history(self) -> None:
        self.samples([2 * GIB], filters=("render", "native_rate"))
        self.samples([8 * GIB] * 10, filters=("other",))
        self.previous_build()
        self.assertEqual(self.promise(filters=("native_rate", "render")),
                         admission_records.ExpectedPeak(2 * GIB, "measured", 1))

    def test_fresh_unseen_filters_use_only_fresh_same_package_and_scope(self) -> None:
        self.samples([2 * GIB], filters=("render",))
        self.samples([8 * GIB] * 10, package="hana-ui")
        self.samples([9 * GIB] * 10, scope="full")
        self.previous_build()
        self.assertEqual(self.promise(), admission_records.ExpectedPeak(2 * GIB, "measured", 1))

    def test_fresh_promise_has_the_fixed_floor(self) -> None:
        self.samples([GIB // 4])
        self.previous_build()
        self.assertEqual(self.promise().bytes, step_estimator.FILTERED_FLOOR)

    def test_fresh_full_suite_uses_its_own_zero_compile_history(self) -> None:
        self.samples([3 * GIB], scope="full")
        self.samples([GIB], scope="filtered")
        self.previous_build(scope="full")
        self.assertEqual(self.promise(scope="full"), admission_records.ExpectedPeak(3 * GIB, "measured", 1))

    def test_fresh_without_zero_compile_history_keeps_compile_promise(self) -> None:
        self.previous_build()
        self.assertTrue(self.fresh())
        self.assertEqual(self.promise(), admission_records.ExpectedPeak(10 * GIB, "measured", 10))

    def test_fresh_index_peak_is_scaled_when_no_joined_anon_measurement_exists(self) -> None:
        self.samples([GIB], measured=False)
        with closing(sqlite3.connect(file_marks.index_path_in(self.root))) as db, db:
            _ = db.execute("UPDATE steps SET peak_mem_bytes = ? WHERE crates_compiled = 0", (4 * GIB,))
        self.previous_build()
        self.assertEqual(self.promise(), admission_records.ExpectedPeak(int(4 * GIB * step_estimator.ANON_SHARE), "buildlog", 1))

    def test_missing_prior_step_cannot_use_fresh_history(self) -> None:
        self.samples([2 * GIB])
        self.assertFalse(self.fresh())
        self.assertEqual(self.promise().bytes, 10 * GIB)

    def test_other_worktree_cannot_prove_this_target_is_built(self) -> None:
        self.samples([2 * GIB])
        self.previous_build(worktree=str(self.root / "other-checkout"))
        self.assertFalse(self.fresh())
        self.assertEqual(self.promise().bytes, 10 * GIB)

    def test_other_package_or_scope_cannot_prove_this_test_build_is_fresh(self) -> None:
        self.samples([2 * GIB])
        self.previous_build(package="hana-ui")
        self.previous_build(scope="full")
        self.assertFalse(self.fresh())
        self.assertEqual(self.promise().bytes, 10 * GIB)

    def test_changed_or_missing_current_tree_key_keeps_compile_promise(self) -> None:
        self.samples([2 * GIB])
        self.previous_build()
        for key in ("different-key", ""):
            with self.subTest(key=key):
                self.assertFalse(self.fresh(key=key))
                self.assertEqual(self.promise(key=key).bytes, 10 * GIB)

    def test_latest_finished_build_overrides_older_matching_tree_key(self) -> None:
        self.samples([2 * GIB])
        self.previous_build(at=NOW - timedelta(minutes=2))
        self.previous_build(key="newer-different-key")
        self.assertFalse(self.fresh())
        self.assertEqual(self.promise().bytes, 10 * GIB)

    def test_compile_failure_without_tests_cannot_prove_freshness(self) -> None:
        self.samples([2 * GIB])
        self.previous_build(status=101, tests_run=0)
        self.assertFalse(self.fresh())
        self.assertEqual(self.promise().bytes, 10 * GIB)

    def test_failed_tests_still_prove_the_test_targets_were_built(self) -> None:
        self.samples([2 * GIB])
        self.previous_build(status=100, tests_run=1)
        self.assertTrue(self.fresh())
        self.assertEqual(self.promise().bytes, 2 * GIB)

    def test_successful_empty_selection_still_proves_the_test_targets_were_built(self) -> None:
        self.samples([2 * GIB])
        self.previous_build(status=0, tests_run=0)
        self.assertTrue(self.fresh())
        self.assertEqual(self.promise().bytes, 2 * GIB)

    def test_unfinished_step_does_not_replace_the_last_finished_build(self) -> None:
        self.previous_build()
        self.previous_build(key="unfinished-other-key", at=NOW - timedelta(seconds=30), finished=False)
        self.assertTrue(self.fresh())

    def test_source_only_legacy_step_cannot_prove_the_build_inputs_are_fresh(self) -> None:
        self.samples([2 * GIB])
        self.previous_build(recorded_build_key=False)
        self.assertFalse(self.fresh())
        self.assertEqual(self.promise().bytes, 10 * GIB)

    def test_recorder_preserves_build_input_key_only_when_source_stays_unchanged(self) -> None:
        path = self.root / self.host / f"{NOW:%Y-%m}.jsonl"
        for seconds, ending_source, expected_fresh in ((30, "same-source", True), (20, "edited-source", False)):
            with self.subTest(source=ending_source), patch.dict(os.environ, {
                    "BUILDLOG_TREE_START": "same-source", "BUILDLOG_TEST_BUILD_KEY": "current-key"}), \
                    patch.object(buildlog_record, "git_directory", return_value=str(self.worktree)), \
                    patch.object(buildlog_record, "git_facts", return_value={"worktree": str(self.worktree)}), \
                    patch("scripts.buildlog.treekey.tree_key", return_value=ending_source), \
                    patch.object(buildlog_record, "rustc_version", return_value="rustc fixture"), \
                    patch.object(store, "host_name", return_value=self.host), \
                    patch.object(store, "host_file", return_value=path):
                ended = NOW.timestamp() - seconds
                buildlog_record.step(["0", str(ended - 5), str(ended), "1", "", "",
                                      "cargo", "nextest", "run", "-E", "package(hana) & test(native_rate)"])
                row = cast(dict[str, object], json.loads(path.read_text().splitlines()[-1]))
                self.assertEqual(row.get("test_build_key"), "current-key" if expected_fresh else None)
                self.assertEqual(self.fresh(), expected_fresh)

    def test_newer_unindexed_step_overrides_the_indexed_matching_build(self) -> None:
        self.samples([2 * GIB])
        self.previous_build(at=NOW - timedelta(minutes=2))
        self.assertTrue(self.fresh())
        self.previous_build(key="different-build-inputs", indexed=False)
        self.assertFalse(self.fresh())
        self.assertEqual(self.promise().bytes, 10 * GIB)

    def test_validated_index_prefix_still_reads_newer_finished_build_in_jsonl_tail(self) -> None:
        self.samples([2 * GIB])
        self.previous_build(at=NOW - timedelta(minutes=2))
        _ = self.index_current_prefix()
        self.assertTrue(self.fresh())
        self.previous_build(key="different-build-inputs", indexed=False)
        self.assertFalse(self.fresh())
        self.assertEqual(self.promise().bytes, 10 * GIB)

    def test_replaced_log_invalidates_previously_matching_index_prefix(self) -> None:
        self.previous_build()
        path = self.index_current_prefix()
        self.assertTrue(self.fresh())
        original = path.read_text()
        replaced = original.replace('"test_build_key":"current-key"',
                                    '"test_build_key":"altered-key"')
        self.assertNotEqual(replaced, original)
        self.assertEqual(len(replaced), len(original))
        _ = path.write_text(replaced)
        self.assertFalse(self.fresh())

    def test_incomplete_tail_after_validated_index_prefix_refuses_freshness(self) -> None:
        self.previous_build()
        path = self.index_current_prefix()
        self.assertTrue(self.fresh())
        with path.open("a") as log:
            _ = log.write('{"kind": "step"')
        self.assertFalse(self.fresh())

    def test_unreadable_current_history_cannot_trust_the_matching_index(self) -> None:
        self.previous_build()
        self.assertTrue(self.fresh())
        with (self.root / self.host / f"{NOW:%Y-%m}.jsonl").open("a") as log:
            _ = log.write("{incomplete record\n")
        self.assertFalse(self.fresh())

    def test_unknown_resolved_target_directory_cannot_prove_freshness(self) -> None:
        self.previous_build()
        self.assertTrue(self.fresh())
        self.assertFalse(self.fresh(target_dir=""))

    def test_sweep_of_cargo_configured_target_invalidates_the_build(self) -> None:
        configured = self.worktree / "configured-target"
        configured.mkdir()
        cargo = self.worktree / ".cargo"
        cargo.mkdir()
        _ = (cargo / "config.toml").write_text('[build]\ntarget-dir = "configured-target"\n')
        self.previous_build()
        self.assertTrue(self.fresh(target_dir=str(configured)))
        _ = (self.state / "target-deletes.json").write_text(json.dumps({
            str(configured): (NOW - timedelta(seconds=30)).timestamp(),
        }))
        self.assertFalse(self.fresh(target_dir=str(configured)))


    def test_custom_target_deletion_invalidates_its_build(self) -> None:
        custom = self.worktree / "custom-target"
        custom.mkdir()
        self.previous_build()
        self.assertTrue(self.fresh(target_dir="custom-target"))
        _ = (self.state / "target-deletes.json").write_text(json.dumps({
            str(custom): (NOW - timedelta(seconds=30)).timestamp(),
        }))
        self.assertFalse(self.fresh(target_dir="custom-target"))

    def test_corrupt_sweep_state_keeps_compile_promise(self) -> None:
        self.samples([2 * GIB])
        self.previous_build()
        _ = (self.state / "target-deletes.json").write_text("not json")
        self.assertFalse(self.fresh())
        self.assertEqual(self.promise().bytes, 10 * GIB)

    def test_freshness_reads_the_current_shared_sweep_state(self) -> None:
        self.previous_build()
        self.assertTrue(self.fresh())
        other = self.root / "other sweep state"
        other.mkdir()
        _ = (other / "target-deletes.json").write_text(json.dumps({
            str(self.worktree / "target"): (NOW - timedelta(seconds=30)).timestamp(),
        }))
        with patch.dict(os.environ, {tmp_sweep.STATE_ENV: str(other)}):
            self.assertFalse(self.fresh())
        self.assertTrue(self.fresh())
        with patch.object(tmp_sweep, "state_dir", return_value=other) as authority:
            self.assertFalse(self.fresh())
            authority.assert_called_once_with()

    def test_unknown_compile_count_and_compile_failures_are_not_fresh_history(self) -> None:
        self.samples([GIB], crates=None)
        self.samples([GIB], status=101, tests_run=0)
        self.previous_build()
        self.assertEqual(self.promise().bytes, 10 * GIB)

    def test_target_deletion_since_build_forces_compile_promise(self) -> None:
        self.samples([2 * GIB])
        self.previous_build()
        _ = (self.state / "target-deletes.json").write_text(json.dumps({
            str(self.worktree / "target"): (NOW - timedelta(seconds=30)).timestamp(),
        }))
        self.assertFalse(self.fresh())
        self.assertEqual(self.promise().bytes, 10 * GIB)

    def test_intermediate_deletion_ends_warm_promise_with_artifacts_present(self) -> None:
        build = self.root / "intermediates"
        build.mkdir()
        self.previous_build()
        self.assertTrue(self.fresh(build_dir=str(build)))
        _ = (self.state / "target-deletes.json").write_text(json.dumps({
            str(build): (NOW - timedelta(seconds=30)).timestamp(),
        }))
        self.assertFalse(self.fresh(build_dir=str(build)))
        self.assertTrue((self.worktree / "target").is_dir())

    def test_missing_intermediates_end_warm_promise_and_equal_roots_stay_warm(self) -> None:
        self.previous_build()
        self.assertFalse(self.fresh(build_dir=str(self.root / "missing-intermediates")))
        self.assertTrue(self.fresh())

    def test_deletion_before_build_or_in_other_target_does_not_invalidate_it(self) -> None:
        self.samples([2 * GIB])
        self.previous_build()
        _ = (self.state / "target-deletes.json").write_text(json.dumps({
            str(self.worktree / "target"): (NOW - timedelta(minutes=2)).timestamp(),
            str(self.root / "other-target"): NOW.timestamp(),
        }))
        self.assertTrue(self.fresh())
        self.assertEqual(self.promise().bytes, 2 * GIB)

    def test_logged_disk_sweep_since_build_forces_compile_promise(self) -> None:
        self.samples([2 * GIB])
        self.previous_build()
        with closing(sqlite3.connect(file_marks.index_path_in(self.root))) as db, db:
            _ = db.execute("INSERT INTO steps(host, worktree, step, started_at, sweep_freed_bytes) "
                           + "VALUES (?, ?, 'sweep', ?, ?)",
                           (self.host, str(self.worktree), store.utc_iso((NOW - timedelta(seconds=30)).timestamp()), GIB))
        self.append_step({"kind": "step", "host": self.host, "worktree": str(self.worktree),
                          "step": "sweep", "started_at": store.utc_iso((NOW - timedelta(seconds=30)).timestamp()),
                          "sweep_freed_bytes": GIB}, NOW)
        self.assertFalse(self.fresh())
        self.assertEqual(self.promise().bytes, 10 * GIB)

    def test_missing_target_and_expired_sweep_evidence_force_compile_promise(self) -> None:
        self.previous_build(at=NOW - timedelta(days=2))
        self.assertFalse(self.fresh())
        self.previous_build()
        (self.worktree / "target").rmdir()
        self.assertFalse(self.fresh())

    def test_admission_uses_the_resolved_target_and_build_key_passed_by_verify(self) -> None:
        configured = self.worktree / 'cargo-config-target'
        configured.mkdir()
        self.samples([2 * GIB])
        self.previous_build()
        meminfo = self.root / 'meminfo'
        _ = meminfo.write_text('MemAvailable: 67108864 kB\n')
        arguments = ['cargo', 'nextest', 'run', '-E', 'package(hana) & test(native_rate)']
        with patch.dict(os.environ, {'BUILDLOG_TEST_BUILD_KEY': 'current-key', 'BUILDLOG_TREE': 'source-only-key', 'BUILDLOG_TEST_TARGET_DIR': str(configured), 'BUILDLOG_TEST_BUILD_DIR': str(configured), 'CARGO_TARGET_DIR': str(self.worktree / 'target')}), patch.object(step_estimator, 'git_identity', return_value=(HANA, 'checkout')), patch.object(store, 'host_name', return_value=self.host), patch.object(buildlog_record, 'git_directory', return_value=str(self.worktree)), patch.object(buildlog_record, 'git_facts', return_value={'worktree': str(self.worktree)}), patch.object(admission_records, 'process_start_time', return_value=None):
            fresh = step_estimator.step_estimate(arguments, str(self.worktree), admission_records.INFER_FROM_ARGV, NOW, self.root, admission_policy_fixture(), first_peak_bytes=admission_configuration_fixture().program_first_peaks["cargo"])
            self.assertEqual(fresh.profile.peak.bytes, 2 * GIB)
            _ = (self.state / 'target-deletes.json').write_text(json.dumps({str(configured): (NOW - timedelta(seconds=30)).timestamp()}))
            swept = step_estimator.step_estimate(arguments, str(self.worktree), admission_records.INFER_FROM_ARGV, NOW, self.root, admission_policy_fixture(), first_peak_bytes=admission_configuration_fixture().program_first_peaks["cargo"])
            self.assertEqual(swept.profile.peak.bytes, 10 * GIB)


class RepositoryHistoryTests(unittest.TestCase):
    root: Path = Path()
    admission: Path = Path()
    host: str = "test-host"
    repository_seed: ClassVar[Path]

    @classmethod
    @override
    def setUpClass(cls) -> None:
        super().setUpClass()
        temporary = tempfile.TemporaryDirectory()
        cls.addClassCleanup(temporary.cleanup)
        cls.repository_seed = Path(temporary.name)
        environment = verify_test_environment()
        for arguments in (("init", "-q"), ("config", "user.email", "test@example.org"),
                          ("config", "user.name", "Test"), ("config", "commit.gpgSign", "false"),
                          ("config", "core.hooksPath", "/dev/null")):
            _ = subprocess.run(["git", "-C", str(cls.repository_seed), *arguments], env=environment,
                               check=True, capture_output=True)

    @override
    def setUp(self) -> None:
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch.dict(os.environ, {
            **verify_test_environment(), **fake_memory_readings(self.root),
        }, clear=True))
        self.admission = self.root / "admission"
        self.admission.mkdir()

    def checkout(self, folder: str, remote: str = "", content: str = "first") -> Path:
        directory = self.root / folder
        _ = shutil.copytree(self.repository_seed, directory)
        _ = (directory / "source").write_text(content)
        _ = subprocess.run(["git", "-C", str(directory), "add", "source"], check=True, capture_output=True)
        _ = subprocess.run(["git", "-C", str(directory), "commit", "-qm", "first"], check=True, capture_output=True)
        if remote:
            _ = subprocess.run(["git", "-C", str(directory), "remote", "add", "origin", remote], check=True, capture_output=True)
        return directory

    def identity(self, directory: Path) -> admission_records.RepositoryIdentity:
        repository, worktree = step_estimator.git_identity(["cargo", "nextest", "run"], str(directory))
        self.assertEqual(worktree, directory.name)
        self.assertIsInstance(repository, admission_records.RepositoryIdentity)
        assert isinstance(repository, admission_records.RepositoryIdentity)
        return repository

    def samples(self, repository: admission_records.RepositoryIdentity, gib: int, *, scope: admission_records.TestScope = "full") -> None:
        write_history_rows(self.root, ({
            "host": self.host, "repo": "repo", "step": "nextest",
            "repo_identity": repository.key, "test_scope": scope,
            "anon_peak_bytes": gib * GIB,
            "ended_at": store.utc_iso(HISTORY_AT.timestamp()),
        } for _ in range(5)), indexed=True)

    def estimate(self, repository: admission_records.Repository, scope: admission_records.TestScope = "full") -> admission_records.ExpectedPeak:
        return step_estimator.expected_peak(repository, "nextest", self.host, NOW, self.root, scope=scope, first_peak_bytes=admission_configuration_fixture().program_first_peaks["cargo"])

    def test_unrelated_repositories_named_repo_use_their_own_peaks(self) -> None:
        first = self.identity(self.checkout("one/repo", "git@example.org:nate/first.git"))
        second = self.identity(self.checkout("two/repo", "https://example.org/nate/second.git"))
        self.samples(first, 19)
        self.samples(second, 2)
        self.assertEqual(self.estimate(first), admission_records.ExpectedPeak(19 * GIB, "measured", 5))
        self.assertEqual(self.estimate(second), admission_records.ExpectedPeak(2 * GIB, "measured", 5))

    def test_repository_identity_uses_the_recorders_remote_rule(self) -> None:
        directory = self.checkout("project", "git@example.org:owner/project.git")
        with patch.object(repository, "remote_identity", return_value="https://example.org/owner/project") as normalize:
            identity = self.identity(directory)
        self.assertEqual(identity.key, "https://example.org/owner/project")
        normalize.assert_called_once_with("git@example.org:owner/project.git", str(directory))

    def test_real_remote_forms_keep_the_repository_key_and_legacy_name(self) -> None:
        for folder, remote in (("one/project", "git@Example.org:owner/project.git"),
                               ("two/project", "https://example.org/owner/project.git")):
            with self.subTest(remote=remote):
                directory = self.checkout(folder, remote)
                self.assertEqual(self.identity(directory),
                                 admission_records.RepositoryIdentity("https://example.org/owner/project", "project", "project"))

    def test_real_repository_without_origin_keeps_the_root_commit_key_and_checkout_name(self) -> None:
        directory = self.checkout("project")
        root_commit = subprocess.check_output(["git", "-C", str(directory), "rev-parse", "HEAD"], text=True).strip()
        self.assertEqual(self.identity(directory), admission_records.RepositoryIdentity("git-root:" + root_commit, "project"))

    def test_same_repository_shares_peaks_across_folders_and_remote_forms(self) -> None:
        first = self.identity(self.checkout("one/repo", "git@example.org:nate/first.git"))
        second = self.identity(self.checkout("two/different", "https://user@example.org/nate/first/"))
        self.samples(first, 2)
        self.assertEqual(self.estimate(second), admission_records.ExpectedPeak(2 * GIB, "measured", 5))

    def test_worktree_uses_main_checkout_name_for_old_anon_and_buildlog_rows(self) -> None:
        checkout = self.checkout("hana", "https://example.org/nate/hana.git")
        worktree = self.root / "hana-fix"
        _ = subprocess.run(["git", "-C", str(checkout), "worktree", "add", "-q", "--detach", str(worktree)],
                           check=True, capture_output=True)
        identity = self.identity(worktree)
        peaks = self.admission / "anon_peaks.jsonl"
        rows: list[dict[str, object]] = [{"host": self.host, "repo": "hana", "step": "nextest",
                 "anon_peak_bytes": 3 * GIB, "ended_at": store.utc_iso(HISTORY_AT.timestamp())}] * 5
        write_history_rows(self.root, rows, indexed=True)
        self.assertEqual(self.estimate(identity), admission_records.ExpectedPeak(3 * GIB, "measured", 5))
        peaks.unlink()
        with closing(sqlite3.connect(file_marks.index_path_in(self.root))) as db, db:
            _ = db.execute("CREATE TABLE IF NOT EXISTS steps(host TEXT, repo TEXT, step TEXT, started_at TEXT, peak_mem_bytes INTEGER, crates_compiled INTEGER DEFAULT 1)")
            _ = db.executemany("INSERT INTO steps(host,repo,step,started_at,peak_mem_bytes) VALUES (?, ?, ?, ?, ?)",
                               [(self.host, "hana", "nextest", store.utc_iso(HISTORY_AT.timestamp()), 4 * GIB)] * 5)
        self.assertEqual(self.estimate(identity), admission_records.ExpectedPeak(int(4 * GIB * step_estimator.ANON_SHARE), "buildlog", 5))
        scratch = self.identity(self.checkout("repo", "https://example.org/nate/hana.git"))
        self.assertEqual(self.estimate(scratch).source, "fallback")

    def test_filtered_and_full_runs_never_use_each_others_samples(self) -> None:
        identity = self.identity(self.checkout("repo", "https://example.org/nate/first"))
        self.samples(identity, 19)
        self.assertEqual(self.estimate(identity, "filtered").source, "fallback")
        self.samples(identity, 2, scope="filtered")
        self.assertEqual(self.estimate(identity, "filtered"), admission_records.ExpectedPeak(2 * GIB, "measured", 5))
        self.assertEqual(self.estimate(identity), admission_records.ExpectedPeak(19 * GIB, "measured", 5))

    def test_generic_legacy_rows_cannot_supply_an_estimate_to_a_scratch_clone(self) -> None:
        identity = self.identity(self.checkout("repo", "https://example.org/nate/first"))
        with (self.admission / "anon_peaks.jsonl").open("w") as out:
            for _ in range(7):
                _ = out.write(json.dumps({"host": self.host, "repo": "repo", "step": "nextest",
                                          "anon_peak_bytes": 19 * GIB,
                                          "ended_at": store.utc_iso(HISTORY_AT.timestamp())}) + "\n")
        self.assertEqual(self.estimate(identity).source, "fallback")

    def test_clone_uses_other_repositories_pooled_samples_without_a_basename_key(self) -> None:
        first = self.identity(self.checkout("one/repo", "https://example.org/nate/first"))
        second = self.identity(self.checkout("two/checkout", "https://example.org/nate/second"))
        self.samples(first, 3)
        self.assertEqual(self.estimate(second), admission_records.ExpectedPeak(3 * GIB, "pooled", 5))

    def test_no_origin_uses_root_commit_across_clones(self) -> None:
        original = self.checkout("original")
        clone = self.root / "copy"
        _ = subprocess.run(["git", "clone", "-q", str(original), str(clone)], check=True, capture_output=True)
        _ = subprocess.run(["git", "-C", str(clone), "remote", "remove", "origin"], check=True, capture_output=True)
        self.samples(self.identity(original), 4)
        self.assertEqual(self.estimate(self.identity(clone)), admission_records.ExpectedPeak(4 * GIB, "measured", 5))
        unrelated = self.identity(self.checkout("other", content="different"))
        self.assertEqual(self.estimate(unrelated).source, "pooled")

    def test_missing_identity_uses_only_the_fallback(self) -> None:
        self.samples(HANA, 19)
        self.assertEqual(self.estimate(admission_records.UnknownRepository()), admission_records.ExpectedPeak(12 * GIB, "fallback", 0))

    def test_test_selection_is_carried_from_cargo_arguments(self) -> None:
        full = (["cargo", "nextest", "run", "-p", "hana", "--test-threads", "16"],
                ["cargo", "test", "--manifest-path", "/test/Cargo.toml", "--", "--nocapture"])
        filtered = (["cargo", "nextest", "run", "one_test"],
                    ["cargo", "test", "run"],
                    ["cargo", "nextest", "run", "run"],
                    ["cargo", "+nightly", "nextest", "run", "-E", "test(one)"],
                    ["cargo", "nextest", "run", "--filterset=test(one)"],
                    ["cargo", "nextest", "run", "-E", "package(sample)", "--run-ignored", "only"],
                    ["cargo", "nextest", "run", "-E", "package(sample)", "--run-ignored=only"],
                    ["cargo", "test", "-p", "hana", "one_test"],
                    ["cargo", "test", "--", "--skip", "one_test"])
        for arguments in full:
            with self.subTest(arguments=arguments):
                self.assertEqual(step_estimator.test_scope(arguments), "full")
        for arguments in filtered:
            with self.subTest(arguments=arguments):
                self.assertEqual(step_estimator.test_scope(arguments), "filtered")

    def test_verify_package_and_target_runs_share_full_history_but_name_filter_does_not(self) -> None:
        identity = self.identity(self.checkout("hana", "https://example.org/nate/hana.git"))
        self.samples(identity, 9)
        self.samples(identity, 2, scope="filtered")
        cases = ((["-E", "package(hana)"], 9),
                 (["--test", "render", "-E", "package(hana)"], 9),
                 (["-E", "package(hana) & test(render)"], 2))
        for arguments, gib in cases:
            with self.subTest(arguments=arguments):
                scope = step_estimator.test_scope(["cargo", "nextest", "run", *arguments])
                self.assertEqual(self.estimate(identity, scope), admission_records.ExpectedPeak(gib * GIB, "measured", 5))

    def test_filter_expressions_and_option_values_do_not_become_test_names(self) -> None:
        for option in ("-E", "--filter-expr", "--filterset"):
            for predicate, expected in (("package(hana)", "full"), ("kind(lib)", "full"),
                                        ("package(hana) & test(render)", "filtered")):
                for arguments in ([option, predicate], [option + "=" + predicate]):
                    with self.subTest(arguments=arguments):
                        self.assertEqual(step_estimator.test_scope(["cargo", "nextest", "run", *arguments]), expected)
        for option in ("-F", "--exclude", "-P", "--run-ignored", "-Z", "--no-tests",
                       "--max-fail", "--tool-config-file", "--test-group"):
            for arguments in ([option, "value"], [option + "=value"]):
                with self.subTest(arguments=arguments):
                    argv = ["cargo", "nextest", "run", *arguments]
                    self.assertEqual(step_estimator.test_scope(argv), "full")
                    self.assertEqual(step_estimator.test_scope([*argv, "--", "render"]), "filtered")
        for arguments in (["--exact"], ["--skip", "render"], ["--", "render"], ["-Etest(render)"]):
            with self.subTest(arguments=arguments):
                self.assertEqual(step_estimator.test_scope(["cargo", "nextest", "run", *arguments]), "filtered")


class TestThreadParsingTests(unittest.TestCase):
    def test_all_integer_forms_are_recognized(self) -> None:
        cases = (
            (["cargo", "nextest", "run", "--test-threads", "16"], 16),
            (["cargo", "nextest", "run", "--test-threads=32"], 32),
            (["cargo", "nextest", "run", "-j", "12"], 12),
            (["cargo", "nextest", "run", "-j8"], 8),
        )
        for argv, expected in cases:
            with self.subTest(argv=argv):
                self.assertEqual(admission_records.test_threads(argv), expected)

    def test_absent_or_non_integer_width_is_unset(self) -> None:
        for argv in (
            ["cargo", "nextest", "run"],
            ["cargo", "nextest", "run", "--test-threads", "num-cpus"],
            ["cargo", "nextest", "run", "--test-threads=num-cpus"],
            ["cargo", "nextest", "run", "-jnum-cpus"],
        ):
            with self.subTest(argv=argv):
                self.assertIsNone(admission_records.test_threads(argv))


class LedgerTests(unittest.TestCase):
    root: Path = Path()
    sidecar: Path = Path()
    meminfo: Path = Path()
    pid: int = 0

    @override
    def setUp(self) -> None:
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.sidecar = self.root / "step.cgroup"
        self.meminfo = self.root / "meminfo"
        _ = self.meminfo.write_text("MemAvailable: 12582912 kB\n")
        self.pid = 700
        def caller_start(pid: int) -> str | None:
            return "start" if pid == self.pid else None
        _ = self.enterContext(patch.object(admission_records, "process_start_time", side_effect=caller_start))
        _ = self.enterContext(patch.object(gate, "process_table", return_value={self.pid: gate.ProcessIdentity(1, "start")}))
        _ = self.enterContext(patch.object(gate, "tree_memory", return_value=admission_records.MeasuredMemory(8 * GIB)))
        _ = self.enterContext(patch.object(step_estimator, "git_identity", return_value=(HANA, "test-worktree")))
        _ = self.enterContext(patch.object(store, "host_name", return_value="test-host"))
        _ = cast(object, self.enterContext(patch.dict(os.environ, {"BUILDLOG_DIR": str(self.root / "log")})))


    def write_meminfo(self, available: int) -> None:
        _ = self.meminfo.write_text(f"MemAvailable: {available // 1024} kB\n")


    def held_reservation(self, sidecar: str, admitted: datetime) -> None:
        """A live reservation of this process, admitted at admitted, for 12 GiB."""
        row: dict[str, object] = {"pid": self.pid, "start_time": admission_records.process_start_time(self.pid) or "",
                                 "need": 12 * GIB, "repo": "hana", "step": "clippy", "worktree": "old",
                                 "admitted_at": store.utc_iso(admitted.timestamp()), "sidecar": sidecar,
                                 "test_threads": None, "call_id": None}
        _ = (gate.admission_dir(self.root) / f"{self.pid}-held.reservation").write_text(json.dumps(row))


class MemoryQueueFixture(unittest.TestCase):
    root: Path = Path()
    meminfo: Path = Path()
    processes: dict[int, str] = {}
    readings: dict[int, admission_records.MeasuredMemory | admission_records.GoneMemory] = {}

    @override
    def setUp(self) -> None:
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.meminfo = self.root / "meminfo"
        config = self.root / "build_admission.conf"
        write_memory_config(config)
        _ = cast(object, self.enterContext(patch.dict(os.environ, {"CONF_DIR": str(config.parent)})))
        self.processes = {100: "first", 200: "second", 300: "head", 400: "warmup"}
        self.readings = {100: admission_records.MeasuredMemory(GIB, anonymous=admission_records.AnonymousRunUse(GIB)), 200: admission_records.MeasuredMemory(2 * GIB, anonymous=admission_records.AnonymousRunUse(2 * GIB))}
        _ = cast(object, self.enterContext(patch.dict(os.environ, fake_memory_readings(self.root))))
        (self.root / "sessions").mkdir()
        _ = cast(object, self.enterContext(patch.dict(os.environ, {"BUILDLOG_DIR": str(self.root), "BUILDLOG_PROC": str(self.root / "proc"), "NOTIFIER_SESSIONS_DIR": str(self.root / "sessions")})))
        _ = self.enterContext(patch.object(admission_records, "process_start_time", side_effect=self.processes.get))
        def table(_proc: Path) -> dict[int, gate.ProcessIdentity]:
            return {pid: gate.ProcessIdentity(1, start) for pid, start in self.processes.items()}
        _ = self.enterContext(patch.object(gate, "process_table", side_effect=table))
        def reading(pid: int, _start: str, _processes: dict[int, gate.ProcessIdentity],
                    _proc: Path, *, track_compilers: bool = False
                    ) -> admission_records.MeasuredMemory | admission_records.GoneMemory:
            _ = track_compilers
            # Newly admitted live processes have not allocated memory yet.
            result = self.readings.get(pid, admission_records.MeasuredMemory(0, anonymous=admission_records.AnonymousRunUse(0)))
            scope = self.root / f"fixture-anonymous-{pid}"
            if scope.is_dir() and isinstance(result, admission_records.MeasuredMemory):
                return replace(result, anonymous_source=admission_records.ScopeSource(scope, frozenset()))
            return result
        _ = self.enterContext(patch.object(gate, "tree_memory", side_effect=reading))

        from scripts.build_queue.queue_fixture import fixture_queue_read
        _ = self.enterContext(patch.object(gate, "queue_read", side_effect=lambda:
            fixture_queue_read(gate.admission_dir(self.root), gate.process_table(self.root / "proc"), NOW.timestamp())))

    def waiter(self, pid: int, since: float, folder: str, name: str, need: float = 10.9) -> Path:
        row: admission_records.Waiter = {"pid": pid, "start_time": self.processes[pid], "since": since, "need": int(need * GIB),
                            "session_id": f"session-{pid}", "session_name": name, "step": "nextest", "folder": folder}
        path = gate.admission_dir(self.root) / f"{pid}-{self.processes[pid]}.waiting"
        _ = path.write_text(json.dumps(row))
        return path

    def running(self, pid: int, need: float, age: float = 180, *, sidecar: str = "",
                peak: float | None = None, test_phase: dict[str, object] | str | None = None,
                fields: Mapping[str, object] | None = None) -> Path:
        # Each reservation setup starts a live owner, including after an ended-owner case.
        _ = self.processes.setdefault(pid, f"fixture-{pid}")
        if not sidecar:
            scope = self.root / f"fixture-anonymous-{pid}"
            scope.mkdir(exist_ok=True)
            sidecar = str(self.root / f"fixture-anonymous-{pid}.cgroup")
            _ = Path(sidecar).write_text(str(scope))
        row: dict[str, object] = {"pid": pid, "start_time": self.processes[pid], "need": int(need * GIB),
                                 "repo": "test", "step": "nextest", "worktree": "test", "sidecar": sidecar,
                                 "admitted_at": store.utc_iso(NOW.timestamp() - age),
                                 "test_threads": None, "call_id": None}
        path = gate.admission_dir(self.root) / f"{pid}.reservation"
        _ = path.write_text(json.dumps({**row, **(fields or {})}))
        if sidecar and not Path(sidecar).name.startswith("fixture-anonymous-"):
            _ = Path(sidecar).write_text(str(self.root / f"{pid}.scope"))
        if isinstance(test_phase, str):
            _ = path.with_suffix(".sample").write_text(test_phase)
        elif test_phase is not None:
            write_peak(path, int((peak or need) * GIB), NOW_EPOCH, wave_at=NOW_EPOCH - 60, phase=test_phase)
        elif peak is not None:
            write_peak(path, int(peak * GIB), NOW_EPOCH)
        return path

    def pass_for(self, pid: int, need: float, free: float, *, seconds: float = 0) -> gate.PassRow:
        swap = "\n".join(line for line in self.meminfo.read_text().splitlines() if line.startswith("Swap")) if self.meminfo.exists() else ""
        _ = self.meminfo.write_text(f"MemAvailable: {int(free * GIB) // 1024} kB\nMemTotal: {60 * GIB // 1024} kB\n{swap}\n")
        now = NOW_EPOCH + seconds
        path = gate.admission_dir(self.root) / f"{pid}-{self.processes[pid]}.waiting"
        if path.exists():
            row = gate.read_waiter(path)
            row["need"] = int(need * GIB)
            _ = path.write_text(json.dumps(row))
        else:
            _ = self.waiter(pid, now, "tree", "asking", need)
        policy = admission_records.read_memory_config().policy
        with patch.dict(os.environ, {"BUILDLOG_MEMINFO": str(self.meminfo)}):
            inputs = fixture_queue_inputs(gate.admission_dir(self.root),
                gate.process_table(self.root / "proc"), now, policy)
        inputs = replace(inputs, blockers_for=frozenset({f"{pid}-{self.processes[pid]}"}))
        result = gate.admission_pass(inputs, now, policy)
        return next(row for row in result.rows if row.owner == f"{pid}-{self.processes[pid]}")

    def head(self, need: float = 10.9) -> Path:
        row: admission_records.Waiter = {"pid": 300, "start_time": "head", "need": int(need * GIB),
                            "since": NOW.timestamp() - 2400, "session_name": "clone88ci nextest (verify pid 300)", "label": "clone88ci nextest (verify pid 300)"}
        path = gate.admission_dir(self.root) / "300-head.waiting"
        _ = path.write_text(json.dumps(row))
        return path


class TestPhaseChargeTests(MemoryQueueFixture):
    """The real reservation reader, estimator and finalizer share one private ledger."""

    phase_need: admission_records.TestPhaseNeed  # pyright: ignore[reportUninitializedInstanceVariable]

    @override
    def setUp(self) -> None:
        super().setUp()
        self.enterContext(patch.dict(os.environ, {
            **fake_memory_readings(self.root),
            "LINT_CONFIG_FILE": str(self.root / "lint.conf"), "CONF_DIR": str(Path(self.root / "build_admission.conf").parent),
        }))
        _ = write_config_fixture(self.root / "build_admission.conf", "")
        commit_config_fixture(self.root / "build_admission.conf")
        self.phase_need = admission_records.TestPhaseNeed(2 * GIB, 10, 8, 8, "same_width", margin=1.2)
        _ = self.enterContext(patch.object(store, "host_name", return_value="test-host"))
        _ = self.enterContext(patch.object(time, "time", return_value=NOW.timestamp()))

    def phase_fields(self, peak: int) -> dict[str, object]:
        return {"test_phase_peak_bytes": peak, "test_phase_started_at": NOW_EPOCH - 30,
                "repo_identity": HANA.key, "test_scope": "filtered", "package": "hana",
                "filters": ["render", "native_rate"], "test_threads": 8, "call_id": "phase-call"}

    def phase_step(self, *, peak: int = GIB * 2 // 5, recorded: bool = True) -> Path:
        fields: dict[str, object] = {
            "repo_identity": HANA.key, "test_scope": "filtered", "package": "hana",
            "filters": ["native_rate", "render"], "test_threads": 8, "worktree": "hana-Δ",
            "reservation_id": os.urandom(16).hex(),
        }
        if recorded:
            fields["test_phase_need"] = gate.test_phase_need_record(self.phase_need)
        self.readings[100] = admission_records.MeasuredMemory(GIB * 2 // 5, anonymous=admission_records.AnonymousRunUse(GIB * 2 // 5))
        return self.running(100, 11, sidecar=str(self.root / "100.cgroup"), peak=11,
                            test_phase=self.phase_fields(peak), fields=fields)

    def memory(self, path: Path, now: datetime = NOW) -> admission_records.StepMemory:
        return gate.reservation_memory(path, gate.read_reservation(path), now,
                                       gate.process_table(self.root / "proc"), self.root / "proc", policy=admission_policy_fixture())

    def phase_samples(self, peaks: list[int], *, width: int = 8,
                      changes: Mapping[str, object] | None = None) -> None:
        write_history_rows(self.root, ({
            "host": "test-host", "repo": "hana", "repo_identity": HANA.key,
            "step": "nextest", "test_scope": "filtered", "package": "hana",
            "filters": ["render", "native_rate"], "test_threads": width,
            "anon_peak_bytes": 11 * GIB, "test_phase_peak_bytes": peak,
            "ended_at": store.utc_iso(HISTORY_AT.timestamp()), **(changes or {}),
        } for peak in peaks))


    def test_test_phase_selects_its_need_and_shows_the_same_run_keep_aside(self) -> None:
        for peak in (3 * GIB, 4 * GIB):
            with self.subTest(peak=peak):
                history = replace(self.phase_need, bytes=3 * GIB)
                path = self.running(100, 12, test_phase=self.phase_fields(peak), fields={
                    "test_phase_need": gate.test_phase_need_record(history),
                    "repo_identity": HANA.key, "test_scope": "filtered", "package": "hana",
                    "filters": ["render", "native_rate"], "test_threads": 8, "call_id": "phase-call"})
                self.readings[100] = admission_records.MeasuredMemory(3 * GIB, anonymous=admission_records.AnonymousRunUse(3 * GIB))
                reading = gate.queue_read()
                room = reading.explanation.room
                assert isinstance(room, admission_records.MemoryRoom)
                hold, = room.runs
                expected = 3.6 if peak == 3 * GIB else 4.8
                self.assertAlmostEqual(hold.memory.need / GIB, expected, places=6)
                self.assertAlmostEqual(hold.bytes / GIB, expected - 3, places=6)
                self.assertEqual(hold.memory.use, admission_records.AnonymousRunUse(3 * GIB))
                self.assertNotEqual(hold.bytes, 9 * GIB)
                running, = reading.explanation.running
                self.assertEqual(running.promise, hold.memory.need)
                assert isinstance(running.step.measured, admission_records.MeasuredMemory)
                self.assertIsInstance(running.step.measured.peak_history, admission_records.TestPhaseStarted)
                self.assertEqual(gate.read_reservation(path)["need"], 12 * GIB)

    def test_test_peak_grows_past_the_frozen_baseline_with_the_frozen_margin(self) -> None:
        path = self.phase_step(peak=GIB)
        first = gate.queue_read()
        room = first.explanation.room
        assert isinstance(room, admission_records.MemoryRoom)
        hold, = room.runs
        self.assertEqual(hold.memory.need, math.ceil(2 * GIB * 1.2))
        _ = write_config_fixture(self.root / "build_admission.conf", "test_phase_margin=1.8")
        self.phase_samples([9 * GIB])
        write_peak(path, 12 * GIB, NOW_EPOCH, wave_at=NOW_EPOCH - 60, phase=self.phase_fields(5 * GIB))
        later = gate.queue_read()
        room = later.explanation.room
        assert isinstance(room, admission_records.MemoryRoom)
        hold, = room.runs
        self.assertEqual(hold.memory.need, math.ceil(5 * GIB * 1.2))
        running, = later.explanation.running
        assert isinstance(running.step.measured, admission_records.MeasuredMemory)
        phase = running.step.measured.peak_history
        assert isinstance(phase, admission_records.TestPhaseStarted)
        self.assertEqual(phase.need, self.phase_need)
        self.assertEqual(phase.peak_so_far, 5 * GIB)

    def test_full_step_need_remains_before_tests_or_without_history_or_an_observed_window(self) -> None:
        for missing in ("before tests", "stored need", "window"):
            with self.subTest(missing=missing):
                fields: dict[str, object] = {
                    "repo_identity": HANA.key, "test_scope": "filtered", "package": "hana",
                    "filters": ["render", "native_rate"], "test_threads": 8, "call_id": "phase-call"}
                if missing != "stored need":
                    fields["test_phase_need"] = gate.test_phase_need_record(replace(self.phase_need, bytes=3 * GIB))
                phase = self.phase_fields(3 * GIB) if missing != "before tests" else None
                path = self.running(100, 12, test_phase=phase, fields=fields)
                if missing in ("window", "before tests"):
                    path.with_suffix(".sample").unlink(missing_ok=True)
                self.readings[100] = admission_records.MeasuredMemory(3 * GIB, anonymous=admission_records.AnonymousRunUse(3 * GIB))
                reading = gate.queue_read()
                room = reading.explanation.room
                assert isinstance(room, admission_records.MemoryRoom)
                hold, = room.runs
                self.assertEqual(hold.memory.need, 12 * GIB)
                self.assertEqual(hold.bytes, 9 * GIB)
                self.assertEqual(reading.explanation.running[0].promise, 12 * GIB)

    def test_test_phase_uses_the_reservation_sample(self) -> None:
        path = self.phase_step()
        self.assertEqual(sampled_peak(path).phase, test_phase.ObservedTestPhase(GIB, NOW_EPOCH - 30))

    def test_same_width_p90_precedes_other_widths_and_sorts_filters(self) -> None:
        path = self.phase_step()
        self.phase_samples([number * GIB for number in range(1, 11)])
        self.phase_samples([20 * GIB], width=16)
        self.phase_samples([15 * GIB], width=4)
        self.assertEqual(gate.test_phase_need_from_rows(step_estimator.anonymous_history_rows(self.root / "admission/anon_peaks.jsonl"), gate.read_reservation(path), "test-host", NOW, 1.2),
                         admission_records.TestPhaseNeed(9 * GIB, 10, 8, 8, "same_width", margin=1.2))

    def test_nearest_wider_history_is_not_scaled_down(self) -> None:
        path = self.phase_step()
        self.phase_samples([3 * GIB, 4 * GIB], width=12)
        self.phase_samples([19 * GIB], width=16)
        self.phase_samples([GIB], width=4)
        self.assertEqual(gate.test_phase_need_from_rows(step_estimator.anonymous_history_rows(self.root / "admission/anon_peaks.jsonl"), gate.read_reservation(path), "test-host", NOW, 1.2),
                         admission_records.TestPhaseNeed(4 * GIB, 2, 8, 12, "wider_unscaled", margin=1.2))

    def test_widest_narrower_history_scales_up_and_rounds_up(self) -> None:
        path = self.phase_step()
        self.phase_samples([GIB + 1], width=3)
        self.phase_samples([10 * GIB], width=2)
        self.assertEqual(gate.test_phase_need_from_rows(step_estimator.anonymous_history_rows(self.root / "admission/anon_peaks.jsonl"), gate.read_reservation(path), "test-host", NOW, 1.2),
                         admission_records.TestPhaseNeed(((GIB + 1) * 8 + 2) // 3, 1, 8, 3, "scaled_up", margin=1.2))

    def test_test_phase_need_uses_the_filtered_floor(self) -> None:
        path = self.phase_step()
        self.phase_samples([GIB // 10])
        self.assertEqual(gate.test_phase_need_from_rows(step_estimator.anonymous_history_rows(self.root / "admission/anon_peaks.jsonl"), gate.read_reservation(path), "test-host", NOW, 1.2),
                         admission_records.TestPhaseNeed(GIB, 1, 8, 8, "same_width", margin=1.2))

    def test_test_phase_history_never_widens_the_family_or_time_window(self) -> None:
        path = self.phase_step()
        for changes in ({"filters": ["other"]}, {"package": "other"}, {"repo_identity": "other"},
                        {"host": "other"}, {"step": "build"}, {"test_scope": "full"},
                        {"ended_at": store.utc_iso((NOW - timedelta(days=step_estimator.HISTORY_DAYS, seconds=1)).timestamp())},
                        {"ended_at": store.utc_iso((NOW + timedelta(seconds=1)).timestamp())},
                        {"test_phase_peak_bytes": 0}, {"test_phase_peak_bytes": True},
                        {"test_phase_peak_bytes": "large"}):
            with self.subTest(changes=changes):
                self.phase_samples([10 * GIB], changes=changes)
        row = gate.read_reservation(path)
        self.assertEqual(gate.test_phase_need_from_rows(step_estimator.anonymous_history_rows(self.root / "admission/anon_peaks.jsonl"), row, "test-host", NOW, 1.2), gate.NoTestPhaseNeed("no_history"))
        row["test_threads"] = admission_records.UnspecifiedTestWidth()
        self.assertEqual(gate.test_phase_need_from_rows(step_estimator.anonymous_history_rows(self.root / "admission/anon_peaks.jsonl"), row, "test-host", NOW, 1.2), gate.NoTestPhaseNeed("no_width"))

    def test_test_phase_reader_uses_the_shared_whole_row_boundary(self) -> None:
        path = self.phase_step()
        self.phase_samples([2 * GIB])
        need = assert_history_decoded_once(
            self, self.root / "admission/anon_peaks.jsonl",
            lambda: gate.test_phase_need_from_rows(
                step_estimator.anonymous_history_rows(self.root / "admission/anon_peaks.jsonl"),
                gate.read_reservation(path), "test-host", NOW, 1.2))
        self.assertEqual(need, admission_records.TestPhaseNeed(2 * GIB, 1, 8, 8, "same_width", margin=1.2))
        assert_unfinished_history_ignored(self, self.root / "admission/anon_peaks.jsonl",
            lambda: gate.test_phase_need_from_rows(step_estimator.anonymous_history_rows(self.root / "admission/anon_peaks.jsonl"), gate.read_reservation(path), "test-host", NOW, 1.2))


    def test_estimate_codecs_keep_their_domains_and_missing_states(self) -> None:
        bases: tuple[admission_records.NeedBasis | admission_records.BasisNotRecorded, ...] = (
            "measured", "buildlog", "pooled", "fallback", admission_records.BasisNotRecorded(),
            admission_records.ShapeRankedPeak(10, 10, admission_records.FailedPeakFloor(4 * GIB, HISTORY_AT.isoformat()),
                          admission_records.LegacyDevMultiplierHeadroom(), admission_records.CappedAtBudget(25 * GIB, admission_records.CapNotRecorded())),
            admission_records.ShapeRankedPeak(20, 50),
            admission_records.ShapeLargest(2, factor=admission_records.ReleaseHeadroom(admission_records.read_memory_config(report=False).release_headroom)), admission_records.ShapeFallback())
        for basis in bases:
            with self.subTest(basis=basis):
                encoded = gate.need_basis_record(basis)
                self.assertEqual(gate.read_need_basis(encoded), basis)
                self.assertEqual(gate.read_test_phase_need(encoded), gate.NoTestPhaseNeed("not_recorded"))
        legacy_shape = gate.need_basis_record(admission_records.ShapeRankedPeak(14, 50))
        legacy_shape["kind"] = "shape_p90"
        del legacy_shape["share_percent"]
        with patch.object(progress, "peak_share_percent", side_effect=AssertionError("legacy shape read current share")):
            self.assertEqual(gate.read_need_basis(legacy_shape), admission_records.ShapeRankedPeak(14, 10))
        for need in (self.phase_need, replace(self.phase_need, margin=1.75), gate.NoTestPhaseNeed("no_width"),
                     gate.NoTestPhaseNeed("no_history"), gate.NoTestPhaseNeed("not_recorded")):
            with self.subTest(need=need):
                encoded = gate.test_phase_need_record(need)
                self.assertEqual(gate.read_test_phase_need(encoded), need)
                self.assertEqual(gate.read_need_basis(encoded), admission_records.BasisNotRecorded())
        legacy = gate.test_phase_need_record(replace(self.phase_need, margin=1.75))
        del legacy["margin"]
        with patch.object(admission_records, "read_memory_config", side_effect=AssertionError("legacy record read current margin")):
            self.assertEqual(gate.read_test_phase_need(legacy), gate.NoTestPhaseNeed("not_recorded"))
        row = gate.read_reservation(self.phase_step(recorded=False))
        self.assertEqual(gate.read_test_phase_need(row.get("test_phase_need")), gate.NoTestPhaseNeed("not_recorded"))
        self.assertEqual(gate.read_need_basis(row.get("need_basis")), admission_records.BasisNotRecorded())


    def test_saved_test_margin_requires_a_finite_float_of_at_least_one(self) -> None:
        for margin in (1, "1.2", True, float("nan"), float("inf"), 0.9):
            with self.subTest(margin=margin):
                record = {**gate.test_phase_need_record(self.phase_need), "margin": margin}
                self.assertEqual(gate.read_test_phase_need(record), gate.NoTestPhaseNeed("not_recorded"))


    def test_shared_charge_check_rejects_invalid_fields(self) -> None:
        from scripts.lib import test_phase

        evidence: dict[str, object] = {
            "bytes": 8192, "selected_at": 123, "reservation_id": "own",
            "need": gate.test_phase_need_record(self.phase_need),
        }
        self.assertEqual(test_phase.parse_test_phase_charge_use(evidence), evidence)
        self.assertIsInstance(test_phase.parse_test_phase_charge_use(evidence)["selected_at"], float)
        changes: tuple[dict[str, object], ...] = (
            {"bytes": "broken"}, {"bytes": True}, {"bytes": 0},
            {"selected_at": True}, {"selected_at": "123"}, {"selected_at": float("nan")},
            {"selected_at": float("inf")}, {"selected_at": -float("inf")}, {"selected_at": 10 ** 400},
            {"reservation_id": None}, {"need": []},
        )
        for change in changes:
            with self.subTest(change=change), self.assertRaises(ValueError):
                _ = test_phase.parse_test_phase_charge_use({**evidence, **change})

    def test_saved_charge_keeps_admission_need_validation(self) -> None:
        from scripts.lib import test_phase

        with tempfile.TemporaryDirectory() as temporary:
            path = Path(temporary) / "reservation.json"
            evidence: dict[str, object] = {
                "bytes": 8192, "selected_at": 123, "reservation_id": "own", "need": {},
            }
            _ = test_phase.parse_test_phase_charge_use(evidence)
            _ = path.with_suffix(".test-phase-charge.json").write_text(json.dumps(evidence))
            self.assertIsInstance(gate.read_test_phase_charge_use(path, "own"), test_phase.NoTestPhaseChargeUse)
            evidence["need"] = gate.test_phase_need_record(self.phase_need)
            _ = path.with_suffix(".test-phase-charge.json").write_text(json.dumps(evidence))
            self.assertEqual(gate.read_test_phase_charge_use(path, "own"), evidence)
            self.assertIsInstance(gate.read_test_phase_charge_use(path, "other"), test_phase.NoTestPhaseChargeUse)

    def charge_evidence(self, row: Mapping[str, object]) -> dict[str, object]:
        evidence = row.get("test_phase_charge_use")
        if not isinstance(evidence, dict):
            self.fail("a selected test-phase charge must carry its decision evidence")
        return cast(dict[str, object], evidence)


class QueueLifetimeReaderTests(unittest.TestCase):
    def test_overlapping_gates_keep_sampled_unsampled_and_cancelled_lifetimes(self) -> None:
        with AdmissionFixture() as fixture:
            first = fixture.request(step="gate", need=2 * GIB, since=fixture.clock.now() - 10)
            first = replace(first, sidecar=str(fixture.scope(first.owner)))
            first_grant = only_admitted(fixture.server.handle_request(first))
            write_peak(Path(first_grant.max_path), GIB, fixture.clock.now())
            fixture.clock.advance(5)
            second = fixture.request(step="gate", need=3 * GIB, since=fixture.clock.now() - 3)
            second_grant = only_admitted(fixture.server.handle_request(second))
            fixture.free(0)
            cancelled = fixture.request(step="gate")
            peer = fixture.connect(cancelled)
            self.assertIsInstance(peer.replies()[0], wire.Wait)
            fixture.clock.advance(4)
            peer.close()
            fixture.server.run_once(0)
            fixture.clock.advance(1)
            _ = fixture.server.handle_request(wire.ReleaseRequest("first-end", first_grant.reservation, 0))
            first_end = fixture.clock.now()
            fixture.clock.advance(1)
            _ = fixture.server.handle_request(wire.ReleaseRequest("second-end", second_grant.reservation, 1))
            lifetimes = {step.pid: step for step in gate.read_queue_lifetimes(fixture.state_dir)}
            self.assertEqual(set(lifetimes), {first.owner.pid, second.owner.pid, cancelled.owner.pid})
            sampled, unsampled, left = (lifetimes[request.owner.pid] for request in (first, second, cancelled))
            self.assertEqual((sampled.start_time, sampled.since, sampled.step),
                             (first.owner.start_time, first.since, "gate"))
            self.assertEqual((sampled.memory_wait_s, unsampled.memory_wait_s), (10, 3))
            self.assertEqual(len(sampled.intervals), 1)
            self.assertEqual(len(unsampled.intervals), 1)
            self.assertLess(unsampled.intervals[0].admitted_at, first_end)
            self.assertEqual(sampled.intervals[0].reservation_id, first_grant.reservation)
            self.assertEqual(sampled.intervals[0].need, 2 * GIB)
            self.assertIsInstance(sampled.end, gate.ReservationEnded)
            assert isinstance(sampled.end, gate.ReservationEnded)
            self.assertEqual(sampled.end.peak, gate.PeakSampled(GIB))
            self.assertIsInstance(sampled.end.end_kind, gate.StepEnd)
            self.assertEqual(sampled.end.ended_at, first_end)
            self.assertIsInstance(unsampled.end, gate.ReservationEnded)
            assert isinstance(unsampled.end, gate.ReservationEnded)
            self.assertIsInstance(unsampled.end.peak, gate.NoPositiveSample)
            self.assertEqual(unsampled.end.outcome, "failed")
            self.assertIsInstance(left.end, gate.LeftQueue)
            assert isinstance(left.end, gate.LeftQueue)
            self.assertEqual(left.end.reason, "cancelled")
            self.assertFalse(left.intervals)
            self.assertEqual(len(fixture.history()), 1)

    def test_token_return_joins_intervals_without_completing_the_step(self) -> None:
        with AdmissionFixture() as fixture:
            request = fixture.request(since=fixture.clock.now() - 5)
            first = only_admitted(fixture.server.handle_request(request))
            fixture.clock.advance(10)
            _ = fixture.server.handle_request(wire.TokenWaitRequest("token-return", first.reservation))
            open_step, = gate.read_queue_lifetimes(fixture.state_dir)
            self.assertIsInstance(open_step.end, gate.StepStillOpen)
            interval_end = open_step.intervals[0].end
            assert isinstance(interval_end, gate.ReservationEnded)
            self.assertIsInstance(interval_end.end_kind, gate.TokenReturn)
            fixture.clock.advance(20)
            fixture.free(0)
            fixture.hold_starts()
            returned = replace(request, episode="after-token", token_back_at=fixture.clock.now())
            self.assertIsInstance(fixture.server.handle_request(returned)[0], wire.Wait)
            fixture.clock.advance(7)
            fixture.free(60 * GIB)
            _ = fixture.server.run_pass()
            second = only_admitted([fixture.server.ledger[returned.episode].reply])
            fixture.clock.advance(2)
            _ = fixture.server.handle_request(wire.ReleaseRequest("finished", second.reservation, 0))
            step, = gate.read_queue_lifetimes(fixture.state_dir)
            self.assertEqual((step.pid, step.start_time, step.since),
                             (request.owner.pid, request.owner.start_time, request.since))
            self.assertEqual([interval.reservation_id for interval in step.intervals],
                             [first.reservation, second.reservation])
            self.assertEqual(len(step.token_gaps), 1)
            gap = step.token_gaps[0]
            self.assertEqual(gap.token_back_at - gap.token_left_at, 20)
            self.assertEqual(step.memory_wait_s, 12)
            self.assertIsInstance(step.end, gate.ReservationEnded)
            assert isinstance(step.end, gate.ReservationEnded)
            self.assertIsInstance(step.end.end_kind, gate.StepEnd)
            self.assertEqual(step.end, step.intervals[-1].end)

    def test_source_counts_separate_admissions_logical_waits_and_missing_evidence(self) -> None:
        with AdmissionFixture() as fixture:
            request = fixture.request(since=fixture.clock.now() - 5)
            assert isinstance(request.profile, admission_records.StepProfile)
            first = only_admitted(fixture.server.handle_request(request))
            fixture.clock.advance(10)
            _ = fixture.server.handle_request(wire.TokenWaitRequest("token-return", first.reservation))
            expected = gate.QueueSourceCounts(
                admissions={"measured": 1}, memory_waits=(5,), incomplete_memory_waits=0,
                unsampled_intervals=1, open_intervals=0, completed_steps=0)
            self.assertEqual(gate.count_queue_sources(gate.read_queue_lifetimes(fixture.state_dir)), expected)

            fixture.clock.advance(20)
            fixture.free(0)
            fixture.hold_starts()
            returned = replace(request, episode="after-token", token_back_at=fixture.clock.now(),
                sidecar=str(fixture.scope(request.owner)),
                profile=replace(request.profile, peak=admission_records.ExpectedPeak(request.profile.peak.bytes, "buildlog", 5)))
            self.assertIsInstance(fixture.server.handle_request(returned)[0], wire.Wait)
            fixture.clock.advance(7)
            fixture.free(60 * GIB)
            _ = fixture.server.run_pass()
            second = only_admitted([fixture.server.ledger[returned.episode].reply])
            expected = replace(expected, admissions={"measured": 1, "buildlog": 1},
                memory_waits=(12,), open_intervals=1)
            self.assertEqual(gate.count_queue_sources(gate.read_queue_lifetimes(fixture.state_dir)), expected)

            write_peak(Path(second.max_path), GIB, fixture.clock.now())
            fixture.clock.advance(2)
            _ = fixture.server.handle_request(wire.ReleaseRequest("finished", second.reservation, 0))
            expected = replace(expected, open_intervals=0, completed_steps=1)
            self.assertEqual(gate.count_queue_sources(gate.read_queue_lifetimes(fixture.state_dir)), expected)

            path = fixture.state_dir / "queue_times.jsonl"
            events = [event for event in step_estimator.anonymous_history_rows(path) if event.get("kind") != "token_gap"]
            _ = path.write_text("".join(json.dumps(event) + "\n" for event in events))
            expected = replace(expected, memory_waits=(), incomplete_memory_waits=1)
            self.assertEqual(gate.count_queue_sources(gate.read_queue_lifetimes(fixture.state_dir)), expected)

    def test_cancellation_and_owner_exit_during_token_wait_leave_no_completed_step(self) -> None:
        for reason in ("cancelled", "owner_gone"):
            with self.subTest(reason=reason), AdmissionFixture() as fixture:
                request = fixture.request()
                grant = only_admitted(fixture.server.handle_request(request))
                fixture.clock.advance(2)
                _ = fixture.server.handle_request(wire.TokenWaitRequest("token-return", grant.reservation))
                fixture.clock.advance(3)
                if reason == "cancelled":
                    reconnect = replace(request, episode="token-wait-reconnect")
                    peer = fixture.connect(reconnect)
                    reply = peer.replies()[0]
                    assert isinstance(reply, wire.Wait)
                    self.assertIsInstance(reply.reason, admission_records.TokenWaitingWaiter)
                    peer.close()
                    fixture.server.run_once(0)
                else:
                    fixture.end_owner(request.owner)
                step, = gate.read_queue_lifetimes(fixture.state_dir)
                self.assertIsInstance(step.end, gate.LeftQueue)
                assert isinstance(step.end, gate.LeftQueue)
                self.assertEqual((step.end.reason, step.end.ended_at), (reason, fixture.clock.now()))
                self.assertEqual(len(step.intervals), 1)
                interval_end = step.intervals[0].end
                assert isinstance(interval_end, gate.ReservationEnded)
                self.assertIsInstance(interval_end.end_kind, gate.TokenReturn)
                self.assertFalse(fixture.history())


class QueuePriorityAndTokenWaitTests(MemoryQueueFixture):
    """Private identities and clocks for queue priority and token waits."""

    clock: float = 0.0
    labels: dict[str, UnitLabels] = {}

    @override
    def setUp(self) -> None:
        super().setUp()
        self.clock = NOW.timestamp()
        self.labels = {}
        self.enterContext(patch.dict(os.environ, {
            **fake_memory_readings(self.root), "BUILDLOG_MEMINFO": str(self.meminfo),
            "USER_ZONE": "America/New_York",
            "CLAUDE_CODE_SESSION_ID": "showrunner-id", "CODEX_THREAD_ID": "",
        }))
        _ = self.enterContext(patch.object(time, "time", side_effect=lambda: self.clock))
        _ = self.enterContext(patch.object(gate, "priority_labels", return_value=self.labels))
        _ = self.meminfo.write_text(f"MemAvailable: {60 * GIB // 1024} kB\nMemTotal: {60 * GIB // 1024} kB\n")
        self.readings.update({300: admission_records.MeasuredMemory(0), 400: admission_records.MeasuredMemory(0)})


    def label(self, pid: int, unit: str) -> None:
        self.labels[f"session-{pid}"] = UnitLabels(f"worker-{pid}", "builds", unit)


    def gaps(self) -> list[dict[str, object]]:
        path = self.root / "admission/queue_times.jsonl"
        return [cast(dict[str, object], json.loads(line)) for line in path.read_text().splitlines()] if path.exists() else []

    def test_priority_list_stays_live_and_clear_restores_order_without_resetting_clocks(self) -> None:
        from scripts.build_queue import admission_protocol as wire
        self.label(300, "first")
        self.label(400, "second")
        with AdmissionFixture(root=self.root) as admission:
            admission.clock.epoch = self.clock
            admission.free(0)
            admission.hold_starts()
            for pid, age in ((300, 900), (400, 600)):
                request = admission.request(owner=admission.fixture_owner(pid, self.processes[pid]),
                    need=12 * GIB, since=self.clock - age)
                _ = admission.server.handle_request(request)
            before = {key: wire.encode_record(admission_records.stored_waiter(value.row))
                for key, value in admission.server.waiters.items()}
            for unit, expected in (("first", [300, 400]), ("second", [300, 400])):
                replies = admission.completed_queue_change(wire.PrioritySetRequest(unit, unit, "user's work", "showrunner-id"))
                self.assertEqual(replies, [wire.Ok()])
                reading, = admission.server.handle_request(wire.ViewRequest())
                assert isinstance(reading, wire.ViewReply)
                self.assertEqual([step.pid for step in reading.reading.view.waiting], expected)
            admission.clock.advance(30 * 86400)
            _ = admission.server.run_pass()
            reading, = admission.server.handle_request(wire.ViewRequest())
            assert isinstance(reading, wire.ViewReply)
            self.assertEqual([step.pid for step in reading.reading.view.waiting], [300, 400])
            saved = admission.server.priority
            assert not isinstance(saved, admission_records.NoQueuePriority)
            self.assertNotIn("until", wire.encode_record(saved))
            self.assertEqual([entry["unit"] for entry in saved.entries], ["first", "second"])
            self.assertEqual(admission.server.handle_request(wire.PriorityClearRequest("clear", "showrunner-id")), [wire.Ok()])
            reading, = admission.server.handle_request(wire.ViewRequest())
            assert isinstance(reading, wire.ViewReply)
            self.assertEqual([step.pid for step in reading.reading.view.waiting], [300, 400])
            self.assertEqual({key: wire.encode_record(admission_records.stored_waiter(value.row))
                for key, value in admission.server.waiters.items()}, before)
            events = [row for row in buildlog_rows(admission.state_dir.parent) if row.get("kind") == "queue_priority"]
            self.assertCountEqual([(row["action"], row["unit"]) for row in events],
                [("set", "first"), ("set", "second"), ("clear", "first, second")])
            self.assertTrue(all("until" not in row for row in events))


    def test_token_gap_retry_reads_only_the_recent_queue_time_tail(self) -> None:
        directory = gate.admission_dir(self.root)
        path = directory / "queue_times.jsonl"
        old = json.dumps({"kind": "admitted", "at": self.clock - 100, "padding": "x" * 4096}) + "\n"
        _ = path.write_text(old * 256)
        gap: dict[str, object] = {"kind": "token_gap", "pid": 300, "start_time": "300",
            "token_left_at": self.clock - 1, "token_back_at": self.clock}
        loads = json.loads
        decoded_bytes = 0
        def counted(value: str | bytes | bytearray) -> object:
            nonlocal decoded_bytes
            decoded_bytes += len(value)
            return cast(object, loads(value))
        with patch.object(json, "loads", side_effect=counted):
            gate.append_queue_time(directory, gap, self.clock)
            gate.append_queue_time(directory, gap, self.clock + 1)
            gate.append_queue_time(directory, {"kind": "admitted", "pid": 400}, self.clock + 2)
        self.assertLess(decoded_bytes, 256 * 1024, "each poll must avoid decoding the old queue-time prefix")
        rows = self.gaps()
        self.assertEqual(len(rows), 258)
        self.assertEqual(sum(row.get("kind") == "token_gap" for row in rows), 1)
        self.assertEqual([row["at"] for row in rows[-2:]], [self.clock, self.clock + 2])


    def test_lifecycle_retry_stops_the_duplicate_scan_at_an_older_row(self) -> None:
        directory = gate.admission_dir(self.root)
        path = directory / "queue_times.jsonl"
        old = json.dumps({"kind": "admitted", "at": self.clock - 100, "padding": "x" * 4096}) + "\n"
        _ = path.write_text(old * 256)
        event: dict[str, object] = {"kind": "left", "event_id": "left:cancelled-step",
                                  "ended_at": self.clock - 1, "reason": "cancelled"}
        loads = json.loads
        decoded_bytes = 0

        def counted(value: str | bytes | bytearray) -> object:
            nonlocal decoded_bytes
            decoded_bytes += len(value)
            return cast(object, loads(value))

        with patch.object(json, "loads", side_effect=counted):
            gate.append_queue_time(directory, event, self.clock)
            gate.append_queue_time(directory, event, self.clock + 1)
        self.assertLess(decoded_bytes, 64 * 1024, "a lifecycle retry must not decode the older prefix")
        rows = self.gaps()
        self.assertEqual(len(rows), 257)
        self.assertEqual(sum(row.get("event_id") == event["event_id"] for row in rows), 1)

    def test_recent_queue_events_trim_the_oldest_rows_to_the_byte_limit(self) -> None:
        directory = gate.admission_dir(self.root)
        path = directory / "queue_times.jsonl"
        rows = [{"kind": "admitted", "at": self.clock - 36 + index,
                 "sequence": index, "padding": "x" * (256 * 1024)} for index in range(36)]
        _ = path.write_text("".join(json.dumps(row) + "\n" for row in rows))
        self.assertGreater(path.stat().st_size, 8 * 1024 * 1024)
        gate.append_queue_time(directory, {"kind": "left", "sequence": 36}, self.clock)
        kept = self.gaps()
        self.assertLess(path.stat().st_size, 6 * 1024 * 1024)
        self.assertGreater(len(kept), 1)
        self.assertLess(len(kept), len(rows))
        self.assertEqual([row["sequence"] for row in kept], list(range(37 - len(kept), 37)))
        self.assertTrue(all(cast(float, row["at"]) >= self.clock - 14 * 86400 for row in kept))

    def test_queue_time_append_stamps_all_kinds_and_trims_old_rows_in_order(self) -> None:
        directory = gate.admission_dir(self.root)
        path = directory / "queue_times.jsonl"
        old = self.clock - 14 * 86400 - 1
        _ = path.write_text(json.dumps({"kind": "token_gap", "at": old, "padding": "x" * (8 * 1024 * 1024)}) + "\n" +
                        json.dumps({"kind": "admitted", "at": self.clock - 1}) + "\n")
        for offset, kind in enumerate(("token_gap", "admitted", "left_queue")):
            gate.append_queue_time(directory, {"kind": kind, "at": -1, "pid": 300}, self.clock + offset)
        rows = self.gaps()
        self.assertEqual([row["at"] for row in rows], [self.clock - 1, self.clock, self.clock + 1, self.clock + 2])
        self.assertEqual([row["kind"] for row in rows], ["admitted", "token_gap", "admitted", "left_queue"])
        self.assertLess(path.stat().st_size, 8 * 1024 * 1024)


class ServicePriorityRepairTests(unittest.TestCase):
    """Keep Phase 42 rules at the service's durable state boundary."""

    labels: dict[str, UnitLabels] = {}

    @override
    def setUp(self) -> None:
        from scripts.message import roster
        self.labels = {"director-unit": UnitLabels("director", unit="chosen")}
        _ = self.enterContext(patch.object(roster, "roster", return_value=roster.Roster([], [])))
        _ = self.enterContext(patch.object(roster, "unit_labels", return_value=self.labels))
        _ = self.enterContext(patch.object(roster, "unit_labels_for", return_value=self.labels))

    def test_unknown_priority_unit_preserves_the_priority_and_log(self) -> None:
        with AdmissionFixture() as fixture:
            self.assertEqual(fixture.completed_queue_change(wire.PrioritySetRequest(
                "initial", "chosen", "saved reason", "director")), [wire.Ok()])
            priority = fixture.server.priority
            assert not isinstance(priority, admission_records.NoQueuePriority)
            before = priority
            logged = buildlog_rows(fixture.state_dir.parent)
            for unit in ("not-a-roster-unit", UnitLabels("").unit):
                self.assertEqual(fixture.completed_queue_change(wire.PrioritySetRequest(
                    "bad-" + unit, unit, "new reason", "director")), [wire.Refused(
                        f"unknown unit {unit}; the queue priority did not change")])
                self.assertEqual(fixture.server.priority, before)
                self.assertEqual(buildlog_rows(fixture.state_dir.parent), logged)

    def test_unassigned_waiter_never_gets_placeholder_priority(self) -> None:
        with AdmissionFixture() as fixture:
            fixture.free(0)
            request = fixture.request()
            self.labels[request.identity.session_id] = UnitLabels("unassigned")
            _ = fixture.server.handle_request(request)
            fixture.server.priority = admission_records.QueuePriority(({'unit': UnitLabels("").unit, 'why': "old wire value", 'set_at': fixture.clock.now(), 'set_by': "director"},), admission_records.SettledPriority())
            view, = fixture.server.handle_request(wire.ViewRequest())
            assert isinstance(view, wire.ViewReply)
            self.assertEqual(admission_records.waiter_priority(view.reading.ordered[0][1]), admission_records.NormalOrder())
            self.assertNotIn("priority_rank", admission_records.stored_waiter(view.reading.ordered[0][1]))

    def test_priority_cleanup_uses_the_saved_log_end_and_records_a_stopped_set_once(self) -> None:
        with AdmissionFixture() as fixture:
            path = store.host_file(store.host_name(), fixture.clock.now())
            path.parent.mkdir(parents=True, exist_ok=True)
            prefix = b"this old prefix is not JSON\n"
            _ = path.write_bytes(prefix)
            request = wire.PrioritySetRequest("stopped-set", "chosen", "saved reason", "director")
            with patch.object(buildlog_record, "queue_priority", side_effect=KeyboardInterrupt):
                with self.assertRaises(KeyboardInterrupt):
                    _ = fixture.completed_queue_change(request)
            priority = fixture.server.priority
            assert not isinstance(priority, admission_records.NoQueuePriority)
            self.assertIsInstance(priority.transition, admission_records.PendingPriorityTransition)
            transition = priority.transition
            assert isinstance(transition, admission_records.PendingPriorityTransition)
            self.assertEqual(transition.month_row_end, len(prefix))
            fixture.restart()
            self.assertEqual(fixture.completed_queue_change(request), [wire.Ok()])
            fixture.restart()
            tail = path.read_bytes()[len(prefix):]
            self.assertEqual(path.read_bytes()[:len(prefix)], prefix)
            rows = [json.loads(line) for line in tail.splitlines()]
            self.assertEqual(len(rows), 1)
            self.assertEqual((rows[0]["kind"], rows[0]["action"], rows[0]["unit"]),
                             ("queue_priority", "set", "chosen"))

    def test_failed_dead_owner_token_cleanup_does_not_stop_later_admissions(self) -> None:
        with AdmissionFixture() as fixture:
            request = fixture.request()
            grant = only_admitted(fixture.server.handle_request(request))
            with patch.object(gate, "finalize_reservation", side_effect=OSError("unreadable peak")):
                with self.assertRaises(OSError):
                    _ = fixture.server.handle_request(wire.TokenWaitRequest("token-cut", grant.reservation))
                saved = fixture.server.reservations[request.episode]
                fixture.proc.kill(request.owner)
                for _ in range(2):
                    with patch("sys.stderr", io.StringIO()) as errors:
                        fixture.allow_next_start()
                        next_request = fixture.request(need=GIB)
                        _ = only_admitted(fixture.server.handle_request(next_request))
                    self.assertEqual(fixture.server.reservations[request.episode], saved)
                    self.assertIn(saved.path, errors.getvalue())
                    self.assertIn("unreadable peak", errors.getvalue())


class BuildPromiseFixture(MemoryQueueFixture):
    """One private history, index and ledger for the build-promise regressions."""

    release_headroom: admission_records.ReleaseHeadroom = admission_records.ReleaseHeadroom(1.0)
    dev_size_headroom: admission_records.DevSizeHeadroom = admission_records.DevSizeHeadroom(1.0, 0)

    @override
    def setUp(self) -> None:
        super().setUp()
        self.enterContext(patch.dict(os.environ, {
            **fake_memory_readings(self.root),
        }))
        _ = self.enterContext(patch.object(step_estimator, "git_identity", return_value=(HANA, "hana-clone")))
        _ = self.enterContext(patch.object(store, "host_name", return_value="test-host"))
        _ = self.enterContext(patch.object(time, "time", return_value=NOW.timestamp()))
        config = admission_records.read_memory_config(report=False)
        self.release_headroom = admission_records.ReleaseHeadroom(config.release_headroom)
        self.dev_size_headroom = admission_records.DevSizeHeadroom(config.dev_size_factor, config.dev_size_margin_bytes)

    def sample(self, peak: float, *, shape: BuildShape = RELEASE_SHAPE,
               at: datetime = HISTORY_AT, outcome: str = "completed", need: float = 21,
               host: str = "test-host", repository: admission_records.RepositoryIdentity = HANA,
               call_id: str = "", record_shape: bool = True, crates: int | None = 1) -> None:
        row: dict[str, object] = {
            "host": host, "repo": repository.name, "repo_identity": repository.key,
            "step": "build", "ended_at": store.utc_iso(at.timestamp()),
            "anon_peak_bytes": int(peak * GIB), "need": int(need * GIB), "call_id": call_id,
        }
        if record_shape:
            row["shape"] = shape.key
        if outcome:
            row["outcome"] = outcome
        write_history_rows(self.root, [row], indexed=record_shape, crates=crates)

    def index_build(self, call_id: str, arguments: list[str], *,
                    at: datetime = HISTORY_AT, crates: int = 1) -> None:
        with closing(sqlite3.connect(file_marks.index_path_in(self.root))) as connection, connection:
            _ = connection.execute("CREATE TABLE IF NOT EXISTS steps(host TEXT, repo TEXT, "
                                   + "repo_identity TEXT, step TEXT, started_at TEXT, "
                                   + "call_id TEXT, argv TEXT, peak_mem_bytes INTEGER, crates_compiled INTEGER DEFAULT 1)")
            _ = connection.execute("INSERT INTO steps(host,repo,repo_identity,step,started_at,call_id,argv,peak_mem_bytes,crates_compiled) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                                   ("test-host", "hana", HANA.key, "build", at.isoformat(),
                                    call_id, json.dumps(arguments), 0, crates))

    def estimate(self, shape: BuildShape = RELEASE_SHAPE, *, now: datetime = NOW) -> admission_records.ExpectedPeak:
        return step_estimator.expected_peak(HANA, "build", "test-host", now, self.root, shape=shape, first_peak_bytes=admission_configuration_fixture().program_first_peaks["cargo"])

    def same_shape_basis(self, peak: admission_records.ExpectedPeak) -> admission_records.ShapeRankedPeak | admission_records.ShapeLargest:
        if not isinstance(peak.basis, (admission_records.ShapeRankedPeak, admission_records.ShapeLargest)):
            self.fail(f"expected a same-shape history basis, got {peak.basis}")
        return peak.basis

    def build_reservation(self, *, pid: int = 100, shape: BuildShape = RELEASE_SHAPE,
                          need: float = 16, age: float = 3600, sidecar: bool = False) -> Path:
        path = self.running(pid, need, age)
        row = cast(dict[str, object], json.loads(path.read_text()))
        row.update(step="build", repo="hana", repo_identity=HANA.key, shape=shape.key)
        if sidecar:
            scope_file = self.root / f"{pid}.cgroup"
            _ = scope_file.write_text(str(self.root / f"{pid}.ended.scope"))
            row["sidecar"] = str(scope_file)
        _ = path.write_text(json.dumps(row))
        return path


class BuildShapePromiseTests(BuildPromiseFixture):
    def test_dev_history_uses_size_headroom_below_the_cap(self) -> None:
        for base, binary in ((0.5, "hana-small"), (6.3, "hana")):
            shape = build_shape(["cargo", "build", "--bin", binary])
            previous_count = 0
            for count in (1, 9):
                for _ in range(count - previous_count):
                    self.sample(base, shape=shape)
                previous_count = count
                with self.subTest(base=base, runs=count):
                    peak = self.estimate(shape)
                    basis = self.same_shape_basis(peak)
                    self.assertEqual(peak.count, count)
                    self.assertIsInstance(basis, admission_records.ShapeLargest)
                    self.assertIsInstance(basis.cap, admission_records.UnderBudget)
                    self.assertIsInstance(basis.factor, admission_records.DevSizeHeadroom)
                    self.assertEqual(basis.factor, self.dev_size_headroom)
                    self.assertEqual(peak.bytes, step_estimator.shape_headroom_bytes(int(base * GIB), self.dev_size_headroom))
                    if base == 6.3:
                        self.assertGreaterEqual(peak.bytes, int(7.8 * GIB))
                        self.assertLess(peak.bytes, 21 * GIB)
                    self.assertEqual(gate.read_need_basis(gate.need_basis_record(basis)), basis)

    def test_dev_size_headroom_fits_the_s2_build(self) -> None:
        self.assertEqual(step_estimator.shape_headroom_bytes(int(6.3 * GIB), self.dev_size_headroom), 8_622_146_848)

    def test_changed_dev_factor_changes_the_next_estimate(self) -> None:
        shape = build_shape(["cargo", "build", "--bin", "hana"])
        self.sample(6.3, shape=shape)
        before = self.estimate(shape)
        saved_basis = gate.need_basis_record(before.basis)
        write_memory_config(self.root / "build_admission.conf", dev_size_factor="1.2")
        config = admission_records.read_memory_config(report=False)
        rule = admission_records.DevSizeHeadroom(config.dev_size_factor, config.dev_size_margin_bytes)
        after = self.estimate(shape)
        self.assertGreater(after.bytes, before.bytes)
        self.assertEqual(after.count, before.count)
        self.assertEqual(after.bytes, step_estimator.shape_headroom_bytes(int(6.3 * GIB), rule))
        self.assertEqual(self.same_shape_basis(after).factor, rule)
        self.assertIsInstance(self.same_shape_basis(after).cap, admission_records.UnderBudget)
        self.assertEqual(gate.read_need_basis(saved_basis), before.basis)

    def test_changed_dev_margin_changes_only_the_next_estimate(self) -> None:

        shape = build_shape(["cargo", "build", "--bin", "hana"])
        self.sample(6.3, shape=shape)
        before = self.estimate(shape)
        saved = gate.need_basis_record(before.basis)
        write_memory_config(self.root / "build_admission.conf", dev_size_margin_gib="2.0")
        config = admission_records.read_memory_config(report=False)
        rule = admission_records.DevSizeHeadroom(config.dev_size_factor, config.dev_size_margin_bytes)
        after = self.estimate(shape)
        self.assertGreater(after.bytes, before.bytes)
        self.assertEqual(after.count, before.count)
        self.assertEqual(after.bytes, step_estimator.shape_headroom_bytes(int(6.3 * GIB), rule))
        self.assertEqual(self.same_shape_basis(after).factor, rule)
        self.assertEqual(gate.read_need_basis(saved), before.basis)

    def test_changed_release_headroom_changes_only_the_next_estimate(self) -> None:

        self.sample(6)
        before = self.estimate()
        saved = gate.need_basis_record(before.basis)
        write_memory_config(self.root / "build_admission.conf", release_headroom="1.5")
        config = admission_records.read_memory_config(report=False)
        rule = admission_records.ReleaseHeadroom(config.release_headroom)
        after = self.estimate()
        self.assertGreater(after.bytes, before.bytes)
        self.assertEqual(after.count, before.count)
        self.assertEqual(after.bytes, step_estimator.shape_headroom_bytes(6 * GIB, rule))
        self.assertEqual(self.same_shape_basis(after).factor, rule)
        self.assertEqual(gate.read_need_basis(saved), before.basis)

    def test_sparse_build_history_keeps_its_shape_rule_above_a_lower_pool(self) -> None:
        other = admission_records.RepositoryIdentity("https://example.org/nate/other", "other", "other")
        shape = build_shape(["cargo", "build", "--bin", "hana"])
        for count in range(1, 5):
            self.sample(6.3, shape=shape)
            self.sample(0.5, shape=shape, repository=other)
            with self.subTest(own_runs=count):
                peak = self.estimate(shape)
                self.assertEqual(peak.count, count)
                self.assertIsInstance(peak.basis, admission_records.ShapeLargest)
                self.assertEqual(peak.bytes, step_estimator.shape_headroom_bytes(int(6.3 * GIB), self.dev_size_headroom))

    def test_stored_build_shape_does_not_bypass_compile_classification(self) -> None:
        self.sample(3)
        self.sample(20, crates=0)
        self.assertEqual((self.estimate().bytes, self.estimate().count),
                         (step_estimator.shape_headroom_bytes(3 * GIB, self.release_headroom), 1))
        self.sample(20, crates=None)
        self.assertEqual((self.estimate().bytes, self.estimate().count),
                         (step_estimator.shape_headroom_bytes(20 * GIB, self.release_headroom), 2))

    def test_repeated_step_with_a_zero_count_keeps_its_compile_peak(self) -> None:
        self.sample(16, call_id="retried-build", crates=652)
        self.index_build("retried-build", RELEASE_BUILD, crates=0)
        peak = self.estimate()
        self.assertEqual(peak.count, 1)
        self.assertEqual(peak.bytes, step_estimator.shape_headroom_bytes(16 * GIB, self.release_headroom))

    def test_legacy_index_without_compile_counts_keeps_its_build_peak(self) -> None:
        self.index_build("legacy-build", RELEASE_BUILD)
        with closing(sqlite3.connect(file_marks.index_path_in(self.root))) as connection, connection:
            _ = connection.execute("ALTER TABLE steps DROP COLUMN crates_compiled")
        self.sample(5, call_id="legacy-build", record_shape=False)
        peak = self.estimate()
        self.assertEqual((peak.bytes, peak.count),
                         (step_estimator.shape_headroom_bytes(5 * GIB, self.release_headroom), 1))

    def test_small_dev_history_still_covers_the_limiting_build(self) -> None:
        shape = build_shape(["cargo", "build", "--bin", "cargo-berth"])
        self.sample(0.34, shape=shape)
        peak = self.estimate(shape)
        self.assertGreaterEqual(peak.bytes, math.ceil(1.41 * GIB))
        self.assertIsInstance(self.same_shape_basis(peak).cap, admission_records.UnderBudget)

    def test_unfinished_rows_do_not_enter_build_shape_history(self) -> None:
        self.sample(3)
        assert_unfinished_history_ignored(
            self, self.root / "admission/anon_peaks.jsonl",
            lambda: step_estimator.build_peaks(HANA, "test-host", NOW, self.root))

    def test_builds_without_same_shape_history_keep_the_unfactored_fallback(self) -> None:
        for arguments in (RELEASE_BUILD, ["cargo", "build", "--bin", "hana"]):
            shape = build_shape(arguments)
            with self.subTest(profile=shape.profile):
                peak = self.estimate(shape)
                self.assertEqual((peak.bytes, peak.source, peak.count), (12 * GIB, "shape", 0))
                self.assertEqual(peak.basis, admission_records.ShapeFallback())
                self.assertEqual(gate.need_basis_record(peak.basis), {
                    "kind": "shape_fallback", "cap": {"kind": "none"},
                })

    def test_profile_fallback_keeps_the_full_failed_peak_without_a_host_limit(self) -> None:
        for arguments in (RELEASE_BUILD, ["cargo", "build", "--bin", "hana"]):
            shape = build_shape(arguments)
            self.sample(24, shape=build_shape(["cargo", "build", "--profile", shape.profile, "--lib"]),
                        outcome="killed", need=20)
            with self.subTest(profile=shape.profile):
                peak = self.estimate(shape)
                self.assertEqual((peak.bytes, peak.count), (24 * GIB, 0))
                self.assertEqual(peak.basis, admission_records.ShapeFallback())
                self.assertEqual(gate.need_basis_record(peak.basis), {
                    "kind": "shape_fallback", "cap": {"kind": "none"},
                })

    def test_release_history_matches_repository_features_and_target(self) -> None:
        self.sample(2)
        self.sample(3)
        for arguments in (
            ["cargo", "build", "--bin", "hana", "--features=bevy/trace_chrome"],
            ["cargo", "build", "--release", "--bin", "hana"],
            ["cargo", "build", "--release", "--features=bevy/trace_chrome", "--bin", "other"],
            ["cargo", "build", "--release", "--all-features", "--bin", "hana"],
            [*RELEASE_BUILD, "--no-default-features"],
        ):
            for _ in range(10):
                self.sample(20, shape=build_shape(arguments))
        self.sample(20, repository=admission_records.RepositoryIdentity("https://example.org/other/hana", "hana"))
        peak = self.estimate()
        self.assertEqual((peak.bytes, peak.source, peak.count), (step_estimator.shape_headroom_bytes(3 * GIB, self.release_headroom), "shape", 2))
        self.assertEqual(peak.basis, admission_records.ShapeLargest(2, admission_records.NoFloor(), self.release_headroom, admission_records.UnderBudget()))

    def test_fewer_than_ten_same_shape_runs_use_the_largest(self) -> None:
        for value in range(1, 10):
            self.sample(value)
        peak = self.estimate()
        self.assertEqual((peak.bytes, peak.count), (step_estimator.shape_headroom_bytes(9 * GIB, self.release_headroom), 9))
        self.assertIsInstance(peak.basis, admission_records.ShapeLargest)

    def test_same_shape_ranked_peak_records_the_selected_share(self) -> None:
        for value in range(1, 21):
            self.sample(value)
        for share, base in ((10, 18), (50, 10)):
            with self.subTest(share=share):
                write_memory_config(self.root / "build_admission.conf", peak_history_share_percent=str(share))
                peak = self.estimate()
                self.assertEqual((peak.bytes, peak.count),
                                 (step_estimator.shape_headroom_bytes(base * GIB, self.release_headroom), 20))
                self.assertEqual(peak.basis,
                                 admission_records.ShapeRankedPeak(20, share, admission_records.NoFloor(), self.release_headroom, admission_records.UnderBudget()))

    def test_profile_fallback_uses_release_builds_and_never_the_dev_pool(self) -> None:
        self.sample(13, shape=build_shape(["cargo", "build", "--release", "--lib"]))
        for _ in range(10):
            self.sample(20, shape=build_shape(["cargo", "build"]))
        peak = self.estimate()
        self.assertEqual((peak.bytes, peak.count, peak.source), (13 * GIB, 0, "shape"))
        self.assertIsInstance(peak.basis, admission_records.ShapeFallback)

    def test_without_release_history_the_profile_fallback_is_at_least_fallback(self) -> None:
        self.sample(20, shape=build_shape(["cargo", "build"]))
        self.sample(2, shape=build_shape(["cargo", "build", "--release", "--lib"]))
        self.assertEqual(self.estimate().bytes, 12 * GIB)

    def test_each_build_profile_uses_its_headroom_rule(self) -> None:
        for arguments, rule in (
            (RELEASE_BUILD, self.release_headroom),
            (["cargo", "build", "--profile", "release", "--bin", "hana"], self.release_headroom),
            (["cargo", "build"], self.dev_size_headroom),
            (["cargo", "build", "--profile", "small"], admission_records.NoHeadroom()),
        ):
            shape = build_shape(arguments)
            self.sample(10, shape=shape)
            with self.subTest(arguments=arguments):
                peak = self.estimate(shape)
                self.assertEqual(peak.bytes, step_estimator.shape_headroom_bytes(10 * GIB, rule))
                basis = self.same_shape_basis(peak)
                assert isinstance(basis, admission_records.ShapeLargest)
                self.assertEqual(basis.factor, rule)

    def test_build_promises_keep_the_full_history_peak_and_headroom(self) -> None:
        for arguments in (RELEASE_BUILD, ["cargo", "build"]):
            shape = build_shape(arguments)
            self.sample(30, shape=shape, need=30)
            with self.subTest(profile=shape.profile):
                peak = self.estimate(shape)
                rule = self.release_headroom if shape.profile == "release" else self.dev_size_headroom
                self.assertEqual(peak.bytes, step_estimator.shape_headroom_bytes(30 * GIB, rule))
                self.assertEqual(self.same_shape_basis(peak).cap, admission_records.UnderBudget())

    def test_old_history_matches_a_copy_with_a_different_checkout_name(self) -> None:
        self.index_build("copied-build", RELEASE_BUILD)
        with closing(sqlite3.connect(file_marks.index_path_in(self.root))) as connection, connection:
            _ = connection.execute("UPDATE steps SET repo = 'hana-copy'")
        self.sample(16, record_shape=False, call_id="copied-build")
        peak = self.estimate()
        self.assertEqual((peak.count, peak.bytes), (1, step_estimator.shape_headroom_bytes(16 * GIB, self.release_headroom)))

    def test_old_rows_get_shape_only_from_the_call_and_step_index_join(self) -> None:
        self.index_build("joined", RELEASE_BUILD)
        self.index_build("dev", ["cargo", "build"])
        self.sample(5, record_shape=False, call_id="joined")
        for call_id in ("dev", "no-index-match", ""):
            self.sample(20, record_shape=False, call_id=call_id)
        before = file_marks.index_path_in(self.root).read_bytes()
        peak = self.estimate()
        self.assertEqual((peak.bytes, peak.count), (step_estimator.shape_headroom_bytes(5 * GIB, self.release_headroom), 1))
        self.assertEqual(file_marks.index_path_in(self.root).read_bytes(), before)

    def test_rows_without_shape_or_join_cannot_supply_even_a_profile_fallback(self) -> None:
        for _ in range(10):
            self.sample(20, record_shape=False)
        peak = self.estimate()
        self.assertEqual((peak.bytes, peak.count), (12 * GIB, 0))

    def test_shape_history_excludes_other_hosts_future_and_expired_rows(self) -> None:
        self.sample(3)
        for _ in range(10):
            self.sample(20, host="other-host")
            self.sample(20, at=NOW + timedelta(seconds=1))
            self.sample(20, at=NOW - timedelta(days=14, seconds=1))
        self.assertEqual((self.estimate().bytes, self.estimate().count), (step_estimator.shape_headroom_bytes(3 * GIB, self.release_headroom), 1))

    def test_shape_history_includes_a_peak_that_ends_at_the_estimate_time(self) -> None:
        self.sample(10, at=NOW)
        peak = self.estimate(now=NOW)
        self.assertEqual((peak.bytes, peak.count), (step_estimator.shape_headroom_bytes(10 * GIB, self.release_headroom), 1))
        self.assertIsInstance(peak.basis, admission_records.ShapeLargest)

    def test_killed_peak_sets_a_floor_even_when_p90_is_lower(self) -> None:
        for _ in range(9):
            self.sample(10)
        self.sample(15.76, outcome="killed", need=16)
        peak = self.estimate()
        self.assertEqual(peak.bytes, step_estimator.shape_headroom_bytes(int(15.76 * GIB), self.release_headroom))
        self.assertEqual(self.same_shape_basis(peak).floor, admission_records.FailedPeakFloor(int(15.76 * GIB), store.utc_iso(HISTORY_AT.timestamp())))
        self.assertAlmostEqual(peak.bytes / GIB, 20.70864, places=6)

    def test_failed_peak_floor_uses_completion_time_for_the_history_window(self) -> None:
        for _ in range(9):
            self.sample(10)
        ended = NOW - timedelta(days=13, hours=23)
        self.index_build("long-build", RELEASE_BUILD, at=NOW - timedelta(days=14, hours=1))
        self.sample(15.76, outcome="killed", at=ended, call_id="long-build", record_shape=False)
        peak = self.estimate()
        self.assertEqual(peak.count, 10)
        self.assertEqual(peak.bytes, step_estimator.shape_headroom_bytes(int(15.76 * GIB), self.release_headroom))
        self.assertEqual(self.same_shape_basis(peak).floor,
                         admission_records.FailedPeakFloor(int(15.76 * GIB), store.utc_iso(ended.timestamp())))

    def test_later_success_below_the_floor_does_not_end_it(self) -> None:
        for _ in range(9):
            self.sample(10)
        ended = NOW - timedelta(hours=1)
        self.sample(15.76, outcome="owner_gone", at=ended)
        self.sample(1, at=HISTORY_AT)
        peak = self.estimate()
        self.assertEqual(peak.bytes, step_estimator.shape_headroom_bytes(int(15.76 * GIB), self.release_headroom))
        self.assertEqual(self.same_shape_basis(peak).floor, admission_records.FailedPeakFloor(int(15.76 * GIB), store.utc_iso(ended.timestamp())))

    def test_completed_run_above_its_need_also_sets_the_floor(self) -> None:
        for _ in range(9):
            self.sample(10)
        self.sample(15.76, need=12, outcome="completed")
        peak = self.estimate()
        self.assertEqual(peak.bytes, step_estimator.shape_headroom_bytes(int(15.76 * GIB), self.release_headroom))
        self.assertIsInstance(self.same_shape_basis(peak).floor, admission_records.FailedPeakFloor)

    def test_newest_failed_row_replaces_the_floor_in_time_order(self) -> None:
        for _ in range(20):
            self.sample(10)
        self.sample(11, outcome="killed", at=HISTORY_AT)
        # Append the older and larger failure last: file order is not time order.
        self.sample(15.76, outcome="owner_gone", at=NOW - timedelta(hours=1))
        peak = self.estimate()
        self.assertEqual(peak.bytes, step_estimator.shape_headroom_bytes(11 * GIB, self.release_headroom))
        self.assertEqual(self.same_shape_basis(peak).floor, admission_records.FailedPeakFloor(11 * GIB, store.utc_iso(HISTORY_AT.timestamp())))

    def test_failed_floor_expires_after_fourteen_days(self) -> None:
        for _ in range(9):
            self.sample(10)
        self.sample(15.76, outcome="killed", at=NOW - timedelta(days=14, seconds=1))
        peak = self.estimate()
        self.assertEqual(peak.bytes, step_estimator.shape_headroom_bytes(10 * GIB, self.release_headroom))
        self.assertEqual(self.same_shape_basis(peak).floor, admission_records.NoFloor())

    def test_old_row_with_no_outcome_never_sets_a_failed_floor(self) -> None:
        for _ in range(9):
            self.sample(10)
        self.sample(15.76, need=1, outcome="")
        peak = self.estimate()
        self.assertEqual(peak.bytes, step_estimator.shape_headroom_bytes(10 * GIB, self.release_headroom))
        self.assertEqual(self.same_shape_basis(peak).floor, admission_records.NoFloor())


class BuildFinalizerTests(BuildPromiseFixture):
    def test_failed_peak_refresh_precedes_indexing_and_zero_compile_evidence_removes_it(self) -> None:
        with AdmissionFixture() as fixture, patch.object(self, "root", fixture.state_dir.parent):
            fixture.clock.epoch = NOW_EPOCH
            before = self.estimate()
            request = fixture.request(step="build", owner=fixture.fixture_owner(100, "publisher"))
            assert isinstance(request.profile, admission_records.StepProfile)
            request = replace(request, argv=tuple(RELEASE_BUILD), profile=admission_records.StepProfile(
                "hana", "build", "hana-clone", before, HANA, "full", NOW_EPOCH,
                request.profile.build_history_generation), sidecar=str(fixture.scope(request.owner)))
            grant = only_admitted(fixture.server.handle_request(request))
            write_peak(Path(grant.max_path), 16 * GIB, fixture.clock.now())
            self.assertEqual(fixture.server.handle_request(
                wire.ReleaseRequest("publish-before-index", grant.reservation, 137)), [wire.Ok()])
            refreshed = self.estimate(now=NOW + timedelta(seconds=1))
            self.assertGreater(refreshed.bytes, before.bytes)
            self.assertEqual(refreshed.count, 1)
            self.assertEqual(refreshed.bytes,
                             step_estimator.shape_headroom_bytes(16 * GIB, self.release_headroom))
            self.assertIsInstance(self.same_shape_basis(refreshed).floor, admission_records.FailedPeakFloor)
            assert isinstance(request.call, test_phase.CallRecord)
            self.index_build(request.call.call_id, RELEASE_BUILD, crates=0)
            self.assertEqual(self.estimate(now=NOW + timedelta(seconds=1)), before)

    def test_publication_during_a_delayed_generation_query_cannot_admit_the_old_need(self) -> None:
        with AdmissionFixture() as fixture, patch.object(self, "root", fixture.state_dir.parent):
            fixture.clock.epoch = NOW_EPOCH
            for _ in range(9):
                self.sample(10)
            stale = self.estimate()
            self.assertAlmostEqual(stale.bytes / GIB, 13.14, places=6)
            build = fixture.request(step="build", owner=fixture.fixture_owner(100, "first"))
            assert isinstance(build.profile, admission_records.StepProfile)
            build = replace(build, argv=tuple(RELEASE_BUILD), profile=admission_records.StepProfile(
                "hana", "build", "hana-clone", stale, HANA, "full", NOW_EPOCH,
                build.profile.build_history_generation), sidecar=str(fixture.scope(build.owner)))
            grant = only_admitted(fixture.server.handle_request(build))
            write_peak(Path(grant.max_path), 16 * GIB, fixture.clock.now())
            owner = fixture.fixture_owner(400, "next")

            def delayed_generation(
                configuration: admission_records.MemoryConfig | client.ReadConfigurationAtUse = client.READ_CONFIGURATION_AT_USE,
            ) -> admission_records.BuildHistoryGeneration:
                self.assertIsInstance(configuration, admission_records.MemoryConfig)
                fixture.clock.advance(10)
                self.assertEqual(fixture.server.handle_request(wire.ReleaseRequest(
                    "publish-during-query", grant.reservation, 137)), [wire.Ok()])
                fixture.clock.advance(90)
                fixture.free(18 * GIB)
                fixture.hold_starts()
                return fixture.build_history_generation()

            with patch.object(client, "CLOCK", fixture.clock), \
                    patch.object(client, "build_history_generation", side_effect=delayed_generation) as query:
                request = client.step_request(RELEASE_BUILD, str(fixture.root), owner,
                    NOW_EPOCH, "", "after-delayed-query")
            query.assert_called_once()
            current = self.estimate(now=datetime.fromtimestamp(fixture.clock.now(), UTC))
            self.assertEqual(current.bytes, step_estimator.shape_headroom_bytes(16 * GIB, self.release_headroom))
            self.assertLess(stale.bytes + 3 * GIB, 18 * GIB)
            assert isinstance(request.profile, admission_records.StepProfile)
            reply, = fixture.server.handle_request(request)
            self.assertIsInstance(reply, wire.Wait, "the stale need must not receive a grant")
            assert isinstance(reply, wire.Wait)
            if not isinstance(reply.reason, admission_records.EstimateExpired):
                self.assertEqual(request.profile.peak, current)
                self.assertEqual(reply.snapshot.decision.state, "hold")
            self.assertNotIn(request.episode, fixture.server.reservations)
            history, = [row for row in fixture.history() if row.get("reservation_id") == grant.reservation]
            self.assertEqual(history["anon_peak_bytes"], 16 * GIB)

    def test_shared_reservation_reader_rejects_missing_required_fields(self) -> None:
        for missing in ("all", "start_time"):
            with self.subTest(missing=missing):
                path = self.build_reservation()
                row = cast(dict[str, object], json.loads(path.read_text()))
                if missing == "all":
                    row.clear()
                else:
                    del row["start_time"]
                _ = path.write_text(json.dumps(row))
                before = path.read_bytes()
                self.assertEqual(gate.reservation_rows(path.parent), [])
                self.assertEqual(path.read_bytes(), before)

    def test_malformed_finalization_intents_are_ignored_by_cleanup_and_release(self) -> None:
        valid: dict[str, object] = {"reservation_id": "ended-build", "peak": int(15.76 * GIB),
            "scoped": True, "outcome": "killed", "ended_at": store.utc_iso(NOW_EPOCH), "status": 137}
        malformed: list[object] = [None, {}]
        for field in ("reservation_id", "peak", "scoped", "outcome", "ended_at"):
            malformed.append({key: value for key, value in valid.items() if key != field})
        for field, value in (("reservation_id", 1), ("peak", "large"), ("peak", True),
                             ("scoped", 1), ("outcome", "unknown"), ("ended_at", None),
                             ("status", "137"), ("status", True)):
            malformed.append({**valid, field: value})
        for intent in malformed:
            with self.subTest(intent=intent):
                path = self.build_reservation(sidecar=True)
                row = cast(dict[str, object], json.loads(path.read_text()))
                row["finalization"] = intent
                _ = path.write_text(json.dumps(row))
                maximum = path.with_suffix(".max")
                _ = maximum.write_text(str(int(15.76 * GIB)))
                files = (path, maximum, self.root / "100.cgroup")
                before = {file: file.read_bytes() for file in files}
                self.assertEqual(gate.reservation_rows(path.parent), [])
                self.assertEqual({file: file.read_bytes() for file in files}, before)
                self.assertFalse((path.parent / "anon_peaks.jsonl").exists())


    def test_saved_peak_floor_expires_cached_estimates_after_legacy_join_and_append_retry(self) -> None:
        for legacy, crash in ((True, False), (False, True)):
            with self.subTest(legacy=legacy, crash=crash), AdmissionFixture() as fixture, \
                    patch.object(self, "root", fixture.state_dir.parent):
                fixture.clock.epoch = NOW_EPOCH
                for _ in range(9):
                    self.sample(10)
                generation = fixture.build_history_generation()
                peak = self.estimate()
                profile = admission_records.StepProfile("hana", "build", "hana-clone", peak, HANA,
                    "full", NOW_EPOCH, generation)
                owner = fixture.fixture_owner(100, "first")
                request = fixture.request(step="build", owner=owner)
                request = replace(request, argv=tuple(RELEASE_BUILD), profile=profile,
                    sidecar=str(fixture.scope(owner)))
                grant = only_admitted(fixture.server.handle_request(request))
                if legacy:
                    self.index_build("old-reservation", RELEASE_BUILD)
                    fixture.server.reservations[request.episode] = replace(
                        fixture.server.reservations[request.episode],
                        shape="", call=test_phase.CallRecord("old-reservation"))
                write_peak(Path(grant.max_path), int(15.76 * GIB), fixture.clock.now())
                fixture.free(0)
                waiter = replace(fixture.request(step="build", owner=fixture.fixture_owner(400, "warmup")),
                    argv=tuple(RELEASE_BUILD), profile=profile)
                _ = fixture.server.handle_request(waiter)
                before = dict(fixture.server.waiters[waiter.episode].row)
                release = wire.ReleaseRequest("new-floor", grant.reservation, 137)
                if crash:
                    fixture.fault.stage = "after_history_append"
                    with self.assertRaises(InjectedCrash):
                        _ = fixture.server.handle_request(release)
                    fixture.restart()
                    _ = fixture.server.handle_request(waiter)
                else:
                    _ = fixture.server.handle_request(release)
                fixture.free(18 * GIB)
                _ = fixture.server.run_pass()
                self.assertNotIn(waiter.episode, fixture.server.reservations,
                    "the saved floor must invalidate the cached estimate")
                waiting = fixture.server.waiters[waiter.episode]
                held = waiting.last_reply
                assert isinstance(held, wire.Wait)
                self.assertIsInstance((held.reason.cause if isinstance(held.reason, admission_records.HeadAdmissionStatus) else held.reason), admission_records.EstimateExpired)
                self.assertEqual(waiting.row["since"], before["since"])
                fixture.clock.advance(1)
                generation = fixture.build_history_generation()
                refreshed = self.estimate(now=NOW + timedelta(seconds=1))
                self.assertGreater(refreshed.bytes, peak.bytes)
                self.assertGreater(refreshed.bytes + 3 * GIB, 18 * GIB)
                next_attempt = replace(waiter, profile=replace(profile, peak=refreshed,
                    estimated_at=fixture.clock.now(), build_history_generation=generation))
                reply, = fixture.server.handle_request(next_attempt)
                assert isinstance(reply, wire.Wait)
                self.assertNotIsInstance((reply.reason.cause if isinstance(reply.reason, admission_records.HeadAdmissionStatus) else reply.reason), admission_records.EstimateExpired)
                self.assertEqual(reply.snapshot.peak, refreshed)
                self.assertEqual(reply.snapshot.decision.state, "hold")
                self.assertNotIn(waiter.episode, fixture.server.reservations)
                fixture.free(60 * GIB)
                fixture.allow_next_start()
                admitted = only_admitted(fixture.server.handle_request(next_attempt))
                self.assertEqual(admitted.need, refreshed.bytes)
                self.assertEqual(fixture.server.reservations[waiter.episode].need, refreshed.bytes)


    def test_cli_refresh_reads_history_once_after_expiry_across_reconnect_and_restart(self) -> None:
        class RefreshChecked(BaseException):
            pass
        for restarted in (False, True):
            with self.subTest(restarted=restarted), AdmissionFixture() as fixture, \
                    patch.object(self, "root", fixture.state_dir.parent):
                fixture.clock.epoch = NOW_EPOCH
                for _ in range(9):
                    self.sample(10)
                generation = fixture.build_history_generation()
                profile = admission_records.StepProfile("hana", "build", "hana-clone", self.estimate(),
                    HANA, "full", NOW_EPOCH, generation)
                build = replace(fixture.request(step="build", owner=fixture.fixture_owner(100, "first")), argv=tuple(RELEASE_BUILD), profile=profile)
                build = replace(build, sidecar=str(fixture.scope(build.owner)))
                grant = only_admitted(fixture.server.handle_request(build))
                write_peak(Path(grant.max_path), int(15.76 * GIB), fixture.clock.now())
                owner = fixture.fixture_owner(400, "warmup")
                fixture.free(0)
                fixture.hold_starts()
                replies: list[wire.Wait] = []
                reads_at_expiry = 0
                history_reader = step_estimator.anonymous_history_rows
                history_scans = 0
                def count_history_scans(path: Path, window: step_estimator.HistoryWindow | step_estimator.AllHistoryRows = step_estimator.ALL_HISTORY_ROWS
                                        ) -> Iterator[dict[str, object]]:
                    nonlocal history_scans
                    history_scans += 1
                    return history_reader(path, window)
                def observe(reply: wire.Wait) -> None:
                    nonlocal reads_at_expiry
                    replies.append(reply)
                    with fixture.loop_turn():
                        if len(replies) == 1:
                            self.assertNotIsInstance((reply.reason.cause if isinstance(reply.reason, admission_records.HeadAdmissionStatus) else reply.reason), admission_records.EstimateExpired)
                            fixture.clock.advance(1)
                            self.assertEqual(fixture.server.handle_request(wire.ReleaseRequest(
                                "floor-before-refresh", grant.reservation, 137)), [wire.Ok()])
                        elif len(replies) == 2:
                            self.assertIsInstance((reply.reason.cause if isinstance(reply.reason, admission_records.HeadAdmissionStatus) else reply.reason), admission_records.EstimateExpired)
                            if restarted:
                                fixture.restart()
                            fixture.clock.advance(1)
                            fixture.free(18 * GIB)
                            # An idle host can admit the head after start spacing ends.
                            fixture.hold_starts()
                            fixture.allow_next_start()
                            reads_at_expiry = history_scans
                        else:
                            self.assertEqual(len(replies), 3)
                            self.assertEqual(history_scans - reads_at_expiry, 1,
                                "one expiry must read history once")
                            self.assertNotIsInstance((reply.reason.cause if isinstance(reply.reason, admission_records.HeadAdmissionStatus) else reply.reason), admission_records.EstimateExpired)
                            self.assertGreater(reply.snapshot.peak.bytes, replies[0].snapshot.peak.bytes)
                            self.assertEqual(reply.snapshot.decision.state, "hold")
                            waiting, = fixture.server.waiters.values()
                            self.assertEqual(waiting.request.since, NOW_EPOCH)
                            self.assertEqual(waiting.request.owner, owner)
                            self.assertEqual(waiting.request.profile.peak, reply.snapshot.peak)
                            self.assertNotIn(waiting.request.episode, fixture.server.reservations)
                            raise RefreshChecked()
                with patch.object(client, "CLOCK", fixture.clock), \
                     patch.object(admission_records, "process_start_time", side_effect=self.processes.get), \
                     patch.object(client.WaitOutput, "__call__", side_effect=observe), \
                     patch.object(step_estimator, "anonymous_history_rows", side_effect=count_history_scans), \
                     contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()), \
                     test_hang_guard.LauncherHangGuard(self.id()).protect(), fixture.serving():
                    with self.assertRaises(RefreshChecked):
                        _ = shell_place.main(["admit", "--pid", str(owner.pid), "--since", str(NOW_EPOCH),
                                         "--", *RELEASE_BUILD])
                self.assertEqual(len(replies), 3)


class BuildNeedBasisTests(BuildPromiseFixture):
    def test_recorded_budget_cap_survives_a_larger_current_budget(self) -> None:
        basis = admission_records.ShapeFallback(admission_records.CappedAtBudget(22 * GIB, 21 * GIB))
        encoded = gate.need_basis_record(basis)
        self.assertEqual(encoded, {
            "kind": "shape_fallback",
            "cap": {"kind": "budget", "uncapped": 22 * GIB, "cap": 21 * GIB},
        })
        self.assertEqual(gate.read_need_basis(encoded), basis)

    def test_legacy_budget_cap_does_not_consult_the_current_budget(self) -> None:
        encoded = {"kind": "shape_fallback", "cap": {"kind": "budget", "uncapped": 22 * GIB}}
        basis = gate.read_need_basis(encoded)
        self.assertEqual(basis, admission_records.ShapeFallback(admission_records.CappedAtBudget(22 * GIB, admission_records.CapNotRecorded())))
        self.assertEqual(gate.read_need_basis(gate.need_basis_record(basis)), basis)

    def test_old_dev_factor_remains_readable_after_the_rule_changes(self) -> None:
        encoded: dict[str, object] = {
            "kind": "shape_largest", "runs": 2,
            "floor": {"kind": "none"},
            "factor": {"kind": "dev", "factor": admission_records.DEV_HEADROOM},
            "cap": {"kind": "none"},
        }
        basis = gate.read_need_basis(encoded)
        self.assertEqual(basis, admission_records.ShapeLargest(2, factor=admission_records.LegacyDevMultiplierHeadroom()))
        self.assertEqual(gate.need_basis_record(basis), encoded)

    def test_recorded_budget_cap_requires_a_positive_cap_below_the_uncapped_need(self) -> None:
        for cap in (0, -GIB, 22 * GIB, 23 * GIB, True, "21"):
            with self.subTest(cap=cap):
                self.assertEqual(gate.read_need_basis({
                    "kind": "shape_fallback",
                    "cap": {"kind": "budget", "uncapped": 22 * GIB, "cap": cap},
                }), admission_records.BasisNotRecorded())

    def test_dev_factor_overflow_is_not_a_recorded_basis(self) -> None:
        self.assertEqual(gate.read_need_basis({
            "kind": "shape_largest", "runs": 2,
            "floor": {"kind": "none"},
            "factor": {"kind": "dev", "factor": 10 ** 400},
            "cap": {"kind": "none"},
        }), admission_records.BasisNotRecorded())

    def test_release_factor_keeps_its_saved_value(self) -> None:
        encoded: dict[str, object] = {
            "kind": "shape_largest", "runs": 2,
            "floor": {"kind": "none"},
            "factor": {"kind": "release", "factor": 1.5},
            "cap": {"kind": "none"},
        }
        basis = gate.read_need_basis(encoded)
        self.assertEqual(basis, admission_records.ShapeLargest(2, factor=admission_records.ReleaseHeadroom(1.5)))
        self.assertEqual(gate.need_basis_record(basis), encoded)

    def test_waiter_records_tagged_basis_and_queue_reads_the_same_basis(self) -> None:
        for _ in range(9):
            self.sample(10)
        self.sample(15.76, outcome="killed")
        peak = self.estimate()
        with AdmissionFixture(root=self.root, log_dir=self.root) as fixture:
            fixture.clock.epoch = NOW_EPOCH
            fixture.free(0)
            request = fixture.request(step="build", owner=fixture.fixture_owner(400, "warmup"))
            request = replace(request, argv=tuple(RELEASE_BUILD), profile=admission_records.StepProfile(
                "hana", "build", "hana-clone", peak, HANA, "full", NOW_EPOCH))
            _ = fixture.server.handle_request(request)
            row = fixture.server.waiters[request.episode].row
            self.assertEqual(row.get("need_source"), "shape")
            basis = row.get("need_basis")
            self.assertIsInstance(basis, dict)
            serialized = wire.encode_record(basis)
            for value in (str(self.release_headroom.factor), str(int(15.76 * GIB)), HISTORY_AT.strftime("%Y-%m-%d")):
                self.assertIn(value, serialized)
            before = fixture.state_text()
            explanation = fixture.server.handle_request(wire.ExplainRequest())[0]
            assert isinstance(explanation, wire.ExplainReply)
            head = explanation.explanation.head
            assert isinstance(head, admission_records.HeadExplanation) and isinstance(head.need_source, admission_records.RecordedNeed)
            self.assertEqual(head.need_source.basis, peak.basis)
            self.assertEqual(fixture.state_text(), before)

    def test_fallback_basis_rejects_records_with_a_floor_or_a_factor(self) -> None:
        for floor, factor in (
            ({"kind": "failed_peak", "peak": 16 * GIB, "ended_at": "2026-10-05T12:00:00Z"},
             {"kind": "none"}),
            ({"kind": "none"}, {"kind": "release", "factor": 1.314}),
            ({"kind": "none"}, {"kind": "dev", "factor": admission_records.DEV_HEADROOM}),
        ):
            with self.subTest(floor=floor, factor=factor):
                self.assertEqual(gate.read_need_basis({
                    "kind": "shape_fallback", "runs": 0, "cap": {"kind": "none"},
                    "floor": floor, "factor": factor,
                }), admission_records.BasisNotRecorded())

    def test_every_shape_tier_round_trips_with_floor_factor_and_cap(self) -> None:
        floor = admission_records.FailedPeakFloor(16 * GIB, "2026-10-05T12:00:00Z")
        for basis in (admission_records.ShapeRankedPeak(10, 10, floor, self.release_headroom, admission_records.CappedAtBudget(24 * GIB, 21 * GIB)),
                      admission_records.ShapeLargest(2, floor, self.release_headroom, admission_records.UnderBudget()),
                      admission_records.ShapeLargest(2, factor=admission_records.DevSizeHeadroom(1.25, 2 * GIB)),
                      admission_records.ShapeFallback(admission_records.CappedAtBudget(24 * GIB, 21 * GIB)),
                      admission_records.ShapeFallback(admission_records.CappedAtBudget(24 * GIB, admission_records.CapNotRecorded()))):
            with self.subTest(basis=basis):
                peak = admission_records.ExpectedPeak(GIB, "shape", 1, basis)
                self.assertEqual(gate.read_need_basis(gate.need_basis_record(peak.basis)), basis)

    def test_shape_estimate_refuses_a_missing_shape_basis(self) -> None:
        with self.assertRaises((TypeError, ValueError)):
            _ = admission_records.ExpectedPeak(GIB, "shape", 1)


    def test_old_queue_row_has_basis_not_recorded(self) -> None:
        path = self.waiter(400, NOW_EPOCH, "/tmp/build", "builder", need=12)
        row = gate.read_waiter(path)
        row["need_source"] = "fallback"
        _ = path.write_text(json.dumps(row))
        head = gate.explain_queue().head
        if not isinstance(head, admission_records.HeadExplanation) or not isinstance(head.need_source, admission_records.RecordedNeed):
            self.fail("the fixture must have a head with a recorded need")
        self.assertEqual(head.need_source.basis, admission_records.BasisNotRecorded())


class ProgramProfileTests(MemoryQueueFixture):
    def test_absent_history_uses_the_first_program_peak(self) -> None:
        history = gate.admission_dir(self.root) / "anon_peaks.jsonl"
        self.assertFalse(history.exists())
        self.assertEqual(list(step_estimator.anonymous_history_rows(history)), [])
        self.assertEqual(step_estimator.program_peak_estimate("gate", "host", NOW, self.root, 4 * GIB),
                         admission_records.FirstProgramPeak(4 * GIB))

    def test_unfinished_rows_do_not_change_the_program_estimate(self) -> None:
        history = gate.admission_dir(self.root) / "anon_peaks.jsonl"
        _ = history.write_text(json.dumps({
            "step": "gate", "host": "host", "anon_peak_bytes": 3 * GIB,
            "ended_at": store.utc_iso(HISTORY_AT.timestamp()),
        }) + "\n")
        assert_unfinished_history_ignored(
            self, history, lambda: step_estimator.program_peak_estimate("gate", "host", NOW, self.root, 4 * GIB))

    @override
    def setUp(self) -> None:
        super().setUp()
        _ = cast(object, self.enterContext(patch.dict(os.environ, fake_memory_readings(self.root))))


    def test_gate_history_uses_recent_host_peaks_at_p90(self) -> None:
        write_memory_config(self.root / "build_admission.conf", peak_history_share_percent="10")
        history = gate.admission_dir(self.root) / "anon_peaks.jsonl"
        excluded = [
            {"step": "nextest", "host": "host", "anon_peak_bytes": 100 * GIB, "ended_at": store.utc_iso(HISTORY_AT.timestamp())},
            {"step": "gate", "host": "other", "anon_peak_bytes": 100 * GIB, "ended_at": store.utc_iso(HISTORY_AT.timestamp())},
            {"step": "gate", "host": "host", "anon_peak_bytes": 100 * GIB,
             "ended_at": store.utc_iso((NOW - timedelta(days=step_estimator.HISTORY_DAYS + 1)).timestamp())},
        ]
        cases: list[tuple[tuple[int, ...], int]] = [
            ((9 * GIB // 2,) * 20 + (26 * GIB,), 9 * GIB // 2),
        ]
        cases.extend((tuple(value * GIB for value in range(1, count + 1)), ((90 * count + 99) // 100) * GIB)
                     for count in range(1, 51))
        for peaks, expected in cases:
            with self.subTest(peaks=peaks):
                self.assertEqual(step_estimator.percentile(list(reversed(peaks))), expected)
                rows = [{"step": "gate", "host": "host", "anon_peak_bytes": peak,
                         "ended_at": store.utc_iso((NOW - timedelta(hours=1)).timestamp())}
                        for peak in peaks]
                _ = history.write_text("".join(json.dumps(row) + "\n" for row in [*rows, *excluded]))
                self.assertEqual(step_estimator.program_peak_estimate("gate", "host", NOW, self.root, 4 * GIB),
                                 admission_records.MeasuredProgramPeak(expected, len(peaks)))

    def test_expired_measured_gate_profile_retains_its_original_fallback_cap(self) -> None:
        profile = admission_records.ProgramProfile("gate", "installed/.claude", "checkout",
            admission_records.HistoryPeakSizing(4 * GIB, admission_records.MeasuredProgramPeak(GIB, 1),
                NOW_EPOCH - admission_policy_fixture().timing.estimate_refresh_seconds))
        with patch.object(step_estimator, "git_identity", side_effect=AssertionError("the program inferred a cargo identity")):
            result = step_estimator.step_estimate(["gate"], "launcher", profile, NOW, self.root, admission_policy_fixture(), first_peak_bytes=admission_configuration_fixture().program_first_peaks["cargo"])
        self.assertEqual(result.profile.peak, admission_records.ExpectedPeak(4 * GIB, "fallback", 0))
        assert isinstance(result.profile, admission_records.ProgramProfile)
        self.assertEqual(result.profile.sizing.estimate, admission_records.FirstProgramPeak(4 * GIB))
        self.assertEqual((result.profile.repo, result.profile.step, result.profile.worktree),
                         ("installed/.claude", "gate", "checkout"))

    def test_expired_gate_profile_refreshes_outside_lock_without_cargo_inference(self) -> None:
        profile = admission_records.ProgramProfile("gate", "installed/.claude", "checkout",
            admission_records.HistoryPeakSizing(4 * GIB, admission_records.FirstProgramPeak(4 * GIB),
                NOW_EPOCH - admission_policy_fixture().timing.estimate_refresh_seconds))
        def estimate(program: str, host: str, now: datetime, root: Path, cap: int, *,
                     share_percent: int | progress.ConfiguredPeakShare) -> admission_records.MeasuredProgramPeak:
            self.assertEqual((program, cap, now, root), ("gate", 4 * GIB, NOW, self.root))
            self.assertIs(share_percent, progress.CONFIGURED_PEAK_SHARE)
            self.assertTrue(host)
            return admission_records.MeasuredProgramPeak(6 * GIB, 2)
        with patch.object(step_estimator, "program_peak_estimate", side_effect=estimate) as refreshed, \
             patch.object(step_estimator, "git_identity", side_effect=AssertionError("the program inferred a cargo identity")), \
             patch.object(fcntl, "flock", side_effect=AssertionError("the estimate acquired an admission lock")):
            result = step_estimator.step_estimate(["gate"], "launcher", profile, NOW, self.root, admission_policy_fixture(), first_peak_bytes=admission_configuration_fixture().program_first_peaks["cargo"])
        refreshed.assert_called_once()
        self.assertEqual((result.profile.repo, result.profile.step, result.profile.worktree, result.profile.peak.bytes),
                         ("installed/.claude", "gate", "checkout", 6 * GIB))
        self.assertEqual(result.profile.estimated_at, NOW_EPOCH)


class HistoryAdmissionTests(MemoryQueueFixture):
    @override
    def setUp(self) -> None:
        super().setUp()
        config = self.root / "build_admission.conf"
        write_memory_config(config)
        _ = cast(object, self.enterContext(patch.dict(os.environ, {
            **fake_memory_readings(self.root, total_kib=60 * GIB // 1024),
            "LINT_CONFIG_FILE": str(config),
        })))


    def test_history_waiter_expires_when_lock_wait_exceeds_head_seconds(self) -> None:
        policy = admission_records.read_memory_config().policy
        row: admission_records.Waiter = {"pid": 400, "start_time": "warmup", "need": 6 * GIB,
            "since": NOW_EPOCH, "estimated_at": NOW_EPOCH, "need_source": "measured"}
        self.assertTrue(gate.estimate_expired(row, NOW_EPOCH + policy.timing.estimate_refresh_seconds, policy=policy))
        self.assertEqual(row["estimated_at"], NOW_EPOCH)


class CurrentBlockerTests(MemoryQueueFixture):
    reservation: Path = Path()
    waiter_path: Path = Path()

    def blocker(self) -> gate.Blocker:
        policy = admission_records.read_memory_config().policy
        processes = gate.process_table(self.root / 'proc')
        inputs = fixture_queue_inputs(gate.admission_dir(self.root), processes, NOW_EPOCH, policy)
        owner = self.waiter_path.stem
        inputs = replace(inputs, blockers_for=frozenset({owner}))
        result = gate.admission_pass(inputs, NOW_EPOCH, policy)
        row = next((row for row in result.rows if row.owner == owner))
        return gate.blocker_identity(row.blocker, list(inputs.reservations), processes, self.root / 'proc')

    @override
    def setUp(self) -> None:
        super().setUp()
        _ = cast(object, self.enterContext(patch.dict(os.environ, fake_memory_readings(self.root, available_kib=8 * GIB // 1024, total_kib=60 * GIB // 1024))))
        _ = self.enterContext(patch.object(time, 'time', return_value=NOW.timestamp()))
        self.readings[100] = admission_records.MeasuredMemory(12 * GIB, anonymous=admission_records.AnonymousRunUse(12 * GIB))
        self.reservation = self.running(100, 12)
        process = self.root / 'proc/100'
        process.mkdir(parents=True)
        _ = (process / 'environ').write_bytes(b'CLAUDE_CODE_SESSION_ID=owner-id\x00CLAUDE_SESSION_NAME=owner-name\x00')
        self.waiter_path = self.root / 'admission/400-warmup.waiting'
        _ = self.waiter_path.write_text(json.dumps({'pid': 400, 'start_time': 'warmup', 'need': 12 * GIB, 'since': NOW.timestamp()}))

    def test_blocker_names_the_session_that_would_release_admission(self) -> None:
        result = self.blocker()
        self.assertIsInstance(result, gate.ReservationBlocker)
        self.assertEqual(gate.blocker_fields(self.blocker()), {'session_id': 'owner-id', 'session_name': 'owner-name', 'pool': 'memory'})

    def test_blocker_reports_an_incomplete_session_name_lookup(self) -> None:
        _ = (self.root / "proc/100/environ").write_bytes(b"CLAUDE_CODE_SESSION_ID=owner-id\0")
        for cause in ("missing folder", "unreadable record"):
            registry = self.root / cause
            unreadable = registry
            name: str | gate.BlockerSessionNameUnknown = gate.BlockerSessionNameUnknown((unreadable,))
            if cause == "unreadable record":
                registry.mkdir()
                unreadable = registry / "unfinished.json"
                _ = unreadable.write_text("{")
                name = "registry name"
                _ = (registry / "good.json").write_text(json.dumps({
                    "pid": 100, "sessionId": "owner-id", "name": name, "messagingSocketPath": "", "updatedAt": 1,
                }))
            with (self.subTest(cause=cause), patch.dict(os.environ, {"NOTIFIER_SESSIONS_DIR": str(registry)}),
                  contextlib.redirect_stderr(io.StringIO()) as errors):
                result = self.blocker()
                self.assertEqual(result, gate.ReservationBlocker("owner-id", name))
                self.assertIn(f"memory queue: session registry unreadable: {unreadable}", errors.getvalue())
                fields = gate.blocker_fields(result)
                if isinstance(name, gate.BlockerSessionNameUnknown):
                    self.assertEqual(fields["session_name_unknown"], f"session registry unreadable: {unreadable}")
                else:
                    self.assertNotIn("session_name_unknown", fields)

    def test_check_reports_holder_changes_on_existing_poll_with_opt_in_field(self) -> None:
        for name in ("owner-name", "new-owner"):
            _ = (self.root / "proc/100/environ").write_text(
                f"CLAUDE_CODE_SESSION_ID=owner-id\0CLAUDE_SESSION_NAME={name}\0")
            result = self.blocker()
            self.assertEqual(result, gate.ReservationBlocker("owner-id", name))
            self.assertEqual(gate.blocker_fields(result), {
                "session_id": "owner-id", "session_name": name, "pool": "memory"})
        self.readings[100] = admission_records.MeasuredMemory(GIB, anonymous=admission_records.AnonymousRunUse(GIB))
        _ = self.meminfo.write_text(f"MemAvailable: {26 * GIB // 1024} kB\nMemTotal: {60 * GIB // 1024} kB\n")
        self.assertIsInstance(self.blocker(), gate.NoSingleBlocker)

    def test_blocker_names_only_the_scope_when_session_is_unknown(self) -> None:
        (self.root / 'proc/100/environ').unlink()
        sidecar = self.root / 'holder.cgroup'
        _ = sidecar.write_text('/fake/cgroup/builds.slice/build-holder.scope\n')
        row = cast(dict[str, object], json.loads(self.reservation.read_text()))
        row['sidecar'] = str(sidecar)
        _ = self.reservation.write_text(json.dumps(row))
        self.assertIsInstance(self.blocker(), gate.UnitBlocker)
        self.assertEqual(gate.blocker_fields(self.blocker()), {'unit': 'build-holder.scope'})

    def test_no_single_blocker_for_pressure_ready_ambiguous_or_unknown_owner(self) -> None:
        for reason in ('pressure', 'ready', 'ambiguous', 'unknown-owner', 'no-reservation'):
            with self.subTest(reason=reason):
                with patch.dict(os.environ, fake_memory_readings(self.root, available_kib=(26 if reason == 'ready' else 8) * GIB // 1024, total_kib=60 * GIB // 1024, full_avg10=11 if reason == 'pressure' else 0)):
                    self.readings[100] = admission_records.MeasuredMemory(GIB if reason == 'ready' else 12 * GIB, anonymous=admission_records.AnonymousRunUse(GIB if reason == 'ready' else 12 * GIB))
                    extra = self.root / 'admission/200.reservation'
                    if reason == 'ambiguous':
                        self.readings[100] = admission_records.MeasuredMemory(6 * GIB, anonymous=admission_records.AnonymousRunUse(6 * GIB))
                        self.readings[200] = admission_records.MeasuredMemory(6 * GIB, anonymous=admission_records.AnonymousRunUse(6 * GIB))
                        extra = self.running(200, 6)
                    if reason == 'unknown-owner':
                        (self.root / 'proc/100/environ').unlink()
                    if reason == 'no-reservation':
                        self.reservation.unlink()
                    self.assertIsInstance(self.blocker(), gate.NoSingleBlocker)
                    self.assertEqual(gate.blocker_fields(self.blocker()), {})
                    extra.unlink(missing_ok=True)

    def test_removing_one_of_several_reservations_must_be_enough(self) -> None:
        waiter = cast(admission_records.Waiter, json.loads(self.waiter_path.read_text()))
        waiter["need"] = 30 * GIB
        _ = self.waiter_path.write_text(json.dumps(waiter))
        self.readings[100] = admission_records.MeasuredMemory(18 * GIB, anonymous=admission_records.AnonymousRunUse(18 * GIB))
        self.readings[200] = admission_records.MeasuredMemory(10 * GIB, anonymous=admission_records.AnonymousRunUse(10 * GIB))
        _ = self.running(200, 10)
        self.assertEqual(gate.blocker_fields(self.blocker()), {})
        self.readings[200] = admission_records.MeasuredMemory(2 * GIB, anonymous=admission_records.AnonymousRunUse(2 * GIB))
        _ = self.meminfo.write_text(f"MemAvailable: {24 * GIB // 1024} kB\nMemTotal: {60 * GIB // 1024} kB\n")
        self.assertEqual(gate.blocker_fields(self.blocker()), {'session_id': 'owner-id', 'session_name': 'owner-name', 'pool': 'memory'})

    def test_queue_priority_is_not_blame_for_a_running_reservation(self) -> None:
        _ = self.head(need=15)
        waiter = cast(admission_records.Waiter, json.loads(self.waiter_path.read_text()))
        waiter['need'] = 8 * GIB
        _ = self.waiter_path.write_text(json.dumps(waiter))
        self.assertEqual(gate.blocker_fields(self.blocker()), {})

    def test_measured_memory_release_can_remove_the_free_memory_hold(self) -> None:
        _ = self.meminfo.write_text(f'MemAvailable: {8 * GIB // 1024} kB\nMemTotal: {60 * GIB // 1024} kB\n')
        self.assertEqual(gate.blocker_fields(self.blocker()), {'session_id': 'owner-id', 'session_name': 'owner-name', 'pool': 'memory'})

    def test_missing_process_reading_is_not_reported_as_a_gone_waiter(self) -> None:
        with patch.object(gate, 'process_table', side_effect=FileNotFoundError('missing process snapshot')):
            with self.assertRaisesRegex(FileNotFoundError, 'missing process snapshot'):
                _ = gate.blocker_fields(self.blocker())

    def test_blocker_does_not_prune_or_change_state_bytes_or_mtimes(self) -> None:
        directory = self.root / 'admission'
        _ = (directory / 'stale.waiting').write_text('{"pid":999,"start_time":"gone"}')
        _ = (directory / 'stale.reservation').write_text('{"pid":999,"start_time":"gone"}')
        _ = (directory / 'stale.max').write_text('123')
        _ = (directory / 'broken.reservation').write_text('partial')

        def snapshot() -> dict[str, tuple[bytes, int]]:
            return {str(path.relative_to(self.root)): (path.read_bytes() if path.is_file() else b'', path.stat().st_mtime_ns) for path in [self.root, *self.root.rglob('*')]}
        _ = self.blocker()
        before = snapshot()
        self.assertEqual(gate.blocker_fields(self.blocker()).get('session_id'), 'owner-id')
        self.assertEqual(snapshot(), before)


class MeasuredAdmissionTests(MemoryQueueFixture):
    @override
    def setUp(self) -> None:
        super().setUp()
        _ = cast(object, self.enterContext(patch.dict(os.environ, fake_memory_readings(self.root))))

    def propose(self, need: float, free: float) -> gate.PassRow:
        return self.pass_for(400, need, free)

    def test_accepted_needs_stay_kept_after_the_first_two_minutes(self) -> None:
        for pid in (100, 200, 500, 600, 700):
            self.processes[pid] = str(pid)
            self.readings[pid] = admission_records.MeasuredMemory(int(1.36 * GIB), anonymous=admission_records.AnonymousRunUse(int(1.36 * GIB)))
            _ = self.running(pid, 8.68)
        result = self.propose(10.8, 18.1)
        self.assertIsInstance(result.admission, gate.NotAdmitted)
        self.assertEqual(result.decision.state, "hold")
        self.assertAlmostEqual(result.decision.promised / GIB, 36.6)
        self.assertAlmostEqual(result.decision.measured / GIB, 6.8)
        self.assertAlmostEqual(result.decision.charged / GIB, 43.4)


    def test_22_gib_step_runs_alone_despite_the_budget(self) -> None:
        result = self.propose(22, 30)
        self.assertIsInstance(result.admission, gate.ProposedAdmission)


    def test_reading_a_finished_tree_does_not_keep_a_promise(self) -> None:
        _ = self.running(100, 23.5)
        self.readings[100] = admission_records.GoneMemory()
        result = self.propose(10.8, 15)
        self.assertEqual((result.decision.state, result.decision.promised), ("admit", 0))


    def test_clone88ci_head_starts_when_measured_free_memory_covers_it(self) -> None:
        _ = self.running(100, 12)
        _ = self.running(200, 11.5)
        _ = self.head()
        result = self.pass_for(pid=300, need=10.9, free=35)
        self.assertEqual(result.decision.state, "admit")
        self.assertIsInstance(result.decision.order_hold, admission_records.NoOrderHold)
        self.assertIsInstance(result.admission, gate.ProposedAdmission)


class HostMemoryAdmissionTests(MemoryQueueFixture):
    pressure: Path = Path()
    builds: Path = Path()

    @override
    def setUp(self) -> None:
        super().setUp()
        environment = fake_memory_readings(self.root)
        self.pressure = Path(environment["BUILDLOG_MEMORY_PRESSURE"])
        self.builds = self.root / "builds.slice"
        environment["BUILDLOG_BUILDS_CGROUP"] = str(self.builds)
        _ = cast(object, self.enterContext(patch.dict(os.environ, environment)))

    def readings_for(self, *, swap_free: int = 100, some: float = 0, full: float = 0) -> None:
        _ = self.meminfo.write_text(
            f"MemAvailable: {40 * GIB // 1024} kB\nMemTotal: {60 * GIB // 1024} kB\n"
            + f"SwapTotal: 100 kB\nSwapFree: {swap_free} kB\n")
        _ = self.pressure.write_text(f"some avg10={some} total=0\nfull avg10={full} total=0\n")


    def test_scoped_step_and_queue_totals_exclude_swap_and_inactive_file_cache(self) -> None:
        sidecar = self.root / "step.cgroup"
        path = self.running(100, 1, sidecar=str(sidecar))
        scope = Path(sidecar.read_text())
        scope.mkdir(parents=True)
        _ = (scope / "cgroup.procs").write_text("100\n")
        _ = (scope / "cgroup.events").write_text("populated 1\n")
        _ = (scope / "memory.current").write_text(str(3 * GIB))
        _ = (scope / "memory.stat").write_text(f"anon {2 * GIB}\nshmem 0\ninactive_file {GIB}\n")
        _ = (scope / "memory.swap.current").write_text(str(7 * GIB))
        row = gate.read_reservation(path)
        reading = gate.step_memory(row, gate.process_table(self.root / "proc"), self.root / "proc")
        self.assertIsInstance(reading, admission_records.MeasuredMemory)
        assert isinstance(reading, admission_records.MeasuredMemory)
        self.assertEqual((reading.bytes, reading.swap_bytes), (2 * GIB, 7 * GIB))
        captured = gate.reservation_memory(path, row, NOW, gate.process_table(self.root / "proc"), self.root / "proc", admission_policy_fixture())
        step = admission_records.RunningStep("owner", "owner", "nextest", "/tree", GIB, captured, pid=row["pid"])
        inputs = admission_records.QueueInputs([], (step,), (row,), admission_records.HostMemory(40 * GIB, 60 * GIB),
            admission_records.NoPressureHold(), admission_records.ReadyToStart(), NOW.timestamp())
        result = gate.queue_read_from(inputs, policy=admission_policy_fixture())
        self.assertEqual(result.explanation.totals.measured, 2 * GIB)
        self.assertEqual(result.explanation.totals.charged, 2 * GIB)

    def test_scope_counter_disappearing_uses_owner_lifetime(self) -> None:
        reservation = self.running(100, 12)
        scope = self.builds / "ending.scope"
        scope.mkdir(parents=True)
        _ = (scope / "cgroup.procs").write_text("101\n")
        _ = (scope / "cgroup.events").write_text("populated 1\n")
        _ = (scope / "memory.stat").write_text("inactive_file 0\n")
        sidecar = self.root / "scope-path"
        _ = sidecar.write_text(str(scope))
        row = cast(admission_records.Reservation, json.loads(reservation.read_text()))
        row["sidecar"] = str(sidecar)
        for missing in ("memory.current", "memory.swap.current"):
            for owner in ("live", "gone", "reused"):
                with self.subTest(missing=missing, owner=owner):
                    for counter in ("memory.current", "memory.swap.current"):
                        _ = (scope / counter).write_text("0")
                    _ = (scope / "memory.current").write_text(str(3 * GIB))
                    (scope / missing).unlink()
                    processes = {} if owner == "gone" else {100: gate.ProcessIdentity(1, "first" if owner == "live" else "other")}
                    with patch.object(gate, "tree_memory", return_value=admission_records.MeasuredMemory(2 * GIB)) as tree:
                        reading = gate.step_memory(row, processes, self.root / "proc")
                    if missing == "memory.swap.current":
                        self.assertIsInstance(reading, admission_records.MeasuredMemory)
                        assert isinstance(reading, admission_records.MeasuredMemory)
                        self.assertEqual((reading.bytes, reading.swap_bytes), (3 * GIB, 0))
                        captured = gate.reservation_memory(reservation, row, NOW, processes,
                                                           self.root / "proc", admission_policy_fixture())
                        assert isinstance(captured, admission_records.MeasuredMemory)
                        assert isinstance(captured.anonymous_source, admission_records.ScopeSource)
                        self.assertEqual(str(captured.anonymous_source.directory), str(scope))
                        self.assertEqual(reading.promise, admission_records.LifetimePromise(12 * GIB))
                        self.assertIsInstance(reading.anonymous, admission_records.RunUseUnavailable)
                        tree.assert_not_called()
                    elif owner == "live":
                        self.assertEqual(reading, admission_records.MeasuredMemory(2 * GIB, promise=admission_records.LifetimePromise(12 * GIB)))
                        tree.assert_called_once_with(100, "first", processes, self.root / "proc")
                    else:
                        self.assertIsInstance(reading, admission_records.GoneMemory)
                        tree.assert_not_called()


    def test_sampler_replaces_peak_without_changing_open_snapshot(self) -> None:
        scope = self.root / "scope"
        scope.mkdir()
        sidecar = self.root / "scope-path"
        _ = sidecar.write_text(str(scope) + "\n")
        maximum = self.root / "sample.sample"
        for anon, shared, peak in ((13, 0, 13), (1, 14, 15)):
            with self.subTest(anon=anon, shared=shared):
                _ = (scope / "memory.stat").write_text(f"anon {anon * GIB}\nshmem {shared * GIB}\n")
                write_peak(maximum, 12 * GIB, NOW_EPOCH)
                with maximum.open() as before:
                    result = sample_anon_once(sidecar, maximum)
                    self.assertEqual(result.returncode, 0, result.stderr)
                    self.assertEqual(sampled_peak(maximum).peak, peak * GIB)
                    old = cast(dict[str, object], json.load(before))
                    self.assertEqual(old["peak_bytes"], 12 * GIB)

    def test_caught_live_cgroup_refusal_still_records_the_read(self) -> None:
        record = self.root / "caught-reads.jsonl"
        live = Path("/sys/fs/cgroup/test-builds/sccache.service/memory.current")
        with patch.dict(os.environ, {"BUILDLOG_LIVE_MEMORY_TRIPWIRE": str(record),
                                    "BUILDLOG_BUILDS_CGROUP": str(live.parent.parent)}):
            with self.assertRaises(gate.LiveMemoryReading), patch.object(Path, "read_text", side_effect=AssertionError("live read")):
                _ = gate.sccache_memory()
        records = [cast(dict[str, object], json.loads(line)) for line in record.read_text().splitlines()]
        self.assertEqual(len(records), 1)
        self.assertEqual(records[0]["reading"], str(live))
        self.assertEqual(records[0]["pid"], os.getpid())
        self.assertEqual(records[0]["argv"], sys.argv)

    def admit_at(self, pid: int = 400, seconds: float = 0, need: float = 8) -> gate.PassRow:
        return self.pass_for(pid, need, 40, seconds=seconds)


    def test_pressure_holds_above_either_strict_threshold_without_swap(self) -> None:
        for index, (free, some, full, condition) in enumerate((
            (14, 26, 0, "some"), (15, 26, 0, "some"), (14, 25, 0, ""),
            (90, 37, 0, "some"), (50, 91, 0, "some"), (1, 0, 0, ""), (0, 0, 0, ""),
            (100, 0, 6, "full"), (100, 26, 6, "full"), (0, 25, 5, ""),
        )):
            with self.subTest(swap_free=free, some=some, full=full):
                self.readings_for(swap_free=free, some=some, full=full)
                result = self.admit_at(seconds=120 * index)
                self.assertEqual(result.decision.state, "hold" if condition else "admit")
                if condition:
                    self.assertIsInstance(result.decision.pressure, admission_records.MemoryPressure)
                    if isinstance(result.decision.pressure, admission_records.MemoryPressure):
                        self.assertEqual(result.decision.pressure.condition, condition)
                    self.assertIsInstance(result.reason, admission_records.HeadAdmissionStatus)
                    if isinstance(result.reason, admission_records.HeadAdmissionStatus):
                        self.assertIn(f"{condition} avg10", admission_records.head_wait_text(result.reason, ZoneInfo("UTC")))
                else:
                    self.assertIsInstance(result.decision.pressure, admission_records.NoPressureHold)


    def test_sccache_anon_is_one_charge_and_missing_or_unreadable_is_zero(self) -> None:
        self.readings_for()
        _ = self.running(100, 12)
        self.readings[100] = admission_records.MeasuredMemory(8 * GIB, anonymous=admission_records.AnonymousRunUse(8 * GIB))
        service = self.builds / "sccache.service"
        service.mkdir(parents=True)
        stat = service / "memory.stat"
        _ = stat.write_text(f"anon {6 * GIB}\nshmem 0\nfile {90 * GIB}\ninactive_file {90 * GIB}\n")
        _ = (service / "memory.current").write_text(str(96 * GIB))
        result = self.admit_at()
        self.assertEqual((result.decision.state, result.decision.charged), ("admit", 12 * GIB))
        view = gate.queue_read().view
        self.assertEqual(len(view.running), 2)
        self.assertEqual(view.waiting[0].reason, result.reason)
        stat.unlink()
        for unreadable in (False, True):
            if unreadable:
                stat.mkdir()
            result = self.admit_at()
            self.assertEqual((result.decision.state, result.decision.charged), ("admit", 12 * GIB))

    def test_sccache_is_charged_but_does_not_prevent_running_alone(self) -> None:
        service = self.builds / "sccache.service"
        service.mkdir(parents=True)
        _ = (service / "memory.stat").write_text("anon 1048576\nshmem 0\ninactive_file 0\n")
        _ = (service / "memory.current").write_text("1048576")
        result = self.pass_for(400, need=22, free=60)
        self.assertEqual((result.decision.state, result.decision.charged), ("admit", 0))
        head = self.head(22)
        row = gate.read_waiter(head)
        row["priority_since"] = NOW_EPOCH
        _ = head.write_text(json.dumps(row))
        result = self.pass_for(300, need=22, free=20)
        self.assertEqual(result.decision.state, "admit")


class PressureAdmissionTests(MemoryQueueFixture):
    pressure: Path = Path()

    @override
    def setUp(self) -> None:
        super().setUp()
        self.pressure = self.root / "pressure"
        _ = cast(object, self.enterContext(patch.dict(os.environ, {
            "BUILDLOG_MEMORY_PRESSURE": str(self.pressure),
            "BUILDLOG_BUILDS_CGROUP": str(self.root / "builds.slice"),
            "BUILDLOG_MEMINFO": str(self.meminfo), "BUILDLOG_PROC": str(self.root / "proc"),
        })))

    def assert_admission(self, held: bool) -> None:
        result = self.pass_for(400, 8, 40)
        self.assertEqual(result.decision.state, "hold" if held else "admit")
        self.assertEqual(isinstance(result.admission, gate.ProposedAdmission), not held)
        if held:
            view = gate.queue_read().view
            self.assertEqual(view.waiting[0].reason, result.reason)

    def test_full_memory_stall_holds_only_above_five(self) -> None:
        for full in (4, 5, 6):
            with self.subTest(full_avg10=full):
                _ = self.pressure.write_text(f"some avg10=0.0 avg60=1.0 total=1\nfull avg10={full} avg60=1.0 total=1\n")
                self.assert_admission(full > 5)

    def test_idle_swap_at_ninety_nine_percent_does_not_hold_low_pressure_admission(self) -> None:
        _ = self.pressure.write_text("full avg10=4.0 avg60=1.0 total=1\nsome avg10=0\n")
        _ = self.meminfo.write_text(
            f"MemAvailable: {40 * GIB // 1024} kB\nMemTotal: {60 * GIB // 1024} kB\n"
            + "SwapTotal: 100 kB\nSwapFree: 1 kB\n")
        policy = admission_records.read_memory_config().policy
        host = gate.read_meminfo(self.meminfo)
        pressure = gate.read_pressure(host, policy=policy)
        result = queue_decision(host.available, host.total, 8 * GIB, [], pressure=pressure)
        self.assertEqual(result.state, "admit")
        self.assertIsInstance(result.pressure, admission_records.NoPressureHold)

    def test_unreadable_pressure_holds_only_until_the_reading_is_repaired(self) -> None:
        self.pressure.unlink()
        self.pressure.mkdir()
        self.assert_admission(True)
        result = self.pass_for(400, 8, 1)
        self.assertEqual(result.decision.state, "hold")
        self.assertIsInstance(result.decision.pressure, admission_records.PressureUnavailable)
        self.pressure.rmdir()
        _ = self.pressure.write_text("some avg10=0\nfull avg10=0\n")
        self.assert_admission(False)


    def test_pressure_is_in_checker_summary_even_with_no_running_step(self) -> None:
        _ = self.pressure.write_text('full avg10=6.0 avg60=1.0 total=1\nsome avg10=0\n')
        result = self.pass_for(400, need=8, free=40)
        self.assertEqual(result.decision.state, "hold")
        assert isinstance(result.decision.pressure, admission_records.MemoryPressure)
        self.assertEqual(result.decision.pressure.full_avg10, 6.0)
        self.assertIn("memory pressure", admission_records.pressure_text(result.decision.pressure))


class LiveMemoryTripwireTests(MemoryQueueFixture):
    record: Path = Path()

    @override
    def setUp(self) -> None:
        _ = cast(object, self.enterContext(patch.dict(os.environ, verify_test_environment(), clear=True)))
        super().setUp()
        self.record = self.root / "expected-live-memory-reads.jsonl"
        (self.root / "proc").mkdir()
        _ = cast(object, self.enterContext(patch.dict(os.environ, {
            "BUILDLOG_LIVE_MEMORY_TRIPWIRE": str(self.record),
            "BUILDLOG_MEMINFO": str(self.meminfo),
        })))

    def refusal(self, reading: str) -> str:
        return (
            f"live memory reading {reading} in a test; "
            + "fake BUILDLOG_MEMINFO and BUILDLOG_MEMORY_PRESSURE (scripts/lint/memory_test_support.py)"
        )

    def assert_record(self, reading: str, *, in_process: bool = True) -> None:
        lines = self.record.read_text().splitlines()
        self.assertEqual(len(lines), 1)
        row = cast(dict[str, object], json.loads(lines[0]))
        self.assertEqual(row["reading"], reading)
        self.assertIsInstance(row["argv"], list)
        arguments = cast(list[object], row["argv"])
        self.assertTrue(arguments)
        self.assertTrue(all(isinstance(argument, str) for argument in arguments))
        self.assertIsInstance(row["pid"], int)
        self.assertGreater(cast(int, row["pid"]), 0)
        if in_process:
            self.assertEqual(row["argv"], sys.argv)
            self.assertEqual(row["pid"], os.getpid())

    def test_default_pressure_refuses_before_reading_and_records_the_process(self) -> None:
        del os.environ["BUILDLOG_MEMORY_PRESSURE"]
        with patch.object(Path, "read_text", side_effect=AssertionError("must refuse before reading memory")):
            with self.assertRaises(gate.LiveMemoryReading) as raised:
                _ = gate.read_pressure(policy=admission_policy_fixture())
        self.assertIsInstance(raised.exception, RuntimeError)
        self.assertEqual(str(raised.exception), self.refusal("/proc/pressure/memory"))
        self.assert_record("/proc/pressure/memory")

    def test_meminfo_and_its_symlink_refuse_before_reading_and_record_the_live_path(self) -> None:
        link = self.root / "live-meminfo"
        link.symlink_to("/proc/meminfo")
        for path in (Path("/proc/meminfo"), link):
            with self.subTest(path=path):
                self.record.unlink(missing_ok=True)
                with patch.object(Path, "read_bytes", side_effect=AssertionError("must refuse before reading memory")):
                    with self.assertRaises(gate.LiveMemoryReading) as raised:
                        _ = gate.read_meminfo(path)
                self.assertEqual(str(raised.exception), self.refusal("/proc/meminfo"))
                self.assert_record("/proc/meminfo")

    def test_live_readings_append_records_without_replacing_earlier_entries(self) -> None:
        del os.environ["BUILDLOG_MEMORY_PRESSURE"]
        with self.assertRaises(gate.LiveMemoryReading):
            _ = gate.read_meminfo(Path("/proc/meminfo"))
        with self.assertRaises(gate.LiveMemoryReading):
            _ = gate.read_pressure(policy=admission_policy_fixture())
        rows = [cast(dict[str, object], json.loads(line)) for line in self.record.read_text().splitlines()]
        self.assertEqual([row["reading"] for row in rows], ["/proc/meminfo", "/proc/pressure/memory"])


    def test_default_pressure_still_returns_pressure_when_tripwire_is_unset_or_empty(self) -> None:
        del os.environ["BUILDLOG_MEMORY_PRESSURE"]
        for setting in (None, ""):
            with self.subTest(tripwire=setting), patch.dict(os.environ):
                if setting is None:
                    del os.environ["BUILDLOG_LIVE_MEMORY_TRIPWIRE"]
                else:
                    os.environ["BUILDLOG_LIVE_MEMORY_TRIPWIRE"] = setting
                # Keep the default-path contract without reading host memory.
                with patch.object(Path, "read_bytes", return_value=b"full avg10=0 total=0\n"):
                    self.assertIsInstance(gate.read_pressure(policy=admission_policy_fixture()), admission_records.Pressure)

    def test_shell_refuses_live_meminfo_or_pressure_and_records_one_reading(self) -> None:
        for reading in ("/proc/meminfo", "/proc/pressure/memory"):
            with self.subTest(reading=reading), AdmissionFixture() as fixture:
                os.environ["BUILDLOG_LIVE_MEMORY_TRIPWIRE"] = str(self.record)
                self.record.unlink(missing_ok=True)
                with self.assertRaises(gate.LiveMemoryReading) as raised:
                    if reading == "/proc/meminfo":
                        _ = gate.read_meminfo(Path(reading))
                    else:
                        with patch.dict(os.environ, {"BUILDLOG_MEMORY_PRESSURE": reading}):
                            _ = gate.read_pressure(policy=admission_policy_fixture())
                reason = str(raised.exception)
                fixture.server.reply_filter = lambda reply: wire.Refused(reason)
                with fixture.serving():
                    result = subprocess.run(
                        ["bash", "-c", 'source "$1"; buildlog_wait_for_memory', "test", str(MEMORY_GATE)],
                        env=memory_gate_shell_environment(), capture_output=True, text=True,
                        check=False, timeout=test_hang_guard.TEST_HANG_GUARD_SECS,
                    )
                self.assertEqual(result.returncode, 2, result.stderr)
                self.assertEqual(result.stdout, "")
                self.assertEqual(result.stderr.strip(), f"memory admission check failed ({self.refusal(reading)}); step refused")
                self.assertNotIn("waiting for memory", result.stderr)
                self.assert_record(reading)


    def test_fake_readings_admit_check_and_queue_without_a_record(self) -> None:
        with patch.dict(os.environ, fake_memory_readings(self.root)):
            result = self.pass_for(400, need=8, free=40)
            self.assertEqual(result.decision.state, "admit")
            self.assertIsInstance(result.admission, gate.ProposedAdmission)
            view = gate.queue_read().view
            self.assertEqual(len(view.waiting), 1)
            reason = view.waiting[0].reason
            self.assertIsInstance(reason, admission_records.HeadAdmissionStatus)
            if isinstance(reason, admission_records.HeadAdmissionStatus):
                self.assertEqual(reason.decision.state, "admit")
        self.assertFalse(self.record.exists() and self.record.read_text())

    def test_queue_propagates_live_memory_refusals(self) -> None:
        _ = self.meminfo.write_text(f"MemTotal: {60 * GIB // 1024} kB\nMemAvailable: {60 * GIB // 1024} kB\n")
        for variable, reading in (("BUILDLOG_MEMINFO", "/proc/meminfo"),
                                  ("BUILDLOG_MEMORY_PRESSURE", "/proc/pressure/memory")):
            with self.subTest(variable=variable), patch.dict(os.environ):
                os.environ[variable] = reading
                self.record.unlink(missing_ok=True)
                with self.assertRaises(gate.LiveMemoryReading) as raised:
                    _ = gate.queue_read()
                self.assertEqual(str(raised.exception), self.refusal(reading))
                self.assert_record(reading)

    def test_unwritable_record_keeps_the_named_refusal_in_direct_and_queue_calls(self) -> None:
        _ = self.meminfo.write_text(f"MemTotal: {60 * GIB // 1024} kB\nMemAvailable: {60 * GIB // 1024} kB\n")
        record = self.root / "missing-directory" / "tripwire.jsonl"
        for variable, reading in (("BUILDLOG_MEMINFO", "/proc/meminfo"),
                                  ("BUILDLOG_MEMORY_PRESSURE", "/proc/pressure/memory")):
            with patch.dict(os.environ, {"BUILDLOG_LIVE_MEMORY_TRIPWIRE": str(record), variable: reading}):
                with self.subTest(reading=reading, caller="direct"):
                    with self.assertRaises(gate.LiveMemoryReading) as raised:
                        gate.check_memory_reading(Path(reading))
                    self.assertEqual(str(raised.exception), self.refusal(reading))
                with self.subTest(reading=reading, caller="projection"):
                    with self.assertRaises(gate.LiveMemoryReading) as raised:
                        _ = gate.queue_read()
                    self.assertEqual(str(raised.exception), self.refusal(reading))


class StrictHeadRoomTests(MemoryQueueFixture):
    @override
    def setUp(self) -> None:
        super().setUp()
        _ = cast(object, self.enterContext(patch.dict(os.environ, {
            **fake_memory_readings(self.root),
        })))
        _ = self.enterContext(patch.object(time, "time", return_value=NOW.timestamp()))
        _ = self.meminfo.write_text(f"MemAvailable: {60 * GIB // 1024} kB\nMemTotal: {60 * GIB // 1024} kB\n")

    def strict_head(self, need: float = 11.5, *, priority: float = NOW_EPOCH) -> Path:
        path = self.waiter(300, NOW.timestamp() - 2400, "/tmp/head", "head", need)
        row = cast(admission_records.Waiter, json.loads(path.read_text()))
        row.update(priority_since=priority, label="head nextest")
        _ = path.write_text(json.dumps(row))
        return path


    def test_fitting_strict_head_keeps_its_place_when_younger_polls_first(self) -> None:
        for need, free in ((4, 60), (5, 60), (4, 21)):
            with self.subTest(need=need, free=free):
                directory = gate.admission_dir(self.root)
                for pattern in ("*.waiting", "*.reservation"):
                    for path in directory.glob(pattern):
                        path.unlink()
                _ = self.running(100, 10, age=30)
                self.readings[100] = admission_records.MeasuredMemory(10 * GIB, anonymous=admission_records.AnonymousRunUse(10 * GIB))
                _ = self.strict_head(8)
                _ = self.waiter(400, NOW.timestamp() - 60, "/tmp/younger", "younger", need)
                result = self.pass_for(pid=400, need=need, free=free)
                self.assertEqual(result.decision.state, "hold")
                self.assertEqual(result.reason, admission_records.StartSpacingWait(NOW_EPOCH + 5))
                self.assertEqual(gate.queue_view().waiting[-1].reason, result.reason)
                self.assertEqual(gate.explain_queue().line.steps[-1].waiter.reason, result.reason)
                self.assertIsInstance(gate.blocker_identity(result.blocker,
            [row for _, row in gate.reservation_rows(gate.admission_dir(self.root))],
            gate.process_table(self.root / "proc"), self.root / "proc"), gate.NoSingleBlocker)
                self.assertEqual(self.pass_for(pid=300, need=8, free=free).decision.state, "admit")

    def test_pressure_and_missing_memory_do_not_admit_a_younger_run(self) -> None:
        _ = self.running(100, 20, age=30)
        _ = self.strict_head()
        pressure = self.root / "pressure"
        _ = pressure.write_text("full avg10=11\nsome avg10=0\n")
        result = self.pass_for(pid=400, need=2, free=60)
        self.assertEqual(result.decision.state, "hold")
        self.assertEqual(result.decision.pressure, admission_records.MemoryPressure(11, condition="full"))
        self.meminfo.unlink()
        self.assertTrue(all(isinstance(step.reason.cause if isinstance(step.reason, admission_records.HeadAdmissionStatus) else step.reason, admission_records.ReadingUnavailable) for step in gate.queue_view().waiting))

    def test_room_is_taken_in_queue_order_before_a_younger_polls(self) -> None:
        _ = self.running(100, 11.1, age=30)
        _ = self.strict_head()
        _ = self.waiter(400, NOW_EPOCH - 120, "/tmp/older", "older", 5)
        self.processes[500] = "young"
        _ = self.waiter(500, NOW_EPOCH - 60, "/tmp/young", "young", 5)
        result = self.pass_for(pid=500, need=5, free=25)
        self.assertEqual(result.decision.state, "hold")
        self.assertEqual(result.reason, admission_records.BehindHead("older", NOW_EPOCH - 120, "session-400"))
        self.assertEqual(gate.queue_view().waiting[-1].reason, result.reason)
        self.assertEqual(gate.explain_queue().line.steps[-1].waiter.reason, result.reason)
        self.assertIsInstance(gate.blocker_identity(result.blocker,
            [row for _, row in gate.reservation_rows(gate.admission_dir(self.root))],
            gate.process_table(self.root / "proc"), self.root / "proc"), gate.NoSingleBlocker)
        self.assertEqual(self.pass_for(pid=300, need=11.5, free=30).decision.state, "admit")


class OrderedAdmissionTests(MemoryQueueFixture):
    @override
    def setUp(self) -> None:
        super().setUp()
        environment = fake_memory_readings(self.root)
        environment.update({"BUILDLOG_MEMINFO": str(self.meminfo)})
        _ = cast(object, self.enterContext(patch.dict(os.environ, environment)))
        _ = self.enterContext(patch.object(time, "time", return_value=NOW.timestamp()))
        self.processes[500] = "younger"
        _ = self.meminfo.write_text(f"MemAvailable: {24 * GIB // 1024} kB\nMemTotal: {60 * GIB // 1024} kB\n")

    def scenario(self, older_need: float, younger_need: float) -> tuple[Path, Path]:
        _ = self.running(100, 5.8)
        return (self.waiter(400, NOW_EPOCH - 120, "/tmp/berth", "berth", older_need),
                self.waiter(500, NOW_EPOCH - 60, "/tmp/handler", "handler", younger_need))

    def test_younger_poll_keeps_room_for_the_protected_head(self) -> None:
        _ = self.scenario(2.9, 3)
        result = self.pass_for(500, need=3, free=12)
        self.assertEqual(result.decision.state, "hold")
        self.assertEqual(result.reason, admission_records.StartSpacingWait(NOW_EPOCH + 5))
        self.assertEqual(self.pass_for(400, need=2.9, free=12).decision.state, "admit")

    def test_older_smaller_step_gets_room_before_the_younger_step(self) -> None:
        _ = self.scenario(1, 4)
        self.assertEqual(self.pass_for(500, need=4, free=10).decision.state, "hold")
        self.assertEqual(self.pass_for(400, need=1, free=10).decision.state, "admit")


    def test_one_snapshot_agrees_in_check_queue_explain_blocker_and_shell(self) -> None:
        _ = self.scenario(100, 3)
        result = self.pass_for(500, need=3, free=12)
        self.assertEqual(result.decision.state, "hold")
        self.assertIsInstance(result.reason, admission_records.BehindHead)
        read = gate.queue_read()
        self.assertEqual(read.view.waiting[-1].reason, result.reason)
        self.assertEqual(read.explanation.line.steps[-1].waiter.reason, result.reason)
        self.assertIsInstance(gate.blocker_identity(result.blocker,
            [row for _, row in gate.reservation_rows(gate.admission_dir(self.root))],
            gate.process_table(self.root / "proc"), self.root / "proc"), gate.NoSingleBlocker)
        self.assertEqual(queue_view.reason_phrase(result.reason, read.view.waiting), "behind #1")


class QueueApiTests(MemoryQueueFixture):
    @override
    def setUp(self) -> None:
        super().setUp()
        _ = cast(object, self.enterContext(patch.dict(os.environ, {
            "BUILDLOG_MEMINFO": str(self.meminfo), "BUILDLOG_PROC": str(self.root / "proc"),
            "NOTIFIER_SESSIONS_DIR": str(self.root / "sessions"),
        })))
        _ = os.environ.pop(admission_records.BUILDLOG_UNIT, None)
        self.processes[500] = "third"
        _ = self.enterContext(patch.object(time, "time", return_value=NOW.timestamp()))
        _ = self.meminfo.write_text(f"MemAvailable: {int(23.1 * GIB) // 1024} kB\nMemTotal: {60 * GIB // 1024} kB\n")

    def queue(self) -> tuple[Path, Path, Path]:
        return (self.waiter(300, NOW.timestamp() - 2400, "/tmp/clone88ci", "clone88ci"),
                self.waiter(400, NOW.timestamp() - 300, "/tmp/warmup-tree", "warmup"),
                self.waiter(500, NOW.timestamp() - 60, "/tmp/third", "third"))


    def test_queue_identity_skips_unusable_names_before_the_environment_and_registry(self) -> None:
        from scripts.message import session_records

        for session, saved, exported, expected in (
            ("", "unregistered session", "environment caller", "environment caller"),
            ("fixture", "unregistered session", "", "registry caller"),
            ("", "$CALLER", "—", "registry caller"),
        ):
            with self.subTest(session=session, saved=saved), \
                    patch.object(session_records, "read_registry", return_value=session_records.RegistryRead((), ())), \
                    patch.object(gate, "environment_values", return_value={
                        "CODEX_THREAD_ID": "fixture", "CLAUDE_SESSION_NAME": exported}):
                reader = gate.QueueIdentityReader({123: gate.ProcessIdentity(1, "start")}, self.root / "proc")
                reader.names["fixture"] = "registry caller"
                identity = reader.identity(123, {"start_time": "start", "session_id": session, "session_name": saved,
                                                "step": "nextest", "folder": "/private/widget"})
                self.assertEqual((identity["session_id"], identity["session_name"]), ("fixture", expected))

    def test_waiter_identity_reads_the_unit_override_without_changing_the_session(self) -> None:
        with patch.dict(os.environ, {admission_records.BUILDLOG_UNIT: "queue-unit", "CODEX_THREAD_ID": "showrunner"}):
            identity = admission_records.waiter_identity("gate", "tree", admission_records.request_owner("tree"))
            self.assertEqual(identity.get("unit"), "queue-unit")
            self.assertEqual(identity["session_id"], "showrunner")
            self.assertEqual(gate.waiter_unit_name(identity), "queue-unit")

    def test_waiter_identity_keeps_the_bare_step_and_caller_identity(self) -> None:
        with patch.dict(os.environ, {"CODEX_THREAD_ID": "worker-id", "CLAUDE_CODE_SESSION_ID": "parent-id",
                                     "CLAUDE_SESSION_NAME": "recorded-name"}), \
             patch("os.getcwd", return_value="/tmp/hana-tree"):
            for step in ("nextest", "clippy", "mend", "doc"):
                with self.subTest(step=step):
                    self.assertEqual(admission_records.waiter_identity(step, "hana-tree", admission_records.request_owner("hana-tree")), {
                        "session_id": "worker-id", "session_name": "recorded-name",
                        "step": step, "folder": "/tmp/hana-tree",
                    })


    def test_queue_memory_hold_carries_threshold_and_its_parts(self) -> None:
        _ = self.running(100, 5, age=0)
        _ = self.waiter(300, NOW_EPOCH - 60, "/tmp/head", "head", 7)
        _ = self.waiter(400, NOW_EPOCH - 30, "/tmp/follower", "follower", 3)
        result = self.pass_for(300, need=7, free=8)
        reason = result.reason
        assert isinstance(reason, admission_records.HeadAdmissionStatus)
        self.assertEqual((reason.need, reason.available), (7 * GIB, 8 * GIB))
        self.assertEqual((reason.decision.threshold, reason.decision.promised, reason.decision.reserve),
                         (14 * GIB, 4 * GIB, 3 * GIB))
        self.assertEqual(reason.decision.threshold,
                         reason.need + reason.decision.promised + reason.decision.reserve)
        self.assertEqual(gate.queue_view().waiting[0].reason, reason)
        follower = gate.queue_view().waiting[1]
        self.assertEqual(follower.reason, admission_records.BehindHead("head", NOW_EPOCH - 60, "session-300"))

    def test_behind_head_carries_head_identity_and_unmatched_name(self) -> None:
        _ = self.running(100, 3)
        for name, expected_name in (("clone88ci", "clone88ci"), ("", "clone88ci")):
            with self.subTest(recorded_name=name):
                _ = self.waiter(300, NOW.timestamp() - 2400, "/tmp/clone88ci", name, need=100)
                _ = self.waiter(400, NOW.timestamp() - 300, "/tmp/warmup-tree", "warmup")
                view = gate.queue_view()
                self.assertEqual(view.waiting[1].reason, admission_records.BehindHead(
                    head_name=expected_name, joined_at=NOW.timestamp() - 2400, head_session_id="session-300"))

    def test_view_counts_measured_use_after_ramp_and_keeps_the_head(self) -> None:
        _ = self.running(100, 12)
        _ = self.running(200, 11.5)
        _ = self.queue()
        with patch("subprocess.run", side_effect=AssertionError("no subprocess")), \
             patch("time.sleep", side_effect=AssertionError("no wait")), \
             patch.object(gate, "process_table", wraps=gate.process_table) as read:
            view = gate.queue_view()
        self.assertEqual(read.call_count, 1)
        self.assertEqual((view.promised, sum(step.promise for step in view.running)), (int(20.5 * GIB), int(23.5 * GIB)))
        self.assertCountEqual([step.measured for step in view.running],
                              [admission_records.MeasuredMemory(GIB, anonymous=admission_records.AnonymousRunUse(GIB), promise=admission_records.LifetimePromise(12 * GIB),
                                  anonymous_source=admission_records.ScopeSource(self.root / "fixture-anonymous-100", frozenset())),
                               admission_records.MeasuredMemory(2 * GIB, anonymous=admission_records.AnonymousRunUse(2 * GIB),
                                  promise=admission_records.LifetimePromise(int(11.5 * GIB)), anonymous_source=admission_records.ScopeSource(self.root / "fixture-anonymous-200", frozenset()))])
        self.assertEqual(view.waiting[0].session_name, "clone88ci")
        self.assertIsInstance(view.waiting[0].reason, admission_records.HeadAdmissionStatus)
        self.assertEqual(cast(admission_records.HeadAdmissionStatus, view.waiting[0].reason).decision.state, "hold")
        self.assertTrue(all(isinstance(row.reason, admission_records.BehindHead) for row in view.waiting[1:]))


    def test_missing_meminfo_is_a_reading_unavailable_reason(self) -> None:
        _ = self.queue()
        self.meminfo.unlink()
        self.assertTrue(all(isinstance(row.reason.cause if isinstance(row.reason, admission_records.HeadAdmissionStatus) else row.reason, admission_records.ReadingUnavailable) for row in gate.queue_view().waiting))

    def test_pressure_blocks_the_head_and_the_follower_names_it(self) -> None:
        _ = self.waiter(300, NOW.timestamp() - 540, "/tmp/head", "head")
        pressure = self.root / "pressure"
        _ = pressure.write_text("full avg10=11.0 avg60=1.0 total=1\nsome avg10=0\n")
        with patch.dict(os.environ, {"BUILDLOG_MEMORY_PRESSURE": str(pressure)}):
            result = self.pass_for(400, need=1, free=40)
            self.assertEqual(result.decision.state, "hold")
            self.assertEqual(result.decision.pressure, admission_records.MemoryPressure(11, condition="full"))
            self.assertIsInstance(gate.queue_view().waiting[0].reason, admission_records.HeadAdmissionStatus)
        self.assertEqual(result.reason, admission_records.BehindHead("head", NOW_EPOCH - 540, "session-300"))

    def test_head_names_the_free_memory_shortfall(self) -> None:
        _ = self.running(100, 1)
        _ = self.head(15.1)
        result = self.pass_for(pid=300, need=15.1, free=18)
        self.assertEqual(result.decision.state, "hold")
        self.assertEqual(gate.queue_view().waiting[0].reason, result.reason)
        assert isinstance(result.reason, admission_records.HeadAdmissionStatus)
        self.assertAlmostEqual(result.decision.threshold / GIB, 18.1)
        self.assertFalse(result.decision.free_passes)
        self.assertNotIn("budget", admission_records.head_wait_text(result.reason, ZoneInfo("America/New_York")))

    def test_removed_head_row_releases_younger_steps_to_normal_limits(self) -> None:
        path = self.head(19.3)
        self.assertEqual(self.pass_for(400, need=1, free=40).decision.state, "hold")
        path.unlink()
        younger = self.pass_for(400, need=1, free=21.9)
        self.assertEqual(younger.decision.state, "admit")
        self.assertIsInstance(younger.decision.order_hold, admission_records.NoOrderHold)

    def test_psi_11_holds_a_drained_head_without_releasing_younger_steps(self) -> None:
        _ = self.head(19.3)
        self.assertEqual(self.pass_for(400, need=1, free=40).decision.state, "hold")
        pressure = self.root / "pressure"
        _ = pressure.write_text("full avg10=11.0 avg60=1.0 total=1\nsome avg10=0\n")
        with patch.dict(os.environ, {"BUILDLOG_MEMORY_PRESSURE": str(pressure)}):
            head = self.pass_for(pid=300, need=19.3, free=21.9)
            self.assertEqual(head.decision.state, "hold")
            view = gate.queue_view()
            follower, = gate.explain_queue().line.steps
            self.assertEqual(view.waiting[0].reason, head.reason)
        self.assertIsInstance(head.reason, admission_records.HeadAdmissionStatus)
        self.assertIsInstance(view.waiting[1].reason, admission_records.BehindHead)
        self.assertEqual(follower.decision.pressure, admission_records.MemoryPressure(11.0, 0.0, condition="full"))


    def test_head_hold_survives_rising_free_memory_and_falling_measured_use(self) -> None:
        _ = self.running(100, 12)
        self.readings[100] = admission_records.MeasuredMemory(3 * GIB, anonymous=admission_records.AnonymousRunUse(3 * GIB))
        path = self.head(19.3)
        row = gate.read_waiter(path)
        row["priority_since"] = NOW_EPOCH
        _ = path.write_text(json.dumps(row))
        first = self.pass_for(400, need=1, free=20)
        self.assertEqual(first.decision.state, "hold")
        self.readings[100] = admission_records.MeasuredMemory(0, anonymous=admission_records.AnonymousRunUse(0))
        second = self.pass_for(400, need=1, free=21.9)
        self.assertEqual(second.decision.state, "hold")
        view = gate.queue_view()
        reason = view.waiting[0].reason
        assert isinstance(reason, admission_records.HeadAdmissionStatus)
        self.assertEqual(admission_records.head_wait_text(reason, ZoneInfo("America/New_York")), "head: needs 19.3 GiB; room 6.9 GiB")
        self.assertIsInstance(view.waiting[1].reason, admission_records.BehindHead)


    def test_drained_head_starts_below_memory_floor_and_a_younger_check_cannot_take_its_place(self) -> None:
        running = self.running(100, 12)
        self.readings[100] = admission_records.MeasuredMemory(3 * GIB, anonymous=admission_records.AnonymousRunUse(3 * GIB))
        path = self.head(19.3)
        row = gate.read_waiter(path)
        row["priority_since"] = NOW_EPOCH
        _ = path.write_text(json.dumps(row))
        self.assertEqual(self.pass_for(400, need=10.8, free=20).decision.state, 'hold')
        running.unlink()
        younger = self.pass_for(400, need=10.8, free=21.9)
        self.assertEqual(younger.decision.state, 'hold')
        view = gate.queue_view()
        self.assertIsInstance(view.waiting[0].reason, admission_records.HeadAdmissionStatus)
        self.assertEqual(cast(admission_records.HeadAdmissionStatus, view.waiting[0].reason).decision.state, 'admit')
        self.assertEqual(view.waiting[1].reason, admission_records.StartSpacingWait(NOW_EPOCH + 5))
        head = self.pass_for(pid=300, need=19.3, free=21.9)
        self.assertLess(int(21.9 * GIB), head.decision.threshold)
        self.assertIsInstance(head.admission, gate.ProposedAdmission)


class ProgressKeepAsideTests(unittest.TestCase):
    @staticmethod
    def executable(proc: Path, pid: int, program: str = "verify") -> None:
        link = proc / str(pid) / "exe"
        link.unlink(missing_ok=True)
        link.symlink_to(f"/fixture/bin/{program}")

    @staticmethod
    def reservation(step: str = "build", *, identity: str = "step", need: int = 10 * GIB) -> admission_records.Reservation:
        return {**fixture_reservation(100, need), "step": step, "reservation_id": identity,
                "build_run": LiveBuildRun(50, "50", 100)}

    @staticmethod
    def profile(phase: str, peak: int) -> progress.ProgressProfile:
        return progress.ProgressProfile((progress.PhaseProfile(phase, (peak,) * 20),))

    @staticmethod
    def inputs(rows: tuple[admission_records.Reservation, ...], readings: tuple[admission_records.MeasuredMemory, ...]) -> admission_records.QueueInputs:
        return admission_records.QueueInputs([], tuple(admission_records.RunningStep("session", "fixture", row["step"],
            row["worktree"], row["need"], reading, pid=row["pid"], run=LiveBuildRun(50, "50", 100))
            for row, reading in zip(rows, readings, strict=True)), rows,
            admission_records.HostMemory(30 * GIB, 60 * GIB), admission_records.NO_PRESSURE_HOLD, admission_records.ReadyToStart(),
            100)

    def test_the_user_readings_keep_nothing_extra_until_the_peak_enters_the_window(self) -> None:
        row = self.reservation()
        low, high = GIB // 10, 49 * GIB // 10
        profile = progress.ProgressProfile((progress.PhaseProfile("build:1",
            (low,) * 16 + (high,) + (low,) * 3),))
        kept: list[int] = []
        policy = admission_policy_fixture()
        for done, use in ((0, low), (20, low), (40, low), (60, low), (80, high), (100, low)):
            reading = admission_records.MeasuredMemory(20 * GIB, swap_bytes=7 * GIB,
                anonymous=admission_records.AnonymousRunUse(use))
            adjusted = gate.progress_memory(row, reading, gate.AttributedStepUse(reading.anonymous, True),
                progress.ProgressCounter("build:1", done, 100), profile, policy)
            room = gate.inputs_room(self.inputs((row,), (adjusted,)), policy)
            assert isinstance(room, admission_records.MemoryRoom)
            kept.append(room.kept)
            self.assertEqual(room.used, use)
        self.assertEqual(kept, [0, 0, 0, high - low, 0, 0])

    def test_progress_window_keeps_the_recorded_build_headroom(self) -> None:
        row = self.reservation()
        row["queue_waiter"] = {"pid": 100, "start_time": "100", "need": row["need"], "since": 0,
            "need_basis": gate.need_basis_record(admission_records.ShapeLargest(1, factor=admission_records.DevSizeHeadroom(1.25, GIB // 2)))}
        reading = admission_records.MeasuredMemory(4 * GIB, anonymous=admission_records.AnonymousRunUse(GIB))
        adjusted = gate.progress_memory(row, reading, gate.AttributedStepUse(reading.anonymous, True),
            progress.ProgressCounter("build:1", 80, 100), self.profile("build:1", 4 * GIB), admission_policy_fixture())
        self.assertEqual(gate.reservation_need(row, adjusted), 11 * GIB // 2)

    def test_filter_order_reuses_the_same_progress_history(self) -> None:
        first = self.reservation("nextest")
        first["filters"] = ["test(z)", "test(a)"]
        second: admission_records.Reservation = {**first, "filters": list(reversed(first["filters"]))}
        self.assertEqual(gate.reservation_profile_key(first, "host"), gate.reservation_profile_key(second, "host"))

    def test_a_late_merge_gate_profile_lowers_only_the_remaining_keep_aside(self) -> None:
        row = self.reservation("gate", need=4 * GIB)
        reading = admission_records.MeasuredMemory(9 * GIB, swap_bytes=5 * GIB,
            anonymous=admission_records.AnonymousRunUse(GIB))
        adjusted = gate.progress_memory(row, reading, gate.AttributedStepUse(reading.anonymous, True),
            progress.ProgressCounter("suites:1", 8, 10), self.profile("suites:1", 3 * GIB // 2),
            admission_policy_fixture())
        room = gate.inputs_room(self.inputs((row,), (adjusted,)), admission_policy_fixture())
        assert isinstance(room, admission_records.MemoryRoom)
        self.assertEqual(room.used, GIB)
        self.assertEqual(room.kept, GIB // 2)
        self.assertEqual(gate.reservation_need(row, reading), 4 * GIB)
        self.assertEqual(row["need"], 4 * GIB)
        text = gate.progress_text(adjusted)
        self.assertIn("suites:1, 80.0% done", text)
        self.assertIn("need 1.5 GiB", text)
        self.assertIn("highest anonymous use in the next 20.0%", text)

    def test_progress_text_rounds_down_until_the_counter_is_complete(self) -> None:
        for done, total, expected in (
            (835, 836, "99.8%"), (836, 836, "100.0%"),
            (10**18 - 1, 10**18, "99.9%"), (0, 836, "0.0%"),
        ):
            with self.subTest(done=done, total=total):
                reading = admission_records.ProgressAdjustedMemory(GIB,
                    counter=progress.ProgressCounter("build:1", done, total),
                    window=progress.NoMatchingProfile("private fixture"), remaining_need=GIB)
                self.assertIn(f"build:1, {expected} done", gate.progress_text(reading))

    def test_gate_profiles_separate_types_and_share_test_only_copies(self) -> None:
        first = self.reservation("gate")
        first["shape"] = gate.merge_gate_shape(["gate"])
        second: admission_records.Reservation = {**first, "worktree": "/another/gate"}
        nightly: admission_records.Reservation = {**second, "shape": gate.merge_gate_shape(["gate", "--type-dirs", "scripts"])}

        self.assertEqual(gate.reservation_profile_key(first, "host"),
                         gate.reservation_profile_key(second, "host"))
        self.assertNotEqual(gate.reservation_profile_key(second, "host"),
                            gate.reservation_profile_key(nightly, "host"))

    def test_missing_progress_or_anonymous_use_keeps_the_full_need(self) -> None:
        row = self.reservation()
        counter = progress.ProgressCounter("build:1", 80, 100)
        profile = self.profile("build:1", GIB)
        cases = (
            (progress.NoCounter(), profile, admission_records.AnonymousRunUse(2 * GIB), 8 * GIB),
            (counter, progress.NoMatchingProfile(), admission_records.AnonymousRunUse(2 * GIB), 8 * GIB),
            (progress.ProgressCounter("build:2", 0, 100), profile, admission_records.AnonymousRunUse(2 * GIB), 8 * GIB),
            (counter, profile, admission_records.RunUseUnavailable("anonymous counter missing"), 10 * GIB),
        )
        for current, history, use, kept in cases:
            with self.subTest(counter=current, history=history, use=use):
                reading = admission_records.MeasuredMemory(20 * GIB, anonymous=use)
                adjusted = gate.progress_memory(row, reading, gate.AttributedStepUse(use, True),
                    current, history, admission_policy_fixture())
                self.assertEqual(gate.reservation_need(row, adjusted), 10 * GIB)
                room = gate.inputs_room(self.inputs((row,), (adjusted,)), admission_policy_fixture())
                assert isinstance(room, admission_records.MemoryRoom)
                self.assertEqual(room.kept, kept)

    def test_incomplete_process_memory_keeps_the_accepted_need_with_a_profile(self) -> None:
        row = self.reservation("gate", need=4 * GIB)
        with tempfile.TemporaryDirectory() as directory:
            proc = Path(directory)
            write_process(proc, 100, GIB)
            write_process(proc, 101, GIB, parent=100)
            status = proc / "101" / "status"
            _ = status.write_text("RssAnon: 1048576 kB\nRssShmem: 0 kB\n")
            reading = gate.process_memory({100, 101}, proc)
        self.assertEqual(reading.anonymous, admission_records.AnonymousRunUse(GIB))
        source = reading.anonymous_source
        assert isinstance(source, admission_records.ProcessSource)
        self.assertTrue(source.memory_read_incomplete)
        adjusted = gate.progress_memory(row, reading, gate.AttributedStepUse(reading.anonymous, True),
            progress.ProgressCounter("suites:1", 80, 100), self.profile("suites:1", 3 * GIB // 2),
            admission_policy_fixture())
        self.assertEqual(gate.reservation_need(row, adjusted), row["need"])
        self.assertIsInstance(adjusted.window, progress.NoMatchingProfile)

    def test_progress_history_skips_incomplete_process_memory(self) -> None:
        with AdmissionFixture() as fixture:
            owner = fixture.proc.spawn(used=GIB)
            request = fixture.request(step="gate", owner=owner, need=4 * GIB)
            sidecar = fixture.root / "gate.cgroup"
            _ = sidecar.write_text("")
            child = owner.pid + 1_000_000
            write_process(fixture.proc.path, child, GIB, parent=owner.pid)
            _ = only_admitted(fixture.server.handle_request(replace(request, sidecar=str(sidecar))))
            status = fixture.proc.path / str(child) / "status"
            complete = status.read_text()
            _ = status.write_text("RssAnon: 1048576 kB\nRssShmem: 0 kB\n")
            incomplete = progress.ProgressCounter("suites:1", 20, 100)
            progress.publish_counter(sidecar, incomplete)
            _ = fixture.run_pass()
            history = fixture.server.progress_history
            self.assertEqual(list(history.root.glob("*/*.active")), [])

            _ = status.write_text(complete)
            observed = progress.ProgressCounter("suites:1", 80, 100)
            progress.publish_counter(sidecar, observed)
            _ = fixture.run_pass()
            path, = history.root.glob("*/*.active")
            profile = progress.read_profile_record(path)
            assert isinstance(profile, progress.RecordedProfile)
            phase, = profile.profile.phases
            self.assertEqual(phase.bins[progress.bin_index(incomplete.percent)], progress.UnmeasuredBin())
            self.assertEqual(phase.bins[progress.bin_index(observed.percent)], 2 * GIB)

    def test_unreadable_child_stat_blocks_the_profile_and_history(self) -> None:
        with AdmissionFixture() as fixture:
            owner = fixture.proc.spawn(used=GIB)
            request = fixture.request(step="gate", owner=owner, need=4 * GIB)
            sidecar = fixture.root / "gate.cgroup"
            _ = sidecar.write_text("")
            child = owner.pid + 1_000_000
            write_process(fixture.proc.path, child, GIB, parent=owner.pid)
            grant = only_admitted(fixture.server.handle_request(replace(request, sidecar=str(sidecar))))
            stat = fixture.proc.path / str(child) / "stat"
            complete = stat.read_text()
            stat.unlink()
            counter = progress.ProgressCounter("suites:1", 80, 100)
            progress.publish_counter(sidecar, counter)
            history = fixture.server.progress_history
            with patch.object(history, "matching", return_value=self.profile(counter.phase, GIB)):
                self.assertEqual(self.current_service_need(fixture), grant.need)
                self.assertEqual(list(history.root.glob("*/*.active")), [])

                _ = stat.write_text(complete)
                self.assertLess(self.current_service_need(fixture), grant.need)
            path, = history.root.glob("*/*.active")
            profile = progress.read_profile_record(path)
            assert isinstance(profile, progress.RecordedProfile)
            phase, = profile.profile.phases
            self.assertEqual(phase.bins[progress.bin_index(counter.percent)], 2 * GIB)

    def test_child_start_during_fast_tree_read_keeps_the_need_and_skips_history(self) -> None:
        with AdmissionFixture() as fixture:
            owner = fixture.fixture_owner(100, "owner")
            proc = fixture.proc.path
            write_process(proc, owner.pid, GIB, start=owner.start_time)
            request = fixture.request(step="gate", owner=owner, need=4 * GIB)
            sidecar = fixture.root / "gate.cgroup"
            _ = sidecar.write_text("")
            grant = only_admitted(fixture.server.handle_request(replace(request, sidecar=str(sidecar))))
            counter = progress.ProgressCounter("suites:1", 80, 100)
            progress.publish_counter(sidecar, counter)
            history = fixture.server.progress_history
            read_samples = gate.read_process_samples

            def start_child(pids: Iterable[int], root: Path) -> dict[int, str | OSError]:
                samples = read_samples(pids, root)
                write_process(proc, 101, 2 * GIB, parent=owner.pid)
                return samples

            with patch.object(history, "matching", return_value=self.profile(counter.phase, 2 * GIB)):
                with patch.object(gate, "read_process_samples", side_effect=start_child):
                    self.assertEqual(self.current_service_need(fixture), grant.need)
                    self.assertEqual(list(history.root.glob("*/*.active")), [])
                self.assertLess(self.current_service_need(fixture), grant.need)
            path, = history.root.glob("*/*.active")
            profile = progress.read_profile_record(path)
            assert isinstance(profile, progress.RecordedProfile)
            phase, = profile.profile.phases
            self.assertEqual(phase.bins[progress.bin_index(counter.percent)], 3 * GIB)

    def test_invalid_vm_rss_keeps_the_need_and_skips_history(self) -> None:
        with AdmissionFixture() as fixture:
            owner = fixture.fixture_owner(100, "owner")
            proc = fixture.proc.path
            write_process(proc, owner.pid, GIB, start=owner.start_time)
            request = fixture.request(step="gate", owner=owner, need=4 * GIB)
            sidecar = fixture.root / "gate.cgroup"
            _ = sidecar.write_text("")
            grant = only_admitted(fixture.server.handle_request(replace(request, sidecar=str(sidecar))))
            counter = progress.ProgressCounter("suites:1", 80, 100)
            progress.publish_counter(sidecar, counter)
            history = fixture.server.progress_history
            status = proc / str(owner.pid) / "status"
            complete = status.read_text()

            with patch.object(history, "matching", return_value=self.profile(counter.phase, 2 * GIB)):
                for rss in ("VmRSS:", "VmRSS: invalid kB", "VmRSS: -1 kB", "VmRSS: 1 B"):
                    with self.subTest(rss=rss):
                        _ = status.write_text(rss + "\n" + complete.split("\n", 1)[1])
                        self.assertEqual(self.current_service_need(fixture), grant.need)
                        self.assertEqual(list(history.root.glob("*/*.active")), [])
                _ = status.write_text(complete)
                self.assertLess(self.current_service_need(fixture), grant.need)
            path, = history.root.glob("*/*.active")
            profile = progress.read_profile_record(path)
            assert isinstance(profile, progress.RecordedProfile)
            phase, = profile.profile.phases
            self.assertEqual(phase.bins[progress.bin_index(counter.percent)], GIB)

    def test_wave_without_maximum_keeps_the_accepted_need(self) -> None:
        row = self.reservation("gate")
        policy = admission_policy_fixture()
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "step.json"
            self.assertEqual(gate.reservation_peak_history(row, gate.read_peak_sample(path), 200, policy),
                             (0, admission_records.NoPeakRecorded()))
            _ = path.with_suffix(".wave").write_text(f"{row['need']} 100\n")
            samples = gate.read_peak_sample(path)
        self.assertEqual(gate.reservation_peak_history(row, samples, 200, policy),
                         (0, admission_records.PeakFileUnreadable(row["need"])))

    def test_legacy_test_steps_use_the_current_peak_hold(self) -> None:
        policy = replace(admission_policy_fixture(),
                         peak_hold=admission_records.PeakHold(1500, {"gate": 180, "test-affected": 90}))
        need = 4 * GIB
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "step.json"
            write_peak(path, need, 100)
            samples = gate.read_peak_sample(path)
        for step, hold in (("merge-gate", 180), ("targeted-test", 90)):
            with self.subTest(step=step):
                row = self.reservation(step, need=need)
                peak, history = gate.reservation_peak_history(row, samples, 99 + hold, policy)
                self.assertEqual(peak, need)
                assert isinstance(history, admission_records.PeakSoFar)
                self.assertTrue(history.near_peak_is_fresh)
                self.assertEqual(gate.reservation_peak_history(row, samples, 100 + hold, policy),
                                 (0, admission_records.PeakDecayed(0, need, 100, 100 + hold, False)))

    def test_test_steps_use_the_peak_after_decay_until_compilation_resumes(self) -> None:
        row = self.reservation("merge-gate", need=46 * GIB // 10)
        use = 3 * GIB // 10
        peak = 4 * GIB // 10
        low_need = math.ceil(peak * 1.2)
        scope = Path("/fixture/builds.slice/test.scope")
        reading = admission_records.MeasuredMemory(use, anonymous=admission_records.AnonymousRunUse(use),
            anonymous_source=admission_records.ScopeSource(scope, frozenset({100})),
            compiler_evidence=admission_records.NoCompilerSeen(),
            peak_history=admission_records.PeakDecayed(peak, row["need"], 1, 181, False))
        base = replace(self.inputs((row,), (reading,)), now=182)
        (step,) = base.running
        compilers = admission_records.CompilerServiceMemory(0, pid=7, jobs=(
            admission_records.CompilerJob(scope, admission_records.AnonymousRunUse(0)),))
        compiler_step = admission_records.RunningStep("", "sccache.service", "compile", "", 0, compilers, pid=7)
        near_peak = replace(reading, peak_history=admission_records.PeakSoFar(row["need"], 1.0, 182.0,
            near_peak_is_fresh=True))
        no_progress = gate.progress_memory(row, reading, gate.AttributedStepUse(reading.anonymous, True),
            progress.NoCounter(), progress.NoMatchingProfile(), admission_policy_fixture())

        for name, current, expected in (
            ("recorded peak after decay", base, low_need),
            ("compiler job in scope", replace(base, running=(step, compiler_step)), row["need"]),
            ("new near-peak sample", replace(base, running=(replace(step, measured=near_peak),)), row["need"]),
            ("build step", replace(base, reservations=({**row, "step": "build"},),
                                   running=(replace(step, step="build"),)), row["need"]),
            ("no progress or profile", replace(base, running=(replace(step, measured=no_progress),)), low_need),
        ):
            with self.subTest(name=name):
                (after,) = gate.run_memories(current)
                self.assertEqual(after.need, expected)

    def test_service_tracks_each_decay_and_detects_a_compiler_in_the_scope(self) -> None:
        hold = 180
        margin = 1.5
        first_use, second_use = 3 * GIB // 10, 4 * GIB // 10
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            _ = write_config_fixture(root / "build_admission.conf",
                f"peak_hold_seconds.merge-gate={hold}\ntest_phase_margin={margin}\n")
            with AdmissionFixture(root=root) as fixture:
                request = fixture.request(step="merge-gate", need=46 * GIB // 10)
                self.executable(fixture.proc.path, request.owner.pid)
                sidecar = fixture.scope(request.owner, current=first_use, anonymous=first_use)
                grant = only_admitted(fixture.server.handle_request(replace(request, sidecar=str(sidecar))))
                write_peak(Path(grant.max_path), grant.need, fixture.clock.now())
                fixture.clock.advance(hold + 1)

                def need() -> int:
                    _ = fixture.run_pass()
                    inputs = fixture.server.last_inputs
                    assert isinstance(inputs, admission_records.QueueInputs)
                    (run,) = gate.run_memories(inputs)
                    return run.need

                self.assertEqual(need(), math.ceil(first_use * margin))
                scope = Path(sidecar.read_text())
                write_scope(scope, members=(request.owner.pid,), current=second_use, anonymous=second_use)
                self.assertEqual(need(), math.ceil(second_use * margin))
                write_scope(scope, members=(request.owner.pid,), current=first_use, anonymous=first_use)
                self.assertEqual(need(), math.ceil(second_use * margin))

                stat = fixture.proc.path / str(request.owner.pid) / "stat"
                original = stat.read_text()
                _ = stat.write_text(original.replace("(verify)", "(rustc)"))
                self.executable(fixture.proc.path, request.owner.pid, "rustc")
                self.assertEqual(need(), grant.need)
                inputs = fixture.server.last_inputs
                assert isinstance(inputs, admission_records.QueueInputs)
                step, = (step for step in inputs.running if step.pid == request.owner.pid)
                self.assertIn("full need: compiler running", gate.progress_text(step.measured))
                self.assertEqual(memory_feed.need_notes((step,)),
                    {"need_part": False, "need_reason": "full need: compiler running"})
                _ = stat.write_text(original)
                self.executable(fixture.proc.path, request.owner.pid)

                write_peak(Path(grant.max_path), grant.need, fixture.clock.now())
                self.assertEqual(need(), grant.need)
                fixture.clock.advance(hold + 1)
                self.assertEqual(need(), math.ceil(first_use * margin))

    def test_gate_decay_uses_tree_memory_and_requires_complete_compiler_evidence(self) -> None:
        full = 46 * GIB // 10
        use = 3 * (GIB // 1024) // 10 * 1024
        reduced = math.ceil(use * 1.2)
        for name, scoped, program, executable, expected in (
            ("09:07 gate with empty sidecar", False, "verify", "verify", reduced),
            ("unreadable scope member", True, "", "verify", full),
            ("unreadable tree member", False, "", "verify", full),
            ("standalone mold in scope", True, "mold", "verify", full),
            ("standalone assembler", True, "as", "as", full),
            ("target-prefixed linker", True, "x86_64-linux-gnu-ld", "x86_64-linux-gnu-ld", full),
            ("WebAssembly linker", True, "wasm-ld", "wasm-ld", full),
            ("Clang driver", False, "verify", "clang-cl", full),
            ("Windows linker", False, "lld-link", "verify", full),
            ("target prefix and version", False, "verify", "aarch64-unknown-linux-musl-clang-18.1", full),
            ("standalone Cargo build script", True, "build-script-build", "build-script-build", full),
            ("Cargo build script with a hash", True, "build_script_bu", "build_script_build-89c2e40f17be1d55", full),
            ("standalone mold in tree", False, "mold", "verify", full),
            ("version in comm", True, "clang-18", "verify", full),
            ("version in executable", False, "verify", "clang-18", full),
            ("gcc family", True, "gcc-14", "gcc-14", full),
            ("rustc with a dotted version", False, "rustc-1.83", "rustc-1.83", full),
            ("compiler family with a plus suffix", True, "cc1plus", "cc1plus", full),
            ("name outside the tool families", True, "test-helper", "test-helper", reduced),
        ):
            with self.subTest(name=name), AdmissionFixture() as fixture:
                _ = write_config_fixture(fixture.root / "build_admission.conf",
                    "peak_hold_seconds.merge-gate=180\ntest_phase_margin=1.2\n")
                owner = fixture.proc.spawn(used=0)
                request = fixture.request(step="merge-gate", need=full, owner=owner)
                child = owner.pid + 1_000_000
                write_process(fixture.proc.path, child, use, parent=owner.pid)
                self.executable(fixture.proc.path, owner.pid)
                self.executable(fixture.proc.path, child, executable)
                stat = fixture.proc.path / str(child) / "stat"
                if program:
                    _ = stat.write_text(stat.read_text().replace("(verify)", f"({program})"))
                sidecar = fixture.root / "program.cgroup"
                if scoped:
                    sidecar = fixture.scope(owner, current=use, anonymous=use, members=(owner.pid, child))
                else:
                    _ = sidecar.write_text("")
                grant = only_admitted(fixture.server.handle_request(replace(request, sidecar=str(sidecar))))
                write_peak(Path(grant.max_path), full, fixture.clock.now())
                if not program:
                    stat.unlink()
                fixture.clock.advance(181)
                self.assertEqual(self.current_service_need(fixture), expected)

    def test_a_live_owner_missing_from_the_process_scan_keeps_its_reservation(self) -> None:
        with AdmissionFixture() as fixture:
            request = fixture.request(step="merge-gate")
            self.executable(fixture.proc.path, request.owner.pid)
            grant = only_admitted(fixture.server.handle_request(request))
            (fixture.proc.path / str(request.owner.pid) / "stat").unlink()
            self.assertEqual(fixture.proc.owner_start(request.owner.pid),
                             service.LiveOwnerIdentity(request.owner.start_time))
            _ = fixture.run_pass()
            self.assertIn(request.episode, fixture.server.reservations)
            self.assertEqual(self.current_service_need(fixture), grant.need)

    def test_child_cgroup_members_keep_the_reservation_after_the_owner_exits(self) -> None:
        with AdmissionFixture() as fixture:
            request = fixture.request(step="merge-gate")
            proc = fixture.proc.path
            child = request.owner.pid + 1_000_000
            write_process(proc, child, GIB)
            self.executable(proc, child)
            sidecar = fixture.scope(request.owner, members=())
            scope = Path(sidecar.read_text())
            nested = scope / "child"
            write_scope(nested, members=(child,), current=GIB, anonymous=GIB)
            grant = only_admitted(fixture.server.handle_request(replace(request, sidecar=str(sidecar))))
            write_peak(Path(grant.max_path), grant.need, fixture.clock.now())
            fixture.proc.kill(request.owner)
            (proc / str(request.owner.pid) / "stat").unlink()

            self.assertEqual(self.current_service_need(fixture), grant.need)
            self.assertIn(request.episode, fixture.server.reservations)

            _ = (nested / "cgroup.procs").write_text("")
            _ = (scope / "cgroup.events").write_text("populated 0\n")
            _ = fixture.run_pass()
            self.assertNotIn(request.episode, fixture.server.reservations)

    def test_decay_peak_excludes_processes_assigned_to_a_child_reservation(self) -> None:
        with AdmissionFixture() as fixture:
            _ = write_config_fixture(fixture.root / "build_admission.conf",
                "peak_hold_seconds.merge-gate=180\ntest_phase_margin=1.2\n")
            parent = fixture.proc.spawn(used=GIB)
            child = fixture.proc.spawn(used=2 * GIB)
            write_process(fixture.proc.path, child.pid, 2 * GIB, parent=parent.pid, start=child.start_time)
            self.executable(fixture.proc.path, parent.pid)
            self.executable(fixture.proc.path, child.pid)
            gate_request = fixture.request(step="merge-gate", owner=parent)
            grant = only_admitted(fixture.server.handle_request(gate_request))
            fixture.clock.advance(5)
            _ = only_admitted(fixture.server.handle_request(fixture.request(step="check", owner=child)))
            write_peak(Path(grant.max_path), grant.need, fixture.clock.now())
            fixture.clock.advance(181)
            _ = fixture.run_pass()
            inputs = fixture.server.last_inputs
            assert isinstance(inputs, admission_records.QueueInputs)
            gate_step = next(step for step in inputs.running if step.pid == parent.pid)
            row = next(row for row in inputs.reservations if row["pid"] == parent.pid)
            self.assertEqual(gate.reservation_need(row, gate_step.measured), math.ceil(GIB * 1.2))

    def test_reused_child_pid_cannot_supply_test_memory(self) -> None:
        with AdmissionFixture() as fixture:
            _ = write_config_fixture(fixture.root / "build_admission.conf", "peak_hold_seconds.merge-gate=180\n")
            request = fixture.request(step="merge-gate", owner=fixture.proc.spawn(used=GIB))
            self.executable(fixture.proc.path, request.owner.pid)
            child = request.owner.pid + 1_000_000
            write_process(fixture.proc.path, child, GIB, parent=request.owner.pid, start="10")
            self.executable(fixture.proc.path, child)
            grant = only_admitted(fixture.server.handle_request(request))
            write_peak(Path(grant.max_path), grant.need, fixture.clock.now())
            fixture.clock.advance(181)
            scanned = fixture.proc.processes()
            write_process(fixture.proc.path, child, 2 * GIB, parent=request.owner.pid, start="11")
            with patch.object(fixture.proc, "processes", return_value=scanned):
                self.assertEqual(self.current_service_need(fixture), grant.need)
                inputs = fixture.server.last_inputs
                assert isinstance(inputs, admission_records.QueueInputs)
                step = next(step for step in inputs.running if step.pid == request.owner.pid)
                assert isinstance(step.measured, admission_records.MeasuredMemory)
                self.assertEqual(step.measured.bytes, GIB)

    def test_reused_scope_pid_cannot_hide_a_compiler(self) -> None:
        with AdmissionFixture() as fixture:
            _ = write_config_fixture(fixture.root / "build_admission.conf", "peak_hold_seconds.merge-gate=180\n")
            request = fixture.request(step="merge-gate")
            self.executable(fixture.proc.path, request.owner.pid)
            child = request.owner.pid + 1_000_000
            write_process(fixture.proc.path, child, GIB, start="10")
            self.executable(fixture.proc.path, child)
            sidecar = fixture.scope(request.owner, current=GIB, anonymous=GIB, members=(request.owner.pid, child))
            grant = only_admitted(fixture.server.handle_request(replace(request, sidecar=str(sidecar))))
            write_peak(Path(grant.max_path), grant.need, fixture.clock.now())
            fixture.clock.advance(181)
            scanned = fixture.proc.processes()
            write_process(fixture.proc.path, child, GIB, start="11")
            stat = fixture.proc.path / str(child) / "stat"
            _ = stat.write_text(stat.read_text().replace("(verify)", "(rustc)"))
            with patch.object(fixture.proc, "processes", return_value=scanned):
                self.assertEqual(self.current_service_need(fixture), grant.need)
            self.assertEqual(self.current_service_need(fixture), grant.need)

    def test_scope_read_keeps_the_full_need_after_exec_or_exit(self) -> None:
        for change in ("exec", "exit"):
            with self.subTest(change=change), AdmissionFixture() as fixture:
                _ = write_config_fixture(fixture.root / "build_admission.conf",
                    "peak_hold_seconds.merge-gate=180\ntest_phase_margin=1.2\n")
                request = fixture.request(step="merge-gate")
                proc = fixture.proc.path
                child = request.owner.pid + 1_000_000
                write_process(proc, child, GIB, start="10")
                self.executable(proc, request.owner.pid)
                self.executable(proc, child, "bash")
                sidecar = fixture.scope(request.owner, current=GIB, anonymous=GIB, members=(request.owner.pid, child))
                scope = Path(sidecar.read_text())
                grant = only_admitted(fixture.server.handle_request(replace(request, sidecar=str(sidecar))))
                write_peak(Path(grant.max_path), grant.need, fixture.clock.now())
                fixture.clock.advance(181)
                read_scope = gate.slice_working_set
                changed = False

                def change_during_memory(path: Path) -> admission_records.MeasuredMemory:
                    nonlocal changed
                    reading = read_scope(path)
                    if path == scope and not changed:
                        changed = True
                        if change == "exec":
                            self.executable(proc, child, "rustc")
                        else:
                            (proc / str(child) / "stat").unlink()
                            _ = (scope / "cgroup.procs").write_text(f"{request.owner.pid}\n")
                    return reading

                with patch.object(gate, "slice_working_set", side_effect=change_during_memory):
                    self.assertEqual(self.current_service_need(fixture), grant.need)
                self.assertTrue(changed)
                expected = grant.need if change == "exec" else math.ceil(GIB * 1.2)
                self.assertEqual(self.current_service_need(fixture), expected)

    def test_a_new_tree_member_keeps_the_full_need(self) -> None:
        with AdmissionFixture() as fixture:
            _ = write_config_fixture(fixture.root / "build_admission.conf",
                "peak_hold_seconds.merge-gate=180\ntest_phase_margin=1.2\n")
            owner = fixture.proc.spawn(used=GIB)
            proc = fixture.proc.path
            request = fixture.request(step="merge-gate", owner=owner)
            self.executable(proc, owner.pid)
            grant = only_admitted(fixture.server.handle_request(request))
            write_peak(Path(grant.max_path), grant.need, fixture.clock.now())
            fixture.clock.advance(181)
            self.assertEqual(self.current_service_need(fixture), math.ceil(GIB * 1.2))
            child = owner.pid + 1_000_000
            status = proc / str(owner.pid) / "status"
            read_bytes = Path.read_bytes
            started = False

            def start_during_memory(path: Path) -> bytes:
                nonlocal started
                if path == status and not started:
                    started = True
                    write_process(proc, child, GIB, parent=owner.pid)
                    self.executable(proc, child, "rustc")
                return read_bytes(path)

            with patch.object(Path, "read_bytes", start_during_memory):
                self.assertEqual(self.current_service_need(fixture), grant.need)
            self.assertTrue(started)

    def test_a_new_sccache_job_keeps_the_full_need(self) -> None:
        with AdmissionFixture() as fixture:
            _ = write_config_fixture(fixture.root / "build_admission.conf",
                "peak_hold_seconds.merge-gate=180\ntest_phase_margin=1.2\n")
            request = fixture.request(step="merge-gate")
            proc = fixture.proc.path
            self.executable(proc, request.owner.pid)
            sidecar = fixture.scope(request.owner, current=GIB, anonymous=GIB)
            scope = Path(sidecar.read_text())
            compiler_service = fixture.root / "builds.slice" / "sccache.service"
            write_scope(compiler_service)
            grant = only_admitted(fixture.server.handle_request(replace(request, sidecar=str(sidecar))))
            write_peak(Path(grant.max_path), grant.need, fixture.clock.now())
            fixture.clock.advance(181)
            self.assertEqual(self.current_service_need(fixture), math.ceil(GIB * 1.2))
            child = request.owner.pid + 1_000_000
            read_scope = gate.slice_working_set
            started = False

            def start_during_memory(path: Path) -> admission_records.MeasuredMemory:
                nonlocal started
                if path == scope and not started:
                    started = True
                    write_process(proc, child, GIB)
                    self.executable(proc, child, "rustc")
                    _ = (proc / str(child) / "environ").write_bytes(
                        b"BUILDLOG_STEP_SCOPE=" + os.fsencode(scope) + b"\0")
                    write_scope(compiler_service, members=(child,), current=GIB, anonymous=GIB)
                return read_scope(path)

            with patch.object(gate, "slice_working_set", side_effect=start_during_memory):
                self.assertEqual(self.current_service_need(fixture), grant.need)
            self.assertTrue(started)
            write_scope(compiler_service)
            self.assertEqual(self.current_service_need(fixture), math.ceil(GIB * 1.2))

    def test_sccache_jobs_match_descendant_scopes(self) -> None:
        with AdmissionFixture() as fixture:
            _ = write_config_fixture(fixture.root / "build_admission.conf",
                "peak_hold_seconds.merge-gate=180\ntest_phase_margin=1.2\n")
            request = fixture.request(step="merge-gate")
            proc = fixture.proc.path
            self.executable(proc, request.owner.pid)
            sidecar = fixture.scope(request.owner, current=GIB, anonymous=GIB)
            scope = Path(sidecar.read_text())
            descendant = scope / "child.scope"
            write_scope(descendant)
            compiler_service = fixture.root / "builds.slice" / "sccache.service"
            daemon = request.owner.pid + 1_000_000
            write_process(proc, daemon, GIB)
            self.executable(proc, daemon, "sccache")
            _ = (proc / str(daemon) / "environ").write_bytes(b"HOME=/fixture\0")
            write_scope(compiler_service, members=(daemon,), current=GIB, anonymous=GIB)

            with patch.object(fixture.readings, "compilers", side_effect=lambda: gate.sccache_memory(proc)):
                grant = only_admitted(fixture.server.handle_request(replace(request, sidecar=str(sidecar))))
                write_peak(Path(grant.max_path), grant.need, fixture.clock.now())
                fixture.clock.advance(181)
                reduced = math.ceil(GIB * 1.2)
                self.assertEqual(self.current_service_need(fixture), reduced)

                compiler = daemon + 1
                write_process(proc, compiler, GIB)
                self.executable(proc, compiler, "rustc")
                environment = proc / str(compiler) / "environ"
                write_scope(compiler_service, members=(daemon, compiler), current=2 * GIB, anonymous=2 * GIB)
                for name, job_scope, expected, evidence in (
                    ("descendant", descendant, grant.need, admission_records.CompilerSeen),
                    ("sibling with the same prefix", scope.with_name(scope.name + "-other"),
                     reduced, admission_records.NoCompilerSeen),
                ):
                    with self.subTest(name=name):
                        _ = environment.write_bytes(b"BUILDLOG_STEP_SCOPE=" + os.fsencode(job_scope) + b"\0")
                        self.assertEqual(self.current_service_need(fixture), expected)
                        inputs = fixture.server.last_inputs
                        assert isinstance(inputs, admission_records.QueueInputs)
                        step, = (step for step in inputs.running if step.pid == request.owner.pid)
                        assert isinstance(step.measured, admission_records.MeasuredMemory)
                        self.assertIsInstance(step.measured.compiler_evidence, evidence)

    def test_tree_decay_uses_only_sccache_jobs_for_live_tree_cgroups(self) -> None:
        with AdmissionFixture() as fixture:
            _ = write_config_fixture(fixture.root / "build_admission.conf",
                "peak_hold_seconds.merge-gate=180\ntest_phase_margin=1.2\n")
            owner = fixture.proc.spawn(used=0)
            request = fixture.request(step="merge-gate", owner=owner)
            proc = fixture.proc.path
            self.executable(proc, owner.pid, "cargo")
            test_pid = owner.pid + 1_000_000
            write_process(proc, test_pid, GIB, parent=owner.pid)
            self.executable(proc, test_pid, "test-binary")
            cgroup = "/fixture/builds.slice/gate.scope"
            for pid in (owner.pid, test_pid):
                _ = (proc / str(pid) / "cgroup").write_text(f"0::{cgroup}\n")
            scope = Path("/sys/fs/cgroup" + cgroup)
            compiler_service = fixture.root / "builds.slice" / "sccache.service"
            write_scope(compiler_service)

            with patch.object(fixture.readings, "compilers", side_effect=lambda: gate.sccache_memory(proc)):
                grant = only_admitted(fixture.server.handle_request(request))
                write_peak(Path(grant.max_path), grant.need, fixture.clock.now())
                fixture.clock.advance(181)
                reduced = math.ceil(GIB * 1.2)
                with self.subTest(case="cargo and test binary without rustc"):
                    self.assertEqual(self.current_service_need(fixture), reduced)

                compiler = test_pid + 1
                write_process(proc, compiler, GIB)
                self.executable(proc, compiler, "rustc")
                environment = proc / str(compiler) / "environ"
                write_scope(compiler_service, members=(compiler,), current=GIB, anonymous=GIB)
                for name, tag, expected in (
                    ("unrelated", os.fsencode(scope.with_name("other.scope")), reduced),
                    ("tree member cgroup", os.fsencode(scope), grant.need),
                    ("descendant of tree member cgroup", os.fsencode(scope / "worker"), grant.need),
                    ("ancestor with no tree member", os.fsencode(scope.parent), reduced),
                    ("empty", b"", grant.need),
                    ("unreadable", None, grant.need),
                ):
                    with self.subTest(tag=name):
                        if tag is None:
                            environment.unlink()
                        else:
                            _ = environment.write_bytes(b"BUILDLOG_STEP_SCOPE=" + tag + b"\0")
                        self.assertEqual(self.current_service_need(fixture), expected)

    def test_a_profile_keeps_the_full_need_until_a_post_decay_sample_arrives(self) -> None:
        with AdmissionFixture() as fixture:
            _ = write_config_fixture(fixture.root / "build_admission.conf",
                "peak_hold_seconds.merge-gate=180\ntest_phase_margin=1.2\n")
            request = fixture.request(step="merge-gate")
            self.executable(fixture.proc.path, request.owner.pid)
            sidecar = fixture.scope(request.owner, current=GIB, anonymous=GIB)
            grant = only_admitted(fixture.server.handle_request(replace(request, sidecar=str(sidecar))))
            write_peak(Path(grant.max_path), grant.need, fixture.clock.now())
            config = fixture.server.last_usable_configuration
            assert isinstance(config, admission_records.MemoryConfig)
            record = fixture.server.reservations[request.episode]
            plan = service.SystemReadingPlan(config, (record,), (), False)
            before_decay = service.read_system(plan, fixture.readings, fixture.proc, fixture.clock)
            fixture.clock.advance(181)
            with patch.object(progress.ProfileHistory, "matching", return_value=self.profile("suites:1", GIB // 2)), patch.object(
                    progress, "read_counter", return_value=progress.ProgressCounter("suites:1", 80, 100)):
                with patch.object(service, "read_system", return_value=before_decay):
                    self.assertEqual(self.current_service_need(fixture), grant.need)
                self.assertEqual(self.current_service_need(fixture), math.ceil(GIB * 1.2))

    def test_new_peak_sample_blocks_admission_with_a_cached_decay(self) -> None:
        for sample in ("max", "wave"):
            with self.subTest(sample=sample), AdmissionFixture() as fixture:
                server = fixture.server
                fixture.configure(peak_hold_seconds=1)
                request = fixture.request(step="test", need=8 * GIB)
                self.executable(fixture.proc.path, request.owner.pid)
                sidecar = fixture.scope(request.owner)
                grant = only_admitted(server.handle_request(replace(request, sidecar=str(sidecar))))
                write_peak(Path(grant.max_path), grant.need, fixture.clock.now())
                fixture.clock.advance(10)
                fixture.allow_next_start()
                fixture.free(10 * GIB)
                following = fixture.request(need=4 * GIB)
                _ = server.run_pass()
                inputs = server.last_inputs
                assert isinstance(inputs, admission_records.QueueInputs)
                (run,) = gate.run_memories(inputs)
                self.assertLess(run.need, grant.need)

                evidence = server.system_evidence
                assert isinstance(evidence, service.SystemEvidence)
                if sample == "max":
                    write_peak(Path(grant.max_path), grant.need + GIB, fixture.clock.now())
                else:
                    write_peak(Path(grant.max_path), grant.need, fixture.clock.now())

                with patch.object(server, "system_reader") as reader:
                    reader.latest = evidence
                    replies = server.handle_request(following)
                self.assertFalse(any(isinstance(reply, wire.Admitted) for reply in replies), replies)
                self.assertTrue(any(isinstance(reply, wire.Wait) for reply in replies), replies)
                inputs = server.last_inputs
                assert isinstance(inputs, admission_records.QueueInputs)
                (run,) = gate.run_memories(inputs)
                self.assertEqual(run.need, grant.need)

    def test_runner_peak_copied_in_the_pass_blocks_admission_with_a_cached_decay(self) -> None:
        with AdmissionFixture() as fixture:
            server = fixture.server
            fixture.configure(peak_hold_seconds=1)
            request = fixture.request(step="test", need=8 * GIB, episode=f"uid:{os.getuid()}:runner-test")
            self.executable(fixture.proc.path, request.owner.pid)
            sidecar = fixture.scope(request.owner, current=GIB, anonymous=GIB)
            grant = only_admitted(server.handle_request(replace(request, sidecar=str(sidecar))))
            write_peak(Path(grant.max_path), grant.need, fixture.clock.now())
            fixture.clock.advance(10)
            fixture.allow_next_start()
            fixture.free(10 * GIB)
            following = fixture.request(need=4 * GIB)
            self.assertLess(self.current_service_need(fixture), grant.need)
            evidence = server.system_evidence
            assert isinstance(evidence, service.SystemEvidence)

            fixture.clock.advance(1)
            runner_peak = grant.need + GIB
            write_peak(sidecar, runner_peak, fixture.clock.now())
            with patch.object(server, "system_reader") as reader:
                reader.latest = evidence
                replies = server.handle_request(following)
            self.assertFalse(any(isinstance(reply, wire.Admitted) for reply in replies), replies)
            self.assertEqual(sampled_peak(Path(grant.max_path)), sampled_peak(sidecar))
            inputs = server.last_inputs
            assert isinstance(inputs, admission_records.QueueInputs)
            (run,) = gate.run_memories(inputs)
            self.assertEqual(run.need, grant.need)

    def test_runner_wave_keeps_the_newest_timestamp_for_the_same_peak(self) -> None:
        with AdmissionFixture() as fixture:
            request = fixture.request(step="test", need=8 * GIB, episode=f"uid:{os.getuid()}:runner-wave")
            self.executable(fixture.proc.path, request.owner.pid)
            sidecar = fixture.scope(request.owner, current=GIB, anonymous=GIB)
            grant = only_admitted(fixture.server.handle_request(replace(request, sidecar=str(sidecar))))
            path = Path(grant.max_path)
            now = fixture.clock.now()
            write_peak(path, grant.need, now)
            write_peak(sidecar, grant.need, now - 1)
            self.assertEqual(self.current_service_need(fixture), grant.need)
            self.assertEqual(sampled_peak(path).wave_at, now)

            fixture.clock.advance(1)
            write_peak(sidecar, grant.need, now + 1)
            self.assertEqual(self.current_service_need(fixture), grant.need)
            self.assertEqual(sampled_peak(path).wave_at, now + 1)

            higher_peak = grant.need + GIB
            _ = sidecar.with_suffix(".sample").write_text("{")
            self.assertEqual(self.current_service_need(fixture), grant.need)
            self.assertEqual(sampled_peak(path).peak, grant.need)
            fixture.clock.advance(1)
            write_peak(sidecar, higher_peak, now + 2)
            with patch.object(service, "atomic_sample", side_effect=OSError("cannot create the staging file")):
                self.assertEqual(self.current_service_need(fixture), grant.need)
                self.assertIsInstance(gate.read_peak_sample(path), gate.PeakPublicationPending)
            self.assertEqual(self.current_service_need(fixture), grant.need)
            self.assertEqual(sampled_peak(path).peak, higher_peak)
            self.assertEqual(sampled_peak(path).wave_at, now + 2)

    def test_progress_history_skips_memory_older_than_the_peak_record(self) -> None:
        with AdmissionFixture() as fixture:
            server = fixture.server
            fixture.configure(peak_hold_seconds=1)
            request = fixture.request(step="test", need=8 * GIB)
            self.executable(fixture.proc.path, request.owner.pid)
            sidecar = fixture.scope(request.owner, current=GIB, anonymous=GIB)
            grant = only_admitted(server.handle_request(replace(request, sidecar=str(sidecar))))
            write_peak(Path(grant.max_path), grant.need, fixture.clock.now())
            fixture.clock.advance(10)
            self.assertLess(self.current_service_need(fixture), grant.need)
            evidence = server.system_evidence
            assert isinstance(evidence, service.SystemEvidence)

            fixture.clock.advance(1)
            write_peak(Path(grant.max_path), grant.need, fixture.clock.now())
            stale = progress.ProgressCounter("test:1", 20, 100)
            progress.publish_counter(sidecar, stale)
            history = server.progress_history
            with patch.object(server, "system_reader") as reader:
                reader.latest = evidence
                self.assertEqual(self.current_service_need(fixture), grant.need)
                self.assertEqual(list(history.root.glob("*/*.active")), [])

            fresh = progress.ProgressCounter("test:1", 80, 100)
            progress.publish_counter(sidecar, fresh)
            self.assertEqual(self.current_service_need(fixture), grant.need)
            path, = history.root.glob("*/*.active")
            profile = progress.read_profile_record(path)
            assert isinstance(profile, progress.RecordedProfile)
            phase, = profile.profile.phases
            self.assertEqual(phase.bins[progress.bin_index(stale.percent)], progress.UnmeasuredBin())
            self.assertEqual(phase.bins[progress.bin_index(fresh.percent)], GIB)

    def test_counter_change_during_memory_read_keeps_the_need_and_skips_history(self) -> None:
        with AdmissionFixture() as fixture:
            server = fixture.server
            owner = fixture.fixture_owner(100, "owner")
            self.executable(fixture.proc.path, owner.pid)
            request = fixture.request(step="gate", owner=owner, need=4 * GIB)
            sidecar = fixture.scope(owner, current=GIB, anonymous=GIB)
            grant = only_admitted(server.handle_request(replace(request, sidecar=str(sidecar))))
            before = progress.ProgressCounter("suites:1", 20, 100)
            after = progress.ProgressCounter("suites:1", 60, 100)
            later = progress.ProgressCounter("suites:1", 80, 100)
            progress.publish_counter(sidecar, before)
            history = server.progress_history
            read_scope = gate.slice_working_set

            def advance_counter(path: Path) -> admission_records.MeasuredMemory:
                reading = read_scope(path)
                progress.publish_counter(sidecar, after)
                return reading

            late_peak = 3 * GIB
            matching = progress.ProgressProfile((progress.PhaseProfile(before.phase,
                (2 * GIB,) * 17 + (late_peak,) * 3),))
            with patch.object(history, "matching", return_value=matching):
                with patch.object(gate, "slice_working_set", side_effect=advance_counter):
                    self.assertEqual(self.current_service_need(fixture), grant.need)
                    self.assertEqual(list(history.root.glob("*/*.active")), [])

                self.assertLess(self.current_service_need(fixture), grant.need)
                evidence = server.system_evidence
                assert isinstance(evidence, service.SystemEvidence)
                progress.publish_counter(sidecar, later)
                with patch.object(server, "system_reader") as reader:
                    reader.latest = evidence
                    self.assertEqual(self.current_service_need(fixture), grant.need)

            path, = history.root.glob("*/*.active")
            profile = progress.read_profile_record(path)
            assert isinstance(profile, progress.RecordedProfile)
            phase, = profile.profile.phases
            self.assertEqual(phase.bins[progress.bin_index(before.percent)], progress.UnmeasuredBin())
            self.assertEqual(phase.bins[progress.bin_index(after.percent)], GIB)
            self.assertEqual(phase.bins[progress.bin_index(later.percent)], progress.UnmeasuredBin())

    def test_first_service_peak_cannot_look_like_a_legacy_maximum(self) -> None:
        with AdmissionFixture() as fixture:
            request = fixture.request(step="build", need=4 * GIB, episode=f"uid:{os.getuid()}:first-peak")
            sidecar = fixture.scope(request.owner, current=3 * GIB, anonymous=3 * GIB)
            server = fixture.server
            grant = only_admitted(server.handle_request(replace(request, sidecar=str(sidecar))))
            path = Path(grant.max_path)
            maximum = path.with_suffix(".max")
            _ = maximum.write_text(str(GIB))
            self.assertIsInstance(gate.read_peak_sample(path), gate.IncompleteRead)
            legacy = gate.read_peak_sample(path, legacy=True)
            assert isinstance(legacy, gate.PeakSample)
            self.assertTrue(legacy.legacy)
            self.assertEqual(legacy.peak, GIB)
            maximum.unlink()
            now = fixture.clock.now()
            attempts: list[dict[str, object]] = []

            def fail_first_sample(target: Path, value: str) -> None:
                self.assertEqual(target, path)
                attempts.append(cast(dict[str, object], json.loads(value)))
                if len(attempts) == 1:
                    raise OSError("peak sample write failed")
                atomic_sample(target, value)

            with patch.object(service, "atomic_sample", side_effect=fail_first_sample):
                self.assertEqual(self.current_service_need(fixture), grant.need)
                self.assertFalse(path.exists())
                fixture.clock.advance(2000)
                write_scope(Path(sidecar.read_text()), current=GIB, anonymous=GIB, members=(request.owner.pid,))
                self.assertEqual(self.current_service_need(fixture), grant.need)
            self.assertEqual([item["wave_at"] for item in attempts], [now, now])
            self.assertEqual(sampled_peak(path).peak, 3 * GIB)
            self.assertFalse(maximum.exists())

    def test_compiler_job_start_during_reservation_read_keeps_the_need_and_skips_history(self) -> None:
        with AdmissionFixture() as fixture:
            server = fixture.server
            request = fixture.request(step="build", need=4 * GIB)
            sidecar = fixture.scope(request.owner, current=GIB, anonymous=GIB)
            grant = only_admitted(server.handle_request(replace(request, sidecar=str(sidecar))))
            scope = Path(sidecar.read_text())
            compiler_service = fixture.root / "builds.slice" / "sccache.service"
            write_scope(compiler_service, current=0, anonymous=0)
            proc = fixture.proc.path
            pid = request.owner.pid + 1_000_000
            write_process(proc, pid, 2 * GIB)
            self.executable(proc, pid, "rustc")
            _ = (proc / str(pid) / "environ").write_bytes(b"BUILDLOG_STEP_SCOPE=" + os.fsencode(scope) + b"\0")
            counter = progress.ProgressCounter("build:1", 40, 100)
            progress.publish_counter(sidecar, counter)
            read_text = Path.read_text

            def start_compiler(path: Path, *args: str, **kwargs: str) -> str:
                content = read_text(path, *args, **kwargs)
                if path == scope / "memory.stat":
                    write_scope(compiler_service, members=(pid,), current=2 * GIB, anonymous=2 * GIB)
                return content

            history = server.progress_history
            with patch.object(fixture.readings, "compilers", side_effect=lambda: gate.sccache_memory(proc)), patch.object(
                    history, "matching", return_value=self.profile(counter.phase, 2 * GIB)):
                with patch.object(Path, "read_text", start_compiler):
                    self.assertEqual(self.current_service_need(fixture), grant.need)
                self.assertEqual(list(history.root.glob("*/*.active")), [])

                complete = replace(counter, done=80)
                progress.publish_counter(sidecar, complete)
                self.assertLess(self.current_service_need(fixture), grant.need)
            path, = history.root.glob("*/*.active")
            profile = progress.read_profile_record(path)
            assert isinstance(profile, progress.RecordedProfile)
            phase, = profile.profile.phases
            self.assertEqual(phase.bins[progress.bin_index(counter.percent)], progress.UnmeasuredBin())
            self.assertEqual(phase.bins[progress.bin_index(complete.percent)], 3 * GIB)

    def test_peak_and_phase_are_captured_once_after_profile_lookup(self) -> None:
        with AdmissionFixture() as fixture:
            server = fixture.server
            request = fixture.request(step="nextest", need=8 * GIB)
            self.executable(fixture.proc.path, request.owner.pid)
            sidecar = fixture.scope(request.owner, current=GIB, anonymous=GIB)
            grant = only_admitted(server.handle_request(replace(request, sidecar=str(sidecar))))
            server.reservations[request.episode] = replace(server.reservations[request.episode],
                test_phase_need=admission_records.TestPhaseNeed(2 * GIB, 1, 8, 8, "same_width", 1.0))
            counter = progress.ProgressCounter("test:1", 80, 100)
            progress.publish_counter(sidecar, counter)
            path = Path(grant.max_path)
            now = fixture.clock.now()
            phase: dict[str, object] = {"test_phase_peak_bytes": GIB, "test_phase_started_at": now}
            write_peak(path, grant.need, now, wave_at=now - 10, phase=phase)
            read_record = gate.read_peak_record
            reads: list[Path] = []

            def count_samples(target: Path) -> str | gate.PeakPublicationPending:
                if target == path:
                    reads.append(target)
                return read_record(target)

            def replace_during_lookup(*_args: object, **_kwargs: object) -> progress.NoMatchingProfile:
                fixture.clock.advance(1)
                write_peak(path, grant.need + GIB, fixture.clock.now(),
                           phase={**phase, "test_phase_peak_bytes": 3 * GIB})
                return progress.NoMatchingProfile("fixture without a saved profile")

            with patch.object(gate, "read_peak_record", count_samples), patch.object(
                    server.progress_history, "matching", side_effect=replace_during_lookup):
                self.assertEqual(self.current_service_need(fixture), grant.need)
            self.assertEqual(reads, [path])
            self.assertEqual(list(server.progress_history.root.glob("*/*.active")), [])
            self.assertEqual(self.current_service_need(fixture), grant.need)

    def test_runner_peak_during_profile_lookup_blocks_stale_decay_and_history(self) -> None:
        with AdmissionFixture() as fixture:
            server = fixture.server
            fixture.configure(peak_hold_seconds=1)
            request = fixture.request(step="test", need=8 * GIB, episode=f"uid:{os.getuid()}:late-runner")
            self.executable(fixture.proc.path, request.owner.pid)
            sidecar = fixture.scope(request.owner)
            grant = only_admitted(server.handle_request(replace(request, sidecar=str(sidecar))))
            path = Path(grant.max_path)
            write_peak(path, grant.need, fixture.clock.now())
            fixture.clock.advance(10)
            counter = progress.ProgressCounter("test:1", 80, 100)
            progress.publish_counter(sidecar, counter)
            history = server.progress_history
            runner_path = sidecar.with_suffix(".sample")
            read_record = gate.read_peak_record
            reads: list[Path] = []

            def read_sample(source: Path) -> str | gate.PeakPublicationPending:
                if source in (path, runner_path):
                    reads.append(source)
                return read_record(source)

            def publish_during_lookup(*_args: object, **_kwargs: object) -> progress.ProgressProfile:
                fixture.clock.advance(1)
                write_peak(runner_path, grant.need + GIB, fixture.clock.now())
                return self.profile(counter.phase, 2 * GIB)

            with patch.object(gate, "read_peak_record", read_sample), patch.object(history, "matching", side_effect=publish_during_lookup):
                self.assertEqual(self.current_service_need(fixture), grant.need)
            self.assertEqual(reads, [path, runner_path])
            self.assertEqual(list(history.root.glob("*/*.active")), [])
            self.assertEqual(sampled_peak(path).peak, grant.need + GIB)

    def test_cached_read_revalidates_compiler_jobs_before_reducing_the_need(self) -> None:
        with AdmissionFixture() as fixture:
            server = fixture.server
            request = fixture.request(step="build", need=4 * GIB)
            sidecar = fixture.scope(request.owner, current=GIB, anonymous=GIB)
            grant = only_admitted(server.handle_request(replace(request, sidecar=str(sidecar))))
            scope = Path(sidecar.read_text())
            directory = fixture.root / "builds.slice" / "sccache.service"
            write_scope(directory, current=0, anonymous=0)
            proc = fixture.proc.path
            pid = request.owner.pid + 1_000_000
            write_process(proc, pid, GIB)
            self.executable(proc, pid, "rustc")
            _ = (proc / str(pid) / "environ").write_bytes(b"BUILDLOG_STEP_SCOPE=" + os.fsencode(scope) + b"\0")
            counter = progress.ProgressCounter("build:1", 40, 100)
            progress.publish_counter(sidecar, counter)
            history = server.progress_history
            with patch.object(fixture.readings, "compilers", side_effect=lambda: gate.sccache_memory(proc)):
                config = server.last_usable_configuration
                assert isinstance(config, admission_records.MemoryConfig)
                record = server.reservations[request.episode]
                plan = service.SystemReadingPlan(config, (record,), (), False)
                cached = service.read_system(plan, fixture.readings, fixture.proc, fixture.clock)
                write_scope(directory, members=(pid,), current=GIB, anonymous=GIB)
                with patch.object(server, "system_reader") as reader, patch.object(
                        history, "matching", return_value=self.profile(counter.phase, 2 * GIB)):
                    reader.latest = cached
                    self.assertEqual(self.current_service_need(fixture), grant.need)
                    self.assertEqual(list(history.root.glob("*/*.active")), [])

    def test_exited_compiler_use_cannot_reduce_the_keep_aside(self) -> None:
        with AdmissionFixture() as fixture:
            request = fixture.request(step="build", need=4 * GIB)
            sidecar = fixture.scope(request.owner, current=GIB, anonymous=GIB)
            grant = only_admitted(fixture.server.handle_request(replace(request, sidecar=str(sidecar))))
            scope = Path(sidecar.read_text())
            directory = fixture.root / "builds.slice" / "sccache.service"
            proc = fixture.proc.path
            pid = request.owner.pid + 1_000_000
            write_process(proc, pid, 3 * GIB)
            self.executable(proc, pid, "rustc")
            _ = (proc / str(pid) / "environ").write_bytes(b"BUILDLOG_STEP_SCOPE=" + os.fsencode(scope) + b"\0")
            write_scope(directory, members=(pid,), current=3 * GIB, anonymous=3 * GIB)
            counter = progress.ProgressCounter("build:1", 40, 100)
            progress.publish_counter(sidecar, counter)
            read_text = Path.read_text

            def finish_compiler(path: Path, *args: str, **kwargs: str) -> str:
                content = read_text(path, *args, **kwargs)
                if path == scope / "memory.stat":
                    write_scope(directory, current=0, anonymous=0)
                return content

            history = fixture.server.progress_history
            with patch.object(Path, "read_text", finish_compiler), patch.object(
                    fixture.readings, "compilers", side_effect=lambda: gate.sccache_memory(proc)), patch.object(
                    history, "matching", return_value=self.profile(counter.phase, 2 * GIB)):
                room = fixture.run_pass().policy.room
            assert isinstance(room, admission_records.MemoryRoom)
            hold, = room.runs
            self.assertEqual(hold.memory.need, grant.need)
            self.assertEqual(hold.memory.use, admission_records.AnonymousRunUse(GIB))
            self.assertEqual(hold.bytes, 3 * GIB)
            self.assertEqual(list(history.root.glob("*/*.active")), [])

    def test_failed_shell_publication_blocks_decay_and_history_until_the_rename(self) -> None:
        with AdmissionFixture() as fixture:
            fixture.configure(peak_hold_seconds=1)
            request = fixture.request(step="test", need=8 * GIB)
            self.executable(fixture.proc.path, request.owner.pid)
            sidecar = fixture.scope(request.owner, current=GIB, anonymous=GIB)
            grant = only_admitted(fixture.server.handle_request(replace(request, sidecar=str(sidecar))))
            path = Path(grant.max_path)
            write_peak(path, grant.need, fixture.clock.now())
            old = path.read_bytes()
            fixture.clock.advance(10)
            self.assertLess(self.current_service_need(fixture), grant.need)
            scope = Path(sidecar.read_text())
            write_scope(scope, current=9 * GIB, anonymous=9 * GIB, members=(request.owner.pid,))
            program = INVOKE.read_text().split("buildlog_sample_anon() {", 1)[1].split("\n}\n", 1)[0]
            result = subprocess.run(["bash", "-c", "buildlog_sample_anon() {" + program + r'''
}
mv() { return 1; }
sleep() { exit 0; }
sampled=$3
date() { printf '%s\n' "$sampled"; }
buildlog_sample_anon "$1" "$2" "$BASHPID"
''', "sample-test", str(sidecar), str(path), str(int(fixture.clock.now()))],
                env=verify_test_environment(), capture_output=True, text=True, timeout=test_hang_guard.TEST_HANG_GUARD_SECS)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(path.read_bytes(), old)
            pending = path.with_suffix(".sample.pending")
            self.assertTrue(pending.is_file())

            write_scope(scope, current=GIB, anonymous=GIB, members=(request.owner.pid,))
            counter = progress.ProgressCounter("test:1", 80, 100)
            progress.publish_counter(sidecar, counter)
            history = fixture.server.progress_history
            self.assertEqual(self.current_service_need(fixture), grant.need)
            self.assertEqual(list(history.root.glob("*/*.active")), [])
            _ = pending.replace(path)
            fixture.clock.advance(2)
            self.assertLess(self.current_service_need(fixture), grant.need)
            self.assertEqual(len(list(history.root.glob("*/*.active"))), 1)

    def test_staging_open_failure_keeps_the_need_and_skips_history(self) -> None:
        with AdmissionFixture() as fixture:
            fixture.configure(peak_hold_seconds=1)
            request = fixture.request(step="test", need=8 * GIB)
            self.executable(fixture.proc.path, request.owner.pid)
            sidecar = fixture.scope(request.owner, current=GIB, anonymous=GIB)
            grant = only_admitted(fixture.server.handle_request(replace(request, sidecar=str(sidecar))))
            path = Path(grant.max_path)
            write_peak(path, grant.need, fixture.clock.now())
            old = path.read_bytes()
            fixture.clock.advance(10)
            self.assertLess(self.current_service_need(fixture), grant.need)

            scope = Path(sidecar.read_text())
            write_scope(scope, current=9 * GIB, anonymous=9 * GIB, members=(request.owner.pid,))
            pending = path.with_suffix(".sample.pending")
            pending.symlink_to(fixture.root / "absent" / pending.name)
            program = INVOKE.read_text().split("buildlog_sample_anon() {", 1)[1].split("\n}\n", 1)[0]
            result = subprocess.run(["bash", "-c", "buildlog_sample_anon() {" + program + r'''
}
sleep() { exit 0; }
sampled=$3
date() { printf '%s\n' "$sampled"; }
buildlog_sample_anon "$1" "$2" "$BASHPID"
''', "sample-test", str(sidecar), str(path), str(int(fixture.clock.now()))],
                env=verify_test_environment(), capture_output=True, text=True, timeout=test_hang_guard.TEST_HANG_GUARD_SECS)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertIn(pending.name, result.stderr)
            self.assertFalse(pending.exists())
            pending.unlink()
            self.assertEqual(path.read_bytes(), old)

            write_scope(scope, current=GIB, anonymous=GIB, members=(request.owner.pid,))
            progress.publish_counter(sidecar, progress.ProgressCounter("test:1", 80, 100))
            history = fixture.server.progress_history
            self.assertEqual(self.current_service_need(fixture), grant.need)
            self.assertEqual(list(history.root.glob("*/*.active")), [])
            self.assertEqual(fixture.server.handle_request(wire.ReleaseRequest("finish", grant.reservation, 0)),
                             [wire.Ok()])
            self.assertEqual(fixture.history(), [])

    def test_failed_compiler_service_reads_keep_the_need_and_skip_history(self) -> None:
        with AdmissionFixture() as fixture:
            server = fixture.server
            request = fixture.request(step="build", need=4 * GIB)
            sidecar = fixture.scope(request.owner, current=GIB, anonymous=GIB)
            grant = only_admitted(server.handle_request(replace(request, sidecar=str(sidecar))))
            directory = fixture.root / "builds.slice" / "sccache.service"
            write_scope(directory, current=GIB, anonymous=GIB)
            counter = progress.ProgressCounter("build:1", 40, 100)
            progress.publish_counter(sidecar, counter)
            history = server.progress_history
            with patch.object(fixture.readings, "compilers", side_effect=lambda: gate.sccache_memory(fixture.proc.path)), patch.object(
                    history, "matching", return_value=self.profile(counter.phase, 2 * GIB)):
                for name in ("cgroup.procs", "memory.current"):
                    with self.subTest(file=name):
                        path = directory / name
                        content = path.read_text()
                        path.unlink()
                        try:
                            self.assertEqual(self.current_service_need(fixture), grant.need)
                            self.assertEqual(list(history.root.glob("*/*.active")), [])
                        finally:
                            _ = path.write_text(content)

                complete = progress.ProgressCounter(counter.phase, 80, 100)
                progress.publish_counter(sidecar, complete)
                self.assertEqual(self.current_service_need(fixture), 2 * GIB)

            path, = history.root.glob("*/*.active")
            profile = progress.read_profile_record(path)
            assert isinstance(profile, progress.RecordedProfile)
            phase, = profile.profile.phases
            self.assertEqual(phase.bins[progress.bin_index(counter.percent)], progress.UnmeasuredBin())
            self.assertEqual(phase.bins[progress.bin_index(complete.percent)], GIB)

    def test_incomplete_compiler_attribution_keeps_build_need_and_skips_history(self) -> None:
        with AdmissionFixture() as fixture:
            server = fixture.server
            request = fixture.request(step="build", need=4 * GIB)
            sidecar = fixture.scope(request.owner, current=GIB, anonymous=GIB)
            scope = Path(sidecar.read_text().strip())
            grant = only_admitted(server.handle_request(replace(request, sidecar=str(sidecar))))
            proc = fixture.proc.path
            compilers = (request.owner.pid + 1_000_000, request.owner.pid + 1_000_001)
            compiler_service = fixture.root / "builds.slice" / "sccache.service"
            write_scope(compiler_service, members=compilers, current=2 * GIB, anonymous=2 * GIB)
            tag = b"BUILDLOG_STEP_SCOPE=" + os.fsencode(scope) + b"\0"
            for pid in compilers:
                write_process(proc, pid, GIB)
                self.executable(proc, pid, "rustc")
                _ = (proc / str(pid) / "environ").write_bytes(tag)
            environment = proc / str(compilers[1]) / "environ"
            _ = environment.write_bytes(b"HOME=/fixture\0")
            incomplete = progress.ProgressCounter("build:1", 40, 100)
            progress.publish_counter(sidecar, incomplete)
            history = server.progress_history
            with patch.object(fixture.readings, "compilers", side_effect=lambda: gate.sccache_memory(proc)), patch.object(
                    history, "matching", return_value=self.profile(incomplete.phase, 2 * GIB)):
                self.assertEqual(self.current_service_need(fixture), grant.need)
                self.assertEqual(list(history.root.glob("*/*.active")), [])

                _ = environment.write_bytes(tag)
                complete = progress.ProgressCounter(incomplete.phase, 80, 100)
                progress.publish_counter(sidecar, complete)
                self.assertEqual(self.current_service_need(fixture), 2 * GIB)

            path, = history.root.glob("*/*.active")
            profile = progress.read_profile_record(path)
            assert isinstance(profile, progress.RecordedProfile)
            phase, = profile.profile.phases
            self.assertEqual(phase.bins[progress.bin_index(incomplete.percent)], progress.UnmeasuredBin())
            self.assertEqual(phase.bins[progress.bin_index(complete.percent)], 3 * GIB)

    def test_incomplete_runner_peak_keeps_the_need_until_a_record_arrives(self) -> None:
        with AdmissionFixture() as fixture:
            fixture.configure(peak_hold_seconds=1)
            request = fixture.request(step="test", need=8 * GIB, episode=f"uid:{os.getuid()}:partial-peak")
            self.executable(fixture.proc.path, request.owner.pid)
            sidecar = fixture.scope(request.owner, current=GIB, anonymous=GIB)
            grant = only_admitted(fixture.server.handle_request(replace(request, sidecar=str(sidecar))))
            path = Path(grant.max_path)
            write_peak(path, grant.need, fixture.clock.now())
            old = sampled_peak(path)
            fixture.clock.advance(10)
            self.assertLess(self.current_service_need(fixture), grant.need)

            higher_peak = grant.need + GIB
            _ = sidecar.with_suffix(".max").write_text(str(higher_peak))
            self.assertEqual(self.current_service_need(fixture), grant.need)
            self.assertEqual(sampled_peak(path), old)

            write_peak(sidecar, higher_peak, fixture.clock.now())
            self.assertEqual(self.current_service_need(fixture), grant.need)
            self.assertEqual(sampled_peak(path), sampled_peak(sidecar))
            fixture.clock.advance(10)
            self.assertLess(self.current_service_need(fixture), grant.need)

    def test_invalid_peak_record_keeps_build_and_check_needs_and_skips_history(self) -> None:
        for step in ("build", "check"):
            with self.subTest(step=step), AdmissionFixture() as fixture:
                server = fixture.server
                owner = fixture.fixture_owner(100, "owner")
                request = fixture.request(step=step, owner=owner, need=4 * GIB)
                sidecar = fixture.scope(owner, current=GIB, anonymous=GIB)
                grant = only_admitted(server.handle_request(replace(request, sidecar=str(sidecar))))
                path = Path(grant.max_path)
                timestamp = fixture.clock.now()
                write_peak(path, grant.need, timestamp, wave_at=timestamp + 1)
                torn = progress.ProgressCounter("build:1", 40, 100)
                progress.publish_counter(sidecar, torn)
                history = server.progress_history
                with patch.object(history, "matching", return_value=self.profile(torn.phase, 2 * GIB)):
                    self.assertEqual(self.current_service_need(fixture), grant.need)
                    self.assertEqual(list(history.root.glob("*/*.active")), [])

                    write_peak(path, grant.need, timestamp)
                    complete = progress.ProgressCounter(torn.phase, 80, 100)
                    progress.publish_counter(sidecar, complete)
                    self.assertLess(self.current_service_need(fixture), grant.need)
                path, = history.root.glob("*/*.active")
                profile = progress.read_profile_record(path)
                assert isinstance(profile, progress.RecordedProfile)
                phase, = profile.profile.phases
                self.assertEqual(phase.bins[progress.bin_index(torn.percent)], progress.UnmeasuredBin())
                self.assertEqual(phase.bins[progress.bin_index(complete.percent)], GIB)

    def test_stale_nextest_phase_keeps_the_accepted_need_and_skips_history(self) -> None:
        with AdmissionFixture() as fixture:
            server = fixture.server
            request = fixture.request(step="nextest", need=8 * GIB)
            self.executable(fixture.proc.path, request.owner.pid)
            sidecar = fixture.scope(request.owner, current=GIB, anonymous=GIB)
            grant = only_admitted(server.handle_request(replace(request, sidecar=str(sidecar))))
            record = replace(server.reservations[request.episode],
                             test_phase_need=admission_records.TestPhaseNeed(2 * GIB, 1, 8, 8, "same_width", 1.0))
            server.reservations[request.episode] = record
            path = Path(grant.max_path)
            now = fixture.clock.now()
            fields: dict[str, object] = {"test_phase_peak_bytes": GIB, "test_phase_started_at": now}
            write_peak(path, grant.need, now, wave_at=now - 10, phase=fields)
            self.assertEqual(self.current_service_need(fixture), 2 * GIB)
            evidence = server.system_evidence
            assert isinstance(evidence, service.SystemEvidence)

            fixture.clock.advance(1)
            complete_phase = {**fields, "test_phase_peak_bytes": 3 * GIB}
            write_peak(path, grant.need, fixture.clock.now(), wave_at=now - 10, phase=complete_phase)
            progress.publish_counter(sidecar, progress.ProgressCounter("test:1", 80, 100))
            history = server.progress_history
            with patch.object(server, "system_reader") as reader:
                reader.latest = evidence
                self.assertEqual(self.current_service_need(fixture), grant.need)
                self.assertEqual(list(history.root.glob("*/*.active")), [])

            _ = path.write_text("{")
            self.assertEqual(self.current_service_need(fixture), grant.need)
            self.assertEqual(list(history.root.glob("*/*.active")), [])

            write_peak(path, grant.need, fixture.clock.now(), wave_at=now - 10, phase=complete_phase)
            self.assertEqual(self.current_service_need(fixture), 3 * GIB)
            self.assertEqual(len(list(history.root.glob("*/*.active"))), 1)

    def test_first_peak_published_during_memory_read_keeps_the_full_need(self) -> None:
        with AdmissionFixture() as fixture:
            request = fixture.request(step="merge-gate")
            sidecar = fixture.scope(request.owner, current=GIB, anonymous=GIB)
            grant = only_admitted(fixture.server.handle_request(replace(request, sidecar=str(sidecar))))
            peak = Path(grant.max_path)
            scope_stat = Path(sidecar.read_text()) / "memory.stat"
            read_text = Path.read_text
            published = False

            def publish_first_peak(path: Path, *args: str, **kwargs: str) -> str:
                nonlocal published
                content = read_text(path, *args, **kwargs)
                if path == scope_stat and not published:
                    published = True
                    fixture.clock.advance(1)
                    write_peak(peak, grant.need, fixture.clock.now())
                return content

            self.assertFalse(peak.exists())
            with patch.object(Path, "read_text", publish_first_peak), patch.object(
                    progress.ProfileHistory, "matching", return_value=self.profile("suites:1", GIB // 2)), patch.object(
                    progress, "read_counter", return_value=progress.ProgressCounter("suites:1", 80, 100)):
                self.assertEqual(self.current_service_need(fixture), grant.need)
            self.assertTrue(published)
            inputs = fixture.server.last_inputs
            assert isinstance(inputs, admission_records.QueueInputs)
            (reading,) = (step.measured for step in inputs.running if gate.running_has_reservation(step))
            assert isinstance(reading, admission_records.ProgressAdjustedMemory)
            self.assertEqual(reading.peak_history, admission_records.PeakFileUnreadable(grant.need))

    def test_zero_is_a_complete_peak_after_decay(self) -> None:
        with AdmissionFixture() as fixture:
            _ = write_config_fixture(fixture.root / "build_admission.conf", "peak_hold_seconds.merge-gate=180\n")
            request = fixture.request(step="merge-gate", owner=fixture.proc.spawn(used=0))
            self.executable(fixture.proc.path, request.owner.pid)
            grant = only_admitted(fixture.server.handle_request(request))
            write_peak(Path(grant.max_path), grant.need, fixture.clock.now())
            fixture.clock.advance(181)
            self.assertEqual(self.current_service_need(fixture), 0)

    def test_step_attribution_requires_compiler_uses(self) -> None:
        compiler_uses = inspect.signature(gate.attributed_step_uses).parameters["compiler_uses"]
        self.assertIs(cast(object, compiler_uses.default), inspect.Parameter.empty)

    @staticmethod
    def current_service_need(fixture: AdmissionFixture) -> int:
        result = fixture.run_pass()
        room = result.policy.room
        assert isinstance(room, admission_records.MemoryRoom)
        (hold,) = room.runs
        return hold.memory.need

    def test_restart_keeps_the_full_need_for_a_fresh_wave(self) -> None:
        for step in ("merge-gate", "nextest"):
            with self.subTest(step=step), AdmissionFixture() as fixture:
                _ = write_config_fixture(fixture.root / "build_admission.conf",
                    "peak_hold_seconds.merge-gate=180\npeak_hold_seconds.nextest=180\n")
                request = fixture.request(step=step, need=8 * GIB)
                self.executable(fixture.proc.path, request.owner.pid)
                sidecar = fixture.scope(request.owner, current=GIB, anonymous=GIB)
                grant = only_admitted(fixture.server.handle_request(replace(request, sidecar=str(sidecar))))
                write_peak(Path(grant.max_path), grant.need, fixture.clock.now())
                fixture.clock.advance(181)
                self.assertLess(self.current_service_need(fixture), grant.need)
                write_peak(Path(grant.max_path), grant.need, fixture.clock.now())
                fixture.restart()
                phase = ("test:1" if step == "nextest" else "suites:1")
                phase_need = admission_records.TestPhaseNeed(GIB, 5, 8, 8, "same_width", margin=1.2)
                phase_history = (admission_records.TestPhaseStarted(fixture.clock.now(), GIB, phase_need)
                    if step == "nextest" else admission_records.NoPeakRecorded())
                with patch.object(gate, "test_phase_history", return_value=phase_history), patch.object(
                        progress.ProfileHistory, "matching", return_value=self.profile(phase, GIB)), patch.object(
                        progress, "read_counter", return_value=progress.ProgressCounter(phase, 80, 100)):
                    self.assertEqual(self.current_service_need(fixture), grant.need)
                    fixture.clock.advance(181)
                    self.assertLess(self.current_service_need(fixture), grant.need)

    def test_full_need_explanation_excludes_the_progress_window(self) -> None:
        row = self.reservation("merge-gate", need=46 * GIB // 10)
        scope = Path("/fixture/builds.slice/test.scope")
        use = admission_records.AnonymousRunUse(GIB)
        reading = admission_records.MeasuredMemory(use.bytes, anonymous=use,
            anonymous_source=admission_records.ScopeSource(scope, frozenset({100})))
        for reason, history, compiling in (
            ("compiler running", admission_records.PeakDecayed(GIB, row["need"], 1, 181, False), (scope,)),
            ("compiler running", admission_records.PeakDecayed(GIB, row["need"], 1, 181, False),
             (scope / "child.scope",)),
            ("near-peak sample", admission_records.PeakSoFar(row["need"], 1.0, 182.0,
                near_peak_is_fresh=True), ()),
        ):
            with self.subTest(reason=reason):
                adjusted = gate.progress_memory(row, replace(reading, peak_history=history),
                    gate.AttributedStepUse(use, True), progress.ProgressCounter("suites:1", 80, 100),
                    self.profile("suites:1", GIB), admission_policy_fixture(), compiling_scopes=compiling)
                (step,) = self.inputs((row,), (adjusted,)).running
                self.assertEqual(adjusted.remaining_need, row["need"])
                self.assertIn(f"full need: {reason}", gate.progress_text(adjusted))
                self.assertEqual(memory_feed.need_notes((step,)),
                    {"need_part": False, "need_reason": f"full need: {reason}"})

    def test_matched_test_progress_replaces_baseline_but_the_growing_peak_keeps_its_frozen_margin(self) -> None:
        row = self.reservation("nextest", need=20 * GIB)
        baseline = admission_records.TestPhaseNeed(8 * GIB, 5, 8, 8, "same_width", margin=1.25)
        profile = self.profile("test:1", 3 * GIB)
        for peak, expected in ((2 * GIB, 15 * GIB // 4), (10 * GIB, 25 * GIB // 2)):
            with self.subTest(peak=peak):
                reading = admission_records.MeasuredMemory(20 * GIB, anonymous=admission_records.AnonymousRunUse(GIB),
                    peak_history=admission_records.TestPhaseStarted(90, peak, baseline))
                adjusted = gate.progress_memory(row, reading, gate.AttributedStepUse(reading.anonymous, True),
                    progress.ProgressCounter("test:1", 80, 100), profile, admission_policy_fixture())
                self.assertEqual(gate.reservation_need(row, adjusted), expected)
                self.assertEqual(adjusted.peak_history, admission_records.TestPhaseStarted(90, peak, baseline))

    def test_test_phase_reset_and_missing_counter_restore_the_frozen_baseline_and_margin(self) -> None:
        row = self.reservation("nextest", need=20 * GIB)
        baseline = admission_records.TestPhaseNeed(8 * GIB, 5, 8, 8, "same_width", margin=1.25)
        reading = admission_records.MeasuredMemory(20 * GIB, anonymous=admission_records.AnonymousRunUse(GIB),
            peak_history=admission_records.TestPhaseStarted(90, 2 * GIB, baseline))
        for counter in (progress.NoCounter(), progress.ProgressCounter("test:2", 0, 100)):
            with self.subTest(counter=counter):
                profile = self.profile("test:2", GIB)
                adjusted = gate.progress_memory(row, reading, gate.AttributedStepUse(reading.anonymous, True),
                    counter, profile, admission_policy_fixture())
                self.assertEqual(gate.reservation_need(row, adjusted), 10 * GIB)
                self.assertEqual(gate.reservation_need(row, reading), 10 * GIB)

    def test_compilers_that_sccache_runs_count_in_the_step_that_names_their_scope(self) -> None:
        # The user, 11-16: "uses 0.0 has to be a bug". A build's compilers ran in sccache.service.
        row = self.reservation(need=10 * GIB)
        scope = Path("/cgroup/builds.slice/run-build.scope")
        reading = admission_records.MeasuredMemory(GIB, anonymous=admission_records.AnonymousRunUse(GIB // 10),
            anonymous_source=admission_records.ScopeSource(scope, frozenset({100})))
        compilers = admission_records.CompilerServiceMemory(2 * GIB, pid=7, jobs=(
            admission_records.CompilerJob(scope, admission_records.AnonymousRunUse(6 * GIB)),
            admission_records.CompilerJob(Path("/cgroup/builds.slice/run-ended.scope"), admission_records.AnonymousRunUse(GIB))))
        base = self.inputs((row,), (reading,))
        inputs = replace(base, running=(*base.running, admission_records.RunningStep(
            "", "sccache.service", "compile", "builds.slice", 0, compilers, pid=7)))
        (_, _, use), = gate.attributed_step_uses(inputs, compiler_uses=gate.compiler_job_uses(inputs.running).uses)
        self.assertEqual(use, gate.AttributedStepUse(admission_records.AnonymousRunUse(6 * GIB + GIB // 10), True))
        room = gate.inputs_room(inputs, admission_policy_fixture())
        assert isinstance(room, admission_records.MemoryRoom)
        self.assertEqual((room.used, room.kept), (6 * GIB + GIB // 10, 10 * GIB - 6 * GIB - GIB // 10))

    def test_descendant_compiler_job_counts_once_in_the_nearest_reserved_scope(self) -> None:
        scope = Path("/cgroup/builds.slice/run-build.scope")
        child_scope = scope / "child.scope"
        parent = self.reservation(identity="parent")
        child: admission_records.Reservation = {**self.reservation(identity="child"), "pid": 101}
        use = admission_records.AnonymousRunUse
        readings = (
            admission_records.MeasuredMemory(3 * GIB, anonymous=use(3 * GIB),
                anonymous_source=admission_records.ScopeSource(scope, frozenset({100, 101}))),
            admission_records.MeasuredMemory(GIB, anonymous=use(GIB),
                anonymous_source=admission_records.ScopeSource(child_scope, frozenset({101}))),
        )
        inputs = self.inputs((parent, child), readings)
        job_uses = {child_scope / "job.scope": use(4 * GIB)}
        attributed = gate.attributed_step_uses(inputs, compiler_uses=job_uses)
        self.assertEqual(tuple(memory.use for _, _, memory in attributed), (use(2 * GIB), use(5 * GIB)))

    def test_sccache_reading_groups_its_compilers_by_step_scope_and_keeps_the_rest(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            service = root / "builds.slice" / "sccache.service"
            service.mkdir(parents=True)
            _ = (service / "memory.current").write_text(str(9 * GIB) + "\n")
            _ = (service / "memory.stat").write_text(f"anon {8 * GIB}\nshmem 0\ninactive_file 0\n")
            _ = (service.parent / "memory.stat").write_text(f"anon {8 * GIB}\nshmem 0\n")
            _ = (service / "cgroup.procs").write_text("10\n11\n12\n13\n")
            proc = root / "proc"
            scope = "/cgroup/run-build.scope"
            for pid, program, kib, environment in ((10, "sccache", 2 * 1024 * 1024, b"HOME=/h\0"),
                    (11, "rustc", 3 * 1024 * 1024, b"HOME=/h\0BUILDLOG_STEP_SCOPE=" + scope.encode() + b"\0"),
                    (12, "cc", 1024 * 1024, b"BUILDLOG_STEP_SCOPE=" + scope.encode() + b"\0"),
                    (13, "rustc", 2 * 1024 * 1024, b"BUILDLOG_STEP_SCOPE=/cgroup/run-other.scope\0")):
                write_process(proc, pid, kib * 1024)
                self.executable(proc, pid, program)
                folder = proc / str(pid)
                _ = (folder / "comm").write_text(program + "\n")
                _ = (folder / "environ").write_bytes(environment)
            with patch.dict(os.environ, {"BUILDLOG_BUILDS_CGROUP": str(root / "builds.slice")}):
                reading, = gate.sccache_memory(proc)
                (proc / "12" / "environ").unlink()
                missing_environment, = gate.sccache_memory(proc)
                _ = (proc / "12" / "environ").write_bytes(b"BUILDLOG_STEP_SCOPE=" + scope.encode() + b"\0")
                status = proc / "12" / "status"
                status.unlink()
                status.mkdir()
                unreadable_status, = gate.sccache_memory(proc)
                step = admission_records.RunningStep("", "sccache.service", "compile", "builds.slice", 0,
                                                     unreadable_status, pid=10)
                entry = admission_records.ExplainedRunningStep(
                    step, admission_records.AdmissionTimeNotRecorded(), 0, 7 * GIB, 7 * GIB)
                tools = memory_feed.build_tool_ram((entry,), queued_use=2 * GIB)
            self.assertEqual(tools, memory_feed.BuildToolRam(rust_analyzer=0, sccache=6 * GIB, other=0))
            assert isinstance(reading, admission_records.CompilerServiceMemory)
            self.assertEqual(reading.pid, 10)
            self.assertEqual(reading.jobs, (
                admission_records.CompilerJob(Path(scope), admission_records.AnonymousRunUse(4 * GIB)),
                admission_records.CompilerJob(Path("/cgroup/run-other.scope"), admission_records.AnonymousRunUse(2 * GIB))))
            self.assertEqual(reading.bytes, 3 * GIB)
            assert isinstance(missing_environment, admission_records.CompilerServiceMemory)
            self.assertEqual(missing_environment.anonymous_source, admission_records.NoSource())
            self.assertEqual(missing_environment.jobs, (
                admission_records.CompilerJob(Path(scope), admission_records.AnonymousRunUse(3 * GIB)),
                admission_records.CompilerJob(Path("/cgroup/run-other.scope"), admission_records.AnonymousRunUse(2 * GIB))))
            self.assertEqual(missing_environment.bytes, 4 * GIB)
            assert isinstance(unreadable_status, admission_records.CompilerServiceMemory)
            self.assertEqual(unreadable_status.anonymous_source, reading.anonymous_source)
            self.assertEqual(unreadable_status.bytes, 7 * GIB)
            self.assertEqual(len(unreadable_status.jobs), 2)
            self.assertIsInstance(unreadable_status.jobs[0].use, admission_records.RunUseUnavailable)
            attribution = gate.compiler_job_uses((step,))
            self.assertEqual(attribution.completeness, gate.COMPLETE_READ)
            for job in unreadable_status.jobs:
                completeness = gate.memory_completeness(
                    admission_records.MeasuredMemory(GIB, anonymous=admission_records.AnonymousRunUse(GIB)),
                    compiler=attribution.completeness, attributed=attribution.uses[job.scope])
                if job.scope == Path(scope):
                    self.assertIsInstance(completeness, gate.IncompleteRead)
                else:
                    self.assertEqual(completeness, gate.COMPLETE_READ)
            self.assertEqual(unreadable_status.jobs[1:], (reading.jobs[1],))

    def test_sccache_reading_distinguishes_no_job_from_an_incomplete_read(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            service = root / "builds.slice" / "sccache.service"
            service.mkdir(parents=True)
            _ = (service / "memory.current").write_text(str(GIB))
            _ = (service / "memory.stat").write_text(f"anon {GIB}\nshmem 0\ninactive_file 0\n")
            proc = root / "proc"
            member = proc / "7"
            write_process(proc, 7, GIB)
            self.executable(proc, 7, "sccache")
            _ = (member / "comm").write_text("sccache\n")
            environment = member / "environ"
            _ = environment.write_bytes(b"HOME=/h\0")
            members = service / "cgroup.procs"
            _ = members.write_text("7\n")
            with patch.dict(os.environ, {"BUILDLOG_BUILDS_CGROUP": str(service.parent)}):
                complete, = gate.sccache_memory(member.parent)
                environment.unlink()
                missing_environment, = gate.sccache_memory(member.parent)
                members.unlink()
                missing_members, = gate.sccache_memory(member.parent)
                members.mkdir()
                unreadable_members, = gate.sccache_memory(member.parent)
            self.assertEqual(complete, admission_records.CompilerServiceMemory(GIB, pid=7,
                anonymous_source=admission_records.ScopeSource(service, frozenset({7}))))
            step = admission_records.RunningStep("", "sccache.service", "compile", "builds.slice", 0, complete, pid=7)
            inputs = replace(self.inputs((), ()), running=(step,))
            captured = gate.queue_read_from(inputs, admission_policy_fixture())
            self.assertEqual(captured.explanation.decided_from.running, (step,))
            self.assertEqual(captured.view.running, (
                replace(step, measured=admission_records.CompilerServiceMemory(GIB, pid=7)),))
            for name, reading, pid in (
                ("missing environment", missing_environment, 7),
                ("missing members", missing_members, admission_records.PidNotRecorded()),
                ("unreadable members", unreadable_members, admission_records.PidNotRecorded()),
            ):
                with self.subTest(name=name):
                    assert isinstance(reading, admission_records.CompilerServiceMemory)
                    self.assertEqual(reading.bytes, GIB)
                    self.assertEqual(reading.pid, pid)
                    self.assertIsInstance(reading.compiler_evidence, admission_records.CompilerEvidenceIncomplete)

    def test_reused_compiler_service_pid_marks_evidence_incomplete(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            scope = root / "builds.slice" / "sccache.service"
            proc = root / "proc"
            pid = 11
            write_scope(scope, members=(pid,), current=GIB, anonymous=GIB)
            write_process(proc, pid, GIB, start="10")
            process = proc / str(pid)
            _ = (process / "comm").write_text("verify\n")
            _ = (process / "environ").write_bytes(b"HOME=/fixture\0")
            self.executable(proc, pid)
            named_step_scope = gate.named_step_scope

            def replace_process(member: int, path: Path) -> Path | gate.NoStepScope:
                result = named_step_scope(member, path)
                write_process(proc, pid, GIB, start="11")
                self.executable(proc, pid, "rustc")
                return result

            with patch.dict(os.environ, {"BUILDLOG_BUILDS_CGROUP": str(scope.parent)}), patch.object(
                    gate, "named_step_scope", side_effect=replace_process):
                (reading,) = gate.sccache_memory(proc)
            assert isinstance(reading, admission_records.CompilerServiceMemory)
            self.assertIsInstance(reading.compiler_evidence, admission_records.CompilerEvidenceIncomplete)

    def test_compiler_service_excludes_a_pid_reused_after_the_membership_read(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            scope = root / "builds.slice" / "sccache.service"
            proc = root / "proc"
            pid = 11
            write_scope(scope, members=(pid,), current=GIB, anonymous=GIB)
            write_process(proc, pid, GIB, start="10")
            self.executable(proc, pid, "rustc")
            process = proc / str(pid)
            _ = (process / "comm").write_text("rustc\n")
            _ = (process / "environ").write_bytes(b"BUILDLOG_STEP_SCOPE=/fixture/build.scope\0")
            read_text = Path.read_text
            replaced = False

            def reuse_after_membership(path: Path, encoding: str | None = None, errors: str | None = None) -> str:
                nonlocal replaced
                content = read_text(path, encoding=encoding, errors=errors)
                if path == scope / "cgroup.procs" and not replaced:
                    replaced = True
                    _ = path.write_text("")
                    write_process(proc, pid, 2 * GIB, start="11")
                return content

            with patch.dict(os.environ, {"BUILDLOG_BUILDS_CGROUP": str(scope.parent)}), patch.object(
                    Path, "read_text", reuse_after_membership):
                (reading,) = gate.sccache_memory(proc)
            assert isinstance(reading, admission_records.CompilerServiceMemory)
            self.assertTrue(replaced)
            self.assertIsInstance(reading.compiler_evidence, admission_records.CompilerEvidenceIncomplete)
            self.assertEqual(reading.jobs, ())
            self.assertEqual(reading.bytes, GIB)

    def test_shared_process_use_is_counted_once_before_distinct_step_profiles_are_grouped(self) -> None:
        rows = (self.reservation("build", identity="z-parent"), self.reservation("clippy", identity="a-child"))
        source = admission_records.ProcessSource((admission_records.ProcessAnonymousUse(100, admission_records.AnonymousRunUse(3 * GIB)),))
        shared = admission_records.MeasuredMemory(20 * GIB, swap_bytes=9 * GIB,
            anonymous=admission_records.AnonymousRunUse(3 * GIB), anonymous_source=source)
        readings = (shared, shared)
        inputs = self.inputs(rows, readings)
        attributed = tuple(item[2] for item in gate.attributed_step_uses(inputs, compiler_uses=gate.compiler_job_uses(inputs.running).uses))
        self.assertEqual(attributed, (gate.AttributedStepUse(admission_records.AnonymousRunUse(0), False),
                                     gate.AttributedStepUse(admission_records.AnonymousRunUse(3 * GIB), True)))
        adjusted = tuple(gate.progress_memory(row, reading, use,
            progress.ProgressCounter("build:1", 80, 100), self.profile("build:1", peak), admission_policy_fixture())
            for row, reading, use, peak in zip(rows, readings, attributed, (2 * GIB, 4 * GIB), strict=True))
        room = gate.inputs_room(self.inputs(rows, adjusted), admission_policy_fixture())
        assert isinstance(room, admission_records.MemoryRoom)
        hold, = room.runs
        self.assertEqual(hold.memory.need, 6 * GIB)
        self.assertEqual(hold.memory.use, admission_records.AnonymousRunUse(3 * GIB))
        self.assertEqual(hold.bytes, 3 * GIB)


class ProcessRunUseTests(unittest.TestCase):
    @cached_property
    def fixture(self) -> AdmissionFixture:
        return self.enterContext(AdmissionFixture())

    @override
    def setUp(self) -> None:
        self.process(100, parent=1, resident=4 * GIB, anonymous=2 * GIB, swap=GIB)
        self.process(101, parent=100, resident=2 * GIB, anonymous=GIB, swap=GIB // 2)
        self.process(200, parent=1, resident=20 * GIB, anonymous=15 * GIB, swap=8 * GIB)

    def process(self, pid: int, *, parent: int, resident: int, anonymous: int, swap: int) -> None:
        write_process(self.fixture.proc.path, pid, resident, parent=parent,
                      anonymous=anonymous, swap=swap)

    def reservation(self, name: str, pid: int, *, scope: str = "", need: int = 6 * GIB) -> Path:
        sidecar = ""
        if scope:
            path = self.fixture.root / f"{name}.cgroup"
            _ = path.write_text(scope)
            sidecar = str(path)
        row: dict[str, object] = {
            "pid": pid, "start_time": str(pid), "need": need, "repo": "test", "step": "gate",
            "worktree": "/tmp/fixture", "sidecar": sidecar,
            "admitted_at": store.utc_iso(self.fixture.clock.now() - 180),
            "test_threads": None, "call_id": None, "reservation_id": name,
        }
        path = self.fixture.state_dir / f"{name}.reservation"
        _ = path.write_text(json.dumps(row))
        return path

    def captured(self) -> admission_records.QueueInputs:
        return fixture_queue_inputs(self.fixture.state_dir, gate.process_table(self.fixture.proc.path),
                                    self.fixture.clock.now(), admission_policy_fixture())

    def room(self) -> admission_records.MemoryRoom:
        inputs = self.captured()
        room = gate.inputs_room(inputs, admission_policy_fixture())
        assert isinstance(room, admission_records.MemoryRoom)
        return room

    def scope(self) -> Path:
        sidecar = self.fixture.scope(wire.Owner(100, "100"), folder="builds.slice/holder.scope",
            members=(100, 101), current=10 * GIB, anonymous=5 * GIB, swap=3 * GIB)
        return Path(sidecar.read_text())

    def test_unscoped_run_uses_only_its_tree_anonymous_memory_for_the_cap_and_keep_aside(self) -> None:
        _ = self.reservation("holder", 100)
        for shared, resident, used, kept in ((0, 6, 3, 3), (3, 9, 6, 0)):
            with self.subTest(shared=shared):
                status = self.fixture.proc.path / "100/status"
                _ = status.write_text(
                    f"VmRSS: {(4 + shared) * GIB // 1024} kB\nRssAnon: {2 * GIB // 1024} kB\n"
                    + f"RssShmem: {shared * GIB // 1024} kB\nVmSwap: {GIB // 1024} kB\n")
                inputs = self.captured()
                reading = inputs.running[0].measured
                assert isinstance(reading, admission_records.MeasuredMemory)
                self.assertEqual((reading.bytes, reading.swap_bytes), (resident * GIB, 3 * GIB // 2))
                self.assertEqual(reading.anonymous, admission_records.AnonymousRunUse(used * GIB))
                self.assertEqual(reading.anonymous_source, admission_records.ProcessSource((
                    admission_records.ProcessAnonymousUse(100, admission_records.AnonymousRunUse((2 + shared) * GIB)),
                    admission_records.ProcessAnonymousUse(101, admission_records.AnonymousRunUse(GIB)))))
                room = self.room()
                self.assertEqual(room.used, used * GIB)
                self.assertEqual(room.kept, kept * GIB)
                self.assertEqual(room.cap, room.available + used * GIB - room.safety)
                self.assertEqual(room.room, room.available - room.safety - kept * GIB)

    def test_scoped_run_uses_memory_stat_instead_of_process_anonymous_memory(self) -> None:
        scope = self.scope()
        _ = (self.fixture.proc.path / "100/status").write_text("VmRSS: 4194304 kB\nVmSwap: 1048576 kB\n")
        _ = self.reservation("scoped", 100, scope=str(scope))
        cases = ((5, 0, 10, 5, 1), (1, 27, 30, 28, 0))
        for anon, shmem, current, used, kept in cases:
            with self.subTest(anon=anon, shmem=shmem):
                _ = (scope / "memory.current").write_text(str(current * GIB))
                _ = (scope / "memory.stat").write_text(
                    f"anon {anon * GIB}\nshmem {shmem * GIB}\ninactive_file 0\n")
                reading = self.captured().running[0].measured
                assert isinstance(reading, admission_records.MeasuredMemory)
                self.assertEqual(reading.anonymous_source, admission_records.ScopeSource(scope, frozenset({100, 101})))
                self.assertEqual(reading.anonymous, admission_records.AnonymousRunUse(used * GIB))
                self.assertEqual((reading.bytes, reading.swap_bytes), (current * GIB, 3 * GIB))
                room = self.room()
                self.assertEqual(room.used, used * GIB)
                self.assertEqual(room.kept, kept * GIB)
                self.assertEqual(room.cap, room.available + used * GIB - room.safety)

    def test_missing_or_invalid_process_anonymous_memory_keeps_the_run_unavailable(self) -> None:
        _ = self.reservation("holder", 100)
        status = self.fixture.proc.path / "101/status"
        for content in ("VmRSS: 2097152 kB\nVmSwap: 524288 kB\n",
                        "VmRSS: 2097152 kB\nRssAnon: invalid kB\nRssShmem: 0 kB\n", "VmRSS: 2097152 kB\nRssAnon: -1 kB\nRssShmem: 0 kB\n"):
            with self.subTest(status=content):
                status.unlink(missing_ok=True)
                _ = status.write_text(content)
                room = self.room()
                self.assertIsInstance(room.cap, admission_records.CapUnavailable)
                hold, = room.runs
                self.assertIsInstance(hold.memory.use, admission_records.RunUseUnavailable)
                assert isinstance(hold.memory.use, admission_records.RunUseUnavailable)
                self.assertIn(str(status), hold.memory.use.reason)
                self.assertEqual(hold.bytes, 6 * GIB)

    def test_a_missing_or_zombie_child_adds_no_use_and_keeps_the_cap_available(self) -> None:
        _ = self.reservation("holder", 100)
        status = self.fixture.proc.path / "101/status"
        for content in (None, "Name: fixture\nState: Z (zombie)\n"):
            with self.subTest(status=content):
                status.unlink(missing_ok=True)
                if content is not None:
                    _ = status.write_text(content)
                room = self.room()
                self.assertEqual(room.used, 2 * GIB)
                self.assertEqual(room.kept, 4 * GIB)
                self.assertEqual(room.cap, room.available + 2 * GIB - room.safety)

    def test_a_denied_status_keeps_the_run_unavailable_and_names_its_file(self) -> None:
        _ = self.reservation("holder", 100)
        denied = self.fixture.proc.path / "101/status"
        read_bytes = Path.read_bytes

        def read_private(path: Path) -> bytes:
            if path == denied:
                raise PermissionError(13, "Permission denied", str(path))
            return read_bytes(path)

        with patch.object(Path, "read_bytes", read_private):
            room = self.room()
        self.assertIsInstance(room.cap, admission_records.CapUnavailable)
        hold, = room.runs
        assert isinstance(hold.memory.use, admission_records.RunUseUnavailable)
        self.assertIn(str(denied), hold.memory.use.reason)
        self.assertIn("holder", queue_evidence.room_text(room))

    def test_a_scope_child_removed_during_the_walk_does_not_hide_live_use(self) -> None:
        scope = self.scope()
        child = scope / "ended.scope"
        child.mkdir()
        _ = (child / "cgroup.procs").write_text("200\n")
        read_text = Path.read_text

        def remove_child(path: Path, encoding: str | None = None, errors: str | None = None) -> str:
            if path == child / "cgroup.procs":
                path.unlink()
                child.rmdir()
                raise FileNotFoundError(2, "No such file or directory", str(path))
            return read_text(path, encoding=encoding, errors=errors)

        with patch.object(Path, "read_text", remove_child):
            reading = gate.scope_memory(scope, gate.ScopeMembershipPass())
        self.assertEqual(reading.anonymous, admission_records.AnonymousRunUse(5 * GIB))
        self.assertEqual(reading.anonymous_source, admission_records.ScopeSource(scope, frozenset({100, 101})))

    def test_two_reservations_over_one_tree_count_anonymous_use_once(self) -> None:
        _ = self.reservation("first", 100)
        for pid in (100, 101):
            with self.subTest(second_root=pid):
                _ = self.reservation("second", pid)
                room = self.room()
                self.assertEqual(room.used, 3 * GIB)
                self.assertEqual(sum(run.memory.need for run in room.runs), 12 * GIB)
                self.assertEqual(room.kept, 9 * GIB)
                self.assertEqual(room.cap, room.available + 3 * GIB - room.safety)

    def test_tree_inside_a_read_scope_counts_anonymous_use_once_in_either_order(self) -> None:
        scope = self.scope()
        for scoped_first in (True, False):
            with self.subTest(scoped_first=scoped_first):
                for path in self.fixture.state_dir.glob("*.reservation"):
                    path.unlink()
                _ = self.reservation("a" if scoped_first else "b", 100, scope=str(scope))
                _ = self.reservation("b" if scoped_first else "a", 101)
                room = self.room()
                self.assertEqual(room.used, 5 * GIB)
                self.assertEqual(room.kept, 7 * GIB)
                self.assertEqual(room.cap, room.available + 5 * GIB - room.safety)

    def test_nested_and_equal_readings_assign_shared_use_to_the_child_in_both_orders(self) -> None:
        self.process(100, parent=1, resident=4 * GIB, anonymous=0, swap=0)
        self.process(101, parent=100, resident=4 * GIB, anonymous=4 * GIB, swap=0)
        for kind in ("process tree", "scope tree", "same scope", "same process set"):
            with self.subTest(kind=kind):
                for path in self.fixture.state_dir.glob("*.reservation"):
                    path.unlink()
                parent_scope = child_scope = ""
                child_pid = 101
                if kind in ("scope tree", "same scope"):
                    parent_sidecar = self.fixture.scope(wire.Owner(100, "100"), folder="shared.scope",
                        members=(100, 101), current=4 * GIB, anonymous=4 * GIB)
                    parent_scope = parent_sidecar.read_text()
                    if kind == "scope tree":
                        child_sidecar = self.fixture.scope(wire.Owner(101, "101"), folder="shared.scope/child.scope",
                            members=(101,), current=4 * GIB, anonymous=4 * GIB)
                        child_scope = child_sidecar.read_text()
                    else:
                        child_scope = parent_scope
                elif kind == "same process set":
                    child_pid = 100
                _ = self.reservation("z-parent", 100, scope=parent_scope, need=2 * GIB)
                _ = self.reservation("a-child", child_pid, scope=child_scope, need=6 * GIB)
                inputs = self.captured()
                head: admission_records.Waiter = {"pid": 300, "start_time": "300", "since": inputs.now,
                    "need": GIB, "step": "check", "folder": "/tmp/waiter"}
                decisions: list[admission_records.AdmissionDecision] = []
                for reverse in (False, True):
                    ordered_inputs = replace(inputs, host=admission_records.HostMemory(8 * GIB, 60 * GIB),
                        reservations=tuple(reversed(inputs.reservations)) if reverse else inputs.reservations,
                        running=tuple(reversed(inputs.running)) if reverse else inputs.running,
                        ordered=[(Path("waiter.waiting"), gate.rank_waiter(head, admission_records.NormalOrder()))])
                    result = gate.admission_pass(ordered_inputs, inputs.now, admission_policy_fixture())
                    room = result.policy.room
                    assert isinstance(room, admission_records.MemoryRoom)
                    holds = {hold.memory.owner: hold for hold in room.runs}
                    self.assertEqual(holds["a-child"].memory.use, admission_records.AnonymousRunUse(4 * GIB))
                    self.assertEqual(holds["z-parent"].memory.use, admission_records.AnonymousRunUse(0))
                    self.assertEqual({owner: hold.bytes for owner, hold in holds.items()},
                                     {"a-child": 2 * GIB, "z-parent": 2 * GIB})
                    self.assertEqual(room.used, 4 * GIB)
                    self.assertEqual(room.kept, 4 * GIB)
                    self.assertEqual(result.rows[0].decision.state, "admit")
                    decisions.append(result.rows[0].decision)
                self.assertEqual(decisions[0], decisions[1])

    def test_unowned_scope_subtracts_tree_resident_bytes_and_swap_separately(self) -> None:
        _ = self.scope()
        path = self.reservation("holder", 100)
        readings = gate.unowned_slice_memory([gate.read_reservation(path)],
            gate.process_table(self.fixture.proc.path), self.fixture.proc.path, membership=gate.ScopeMembershipPass())
        reading, = readings
        self.assertEqual(reading.bytes, 4 * GIB)
        self.assertEqual(reading.swap_bytes, 3 * GIB // 2)

    def test_queue_place_sampler_keeps_resident_bytes_separate_from_anonymous_use_and_swap(self) -> None:
        import threading
        from scripts.build_queue import queue_place as queue

        sidecar = self.fixture.root / "sample.cgroup"
        _ = sidecar.write_text("")
        path = self.fixture.root / "sample"

        class SingleSampleQueuePlace(queue.QueuePlace):
            def sample_once(self) -> None:
                stopped = threading.Event()
                stopped.set()
                self._sample(queue.ProgramTree(100), stopped)

        place = SingleSampleQueuePlace(path, sidecar, configuration=admission_configuration_fixture())
        with patch.object(queue, "program_members", return_value={100: "100", 101: "101"}):
            place.sample_once()
        self.assertEqual(place.peak_bytes, 6 * GIB)
        self.assertEqual(sampled_peak(path).peak, 6 * GIB)

    def test_merge_gate_context_holder_without_a_scope_gets_a_cap_value(self) -> None:
        from scripts.build_queue.queue_place import queue_place

        self.fixture.configure(**{"program_first_peak_gib.gate": 6})
        checkout = self.fixture.root / ".claude"
        checkout.mkdir()
        _ = subprocess.run(["git", "init", "-q", str(checkout)], check=True)
        _ = subprocess.run(["git", "-C", str(checkout), "remote", "add", "origin",
                            "git@github.com:hanallc/claude_commands.git"], check=True)
        pid = os.getpid()
        owner = self.fixture.fixture_owner(pid, str(pid))
        self.process(pid, parent=1, resident=4 * GIB, anonymous=2 * GIB, swap=GIB)
        with patch.object(admission_records, "process_start_time", return_value=owner.start_time), self.fixture.serving():
            with queue_place("gate", checkout):
                with self.fixture.loop_turn():
                    _ = self.fixture.run_pass()
                    records = list(self.fixture.server.reservations.values())
                    self.assertEqual(len(records), 1)
                    record = records[0]
                    path, row = Path(record.path), service.reservation_row(record)
                    self.assertEqual(row["pid"], pid)
                    self.assertEqual(row["step"], "gate")
                    self.assertEqual(record.queue_waiter.get("repository_name"), "claude_commands")
                    self.assertEqual(Path(row["sidecar"]).read_text(), "")
                    reading = gate.reservation_memory(path, row,
                        datetime.fromtimestamp(self.fixture.clock.now(), UTC),
                        gate.process_table(self.fixture.proc.path), self.fixture.proc.path, admission_policy_fixture())
                    assert isinstance(reading, admission_records.MeasuredMemory)
                    self.assertEqual(reading.anonymous, admission_records.AnonymousRunUse(2 * GIB))
                    reply, = self.fixture.server.handle_request(wire.ExplainRequest())
                    assert isinstance(reply, wire.ExplainReply)
                    room = reply.explanation.room
                    assert isinstance(room, admission_records.MemoryRoom)
                    self.assertEqual(room.cap, room.available + 2 * GIB - room.safety)
                    self.assertEqual(room.kept, max(0, row["need"] - 2 * GIB))


class ProcessMemoryTests(unittest.TestCase):

    def test_scope_membership_reads_a_deep_tree_without_recursion(self) -> None:
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            leaf = root
            for _level in range(520):
                _ = (leaf / "cgroup.procs").write_text("")
                leaf /= "d"
                leaf.mkdir()
            _ = (leaf / "cgroup.procs").write_text("123\n")
            membership = gate.ScopeMembershipPass()
            self.assertEqual(membership.read(root), {123})
            with (patch.object(Path, "read_text", side_effect=AssertionError("membership read twice")),
                  patch.object(Path, "iterdir", side_effect=AssertionError("directory listed twice"))):
                self.assertEqual(membership.read(root / "d"), {123})
            _ = (leaf / "cgroup.procs").write_text("234\n")
            self.assertEqual(gate.ScopeMembershipPass().read(leaf), {234})

    def test_tree_counts_resident_bytes_and_records_swap_separately(self) -> None:
        with tempfile.TemporaryDirectory() as folder:
            proc = Path(folder)
            for pid, parent, state, start, resident, swap in (
                (100, 1, "S", "start", 10, 2), (101, 100, "S", "child", 20, 3),
                (102, 101, "S", "leaf", 30, 4), (103, 1, "S", "other", 500, 400),
                (104, 100, "Z", "dead", 200, 100),
            ):
                path = proc / str(pid)
                path.mkdir()
                fields = [state, str(parent), *(["0"] * 17), start]
                _ = (path / "stat").write_text(f"{pid} (test process) " + " ".join(fields))
                _ = (path / "status").write_text(
                    f"VmRSS: {resident} kB\nRssAnon: {resident // 2} kB\nRssShmem: 0 kB\nVmSwap: {swap} kB\n")
            processes = gate.process_table(proc)
            self.assertEqual(gate.tree_memory(100, "start", processes, proc),
                             admission_records.MeasuredMemory(60 * 1024, swap_bytes=9 * 1024,
                                 anonymous=admission_records.AnonymousRunUse(30 * 1024), anonymous_source=admission_records.ProcessSource((
                                     admission_records.ProcessAnonymousUse(100, admission_records.AnonymousRunUse(5 * 1024)),
                                     admission_records.ProcessAnonymousUse(101, admission_records.AnonymousRunUse(10 * 1024)),
                                     admission_records.ProcessAnonymousUse(102, admission_records.AnonymousRunUse(15 * 1024))))))
            self.assertEqual(gate.tree_memory(100, "reused", processes, proc), admission_records.GoneMemory())
            self.assertEqual(gate.tree_memory(999, "gone", processes, proc), admission_records.GoneMemory())

    def test_swap_release_does_not_make_a_reservation_the_blocker(self) -> None:
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            proc = root / 'proc'
            for pid, start in ((100, 'holder'), (200, 'other'), (400, 'waiter')):
                process = proc / str(pid)
                process.mkdir(parents=True)
                fields = ['S', '1', *['0'] * 17, start]
                _ = (process / 'stat').write_text(f'{pid} (test process) ' + ' '.join(fields))
            _ = (proc / '100/status').write_text(f'VmRSS: {GIB // 1024} kB\nVmSwap: {15 * GIB // 1024} kB\n')
            _ = (proc / '100/environ').write_bytes(b'CLAUDE_CODE_SESSION_ID=owner-id\x00CLAUDE_SESSION_NAME=owner-name\x00')
            directory = gate.admission_dir(root)
            reservation: dict[str, object] = {'pid': 100, 'start_time': 'holder', 'need': 16 * GIB, 'repo': 'test', 'step': 'check', 'worktree': 'test', 'sidecar': '', 'admitted_at': store.utc_iso(NOW.timestamp() - 120), 'test_threads': None, 'call_id': None}
            _ = (directory / '100.reservation').write_text(json.dumps(reservation))
            _ = (proc / '200/status').write_text(f'VmRSS: {GIB // 1024} kB\nVmSwap: 0 kB\n')
            other = dict(reservation, pid=200, start_time='other', need=GIB)
            _ = (directory / '200.reservation').write_text(json.dumps(other))
            waiter = directory / '400-waiter.waiting'
            _ = waiter.write_text(json.dumps({'pid': 400, 'start_time': 'waiter', 'need': 12 * GIB, 'since': NOW.timestamp()}))
            environment = fake_memory_readings(root, available_kib=2 * GIB // 1024, total_kib=60 * GIB // 1024)
            config = root / 'build_admission.conf'
            write_memory_config(config)
            environment.update({'BUILDLOG_DIR': str(root), 'BUILDLOG_PROC': str(proc), 'LINT_CONFIG_FILE': str(config)})
            with patch.dict(os.environ, environment), patch.object(time, 'time', return_value=NOW.timestamp()):
                inputs = fixture_queue_inputs(directory, gate.process_table(proc), NOW_EPOCH, admission_policy_fixture())
                inputs = replace(inputs, blockers_for=frozenset({"400-waiter"}))
                result = gate.admission_pass(inputs, NOW_EPOCH, admission_policy_fixture())
                self.assertIsInstance(result.rows[0].blocker, gate.NoSingleBlocker)


class ValidateCIAdmissionTests(SeededExampleWorkspaceFixture):
    def test_validate_ci_passes_the_showrunner_session_to_nextest(self) -> None:
        from scripts.build_queue.admission_test_support import caller_admission
        from scripts.production import staff

        _ = self.package("fixture")
        git = self.root / "stubs/git"
        git_commands = (
            '    *" diff "*|*" ls-files "*|*" ls-tree "*|*" read-tree "*|*" add -A "*) : ;;',
            '    *" write-tree "*) printf "fixed-tree\\n" ;;',
            '    *"rev-parse --git-path "*) printf "%s/%s\\n" "$PACKAGE_ROOT" "$3" ;;',
        )
        _ = git.write_text(git.read_text().replace(
            '    *" ls-tree "*) : ;;', "\n".join(git_commands)))
        session = staff.StaffId("b6374931-fe3a-4f6d-96b7-ad20415a8346")
        runner = staff.StaffRow(session, "showrunner", "spacetime", staff.StaffRoot(), current_session=session)
        _ = Path(self.environment["STAFF_FILE"]).write_text(json.dumps({"schema": 2, "rows": [runner.to_json()]}))
        cargo = self.root / "stubs/cargo"
        _ = cargo.write_text("""#!/bin/sh
if [ "$1" = metadata ]; then
    printf '%s\n' "$TEST_METADATA"
else
    printf '%s\n' "$*" >> "$CARGO_CALLS"
fi
""")
        taplo = self.root / "stubs/taplo"
        _ = taplo.write_text("#!/bin/sh\nexit 0\n")
        taplo.chmod(0o755)
        lint_config = self.root / ".claude/scripts/lint/lint_config.sh"
        _ = lint_config.write_text('lint_config_enabled() { [ "$1" != mend ]; }\n'
                                    + 'lint_config_skip_notice() { :; }\n')
        self.environment.update({
            "TEST_METADATA": json.dumps(workspace_metadata(self.root)), "VALIDATE_QUICK": "0",
            "BUILDLOG_OFF": "0", "BUILDLOG_UNIT": "", "BUILDLOG_OWNER_STAFF_ID": "",
            "CLAUDE_CODE_SESSION_ID": session, "CLAUDE_SESSION_NAME": "", "CLAUDE_SESSION_FOLDER": "spacetime",
            "CARGO_TARGET_DIR": str(self.root / "target"),
            "LINT_SKIP_SWEEP": "1", "BUILDLOG_SYNC": "1",
        })
        fixture = caller_admission(self, self.root, self.environment)
        observed: dict[str, tuple[str, str, str]] = {}

        def capture(reply: wire.Reply) -> wire.Reply:
            grant = reply.grant if isinstance(reply, wire.LocalPlacementGranted) else reply
            if isinstance(grant, wire.Admitted):
                reservation, = (record for record in fixture.server.reservations.values()
                                 if record.reservation_id == grant.reservation)
                if reservation.step == "nextest":
                    row = reservation.queue_waiter
                    observed[grant.reservation] = (row.get("session_id", ""), row.get("session_name", ""), row.get("unit", ""))
            return reply

        fixture.server.reply_filter = capture
        validate = Path(__file__).resolve().parents[1] / "validate_and_push/validate_ci.sh"
        result = subprocess.run(["bash", str(validate)], cwd=self.root, env=self.environment, capture_output=True,
                                text=True, check=False, timeout=test_hang_guard.TEST_HANG_GUARD_SECS)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        nextest, = [line.split() for line in self.calls.read_text().splitlines() if line.startswith("nextest run ")]
        self.assertEqual(nextest[-3:], ["--workspace", "--all-features", "--tests"])
        self.assertEqual(list(observed.values()), [(session, "spacetime", "")])


class DetachedVerifyAdmissionTests(SeededExampleWorkspaceFixture):
    def test_detached_verify_cargo_and_lint_steps_ask_the_private_queue(self) -> None:
        _ = self.package("sample")
        cargo = self.root / "stubs/cargo"
        source = cargo.read_text().replace('"check --workspace")', '"check --workspace"|"clippy --workspace")')
        _ = cargo.write_text(source)
        git = self.root / "stubs/git"
        source = git.read_text().replace('    *" ls-tree "*) : ;;',
            '    *" ls-files "*) printf "Cargo.toml\\0" ;;\n    *" ls-tree "*) : ;;')
        _ = git.write_text(source)
        reader = self.root / "lint-config.sh"
        _ = reader.write_text('lint_config_enabled() { [[ "$1" == check || "$1" == clippy ]]; }\n'
            + 'lint_config_skip_notice() { :; }\n')
        taplo = self.root / "stubs/taplo"
        _ = taplo.write_text("#!/bin/sh\nexit 0\n")
        taplo.chmod(0o755)
        self.environment.update({"UNIT_DETACHED_RUN": "1", "BUILDLOG_OFF": "0",
            "TEST_METADATA": json.dumps(workspace_metadata(self.root))})
        _ = self.environment.pop("BUILDLOG_RUN", None)
        _ = write_config_fixture(self.root / "build_targets.conf",
            "targets=natedev\nkind.natedev=local\nplatform.natedev=linux\n")
        admission = caller_admission(self, self.root, self.environment)
        grants: list[tuple[str, wire.RunIdentity | wire.NoRun]] = []
        observed_grants: set[str] = set()

        def capture(reply: wire.Reply) -> wire.Reply:
            grant = reply.grant if isinstance(reply, wire.LocalPlacementGranted) else reply
            if isinstance(grant, wire.Admitted) and grant.reservation not in observed_grants:
                record, = (record for record in admission.server.reservations.values()
                    if record.reservation_id == grant.reservation)
                observed_grants.add(grant.reservation)
                grants.append((record.step, record.run))
            return reply

        admission.server.reply_filter = capture
        cases = (("check", ("--no-cache",), "check", ""), ("lint", ("--check",), "clippy", ""),
                 ("check", ("--no-cache",), "check", str(self.root / "outer-copy")),
                 ("lint", ("--check",), "clippy", str(self.root / "outer-copy")))
        for command, options, step, enclosing_copy in cases:
            with self.subTest(command=command, enclosing_copy=enclosing_copy):
                grants.clear()
                observed_grants.clear()
                result = subprocess.run(["bash", str(VERIFY), command, "sample", *options], cwd=self.root,
                    env={**self.environment, "COPIES_STEP_SOURCE": enclosing_copy},
                    start_new_session=True, capture_output=True, text=True,
                    check=False, timeout=test_hang_guard.TEST_HANG_GUARD_SECS)
                self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                self.assertEqual([grant[0] for grant in grants], [step])
                for name, run in grants:
                    self.assertIsInstance(run, wire.RunIdentity, name)
                self.assertEqual(admission.caller_reservations(), {})


class ShellTests(unittest.TestCase):
    admission: AdmissionFixture = cast(AdmissionFixture, cast(object, None))

    @override
    def setUp(self) -> None:
        _ = cast(object, self.enterContext(patch.dict(os.environ, verify_test_environment(), clear=True)))
        self.admission = self.enterContext(AdmissionFixture())
        self.admission.clock.epoch = time.time()
        _ = self.enterContext(self.admission.serving())

    def test_sampler_maximum_reaches_history(self) -> None:
        with self.admission.loop_turn():
            request = self.admission.request()
            sidecar = self.admission.scope(request.owner)
            request = replace(request, sidecar=str(sidecar))
            grant = only_admitted(self.admission.server.handle_request(request))
        result = sample_anon_once(sidecar, Path(grant.max_path))
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(sampled_peak(Path(grant.max_path)).peak, GIB)
        self.assertEqual(client.release(grant.reservation, 0, grant.cleanup_timing), wire.Ok())
        row, = self.admission.history()
        self.assertEqual(row["anon_peak_bytes"], GIB)

    def shell(self, body: str, *, launch: bool = False, **environment: str) -> subprocess.CompletedProcess[str]:
        command = 'set -e; source "$1"; shift; ' + body
        return subprocess.run(["bash", "-c", command, "test", str(MEMORY_GATE),
                               *([] if launch else ["/bin/true"])],
            env={**memory_gate_shell_environment(), "BUILDLOG_CALL_ID": "", "BUILDLOG_CALLER": "",
                 "BUILD_HOLD_DIR": str(self.admission.root / "holders"),
                 "BUILD_HOLD_RELEASE_DIR": str(self.admission.root / "releases"),
                 "UNIT_RUN_DIR": "",
                 "LINT_QUEUE_LEAVE_HOOK": "", "BUILDLOG_MAC_IDLE_HOOK": "", **environment},
            capture_output=True, text=True, check=False, timeout=30)

    def formatted(self, peak: admission_records.ExpectedPeak, *, available: int = 0, reserve: int = 0,
                  measured: int = 0, running: tuple[admission_records.RunningStep, ...] = (),
                  reason: admission_records.WaitReason = READY_FOR_ADMISSION, head_need: int = 0,
                  head_label: str = "", position: int = 3) -> str:
        decision = admission_records.AdmissionDecision("hold", peak.bytes + reserve, 0, reserve, measured,
            pressure=reason.decision.pressure if isinstance(reason, admission_records.HeadAdmissionStatus) else
                reason if isinstance(reason, admission_records.MemoryPressure) else admission_records.NO_PRESSURE_HOLD,
            )
        snapshot = admission_records.AdmissionWaitSnapshot(decision, peak, running, available, "hana", "build",
            admission_policy_fixture(), (), head_need, head_label, reason)
        output = client.WaitOutput()
        with patch.object(client, "CLOCK", self.admission.clock), contextlib.redirect_stderr(io.StringIO()) as text:
            output(wire.Wait(reason, position, head_label, "", snapshot))
        return text.getvalue()

    def test_mac_claim_admission_never_opens_a_socket_or_reads_proc(self) -> None:
        before = self.admission.readings.counts.copy()
        result = self.shell('unset BUILDLOG_MEMINFO; OSTYPE=darwin; '
            + 'buildlog_wait_for_memory "$@"; printf "%s|%s\\n" "$?" "$BUILDLOG_MEM_OUTCOME"',
            BUILDLOG_QUEUE_PLACE_SCRIPT="/nonexistent/queue_place.py", BUILDLOG_PROC="/nonexistent/proc")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout, "0|Granted\n")
        self.assertEqual(result.stderr, "")
        self.assertEqual(self.admission.readings.counts, before)
        self.assertEqual(self.admission.server.reservations, {})

    def test_linux_target_admission_never_uses_the_local_service(self) -> None:
        before = self.admission.readings.counts.copy()
        result = self.shell('buildlog_memory_python() { echo unexpected-client >&2; return 93; }; '
            + 'buildlog_wait_for_memory "$@"; printf "%s|%s|%s\\n" '
            + '"$?" "$BUILDLOG_MEM_OUTCOME" "$BUILDLOG_MEM_RESERVATION"',
            BUILDLOG_CALLER="verify-linux", BUILDLOG_CALL_ID="remote-step", OSTYPE="linux-gnu")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout, "0|Granted|\n")
        self.assertEqual(result.stderr, "")
        self.assertEqual(self.admission.readings.counts, before)
        self.assertEqual(self.admission.server.reservations, {})

    def test_linux_target_ignores_natedev_hold_checks(self) -> None:
        holder = self.admission.root / "holders/holder.json"
        holder.parent.mkdir(parents=True)
        _ = holder.write_text('{"holder":"natedev-owner"}')
        result = self.shell('build_hold_wait_local; build_hold_check_local; '
            + 'if build_hold_applies; then exit 94; fi; printf "target-admitted\\n"',
            BUILDLOG_CALLER="verify-linux", BUILDLOG_CALL_ID="remote-step",
            BUILD_TARGETS_SCRIPT="/nonexistent/build_targets.py", OSTYPE="linux-gnu")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout, "target-admitted\n")
        self.assertEqual(result.stderr, "")

    def test_first_wait_line_names_place_need_and_free_memory_and_points_to_the_queue(self) -> None:
        text = self.formatted(admission_records.ExpectedPeak(17_000_000_000, "shape", 2, admission_records.ShapeLargest(2, admission_records.NoFloor(), admission_records.NoHeadroom(), admission_records.UnderBudget())),
            available=12 * GIB)
        self.assertEqual(len(text.splitlines()), 1)
        pattern = (r"^waiting for memory since \d\d:\d\d \S+: place 3 in line; hana build needs 15\.8 GiB; "
                   + r"12\.0 GiB free; reason: admission refresh; /build:page shows the detail\n$")
        self.assertRegex(text, pattern)

    def test_shell_accepts_shape_source(self) -> None:
        def source(reply: wire.Reply) -> wire.Reply:
            return replace(reply, source="shape") if isinstance(reply, wire.LaunchAdmitted) else reply
        self.admission.server.reply_filter = source
        result = self.shell('buildlog_wait_for_memory', launch=True)
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_wait_line_names_the_head_need_and_never_lists_running_steps(self) -> None:
        running = (admission_records.RunningStep("one", "first", "nextest", "/tmp/one", 0, admission_records.MeasuredMemory(GIB), pid=123),
                   admission_records.RunningStep("two", "second", "clippy", "/tmp/two", 0, admission_records.MeasuredMemory(2 * GIB), pid=123))
        text = self.formatted(admission_records.ExpectedPeak(11_600_000_000, "measured", 5),
            available=49_000_000_000, reserve=3_000_000_000, measured=3 * GIB, running=running,
            head_need=11_703_785_881, head_label="clone88ci nextest (verify pid 300)", position=2)
        self.assertEqual(len(text.splitlines()), 1)
        self.assertIn("head clone88ci nextest (verify pid 300) needs 10.9 GiB", text)
        for absent in ("/tmp/one", "/tmp/two", "running steps", "promised", "earlyoom"):
            self.assertNotIn(absent, text)

    def test_wait_line_shows_the_reason(self) -> None:
        pressure = admission_records.MemoryPressure(11, condition="full")
        decision = admission_records.AdmissionDecision("hold", 19_434_727_014, 0, 3 * GIB, 0,
            room=admission_records.RoomCheck(16_213_501_542, 15 * GIB, False, basis=admission_records.DoesNotFit()))
        pressure_reason = pressure
        head_reason = admission_records.HeadAdmissionStatus(decision, 16_213_501_542,
            18 * GIB, cause=admission_records.NeedsMemory(16_213_501_542, 18 * GIB))
        for reason, expected in ((pressure_reason, "; memory pressure: full avg10 11.0; "),
                                 (head_reason, "; head: needs 15.1 GiB; room 15.0 GiB; ")):
            with self.subTest(reason=reason):
                text = self.formatted(admission_records.ExpectedPeak(16_213_501_542, "measured", 5),
                    reserve=3 * GIB, reason=reason)
                self.assertEqual(len(text.splitlines()), 1)
                self.assertIn(expected, text)

    def test_invoke_twice_with_temporary_home(self) -> None:
        config = self.admission.root / "config.sh"
        _ = config.write_text('lint_config_enabled() { return 0; }\nlint_config_skip_notice() { :; }\n')
        for _ in range(2):
            self.admission.allow_next_start()
            result = self.shell('source "$TEST_INVOKE"; sweep_after_step() { :; }; run_once true',
                TEST_INVOKE=str(INVOKE), BUILDLOG_OFF="1", BUILDLOG_SCOPE="0", LINT_CONFIG_READER=str(config))
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

    def test_gate_with_argv_and_temporary_home_reserves(self) -> None:
        captured: list[str] = []
        def capture(reply: wire.Reply) -> wire.Reply:
            if isinstance(reply, wire.Admitted):
                record, = self.admission.server.reservations.values()
                self.assertEqual(record.reservation_id, reply.reservation)
                captured.append(reply.reservation)
            return reply
        self.admission.server.reply_filter = capture
        result = self.shell('buildlog_wait_for_memory "$@"; printf "%s|%s\\n" "$BUILDLOG_MEM_OUTCOME" "$BUILDLOG_MEM_RESERVATION"; buildlog_release_memory 0')
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout, f"Granted|{captured[0]}\n")
        self.assertEqual(self.admission.server.reservations, {})
        self.assertFalse(list(self.admission.state_dir.glob("*.reservation")))

    def test_launch_wait_limit_refuses_without_a_reservation(self) -> None:
        self.admission.free(0)
        self.admission.hold_starts()
        client_script = self.admission.root / "clocked-queue-client.py"
        _ = client_script.write_text("from __future__ import annotations\nimport sys\n"
            + inspect.getsource(queue_leave_client_main) + "\nsys.exit(queue_leave_client_main(sys.argv[1:]))\n")
        result = self.shell('BUILDLOG_QUEUE_PLACE_SCRIPT="$TEST_QUEUE_CLIENT"; '
            + 'buildlog_wait_for_memory; printf "step started\\n"', launch=True, BUILDLOG_MEM_WAIT_LIMIT_S="1",
            TEST_QUEUE_CLIENT=str(client_script), PYTHONPATH=str(Path(__file__).resolve().parents[2]))
        self.assertEqual(result.returncode, 2, result.stderr)
        self.assertEqual(result.stdout, "")
        self.assertEqual(result.stderr.count("waiting for memory since "), 1)
        self.assertRegex(result.stderr, r"needs \d+\.\d GiB; \d+\.\d GiB free")
        self.assertIn("memory admission check failed (launch wait limit reached without admission); step refused", result.stderr)
        self.assertEqual(self.admission.server.reservations, {})
        self.assertEqual(self.admission.server.waiters, {})

    def test_wait_prints_a_line_only_when_the_reason_or_the_place_changes(self) -> None:
        peak = admission_records.ExpectedPeak(8 * GIB, "fallback", 0)
        snapshot = admission_records.AdmissionWaitSnapshot(queue_decision(0, 60 * GIB, peak.bytes, [], policy=admission_policy_fixture()), peak, (), 0, "repo", "nextest",
            admission_policy_fixture(), (), head_reason=admission_records.NeedsMemory())
        reply = wire.Wait(admission_records.NeedsMemory(), 3, "", "", snapshot)
        with patch.object(client, "CLOCK", self.admission.clock), contextlib.redirect_stderr(io.StringIO()) as output:
            notice = client.WaitOutput()
            notice(reply)
            self.admission.clock.advance(61)
            notice(reply)
            notice(replace(reply, position=2))
            notice(replace(reply, position=2, reason=admission_records.MemoryPressure(11), snapshot=replace(snapshot,
                head_reason=admission_records.MemoryPressure(11))))
            notice.finished()
        lines = output.getvalue().splitlines()
        self.assertEqual(len(lines), 4, lines)
        self.assertTrue(lines[0].startswith("waiting for memory since "))
        self.assertTrue(lines[0].endswith("; /build:page shows the detail"))
        self.assertTrue(lines[1].startswith("still waiting for memory (1 min): place 2 in line; "), lines[1])
        self.assertTrue(lines[2].startswith("still waiting for memory (1 min): place 2 in line; "), lines[2])
        self.assertIn("memory pressure", lines[2])
        self.assertNotIn("/build:page", lines[1] + lines[2])
        self.assertRegex(lines[3], r"^memory free after 1 min \d+ s: starting$")
        self.assertEqual(output.getvalue().count("waiting for memory since "), 1)

    def test_terminal_wait_rewrites_one_status_line_in_place(self) -> None:
        class Terminal(io.StringIO):
            @override
            def isatty(self) -> bool:
                return True

        peak = admission_records.ExpectedPeak(8 * GIB, "fallback", 0)
        snapshot = admission_records.AdmissionWaitSnapshot(queue_decision(0, 60 * GIB, peak.bytes, [], policy=admission_policy_fixture()), peak, (), 0, "repo", "nextest",
            admission_policy_fixture(), ())
        reply = wire.Wait(admission_records.NeedsMemory(), 3, "", "", snapshot)
        with patch.object(client, "CLOCK", self.admission.clock), contextlib.redirect_stderr(Terminal()) as output:
            notice = client.WaitOutput()
            notice(reply)
            self.admission.clock.advance(61)
            notice(replace(reply, position=2))
            notice.finished()
        text = output.getvalue()
        first, second = text.split("\r\x1b[K")[1:]
        self.assertTrue(first.startswith("waiting for memory since ") and "\n" not in first, first)
        self.assertRegex(second, r"^still waiting for memory \(1 min\): place 2 in line; [^\n]*\nmemory free after 1 min \d+ s: starting\n$")

    def test_build_never_starts_at_the_limit_and_waits_first_in_line(self) -> None:
        self.admission.free(0)
        self.admission.hold_starts()
        waits: list[wire.Wait] = []
        def allow_after_wait(reply: wire.Reply) -> wire.Reply:
            if isinstance(reply, wire.Wait):
                waits.append(reply)
                self.assertEqual(len(self.admission.server.waiters), 1)
                if len(waits) == 2:
                    self.admission.free(60 * GIB)
                else:
                    self.admission.clock.advance(admission_records.read_memory_config().wait_reply_seconds)
            return reply
        self.admission.server.reply_filter = allow_after_wait
        result = self.shell('buildlog_wait_for_memory "$@"; printf "%s\\n" "$BUILDLOG_MEM_OUTCOME"; buildlog_release_memory 0',
            BUILDLOG_MEM_WAIT_LIMIT_S="0")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout, "Granted\n")
        self.assertEqual(len(waits), 2)
        self.assertEqual(result.stderr.count("this build is the queue head"), 1, result.stderr)
        self.assertNotIn("starting anyway", result.stderr)
        self.assertEqual(self.admission.server.waiters, {})
        self.assertEqual(self.admission.server.reservations, {})

    def test_fitting_at_limit_is_granted(self) -> None:
        self.admission.free(0)
        self.admission.hold_starts()
        def fit_after_hold(reply: wire.Reply) -> wire.Reply:
            if isinstance(reply, wire.Wait):
                self.admission.free(60 * GIB)
            return reply
        self.admission.server.reply_filter = fit_after_hold
        result = self.shell('buildlog_wait_for_memory "$@"; printf "%s\\n" "$BUILDLOG_MEM_OUTCOME"; buildlog_release_memory 0',
            BUILDLOG_MEM_WAIT_LIMIT_S="0")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout, "Granted\n")
        self.assertNotIn("memory wait limit reached", result.stderr)
        self.assertIn("memory free after", result.stderr)

    def test_python_failure_refuses_the_step_and_names_the_checker_error(self) -> None:
        broken = self.admission.root / "broken.py"
        _ = broken.write_text('raise RuntimeError("broken lookup")\n')
        result = self.shell('BUILDLOG_QUEUE_PLACE_SCRIPT=$TEST_BROKEN; buildlog_wait_for_memory "$@"; printf "step started\\n"',
            TEST_BROKEN=str(broken))
        self.assertNotEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout, "")
        self.assertIn("RuntimeError: broken lookup", result.stderr)
        self.assertIn("memory admission check failed (admission client failed (exit 1)); step refused", result.stderr)
        self.assertEqual(self.admission.server.reservations, {})

    def test_missing_memory_reading_refuses_the_step_and_names_meminfo(self) -> None:
        path = self.admission.root / "meminfo"
        for contents in ("", "MemTotal: 67108864 kB\n"):
            with self.subTest(contents=contents):
                _ = path.write_text(contents)
                result = self.shell('buildlog_wait_for_memory "$@"; printf "step started\\n"',
                    BUILDLOG_MEM_CHECK_RETRY_S="2")
                self.assertEqual(result.returncode, 2, result.stderr)
                self.assertEqual(result.stdout, "")
                self.assertIn(f"memory admission check failed (cannot read MemAvailable from {path}); step refused", result.stderr)


def queue_leave_client_main(argv: list[str]) -> int:
    """Advance the client clock when the service sends its first wait reply."""
    import os
    import time
    from unittest.mock import patch
    from scripts.build_queue import admission_client as client, queue_place

    class HeldWaitClock:
        def __init__(self) -> None:
            self.epoch: float = time.time()
            self.elapsed: float = 0.0

        def now(self) -> float:
            return self.epoch + self.elapsed

        def monotonic(self) -> float:
            return self.elapsed

        def sleep(self, seconds: float) -> None:
            time.sleep(seconds)

    clock = HeldWaitClock()
    report = client.WaitOutput.__call__
    start_schedule = client.AcquisitionRetry.start_leave_schedule
    leave_at = float("inf")
    first_wait = False

    def record_leave_deadline(retry: client.AcquisitionRetry, interval: float) -> None:
        nonlocal leave_at
        start_schedule(retry, interval)
        leave_at = retry.next_leave

    def held(output: client.WaitOutput, reply: wire.Wait) -> None:
        nonlocal first_wait
        report(output, reply)
        if first_wait:
            return
        first_wait = True
        if argv[0] == "launch":
            clock.elapsed += int(os.environ["BUILDLOG_MEM_WAIT_LIMIT_S"])
        elif leave_at != float("inf"):
            clock.elapsed = leave_at

    with (patch.object(client, "CLOCK", clock), patch.object(client.WaitOutput, "__call__", held),
          patch.object(client.AcquisitionRetry, "start_leave_schedule", record_leave_deadline)):
        return queue_place.main(argv)


class QueueLeaveTests(unittest.TestCase):
    admission: AdmissionFixture = cast(AdmissionFixture, cast(object, None))
    """LINT_QUEUE_LEAVE_HOOK on run_once's memory wait, with a stand-in build log recorder."""

    root: Path = Path()
    meminfo: Path = Path()
    calls: Path = Path()
    ran: Path = Path()
    recorded: Path = Path()
    invoke: Path = Path()
    environment: dict[str, str] = {}

    @override
    def setUp(self) -> None:
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.meminfo = self.root / "meminfo"
        self.calls = self.root / "hook-calls"
        self.ran = self.root / "ran"
        self.recorded = self.root / "recorded"
        scripts = self.root / "helpers"
        (scripts / "lib").mkdir(parents=True)
        (scripts / "buildlog").mkdir()
        (scripts / "lint").mkdir()
        self.invoke = scripts / "lint/invoke.sh"
        _ = self.invoke.write_text(INVOKE.read_text())
        _ = (scripts / "lint/memory_gate.sh").write_text(INVOKE.with_name("memory_gate.sh").read_text())
        for name in ("nextest_budget.py", "nextest_tokens.py"):
            (scripts / "lint" / name).symlink_to(INVOKE.with_name(name))
        for name in ("build_hold", "build_queue", "build_targets"):
            (scripts / name).symlink_to(Path(__file__).resolve().parents[1] / name, target_is_directory=True)
        py = scripts / "lib/py"
        _ = py.write_text((Path(__file__).resolve().parents[1] / "lib/py").read_text())
        py.chmod(0o755)
        _ = (scripts / "buildlog/record.py").write_text(
            f"import sys\nwith open({str(self.recorded)!r}, 'a') as log:\n    log.write(sys.argv[1] + '\\n')\n")
        _ = (scripts / "buildlog/step_context.py").write_text((scripts / "buildlog/record.py").read_text())
        config = self.root / "config.sh"
        _ = config.write_text('lint_config_enabled() { return 0; }\nlint_config_skip_notice() { :; }\n')
        self.environment = {**verify_test_environment(), **gate_isolation_environment(self.root),
                            "MAC_TEST_STATE_DIR": str(self.root / "mac-state"), "HOME": str(self.root),
                            "BUILDLOG_DIR": str(self.root / "log"), "BUILDLOG_MEMINFO": str(self.meminfo),
                            "BUILDLOG_SCOPE": "0", "BUILDLOG_SYNC": "1", "LINT_SKIP_SWEEP": "1",
                            "LINT_CONFIG_READER": str(config),
                            # No jobserver pool unless a case makes one: test runs take no tokens.
                            "CARGO_MAKEFLAGS": f"--jobserver-auth=fifo:{self.root / 'no-pool'}"}
        from scripts.build_queue.admission_test_support import caller_admission
        self.admission = caller_admission(self, self.root, self.environment)
        self.admission.configure(wait_reply_seconds=0.1, running_pass_seconds=5)
        handle_request = self.admission.server.handle_request

        def save_width(request: wire.Request, connection: service.Connection | service.NoConnection = service.NO_CONNECTION
                       ) -> list[wire.Reply]:
            replies = handle_request(request, connection)
            # Save the new width before Cargo can read the private state file.
            if isinstance(request, wire.WidthRequest):
                self.admission.server.persist()
            return replies

        _ = self.enterContext(patch.object(self.admission.server, "handle_request", side_effect=save_width))
        capture = self.root / "capture-width.py"
        _ = capture.write_text("import json\nimport os\nfrom pathlib import Path\n"
            + "from scripts.build_queue.admission_records import RequestedTestWidth\n"
            + "from scripts.build_queue.admission_service import read_state\n"
            + f"record, = read_state(Path({str(self.admission.state_dir)!r})).reservations.values()\n"
            + "reservation_id = os.environ['BUILDLOG_RESERVED_STEP'].split('\\t', 1)[0]\n"
            + "assert record.reservation_id == reservation_id\n"
            + "width = record.test_width\nassert isinstance(width, RequestedTestWidth)\n"
            + "print(json.dumps({'test_threads': width.threads}))\n")
        queue_client = self.root / "queue-client.py"
        _ = queue_client.write_text("from __future__ import annotations\nimport sys\n"
                                    + inspect.getsource(queue_leave_client_main)
                                    + "\nsys.exit(queue_leave_client_main(sys.argv[1:]))\n")
        self.environment["TEST_QUEUE_CLIENT"] = str(queue_client)
        self.environment["TEST_CAPTURE_WIDTH"] = str(capture)
        self.environment["TEST_PY"] = str(Path(__file__).resolve().parents[1] / "lib/py")
        self.environment["PYTHONPATH"] = str(Path(__file__).resolve().parents[1] / "lib/python_startup")


    def run_step(self, hook: str | None, sleep: str, step: str = 'run_once touch "$2"') -> subprocess.CompletedProcess[str]:
        self.admission.free(0)
        self.admission.hold_starts()
        environment = {name: value for name, value in self.environment.items() if name != "NEXTEST_TEST_THREADS"}
        if hook is not None:
            environment["LINT_QUEUE_LEAVE_HOOK"] = f'echo poll >> "{self.calls}"; {hook}'
        waits = 0
        def advance_memory(reply: wire.Reply) -> wire.Reply:
            nonlocal waits
            if isinstance(reply, wire.Wait):
                waits += 1
                result = subprocess.run(["bash", "-c", f'sleeps={waits}; ' + sleep],
                    env=environment, capture_output=True, text=True, check=False, timeout=3)
                self.assertEqual(result.returncode, 0, result.stderr)
                if gate.read_meminfo(self.meminfo).available:
                    _ = (self.root / "pressure").write_text("full avg10=0\nsome avg10=0\n")
            return reply
        if sleep.startswith('printf "MemAvailable:'):
            self.admission.free(60 * GIB)
            _ = (self.root / "pressure").write_text("full avg10=0\nsome avg10=0\n")
        self.admission.server.reply_filter = advance_memory
        command = ('source "$1"; buildlog_memory_python() { '
                   + 'if [[ "$1" == "$BUILDLOG_QUEUE_PLACE_SCRIPT" ]]; then shift; '
                   + '"$TEST_PY" "$TEST_QUEUE_CLIENT" "$@"; else "$TEST_PY" "$@"; fi; }; '
                   + f'status=0; {step} || status=$?; '
                   + 'printf "%s|%s|%s\\n" "$status" "$BUILDLOG_MEM_OUTCOME" "${BUILDLOG_START:-}"')
        result = subprocess.run(["bash", "-c", command, "test", str(self.invoke), str(self.ran)],
            capture_output=True, text=True, timeout=30,
            check=False, env=environment)
        self.admission.server.reply_filter = lambda reply: reply
        return result

    def hook_calls(self) -> int:
        return len(self.calls.read_text().splitlines()) if self.calls.exists() else 0

    def recorder_actions(self) -> list[str]:
        return self.recorded.read_text().splitlines() if self.recorded.exists() else []

    def reservations(self) -> list[Path]:
        return [Path(record.path) for record in self.admission.server.reservations.values()]

    def test_hook_leaves_a_held_step_before_it_starts(self) -> None:
        result = self.run_step(":", ":;")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout.splitlines()[-1], "75|LeftQueue|")
        self.assertFalse(self.ran.exists())
        self.assertEqual(self.hook_calls(), 1)
        self.assertEqual(self.reservations(), [])
        self.assertEqual(self.recorder_actions(), ["step-context"])
        # The wait is measured in whole seconds of SECONDS, so a loaded machine
        # can cross a second between the first check and the leave.
        self.assertRegex(result.stderr, r"another machine is free after \d+ min \d+ s: leaving the memory wait\n")

    def test_step_that_can_start_never_asks_the_hook(self) -> None:
        free = 'printf "MemAvailable: 67108864 kB\\n" > "$BUILDLOG_MEMINFO";'
        result = self.run_step("exit 0", free)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout.splitlines()[-1].split("|")[:2], ["0", "Granted"])
        self.assertTrue(self.ran.exists())
        self.assertEqual(self.hook_calls(), 0)
        self.assertEqual(self.recorder_actions(), ["step-context", "step"])

    def test_declining_hook_and_no_hook_wait_alike(self) -> None:
        # Keep the grant pending until the client calls the hook.
        free_after_wait = ('if (( sleeps >= 2 )) && '
            f'[[ -z ${{LINT_QUEUE_LEAVE_HOOK:-}} || -e {shlex.quote(str(self.calls))} ]]; '
            'then printf "MemAvailable: 67108864 kB\\n" > "$BUILDLOG_MEMINFO"; fi;')
        outputs: list[tuple[str, list[str]]] = []
        for hook in ("exit 1", None):
            with self.subTest(hook=hook):
                self.ran.unlink(missing_ok=True)
                result = self.run_step(hook, free_after_wait)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertTrue(self.ran.exists())
                self.assertEqual(self.reservations(), [])
                lines = result.stderr.splitlines()
                outputs.append((result.stdout.splitlines()[-1].split("|")[1], [re.sub(r"\d+", "N", line) for line in lines]))
        self.assertEqual(self.hook_calls(), 1)
        self.assertEqual(outputs[0], outputs[1])
        self.assertEqual(outputs[0][0], "Granted")

    def test_nextest_helper_returns_the_status_when_it_leaves_the_queue(self) -> None:
        step = ('LINT_TEST_WIDTH=logical; cargo() { [[ "$*" == "nextest --version" ]] && return 0; touch "$2"; }; '
                + 'run_nextest --workspace')
        result = self.run_step("exit 0", ":;", step)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout.splitlines()[-1], "75|LeftQueue|")
        self.assertFalse(self.ran.exists())
        self.assertEqual(self.reservations(), [])

    def nextest_step(self, ran_args: Path, reservation: Path) -> str:
        return ('LINT_TEST_WIDTH=logical; cargo() { [[ "$*" == "nextest --version" ]] && return 0; '
                + f'printf "%s\\n" "$*" > "{ran_args}"; "$TEST_PY" "$TEST_CAPTURE_WIDTH" > "{reservation}"; }}; '
                + 'run_nextest --workspace')

    def test_a_waiting_run_takes_tokens_once_admitted_and_reserves_their_width(self) -> None:
        with (self.root / "build_admission.conf").open("a", encoding="utf-8") as configuration:
            _ = configuration.write("\n# whole: 0..\nnested_tokens=3\n")
        for inherited_width in ("", "1"):
            with self.subTest(inherited_width=inherited_width), patch.dict(self.environment):
                case = Path(self.enterContext(tempfile.TemporaryDirectory(dir=self.root)))
                if inherited_width:
                    self.environment["NEXTEST_TEST_THREADS"] = inherited_width
                elif "NEXTEST_TEST_THREADS" in self.environment:
                    del self.environment["NEXTEST_TEST_THREADS"]
                self.assert_waiting_run_reserves_token_width(case)

    def assert_waiting_run_reserves_token_width(self, case: Path) -> None:
        pool, calls = case / "pool", case / "cargo-calls"
        ran_args, reservation, waited = case / "args", case / "reservation", case / "waited"
        listing = case / "test-list.json"
        _ = listing.write_text(json.dumps({"rust-suites": {"suite": {"testcases": {
            f"test_{index}": {"filter-match": {"status": "matches"}} for index in range(12)
        }}}}), encoding="utf-8")
        os.mkfifo(pool)
        keeper = os.open(pool, os.O_RDWR | os.O_NONBLOCK)
        self.addCleanup(os.close, keeper)
        _ = os.write(keeper, bytes(6))
        bin_dir = case / "bin"
        bin_dir.mkdir()
        cargo = bin_dir / "cargo"
        _ = cargo.write_text("#!/usr/bin/env bash\n"
            + '[[ "$*" == "nextest --version" ]] && exit 0\n'
            + f'printf "%s\\n" "$*" >> "{calls}"\n'
            + '[[ " $* " == *" --no-run "* ]] && exit 0\n'
            + f'if [[ "$1 $2" == "nextest list" ]]; then cat "{listing}"; exit $?; fi\n'
            + f'printf "%s\\n" "$*" > "{ran_args}"; "$TEST_PY" "$TEST_CAPTURE_WIDTH" > "{reservation}"\n')
        cargo.chmod(0o755)
        self.environment["PATH"] = f"{bin_dir}{os.pathsep}{self.environment['PATH']}"
        self.environment["CARGO_MAKEFLAGS"] = f"--jobserver-auth=fifo:{pool}"
        self.environment["TMPDIR"] = str(case)
        free = (f'[[ -e "{calls}" ]] && echo built >> "{waited}"; echo waited >> "{waited}"; '
                + 'printf "MemAvailable: 67108864 kB\\n" > "$BUILDLOG_MEMINFO";')
        step = 'nextest_logical_cores() { LINT_LOGICAL_CORES=12; }; LINT_TEST_WIDTH=logical; run_nextest --workspace'
        result = self.run_step(None, free, step)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout.splitlines()[-1].split("|")[:2], ["0", "Granted"], result.stdout + result.stderr)
        # The memory wait ends before the build. The build ends before the launcher takes tokens.
        self.assertEqual(waited.read_text().splitlines(), ["waited"])
        self.assertEqual(calls.read_text().splitlines(), [
            "nextest run --no-run --workspace",
            "nextest list --message-format json --workspace",
            "nextest run --test-threads 4 --workspace",
        ])
        self.assertEqual(json.loads(reservation.read_text())["test_threads"], 4)
        self.assertEqual(len(os.read(keeper, 64)), 6)

    def test_full_width_nextest_run_reports_threads_and_load_after_admission(self) -> None:
        ran_args, reservation = self.root / "args", self.root / "reservation"
        free = 'printf "MemAvailable: 67108864 kB\\n" > "$BUILDLOG_MEMINFO";'
        step = ('nextest_logical_cores() { LINT_LOGICAL_CORES=12; }; '
                + self.nextest_step(ran_args, reservation))
        result = self.run_step(None, free, step)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout.splitlines()[-1].split("|")[:2], ["0", "Granted"])
        thread_lines = [line for line in result.stdout.splitlines() if line.startswith("nextest:")]
        self.assertEqual(len(thread_lines), 1)
        self.assertRegex(thread_lines[0],
            r"\Anextest: 12 of 12 test threads; load \d+\.\d{2} on [1-9]\d* CPUs \([^()\n]+\)\Z")
        self.assertEqual(ran_args.read_text().split()[:4], ["nextest", "run", "--test-threads", "12"])
        self.assertEqual(json.loads(reservation.read_text())["test_threads"], 12)


class RecordedWaiter(TypedDict):
    pid: int
    start_time: str
    since: float
    step: str


class RecordedLocalStep(RecordedWaiter):
    need: int
    is_head: bool
    admitted_at: float
    ended_at: NotRequired[float]


class RecordedDeparture(RecordedWaiter):
    left_at: float


class StrictLineReplayTests(unittest.TestCase):
    def replay_local_steps(self, steps: list[RecordedLocalStep],
                           departures: list[RecordedDeparture]) -> dict[int, float]:
        first = 1794965700.0
        policy = admission_records.AdmissionPolicy(
            admission_records.AdmissionTiming(1, 600, 0, 600),
            admission_records.PressurePolicy(5, 25), admission_records.PeakHold(0),
            progress_lookahead_percent=20)
        host = admission_records.HostMemory(24 * GIB + policy.safety_bytes, 64 * GIB)
        pending = {index for index, step in enumerate(steps) if step["admitted_at"] >= first}
        running = {index: step.get("ended_at", math.inf)
                   for index, step in enumerate(steps) if index not in pending}
        ticks = {first}
        joins: list[float] = []
        previous_ends: dict[tuple[int, str], float] = {}
        for step in steps:
            owner = (step["pid"], step["start_time"])
            joined = max(step["since"], previous_ends.get(owner, first))
            ended = step.get("ended_at", math.inf)
            previous_ends[owner] = ended
            joins.append(joined)
            ticks.update((joined, step["admitted_at"]))
            if math.isfinite(ended):
                ticks.add(ended)

        for departure in departures:
            ticks.update((departure["since"], departure["left_at"]))

        started: dict[int, float] = {}
        spacing: admission_records.StartSpacing = admission_records.ReadyToStart()
        while ticks:
            now = min(ticks)
            ticks.remove(now)
            if now < first:
                continue
            running = {index: end for index, end in running.items() if now < end}
            seen = {(steps[index]["pid"], steps[index]["start_time"]) for index in running}
            ordered: list[tuple[Path, admission_records.Waiter]] = []
            for index in sorted(pending):
                step = steps[index]
                owner = (step["pid"], step["start_time"])
                if owner in seen:
                    continue
                seen.add(owner)
                if joins[index] > now:
                    continue
                # A waiting client refreshes its estimate.
                ordered.append((Path(str(index)), admission_records.Waiter(
                    pid=step["pid"], start_time=step["start_time"], since=step["since"],
                    need=step["need"], step=step["step"], route=PinnedTarget("natedev"),
                    estimated_at=now)))
            for index, departure in enumerate(departures, start=len(steps)):
                owner = (departure["pid"], departure["start_time"])
                if owner in seen or not departure["since"] <= now < departure["left_at"]:
                    continue
                # The departure record has no estimate. Keep the row until it leaves.
                ordered.append((Path(str(index)), admission_records.Waiter(
                    pid=departure["pid"], start_time=departure["start_time"], since=departure["since"],
                    need=0, step=departure["step"], route=PinnedTarget("natedev"),
                    estimated_at=now, build_history_current=False)))
            reservations = tuple(fixture_reservation(steps[index]["pid"], steps[index]["need"],
                step=steps[index]["step"]) for index in running)
            active = tuple(admission_records.RunningStep("", "", row["step"], row["worktree"],
                row["need"], admission_records.PromisedMemory(row["need"]), pid=row["pid"])
                for row in reservations)
            inputs = admission_records.QueueInputs(ordered, active, reservations, host,
                admission_records.NoPressureHold(), spacing, now)
            result = gate.admission_pass(inputs, now, policy)
            for (path, _), row in zip(gate.ranked_queue_waiters(inputs), result.rows, strict=True):
                if not isinstance(row.admission, gate.ProposedAdmission):
                    continue
                index = int(path.name)
                pending.remove(index)
                started[index] = now
                step = steps[index]
                end = math.inf
                if "ended_at" in step:
                    end = now + (step["ended_at"] - step["admitted_at"])
                if end > now:
                    running[index] = end
                    if math.isfinite(end):
                        ticks.add(end)
                spacing = row.admission.spacing
                if isinstance(spacing, admission_records.NextStartAt):
                    ticks.add(spacing.at)
        return started

    def test_no_later_natedev_row_starts_before_the_waiting_nextest_3347702(self) -> None:
        """Replay with a fixed 24 GiB budget, no pressure readings, and local targets.

        Assume constant memory need and refresh each known estimate while its row waits.
        Keep departures that overlap the window until their recorded times.
        The departure records have no memory estimates. Their rows cannot start.
        Process the remaining events after the window without new rows.
        Keep charges without an end record for the rest of the replay.
        """
        fixture = Path(__file__).with_name("queue_times_replay_20261117.jsonl")
        steps: list[RecordedLocalStep] = []
        departures: list[RecordedDeparture] = []
        for line in fixture.read_text().splitlines():
            entry = cast(RecordedLocalStep | RecordedDeparture, json.loads(line))
            if "left_at" in entry:
                departures.append(entry)
            else:
                steps.append(entry)
        nextest, = (step for step in steps if step["pid"] == 3347702)
        recorded_bypasses = [step for step in steps if step["since"] > nextest["since"]
                             and step["admitted_at"] < nextest["admitted_at"]]
        self.assertEqual(sum(not step["is_head"] for step in recorded_bypasses), 13)
        self.assertEqual(len(recorded_bypasses), 14)
        started_at = self.replay_local_steps(steps, departures)
        starts = [steps[index] for index in started_at]
        head_started = started_at.get(steps.index(nextest))
        zone = ZoneInfo("America/New_York")
        modeled_start = ("no modeled start" if head_started is None else
                         datetime.fromtimestamp(head_started, zone).strftime("%Y-%m-%d %H:%M:%S %Z"))
        recorded_start = datetime.fromtimestamp(nextest["admitted_at"], zone).strftime("%Y-%m-%d %H:%M:%S %Z")
        print(f"Replay: nextest 3347702 modeled start {modeled_start}; recorded start {recorded_start}",
              flush=True)
        print(f"Replay: {len(departures)} departures; {len(recorded_bypasses)} recorded later admissions, " +
              f"{sum(not step['is_head'] for step in recorded_bypasses)} with is_head: false", flush=True)
        # Also report early starts if the replay never admits the nextest.
        before_nextest = starts[:starts.index(nextest)] if nextest in starts else starts
        bypasses = [(step["pid"], step["step"], round(step["need"] / GIB, 2), "natedev")
                    for step in before_nextest if step["since"] > nextest["since"]]
        print(f"Replay: {len(bypasses)} later local starts before nextest 3347702: {bypasses}",
              flush=True)
        self.assertEqual(bypasses, [])
        self.assertIn(nextest, starts)


class StrictTargetLineTests(unittest.TestCase):
    def waiter(self, pid: int, need: float, **fields: object) -> admission_records.Waiter:
        return cast(admission_records.Waiter, cast(object, {"pid": pid, "start_time": str(pid),
            "need": round(need * GIB), "since": NOW_EPOCH - 100 + pid,
            "session_id": f"session-{pid}", "session_name": f"row {pid}", "step": "nextest", **fields}))

    def plan(self, *waiters: admission_records.Waiter, free: int = 14,
             slots: tuple[admission_records.RunSlot, ...] = ()) -> tuple[gate.PassRow, ...]:
        active = fixture_reservation(100, GIB, step="nextest", folder="/runner")
        active["repo"] = "gpu-project"
        running = admission_records.RunningStep("runner", "runner", "nextest", "/runner", GIB,
            admission_records.PromisedMemory(GIB), pid=100)
        inputs = admission_records.QueueInputs([(Path(str(row["pid"])), row) for row in waiters],
            (running,), (active,), admission_records.HostMemory(free * GIB, 64 * GIB),
            admission_records.NoPressureHold(), admission_records.ReadyToStart(), NOW_EPOCH, slots=slots)
        policy = admission_policy_fixture()
        policy = replace(policy, timing=replace(policy.timing, recovery_start_seconds=0),
            gpu_tests=admission_records.GpuTestSlots(1, frozenset({"gpu-project"})))
        return gate.admission_pass(inputs, inputs.now, policy).rows

    def assert_behind(self, row: gate.PassRow, pid: int) -> None:
        self.assertIsInstance(row.admission, gate.NotAdmitted)
        self.assertEqual(row.reason, admission_records.BehindHead(f"row {pid}", NOW_EPOCH - 100 + pid, f"session-{pid}"))

    def test_younger_fit_waits_behind_the_second_row(self) -> None:
        for head_uses_gpu in (False, True):
            with self.subTest(head_uses_gpu=head_uses_gpu), patch.object(
                    gate, "GPU_WAIT_MAY_PASS", head_uses_gpu, create=True):
                head = self.waiter(1, 1, repository_name="gpu-project" if head_uses_gpu else "other")
                rows = self.plan(head, self.waiter(2, 13.9), self.waiter(3, 7.6))
                self.assert_behind(rows[2], 2)
                self.assertIsInstance(rows[1].reason, admission_records.NeedsMemory)
                if not head_uses_gpu:
                    self.assertIsInstance(rows[0].admission, gate.ProposedAdmission)

    def test_expired_second_row_keeps_its_place_even_when_it_needs_no_memory(self) -> None:
        with patch.object(gate, "GPU_WAIT_MAY_PASS", True, create=True):
            rows = self.plan(self.waiter(1, 1), self.waiter(2, 0, repository_name="gpu-project",
                estimated_at=NOW_EPOCH - 86_400), self.waiter(3, 7.6))
        self.assertIsInstance(rows[1].reason, admission_records.EstimateExpired)
        self.assert_behind(rows[2], 2)

    def test_a_row_can_use_natedev_when_the_row_ahead_can_only_use_the_mac(self) -> None:
        for route in (MAC_ONLY, PinnedTarget("mac")):
            with self.subTest(route=route):
                rows = self.plan(self.waiter(1, 1), self.waiter(2, 13.9, route=route),
                    self.waiter(3, 7.6, route=PinnedTarget("natedev")))
                self.assertIsInstance(rows[1].admission, gate.NotAdmitted)
                self.assertEqual(rows[2].admission, gate.ProposedAdmission(2, admission_records.NextStartAt(NOW_EPOCH)))

    def test_all_rows_start_in_order_when_memory_and_spacing_permit(self) -> None:
        rows = self.plan(self.waiter(1, 1), self.waiter(2, 13.9), self.waiter(3, 7.6), free=40)
        self.assertEqual([row.admission for row in rows], [
            gate.ProposedAdmission(rank, admission_records.NextStartAt(NOW_EPOCH)) for rank in (1, 2, 3)])

    def test_zero_need_switch(self) -> None:
        for bypass in (False, True):
            with self.subTest(bypass=bypass), patch.object(gate, "ZERO_NEED_MAY_PASS", bypass, create=True):
                rows = self.plan(self.waiter(1, 13.9), self.waiter(2, 0, step="merge-gate"))
                if bypass:
                    self.assertIsInstance(rows[1].admission, gate.ProposedAdmission)
                else:
                    self.assert_behind(rows[1], 1)

    def test_gpu_slot_switch_only_allows_a_non_gpu_step_to_pass(self) -> None:
        for bypass in (False, True):
            with self.subTest(bypass=bypass), patch.object(gate, "GPU_WAIT_MAY_PASS", bypass, create=True):
                rows = self.plan(self.waiter(1, 1), self.waiter(2, 1, repository_name="gpu-project"),
                    self.waiter(3, 1), self.waiter(4, 1, repository_name="gpu-project"))
                self.assertEqual(rows[1].reason, admission_records.GpuSlotWait(1, 1))
                self.assert_behind(rows[3], 2)
                if bypass:
                    self.assertIsInstance(rows[2].admission, gate.ProposedAdmission)
                else:
                    self.assert_behind(rows[2], 2)

    def test_continuation_switch_only_allows_a_step_within_its_claim_to_pass(self) -> None:
        run = LiveBuildRun(90, "90", NOW_EPOCH - 10)
        slot = admission_records.BetweenStepsSlot(run, "previous", 2 * GIB, NOW_EPOCH + 10,
            identity=admission_records.HoldPredatesStepFacts())
        for bypass in (False, True):
            for need in (2, 3):
                with self.subTest(bypass=bypass, need=need), patch.object(
                        gate, "CONTINUATION_MAY_PASS", bypass, create=True):
                    continuation = self.waiter(2, need, build_run=run)
                    claim = admission_records.ContinuationSlot(slot, admission_records.waiter_owner(continuation))
                    rows = {row.owner: row for row in self.plan(self.waiter(1, 13.9), continuation, slots=(claim,))}
                    row = rows[admission_records.waiter_owner(continuation)]
                    if bypass and need == 2:
                        self.assertIsInstance(row.admission, gate.ProposedAdmission)
                    else:
                        self.assert_behind(row, 1)


class QueueExplanationTests(MemoryQueueFixture):
    @override
    def setUp(self) -> None:
        super().setUp()
        write_memory_config(self.root / "build_admission.conf")
        self.enterContext(patch.dict(os.environ, {
            "CONF_DIR": str(self.root),
            "BUILDLOG_MEMINFO": str(self.meminfo),
            "BUILDLOG_MEMORY_PRESSURE": str(self.root / "pressure"),
        }))
        _ = self.enterContext(patch.object(time, "time", return_value=NOW.timestamp()))
        _ = self.meminfo.write_text(f"MemAvailable: {16 * GIB // 1024} kB\nMemTotal: {60 * GIB // 1024} kB\n")
        _ = (self.root / "pressure").write_text('full avg10=0.00 avg60=0.00 avg300=0.00 total=0\nsome avg10=0\n')

    def waiting(self, pid: int, need: int, minutes: int, **fields: object) -> Path:
        row: dict[str, object] = {
            "pid": pid, "start_time": self.processes[pid], "need": need,
            "since": NOW.timestamp() - minutes * 60, "session_id": f"session-{pid}",
            "session_name": f"worker-{pid}", "step": "nextest", "folder": f"/tmp/tree-{pid}",
            **fields,
        }
        path = gate.admission_dir(self.root) / f"{pid}.waiting"
        _ = path.write_text(json.dumps(row))
        return path


    def test_host_pressure_prevents_every_follower_from_counting_as_fitting(self) -> None:
        _ = self.meminfo.write_text(f"MemAvailable: {50 * GIB // 1024} kB\nMemTotal: {60 * GIB // 1024} kB\n")
        _ = self.waiting(300, 20 * GIB, 20)
        _ = self.waiting(400, GIB, 1)
        inputs = self.snapshot_inputs()
        policy = admission_policy_fixture()
        policy = replace(policy, timing=replace(policy.timing, recovery_start_seconds=0))
        for full in (0, 11):
            with self.subTest(full=full):
                pressure = gate.pressure_from_readings(full, 0, 0, policy)
                explanation = gate.queue_read_from(replace(inputs, pressure=pressure), policy).explanation
                self.assertEqual(len(explanation.line.steps), 1)
                self.assertEqual(explanation.line.steps[0].fits_now, full == 0)
                self.assertEqual(explanation.line.fitting, 1 if full == 0 else 0)

    def test_old_waiter_without_source_has_an_explicit_unrecorded_variant(self) -> None:
        path = self.waiting(300, 12 * GIB, 20)
        before = path.read_bytes()
        head = gate.explain_queue().head
        if not isinstance(head, admission_records.HeadExplanation):
            self.fail(f"expected head, got {head}")
        self.assertIsInstance(head.need_source, admission_records.NeedSourceNotRecorded)
        self.assertEqual(path.read_bytes(), before)

    def test_missing_host_reading_and_empty_queue_use_their_domain_variants(self) -> None:
        path = self.waiting(300, 12 * GIB, 20)
        self.meminfo.unlink()
        explanation = gate.explain_queue()
        self.assertIsInstance(explanation.host, admission_records.ReadingUnavailable)
        if not isinstance(explanation.head, admission_records.HeadExplanation):
            self.fail(f"expected head, got {explanation.head}")
        self.assertIsInstance(explanation.head.cause, admission_records.ReadingUnavailable)
        path.unlink()
        empty = gate.explain_queue()
        self.assertIsInstance(empty.head, admission_records.NoWaiter)
        self.assertEqual((empty.line.count, empty.line.steps), (0, ()))


    def test_no_reading_yet_names_the_promised_charge(self) -> None:
        self.readings[100] = admission_records.MeasuredMemory(0, anonymous=admission_records.AnonymousRunUse(0))
        _ = self.running(100, 8, age=30)
        running = gate.explain_queue().running[0]
        self.assertEqual(running.promise, 8 * GIB)
        self.assertEqual((running.promise, running.measured, running.charged), (8 * GIB, 0, 8 * GIB))


    def test_real_pressure_still_holds_after_every_running_step_ends(self) -> None:
        _ = self.running(100, 6, age=30)
        _ = self.waiting(300, 4 * GIB, 20)
        _ = (self.root / "pressure").write_text('full avg10=11.00 avg60=0.00 avg300=0.00 total=0\nsome avg10=0\n')
        explanation = gate.explain_queue()
        for result in (gate.head_after_steps_end(explanation, (0,)), gate.smallest_head_release(explanation)):
            with self.subTest(result=result):
                if not isinstance(result, gate.HeadStillHeld):
                    self.fail(f"expected a pressure hold, got {result}")
                self.assertEqual(result.causes, ("pressure",))


    def snapshot_inputs(self) -> admission_records.QueueInputs:
        return fixture_queue_inputs(gate.admission_dir(self.root), gate.process_table(self.root / "proc"),
                                    NOW_EPOCH, admission_policy_fixture())


    def test_pass_and_view_share_each_rows_decision_and_reason_in_every_scenario(self) -> None:
        _ = self.running(100, 8)
        self.readings[100] = admission_records.MeasuredMemory(8 * GIB, anonymous=admission_records.AnonymousRunUse(8 * GIB))
        _ = self.waiting(300, 12 * GIB, 20,
                         priority_since=NOW_EPOCH - 120)
        _ = self.waiting(400, 2 * GIB, 5)
        inputs = self.snapshot_inputs()
        head_path, head = inputs.ordered[0]
        scenarios = {
            "strict": inputs,
            "backfill": replace(inputs, now=NOW_EPOCH + 500),
            "no priority": replace(inputs, ordered=[(path, cast(admission_records.Waiter, cast(object,
                {key: value for key, value in row.items() if key != "priority_since"})))
                for path, row in inputs.ordered],
                host=admission_records.HostMemory(0, 60 * GIB)),
            "pressure": replace(inputs, pressure=admission_records.MemoryPressure(8, condition="full")),
            "recovery": replace(inputs, spacing=admission_records.NextStartAt(NOW_EPOCH + 30)),
            "older fit": replace(inputs, host=admission_records.HostMemory(60 * GIB, 60 * GIB),
                ordered=[(head_path, {**head, "need": 10 * GIB, "since": NOW_EPOCH - 60,
                                      "priority_since": NOW_EPOCH - 660}),
                         (inputs.ordered[1][0], {**inputs.ordered[1][1], "need": 10 * GIB,
                                                "since": NOW_EPOCH - 30})]),
            "recorded priority": replace(inputs, ordered=[(head_path, {**head, "priority_rank": 0}),
                                                             inputs.ordered[1]],
                priority=admission_records.QueuePriority(({"unit": "head", "why": "the user's bump", "set_at": NOW_EPOCH,
                          "set_by": "showrunner"},))),
            "unavailable": replace(inputs, host=admission_records.ReadingUnavailable()),
            "expired": replace(inputs, ordered=[(head_path, {**head, "estimated_at": NOW_EPOCH - 600}),
                                                     inputs.ordered[1]]),
        }
        for scenario, evidence in scenarios.items():
            with self.subTest(scenario=scenario):
                result = gate.admission_pass(evidence, evidence.now, policy=admission_policy_fixture())
                reading = gate.queue_read_from(evidence, policy=admission_policy_fixture())
                self.assertEqual(reading.explanation.decided_from, evidence)
                self.assertEqual([step.reason for step in reading.view.waiting],
                                 [row.reason for row in result.rows])
                first = reading.explanation.head
                assert isinstance(first, admission_records.HeadExplanation)
                self.assertEqual([first.decision, *(row.decision for row in reading.explanation.line.steps)],
                                 [row.decision for row in result.rows])
                self.assertEqual([row.owner for row in result.rows], ["300-head", "400-warmup"])
                self.assertTrue(all(isinstance(row.blocker, gate.BlockerNotRequested) for row in result.rows))
                if scenario == "older fit":
                    self.assertEqual(result.rows[1].reason, admission_records.StartSpacingWait(NOW_EPOCH + 5))

    def test_a_gpu_test_waits_while_another_gpu_test_holds_the_slot(self) -> None:
        _ = self.running(100, 2, age=30, fields={"repo": "hana"})
        _ = self.waiting(300, 2 * GIB, 20, repository_name="hana")
        _ = self.waiting(400, 2 * GIB, 5, repository_name="other")
        roomy = replace(self.snapshot_inputs(), host=admission_records.HostMemory(60 * GIB, 60 * GIB))
        gpu = replace(admission_policy_fixture(), gpu_tests=admission_records.GpuTestSlots(1, frozenset({"hana"})))
        held = admission_records.GpuSlotWait(1, 1)
        result = gate.admission_pass(roomy, roomy.now, policy=gpu)
        self.assertEqual([row.decision.state for row in result.rows], ["hold", "hold"])
        self.assertEqual(result.rows[1].reason, admission_records.BehindHead("worker-300", NOW_EPOCH - 1200, "session-300"))
        self.assertEqual(result.rows[0].decision.gpu, held)
        self.assertEqual(cast(admission_records.HeadAdmissionStatus, result.rows[0].reason).cause, held)
        reading = gate.queue_read_from(roomy, policy=gpu)
        head = reading.explanation.head
        assert isinstance(head, admission_records.HeadExplanation)
        self.assertEqual(head.cause, held)
        status = cast(admission_records.HeadAdmissionStatus, reading.view.waiting[0].reason)
        self.assertEqual(admission_records.head_wait_text(status, ZoneInfo("UTC")),
                         "head: waiting for the GPU test slot (1 of 1 in use)")
        released = replace(roomy, reservations=(), running=())
        self.assertEqual(gate.admission_pass(released, roomy.now, policy=gpu).rows[0].decision.state, "admit")
        for name, policy in (("no GPU repository", replace(gpu, gpu_tests=admission_records.NO_GPU_TESTS)),
                             ("another repository", replace(gpu, gpu_tests=admission_records.GpuTestSlots(1, frozenset({"bevy"})))),
                             ("two slots", replace(gpu, gpu_tests=admission_records.GpuTestSlots(2, frozenset({"hana"}))))):
            with self.subTest(name=name):
                rows = gate.admission_pass(roomy, roomy.now, policy=policy).rows
                self.assertEqual(rows[0].decision.state, "admit")
                self.assertEqual(rows[0].decision.gpu, admission_records.GpuSlotFree())

    def test_a_gpu_test_admitted_in_the_pass_holds_the_next_gpu_test(self) -> None:
        _ = self.waiting(300, 2 * GIB, 20, repository_name="hana")
        _ = self.waiting(400, 2 * GIB, 5, repository_name="hana", step="build")
        _ = self.waiting(200, 2 * GIB, 1, repository_name="hana")
        roomy = replace(self.snapshot_inputs(), host=admission_records.HostMemory(60 * GIB, 60 * GIB))
        gpu = replace(admission_policy_fixture(), gpu_tests=admission_records.GpuTestSlots(1, frozenset({"hana"})))
        rows = gate.admission_pass(roomy, roomy.now, policy=gpu).rows
        self.assertEqual(rows[0].decision.state, "admit")
        self.assertEqual([row.decision.gpu for row in rows],
                         [admission_records.GpuSlotFree(), admission_records.GpuSlotFree(), admission_records.GpuSlotWait(1, 1)])

    def test_repository_run_limit_holds_the_third_local_run_and_exempts_natemerge(self) -> None:
        repo = "claude_commands"
        _ = self.running(100, 2, age=30, fields={"repo": repo, "step": "gate"})
        _ = self.running(200, 2, age=30, fields={"repo": repo, "step": "test-affected", "unit": "natemerge"})
        _ = self.waiting(300, 2 * GIB, 20, repository_name=repo, step="test-affected")
        _ = self.waiting(400, 2 * GIB, 5, repository_name=repo, step="gate", unit="natemerge")
        inputs = replace(self.snapshot_inputs(), host=admission_records.HostMemory(60 * GIB, 60 * GIB))
        policy = replace(admission_policy_fixture(),
            repository_runs=admission_records.RepositoryRunLimits({f"natedev.{repo}": 2}, "natemerge"))
        rows = gate.admission_pass(inputs, inputs.now, policy).rows
        self.assertEqual([row.decision.state for row in rows], ["hold", "admit"])
        self.assertEqual(cast(admission_records.HeadAdmissionStatus, rows[0].reason).cause,
                         admission_records.RunLimitWait(2, 2, repo, "natedev"))

        local, other = inputs.reservations
        for machine in ("mac", "aws"):
            with self.subTest(machine=machine):
                remote = replace(inputs.running[1], assignment_host=machine,
                    measured=admission_records.RemoteMemoryUnavailable("remote step"))
                placed = replace(inputs, reservations=(local,), running=(inputs.running[0], remote))
                self.assertEqual(gate.admission_pass(placed, inputs.now, policy).rows[0].decision.state, "admit")

        shared_run = LiveBuildRun(90, "90", inputs.now - 35)
        scenarios: tuple[tuple[admission_records.Reservation, ...], ...] = (
            (local, {**other, "step": "nextest"}),
            ({**local, "build_run": shared_run}, {**other, "build_run": shared_run}),
        )
        for reservations in scenarios:
            counted = replace(inputs, reservations=reservations)
            self.assertEqual(gate.admission_pass(counted, inputs.now, policy).rows[0].decision.state, "admit")

    def test_gate_admitted_in_the_pass_counts_toward_the_run_limit(self) -> None:
        repo = "claude_commands"
        _ = self.waiting(300, 2 * GIB, 20, repository_name=repo, step="gate")
        _ = self.waiting(400, 2 * GIB, 10, repository_name=repo, step="test-affected")
        inputs = replace(self.snapshot_inputs(), host=admission_records.HostMemory(60 * GIB, 60 * GIB))
        policy = replace(admission_policy_fixture(),
            repository_runs=admission_records.RepositoryRunLimits({f"natedev.{repo}": 1}))
        first, second = gate.admission_pass(inputs, inputs.now, policy).rows
        self.assertEqual(first.decision.state, "admit")
        self.assertEqual(second.decision.run_limit, admission_records.RunLimitWait(1, 1, repo, "natedev"))

    def test_only_waiters_under_the_same_run_limit_wait_behind_a_capped_run(self) -> None:
        repo = "claude_commands"
        _ = self.running(100, 2, age=30, fields={"repo": repo, "step": "gate"})
        _ = self.running(200, 2, age=30, fields={"repo": repo, "step": "test-affected"})
        _ = self.waiting(300, 2 * GIB, 20, repository_name=repo, step="gate")
        _ = self.waiting(400, 2 * GIB, 10, repository_name=repo, step="test-affected")
        self.processes[500] = "nextest"
        _ = self.waiting(500, 2 * GIB, 5, repository_name=repo, step="nextest")
        inputs = replace(self.snapshot_inputs(), host=admission_records.HostMemory(60 * GIB, 60 * GIB))
        policy = replace(admission_policy_fixture(),
            repository_runs=admission_records.RepositoryRunLimits({f"natedev.{repo}": 2}))
        head, follower, nextest = gate.admission_pass(inputs, inputs.now, policy).rows
        self.assertEqual(cast(admission_records.HeadAdmissionStatus, head.reason).cause,
                         admission_records.RunLimitWait(2, 2, repo, "natedev"))
        self.assertEqual(follower.reason, admission_records.BehindHead("worker-300", NOW_EPOCH - 1200, "session-300"))
        self.assertIsInstance(nextest.admission, gate.ProposedAdmission)

        # A head that waits for its repository limit holds back no other step also when it does not fit (rule 8).
        path, waiter = inputs.ordered[0]
        memory_hold = replace(inputs, ordered=[(path, {**waiter, "need": 70 * GIB}), *inputs.ordered[1:]])
        rows = gate.admission_pass(memory_hold, inputs.now, policy).rows
        self.assertEqual(rows[1].reason, follower.reason)
        self.assertIsInstance(rows[2].admission, gate.ProposedAdmission)

    def test_verify_waiting_only_for_its_run_limit_does_not_hold_another_repository(self) -> None:
        _ = self.waiting(300, 2 * GIB, 20, repository_name="hana", step="nextest")
        _ = self.waiting(400, 2 * GIB, 10, repository_name="claude_commands", step="nextest")
        snapshot = self.snapshot_inputs()
        hana, commands = (admission_records.waiter_owner(row) for _, row in snapshot.ordered)
        inputs = replace(snapshot, host=admission_records.HostMemory(60 * GIB, 60 * GIB),
            verify_run_owners={"hana": frozenset({"100-100", "200-200"})},
            verify_slot_requests={hana: hana, commands: commands})
        policy = replace(admission_policy_fixture(),
            repository_runs=admission_records.RepositoryRunLimits({"natedev.hana": 2, "natedev.claude_commands": 1}))
        head, peer = gate.admission_pass(inputs, inputs.now, policy).rows
        self.assertEqual(cast(admission_records.HeadAdmissionStatus, head.reason).cause,
                         admission_records.RunLimitWait(2, 2, "hana", "natedev"))
        self.assertIsInstance(peer.admission, gate.ProposedAdmission)

        path, waiter = inputs.ordered[1]
        oversized = replace(inputs, ordered=[inputs.ordered[0], (path, {**waiter, "need": 70 * GIB})])
        capped, peer = gate.admission_pass(oversized, oversized.now, policy).rows
        self.assertEqual(capped.decision.run_limit, admission_records.RunLimitWait(2, 2, "hana", "natedev"))
        self.assertIsInstance(peer.admission, gate.ProposedAdmission)
        self.assertIsInstance(peer.decision.room.basis, admission_records.StartsAlone)

    def limit_full_inputs(self, repository: str) -> tuple[admission_records.QueueInputs, admission_records.AdmissionPolicy]:
        """Fill the natedev limit of one repository with a started run (pid 90)."""
        inputs = replace(self.snapshot_inputs(), host=admission_records.HostMemory(60 * GIB, 60 * GIB),
            verify_run_owners={repository: frozenset({admission_records.run_owner(90, "90")})})
        policy = replace(admission_policy_fixture(),
            repository_runs=admission_records.RepositoryRunLimits({f"natedev.{repository}": 1}))
        return inputs, policy

    def test_started_run_next_step_does_not_wait_behind_its_repository_limit_head(self) -> None:
        repo = "claude_commands"
        _ = self.waiting(300, 2 * GIB, 20, repository_name=repo, step="test-affected")
        _ = self.waiting(400, 2 * GIB, 10, repository_name=repo, step="test-affected")
        inputs, policy = self.limit_full_inputs(repo)
        (head_path, head), (path, step) = inputs.ordered
        started = replace(inputs, ordered=[(head_path, head),
                                           (path, {**step, "build_run": LiveBuildRun(90, "90", inputs.now - 35)})])
        new_run, next_step = gate.admission_pass(started, started.now, policy).rows
        self.assertEqual(new_run.decision.run_limit, admission_records.RunLimitWait(1, 1, repo, "natedev"))
        self.assertEqual(next_step.decision.state, "admit")

    def test_expired_row_behind_a_repository_limit_head_holds_no_other_repository(self) -> None:
        repo = "claude_commands"
        _ = self.waiting(300, 2 * GIB, 30, repository_name=repo, step="test-affected")
        _ = self.waiting(400, 2 * GIB, 20, repository_name=repo, step="test-affected")
        _ = self.waiting(200, 2 * GIB, 10, repository_name="hana", step="nextest")
        inputs, policy = self.limit_full_inputs(repo)
        head, (path, row), other = inputs.ordered
        # A held row gets no EstimateExpired reason, so its estimate stays expired.
        expired = replace(inputs, ordered=[head, (path, {**row, "build_history_current": False}), other])
        rows = gate.admission_pass(expired, expired.now, policy).rows
        self.assertEqual([row.decision.state for row in rows], ["hold", "hold", "admit"])
        self.assertIsInstance(rows[1].reason, admission_records.BehindHead)

    def test_pass_is_pure_and_ignores_reader_environment_and_clock(self) -> None:
        _ = self.waiting(300, 4 * GIB, 1)
        _ = self.waiting(400, 5 * GIB, 0)
        inputs = self.snapshot_inputs()
        before = codec.snapshot_value(inputs)
        expected = gate.admission_pass(inputs, NOW_EPOCH, policy=admission_policy_fixture())
        with patch.dict(os.environ, {
                "BUILDLOG_PROC": str(self.root / "empty-proc"),
                "BUILDLOG_LIVE_MEMORY_TRIPWIRE": str(self.root / "tripwire.jsonl")}), \
             patch.object(Path, "read_text", side_effect=AssertionError("pass read a file")), \
             patch.object(Path, "write_text", side_effect=AssertionError("pass wrote a file")), \
             patch.object(gate, "process_table", side_effect=AssertionError("pass scanned processes")), \
             patch.object(gate, "read_meminfo", side_effect=AssertionError("pass read host memory")), \
             patch.object(gate, "read_pressure", side_effect=AssertionError("pass read recovery")), \
             patch.object(time, "time", side_effect=AssertionError("pass read the clock")):
            self.assertEqual(gate.admission_pass(inputs, NOW_EPOCH, policy=admission_policy_fixture()), expected)
        self.assertEqual(codec.snapshot_value(inputs), before)

    def test_one_walk_decides_all_rows_and_each_requested_ending_is_one_more_scenario(self) -> None:
        _ = self.running(100, 18, age=30)
        _ = self.running(200, 1, age=30)
        _ = self.waiting(300, 10 * GIB, 20)
        _ = self.waiting(400, 4 * GIB, 5)
        inputs = replace(self.snapshot_inputs(), host=admission_records.HostMemory(16 * GIB, 60 * GIB))
        with patch.object(gate, "admission_walk", wraps=gate.admission_walk) as walk:
            _ = gate.queue_read_from(inputs, policy=admission_policy_fixture())
        self.assertEqual(walk.call_count, 1)
        with patch.object(gate, "admission_walk", wraps=gate.admission_walk) as walk:
            result = gate.admission_pass(replace(inputs, blockers_for=frozenset(("300-head",))), NOW_EPOCH, policy=admission_policy_fixture())
        self.assertEqual(walk.call_count, 1 + len(inputs.running))
        self.assertEqual(result.rows[0].blocker, gate.BlockingIndex(0))
        self.assertIsInstance(result.rows[1].blocker, gate.BlockerNotRequested)
        requested = replace(inputs, blockers_for=frozenset(("300-head", "400-warmup")))
        with patch.object(gate, "admission_walk", wraps=gate.admission_walk) as walk:
            result = gate.admission_pass(requested, NOW_EPOCH, policy=admission_policy_fixture())
        self.assertEqual(walk.call_count, 1 + len(inputs.running))
        self.assertEqual(result.rows[0].blocker, gate.BlockingIndex(0))
        self.assertIsInstance(result.rows[1].blocker, gate.NoSingleBlocker)
        pressure_held = gate.admission_pass(replace(requested, pressure=admission_records.MemoryPressure(8, condition="full")), NOW_EPOCH, policy=admission_policy_fixture())
        self.assertTrue(all(isinstance(row.blocker, gate.NoSingleBlocker) for row in pressure_held.rows))

    def test_a_folder_waiter_holds_the_local_line_even_for_a_continuation(self) -> None:
        _ = self.running(100, 2)
        _ = self.waiting(300, 4 * GIB, 2)
        _ = self.waiting(400, 4 * GIB, 1)
        busy = placement.CargoFolder(self.root / "busy")
        free = placement.CargoFolder(self.root / "free")
        run = LiveBuildRun(900, "900", NOW_EPOCH - 60)
        slot = admission_records.BetweenStepsSlot(run, "previous", 4 * GIB, NOW_EPOCH + 10,
            identity=admission_records.HoldPredatesStepFacts())
        inputs = replace(self.snapshot_inputs(), host=admission_records.HostMemory(60 * GIB, 60 * GIB),
            slots=(admission_records.ContinuationSlot(slot, "400-warmup"),),
            cargo_folders={"300-head": busy, "400-warmup": free}, occupied_cargo_folders=frozenset({busy}))

        result = gate.admission_pass(inputs, inputs.now, admission_policy_fixture())

        self.assertEqual({row.owner: row.decision.state for row in result.rows},
                         {"300-head": "hold", "400-warmup": "hold"})
        head, follower = result.rows
        assert isinstance(head.reason, admission_records.HeadAdmissionStatus)
        self.assertIsInstance(head.reason.cause, placement.CargoFolderWait)
        self.assertIsInstance(follower.reason, admission_records.BehindHead)

    def test_waiters_for_a_free_folder_report_start_spacing(self) -> None:
        _ = self.waiting(300, 4 * GIB, 2)
        _ = self.waiting(400, 4 * GIB, 1)
        folder = placement.CargoFolder(self.root / "target")
        spacing = admission_records.NextStartAt(NOW_EPOCH + 5)
        inputs = replace(self.snapshot_inputs(), host=admission_records.HostMemory(60 * GIB, 60 * GIB),
            spacing=spacing, cargo_folders={"300-head": folder, "400-warmup": folder})

        result = gate.admission_pass(inputs, inputs.now, admission_policy_fixture())

        head, follower = result.rows
        assert isinstance(head.reason, admission_records.HeadAdmissionStatus)
        self.assertEqual(head.reason.cause, admission_records.StartSpacingWait(spacing.at))
        self.assertEqual(follower.reason, admission_records.StartSpacingWait(spacing.at))

        with self.subTest(spacing="elapsed", recovery_start_seconds=0):
            policy = admission_policy_fixture()
            policy = replace(policy, timing=replace(policy.timing, recovery_start_seconds=0))
            head, follower = gate.admission_pass(inputs, spacing.at, policy).rows
            self.assertIsInstance(head.admission, gate.ProposedAdmission)
            self.assertIsInstance(follower.admission, gate.NotAdmitted)
            self.assertIsInstance(follower.reason, admission_records.BehindHead)

    def test_two_proposals_charge_the_first_need_to_the_second(self) -> None:
        _ = self.waiting(300, 4 * GIB, 1)
        _ = self.waiting(400, 5 * GIB, 0)
        inputs = replace(self.snapshot_inputs(), host=admission_records.HostMemory(60 * GIB, 60 * GIB))
        result = gate.admission_pass(inputs, NOW_EPOCH, policy=admission_policy_fixture())
        self.assertEqual([row.decision.state for row in result.rows], ["admit", "hold"])
        self.assertEqual([row.decision.charged for row in result.rows], [0, 0])
        self.assertEqual(result.rows[1].reason, admission_records.StartSpacingWait(NOW_EPOCH + 5))
        self.assertEqual([row.admission.rank for row in result.rows
                          if isinstance(row.admission, gate.ProposedAdmission)], [1])


    def test_expired_estimate_keeps_its_room_and_blocks_a_younger_fit(self) -> None:
        _ = self.waiting(300, 18 * GIB, 1, estimated_at=NOW_EPOCH - admission_policy_fixture().timing.estimate_refresh_seconds)
        _ = self.waiting(400, 5 * GIB, 0)
        inputs = replace(self.snapshot_inputs(), host=admission_records.HostMemory(22 * GIB, 60 * GIB))
        result = gate.admission_pass(inputs, NOW_EPOCH, policy=admission_policy_fixture())
        self.assertEqual((result.rows[0].reason.cause if isinstance(result.rows[0].reason, admission_records.HeadAdmissionStatus) else result.rows[0].reason), admission_records.EstimateExpired(NOW_EPOCH - admission_policy_fixture().timing.estimate_refresh_seconds))
        self.assertEqual([row.decision.state for row in result.rows], ["hold", "hold"])
        self.assertIsInstance(result.rows[1].reason, admission_records.BehindHead)
        self.assertEqual(result.rows[1].decision.charged, 0)
        self.assertTrue(all(isinstance(row.admission, gate.NotAdmitted) for row in result.rows))

    def test_estimate_expiry_boundary_agrees_between_the_walk_and_the_pass_reason(self) -> None:
        _ = self.waiting(300, GIB, 1)
        inputs = self.snapshot_inputs()
        path, waiter = inputs.ordered[0]
        for age in (None, -1, admission_policy_fixture().timing.estimate_refresh_seconds - 0.001, admission_policy_fixture().timing.estimate_refresh_seconds, admission_policy_fixture().timing.estimate_refresh_seconds + 1):
            with self.subTest(age=age):
                row = waiter.copy()
                if age is not None:
                    row["estimated_at"] = NOW_EPOCH - age
                expired = age is not None and age >= admission_policy_fixture().timing.estimate_refresh_seconds
                self.assertEqual(gate.estimate_expired(row, NOW_EPOCH, policy=admission_policy_fixture()), expired)
                result = gate.admission_pass(replace(inputs, ordered=[(path, row)]), NOW_EPOCH, policy=admission_policy_fixture()).rows[0]
                self.assertEqual(result.decision.state, "hold" if expired else "admit")
                assert isinstance(result.reason, admission_records.HeadAdmissionStatus)
                self.assertEqual(isinstance(result.reason.cause, admission_records.EstimateExpired), expired)
                self.assertEqual(isinstance(result.admission, gate.NotAdmitted), expired)

    def test_release_amount_and_counterfactual_free_memory_use_only_resident_bytes(self) -> None:
        _ = self.running(100, 6)
        _ = self.running(200, 5)
        self.readings[100] = admission_records.MeasuredMemory(6 * GIB, swap_bytes=2 * GIB, anonymous=admission_records.AnonymousRunUse(6 * GIB))
        self.readings[200] = admission_records.MeasuredMemory(GIB, swap_bytes=2 * GIB, anonymous=admission_records.AnonymousRunUse(GIB))
        _ = self.waiting(300, GIB, 1)
        inputs = self.snapshot_inputs()
        compiler = admission_records.RunningStep("", "sccache.service", "compile", "builds.slice", 0,
                                    admission_records.CompilerServiceMemory(3 * GIB, swap_bytes=GIB, pid=admission_records.PidNotRecorded()), pid=admission_records.PidNotRecorded())
        inputs = replace(inputs, running=(*inputs.running, compiler))
        explanation = gate.queue_read_from(inputs, policy=admission_policy_fixture()).explanation
        for ended, expected in (((), 0), ((0,), 6 * GIB), ((1,), GIB), ((2,), 3 * GIB), ((0, 1, 2), 10 * GIB)):
            with self.subTest(ended=ended):
                self.assertEqual(gate.released_resident_bytes(inputs.running, frozenset(ended)), expected)
                changed = gate.inputs_after_steps_end(inputs, frozenset(ended), admission_policy_fixture())
                assert isinstance(inputs.host, admission_records.HostMemory) and isinstance(changed.host, admission_records.HostMemory)
                self.assertEqual(changed.host.available - inputs.host.available, expected)
                release = gate.head_after_steps_end(explanation, ended)
                self.assertIsInstance(release, gate.HeadAdmitsAfterEnd)
                assert isinstance(release, gate.HeadAdmitsAfterEnd)
                self.assertEqual(release.freed, expected)
        unmeasured = (replace(compiler, measured=admission_records.PromisedMemory(8 * GIB)),
                      replace(compiler, measured=admission_records.GoneMemory()))
        self.assertEqual(gate.released_resident_bytes(unmeasured, frozenset((0, 1))), 0)

    def test_follower_walk_checks_keep_resource_fit_independent_of_earlier_waiter_charge(self) -> None:
        _ = self.meminfo.write_text(f"MemAvailable: {60 * GIB // 1024} kB\nMemTotal: {60 * GIB // 1024} kB\n")
        _ = self.waiting(300, 15 * GIB, 1)
        _ = self.waiting(400, 10 * GIB, 0)
        reading = gate.queue_read_from(self.snapshot_inputs(), admission_policy_fixture())
        head = reading.explanation.head
        assert isinstance(head, admission_records.HeadExplanation)
        follower = reading.explanation.line.steps[0]
        self.assertEqual(head.decision.state, "admit")
        self.assertEqual(follower.decision.state, "hold")
        self.assertFalse(follower.fits_now)
        self.assertTrue(follower.room.passes)
        self.assertEqual(follower.decision.charged, 0)
        self.assertEqual(follower.waiter.reason, admission_records.StartSpacingWait(NOW_EPOCH + 5))
        self.assertEqual(follower.room.need, 10 * GIB)
        self.assertEqual((follower.room, follower.free),
                         gate.decision_checks(follower.decision, 10 * GIB, 60 * GIB))
        self.assertEqual((head.room, head.free), gate.decision_checks(head.decision, 15 * GIB, 60 * GIB))

    def test_waiter_and_running_identity_matching_and_place_boundaries(self) -> None:
        _ = self.waiting(300, 12 * GIB, 20)
        _ = self.waiting(400, GIB, 5)
        view = gate.queue_read_from(self.snapshot_inputs(), admission_policy_fixture()).view
        for selector, places in (("1", [1]), ("2", [2]), ("0", []), ("3", []),
                                 ("session-400", [2]), ("worker-400", [2]),
                                 ("/tmp/tree-400", [2]), ("tree-400", [2]), ("missing", [])):
            with self.subTest(selector=selector):
                self.assertEqual(gate.match_waiters(selector, view), places)
        waiter = view.waiting[1]
        running = admission_records.RunningStep(waiter.session_id, waiter.session_name, waiter.step, waiter.folder,
                                   waiter.need, admission_records.MeasuredMemory(GIB), pid=waiter.pid)
        for step in (waiter, running):
            for selector in ("session-400", "worker-400", "/tmp/tree-400", "tree-400"):
                self.assertTrue(gate.step_matches(selector, step))
            self.assertFalse(gate.step_matches("worker", step))

    def test_blocker_owner_set_round_trips_and_snapshot_serves_it_under_a_held_lock(self) -> None:
        _ = self.waiting(300, GIB, 1)
        _ = self.waiting(400, GIB, 0)
        priorities: tuple[admission_records.QueuePriority | admission_records.NoQueuePriority, ...] = (
            admission_records.NO_QUEUE_PRIORITY,
            admission_records.QueuePriority(({'unit': "head", 'why': "the user's bump", 'set_at': NOW_EPOCH, 'set_by': "showrunner"},), admission_records.SettledPriority()),
            admission_records.QueuePriority(({'unit': "head", 'why': "the user's bump", 'set_at': NOW_EPOCH, 'set_by': "showrunner"},), admission_records.PendingPriorityTransition("transition", "set", NOW_EPOCH)),
            admission_records.QueuePriority(({'unit': "head", 'why': "the user's bump", 'set_at': NOW_EPOCH, 'set_by': "showrunner"},), admission_records.PendingPriorityTransition("transition", "clear", NOW_EPOCH)))
        for priority in priorities:
            for owners in (frozenset[str](), frozenset(('400-warmup', '300-head'))):
                with self.subTest(owners=owners):
                    inputs = replace(self.snapshot_inputs(), blockers_for=owners, priority=priority)
                    self.assertEqual(codec.parse_snapshot_value(codec.snapshot_value(inputs), admission_records.QueueInputs), inputs)

    def test_active_compiler_memory_keeps_its_variant_in_a_lock_free_snapshot(self) -> None:
        _ = self.waiting(300, 18 * GIB, 1)
        inputs = replace(self.snapshot_inputs(), running=(admission_records.RunningStep("", "sccache.service", "compile",
            "builds.slice", 0, admission_records.CompilerServiceMemory(2 * GIB, pid=admission_records.PidNotRecorded()), pid=admission_records.PidNotRecorded()),))
        restored = codec.parse_snapshot_value(codec.snapshot_value(inputs), admission_records.QueueInputs)
        assert isinstance(restored, admission_records.QueueInputs)
        compiler, = restored.running
        self.assertIsInstance(compiler.measured, admission_records.CompilerServiceMemory)
        assert isinstance(compiler.measured, admission_records.CompilerServiceMemory)
        self.assertEqual((compiler.session_name, compiler.measured.bytes), ("sccache.service", 2 * GIB))
        reading = gate.queue_read_from(restored, admission_policy_fixture())
        assert isinstance(reading.explanation.head, admission_records.HeadExplanation)
        self.assertEqual(reading.explanation.head.decision.measured, 0)


class ConfiguredAdmissionPolicyTests(MemoryQueueFixture):
    config: Path = Path()

    @override
    def setUp(self) -> None:
        super().setUp()
        self.config = self.root / "build_admission.conf"
        _ = cast(object, self.enterContext(patch.dict(os.environ, {
            **fake_memory_readings(self.root), "LINT_CONFIG_FILE": str(self.config.with_name("lint.conf")),
        })))
        self.write_config()
        commit_config_fixture(self.config)

    def write_config(self, **changes: str | None) -> None:
        write_memory_config(self.config, **changes)

    def test_repository_run_limits_follow_live_configuration(self) -> None:
        original = self.config.read_text()
        for limit in (0, 2, 3):
            _ = self.config.write_text(original + f"\n# whole: 1..\nmax_runs.natedev.claude_commands={limit}\n"
                                       + "# whole: 1..\nmax_runs.mac.other.repo=4\nmax_runs.exempt_unit=natemerge\n")
            runs = admission_records.read_memory_config().policy.repository_runs
            self.assertEqual(runs.for_step("natedev", "claude_commands", "gate"),
                             admission_records.RepositoryRunLimit(limit))
            self.assertEqual(runs.for_step("mac", "other.repo", "test-affected"),
                             admission_records.RepositoryRunLimit(4))
            self.assertEqual(runs.for_repository("natedev", "claude_commands"),
                             admission_records.RepositoryRunLimit(limit))
            self.assertEqual(runs.for_repository("natedev", "hana"), admission_records.NoRepositoryRunLimit())
            self.assertEqual(runs.for_step("natedev", "claude_commands", "check"),
                             admission_records.NoRepositoryRunLimit())
            self.assertEqual(runs.exempt_unit, "natemerge")

    def test_missing_or_invalid_test_margin_uses_the_fallback_and_valid_margin_freezes(self) -> None:
        for value in (None, "nan", "inf", "0.9", "1.4"):
            with self.subTest(value=value):
                self.write_config(test_phase_margin=value)
                with contextlib.redirect_stderr(io.StringIO()):
                    config = admission_records.read_memory_config()
                expected = 1.4 if value == "1.4" else 1.2
                self.assertEqual(config.test_phase_margin, expected)
                row: dict[str, object] = {"repo_identity": HANA.key, "test_threads": 8}
                sample: dict[str, object] = {**row, "host": "test-host", "step": "nextest",
                    "test_phase_peak_bytes": 3 * GIB, "ended_at": store.utc_iso(NOW_EPOCH - 1)}
                need = gate.test_phase_need_from_rows([sample], row, "test-host", NOW, config.test_phase_margin)
                assert isinstance(need, admission_records.TestPhaseNeed)
                self.assertEqual(need.margin, expected)
                phase = admission_records.TestPhaseStarted(NOW_EPOCH, 3 * GIB, need)
                self.assertAlmostEqual(gate.test_phase_charge(phase) / GIB, 3 * expected, places=6)

    def test_unavailable_key_refuses_without_recovery_and_accepts_the_repaired_value(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            config = Path(directory) / "build_admission.conf"
            for key in ("estimate_refresh_seconds", "slot_gap_seconds", "program_first_peak_gib.cargo",
                        "peak_history_share_percent", "progress_profile_sweep_seconds"):
                invalid_values = (None, "invalid", "70") if key == "peak_history_share_percent" else (None, "invalid")
                for bad in invalid_values:
                    with self.subTest(key=key, value=bad), patch.dict(os.environ, {"CONF_DIR": directory}):
                        write_memory_config(config, **{key: bad})
                        result = gate.read_admission_configuration()
                        self.assertIsInstance(result, gate.UnusableAdmissionConfiguration)
                        assert isinstance(result, gate.UnusableAdmissionConfiguration)
                        self.assertIn(str(config), result.reason)
                        self.assertIn(key, result.reason)
                        self.assertEqual(len(result.reason.splitlines()), 1)
                        write_memory_config(config, **{key: "7"})
                        repaired = gate.read_admission_configuration()
                        self.assertIsInstance(repaired, gate.UsableAdmissionConfiguration)
                        assert isinstance(repaired, gate.UsableAdmissionConfiguration)
                        if key == "estimate_refresh_seconds":
                            self.assertEqual(repaired.config.policy.timing.estimate_refresh_seconds, 7)
                        elif key == "slot_gap_seconds":
                            self.assertEqual(repaired.config.policy.timing.slot_gap_seconds, 7)
                        elif key == "peak_history_share_percent":
                            self.assertEqual(repaired.peak_history_share_percent, 7)
                        elif key == "progress_profile_sweep_seconds":
                            self.assertEqual(repaired.progress_profile_sweep_seconds, 7)
                        else:
                            self.assertEqual(repaired.config.program_first_peaks["cargo"], 7 * GIB)

    def test_cargo_estimate_reads_the_configured_first_peak_at_each_use(self) -> None:
        for peak in (7, 13):
            with self.subTest(peak=peak):
                self.write_config(**{"program_first_peak_gib.cargo": str(peak)})
                result = step_estimator.expected_peak(HANA, "clippy", "test-host", NOW, self.root, first_peak_bytes=admission_records.read_memory_config().program_first_peaks["cargo"])
                self.assertEqual(result.bytes, peak * GIB)
                self.assertEqual(result.source, "fallback")


    def test_invalid_policy_values_name_the_default_and_the_bad_input(self) -> None:
        baseline = admission_records.read_memory_config()
        keys = ("slot_gap_seconds", "estimate_refresh_seconds", "recovery_start_seconds",
                "full_pressure_limit", "some_pressure_limit")
        for key in keys:
            for raw in (None, "abc", "-5", "nan", "inf", "0"):
                with self.subTest(key=key, raw=raw):
                    self.write_config(**{key: raw})
                    with contextlib.redirect_stderr(io.StringIO()) as errors:
                        config = admission_records.read_memory_config()
                    self.assertEqual(config, baseline)
                    self.assertIn(key, errors.getvalue())
                    self.assertIn("warning:", errors.getvalue())
        for key in keys[:3]:
            self.write_config(**{key: "1.5"})
            with contextlib.redirect_stderr(io.StringIO()) as errors:
                self.assertEqual(admission_records.read_memory_config(), baseline)
            self.assertIn(key, errors.getvalue())

    def test_one_config_read_supplies_slot_timing_pressure_and_service_intervals(self) -> None:
        self.write_config(estimate_refresh_seconds="321", slot_gap_seconds="12",
                          recovery_start_seconds="7", full_pressure_limit="9", running_pass_seconds="3")
        with patch.object(conf, "read", wraps=conf.read) as reader:
            config = admission_records.read_memory_config()
        reader.assert_called_once_with("build_admission")
        self.assertEqual(config.policy.timing.estimate_refresh_seconds, 321)
        self.assertEqual(config.policy.timing.slot_gap_seconds, 12)
        self.assertEqual(config.policy.timing.recovery_start_seconds, 7)
        self.assertEqual(config.policy.pressure.full_avg10_limit, 9)
        self.assertEqual(config.running_pass_seconds, 3)

    def test_program_first_peaks_are_private_bytes_and_reload_at_use(self) -> None:
        self.write_config(**{"program_first_peak_gib.rust-analyzer": "18",
                             "program_first_peak_gib.indexer": "2.5"})
        with contextlib.redirect_stderr(io.StringIO()) as errors:
            config = admission_records.read_memory_config()
        self.assertEqual(dict(config.program_first_peaks),
                         {"cargo": 12 * GIB, "rust-analyzer": 18 * GIB, "indexer": int(2.5 * GIB)})
        self.assertEqual(errors.getvalue(), "")
        self.write_config(**{"program_first_peak_gib.rust-analyzer": "7"})
        self.assertEqual(dict(admission_records.read_memory_config().program_first_peaks), {"cargo": 12 * GIB, "rust-analyzer": 7 * GIB})
        self.assertEqual(config.program_first_peaks["rust-analyzer"], 18 * GIB)

    def test_absent_program_first_peak_has_no_invented_default(self) -> None:
        self.write_config()
        config = admission_records.read_memory_config()
        self.assertEqual(dict(config.program_first_peaks), {"cargo": 12 * GIB})

    def test_invalid_program_first_peak_is_diagnosed_without_authorizing_a_size(self) -> None:
        key = "program_first_peak_gib.rust-analyzer"
        for raw in ("abc", "0", "-1", "nan", "inf", "1e308"):
            with self.subTest(raw=raw):
                self.write_config(**{key: raw, "program_first_peak_gib.indexer": "2"})
                with contextlib.redirect_stderr(io.StringIO()) as errors, self.assertRaises(conf.Unusable) as refused:
                    _ = admission_records.read_memory_config()
                self.assertIn(key, str(refused.exception))
                self.assertIn(raw, str(refused.exception))
                self.assertEqual(errors.getvalue(), "")


    def test_pressure_reader_uses_the_supplied_thresholds_after_config_edit(self) -> None:
        self.write_config(full_pressure_limit="9", some_pressure_limit="12")
        policy = admission_records.read_memory_config().policy
        _ = (self.root / "pressure").write_text("full avg10=8\nsome avg10=15\n")
        host = admission_records.HostMemory(20 * GIB, 60 * GIB, 10 * GIB, 2 * GIB)
        self.write_config(full_pressure_limit="3", some_pressure_limit="30")
        with patch.object(admission_records, "read_memory_config", side_effect=AssertionError("reader reread config")):
            self.assertEqual(gate.read_pressure(host, policy=policy), admission_records.MemoryPressure(8, 15, 80, condition="some"))
            self.assertEqual(gate.read_pressure(policy=policy), admission_records.MemoryPressure(8, 15, 0, condition="some"))
            self.assertEqual(gate.read_pressure(host, policy=admission_policy_fixture()),
                             admission_records.MemoryPressure(8, 15, 80, condition="full"))

    def test_missing_or_malformed_psi_cannot_supply_a_calm_pressure_reading(self) -> None:
        path = self.root / "pressure"
        policy = admission_records.read_memory_config().policy
        for source in (None, "", "full avg10=broken\nsome avg10=0\n", "full avg10=0\n"):
            with self.subTest(source=source):
                if source is None:
                    path.unlink(missing_ok=True)
                else:
                    _ = path.write_text(source)
                self.assertIsInstance(gate.read_pressure(policy=policy), admission_records.PressureUnavailable)

        _ = path.write_text("full avg10=0\nsome avg10=0\n")
        self.assertIsInstance(gate.read_pressure(policy=policy), admission_records.NoPressureHold)


    def test_counterfactuals_keep_the_policy_that_decided_the_explanation(self) -> None:
        _ = self.running(100, 18, age=30)
        self.readings[100] = admission_records.MeasuredMemory(8 * GIB, anonymous=admission_records.AnonymousRunUse(8 * GIB))
        path = self.waiter(300, NOW_EPOCH - 450, "/tmp/head", "head", need=8)
        row = cast(dict[str, object], json.loads(path.read_text()))
        row["estimated_at"] = NOW_EPOCH - 450
        _ = path.write_text(json.dumps(row))
        policy = admission_records.read_memory_config().policy
        inputs = fixture_queue_inputs(gate.admission_dir(self.root),
            gate.process_table(self.root / "proc"), NOW_EPOCH, policy)
        explanation = gate.queue_read_from(inputs, policy).explanation
        before = (gate.smallest_head_release(explanation), gate.head_after_steps_end(explanation, (0,)))
        self.assertIsInstance(before[0], gate.HeadAdmitsAfterEnd)
        self.write_config(estimate_refresh_seconds="300")
        changed = admission_records.read_memory_config().policy
        fresh = gate.queue_read_from(inputs, changed).explanation
        self.assertIsInstance(gate.smallest_head_release(fresh), admission_records.EstimateExpired)
        with patch.object(admission_records, "read_memory_config", side_effect=AssertionError("frozen policy")), \
             patch.object(step_estimator, "memory_config", side_effect=AssertionError("frozen policy")):
            self.assertEqual((gate.smallest_head_release(explanation),
                              gate.head_after_steps_end(explanation, (0,))), before)
            self.assertEqual(gate.queue_read_from(inputs, policy).explanation, explanation)
        self.assertEqual(explanation.policy.timing.estimate_refresh_seconds, 600)
        self.assertEqual(codec.parse_snapshot_value(codec.snapshot_value(explanation),
            admission_records.QueueExplanation), explanation)


    def test_changed_estimate_age_applies_to_the_next_check_without_restart(self) -> None:
        path = self.waiter(300, NOW_EPOCH - 450, "/tmp/head", "head", need=8)
        row = gate.read_waiter(path)
        row["estimated_at"] = NOW_EPOCH - 450
        _ = path.write_text(json.dumps(row))
        before = self.pass_for(300, need=8, free=30)
        self.assertEqual(before.decision.state, "admit")
        self.write_config(estimate_refresh_seconds="300")
        after = self.pass_for(300, need=8, free=30)
        self.assertEqual(after.decision.state, "hold")
        self.assertEqual((after.reason.cause if isinstance(after.reason, admission_records.HeadAdmissionStatus) else after.reason), admission_records.EstimateExpired(NOW_EPOCH - 450))
        self.assertEqual(admission_records.read_memory_config().policy.timing.estimate_refresh_seconds, 300)


class ServiceAdmissionRuleTests(unittest.TestCase):
    def test_reservation_stem_keeps_owner_identity_and_admission_time(self) -> None:
        directory = Path("/tmp/private-admission")
        first = gate.reservation_stem(directory, 123, "456", 789)
        second = gate.reservation_stem(directory, 123, "456", 790)
        self.assertEqual(first, directory / "123-456-789")
        self.assertNotEqual(first, second)
        self.assertEqual(first.with_suffix(".max").name, "123-456-789.max")
        self.assertEqual(first.with_suffix(".wave").name, "123-456-789.wave")


    def test_history_program_estimate_refreshes_only_after_its_policy_age(self) -> None:
        policy = admission_policy_fixture()
        profile = admission_records.ProgramProfile("rust-analyzer", "repo", "tree",
            admission_records.HistoryPeakSizing(18 * GIB, admission_records.FirstProgramPeak(18 * GIB), NOW_EPOCH))
        with tempfile.TemporaryDirectory() as folder, \
             patch.object(step_estimator, "program_peak_estimate", return_value=admission_records.MeasuredProgramPeak(7 * GIB, 9)) as estimate:
            young = step_estimator.step_estimate([], "tree", profile,
                NOW + timedelta(seconds=policy.timing.estimate_refresh_seconds - 1), Path(folder), policy, first_peak_bytes=admission_configuration_fixture().program_first_peaks["cargo"])
            estimate.assert_not_called()
            aged = step_estimator.step_estimate([], "tree", profile,
                NOW + timedelta(seconds=policy.timing.estimate_refresh_seconds), Path(folder), policy, first_peak_bytes=admission_configuration_fixture().program_first_peaks["cargo"])
        self.assertEqual(young.profile, profile)
        self.assertEqual(aged.profile.peak.bytes, 7 * GIB)
        self.assertEqual(estimate.call_count, 1)

    def test_fresh_estimate_keeps_a_fractional_running_pass_interval(self) -> None:
        with AdmissionFixture() as fixture:
            fixture.configure(running_pass_seconds=0.5)
            policy = admission_records.read_memory_config().policy
            row: admission_records.Waiter = {"pid": 123, "start_time": "owner", "need": GIB,
                "since": NOW_EPOCH, "estimated_at": NOW_EPOCH, "fresh_test": True}
            self.assertFalse(gate.estimate_expired(row, NOW_EPOCH, policy))
            self.assertFalse(gate.estimate_expired(row, NOW_EPOCH + 0.25, policy))
            self.assertTrue(gate.estimate_expired(row, NOW_EPOCH + 0.5, policy))
            row["fresh_test"] = False
            self.assertFalse(gate.estimate_expired(row, NOW_EPOCH + 0.5, policy))

    def test_fresh_nextest_estimate_carries_its_cache_policy_to_expiry(self) -> None:
        for fresh in (False, True):
            with self.subTest(fresh=fresh), tempfile.TemporaryDirectory() as folder, \
                 patch.object(step_estimator, "git_identity", return_value=(HANA, "tree")), \
                 patch.object(step_estimator, "is_fresh_test", return_value=fresh), \
                 patch.object(step_estimator, "expected_peak", return_value=admission_records.ExpectedPeak(2 * GIB, "measured", 5)):
                result = step_estimator.step_estimate(["cargo", "nextest", "run"], "tree",
                    admission_records.InferFromArgv(), NOW, Path(folder), admission_policy_fixture(), first_peak_bytes=admission_configuration_fixture().program_first_peaks["cargo"])
                self.assertIsInstance(result.cache, admission_records.FreshTest if fresh else step_estimator.ReusableEstimate)
                row: admission_records.Waiter = {"pid": 123, "start_time": "owner", "need": result.profile.peak.bytes,
                    "since": NOW_EPOCH, "estimated_at": NOW_EPOCH, "fresh_test": fresh}
                interval = admission_policy_fixture().timing.fresh_test_seconds
                self.assertFalse(gate.estimate_expired(row, NOW_EPOCH + interval - 1, admission_policy_fixture()))
                self.assertEqual(gate.estimate_expired(row, NOW_EPOCH + interval, admission_policy_fixture()), fresh)


class CiSliceMemoryTests(unittest.TestCase):
    root: Path = Path()
    ci: Path = Path()
    proc: Path = Path()

    @override
    def setUp(self) -> None:
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        environment = fake_memory_readings(self.root)
        write_memory_config(self.root / "build_admission.conf")
        _ = cast(object, self.enterContext(patch.dict(os.environ, environment)))
        self.ci = self.root / "ci.slice"
        self.proc = self.root / "proc"
        (self.proc / "123").mkdir(parents=True)
        write_process(self.proc, 123)
        _ = (self.proc / "123/comm").write_text("Runner.Listener\n")
        _ = (self.ci / "cgroup.procs").write_text("123\n")
        _ = (self.ci / "memory.current").write_text(str(3 * GIB))
        _ = (self.ci / "memory.max").write_text(str(18 * GIB))

    def reading(self) -> admission_records.UnownedSliceMemory:
        config = admission_records.read_memory_config()
        reading, = gate.unowned_slice_memory([], gate.process_table(self.proc), self.proc,
            membership=gate.ScopeMembershipPass(), ci_memory_slice=config.ci_memory_slice)
        return reading

    def start_ci_job(self) -> None:
        write_process(self.proc, 234)
        _ = (self.proc / "234/comm").write_text("Runner.Worker\n")
        _ = (self.ci / "cgroup.procs").write_text("123\n234\n")

    def test_ci_worker_identity_distinguishes_admission_wait_and_unmatched_work(self) -> None:
        self.start_ci_job()
        write_process(self.proc, 235, GIB, parent=234)
        _ = (self.ci / "cgroup.procs").write_text("123\n234\n235\n")
        row = fixture_reservation(235, 8 * GIB)
        waiter: admission_records.Waiter = {"pid": 235, "start_time": "235", "need": 8 * GIB,
            "since": NOW_EPOCH, "session_id": "", "session_name": "CI", "step": "build", "folder": "/ci"}
        for admitted, waiting, expected in (
            (True, False, RunningServiceJob), (False, True, WaitingServiceJob),
            (False, False, UnmatchedServiceJob),
        ):
            with self.subTest(admitted=admitted, waiting=waiting):
                reading, = gate.unowned_slice_memory([row] if admitted else [], gate.process_table(self.proc), self.proc,
                    membership=gate.ScopeMembershipPass(),
                    ci_memory_slice=admission_records.read_memory_config().ci_memory_slice,
                    waiters=[waiter] if waiting else [])
                self.assertIsInstance(reading.service_job_state, expected)
                self.assertIsInstance(reading.job_state, IdleService if admitted else RunningServiceJob)
                self.assertEqual(reading.bytes, (2 if admitted else 3) * GIB)
        waiter["start_time"] = "old-owner"
        reading, = gate.unowned_slice_memory([], gate.process_table(self.proc), self.proc,
            membership=gate.ScopeMembershipPass(),
            ci_memory_slice=admission_records.read_memory_config().ci_memory_slice, waiters=[waiter])
        self.assertIsInstance(reading.service_job_state, UnmatchedServiceJob)

    def test_registered_and_unregistered_jobs_each_enter_the_cap_once(self) -> None:
        for shared in (0, 2):
            for pid, parent, used, program in (
                    (234, 1, 0, "Runner.Worker"), (235, 234, 2 * GIB, "cargo"),
                    (345, 1, 0, "Runner.Worker"), (346, 345, 4 * GIB, "cargo")):
                write_process(self.proc, pid, used, parent=parent)
                _ = (self.proc / str(pid) / "comm").write_text(program + "\n")
            _ = (self.ci / "cgroup.procs").write_text("123\n234\n235\n345\n346\n")
            _ = (self.ci / "memory.current").write_text(str(6 * GIB))
            _ = (self.ci / "memory.stat").write_text(
                f"anon {(6 - shared) * GIB}\nshmem {shared * GIB}\ninactive_file 0\n")
            processes = gate.process_table(self.proc)
            policy = admission_records.read_memory_config().policy
            for registered, registered_use, unregistered_use in (
                    ((), 0, 6), ((235,), 2, 4), ((235, 346), 6, 0)):
                with self.subTest(registered=registered, shared=shared):
                    reservations = [fixture_reservation(pid, 8 * GIB) for pid in registered]
                    runs: list[admission_records.RunningStep] = []
                    for row, pid in zip(reservations, registered, strict=True):
                        if shared:
                            scope = self.ci / f"job-{pid}.scope"
                            scope.mkdir(exist_ok=True)
                            _ = (scope / "memory.current").write_text(str((2 if pid == 235 else 4) * GIB))
                            _ = (scope / "memory.stat").write_text(
                                f"anon {(0 if pid == 235 else 4) * GIB}\n"
                                + f"shmem {(2 if pid == 235 else 0) * GIB}\ninactive_file 0\n")
                            _ = (scope / "cgroup.procs").write_text(str(pid))
                            sidecar = self.root / f"scope-{pid}"
                            _ = sidecar.write_text(str(scope))
                            row["sidecar"] = str(sidecar)
                            memory = gate.scope_memory(scope, gate.ScopeMembershipPass())
                        else:
                            memory = gate.process_memory(gate.process_tree({pid: str(pid)}, processes), self.proc)
                        runs.append(admission_records.RunningStep(str(pid), "CI", "build", str(self.root), 8 * GIB,
                            memory, pid=pid))
                    readings = gate.unowned_slice_memory(reservations, processes, self.proc,
                        membership=gate.ScopeMembershipPass(),
                        ci_memory_slice=admission_records.read_memory_config().ci_memory_slice)
                    runs.extend(admission_records.RunningStep("CI slice", "CI", "service", str(self.ci), 0, reading,
                        pid=reading.pid) for reading in readings)
                    inputs = admission_records.QueueInputs([], tuple(runs), tuple(reservations), admission_records.HostMemory(20 * GIB, 64 * GIB),
                        admission_records.NoPressureHold(), admission_records.ReadyToStart(), NOW_EPOCH)
                    room = gate.inputs_room(inputs, policy)
                    self.assertIsInstance(room, admission_records.MemoryRoom)
                    if isinstance(room, admission_records.MemoryRoom):
                        self.assertEqual(room.used, registered_use * GIB)
                        self.assertEqual(room.ci_use, unregistered_use * GIB)
                        self.assertEqual(room.cap, 23 * GIB)
                        self.assertEqual(room.kept, (8 * len(registered) - registered_use) * GIB)

    def queue_with_ci(self, reading: admission_records.StepMemory, available: int = 20 * GIB) -> admission_records.QueueRead:
        config = admission_records.read_memory_config()
        step = admission_records.RunningStep("ci", "ci", "service", "/ci", 0, reading,
            pid=reading.pid if isinstance(reading, (admission_records.UnownedSliceMemory, admission_records.CompilerServiceMemory)) else admission_records.PidNotRecorded())
        inputs = admission_records.QueueInputs([], (step,), (), admission_records.HostMemory(available, 64 * GIB),
            admission_records.NoPressureHold(), admission_records.ReadyToStart(), NOW_EPOCH)
        return gate.queue_read_from(inputs, config.policy)

    def test_ci_use_counts_only_readable_service_slice_evidence(self) -> None:
        readings = (
            (admission_records.UnownedSliceMemory(4 * GIB, pid=admission_records.PidNotRecorded(), job_state=IdleService()), 4 * GIB),
            (admission_records.UnownedSliceMemory(4 * GIB, pid=admission_records.PidNotRecorded()), 0),
            (admission_records.CompilerServiceMemory(4 * GIB, pid=admission_records.PidNotRecorded()), 0),
        )
        for reading, expected in readings:
            with self.subTest(reading=reading):
                room = self.queue_with_ci(reading).explanation.room
                assert isinstance(room, admission_records.MemoryRoom)
                self.assertEqual(room.ci_use, expected)
                self.assertEqual(room.cap, 17 * GIB + expected)

    def test_running_ci_job_has_no_margin_and_keeps_the_same_room(self) -> None:
        idle = self.queue_with_ci(self.reading()).explanation.room
        self.start_ci_job()
        reading = self.reading()
        self.assertIsInstance(reading.job_state, RunningServiceJob)
        self.assertIsInstance(reading.service_job_state, UnmatchedServiceJob)
        active = self.queue_with_ci(reading).explanation.room
        assert isinstance(idle, admission_records.MemoryRoom)
        assert isinstance(active, admission_records.MemoryRoom)
        self.assertEqual(active.kept, 0)
        self.assertEqual(active.room, 17 * GIB)
        self.assertEqual(idle.room, active.room)
        self.assertEqual(active.runs, ())
        self.assertEqual(active.cap, idle.cap)
        config = admission_records.read_memory_config()
        policy = config.policy
        self.assertEqual(queue_decision(20 * GIB, 64 * GIB, 11 * GIB, [reading], policy=policy).state, "admit")
        self.assertEqual(queue_decision(20 * GIB, 64 * GIB, 10 * GIB, [reading, reading], policy=policy).state, "admit")

    def test_ci_ram_changes_free_memory_without_entering_use_or_keep_asides(self) -> None:
        self.start_ci_job()
        for resident, available in ((2, 22), (6, 18)):
            with self.subTest(resident=resident):
                # 1 GiB of the CI working set is active file cache: available RAM holds it, so the cap does not count it.
                _ = (self.ci / "memory.current").write_text(str(resident * GIB))
                _ = (self.ci / "memory.stat").write_text(f"anon {(resident - 1) * GIB}\nshmem 0\ninactive_file 0\n")
                reading = self.reading()
                room = self.queue_with_ci(reading, available * GIB).explanation.room
                assert isinstance(room, admission_records.MemoryRoom)
                self.assertEqual(reading.bytes, resident * GIB)
                self.assertEqual(room.available, available * GIB)
                self.assertEqual(room.used, 0)
                self.assertEqual(room.kept, 0)
                self.assertEqual(room.runs, ())
                self.assertEqual(room.cap, (resident - 1 + available - 3) * GIB)
                self.assertEqual(room.room, (available - 3) * GIB)

    def test_idle_ci_charges_resident_memory_and_records_swap_separately(self) -> None:
        resident = int(0.09 * GIB)
        swapped = int(1.98 * GIB)
        _ = (self.ci / "memory.current").write_text(str(resident))
        _ = (self.ci / "memory.swap.current").write_text(str(swapped))
        reading = self.reading()
        self.assertEqual(reading.bytes, resident)
        self.assertEqual(reading.swap_bytes, swapped)
        self.assertIsInstance(reading.job_state, IdleService)
        room = self.queue_with_ci(reading).explanation.room
        assert isinstance(room, admission_records.MemoryRoom)
        self.assertEqual((room.used, room.kept, room.room), (0, 0, 17 * GIB))

    def test_empty_ci_slice_allows_the_sole_oversized_step(self) -> None:
        _ = (self.ci / "cgroup.procs").write_text("")
        _ = (self.ci / "memory.current").write_text("0")
        reading = self.reading()
        decision = queue_decision(60 * GIB, 64 * GIB, 22 * GIB, [reading], policy=replace(admission_policy_fixture(), safety_bytes=0))
        self.assertEqual(decision.state, "admit")


    def test_idle_ci_excludes_inactive_file_cache_and_records_swap_separately(self) -> None:
        _ = (self.ci / "memory.current").write_text(str(10 * GIB))
        _ = (self.ci / "memory.stat").write_text(f"anon 1024\nshmem 0\nfile {9 * GIB}\ninactive_file {8 * GIB}\n")
        _ = (self.ci / "memory.swap.current").write_text(str(GIB))
        reading = self.reading()
        self.assertEqual(reading.bytes, 2 * GIB)
        self.assertEqual(reading.swap_bytes, GIB)
        # The active file cache stays in the working set but not in the swap-backed use.
        self.assertEqual(reading.anonymous, admission_records.AnonymousRunUse(1024))
        _ = (self.ci / "memory.stat").write_text(f"inactive_file {11 * GIB}\n")
        self.assertEqual(self.reading().bytes, 0)

    def test_unowned_build_scope_uses_the_same_working_set(self) -> None:
        scope = self.root / "builds.slice/unowned.scope"
        scope.mkdir(parents=True)
        _ = (scope / "memory.current").write_text(str(10 * GIB))
        _ = (scope / "memory.stat").write_text(f"inactive_file {8 * GIB}\n")
        _ = (scope / "memory.swap.current").write_text(str(GIB))
        _ = (scope / "cgroup.procs").write_text("")
        reading, = gate.unowned_slice_memory([], {}, self.proc, membership=gate.ScopeMembershipPass())
        self.assertEqual(reading.bytes, 2 * GIB)
        self.assertEqual(reading.swap_bytes, GIB)
        (scope / "memory.stat").unlink()
        self.assertEqual(gate.unowned_slice_memory([], {}, self.proc, membership=gate.ScopeMembershipPass()), ())


    def test_queue_does_not_charge_unowned_scopes_inside_detached_slices(self) -> None:
        builds = Path(os.environ["BUILDLOG_BUILDS_CGROUP"])
        detached = builds / "builds-detached.slice"
        run_slice = detached / "builds-detached-r1.slice"
        write_scope(detached, current=4 * GIB, anonymous=4 * GIB)
        write_scope(run_slice, current=4 * GIB, anonymous=4 * GIB)
        owned = run_slice / "owned.scope"
        write_scope(owned, current=GIB, anonymous=GIB)
        unowned = run_slice / "unowned.scope"
        write_scope(unowned, members=(123,), current=3 * GIB, anonymous=3 * GIB)
        sibling = builds / "build.scope"
        write_scope(sibling, current=2 * GIB, anonymous=2 * GIB)
        sidecar = self.root / "owned.scope.path"
        _ = sidecar.write_text(str(owned))
        reservation = fixture_reservation(234, GIB)
        reservation["sidecar"] = str(sidecar)
        processes = gate.process_table(self.proc)
        unowned_readings = gate.unowned_slice_memory([reservation], processes, self.proc,
            membership=gate.ScopeMembershipPass())
        self.assertEqual({reading.cgroup: reading.bytes for reading in unowned_readings},
                         {str(sibling): 2 * GIB})
        policy = admission_policy_fixture()
        readings = gate.QueueSnapshotReadings(processes, {}, admission_records.HostMemory(20 * GIB, 64 * GIB),
            admission_records.NoPressureHold(), admission_records.ReadyToStart(), [], policy=policy)
        owned_memory = gate.scope_memory(owned, gate.ScopeMembershipPass())
        inputs = gate.build_queue_inputs([], [(reservation, owned_memory)], readings, NOW_EPOCH,
                                         unowned=unowned_readings)
        result = gate.queue_read_from(inputs, policy)
        self.assertEqual(result.explanation.totals.charged, 3 * GIB)
        self.assertEqual(result.explanation.totals.measured, 3 * GIB)


    def test_unreadable_or_invalid_ci_stat_records_a_diagnostic(self) -> None:
        self.start_ci_job()
        stat = self.ci / "memory.stat"
        for content in (None, "anon 1024\nshmem 0\n", "inactive_file invalid\n"):
            with self.subTest(content=content):
                stat.unlink(missing_ok=True)
                if content is not None:
                    _ = stat.write_text(content)
                reading = self.reading()
                self.assertIn("memory.stat", reading.diagnostic)
                self.assertEqual(reading.bytes, 0)
                captured = self.queue_with_ci(reading)
                self.assertEqual(captured.view.running[0].measured, reading)
                room = captured.explanation.room
                assert isinstance(room, admission_records.MemoryRoom)
                self.assertEqual((room.used, room.kept, room.room), (0, 0, 17 * GIB))


    def test_ci_memory_max_does_not_change_resident_evidence(self) -> None:
        for content in (None, "max", "1"):
            with self.subTest(content=content):
                limit = self.ci / "memory.max"
                limit.unlink(missing_ok=True)
                if content is not None:
                    _ = limit.write_text(content)
                self.assertEqual(self.reading().bytes, 3 * GIB)

    def test_systemd_supplies_the_slice_path(self) -> None:
        with patch.dict(os.environ, {"BUILDLOG_CI_CGROUP": ""}), patch.object(
                subprocess, "run", return_value=subprocess.CompletedProcess(
                    [], 0, "/hana.slice/hana-ci.slice\n", "")) as run:
            self.assertEqual(gate.ci_slice_cgroup("hana-ci.slice"), Path("/sys/fs/cgroup/hana.slice/hana-ci.slice"))
        self.assertEqual(run.call_args.args[0],
                         ["systemctl", "show", "--property=ControlGroup", "--value", "hana-ci.slice"])

    def test_empty_slice_name_cannot_disable_ci_accounting(self) -> None:
        write_memory_config(self.root / "build_admission.conf", ci_memory_slice="")
        with self.assertRaisesRegex(conf.Unusable, "ci_memory_slice"):
            _ = admission_records.read_memory_config()


if __name__ == "__main__":
    _ = unittest.main()
