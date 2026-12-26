"""Gate checkpoint contracts."""
from __future__ import annotations

from contextlib import AbstractContextManager, redirect_stdout
from datetime import UTC, datetime, tzinfo
from pathlib import Path
from typing import cast, final, override
from unittest import mock
import io
import os
import re
import unittest

from scripts.production import change_review, gate, staff
from scripts.production.checkpoint_run_test_support import MergeGateCheckpointFixture
from scripts.production.gate_test_support import FIXTURE_FOLDERS, SUITE_MODULE, gate_suites
from scripts.production.staff_test_support import isolated_source_readers, source_environment
from scripts.production.test_change_review import ADD_TIME, ProducerFixture


@final
class MergeGateCheckpointTests(MergeGateCheckpointFixture):
    def test_previous_checkpoint_must_be_an_ancestor(self) -> None:
        self.write(self.unit / "later.txt", "later\n")
        later = self.commit(self.unit, "later checkpoint")
        _ = self.git(self.unit, "push", "origin", "unit-phase")
        self.assert_refused_before_gate(self.run_gate(previous=later))

    def test_conflict_aborts_merge_and_names_conflicting_files(self) -> None:
        self.write(self.unit / "subject.txt", "unit version\n")
        self.checkpoint = self.commit(self.unit, "unit conflict")
        _ = self.git(self.unit, "push", "origin", "unit-phase")
        self.write(self.checkout / "subject.txt", "merge version\n")
        self.base = self.commit(self.checkout, "merge conflict")
        _ = self.git(self.checkout, "push", "origin", "integration")
        result = self.run_gate(previous=self.git(self.unit, "rev-parse", "HEAD~1"))
        self.assert_refused_before_gate(result)
        self.assertIn("subject.txt", result.stdout + result.stderr)
        self.assertEqual(self.git(self.checkout, "status", "--porcelain"), "")
        self.assertFalse((self.checkout / ".git" / "MERGE_HEAD").exists())

    def test_a_checkpoint_without_a_change_review_line_is_refused_before_the_merge(self) -> None:
        checkpoint = self.checkpoint_commit("checkpoint(fixture): grid fades")
        result = self.run_gate(checkpoint=checkpoint)
        self.assert_refused_before_gate(result)
        self.assertIn("commits without a Change-Review line:", result.stderr)
        self.assertIn("checkpoint(fixture): grid fades: no Change-Review line", result.stderr)
        self.assertIn(change_review.HELD_NEXT_STEP, result.stderr)

    def test_a_test_only_tip_passes_without_a_change_review_line(self) -> None:
        self.write(self.unit / "scripts" / "hooks" / "test_added.py", SUITE_MODULE)
        checkpoint = self.commit(self.unit, "Add a test", fixture_trailer=False)
        _ = self.git(self.unit, "push", "origin", "unit-phase")
        result = self.run_gate(checkpoint=checkpoint)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn(checkpoint, self.git(self.origin, "rev-list", "integration"))

    def test_a_visible_checkpoint_without_an_image_is_refused_before_the_merge(self) -> None:
        line = "Change-Review: The grid fades | Open Hana | The grid appears"
        self.write(self.unit / "visible.txt", line)
        with mock.patch.dict(self.environment, {"GIT_COMMITTER_DATE": "2026-11-16T00:00:00-05:00",
                                               "GIT_AUTHOR_DATE": "2026-10-15T12:00:00-04:00"}):
            checkpoint = self.commit(self.unit, "checkpoint(fixture): grid fades\n\n" + line)
        _ = self.git(self.unit, "push", "origin", "unit-phase")
        result = self.run_gate(checkpoint=checkpoint)
        self.assert_refused_before_gate(result)
        self.assertIn(checkpoint[:8] + " checkpoint(fixture): grid fades:", result.stderr)
        self.assertIn("has no image", result.stderr)
        self.assertIn("change_review.py image --image <png>", result.stderr)
        self.assertIn(line, result.stderr)

    def test_a_green_merge_adds_one_row_per_visible_change_to_the_named_list(self) -> None:
        review, doc = self.review_list()
        original = review.read_bytes()
        producer = self.review_producer(doc)
        member = staff.snapshot().by_id(producer)
        assert member is not None and isinstance(member.parent, staff.ReportsTo)
        production = member.parent.id
        checkpoint = self.checkpoint_commit("checkpoint(fixture): grid fades\n\n"
                                            + "Change-Review: The grid fades gently | Run `hana` in a natedev terminal | The grid lines fade out farther away | image 012345abcdef\n"
                                            + "Change-Review: none — the gate script")
        # The row carries today in the user's zone, as the gate reads it; a run across midnight may take either day.
        with mock.patch.dict(os.environ, self.environment, clear=True):
            before = change_review.today()
            result = self.run_gate("--promote", "--production", "fixture-showrunner", checkpoint=checkpoint)
            days = {before.isoformat(), change_review.today().isoformat()}
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        merged = self.git(self.checkout, "rev-parse", "--short=8", "HEAD")
        written = review.read_text(encoding="utf-8").splitlines()[-1]
        rows = {f"| C8 | The grid fades gently | {day} · {merged} | not yet | Run `hana` in a natedev terminal. You see: The grid lines fade out farther away | {production} | {producer} | 012345abcdef | L2 |" for day in days}
        self.assertRegex(written, r"^\| C8 \| [^|]+ \| \d{4}-\d\d-\d\d \d\d:\d\d · ")
        self.assertIn(re.sub(r" \d\d:\d\d · ", " · ", written, count=1), rows)
        self.assertIn("1 change(s) added to their items before main moved", result.stdout)
        self.assertNotIn("drift", result.stderr)
        self.assertEqual(self.git(self.checkout, "status", "--porcelain"), "")
        for explicit_checkout in (True, False):
            with self.subTest(promote_only=True, explicit_checkout=explicit_checkout):
                _ = review.write_bytes(original)
                promoted = self.run_promote_only("--production", "fixture-showrunner",
                                                 explicit_checkout=explicit_checkout)
                self.assertEqual(promoted.returncode, 0, promoted.stdout + promoted.stderr)
                promoted_rows = change_review.pending(review)
                self.assertEqual([row["Change"] for row in promoted_rows], ["old", "The grid fades gently"])
                self.assertEqual(promoted_rows[-1]["Producer"], producer)
                self.assertEqual(promoted_rows[-1]["Production"], production)

    def test_a_change_row_uses_the_user_date_when_utc_has_the_next_date(self) -> None:
        review, doc = self.review_list()
        _ = self.review_producer(doc)
        checkpoint = self.checkpoint_commit("checkpoint(fixture): date\n\n"
                                            + "Change-Review: The date follows the user zone | Read | The local date | image 012345abcdef")
        instant = datetime(2026, 11, 4, 1, tzinfo=UTC)

        def now(zone: tzinfo | None = None) -> datetime:
            return instant.astimezone(zone) if zone is not None else instant.replace(tzinfo=None)

        self.environment["USER_ZONE"] = "America/New_York"
        with mock.patch.object(change_review, "datetime", mock.Mock(wraps=datetime, now=now)):
            result = self.run_gate("--promote", "--production", "fixture-showrunner", checkpoint=checkpoint)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(change_review.pending(review)[-1]["Merged"].split(" · ")[0], "2026-11-03 20:00")

    def test_without_production_the_calling_showrunners_list_takes_the_rows(self) -> None:
        review, doc = self.review_list()
        producer = self.review_producer(doc)
        runner = staff.by_id(producer)
        assert runner is not None and isinstance(runner.parent, staff.ReportsTo)
        owner = staff.by_id(runner.parent.id)
        assert owner is not None
        self.environment["CODEX_THREAD_ID"] = owner.current_session
        timer = Path(self.environment["NOTIFIER_STATE_DIR"]) / f"showrunner-{runner.parent.id}"
        timer.mkdir(parents=True)
        self.write(timer / "conf", f"TARGET=session:{runner.parent.id}\n"
                   + f"CHECK=bash /scripts/production/production_check.sh {runner.parent.id}\n")
        checkpoint = self.checkpoint_commit("checkpoint(fixture): grid fades\n\n"
                                            + "Change-Review: The grid fades gently | Run `hana` in a natedev terminal | The grid lines fade out farther away | image 012345abcdef\n"
                                            + "Change-Review: The sky dims | Run `hana` in a natedev terminal | The sky turns darker | image 012345abcdef")
        result = self.run_gate("--promote", checkpoint=checkpoint, callers_production=True)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        # The first line fills the entry before the push; the second line gets its row after the push.
        self.assertIn("1 change(s) added to their items before main moved", result.stdout)
        self.assertIn(f"Change review: 1 row(s) added to {review}: C9", result.stdout)
        self.assertEqual([line.split(" | ")[1] for line in review.read_text(encoding="utf-8").splitlines()[-2:]],
                         ["The grid fades gently", "The sky dims"])
        self.assertEqual([row[change_review.PRODUCER] for row in change_review.pending(review)
                          if row["#"] in {"C8", "C9"}], [producer, producer])

    def test_a_gate_that_finds_no_production_is_refused_before_the_merge(self) -> None:
        checkpoint = self.checkpoint_commit("checkpoint(fixture): grid fades\n\n"
                                            + "Change-Review: The grid fades gently | Run `hana` in a natedev terminal | The grid lines fade out farther away | image 012345abcdef")
        result = self.run_gate(checkpoint=checkpoint, callers_production=True)
        self.assert_refused_before_gate(result)
        self.assertIn("pass --production <name>: the gate adds this merge's change-review rows to its list",
                      result.stderr)

    def test_a_production_without_a_list_refuses_the_merge_and_names_the_fix(self) -> None:
        """Opus read tip 2c, point 1: no Change review line is no off switch; main does not move."""
        doc = self.checkout / "production.md"
        with (self.checkout / ".git/info/exclude").open("a", encoding="utf-8") as stream:
            _ = stream.write(f"\n/{doc.name}\n")
        self.write(doc, "# Production\n")
        _ = self.review_producer(doc)
        main = self.git(self.origin, "rev-parse", "main")
        checkpoint = self.checkpoint_commit("checkpoint(fixture): grid fades\n\nChange-Review: none — the gate script")
        result = self.run_gate("--promote", "--production", "fixture-showrunner", checkpoint=checkpoint)
        self.assertNotEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("a change for an item and no change list for", result.stdout + result.stderr)
        self.assertIn("Fix: give", result.stdout + result.stderr)
        self.assertEqual(self.git(self.origin, "rev-parse", "main"), main)

    @gate_suites(*FIXTURE_FOLDERS)
    def test_green_gate_pushes_no_ff_merge_with_subject_body_and_all_modules(self) -> None:
        result = self.run_gate()
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        head = self.git(self.checkout, "rev-parse", "HEAD")
        self.assertEqual(self.git(self.origin, "rev-parse", "integration"), head)
        notifications = [call["args"] for call in self.calls() if call["tool"] == "style_sync.py"]
        self.assertEqual(notifications, [["notify", "--repo-dir", str(self.checkout), "--branch", "integration", "--tip", head]])
        self.assertEqual((self.state / "notified-tip").read_text(), head)
        self.assertEqual(self.git(self.checkout, "rev-list", "--parents", "-n", "1", "HEAD").split(),
                         [head, self.base, self.checkpoint])
        message = self.git(self.checkout, "log", "-1", "--format=%B")
        self.assertIn(f"Merge fixture l2 ({self.checkpoint}) into integration", message)
        self.assertIn("Fixture checkpoint gate.", message)
        starts = [row for row in self.module_events() if row["event"] == "start"]
        self.assertCountEqual([(row["suite"], row["module"]) for row in starts],
                              [(suite, "test_first.py") for suite in self.suites] + ([("lib", "test_second.py")] if "lib" in self.suites else []))
        self.assertEqual(len({row["pid"] for row in starts}), self.module_count)
        self.assertEqual(len({row["tmpdir"] for row in starts}), self.module_count)
        self.assertTrue(all(not Path(row["tmpdir"]).exists() for row in starts))
        self.assertEqual([call for call in self.calls() if call["tool"] == "basedpyright"], [])
        for suite in self.suites:
            self.assertRegex(result.stdout, rf"(?m)^{suite}: OK \d+\.\d+s$")
        peak = re.search(r"peak memory: ([\d.]+) GiB", result.stdout)
        self.assertIsNotNone(peak, result.stdout)
        assert peak is not None
        self.assertGreater(float(peak.group(1)), 0)
        self.assertRegex(result.stdout, r"(?m)^Largest module peak: [\d.]+ GiB \(sampled memory\); module: (?:\w+/test_\w+\.py|\(not sampled\))$")
        launches = [call for call in self.calls() if call["tool"] == "suite-python"]
        self.assertEqual(len(launches), self.module_count)
        runner = str(self.checkout / "scripts/test_times/module_run.py")
        expected = [[runner, str(self.checkout / "scripts" / suite), "test_first.py"] for suite in self.suites]
        if "lib" in self.suites:
            expected.append([runner, str(self.checkout / "scripts/lib"), "test_second.py"])
        self.assertCountEqual([call["args"] for call in launches], expected)
        for call in launches:
            self.assertEqual(call["cwd"], str(self.checkout))
        self.assertEqual(self.git(self.origin, "rev-parse", "main"), self.base)
        self.assertFalse(any(call["tool"] == "ssh" for call in self.calls()))

    def test_rejected_push_never_notifies_style(self) -> None:
        self.write(self.origin / "hooks/pre-receive", "#!/bin/sh\nexit 1\n")
        (self.origin / "hooks/pre-receive").chmod(0o755)
        result = self.run_gate()
        self.assertNotEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assert_not_pushed()
        self.assertFalse(any(call["tool"] == "style_sync.py" for call in self.calls()))

    def test_style_notification_failure_keeps_the_green_merge_successful(self) -> None:
        self.write(self.state / "notify-fails", "fail")
        result = self.run_gate()
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("style sync: exit 1", result.stdout)
        self.assertEqual(self.git(self.checkout, "rev-parse", "HEAD"), self.git(self.origin, "rev-parse", "integration"))

    def test_notification_value_error_keeps_the_completed_merge_successful(self) -> None:
        original_notify = gate.notify_style

        def malformed_notification(repo: Path, branch: str, tip: str) -> None:
            with mock.patch("scripts.production.gate.subprocess.run",
                            side_effect=ValueError("invalid production")):
                original_notify(repo, branch, tip)

        arguments = ["--repo", str(self.checkout), "--merge-branch", "integration",
                     "--unit-branch", "unit-phase", "--checkpoint", self.checkpoint,
                     "--previous-checkpoint", self.base, "--unit", "fixture", "--phase", "l2",
                     "--body", "Fixture checkpoint gate.",
                     "--main-repo", str(self.main),
                     "--production", "quiet"]
        output = io.StringIO()
        with mock.patch.dict(os.environ, self.environment, clear=True), mock.patch.object(
            gate, "notify_style", side_effect=malformed_notification,
        ), redirect_stdout(output):
            code = gate.main(arguments)
        self.assertEqual(code, 0, output.getvalue())
        self.assertIn("style sync: invalid production", output.getvalue())
        self.assertEqual(self.git(self.checkout, "rev-parse", "HEAD"), self.git(self.origin, "rev-parse", "integration"))


class MergeGateProducerTests(ProducerFixture):
    @override
    def setUp(self) -> None:
        super().setUp()
        environment = source_environment(self.root / "staff-sources")
        _ = self.enterContext(cast(AbstractContextManager[object], mock.patch.dict(os.environ, environment)))
        _ = self.enterContext(isolated_source_readers())

    def test_record_changes_writes_the_checkpoint_units_staff_id(self) -> None:
        _ = self.enterContext(mock.patch.object(change_review, "now", return_value=ADD_TIME))
        merged = self.merge()
        gate.record_changes(self.repo, self.listing, self.doc, "main")
        self.assertEqual(change_review.pending(self.listing)[0]["Producer"], self.unit.id)
        assert isinstance(self.unit.parent, staff.ReportsTo)
        self.assertEqual(change_review.pending(self.listing)[0]["Production"], self.unit.parent.id)

        with self.subTest(producer="recorded before the unit leaves staff"):
            before = self.listing.read_bytes()
            _ = self.listing.unlink()
            record = staff.StaffSnapshot(tuple(row for row in staff.snapshot().rows if row.id != self.unit.id))
            with mock.patch.object(staff, "snapshot", return_value=record):
                gate.record_changes(self.repo, self.listing, self.doc, "main",
                    known_producer=change_review.KnownMergeProducer(merged, self.unit.id))
            self.assertEqual(change_review.pending(self.listing)[0]["Producer"], self.unit.id)
            self.assertEqual(self.listing.read_bytes(), before)

    def test_record_changes_keeps_an_unknown_producer_empty_and_prints_one_named_note(self) -> None:
        record = staff.StaffSnapshot(tuple(row for row in staff.snapshot().rows if row.id != self.unit.id))
        output = io.StringIO()
        with (mock.patch.object(staff, "snapshot", return_value=record), redirect_stdout(output)):
            _ = self.merge()
            gate.record_changes(self.repo, self.listing, self.doc,
                                      "main")
        self.assertEqual(change_review.pending(self.listing)[0]["Producer"], "")
        notes = [line for line in output.getvalue().splitlines() if line.startswith("change review: no staff row")]
        self.assertEqual(len(notes), 1)
        self.assertIn("old-branch", notes[0])


if __name__ == "__main__":
    _ = unittest.main()
