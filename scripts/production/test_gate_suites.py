"""Test the gate suite runner."""
from __future__ import annotations

import unittest
import json
import contextlib
import io
import os
import signal
import resource
import time
import subprocess
import select
import sqlite3
import sys
from types import SimpleNamespace
from pathlib import Path
from typing import cast, final
from collections.abc import Generator
from unittest import mock

from scripts.herdr.missing_binary import MISSING_HERDR_BIN
from scripts.buildlog import index
from scripts.build_queue import admission_records
from scripts.production import gate
from scripts.build_queue.step_estimator import read_measures
from scripts.lint.memory_test_support import write_config_fixture
from scripts.copies import copies
from scripts.alerts import switch
from scripts.lib import build_folders, file_lock, limit_stops, process_group, scratch
from scripts.test_times import gate_record
from scripts.production.gate_modules import discover_test_modules, test_module_name
from scripts.production.gate_test_support import SUITE_MODULE, fixture_type_folders, gate_suites, install_test_runner
from scripts.production.merge_gate_suites_test_support import MergeGateSuitesFixture


@final
class MergeGateSuitesTests(MergeGateSuitesFixture):
    @gate_suites("hooks")
    def test_snapshot_keeps_runtime_links_and_drops_publication_state(self) -> None:
        source = self.fixture_snapshot / "publication-source"
        fixture_state = source / "config" / build_folders.FIXTURE_PUBLICATION_DIR
        fixture_state.mkdir(parents=True)
        self.write(fixture_state / "roots.json", "{}")
        snapshot = self.fixture_snapshot / "publication-proof"
        with (mock.patch.object(self, "fixture_root", source),
              mock.patch.object(self, "bin", source / "tools/bin")):
            self.install_tool_runtime()
            self.save_fixture_seed(snapshot)
        self.assertFalse((snapshot / fixture_state.relative_to(source)).exists())
        for folder in ("scripts", "config"):
            link = source / "tools" / folder
            saved = snapshot / link.relative_to(source)
            self.assertEqual(saved.readlink(), link.readlink())
            self.assertTrue(saved.is_dir())

    @gate_suites("hooks")
    def test_finished_local_job_wins_when_polling_crosses_the_deadline(self) -> None:
        # The queue admission wait comes before the time limit starts.
        cases = (("whole machine", gate.WholeMachine(), 0.0),
                 ("shared after a 300 s admission wait", gate.SHARED_MACHINE, 300.0))
        for name, machine, admission_wait in cases:
            with self.subTest(name):
                now = 0.0
                began = 0.0
                process = cast(subprocess.Popen[str], cast(object, SimpleNamespace(pid=987654321, returncode=None)))

                @contextlib.contextmanager
                def admitted_after_wait(*_arguments: object, **_options: object) -> Generator[None]:
                    nonlocal now, began
                    now += admission_wait
                    began = now
                    yield None

                def start(*arguments: object) -> gate.RunningGateJob:
                    nonlocal now
                    suite, path, log = cast(str, arguments[0]), cast(Path, arguments[1]), cast(Path, arguments[5])
                    now = began + 9.98
                    self.write(log, "OK\n")
                    return gate.RunningGateJob(suite, path, process, began, 0, log.open("r+"), log, path.name)

                def reap(*arguments: int) -> tuple[int, int, resource.struct_rusage]:
                    return (arguments[0] if now >= began + 9.99 else 0), 0, resource.getrusage(resource.RUSAGE_SELF)

                def advance(seconds: float) -> None:
                    nonlocal now
                    now += seconds

                with (mock.patch.dict(os.environ, self.environment),
                      mock.patch.object(time, "monotonic", side_effect=lambda: now),
                      mock.patch.object(time, "sleep", side_effect=advance),
                      mock.patch.object(gate, "gate_reservation", side_effect=admitted_after_wait),
                      mock.patch.object(gate, "start_gate_job", side_effect=start),
                      mock.patch.object(os, "wait4", side_effect=reap),
                      mock.patch.object(process_group, "send_process_group"),
                      mock.patch.object(limit_stops, "record") as stop,
                      contextlib.redirect_stdout(io.StringIO())):
                    run = gate.run_suites(self.checkout, machine=machine,
                                               time_limit=gate_record.GateTimeLimit(10))
                stop.assert_not_called()
                self.assertTrue(run.passed, run.time_limit_report)
                self.assertEqual(run.jobs[0].returncode, 0)
                self.assertEqual(run.jobs[0].killed_for, "")
                self.assertEqual(run.time_limit_report, "")
                self.assertLess(run.seconds, 20)

    @gate_suites("hooks")
    def test_final_rerun_cannot_pass_after_the_gate_deadline(self) -> None:
        now = 0.0
        attempts = 0
        commit = self.git(self.checkout, "rev-parse", "--short=12", "HEAD")

        def start(*arguments: object) -> gate.RunningGateJob:
            nonlocal now, attempts
            attempts += 1
            if attempts == 2:
                now = 9.98
            suite, path, log = cast(str, arguments[0]), cast(Path, arguments[1]), cast(Path, arguments[5])
            process = cast(subprocess.Popen[str], cast(object, SimpleNamespace(pid=987654321, returncode=None)))
            self.write(log, "fixture attempt output\n")
            return gate.RunningGateJob(suite, path, process, now, 0, log.open("r+"), log, path.name)

        def reap(pid: int, _options: int) -> tuple[int, int, resource.struct_rusage]:
            ready = attempts == 1 or now >= 10.01
            status = 1 << 8 if attempts == 1 else 0
            return pid if ready else 0, status, resource.getrusage(resource.RUSAGE_SELF)

        def advance(seconds: float) -> None:
            nonlocal now
            now += seconds

        config = Path(self.environment["CONF_DIR"]) / "gate.conf"
        for source in ("history", "guest"):
            with self.subTest(source=source), mock.patch.dict(os.environ, self.environment):
                now = 0.0
                attempts = 0
                time_limit = gate_record.GateTimeLimit(10)
                if source == "history":
                    _ = write_config_fixture(config, "gate_time_limit_factor=100")
                    with contextlib.closing(sqlite3.connect(":memory:")) as connection:
                        index.create_schema(connection)
                        connection.execute("""INSERT INTO gate_runs
                            (id, started_at, step, vcpus, max_jobs, status, aborted, selection, wall_s, modules_run)
                            VALUES ('gate', '2026-01-01', 'gate', 8, 8, 0, 0, 'full', 0.1, 1)""").close()
                        time_limit = gate_record.history_time_limit(connection, 8, (), 8, False)
                    _ = write_config_fixture(config, "gate_time_limit_factor=200")

                with (mock.patch.object(time, "monotonic", side_effect=lambda: now),
                      mock.patch.object(time, "sleep", side_effect=advance),
                      mock.patch.object(gate, "start_gate_job", side_effect=start),
                      mock.patch.object(os, "wait4", side_effect=reap),
                      mock.patch.object(process_group, "send_process_group"),
                      mock.patch.object(limit_stops, "record") as stop,
                      contextlib.redirect_stdout(io.StringIO()) as output):
                    run = gate.run_suites(self.checkout, machine=gate.WholeMachine(rerun_failed_modules=True),
                                          time_limit=time_limit)

                if source == "history":
                    stop.assert_called_once_with(limit_stops.ConfigLimit("gate", "gate_time_limit_factor"), 100.0, f"gate {commit}")
                else:
                    stop.assert_not_called()
                self.assertEqual(attempts, 2)
                self.assertFalse(run.passed, output.getvalue())
                self.assertIn("limit 10 s; elapsed 10.030 s; running modules: hooks/test_first.py", run.time_limit_report)
                self.assertEqual(len(run.executions), 2)
                first, rerun = run.executions
                self.assertEqual(first.returncode, 1)
                self.assertNotEqual(rerun.returncode, 0)
                self.assertTrue(rerun.killed_for.startswith("time limit:"))
                self.assertEqual(run.jobs, (rerun,))
                self.assertNotIn("passed on rerun alone", output.getvalue())

    def test_memory_stop_uses_the_console_owner_when_the_duty_is_missing(self) -> None:
        from scripts.production import staff

        identity = staff.StaffId("gate-fallback")
        owner = staff.StaffRow(identity, "producer", "fallback", staff.StaffRoot(), current_session=identity)
        configuration = Path(self.environment["CONF_DIR"])
        _ = write_config_fixture(configuration / "console.conf", f"owner.default={identity}\n")
        job = gate.RunningGateJob("hooks", Path("test_busy.py"), mock.Mock(), 0, 0, io.StringIO(),
                                  self.root / "gate.log", "test_busy.py", peak_memory_mib=5120)
        with (mock.patch.dict(os.environ, self.environment),
              mock.patch.object(staff, "snapshot", return_value=staff.StaffSnapshot((owner,))),
              mock.patch.object(gate, "checked_git", side_effect=["test", "abc123"]),
              mock.patch.object(subprocess, "run", return_value=
                                subprocess.CompletedProcess([], 0, "SENT: fixture owner", "")) as delivery,
              contextlib.redirect_stdout(io.StringIO())):
            os.environ[file_lock.HELD_FDS_ENV] = "999999:/dev/null"
            gate.tell_memory_stop(self.checkout, job, 4, gate.SuiteMode.GATE, False)
            self.assertEqual(os.environ[file_lock.HELD_FDS_ENV], "999999:/dev/null")
        delivery.assert_called_once()
        self.assertNotIn(file_lock.HELD_FDS_ENV, cast(dict[str, str], delivery.call_args.kwargs["env"]))
        arguments = cast(list[str], delivery.call_args.args[0])
        missing = "No staff row holds gate-alerts; run agents duty move gate-alerts --to STAFF.\n"
        self.assertEqual(arguments[2:4], ["--to", f"staff:{identity}"])
        self.assertTrue(arguments[-1].startswith(missing + "gate gate test checkpoint abc123."))

    def test_merge_gate_time_limit_notice_uses_the_host_herdr(self) -> None:
        run = gate.GateRun((), 11, 0, time_limit_report="time limit: limit 10 s; elapsed 11 s")
        environment = {"HERDR_BIN": MISSING_HERDR_BIN, "CONF_DIR": self.environment["CONF_DIR"]}
        with (mock.patch.dict(os.environ, environment, clear=True),
              mock.patch.object(switch, "allowed", return_value=True),
              mock.patch.object(gate, "gate_output_path", return_value="gate.log"),
              mock.patch.object(subprocess, "run", return_value=
                                subprocess.CompletedProcess([], 0, "KEPT: fixture", "")) as delivery,
              contextlib.redirect_stdout(io.StringIO())):
            gate.tell_time_limit("session:owner", self.checkout, run)
            self.assertEqual(os.environ["HERDR_BIN"], MISSING_HERDR_BIN)
        delivery.assert_called_once()
        self.assertEqual(delivery.call_args.args[0][2:6], ["--to", "session:owner", "--from", "gate"])
        self.assertNotIn("HERDR_BIN", cast(dict[str, str], delivery.call_args.kwargs["env"]))

    def test_affected_gate_can_send_a_time_limit_notice(self) -> None:
        from scripts.lib.python_startup.sitecustomize import startup_environment

        sender = self.root / "sender.py"
        self.write(sender, """import json, os, sys
from pathlib import Path
inbox = Path(os.environ["XDG_STATE_HOME"])
with (inbox / sys.argv[2]).open("a") as notices:
    notices.write(sys.stdin.read())
keys = ("HERDR_BIN", "DEVTOOLS_TEST_RUN_FOLDER")
(inbox / "environment").write_text(json.dumps({key: os.environ[key] for key in keys if key in os.environ}))
""")
        command = """import os, sys
from contextlib import nullcontext
from pathlib import Path
from unittest.mock import patch
from scripts.lib import build_folders, testing_folders
from scripts.message import session_send
from scripts.production import gate
if sys.argv[2] == "test":
    os.environ["DEVTOOLS_TEST_RUN_FOLDER"] = os.environ["HOME"]
session_send.SEND_SCRIPT = Path(sys.argv[1])
parent = testing_folders.PreparedTestRunsParent(Path(os.environ["HOME"]))
with (patch.object(gate.switch, "allowed", return_value=True),
      patch.object(gate, "gate_output_path", return_value="output"),
      patch.object(build_folders, "temporary_build_folder", return_value=nullcontext(parent / "run")),
      gate._affected_gate_folder(parent)):
    for report in ("first limit exceeded", "second limit exceeded"):
        gate.tell_time_limit("owner", Path.cwd(), gate.GateRun((), 11, 0, time_limit_report=report))
"""
        for caller in ("test", "live"):
            with self.subTest(caller=caller):
                inbox = self.root / caller
                inbox.mkdir()
                environment = startup_environment({"HOME": str(self.root), "XDG_STATE_HOME": str(inbox),
                                                   "DEVTOOLS_TEST_MESSAGE_ROOT": str(inbox)}, inherit=False)
                result = subprocess.run([sys.executable, "-c", command, str(sender), caller], env=environment,
                                        text=True, capture_output=True)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertIn("Gate time limit notice:", result.stdout)
                self.assertIn("limit exceeded", (inbox / "owner").read_text())
                notices = (inbox / "owner").read_text()
                self.assertLess(notices.index("first limit exceeded"), notices.index("second limit exceeded"))
                sent = cast(dict[str, str], json.loads((inbox / "environment").read_text()))
                if caller == "test":
                    self.assertEqual(sent["HERDR_BIN"], MISSING_HERDR_BIN)
                    self.assertEqual(sent[build_folders.TEST_RUN_FOLDER_ENV], str(self.root))
                else:
                    self.assertNotIn("HERDR_BIN", sent)
                    self.assertNotIn(build_folders.TEST_RUN_FOLDER_ENV, sent)

    def test_gate_notices_preserve_test_isolation_and_configured_binaries(self) -> None:
        for marker in (build_folders.GATE_MODULE_TEMP_DIR, build_folders.TEST_RUN_FOLDER_ENV,
                       build_folders.GATE_MODULE_FOLDER_ENV):
            with self.subTest(marker=marker), mock.patch.dict(os.environ, {marker: str(self.root)}, clear=True):
                self.assertEqual(gate.notice_environment()["HERDR_BIN"], MISSING_HERDR_BIN)
                os.environ["HERDR_BIN"] = MISSING_HERDR_BIN
                self.assertEqual(gate.notice_environment()["HERDR_BIN"], MISSING_HERDR_BIN)
        with mock.patch.dict(os.environ, {"HERDR_BIN": "/fixture/herdr"}, clear=True):
            self.assertEqual(gate.notice_environment()["HERDR_BIN"], "/fixture/herdr")

    def test_time_limit_notice_resolves_staff_ids_and_unit_names(self) -> None:
        from scripts.message import roster, send
        from scripts.production import staff
        from scripts.production.staff_test_support import fixture_member, isolated_staff_file

        report = "time limit: limit 10 s; elapsed 11 s; running modules: hooks/test_busy.py"
        run = gate.GateRun((), 11, 0, time_limit_report=report)
        received: list[tuple[str, str]] = []

        with (mock.patch.dict(os.environ, self.environment),
              mock.patch.object(gate, "gate_output_path", return_value="the gate output"),
              isolated_staff_file(Path(self.environment["STAFF_FILE"]), self.environment)):
            parent = fixture_member("showrunner", name="fixture-production")
            owner = fixture_member("unit", name="fixture-unit", parent=parent.id)
            for position, reference in enumerate((str(owner.id), owner.name)):
                with self.subTest(owner=reference), mock.patch.object(subprocess, "run", return_value=
                        subprocess.CompletedProcess([], 0, "SENT: fixture owner", "")) as delivery, \
                        contextlib.redirect_stdout(io.StringIO()):
                    gate.tell_time_limit(reference, self.checkout, run)
                    for call in delivery.call_args_list:
                        arguments = send.parse(cast(list[str], call.args[0])[2:])
                        route = send.resolve_recipient(arguments.to, send.LocalOnly(), roster.Roster([], []),
                                                       membership=staff.snapshot(), records=[])
                        self.assertIsInstance(route, send.QueuedStaffRecipient)
                        if not isinstance(route, send.QueuedStaffRecipient):
                            self.fail("The private owner must resolve through its staff row")
                        received.append((route.address, cast(str, call.kwargs["input"])))
                    self.assertEqual(received[position:position + 1], [(f"session:{owner.current_session}",
                                     "time limit: limit 10 s; elapsed 11 s\nFull report: the gate output")])
        self.assertEqual(len(received), 2)

    def test_time_limit_notice_uses_caller_when_copy_has_no_owner(self) -> None:
        from scripts.message import session_send
        from scripts.production.staff_test_support import fixture_runtime_id

        caller = fixture_runtime_id("gate time limit caller")
        report = "time limit: limit 10 s; elapsed 11 s; running modules: hooks/test_busy.py"
        run = gate.GateRun((), 11, 0, time_limit_report=report)
        args = gate.GateArguments(repo=str(self.checkout), tests_only=True)
        environment = {**self.environment, "CODEX_THREAD_ID": caller, "CLAUDE_SESSION_NAME": "fixture-caller"}

        with (mock.patch.dict(os.environ, environment),
              mock.patch.object(copies, "recorded_owner", return_value=""),
              mock.patch.object(copies, "fallback_owner", return_value="verify"),
              mock.patch.object(admission_records, "request_owner", wraps=admission_records.request_owner) as request,
              mock.patch.object(scratch, "copy_lock", return_value=contextlib.nullcontext()),
              mock.patch.object(gate, "gate_recovery", return_value=contextlib.nullcontext()),
              mock.patch.object(gate, "run_gate_suites", return_value=run),
              mock.patch.object(gate, "gate_output_path", return_value="the gate output"),
              mock.patch.object(subprocess, "run", return_value=
                                subprocess.CompletedProcess([], 0, "SENT: fixture caller", "")) as delivery,
              contextlib.redirect_stdout(io.StringIO())):
            self.assertEqual(gate.run_tests_only(args, gate.SuiteMode.GATE, "natedev"), 1)

        request.assert_called_once_with("")
        delivery.assert_called_once()
        self.assertEqual(delivery.call_args.args, (session_send.send_argv(
            "--to", f"codex:{caller}", "--from", "gate", "--key", f"gate-time-limit:{self.checkout}", urgent=False),))
        self.assertEqual(delivery.call_args.kwargs["input"], "time limit: limit 10 s; elapsed 11 s\nFull report: the gate output")

    def test_cpu_token_wait_returns_to_the_runner_at_its_deadline(self) -> None:
        reader, writer = os.pipe()
        self.addCleanup(os.close, reader)
        self.addCleanup(os.close, writer)
        pool = gate.SharedCPUPool(reader, reader, deadline=12)
        now = 10.0
        waits: list[float | None] = []
        def wait(*arguments: object) -> tuple[list[int], list[int], list[int]]:
            nonlocal now
            waits.append(cast(float, arguments[3]))
            now = 13.0
            return [], [], []
        with mock.patch.object(time, "monotonic", side_effect=lambda: now), \
                mock.patch.object(select, "select", side_effect=wait), contextlib.redirect_stdout(io.StringIO()):
            with self.assertRaisesRegex(TimeoutError, "gate time limit"):
                _ = pool.acquire()
        self.assertEqual(waits, [2.0])
        self.assertEqual(pool.owned, [])

    def test_deadline_stops_groups_and_keeps_names_and_tracebacks(self) -> None:
        output = io.StringIO()
        log = self.root / "timed-module.log"
        self.write(log, "partial module output")
        process = cast(subprocess.Popen[str], cast(object, SimpleNamespace(pid=987654321, returncode=None)))
        job = gate.RunningGateJob("hooks", Path("test_busy.py"), process, 10, 10, output, log, "test_busy.py")
        failed = gate.GateJobResult("message", "test_red.py", 1, 1,
                                         "Traceback (most recent call last):\nAssertionError: fixture failure")
        signals: list[tuple[int, int]] = []
        def send(pid: int, signum: int) -> None:
            signals.append((pid, signum))
        with mock.patch.object(time, "monotonic", return_value=11), \
                mock.patch.object(process_group, "send_process_group", side_effect=send):
            self.assertEqual(gate.stop_at_time_limit([job], [failed], 10, 12), "")
        self.assertEqual(signals, [])
        with mock.patch.object(time, "monotonic", return_value=13), \
                mock.patch.object(process_group, "send_process_group", side_effect=send), \
                mock.patch.object(os, "wait4", return_value=(process.pid, signal.SIGTERM, resource.getrusage(resource.RUSAGE_SELF))), \
                contextlib.redirect_stdout(io.StringIO()):
            report = gate.stop_at_time_limit([job], [failed], 10, 12)
        self.assertEqual(signals, [(process.pid, signal.SIGTERM), (process.pid, signal.SIGKILL), (process.pid, 0)])
        self.assertIn("limit 2 s; elapsed 3.000 s; running modules: hooks/test_busy.py", report)
        self.assertIn("message/test_red.py", report)
        self.assertIn("  Traceback (most recent call last):\n  AssertionError: fixture failure", report)
        self.assertIn("--- hooks/test_busy.py stopped ---\n  partial module output", report)
        self.assertEqual(job.killed_for, report.split("\n", 1)[0])
        run = gate.GateRun((failed,), 3, 0, time_limit_report=report)
        self.assertFalse(run.passed)
        from scripts.message import session_send
        with mock.patch.object(subprocess, "run", return_value=subprocess.CompletedProcess([], 0, "SENT: fixture", "")) as tell, \
                mock.patch.object(gate, "gate_output_path", return_value="/fixture/gate.log"):
            gate.tell_time_limit("fixture", self.checkout, run)
        self.assertEqual(tell.call_args.args, (session_send.send_argv(
            "--to", "fixture", "--from", "gate", "--key", f"gate-time-limit:{self.checkout}", urgent=False),))
        self.assertEqual(tell.call_args.kwargs["input"], "\n".join((
            "time limit: limit 2 s; elapsed 3.000 s", "Failed: 1 modules: message/test_red.py",
            "Full report: /fixture/gate.log")))

    def test_time_limit_notice_with_600_modules_names_ten_of_each_and_fits_one_message(self) -> None:
        report = "time limit: limit 3081 s; elapsed 3081.314 s; running modules: hooks/test_busy0.py\n" + "x" * 200_000
        stopped = [gate.GateJobResult("hooks", f"test_busy{index}.py", -15, 3081, "partial", killed_for=report)
                   for index in range(11)]
        waiting = [gate.GateJobResult("message", f"test_wait{index:03}.py", 124, 0,
                                      "did not start before the time limit", killed_for=report) for index in range(600)]
        failed = [gate.GateJobResult("copies", "test_red.py", 1, 4, "Traceback: fixture failure")]
        run = gate.GateRun((*stopped, *waiting, *failed), 3081, 0, time_limit_report=report)

        notice = gate.time_limit_notice(run, "/fixture/gate.log")

        lines = notice.split("\n")
        self.assertEqual(lines[0], "time limit: limit 3081 s; elapsed 3081.314 s")
        self.assertEqual(lines[1], "Stopped at the limit: 11 modules: "
                         + ", ".join(f"hooks/test_busy{index}.py" for index in range(10)) + " and 1 more")
        self.assertEqual(lines[2], "Did not start: 600 modules: "
                         + ", ".join(f"message/test_wait{index:03}.py" for index in range(10)) + " and 590 more")
        self.assertEqual(lines[3], "Failed: 1 modules: copies/test_red.py")
        self.assertEqual(lines[4], "Full report: /fixture/gate.log")
        self.assertLess(len(notice), 4096)
        from scripts.message import session_send
        sender = self.root / "sender.py"
        self.write(sender, f"""
import sys
from pathlib import Path

sys.path.insert(0, {str(Path(file_lock.__file__).resolve().parents[2])!r})
from scripts.lib import file_lock

with file_lock.exclusive(Path(__file__).with_suffix(".lock")):
    Path(__file__).with_suffix(".txt").write_text(sys.stdin.read())
    print("SENT: fixture")
""")
        with (mock.patch.dict(os.environ, {file_lock.HELD_FDS_ENV: "999999:/dev/null"}),
              mock.patch.object(session_send, "SEND_SCRIPT", sender),
              mock.patch.object(subprocess, "run", wraps=subprocess.run) as tell,
              mock.patch.object(gate, "gate_output_path", return_value="/fixture/gate.log"),
              contextlib.redirect_stdout(io.StringIO()) as printed):
            parent = os.environ.copy()
            gate.tell_time_limit("fixture", self.checkout, run)
            self.assertEqual(os.environ.copy(), parent)
        tell.assert_called_once()
        self.assertNotIn(file_lock.HELD_FDS_ENV, cast(dict[str, str], tell.call_args.kwargs["env"]))
        self.assertEqual(printed.getvalue().strip(), "Gate time limit notice: SENT: fixture")
        self.assertEqual(sender.with_suffix(".txt").read_text(), notice)
        self.assertTrue(all(len(argument) < 4096 for argument in cast(list[str], tell.call_args.args[0])))

    def test_modules_run_the_checkout_runner_and_import_from_the_checkout(self) -> None:
        runner = install_test_runner(self.checkout)
        marker = self.state / "checkout-runner"
        # The runner's last main block runs after its imports, so the marker can use Path.
        head, entry, tail = runner.read_text().rpartition('if __name__ == "__main__":')
        self.write(runner, head + f'Path({str(marker)!r}).write_text(str(Path(__file__).resolve()))\n\n' + entry + tail)
        self.write(self.checkout / "checkout_identity.py", 'VALUE = "tested checkout"\n')
        self.write(self.checkout / "scripts/hooks/test_first.py", SUITE_MODULE + '''
    def test_imports_use_the_checkout(self):
        import checkout_identity
        self.assertEqual(checkout_identity.VALUE, "tested checkout")
''')
        result = self.run_gate("--tests-only", "--full")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(marker.read_text(), str(runner))
        self.assert_all_modules_started()

    def test_a_missing_checkout_runner_is_refused_before_any_job_starts(self) -> None:
        runner = self.checkout / "scripts/test_times/module_run.py"
        runner.unlink(missing_ok=True)
        result = self.run_gate("--tests-only", "--full")
        self.assertNotEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(result.stderr.strip(), f"REFUSED: test runner not found: {runner}")
        self.assertEqual(self.calls(), [])
        self.assertEqual(self.module_events(), [])

    def test_recovery_suites_include_their_real_regression_modules(self) -> None:
        repo = Path(__file__).resolve().parents[2]
        found = {(suite, test_module_name(repo, suite, path))
                 for suite, path in discover_test_modules(repo)}
        self.assertTrue({
            ("release", "test_release.py"), ("claude_to_codex", "test_sync.py"),
            ("new_rust_project", "test_rust_generate.py"), ("validate_and_push", "test_rerun.py"),
            ("exclude", "test_exclude.py"), ("prioritize", "tests/test_renumber.py"),
            ("prioritize", "tests/test_run_watcher.py"),
        }.issubset(found), found)

    def test_discovery_keeps_path_order_and_skips_cache_folders(self) -> None:
        repo = self.checkout / "discovery"
        for name in ("z/test_last.py", "a/test_last.py", "a/nested/test_first.py",
                     "a/__pycache__/test_hidden.py", "__pycache__/test_hidden.py"):
            self.write(repo / "scripts" / name, "# A fixture module.\n")
        found = discover_test_modules(repo)
        self.assertEqual(found, [
            ("a", repo / "scripts/a/nested/test_first.py"),
            ("a", repo / "scripts/a/test_last.py"),
            ("z", repo / "scripts/z/test_last.py"),
        ])
        self.assertEqual([test_module_name(repo, suite, path) for suite, path in found],
                         ["nested/test_first.py", "test_last.py", "test_last.py"])

    @gate_suites("prioritize")
    def test_a_nested_suite_module_runs_and_retries_at_its_discovered_path(self) -> None:
        flat = self.checkout / "scripts/prioritize/test_first.py"
        nested = flat.parent / "tests/test_first.py"
        # The shared job fixture finds its suite from the checkout path.
        self.write(nested, SUITE_MODULE)
        flat.unlink()
        self.write(self.state / "signal-prioritize", "once")
        result = self.run_gate("--tests-only")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("Rerun alone: prioritize/tests/test_first.py passed", result.stdout)
        self.assertEqual(len([row for row in self.module_events() if row["event"] == "start"]), 2)

    @gate_suites("types")
    def test_a_suite_named_types_runs_tests_and_reports_them_apart_from_the_type_check(self) -> None:
        module = self.checkout / "scripts/types/test_first.py"
        _ = module.rename(module.with_name("test_x.py"))
        self.write(self.state / "signal-types", "once")
        with mock.patch.dict(os.environ, self.environment), contextlib.redirect_stdout(io.StringIO()) as output:
            run = gate.run_suites(self.checkout, type_dirs=("scripts",), full=True)
        report = output.getvalue()
        self.assertTrue(run.passed, report)
        self.assertCountEqual([(job.kind, job.suite, job.module, job.returncode) for job in run.jobs], [
            (gate.GateJobKind.TEST_MODULE, "types", "test_x.py", 0),
            (gate.GateJobKind.TYPE_CHECK, "types", "basedpyright", 0),
        ])
        self.assertEqual([(row["suite"], row["module"], row["event"]) for row in self.module_events()], [
            ("types", "test_x.py", "start"), ("types", "test_x.py", "start"), ("types", "test_x.py", "finish"),
        ])
        self.assertIn("Rerun alone: types/test_x.py passed", report)
        self.assertRegex(report, r"(?m)^types: OK \d+\.\d+s$")
        self.assertIn("basedpyright: OK", report)
        self.assertCountEqual([call["args"][-1] for call in self.calls() if call["tool"] == "basedpyright"],
                              fixture_type_folders(self.suites))
        self.assertIn("types/test_x.py", read_measures(self.state / "runner/module_seconds.json"))

    def test_a_test_file_directly_under_scripts_is_refused_before_jobs_start(self) -> None:
        self.write(self.checkout / "scripts/test_x.py", SUITE_MODULE)
        result = self.run_gate("--tests-only")
        self.assertNotEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("test module must be in a suite folder under scripts/: test_x.py", result.stderr)
        self.assertEqual(self.module_events(), [])
        self.assertFalse(any(call["tool"] == "basedpyright" for call in self.calls()))

    @gate_suites("hooks", "notify")
    def test_folder_with_its_last_module_deleted_is_not_a_suite(self) -> None:
        (self.checkout / "scripts" / "notify" / "test_first.py").unlink()
        result = self.run_gate("--tests-only")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        starts = [(row["suite"], row["module"]) for row in self.module_events() if row["event"] == "start"]
        self.assertEqual(starts, [("hooks", "test_first.py")])
        self.assertRegex(result.stdout, r"(?m)^hooks: OK \d+\.\d+s$")
        self.assertNotRegex(result.stdout, r"(?m)^notify:")

    def test_modules_use_only_the_checked_tree_pythonpath(self) -> None:
        caller_path = self.root / "caller-pythonpath"
        caller_path.mkdir()
        self.environment.update({"PYTHONPATH": str(caller_path), "GATE_TEST_PYTHONPATH": str(caller_path),
                                 "GATE_TEST_ISOLATION": "1"})
        result = self.run_gate("--tests-only")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

    @gate_suites("hooks", "message")
    def test_caller_modules_fail_and_plain_python_children_import_the_checked_tree(self) -> None:
        caller_path = self.root / "caller-pythonpath"
        self.write(caller_path / "caller_only.py", 'VALUE = "caller"\n')
        self.environment["PYTHONPATH"] = str(caller_path)
        del self.environment["GATE_PYTHON"]
        self.write(self.checkout / "scripts/hooks/test_first.py", "import caller_only\n")
        identity = self.checkout / "scripts/message/checkout_identity.py"
        self.write(identity, 'VALUE = "checked tree"\n')
        marker = self.state / "plain-python-import"
        self.write(self.checkout / "scripts/message/test_first.py", f'''import subprocess
import select
import sys
import signal
import resource
import time
from types import SimpleNamespace
import unittest
from pathlib import Path

class ChildImports(unittest.TestCase):
    def test_child_imports_the_checked_tree(self):
        result = subprocess.run(
            [sys.executable, "-c", "from scripts.message import checkout_identity; print(checkout_identity.__file__)"],
            capture_output=True, text=True, check=False)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout.strip(), {str(identity)!r})
        Path({str(marker)!r}).write_text(result.stdout.strip())
''')
        result = self.run_gate("--tests-only", "--full", own_process=True)
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertIn("No module named 'caller_only'", result.stdout)
        self.assertIn("hooks: RED", result.stdout)
        self.assertIn("message: OK", result.stdout)
        self.assertEqual(marker.read_text(), str(identity))

    @gate_suites("lib")
    def test_modules_use_private_build_logs_and_remove_them(self) -> None:
        caller_log = self.root / "caller-buildlog"
        self.write(caller_log / "keep", "caller log")
        self.environment["BUILDLOG_DIR"] = str(caller_log)
        result = self.run_gate("--tests-only")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        rows = [cast(dict[str, str], json.loads(line))
                for line in (self.state / "buildlogs.jsonl").read_text().splitlines()]
        self.assertEqual(len(rows), self.module_count)
        self.assertEqual(len({row["buildlog"] for row in rows}), self.module_count)
        for row in rows:
            self.assertTrue(Path(row["buildlog"]).is_relative_to(row["tmpdir"]))
            self.assertFalse(Path(row["tmpdir"]).exists())
        gate_records = [cast(dict[str, object], json.loads(line))
                        for path in caller_log.rglob("*")
                        if path.is_file() and path != caller_log / "keep"
                        and gate_record.READ_SETS_FOLDER not in path.relative_to(caller_log).parts
                        for line in path.read_text().splitlines()]
        self.assertEqual([record.get("kind") for record in gate_records], ["gate_folder_start", "gate_run"])
        # Each read set that the gate run row names is readable from its host folder.
        host_folder = caller_log / str(gate_records[1]["host"])
        for module in cast(list[dict[str, object]], gate_records[1]["modules"]):
            for field, set_field in gate_record.READ_SET_FIELDS:
                if set_field in module:
                    self.assertIsNotNone(gate_record.kept_read_set_text(host_folder, field, module[set_field]))
        self.assertEqual((caller_log / "keep").read_text(), "caller log")
        self.assertEqual(list((caller_log / "admission").glob("*.reservation")), [])
        self.assertEqual(list((caller_log / "admission").glob("*.waiting")), [])

    def test_tests_only_reuses_results_without_running_a_red_type_check(self) -> None:
        first = self.run_gate("--tests-only")
        self.assertEqual(first.returncode, 0, first.stdout + first.stderr)
        records = self.pass_records()
        self.clear_gate_events()
        self.write(self.state / "types-red", "red")

        result = self.run_gate("--tests-only")

        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("tests reused from", result.stdout)
        self.assertFalse(any(call["tool"] == "basedpyright" for call in self.calls()))
        self.assertEqual(self.module_events(), [])
        self.assertEqual(self.pass_records(), records)
        self.assertEqual(self.git(self.checkout, "rev-parse", "HEAD"), self.base)
        self.assert_not_pushed()

    def test_explicit_fetch_updates_refs_without_matching_remote_configuration(self) -> None:
        _ = self.git(self.checkout, "config", "--unset-all", "remote.origin.fetch")
        _ = self.git(self.checkout, "update-ref", "refs/remotes/origin/unit-phase", self.base)
        result = self.run_gate("--promote")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(self.git(self.checkout, "rev-parse", "origin/unit-phase"), self.checkpoint)

    @gate_suites("lib", "direct")
    def test_recorded_durations_start_unknown_then_slowest_modules(self) -> None:
        timings = {f"{suite}/test_first.py": 1.0 for suite in self.suites}
        timings["direct/test_first.py"] = 100.0
        self.write(self.state / "runner" / "module_seconds.json", json.dumps(timings))
        scripts = self.checkout / "scripts"
        modules = [*((suite, scripts / suite / "test_first.py") for suite in self.suites),
                   ("lib", scripts / "lib" / "test_second.py")]
        ordered = gate.module_order(modules, timings, self.checkout)
        self.assertEqual([(suite, path.name) for suite, path in ordered[:2]],
                         [("lib", "test_second.py"), ("direct", "test_first.py")])
        result = self.run_gate("--tests-only")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        updated = cast(object, json.loads((self.state / "runner" / "module_seconds.json").read_text()))
        self.assertIsInstance(updated, dict)
        assert isinstance(updated, dict)
        self.assertEqual(len(cast(dict[str, object], updated)), self.module_count)

    @gate_suites("lib", "hooks")
    def test_the_report_names_a_module_slower_than_its_record(self) -> None:
        runner = self.state / "runner"
        runner.mkdir()
        self.write(runner / "module_history.json", json.dumps({
            "lib/test_second.py": [0.0, 0.0, 1000.0], "hooks/test_first.py": [1000.0] * 5}))
        with mock.patch.object(gate, "SLOW_MODULE_FLOOR_S", 0.0), \
                mock.patch.dict(os.environ, self.environment), \
                contextlib.redirect_stdout(io.StringIO()) as output:
            run = gate.run_suites(self.checkout)
        self.assertTrue(run.passed, output.getvalue())
        self.assertRegex(output.getvalue(), r"(?m)^Slow module: lib/test_second\.py \d+ s, median of the last 3 runs 0 s \(3x or more\)$")
        history = cast(dict[str, list[float]], json.loads((runner / "module_history.json").read_text()))
        self.assertEqual(history["lib/test_second.py"][:3], [0.0, 0.0, 1000.0])
        self.assertEqual(len(history["lib/test_second.py"]), 4)
        self.assertEqual(history["hooks/test_first.py"][:4], [1000.0] * 4)
        self.assertEqual(len(history["hooks/test_first.py"]), 5)
        self.assertNotIn("Slow module: hooks/", output.getvalue())


if __name__ == "__main__":
    _ = unittest.main()
