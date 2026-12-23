"""Check scheduled notices and the owner's next read in a temporary List."""

import json
import os
import shutil
import sys
import time
import unittest
from dataclasses import replace
from datetime import datetime, timedelta
from typing import cast, override
from unittest.mock import patch

from scripts.agents import remote
from scripts.lib import operation_deadline
from scripts.lib.file_lock import LockResult, exclusive
from scripts.lint.memory_test_support import write_config_fixture
from scripts.list_copy import box, manifest
from scripts.production import list_records as r
from scripts.production import list_settings, staff, test_the_list, the_list
from scripts.production.list_records import ItemMark, ItemState, ItemType
from scripts.production.staff_rows_test_support import OTHER, RUNNER
from scripts.production.test_list_workflows import KEEPER
from scripts.production.test_the_list import START

DUE = START + timedelta(hours=1)
LATER = DUE + timedelta(hours=1)


def turn(moment: datetime) -> None:
    with (patch.object(remote, "local_machine", return_value=staff.OWNER_MACHINE),
          patch.object(the_list, "now", return_value=moment), test_the_list.fixed_scheduled_clock()):
        the_list.fire_scheduled(test_the_list.UPKEEP_INTERVAL)


def receipts(item: r.ListItem) -> list[datetime]:
    return [entry.what.not_before for entry in item.log if isinstance(entry.what, r.NotBeforePassed)]


class WakeTests(unittest.TestCase):
    def __init__(self, methodName: str = "runTest") -> None:
        super().__init__(methodName)
        self.fixture: test_the_list.TheListTests = test_the_list.TheListTests()
        self.sent: list[tuple[staff.StaffId, str]] = []

    @override
    def setUp(self) -> None:
        self.addCleanup(self.fixture.doCleanups)
        self.fixture.setUp()
        _ = os.environ.pop("SHOWRUNNER_STATE_DIR", None)
        list_settings.write_model(r.folder(KEEPER), list_settings.Model.NEW)
        _ = self.enterContext(patch.object(the_list, "_send_assignment_notice", new=self.record))

    def record(self, recipient: staff.StaffRow, text: str, *, once_key: str = "") -> None:
        self.assertIn("can start", text)
        self.sent.append((recipient.id, once_key))

    def set_time(self, item: r.ListItem, value: str) -> r.ListItem:
        code, output, errors = self.fixture.command("update", item.id, "--not-before", value, "--source", "morty")
        self.assertEqual(code, 0, output + errors)
        return r.load(KEEPER, item.id)

    def queued(self, *, owner: r.ItemOwner = RUNNER.id) -> r.ListItem:
        item = the_list.add(KEEPER, "Check the chart", owner=owner, source="nate",
                            changes={"state": ItemState.QUEUED, "item_type": ItemType.BUG})
        return self.set_time(item, DUE.isoformat())

    def test_due_once_then_move_and_remove(self) -> None:
        item = self.queued()
        self.assertEqual(item.not_before, DUE)
        turn(START)
        self.assertEqual(self.sent, [])
        turn(DUE)
        turn(DUE)
        self.assertEqual(self.sent, [(RUNNER.id, f"not-before:{item.number}:{DUE.isoformat()}")])
        self.assertEqual(receipts(r.load(KEEPER, item.id)), [DUE])
        _ = self.set_time(item, LATER.isoformat())
        turn(DUE)
        self.assertEqual(len(self.sent), 1)
        turn(LATER)
        self.assertEqual(receipts(r.load(KEEPER, item.id)), [DUE, LATER])
        removed = LATER + timedelta(minutes=1)
        with patch.object(the_list, "now", return_value=removed):
            _ = self.set_time(item, (removed + timedelta(days=1)).isoformat())
            saved = self.set_time(item, "none")
        self.assertEqual(saved.not_before, removed)
        turn(removed)
        self.assertEqual(self.sent, [(RUNNER.id, f"not-before:{item.number}:{time.isoformat()}")
                                     for time in (DUE, LATER, removed)])
        self.assertEqual(receipts(r.load(KEEPER, item.id)), [DUE, LATER, removed])

    def test_owner_moves_and_removes_the_time(self) -> None:
        item = self.queued()
        with patch.dict(os.environ, {"CODEX_THREAD_ID": RUNNER.current_session}):
            for value, expected in ((LATER.isoformat(), LATER), ("none", START)):
                with self.subTest(value=value):
                    result = self.fixture.command("update", "--id", item.id, "--not-before", value)
                    self.assertEqual(result, (0, "", ""))
                    self.assertEqual(r.load(KEEPER, item.id).not_before, expected)
        turn(START)
        self.assertEqual(receipts(r.load(KEEPER, item.id)), [START])

    def test_update_help_names_the_time_only_in_the_new_model(self) -> None:
        item = self.fixture.add(changes={"producer": OTHER.id, "item_type": ItemType.BUG})
        for model in list_settings.Model:
            list_settings.write_model(r.folder(KEEPER), model)
            for caller in (RUNNER, OTHER):
                with self.subTest(model=model, caller=caller.name), patch.dict(
                        os.environ, {"CODEX_THREAD_ID": caller.current_session}):
                    code, output, error = self.fixture.command("update", "--id", item.id, "--requested-by", "nate")
                    self.assertEqual((code, output), (1, ""))
                    self.assertIn("--eta", error)
                    self.assertEqual("--not-before" in error, model is list_settings.Model.NEW)

    def test_repair_between_two_sends_that_use_the_whole_turn(self) -> None:
        with patch.object(list_settings, "now", return_value=START - timedelta(minutes=1)):
            list_settings.write_model(r.folder(KEEPER), list_settings.Model.OLD)
            list_settings.write_model(r.folder(KEEPER), list_settings.Model.NEW)
        first = self.queued()
        leader = self.fixture.add("Prepare the chart", changes={"item_type": ItemType.TASK})
        follower = self.fixture.add("Review the chart", changes={
            "item_type": ItemType.TASK, "blocked_by": (r.ItemDependency(leader.number, r.AFTER_CONDITION),)})
        second = self.queued()
        _ = self.fixture.add("Check the labels")
        with patch.object(the_list, "_start_followers", side_effect=SystemExit), self.assertRaises(SystemExit):
            _ = the_list.close(KEEPER, leader.id, "Done.", source="nate")
        now = 0.0

        def spend_turn(recipient: staff.StaffRow, text: str, *, once_key: str) -> None:
            nonlocal now
            self.record(recipient, text, once_key=once_key)
            if once_key.startswith("not-before:"):
                now += 5

        with (patch.object(remote, "local_machine", return_value=staff.OWNER_MACHINE),
              patch.object(the_list, "now", return_value=DUE),
              patch.object(the_list, "_send_assignment_notice", new=spend_turn),
              patch.object(time, "monotonic", side_effect=lambda: now),
              patch.object(the_list, "monotonic", side_effect=lambda: now)):
            for wake in (first, second):
                with operation_deadline.within(now + 5):
                    the_list.fire_scheduled(test_the_list.UPKEEP_INTERVAL)
                self.assertEqual(receipts(r.load(KEEPER, wake.id)), [DUE])
        self.fixture.check_working(follower.id, 1, r.WorkStep.TASK_WORKING)
        self.assertEqual(len(self.sent), 3)
        self.assertTrue(self.sent[1][1].startswith("list-follower:"))

    def test_time_requires_a_zone(self) -> None:
        item = self.queued()
        code, output, errors = self.fixture.command("update", item.id, "--not-before", "2026-11-18T12:00",
                                                    "--source", "morty")
        self.assertNotEqual(code, 0, output + errors)
        self.assertEqual(r.load(KEEPER, item.id), item)

    def test_other_holds_keep_their_own_notice(self) -> None:
        first = self.fixture.add("Prepare the chart", changes={"item_type": ItemType.TASK})
        waiting = self.fixture.add("Review the chart", changes={
            "state": ItemState.QUEUED, "item_type": ItemType.BUG, "marks": frozenset({ItemMark.BLOCKED}),
            "blocked_by": (r.ItemDependency(first.number, r.AFTER_CONDITION),)})
        item = self.set_time(waiting, DUE.isoformat())
        turn(DUE)
        saved = r.load(KEEPER, item.id)
        self.assertEqual((saved.state, saved.marks, saved.blocked_by), (ItemState.QUEUED, item.marks, item.blocked_by))
        self.assertEqual(receipts(saved), [DUE])
        self.assertEqual(self.sent, [(RUNNER.id, f"not-before:{item.number}:{DUE.isoformat()}")])
        with patch.object(the_list, "now", return_value=LATER):
            _ = the_list.close(KEEPER, first.id, "Done.", source="nate")
            self.assertEqual(len(self.sent), 1)
            self.assertEqual(r.load(KEEPER, item.id).marks, item.marks)
            _ = the_list.update(KEEPER, item.id, {"marks": r.NO_ITEM_MARKS}, source="runner")
            _ = the_list.close(KEEPER, first.id, "Done.", source="nate")
        self.assertEqual(len(self.sent), 2)
        self.assertTrue(self.sent[1][1].startswith("list-follower:"))

    def test_owner_assigned_late_or_changed_early(self) -> None:
        missing = self.queued(owner=r.UnassignedOwner.NOT_RECORDED)
        moved = self.queued()
        _ = the_list.update(KEEPER, moved.id, {"owner": OTHER.id}, source="morty")
        turn(DUE)
        self.assertEqual(receipts(r.load(KEEPER, missing.id)), [])
        self.assertEqual(self.sent, [(OTHER.id, f"not-before:{moved.number}:{DUE.isoformat()}")])
        with patch.object(the_list, "now", return_value=LATER):
            _ = the_list.update(KEEPER, missing.id, {"owner": RUNNER.id}, source="morty")
        turn(LATER)
        self.assertEqual(self.sent[1:], [(RUNNER.id, f"not-before:{missing.number}:{DUE.isoformat()}")])
        self.assertEqual(receipts(r.load(KEEPER, missing.id)), [DUE])

    def test_return_to_queue_after_due_time(self) -> None:
        item = self.queued()
        _ = the_list.work_on_now(KEEPER, item.id, "start")
        turn(DUE)
        self.assertEqual((self.sent, receipts(r.load(KEEPER, item.id))), ([], []))
        with patch.object(the_list, "now", return_value=LATER):
            _ = the_list.queue_item(KEEPER, item.id, top=False, source="runner")
        turn(LATER)
        self.assertEqual(self.sent, [(RUNNER.id, f"not-before:{item.number}:{DUE.isoformat()}")])

    def test_first_turn_after_cutover(self) -> None:
        folder = r.folder(KEEPER)
        list_settings.write_model(folder, list_settings.Model.OLD)
        item = self.fixture.add(changes={"state": ItemState.QUEUED, "item_type": ItemType.BUG})
        store = r.item_store(KEEPER)
        with store.locked():
            the_list.save_item(store, replace(item, not_before=DUE))
        with patch.object(list_settings, "now", return_value=LATER):
            list_settings.write_model(folder, list_settings.Model.NEW)
        turn(LATER)
        self.assertEqual(self.sent, [(RUNNER.id, f"not-before:{item.number}:{DUE.isoformat()}")])
        self.assertEqual(receipts(r.load(KEEPER, item.id)), [DUE])

    def test_failure_does_not_stop_the_next_item(self) -> None:
        first, second = self.queued(), self.queued()

        def fail_first(recipient: staff.StaffRow, text: str, *, once_key: str) -> None:
            self.record(recipient, text, once_key=once_key)
            if once_key.startswith(f"not-before:{first.number}:"):
                raise r.ListError("No route")

        with patch.object(the_list, "_send_assignment_notice", new=fail_first):
            turn(LATER)
        self.assertEqual(receipts(r.load(KEEPER, first.id)), [])
        self.assertEqual(receipts(r.load(KEEPER, second.id)), [DUE])
        turn(LATER)
        self.assertEqual(receipts(r.load(KEEPER, first.id)), [DUE])
        self.assertEqual([key for owner, key in self.sent if owner == RUNNER.id],
                         [f"not-before:{item.number}:{DUE.isoformat()}" for item in (first, second, first)])

    def test_time_changes_during_send(self) -> None:
        item = self.queued()

        def move(recipient: staff.StaffRow, text: str, *, once_key: str) -> None:
            self.record(recipient, text, once_key=once_key)
            with exclusive(r.item_store(KEEPER).lock_path(), wait=False) as lock:
                self.assertIs(lock, LockResult.ACQUIRED)
            saved = self.set_time(item, LATER.isoformat())
            self.assertEqual(receipts(saved), [])

        with patch.object(the_list, "_send_assignment_notice", new=move):
            turn(DUE)
        self.assertEqual(receipts(r.load(KEEPER, item.id)), [])
        turn(LATER)
        self.assertEqual(receipts(r.load(KEEPER, item.id)), [LATER])
        self.assertEqual(len(self.sent), 2)

    @unittest.skipUnless(shutil.which("bwrap"), "This machine has no bwrap.")
    def test_idle_role_in_sealed_copy(self) -> None:
        item = self.queued()
        for mode in ("normal", "retry"):
            with self.subTest(mode=mode):
                self.check_outbox(item, mode)

    def check_outbox(self, item: r.ListItem, mode: str) -> None:
        with box.fresh_copy(manifest.CopySettings("", 5, ()), with_library=False) as copy:
            _ = shutil.copytree(self.fixture.root, copy.path(box.HOME), dirs_exist_ok=True)
            config = box.HOME / "test-config"
            for name in ("send", "postmaster", "codex_daemon", "production"):
                _ = write_config_fixture(copy.path(config / f"{name}.conf"))
            _ = write_config_fixture(copy.path(config / "the_list.conf"), "late_working_time=23:59\n")
            _ = write_config_fixture(copy.path(config / "console.conf"), f"page.list.owner={KEEPER}\n")
            # The box shows only the Nix store, so it needs the real path of Python.
            command = [os.path.realpath(sys.executable), "-c", IDLE_ROLE, KEEPER, RUNNER.id,
                       DUE.isoformat(), LATER.isoformat(), mode]
            result = copy.run(command, timeout=20, environment={
                "PYTHONPATH": str(box.INSTALLED), "CONF_DIR": str(config), "STAFF_FILE": str(box.HOME / "staff.json"),
                "USER_ZONE": "America/New_York", "REVIEW_LINKS_ROOT": str(box.HOME / "reviews")})
            self.assertEqual(result.returncode, 0, result.stderr)
            lines = (copy.work / box.OUTBOX.name).read_text().splitlines()
            self.assertEqual(len(lines), 2 if mode == "retry" else 1)
            row = cast(dict[str, object], json.loads(lines[0]))
            if mode == "retry":
                retry = cast(dict[str, object], json.loads(lines[1]))
                self.assertEqual(retry["arguments"], row["arguments"])
                self.assertTrue(str(retry["answer"]).startswith("SKIPPED:"))
            self.assertEqual(row["program"], "send")
            args = cast(list[str], row["arguments"])
            self.assertEqual(args[args.index("--to") + 1], RUNNER.id)
            self.assertEqual(args[args.index("--key") + 1], f"not-before:{item.number}:{DUE.isoformat()}")
            self.assertIn("--once-per-key", args)
            self.assertIn(f"Item {item.number} can start", args[args.index("--text") + 1])


# The installed scripts in the box cannot import test fixtures.
IDLE_ROLE = """
import sys
from datetime import datetime, timedelta
from unittest.mock import patch
from scripts.agents import remote
from scripts.production import list_records, owner_work, staff, the_list

from scripts.list_copy import box
keeper, owner, due, later, mode = sys.argv[1:]
with patch.object(remote, "local_machine", return_value=staff.OWNER_MACHINE), patch.object(
        the_list, "now", return_value=datetime.fromisoformat(later)):
    if mode == "retry":
        with patch.object(the_list, "_save", side_effect=SystemExit):
            try:
                the_list.fire_scheduled(timedelta(minutes=2))
            except SystemExit:
                box.SEND_OUTCOME.write_text("skipped 0")
    for _ in range(2):
        the_list.fire_scheduled(timedelta(minutes=2))
    row, = owner_work.read(owner)
    assert row.state is list_records.ItemState.QUEUED
    passed = [entry.what for entry in list_records.load(keeper, row.item.id).log
              if isinstance(entry.what, list_records.NotBeforePassed)]
    assert passed == [list_records.NotBeforePassed(datetime.fromisoformat(due))]
    result = owner_work.take(keeper, row.item.id, owner, source="show")
    assert isinstance(result, owner_work.Taken) and result.item.state is list_records.ItemState.WORKING
"""
