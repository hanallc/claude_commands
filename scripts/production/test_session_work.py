"""Check the List work that staff sessions receive."""

from dataclasses import replace
import os
from pathlib import Path
import unittest

from scripts.production import list_records, list_settings, owner_work, queue_order, session_work, staff
from scripts.production import test_the_list, the_list, unit_queue_map
from scripts.production.staff_rows_test_support import OTHER, OWNER, RUNNER

KEEPER = test_the_list.MORTY.id


def temporary_list(case: unittest.TestCase) -> Path:
    fixture = test_the_list.TheListTests()
    case.addCleanup(fixture.doCleanups)
    fixture.setUp()
    _ = os.environ.pop("SHOWRUNNER_STATE_DIR", None)
    os.environ["UNIT_QUEUE_STATE_DIR"] = str(fixture.root / "queues")
    unit_queue_map.state_root().mkdir()
    list_settings.write_model(list_records.folder(KEEPER), list_settings.Model.NEW)
    return fixture.root


def queued(owner: staff.StaffRow, title: str) -> list_records.ListItem:
    item = the_list.add(KEEPER, title, owner=owner.id, source="nate", changes={"item_type": list_records.ItemType.BUG})
    return the_list.queue_item(KEEPER, item.id, top=False, source="nate")


class SessionWorkTests(unittest.TestCase):
    def test_staff_work_at_start_and_restart(self) -> None:
        _ = temporary_list(self)
        self.assertEqual(session_work.text(None), "")
        for row in (OWNER, RUNNER, OTHER):
            with self.subTest(role=row.kind):
                self.assertEqual(session_work.text(row), "")
                unit_queue_map.save(row.id, ())
                self.assertIn("no work", session_work.text(row))
                reminder = f"the_list.py queue --owner {row.id}"
                self.assertIn(reminder, session_work.text(row))
                held = queued(row, "Check the text")
                _ = the_list.update(KEEPER, held.id, {"marks": frozenset({list_records.ItemMark.PAUSED})}, source="nate")
                ready = queued(row, "Repair the page")
                context = session_work.text(row)
                self.assertEqual(context.splitlines()[1:-1], [
                    f"{held.id}\tCheck the text\tQueued\t1\t\tnothing\tPaused",
                    f"{ready.id}\tRepair the page\tQueued\t2\t\ttake\t"])
                self.assertIn("the_list.py take L<n>", context)
                self.assertIn("the_list.py design-take --id L<n> --run <design run>", context)
                self.assertIn("continue-design", context)
                self.assertIn(reminder, context)
                _ = owner_work.take(KEEPER, ready.id, row.id, source=row.name)
                restart = session_work.text(row)
                self.assertIn(f"{ready.id}\tRepair the page\tWorking\t\twriting\tcontinue", restart)
                self.assertEqual(session_work.text(row), restart)
        self.assertEqual(session_work.text(replace(OWNER, kind="worker")), "")
        self.assertEqual(session_work.text(replace(OWNER, paused=staff.Paused("today", "nate", "hold"))), "")
        legacy = replace(OTHER, unknown_fields={staff.LEGACY_PRODUCER_MARK: True})
        self.assertEqual(session_work.text(legacy), "")
        _ = queue_order.path(OWNER.id).write_text("{}")
        failure = session_work.text(OWNER)
        self.assertEqual(len(failure.splitlines()), 1)
        self.assertIn("queue order", failure)
        self.assertIn(f"the_list.py queue --owner {OWNER.id}", failure)
