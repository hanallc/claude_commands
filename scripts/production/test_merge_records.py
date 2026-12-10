"""Tests for the delivery records that every merge writes before main moves (List 2607)."""

from __future__ import annotations

import os
import subprocess
import tempfile
import unittest
from datetime import date, timedelta
from pathlib import Path
from typing import cast, override
from unittest import mock

from scripts.production import change_review, delivery_store, merge_records, showrunners, staff, the_list
from scripts.production.merge_records import DeliveryKind, MergeRecordRefused


class _Listed(dict[str, object]):
    """A List that holds every item except the absent ones."""

    absent: frozenset[str] = frozenset({"L99999"})

    @override
    def __contains__(self, key: object) -> bool:
        return key not in self.absent


class MergeRecordTests(unittest.TestCase):
    root: Path = Path()
    repo: Path = Path()

    @override
    def setUp(self) -> None:
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)
        self.repo = self.root / "repo"
        self.repo.mkdir()
        _ = cast(object, self.enterContext(mock.patch.dict(os.environ, {"UNIT_HISTORY_DIR": str(self.root / "history")})))
        _ = cast(object, self.enterContext(mock.patch.object(the_list, "change_item_records", return_value=_Listed())))
        _ = self.git("init", "-q", "-b", "main")
        _ = self.git("config", "user.name", "Record Test")
        _ = self.git("config", "user.email", "record@example.invalid")
        # A tune is no delivery, so the first commit leaves the count empty.
        _ = self.commit("config/base.conf", "tune(setup): base")

    def git(self, *arguments: str) -> str:
        return subprocess.run(["git", "-C", str(self.repo), *arguments], capture_output=True, text=True,
                              check=True).stdout.strip()

    def commit(self, name: str, subject: str) -> str:
        path = self.repo / name
        path.parent.mkdir(parents=True, exist_ok=True)
        _ = path.write_text(subject + "\n", encoding="utf-8")
        _ = self.git("add", name)
        _ = self.git("commit", "-q", "-m", subject)
        return self.git("rev-parse", "HEAD")

    def unit_merge(self, subject: str, phase: str = "2") -> tuple[str, str]:
        """A unit branch with one commit, merged into main the way merge_checkpoint does."""
        _ = self.git("checkout", "-q", "-b", f"unit-{phase}")
        source = self.commit(f"{phase}.txt", subject)
        _ = self.git("checkout", "-q", "main")
        _ = self.git("merge", "-q", "--no-ff", "-m", f"Merge alpha phase {phase} ({source[:7]}) into main", source)
        return source, self.git("rev-parse", "HEAD")

    def test_the_phase_record_names_the_item_first(self) -> None:
        self.assertEqual(merge_records.resolve_items("l2607", ["Change-Review-Item: L5"], ["List 9"]), ("L2607",))

    def test_a_localization_phase_names_no_item(self) -> None:
        self.assertEqual(merge_records.phase_item("l10n-dates"), "")
        self.assertEqual(merge_records.resolve_items("l10n", ["Change-Review-Item: L5"], []), ("L5",))

    def test_an_item_trailer_comes_before_list_words_in_the_subjects(self) -> None:
        self.assertEqual(merge_records.resolve_items("2", ["work\n\nChange-Review-Item: L5\n"], ["List 9"]), ("L5",))
        self.assertEqual(merge_records.resolve_items("2", ["work"], ["fix the gate (List 9)"]), ("L9",))

    def test_a_merge_that_names_no_item_is_refused_with_its_fix(self) -> None:
        _ = self.git("checkout", "-q", "-b", "unit")
        source = self.commit("a.txt", "plain work")
        with self.assertRaisesRegex(MergeRecordRefused, "names no List item; nothing was pushed. Fix: use a phase id"):
            _ = merge_records.delivery_items(self.repo, DeliveryKind.MERGE, source, "main", phase="2")

    def test_a_merge_that_names_an_item_not_on_the_list_is_refused_with_its_fix(self) -> None:
        """Opus read round 2, point 3: an unknown item stops before the merge, and the refusal names the cause."""
        source, merge = self.unit_merge("work for List 99999")
        for call in (lambda: merge_records.delivery_items(self.repo, DeliveryKind.MERGE, source, f"{merge}^1", phase="2"),
                     lambda: merge_records.record_delivery(self.repo, DeliveryKind.MERGE, source, f"{merge}^1", merge, "main")):
            with self.assertRaisesRegex(MergeRecordRefused, "names L99999, which is not on the List; nothing was pushed. Fix: "):
                _ = call()
        self.assertEqual(merge_records.records(), [])

    def test_a_host_with_no_list_items_refuses_a_merge_for_an_item(self) -> None:
        """Opus read tip 2c, point 8: an empty List is no reason to skip the check; a skip made a stray item."""
        source, merge = self.unit_merge("work for List 12")
        with mock.patch.object(the_list, "change_item_records", return_value={}), \
                self.assertRaisesRegex(MergeRecordRefused, "names L12, which is not on the List; nothing was pushed"):
            _ = merge_records.record_delivery(self.repo, DeliveryKind.MERGE, source, f"{merge}^1", merge, "main")
        self.assertEqual(merge_records.records(), [])

    def test_a_retry_replaces_its_record_and_keeps_one_per_source_and_item(self) -> None:
        source, merge = self.unit_merge("work for List 12")
        _ = merge_records.record_delivery(self.repo, DeliveryKind.MERGE, source, f"{merge}^1", merge, "main")
        saved = merge_records.record_delivery(self.repo, DeliveryKind.MERGE, source, f"{merge}^1", merge, "main")
        self.assertEqual([row.item for row in saved], ["L12"])
        self.assertEqual(len(merge_records.records()), 1)
        record = merge_records.records()[0]
        self.assertEqual((record.source, record.merge), (source, merge))
        self.assertEqual(record.words(), f"work for List 12 (merge {merge[:10]})")

    def test_the_count_names_each_missing_delivery_once_and_skips_tunes(self) -> None:
        source, merge = self.unit_merge("work for List 12")
        fast = self.commit("fast.txt", "fast-track(alpha): List 13 fix")
        revert = self.commit("revert.txt", "Revert the alpha merge (List 12)")
        _ = self.commit("config/tune.conf", "tune(build): lanes 1 -> 0")
        first = merge_records.count(self.repo, "2000-01-01", branch="main")
        self.assertEqual((first.deliveries, first.tunes, first.tools), (5, 2, 0))
        self.assertEqual({row.commit for row in first.missing}, {merge, fast, revert})
        _ = merge_records.record_delivery(self.repo, DeliveryKind.MERGE, source, f"{merge}^1", merge, "main")
        _ = merge_records.record_delivery(self.repo, DeliveryKind.FAST_TRACK, fast, f"{fast}^1", fast, "main")
        _ = merge_records.record_delivery(self.repo, DeliveryKind.REVERT, revert, f"{revert}^1", revert, "main")
        second = merge_records.count(self.repo, "2000-01-01", branch="main")
        self.assertEqual((second.deliveries, second.entries, second.no_visible, second.tunes, second.bad()), (5, 3, 0, 2, 0))

    def test_the_count_walks_sync_merges_and_names_tool_commits(self) -> None:
        """Fast tracks and tunes reach the merge line as second parents of a sync merge."""
        _ = self.git("checkout", "-q", "-b", "linus")
        _ = self.git("checkout", "-q", "main")
        fast = self.commit("fast.txt", "fast-track(alpha): List 13 fix")
        _ = self.commit("config/tune.conf", "tune(build): lanes 1 -> 0")
        _ = self.git("checkout", "-q", "linus")
        _ = self.commit("docs/plans/example.md", "production(example): record the phase")
        _ = self.git("merge", "-q", "--no-ff", "-m", "Merge origin/main into linus", "main")
        found = merge_records.count(self.repo, "2000-01-01", branch="linus")
        self.assertEqual((found.deliveries, found.tunes, found.tools), (4, 2, 1))
        self.assertEqual([row.commit for row in found.missing], [fast])

    def test_the_backfill_rehearsal_lists_foreign_and_fast_track_commits_and_saves_nothing(self) -> None:
        """List 2607 tip 3: merges from before the records get theirs; the rehearsal shows each one first."""
        _ = self.git("checkout", "-q", "-b", "unit-l12")
        own = self.commit("own.txt", "own work")
        foreign = self.commit("foreign.txt", "other work\n\nChange-Review-Item: L14")
        fast = self.commit("fast.txt", "fast-track(beta): List 13 fix")
        _ = self.git("checkout", "-q", "main")
        _ = self.git("merge", "-q", "--no-ff", "-m", f"Merge alpha phase l12 ({fast[:7]}) into main", fast)
        merge = self.git("rev-parse", "HEAD")
        plain = self.commit("plain.txt", "plain work")
        rehearsal = merge_records.backfill(self.repo, "2000-01-01", write=False, branch="main")
        self.assertEqual(merge_records.records(), [])
        by_commit = {row.delivery.commit: row for row in rehearsal}
        # A fast track on a unit branch is its own delivery too, so the rehearsal shows it twice.
        self.assertEqual(set(by_commit), {merge, fast, plain})
        self.assertEqual(([record.item for record in by_commit[fast].records], by_commit[fast].fast_tracks), (["L13"], ()))
        planned = by_commit[merge]
        self.assertEqual([record.item for record in planned.records], ["L12"])
        self.assertEqual([sha for sha, _ in planned.records[0].commits], [own, foreign, fast])
        # The fast track names List 13, so it is foreign to L12 too.
        self.assertEqual((planned.foreign, planned.fast_tracks), ((foreign, fast), (fast,)))
        self.assertIn("names no List item", by_commit[plain].refused)
        report = merge_records.backfill_report(rehearsal, write=False)
        self.assertIn(f"foreign: {foreign[:10]} {fast[:10]}\tfast-track: {fast[:10]}", report[[row.delivery.commit for row in rehearsal].index(merge)])
        self.assertEqual(report[-1], "3 delivery(s) with no record: would save 2 record(s); 1 refused; "
                         + "1 with foreign or fast-track commits")
        written = merge_records.backfill(self.repo, "2000-01-01", write=True, branch="main")
        self.assertEqual(sorted((record.item, record.merge) for record in merge_records.records()), [("L12", merge), ("L13", fast)])
        self.assertEqual(written, rehearsal)
        self.assertEqual([row.delivery.commit for row in merge_records.backfill(self.repo, "2000-01-01", write=False,
                                                                               branch="main")], [plain])

    def test_a_tool_subject_is_a_tool_commit_only_on_the_files_of_its_tool(self) -> None:
        _ = self.commit("docs/plans/example.md", "production(example): record the phase")
        code = self.commit("scripts/example.py", "production(example): fix the gate")
        loose = self.commit("models.conf", "add the models file")
        _ = self.git("mv", "models.conf", "config/models.conf")
        _ = self.git("commit", "-q", "-m", "config(models): move the models file")
        moved = self.git("rev-parse", "HEAD")
        found = merge_records.count(self.repo, "2000-01-01", branch="main")
        self.assertEqual(found.tools, 1)
        self.assertEqual({row.commit for row in found.missing}, {code, loose, moved})

    def test_the_count_names_a_change_not_on_its_item_and_an_entry_not_on_main(self) -> None:
        source, merge = self.unit_merge("work for List 12")
        _ = merge_records.record_delivery(self.repo, DeliveryKind.MERGE, source, f"{merge}^1", merge, "main")
        absent = merge_records.count(self.repo, "2000-01-01", branch="main", published=set())
        self.assertEqual(([row.item for row in absent.not_added], absent.bad()), (["L12"], 1))
        self.assertIn("a change is not added to its item: L12", "\n".join(merge_records.report(absent)))
        published = {("L12", merge[:change_review.SHORT])}
        with mock.patch.object(change_review, "on_main", return_value=True):
            added = merge_records.count(self.repo, "2000-01-01", branch="main", published=published, wait=timedelta(0))
        self.assertEqual((added.not_added, added.off_main), ((), ()))
        with mock.patch.object(change_review, "on_main", return_value=False):
            late = merge_records.count(self.repo, "2000-01-01", branch="main", published=published, wait=timedelta(0))
        self.assertEqual([row.item for row in late.off_main], ["L12"])
        self.assertIn("a change is on its item but not on main: L12", "\n".join(merge_records.report(late)))

    def test_a_tune_subject_on_code_is_a_delivery(self) -> None:
        sham = self.commit("scripts/tool.py", "tune(build): lanes 1 -> 0")
        found = merge_records.count(self.repo, "2000-01-01", branch="main")
        self.assertEqual(([row.commit for row in found.missing], found.tunes), ([sham], 1))

    def newer_main_merge(self, sync_subject: str) -> tuple[str, str, str, str]:
        """A unit branch that merged a newer main than the merge branch holds: (fast track, own commit, source, merge)."""
        _ = self.git("checkout", "-q", "-B", "unit", "main")
        _ = self.git("checkout", "-q", "main")
        fast = self.commit("fast.txt", "fast-track(alpha): fix\n\nChange-Review-Item: L13")
        _ = self.git("update-ref", "refs/remotes/origin/main", fast)
        _ = self.git("reset", "-q", "--hard", "HEAD^")
        _ = self.git("checkout", "-q", "unit")
        own = self.commit("unit.txt", "unit work for List 12")
        _ = self.git("merge", "-q", "--no-ff", "-m", sync_subject, fast)
        source = self.git("rev-parse", "HEAD")
        _ = self.git("checkout", "-q", "main")
        _ = self.git("merge", "-q", "--no-ff", "-m", f"Merge alpha phase 2 ({source[:7]}) into main", source)
        return fast, own, source, self.git("rev-parse", "HEAD")

    def test_a_unit_branch_that_merged_a_newer_main_records_only_its_own_commits(self) -> None:
        for subject in ("Merge remote-tracking branch 'origin/main' into unit", "bring the unit up to date"):
            with self.subTest(subject=subject):
                _ = self.git("reset", "-q", "--hard", self.git("rev-list", "--max-parents=0", "HEAD"))
                _, own, source, merge = self.newer_main_merge(subject)
                saved, = merge_records.record_delivery(self.repo, DeliveryKind.MERGE, source, f"{merge}^1", merge, "main")
                self.assertEqual((saved.item, [sha for sha, _ in saved.commits]), ("L12", [own]))

    def test_a_record_written_after_main_holds_the_merge_lists_the_same_commits(self) -> None:
        fast, own, source, merge = self.newer_main_merge("Merge remote-tracking branch 'origin/main' into unit")
        _ = merge_records.record_delivery(self.repo, DeliveryKind.FAST_TRACK, fast, f"{fast}^1", fast, "main")
        saved, = merge_records.record_delivery(self.repo, DeliveryKind.MERGE, source, f"{merge}^1", merge, "main")
        delivery_store.record_path(source, saved.item).unlink()
        _ = self.git("update-ref", "refs/remotes/origin/main", merge)
        again, = merge_records.record_delivery(self.repo, DeliveryKind.MERGE, source, f"{merge}^1", merge, "main")
        self.assertEqual(([sha for sha, _ in again.commits], again.item), ([own], "L12"))

    def test_a_resume_after_main_holds_the_merge_keeps_the_record_byte_for_byte(self) -> None:
        for phase, subject in (("l12", "work"), ("2", "work for List 12")):
            with self.subTest(phase=phase):
                _ = self.git("checkout", "-q", "main")
                source, merge = self.unit_merge(subject, phase=phase)
                saved, = merge_records.record_delivery(self.repo, DeliveryKind.MERGE, source, f"{merge}^1", merge, "main",
                                                       phase=phase)
                before = delivery_store.record_path(source, saved.item).read_bytes()
                _ = self.git("update-ref", "refs/remotes/origin/main", merge)
                again = merge_records.record_delivery(self.repo, DeliveryKind.MERGE, source, f"{merge}^1", merge, "main",
                                                      phase="repair")
                self.assertEqual(again, (saved,))
                self.assertEqual(delivery_store.record_path(source, saved.item).read_bytes(), before)

    def test_a_retry_keeps_the_confirmed_reviewer(self) -> None:
        source, merge = self.unit_merge("tooling for List 14\n\nChange-Review: none — test runner only")
        _ = merge_records.record_delivery(self.repo, DeliveryKind.MERGE, source, f"{merge}^1", merge, "main")
        _ = merge_records.confirm_no_visible_change(source, "L14", "test runner only", "astra")
        again, = merge_records.record_delivery(self.repo, DeliveryKind.MERGE, source, f"{merge}^1", merge, "main")
        self.assertEqual(again.no_visible_change, merge_records.NoVisibleChange("test runner only", "astra"))

    def test_no_visible_change_waits_for_its_reviewer(self) -> None:
        source, merge = self.unit_merge("tooling for List 14\n\nChange-Review: none — test runner only")
        saved = merge_records.record_delivery(self.repo, DeliveryKind.MERGE, source, f"{merge}^1", merge, "main")
        self.assertEqual(saved[0].no_visible_change, merge_records.NoVisibleChange("test runner only"))
        waiting = merge_records.count(self.repo, "2000-01-01", branch="main")
        self.assertEqual(len(waiting.unresolved), 1)
        _ = merge_records.confirm_no_visible_change(source, "L14", "test runner only", "astra")
        done = merge_records.count(self.repo, "2000-01-01", branch="main")
        self.assertEqual((done.no_visible, done.bad()), (1, 0))

    def test_a_merge_with_no_review_line_gets_an_entry_from_its_record(self) -> None:
        source, merge = self.unit_merge("work for List 12")
        _ = merge_records.record_delivery(self.repo, DeliveryKind.MERGE, source, f"{merge}^1", merge, "main")
        carrier = change_review.Commit(source, "work for List 12", "work for List 12\n", ("2.txt",), 0)
        found, = change_review.record_commits(merge, [carrier])
        line = found.message.splitlines()[-1]
        self.assertEqual(line, "Change-Review: A change to this item came with no check steps: work for List 12 | "
                               + "Ask the item's team for check steps | The change in the summary above | item L12 | "
                               + change_review.RECORD_CELL)

    def test_a_row_with_the_earlier_check_words_stays_a_row_that_a_merge_added(self) -> None:
        """List 2607: the rows added before Dec 10 keep their words and still count as added by the merge."""
        self.assertTrue(change_review.record_entry("Read the merged commits; the merge gave no check steps. You see: x",
                                                   hidden=False))
        self.assertTrue(change_review.record_entry("Ask the item's team for check steps. You see: x", hidden=False))
        self.assertFalse(change_review.record_entry("Nothing to check. You see: x", hidden=False))

    def _two_recorded_merges(self) -> tuple[str, str]:
        """One merge with a Visible line (L12) and one with none (L13)."""
        seen_source, seen = self.unit_merge("work for List 12\n\nChange-Review: Clear numbers | Open the page | Plain numbers",
                                            phase="l12")
        _ = merge_records.record_delivery(self.repo, DeliveryKind.MERGE, seen_source, f"{seen}^1", seen, "main", phase="l12")
        plain_source, plain = self.unit_merge("work for List 13", phase="l13")
        _ = merge_records.record_delivery(self.repo, DeliveryKind.MERGE, plain_source, f"{plain}^1", plain, "main", phase="l13")
        return seen, plain

    def _row(self, item: str, merge: str, row: str) -> change_review.WrittenReviewRow:
        return change_review.WrittenReviewRow(self.root / "list.md", f"| {row} | words | item {item} | {merge[:8]} |")

    def test_the_entry_rehearsal_names_each_missing_entry_and_writes_nothing(self) -> None:
        """List 2649: a record with a Visible line gets an open row; the other goes to Reviewed."""
        seen, plain = self._two_recorded_merges()
        with (mock.patch.object(change_review, "entry_keys", return_value=set()),
              mock.patch.object(change_review, "list_ready_rows") as add):
            lines = merge_records.add_entries(self.repo, self.root, "2000-01-01", write=False, branch="main")
        add.assert_not_called()
        self.assertEqual([line.split("\t")[:3] for line in lines[:-1]],
                         [["open", "L12", seen[:10]], ["reviewed", "L13", plain[:10]]])
        self.assertEqual(lines[-1], "2 entry(s) not added: would add 1 open row(s) and 1 Reviewed row(s) "
                                    + f"({merge_records.EARLIER_VERDICT})")

    def test_the_entry_write_closes_only_the_rows_with_no_visible_line(self) -> None:
        seen, plain = self._two_recorded_merges()
        written = [self._row("L12", seen, "C1"), self._row("L13", plain, "C2")]
        with (mock.patch.object(change_review, "entry_keys", return_value=set()),
              mock.patch.object(change_review, "list_ready_rows", return_value=written) as add,
              mock.patch.object(change_review, "record_verdict") as verdict):
            lines = merge_records.add_entries(self.repo, self.root, "2000-01-01", write=True, branch="main")
        selection = cast(change_review.AddBeforePush, add.call_args.kwargs["selection"])
        self.assertEqual(selection.merges, (seen, plain))
        verdict.assert_called_once_with(self.root / "list.md", "C2", merge_records.EARLIER_VERDICT,
                                        change_review.now().date(), self.root)
        self.assertEqual(lines[-1], "2 entry(s) not added: added 1 open row(s) and 1 Reviewed row(s) "
                                    + f"({merge_records.EARLIER_VERDICT})")

    def test_a_second_entry_run_adds_no_row(self) -> None:
        seen, plain = self._two_recorded_merges()
        have = {("L12", seen[:8]), ("L13", plain[:8])}
        with (mock.patch.object(change_review, "entry_keys", return_value=have),
              mock.patch.object(change_review, "list_ready_rows") as add):
            lines = merge_records.add_entries(self.repo, self.root, "2000-01-01", write=True, branch="main")
        add.assert_not_called()
        self.assertEqual(lines, [f"0 entry(s) not added: added 0 open row(s) and 0 Reviewed row(s) ({merge_records.EARLIER_VERDICT})"])

    def test_a_confirmed_hidden_entry_closes_as_reviewed(self) -> None:
        source, merge = self.unit_merge("runner work\n\nChange-Review: none — test runner only", phase="l14")
        _ = merge_records.record_delivery(self.repo, DeliveryKind.MERGE, source, f"{merge}^1", merge, "main", phase="l14")
        _ = merge_records.confirm_no_visible_change(source, "L14", "test runner only", "astra")
        rows = [f"| C7 | {delivery_store.NO_VISIBLE_CHANGE}: test runner only | {delivery_store.HIDDEN_CHECK} | L14 |",
                "| C8 | Clear numbers | Open the page | L15 |"]
        with mock.patch.object(change_review, "record_verdict") as verdict:
            change_review.close_confirmed_hidden(self.root / "list.md", rows, merge, self.root, date(2026, 12, 9))
        verdict.assert_called_once_with(self.root / "list.md", "C7",
                                        f"works: {delivery_store.NO_VISIBLE_CHANGE}, confirmed by astra",
                                        date(2026, 12, 9), self.root)

    def test_a_main_push_with_an_unrecorded_delivery_is_refused(self) -> None:
        old = self.git("rev-parse", "HEAD")
        source, merge = self.unit_merge("work for List 12")
        url = "git@example.invalid:owner/repo"
        update = [f"refs/heads/main {merge} refs/heads/main {old}"]
        missing = merge_records.unrecorded_pushes(self.repo, url, update)
        self.assertEqual([row.commit for row in missing], [merge])
        self.assertEqual(merge_records.unrecorded_pushes(self.repo, str(self.root / "origin"), update), [])
        self.assertEqual(merge_records.unrecorded_pushes(self.repo, url, [f"refs/heads/x {merge} refs/heads/x {old}"]), [])
        _ = merge_records.record_delivery(self.repo, DeliveryKind.MERGE, source, f"{merge}^1", merge, "main")
        self.assertEqual(merge_records.unrecorded_pushes(self.repo, url, update), [])

    def test_the_push_hook_records_a_revert_that_names_its_item(self) -> None:
        old = self.git("rev-parse", "HEAD")
        revert = self.commit("revert.txt", "Revert the alpha merge (List 12)")
        bare = self.commit("bare.txt", "fix a typo")
        missing = merge_records.unrecorded_pushes(self.repo, "git@example.invalid:o/r", [f"refs/heads/main {bare} refs/heads/main {old}"])
        self.assertEqual([row.commit for row in merge_records.record_missing(self.repo, missing)], [bare])
        record, = merge_records.records()
        self.assertEqual((record.kind, record.item, record.merge), (DeliveryKind.REVERT, "L12", revert))

    def test_a_main_push_adds_the_missing_entries_for_the_calling_showrunner(self) -> None:
        """Opus read point 9: the hook adds the rows; with no calling showrunner it refuses with the fix command."""
        tip = "a" * 40
        update = [f"refs/heads/main {tip} refs/heads/main {'b' * 40}"]
        url = "git@example.invalid:o/r"
        doc = self.root / "production.md"
        with (mock.patch.object(change_review, "recorded_merges", return_value=[tip]),
              mock.patch.object(change_review, "unadded_merges", return_value=[tip]),
              mock.patch.object(change_review, "add_changes", return_value=[]) as add):
            with (mock.patch.object(staff, "runtime_id", return_value="session-1") as caller,
                  mock.patch.object(showrunners, "production_of", return_value=doc)):
                self.assertEqual(merge_records.add_pushed_changes(self.repo, url, update), [])
            # Opus read tip 2c, point 4: the hook asks for a proved caller, never an exported Codex thread id.
            caller.assert_called_once_with(proved=True)
            add.assert_called_once_with(self.repo, doc, "main", tip)
            with mock.patch.object(staff, "runtime_id", return_value=""):
                refused = merge_records.add_pushed_changes(self.repo, url, update)
            self.assertEqual(add.call_count, 1)
            self.assertIn(f"  {tip[:10]}", refused)
            self.assertIn(f"change_review.py add-changes --repo {self.repo} --production <name> --merged {tip}", refused[-1])
            self.assertEqual(merge_records.add_pushed_changes(self.repo, str(self.root / "origin"), update), [])
        with (mock.patch.object(change_review, "recorded_merges", return_value=[tip]),
              mock.patch.object(staff, "runtime_id", return_value=""),
              mock.patch.object(change_review, "unadded_merges", side_effect=change_review.ChangeReviewError("fetch failed"))):
            self.assertEqual(merge_records.add_pushed_changes(self.repo, url, update), ["pre-push: main refused: fetch failed"])
        # List 2607 tip 4: a hung git step stops at its time limit, so the push stops and frees the main push lock.
        # The time limit stops the real git step, and the step gives a refusal, not a traceback.
        with (mock.patch.object(change_review, "git_step_timeout", return_value=300.0),
              mock.patch.object(subprocess, "run", side_effect=subprocess.TimeoutExpired(["git"], 300))):
            refused, = merge_records.add_pushed_changes(self.repo, url, update)
            self.assertIn("pre-push: main refused: git -C", refused)
            self.assertIn("no answer after 300 s", refused)

    def test_a_proved_caller_ignores_an_exported_codex_thread_id(self) -> None:
        """Opus read tip 2c, point 4: any process can export CODEX_THREAD_ID, so the proved caller skips it."""
        def native(value: str) -> str:
            return f"native-{value}"

        with mock.patch.dict(os.environ, {"CODEX_THREAD_ID": "thread-exported-by-anyone"}), \
                mock.patch.object(staff, "native_id", side_effect=native):
            self.assertEqual(staff.runtime_id(), "native-thread-exported-by-anyone")
            self.assertNotIn("thread-exported-by-anyone", staff.runtime_id(proved=True))

    def test_the_merge_checkpoint_fetch_takes_main_with_the_merge_branch(self) -> None:
        from types import SimpleNamespace

        from scripts.production import merge_checkpoint
        from scripts.production.production_doc import ProductionDocument

        done = subprocess.CompletedProcess[str]([], 0, "abc\n", "")
        production = cast(ProductionDocument, cast(object, SimpleNamespace(merge_branch="linus", checkout=self.repo)))
        with mock.patch.object(merge_checkpoint, "git", return_value=done) as git:
            _ = merge_checkpoint.fetch_gate_base(production, "batch")
        fetch = cast(tuple[str, ...], git.call_args_list[0].args)
        self.assertIn("+refs/heads/main:refs/remotes/origin/main", fetch)
        self.assertIn("+refs/heads/linus:refs/remotes/origin/linus", fetch)

    def test_a_record_that_cannot_be_written_stops_the_merge(self) -> None:
        source, merge = self.unit_merge("work for List 12")
        _ = (self.root / "history").write_text("not a folder", encoding="utf-8")
        with self.assertRaisesRegex(MergeRecordRefused, "the delivery record was not written"):
            _ = merge_records.record_delivery(self.repo, DeliveryKind.MERGE, source, f"{merge}^1", merge, "main")


if __name__ == "__main__":
    _ = unittest.main()
