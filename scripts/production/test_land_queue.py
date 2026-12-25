"""Tests for the line of checkpoint lands."""
from __future__ import annotations

import contextlib
import dataclasses
import fcntl
import io
import json
import os
import shlex
import sys
import tempfile
import unittest
from collections.abc import Callable, Generator
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from itertools import product
from pathlib import Path
from threading import Barrier
from types import SimpleNamespace
from typing import cast, override
from unittest.mock import Mock, patch

from scripts.build_targets import target_config
from scripts.build_targets.exempt_test_support import EXEMPT_ROW
from scripts.production import list_records
from scripts.lib import code_pin, file_lock, waiting_rows
from scripts.lib.atomic_file import write_text_atomic
from scripts.lib.checkout_test_support import moving_checkout
from scripts.lib.process_supervisor import run as managed_run
from scripts.lib.test_hang_guard import TEST_HANG_GUARD_SECS, LauncherHangGuard
from scripts.lint.memory_test_support import config_environment, write_config_fixture
from scripts.production import (
    gate, land_queue, land_runs, merge_bisect, merge_checkpoint, merge_group_record, production_doc, staff, the_list,
    unit_phases,
)
from scripts.production.land_queue import BlockingCause
from scripts.production.list_destination import ListDestination
from scripts.production.merge_checkpoint_test_support import STARTED, TRIAL
from scripts.production.staff_rows_test_support import OTHER, OWNER, RUNNER
from scripts.production.staff_test_support import isolated_staff_file
from zoneinfo import ZoneInfo


BAD_TRIAL = "review trial: none (docs only, director-written)"
TRIAL_REFUSAL = ("--review-trial must read: review trial: ux <N> findings, code <N> findings, "
                 "review-worker minutes <M>, ux check minutes <U>, ux repair minutes <R>")


class _ClaimInterrupted(BaseException):
    """Stop the claim without running error recovery."""


class LandQueueTests(unittest.TestCase):
    root: Path = Path()
    wakes: list[tuple[staff.StaffId, str]] = []
    merge_units: dict[str, staff.StaffRow] = {}
    wake_keys: list[str] = []

    @override
    def setUp(self) -> None:
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch.dict(os.environ, {
            "GATE_STATE_DIR": str(self.root),
            "SHOWRUNNER_STATE_DIR": str(self.root / "list-state"),
        }))
        _ = self.enterContext(patch.object(merge_checkpoint, "validate_queued_checkpoint", return_value=()))
        _ = self.enterContext(patch.object(merge_checkpoint, "check_queued_checkpoint"))
        self.wakes = []
        _ = self.enterContext(patch.object(land_queue, "send_merge_wake", side_effect=self._record_wake))
        self.merge_units = {}
        self.wake_keys = []
        _ = self.enterContext(patch.object(target_config, "lane_exempt_staff", return_value=""))
        _ = self.enterContext(patch.object(land_queue, "merge_unit_of", side_effect=self._merge_unit_of))
        _ = self.enterContext(patch.object(staff, "caller_identity", return_value=""))

    def _merge_unit_of(self, destination: str, _record: staff.StaffSnapshot) -> staff.StaffRow | None:
        return self.merge_units.get(destination)

    def _record_wake(self, member: staff.StaffId, text: str, *, key: str = "") -> None:
        self.wakes.append((member, text))
        self.wake_keys.append(key)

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

    def _blocker(self, title: str) -> list_records.ListItem:
        return the_list.add(OTHER.id, title, owner=RUNNER.id, source="test",
                            changes={"item_type": list_records.ItemType.BUG, "tags": (list_records.Tag("merge blocking"),)})

    def _add_approved_legacy(self, label: str, commit: str) -> None:
        self.assertEqual(self.run_line("add", label, "--commit", commit), (0, "", ""))
        self._approve(label, commit)

    def test_the_line_keeps_old_rows_in_order_until_migration_or_removal(self) -> None:
        self.assertIsInstance(land_queue.places(), land_queue.NoLine)
        first = self.batch("first", "unit-board land-line " + "a" * 40 + " --started __STARTED__", "",
                           "phases 5 " + "b" * 40 + " --shrink")
        self._add_approved_legacy("sdlc urgent", "d" * 9)
        self.assertEqual(self.run_line("add", "sdlc first", "--batch", first)[0], 0)
        self.assertEqual(self.run_line("add", "sdlc middle", "--commit", "e" * 40)[0], 0)
        self._add_approved_legacy("builds batch590", "c" * 40)
        legacy = " (old row: no invocation, run migrate)\n"
        expected = ("1. sdlc urgent: ddddddddd", "2. sdlc first: unit-board land-line aaaaaaaaa, phases 5 bbbbbbbbb",
                    "3. sdlc middle: eeeeeeeee", "4. builds batch590: ccccccccc")
        self.assertEqual(self.run_line("list")[1], legacy.join(expected) + legacy)
        places = land_queue.places()
        assert not isinstance(places, land_queue.NoLine)
        self.assertEqual(land_queue.place_of(places, "b" * 40), land_queue.Place(2, "sdlc first", "phases 5"))
        self.assertEqual(land_queue.place_of(places, "d" * 40), land_queue.Place(1, "sdlc urgent", "sdlc urgent"))
        self.assertIsNone(land_queue.place_of(places, "f" * 40))
        self._move("builds batch590", 1)
        self.assertEqual(self.run_line("remove", "sdlc middle")[0], 0)
        self.assertEqual(self.run_line("approve", "--label", "sdlc first", "--commit", "a" * 40, "--by", OTHER.id)[0], 1)
        self.assertEqual(self.run_line("next"), (0, "", ""))
        self.assertEqual(list(self._rows()), ["builds batch590", "sdlc urgent", "sdlc first"])
        for label in self._rows():
            self.assertEqual(self.run_line("remove", label), (0, "", ""))
        self.assertEqual(self.run_line("list")[1], "the land line is empty\n")
        self.assertEqual(land_queue.places(), {})

    def test_old_batch_row_stores_its_absolute_batch_path(self) -> None:
        batch = self.batch("setupwait2", "aws hana-setup-wait " + "a" * 40)
        self.assertEqual(self.run_line("add", "builds setupwait3", "--batch", os.path.relpath(batch)), (0, "", ""))
        self.assertEqual(self._rows()["builds setupwait3"]["batch"], str(Path(batch).resolve()))

    def test_next_keeps_a_legacy_row_with_only_commits(self) -> None:
        label = "builds hashes"
        self._add_approved_legacy(label, "a" * 40)
        self.assertEqual(self.run_line("next"), (0, "", ""))
        self.assertIn(label, self._rows())

    def test_next_keeps_the_approved_legacy_row_for_migration_and_claim(self) -> None:
        label, commit = "builds legacy", "a" * 40
        batch = self.batch("legacy", self._invocation(label, commit, "L1"))
        with land_queue.edited() as rows:
            rows.append({"label": label, "batch": batch, "commits": [], "added": ""})

        self.assertEqual(self.run_line("claim-group"), (0, "", ""))
        self.assertEqual(self.run_line("next"), (0, "", ""))
        self.assertIn(label, self._rows())
        self._approve(label, commit)

        self.assertEqual(self.run_line("next"), (0, "", ""))
        self.assertEqual(self._rows()[label]["batch"], batch)
        self.assertEqual(self.run_line("migrate", "--label", label, "--destination", "example",
                                       "--branch", "production", "--policy", "full"), (0, "", ""))
        status, output, error = self.run_line("next")
        self.assertEqual((status, error), (0, ""))
        group = merge_group_record.load(output.strip())
        self.assertEqual(self._rows()[label].get("claimed_by"), group.group_id)

    def test_next_keeps_a_legacy_batch_with_an_unapproved_commit_after_started(self) -> None:
        label, approved, unapproved = "builds legacy", "a" * 40, "b" * 40
        first = f"builds first {approved} --started {STARTED} --shrink"
        second = f"--started {STARTED} builds second {unapproved} --shrink"
        batch = self.batch("legacy", first)
        self.assertEqual(self.run_line("add", label, "--batch", batch), (0, "", ""))
        self._approve(label, approved)
        _ = self.batch("legacy", first, second)

        self.assertEqual(self.run_line("next"), (0, "", ""))
        self.assertIn(label, self._rows())

    def test_open_blocking_fixes_go_to_the_front_in_arrival_order(self) -> None:
        self._private_list()
        first = self._blocker("Main fails the first test")
        second = self._blocker("Main fails the second test")
        self._add_approved("builds ordinary", "a" * 40, item="L3")
        self._add_approved("builds first", "b" * 40, item=first.id)
        self._add_approved("builds second", "c" * 40, item=second.id)
        self.assertEqual(list(self._rows()), ["builds first", "builds second", "builds ordinary"])
        self.assertEqual(self._claimed_labels(land_queue.take_next()), ["builds ordinary"])
        self.assertIn("b" * 40, shlex.split(land_queue.take_urgent()))

    def test_fix_for_a_former_keepers_item_goes_to_the_front(self) -> None:
        self._private_list()
        item = self._blocker("Main fails a test")
        former = staff.StaffId("former-keeper")
        former_folder = list_records.folder(former)
        former_folder.mkdir(parents=True)
        _ = (list_records.folder(OTHER.id) / f"{item.id}.md").rename(former_folder / f"{item.id}.md")

        self._add_approved("builds ordinary", "a" * 40, item="L2")
        self._add_approved("builds fix", "b" * 40, item=item.id)
        rows = land_queue.read_items()
        assert not isinstance(rows, land_queue.NoLine)
        self.assertEqual(rows[0].get("item"), f"{former}/{item.id}")
        self.assertEqual(self._claimed_labels(land_queue.take_next()), ["builds ordinary"])
        self.assertIn("b" * 40, shlex.split(land_queue.take_urgent()))

    def test_take_bypass_takes_a_red_main_fix_first_with_no_urgent_flag(self) -> None:
        self._private_list()
        _ = the_list.add(OTHER.id, "A queued change", owner=RUNNER.id, source="test", changes={})
        red = self._blocker("Main fails a test")
        self._add_approved("urgent l1", "a" * 40, urgent=True)
        self._add_approved("builds ordinary", "b" * 40)
        self._add_approved("builds fix", "c" * 40, item=red.id)
        self.assertIn("builds fix: ccccccccc (red fix: next for take-bypass)", land_queue.listing())

        words = shlex.split(land_queue.take_urgent())

        self.assertEqual(words[4:], [*shlex.split(self._invocation("builds fix", "c" * 40, red.id)), "--tests-after-merge"])
        self.assertEqual(list(self._rows()), ["urgent l1", "builds ordinary"])

    def test_take_bypass_reports_a_damaged_bare_list_id(self) -> None:
        self._private_list()
        self._add_approved("builds fix", "c" * 40, item="L1")
        self.assertEqual(self._rows()["builds fix"].get("item"), "L1")
        red = self._blocker("Main fails a test")
        path = list_records.folder(OTHER.id) / f"{red.id}.md"
        original = path.read_bytes()
        _ = path.write_bytes(b"missing frontmatter")
        before = self._rows()

        status, output, error = self.run_line("take-bypass")

        self.assertEqual(self._rows(), before)
        self.assertEqual((status, output), (1, ""))
        self.assertIn(red.id, error)
        self.assertIn("missing frontmatter", error)
        _ = path.write_bytes(original)
        unrelated = self._blocker("Another test fails")
        _ = (path.parent / f"{unrelated.id}.md").write_bytes(b"missing frontmatter")
        status, output, error = self.run_line("take-bypass")
        self.assertEqual((status, error), (0, ""))
        self.assertIn("c" * 40, output)

    def test_a_closed_blocking_item_makes_no_red_fix(self) -> None:
        self._private_list()
        red = self._blocker("Main fails a test")
        self._add_approved("builds fix", "c" * 40, item=red.id)
        _ = the_list.close(OTHER.id, red.id, "The test passes.", source="test")

        self.assertEqual(land_queue.take_urgent(), "")
        self.assertEqual(list(self._rows()), ["builds fix"])

    def _held_behind_a_red_fix(self) -> tuple[list_records.ListItem, list_records.ListItem]:
        """Hold one row on a main-red item and one on another item; claim the red fix as a claim."""
        self._private_list()
        red = self._blocker("Main fails a test")
        other = self._blocker("Main fails another test")
        self._add_approved("builds held", "a" * 40)
        self._add_approved("builds other", "b" * 40)
        land_queue.hold_rows(["builds held"], [ListDestination(OTHER.id, red.number)])
        land_queue.hold_rows(["builds other"], [ListDestination(OTHER.id, other.number)])
        self._add_approved("builds fix", "c" * 40, item=red.id)
        self.assertNotEqual(land_queue.take_urgent(), "")
        return red, other

    def test_a_green_gate_of_a_red_fix_releases_the_rows_held_on_its_item(self) -> None:
        """linus, Dec 13 (List 2467): a held row waited for the producer to close the item after the fix merged."""
        red, other = self._held_behind_a_red_fix()

        self.assertEqual(land_queue.release_red_fix_holds("example", "c" * 40), f"{OTHER.id}/{red.id}")

        rows = self._rows()
        self.assertEqual(rows["builds held"].get("held_on"), [])
        self.assertEqual(rows["builds other"].get("held_on"), [f"{OTHER.id}/{other.id}"])
        self.assertIsNot(list_records.load(OTHER.id, red.id).state, list_records.ItemState.CLOSED)
        self.assertEqual(land_queue.release_red_fix_holds("example", "c" * 40), "")

    def test_a_gate_of_another_commit_keeps_the_holds(self) -> None:
        red, _other = self._held_behind_a_red_fix()

        self.assertEqual(land_queue.release_red_fix_holds("example", "d" * 40), "")

        self.assertEqual(self._rows()["builds held"].get("held_on"), [f"{OTHER.id}/{red.id}"])

    def test_same_red_fix_commit_in_two_productions_releases_separate_items(self) -> None:
        red, other = self._held_behind_a_red_fix()
        first = shlex.split(land_queue.take_urgent())
        with land_queue.run_urgent_claim(first[3], first) as run:
            run.finish()
        self._add_approved("other fix", "c" * 40, item=other.id, destination="different")
        self.assertIn("different", shlex.split(land_queue.take_urgent()))
        saved = cast(dict[str, str], json.loads((self.root / "red-fix-gates.json").read_text()))
        self.assertCountEqual(saved.values(), [f"{OTHER.id}/{red.id}", f"{OTHER.id}/{other.id}"])
        self.assertEqual(land_queue.release_red_fix_holds("example", "c" * 40), f"{OTHER.id}/{red.id}")
        self.assertEqual(self._rows()["builds other"].get("held_on"), [f"{OTHER.id}/{other.id}"])
        self.assertEqual(land_queue.release_red_fix_holds("different", "c" * 40), f"{OTHER.id}/{other.id}")
        self.assertEqual(self._rows()["builds other"].get("held_on"), [])

    def test_green_gate_reads_a_legacy_red_fix_key(self) -> None:
        red, _other = self._held_behind_a_red_fix()
        item = f"{OTHER.id}/{red.id}"
        _ = (self.root / "red-fix-gates.json").write_text(json.dumps({"c" * 40: item}))
        self.assertEqual(land_queue.release_red_fix_holds("example", "c" * 40), item)
        self.assertEqual(self._rows()["builds held"].get("held_on"), [])

    def test_next_releases_a_row_only_when_both_items_close(self) -> None:
        self._private_list()
        first = self._blocker("Main fails the first test")
        second = self._blocker("Main fails the second test")
        label = "builds held"
        self._add_approved(label, "a" * 40)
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
        self.assertEqual(self._claimed_labels(land_queue.take_next()), [label])

    def test_a_closed_copy_does_not_release_a_row_held_on_the_open_item(self) -> None:
        self._private_list()
        item = self._blocker("Main fails a test")
        original = list_records.folder(OTHER.id) / f"{item.id}.md"
        open_contents = original.read_bytes()
        _ = the_list.close(OTHER.id, item.id, "The test passes.", source="test")
        former_folder = list_records.folder(staff.StaffId("former-keeper"))
        former_folder.mkdir(parents=True)
        _ = (former_folder / original.name).write_bytes(original.read_bytes())
        _ = original.write_bytes(open_contents)

        label = "builds held"
        self._add_approved(label, "a" * 40)
        land_queue.hold_rows([label], [ListDestination(OTHER.id, item.number)])
        self.assertEqual(self.run_line("next"), (0, "", ""))
        _ = the_list.close(OTHER.id, item.id, "The test passes.", source="test")
        self.assertEqual(self._claimed_labels(land_queue.take_next()), [label])

    def test_an_unreadable_unrelated_item_does_not_stop_the_claim(self) -> None:
        self._private_list()
        item = self._blocker("Main fails a test")
        unrelated = self._blocker("Main fails another test")
        _ = (list_records.folder(OTHER.id) / f"{unrelated.id}.md").write_bytes(b"\xff")

        self._add_approved("builds held", "a" * 40)
        self._add_approved("builds ready", "b" * 40, item="L3")
        land_queue.hold_rows(["builds held"], [ListDestination(OTHER.id, item.number)])
        self.assertEqual(self._claimed_labels(land_queue.take_next()), ["builds ready"])
        self.assertEqual(self.run_line("next"), (0, "", ""))

    def test_next_retries_filing_and_waits_for_the_item_to_close(self) -> None:
        self._private_list()
        label = "builds held"
        module = "lib/test_gate.py"
        group_id, log = "group", self.root / "gate.log"
        self._add_approved(label, "a" * 40)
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
        self.assertEqual(self._claimed_labels(land_queue.take_next(retry_filing=file)), [label])
        closed, = the_list.records(OTHER.id, include_closed=True)
        self.assertEqual(closed.id, item.id)

    def test_filing_retry_updates_held_rows_on_both_sides_of_a_ready_row(self) -> None:
        self._private_list()
        first, ready, last = "builds first", "builds ready", "builds last"
        module = "lib/test_gate.py"
        group_id, log = "group", self.root / "gate.log"
        for label, commit in zip((first, ready, last), "abc", strict=True):
            self._add_approved(label, commit * 40, item="L3")
        with contextlib.redirect_stdout(io.StringIO()):
            land_queue.hold_filing_failure([first, last], module, "merge", cause=BlockingCause.MAIN_RED,
                                          group_id=group_id, log=log)

        calls: list[tuple[str, Path, str, BlockingCause]] = []

        def file(failed_module: str, saved_log: Path, saved_group: str, cause: BlockingCause) -> land_queue.FiledBlockingItem:
            calls.append((failed_module, saved_log, saved_group, cause))
            item = self._blocker(f"Main fails {failed_module}")
            return land_queue.FiledBlockingItem(ListDestination(OTHER.id, item.number))

        ready_group = land_queue.take_next(retry_filing=file)
        self.assertEqual(self._claimed_labels(ready_group), [ready])
        self._finish_claim(ready_group)
        item, = the_list.records(OTHER.id)
        rows = land_queue.read_items()
        assert not isinstance(rows, land_queue.NoLine)
        self.assertEqual([(row["label"], row.get("held_on")) for row in rows],
                         [(first, [f"{OTHER.id}/{item.id}"]), (last, [f"{OTHER.id}/{item.id}"])])
        _ = the_list.close(OTHER.id, item.id, "The test passes.", source="test")
        self.assertEqual(self._claimed_labels(land_queue.take_next(retry_filing=file)), [first, last])
        self.assertEqual(calls, [(module, log, group_id, BlockingCause.MAIN_RED)])

    def test_retry_keeps_holds_for_a_different_cause_of_the_same_module(self) -> None:
        self._private_list()
        intermittent, ready, main_red = "builds intermittent", "builds ready", "builds main-red"
        module = "select:lib/test_gate.py"
        first_log, second_log = self.root / "first.log", self.root / "second.log"
        for label, commit in zip((intermittent, ready, main_red), "abc", strict=True):
            self._add_approved(label, commit * 40, item="L3")
        with contextlib.redirect_stdout(io.StringIO()):
            land_queue.hold_filing_failure([intermittent], module, "merge", cause=BlockingCause.INTERMITTENT,
                                          group_id="first", log=first_log)
            land_queue.hold_filing_failure([main_red], module, "merge", cause=BlockingCause.MAIN_RED,
                                          group_id="second", log=second_log)

        calls: list[tuple[str, Path, str, BlockingCause]] = []
        records: dict[BlockingCause, list_records.ListItem] = {}

        def file(failed_module: str, saved_log: Path, saved_group: str, cause: BlockingCause) -> land_queue.FiledBlockingItem:
            calls.append((failed_module, saved_log, saved_group, cause))
            item = self._blocker(f"Test {failed_module} failed with cause {cause}")
            records[cause] = item
            return land_queue.FiledBlockingItem(ListDestination(OTHER.id, item.number))

        group_id = land_queue.take_next(retry_filing=file)
        self.assertEqual(self._claimed_labels(group_id), [ready])
        self._finish_claim(group_id)
        first_item = records[BlockingCause.INTERMITTENT]
        second_item = records[BlockingCause.MAIN_RED]
        rows = land_queue.read_items()
        assert not isinstance(rows, land_queue.NoLine)
        self.assertEqual([(row["label"], row.get("held_on")) for row in rows],
                         [(intermittent, [f"{OTHER.id}/{first_item.id}"]),
                          (main_red, [f"{OTHER.id}/{second_item.id}"])])
        _ = the_list.close(OTHER.id, first_item.id, "The intermittent failure is fixed.", source="test")
        group_id = land_queue.take_next()
        self.assertEqual(self._claimed_labels(group_id), [intermittent])
        self._finish_claim(group_id)
        self.assertEqual(land_queue.take_next(retry_filing=file), "")
        self.assertNotEqual(second_item.id, first_item.id)
        _ = the_list.close(OTHER.id, second_item.id, "The test on main passes.", source="test")
        self.assertEqual(self._claimed_labels(land_queue.take_next(retry_filing=file)), [main_red])
        self.assertEqual(calls, [(module, first_log, "first", BlockingCause.INTERMITTENT),
                                 (module, second_log, "second", BlockingCause.MAIN_RED)])

    def test_a_failed_retry_keeps_the_marker(self) -> None:
        label, module = "builds held", "lib/test_gate.py"
        group_id, log = "group", self.root / "gate.log"
        self._add_approved_legacy(label, "a" * 40)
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
                    ("add", "sdlc two", "--commit", "xyz"), ("remove", "none"),
                    ("move", "none", "--words", "move it", "--tab", "merge", "--at", STARTED)]
        for argv in refusals:
            status, _, error = self.run_line(*argv)
            self.assertEqual(status, 1, argv)
            self.assertTrue(error.startswith("land_queue: "), argv)
        for label in ("builds", "builds setup wait", "", "builds  setupwait3", "builds\tsetupwait3"):
            with self.subTest(label=label):
                status, output, error = self.run_line("add", label, "--commit", "b" * 40)
                self.assertEqual((status, output), (1, ""))
                self.assertIn("two words separated by one space", error)
        self.assertEqual(self.run_line("list")[1], "1. sdlc one: aaaaaaaaa (old row: no invocation, run migrate)\n")

    def test_next_keeps_legacy_rows_with_invalid_fields(self) -> None:
        batch = self.batch("setupwait2", "aws hana-setup-wait " + "a" * 40)
        spaced_batch = self.batch("setup wait", "aws hana-setup-wait " + "a" * 40)
        cases = (("builds", batch), ("builds setup wait", batch), ("", batch), ("builds setupwait3", spaced_batch))
        for label, stored_batch in cases:
            with self.subTest(label=label, batch=stored_batch):
                with land_queue.edited() as items:
                    items[:] = [
                        {"label": label, "batch": stored_batch, "commits": [], "added": "",
                         "approval": {"by": OTHER.id, "commit": "a" * 40, "time": STARTED}},
                        {"label": "builds second", "batch": "", "commits": ["b" * 40], "added": "",
                         "approval": {"by": OTHER.id, "commit": "b" * 40, "time": STARTED}},
                    ]
                before = land_queue.line_path().read_bytes()
                self.assertEqual(self.run_line("next"), (0, "", ""))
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
        self.assertEqual(self.run_line("next")[0], 1)
        _ = land_queue.line_path().write_text('[{"batch": ""}]')
        self.assertEqual(land_queue.places(), {})

    @staticmethod
    def _invocation(label: str, commit: str, item: str, *, urgent: bool = False, review_trial: str = TRIAL) -> str:
        words = (*label.split(), commit, "--list-item", item, "--started", STARTED,
                 "--review-trial", review_trial, "--delivers", "Queue fixture change")
        return shlex.join((*words, "--tests-after-merge") if urgent else words)

    @staticmethod
    def _row_args(label: str, commit: str, *, item: str = "L1", destination: str = "example",
                  branch: str = "production", policy: str = "full",
                  review_trial: str = TRIAL) -> tuple[str, ...]:
        fields = (label, "--commit", commit, "--item", item,
                  "--invocation", LandQueueTests._invocation(label, commit, item, review_trial=review_trial),
                  "--destination", destination, "--branch", branch, "--policy", policy)
        return fields

    def _add_approved(self, label: str, commit: str, *, item: str = "L1", destination: str = "example",
                      branch: str = "production", policy: str = "full", urgent: bool = False) -> None:
        fields = self._row_args(label, commit, item=item, destination=destination, branch=branch, policy=policy)
        self.assertEqual(self.run_line("add", *fields), (0, "", ""))
        self._approve(label, commit)
        if urgent:
            self._order(label)

    def _order(self, label: str, kind: str = "bypass") -> None:
        with patch.object(staff, "caller_identity", return_value="session-1"):
            self.assertEqual(self.run_line(kind, label, "--words", " do this now ",
                                           "--tab", "merge", "--at", STARTED), (0, "", ""))

    def _move(self, label: str, place: int) -> None:
        with patch.object(staff, "caller_identity", return_value="session-1"):
            self.assertEqual(self.run_line("move", label, "--place", str(place), "--words", "move it",
                                           "--tab", "merge", "--at", STARTED), (0, "", ""))

    def _approve(self, label: str, commit: str) -> None:
        self.assertEqual(self.run_line("approve", "--label", label, "--commit", commit, "--by", OTHER.id), (0, "", ""))

    def _rows(self) -> dict[str, land_queue.LineItem]:
        rows = land_queue.read_items()
        assert not isinstance(rows, land_queue.NoLine)
        return {row["label"]: row for row in rows}

    def _live_groups(self) -> list[merge_group_record.GroupRecord]:
        return [merge_group_record.load(path.stem) for path in land_queue.line_path().parent.glob("groups/g-*.json")]

    def _claim(self) -> merge_group_record.GroupRecord:
        claim = land_queue.claim_group()
        assert claim is not None
        return merge_group_record.load(claim.group_id)

    def _claimed_labels(self, group_id: str) -> list[str]:
        return [member.title for member in merge_group_record.load(group_id).members]

    def _finish_claim(self, group_id: str) -> None:
        group = merge_group_record.load(group_id)
        for member in group.members:
            group = group.set_outcome(member.row, merge_bisect.Outcome.MERGED, published_tip="1" * 40,
                                      completion_receipt="merged")
        _ = group.close()
        land_queue.release_group(group_id)

    def test_add_refuses_a_bad_review_trial_before_writing(self) -> None:
        args = self._row_args("alpha l1", "a" * 40, review_trial=BAD_TRIAL)
        self.assertEqual(self.run_line("add", *args), (1, "", f"land_queue: {TRIAL_REFUSAL}\n"))
        self.assertEqual(list(self.root.iterdir()), [])

    def test_add_accepts_a_valid_review_trial(self) -> None:
        label, commit = "alpha l1", "a" * 40
        self.assertEqual(self.run_line("add", *self._row_args(label, commit)), (0, "", ""))
        self.assertEqual(self._rows()[label].get("invocation"), self._invocation(label, commit, "L1"))

    def test_add_accepts_an_unknown_code_count(self) -> None:
        trial = TRIAL.replace("code 3", "code unknown")
        self.assertEqual(self.run_line("add", *self._row_args("alpha l1", "a" * 40, review_trial=trial)), (0, "", ""))

    def test_claim_group_returns_only_the_saved_row_with_a_bad_review_trial(self) -> None:
        broken, valid = ("alpha l1", "a" * 40), ("beta l1", "b" * 40)
        self._add_approved(*broken)
        self._add_approved(*valid)
        with land_queue.edited() as rows:
            rows[0]["invocation"] = self._invocation(*broken, "L1", review_trial=BAD_TRIAL)

        status, output, error = self.run_line("claim-group")

        group, = self._live_groups()
        self.assertEqual((status, output), (0, group.group_id + "\n"))
        self.assertEqual(error, f"send alpha: phase l1 ({broken[1][:12]}): {TRIAL_REFUSAL}\n")
        self.assertEqual(self._claimed_labels(group.group_id), [valid[0]])
        self.assertEqual(list(self._rows()), [valid[0]])
        receipt = land_runs.last_results()[broken[1]]
        self.assertEqual((receipt["step"], receipt["state"], receipt["detail"]), ("input", "returned", TRIAL_REFUSAL))
        self.assertEqual(self.run_line("claim-group"), (0, "", ""))

    def test_a_row_with_no_list_item_is_refused_at_add(self) -> None:
        self._private_list()
        _ = the_list.add(OTHER.id, "A queued change", owner=RUNNER.id, source="test", changes={})
        reason = "2222222222 names no List item; nothing was pushed."

        def check(unit: str, _destination: str, _branch: str, _line: str, **_: str) -> tuple[str, ...]:
            if unit == "noitem":
                raise production_doc.Refusal(reason)
            return ("L1",)

        with patch.object(merge_checkpoint, "validate_queued_checkpoint", side_effect=check):
            self._add_approved("unit-1 l1", "1" * 40)
            status, _, error = self.run_line("add", *self._row_args("noitem 2", "2" * 40, item="L1"))
        self.assertEqual(status, 1)
        self.assertIn(f"noitem: {reason}", error)
        self.assertEqual(list(self._rows()), ["unit-1 l1"])
        self.assertEqual(self._rows()["unit-1 l1"].get("items"), ["L1"])

    def test_the_claim_reads_the_items_saved_at_add(self) -> None:
        self._private_list()
        _ = the_list.add(OTHER.id, "A queued change", owner=RUNNER.id, source="test", changes={})
        resolved: list[str] = []

        def check(unit: str, _destination: str, _branch: str, _line: str, **_: str) -> tuple[str, ...]:
            resolved.append(unit)
            return ("L1", "L7") if unit == "unit-2" else ("L1",)

        with patch.object(merge_checkpoint, "validate_queued_checkpoint", side_effect=check):
            self._add_approved("unit-1 l1", "1" * 40)
            self._add_approved("unit-2 l1", "2" * 40)
            added = list(resolved)
            group = self._claim()
        self.assertEqual(added, ["unit-1", "unit-2"])
        self.assertEqual(resolved, added)
        self.assertEqual([(member.row.unit, member.items) for member in group.members],
                         [("unit-1", ("L1",)), ("unit-2", ("L1", "L7"))])

    def test_a_row_from_before_one_source_resolves_its_items_once_at_the_claim(self) -> None:
        self._private_list()
        _ = the_list.add(OTHER.id, "A queued change", owner=RUNNER.id, source="test", changes={})
        self._add_approved("unit-1 l1", "1" * 40)
        self._add_approved("noitem 2", "2" * 40)
        with land_queue.edited() as rows:
            for row in rows:
                _ = row.pop("items", None)
        reason = "2222222222 names no List item; nothing was pushed."

        def check(unit: str, _destination: str, _branch: str, _line: str, **_: str) -> tuple[str, ...]:
            if unit == "noitem":
                raise production_doc.Refusal(reason)
            return ("L1",)

        with patch.object(merge_checkpoint, "validate_queued_checkpoint", side_effect=check):
            group = self._claim()
            status, listing, _ = self.run_line("list")
        self.assertEqual([(member.row.unit, member.items) for member in group.members], [("unit-1", ("L1",))])
        self.assertEqual(self._rows()["unit-1 l1"].get("items"), ["L1"])
        self.assertEqual(status, 0)
        self.assertIn(f"noitem 2: {'2' * 9} (noitem: {reason})", listing)

    def test_the_add_resolves_the_items_with_the_queue_item(self) -> None:
        self._private_list()
        _ = the_list.add(OTHER.id, "A queued change", owner=RUNNER.id, source="test", changes={})
        seen: list[str] = []

        def check(_unit: str, _destination: str, _branch: str, _line: str, *, list_item: str = "") -> tuple[str, ...]:
            seen.append(list_item)
            return (list_item,)

        with patch.object(merge_checkpoint, "validate_queued_checkpoint", side_effect=check):
            self.assertEqual(self.run_line("add", *self._row_args("unit-1 l1", "1" * 40)), (0, "", ""))
        self.assertEqual(seen, ["L1"])
        self.assertEqual(self._rows()["unit-1 l1"].get("items"), ["L1"])

    def test_a_direct_batch_claims_its_clear_rows_when_one_legacy_row_is_refused(self) -> None:
        self._private_list()
        _ = the_list.add(OTHER.id, "A queued change", owner=RUNNER.id, source="test", changes={})
        self._add_approved("unit-1 l1", "1" * 40)
        self._add_approved("noitem l1", "2" * 40)
        with land_queue.edited() as rows:
            for row in rows:
                _ = row.pop("items", None)
        reason = "2222222222 names no List item; nothing was pushed."

        def check(unit: str, _destination: str, _branch: str, _line: str, **_: str) -> tuple[str, ...]:
            if unit == "noitem":
                raise production_doc.Refusal(reason)
            return ("L1",)

        requested = (land_queue.BatchCommit("unit-1", "l1", "1" * 40), land_queue.BatchCommit("noitem", "l1", "2" * 40))
        with patch.object(merge_checkpoint, "validate_queued_checkpoint", side_effect=check):
            claim = land_queue.claim_group(destination=("example", "production"), requested=requested)
        assert claim is not None
        group = merge_group_record.load(claim.group_id)
        self.assertEqual([member.row.unit for member in group.members], ["unit-1"])
        self.assertEqual(claim.refused, (f"noitem: {reason}",))
        self.assertFalse(self._rows()["noitem l1"].get("claimed_by"))

    def _claim_behind_another_destination(self, head: tuple[str, str, str], wanted: tuple[str, str, str]) -> None:
        """List 2467: a free row of another destination at the head of the line holds no claim."""
        self._private_list()
        _ = the_list.add(OTHER.id, "A queued change", owner=RUNNER.id, source="test", changes={})
        for label, commit, destination in (head, wanted):
            self._add_approved(label, commit, destination=destination)
        label, commit, destination = wanted
        unit, phase = label.split()
        claim = land_queue.claim_group(destination=(destination, "production"),
                                       requested=(land_queue.BatchCommit(unit, phase, commit),))
        assert claim is not None
        group = merge_group_record.load(claim.group_id)
        self.assertEqual([(member.row.unit, member.row.commit) for member in group.members], [(unit, commit)])
        self.assertEqual((group.pinned.production, group.pinned.merge_branch), (destination, "production"))
        self.assertFalse(self._rows()[head[0]].get("claimed_by"))

    @staticmethod
    def _wake(reason: str, destination: str) -> str:
        return (f"merge line: {reason}. Rows wait for {destination}. "
                + "When no group runs, check take-bypass, take-merge-first, recover-group and claim-group in that order.")

    def _line_unit(self) -> staff.StaffRow:
        self._private_list()
        owner = replace(RUNNER, name="linus")
        unit = replace(EXEMPT_ROW, name="natemerge", parent=staff.ReportsTo(owner.id), unit_type=staff.UnitDetails("merge"))
        other = replace(OWNER, name="cargo-liner-merges", unit_type=staff.UnitDetails("merge"))
        self.merge_units.update({"linus": unit, "cargo-liner": other})
        _ = (self.root / "staff.json").write_text(
            json.dumps({"schema": 1, "rows": [row.to_json() for row in (OTHER, owner, unit)]}), encoding="utf-8")
        _ = self.enterContext(patch.object(target_config, "lane_exempt_staff", return_value=unit.name))
        return unit

    def test_each_destination_wakes_the_line_unit_once_on_add(self) -> None:
        unit = self._line_unit()
        for index, destination in enumerate(("cargo-liner", "linus"), 1):
            label = f"unit-{index} l1"
            self.wakes.clear()
            args = self._row_args(label, str(index) * 40, destination=destination)
            self.assertEqual(self.run_line("add", *args), (0, "", ""))
            recipients = {unit.id, self.merge_units[destination].id}
            self.assertCountEqual(self.wakes, [(member, self._wake(f"row {label} added", destination))
                                               for member in recipients])

    def test_a_group_end_wakes_the_line_unit_once_for_all_other_destinations(self) -> None:
        unit = self._line_unit()
        self._add_approved("unit-1 l1", "1" * 40, destination="cargo-liner")
        claim = self._claim()
        self._add_approved("unit-2 l1", "2" * 40, destination="linus")
        self._add_approved("unit-3 l1", "3" * 40, destination="different")
        self.wakes.clear()
        self._finish_claim(claim.group_id)
        self.assertEqual(self.wakes, [(unit.id, self._wake(f"group {claim.group_id} ended", "different, linus"))])

    def test_a_waiting_cargo_row_wakes_the_line_unit_when_another_group_ends(self) -> None:
        unit = self._line_unit()
        self._add_approved("unit-1 l1", "1" * 40, destination="different")
        claim = self._claim()
        self._add_approved("unit-2 l1", "2" * 40, destination="cargo-liner")
        self.wakes.clear()
        self._finish_claim(claim.group_id)
        message = self._wake(f"group {claim.group_id} ended", "cargo-liner")
        self.assertCountEqual(self.wakes, [(unit.id, message), (self.merge_units["cargo-liner"].id, message)])

    def test_the_line_unit_does_not_wake_itself(self) -> None:
        unit = self._line_unit()
        with patch.object(staff, "caller_identity", return_value=str(unit.current_session)):
            self._add_approved("unit-1 l1", "1" * 40, destination="cargo-liner")
        self.assertEqual(self.wakes, [(self.merge_units["cargo-liner"].id,
                                      self._wake("row unit-1 l1 added", "cargo-liner"))])

    def test_a_publish_wakes_the_merge_unit_of_the_destination_with_its_own_key(self) -> None:
        """List 2467, Dec 14: a group published to cargo-liner-merges-integration; its merge unit heard nothing."""
        self._private_list()
        self.merge_units.update({"example": RUNNER})
        land_queue.wake_published("example", "production", "g-1", "f" * 40)
        self.assertEqual(self.wakes, [(RUNNER.id, "merge line: group g-1 published ffffffffff to production of example. "
                                       + "Run the CI and land of that branch.")])
        self.assertEqual(self.wake_keys, [f"merge-published-{RUNNER.id}"])
        self.wakes.clear()
        with patch.object(staff, "caller_identity", return_value=str(RUNNER.current_session)):
            land_queue.wake_published("example", "production", "g-1", "f" * 40)
        self.assertEqual(self.wakes, [])

    def test_a_group_end_does_not_wake_the_merge_unit_of_the_group(self) -> None:
        unit = self._line_unit()
        self.merge_units.update({"example": unit, "different": unit})
        self._add_approved("unit-1 l1", "1" * 40, destination="example")
        self._add_approved("other-production l1", "a" * 40, destination="different")
        claim = land_queue.claim_group(destination=("different", "production"),
                                       requested=(land_queue.BatchCommit("other-production", "l1", "a" * 40),))
        assert claim is not None
        self.wakes.clear()
        self._finish_claim(claim.group_id)
        self.assertEqual(self.wakes, [])

    def test_a_destination_claims_its_row_behind_a_row_of_another_destination(self) -> None:
        self._claim_behind_another_destination(("unit-1 l1", "1" * 40, "example"),
                                               ("other-production l1", "a" * 40, "different"))

    def test_the_other_destination_claims_its_row_behind_the_first_one(self) -> None:
        self._claim_behind_another_destination(("other-production l1", "a" * 40, "different"),
                                               ("unit-1 l1", "1" * 40, "example"))

    def test_a_group_to_recover_holds_only_claims_of_its_own_destination(self) -> None:
        """List 2467: an unfinished group of one destination does not hold the claim of another destination."""
        self._private_list()
        _ = the_list.add(OTHER.id, "A queued change", owner=RUNNER.id, source="test", changes={})
        self._add_approved("unit-1 l1", "1" * 40, destination="example")
        first = land_queue.claim_group(destination=("example", "production"),
                                       requested=(land_queue.BatchCommit("unit-1", "l1", "1" * 40),))
        assert first is not None
        self._add_approved("unit-2 l1", "2" * 40, destination="example")
        self._add_approved("other-production l1", "a" * 40, destination="different")
        other = land_queue.claim_group(destination=("different", "production"),
                                       requested=(land_queue.BatchCommit("other-production", "l1", "a" * 40),))
        assert other is not None
        self.assertEqual([member.row.unit for member in merge_group_record.load(other.group_id).members],
                         ["other-production"])
        with self.assertRaisesRegex(land_queue.Refusal, f"Run group {first.group_id} before claiming another group"):
            _ = land_queue.claim_group(destination=("example", "production"))

    def test_a_claim_with_no_destination_skips_a_destination_with_an_open_group(self) -> None:
        """sdlc Dec 14: group 52 at the head destination refused every claim; rows of other destinations waited."""
        self._private_list()
        _ = the_list.add(OTHER.id, "A queued change", owner=RUNNER.id, source="test", changes={})
        self._add_approved("unit-1 l1", "1" * 40, destination="example")
        first = land_queue.claim_group(destination=("example", "production"),
                                       requested=(land_queue.BatchCommit("unit-1", "l1", "1" * 40),))
        assert first is not None
        self._add_approved("unit-2 l1", "2" * 40, destination="example")
        self._add_approved("other-production l1", "a" * 40, destination="different")
        other = land_queue.claim_group()
        assert other is not None
        group = merge_group_record.load(other.group_id)
        self.assertEqual([member.row.unit for member in group.members], ["other-production"])
        self.assertEqual(group.pinned.production, "different")
        self.assertFalse(self._rows()["unit-2 l1"].get("claimed_by"))
        with self.assertRaisesRegex(land_queue.Refusal, f"Run group {first.group_id} before claiming another group"):
            _ = land_queue.claim_group()

    def _merge_caller(self) -> staff.StaffRow:
        self._private_list()
        merger = staff.StaffRow(staff.StaffId("5c1d6a8e-3f4b-4e8a-9a51-0d2f4b7c9e13"), "unit", "merger",
                                staff.ReportsTo(RUNNER.id), unit_type=staff.UnitDetails("merge"),
                                current_session=staff.StaffId("9b0e2d71-6c3a-4f58-8e14-7a5d3c2b1f60"))
        _ = (self.root / "staff.json").write_text(
            json.dumps({"schema": 1, "rows": [row.to_json() for row in (OTHER, RUNNER, merger)]}), encoding="utf-8")
        return merger

    def test_claim_group_skips_another_merge_units_row(self) -> None:
        merger = self._merge_caller()
        _ = the_list.add(OTHER.id, "A queued change", owner=RUNNER.id, source="test", changes={})
        self._add_approved("other-production l1", "a" * 40, destination="different")
        self._add_approved("unit-1 l1", "1" * 40)
        before = self._rows()["other-production l1"]
        self.merge_units.update({"example": merger, "different": RUNNER})
        with patch.object(staff, "caller_identity", return_value=str(merger.current_session)):
            group = self._claim()
        self.assertEqual(group.pinned.production, "example")
        self.assertEqual([member.row.unit for member in group.members], ["unit-1"])
        self.assertEqual(self._rows()["other-production l1"], before)
        self.assertFalse(before.get("claimed_by"))

    def _use_legacy_claim(self, claim_id: str) -> None:
        path = self.root / "bump-claim.json"
        saved = cast(dict[str, object], json.loads(path.read_text()))
        if "row" not in saved:
            _ = path.write_text(json.dumps(saved[claim_id]))

    def test_urgent_recovery_checks_the_running_commits_of_its_destination_only(self) -> None:
        self._private_list()
        commit = "a" * 40
        self._add_approved("urgent l1", commit, urgent=True)
        command = land_queue.take_urgent()
        self.assertTrue(command)
        for destination in ("different", "example"):
            with self.subTest(destination=destination), land_runs.landing([commit], destination=destination):
                self.assertEqual(land_queue.take_urgent(), command if destination == "different" else "")

    def test_old_worker_blocks_urgent_recovery_and_execution(self) -> None:
        self._private_list()
        self._add_approved("urgent l1", "a" * 40, urgent=True)
        command = land_queue.take_urgent()
        words = shlex.split(command)
        self._use_legacy_claim(words[3])
        with file_lock.exclusive(self.root / "bump-execution.lock"):
            with self.subTest(action="recover"):
                self.assertEqual(land_queue.take_urgent(), "")
            with self.subTest(action="run"), self.assertRaisesRegex(land_queue.Refusal, "already runs"):
                with land_queue.run_urgent_claim(words[3], words):
                    pass
        self.assertEqual(land_queue.take_urgent(), command)
        with land_queue.run_urgent_claim(words[3], words):
            self.assertIs(file_lock.probe_existing_exclusive(self.root / "bump-execution.lock"),
                          file_lock.LockAvailability.HELD)

    def test_failed_staff_read_refuses_claims_once(self) -> None:
        self._private_list()
        self._add_approved("unit-1 l1", "1" * 40)
        self._add_approved("urgent l1", "a" * 40, urgent=True)
        with patch.object(staff, "snapshot", side_effect=staff.StaffUnreadable("staff read failed")):
            for action in ("claim-group", "take-bypass", "recover-group"):
                with self.subTest(action=action):
                    status, output, error = self.run_line(action)
                    self.assertEqual((status, output), (1, ""))
                    self.assertEqual(error.count("staff read failed"), 1)
        with patch.object(staff, "snapshot", side_effect=staff.StaffAbsent("no staff record")):
            self.assertIn("a" * 40, land_queue.take_urgent())

    def test_two_merge_units_can_run_their_own_urgents_and_keep_red_fixes_out_of_groups(self) -> None:
        merger = self._merge_caller()
        other = replace(OWNER, unit_type=staff.UnitDetails("merge"))
        _ = (self.root / "staff.json").write_text(
            json.dumps({"schema": 1, "rows": [row.to_json() for row in (OTHER, RUNNER, merger, other)]}))
        self.merge_units.update({"example": merger, "different": other})
        _ = the_list.add(OTHER.id, "A queued change", owner=RUNNER.id, source="test", changes={})
        self._add_approved("other-production l1", "a" * 40, destination="different", urgent=True)
        self._add_approved("unit-1 l1", "1" * 40, urgent=True)
        with patch.object(staff, "caller_identity", return_value=str(merger.current_session)):
            first = shlex.split(land_queue.take_urgent())
            self.assertEqual(first[:2], ["--production", "example"])
        # Start the second claim with the first claim in the older file format.
        self._use_legacy_claim(first[3])
        with patch.object(staff, "caller_identity", return_value=str(other.current_session)):
            second = shlex.split(land_queue.take_urgent())
            self.assertEqual(second[:2], ["--production", "different"])
            self.assertEqual(len(land_queue.pending_urgents()), 2)
            red = self._blocker("Main fails a test")
            self._add_approved("fix l1", "c" * 40, destination="different", item=red.id)
            self.assertIsNone(land_queue.claim_group())
            self.assertEqual(shlex.split(land_queue.take_urgent()), second)
            with (land_queue.run_urgent_claim(first[3], first) as one,
                  land_queue.run_urgent_claim(second[3], second) as two):
                two.finish()
                one.finish()
            self.assertIn("c" * 40, shlex.split(land_queue.take_urgent()))

    def test_claim_group_leaves_a_red_fix_for_take_bypass(self) -> None:
        self._private_list()
        red = self._blocker("Main fails a test")
        self._add_approved("fix l1", "c" * 40, item=red.id)
        self.assertIsNone(land_queue.claim_group())
        self.assertIn("c" * 40, shlex.split(land_queue.take_urgent()))

    def test_merge_unit_skips_an_unreadable_production_and_reports_it_once(self) -> None:
        merger = self._merge_caller()
        self._add_approved("unit-1 l1", "1" * 40)
        self._add_approved("urgent l1", "a" * 40, urgent=True)
        with (patch.object(staff, "caller_identity", return_value=str(merger.current_session)),
              patch.object(land_queue, "merge_unit_of", side_effect=OSError("missing production"))):
            for action in ("claim-group", "take-bypass"):
                with self.subTest(action=action):
                    status, output, error = self.run_line(action)
                    self.assertEqual((status, output), (0, ""))
                    self.assertEqual(error.count("missing production"), 1)
        self.assertEqual(len(self._rows()), 2)

    def test_list_and_recovery_name_only_a_group_of_the_row_or_caller_destination(self) -> None:
        """linus Dec 14: list and recover-group named group 52 of another destination for every row and unit."""
        merger = self._merge_caller()
        _ = the_list.add(OTHER.id, "A queued change", owner=RUNNER.id, source="test", changes={})
        self._add_approved("unit-1 l1", "1" * 40, destination="example")
        first = land_queue.claim_group(destination=("example", "production"),
                                       requested=(land_queue.BatchCommit("unit-1", "l1", "1" * 40),))
        assert first is not None
        self._add_approved("unit-2 l1", "2" * 40, destination="example")
        self._add_approved("other-production l1", "a" * 40, destination="different")
        rows = {line.split(":", 1)[0].split(". ", 1)[1]: line for line in land_queue.listing().splitlines()}
        self.assertIn(f"waits for recovery of group {first.group_id}", rows["unit-2 l1"])
        self.assertNotIn("waits for recovery", rows["other-production l1"])
        self.merge_units.update({"example": RUNNER, "different": merger})
        with patch.object(staff, "caller_identity", return_value=str(merger.current_session)):
            self.assertIsNone(land_queue.recover_group())
            self.merge_units["example"] = merger
            recovered = land_queue.recover_group()
        assert recovered is not None
        self.assertEqual(recovered.group_id, first.group_id)

    def test_the_claim_fetches_the_commit_of_a_row_with_no_producer_go(self) -> None:
        self._private_list()
        _ = the_list.add(OTHER.id, "A queued change", owner=RUNNER.id, source="test", changes={})
        self.assertEqual(self.run_line("add", *self._row_args("unit-1 l1", "1" * 40)), (0, "", ""))
        fetched: list[str] = []

        def fetch(_destination: str, line: str) -> str:
            fetched.append(line)
            return ""

        with patch.object(merge_checkpoint, "fetch_queued_commit", side_effect=fetch):
            group = self._claim()
        self.assertEqual(fetched, [self._invocation("unit-1 l1", "1" * 40, "L1")])
        self.assertEqual([member.row.unit for member in group.members], ["unit-1"])

    def test_the_claim_fetches_before_it_takes_the_queue_lock(self) -> None:
        self._private_list()
        _ = the_list.add(OTHER.id, "A queued change", owner=RUNNER.id, source="test", changes={})
        self._add_approved("unit-1 l1", "1" * 40)
        lock = land_queue.line_path().with_name(land_queue.line_path().name + ".lock")
        seen: list[file_lock.LockAvailability] = []

        def fetch(_destination: str, _line: str) -> str:
            seen.append(file_lock.probe_existing_exclusive(lock))
            return "git fetch origin unit-1: no answer after 1 s"

        with patch.object(merge_checkpoint, "fetch_queued_commit", side_effect=fetch):
            claim = land_queue.claim_group()
        self.assertEqual(seen, [file_lock.LockAvailability.AVAILABLE])
        self.assertIsNotNone(claim)

    def test_group_claims_five_compatible_rows_in_line_order(self) -> None:
        self._private_list()
        item = the_list.add(OTHER.id, "A queued change", owner=RUNNER.id, source="test", changes={})
        self.assertEqual(item.id, "L1")
        compatible = [(f"unit-{number} l1", str(number) * 40) for number in range(1, 6)]
        first, *remaining = compatible
        self._add_approved(*first)
        self._add_approved("other-production l1", "a" * 40, destination="different")
        self._add_approved("other-branch l1", "b" * 40, branch="other")
        self._add_approved("other-policy l1", "c" * 40, policy="different")
        with land_queue.edited() as rows:
            rows.append({"label": "legacy l1", "batch": "", "commits": ["d" * 40], "added": ""})
        self._add_approved("held l1", "e" * 40)
        blocker = self._blocker("A test fails on main")
        land_queue.hold_rows(["held l1"], [ListDestination(OTHER.id, blocker.number)])
        for label, commit in remaining:
            self._add_approved(label, commit)

        claim = land_queue.claim_group()
        assert claim is not None
        group = merge_group_record.load(claim.group_id)
        self.assertIs(group.step, merge_group_record.Step.CLAIMED)
        self.assertEqual((group.pinned.production, group.pinned.merge_branch, group.pinned.gate_policy),
                         ("example", "production", "full"))
        self.assertEqual([(f"{member.row.unit} {member.row.phase}", member.row.commit) for member in group.members],
                         compatible)
        self.assertEqual([(member.approved_by, member.approved_commit) for member in group.members],
                         [(OTHER.id, commit) for _, commit in compatible])
        lines = [self._invocation(label, commit, "L1") for label, commit in compatible]
        self.assertEqual([member.line for member in group.members], lines)
        self.assertEqual(claim.batch.read_text(encoding="utf-8").splitlines(), lines)
        rows = self._rows()
        claimed = [label for label, _ in compatible]
        waiting = ["other-production l1", "other-branch l1", "other-policy l1", "legacy l1", "held l1"]
        self.assertEqual(list(rows), [claimed[0], *waiting, *claimed[1:]])
        self.assertEqual([rows[label].get("claimed_by") for label in claimed], [group.group_id] * len(compatible))
        self.assertFalse(any(rows[label].get("claimed_by") for label in waiting))

    def test_second_order_replaces_the_first_and_names_only_its_command(self) -> None:
        unit = self._line_unit()
        self._add_approved("show one", "a" * 40, destination="linus")
        for kind, title in (("merge-first", "Merge first"), ("bypass", "Bypass")):
            self.wakes.clear()
            self._order("show one", kind)
            proof = self._rows()["show one"].get("order")
            assert proof is not None
            self.assertEqual(proof["kind"], kind)
            text = (f"merge line: {title} of show one. Rows wait for linus. "
                    + f"Run take-{kind} now, also while your group runs.")
            self.assertEqual(self.wakes, [(unit.id, text)])
        self.assertIn("--tests-after-merge", self.run_line("take-bypass")[1])

    def test_claim_retries_only_the_missing_owner_notice(self) -> None:
        self._private_list()
        self._add_approved("show one", "a" * 40, urgent=True)
        with (patch.object(land_queue, "_owner_notices", return_value={"g": ["a", "b"]}) as owners,
              patch.object(land_queue, "send_merge_wake", side_effect=[True, False, True]) as send):
            self.assertEqual(land_queue.take_urgent(), "")
            self.assertIn("a" * 40, land_queue.take_urgent())
            owners.assert_called_once()
            self.assertEqual([call.args[0] for call in send.call_args_list], ["a", "b", "b"])
            self.assertEqual(send.call_args_list[1], send.call_args_list[2])

    def test_merge_first_wakes_the_unit_when_the_hold_ends(self) -> None:
        unit = self._line_unit()
        blocker = self._blocker("Main fails")
        self._add_approved("show one", "a" * 40, destination="linus")
        land_queue.hold_rows(["show one"], [ListDestination(OTHER.id, blocker.number)])
        ordinary = self.wake_keys[-1]
        self.wakes.clear()
        self._order("show one", "merge-first")
        self.assertFalse(self.wakes)
        item = f"{OTHER.id}/{blocker.id}"
        _ = (self.root / "red-fix-gates.json").write_text(json.dumps({"c" * 40: item}))
        self.assertEqual(land_queue.release_red_fix_holds("linus", "c" * 40), item)
        (recipient, text), = self.wakes
        self.assertEqual(recipient, unit.id)
        self.assertIn("take-merge-first", text)
        self.assertNotEqual(self.wake_keys[-1], ordinary)

    def test_take_merge_first_defers_to_a_bypass(self) -> None:
        self._private_list()
        self._add_approved("show one", "a" * 40)
        self._order("show one", "merge-first")
        self._add_approved("show two", "b" * 40, urgent=True)
        self.assertEqual(self.run_line("take-merge-first"), (0, "", "take-bypass comes first.\n"))
        self.assertEqual(land_queue.pending_urgents(), [])
        result = self.run_line("take-bypass")
        self.assertIn("b" * 40, result[1])
        self.assertEqual(self.run_line("take-merge-first"), (0, "", "take-bypass comes first.\n"))
        self.assertEqual(self.run_line("take-bypass"), result)

    def test_take_merge_first_defers_to_a_red_fix(self) -> None:
        self._private_list()
        _ = the_list.add(OTHER.id, "A queued change", owner=RUNNER.id, source="test", changes={})
        red = self._blocker("Main fails")
        self._add_approved("show one", "a" * 40)
        self._order("show one", "merge-first")
        self._add_approved("show fix", "b" * 40, item=red.id)
        self.assertEqual(self.run_line("take-merge-first"), (0, "", "take-bypass comes first.\n"))
        self.assertEqual(land_queue.pending_urgents(), [])
        self.assertIn("b" * 40, self.run_line("take-bypass")[1])

    def test_only_take_merge_first_recovers_its_claim(self) -> None:
        self._private_list()
        self._add_approved("show one", "a" * 40)
        self._order("show one", "merge-first")
        self.assertEqual(self.run_line("take-bypass"), (0, "", ""))
        result = self.run_line("take-merge-first")
        self.assertIn("a" * 40, result[1])
        self.assertNotIn("--tests-after-merge", result[1])
        self.assertEqual(self.run_line("take-bypass"), (0, "", ""))
        self.assertEqual(self.run_line("take-merge-first"), result)

    def _first_claim(self) -> str:
        """Claim the Merge first row "show one" and give the claim id."""
        self._private_list()
        self._add_approved("show one", "a" * 40)
        self._order("show one", "merge-first")
        return shlex.split(self.run_line("take-merge-first")[1])[3]

    def _assert_first_keeps_its_order(self, bypass: str) -> None:
        proof = self._rows()["show one"].get("order")
        assert proof is not None
        self.assertEqual((proof["kind"], proof["words"]), ("merge-first", " do this now "))
        self.assertEqual(self.run_line("take-merge-first"), (0, "", "take-bypass comes first.\n"))
        words = shlex.split(bypass)
        with land_queue.run_urgent_claim(words[3], words) as execution:
            execution.finish()
        self.assertIn("a" * 40, self.run_line("take-merge-first")[1])

    def test_a_bypass_stops_a_running_merge_first_and_keeps_its_order(self) -> None:
        from scripts.agents import detached_runs
        from scripts.build_queue import scope_activity

        claim_id = self._first_claim()
        self._add_approved("show two", "b" * 40, urgent=True)
        self.wakes.clear()
        path = self.root / "run.json"
        calls: list[tuple[Path, str]] = []
        with contextlib.ExitStack() as stack:
            stack.enter_context(land_runs.landing(["a" * 40], claim_id=claim_id, destination="example"))
            land, = land_runs.running_land_records()
            write_text_atomic(path, json.dumps({"status": "running", "command_group": land["pid"],
                                                 "command_started": land["start"]}))

            def stop(record: Path, reason: str, *, check: Callable[[], bool]) -> bool:
                calls.append((record, reason))
                self.assertTrue(check())
                land_runs.note_push()
                self.assertFalse(check(), "A run that starts its push must not stop")
                stack.close()
                return True

            with (patch.object(scope_activity, "environment_values", return_value={"UNIT_DETACHED_RECORD": str(path)}),
                  patch.object(detached_runs, "stop_command", side_effect=stop)):
                status, output, errors = self.run_line("take-bypass")
        self.assertEqual(status, 0, errors)
        self.assertEqual(calls, [(path, "Bypass of show two")])
        self.assertIn("b" * 40, output)
        waits = [owner for owner, text in self.wakes if text.startswith("Merge first of show one waits for Bypass of show two.")]
        self.assertIn(RUNNER.id, waits)
        self.assertEqual(len(waits), len(set(waits)))
        self._assert_first_keeps_its_order(output)

    def test_a_bypass_waits_for_the_push_of_a_merge_first_run(self) -> None:
        claim_id = self._first_claim()
        self._add_approved("show two", "b" * 40, urgent=True)
        with (land_runs.landing(["a" * 40], claim_id=claim_id, destination="example"),
              patch.object(land_queue, "_run_record", side_effect=AssertionError)):
            land_runs.note_push()
            self.assertEqual(self.run_line("take-bypass"),
                             (0, "", "Bypass of show two waits for the push of Merge first of show one.\n"))
        self.assertEqual([row["label"] for row in land_queue.pending_urgents()], ["show one"])

    def test_a_bypass_goes_before_a_merge_first_claim_that_does_not_run(self) -> None:
        _ = self._first_claim()
        self._add_approved("show two", "b" * 40, urgent=True)
        status, output, errors = self.run_line("take-bypass")
        self.assertEqual(status, 0, errors)
        self.assertIn("b" * 40, output)
        self._assert_first_keeps_its_order(output)

    def test_a_red_fix_without_an_order_waits_for_merge_first_and_says_why(self) -> None:
        claim_id = self._first_claim()
        red = self._blocker("Main fails")
        self._add_approved("show fix", "b" * 40, item=red.id)
        with (land_runs.landing(["a" * 40], claim_id=claim_id, destination="example"),
              patch.object(land_queue, "_run_record", side_effect=AssertionError)):
            status, output, errors = self.run_line("take-bypass")
        self.assertEqual((status, output), (0, ""))
        self.assertIn("waits for the end of Merge first of show one. It has no order, so it stops no run.", errors)
        self.assertIn("b" * 40, self.run_line("take-bypass")[1])

    def test_a_merge_first_run_stops_before_its_push_for_a_bypass(self) -> None:
        claim_id = self._first_claim()
        with land_runs.landing(["a" * 40], claim_id=claim_id, destination="example"):
            self._add_approved("show two", "b" * 40, urgent=True)
            out = io.StringIO()
            with contextlib.redirect_stdout(out), self.assertRaises(merge_checkpoint.BatchStopped):
                land_queue.start_push()
            self.assertEqual(out.getvalue(), "Merge first of show one stops for Bypass of show two.\n")
            self.assertFalse(land_runs.running_land_records()[0].get("pushing"))
            land_queue.withdraw("show two")
            land_queue.start_push()
            self.assertTrue(land_runs.running_land_records()[0].get("pushing"))

    def test_a_land_counts_as_pushing_when_its_record_cannot_show_that_it_waits(self) -> None:
        self._private_list()
        self._add_approved("unit l1", "a" * 40)
        group = self._claim()
        plain: land_runs.LandRecord = {"pid": os.getpid(), "start": "1", "commits": ["a" * 40]}
        claimed: land_runs.LandRecord = {**plain, "claim_id": "c-1"}
        grouped: land_runs.LandRecord = {**plain, "group_id": group.group_id}
        pushing: land_runs.LandRecord = {**claimed, "pushing": True}
        self.assertTrue(land_queue.land_pushes(plain), "A land with no group and no claim records no push")
        self.assertFalse(land_queue.land_pushes(claimed))
        self.assertTrue(land_queue.land_pushes(pushing))
        self.assertFalse(land_queue.land_pushes(grouped))
        _ = group.begin(merge_group_record.Step.PUSHING, tip="1" * 40)
        self.assertTrue(land_queue.land_pushes(grouped))
        _ = (land_queue.line_path().parent / "groups" / f"{group.group_id}.json").write_text("{")
        self.assertTrue(land_queue.land_pushes(grouped), "An unreadable group can be on its way to main")

    def test_a_kill_can_stop_a_group_land_only_through_its_own_run_record(self) -> None:
        self._private_list()
        self._add_approved("unit l1", "a" * 40)
        group = self._claim()
        own, other = self.root / "run.json", self.root / "other.json"
        with land_runs.landing(["a" * 40], group_id=group.group_id, destination="example"):
            land, = land_runs.running_land_records()
            write_text_atomic(own, json.dumps({"status": "running", "command_group": land["pid"],
                                               "command_started": land["start"]}))
            write_text_atomic(other, json.dumps({"status": "running", "command_group": land["pid"],
                                                 "command_started": "another start"}))
            self.assertTrue(land_queue.land_can_stop(land, own))
            self.assertFalse(land_queue.land_can_stop(land, other))
            _ = group.begin(merge_group_record.Step.PUSHING, tip="1" * 40)
            self.assertFalse(land_queue.land_can_stop(land, own))

    def test_a_killed_group_stays_stopped_until_resume_group(self) -> None:
        self._private_list()
        self._add_approved("unit l1", "a" * 40)
        group = self._claim()
        land_queue.request_rerun(group.group_id)
        land_queue.hold_killed(group.group_id)

        self.assertEqual(land_queue.interruption(group.group_id), "Killed from the Builds page")
        self.assertEqual(self.run_line("recover-group"), (0, "", ""))
        self.assertEqual(self.run_line("claim-group"), (0, "", ""))
        for start in (land_queue.run_claim, land_queue.reconcile_group):
            with self.assertRaisesRegex(production_doc.Refusal, f"Request resume-group {group.group_id} before"):
                _ = start(group.group_id)
        self.assertEqual(self._rows()["unit l1"].get("claimed_by"), group.group_id, "The rows stay in the killed group")
        self.assertIn(f"(Killed from the Builds page, claimed by group {group.group_id})", land_queue.listing())
        self._add_approved("other l1", "b" * 40)
        other = self._claim()
        self.assertEqual([member.row.unit for member in other.members], ["other"])
        _ = other.close()

        self.merge_units["example"] = RUNNER
        self.wakes.clear()
        self.assertEqual(self.run_line("resume-group", group.group_id), (0, "", ""))
        self.assertEqual([member for member, _ in self.wakes], [RUNNER.id])
        self.assertEqual(self.run_line("recover-group"), (0, f"{group.group_id}\n", ""))
        self.assertEqual(self.run_line("resume-group", group.group_id)[0], 1)

    def test_a_killed_urgent_claim_holds_no_other_change_and_runs_only_after_resume_group(self) -> None:
        claim_id = self._first_claim()
        land_queue.hold_killed(claim_id)

        self.assertEqual(self.run_line("take-merge-first"), (0, "", ""))
        words = shlex.split(self._claim_words(claim_id))
        with self.assertRaisesRegex(production_doc.Refusal, "Killed from the Builds page"), land_queue.run_urgent_claim(claim_id, words):
            self.fail("A killed claim must not run")
        with self.assertRaisesRegex(production_doc.Refusal, "Killed from the Builds page"):
            land_queue.withdraw("show one")
        self.assertIn(f"(Killed from the Builds page, claim {claim_id})", land_queue.listing())
        self._add_approved("show two", "b" * 40)
        group = self._claim()
        self.assertEqual([member.row.phase for member in group.members], ["two"])
        self.assertTrue(land_queue.killed(claim_id), "A line pass keeps the hold")
        _ = group.close()

        self.assertEqual(self.run_line("resume-group", claim_id), (0, "", ""))
        self.assertIn("a" * 40, self.run_line("take-merge-first")[1])

    def _claim_words(self, claim_id: str) -> str:
        claim = land_queue._active_urgents()[claim_id]  # pyright: ignore[reportPrivateUsage]
        return shlex.join(land_queue._urgent_words(claim))  # pyright: ignore[reportPrivateUsage]

    def test_a_line_pass_removes_the_hold_of_a_killed_group_that_ended(self) -> None:
        self._private_list()
        self._add_approved("unit l1", "a" * 40)
        group = self._claim()
        land_queue.hold_killed(group.group_id)
        _ = group.close()
        self.assertEqual(self.run_line("recover-group")[0], 0)
        self.assertFalse(land_queue.killed(group.group_id))

    def test_replace_keeps_merge_first_and_ends_a_bypass_for_another_commit(self) -> None:
        self._private_list()
        for kind, commit, keeps in (("merge-first", "b" * 40, True), ("bypass", "b" * 40, False), ("bypass", "a" * 40, True)):
            with self.subTest(kind=kind, commit=commit):
                self._add_approved("show one", "a" * 40)
                self._order("show one", kind)
                status, output, errors = self.run_line("add", *self._row_args("show one", commit), "--replace")
                self.assertEqual((status, output), (0, ""))
                self.assertEqual(errors, "" if keeps else "The bypass order of show one was for the replaced commit, "
                                 + "so it ended. nate must say it again for the new commit.\n")
                proof = self._rows()["show one"].get("order")
                self.assertEqual(proof["kind"] if proof else "", kind if keeps else "")
                if keeps:
                    self.assertIn(commit, self.run_line(f"take-{kind}")[1])
                land_queue.withdraw("show one")

    def test_the_owner_changes_a_claim_only_while_it_does_not_run(self) -> None:
        claim_id = self._first_claim()
        replacement = ("add", *self._row_args("show one", "b" * 40), "--replace")
        with land_runs.landing(["a" * 40], claim_id=claim_id, destination="example"):
            for command in (("withdraw", "show one"), replacement):
                status, _output, errors = self.run_line(*command)
                self.assertNotEqual(status, 0)
                self.assertIn("Merge first of show one runs now.", errors)
        self.assertEqual(self.run_line(*replacement), (0, "", ""))
        self.assertIn("b" * 40, self.run_line("take-merge-first")[1])
        land_queue.withdraw("show one")
        self.assertEqual((self._rows(), land_queue.pending_urgents()), ({}, []))

    def test_order_blocks_publication_and_recovery_until_removed(self) -> None:
        self._private_list()
        self._add_approved("show one", "a" * 40)
        group = self._claim()
        self._add_approved("show two", "b" * 40)
        self._order("show two", "merge-first")
        for action in ("claim-group", "recover-group"):
            self.assertEqual(self.run_line(action), (0, "take-merge-first\n", ""))
        self.assertEqual(self.run_line("run-group", group.group_id), (1, "take-merge-first\n", ""))
        with self.assertRaises(merge_checkpoint.BatchStopped), land_queue.publication_without_returns(group, group.pending_rows):
            self.fail("An open order permitted publication.")
        for value in (" do this now ", "merge", STARTED, "session-1"):
            self.assertIn(value, land_queue.listing())
        words = shlex.split(land_queue.take_urgent(land_queue.OrderKind.FIRST))
        for value in (" do this now ", "merge", STARTED, "session-1"):
            self.assertIn(value, land_queue.listing())
        for action in ("claim-group", "recover-group"):
            self.assertEqual(self.run_line(action), (0, "take-merge-first\n", ""))
        with land_queue.run_urgent_claim(words[3], words) as claim:
            claim.finish(refused=True)
        self.assertEqual(self.run_line("recover-group"), (0, group.group_id + "\n", ""))

    def test_explicit_orders_keep_their_kind_on_a_main_fix(self) -> None:
        self._private_list()
        red = self._blocker("Main fails")
        for index, kind in enumerate(land_queue.OrderKind, 1):
            label = f"show {index}"
            self._add_approved(label, str(index) * 40, item=red.id)
            self._order(label, kind)
            words = shlex.split(land_queue.take_urgent(kind))
            self.assertEqual("--tests-after-merge" in words, kind == land_queue.OrderKind.BYPASS)
            with land_queue.run_urgent_claim(words[3], words) as claim:
                self.assertEqual(claim.kind.value, kind.value)
                claim.finish()

    def test_empty_start_refuses_add_and_order(self) -> None:
        self._private_list()
        label = "show a"
        invocation = self._invocation(label, "a" * 40, "L1").replace(STARTED, "''")
        with self.assertRaisesRegex(land_queue.Refusal, "started"):
            land_queue.add(label, invocation=invocation, destination="example", branch="production", policy="full")
        self._add_approved(label, "a" * 40)
        with land_queue.edited() as items:
            items[0]["invocation"] = invocation
        with patch.object(staff, "caller_identity", return_value="fixture"):
            for kind in land_queue.OrderKind:
                with self.assertRaises(land_queue.Refusal):
                    land_queue.order(label, kind, "now", "tab", STARTED)
        self.assertFalse(land_queue.pending_urgents())

    def test_closing_checkpoint_refuses_an_order(self) -> None:
        self._private_list()
        for index, option in enumerate(("--shrink", "--as-built"), 1):
            label = f"show {index}"
            land_queue.add(label, invocation=self._invocation(label, str(index) * 40, "L1") + " " + option,
                           destination="example", branch="production", policy="full")
            with patch.object(staff, "caller_identity", return_value="caller"):
                for kind in land_queue.OrderKind:
                    with self.assertRaisesRegex(land_queue.Refusal, "code checkpoint"):
                        land_queue.order(label, kind, "now", "tab", STARTED)
            self.assertNotIn("order", self._rows()[label])

    def test_a_move_and_an_order_require_the_exact_words_tab_and_time(self) -> None:
        self._private_list()
        self._add_approved("show one", "a" * 40)
        before = land_queue.line_path().read_bytes()
        with patch.object(staff, "caller_identity", return_value="caller"):
            for command, field, value in product(("merge-first", "move"), ("words", "tab", "at"), (" ", None)):
                with self.subTest(command=command, field=field, value=value):
                    options = [word for key in ("words", "tab", "at") if key != field or value is not None
                               for word in ("--" + key, (value or "") if key == field else "text")]
                    with contextlib.redirect_stderr(io.StringIO()):
                        if value is None:
                            with self.assertRaises(SystemExit):
                                _ = self.run_line(command, "show one", *options)
                        else:
                            self.assertEqual(self.run_line(command, "show one", *options)[0], 1)
                    self.assertEqual(land_queue.line_path().read_bytes(), before)
        self._order("show one", "merge-first")
        self.assertEqual(self._rows()["show one"].get("order"), {
            "kind": "merge-first", "words": " do this now ", "tab": "merge", "at": STARTED, "session": "session-1"})
        self.assertIn("Merge first next", land_queue.listing())

    def test_a_move_puts_a_row_at_the_named_place_and_saves_the_words(self) -> None:
        self._private_list()
        for label, commit in (("show one", "a"), ("show two", "b"), ("show three", "c")):
            self._add_approved(label, commit * 40)
        # A kept place has no number.
        with land_queue.edited() as rows:
            rows.insert(1, {**rows[0], "label": "show kept", "commits": [], "invocation": "", "kept_for": "alpha",
                            "request_id": "kept", "returns": 1})
        self._move("show three", 2)
        self.assertEqual(list(self._rows()), ["show one", "show kept", "show three", "show two"])
        proof = {"words": "move it", "tab": "merge", "at": STARTED, "session": "session-1"}
        self.assertEqual(self._rows()["show three"].get("moved"), {**proof, "from_place": 3, "to_place": 2})
        self.assertIn(f'2. show three: ccccccccc (moved to place 2 from place 3: "move it", merge, {STARTED})',
                      land_queue.listing())
        self._move("show one", 9)
        self.assertEqual(list(self._rows()), ["show kept", "show three", "show two", "show one"])
        self.assertEqual(self._rows()["show one"].get("moved"), {**proof, "from_place": 1, "to_place": 3})
        before = land_queue.line_path().read_bytes()
        with patch.object(staff, "caller_identity", return_value="session-1"):
            for label, place in (("show one", "0"), ("show kept", "1")):
                self.assertEqual(self.run_line("move", label, "--place", place, "--words", "move it",
                                               "--tab", "merge", "--at", STARTED)[0], 1)
        self.assertEqual(land_queue.line_path().read_bytes(), before)
        self.assertEqual(self.run_line("add", *self._row_args("show three", "d" * 40), "--replace"), (0, "", ""))
        self.assertEqual(list(self._rows()), ["show kept", "show three", "show two", "show one"])
        self.assertEqual(self._rows()["show three"].get("moved"), {**proof, "from_place": 3, "to_place": 2})

    def test_only_a_bypass_passes_an_open_hold(self) -> None:
        self._private_list()
        _ = the_list.add(OTHER.id, "A change", owner=RUNNER.id, source="test", changes={})
        blocker = self._blocker("Main fails")
        self._add_approved("show one", "a" * 40)
        land_queue.hold_rows(["show one"], [ListDestination(OTHER.id, blocker.number)])
        self._order("show one", "merge-first")
        self.assertEqual(land_queue.take_urgent(land_queue.OrderKind.FIRST), "")
        self._order("show one")
        self.assertIn("Bypass next", land_queue.listing())
        self.assertIn("--tests-after-merge", shlex.split(land_queue.take_urgent()))

    def test_order_stops_only_the_group_run_and_keeps_the_other_rows(self) -> None:
        from scripts.agents import detached_runs
        from scripts.build_queue import scope_activity

        self._private_list()
        for phase in ("a", "b", "c"):
            self._add_approved(f"show {phase}", phase * 40)
        base = "1" * 40
        group = self._claim().begin(merge_group_record.Step.GATING, main_commit=base, base_commit=base)
        self._order("show b", "merge-first")
        self.wakes.clear()
        path = self.root / "run.json"
        calls: list[Path] = []
        with contextlib.ExitStack() as stack:
            stack.enter_context(land_runs.landing(["a" * 40], group_id=group.group_id, destination="example"))
            land, = land_runs.running_land_records()
            write_text_atomic(path, json.dumps({"status": "running", "command_group": land["pid"],
                                                 "command_started": land["start"]}))

            def stop(record: Path, reason: str, *, check: Callable[[], bool]) -> bool:
                calls.append(record)
                self.assertTrue(check())
                self.assertIn("Merge first", reason)
                self.assertEqual(land_queue.interruption(group.group_id), reason)
                self.assertEqual(merge_checkpoint.finish_stopped_batch((), group_id=group.group_id), 1)
                stack.close()
                return True

            requests = tuple(Mock(unit=Mock(), phase=m.row.phase, commit=m.row.commit) for m in group.members)
            batch = Mock(requests={m.row: request for m, request in zip(group.members, requests, strict=True)})
            with (patch.object(merge_checkpoint, "batch_requests", return_value=requests),
                  patch.object(merge_checkpoint, "open_gate_checkout"),
                  patch.object(merge_checkpoint, "_group_batch", return_value=batch),
                  patch.object(merge_checkpoint, "_with_member_items", return_value=batch),
                  patch.object(merge_checkpoint, "_group_scope", return_value=frozenset({"a", "c"})),
                  patch.object(merge_checkpoint, "_group_land_receipt") as receipt,
                  patch.object(scope_activity, "environment_values", return_value={"UNIT_DETACHED_RECORD": str(path)}),
                  patch.object(detached_runs, "stop_command", side_effect=stop)):
                status, output, errors = self.run_line("take-merge-first")
                self.assertEqual(status, 0, errors)
                self.assertIn("send ", errors)
                command = shlex.split(output)
                parser = merge_checkpoint.checkpoint_parser(saved_item=True)
                merge_checkpoint.require_unit_arguments(parser, parser.parse_args(command))
        receipt.assert_called_once()
        self.assertIn("Merge first of show b", str(receipt.call_args))
        self.assertEqual(calls, [path])
        self.assertIn("b" * 40, command)
        self.assertNotIn("--tests-after-merge", command)
        self.assertEqual([owner for owner, _ in self.wakes], [RUNNER.id])
        self.assertEqual(set(self._rows()), {"show a", "show c"})
        self.assertEqual([row["label"] for row in land_queue.pending_urgents()], ["show b"])
        with land_queue.run_urgent_claim(command[3], command) as execution:
            execution.finish()
        recovery = land_queue.recover_group()
        assert recovery is not None
        resumed = merge_group_record.load(recovery.group_id)
        self.assertEqual(resumed.scope, frozenset({"a", "c"}))
        self.assertEqual(resumed.group_id, group.group_id)
        self.assertEqual(resumed.run_count, group.run_count)
        self.assertEqual(resumed.counts.sent_back, 1)
        main = "d" * 40
        resumed = resumed.restart_gate(replace(resumed.pinned, main_commit=main, start_tip=main),
                                       {m.row: (m.line, m.item) for m in resumed.members},
                                       resumed.scope, upstream_commit=main)
        self.assertEqual(resumed.base_commit, main)
        self.assertEqual({row.commit for row in resumed.pending_rows}, {"a" * 40, "c" * 40})

    def test_order_does_not_stop_a_group_on_another_branch(self) -> None:
        self._private_list()
        self._add_approved("show a", "a" * 40, branch="another")
        group = self._claim()
        self._add_approved("show b", "b" * 40, urgent=True)
        with (land_runs.landing(["a" * 40], group_id=group.group_id, destination="example"),
              patch.object(land_queue, "_run_record", side_effect=AssertionError)):
            self.assertIn("b" * 40, land_queue.take_urgent())
            self.assertFalse(land_queue.interruption(group.group_id))

    def test_an_order_waits_for_a_push_without_stopping_it(self) -> None:
        self._private_list()
        self._add_approved("show a", "a" * 40)
        group = self._claim().begin(merge_group_record.Step.PUSHING, tip="d" * 40)
        with patch.object(staff, "caller_identity", return_value="caller"), self.assertRaisesRegex(land_queue.Refusal, "pushes"):
            land_queue.order("show a", land_queue.OrderKind.FIRST, "now", "tab", STARTED)
        self._add_approved("show b", "b" * 40, urgent=True)
        with land_runs.landing(["a" * 40], group_id=group.group_id, destination="example"):
            status, command, detail = self.run_line("take-bypass")
        self.assertEqual((status, command), (0, ""))
        self.assertIn("waits for the push", detail)
        self.assertFalse(land_queue.interruption(group.group_id))

    def test_old_waiting_row_loses_priority_but_an_active_claim_keeps_it(self) -> None:
        self._private_list()
        self._add_approved("show a", "a" * 40)
        row = self._rows()["show a"]
        saved = {**row, "bump": True, "invocation": row.get("invocation", "") + " --bump"}
        write_text_atomic(land_queue.line_path(), json.dumps([saved]))
        self.assertEqual(land_queue.take_urgent(), "")
        self.assertEqual(self._rows()["show a"], row)
        write_text_atomic(self.root / "bump-claim.json", json.dumps({"f" * 64: {
            "row": saved, "claim_id": "f" * 64, "index": 0, "merged": False}}))
        self.assertEqual(self.run_line("add", "legacy a", "--commit", "a" * 40), (0, "", ""))
        self.assertIn("urgent claim", self.run_line("approve", "--label", "legacy a", "--commit", "a" * 40, "--by", OTHER.id)[2])
        words = shlex.split(land_queue.take_urgent())
        self.assertEqual(words.count("--tests-after-merge"), 1)
        with land_queue.run_urgent_claim(words[3], words) as execution:
            execution.finish()
        self.assertEqual(land_queue.pending_urgents(), [])

    def test_approved_urgent_behind_a_compatible_row_runs_alone(self) -> None:
        self._private_list()
        self._add_approved("ordinary l1", "a" * 40)
        self._add_approved("later l1", "c" * 40)
        group = self._claim()
        self._add_approved("urgent l1", "b" * 40, urgent=True)
        self.assertEqual([member.row.unit for member in group.members], ["ordinary", "later"])
        self.assertFalse(self._rows()["urgent l1"].get("claimed_by"))

        words = shlex.split(land_queue.take_urgent())
        self.assertEqual(words[:3], ["--production", "example", "--claim"])
        self.assertRegex(words[3], r"^[0-9a-f]{64}$")
        self.assertEqual(words[4:], shlex.split(self._invocation("urgent l1", "b" * 40, "L1", urgent=True)))
        self.assertNotIn("urgent l1", self._rows())
        self.assertEqual(self._live_groups(), [group])

    def test_take_bypass_adds_the_flag_before_the_positionals_separator(self) -> None:
        self._private_list()
        label, commit = "urgent l1", "b" * 40
        invocation = shlex.join(("--list-item", "L1", "--started", STARTED,
                                 "--review-trial", TRIAL, "--delivers", "Queue fixture change",
                                 "--", "urgent", "l1", commit))
        self.assertEqual(self.run_line("add", label, "--invocation", invocation, "--destination", "example",
                                       "--branch", "production", "--policy", "full"), (0, "", ""))
        self._order(label)
        self._approve(label, commit)

        status, output, error = self.run_line("take-bypass")

        self.assertEqual((status, error), (0, ""))
        parser = merge_checkpoint.checkpoint_parser(saved_item=True)
        args = parser.parse_args(shlex.split(output))
        merge_checkpoint.require_unit_arguments(parser, args)
        parsed = vars(args)
        self.assertEqual([(name, parsed[name]) for name in ("production", "unit", "phase", "hash", "list_item", "tests_after_merge")],
                         [("production", "example"), ("unit", "urgent"), ("phase", "l1"), ("hash", commit),
                          ("list_item", "L1"), ("tests_after_merge", True)])
        self.assertEqual(self._rows(), {})

    def test_take_bypass_recovers_after_the_line_write_before_print(self) -> None:
        self._private_list()
        label, commit = "urgent l1", "b" * 40
        self._add_approved(label, commit, urgent=True)
        with patch.object(land_queue, "print", create=True, side_effect=_ClaimInterrupted), self.assertRaises(_ClaimInterrupted):
            _ = self.run_line("take-bypass")
        self.assertEqual(self._rows(), {})

        status, command, error = self.run_line("take-bypass")

        self.assertEqual((status, error), (0, ""))
        words = shlex.split(command)
        self.assertIn(commit, words)
        self.assertEqual(self.run_line("take-bypass"), (0, command, ""))
        _ = merge_checkpoint.git(self.root, "init", "--quiet")
        production = SimpleNamespace(name="example", checkout=self.root, merge_branch="production")
        request = Mock(production=production, unit=SimpleNamespace(name="urgent"), phase="l1", commit=commit)
        with (patch("sys.argv", ["merge_checkpoint.py", *words]),
              patch.object(merge_checkpoint, "request_from", return_value=request),
              patch.object(merge_checkpoint, "run_single", side_effect=(_ClaimInterrupted(), 0)) as dispatch):
            with self.assertRaises(_ClaimInterrupted):
                _ = merge_checkpoint.main()
            self.assertEqual(self.run_line("take-bypass"), (0, command, ""))
            self.assertEqual(merge_checkpoint.main(), 0)
            with contextlib.redirect_stdout(io.StringIO()):
                self.assertEqual(merge_checkpoint.main(), 1)
            self.assertEqual(dispatch.call_count, 2)
        self.assertEqual(self.run_line("take-bypass"), (0, "", ""))

    def test_refused_urgent_returns_its_row_and_releases_the_slot(self) -> None:
        self._private_list()
        label, commit = "first l1", "a" * 40
        land_queue.add(label, invocation=self._invocation(label, commit, "L1"),
                       destination="example", branch="production", policy="full")
        self._order(label)
        self._approve(label, commit)
        self._add_approved("second l1", "b" * 40, urgent=True)
        command = shlex.split(land_queue.take_urgent())

        def stop_before_line_write(path: Path, words: str) -> None:
            if path == land_queue.line_path():
                raise _ClaimInterrupted()
            write_text_atomic(path, words)

        with (patch("sys.argv", ["merge_checkpoint.py", *command]), contextlib.redirect_stdout(io.StringIO()),
              patch.object(merge_checkpoint, "request_from", side_effect=production_doc.Refusal("the change is refused")),
              patch.object(land_queue, "write_text_atomic", side_effect=stop_before_line_write)):
            with self.assertRaises(_ClaimInterrupted):
                _ = merge_checkpoint.main()

        self.assertIn("b" * 40, shlex.split(land_queue.take_urgent()))
        returned = self._rows()[label]
        self.assertEqual(returned["commits"], [commit])
        self.assertIsNone(returned.get("approval"))
        self.assertFalse(returned.get("order"))
        land_queue.withdraw(label)
        self.assertNotIn(label, self._rows())

    def test_live_urgent_blocks_migration_approval_and_group_claim(self) -> None:
        self._private_list()
        label, commit = "unit l1", "a" * 40
        self._add_approved_legacy("legacy l1", commit)
        self._add_approved(label, commit, urgent=True)
        command = land_queue.take_urgent()
        migration = ("migrate", "--label", "legacy l1", "--destination", "example", "--branch", "production",
                     "--policy", "full", "--invocation", self._invocation(label, commit, "L1"))
        approval = ("approve", "--label", "legacy l1", "--commit", commit, "--by", OTHER.id)

        self.assertIn("urgent claim", self.run_line(*migration)[2])
        self.assertIn("urgent claim", self.run_line(*approval)[2])
        # A row left by an older writer must obey the same ownership rule.
        with land_queue.edited() as rows:
            rows[0].update(invocation=self._invocation(label, commit, "L1"), destination="example",
                           branch="production", policy="full")
        self.assertIn("urgent claim", self.run_line(*approval)[2])
        self.assertIsNone(land_queue.claim_group())
        self.assertEqual(land_queue.take_urgent(), command)

    def test_a_second_urgent_worker_cannot_refuse_the_running_claim(self) -> None:
        self._private_list()
        label, commit = "unit l1", "a" * 40
        self._add_approved(label, commit, urgent=True)
        command = shlex.split(land_queue.take_urgent())
        _ = merge_checkpoint.git(self.root, "init", "--quiet")
        production = SimpleNamespace(name="example", checkout=self.root, merge_branch="production")
        request = Mock(production=production, unit=SimpleNamespace(name="unit"), phase="l1", commit=commit)
        entered = False

        def start_second_worker(_args: object, *, claim: land_queue.UrgentExecution) -> merge_checkpoint.MergeRequest:
            nonlocal entered
            assert claim.row is not None
            self.assertEqual(claim.row["label"], label)
            if entered:
                raise production_doc.Refusal("The second worker refuses the input")
            entered = True
            self.assertEqual(merge_checkpoint.main(), 1)
            return cast(merge_checkpoint.MergeRequest, request)

        with (patch("sys.argv", ["merge_checkpoint.py", *command]), contextlib.redirect_stdout(io.StringIO()),
              patch.object(merge_checkpoint, "request_from", side_effect=start_second_worker),
              patch.object(merge_checkpoint, "run_single", return_value=0) as dispatch):
            self.assertEqual(merge_checkpoint.main(), 0)
        self.assertEqual(dispatch.call_count, 1)
        self.assertEqual(self._rows(), {})

    def test_urgent_recovery_keeps_the_hold_on_an_already_restored_request(self) -> None:
        self._private_list()
        label, commit = "unit l1", "a" * 40
        land_queue.add(label, invocation=self._invocation(label, commit, "L1"),
                       destination="example", branch="production", policy="full")
        self._order(label)
        self._approve(label, commit)
        original = self._rows()[label]
        command = shlex.split(land_queue.take_urgent())

        def stop_before_release(path: Path, words: str) -> None:
            if path.name == "bump-claim.json" and words.strip() == "{}":
                raise _ClaimInterrupted()
            write_text_atomic(path, words)

        with (patch("sys.argv", ["merge_checkpoint.py", *command]), contextlib.redirect_stdout(io.StringIO()),
              patch.object(merge_checkpoint, "request_from", side_effect=production_doc.Refusal("the change is refused")),
              patch.object(land_queue, "write_text_atomic", side_effect=stop_before_release),
              self.assertRaises(_ClaimInterrupted)):
            _ = merge_checkpoint.main()
        blocker = self._blocker("The request waits")
        land_queue.hold_rows([label], [ListDestination(OTHER.id, blocker.number)])

        self.assertEqual(land_queue.take_urgent(), "")
        rows = land_queue.read_items()
        assert not isinstance(rows, land_queue.NoLine)
        restored, = rows
        self.assertEqual(restored.get("held_on"), [f"{OTHER.id}/{blocker.id}"])
        self.assertTrue(original.get("request_id"))
        self.assertEqual(restored.get("request_id"), original.get("request_id"))

    def test_absent_urgent_hash_returns_its_request_and_releases_the_slot(self) -> None:
        self._private_list()
        label, commit = "unit l1", "a" * 40
        self._add_approved(label, commit, urgent=True)
        self._add_approved("later l1", "b" * 40, urgent=True)
        command = shlex.split(land_queue.take_urgent())
        _ = merge_checkpoint.git(self.root, "init", "--quiet")
        production = SimpleNamespace(name="example", checkout=self.root, merge_branch="production")
        unit = SimpleNamespace(name="unit", worktree=self.root)
        request = Mock(production=production, unit=unit, phase="l1", commit=commit,
                       staff_parent=merge_checkpoint.StaffParentIsDestination())
        out = io.StringIO()
        with (patch("sys.argv", ["merge_checkpoint.py", *command]), contextlib.redirect_stdout(out),
              patch.object(merge_checkpoint, "request_from", return_value=request),
              patch.object(merge_checkpoint, "fetch_gate_base", return_value="1" * 40),
              patch.object(merge_checkpoint, "record_land")):
            self.assertEqual(merge_checkpoint.main(), 1)
        self.assertIn(f"commit {commit} is absent", out.getvalue())
        later = land_queue.take_urgent()
        self.assertIn("b" * 40, shlex.split(later))
        with patch("sys.argv", ["merge_checkpoint.py", *command]), contextlib.redirect_stdout(out):
            self.assertEqual(merge_checkpoint.main(), 1)
        self.assertEqual(land_queue.take_urgent(), later)
        self.assertIsNone(self._rows()[label].get("approval"))

    def test_approval_refuses_a_different_commit(self) -> None:
        self._private_list()
        label, commit = "unit l1", "a" * 40
        self.assertEqual(self.run_line("add", *self._row_args(label, commit)), (0, "", ""))
        status, output, error = self.run_line("approve", "--label", label, "--commit", "b" * 40, "--by", OTHER.id)
        self.assertEqual((status, output), (1, ""))
        self.assertIn("commit", error)
        self.assertFalse(self._rows()[label].get("approval"))
        self.assertEqual(self._claim().members[0].row.commit, commit)

    def test_add_records_the_producers_approval_for_its_commit(self) -> None:
        self._private_list()
        label, commit = "unit l1", "a" * 40

        self.assertEqual(self.run_line("add", label, "--invocation", self._invocation(label, commit, "L1"),
                                       "--destination", "example", "--branch", "production", "--policy", "full",
                                       "--approved-by", OTHER.id), (0, "", ""))

        approval = self._rows()[label].get("approval")
        assert approval is not None
        self.assertEqual((approval["by"], approval["commit"]), (OTHER.id, commit))
        (member,) = self._claim().members
        self.assertEqual((member.approved_by, member.approved_commit), (OTHER.id, commit))

    def test_add_refuses_approval_without_one_commit_and_a_producer(self) -> None:
        first, second = "a" * 40, "b" * 40
        batch = self.batch("legacy", f"builds first {first}", f"builds second {second}")
        for options in (("--batch", batch, "--approved-by", OTHER.id), ("--commit", first, "--approved-by", " ")):
            with self.subTest(options=options):
                status, output, error = self.run_line("add", "builds legacy", *options)
                self.assertEqual((status, output), (1, ""))
                self.assertTrue(error.startswith("land_queue: "))
        self.assertIsInstance(land_queue.read_items(), land_queue.NoLine)

    def test_a_row_with_no_producer_go_is_claimed_and_tested(self) -> None:
        # nate, Dec 11 (List 2467): no row waits for a producer go before its claim and test run.
        self._private_list()
        top = the_list.add(OTHER.id, "The top item", owner=RUNNER.id, source="test", changes={"producer": OTHER.id})
        _ = staff.set_producer_top_item(OTHER.id, staff.TopItem(top.number))
        self.assertEqual(self.run_line("add", *self._row_args("unit l1", "a" * 40, item=top.id)), (0, "", ""))
        self.assertEqual(self.run_line("list"), (0, "1. unit l1: aaaaaaaaa\n", ""))

        group = self._claim()

        self.assertEqual([(member.row.commit, member.approved_by) for member in group.members], [("a" * 40, "")])

    def test_list_shows_no_wait_after_other_holds_close(self) -> None:
        self._private_list()
        label, commit = "unit l1", "a" * 40
        item = the_list.add(OTHER.id, "A queued change", owner=RUNNER.id, source="test", changes={"producer": OTHER.id})
        self.assertEqual(self.run_line("add", *self._row_args(label, commit, item=item.id)), (0, "", ""))
        self.assertEqual(self.run_line("add", "builds legacy", "--commit", "b" * 40), (0, "", ""))
        blocker = self._blocker("A separate test fails on main")
        land_queue.hold_rows([label], [ListDestination(OTHER.id, blocker.number)])
        legacy = "2. builds legacy: bbbbbbbbb (old row: no invocation, run migrate)\n"
        self.assertEqual(self.run_line("list"),
                         (0, f"1. unit l1: aaaaaaaaa (held on {OTHER.id}/{blocker.id})\n" + legacy, ""))

        _ = the_list.close(OTHER.id, blocker.id, "The test passes.", source="test")

        self.assertEqual(self.run_line("list"), (0, "1. unit l1: aaaaaaaaa\n" + legacy, ""))

    def test_replacing_a_free_row_clears_its_approval(self) -> None:
        self._private_list()
        label, original, changed = "unit l1", "a" * 40, "b" * 40
        self._add_approved(label, original)

        self.assertEqual(self.run_line("add", *self._row_args(label, changed, item="L2"), "--replace"), (0, "", ""))

        row = self._rows()[label]
        self.assertEqual(row["commits"], [changed])
        self.assertEqual(row.get("item"), "L2")
        self.assertEqual(row.get("invocation"), self._invocation(label, changed, "L2"))
        self.assertIsNone(row.get("approval"))
        (member,) = self._claim().members
        self.assertEqual((member.row.commit, member.item), (changed, "L2"))

    def test_replacing_a_rebased_descendant_clears_its_ancestor_hold(self) -> None:
        self._private_list()
        label, original, rebased = "descendant l1", "a" * 40, "b" * 40
        item = the_list.add(OTHER.id, "A queued change", owner=RUNNER.id, source="test", changes={})
        self._add_approved(label, original, item=item.id)
        blocker = self._blocker("A separate test fails on main")
        land_queue.hold_rows([label], [ListDestination(OTHER.id, blocker.number)])
        with land_queue.edited() as rows:
            (row,) = rows
            row["held_on"] = [*row.get("held_on", ()), f"ancestor:{'c' * 40}"]
        self.assertIsNone(land_queue.claim_group())

        self.assertEqual(self.run_line("add", *self._row_args(label, rebased, item=item.id), "--replace"), (0, "", ""))
        self._approve(label, rebased)

        self.assertEqual(self._rows()[label].get("held_on"), [f"{OTHER.id}/{blocker.id}"])
        self.assertIsNone(land_queue.claim_group())
        _ = the_list.close(OTHER.id, blocker.id, "The test passes.", source="test")
        (member,) = self._claim().members
        self.assertEqual(member.row.commit, rebased)

    def _assert_claimed_refusal(self, group_id: str, *argv: str) -> None:
        status, output, error = self.run_line(*argv)
        self.assertEqual((status, output), (1, ""))
        self.assertIn(group_id, error)

    def test_replace_and_withdraw_refuse_a_claimed_row(self) -> None:
        self._private_list()
        label, commit = "unit l1", "a" * 40
        self._add_approved(label, commit)
        group = self._claim()
        self._assert_claimed_refusal(group.group_id, "add", *self._row_args(label, "b" * 40), "--replace")
        self._assert_claimed_refusal(group.group_id, "withdraw", label)
        row = self._rows()[label]
        self.assertEqual((row["commits"], row.get("claimed_by")), ([commit], group.group_id))

    def test_return_member_marks_a_claimed_row_for_its_group(self) -> None:
        # Group 8 (Dec 12): withdraw takes only a free row, so no route returned one claimed member.
        self._private_list()
        label, commit = "unit l1", "a" * 40
        self._add_approved(label, commit)
        status, _, error = self.run_line("return-member", label)
        self.assertEqual(status, 1)
        self.assertIn("No group claims unit l1. Use withdraw.", error)
        group = self._claim()
        self.assertEqual(land_queue.return_requests(group), frozenset())
        self.assertEqual(self.run_line("return-member", label),
                         (0, f"Group {group.group_id} returns {label} at its next step.\n", ""))
        row = self._rows()[label]
        self.assertEqual((row["commits"], row.get("claimed_by")), ([commit], group.group_id))
        self.assertTrue(row.get("return_requested"))
        self.assertEqual(land_queue.return_requests(group), frozenset(member.row for member in group.members))
        self.assertIn(f"claimed by group {group.group_id}, return requested", land_queue.listing())

    def test_return_member_refuses_a_row_that_its_group_publishes(self) -> None:
        # List 5821 (Dec 21): the command promised a return, but the group published the row.
        self._private_list()
        label = "unit l1"
        self._add_approved(label, "a" * 40)
        group = self._claim().begin(merge_group_record.Step.PUSHING, tip="1" * 40)
        status, _, error = self.run_line("return-member", label)
        self.assertEqual(status, 1)
        self.assertIn(f"Group {group.group_id} publishes {label} now and cannot return it.", error)
        self.assertFalse(self._rows()[label].get("return_requested"))

    def test_withdraw_removes_a_free_row(self) -> None:
        self._private_list()
        self._add_approved("unit l1", "a" * 40)
        self.assertEqual(self.run_line("withdraw", "unit l1"), (0, "", ""))
        self.assertEqual(self._rows(), {})

    def test_queue_removal_records_the_disposition_before_the_line_write(self) -> None:
        self._private_list()
        label, commit = "unit l1", "a" * 40
        for action in ("withdraw", "replace", "migrate"):
            with self.subTest(action=action), patch.dict(os.environ, {"GATE_STATE_DIR": str(self.root / action)}):
                if action == "migrate":
                    self._add_approved_legacy(label, commit)
                else:
                    self._add_approved(label, commit)
                before = self._rows()[label]

                def stop_before_line_write(path: Path, words: str) -> None:
                    if path == land_queue.line_path():
                        receipts = list(path.parent.glob("queue-dispositions/*.json"))
                        self.assertEqual(len(receipts), 1)
                        saved = cast(dict[str, object], json.loads(receipts[0].read_text(encoding="utf-8")))
                        self.assertEqual(saved["action"], action)
                        removed, = cast(list[dict[str, object]], saved["rows"])
                        self.assertEqual(removed["removed"], before)
                        self.assertEqual(removed["request_ids"], [before.get("request_id")])
                        replacement = cast(list[land_queue.LineItem], removed["replacement"])
                        self.assertEqual([row["commits"] for row in replacement],
                                         {"withdraw": [], "replace": [["b" * 40]], "migrate": [[commit]]}[action])
                        self.assertTrue(all(row.get("request_id") for row in replacement))
                        self.assertNotIn(before.get("request_id"), [row.get("request_id") for row in replacement])
                        raise _ClaimInterrupted()
                    write_text_atomic(path, words)

                with (patch.object(land_queue, "write_text_atomic", side_effect=stop_before_line_write),
                      self.assertRaises(_ClaimInterrupted)):
                    if action == "withdraw":
                        land_queue.withdraw(label)
                    elif action == "replace":
                        land_queue.add(label, invocation=self._invocation(label, "b" * 40, "L1"),
                                       destination="example", branch="production", policy="full", replace=True)
                    else:
                        land_queue.migrate(label, invocation=self._invocation(label, commit, "L1"),
                                           destination="example", branch="production", policy="full")
                self.assertEqual(self._rows(), {label: before})

    def test_claim_releases_a_row_whose_record_is_missing(self) -> None:
        self._private_list()
        self._add_approved("unit l1", "a" * 40)
        missing = "g-20000101T000000-aaaaaaaa"
        with land_queue.edited() as rows:
            rows[0]["claimed_by"] = missing

        group = self._claim()

        self.assertNotEqual(group.group_id, missing)
        self.assertEqual(self._rows()["unit l1"].get("claimed_by"), group.group_id)

    def _main_red_group(self, group: merge_group_record.GroupRecord, reference: str
                        ) -> tuple[merge_group_record.GroupRecord, merge_group_record.FailureKey]:
        base, tip = "1" * 40, "2" * 40
        command = merge_bisect.CommandId(".", ("checkpoint-test",))
        name = "production/test_gate.py"
        failures = {command: merge_bisect.Failed(frozenset({name}))}
        initial = merge_bisect.GateResult(tip, tip, (command,), failures)
        group = group.begin(merge_group_record.Step.GATING, main_commit=base, base_commit=base)
        initial_evidence = merge_group_record.Evidence(group.subset_id, base, merge_bisect.Purpose.BISECT, initial)
        group = group.update(plan=group.start_plan(initial), evidence=(initial_evidence,))
        for _ in range(2):
            plan = group.plan
            assert plan is not None
            run = merge_bisect.next_action(plan)
            assert isinstance(run, merge_bisect.Run)
            self.assertIs(run.purpose, merge_bisect.Purpose.MAIN)
            group = group.begin(merge_group_record.Step.GATING)
            result = merge_bisect.GateResult(base, base, (command,), failures)
            evidence = merge_group_record.Evidence(group.subset_id, base, run.purpose, result)
            group = group.update(plan=merge_bisect.observe(plan, run, result), evidence=(*group.evidence, evidence))
        assert group.plan is not None
        self.assertIs(group.plan.hold, merge_bisect.Hold.MAIN_RED)
        initial_key = merge_group_record.FailureKey(initial_evidence.subset_id, tip, command, name)
        receipts = tuple(merge_group_record.FailureItem(
            merge_group_record.FailureKey(gate.subset_id, gate.tree, command, name), reference
        ) for gate in group.evidence[1:])
        hold = merge_group_record.Hold(merge_group_record.HoldReason.MAIN_RED, (reference,),
                                       merge_group_record.Release.ITEMS_CLOSED)
        group = group.update(hold=hold, failure_items=receipts)
        self.assertEqual(group.missing_final_failure_items, {initial_key})
        return group, initial_key

    def test_group_release_removes_finished_rows_and_frees_held_rows(self) -> None:
        self._private_list()
        labels = ("merged l1", "returned l1", "held l1")
        for label, letter in zip(labels, "abc", strict=True):
            self._add_approved(label, letter * 40)
        group = self._claim()
        merged, returned, held = group.members
        blocker = self._blocker("The List holds this row")
        reference = f"{OTHER.id}/{blocker.id}"
        group, initial_key = self._main_red_group(group, reference)
        group = group.update(failure_items=(*group.failure_items, merge_group_record.FailureItem(initial_key, reference)))
        group = group.set_outcome(merged.row, merge_bisect.Outcome.MERGED)
        group = group.set_outcome(returned.row, merge_bisect.Outcome.SENT_BACK)

        land_queue.release_group(group.group_id)

        rows = self._rows()
        self.assertEqual(list(rows), [labels[2]])
        row = rows[labels[2]]
        self.assertFalse(row.get("claimed_by"))
        self.assertEqual(row["commits"], [held.row.commit])
        self.assertEqual(row.get("held_on"), [reference])
        self.assertIs(merge_group_record.load(group.group_id).step, merge_group_record.Step.DONE)
        self.assertIsNone(land_queue.claim_group())

    def test_main_red_hold_with_missing_final_receipt_allows_the_fix_to_run(self) -> None:
        self._private_list()
        item = the_list.add(OTHER.id, "A queued change", owner=RUNNER.id, source="test", changes={})
        self._add_approved("held l1", "a" * 40, item=item.id)
        group = self._claim()
        blocker = self._blocker("A test fails on main")
        reference = f"{OTHER.id}/{blocker.id}"
        group, initial_key = self._main_red_group(group, reference)
        land_queue.hold_rows(["held l1"], [ListDestination(OTHER.id, blocker.number)])
        self._add_approved("fix l2", "b" * 40, item=blocker.id)

        destination = ListDestination(OTHER.id, blocker.number)
        with patch.object(merge_checkpoint, "file_blocking",
                          return_value=land_queue.FiledBlockingItem(destination)) as file:
            self.assertEqual(self.run_line("recover-group"), (0, "", ""))
        log = self.root / "groups" / "logs" / group.group_id / "s1.log"
        file.assert_called_once_with(initial_key.name, log, group.group_id, BlockingCause.INTERMITTENT,
                                     tested_tip=group.evidence[0].commit)
        self.assertIsNone(land_queue.claim_group())
        self.assertIn("b" * 40, shlex.split(land_queue.take_urgent()))
        self.assertEqual(self._rows()["held l1"].get("held_on"), [reference])
        saved = merge_group_record.load(group.group_id)
        self.assertIs(saved.step, merge_group_record.Step.DONE)
        self.assertFalse(saved.missing_final_failure_items)
        self.assertIn(merge_group_record.FailureItem(initial_key, reference), saved.failure_items)
        self.assertEqual(saved.evidence, group.evidence)

    def test_main_red_recovery_keeps_a_phase_five_group_with_no_line_rows(self) -> None:
        self._private_list()
        self._add_approved("held l1", "a" * 40)
        group = self._claim()
        blocker = self._blocker("Main is red")
        reference = f"{OTHER.id}/{blocker.id}"
        group, key = self._main_red_group(group, reference)
        group = group.update(failure_items=(*group.failure_items, merge_group_record.FailureItem(key, reference)))
        with land_queue.edited() as rows:
            rows.clear()

        def stop_after_line_write(path: Path, words: str) -> None:
            write_text_atomic(path, words)
            if path == land_queue.line_path():
                raise _ClaimInterrupted()

        with (patch.object(land_queue, "write_text_atomic", side_effect=stop_after_line_write),
              self.assertRaises(_ClaimInterrupted)):
            _ = land_queue.recover_group()
        self.assertEqual(self.run_line("recover-group"), (0, "", ""))
        self.assertEqual(self._live_groups(), [group])
        self.assertEqual(merge_group_record.load(group.group_id).evidence, group.evidence)
        _ = the_list.close(OTHER.id, blocker.id, "Fixed main", source="test")
        self.assertEqual(self.run_line("recover-group"), (0, f"{group.group_id}\n", ""))

    def test_recover_group_offers_a_group_with_a_failed_filing(self) -> None:
        self._private_list()
        label = "held l1"
        self._add_approved(label, "a" * 40)
        group = self._claim()
        base, tip = "1" * 40, "2" * 40
        command = merge_bisect.CommandId(".", ("checkpoint-test",))
        module = "production/test_gate.py"
        group = group.begin(merge_group_record.Step.GATING, main_commit=base, base_commit=base)
        result = merge_bisect.GateResult(tip, tip, (command,), {command: merge_bisect.PASSED},
                                        retried=frozenset({(command, module)}))
        evidence = merge_group_record.Evidence(group.subset_id, base, merge_bisect.Purpose.BISECT, result)
        key = merge_group_record.FailureKey(group.subset_id, tip, command, module)
        hold = merge_group_record.Hold(merge_group_record.HoldReason.FILING_FAILED, (), merge_group_record.Release.RESEND)
        group = group.update(evidence=(evidence,), hold=hold, required_failure_items=(key,))
        log = self.root / "groups" / "logs" / group.group_id / "s1.log"
        with contextlib.redirect_stdout(io.StringIO()):
            land_queue.hold_filing_failure([label], module, "example", cause=BlockingCause.INTERMITTENT,
                                          group_id=group.group_id, log=log)
        self._add_approved("later l1", "b" * 40)
        rows = self._rows()

        self.assertEqual(self.run_line("recover-group"), (0, f"{group.group_id}\n", ""))
        recovered = land_queue.recover_group()
        assert recovered is not None
        self.assertEqual(recovered.batch.read_text(encoding="utf-8").splitlines(), [group.members[0].line])
        self.assertEqual(self._rows(), rows)

    def test_recover_group_offers_a_saved_merge_input_refusal(self) -> None:
        self._add_approved("first l1", "a" * 40)
        self._add_approved("second l1", "b" * 40)
        group = self._claim()
        base = "1" * 40
        group = group.begin(merge_group_record.Step.GATING, main_commit=base, base_commit=base)
        hold = merge_group_record.Hold(merge_group_record.HoldReason.NO_VERDICT, (), merge_group_record.Release.RESEND)
        reason = "merge bbbbbbbbbb names no List item; nothing was pushed. Fix: name the item, then send it again"
        result = merge_bisect.GateResult("", "", (), {}, no_verdict=merge_bisect.NoVerdict(reason))
        evidence = merge_group_record.Evidence(group.subset_id, base, merge_bisect.Purpose.BISECT, result)
        held = group.begin(merge_group_record.Step.PLANNING, plan=group.start_plan(result), evidence=(evidence,), hold=hold)
        self.assertEqual(self.run_line("recover-group"), (0, f"{held.group_id}\n", ""))
        self.assertEqual(merge_group_record.load(held.group_id), held)

    def _phase_five_group(self) -> merge_group_record.GroupRecord:
        members = tuple(merge_group_record.Member(
            land_queue.BatchCommit(unit, "l1", commit), self._invocation(f"{unit} l1", commit, "L1"),
            "L1", unit, OTHER.id, commit,
        ) for unit, commit in (("first", "a" * 40), ("second", "b" * 40)))
        base, tip = "1" * 40, "2" * 40
        pinned = merge_group_record.Pinned("production", "example", [], base, base)
        group = merge_group_record.create(members, pinned, upstream_commit=base)
        group = group.begin(merge_group_record.Step.GATING)
        command = merge_bisect.CommandId(".", ("checkpoint-test",))
        result = merge_bisect.GateResult(tip, tip, (command,), {command: merge_bisect.PASSED})
        gate = merge_group_record.Evidence(group.subset_id, base, merge_bisect.Purpose.BISECT, result)
        group = group.update(evidence=(gate,))
        self.assertTrue(group.ledger)
        group = group.set_outcome(members[0].row, merge_bisect.Outcome.SENT_BACK, completion_receipt="return-a")
        batch = self.batch("shortened", members[1].line)
        with land_queue.edited() as rows:
            rows.append({"label": "example batch", "batch": batch, "commits": [], "added": STARTED})
        return group

    def test_phase_five_recovery_resumes_the_saved_ledger_and_receipts(self) -> None:
        group = self._phase_five_group()
        self.assertFalse(list(self.root.glob("groups/claims/*.txt")))
        self.assertEqual(self.run_line("recover-group"), (0, f"{group.group_id}\n", ""))
        claim = land_queue.recover_group()
        assert claim is not None
        self.assertEqual(claim.batch.read_text().splitlines(), [member.line for member in group.members])
        claim.batch.unlink()
        initialized = merge_checkpoint.git(self.root, "init", "--quiet")
        self.assertEqual(initialized.returncode, 0, initialized.stderr)
        production = Mock(checkout=self.root, merge_branch="production")
        production.name = "example"
        requests = tuple(Mock(production=production, commit=member.row.commit, phase=member.row.phase,
                              unit=SimpleNamespace(name=member.row.unit)) for member in group.members)

        def resume(batch: tuple[merge_checkpoint.MergeRequest, ...], *, group_id: str) -> int:
            saved = merge_group_record.load(group_id)
            self.assertEqual(saved, group)
            self.assertEqual(tuple(request.commit for request in batch), tuple(member.row.commit for member in saved.members))
            self.assertEqual(saved.members[0].completion_receipt, "return-a")
            return 0

        with (patch.object(merge_checkpoint, "batch_requests", return_value=requests) as read_batch,
              patch.object(merge_checkpoint, "run_batch", side_effect=resume) as run_batch):
            self.assertEqual(self.run_line("run-group", group.group_id), (0, "", ""))
        read_batch.assert_called_once_with(claim.batch, "example", "", finished={group.members[0].line})
        run_batch.assert_called_once()
        self.assertEqual(claim.batch.read_text().splitlines(), [member.line for member in group.members])
        self.assertEqual(self._live_groups(), [group])

    def test_a_member_is_finished_only_after_its_receipt(self) -> None:
        self._private_list()
        self._add_approved("first l1", "a" * 40)
        self._add_approved("second l1", "b" * 40)
        group = self._claim()
        first, _ = (member.row for member in group.members)
        self.assertEqual(group.finished_rows, frozenset())
        group = group.set_outcome(first, merge_bisect.Outcome.MERGED, published_tip="1" * 40)
        self.assertEqual(group.finished_rows, frozenset())
        group = group.set_outcome(first, merge_bisect.Outcome.MERGED, published_tip="1" * 40, completion_receipt="merged")
        self.assertEqual(group.finished_rows, {first})

    def test_stopping_a_group_resume_keeps_its_merged_result(self) -> None:
        self._private_list()
        self._add_approved("first l1", "a" * 40)
        self._add_approved("second l1", "b" * 40)
        base = "1" * 40
        group = self._claim().begin(merge_group_record.Step.GATING, main_commit=base, base_commit=base)
        first, second = (member.row for member in group.members)
        _ = group.set_outcome(first, merge_bisect.Outcome.MERGED, published_tip=base,
                              completion_receipt="merged")
        land_runs.record_result(commit=first.commit, production="example", unit=first.unit, phase=first.phase,
                                landed=True, group_id=group.group_id)
        merged = land_runs.last_results()[first.commit]
        self.assertEqual(self.run_line("recover-group"), (0, f"{group.group_id}\n", ""))
        production = SimpleNamespace(name="example", checkout=self.root, merge_branch="production")
        requests = tuple(Mock(production=production, commit=row.commit, phase=row.phase,
                              unit=SimpleNamespace(name=row.unit)) for row in (first, second))

        with (patch.object(merge_checkpoint, "batch_requests", return_value=requests),
              patch.object(land_queue, "merge_lock", side_effect=merge_checkpoint.BatchStopped)):
            status, _, error = self.run_line("run-group", group.group_id)

        self.assertEqual((status, error), (1, ""))
        results = land_runs.last_results()
        self.assertEqual(results[first.commit], merged)
        self.assertEqual(results[second.commit]["state"], "stopped")
        self.assertEqual(results[second.commit].get("group_id"), group.group_id)

    def test_stopping_a_group_resume_keeps_a_concurrent_merge_result(self) -> None:
        self._private_list()
        self._add_approved("first l1", "a" * 40)
        self._add_approved("second l1", "b" * 40)
        base = "1" * 40
        group = self._claim().begin(merge_group_record.Step.GATING, main_commit=base, base_commit=base)
        first, second = (member.row for member in group.members)
        production = SimpleNamespace(name="example", checkout=self.root, merge_branch="production")
        requests = tuple(Mock(production=production, commit=row.commit, phase=row.phase,
                              unit=SimpleNamespace(name=row.unit)) for row in (first, second))
        path = land_runs.results_path()
        result_lock = path.with_name(path.name + ".lock")
        exclusive = file_lock.exclusive
        saved_result: land_runs.LandResult | None = None
        saved = False

        @contextlib.contextmanager
        def merge_before_stop_write(path: Path, *, wait: bool = True) -> Generator[file_lock.LockResult]:
            nonlocal saved, saved_result
            if path == result_lock and not saved:
                saved = True
                land_runs.record_result(commit=first.commit, production="example", unit=first.unit, phase=first.phase,
                                        landed=True, group_id=group.group_id)
                saved_result = land_runs.last_results()[first.commit]
            with exclusive(path, wait=wait) as result:
                yield result

        with (patch.object(merge_checkpoint, "batch_requests", return_value=requests),
              patch.object(land_queue, "merge_lock", side_effect=merge_checkpoint.BatchStopped),
              patch.object(file_lock, "exclusive", side_effect=merge_before_stop_write)):
            status, output, error = self.run_line("run-group", group.group_id)

        self.assertEqual((status, error), (1, ""))
        self.assertIsNotNone(saved_result)
        results = land_runs.last_results()
        self.assertEqual(results[first.commit], saved_result)
        self.assertEqual(results[second.commit]["state"], "stopped")
        self.assertEqual(results[second.commit].get("group_id"), group.group_id)
        self.assertNotIn("send first:", output)

    _WORDS: str = "nate Dec 1: linus merge runs can pass the daily limit"

    def _daily_limit_group(self, productions: str) -> merge_group_record.GroupRecord:
        self._private_list()
        _ = write_config_fixture(self.root / "config" / "merge_checkpoint.conf",
                                 f"outside_daily_limit_productions={productions}\n")
        self._add_approved("first l1", "a" * 40)
        return self._claim()

    def _run_group_with_words(self, group: merge_group_record.GroupRecord, *approval: str
                              ) -> tuple[tuple[int, str, str], Mock]:
        with patch.object(merge_checkpoint, "batch_requests", side_effect=production_doc.Refusal("Stop here")) as read:
            result = self.run_line("run-group", group.group_id, "--outside-daily-limit", self._WORDS, *approval)
        return result, read

    def test_run_group_passes_the_approved_daily_limit_words_and_records_them(self) -> None:
        group = self._daily_limit_group("example")
        (status, _, _), read = self._run_group_with_words(group, "--approved-by", "example")
        self.assertEqual(status, 1)
        self.assertEqual(read.call_args.args[2], self._WORDS)
        use, = merge_group_record.load(group.group_id).daily_limit_uses
        self.assertEqual((use.words, use.approved_by), (self._WORDS, "example"))

    def test_run_group_refuses_the_daily_limit_words_for_another_production(self) -> None:
        group = self._daily_limit_group("linus")
        (status, _, error), read = self._run_group_with_words(group, "--approved-by", "example")
        self.assertEqual(status, 1)
        self.assertIn("only to a merge group of linus", error)
        read.assert_not_called()
        self.assertEqual(merge_group_record.load(group.group_id).daily_limit_uses, ())

    def test_run_group_refuses_the_daily_limit_words_without_the_showrunner_approval(self) -> None:
        group = self._daily_limit_group("example")
        for approval in ((), ("--approved-by", "bob")):
            with self.subTest(approval=approval):
                (status, _, error), read = self._run_group_with_words(group, *approval)
                self.assertEqual(status, 1)
                self.assertIn("--approved-by example", error)
                read.assert_not_called()
        self.assertEqual(merge_group_record.load(group.group_id).daily_limit_uses, ())

    def test_a_reloaded_run_group_keeps_the_daily_limit_words(self) -> None:
        words = "nate Dec 1: linus merge runs can pass the daily limit"
        merge_fd, code_fd = os.pipe()
        with (patch.object(sys, "argv", ["land_queue.py", "run-group", "g-1", "--outside-daily-limit", words]),
              patch.object(land_queue, "run_claim", return_value=0) as run):
            self.assertEqual(merge_checkpoint._resume_reloaded_group(  # pyright: ignore[reportPrivateUsage]
                f"g-1 {merge_fd} {code_fd}"), 0)
        self.assertEqual(run.call_args.kwargs["daily_limit_words"], words)

    def test_a_long_run_pins_its_code_under_the_shared_code_lock(self) -> None:
        pins: list[str] = []

        def pin() -> None:
            # A checkout move takes the code lock exclusive, so no move can run while the pin is set.
            with file_lock.open_lock_file(waiting_rows.journal_path().with_suffix(".lock")) as other:
                with self.assertRaises(BlockingIOError):
                    fcntl.flock(other, fcntl.LOCK_EX | fcntl.LOCK_NB)
            pins.append("pinned")

        with (patch.dict(os.environ, {"XDG_STATE_HOME": str(self.root / "state")}),
              patch.object(code_pin, "pin_code", side_effect=pin)):
            gate.pin_checkout_code()
        self.assertEqual(pins, ["pinned"])

    def test_run_group_starts_again_when_its_checkout_moves_during_the_start(self) -> None:
        installed = moving_checkout(self.root, "scripts/production/land_queue.py", "land_queue: {error}", "new code: {error}")
        checkout = installed.program.parents[2]
        for steps, starts, text in (((), 1, "land_queue: "), ((f"lock {installed.new}",), 2, "new code: "),
                                    ((f"scripts.production.gate {installed.new}",), 2, "new code: "),
                                    (("lock fail",), 1, "land_queue: fixture lock failure")):
            with self.subTest(steps=steps):
                installed.arrange(*steps)
                result = managed_run([str(checkout / "scripts/lib/py"), *installed.arguments("run-group", "g-missing")],
                                     cwd=checkout, env={**os.environ, "XDG_STATE_HOME": str(self.root / "state")},
                                     timeout=TEST_HANG_GUARD_SECS)
                self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
                self.assertIn(text, result.stderr)
                self.assertNotIn("Traceback", result.stderr)
                rows = installed.starts.read_text().splitlines()
                self.assertEqual((len(rows), len(set(rows))), (starts, 1), rows)

    def test_run_group_releases_an_unstarted_claim_after_input_refusal(self) -> None:
        self._private_list()
        self._add_approved("first l1", "a" * 40)
        self._add_approved("second l1", "b" * 40)
        before = self._rows()
        group = self._claim()

        with patch.object(merge_checkpoint, "batch_requests", side_effect=production_doc.Refusal("Invalid input")):
            self.assertEqual(self.run_line("run-group", group.group_id), (1, "", "land_queue: Invalid input\n"))

        self.assertEqual(self._rows(), before)
        self.assertIsNone(land_queue.recover_group())
        self.assertEqual(self.run_line("withdraw", "first l1"), (0, "", ""))

    def test_a_group_without_request_ids_keeps_its_ambiguous_rows(self) -> None:
        group = self._phase_five_group()
        member = group.members[1]
        self._private_list()
        label = f"{member.row.unit} {member.row.phase}"
        self._add_approved(label, member.row.commit)
        with land_queue.edited() as rows:
            rows[0].update(destination="example", branch="production", claimed_by=group.group_id)
            rows[1]["claimed_by"] = group.group_id

        self.assertEqual(self.run_line("recover-group"), (0, f"{group.group_id}\n", ""))

        before = self._rows()
        self.assertEqual(list(before), ["example batch", label])
        self.assertTrue(all(not row.get("claimed_by") for row in before.values()))
        group = group.set_outcome(member.row, merge_bisect.Outcome.MERGED, published_tip="2" * 40,
                                  completion_receipt="merged-b")
        _ = group.close()
        land_queue.release_group(group.group_id)

        self.assertEqual(self._rows(), before)

    def test_a_fresh_request_does_not_inherit_a_live_group_claim(self) -> None:
        self._private_list()
        label, commit = "unit l1", "a" * 40
        self._add_approved(label, commit)
        original = self._rows()[label]
        group = self._claim()
        with land_queue.edited() as rows:
            rows.clear()
        self.assertEqual(self.run_line("add", *self._row_args(label, commit), "--approved-by", OTHER.id),
                         (0, "", ""))
        fresh = self._rows()[label]
        self.assertNotEqual(fresh.get("request_id"), original.get("request_id"))

        recovered = land_queue.recover_group()
        assert recovered is not None
        self.assertEqual(recovered.group_id, group.group_id)
        self.assertEqual(self._rows()[label].get("claimed_by"), "")
        self.assertEqual(group.members[0].request_id, original.get("request_id"))

        group = group.set_outcome(group.members[0].row, merge_bisect.Outcome.SENT_BACK, completion_receipt=commit)
        _ = group.close()
        land_queue.release_group(group.group_id)

        self.assertEqual(self._rows(), {label: fresh})

    def test_archived_group_cleanup_keeps_a_fresh_request_for_its_returned_commit(self) -> None:
        self._private_list()
        label, commit = "unit l1", "a" * 40
        self._add_approved(label, commit)
        group = self._claim()
        group = group.set_outcome(group.members[0].row, merge_bisect.Outcome.SENT_BACK, completion_receipt=commit)
        _ = group.close()
        land_queue.release_group(group.group_id)
        self.assertEqual(self._rows(), {})
        self._add_approved(label, commit)
        fresh = self._rows()

        land_queue.release_group(group.group_id)

        self.assertEqual(self._rows(), fresh)

    def _keep_returned_places(self) -> None:
        self.enterContext(patch.dict(os.environ, config_environment(self.root / "config")))
        _ = write_config_fixture(self.root / "config" / "build_admission.conf",
                                 "# whole: 0..\nreplace_after_fail.max_times=1\n"
                                 + "# whole: 1..\nreplace_after_fail.time_limit_minutes=30\n")

    def _return_first(self) -> None:
        """Claim the free rows and return the first one. The other rows leave the line as merged."""
        group = self._claim()
        first, *others = group.members
        group = group.set_outcome(first.row, merge_bisect.Outcome.SENT_BACK, completion_receipt=first.row.commit)
        for member in others:
            group = group.set_outcome(member.row, merge_bisect.Outcome.MERGED, published_tip="1" * 40,
                                      completion_receipt="merged")
        _ = group.close()
        land_queue.release_group(group.group_id)

    def test_a_returned_change_keeps_its_place_for_the_next_change_of_its_unit_and_item(self) -> None:
        self._keep_returned_places()
        for outcome in (merge_bisect.Outcome.SENT_BACK, merge_bisect.Outcome.NEEDS_REBASE):
            with self.subTest(outcome=outcome):
                self._add_approved("alpha p1", "a" * 40)
                group = self._claim()
                self._add_approved("beta p1", "b" * 40, item="L2")
                _ = group.set_outcome(group.members[0].row, outcome, completion_receipt="a" * 40).close()
                land_queue.release_group(group.group_id)
                self.assertEqual(list(self._rows()), ["alpha p1", "beta p1"])
                places = land_queue.places()
                assert not isinstance(places, land_queue.NoLine)
                self.assertEqual({commit: place.number for commit, place in places.items()}, {"b" * 40: 1})
                self.assertIn("-. alpha p1: kept place, the next change of alpha for L1 takes it before ", self.run_line("list")[1])

                self._add_approved("alpha p8", "c" * 40, item="L3")
                self._add_approved("gamma p1", "d" * 40)
                self._add_approved("alpha p2", "e" * 40)

                self.assertEqual(list(self._rows()), ["alpha p2", "beta p1", "alpha p8", "gamma p1"])
                for label in self._rows():
                    self.assertEqual(self.run_line("withdraw", label), (0, "", ""))

    def test_after_the_second_return_in_sequence_the_next_change_goes_to_the_end(self) -> None:
        self._keep_returned_places()
        self._add_approved("alpha p1", "a" * 40)
        self._return_first()
        self._add_approved("alpha p1", "b" * 40)
        self._return_first()
        self.assertEqual(self._rows(), {})

        self._add_approved("beta p1", "c" * 40, item="L2")
        self._add_approved("alpha p1", "d" * 40)
        self.assertEqual(list(self._rows()), ["beta p1", "alpha p1"])

        self._add_approved("gamma p1", "e" * 40, item="L3")
        with land_queue.edited() as rows:
            rows.sort(key=lambda row: row["label"])
        self._return_first()
        self.assertEqual(self._rows()["alpha p1"].get("returns"), 1)

    def test_a_kept_place_ends_at_the_time_limit(self) -> None:
        self._keep_returned_places()
        for minutes_left, order in ((1, ["alpha p1", "beta p1"]), (0, ["beta p1", "alpha p1"])):
            with self.subTest(minutes_left=minutes_left):
                self._add_approved("alpha p1", "a" * 40)
                returned = datetime.now(timezone.utc).replace(microsecond=0)
                self._return_first()
                self._add_approved("beta p1", "b" * 40, item="L2")
                with land_queue.edited() as rows:
                    until = datetime.fromisoformat(rows[0].get("kept_until", ""))
                    self.assertGreaterEqual(until, returned + timedelta(minutes=30))
                    self.assertLess(until, returned + timedelta(minutes=35))
                    rows[0]["kept_until"] = (datetime.now(timezone.utc) + timedelta(minutes=minutes_left)).isoformat()

                self.assertEqual("kept place" in self.run_line("list")[1], minutes_left > 0)
                self._add_approved("alpha p1", "c" * 40)

                self.assertEqual(list(self._rows()), order)
                for label in order:
                    self.assertEqual(self.run_line("withdraw", label), (0, "", ""))

    def test_the_time_limit_of_a_kept_place_starts_at_the_return(self) -> None:
        self._keep_returned_places()
        now = datetime.now(timezone.utc).replace(microsecond=0)
        for minutes_ago, kept in ((20, True), (40, False)):
            with self.subTest(minutes_ago=minutes_ago):
                self._add_approved("alpha p1", "a" * 40)
                group = self._claim()
                member, = group.members
                returned = now - timedelta(minutes=minutes_ago)
                entry = merge_group_record.ReturnEntry(member.row, member.item, (), "", returned.isoformat())
                group = group.update(returns=(entry,))
                _ = group.set_outcome(member.row, merge_bisect.Outcome.SENT_BACK, completion_receipt="a" * 40).close()
                land_queue.release_group(group.group_id)
                self.assertEqual([row.get("kept_until") for row in self._rows().values()],
                                 [(returned + timedelta(minutes=30)).isoformat()] if kept else [])
                if kept:
                    self.assertEqual(self.run_line("withdraw", "alpha p1"), (0, "", ""))

    def test_a_kept_place_gives_its_label_to_a_change_that_cannot_take_it(self) -> None:
        self._keep_returned_places()
        self._add_approved("alpha p1", "a" * 40)
        self._return_first()
        self._add_approved("beta p1", "b" * 40, item="L2")
        self._add_approved("alpha p1", "c" * 40, branch="release")
        rows = land_queue.read_items()
        assert not isinstance(rows, land_queue.NoLine)
        self.assertEqual([(row["label"], row["commits"]) for row in rows],
                         [("beta p1", ["b" * 40]), ("alpha p1", ["c" * 40])])

    def test_a_refused_claim_returns_between_the_rows_that_were_around_it(self) -> None:
        self._private_list()
        for label, commit in (("show before", "a"), ("show one", "b"), ("show after", "c")):
            self._add_approved(label, commit * 40)
        for gone, order in ((["show before"], ["show one", "show after"]),
                            (["show after"], ["show before", "show one", "show new"])):
            with self.subTest(gone=gone):
                self._order("show one", "merge-first")
                words = shlex.split(self.run_line("take-merge-first")[1])
                for label in gone:
                    self.assertEqual(self.run_line("withdraw", label), (0, "", ""))
                if gone == ["show after"]:
                    self._add_approved("show new", "e" * 40)
                with (patch.object(land_queue, "_tell_owners"),
                      land_queue.run_urgent_claim(words[3], words) as execution):
                    execution.refuse("red")
                self.assertEqual(list(self._rows()), order)
                if gone == ["show before"]:
                    self._add_approved("show before", "a" * 40)
                    self._move("show before", 1)

    def test_a_kept_place_holds_back_no_row_and_ends_at_a_withdraw(self) -> None:
        self._keep_returned_places()
        self._add_approved("alpha p1", "a" * 40)
        self._return_first()
        self._add_approved("beta p1", "b" * 40, item="L2")
        group = self._claim()
        self.assertEqual([member.title for member in group.members], ["beta p1"])

        self.assertEqual(self.run_line("withdraw", "alpha p1"), (0, "", ""))
        self._add_approved("alpha p1", "c" * 40)
        self.assertEqual(list(self._rows()), ["beta p1", "alpha p1"])

        self.assertEqual(self.run_line("return-member", "beta p1")[0], 0)
        _ = group.set_outcome(group.members[0].row, merge_bisect.Outcome.SENT_BACK, completion_receipt="b" * 40).close()
        land_queue.release_group(group.group_id)
        self.assertEqual(list(self._rows()), ["alpha p1"])

    def test_a_fix_for_an_open_blocking_item_goes_to_the_front_and_ends_its_kept_place(self) -> None:
        self._private_list()
        self._keep_returned_places()
        blocker = self._blocker("A test fails on main")
        self._add_approved("alpha p1", "a" * 40, item=blocker.id)
        self._add_approved("beta p1", "b" * 40, item="L99")
        with land_queue.edited() as rows:
            kept = rows.pop(0)
            rows.append({**kept, "commits": [], "invocation": "", "kept_for": "alpha", "returns": 1})

        self._add_approved("alpha p1", "c" * 40, item=blocker.id)

        self.assertEqual([(label, row["commits"]) for label, row in self._rows().items()],
                         [("alpha p1", ["c" * 40]), ("beta p1", ["b" * 40])])
        rows = land_queue.read_items()
        assert not isinstance(rows, land_queue.NoLine)
        self.assertEqual(len(rows), 2)

    def test_replace_keeps_the_place_and_the_return_count_of_a_waiting_row(self) -> None:
        self._keep_returned_places()
        self._add_approved("alpha p1", "a" * 40)
        self._return_first()
        self._add_approved("beta p1", "b" * 40, item="L2")
        self._add_approved("alpha p1", "c" * 40)
        self.assertEqual(self.run_line("add", *self._row_args("alpha p1", "d" * 40), "--replace"), (0, "", ""))
        rows = self._rows()
        self.assertEqual(list(rows), ["alpha p1", "beta p1"])
        self.assertEqual((rows["alpha p1"]["commits"], rows["alpha p1"].get("returns")), (["d" * 40], 1))

        self._return_first()
        self.assertEqual(self._rows(), {})

    def test_group_cleanup_keeps_a_legacy_row_without_a_branch(self) -> None:
        group = self._phase_five_group()
        with land_queue.edited() as rows:
            rows[0]["destination"] = "example"
        before = self._rows()
        member = group.members[1]
        group = group.set_outcome(member.row, merge_bisect.Outcome.MERGED, published_tip="2" * 40,
                                  completion_receipt=member.row.commit)
        _ = group.close()

        land_queue.release_group(group.group_id)

        self.assertEqual(self._rows(), before)

    def test_migrate_splits_a_legacy_batch_into_rows(self) -> None:
        first, second = "c" * 40, "d" * 40
        first_line = self._invocation("alpha l1", first, "L1")
        second_line = self._invocation("beta l2", second, "L2")
        batch = self.batch("old", first_line, second_line)
        label = "example batch"
        with land_queue.edited() as rows:
            rows.append({"label": label, "batch": batch, "commits": [], "added": STARTED})
        migration = ("migrate", "--label", label, "--destination", "example", "--branch", "production", "--policy", "full")

        self.assertEqual(self.run_line(*migration), (0, "", ""))
        rows = self._rows()
        self.assertEqual(list(rows), [label, "example batch-2"])
        self.assertEqual([(row["batch"], row["commits"], row.get("invocation"), row.get("item"), row.get("approval"))
                          for row in rows.values()], [("", [first], first_line, "L1", None),
                                                      ("", [second], second_line, "L2", None)])
        path = land_queue.line_path()
        before = path.read_bytes(), path.stat().st_ino
        self.assertEqual(self.run_line(*migration), (0, "", ""))
        self.assertEqual((path.read_bytes(), path.stat().st_ino), before)

        self.assertEqual([member.row.commit for member in self._claim().members], [first, second])

    def test_phase_five_line_migrates_and_recovers_before_the_next_claim(self) -> None:
        group = self._phase_five_group()
        commit, label = "c" * 40, "third l1"
        with land_queue.edited() as rows:
            rows.append({"label": label, "batch": "", "commits": [commit], "added": STARTED})
        migration = ("migrate", "--label", label, "--destination", "example", "--branch", "production", "--policy", "full")
        status, _, error = self.run_line(*migration)
        self.assertEqual(status, 1)
        self.assertIn("--invocation", error)
        self.assertEqual(self.run_line(*migration, "--invocation", self._invocation(label, commit, "L1")), (0, "", ""))
        self.assertEqual(self.run_line("recover-group"), (0, f"{group.group_id}\n", ""))
        self._approve(label, commit)
        status, _, error = self.run_line("claim-group")
        self.assertEqual(status, 1)
        self.assertIn(group.group_id, error)
        _ = group.close()

        self.assertEqual([member.row.commit for member in self._claim().members], [commit])

    def test_migrate_expands_a_short_hash_only_in_the_checkpoint_position(self) -> None:
        def git(*args: str) -> str:
            result = merge_checkpoint.git(self.root, *args)
            self.assertEqual(result.returncode, 0, result.stderr)
            return result.stdout.strip()

        _ = git("init", "--quiet")
        _ = git("-c", "user.name=Queue Test", "-c", "user.email=queue@example.invalid", "commit",
                "--allow-empty", "-m", "Queue fixture")
        exact = git("rev-parse", "HEAD")
        short = exact[:9]
        words = ("--started", STARTED, "alpha", "l1", short, "--review-trial", TRIAL, "--delivers", short)
        batch = self.batch("old", shlex.join(words))
        self.assertEqual(self.run_line("add", "example batch", "--batch", batch), (0, "", ""))
        production = SimpleNamespace(merge_branch="production", checkout=self.root)
        with patch.object(production_doc, "read_production", return_value=production):
            self.assertEqual(self.run_line("migrate", "--label", "example batch", "--destination", "example",
                                           "--branch", "production", "--policy", "full"), (0, "", ""))

        row = self._rows()["example batch"]
        self.assertEqual(row["commits"], [exact])
        self.assertEqual(row.get("invocation"), shlex.join((*words[:4], exact, *words[5:])))

    def test_claim_recovers_after_the_batch_write_before_the_record(self) -> None:
        self._private_list()
        label, commit = "unit l1", "a" * 40
        self._add_approved(label, commit)
        with patch.object(merge_group_record, "create", side_effect=_ClaimInterrupted), self.assertRaises(_ClaimInterrupted):
            _ = land_queue.claim_group()

        self.assertEqual(self._live_groups(), [])
        self.assertFalse(self._rows()[label].get("claimed_by"))
        expected = self._invocation(label, commit, "L1") + "\n"
        batches = [path.read_text(encoding="utf-8") for path in self.root.rglob("*.txt")]
        self.assertIn(expected, batches)
        group = self._claim()
        self.assertEqual(self._rows()[label].get("claimed_by"), group.group_id)
        self.assertEqual(self._live_groups(), [group])

    def test_saved_group_blocks_replace_and_withdraw_after_an_interrupted_claim(self) -> None:
        self._private_list()
        label, commit = "unit l1", "a" * 40
        operations = (("add", *self._row_args(label, "b" * 40), "--replace"), ("withdraw", label))
        for index, operation in enumerate(operations):
            with self.subTest(operation=operation[0]), patch.dict(os.environ, {"GATE_STATE_DIR": str(self.root / str(index))}):
                self._add_approved(label, commit)
                line_path = land_queue.line_path()

                def stop_before_queue_write(path: Path, text: str) -> None:
                    if path == line_path:
                        raise _ClaimInterrupted()
                    write_text_atomic(path, text)

                with (patch.object(land_queue, "write_text_atomic", side_effect=stop_before_queue_write),
                      self.assertRaises(_ClaimInterrupted)):
                    _ = land_queue.claim_group()

                (group,) = self._live_groups()
                self.assertIs(group.step, merge_group_record.Step.CLAIMED)
                self.assertFalse(self._rows()[label].get("claimed_by"))
                self._assert_claimed_refusal(group.group_id, *operation)
                row = self._rows()[label]
                self.assertEqual((row["commits"], row.get("claimed_by")), ([commit], group.group_id))
                recovered = land_queue.recover_group()
                assert recovered is not None
                self.assertEqual(recovered.group_id, group.group_id)

    def test_claim_cannot_pass_a_group_stopped_before_its_push(self) -> None:
        self._private_list()
        self._add_approved("first l1", "a" * 40)
        first = self._claim().begin(merge_group_record.Step.PUSHING, tip="1" * 40)
        self._add_approved("later l1", "b" * 40)
        with land_queue.edited() as rows:
            rows[0]["claimed_by"] = ""

        status, output, error = self.run_line("claim-group")

        self.assertEqual((status, output), (1, ""))
        self.assertIn(first.group_id, error)
        self.assertEqual(self._live_groups(), [first])
        rows = self._rows()
        self.assertEqual(rows["first l1"].get("claimed_by"), first.group_id)
        self.assertFalse(rows["later l1"].get("claimed_by"))
        self.assertEqual(self.run_line("recover-group"), (0, f"{first.group_id}\n", ""))

    def test_claim_closes_an_older_group_waiting_for_review_publication(self) -> None:
        self._private_list()
        self._add_approved("first l1", "a" * 40)
        base, tip = "1" * 40, "2" * 40
        first = self._claim().begin(merge_group_record.Step.PLANNING, main_commit=base, base_commit=base)
        command = merge_bisect.CommandId(".", ("checkpoint-test",))
        plan = first.start_plan(merge_bisect.GateResult(tip, tip, (command,), {command: merge_bisect.PASSED}))
        first = first.begin(merge_group_record.Step.COMPLETING, tip=tip, plan=plan)
        first = first.set_outcome(first.members[0].row, merge_bisect.Outcome.MERGED, published_tip=tip,
                                  completion_receipt=tip)
        self._add_approved("later l1", "b" * 40)

        status, output, error = self.run_line("claim-group")

        self.assertEqual(status, 0, error)
        later, = self._live_groups()
        self.assertEqual(output, f"{later.group_id}\n")
        self.assertEqual(error.splitlines(), [f"change review: deferred — Group {first.group_id}. "
                                              + "The next scan for this branch adds the remaining rows."])
        done = merge_group_record.load(first.group_id)
        self.assertIs(done.step, merge_group_record.Step.DONE)
        assert done.plan is not None
        self.assertIs(done.plan.stop, merge_bisect.Hold.DONE)
        self.assertEqual(done.upstream_commit, tip)
        self.assertEqual(done.members, first.members)
        self.assertEqual(self._rows()["later l1"].get("claimed_by"), later.group_id)
        self.assertNotIn("first l1", self._rows())
        self.assertEqual(self.run_line("recover-group"), (0, f"{later.group_id}\n", ""))

    def test_search_limit_keeps_its_rows_for_resume_group(self) -> None:
        self._private_list()
        for letter in "abcd":
            self._add_approved(f"held-{letter} l1", letter * 40)
        group = self._claim()
        base = "1" * 40
        group = group.begin(merge_group_record.Step.PLANNING, main_commit=base, base_commit=base)
        command = merge_bisect.CommandId(".", ("checkpoint-test",))
        red = {command: merge_bisect.Failed(frozenset({"A test failed"}))}
        result = merge_bisect.GateResult("2" * 40, "2" * 40, (command,), red)
        # The halving search sets no search limit now. A record saved before it can still hold one.
        plan = dataclasses.replace(group.start_plan(result), hold=merge_bisect.Hold.SEARCH_LIMIT)
        hold = merge_group_record.Hold(merge_group_record.HoldReason.SEARCH_LIMIT, (),
                                       merge_group_record.Release.RESUME_GROUP, plan.search)
        group = group.update(plan=plan, hold=hold)
        self.assertIsNone(land_queue.recover_group())
        self._add_approved("ready l1", "e" * 40)

        another = self._claim()
        self.assertNotEqual(another.group_id, group.group_id)
        self.assertEqual([member.row.unit for member in another.members], ["ready"])
        self.assertEqual([self._rows()[f"held-{letter} l1"].get("claimed_by") for letter in "abcd"],
                         [group.group_id] * 4)
        _ = another.close()

        status, _, error = self.run_line("resume-group", group.group_id)

        self.assertEqual((status, error), (0, ""))
        resumed = land_queue.recover_group()
        assert resumed is not None
        self.assertEqual(resumed.group_id, group.group_id)
        self.assertEqual(resumed.batch.read_text(encoding="utf-8").splitlines(), [row.line for row in group.members])
        self.assertEqual(self._rows()["held-a l1"].get("claimed_by"), group.group_id)

    def test_simultaneous_claims_do_not_share_a_row(self) -> None:
        self._private_list()
        self._add_approved("first l1", "a" * 40)
        self._add_approved("second l1", "b" * 40)
        path = land_queue.line_path()
        lock_path = path.with_name(path.name + ".lock")
        guard = LauncherHangGuard("two claims reach the queue lock")
        arrivals = Barrier(3)
        exclusive = file_lock.exclusive

        @contextlib.contextmanager
        def reach_lock(path: Path, *, wait: bool = True) -> Generator[file_lock.LockResult]:
            if path == lock_path:
                self.assertIs(file_lock.probe_existing_exclusive(path), file_lock.LockAvailability.HELD)
                _ = arrivals.wait(timeout=guard.remaining())
            with exclusive(path, wait=wait) as result:
                yield result

        with ThreadPoolExecutor(max_workers=2) as callers, patch.object(file_lock, "exclusive", side_effect=reach_lock):
            with exclusive(lock_path):
                pending = [callers.submit(land_queue.claim_group) for _ in range(2)]
                _ = arrivals.wait(timeout=guard.remaining())
            claims = [guard.result(call) for call in pending]

        (claim,) = [claim for claim in claims if claim is not None]
        (group,) = self._live_groups()
        self.assertEqual(claim.group_id, group.group_id)
        self.assertEqual([member.row.unit for member in group.members], ["first", "second"])
        self.assertEqual([row.get("claimed_by") for row in self._rows().values()], [group.group_id] * 2)


if __name__ == "__main__":
    _ = unittest.main()
