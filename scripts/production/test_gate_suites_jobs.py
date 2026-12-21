"""Test whole-machine, named and nested gate jobs."""
from __future__ import annotations

import unittest
import json
import contextlib
import io
import os
import sys
import signal
import subprocess
from dataclasses import replace
from pathlib import Path
from typing import final
from unittest import mock

from scripts.build_queue import (
    admission_client as client, admission_protocol as wire, admission_records, placement, queue_place,
)
from scripts.build_queue.admission_test_support import only_admitted
from scripts.build_targets.exempt_test_support import EXEMPT_LINE, EXEMPT_NAME, exempt_staff
from scripts.lib.release_waiter import LocalReleaseEvents
from scripts.build_queue.placement_test_support import PlacementFixture, local_candidate, mac_linux_and_natedev_request
from scripts.build_queue.queue_fixture import write_process
from scripts.lib.test_hang_guard import TEST_HANG_GUARD_SECS
from scripts.production.nightly_test_support import nightly_gate
from scripts.production import checkpoint_gate, gate
from scripts.production.gate_modules import GateRefused
from scripts.build_queue.step_estimator import read_measures
from scripts.lint.memory_test_support import write_config_fixture
from scripts.copies import caller_env
from scripts.lib import process_group
from scripts.test_times import gate_record
from scripts.production.gate_test_support import prepared_gate_main
from scripts.production.gate_test_support import SUITE_MODULE, fixture_type_folders, gate_suites, wait_for_file
from scripts.production.merge_gate_suites_test_support import MergeGateSuitesFixture


@final
class MergeGateSuitesTests(MergeGateSuitesFixture):
    @gate_suites("hooks", "direct")
    def test_whole_machine_orders_modules_from_supplied_times_without_writing_them(self) -> None:
        path = self.state / "module_seconds.json"
        content = json.dumps({"hooks/test_first.py": 100.0, "direct/test_first.py": 1.0})
        self.write(path, content)
        machine = gate.WholeMachine(read_measures(path))
        with (mock.patch.dict(os.environ, self.environment),
              mock.patch.object(os, "cpu_count", return_value=1),
              mock.patch.object(gate, "save_measures", side_effect=AssertionError("measure write")),
              contextlib.redirect_stdout(io.StringIO()) as output):
            run = gate.run_suites(self.checkout, machine=machine)
        self.assertTrue(run.passed, output.getvalue())
        starts = [event["suite"] for event in self.module_events() if event["event"] == "start"]
        self.assertEqual(starts, ["hooks", "direct"])
        self.assertEqual(path.read_text(), content)
        self.assertEqual(machine.module_seconds, {"hooks/test_first.py": 100.0, "direct/test_first.py": 1.0})

    @gate_suites("hooks", "direct")
    def test_whole_machine_without_times_keeps_the_discovery_order(self) -> None:
        with (mock.patch.dict(os.environ, self.environment),
              mock.patch.object(os, "cpu_count", return_value=1),
              contextlib.redirect_stdout(io.StringIO()) as output):
            run = gate.run_suites(self.checkout, machine=gate.WholeMachine())
        self.assertTrue(run.passed, output.getvalue())
        starts = [event["suite"] for event in self.module_events() if event["event"] == "start"]
        self.assertEqual(starts, ["direct", "hooks"])

    @gate_suites("lib")
    def test_whole_machine_uses_all_cpus_without_shared_admission_or_holds(self) -> None:
        def read_memory(roots: set[int]) -> dict[int, float]:
            return dict.fromkeys(roots, 6144.0)

        cases = ((gate.WholeMachine(), 2, 1.0),
                 (gate.WholeMachine(module_memory_stop=gate.BoxModuleMemoryStop(8)), 2, 1.0),
                 (gate.WholeMachine(), 1, 2.0),
                 (gate.WholeMachine(), 2, 1.25))
        config = Path(self.environment["CONF_DIR"]) / "gate.conf"
        for index, (machine, cpus, factor) in enumerate(cases):
            with self.subTest(machine=machine, cpus=cpus, factor=factor):
                if index:
                    self.restore_fixture(("lib",))
                _ = write_config_fixture(config, f"whole_machine_jobs_per_cpu={factor}")
                self.write(self.state / "barrier", "two")
                output = io.StringIO()
                with (mock.patch.dict(os.environ, self.environment),
                      mock.patch.object(os, "cpu_count", return_value=cpus),
                      mock.patch.object(gate, "whole_machine_memory_mib", return_value=32768),
                      mock.patch.object(gate, "SampledRSSAdmission", wraps=gate.SampledRSSAdmission) as admission,
                      mock.patch.object(os, "getloadavg", side_effect=[(1.25, 4.0, 5.0), (2.5, 6.0, 7.0)]),
                      mock.patch.object(gate, "typecheck_python", return_value=Path(sys.executable)),
                      mock.patch.object(gate, "process_memory_mib", side_effect=read_memory),
                      contextlib.ExitStack() as blocked, contextlib.redirect_stdout(output)):
                    for name in ("BuildHoldWait", "gate_reservation", "shared_cpu_pool",
                                 "gate_memory_limit_gib",
                                 "PassedTreeLedger", "clean_test_tree"):
                        _ = blocked.enter_context(mock.patch.object(gate, name, side_effect=AssertionError(name)))
                    for name in ("queue_place", "suite_scope_prefix"):
                        _ = blocked.enter_context(mock.patch.object(queue_place, name, side_effect=AssertionError(name)))
                    run = gate.run_suites(self.checkout, type_dirs=("scripts",), max_running_jobs=1, machine=machine)
                self.assertTrue(run.passed, output.getvalue())
                self.assertEqual(len(run.jobs), 3)
                if factor == 1.0:
                    admission.assert_not_called()
                else:
                    admission.assert_called_once_with(32768)
                self.assertIn(f"whole machine, {cpus} CPUs", output.getvalue())
                self.assertIn("at most 2 modules at once", output.getvalue())
                self.assertIn("One-minute load: start=1.25 max=2.50 end=2.50", output.getvalue())
                active: set[int] = set()
                peak = 0
                for event in self.module_events():
                    if event["event"] == "start":
                        active.add(event["pid"])
                    else:
                        active.remove(event["pid"])
                    peak = max(peak, len(active))
                self.assertEqual(peak, 2)
                self.assertEqual(active, set())
                self.assertFalse(any(call["tool"] in ("systemd-run", "ssh") for call in self.calls()))
                for job in run.jobs:
                    self.assertIn(f"{job.suite}/{job.module} exit=0 seconds=", output.getvalue())

        _ = write_config_fixture(config, "whole_machine_jobs_per_cpu=0.9")
        with (mock.patch.dict(os.environ, self.environment),
              self.assertRaisesRegex(GateRefused, "whole_machine_jobs_per_cpu='0.9'")):
            _ = gate.run_suites(self.checkout, machine=gate.WholeMachine())

    @gate_suites("hooks")
    def test_whole_machine_does_not_rerun_a_failed_module(self) -> None:
        self.write(self.state / "fail-first-hooks", "once")
        with mock.patch.dict(os.environ, self.environment), contextlib.redirect_stdout(io.StringIO()) as output:
            run = gate.run_suites(self.checkout, machine=gate.WholeMachine())
        self.assertFalse(run.passed, output.getvalue())
        self.assertEqual(len(run.jobs), 1)
        self.assertEqual(run.jobs[0].returncode, 1)
        self.assertEqual(len([event for event in self.module_events() if event["event"] == "start"]), 1)
        self.assertIn("hooks/test_first.py exit=1 seconds=", output.getvalue())
        self.assertNotIn("Rerun alone", output.getvalue())

    @gate_suites("hooks")
    def test_whole_machine_indents_module_output_in_live_and_summary_reports(self) -> None:
        self.write(self.checkout / "scripts/hooks/test_first.py", "print('first line\\n\\nsecond line')\nraise SystemExit(1)\n")
        with mock.patch.dict(os.environ, self.environment), contextlib.redirect_stdout(io.StringIO()) as output:
            run = gate.run_suites(self.checkout, machine=gate.WholeMachine())

        self.assertFalse(run.passed, output.getvalue())
        block = "--- hooks/test_first.py exit=1 ---\n  first line\n  \n  second line\n"
        live, end, summary = output.getvalue().partition("\n--- end module failure ---\n")
        self.assertTrue(end, output.getvalue())
        self.assertIn(block, live)
        self.assertIn(block, summary)

    @gate_suites("lib", "hooks")
    def test_named_modules_use_the_build_hold_and_repository_run_limit(self) -> None:
        checkout = self.root / "named-modules"
        _ = self.git(self.checkout, "worktree", "add", "--detach", str(checkout))
        self.write(checkout / "scripts/hooks/test_first.py", SUITE_MODULE
                   + "\n\nclass Red(unittest.TestCase):\n    def test_red(self):\n        self.fail('red')\n")
        repository = "claude_commands"
        machine = "nixos"
        _ = self.git(checkout, "remote", "set-url", "origin", str(self.root / f"{repository}.git"))
        _ = write_config_fixture(Path(self.environment["CONF_DIR"]) / "build_targets.conf",
                                 f"lanes.natedev.{repository}=2\n{EXEMPT_LINE}")
        holder = Path(self.environment["BUILD_HOLD_DIR"]) / "fixture-holder"
        self.write(holder, "Fixture build hold\n")

        occupied: list[wire.Admitted] = []
        events: list[str | admission_records.RunLimitWait] = []
        grants: list[tuple[str, str, int]] = []
        previous = self.admission.server.reply_filter

        def observe(reply: wire.Reply) -> wire.Reply:
            if isinstance(reply, wire.Admitted):
                reservations = self.admission.server.reservations.values()
                record = next(row for row in reservations if row.reservation_id == reply.reservation)
                grants.append((record.step, record.queue_waiter.get("repository_name", ""), len(reservations)))
                events.append("admitted")
            elif isinstance(reply, wire.Wait):
                limit = reply.snapshot.decision.run_limit
                if isinstance(limit, admission_records.RunLimitWait) and limit not in events:
                    events.append(limit)
                    self.admission.release(occupied.pop(0))
            return previous(reply)

        def release_fixture_hold(holders: Path, release: Path) -> LocalReleaseEvents:
            self.assertEqual(os.environ["BUILDLOG_UNIT"], "fixture-unit")
            self.assertEqual(self.module_events(), [])
            self.assertEqual(len(self.admission.caller_reservations()), 2)
            events.append("hold")
            holder.unlink()
            return LocalReleaseEvents(holders, release)

        output = io.StringIO()
        with (mock.patch.dict(os.environ, self.environment), exempt_staff(),
              mock.patch.object(self.admission.server, "host", machine),
              mock.patch.object(gate, "checked_gate_target", return_value="natedev"),
              mock.patch.object(self.admission.server, "reply_filter", observe),
              mock.patch.object(gate, "local_release_waiter", side_effect=release_fixture_hold),
              mock.patch("scripts.aws_target.cloud_gate_run.route", side_effect=AssertionError("unexpected cloud route")),
              contextlib.redirect_stdout(output), contextlib.redirect_stderr(output)):
            try:
                for _slot in range(2):
                    self.admission.allow_next_start()
                    request = self.admission.request(need=admission_records.GIB, step="gate")
                    assert isinstance(request.profile, admission_records.StepProfile)
                    request = replace(request, profile=replace(request.profile, repo=repository))
                    with self.admission.loop_turn():
                        occupied.append(only_admitted(self.admission.server.handle_request(request)))
                self.admission.allow_next_start()
                os.environ["BUILDLOG_UNIT"] = EXEMPT_NAME
                with (mock.patch.dict(os.environ, {"BUILDLOG_PREPARED_COPY": str(checkout)}),
                      mock.patch.object(caller_env, "take_prepared_gate_handoff", return_value=True)):
                    code = gate.main(["--affected", "--repo", str(checkout),
                                      "--module", "lib/test_second.py"])
                self.assertEqual(code, 0, output.getvalue())
                self.assertTrue(holder.exists())
                self.assertEqual(events, ["admitted"])
                self.assertEqual(grants, [("test-affected", repository, 3)])
                self.clear_gate_events()

                self.admission.allow_next_start()
                os.environ["BUILDLOG_UNIT"] = "fixture-unit"
                code = prepared_gate_main(["--tests-only", "--repo", str(checkout),
                                  "--module", "hooks/test_first.py", "--module", "lib/test_second.py"])
            finally:
                for grant in occupied:
                    self.admission.release(grant)
        self.assertEqual(code, 1, output.getvalue())
        self.assertEqual(events, ["admitted", "hold", admission_records.RunLimitWait(2, 2, repository, machine),
                                  "admitted"])
        self.assertEqual(grants, [("test-affected", repository, 3), ("gate", repository, 2)])
        self.assert_gate_released()
        # A named run writes no gate record.
        self.assertEqual(self.gate_run_records(), [])
        self.assertFalse(Path(self.environment["GATE_PASSED_DIR"], "passed-trees.jsonl").exists())
        starts = sorted((event["suite"], event["module"]) for event in self.module_events() if event["event"] == "start")
        # A red module runs its failed test once more alone, as in the gate, so a flake is not a red name.
        # The passing fixture test does not run again.
        self.assertEqual(starts, [("hooks", "test_first.py"), ("lib", "test_second.py")])
        self.assertIn("--- hooks/test_first.py rerun alone exit=1 ---", output.getvalue())
        self.assertEqual(checkpoint_gate.red_names(["gate.py"], output.getvalue()), frozenset({"hooks/test_first.py"}))

    @gate_suites("lib", "hooks")
    def test_named_modules_report_red_without_a_ledger_or_gate_record(self) -> None:
        self.write(self.checkout / "scripts/hooks/test_first.py", SUITE_MODULE
                   + "\n\nclass Red(unittest.TestCase):\n    def test_red(self):\n        self.fail('red')\n")
        output = io.StringIO()
        with (mock.patch.dict(os.environ, self.environment),
              contextlib.ExitStack() as blocked, contextlib.redirect_stdout(output)):
            _ = blocked.enter_context(mock.patch("scripts.aws_target.cloud_gate_run.route",
                                                 side_effect=AssertionError("unexpected cloud route")))
            for name in ("PassedTreeLedger", "record_gate_run"):
                _ = blocked.enter_context(mock.patch.object(gate, name, side_effect=AssertionError(name)))
            code = prepared_gate_main(["--tests-only", "--repo", str(self.checkout),
                              "--module-time-limit-s", "0.000001",
                              "--module", "hooks/test_first.py", "--module", "lib/test_second.py"])
        self.assertEqual(code, 1, output.getvalue())
        starts = sorted((event["suite"], event["module"]) for event in self.module_events() if event["event"] == "start")
        # A red module runs its failed test once more alone, as in the gate, so a flake is not a red name.
        # The passing fixture test does not run again.
        self.assertEqual(starts, [("hooks", "test_first.py"), ("lib", "test_second.py")])
        self.assertIn("--- hooks/test_first.py rerun alone exit=1 ---", output.getvalue())
        self.assertEqual(checkpoint_gate.red_names(["gate.py"], output.getvalue()), frozenset({"hooks/test_first.py"}))

    @gate_suites("lib")
    def test_named_modules_share_one_reservation_and_one_available_cpu_slot(self) -> None:
        self.supply_jobserver(b"A")
        start, finish = gate.start_gate_job, gate.finish_gate_job
        active: set[int] = set()
        reservations: list[str] = []

        def start_module(suite: str, path: Path, argv: list[str], repo: Path,
                         environment: dict[str, str], log: Path) -> gate.RunningGateJob:
            self.assertEqual(active, set())
            self.assertEqual(self.jobserver_tokens(), b"")
            reservation, = self.admission.server.reservations.values()
            self.assertEqual(reservation.step, "test-affected")
            self.assertEqual(reservation.queue_waiter.get("unit"), "natemerge")
            reservations.append(reservation.reservation_id)
            job = start(suite, path, argv, repo, environment, log)
            active.add(job.process.pid)
            return job

        def finish_module(job: gate.RunningGateJob, status: int) -> gate.GateJobResult:
            active.remove(job.process.pid)
            return finish(job, status)

        output = io.StringIO()
        with (mock.patch.dict(os.environ, {**self.environment, "BUILDLOG_UNIT": "natemerge", "TMPDIR": str(self.root),
                                          "BUILDLOG_PREPARED_COPY": str(self.checkout)}),
              mock.patch.object(caller_env, "take_prepared_gate_handoff", return_value=True),
              mock.patch.object(gate, "checked_gate_target", return_value="natedev"),
              mock.patch.object(client, "admit", wraps=client.admit) as admit,
              mock.patch.object(gate, "start_gate_job", side_effect=start_module),
              mock.patch.object(gate, "finish_gate_job", side_effect=finish_module),
              contextlib.redirect_stdout(output)):
            code = gate.main(["--affected", "--repo", str(self.checkout),
                              "--module", "lib/test_first.py", "--module", "lib/test_second.py"])
        self.assertEqual(code, 0, output.getvalue())
        admit.assert_called_once()
        self.assertEqual(len(reservations), 2)
        self.assertEqual(len(set(reservations)), 1)
        self.assertEqual(active, set())
        self.assertEqual(self.jobserver_tokens(), b"A")
        self.assert_gate_released()

    @gate_suites("lib")
    def test_named_modules_require_the_live_parent_placement(self) -> None:
        self.supply_jobserver(b"A")
        preamble = """
from scripts.build_queue import admission_records
from scripts.build_queue.queue_fixture import write_process

start = admission_records.process_start_time(os.getpid())
assert start is not None
write_process(Path(os.environ["BUILDLOG_PROC"]), os.getpid(), parent=os.getppid(), start=start)
"""
        with PlacementFixture() as admission:
            self.assertNotEqual(admission.state_dir, Path(self.environment["BUILDLOG_DIR"]) / "admission")
            request = mac_linux_and_natedev_request(admission)
            pid = os.getpid()
            start = admission_records.process_start_time(pid)
            assert start is not None
            write_process(admission.proc.path, pid, start=start)
            owner = placement.SubmittingOwner(admission.server.host, pid, start)
            request = replace(request, owner=owner, run=wire.RunIdentity(pid, start),
                              constraints=replace(request.constraints, candidates=(local_candidate(admission),)))
            granted, = admission.connect(request).replies()
            assert isinstance(granted, wire.LocalPlacementGranted), granted
            environment = {**self.environment, "ADMISSION_SOCKET": str(admission.socket_path),
                           "BUILDLOG_PROC": str(admission.proc.path), "TMPDIR": str(self.root)}
            command = [*self.gate_command(preamble=preamble), "--affected", "--repo", str(self.checkout),
                       "--module", "lib/test_second.py"]

            def run(child: dict[str, str]) -> subprocess.CompletedProcess[str]:
                return subprocess.run(command, cwd=self.root, env=child, capture_output=True, text=True,
                                      check=False, timeout=TEST_HANG_GUARD_SECS)

            with (admission.serving(), mock.patch.dict(os.environ, environment),
                  contextlib.redirect_stdout(io.StringIO()), gate.shared_cpu_pool() as pool):
                assert isinstance(pool, gate.SharedCPUPool)
                self.assertIsInstance(pool.try_acquire(), gate.SharedCPUSlot)
                parent = gate.LocalGateAssignment(granted.grant, owner, self.root / "placement.cgroup")
                child = dict(environment)
                parent.mark_children(child)
                for key, value in (("BUILDLOG_JOBSERVER_FIFO", str(self.root / "other-pool")),
                                   ("ADMISSION_SOCKET", str(admission.socket_dir / "other.sock"))):
                    with self.subTest(shared_resource_override=key):
                        result = run({**child, key: value})
                        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                self.assertEqual(list(admission.caller_reservations()), [request.episode])
                self.assertEqual(self.jobserver_tokens(), b"")

                admission.release(granted.grant)
                stale = run(child)
                self.assertEqual(stale.returncode, 1, stale.stdout + stale.stderr)
                self.assertIn("The parent gate reservation is stale or unavailable", stale.stderr)

                admission.allow_next_start()
                with gate.gate_reservation(self.checkout, self.root, gate.BuildHoldWait()) as unplaced:
                    refused = run(unplaced.child_environment(environment))
                    self.assertEqual(refused.returncode, 1, refused.stdout + refused.stderr)
                    self.assertIn("The parent reservation has no current queue placement", refused.stderr)
                    unplaced.status = 0
            self.assertTrue(admission.callers_released())
        self.assertEqual(self.jobserver_tokens(), b"A")
        starts = [(event["suite"], event["module"]) for event in self.module_events() if event["event"] == "start"]
        self.assertEqual(starts, [("lib", "test_second.py"), ("lib", "test_second.py")])

    def check_nested_guest_gate(self, location: gate.GateBoxParent | gate.MacLinuxGuestGateParent) -> None:
        self.write(self.checkout / "scripts/hooks/test_first.py", SUITE_MODULE + '''
    def test_nested_gate(self):
        import subprocess

        runtime = state.parent / "tools"
        program = (
            "import sys\\n"
            "sys.path.insert(0, sys.argv[1])\\n"
            "from unittest import mock\\n"
            "from scripts.production import gate\\n"
            "with mock.patch.object(gate, 'is_gate_guest', return_value=sys.argv[2] == 'guest'):\\n"
            "    raise SystemExit(gate.main(sys.argv[3:]))\\n"
        )
        for host, parent, expected in (
            ("guest", os.environ["GATE_GUEST_PARENT_PID"], 0),
            ("workstation", os.environ["GATE_GUEST_PARENT_PID"], 1),
            ("guest", str(os.getpid()), 1),
        ):
            with self.subTest(host=host, parent=parent):
                environment = {**os.environ, "GATE_GUEST_PARENT_PID": parent}
                result = subprocess.run(
                    [str(runtime / "scripts/lib/py"), "-IB", "-c", program, str(runtime), host,
                     "--repo", str(Path.cwd()), "--tests-only", "--module", "lib/test_second.py"],
                    cwd=runtime, env=environment, capture_output=True, text=True, check=False,
                    timeout=TEST_HANG_GUARD_SECS)
                self.assertEqual(result.returncode, expected, result.stdout + result.stderr)
                if expected:
                    self.assertIn("REFUSED: The guest gate parent is stale or unavailable", result.stderr)
''')
        selected = gate.NamedModules(("scripts/hooks/test_first.py",))
        server = self.admission.server
        with (mock.patch.dict(os.environ, self.environment, clear=True),
              mock.patch.object(server, "handle_request", wraps=server.handle_request) as requests,
              contextlib.redirect_stdout(io.StringIO())):
            run = gate.run_suites(self.checkout, selected=selected, machine=gate.WholeMachine(),
                                  suite_location=location,
                                  time_limit=gate_record.NoGateTimeLimit("fixture"))
        self.assertTrue(run.passed, run.jobs)
        requests.assert_not_called()
        starts = [(event["suite"], event["module"]) for event in self.module_events() if event["event"] == "start"]
        self.assertCountEqual(starts, [("hooks", "test_first.py"), ("lib", "test_second.py")])

    @gate_suites("hooks", "lib")
    def test_aws_guest_reuses_the_parent_placement_for_a_nested_gate(self) -> None:
        root = self.root / "aws-gate"
        root.mkdir()
        self.check_nested_guest_gate(gate.GateBoxParent(root))

    @gate_suites("hooks", "lib")
    def test_mac_linux_guest_reuses_the_parent_placement_for_a_nested_gate(self) -> None:
        root = self.root / "mac-linux-gate"
        root.mkdir()
        self.check_nested_guest_gate(gate.MacLinuxGuestGateParent(root, Path(self.environment["HOME"])))

    @gate_suites("lib")
    def test_prepared_gate_runs_all_three_modes_for_another_repository(self) -> None:
        _ = self.git(self.checkout, "remote", "set-url", "origin", str(self.root / "hana.git"))
        environment = {**self.environment, "BUILDLOG_PREPARED_COPY": str(self.checkout)}
        for arguments, expected in (
            (["--tests-only"], "lib: OK"),
            (["--affected", "--full"], "lib: OK"),
            (["--types-only", "--merge-branch", "main"], "basedpyright: OK"),
        ):
            output = io.StringIO()
            with (self.subTest(arguments=arguments), mock.patch.dict(os.environ, environment, clear=True),
                  nightly_gate() if "--types-only" in arguments else contextlib.nullcontext(),
                  mock.patch.object(caller_env, "take_prepared_gate_handoff", return_value=True),
                  mock.patch.object(gate, "nightly_owner", return_value="fixture"),
                  contextlib.redirect_stdout(output), contextlib.redirect_stderr(output)):
                self.assertEqual(gate.main([*arguments, "--repo", str(self.checkout)]), 0, output.getvalue())
                self.assertIn(expected, output.getvalue())
        starts = [row["module"] for row in self.module_events() if row["event"] == "start"]
        self.assertCountEqual(starts, ["test_first.py", "test_second.py"] * 2)
        self.assertCountEqual([call["args"][-1] for call in self.calls() if call["tool"] == "basedpyright"],
                              fixture_type_folders(self.suites))

    def test_a_named_module_needs_tests_only(self) -> None:
        with contextlib.redirect_stderr(io.StringIO()) as errors, self.assertRaises(SystemExit):
            _ = gate.main(["--repo", str(self.checkout), "--module", "hooks/test_first.py"])
        self.assertIn("--module needs --tests-only", errors.getvalue())

    def test_gate_commands_refuse_abbreviated_options(self) -> None:
        for arguments, short in (
            (["--tests-on", "--full"], "--tests-on"),
            (["--affected", "--ful"], "--ful"),
        ):
            with (self.subTest(arguments=arguments),
                  mock.patch.object(gate, "run_tests_only") as run,
                  contextlib.redirect_stderr(io.StringIO()) as errors, self.assertRaises(SystemExit) as refusal):
                _ = gate.main(arguments)
            self.assertEqual(refusal.exception.code, 2)
            self.assertIn(f"unrecognized arguments: {short}", errors.getvalue())
            run.assert_not_called()

    @gate_suites("hooks")
    def test_whole_machine_stops_a_module_at_its_time_limit(self) -> None:
        self.write(self.state / "hold-module", "held")
        with mock.patch.dict(os.environ, self.environment), contextlib.redirect_stdout(io.StringIO()) as output:
            run = gate.run_suites(self.checkout, module_time_limit_s=2,
                                       machine=gate.WholeMachine())
        self.assertFalse(run.passed, output.getvalue())
        self.assertEqual(len(run.jobs), 1)
        self.assertTrue(run.jobs[0].killed_for)
        self.assertIn("seconds=", output.getvalue())
        self.assertIn("stopped", output.getvalue())

    @gate_suites("hooks")
    def test_runner_reaps_a_module_when_journal_publication_fails(self) -> None:
        self.write(self.state / "hold-module", "held")
        save = gate.GateRecovery.save
        launched: list[int] = []

        def fail_publication(recovery: gate.GateRecovery) -> None:
            if recovery.groups:
                launched.extend(recovery.groups)
                wait_for_file(self.state / "module-held")
                raise OSError("fixture journal write failed")
            save(recovery)

        try:
            with (mock.patch.dict(os.environ, self.environment),
                  mock.patch.object(gate.GateRecovery, "save", new=fail_publication),
                  contextlib.redirect_stdout(io.StringIO())):
                with self.assertRaisesRegex(OSError, "fixture journal write failed"):
                    _ = gate.run_suites(
                        self.checkout, machine=gate.WholeMachine(),
                        time_limit=gate_record.NoGateTimeLimit("fixture"))
            self.assertEqual(len(launched), 1)
            with self.assertRaises(ChildProcessError):
                _ = os.waitpid(launched[0], os.WNOHANG)
        finally:
            for pid in launched:
                if pid <= 0:
                    continue
                with contextlib.suppress(ChildProcessError):
                    if os.waitpid(pid, os.WNOHANG)[0] == 0:
                        process_group.send_process_group(pid, signal.SIGKILL)
                        _ = os.waitpid(pid, 0)


if __name__ == "__main__":
    _ = unittest.main()
