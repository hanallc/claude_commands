"""Test the merge planner with a table of gate results."""
from __future__ import annotations

import json
import math
import unittest
from collections import Counter
from collections.abc import Mapping
from dataclasses import dataclass
from itertools import product
from time import process_time
from typing import cast, final

from scripts.production import merge_bisect as bisect


_MAIN = "M"
_SCOPE = frozenset({"p/src/lib.rs", "q/src/lib.rs"})
_TEST = bisect.CommandId("p", ("verify.sh", "test", "p"))
_SECOND = bisect.CommandId("q", ("verify.sh", "test", "q"))
_SELECT = bisect.CommandId(".", ("select",))
type _Key = tuple[str, tuple[str, ...]]


@dataclass(frozen=True)
class _CommandResult:
    command: bisect.CommandId
    failures: tuple[str, ...] = ()
    reason: str = ""


@dataclass(frozen=True)
class _Gate:
    commands: tuple[_CommandResult, ...] = (_CommandResult(_TEST),)
    retried: frozenset[tuple[bisect.CommandId, str]] = frozenset()
    commit: str = ""
    tree: str = ""


def _red(*names: str, command: bisect.CommandId = _TEST) -> _Gate:
    return _Gate((_CommandResult(command, names),))


_GREEN = _Gate()
_STOP = _Gate((_CommandResult(_TEST, reason="Runner unavailable."),))
type _Observation = _Gate | bisect.MergeConflict


@dataclass(frozen=True)
class _RunRecord:
    run: bisect.Run
    result: bisect.GateResult | bisect.MergeConflict


@final
class _GateTable:
    """Give each base and row tuple a separate gate and attempt count."""

    def __init__(self, rows: tuple[str, ...], *,
                 bad: Mapping[str, str] | None = None,
                 needs: Mapping[str, tuple[str, str]] | None = None,
                 contains: dict[str, frozenset[str]] | None = None,
                 table: Mapping[_Key, tuple[_Observation, ...]] | None = None,
                 subset_run_limit: int = 30,
                 scope: frozenset[str] = _SCOPE,
                 confirmed: bool = False) -> None:
        self.rows = rows
        # Each failure failed again alone in its run, as a fail fast gate reports it (List 2714).
        self.confirmed = confirmed
        self.bad = bad or {}
        self.needs = needs or {}
        self.contains = {row: (contains or {}).get(row, frozenset()) for row in rows}
        self.table = table or {}
        self.tries: Counter[_Key] = Counter()
        self.in_base: dict[str, frozenset[str]] = {_MAIN: frozenset()}
        self.runs: list[_RunRecord] = []
        self.gates: list[bisect.GateResult] = []
        self.publications: list[bisect.Publish] = []
        self.actions: list[bisect.Run | bisect.Publish] = []
        self.plans: list[bisect.Plan] = []
        self.subset_run_limit = subset_run_limit
        self.scope = scope

    def start(self, *, group_rows: tuple[str, ...] | None = None) -> bisect.Plan:
        group = bisect.Run(bisect.Purpose.BISECT, _MAIN, group_rows or self.rows)
        gate = self.result_for(group)
        assert isinstance(gate, bisect.GateResult)
        self._record_execution(group, gate)
        return bisect.start(self.rows, self.contains, _MAIN, self.scope, gate,
                            subset_run_limit=self.subset_run_limit)

    def result_for(self, run: bisect.Run) -> bisect.GateResult | bisect.MergeConflict:
        key = (run.base_commit, run.rows)
        attempt = self.tries[key]
        if choices := self.table.get(key):
            observation = choices[min(attempt, len(choices) - 1)]
        else:
            present = self.in_base[run.base_commit].union(run.rows)
            names = {name for row, name in self.bad.items() if row in present}
            names.update(name for row, (need, name) in self.needs.items() if row in present and need not in present)
            observation = _red(*sorted(names)) if names else _GREEN
        if isinstance(observation, bisect.MergeConflict):
            return observation
        suffix = ",".join(run.rows)
        commit = observation.commit or (f"{run.base_commit}+{suffix}" if suffix else run.base_commit)
        tree = observation.tree or f"tree:{run.base_commit}:{suffix}"
        gate = bisect.GateResult(
            commit=commit,
            tree=tree,
            selected=tuple(record.command for record in observation.commands),
            results={record.command: (
                bisect.NoVerdict(record.reason) if record.reason else
                bisect.Failed(frozenset(record.failures)) if record.failures else bisect.Passed()
            ) for record in observation.commands},
            retried=observation.retried,
            confirmed=frozenset((record.command, name) for record in observation.commands
                                for name in record.failures) if self.confirmed else frozenset(),
        )
        return gate

    def _record_execution(self, run: bisect.Run, gate: bisect.GateResult | bisect.MergeConflict) -> None:
        self.tries[run.base_commit, run.rows] += 1
        if isinstance(gate, bisect.GateResult):
            self.gates.append(gate)

    def observe(self, plan: bisect.Plan, run: bisect.Run) -> bisect.Plan:
        gate = self.result_for(run)
        action = run
        if isinstance(gate, bisect.GateResult):
            checked = bisect.prepare_gate(plan, run, gate.commit, gate.tree, gate.selected)
            if isinstance(checked, bisect.Plan):
                return checked
            action = checked
        self._record_execution(run, gate)
        self.runs.append(_RunRecord(run, gate))
        self.actions.append(run)
        return bisect.observe(plan, action, gate)

    def publish(self, plan: bisect.Plan, action: bisect.Publish, *, tip: str = "") -> bisect.Plan:
        tip = tip or action.commit
        self.publications.append(action)
        self.actions.append(action)
        self.in_base[tip] = self.in_base[plan.base_commit].union(action.rows)
        return bisect.published(plan, action, tip)

    def finish(self, plan: bisect.Plan) -> bisect.Plan:
        for _ in range(256):
            self.plans.append(plan)
            match bisect.next_action(plan):
                case bisect.Run() as run:
                    plan = self.observe(plan, run)
                case bisect.Publish() as action:
                    plan = self.publish(plan, action)
                case None:
                    return plan
        raise AssertionError("The planner did not stop.")

    def finish_search(self, plan: bisect.Plan) -> tuple[bisect.Plan, list[tuple[bisect.Run, ...]], int]:
        """Start each run the search allows at once and record the oldest live run first.

        Give the final plan, the runs that started together after each result, and the most runs live at once.
        """
        live: list[bisect.Run] = []
        starts: list[tuple[bisect.Run, ...]] = []
        most = 0
        for _ in range(512):
            match bisect.next_action(plan):
                case bisect.Run():
                    new = tuple(run for run in bisect.search_runs(plan) if run not in live)
                    if new:
                        starts.append(new)
                        live.extend(new)
                    most = max(most, len(live))
                    run = live.pop(0)
                    gate = self.result_for(run)
                    self._record_execution(run, gate)
                    self.runs.append(_RunRecord(run, gate))
                    plan = bisect.observe_search(plan, run, gate)
                case bisect.Publish() as action:
                    plan = self.publish(plan, action)
                case None:
                    return plan, starts, most
        raise AssertionError("The planner did not stop.")

    def runs_for(self, purpose: bisect.Purpose) -> list[bisect.Run]:
        return [record.run for record in self.runs if record.run.purpose is purpose]


def _conflict(base: str, rows: tuple[str, ...], row: str) -> bisect.MergeConflict:
    return bisect.MergeConflict(base, rows, row)


def _json_round_trip[T](value: T) -> T:
    return cast(T, json.loads(json.dumps(value)))


@dataclass(frozen=True)
class _Comparison:
    last: _Observation
    stable: frozenset[str] = frozenset()
    clean: bool = False

    @property
    def green(self) -> bool:
        return isinstance(self.last, _Gate) and not self.blocked and not _failed_names(self.last)

    @property
    def blocked(self) -> bool:
        return isinstance(self.last, _Gate) and any(command.reason for command in self.last.commands)


def _failed_names(gate: _Gate) -> frozenset[str]:
    return frozenset(name for command in gate.commands for name in command.failures)


def _compare(pair: tuple[_Observation, _Observation]) -> _Comparison:
    first, second = pair
    if isinstance(first, bisect.MergeConflict) or any(command.reason for command in first.commands):
        return _Comparison(first)
    if not _failed_names(first):
        return _Comparison(first, clean=True)
    if isinstance(second, bisect.MergeConflict) or any(command.reason for command in second.commands):
        return _Comparison(second)
    first_failures = {(command.command, name) for command in first.commands for name in command.failures}
    return _Comparison(second, frozenset(name for command in second.commands for name in command.failures
                                         if (command.command, name) in first_failures))


def _matrix_decision(tip_pair: tuple[_Observation, _Observation]) -> tuple[bisect.Outcome, bisect.Hold, frozenset[str]]:
    """Decide a row from its two runs alone on the tip: the main gate is green."""
    tip = _compare(tip_pair)
    if tip.green:
        return bisect.Outcome.MERGED, bisect.Hold.DONE, frozenset()
    if tip.blocked:
        return bisect.Outcome.PENDING, bisect.Hold.HELD, frozenset()
    if isinstance(tip.last, bisect.MergeConflict):
        return bisect.Outcome.NEEDS_REBASE, bisect.Hold.DONE, frozenset()
    if tip.stable:
        return bisect.Outcome.SENT_BACK, bisect.Hold.DONE, tip.stable
    return bisect.Outcome.PENDING, bisect.Hold.UNSETTLED, frozenset()


class MergeBisectTests(unittest.TestCase):
    def _outcomes(self, plan: bisect.Plan, **expected: bisect.Outcome) -> None:
        self.assertEqual({row.row: row.outcome for row in bisect.results(plan).rows}, expected)

    def _run(self, plan: bisect.Plan, purpose: bisect.Purpose, base: str, rows: tuple[str, ...]) -> bisect.Run:
        action = bisect.next_action(plan)
        self.assertEqual(action, bisect.Run(purpose, base, rows))
        assert isinstance(action, bisect.Run)
        return action

    def _publication(self, plan: bisect.Plan, commit: str, rows: tuple[str, ...]) -> bisect.Publish:
        action = bisect.next_action(plan)
        assert isinstance(action, bisect.Publish)
        self.assertEqual((action.commit, action.rows), (commit, rows))
        return action

    def _states(self, plan: bisect.Plan, name: str, *, rows: tuple[str, ...] | None = None) -> set[str]:
        return {event.state.name for event in bisect.results(plan).events
                if event.name == name and (rows is None or event.entry.rows == rows)}

    def _file_names(self, plan: bisect.Plan) -> set[str]:
        return {event.name for event in plan.file_now}

    def _no_extra_attempts(self, fixture: _GateTable) -> None:
        attempts = Counter((gate.tree, command) for gate in fixture.gates
                           for command, result in gate.results.items() if not isinstance(result, bisect.NoVerdict))
        self.assertTrue(all(count <= 2 for count in attempts.values()), attempts)

    def test_after_the_first_red_run_main_and_both_halves_run_at_once(self) -> None:
        # List 3025: nate asked that main, the first half and the second half run at the same time.
        fixture = _GateTable(("A", "B", "C", "D"), bad={"A": "X"})
        plan = fixture.start()
        self.assertEqual(bisect.search_runs(plan), (bisect.Run(bisect.Purpose.MAIN, _MAIN, ()),
                                                    bisect.Run(bisect.Purpose.BISECT, _MAIN, ("A", "B")),
                                                    bisect.Run(bisect.Purpose.BISECT, _MAIN, ("C", "D"))))

    def test_the_one_green_part_of_a_level_publishes_at_once(self) -> None:
        # List 2714: each level runs to its end; its one green part ran on the present tip and merges at once.
        rows = tuple(f"R{index:02d}" for index in range(16))
        fixture = _GateTable(rows, bad={"R00": "X"})
        plan, starts, _ = fixture.finish_search(fixture.start())
        self.assertEqual([tuple(len(run.rows) for run in start) for start in starts],
                         [(0, 8, 8), (4, 4), (2, 2), (1, 1), (1,)])
        self.assertEqual([action.rows for action in fixture.publications],
                         [rows[8:], rows[4:8], rows[2:4], rows[1:2]])
        self._outcomes(plan, R00=bisect.Outcome.SENT_BACK, **dict.fromkeys(rows[1:], bisect.Outcome.MERGED))
        self._no_extra_attempts(fixture)

    def test_two_green_parts_run_together_beside_the_next_level(self) -> None:
        # List 2714: each run of the next level holds the two green parts; their joint run merges them.
        rows = tuple(f"R{index:02d}" for index in range(8))
        fixture = _GateTable(rows, bad={"R01": "X", "R06": "Y"})
        plan, starts, most = fixture.finish_search(fixture.start())
        self.assertEqual(starts[2], tuple(bisect.Run(bisect.Purpose.BISECT, _MAIN, rows) for rows in (
            ("R00", "R02", "R03", "R04", "R05"), ("R01", "R02", "R03", "R04", "R05"),
            ("R02", "R03", "R04", "R05", "R06"), ("R02", "R03", "R04", "R05", "R07"), ("R02", "R03", "R04", "R05"))))
        self.assertEqual(most, 5)
        self.assertEqual(len(fixture.runs), 15)
        self.assertEqual([action.rows for action in fixture.publications], [rows[2:6], ("R00", "R07")])
        self._outcomes(plan, R01=bisect.Outcome.SENT_BACK, R06=bisect.Outcome.SENT_BACK,
                       **{row: bisect.Outcome.MERGED for row in rows if row not in ("R01", "R06")})
        self._no_extra_attempts(fixture)

    def test_a_red_joint_run_ends_the_level_search(self) -> None:
        # List 2714: green parts that fail together make the next level void; the parts publish one at a time.
        fixture = _GateTable(("A", "B", "C", "D"), bad={"B": "X", "D": "Y"},
                             table={(_MAIN, ("A", "C")): (_red("Z"),)})
        plan = fixture.start()
        for _ in range(2):
            for run in bisect.search_runs(plan):
                plan = bisect.observe_search(plan, run, fixture.result_for(run))
                fixture.tries[run.base_commit, run.rows] += 1
        joint, *confirms = bisect.search_runs(plan)
        self.assertEqual(joint, bisect.Run(bisect.Purpose.BISECT, _MAIN, ("A", "C")))
        self.assertEqual(confirms, [bisect.Run(bisect.Purpose.BISECT, _MAIN, (row,)) for row in ("B", "D")])
        plan = bisect.observe_search(plan, joint, fixture.result_for(joint))
        self.assertTrue(plan.sequential)
        self.assertEqual(plan.parts, (("A",), ("B",), ("C",), ("D",)))
        # The one-at-a-time path decides a red row on the present tip before a publication moves it.
        self.assertEqual(bisect.next_action(plan), confirms[0])

    def test_a_row_that_failed_again_alone_in_its_run_goes_back_with_no_second_run(self) -> None:
        # List 2714 way B: the fail fast gate ran the failed module again alone, so the row goes back at once.
        rows = ("A", "B", "C", "D")
        fixture = _GateTable(rows, bad={"A": "X"}, confirmed=True)
        plan, _, _ = fixture.finish_search(fixture.start())
        self._outcomes(plan, A=bisect.Outcome.SENT_BACK, B=bisect.Outcome.MERGED, C=bisect.Outcome.MERGED,
                       D=bisect.Outcome.MERGED)
        self.assertEqual(sum(record.run.rows == ("A",) for record in fixture.runs), 1)
        loaded = bisect.Plan.from_json(_json_round_trip(plan.to_json()))
        self.assertEqual(loaded, plan)
        self.assertTrue(any(observation.gate.confirmed for observation in loaded.gates))
        self.assertEqual(self._states(plan, "X"), {"EXPLAINED"})
        self._no_extra_attempts(fixture)

    def test_a_descendant_goes_back_with_its_ancestor_in_the_level_search(self) -> None:
        # List 2714: B holds the earlier pending row A; A fails two times and goes back.
        rows = ("A", "B", "C", "D")
        for confirmed in (False, True):
            with self.subTest(confirmed=confirmed):
                fixture = _GateTable(rows, contains={"B": frozenset({"A"})}, bad={"A": "X"}, confirmed=confirmed)
                plan, _, _ = fixture.finish_search(fixture.start())
                self._outcomes(plan, A=bisect.Outcome.SENT_BACK, B=bisect.Outcome.HELD_WITH_ANCESTOR,
                               C=bisect.Outcome.MERGED, D=bisect.Outcome.MERGED)
                self.assertIsNone(plan.hold)
                self.assertEqual(sum(record.run.rows == ("A",) for record in fixture.runs), 1 if confirmed else 2)
                self._no_extra_attempts(fixture)

    def test_a_red_row_waits_for_green_main_before_it_goes_back(self) -> None:
        fixture = _GateTable(("A", "B"), bad={"A": "X"})
        plan = fixture.start()
        main, first, second = bisect.search_runs(plan)
        for run in (first, second):
            plan = bisect.observe_search(plan, run, fixture.result_for(run))
            fixture.tries[run.base_commit, run.rows] += 1
        self.assertEqual(bisect.search_runs(plan), (main,))
        plan = bisect.observe_search(plan, main, fixture.result_for(main))
        plan = fixture.publish(plan, self._publication(plan, "M+B", ("B",)))
        self.assertEqual(bisect.search_runs(plan), (first,))
        self._outcomes(plan, A=bisect.Outcome.PENDING, B=bisect.Outcome.MERGED)
        plan = bisect.observe_search(plan, first, fixture.result_for(first))
        self._outcomes(plan, A=bisect.Outcome.SENT_BACK, B=bisect.Outcome.MERGED)

    def test_a_result_the_search_no_longer_needs_is_dropped(self) -> None:
        fixture = _GateTable(("A", "B", "C", "D"), bad={"A": "X"})
        plan = fixture.start()
        other = bisect.Run(bisect.Purpose.BISECT, _MAIN, ("B", "C"))
        self.assertEqual(bisect.observe_search(plan, other, fixture.result_for(other)), plan)

    def test_good_parts_that_fail_together_publish_one_at_a_time(self) -> None:
        fixture = _GateTable(("A", "B"), table={(_MAIN, ("A", "B")): (_red("X"),), ("M+A", ("B",)): (_red("X"),)})
        plan, _, _ = fixture.finish_search(fixture.start())
        self.assertEqual([action.rows for action in fixture.publications], [("A",)])
        self._outcomes(plan, A=bisect.Outcome.MERGED, B=bisect.Outcome.SENT_BACK)
        self._no_extra_attempts(fixture)

    def test_an_input_refusal_returns_its_row_and_tests_the_rest_together(self) -> None:
        fixture = _GateTable(("A", "B", "C"), bad={"A": "X"})
        plan = fixture.start()
        plan = bisect.continue_after_input_refusal(plan, "A", plan.scope)
        _ = self._run(plan, bisect.Purpose.BISECT, _MAIN, ("B", "C"))
        self.assertTrue(next(row for row in plan.decided if row.row == "A").input_refusal)
        plan = fixture.finish(plan)
        self._outcomes(plan, A=bisect.Outcome.SENT_BACK, B=bisect.Outcome.MERGED, C=bisect.Outcome.MERGED)
        self.assertEqual(bisect.from_json(_json_round_trip(bisect.to_json(plan))), plan)

    def test_rows_already_on_main_end_merged_and_the_rest_go_on(self) -> None:
        fixture = _GateTable(("A", "B", "C"), table={(_MAIN, ("A", "B", "C")): (_red("X"),)})
        plan = fixture.start()
        plan = bisect.continue_after_main_merges(plan, frozenset({plan.row_commits["B"]}))
        _ = self._run(plan, bisect.Purpose.BISECT, _MAIN, ("A", "C"))
        plan = fixture.finish(plan)
        self._outcomes(plan, A=bisect.Outcome.MERGED, B=bisect.Outcome.MERGED, C=bisect.Outcome.MERGED)
        self.assertEqual([action.rows for action in fixture.publications], [("A", "C")])

    def test_a_plan_with_every_row_on_main_is_done(self) -> None:
        plan = _GateTable(("A", "B"), bad={"A": "X"}).start()
        plan = bisect.continue_after_main_merges(plan, frozenset(plan.row_commits.values()))
        self.assertIsNone(bisect.next_action(plan))
        self._outcomes(plan, A=bisect.Outcome.MERGED, B=bisect.Outcome.MERGED)

    def test_the_main_run_uses_scope_and_a_part_uses_only_present_packages(self) -> None:
        both = (_CommandResult(_TEST), _CommandResult(_SECOND, ("X",)))
        fixture = _GateTable(("A", "B"), table={
            (_MAIN, ("A", "B")): (_Gate(both),),
            (_MAIN, ("B",)): (_Gate(both),),
        })
        plan = fixture.start()
        self.assertEqual(plan.scope, _SCOPE)
        plan = fixture.observe(plan, self._run(plan, bisect.Purpose.MAIN, _MAIN, ()))
        plan = fixture.observe(plan, self._run(plan, bisect.Purpose.BISECT, _MAIN, ("A",)))
        self.assertEqual({entry.command for entry in plan.ledger if entry.rows == ("A",)}, {_TEST})
        plan = fixture.finish(plan)
        self._outcomes(plan, A=bisect.Outcome.MERGED, B=bisect.Outcome.SENT_BACK)
        self.assertEqual([action.rows for action in fixture.publications], [("A",)])

    def test_main_holds_before_a_part_runs(self) -> None:
        fixture = _GateTable(("A", "B"), table={
            (_MAIN, ("A", "B")): (_red("X", command=_SECOND),),
            (_MAIN, ()): (_red("X", command=_SECOND),),
        })
        plan = fixture.finish(fixture.start())
        self.assertEqual(fixture.actions, [bisect.Run(bisect.Purpose.MAIN, _MAIN, ())] * 2)
        self._outcomes(plan, A=bisect.Outcome.PENDING, B=bisect.Outcome.PENDING)
        self.assertEqual(plan.stop.name, "MAIN_RED")
        self.assertIn("X", self._file_names(plan))
        self.assertEqual({entry.command for entry in plan.ledger if not entry.rows}, {_SECOND})

    def test_halves_green_alone_publish_in_order_and_a_stop_holds_the_rest(self) -> None:
        # Both halves are green alone but the two rows were red together: they publish one at a time (List 2714).
        fixture = _GateTable(("A", "B"), table={
            (_MAIN, ("A", "B")): (_red("X"),),
            ("M+A", ("B",)): (_STOP,),
        })
        plan = fixture.finish(fixture.start())
        self.assertEqual(fixture.actions, [
            bisect.Run(bisect.Purpose.MAIN, _MAIN, ()),
            bisect.Run(bisect.Purpose.BISECT, _MAIN, ("A",)),
            bisect.Run(bisect.Purpose.BISECT, _MAIN, ("B",)),
            fixture.publications[0],
            bisect.Run(bisect.Purpose.BISECT, "M+A", ("B",)),
        ])
        self._outcomes(plan, A=bisect.Outcome.MERGED, B=bisect.Outcome.PENDING)
        self.assertEqual(plan.stop.name, "HELD")

    def test_a_transient_group_failure_does_not_stop_green_parts(self) -> None:
        fixture = _GateTable(("A", "B"), table={(_MAIN, ("A", "B")): (_red("X"), _GREEN)})
        plan = fixture.finish(fixture.start())
        self.assertEqual(fixture.actions[0], bisect.Run(bisect.Purpose.MAIN, _MAIN, ()))
        self.assertEqual([action.rows for action in fixture.publications], [("A",), ("B",)])
        self.assertEqual(self._states(plan, "X"), {"INTERMITTENT"})
        self._outcomes(plan, A=bisect.Outcome.MERGED, B=bisect.Outcome.MERGED)

    def test_singleton_reuses_the_first_failure_and_returns_after_one_rerun(self) -> None:
        fixture = _GateTable(("A",), bad={"A": "X"})
        plan = fixture.finish(fixture.start())
        self._outcomes(plan, A=bisect.Outcome.SENT_BACK)
        self.assertEqual(fixture.tries, {(_MAIN, ("A",)): 2, (_MAIN, ()): 1})
        self.assertEqual(fixture.runs_for(bisect.Purpose.BISECT), [bisect.Run(bisect.Purpose.BISECT, _MAIN, ("A",))])
        entries = [entry for entry in plan.ledger if entry.rows == ("A",)]
        self.assertEqual([entry.attempt for entry in entries], [1, 2])
        self.assertEqual({entry.tree for entry in entries}, {"tree:M:A"})
        self.assertEqual(self._states(plan, "X"), {"EXPLAINED"})

    def test_singleton_on_main_publishes_after_its_second_run_passes(self) -> None:
        fixture = _GateTable(("A",), table={(_MAIN, ("A",)): (_red("X"), _GREEN)})
        plan = fixture.start()
        plan = fixture.observe(plan, self._run(plan, bisect.Purpose.MAIN, _MAIN, ()))
        run = bisect.next_action(plan)
        assert isinstance(run, bisect.Run)
        self.assertEqual((run.base_commit, run.rows), (_MAIN, ("A",)))
        plan = fixture.observe(plan, run)
        self.assertEqual(self._file_names(plan), {"X"})
        _ = self._publication(plan, "M+A", ("A",))
        plan = fixture.finish(plan)
        self.assertEqual(self._states(plan, "X"), {"INTERMITTENT"})
        self.assertEqual(fixture.tries[(_MAIN, ("A",))], 2)
        self._outcomes(plan, A=bisect.Outcome.MERGED)

    def test_part_publishes_after_its_failed_test_passes_on_the_same_tree(self) -> None:
        fixture = _GateTable(("B", "A"), table={
            (_MAIN, ("B", "A")): (_red("X"), _GREEN),
            ("M+B", ("A",)): (_red("X"), _GREEN),
        })
        plan = fixture.finish(fixture.start())
        self.assertIn("X", {name for snapshot in fixture.plans for name in self._file_names(snapshot)})
        self.assertEqual([action.rows for action in fixture.publications], [("B",), ("A",)])
        self.assertEqual(self._states(plan, "X", rows=("A",)), {"INTERMITTENT"})
        self._outcomes(plan, B=bisect.Outcome.MERGED, A=bisect.Outcome.MERGED)
        self._no_extra_attempts(fixture)

    def test_a_main_pass_after_one_failure_allows_bisection(self) -> None:
        fixture = _GateTable(("A", "B"), bad={"B": "Y"}, table={(_MAIN, ()): (_red("X"), _GREEN)})
        plan = fixture.finish(fixture.start())
        self.assertEqual([action.purpose for action in fixture.actions[:3] if isinstance(action, bisect.Run)],
                         [bisect.Purpose.MAIN, bisect.Purpose.MAIN, bisect.Purpose.BISECT])
        self.assertEqual(self._states(plan, "X"), {"INTERMITTENT"})
        self._outcomes(plan, A=bisect.Outcome.MERGED, B=bisect.Outcome.SENT_BACK)

    def test_retry_evidence_and_a_completed_command_survive_no_verdict(self) -> None:
        for later in (_CommandResult(_SECOND), _CommandResult(_SECOND, reason="Runner unavailable.")):
            with self.subTest(no_verdict=bool(later.reason)):
                fixture = _GateTable(("A", "B"), table={
                    (_MAIN, ("A", "B")): (_red("Y"), _GREEN),
                    (_MAIN, ("A",)): (_Gate((_CommandResult(_TEST), later),
                                            frozenset({(_TEST, "X")})),),
                })
                plan = fixture.start()
                plan = fixture.observe(plan, self._run(plan, bisect.Purpose.MAIN, _MAIN, ()))
                plan = fixture.observe(plan, self._run(plan, bisect.Purpose.BISECT, _MAIN, ("A",)))
                self.assertEqual(self._file_names(plan), {"X"})
                entries = [entry for entry in plan.ledger if entry.rows == ("A",)]
                self.assertIn(_TEST, {entry.command for entry in entries})
                if later.reason:
                    self.assertEqual([entry.command for entry in entries], [_TEST])
                    self.assertEqual(plan.stop.name, "HELD")
                    self.assertIsNone(bisect.next_action(plan))
                    self._outcomes(plan, A=bisect.Outcome.PENDING, B=bisect.Outcome.PENDING)
                else:
                    # A green part waits for the other part; the good rows publish together (List 2714).
                    _ = self._run(plan, bisect.Purpose.BISECT, _MAIN, ("B",))

    def test_group_failure_rechecks_a_returned_row_with_an_independent_merged_row(self) -> None:
        fixture = _GateTable(("A", "B"), bad={"A": "X"}, table={
            (_MAIN, ("A", "B")): (_red("X", "Y"), _red("X")),
        })
        initial = fixture.start()
        original, = initial.ledger
        plan = fixture.finish(initial)
        self._outcomes(plan, A=bisect.Outcome.SENT_BACK, B=bisect.Outcome.MERGED)
        self.assertEqual(fixture.runs_for(bisect.Purpose.RECHECK),
                         [bisect.Run(bisect.Purpose.RECHECK, _MAIN, ("A", "B"))])
        self.assertEqual(self._states(plan, "X"), {"EXPLAINED"})
        receipt_events = [event for event in bisect.results(plan).events
                          if event.state in (bisect.EventState.INTERMITTENT, bisect.EventState.UNEXPLAINED)]
        self.assertEqual(receipt_events, [bisect.EventResult(original, "Y", bisect.EventState.UNEXPLAINED)])
        self.assertIs(plan.stop, bisect.Hold.DONE)
        self._no_extra_attempts(fixture)

    def test_recheck_of_a_red_part_keeps_its_original_base(self) -> None:
        fixture = _GateTable(("A", "D", "B", "C"), bad={"D": "X"}, table={
            (_MAIN, ("B", "C")): (_red("X"), _GREEN),
        })
        plan = fixture.finish(fixture.start())
        self.assertIn(bisect.Run(bisect.Purpose.RECHECK, _MAIN, ("B", "C")),
                      fixture.runs_for(bisect.Purpose.RECHECK))
        self.assertEqual(self._states(plan, "X", rows=("B", "C")), {"INTERMITTENT"})
        self._outcomes(plan, D=bisect.Outcome.SENT_BACK, A=bisect.Outcome.MERGED,
                       B=bisect.Outcome.MERGED, C=bisect.Outcome.MERGED)

    def test_the_first_half_uses_the_larger_size_when_the_row_count_is_odd(self) -> None:
        fixture = _GateTable(("A", "D", "B"), bad={"D": "X"})
        plan = fixture.start()
        plan = fixture.observe(plan, self._run(plan, bisect.Purpose.MAIN, _MAIN, ()))
        _ = self._run(plan, bisect.Purpose.BISECT, _MAIN, ("A", "D"))
        plan = fixture.finish(plan)
        # The green second half publishes at once, then A publishes on the new tip.
        self.assertEqual([action.rows for action in fixture.publications], [("B",), ("A",)])
        self._outcomes(plan, A=bisect.Outcome.MERGED, D=bisect.Outcome.SENT_BACK, B=bisect.Outcome.MERGED)

    def test_sort_places_an_ancestor_before_its_descendant(self) -> None:
        fixture = _GateTable(("B", "A"), contains={"B": frozenset({"A"})}, bad={"B": "X"})
        plan = fixture.finish(fixture.start(group_rows=("A", "B")))
        self.assertEqual(fixture.actions[1], bisect.Run(bisect.Purpose.BISECT, _MAIN, ("A",)))
        self._outcomes(plan, A=bisect.Outcome.MERGED, B=bisect.Outcome.SENT_BACK)

    def test_returned_ancestor_explains_the_descendants_failure(self) -> None:
        fixture = _GateTable(("A", "B"), contains={"B": frozenset({"A"})}, bad={"A": "X"})
        plan = fixture.finish(fixture.start())
        self._outcomes(plan, A=bisect.Outcome.SENT_BACK, B=bisect.Outcome.HELD_WITH_ANCESTOR)
        descendant = next(row for row in bisect.results(plan).rows if row.row == "B")
        self.assertEqual(descendant.with_rows, ("A",))
        self.assertEqual(self._states(plan, "X", rows=("A", "B")), {"EXPLAINED"})
        self.assertEqual(self._file_names(plan), set())
        self.assertEqual(fixture.publications, [])
        self._no_extra_attempts(fixture)

    def test_two_workspaces_with_equal_arguments_keep_separate_evidence(self) -> None:
        other = bisect.CommandId("other-workspace", _TEST.args)
        fixture = _GateTable(("A",), table={
            (_MAIN, ("A",)): (_Gate((_CommandResult(_TEST), _CommandResult(other, ("X",)))),),
            (_MAIN, ()): (_Gate((_CommandResult(_TEST), _CommandResult(other))),),
        })
        plan = fixture.finish(fixture.start())
        self._outcomes(plan, A=bisect.Outcome.SENT_BACK)
        self.assertEqual({entry.command for entry in plan.ledger}, {_TEST, other})
        self.assertEqual({event.entry.command for event in bisect.results(plan).events}, {other})

    def test_a_row_that_conflicts_with_main_by_itself_returns_and_the_others_run_whole(self) -> None:
        alone = bisect.MergeConflict(_MAIN, ("A", "B", "C"), "B", alone=True)
        fixture = _GateTable(("A", "B", "C"))
        plan = bisect.start(fixture.rows, fixture.contains, _MAIN, _SCOPE, alone)
        self.assertEqual(plan.conflicts, (alone,))
        self.assertEqual(plan.decided, (bisect.RowResult("B", bisect.Outcome.NEEDS_REBASE, conflict=alone),))
        self.assertEqual(bisect.next_action(plan), bisect.Run(bisect.Purpose.BISECT, _MAIN, ("A", "C")))
        plan = fixture.finish(plan)
        self.assertEqual([action.rows for action in fixture.publications], [("A", "C")])
        self.assertEqual(fixture.runs_for(bisect.Purpose.MAIN), [])
        self._outcomes(plan, A=bisect.Outcome.MERGED, B=bisect.Outcome.NEEDS_REBASE, C=bisect.Outcome.MERGED)
        self.assertEqual(bisect.Plan.from_json(_json_round_trip(plan.to_json())), plan)

    def test_a_descendant_of_a_row_that_conflicts_by_itself_is_held_with_it(self) -> None:
        alone = bisect.MergeConflict(_MAIN, ("A", "B", "C"), "B", alone=True)
        fixture = _GateTable(("A", "B", "C"), contains={"C": frozenset({"B"})})
        plan = bisect.start(fixture.rows, fixture.contains, _MAIN, _SCOPE, alone)
        self.assertEqual(bisect.next_action(plan), bisect.Run(bisect.Purpose.BISECT, _MAIN, ("A",)))
        plan = fixture.finish(plan)
        self._outcomes(plan, A=bisect.Outcome.MERGED, B=bisect.Outcome.NEEDS_REBASE,
                       C=bisect.Outcome.HELD_WITH_ANCESTOR)

    def test_a_red_whole_run_after_a_lone_conflict_starts_the_search(self) -> None:
        alone = bisect.MergeConflict(_MAIN, ("A", "B", "C"), "B", alone=True)
        fixture = _GateTable(("A", "B", "C"), bad={"C": "X"})
        plan = fixture.finish(bisect.start(fixture.rows, fixture.contains, _MAIN, _SCOPE, alone))
        self.assertEqual(len(fixture.runs_for(bisect.Purpose.MAIN)), 1)
        self._outcomes(plan, A=bisect.Outcome.MERGED, B=bisect.Outcome.NEEDS_REBASE, C=bisect.Outcome.SENT_BACK)

    def test_a_row_that_conflicts_alone_returns_after_one_observation(self) -> None:
        on_main = _conflict(_MAIN, ("A",), "A")
        fixture = _GateTable(("A", "B"), table={
            (_MAIN, ("A", "B")): (_red("X"), _GREEN),
            (_MAIN, ("A",)): (on_main,),
        })
        plan = fixture.finish(fixture.start())
        self.assertEqual(plan.conflicts, (on_main,))
        self.assertEqual(fixture.tries[(_MAIN, ("A",))], 1)
        self.assertFalse(any(entry.rows == ("A",) for entry in plan.ledger))
        self.assertFalse(any(event.entry.rows == ("A",) for event in bisect.results(plan).events))
        self._outcomes(plan, A=bisect.Outcome.NEEDS_REBASE, B=bisect.Outcome.MERGED)
        row = next(row for row in bisect.results(plan).rows if row.row == "A")
        self.assertEqual(row.with_rows, ())
        self.assertEqual(row.conflict, on_main)
        self.assertEqual(plan.search.runs_used, 0)

    def test_invalid_manifest_goes_back_as_a_selection_failure(self) -> None:
        selection = _red("select:q/Cargo.toml", command=_SELECT)
        fixture = _GateTable(("A", "B"), table={
            (_MAIN, ("A", "B")): (selection,),
            (_MAIN, ("B",)): (selection,),
            ("M+A", ("B",)): (selection,),
        })
        plan = fixture.finish(fixture.start())
        self._outcomes(plan, A=bisect.Outcome.MERGED, B=bisect.Outcome.SENT_BACK)
        self.assertEqual({(event.entry.command, event.name) for event in bisect.results(plan).events},
                         {(_SELECT, "select:q/Cargo.toml")})

    def test_different_failures_on_two_attempts_leave_the_singleton_pending(self) -> None:
        fixture = _GateTable(("A",), table={(_MAIN, ("A",)): (_red("X"), _red("Y"))})
        plan = fixture.finish(fixture.start())
        self._outcomes(plan, A=bisect.Outcome.PENDING)
        self.assertEqual(plan.stop.name, "UNSETTLED")
        self.assertEqual(fixture.runs_for(bisect.Purpose.RECHECK), [])
        self.assertEqual(fixture.tries[(_MAIN, ("A",))], 2)
        for name in ("X", "Y"):
            self.assertEqual(self._states(plan, name), {"UNEXPLAINED"})
        self.assertEqual(self._file_names(plan), {"X", "Y"})

    def test_a_main_pass_cannot_publish_after_two_incompatible_tip_results(self) -> None:
        first = _Gate((_CommandResult(_TEST, ("X",)), _CommandResult(_SECOND)))
        second = _Gate((_CommandResult(_TEST), _CommandResult(_SECOND, ("Y",))))
        fixture = _GateTable(("B", "A"), table={
            (_MAIN, ("B", "A")): (first, _GREEN),
            (_MAIN, ("A",)): (_Gate((_CommandResult(_TEST), _CommandResult(_SECOND))),),
            ("M+B", ("A",)): (first, second),
        })
        plan = fixture.finish(fixture.start())
        self._outcomes(plan, B=bisect.Outcome.MERGED, A=bisect.Outcome.PENDING)
        self.assertEqual(plan.stop.name, "UNSETTLED")
        self.assertEqual(fixture.tries[("M+B", ("A",))], 2)
        self.assertEqual([action.commit for action in fixture.publications], ["M+B"])
        self.assertNotIn(("A",), [action.rows for action in fixture.publications])

    def test_two_attempts_of_two_commands_give_the_exact_decision(self) -> None:
        commands = tuple(_Gate((first, second)) for first, second in product(
            (_CommandResult(_TEST), _CommandResult(_TEST, ("X",)), _CommandResult(_TEST, reason="No runner.")),
            (_CommandResult(_SECOND), _CommandResult(_SECOND, ("Y",)), _CommandResult(_SECOND, reason="No runner.")),
        ))
        on_tip = (*commands, _conflict("M+B", ("A",), "A"))
        for tip_pair in product(on_tip, on_tip):
            fixture = _GateTable(("B", "A"), table={
                (_MAIN, ("B", "A")): (_red("X"), _GREEN),
                ("M+B", ("A",)): tip_pair,
            })
            expected = _matrix_decision(tip_pair)
            plan = fixture.finish(fixture.start())
            witness = tip_pair
            rows = {row.row: row for row in bisect.results(plan).rows}
            self.assertIs(rows["B"].outcome, bisect.Outcome.MERGED, witness)
            row = rows["A"]
            self.assertEqual((row.outcome, plan.stop, row.failures), expected, witness)
            expected_publications = [("B",), ("A",)] if expected[0] is bisect.Outcome.MERGED else [("B",)]
            self.assertEqual([action.rows for action in fixture.publications], expected_publications, witness)
            self.assertEqual(row.with_rows, ("B",) if expected[0] is bisect.Outcome.NEEDS_REBASE else (), witness)
            self.assertIsNone(bisect.next_action(plan), witness)
            self._no_extra_attempts(fixture)

    def test_short_red_on_main_cannot_blame_a_row_for_an_unrun_command(self) -> None:
        for scope in (_SCOPE, frozenset({"q/src/lib.rs"})):
            with self.subTest(scope=scope):
                self.check_short_main(scope)

    def check_short_main(self, scope: frozenset[str]) -> None:
        row = _Gate((_CommandResult(_TEST), _CommandResult(_SECOND, ("Y",))))
        fixture = _GateTable(("A", "B"), table={
            (_MAIN, ("A", "B")): (_red("X"),),
            (_MAIN, ()): (_red("X"),),
            (_MAIN, ("A",)): (row,),
        })
        plan = fixture.start()
        for _ in range(2):
            run = self._run(plan, bisect.Purpose.MAIN, _MAIN, ())
            gate = bisect.prepare_gate(plan, run, _MAIN, "main-tree", (_TEST, _SECOND))
            assert isinstance(gate, bisect.GateToRun)
            result = bisect.GateResult(_MAIN, "main-tree", (_TEST,), {_TEST: bisect.Failed(frozenset({"X"}))})
            plan = bisect.observe(plan, gate, result)
        self.assertEqual(plan.stop, bisect.Hold.MAIN_RED)
        plan = fixture.finish(bisect.continue_after_input_refusal(plan, "B", scope))
        self.assertIsNone(bisect.next_action(plan))
        self.assertEqual(fixture.tries[_MAIN, ("A",)], 2)
        self.assertEqual(plan.stop, bisect.Hold.UNSETTLED)
        self.assertFalse(any(decision.row == "A" for decision in plan.decided))

    def test_main_pass_proves_the_same_command_after_a_scope_change(self) -> None:
        main = _Gate((_CommandResult(_SECOND), _CommandResult(_TEST, ("X",))))
        fixture = _GateTable(("A", "B"), table={
            (_MAIN, ("A", "B")): (_red("X"),),
            (_MAIN, ()): (main,),
            (_MAIN, ("A",)): (_red("Y", command=_SECOND),),
        })
        plan = fixture.start()
        for _ in range(2):
            plan = fixture.observe(plan, self._run(plan, bisect.Purpose.MAIN, _MAIN, ()))
        self.assertEqual(plan.stop, bisect.Hold.MAIN_RED)
        plan = fixture.finish(bisect.continue_after_input_refusal(plan, "B", frozenset({"q/src/lib.rs"})))
        self.assertEqual(fixture.tries[_MAIN, ("A",)], 2)
        self.assertEqual(plan.stop, bisect.Hold.DONE)
        self._outcomes(plan, A=bisect.Outcome.SENT_BACK, B=bisect.Outcome.SENT_BACK)

    def test_short_red_keeps_only_executed_evidence_and_requires_authorization(self) -> None:
        fixture = _GateTable(("A",), bad={"A": "X"})
        plan = fixture.start()
        run = self._run(plan, bisect.Purpose.MAIN, _MAIN, ())
        gate = bisect.prepare_gate(plan, run, "commit", "tree", (_TEST, _SECOND))
        assert isinstance(gate, bisect.GateToRun)
        red = bisect.Failed(frozenset({"X"}))
        for wrong in (
            bisect.GateResult("other", "tree", (_TEST,), {_TEST: red}),
            bisect.GateResult("commit", "other", (_TEST,), {_TEST: red}),
            bisect.GateResult("commit", "tree", (_SELECT,), {_SELECT: red}),
            bisect.GateResult("commit", "tree", (_TEST,), {_TEST: bisect.PASSED}),
            bisect.GateResult("commit", "tree", (_TEST,), {_TEST: bisect.NoVerdict("stopped")}),
        ):
            with self.subTest(wrong=wrong), self.assertRaisesRegex(ValueError, "must match the authorized gate"):
                _ = bisect.observe(plan, gate, wrong)
        plan = bisect.observe(plan, gate, bisect.GateResult("commit", "tree", (_TEST,), {_TEST: red}))
        loaded = bisect.Plan.from_json(_json_round_trip(plan.to_json()))
        self.assertEqual(loaded, plan)
        self.assertEqual(bisect.command_attempts(loaded, "tree", _SECOND), 0)
        again = bisect.next_action(loaded)
        assert isinstance(again, bisect.Run)
        self.assertIsInstance(bisect.prepare_gate(loaded, again, "commit", "tree", (_SECOND,)), bisect.GateToRun)

    def test_json_round_trip_keeps_different_commits_of_one_tree(self) -> None:
        fixture = _GateTable(("A",), table={(_MAIN, ("A",)): (
            _Gate((_CommandResult(_TEST, ("X",)),), commit="red-commit", tree="shared-tree"),
            _Gate(commit="green-commit", tree="shared-tree"),
        )})
        plan = fixture.start()
        plan = fixture.observe(plan, self._run(plan, bisect.Purpose.MAIN, _MAIN, ()))
        run = bisect.next_action(plan)
        assert isinstance(run, bisect.Run)
        plan = fixture.observe(plan, run)
        loaded = bisect.Plan.from_json(_json_round_trip(plan.to_json()))
        self.assertEqual(loaded, plan)
        self.assertEqual([(entry.commit, entry.tree) for entry in loaded.ledger if entry.rows == ("A",)],
                         [("red-commit", "shared-tree"), ("green-commit", "shared-tree")])
        _ = self._publication(loaded, "green-commit", ("A",))

    def test_a_failed_recheck_shares_the_pass_of_a_part_with_the_same_tree(self) -> None:
        # The recheck builds a different tree from its first run. The original failure stays open.
        # The new failure is intermittent because the green part tested that same tree.
        fixture = _GateTable(("A", "B"), table={
            (_MAIN, ("A", "B")): (
                _Gate((_CommandResult(_TEST, ("X",)),), tree="first-tree"),
                _Gate((_CommandResult(_TEST, ("X",)),), tree="part-tree"),
            ),
            (_MAIN, ("A",)): (_Gate(tree="part-tree"),),
        })
        plan = fixture.finish(fixture.start())
        self.assertEqual(fixture.runs_for(bisect.Purpose.RECHECK),
                         [bisect.Run(bisect.Purpose.RECHECK, _MAIN, ("A", "B"))])
        self.assertEqual({(event.entry.tree, event.state.name) for event in bisect.results(plan).events},
                         {("first-tree", "UNEXPLAINED"), ("part-tree", "INTERMITTENT")})

    def test_main_move_after_a_green_group_runs_the_whole_group_once(self) -> None:
        # List 5961: a move of main after a green group run split the group, so the green rows ran again in parts.
        fixture = _GateTable(("A", "B", "C"))
        plan = fixture.start()
        _ = self._publication(plan, "M+A,B,C", ("A", "B", "C"))
        for main in ("N", "P"):
            fixture.in_base[main] = frozenset()
            plan = bisect.main_moved(plan, main, _SCOPE)
            self.assertEqual(bisect.next_action(plan), bisect.Run(bisect.Purpose.BISECT, main, ("A", "B", "C")))
            self.assertEqual(bisect.Plan.from_json(_json_round_trip(plan.to_json())), plan)
        boundary = len(fixture.runs)
        plan = fixture.finish(plan)
        self.assertEqual([record.run for record in fixture.runs[boundary:]],
                         [bisect.Run(bisect.Purpose.BISECT, "P", ("A", "B", "C"))])
        self.assertEqual([action.rows for action in fixture.publications], [("A", "B", "C")])
        self._outcomes(plan, A=bisect.Outcome.MERGED, B=bisect.Outcome.MERGED, C=bisect.Outcome.MERGED)

    def test_a_red_whole_run_after_a_main_move_splits_the_group(self) -> None:
        fixture = _GateTable(("A", "B", "C"), table={("N", ("A", "B", "C")): (_red("X"),), ("N", ("C",)): (_red("X"),)})
        fixture.in_base["N"] = frozenset()
        plan = fixture.start()
        boundary = len(fixture.runs)
        plan = fixture.finish(bisect.main_moved(plan, "N", _SCOPE))
        self.assertEqual([record.run for record in fixture.runs[boundary:boundary + 2]],
                         [bisect.Run(bisect.Purpose.BISECT, "N", ("A", "B", "C")), bisect.Run(bisect.Purpose.MAIN, "N", ())])
        self._outcomes(plan, A=bisect.Outcome.MERGED, B=bisect.Outcome.MERGED, C=bisect.Outcome.SENT_BACK)

    def test_main_move_keeps_the_split_parts(self) -> None:
        # Group 7 (Dec 11): each move of main started the search again, so a main that moved often held the row.
        # A move keeps the split parts: each part of the level runs again on the new main.
        fixture = _GateTable(("A", "B", "C", "D"), bad={"A": "X", "D": "Y"})
        plan = fixture.start()
        while not any(record.run.rows == ("A",) for record in fixture.runs):
            action = bisect.next_action(plan)
            assert isinstance(action, bisect.Run)
            plan = fixture.observe(plan, action)
        fixture.in_base["N"] = frozenset()
        boundary = len(fixture.runs)
        moved = bisect.main_moved(plan, "N", _SCOPE)
        self.assertEqual(moved.parts, (("A",), ("B",), ("C",), ("D",)))
        self.assertEqual(moved.implied, ())
        plan = fixture.finish(moved)
        self.assertEqual([(record.run.purpose, record.run.rows) for record in fixture.runs[boundary:]],
                         [(bisect.Purpose.MAIN, ()), (bisect.Purpose.BISECT, ("A",)),
                          (bisect.Purpose.BISECT, ("B",)), (bisect.Purpose.BISECT, ("C",)),
                          (bisect.Purpose.BISECT, ("D",)), (bisect.Purpose.BISECT, ("B", "C")),
                          (bisect.Purpose.BISECT, ("A",)), (bisect.Purpose.BISECT, ("D",))])
        self._outcomes(plan, A=bisect.Outcome.SENT_BACK, B=bisect.Outcome.MERGED, C=bisect.Outcome.MERGED,
                       D=bisect.Outcome.SENT_BACK)

    def test_a_green_row_publishes_in_one_run_after_a_main_move(self) -> None:
        # Group 8 (Dec 12): main moved before the green row published. The green row keeps its own part, so the new
        # main needs one run of that row before it publishes. The red row runs twice on the new main.
        fixture = _GateTable(("A", "B"), bad={"A": "X"})
        plan = fixture.start()
        while not isinstance(bisect.next_action(plan), bisect.Publish):
            action = bisect.next_action(plan)
            assert isinstance(action, bisect.Run)
            plan = fixture.observe(plan, action)
        fixture.in_base["N"] = frozenset()
        boundary = len(fixture.runs)
        moved = bisect.main_moved(plan, "N", _SCOPE)
        self.assertEqual(moved.parts, (("A",), ("B",)))
        plan = fixture.finish(moved)
        self.assertEqual([(record.run.purpose, record.run.rows) for record in fixture.runs[boundary:]],
                         [(bisect.Purpose.MAIN, ()), (bisect.Purpose.BISECT, ("A",)), (bisect.Purpose.BISECT, ("B",)),
                          (bisect.Purpose.BISECT, ("A",))])
        self.assertEqual([action.rows for action in fixture.publications], [("B",)])
        self._outcomes(plan, A=bisect.Outcome.SENT_BACK, B=bisect.Outcome.MERGED)
        self._no_extra_attempts(fixture)

    def test_a_red_row_between_its_two_runs_decides_on_the_next_main(self) -> None:
        # Group 8 (Dec 12): main moved before the red row was decided. The row keeps its part and runs twice on the
        # new main. The green row runs beside its first run and publishes.
        fixture = _GateTable(("A", "B"), bad={"A": "X"})
        plan = fixture.start()
        while not any(record.run.rows == ("A",) for record in fixture.runs):
            action = bisect.next_action(plan)
            assert isinstance(action, bisect.Run)
            plan = fixture.observe(plan, action)
        fixture.in_base["N"] = frozenset()
        boundary = len(fixture.runs)
        moved = bisect.main_moved(plan, "N", _SCOPE)
        self.assertEqual(moved.parts, (("A",), ("B",)))
        plan = fixture.finish(moved)
        self.assertEqual([(record.run.purpose, record.run.base_commit, record.run.rows) for record in fixture.runs[boundary:]],
                         [(bisect.Purpose.MAIN, "N", ()), (bisect.Purpose.BISECT, "N", ("A",)),
                          (bisect.Purpose.BISECT, "N", ("B",)), (bisect.Purpose.BISECT, "N", ("A",))])
        self.assertEqual([action.rows for action in fixture.publications], [("B",)])
        self._outcomes(plan, A=bisect.Outcome.SENT_BACK, B=bisect.Outcome.MERGED)
        self._no_extra_attempts(fixture)

    def test_main_move_sends_back_a_row_that_does_not_merge_alone_before_any_gate(self) -> None:
        # List 2467 (group 7, Dec 11): a main check has no rows, so it finds no conflict. Each urgent moved main and the
        # group ran only main checks, so a row that no longer merged never went back. The move sends it back at once.
        fixture = _GateTable(("A", "B", "C"), bad={"A": "X"}, contains={"C": frozenset({"B"})})
        plan = fixture.start()
        fixture.in_base["N"] = frozenset()
        boundary = len(fixture.runs)
        moved = bisect.main_moved(plan, "N", _SCOPE, unmerged={plan.row_commits["B"]})
        self.assertEqual(len(fixture.runs), boundary)
        decided = {decision.row: decision for decision in moved.decided}
        self.assertEqual(decided["B"].outcome, bisect.Outcome.NEEDS_REBASE)
        self.assertEqual(decided["B"].conflict, bisect.MergeConflict("N", (plan.row_commits["B"],), "B", alone=True))
        self.assertEqual((decided["C"].outcome, decided["C"].with_rows), (bisect.Outcome.HELD_WITH_ANCESTOR, ("B",)))
        self.assertEqual(bisect.next_action(moved), bisect.Run(bisect.Purpose.MAIN, "N", ()))
        plan = fixture.finish(moved)
        self.assertNotIn("B", {row for record in fixture.runs[boundary:] for row in record.run.rows})
        self._outcomes(plan, A=bisect.Outcome.SENT_BACK, B=bisect.Outcome.NEEDS_REBASE,
                       C=bisect.Outcome.HELD_WITH_ANCESTOR)

    def test_main_move_with_no_row_that_merges_ends_the_plan(self) -> None:
        fixture = _GateTable(("A", "B"), bad={"A": "X"})
        plan = fixture.start()
        moved = bisect.main_moved(plan, "N", _SCOPE, unmerged={plan.row_commits[row] for row in ("A", "B")})
        self.assertIsNone(bisect.next_action(moved))
        self.assertEqual((moved.stop, moved.main_commit, moved.base_commit), (bisect.Hold.DONE, "N", "N"))
        self._outcomes(moved, A=bisect.Outcome.NEEDS_REBASE, B=bisect.Outcome.NEEDS_REBASE)

    def test_main_move_discards_publication_and_checks_new_main_first(self) -> None:
        fixture = _GateTable(("A", "B"), table={
            (_MAIN, ("A", "B")): (_red("X"),),
            ("N", ()): (_red("X"),),
        })
        plan = fixture.start()
        plan = fixture.observe(plan, self._run(plan, bisect.Purpose.MAIN, _MAIN, ()))
        plan = fixture.observe(plan, self._run(plan, bisect.Purpose.BISECT, _MAIN, ("A",)))
        plan = fixture.observe(plan, self._run(plan, bisect.Purpose.BISECT, _MAIN, ("B",)))
        _ = self._publication(plan, "M+A", ("A",))
        old_ledger = plan.ledger
        boundary = len(fixture.actions)
        new_scope = frozenset({"p/src/new.rs"})
        plan = bisect.main_moved(plan, "N", new_scope)
        self.assertEqual(plan.ledger, old_ledger)
        self.assertEqual(plan.scope, new_scope)
        _ = self._run(plan, bisect.Purpose.MAIN, "N", ())
        plan = fixture.finish(plan)
        self.assertEqual(fixture.actions[boundary:], [bisect.Run(bisect.Purpose.MAIN, "N", ())] * 2)
        self.assertEqual(plan.stop.name, "MAIN_RED")
        self.assertEqual(fixture.publications, [])
        self._outcomes(plan, A=bisect.Outcome.PENDING, B=bisect.Outcome.PENDING)
        self.assertEqual({(entry.main, entry.tree) for entry in plan.ledger if not entry.rows},
                         {(_MAIN, "tree:M:"), ("N", "tree:N:")})

    def test_a_scope_change_on_the_same_base_uses_a_larger_green_gate_or_runs_again(self) -> None:
        rows, narrow = ("A", "B"), frozenset({"p/src/lib.rs"})
        other = _SCOPE | {"p/src/new.rs"}
        for held in (False, True):
            with self.subTest(held=held):
                fixture = _GateTable(rows, contains={"B": frozenset({"A"})})
                first = fixture.start()

                def move(plan: bisect.Plan, scope: frozenset[str]) -> bisect.Plan:
                    data = plan.to_json()
                    if held:
                        # The record that an older planner saved when it found no gate for the new scope.
                        data.update(scope=sorted(scope), stage="main", publish=None, hold="held",
                                    parts=[["A"], ["B"]], implied=["B"])
                    moved = bisect.main_moved(bisect.Plan.from_json(_json_round_trip(data)), _MAIN, scope)
                    return bisect.Plan.from_json(_json_round_trip(moved.to_json()))

                _ = self._publication(move(first, narrow), "M+A,B", rows)
                self.assertEqual(fixture.tries[_MAIN, rows], 1)
                plan = move(first, other)
                plan = fixture.observe(plan, self._run(plan, bisect.Purpose.BISECT, _MAIN, rows))
                _ = self._publication(plan, "M+A,B", rows)
                self.assertEqual(fixture.tries[_MAIN, rows], 2)
                self._outcomes(fixture.finish(plan), A=bisect.Outcome.MERGED, B=bisect.Outcome.MERGED)

                # A run with no verdict holds once, then the group runs again.
                fixture.table = {(_MAIN, rows): (_STOP,)}
                plan = move(first, other)
                plan = fixture.observe(plan, self._run(plan, bisect.Purpose.BISECT, _MAIN, rows))
                self.assertIs(plan.stop, bisect.Hold.HELD)
                fixture.table = {}
                self._outcomes(fixture.finish(bisect.main_moved(plan, _MAIN, other)),
                               A=bisect.Outcome.MERGED, B=bisect.Outcome.MERGED)

        # A red gate of a larger scope is no evidence: the rows run again.
        fixture = _GateTable(rows, contains={"B": frozenset({"A"})}, table={(_MAIN, rows): (_red("X"), _GREEN)})
        plan = fixture.finish(bisect.main_moved(fixture.start(), _MAIN, narrow))
        self.assertEqual(fixture.tries[_MAIN, rows], 2)
        self._outcomes(plan, A=bisect.Outcome.MERGED, B=bisect.Outcome.MERGED)

    def test_confirmation_never_compares_against_main_from_an_older_base(self) -> None:
        fixture = _GateTable(("A",), table={
            (_MAIN, ("A",)): (_red("X"),),
            (_MAIN, ()): (_red("X"),),
            ("N", ()): (_Gate((_CommandResult(_SECOND),)),),
            ("N", ("A",)): (_red("X"),),
        })
        fixture.in_base["N"] = frozenset()
        first = fixture.finish(fixture.start())
        self.assertEqual(first.stop.name, "MAIN_RED")
        boundary = len(fixture.actions)
        moved = bisect.main_moved(first, "N", _SCOPE)
        plan = fixture.finish(moved)
        self.assertEqual(fixture.actions[boundary], bisect.Run(bisect.Purpose.MAIN, "N", ()))
        self.assertTrue(all(record.run.base_commit == "N" for record in fixture.runs[boundary:]))
        self.assertEqual({entry.command for entry in plan.ledger if entry.base == "N" and not entry.rows}, {_SECOND})
        self.assertTrue(all(entry.main == "N" for entry in plan.ledger if entry.base == "N"))
        self._outcomes(plan, A=bisect.Outcome.SENT_BACK)

    def test_different_rows_reuse_the_ledger_after_two_attempts_on_one_tree(self) -> None:
        red = _Gate((_CommandResult(_TEST, ("X",)),), tree="shared-tree")
        fixture = _GateTable(("A", "B"), table={
            (_MAIN, ("A", "B")): (red,),
            (_MAIN, ("A",)): (red,),
            (_MAIN, ("B",)): (red,),
        })
        plan = fixture.finish(fixture.start())
        self.assertEqual(fixture.tries[(_MAIN, ("B",))], 0)
        self.assertEqual(fixture.runs_for(bisect.Purpose.BISECT),
                         [bisect.Run(bisect.Purpose.BISECT, _MAIN, ("A",))])
        self.assertEqual(bisect.command_attempts(plan, "shared-tree", _TEST), 2)
        self._outcomes(plan, A=bisect.Outcome.SENT_BACK, B=bisect.Outcome.SENT_BACK)
        self._no_extra_attempts(fixture)

    def test_main_move_does_not_allow_a_third_attempt_on_the_same_tree(self) -> None:
        first = _Gate((_CommandResult(_TEST, ("X",)),), tree="candidate-tree")
        second = _Gate((_CommandResult(_TEST, ("Y",)),), tree="candidate-tree")
        main = _Gate(tree="main-tree")
        fixture = _GateTable(("A",), table={
            (_MAIN, ()): (main,),
            (_MAIN, ("A",)): (first, second),
            ("N", ()): (main,),
            ("N", ("A",)): (_Gate(tree="candidate-tree"),),
        })
        plan = fixture.finish(fixture.start())
        self.assertEqual(plan.stop.name, "UNSETTLED")
        self.assertEqual(fixture.tries[(_MAIN, ("A",))], 2)
        boundary = len(fixture.actions)
        moved = bisect.main_moved(plan, "N", _SCOPE)
        _ = self._run(moved, bisect.Purpose.MAIN, "N", ())
        moved = fixture.finish(moved)
        self.assertIsNone(bisect.next_action(moved))
        self.assertEqual(fixture.actions[boundary:], [bisect.Run(bisect.Purpose.MAIN, "N", ())])
        self.assertEqual(moved.stop.name, "UNSETTLED")
        self._outcomes(moved, A=bisect.Outcome.PENDING)
        self._no_extra_attempts(fixture)

    def test_main_move_cannot_publish_a_new_commit_with_the_same_tree(self) -> None:
        red = _Gate((_CommandResult(_TEST, ("X",)),), tree="candidate-tree")
        green = _Gate(tree="candidate-tree")
        fixture = _GateTable(("A",), table={
            (_MAIN, ("A",)): (red, green),
            ("N", ()): (_GREEN,),
            ("N", ("A",)): (green,),
        })
        plan = fixture.start()
        plan = fixture.observe(plan, self._run(plan, bisect.Purpose.MAIN, _MAIN, ()))
        plan = fixture.observe(plan, self._run(plan, bisect.Purpose.BISECT, _MAIN, ("A",)))
        _ = self._publication(plan, "M+A", ("A",))

        moved = fixture.finish(bisect.main_moved(plan, "N", _SCOPE))

        self.assertEqual(fixture.tries[("N", ("A",))], 0)
        self.assertEqual(bisect.command_attempts(moved, "candidate-tree", _TEST), 2)
        self.assertEqual(fixture.publications, [])
        self.assertIs(moved.stop, bisect.Hold.UNSETTLED)
        self._outcomes(moved, A=bisect.Outcome.PENDING)

    def test_cached_red_main_requires_the_receipts_of_both_failed_attempts(self) -> None:
        red = _Gate((_CommandResult(_TEST, ("X",)),), tree="new-main-tree")
        fixture = _GateTable(("A", "B", "C"), table={
            (_MAIN, ("A", "B", "C")): (_red("Y"),),
            (_MAIN, ("A", "B")): (red,),
            (_MAIN, ("C",)): (red,),
            ("N", ()): (red,),
        })
        plan = fixture.start()
        plan = fixture.observe(plan, self._run(plan, bisect.Purpose.MAIN, _MAIN, ()))
        plan = fixture.observe(plan, self._run(plan, bisect.Purpose.BISECT, _MAIN, ("A", "B")))
        plan = fixture.observe(plan, self._run(plan, bisect.Purpose.BISECT, _MAIN, ("C",)))
        sources = tuple(entry for entry in plan.ledger if entry.tree == red.tree)

        moved = fixture.finish(bisect.main_moved(plan, "N", _SCOPE))
        executed = _GateTable(("A",), table={(_MAIN, ("A",)): (_red("Y"),), ("N", ()): (red,)})
        executed_main = executed.finish(bisect.main_moved(executed.start(), "N", _SCOPE))

        self.assertIs(moved.stop, bisect.Hold.MAIN_RED)
        self.assertEqual(fixture.tries[("N", ())], 0)
        self.assertEqual(bisect.command_attempts(moved, red.tree, _TEST), 2)
        self.assertEqual(tuple(event.entry for event in moved.file_now), sources)
        self.assertEqual(bisect.results(moved).events, moved.file_now)
        self.assertEqual([(event.name, event.state, event.main_red) for event in moved.file_now],
                         [(event.name, event.state, event.main_red) for event in executed_main.file_now])
        self.assertEqual(len(moved.file_now), 2)
        self.assertEqual(self._file_names(moved), {"X"})

    def test_incomplete_recheck_keeps_the_original_failure_receipt(self) -> None:
        red = _Gate((_CommandResult(_TEST, ("X",)), _CommandResult(_SECOND)))
        incomplete = _Gate((_CommandResult(_TEST, ("X",)),
                            _CommandResult(_SECOND, reason="Runner unavailable.")))
        fixture = _GateTable(("A", "B"), table={(_MAIN, ("A", "B")): (red, incomplete)})
        initial = fixture.start()
        original, = [entry for entry in initial.ledger if entry.command == _TEST]
        plan = fixture.finish(initial)
        self.assertEqual(fixture.runs_for(bisect.Purpose.RECHECK),
                         [bisect.Run(bisect.Purpose.RECHECK, _MAIN, ("A", "B"))])
        self._outcomes(plan, A=bisect.Outcome.MERGED, B=bisect.Outcome.MERGED)
        entries = [entry.command for entry in plan.ledger if entry.purpose is bisect.Purpose.RECHECK]
        self.assertEqual(entries, [_TEST])
        event, = [event for event in bisect.results(plan).events if event.entry == original and event.name == "X"]
        self.assertEqual(event.state.name, "UNEXPLAINED")
        self.assertEqual(plan.stop.name, "DONE")

    def test_recheck_does_not_run_a_descendant_held_with_its_ancestor(self) -> None:
        fixture = _GateTable(("A", "C", "B"), contains={"B": frozenset({"A"})}, bad={"A": "X"}, table={
            (_MAIN, ("A", "C", "B")): (_red("X", "Y"),),
        })
        plan = fixture.finish(fixture.start())
        self._outcomes(plan, A=bisect.Outcome.SENT_BACK, C=bisect.Outcome.MERGED,
                       B=bisect.Outcome.HELD_WITH_ANCESTOR)
        self.assertFalse(any("B" in run.rows for run in fixture.runs_for(bisect.Purpose.RECHECK)))
        self.assertEqual(self._states(plan, "Y"), {"UNEXPLAINED"})

    def test_stacked_rows_finish_without_an_exponential_search(self) -> None:
        for size in (12, 32):
            with self.subTest(size=size):
                rows = tuple(f"A{index}" for index in range(size))
                first, *descendants = rows
                contains = {row: frozenset(rows[:index]) for index, row in enumerate(rows)}
                fixture = _GateTable(rows, contains=contains, bad={first: "X"})
                start = process_time()
                plan = fixture.finish(fixture.start())
                self.assertLess(process_time() - start, 2.0)
                self.assertEqual(plan.stop.name, "DONE")
                expected = dict.fromkeys(descendants, bisect.Outcome.HELD_WITH_ANCESTOR)
                expected[first] = bisect.Outcome.SENT_BACK
                self._outcomes(plan, **expected)
                self._no_extra_attempts(fixture)

    def test_order_of_failure_names_does_not_change_the_return(self) -> None:
        for attempts in ((_red("X", "Y"), _red("X")), (_red("X"), _red("X", "Y"))):
            with self.subTest(attempts=attempts):
                fixture = _GateTable(("A",), table={(_MAIN, ("A",)): attempts})
                plan = fixture.finish(fixture.start())
                row, = bisect.results(plan).rows
                self.assertIs(row.outcome, bisect.Outcome.SENT_BACK)
                self.assertEqual(row.failures, frozenset({"X"}))
                self.assertEqual(self._states(plan, "Y"), {"UNEXPLAINED"})
                self.assertEqual(fixture.tries[(_MAIN, ("A",))], 2)
                self._no_extra_attempts(fixture)

    def test_main_without_a_verdict_stays_held_when_resumed_at_the_limit(self) -> None:
        incomplete = _Gate((_CommandResult(_TEST), _CommandResult(_SECOND, reason="Runner unavailable.")))
        fixture = _GateTable(("A",), bad={"A": "X"}, table={(_MAIN, ()): (incomplete,)})
        plan = fixture.start()
        for _ in range(2):
            plan = fixture.observe(plan, self._run(plan, bisect.Purpose.MAIN, _MAIN, ()))
            self.assertEqual(plan.stop.name, "HELD")
            plan = bisect.main_moved(plan, _MAIN, _SCOPE)
        self.assertIsNone(bisect.next_action(plan))
        self.assertEqual(plan.stop.name, "HELD")
        self.assertEqual([entry.command for entry in plan.ledger if not entry.rows], [_TEST, _TEST])
        self.assertEqual(self._file_names(plan), set())
        self._outcomes(plan, A=bisect.Outcome.PENDING)
        self._no_extra_attempts(fixture)

    def test_the_search_does_not_repeat_the_original_group_gate(self) -> None:
        fixture = _GateTable(("A", "B"), bad={"A": "X", "B": "X"}, table={
            (_MAIN, ("A", "B")): (_red("X"), _GREEN),
        })
        plan = fixture.finish(fixture.start())
        self._outcomes(plan, A=bisect.Outcome.SENT_BACK, B=bisect.Outcome.SENT_BACK)
        self.assertEqual(fixture.tries[(_MAIN, ("A", "B"))], 1)
        self.assertFalse(any(record.run.base_commit == _MAIN and record.run.rows == ("A", "B")
                             for record in fixture.runs))
        self.assertEqual(fixture.publications, [])

    def test_independent_failures_return_only_the_rows_that_fail_alone(self) -> None:
        for size, count in ((2, 1), (7, 1), (32, 1), (7, 2), (7, 3), (3, 3)):
            with self.subTest(size=size, bad=count):
                rows = tuple(f"row{index}" for index in range(size))
                bad = {row: f"failure-{row}" for row in rows[-count:]}
                fixture = _GateTable(rows, bad=bad)
                plan = fixture.finish(fixture.start())
                self.assertEqual(fixture.actions[0], bisect.Run(bisect.Purpose.MAIN, _MAIN, ()))
                expected = {row: bisect.Outcome.SENT_BACK if row in bad else bisect.Outcome.MERGED for row in rows}
                self._outcomes(plan, **expected)
                # Both halves of each red part run at once: two runs per level for each bad row, its second run
                # alone, and one run of all good rows (List 2714).
                self.assertLessEqual(len(fixture.runs_for(bisect.Purpose.BISECT)),
                                     count * (2 * math.ceil(math.log2(size)) + 1) + 1)
                self._no_extra_attempts(fixture)
                self.assertFalse(any(run.purpose is bisect.Purpose.BISECT and run.rows == rows
                                     and run.base_commit == _MAIN for run in (record.run for record in fixture.runs)))


if __name__ == "__main__":
    _ = unittest.main()
