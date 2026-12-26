"""Check the program memory charts and trace cache."""
from __future__ import annotations

from contextlib import redirect_stderr
import errno
from io import StringIO
import tempfile
import unittest
from pathlib import Path
from typing import IO, override
from unittest import mock

from scripts.build_queue import admission_records, memory_trace, program_memory_feed
from scripts.build_queue.admission_jobs import StepJob
from scripts.build_queue.queue_fixture import fixture_reservation


TRACE_NOW = 10 * 86_400
TRACE_POLICY = memory_trace.MemoryTracePolicy(2, 64, 8_192, 2, 8,
                                            final_replay_bytes=100000,
                                            scope_loss_grace_seconds=4, seal_retry_count=2)
TRACE_SHAPE = "a" * 64


class ProgramMemoryFeedTests(unittest.TestCase):
    root: Path = Path()
    reservations: program_memory_feed.ReservationsByOwner = {}

    @override
    def setUp(self) -> None:
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.reservations = {}

    def trace_store(self, policy: memory_trace.MemoryTracePolicy = TRACE_POLICY) -> memory_trace.TraceStore:
        return memory_trace.TraceStore(self.root, policy)

    def start_trace(self, store: memory_trace.TraceStore, trace_id: str, *, start: int = TRACE_NOW - 6,
                    reserve: int = 10) -> memory_trace.TraceWriter:
        return store.start(memory_trace.TraceHeader(trace_id, TRACE_SHAPE, start * 1000, store.policy.sample_interval_ms, reserve))

    def compile_trace_sample(self, at: int, used: int) -> memory_trace.CompileSample:
        return memory_trace.CompileSample(at, used, memory_trace.CargoProgress(1, 2), "hana")

    def seal_past_trace(self, store: memory_trace.TraceStore, trace_id: str, ended: int, *, peak: int = 8) -> None:
        writer = self.start_trace(store, trace_id, start=ended - 8, reserve=4)
        _ = writer.append(self.compile_trace_sample(0, 3))
        _ = writer.append(self.compile_trace_sample(2000, peak))
        _ = writer.append(memory_trace.TestStarted(4000, 6))
        _ = writer.append(memory_trace.TestSample(4000, 4))
        _ = writer.append(memory_trace.TestSample(6000, 6))
        _ = writer.seal(memory_trace.TraceEnd(ended * 1000, 8000, 100, memory_trace.WholeRun()))

    def trace_rows(self, *ids: str, aggregate: bool = False) -> list[str]:
        rows: list[str] = []
        for index, trace_id in enumerate(ids):
            pid = 101 + index
            started_at = TRACE_NOW - 8 - index
            reservation: admission_records.Reservation = {
                **fixture_reservation(pid, 10, step="nextest"),
                "repo": "hana", "reservation_id": trace_id, "scoped": True,
            }
            step = admission_records.RunningStep("", "fixture", "nextest", "/fixture", 10,
                admission_records.MeasuredMemory(8), pid=pid, started_at=started_at)
            owner = ids[0] if aggregate else trace_id
            entry = admission_records.ExplainedRunningStep(step, started_at, 10, 8, 10, owner=owner)
            self.reservations.setdefault(owner, []).append((reservation, entry))
            if not index or not aggregate:
                rows.append(owner)
        return rows

    def views(self, feed: program_memory_feed.ProgramMemoryFeed, rows: list[str]
              ) -> dict[int, program_memory_feed.ProgramMemoryView]:
        return {index: view for index, _, view in feed.views(
            rows, self.reservations, TRACE_NOW, "fixture", refreshed_at=TRACE_NOW)}

    def test_program_memory_uses_recorded_reserves_and_sealed_cache(self) -> None:
        store = self.trace_store()
        writer = self.start_trace(store, "live-trace")
        _ = writer.append(self.compile_trace_sample(2000, 7))
        self.seal_past_trace(store, "past-trace", TRACE_NOW - 10)
        feed = program_memory_feed.ProgramMemoryFeed(store)
        rows = self.trace_rows("live-trace")
        with mock.patch.object(memory_trace, "read_trace", wraps=memory_trace.read_trace) as read:
            first = self.views(feed, rows).get(0)
            assert first is not None
            self.assertEqual(first["compile_reserve"], {"bytes": 10, "source": "live"})
            self.assertEqual(first["test_reserve"], {"bytes": 6, "source": "past"})
            waiting_test = first["live"]["test"]
            assert waiting_test is not None
            self.assertEqual(waiting_test["state"], "not_started")
            self.assertEqual(first["peak_run"], {"kind": "saved", "started_at_ms": (TRACE_NOW - 18) * 1000})
            past = first["past"]
            assert past is not None
            self.assertEqual(past["compile"]["peak"], (2000, 8))
            self.assertEqual(past["hana_crate_bands"], ((0, 2000),))
            self.assertEqual(past["hana_compile_ms"], 2000)
            _ = writer.append(memory_trace.TestStarted(4000, memory_trace.TestReserveUnavailable()))
            _ = writer.append(memory_trace.TestSample(6000, 5))
            waiting = self.views(feed, rows).get(0)
            assert waiting is not None
            self.assertIsNone(waiting["test_reserve"])
            _ = writer.append(memory_trace.TestReserveObserved(8))
            second = self.views(feed, rows).get(0)
            assert second is not None
            self.assertEqual(second["test_reserve"], {"bytes": 8, "source": "live"})
            self.assertEqual(second["live"]["compile"]["state"], "complete")
            tests = second["live"]["test"]
            assert tests is not None
            self.assertEqual(tests["peak"], (2000, 5))
            self.assertEqual(read.call_count, 2)

    def test_program_memory_shows_the_highest_past_peak_and_reads_each_file_once(self) -> None:
        store = self.trace_store()
        writer = self.start_trace(store, "live-trace")
        _ = writer.append(self.compile_trace_sample(2000, 7))
        day = 86_400
        for trace_id, ended, peak in (("too-old", TRACE_NOW - 3 * day, 30), ("highest", TRACE_NOW - 2 * day + 60, 20),
                                      ("second", TRACE_NOW - day, 15), ("newest", TRACE_NOW - 10, 9)):
            self.seal_past_trace(store, trace_id, ended, peak=peak)
        feed = program_memory_feed.ProgramMemoryFeed(store)
        rows = self.trace_rows("live-trace")

        def past_peak(now: float) -> tuple[int, int] | None:
            (_, _, view), = feed.views(rows, self.reservations, now, "fixture", refreshed_at=now)
            return view["past"]["compile"]["peak"] if view["past"] is not None else None

        with mock.patch.object(memory_trace, "read_trace", wraps=memory_trace.read_trace) as read:
            self.assertEqual(past_peak(TRACE_NOW), (2000, 20))
            self.assertEqual(read.call_count, 4)  # The live file and the three files inside the age limit.
            self.seal_past_trace(store, "added", TRACE_NOW - 1, peak=12)
            self.assertEqual(past_peak(TRACE_NOW), (2000, 20))
            self.assertEqual(read.call_count, 5)
            self.assertEqual(past_peak(TRACE_NOW + 120), (2000, 15))
            self.assertEqual(read.call_count, 5)

            # Recovery removes the newest high peak. The older peak must become visible again.
            self.seal_past_trace(store, "recovered", TRACE_NOW, peak=24)
            self.assertEqual(past_peak(TRACE_NOW + 120), (2000, 24))
            _ = store.resume_remote(memory_trace.TraceHeader("recovered", TRACE_SHAPE,
                                    (TRACE_NOW - 8) * 1000, store.policy.sample_interval_ms, 4))
            self.assertEqual(past_peak(TRACE_NOW + 120), (2000, 15))

    def test_program_memory_draws_a_test_part_only_for_general_steps_that_record_tests(self) -> None:
        store = self.trace_store()
        steps = ("clippy", "nextest", "gate", "run", "test", "bench", "miri", "hand-made", "node")
        jobs = ("test-modules", "test-affected", "test-all", "pre-merge-test", "test-nightly", "integrate")
        rows = self.trace_rows(*steps, *jobs, "promote", "missing-job")
        for identifier in rows:
            reservation = self.reservations[identifier][0][0]
            reservation["repo"] = "other"
            if identifier in steps:
                reservation["step"] = identifier
                shape = memory_trace.GeneralTraceShape("fixture", "git-root:other", identifier, ("cargo", identifier))
            else:
                job = "test-all" if identifier == "missing-job" else identifier
                reservation["step"] = "test-affected" if job == "test-affected" else "gate"
                if identifier != "missing-job":
                    reservation["job"] = StepJob(job, modules=1 if job == "test-modules" else 0)
                argv = ("a.py",) if job == "test-modules" else ()
                shape = memory_trace.GeneralTraceShape("fixture", "git-root:other", job, argv)
            if identifier == "test-all":
                reservation["need"] = 0
            for trace_id, start in ((f"past-{identifier}", TRACE_NOW - 60), (identifier, TRACE_NOW - 6)):
                writer = store.start(memory_trace.TraceHeader(trace_id, memory_trace.shape_key(shape),
                    start * 1000, store.policy.sample_interval_ms, reservation["need"], shape))
                _ = writer.append(self.compile_trace_sample(2000, 3))
                if identifier == "nextest" and trace_id == "nextest":
                    _ = writer.append(memory_trace.TestStarted(3000, memory_trace.TestReserveUnavailable()))
                    _ = writer.append(memory_trace.TestSample(4000, 5))
                if trace_id != identifier:
                    _ = writer.seal(memory_trace.TraceEnd((start + 4) * 1000, 4000, 0, memory_trace.WholeRun()))
        views = self.views(program_memory_feed.ProgramMemoryFeed(store), rows)
        self.assertEqual({rows[index]: view["part_name"] for index, view in views.items()},
                         {"clippy": "Compile", "nextest": "Compile", **dict.fromkeys(jobs, "Test")})
        modules = views[rows.index("test-modules")]
        previous = modules["past"]
        assert previous is not None
        for run in (modules["live"], previous):
            self.assertEqual(run["compile"]["peak"], (2000, 3))
            self.assertIsNone(run["test"])
        self.assertIsNone(views[rows.index("test-all")]["compile_reserve"])
        clippy, nextest = views[0], views[1]
        past = clippy["past"]
        assert past is not None
        self.assertEqual((clippy["live"]["compile"]["peak"], past["compile"]["peak"]), ((2000, 3), (2000, 3)))
        self.assertIsNone(clippy["live"]["test"])
        self.assertIsNone(past["test"])
        tests = nextest["live"]["test"]
        assert tests is not None
        self.assertEqual((nextest["live"]["compile"]["peak"], tests["peak"]), ((2000, 3), (1000, 5)))
        self.assertIsNone(nextest["past"])  # The old run has no test start.
        self.assertIsNone(nextest["test_reserve"])

    def test_program_memory_keeps_an_ended_compile_part_without_samples_complete(self) -> None:
        store = self.trace_store()
        writer = self.start_trace(store, "live-trace")
        _ = writer.append(memory_trace.TestStarted(1000, 6))
        _ = writer.append(memory_trace.TestSample(4000, 5))
        view = self.views(program_memory_feed.ProgramMemoryFeed(store), self.trace_rows("live-trace"))[0]
        self.assertEqual(view["live"]["compile"], {"state": "complete", "duration_ms": 1000, "segments": (), "peak": None})

    def test_program_memory_does_not_use_the_live_run_as_its_peak_run(self) -> None:
        store = self.trace_store()
        self.seal_past_trace(store, "live-trace", TRACE_NOW - 10)
        writer = self.start_trace(memory_trace.TraceStore(self.root / "other", TRACE_POLICY), "live-trace")
        _ = writer.append(self.compile_trace_sample(2000, 7))
        _ = writer.path.replace(store.root / "live" / writer.path.name)
        view = self.views(program_memory_feed.ProgramMemoryFeed(store), self.trace_rows("live-trace"))[0]
        self.assertIsNone(view["past"])
        self.assertIsNone(view["peak_run"])

    def test_program_memory_reads_a_finished_file_again_only_after_a_failed_read(self) -> None:
        store = self.trace_store()
        writer = self.start_trace(store, "live-trace")
        _ = writer.append(self.compile_trace_sample(2000, 7))
        self.seal_past_trace(store, "past-trace", TRACE_NOW - 10)
        invalid = store.shape_folder(TRACE_SHAPE) / f"{(TRACE_NOW - 5) * 1000}-invalid.jsonl"
        _ = invalid.write_bytes(b"invalid\n")
        feed = program_memory_feed.ProgramMemoryFeed(store)
        rows = self.trace_rows("live-trace")
        path_open = Path.open
        opened: list[str] = []
        failing = True

        def open_past(path: Path, mode: str = "r") -> IO[bytes]:
            if path.parent.name == TRACE_SHAPE:
                opened.append(path.stem.partition("-")[2])
                if failing and path != invalid:
                    raise OSError(errno.EMFILE, "too many open files")
            assert mode == "rb"
            return path_open(path, "rb")

        with mock.patch.object(Path, "open", open_past):
            self.assertIsNone(self.views(feed, rows)[0]["past"])
            failing = False
            for _ in range(2):
                self.assertIsNotNone(self.views(feed, rows)[0]["past"])
        self.assertEqual(opened, ["invalid", "past-trace", "past-trace"])

        self.seal_past_trace(store, "higher", TRACE_NOW - 1, peak=20)
        with (mock.patch.object(Path, "iterdir", side_effect=OSError(errno.EIO, "scan failed")),
              redirect_stderr(StringIO()) as errors):
            self.assertIsNone(self.views(feed, rows)[0]["past"])
        self.assertIn("scan failed", errors.getvalue())
        past = self.views(feed, rows)[0]["past"]
        assert past is not None
        self.assertEqual(past["compile"]["peak"], (2000, 20))

    def test_program_memory_skips_aggregate_rows(self) -> None:
        store = self.trace_store()
        writer = self.start_trace(store, "live-trace")
        _ = writer.append(self.compile_trace_sample(2000, 7))
        rows = self.trace_rows("live-trace", "second", aggregate=True)
        self.assertEqual(self.views(program_memory_feed.ProgramMemoryFeed(store), rows), {})

    def test_program_memory_skips_stale_records_and_keeps_live_without_past(self) -> None:
        store = self.trace_store()
        rows = self.trace_rows("live-trace")
        feed = program_memory_feed.ProgramMemoryFeed(store)
        ended = TRACE_NOW - (TRACE_POLICY.past_run_max_age_days + 1) * 86_400
        self.seal_past_trace(store, "old-trace", ended)
        old_trace = store.root / "finished" / TRACE_SHAPE / f"{ended * 1000}-old-trace.jsonl"
        original = old_trace.read_bytes()
        writer = self.start_trace(store, "live-trace", start=TRACE_NOW - 9)
        _ = writer.append(self.compile_trace_sample(0, 8))
        self.assertEqual(self.views(feed, rows), {})
        writer.path.unlink()
        writer = self.start_trace(store, "live-trace")
        _ = writer.append(self.compile_trace_sample(0, 7))
        current = self.views(feed, rows).get(0)
        assert current is not None
        self.assertEqual(current["live"]["compile"]["state"], "stopped")
        self.assertEqual(current["live"]["compile"]["peak"], (0, 7))
        self.assertIsNone(current["past"])
        self.assertIsNone(current["peak_run"])
        self.assertIsNone(current["test_reserve"])
        self.assertEqual(old_trace.read_bytes(), original)
        foreign = self.start_trace(store, "other-trace")
        _ = foreign.append(self.compile_trace_sample(2000, 9))
        _ = foreign.path.replace(writer.path)
        self.assertEqual(self.views(feed, rows), {})

    def test_program_memory_reads_live_from_last_complete_line(self) -> None:
        store = self.trace_store()
        writer = self.start_trace(store, "live-trace")
        _ = writer.append(self.compile_trace_sample(2000, 7))
        feed = program_memory_feed.ProgramMemoryFeed(store)
        rows = self.trace_rows("live-trace")
        sample = memory_trace.encode_record(self.compile_trace_sample(4000, 8))
        for fragment, peak in ((sample[:4], (2000, 7)), (sample[4:], (4000, 8))):
            with writer.path.open("ab") as stream:
                _ = stream.write(fragment)
            with mock.patch.object(memory_trace, "read_trace", wraps=memory_trace.read_trace) as read:
                recorded = self.views(feed, rows).get(0)
                assert recorded is not None
                self.assertEqual(recorded["live"]["compile"]["peak"], peak)
                self.assertEqual(read.call_count, int(peak == (2000, 7)))

    def test_program_memory_rejects_a_completed_sample_after_a_cached_limit(self) -> None:
        store = self.trace_store()
        writer = self.start_trace(store, "live-trace")
        _ = writer.append(self.compile_trace_sample(2000, 7))
        sample = memory_trace.encode_record(self.compile_trace_sample(4000, 8))
        with writer.path.open("ab") as stream:
            _ = stream.write(memory_trace.encode_record(memory_trace.TraceLimit.SAMPLE_COUNT) + sample[:-1])
        feed = program_memory_feed.ProgramMemoryFeed(store)
        rows = self.trace_rows("live-trace")
        recorded = self.views(feed, rows).get(0)
        assert recorded is not None
        self.assertEqual(recorded["live"]["compile"]["peak"], (2000, 7))

        with writer.path.open("ab") as stream:
            _ = stream.write(b"\n")
        with mock.patch.object(memory_trace, "read_trace", wraps=memory_trace.read_trace) as read:
            self.assertEqual(self.views(feed, rows), {})
            read.assert_not_called()
        self.assertIsInstance(store.read_live("live-trace"), memory_trace.TraceUnavailable)
