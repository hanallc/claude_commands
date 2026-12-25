"""Check the owner commands and concurrent takes in a temporary List."""

import json
import os
import re
import unittest
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from datetime import UTC
from pathlib import Path
from threading import Barrier
from typing import cast, override
from unittest.mock import call, patch

from scripts.production import list_records as r
from scripts.production import list_settings, owner_work, queue_order, readiness, record_store, staff, test_the_list, the_list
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

    def test_missing_index_keeps_the_item_in_the_read(self) -> None:
        indexed = self.queued("First check")
        missing = self.queued("Second check")
        folder = r.folder(KEEPER)
        entry, = folder.parent.glob(f".*-projection/{missing.id}.json.z")
        entry.unlink()
        with patch.object(the_list, "_load", wraps=r.load_from_store) as load:
            rows = owner_work.read(RUNNER.id)
        self.assertEqual([row.item for row in rows], [the_list.list_summary(KEEPER, item) for item in (indexed, missing)])
        self.assertEqual([call.args[1] for call in load.call_args_list], [missing.id])

    def test_read_reports_an_unreadable_folder_and_skips_an_unreadable_item(self) -> None:
        item = self.queued("Check the chart")
        folder = r.folder(KEEPER)
        _ = (folder / "L999.md").write_text("broken")
        iterdir = Path.iterdir
        for keeper in (r.AllItems.INCLUDED, KEEPER):
            with self.subTest(keeper=keeper):
                rows = owner_work.read(RUNNER.id, keeper=keeper)
                self.assertEqual([row.item.id for row in rows], [item.id])
                for blocked in (folder, record_store.state_root()) if keeper is r.AllItems.INCLUDED else (folder,):
                    def deny(path: Path) -> object:
                        if path == blocked:
                            raise PermissionError(str(path))
                        return iterdir(path)

                    with patch.object(Path, "iterdir", new=deny), self.assertRaises(r.IncompleteListScan):
                        _ = owner_work.read(RUNNER.id, keeper=keeper)

    def test_unreadable_order_keeps_rows_and_open_owners(self) -> None:
        item = self.queued("Check the chart")
        question = self.fixture.add("Ask the owner", changes={"item_type": r.ItemType.QUESTION, "owner": OTHER.id})
        _ = queue_order.path(RUNNER.id).write_text("{}")
        work = owner_work.read_many((RUNNER.id,))
        self.assertEqual(work.open_owners, frozenset({str(RUNNER.id), str(OTHER.id)}))
        result = work.by_owner[RUNNER.id]
        if not isinstance(result, owner_work.UnreadableOrder):
            self.fail("The order must report a read error.")
        self.assertEqual([row.item.id for row in result.rows], [item.id])
        summaries = [the_list.list_summary(KEEPER, record) for record in (item, question)]
        with patch.object(queue_order, "read", wraps=queue_order.read) as read:
            queued = owner_work.queued_work(summaries, START, UTC)
        read.assert_called_once_with(RUNNER.id)
        self.assertEqual(list(queued), [summaries[0].key])
        row = queued[summaries[0].key]
        self.assertNotIsInstance(row.place, int)
        self.assertEqual(row.text(), "Ready")
        with self.assertRaises(ValueError):
            _ = owner_work.read(RUNNER.id)

        _ = queue_order.path(RUNNER.id).write_text("[" * 10000 + "]" * 10000)
        nested = owner_work.queued_work(summaries, START, UTC)
        self.assertEqual(nested, queued)

    def test_queued_reasons_without_a_place_or_a_visible_dependency(self) -> None:
        item = the_list.list_summary(KEEPER, self.queued("Review the change"))
        before = replace(item, number=20, state=r.ItemState.WORKING)
        review = replace(before, number=21)
        task = replace(item, kind=r.ItemType.TASK, start_delay_hours=2,
                       blocked_by=(r.ItemDependency(before.number, r.AFTER_CONDITION),
                                   r.ItemDependency(review.number, "Review")))
        question = replace(item, number=22, kind=r.ItemType.QUESTION, is_question=True)
        unowned = replace(item, number=23, owner=r.UnassignedOwner.NOT_RECORDED)
        imported = replace(item, number=24, blocked_by=(r.ItemDependency(25, r.AFTER_CONDITION),))
        rows = owner_work.queued_work([task, before, review, question, unowned, imported], START, UTC,
                                      closed_imports=(25, before.number))
        self.assertEqual(rows[task.key].text(), "After items 20 and 21")
        self.assertEqual(rows[task.key].text(delay_items=(before.number,)), "After item 21")
        self.assertEqual(rows[imported.key].text(), "Ready")
        for row, expected in ((question, "Ready"), (unowned, "No owner")):
            self.assertNotIsInstance(rows[row.key].place, int)
            self.assertEqual(rows[row.key].text(), expected)

    def test_queued_result_has_no_reason_for_a_ready_item_or_a_style_item(self) -> None:
        item = the_list.list_summary(KEEPER, self.queued("Review the change"))
        paused = replace(item, number=20, marks=frozenset({r.ItemMark.PAUSED}))
        style = replace(item, number=21)
        with patch.object(owner_work, "style_item_numbers", return_value={item.owner: frozenset({style.number})}):
            rows = owner_work.queued_work([item, paused, style], START, UTC)
        for row, result in ((item, readiness.Ready()),
                            (paused, readiness.NotReady((readiness.HoldingMark(r.ItemMark.PAUSED),))),
                            (style, owner_work.NoResult.STYLE_ITEM)):
            self.assertEqual(rows[row.key].result, result)
        self.assertEqual([rows[row.key].text() for row in (item, paused, style)], ["Ready", "", ""])

    def test_take_rechecks_the_full_item_before_start(self) -> None:
        item = self.queued("First title")
        read = owner_work.read
        changed = item

        def change_before_rows(owner: staff.StaffId, *, keeper: staff.StaffId) -> tuple[WorkRow[r.ListSummary], ...]:
            nonlocal changed
            if changed == item:
                changed = the_list.update(keeper, item.id, {"title": "Second title"}, source="nate")
            return read(owner, keeper=keeper)

        with (patch.object(owner_work, "read", side_effect=change_before_rows) as reads,
              patch.object(the_list, "start_item", wraps=the_list.start_item) as start):
            result = owner_work.take(KEEPER, item.id, RUNNER.id, source=RUNNER.name)
        self.assertEqual(reads.call_count, 2)
        self.assertEqual(start.call_args_list, [
            call(KEEPER, item.id, {}, source=RUNNER.name, expected=item),
            call(KEEPER, item.id, {}, source=RUNNER.name, expected=changed),
        ])
        self.assertEqual(result, owner_work.Taken(r.load(KEEPER, item.id)))
        self.fixture.check_working(item.id, 1, r.WorkStep.WRITING)

    def test_two_takers_start_once(self) -> None:
        item = self.queued("Fix the chart")
        read = owner_work.read
        both_read = Barrier(2, timeout=15)

        def together(owner: staff.StaffId, *, keeper: staff.StaffId) -> tuple[WorkRow[r.ListSummary], ...]:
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

    def test_take_through_an_alias_without_a_producer(self) -> None:
        item = self.queued("Fix the chart")
        path = r.folder(KEEPER) / f"{item.id}.md"
        _ = path.write_text(re.sub(r"^producer: .*\n", "", path.read_text(), flags=re.MULTILINE))
        _ = the_list.refresh_list_projections()
        alias = r.folder(OTHER.id)
        alias.parent.mkdir(parents=True, exist_ok=True)
        alias.symlink_to(path.parent, target_is_directory=True)
        self.assertEqual(r.load(OTHER.id, item.id).producer, OTHER.id)
        rows = owner_work.read(RUNNER.id, keeper=OTHER.id)
        self.assertEqual(rows[0].item.producer, KEEPER)
        with patch.object(owner_work, "read", side_effect=[rows, AssertionError("Repeated a stable read")]):
            result = owner_work.take(OTHER.id, item.id, RUNNER.id, source=RUNNER.name)
        self.assertEqual(result, owner_work.Taken(r.load(OTHER.id, item.id)))
        self.fixture.check_working(item.id, 1, r.WorkStep.WRITING)

    def test_changed_item_requires_a_fresh_read(self) -> None:
        item = self.queued("Check the chart")
        read = owner_work.read
        snapshots: list[WorkRow[r.ListSummary]] = []
        saved = item

        def pause_after_read(owner: staff.StaffId, *, keeper: staff.StaffId) -> tuple[WorkRow[r.ListSummary], ...]:
            nonlocal saved
            rows = read(owner, keeper=keeper)
            snapshots.append(rows[0])
            if len(snapshots) == 1:
                saved = the_list.update(KEEPER, item.id, {"marks": frozenset({r.ItemMark.PAUSED})}, source="nate")
            return rows

        with patch.object(owner_work, "read", new=pause_after_read):
            result = owner_work.take(KEEPER, item.id, RUNNER.id, source=RUNNER.name)
        self.assertEqual([row.action for row in snapshots], [WorkAction.TAKE, WorkAction.NOTHING])
        self.assertEqual(result, owner_work.NotTaken(snapshots[-1]))
        self.assertEqual(r.load(KEEPER, item.id), saved)
        self.assertEqual(the_list.list_summary(KEEPER, saved), snapshots[-1].item)
        self.assertEqual(owner_work.take(KEEPER, item.id, OTHER.id, source=OTHER.name),
                         owner_work.NotTaken(owner_work.NoWork.NOT_IN_WORK))
        self.assertEqual(queue_order.read(RUNNER.id), (item.id,))
