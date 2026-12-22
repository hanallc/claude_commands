"""Check the Builds tooltip against saved merge tests."""
from __future__ import annotations

import unittest
from dataclasses import replace
from unittest.mock import Mock

from scripts.build_queue import memory_feed
from scripts.production import land_queue, list_records, merge_bisect as bisect, merge_group_record as record, staff


def view(completed: int, *, second_failure: str = "failure", first_fails: bool = False,
         linked: list_records.ScannedListRow | None = None) -> memory_feed.MergeGroup:
    """Run the search of four changes, one run at a time, with one red change."""
    group_id = "g-20261220T120000-12345678"
    base = "0" * 40
    members = tuple(record.Member(land_queue.BatchCommit("tools", "1", str(i) * 40), "", f"tools/L{100+i}",
                                  f"Title {i}", "producer", str(i) * 40) for i in range(1, 5))
    command = bisect.CommandId(".", ("gate.py",))
    if first_fails:
        members = (replace(members[0], item="L101"), *members[1:3])
    suspect = members[0 if first_fails else -1].row.commit
    group = record.GroupRecord(group_id, members, record.Pinned("main", "tools", "full", base, base), base)
    for number in range(completed + 1):
        group = group._begin(record.Step.GATING)  # pyright: ignore[reportPrivateUsage]
        if number == completed:
            break
        assert isinstance(group.progress, record.Gating)
        run = group.progress.run
        # The sixth run is the second run of the red change alone.
        failure = second_failure if number == 6 else "failure"
        verdict = bisect.PASSED if suspect not in run.rows else bisect.Failed(frozenset({failure}))
        tip = run.base_commit + "".join(row[0] for row in run.rows)
        tree = "".join(sorted(tip)) if first_fails else tip
        gate = bisect.GateResult(tip, tree, (command,), {command: verdict})
        plan = group.start_plan(gate) if group.plan is None else bisect.observe(group.plan, run, gate)
        if isinstance(plan.action, bisect.Publish):
            plan = bisect.published(plan, plan.action, plan.action.commit)
        outcomes = {decision.row: decision.outcome for decision in plan.decided}
        members = tuple(replace(m, outcome=outcomes.get(m.row.commit, bisect.Outcome.PENDING)) for m in members)
        group = replace(group, members=members, plan=plan, ledger=plan.ledger, base_commit=plan.base_commit,
                        progress=record.Step.PLANNING)
        if plan.action is None:
            group = replace(group, progress=record.Step.DONE)
            break
    items = {"L101": linked} if linked is not None else {}
    return memory_feed._merge_group_view(group, items, waiting=False)  # pyright: ignore[reportPrivateUsage]


def search(completed: int) -> list[memory_feed.MergeTest]:
    return view(completed)["tests"]


class MergeSearchTests(unittest.TestCase):
    def test_first_test_has_no_unrecorded_children(self) -> None:
        test, = search(0)
        self.assertEqual((test["label"], test["current"], test["parent"]), ("All 4 changes", True, None))

    def test_split_keeps_main_and_both_parts_under_the_failed_test(self) -> None:
        tests = search(3)
        self.assertEqual([t["parent"] for t in tests], [None, 0, 0, 0])
        # The green half merges when the last part of its level ends.
        self.assertEqual([t["state"] for t in tests], ["failed", "passed", "passed", "in test"])
        self.assertEqual([t["label"] for t in tests if t["current"]], ["Changes 3 to 4"])
        self.assertEqual(search(4)[2]["state"], "passed, merged")

    def test_deep_path_names_the_change(self) -> None:
        tests = search(5)
        self.assertEqual([t["parent"] for t in tests], [None, 0, 0, 0, 3, 3])
        self.assertEqual(tests[-1]["label"], "Change 4, L104")

    def test_last_test_alone_keeps_the_failed_test(self) -> None:
        tests = search(6)
        self.assertEqual(tests[-2]["state"], "failed")
        self.assertEqual(tests[-1]["parent"], 5)
        self.assertEqual([t["label"] for t in tests if t["current"]], ["L104 again, alone"])
        self.assertIn("Title 4", tests[-1]["description"])

    def test_complete_search_marks_only_the_final_return(self) -> None:
        tests = search(7)
        self.assertFalse(any(t["current"] for t in tests))
        self.assertEqual([t["state"] for t in tests[-2:]], ["failed", "failed, sent back"])

    def test_second_half_explains_the_next_split(self) -> None:
        self.assertIn("If it fails, the next tests check each half.", search(3)[-1]["description"])

    def test_the_same_failure_twice_alone_returns_the_change(self) -> None:
        promise = "If it fails the same way again, it goes back to its unit."
        self.assertNotIn(promise, search(5)[-1]["description"])
        second = view(6)
        self.assertEqual(second["sent_back"], 0)
        self.assertIn(promise, second["tests"][-1]["description"])
        self.assertEqual(view(7)["sent_back"], 1)

    def test_a_different_second_failure_does_not_return_the_change(self) -> None:
        result = view(7, second_failure="different failure")
        self.assertEqual(result["tests"][-1]["state"], "failed")
        self.assertEqual((result["sent_back"], result["pending"]), (0, 1))

    def test_a_red_first_change_returns_after_the_others_merge(self) -> None:
        tests = view(7, first_fails=True)["tests"]
        self.assertEqual(tests[4]["label"], "Change 1, L101")
        self.assertEqual(tests[5]["state"], "passed, merged")
        self.assertEqual((tests[6]["label"], tests[6]["parent"], tests[6]["state"]),
                         ("L101 again, alone", 4, "failed, sent back"))

    def test_second_run_alone_uses_the_loaded_list_title_for_a_bare_number(self) -> None:
        item = Mock(spec=list_records.ListItem, title="Builds page text", number=101, state=list_records.ItemState.CLOSED)
        linked = list_records.ScannedListRow(staff.StaffId("tools"), item)
        test = view(6, first_fails=True, linked=linked)["tests"][-1]
        self.assertIn("L101, Builds page text, one more time, alone.", test["description"])
