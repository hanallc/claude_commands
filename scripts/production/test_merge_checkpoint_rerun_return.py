"""A killed checkpoint resumes unfinished work using its own merge evidence."""
from __future__ import annotations

from contextlib import AbstractContextManager
from dataclasses import replace
from pathlib import Path
from typing import TextIO, Unpack, cast, final
from unittest.mock import patch
import builtins
import subprocess
import unittest

from scripts.production import (
    checkpoint_gate, checkpoint_run_test_support as group_tests, land_queue, land_runs, merge_bisect,
    merge_checkpoint, merge_group_record, production_doc, staff,
)
from scripts.production.checkpoint_run_test_support import (
    Killed, MergeGroupRerunFixture, setUpModule as setUpModule,
)
from scripts.production.merge_checkpoint_test_support import STUB


@final
class MergeGroupRerunTests(MergeGroupRerunFixture):
    def test_recovery_sends_a_return_notice_after_a_stop_before_the_print(self) -> None:
        beta = self.row("beta", 1)
        self.queue_rows(beta)
        old_print = builtins.print
        prefix = f"send beta: phase 2 ({beta.commit[:12]}). List item {beta.item}."

        def stop_before_notice(*words: object, sep: str | None = " ", end: str | None = "\n",
                               file: TextIO | None = None, flush: bool = False) -> None:
            if words and isinstance(words[0], str) and words[0].startswith(prefix):
                raise Killed()
            old_print(*words, sep=sep, end=end, file=file, flush=flush)

        with self.gate(self._verdict):
            with patch.object(builtins, "print", side_effect=stop_before_notice), self.assertRaises(Killed):
                _ = self.batch(beta)
            interrupted = self.group()
            self.assertIs(interrupted.step, merge_group_record.Step.RETURNING)
            with patch.dict("os.environ", {"GATE_STATE_DIR": self.env["GATE_STATE_DIR"]}):
                queued = land_queue.read_items()
            assert not isinstance(queued, land_queue.NoLine)
            self.assertEqual([row["commits"] for row in queued], [[beta.commit]])
            result = self.batch(beta)

        self.assertEqual(result.returncode, 1, self.last_batch_output)
        self.assertIn(f"{prefix} Red tests {group_tests.GROUP_X}.", result.stdout)
        self.assertEqual(self.group().group_id, interrupted.group_id)
        self.outcomes(beta=merge_bisect.Outcome.SENT_BACK)
        with patch.dict("os.environ", {"GATE_STATE_DIR": self.env["GATE_STATE_DIR"]}):
            self.assertEqual(land_queue.read_items(), [])

    def test_recovery_cancels_the_return_if_main_contains_the_checkpoint(self) -> None:
        beta = self.row("beta", 1)
        self.queue_rows(beta)
        prefix = f"send beta: phase 2 ({beta.commit[:12]}). List item {beta.item}."
        old_print = builtins.print

        def stop_before_notice(*words: object, sep: str | None = " ", end: str | None = "\n",
                               file: TextIO | None = None, flush: bool = False) -> None:
            if words and isinstance(words[0], str) and words[0].startswith(prefix):
                raise Killed()
            old_print(*words, sep=sep, end=end, file=file, flush=flush)

        with self.gate(self._verdict):
            with patch.object(builtins, "print", side_effect=stop_before_notice), self.assertRaises(Killed):
                _ = self.batch(beta)
            interrupted = self.group()
            self.assertIs(interrupted.step, merge_group_record.Step.RETURNING)
            intent, = interrupted.returns
            self.assertEqual(intent.receipt, "")
            _ = self.git("push", "origin", f"{beta.commit}:main")
            result = self.batch(beta)

        self.assertNotIn(prefix, result.stdout)
        self.assertEqual(result.returncode, 0, self.last_batch_output)
        recovered = self.group()
        self.assertEqual(recovered.returns, ())
        member, = recovered.members
        self.assertIs(member.outcome, merge_bisect.Outcome.MERGED)
        self.assertEqual(member.entry_receipts, (f"{beta.item} {beta.commit}",))
        self.assertEqual(self.origin_tip("production"), self.start)
        with patch.dict("os.environ", {"GATE_STATE_DIR": self.env["GATE_STATE_DIR"]}):
            self.assertTrue(land_runs.last_results()[beta.commit]["landed"])
            self.assertEqual(land_queue.read_items(), [])

    def test_recovery_retests_a_saved_return_after_main_repairs_the_failure(self) -> None:
        beta = self.row("beta", 1)
        self.queue_rows(beta)
        repair = "src/main-repair.txt"
        self.extra_markers.add(repair)

        def gate(call: group_tests.GroupGateCall) -> tuple[int, str]:
            return self._verdict(call) if repair not in call.present else self.red()

        with self.gate(gate):
            with patch.object(merge_checkpoint, "_group_land_receipt", side_effect=Killed), self.assertRaises(Killed):
                _ = self.batch(beta)
            saved = self.group()
            self.assertIs(saved.step, merge_group_record.Step.RETURNING)
            self.assertFalse(saved.returns[0].receipt)
            new_main = self.push_main_change(repair, "Repair the test.\n")
            previous_calls = len(self.gates)
            result = self.batch(beta)

        self.assertEqual(result.returncode, 0, self.last_batch_output)
        self.assertIn(frozenset({"beta", repair}), [call.present for call in self.gates[previous_calls:]])
        recovered = self.group()
        self.assertEqual(recovered.group_id, saved.group_id)
        self.assertEqual(recovered.pinned.main_commit, new_main)
        self.assertEqual(recovered.ledger[:len(saved.ledger)], saved.ledger)
        self.assertEqual(recovered.returns, ())
        self.outcomes(beta=merge_bisect.Outcome.MERGED)

    def test_recovery_tests_new_main_without_the_saved_validation_tip(self) -> None:
        alpha, beta = self.row("alpha", 1), self.row("beta", 2)
        self.push = "validate_and_push"
        self.production_doc(merge_tests_line=f"- **Merge tests:** `{group_tests.GROUP_GATE}`", change_review=self.review)
        formatted, moved = "src/formatted.txt", "src/new-main.txt"
        self.extra_markers.update((formatted, moved))
        self.executable(self.bin / "validate_and_push.sh", STUB + '''
import subprocess

changed = Path("src/formatted.txt")
changed.write_text("Formatted.\\n")
subprocess.run(["git", "add", str(changed)], check=True, timeout=TEST_HANG_GUARD_SECS)
subprocess.run(["git", "commit", "-m", "Format the part"], check=True, timeout=TEST_HANG_GUARD_SECS)
''')
        run_gate = merge_checkpoint._run_group_gate  # pyright: ignore[reportPrivateUsage]
        validation_tips: list[str] = []

        def stop_before_the_validation_gate(batch: merge_checkpoint._GroupBatch,  # pyright: ignore[reportPrivateUsage]
                                            group: merge_group_record.GroupRecord) -> merge_group_record.GroupRecord:
            refs = self.git("for-each-ref", "--format=%(refname) %(objectname)",
                            f"refs/checkpoint-groups/{group.group_id}", cwd=self.gate_checkout)
            for line in refs.splitlines():
                ref, tip = line.split()
                if "validation" in ref:
                    validation_tips.append(tip)
                    raise Killed()
            return run_gate(batch, group)

        def gate(call: group_tests.GroupGateCall) -> tuple[int, str]:
            if moved in call.present:
                return self.red(group_tests.GROUP_MAIN)
            return self._verdict(call)

        with self.gate(gate):
            with patch.object(merge_checkpoint, "_run_group_gate", side_effect=stop_before_the_validation_gate):
                with self.assertRaises(Killed):
                    _ = self.batch(alpha, beta)
            interrupted = self.group()
            self.assertIs(interrupted.step, merge_group_record.Step.GATING)
            (validation_tip,) = validation_tips
            new_main = self.push_main_change(moved, "Advance main.\n")
            previous_calls = len(self.gates)
            _ = self._resume_batch()

        recovered = self.group()
        self.assertEqual(recovered.group_id, interrupted.group_id)
        self.assertIn((new_main, frozenset({moved})),
                      [(call.commit, call.present) for call in self.gates[previous_calls:]])
        self.assertNotIn(validation_tip, {call.commit for call in self.gates[previous_calls:]})
        validation_refs = self.git("for-each-ref", "--format=%(objectname)",
                                   f"refs/checkpoint-groups/{recovered.group_id}/validation", cwd=self.gate_checkout)
        self.assertNotIn(validation_tip, validation_refs.splitlines())
        main_runs = [run for run in recovered.evidence[len(interrupted.evidence):]
                     if run.purpose is merge_bisect.Purpose.MAIN]
        # A red main runs twice before the hold. Each run of main uses the new main.
        self.assertEqual({run.commit for run in main_runs}, {new_main})
        self.assertEqual(self.origin_tip("production"), self.start)

    def test_pending_checkpoint_resumes_the_live_group_and_ledger(self) -> None:
        alpha, beta = self.row("alpha", 1), self.row("beta", 2)
        queued = self.root / "queued-batch.txt"
        contents = f"alpha 2 {alpha.commit}\nbeta 2 {beta.commit}\n"
        _ = queued.write_text(contents, encoding="utf-8")
        with patch.dict("os.environ", {"GATE_STATE_DIR": self.env["GATE_STATE_DIR"]}):
            land_queue.add("queued batch", batch=str(queued), commits=[], first=False, before=None)
            with land_queue.edited() as items:
                items[-1].update(destination="example", branch="production")
        save_outcome = merge_group_record.GroupRecord.set_outcome
        returned: list[str] = []

        def stop_after_the_first_return(group: merge_group_record.GroupRecord, row: land_queue.BatchCommit,
                                        outcome: merge_bisect.Outcome,
                                        **changes: Unpack[merge_group_record._MemberUpdate],  # pyright: ignore[reportPrivateUsage]
                                        ) -> merge_group_record.GroupRecord:
            updated = save_outcome(group, row, outcome, **changes)
            if outcome is merge_bisect.Outcome.SENT_BACK:
                returned.append(row.commit)
                raise Killed()
            return updated

        def gate(call: group_tests.GroupGateCall) -> tuple[int, str]:
            names = {"alpha": group_tests.GROUP_X, "beta": group_tests.GROUP_Y}
            return self.red(*(names[row] for row in sorted(call.present)))

        with self.gate(gate):
            with patch.object(merge_group_record.GroupRecord, "set_outcome", new=stop_after_the_first_return):
                with self.assertRaises(Killed):
                    _ = self.batch(alpha, beta)
            interrupted = self.group()
            # Each row is decided by its own runs, so either row can go back first (List 2714).
            first, = returned
            second, second_name = (beta, "beta") if first == alpha.commit else (alpha, "alpha")
            self.assertEqual({member.row.commit: member.outcome for member in interrupted.members},
                             {first: merge_bisect.Outcome.SENT_BACK, second.commit: merge_bisect.Outcome.PENDING})
            self.assertIsNone(interrupted.hold)
            with patch.dict("os.environ", {"GATE_STATE_DIR": self.env["GATE_STATE_DIR"]}):
                rows = land_queue.read_items()
            assert not isinstance(rows, land_queue.NoLine)
            row, approved = rows
            self.assertEqual(row["label"], "queued batch")
            self.assertEqual(approved["commits"], [second.commit])
            self.assertEqual(approved.get("claimed_by"), interrupted.group_id)
            self.assertEqual(Path(row["batch"]).read_text(encoding="utf-8"), contents)
            previous_calls = len(self.gates)
            result = self._resume_batch(second)

        self.assertEqual(result.returncode, 1, self.last_batch_output)
        recovered = self.group()
        self.assertEqual(recovered.group_id, interrupted.group_id)
        # The resume keeps the ledger and does not test the returned row again.
        self.assertEqual(recovered.ledger[:len(interrupted.ledger)], interrupted.ledger)
        self.assertTrue(all(call.present == frozenset({second_name}) for call in self.gates[previous_calls:]),
                        self.gates[previous_calls:])
        self.outcomes(alpha=merge_bisect.Outcome.SENT_BACK, beta=merge_bisect.Outcome.SENT_BACK)
        with patch.dict("os.environ", {"GATE_STATE_DIR": self.env["GATE_STATE_DIR"]}):
            self.assertEqual(land_queue.read_items(), [row])

    def test_group_resumes_between_two_parts_without_republishing_the_first(self) -> None:
        rows = self._three_rows()
        first_tip: list[str] = []

        def stop_between_parts(call: group_tests.GroupGateCall) -> tuple[int, str]:
            if call.main != self.start:
                first_tip.append(call.main)
                self.assertEqual(call.promoted, call.main)
                raise Killed()
            return self._verdict(call)

        with self.gate(stop_between_parts), self.assertRaises(Killed):
            _ = self.batch(*rows)
        # delta is the one green part of the first level, so it merges first. The next level on the new tip stops.
        (published,) = set(first_tip)
        one_entry, = self.entries()
        self.assertEqual(one_entry[0], rows[2].item)
        interrupted = self.group()
        with self.gate(self._verdict):
            result = self._resume_batch()
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        group = self.group()
        self.assertEqual(group.group_id, interrupted.group_id)
        delta = next(member for member in group.members if member.row.commit == rows[2].commit)
        self.assertEqual(delta.published_tip, published)
        self._check_completed(rows)

    def _retire(self, name: str) -> AbstractContextManager[object]:
        """Remove the staff row of a unit from each later read of the staff record."""
        read = staff.snapshot

        def without_unit() -> staff.StaffSnapshot:
            record = read()
            return replace(record, rows=tuple(row for row in record.rows if row.name != name))

        return patch.object(staff, "snapshot", side_effect=without_unit)

    def _run_claim(self, group_id: str) -> subprocess.CompletedProcess[str]:
        """Continue the group as land_queue.py run-group does, with the lines of all its members."""
        with patch.object(merge_checkpoint, "main", side_effect=lambda: land_queue.run_claim(group_id)):
            result = self.invoke([])
        self.last_batch_output: str = result.stdout + result.stderr
        return result

    def _refs(self, unit: str) -> tuple[str, str, str]:
        """The checkout and the branches of a unit."""
        branch = f"{unit}-branch"
        return (self.git("rev-parse", "HEAD", cwd=self.root / unit), self.git("for-each-ref", f"refs/heads/{branch}"),
                self.git("for-each-ref", f"refs/heads/{branch}", cwd=self.origin))

    def test_a_group_continues_after_the_unit_of_a_merged_member_retires(self) -> None:
        # List 5994: the unit pugsley retired after its row merged, and its open group could not continue.
        rows = self._three_rows()
        delta = rows[2]

        def stop_between_parts(call: group_tests.GroupGateCall) -> tuple[int, str]:
            if call.main != self.start:
                raise Killed()
            return self._verdict(call)

        with self.gate(stop_between_parts), self.assertRaises(Killed):
            _ = self.batch(*rows)
        interrupted = self.group()
        self.assertEqual([member.row.commit for member in interrupted.members if member.completion_receipt], [delta.commit])
        before, entry = self._refs("delta"), self.entries()
        delete, notify = merge_checkpoint.delete_landed_branch, merge_checkpoint.send_showrunner_message
        with (self._retire("delta"), self.gate(self._verdict),
              patch.object(merge_checkpoint, "delete_landed_branch", side_effect=delete) as deleted,
              patch.object(merge_checkpoint, "send_showrunner_message", side_effect=notify) as notices):
            result = self._run_claim(interrupted.group_id)
        self.assertEqual(result.returncode, 1, self.last_batch_output)
        self._check_completed(rows)
        requests = [cast(merge_checkpoint.MergeRequest, call.args[0]) for call in deleted.call_args_list]
        self.assertEqual([request.unit.name for request in requests], ["alpha"])
        messages = [cast(str, call.args[2]) for call in notices.call_args_list]
        self.assertTrue(any("alpha phase 2" in message for message in messages), messages)
        self.assertFalse(any("delta" in message for message in messages), messages)
        self.assertNotIn("send delta:", result.stdout)
        self.assertEqual(self._refs("delta"), before)
        self.assertEqual([item for item, _ in self.entries() - entry], [rows[0].item])

    def test_a_part_completes_after_the_unit_of_its_first_finished_row_retires(self) -> None:
        rows = self.row("gamma", 1), self.row("delta", 2)
        save_outcome = merge_group_record.GroupRecord.set_outcome

        def stop_after_the_first_receipt(group: merge_group_record.GroupRecord, row: land_queue.BatchCommit,
                                         outcome: merge_bisect.Outcome,
                                         **changes: Unpack[merge_group_record._MemberUpdate],  # pyright: ignore[reportPrivateUsage]
                                         ) -> merge_group_record.GroupRecord:
            _ = save_outcome(group, row, outcome, **changes)
            raise Killed()

        with self.gate(lambda _: self.red()):
            with patch.object(merge_group_record.GroupRecord, "set_outcome", new=stop_after_the_first_receipt):
                with self.assertRaises(Killed):
                    _ = self.batch(*rows)
            interrupted = self.group()
            finished, = (member.row.unit for member in interrupted.members if member.completion_receipt)
            before = self._refs(finished)
            publish = merge_checkpoint.publish_review_after_promotion
            with (self._retire(finished), patch.object(merge_checkpoint, "delete_landed_branch") as deleted,
                  patch.object(merge_checkpoint, "send_showrunner_message") as notice,
                  patch.object(merge_checkpoint, "publish_review_after_promotion", side_effect=publish) as review):
                result = self._run_claim(interrupted.group_id)
        self.assertEqual(result.returncode, 0, self.last_batch_output)
        self.outcomes(gamma=merge_bisect.Outcome.MERGED, delta=merge_bisect.Outcome.MERGED)
        deleted.assert_not_called()
        self.assertFalse(any(finished in cast(str, call.args[2]) for call in notice.call_args_list), notice.call_args_list)
        self.assertNotIn(f"send {finished}:", result.stdout)
        self.assertEqual(self._refs(finished), before)
        review.assert_called_once()

    def test_a_group_stops_when_the_unit_of_a_pending_member_retires(self) -> None:
        rows = self._three_rows()

        def stop(_: group_tests.GroupGateCall) -> tuple[int, str]:
            raise Killed()

        with self.gate(stop), self.assertRaises(Killed):
            _ = self.batch(*rows)
        interrupted = self.group()
        with self._retire("delta"), self.gate(self._verdict):
            with self.assertRaisesRegex(land_queue.Refusal, "delta: no unique staff entry"):
                _ = self._run_claim(interrupted.group_id)
        self.assertEqual(self.origin_tip(), self.start)

    def test_a_retired_unit_refuses_each_use_except_its_name(self) -> None:
        unit = merge_checkpoint.RetiredUnit.named("delta")
        self.assertEqual(unit.name, "delta")
        for use in (lambda: unit.plan, lambda: unit.worktree, lambda: unit.branch, lambda: unit.staff_id):
            with self.assertRaisesRegex(production_doc.Refusal, "^delta has no staff row"):
                _ = use()

    def test_group_completes_after_the_push_succeeds_and_promotion_fails(self) -> None:
        rows = self._three_rows()
        problem = checkpoint_gate.Stop("promote", "failed", "Fixture promotion failed.", "Retry the promotion.")
        with self.gate(self._verdict):
            with patch.object(merge_checkpoint, "promote_local_checkout", side_effect=problem):
                stopped = self.batch(*rows)
            self.assertNotEqual(stopped.returncode, 0, stopped.stdout + stopped.stderr)
            published = self.origin_tip("production")
            self.assertNotEqual(published, self.start)
            self.assertEqual(self.origin_tip(), self.start)
            recorded = self.group()
            result = self._resume_batch()
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertEqual(self.group().group_id, recorded.group_id)
        self.assertEqual(self.group().members[-1].published_tip, published)
        self.assertEqual(sum(call.commit == published for call in self.gates), 1)
        self._check_completed(rows)

    def test_foreign_merge_tip_makes_the_part_run_again(self) -> None:
        rows = self._three_rows()
        with self.gate(self._verdict):
            with patch.object(merge_checkpoint, "push_git", side_effect=Killed), self.assertRaises(Killed):
                _ = self.batch(*rows)
            interrupted = self.group()
            self.assertIs(interrupted.step, merge_group_record.Step.PUSHING)
            initial_tree = self.git("rev-parse", f"{interrupted.tip}^{{tree}}")
            foreign = self.root / "foreign"
            _ = self.git("worktree", "add", "--detach", str(foreign), self.start)
            path = "src/foreign.txt"
            self.write(foreign, path, "Independent change.\n")
            _ = self.git("add", "--", path, cwd=foreign)
            _ = self.git("commit", "-m", "Move the merge branch", cwd=foreign)
            tip = self.git("rev-parse", "HEAD", cwd=foreign)
            _ = self.git("push", "origin", "HEAD:production", cwd=foreign)
            self.extra_markers.add(path)
            previous_calls = len(self.gates)
            result = self.batch(*rows)
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertEqual(self.group().group_id, interrupted.group_id)
        self.assertEqual(self.git("merge-base", tip, self.origin_tip()), tip)
        self.assertTrue(any(call.tree != initial_tree and {"alpha", path} <= call.present
                            for call in self.gates[previous_calls:]))
        self._check_completed(rows)


if __name__ == "__main__":
    _ = unittest.main()
