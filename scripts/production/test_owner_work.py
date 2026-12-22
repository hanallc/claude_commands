"""Check the owner commands and concurrent takes in a temporary List."""

import json
import os
import unittest
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from threading import Barrier
from typing import cast, override
from unittest.mock import patch

from scripts.production import list_records as r
from scripts.production import list_settings, owner_work, queue_order, staff, test_the_list, the_list
from scripts.production.staff_rows_test_support import OTHER, RUNNER
from scripts.production.test_the_list import MORTY, START
from scripts.production.work_read import WorkAction, WorkRow

KEEPER = MORTY.id


class OwnerWorkTests(unittest.TestCase):
    def __init__(self, methodName: str = "runTest") -> None:
        super().__init__(methodName)
        self.fixture: test_the_list.TheListTests = test_the_list.TheListTests()

    @override
    def setUp(self) -> None:
        self.addCleanup(self.fixture.doCleanups)
        self.fixture.setUp()
        _ = os.environ.pop("SHOWRUNNER_STATE_DIR", None)
        list_settings.write_model(r.folder(KEEPER), list_settings.Model.NEW)

    def queued(self, title: str) -> r.ListItem:
        item = self.fixture.add(title, changes={"item_type": r.ItemType.BUG})
        return the_list.queue_item(KEEPER, item.id, top=False, source=RUNNER.name)

    def test_queue_and_take_commands(self) -> None:
        held = self.queued("Check the chart")
        _ = the_list.update(KEEPER, held.id, {"marks": frozenset({r.ItemMark.PAUSED})}, source="nate")
        ready = self.queued("Fix the chart")
        args = ("queue", "--owner", RUNNER.id)
        code, output, errors = self.fixture.command(*args, "--json")
        self.assertEqual((code, errors), (0, ""))
        self.assertEqual(cast(object, json.loads(output)), {"owner": RUNNER.id, "items": [
            {"id": held.id, "title": held.title, "state": "Queued", "place": 1, "work_group": None,
             "mark": "Paused", "top": False, "action": "nothing", "reasons": ["Paused"], "step": None},
            {"id": ready.id, "title": ready.title, "state": "Queued", "place": 2, "work_group": None,
             "mark": None, "top": False, "action": "take", "reasons": [], "step": None},
        ]})
        code, output, errors = self.fixture.command(*args)
        self.assertEqual((code, errors), (0, ""))
        self.assertRegex(output, r"nothing\s+Paused")
        self.assertIn("take", output)
        with patch.dict(os.environ, {"CLAUDE_CODE_SESSION_ID": RUNNER.current_session}):
            code, output, errors = self.fixture.command("take", held.id)
            self.assertEqual((code, errors), (0, ""))
            self.assertRegex(output, r"^not taken: Queued.*nothing.*Paused")
            self.assertEqual(self.fixture.command("take", ready.id), (0, f"{ready.id} Working\n", ""))
        self.assertEqual(queue_order.read(RUNNER.id), (held.id,))

        code, output, errors = self.fixture.command(*args, "--json")
        self.assertEqual((code, errors), (0, ""))
        rows = cast(dict[str, list[dict[str, object]]], json.loads(output))["items"]
        self.assertEqual([(row["id"], row["step"]) for row in rows], [(ready.id, "writing"), (held.id, None)])
        code, output, errors = self.fixture.command(*args)
        self.assertEqual((code, errors), (0, ""))
        self.assertEqual(output.splitlines(), [
            f"Working\t\t{ready.id}\t\t\tFix the chart\tcontinue\t\twriting",
            f"Queued\t1\t{held.id}\tPaused\t\tCheck the chart\tnothing\tPaused\t"])

    def test_two_takers_start_once(self) -> None:
        item = self.queued("Fix the chart")
        read = owner_work.read
        both_read = Barrier(2, timeout=15)

        def together(owner: staff.StaffId, *, keeper: staff.StaffId) -> tuple[WorkRow, ...]:
            rows = read(owner, keeper=keeper)
            if rows[0].action is WorkAction.TAKE:
                _ = both_read.wait()
            return rows

        with (patch.object(owner_work, "read", new=together),
              patch.object(the_list, "save_item", wraps=the_list.save_item) as save,
              ThreadPoolExecutor(max_workers=2) as pool):
            attempts = [pool.submit(owner_work.take, KEEPER, item.id, RUNNER.id, source=RUNNER.name)
                        for _ in range(2)]
            results = [attempt.result() for attempt in attempts]
        self.assertEqual(save.call_count, 1)
        saved = r.load(KEEPER, item.id)
        self.fixture.check_working(item.id, 1, r.WorkStep.WRITING)
        self.assertEqual(saved.eta, r.EtaStatus.NO_ETA_YET)
        self.assertTrue(any(entry.source == RUNNER.name and entry.time == START for entry in saved.log[len(item.log):]))
        self.assertEqual(queue_order.read(RUNNER.id), ())
        current, = owner_work.read(RUNNER.id)
        self.assertIs(current.action, WorkAction.CONTINUE)
        self.assertCountEqual(results, [owner_work.Taken(saved), owner_work.NotTaken(current)])

    def test_take_uses_the_keepers_folder(self) -> None:
        item = self.queued("Fix the chart")
        old = replace(item, title="Old chart", marks=frozenset({r.ItemMark.PAUSED}))
        store = r.item_store(RUNNER.id)
        with store.locked():
            the_list.save_item(store, old)
        result = owner_work.take(KEEPER, item.id, RUNNER.id, source=RUNNER.name)
        self.fixture.check_working(item.id, 1, r.WorkStep.WRITING)
        self.assertEqual(result, owner_work.Taken(r.load(KEEPER, item.id)))
        self.assertEqual(r.load(RUNNER.id, item.id), old)

    def test_changed_item_requires_a_fresh_read(self) -> None:
        item = self.queued("Check the chart")
        read = owner_work.read
        snapshots: list[WorkRow] = []

        def pause_after_read(owner: staff.StaffId, *, keeper: staff.StaffId) -> tuple[WorkRow, ...]:
            rows = read(owner, keeper=keeper)
            snapshots.append(rows[0])
            if len(snapshots) == 1:
                _ = the_list.update(KEEPER, item.id, {"marks": frozenset({r.ItemMark.PAUSED})}, source="nate")
            return rows

        with patch.object(owner_work, "read", new=pause_after_read):
            result = owner_work.take(KEEPER, item.id, RUNNER.id, source=RUNNER.name)
        self.assertEqual([row.action for row in snapshots], [WorkAction.TAKE, WorkAction.NOTHING])
        self.assertEqual(result, owner_work.NotTaken(snapshots[-1]))
        self.assertEqual(r.load(KEEPER, item.id), snapshots[-1].item)
        self.assertEqual(owner_work.take(KEEPER, item.id, OTHER.id, source=OTHER.name),
                         owner_work.NotTaken(owner_work.NoWork.NOT_IN_WORK))
        self.assertEqual(queue_order.read(RUNNER.id), (item.id,))
