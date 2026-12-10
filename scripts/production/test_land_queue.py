"""Tests for the line of checkpoint lands."""
from __future__ import annotations

import contextlib
import io
import json
import os
import tempfile
import unittest
from pathlib import Path
from typing import override
from unittest.mock import patch

from scripts.lint.memory_test_support import config_environment, write_config_fixture
from scripts.production import land_queue, staff, the_list, unit_phases
from scripts.production.land_queue import BlockingCause, ListDestination
from scripts.production.staff_rows_test_support import OTHER, RUNNER
from scripts.production.staff_test_support import isolated_staff_file
from zoneinfo import ZoneInfo


class LandQueueTests(unittest.TestCase):
    root: Path = Path()

    @override
    def setUp(self) -> None:
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch.dict(os.environ, {
            "GATE_STATE_DIR": str(self.root),
            "SHOWRUNNER_STATE_DIR": str(self.root / "list-state"),
        }))

    def run_line(self, *argv: str) -> tuple[int, str, str]:
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            status = land_queue.main(list(argv))
        return status, out.getvalue(), err.getvalue()

    def batch(self, name: str, *lines: str) -> str:
        path = self.root / f"{name}.txt"
        _ = path.write_text("".join(f"{line}\n" for line in lines))
        return str(path)

    def _private_list(self) -> None:
        staff_file = self.root / "staff.json"
        settings = {**config_environment(self.root / "config"), "HOME": str(self.root),
                    "SHOWRUNNER_STATE_DIR": str(self.root / "list-state"),
                    "REVIEW_LINKS_ROOT": str(self.root / "reviews")}
        _ = staff_file.write_text(json.dumps({"schema": 1, "rows": [row.to_json() for row in (OTHER, RUNNER)]}),
                                  encoding="utf-8")
        _ = write_config_fixture(self.root / "config" / "console.conf", f"page.list.owner={OTHER.id}\n")
        self.enterContext(patch.dict(os.environ, settings))
        self.enterContext(isolated_staff_file(staff_file, settings))

    def _blocker(self, title: str) -> the_list.ListItem:
        return the_list.add(OTHER.id, title, owner=RUNNER.id, source="test",
                            changes={"item_type": the_list.ItemType.BUG, "tags": (the_list.Tag("merge blocking"),)})

    def test_the_runner_takes_each_item_once_in_line_order(self) -> None:
        self.assertIsInstance(land_queue.places(), land_queue.NoLine)
        first = self.batch("first", "unit-board land-line " + "a" * 40 + " --started __STARTED__", "",
                           "phases 5 " + "b" * 40 + " --shrink")
        self.assertEqual(self.run_line("add", "sdlc first", "--batch", first)[0], 0)
        self.assertEqual(self.run_line("add", "builds batch590", "--commit", "c" * 40)[0], 0)
        self.assertEqual(self.run_line("add", "sdlc urgent", "--commit", "d" * 9, "--first")[0], 0)
        self.assertEqual(self.run_line("add", "sdlc middle", "--commit", "e" * 40, "--before", "builds batch590")[0], 0)
        self.assertEqual(self.run_line("list")[1],
                         "1. sdlc urgent: ddddddddd\n2. sdlc first: unit-board land-line aaaaaaaaa, phases 5 bbbbbbbbb\n"
                         + "3. sdlc middle: eeeeeeeee\n4. builds batch590: ccccccccc\n")
        places = land_queue.places()
        assert not isinstance(places, land_queue.NoLine)
        self.assertEqual(land_queue.place_of(places, "b" * 40), land_queue.Place(2, "sdlc first", "phases 5"))
        self.assertEqual(land_queue.place_of(places, "d" * 40), land_queue.Place(1, "sdlc urgent", "sdlc urgent"))
        self.assertIsNone(land_queue.place_of(places, "f" * 40))
        self.assertEqual(self.run_line("move", "builds batch590", "--first")[0], 0)
        self.assertEqual(self.run_line("remove", "sdlc middle")[0], 0)
        taken = [self.run_line("next")[1] for _ in range(4)]
        self.assertEqual(taken, ["builds batch590\n", "sdlc urgent\n", f"sdlc first {Path(first).resolve()}\n", ""])
        self.assertEqual(self.run_line("list")[1], "the land line is empty\n")
        self.assertEqual(land_queue.places(), {})

    def test_next_prints_the_batch_path_stored_for_the_label(self) -> None:
        batch = self.batch("setupwait2", "aws hana-setup-wait " + "a" * 40)
        self.assertEqual(self.run_line("add", "builds setupwait3", "--batch", os.path.relpath(batch)), (0, "", ""))
        self.assertEqual(self.run_line("next"), (0, f"builds setupwait3 {Path(batch).resolve()}\n", ""))

    def test_next_prints_only_the_label_for_an_item_with_only_commits(self) -> None:
        self.assertEqual(self.run_line("add", "builds hashes", "--commit", "a" * 40), (0, "", ""))
        self.assertEqual(self.run_line("next"), (0, "builds hashes\n", ""))

    def test_open_blocking_fixes_go_to_the_front_in_arrival_order(self) -> None:
        self._private_list()
        first = self._blocker("Main fails the first test")
        second = self._blocker("Main fails the second test")
        self.assertEqual(self.run_line("add", "builds ordinary", "--commit", "a" * 40), (0, "", ""))
        self.assertEqual(self.run_line("add", "builds first", "--commit", "b" * 40, "--item", first.id), (0, "", ""))
        self.assertEqual(self.run_line("add", "builds second", "--commit", "c" * 40, "--item", second.id), (0, "", ""))
        self.assertEqual([land_queue.take_next() for _ in range(3)],
                         ["builds first", "builds second", "builds ordinary"])

    def test_fix_for_a_former_keepers_item_goes_to_the_front(self) -> None:
        self._private_list()
        item = self._blocker("Main fails a test")
        former = staff.StaffId("former-keeper")
        former_folder = the_list.folder(former)
        former_folder.mkdir(parents=True)
        _ = (the_list.folder(OTHER.id) / f"{item.id}.md").rename(former_folder / f"{item.id}.md")

        self.assertEqual(self.run_line("add", "builds ordinary", "--commit", "a" * 40), (0, "", ""))
        self.assertEqual(self.run_line("add", "builds fix", "--commit", "b" * 40, "--item", item.id), (0, "", ""))
        rows = land_queue.read_items()
        assert not isinstance(rows, land_queue.NoLine)
        self.assertEqual(rows[0].get("item"), f"{former}/{item.id}")
        self.assertEqual(land_queue.take_next(), "builds fix")

    def test_next_releases_a_row_only_when_both_items_close(self) -> None:
        self._private_list()
        first = self._blocker("Main fails the first test")
        second = self._blocker("Main fails the second test")
        label = "builds held"
        self.assertEqual(self.run_line("add", label, "--commit", "a" * 40), (0, "", ""))
        land_queue.hold_rows([label], [ListDestination(OTHER.id, first.number)])
        land_queue.hold_rows([label], [ListDestination(OTHER.id, second.number)])
        _ = the_list.close(OTHER.id, first.id, "The first test passes.", source="test")
        self.assertEqual(self.run_line("next"), (0, "", ""))
        rows = land_queue.read_items()
        self.assertNotIsInstance(rows, land_queue.NoLine)
        assert not isinstance(rows, land_queue.NoLine)
        row, = rows
        self.assertEqual(row.get("held_on"), [f"{OTHER.id}/{first.id}", f"{OTHER.id}/{second.id}"])
        _ = the_list.close(OTHER.id, second.id, "The second test passes.", source="test")
        self.assertEqual(self.run_line("next"), (0, f"{label}\n", ""))
        self.assertEqual(land_queue.read_items(), [])

    def test_a_closed_copy_does_not_release_a_row_held_on_the_open_item(self) -> None:
        self._private_list()
        item = self._blocker("Main fails a test")
        original = the_list.folder(OTHER.id) / f"{item.id}.md"
        open_contents = original.read_bytes()
        _ = the_list.close(OTHER.id, item.id, "The test passes.", source="test")
        former_folder = the_list.folder(staff.StaffId("former-keeper"))
        former_folder.mkdir(parents=True)
        _ = (former_folder / original.name).write_bytes(original.read_bytes())
        _ = original.write_bytes(open_contents)

        label = "builds held"
        self.assertEqual(self.run_line("add", label, "--commit", "a" * 40), (0, "", ""))
        land_queue.hold_rows([label], [ListDestination(OTHER.id, item.number)])
        self.assertEqual(self.run_line("next"), (0, "", ""))
        _ = the_list.close(OTHER.id, item.id, "The test passes.", source="test")
        self.assertEqual(self.run_line("next"), (0, f"{label}\n", ""))

    def test_an_unreadable_unrelated_item_does_not_stop_the_claim(self) -> None:
        self._private_list()
        item = self._blocker("Main fails a test")
        unrelated = self._blocker("Main fails another test")
        _ = (the_list.folder(OTHER.id) / f"{unrelated.id}.md").write_bytes(b"\xff")

        self.assertEqual(self.run_line("add", "builds held", "--commit", "a" * 40), (0, "", ""))
        self.assertEqual(self.run_line("add", "builds ready", "--commit", "b" * 40), (0, "", ""))
        land_queue.hold_rows(["builds held"], [ListDestination(OTHER.id, item.number)])
        self.assertEqual(self.run_line("next"), (0, "builds ready\n", ""))
        self.assertEqual(self.run_line("next"), (0, "", ""))

    def test_next_retries_filing_and_waits_for_the_item_to_close(self) -> None:
        self._private_list()
        label = "builds held"
        module = "lib/test_gate.py"
        group_id, log = "group", self.root / "gate.log"
        self.assertEqual(self.run_line("add", label, "--commit", "a" * 40), (0, "", ""))
        with contextlib.redirect_stdout(io.StringIO()) as notice:
            land_queue.hold_filing_failure([label], module, "merge", cause=BlockingCause.MAIN_RED,
                                          group_id=group_id, log=log)
        self.assertIn("send merge:", notice.getvalue())
        self.assertIn(module, notice.getvalue())
        self.assertIn("filing-failed:", land_queue.line_path().read_text(encoding="utf-8"))

        def file(failed_module: str, saved_log: Path, saved_group: str, cause: BlockingCause) -> land_queue.FiledBlockingItem:
            self.assertEqual((failed_module, saved_log, saved_group, cause), (module, log, group_id, BlockingCause.MAIN_RED))
            item = self._blocker(f"Main fails {module}")
            return land_queue.FiledBlockingItem(ListDestination(OTHER.id, item.number))

        self.assertEqual(land_queue.take_next(retry_filing=file), "")
        item, = the_list.records(OTHER.id)
        rows = land_queue.read_items()
        assert not isinstance(rows, land_queue.NoLine)
        row, = rows
        self.assertEqual(row.get("held_on"), [f"{OTHER.id}/{item.id}"])
        _ = the_list.close(OTHER.id, item.id, "The test passes.", source="test")
        self.assertEqual(land_queue.take_next(retry_filing=file), label)
        closed, = the_list.records(OTHER.id, include_closed=True)
        self.assertEqual(closed.id, item.id)

    def test_filing_retry_updates_held_rows_on_both_sides_of_a_ready_row(self) -> None:
        self._private_list()
        first, ready, last = "builds first", "builds ready", "builds last"
        module = "lib/test_gate.py"
        group_id, log = "group", self.root / "gate.log"
        for label, commit in zip((first, ready, last), "abc", strict=True):
            self.assertEqual(self.run_line("add", label, "--commit", commit * 40), (0, "", ""))
        with contextlib.redirect_stdout(io.StringIO()):
            land_queue.hold_filing_failure([first, last], module, "merge", cause=BlockingCause.MAIN_RED,
                                          group_id=group_id, log=log)

        calls: list[tuple[str, Path, str, BlockingCause]] = []

        def file(failed_module: str, saved_log: Path, saved_group: str, cause: BlockingCause) -> land_queue.FiledBlockingItem:
            calls.append((failed_module, saved_log, saved_group, cause))
            item = self._blocker(f"Main fails {failed_module}")
            return land_queue.FiledBlockingItem(ListDestination(OTHER.id, item.number))

        self.assertEqual(land_queue.take_next(retry_filing=file), ready)
        item, = the_list.records(OTHER.id)
        rows = land_queue.read_items()
        assert not isinstance(rows, land_queue.NoLine)
        self.assertEqual([(row["label"], row.get("held_on")) for row in rows],
                         [(first, [f"{OTHER.id}/{item.id}"]), (last, [f"{OTHER.id}/{item.id}"])])
        _ = the_list.close(OTHER.id, item.id, "The test passes.", source="test")
        self.assertEqual(land_queue.take_next(retry_filing=file), first)
        self.assertEqual(land_queue.take_next(retry_filing=file), last)
        self.assertEqual(calls, [(module, log, group_id, BlockingCause.MAIN_RED)])

    def test_retry_keeps_holds_for_a_different_cause_of_the_same_module(self) -> None:
        self._private_list()
        intermittent, ready, main_red = "builds intermittent", "builds ready", "builds main-red"
        module = "select:lib/test_gate.py"
        first_log, second_log = self.root / "first.log", self.root / "second.log"
        for label, commit in zip((intermittent, ready, main_red), "abc", strict=True):
            self.assertEqual(self.run_line("add", label, "--commit", commit * 40), (0, "", ""))
        with contextlib.redirect_stdout(io.StringIO()):
            land_queue.hold_filing_failure([intermittent], module, "merge", cause=BlockingCause.INTERMITTENT,
                                          group_id="first", log=first_log)
            land_queue.hold_filing_failure([main_red], module, "merge", cause=BlockingCause.MAIN_RED,
                                          group_id="second", log=second_log)
        before = land_queue.read_items()
        assert not isinstance(before, land_queue.NoLine)

        calls: list[tuple[str, Path, str, BlockingCause]] = []

        def file(failed_module: str, saved_log: Path, saved_group: str, cause: BlockingCause) -> land_queue.FiledBlockingItem:
            calls.append((failed_module, saved_log, saved_group, cause))
            item = self._blocker(f"Test {failed_module} failed with cause {cause}")
            return land_queue.FiledBlockingItem(ListDestination(OTHER.id, item.number))

        self.assertEqual(land_queue.take_next(retry_filing=file), ready)
        first_item, = the_list.records(OTHER.id)
        rows = land_queue.read_items()
        assert not isinstance(rows, land_queue.NoLine)
        self.assertEqual([(row["label"], row.get("held_on")) for row in rows],
                         [(intermittent, [f"{OTHER.id}/{first_item.id}"]),
                          (main_red, before[2].get("held_on"))])
        _ = the_list.close(OTHER.id, first_item.id, "The intermittent failure is fixed.", source="test")
        self.assertEqual(land_queue.take_next(), intermittent)
        self.assertEqual(land_queue.take_next(retry_filing=file), "")
        second_item, = the_list.records(OTHER.id)
        self.assertNotEqual(second_item.id, first_item.id)
        _ = the_list.close(OTHER.id, second_item.id, "The test on main passes.", source="test")
        self.assertEqual(land_queue.take_next(retry_filing=file), main_red)
        self.assertEqual(calls, [(module, first_log, "first", BlockingCause.INTERMITTENT),
                                 (module, second_log, "second", BlockingCause.MAIN_RED)])

    def test_a_failed_retry_keeps_the_marker(self) -> None:
        label, module = "builds held", "lib/test_gate.py"
        group_id, log = "group", self.root / "gate.log"
        self.assertEqual(self.run_line("add", label, "--commit", "a" * 40), (0, "", ""))
        with contextlib.redirect_stdout(io.StringIO()):
            land_queue.hold_filing_failure([label], module, "merge", cause=BlockingCause.MAIN_RED,
                                          group_id=group_id, log=log)
        before = land_queue.read_items()

        def file(failed_module: str, saved_log: Path, saved_group: str, cause: BlockingCause) -> land_queue.FilingFailed:
            self.assertEqual((failed_module, saved_log, saved_group, cause), (module, log, group_id, BlockingCause.MAIN_RED))
            return land_queue.FilingFailed.STILL_UNFILED

        self.assertEqual(land_queue.take_next(retry_filing=file), "")
        self.assertEqual(land_queue.read_items(), before)

    def test_add_refuses_a_batch_path_with_white_space(self) -> None:
        batch = self.batch("setup wait", "aws hana-setup-wait " + "a" * 40)
        status, output, error = self.run_line("add", "builds setupwait3", "--batch", batch)
        self.assertEqual(status, 1)
        self.assertEqual(output, "")
        self.assertIn("white space", error)
        self.assertIsInstance(land_queue.read_items(), land_queue.NoLine)

    def test_a_bad_request_changes_nothing(self) -> None:
        self.assertEqual(self.run_line("add", "sdlc one", "--commit", "a" * 40)[0], 0)
        empty = self.batch("empty", "no hash here", "unit phase not-a-hash")
        refusals = [("add", "sdlc one", "--commit", "b" * 40), ("add", "sdlc two"), ("add", "sdlc two", "--batch", empty),
                    ("add", "sdlc two", "--commit", "xyz"), ("add", "sdlc two", "--commit", "b" * 40, "--before", "none"),
                    ("move", "none", "--first"), ("remove", "none")]
        for argv in refusals:
            status, _, error = self.run_line(*argv)
            self.assertEqual(status, 1, argv)
            self.assertTrue(error.startswith("land_queue: "), argv)
        for label in ("builds", "builds setup wait", "", "builds  setupwait3", "builds\tsetupwait3"):
            with self.subTest(label=label):
                status, output, error = self.run_line("add", label, "--commit", "b" * 40)
                self.assertEqual((status, output), (1, ""))
                self.assertIn("two words separated by one space", error)
        self.assertEqual(self.run_line("list")[1], "1. sdlc one: aaaaaaaaa\n")

    def test_next_keeps_an_item_with_invalid_fields_first(self) -> None:
        batch = self.batch("setupwait2", "aws hana-setup-wait " + "a" * 40)
        spaced_batch = self.batch("setup wait", "aws hana-setup-wait " + "a" * 40)
        label_error = "two words separated by one space"
        cases = (("builds", batch, label_error),
                 ("builds setup wait", batch, label_error),
                 ("", batch, label_error),
                 ("builds setupwait3", spaced_batch, "must have no white space"))
        for label, stored_batch, reason in cases:
            with self.subTest(label=label, batch=stored_batch):
                with land_queue.edited() as items:
                    items[:] = [{"label": label, "batch": stored_batch, "commits": [], "added": ""},
                                {"label": "builds second", "batch": "", "commits": ["b" * 40], "added": ""}]
                before = land_queue.line_path().read_bytes()
                status, output, error = self.run_line("next")
                self.assertEqual((status, output), (1, ""))
                self.assertIn(reason, error)
                self.assertEqual(land_queue.line_path().read_bytes(), before)

    def test_carried_queue_work_names_its_recorded_production(self) -> None:
        batch = self.batch("carrier", "queue bf4-limits " + "a" * 40)
        for label, expected in (("builds batch638", "builds bf4-limits"),
                                ("other batch638", "other bf4-limits"),
                                ("queue bf4-limits", "bf4-limits"),
                                ("batch638", "bf4-limits"), ("", "bf4-limits")):
            with self.subTest(label=label):
                with land_queue.edited() as items:
                    items[:] = [{"label": label, "batch": batch, "commits": [], "added": ""}]
                places = land_queue.places()
                assert not isinstance(places, land_queue.NoLine)
                place = places["a" * 40]
                self.assertEqual(place.owner, "queue bf4-limits")
                state = land_queue.land_state(land_queue.LandView({}, places, {}, frozenset(), {"b" * 40: place}), "b" * 40)
                self.assertEqual(unit_phases.land_text(state, now=0, zone=ZoneInfo("UTC")),
                                 f"merges with {expected}; 1st in the merge line")

    def test_an_unreadable_line_has_no_places(self) -> None:
        _ = land_queue.line_path().write_text("not json")
        self.assertEqual(land_queue.places(), {})
        _ = land_queue.line_path().write_text('[{"batch": ""}]')
        self.assertEqual(land_queue.places(), {})
        self.assertEqual(self.run_line("next")[0], 1)


if __name__ == "__main__":
    _ = unittest.main()
