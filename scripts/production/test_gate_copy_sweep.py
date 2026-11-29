"""Keep nightly results when the build folder sweep fails."""
from __future__ import annotations

from collections.abc import Sequence
from contextlib import nullcontext, redirect_stderr, redirect_stdout
import io
import os
from pathlib import Path
import select
import subprocess
import sys
import tempfile
from typing import cast, override
import unittest
from unittest import mock

from scripts.build_queue import admission_records
from scripts.copies import copies
from scripts.copies.copies_test_support import CALLER_RUN_VARIABLES
from scripts.lib import scratch
from scripts.lint import sweep as folder_sweep
from scripts.lib.build_copies_test_support import private_copy_config
from scripts.production import gate, staff
from scripts.production.gate_modules import GateRefused


class NightlyCopySweepTests(unittest.TestCase):
    @override
    def setUp(self) -> None:
        # A run inside copies.py run --targets inherits its gate targets and placement, and
        # gate.main then asks the caller's queue for a placement. MergeGateFixture removes them too.
        _ = cast(object, self.enterContext(mock.patch.dict(os.environ)))
        for key in CALLER_RUN_VARIABLES:
            _ = os.environ.pop(key, None)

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
                      mock.patch.object(gate, "run_gate_suites", return_value=gate.GateRun(
                          (gate.GateJobResult("test", "fixture", 0, 0, ""),), 0, 0)),
                      mock.patch.object(gate, "gate_state_dir", return_value=Path(checkout)),
                      mock.patch.object(gate, "push_nightly_result"),
                      mock.patch.object(gate, "_sweep_nightly_build_folders") as sweep,
                      redirect_stderr(io.StringIO()) as output):
                    self.assertEqual(gate.main(arguments), expected_status)
                    if expected_status == 0:
                        take.assert_called_once_with(expected_unit, Path(checkout).resolve(),
                            copies.CommittedSource("fixture-commit"), step="test-nightly")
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

        def nightly(_args: gate.GateArguments, target: gate.GateTarget) -> int:
            self.assertIsInstance(target, gate.NoGateAssignment)
            observed.append({name: os.environ[name] for name in names if os.environ.get(name)})
            return 0

        with (mock.patch.dict(os.environ, dict.fromkeys(names, "")),
              mock.patch.object(admission_records, "queue_staff", return_value=staff.StaffSnapshot((unit,))),
              mock.patch.object(scratch, "copy_lock", return_value=nullcontext()),
              mock.patch.object(gate, "nightly", side_effect=nightly),
              mock.patch.object(gate, "_sweep_nightly_build_folders")):
            self.assertEqual(gate.main(["--nightly", "--merge-branch", "fixture", "--unit", str(merge)]), 0)
            self.assertFalse(admission_records.owner_given(os.environ))
        self.assertEqual(observed, [{"CLAUDE_SESSION_NAME": "fixture-merge",
                                     admission_records.BUILDLOG_UNIT: "fixture-merge"}])

    def test_local_sweep_failure_reports_once_and_keeps_the_nightly_result(self) -> None:
        for status in (0, 1, 75):
            with self.subTest(status=status), tempfile.TemporaryDirectory() as temporary:
                config = private_copy_config(Path(temporary))
                events: list[str] = []
                notices: list[str] = []

                def sweep(arguments: list[str]) -> int:
                    self.assertEqual(arguments, ["--unused-folders"])
                    events.append("local")
                    raise ValueError("local cleanup failed")

                def run(argv: Sequence[str], **options: object) -> subprocess.CompletedProcess[str]:
                    self.assertTrue(options["check"])
                    if argv[1].endswith("nix_env.py"):
                        self.assertEqual(list(argv[2:4]), ["exec", sys.executable])
                        self.assertTrue(argv[4].endswith("mac_queue_run.py"))
                        events.append("Mac")
                        self.assertEqual(list(argv[5:13]),
                                         ["--kind", "run", "--what", "Sweep unused Mac build folders", "--package", "claude",
                                          "--worktree", str(Path(gate.__file__).resolve().parents[2])])
                        # The nightly runs from $HOME; the Mac queue refuses a worktree that is not a repository.
                        self.assertTrue((Path(argv[12]) / ".git").exists())
                        self.assertEqual(argv[13], "--caller-fd")
                        caller = int(argv[14])
                        self.assertEqual(list(argv[15:17]), ["--", "/bin/zsh"])
                        self.assertEqual(options["pass_fds"], (caller,))
                        self.assertIs(options["start_new_session"], True)
                        self.assertEqual(select.select([caller], [], [], 0)[0], [])
                    else:
                        self.assertTrue(argv[1].endswith("send.py"))
                        self.assertEqual(list(argv[2:6]), ["--to", "builds", "--from", "nightly"])
                        notices.append(argv[-1])
                    return subprocess.CompletedProcess(argv, 0, "", "")

                with (mock.patch.dict(os.environ, config.environment),
                      mock.patch.object(scratch, "copy_lock", return_value=nullcontext()),
                      mock.patch.object(gate, "nightly", return_value=status),
                      mock.patch.object(folder_sweep, "main", side_effect=sweep),
                      mock.patch.object(subprocess, "run", side_effect=run),
                      redirect_stdout(io.StringIO()) as output):
                    self.assertEqual(gate.main(["--nightly", "--merge-branch", "fixture", "--unit", "fixture-merge"]), status)
                self.assertEqual(events, ["local", "Mac"])
                self.assertEqual(len(notices), 1)
                self.assertIn("natedev failed: local cleanup failed", notices[0])
                self.assertEqual(output.getvalue().strip(), notices[0])

    def test_mac_sweep_failure_reports_once_and_keeps_the_nightly_result(self) -> None:
        for status in (0, 1, 75):
            with self.subTest(status=status), tempfile.TemporaryDirectory() as temporary:
                config = private_copy_config(Path(temporary))
                notices: list[str] = []

                def run(argv: Sequence[str], **options: object) -> subprocess.CompletedProcess[str]:
                    self.assertTrue(options["check"])
                    if argv[1].endswith("nix_env.py"):
                        self.assertEqual(list(argv[2:4]), ["exec", sys.executable])
                        self.assertTrue(argv[4].endswith("mac_queue_run.py"))
                        raise subprocess.CalledProcessError(2, argv, output="refused\trepo\n",
                                                            stderr="Mac queue: Sweep unused Mac build folders\n")
                    self.assertTrue(argv[1].endswith("send.py"))
                    notices.append(argv[-1])
                    return subprocess.CompletedProcess(argv, 0, "", "")

                with (mock.patch.dict(os.environ, config.environment),
                      mock.patch.object(scratch, "copy_lock", return_value=nullcontext()),
                      mock.patch.object(gate, "nightly", return_value=status),
                      mock.patch.object(folder_sweep, "main", return_value=0) as local,
                      mock.patch.object(subprocess, "run", side_effect=run),
                      redirect_stdout(io.StringIO()) as output):
                    self.assertEqual(gate.main(["--nightly", "--merge-branch", "fixture", "--unit", "fixture-merge"]), status)
                local.assert_called_once_with(["--unused-folders"])
                self.assertEqual(len(notices), 1)
                self.assertIn("on Mac failed:", notices[0])
                self.assertIn("Mac queue: Sweep unused Mac build folders refused\trepo", notices[0])
                self.assertEqual(output.getvalue().strip(), notices[0])

    def test_gate_failure_still_sweeps_both_pools(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            config = private_copy_config(Path(temporary))
            events: list[str] = []

            def nightly(args: gate.GateArguments, target: gate.GateTarget) -> int:
                self.assertIsInstance(target, gate.NoGateAssignment)
                events.append("nightly:" + args.merge_branch)
                raise GateRefused("gate failed")

            def run(argv: Sequence[str], **options: object) -> subprocess.CompletedProcess[str]:
                self.assertTrue(options["check"])
                events.append("Mac")
                return subprocess.CompletedProcess(argv, 0, "", "")

            def local(arguments: list[str]) -> int:
                self.assertEqual(arguments, ["--unused-folders"])
                events.append("local")
                return 0

            with (mock.patch.dict(os.environ, config.environment),
                  mock.patch.object(scratch, "copy_lock", return_value=nullcontext()),
                  mock.patch.object(gate, "nightly", side_effect=nightly),
                  mock.patch.object(folder_sweep, "main", side_effect=local),
                  mock.patch.object(subprocess, "run", side_effect=run),
                  redirect_stderr(io.StringIO()) as output):
                self.assertEqual(gate.main(["--nightly", "--merge-branch", "fixture", "--unit", "fixture-merge"]), 1)
            self.assertEqual(events, ["nightly:fixture", "local", "Mac"])
            self.assertIn("gate failed", output.getvalue())
