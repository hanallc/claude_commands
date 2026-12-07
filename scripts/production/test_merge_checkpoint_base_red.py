"""Check how checkpoint merges handle reds that also occur on the base."""
from __future__ import annotations

import json
import subprocess
import unittest
from pathlib import Path
from typing import final
from unittest.mock import patch

from scripts.lib.build_steps import GATE_PRELAUNCH_REFUSED_STATUS
from scripts.production import checkpoint_gate, merge_checkpoint, staff
from scripts.production.gate_routes import GateJobResult, GateRun, report_module_outcomes
from scripts.production.merge_checkpoint_test_support import MergeCheckpointFixture, configure_test_environment
from scripts.production.production_doc import ProductionDocument
from scripts.review_links import new_item

MERGE_TEST = "- **Merge tests:** `verify.sh test cargo-tile`"
GATE = ["py", "/repo/scripts/production/gate.py", "--checkout", ".", "--tests-only"]


def setUpModule() -> None:
    configure_test_environment()


@final
class RedNameTests(unittest.TestCase):
    def test_main_probe_reads_both_attempts_from_an_older_mac_guest(self) -> None:
        module = "lib/test_first.py"
        modules = frozenset({module})
        for first, retry, expected in (
            ("first assertion", "second assertion", merge_checkpoint.MainRed(modules)),
            ("killed: peak memory exceeds the limit", "second assertion", None),
            ("first assertion", "killed: still running after 600 s, the module time limit", None),
            ("first assertion", "test_first.py: a test read live memory /fixture", None),
        ):
            with self.subTest(first=first, retry=retry):
                output = (f"Mac Linux guest gate failed\n--- {module} first run exit=1 ---\n{first}\n"
                          f"--- {module} exit=1 ---\n{retry}\n")
                self.assertEqual(merge_checkpoint.main_red(GATE, subprocess.CompletedProcess(GATE, 1, "", output),
                                                          modules), expected)

    def test_main_probe_requires_a_second_ordinary_failure(self) -> None:
        failed = GateJobResult("lib", "test_first.py", 1, 1, "first failure")
        stopped = GateJobResult("lib", "test_busy.py", 124, 10, "time limit", killed_for="time limit")
        modules = frozenset({failed.name, stopped.name})
        run = GateRun((failed, stopped), 10, 0, executions=(failed, stopped), time_limit_report="time limit")
        self.assertEqual(run.module_outcomes()[failed.name], "unconfirmed")
        probe = subprocess.CompletedProcess(GATE, 1, report_module_outcomes(run.module_outcomes()), "")
        self.assertIsNone(merge_checkpoint.main_red(GATE, probe, modules))
        legacy = subprocess.CompletedProcess(GATE, 1, f"--- {failed.name} exit=1 ---\nfirst failure\n", "")
        self.assertIsNone(merge_checkpoint.main_red(GATE, legacy, modules))

        retry = GateJobResult("lib", "test_first.py", 1, 2, "second failure")
        run = GateRun((retry, stopped), 10, 0, executions=(failed, retry, stopped), time_limit_report="time limit")
        probe = subprocess.CompletedProcess(GATE, 1, report_module_outcomes(run.module_outcomes()), "")
        self.assertEqual(merge_checkpoint.main_red(GATE, probe, modules), merge_checkpoint.MainRed(frozenset({failed.name})))

    def test_main_probe_does_not_classify_stopped_or_unstarted_modules_as_red(self) -> None:
        stopped = frozenset({"lib/test_memory.py", "lib/test_waiting.py"})
        output = ("--- lib/test_memory.py exit=1 ---\nkilled: peak memory exceeds the limit\n"
                  "--- lib/test_waiting.py exit=124 ---\ndid not start before the time limit\n"
                  "Module outcome: lib/test_memory.py stopped\n"
                  "Module outcome: lib/test_waiting.py did-not-run\n")
        probe = subprocess.CompletedProcess(GATE, 1, output, "")
        self.assertIsNone(merge_checkpoint.main_red(GATE, probe, stopped))
        self.assertEqual(checkpoint_gate.red_names(GATE, output), frozenset())

    def test_gate_names_leave_out_modules_green_on_rerun_alone(self) -> None:
        output = ("--- accounts/test_accounts.py exit=1 ---\n--- direct/test_claim.py exit=1 ---\n"
                  + "accounts: RED 391.25s\n--- accounts/test_accounts.py first run exit=1 ---\n"
                  + "--- accounts/test_accounts.py rerun alone exit=1 ---\n"
                  + "--- direct/test_claim.py passed on rerun alone; first run exit=1 ---\n")
        self.assertEqual(checkpoint_gate.red_names(GATE, output), frozenset({"accounts/test_accounts.py"}))

    def test_each_command_kind_reads_only_its_own_names(self) -> None:
        output = "        FAIL [   1.000s] (1/2) fixture::tests unit_red\n--- lib/test_first.py exit=1 ---\n"
        self.assertEqual(checkpoint_gate.red_names(["verify.sh", "test", "alpha"], output), frozenset({"unit_red"}))
        self.assertEqual(checkpoint_gate.red_names(GATE, output), frozenset({"lib/test_first.py"}))

    def test_a_gate_command_narrows_with_module_options(self) -> None:
        self.assertEqual(checkpoint_gate.only_tests(GATE, frozenset({"lib/test_b.py", "hooks/test_a.py"})),
                         [*GATE, "--module", "hooks/test_a.py", "--module", "lib/test_b.py"])


@final
class BaseRedTests(MergeCheckpointFixture):
    def red_files(self, rows: dict[str, str]) -> None:
        """Make each named test fail while its file is in the tested tree."""
        _ = (self.state / "tree-fail-rows").write_text(json.dumps(rows), encoding="utf-8")
        self.production_doc(merge_tests_line=MERGE_TEST)

    def merge_log(self, sha: str) -> str:
        return (self.root / "scratch" / f"merge_{sha[:7]}_test.log").read_text(encoding="utf-8")

    def test_a_red_already_on_main_goes_to_the_merge_director_and_holds_the_unit(self) -> None:
        self.red_files({"src/main-red.txt": "main_red"})
        _ = self.push_main_change("src/main-red.txt", "red on main\n")
        sha = self.checkpoint()
        result = self.run_checkpoint(sha)
        output = result.process.stdout
        self.assertEqual(result.process.returncode, 1, output + result.process.stderr)
        self.assertEqual(output.count("merge director: merge test 1 (main_red) red on base "), 1, output)
        self.assertIn("red: held", output)
        self.assertIn("send alpha: your checkpoint adds no red", output)
        self.assertNotIn("send alpha: repair", output)
        self.assertEqual(self.git("rev-parse", "HEAD"), result.before)
        self.assertEqual(self.git("rev-parse", "production", cwd=self.origin), result.before)
        self.assertEqual(self.events("verify.sh"),
                         [["test", "cargo-tile"], ["test", "cargo-tile"], ["test", "cargo-tile", "--filter", "main_red"]])
        self.assertIn("merge_test_1_BASE_EXIT=1", self.merge_log(sha))

    def test_the_base_rerun_keeps_the_candidates_main_after_origin_moves(self) -> None:
        red_path = "src/main-red.txt"
        self.red_files({red_path: "main_red"})
        candidate_main = self.push_main_change(red_path, "red on main\n")
        writer = self.root / "main-fix-writer"
        _ = self.git("rm", red_path, cwd=writer)
        _ = self.git("commit", "-m", "Fix the red on main", cwd=writer)
        fixed_main = self.git("rev-parse", "HEAD", cwd=writer)
        sha = self.checkpoint()
        undo = merge_checkpoint.undo_unpushed_merge

        def move_main_then_undo(production: ProductionDocument, merge_head: str, before_merge_tip: str) -> None:
            self.assertEqual(self.git("rev-parse", f"{merge_head}^2"), candidate_main)
            _ = self.git("push", "origin", "main", cwd=writer)
            _ = self.git("fetch", "origin", "main")
            self.assertEqual(self.git("rev-parse", "refs/remotes/origin/main"), fixed_main)
            undo(production, merge_head, before_merge_tip)

        with patch.object(merge_checkpoint, "undo_unpushed_merge", side_effect=move_main_then_undo):
            result = self.run_checkpoint(sha)
        output = result.process.stdout
        self.assertEqual(result.process.returncode, 1, output + result.process.stderr)
        self.assertIn("merge director: merge test 1 (main_red) red on base ", output)
        self.assertIn("red: held", output)
        self.assertNotIn("send alpha: repair", output)
        self.assertIn("merge_test_1_BASE_EXIT=1", self.merge_log(sha))
        self.assertEqual(self.git("rev-parse", "HEAD"), result.before)
        self.assertEqual(self.git("rev-parse", "production", cwd=self.origin), result.before)

    def test_a_mixed_red_sends_the_unit_only_its_own_names(self) -> None:
        self.red_files({"src/main-red.txt": "main_red", "src/unit-red.txt": "unit_red"})
        _ = self.push_main_change("src/main-red.txt", "red on main\n")
        sha = self.checkpoint("src/unit-red.txt", "red in the unit\n")
        result = self.run_checkpoint(sha)
        output = result.process.stdout
        self.assertEqual(result.process.returncode, 1, output + result.process.stderr)
        self.assertIn("merge director: merge test 1 (main_red) red on base ", output)
        self.assertIn("red: failed", output)
        self.assertIn("send alpha: repair merge test 1 (unit_red) and send a new checkpoint", output)
        self.assertEqual(self.git("rev-parse", "HEAD"), result.before)
        self.assertEqual(self.events("verify.sh")[-1],
                         ["test", "cargo-tile", "--filter", "main_red", "--filter", "unit_red"])

    def test_the_units_own_red_reaches_only_the_unit(self) -> None:
        self.red_files({"src/unit-red.txt": "unit_red"})
        sha = self.checkpoint("src/unit-red.txt", "red in the unit\n")
        result = self.run_checkpoint(sha)
        output = result.process.stdout
        self.assertEqual(result.process.returncode, 1, output + result.process.stderr)
        self.assertNotIn("merge director:", output)
        self.assertIn("send alpha: repair merge test 1 (unit_red) and send a new checkpoint", output)
        self.assertIn("merge_test_1_BASE_EXIT=0", self.merge_log(sha))


@final
class MacBaseRedTests(MergeCheckpointFixture):
    def set_gate_tests(self, *gates: str) -> None:
        self.executable(self.bin / "gate.py", "#!/bin/sh\nexit 0\n")
        self.production_doc(merge_tests_line="- **Merge tests:** " + ", ".join(f"`{cmd}`" for cmd in gates))

    def test_mac_only_base_red_holds_when_a_candidate_module_did_not_run(self) -> None:
        self.set_gate_tests("gate.py")
        sha = self.checkpoint()
        red = "Mac Linux guest gate failed\n--- build_targets/test_mac_linux.py exit=1 ---\n"
        skipped = red + "Red module: build_targets/test_mac_linux.py\n1 modules did not run\n"
        results = [subprocess.CompletedProcess(["gate.py"], 1, "", errors)
                   for errors in (skipped, skipped, red)]
        with (patch.object(checkpoint_gate, "run_test_command", side_effect=results),
              patch.object(new_item, "file_bug", return_value="Bug 123") as file_bug):
            result = self.run_checkpoint(sha)
        self.assertEqual(result.process.returncode, 1, result.process.stdout + result.process.stderr)
        self.assertIn("red: held", result.process.stdout)
        self.assertEqual(self.git("rev-parse", "production", cwd=self.origin), result.before)
        file_bug.assert_not_called()

    def test_mac_only_base_red_pushes_and_promotes_the_tested_tip(self) -> None:
        self.promotions = str(self.promote)
        self.set_gate_tests("gate.py")
        _ = self.push_main_change("src/main-red.txt", "red on main\n")
        sha = self.checkpoint()
        modules = ("build_targets/test_mac_linux.py", "copies/test_remote_copies.py")
        tips: list[str] = []
        filings: list[tuple[staff.StaffId, str, str]] = []

        def run(command: list[str], _folder: Path, *, merge_head: str,
                raise_start_errors: bool = False) -> subprocess.CompletedProcess[str]:
            tips.append(merge_head)
            if raise_start_errors:
                self.assertEqual(command, ["gate.py", "--module", modules[0], "--module", modules[1]])
            errors = "Mac Linux guest gate failed\n" + "".join(f"--- {module} exit=1 ---\n" for module in modules)
            return subprocess.CompletedProcess(command, 1, "", errors)

        def file(owner: staff.StaffId, words: str, *, request_key: str) -> str:
            member = staff.snapshot().by_id(owner)
            self.assertIsNotNone(member)
            assert member is not None
            self.assertEqual((member.kind, member.name), ("showrunner", "example"))
            filings.append((owner, words, request_key))
            return "Bug 123" if request_key.endswith(modules[0]) else "Bug 124"

        with (patch.object(checkpoint_gate, "run_test_command", side_effect=run),
              patch.object(new_item, "file_bug", side_effect=file)):
            result = self.run_checkpoint(sha)
        output = result.process.stdout
        self.assertEqual(result.process.returncode, 0, output + result.process.stderr)
        self.assertEqual(len(tips), 3)
        self.assertEqual(tips[:2], [tips[0], tips[0]])
        self.assertNotEqual(tips[0], tips[2])
        self.assertEqual(self.git("rev-parse", "production", cwd=self.origin), tips[0])
        self.assertEqual(self.git("rev-parse", "HEAD", cwd=self.promote), tips[0])
        self.assertEqual(len(filings), len(modules))
        for number, module, (owner, words, request_key) in zip((123, 124), modules, filings, strict=True):
            self.assertIn(f":{owner}:{sha}:{module}", request_key)
            self.assertIn(module, words)
            self.assertIn(f"Base commit {tips[2]}.", words)
            self.assertIn(f"Test log {self.root / 'scratch' / f'merge_{sha[:7]}_test.log'}.", words)
            self.assertIn("Mac-only base red; the merge went on (item 2429)", words)
            self.assertEqual(output.count(f"Bug {number} for {module}"), 1)

    def test_mixed_mac_and_non_mac_base_red_holds(self) -> None:
        self.set_gate_tests("gate.py --show-mac", "gate.py --show-local")
        sha = self.checkpoint()

        def run(command: list[str], _folder: Path, **_kwargs: object) -> subprocess.CompletedProcess[str]:
            if "--show-mac" in command:
                return subprocess.CompletedProcess(command, 1, "",
                    "Mac Linux guest gate failed\n--- build_targets/test_mac_linux.py exit=1 ---\n")
            return subprocess.CompletedProcess(command, 1, "--- lib/test_local.py exit=1 ---\n", "")

        with (patch.object(checkpoint_gate, "run_test_command", side_effect=run),
              patch.object(new_item, "file_bug") as file_bug):
            result = self.run_checkpoint(sha)
        output = result.process.stdout
        self.assertEqual(result.process.returncode, 1, output + result.process.stderr)
        self.assertIn("red: held", output)
        self.assertIn("lib/test_local.py", output)
        self.assertEqual(self.git("rev-parse", "production", cwd=self.origin), result.before)
        file_bug.assert_not_called()

    def test_mac_unit_red_holds(self) -> None:
        self.set_gate_tests("gate.py")
        sha = self.checkpoint()
        mac_errors = ("Mac Linux guest gate failed\n--- copies/test_remote_copies.py exit=1 ---\n"
                      + "--- lib/test_unit.py exit=1 ---\n")
        base_errors = "Mac Linux guest gate failed\n--- copies/test_remote_copies.py exit=1 ---\n"
        results = [subprocess.CompletedProcess(["gate.py"], 1, "", errors)
                   for errors in (mac_errors, mac_errors, base_errors)]

        with (patch.object(checkpoint_gate, "run_test_command", side_effect=results),
              patch.object(new_item, "file_bug") as file_bug):
            result = self.run_checkpoint(sha)
        output = result.process.stdout
        self.assertEqual(result.process.returncode, 1, output + result.process.stderr)
        self.assertIn("red: failed", output)
        self.assertIn("send alpha: repair merge test 1 (lib/test_unit.py)", output)
        self.assertEqual(self.git("rev-parse", "production", cwd=self.origin), result.before)
        file_bug.assert_not_called()

    def test_mac_gate_that_takes_no_run_never_pushes(self) -> None:
        self.set_gate_tests("gate.py")
        sha = self.checkpoint()
        refused = subprocess.CompletedProcess(["gate.py"], GATE_PRELAUNCH_REFUSED_STATUS, "",
                                              "Mac Linux guest took no run\n")
        with (patch.object(checkpoint_gate, "run_test_command", return_value=refused),
              patch.object(new_item, "file_bug") as file_bug):
            result = self.run_checkpoint(sha)
        output = result.process.stdout
        self.assertEqual(result.process.returncode, 1, output + result.process.stderr)
        self.assertIn("test: blocked", output)
        self.assertEqual(self.git("rev-parse", "production", cwd=self.origin), result.before)
        file_bug.assert_not_called()


if __name__ == "__main__":
    _ = unittest.main()
