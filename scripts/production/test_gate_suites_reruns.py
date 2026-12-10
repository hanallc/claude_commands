"""Test the gate suite runner."""

from __future__ import annotations
from scripts.build_queue import queue_place

import unittest
import io
import os
import subprocess
from typing import cast, final
from contextlib import redirect_stdout
from unittest import mock
from scripts.production import checkpoint_gate, gate
from scripts.production.gate_modules import GateRefused, discover_test_modules
from scripts.production.gate_routes import ModuleOutcome
from scripts.production.gate_test_support import gate_suites, wait_for_file
from scripts.production.gate_suites_test_support import GateSuitesFixture
from scripts.lint.memory_test_support import write_config_fixture
from scripts.test_times import gate_record
from pathlib import Path

SECOND_TEST = '''

class SecondTest(unittest.TestCase):
    def test_second(self):
        with (state / "second-test-runs").open("a") as output:
            output.write("ran ")
'''
SETUP_FAILURE_TEST = '''

class SetupTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        marker = state / "class-setup-failed"
        if not marker.exists():
            marker.write_text("once")
            raise RuntimeError("fixture class setup failure")

    def test_after_setup(self):
        pass
'''


def timed_tests(result: gate.GateJobResult) -> list[str]:
    if isinstance(result.times, (gate_record.NoModuleTimes, gate_record.TimingNotApplicable)):
        raise AssertionError(f"{result.module} has no module times")
    return sorted(test["test"] for test in result.times["tests"])


@final
class MergeGateRerunsTests(GateSuitesFixture):
    @gate_suites("hooks")
    def test_memory_recovery_message_does_not_count_as_a_checkpoint_flake(self) -> None:
        self.configure_gate("gate_memory_limit_gib=4")
        output = io.StringIO()
        with (mock.patch.dict(os.environ, self.environment), redirect_stdout(output),
              mock.patch.object(gate_record, "write_gate_run") as record,
              self.sampling_module_memory({"hooks/test_first.py": (5120.0, 64.0)})):
            run = gate.run_suites(self.checkout, full=True, max_running_jobs=1)
        log = output.getvalue()
        self.assertTrue(run.passed, log)
        self.assertIn("Rerun alone: hooks/test_first.py passed", log)
        self.assertEqual(checkpoint_gate.gate_rerun_red(["gate.py"], log), frozenset())
        saved = cast(gate_record.GateRun, record.call_args.args[0])
        first, second = saved["modules"]
        self.assertEqual((first["attempt"], second["attempt"]), (1, 2))
        self.assertIn("peak memory", first.get("stop_reason", ""))

    @gate_suites("hooks", "lib")
    def test_confirmed_red_finishes_running_modules_and_omits_waiting_modules(self) -> None:
        self.write(self.state / "red-hooks", "red")
        self.write(self.state / "concurrency-barrier", "held")
        start = gate.start_gate_job
        finish = gate.finish_gate_job
        other: list[Path] = []

        def start_module(suite: str, path: Path, argv: list[str], repo: Path,
                         environment: dict[str, str], log: Path) -> gate.RunningGateJob:
            job = start(suite, path, argv, repo, environment, log)
            wait_for_file(self.state / f"{job.process.pid}.started")
            release = self.state / f"{job.process.pid}.released"
            if suite == "lib" and not other:
                other.append(release)
            else:
                release.touch()
            return job

        def finish_module(job: gate.RunningGateJob, status: int) -> gate.GateJobResult:
            if job.suite == "hooks" and other:
                other[0].touch()
            return finish(job, status)

        output = io.StringIO()
        with (mock.patch.dict(os.environ, self.environment), redirect_stdout(output),
              mock.patch.object(gate, "start_gate_job", side_effect=start_module),
              mock.patch.object(gate, "finish_gate_job", side_effect=finish_module),
              mock.patch.object(gate_record, "write_gate_run", wraps=gate_record.write_gate_run) as record):
            run = gate.run_suites(self.checkout, full=True, max_running_jobs=2)
        log = output.getvalue()
        self.assertFalse(run.passed, log)
        self.assertEqual(log.splitlines().count("1 modules did not run"), 1, log)
        self.assertIn("Red module: hooks/test_first.py", log)
        self.assertCountEqual([(job.suite, job.module, job.returncode) for job in run.jobs],
                              [("hooks", "test_first.py", 1), ("lib", "test_first.py", 0)])
        executions = [f"{job.suite}/{job.module}" for job in run.executions]
        self.assertCountEqual(executions, ["hooks/test_first.py", "hooks/test_first.py", "lib/test_first.py"])
        self.assertNotIn("lib/test_second.py", gate.read_measures(self.state / "runner/module_seconds.json"))
        record.assert_called_once()
        saved = cast(gate_record.GateRun, record.call_args.args[0])
        self.assertNotIn("test_second.py", [module["module"] for module in saved["modules"]])

    @gate_suites("hooks", "lib")
    def test_a_flake_reruns_alone_before_waiting_modules_start(self) -> None:
        self.write(self.state / "fail-first-hooks", "once")
        output = io.StringIO()
        with mock.patch.dict(os.environ, self.environment), redirect_stdout(output):
            run = gate.run_suites(self.checkout, full=True, max_running_jobs=1)
        log = output.getvalue()
        self.assertTrue(run.passed, log)
        self.assertIn("Rerun alone: hooks/test_first.py passed", log)
        self.assertEqual(checkpoint_gate.gate_rerun_red(["gate.py"], log), frozenset({"hooks/test_first.py"}))
        self.assertEqual(self.pass_records(), [])
        self.assertNotIn("modules did not run", log)
        starts = [f"{row['suite']}/{row['module']}" for row in self.module_events() if row["event"] == "start"]
        self.assertEqual(starts, ["hooks/test_first.py", "hooks/test_first.py", "lib/test_first.py", "lib/test_second.py"])

    @gate_suites("hooks", "lib")
    def test_rerun_limit_counts_failures_from_each_group(self) -> None:
        _ = write_config_fixture(Path(self.environment["CONF_DIR"]) / "gate.conf", "rerun.max_failed_modules=1\n")
        for suite in ("hooks", "lib"):
            self.write(self.state / f"fail-first-{suite}", "once")
        output = io.StringIO()
        with mock.patch.dict(os.environ, self.environment), redirect_stdout(output):
            run = gate.run_suites(self.checkout, full=True, max_running_jobs=1)
        log = output.getvalue()
        self.assertFalse(run.passed, log)
        self.assertEqual(log.count("Rerun alone:"), 1, log)
        self.assertIn("2 modules failed; this is a real breakage", log)
        self.assertEqual(run.module_outcomes(), {"hooks/test_first.py": ModuleOutcome.FLAKE,
                                                "lib/test_first.py": ModuleOutcome.RED,
                                                "lib/test_second.py": ModuleOutcome.DID_NOT_RUN})

    @gate_suites("hooks", "lib")
    def test_memory_stop_does_not_count_as_a_red_module(self) -> None:
        self.configure_gate("gate_memory_limit_gib=4")
        self.write(self.state / "red-lib", "red")
        output = io.StringIO()
        with (mock.patch.dict(os.environ, self.environment), redirect_stdout(output),
              self.sampling_module_memory({"hooks/test_first.py": (5120.0, 32.0)})):
            run = gate.run_suites(self.checkout, full=True, max_running_jobs=1)
        log = output.getvalue()
        self.assertFalse(run.passed, log)
        self.assertIn("1 modules did not run", log)
        self.assertIn("Red module: lib/test_first.py", log)
        self.assertNotIn("Red module: hooks/test_first.py", log)
        attempts = [job for job in run.executions if job.suite == "hooks"]
        self.assertEqual(len(attempts), 2)
        self.assertTrue(attempts[0].memory_stopped)
        self.assertEqual(attempts[1].returncode, 0)

    def test_memory_stop_with_a_tripwire_reports_failure_without_a_rerun(self) -> None:
        module = self.checkout / "scripts/hooks/test_first.py"
        self.write(module, module.read_text().replace(
            '        if (state / "sample-module-memory").exists():',
            '        import subprocess\n'
            + '        subprocess.run(["cargo", "--version"], check=False)\n'
            + '        if (state / "sample-module-memory").exists():', 1))
        self.configure_gate("gate_memory_limit_gib=4")
        self.record_module_peaks({"hooks/test_first.py": 48.0})
        output = io.StringIO()
        with mock.patch.dict(os.environ, self.environment), \
                self.sampling_module_memory({"hooks/test_first.py": (5120.0, 32.0)}), redirect_stdout(output):
            run = gate.run_suites(self.checkout)
        self.assertFalse(run.passed, output.getvalue())
        result, = run.executions
        self.assertTrue(result.tripwire_tripped)
        self.assertIn("peak memory 5.000 GiB", result.killed_for)
        self.assertIn("a test started real cargo: --version", result.output)
        starts = [event for event in self.module_events() if event["event"] == "start"]
        self.assertEqual(len(starts), 1)
        self.assertNotIn("Rerun alone:", output.getvalue())
        self.assertEqual(gate.read_measures(self.state / "runner/module_peak_mib.json"),
                         {"hooks/test_first.py": 48.0})
        message, = [call for call in self.calls() if call["tool"] == "send.py"]
        self.assertEqual(message["args"][:4], ["--to", "sdlc", "--from", "gate"])
        text = message["args"][message["args"].index("--text") + 1]
        self.assertIn("the gate fails", text)
        self.assertNotIn("runs again alone", text)
        self.assertTrue(text.startswith("gate gate integration checkpoint "), text)
        for detail in (self.base[:7], "hooks/test_first.py", "5.000 GiB", "limit 4 GiB"):
            self.assertIn(detail, text)

    @gate_suites("lib", "hooks")
    def test_memory_stopped_module_passes_alone_and_messages_name_the_gate(self) -> None:
        for mode in gate.SuiteMode:
            with self.subTest(mode=mode):
                self.restore_fixture(("lib", "hooks"))
                self.configure_gate("gate_memory_limit_gib=4")
                output = io.StringIO()
                with mock.patch.dict(os.environ, self.environment), \
                        self.sampling_module_memory({"hooks/test_first.py": (5120.0, 64.0)}), redirect_stdout(output):
                    run = gate.run_suites(self.checkout, mode=mode, full=True)
                self.assertTrue(run.passed, output.getvalue())
                attempts = [job for job in run.executions if job.suite == "hooks"]
                self.assertEqual(len(attempts), 2)
                self.assertNotEqual(attempts[0].returncode, 0)
                self.assertIn("peak memory 5.000 GiB", attempts[0].killed_for)
                self.assertEqual(attempts[1].returncode, 0)
                self.assertEqual([job for job in run.jobs if job.suite == "hooks"], [attempts[-1]])
                events = self.module_events()
                self.assertEqual([event["event"] for event in events[-2:]], ["start", "finish"])
                self.assertEqual(events[-2]["suite"], "hooks")
                self.assertIn("passed on rerun alone; first run", output.getvalue())
                messages = [call for call in self.calls() if call["tool"] == "send.py"]
                self.assertEqual(len(messages), 1)
                self.assertEqual(messages[0]["args"][:4], ["--to", "sdlc", "--from", "gate"])
                text = messages[0]["args"][messages[0]["args"].index("--text") + 1]
                for detail in (mode.value, "integration", self.base[:7], "hooks/test_first.py", "5.000 GiB",
                               "limit 4 GiB", "runs again alone"):
                    self.assertIn(detail, text)

    def test_memory_retry_count_is_read_at_use_and_exhausted_stops_fail(self) -> None:
        cases = ((0, (5120.0,), False), (1, (5120.0, 6144.0), False), (2, (5120.0, 6144.0, 64.0), True))
        for reruns, samples, passed in cases:
            with self.subTest(reruns=reruns):
                self.restore_fixture(("hooks",))
                self.configure_gate("gate_memory_limit_gib=4")
                _ = write_config_fixture(Path(self.environment["CONF_DIR"]) / "gate.conf",
                                         f"memory_stop_reruns={reruns}\nrerun.max_failed_modules=0\n")
                self.record_module_peaks({"hooks/test_first.py": 48.0})
                output = io.StringIO()
                with mock.patch.dict(os.environ, self.environment), \
                        self.sampling_module_memory({"hooks/test_first.py": samples}) as started, redirect_stdout(output):
                    run = gate.run_suites(self.checkout)
                self.assertEqual(run.passed, passed, output.getvalue())
                self.assertEqual(len(started), len(samples))
                self.assertEqual(len(run.executions), len(samples))
                peaks = gate.read_measures(self.state / "runner/module_peak_mib.json")
                self.assertEqual(peaks, {"hooks/test_first.py": 64.0 if passed else 48.0})
                stops = [job for job in started if job.killed_for]
                messages = [call for call in self.calls() if call["tool"] == "send.py"]
                self.assertEqual(len(messages), len(stops))
                for number, (job, message) in enumerate(zip(stops, messages, strict=True)):
                    self.assert_process_stopped(job.process.pid)
                    text = message["args"][message["args"].index("--text") + 1]
                    self.assertIn(f"{samples[number] / 1024:.3f} GiB", text)
                    self.assertIn("runs again alone" if number < reruns else "the gate fails", text)
                if not passed:
                    self.assertIn(f"peak memory {samples[-1] / 1024:.3f} GiB", run.jobs[0].killed_for)
                    self.assertIn(run.jobs[0].killed_for, run.jobs[0].output)
                    self.assertIn("hooks: RED", output.getvalue())

    @gate_suites("hooks", "lib")
    def test_memory_stops_retry_even_when_ordinary_failures_exceed_the_limit(self) -> None:
        _ = write_config_fixture(Path(self.environment["CONF_DIR"]) / "gate.conf", "rerun.max_failed_modules=0\n")
        self.write(self.state / "red-lib", "red")
        self.configure_gate("gate_memory_limit_gib=4")
        output = io.StringIO()
        with mock.patch.dict(os.environ, self.environment), \
                self.sampling_module_memory({"hooks/test_first.py": (5120.0, 32.0)}), redirect_stdout(output):
            run = gate.run_suites(self.checkout, full=True, max_running_jobs=1)
        log = output.getvalue()
        self.assertFalse(run.passed, log)
        starts = [f"{row['suite']}/{row['module']}" for row in self.module_events() if row["event"] == "start"]
        self.assertEqual(starts, ["hooks/test_first.py", "lib/test_first.py", "hooks/test_first.py"], log)
        self.assertIn("1 modules failed; this is a real breakage", log)
        self.assertIn("Rerun alone: hooks/test_first.py passed", log)
        memory_stop, ordinary_failure, retry = run.executions
        self.assertEqual(memory_stop.name, "hooks/test_first.py")
        self.assertTrue(memory_stop.memory_stopped)
        self.assertIn(memory_stop.killed_for, memory_stop.output)
        self.assertEqual((ordinary_failure.name, ordinary_failure.returncode), ("lib/test_first.py", 1))
        self.assertIn("fixture failure in lib/test_first.py", ordinary_failure.output)
        self.assertEqual((retry.name, retry.returncode), ("hooks/test_first.py", 0))
        self.assertEqual(run.module_outcomes(), {"hooks/test_first.py": ModuleOutcome.PASSED,
                                                "lib/test_first.py": ModuleOutcome.RED,
                                                "lib/test_second.py": ModuleOutcome.DID_NOT_RUN})

    def test_failed_memory_messages_do_not_change_the_gate_verdict(self) -> None:
        for samples, passed in (((5120.0, 32.0), True), ((5120.0, 5120.0), False)):
            with self.subTest(passed=passed):
                self.restore_fixture(("hooks",))
                self.configure_gate("gate_memory_limit_gib=4")
                self.write(self.state / "send-fails", "fail")
                output = io.StringIO()
                with mock.patch.dict(os.environ, self.environment), \
                        self.sampling_module_memory({"hooks/test_first.py": samples}), redirect_stdout(output):
                    run = gate.run_suites(self.checkout)
                self.assertEqual(run.passed, passed, output.getvalue())
                stops = [job for job in run.executions if job.killed_for]
                messages = [call for call in self.calls() if call["tool"] == "send.py"]
                self.assertEqual(len(messages), len(stops))
                self.assertEqual(output.getvalue().count("Memory stop message could not be sent:"), len(stops))
                self.assertIn("fixture message failed", output.getvalue())

    @gate_suites("lib", "hooks")
    def test_red_modules_fail_again_print_both_outputs_and_reset(self) -> None:
        self.write(self.state / "red-lib", "red")
        self.write(self.state / "red-hooks", "red")
        self.record_module_peaks({f"{suite}/{path.name}": 48.0
                                  for suite, path in discover_test_modules(self.checkout)})
        result = self.run_gate()
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assert_not_pushed()
        self.assertEqual(self.git(self.checkout, "rev-parse", "HEAD"), self.base)
        self.assertEqual(self.git(self.checkout, "status", "--porcelain"), "")
        for suite, module in (("lib", "test_first.py"), ("lib", "test_second.py"), ("hooks", "test_first.py")):
            self.assertIn(f"Red module: {suite}/{module}", result.stdout)
            self.assertIn(f"fixture failure in {suite}/{module}", result.stdout + result.stderr)
            first = result.stdout.index(f"--- {suite}/{module} first run exit=1 ---")
            second = result.stdout.index(f"--- {suite}/{module} rerun alone exit=1 ---")
            self.assertLess(first, second)
            self.assertIn(f"fixture failure in {suite}/{module}", result.stdout[first:second])
            self.assertIn(f"fixture rerun in {suite}/{module}", result.stdout[second:])
        starts = [row for row in self.module_events() if row["event"] == "start"]
        self.assertEqual(len(starts), self.module_count + 3)
        self.assertEqual(result.stdout.splitlines().count("0 modules did not run"), 1)

    @gate_suites("lib", "hooks")
    def test_failed_modules_pass_alone_and_keep_first_output_and_times(self) -> None:
        self.write(self.state / "fail-first-lib", "fail")
        self.environment["BUILDLOG_SCOPE"] = "1"
        output = io.StringIO()
        first_results: list[gate.GateJobResult] = []
        finish = gate.finish_gate_job

        def record_finish(job: gate.RunningGateJob, status: int) -> gate.GateJobResult:
            result = finish(job, status)
            first_results.append(result)
            return result

        with mock.patch.dict(os.environ, self.environment), \
                mock.patch.object(queue_place, "in_builds_slice", return_value=False), \
                mock.patch.object(gate, "finish_gate_job", side_effect=record_finish), redirect_stdout(output):
            run = gate.run_suites(self.checkout, type_dirs=("scripts/production",))
        report = output.getvalue()
        self.assertTrue(run.passed, report)
        self.assertEqual(len(run.jobs), self.module_count + 1)
        for module in ("test_first.py", "test_second.py"):
            self.assertRegex(report, rf"Rerun alone: lib/{module} passed \(first run exit 1, [\d.]+ s\)")
            self.assertIn(f"--- lib/{module} passed on rerun alone; first run exit=1 ---", report)
            self.assertIn(f"fixture first run in lib/{module}", report)
        self.assertRegex(report, r"(?m)^lib: OK [\d.]+s$")
        starts = [row for row in self.module_events() if row["event"] == "start"]
        self.assertEqual(len(starts), self.module_count + 2)
        self.assertTrue(all(row["suite"] == "lib" for row in starts[self.module_count:]))
        events = self.module_events()
        first_rerun = events.index(starts[self.module_count])
        self.assertEqual(sum(row["event"] == "finish" for row in events[:first_rerun]), self.module_count - 2)
        self.assertEqual([row["event"] for row in events[first_rerun:]], ["start", "finish", "start", "finish"])
        runner = self.state / "runner"
        timings = gate.read_measures(runner / "module_seconds.json")
        history = gate.read_history(runner / "module_history.json")
        for first in first_results[:self.module_count + 1]:
            if first.suite != "types":
                key = f"{first.suite}/{first.module}"
                self.assertEqual(timings[key], first.seconds)
                self.assertEqual(history[key], [first.seconds])
        scopes = [call for call in self.calls() if call["tool"] == "systemd-run"]
        self.assertEqual(len(scopes), self.module_count + 3)
        flags = ["--user", "--scope", "--quiet", "--collect", "--expand-environment=no", "--slice=builds.slice", "--"]
        self.assertEqual(scopes[0]["args"], [*flags, "true"])
        for call in scopes[1:]:
            self.assertEqual(call["args"][:len(flags)], flags)
        for call in scopes[-2:]:
            # A rerun names the failed test after the module's first-run arguments.
            self.assertEqual(call["args"][-1], "FixtureTest.test_gate_fixture")
            self.assertEqual(sum(previous["args"] == call["args"][:-1] for previous in scopes), 1)
        self.assertFalse(any("basedpyright" in " ".join(call["args"]) for call in scopes))

    @gate_suites("lib", "hooks")
    def test_whole_machine_can_rerun_a_failed_module_alone(self) -> None:
        self.write(self.state / "fail-first-hooks", "once")
        machine = gate.WholeMachine(rerun_failed_modules=True)
        with mock.patch.dict(os.environ, self.environment), redirect_stdout(io.StringIO()) as output:
            run = gate.run_suites(self.checkout, full=True, machine=machine, selected=gate.ALL_MODULES)
        self.assertTrue(run.passed, output.getvalue())
        self.assertIn("--- hooks/test_first.py passed on rerun alone; first run exit=1 ---", output.getvalue())
        first, second = (job for job in run.executions if job.suite == "hooks")
        self.assertEqual((first.returncode, second.returncode), (1, 0))
        self.assertIn("fixture first run in hooks/test_first.py", first.output)
        self.assertEqual([job for job in run.jobs if job.suite == "hooks"], [second])
        events = self.module_events()
        self.assertEqual([event["event"] for event in events[-2:]], ["start", "finish"])
        self.assertTrue(all(event["suite"] == "hooks" for event in events[-2:]))
        self.assertEqual(sum(event["event"] == "start" for event in events), self.module_count + 1)

    @gate_suites("hooks")
    def test_whole_machine_memory_stop_reports_red_without_a_rerun(self) -> None:
        machine = gate.WholeMachine(rerun_failed_modules=True, module_memory_stop=gate.BoxModuleMemoryStop(8))
        output = io.StringIO()
        with (mock.patch.dict(os.environ, self.environment),
              self.sampling_module_memory({"hooks/test_first.py": (9216.0, 32.0)}),
              redirect_stdout(output)):
            run = gate.run_suites(self.checkout, machine=machine)
        log = output.getvalue()
        self.assertFalse(run.passed, log)
        result, = run.executions
        self.assertEqual(run.jobs, (result,))
        self.assertTrue(result.memory_stopped)
        self.assertIn("hooks: RED", log)
        self.assertIn("hooks/test_first.py killed: peak memory 9.000 GiB exceeds the box module memory stop of 8 GiB", log)
        self.assertIn("Largest module peak: 9.000 GiB (sampled memory); module: hooks/test_first.py", log)
        self.assertEqual(result.peak_mib, 9216.0)
        self.assertEqual([event["event"] for event in self.module_events()], ["start"])
        self.assertFalse(any(call["tool"] == "send.py" for call in self.calls()))

    @gate_suites("lib", "hooks")
    def test_a_rerun_runs_only_the_failed_tests_of_its_module(self) -> None:
        module = self.checkout / "scripts/lib/test_first.py"
        self.write(module, module.read_text() + SECOND_TEST)
        self.write(self.state / "fail-first-lib", "fail")
        with mock.patch.dict(os.environ, self.environment), redirect_stdout(io.StringIO()) as output:
            run = gate.run_suites(self.checkout)
        self.assertTrue(run.passed, output.getvalue())
        self.assertRegex(output.getvalue(), r"Rerun alone: lib/test_first.py passed \(first run exit 1, [\d.]+ s\)")
        first, rerun = (job for job in run.executions if (job.suite, job.module) == ("lib", "test_first.py"))
        self.assertEqual(gate.rerun_scope(first), gate.FailedTests(("FixtureTest.test_gate_fixture",)))
        self.assertEqual(timed_tests(first), ["FixtureTest.test_gate_fixture", "SecondTest.test_second"])
        self.assertEqual(timed_tests(rerun), ["FixtureTest.test_gate_fixture"])
        self.assertEqual((self.state / "second-test-runs").read_text(), "ran ")
        # A partial rerun does not measure the whole module.
        cpu = gate.read_measures(self.state / "runner/module_cpu_seconds.json")
        self.assertEqual(cpu["lib/test_first.py"], first.cpu_seconds)

    @gate_suites("lib", "hooks")
    def test_a_class_setup_failure_reruns_the_whole_module(self) -> None:
        module = self.checkout / "scripts/lib/test_first.py"
        self.write(module, module.read_text() + SETUP_FAILURE_TEST)
        with mock.patch.dict(os.environ, self.environment), redirect_stdout(io.StringIO()) as output:
            run = gate.run_suites(self.checkout)
        self.assertTrue(run.passed, output.getvalue())
        first, rerun = (job for job in run.executions if (job.suite, job.module) == ("lib", "test_first.py"))
        self.assertEqual(gate.rerun_scope(first), gate.WHOLE_MODULE)
        self.assertEqual(timed_tests(rerun), ["FixtureTest.test_gate_fixture", "SetupTest.test_after_setup"])
        cpu = gate.read_measures(self.state / "runner/module_cpu_seconds.json")
        self.assertEqual(cpu["lib/test_first.py"], rerun.cpu_seconds)

    def test_scope_skips_disabled_failed_probe_and_existing_builds_slice(self) -> None:
        for reason in ("disabled", "probe", "existing"):
            with self.subTest(reason=reason):
                self.environment["GATE_PASSED_DIR"] = str(self.state / ("passes-" + reason))
                self.environment["BUILDLOG_SCOPE"] = "0" if reason == "disabled" else "1"
                self.write(self.state / "scope-fails", "fail")
                (self.state / "tools.jsonl").unlink(missing_ok=True)
                output = io.StringIO()
                with mock.patch.dict(os.environ, self.environment), \
                        mock.patch.object(queue_place, "in_builds_slice", return_value=reason == "existing"), \
                        redirect_stdout(output):
                    run = gate.run_suites(self.checkout)
                self.assertTrue(run.passed, output.getvalue())
                scopes = [call for call in self.calls() if call["tool"] == "systemd-run"]
                self.assertEqual([call["args"][-1] for call in scopes], ["true"] if reason == "probe" else [])
                message = {"disabled": "BUILDLOG_SCOPE=0", "probe": "probe failed (exit 1)",
                           "existing": "gate already runs in builds.slice"}[reason]
                self.assertIn("Module scope skipped: " + message, output.getvalue())

    @gate_suites("hooks", "lib")
    def test_more_than_the_rerun_limit_keeps_all_first_failures(self) -> None:
        _ = write_config_fixture(Path(self.environment["CONF_DIR"]) / "gate.conf", "rerun.max_failed_modules=1\n")
        for suite in self.suites:
            self.write(self.state / ("red-" + suite), "red")
        self.record_module_peaks({f"{suite}/{path.name}": 48.0
                                  for suite, path in discover_test_modules(self.checkout)})
        output = io.StringIO()
        with (mock.patch.dict(os.environ, self.environment), redirect_stdout(output),
              self.sampling_module_memory({})):
            run = gate.run_suites(self.checkout, full=True, max_running_jobs=2)
        log = output.getvalue()
        self.assertFalse(run.passed, log)
        self.assertIn("2 modules failed; this is a real breakage, not load", log)
        self.assertIn("1 modules did not run", log)
        self.assertNotIn("rerun alone exit=", log)
        self.assertEqual(run.executions, run.jobs)
        self.assertEqual(run.module_outcomes(), {"hooks/test_first.py": ModuleOutcome.RED,
                                                "lib/test_first.py": ModuleOutcome.RED,
                                                "lib/test_second.py": ModuleOutcome.DID_NOT_RUN})
        for name in ("hooks/test_first.py", "lib/test_first.py"):
            self.assertIn(f"Red module: {name}", log)
        self.assertCountEqual([(job.name, job.returncode) for job in run.executions],
                              [("hooks/test_first.py", 1), ("lib/test_first.py", 1)])
        for job in run.executions:
            self.assertIn(f"fixture failure in {job.name}", job.output)

    def test_an_unusable_rerun_limit_stops_the_gate_before_any_module(self) -> None:
        _ = write_config_fixture(Path(self.environment["CONF_DIR"]) / "gate.conf",
                                 "rerun.max_failed_modules=-1\n")
        with (mock.patch.dict(os.environ, self.environment),
              mock.patch.object(gate, "start_gate_job") as start,
              self.assertRaisesRegex(GateRefused, r"rerun\.max_failed_modules='-1'")):
            _ = gate.run_suites(self.checkout)
        start.assert_not_called()

    def test_an_unusable_rerun_limit_stops_a_full_whole_machine_gate(self) -> None:
        _ = write_config_fixture(Path(self.environment["CONF_DIR"]) / "gate.conf",
                                 "rerun.max_failed_modules=-1\n")
        machine = gate.WholeMachine(rerun_failed_modules=False)
        with (mock.patch.dict(os.environ, self.environment),
              mock.patch.object(gate, "start_gate_job", side_effect=AssertionError("The gate started a module.")) as start,
              self.assertRaisesRegex(GateRefused, r"rerun\.max_failed_modules='-1'")):
            _ = gate.run_suites(self.checkout, full=True, machine=machine, selected=gate.ALL_MODULES)
        start.assert_not_called()

    def test_red_gate_restores_tracked_debris_before_rollback(self) -> None:
        self.write(self.state / "modify-tracked", "modify")
        result = self.run_gate()
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertEqual(self.git(self.checkout, "rev-parse", "HEAD"), self.base)
        self.assertEqual(self.git(self.checkout, "status", "--porcelain"), "")
        self.assertIn("merge undone", result.stderr)
        self.assert_not_pushed()

    def test_failed_rollback_names_merge_commit_and_blocking_files(self) -> None:
        with mock.patch.object(gate, "git", return_value=subprocess.CompletedProcess([], 1, " M unit.txt", "blocked")), mock.patch.object(
                gate, "checked_git", side_effect=["merge-commit", "unit.txt\0"]):
            with self.assertRaisesRegex(GateRefused, "merge NOT undone; merge commit merge-commit; blocking files: M unit.txt"):
                gate.rollback_merge(self.checkout, self.base)


if __name__ == "__main__":
    _ = unittest.main()
