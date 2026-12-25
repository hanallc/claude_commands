"""Land ordered checkpoint batches against private Git repositories."""
from __future__ import annotations

from collections.abc import Callable, Generator, Mapping, Sequence
from contextlib import AbstractContextManager, contextmanager, nullcontext, redirect_stdout
from dataclasses import replace
from io import StringIO
from pathlib import Path
from typing import IO, cast, final
from unittest.mock import Mock, call, patch
import os
import subprocess
import sys
import threading
import time
import unittest

from scripts.build_queue import first_step, placement
from scripts.lib import code_pin, main_push_lock
from scripts.production import (
    checkpoint_gate, land_queue, land_runs, merge_bisect, merge_checkpoint, merge_group_record, promotion,
    search_checkouts,
)
from scripts.production.checkpoint_run_test_support import (
    GROUP_GATE, GROUP_MAIN, GROUP_X, GROUP_Y, GroupGateCall, GroupRow, MergeGroupBatchFixture,
    setUpModule as setUpModule,
)
from scripts.production.merge_checkpoint_test_support import STUB, invoke_checkpoint
from scripts.production.production_doc import Production


@final
class MergeGroupBatchTests(MergeGroupBatchFixture):
    def test_group_reload_handles_sigterm_sent_before_the_imports(self) -> None:
        result = self.invoke_group_reload_image("""\
import os
import signal
os.kill(os.getpid(), signal.SIGTERM)
assert signal.SIGTERM in signal.sigpending()
from scripts.production import merge_checkpoint
raise SystemExit(merge_checkpoint.main())
""")
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertIn("batch: stopped", result.stdout)

    def test_package_removed_from_the_candidate_drops_its_gate_command(self) -> None:
        self.production_doc(merge_tests_line="- **Merge tests:** `checkpoint-test`", change_review=self.review)
        alpha = self.row("alpha", 1, path="crates/p/Cargo.toml",
                         content='[package]\nname = "p"\nversion = "0.1.0"\n')
        beta = self.row("beta", 2, path="crates/q/Cargo.toml",
                        content='[package]\nname = "q"\nversion = "0.1.0"\n')

        def gate(call: GroupGateCall) -> tuple[int, str]:
            if call.present == frozenset({"alpha"}) and "test" in call.command:
                self.assertEqual(call.command[-2:], ("test", "p"))
            if call.command[-2:] == ("test", "q"):
                return 1, "        FAIL [   1.000s] (1/2) q::tests fails_q\n"
            return self.red()

        with self.gate(gate):
            _ = self.batch(alpha, beta)
        self.assertTrue(any(call.present == frozenset({"alpha"}) for call in self.gates), self.last_batch_output)
        self.assertTrue(any(call.command[-2:] == ("test", "q") for call in self.gates))
        self.outcomes(alpha=merge_bisect.Outcome.MERGED, beta=merge_bisect.Outcome.SENT_BACK)
        self.assert_group_entries(alpha)

    def test_carried_ancestor_and_descendant_each_get_their_own_entry(self) -> None:
        # Plain halving sends delta back first. The rows left then run as one part, so beta carries alpha.
        delta = self.row("delta", 1)
        alpha = self.row("alpha", 2)
        beta = self.row("beta", 3, ancestor=alpha)

        with self.gate(lambda call: self.red(GROUP_X) if "delta" in call.present else self.red()):
            _ = self.batch(delta, alpha, beta)
        group = self.group()
        self.assertEqual([member.row.commit for member in group.members], [delta.commit, alpha.commit, beta.commit])
        self.outcomes(alpha=merge_bisect.Outcome.MERGED, delta=merge_bisect.Outcome.SENT_BACK,
                      beta=merge_bisect.Outcome.MERGED)
        self.assert_group_entries(alpha, beta)
        _, alpha_record, beta_record = group.members
        self.assertEqual(alpha_record.published_tip, beta_record.published_tip)
        self.assertNotEqual(alpha_record.entry_receipts, beta_record.entry_receipts)
        self.assertNotEqual(alpha_record.completion_receipt, beta_record.completion_receipt)

    def test_a_gate_that_passes_on_the_same_tree_files_before_publication(self) -> None:
        alpha = self.row("alpha", 1)

        def verdict(_call: GroupGateCall) -> tuple[int, str]:
            return self.red(GROUP_Y) if len(self.gates) == 1 else self.red()

        publish = merge_checkpoint.publish_checkpoint

        def checked_publish(request: merge_checkpoint.MergeRequest, folder: Path, tip: str, *,
                            before_publish: Callable[[str], None] | None = None,
                            while_validating: Callable[[], AbstractContextManager[None]] = nullcontext) -> str:
            filed, = self.blocking_items()
            self.assertEqual(filed.item.title, f"Test {GROUP_Y} fails intermittently")
            self.assertIn(GROUP_Y, {failure.key.name for failure in self.group().failure_items})
            return publish(request, folder, tip, before_publish=before_publish, while_validating=while_validating)

        with self.gate(verdict), patch.object(merge_checkpoint, "publish_checkpoint", side_effect=checked_publish):
            _ = self.batch(alpha)
        self.assertEqual([call.tree for call in self.gates if "alpha" in call.present],
                         [self.gates[0].tree, self.gates[0].tree])
        self.outcomes(alpha=merge_bisect.Outcome.MERGED)
        self.assert_group_entries(alpha)

    def test_new_main_runs_before_the_previously_green_part_can_publish(self) -> None:
        alpha = self.row("alpha", 1)
        beta = self.row("beta", 2)
        main_path = "src/main-failed.txt"
        self.extra_markers.add(main_path)
        new_main: list[str] = []

        def gate(call: GroupGateCall) -> tuple[int, str]:
            if call.present == frozenset({"alpha"}) and not new_main:
                new_main.append(self.push_main_change(main_path, "Main test fails.\n"))
            if main_path in call.present:
                # The parts on the new main run together with the new main, and fail as main fails.
                return self.red(GROUP_MAIN)
            return self.red(GROUP_X) if "beta" in call.present else self.red()

        self.queue_rows(alpha, beta)
        with self.gate(gate):
            result = self.batch(alpha, beta)
        self.assertNotEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(self.origin_tip(), new_main[0])
        self.assertEqual(self.origin_tip("production"), self.start)
        self.assertEqual(self.entries(), set())
        group = self.group()
        self.assertIsNotNone(group.hold)
        assert group.hold is not None
        self.assertIs(group.hold.reason, merge_group_record.HoldReason.MAIN_RED)
        receipt, = {item.receipt for item in group.failure_items if item.key.name == GROUP_MAIN}
        self.assertIn(receipt, group.hold.items)
        self.outcomes(alpha=merge_bisect.Outcome.PENDING, beta=merge_bisect.Outcome.PENDING)

    def test_validation_format_commit_runs_the_full_gate_before_push(self) -> None:
        alpha = self.row("alpha", 1)
        beta = self.row("beta", 2)
        self.push = "validate_and_push"
        self.production_doc(merge_tests_line=f"- **Merge tests:** `{GROUP_GATE}` and `checkpoint-test`",
                            change_review=self.review)
        self.extra_markers.add("src/formatted.txt")
        self.executable(self.bin / "validate_and_push.sh", STUB + '''
import subprocess

changed = Path("src/formatted.txt")
if not changed.exists():
    changed.write_text("Formatted.\\n")
    subprocess.run(["git", "add", str(changed)], check=True, timeout=TEST_HANG_GUARD_SECS)
    subprocess.run(["git", "commit", "-m", "Format the part"], check=True, timeout=TEST_HANG_GUARD_SECS)
''')

        formatted_calls: list[GroupGateCall] = []

        def gate(call: GroupGateCall) -> tuple[int, str]:
            if "src/formatted.txt" in call.present and not formatted_calls:
                formatted_calls.append(call)
                self.assertEqual(call.main, self.start)
                self.assertEqual(self.origin_tip("production"), self.start)
            return self.red(GROUP_X) if "beta" in call.present and checkpoint_gate.runs_gate(call.command) else self.red()

        with self.gate(gate):
            _ = self.batch(alpha, beta)
        tip = self.origin_tip()
        first_formatted, = formatted_calls
        self.assertEqual(first_formatted.commit, tip)
        commands = [call.command for call in self.gates if call.commit == tip]
        self.assertEqual(len(commands), 2, commands)
        self.assertTrue(any(checkpoint_gate.runs_gate(command) for command in commands))
        self.assertTrue(any(command == ("checkpoint-test",) for command in commands))
        self.assertEqual(self.group().members[0].published_tip, tip)
        self.outcomes(alpha=merge_bisect.Outcome.MERGED, beta=merge_bisect.Outcome.SENT_BACK)

    def test_green_group_reloads_before_filing_its_memory_retry(self) -> None:
        alpha = self.row("alpha", 1)
        self.production_doc(merge_tests_line="- **Merge tests:** `verify.sh test p`", change_review=self.review)
        publish = merge_checkpoint.publish_checkpoint
        steps = Mock()
        steps.attach_mock(self.reload_part, "reload")

        def checked_publish(request: merge_checkpoint.MergeRequest, folder: Path, tip: str, *,
                            before_publish: Callable[[str], None] | None = None,
                            while_validating: Callable[[], AbstractContextManager[None]] = nullcontext) -> str:
            filed, = self.blocking_items()
            receipt, = self.group().failure_items
            self.assertEqual(receipt.key.name, GROUP_Y)
            self.assertIn(GROUP_Y, filed.item.title)
            self.assertEqual(self.origin_tip("production"), self.start)
            return publish(request, folder, tip, before_publish=before_publish, while_validating=while_validating)

        with (self.gate(lambda _: (0, f"killed for memory: {GROUP_Y}; retrying once\n")),
              patch.object(merge_checkpoint, "file_blocking", wraps=merge_checkpoint.file_blocking) as filing,
              patch.object(merge_checkpoint, "publish_checkpoint", side_effect=checked_publish) as publication,
              patch.object(land_queue, "close_group", wraps=land_queue.close_group) as close):
            steps.attach_mock(filing, "file")
            steps.attach_mock(publication, "publish")
            steps.attach_mock(close, "close")
            _ = self.batch(alpha)
        self.assertEqual([step[0] for step in steps.mock_calls], ["reload", "file", "publish", "reload", "close"])
        self.assertEqual(len(self.gates), 1)
        self.outcomes(alpha=merge_bisect.Outcome.MERGED)

    def test_a_group_whose_only_red_passed_alone_merges_whole_and_files_it(self) -> None:
        alpha = self.row("alpha", 1)
        beta = self.row("beta", 2)
        self.queue_rows(alpha, beta)
        load_red = (1, f"--- {GROUP_Y} passed on rerun alone; first run exit=1 ---\nTest failed under load.\n"
                    + "types or suites failed\n")
        with self.gate(lambda _: load_red):
            result = self.batch(alpha, beta)
        self.assertEqual(result.returncode, 0, self.last_batch_output)
        self.assertEqual(len(self.gates), 1)
        self.outcomes(alpha=merge_bisect.Outcome.MERGED, beta=merge_bisect.Outcome.MERGED)
        filed, = self.blocking_items()
        self.assertIn(GROUP_Y, filed.item.title)

    def test_a_group_red_that_fails_again_alone_starts_the_bisect(self) -> None:
        alpha = self.row("alpha", 1)
        beta = self.row("beta", 2)
        self.queue_rows(alpha, beta)

        def verdict(call: GroupGateCall) -> tuple[int, str]:
            if "beta" not in call.present:
                return self.red()
            return (1, f"--- {GROUP_Y} first run exit=1 ---\nTest failed.\n"
                    + f"--- {GROUP_Y} rerun alone exit=1 ---\nTest failed.\ntypes or suites failed\n")

        with self.gate(verdict):
            _ = self.batch(alpha, beta)
        self.assertGreater(len(self.gates), 1)
        self.outcomes(alpha=merge_bisect.Outcome.MERGED, beta=merge_bisect.Outcome.SENT_BACK)

    def test_a_search_run_takes_its_folder_only_after_queue_admission(self) -> None:
        # List 2714 (a): admission comes first, so the numbered search folders never outnumber the admitted runs.
        alpha = self.row("alpha", 1)
        beta = self.row("beta", 2)
        self.production_doc(merge_tests_line="- **Merge tests:** `verify.sh test p`", change_review=self.review)
        self.queue_rows(alpha, beta)
        gate_checkout = self.gate_checkout
        held: list[tuple[str, ...]] = []
        admitted: list[int] = []
        lock = threading.Lock()

        shared: set[str] = set()

        def numbered() -> int:
            return sum(1 for path in gate_checkout.parent.glob(f"{gate_checkout.name}-search*")
                       if path.is_dir() and path.name not in shared)

        class AdmittedStep:
            adopted: bool = False

            def wait(self, leave: Callable[[], bool]) -> None:
                del leave
                with lock:
                    admitted.append(numbered())

            def handoff(self) -> dict[str, str]:
                return {}

        @contextmanager
        def hold(command: Sequence[str], source: Path, environment: Mapping[str, str]) -> Generator[AdmittedStep]:
            # The fixture removes no checkout, so each search of the group has its own shared checkout.
            name = source.relative_to(gate_checkout.parent).parts[0]
            self.assertTrue(name.startswith(f"{gate_checkout.name}-search"), source)
            self.assertEqual(environment, {placement.MERGE_TEST_RUN_ENV: "1"})
            with lock:
                shared.add(name)
                held.append(tuple(command))
            yield AdmittedStep()

        def verdict(call: GroupGateCall) -> tuple[int, str]:
            if "beta" in call.present:
                return (1, "        FAIL [   1.000s] (1/2) fixture::tests beta_red\n")
            return (0, "")

        with self.gate(verdict), patch.object(first_step, "held_verify_step", side_effect=hold):
            _ = self.batch(alpha, beta)
        self.outcomes(alpha=merge_bisect.Outcome.MERGED, beta=merge_bisect.Outcome.SENT_BACK)
        self.assertTrue(held)
        self.assertTrue(all(command[:2] == ("verify.sh", "test") for command in held), held)
        # The folders that existed at each admission came from earlier admissions only.
        self.assertTrue(all(count <= index for index, count in enumerate(sorted(admitted))), admitted)

    def search_with_recorded_ends(self) -> list[tuple[bool, list[str]]]:
        """Run a search with no removal. Record the wait and the search checkouts at each end call."""
        alpha = self.row("alpha", 1)
        beta = self.row("beta", 2)
        gate = self.gate_checkout
        ends: list[tuple[bool, list[str]]] = []

        def end(_batch: object, _group: object, *, wait: bool) -> None:
            ends.append((wait, sorted(path.name.removeprefix(gate.name) for path in
                                      gate.parent.glob(f"{gate.name}-search*") if path.is_dir())))

        with (self.gate(lambda call: self.red(GROUP_X) if "beta" in call.present else self.red()),
              patch.object(merge_checkpoint, "_end_search_checkouts", side_effect=end)):
            _ = self.batch(alpha, beta)
        return ends

    def test_a_search_never_uses_a_folder_that_exists(self) -> None:
        gate = self.gate_checkout
        old, link = (gate.with_name(f"{gate.name}-search{slot}") for slot in (0, 2))
        old.mkdir(parents=True)
        _ = (old / "keep").write_text("old work")
        link.symlink_to("no-such-folder")
        ends = self.search_with_recorded_ends()
        self.outcomes(alpha=merge_bisect.Outcome.MERGED, beta=merge_bisect.Outcome.SENT_BACK)
        # Each search ends the rest of a killed search with no wait. Its own end can wait for a worktree move.
        self.assertEqual([wait for wait, _ in ends], [False, True] * (len(ends) // 2))
        self.assertEqual(ends[0][1], ["-search0"])
        self.assertLessEqual({"-search1", "-search3"}, set(ends[-1][1]))
        self.assertEqual([path.name for path in old.iterdir()], ["keep"])
        self.assertEqual(link.readlink(), Path("no-such-folder"))

    def test_a_search_that_stops_with_a_fault_ends_its_checkouts_with_no_wait(self) -> None:
        stop = checkpoint_gate.Stop("batch", "failed", "The fixture stops the search.", "Repair the fixture.")
        with patch.object(merge_checkpoint, "_record_search_result", side_effect=stop):
            ends = self.search_with_recorded_ends()
        self.assertEqual([wait for wait, _ in ends], [False, False], self.last_batch_output)
        self.assertIn("-search0", ends[-1][1])
        self.assertIn("The fixture stops the search.", self.last_batch_output)

    def test_a_fault_in_the_cleanup_does_not_change_the_result_of_the_group(self) -> None:
        alpha = self.row("alpha", 1)
        beta = self.row("beta", 2)
        end = merge_checkpoint._end_search_checkouts  # pyright: ignore[reportPrivateUsage]

        def end_with_fault(batch: merge_checkpoint._GroupBatch,  # pyright: ignore[reportPrivateUsage]
                           group: merge_group_record.GroupRecord, *, wait: bool) -> None:
            # The gate root of the fixture turns the cleanup off. No other thread runs at an end call.
            with (patch.dict(os.environ),
                  patch.object(merge_checkpoint, "_search_parent", return_value=self.gate_checkout.parent),
                  patch.object(search_checkouts, "end_group_checkouts", side_effect=RuntimeError("The cleanup\nfails."))):
                del os.environ["MERGE_CHECKPOINT_GATE_ROOT"]
                end(batch, group, wait=wait)

        with (self.gate(lambda call: self.red(GROUP_X) if "beta" in call.present else self.red()),
              patch.object(merge_checkpoint, "_end_search_checkouts", side_effect=end_with_fault)):
            _ = self.batch(alpha, beta)
        self.outcomes(alpha=merge_bisect.Outcome.MERGED, beta=merge_bisect.Outcome.SENT_BACK)
        self.assertIn("The search checkouts stay: The cleanup fails.\n", self.last_batch_output)

    def test_the_search_is_idle_only_when_no_run_holds_a_folder(self) -> None:
        with (patch.object(merge_checkpoint, "_search_path", return_value=self.root / "no-folder"),
              patch.object(merge_checkpoint, "_search_checkout", return_value=self.unit),
              patch.object(checkpoint_gate, "restore_test_tree")):
            folders = merge_checkpoint._SearchFolders(Mock(), "g-fixture")  # pyright: ignore[reportPrivateUsage]
            self.assertTrue(folders.idle())
            with folders.folder(self.start, self.root / "search.log"):
                self.assertFalse(folders.idle())
            self.assertTrue(folders.idle())

    def test_green_group_with_a_filing_failure_does_not_push(self) -> None:
        alpha = self.row("alpha", 1)
        beta = self.row("beta", 2)
        self.production_doc(merge_tests_line="- **Merge tests:** `verify.sh test p`", change_review=self.review)
        self.queue_rows(alpha, beta)
        with (self.gate(lambda _: (0, f"killed for memory: {GROUP_Y}; retrying once\n")),
              patch.object(merge_checkpoint, "file_blocking", side_effect=OSError("List write failed"))):
            result = self.batch(alpha, beta)
        self.assertNotEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual((self.origin_tip(), self.origin_tip("production")), (self.start, self.start))
        self.assertEqual(self.entries(), set())
        group = self.group()
        assert group.hold is not None
        self.assertIs(group.hold.reason, merge_group_record.HoldReason.FILING_FAILED)
        self.outcomes(alpha=merge_bisect.Outcome.PENDING, beta=merge_bisect.Outcome.PENDING)
        with patch.dict(os.environ, {"GATE_STATE_DIR": self.env["GATE_STATE_DIR"]}):
            rows = land_queue.read_items()
        assert not isinstance(rows, land_queue.NoLine)
        self.assertEqual(len(rows), 2)
        for row in rows:
            self.assertTrue(any(entry.startswith("filing-failed:") and GROUP_Y in entry
                                for entry in row.get("held_on", [])), row)

    def test_each_part_reloads_after_its_gate_and_publishes_the_saved_tip(self) -> None:
        self.promotions = ""
        self.production_doc(merge_tests_line=f"- **Merge tests:** `{GROUP_GATE}`", change_review=self.review)
        alpha = self.row("alpha", 1)
        beta = self.row("beta", 2)
        args = ["--production", "example", "--batch", str(self.root / "group-batch.txt")]
        installed = code_pin.CODE_ROOT / "scripts/production/merge_checkpoint.py"
        inherited: list[tuple[str, int, int]] = []
        tested_parts: list[tuple[str, str]] = []

        def verdict(call: GroupGateCall) -> tuple[int, str]:
            if call.present == frozenset({"alpha", "beta"}) and self.origin_tip("production") == self.start:
                return self.red(GROUP_X)
            return self.red()

        def replace_image(_executable: str, _argv: list[str]) -> None:
            group_id, merge_word, code_word = os.environ[merge_checkpoint.GROUP_RELOAD_ENV].split()
            merge_fd, code_fd = int(merge_word), int(code_word)
            for descriptor in (merge_fd, code_fd):
                self.assertTrue(os.get_inheritable(descriptor))
                _ = os.fstat(descriptor)
            self.assertEqual(main_push_lock.held_merge_lock_fds(), (merge_fd,))
            group = self.group()
            assert group.plan is not None
            action = merge_bisect.next_action(group.plan)
            if isinstance(action, merge_bisect.Publish):
                self.assertIs(group.step, merge_group_record.Step.PLANNING)
                self.assertTrue(any(entry.result.green and entry.result.commit == action.commit for entry in group.evidence))
                tested_parts.append((self.origin_tip("production"), action.commit))
            inherited.append((group_id, os.dup(merge_fd), os.dup(code_fd)))
            raise SystemExit(90)

        def resume() -> subprocess.CompletedProcess[str]:
            group_id, merge_fd, code_fd = inherited.pop()
            self.assertEqual(group_id, self.group().group_id)
            result = invoke_checkpoint(args, {**self.env, merge_checkpoint.GROUP_RELOAD_ENV:
                                              f"{group_id} {merge_fd} {code_fd}"}, self.checkout, self.root)
            self.last_batch_output += result.stdout + result.stderr
            return result

        self.reload_part.side_effect = self.exec_next_group_part
        with self.gate(verdict), patch.object(os, "execv", side_effect=replace_image) as execute:
            try:
                result = self.batch(alpha, beta)
                self.assertEqual(result.returncode, 90, self.last_batch_output)
                initial = self.group()
                self.assertEqual(initial.counts.pending, 2)
                self.assertEqual(self.origin_tip("production"), self.start)
                self.assertEqual(self.entries(), set())
                Path(args[-1]).unlink()

                for _ in range(12):
                    if result.returncode != 90:
                        break
                    result = resume()
                self.assertEqual(result.returncode, 0, self.last_batch_output)
            finally:
                for _, merge_fd, code_fd in inherited:
                    os.close(merge_fd)
                    os.close(code_fd)
        reload_args = [sys.executable, "-I", "-B", str(installed), *args]
        self.assertEqual(execute.call_args_list, [call(sys.executable, reload_args)] * self.reload_part.call_count)
        self.assertEqual(self.reload_part.call_args_list, [call(initial.group_id)] * execute.call_count)
        self.outcomes(alpha=merge_bisect.Outcome.MERGED, beta=merge_bisect.Outcome.MERGED)
        self.assert_group_entries(alpha, beta)
        group = self.group()
        self.assertEqual(group.group_id, initial.group_id)
        first, second = (member.published_tip for member in group.members)
        self.assertEqual(tested_parts, [(self.start, first), (first, second)])
        # The first gate tests the whole group. When the second part merges in the same second, its tip is
        # the same commit, so only the gates after the first one count.
        self.assertEqual(self.gates[0].present, frozenset({"alpha", "beta"}))
        for tip in (first, second):
            self.assertEqual(len([gate for gate in self.gates[1:] if gate.commit == tip]), 1)
        self.assertEqual(self.origin_tip("production"), second)
        self.assertEqual(self.origin_tip(), self.start)

    def test_three_rows_keep_two_entries_and_a_separate_return(self) -> None:
        alpha = self.row("alpha", 1)
        beta = self.row("beta", 2)
        delta = self.row("delta", 3)
        with self.gate(lambda call: self.red(GROUP_X) if "beta" in call.present else self.red()):
            _ = self.batch(alpha, beta, delta)
        self.outcomes(alpha=merge_bisect.Outcome.MERGED, beta=merge_bisect.Outcome.SENT_BACK,
                      delta=merge_bisect.Outcome.MERGED)
        self.assert_group_entries(alpha, delta)
        group = self.group()
        returned, = group.returns
        self.assertEqual((returned.row.commit, returned.item, returned.failures), (beta.commit, beta.item, (GROUP_X,)))
        self.assertTrue(returned.log and returned.time)
        # delta is the one green part of the first level, so it merges at once. alpha merges on the next level, on
        # the tip that holds delta (List 2714).
        tips = {member.row.commit: member.published_tip for member in group.members}
        delta_gate = next(call for call in self.gates if call.commit == tips[delta.commit])
        self.assertEqual((delta_gate.main, delta_gate.present), (self.start, frozenset({"delta"})))
        alpha_gate = next(call for call in self.gates if call.commit == tips[alpha.commit])
        self.assertEqual((alpha_gate.main, alpha_gate.present), (tips[delta.commit], frozenset({"alpha", "delta"})))

    def test_a_requested_return_takes_one_claimed_row_out_and_the_rest_merge(self) -> None:
        # Group 8 (Dec 12): the line asks the running group to return beta. The group returns it after its step.
        alpha = self.row("alpha", 1)
        beta = self.row("beta", 2)
        delta = self.row("delta", 3)

        def gate(call: GroupGateCall) -> tuple[int, str]:
            if len(self.gates) == 1:
                with patch.dict(os.environ, {"GATE_STATE_DIR": self.env["GATE_STATE_DIR"]}):
                    _ = land_queue.return_member("beta 2")
            return self.red(GROUP_X) if "beta" in call.present else self.red()

        with self.gate(gate):
            _ = self.batch(alpha, beta, delta)
        self.outcomes(alpha=merge_bisect.Outcome.MERGED, beta=merge_bisect.Outcome.SENT_BACK,
                      delta=merge_bisect.Outcome.MERGED)
        self.assert_group_entries(alpha, delta)
        group = self.group()
        returned, = group.returns
        self.assertEqual((returned.row.commit, returned.failures, returned.receipt, returned.requested),
                         (beta.commit, (), beta.commit, True))
        detail = f"The land line asked the group to return this row. Group {group.group_id}."
        self.assertIn(f"send beta: phase 2 ({beta.commit[:12]}). List item {beta.item}. {detail}", self.last_batch_output)
        with patch.dict(os.environ, {"GATE_STATE_DIR": self.env["GATE_STATE_DIR"]}):
            self.assertEqual(land_runs.last_results()[beta.commit]["state"], "returned")
            self.assertEqual(land_queue.read_items(), [])
        self.assertEqual(self.gates[0].present, frozenset({"alpha", "beta", "delta"}))
        self.assertTrue(all(call.present == frozenset({"alpha", "delta"}) for call in self.gates[1:]))

    @contextmanager
    def return_before_first_gate(self, label: str) -> Generator[None]:
        """Ask the group to return the row after its claim and before its first test run."""
        original = merge_checkpoint._with_member_items  # pyright: ignore[reportPrivateUsage]
        asked: list[str] = []

        def with_member_items(batch: merge_checkpoint._GroupBatch,  # pyright: ignore[reportPrivateUsage]
                              group: merge_group_record.GroupRecord) -> merge_checkpoint._GroupBatch:  # pyright: ignore[reportPrivateUsage]
            if not asked:
                with patch.dict(os.environ, {"GATE_STATE_DIR": self.env["GATE_STATE_DIR"]}):
                    asked.append(land_queue.return_member(label))
            return original(batch, group)

        with patch.object(merge_checkpoint, "_with_member_items", side_effect=with_member_items):
            yield
        self.assertEqual(len(asked), 1)

    def test_a_return_requested_before_the_first_test_run_returns_the_row_with_no_test_run(self) -> None:
        # List 5821 (Dec 20): the request on the group of devtools-l5699f waited for a full first test run.
        beta = self.row("beta", 2)
        with self.gate(lambda _: self.red()), self.return_before_first_gate("beta 2"):
            result = self.batch(beta)
        self.assertEqual(result.returncode, 1, self.last_batch_output)
        self.assertEqual(self.gates, [])
        self.outcomes(beta=merge_bisect.Outcome.SENT_BACK)
        group = self.group()
        self.assertIs(group.step, merge_group_record.Step.DONE)
        returned, = group.returns
        self.assertEqual((returned.row.commit, returned.receipt, returned.requested), (beta.commit, beta.commit, True))
        with patch.dict(os.environ, {"GATE_STATE_DIR": self.env["GATE_STATE_DIR"]}):
            self.assertEqual(land_runs.last_results()[beta.commit]["state"], "returned")
            self.assertEqual(land_queue.read_items(), [])
        # The row left the claim clean, so the line takes a fresh add of it.
        self.queued_commits.clear()
        self.queue_rows(beta)
        with patch.dict(os.environ, {"GATE_STATE_DIR": self.env["GATE_STATE_DIR"]}):
            items = land_queue.read_items()
            assert isinstance(items, list)
            row, = items
            self.assertFalse(row.get("claimed_by") or row.get("return_requested"))

    def test_a_return_requested_before_the_first_test_run_leaves_that_row_out_of_every_gate(self) -> None:
        alpha = self.row("alpha", 1)
        beta = self.row("beta", 2)
        with self.gate(lambda _: self.red()), self.return_before_first_gate("beta 2"):
            result = self.batch(alpha, beta)
        self.assertEqual(result.returncode, 1, self.last_batch_output)
        self.outcomes(alpha=merge_bisect.Outcome.MERGED, beta=merge_bisect.Outcome.SENT_BACK)
        self.assert_group_entries(alpha)
        self.assertTrue(self.gates)
        self.assertTrue(all(call.present == frozenset({"alpha"}) for call in self.gates), self.gates)
        returned, = self.group().returns
        self.assertEqual((returned.row.commit, returned.requested), (beta.commit, True))

    def test_a_return_requested_during_the_first_test_run_stops_it_and_the_rest_gate_again(self) -> None:
        # List 5821 (Dec 20): the request on group g-20261220T151057-31352310 came 35 min into its first run
        # and waited 43 min more for the run to end. The first run tests every row, so it stops at once.
        alpha = self.row("alpha", 1)
        beta = self.row("beta", 2)
        stopped: list[bool] = []

        def gate(_call: GroupGateCall) -> tuple[int, str]:
            if len(self.gates) == 1:
                with patch.dict(os.environ, {"GATE_STATE_DIR": self.env["GATE_STATE_DIR"]}):
                    _ = land_queue.return_member("beta 2")
                deadline = time.monotonic() + 30
                while time.monotonic() < deadline:
                    time.sleep(0.01)
                stopped.append(False)
            return self.red()

        with self.gate(gate), patch.object(merge_checkpoint, "_return_poll_seconds", return_value=0.01):
            result = self.batch(alpha, beta)
        self.assertEqual(result.returncode, 1, self.last_batch_output)
        self.assertEqual(stopped, [])
        self.assertIn("the line asked for a return, so the first test run stopped", self.last_batch_output)
        self.outcomes(alpha=merge_bisect.Outcome.MERGED, beta=merge_bisect.Outcome.SENT_BACK)
        self.assert_group_entries(alpha)
        self.assertEqual(self.gates[0].present, frozenset({"alpha", "beta"}))
        self.assertTrue(self.gates[1:])
        self.assertTrue(all(call.present == frozenset({"alpha"}) for call in self.gates[1:]), self.gates)
        group = self.group()
        returned, = group.returns
        self.assertEqual((returned.row.commit, returned.failures, returned.requested), (beta.commit, (), True))
        with patch.dict(os.environ, {"GATE_STATE_DIR": self.env["GATE_STATE_DIR"]}):
            self.assertEqual(land_queue.read_items(), [])

    def test_a_return_requested_during_a_search_level_starts_no_further_level(self) -> None:
        # Group g-20261222T124131-80a1c61b (Dec 22): the search held the request until its last level.
        alpha, beta, delta, epsilon = (self.row(name, number) for number, name in
                                       enumerate(("alpha", "beta", "delta", "epsilon"), start=1))
        asked: list[str] = []

        def gate(call: GroupGateCall) -> tuple[int, str]:
            if not asked and call.present == frozenset({"delta", "epsilon"}):
                with patch.dict(os.environ, {"GATE_STATE_DIR": self.env["GATE_STATE_DIR"]}):
                    asked.append(land_queue.return_member("delta 2"))
            return self.red(GROUP_X) if "beta" in call.present else self.red()

        with self.gate(gate):
            _ = self.batch(alpha, beta, delta, epsilon)
        self.assertEqual(len(asked), 1)
        self.outcomes(alpha=merge_bisect.Outcome.MERGED, beta=merge_bisect.Outcome.SENT_BACK,
                      delta=merge_bisect.Outcome.SENT_BACK, epsilon=merge_bisect.Outcome.MERGED)
        level = {call.present for call in self.gates[1:4]}
        self.assertEqual(level, {frozenset(), frozenset({"alpha", "beta"}), frozenset({"delta", "epsilon"})})
        self.assertEqual(self.gates[4].present, frozenset({"alpha", "beta", "epsilon"}))
        requested = [entry.row.commit for entry in self.group().returns if entry.requested]
        self.assertEqual(requested, [delta.commit])

    def test_a_push_validation_failure_in_one_row_returns_that_row_and_the_rest_merge(self) -> None:
        # Group 52 (Dec 13): a cargo-mend warning in the row's own file stopped the group at adding_entries.
        alpha = self.row("alpha", 1)
        beta = self.row("beta", 2)
        self.fail_validation_while(beta.path, span=beta.path)

        with self.gate(lambda _: self.red()):
            _ = self.batch(alpha, beta)

        self.outcomes(alpha=merge_bisect.Outcome.MERGED, beta=merge_bisect.Outcome.SENT_BACK)
        self.assert_group_entries(alpha)
        group = self.group()
        self.assertIs(group.step, merge_group_record.Step.DONE)
        returned, = group.returns
        self.assertEqual((returned.row.commit, returned.receipt, returned.requested), (beta.commit, beta.commit, False))
        self.assertIn("The push validation failed in the files of this row: ", returned.detail)
        self.assertIn(f"send beta: phase 2 ({beta.commit[:12]})", self.last_batch_output)
        with patch.dict(os.environ, {"GATE_STATE_DIR": self.env["GATE_STATE_DIR"]}):
            self.assertEqual(land_runs.last_results()[beta.commit]["state"], "returned")
            self.assertEqual(land_queue.read_items(), [])

    def test_a_group_publish_wakes_the_merge_unit_of_its_destination(self) -> None:
        # List 2467 (Dec 14): a group published to cargo-liner-merges-integration, and its CI and land began 54 min late.
        self.promotions = ""
        self.production_doc(merge_tests_line=f"- **Merge tests:** `{GROUP_GATE}`", change_review=self.review)
        alpha = self.row("alpha", 1)
        beta = self.row("beta", 2)
        wakes: list[tuple[str, str, str, str]] = []

        def wake(production: str, branch: str, group_id: str, tip: str) -> None:
            wakes.append((production, branch, group_id, tip))

        with (self.gate(lambda _: self.red()), patch.object(land_queue, "wake_published", side_effect=wake),
              patch.object(merge_checkpoint, "send_showrunner_message") as notice):
            result = self.batch(alpha, beta)

        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.outcomes(alpha=merge_bisect.Outcome.MERGED, beta=merge_bisect.Outcome.MERGED)
        group = self.group()
        tip = self.origin_tip("production")
        self.assertEqual({member.published_tip for member in group.members}, {tip})
        self.assertEqual(wakes, [(group.pinned.production, group.pinned.merge_branch, group.group_id, tip)])
        self.assertEqual(self.origin_tip(), self.start)
        lines = [f"Published to production at {tip}."]
        lines.extend(f"{member.row.unit} phase 2, row {member.title}, merge {member.completion_receipt}"
                     for member in group.members)
        notice.assert_called_once_with("example", "example", "\n".join(lines), "publish notice for example", urgent=True)
        self.assertCountEqual([line for line in result.stdout.splitlines() if line.startswith("send ")], [
            f"send {member.row.unit}: phase 2 published to production as {member.completion_receipt}, not on main; "
            + "wait for the on-main notice before the next step" for member in group.members
        ])

        def install(approved: promotion.ApprovedPromotion) -> None:
            _ = approved.land(self.checkout)

        with patch.dict(os.environ, self.env, clear=True), redirect_stdout(StringIO()) as output:
            for _ in range(2):
                _ = promotion.publish(promotion.CollectedCi(self.doc), self.checkout, "production", tip, install)
        self.assertEqual(self.origin_tip(), tip)
        self.assertCountEqual([line for line in output.getvalue().splitlines() if line.startswith("send ")], [
            f"send {row.unit}: phase 2 on main {tip}; continue with the next step" for row in (alpha, beta)
        ])

    def test_each_owner_gets_one_urgent_notice_after_promotion_even_if_the_group_resumes(self) -> None:
        rows = self.row("alpha", 1), self.row("beta", 2), self.row("gamma", 3)
        notices: list[tuple[str, str, bool]] = []

        def parent(request: merge_checkpoint.MergeRequest) -> Production:
            production = request.production
            if isinstance(production, merge_checkpoint.GateProduction):
                production = production.showrunner
            if request.unit.name == "beta":
                return replace(production, owner=replace(production.owner, name="familyplan"))
            return production

        def send(recipient: str, _sender: str, message: str, _failure_label: str, *, urgent: bool = False) -> bool:
            self.assertIs(self.group().step, merge_group_record.Step.PROMOTED)
            notices.append((recipient, message, urgent))
            return True

        with (self.gate(lambda _: self.red()),
              patch.object(merge_checkpoint.MergeRequest, "parent_production", property(parent)),
              patch.object(merge_checkpoint, "send_showrunner_message", side_effect=send)):
            with patch.object(land_queue, "wake_published", side_effect=OSError("stop after promotion")):
                stopped = self.batch(*rows)
            self.assertEqual(stopped.returncode, 1, self.last_batch_output)
            self.assertIs(self.group().step, merge_group_record.Step.PROMOTED)
            self.assertEqual(len(notices), 2)
            tip = self.origin_tip()
            folder = self.checkout / ".git/checkpoint-completed" / tip
            self.assertCountEqual([path.read_text() for path in folder.glob("owner-notice-*")],
                                  [message + "\n" for _, message, _ in notices])
            resumed = self.batch(*rows, approve=False)

        self.assertEqual(resumed.returncode, 0, self.last_batch_output)
        members = self.group().members
        self.assertEqual(len(members), 3)
        for owner, units in (("example", {"alpha", "gamma"}), ("familyplan", {"beta"})):
            lines = [f"On main at {tip}."]
            lines.extend(f"{member.row.unit} phase 2, row {member.title}, merge {member.completion_receipt}"
                         for member in members if member.row.unit in units)
            self.assertIn((owner, "\n".join(lines), True), notices)
        self.assertEqual(len(notices), 2)

    def test_a_held_promotion_sends_no_owner_notice(self) -> None:
        alpha = self.row("alpha", 1)
        hold = checkpoint_gate.Stop("promote", "held", "main moved", "retry")
        with (self.gate(lambda _: self.red()), patch.object(merge_checkpoint, "promote", side_effect=hold) as promote,
              patch.object(merge_checkpoint, "send_showrunner_message") as notice):
            result = self.batch(alpha)
        self.assertEqual(result.returncode, 1, self.last_batch_output)
        promote.assert_called_once()
        notice.assert_not_called()
        self.assertEqual(self.origin_tip(), self.start)

    def test_a_failed_owner_notice_leaves_no_receipt_and_the_group_finishes(self) -> None:
        alpha = self.row("alpha", 1)
        self.executable(self.bin / "send.py", STUB + """
print("sender unavailable", file=sys.stderr)
raise SystemExit(1)
""")
        self.env["MERGE_CHECKPOINT_SEND"] = str(self.bin / "send.py")
        with self.gate(lambda _: self.red()), patch.object(merge_checkpoint, "child_runner", return_value="session:test"):
            result = self.batch(alpha)
        self.assertEqual(result.returncode, 0, self.last_batch_output)
        self.assertIn("publish notice for example: send.py: stderr: sender unavailable", self.last_batch_output)
        self.outcomes(alpha=merge_bisect.Outcome.MERGED)
        self.assertEqual(len(self.events("send.py")), 1)
        folder = self.checkout / ".git/checkpoint-completed" / self.origin_tip()
        self.assertEqual(list(folder.glob("owner-notice-*")), [])

    def test_a_push_with_no_connection_keeps_the_group_open_for_run_group(self) -> None:
        # List 2831 (Dec 14): a DNS fault failed a group push, and the stop told the units the showrunner would inspect it.
        alpha = self.row("alpha", 1)
        real_git = merge_checkpoint.git
        failed: list[tuple[str, ...]] = []

        def git(checkout: Path, *args: str, berth_session: str = "") -> subprocess.CompletedProcess[str]:
            if args[:1] == ("push",) and not failed:
                failed.append(args)
                return subprocess.CompletedProcess(["git", *args], 128, "", (
                    "ssh: Could not resolve hostname github.com: Temporary failure in name resolution\n"
                    "fatal: Could not read from remote repository.\n"))
            return real_git(checkout, *args, berth_session=berth_session)

        with self.gate(lambda _: self.red()), patch.object(merge_checkpoint, "git", side_effect=git):
            stopped = self.batch(alpha)
        self.assertEqual(stopped.returncode, 1, self.last_batch_output)
        self.assertTrue(failed, self.last_batch_output)
        group = self.group()
        self.assertIsNot(group.step, merge_group_record.Step.DONE)
        self.assertIn(f"Group {group.group_id} stays open: the next claim-group returns it", self.last_batch_output)
        self.assertNotIn("send alpha:", self.last_batch_output)
        with patch.dict(os.environ, {"GATE_STATE_DIR": self.env["GATE_STATE_DIR"]}):
            self.assertNotIn(alpha.commit, land_runs.last_results())
            # The next line pass returns the open group with no hand step.
            claim = land_queue.claim_group()
        self.assertEqual(claim.group_id if claim is not None else "", group.group_id)

        with self.gate(lambda _: self.red()):
            resumed = self.batch(alpha, approve=False)
        self.assertEqual(resumed.returncode, 0, self.last_batch_output)
        self.outcomes(alpha=merge_bisect.Outcome.MERGED)
        with patch.dict(os.environ, {"GATE_STATE_DIR": self.env["GATE_STATE_DIR"]}):
            self.assertIsNone(land_queue.claim_group())

    def test_a_requested_return_at_adding_entries_takes_the_row_out(self) -> None:
        # Group 52 (Dec 13): a failure in no row's own files stops the group at adding_entries.
        # The line then asks it to return beta; the next run returns beta there and merges alpha.
        alpha = self.row("alpha", 1)
        beta = self.row("beta", 2)
        self.fail_validation_while(beta.path, span="src/shared.txt")

        with self.gate(lambda _: self.red()):
            stopped = self.batch(alpha, beta)
            self.assertEqual(stopped.returncode, 1, self.last_batch_output)
            self.assertIs(self.group().step, merge_group_record.Step.ADDING_ENTRIES)
            with patch.dict(os.environ, {"GATE_STATE_DIR": self.env["GATE_STATE_DIR"]}):
                _ = land_queue.return_member("beta 2")
            _ = (self.state / "validation-green").write_text("", encoding="utf-8")
            _ = self.batch(alpha, beta, approve=False)

        self.outcomes(alpha=merge_bisect.Outcome.MERGED, beta=merge_bisect.Outcome.SENT_BACK)
        self.assert_group_entries(alpha)
        returned, = self.group().returns
        self.assertEqual((returned.row.commit, returned.requested), (beta.commit, True))

    def assert_beta_returned_before_the_push(self, alpha: GroupRow, beta: GroupRow) -> None:
        self.assertIn("the line asked for a return, so the push stopped", self.last_batch_output)
        self.outcomes(alpha=merge_bisect.Outcome.MERGED, beta=merge_bisect.Outcome.SENT_BACK)
        self.assert_group_entries(alpha)
        returned, = self.group().returns
        self.assertEqual((returned.row.commit, returned.requested), (beta.commit, True))
        self.assertNotIn(beta.commit, self.git("rev-list", "main", cwd=self.origin).splitlines())

    def test_a_return_requested_during_the_push_validation_stops_it_and_the_rest_merge(self) -> None:
        # List 5821 (Dec 21): the request on group g-20261221T090717-7ce9de95 came during its push validation,
        # which waited an hour for memory. The group then published the row.
        alpha = self.row("alpha", 1)
        beta = self.row("beta", 2)
        self.wait_in_validation_while(beta.path)
        run = merge_checkpoint.wait_stoppable
        asked: list[str] = []

        def wait_stoppable(command: list[str], checkout: Path, environment: dict[str, str], output: IO[str],
                           pass_fds: tuple[int, ...]) -> int:
            if not asked:
                with patch.dict(os.environ, {"GATE_STATE_DIR": self.env["GATE_STATE_DIR"]}):
                    asked.append(land_queue.return_member("beta 2"))
            return run(command, checkout, environment, output, pass_fds)

        with (self.gate(lambda _: self.red()), patch.object(merge_checkpoint, "_return_poll_seconds", return_value=0.01),
              patch.object(merge_checkpoint, "wait_stoppable", side_effect=wait_stoppable)):
            _ = self.batch(alpha, beta)
        self.assertEqual(len(asked), 1)
        self.assertFalse((self.state / "validation-waited").exists())
        self.assert_beta_returned_before_the_push(alpha, beta)

    def test_a_return_requested_after_the_push_validation_stops_the_push(self) -> None:
        alpha = self.row("alpha", 1)
        beta = self.row("beta", 2)
        add_changes = promotion.add_changes
        asked: list[str] = []

        def ask_then_add(*args: object, **options: object) -> object:
            if not asked:
                with patch.dict(os.environ, {"GATE_STATE_DIR": self.env["GATE_STATE_DIR"]}):
                    asked.append(land_queue.return_member("beta 2"))
            return cast(Callable[..., object], add_changes)(*args, **options)

        with self.gate(lambda _: self.red()), patch.object(promotion, "add_changes", side_effect=ask_then_add):
            _ = self.batch(alpha, beta)
        self.assertEqual(len(asked), 1)
        self.assert_beta_returned_before_the_push(alpha, beta)

    def test_refused_merge_record_returns_one_row_and_merges_the_rest(self) -> None:
        alpha = self.row("alpha", 1)
        beta = self.row("beta", 2, names_item=False)
        delta = self.row("delta", 3)
        with self.gate(lambda _: self.red()), self.legacy_refusal(alpha, beta, delta):
            result = self.batch(alpha, beta, delta)
        self.assertEqual(result.returncode, 1, self.last_batch_output)
        self.assert_input_refusal_returns_only_beta(alpha, beta, delta)

    def test_saved_merge_record_hold_returns_one_row_and_merges_the_rest(self) -> None:
        alpha = self.row("alpha", 1)
        beta = self.row("beta", 2, names_item=False)
        delta = self.row("delta", 3)
        with self.gate(lambda _: self.red()):
            held = self.save_legacy_merge_record_hold(alpha, beta, delta)
            result = self.batch(beta)
        self.assertEqual(result.returncode, 1, self.last_batch_output)
        self.assertEqual(self.group().group_id, held.group_id)
        self.assert_input_refusal_returns_only_beta(alpha, beta, delta)


if __name__ == "__main__":
    _ = unittest.main()
