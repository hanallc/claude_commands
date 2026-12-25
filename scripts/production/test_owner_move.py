from __future__ import annotations

import io
import json
import os
import tempfile
import unittest
from contextlib import redirect_stdout
from datetime import UTC, datetime
from pathlib import Path
from typing import override
from unittest.mock import patch

from scripts.production import list_records
from scripts.console_text.test_support import accepting_console_text
from scripts.production import list_settings, owner_move, producer_map, queue_order, staff, the_list
from scripts.production.staff_rows_test_support import OTHER, OWNER, RUNNER

MORTY = staff.StaffRow(staff.StaffId("536997b5-4415-4cb1-b683-d777e02e9a22"), "producer", "morty", staff.StaffRoot(),
                       current_session=staff.StaffId("20fa30c6-3cad-493a-b74a-0e408a93f865"))
# A showrunner with a unit of the same name as OWNER: the item's own showrunner wins.
FAR = staff.StaffRow(staff.StaffId("9b0f3a52-6f4c-4c55-9a43-0f1f3d1c2b7e"), "showrunner", "far", staff.StaffRoot(),
                   current_session=staff.StaffId("5d6e7f80-91a2-4b3c-8d4e-5f6a7b8c9d0e"))
FAR_UNIT = staff.StaffRow(staff.StaffId("c3a1e0d4-2b5f-4e8a-9d71-6a5b4c3d2e1f"), "unit", "example",
                          staff.ReportsTo(FAR.id), current_session=staff.StaffId("6e7f8091-a2b3-4c4d-9e5f-6a7b8c9d0e1f"),
                          unit_type=staff.UnitDetails("direct"))
MEMBERS = staff.StaffSnapshot((MORTY, RUNNER, OWNER, OTHER, FAR, FAR_UNIT))


class OwnerMoveTests(unittest.TestCase):
    folder: Path = Path()

    @override
    def setUp(self) -> None:
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        staff_file = root / "staff.json"
        _ = staff_file.write_text(json.dumps({"schema": 1, "rows": [row.to_json() for row in MEMBERS.rows]}))
        self.enterContext(patch.dict(os.environ, {"HOME": str(root), "STAFF_FILE": str(staff_file),
                                                  "SHOWRUNNER_STATE_DIR": str(root / "state"),
                                                  "CLAUDE_CODE_SESSION_ID": MORTY.current_session}))
        _ = os.environ.pop("CONF_DIR", None)
        config = root / ".claude/config/the_list.conf"
        config.parent.mkdir(parents=True)
        _ = config.with_name("console.conf").write_text(f"page.list.owner={MORTY.id}\n")
        _ = config.write_text("# whole: 1..\nmax_chars.latest_status=80\n# whole: 1..\nmax_chars.next_step=72\n")
        _ = self.enterContext(patch.object(the_list, "now", return_value=datetime(2026, 12, 1, 20, tzinfo=UTC)))
        self.enterContext(accepting_console_text())
        _ = self.enterContext(patch.object(the_list, "_send_assignment_notice"))
        self.folder = root / "lists"

    def add(self, title: str, *, owner: staff.StaffId = RUNNER.id, unit: str = "",
            state: list_records.ItemState = list_records.ItemState.NEW) -> list_records.ListItem:
        return the_list.add(MORTY.id, title, owner=owner, source="nate", changes={"unit": unit, "state": state})

    def test_the_unit_field_sets_the_owner_and_a_new_item_goes_to_queued(self) -> None:
        moved = self.add("Moved", unit="example")
        working = self.add("Working", unit="example.", state=list_records.ItemState.WORKING)
        kept = self.add("Kept")
        unknown = self.add("Unknown", unit="no such unit")
        by_id = self.add("By staff id", unit=FAR_UNIT.id)
        producer_item = self.add("A producer item", owner=OTHER.id, unit=OWNER.id, state=list_records.ItemState.WORKING)
        _ = self.add("A unit item", owner=OWNER.id)
        rows = {row.item.id: (row.holder, row.owner, row.state, row.note)
                for row in owner_move.owner_proposals(the_list.records(MORTY.id), MEMBERS)}
        self.assertEqual(rows, {
            moved.id: (RUNNER, OWNER, list_records.ItemState.QUEUED, ""),
            working.id: (RUNNER, OWNER, list_records.ItemState.WORKING, ""),
            kept.id: (RUNNER, RUNNER, list_records.ItemState.NEW, ""),
            unknown.id: (RUNNER, RUNNER, list_records.ItemState.NEW, "unit field 'no such unit' names no active unit"),
            by_id.id: (RUNNER, FAR_UNIT, list_records.ItemState.QUEUED, ""),
            producer_item.id: (OTHER, OWNER, list_records.ItemState.WORKING, "")})

    def test_the_producer_list_reads_the_map_of_the_owner_after_the_move(self) -> None:
        agrees = self.add("Agrees", unit="example")
        disagrees = self.add("Disagrees")

        def lookup(identity: staff.StaffId, _members: staff.StaffSnapshot) -> producer_map.MappedProducer | producer_map.NoProducer:
            if identity == OWNER.id:
                return producer_map.MappedProducer(MORTY, OWNER)
            return producer_map.NO_ROW

        items = the_list.records(MORTY.id)
        mismatches = owner_move.producer_mismatches(items, owner_move.owner_proposals(items, MEMBERS), MEMBERS, lookup)
        self.assertEqual([(row.item.id, row.owner, row.mapped) for row in mismatches],
                         [(disagrees.id, RUNNER, "the map has no producer for this owner")])
        self.assertNotIn(agrees.id, [row.item.id for row in mismatches])

    def test_the_dry_run_writes_one_list_for_each_showrunner_and_changes_no_record(self) -> None:
        item = self.add("A title | with a pipe", unit="example")
        before = (Path(os.environ["SHOWRUNNER_STATE_DIR"]) / MORTY.id / "list" / f"{item.id}.md").read_text()
        summary = owner_move.dry_run(the_list.records(MORTY.id), MEMBERS, self.folder,
                                     lambda _identity, _members: producer_map.MappedProducer(MORTY, OWNER))
        self.assertEqual(summary, "show: 1 items, 1 to another owner, 0 with a note\n"
                         + "producer field and map disagree: 0 items\n")
        self.assertIn(f"| {item.id} | show/example | Queued | New | A title / with a pipe |  |",
                      (self.folder / "show.md").read_text())
        self.assertEqual((Path(os.environ["SHOWRUNNER_STATE_DIR"]) / MORTY.id / "list" / f"{item.id}.md").read_text(),
                         before)

    def corrected(self, *rows: tuple[list_records.ListItem, str, str], dry_run: dict[str, str] | None = None) -> None:
        """Write a corrected list. The Now cell is the state at the dry run: the item state unless dry_run names it."""
        now = dry_run or {}
        self.folder.mkdir(parents=True, exist_ok=True)
        _ = (self.folder / "show.md").write_text("| Item | Owner | State | Now | Title | Note |\n| --- | --- | --- | --- | --- | --- |\n"
            + "".join(f"| {item.id} | {owner} | {state} | {now.get(item.id, item.state.value)} | {item.title} |  |\n"
                      for item, owner, state in rows))

    def test_the_write_applies_the_corrected_list_in_item_order_and_a_rerun_changes_nothing(self) -> None:
        first, second, kept = self.add("First"), self.add("Second"), self.add("Kept")
        working = self.add("Working", state=list_records.ItemState.WORKING)
        back = self.add("Back to the queue", state=list_records.ItemState.WORKING)
        later = self.add("Delivered after the dry run", state=list_records.ItemState.DELIVERED)
        self.corrected((second, "show/example", "Queued"), (first, "show/example", "Queued"), (kept, "show", "New"),
                       (working, "dwight", "Working"), (back, "show/example", "Queued"), (later, "show/example", "Working"),
                       dry_run={later.id: "Working"})
        kept_line = f"{later.id}: Working at the dry run, Delivered now: state kept\n"
        self.assertEqual(owner_move.write(MORTY.id, self.folder, MEMBERS, self.folder / "backup1.json"),
                         "6 rows read, 5 owners changed, 3 items queued, 1 states kept\n" + kept_line)
        saved = {item.id: list_records.load(MORTY.id, item.id) for item in (first, second, kept, working, back, later)}
        self.assertEqual({identity: (item.owner, item.state) for identity, item in saved.items()}, {
            first.id: (OWNER.id, list_records.ItemState.QUEUED), second.id: (OWNER.id, list_records.ItemState.QUEUED),
            kept.id: (RUNNER.id, list_records.ItemState.NEW), working.id: (OTHER.id, list_records.ItemState.WORKING),
            back.id: (OWNER.id, list_records.ItemState.QUEUED), later.id: (OWNER.id, list_records.ItemState.DELIVERED)})
        self.assertEqual(queue_order.read(OWNER.id), (first.id, second.id, back.id))
        # The write changes no producer field: the producer of each item changes it.
        self.assertEqual({item.producer for item in saved.values()}, {first.producer})
        self.assertEqual(owner_move.write(MORTY.id, self.folder, MEMBERS, self.folder / "backup2.json"),
                         "6 rows read, 0 owners changed, 0 items queued, 1 states kept\n" + kept_line)
        self.assertEqual([len(list_records.load(MORTY.id, identity).log) for identity in saved],
                         [len(item.log) for item in saved.values()])

    def test_one_bad_row_refuses_the_write_and_changes_no_record(self) -> None:
        good, bad, working = self.add("Good"), self.add("Bad"), self.add("Working", state=list_records.ItemState.WORKING)
        self.corrected((good, "show/example", "Queued"), (bad, "nobody", "Queued"), (working, "show", "New"))
        with self.assertRaises(owner_move.OwnerMoveRefused) as refused:
            _ = owner_move.write(MORTY.id, self.folder, MEMBERS, self.folder / "backup.json")
        self.assertFalse((self.folder / "backup.json").exists())
        self.assertEqual(str(refused.exception).splitlines(), [
            "The write changed no record.",
            f"show.md: {bad.id}: nobody: no active unit or showrunner or producer has this name or staff id.",
            f"show.md: {working.id}: Working cannot become New in the move"])
        self.assertEqual(list_records.load(MORTY.id, good.id).owner, RUNNER.id)

    def test_the_backup_puts_back_each_owner_state_and_queue(self) -> None:
        earlier = self.add("Earlier in the queue", owner=OWNER.id)
        _ = the_list.queue_item(MORTY.id, earlier.id, top=False, source="morty")
        first = self.add("First")
        working = the_list.update(MORTY.id, self.add("Working", state=list_records.ItemState.WORKING).id,
                                  {"work_group": "tip-a"}, source="morty")
        self.corrected((first, "show/example", "Queued"), (working, "show/example", "Queued"))
        backup = self.folder / "backup.json"
        _ = owner_move.write(MORTY.id, self.folder, MEMBERS, backup)
        self.assertEqual(queue_order.read(OWNER.id), (earlier.id, first.id, working.id))
        with self.assertRaises(owner_move.OwnerMoveRefused) as refused:
            _ = owner_move.write(MORTY.id, self.folder, MEMBERS, backup)
        self.assertEqual(str(refused.exception), f"The write changed no record.\n{backup} exists. Name a new backup file.")
        # A state that changed after the write stays; only the owner of that row goes back.
        _ = the_list.update(MORTY.id, first.id, {"state": list_records.ItemState.WORKING, "marks": frozenset({list_records.ItemMark.NEEDS_ME}),
                             "needs_me_sentence": "Say go."},
                            source="morty")
        self.assertEqual(owner_move.restore(backup),
                         ("2 rows read, 2 owners put back, 1 states put back, 2 queues put back, 1 states kept\n"
                          + f"{first.id}: New at the backup, Working now: state kept\n", False))
        restored = {item.id: list_records.load(MORTY.id, item.id) for item in (first, working)}
        self.assertEqual({identity: (item.owner, item.state, item.work_group, item.marks)
                          for identity, item in restored.items()}, {
            first.id: (RUNNER.id, list_records.ItemState.WORKING, "", {list_records.ItemMark.NEEDS_ME}),
            working.id: (RUNNER.id, list_records.ItemState.WORKING, "tip-a", set())})
        self.assertEqual((queue_order.read(OWNER.id), queue_order.read(RUNNER.id)), ((earlier.id,), ()))

    def test_the_backup_puts_back_a_queued_item_without_an_owner(self) -> None:
        item = self.add("No owner")
        list_settings.write_model(list_records.folder(MORTY.id), list_settings.Model.NEW)
        _ = the_list.queue_item(MORTY.id, item.id, top=False, source="morty")
        item = the_list.update(MORTY.id, item.id, {"owner": list_records.UnassignedOwner.NATE}, source="morty")
        self.corrected((item, "show/example", "Queued"))
        backup = self.folder / "backup.json"
        _ = owner_move.write(MORTY.id, self.folder, MEMBERS, backup)
        self.assertEqual(queue_order.read(OWNER.id), (item.id,))
        _ = owner_move.restore(backup)
        restored = list_records.load(MORTY.id, item.id)
        self.assertEqual((restored.owner, restored.state), (item.owner, list_records.ItemState.QUEUED))
        self.assertEqual(queue_order.read(OWNER.id), ())
        self.assertFalse(queue_order.path(staff.StaffId(item.owner)).exists())

    def test_a_refused_row_does_not_stop_the_restore(self) -> None:
        earlier = self.add("Earlier in the queue", owner=OWNER.id)
        _ = the_list.queue_item(MORTY.id, earlier.id, top=False, source="morty")
        task = the_list.add(MORTY.id, "No owner", owner=list_records.UnassignedOwner.NATE, source="nate",
                            changes={"item_type": list_records.ItemType.TASK, "state": list_records.ItemState.WORKING})
        other = self.add("Other")
        list_settings.write_model(list_records.folder(MORTY.id), list_settings.Model.NEW)
        self.corrected((task, "show/example", "Working"), (other, "show/example", "Queued"))
        backup = self.folder / "backup.json"
        _ = owner_move.write(MORTY.id, self.folder, MEMBERS, backup)
        self.assertEqual(queue_order.read(OWNER.id), (earlier.id, other.id))
        self.assertEqual(owner_move.restore(backup),
                         ("2 rows read, 1 owners put back, 1 states put back, 2 queues put back, 0 states kept\n"
                          + f"{task.id}: not put back. Give the Task or Scheduled item an owner.\n", True))
        restored = [list_records.load(MORTY.id, item.id) for item in (task, other)]
        self.assertEqual([(item.owner, item.state) for item in restored],
                         [(OWNER.id, list_records.ItemState.WORKING), (RUNNER.id, list_records.ItemState.NEW)])
        self.assertEqual(queue_order.read(OWNER.id), (earlier.id,))

    def test_the_restore_command_reports_a_row_that_does_not_load(self) -> None:
        damaged, other = self.add("Damaged"), self.add("Other")
        self.corrected((damaged, "show/example", "Queued"), (other, "show/example", "Queued"))
        backup = self.folder / "backup.json"
        _ = owner_move.write(MORTY.id, self.folder, MEMBERS, backup)
        self.assertEqual(queue_order.read(OWNER.id), (damaged.id, other.id))
        record = list_records.item_store(MORTY.id).path(damaged.id)
        text = record.read_text(encoding="utf-8")
        _ = record.write_text("{", encoding="utf-8")
        with redirect_stdout(io.StringIO()) as output:
            self.assertEqual(owner_move.main(["--restore", str(backup)]), 1)
        summary, refused = output.getvalue().splitlines()
        self.assertEqual(summary, "2 rows read, 1 owners put back, 1 states put back, 2 queues put back, 0 states kept")
        self.assertTrue(refused.startswith(f"{damaged.id}: not put back. "))
        restored = list_records.load(MORTY.id, other.id)
        self.assertEqual((restored.owner, restored.state), (RUNNER.id, list_records.ItemState.NEW))
        self.assertEqual(queue_order.read(OWNER.id), ())
        _ = record.write_text(text, encoding="utf-8")
        with redirect_stdout(io.StringIO()):
            self.assertEqual(owner_move.main(["--restore", str(backup)]), 0)
        self.assertEqual(list_records.load(MORTY.id, damaged.id).owner, RUNNER.id)


if __name__ == "__main__":
    _ = unittest.main()
