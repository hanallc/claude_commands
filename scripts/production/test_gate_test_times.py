"""Keep gate records separate from the gate verdict and test output."""

from __future__ import annotations

from contextlib import redirect_stderr, redirect_stdout
from collections.abc import Mapping, Sequence
from datetime import datetime
import gzip
import io
import os
from pathlib import Path
import re
import signal
import time
from typing import final, override
import unittest
from unittest import mock

from scripts.buildlog import store
from scripts.build_hold import build_hold
from scripts.lint.memory_test_support import write_config_fixture
from scripts.production import gate
from scripts.production.gate_modules import GateRefused
from scripts.production.gate_test_support import MergeGateFixture, SUITE_MODULE, gate_suites
from scripts.test_times import gate_record


# The fixture reports fixed durations through unittest's duration hook.
# This tests the threshold without waits or limits on real test times.
FIXED_DURATION = '''
    def _addDuration(self, result: unittest.TestResult, elapsed: float) -> None:
        seconds = {"test_slow": 2.0, "test_slower": 4.0}.get(self._testMethodName, 0.25)
        result.addDuration(self, seconds)
'''

SLOW_TESTS = '''
    def test_fast(self) -> None:
        self.assertTrue(Path(os.environ["TMPDIR"]).is_dir())

    def test_slow(self) -> None:
        self.assertNotIn("TEST_TIMES_OUT", os.environ)

    def test_slower(self) -> None:
        self.assertEqual(Path.cwd() / "scripts" / suite, module.parent)
'''


def report_without_measurements(report: str) -> str:
    """Keep report text while removing changing time, memory and load values."""
    normalized = re.sub(r"\b\d+\.\d+(?=s?\b)", "<measurement>", report)

    def cpu_order(match: re.Match[str]) -> str:
        return match[1] + ", ".join(sorted(match[2].split(", "))) + match[3]

    return re.sub(r"(?m)^(Most CPU: )(.+)(; total .+)$", cpu_order, normalized)


@final
class MergeGateTestTimesTests(MergeGateFixture):
    @override
    def setUp(self) -> None:
        super().setUp()
        config = self.root / "config"
        self.environment["CONF_DIR"] = str(config)
        _ = write_config_fixture(config / "build_admission.conf")
        _ = write_config_fixture(config / "build_folders.conf")
        _ = write_config_fixture(config / "gate.conf")
        _ = write_config_fixture(config / "lint.conf")
        _ = write_config_fixture(config / "test_times.conf", "slow_test_s=1.0")

    def only_record(self) -> gate_record.GateRunRecord:
        records = self.gate_run_records()
        self.assertEqual(len(records), 1, records)
        return records[0]

    def test_suite_folder_start_and_end_match_the_live_lease(self) -> None:
        for end, status in (("normal", 0), ("red", 1), ("sigterm", -signal.SIGTERM)):
            with self.subTest(end=end):
                if end == "red":
                    self.write(self.state / "red-hooks", "red")
                buildlog = self.root / f"records-{end}"
                preamble = f"""from contextlib import contextmanager
from scripts.buildlog import store
from scripts.lib import build_folders
allocate = gate.gate_temporary

@contextmanager
def observe_folder(recovery, tool, parent):
    with allocate(recovery, tool, parent) as folder:
        lease = build_folders.gate_folder_lease_fields(folder, parent)
        start, = [row for path in store.root().glob("*/*.jsonl")
                  for row in store.locked_rows(path) if row.get("kind") == "gate_folder_start"]
        assert start["folder"] == str(folder.resolve())
        for field in ("pid", "process_start", "boot_id"):
            assert start.get(field) == lease.get(field)
        if {end!r} == "sigterm":
            signal.raise_signal(signal.SIGTERM)
        yield folder

gate.gate_temporary = observe_folder
"""
                with mock.patch.dict(self.environment, {"BUILDLOG_DIR": str(buildlog)}):
                    result = self.run_gate("--tests-only", "--full", own_process=True, preamble=preamble)
                    self.assertEqual(result.returncode, status, result.stdout + result.stderr)
                    record = self.only_record()
                start, = [row for path in buildlog.glob("*/*.jsonl")
                          for row in store.locked_rows(path) if row.get("kind") == "gate_folder_start"]
                self.assertEqual(start["sha"], self.base)
                self.assertEqual(start["branch"], "integration")
                self.assertEqual(start["step"], "gate")
                self.assertEqual(record.get("end"), end)
                self.assertEqual(record.get("suite_folders"), [start["folder"]])
                fields: Mapping[str, object] = record
                for field in ("pid", "process_start", "boot_id", "sha", "branch", "step"):
                    self.assertEqual(fields.get(field), start.get(field))
                self.assertEqual(record["aborted"], end == "sigterm")
                if end == "sigterm":
                    self.assertEqual(record["modules"], [])

    def test_sigterm_before_the_timing_mask_writes_one_end(self) -> None:
        preamble = """from contextlib import contextmanager
allocate = gate.gate_temporary
sigmask = signal.pthread_sigmask

def stop_before_mask(how, signals):
    if how == signal.SIG_BLOCK and signal.SIGTERM in signals:
        signal.pthread_sigmask = sigmask
        assert signal.SIGTERM not in sigmask(signal.SIG_BLOCK, ())
        signal.raise_signal(signal.SIGTERM)
    return sigmask(how, signals)

@contextmanager
def arm_after_suite(recovery, tool, parent):
    with allocate(recovery, tool, parent) as folder:
        yield folder
    signal.pthread_sigmask = stop_before_mask

gate.gate_temporary = arm_after_suite
"""
        result = self.run_gate("--tests-only", "--full", own_process=True, preamble=preamble)
        self.assertEqual(result.returncode, -signal.SIGTERM, result.stdout + result.stderr)
        record = self.only_record()
        self.assertEqual(record.get("end"), "sigterm")
        self.assertTrue(record["aborted"])
        kinds = [row.get("kind") for path in Path(self.environment["BUILDLOG_DIR"]).glob("*/*.jsonl")
                 for row in store.locked_rows(path)]
        self.assertEqual(kinds.count("gate_folder_end"), 0)

    def test_sigterm_during_cleanup_error_unwind_writes_one_end(self) -> None:
        self.assert_cleanup_error_stop(signal.SIGTERM, -signal.SIGTERM, "sigterm")

    def test_sigint_and_sighup_during_cleanup_error_unwind_write_one_end(self) -> None:
        for signum, status, python_sigint in (
            (signal.SIGINT, 1, True),
            (signal.SIGINT, -signal.SIGINT, False),
            (signal.SIGHUP, -signal.SIGHUP, False),
        ):
            with self.subTest(signum=signum, python_sigint=python_sigint):
                self.assert_cleanup_error_stop(signum, status, "red", python_sigint=python_sigint)

    def assert_cleanup_error_stop(self, signum: signal.Signals, status: int, end: gate_record.GateEnd, *,
                                  python_sigint: bool = False) -> None:
        preamble = f"""from contextlib import ExitStack, contextmanager
from scripts.lib import build_folders
from unittest.mock import patch
allocate = gate.gate_temporary
remove = build_folders._remove_build_folder
sigmask = signal.pthread_sigmask
stop = signal.Signals({int(signum)})
signal.signal(stop, signal.default_int_handler if {python_sigint!r} else signal.SIG_DFL)
sigmask(signal.SIG_UNBLOCK, (stop,))

def stop_before_mask(how, signals):
    if how == signal.SIG_BLOCK and signal.SIGTERM in signals:
        signal.pthread_sigmask = sigmask
        assert stop not in sigmask(signal.SIG_BLOCK, ())
        signal.raise_signal(stop)
    return sigmask(how, signals)

@contextmanager
def fail_suite_cleanup(recovery, tool, parent):
    try:
        with ExitStack() as cleanup:
            # Keep a detached helper from changing the fixture after the gate exits.
            with patch.object(os, "pidfd_open", create=True, side_effect=PermissionError("fixture pidfd refusal")):
                folder = cleanup.enter_context(allocate(recovery, tool, parent))
            yield folder

            def refuse_removal(path, **options):
                if path == folder:
                    raise OSError("fixture cleanup failure")
                return remove(path, **options)

            build_folders._remove_build_folder = refuse_removal
    except OSError as error:
        assert str(error) == "fixture cleanup failure"
        assert folder.is_dir()
        signal.pthread_sigmask = stop_before_mask
        raise
    finally:
        build_folders._remove_build_folder = remove

gate.gate_temporary = fail_suite_cleanup
"""
        buildlog = self.root / f"records-{signum.name}-{status}"
        with mock.patch.dict(self.environment, {"BUILDLOG_DIR": str(buildlog)}):
            result = self.run_gate("--tests-only", "--full", own_process=True, preamble=preamble)
        self.assertEqual(result.returncode, status, result.stdout + result.stderr)
        rows = [row for path in buildlog.glob("*/*.jsonl") for row in store.locked_rows(path)]
        start, = [row for row in rows if row.get("kind") == "gate_folder_start"]
        ends = [row for row in rows if row.get("kind") in ("gate_run", "gate_folder_end")]
        self.assertEqual([(row.get("end"), row.get("suite_folders")) for row in ends],
                         [(end, [start["folder"]])])

    def test_sigterm_during_the_timing_append_writes_one_end(self) -> None:
        preamble = """from scripts.buildlog import store
write_all = store._write_all

def stop_during_timing_append(descriptor, data):
    if data.startswith(b'{"kind":"gate_run",'):
        middle = len(data) // 2
        write_all(descriptor, data[:middle])
        signal.raise_signal(signal.SIGTERM)
        assert signal.SIGTERM in signal.sigpending()
        write_all(descriptor, data[middle:])
    else:
        write_all(descriptor, data)

store._write_all = stop_during_timing_append
"""
        result = self.run_gate("--tests-only", "--full", own_process=True, preamble=preamble)
        self.assertEqual(result.returncode, -signal.SIGTERM, result.stdout + result.stderr)
        self.assertEqual(self.only_record().get("end"), "normal")
        kinds = [row.get("kind") for path in Path(self.environment["BUILDLOG_DIR"]).glob("*/*.jsonl")
                 for row in store.locked_rows(path)]
        self.assertEqual(kinds.count("gate_folder_end"), 0)

    def test_sigint_during_timing_sync_writes_one_end(self) -> None:
        preamble = """from scripts.buildlog import store
write_all = store._write_all
sync = os.fsync
signal.signal(signal.SIGINT, signal.default_int_handler)
signal.pthread_sigmask(signal.SIG_UNBLOCK, {signal.SIGINT})

def arm_after_append(descriptor, data):
    write_all(descriptor, data)
    if data.startswith(b'{"kind":"gate_run",'):
        def interrupt_sync(sync_descriptor):
            assert sync_descriptor == descriptor
            os.fsync = sync
            signal.raise_signal(signal.SIGINT)
            assert signal.SIGINT in signal.sigpending()
            sync(sync_descriptor)

        os.fsync = interrupt_sync

store._write_all = arm_after_append
"""
        result = self.run_gate("--tests-only", "--full", own_process=True, preamble=preamble)
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        rows = [row for path in Path(self.environment["BUILDLOG_DIR"]).glob("*/*.jsonl")
                for row in store.locked_rows(path)]
        ends = [(row["kind"], row.get("end")) for row in rows if row.get("kind") in ("gate_run", "gate_folder_end")]
        self.assertEqual(ends, [("gate_run", "normal")])

    @gate_suites("hooks", "notify", "direct")
    def test_record_keeps_each_attempt_and_only_failed_or_slow_tests(self) -> None:
        self.configure_gate("gate_memory_limit_gib=5.5")
        for suite in self.suites:
            extra = SLOW_TESTS if suite == "direct" else ""
            self.write(self.checkout / "scripts" / suite / "test_first.py", SUITE_MODULE + FIXED_DURATION + extra)
        _ = self.commit(self.checkout, "fixed test durations")
        self.write(self.state / "fail-first-hooks", "fail")
        launches: list[tuple[list[str], Path, dict[str, str]]] = []
        finished: list[gate.GateJobResult] = []
        start = gate.start_gate_job
        finish = gate.finish_gate_job

        def observe_start(suite: str, path: Path, argv: list[str], repo: Path,
                          environment: dict[str, str], log: Path, *,
                          kind: gate.GateJobKind = gate.GateJobKind.TEST_MODULE
                          ) -> gate.RunningGateJob:
            self.assertIs(kind, gate.GateJobKind.TEST_MODULE)
            job = start(suite, path, argv, repo, environment, log, kind=kind)
            # Supply a measured peak to test its path into the record.
            job.peak_memory_mib = 12.5
            launches.append((argv, log.parent, environment))
            return job

        def observe_finish(job: gate.RunningGateJob, status: int) -> gate.GateJobResult:
            result = finish(job, status)
            finished.append(result)
            return result

        with mock.patch.object(gate, "start_gate_job", side_effect=observe_start), \
                mock.patch.object(gate, "finish_gate_job", side_effect=observe_finish):
            result = self.run_gate("--tests-only", "--full")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        record = self.only_record()
        self.assertEqual((record["selection"], record["reason"], record["status"], record["aborted"]),
                         ("full", "--full", 0, False))
        self.assertEqual((record["checkout"], record["branch"], record["source"], record["dirty"]),
                         (str(self.checkout), "integration", "tests-only", False))
        self.assertEqual(record["sha"], self.git(self.checkout, "rev-parse", "HEAD"))
        self.assertEqual(record["tree"], self.git(self.checkout, "rev-parse", "HEAD^{tree}"))
        self.assertLessEqual(datetime.fromisoformat(record["started_at"]), datetime.fromisoformat(record["ended_at"]))
        for stamp in (record["started_at"], record["ended_at"]):
            self.assertEqual(stamp, store.utc_iso(datetime.fromisoformat(stamp).timestamp()))
        self.assertGreaterEqual(record["wall_s"], 0)
        self.assertEqual(record["hold_wait_s"], 0)
        self.assertGreater(record["max_jobs"], 0)
        self.assertEqual(record["cap_mib"], 5632)
        self.assertGreaterEqual(record["peak_mib"], 0)
        self.assertCountEqual([(suite["suite"], suite["status"]) for suite in record["suites"]],
                              [(suite, 0) for suite in self.suites])
        self.assertTrue(all(suite["wall_s"] >= 0 for suite in record["suites"]))
        modules = {(row["suite"], row["module"], row["attempt"]): row for row in record["modules"]}
        self.assertCountEqual(modules, [
            ("hooks", "test_first.py", 1), ("hooks", "test_first.py", 2),
            ("notify", "test_first.py", 1), ("direct", "test_first.py", 1),
        ])
        first = modules[("hooks", "test_first.py", 1)]
        retried = modules[("hooks", "test_first.py", 2)]
        self.assertEqual((first["status"], first["tests_run"], first["failures"], first["errors"], first["skipped"]),
                         (1, 1, 1, 0, 0))
        self.assertEqual(first["tests"], [{"test": "FixtureTest.test_gate_fixture", "s": 0.25, "status": "fail"}])
        self.assertEqual(first["tests_s"], 0.25)
        self.assertEqual((retried["status"], retried["tests_run"], retried["failures"], retried["tests_s"]), (0, 1, 0, 0.25))
        self.assertEqual(retried["tests"], [])
        kept = gzip.decompress((Path(self.environment["BUILDLOG_DIR"]) / first["log"]).read_bytes()).decode("utf-8")
        self.assertIn("Traceback (most recent call last):", kept)
        self.assertIn("AssertionError: fixture first run in hooks/test_first.py", kept)
        self.assertEqual(retried["log"], "")
        passing = modules[("notify", "test_first.py", 1)]
        self.assertEqual((passing["status"], passing["tests_run"], passing["tests_s"], passing["tests"]), (0, 1, 0.25, []))
        self.assertEqual(passing["log"], "")
        slow = modules[("direct", "test_first.py", 1)]
        self.assertEqual((slow["status"], slow["tests_run"], slow["tests_s"]), (0, 4, 6.5))
        self.assertEqual(slow["tests"], [
            {"test": "FixtureTest.test_slower", "s": 4.0, "status": "pass"},
            {"test": "FixtureTest.test_slow", "s": 2.0, "status": "pass"},
        ])
        for row in record["modules"]:
            execution = next(job for job in finished
                             if (job.suite, job.module, job.returncode) == (row["suite"], row["module"], row["status"]))
            self.assertEqual((row["wall_s"], row["cpu_s"]), (execution.seconds, execution.cpu_seconds))
            self.assertGreaterEqual(row["peak_mib"], 12.5)
        runner = str(self.checkout / "scripts/test_times/module_run.py")
        self.assertEqual(len(launches), 4)
        for argv, root, environment in launches:
            self.assertEqual(argv[1], runner)
            self.assertEqual(environment["TEST_TIMES_OUT"], str(root / "test-times.json"))
            self.assertFalse(root.exists())

    @gate_suites("hooks", "notify")
    def test_failed_module_tracebacks_survive_cleanup_and_passing_modules_keep_no_log(self) -> None:
        self.write(self.state / "red-hooks", "fail")
        result = self.run_gate("--tests-only", "--full")
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        record = self.only_record()
        failed = [module for module in record["modules"] if module["suite"] == "hooks"]
        self.assertEqual([module["attempt"] for module in failed], [1, 2])
        self.assertEqual(len({module["log"] for module in failed}), 2)
        for module in failed:
            kept = gzip.decompress((Path(self.environment["BUILDLOG_DIR"]) / module["log"]).read_bytes()).decode("utf-8")
            self.assertIn("Traceback (most recent call last):", kept)
            self.assertIn("AssertionError: fixture failure in hooks/test_first.py", kept)
        passing, = [module for module in record["modules"] if module["suite"] == "notify"]
        self.assertEqual((passing["status"], passing["log"]), (0, ""))

    def test_a_dead_module_has_a_missing_times_reason_on_each_attempt(self) -> None:
        self.write(self.state / "signal-hooks", "always")
        result = self.run_gate("--tests-only", "--full")
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        record = self.only_record()
        self.assertEqual((record["status"], record["aborted"]), (1, False))
        self.assertEqual([(suite["suite"], suite["status"]) for suite in record["suites"]], [("hooks", 1)])
        modules = record["modules"]
        self.assertEqual([row["attempt"] for row in modules], [1, 2])
        for row in modules:
            self.assertNotEqual(row["status"], 0)
            self.assertIn("test-times.json", row["times_missing"])
            self.assertEqual((row["restart"], row["tests_run"], row["tests_s"], row["tests"]), ("", 0, 0.0, []))

    def test_full_and_reused_runs_record_no_type_job(self) -> None:
        first = self.run_gate("--full")
        self.assertEqual(first.returncode, 0, first.stdout + first.stderr)
        full = self.only_record()
        self.assertEqual((full["selection"], full["source"], full["status"]), ("full", "checkpoint", 0))
        self.assertEqual(full["sha"], self.git(self.checkout, "rev-parse", "HEAD"))
        self.record_recent_evidence()
        self.clear_gate_events()
        second = self.run_gate("--tests-only")
        self.assertEqual(second.returncode, 0, second.stdout + second.stderr)
        records = [record for record in self.gate_run_records() if record.get("step") == gate.SuiteMode.GATE.value]
        self.assertEqual(len(records), 2)
        reused = records[1]
        self.assertEqual((reused["selection"], reused["reason"], reused["source"], reused["status"]),
                         ("reused", "", "tests-only", 0))
        self.assertEqual(reused["suites"], [])
        self.assertEqual(self.module_events(), [])
        self.assertEqual(reused["modules"], [])
        self.assertTrue(full["modules"])
        self.assertFalse(any((row["suite"], row["module"]) == gate_record.TYPE_CHECK_JOB
                             for row in full["modules"]))

    def test_record_write_and_config_failures_keep_the_output_and_verdict(self) -> None:
        with mock.patch.object(gate, "process_memory_mib", return_value={os.getpid(): 16.0}), \
                mock.patch.object(gate, "one_minute_load", return_value=0.0):
            # A first passing run gives each compared run the same time limit history.
            history = self.run_gate("--tests-only", "--full")
            self.assertEqual(history.returncode, 0, history.stdout + history.stderr)
            baseline = self.run_gate("--tests-only", "--full")
            self.assertEqual(baseline.returncode, 0, baseline.stdout + baseline.stderr)
            write = gate_record.write_gate_run
            blocked_log = self.root / "blocked-buildlog"
            self.write(blocked_log, "This file cannot hold a build log.\n")

            def blocked_write(run: gate_record.GateRun, executions: Sequence[gate_record.Execution]) -> None:
                with mock.patch.dict(os.environ, {"BUILDLOG_DIR": str(blocked_log)}):
                    write(run, executions)

            for failure in ("write", "config"):
                with self.subTest(failure=failure):
                    if failure == "write":
                        with mock.patch.object(gate_record, "write_gate_run", side_effect=blocked_write):
                            result = self.run_gate("--tests-only", "--full")
                    else:
                        _ = write_config_fixture(Path(self.environment["CONF_DIR"]) / "test_times.conf",
                                                 "slow_test_s=invalid")
                        result = self.run_gate("--tests-only", "--full")
                    self.assertEqual(result.returncode, baseline.returncode, result.stdout + result.stderr)
                    self.assertEqual(report_without_measurements(result.stdout), report_without_measurements(baseline.stdout))
                    warnings = [line for line in result.stderr.splitlines() if line.startswith("gate run not written:")]
                    self.assertEqual(len(warnings), 1, result.stderr)
                    remaining = "".join(line + "\n" for line in result.stderr.splitlines()
                                        if not line.startswith(("gate run not written:", "warning:")))
                    self.assertEqual(remaining, baseline.stderr)
        self.assertEqual(len(self.gate_run_records()), 2)
        self.assertEqual(blocked_log.read_text(), "This file cannot hold a build log.\n")

    @gate_suites("hooks", "notify", "direct")
    def test_an_exception_keeps_completed_executions_and_leaves_with_the_same_exception(self) -> None:
        failure = RuntimeError("injected stop after a completed module")
        start = gate.start_gate_job
        launched: list[gate.RunningGateJob] = []
        self.write(self.checkout / "subject.txt", "dirty test tree\n")

        def stop_second_start(suite: str, path: Path, argv: list[str], repo: Path,
                              environment: dict[str, str], log: Path, *,
                              kind: gate.GateJobKind = gate.GateJobKind.TEST_MODULE
                              ) -> gate.RunningGateJob:
            if launched:
                raise failure
            job = start(suite, path, argv, repo, environment, log, kind=kind)
            launched.append(job)
            return job

        with mock.patch.dict(os.environ, self.environment), \
                mock.patch.object(gate, "start_gate_job", side_effect=stop_second_start), \
                redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
            with self.assertRaises(RuntimeError) as caught:
                _ = gate.run_suites(self.checkout, max_running_jobs=1, full=True)
        self.assertIs(caught.exception, failure)
        self.assertEqual(len(launched), 1)
        self.assertIsNotNone(launched[0].process.returncode)
        record = self.only_record()
        self.assertEqual((record["aborted"], record["status"], record["dirty"], record["tree"]), (True, 1, True, ""))
        self.assertEqual(len(record["modules"]), 1)
        module = record["modules"][0]
        self.assertEqual((module["suite"], module["module"], module["status"]),
                         (launched[0].suite, launched[0].module, 0))

    def test_a_hold_keeps_the_stopped_attempt_before_the_requeued_attempt(self) -> None:
        self.write(self.state / "signal-hooks", "once")
        start = gate.start_gate_job
        held = False
        starts = 0
        hold_waits: list[float] = []

        def hold_first_start(suite: str, path: Path, argv: list[str], repo: Path,
                             environment: dict[str, str], log: Path, *,
                             kind: gate.GateJobKind = gate.GateJobKind.TEST_MODULE
                             ) -> gate.RunningGateJob:
            nonlocal held, starts
            starts += 1
            held = starts == 1
            return start(suite, path, argv, repo, environment, log, kind=kind)

        def release_hold(hold: gate.BuildHoldWait) -> None:
            nonlocal held
            if held:
                began = time.monotonic()
                held = False
                hold.seconds += time.monotonic() - began
                hold_waits.append(hold.seconds)

        with mock.patch.dict(os.environ, self.environment), \
                mock.patch.object(gate, "start_gate_job", side_effect=hold_first_start), \
                mock.patch.object(gate.BuildHoldWait, "admits", side_effect=lambda: not held), \
                mock.patch.object(gate.BuildHoldWait, "wait_until_free", autospec=True, side_effect=release_hold), \
                redirect_stdout(io.StringIO()) as output:
            run = gate.run_suites(self.checkout, full=True)
        self.assertTrue(run.passed, output.getvalue())
        record = self.only_record()
        self.assertEqual((record["aborted"], record["status"]), (False, 0))
        self.assertEqual(len(record["modules"]), 2)
        stopped, requeued = record["modules"]
        self.assertEqual((stopped["suite"], stopped["module"], stopped["attempt"], stopped["restart"]),
                         ("hooks", "test_first.py", 1, "hold"))
        self.assertNotEqual(stopped["status"], 0)
        self.assertEqual((requeued["attempt"], requeued["restart"], requeued["status"]), (2, "", 0))
        self.assertEqual([(suite["suite"], suite["status"]) for suite in record["suites"]], [("hooks", 0)])
        self.assertEqual(hold_waits, [record["hold_wait_s"]])
        self.assertGreater(record["hold_wait_s"], 0)
        self.assertGreaterEqual(record["wall_s"], 0)

    def test_a_failed_marker_unlink_does_not_write_an_aborted_record(self) -> None:
        marker = self.state / "runner" / "full-required"
        marker.mkdir(parents=True)
        with mock.patch.dict(os.environ, self.environment), redirect_stdout(io.StringIO()):
            with self.assertRaises(IsADirectoryError):
                _ = gate.run_suites(self.checkout, full=True)
        record = self.only_record()
        self.assertEqual((record["aborted"], record["status"]), (False, 0))
        self.assertTrue(marker.is_dir())

    def test_a_hold_read_failure_keeps_the_finished_signal_attempt(self) -> None:
        self.write(self.state / "signal-hooks", "always")
        finish = gate.finish_gate_job
        finished: list[gate.GateJobResult] = []

        def fail_hold_read_after_finish(job: gate.RunningGateJob, status: int) -> gate.GateJobResult:
            result = finish(job, status)
            finished.append(result)
            _ = self.enterContext(mock.patch.object(build_hold, "home_holds",
                                                    side_effect=OSError("fixture hold state is unreadable")))
            return result

        with mock.patch.dict(os.environ, self.environment), \
                mock.patch.object(gate, "finish_gate_job", side_effect=fail_hold_read_after_finish), \
                redirect_stdout(io.StringIO()):
            with self.assertRaisesRegex(GateRefused, "hold state cannot be read"):
                _ = gate.run_suites(self.checkout, full=True)
        self.assertEqual(len(finished), 1)
        self.assertLess(finished[0].returncode, 0)
        record = self.only_record()
        self.assertEqual((record["aborted"], record["status"]), (True, 1))
        self.assertEqual([(row["suite"], row["module"], row["status"]) for row in record["modules"]],
                         [(finished[0].suite, finished[0].module, finished[0].returncode)])

    def test_an_abort_during_a_hold_records_the_current_wait(self) -> None:
        self.write(self.state / "signal-hooks", "once")
        finish = gate.finish_gate_job
        admits = gate.BuildHoldWait.admits
        completed = False
        wait_started: list[float] = []
        wait_frozen: list[float] = []
        failure = GateRefused("fixture interrupts the hold wait")

        def finish_before_hold(job: gate.RunningGateJob, status: int) -> gate.GateJobResult:
            nonlocal completed
            result = finish(job, status)
            completed = True
            return result

        def admit_until_finished(hold: gate.BuildHoldWait) -> bool:
            if completed:
                hold.waiting = True
                return False
            return admits(hold)

        def stop_current_wait(hold: gate.BuildHoldWait) -> None:
            if not completed:
                return
            hold.started = time.monotonic()
            wait_started.append(hold.started)
            hold.waiting = True
            frozen = hold.started + 3.0
            wait_frozen.append(frozen)
            _ = self.enterContext(mock.patch.object(time, "monotonic", return_value=frozen))
            raise failure

        before = time.monotonic()
        with mock.patch.dict(os.environ, self.environment), \
                mock.patch.object(gate, "finish_gate_job", side_effect=finish_before_hold), \
                mock.patch.object(gate.BuildHoldWait, "admits", autospec=True, side_effect=admit_until_finished), \
                mock.patch.object(gate.BuildHoldWait, "wait_until_free", autospec=True, side_effect=stop_current_wait), \
                redirect_stdout(io.StringIO()):
            with self.assertRaises(GateRefused) as caught:
                _ = gate.run_suites(self.checkout, full=True)
        self.assertIs(caught.exception, failure)
        record = self.only_record()
        # The gate records frozen - started. Near a power of two, that float is not exactly 3.0.
        waited = wait_frozen[0] - wait_started[0]
        self.assertAlmostEqual(waited, 3.0, delta=1e-9)
        self.assertEqual((record["aborted"], record["status"], record["hold_wait_s"]), (True, 1, waited))
        self.assertEqual([suite["status"] for suite in record["suites"]], [0])
        self.assertGreaterEqual(record["wall_s"], 0)
        self.assertLessEqual(record["wall_s"], wait_started[0] - before)
        self.assertEqual(len(record["modules"]), 1)


class BuildHoldWaitTests(unittest.TestCase):
    def test_waited_seconds_include_only_an_active_wait(self) -> None:
        hold = gate.BuildHoldWait()
        hold.seconds = 4.0
        hold.started = 10.0
        hold.waiting = True
        with mock.patch.object(time, "monotonic", return_value=17.0):
            self.assertEqual(hold.waited_s(), 11.0)
        hold.waiting = False
        with mock.patch.object(time, "monotonic", side_effect=AssertionError("The wait has ended")):
            self.assertEqual(hold.waited_s(), 4.0)


if __name__ == "__main__":
    _ = unittest.main()
