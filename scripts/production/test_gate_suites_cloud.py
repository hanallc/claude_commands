"""Test cloud gate selection and pass publication."""
from __future__ import annotations

import unittest
import contextlib
import io
import os
from pathlib import Path
from typing import final
from collections.abc import Sequence
from unittest import mock

from scripts.aws_target.daily_limit import COUNTED_IN_DAILY_LIMIT, DailyLimitScope
from scripts.build_queue import placement
from scripts.build_queue.admission_jobs import GateJobNotRecorded, StepJob
from scripts.production import affected_modules, gate
from scripts.lint.memory_test_support import write_config_fixture
from scripts.copies import caller_env
from scripts.lib import git_index
from scripts.production.gate_modules import GateRefused, discover_test_modules
from scripts.production.gate_test_support import SUITE_MODULE, gate_suites
from scripts.production.test_gate_default_placement import placed
from scripts.production.merge_gate_suites_test_support import MergeGateSuitesFixture


@final
class MergeGateSuitesTests(MergeGateSuitesFixture):
    @gate_suites("hooks", "message")
    def test_targeted_selection_precedes_the_assigned_aws_route(self) -> None:
        from scripts.aws_target import cloud_gate_run

        _ = write_config_fixture(Path(self.environment["CONF_DIR"]) / "gate.conf", "scan_roots=\n")
        subject, base = self.prepare_affected_subject()
        with mock.patch.object(gate, "current_gate_placement", return_value=placed("natedev")):
            first = self.run_gate("--tests-only")
        self.assertEqual(first.returncode, 0, first.stdout + first.stderr)
        rows = (
            ("unchanged", False, 0),
            ("document", False, 0),
            ("subject", False, 0),
            ("subject", True, 1),
            ("committed-subject", False, 1),
            ("fallback-edit", True, 1),
            ("fallback-commit", True, 1),
            ("fallback-full", True, 1),
        )
        aws = placed("claude-aws")
        for change, decline, status in rows:
            with self.subTest(change=change, decline=decline):
                _ = self.git(self.checkout, "reset", "--hard", base)
                (self.checkout / "scripts/hooks/test_second.py").unlink(missing_ok=True)
                if change in ("subject", "committed-subject") or change.startswith("fallback-"):
                    self.write(subject, "VALUE = 2\n")
                    if change == "committed-subject":
                        _ = self.commit(self.checkout, "Change the subject")
                elif change == "document":
                    self.write(self.checkout / "subject.txt", "unrelated document\n")
                self.clear_gate_events()
                if change == "fallback-full":
                    (Path(self.environment["GATE_PASSED_DIR"]) / "passed-trees.jsonl").unlink()
                    for ref in self.git(self.checkout, "for-each-ref", "--format=%(refname)", "refs/remotes/origin").splitlines():
                        _ = self.git(self.checkout, "update-ref", "-d", ref)
                expected_tree = cloud_gate_run.working_tree(self.checkout)[0]
                routed: list[gate.AllModules | gate.TreeSelection] = []

                def route(repo: Path, *, mode: gate.SuiteMode, full: bool,
                          module_time_limit_s: float, selected: gate.AllModules | gate.TreeSelection,
                          gate_job: StepJob | GateJobNotRecorded, type_dirs: Sequence[str],
                          assignment: placement.PlacementAssignment, daily_limit: DailyLimitScope) -> gate.GateRun | str:
                    # Only a type check run asks the AWS box for the type check.
                    self.assertEqual(type_dirs, ())
                    self.assertEqual(assignment, aws.assignment)
                    self.assertEqual(daily_limit, COUNTED_IN_DAILY_LIMIT)
                    self.assertEqual(gate_job, StepJob("test-affected"))
                    self.assertEqual(repo, self.checkout)
                    self.assertEqual(mode, gate.SuiteMode.TARGETED)
                    self.assertFalse(full)
                    self.assertEqual(module_time_limit_s, gate.DEFAULT_MODULE_TIME_LIMIT_S)
                    routed.append(selected)
                    if change.startswith("fallback-"):
                        added = self.checkout / "scripts/hooks/test_second.py"
                        self.write(added, SUITE_MODULE)
                        self.write(added, added.read_text() + '\nclass NewFailure(unittest.TestCase):\n'
                                   + '    def test_new_failure(self):\n        self.fail("new failing module")\n')
                        if change in ("fallback-commit", "fallback-full"):
                            _ = self.commit(self.checkout, "Add a failing test during the route")
                    if decline:
                        return "fixture cloud unavailable"
                    return gate.GateRun((gate.GateJobResult(
                        "hooks", "test_first.py", int(change == "committed-subject"), 1, ""),), 1, 0)

                arguments = ["--repo", str(self.checkout)]
                with (mock.patch.dict(os.environ, {**self.environment, "BUILDLOG_PREPARED_COPY": str(self.checkout)}),
                      mock.patch.object(caller_env, "take_prepared_gate_handoff", return_value=True),
                      mock.patch.object(gate, "current_gate_placement", return_value=aws),
                      mock.patch.object(cloud_gate_run, "route", side_effect=route),
                      mock.patch.object(gate, "select_affected", wraps=affected_modules.select_affected) as select_affected,
                      mock.patch.object(gate, "run_suites") as local,
                      contextlib.redirect_stdout(io.StringIO()) as output,
                      contextlib.redirect_stderr(io.StringIO()) as errors):
                    result = gate.main(["--affected", *arguments])
                self.assertEqual(result, status, output.getvalue() + errors.getvalue())
                select_affected.assert_called_once()
                local.assert_not_called()
                if change in ("subject", "committed-subject") or change.startswith("fallback-"):
                    selected, = routed
                    self.assertIsInstance(selected, gate.TreeSelection)
                    assert isinstance(selected, gate.TreeSelection)
                    self.assertEqual(selected.tree, expected_tree)
                    if change == "fallback-full":
                        self.assertCountEqual(selected.paths, ("scripts/hooks/test_first.py", "scripts/message/test_first.py"))
                        self.assertEqual(output.getvalue().splitlines().count("full suite: no certified base"), 1)
                    else:
                        self.assertEqual(selected.paths, ("scripts/hooks/test_first.py",))
                        self.assertRegex(output.getvalue(), r"affected: 1 of 2 modules[^\n]+\(cache \d+ hits, \d+ misses;")
                else:
                    self.assertEqual(routed, [])
                    self.assertRegex(output.getvalue(), r"affected: 0 of 2 modules[^\n]+\(cache \d+ hits, \d+ misses;")
                    self.assertIn("(none)", output.getvalue())
                self.assertEqual(self.module_events(), [])
                if decline:
                    self.assertIn("AWS gate failed: fixture cloud unavailable", errors.getvalue())
                    self.assertFalse(any(record["tree"] == cloud_gate_run.working_tree(self.checkout)[0]
                                         for record in self.pass_records()))
                self.assertFalse(any(call["tool"] == "basedpyright" for call in self.calls()))
                if change == "committed-subject":
                    tree = self.git(self.checkout, "rev-parse", "HEAD^{tree}")
                    self.assertFalse(any(record["tree"] == tree and record["kind"] == "full"
                                         and record["suites"] == list(self.suites) for record in self.pass_records()))

    @gate_suites("hooks")
    def test_cloud_gate_checks_the_checkout_after_each_return_path(self) -> None:
        from scripts.aws_target import cloud_gate_run

        local_result = gate.GateRun((), 1, 0, selection_certified=True)
        subject = self.checkout / "subject.txt"

        def run_changed_checkout(*_args: object, **_kwargs: object) -> gate.GateRun:
            self.write(subject, "changed during the local run\n")
            return local_result

        with (mock.patch.dict(os.environ, self.environment),
              mock.patch.object(cloud_gate_run, "route") as route,
              mock.patch.object(gate, "run_suites", return_value=local_result) as run_local,
              contextlib.redirect_stdout(io.StringIO())):
            self.assertIs(gate.run_gate_suites(self.checkout, target="natedev"), local_result)
            run_local.side_effect = run_changed_checkout
            with self.assertRaisesRegex(GateRefused, "^The checkout changed during the gate$"):
                _ = gate.run_gate_suites(self.checkout, target="natedev")
            route.assert_not_called()

        _ = self.git(self.checkout, "restore", "subject.txt")
        remote = gate.GateRun((gate.GateJobResult("hooks", "test_first.py", 0, 1, ""),), 1, 0)
        aws = gate.placement_target(placed("claude-aws"))
        with (mock.patch.dict(os.environ, self.environment),
              mock.patch.object(cloud_gate_run, "route", return_value=remote) as route,
              mock.patch.object(gate, "run_suites", side_effect=run_changed_checkout) as run_types):
            with self.assertRaisesRegex(GateRefused, "^The checkout changed during the gate$"):
                _ = gate.run_gate_suites(self.checkout, ("scripts",), target=aws)
            run_types.assert_called_once_with(
                self.checkout, ("scripts",), gate.DEFAULT_MODULE_TIME_LIMIT_S,
                source="tests-only", full=False, mode=gate.SuiteMode.GATE, selected=gate.SelectedModules(()))
            route.assert_called_once()

        _ = self.git(self.checkout, "restore", "subject.txt")
        with (mock.patch.dict(os.environ, self.environment),
              mock.patch.object(cloud_gate_run, "route", return_value=remote) as route):
            self.assertIs(gate.run_gate_suites(self.checkout, target=aws), remote)
            route.side_effect = run_changed_checkout
            with self.assertRaisesRegex(GateRefused, "^The checkout changed during the gate$"):
                _ = gate.run_gate_suites(self.checkout, target=aws)

        _ = self.git(self.checkout, "restore", "subject.txt")
        working_tree = cloud_gate_run.working_tree(self.checkout)
        with (mock.patch.dict(os.environ, self.environment),
              mock.patch.object(cloud_gate_run, "route", return_value=remote),
              mock.patch.object(cloud_gate_run, "working_tree", side_effect=[
                  working_tree, affected_modules.GraphError("fixture final tree error")])):
            with self.assertRaisesRegex(GateRefused, "^fixture final tree error$"):
                _ = gate.run_gate_suites(self.checkout, target=aws)

    @gate_suites("hooks")
    def test_targeted_returns_refuse_a_changed_checkout(self) -> None:
        from scripts.aws_target import cloud_gate_run

        subject = self.checkout / "subject.txt"
        selection = affected_modules.AffectedSelection(
            affected_modules.CertifiedBase(self.git(self.checkout, "rev-parse", "HEAD"), "2026-01-15T00:00:00+00:00"),
            (), ())
        aws = gate.placement_target(placed("claude-aws"))
        for reuse, types in ((True, ()), (False, ()), (False, ("scripts",))):
            for changed in (False, True):
                with (self.subTest(reuse=reuse, types=types, changed=changed),
                      mock.patch.dict(os.environ, self.environment),
                      mock.patch.object(cloud_gate_run, "route") as route,
                      contextlib.redirect_stdout(io.StringIO())):
                    _ = self.git(self.checkout, "restore", "subject.txt")

                    def select(*_args: object, **_kwargs: object) -> affected_modules.AffectedSelection:
                        if changed and not (reuse or types):
                            self.write(subject, "changed during empty selection\n")
                        return selection

                    def local(*_args: object, **_kwargs: object) -> gate.GateRun:
                        if changed:
                            self.write(subject, "changed during local checks\n")
                        jobs = (gate.GateJobResult("types", "basedpyright", 0, 1, "",
                                                   kind=gate.GateJobKind.TYPE_CHECK),) if types else ()
                        return gate.GateRun(jobs, 1, 0, tests_reused=reuse)

                    def reuse_pass(*_args: object, **_kwargs: object) -> bool:
                        if changed and reuse:
                            self.write(subject, "changed during pass reuse\n")
                        return reuse

                    before = self.pass_records()
                    with (mock.patch.object(gate, "select_affected", side_effect=select),
                          mock.patch.object(gate.PassedTreeLedger, "reuse", side_effect=reuse_pass),
                          mock.patch.object(gate, "run_suites", side_effect=local) as run_local):
                        if changed:
                            with self.assertRaisesRegex(GateRefused, "^The checkout changed during the gate$"):
                                _ = gate.run_gate_suites(self.checkout, types, mode=gate.SuiteMode.TARGETED,
                                                         target=aws)
                            self.assertEqual(self.pass_records(), before)
                        else:
                            self.assertTrue(gate.run_gate_suites(self.checkout, types, mode=gate.SuiteMode.TARGETED,
                                                                 target=aws).passed)
                    route.assert_not_called()
                    self.assertEqual(run_local.call_count, int(bool(types)))

    @gate_suites("hooks")
    def test_a_placed_gate_uses_the_saved_early_selection(self) -> None:
        from scripts.build_queue import first_step

        self.write(self.checkout / "scripts/hooks/test_first.py", SUITE_MODULE + "\n")
        _ = self.commit(self.checkout, "Change one module")
        assignment_file = self.state / "early-assignment.json"
        early = affected_modules.EarlySelection("fixture inputs", ("scripts/hooks/test_first.py",))
        selected = affected_modules.AffectedSelection(affected_modules.CertifiedBase("a" * 40, "2026-01-15T00:00:00+00:00"),
                                                      (), (self.checkout / early.modules[0],), inputs=early.inputs)
        affected_modules.write_early_selection(first_step.early_selection_file(assignment_file), self.checkout, selected)
        tree = gate.head_test_tree(self.checkout)
        with (mock.patch.dict(os.environ, {**self.environment, "BUILDLOG_PLACEMENT_FILE": str(assignment_file),
                                           "BUILDLOG_PLACEMENT_EPISODE": "fixture"}),
              mock.patch.object(gate, "routed_gate_tree", return_value=gate.RoutedGateTree(self.checkout, tree.tree)),
              mock.patch.object(gate, "select_affected", return_value=selected) as select,
              contextlib.redirect_stdout(io.StringIO())):
            _ = gate.select_targeted_modules(self.checkout, tree, discover_test_modules(self.checkout))
        self.assertEqual(select.call_args.kwargs["early"], early)

    @gate_suites("hooks")
    def test_refused_empty_selection_does_not_record_a_pass(self) -> None:
        from scripts.aws_target import cloud_gate_run

        head = self.git(self.checkout, "rev-parse", "HEAD")
        selection = affected_modules.AffectedSelection(
            affected_modules.CertifiedBase(head, "2026-01-15T00:00:00+00:00"), (), ())
        aws = gate.placement_target(placed("claude-aws"))

        def change_during_selection(*_args: object, **_kwargs: object) -> affected_modules.AffectedSelection:
            self.write(self.checkout / "subject.txt", "changed during empty selection\n")
            return selection

        with (mock.patch.dict(os.environ, self.environment),
              mock.patch.object(cloud_gate_run, "route") as route,
              mock.patch.object(gate, "select_affected", return_value=selection) as select,
              contextlib.redirect_stdout(io.StringIO())):
            self.assertTrue(gate.run_gate_suites(self.checkout, mode=gate.SuiteMode.TARGETED,
                                                 target=aws).passed)
            accepted, = self.gate_run_records()
            self.assertEqual((accepted["selection"], accepted["status"]), ("affected", 0))
            before = self.pass_records()

            select.side_effect = change_during_selection
            with self.assertRaisesRegex(GateRefused, "^The checkout changed during the gate$"):
                _ = gate.run_gate_suites(self.checkout, mode=gate.SuiteMode.TARGETED, target=aws)
            route.assert_not_called()

        self.assertEqual(self.gate_run_records(), [accepted])
        self.assertEqual(self.pass_records(), before)

    @gate_suites("hooks")
    def test_empty_selection_records_no_tests_and_writes_no_pass(self) -> None:
        from scripts.aws_target import cloud_gate_run

        head = self.git(self.checkout, "rev-parse", "HEAD")
        tree = self.git(self.checkout, "rev-parse", "HEAD^{tree}")
        branch = self.git(self.checkout, "branch", "--show-current")
        selection = affected_modules.AffectedSelection(
            affected_modules.CertifiedBase(head, "2026-01-15T00:00:00+00:00"), (), ())
        with (mock.patch.dict(os.environ, self.environment),
              mock.patch.object(cloud_gate_run, "route") as route,
              mock.patch.object(gate, "select_affected", return_value=selection),
              mock.patch.object(gate.PassedTreeLedger, "append_pass", autospec=True) as append_pass,
              contextlib.redirect_stdout(io.StringIO())):
            self.assertTrue(gate.run_gate_suites(self.checkout, mode=gate.SuiteMode.TARGETED,
                                                 target=gate.NO_GATE_ASSIGNMENT).passed)
            route.assert_not_called()
            append_pass.assert_not_called()

        record, = self.gate_run_records()
        self.assertEqual((record["sha"], record["tree"], record["branch"], record["status"], record.get("end")),
                         (head, tree, branch, 0, "no-tests"))
        self.assertTrue(str(record["reason"]).startswith("no test ran. 0 of "), record["reason"])

    @gate_suites("hooks")
    def test_cloud_fallback_records_no_pass_when_the_checkout_changes_during_the_hold(self) -> None:
        from scripts.aws_target import cloud_gate_run

        added = self.checkout / "scripts/hooks/test_added.py"

        def change_tree_during_hold() -> None:
            if not added.exists():
                self.write(added, SUITE_MODULE)
                _ = self.commit(self.checkout, "Add a module during the build hold")

        with (mock.patch.dict(os.environ, self.environment),
              mock.patch.object(cloud_gate_run, "route", return_value="fixture cloud unavailable"),
              mock.patch.object(gate.BuildHoldWait, "wait_until_free", side_effect=change_tree_during_hold),
              contextlib.redirect_stdout(io.StringIO())):
            with self.assertRaisesRegex(GateRefused, "^The checkout changed during the gate$"):
                _ = gate.run_gate_suites(self.checkout, target=gate.NO_GATE_ASSIGNMENT)

        self.assertEqual(self.pass_records(), [])
        starts = [row["module"] for row in self.module_events() if row["event"] == "start"]
        self.assertCountEqual(starts, ["test_first.py", "test_added.py"])

    @gate_suites("hooks")
    def test_cloud_fallback_records_no_pass_when_the_module_list_changes(self) -> None:
        from scripts.aws_target import cloud_gate_run

        added = self.checkout / "scripts/hooks/test_ignored.py"
        with (self.checkout / ".git/info/exclude").open("a") as excludes:
            _ = excludes.write(f"\n/{added.relative_to(self.checkout)}\n")
        finish = gate.finish_gate_job

        def add_module_after_job(job: gate.RunningGateJob, status: int) -> gate.GateJobResult:
            result = finish(job, status)
            self.write(added, SUITE_MODULE)
            return result

        with (mock.patch.dict(os.environ, self.environment),
              mock.patch.object(cloud_gate_run, "route", return_value="fixture cloud unavailable"),
              mock.patch.object(gate, "finish_gate_job", side_effect=add_module_after_job),
              contextlib.redirect_stdout(io.StringIO())):
            original_tree = cloud_gate_run.working_tree(self.checkout)
            run = gate.run_gate_suites(self.checkout, target=gate.NO_GATE_ASSIGNMENT)
            self.assertEqual(cloud_gate_run.working_tree(self.checkout), original_tree)

        self.assertTrue(added.is_file())
        self.assertTrue(run.passed)
        self.assertEqual(self.pass_records(), [])

    @gate_suites("hooks")
    def test_cloud_fallback_publishes_the_pass_only_after_final_validation(self) -> None:
        from scripts.aws_target import cloud_gate_run

        subject = self.checkout / "subject.txt"
        working_tree = cloud_gate_run.working_tree
        calls = 0

        def change_before_final_check(repo: Path) -> tuple[str, set[str]]:
            nonlocal calls
            calls += 1
            if calls == 2:
                self.write(subject, "changed before the final tree check\n")
            return working_tree(repo)

        with (mock.patch.dict(os.environ, self.environment),
              mock.patch.object(cloud_gate_run, "route", return_value="fixture cloud unavailable"),
              contextlib.redirect_stdout(io.StringIO())):
            with (mock.patch.object(cloud_gate_run, "working_tree", side_effect=change_before_final_check),
                  self.assertRaisesRegex(GateRefused, "^The checkout changed during the gate$")):
                _ = gate.run_gate_suites(self.checkout, target=gate.NO_GATE_ASSIGNMENT)
            self.assertEqual(self.pass_records(), [])
            _ = self.git(self.checkout, "restore", "subject.txt")

            unavailable = self.state / "unavailable-pass-ledger"
            self.write(unavailable, "The ledger directory is a file.\n")
            with mock.patch.dict(os.environ, {"GATE_PASSED_DIR": str(unavailable)}):
                self.assertTrue(gate.run_gate_suites(self.checkout, target=gate.NO_GATE_ASSIGNMENT).passed)
            self.assertEqual(self.pass_records(), [])
            self.assertTrue(gate.run_gate_suites(self.checkout, target=gate.NO_GATE_ASSIGNMENT).passed)
        record, = self.pass_records()
        self.assertEqual(record["tree"], working_tree(self.checkout)[0])

    @gate_suites("hooks")
    def test_cloud_fallback_checks_the_tree_after_coverage_validation(self) -> None:
        from scripts.aws_target import cloud_gate_run

        modules = discover_test_modules(self.checkout)

        def change_during_coverage() -> list[tuple[str, Path]]:
            self.write(self.checkout / "subject.txt", "changed during coverage validation\n")
            _ = self.commit(self.checkout, "Change the tree during coverage validation")
            return modules

        with (mock.patch.dict(os.environ, self.environment),
              mock.patch.object(cloud_gate_run, "route", return_value="fixture cloud unavailable"),
              mock.patch.object(gate, "discover_test_modules") as discover,
              mock.patch.object(cloud_gate_run, "working_tree", wraps=cloud_gate_run.working_tree) as read_tree,
              contextlib.redirect_stdout(io.StringIO())):
            def discover_then_change(_repo: Path) -> list[tuple[str, Path]]:
                if discover.call_count == 1:
                    return modules
                self.assertEqual(read_tree.call_count, 1)
                return change_during_coverage()

            discover.side_effect = discover_then_change
            with self.assertRaisesRegex(GateRefused, "^The checkout changed during the gate$"):
                _ = gate.run_gate_suites(self.checkout, target=gate.NO_GATE_ASSIGNMENT)
            self.assertEqual(read_tree.call_count, 2)
            self.assertEqual(discover.call_count, 2)

        self.assertEqual(self.pass_records(), [])

    @gate_suites("hooks")
    def test_cloud_fallback_refuses_a_mixed_reset_after_clean_status(self) -> None:
        from scripts.aws_target import cloud_gate_run

        head = self.git(self.checkout, "rev-parse", "HEAD")
        self.write(self.checkout / "subject.txt", "contents of the second commit\n")
        second = self.commit(self.checkout, "Change the subject")
        _ = self.git(self.checkout, "checkout", "--detach", head)
        working_tree = cloud_gate_run.working_tree
        checked_git = gate.checked_git
        final_read = False

        def checkout_second_before_final_read(repo: Path) -> tuple[str, set[str]]:
            nonlocal final_read
            if read_tree.call_count == 2:
                _ = self.git(repo, "checkout", "--detach", second)
                final_read = True
            return working_tree(repo)

        def reset_before_head_tree(repo: Path, *args: str) -> str:
            nonlocal final_read
            if final_read and args[0] == "rev-parse" and "HEAD^{tree}" in args:
                self.assertEqual(self.git(repo, "status", "--porcelain"), "")
                _ = self.git(repo, "reset", "--mixed", head)
                final_read = False
            return checked_git(repo, *args)

        with (mock.patch.dict(os.environ, self.environment),
              mock.patch.object(cloud_gate_run, "route", return_value="fixture cloud unavailable"),
              mock.patch.object(cloud_gate_run, "working_tree", side_effect=checkout_second_before_final_read) as read_tree,
              mock.patch.object(gate, "checked_git", side_effect=reset_before_head_tree),
              contextlib.redirect_stdout(io.StringIO())):
            with self.assertRaisesRegex(GateRefused, "^The checkout changed during the gate$"):
                _ = gate.run_gate_suites(self.checkout, target=gate.NO_GATE_ASSIGNMENT)

        self.assertEqual(self.git(self.checkout, "rev-parse", "HEAD"), head)
        self.assertEqual(self.git(self.checkout, "status", "--porcelain"), "M subject.txt")
        self.assertEqual(self.pass_records(), [])

    @gate_suites("hooks")
    def test_cloud_fallback_publishes_no_pass_when_the_index_changes_during_the_final_read(self) -> None:
        from scripts.aws_target import cloud_gate_run

        added = "ignored.txt"
        with (self.checkout / ".git/info/exclude").open("a", encoding="utf-8") as excludes:
            _ = excludes.write(f"\n/{added}\n")
        self.write(self.checkout / added, "ignored until staged\n")
        private_copy = git_index.private_copy

        def stage_and_restore_after_copy(source: Path, destination: Path) -> None:
            if copy.call_count != 2:
                private_copy(source, destination)
                return
            self.write(self.checkout / "subject.txt", "edited before the index copy\n")
            private_copy(source, destination)
            _ = self.git(self.checkout, "add", "-f", added)
            _ = self.git(self.checkout, "restore", "subject.txt")

        with (mock.patch.dict(os.environ, self.environment),
              mock.patch.object(cloud_gate_run, "route", return_value="fixture cloud unavailable"),
              mock.patch.object(git_index, "private_copy", side_effect=stage_and_restore_after_copy) as copy,
              contextlib.redirect_stdout(io.StringIO())):
            with self.assertRaisesRegex(GateRefused, "^The Git index changed during the checkout read$"):
                _ = gate.run_gate_suites(self.checkout, target=gate.NO_GATE_ASSIGNMENT)
            self.assertEqual(copy.call_count, 2)

        self.assertEqual(self.git(self.checkout, "status", "--porcelain"), f"A  {added}")
        self.assertEqual(self.pass_records(), [])

    @gate_suites("hooks")
    def test_cloud_fallback_refuses_an_unreadable_tree_at_pass_publication(self) -> None:
        from scripts.aws_target import cloud_gate_run

        modules = discover_test_modules(self.checkout)
        working_tree = cloud_gate_run.working_tree
        for ledger_unavailable in (False, True):
            with (self.subTest(ledger_unavailable=ledger_unavailable),
                  mock.patch.dict(os.environ, self.environment),
                  mock.patch.object(cloud_gate_run, "route", return_value="fixture cloud unavailable"),
                  mock.patch.object(gate, "discover_test_modules", return_value=modules) as discover,
                  mock.patch.object(cloud_gate_run, "working_tree") as read_tree,
                  contextlib.redirect_stdout(io.StringIO()) as output):
                def read_after_coverage(repo: Path) -> tuple[str, set[str]]:
                    if discover.call_count == 2:
                        raise affected_modules.GraphError("fixture publication tree read failed")
                    return working_tree(repo)

                read_tree.side_effect = read_after_coverage
                if ledger_unavailable:
                    unavailable = self.state / "unreadable-pass-ledger"
                    self.write(unavailable, "The ledger directory is a file.\n")
                    os.environ["GATE_PASSED_DIR"] = str(unavailable)
                with self.assertRaisesRegex(GateRefused, "^fixture publication tree read failed$"):
                    _ = gate.run_gate_suites(self.checkout, target=gate.NO_GATE_ASSIGNMENT)
                self.assertEqual(read_tree.call_count, 2)
                self.assertEqual("Test pass ledger unavailable" in output.getvalue(), ledger_unavailable)
        self.assertEqual(self.pass_records(), [])

    @gate_suites("hooks")
    def test_cloud_fallback_reports_a_failed_pass_append(self) -> None:
        from scripts.aws_target import cloud_gate_run

        path = Path(self.environment["GATE_PASSED_DIR"]) / "passed-trees.jsonl"
        path.mkdir(parents=True)
        with (mock.patch.dict(os.environ, self.environment),
              mock.patch.object(cloud_gate_run, "route", return_value="fixture cloud unavailable"),
              mock.patch.object(gate, "discover_test_modules", wraps=discover_test_modules) as discover,
              mock.patch.object(cloud_gate_run, "working_tree", wraps=cloud_gate_run.working_tree) as read_tree,
              contextlib.redirect_stdout(io.StringIO()) as output):
            events = mock.Mock()
            events.attach_mock(discover, "discover")
            events.attach_mock(read_tree, "read_tree")
            self.assertTrue(gate.run_gate_suites(self.checkout, target=gate.NO_GATE_ASSIGNMENT).passed)
            self.assertIn(f"Is a directory: '{path}'", output.getvalue())
            self.assertEqual(list(path.iterdir()), [])
            self.assertEqual([call[0] for call in events.mock_calls],
                             ["read_tree", "discover", "discover", "read_tree"])

            modules = discover_test_modules(self.checkout)
            with (mock.patch.object(gate, "discover_test_modules", side_effect=[
                      modules, OSError("fixture coverage read failed")]),
                  self.assertRaisesRegex(GateRefused, "^fixture coverage read failed$")):
                _ = gate.run_gate_suites(self.checkout, target=gate.NO_GATE_ASSIGNMENT)

            self.assertEqual(list(path.iterdir()), [])

    @gate_suites("hooks")
    def test_cloud_fallback_accepts_matching_clean_dirty_and_index_only_sources(self) -> None:
        from scripts.aws_target import cloud_gate_run

        subject = self.checkout / "subject.txt"
        finish = gate.finish_gate_job

        def stage_other_contents(job: gate.RunningGateJob, status: int) -> gate.GateJobResult:
            completed = finish(job, status)
            blob = self.git(self.checkout, "rev-parse", "HEAD:scripts/hooks/test_first.py")
            _ = self.git(self.checkout, "update-index", "--cacheinfo", f"100644,{blob},subject.txt")
            return completed

        with (mock.patch.dict(os.environ, self.environment),
              mock.patch.object(cloud_gate_run, "route", return_value="fixture cloud unavailable"),
              contextlib.redirect_stdout(io.StringIO())):
            clean_tree, dirty = cloud_gate_run.working_tree(self.checkout)
            self.assertEqual(dirty, set())
            self.assertTrue(gate.run_gate_suites(self.checkout, full=True, target=gate.NO_GATE_ASSIGNMENT).passed)
            original, = self.pass_records()
            self.assertEqual(original["tree"], clean_tree)

            self.write(subject, "working contents stay dirty throughout the gate\n")
            dirty_tree, dirty = cloud_gate_run.working_tree(self.checkout)
            self.assertNotEqual(dirty_tree, clean_tree)
            self.assertEqual(dirty, {"subject.txt"})
            self.assertTrue(gate.run_gate_suites(self.checkout, full=True, target=gate.NO_GATE_ASSIGNMENT).passed)
            self.assertEqual(self.pass_records(), [original])
            _ = self.git(self.checkout, "restore", "subject.txt")

            with mock.patch.object(gate, "finish_gate_job", side_effect=stage_other_contents):
                self.assertTrue(gate.run_gate_suites(self.checkout, full=True, target=gate.NO_GATE_ASSIGNMENT).passed)
            self.assertEqual(cloud_gate_run.working_tree(self.checkout), (clean_tree, {"subject.txt"}))
            self.assertEqual(self.git(self.checkout, "diff", "--cached", "--name-only"), "subject.txt")
            self.assertTrue(gate.run_gate_suites(self.checkout, full=True, target=gate.NO_GATE_ASSIGNMENT).passed)
            self.assertEqual(self.pass_records(), [original])

    @gate_suites("hooks")
    def test_assigned_aws_gate_accepts_a_staged_deletion_of_an_ignored_tracked_file(self) -> None:
        from scripts.aws_target import cloud_gate_run

        subject = self.checkout / "subject.txt"
        added = self.checkout / "ignored.txt"
        with (self.checkout / ".git/info/exclude").open("a") as excludes:
            _ = excludes.write("\n/subject.txt\n/ignored.txt\n")
        expected = subject.read_bytes()
        aws = gate.placement_target(placed("claude-aws"))
        remote = gate.GateRun((gate.GateJobResult("hooks", "test_first.py", 0, 1, ""),), 1, 0)

        def stage_deletion(*_args: object, **_kwargs: object) -> gate.GateRun:
            _ = self.git(self.checkout, "rm", "--cached", "subject.txt")
            return remote

        def commit_ignored_file(*_args: object, **_kwargs: object) -> gate.GateRun:
            self.write(added, "new tracked file\n")
            _ = self.git(self.checkout, "add", "-f", "ignored.txt")
            _ = self.git(self.checkout, "commit", "-qm", "Track the ignored file", "--only", "--", "ignored.txt")
            return remote

        with (mock.patch.dict(os.environ, self.environment),
              mock.patch.object(cloud_gate_run, "route", side_effect=stage_deletion) as route,
              contextlib.redirect_stdout(io.StringIO())):
            self.assertIs(gate.run_gate_suites(self.checkout, target=aws), remote)
            self.assertEqual(cloud_gate_run.working_tree(self.checkout),
                             (self.git(self.checkout, "rev-parse", "HEAD^{tree}"), {"subject.txt"}))
            route.side_effect = commit_ignored_file
            with self.assertRaisesRegex(GateRefused, "^The checkout changed during the gate$"):
                _ = gate.run_gate_suites(self.checkout, target=aws)
            self.assertEqual(route.call_count, 2)
        self.assertEqual(subject.read_bytes(), expected)
        self.assertEqual(self.git(self.checkout, "diff", "--cached", "--name-status"), "D\tsubject.txt")
        self.assertEqual(self.pass_records(), [])


if __name__ == "__main__":
    _ = unittest.main()
