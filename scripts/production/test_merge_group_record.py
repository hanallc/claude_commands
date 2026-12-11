"""Test group records with private gate state."""
from __future__ import annotations

import dataclasses
import json
import os
import signal
import subprocess
import sys
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path
from typing import cast, final, override
from unittest.mock import Mock, patch

from scripts.lib.atomic_file import write_text_atomic
from scripts.production import merge_bisect as bisect, merge_group_record
from scripts.production.land_queue import BatchCommit as Row
from scripts.production.merge_group_record import (
    Evidence, FailureItem, FailureKey, Gating, GroupRecord, Hold, HoldReason, Member, Pinned,
    Release, ResumeAction, ReturnEntry, Step, create, load,
)

_MAIN = "1" * 40
_TIP = "2" * 40
_TREE = "3" * 40
_NEW_MAIN = "4" * 40
_NEW_TIP = "5" * 40
_A = Row("alpha", "alpha-phase", "a" * 40)
_B = Row("beta", "beta-phase", "b" * 40)
_X = bisect.CommandId(".", ("verify.sh", "test", "x"))
_Y = bisect.CommandId(".", ("verify.sh", "test", "y"))
_SCOPE = frozenset({"p/src/lib.rs"})


def _member(row: Row, item: str) -> Member:
    return Member(
        row=row,
        line=f"{row.unit} {row.phase} {row.commit} --started 2026-12-09T15:00:00Z --as-built",
        item=item,
        title=f"Change from {row.unit}",
        approved_by="producer",
        approved_commit=row.commit,
        request_id=f"request-{item}",
    )


def _kill_writer(group_id: str, boundary: str) -> None:
    record = load(group_id)
    replace = os.replace

    def stop_at_replace(source: str | Path, target: str | Path) -> None:
        if boundary == "after":
            replace(source, target)
        os.kill(os.getpid(), signal.SIGKILL)

    with patch.object(os, "replace", side_effect=stop_at_replace):
        _ = record.begin(Step.GATING)


@final
class MergeGroupRecordTests(unittest.TestCase):
    groups: Path = Path()

    @override
    def setUp(self) -> None:
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.groups = root / "groups"
        _ = cast(object, self.enterContext(patch.dict(os.environ, {"GATE_STATE_DIR": str(root)})))

    def _create(self, *rows: Row) -> GroupRecord:
        members = tuple(_member(row, f"L{2467 + index}") for index, row in enumerate(rows))
        pinned = Pinned("integration", "destination", {"merge_tests": [["verify.sh", "test"]]}, _MAIN, _MAIN)
        return create(members, pinned)

    def test_a_new_group_of_the_same_first_row_in_the_same_second_gets_its_own_id(self) -> None:
        stamp = datetime(2026, 12, 10, 15, 8, 17, tzinfo=timezone.utc)
        with patch.object(merge_group_record, "datetime", Mock(wraps=datetime, now=Mock(return_value=stamp))):
            first = self._create(_A)
            second = self._create(_A, _B)
        self.assertEqual((first.group_id, second.group_id),
                         (f"g-20261210T150817-{_A.commit[:8]}", f"g-20261210T150818-{_A.commit[:8]}"))

    def test_active_groups_follow_the_claim_order_and_not_the_id_time(self) -> None:
        # Repeated claims of one first row can give an earlier group an ID time after the clock.
        stamp = datetime(2026, 12, 10, 15, 8, 17, tzinfo=timezone.utc)
        with patch.object(merge_group_record, "datetime", Mock(wraps=datetime, now=Mock(return_value=stamp))):
            earlier = self._create(_A)
        later_stamp = datetime(2026, 12, 10, 15, 8, 16, tzinfo=timezone.utc)
        with patch.object(merge_group_record, "datetime", Mock(wraps=datetime, now=Mock(return_value=later_stamp))):
            later = self._create(_B)
        self.assertLess(later.group_id[2:17], earlier.group_id[2:17])
        self.assertEqual(list(merge_group_record.active()), [earlier.group_id, later.group_id])

    def test_only_a_row_to_resolve_drops_its_saved_items(self) -> None:
        members = tuple(dataclasses.replace(_member(row, item), items=(item,))
                        for row, item in ((_A, "L5"), (_B, "L7")))
        pinned = Pinned("integration", "destination", {"merge_tests": [["verify.sh", "test"]]}, _MAIN, _MAIN)
        record = create(members, pinned)
        inputs = {_A: (f"{members[0].line} --holds 1", "L5"), _B: (members[1].line, "L7")}
        kept = record.update_member_inputs(inputs)
        self.assertEqual([member.items for member in load(kept.group_id).members], [("L5",), ("L7",)])
        changed = kept.update_member_inputs({**inputs, _A: (f"{members[0].line} --list-item L6", "L6")}, resolve={_A})
        self.assertEqual([member.items for member in load(changed.group_id).members], [(), ("L7",)])

    def test_create_saves_the_approved_invocations_and_pinned_inputs(self) -> None:
        before = datetime.now(timezone.utc)
        record = self._create(_A, _B)
        timestamp = datetime.strptime(record.group_id[2:17], "%Y%m%dT%H%M%S").replace(tzinfo=timezone.utc)
        self.assertLessEqual(before.replace(microsecond=0), timestamp)
        self.assertLessEqual(timestamp, datetime.now(timezone.utc))
        self.assertEqual(record.group_id, f"g-{timestamp:%Y%m%dT%H%M%S}-{_A.commit[:8]}")
        self.assertEqual(list(self.groups.glob("*.json")), [self.groups / f"{record.group_id}.json"])
        saved = load(record.group_id)
        self.assertEqual(saved.step, Step.CLAIMED)
        self.assertEqual(saved.resume_action(), ResumeAction.START_GATE)
        self.assertEqual(saved.members, (_member(_A, "L2467"), _member(_B, "L2468")))
        self.assertEqual(saved.pinned, record.pinned)
        self.assertEqual(saved.base_commit, _MAIN)
        self.assertEqual((saved.counts.changes, saved.counts.active, saved.counts.merged,
                          saved.counts.sent_back, saved.counts.pending), (2, 0, 0, 0, 2))

    def test_load_accepts_a_member_without_a_request_id(self) -> None:
        record = self._create(_A)
        path = self.groups / f"{record.group_id}.json"
        original = path.read_text(encoding="utf-8")
        old = original.replace(', "request_id": "request-L2467"', "")
        self.assertNotEqual(old, original)
        _ = path.write_text(old, encoding="utf-8")

        member, = load(record.group_id).members

        self.assertEqual(member.request_id, "")

    def test_create_claims_both_rows_with_the_same_commit(self) -> None:
        duplicate = Row(_B.unit, _B.phase, _A.commit)
        record = self._create(_A, duplicate)
        self.assertEqual(record.counts.changes, 2)
        saved = load(record.begin(Step.GATING).group_id)
        assert isinstance(saved.progress, Gating)
        self.assertEqual(saved.progress.run.rows, (_A.commit,))
        green = bisect.GateResult(_TIP, _TREE, (_X,), {_X: bisect.PASSED})
        plan = saved.start_plan(green)
        published = load(saved.update(plan=plan).group_id)
        action = self._action(published)
        assert isinstance(action, bisect.Publish)
        self.assertEqual(action.rows, (_A.commit,))
        members = published.members_for_run_rows(action.rows)
        self.assertEqual([member.row for member in members], [_A, duplicate])
        for member in members:
            published = published.set_outcome(member.row, bisect.Outcome.MERGED, published_tip=action.commit,
                                              entry_receipts=(member.item,))
        done = load(published.group_id)
        self.assertEqual(done.counts.merged, 2)
        self.assertEqual([member.entry_receipts for member in done.members], [("L2467",), ("L2468",)])

    def test_each_tip_step_resumes_from_the_saved_tip(self) -> None:
        record = self._create(_A, _B)
        record = record.set_outcome(_A, bisect.Outcome.MERGED, published_tip=_TIP, entry_receipts=("entry-A",),
                                    completion_receipt="completion-A")
        record = record.set_outcome(_B, bisect.Outcome.PENDING, entry_receipts=("entry-B",))
        for step, action in (
            (Step.ADDING_ENTRIES, ResumeAction.ADD_ENTRIES),
            (Step.PUSHING, ResumeAction.CHECK_PUSH),
            (Step.PUSHED, ResumeAction.PROMOTE),
            (Step.PROMOTING, ResumeAction.PROMOTE),
            (Step.PROMOTED, ResumeAction.COMPLETE),
            (Step.COMPLETING, ResumeAction.COMPLETE),
        ):
            with self.subTest(step=step):
                _ = record.begin(step, tip=_TIP)
                record = load(record.group_id)
                self.assertEqual(record.step, step)
                self.assertEqual(record.tip, _TIP)
                self.assertEqual(record.resume_action(), action)
                self.assertEqual([member.entry_receipts for member in record.members], [("entry-A",), ("entry-B",)])
                self.assertEqual([member.row for member in record.members if not member.completion_receipt], [_B])
                if step is Step.PUSHING:
                    self.assertEqual(record.resume_action(tip_pushed=True), ResumeAction.MARK_PUSHED)
                    self.assertEqual(record.resume_action(tip_pushed=False), ResumeAction.REMOVE_ENTRIES_AND_REGATE)

    def test_gate_recovery_uses_ledger_verdicts_for_the_prepared_tree(self) -> None:
        partial = bisect.GateResult(_TIP, _TREE, (_X, _Y),
                                    {_X: bisect.PASSED, _Y: bisect.NoVerdict("Runner unavailable.")})
        record = self._start_plan(self._create(_A), partial)
        subset = f"{record.group_id}/s1"
        self.assertEqual(record.subset_id, subset)
        saved = load(record.resume_plan(_MAIN, _MAIN, _SCOPE).group_id)
        self.assertEqual(saved.subset_id, f"{record.group_id}/s2")
        self.assertEqual(saved.ledger[0].run_id, subset)
        self.assertEqual(saved.resume_action(), ResumeAction.RUN_GATE)
        self.assertEqual(saved.resume_action(tree=_TREE, commands=(_X,)), ResumeAction.USE_GATE_RESULT)
        self.assertEqual(saved.resume_action(tree=_TREE, commands=(_X, _Y)), ResumeAction.RUN_GATE)
        self.assertEqual(saved.resume_action(tree=_NEW_TIP, commands=(_X,)), ResumeAction.RUN_GATE)

    def test_selector_stop_with_a_known_tree_and_no_commands_has_no_cached_verdict(self) -> None:
        record = self._create(_A).begin(Step.GATING)
        stopped = bisect.GateResult(_TIP, _TREE, (), {}, no_verdict=bisect.NoVerdict("Selector stopped."))
        evidence = Evidence(record.subset_id, _MAIN, bisect.Purpose.BISECT, stopped)
        saved = load(record.update(evidence=(evidence,)).group_id)
        self.assertEqual(saved.ledger, ())
        self.assertEqual(saved.resume_action(), ResumeAction.RUN_GATE)
        self.assertEqual(saved.resume_action(tree=_TREE, commands=()), ResumeAction.RUN_GATE)
        plan = bisect.start((_A.commit,), {}, _MAIN, _SCOPE, stopped, group_id=saved.group_id)
        self.assertIs(plan.hold, bisect.Hold.HELD)
        self.assertEqual(load(saved.update(plan=plan).group_id).resume_action(), ResumeAction.CONTINUE_PLAN)

    def test_gate_recovery_follows_the_plan_after_a_saved_conflict(self) -> None:
        record = self._create(_A, _B).begin(Step.GATING)
        conflict = bisect.MergeConflict(_MAIN, (_A.commit, _B.commit), _B.commit)
        plan = bisect.start((_A.commit, _B.commit), {}, _MAIN, _SCOPE, conflict, group_id=record.group_id)
        saved = load(record.update(plan=plan).group_id)
        self.assertEqual(saved.resume_action(), ResumeAction.CONTINUE_PLAN)
        self.assertEqual(self._action(saved), bisect.Run(bisect.Purpose.MAIN, _MAIN, ()))

    def test_initial_gate_saves_ancestors_before_descendants_for_conflict_recovery(self) -> None:
        contains = {_B.commit: frozenset({_A.commit})}
        record = self._create(_B, _A).begin(Step.GATING, contains=contains)
        saved = load(record.group_id)
        self.assertEqual(saved.members[0].row, _B)
        assert isinstance(saved.progress, Gating)
        rows = saved.progress.run.rows
        self.assertEqual(rows, (_A.commit, _B.commit))
        conflict = bisect.MergeConflict(saved.progress.run.base_commit, rows, _B.commit)
        plan = bisect.start((_B.commit, _A.commit), contains, _MAIN, _SCOPE, conflict, group_id=saved.group_id)
        recovered = load(saved.update(plan=plan).group_id)
        self.assertEqual(recovered.conflicts, (conflict,))
        self.assertEqual(recovered.resume_action(), ResumeAction.CONTINUE_PLAN)

    def test_interrupted_gate_reuses_its_id_for_evidence_and_the_ledger(self) -> None:
        record = self._create(_A).begin(Step.GATING)
        saved = load(record.group_id)
        self.assertEqual(saved.resume_action(), ResumeAction.RUN_GATE)
        retry = saved.begin(Step.GATING)
        self.assertEqual(retry.subset_id, record.subset_id)
        gate = bisect.GateResult(_TIP, _TREE, (_X,), {_X: bisect.PASSED}, frozenset({(_X, "X")}))
        plan = bisect.start((_A.commit,), {}, _MAIN, _SCOPE, gate, group_id=retry.group_id)
        evidence = Evidence(retry.subset_id, _MAIN, bisect.Purpose.BISECT, gate)
        saved = load(retry.update(plan=plan, evidence=(evidence,)).group_id)
        self.assertEqual(saved.ledger[0].run_id, evidence.subset_id)
        key = FailureKey(evidence.subset_id, _TREE, _X, "X")
        self.assertEqual(saved.missing_failure_items, {key})
        published = saved.begin(Step.ADDING_ENTRIES, tip=_TIP, failure_items=(FailureItem(key, "L2501"),))
        self.assertEqual(published.missing_failure_items, frozenset())

    def test_retry_after_incomplete_evidence_before_the_plan_needs_one_receipt(self) -> None:
        record = self._create(_A).begin(Step.GATING)
        partial = bisect.GateResult(_TIP, _TREE, (_X,), {_X: bisect.NoVerdict("Runner unavailable.")})
        incomplete = Evidence(record.subset_id, _MAIN, bisect.Purpose.BISECT, partial)
        saved = load(record.update(evidence=(incomplete,)).group_id)
        self.assertIsNone(saved.plan)
        self.assertEqual(saved.resume_action(), ResumeAction.RUN_GATE)
        retry = saved.begin(Step.GATING)
        result = bisect.GateResult(_TIP, _TREE, (_X,), {_X: bisect.PASSED}, frozenset({(_X, "X")}))
        plan = bisect.start((_A.commit,), {}, _MAIN, _SCOPE, result, group_id=retry.group_id)
        evidence = Evidence(retry.subset_id, _MAIN, bisect.Purpose.BISECT, result)
        retried = load(retry.update(plan=plan, evidence=(incomplete, evidence)).group_id)
        self.assertEqual(retried.ledger[0].run_id, evidence.subset_id)
        self.assertNotEqual(evidence.subset_id, incomplete.subset_id)
        self.assertEqual(retried.next_subset_id, f"{record.group_id}/s3")
        key = FailureKey(retried.ledger[0].run_id, _TREE, _X, "X")
        self.assertEqual(retried.missing_failure_items, {key})
        ready = retried.begin(Step.ADDING_ENTRIES, tip=_TIP, failure_items=(FailureItem(key, "L2501"),))
        self.assertFalse(ready.missing_failure_items)

    def test_retry_keeps_the_failed_command_from_evidence_saved_before_the_plan(self) -> None:
        record = self._create(_A).begin(Step.GATING)
        failed = bisect.Failed(frozenset({"X"}))
        partial = bisect.GateResult(_TIP, _TREE, (_X, _Y), {_X: failed, _Y: bisect.NoVerdict("Runner unavailable.")})
        incomplete = Evidence(record.subset_id, _MAIN, bisect.Purpose.BISECT, partial)
        saved = load(record.update(evidence=(incomplete,)).group_id)
        self.assertEqual([(entry.command, entry.attempt, entry.result) for entry in saved.ledger], [(_X, 1, failed)])
        self.assertEqual(saved.resume_action(), ResumeAction.RUN_GATE)

        retry = saved.begin(Step.GATING)
        green = bisect.GateResult(_TIP, _TREE, (_X, _Y), {_X: bisect.PASSED, _Y: bisect.PASSED})
        plan = bisect.start((_A.commit,), {}, _MAIN, _SCOPE, green, group_id=retry.group_id)
        evidence = Evidence(retry.subset_id, _MAIN, bisect.Purpose.BISECT, green)
        retried = load(retry.update(plan=plan, evidence=(incomplete, evidence)).group_id)
        self.assertEqual([(entry.command, entry.attempt, entry.result) for entry in retried.ledger],
                         [(_X, 1, failed), (_X, 2, bisect.PASSED), (_Y, 1, bisect.PASSED)])
        assert retried.plan is not None
        self.assertEqual(retried.plan.ledger, retried.ledger)
        self.assertEqual(self._action(retried), bisect.Publish((_A.commit,), _TIP))
        key = FailureKey(incomplete.subset_id, _TREE, _X, "X")
        self.assertEqual(retried.missing_failure_items, {key})
        with self.assertRaisesRegex(ValueError, "required failure receipts"):
            _ = retried.begin(Step.ADDING_ENTRIES, tip=_TIP)
        receipt = FailureItem(key, "L2501")
        ready = retried.begin(Step.ADDING_ENTRIES, tip=_TIP, failure_items=(receipt,))
        self.assertEqual(load(ready.group_id).failure_items, (receipt,))

    def test_two_red_gates_before_the_plan_need_separate_receipts(self) -> None:
        record = self._create(_A).begin(Step.GATING)
        red = bisect.GateResult(_TIP, _TREE, (_X,), {_X: bisect.Failed(frozenset({"X"}))})
        first = Evidence(record.subset_id, _MAIN, bisect.Purpose.BISECT, red)
        saved = load(record.update(evidence=(first,)).group_id)
        retry = saved.begin(Step.GATING)
        second = Evidence(retry.subset_id, _MAIN, bisect.Purpose.BISECT, red)
        saved = load(retry.update(evidence=(first, second)).group_id)
        self.assertIsNone(saved.plan)
        self.assertEqual([gate.subset_id for gate in saved.evidence], [f"{saved.group_id}/s1", f"{saved.group_id}/s2"])
        self.assertEqual([(entry.run_id, entry.attempt) for entry in saved.ledger],
                         [(first.subset_id, 1), (second.subset_id, 2)])

        keys = [FailureKey(gate.subset_id, _TREE, _X, "X") for gate in saved.evidence]
        receipts = tuple(FailureItem(key, f"L{2501 + index}") for index, key in enumerate(keys))
        with self.assertRaisesRegex(ValueError, "required failure receipts"):
            _ = saved.begin(Step.DONE, failure_items=receipts[:1])
        planned = load(saved.update(plan=saved.start_plan(red)).group_id)
        self.assertEqual(planned.ledger, saved.ledger)
        self.assertEqual(planned.next_subset_id, f"{saved.group_id}/s3")
        with self.assertRaisesRegex(ValueError, "required failure receipts"):
            _ = planned.update(failure_items=receipts[:1]).close()
        done = load(saved.group_id).begin(Step.DONE, failure_items=receipts)
        self.assertEqual(load(done.group_id).step, Step.DONE)

    def test_ledger_only_gate_reserves_its_id_and_needs_its_own_receipt(self) -> None:
        record = self._create(_A).begin(Step.GATING)
        failed = bisect.Failed(frozenset({"X"}))
        first = bisect.LedgerEntry(record.subset_id, bisect.Purpose.BISECT, (_A.commit,), _MAIN, _MAIN,
                                  _TIP, _TREE, _X, 1, failed)
        saved = load(record.update(ledger=(first,)).group_id)
        self.assertEqual(saved.evidence, ())
        second_id = f"{saved.group_id}/s2"
        self.assertEqual(saved.next_subset_id, second_id)
        retry = saved.begin(Step.GATING, subset_id=second_id)
        result = bisect.GateResult(_TIP, _TREE, (_X,), {_X: failed})
        second = Evidence(retry.subset_id, _MAIN, bisect.Purpose.BISECT, result)
        saved = load(retry.update(plan=retry.start_plan(result), evidence=(second,)).group_id)
        self.assertEqual([(entry.run_id, entry.attempt) for entry in saved.ledger], [(first.run_id, 1), (second_id, 2)])
        self.assertEqual(saved.next_subset_id, f"{saved.group_id}/s3")

        first_receipt = FailureItem(FailureKey(first.run_id, _TREE, _X, "X"), "L2501")
        second_receipt = FailureItem(FailureKey(second_id, _TREE, _X, "X"), "L2502")
        with self.assertRaisesRegex(ValueError, "required failure receipts"):
            _ = saved.begin(Step.DONE, failure_items=(first_receipt,))
        with self.assertRaisesRegex(ValueError, "required failure receipts"):
            _ = saved.begin(Step.DONE, failure_items=(second_receipt,))
        done = saved.begin(Step.DONE, failure_items=(first_receipt, second_receipt))
        self.assertEqual(load(done.group_id).step, Step.DONE)

    def test_each_write_refuses_a_stale_revision(self) -> None:
        stale = self._create(_A)
        pushed = stale.begin(Step.PUSHED, tip=_TIP)
        for write in (lambda: stale.begin(Step.GATING), lambda: stale.update(active=(_A,)),
                      lambda: stale.set_outcome(_A, bisect.Outcome.MERGED), stale.close):
            with self.assertRaisesRegex(ValueError, "Load the current group record"):
                _ = write()
        self.assertEqual(load(pushed.group_id), pushed)

    def test_load_refuses_gate_without_subset_id(self) -> None:
        record = self._create(_A).begin(Step.GATING)
        path = self.groups / f"{record.group_id}.json"
        data = cast(dict[str, object], json.loads(path.read_text(encoding="utf-8")))
        data["subset_id"] = ""
        _ = path.write_text(json.dumps(data), encoding="utf-8")
        with self.assertRaisesRegex(ValueError, "action inputs"):
            _ = load(record.group_id)

    def test_returning_recovers_the_rows_with_missing_receipts(self) -> None:
        record = self._create(_A, _B)
        returned = ReturnEntry(_A, "L2467", ("X",), "first.log", "2026-12-09T15:01:00Z", receipt="return-A")
        pending = ReturnEntry(_B, "L2468", ("Y",), "second.log", "2026-12-09T15:02:00Z")
        _ = record.begin(Step.RETURNING, row=_B, returns=(returned, pending), active=(_A, _A, _B))
        saved = load(record.group_id)
        self.assertEqual(saved.step, Step.RETURNING)
        self.assertEqual(saved.row, _B)
        self.assertEqual(saved.resume_action(), ResumeAction.RETURN)
        self.assertEqual(saved.returns, (returned, pending))
        self.assertEqual([entry.row for entry in saved.returns if not entry.receipt], [_B])
        self.assertEqual(saved.counts.active, 2)

        saved = saved.set_outcome(_B, bisect.Outcome.SENT_BACK, failures=("Y",), log="second.log")
        self.assertEqual(load(saved.group_id).members[1], saved.members[1])
        self.assertEqual((saved.counts.active, saved.counts.sent_back, saved.counts.pending), (1, 1, 1))

    def test_plan_round_trip_keeps_ancestry_and_conflicts(self) -> None:
        record = self._create(_A, _B)
        contains: dict[str, frozenset[str]] = {_A.commit: frozenset(), _B.commit: frozenset({_A.commit})}
        conflict = bisect.MergeConflict(_TIP, (_A.commit, _B.commit), _B.commit)
        plan = bisect.start((_A.commit, _B.commit), contains, _MAIN, _SCOPE, conflict,
                            base_commit=_TIP, group_id=record.group_id)
        _ = record.update(plan=plan)
        saved = load(record.group_id)
        self.assertEqual(saved.plan, plan)
        self.assertEqual(saved.contains, contains)
        self.assertEqual(saved.conflicts, (conflict,))
        self.assertEqual(saved.scope, _SCOPE)
        assert saved.plan is not None
        self.assertEqual(bisect.next_action(saved.plan), bisect.Run(bisect.Purpose.MAIN, _MAIN, ()))

    def test_killed_writer_leaves_a_complete_old_or_new_record(self) -> None:
        record = self._create(_A)
        path = self.groups / f"{record.group_id}.json"
        old = path.read_bytes()
        for boundary in ("before", "after"):
            with self.subTest(boundary=boundary):
                result = subprocess.run(
                    [sys.executable, "-m", "scripts.production.test_merge_group_record", record.group_id, boundary],
                    cwd=Path(__file__).resolve().parents[2],
                    capture_output=True, text=True, check=False, timeout=10,
                )
                self.assertEqual(result.returncode, -signal.SIGKILL, result.stderr)
                saved = load(record.group_id)
                if boundary == "before":
                    self.assertEqual(path.read_bytes(), old)
                    self.assertEqual(saved, record)
                else:
                    self.assertNotEqual(path.read_bytes(), old)
                    self.assertEqual(saved.step, Step.GATING)
                    self.assertEqual(saved.subset_id, f"{record.group_id}/s1")
                    self.assertEqual(saved.members, record.members)
                    self.assertEqual(saved.pinned, record.pinned)

    def _start_plan(self, record: GroupRecord, result: bisect.GateResult, *, subset_run_limit: int = 30) -> GroupRecord:
        record = record.begin(Step.GATING)
        rows = tuple(member.row.commit for member in record.members)
        plan = bisect.start(rows, {}, _MAIN, _SCOPE, result, group_id=record.group_id, subset_run_limit=subset_run_limit)
        evidence = Evidence(record.subset_id, _MAIN, bisect.Purpose.BISECT, result)
        return record.update(plan=plan, evidence=(evidence,))

    def _gate(self, record: GroupRecord, run: bisect.Run, result: bisect.GateResult) -> GroupRecord:
        plan = record.plan
        assert plan is not None
        record = record.begin(Step.GATING)
        self.assertEqual(record.subset_id, bisect.next_run_id(plan))
        evidence = Evidence(record.subset_id, run.base_commit, run.purpose, result)
        return record.update(plan=bisect.observe(plan, run, result), evidence=(*record.evidence, evidence))

    def _action(self, record: GroupRecord) -> bisect.Run | bisect.Publish | None:
        assert record.plan is not None
        return bisect.next_action(record.plan)

    def test_complete_on_main_merges_the_row_and_keeps_the_rest_pending(self) -> None:
        red = bisect.GateResult(_TIP, _TREE, (_X,), {_X: bisect.Failed(frozenset({"X"}))})
        record = self._start_plan(self._create(_A, _B), red).begin(Step.PLANNING)

        saved = load(record.complete_on_main(frozenset({_B}), _NEW_MAIN).group_id)

        self.assertEqual([(member.outcome, member.published_tip) for member in saved.members],
                         [(bisect.Outcome.PENDING, ""), (bisect.Outcome.MERGED, _NEW_MAIN)])
        assert saved.plan is not None
        self.assertIn(bisect.RowResult(_B.commit, bisect.Outcome.MERGED), saved.plan.decided)
        self.assertEqual(self._action(saved), bisect.Run(bisect.Purpose.BISECT, _MAIN, (_A.commit,)))
        self.assertIs(saved.step, Step.PLANNING)

    def test_complete_on_main_of_every_row_ends_the_plan(self) -> None:
        red = bisect.GateResult(_TIP, _TREE, (_X,), {_X: bisect.Failed(frozenset({"X"}))})
        record = self._start_plan(self._create(_A, _B), red).begin(Step.PLANNING)

        saved = load(record.complete_on_main(frozenset({_A, _B}), _NEW_MAIN).group_id)

        self.assertEqual(saved.counts.pending, 0)
        self.assertIsNone(self._action(saved))

    def test_held_input_refusal_needs_a_saved_no_verdict_hold(self) -> None:
        red = bisect.GateResult(_TIP, _TREE, (_X,), {_X: bisect.Failed(frozenset({"X"}))})
        record = self._start_plan(self._create(_A, _B), red)
        self.assertIsNone(record.held_input_refusal())
        held = record.update(hold=Hold(HoldReason.FILING_FAILED, (), Release.RESEND))
        self.assertIsNone(held.held_input_refusal())

    def test_recovery_observes_a_saved_main_failure_once_before_retrying(self) -> None:
        red = bisect.GateResult(_TIP, _TREE, (_X,), {_X: bisect.Failed(frozenset({"X"}))})
        record = self._start_plan(self._create(_A), red).begin(Step.GATING)
        main = bisect.Run(bisect.Purpose.MAIN, _MAIN, ())
        failed = bisect.GateResult(_MAIN, _MAIN, (_X,), {_X: bisect.Failed(frozenset({"X"}))})
        evidence = Evidence(record.subset_id, _MAIN, bisect.Purpose.MAIN, failed)
        saved = load(record.update(evidence=(*record.evidence, evidence)).group_id)
        self.assertEqual(saved.resume_action(), ResumeAction.USE_GATE_RESULT)
        self.assertEqual([entry.attempt for entry in saved.ledger if entry.tree == _MAIN], [1])

        assert saved.plan is not None
        observed = load(saved.update(plan=bisect.observe(saved.plan, main, evidence.result)).group_id)
        assert observed.plan is not None
        self.assertIsNone(observed.plan.hold)
        self.assertEqual(self._action(observed), main)
        self.assertEqual(observed.resume_action(), ResumeAction.CONTINUE_PLAN)
        self.assertEqual([entry.attempt for entry in observed.ledger if entry.tree == _MAIN], [1])
        retry = observed.begin(Step.GATING)
        self.assertNotEqual(retry.subset_id, evidence.subset_id)
        self.assertEqual(retry.resume_action(), ResumeAction.RUN_GATE)
        retried = load(retry.update(plan=bisect.observe(observed.plan, main, failed)).group_id)
        assert retried.plan is not None
        self.assertIs(retried.plan.hold, bisect.Hold.MAIN_RED)
        self.assertEqual([entry.attempt for entry in retried.ledger if entry.tree == _MAIN], [1, 2])

    def test_retry_saves_under_the_requested_id_after_a_partial_planned_gate(self) -> None:
        failed = bisect.Failed(frozenset({"X"}))
        red = bisect.GateResult(_TIP, _TREE, (_X,), {_X: failed})
        record = self._start_plan(self._create(_A), red).begin(Step.GATING)
        main = bisect.Run(bisect.Purpose.MAIN, _MAIN, ())
        partial = bisect.GateResult(_MAIN, _MAIN, (_X, _Y),
                                    {_X: failed, _Y: bisect.NoVerdict("Runner unavailable.")})
        first = Evidence(record.subset_id, _MAIN, main.purpose, partial)
        saved = load(record.update(evidence=(*record.evidence, first)).group_id)
        self.assertEqual(saved.resume_action(), ResumeAction.RUN_GATE)
        retry_id = f"{saved.group_id}/s3"
        self.assertEqual(saved.next_subset_id, retry_id)
        retry = load(saved.begin(Step.GATING, subset_id=retry_id).group_id)
        assert retry.plan is not None
        self.assertEqual(retry.subset_id, bisect.next_run_id(retry.plan))
        self.assertEqual(self._action(retry), main)
        green = bisect.GateResult(_MAIN, _MAIN, (_X, _Y), {_X: bisect.PASSED, _Y: bisect.PASSED})
        second = Evidence(retry.subset_id, _MAIN, main.purpose, green)
        saved = load(retry.update(plan=bisect.observe(retry.plan, main, green), evidence=(*retry.evidence, second)).group_id)
        self.assertEqual(saved.evidence[-2:], (first, second))
        self.assertEqual([(entry.run_id, entry.command, entry.attempt) for entry in saved.ledger if entry.tree == _MAIN],
                         [(first.subset_id, _X, 1), (retry_id, _X, 2), (retry_id, _Y, 1)])
        self.assertEqual(saved.next_subset_id, f"{saved.group_id}/s4")

    def test_main_move_after_filing_hold_runs_main_even_when_the_tree_matches(self) -> None:
        red = bisect.GateResult(_TIP, _TREE, (_X,), {_X: bisect.Failed(frozenset({"X"}))})
        record = self._start_plan(self._create(_A), red)
        main_tree = "6" * 40
        record = self._gate(record, bisect.Run(bisect.Purpose.MAIN, _MAIN, ()),
                            bisect.GateResult(_MAIN, main_tree, (_X,), {_X: bisect.PASSED}))
        hold = Hold(HoldReason.FILING_FAILED, (), Release.RESEND)
        saved = load(record.update(hold=hold).group_id)
        resumed = load(saved.resume_plan(_NEW_MAIN, _NEW_TIP, _SCOPE).group_id)
        new_main = bisect.Run(bisect.Purpose.MAIN, _NEW_MAIN, ())
        self.assertEqual(self._action(resumed), new_main)
        self.assertEqual(resumed.resume_action(tree=main_tree, commands=(_X,)), ResumeAction.RUN_GATE)
        result = bisect.GateResult(_NEW_MAIN, main_tree, (_X,), {_X: bisect.PASSED})
        saved = self._gate(resumed, new_main, result)
        self.assertEqual([(entry.main, entry.commit) for entry in saved.ledger if entry.tree == main_tree],
                         [(_MAIN, _MAIN), (_NEW_MAIN, _NEW_MAIN)])

    def test_foreign_move_keeps_ledger_and_requires_a_gate_on_the_new_tip(self) -> None:
        red = bisect.GateResult(_TIP, _TREE, (_X,), {_X: bisect.Failed(frozenset({"X"}))})
        record = self._start_plan(self._create(_A, _B), red)
        record = self._gate(record, bisect.Run(bisect.Purpose.MAIN, _MAIN, ()),
                            bisect.GateResult(_MAIN, "6" * 40, (_X,), {_X: bisect.PASSED}))
        record = self._gate(record, bisect.Run(bisect.Purpose.BISECT, _MAIN, (_A.commit,)),
                            bisect.GateResult(_A.commit, "7" * 40, (_X,), {_X: bisect.PASSED}))
        first = self._action(record)
        plan = record.plan
        assert isinstance(first, bisect.Publish) and plan is not None
        self.assertEqual(first.rows, (_A.commit,))
        record = record.set_outcome(_A, bisect.Outcome.MERGED, published_tip=first.commit)
        record = record.update(plan=bisect.published(plan, first, first.commit))
        record = self._gate(record, bisect.Run(bisect.Purpose.BISECT, first.commit, (_B.commit,)),
                            bisect.GateResult(_B.commit, "8" * 40, (_X,), {_X: bisect.PASSED}))
        self.assertEqual(self._action(record), bisect.Publish((_B.commit,), _B.commit))
        _ = record.begin(Step.PUSHING, tip=_B.commit)

        saved = load(record.group_id)
        self.assertEqual(saved.resume_action(tip_pushed=False), ResumeAction.REMOVE_ENTRIES_AND_REGATE)
        scope = _SCOPE | {"q/src/lib.rs"}
        _ = saved.resume_plan(_NEW_MAIN, _NEW_TIP, scope)
        resumed = load(saved.group_id)
        self.assertEqual(resumed.ledger, saved.ledger)
        self.assertEqual(resumed.evidence, saved.evidence)
        self.assertEqual(resumed.base_commit, _NEW_TIP)
        self.assertEqual(resumed.pinned.main_commit, _NEW_MAIN)
        self.assertEqual(resumed.pinned.start_tip, _MAIN)
        self.assertEqual(resumed.scope, scope)
        self.assertEqual([member.outcome for member in resumed.members], [bisect.Outcome.MERGED, bisect.Outcome.PENDING])

        main = bisect.Run(bisect.Purpose.MAIN, _NEW_MAIN, ())
        self.assertEqual(self._action(resumed), main)
        resumed = self._gate(resumed, main, bisect.GateResult(_NEW_MAIN, "9" * 40, (_X,), {_X: bisect.PASSED}))
        self.assertEqual(self._action(resumed), bisect.Run(bisect.Purpose.CONFIRM_TIP, _NEW_TIP, (_B.commit,)))

    def test_main_move_replaces_the_failed_entry_step_in_one_write(self) -> None:
        green = bisect.GateResult(_TIP, _TREE, (_X,), {_X: bisect.PASSED})
        record = self._start_plan(self._create(_A), green)
        hold = Hold(HoldReason.ENTRY_FAILED, (), Release.RESEND)
        failed = record.begin(Step.ADDING_ENTRIES, tip=_TIP, hold=hold)
        self.assertEqual(failed.resume_action(), ResumeAction.ADD_ENTRIES)
        scope = _SCOPE | {"q/src/lib.rs"}
        with patch.object(merge_group_record, "write_text_atomic", wraps=write_text_atomic) as write:
            _ = failed.resume_plan(_NEW_MAIN, _NEW_TIP, scope)
            write.assert_called_once()
        saved = load(record.group_id)
        main = bisect.Run(bisect.Purpose.MAIN, _NEW_MAIN, ())
        self.assertEqual(saved.progress, Gating(f"{saved.group_id}/s2", main))
        self.assertEqual(self._action(saved), main)
        self.assertEqual((saved.pinned.main_commit, saved.base_commit, saved.scope), (_NEW_MAIN, _NEW_TIP, scope))
        self.assertEqual(saved.tip, "")
        self.assertIsNone(saved.hold)
        self.assertEqual(saved.resume_action(), ResumeAction.RUN_GATE)

    def test_unchanged_base_resumes_the_saved_subset_search(self) -> None:
        row_c = Row("gamma", "gamma-phase", "c" * 40)
        row_d = Row("delta", "delta-phase", "d" * 40)
        red = {_X: bisect.Failed(frozenset({"X"}))}
        record = self._start_plan(self._create(_A, _B, row_c, row_d),
                                  bisect.GateResult(_TIP, _TREE, (_X,), red), subset_run_limit=1)
        for _ in range(16):
            run = self._action(record)
            if run is None:
                break
            assert isinstance(run, bisect.Run)
            tip = "-".join(run.rows) or _MAIN
            result = bisect.GateResult(tip, tip, (_X,), red if run.rows else {_X: bisect.PASSED})
            record = self._gate(record, run, result)
        plan = record.plan
        assert plan is not None
        self.assertIs(plan.hold, bisect.Hold.SEARCH_LIMIT)
        self.assertEqual(plan.search.runs_used, 1)
        hold = Hold(HoldReason.SEARCH_LIMIT, (), Release.RESUME_GROUP, plan.search)
        saved = load(record.update(hold=hold).group_id)
        expected = bisect.resume_search(plan, _MAIN, _MAIN)
        next_run = bisect.next_action(expected)
        assert isinstance(next_run, bisect.Run)
        self.assertIs(next_run.purpose, bisect.Purpose.SUBSET)
        resumed = load(saved.resume_plan(_MAIN, _MAIN, _SCOPE).group_id)
        self.assertEqual(resumed.plan, expected)
        self.assertEqual(resumed.progress, Gating(bisect.next_run_id(plan), next_run))
        self.assertEqual(resumed.ledger, saved.ledger)
        self.assertIsNone(resumed.hold)

    def test_saved_partial_subset_uses_the_only_search_run(self) -> None:
        row_c = Row("gamma", "gamma-phase", "c" * 40)
        row_d = Row("delta", "delta-phase", "d" * 40)
        failed = bisect.Failed(frozenset({"X"}))
        red = bisect.GateResult(_TIP, _TREE, (_X,), {_X: failed})
        record = self._start_plan(self._create(_A, _B, row_c, row_d), red, subset_run_limit=1)
        for _ in range(16):
            run = self._action(record)
            assert isinstance(run, bisect.Run)
            if run.purpose is bisect.Purpose.SUBSET:
                break
            tip = "-".join(run.rows) or _MAIN
            result = bisect.GateResult(tip, tip, (_X,), {_X: failed if run.rows else bisect.PASSED})
            record = self._gate(record, run, result)
        else:
            self.fail("The plan did not request a subset gate.")

        record = record.begin(Step.GATING)
        tip = "-".join(run.rows)
        partial = bisect.GateResult(tip, tip, (_X, _Y), {_X: failed, _Y: bisect.NoVerdict("Runner unavailable.")})
        evidence = Evidence(record.subset_id, run.base_commit, run.purpose, partial)
        saved = load(record.update(evidence=(*record.evidence, evidence)).group_id)
        assert saved.plan is not None
        self.assertEqual(saved.plan.search.runs_used, 1)
        self.assertIs(saved.plan.stop, bisect.Hold.SEARCH_LIMIT)
        self.assertIsNone(self._action(saved))
        self.assertEqual(saved.resume_action(), ResumeAction.CONTINUE_PLAN)
        self.assertEqual(saved.evidence[-1], evidence)
        with self.assertRaisesRegex(ValueError, "Resume the subset search"):
            _ = saved.begin(Step.GATING)

        resumed = load(saved.resume_plan(_MAIN, _MAIN, _SCOPE).group_id)
        assert resumed.plan is not None
        self.assertEqual(resumed.plan.search.runs_used, 1)
        self.assertEqual(self._action(resumed), run)
        self.assertNotEqual(resumed.subset_id, evidence.subset_id)
        self.assertEqual(resumed.resume_action(), ResumeAction.RUN_GATE)

    def test_same_tree_resume_needs_the_intermittent_receipt_before_publication(self) -> None:
        partial = bisect.GateResult(_TIP, _TREE, (_X, _Y),
                                    {_X: bisect.Failed(frozenset({"X"})), _Y: bisect.NoVerdict("Runner unavailable.")})
        record = self._start_plan(self._create(_A), partial)
        hold = Hold(HoldReason.NO_VERDICT, (), Release.RESEND)
        _ = record.update(hold=hold)
        saved = load(record.group_id)
        self.assertEqual(saved.hold, hold)
        self.assertEqual(saved.resume_action(), ResumeAction.CONTINUE_PLAN)
        self.assertIsNone(self._action(saved))
        self.assertEqual([(entry.command, entry.attempt) for entry in saved.ledger], [(_X, 1)])
        self.assertEqual(saved.members[0].outcome, bisect.Outcome.PENDING)

        resumed = saved.resume_plan(_MAIN, _MAIN, _SCOPE)
        resumed = self._gate(resumed, bisect.Run(bisect.Purpose.MAIN, _MAIN, ()),
                             bisect.GateResult(_MAIN, "6" * 40, (_X, _Y), {_X: bisect.PASSED, _Y: bisect.PASSED}))
        run = bisect.Run(bisect.Purpose.CONFIRM_TIP, _MAIN, (_A.commit,))
        self.assertEqual(self._action(resumed), run)
        _ = self._gate(resumed, run, bisect.GateResult(_TIP, _TREE, (_X, _Y), {_X: bisect.PASSED, _Y: bisect.PASSED}))

        saved = load(record.group_id)
        self.assertEqual(saved.resume_action(), ResumeAction.USE_GATE_RESULT)
        self.assertEqual(self._action(saved), bisect.Publish((_A.commit,), _TIP))
        assert saved.plan is not None
        event, = saved.plan.file_now
        self.assertEqual((event.entry.tree, event.entry.command, event.name, event.state),
                         (_TREE, _X, "X", bisect.EventState.INTERMITTENT))
        self.assertEqual([(entry.command, entry.attempt) for entry in saved.ledger if entry.tree == _TREE],
                         [(_X, 1), (_X, 2), (_Y, 1)])
        with self.assertRaises(ValueError):
            _ = saved.begin(Step.ADDING_ENTRIES, tip=_TIP)
        receipt = FailureItem(FailureKey(event.entry.run_id, _TREE, _X, "X"), "L2501")
        _ = saved.begin(Step.ADDING_ENTRIES, tip=_TIP, failure_items=(receipt,))
        saved = load(record.group_id)
        self.assertEqual(saved.failure_items, (receipt,))
        self.assertEqual(saved.missing_failure_items, set())
        self.assertEqual(saved.resume_action(), ResumeAction.ADD_ENTRIES)
        self.assertEqual(saved.tip, _TIP)

    def test_done_requires_held_failures_and_retains_recorded_requirements(self) -> None:
        partial = bisect.GateResult(_TIP, _TREE, (_X, _Y),
                                   {_X: bisect.Failed(frozenset({"X"})), _Y: bisect.NoVerdict("Runner unavailable.")})
        record = self._start_plan(self._create(_A), partial)
        required = FailureKey(record.subset_id, _TREE, _Y, "retry Y")
        held = record.update(hold=Hold(HoldReason.NO_VERDICT, (), Release.RESEND), required_failure_items=(required,))
        saved = load(held.group_id)
        receipt_y = FailureItem(required, "L2502")
        with self.assertRaisesRegex(ValueError, "required failure receipts"):
            _ = saved.begin(Step.DONE, failure_items=(receipt_y,))
        with self.assertRaisesRegex(ValueError, "required failure receipts"):
            _ = saved.close()
        with self.assertRaisesRegex(ValueError, "clearing the requirements"):
            _ = saved.update(required_failure_items=())
        receipt_x = FailureItem(FailureKey(saved.subset_id, _TREE, _X, "X"), "L2501")
        with self.assertRaisesRegex(ValueError, "clearing the requirements"):
            _ = saved.begin(Step.DONE, required_failure_items=(), failure_items=(receipt_x,))
        self.assertEqual(load(saved.group_id), saved)
        done = saved.begin(Step.DONE, required_failure_items=(), failure_items=(receipt_x, receipt_y))
        self.assertEqual(load(done.group_id).step, Step.DONE)

    def test_done_requires_a_receipt_for_a_ledger_failure_saved_before_the_plan(self) -> None:
        record = self._create(_A).begin(Step.GATING)
        failure = bisect.LedgerEntry(record.subset_id, bisect.Purpose.BISECT, (_A.commit,), _MAIN, _MAIN,
                                     _TIP, _TREE, _X, 1, bisect.Failed(frozenset({"X"})))
        saved = load(record.update(ledger=(failure,)).group_id)
        self.assertIsNone(saved.plan)
        with self.assertRaisesRegex(ValueError, "required failure receipts"):
            _ = saved.begin(Step.DONE)
        with self.assertRaisesRegex(ValueError, "required failure receipts"):
            _ = saved.close()
        receipt = FailureItem(FailureKey(failure.run_id, _TREE, _X, "X"), "L2501")
        done = saved.begin(Step.DONE, failure_items=(receipt,))
        self.assertEqual(load(done.group_id).step, Step.DONE)

    def test_done_and_close_require_a_receipt_for_a_red_gate_saved_only_in_evidence(self) -> None:
        record = self._create(_A).begin(Step.GATING)
        red = bisect.GateResult(_TIP, _TREE, (_X,), {_X: bisect.Failed(frozenset({"X"}))})
        evidence = Evidence(record.subset_id, _MAIN, bisect.Purpose.BISECT, red)
        _ = record.update(evidence=(evidence,))
        path = self.groups / f"{record.group_id}.json"
        data = cast(dict[str, object], json.loads(path.read_text(encoding="utf-8")))
        data["ledger"] = []  # Older records can contain the gate result alone.
        _ = path.write_text(json.dumps(data), encoding="utf-8")
        saved = load(record.group_id)
        self.assertEqual(saved.ledger, ())
        self.assertEqual(saved.evidence, (evidence,))
        with self.assertRaisesRegex(ValueError, "required failure receipts"):
            _ = saved.begin(Step.DONE)
        with self.assertRaisesRegex(ValueError, "required failure receipts"):
            _ = saved.close()
        receipt = FailureItem(FailureKey(evidence.subset_id, _TREE, _X, "X"), "L2501")
        done = saved.update(failure_items=(receipt,)).close()
        self.assertEqual(load(done.group_id).step, Step.DONE)

    def test_only_the_unexplained_name_needs_a_receipt_after_round_trip(self) -> None:
        red = bisect.GateResult(_TIP, _TREE, (_X,), {_X: bisect.Failed(frozenset({"X", "Y"}))})
        record = self._start_plan(self._create(_A, _B), red)
        for _ in range(20):
            match self._action(record):
                case bisect.Publish() as publish:
                    plan = record.plan
                    assert plan is not None
                    self.assertEqual(publish.rows, (_B.commit,))
                    record = record.set_outcome(_B, bisect.Outcome.MERGED, published_tip=publish.commit)
                    record = record.update(plan=bisect.published(plan, publish, publish.commit))
                case bisect.Run() as run:
                    if run.purpose is bisect.Purpose.RECHECK:
                        result = bisect.GateResult(_TIP, _TREE, (_X,), {_X: bisect.NoVerdict("Runner unavailable.")})
                    elif _A.commit in run.rows:
                        tip = _A.commit if run.base_commit == _MAIN else "9" * 40
                        result = bisect.GateResult(tip, tip, (_X,), {_X: bisect.Failed(frozenset({"X"}))})
                    else:
                        tip = _B.commit if run.rows else _MAIN
                        result = bisect.GateResult(tip, tip, (_X,), {_X: bisect.PASSED})
                    record = self._gate(record, run, result)
                case None:
                    break
        else:
            self.fail("The planner did not finish.")
        _ = record.set_outcome(_A, bisect.Outcome.SENT_BACK, failures=("X",))
        saved = load(record.group_id)
        assert saved.plan is not None
        result = bisect.results(saved.plan)
        self.assertEqual([(row.row, row.outcome) for row in result.rows],
                         [(_A.commit, bisect.Outcome.SENT_BACK), (_B.commit, bisect.Outcome.MERGED)])
        group_events = tuple(event for event in result.events if event.entry.tree == _TREE)
        self.assertCountEqual([(event.name, event.state) for event in group_events],
                              [("X", bisect.EventState.EXPLAINED), ("Y", bisect.EventState.UNEXPLAINED)])
        with self.assertRaises(ValueError):
            _ = saved.close()

        missing, = [event for event in group_events if event.state is bisect.EventState.UNEXPLAINED]
        receipt = FailureItem(FailureKey(missing.entry.run_id, missing.entry.tree, missing.entry.command, "Y"), "L2502")
        _ = saved.begin(Step.DONE, failure_items=(receipt,))
        saved = load(record.group_id)
        self.assertEqual(saved.step, Step.DONE)
        self.assertEqual(saved.resume_action(), ResumeAction.DONE)
        self.assertEqual(saved.failure_items, (receipt,))

    def test_close_keeps_the_newest_300_done_files(self) -> None:
        former_row = Row("former", "former-phase", "c" * 40)
        former = self._create(former_row).set_outcome(former_row, bisect.Outcome.MERGED, published_tip=_TIP).close()
        done = self.groups / "done"
        former_path = done / f"{former.group_id}.json"
        template = former_path.read_text(encoding="utf-8")
        history: list[Path] = []
        for index in range(302):
            group_id = f"g-20200101T000000-{index:08x}"
            old_path = done / f"{group_id}.json"
            content = template.replace(former.group_id, group_id).replace(former_row.commit, f"{index:040x}")
            _ = old_path.write_text(content, encoding="utf-8")
            os.utime(old_path, (index, index))
            history.append(old_path)

        active = self._create(_B)
        record = self._create(_A).set_outcome(_A, bisect.Outcome.MERGED, published_tip=_TIP)
        name = f"{record.group_id}.json"
        self.assertEqual(record.close().step, Step.DONE)
        self.assertFalse((self.groups / name).exists())
        self.assertCountEqual(done.glob("*.json"), [*history[4:], former_path, done / name])
        self.assertEqual(load(record.group_id).resume_action(), ResumeAction.DONE)
        self.assertEqual(load(active.group_id).step, Step.CLAIMED)


if __name__ == "__main__":
    _kill_writer(sys.argv[1], sys.argv[2])
