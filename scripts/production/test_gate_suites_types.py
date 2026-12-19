"""Test the gate suite runner."""

from __future__ import annotations
from scripts.lint.memory_test_support import copy_config_fixture, write_config_fixture

import argparse
import unittest
import fcntl
from collections import deque
from concurrent.futures import ThreadPoolExecutor
from threading import Event
import io
import json
import tempfile
from collections.abc import Callable, Generator
from contextlib import contextmanager, nullcontext, redirect_stderr, redirect_stdout
from dataclasses import replace
import os
import subprocess
import sys
from pathlib import Path
from typing import ClassVar, TextIO, cast, final, override
from unittest import mock
from datetime import UTC, datetime, timedelta, tzinfo
from scripts.agents import remote
from scripts.build_queue import named_machines
from scripts.copies import copies
from scripts.direct import progress_history
from scripts.lib import build_folders
from scripts.lib.build_steps import GATE_RESULT_UNKNOWN_STATUS, MAC_LINUX_PRELAUNCH_REFUSED_STATUS, TYPE_CHECK_BRANCH
from scripts.production.nightly_test_support import nightly_gate
from scripts.production import change_review, gate, nightly_run, nightly_schedule, staff, showrunners
from scripts.production.staff_test_support import isolated_staff_file, fixture_member
from scripts.production.gate_modules import GateRefused
from scripts.production.gate_routes import GateResultUnknown
from scripts.production.cli_fixture import invoke_cli
from scripts.production.gate_test_support import (
    fixture_type_folders, gate_suites, nightly_child_checkout, nightly_child_process, prepared_gate_main,
)
from scripts.lib.git_test_support import commit_repository, fixture_git_environment
from scripts.production.gate_suites_test_support import GateSuitesFixture
from scripts.lib.test_hang_guard import TEST_HANG_GUARD_SECS


@final
class TypeCheckGroupingTests(unittest.TestCase):
    def test_group_inputs_by_top_level_folder(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            repo = Path(temporary)
            for name in ("scripts/a/nested/a.py", "scripts/a/other/a.py", "scripts/z/b.py", "scripts/empty/readme"):
                path = repo / name
                path.parent.mkdir(parents=True, exist_ok=True)
                _ = path.touch()
            cases = (
                (("scripts",), [("scripts/a",), ("scripts/z",)]),
                (("scripts/a/nested",), [("scripts/a/nested",)]),
                (("scripts/z", "scripts/a/other", "scripts/a/nested"),
                 [("scripts/a/nested", "scripts/a/other"), ("scripts/z",)]),
            )
            for directories, expected in cases:
                with self.subTest(directories=directories):
                    self.assertEqual([group.directories for group in gate.type_check_groups(repo, directories)], expected)

            _ = (repo / "scripts/z/b.py").write_text("value = 1")
            groups = {group.module: group for group in gate.type_check_groups(repo, ("scripts",))}
            a, z = "basedpyright/scripts/a", "basedpyright/scripts/z"
            for timings, order in (({}, [z, a]), ({"types/" + a: 8.0}, [a, z]),
                                   ({"types/" + a: 5.0, "types/" + z: 8.0}, [z, a])):
                with self.subTest(timings=timings):
                    self.assertEqual(gate.type_group_order(repo, groups, timings), order)

    def test_whole_machine_type_groups_share_available_memory(self) -> None:
        kind = gate.GateJobKind.TYPE_CHECK
        path = Path("scripts")
        request = gate.GateJobRequest("types", path, "c", kind)
        running = [gate.RunningGateJob("types", path, mock.Mock(), 0, 0, io.StringIO(), path, name, kind=kind)
                   for name in ("a", "b")]
        for available, count, fits in ((12800, 1, True), (12800, 2, False), (19200, 2, True)):
            with self.subTest(available=available, count=count):
                budget = gate.TypeCheckReservations(available, dict.fromkeys(("a", "b", "c"), 6400.0))
                self.assertEqual(budget.admits(request, running[:count]), fits)
                pending = deque([replace(request, module="large"), request])
                mixed = gate.TypeCheckReservations(available, {**budget.groups_mib, "large": 20000.0})
                self.assertEqual(mixed.next_index(pending, running[:count]), 1 if fits else None)

        test = gate.GateJobRequest("lib", path, "test_x.py")
        module = replace(running[1], kind=test.kind, suite=test.suite, module=test.module)
        sampled = gate.WholeMachine(module_memory_stop=gate.BoxModuleMemoryStop(8))
        cases = (
            (sampled, 14000.0, 0),
            (gate.WholeMachine(), 14000.0, 1),
            (gate.SHARED_MACHINE, 6400.0, 1),
        )
        for machine, queue_mib, expected in cases:
            with self.subTest(machine=machine), mock.patch.object(gate, "whole_machine_type_budget_mib", return_value=14000):
                policy = gate.type_admission(machine, queue_mib, {"a": 6400.0, "c": 6400.0})
                active = [running[0], module]
                self.assertEqual(policy.next_index(deque([request, test]), active), expected)
                self.assertEqual(policy.next_index(deque([test]), active), 0)
                if machine is sampled:
                    measured = [running[0], replace(module, peak_memory_mib=3000)]
                    self.assertFalse(policy.admits(request, measured))


@final
class MergeGateTypesTests(GateSuitesFixture):
    @override
    def setUp(self) -> None:
        super().setUp()
        _ = cast(object, self.enterContext(mock.patch.object(gate, "push_nightly_result")))

    def run_nightly(self, *, production: str = "", branch: str = "integration") -> subprocess.CompletedProcess[str]:
        arguments = ["--nightly", "--repo", str(self.checkout), "--merge-branch", branch]
        if production:
            arguments.extend(["--production", production])
        else:
            arguments.extend(["--unit", "fixture-merge"])
        owner = nullcontext() if production else mock.patch.object(gate, "nightly_owner", return_value="fixture-showrunner")
        with owner, nightly_child_process(), mock.patch.object(gate, "_sweep_nightly_build_folders"):
            return invoke_cli(gate, lambda: gate.main(arguments), arguments,
                              self.environment, self.root, environment_lock=self.admission.loop_access)

    def test_nightly_checks_all_scripts_with_the_fake_type_checker(self) -> None:
        result = self.run_nightly()

        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        type_calls = [call for call in self.calls() if call["tool"] == "basedpyright"]
        python = self.state / "runner/typecheck-venv/bin/python"
        self.assertCountEqual([call["args"] for call in type_calls],
                              [["--pythonpath", str(python), name] for name in fixture_type_folders(self.suites)])
        checkouts = {Path(call["cwd"]) for call in type_calls}
        checkout, = checkouts
        self.assertNotEqual(checkout, self.checkout)
        self.assertTrue(checkout.is_dir())
        self.assertEqual(build_folders.build_folder_state(checkout), "free")
        self.assertTrue(checkout.is_relative_to(self.fixture_root / "build"))
        self.assertEqual(checkout.parent.name, "fixture-merge")
        record = build_folders.lease_path(checkout)
        self.assertTrue((checkout / "target").is_dir())
        self.assertEqual(json.loads(record.read_text())["commit"], self.base)
        self.assert_all_modules_started()
        self.assertIn("basedpyright: OK", result.stdout)
        history, = self.gate_history()
        self.assertEqual(history["shape"], "types")
        self.assertEqual(self.git(self.origin, "rev-parse", "main"), self.base)

    def test_nightly_type_error_names_the_file_without_requiring_full_test_runs(self) -> None:
        from scripts.production import showrunners

        failing_file = "scripts/fixture.py"
        self.write(self.state / "types-red", "red")
        self.write(self.state / "runner/full-required", "older marker\n")
        with mock.patch.object(showrunners, "tell", return_value="sent to fixture-showrunner") as notice:
            result = self.run_nightly()

        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertIn(failing_file, result.stdout)
        self.assert_all_modules_started()
        notice.assert_called_once()
        arguments = notice.call_args
        assert arguments is not None
        tree = self.git(self.checkout, "rev-parse", "HEAD^{tree}")
        self.assertEqual(arguments.args[:2], ("fixture-showrunner", f"gate-nightly:{tree}"))
        message = cast(str, arguments.args[2])
        self.assertIn(failing_file, message)
        self.assertNotIn("full-required marker exists", message)
        self.assertFalse((self.state / "runner/full-required").exists())
        self.assertEqual(self.git(self.origin, "rev-parse", "main"), self.base)

    def test_nightly_sends_each_type_diagnostic_to_its_author_unit(self) -> None:
        history = self.root / "history"
        source = "scripts/receipt.py"
        hidden_source = "scripts/receipt detail.py"
        wide_source = "scripts/" + ("long" * 45 + "/") * 3 + "wide.py"
        plan = "docs/plans/receipt.md"
        self.write(self.main / "scripts/unknown.py", "VALUE = 3\n")
        main_change = self.commit(self.main, "Change without an author unit")
        _ = self.git(self.checkout, "merge", "--no-ff", "-m", "Merge origin/main into integration", main_change)
        main_merge = self.git(self.checkout, "rev-parse", "HEAD")
        self.write(self.main / "scripts/fast.py", "VALUE = 2\n")
        fast_change = self.commit(self.main, "fast-track(fast): change the value")
        _ = self.git(self.main, "push", "origin", "main")
        _ = self.git(self.unit, "merge", "--no-ff", "-m", "Merge origin/main into unit-phase", fast_change)
        self.write(self.unit / plan, "# Receipt plan\n")
        self.write(self.unit / source, "VALUE = 1\nOTHER = 2\n")
        self.write(self.unit / hidden_source, "DETAIL = 1\n")
        self.write(self.unit / wide_source, "DETAIL = 2\n")
        checkpoint = self.commit(self.unit, "Checkpoint change")
        _ = self.git(self.checkout, "merge", "--no-ff", "-m", "Merge receipt fixture", checkpoint)
        receipt_merge = self.git(self.checkout, "rev-parse", "HEAD")
        _ = self.git(self.checkout, "push", "origin", f"HEAD:{TYPE_CHECK_BRANCH}")
        self.write(self.unit / ".unit.toml", f'plan = "{plan}"\nresponsibilities = []\n')
        production_doc = self.main / "fixture-production.md"
        self.write(production_doc, "# Fixture production\n")

        self.environment["UNIT_HISTORY_DIR"] = str(history)
        with (mock.patch.dict(os.environ, self.environment),
              isolated_staff_file(self.root / "nightly-staff.json", self.environment),
              mock.patch.object(showrunners, "timer_docs", return_value={"fixture-showrunner": production_doc})):
            owner = fixture_member("showrunner", name="fixture-showrunner",
                                   doc=staff.LiveDoc(remote.local_machine(), production_doc))
            receipt_author = fixture_member("unit", name="receipt", parent=owner.id,
                                            worktree=staff.PresentWorktree(remote.local_machine(), self.unit))
            fast_author = fixture_member("unit", name="fast", parent=owner.id)
            recorded_author = fixture_member("unit", name="original", parent=owner.id)
            _ = progress_history.write_merge_receipt(project="origin", phase_id="2", merge_commit=main_merge,
                                                     source_checkpoint=main_change, target_branch=TYPE_CHECK_BRANCH,
                                                     merged_at=1, issue=plan)
            _ = progress_history.write_merge_receipt(project="origin", phase_id="2", merge_commit=receipt_merge,
                                                     source_checkpoint=checkpoint, target_branch=TYPE_CHECK_BRANCH,
                                                     merged_at=2, issue=plan)
            self.assertIsInstance(change_review.merge_producer(receipt_merge), change_review.UnknownProducer)
            with (history / "merge_receipts.jsonl").open("a", encoding="utf-8") as receipts:
                _ = receipts.write("{incomplete\n")

            receipt_lines = (f"{source}:1:1 - error: first", f"{source}:2:1 - error: second")
            fast_line = "scripts/fast.py:1:1 - error: third"
            unknown_line = "scripts/unknown.py:1:1 - error: fourth"
            limit = gate.NIGHTLY_TYPE_DIAGNOSTIC_LINES
            byte_limit = 512
            gate_config = Path(self.environment["CONF_DIR"]) / "gate.conf"
            long_line = f"{source}:1:1 - error: " + "漢" * byte_limit
            for case in ("assigned", "unknown", "test red", "long report", "wide files", "notice failure",
                         "unusable display limit", "AWS paths", "recorded producer"):
                with self.subTest(case=case):
                    display_limit = 2 if case == "unusable display limit" else byte_limit
                    _ = write_config_fixture(gate_config, f"nightly.type_line_bytes={display_limit}\n")
                    self.environment["GATE_STATE_DIR"] = str(self.root / case)
                    expected_author = receipt_author
                    if case == "recorded producer":
                        change_review.record_merge_producer(
                            change_review.KnownMergeProducer(receipt_merge, recorded_author.id))
                        expected_author = recorded_author
                    routed_lines: list[str] = list(receipt_lines)
                    if case == "long report":
                        routed_lines.append(long_line)
                        routed_lines.extend(f"{source}:1:1 - error: finding {i}." for i in range(limit - 2))
                        routed_lines.append(f"{hidden_source}:1:1 - error: omitted file")
                    if case == "wide files":
                        routed_lines.append(f"{wide_source}:1:1 - error: wide path")
                    reported_fast_line = fast_line
                    if case == "AWS paths":
                        remote_root = "/var/lib/gate-trial/repo"
                        routed_lines = [f"{remote_root}/{line}" for line in routed_lines]
                        reported_fast_line = f"{remote_root}/{fast_line}"
                    lines = [*routed_lines, reported_fast_line]
                    if case == "unknown":
                        lines.append(unknown_line)
                    output = "\n".join([*lines, f"{len(lines)} errors, 0 warnings, 0 notes"])
                    type_check = gate.GateJobResult("types", "basedpyright", 1, 0, output,
                                                         kind=gate.GateJobKind.TYPE_CHECK)
                    test = gate.GateJobResult("hooks", "test_first.py", int(case == "test red"), 0, "")
                    run = gate.GateRun((type_check, test), 0, 0)
                    notice_result = "could not tell fixture-showrunner" if case == "notice failure" else "told fixture-showrunner"
                    with (mock.patch.object(gate, "run_gate_suites", return_value=run),
                          mock.patch.object(named_machines, "in_service", return_value=True),
                          mock.patch.object(showrunners, "send_to_address", return_value=showrunners.NoticeDelivery()) as deliver,
                          mock.patch.object(showrunners, "tell", return_value=notice_result) as notice,
                          mock.patch.object(gate, "send_nightly_red", return_value=True) as push):
                        if case == "test red":
                            result = self.run_nightly(production=owner.name, branch=TYPE_CHECK_BRANCH)
                        else:
                            result = self.run_types_only(branch=TYPE_CHECK_BRANCH, production=owner.name, report=True)
                    self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
                    first, second = deliver.call_args_list
                    self.assertEqual(first.args[0], f"session:{expected_author.current_session}")
                    self.assertEqual(second.args[0], f"session:{fast_author.current_session}")
                    first_text = cast(str, first.args[2])
                    second_text = cast(str, second.args[2])
                    notice.assert_called_once()
                    self.assertEqual(notice.call_args.args[0], owner.name)
                    notice_text = cast(str, notice.call_args.args[2])
                    push.assert_not_called()
                    if case == "unusable display limit":
                        for text in (first_text, second_text, notice_text):
                            self.assertIn("nightly.type_line_bytes='2'", text)
                            self.assertNotIn(receipt_lines[0], text)
                        path, = (Path(self.environment["GATE_STATE_DIR"]) / "nightly-red").glob("*.json")
                        saved = gate.read_nightly_red(path)
                        self.assertIsInstance(saved.assignment, gate.NightlyFixAssigned)
                        assert isinstance(saved.assignment, gate.NightlyFixAssigned)
                        self.assertEqual(saved.assignment.unit, receipt_author.id)
                        self.assertIn(receipt_lines[0], saved.failures)
                        self.assertIsInstance(saved.delivery, gate.NightlyPushSuppressed)
                        continue
                    shown = first_text.splitlines()[1:-1]
                    recheck = first_text.splitlines()[-1]
                    if case == "wide files":
                        _ = shown.pop()
                    expected = routed_lines[:limit]
                    if case in ("long report", "wide files"):
                        self.assertLessEqual(len(shown[2].encode()), byte_limit)
                        self.assertTrue(shown[2].endswith("..."))
                        self.assertTrue(routed_lines[2].startswith(shown[2][:-3]))
                        expected[2] = shown[2]
                    if case == "long report":
                        expected.append("2 other diagnostic lines omitted.")
                        self.assertEqual(recheck, "Run `basedpyright 'scripts/receipt detail.py' scripts/receipt.py` "
                                         + "to see every diagnostic in these files.")
                    elif case == "wide files":
                        files_shown = first_text.splitlines()[-2]
                        self.assertLessEqual(len(files_shown.encode()), byte_limit + 80)
                        self.assertTrue(files_shown.startswith("Files include scripts/long"))
                        self.assertEqual(recheck, "Run `basedpyright` on these files to see every diagnostic.")
                    else:
                        self.assertEqual(recheck, f"Run `basedpyright {source}` to see every diagnostic in these files.")
                    self.assertEqual(shown, expected)
                    self.assertEqual(second_text.splitlines()[1:], [
                        reported_fast_line, "Run `basedpyright scripts/fast.py` to see every diagnostic in these files."])
                    self.assertIn("Fix it in your next phase.", first_text)
                    heading = f"Sent to {expected_author.name}:"
                    self.assertIn(heading + "\n" + "\n".join(routed_lines[:len(receipt_lines)]), notice_text)
                    if case == "long report":
                        author_lines = notice_text[notice_text.index(heading):].splitlines()
                        self.assertEqual(author_lines, [heading, *shown[:limit - 1], "5 other diagnostic lines omitted."])
                        self.assertNotIn(long_line, notice_text)
                    elif case == "wide files":
                        self.assertNotIn(wide_source, notice_text)
                        self.assertIn("Sent to fast:\n" + fast_line, notice_text)
                    else:
                        self.assertIn("Sent to fast:\n" + reported_fast_line, notice_text)
                    directory = Path(self.environment["GATE_STATE_DIR"]) / "nightly-red"
                    if case == "test red":
                        self.assertFalse(directory.exists())
                        self.assertIn("Failed modules: hooks/test_first.py.", notice_text)
                        self.assertNotIn("nightly-assigned", notice_text)
                        continue
                    path, = directory.glob("*.json")
                    saved = gate.read_nightly_red(path)
                    if case != "unknown":
                        self.assertIsInstance(saved.assignment, gate.NightlyFixAssigned)
                        assert isinstance(saved.assignment, gate.NightlyFixAssigned)
                        self.assertEqual(saved.assignment.unit, expected_author.id)
                        self.assertIsInstance(saved.delivery, gate.NightlyPushSuppressed)
                        self.assertNotIn("nightly-assigned", notice_text)
                    else:
                        self.assertIsInstance(saved.assignment, gate.NightlyFixUnassigned)
                        self.assertIsInstance(saved.delivery, gate.NightlyPushWaitingForAssignment)
                        self.assertIn(f"nightly-assigned --result {saved.id} --unit UNIT", notice_text)
                    if case == "unknown":
                        self.assertIn(unknown_line, notice_text)
                    if case == "notice failure":
                        self.assertIsInstance(saved.received, gate.NightlyNoticeUnreceived)

    def test_nightly_notice_limits_a_large_type_report_and_keeps_its_summary(self) -> None:
        from scripts.production import showrunners

        diagnostics = [f"scripts/broken_{index}.py:1: error: " + "incompatible type " * 8
                       for index in range(2000)]
        summary = "2000 errors, 0 warnings, 0 notes"
        job = gate.GateJobResult("types", "basedpyright", 1, 0,
            "\n".join([*diagnostics, summary]), kind=gate.GateJobKind.TYPE_CHECK)
        with (mock.patch.object(gate, "nightly_owner", return_value="fixture-showrunner"),
              mock.patch.object(showrunners, "tell", return_value="sent to fixture-showrunner") as notice):
            _ = gate.tell_nightly_red(gate.GateArguments(merge_branch="integration"),
                                        "fixture-tree", [], type_failures=(job,))

        notice.assert_called_once()
        arguments = notice.call_args
        assert arguments is not None
        message = cast(str, arguments.args[2])
        self.assertLess(len(message.encode()), 8000)
        for line in diagnostics[:20]:
            self.assertIn(line, message)
        self.assertNotIn(diagnostics[20], message)
        self.assertIn("1980 other diagnostic lines omitted.", message)
        self.assertIn(summary, message)

    def test_nightly_runner_failure_names_the_jobs_that_run_the_full_suite_again(self) -> None:
        from scripts.production import showrunners

        self.write(Path(self.environment["CONF_DIR"]) / "build_steps.conf",
                   "names.integrate=fixture integrate\nnames.test-all=fixture test all\n"
                   + "names.test-nightly=fixture test nightly\n")
        with (mock.patch.dict(os.environ, self.environment),
              mock.patch.object(gate, "nightly_owner", return_value="fixture-showrunner"),
              mock.patch.object(showrunners, "tell", return_value="sent to fixture-showrunner") as notice):
            _ = gate.tell_nightly_red(gate.GateArguments(merge_branch="integration"), "fixture-tree", [])

        arguments = notice.call_args
        assert arguments is not None
        message = cast(str, arguments.args[2])
        self.assertIn("The fixture test nightly job failed", message)
        self.assertIn("(runner failure)", message)
        self.assertIn("The fixture integrate and fixture test all jobs run the full suite again"
                      + " while the full-required marker exists.", message)
        self.assertNotIn("Tests passed", message)

    def test_type_check_requires_exit_zero_and_a_clean_summary(self) -> None:
        for status, summary, expected in (
            (0, "0 errors, 0 warnings, 0 notes", 0),
            (3, "0 errors, 0 warnings, 0 notes", 1),
            (1, "1 error, 0 warnings, 0 notes", 1),
            (0, "1 error, 0 warnings, 0 notes", 1),
        ):
            with self.subTest(status=status, summary=summary):
                self.write(self.bin / "basedpyright",
                           f"#!{sys.executable}\nprint({summary!r})\nraise SystemExit({status})\n")
                # Exit 3 tests the nightly result when only the exit status indicates failure.
                if status == 1:
                    checker = self.bin / "basedpyright"
                    job = gate.start_gate_job("types", checker, [str(checker)], self.checkout,
                                              self.environment, self.root / "types.log", kind=gate.GateJobKind.TYPE_CHECK)
                    finished = gate.finish_gate_job(job, job.process.wait(timeout=TEST_HANG_GUARD_SECS))
                    self.assertEqual(finished.returncode, expected, finished.output)
                    self.assertIn(summary, finished.output)
                else:
                    result = self.run_nightly()
                    self.assertEqual(result.returncode, expected, result.stdout + result.stderr)
                    self.assertIn("basedpyright: " + ("OK" if expected == 0 else "RED"), result.stdout)

    @gate_suites("hooks")
    def test_types_owns_a_shared_slot_until_it_finishes(self) -> None:
        self.supply_jobserver(b"T")
        start = gate.start_gate_job
        types_pids: list[int] = []

        def observed(suite: str, path: Path, argv: list[str], repo: Path,
                     environment: dict[str, str], log: Path, *,
                kind: gate.GateJobKind = gate.GateJobKind.TEST_MODULE) -> gate.RunningGateJob:
            if suite == "types":
                self.assertEqual(self.jobserver_tokens(), b"")
            job = start(suite, path, argv, repo, environment, log, kind=kind)
            if suite == "types":
                types_pids.append(job.process.pid)
            return job

        with mock.patch.object(gate, "start_gate_job", side_effect=observed):
            result = self.run_nightly()
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(len(types_pids), len(fixture_type_folders(self.suites)))
        self.assertEqual(self.jobserver_tokens(), b"T")

    def test_the_type_check_venv_is_built_once_with_the_pinned_stubs(self) -> None:
        with mock.patch.dict(os.environ, self.environment):
            first, second = gate.typecheck_python(), gate.typecheck_python()
        venv = self.state / "runner" / "typecheck-venv"
        self.assertEqual((first, second), (venv / "bin" / "python", venv / "bin" / "python"))
        self.assertEqual([call["args"] for call in self.calls() if call["tool"] == "uv"],
                         [["venv", "--clear", str(venv)],
                          ["pip", "install", "--python", str(venv / "bin" / "python"),
                           "fake-bpy-module==20260822"]])

    def test_tests_only_refuses_type_check_options(self) -> None:
        for option in ("--type-dirs", "--type-dir"):
            with self.subTest(option=option):
                result = self.run_gate("--tests-only", option, "scripts")
                self.assertEqual(result.returncode, 2, result.stdout + result.stderr)
                self.assertIn(f"unrecognized arguments: {option} scripts", result.stderr)
        self.assertEqual(self.calls(), [])
        self.assertEqual(self.module_events(), [])
        self.assertEqual(self.git(self.checkout, "rev-parse", "HEAD"), self.base)
        self.assert_not_pushed()

    def test_tests_only_runs_modules_without_a_default_type_check(self) -> None:
        result = subprocess.run(
            [*self.gate_command(), "--tests-only", "--repo", str(self.checkout)],
            cwd=self.root, env=self.environment, stdin=subprocess.DEVNULL,
            capture_output=True, text=True, check=False, timeout=TEST_HANG_GUARD_SECS,
        )

        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual([call for call in self.calls() if call["tool"] == "basedpyright"], [])
        self.assert_all_modules_started()
        self.assert_not_pushed()
        history, = self.gate_history()
        self.assertEqual(history["shape"], "tests")

    def test_merge_pushes_modules_without_a_default_type_check(self) -> None:
        result = self.run_gate()

        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual([call for call in self.calls() if call["tool"] == "basedpyright"], [])
        self.assert_all_modules_started()
        self.assertEqual(self.git(self.origin, "rev-parse", "integration"),
                         self.git(self.checkout, "rev-parse", "HEAD"))
        self.assertEqual(self.git(self.origin, "rev-parse", "main"), self.base)

    @gate_suites("lib")
    def test_a_type_check_venv_that_cannot_be_built_is_red_and_names_the_command(self) -> None:
        self.write(self.state / "uv-fails", "fail")
        result = self.run_nightly()
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertIn("basedpyright: RED\n  type-check venv missing: stderr: fixture: no network; build it with: ",
                      result.stdout)
        self.assertIn(" pip install --python ", result.stdout)
        self.assertEqual([call for call in self.calls() if call["tool"] == "basedpyright"], [])
        self.assertRegex(result.stdout, r"(?m)^lib: OK \d+\.\d+s$")
        self.assert_not_pushed()

    def test_a_red_type_stub_does_not_prevent_a_merge_push(self) -> None:
        self.write(self.state / "types-red", "red")
        result = self.run_gate()
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual([call for call in self.calls() if call["tool"] == "basedpyright"], [])
        self.assertEqual(self.git(self.checkout, "rev-parse", "HEAD"), self.git(self.origin, "rev-parse", "integration"))
        self.assertEqual(self.git(self.checkout, "status", "--porcelain"), "")

    def run_types_only(self, *, branch: str = "integration", production: str = "",
                       report: bool = False) -> subprocess.CompletedProcess[str]:
        arguments = ["--types-only", "--repo", str(self.checkout), "--merge-branch", branch]
        if report:
            arguments.append("--nightly-report")
        if production:
            arguments.extend(["--production", production])
        owner = nullcontext() if production else mock.patch.object(gate, "nightly_owner", return_value="fixture-showrunner")
        with owner:
            return invoke_cli(gate, lambda: prepared_gate_main(arguments), arguments,
                              self.environment, self.root, environment_lock=self.admission.loop_access)

    def test_types_only_checks_the_checkout_and_starts_no_test_module(self) -> None:
        result = self.run_types_only()

        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        type_calls = [call for call in self.calls() if call["tool"] == "basedpyright"]
        python = self.state / "runner/typecheck-venv/bin/python"
        self.assertCountEqual([call["args"] for call in type_calls],
                              [["--pythonpath", str(python), name] for name in fixture_type_folders(self.suites)])
        self.assertEqual(self.module_events(), [])
        self.assertIn("basedpyright: OK", result.stdout)
        push = cast(mock.MagicMock, gate.push_nightly_result)
        push.assert_not_called()
        self.assertFalse((self.state / "runner/nightly-red").exists())
        self.assertEqual(self.git(self.origin, "rev-parse", "main"), self.base)

    def test_types_only_fails_on_one_group_and_prints_shared_diagnostic_once(self) -> None:
        self.write(self.bin / "basedpyright", "#!" + sys.executable + '''
import sys
print("scripts/shared.py:1:1 - warning: shared diagnostic")
if sys.argv[-1] == "scripts/hooks":
    print("scripts/hooks/test_first.py:1:1 - error: bad override")
    print("1 error, 1 warning, 0 notes")
    raise SystemExit(1)
print("0 errors, 0 warnings, 0 notes")
''')
        result = self.run_types_only()
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertEqual(result.stdout.count("basedpyright: RED"), 1)
        self.assertEqual(result.stdout.count("shared diagnostic"), 1)
        self.assertIn("bad override", result.stdout)
        self.assertEqual(self.module_events(), [])

    def test_types_only_red_tells_the_owner_and_keeps_the_full_required_marker(self) -> None:
        failing_file = "scripts/fixture.py"
        self.write(self.state / "types-red", "red")
        self.write(self.state / "runner/full-required", "older marker\n")
        with mock.patch.object(showrunners, "tell", return_value="sent to fixture-showrunner") as notice:
            result = self.run_types_only(report=True)

        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertIn(failing_file, result.stdout)
        self.assertEqual(self.module_events(), [])
        notice.assert_called_once()
        arguments = notice.call_args
        assert arguments is not None
        tree = self.git(self.checkout, "rev-parse", "HEAD^{tree}")
        self.assertEqual(arguments.args[:2], ("fixture-showrunner", f"gate-nightly:{tree}"))
        message = cast(str, arguments.args[2])
        self.assertIn(failing_file, message)
        self.assertIn("This run checks types only. A type failure does not require full test runs.", message)
        self.assertNotIn("Tests passed", message)
        self.assertNotIn("full-required marker exists", message)
        # No test module ran, so the marker from an older run stays.
        self.assertEqual((self.state / "runner/full-required").read_text(), "older marker\n")
        cast(mock.MagicMock, gate.push_nightly_result).assert_not_called()
        self.assertFalse((self.state / "runner/nightly-red").exists())


class NightlyClock(datetime):
    current: ClassVar[datetime] = datetime(2026, 11, 11, 8, 0, tzinfo=UTC)

    @classmethod
    @override
    def now(cls, tz: tzinfo | None = None) -> datetime:
        return cls.current.astimezone(tz) if tz is not None else cls.current.replace(tzinfo=None)


@final
class NightlyPushTests(unittest.TestCase):
    root: Path = Path()
    commit: str = ""
    tree: str = ""
    next_run = "Tue 11-24 00:53 PST"

    @property
    def fixer(self) -> staff.StaffRow:
        row = staff.snapshot().by_path("sdlc/fixes")
        assert row is not None
        return row

    @override
    def setUp(self) -> None:
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        config = self.root / "config"
        _ = copy_config_fixture(Path(__file__).resolve().parents[2] / "config", config)
        _ = write_config_fixture(config / "gate.conf",
            "nightly_result_push=on\nnightly_assign_minutes=30\n")
        _ = cast(object, self.enterContext(mock.patch.dict(os.environ, {
            "HOME": str(self.root), "CONF_DIR": str(config),
            "GATE_STATE_DIR": str(self.root / "state"), "USER_ZONE": "America/New_York"})))
        _ = self.enterContext(isolated_staff_file(self.root / "staff.json", {}))
        owner = fixture_member("showrunner", name="sdlc")
        _ = fixture_member("unit", name="fixes", parent=owner.id)
        environment = fixture_git_environment(self.root)
        _ = subprocess.run(["git", "init", "-q", str(self.root)], check=True, env=environment)
        self.commit = commit_repository(self.root, "Nightly checkout", allow_empty=True, env=environment)
        self.tree = gate.checked_git(self.root, "rev-parse", "HEAD^{tree}")

    @contextmanager
    def execution(self, run: gate.GateRun | Exception) -> Generator[mock.MagicMock, None, None]:
        with (mock.patch.object(gate, "nightly_git", return_value=""),
              mock.patch.object(gate, "nightly_owner", return_value="sdlc"),
              mock.patch.object(nightly_schedule, "nightly_next_run", return_value=self.next_run),
              mock.patch.object(gate, "_sweep_nightly_build_folders"),
              mock.patch.object(gate, "checked_gate_target", return_value="natedev"),
              mock.patch.object(gate, "run_gate_suites", return_value=run,
                                side_effect=run if isinstance(run, Exception) else None),
              mock.patch.object(showrunners, "tell", return_value="told sdlc"),
              mock.patch.object(showrunners, "registered_showrunners", return_value=showrunners.ShowrunnerDiscovery([
                  showrunners.Showrunner(name="sdlc", session="sdlc", socket="/fixture.sock",
                                         address="session:sdlc", zone="", doc="")])),
              mock.patch.object(showrunners, "send_to_address", return_value=showrunners.NoticeDelivery(("told sdlc",))),
              mock.patch.object(nightly_run, "log_place", return_value="journalctl --user -u claude-nightly.service"),
              mock.patch.object(subprocess, "run", return_value=subprocess.CompletedProcess(
                  [], 0, "SENT: fixture\n", "")) as sent):
            yield sent

    def nightly(self) -> int:
        args = gate.GateArguments(merge_branch="main", unit="fixture-merge", production="sdlc",
                                  nightly_copy_commit=self.commit)
        return gate.nightly(args, self.root)

    def launch_nightly(self) -> int:
        args = gate.GateArguments(repo=str(self.root), merge_branch="main", unit="fixture-merge", production="sdlc")
        with build_folders.use_build_root(self.root / "build"):
            return gate.launch_nightly(args)

    def daily(self) -> int:
        args = gate.GateArguments(merge_branch="main", production="sdlc", types_only=True, prepared_copy=True,
                                  nightly_report=True)
        with mock.patch.object(named_machines, "in_service", return_value=True):
            return gate.type_check(args, self.root, lambda: "natedev")

    def test_daily_push_describes_the_failed_type_check(self) -> None:
        from scripts.notify import push_texts

        red_types = gate.GateJobResult("types", "basedpyright", 1, 0,
            "5 errors, 2 warnings, 0 notes\ndiagnostic\n3 errors, 1 warning, 0 notes",
            kind=gate.GateJobKind.TYPE_CHECK)
        cases = (
            (gate.GateRun((red_types,), 0, 0), "failed with 3 errors, 1 warning, 0 notes"),
            (GateRefused("runner failed"), "did not run"),
        )
        finished = datetime(2026, 11, 11, 8, 0, tzinfo=UTC)
        for run, types in cases:
            with (self.subTest(types=types), tempfile.TemporaryDirectory() as directory,
                  mock.patch.dict(os.environ, {"GATE_STATE_DIR": directory}), self.execution(run) as sent,
                  mock.patch.object(gate, "datetime", NightlyClock), redirect_stdout(io.StringIO())):
                NightlyClock.current = finished
                self.assertEqual(self.daily(), 1)
                sent.assert_not_called()
                path, = (Path(directory) / "nightly-red").glob("*.json")
                NightlyClock.current += timedelta(minutes=30)
                self.assertEqual(gate.main(["nightly-check"]), 0)
                sent.assert_called_once()
                command = cast(list[str], sent.call_args.args[0])
                for flag, value in (("--text-id", "nightly.unassigned"), ("--need", "note"),
                                    ("--key", f"nightly-result:{path.stem}")):
                    self.assertEqual(command[command.index(flag) + 1], value)
                values = dict(command[i + 1].split("=", 1) for i, word in enumerate(command) if word == "--value")
                self.assertEqual(values, {"minutes": "30", "types": types, "tests": "not part of this check"})
                rendered = push_texts.render("nightly.unassigned", **values)
                self.assertEqual(rendered.posted_title, "Nightly check failed: no fix assigned")
                self.assertEqual(rendered.message, f"No unit took the fix in 30 minutes.\nType check: {types}.\n"
                                 + "Tests: not part of this check.")
                self.assertNotIn("--priority", command)

    def test_assignment_suppresses_each_daily_red_result(self) -> None:
        from scripts.maintenance import herdr_upkeep
        from scripts.herdr import herdr, detection_rules
        from scripts.accounts import accounts
        from scripts.production import the_list

        run = gate.GateRun((gate.GateJobResult("types", "basedpyright", 1, 0,
            "FAIL: saved branch differs", kind=gate.GateJobKind.TYPE_CHECK),), 0, 0)
        finished = datetime(2026, 11, 11, 8, 0, tzinfo=UTC)
        for route in ("assignment", "maintenance", "notice failure", "assignment race", "busy lock"):
            with (self.subTest(route=route), tempfile.TemporaryDirectory() as directory,
                  mock.patch.dict(os.environ, {"GATE_STATE_DIR": directory}),
                  self.execution(run) as sent, mock.patch.object(gate, "datetime", NightlyClock),
                  mock.patch.object(showrunners, "tell", return_value="told sdlc") as notice,
                  redirect_stdout(io.StringIO())):
                NightlyClock.current = finished
                result_directory = Path(directory) / "nightly-red"
                if route == "notice failure":
                    notice.return_value = "could not tell sdlc: offline"
                if route == "busy lock":
                    result_directory.mkdir()
                    attempted = Event()
                    flock = fcntl.flock

                    def observed_lock(fd: TextIO, operation: int) -> None:
                        if operation & fcntl.LOCK_NB:
                            try:
                                flock(fd, operation)
                            finally:
                                attempted.set()
                            return
                        attempted.set()
                        flock(fd, operation)

                    with (result_directory / "lock").open("a") as held:
                        flock(held, fcntl.LOCK_EX)
                        with ThreadPoolExecutor(max_workers=1) as executor:
                            with mock.patch.object(fcntl, "flock", side_effect=observed_lock):
                                future = executor.submit(self.daily)
                                try:
                                    self.assertTrue(attempted.wait(TEST_HANG_GUARD_SECS))
                                finally:
                                    flock(held, fcntl.LOCK_UN)
                                self.assertEqual(future.result(timeout=TEST_HANG_GUARD_SECS), 1)
                else:
                    self.assertEqual(self.daily(), 1)

                sent.assert_not_called()
                notice.assert_called_once()
                self.assertIn("FAIL: saved branch differs", cast(str, notice.call_args.args[2]))
                record_path, = result_directory.glob("*.json")
                saved = gate.read_nightly_red(record_path)
                self.assertEqual(saved.tree, self.tree)
                self.assertIn("FAIL: saved branch differs", saved.failures)
                self.assertEqual(saved.finished, finished.isoformat())
                if route == "notice failure":
                    self.assertIsInstance(saved.received, gate.NightlyNoticeUnreceived)
                else:
                    self.assertEqual(saved.received, gate.NightlyNoticeReceived(finished.isoformat()))
                assignment = ["nightly-assigned", "--result", record_path.stem, "--unit", str(self.fixer.id)]
                NightlyClock.current += timedelta(minutes=30 if route == "assignment race" else 5)
                save = gate.save_nightly_red

                def racing_check(directory: Path, result: gate.NightlyRedResult) -> None:
                    with redirect_stderr(io.StringIO()) as errors:
                        self.assertEqual(gate.main(["nightly-check"]), 1)
                    self.assertIn("another nightly result operation is running", errors.getvalue())
                    save(directory, result)

                race = mock.patch.object(gate, "save_nightly_red", side_effect=racing_check)
                with race if route == "assignment race" else nullcontext():
                    self.assertEqual(gate.main(assignment), 0)
                assigned = gate.read_nightly_red(record_path)
                self.assertEqual(assigned.assignment, gate.NightlyFixAssigned(
                    str(self.fixer.id), NightlyClock.current.isoformat()))
                self.assertIsInstance(assigned.delivery, gate.NightlyPushSuppressed)
                expected_receipt = NightlyClock.current if route == "notice failure" else finished
                self.assertEqual(assigned.received, gate.NightlyNoticeReceived(expected_receipt.isoformat()))
                NightlyClock.current = finished + timedelta(hours=1)
                if route == "maintenance":
                    with (mock.patch.object(herdr, "restore_server"),
                          mock.patch.object(herdr, "live_sessions", return_value=[]),
                          mock.patch.object(herdr, "save_shared_layout"),
                          mock.patch.object(detection_rules, "refresh"),
                          mock.patch.object(accounts, "producer_upkeep_members", return_value=[]),
                          mock.patch.object(the_list, "start_scheduled_job")):
                        herdr_upkeep.upkeep()
                with redirect_stdout(io.StringIO()) as repeated:
                    self.assertEqual(gate.main(assignment), 0)
                    self.assertEqual(gate.main(assignment), 0)
                    self.assertEqual(gate.main(["nightly-check"]), 0)
                self.assertIn("unchanged", repeated.getvalue())
                notice.assert_called_once()
                sent.assert_not_called()
                self.assertEqual(gate.read_nightly_red(record_path), assigned)

    def test_nightly_check_retries_an_unassigned_push_without_claiming_receipt(self) -> None:
        run = gate.GateRun((gate.GateJobResult("types", "basedpyright", 1, 0, "",
            kind=gate.GateJobKind.TYPE_CHECK),), 0, 0)
        finished = datetime(2026, 11, 11, 8, 0, tzinfo=UTC)
        unavailable = subprocess.CompletedProcess([], 3, "", "sender unavailable")
        accepted = subprocess.CompletedProcess([], 0, "SENT: fixture\n", "")
        with (self.execution(run) as sent, mock.patch.object(gate, "datetime", NightlyClock),
              mock.patch.object(showrunners, "tell", return_value="could not tell sdlc: offline"),
              mock.patch.object(showrunners, "send_to_address",
                  return_value=showrunners.NoticeDelivery(("could not tell sdlc: offline",), ("sdlc",))),
              redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO())):
            path = self.red_daily(finished)
            saved = gate.read_nightly_red(path)
            self.assertIsInstance(saved.received, gate.NightlyNoticeUnreceived)
            self.assertIsInstance(saved.assignment, gate.NightlyFixUnassigned)
            sent.side_effect = [unavailable, accepted]
            NightlyClock.current += timedelta(minutes=30)
            self.assertEqual(gate.main(["nightly-check"]), 1)
            self.assertEqual(gate.read_nightly_red(path), saved)
            NightlyClock.current += timedelta(minutes=30)
            self.assertEqual(gate.main(["nightly-check"]), 0)
            self.assertEqual(gate.main(["nightly-check"]), 0)

        first, retry = sent.call_args_list
        command = cast(list[str], retry.args[0])
        self.assertEqual(first.args[0], command)
        self.assertEqual(command[command.index("--key") + 1], f"nightly-result:{path.stem}")
        self.assertEqual(command[command.index("--text-id") + 1], "nightly.unassigned")
        self.assertFalse(any(word.startswith(("received=", "unit=")) for word in command))
        updated = gate.read_nightly_red(path)
        self.assertEqual(updated.received, saved.received)
        self.assertEqual(updated.assignment, saved.assignment)
        self.assertIsInstance(updated.delivery, gate.NightlyPushAccepted)

    def test_nightly_check_does_not_repeat_a_push_after_an_acceptance_save_failure(self) -> None:
        from scripts.message import send, send_result

        run = gate.GateRun((gate.GateJobResult("types", "basedpyright", 1, 0, "",
            kind=gate.GateJobKind.TYPE_CHECK),), 0, 0)
        state = self.root / "state"
        sessions = state / "sessions"
        sessions.mkdir(parents=True)
        save = gate.save_nightly_red

        def invoke_sender(command: list[str], **options: object) -> subprocess.CompletedProcess[str]:
            del options
            result = send.send(send.parse(command[2:] + ["--here"]))
            return subprocess.CompletedProcess(command, send_result.EXIT[result.outcome], result.detail, "")

        def fail_acceptance_save(directory: Path, result: gate.NightlyRedResult) -> None:
            if isinstance(result.delivery, gate.NightlyPushAccepted):
                raise OSError("fixture: accepted result save failed")
            save(directory, result)

        with (self.execution(run) as sent, mock.patch.object(gate, "datetime", NightlyClock),
              mock.patch.object(send, "STATE", state / "message"),
              mock.patch.object(send, "SESSIONS", sessions),
              mock.patch.dict(os.environ, {"NOTIFIER_SESSIONS_DIR": str(sessions)}),
              mock.patch.object(send, "user", return_value=send.Result("sent", "fixture phone")) as phone,
              redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO())):
            path = self.red_daily(datetime(2026, 11, 11, 8, 0, tzinfo=UTC))
            NightlyClock.current += timedelta(minutes=30)
            sent.side_effect = invoke_sender
            with mock.patch.object(gate, "save_nightly_red", side_effect=fail_acceptance_save):
                self.assertEqual(gate.main(["nightly-check"]), 1)
            self.assertIsInstance(gate.read_nightly_red(path).delivery, gate.NightlyPushWaitingForAssignment)
            self.assertEqual(gate.main(["nightly-check"]), 0)
            self.assertEqual(gate.main(["nightly-check"]), 0)
            self.assertIsInstance(gate.read_nightly_red(path).delivery, gate.NightlyPushAccepted)
            phone.assert_called_once()
            message = cast(send.Message, phone.call_args.args[0])
            self.assertEqual(message.summary, "Nightly check failed: no fix assigned")
            self.assertEqual(message.text, "No unit took the fix in 30 minutes.\nType check: failed.\n"
                             + "Tests: not part of this check.")

    def red_daily(self, finished: datetime) -> Path:
        NightlyClock.current = finished
        self.assertEqual(self.daily(), 1)
        record_path, = (self.root / "state/nightly-red").glob("*.json")
        return record_path

    def test_an_unassigned_daily_red_pushes_once_at_the_assignment_deadline(self) -> None:
        run = gate.GateRun((gate.GateJobResult("types", "basedpyright", 1, 0, "",
            kind=gate.GateJobKind.TYPE_CHECK),), 0, 0)
        finished = datetime(2026, 11, 11, 8, 0, tzinfo=UTC)
        with (self.execution(run) as sent, mock.patch.object(gate, "datetime", NightlyClock),
              redirect_stdout(io.StringIO())):
            path = self.red_daily(finished)
            for minutes, expected in ((0, 0), (29, 0), (30, 1), (31, 1), (90, 1), (24 * 60, 1)):
                NightlyClock.current = finished + timedelta(minutes=minutes)
                self.assertEqual(gate.main(["nightly-check"]), 0)
                self.assertEqual(sent.call_count, expected)
            self.assertIsInstance(gate.read_nightly_red(path).delivery, gate.NightlyPushAccepted)

    def test_nightly_check_sends_the_due_push_before_owner_alerts(self) -> None:
        finished = datetime(2026, 11, 11, 8, 0, tzinfo=UTC)
        deadline = finished + timedelta(minutes=30)
        older = finished - timedelta(days=1)
        for backlog in ("nightly-red", "main-red"):
            with (self.subTest(backlog=backlog), tempfile.TemporaryDirectory() as directory,
                  mock.patch.dict(os.environ, {"GATE_STATE_DIR": directory}),
                  self.execution(gate.GateRun((), 0, 0)) as sent, mock.patch.object(gate, "datetime", NightlyClock),
                  redirect_stdout(io.StringIO())):
                state = Path(directory)
                nightly = state / "nightly-red"
                nightly.mkdir()
                due = gate.NightlyRedResult("due", "main", self.tree, finished.isoformat(), (),
                    "failed", "not part of this check", delivery=gate.NightlyPushWaitingForAssignment(deadline.isoformat()))
                gate.save_nightly_red(nightly, due)
                if backlog == "nightly-red":
                    gate.save_nightly_red(nightly, gate.NightlyRedResult("a-older", "main", self.tree,
                        older.isoformat(), (), "failed", "not part of this check",
                        delivery=gate.NightlyPushAccepted(older.isoformat())))
                else:
                    main = state / "main-red"
                    main.mkdir()
                    gate.save_main_red(main, gate.MainRedResult("older", "test/example.py", self.commit,
                        self.tree, self.commit, older.isoformat(), "sdlc", ()))

                def deliver(_address: str, _key: str, _text: str, *, recipient: str,
                            sender: str) -> showrunners.NoticeDelivery:
                    del sender
                    sent.assert_called_once()
                    self.assertIsInstance(gate.read_nightly_red(nightly / "due.json").delivery, gate.NightlyPushAccepted)
                    return showrunners.NoticeDelivery((f"told {recipient}",))

                NightlyClock.current = deadline
                with mock.patch.object(showrunners, "send_to_address", side_effect=deliver) as alerts:
                    if backlog == "main-red":
                        with gate.main_red_lock(), redirect_stderr(io.StringIO()):
                            self.assertEqual(gate.main(["nightly-check"]), 1)
                        alerts.assert_not_called()
                        sent.assert_not_called()
                    self.assertEqual(gate.main(["nightly-check"]), 0)
                sent.assert_called_once()
                self.assertEqual(alerts.call_count, 2)

    def test_an_unassigned_red_alerts_the_production_owner_each_window_until_assigned(self) -> None:
        from scripts.accounts import accounts
        from scripts.herdr import detection_rules, herdr
        from scripts.maintenance import herdr_upkeep
        from scripts.production import the_list

        run = gate.GateRun((gate.GateJobResult("types", "basedpyright", 1, 0, "",
            kind=gate.GateJobKind.TYPE_CHECK),), 0, 0)
        finished = datetime(2026, 11, 11, 8, 0, tzinfo=UTC)
        with (self.execution(run) as sent, mock.patch.object(gate, "datetime", NightlyClock),
              redirect_stdout(io.StringIO())):
            record_path = self.red_daily(finished)
            alerts = cast(mock.MagicMock, showrunners.send_to_address)
            alerts.reset_mock()
            for minutes, expected in ((29, 0), (30, 1), (32, 1), (59, 1), (60, 2), (61, 2)):
                NightlyClock.current = finished + timedelta(minutes=minutes)
                if minutes == 30:
                    with (mock.patch.object(herdr, "restore_server"),
                          mock.patch.object(herdr, "live_sessions", return_value=[]),
                          mock.patch.object(herdr, "save_shared_layout"),
                          mock.patch.object(detection_rules, "refresh"),
                          mock.patch.object(accounts, "producer_upkeep_members", return_value=[]),
                          mock.patch.object(the_list, "start_scheduled_job")):
                        herdr_upkeep.upkeep()
                else:
                    self.assertEqual(gate.main(["nightly-check"]), 0)
                self.assertEqual(alerts.call_count, expected, f"minute {minutes}")
                self.assertEqual(sent.call_count, min(1, expected), f"minute {minutes}")
            address, key, text = cast(tuple[str, str, str], alerts.call_args.args)
            self.assertEqual(address, "session:sdlc")
            self.assertEqual(alerts.call_args.kwargs["recipient"], "sdlc")
            self.assertEqual(key, f"gate-nightly-unassigned:{record_path.stem}")
            self.assertIn(f"nightly-assigned --result {record_path.stem} --unit UNIT", text)
            self.assertIn("Type check: failed. Full tests: not part of this check.", text)
            sent.assert_called_once()
            alerts.return_value = showrunners.NoticeDelivery(("could not tell sdlc: offline",), ("sdlc",))
            NightlyClock.current = finished + timedelta(minutes=90)
            self.assertEqual(gate.main(["nightly-check"]), 0)
            NightlyClock.current = finished + timedelta(minutes=92)
            self.assertEqual(gate.main(["nightly-check"]), 0)
            self.assertEqual(alerts.call_count, 4)
            alerts.return_value = showrunners.NoticeDelivery(("told sdlc",))
            self.assertEqual(gate.main(["nightly-assigned", "--unit", str(self.fixer.id)]), 0)
            sent.assert_called_once()
            NightlyClock.current = finished + timedelta(minutes=180)
            self.assertEqual(gate.main(["nightly-check"]), 0)
            self.assertEqual(alerts.call_count, 4)
            sent.assert_called_once()

    def test_a_unit_director_of_another_production_can_take_the_fix(self) -> None:
        builds = fixture_member("showrunner", name="builds")
        queue = fixture_member("unit", name="queue", parent=builds.id)
        run = gate.GateRun((gate.GateJobResult("types", "basedpyright", 1, 0, "",
            kind=gate.GateJobKind.TYPE_CHECK),), 0, 0)
        for reference in ("builds/queue", str(queue.id)):
            with (self.subTest(reference=reference), tempfile.TemporaryDirectory() as directory,
                  mock.patch.dict(os.environ, {"GATE_STATE_DIR": directory}),
                  self.execution(run) as sent, redirect_stdout(io.StringIO())):
                self.assertEqual(self.daily(), 1)
                self.assertEqual(gate.main(["nightly-assigned", "--unit", reference]), 0)
                path, = (Path(directory) / "nightly-red").glob("*.json")
                assignment = gate.read_nightly_red(path).assignment
                self.assertIsInstance(assignment, gate.NightlyFixAssigned)
                assert isinstance(assignment, gate.NightlyFixAssigned)
                self.assertEqual(assignment.unit, queue.id)
                sent.assert_not_called()
        with self.execution(run), redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
            self.assertEqual(self.daily(), 1)
            self.assertNotEqual(gate.main(["nightly-assigned", "--unit", "builds"]), 0)

    def test_off_disables_unassigned_and_not_run_pushes(self) -> None:
        from scripts.notify import push_texts

        run = GateRefused("runner failed")
        with (self.execution(run) as sent, mock.patch.object(push_texts, "render") as render,
              mock.patch.object(gate, "datetime", NightlyClock), redirect_stdout(io.StringIO())):
            path = self.red_daily(datetime(2026, 11, 11, 8, 0, tzinfo=UTC))
            _ = write_config_fixture(self.root / "config/gate.conf", "nightly_result_push=off\n")
            NightlyClock.current += timedelta(minutes=30)
            self.assertEqual(gate.main(["nightly-check"]), 0)
            self.assertIsInstance(gate.read_nightly_red(path).delivery, gate.NightlyPushWaitingForAssignment)
            with mock.patch.object(gate, "nightly_git", side_effect=OSError("fetch failed")):
                with self.assertRaisesRegex(OSError, "fetch failed"):
                    _ = self.launch_nightly()
            sent.assert_not_called()
            render.assert_not_called()

    def test_full_nightly_reports_failed_modules_without_saving_a_result(self) -> None:
        jobs = tuple(gate.GateJobResult("test", f"test_{i}.py", 1, 0, "") for i in range(10))
        cases: tuple[tuple[str, gate.GateRun | GateRefused, list[str]], ...] = (
            ("one failure", gate.GateRun(jobs[:1], 0, 0), ["test/test_0.py"]),
            ("many failures", gate.GateRun(jobs, 0, 0), [f"test/test_{i}.py" for i in range(10)]),
            ("runner failure", GateRefused("runner failed"), ["runner/suite-run"]),
            ("empty", gate.GateRun((), 0, 0), []),
        )
        for name, run, failed in cases:
            with (self.subTest(name=name), self.execution(run) as sent,
                  mock.patch.object(named_machines, "in_service", return_value=True),
                  mock.patch.object(showrunners, "tell", return_value="told sdlc") as notice,
                  redirect_stdout(io.StringIO())):
                self.assertEqual(self.nightly(), 1)
                sent.assert_not_called()
                notice.assert_called_once()
                self.assertIn("Failed modules: " + (", ".join(failed) or "(runner failure)"),
                              cast(str, notice.call_args.args[2]))
                saved = cast(dict[str, object], json.loads((self.root / "state/full-required").read_text()))
                self.assertEqual(saved["failed_modules"], failed)
                self.assertFalse((self.root / "state/nightly-red").exists())

    def test_phone_push_fits_a_legacy_test_summary(self) -> None:
        from scripts.notify import push_texts
        from scripts.notify.phone_footer import MESSAGE_MAX, phone_footer, sender_name

        summary = "failed in production/test_render.py"
        for tests, expected in ((summary, summary), (summary + ", " + "a" * MESSAGE_MAX, "failed")):
            with self.subTest(expected=expected):
                values = nightly_run.unassigned_values("did not run", tests, 30)
                rendered = push_texts.render("nightly.unassigned", **values)
                footer = phone_footer(sender_name(rendered.sender), rendered.id)
                self.assertLessEqual(len(rendered.phone_message + footer), MESSAGE_MAX)
                self.assertEqual(values["tests"], expected)

    def test_success_skips_rendering_and_full_nightly_clears_the_marker(self) -> None:
        from scripts.notify import push_texts

        run = gate.GateRun((gate.GateJobResult("types", "basedpyright", 0, 0, "",
            kind=gate.GateJobKind.TYPE_CHECK),), 0, 0)
        marker = self.root / "state/full-required"
        marker.parent.mkdir()
        _ = marker.write_text("older marker")
        with self.execution(run) as sent, mock.patch.object(push_texts, "render") as render:
            self.assertEqual(self.daily(), 0)
            self.assertEqual(marker.read_text(), "older marker")
            self.assertEqual(self.nightly(), 0)
            self.assertFalse(marker.exists())
            self.assertFalse((self.root / "state/nightly-red").exists())
            render.assert_not_called()
            sent.assert_not_called()

    def test_push_errors_leave_the_daily_failure_pending_and_keep_the_marker(self) -> None:
        from scripts.notify import push_texts

        run = gate.GateRun((gate.GateJobResult("types", "basedpyright", 1, 0, "",
            kind=gate.GateJobKind.TYPE_CHECK),), 0, 0)
        marker = self.root / "state/full-required"
        marker.parent.mkdir()
        _ = marker.write_text("older marker")
        with (self.execution(run) as sent, mock.patch.object(gate, "datetime", NightlyClock),
              redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()) as errors):
            path = self.red_daily(datetime(2026, 11, 11, 8, 0, tzinfo=UTC))
            NightlyClock.current += timedelta(minutes=30)
            with mock.patch.object(push_texts, "render", side_effect=ImportError("render unavailable")):
                self.assertEqual(gate.main(["nightly-check"]), 1)
                sent.assert_not_called()
                self.assertIn("render unavailable", errors.getvalue())
            sent.side_effect = OSError("cannot start sender")
            self.assertEqual(gate.main(["nightly-check"]), 1)
            self.assertIn("cannot start sender", errors.getvalue())
            self.assertIsInstance(gate.read_nightly_red(path).delivery, gate.NightlyPushWaitingForAssignment)
            self.assertEqual(marker.read_text(), "older marker")

    def assert_not_run_push(self, command: list[str], reason: str) -> None:
        from scripts.notify import push_texts

        text_id = command[command.index("--text-id") + 1]
        self.assertEqual(text_id, "nightly.not_run")
        values = dict(command[i + 1].split("=", 1) for i, word in enumerate(command) if word == "--value")
        self.assertEqual(values, {"reason": reason, "action": "", "next_run": self.next_run})
        rendered = push_texts.render(text_id, **values)
        self.assertEqual(rendered.posted_title, "Nightly check did not run")
        self.assertEqual(rendered.message, f"Why: {reason}.\nNext run: {self.next_run}.")

    def test_nightly_next_run_uses_the_timer_schedule_and_user_zone(self) -> None:
        now = datetime(2026, 11, 24, 8, 54, tzinfo=UTC)
        upcoming = datetime(2026, 11, 25, 8, 53, tzinfo=UTC)
        elapsed = upcoming - timedelta(days=1)
        calendar = "*-*-* 03:53:00 America/New_York"
        for reported_start in (upcoming, elapsed):
            timestamp = f"@{int(reported_start.timestamp())}"
            timer = f"TimersCalendar={{ OnCalendar={calendar} ; next_elapse={timestamp} }}\n"
            results = [subprocess.CompletedProcess([], 0, timer + f"NextElapseUSecRealtime={timestamp}\n", "")]
            if reported_start == elapsed:
                results.append(subprocess.CompletedProcess([], 0,
                    "Next elapse: Wed 2026-11-25 03:53:00 EST\n"
                    + "    (in UTC): Wed 2026-11-25 08:53:00 UTC\n", ""))
            with (self.subTest(reported_start=reported_start), mock.patch.dict(os.environ, {"USER_ZONE": "America/Los_Angeles"}),
                  mock.patch.object(nightly_schedule, "datetime", NightlyClock),
                  mock.patch.object(subprocess, "run", side_effect=results) as run):
                NightlyClock.current = now
                self.assertEqual(nightly_schedule.nightly_next_run(), "Wed 11-25 00:53 PST")
                self.assertEqual(run.call_count, len(results))
                self.assertEqual(run.call_args_list[0].args[0][-1], "claude-nightly.timer")
                if reported_start == elapsed:
                    self.assertEqual(run.call_args_list[1].args[0],
                                     ["systemd-analyze", "calendar", f"--base-time=@{int(now.timestamp())}", calendar])

    def test_setup_failure_push_preserves_the_exception(self) -> None:
        _ = gate.checked_git(self.root, "update-ref", "refs/remotes/origin/main", self.commit)
        good = gate.GateRun((gate.GateJobResult("test", "ok", 0, 0, ""),), 0, 0)
        for stage in ("fetch", "standing"):
            failure = GateRefused(stage + " failed\nconnection closed")
            with self.subTest(stage=stage), self.execution(good) as sent:
                with (mock.patch.object(gate, "nightly_git", side_effect=["", failure]) if stage == "fetch"
                      else mock.patch.object(copies, "standing", side_effect=failure)):
                    with self.assertRaises(GateRefused) as caught, redirect_stdout(io.StringIO()):
                        _ = self.launch_nightly()
                self.assertIs(caught.exception, failure)
                sent.assert_called_once()
                command = cast(list[str], sent.call_args.args[0])
                self.assert_not_run_push(command, f"{stage} failed connection closed")
                self.assertEqual(command[command.index("--key") + 1], "nightly-result")
                self.assertEqual(command[command.index("--need") + 1], "note")
                self.assertIn(f"reason={stage} failed connection closed", command)
                self.assertIn("action=", command)
                self.assertNotIn("--priority", command)

    def test_nightly_without_a_guest_verdict_publishes_the_reason_and_keeps_the_status(self) -> None:
        for failure, status in (
                (gate.MacLinuxTookNoRun("fixture guest did not start"), MAC_LINUX_PRELAUNCH_REFUSED_STATUS),
                (GateResultUnknown("fixture guest gave no verdict"), GATE_RESULT_UNKNOWN_STATUS)):
            with (self.subTest(status=status), self.execution(failure) as sent,
                  nightly_child_checkout(self.root), redirect_stdout(io.StringIO()),
                  redirect_stderr(io.StringIO()) as errors):
                self.assertEqual(gate.main(["--nightly", "--merge-branch", "main",
                                            "--unit", "fixture-merge", "--repo", str(self.root),
                                            "--nightly-copy-commit", self.commit]), status)
                self.assertEqual(errors.getvalue(), f"{failure}\n")
                notices = [command for call in sent.call_args_list
                           if "--text-id" in (command := cast(list[str], call.args[0]))]
                self.assertEqual(len(notices), 1, sent.call_args_list)
                command, = notices
                self.assert_not_run_push(command, str(failure))
                self.assertIn(f"reason={failure}", command)

    def test_nightly_with_no_result_tells_the_owner_the_job_the_error_and_the_log(self) -> None:
        stages: tuple[tuple[str, BaseException, str], ...] = (
            ("nightly_git", GateRefused("nightly git fetch origin: connection closed."), "nightly git fetch origin: connection closed"),
            ("run_gate_suites", gate.MacLinuxTookNoRun("Mac Linux guest\ntook no run"), "Mac Linux guest took no run"),
            ("run_gate_suites", KeyboardInterrupt(), "interrupted by SIGINT"))
        for stage, failure, reason in stages:
            with (self.subTest(failure=type(failure).__name__), self.execution(gate.GateRun((), 0, 0)) as sent,
                  mock.patch.object(gate, stage, side_effect=failure),
                  mock.patch.object(showrunners, "tell", return_value="told sdlc") as notice):
                with self.assertRaises(type(failure)) as caught, redirect_stdout(io.StringIO()) as output:
                    _ = self.launch_nightly() if stage == "nightly_git" else self.nightly()
                self.assertIs(caught.exception, failure)
                sent.assert_called_once()
                self.assert_not_run_push(cast(list[str], sent.call_args.args[0]), reason)
                notice.assert_called_once_with(
                    "sdlc", "gate-nightly-not-run:main",
                    f"The test nightly job gave no result on main. {reason}. Log: journalctl --user -u claude-nightly.service.")
                self.assertIn("Nightly notice: told sdlc", output.getvalue())

    def test_log_place_names_the_journal_of_the_service_that_runs_the_check(self) -> None:
        cases = (("0::/user.slice/user-1000.slice/user@1000.service/app.slice/claude-nightly.service\n",
                  "journalctl --user -u claude-nightly.service"),
                 ("0::/system.slice/claude-nightly.service\n", "journalctl -u claude-nightly.service"),
                 ("0::/user.slice/user-1000.slice/session-4.scope\n", f"the output of process {os.getpid()}"))
        cgroup = self.root / "cgroup"
        for groups, place in cases:
            with self.subTest(place=place):
                _ = cgroup.write_text(groups)
                self.assertEqual(nightly_run.log_place(cgroup), place)
        self.assertEqual(nightly_run.log_place(self.root / "missing"), f"the output of process {os.getpid()}")

    def test_interrupt_push_preserves_the_exception(self) -> None:
        run = gate.GateRun((), 0, 0)
        for stage in ("nightly_git", "run_gate_suites"):
            failure = KeyboardInterrupt()
            with self.subTest(stage=stage), self.execution(run) as sent:
                with mock.patch.object(gate, stage, side_effect=failure):
                    with self.assertRaises(KeyboardInterrupt) as caught, redirect_stdout(io.StringIO()):
                        _ = self.launch_nightly() if stage == "nightly_git" else self.nightly()
                self.assertIs(caught.exception, failure)
                sent.assert_called_once()
                command = cast(list[str], sent.call_args.args[0])
                self.assert_not_run_push(command, "interrupted by SIGINT")
                self.assertIn("reason=interrupted by SIGINT", command)
                self.assertEqual(command[command.index("--key") + 1], "nightly-result")

    def test_empty_exception_reason_uses_its_class_name(self) -> None:
        run = gate.GateRun((), 0, 0)
        failure = OSError()
        with self.execution(run) as sent, mock.patch.object(gate, "nightly_git", side_effect=failure):
            with self.assertRaises(OSError) as caught, redirect_stdout(io.StringIO()):
                _ = self.launch_nightly()
            self.assertIs(caught.exception, failure)
            sent.assert_called_once()
            command = cast(list[str], sent.call_args.args[0])
            self.assert_not_run_push(command, "OSError")
            self.assertIn("reason=OSError", command)

    def test_cleanup_failure_after_nightly_success_sends_no_push(self) -> None:
        run = gate.GateRun((gate.GateJobResult("test", "ok", 0, 0, ""),), 0, 0)
        with (self.execution(run) as sent,
              mock.patch.object(gate, "_sweep_nightly_build_folders", side_effect=OSError("cleanup failed"))):
            with self.assertRaisesRegex(OSError, "cleanup failed"), redirect_stdout(io.StringIO()):
                _ = self.nightly()
            sent.assert_not_called()

    def test_not_run_reason_removes_final_periods(self) -> None:
        run = gate.GateRun((), 0, 0)
        for detail, reason in (("fetch\nfailed...", "fetch failed"),
                               ("git fetch of main failed: ssh connection timed out.",
                                "git fetch of main failed: ssh connection timed out")):
            with (self.subTest(reason=reason), self.execution(run) as sent,
                  mock.patch.object(gate, "nightly_git", side_effect=OSError(detail))):
                with self.assertRaises(OSError), redirect_stdout(io.StringIO()):
                    _ = self.launch_nightly()
                command = cast(list[str], sent.call_args.args[0])
                self.assert_not_run_push(command, reason)
                self.assertIn("action=", command)

    def test_not_run_reason_fits_the_message_limit(self) -> None:
        from scripts.notify import push_texts
        from scripts.notify.phone_footer import MESSAGE_MAX, phone_message_limit

        run = gate.GateRun((), 0, 0)
        with self.execution(run) as sent, mock.patch.object(gate, "nightly_git", side_effect=OSError("word\n" * 2000)):
            with self.assertRaises(OSError), redirect_stdout(io.StringIO()):
                _ = self.launch_nightly()
            command = cast(list[str], sent.call_args.args[0])
            values = dict(command[i + 1].split("=", 1) for i, word in enumerate(command) if word == "--value")
            rendered = push_texts.render("nightly.not_run", **values)
            limit = phone_message_limit("nightly", "nightly.not_run")
            reason_limit = limit - len(f"Why: .\nNext run: {self.next_run}.")
            self.assert_not_run_push(command, ("word " * 2000)[:reason_limit].rstrip())
            self.assertLessEqual(len(rendered.message), MESSAGE_MAX)
            self.assertLessEqual(len(rendered.message), limit)
            self.assertNotIn("\n", values["reason"])
            self.assertIn("word word", values["reason"])

    def type_check(self, target: Callable[[], gate.GateTarget] = lambda: "natedev", *,
                   branch: str = TYPE_CHECK_BRANCH) -> int:
        args = gate.GateArguments(repo=str(self.root), merge_branch=branch, production="sdlc",
                                  types_only=True, nightly_report=True)
        return gate.type_check(args, self.root, target)

    def type_failure(self) -> tuple[gate.GateRun, str]:
        path = self.root / "fixture.py"
        _ = path.write_text("VALUE = 1\n")
        _ = commit_repository(self.root, "fast-track(fixes): change the value", path.name,
                              env=fixture_git_environment(self.root))
        diagnostic = f"{path.name}:1:1 - error: fixture diagnostic"
        types = gate.GateJobResult("types", "basedpyright", 1, 0, diagnostic, kind=gate.GateJobKind.TYPE_CHECK)
        return gate.GateRun((types,), 0, 0), diagnostic

    def test_hand_type_check_on_main_sends_no_notices_or_result(self) -> None:
        run, _ = self.type_failure()
        with (self.execution(run) as sent, mock.patch.object(showrunners, "send_to_address") as author,
              nightly_gate(), redirect_stdout(io.StringIO())):
            self.assertEqual(gate.main(["--types-only", "--repo", str(self.root),
                                        "--merge-branch", TYPE_CHECK_BRANCH, "--production", "sdlc"]), 1)
            cast(mock.MagicMock, gate.run_gate_suites).assert_called_once()
            cast(mock.MagicMock, gate.nightly_owner).assert_not_called()
            cast(mock.MagicMock, showrunners.tell).assert_not_called()
        author.assert_not_called()
        sent.assert_not_called()
        self.assertEqual(list((self.root / "state/nightly-red").glob("*.json")), [])

    def test_only_main_scheduled_type_check_saves_red_and_both_branches_notify_the_author(self) -> None:
        run, diagnostic = self.type_failure()
        directory = self.root / "state/nightly-red"
        for branch in ("unit-board-fixture", TYPE_CHECK_BRANCH):
            with (self.subTest(branch=branch), self.execution(run) as sent,
                  mock.patch.object(named_machines, "in_service", return_value=True),
                  mock.patch.object(showrunners, "send_to_address", return_value=showrunners.NoticeDelivery()) as author,
                  redirect_stdout(io.StringIO()) as output):
                self.assertEqual(self.type_check(branch=branch), 1)
                author.assert_called_once()
                address, _, notice = cast(tuple[str, str, str], author.call_args.args)
                self.assertEqual(address, f"session:{self.fixer.current_session}")
                self.assertIn(diagnostic, notice)
                sent.assert_not_called()
                if branch != TYPE_CHECK_BRANCH:
                    owner = cast(mock.MagicMock, showrunners.tell)
                    owner.assert_called_once()
                    self.assertNotIn("nightly-assigned", cast(str, owner.call_args.args[2]))
                    self.assertNotIn("nightly-assigned", output.getvalue())
                    self.assertEqual(list(directory.glob("*.json")), [])
                    continue
                saved = [gate.read_nightly_red(row) for row in directory.glob("*.json")]
                self.assertEqual([row.branch for row in saved], [TYPE_CHECK_BRANCH])
                self.assertIs(saved[0].origin, gate.NightlyResultOrigin.NIGHTLY)
                self.assertIsInstance(saved[0].delivery, gate.NightlyPushSuppressed)
                self.assertIn(diagnostic, saved[0].failures)
                self.assertIsInstance(saved[0].assignment, gate.NightlyFixAssigned)

    def test_successful_type_check_skips_test_modules_and_sends_no_push(self) -> None:
        types = gate.GateJobResult("types", "basedpyright", 0, 0, "", kind=gate.GateJobKind.TYPE_CHECK)
        with self.execution(gate.GateRun((types,), 0, 0)) as sent, redirect_stdout(io.StringIO()):
            suites = cast(mock.MagicMock, gate.run_gate_suites)
            self.assertEqual(self.daily(), 0)
        suites.assert_called_once()
        self.assertTrue(suites.call_args.kwargs["types_only"])
        sent.assert_not_called()
        self.assertFalse((self.root / "state/nightly-red").exists())

    def test_check_skips_and_keeps_a_legacy_type_only_runner_failure(self) -> None:
        finished = datetime(2026, 11, 11, 8, 0, tzinfo=UTC)
        saved = gate.NightlyRedResult("legacy-runner", "main", self.tree, finished.isoformat(),
            ("runner/suite-run", "fixture runner failure"), "did not run", "not part of this check",
             delivery=gate.LegacyNightlyPushIneligible())
        with gate.nightly_red_lock() as directory:
            gate.save_nightly_red(directory, saved)
        path = directory / f"{saved.id}.json"
        saved_bytes = path.read_bytes()

        with (self.execution(gate.GateRun((), 0, 0)) as sent,
              mock.patch.object(gate, "datetime", NightlyClock), redirect_stdout(io.StringIO()) as output):
            NightlyClock.current = finished + timedelta(minutes=31)
            self.assertEqual(gate.main(["nightly-check"]), 0)
            self.assertEqual(gate.main(["nightly-check"]), 0)
            cast(mock.MagicMock, showrunners.tell).assert_not_called()
        self.assertEqual(output.getvalue().splitlines(), ["unchanged", "unchanged"])
        self.assertEqual(path.read_bytes(), saved_bytes)
        sent.assert_not_called()

    def test_assignment_and_alert_skip_and_keep_hand_checks_and_queue_tip_results(self) -> None:
        now = datetime(2026, 11, 11, 8, 0, tzinfo=UTC)
        older = (now - timedelta(hours=1)).isoformat()
        main = gate.NightlyRedResult("main-red", TYPE_CHECK_BRANCH, self.tree, now.isoformat(),
                                     ("types/basedpyright",), "failed", "not part of this check",
                                     origin=gate.NightlyResultOrigin.NIGHTLY)
        hand = gate.NightlyRedResult("hand-red", TYPE_CHECK_BRANCH, self.tree, older,
                                     main.failures, main.types, main.tests,
                                     delivery=gate.LegacyNightlyPushIneligible())
        full = gate.NightlyRedResult("full-red", TYPE_CHECK_BRANCH, self.tree, older,
                                     main.failures, main.types, "passed",
                                     assignment=gate.NightlyFixAssigned(str(self.fixer.id), older))
        daily = replace(main, id="old-daily", origin=gate.NightlyResultOrigin.UNRECORDED,
                        assignment=gate.NightlyFixAssigned(str(self.fixer.id), older))
        other = gate.NightlyRedResult("queue-tip-red", "aws-unit-fixture", self.tree, older,
                                      main.failures, main.types, main.tests)
        for command in (["nightly-assigned", "--unit", str(self.fixer.id)], ["nightly-check"]):
            with (self.subTest(command=command[0]), self.execution(gate.GateRun((), 0, 0)) as sent,
                  mock.patch.object(gate, "datetime", NightlyClock),
                  redirect_stdout(io.StringIO()) as output, redirect_stderr(io.StringIO()) as errors):
                NightlyClock.current = now
                with gate.nightly_red_lock() as directory:
                    for row in (main, hand, full, daily, other):
                        gate.save_nightly_red(directory, row)
                for row in (hand, full, daily):
                    saved_row = cast(dict[str, object], json.loads((directory / f"{row.id}.json").read_text()))
                    self.assertNotIn("origin", saved_row)
                skipped_paths = tuple(directory / f"{row.id}.json" for row in (hand, other))
                skipped_bytes = [path.read_bytes() for path in skipped_paths]
                self.assertEqual(gate.main(command), 0, errors.getvalue())
                self.assertEqual(output.getvalue().strip(), "done" if command[0] == "nightly-assigned" else "unchanged")
                self.assertEqual([path.read_bytes() for path in skipped_paths], skipped_bytes)
                self.assertEqual(gate.read_nightly_red(directory / f"{full.id}.json"), full)
                self.assertEqual(gate.read_nightly_red(directory / f"{daily.id}.json"), daily)
                saved = gate.read_nightly_red(directory / f"{main.id}.json")
                self.assertIs(saved.origin, gate.NightlyResultOrigin.NIGHTLY)
                if command[0] == "nightly-assigned":
                    self.assertEqual(saved.assignment, gate.NightlyFixAssigned(str(self.fixer.id), now.isoformat()))
                else:
                    self.assertEqual(saved, main)
                cast(mock.MagicMock, showrunners.tell).assert_not_called()
                sent.assert_not_called()

    def test_types_only_failed_start_sends_the_not_run_push_and_tells_the_owner(self) -> None:
        failures: tuple[BaseException, ...] = (RuntimeError("fixture placement\nfailed."), KeyboardInterrupt())
        for failure in failures:
            with (self.subTest(failure=type(failure).__name__), self.execution(gate.GateRun((), 0, 0)) as sent,
                  mock.patch.object(gate, "run_gate_suites", side_effect=failure),
                  mock.patch.object(showrunners, "tell", return_value="told sdlc") as notice):
                with self.assertRaises(type(failure)) as caught, redirect_stdout(io.StringIO()):
                    _ = self.type_check()
                self.assertIs(caught.exception, failure)
                reason = "fixture placement failed" if isinstance(failure, RuntimeError) else "interrupted by SIGINT"
                self.assert_not_run_push(cast(list[str], sent.call_args.args[0]), reason)
                notice.assert_called_once_with("sdlc", "gate-nightly-not-run:main",
                                               f"The test nightly job gave no result on main. {reason}. Log: journalctl --user -u claude-nightly.service.")

    def test_types_only_run_of_another_branch_sends_no_push_and_tells_the_owner(self) -> None:
        args = gate.GateArguments(repo=str(self.root), merge_branch="testcut-p17", production="sdlc",
                                  types_only=True, nightly_report=True)
        types = gate.GateJobResult("types", "basedpyright", 0, 0, "", kind=gate.GateJobKind.TYPE_CHECK)
        for run in (gate.GateRun((types,), 0, 0), RuntimeError("fixture failure")):
            with (self.subTest(run=type(run).__name__), self.execution(run) as sent,
                  mock.patch.object(showrunners, "tell", return_value="told sdlc") as notice,
                  redirect_stdout(io.StringIO()) as output):
                if isinstance(run, Exception):
                    with self.assertRaises(RuntimeError):
                        _ = gate.type_check(args, self.root, lambda: "natedev")
                    notice.assert_called_once_with("sdlc", "gate-nightly-not-run:testcut-p17",
                                                   "The test nightly job gave no result on testcut-p17. fixture failure. "
                                                   + "Log: journalctl --user -u claude-nightly.service.")
                else:
                    self.assertEqual(gate.type_check(args, self.root, lambda: "natedev"), 0)
                    notice.assert_not_called()
                    self.assertEqual(output.getvalue(), "")
            self.assertEqual([call for call in sent.call_args_list if "--text-id" in cast(list[str], call.args[0])], [])
            self.assertFalse((self.root / "state/nightly-red").exists())

    def test_types_only_refused_placement_tells_the_owner(self) -> None:
        failure = gate.GateAssignmentRefused("The placement owner's command does not match this gate job")

        def refused() -> gate.GateTarget:
            raise failure

        with (self.execution(gate.GateRun((), 0, 0)) as sent,
              mock.patch.object(showrunners, "tell", return_value="told sdlc") as notice,
              self.assertRaises(gate.GateAssignmentRefused) as caught, redirect_stdout(io.StringIO())):
            _ = self.type_check(refused)
        self.assertIs(caught.exception, failure)
        reason = "The placement owner's command does not match this gate job"
        self.assert_not_run_push(cast(list[str], sent.call_args.args[0]), reason)
        notice.assert_called_once_with("sdlc", "gate-nightly-not-run:main",
                                       f"The test nightly job gave no result on main. {reason}. Log: journalctl --user -u claude-nightly.service.")

    def test_types_only_placement_retry_sends_no_notice(self) -> None:
        failure = GateResultUnknown("fixture guest gave no verdict")
        with (self.execution(failure) as sent, mock.patch.object(showrunners, "tell") as notice,
              self.assertRaises(GateResultUnknown), redirect_stdout(io.StringIO())):
            _ = self.type_check()
        sent.assert_not_called()
        notice.assert_not_called()

    def test_types_only_runner_failure_says_the_type_check_did_not_finish(self) -> None:
        with (self.execution(OSError("fixture runner gone")) as sent,
              mock.patch.object(showrunners, "tell", return_value="told sdlc") as notice,
              redirect_stdout(io.StringIO()) as output):
            self.assertEqual(self.type_check(), 1)
        self.assertIn("Type check runner failed: fixture runner gone", output.getvalue())
        message = cast(str, notice.call_args.args[2])
        self.assertIn("The type check did not finish: runner/suite-run.", message)
        self.assertNotIn("full-required marker exists", message)
        sent.assert_not_called()
        self.assertFalse((self.root / "state/nightly-red").exists())

    def test_types_only_requires_a_live_nightly_process_even_with_reporting(self) -> None:
        from scripts.lib import process_stop

        for pid in ("", "invalid", "999999999", str(os.getpid())):
            with (self.subTest(pid=pid), mock.patch.object(gate, "is_gate_guest", return_value=False),
                  mock.patch.dict(os.environ, COPIES_RUN_PID=pid, GATE_GUEST_PARENT_PID=str(os.getpid())),
                  mock.patch.object(process_stop, "cgroup_path", return_value=Path("/claude-nightly.service/other")
                                    if pid == str(os.getpid()) else Path("/fixture/claude-nightly.service")),
                  redirect_stderr(io.StringIO()) as errors, self.assertRaises(SystemExit) as stop):
                _ = gate.main(["--types-only", "--nightly-report", "--merge-branch", "main"])
            self.assertEqual(stop.exception.code, 2)
            self.assertIn(nightly_run.TYPE_CHECK_REFUSAL, errors.getvalue())

    def test_guest_type_check_needs_no_controller_process(self) -> None:
        from scripts.lib import process_stop

        with (mock.patch.dict(os.environ, BUILDLOG_PLACEMENT_FILE="fixture"),
              mock.patch.object(gate, "is_gate_guest", return_value=True),
              mock.patch.object(process_stop, "cgroup_path") as cgroup,
              mock.patch.object(gate, "type_check", return_value=0) as check):
            _ = os.environ.pop("COPIES_RUN_PID", None)
            self.assertEqual(gate.main(["--types-only", "--merge-branch", "main"]), 0)
            check.assert_called_once()
            cgroup.assert_not_called()

    def test_types_only_refuses_test_options_and_nightly_reporting_needs_a_branch(self) -> None:
        for arguments, error in (
                (["--types-only", "--nightly", "--merge-branch", "main", "--unit", "fixture"],
                 "--types-only cannot be combined"),
                (["--types-only", "--tests-only"], "--types-only cannot be combined"),
                (["--types-only", "--affected"], "--types-only cannot be combined"),
                (["--types-only", "--promote-only", "--merge-branch", "main"],
                 "--types-only cannot be combined"),
                (["--types-only", "--nightly-report"], "--nightly-report needs --types-only and --merge-branch"),
                (["--nightly-report", "--merge-branch", "main"], "--nightly-report needs --types-only and --merge-branch")):
            with (self.subTest(arguments=arguments), redirect_stderr(io.StringIO()) as errors,
                  self.assertRaises(SystemExit) as stop):
                _ = gate.parse_gate_arguments(arguments, argparse.ArgumentParser(allow_abbrev=False),
                                              repo_default=str(self.root))
            self.assertEqual(stop.exception.code, 2)
            self.assertIn(error, errors.getvalue())
        args = gate.parse_gate_arguments(["--types-only"],
                                         argparse.ArgumentParser(allow_abbrev=False), repo_default=str(self.root))
        self.assertTrue(args.types_only)
        self.assertFalse(args.nightly_report)
        self.assertEqual(args.merge_branch, "")


MAIN_RED_TRACEBACK = """FAIL: test_send (scripts.message.test_send.SendTests.test_send)
Traceback (most recent call last):
  File "/var/lib/gate-trial/repo/scripts/message/test_send.py", line 2, in test_send
AssertionError: red"""


@final
class MainRedTests(unittest.TestCase):
    root: Path = Path()
    repo: Path = Path()
    fixer: staff.StaffRow | None = None

    @override
    def setUp(self) -> None:
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        config = self.root / "config"
        _ = copy_config_fixture(Path(__file__).resolve().parents[2] / "config", config)
        _ = write_config_fixture(config / "gate.conf", "nightly_assign_minutes=30\n")
        _ = cast(object, self.enterContext(mock.patch.dict(os.environ, {
            "HOME": str(self.root), "CONF_DIR": str(config),
            "GATE_STATE_DIR": str(self.root / "state"), "USER_ZONE": "America/New_York"})))
        _ = self.enterContext(isolated_staff_file(self.root / "staff.json", {}))
        owner = fixture_member("showrunner", name="sdlc")
        team = fixture_member("showrunner", name="builds")
        self.fixer = fixture_member("unit", name="fixes", parent=team.id)
        _ = self.enterContext(mock.patch.object(gate, "nightly_owner", return_value=str(owner.id)))
        self.repo = self.root / "repo"
        self.repo.mkdir()
        _ = self.git("init", "-q", "-b", "main")

    def git(self, *arguments: str) -> str:
        return subprocess.run(["git", "-C", str(self.repo), "-c", "user.name=fixture", "-c", "user.email=fixture@localhost",
                               "-c", "commit.gpgsign=false", *arguments],
                              check=True, capture_output=True, text=True).stdout.strip()

    def commit(self, subject: str, *, main: bool) -> str:
        path = self.repo / "scripts/message/test_send.py"
        path.parent.mkdir(parents=True, exist_ok=True)
        _ = path.write_text(f"import unittest\nassert {subject!r}\n")
        _ = self.git("add", "-A")
        _ = self.git("commit", "-q", "-m", subject)
        commit = self.git("rev-parse", "HEAD")
        if main:
            _ = self.git("update-ref", gate.MAIN_REF, commit)
        return commit

    def run_end(self, returncode: int, output: str = MAIN_RED_TRACEBACK, *, time_limit_report: str = "") -> None:
        job = gate.GateJobResult("message", "test_send.py", returncode, 0, output)
        gate.record_main_red(self.repo, gate.GateRun((job,), 0, 0, time_limit_report=time_limit_report))

    def saved(self) -> Path:
        path, = (self.root / "state/main-red").glob("*.json")
        return path

    def test_a_red_run_of_a_dirty_checkout_at_the_main_tip_does_not_count(self) -> None:
        commit = self.commit("fast-track(fixes): add the send test", main=True)
        for name, change in (("tracked", "scripts/message/test_send.py"), ("untracked", "scripts/message/test_new.py")):
            with self.subTest(change=name):
                _ = (self.repo / change).write_text("import unittest\nassert False\n")
                output = io.StringIO()
                with mock.patch.object(showrunners, "tell", return_value="told builds") as notice, redirect_stdout(output):
                    self.run_end(1)
                notice.assert_not_called()
                self.assertFalse((self.root / "state/main-red").exists())
                self.assertIn(f"Main red: the checkout at {commit[:10]} has uncommitted changes; its run does not count.",
                              output.getvalue())
                _ = self.git("checkout", "--", ".")
                _ = self.git("clean", "-fdq")

    def test_a_red_main_module_tells_the_author_team_once_until_a_later_main_passes(self) -> None:
        first = self.commit("fast-track(fixes): add the send test", main=True)
        with mock.patch.object(showrunners, "tell", return_value="told builds") as notice, redirect_stdout(io.StringIO()):
            self.run_end(1, time_limit_report="time limit: limit 900 s")
            self.assertFalse((self.root / "state/main-red").exists())
            self.run_end(1)
            notice.assert_called_once()
            team, key, text = cast(tuple[str, str, str], notice.call_args.args)
            tree = self.git("rev-parse", "HEAD^{tree}")
            self.assertEqual((team, key), ("builds", f"main-red:{tree[:12]}:message/test_send.py"))
            self.assertIn(f"change {first[:10]} of fixes.", text)
            self.assertIn("AssertionError: red", text)
            path = self.saved()
            self.assertIn(f"--result {path.stem} --unit UNIT", text)
            self.assertEqual(notice.call_args.kwargs, {"sender": "gate"})

            tip = self.commit("tip change", main=False)
            self.run_end(1)
            self.run_end(0)
            self.assertEqual(gate.read_main_red(path).latest, first)
            _ = self.git("update-ref", gate.MAIN_REF, tip)
            self.run_end(1)
            notice.assert_called_once()
            self.assertEqual(gate.read_main_red(path).latest, tip)

            _ = self.commit("later main", main=True)
            self.run_end(0)
            closed = gate.read_main_red(path).closed
            assert isinstance(closed, gate.MainRedClosed)
            self.assertEqual(closed.tree, self.git("rev-parse", "HEAD^{tree}"))
            self.run_end(1)
            self.assertEqual(notice.call_count, 2)

        saved = cast(dict[str, object], json.loads(path.read_text()))
        del saved["closed"]
        _ = path.write_text(json.dumps(saved))
        with self.assertRaisesRegex(GateRefused, "expected a main red result table"):
            _ = gate.read_main_red(path)

    def test_a_gate_run_counts_only_after_a_push_puts_its_exact_commit_on_origin_main(self) -> None:
        base = self.commit("fast-track(fixes): add the send test", main=True)
        origin = self.root / "origin.git"
        _ = subprocess.run(["git", "init", "-q", "--bare", str(origin)], check=True)
        _ = self.git("remote", "add", "origin", str(origin))
        _ = self.git("push", "-q", "origin", f"{base}:refs/heads/main")
        _ = self.git("commit", "-q", "--allow-empty", "-m", "Merge fixes phase 1 into main")
        candidate = self.git("rev-parse", "HEAD")
        kept = self.root / f"state/main-red/pending/{candidate}.json"
        with mock.patch.object(showrunners, "tell", return_value="told builds") as notice, redirect_stdout(io.StringIO()):
            self.run_end(1, time_limit_report="time limit: limit 900 s")
            self.assertFalse(kept.exists())
            self.run_end(1)
            self.assertTrue(kept.is_file())
            gate.record_pushed_main(self.repo, candidate)
            notice.assert_not_called()
            _ = self.git("push", "-q", "origin", f"{candidate}:refs/heads/main")
            gate.record_pushed_main(self.repo, candidate)
            notice.assert_called_once()
            team, key, text = cast(tuple[str, str, str], notice.call_args.args)
            tree = self.git("rev-parse", "HEAD^{tree}")
            self.assertEqual((team, key), ("builds", f"main-red:{tree[:12]}:message/test_send.py"))
            self.assertIn(f"red on main at commit {candidate[:10]}. The failing test comes from change {base[:10]}", text)
            self.assertFalse(kept.exists())
            self.assertEqual(gate.read_main_red(self.saved()).commit, candidate)

            _ = self.git("update-ref", gate.MAIN_REF, candidate)
            dropped = self.commit("Merge fixes phase 2 into main", main=False)
            self.run_end(0)
            _ = self.commit("team change", main=False)
            self.run_end(1)
            self.assertEqual([path.stem for path in kept.parent.glob("*.json")], [dropped])
            _ = self.git("reset", "-q", "--hard", candidate)
            _ = self.commit("later main", main=True)
            third = self.commit("Merge fixes phase 3 into main", main=False)
            self.run_end(0)
            self.assertEqual([path.stem for path in kept.parent.glob("*.json")], [third])
            notice.assert_called_once()
            self.assertIsInstance(gate.read_main_red(self.saved()).closed, gate.MainRedOpen)

    def test_a_red_without_an_author_alerts_the_production_owner_until_assigned_and_never_pushes(self) -> None:
        first = self.commit("plain change", main=True)
        finished = datetime(2026, 11, 11, 8, 0, tzinfo=UTC)
        NightlyClock.current = finished
        assert self.fixer is not None
        with (mock.patch.object(gate, "datetime", NightlyClock), mock.patch.object(nightly_run, "send_push") as push,
              mock.patch.object(showrunners, "tell", return_value="told sdlc") as notice,
              mock.patch.object(showrunners, "registered_showrunners", return_value=showrunners.ShowrunnerDiscovery([
                  showrunners.Showrunner(name="sdlc", session="sdlc", socket="/fixture.sock",
                                         address="session:sdlc", zone="", doc="")])),
              mock.patch.object(showrunners, "send_to_address",
                                return_value=showrunners.NoticeDelivery(("told sdlc",))) as alerts,
              redirect_stdout(io.StringIO())):
            self.run_end(1, "killed: still running after 600 s, the module time limit")
            team, _key, text = cast(tuple[str, str, str], notice.call_args.args)
            self.assertEqual(team, "sdlc")
            self.assertIn(f"No author unit was found for change {first[:10]}.", text)
            self.assertIn("the module time limit", text)
            identity = self.saved().stem
            for minutes, expected in ((29, 0), (30, 1), (59, 1), (60, 2)):
                NightlyClock.current = finished + timedelta(minutes=minutes)
                self.assertEqual(gate.main(["nightly-check"]), 0)
                self.assertEqual(alerts.call_count, expected, f"minute {minutes}")
            self.assertEqual(alerts.call_args.args[0:2], ("session:sdlc", f"main-red-unassigned:{identity}"))
            self.assertEqual(alerts.call_args.kwargs["recipient"], "sdlc")
            self.assertEqual(gate.main(["nightly-assigned", "--result", identity, "--unit", str(self.fixer.id)]), 0)
            assignment = gate.read_main_red(self.saved()).assignment
            self.assertEqual(assignment, gate.NightlyFixAssigned(str(self.fixer.id), NightlyClock.current.isoformat()))
            NightlyClock.current += timedelta(hours=2)
            self.assertEqual(gate.main(["nightly-check"]), 0)
            notice.assert_called_once()
            self.assertEqual(alerts.call_count, 2)
            push.assert_not_called()


if __name__ == "__main__":
    _ = unittest.main()
