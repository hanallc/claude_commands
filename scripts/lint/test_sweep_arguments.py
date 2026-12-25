"""Check sweep arguments and selection of the full sweep list."""

from __future__ import annotations

from collections.abc import Sequence
from contextlib import redirect_stderr, redirect_stdout
import hashlib
import io
import os
from pathlib import Path
import pwd
import sys
import tempfile
from types import SimpleNamespace
from typing import cast, override
import unittest
from unittest import mock

from scripts.lib import build_folders, finished_output, removal_approval, removal_guard, target_leftovers
from scripts.lib.checkout_test_support import moving_checkout
from scripts.lib.process_supervisor import run as managed_run
from scripts.lib.test_hang_guard import TEST_HANG_GUARD_SECS
from scripts.lint import session_sweep, sweep
from scripts.lint.memory_test_support import write_config_fixture
from scripts.production import gate, retired_units


class SweepArgumentTests(unittest.TestCase):
    home: Path = Path()

    @override
    def setUp(self) -> None:
        self.home = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        _ = cast(object, self.enterContext(mock.patch.dict(os.environ, {
            "HOME": str(self.home), "CONF_DIR": str(self.home / "config"),
        })))

    def test_help_prints_usage_without_a_pass_or_list(self) -> None:
        for flag in ("--help", "-h"):
            with (self.subTest(flag=flag), redirect_stdout(printed := io.StringIO()),
                  redirect_stderr(errors := io.StringIO()), mock.patch.object(sweep, "assess") as assess,
                  mock.patch.object(sweep, "prove_main") as prove, mock.patch.object(sweep, "approve_main") as approve):
                self.assertEqual(sweep.main([flag]), 0)
            self.assertTrue(printed.getvalue().startswith("usage: sweep.py"))
            for form in ("--dry-run", "--floor-only", "--host", "--target-dir", "rebuilds", "hand-check",
                         "prove", "approve KIND", "approve --words", "first-run", "stop", "--unused-folders", "--switch-removal-list"):
                self.assertIn(form, printed.getvalue())
            self.assertEqual(errors.getvalue(), "")
            assess.assert_not_called()
            prove.assert_not_called()
            approve.assert_not_called()
        self.assertFalse((self.home / removal_guard.LIST_DIRECTORY).exists())

    def test_a_cleanup_run_pins_its_code_before_it_starts_and_no_other_command_does(self) -> None:
        for argv, order in ((["--unused-folders"], ["pin", "main"]),
                            (["--unused-folders", "--all-machines"], ["pin", "main"]),
                            (["hand-check", "/build/unit"], ["main"])):
            calls: list[str] = []

            def main(_argv: list[str]) -> int:
                calls.append("main")
                return 7

            with (self.subTest(argv=argv),
                  mock.patch.object(gate, "pin_checkout_code", side_effect=lambda: calls.append("pin")),
                  mock.patch.object(sweep, "main", main)):
                self.assertEqual(sweep.run_command(argv), 7)
            self.assertEqual(calls, order)

    def test_a_cleanup_run_starts_again_when_its_checkout_moves_during_the_start(self) -> None:
        installed = moving_checkout(self.home, "scripts/lint/sweep.py",
                                    'prog="sweep.py --unused-folders"', 'prog="new code"')
        for step, starts, status, text in (
            (f"scripts.production.gate {installed.new}", 2, 2, "new code: error: unrecognized arguments: --unknown"),
            ("lock fail", 1, 1, "lint sweep: fixture lock failure"),
        ):
            with self.subTest(step=step):
                installed.arrange(step)
                result = managed_run([sys.executable, "-IB", *installed.arguments("--unused-folders", "--unknown")],
                                     cwd=self.home, env={**os.environ, "XDG_STATE_HOME": str(self.home / "state")},
                                     timeout=TEST_HANG_GUARD_SECS)
                self.assertEqual(result.returncode, status, result.stdout + result.stderr)
                self.assertIn(text, result.stderr)
                self.assertNotIn("Traceback", result.stderr)
                self.assertEqual(len(installed.starts.read_text().splitlines()), starts)

    def test_invalid_arguments_stop_before_a_pass_or_list(self) -> None:
        for argv, diagnostic in (
            (["--unknown"], "unknown argument --unknown"),
            (["--dry-run", "--unknown"], "unknown argument --unknown"),
            (["--switch-removal-list", "--unknown"], "unknown argument --unknown"),
            ([sweep.MAC_FLOOR_WORKER_FLAG, "--unknown"], "unknown argument --unknown"),
            ([sweep.MAC_FLOOR_DEADLINE_FLAG, "123", "--floor-only", "--host", "mac", "--unknown"],
             "unknown argument --unknown"),
            (["--host"], "--host must be mac or natedev"),
            (["--host", "mac"], "--host mac requires --floor-only"),
            (["--target-dir"], "--target-dir needs a directory"),
            (["--floor-only", "--target-dir", str(self.home)], "--target-dir does not go with --floor-only"),
        ):
            with (self.subTest(argv=argv), redirect_stdout(printed := io.StringIO()),
                  redirect_stderr(errors := io.StringIO()), mock.patch.object(sweep, "assess") as assess,
                  mock.patch.object(sweep, "supervise_mac_floor") as supervise):
                self.assertEqual(sweep.main(argv), 2)
                self.assertEqual(printed.getvalue(), "")
                error, usage = errors.getvalue().split("\n", 1)
                self.assertEqual(error, f"lint sweep: {diagnostic}")
                self.assertTrue(usage.startswith("usage: sweep.py"))
                assess.assert_not_called()
                supervise.assert_not_called()
                self.assertFalse((self.home / removal_guard.LIST_DIRECTORY).exists())

    def test_dry_run_assesses_the_named_target_without_a_list(self) -> None:
        _ = write_config_fixture(self.home / "config/lint.conf")
        target = self.home / "target"
        target.mkdir()
        guard = object()
        with (mock.patch.object(removal_guard, "read", return_value=guard),
              mock.patch.object(sweep, "assess_form_folders") as assess_folders,
              mock.patch.object(sweep, "sweep_workspace", return_value=0) as workspace):
            self.assertEqual(sweep.main(["--target-dir", str(target), "--dry-run"]), 0)
        assess_folders.assert_called_once_with(guard, removal_guard.ListMode.PRINT_ONLY, target)
        workspace.assert_called_once_with(str(target), mock.ANY, True, mock.ANY, lint_settings=mock.ANY)
        self.assertFalse((self.home / removal_guard.LIST_DIRECTORY).exists())

    def publish_full_report(self) -> Path:
        _ = write_config_fixture(self.home / "config/build_folders.conf", "removal.mode=report\n")
        build = self.home / "build"

        def list_parts(_outputs: Sequence[Path], plan: removal_guard.RemovalList | removal_guard.ListMode,
                       _cutoff: float, *, removing: bool, judged: object) -> tuple[int, int]:
            assert isinstance(plan, removal_guard.RemovalList)
            assert not removing and judged is not None
            for name in ("full-a", "full-b"):
                _ = plan.add_manual(removal_guard.Tool.BUILD, build / name, build, 2,
                                    target_leftovers.Kind.OLD_UNIT.value)
            return 2, 0

        with (mock.patch.object(build_folders, "build_root", return_value=build),
              mock.patch.object(sweep, "finished_worktree_rows", return_value=[]),
              mock.patch.object(retired_units, "free_names",
                                return_value=retired_units.CleanupNames(frozenset(), ())),
              mock.patch.object(session_sweep, "session_rows", return_value=session_sweep.SessionRows()),
              mock.patch.object(sweep, "sweep_leftover_parts", side_effect=list_parts),
              redirect_stdout(printed := io.StringIO())):
            self.assertEqual(sweep.assess_unused_folders(False, 1, finished_output.ALL_SWEEP_FOLDERS,
                                                         sweep.SweepNotices()), 0)
        return Path(printed.getvalue().splitlines()[0].removeprefix("removal list: "))

    def publish_partial_report(self) -> Path:
        plan = removal_guard.RemovalList(removal_guard.Tool.BUILD)
        _ = plan.add_manual(removal_guard.Tool.BUILD, self.home / "partial", self.home, 1, sweep.IDLE_REASON)
        return plan.publish()

    def approve_kind(self, kind: str) -> tuple[int, str, str]:
        with (mock.patch.dict(os.environ, {"SUDO_USER": "nate"}),
              mock.patch.object(pwd, "getpwnam", return_value=SimpleNamespace(pw_dir=str(self.home))),
              mock.patch.object(os, "geteuid", return_value=0),
              mock.patch.object(sys.stdin, "isatty", return_value=True),
              mock.patch("builtins.input", side_effect=["yes", "Approve the listed rows."]),
              redirect_stdout(printed := io.StringIO()), redirect_stderr(errors := io.StringIO())):
            status = sweep.approve_main([kind])
        return status, printed.getvalue(), errors.getvalue()

    @unittest.skipUnless(sys.platform == "linux", "requires Linux removal kinds")
    def test_first_run_and_approve_use_the_full_list_after_a_newer_partial_list(self) -> None:
        full = self.publish_full_report()
        os.utime(full, ns=(1, 1))
        partial = self.publish_partial_report()
        self.assertGreater(partial.stat().st_mtime_ns, full.stat().st_mtime_ns)

        with (mock.patch.dict(os.environ, {"LINT_SWEEP_STATE_DIR": str(self.home / "proofs")}),
              mock.patch.object(removal_approval, "write_record", return_value=self.home / "approval.json") as write,
              redirect_stdout(printed := io.StringIO())):
            proof = target_leftovers.OLD_UNIT_RULE.path()
            proof.parent.mkdir()
            _ = proof.write_text('{"removal_lists":["sweep-1.jsonl","sweep-2.jsonl","sweep-3.jsonl"]}\n')
            self.assertEqual(sweep.first_run_main(["old-unit"]), 0)
            status, approved, errors = self.approve_kind("old-unit")

        digest = hashlib.sha256(full.read_bytes()).hexdigest()
        self.assertIn(f"first_run_sha256: {digest}", printed.getvalue())
        self.assertIn("total: 2 rows", printed.getvalue())
        listed, request, _ = printed.getvalue().partition("after nate's yes: ")
        self.assertTrue(request)
        self.assertIn(listed, approved)
        self.assertNotIn(request, approved)
        self.assertEqual(status, 0, errors)
        write.assert_called_once_with(removal_approval.RemovalKind.OLD_UNIT, "Approve the listed rows.", digest, full)

    @unittest.skipUnless(sys.platform == "linux", "requires Linux removal kinds")
    def test_only_partial_lists_refuse_first_run_and_approve(self) -> None:
        _ = self.publish_partial_report()
        with (redirect_stdout(printed := io.StringIO()), redirect_stderr(errors := io.StringIO()),
              mock.patch.object(removal_approval, "write_record") as write):
            self.assertEqual(sweep.first_run_main(["old-unit"]), 1)
            status, approved, refusal = self.approve_kind("old-unit")

        self.assertEqual(printed.getvalue(), "")
        self.assertEqual(approved, "")
        self.assertEqual(status, 1)
        self.assertIn("no full sweep removal list is available", errors.getvalue())
        self.assertIn("no full sweep removal list is available", refusal)
        write.assert_not_called()

    @unittest.skipUnless(sys.platform == "linux", "requires Linux removal kinds")
    def test_build_output_without_a_proof_record_cannot_be_approved(self) -> None:
        _ = self.publish_full_report()
        self.assertEqual(sweep.proof_state(removal_approval.RemovalKind.BUILD_OUTPUT),
                         (str(sweep.BUILD_OUTPUT_RULE.path()), False))
        with mock.patch.object(removal_approval, "write_record") as write:
            status, printed, errors = self.approve_kind("build-output")
        self.assertEqual(status, 1)
        self.assertIn("build-output-removal-proof.json (missing)", printed)
        self.assertIn("has no valid proof record", errors)
        write.assert_not_called()
