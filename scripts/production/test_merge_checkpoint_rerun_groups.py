"""A killed checkpoint resumes unfinished work using its own merge evidence."""
from __future__ import annotations

from pathlib import Path
from typing import Unpack, final
from unittest.mock import patch
import fcntl
import shlex
import shutil
import unittest

from scripts.lib import main_push_lock
from scripts.production import (
    change_review, checkpoint_gate, checkpoint_run_test_support as group_tests, delivery_store, land_queue,
    merge_bisect, merge_checkpoint, merge_group_record, merge_records,
)
from scripts.production.change_review_test_support import fixture_list_items
from scripts.production.checkpoint_run_test_support import (
    Killed, MergeGroupRerunFixture, setUpModule as setUpModule,
)
from scripts.production.merge_checkpoint_test_support import STARTED
from scripts.production.production_doc import ProductionDocument


@final
class MergeGroupRerunTests(MergeGroupRerunFixture):
    def test_resume_writes_the_missing_delivery_record_before_publication(self) -> None:
        alpha = self.row("alpha", 1, additional_item=2)
        save = delivery_store.save
        saved: list[str] = []

        def interrupt(record: delivery_store.DeliveryRecord) -> None:
            if record.source == alpha.commit:
                if saved:
                    raise Killed()
                saved.append(record.item)
            save(record)

        with self.gate(lambda _: self.red()):
            with patch.object(merge_records, "save", side_effect=interrupt):
                try:
                    _ = self.batch(alpha)
                except Killed:
                    pass
                else:
                    self.fail(self.last_batch_output)
            self.assertEqual(saved, ["L1"])
            self.assertEqual(self.origin_tip("production"), self.start)
            self.assertEqual(self.entries(), set())
            result = self.batch(alpha)
        self.assertEqual(result.returncode, 0, self.last_batch_output)
        (member,) = self.group().members
        keys = self.entries()
        self.assertEqual(len(keys), 2)
        for item in ("L1", "L2"):
            self.assertTrue(change_review.entry_added(keys, item, member.completion_receipt), keys)
        self.assertEqual(len(member.entry_receipts), 2)

    def test_resend_with_changed_invocation_or_policy_runs_the_gate(self) -> None:
        for change_policy in (False, True):
            with self.subTest(change_policy=change_policy):
                if change_policy:
                    shutil.rmtree(self.root)
                    self.setUp()
                alpha = self.row("alpha", 1)
                scratch = self.state
                with self.gate(lambda _: self.red()):
                    with patch.object(merge_checkpoint, "publish_checkpoint", side_effect=Killed), self.assertRaises(Killed):
                        _ = self.batch(alpha)
                    self.assertEqual(len(self.gates), 1)
                    self.assertEqual(self.origin_tip("production"), self.start)
                    if change_policy:
                        self.production_doc(merge_tests_line="- **Merge tests:** `checkpoint-test`", change_review=self.review)
                    else:
                        scratch = self.root / "other-scratch"
                        scratch.mkdir()
                    result = self.batch(alpha, scratch=scratch)
                self.assertEqual(result.returncode, 0, self.last_batch_output)
                self.assertTrue(any("alpha" in call.present for call in self.gates[1:]), self.last_batch_output)
                if change_policy:
                    self.assertEqual(self.gates[-1].command, ("checkpoint-test",))

    def test_resume_files_saved_retry_before_integrating_conflicting_main(self) -> None:
        path = "src/integration-conflict.txt"
        _ = self._advance_production(path)
        alpha = self.row("alpha", 1)
        self.production_doc(merge_tests_line="- **Merge tests:** `verify.sh test p`", change_review=self.review)
        save = merge_checkpoint._save_group_failure_receipts  # pyright: ignore[reportPrivateUsage]

        def interrupt(batch: merge_checkpoint._GroupBatch, group: merge_group_record.GroupRecord,  # pyright: ignore[reportPrivateUsage]
                      *, final: bool = False) -> merge_group_record.GroupRecord:
            if group.missing_failure_items:
                raise Killed()
            return save(batch, group, final=final)

        retry = group_tests.GROUP_Y
        with self.gate(lambda _: (0, f"killed for memory: {retry}; retrying once\n")):
            with patch.object(merge_checkpoint, "_save_group_failure_receipts", side_effect=interrupt), self.assertRaises(Killed):
                _ = self.batch(alpha)
            interrupted = self.group()
            self.assertEqual({key.name for key in interrupted.missing_failure_items}, {retry})
            self.assertEqual(self.blocking_items(), ())
            main = self.push_main_change(path, "Conflicting main change.\n")
            result = self.batch(alpha)
        self.assertNotEqual(result.returncode, 0, self.last_batch_output)
        self.assertEqual({item.key.name for item in self.group().failure_items}, {retry})
        (filed,) = self.blocking_items()
        self.assertIn(retry, filed.item.title)
        self.assertEqual(self.origin_tip(), main)

    def test_changed_inputs_file_a_partial_red_before_restarting(self) -> None:
        alpha = self.row("alpha", 1)
        gate_command = group_tests.GROUP_GATE
        # The red gate ends the run (fail fast, List 2714), so the command with no verdict runs first.
        self.production_doc(merge_tests_line=f"- **Merge tests:** `checkpoint-test` and `{gate_command}`",
                            change_review=self.review)

        def partial(call: group_tests.GroupGateCall) -> tuple[int, str]:
            if checkpoint_gate.runs_gate(call.command):
                return self.red(group_tests.GROUP_X)
            raise OSError("Fixture runner is unavailable")

        def stop_before_plan(group: merge_group_record.GroupRecord, result: merge_bisect.GateResult,
                             *, subset_run_limit: int) -> merge_bisect.Plan:
            del subset_run_limit
            gate = group.progress
            assert isinstance(gate, merge_group_record.Gating)
            evidence = merge_group_record.Evidence(gate.subset_id, gate.run.base_commit, gate.run.purpose, result)
            _ = group.update(evidence=(evidence,))
            raise Killed()

        with (self.gate(partial),
              patch.object(merge_group_record.GroupRecord, "start_plan", autospec=True, side_effect=stop_before_plan),
              self.assertRaises(Killed)):
            _ = self.batch(alpha)
        interrupted = self.group()
        saved, = interrupted.evidence
        self.assertFalse(saved.result.complete)
        self.assertEqual({name for verdict in saved.result.results.values() if isinstance(verdict, merge_bisect.Failed)
                          for name in verdict.names}, {group_tests.GROUP_X})
        self.assertEqual(interrupted.failure_items, ())
        self.production_doc(merge_tests_line=f"- **Merge tests:** `{gate_command}`", change_review=self.review)

        with self.gate(lambda _: self.red()):
            result = self.batch(alpha)

        self.assertEqual(result.returncode, 0, self.last_batch_output)
        receipt, = self.group().failure_items
        self.assertEqual((receipt.key.run_id, receipt.key.name), (saved.subset_id, group_tests.GROUP_X))
        self.assert_group_entries(alpha)

    def test_changed_scratch_keeps_both_attempts_for_the_same_tree_and_command(self) -> None:
        alpha = self.row("alpha", 1)
        scratch = self.root / "other-scratch"
        scratch.mkdir()

        def verdict(_: group_tests.GroupGateCall) -> tuple[int, str]:
            return self.red(group_tests.GROUP_X) if len(self.gates) == 1 else self.red()

        with self.gate(verdict):
            with patch.object(merge_checkpoint, "publish_checkpoint", side_effect=Killed), self.assertRaises(Killed):
                _ = self.batch(alpha)
            target = self.gates[0]
            attempts = [entry for entry in self.group().ledger if entry.tree == target.tree]
            self.assertEqual([entry.attempt for entry in attempts], [1, 2])
            self.assertEqual(self.origin_tip("production"), self.start)
            _ = self.batch(alpha, scratch=scratch)

        calls = [call for call in self.gates if (call.tree, call.command) == (target.tree, target.command)]
        self.assertEqual(len(calls), 2, self.last_batch_output)
        self.assertEqual([entry for entry in self.group().ledger if entry.tree == target.tree], attempts)

    def test_changed_invocation_keeps_the_saved_pass_and_attempts(self) -> None:
        def verdict(call: group_tests.GroupGateCall) -> tuple[int, str]:
            attempts = sum((gate.tree, gate.command) == (call.tree, call.command) for gate in self.gates)
            return self.red(group_tests.GROUP_X) if "alpha" in call.present and attempts != 2 else self.red()

        for option in ("--holds 1", "--trailer 'Fixture: changed'"):
            with self.subTest(option=option):
                changes_commit = option.startswith("--trailer")
                if changes_commit:
                    shutil.rmtree(self.root)
                    self.setUp()
                alpha = self.row("alpha", 1)
                with self.gate(verdict):
                    with patch.object(merge_checkpoint, "publish_checkpoint", side_effect=Killed), self.assertRaises(Killed):
                        _ = self.batch(alpha)
                    saved = self.group()
                    target = self.gates[0]
                    attempts = tuple(entry for entry in saved.ledger if entry.tree == target.tree)
                    self.assertEqual([type(entry.result) for entry in attempts], [merge_bisect.Failed, merge_bisect.Passed])
                    batch = self.root / "changed-invocation.txt"
                    _ = batch.write_text(f"{saved.members[0].line} {option}\n", encoding="utf-8")
                    result = self.invoke(["--production", "example", "--batch", str(batch)])

                # List 2467 rule D: a started group refuses a change to the merge message and runs no gate.
                self.assertEqual(result.returncode != 0, changes_commit, result.stdout + result.stderr)
                self.outcomes(alpha=merge_bisect.Outcome.PENDING if changes_commit else merge_bisect.Outcome.MERGED)
                calls = [call for call in self.gates if (call.tree, call.command) == (target.tree, target.command)]
                self.assertEqual(len(calls), 2)
                plan = self.group().plan
                assert plan is not None
                self.assertEqual([entry.result for entry in plan.ledger if entry.tree == target.tree],
                                 [entry.result for entry in attempts])

    def test_rewound_merge_branch_runs_gate_without_removed_history(self) -> None:
        path = "src/rewound.txt"
        self.extra_markers.add(path)
        removed = self._advance_production(path)
        alpha = self.row("alpha", 1)
        with self.gate(lambda _: self.red()):
            with patch.object(merge_checkpoint, "push_git", side_effect=Killed), self.assertRaises(Killed):
                _ = self.batch(alpha)
            self.assertEqual(self.gates[-1].present, {"alpha", path})
            _ = self.git("push", "--force", "origin", f"{self.start}:production")
            before = len(self.gates)
            result = self.batch(alpha)
        self.assertEqual(result.returncode, 0, self.last_batch_output)
        self.assertTrue(any(call.present == frozenset({"alpha"}) for call in self.gates[before:]), self.last_batch_output)
        self.assertNotEqual(self.git("merge-base", removed, self.origin_tip("production")), removed)
        self.assert_group_entries(alpha)

    def test_return_rechecks_a_failure_that_new_main_fixes(self) -> None:
        alpha = self.row("alpha", 1)
        fixed = "src/fix-on-main.txt"
        self.extra_markers.add(fixed)
        fetch = merge_checkpoint.fetch_gate_base
        moved: list[str] = []

        def move_before_return(production: ProductionDocument, step: str) -> str:
            if step == "return" and not moved:
                moved.append(self.push_main_change(fixed, "Repair the failing test.\n"))
            return fetch(production, step)

        def gate(call: group_tests.GroupGateCall) -> tuple[int, str]:
            return self.red(group_tests.GROUP_X) if "alpha" in call.present and fixed not in call.present else self.red()

        with self.gate(gate), patch.object(merge_checkpoint, "fetch_gate_base", side_effect=move_before_return):
            result = self.batch(alpha)
        self.assertEqual(len(moved), 1, self.last_batch_output)
        self.assertEqual(result.returncode, 0, self.last_batch_output)
        self.assertTrue(any(call.present == frozenset({"alpha", fixed}) for call in self.gates))
        self.assertEqual(self.group().returns, ())
        self.outcomes(alpha=merge_bisect.Outcome.MERGED)

    def test_main_cannot_move_between_the_return_fetch_and_receipt(self) -> None:
        alpha = self.row("alpha", 1)
        self.queue_rows(alpha)
        fixed = "src/fix-on-main.txt"
        self.extra_markers.add(fixed)
        fetch = merge_checkpoint.fetch_gate_base
        published: list[bool] = []

        def publish_repair(checkout: Path) -> bool:
            path = main_push_lock.common_directory(checkout) / "main-push.lock"
            with path.open("a") as publisher:
                try:
                    fcntl.flock(publisher, fcntl.LOCK_EX | fcntl.LOCK_NB)
                except BlockingIOError:
                    return False
                _ = self.push_main_change(fixed, "Repair the failing test.\n")
                return True

        def try_to_publish_after_fetch(production: ProductionDocument, step: str) -> str:
            tip = fetch(production, step)
            if step == "return":
                published.append(publish_repair(production.checkout))
            return tip

        def gate(call: group_tests.GroupGateCall) -> tuple[int, str]:
            return self.red(group_tests.GROUP_X) if "alpha" in call.present and fixed not in call.present else self.red()

        with self.gate(gate), patch.object(merge_checkpoint, "fetch_gate_base", side_effect=try_to_publish_after_fetch):
            result = self.batch(alpha)

        self.assertEqual(published, [False], self.last_batch_output)
        self.assertEqual(self.origin_tip(), self.start)
        self.assertIn(f"Decided on pinned main {self.start}.", result.stdout)
        self.outcomes(alpha=merge_bisect.Outcome.SENT_BACK)
        returned, = self.group().returns
        self.assertEqual(returned.receipt, alpha.commit)
        with patch.dict("os.environ", {"GATE_STATE_DIR": self.env["GATE_STATE_DIR"]}):
            self.assertEqual(land_queue.read_items(), [])
        self.assertTrue(publish_repair(self.gate_checkout))
        self.assertNotEqual(self.origin_tip(), self.start)

    def test_group_recovery_keeps_a_held_descendant_without_a_queue_row(self) -> None:
        alpha = self.row("alpha", 1)
        beta = self.row("beta", 2, ancestor=alpha)
        self.queue_rows(alpha, beta)
        gate_state = {"GATE_STATE_DIR": self.env["GATE_STATE_DIR"]}
        with patch.dict("os.environ", gate_state):
            rows = land_queue.read_items()
        assert not isinstance(rows, land_queue.NoLine)
        descendant = next(row for row in rows if row["commits"] == [beta.commit])
        original = merge_checkpoint._return_group_decisions  # pyright: ignore[reportPrivateUsage]

        def stop_after_return(batch: merge_checkpoint._GroupBatch,  # pyright: ignore[reportPrivateUsage]
                              group: merge_group_record.GroupRecord) -> merge_group_record.GroupRecord:
            with land_queue.edited() as rows:
                rows.clear()
            _ = original(batch, group)
            raise Killed()

        def verdict(call: group_tests.GroupGateCall) -> tuple[int, str]:
            return self.red(group_tests.GROUP_X) if "alpha" in call.present else self.red()

        with self.gate(verdict):
            with (patch.object(merge_checkpoint, "_return_group_decisions", side_effect=stop_after_return),
                  self.assertRaises(Killed)):
                _ = self.batch(alpha, beta)
            saved = self.group()
            result = self._resume_batch()

        self.assertEqual(result.returncode, 1, self.last_batch_output)
        self.outcomes(alpha=merge_bisect.Outcome.SENT_BACK, beta=merge_bisect.Outcome.HELD_WITH_ANCESTOR)
        recovered = self.group()
        self.assertIsNot(recovered.step, merge_group_record.Step.DONE)
        self.assertEqual(recovered.group_id, saved.group_id)
        self.assertEqual(recovered.evidence, saved.evidence)
        with patch.dict("os.environ", gate_state):
            claim = land_queue.recover_group()
            self.assertIsNotNone(claim)
            assert claim is not None
            self.assertEqual(claim.group_id, saved.group_id)
            with land_queue.edited() as rows:
                rows.append(descendant)
        with self.gate(verdict):
            result = self._resume_batch()
        self.assertEqual(result.returncode, 1, self.last_batch_output)
        self.assertIs(self.group().step, merge_group_record.Step.DONE)
        with patch.dict("os.environ", gate_state):
            rows = land_queue.read_items()
        assert not isinstance(rows, land_queue.NoLine)
        descendant, = rows
        self.assertEqual(descendant.get("held_on"), [f"ancestor:{alpha.commit}"])

    def test_descendant_does_not_stay_held_after_its_ancestor_merges(self) -> None:
        alpha = self.row("alpha", 1)
        beta = self.row("beta", 2, ancestor=alpha)
        self.queue_rows(alpha, beta)
        fixed = "src/fix-ancestor.txt"
        self.extra_markers.add(fixed)
        blocker = f"ancestor:{alpha.commit}"

        def stop_after_descendant_hold(_batch: merge_checkpoint._GroupBatch,  # pyright: ignore[reportPrivateUsage]
                                       group: merge_group_record.GroupRecord) -> merge_group_record.GroupRecord:
            plan = group.plan
            assert plan is not None
            decision, = (row for row in merge_bisect.results(plan).rows if plan.row_commits[row.row] == beta.commit)
            self.assertIs(decision.outcome, merge_bisect.Outcome.HELD_WITH_ANCESTOR)
            descendant, = (member.row for member in group.members if member.row.commit == beta.commit)
            land_queue._add_holds(("beta 2",), (blocker,))  # pyright: ignore[reportPrivateUsage]
            _ = group.set_outcome(descendant, decision.outcome)
            raise Killed()

        def verdict(call: group_tests.GroupGateCall) -> tuple[int, str]:
            return self.red(group_tests.GROUP_X) if "alpha" in call.present and fixed not in call.present else self.red()

        with self.gate(verdict):
            with (patch.object(merge_checkpoint, "_return_group_decisions", side_effect=stop_after_descendant_hold),
                  self.assertRaises(Killed)):
                _ = self.batch(beta, alpha)
            self.outcomes(alpha=merge_bisect.Outcome.PENDING, beta=merge_bisect.Outcome.HELD_WITH_ANCESTOR)
            self.assertEqual(self.group().returns, ())
            _ = self.push_main_change(fixed, "Repair the ancestor's failing test.\n")
            result = self._resume_batch()

        self.assertEqual(result.returncode, 0, self.last_batch_output)
        self.outcomes(alpha=merge_bisect.Outcome.MERGED, beta=merge_bisect.Outcome.MERGED)
        with patch.dict("os.environ", {"GATE_STATE_DIR": self.env["GATE_STATE_DIR"]}):
            queue = land_queue.read_items()
        assert not isinstance(queue, land_queue.NoLine)
        self.assertFalse(any(blocker in row.get("held_on", []) for row in queue))

    def test_a_row_on_main_completes_with_a_record_and_an_entry_for_each_saved_item(self) -> None:
        alpha = self.row("alpha", 1)
        with self.gate(lambda _: self.red()):
            with patch.object(merge_checkpoint, "_run_group_gate", side_effect=Killed), self.assertRaises(Killed):
                _ = self.batch(alpha)
            _ = self.git("push", "origin", f"{alpha.commit}:main", cwd=self.other)
            _ = self.push_main_change("src/main.txt", "New main.\n")
            result = self.batch(alpha)
        self.assertEqual(result.returncode, 0, self.last_batch_output)
        member, = self.group().members
        self.assertIs(member.outcome, merge_bisect.Outcome.MERGED)
        receipt, = member.entry_receipts
        item, merge = receipt.split()
        self.assertEqual(item, "L1")
        self.assertTrue(change_review.entry_added(self.entries(), "L1", merge), self.entries())

    def test_a_row_on_main_by_a_direct_push_keeps_all_saved_items(self) -> None:
        # The last commit names only L2. The first commit of the row names L1.
        alpha = self.row("alpha", 1, additional_item=2)._replace(item="L2")
        with self.gate(lambda _: self.red()):
            with patch.object(merge_checkpoint, "_run_group_gate", side_effect=Killed), self.assertRaises(Killed):
                _ = self.batch(alpha)
            _ = self.git("push", "origin", f"{alpha.commit}:main", cwd=self.other)
            _ = self.push_main_change("src/main.txt", "New main.\n")
            result = self.batch(alpha)
        self.assertEqual(result.returncode, 0, self.last_batch_output)
        member, = self.group().members
        self.assertEqual(member.entry_receipts, (f"L1 {alpha.commit}", f"L2 {alpha.commit}"))

    def test_a_row_on_main_drops_the_item_of_a_joined_commit_that_main_had(self) -> None:
        gamma = self.row("gamma", 3)
        alpha = self.row("alpha", 1, ancestor=gamma)
        with self.gate(lambda _: self.red()):
            with patch.object(merge_checkpoint, "_run_group_gate", side_effect=Killed), self.assertRaises(Killed):
                _ = self.batch(alpha)
            saved, = self.group().members
            self.assertEqual(saved.items, ("L1", "L3"))
            writer = self.root / "main-writer"
            _ = self.git("worktree", "add", "--detach", str(writer), self.origin_tip())
            for row in (gamma, alpha):
                _ = self.git("merge", "--no-ff", "-m", f"Merge {row.unit}", row.commit, cwd=writer)
            _ = self.git("push", "origin", "HEAD:main", cwd=writer)
            merge = self.git("rev-parse", "HEAD", cwd=writer)
            result = self.batch(alpha)
        self.assertEqual(result.returncode, 0, self.last_batch_output)
        member, = self.group().members
        self.assertEqual(member.entry_receipts, (f"L1 {merge}",))

    def test_a_started_group_refuses_a_changed_list_item_and_keeps_its_items(self) -> None:
        beta = self.row("beta", 1, names_item=False)
        fixture_list_items(self.env, 2)
        with self.gate(lambda _: self.red()):
            with patch.object(merge_checkpoint, "_run_group_gate", side_effect=Killed), self.assertRaises(Killed):
                _ = self.batch(beta)
            original = self.group()
            result = self.batch(beta._replace(item="L2"))
        self.assertNotEqual(result.returncode, 0, self.last_batch_output)
        self.assertIn(f"Group {original.group_id} has started", self.last_batch_output)
        self.assertIn("the merge run scan adds the change of each of its commits", self.last_batch_output)
        self.assertNotIn("merge_records.py record", self.last_batch_output)
        self.assertEqual(self.group(), original)
        self.assertFalse(self.gates)

    def test_a_started_group_refuses_a_changed_row_in_a_reordered_or_partial_resend(self) -> None:
        alpha = self.row("alpha", 1)
        beta = self.row("beta", 2, names_item=False)
        fixture_list_items(self.env, 3)
        with self.gate(lambda _: self.red()):
            with patch.object(merge_checkpoint, "_run_group_gate", side_effect=Killed), self.assertRaises(Killed):
                _ = self.batch(alpha, beta)
            original = self.group()
            for rows in ((beta._replace(item="L3"), alpha), (beta._replace(item="L3"),)):
                with self.subTest(rows=[row.unit for row in rows]):
                    result = self.batch(*rows)
                    self.assertNotEqual(result.returncode, 0, self.last_batch_output)
                    self.assertIn(f"Group {original.group_id} has started", self.last_batch_output)
                    self.assertEqual(self.group(), original)
        self.assertFalse(self.gates)

    def test_a_group_that_has_not_started_resolves_a_changed_list_item(self) -> None:
        beta = self.row("beta", 1, names_item=False)
        fixture_list_items(self.env, 2)
        with self.gate(lambda _: self.red()):
            with patch.object(merge_checkpoint, "_start_group", side_effect=Killed), self.assertRaises(Killed):
                _ = self.batch(beta)
            self.assertIs(self.group().step, merge_group_record.Step.CLAIMED)
            result = self.batch(beta._replace(item="L2"))
        self.assertEqual(result.returncode, 0, self.last_batch_output)
        member, = self.group().members
        self.assertEqual(member.items, ("L2",))
        self.assertTrue(change_review.entry_added(self.entries(), "L2", member.completion_receipt), self.entries())

    def test_return_removes_its_request_and_keeps_legacy_queue_entries(self) -> None:
        beta = self.row("beta", 1)
        delta = self.row("delta", 2)
        batch = self.root / "queued-batch.txt"
        contents = f"beta 2 {beta.commit}\ndelta 2 {delta.commit}\n"
        _ = batch.write_text(contents, encoding="utf-8")
        with patch.dict("os.environ", {"GATE_STATE_DIR": self.env["GATE_STATE_DIR"]}):
            land_queue.add("direct batch", batch="", commits=[beta.commit[:12], delta.commit])
            land_queue.add("queued batch", batch=str(batch), commits=[])
            with land_queue.edited() as items:
                items[-1].update(destination="example", branch="production")
        with self.gate(self._verdict):
            result = self.batch(beta)
        self.assertEqual(result.returncode, 1, self.last_batch_output)
        self.outcomes(beta=merge_bisect.Outcome.SENT_BACK)
        with patch.dict("os.environ", {"GATE_STATE_DIR": self.env["GATE_STATE_DIR"]}):
            queue = land_queue.read_items()
        assert not isinstance(queue, land_queue.NoLine)
        direct, stored = queue
        self.assertEqual((direct["label"], direct["commits"]), ("direct batch", [beta.commit[:12], delta.commit]))
        self.assertEqual((stored["label"], stored["batch"]), ("queued batch", str(batch)))
        self.assertEqual(batch.read_text(encoding="utf-8"), contents)

    def test_return_recovery_keeps_the_same_commit_for_another_destination(self) -> None:
        beta = self.row("beta", 1)
        self.queue_rows(beta)
        gate_state = {"GATE_STATE_DIR": self.env["GATE_STATE_DIR"]}
        # Rows for another target, saved before List 2467 one source checked the target at add.
        with (patch.dict("os.environ", gate_state),
              patch.object(merge_checkpoint, "validate_queued_checkpoint", return_value=())):
            original = land_queue.read_items()
            assert not isinstance(original, land_queue.NoLine)
            row, = original
            invocation = row.get("invocation", "")
            land_queue.add("other destination", invocation=invocation, destination="other", branch="production",
                           policy="all")
            land_queue.add("other branch", invocation=invocation, destination="example", branch="other", policy="all")
        save = merge_group_record.GroupRecord.update

        def stop_after_receipt(group: merge_group_record.GroupRecord,
                               **changes: Unpack[merge_group_record._Update],  # pyright: ignore[reportPrivateUsage]
                               ) -> merge_group_record.GroupRecord:
            saved = save(group, **changes)
            if any(entry.receipt for entry in changes.get("returns", ())):
                raise Killed()
            return saved

        with self.gate(self._verdict):
            with patch.object(merge_group_record.GroupRecord, "update", new=stop_after_receipt), self.assertRaises(Killed):
                _ = self.batch(beta)
            saved = self.group()
            self.assertEqual(saved.returns[0].receipt, beta.commit)
            result = self._resume_batch()
        self.assertEqual(result.returncode, 1, self.last_batch_output)
        self.outcomes(beta=merge_bisect.Outcome.SENT_BACK)
        with patch.dict("os.environ", gate_state):
            queue = land_queue.read_items()
        assert not isinstance(queue, land_queue.NoLine)
        self.assertEqual([(row["label"], row["commits"]) for row in queue],
                         [("other destination", [beta.commit]), ("other branch", [beta.commit])])

    def test_return_preserves_a_queued_row_with_a_branch_revision(self) -> None:
        beta = self.row("beta", 1)
        delta = self.row("delta", 2)
        revision = "delta-branch^{commit}"
        self.assertEqual(self.git("rev-parse", revision), delta.commit)
        kept = f"--started {shlex.quote(STARTED)} delta 2 {revision} --list-item {delta.item}\n"
        batch = self.root / "queued-batch.txt"
        _ = batch.write_text(f"beta 2 {beta.commit}\n{kept}", encoding="utf-8")
        with patch.dict("os.environ", {"GATE_STATE_DIR": self.env["GATE_STATE_DIR"]}):
            land_queue.add("queued batch", batch=str(batch), commits=[])
            with land_queue.edited() as items:
                items[-1].update(destination="example", branch="production")
        contents = f"--started {shlex.quote(STARTED)} beta 2 {beta.commit}\n{kept}"
        _ = batch.write_text(contents, encoding="utf-8")

        with self.gate(self._verdict):
            result = self.batch(beta)

        self.assertEqual(result.returncode, 1, self.last_batch_output)
        self.outcomes(beta=merge_bisect.Outcome.SENT_BACK)
        with patch.dict("os.environ", {"GATE_STATE_DIR": self.env["GATE_STATE_DIR"]}):
            queue = land_queue.read_items()
        assert not isinstance(queue, land_queue.NoLine)
        self.assertEqual(len(queue), 1, queue)
        stored, = queue
        self.assertEqual(stored["label"], "queued batch")
        self.assertEqual(Path(stored["batch"]).read_text(encoding="utf-8"), contents)


if __name__ == "__main__":
    _ = unittest.main()
