"""Test how checkpoint gates enter placement and report the result."""
from __future__ import annotations

from collections.abc import Generator, Sequence
from contextlib import ExitStack, contextmanager, nullcontext, redirect_stderr, redirect_stdout, suppress
import io
import json
from dataclasses import replace
from functools import partial
import os
from pathlib import Path
import shutil
import signal
import subprocess
import tempfile
from textwrap import dedent
from typing import cast, final
import unittest
from unittest import mock
from zoneinfo import ZoneInfo

from scripts.aws_target.daily_limit import (COUNTED_IN_DAILY_LIMIT, OUTSIDE_DAILY_LIMIT_FLAG, OutsideDailyLimit,
                                           command_daily_limit)
from scripts.build_queue import (
    admission_client, admission_protocol, admission_records, admission_service, admission_wire, execution_identity,
    first_step, placement,
)
from scripts.build_queue.admission_jobs import StepJob
from scripts.build_queue.admission_test_support import only_admitted
from scripts.build_queue.queue_fixture import write_process
from scripts.build_queue.placement_test_support import PlacementFixture, local_candidate
from scripts.build_targets import target_config
from scripts.build_targets.gate_targets import TARGET_NOT_CONFIGURED
from scripts.buildlog import treekey
from scripts.copies import copies
from scripts.lib import build_folders, process_stat
from scripts.mac_test import nextest_log
from scripts.lib.build_copies import CopyQueuePosition
from scripts.lib.build_steps import (
    GATE_MACHINE_FAILURE_STATUS, GATE_PRELAUNCH_REFUSED_STATUS, GATE_UNSETTLED_LAUNCH_STATUS, gate_job_from_process,
)
from scripts.lib.process_group import signal_descendant
from scripts.lint import memory_admit
from scripts.lint.memory_test_support import config_environment, write_config_fixture, write_private_build_roots
from scripts.build_hold.owning_session import NoOwningSession
from scripts.mac_test.claim_state import RepositoryScope
from scripts.production import checkpoint_gate, gate, merge_bisect, merge_checkpoint, staff
from scripts.production.gate_suites_test_support import GateSuitesFixture
from scripts.production.production_doc import ProductionDocument
from scripts.production.staff_test_support import fixture_member, isolated_staff_file


GATE = ("python3", "scripts/production/gate.py", "--tests-only")


def write_gate(folder: Path, command: Sequence[str], status: int, diagnostic: str = "",
               *, lease_fd: int | None = None) -> None:
    script = folder / command[1]
    script.parent.mkdir(parents=True, exist_ok=True)
    _ = script.write_text(dedent(f"""\
        import os
        import sys

        with os.fdopen(int(os.environ[{copies.PREPARED_GATE_FD!r}]), "rb") as handoff:
            assert handoff.read(32) == f"{{os.getpid()}}\\n".encode("ascii")
        lease_fd = {lease_fd!r}
        if lease_fd is not None:
            assert os.read(lease_fd, 32) == b"gate fixture lease\\n"
        assert sys.argv[1:] == {list(command[2:])!r}
        print("gate fixture started", file=sys.stderr, flush=True)
        sys.stderr.write({diagnostic!r})
        raise SystemExit({status})
        """))


def run_gate_step(case: unittest.TestCase, argv: list[str], *, starts: int = 1) -> subprocess.CompletedProcess[str]:
    with tempfile.TemporaryFile(mode="w+") as errors, redirect_stderr(errors):
        # Capture the gate child and the cleanup messages in the same stream.
        saved_stderr = os.dup(2)
        try:
            _ = os.dup2(errors.fileno(), 2)
            code = copies.main(argv)
        finally:
            _ = os.dup2(saved_stderr, 2)
            os.close(saved_stderr)
        _ = errors.seek(0)
        diagnostic = errors.read()
    case.assertEqual(diagnostic.splitlines().count("gate fixture started"), starts, diagnostic)
    return subprocess.CompletedProcess(argv, code, "", diagnostic)


class CheckpointGateTests(unittest.TestCase):
    def test_gate_module_argument_to_another_script_uses_the_nextest_parser(self) -> None:
        command = ["python3", "other.py", "-m", "scripts.production.gate"]
        output = "    FAIL [  0.1s] (1/1) bin checks::failed\n--- lib/test_gate.py exit=1 ---\n"
        names = frozenset({"checks::failed"})
        self.assertEqual(checkpoint_gate.red_names(command, output), names)
        self.assertEqual(checkpoint_gate.only_tests(command, names), [*command, "-E", "test(=checks::failed)"])

    def test_env_unset_keeps_the_gate_parser(self) -> None:
        command = ["env", "-u", "PYTHONUNBUFFERED", *GATE]
        output = "    FAIL [  0.1s] (1/1) bin checks::failed\n--- lib/test_gate.py exit=1 ---\n"
        names = frozenset({"lib/test_gate.py"})
        self.assertEqual(checkpoint_gate.red_names(command, output), names)
        self.assertEqual(checkpoint_gate.only_tests(command, names), [*command, "--module", "lib/test_gate.py"])

    def test_fail_fast_marks_only_a_gate_command_in_a_fail_fast_run(self) -> None:
        other = ["./verify.sh", "test", "demo"]
        self.assertEqual(checkpoint_gate.fail_fast_command(list(GATE)), list(GATE))
        with checkpoint_gate.fail_fast_run():
            self.assertEqual(checkpoint_gate.fail_fast_command(list(GATE)), [*GATE, "--fail-fast"])
            self.assertEqual(checkpoint_gate.fail_fast_command(other), other)

    def test_batch_probe_keeps_the_outside_daily_limit_words(self) -> None:
        words = "nate: linus merge runs may break the cap"
        gate = ["env", "HERDR_BIN=/nonexistent/herdr", *GATE[:2], "--checkout", ".", "--tests-only"]
        folder = Path("/fixture")
        module = "lib/test_gate.py"
        for command, scope in ((gate, COUNTED_IN_DAILY_LIMIT),
                               ([*gate, OUTSIDE_DAILY_LIMIT_FLAG, words], OutsideDailyLimit(words))):
            with self.subTest(command=command):
                step = checkpoint_gate.CheckpointTestStep("merge test 1", command, folder)
                probe = checkpoint_gate.batch_module_command(checkpoint_gate.RedStep(step, frozenset({module})),
                                                             folder, folder)
                self.assertEqual(probe, [*command, "--module", module])
                assert probe is not None
                self.assertEqual(command_daily_limit(probe), scope)

    def test_gate_uses_the_committed_copy_for_the_initial_run_and_flake_retry(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            folder = Path(temporary).resolve()
            production = ProductionDocument(folder / "production.md", "fixture", "merge", folder,
                                            folder / "production.log", ZoneInfo("UTC"))
            prefix = ["env", "HERDR_BIN=/nonexistent/herdr"]
            command = [*prefix, *GATE, "--checkout", "."]
            step = checkpoint_gate.CheckpointTestStep("merge test 1", command, folder)
            log = folder / "test.log"
            script_dir = Path(checkpoint_gate.__file__).resolve().parents[1]
            expected = [str(script_dir / "lib/py"), str(script_dir / "copies/copies.py"), "run",
                        "--repo", str(folder), "--commit", "merged-tip", *prefix, "--", *GATE, "--checkout", "{tree}"]
            retry = [*expected, "--module", "known_flake"]

            with mock.patch.object(subprocess, "run", side_effect=[
                    subprocess.CompletedProcess(expected, 1, RED_OUTPUT, ""),
                    subprocess.CompletedProcess(retry, 0, "", ""),
            ]) as run:
                result = checkpoint_gate.run_test_steps(production, [step], frozenset(), frozenset({"known_flake"}),
                                                        log, merge_head="merged-tip")
            options = {"cwd": folder, "capture_output": True, "text": True, "check": False, "pass_fds": ()}
            self.assertEqual(run.call_args_list, [mock.call(expected, **options), mock.call(retry, **options)])
            self.assertEqual(result, "merge test 1")
            self.assertIn("merge_test_1_EXIT=1", log.read_text())
            self.assertIn("merge_test_1_RERUN_EXIT=0", log.read_text())
            self.assertIn("known flaky tests known_flake", production.log.read_text())

    def test_publication_refusals_block_a_checkpoint_before_tests_start(self) -> None:
        root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        config = root / "config"
        environment = config_environment(config)
        build = root / "build"
        write_private_build_roots(config / "build_folders.conf", build)
        folder = build / "checkout"
        folder.mkdir(parents=True)
        step = checkpoint_gate.CheckpointTestStep("merge test 1", list(GATE), folder)
        log = root / "log"

        def supervise(argv: list[str], _cwd: Path, descriptors: tuple[int, ...]) -> subprocess.CompletedProcess[str]:
            self.assertEqual(descriptors, ())
            errors = io.StringIO()
            with build_folders.independent_publications(), redirect_stderr(errors):
                code = copies.main(argv[2:])
            self.assertIn("publication name is held", errors.getvalue())
            return subprocess.CompletedProcess(argv, code, "", errors.getvalue())

        with (mock.patch.dict(os.environ, {**environment, "SCRATCH_ROOT": str(root)}),
              build_folders.hold_path_changes((folder,)),
              mock.patch.object(checkpoint_gate, "checkpoint_gate_targets", return_value=("natedev",)),
              mock.patch.object(checkpoint_gate, "run_gate_step_command", supervise),
              mock.patch.object(first_step, "gate_targets") as select,
              mock.patch.object(copies, "run_prepared_gate") as launch):
            with self.assertRaises(checkpoint_gate.Stop) as blocked:
                _ = checkpoint_gate.run_logged_step(step, log)
            self.assertEqual(blocked.exception.state, "blocked")
            self.assertIn(f"EXIT={GATE_PRELAUNCH_REFUSED_STATUS}\n", log.read_text())
            select.assert_not_called()
            launch.assert_not_called()

    def test_gate_step_refuses_an_unmanaged_checkout_alias_before_placement(self) -> None:
        root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        checkout = root / "checkout"
        checkout.mkdir()
        alias = root / "alias"
        alias.symlink_to(checkout, target_is_directory=True)
        for path in (alias, alias / ".." / checkout.name):
            with (self.subTest(path=path), redirect_stderr(io.StringIO()),
                  mock.patch.object(first_step, "gate_targets") as select,
                  mock.patch.object(copies, "run_prepared_gate") as launch):
                self.assertEqual(copies.main(["gate-step", "--repo", str(path), "--", *GATE]),
                                 GATE_PRELAUNCH_REFUSED_STATUS)
                select.assert_not_called()
                launch.assert_not_called()

    def test_gate_step_refuses_a_replaced_checkout_after_admission(self) -> None:
        root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        checkout = root / "checkout"
        checkout.mkdir()

        def handoff(path: Path) -> None:
            self.assertEqual(path, checkout)
            _ = checkout.rename(root / "original")
            checkout.mkdir()

        admission = first_step.FirstStepAdmission(CopyQueuePosition("episode", 1), first_step.HandedOff(),
                                                   root / "assignment.json")
        with (mock.patch.dict(os.environ, {"SCRATCH_ROOT": str(root)}),
              build_folders.independent_publications(),
              mock.patch.object(copies, "gate_command_source_check", return_value=None),
              mock.patch.object(first_step, "gate_targets", return_value=placement.GateTargets(("natedev",), ())),
              mock.patch.object(first_step, "admitted_run", return_value=nullcontext(admission)),
              mock.patch.object(admission, "handoff", side_effect=handoff),
              mock.patch.object(copies, "run_prepared_gate") as launch,
              redirect_stderr(io.StringIO()) as errors):
            result = copies.main(["gate-step", "--repo", str(checkout), "--", *GATE])
        self.assertEqual(result, GATE_PRELAUNCH_REFUSED_STATUS, errors.getvalue())
        self.assertIn("gate checkout changed", errors.getvalue())
        launch.assert_not_called()

    def test_verify_recorder_refuses_a_replaced_checkout_symlink(self) -> None:
        root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        scratch = root / "scratch"
        checkout = scratch / "checkout"
        checkout.mkdir(parents=True)
        outside = root / "outside"
        outside.mkdir()
        with (mock.patch.dict(os.environ, {"SCRATCH_ROOT": str(scratch)}),
              build_folders.independent_publications(),
              build_folders.hold_path_changes((checkout,)) as hold,
              build_folders.pin_publication_checkout(checkout) as pin):
            descriptors = (*hold.descriptors, pin)
            _ = checkout.rename(scratch / "original")
            checkout.symlink_to(outside, target_is_directory=True)
            with (mock.patch.dict(os.environ, {"COPIES_STEP_SOURCE": str(checkout),
                                              "COPIES_COMMAND_LEASE_FDS": ",".join(map(str, descriptors))}),
                  mock.patch.object(copies, "requested_source") as record, redirect_stderr(io.StringIO()) as errors):
                recorder = ["hold", "--scratch", "--repo", str(checkout), "--tree", "fixture"]
                self.assertEqual(copies.main(recorder), copies.COPY_ERROR_STATUS, errors.getvalue())
                self.assertIn("publication checkout changed", errors.getvalue())
                record.assert_not_called()

    def test_named_gate_uses_a_supervisor_with_the_gate_command(self) -> None:
        with tempfile.TemporaryDirectory() as temporary, tempfile.TemporaryFile() as lease:
            folder = Path(temporary).resolve()
            _ = lease.write(b"gate fixture lease\n")
            _ = lease.seek(0)
            descriptor = lease.fileno()
            token = copies.COMMAND_LOCKS.set((descriptor,))
            self.addCleanup(copies.COMMAND_LOCKS.reset, token)
            write_gate(folder, GATE, 0, lease_fd=descriptor)

            def supervise(argv: list[str], cwd: Path, descriptors: tuple[int, ...]) -> subprocess.CompletedProcess[str]:
                self.assertEqual(cwd, folder)
                self.assertIn(descriptor, descriptors)
                with build_folders.independent_publications():
                    return run_gate_step(self, argv[2:])

            command: list[str] = list(GATE)
            targets = placement.GateTargets(("natedev", "mac-linux"), ())
            admitted = first_step.FirstStepAdmission(CopyQueuePosition("episode", 1), first_step.HandedOff(),
                                                     folder / "assignment.json")
            # The configuration names the gate targets; no caller word names them (L2602 part a).
            with (mock.patch.object(first_step, "admitted_run", return_value=nullcontext(admitted)) as place,
                  mock.patch.object(first_step, "gate_targets", return_value=targets),
                  mock.patch.object(admitted, "handoff") as handoff,
                  mock.patch.object(checkpoint_gate, "run_gate_step_command", supervise)):
                self.assertEqual(checkpoint_gate.checkpoint_gate_targets(command, folder), ("natedev", "mac-linux"))
                result = checkpoint_gate.run_test_command(command, folder)
                self.assertEqual(result.returncode, 0, result.stderr)
                argv = cast(list[str], result.args)
                self.assertEqual(argv[:3], ["gate-step", "--repo", str(folder)])
                self.assertEqual(argv[argv.index("--") + 1:], list(GATE))
                place.assert_called_once_with(list(GATE), folder, targets=targets, run_kind=placement.STANDARD_RUN)
                handoff.assert_called_once_with(folder)

            process = folder / "42"
            write_process(folder, 42, start="123")
            _ = (process / "cmdline").write_text("\0".join(("python3", str(Path(copies.__file__)), *argv)) + "\0")
            self.assertEqual(gate_job_from_process("gate", process, start_time="123"), StepJob("test-all"))

    def test_gate_without_targets_starts_directly(self) -> None:
        folder = Path("/fixture")
        with (mock.patch.object(build_folders, "repo_word", return_value="hana"),
              mock.patch.object(subprocess, "run",
                  return_value=subprocess.CompletedProcess(GATE, 0, "", "")) as run):
            _ = checkpoint_gate.run_test_command(list(GATE), folder)
        run.assert_called_once_with(list(GATE), cwd=folder, capture_output=True, text=True, check=False, pass_fds=())

    def test_a_held_first_step_goes_to_the_first_verify_command_only(self) -> None:
        folder = Path("/fixture")
        command = ["verify.sh", "test", "hana"]
        events: list[str] = []

        class Holder:
            def adopted(self) -> None:
                events.append("adopted")

            def returned(self) -> None:
                events.append("returned")

        holder = Holder()
        handoff = checkpoint_gate.FirstStepHandoff({"BUILDLOG_FIRST_STEP_ASSIGNMENT": "/fixture/assignment.json"},
                                                   holder)
        completed = subprocess.CompletedProcess(command, 0, "", "")
        with (mock.patch.dict(os.environ, {}, clear=True), checkpoint_gate.first_step_handoff(handoff),
              mock.patch.object(subprocess, "run", return_value=completed) as run):
            _ = checkpoint_gate.run_test_command(command, folder)
            _ = checkpoint_gate.run_test_command(command, folder)
        self.assertIs(handoff.state, checkpoint_gate.HandoffState.TAKEN)
        self.assertEqual(events, ["adopted", "returned"])
        first, second = (cast(dict[str, str], call.kwargs["env"]) if "env" in call.kwargs else {}
                         for call in run.call_args_list)
        self.assertEqual(first, {"BUILDLOG_FIRST_STEP_ASSIGNMENT": "/fixture/assignment.json"})
        self.assertNotIn("BUILDLOG_FIRST_STEP_ASSIGNMENT", second)

    def test_gate_step_arguments_do_not_select_a_supervisor(self) -> None:
        folder = Path("/fixture")
        command = ["/bin/echo", str(Path(copies.__file__).resolve()), "gate-step"]
        completed = subprocess.CompletedProcess(command, 0, "echo output\n", "")
        with (mock.patch.object(checkpoint_gate, "run_gate_step_command") as supervise,
              mock.patch.object(subprocess, "run", return_value=completed) as run):
            self.assertIs(checkpoint_gate.run_test_command(command, folder), completed)
        supervise.assert_not_called()
        run.assert_called_once_with(command, cwd=folder, capture_output=True, text=True, check=False, pass_fds=())

    def test_supervisor_signal_error_preserves_the_first_interrupt(self) -> None:
        interrupt = KeyboardInterrupt("first interrupt")
        communicate = mock.Mock(side_effect=[interrupt, ("", "")])
        send_signal = mock.Mock(side_effect=ProcessLookupError("supervisor exited"))
        child = mock.Mock(communicate=communicate, send_signal=send_signal)
        with (mock.patch.object(subprocess, "Popen", return_value=nullcontext(child)),
              self.assertRaises(KeyboardInterrupt) as raised):
            _ = checkpoint_gate.run_gate_step_command(list(GATE), Path("/fixture"), ())
        send_signal.assert_called_once_with(signal.SIGINT)
        self.assertEqual(communicate.call_count, 2)
        self.assertIs(raised.exception, interrupt)

    def test_supervisor_wait_survives_further_interrupts(self) -> None:
        interrupt = KeyboardInterrupt("first interrupt")
        communicate = mock.Mock(side_effect=[interrupt, KeyboardInterrupt(), KeyboardInterrupt(), ("", "")])
        send_signal = mock.Mock()
        child = mock.Mock(communicate=communicate, send_signal=send_signal)
        with (mock.patch.object(subprocess, "Popen", return_value=nullcontext(child)),
              self.assertRaises(KeyboardInterrupt) as raised):
            _ = checkpoint_gate.run_gate_step_command(list(GATE), Path("/fixture"), ())
        send_signal.assert_called_once_with(signal.SIGINT)
        self.assertEqual(communicate.call_count, 4)
        self.assertIs(raised.exception, interrupt)

    def test_supervisor_waits_after_cleanup_output_fails(self) -> None:
        for error in (UnicodeDecodeError("utf-8", b"\xff", 0, 1, "invalid byte"), OSError("read failed")):
            with self.subTest(error=error):
                interrupt = KeyboardInterrupt("first interrupt")
                communicate = mock.Mock(side_effect=[interrupt, error])
                send_signal = mock.Mock()
                wait = mock.Mock(side_effect=[KeyboardInterrupt(), 130])
                stdout, stderr = mock.Mock(), mock.Mock()
                child = mock.Mock(communicate=communicate, send_signal=send_signal, wait=wait,
                                  stdout=stdout, stderr=stderr)
                with (mock.patch.object(subprocess, "Popen", return_value=nullcontext(child)),
                      self.assertRaises(KeyboardInterrupt) as raised):
                    _ = checkpoint_gate.run_gate_step_command(list(GATE), Path("/fixture"), ())
                self.assertEqual(child.mock_calls[:6], [
                    ("communicate", (), {}),
                    ("send_signal", (signal.SIGINT,), {}),
                    ("communicate", (), {}),
                    ("stdout.close", (), {}),
                    ("stderr.close", (), {}),
                    ("wait", (), {}),
                ])
                send_signal.assert_called_once_with(signal.SIGINT)
                self.assertEqual(communicate.call_count, 2)
                self.assertEqual(wait.call_count, 2)
                self.assertIs(raised.exception, interrupt)

    def test_supervisor_retries_only_an_interrupted_signal_send(self) -> None:
        interrupt = KeyboardInterrupt("first interrupt")
        communicate = mock.Mock(side_effect=[interrupt, KeyboardInterrupt(), ("", "")])
        send_signal = mock.Mock(side_effect=[KeyboardInterrupt("before delivery"), None])
        child = mock.Mock(communicate=communicate, send_signal=send_signal)
        with (mock.patch.object(subprocess, "Popen", return_value=nullcontext(child)),
              self.assertRaises(KeyboardInterrupt) as raised):
            _ = checkpoint_gate.run_gate_step_command(list(GATE), Path("/fixture"), ())
        self.assertEqual(child.mock_calls, [
            ("communicate", (), {}),
            ("send_signal", (signal.SIGINT,), {}),
            ("send_signal", (signal.SIGINT,), {}),
            ("communicate", (), {}),
            ("communicate", (), {}),
        ])
        self.assertIs(raised.exception, interrupt)

    def test_claude_gate_without_target_override_launches_with_default_targets(self) -> None:
        with PlacementFixture() as fixture:
            _ = write_config_fixture(fixture.root / "build_targets.conf", "targets=natedev\nenabled.natedev=on\n")
            _ = write_config_fixture(fixture.root / "build_targets.conf", "enabled.claude-aws=off\n")
            write_gate(fixture.root, GATE, 0)
            local = local_candidate(fixture)
            # The checkpoint passes no names (List 845): gate-step reads the config default (L2602 part a).
            expected = placement.GateTargets(("natedev",), (("mac-linux", TARGET_NOT_CONFIGURED),
                                                            ("aws", TARGET_NOT_CONFIGURED)))

            def grant(request: admission_wire.PlacementRequest) -> admission_wire.Assignment:
                # The route names no machine (List 2760).
                self.assertEqual(request.route, target_config.ANY_ELIGIBLE_TARGET)
                self.assertEqual(request.constraints.candidates, (local,))
                self.assertEqual(request.identity.gate_targets, expected)
                return admission_wire.Assignment(placement.PlacementAssignment(request.episode, "attempt",
                    local.destination, request.constraints.source_key, request.owner, request.constraints.session,
                    request.since))

            def supervise(argv: list[str], _cwd: Path, _descriptors: tuple[int, ...]) -> subprocess.CompletedProcess[str]:
                with build_folders.independent_publications():
                    return run_gate_step(self, argv[2:])

            with (mock.patch.object(build_folders, "repo_word", return_value="claude"),
                  mock.patch.object(build_folders, "tool_folder", return_value=nullcontext(fixture.root)),
                  mock.patch.object(treekey, "read_tree_key", return_value="fixture-source"),
                  mock.patch.object(first_step, "_placement_grant", side_effect=grant) as place,
                  mock.patch.object(admission_client, "cancel_placement", return_value=admission_wire.Ok()),
                  mock.patch.object(checkpoint_gate, "run_gate_step_command",
                      side_effect=supervise) as run):
                result = checkpoint_gate.run_test_command(list(GATE), fixture.root)
                self.assertEqual(result.returncode, 0, result.stderr)
                run.assert_called_once()
                argv = cast(list[str], result.args)
                self.assertEqual(argv[:3], ["gate-step", "--repo", str(fixture.root)])
                self.assertEqual(argv[argv.index("--") + 1:], list(GATE))
                place.assert_called_once()

    def test_named_module_gate_keeps_the_parent_reservation(self) -> None:
        with PlacementFixture() as fixture:
            outer = fixture.request(owner=fixture.fixture_owner(700001, "123"))
            with fixture.loop_turn():
                grant = only_admitted(fixture.server.handle_request(outer))
            fixture.hold_starts()
            reservation = f"{grant.reservation}\t{outer.owner.pid}\t{fixture.state_dir}\t{fixture.socket_path}"
            command = [*GATE, "--module", "lib/test_infrastructure.py"]
            _ = write_config_fixture(fixture.root / "build_targets.conf", "targets=natedev\n")

            def read_private_stat(path: Path) -> str:
                return (fixture.proc.path / path.relative_to("/proc")).read_text()

            with (mock.patch.dict(os.environ, {"BUILDLOG_RESERVED_STEP": reservation}),
                  mock.patch.object(os, "getppid", return_value=outer.owner.pid),
                  mock.patch.object(admission_records, "read_proc_text", side_effect=read_private_stat),
                  mock.patch.object(process_stat, "process_fields",
                      side_effect=partial(process_stat.process_fields, proc_root=fixture.proc.path)),
                  mock.patch.object(build_folders, "repo_word", return_value="claude"),
                  mock.patch.object(subprocess, "run",
                      return_value=subprocess.CompletedProcess(command, 0, "", "")) as run):
                self.assertEqual(admission_client.outer_reservation(),
                                 admission_client.OuterReservation(grant.reservation, outer.owner.pid))
                result = checkpoint_gate.run_test_command(command, fixture.root)
            self.assertEqual(result.returncode, 0)
            run.assert_called_once_with(command, cwd=fixture.root, capture_output=True, text=True, check=False,
                                        pass_fds=())

    def test_claude_gate_queues_when_all_targets_are_off(self) -> None:
        with PlacementFixture() as fixture:
            registry = fixture.root / "build_targets.conf"
            _ = write_config_fixture(registry,
                "targets=mac-linux,natedev\nenabled.mac-linux=off\nenabled.natedev=off\n")
            write_gate(fixture.root, GATE, 0)

            def reopen_target(request: admission_wire.PlacementRequest) -> admission_wire.LocalPlacementGranted:
                self.assertEqual(tuple(candidate.destination.target for candidate in request.constraints.candidates),
                                 ("mac-linux", "natedev"))
                waiting, = fixture.server.handle_request(request)
                assert isinstance(waiting, admission_wire.PlacementWait), waiting
                self.assertEqual(waiting.position, 1)

                _ = write_config_fixture(registry, "enabled.natedev=on\n")
                granted, = fixture.server.handle_request(request)
                assert isinstance(granted, admission_wire.LocalPlacementGranted), granted
                self.assertEqual(granted.assignment.destination, local_candidate(fixture).destination)
                self.assertEqual(granted.assignment.since, waiting.since)
                return granted

            def run_step(command: list[str], _folder: Path, _locks: tuple[int, ...]) -> subprocess.CompletedProcess[str]:
                return run_gate_step(self, command[2:])

            with (mock.patch.object(build_folders, "repo_word", return_value="claude"),
                  mock.patch.object(build_folders, "tool_folder", return_value=nullcontext(fixture.root)),
                  mock.patch.object(treekey, "read_tree_key", return_value="fixture-source"),
                  mock.patch.object(first_step, "_placement_grant", side_effect=reopen_target) as place,
                  mock.patch.object(admission_client, "cancel_placement", return_value=admission_wire.Ok()),
                  mock.patch.object(checkpoint_gate, "run_gate_step_command", side_effect=run_step)):
                result = checkpoint_gate.run_test_command(list(GATE), fixture.root)
            self.assertEqual(result.returncode, 0, result.stderr)
            place.assert_called_once()


@final
class PackageStepFixture:
    def __init__(self, case: unittest.TestCase) -> None:
        root = Path(case.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.production = ProductionDocument(root / "production.md", "fixture", "merge", root,
                                             root / "production.log", ZoneInfo("UTC"))
        self.log = root / "test.log"
        self.verify = str(root / "verify.sh")
        _ = (root / "Cargo.toml").write_text(
            '[workspace]\nresolver = "2"\nmembers = ["crates/*"]\nexclude = ["crates/solo", "vendor/wesl"]\n')
        self.paths = tuple(self.write_package(f"crates/{name}") for name in ("alpha", "beta", "gamma"))
        self.steps = self.select_steps()
        self.joined = ["bash", self.verify, "test", "alpha,beta,gamma"]
        self.beta_red = subprocess.CompletedProcess(self.joined, 1, "  FAIL [  0.1s] (1/1) beta unit_red\n",
            "  Summary [ 0.1s] 3 tests run: 2 passed, 1 failed\nerror: test run failed\n")

    def write_package(self, path: str) -> str:
        folder = self.production.checkout / path
        (folder / "src").mkdir(parents=True)
        _ = (folder / "Cargo.toml").write_text(f'[package]\nname = "{folder.name}"\nversion = "0.1.0"\n')
        (folder / "src/lib.rs").touch()
        return f"{path}/src/lib.rs"

    def select_steps(self, *paths: str) -> list[checkpoint_gate.CheckpointTestStep]:
        with mock.patch.object(checkpoint_gate, "tool", return_value=self.verify):
            return checkpoint_gate.test_steps(self.production, (*self.paths, *paths), ())


class CheckpointPackageTests(unittest.TestCase):
    def _select_example_steps(self, fixture: PackageStepFixture, package: Path, *paths: str,
                              targets: tuple[tuple[str, str, str], ...] = ()) -> list[checkpoint_gate.CheckpointTestStep]:
        command = ["cargo", "metadata", "--no-deps", "--format-version", "1"]
        output = json.dumps({"packages": [{"manifest_path": str(package / "Cargo.toml"),
                                          "targets": [{"name": name, "kind": [kind], "src_path": str(package / source)}
                                                      for name, kind, source in targets]}]})
        with mock.patch.object(subprocess, "run", return_value=subprocess.CompletedProcess(command, 0, output, "")) as run:
            steps = fixture.select_steps(*paths)
        run.assert_called_once_with(command, cwd=package, capture_output=True, text=True, check=False)
        return steps

    def _gate_workspace_cargo(self, root: Path) -> None:
        # The gate forbids Cargo. Replay the workspace metadata.
        def dependency(name: str, kind: str | None = None, *, rename: str | None = None,
                       optional: bool = False, target: str | None = None) -> dict[str, object]:
            return {"name": name, "path": str(root / "crates" / name), "kind": kind, "rename": rename,
                    "optional": optional, "target": target}

        edges: dict[str, list[dict[str, object]]] = {
            "alpha": [], "beta": [dependency("alpha", "dev")], "build_user": [dependency("alpha", "build")],
            "chain": [], "consumer": [dependency("reader")], "reader": [],
            "gamma": [dependency("alpha", optional=True, target="cfg(unix)")],
            "indirect": [dependency("beta")], "renamed": [dependency("alpha", rename="alias")],
        }

        def metadata(args: list[str], **_options: object) -> object:
            if args[0] != "cargo":
                return cast(object, mock.DEFAULT)
            self.assertEqual(args, ["cargo", "metadata", "--no-deps", "--format-version", "1"])
            manifest = (root / "Cargo.toml").read_text()
            if manifest == "[invalid":
                return subprocess.CompletedProcess(args, 101, "", "error: unclosed table, expected `]`")
            if "[package]" in manifest:
                edges["root"] = []
            packages: list[dict[str, object]] = []
            for name, dependencies in edges.items():
                folder = root if name == "root" else root / "crates" / name
                packages.append({"name": name, "id": name, "manifest_path": str(folder / "Cargo.toml"), "targets": [],
                                 "dependencies": dependencies})
            output = json.dumps({"packages": packages, "workspace_members": list(edges)})
            return subprocess.CompletedProcess(args, 0, output, "")

        _ = self.enterContext(mock.patch.object(subprocess, "run", wraps=subprocess.run, side_effect=metadata))

    def test_merge_selects_workspace_dependents_and_source_users(self) -> None:
        fixture = PackageStepFixture(self)
        root = fixture.production.checkout
        rule = checkpoint_gate.CHANGED_CRATES_AND_DEPENDENTS
        for name in ("build_user", "renamed", "indirect", "reader", "consumer", "chain"):
            _ = fixture.write_package(f"crates/{name}")
        solo = fixture.write_package("crates/solo")
        _ = (root / "crates/reader/src/lib.rs").write_text(dedent("""\
            #[path = "../../gamma/src/lib.rs"]
            mod imported;
            const TEXT: &str = include_str!(
                "../../../guide.md"
            );
            mod nested {
                #[path = "../../../gamma/src/inline.rs"]
                mod inline;
            }
            include!("../../chain/src/lib.rs");
            """))
        _ = (root / "crates/chain/src/lib.rs").write_text('include_bytes!("../../beta/src/data");')
        for path in ("crates/gamma/src/inline.rs", "crates/beta/src/data", "guide.md"):
            (root / path).touch()
        old = "crates/indirect/src/moved.rs"
        new = "crates/consumer/src/moved.rs"
        _ = (root / old).write_text("pub fn moved() {}\n")
        for args in (["init", "-q"], ["config", "diff.renames", "true"], ["add", "."],
                     ["commit", "-qm", "Add the source"], ["mv", old, new], ["commit", "-qm", "Move the source"]):
            _ = subprocess.run(["git", "-c", "user.name=Test", "-c", "user.email=test@example.invalid", *args],
                               cwd=root, check=True)
        self._gate_workspace_cargo(root)
        moved = merge_checkpoint.merge_paths(root, "HEAD^", "HEAD")
        self.assertCountEqual(moved, (old, new))
        moved_steps = checkpoint_gate.test_steps(fixture.production, moved, (rule,))
        self.assertEqual([step.label for step in moved_steps], ["package consumer", "package indirect"])
        alias = root / "checkout-link"
        alias.symlink_to(root, target_is_directory=True)
        linked = replace(fixture.production, checkout=alias)
        for path in ("crates/indirect/src/lib.rs", "crates/indirect/README.md"):
            with self.subTest(linked_checkout=path), mock.patch.object(checkpoint_gate, "tool", return_value=fixture.verify):
                steps = checkpoint_gate.test_steps(linked, (path,), (rule,))
                self.assertEqual(steps, [checkpoint_gate.CheckpointTestStep(
                    "package indirect", ["bash", fixture.verify, "test", "indirect"], root / "crates/indirect")])
        shared = ["alpha", "beta", "build_user", "gamma", "indirect", "renamed"]
        members = sorted([*shared, "reader", "consumer", "chain"])
        for path, names in (
            ("crates/indirect/src/lib.rs", ["indirect"]),
            ("crates/alpha/src/lib.rs", shared),
            ("README.md", []),
            ("crates/beta/README.md", ["beta", "indirect"]),
            ("guide.md", ["consumer", "reader"]),
            ("crates/gamma/src/lib.rs", ["consumer", "gamma", "reader"]),
            ("crates/gamma/src/inline.rs", ["consumer", "gamma", "reader"]),
            ("crates/beta/src/data", ["beta", "chain", "consumer", "indirect", "reader"]),
            (solo, sorted([*members, "solo"])),
            *((path, members) for path in ("Cargo.lock", "Cargo.toml", "rust-toolchain.toml", ".cargo/config.toml",
                                           ".github/workflows/ci.yml", "data/shared", "crates/deleted/src/lib.rs")),
        ):
            with self.subTest(path=path), mock.patch.object(checkpoint_gate, "tool", return_value=fixture.verify):
                steps = checkpoint_gate.test_steps(fixture.production, (path,), (rule, GATE))
                expected = [checkpoint_gate.CheckpointTestStep(f"package {name}", ["bash", fixture.verify, "test", name],
                                                               root / "crates" / name) for name in names]
                self.assertEqual(steps, [*expected, checkpoint_gate.CheckpointTestStep("merge test 1", list(GATE), root)])
        for path, labels in (("Cargo.lock", []), ("crates/alpha/src/lib.rs", ["package alpha"])):
            self.assertEqual([step.label for step in checkpoint_gate.test_steps(fixture.production, (path,), ())], labels)
        with (root / "Cargo.toml").open("a") as manifest:
            _ = manifest.write('\n[package]\nname = "root"\nversion = "0.1.0"\n')
        (root / "src").mkdir()
        (root / "src/lib.rs").touch()
        steps = checkpoint_gate.test_steps(fixture.production, ("src/lib.rs",), (rule,))
        self.assertEqual([step.label for step in steps], [f"package {name}" for name in ["root", *members]])
        steps = checkpoint_gate.test_steps(fixture.production, ("src/guide.md",), (rule,))
        self.assertEqual([step.label for step in steps], ["package root"])
        _ = (root / "Cargo.toml").write_text("[invalid")
        with self.assertRaises(checkpoint_gate.SelectionError):
            _ = checkpoint_gate.test_steps(fixture.production, ("Cargo.lock",), (rule,))

    def test_three_packages_use_one_verify_step_list(self) -> None:
        fixture = PackageStepFixture(self)
        rows = "".join(f"verify.sh: step result: test {name} exit=0\n" for name in ("alpha", "beta", "gamma"))
        with mock.patch.object(subprocess, "run",
                               return_value=subprocess.CompletedProcess(fixture.joined, 0, "", rows)) as run:
            result = checkpoint_gate.run_test_steps(fixture.production, fixture.steps, frozenset(), frozenset(),
                                                    fixture.log, merge_head="merged-tip")
        run.assert_called_once_with(fixture.joined, cwd=fixture.production.checkout, capture_output=True, text=True,
                                    check=False, pass_fds=())
        self.assertEqual(result, "package alpha, package beta, package gamma")
        self.assertIn(rows, fixture.log.read_text())

    def test_member_with_cargo_config_runs_separately_from_its_siblings(self) -> None:
        for filename in ("config.toml", "config"):
            with self.subTest(filename=filename):
                fixture = PackageStepFixture(self)
                root = fixture.production.checkout
                beta = root / "crates/beta"
                (root / ".cargo").mkdir()
                (root / ".cargo/config.toml").touch()
                (beta / ".cargo").mkdir()
                (beta / ".cargo" / filename).touch()

                with mock.patch.object(subprocess, "run", return_value=subprocess.CompletedProcess([], 0, "", "")) as run:
                    _ = checkpoint_gate.run_test_steps(fixture.production, fixture.steps, frozenset(), frozenset(), fixture.log)

                self.assertEqual(run.call_args_list, [
                    mock.call(["bash", fixture.verify, "test", "alpha,gamma"], cwd=root,
                              capture_output=True, text=True, check=False, pass_fds=()),
                    mock.call(["bash", fixture.verify, "test", "beta"], cwd=beta, capture_output=True, text=True,
                              check=False, pass_fds=()),
                ])

    def test_nested_workspace_selects_the_enclosing_package(self) -> None:
        fixture = PackageStepFixture(self)
        _ = fixture.write_package("crates/cargo-style")
        path = fixture.write_package("crates/cargo-style/src/ticket/extension")
        folder = fixture.production.checkout / "crates/cargo-style/src/ticket/extension"
        _ = (folder / "Cargo.toml").write_text('[package]\nname = "cargo-style-ticket"\nversion = "0.1.0"\n[workspace]\n')

        steps = fixture.select_steps(path)
        self.assertEqual([step.label for step in steps], [
            "package alpha", "package beta", "package cargo-style", "package gamma"])

    def test_nested_workspace_without_an_enclosing_package_keeps_its_step(self) -> None:
        fixture = PackageStepFixture(self)
        path = fixture.write_package("crates/solo")
        with (fixture.production.checkout / "crates/solo/Cargo.toml").open("a") as manifest:
            _ = manifest.write("[workspace]\n")
        self.assertEqual(fixture.select_steps(path), [*fixture.steps, checkpoint_gate.CheckpointTestStep(
            "package solo", ["bash", fixture.verify, "test", "solo"], fixture.production.checkout / "crates/solo")])

    def test_vendored_workspace_uses_its_own_verify_call(self) -> None:
        fixture = PackageStepFixture(self)
        root = fixture.production.checkout
        vendor = root / "vendor" / "wesl"
        path = fixture.write_package("vendor/wesl/crates/wesl")
        _ = (vendor / "Cargo.toml").write_text('[workspace]\nresolver = "2"\nmembers = ["crates/wesl"]\n')

        with mock.patch.object(subprocess, "run", return_value=subprocess.CompletedProcess([], 0, "", "")) as run:
            result = checkpoint_gate.run_test_steps(fixture.production, fixture.select_steps(path),
                                                    frozenset(), frozenset(), fixture.log)

        self.assertEqual(run.call_args_list, [
            mock.call(fixture.joined, cwd=root, capture_output=True, text=True, check=False, pass_fds=()),
            mock.call(["bash", fixture.verify, "test", "wesl"], cwd=vendor, capture_output=True, text=True,
                      check=False, pass_fds=()),
        ])
        self.assertEqual(result, "package alpha, package beta, package gamma, package wesl")

    def test_excluded_package_runs_from_its_own_folder(self) -> None:
        fixture = PackageStepFixture(self)
        root = fixture.production.checkout
        path = fixture.write_package("crates/solo")
        with mock.patch.object(subprocess, "run", return_value=subprocess.CompletedProcess([], 0, "", "")) as run:
            _ = checkpoint_gate.run_test_steps(fixture.production, fixture.select_steps(path),
                                               frozenset(), frozenset(), fixture.log)
        self.assertEqual(run.call_args_list, [
            mock.call(fixture.joined, cwd=root, capture_output=True, text=True, check=False, pass_fds=()),
            mock.call(["bash", fixture.verify, "test", "solo"], cwd=root / "crates/solo", capture_output=True,
                      text=True, check=False, pass_fds=()),
        ])

    def test_absent_example_leaves_the_package_test(self) -> None:
        fixture = PackageStepFixture(self)
        package = fixture.production.checkout / "crates/alpha"
        steps = self._select_example_steps(fixture, package, "crates/alpha/examples/demo.rs",
                                           targets=(("demo", "bin", "src/main.rs"),))
        self.assertEqual(steps, fixture.steps)

    def test_undeclared_example_with_autoexamples_disabled_leaves_the_package_test(self) -> None:
        fixture = PackageStepFixture(self)
        package = fixture.production.checkout / "crates/alpha"
        with (package / "Cargo.toml").open("a", encoding="utf-8") as manifest:
            _ = manifest.write("autoexamples = false\n")
        path = "crates/alpha/examples/demo.rs"
        source = fixture.production.checkout / path
        source.parent.mkdir()
        _ = source.write_text("fn main() {}\n", encoding="utf-8")

        self.assertEqual(self._select_example_steps(fixture, package, path), fixture.steps)

    def test_changed_example_source_selects_its_cargo_target_name(self) -> None:
        fixture = PackageStepFixture(self)
        package = fixture.production.checkout / "crates/alpha"
        with (package / "Cargo.toml").open("a", encoding="utf-8") as manifest:
            _ = manifest.write('autoexamples = false\n[[example]]\nname = "preview"\npath = "examples/demo.rs"\n'
                               + '[[example]]\nname = "alternate"\npath = "src/demo.rs"\n')
        (package / "examples").mkdir()
        for path in ("examples/demo.rs", "src/demo.rs"):
            _ = (package / path).write_text("fn main() {}\n", encoding="utf-8")

        steps = self._select_example_steps(fixture, package, "crates/alpha/examples/demo.rs", "crates/alpha/src/demo.rs",
                                           targets=(("preview", "example", "examples/demo.rs"),
                                                    ("alternate", "example", "src/demo.rs")))
        self.assertEqual(steps, [
            *fixture.steps, checkpoint_gate.CheckpointTestStep(
                "example alpha/alternate", ["bash", fixture.verify, "example", "alpha", "--name", "alternate"], package),
            checkpoint_gate.CheckpointTestStep(
                "example alpha/preview", ["bash", fixture.verify, "example", "alpha", "--name", "preview"], package),
        ])

    def test_changed_helper_selects_the_example_in_its_entry_point_folder(self) -> None:
        fixture = PackageStepFixture(self)
        package = fixture.production.checkout / "crates/alpha"
        preview = package / "examples/preview"
        preview.mkdir(parents=True)
        (preview / "main.rs").touch()
        (preview / "helper.rs").touch()

        steps = self._select_example_steps(fixture, package, "crates/alpha/examples/preview/helper.rs",
                                           targets=(("preview", "example", "examples/preview/main.rs"),
                                                    ("other", "example", "examples/other/main.rs")))

        self.assertEqual(steps, [
            *fixture.steps, checkpoint_gate.CheckpointTestStep(
                "example alpha/preview", ["bash", fixture.verify, "example", "alpha", "--name", "preview"], package),
        ])

    def test_changed_single_file_example_leaves_its_sibling_out(self) -> None:
        fixture = PackageStepFixture(self)
        package = fixture.production.checkout / "crates/alpha"
        (package / "examples").mkdir()
        for name in ("alpha", "beta"):
            (package / f"examples/{name}.rs").touch()

        steps = self._select_example_steps(fixture, package, "crates/alpha/examples/alpha.rs",
                                           targets=(("alpha", "example", "examples/alpha.rs"),
                                                    ("beta", "example", "examples/beta.rs")))

        self.assertEqual(steps, [
            *fixture.steps, checkpoint_gate.CheckpointTestStep(
                "example alpha/alpha", ["bash", fixture.verify, "example", "alpha", "--name", "alpha"], package),
        ])

    def test_changed_shared_helper_selects_all_package_examples(self) -> None:
        fixture = PackageStepFixture(self)
        package = fixture.production.checkout / "crates/alpha"
        helper = package / "examples/common/helper.rs"
        helper.parent.mkdir(parents=True)
        helper.touch()
        for name in ("alpha", "beta"):
            (package / f"examples/{name}.rs").touch()

        for paths in (("crates/alpha/examples/common/helper.rs",),
                      ("crates/alpha/examples/common/helper.rs", "crates/alpha/examples/alpha.rs")):
            with self.subTest(paths=paths):
                steps = self._select_example_steps(fixture, package, *paths,
                                                   targets=(("alpha", "example", "examples/alpha.rs"),
                                                            ("beta", "example", "examples/beta.rs")))
                self.assertEqual(steps, [
                    *fixture.steps,
                    *(checkpoint_gate.CheckpointTestStep(
                        f"example alpha/{name}", ["bash", fixture.verify, "example", "alpha", "--name", name], package,
                    ) for name in ("alpha", "beta")),
                ])

    def test_auto_discovered_example_keeps_the_package_test(self) -> None:
        fixture = PackageStepFixture(self)
        package = fixture.production.checkout / "crates/alpha"
        path = "crates/alpha/examples/demo.rs"
        source = fixture.production.checkout / path
        source.parent.mkdir()
        _ = source.write_text("fn main() {}\n", encoding="utf-8")

        steps = self._select_example_steps(fixture, package, path, targets=(("demo", "example", "examples/demo.rs"),))
        self.assertEqual(steps, [
            *fixture.steps, checkpoint_gate.CheckpointTestStep(
                "example alpha/demo", ["bash", fixture.verify, "example", "alpha", "--name", "demo"], package),
        ])

    def test_excluded_package_example_runs_in_its_folder_and_fails_the_gate(self) -> None:
        fixture = PackageStepFixture(self)
        _ = fixture.write_package("crates/solo")
        package = fixture.production.checkout / "crates/solo"
        (package / "examples").mkdir()
        _ = (package / "examples/demo.rs").write_text("fn main() {}\n", encoding="utf-8")
        _ = Path(fixture.verify).write_text(dedent("""\
            if [ "$1" = test ]; then
                printf 'Package tests passed for %s\\n' "$2"
                exit 0
            fi
            if [ "$*" = 'example solo --name demo' ] && [ -f examples/demo.rs ]; then
                printf 'Example failed in %s\\n' "$PWD"
                exit 1
            fi
            exit 125
            """), encoding="utf-8")
        steps = self._select_example_steps(fixture, package, "crates/solo/examples/demo.rs",
                                           targets=(("demo", "example", "examples/demo.rs"),))
        example = checkpoint_gate.CheckpointTestStep(
            "example solo/demo", ["bash", fixture.verify, "example", "solo", "--name", "demo"], package)
        self.assertEqual(steps, [*fixture.steps, checkpoint_gate.CheckpointTestStep(
            "package solo", ["bash", fixture.verify, "test", "solo"], package), example])

        with self.assertRaises(checkpoint_gate.RedCheckpointTests) as red:
            _ = checkpoint_gate.run_test_steps(fixture.production, steps, frozenset(), frozenset(), fixture.log,
                                               retry_failed_steps=False)

        self.assertEqual(tuple(result.step for result in red.exception.red), (example,))
        output = fixture.log.read_text(encoding="utf-8")
        self.assertIn("Package tests passed for solo", output)
        self.assertIn(f"Example failed in {package}", output)

    def test_filtered_retry_requires_all_failure_names(self) -> None:
        fixture = PackageStepFixture(self)
        step = fixture.steps[0]
        known = "        FAIL [   0.010s] (1/2) alpha known\n"
        one = "     Summary [   0.100s] 2 tests run: 1 passed, 1 failed, 0 skipped\n"
        two = "     Summary [   0.100s] 2 tests run: 0 passed, 2 failed, 0 skipped\n"
        recovered = "  FLAKY 2/2 [   0.010s] alpha crash\n"
        end = "error: test run failed\n"
        first = recovered + known.replace("FAIL", "SIGKILL") + one + known.replace("FAIL", "SIGKILL") + end
        restart = "killed for memory: cargo nextest run; retrying once\n    Starting 2 tests across 1 binary\n"
        partial = "     Summary [   1.000s] 3/10 tests run: 2 passed, 1 failed, 0 skipped\n"
        leak = " FAIL + LEAK [   0.020s] (2/2) alpha leak\n"
        wire = io.BytesIO()
        nextest_log.replay_log(io.BytesIO((known + one + known + end).encode()), Path("nextest.fixture"), 100,
                                nextest_log.NextestOutputLimits(1024, 1024), wire)
        for case, status, output, filtered in (
            ("leak", 100, known + " FAIL + LEAK [   0.020s] (2/2) alpha leak\n" + two, False),
            ("second run", 100, recovered + known + " SIGSEGV [   0.020s] (2/2) alpha crash\n" + two, False),
            ("cut", 137, known, False),
            ("missing", 100, known + two, False),
            ("same name", 100, known.replace("alpha ", "alpha::first ")
             + " SIGSEGV [   0.020s] (2/2) alpha::second known\n" + two, False),
            ("two summaries", 100, known + one + known + one, False),
            ("known", 100, known + one + known + end, True),
            ("unfinished restart", 137, first + restart + " SIGSEGV [   0.020s] (1/2) alpha crash\n", False),
            ("partial", 100, known + partial + known + end, False),
            ("captured", 100, leak + "  stdout ───\n    " + known + one + leak + end, False),
            ("captured summary", 137, known.replace("known", "broken") + "  stdout ───\n    "
             + one.replace("2 tests run: 1 passed", "1 test run: 0 passed") + known.replace("1/2", "1/1"), False),
            ("Mac tail", 100, wire.getvalue().decode(), True),
        ):
            with self.subTest(case=case), mock.patch.object(checkpoint_gate, "run_test_command", side_effect=[
                subprocess.CompletedProcess([], status, output, ""), subprocess.CompletedProcess([], 0, "", ""),
            ]) as run:
                _ = checkpoint_gate.run_test_steps(fixture.production, [step], frozenset({"alpha"}),
                                                   frozenset({"known"}), fixture.log)
                expected = [*step.command, "--filter", "known"] if filtered else step.command
                self.assertEqual(run.call_args_list[-1].args[0], expected)

    def test_joined_retry_checks_the_shared_summary_before_the_split(self) -> None:
        fixture = PackageStepFixture(self)
        steps = fixture.steps[:2]
        rows = " FAIL [   0.010s] (1/2) alpha known\n FAIL [   0.020s] (2/2) beta other\n"
        passed = subprocess.CompletedProcess([], 0, "", "")
        for failures in (2, 3):
            summary = f" Summary [   0.100s] {failures} tests run: 0 passed, {failures} failed, 0 skipped\n"
            with self.subTest(failures=failures), mock.patch.object(checkpoint_gate, "run_test_command", side_effect=[
                subprocess.CompletedProcess([], 100, rows, summary + rows + "error: test run failed\n"), passed, passed,
            ]) as run:
                _ = checkpoint_gate.run_test_steps(fixture.production, steps, frozenset({"alpha", "beta"}),
                                                   frozenset({"known", "other"}), fixture.log)
                self.assertEqual([call.args[0] for call in run.call_args_list[1:]],
                                 [[*step.command, "--filter", name] if failures == 2 else step.command
                                  for step, name in zip(steps, ("known", "other"), strict=True)])

    def test_only_known_final_failures_allow_a_filtered_retry(self) -> None:
        fixture = PackageStepFixture(self)
        step = fixture.steps[0]
        known = "  FAIL [ 0.1s] (1/2) alpha known\n"
        recovered = ("  TRY 1 FAIL [ 0.1s] (---) alpha recovered\n"
                     + "  TRY 2 PASS [ 0.1s] (2/2) alpha recovered\n  SLOW [> 1.0s] alpha slow\n")
        for case, extra, whole in (
            ("signal", "  SIGABRT [ 0.1s] (2/2) alpha crash\n", True),
            ("timeout", "  TIMEOUT [ 1.0s] (2/2) alpha timeout\n", True),
            ("retry", recovered, False),
            ("known", "", False),
            ("repeated", "  TRY 2 FAIL [ 0.1s] (2/2) alpha other\n  FAIL [ 0.1s] alpha other\n", True),
        ):
            summary = (" Summary [   1.100s] 2 tests run: 0 passed, 2 failed, 0 skipped\n" if whole else
                       " Summary [   1.100s] 2 tests run: 1 passed, 1 failed, 0 skipped\n")
            with self.subTest(case=case), mock.patch.object(checkpoint_gate, "run_test_command", side_effect=[
                subprocess.CompletedProcess([], 1, known + extra + summary + known + (extra if whole else ""), ""),
                subprocess.CompletedProcess([], 0, "", ""),
            ]) as run:
                def check() -> str:
                    return checkpoint_gate.run_test_steps(fixture.production, [step], frozenset(),
                                                          frozenset({"known"}), fixture.log)

                if whole:
                    with self.assertRaises(checkpoint_gate.RedCheckpointTests) as red:
                        _ = check()
                    self.assertEqual(red.exception.red[0].names, {"known", extra.splitlines()[0].split()[-1]})
                else:
                    self.assertEqual(check(), step.label)
                retry = step.command if whole else [*step.command, "--filter", "known"]
                self.assertEqual([call.args[0] for call in run.call_args_list], [step.command, retry])

    def test_joined_reds_keep_each_crates_tests_and_status(self) -> None:
        fixture = PackageStepFixture(self)
        root = fixture.production.checkout
        steps = [checkpoint_gate.CheckpointTestStep(f"package {name}", ["bash", fixture.verify, "test", name], root)
                 for name in ("tui_pane", "tui_pane_extra", "gamma")]
        result = subprocess.CompletedProcess([], 101, "  FAIL [ 1.0s] (1/3) tui_pane_extra::bin/tool second\n",
                                             "  FAIL [ 1.0s] (2/3) tui_pane::tests first\n  Summary [ 1.0s] 3 tests run: 2 failed\n")
        with mock.patch.object(checkpoint_gate, "run_test_command", side_effect=[
            result, subprocess.CompletedProcess([], 0, "", ""),
        ]) as run:
            rows = list(checkpoint_gate.package_test_results(steps, root, fixture.log))
        self.assertEqual([step for step, _ in rows], steps)
        self.assertEqual([answer.returncode for _, answer in rows], [101, 101, 0])
        self.assertEqual([checkpoint_gate.failed_tests(answer.stdout + answer.stderr) for _, answer in rows],
                         [{"first"}, {"second"}, set()])
        self.assertEqual([call.args[0][-1] for call in run.call_args_list], ["tui_pane,tui_pane_extra,gamma", "gamma"])

    def test_joined_red_requires_a_result_for_remaining_packages(self) -> None:
        fixture = PackageStepFixture(self)
        red = "  FAIL [ 1.0s] (1/3) alpha known\n"
        partial = "  Summary [ 1.0s] 3/10 tests run: 1 failed\n"
        memory = ("  FLAKY 2/2 [ 0.1s] beta crash\nkilled for memory: cargo nextest run; retrying once\n"
                  + red + "  FAIL [ 1.0s] (2/3) beta crash\n  Summary [ 1.0s] 3 tests run: 2 failed\n")
        for case, output, remaining in (
            ("slow", "  SLOW [> 0.030s] beta slow\n  PASS [ 0.040s] beta slow\n  FAIL [ 0.010s] (2/2) alpha known\n", "beta,gamma"),
            ("partial", red + partial, "beta,gamma"),
            ("signal", red + "  SIGSEGV [ 1.0s] (2/3) beta crash\n", "gamma"),
            ("unknown", red + "  FAIL [ 1.0s] (2/3) other unknown\n", "beta,gamma"),
            ("memory", memory, "beta,gamma"),
        ):
            with self.subTest(case=case):
                error = subprocess.CompletedProcess([], 1, output, "")
                passed = subprocess.CompletedProcess([], 0, "", "")
                with mock.patch.object(checkpoint_gate, "run_test_command",
                                       side_effect=[error, passed, passed, passed]) as run:
                    rows = list(checkpoint_gate.package_test_results(fixture.steps, fixture.production.checkout, fixture.log))
                self.assertEqual([call.args[0] for call in run.call_args_list],
                                 [fixture.joined, ["bash", fixture.verify, "test", remaining]])
                self.assertEqual([step for step, _ in rows], fixture.steps)
                self.assertEqual([answer.returncode for _, answer in rows], [1, int(case == "signal"), 0])
                self.assertEqual([checkpoint_gate.failed_tests(answer.stdout) for _, answer in rows],
                                 [{"known"}, {"crash"} if case == "signal" else set(), set()])

    def test_batch_names_both_red_packages(self) -> None:
        fixture = PackageStepFixture(self)
        output = "  FAIL [ 1.0s] (1/2) alpha one\n  FAIL [ 1.0s] (2/2) beta two\n  Summary [ 1.0s] 2 tests run: 2 failed\n"
        with (mock.patch.object(checkpoint_gate, "run_test_command", return_value=subprocess.CompletedProcess([], 1, output, "")),
              self.assertRaises(checkpoint_gate.RedCheckpointTests) as red):
            _ = checkpoint_gate.run_test_steps(fixture.production, fixture.steps[:2], frozenset(), frozenset(), fixture.log,
                                               retry_failed_steps=False)
        self.assertEqual(red.exception.red, (checkpoint_gate.RedStep(fixture.steps[0], frozenset({"one"})),
                                             checkpoint_gate.RedStep(fixture.steps[1], frozenset({"two"}))))

    def test_joined_build_error_runs_each_package_alone(self) -> None:
        fixture = PackageStepFixture(self)
        error = subprocess.CompletedProcess([], 101, "", "error[E0001]: build error\n")
        passed = subprocess.CompletedProcess([], 0, "", "")
        with mock.patch.object(checkpoint_gate, "run_test_command", side_effect=[error, passed, error, passed]) as run:
            rows = list(checkpoint_gate.package_test_results(fixture.steps, fixture.production.checkout, fixture.log))
        self.assertEqual([call.args[0] for call in run.call_args_list],
                         [fixture.joined, *(step.command for step in fixture.steps)])
        self.assertEqual(rows, list(zip(fixture.steps, (passed, error, passed), strict=True)))

    def test_red_step_list_names_the_failed_package(self) -> None:
        fixture = PackageStepFixture(self)
        with (mock.patch.object(subprocess, "run", return_value=fixture.beta_red) as run,
              self.assertRaises(checkpoint_gate.RedCheckpointTests) as red):
            _ = checkpoint_gate.run_test_steps(fixture.production, fixture.steps, frozenset(), frozenset(), fixture.log,
                                               retry_failed_steps=False)
        run.assert_called_once()
        self.assertEqual(red.exception.red, (checkpoint_gate.RedStep(fixture.steps[1], frozenset({"unit_red"})),))
        self.assertIn("package beta (unit_red) failed", red.exception.detail)

    def test_step_list_runs_remaining_packages_and_retries_the_flake(self) -> None:
        fixture = PackageStepFixture(self)
        beta = fixture.steps[1].command
        with mock.patch.object(subprocess, "run", side_effect=[
            fixture.beta_red, subprocess.CompletedProcess([], 0, "", ""), subprocess.CompletedProcess(beta, 0, "", ""),
        ]) as run:
            result = checkpoint_gate.run_test_steps(fixture.production, fixture.steps, frozenset({"beta"}),
                                                    frozenset(), fixture.log)
        self.assertEqual([call.args[0] for call in run.call_args_list],
                         [fixture.joined, [*beta[:-1], "alpha,gamma"], beta])
        self.assertEqual([call.kwargs["cwd"] for call in run.call_args_list],
                         [fixture.production.checkout, fixture.production.checkout, fixture.steps[1].folder])
        self.assertEqual(result, "package alpha, package beta, package gamma")
        self.assertIn("known flake beta", fixture.production.log.read_text())


COMMAND = ["python3", "gate.py", "--tests-only"]


REASON = "mac_linux_no_answer"
RED_OUTPUT = ("  FAIL [  0.1s] (1/1) check known_flake\n"
              + " Summary [   0.100s] 1 test run: 0 passed, 1 failed, 0 skipped\n"
              + "  FAIL [  0.1s] (1/1) check known_flake\n--- lib/test_infrastructure.py exit=1 ---\n")


class BatchProbeTests(GateSuitesFixture):
    def test_red_names_ignores_gate_headings_in_module_output(self) -> None:
        module = "hooks/test_first.py"
        transcript = dedent(f"""\
            --- fixture/test_first.py exit=1 ---
              fixture first failure
            --- end module failure ---
            fixture: RED 0.01s
            --- fixture/test_first.py rerun alone exit=1 ---
              fixture first failure
            --- {module} passed on rerun alone; first run exit=1 ---
            """)
        self.write(self.checkout / "scripts" / module, dedent(f"""\
            import unittest

            class Red(unittest.TestCase):
                def test_red(self):
                    print({transcript!r}, end="")
                    self.fail("fixture failure")
            """))

        with mock.patch.dict(os.environ, self.environment), redirect_stdout(io.StringIO()) as output:
            run = gate.run_suites(self.checkout, machine=gate.WholeMachine())

        self.assertFalse(run.passed, output.getvalue())
        names = frozenset({module})
        self.assertEqual(checkpoint_gate.red_names(GATE, output.getvalue()), names)
        self.assertEqual(checkpoint_gate.gate_rerun_red(GATE, output.getvalue()), frozenset())
        self.assertTrue(checkpoint_gate.batch_probe_reproduced(GATE, output.getvalue(), names))

    def test_configured_merge_commands_probe_on_the_gate_targets(self) -> None:
        self.check_configured_merge_commands(under_parent=False)

    def test_configured_merge_commands_probe_under_the_parent_reservation(self) -> None:
        self.check_configured_merge_commands(under_parent=True)

    def test_serial_and_batch_gates_refuse_a_busy_output(self) -> None:
        environment = self.probe_environment()
        config = self.state / "probe-config"
        _ = shutil.copytree(environment["CONF_DIR"], config)
        home = self.state / "probe-home"
        home.mkdir()
        module = "hooks/test_first.py"
        write_gate(self.checkout, GATE, 0)
        write_gate(self.main, (*GATE, "--module", module), 0)
        pinned_main = self.commit(self.main, "Add the gate environment fixture")
        with (mock.patch.dict(os.environ, environment, clear=True),
              build_folders.independent_publications()):
            output = build_folders.build_root() / "probe-output"
            command = ["env", f"HOME={home}", f"CONF_DIR={config}", f"COPIES_STEP_OUTPUT={output}", *GATE]
            step = checkpoint_gate.CheckpointTestStep("merge test 1", command, self.checkout)
            red = checkpoint_gate.RedStep(step, frozenset({module}))
            batch = self.make_probe_batch(red, pinned_main)
            with build_folders.hold_path_changes((output,)), build_folders.independent_publications():
                result = checkpoint_gate.run_test_command(command, self.checkout)
                self.assertEqual(result.returncode, GATE_PRELAUNCH_REFUSED_STATUS)
                self.assertIn("publication name is held", result.stderr)
                with self.assertRaises(checkpoint_gate.Stop) as blocked:
                    _ = merge_checkpoint.run_batch_probes(batch, ("",))
                self.assertIn(f"Gate status {GATE_PRELAUNCH_REFUSED_STATUS}", blocked.exception.detail)
                self.assertIn("publication name is held", batch.log.read_text())
            result = checkpoint_gate.run_test_command(command, self.checkout)
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            write_process(self.state, 42, start="123")
            process = self.state / "42"
            argv = checkpoint_gate.gate_step_command(command, self.checkout, ())
            _ = (process / "cmdline").write_text("\0".join(("python3", *argv[1:])) + "\0")
            self.assertEqual(gate_job_from_process("gate", process, start_time="123"), StepJob("test-all"))
            try:
                result, = merge_checkpoint.run_batch_probes(batch, ("",))
            except checkpoint_gate.Stop as error:
                self.fail(f"{error.detail}\n{batch.log.read_text()}")
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            self.assertEqual(os.environ["HOME"], environment["HOME"])
            self.assertEqual(os.environ["CONF_DIR"], environment["CONF_DIR"])

    def test_gate_child_reads_relative_configuration_from_its_checkout(self) -> None:
        environment = self.probe_environment()
        environment["CONF_DIR"] = os.path.relpath(environment["CONF_DIR"])
        home = self.state / "child-home"
        home.mkdir()
        module = "hooks/test_first.py"
        for folder, gate in ((self.checkout, GATE), (self.main, (*GATE, "--module", module))):
            write_gate(folder, gate, 0)
            (folder / "fixture-config").mkdir()
            _ = (folder / "fixture-config/value").write_text("child")
            for name in ("build_admission.conf", "build_targets.conf", "mac_linux.conf"):
                _ = shutil.copyfile(Path(environment["CONF_DIR"]) / name, folder / "fixture-config" / name)
            script = folder / GATE[1]
            checks = dedent(f"""\
                from pathlib import Path
                assert os.environ["HOME"] == {str(home)!r}
                assert (Path(os.environ["CONF_DIR"]) / "value").read_text() == "child"
                """)
            _ = script.write_text(script.read_text().replace("assert sys.argv", checks + "assert sys.argv"))
        pinned_main = self.commit(self.main, "Read the relative gate configuration")
        command = ["env", "CONF_DIR=fixture-config", f"HOME={home}", *GATE]
        step = checkpoint_gate.CheckpointTestStep("merge test 1", command, self.checkout)
        batch = self.make_probe_batch(checkpoint_gate.RedStep(step, frozenset({module})), pinned_main)
        with mock.patch.dict(os.environ, environment, clear=True), build_folders.independent_publications():
            serial = checkpoint_gate.run_test_command(command, self.checkout)
            self.assertEqual(serial.returncode, 0, serial.stdout + serial.stderr)
            probe, = merge_checkpoint.run_batch_probes(batch, ("",))
            self.assertEqual(probe.returncode, 0, probe.stdout + probe.stderr)

    def test_command_assignments_cannot_replace_the_gate_placement(self) -> None:
        environment = self.probe_environment()
        write_gate(self.checkout, GATE, 0)
        script = self.checkout / GATE[1]
        keys = dict(zip(copies.CALLER_PLACEMENT_VARIABLES, ("wrong-file", "wrong-episode", "wrong-sidecar"), strict=True))
        checks = dedent(f"""\
            from pathlib import Path
            assignment = Path(os.environ["BUILDLOG_PLACEMENT_FILE"]).read_text()
            assert os.environ["BUILDLOG_PLACEMENT_EPISODE"] in assignment
            for key, wrong in {keys!r}.items():
                assert os.environ.get(key) != wrong
            """)
        _ = script.write_text(script.read_text().replace("raise SystemExit(0)\n", checks + "raise SystemExit(0)\n"))
        command = ["env", *(f"{key}={value}" for key, value in keys.items()), *GATE]
        with mock.patch.dict(os.environ, environment, clear=True), build_folders.independent_publications():
            result = checkpoint_gate.run_test_command(command, self.checkout)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

    def test_gate_uses_the_host_registry_and_the_host_build_root(self) -> None:
        # List 2576: a command config cannot change the placement of its own gate.
        environment = self.probe_environment()
        host_config = Path(environment["CONF_DIR"])
        _ = write_config_fixture(host_config / "build_folders.conf", "repo_word.origin=claude\n")
        command_config = self.state / "command-config"
        _ = shutil.copytree(host_config, command_config)
        _ = write_config_fixture(host_config / "build_targets.conf", "targets=natedev\n")
        _ = write_config_fixture(command_config / "build_targets.conf", "targets=mac-linux\n")
        _ = write_config_fixture(command_config / "build_folders.conf",
                                 f"roots.build={self.state / 'other-build'}\nroots.build.natedev={self.state / 'other-build'}\n")
        write_gate(self.checkout, GATE, 0)
        command = ["env", f"CONF_DIR={command_config}", *GATE]
        with mock.patch.dict(os.environ, environment, clear=True), build_folders.independent_publications():
            self.assertEqual(checkpoint_gate.checkpoint_gate_targets(command, self.checkout), ("natedev",))
            output = build_folders.build_root() / "gate-output"
            command.insert(2, f"COPIES_STEP_OUTPUT={output}")
            with build_folders.hold_path_changes((output,)), build_folders.independent_publications():
                blocked = checkpoint_gate.run_test_command(command, self.checkout)
                self.assertEqual(blocked.returncode, GATE_PRELAUNCH_REFUSED_STATUS, blocked.stderr)
                self.assertIn("publication name is held", blocked.stderr)
            result = checkpoint_gate.run_test_command(command, self.checkout)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

    def test_invalid_publication_path_returns_placement_refusal(self) -> None:
        environment = {**self.probe_environment(), "SCRATCH_ROOT": str(self.state)}
        with mock.patch.dict(os.environ, environment, clear=True), build_folders.independent_publications():
            parent = self.state / "not-a-folder"
            parent.touch()
            output = parent / "output"
            command = ["env", f"COPIES_STEP_OUTPUT={output}", *GATE]
            step = checkpoint_gate.CheckpointTestStep("merge test 1", command, self.checkout)
            batch = self.make_probe_batch(checkpoint_gate.RedStep(step, frozenset({"hooks/test_first.py"})), self.base)
            result = checkpoint_gate.run_test_command(command, self.checkout)
            self.assertEqual(result.returncode, GATE_PRELAUNCH_REFUSED_STATUS, result.stderr)
            self.assertIn(parent.name, result.stderr)
            with self.assertRaises(checkpoint_gate.Stop) as blocked:
                _ = merge_checkpoint.run_batch_probes(batch, ("",))
            self.assertEqual(blocked.exception.state, "blocked")
            self.assertIn(f"status {GATE_PRELAUNCH_REFUSED_STATUS}", blocked.exception.detail)
            self.assertIn(parent.name, batch.log.read_text())

    def probe_environment(self) -> dict[str, str]:
        with isolated_staff_file(Path(self.environment["STAFF_FILE"]), self.environment):
            owner = fixture_member("showrunner", name="probe-owner")
        environment = {**self.environment, "CODEX_THREAD_ID": "", "CLAUDE_CODE_SESSION_ID": owner.current_session}
        for key in (admission_client.RESERVED_STEP_ENV, "BUILDLOG_PLACEMENT_FILE", "BUILDLOG_PLACEMENT_EPISODE"):
            _ = environment.pop(key, None)
        # The configuration names the gate targets for the Claude checkout; no caller word names them (L2602 part a).
        _ = write_config_fixture(Path(environment["CONF_DIR"]) / "build_folders.conf", "repo_word.origin=claude\n")
        _ = write_config_fixture(Path(environment["CONF_DIR"]) / "build_targets.conf",
                                 "targets=natedev,mac-linux\n")
        return environment

    def make_probe_batch(self, red: checkpoint_gate.RedStep, pinned_main: str) -> merge_checkpoint.BatchRed:
        log = self.state / "probe.log"
        production = ProductionDocument(self.quiet_production, "fixture", "integration", self.checkout,
                                        log, ZoneInfo("UTC"))
        record = merge_checkpoint.BatchResumeRecord(self.state / "batch", (), ())
        gate_run = merge_checkpoint.BatchGateRun(production, self.base, self.base, self.base, record)
        failure = checkpoint_gate.RedCheckpointTests("red fixture", "red fixture", (red,))
        return merge_checkpoint.BatchRed(failure, (), gate_run, pinned_main, log, {})

    def test_merge_children_receive_the_main_gate_mark(self) -> None:
        observed = self.state / "gate-origins"
        self.write(self.checkout / GATE[1], dedent(f"""\
            import os, sys
            from pathlib import Path
            observed = Path({str(observed)!r})
            with observed.open("a") as output:
                print(os.getenv({checkpoint_gate.MAIN_GATE_ENV!r}, "unmarked"), file=output)
            if os.getenv("RETRY_FIXTURE") and "--module" not in sys.argv:
                print({RED_OUTPUT.replace("known_flake", "hooks/test_first.py")!r})
                raise SystemExit(1)
            """))
        tip = self.commit(self.checkout, "gate fixture")
        log = self.state / "merge.log"
        production = ProductionDocument(self.quiet_production, "quiet", "integration", self.checkout,
                                        self.state / "production.log", ZoneInfo("UTC"))
        command = ("env", "RETRY_FIXTURE=1", *GATE)
        step = checkpoint_gate.CheckpointTestStep("merge test 1", list(GATE), self.checkout)
        red = checkpoint_gate.RedStep(step, frozenset({"hooks/test_first.py"}))
        with mock.patch.dict(os.environ, self.probe_environment(), clear=True):
            _ = os.environ.pop(checkpoint_gate.MAIN_GATE_ENV, None)
            for case in ("checkpoint and retry", "base", "batch", "group", "pinned main", "batch probe"):
                with self.subTest(case=case):
                    self.write(observed, "")
                    if case == "checkpoint and retry":
                        _ = merge_checkpoint.run_checkpoint_tests(
                            production, (), (command,), frozenset(), red.names, log, tip, self.base,
                            checkpoint=tip, base_tip="")
                    elif case == "base":
                        failure = checkpoint_gate.RedCheckpointTests("fixture", "fixture", (red,))
                        _ = merge_checkpoint.base_red_check(production, failure, log, tip, (), (GATE,), None,
                                                            checkpoint=tip, tested_tip=tip)
                    elif case == "batch":
                        owner = next(row for row in staff.find(kind="showrunner") if row.name == "probe-owner")
                        unit = merge_checkpoint.Unit("fixture", self.root / "plan", self.unit, "unit-phase", owner.id)
                        request = merge_checkpoint.MergeRequest._make([None] * len(merge_checkpoint.MergeRequest._fields))
                        request = request._replace(production=production.for_owner(owner), unit=unit, phase="l1",
                            commit=tip, staff_parent=merge_checkpoint.StaffParentIsDestination(), list_item="L1",
                            merge_tests=(GATE,), flakes=frozenset(), flaky_tests=frozenset())
                        record = merge_checkpoint.BatchResumeRecord(self.state / "batch", (), ())
                        rollback = merge_checkpoint.BatchGateRun(production, self.base, tip, self.base, record)
                        _ = merge_checkpoint.run_batch_tests(request, (), (request,), lambda row: (), log, rollback)
                    elif case == "batch probe":
                        batch = self.make_probe_batch(red, tip)
                        probe, = merge_checkpoint.run_batch_probes(batch, ("",))
                        self.assertEqual(probe.returncode, 0, probe.stdout + probe.stderr)
                    else:
                        run = (merge_bisect.Run(merge_bisect.Purpose.MAIN, tip, ()) if case == "pinned main"
                               else merge_bisect.Run(merge_bisect.Purpose.BISECT, tip, (self.checkpoint,)))
                        result = merge_checkpoint.run_tree(run, frozenset(), self.checkout, merge_tests=(GATE,), log=log)
                        self.assertIsInstance(result, merge_bisect.GateResult)
                    self.assertEqual(observed.read_text().splitlines(),
                                     ["1", "1"] if case == "checkpoint and retry" else ["1"], log.read_text())

    def test_parent_only_interrupt_reaps_the_probe_gate_and_releases_the_copy(self) -> None:
        pid_file = self.state / "probe-gate-pid"
        self.write(self.main / GATE[1], dedent(f"""\
            import os
            from pathlib import Path
            import signal

            with os.fdopen(int(os.environ[{copies.PREPARED_GATE_FD!r}]), "rb") as handoff:
                assert handoff.read(32) == f"{{os.getpid()}}\\n".encode("ascii")
            Path({str(pid_file)!r}).write_text(str(os.getpid()))
            os.kill({os.getpid()}, signal.SIGINT)
            signal.pause()
            """))
        pinned_main = self.commit(self.main, "interrupt fixture on pinned main")
        step = checkpoint_gate.CheckpointTestStep("merge test 1", list(GATE), self.checkout)
        red = checkpoint_gate.RedStep(step, frozenset({"hooks/test_first.py"}))
        batch = self.make_probe_batch(red, pinned_main)
        with mock.patch.dict(os.environ, self.probe_environment(), clear=True):
            try:
                with self.assertRaises(KeyboardInterrupt):
                    _ = merge_checkpoint.run_batch_probes(batch, ("",))
                self.assertEqual(list(build_folders.held_folder_leases()), [])
                self.assert_process_stopped(int(pid_file.read_text()))
                self.assert_gate_released()
            finally:
                if pid_file.exists():
                    with suppress(ProcessLookupError):
                        signal_descendant(int(pid_file.read_text()), signal.SIGTERM)

    def check_configured_merge_commands(self, *, under_parent: bool) -> None:
        base = ("", "base")
        checkpoint = (self.checkpoint, "checkpoint\n")
        configured = (
            ("env HERDR_BIN=/nonexistent/herdr python3 ~/.claude/scripts/production/gate.py", (base,)),
            ("env HERDR_BIN=/nonexistent/herdr ~/.claude/scripts/lib/py ~/.claude/scripts/production/gate.py", (base, checkpoint)),
            ("~/.claude/scripts/lib/py ~/.claude/scripts/production/gate.py", (checkpoint,)),
        )
        install = Path(self.environment["HOME"]) / ".claude"
        install.mkdir()
        (install / "scripts").symlink_to(Path(__file__).resolve().parents[1], target_is_directory=True)
        module = "hooks/test_first.py"
        fixture_module = self.main / "scripts" / module
        with fixture_module.open("a", encoding="utf-8") as source:
            _ = source.write(dedent("""\
                row = Path.cwd() / "unit.txt"
                (state / "probe-input").write_text(row.read_text() if row.exists() else "base")
                """))
        pinned_main = self.commit(self.main, "probe fixture on pinned main")
        observed = self.state / "probe-input"
        admission = self.admission.server
        previous = admission.reply_filter
        handle_request = admission.handle_request
        requests: list[admission_wire.PlacementRequest] = []
        parent_confirmations: list[str] = []
        expected_parent_confirmations: list[str] = []
        grants: list[admission_protocol.Reply] = []

        def observe_request(
            request: admission_protocol.Request,
            connection: admission_service.Connection | admission_service.NoConnection = admission_service.NO_CONNECTION,
        ) -> list[admission_protocol.Reply]:
            if isinstance(request, admission_wire.PlacementRequest):
                requests.append(request)
            if isinstance(request, admission_wire.ParentGateTargets):
                with mock.patch.object(self.admission.proc, "processes", side_effect=memory_admit.process_table):
                    replies = handle_request(request, connection)
                if replies == [admission_wire.Ok()]:
                    parent_confirmations.append(request.reservation)
                return replies
            return handle_request(request, connection)

        def observe(reply: admission_protocol.Reply) -> admission_protocol.Reply:
            if isinstance(reply, (admission_protocol.Admitted, admission_protocol.LocalPlacementGranted,
                                  admission_protocol.Assignment)):
                grants.append(reply)
            return previous(reply)

        with (mock.patch.dict(os.environ, self.probe_environment(), clear=True),
              mock.patch.object(admission, "reply_filter", side_effect=observe),
              mock.patch.object(admission, "handle_request", side_effect=observe_request),
              ExitStack() as reservation):
            if under_parent:
                parent = reservation.enter_context(first_step.admitted_run(GATE, self.checkout, targets=placement.GateTargets(("natedev",), ())))
                owned = parent.grant
                assert isinstance(owned, first_step.OwnedGatePlacement)
                placed = owned.grant
                assert isinstance(placed, admission_protocol.LocalPlacementGranted)
                expected_parent_confirmations.append(placed.grant.reservation)
                environment = dict(os.environ)
                gate.LocalGateAssignment(placed.grant, placed.assignment.owner,
                                         self.state / "parent.cgroup").mark_children(environment)
                _ = cast(object, reservation.enter_context(mock.patch.dict(os.environ, environment)))
                self.assertEqual(grants, [placed])
                expected_request = replace(owned.request, code_version=admission_client.LOADED_ADMISSION_CODE_VERSION)
                self.assertEqual(requests, [expected_request])
                grants.clear()
                requests.clear()
            for prefix, revisions in configured:
                field = f"- **Merge tests:** `{prefix} --checkout . --tests-only`"
                command, = merge_checkpoint.parse_merge_tests([field], self.checkout)
                step = checkpoint_gate.CheckpointTestStep("merge test 1", list(command), self.checkout)
                red = checkpoint_gate.RedStep(step, frozenset({module}))
                probe = checkpoint_gate.batch_module_command(red, self.checkout, self.checkout)
                self.assertEqual(probe, [*command, "--module", module])
                batch = self.make_probe_batch(red, pinned_main)
                for row, expected in revisions:
                    with self.subTest(prefix=prefix, row=row):
                        observed.unlink(missing_ok=True)
                        result, = merge_checkpoint.run_batch_probes(batch, (row,))
                        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                        self.assertEqual(observed.read_text(), expected)
                        self.assertEqual(parent_confirmations, expected_parent_confirmations)
                        parent_confirmations.clear()
                        if under_parent:
                            self.assertEqual(requests, [])
                            self.assertEqual(grants, [])
                        else:
                            self.assertTrue(requests)
                            for request in requests:
                                # The probe places like a checkpoint gate step: it asks for the caller's targets.
                                self.assertEqual(request.route, target_config.ANY_ELIGIBLE_TARGET)
                                self.assertEqual(request.identity.run_kind, placement.MERGE_TEST_RUN)
                                gate_targets = request.identity.gate_targets
                                assert gate_targets is not None
                                self.assertEqual(gate_targets.names, ("natedev", "mac-linux"))
                            self.assertEqual(len(grants), 1)
                            grant = grants[0]
                            self.assertIsInstance(grant, admission_wire.LocalPlacementGranted)
                            assert isinstance(grant, admission_wire.LocalPlacementGranted)
                            self.assertEqual(grant.assignment.destination.target, "natedev")
                            self.assert_gate_released()
                            requests.clear()
                            grants.clear()
                        self.assertEqual(list(build_folders.held_folder_leases()), [])
            slot, = build_folders.numbered_copy_records()
            self.assertIsInstance(slot, build_folders.NumberedCopySource)
            assert isinstance(slot, build_folders.NumberedCopySource)
            self.assertEqual(slot.commit, pinned_main)
            self.assertEqual(slot.source, self.checkout)
        self.assert_gate_released()
        log = self.state / "probe.log"
        self.assertEqual(log.read_text().count("PROBE_EXIT=0\n"), 4)
        self.assertEqual([event["module"] for event in self.module_events() if event["event"] == "start"],
                         ["test_first.py"] * 4)


@final
class GatePlacementFixture:
    def __init__(self, case: unittest.TestCase) -> None:
        self.case = case
        root = Path(case.enterContext(tempfile.TemporaryDirectory()))
        self.production = ProductionDocument(root / "production.md", "fixture", "merge", root,
                                             root / "production.log", ZoneInfo("UTC"))
        self.log = root / "test.log"
        self.assignment_file = root / "assignment.json"
        self.report_file = self.assignment_file.with_suffix(".json.claim-failure")
        self.step = checkpoint_gate.CheckpointTestStep("merge test 1", COMMAND, root)
        scope = RepositoryScope("fixture")
        guest = placement.PlacementDestination("ssh", "mac-linux", "fixture-mac", scope)
        local = placement.PlacementDestination("local", "natedev", "fixture-dev", scope)
        owner = placement.SubmittingOwner("fixture-dev", 123, "456")
        source = execution_identity.SourceKeyKnown("fixture-source")
        session = NoOwningSession()
        self.guest = placement.PlacementAssignment("episode", "guest-attempt", guest, source, owner, session, 12.5)
        local_assignment = replace(self.guest, destination=local, attempt="local-attempt")
        self.local = admission_wire.LocalPlacementGranted(local_assignment,
            admission_wire.Admitted("reservation", 1, "fixture", "", "", {}))
        self.request = admission_wire.PlacementRequest(self.guest.episode, owner, self.guest.since,
            admission_records.ProgramProfile("gate", str(root), str(root),
                admission_records.HistoryPeakSizing(1, admission_records.FirstProgramPeak(1), 0.0)),
            placement.PlacementConstraints(source, tuple(COMMAND), str(root), "", session,
                (placement.PlacementCandidate(guest), placement.PlacementCandidate(local))))
        self.refusal = admission_wire.ClaimFailure("failure-id", self.guest, REASON)
        admission_wire.write_assignment(self.assignment_file, admission_wire.Assignment(self.guest))
        self.report_failure = case.enterContext(mock.patch.object(admission_client, "claim_failure",
            return_value=admission_wire.DispatchStatus(self.guest, placement.ClosedAssignment(REASON),
                placement.PermissionAvailable(), retry=placement.RetryAt(13.0))))
        self.place_again = mock.Mock(side_effect=self.install_local_assignment)

    def install_local_assignment(self, request: admission_wire.PlacementRequest) -> None:
        self.case.assertEqual(request, self.request)
        self.report_failure.assert_called_once_with(self.refusal)
        admission_wire.write_assignment(self.assignment_file, self.local)

    def run_step(self, child: mock.Mock, *, retry_failed_steps: bool = False) -> str:
        def run(command: list[str], folder: Path, *, merge_head: str) -> subprocess.CompletedProcess[str]:
            self.case.assertEqual(merge_head, "")
            return first_step.run_gate_with_placement(
                lambda: cast("subprocess.CompletedProcess[str]", child(command, folder)),
                self.assignment_file, self.request, self.place_again)

        with mock.patch.object(checkpoint_gate, "run_test_command", side_effect=run):
            return checkpoint_gate.run_test_steps(self.production, [self.step], frozenset(),
                frozenset({"known_flake"}), self.log, retry_failed_steps=retry_failed_steps)

    def refuse_guest(self) -> subprocess.CompletedProcess[str]:
        _ = self.report_file.write_text(admission_wire.encode_request(self.refusal))
        return subprocess.CompletedProcess(COMMAND, 79, RED_OUTPUT, "")

    def run_gate_step(self, command: list[str], folder: Path, *, merge_head: str) -> subprocess.CompletedProcess[str]:
        self.case.assertEqual(merge_head, "")
        return run_gate_step(self.case, ["gate-step", "--repo", str(folder), "--", *command])


@final
class CheckpointGatePlacementTests(unittest.TestCase):
    def check_exit_status(self, status: int, *, retry_failed_steps: bool, output: str = RED_OUTPUT,
                          merge_head: str = "merged-tip") -> None:
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        production = ProductionDocument(root / "production.md", "fixture", "merge", root,
                                        root / "production.log", ZoneInfo("UTC"))
        log = root / "test.log"
        command = ["env", "HERDR_BIN=/nonexistent/herdr", *GATE]
        step = checkpoint_gate.CheckpointTestStep("merge test 1", command, root)

        with (mock.patch.object(first_step, "gate_targets", return_value=placement.GateTargets((), ())),
              mock.patch.object(subprocess, "run",
                                return_value=subprocess.CompletedProcess(command, status, output, "")) as child,
              self.assertRaises(checkpoint_gate.Stop) as stopped):
            _ = checkpoint_gate.run_test_steps(production, [step], frozenset(), frozenset({"known_flake"}), log,
                                               retry_failed_steps=retry_failed_steps, merge_head=merge_head)
        child.assert_called_once()
        if status in (0, 1):
            assert isinstance(stopped.exception, checkpoint_gate.RedCheckpointTests)
            self.assertEqual(stopped.exception.red, (checkpoint_gate.RedStep(step, frozenset({"lib/test_infrastructure.py"})),))
        else:
            self.assertEqual(stopped.exception.state, "blocked")
            self.assertIn(f"status {status}", stopped.exception.detail)
            self.assertIn(str(log), stopped.exception.detail)
            logged = log.read_text()
            self.assertIn(f"merge_test_1_EXIT={status}", logged)
            self.assertNotIn("RERUN", logged)
            self.assertNotIn("BASE", logged)
        self.assertFalse(production.log.exists())

    def test_silent_guest_requests_placement_again_at_original_queue_time(self) -> None:
        fixture = GatePlacementFixture(self)

        def run(command: list[str], folder: Path) -> subprocess.CompletedProcess[str]:
            self.assertEqual((command, folder), (COMMAND, fixture.step.folder))
            if admission_wire.read_assignment(fixture.assignment_file).assignment == fixture.guest:
                return fixture.refuse_guest()
            self.assertEqual(admission_wire.read_assignment(fixture.assignment_file), fixture.local)
            return subprocess.CompletedProcess(command, 0, "", "")

        invoked = mock.Mock(side_effect=run)
        with (mock.patch.object(checkpoint_gate, "report", wraps=checkpoint_gate.report) as report,
              redirect_stdout(io.StringIO()) as output):
            detail = fixture.run_step(invoked)
        self.assertEqual(detail, fixture.step.label)
        self.assertEqual(invoked.call_count, 2)
        fixture.report_failure.assert_called_once_with(fixture.refusal)
        fixture.place_again.assert_called_once_with(fixture.request)
        # gate-step prints the retry line into the gate output.
        self.assertIn("placement: retry — fixture-mac (mac-linux) did not answer.", output.getvalue())
        self.assertIn("0 red", str(report.call_args_list))

    def test_silent_guest_after_its_consume_requests_placement_again(self) -> None:
        # The guest gate consumed its launch permission, then took no run.
        fixture = GatePlacementFixture(self)
        fixture.report_failure.return_value = admission_wire.DispatchStatus(fixture.guest,
            placement.CurrentAssignment(), placement.PermissionConsumed(12.0), retry=placement.RetryAt(13.0))
        run = mock.Mock(side_effect=[fixture.refuse_guest(), subprocess.CompletedProcess(COMMAND, 0, "", "")])
        with redirect_stdout(io.StringIO()) as output:
            def replace_assignment(request: admission_wire.PlacementRequest) -> None:
                self.assertIn(f"waiting for Mac Linux to confirm the end of attempt {fixture.guest.attempt}\n",
                              output.getvalue())
                fixture.install_local_assignment(request)

            fixture.place_again.side_effect = replace_assignment
            detail = fixture.run_step(run)
        self.assertEqual(detail, fixture.step.label)
        self.assertEqual(run.call_count, 2)
        fixture.place_again.assert_called_once_with(fixture.request)

    def test_silent_guest_blocks_the_checkpoint_without_a_retry(self) -> None:
        self.check_exit_status(GATE_PRELAUNCH_REFUSED_STATUS, retry_failed_steps=True)

    def test_unknown_guest_result_blocks_the_checkpoint_without_a_retry(self) -> None:
        self.check_exit_status(GATE_UNSETTLED_LAUNCH_STATUS, retry_failed_steps=True)

    def test_aws_machine_failure_blocks_both_checkpoint_types_without_a_red_result(self) -> None:
        for head in ("", "merged-tip"):
            with self.subTest(merge_head=head):
                self.check_exit_status(GATE_MACHINE_FAILURE_STATUS, retry_failed_steps=True, merge_head=head)

    def test_prepared_checkpoint_uses_the_replacement_gate_verdict(self) -> None:
        fixture = GatePlacementFixture(self)
        aws = replace(fixture.guest, attempt="aws-attempt",
                      destination=replace(fixture.guest.destination, provider="scaler", target="claude-aws"))
        folder = fixture.step.folder
        request = replace(fixture.request, constraints=replace(fixture.request.constraints,
            candidates=(placement.PlacementCandidate(aws.destination), *fixture.request.constraints.candidates[1:])))
        initial = admission_wire.Assignment(aws)
        red = "lib/test_gate.py"
        write_gate(folder, COMMAND, GATE_MACHINE_FAILURE_STATUS, "The AWS machine lost its verdict.\n")

        def grant(placed: admission_wire.PlacementRequest) -> admission_wire.Assignment | admission_wire.LocalPlacementGranted:
            self.assertEqual(placed, request)
            if place.call_count == 1:
                return initial
            self.assertEqual(admission_wire.read_assignment(fixture.assignment_file), initial)
            settlement.assert_called_once_with(admission_wire.SettlementRequest(aws))
            write_gate(folder, COMMAND, 1, f"--- {red} exit=1 ---\n")
            return fixture.local

        def supervise(argv: list[str], checkout: Path, locks: tuple[int, ...]) -> subprocess.CompletedProcess[str]:
            self.assertEqual(checkout, folder)
            self.assertEqual(locks, ())
            return run_gate_step(self, argv[2:], starts=2)

        with (PlacementFixture(), mock.patch.dict(os.environ),
              mock.patch.object(first_step, "gate_targets", return_value=placement.GateTargets(("claude-aws", "natedev"), ())),
              mock.patch.object(first_step, "_gate_request", return_value=request),
              mock.patch.object(build_folders, "tool_folder", return_value=nullcontext(folder)),
              mock.patch.object(admission_client, "request_settlement") as settlement,
              mock.patch.object(first_step, "_placement_grant", side_effect=grant) as place,
              mock.patch.object(admission_client, "cancel_placement", return_value=admission_wire.Ok()),
              mock.patch.object(checkpoint_gate, "run_gate_step_command", side_effect=supervise)):
            _ = os.environ.pop("BUILDLOG_PLACEMENT_FILE", None)
            result = checkpoint_gate.run_test_command(COMMAND, folder)
        self.assertEqual(place.call_args_list, [mock.call(request)] * 2)
        self.assertEqual(result.returncode, 1)
        self.assertEqual(checkpoint_gate.red_names(COMMAND, result.stderr), frozenset({red}))

    def test_silent_guest_output_does_not_select_a_flaky_test(self) -> None:
        fixture = GatePlacementFixture(self)
        run = mock.Mock(side_effect=[fixture.refuse_guest(), subprocess.CompletedProcess(COMMAND, 0, "", "")])
        detail = fixture.run_step(run, retry_failed_steps=True)
        self.assertEqual(detail, fixture.step.label)
        self.assertEqual(run.call_args_list, [mock.call(COMMAND, fixture.step.folder)] * 2)
        self.assertFalse(fixture.production.log.exists())
        self.assertNotIn("RERUN", fixture.log.read_text())

    def test_red_after_launch_keeps_only_the_real_red_module(self) -> None:
        fixture = GatePlacementFixture(self)
        red = "lib/test_gate.py"
        run = mock.Mock(side_effect=[fixture.refuse_guest(), subprocess.CompletedProcess(COMMAND, 1, f"--- {red} exit=1 ---\n", "")])
        with self.assertRaises(checkpoint_gate.RedCheckpointTests) as stopped:
            _ = fixture.run_step(run)
        self.assertEqual(stopped.exception.red, (checkpoint_gate.RedStep(fixture.step, frozenset({red})),))
        self.assertEqual(run.call_count, 2)
        fixture.report_failure.assert_called_once_with(fixture.refusal)

    def test_exit_80_blocks_checkpoint_without_rerun(self) -> None:
        fixture = GatePlacementFixture(self)
        result = subprocess.CompletedProcess(COMMAND, GATE_UNSETTLED_LAUNCH_STATUS, "", "settlement pending")
        with (mock.patch.object(checkpoint_gate, "run_test_command", return_value=result) as run,
              self.assertRaises(checkpoint_gate.Stop) as stopped):
            _ = checkpoint_gate.run_test_steps(fixture.production, [fixture.step], frozenset(),
                                               frozenset(), fixture.log)
        self.assertEqual(stopped.exception.state, "blocked")
        self.assertIn("settlement", stopped.exception.detail)
        run.assert_called_once_with(COMMAND, fixture.step.folder, merge_head="")

    def test_queue_loss_during_replacement_preserves_exit_79(self) -> None:
        fixture = GatePlacementFixture(self)
        _ = fixture.refuse_guest()
        write_gate(fixture.step.folder, COMMAND, GATE_PRELAUNCH_REFUSED_STATUS)

        @contextmanager
        def tool_folder(_tool: str) -> Generator[Path]:
            try:
                yield fixture.step.folder
            finally:
                raise OSError("fixture folder cleanup failed")

        def run(command: list[str], folder: Path, *, merge_head: str) -> subprocess.CompletedProcess[str]:
            result = fixture.run_gate_step(command, folder, merge_head=merge_head)
            self.assertEqual(result.returncode, GATE_PRELAUNCH_REFUSED_STATUS, result.stderr)
            return result

        with (PlacementFixture(), mock.patch.dict(os.environ),
              mock.patch.object(first_step, "gate_targets", return_value=placement.GateTargets(("mac-linux",), ())),
              mock.patch.object(first_step, "_gate_request", return_value=fixture.request),
              mock.patch.object(admission_records, "process_start_time", return_value="456"),
              mock.patch.object(build_folders, "tool_folder", side_effect=tool_folder),
              mock.patch.object(admission_client, "_connect", side_effect=FileNotFoundError("fixture socket is gone")),
              mock.patch.object(admission_client, "acquire_placement",
                  return_value=admission_wire.Assignment(fixture.guest)) as acquire,
              mock.patch.object(checkpoint_gate, "run_test_command", side_effect=run) as runner,
              redirect_stdout(io.StringIO())):
            _ = os.environ.pop("BUILDLOG_PLACEMENT_FILE", None)
            with self.assertRaises(checkpoint_gate.Stop) as stopped:
                _ = checkpoint_gate.run_test_steps(fixture.production, [fixture.step], frozenset(), frozenset(), fixture.log)
        self.assertEqual(stopped.exception.state, "blocked")
        fixture.report_failure.assert_not_called()
        acquire.assert_called_once_with(fixture.request)
        runner.assert_called_once_with(COMMAND, fixture.step.folder, merge_head="")
        output = fixture.log.read_text()
        self.assertIn("Gate cleanup failed. no socket", output)
        self.assertIn("Gate cleanup failed. fixture folder cleanup failed", output)
        self.assertIn("merge_test_1_EXIT=79", output)
        self.assertNotIn("RERUN", output)

    def test_queue_loss_after_guest_exit_80_preserves_checkpoint_settlement(self) -> None:
        fixture = GatePlacementFixture(self)
        write_gate(fixture.step.folder, COMMAND, GATE_UNSETTLED_LAUNCH_STATUS, "guest end unproven\n")

        @contextmanager
        def tool_folder(_tool: str) -> Generator[Path]:
            try:
                yield fixture.step.folder
            finally:
                raise OSError("fixture folder cleanup failed")

        with (PlacementFixture(),
              mock.patch.dict(os.environ, {"BUILDLOG_PLACEMENT_FILE": ""}, clear=False),
              mock.patch.object(first_step, "gate_targets", return_value=placement.GateTargets(("mac-linux",), ())),
              mock.patch.object(first_step, "_gate_request", return_value=fixture.request),
              mock.patch.object(first_step, "_placement_grant", return_value=admission_wire.Assignment(fixture.guest)) as place,
              mock.patch.object(admission_records, "process_start_time", return_value="456"),
              mock.patch.object(build_folders, "tool_folder", side_effect=tool_folder),
              mock.patch.object(admission_client, "_connect", side_effect=FileNotFoundError("fixture socket is gone")) as connect,
              mock.patch.object(checkpoint_gate, "run_test_command", side_effect=fixture.run_gate_step) as runner):
            del os.environ["BUILDLOG_PLACEMENT_FILE"]
            with self.assertRaises(checkpoint_gate.Stop) as stopped:
                _ = checkpoint_gate.run_test_steps(fixture.production, [fixture.step], frozenset(),
                                                   frozenset(), fixture.log)
        self.assertEqual(stopped.exception.state, "blocked")
        self.assertIn("launch settlement", stopped.exception.detail)
        place.assert_called_once_with(fixture.request)
        connect.assert_called_once()
        runner.assert_called_once_with(COMMAND, fixture.step.folder, merge_head="")
        output = fixture.log.read_text()
        self.assertIn("guest end unproven", output)
        self.assertIn("Gate cleanup failed. no socket", output)
        self.assertIn("Gate cleanup failed. fixture folder cleanup failed", output)
        self.assertIn("merge_test_1_EXIT=80", output)
        self.assertNotIn("RERUN", output)

    def test_unsettled_attempt_blocks_another_launch(self) -> None:
        fixture = GatePlacementFixture(self)
        fixture.report_failure.return_value = admission_wire.DispatchStatus(fixture.guest, placement.CurrentAssignment(),
                                                                        placement.PermissionAvailable())
        run = mock.Mock(return_value=fixture.refuse_guest())
        with self.assertRaises(checkpoint_gate.Stop) as stopped:
            _ = fixture.run_step(run, retry_failed_steps=True)
        self.assertEqual(stopped.exception.state, "blocked")
        fixture.place_again.assert_not_called()
        run.assert_called_once()

    def test_red_gate_ignores_a_stale_refusal_file(self) -> None:
        fixture = GatePlacementFixture(self)
        _ = fixture.refuse_guest()
        run = mock.Mock(return_value=subprocess.CompletedProcess(COMMAND, 1, RED_OUTPUT, ""))
        with self.assertRaises(checkpoint_gate.RedCheckpointTests) as stopped:
            _ = fixture.run_step(run)
        self.assertEqual(stopped.exception.red[0].names, frozenset({"lib/test_infrastructure.py"}))
        fixture.report_failure.assert_not_called()
        fixture.place_again.assert_not_called()

    def test_red_gate_remains_a_test_failure(self) -> None:
        self.check_exit_status(1, retry_failed_steps=False)
        self.check_exit_status(0, retry_failed_steps=False,
                               output="--- lib/test_infrastructure.py passed on rerun alone; first run exit=1 ---\n")

    def test_copy_setup_errors_block_the_checkpoint_without_a_test_retry(self) -> None:
        for status in (copies.COPY_ERROR_STATUS, os.EX_TEMPFAIL, 127):
            with self.subTest(status=status):
                self.check_exit_status(status, retry_failed_steps=True)
