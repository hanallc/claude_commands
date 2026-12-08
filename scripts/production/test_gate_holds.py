"""Hold and interruption contracts for merge-gate jobs."""

from __future__ import annotations

import unittest
import json
import contextlib
import io
import os
import fcntl
from pathlib import Path
import signal
import sys
import time
from types import SimpleNamespace
from typing import cast, final, override
from contextlib import redirect_stdout
from unittest import mock
from scripts.production import checkpoint_gate, gate, showrunners
from scripts.production.gate_modules import GateRefused
from scripts.lib.release_waiter import IntervalReleasePolling
from scripts.build_hold.test_hold_applies import TemporaryHoldTest
from scripts.lib.git_test_support import fixture_git_environment
from scripts.lint.memory_test_support import write_config_fixture
from scripts.production.gate_test_support import MergeGateFixture, gate_suites, suites_for_case, wait_for_file
from scripts.test_times import gate_record


@final
class MergeGateHoldTests(TemporaryHoldTest):
    def __init__(self, methodName: str = "runTest") -> None:
        super().__init__(methodName)
        self.gate = MergeGateFixture()
        self.environment: dict[str, str] = {}

    @classmethod
    @override
    def setUpClass(cls) -> None:
        MergeGateFixture.setUpClass()
        cls.addClassCleanup(MergeGateFixture.doClassCleanups)

    @override
    def setUp(self) -> None:
        super().setUp()
        environment = {**fixture_git_environment(self.root), "GIT_CONFIG_SYSTEM": os.devnull}
        _ = cast(object, self.enterContext(mock.patch.dict(os.environ, environment, clear=True)))
        hold_environment = {name: os.environ[name] for name in (
            "BUILD_HOLD_DIR", "BUILD_HOLD_RELEASE_DIR", "MAC_TEST_STATE_DIR",
            "NOTIFIER_SESSIONS_DIR", "CLAUDE_CODE_SESSION_ID",
            "UNIT_RUN_DIR", "UNIT_SESSION_DIR", "PLAN_DELEGATE_BOARD_DIR", "PLAN_DELEGATE_SESSION_DIR",
        )}
        self.addCleanup(self.gate.doCleanups)
        self.gate.setUp()
        self.gate.restore_fixture(suites_for_case(self))
        # Keep the hold helper's roots and owner, and the gate helper's tools and repos.
        targets = Path(self.gate.environment["CONF_DIR"]) / "build_targets.conf"
        _ = targets.write_bytes((self.root / "build_targets.conf").read_bytes())
        _ = write_config_fixture(targets, "lanes.natedev.origin=unlimited\nlanes.natedev.other=unlimited\n")
        # The fake process root also identifies the real process that owns this gate.
        process = Path(os.environ["VERIFY_PROC_ROOT"]) / str(os.getpid())
        process.mkdir(parents=True, exist_ok=True)
        _ = (process / "stat").write_bytes(Path(f"/proc/{os.getpid()}/stat").read_bytes())
        self.environment = {**self.gate.environment, **hold_environment}
        self.enterContext(mock.patch.dict(os.environ, self.environment))
        _ = self.enterContext(mock.patch.object(
            showrunners, "SHOWRUNNER_STATE_DIR", Path(self.environment["SHOWRUNNER_STATE_DIR"])))

    def record(self, event: str) -> None:
        with (self.gate.state / "modules.jsonl").open("a") as output:
            fcntl.flock(output, fcntl.LOCK_EX)
            _ = output.write(json.dumps({"suite": "", "module": "", "pid": os.getpid(),
                                         "event": event, "tmpdir": ""}) + "\n")

    @gate_suites("lib", "hooks")
    def test_each_mode_waits_before_tests_or_promotion(self) -> None:
        arguments = ["--repo", str(self.gate.checkout), "--merge-branch", "integration",
                     "--unit-branch", "unit-phase", "--checkpoint", self.gate.checkpoint,
                     "--previous-checkpoint", self.gate.base, "--unit", "fixture",
                     "--phase", "hold",
                     "--production", "quiet",
                          "--main-repo", str(self.gate.main), "--ssh", str(self.gate.bin / "ssh")]
        for mode in ([], ["--tests-only"], ["--promote-only"]):
            with self.subTest(mode=mode):
                os.environ["GATE_PASSED_DIR"] = str(self.gate.state / ("passes-" + "-".join(mode)))
                (self.gate.state / "modules.jsonl").unlink(missing_ok=True)
                (self.gate.state / "tools.jsonl").unlink(missing_ok=True)
                self.hold()
                before_merge = self.gate.git(self.gate.checkout, "rev-parse", "HEAD")
                before_main = self.gate.git(self.gate.main, "rev-parse", "HEAD")
                if mode == ["--promote-only"]:
                    tip = self.gate.git(self.gate.origin, "rev-parse", "refs/heads/integration")
                    _ = self.gate.save_ci_receipt(tip)

                def release(_seconds: float) -> None:
                    self.assertEqual(self.gate.module_events(), [])
                    self.assertEqual(self.gate.calls(), [])
                    self.assertEqual(self.gate.git(self.gate.checkout, "rev-parse", "HEAD"), before_merge)
                    self.assertEqual(self.gate.git(self.gate.main, "rev-parse", "HEAD"), before_main)
                    self.record("release")
                    (self.holders / "other").unlink()

                events = IntervalReleasePolling()
                output = io.StringIO()
                with mock.patch.object(gate, "local_release_waiter", return_value=events), \
                        mock.patch.object(events, "wait", side_effect=release), \
                        redirect_stdout(output):
                    code = gate.main([*arguments, *mode])
                self.assertEqual(code, 0, output.getvalue())
                self.assertEqual(output.getvalue().count("natedev is held by builder; waiting"), 1)
                self.assertEqual(output.getvalue().count("Gate hold: released after"), 1)
                recorded = self.gate.module_events()
                self.assertEqual(recorded[0]["event"], "release")
                if mode == ["--promote-only"]:
                    self.assertEqual(len(recorded), 1)
                    self.assertEqual(len([call for call in self.gate.calls() if call["tool"] == "ssh"]), 1)
                else:
                    self.assertEqual(len([event for event in recorded if event["event"] == "finish"]), self.gate.module_count)

    @gate_suites("lib", "hooks")
    def test_sole_holder_runs_all_modules_and_types_without_waiting(self) -> None:
        self.hold("caller", "builder")
        output = io.StringIO()
        with mock.patch.object(gate, "local_release_waiter",
                               side_effect=AssertionError("the sole holder must run")), redirect_stdout(output):
            run = gate.run_suites(self.gate.checkout, type_dirs=("scripts/production",))
        self.assertTrue(run.passed, output.getvalue())
        self.assertEqual(len(run.jobs), self.gate.module_count + 1)
        self.assertTrue((self.holders / "caller").exists())
        self.assertTrue((self.gate.state / "types-ran").exists())
        self.assertNotIn("Gate hold:", output.getvalue())
        self.assertNotIn("Gate hold wait:", output.getvalue())

    @gate_suites("lib", "hooks")
    def test_mid_gate_hold_stops_new_starts_and_excludes_wait_time(self) -> None:
        self.gate.write(self.gate.state / "concurrency-barrier", "held")
        start = gate.start_gate_job
        finish = gate.finish_gate_job
        started: list[gate.RunningGateJob] = []
        now = [0.0]
        clock = SimpleNamespace(monotonic=lambda: now[0], sleep=time.sleep, time=time.time)

        def start_module(suite: str, path: Path, argv: list[str], repo: Path,
                         environment: dict[str, str], log: Path) -> gate.RunningGateJob:
            self.assertFalse((self.holders / "other").exists(), self.gate.module_events())
            job = start(suite, path, argv, repo, environment, log)
            started.append(job)
            wait_for_file(self.gate.state / f"{job.process.pid}.started")
            if len(started) == 1:
                self.hold()
                self.record("hold")
            (self.gate.state / f"{job.process.pid}.released").touch()
            return job

        def finish_module(job: gate.RunningGateJob, status: int) -> gate.GateJobResult:
            result = finish(job, status)
            if job is started[0]:
                recorded = self.gate.module_events()
                self.assertEqual([event["event"] for event in recorded], ["start", "hold", "finish"])
                now[0] += 37.0
                self.record("release")
                (self.holders / "other").unlink()
            return result

        output = io.StringIO()
        with mock.patch.object(gate, "start_gate_job", side_effect=start_module), \
                mock.patch.object(gate, "finish_gate_job", side_effect=finish_module), \
                mock.patch.object(gate, "time", clock), redirect_stdout(output):
            run = gate.run_suites(self.gate.checkout, max_running_jobs=2)
        self.assertTrue(run.passed, output.getvalue())
        self.assertEqual(len(run.jobs), self.gate.module_count)
        self.assertEqual(len([event for event in self.gate.module_events() if event["event"] == "finish"]), self.gate.module_count)
        self.assertEqual(run.seconds, 0.0)
        self.assertIn("Gate hold wait: 37.00s (excluded from Gate tests)", output.getvalue())
        self.assertIn("Gate tests: 0.00s;", output.getvalue())

    def test_final_hold_read_error_undoes_the_merge_without_pushing(self) -> None:
        wait_until_free = gate.BuildHoldWait.wait_until_free
        reads = 0

        def fail_final_hold_read(hold: gate.BuildHoldWait) -> None:
            nonlocal reads
            reads += 1
            if reads == 3:
                self.assertNotEqual(self.gate.git(self.gate.checkout, "rev-parse", "HEAD"), self.gate.base)
                self.unreadable()
            wait_until_free(hold)

        output = io.StringIO()
        with mock.patch.object(gate.BuildHoldWait, "wait_until_free", fail_final_hold_read), \
                contextlib.redirect_stderr(output), redirect_stdout(output):
            code = gate.main([
                "--repo", str(self.gate.checkout), "--merge-branch", "integration",
                "--unit-branch", "unit-phase", "--checkpoint", self.gate.checkpoint,
                "--previous-checkpoint", self.gate.base, "--unit", "fixture", "--phase", "hold",
                "--production", "quiet",
            ])
        self.assertNotEqual(code, 0, output.getvalue())
        self.assertIn("natedev hold state cannot be read", output.getvalue())
        self.assertIn("merge undone, not pushed", output.getvalue())
        self.assertEqual(self.gate.git(self.gate.checkout, "rev-parse", "HEAD"), self.gate.base)
        self.gate.assert_not_pushed()
        self.assertFalse((self.gate.checkout / "unit.txt").exists())

    def test_signalled_module_and_types_jobs_resume_after_hold_release(self) -> None:
        _ = write_config_fixture(Path(self.environment["CONF_DIR"]) / "gate.conf",
                                 "rerun.max_failed_modules=0\n")
        for suite in ("hooks", "types"):
            with self.subTest(suite=suite):
                os.environ["GATE_PASSED_DIR"] = str(self.gate.state / ("passes-" + suite))
                (self.gate.state / "modules.jsonl").unlink(missing_ok=True)
                self.gate.write(self.gate.state / "signal-hooks", "once")
                if suite == "types":
                    self.gate.write(self.gate.bin / "basedpyright", "#!" + sys.executable + "\n"
                                    + "import os, pathlib, signal\n"
                                    + "marker = pathlib.Path(os.environ['GATE_TEST_STATE']) / 'signal-types'\n"
                                    + "if marker.exists():\n"
                                    + "    marker.unlink()\n"
                                    + "    os.kill(os.getpid(), signal.SIGTERM)\n"
                                    + "print('0 errors, 0 warnings, 0 notes')\n")
                    self.gate.write(self.gate.state / "signal-types", "once")
                    (self.gate.state / "signal-hooks").unlink()
                start = gate.start_gate_job
                starts: list[str] = []

                def start_job(name: str, path: Path, argv: list[str], repo: Path,
                              environment: dict[str, str], log: Path, *,
                              kind: gate.GateJobKind = gate.GateJobKind.TEST_MODULE) -> gate.RunningGateJob:
                    self.assertFalse((self.holders / "other").exists())
                    if not starts:
                        self.hold()
                        self.record("hold")
                    starts.append(name)
                    return start(name, path, argv, repo, environment, log, kind=kind)

                def release(_seconds: float) -> None:
                    self.assertEqual(starts, [suite])
                    self.record("release")
                    (self.holders / "other").unlink()

                events = IntervalReleasePolling()
                output = io.StringIO()
                with mock.patch.object(gate, "start_gate_job", side_effect=start_job), \
                        mock.patch.object(gate, "local_release_waiter", return_value=events), \
                        mock.patch.object(events, "wait", side_effect=release), redirect_stdout(output):
                    run = gate.run_suites(self.gate.checkout, max_running_jobs=1,
                                               type_dirs=("scripts/production",) if suite == "types" else ())
                self.assertTrue(run.passed, output.getvalue())
                self.assertEqual(starts[:2], [suite, suite])
                self.assertEqual(len(run.jobs), 2 if suite == "types" else 1)
                self.assertIn("stopped during a natedev hold; queued again", output.getvalue())
                self.assertNotIn("Rerun alone:", output.getvalue())
                events_recorded = [event["event"] for event in self.gate.module_events()]
                self.assertLess(events_recorded.index("hold"), events_recorded.index("release"))
                self.assertLess(events_recorded.index("release"), events_recorded.index("finish"))

    def test_a_signal_without_a_hold_keeps_the_module_red(self) -> None:
        self.gate.write(self.gate.state / "signal-hooks", "always")
        output = io.StringIO()
        with redirect_stdout(output):
            run = gate.run_suites(self.gate.checkout)
        self.assertFalse(run.passed, output.getvalue())
        self.assertEqual(len(run.jobs), 1)
        self.assertEqual(run.jobs[0].returncode, -signal.SIGTERM)
        self.assertEqual([event["event"] for event in self.gate.module_events()], ["start", "start"])
        self.assertNotIn("queued again", output.getvalue())

    @gate_suites("hooks", "lib")
    def test_hold_restart_precedes_a_confirmed_red_and_never_counts_as_red(self) -> None:
        _ = write_config_fixture(Path(self.environment["CONF_DIR"]) / "machines.conf",
                                 "aliases=fixture.linux mac\nfixture.linux.platform=linux\nfixture.linux.hosts=fixture-linux\n")
        self.gate.write(self.gate.state / "signal-hooks", "once")
        self.gate.write(self.gate.state / "red-lib", "red")
        start = gate.start_gate_job
        starts: list[str] = []

        def start_job(suite: str, path: Path, argv: list[str], repo: Path,
                      environment: dict[str, str], log: Path) -> gate.RunningGateJob:
            if not starts:
                self.hold()
            starts.append(f"{suite}/{path.name}")
            return start(suite, path, argv, repo, environment, log)

        def release(_seconds: float) -> None:
            (self.holders / "other").unlink()

        events = IntervalReleasePolling()
        output = io.StringIO()
        with (mock.patch.object(gate, "start_gate_job", side_effect=start_job),
              mock.patch.object(gate, "local_release_waiter", return_value=events),
              mock.patch.object(events, "wait", side_effect=release),
              mock.patch.object(gate_record, "write_gate_run") as record,
              redirect_stdout(output)):
            run = gate.run_suites(self.gate.checkout, full=True, max_running_jobs=1)
        log = output.getvalue()
        self.assertFalse(run.passed, log)
        self.assertEqual(starts, ["hooks/test_first.py"] * 2 + ["lib/test_first.py"] * 2)
        self.assertEqual([job.restart for job in run.executions], ["hold", "", "", ""])
        hold_line = "hooks/test_first.py: stopped during a fixture.linux hold; queued again"
        self.assertIn(hold_line, log)
        self.assertIn("Red module: lib/test_first.py\n1 modules did not run", log)
        self.assertNotIn("Red module: hooks", log)
        legacy_output = (f"--- hooks/test_first.py first run exit=1 ---\n{hold_line}\n"
                         "--- hooks/test_first.py rerun alone exit=1 ---\n")
        self.assertFalse(checkpoint_gate.confirmed_gate_red(legacy_output))
        record.assert_called_once()
        saved = cast(gate_record.GateRun, record.call_args.args[0])
        hooks = [module for module in saved["modules"] if module["suite"] == "hooks"]
        self.assertEqual([(module["attempt"], module["restart"]) for module in hooks], [(1, "hold"), (2, "")])
        self.assertEqual(hooks[0].get("stop_reason"), "fixture.linux hold")
        self.assertNotIn("test_second.py", [module["module"] for module in saved["modules"]])

    def test_unreadable_hold_state_refuses_before_any_job(self) -> None:
        self.unreadable()
        with self.assertRaisesRegex(GateRefused, "natedev hold state cannot be read"):
            _ = gate.run_suites(self.gate.checkout, type_dirs=("scripts/production",))
        self.assertEqual(self.gate.calls(), [])
        self.assertEqual(self.gate.module_events(), [])


if __name__ == "__main__":
    _ = unittest.main()
