"""Tests for the unit queue commands of an owner whose work source is the List."""
from __future__ import annotations

import contextlib
import io
import os
import tempfile
import unittest
from collections.abc import Callable
from datetime import timedelta
from pathlib import Path
from typing import override
from unittest.mock import patch

from scripts.agents import remote
from scripts.direct import phase_paths, work_record
from scripts.lib.showrunner_state import state_root
from scripts.lint.memory_test_support import write_config_fixture
from scripts.list_stop import admission
from scripts.production import list_records, list_settings, queue_order, staff, the_list, unit_queue, unit_queue_map
from scripts.production.list_records import ItemMark, ItemState, ItemType, ListItem, QueueDone
from scripts.production.staff_test_support import fixture_list_producer, fixture_member, isolated_staff_file
from scripts.production.unit_queue_map import MadeItem, NamedItem, NotMoved, QueueRow


class Stopped(BaseException):
    """The process ended between two writes."""


def stop_after[**P, R](write: Callable[P, R]) -> Callable[P, R]:
    def stopped(*args: P.args, **kwargs: P.kwargs) -> R:
        _ = write(*args, **kwargs)
        raise Stopped
    return stopped


class UnitQueueListTests(unittest.TestCase):
    keeper: staff.StaffId = staff.StaffId("")
    unit: staff.StaffRow | None = None
    other: staff.StaffId = staff.StaffId("")

    @override
    def setUp(self) -> None:
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        environment: dict[str, str] = {}
        _ = self.enterContext(isolated_staff_file(root / "staff.json", environment))
        self.enterContext(patch.dict(os.environ, environment))
        self.keeper = fixture_list_producer().id
        owner = fixture_member("showrunner", name="owner")
        self.unit = fixture_member("unit", name="messaging", parent=owner.id)
        self.other = fixture_member("unit", name="second", parent=owner.id).id
        self.enterContext(patch.dict(os.environ, {
            "UNIT_QUEUE_STATE_DIR": str(root / "queues"), "CODEX_THREAD_ID": "",
            "CLAUDE_CODE_SESSION_ID": self.unit.current_session}))
        admission.prepare()
        unit_queue_map.state_root().mkdir()
        unit_queue_map.save(self.owner, ())

    @property
    def owner(self) -> staff.StaffId:
        assert self.unit is not None
        return self.unit.id

    def command(self, *arguments: str, code: int = 0) -> list[str]:
        output, errors = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(output), contextlib.redirect_stderr(errors):
            result = unit_queue.main(list(arguments))
        self.assertEqual(result, code, errors.getvalue())
        return (errors if code else output).getvalue().splitlines()

    def rows(self) -> tuple[QueueRow, ...]:
        rows = unit_queue_map.read(self.owner)
        assert not isinstance(rows, unit_queue_map.WorkSource)
        return rows

    def item(self, number: int) -> ListItem:
        return list_records.load(self.keeper, f"L{number}")

    def existing(self, title: str, *, owner: staff.StaffId | None = None, queued: bool = False) -> ListItem:
        item = the_list.add(self.keeper, title, owner=owner or self.owner, source="nate", changes={})
        return the_list.queue_item(self.keeper, item.id, top=False, source="nate") if queued else item

    def entries(self, number: int) -> list[str]:
        return [entry.what.row for entry in self.item(number).log if isinstance(entry.what, QueueDone)]

    def test_add_makes_one_queued_item_after_the_others(self) -> None:
        first = self.existing("Earlier work", queued=True)
        self.assertEqual(self.command("add", "--text", "Review  delivery"), ["1. Review delivery (L2)"])
        made = self.item(2)
        self.assertEqual((made.title, made.state, made.owner, made.unit, made.requested_by, made.marks),
                         ("Review delivery", ItemState.QUEUED, self.owner, "messaging", self.owner, frozenset()))
        self.assertEqual(queue_order.read(self.owner), (first.id, "L2"))
        self.assertEqual(self.rows(), (QueueRow(1, "Review delivery", "", MadeItem(2)),))
        self.assertFalse(unit_queue.state_path(self.owner).exists())
        # An ended row makes a repeat a new request.
        self.assertEqual(self.command("add", "--text", "Review delivery"),
                         ["1. Review delivery (L2)", "2. Review delivery (L3)"])

    def test_task_waits_for_its_turn_in_the_unit_queue(self) -> None:
        _ = write_config_fixture(Path(os.environ["CONF_DIR"]) / "the_list.conf", "late_working_time=23:59\n")
        list_settings.write_model(list_records.folder(self.keeper), list_settings.Model.NEW)
        _ = self.command("add", "--text", "Earlier work")
        _ = self.command("add", "--text", "Task: Check the report")
        task = self.item(2)
        self.assertEqual((task.item_type, task.state), (list_records.ItemType.TASK, ItemState.QUEUED))
        self.assertEqual(queue_order.read(self.owner), ("L1", task.id))

        _ = self.command("done")
        _ = the_list.update(self.keeper, task.id, {"latest_status": "Report ready."}, source="runner")
        with patch.object(remote, "local_machine", return_value=staff.OWNER_MACHINE):
            the_list.fire_scheduled(timedelta(minutes=2))
        self.assertEqual(self.item(2).state, ItemState.QUEUED)
        self.assertEqual(queue_order.read(self.owner), (task.id,))

        _ = self.command("done")
        self.assertEqual(self.item(2).state, ItemState.WORKING)
        self.assertEqual(queue_order.read(self.owner), ())

        proof = the_list.DeliveryFacts("Checked the report", "Studio", "The totals match.")
        _ = the_list.deliver(self.keeper, task.id, proof, source="runner")
        _ = self.command("add", "--text", "Earlier work")
        _ = self.command("add", "--text", "Task: Publish the report", "--after", task.id)
        _ = the_list.deliver(self.keeper, task.id, proof, source="runner")
        self.assertEqual(self.item(4).state, ItemState.QUEUED)
        self.assertEqual(queue_order.read(self.owner), ("L3", "L4"))

    def test_queue_titles_in_the_new_model(self) -> None:
        list_settings.write_model(list_records.folder(self.keeper), list_settings.Model.NEW)
        titles = (("Design the report", ItemType.ENHANCEMENT),
                  ("Should the page show it?", ItemType.ENHANCEMENT),
                  ("Plan: the page", ItemType.ENHANCEMENT),
                  ("Investigate the page", ItemType.INVESTIGATION))
        for number, (title, kind) in enumerate(titles, start=1):
            with self.subTest(title=title):
                _ = self.command("add", "--text", title)
                item = self.item(number)
                self.assertEqual((item.item_type, item.state), (kind, ItemState.QUEUED))
                _ = self.command("done")
                self.assertEqual(self.item(number).state, ItemState.WORKING)

    def test_a_long_entry_keeps_its_words_in_the_description(self) -> None:
        words = "Repair the page " + "and its parts " * 40
        _ = self.command("add", "--text", words)
        made = self.item(1)
        self.assertTrue(made.title.endswith("…"))
        self.assertEqual(made.description, words.strip())

    def test_an_entry_that_names_an_item_changes_nothing_on_it(self) -> None:
        named = self.existing("Named work", owner=self.other)
        for words in ("List 1 repair", "item 1", "L1: the page", "l1-page: the page"):
            with self.subTest(words=words):
                _ = self.command("add", "--text", words)
                self.assertEqual(self.rows()[-1].item, NamedItem(1))
        self.assertEqual(self.item(1), named)
        self.assertEqual(queue_order.read(self.owner), ())
        _ = self.command("add", "--text", "List 77 has no item")
        self.assertEqual(self.rows()[-1].item, MadeItem(2))

    def test_after_gives_a_link_or_a_blocked_mark(self) -> None:
        _ = self.existing("First", owner=self.other)
        _ = self.existing("Named", queued=True)
        _ = self.command("add", "--text", "Follows", "--after", "L1")
        self.assertEqual((the_list.after_numbers(self.item(3)), self.item(3).marks), ((1,), frozenset()))
        _ = self.command("add", "--text", "Waits", "--after", "second/no-item")
        self.assertEqual((self.item(4).marks, self.item(4).next_step),
                         (frozenset({ItemMark.BLOCKED}), "After second/no-item"))
        _ = self.command("add", "--text", "Waits for a phase", "--after", "second/l1-page")
        self.assertEqual(the_list.after_numbers(self.item(5)), (1,))
        _ = self.command("add", "--text", "L2 named", "--after", "L1")
        self.assertEqual((the_list.after_numbers(self.item(2)), self.item(2).state, self.item(2).marks),
                         ((1,), ItemState.QUEUED, frozenset()))
        self.assertIn("circle", self.command("add", "--text", "L1 named", "--after", "L2", code=1)[0])
        self.assertEqual(len(self.rows()), 4)

        run = unit_queue_map.state_root().parent / "second-run"
        directory = phase_paths.phase_directory(run, "page")
        directory.mkdir(parents=True)
        work_record.write(directory, work_record.WorkRecord(work_record.WorkKind.PHASE, "page", "L1", "2026-12-22"))
        _ = staff.set_run(self.other, staff.OpenRun(run))
        _ = self.command("add", "--text", "Waits for page", "--after", "second/page")
        self.assertEqual((the_list.after_numbers(self.item(6)), self.item(6).marks), ((1,), frozenset()))

        _ = the_list.close(self.keeper, "L1", "Done.", source="runner")
        _ = self.command("add", "--text", "Ready", "--after", "L1")
        ready = self.item(7)
        self.assertEqual((the_list.after_numbers(ready), ready.marks, ready.next_step), ((), frozenset(), ""))

    def test_a_stop_after_each_write_of_an_add_makes_no_second_item(self) -> None:
        stops = {"row": patch.object(the_list, "add", side_effect=Stopped),
                 "item": patch.object(the_list, "add", stop_after(the_list.add)),
                 "place": patch.object(queue_order, "write", stop_after(queue_order.write))}
        number = 0
        for name, stop in stops.items():
            for repeat in (("add", "--text", "Work"), ("show",)):
                with self.subTest(stop=name, repeat=repeat):
                    number += 1
                    with stop, self.assertRaises(Stopped):
                        _ = self.command("add", "--text", "Work")
                    self.assertEqual(self.rows()[-1].item, MadeItem(number, pending=True))
                    self.assertEqual(self.command(*repeat)[-1], f"{number}. Work (L{number})")
                    self.assertEqual(self.rows()[-1].item, MadeItem(number))
                    self.assertEqual(self.item(number).state, ItemState.QUEUED)
                    self.assertEqual(queue_order.read(self.owner), tuple(f"L{made}" for made in range(1, number + 1)))

    def test_a_stop_before_the_row_leaves_only_an_unused_number(self) -> None:
        list_records.folder(self.keeper).mkdir(parents=True, exist_ok=True)
        _ = self.command("add", "--text", "Work", "--after", "L" + "1" * 300, code=1)
        self.assertEqual(self.command("show"), ["—"])
        with (patch.object(the_list, "reserve_numbers", stop_after(the_list.reserve_numbers)), self.assertRaises(Stopped)):
            _ = self.command("add", "--text", "Work")
        self.assertEqual(self.command("show"), ["—"])
        self.assertEqual(self.command("add", "--text", "Work"), ["1. Work (L2)"])

    def test_done_and_clear_act_on_a_pending_row(self) -> None:
        for command, state in (("done", ItemState.WORKING), ("clear", ItemState.CLOSED)):
            with self.subTest(command=command):
                with patch.object(the_list, "add", side_effect=Stopped), self.assertRaises(Stopped):
                    _ = self.command("add", "--text", "Work")
                self.assertEqual(self.command(command), ["—"])
                self.assertEqual(self.item(len(self.rows())).state, state)

    def test_done_starts_the_first_open_row_once(self) -> None:
        _ = self.existing("Other work", owner=self.other, queued=True)
        _ = self.command("add", "--text", "L1 of the other unit")
        _ = self.command("add", "--text", "Own work")
        unit_queue_map.save(self.owner, (QueueRow(3, "Dropped", "", NotMoved.DROPPED), *self.rows()))
        unread = self.item(1).unread_since
        self.assertEqual(self.command("done"), ["1. Own work (L2)"])
        self.assertEqual((self.item(1).state, self.item(1).unread_since, self.entries(1)),
                         (ItemState.QUEUED, unread, [f"{self.owner}/1"]))
        self.assertEqual(self.command("done"), ["—"])
        self.assertEqual((self.item(2).state, self.entries(2)), (ItemState.WORKING, [f"{self.owner}/2"]))
        self.assertEqual(queue_order.read(self.owner), ())
        self.assertEqual(self.command("done"), ["—"])
        self.assertEqual(self.entries(2), [f"{self.owner}/2"])

    def test_clear_closes_only_the_waiting_items_that_the_queue_made(self) -> None:
        _ = self.existing("Existed", queued=True)
        for words in ("L1 named", "Waiting", "Started"):
            _ = self.command("add", "--text", words)
        _ = the_list.start_item(self.keeper, "L3", {"eta": list_records.EtaStatus.NO_ETA_YET}, source="nate")
        self.assertEqual(self.command("clear"), ["—"])
        self.assertEqual([self.item(number).state for number in (1, 2, 3)],
                         [ItemState.QUEUED, ItemState.CLOSED, ItemState.WORKING])
        self.assertEqual(self.item(2).closing_words, "Removed with /unit:queue clear")
        self.assertEqual([len(self.entries(number)) for number in (1, 2, 3)], [1, 1, 1])
        self.assertEqual(queue_order.read(self.owner), ("L1",))
        before = [self.item(number) for number in (1, 2, 3)]
        self.assertEqual(self.command("clear"), ["—"])
        self.assertEqual([self.item(number) for number in (1, 2, 3)], before)

    def test_a_clear_that_stopped_ends_the_rest(self) -> None:
        for words in ("One", "Two"):
            _ = self.command("add", "--text", words)
        with patch.object(the_list, "end_queue_row", stop_after(the_list.end_queue_row)), self.assertRaises(Stopped):
            _ = self.command("clear")
        self.assertEqual([self.item(number).state for number in (1, 2)], [ItemState.CLOSED, ItemState.QUEUED])
        self.assertEqual(self.command("clear"), ["—"])
        self.assertEqual([self.item(number).state for number in (1, 2)], [ItemState.CLOSED, ItemState.CLOSED])

        _ = self.command("add", "--text", "Three")
        with patch.object(queue_order, "write", side_effect=Stopped), self.assertRaises(Stopped):
            _ = self.command("clear")
        self.assertEqual(queue_order.read(self.owner), ("L3",))
        self.assertEqual(self.command("show"), ["—"])
        self.assertEqual(queue_order.read(self.owner), ())

    def test_a_rename_changes_nothing_on_the_list(self) -> None:
        _ = self.command("add", "--text", "Waits", "--after", "second/page")
        path = unit_queue_map.map_path(self.owner)
        for content in (path.read_bytes(), b"invalid"):
            with self.subTest(content=content):
                _ = path.write_bytes(content)
                before = unit_queue_map.map_path(self.owner).read_bytes()
                _ = unit_queue.state_path(self.owner).write_text('[{"text": "old", "after": "second/page"}]\n')
                _ = unit_queue.state_path(self.other).write_text('[{"text": "old", "after": "second/page"}]\n')
                self.assertTrue(unit_queue.rename_dependencies(self.owner, "second", "third"))
                self.assertEqual(unit_queue_map.map_path(self.owner).read_bytes(), before)
                self.assertEqual(unit_queue.read_items(self.owner), [unit_queue.QueuedItem("old", "second/page")])
                self.assertEqual(unit_queue.read_items(self.other), [unit_queue.QueuedItem("old", "third/page")])

    def test_each_command_reads_the_source_under_the_admission(self) -> None:
        held: list[bool] = []
        read = unit_queue_map.read

        def reading(owner: staff.StaffId) -> tuple[QueueRow, ...] | unit_queue_map.WorkSource:
            held.append(os.getpid() in admission.holders(state_root()))
            return read(owner)

        with patch.object(unit_queue_map, "read", side_effect=reading):
            for arguments in (("add", "--text", "Work"), ("show",), ("done",), ("clear",)):
                _ = self.command(*arguments)
        self.assertEqual(held, [True] * 4)


if __name__ == "__main__":
    _ = unittest.main()
