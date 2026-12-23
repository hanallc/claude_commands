"""Test checkpoint gates on exact Git trees."""
from __future__ import annotations

from collections.abc import Callable, Sequence
import os
from pathlib import Path
import shlex
import subprocess
import sys
from textwrap import dedent
from typing import cast, final, override
from unittest.mock import patch

from scripts.build_queue.admission_jobs import ItemRecord
from scripts.lib.build_steps import GATE_PRELAUNCH_REFUSED_STATUS
from scripts.production import checkpoint_gate, land_queue, merge_bisect, merge_checkpoint
from scripts.production.merge_checkpoint_test_support import (
    DELIVERS, STARTED, TRIAL, MergeCheckpointFixture, configure_test_environment,
)


GATE_PASS = "gate: PASSED\n"
MODULE_RETRY = (
    "--- lib/test_retry.py exit=1 ---\n"
    "--- lib/test_retry.py passed on rerun alone; first run exit=1 ---\n"
)
NEXTEST_PASS = "     Summary [   0.010s] 1 test run: 1 passed, 0 skipped\n"
NEXTEST_FAIL = "        FAIL [   0.010s] (1/1) fixture::tests main_red\n"
NEXTEST_RETRY = "   FLAKY 2/2 [   0.010s] fixture::tests flaky_test\n"


def setUpModule() -> None:
    configure_test_environment()


@final
class MergeCheckpointTreeRunTests(MergeCheckpointFixture):
    def __init__(self, methodName: str = "runTest") -> None:
        super().__init__(methodName)
        self.base: str = ""
        self.tree_checkout: Path = Path()
        self.verify: str = ""

    @override
    def setUp(self) -> None:
        super().setUp()
        self.base = self.git("rev-parse", "main")
        self.tree_checkout = self.root / "tree-run"
        _ = self.git("worktree", "add", "--detach", str(self.tree_checkout), self.base)
        self.verify = str(self.bin / "verify.sh")
        self.executable(Path(self.verify), f"#!/bin/sh\nprintf %s {shlex.quote(NEXTEST_PASS)}\n")
        _ = cast(object, self.enterContext(patch.dict(os.environ, {
            **self.env, "CARGO_HOME": str(self.root / "cargo-home"), "MERGE_CHECKPOINT_VERIFY": self.verify,
        })))
        self.production_doc(merge_tests_line=None)

    def _commit(self, checkout: Path, *paths: str) -> str:
        _ = self.git("add", "--", *paths, cwd=checkout)
        _ = self.git("commit", "-m", "Change the fixture tree", cwd=checkout)
        return self.git("rev-parse", "HEAD", cwd=checkout)

    def _package(self, checkout: Path, folder: str, name: str, source: str = "") -> str:
        self.write(checkout, f"{folder}/Cargo.toml", f'[package]\nname = "{name}"\nversion = "0.1.0"\n')
        path = f"{folder}/src/lib.rs"
        self.write(checkout, path, source)
        return path

    def _tree_result(self, scope: Sequence[str], rows: tuple[str, ...] = (), *,
                     purpose: merge_bisect.Purpose = merge_bisect.Purpose.BISECT,
                     commands: tuple[tuple[str, ...], ...] = ()) -> merge_bisect.GateResult:
        run = merge_bisect.Run(purpose, self.base, rows)
        result = merge_checkpoint.run_tree(run, frozenset(scope), self.tree_checkout,
                                           merge_tests=commands, log=self.state / "group.log")
        if not isinstance(result, merge_bisect.GateResult) or not result.commit:
            self.fail(f"The gate did not build a commit. {result}")
        self.assertEqual(result.commit, self.git("rev-parse", "HEAD", cwd=self.tree_checkout))
        self.assertEqual(result.tree, self.git("rev-parse", f"{result.commit}^{{tree}}", cwd=self.tree_checkout))
        return result

    def _rust_command(self, folder: str, package: str) -> merge_bisect.CommandId:
        return merge_bisect.CommandId(folder, (self.verify, "test", package))

    def _gate_commands(self, *runs: tuple[int, str]) -> tuple[merge_bisect.CommandId, ...]:
        commands = tuple(("python3", "scripts/production/gate.py", "--module", f"lib/test_step_{index}.py")
                         for index in range(len(runs)))
        outputs = iter(
            subprocess.CompletedProcess(list(command), status, output, "")
            for command, (status, output) in zip(commands, runs, strict=True)
        )
        calls: list[tuple[tuple[str, ...], Path]] = []

        def launch(command: list[str], folder: Path, **_options: object) -> subprocess.CompletedProcess[str]:
            calls.append((tuple(command), folder))
            return next(outputs)

        _ = self.enterContext(patch.object(checkpoint_gate, "run_test_command", side_effect=launch))

        def assert_launches() -> None:
            # Fail fast (List 2714): a red command ends the run, so the later commands do not start.
            launched = [(command, self.tree_checkout) for command in commands]
            self.assertEqual(calls, launched[:len(calls)])

        self.addCleanup(assert_launches)
        return tuple(merge_bisect.CommandId(".", command) for command in commands)

    def test_joined_packages_keep_command_ids_and_items(self) -> None:
        self.write(self.promote, "Cargo.toml", '[workspace]\nresolver = "2"\nmembers = ["crates/*"]\n')
        names = ("alpha", "beta", "gamma")
        scope = frozenset(self._package(self.promote, f"crates/{name}", name) for name in names)
        base = self._commit(self.promote, "Cargo.toml", "crates")
        commands = tuple(self._rust_command(f"crates/{name}", name) for name in names)
        alpha, beta, gamma = commands
        joined = "alpha,beta,gamma"
        retry = "  FLAKY 2/2 [ 0.1s] beta::tests recovered\n"
        memory = "killed for memory: cargo nextest run --workspace; retrying once\n"
        summary = "  Summary [ 0.1s] 3 tests run: 2 failed\n"
        signal = "  FAIL [ 0.1s] (1/3) alpha one\n  SIGSEGV [ 0.1s] (2/3) beta crash\n"
        red = "  FAIL [ 0.1s] (1/3) beta::tests one\n  FAIL [ 0.1s] (2/3) gamma two\n"
        for case, status, output, expected in (
            ("pass", 0, memory + retry, [joined]),
            ("red", 1, retry + red + summary, [joined, "alpha"]),
            ("signal", 1, retry + signal + summary, [joined, "gamma"]),
            ("cancelled", 77, "  FAIL [ 0.1s] (1/3) alpha stale\n", [joined, *names]),
            ("build", 101, "error[E0001]: build error\n", [joined, "alpha", "beta"]),
            ("no verdict", 127, "", [joined, "alpha", "beta"]),
            ("items", 0, "", ["alpha,beta", "gamma"]),
        ):
            with self.subTest(case=case):
                authorized: list[tuple[merge_bisect.CommandId, ...]] = []

                def authorize(_tip: str, _tree: str, selected: tuple[merge_bisect.CommandId, ...]) -> bool:
                    authorized.append(selected)
                    return True

                def item(step: checkpoint_gate.CheckpointTestStep) -> ItemRecord:
                    return ItemRecord("L2" if case == "items" and step.command[-1] == "gamma" else "L1", "SUBMITTED")

                def launch(command: list[str], folder: Path, **_options: object) -> subprocess.CompletedProcess[str]:
                    if command[-1] == joined:
                        self.assertEqual(folder, self.tree_checkout)
                        return subprocess.CompletedProcess(command, status, output, "")
                    if command[-1] == "beta" and case != "cancelled":
                        return subprocess.CompletedProcess(command, 1, "  FAIL [ 0.1s] (1/1) beta one\n", "")
                    return subprocess.CompletedProcess(command, 0, "", "")

                with patch.object(checkpoint_gate, "run_test_command", side_effect=launch) as run:
                    result = merge_checkpoint.run_tree(merge_bisect.Run(merge_bisect.Purpose.MAIN, base, ()),
                                                       scope, self.tree_checkout, log=self.state / "group.log",
                                                       authorize=authorize, item_for_step=item)
                assert isinstance(result, merge_bisect.GateResult), result
                self.assertEqual(authorized, [commands])
                self.assertEqual([call.args[0] for call in run.call_args_list], [[self.verify, "test", name] for name in expected])
                if case == "red":
                    self.assertEqual(result.results, {alpha: merge_bisect.PASSED,
                                                      beta: merge_bisect.Failed(frozenset({"beta::tests one"})),
                                                      gamma: merge_bisect.Failed(frozenset({"gamma two"}))})
                elif case == "signal":
                    self.assertEqual(result.results, {alpha: merge_bisect.Failed(frozenset({"alpha one"})),
                                                      beta: merge_bisect.Failed(frozenset({"beta crash"})),
                                                      gamma: merge_bisect.PASSED})
                elif case in ("build", "no verdict"):
                    self.assertEqual(result.results, {alpha: merge_bisect.PASSED,
                                                      beta: merge_bisect.Failed(frozenset({"beta one"}))})
                else:
                    self.assertEqual(result.results, dict.fromkeys(commands, merge_bisect.PASSED))
                retries: set[tuple[merge_bisect.CommandId, str]] = {(beta, "beta::tests recovered")} if case in ("pass", "red", "signal") else set()
                if case == "pass":
                    retries.add((alpha, "cargo nextest run --workspace"))
                self.assertEqual(result.retried, retries)

    def test_planner_observes_joined_packages_in_authorized_order(self) -> None:
        self.write(self.promote, "Cargo.toml", '[workspace]\nresolver = "2"\nmembers = ["crates/*"]\n')
        names = ("alpha", "beta", "gamma")
        paths = tuple(self._package(self.promote, f"crates/{name}", name) for name in names)
        commands = tuple(self._rust_command(f"crates/{name}", name) for name in names)
        failure = merge_bisect.Failed(frozenset({"beta bad"}))
        for count in (2, 3):
            with self.subTest(count=count):
                if count == 3:
                    self.write(self.promote, "crates/beta/.cargo/config.toml", "# Private configuration\n")
                base = self._commit(self.promote, "Cargo.toml", "crates")
                scope = frozenset(paths[:count])
                initial = merge_bisect.GateResult("tip", "tree", (commands[1],), {commands[1]: failure})
                plan = merge_bisect.start(("row",), {"row": frozenset()}, base, scope, initial)
                action = merge_bisect.next_action(plan)
                assert isinstance(action, merge_bisect.Run)
                authorized: list[merge_bisect.GateToRun] = []

                def authorize(commit: str, tree: str, selected: tuple[merge_bisect.CommandId, ...]) -> bool:
                    assert isinstance(action, merge_bisect.Run)
                    gate = merge_bisect.prepare_gate(plan, action, commit, tree, selected)
                    assert isinstance(gate, merge_bisect.GateToRun)
                    authorized.append(gate)
                    return True

                def launch(command: list[str], *_args: object, **_options: object) -> subprocess.CompletedProcess[str]:
                    if command[-1] == "alpha,beta":
                        output = "  FLAKY 2/2 [ 0.1s] alpha ok\n  FAIL [ 0.1s] (2/2) beta bad\n  Summary [ 0.1s] 2 tests run: 1 failed\n"
                        return subprocess.CompletedProcess(command, 1, output, "")
                    if "gamma" in command[-1]:
                        return subprocess.CompletedProcess(command, 1, "  FAIL [ 0.1s] (1/1) gamma bad\n", "")
                    return subprocess.CompletedProcess(command, 0, "", "")

                with patch.object(checkpoint_gate, "run_test_command", side_effect=launch) as run:
                    result = merge_checkpoint.run_tree(action, scope, self.tree_checkout, log=self.state / "group.log",
                                                       authorize=authorize)
                assert isinstance(result, merge_bisect.GateResult), result
                gate, = authorized
                _ = merge_bisect.observe(plan, gate, result)
                self.assertEqual(result.selected, commands[:count])
                self.assertEqual([call.args[0][-1] for call in run.call_args_list],
                                 ["alpha,beta", "alpha"] if count == 2 else ["alpha", "beta", "gamma"])
                if count == 2:
                    self.assertEqual(result.results, {commands[0]: merge_bisect.PASSED, commands[1]: failure})
                    self.assertEqual(result.retried, {(commands[0], "alpha ok")})
                else:
                    self.assertEqual(result.results, {commands[0]: merge_bisect.PASSED, commands[1]: merge_bisect.PASSED,
                                                      commands[2]: merge_bisect.Failed(frozenset({"gamma bad"}))})

    def test_early_red_names_the_bad_row_after_an_authorized_confirmation(self) -> None:
        self.write(self.promote, "Cargo.toml", '[workspace]\nresolver = "2"\nmembers = ["crates/*"]\n')
        names = ("alpha", "beta", "gamma")
        paths = tuple(self._package(self.promote, f"crates/{name}", name) for name in names)
        self.base = self._commit(self.promote, "Cargo.toml", "crates")
        _ = self.git("reset", "--hard", self.base, cwd=self.unit)
        row = self.checkpoint(paths[0], "// bad change\n", push=False)
        commands = tuple(self._rust_command(f"crates/{name}", name) for name in names)
        for joined in (False, True):
            with self.subTest(joined=joined):
                failed = "beta" if joined else "alpha"

                def item(step: checkpoint_gate.CheckpointTestStep) -> ItemRecord:
                    index = names.index(step.command[-1])
                    return ItemRecord("L1" if joined and index < 2 else f"L{index + 1}", "SUBMITTED")

                def launch(command: list[str], *_args: object, **_options: object) -> subprocess.CompletedProcess[str]:
                    if failed in command[-1].split(","):
                        return subprocess.CompletedProcess(command, 1, f"  FAIL [ 0.1s] (1/2) {failed} bad\n", "")
                    return subprocess.CompletedProcess(command, 0, "", "")

                scope = frozenset(paths)
                with patch.object(checkpoint_gate, "run_test_command", side_effect=launch):
                    initial = merge_checkpoint.run_tree(merge_bisect.Run(merge_bisect.Purpose.BISECT, self.base, (row,)),
                                                        scope, self.tree_checkout, item_for_step=item)
                assert isinstance(initial, merge_bisect.GateResult)
                plan = merge_bisect.start((row,), {row: frozenset()}, self.base, scope, initial)
                main = merge_bisect.next_action(plan)
                assert isinstance(main, merge_bisect.Run)
                green = merge_bisect.GateResult(self.base, "main-tree", commands, dict.fromkeys(commands, merge_bisect.PASSED))
                plan = merge_bisect.observe(plan, main, green)
                action = merge_bisect.next_action(plan)
                assert isinstance(action, merge_bisect.Run)
                authorized: list[merge_bisect.GateToRun] = []

                def authorize(commit: str, tree: str, selected: tuple[merge_bisect.CommandId, ...]) -> bool:
                    assert isinstance(action, merge_bisect.Run)
                    gate = merge_bisect.prepare_gate(plan, action, commit, tree, selected)
                    assert isinstance(gate, merge_bisect.GateToRun)
                    authorized.append(gate)
                    return True

                with patch.object(checkpoint_gate, "run_test_command", side_effect=launch) as run:
                    result = merge_checkpoint.run_tree(action, scope, self.tree_checkout, authorize=authorize, item_for_step=item)
                assert isinstance(result, merge_bisect.GateResult)
                gate, = authorized
                self.assertEqual(gate.selected, commands)
                self.assertEqual(result.selected, commands[:2] if joined else commands[:1])
                self.assertEqual([call.args[0][-1] for call in run.call_args_list], ["alpha,beta", "alpha"] if joined else ["alpha"])
                finished = merge_bisect.observe(plan, gate, result)
                decision, = merge_bisect.results(finished).rows
                self.assertEqual((decision.row, decision.outcome), (row, merge_bisect.Outcome.SENT_BACK))
                self.assertEqual(decision.evidence, {(commands[names.index(failed)], f"{failed} bad")})
                self.assertEqual(merge_bisect.command_attempts(finished, result.tree, commands[2]), 0)

    def test_selection_uses_scope_and_packages_in_each_tree(self) -> None:
        self.write(self.promote, "Cargo.toml", '[workspace]\nresolver = "2"\nmembers = ["crates/*"]\n')
        main_red = self._package(self.promote, "crates/main_red", "main_red")
        outside = self._package(self.promote, "crates/outside", "outside")
        self.base = self._commit(self.promote, "Cargo.toml", "crates")
        _ = self.git("reset", "--hard", self.base, cwd=self.unit)
        _ = self.git("reset", "--hard", self.base, cwd=self.other)
        a = self.checkpoint(main_red, "// Change the package on main.\n", push=False)
        package_b = self._package(self.other, "crates/only_b", "only_b")
        b = self._commit(self.other, "crates/only_b")
        self.executable(Path(self.verify), "#!/bin/sh\n"
                        + f"if [ \"$2\" = main_red ]; then printf %s {shlex.quote(NEXTEST_FAIL)}; exit 1; fi\n"
                        + f"printf %s {shlex.quote(NEXTEST_PASS)}\n")
        scope = (main_red, package_b)
        main_command = self._rust_command("crates/main_red", "main_red")

        main = self._tree_result(scope, purpose=merge_bisect.Purpose.MAIN)
        self.assertEqual(main.commit, self.base)
        self.assertEqual(main.selected, (main_command,))
        self.assertEqual(main.results, {main_command: merge_bisect.Failed(frozenset({"fixture::tests main_red"}))})
        part = self._tree_result(scope, (a,))
        self.assertEqual(part.selected, (main_command,))
        self.assertFalse((self.tree_checkout / package_b).exists())
        # A red command ends the run (fail fast, List 2714): the group run passes, so it runs each selected command.
        self.executable(Path(self.verify), f"#!/bin/sh\nprintf %s {shlex.quote(NEXTEST_PASS)}\n")
        group = self._tree_result(scope, (a, b))
        self.assertEqual(group.selected, (main_command, self._rust_command("crates/only_b", "only_b")))
        self.assertTrue((self.tree_checkout / outside).is_file())

    def test_untracked_cargo_manifest_cannot_select_a_package(self) -> None:
        source = self._package(self.tree_checkout, "crates/untracked", "untracked")

        result = self._tree_result((source,), purpose=merge_bisect.Purpose.MAIN)

        self.assertEqual(result.selected, ())
        self.assertIsNone(result.no_verdict)
        self.assertFalse((self.tree_checkout / "crates/untracked/Cargo.toml").exists())

    def test_same_command_in_two_workspaces_has_two_results(self) -> None:
        first = self._package(self.unit, "vendor/first/crates/shared", "shared")
        second = self._package(self.unit, "vendor/second/crates/shared", "shared")
        for folder in ("first", "second"):
            self.write(self.unit, f"vendor/{folder}/Cargo.toml", '[workspace]\nmembers = ["crates/shared"]\n')
        row = self._commit(self.unit, "vendor")
        self.executable(Path(self.verify), "#!/bin/sh\n"
                        + f"case \"$PWD\" in */vendor/second/*|*/vendor/second) "
                        + f"printf %s {shlex.quote(NEXTEST_FAIL)}; exit 1;; esac\n"
                        + f"printf %s {shlex.quote(NEXTEST_PASS)}\n")

        result = self._tree_result((first, second), (row,))

        passed = self._rust_command("vendor/first/crates/shared", "shared")
        failed = self._rust_command("vendor/second/crates/shared", "shared")
        self.assertEqual(result.selected, (passed, failed))
        self.assertEqual(result.results, {passed: merge_bisect.PASSED,
                                          failed: merge_bisect.Failed(frozenset({"fixture::tests main_red"}))})

    def test_retried_middle_command_keeps_running_later_commands(self) -> None:
        first, middle, last = self._gate_commands((0, GATE_PASS), (0, MODULE_RETRY + GATE_PASS), (0, GATE_PASS))

        result = self._tree_result((), commands=(first.args, middle.args, last.args))

        self.assertEqual(result.selected, (first, middle, last))
        self.assertEqual(result.results, dict.fromkeys((first, middle, last), merge_bisect.PASSED))
        self.assertEqual(result.retried, frozenset({(middle, "lib/test_retry.py")}))

    def test_failed_command_keeps_its_failure_and_its_retried_module(self) -> None:
        command, = self._gate_commands((1, MODULE_RETRY + "--- lib/test_red.py exit=1 ---\n"))

        result = self._tree_result((), commands=(command.args,))

        self.assertEqual(result.selected, (command,))
        self.assertEqual(result.results, {command: merge_bisect.Failed(frozenset({"lib/test_red.py"}))})
        self.assertEqual(result.retried, frozenset({(command, "lib/test_retry.py")}))

    def test_module_that_failed_again_alone_is_confirmed(self) -> None:
        # List 2714 way B: a module red again alone in the same run is stable at once. A red module with no rerun is not.
        command, = self._gate_commands((1, "--- lib/test_red.py first run exit=1 ---\n"
                                            + "--- lib/test_red.py rerun alone exit=1 ---\n"
                                            + "--- lib/test_other.py exit=1 ---\n"))

        result = self._tree_result((), commands=(command.args,))

        self.assertEqual(result.results, {command: merge_bisect.Failed(frozenset({"lib/test_red.py",
                                                                                   "lib/test_other.py"}))})
        self.assertEqual(result.confirmed, frozenset({(command, "lib/test_red.py")}))

    def test_missing_import_in_a_retried_module_does_not_mask_a_red_module(self) -> None:
        output = ("--- lib/test_retry.py passed on rerun alone; first run exit=1 ---\n"
                  "Traceback (most recent call last):\n"
                  "  File \"/runner/python/lib/python3.13/sqlite3/dbapi2.py\", line 27, in <module>\n"
                  "    from _sqlite3 import *\n"
                  "ModuleNotFoundError: No module named '_sqlite3'\n"
                  "--- lib/test_red.py exit=1 ---\n"
                  "FAILED (failures=1)\n")
        command, = self._gate_commands((1, output))

        result = self._tree_result((), commands=(command.args,))

        self.assertEqual(result.results, {command: merge_bisect.Failed(frozenset({"lib/test_red.py"}))})
        self.assertEqual(result.retried, frozenset({(command, "lib/test_retry.py")}))

    def test_first_failed_command_ends_the_run(self) -> None:
        first, second = self._gate_commands((1, "--- lib/test_first.py exit=1 ---\n"),
                                            (1, "--- lib/test_second.py exit=1 ---\n"))

        result = self._tree_result((), commands=(first.args, second.args))

        self.assertEqual(result.selected, (first,))
        self.assertEqual(result.results, {first: merge_bisect.Failed(frozenset({"lib/test_first.py"}))})

    def test_placement_stop_has_no_verdict(self) -> None:
        command, = self._gate_commands((GATE_PRELAUNCH_REFUSED_STATUS, "REFUSED: no runner\n"))

        result = self._tree_result((), commands=(command.args,))

        self.assertEqual(result.selected, (command,))
        self.assertIsInstance(result.results[command], merge_bisect.NoVerdict)

    def test_gate_module_that_did_not_start_has_no_verdict(self) -> None:
        outputs = tuple(
            (1, "--- lib/test_red.py exit=1 ---\n"
             + "--- lib/test_pending.py exit=124 ---\n"
             + f"{indent}did not start before the time limit\n"
             + "gate: types or suites failed\n")
            for indent in ("", "  ")
        )
        commands = self._gate_commands(*outputs)

        result = self._tree_result((), commands=tuple(command.args for command in commands))

        for command in commands:
            verdict = result.results[command]
            self.assertIsInstance(verdict, merge_bisect.NoVerdict)
            assert isinstance(verdict, merge_bisect.NoVerdict)
            self.assertIn("did not start before the time limit", verdict.reason)

    def test_indented_module_diagnostics_keep_their_verdicts(self) -> None:
        heading = "--- lib/test_red.py exit=1 ---\n"
        # A red command ends the run (fail fast, List 2714), so the command with no verdict runs first.
        runner, build = self._gate_commands(
            (1, heading + "  ModuleNotFoundError: No module named '_sqlite3'\n"),
            (1, heading + "  SyntaxError: invalid syntax\n"),
        )

        result = self._tree_result((), commands=(runner.args, build.args))

        self.assertEqual(result.results[build], merge_bisect.Failed(frozenset({f"build:{shlex.join(build.args)}"})))
        self.assertIsInstance(result.results[runner], merge_bisect.NoVerdict)

    def test_placement_stop_keeps_earlier_pass_and_retry(self) -> None:
        first, second = self._gate_commands((0, MODULE_RETRY + GATE_PASS),
                                            (GATE_PRELAUNCH_REFUSED_STATUS, "REFUSED: no runner\n"))

        result = self._tree_result((), commands=(first.args, second.args))

        self.assertEqual(result.selected, (first, second))
        self.assertEqual(result.results[first], merge_bisect.PASSED)
        self.assertEqual(result.retried, frozenset({(first, "lib/test_retry.py")}))
        self.assertIsInstance(result.results[second], merge_bisect.NoVerdict)

    def test_invalid_toml_reports_the_manifest_on_the_built_commit(self) -> None:
        path = "crates/bad/Cargo.toml"
        row = self.checkpoint(path, "[package\n", push=False)
        with (patch.object(checkpoint_gate, "run_test_command") as launch,
              patch.object(merge_checkpoint, "finish_batch_stop") as outer_stop):
            result = self._tree_result((path,), (row,))

        self.assertEqual(self.git("rev-parse", f"{result.commit}^2", cwd=self.tree_checkout), row)
        command = merge_bisect.CommandId(".", ("select",))
        self.assertEqual(result.selected, (command,))
        self.assertEqual(result.results, {command: merge_bisect.Failed(frozenset({f"select:{path}"}))})
        launch.assert_not_called()
        outer_stop.assert_not_called()

    def test_empty_manifest_reports_a_selection_failure(self) -> None:
        source = self._package(self.promote, "crates/fixture", "fixture")
        path = "crates/fixture/Cargo.toml"
        self.base = self._commit(self.promote, "crates")
        _ = self.git("reset", "--hard", self.base, cwd=self.unit)
        row = self.checkpoint(path, "", push=False)

        result = self._tree_result((source, path), (row,))

        command = merge_bisect.CommandId(".", ("select",))
        self.assertEqual(result.selected, (command,))
        self.assertEqual(result.results, {command: merge_bisect.Failed(frozenset({f"select:{path}"}))})
        self.assertEqual(self.git("rev-parse", f"{result.commit}^2", cwd=self.tree_checkout), row)

    def test_conflict_keeps_the_base_and_ordered_rows_without_starting_the_gate(self) -> None:
        first = self.checkpoint("src/alpha.txt", "First row\n", push=False)
        self.write(self.other, "src/alpha.txt", "Second row\n")
        second = self._commit(self.other, "src/alpha.txt")
        run = merge_bisect.Run(merge_bisect.Purpose.BISECT, self.base, (first, second))
        with (patch.object(checkpoint_gate, "test_steps") as select,
              patch.object(checkpoint_gate, "run_test_command") as launch):
            result = merge_checkpoint.run_tree(run, frozenset({"src/alpha.txt"}), self.tree_checkout)

        self.assertEqual(result, merge_bisect.MergeConflict(self.base, (first, second), second))
        select.assert_not_called()
        launch.assert_not_called()

    def test_real_launcher_runs_rust_and_custom_commands_on_the_singleton_tree(self) -> None:
        source = self._package(self.unit, ".", "fixture", "pub fn singleton() {}\n")
        row = self._commit(self.unit, "Cargo.toml", source)
        self.executable(Path(self.verify), "#!/bin/sh\n"
                        + "grep -q singleton src/lib.rs || exit 2\n"
                        + "printf 'Rust %s\\n' \"$*\" >> \"$CHECKPOINT_TEST_STATE/launches\"\n"
                        + f"printf %s {shlex.quote(NEXTEST_PASS)}\n")
        custom = self.bin / "custom-check"
        self.executable(custom, "#!/bin/sh\n"
                        + "grep -q singleton src/lib.rs || exit 2\n"
                        + "printf 'Custom %s\\n' \"$*\" >> \"$CHECKPOINT_TEST_STATE/launches\"\n")
        custom_args = (str(custom), "check")
        result = self._tree_result((source,), (row,), commands=(custom_args,))

        self.assertEqual(result.selected, (self._rust_command(".", "fixture"), merge_bisect.CommandId(".", custom_args)))
        self.assertEqual(result.results, dict.fromkeys(result.selected, merge_bisect.PASSED))
        self.assertEqual((self.state / "launches").read_text(encoding="utf-8").splitlines(),
                         ["Rust test fixture", "Custom check"])
        log = (self.state / "group.log").read_text(encoding="utf-8")
        for value in (self.base, result.commit, result.tree, shlex.join(custom_args), "merge_test_1_EXIT=0"):
            self.assertIn(value, log)

    def test_each_command_starts_with_tracked_files_restored_and_keeps_the_cache(self) -> None:
        path = "tracked.txt"
        self.write(self.unit, path, "built tree\n")
        with (self.unit / ".gitignore").open("a", encoding="utf-8") as ignore:
            _ = ignore.write("target/\n")
        row = self._commit(self.unit, path, ".gitignore")
        edit = (sys.executable, "-c", dedent(r"""
            from pathlib import Path
            import subprocess

            Path("tracked.txt").write_text("staged change\n")
            subprocess.run(["git", "add", "tracked.txt"], check=True)
            Path("tracked.txt").write_text("worktree change\n")
            Path("target").mkdir()
            Path("target/cache").touch()
            """))
        check = (sys.executable, "-c", dedent(r"""
            from pathlib import Path
            import subprocess

            assert Path("tracked.txt").read_text() == "built tree\n"
            subprocess.run(["git", "diff", "--cached", "--exit-code"], check=True)
            assert Path("target/cache").is_file()
            """))

        result = self._tree_result((path,), (row,), commands=(edit, check))

        log = (self.state / "group.log").read_text(encoding="utf-8")
        self.assertEqual(result.results, dict.fromkeys(result.selected, merge_bisect.PASSED), log)
        self.assertEqual(len(result.selected), 2)
        self.assertRegex(log, r"merge test 1 changed tracked files:\n.* tracked\.txt")

    def test_next_command_runs_without_generated_cargo_config_and_keeps_cache(self) -> None:
        ignore = self.unit / ".gitignore"
        with ignore.open("a", encoding="utf-8") as output:
            _ = output.write("target/\n")
        row = self._commit(self.unit, ".gitignore")
        create = (sys.executable, "-c", dedent(r"""
            from pathlib import Path

            Path(".cargo").mkdir()
            Path(".cargo/config.toml").write_text("[net]\noffline = true\n")
            Path("target").mkdir()
            Path("target/cache").touch()
            """))
        check = (sys.executable, "-c", dedent("""
            from pathlib import Path

            assert not Path(".cargo/config.toml").exists()
            assert Path("target/cache").is_file()
            """))

        result = self._tree_result((".gitignore",), (row,), commands=(create, check))

        log = (self.state / "group.log").read_text(encoding="utf-8")
        self.assertEqual(len(result.selected), 2)
        self.assertEqual(result.results, dict.fromkeys(result.selected, merge_bisect.PASSED), log)

    def test_restore_failure_keeps_the_command_retry(self) -> None:
        command, later = self._gate_commands((0, MODULE_RETRY + GATE_PASS), (0, GATE_PASS))
        run = cast(Callable[..., subprocess.CompletedProcess[str]], subprocess.run)
        status_checks = 0

        def fail_first_restore(args: list[str], **options: object) -> subprocess.CompletedProcess[str]:
            nonlocal status_checks
            if args[:3] == ["git", "status", "--porcelain=v2"]:
                status_checks += 1
                if status_checks == 3:
                    raise OSError("Cannot restore the gate checkout.")
            return run(args, **options)

        with patch.object(subprocess, "run", side_effect=fail_first_restore):
            result = self._tree_result((), commands=(command.args, later.args))

        self.assertEqual(result.results, {
            command: merge_bisect.NoVerdict("Cannot restore the gate checkout."), later: merge_bisect.PASSED,
        })
        self.assertEqual(result.retried, frozenset({(command, "lib/test_retry.py")}))

    def test_direct_singleton_batch_runs_rust_and_custom_commands(self) -> None:
        self.production_doc(merge_tests_line="- **Merge tests:** `verify.sh test fixture`, `checkpoint-test`")
        self.executable(Path(self.verify), "#!/bin/sh\n"
                        + f"printf %s {shlex.quote(NEXTEST_PASS)}\n"
                        + "printf '%s\\n' \"$*\" >> \"$CHECKPOINT_TEST_STATE/verify-launches\"\n")
        row = self.checkpoint()
        batch = self.root / "batch.txt"
        invocation = shlex.join(["alpha", "2", row, "--started", STARTED, "--review-trial", TRIAL,
                                 "--list-item", "L1", "--delivers", DELIVERS, "--scratch", str(self.state)])
        land_queue.add("alpha 2", invocation=invocation, destination="example", branch="production",
                       policy="all", approved_by="fixture-producer")
        _ = batch.write_text(invocation + "\n", encoding="utf-8")

        run_tree = cast(Callable[..., merge_bisect.GateResult | merge_bisect.MergeConflict], merge_checkpoint.run_tree)

        def check_gate(*args: object, **kwargs: object) -> merge_bisect.GateResult:
            result = run_tree(*args, **kwargs)
            assert isinstance(result, merge_bisect.GateResult), result
            self.assertEqual(len(result.selected), 2)
            self.assertEqual(result.results, dict.fromkeys(result.selected, merge_bisect.PASSED))
            return result

        with patch.object(merge_checkpoint, "run_tree", side_effect=check_gate) as run:
            result = self.invoke(["--production", "example", "--batch", str(batch)])

        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        run.assert_called_once()
        self.assertEqual((self.state / "verify-launches").read_text(encoding="utf-8").splitlines(), ["test fixture"])
        self.assertEqual(self.events("checkpoint-test"), [[]])
        self.assertEqual(self.git("rev-parse", "production^2", cwd=self.origin), row)

    def test_rust_compile_failure_is_a_build_failure(self) -> None:
        source = self._package(self.unit, ".", "fixture", 'pub fn broken() -> u8 { "text" }\n')
        row = self._commit(self.unit, "Cargo.toml", source)
        self.executable(Path(self.verify), dedent("""\
            #!/bin/sh
            if grep -Fq 'pub fn broken() -> u8 { "text" }' src/lib.rs; then
                printf '%s\\n' 'error[E0308]: mismatched types' ' --> src/lib.rs:1:24' >&2
                exit 101
            fi
            exit 0
            """))

        result = self._tree_result((source,), (row,))

        command = self._rust_command(".", "fixture")
        self.assertEqual(result.selected, (command,))
        self.assertEqual(result.results, {command: merge_bisect.Failed(frozenset({f"build:{shlex.join(command.args)}"}))})

    def test_nextest_failure_keeps_its_name_when_test_output_contains_a_compiler_error(self) -> None:
        output = (NEXTEST_FAIL + "  stderr ───\n"
                  + "error[E0308]: mismatched types\n"
                  + " --> src/lib.rs:1:24\n"
                  + "error: test run failed\n")
        self.executable(Path(self.verify), f"#!/bin/sh\nprintf %s {shlex.quote(output)}\nexit 101\n")
        args = (self.verify, "test", "fixture")

        result = self._tree_result((), commands=(args,))

        command = merge_bisect.CommandId(".", args)
        self.assertEqual(result.results, {command: merge_bisect.Failed(frozenset({"fixture::tests main_red"}))})

    def test_missing_gate_import_in_the_built_tree_is_a_build_failure(self) -> None:
        gate = "scripts/production/gate.py"
        module = "scripts/production/gate_modules.py"
        self.write(self.promote, gate, "import gate_modules\n")
        self.write(self.promote, module, "")
        self.base = self._commit(self.promote, "scripts")
        _ = self.git("reset", "--hard", self.base, cwd=self.unit)
        (self.unit / module).unlink()
        row = self._commit(self.unit, module)
        args = (sys.executable, gate)

        def launch(command: list[str], folder: Path, **_options: object) -> subprocess.CompletedProcess[str]:
            return subprocess.run(command, cwd=folder, capture_output=True, text=True, check=False)

        with patch.object(checkpoint_gate, "run_test_command", side_effect=launch):
            result = self._tree_result((module,), (row,), commands=(args,))

        command = merge_bisect.CommandId(".", args)
        self.assertEqual(result.results, {command: merge_bisect.Failed(frozenset({f"build:{shlex.join(args)}"}))})
        log = (self.state / "group.log").read_text(encoding="utf-8")
        self.assertIn("ModuleNotFoundError: No module named 'gate_modules'", log)

    def test_missing_sqlite_extension_in_the_runner_has_no_verdict(self) -> None:
        command, = self._gate_commands((1, dedent("""
            Traceback (most recent call last):
              File "/runner/python/lib/python3.13/sqlite3/dbapi2.py", line 27, in <module>
                from _sqlite3 import *
            ModuleNotFoundError: No module named '_sqlite3'
            """)))

        result = self._tree_result((), commands=(command.args,))

        verdict = result.results[command]
        self.assertIsInstance(verdict, merge_bisect.NoVerdict)
        assert isinstance(verdict, merge_bisect.NoVerdict)
        self.assertIn("No module named '_sqlite3'", verdict.reason)

    def test_verify_memory_retry_keeps_the_command_identity(self) -> None:
        source = self._package(self.unit, ".", "fixture")
        row = self._commit(self.unit, "Cargo.toml", source)
        nextest = "cargo nextest run -p fixture"
        self.executable(Path(self.verify), "#!/bin/sh\n"
                        + f"printf '%s\\n' 'killed for memory: {nextest}; retrying once' >&2\n"
                        + f"printf %s {shlex.quote(NEXTEST_PASS)}\n")

        result = self._tree_result((source,), (row,))

        command = self._rust_command(".", "fixture")
        self.assertEqual(result.selected, (command,))
        self.assertEqual(result.results, {command: merge_bisect.PASSED})
        self.assertEqual(result.retried, frozenset({(command, nextest)}))

    def test_nextest_flaky_success_keeps_the_test_name(self) -> None:
        source = self._package(self.unit, ".", "fixture")
        row = self._commit(self.unit, "Cargo.toml", source)
        self.executable(Path(self.verify), f"#!/bin/sh\nprintf %s {shlex.quote(NEXTEST_RETRY + NEXTEST_PASS)}\n")

        result = self._tree_result((source,), (row,))

        command = self._rust_command(".", "fixture")
        self.assertEqual(result.selected, (command,))
        self.assertEqual(result.results, {command: merge_bisect.PASSED})
        self.assertEqual(result.retried, frozenset({(command, "fixture::tests flaky_test")}))

    def test_flaky_pass_keeps_the_failure_of_the_same_test_in_another_binary(self) -> None:
        output = ("   FLAKY 2/2 [   0.010s] (1/2) fixture::first test_smoke\n"
                  + "  TRY 2 FAIL [   0.010s] (2/2) fixture::second test_smoke\n")
        self.executable(Path(self.verify), f"#!/bin/sh\nprintf %s {shlex.quote(output)}\nexit 100\n")
        args = (self.verify, "test", "fixture")

        result = self._tree_result((), commands=(args,))

        command = merge_bisect.CommandId(".", args)
        self.assertEqual(result.results, {command: merge_bisect.Failed(frozenset({"fixture::second test_smoke"}))})
        self.assertEqual(result.retried, frozenset({(command, "fixture::first test_smoke")}))

    def test_nextest_timeout_keeps_the_test_name(self) -> None:
        output = "     TIMEOUT [  60.000s] (1/1) fixture::tests tests::sleepy\nerror: test run failed\n"
        self.executable(Path(self.verify), f"#!/bin/sh\nprintf %s {shlex.quote(output)}\nexit 100\n")
        args = (self.verify, "test", "fixture")

        result = self._tree_result((), commands=(args,))

        command = merge_bisect.CommandId(".", args)
        self.assertEqual(result.results, {command: merge_bisect.Failed(frozenset({"fixture::tests tests::sleepy"}))})

    def test_new_example_is_selected_only_after_its_row_merges(self) -> None:
        self.write(self.promote, "Cargo.toml", '[workspace]\nresolver = "2"\nmembers = ["crates/*"]\n')
        source = self._package(self.promote, "crates/fixture", "fixture")
        self.base = self._commit(self.promote, "Cargo.toml", "crates")
        for worktree in (self.unit, self.other):
            _ = self.git("reset", "--hard", self.base, cwd=worktree)
        a = self.checkpoint(source, "pub fn row_a() {}\n", push=False)
        path = "crates/fixture/examples/demo.rs"
        self.write(self.other, path, "fn main() {}\n")
        b = self._commit(self.other, path)
        package = self._rust_command("crates/fixture", "fixture")
        example = merge_bisect.CommandId("crates/fixture", (self.verify, "example", "fixture", "--name", "demo"))
        scope = (source, path)
        self.executable(Path(self.verify), "#!/bin/sh\n"
                        + f"if [ \"$1\" = example ]; then printf %s {shlex.quote(NEXTEST_FAIL)}; exit 1; fi\n"
                        + f"printf %s {shlex.quote(NEXTEST_PASS)}\n")
        self.executable(self.bin / "cargo", dedent("""\
            #!/usr/bin/env python3
            import json
            from pathlib import Path
            import sys

            assert sys.argv[1:] == ["metadata", "--no-deps", "--format-version", "1"]
            package = Path.cwd()
            source = package / "examples/demo.rs"
            targets = [{"name": "demo", "kind": ["example"], "src_path": str(source)}] if source.is_file() else []
            print(json.dumps({"packages": [{"manifest_path": str(package / "Cargo.toml"), "targets": targets}]}))
            """))

        group = self._tree_result(scope, (a, b))
        self.assertEqual(group.selected, (package, example))
        self.assertEqual(group.results, {package: merge_bisect.PASSED,
                                         example: merge_bisect.Failed(frozenset({"fixture::tests main_red"}))})
        plan = merge_bisect.start((a, b), {a: frozenset(), b: frozenset()}, self.base, frozenset(scope), group)
        main_run = merge_bisect.Run(merge_bisect.Purpose.MAIN, self.base, ())
        self.assertEqual(merge_bisect.next_action(plan), main_run)
        main = self._tree_result(scope, purpose=merge_bisect.Purpose.MAIN)
        self.assertEqual(main.selected, (package,))
        plan = merge_bisect.observe(plan, main_run, main)
        part_run = merge_bisect.Run(merge_bisect.Purpose.BISECT, self.base, (a,))
        self.assertEqual(merge_bisect.next_action(plan), part_run)
        part = self._tree_result(scope, (a,))
        self.assertEqual(part.selected, (package,))
        self.assertEqual(part.results, {package: merge_bisect.PASSED})
        self.assertEqual(self.git("rev-list", "--parents", "-n", "1", part.commit, cwd=self.tree_checkout).split(),
                         [part.commit, self.base, a])
        self.assertFalse((self.tree_checkout / path).exists())
        plan = merge_bisect.observe(plan, part_run, part)
        # Each part runs on main before a publication (List 2714). The example of b is selected in its own run.
        other_run = merge_bisect.Run(merge_bisect.Purpose.BISECT, self.base, (b,))
        self.assertEqual(merge_bisect.next_action(plan), other_run)
        other = self._tree_result(scope, (b,))
        self.assertEqual(other.selected, (package, example))
        plan = merge_bisect.observe(plan, other_run, other)
        # a is the one green part of the level, so it publishes at once.
        publish = merge_bisect.Publish((a,), part.commit)
        self.assertEqual(merge_bisect.next_action(plan), publish)
        plan = merge_bisect.published(plan, publish, part.commit)
        self.assertEqual(merge_bisect.results(plan).rows[0].outcome, merge_bisect.Outcome.MERGED)
        # The red row runs once more on the same tree to confirm its failure.
        self.assertEqual(merge_bisect.next_action(plan), other_run)
        plan = merge_bisect.observe(plan, other_run, self._tree_result(scope, (b,)))
        self.assertEqual(merge_bisect.results(plan).rows[1].outcome, merge_bisect.Outcome.SENT_BACK)
