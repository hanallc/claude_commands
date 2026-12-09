"""Tests for the line of checkpoint lands."""
from __future__ import annotations

import contextlib
import io
import json
import os
import shlex
import tempfile
import unittest
from collections.abc import Generator
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import Barrier
from typing import override
from unittest.mock import patch

from scripts.lib import file_lock
from scripts.lib.atomic_file import write_text_atomic
from scripts.lib.test_hang_guard import LauncherHangGuard
from scripts.lint.memory_test_support import config_environment, write_config_fixture
from scripts.production import land_queue, merge_bisect, merge_checkpoint, merge_group_record, staff, the_list, unit_phases
from scripts.production.land_queue import BlockingCause, ListDestination
from scripts.production.merge_checkpoint_test_support import STARTED, TRIAL
from scripts.production.staff_rows_test_support import OTHER, RUNNER
from scripts.production.staff_test_support import isolated_staff_file
from zoneinfo import ZoneInfo


class _ClaimInterrupted(BaseException):
    """Stop the claim without running error recovery."""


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

    def _add_approved_legacy(self, label: str, commit: str, *options: str) -> None:
        self.assertEqual(self.run_line("add", label, "--commit", commit, *options), (0, "", ""))
        self._approve(label, commit)

    def test_the_runner_takes_each_item_once_in_line_order(self) -> None:
        self.assertIsInstance(land_queue.places(), land_queue.NoLine)
        first = self.batch("first", "unit-board land-line " + "a" * 40 + " --started __STARTED__", "",
                           "phases 5 " + "b" * 40 + " --shrink")
        self.assertEqual(self.run_line("add", "sdlc first", "--batch", first)[0], 0)
        self._add_approved_legacy("builds batch590", "c" * 40)
        self._add_approved_legacy("sdlc urgent", "d" * 9, "--first")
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
        self.assertEqual(self.run_line("approve", "--label", "sdlc first", "--commit", "a" * 40, "--by", OTHER.id)[0], 1)
        taken = [self.run_line("next")[1] for _ in range(3)]
        self.assertEqual(taken, ["builds batch590\n", "sdlc urgent\n", ""])
        self.assertEqual(list(self._rows()), ["sdlc first"])
        self.assertEqual(self.run_line("remove", "sdlc first"), (0, "", ""))
        self.assertEqual(self.run_line("list")[1], "the land line is empty\n")
        self.assertEqual(land_queue.places(), {})

    def test_next_prints_the_batch_path_stored_for_the_label(self) -> None:
        batch = self.batch("setupwait2", "aws hana-setup-wait " + "a" * 40)
        self.assertEqual(self.run_line("add", "builds setupwait3", "--batch", os.path.relpath(batch)), (0, "", ""))
        self._approve("builds setupwait3", "a" * 40)
        self.assertEqual(self.run_line("next"), (0, f"builds setupwait3 {Path(batch).resolve()}\n", ""))

    def test_next_prints_only_the_label_for_an_item_with_only_commits(self) -> None:
        self._add_approved_legacy("builds hashes", "a" * 40)
        self.assertEqual(self.run_line("next"), (0, "builds hashes\n", ""))

    def test_old_batch_row_waits_for_approval_before_next(self) -> None:
        label, commit = "builds legacy", "a" * 40
        batch = self.batch("legacy", f"builds legacy {commit}")
        with land_queue.edited() as rows:
            rows.append({"label": label, "batch": batch, "commits": [], "added": ""})

        self.assertEqual(self.run_line("claim-group"), (0, "", ""))
        self.assertEqual(self.run_line("next"), (0, "", ""))
        self.assertIn(label, self._rows())
        self._approve(label, commit)

        self.assertEqual(self.run_line("next"), (0, f"{label} {batch}\n", ""))
        self.assertEqual(self._rows(), {})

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
        self._add_approved_legacy("builds ordinary", "a" * 40)
        self._add_approved_legacy("builds first", "b" * 40, "--item", first.id)
        self._add_approved_legacy("builds second", "c" * 40, "--item", second.id)
        self.assertEqual([land_queue.take_next() for _ in range(3)],
                         ["builds first", "builds second", "builds ordinary"])

    def test_fix_for_a_former_keepers_item_goes_to_the_front(self) -> None:
        self._private_list()
        item = self._blocker("Main fails a test")
        former = staff.StaffId("former-keeper")
        former_folder = the_list.folder(former)
        former_folder.mkdir(parents=True)
        _ = (the_list.folder(OTHER.id) / f"{item.id}.md").rename(former_folder / f"{item.id}.md")

        self._add_approved_legacy("builds ordinary", "a" * 40)
        self._add_approved_legacy("builds fix", "b" * 40, "--item", item.id)
        rows = land_queue.read_items()
        assert not isinstance(rows, land_queue.NoLine)
        self.assertEqual(rows[0].get("item"), f"{former}/{item.id}")
        self.assertEqual(land_queue.take_next(), "builds fix")

    def test_next_releases_a_row_only_when_both_items_close(self) -> None:
        self._private_list()
        first = self._blocker("Main fails the first test")
        second = self._blocker("Main fails the second test")
        label = "builds held"
        self._add_approved_legacy(label, "a" * 40)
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
        self._add_approved_legacy(label, "a" * 40)
        land_queue.hold_rows([label], [ListDestination(OTHER.id, item.number)])
        self.assertEqual(self.run_line("next"), (0, "", ""))
        _ = the_list.close(OTHER.id, item.id, "The test passes.", source="test")
        self.assertEqual(self.run_line("next"), (0, f"{label}\n", ""))

    def test_an_unreadable_unrelated_item_does_not_stop_the_claim(self) -> None:
        self._private_list()
        item = self._blocker("Main fails a test")
        unrelated = self._blocker("Main fails another test")
        _ = (the_list.folder(OTHER.id) / f"{unrelated.id}.md").write_bytes(b"\xff")

        self._add_approved_legacy("builds held", "a" * 40)
        self._add_approved_legacy("builds ready", "b" * 40)
        land_queue.hold_rows(["builds held"], [ListDestination(OTHER.id, item.number)])
        self.assertEqual(self.run_line("next"), (0, "builds ready\n", ""))
        self.assertEqual(self.run_line("next"), (0, "", ""))

    def test_next_retries_filing_and_waits_for_the_item_to_close(self) -> None:
        self._private_list()
        label = "builds held"
        module = "lib/test_gate.py"
        group_id, log = "group", self.root / "gate.log"
        self._add_approved_legacy(label, "a" * 40)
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
            self._add_approved_legacy(label, commit * 40)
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
            self._add_approved_legacy(label, commit * 40)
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
                    items[:] = [
                        {"label": label, "batch": stored_batch, "commits": [], "added": "",
                         "approval": {"by": OTHER.id, "commit": "a" * 40, "time": STARTED}},
                        {"label": "builds second", "batch": "", "commits": ["b" * 40], "added": "",
                         "approval": {"by": OTHER.id, "commit": "b" * 40, "time": STARTED}},
                    ]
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

    @staticmethod
    def _invocation(label: str, commit: str, item: str, *, bump: bool = False) -> str:
        words = (*label.split(), commit, "--list-item", item, "--started", STARTED,
                 "--review-trial", TRIAL, "--delivers", "Queue fixture change")
        return shlex.join((*words, "--bump") if bump else words)

    @staticmethod
    def _row_args(label: str, commit: str, *, item: str = "L1", destination: str = "example",
                  branch: str = "production", policy: str = "full", bump: bool = False) -> tuple[str, ...]:
        fields = (label, "--commit", commit, "--item", item,
                  "--invocation", LandQueueTests._invocation(label, commit, item, bump=bump),
                  "--destination", destination, "--branch", branch, "--policy", policy)
        return (*fields, "--bump") if bump else fields

    def _add_approved(self, label: str, commit: str, *, item: str = "L1", destination: str = "example",
                      branch: str = "production", policy: str = "full", bump: bool = False) -> None:
        fields = self._row_args(label, commit, item=item, destination=destination, branch=branch, policy=policy, bump=bump)
        self.assertEqual(self.run_line("add", *fields), (0, "", ""))
        self._approve(label, commit)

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

    def test_approved_bump_behind_a_compatible_row_runs_alone(self) -> None:
        self._private_list()
        self._add_approved("ordinary l1", "a" * 40)
        self._add_approved("urgent l1", "b" * 40, bump=True)
        self._add_approved("later l1", "c" * 40)
        group = self._claim()
        self.assertEqual([member.row.unit for member in group.members], ["ordinary", "later"])
        self.assertFalse(self._rows()["urgent l1"].get("claimed_by"))

        self.assertEqual(land_queue.take_bump(),
                         "--production example " + self._invocation("urgent l1", "b" * 40, "L1", bump=True))
        self.assertNotIn("urgent l1", self._rows())
        self.assertEqual(self._live_groups(), [group])

    def test_take_bump_adds_the_flag_before_the_positionals_separator(self) -> None:
        self._private_list()
        label, commit = "urgent l1", "b" * 40
        invocation = shlex.join(("--list-item", "L1", "--started", STARTED,
                                 "--review-trial", TRIAL, "--delivers", "Queue fixture change",
                                 "--", "urgent", "l1", commit))
        self.assertEqual(self.run_line("add", label, "--invocation", invocation, "--destination", "example",
                                       "--branch", "production", "--policy", "full", "--bump"), (0, "", ""))
        self._approve(label, commit)

        status, output, error = self.run_line("take-bump")

        self.assertEqual((status, error), (0, ""))
        parser = merge_checkpoint.checkpoint_parser(saved_item=True)
        args = parser.parse_args(shlex.split(output))
        merge_checkpoint.require_unit_arguments(parser, args)
        parsed = vars(args)
        self.assertEqual([(name, parsed[name]) for name in ("production", "unit", "phase", "hash", "list_item", "bump")],
                         [("production", "example"), ("unit", "urgent"), ("phase", "l1"), ("hash", commit),
                          ("list_item", "L1"), ("bump", True)])
        self.assertEqual(self._rows(), {})

    def test_approval_refuses_a_different_commit(self) -> None:
        self._private_list()
        label, commit = "unit l1", "a" * 40
        self.assertEqual(self.run_line("add", *self._row_args(label, commit)), (0, "", ""))
        status, output, error = self.run_line("approve", "--label", label, "--commit", "b" * 40, "--by", OTHER.id)
        self.assertEqual((status, output), (1, ""))
        self.assertIn("commit", error)
        self.assertFalse(self._rows()[label].get("approval"))
        self.assertIsNone(land_queue.claim_group())
        self._approve(label, commit)
        self.assertEqual(self._claim().members[0].row.commit, commit)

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
        self.assertIsNone(land_queue.claim_group())
        self._approve(label, changed)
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

    def test_withdraw_removes_a_free_row(self) -> None:
        self._private_list()
        self._add_approved("unit l1", "a" * 40)
        self.assertEqual(self.run_line("withdraw", "unit l1"), (0, "", ""))
        self.assertEqual(self._rows(), {})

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
        fix = self._claim()

        self.assertEqual([member.row.unit for member in fix.members], ["fix"])
        self.assertEqual(self._rows()["held l1"].get("held_on"), [reference])
        saved = merge_group_record.load(group.group_id)
        self.assertIs(saved.step, merge_group_record.Step.DONE)
        self.assertFalse(saved.missing_final_failure_items)
        self.assertIn(merge_group_record.FailureItem(initial_key, reference), saved.failure_items)
        self.assertEqual(saved.evidence, group.evidence)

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

    def test_claim_cannot_pass_an_interrupted_group(self) -> None:
        self._private_list()
        self._add_approved("first l1", "a" * 40)
        first = self._claim()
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

    def test_search_limit_keeps_its_rows_for_resume_group(self) -> None:
        self._private_list()
        for letter in "abcd":
            self._add_approved(f"held-{letter} l1", letter * 40)
        group = self._claim()
        base = "1" * 40
        group = group.begin(merge_group_record.Step.PLANNING, main_commit=base, base_commit=base)
        command = merge_bisect.CommandId(".", ("checkpoint-test",))
        red = {command: merge_bisect.Failed(frozenset({"A test failed"}))}
        green = {command: merge_bisect.PASSED}
        result = merge_bisect.GateResult("2" * 40, "2" * 40, (command,), red)
        plan = group.start_plan(result, subset_run_limit=1)
        for _ in range(16):
            run = merge_bisect.next_action(plan)
            if run is None:
                break
            assert isinstance(run, merge_bisect.Run)
            tip = "-".join(run.rows) or base
            result = merge_bisect.GateResult(tip, tip, (command,), red if run.rows else green)
            plan = merge_bisect.observe(plan, run, result)
        self.assertIs(plan.hold, merge_bisect.Hold.SEARCH_LIMIT)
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
