"""Resume copies of real group records under the current planner."""
from __future__ import annotations

import gzip
import os
import tempfile
import unittest
from pathlib import Path
from typing import cast, final, override
from unittest.mock import patch

from scripts.production import merge_bisect as bisect
from scripts.production.merge_group_record import load

_FIXTURES = Path(__file__).parent / "fixtures" / "groups"
# Group 7 held 5127b195dd for hours while main moved six times (Dec 11).
_GROUP_7 = "g-20261210T162106-6ba85552"
# Group 3 stopped with no verdict before any row was decided (Dec 10).
_GROUP_3 = "g-20261210T095208-9b6397be"
_RED = "5127b195dd5f4d67364e04caf0af32f8a7362d9f"
_CONFLICTS = frozenset({"0761601d668f40c53afefbd55ef3674c0b344ffc", "24fd8aa296945b58441102ebee1b96a22bde47f6"})
_COMMAND = bisect.CommandId(".", ("verify.sh", "test"))
_RUN_LIMIT = 40


def _result(plan: bisect.Plan, run: bisect.Run, red: frozenset[str]) -> bisect.GateResult | bisect.MergeConflict:
    conflicts = sorted(_CONFLICTS.intersection(run.rows))
    if conflicts:
        return bisect.MergeConflict(run.base_commit, tuple(plan.row_commits[row] for row in run.rows), conflicts[0],
                                    alone=True)
    tag = f"{run.base_commit}:{','.join(run.rows)}"
    result = bisect.Failed(frozenset({"test_gate"})) if red.intersection(run.rows) else bisect.Passed()
    return bisect.GateResult(tag, tag, (_COMMAND,), {_COMMAND: result})


def _outcome(plan: bisect.Plan, row: str) -> bisect.Outcome:
    return next((decision.outcome for decision in plan.decided if decision.row == row), bisect.Outcome.PENDING)


@final
class SavedGroupRecordTests(unittest.TestCase):
    @override
    def setUp(self) -> None:
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        groups = root / "groups"
        groups.mkdir()
        for fixture in _FIXTURES.glob("*.json.gz"):
            _ = (groups / fixture.name.removesuffix(".gz")).write_bytes(gzip.decompress(fixture.read_bytes()))
        _ = cast(object, self.enterContext(patch.dict(os.environ, {"GATE_STATE_DIR": str(root)})))

    def _resume(self, group_id: str, main: str) -> bisect.Plan:
        record = load(group_id)
        plan = record.resume_plan(main, main, record.scope).plan
        assert plan is not None
        return plan

    def _drive(self, plan: bisect.Plan, red: frozenset[str], *, move_every: int = 0) -> tuple[bisect.Plan, list[bisect.Run]]:
        """Run each round of search runs at once. With move_every, main moves after that many rounds."""
        runs: list[bisect.Run] = []
        rounds = 0
        while (action := bisect.next_action(plan)) is not None:
            if isinstance(action, bisect.Publish):
                plan = bisect.published(plan, action, f"tip-{len(runs)}")
                continue
            self.assertLess(len(runs), _RUN_LIMIT)
            if move_every and rounds and rounds % move_every == 0:
                failed_alone = {row for run in runs if len(run.rows) == 1 and red.intersection(run.rows)
                                for row in run.rows}
                plan = bisect.main_moved(plan, f"{rounds // move_every:040d}", plan.scope)
                pending = {row for row in plan.rows if _outcome(plan, row) is bisect.Outcome.PENDING}
                # A move keeps the split parts, so a row that failed alone stays in a part (group 7, Dec 11).
                self.assertLessEqual(failed_alone & pending, {row for part in plan.parts for row in part})
                rounds += 1
                continue
            rounds += 1
            for run in bisect.search_runs(plan):
                if run in bisect.search_runs(plan):
                    runs.append(run)
                    plan = bisect.observe_search(plan, run, _result(plan, run, red))
        return plan, runs

    def test_group_7_returns_its_red_row_after_its_second_run_alone(self) -> None:
        plan, runs = self._drive(self._resume(_GROUP_7, "f" * 40), frozenset({_RED}))

        self.assertIs(runs[0].purpose, bisect.Purpose.MAIN)
        alone = [index for index, run in enumerate(runs) if run.rows == (_RED,)]
        self.assertEqual(len(alone), 2)
        self.assertEqual(_outcome(plan, _RED), bisect.Outcome.SENT_BACK)
        self.assertNotIn(_RED, {row for run in runs[alone[-1] + 1:] for row in run.rows})
        # One main run, two conflict runs, both halves at each of five levels, two runs alone and one run of the
        # rest (List 2714).
        self.assertLessEqual(len(runs), 16)
        self.assertIsNone(plan.hold)

    def test_group_7_returns_each_conflict_row_at_its_first_prepare(self) -> None:
        plan = self._resume(_GROUP_7, "f" * 40)
        runs = 0
        while (action := bisect.next_action(plan)) is not None:
            if isinstance(action, bisect.Publish):
                plan = bisect.published(plan, action, f"tip-{runs}")
                continue
            result = _result(plan, action, frozenset({_RED}))
            plan = bisect.observe(plan, action, result)
            runs += 1
            if isinstance(result, bisect.MergeConflict):
                self.assertIs(_outcome(plan, result.row), bisect.Outcome.NEEDS_REBASE)

        self.assertEqual({_outcome(plan, row) for row in _CONFLICTS}, {bisect.Outcome.NEEDS_REBASE})
        self.assertLessEqual(runs, 16)

    def test_group_7_ends_while_main_moves(self) -> None:
        for move_every in (3, 5, 8):
            with self.subTest(move_every=move_every):
                plan, _ = self._drive(self._resume(_GROUP_7, "f" * 40), frozenset({_RED}), move_every=move_every)

                self.assertEqual(_outcome(plan, _RED), bisect.Outcome.SENT_BACK)
                self.assertEqual({_outcome(plan, row) for row in _CONFLICTS}, {bisect.Outcome.NEEDS_REBASE})
                self.assertFalse([row for row in plan.rows if _outcome(plan, row) is bisect.Outcome.PENDING])

    def test_group_3_resumes_and_merges_every_row(self) -> None:
        plan, _ = self._drive(self._resume(_GROUP_3, "f" * 40), frozenset())

        self.assertIsNone(plan.hold)
        self.assertEqual({_outcome(plan, row) for row in plan.rows}, {bisect.Outcome.MERGED})


if __name__ == "__main__":
    _ = unittest.main()
