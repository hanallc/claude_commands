"""Tests for the delivery records that every merge writes before main moves (List 2607)."""

from __future__ import annotations

import json
import os
import subprocess
import tempfile
import unittest
from contextlib import redirect_stderr
from dataclasses import replace
from datetime import UTC, date, datetime, timedelta, tzinfo
from io import StringIO
from pathlib import Path
from typing import cast, override
from unittest import mock

from scripts.production import change_review, delivery_store, merge_records, the_list
from scripts.production.merge_records import DeliveryKind, MergeRecordRefused


class _FixedClock(datetime):
    """A clock that reads one moment each time, so two plans of the same delivery give the same record."""

    @classmethod
    @override
    def now(cls, tz: tzinfo | None = None) -> datetime:
        return datetime(2026, 12, 10, 3, 52, 19, tzinfo=tz or UTC)

class _Listed(dict[str, object]):
    """A List that holds every item except the absent ones."""

    absent: frozenset[str] = frozenset({"L99999"})

    @override
    def __contains__(self, key: object) -> bool:
        return key not in self.absent

    def __bool__(self) -> bool:
        return True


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

    def test_the_request_item_is_a_checked_fallback(self) -> None:
        source, merge = self.unit_merge("work for List 9\n\nChange-Review-Item: L5")
        base = f"{merge}^1"
        self.assertEqual(merge_records.delivery_items(self.repo, DeliveryKind.MERGE, source, base, phase="2",
                                                      list_item="L5"), ("L5",))
        saved = merge_records.record_delivery(self.repo, DeliveryKind.MERGE, source, base, merge, "main",
                                              phase="2", list_item="L5")
        self.assertEqual(tuple(record.item for record in saved), ("L5",))
        plain, plain_merge = self.unit_merge("plain work", phase="3")
        plain_base = f"{plain_merge}^1"
        self.assertEqual(merge_records.delivery_items(self.repo, DeliveryKind.MERGE, plain, plain_base,
                                                      list_item="L6"), ("L6",))
        with self.assertRaisesRegex(MergeRecordRefused, "names L9, but --list-item is L6; send it again with one item"):
            _ = merge_records.delivery_items(self.repo, DeliveryKind.MERGE, plain, plain_base,
                                             subject="Deliver List 9", list_item="L6")
        with self.assertRaisesRegex(MergeRecordRefused, "names L99999, which is not on the List"):
            _ = merge_records.delivery_items(self.repo, DeliveryKind.MERGE, plain, plain_base,
                                             list_item="L99999")

    def test_a_date_limit_starts_at_the_start_of_the_day(self) -> None:
        """List 2649: git reads a bare date at the present time of day, so a commit early today was left out."""
        today = date.today().isoformat()
        with mock.patch.dict(os.environ, {"GIT_COMMITTER_DATE": f"{today}T00:00:01"}):
            early = self.commit("early.txt", "fix(alpha): early work")
        self.assertIn(early, [delivery.commit for delivery in merge_records.deliveries(self.repo, today, "main")])

    def test_the_phase_record_names_the_item_first(self) -> None:
        self.assertEqual(merge_records.resolve_items("l2607", ["Change-Review-Item: L5"], ["List 9"]), ("L2607",))

    def test_an_item_named_phase_does_not_hide_a_different_trailer_on_the_delivered_commit(self) -> None:
        source, merge = self.unit_merge("work\n\nChange-Review-Item: L9", phase="l6")
        with self.assertRaisesRegex(MergeRecordRefused, "names L9, but its phase l6 names L6"):
            _ = merge_records.delivery_items(self.repo, DeliveryKind.MERGE, source, f"{merge}^1", phase="l6",
                                             list_item="L6")
        # A carried ancestor that names another item keeps the phase item.
        _ = self.git("checkout", "-q", "unit-l6")
        tip = self.commit("l6-tip.txt", "more work\n\nChange-Review-Item: L6")
        _ = self.git("checkout", "-q", "main")
        self.assertEqual(merge_records.delivery_items(self.repo, DeliveryKind.MERGE, tip, f"{merge}^1", phase="l6"),
                         ("L6",))

    def test_an_item_named_phase_does_not_hide_a_different_trailer_on_a_delivered_merge_commit(self) -> None:
        # astra round 2 P1-4 (List 2467): the incoming list has no merge commits, so the check reads the commit itself.
        base = self.git("rev-parse", "HEAD")
        _ = self.git("checkout", "-q", "-b", "unit-l6")
        _ = self.commit("l6.txt", "work")
        _ = self.git("checkout", "-q", "-b", "side", base)
        _ = self.commit("side.txt", "side work")
        _ = self.git("checkout", "-q", "unit-l6")
        _ = self.git("merge", "-q", "--no-ff", "-m", "checkpoint(l6): phase l6\n\nChange-Review-Item: L9", "side")
        source = self.git("rev-parse", "HEAD")
        _ = self.git("checkout", "-q", "main")
        with self.assertRaisesRegex(MergeRecordRefused, "names L9, but its phase l6 names L6"):
            _ = merge_records.delivery_items(self.repo, DeliveryKind.MERGE, source, base, phase="l6", list_item="L6")

    def test_the_delivery_record_uses_the_checked_items_and_does_not_resolve_again(self) -> None:
        # A group checks the items of a row once. A later merge can carry an ancestor that names another item.
        source, merge = self.unit_merge("work for List 9\n\nChange-Review-Item: L5")
        saved = merge_records.record_delivery(self.repo, DeliveryKind.MERGE, source, f"{merge}^1", merge, "main",
                                              items=("L6",))
        self.assertEqual(tuple(record.item for record in saved), ("L6",))

    def joining_row(self) -> tuple[str, str, str]:
        """A row whose own work names L7. It joined a row for L5, which main has, and a row for L6, which waits.

        Return the row, the main commit that has the L5 row, and the waiting commit.
        """
        _ = self.git("checkout", "-q", "-b", "on-main")
        landed = self.commit("landed.txt", "work of the first row\n\nChange-Review-Item: L5")
        _ = self.git("checkout", "-q", "-b", "in-line", "main")
        waiting = self.commit("waiting.txt", "work of the second row\n\nChange-Review-Item: L6")
        _ = self.git("checkout", "-q", "-b", "row", "main")
        _ = self.git("merge", "-q", "--no-ff", "-m", "Join the first row", landed)
        _ = self.git("merge", "-q", "--no-ff", "-m", "Join the second row", waiting)
        source = self.commit("own.txt", "own work\n\nChange-Review-Item: L7")
        _ = self.git("checkout", "-q", "main")
        _ = self.git("merge", "-q", "--no-ff", "-m", "Merge alpha phase 1 into main", landed)
        return source, self.git("rev-parse", "HEAD"), waiting

    def test_a_row_drops_the_item_of_a_joined_commit_that_main_has(self) -> None:
        # Dec 24: a row with --list-item L1103 wrote 16 change rows on the items of the rows that it joined.
        source, base, _ = self.joining_row()
        saved = ("L5", "L6", "L7")
        before = f"{base}^1"
        self.assertEqual(merge_records.delivery_items(self.repo, DeliveryKind.MERGE, source, before, list_item="L7"), saved)
        self.assertEqual(merge_records.own_items(self.repo, source, before, saved, list_item="L7"), saved)
        self.assertEqual(merge_records.own_items(self.repo, source, base, saved, list_item="L7"), ("L6", "L7"))

    def test_a_row_drops_the_item_of_a_joined_commit_with_its_own_row_in_the_line(self) -> None:
        source, base, waiting = self.joining_row()
        # The line holds the row itself, a joined row and a row of another repository.
        self.assertEqual(merge_records.own_items(self.repo, source, base, ("L5", "L6", "L7"), list_item="L7",
                                                 queued=(source, waiting, "f" * 40)), ("L7",))

    def test_the_request_item_stays_when_only_a_joined_row_names_it(self) -> None:
        source, base, waiting = self.joining_row()
        self.assertEqual(merge_records.own_items(self.repo, source, base, ("L5", "L6", "L7"), list_item="L6",
                                                 queued=(waiting,)), ("L6", "L7"))

    def test_all_saved_items_stay_only_without_a_request_item_and_a_named_item(self) -> None:
        source, base, waiting = self.joining_row()
        saved = ("L8", "L9")
        self.assertEqual(merge_records.own_items(self.repo, source, base, saved, queued=(waiting,)), saved)
        self.assertEqual(merge_records.own_items(self.repo, source, base, saved, list_item="L8", queued=(waiting,)), ("L8",))

    def test_the_own_items_stay_the_same_after_the_merge_and_a_later_merge(self) -> None:
        source, base, waiting = self.joining_row()

        def own() -> tuple[str, ...]:
            return merge_records.own_items(self.repo, source, base, ("L5", "L6", "L7"), merge=merge, queued=(waiting,))

        _ = self.git("merge", "-q", "--no-ff", "-m", "Merge alpha phase 2 into main", source)
        merge = self.git("rev-parse", "HEAD")
        _ = self.git("update-ref", "refs/remotes/origin/main", merge)
        self.assertEqual(own(), ("L7",))
        # A later merge with a record holds this merge.
        later, later_merge = self.unit_merge("later work\n\nChange-Review-Item: L8", phase="3")
        _ = self.git("update-ref", "refs/remotes/origin/main", later_merge)
        record, = merge_records.record_delivery(self.repo, DeliveryKind.MERGE, later, f"{later_merge}^1", later_merge, "main")
        self.assertEqual(own(), ("L7",))
        # The merge of a record can be absent from this repository.
        delivery_store.save(replace(record, source="e" * 40, merge="f" * 40))
        self.assertEqual(own(), ("L7",))

    def test_the_row_of_each_item_names_only_the_commits_of_that_item(self) -> None:
        # Dec 24: a row with no check steps showed the titles of all commits of its merge.
        _ = self.git("checkout", "-q", "-b", "unit")
        _ = self.commit("a.txt", "first part\n\nChange-Review-Item: L5")
        _ = self.commit("b.txt", "second part for List 6")
        source = self.commit("c.txt", "shared part")
        _ = self.git("checkout", "-q", "main")
        _ = self.git("merge", "-q", "--no-ff", "-m", "Merge alpha phase 2 into main", source)
        merge = self.git("rev-parse", "HEAD")
        saved = merge_records.record_delivery(self.repo, DeliveryKind.MERGE, source, f"{merge}^1", merge, "main",
                                              items=("L5", "L6", "L7"))
        messages = {commit.sha: commit.message for commit in change_review.merge_commits(self.repo, merge)}
        self.assertEqual({record.item: record.summary(messages).partition(": ")[2] for record in saved},
                         {"L5": "first part", "L6": "second part for List 6", "L7": "shared part"})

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
                self.assertRaisesRegex(MergeRecordRefused, "the List reads as empty; nothing was pushed") as refused:
            _ = merge_records.record_delivery(self.repo, DeliveryKind.MERGE, source, f"{merge}^1", merge, "main")
        self.assertEqual(merge_records.records(), [])
        # An empty List is a read fault: the group stays held and returns no row.
        self.assertNotIsInstance(refused.exception, merge_records.DeliveryInputRefused)
        self.assertEqual(merge_records.saved_merge_input_refusal(str(refused.exception)), "")

    def test_a_saved_input_refusal_names_its_commit(self) -> None:
        _ = self.git("checkout", "-q", "-b", "unit")
        source = self.commit("a.txt", "plain work")
        with self.assertRaises(merge_records.DeliveryInputRefused) as unnamed:
            _ = merge_records.delivery_items(self.repo, DeliveryKind.MERGE, source, "main", phase="2")
        named, merge = self.unit_merge("work for List 99999", phase="3")
        with self.assertRaises(merge_records.DeliveryInputRefused) as unlisted:
            _ = merge_records.delivery_items(self.repo, DeliveryKind.MERGE, named, f"{merge}^1", phase="3")
        self.assertEqual(merge_records.saved_merge_input_refusal(str(unnamed.exception)), source[:10])
        self.assertEqual(merge_records.saved_merge_input_refusal(str(unlisted.exception)), named[:10])
        self.assertEqual(merge_records.saved_merge_input_refusal(f"merge {source[:10]}: the List cannot be read (x); "
                                                                 + "nothing was pushed"), "")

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
        # One clock for the rehearsal and the write: a second boundary between them changes no record (load red 12-10).
        _ = cast(object, self.enterContext(mock.patch.object(merge_records, "datetime", _FixedClock)))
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

        def without_times(rows: list[merge_records.Backfill]) -> list[merge_records.Backfill]:
            return [replace(row, records=tuple(replace(record, made_at="") for record in row.records)) for row in rows]

        self.assertEqual(without_times(written), without_times(rehearsal))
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
                with (mock.patch.object(the_list, "change_item_records") as listed,
                      mock.patch.object(merge_records, "save") as save):
                    again = merge_records.record_delivery(self.repo, DeliveryKind.MERGE, source, f"{merge}^1", merge,
                                                          "main", phase="repair")
                listed.assert_not_called()
                save.assert_not_called()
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

    def test_count_and_add_entries_name_the_same_unrecorded_change(self) -> None:
        """List 2607: a delivery with no record needs an entry only for a visible change; both tools use one rule."""
        _, quiet = self.unit_merge("docs for List 12\n\nChange-Review: none — documents only", phase="l12")
        _, shown = self.unit_merge("work for List 13\n\nChange-Review: A new card | open the page | the card",
                                   phase="l13")
        result = merge_records.count(self.repo, "2000-01-01", branch="main", published=set())
        named = {delivery.commit: merge_records.unchecked(self.repo, delivery, set()) for delivery in result.missing}
        self.assertEqual(named, {quiet: (), shown: ("L13",)})
        self.assertEqual([(record.item, record.merge) for record in merge_records._unrecorded(self.repo, "2000-01-01", "main")],  # pyright: ignore[reportPrivateUsage]
                         [("L13", shown)])
        self.assertEqual(merge_records.unchecked(self.repo, result.missing[-1], {("L13", shown[:change_review.SHORT])}), ())

    def test_a_second_count_reads_the_kept_walk_and_asks_git_only_for_new_merges(self) -> None:
        """List 2607: what a merge brought never changes, so each push asks git only about its new merges."""
        _, first = self.unit_merge("work for List 12\n\nChange-Review: none — documents only", phase="l12")
        before = merge_records.count(self.repo, "2000-01-01", branch="main")
        saved = cast(dict[str, object], json.loads(merge_records._Walk.path().read_text(encoding="utf-8")))  # pyright: ignore[reportPrivateUsage]
        self.assertIn(first, cast(dict[str, object], saved["brought"]))
        _, second = self.unit_merge("work for List 13\n\nChange-Review: none — documents only", phase="l13")
        real = merge_records._git  # pyright: ignore[reportPrivateUsage]
        asked: list[str] = []

        def git(repo: Path, *arguments: str) -> str:
            if arguments[0] == "rev-list":
                asked.append(arguments[1])
            return real(repo, *arguments)

        with mock.patch.object(merge_records, "_git", side_effect=git):
            after = merge_records.count(self.repo, "2000-01-01", branch="main")
        self.assertEqual(asked, [self.git("rev-parse", f"{second}^2")])
        self.assertEqual(len(after.missing), len(before.missing) + 1)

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
        for record in delivery_store.records():
            delivery_store.save(replace(record, backfilled=True))
        return seen, plain

    def test_the_entry_rehearsal_runs_the_write_on_copies_of_the_lists(self) -> None:
        """List 2649: the rehearsal runs the same write; it names each entry that the write would not add."""
        seen, plain = self._two_recorded_merges()
        with (mock.patch.object(change_review, "lists_directory", return_value=self.root),
              mock.patch.object(change_review, "entry_keys", return_value=set()),
              mock.patch.object(change_review, "list_ready_rows", return_value=[]) as add):
            added = merge_records.add_entries(self.repo, self.root, "2000-01-01", write=False, branch="main")
        self.assertIsInstance(cast(object, add.call_args.kwargs["rehearsal"]), change_review.ListRehearsal)
        source = self.git("rev-parse", f"{seen}^2")
        self.assertEqual(add.call_args.kwargs["selection"], change_review.AddBeforePush((seen, plain), ((seen, "L12", source),)))
        self.assertEqual(added.lines, [
            f"2 entry(s) not added: would add 0 row(s); would fill 0 row(s); a write would close 0 row(s) as "
            + f"{merge_records.EARLIER_VERDICT}: none",
            f"2 entry(s) still not on their item: L12 {seen[:10]}, L13 {plain[:10]}"])

    def test_the_entry_write_names_each_entry_that_is_still_missing(self) -> None:
        """List 2649: the write reports only rows it wrote, and names each wanted row that is not written."""
        seen, plain = self._two_recorded_merges()
        with (mock.patch.object(change_review, "lists_directory", return_value=self.root),
              mock.patch.object(change_review, "entry_keys", return_value=set()),
              mock.patch.object(change_review, "unfilled_entries", return_value=set()),
              mock.patch.object(change_review, "list_ready_rows", return_value=[]),
              mock.patch.object(change_review, "close_backfilled_entries", return_value=[])):
            added = merge_records.add_entries(self.repo, self.root, "2000-01-01", write=True, branch="main")
        self.assertEqual(added.missing, (f"L12 {seen[:10]}", f"L13 {plain[:10]}"))
        self.assertTrue(added.lines[0].startswith("2 entry(s) not added: added 0 row(s); filled 0 row(s); closed 0 row(s)"),
                        added.lines)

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

    @staticmethod
    def add_record(item: str, subject: str) -> None:
        delivery_store.save(delivery_store.DeliveryRecord(
            "a" * 40, item, DeliveryKind.MERGE, "b" * 40, "main", (("a" * 40, subject),), ("One — line",),
            delivery_store.NoVisibleChange("test runner only", "astra"), "2026-12-09T00:00:00Z"))

    @staticmethod
    def restarted_records() -> tuple[list[delivery_store.DeliveryRecord], set[str], str]:
        """Clear the memory as a restart does. Give the records, the record files that were opened, and the errors."""
        opened: set[str] = set()
        read_text = Path.read_text

        def read(path: Path, encoding: str | None = None) -> str:
            if path.parent == delivery_store.folder():
                opened.add(path.name)
            return read_text(path, encoding=encoding)

        never_read = delivery_store._ReadFolder(Path(), 0, {})  # pyright: ignore[reportPrivateUsage]
        with (mock.patch.object(delivery_store, "_last_read", never_read), redirect_stderr(StringIO()) as errors,
              mock.patch.object(Path, "read_text", autospec=True, side_effect=read)):
            return delivery_store.records(), opened, errors.getvalue()

    def test_only_new_and_changed_record_files_are_read(self) -> None:
        for item in ("L12", "L13", "L14"):
            self.add_record(item, "first")
        bad = delivery_store.folder() / "L15-bad.json"
        _ = bad.write_text("{}", encoding="utf-8")
        with redirect_stderr(StringIO()):
            full = delivery_store.records()
        self.assertEqual([record.item for record in full], ["L12", "L13", "L14"])
        delivery_store.save_read_files()
        records, opened, errors = self.restarted_records()
        self.assertEqual((records, opened), (full, {bad.name}))
        self.assertIn(f"{bad}: unreadable", errors)

        bad.unlink()
        self.add_record("L11", "new")
        self.add_record("L13", "changed")
        delivery_store.record_path("a" * 40, "L14").unlink()
        records, opened, _ = self.restarted_records()
        self.assertEqual([(record.item, record.commits[0][1]) for record in records],
                         [("L11", "new"), ("L12", "first"), ("L13", "changed")])
        self.assertEqual(opened, {delivery_store.record_path("a" * 40, item).name for item in ("L11", "L13")})
        # The process that read the old folder also opens only these two files.
        with mock.patch.object(delivery_store, "_decoded", side_effect=delivery_store._decoded) as decoded:  # pyright: ignore[reportPrivateUsage]
            self.assertEqual(delivery_store.records(), records)
        self.assertEqual(decoded.call_count, 2)

    def test_an_unusable_file_of_saved_records_gives_a_full_read(self) -> None:
        for item in ("L12", "L13"):
            self.add_record(item, "first")
        full = delivery_store.records()
        delivery_store.save_read_files()
        saved = delivery_store.folder().with_name("delivery_records.json")
        complete = saved.read_text(encoding="utf-8")
        names = {delivery_store.record_path("a" * 40, item).name for item in ("L12", "L13")}
        changed = cast(dict[str, dict[str, dict[str, list[object]]]], json.loads(complete))
        damaged = changed["folders"][str(delivery_store.folder())][min(names)]
        damaged[1] = "{}"
        for damage, content, reads in (("cut", complete[:len(complete) // 2], names), ("zeros", "\0" * 9, names),
                                       ("no head", "{}", names), ("one bad row", json.dumps(changed), {min(names)})):
            with self.subTest(damage=damage):
                _ = saved.write_text(content, encoding="utf-8")
                self.assertEqual(self.restarted_records(), (full, reads, ""))

    def test_a_record_that_cannot_be_written_stops_the_merge(self) -> None:
        source, merge = self.unit_merge("work for List 12")
        _ = (self.root / "history").write_text("not a folder", encoding="utf-8")
        with self.assertRaisesRegex(MergeRecordRefused, "the delivery record was not written"):
            _ = merge_records.record_delivery(self.repo, DeliveryKind.MERGE, source, f"{merge}^1", merge, "main")


if __name__ == "__main__":
    _ = unittest.main()
