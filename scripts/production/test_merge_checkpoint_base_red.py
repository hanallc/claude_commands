"""Check how checkpoint merges handle reds that also occur on the base."""
from __future__ import annotations

import io
import json
import os
import subprocess
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from typing import final, override
from unittest.mock import patch

from scripts.lib.build_steps import GATE_PRELAUNCH_REFUSED_STATUS
from scripts.lint.memory_test_support import write_config_fixture
from scripts.production import checkpoint_gate, land_queue, land_runs, merge_bisect, merge_checkpoint, merge_group_record, showrunners, staff, the_list
from scripts.production import test_merge_checkpoint_batch as group_tests
from scripts.production.gate_routes import GateJobResult, GateRun, report_module_outcomes
from scripts.production.investigation import ListDestination
from scripts.production.merge_checkpoint_test_support import MergeCheckpointFixture, configure_test_environment
from scripts.production.production_doc import ProductionDocument
from scripts.production.staff_test_support import fixture_member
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
        no_red = frozenset[str]()
        for first, retry, expected in (
            ("first assertion", "second assertion", modules),
            ("killed: peak memory exceeds the limit", "second assertion", no_red),
            ("first assertion", "killed: still running after 600 s, the module time limit", no_red),
            ("first assertion", "test_first.py: a test read live memory /fixture", no_red),
        ):
            with self.subTest(first=first, retry=retry):
                output = (f"Mac Linux guest gate failed\n--- {module} first run exit=1 ---\n{first}\n"
                          f"--- {module} exit=1 ---\n{retry}\n")
                self.assertEqual(checkpoint_gate.confirmed_gate_red(output), expected)

    def test_main_probe_requires_a_second_ordinary_failure(self) -> None:
        failed = GateJobResult("lib", "test_first.py", 1, 1, "first failure")
        stopped = GateJobResult("lib", "test_busy.py", 124, 10, "time limit", killed_for="time limit")
        run = GateRun((failed, stopped), 10, 0, executions=(failed, stopped), time_limit_report="time limit")
        self.assertEqual(run.module_outcomes()[failed.name], "unconfirmed")
        self.assertEqual(checkpoint_gate.confirmed_gate_red(report_module_outcomes(run.module_outcomes())), frozenset())
        legacy = f"--- {failed.name} exit=1 ---\nfirst failure\n"
        self.assertEqual(checkpoint_gate.confirmed_gate_red(legacy), frozenset())

        retry = GateJobResult("lib", "test_first.py", 1, 2, "second failure")
        run = GateRun((retry, stopped), 10, 0, executions=(failed, retry, stopped), time_limit_report="time limit")
        self.assertEqual(checkpoint_gate.confirmed_gate_red(report_module_outcomes(run.module_outcomes())),
                         frozenset({failed.name}))

    def test_main_probe_does_not_classify_stopped_or_unstarted_modules_as_red(self) -> None:
        output = ("--- lib/test_memory.py exit=1 ---\nkilled: peak memory exceeds the limit\n"
                  "--- lib/test_waiting.py exit=124 ---\ndid not start before the time limit\n"
                  "Module outcome: lib/test_memory.py stopped\n"
                  "Module outcome: lib/test_waiting.py did-not-run\n")
        self.assertEqual(checkpoint_gate.confirmed_gate_red(output), frozenset())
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
class BlockingItemTests(MergeCheckpointFixture):
    @override
    def setUp(self) -> None:
        super().setUp()
        self.enterContext(patch.dict(os.environ, {
            "GATE_STATE_DIR": str(self.state),
            "HOME": str(self.root / "list-home"),
            "REVIEW_LINKS_ROOT": str(self.root / "links"),
            "UNIT_HISTORY_DIR": str(self.root / "history"),
        }))
        keeper = fixture_member("producer", name="list-keeper")
        _ = write_config_fixture(self.root / "console.conf", f"page.list.owner={keeper.id}\n")

    def _blocking_items(self) -> tuple[the_list.ScannedListRow, ...]:
        return tuple(row for row in the_list.scan_list_records() if the_list.Tag("merge blocking") in row.item.tags)

    def _group(self, commit: str) -> merge_group_record.GroupRecord:
        main = self.git("rev-parse", "main")
        row = land_queue.BatchCommit("alpha", "phase", commit)
        member = merge_group_record.Member(row, f"alpha phase {commit}", "L100", "Change", "producer", commit)
        return merge_group_record.create((member,), merge_group_record.Pinned("production", "example", {}, main, main))

    def test_main_red_files_one_item_and_reuses_it_for_a_second_group(self) -> None:
        module = "lib/test_main.py"
        first_group = self._group("a" * 40)
        second_group = self._group("b" * 40)
        first_log = self.root / "first.log"
        second_log = self.root / "second.log"
        for log in (first_log, second_log):
            _ = log.write_text(f"--- {module} exit=1 ---\n", encoding="utf-8")
        cause = merge_checkpoint.BlockingCause.MAIN_RED
        first = merge_checkpoint.file_blocking(module, first_log, first_group.group_id, cause)
        row, = self._blocking_items()
        self.assertEqual(first, land_queue.FiledBlockingItem(row.destination))
        self.assertEqual(row.item.title, f"Main fails {module}")
        self.assertIs(row.item.item_type, the_list.ItemType.BUG)
        self.assertIn(the_list.Tag("merge blocking"), row.item.tags)
        self.assertEqual(row.item.owner, showrunners.owner_for("example").id)

        second = merge_checkpoint.file_blocking(module, second_log, second_group.group_id, cause)
        updated, = self._blocking_items()
        self.assertEqual(second, first)
        self.assertEqual(updated.destination, first.destination)
        self.assertIn(str(first_log), updated.item.evidence)
        self.assertIn(str(second_log), updated.item.evidence)

    def test_main_red_filing_retry_keeps_the_main_red_title(self) -> None:
        module = "lib/test_main.py"
        commit = "a" * 40
        group = self._group(commit)
        log = self.root / "main.log"
        _ = log.write_text(f"--- {module} exit=1 ---\n", encoding="utf-8")
        label = "builds main-red"
        land_queue.add(label, batch="", commits=[commit], first=False, before=None)
        land_queue.approve(label, commit, by="producer")
        with redirect_stdout(io.StringIO()):
            land_queue.hold_filing_failure([label], module, "merge", cause=land_queue.BlockingCause.MAIN_RED,
                                          group_id=group.group_id, log=log)

        self.assertEqual(land_queue.take_next(retry_filing=merge_checkpoint.file_blocking), "")
        row, = self._blocking_items()
        self.assertEqual(row.item.title, f"Main fails {module}")

    def test_filing_retries_for_two_groups_add_both_logs_to_one_item(self) -> None:
        module = "lib/test_shared.py"
        cause = land_queue.BlockingCause.INTERMITTENT
        evidence: list[str] = []
        for name, commit in (("first", "a" * 40), ("second", "b" * 40)):
            group = self._group(commit)
            log = self.root / f"{name}.log"
            _ = log.write_text(f"--- {module} exit=1 ---\n", encoding="utf-8")
            label = f"builds {name}"
            land_queue.add(label, batch="", commits=[commit], first=False, before=None)
            land_queue.approve(label, commit, by="producer")
            with redirect_stdout(io.StringIO()):
                land_queue.hold_filing_failure([label], module, "merge", cause=cause, group_id=group.group_id, log=log)
            evidence.append(f"Group {group.group_id}. Test log {log}.")

        self.assertEqual(land_queue.take_next(retry_filing=merge_checkpoint.file_blocking), "")
        filed, = self._blocking_items()
        self.assertEqual(filed.item.evidence.splitlines(), evidence)
        rows = land_queue.read_items()
        assert not isinstance(rows, land_queue.NoLine)
        reference = f"{filed.keeper}/{filed.item.id}"
        self.assertEqual([(row["label"], row.get("held_on")) for row in rows],
                         [("builds first", [reference]), ("builds second", [reference])])

    def test_reused_item_keeps_its_former_list_when_the_current_list_has_the_same_number(self) -> None:
        module = "lib/test_main.py"
        group = self._group("a" * 40)
        log = self.root / "main.log"
        _ = log.write_text(f"--- {module} exit=1 ---\n", encoding="utf-8")
        cause = merge_checkpoint.BlockingCause.MAIN_RED
        first = merge_checkpoint.file_blocking(module, log, group.group_id, cause)
        current = first.destination.keeper
        former = staff.StaffId("former-keeper")
        number = first.destination.number
        item_id = f"L{number}"
        current_file = the_list.folder(current) / f"{item_id}.md"
        open_item = current_file.read_bytes()
        _ = the_list.close(current, item_id, "The test passes.", source="test")
        former_folder = the_list.folder(former)
        former_folder.mkdir(parents=True)
        _ = (former_folder / current_file.name).write_bytes(open_item)

        later_log = self.root / "later.log"
        _ = later_log.write_text(f"--- {module} exit=1 ---\n", encoding="utf-8")
        reused = merge_checkpoint.file_blocking(module, later_log, group.group_id, cause)
        self.assertEqual(reused, land_queue.FiledBlockingItem(ListDestination(former, number)))
        self.assertIn(str(later_log), the_list.load(former, item_id).evidence)
        self.assertNotIn(str(later_log), the_list.load(current, item_id).evidence)

    def test_an_unexplained_failure_files_an_intermittent_item(self) -> None:
        module = "lib/test_unexplained.py"
        commit = "a" * 40
        group = self._group(commit)
        main = group.pinned.main_commit
        command = merge_bisect.CommandId(".", tuple(GATE))
        entry = merge_bisect.LedgerEntry(f"{group.group_id}/s1", merge_bisect.Purpose.SUBSET, (commit,),
                                       main, main, commit, "c" * 40, command, 1,
                                       merge_bisect.Failed(frozenset({module})))
        event = merge_bisect.EventResult(entry, module, merge_bisect.EventState.UNEXPLAINED)
        log = self.root / "group.log"
        _ = log.write_text(f"--- {module} exit=1 ---\n", encoding="utf-8")
        filed = merge_checkpoint.file_blocking(event.name, log, group.group_id, merge_checkpoint.BlockingCause.INTERMITTENT)
        row, = self._blocking_items()
        self.assertEqual(row.destination, filed.destination)
        self.assertEqual(row.item.title, f"Test {module} fails intermittently")
        self.assertIn(str(log), row.item.evidence)

    def test_only_measured_load_labels_a_retry_as_under_load(self) -> None:
        group = self._group("a" * 40)
        for name, peak, failure in (("idle", "0.31", "intermittently"), ("busy", "12.90", "under load")):
            with self.subTest(name=name):
                module = f"lib/test_{name}.py"
                log = self.root / f"{name}.log"
                _ = log.write_text("Runner: 1 modules, whole machine, 8 CPUs\n"
                                   + f"--- {module} exit=1 ---\n--- end module failure ---\n"
                                   + f"--- {module} passed on rerun alone; first run exit=1 ---\n"
                                   + "Gate tests: 1.00s; at most 8 modules at once; peak memory: 0.100 GiB\n"
                                   + f"One-minute load: start=0.10 max={peak} end=0.20\nmerge_test_1_EXIT=0\n",
                                   encoding="utf-8")
                filed = merge_checkpoint.file_blocking(module, log, group.group_id, merge_checkpoint.BlockingCause.INTERMITTENT)
                row = next(row for row in self._blocking_items() if row.destination == filed.destination)
                self.assertEqual(row.item.title, f"Test {module} fails {failure}")

    def test_a_test_added_by_a_pending_row_uses_that_rows_unit(self) -> None:
        module = "lib/test_added.py"
        path = f"scripts/{module}"
        commit = self.checkpoint(path, "# New test.\n", push=False)
        group = self._group(commit)
        gate_checkout = self.root / "private-gate"
        base = group.pinned.start_tip
        _ = self.git("worktree", "add", "--detach", str(gate_checkout), base)
        log = self.root / "group.log"
        run = merge_bisect.Run(merge_bisect.Purpose.SUBSET, base, (commit,))
        command_result = subprocess.CompletedProcess(GATE, 0, f"--- {module} passed on rerun alone; first run exit=1 ---\n", "")
        with patch.object(checkpoint_gate, "run_test_command", return_value=command_result):
            result = merge_checkpoint.run_tree(run, frozenset({path}), gate_checkout, merge_tests=(tuple(GATE),), log=log)
        assert isinstance(result, merge_bisect.GateResult)
        self.assertIn(module, {name for _, name in result.retried}, log.read_text(encoding="utf-8"))
        filed = merge_checkpoint.file_blocking(module, log, group.group_id, merge_checkpoint.BlockingCause.INTERMITTENT)
        row, = self._blocking_items()
        showrunner = showrunners.owner_for("example")
        unit, = (unit for unit in staff.snapshot().find(kind="unit", parent=showrunner.id) if unit.name == "alpha")
        self.assertEqual((row.destination, row.item.owner, row.item.unit), (filed.destination, unit.id, unit.name))

    def test_an_earlier_failure_in_a_shared_log_uses_its_tested_tip(self) -> None:
        module = "lib/test_earlier.py"
        path = f"scripts/{module}"
        commit = self.checkpoint(path, "# New test.\n", push=False)
        group = self._group(commit)
        base = group.pinned.start_tip
        gate_checkout = self.root / "private-gate"
        _ = self.git("worktree", "add", "--detach", str(gate_checkout), base)
        log = self.root / "group.log"
        subset = merge_bisect.Run(merge_bisect.Purpose.SUBSET, base, (commit,))
        main = merge_bisect.Run(merge_bisect.Purpose.MAIN, base, ())
        red = subprocess.CompletedProcess(GATE, 1, f"--- {module} exit=1 ---\n", "")
        green = subprocess.CompletedProcess(GATE, 0, "", "")
        with patch.object(checkpoint_gate, "run_test_command", side_effect=(red, green)):
            failed = merge_checkpoint.run_tree(subset, frozenset({path}), gate_checkout, merge_tests=(tuple(GATE),), log=log)
            later = merge_checkpoint.run_tree(main, frozenset({path}), gate_checkout, merge_tests=(tuple(GATE),), log=log)
        assert isinstance(failed, merge_bisect.GateResult) and isinstance(later, merge_bisect.GateResult)
        self.assertIn(merge_bisect.Failed(frozenset({module})), failed.results.values())
        self.assertTrue(later.green)
        self.assertNotEqual(failed.commit, later.commit)

        filed = merge_checkpoint.file_blocking(module, log, group.group_id, merge_checkpoint.BlockingCause.INTERMITTENT)
        item = the_list.load(filed.destination.keeper, f"L{filed.destination.number}")
        showrunner = showrunners.owner_for("example")
        unit, = (unit for unit in staff.snapshot().find(kind="unit", parent=showrunner.id) if unit.name == "alpha")
        self.assertEqual((item.owner, item.unit), (unit.id, unit.name))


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


@final
class GroupBaseRedTests(group_tests.GroupBatchFixture):
    def test_mixed_submission_cannot_bypass_an_open_main_red_hold(self) -> None:
        alpha = self.row("alpha", 1)
        beta = self.row("beta", 2)
        delta = self.row("delta", 3)
        self.queue_rows(alpha, beta, delta, approved_by=None)
        with patch.dict(os.environ, {"GATE_STATE_DIR": self.env["GATE_STATE_DIR"]}):
            land_queue.approve("alpha 2", alpha.commit, by="producer")
            land_queue.approve("beta 2", beta.commit, by="producer")
        with self.gate(lambda _: self.red(group_tests.GROUP_MAIN)):
            _ = self.batch(alpha, beta)
        previous = self.group()
        assert previous.hold is not None
        self.assertIs(previous.hold.reason, merge_group_record.HoldReason.MAIN_RED)
        calls = len(self.gates)

        with patch.dict(os.environ, {"GATE_STATE_DIR": self.env["GATE_STATE_DIR"]}):
            land_queue.approve("delta 2", delta.commit, by="producer")
        with self.gate(lambda _: self.red()):
            result = self.batch(beta, delta)

        self.assertNotEqual(result.returncode, 0, self.last_batch_output)
        self.assertEqual(len(self.gates), calls)
        self.assertEqual(self.origin_tip("production"), self.start)
        self.assertEqual(self.entries(), set())
        group = self.group()
        self.assertEqual((group.group_id, group.hold), (previous.group_id, previous.hold))
        self.outcomes(alpha=merge_bisect.Outcome.PENDING, beta=merge_bisect.Outcome.PENDING)

    def test_subset_cannot_bypass_an_open_main_red_hold(self) -> None:
        alpha = self.row("alpha", 1)
        beta = self.row("beta", 2)
        self.queue_rows(alpha, beta)
        with self.gate(lambda _: self.red(group_tests.GROUP_MAIN)):
            _ = self.batch(alpha, beta)
        previous = self.group()
        assert previous.hold is not None
        self.assertIs(previous.hold.reason, merge_group_record.HoldReason.MAIN_RED)
        calls = len(self.gates)

        with self.gate(lambda _: self.red()):
            result = self.batch(beta)

        self.assertNotEqual(result.returncode, 0, self.last_batch_output)
        self.assertEqual(len(self.gates), calls)
        self.assertEqual(self.origin_tip("production"), self.start)
        group = self.group()
        self.assertEqual((group.group_id, group.hold), (previous.group_id, previous.hold))
        self.outcomes(alpha=merge_bisect.Outcome.PENDING, beta=merge_bisect.Outcome.PENDING)

    def test_main_gate_runs_before_the_first_part(self) -> None:
        alpha = self.row("alpha", 1)
        beta = self.row("beta", 2)
        with self.gate(lambda call: self.red(group_tests.GROUP_X) if "beta" in call.present else self.red()):
            _ = self.batch(alpha, beta)
        initial, main, first, *_ = self.gates
        self.assertEqual(initial.present, frozenset({"alpha", "beta"}))
        self.assertEqual((main.commit, main.present), (self.start, frozenset()))
        self.assertEqual(first.present, frozenset({"alpha"}))
        self.assertIs(self.group().evidence[1].purpose, merge_bisect.Purpose.MAIN)
        self.outcomes(alpha=merge_bisect.Outcome.MERGED, beta=merge_bisect.Outcome.SENT_BACK)

    def test_main_red_files_before_any_part_and_holds_each_row(self) -> None:
        alpha = self.row("alpha", 1)
        beta = self.row("beta", 2)
        self.queue_rows(alpha, beta)
        with self.gate(lambda _: self.red(group_tests.GROUP_MAIN)):
            result = self.batch(alpha, beta)
        self.assertNotEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(self.gates[0].present, frozenset({"alpha", "beta"}))
        self.assertGreaterEqual(len(self.gates), 2)
        self.assertTrue(all(not call.present for call in self.gates[1:]))
        self.assertEqual(self.origin_tip(), self.start)
        self.assertEqual(self.entries(), set())
        group = self.group()
        self.assertEqual(group.returns, ())
        assert group.hold is not None
        self.assertIs(group.hold.reason, merge_group_record.HoldReason.MAIN_RED)
        blocker, = self.blocking_items()
        self.assertEqual(blocker.item.title, f"Main fails {group_tests.GROUP_MAIN}")
        self.assertIn(group.group_id, blocker.item.evidence)
        with patch.dict(os.environ, {"GATE_STATE_DIR": self.env["GATE_STATE_DIR"]}):
            rows = land_queue.read_items()
            results = land_runs.last_results()
        assert not isinstance(rows, land_queue.NoLine)
        self.assertEqual(len(rows), 2)
        for row in rows:
            self.assertEqual(row.get("held_on"), list(group.hold.items))
        self.assertEqual({results[commit]["state"] for commit in (alpha.commit, beta.commit)}, {"held"})
        self.outcomes(alpha=merge_bisect.Outcome.PENDING, beta=merge_bisect.Outcome.PENDING)

    def test_main_package_failure_uses_group_scope_and_returns_no_row(self) -> None:
        main = self.push_main_change("crates/q/Cargo.toml", '[package]\nname = "q"\nversion = "0.1.0"\n')
        alpha = self.row("alpha", 1, path="crates/q/src/lib.rs", content="pub fn changed() {}\n")
        beta = self.row("beta", 2)
        self.production_doc(merge_tests_line="- **Merge tests:** `checkpoint-test`", change_review=self.review)

        def gate(call: group_tests.GroupGateCall) -> tuple[int, str]:
            if call.command == ("checkpoint-test",):
                return self.red()
            self.assertEqual(call.command[-2:], ("test", "q"))
            return 1, "        FAIL [   1.000s] (1/2) q::tests fails_on_main\n"

        with self.gate(gate):
            result = self.batch(alpha, beta)
        self.assertNotEqual(result.returncode, 0, result.stdout + result.stderr)
        package_calls = [call for call in self.gates if call.command[-2:] == ("test", "q")]
        self.assertGreaterEqual(len(package_calls), 2, self.last_batch_output)
        self.assertEqual(package_calls[0].present, frozenset({"alpha", "beta"}))
        self.assertTrue(all(not call.present and call.commit == main for call in package_calls[1:]))
        group = self.group()
        self.assertIn(alpha.path, group.scope)
        self.assertEqual(group.returns, ())
        blocker, = self.blocking_items()
        self.assertTrue(blocker.item.title.startswith("Main fails "))
        self.assertIn("fails_on_main", blocker.item.title)
        self.outcomes(alpha=merge_bisect.Outcome.PENDING, beta=merge_bisect.Outcome.PENDING)


if __name__ == "__main__":
    _ = unittest.main()
