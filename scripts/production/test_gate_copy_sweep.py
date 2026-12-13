"""Keep nightly results when the build folder sweep fails."""
from __future__ import annotations

from collections.abc import Callable, Generator, Sequence
from contextlib import ExitStack, contextmanager, nullcontext, redirect_stderr, redirect_stdout
import io
import os
from pathlib import Path
import select
import signal
import subprocess
import sys
import tempfile
from typing import NoReturn, cast, override
import unittest
from unittest import mock

from scripts.build_queue import admission_records, placement
from scripts.copies import copies
from scripts.lib import scratch, waits
from scripts.lib.git_test_support import commit_repository, fixture_git_environment
from scripts.lint import sweep as folder_sweep
from scripts.lib.build_copies_test_support import private_copy_config
from scripts.production import gate, nightly_run, staff
from scripts.production.gate_modules import GateRefused
from scripts.production.gate_routes import GatePlacementIncomplete
from scripts.production.gate_test_support import (
    nightly_child_checkout, nightly_child_process, run_nightly_child_fixture, write_nightly_child_fixture,
)
from scripts.worktree import worktree_records


MAC_SWEEP_WAIT = waits.WaitLimit(waits.WaitSize.MAXIMUM, 900)


class SweepFixtureRefused(GatePlacementIncomplete):
    @property
    @override
    def status(self) -> int:
        return 75


class NightlyCopySweepTests(unittest.TestCase):
    def test_nightly_requires_a_unit_or_production_before_work_starts(self) -> None:
        with (mock.patch.object(gate, "nightly_git") as git,
              mock.patch.object(gate, "_sweep_nightly_build_folders") as sweep,
              redirect_stderr(io.StringIO()) as output, self.assertRaises(SystemExit) as status):
            _ = gate.main(["--nightly", "--merge-branch", "fixture"])
        self.assertEqual(status.exception.code, 2)
        self.assertIn("--nightly needs --unit or --production", output.getvalue())
        git.assert_not_called()
        sweep.assert_not_called()

    def test_timer_selects_a_unit_from_its_production(self) -> None:
        with tempfile.TemporaryDirectory() as checkout:
            production = staff.StaffId("20b0427d-945b-4c40-bb24-a6bec83dd648")
            merge = staff.StaffId("11111111-0000-4000-8000-111111111111")
            other_merge = staff.StaffId("22222222-0000-4000-8000-222222222222")
            owner = staff.StaffRow(production, "showrunner", "sdlc", staff.StaffRoot(),
                                   current_session=production)
            direct = staff.StaffRow(staff.StaffId("direct"), "unit", "fixture-direct", staff.ReportsTo(production),
                                    current_session=staff.StaffId("direct"), unit_type=staff.UnitDetails("direct"))
            unit = staff.StaffRow(merge, "unit", "fixture-merge", staff.ReportsTo(production),
                                  current_session=merge, unit_type=staff.UnitDetails("merge"))
            other = staff.StaffRow(other_merge, "unit", "other-merge", staff.ReportsTo(production),
                                   current_session=other_merge, unit_type=staff.UnitDetails("merge"))
            write_nightly_child_fixture(Path(checkout))
            arguments = ["--nightly", "--merge-branch", "main", "--checkout", checkout,
                         "--production", str(production)]
            cases = (
                ((owner, direct, unit), 0, str(merge)),
                ((owner, direct), 0, "nightly"),
                ((owner, direct, unit, other), 1, ""),
            )
            for rows, expected_status, expected_unit in cases:
                with (self.subTest(unit=expected_unit), staff.supplied_snapshot(staff.StaffSnapshot(rows)),
                      mock.patch.object(scratch, "copy_lock", return_value=nullcontext()),
                      mock.patch.object(gate, "nightly_git") as git,
                      mock.patch.object(gate, "checked_git", return_value="fixture-commit"),
                      mock.patch.object(copies, "standing", return_value=nullcontext(Path(checkout))) as take,
                      nightly_child_process(),
                      mock.patch.object(gate, "nightly_owner", return_value="fixture"),
                      mock.patch.object(gate, "gate_suite_target", return_value=nullcontext("natedev")),
                      mock.patch.object(gate, "run_gate_suites", return_value=gate.GateRun((), 0, 0, tests_reused=True)),
                      mock.patch.object(gate, "gate_state_dir", return_value=Path(checkout)),
                      mock.patch.object(nightly_run, "send_push"),
                      mock.patch.object(gate, "_sweep_nightly_build_folders") as sweep,
                      redirect_stderr(io.StringIO()) as output):
                    self.assertEqual(gate.main(arguments), expected_status)
                    if expected_status == 0:
                        take.assert_called_once_with(expected_unit, Path(checkout).resolve(),
                            copies.CommittedSource("fixture-commit"), step="test-nightly", hold_command=True)
                    else:
                        git.assert_not_called()
                        take.assert_not_called()
                        sweep.assert_not_called()
                        self.assertIn("sdlc: the production record has multiple merge units", output.getvalue())

    def test_a_timer_nightly_names_its_merge_unit_as_the_queue_owner(self) -> None:
        # The timer gives no owner variable, so each queue request of the nightly names the merge unit.
        merge = staff.StaffId("11111111-0000-4000-8000-111111111111")
        unit = staff.StaffRow(merge, "unit", "fixture-merge", staff.ReportsTo(staff.StaffId("sdlc")),
                              current_session=merge, unit_type=staff.UnitDetails("merge"))
        names = (*admission_records.OWNER_VARIABLES, admission_records.BUILDLOG_UNIT)
        observed: list[dict[str, str]] = []

        def place(args: gate.GateArguments, checkout: Path, target: gate.GateTarget) -> nullcontext[gate.GateTarget]:
            self.assertIsInstance(target, gate.NoGateAssignment)
            self.assertEqual(args.command[-2:], ("--nightly-copy-commit", "fixture-commit"))
            self.assertEqual(checkout, repo)
            observed.append({name: os.environ[name] for name in names if os.environ.get(name)})
            return nullcontext("natedev")

        def child(arguments: Sequence[str], checkout: Path) -> int:
            with mock.patch.object(gate, "_sweep_nightly_build_folders"):
                return run_nightly_child_fixture(arguments, checkout)

        with tempfile.TemporaryDirectory() as checkout:
            repo = Path(checkout)
            write_nightly_child_fixture(repo)
            with (mock.patch.dict(os.environ, dict.fromkeys(names, "")),
                  mock.patch.object(admission_records, "queue_staff", return_value=staff.StaffSnapshot((unit,))),
                  mock.patch.object(scratch, "copy_lock", return_value=nullcontext()),
                  mock.patch.object(gate, "nightly_git"),
                  mock.patch.object(gate, "checked_git", return_value="fixture-commit"),
                  mock.patch.object(copies, "standing", return_value=nullcontext(repo)),
                  mock.patch.object(gate, "nightly_owner", return_value="fixture"),
                  mock.patch.object(gate, "gate_suite_target", side_effect=place),
                  mock.patch.object(gate, "run_gate_suites", return_value=gate.GateRun((), 0, 0, tests_reused=True)),
                  mock.patch.object(gate, "gate_state_dir", return_value=repo),
                  mock.patch.object(nightly_run, "send_push"),
                  mock.patch.object(gate, "_sweep_nightly_build_folders") as sweep,
                  nightly_child_process(child)):
                self.assertEqual(gate.main(["--nightly", "--merge-branch", "fixture", "--unit", str(merge),
                                            "--repo", checkout]), 0)
                self.assertFalse(admission_records.owner_given(os.environ))
                sweep.assert_not_called()
        self.assertEqual(observed, [{"CLAUDE_SESSION_NAME": "fixture-merge",
                                     admission_records.BUILDLOG_UNIT: "fixture-merge"}])

    @contextmanager
    def sweep_child(self, root: Path, status: int) -> Generator[list[str]]:
        environment = fixture_git_environment(root)
        _ = subprocess.run(["git", "init", "-q", str(root)], check=True, env=environment)
        commit = commit_repository(root, "Nightly checkout", allow_empty=True, env=environment)
        result = gate.GateRun((gate.GateJobResult("test", "fixture", status, 0, ""),), 0, 0)
        with (nightly_child_checkout(root),
              mock.patch.object(gate, "nightly_owner", return_value="fixture"),
              mock.patch.object(gate, "checked_gate_target", return_value="natedev"),
              mock.patch.object(gate, "gate_state_dir", return_value=root / "state"),
              mock.patch.object(nightly_run, "send_push"),
              mock.patch.object(gate, "report_nightly_red"),
              mock.patch.object(nightly_run, "tell_not_run"),
              mock.patch.object(gate, "run_gate_suites", return_value=result,
                                side_effect=SweepFixtureRefused("fixture could not start") if status == 75 else None)):
            yield ["--nightly", "--merge-branch", "fixture", "--unit", "fixture-merge",
                   "--nightly-copy-commit", commit]

    @contextmanager
    def mac_sweep_process(self, *, events: list[str] | None = None, status: int = 0,
                          stdout: str = "", stderr: str = "") -> Generator[mock.Mock]:
        start_other = cast(Callable[..., object], subprocess.Popen)
        communicate = mock.Mock(return_value=(stdout, stderr))
        process = mock.MagicMock(returncode=status, communicate=communicate)
        cast(mock.Mock, process.__enter__).return_value = process

        def start(argv: Sequence[str], *arguments: object, **options: object) -> object:
            if len(argv) < 2 or not argv[1].endswith("nix_env.py"):
                return start_other(argv, *arguments, **options)
            self.assertEqual(list(argv[2:4]), ["exec", sys.executable])
            self.assertEqual(Path(argv[4]), worktree_records.main_checkout_path("claude")
                             / "scripts/mac_test/mac_queue_run.py")
            self.assertEqual(list(argv[5:13]),
                             ["--kind", "run", "--what", "Sweep unused Mac build folders", "--package", "claude",
                              "--worktree", str(Path(gate.__file__).resolve().parents[2])])
            self.assertTrue((Path(argv[12]) / ".git").exists())
            self.assertEqual(argv[13], "--caller-fd")
            caller = int(argv[14])
            self.assertEqual(list(argv[15:17]), ["--", "/bin/zsh"])
            self.assertEqual(options["pass_fds"], (caller,))
            self.assertIs(options["start_new_session"], True)
            self.assertEqual(select.select([caller], [], [], 0)[0], [])
            if events is not None:
                events.append("Mac")
            return process

        with (mock.patch.object(waits, "read", return_value=MAC_SWEEP_WAIT),
              mock.patch.object(subprocess, "Popen", side_effect=start)):
            yield communicate

    @contextmanager
    def sweep_alerts(self) -> Generator[list[str]]:
        from scripts.production.staff_test_support import duty_holder_fixture

        holder = duty_holder_fixture(staff.Duty.BUILD_FOLDER_SWEEP_ALERTS)
        notices: list[str] = []

        def send(argv: Sequence[str], **options: object) -> subprocess.CompletedProcess[str]:
            self.assertTrue(argv[1].endswith("send.py"))
            self.assertEqual(list(argv[2:]), ["--to", f"staff:{holder.id}", "--from", "nightly"])
            self.assertIs(options["check"], True)
            detail = options["input"]
            assert isinstance(detail, str)
            notices.append(detail)
            return subprocess.CompletedProcess(argv, 0, "", "")

        with (mock.patch.object(staff, "snapshot", return_value=staff.StaffSnapshot((holder,))),
              mock.patch.object(subprocess, "run", side_effect=send)):
            yield notices

    def test_local_sweep_failure_reports_once_and_keeps_the_nightly_result(self) -> None:
        for status in (0, 1, 75):
            with self.subTest(status=status), tempfile.TemporaryDirectory() as temporary:
                config = private_copy_config(Path(temporary))
                events: list[str] = []

                def sweep(arguments: list[str]) -> int:
                    self.assertEqual(arguments, ["--unused-folders"])
                    events.append("local")
                    raise ValueError("local cleanup failed")

                with (mock.patch.dict(os.environ, config.environment),
                      self.sweep_child(Path(temporary), status) as arguments,
                      mock.patch.object(folder_sweep, "main", side_effect=sweep),
                      self.mac_sweep_process(events=events) as mac,
                      self.sweep_alerts() as notices,
                      redirect_stdout(io.StringIO()) as output):
                    self.assertEqual(gate.main(arguments), status)
                mac.assert_called_once_with(timeout=MAC_SWEEP_WAIT.seconds)
                self.assertEqual(events, ["local", "Mac"])
                self.assertEqual(len(notices), 1)
                self.assertIn("natedev failed: local cleanup failed", notices[0])
                self.assertEqual(output.getvalue().strip(), notices[0])

    def test_mac_sweep_failure_reports_once_and_keeps_the_nightly_result(self) -> None:
        for status in (0, 1, 75):
            with self.subTest(status=status), tempfile.TemporaryDirectory() as temporary:
                config = private_copy_config(Path(temporary))
                with (mock.patch.dict(os.environ, config.environment),
                      self.sweep_child(Path(temporary), status) as arguments,
                      mock.patch.object(folder_sweep, "main", return_value=0) as local,
                      self.mac_sweep_process(status=2, stdout="refused\trepo\n",
                                             stderr="Mac queue: Sweep unused Mac build folders\n") as mac,
                      self.sweep_alerts() as notices,
                      redirect_stdout(io.StringIO()) as output):
                    self.assertEqual(gate.main(arguments), status)
                mac.assert_called_once_with(timeout=MAC_SWEEP_WAIT.seconds)
                local.assert_called_once_with(["--unused-folders"])
                self.assertEqual(len(notices), 1)
                self.assertIn("on Mac failed:", notices[0])
                self.assertIn("Mac queue: Sweep unused Mac build folders refused\trepo", notices[0])
                self.assertEqual(output.getvalue().strip(), notices[0])

    def test_gate_failure_still_sweeps_both_pools(self) -> None:
        cases = (("fetch", 1), ("copy", 1), ("start", 1), ("placement", 75), ("shim-sigint", 128 + signal.SIGINT))
        for stage, expected_status in cases:
            with self.subTest(stage=stage), tempfile.TemporaryDirectory() as temporary:
                repo = Path(temporary)
                config = private_copy_config(repo)
                write_nightly_child_fixture(repo)
                events: list[str] = []
                if stage == "shim-sigint":
                    shim = repo / "scripts/lib/py"
                    _ = shim.write_text("#!/bin/sh\nexit 127\n")
                    shim.chmod(0o755)
                    start_child = nullcontext()
                elif stage == "placement":
                    start_child = nightly_child_process()
                else:
                    start_child = mock.patch.object(subprocess, "Popen", side_effect=OSError("gate failed"))

                def git(path: Path, action: str, *arguments: str) -> str:
                    del path, arguments
                    if action == "fetch":
                        events.append("nightly:fixture")
                        if stage == "fetch":
                            raise GateRefused("gate failed")
                    return ""

                def notice(branch: str, production: str, reason: str) -> None:
                    del branch, production
                    self.assertEqual(events, ["nightly:fixture"])
                    if stage == "shim-sigint":
                        self.assertIn("status 127 before it confirmed startup", reason)
                    else:
                        self.assertEqual(reason, "gate failed")

                def place(args: gate.GateArguments, source: Path, target: gate.GateTarget) -> NoReturn:
                    self.assertEqual(args.merge_branch, "fixture")
                    self.assertEqual(source, repo)
                    self.assertIsInstance(target, gate.NoGateAssignment)
                    raise SweepFixtureRefused("gate failed")

                def local(arguments: list[str]) -> int:
                    self.assertEqual(arguments, ["--unused-folders"])
                    events.append("local")
                    if stage == "shim-sigint":
                        signal.raise_signal(signal.SIGINT)
                    return 0

                with (mock.patch.dict(os.environ, config.environment),
                      mock.patch.object(scratch, "copy_lock", return_value=nullcontext()),
                      mock.patch.object(gate, "nightly_git", side_effect=git),
                      mock.patch.object(gate, "checked_git", return_value="fixture-commit"),
                      mock.patch.object(copies, "standing", return_value=nullcontext(repo),
                                        side_effect=GateRefused("gate failed") if stage == "copy" else None),
                      start_child,
                      mock.patch.object(gate, "nightly_owner", return_value="fixture"),
                      mock.patch.object(gate, "gate_placement_targets", return_value=placement.GateTargets((), ())),
                      mock.patch.object(gate, "gate_suite_target", side_effect=place),
                      mock.patch.object(nightly_run, "tell_not_run", side_effect=notice) as sent,
                      mock.patch.object(folder_sweep, "main", side_effect=local),
                      self.mac_sweep_process(events=events) as mac,
                      self.sweep_alerts() as notices,
                      redirect_stderr(io.StringIO()) as errors,
                      redirect_stdout(io.StringIO()) as output, ExitStack() as handling):
                    if stage == "shim-sigint":
                        previous = signal.signal(signal.SIGINT, signal.default_int_handler)
                        _ = handling.callback(signal.signal, signal.SIGINT, previous)
                    status = gate.main(["--nightly", "--merge-branch", "fixture", "--unit", "fixture-merge",
                                        "--repo", temporary])
                sent.assert_called_once()
                if stage == "shim-sigint":
                    mac.assert_not_called()
                    self.assertEqual(status, expected_status, str(events))
                    self.assertEqual(events, ["nightly:fixture", "local"])
                    self.assertEqual(len(notices), 1)
                    self.assertEqual(notices[0], "Nightly build folder sweep on natedev failed: interrupted by SIGINT")
                    self.assertEqual(output.getvalue().strip(), notices[0])
                else:
                    mac.assert_called_once_with(timeout=MAC_SWEEP_WAIT.seconds)
                    self.assertEqual(status, expected_status)
                    self.assertEqual(events, ["nightly:fixture", "local", "Mac"])
                    self.assertEqual(notices, [])
                    self.assertIn("gate failed", errors.getvalue())
