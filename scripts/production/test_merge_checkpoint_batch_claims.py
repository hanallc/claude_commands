"""Land ordered checkpoint batches against private Git repositories."""
from __future__ import annotations

from collections.abc import Callable
from pathlib import Path
from typing import final
from unittest.mock import call, patch
import os
import shlex
import subprocess
import tempfile
import unittest
import zoneinfo

from scripts.build_queue.admission_records import ItemRecord
from scripts.direct.recorder_fixture import invoke_recorder
from scripts.lib.fork_test_support import ForkChildren
from scripts.production import (
    change_review, checkpoint_gate, checkpoint_run_test_support, delivery_store, land_queue, land_runs,
    merge_bisect, merge_checkpoint, merge_group_record,
)
from scripts.production.checkpoint_run_test_support import (
    GROUP_X, GROUP_Y, GroupGateCall, GroupRow, MergeGroupBatchFixture, is_checkpoint_merge, seed_legacy_batch,
    setUpModule as setUpModule,
)
from scripts.production.merge_checkpoint_test_support import DELIVERS, STARTED, TRIAL, invoke_checkpoint


@final
class PublisherEnvironmentTests(unittest.TestCase):
    def test_publisher_reads_the_child_zone_file_even_when_the_parent_cached_the_zone(self) -> None:
        with tempfile.TemporaryDirectory() as folder:
            _ = (Path(folder) / "UTC").write_bytes(b"invalid zone file")

            cached = zoneinfo.ZoneInfo("UTC")

            def check_zone() -> int:
                self.assertIs(zoneinfo.ZoneInfo("UTC"), cached)
                os.environ["PYTHONTZPATH"] = folder
                checkpoint_run_test_support._reset_publisher()  # pyright: ignore[reportPrivateUsage]
                self.assertEqual(zoneinfo.TZPATH, (folder,))
                with self.assertRaises(ValueError):
                    _ = zoneinfo.ZoneInfo("UTC")
                return 0

            with ForkChildren() as children:
                result = children.start(check_zone).result()
            self.assertEqual(result.returncode, 0, result.stderr)


@final
class MergeGroupBatchTests(MergeGroupBatchFixture):
    def test_next_group_publishes_rows_after_a_review_scan_failure(self) -> None:
        alpha = self.row("alpha", 1)
        # The line of the unit does not fill the entry before the push, so the row needs the scan (List 6034).
        with (self.gate(lambda _: self.red()),
              patch.object(change_review, "_valid_unit_commits", return_value=[]),
              patch.object(merge_checkpoint, "_run_review_publisher",
                           return_value="publication exceeded its 120-second deadline") as publisher):
            first = self.batch(alpha)

        self.assertEqual(first.returncode, 0, self.last_batch_output)
        publisher.assert_called_once()
        notices = [line for line in first.stdout.splitlines() if line.startswith("change review: deferred")]
        self.assertEqual(notices, [f"change review: deferred — {self.review}: publication exceeded its 120-second deadline. "
                                   + "The next scan for this branch adds the remaining rows."])
        done = self.group()
        self.assertIs(done.step, merge_group_record.Step.DONE)
        self.outcomes(alpha=merge_bisect.Outcome.MERGED)
        self.assertEqual(done.members[0].published_tip, self.origin_tip())
        self.assertNotIn("Change alpha", [row["Change"] for row in change_review.pending(self.review)])
        beta = self.row("beta", 2)

        with self.gate(lambda _: self.red()):
            second = self.batch(beta)

        self.assertEqual(second.returncode, 0, self.last_batch_output)
        self.assertNotEqual(done.members[0].published_tip, self.origin_tip())
        self.assertCountEqual([row["Change"] for row in change_review.pending(self.review)], ["Change alpha", "Change beta"])
        self.assert_group_entries(alpha, beta)

    def test_group_member_saves_the_explicit_list_item_from_the_queue(self) -> None:
        alpha = self.row("alpha", 2467, names_item=False)
        beta = self.row("beta", 2468)
        self.queue_rows(alpha, beta, delivers="Delivers the checkpoint work.")

        with self.gate(lambda _: self.red()):
            result = self.batch(beta, approve=False)

        self.assertEqual(result.returncode, 0, self.last_batch_output)
        self.assert_group_entries(alpha, beta)
        with patch.dict(os.environ, {"UNIT_HISTORY_DIR": self.env["UNIT_HISTORY_DIR"]}):
            records = delivery_store.records()
        self.assertEqual({record.item for record in records if record.source == alpha.commit}, {alpha.item})

    def test_pre_group_resume_refuses_to_run_without_a_claim(self) -> None:
        alpha = self.row("alpha", 1)
        line = shlex.join((alpha.unit, "2", alpha.commit, "--started", STARTED, "--review-trial", TRIAL,
                           "--list-item", alpha.item, "--delivers", f"Delivers List {alpha.item[1:]}.",
                           "--scratch", str(self.state)))
        seed_legacy_batch(self, [line])

        with patch.object(merge_checkpoint, "batch_resume_record") as resume:
            result = self.batch(alpha, approve=False)

        self.assertEqual(result.returncode, 1, self.last_batch_output)
        self.assertRegex(result.stdout, r"migrate[^\n]*recover-group")
        resume.assert_not_called()
        self.assertEqual(self.gates, [])
        self.assertEqual(list((Path(self.env["GATE_STATE_DIR"]) / "groups").rglob("g-*.json")), [])

    def test_direct_batch_claims_earlier_compatible_rows_in_line_order(self) -> None:
        alpha, beta = self.row("alpha", 1), self.row("beta", 2)
        # The recorder prints the line of alpha with unknown counts.
        session = self.start_history_run("unknown-counts", self.unit)
        run = ("--session-dir", str(session))
        _ = self.record_history("start-phase", *run, "--phase-id", "2", "--phase-title", "Second")
        for label in ("Subagent review", "UX review"):
            _ = self.record_history("start-activity", *run, "--label", label, "--activity", "judging the change")
            _ = self.record_history("finish-activity", *run, "--result", "approve with fixes")
        printed = invoke_recorder(["review-trial", *run], self.env, self.unit, check=True).stdout.strip()
        self.assertIn("ux unknown findings, code unknown findings,", printed)
        invocation = shlex.join((alpha.unit, "2", alpha.commit, "--started", STARTED, "--review-trial", printed,
                                 "--delivers", DELIVERS, "--scratch", str(self.state)))
        with patch.dict(os.environ, {"GATE_STATE_DIR": self.env["GATE_STATE_DIR"]}):
            land_queue.add("alpha 2", invocation=invocation, destination="example", branch="production", policy="all",
                           approved_by="fixture-producer")
        self.queue_rows(beta)

        with self.gate(lambda _: self.red()):
            result = self.batch(beta, approve=False)

        self.assertEqual(result.returncode, 0, self.last_batch_output)
        self.assertEqual([(member.row.commit, member.item) for member in self.group().members],
                         [(alpha.commit, alpha.item), (beta.commit, beta.item)])
        self.assert_group_entries(alpha, beta)
        added = {words[words.index("--unit") + 1]: {"--ux-findings", "--code-findings"}.intersection(words)
                 for words in self.events("review_regime.py")}
        self.assertEqual(added, {"alpha": set(), "beta": {"--ux-findings", "--code-findings"}})

    def test_direct_batch_lands_the_other_rows_after_returning_a_bad_review_trial(self) -> None:
        alpha, beta, delta = self.row("alpha", 1), self.row("beta", 2), self.row("delta", 3)
        self.queue_rows(alpha, beta, delta)
        bad_trial = "review trial: none (docs only, director-written)"
        with patch.dict(os.environ, {"GATE_STATE_DIR": self.env["GATE_STATE_DIR"]}), land_queue.edited() as rows:
            saved_beta = rows[1]
            self.assertEqual(saved_beta["commits"], [beta.commit])
            invocation = saved_beta.get("invocation", "")
            saved_beta["invocation"] = invocation.replace(shlex.quote(TRIAL), shlex.quote(bad_trial))

        with self.gate(lambda _: self.red()):
            result = self.batch(alpha, beta, delta, approve=False)

        self.assertEqual(result.returncode, 0, self.last_batch_output)
        self.assertIn(f"send beta: phase 2 ({beta.commit[:12]}): --review-trial must read:", result.stderr)
        tested, = self.gates
        self.assertEqual(tested.present, frozenset({"alpha", "delta"}))
        self.outcomes(alpha=merge_bisect.Outcome.MERGED, delta=merge_bisect.Outcome.MERGED)
        self.assert_group_entries(alpha, delta)

    def test_direct_batch_claim_skips_invalid_invocations_and_lists_the_reasons(self) -> None:
        alpha, beta = self.row("alpha", 1), self.row("beta", 2)
        bad_rows = (
            ("bad unit", "alpha/typo", "example", "production"),
            ("bad destination", alpha.unit, "no-such-production", "production"),
            ("bad branch", alpha.unit, "example", "no-such-branch"),
        )

        def invocation(unit: str) -> str:
            return shlex.join((unit, "2", alpha.commit, "--started", STARTED, "--review-trial", TRIAL,
                               "--delivers", DELIVERS, "--list-item", alpha.item))

        with patch.dict(os.environ, {"GATE_STATE_DIR": self.env["GATE_STATE_DIR"]}):
            # Add resolves the items of a row, so it refuses an invalid row at once (List 2467 one source).
            with self.assertRaisesRegex(land_queue.Refusal, "alpha/typo"):
                land_queue.add("bad unit", invocation=invocation("alpha/typo"), destination="example",
                               branch="production", policy="all", approved_by="fixture-producer")
            # A row saved before that check, or one whose production changed later, can still reach the claim.
            with patch.object(land_queue, "_resolve_row_items", return_value=()):
                for label, unit, destination, branch in bad_rows:
                    land_queue.add(label, invocation=invocation(unit), destination=destination, branch=branch,
                                   policy="all", approved_by="fixture-producer")
        self.queue_rows(beta)

        with self.gate(lambda _: self.red()):
            result = self.batch(beta, approve=False)

        self.assertEqual(result.returncode, 0, self.last_batch_output)
        self.assertEqual([member.row.commit for member in self.group().members], [beta.commit])
        with patch.dict(os.environ, {"GATE_STATE_DIR": self.env["GATE_STATE_DIR"]}):
            listing = land_queue.listing()
        self.assertRegex(listing, r"bad unit:[^\n]*alpha/typo")
        self.assertRegex(listing, r"bad destination:[^\n]*no-such-production")
        self.assertRegex(listing, r"bad branch:[^\n]*no-such-branch")

    def test_direct_batch_keeps_a_legacy_row_without_a_saved_request_id(self) -> None:
        alpha = self.row("alpha", 1)
        # The saved line matches the line the batch submits: a started group takes no changed merge message.
        line = shlex.join((alpha.unit, "2", alpha.commit, "--started", STARTED, "--review-trial", TRIAL,
                           "--list-item", alpha.item, "--delivers", f"Delivers List {alpha.item[1:]}.",
                           "--scratch", str(self.state)))
        path = self.root / "legacy-batch.txt"
        _ = path.write_text(line + "\n", encoding="utf-8")
        row = land_queue.BatchCommit(alpha.unit, "2", alpha.commit)
        member = merge_group_record.Member(row, line, alpha.item, "Legacy change", "fixture-producer", alpha.commit)
        pinned = merge_group_record.Pinned("production", "example", [], self.start, self.start)
        with patch.dict(os.environ, {"GATE_STATE_DIR": self.env["GATE_STATE_DIR"]}):
            saved = merge_group_record.create((member,), pinned, upstream_commit=self.start)
            with land_queue.edited() as rows:
                rows.append({"label": "example batch", "batch": str(path), "commits": [], "added": STARTED,
                             "destination": "example", "branch": "production"})

        with self.gate(lambda _: self.red()):
            result = self.batch(alpha, approve=False)

        self.assertEqual(result.returncode, 0, self.last_batch_output)
        self.assertEqual(self.group().group_id, saved.group_id)
        self.outcomes(alpha=merge_bisect.Outcome.MERGED)
        with patch.dict(os.environ, {"GATE_STATE_DIR": self.env["GATE_STATE_DIR"]}):
            self.assertEqual(land_queue.read_items(), [
                {"label": "example batch", "batch": str(path), "commits": [], "added": STARTED,
                 "destination": "example", "branch": "production"},
            ])

    def test_stopping_a_direct_batch_resume_keeps_the_merge_result_and_group_id(self) -> None:
        alpha, beta = self.row("alpha", 1), self.row("beta", 2)
        self.queue_rows(alpha, beta)
        with patch.dict(os.environ, {"GATE_STATE_DIR": self.env["GATE_STATE_DIR"]}):
            claim = land_queue.claim_group()
            assert claim is not None
            group = merge_group_record.load(claim.group_id)
            first = group.members[0].row
            _ = group.set_outcome(first, merge_bisect.Outcome.MERGED, published_tip=self.start,
                                  completion_receipt="merged")
            land_runs.record_result(commit=first.commit, production="example", unit=first.unit, phase=first.phase,
                                    landed=True, group_id=group.group_id)
            merged = land_runs.last_results()[first.commit]

        with patch.object(merge_checkpoint, "merge_lock", side_effect=merge_checkpoint.BatchStopped):
            result = self.batch(alpha, beta._replace(commit=beta.commit[:12]), approve=False)

        self.assertEqual(result.returncode, 1, self.last_batch_output)
        with patch.dict(os.environ, {"GATE_STATE_DIR": self.env["GATE_STATE_DIR"]}):
            results = land_runs.last_results()
        self.assertEqual(set(results), {alpha.commit, beta.commit})
        self.assertEqual(results[alpha.commit], merged)
        self.assertEqual(results[beta.commit]["state"], "stopped")
        self.assertEqual(results[beta.commit].get("group_id"), group.group_id)

    def test_direct_batch_claims_rows_with_no_go(self) -> None:
        # nate, Dec 11 (List 2467): no row waits for a producer go before its claim and test run.
        alpha, beta = self.row("alpha", 1), self.row("beta", 2)
        self.queue_rows(alpha, beta, approved_by=None)

        def gate(_: GroupGateCall) -> tuple[int, str]:
            group = self.group()
            queue = land_queue.read_items()
            assert not isinstance(queue, land_queue.NoLine)
            self.assertEqual([row.get("claimed_by") for row in queue], [group.group_id, group.group_id])
            self.assertIsNone(land_queue.claim_group())
            return self.red()

        with self.gate(gate):
            result = self.batch(alpha, beta, approve=False)
        self.assertEqual(result.returncode, 0, self.last_batch_output)
        self.assertEqual([(member.approved_by, member.approved_commit) for member in self.group().members],
                         [("", "") for _ in (alpha, beta)])

    def test_missing_list_item_releases_an_unstarted_claim(self) -> None:
        alpha = self.row("alpha", 1)
        line = shlex.join((alpha.unit, "2", alpha.commit, "--started", STARTED, "--review-trial", TRIAL,
                           "--delivers", DELIVERS, "--scratch", str(self.state)))
        path = self.root / "missing-item.txt"
        _ = path.write_text(line + "\n", encoding="utf-8")
        stop = checkpoint_gate.Stop("test", "blocked", "No List item.", "Resubmit with --list-item.")
        with patch.dict(os.environ, {"GATE_STATE_DIR": self.env["GATE_STATE_DIR"]}):
            land_queue.add("alpha 2", invocation=line, destination="example", branch="production", policy="all",
                           approved_by="fixture-producer")
            with patch.object(merge_checkpoint, "_checkpoint_item", side_effect=stop):
                result = self.invoke(["--production", "example", "--batch", str(path)])
            self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
            self.assertIn("No List item.", result.stdout)
            queue = land_queue.read_items()
            assert not isinstance(queue, land_queue.NoLine)
            row, = queue
            self.assertEqual(row["commits"], [alpha.commit])
            self.assertFalse(row.get("claimed_by"))
            self.assertEqual(self.gates, [])
            self.assertIsNone(land_queue.recover_group())
            land_queue.withdraw("alpha 2")
            self.assertEqual(land_queue.read_items(), [])

    def test_a_legacy_row_without_items_returns_alone_and_the_rest_merge(self) -> None:
        alpha = self.row("alpha", 1)
        beta = self.row("beta", 2, names_item=False)
        # Rows and a claim saved before List 2467 one source, with no items, as recovery finds them.
        with (patch.dict(os.environ, {"GATE_STATE_DIR": self.env["GATE_STATE_DIR"]}),
              patch.object(merge_checkpoint, "validate_queued_checkpoint", return_value=())):
            for row in (alpha, beta):
                invocation = shlex.join((row.unit, "2", row.commit, "--started", STARTED, "--review-trial", TRIAL,
                                         "--delivers", f"Delivers the {row.unit} change.", "--scratch", str(self.state)))
                land_queue.add(f"{row.unit} 2", invocation=invocation, destination="example", branch="production",
                               policy="all", approved_by="fixture-producer")
            claim = land_queue.claim_group()
        assert claim is not None
        unchecked = claim.group_id
        self.assertEqual([member.row.unit for member in self.group().members], ["alpha", "beta"])

        def run_group() -> int:
            return land_queue.main(["run-group", unchecked])

        with self.gate(lambda _: self.red()), patch.object(merge_checkpoint, "main", run_group):
            _ = invoke_checkpoint([], self.env, self.checkout, self.root)

        # Rule B: the row whose items are not clear returns alone; the other row merges.
        self.outcomes(alpha=merge_bisect.Outcome.MERGED, beta=merge_bisect.Outcome.SENT_BACK)
        returned, = self.group().returns
        self.assertEqual(returned.row.commit, beta.commit)
        self.assertIn("names no List item", returned.detail)
        self.assertTrue(self.gates)
        self.assertTrue(all("beta" not in call.present for call in self.gates))

    def test_a_row_with_no_review_line_returns_alone_and_the_rest_merge(self) -> None:
        alpha = self.row("alpha", 1)
        beta = self.row("beta", 2, review_line=False)
        with self.gate(lambda _: self.red()):
            _ = self.batch(alpha, beta)
        # Rule B: a refused row input returns the row alone. It does not hold the group.
        self.outcomes(alpha=merge_bisect.Outcome.MERGED, beta=merge_bisect.Outcome.SENT_BACK)
        returned, = self.group().returns
        self.assertEqual(returned.row.commit, beta.commit)
        self.assertIn(f"{beta.commit[:8]} Change beta: no Change-Review line", returned.detail)

    def test_a_row_with_review_lines_on_a_merge_commit_returns_alone_and_the_rest_merge(self) -> None:
        # astra round 2 P1-5 (List 2467): review lines on a merge commit are a row input fault, not a group hold.
        alpha = self.row("alpha", 1)
        beta = self.row("beta", 2)
        _ = self.git("checkout", "-q", "-b", "beta-side", self.start, cwd=self.other)
        self.write(self.other, "src/beta-side.txt", "Side change\n")
        _ = self.git("add", "--", "src/beta-side.txt", cwd=self.other)
        _ = self.git("commit", "-m", "Side change\n\nChange-Review-Item: L2\nChange-Review: none — fixture",
                     cwd=self.other, fixture_trailer=False)
        _ = self.git("checkout", "-q", "beta-branch", cwd=self.other)
        _ = self.git("merge", "--no-ff", "beta-side", "-m",
                     "Merge the side\n\nChange-Review-Item: L2\nChange-Review: Side | Open the side | It appears",
                     cwd=self.other)
        _ = self.git("push", "origin", "beta-branch", cwd=self.other)
        beta = beta._replace(commit=self.git("rev-parse", "HEAD", cwd=self.other))
        self.group_rows["beta"] = beta
        with self.gate(lambda _: self.red()):
            _ = self.batch(alpha, beta)
        self.outcomes(alpha=merge_bisect.Outcome.MERGED, beta=merge_bisect.Outcome.SENT_BACK)
        returned, = self.group().returns
        self.assertEqual(returned.row.commit, beta.commit)
        self.assertIn("Make the merge again without the lines", returned.detail)

    def test_a_held_ancestry_stop_of_one_row_returns_that_row_alone(self) -> None:
        # astra round 3 P1-5 (List 2467 rule 2): a closing-ancestry refusal of one row does not hold the group.
        alpha = self.row("alpha", 1)
        beta = self.row("beta", 2)
        original = merge_checkpoint.ancestry

        def ancestry(request: merge_checkpoint.MergeRequest) -> bool:
            if request.commit == beta.commit:
                raise checkpoint_gate.Stop("ancestry", "held", f"unmerged commit {beta.commit[:12]}: Change beta",
                                           "wait for it to merge, then resend the shrink")
            return original(request)

        with self.gate(lambda _: self.red()), patch.object(merge_checkpoint, "ancestry", side_effect=ancestry):
            _ = self.batch(alpha, beta)
        self.outcomes(alpha=merge_bisect.Outcome.MERGED, beta=merge_bisect.Outcome.SENT_BACK)
        returned, = self.group().returns
        self.assertEqual(returned.row.commit, beta.commit)
        self.assertIn(f"unmerged commit {beta.commit[:12]}", returned.detail)

    def test_a_row_whose_list_item_and_trailer_differ_is_refused_at_add(self) -> None:
        alpha = self.row("alpha", 1)
        invocation = shlex.join((alpha.unit, "2", alpha.commit, "--started", STARTED, "--review-trial", TRIAL,
                                 "--list-item", "L6", "--delivers", DELIVERS, "--scratch", str(self.state)))
        with patch.dict(os.environ, {"GATE_STATE_DIR": self.env["GATE_STATE_DIR"]}):
            with self.assertRaises(land_queue.Refusal) as refused:
                land_queue.add("alpha 2", invocation=invocation, destination="example", branch="production",
                               policy="all", approved_by="fixture-producer")
            self.assertIsInstance(land_queue.read_items(), land_queue.NoLine)
        self.assertIn(f"names {alpha.item}, but --list-item is L6", str(refused.exception))

    def test_a_shrink_outside_its_scope_is_refused_at_add(self) -> None:
        alpha = self.row("alpha", 1)
        invocation = shlex.join((alpha.unit, "2", alpha.commit, "--shrink", "--started", STARTED,
                                 "--review-trial", TRIAL, "--list-item", alpha.item, "--scratch", str(self.state)))
        with patch.dict(os.environ, {"GATE_STATE_DIR": self.env["GATE_STATE_DIR"]}):
            with self.assertRaises(land_queue.Refusal) as refused:
                land_queue.add("alpha 2", invocation=invocation, destination="example", branch="production",
                               policy="all", approved_by="fixture-producer")
            self.assertIsInstance(land_queue.read_items(), land_queue.NoLine)
        self.assertIn("shrink paths must be", str(refused.exception))

    def test_run_group_passes_the_claim_to_the_batch_runner(self) -> None:
        alpha = self.row("alpha", 1)
        label = "alpha 2"
        invocation = shlex.join((alpha.unit, "2", alpha.commit, "--started", STARTED, "--review-trial", TRIAL,
                                 "--list-item", alpha.item, "--delivers", DELIVERS, "--scratch", str(self.state)))
        with patch.dict(os.environ, {"GATE_STATE_DIR": self.env["GATE_STATE_DIR"]}):
            land_queue.add(label, invocation=invocation, destination="example", branch="production", policy="all")
            land_queue.approve(label, alpha.commit, "producer")
            claim = land_queue.claim_group()
        assert claim is not None

        def run_group() -> int:
            return land_queue.main(["run-group", claim.group_id])

        with (self.gate(lambda _: self.red()), patch.object(merge_checkpoint, "main", run_group),
              patch.object(merge_checkpoint, "run_batch", wraps=merge_checkpoint.run_batch) as run_batch):
            result = invoke_checkpoint([], self.env, self.checkout, self.root)

        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        run_batch.assert_called_once()
        self.assertEqual(run_batch.call_args.kwargs, {"group_id": claim.group_id})
        group = self.group()
        self.assertEqual((group.group_id, group.step), (claim.group_id, merge_group_record.Step.DONE))
        self.assertEqual(group.members[0].approved_by, "producer")
        self.assert_group_entries(alpha)

    def test_later_item_lookup_keeps_earlier_verdicts_and_retry_receipt(self) -> None:
        self.production_doc(merge_tests_line="- **Merge tests:** `checkpoint-test`", change_review=self.review)
        alpha, beta, delta = (self.row(unit, index, path=f"crates/{unit}/Cargo.toml",
                                      content=f'[package]\nname = "{unit}"\nversion = "0.1.0"\n')
                              for index, unit in enumerate(("alpha", "beta", "delta"), 1))
        original_item = merge_checkpoint._checkpoint_item  # pyright: ignore[reportPrivateUsage]

        def lookup(request: merge_checkpoint.MergeRequest) -> ItemRecord:
            if request.commit == delta.commit:
                raise OSError("Fixture List lookup failed")
            return original_item(request)

        def gate(call: GroupGateCall) -> tuple[int, str]:
            if call.command[-2:] == ("test", "alpha"):
                return 0, f"killed for memory: {GROUP_Y}; retrying once\n"
            return self.red()

        with self.gate(gate), patch.object(merge_checkpoint, "_checkpoint_item", side_effect=lookup):
            result = self.batch(alpha, beta, delta)
        self.assertNotEqual(result.returncode, 0, self.last_batch_output)
        initial = self.group().evidence[0].result
        by_name = {command.args[-1]: verdict for command, verdict in initial.results.items()}
        self.assertIsInstance(by_name["alpha"], merge_bisect.Passed)
        self.assertIsInstance(by_name["beta"], merge_bisect.Passed)
        self.assertIsInstance(by_name["delta"], merge_bisect.NoVerdict)
        self.assertIn(GROUP_Y, {receipt.key.name for receipt in self.group().failure_items})
        self.assertEqual(self.origin_tip("production"), self.start)

    def test_group_resumes_after_an_interrupted_row_merge(self) -> None:
        alpha = self.row("alpha", 1)
        beta = self.row("beta", 2)
        git = merge_checkpoint.git

        def interrupt(checkout: Path, *arguments: str) -> subprocess.CompletedProcess[str]:
            if is_checkpoint_merge(arguments) and arguments[-1] == beta.commit:
                self.assertEqual(checkout, self.gate_checkout)
                result = git(checkout, *arguments[:-1], "--no-commit", beta.commit)
                self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                raise KeyboardInterrupt
            return git(checkout, *arguments)

        with self.gate(lambda _: self.red()):
            with patch.object(merge_checkpoint, "git", side_effect=interrupt), self.assertRaises(KeyboardInterrupt):
                _ = self.batch(alpha, beta)
            self.assertEqual(self.git("rev-parse", "MERGE_HEAD", cwd=self.gate_checkout), beta.commit)
            group_id = self.group().group_id
            result = self.batch(alpha, beta)
        self.assertEqual(result.returncode, 0, self.last_batch_output)
        self.assertEqual(self.group().group_id, group_id)
        self.assertEqual(self.git("status", "--porcelain", cwd=self.gate_checkout), "")
        self.assertEqual(self.git("rev-parse", "--revs-only", "MERGE_HEAD", cwd=self.gate_checkout), "")
        self.assert_group_entries(alpha, beta)

    def test_a_main_move_returns_a_row_that_no_longer_merges_before_any_gate(self) -> None:
        # List 2467 (group 7, Dec 11): after each main move the group ran only a main check, which has no rows, so a row
        # that no longer merged on main never went back. The move now checks each pending row and returns it at once.
        alpha = self.row("alpha", 1)
        beta = self.row("beta", 2, path="src/shared.txt", content="Beta\n")
        delta = self.row("delta", 3)
        # Main adds the file of beta during the first gate, so beta conflicts with the new main.
        fixed = beta.path
        self.extra_markers.add(fixed)
        moved: list[str] = []

        def gate(call: GroupGateCall) -> tuple[int, str]:
            if not moved:
                moved.append(self.push_main_change(fixed, "Main\n"))
                return self.red(GROUP_X)
            # On the new main the file of beta is the file of main, so the marker of beta shows in each gate.
            return self.red(GROUP_X) if call.present - {fixed, "beta"} - {"alpha", "delta"} else self.red()

        with self.gate(gate):
            _ = self.batch(alpha, beta, delta)
        main, = moved
        group = self.group()
        returned = next(entry for entry in group.returns if entry.row.commit == beta.commit)
        self.assertEqual(returned.detail, f"Conflicts with main {main[:12]} by itself. Merge main into it and send a new tip.")
        self.assertIn(f"Merge check on main move: {beta.commit} on ", Path(returned.log).read_text(encoding="utf-8"))
        self.outcomes(alpha=merge_bisect.Outcome.MERGED, beta=merge_bisect.Outcome.NEEDS_REBASE,
                      delta=merge_bisect.Outcome.MERGED)

    def test_unrelated_legacy_batch_does_not_stop_green_group_parts(self) -> None:
        alpha = self.row("alpha", 1)
        beta = self.row("beta", 2)
        delta = self.row("delta", 3)
        legacy = Path(self.git("rev-parse", "--path-format=absolute", "--git-path", "checkpoint-batches/production"))
        legacy.parent.mkdir(parents=True, exist_ok=True)
        _ = legacy.write_text(f"{delta.commit}\tdelta 2 {delta.commit}\nin-flight\t-\n", encoding="utf-8")

        with self.gate(lambda call: self.red(GROUP_X) if "beta" in call.present else self.red()):
            _ = self.batch(alpha, beta)
        self.outcomes(alpha=merge_bisect.Outcome.MERGED, beta=merge_bisect.Outcome.SENT_BACK)
        self.assert_group_entries(alpha)

    def test_green_group_publishes_its_one_tested_tip_once(self) -> None:
        alpha = self.row("alpha", 1)
        beta = self.row("beta", 2)
        with self.gate(lambda _: self.red()):
            result = self.batch(alpha, beta)
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            first_entries = self.entries()
            first_receipts = self.receipts()
            repeated = self.batch(alpha, beta)
        self.assertEqual(repeated.returncode, 0, repeated.stdout + repeated.stderr)
        tested, = self.gates
        self.assertEqual(tested.present, frozenset({"alpha", "beta"}))
        self.assertEqual(self.origin_tip(), tested.commit)
        self.assertEqual(self.entries(), first_entries)
        self.assertEqual(self.receipts(), first_receipts)
        self.assertEqual(self.reload_part.call_args_list, [call(self.group().group_id)] * 2)
        self.assert_group_entries(alpha, beta)
        self.outcomes(alpha=merge_bisect.Outcome.MERGED, beta=merge_bisect.Outcome.MERGED)

    def gates_after_main_move(self, move: Callable[[], str], alpha: GroupRow, beta: GroupRow) -> str:
        """Run a green group while main moves during its first gate, and return the new main commit."""
        moved: list[str] = []

        def gate(_: GroupGateCall) -> tuple[int, str]:
            if not moved:
                moved.append(move())
            return self.red()

        with self.gate(gate):
            result = self.batch(alpha, beta)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.outcomes(alpha=merge_bisect.Outcome.MERGED, beta=merge_bisect.Outcome.MERGED)
        for commit in (moved[0], alpha.commit, beta.commit):
            self.assertEqual(self.git("merge-base", "--is-ancestor", commit, self.origin_tip()), "")
        self.assert_group_entries(alpha, beta)
        return self.last_batch_output

    def push_empty_main_commit(self) -> str:
        writer = self.root / "empty-main-writer"
        _ = self.git("clone", "-b", "main", str(self.origin), str(writer), cwd=self.root)
        _ = self.git("-c", "user.name=Checkpoint Test", "-c", "user.email=checkpoint@example.invalid",
                     "commit", "--allow-empty", "-m", "an empty commit", cwd=writer)
        _ = self.git("push", "origin", "main", cwd=writer)
        return self.git("rev-parse", "HEAD", cwd=writer)

    def test_a_document_move_publishes_the_green_group_with_no_retest(self) -> None:
        output = self.gates_after_main_move(lambda: self.push_main_change("docs/guide.md", "Guide\n"),
                                            self.row("alpha", 1), self.row("beta", 2))
        self.assertIn("main moved only by documents", output)
        self.assertEqual(len(self.gates), 1)

    def test_a_settings_move_publishes_the_green_group_with_no_retest(self) -> None:
        output = self.gates_after_main_move(
            lambda: self.push_main_change("config/alpha.conf", "limit=2\n", "tune(alpha): limit=2"),
            self.row("alpha", 1), self.row("beta", 2))
        self.assertIn("main moved only by settings commits", output)
        self.assertEqual(len(self.gates), 1)

    def test_an_empty_main_commit_publishes_the_green_group_with_no_retest(self) -> None:
        output = self.gates_after_main_move(self.push_empty_main_commit, self.row("alpha", 1), self.row("beta", 2))
        self.assertIn("main moved with no file change", output)
        self.assertEqual(len(self.gates), 1)

    def test_a_move_of_a_document_that_a_row_test_names_tests_the_group_again(self) -> None:
        beta = self.row("beta", 2, path="scripts/test_guide.py", content='GUIDE = "docs/guide.md"\n')
        _ = self.gates_after_main_move(lambda: self.push_main_change("docs/guide.md", "Guide\n"), self.row("alpha", 1), beta)
        self.assertEqual(len(self.gates), 2)

    def test_a_move_with_one_code_commit_tests_the_group_once_more(self) -> None:
        def move() -> str:
            _ = self.push_main_change("docs/guide.md", "Guide\n")
            writer = self.root / "main-fix-writer"
            self.write(writer, "src/fix.txt", "Fix\n")
            _ = self.git("add", "src/fix.txt", cwd=writer)
            _ = self.git("commit", "-m", "a code change", cwd=writer)
            _ = self.git("push", "origin", "main", cwd=writer)
            return self.git("rev-parse", "HEAD", cwd=writer)

        _ = self.gates_after_main_move(move, self.row("alpha", 1), self.row("beta", 2))
        self.assertEqual(len(self.gates), 2)

    def test_docs_only_group_skips_missing_merge_test_program(self) -> None:
        self.production_doc(merge_tests_line="- **Merge tests:** `missing-checkpoint-gate`", change_review=self.review)
        alpha = self.row("alpha", 1, path="docs/alpha.md")
        beta = self.row("beta", 2, path="doc/README.md")

        with self.gate(lambda _: self.red("unexpected test")):
            result = self.batch(alpha, beta)

        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("test: skipped — docs-only (2 Markdown files)", result.stdout)
        self.assertEqual(self.gates, [])
        self.outcomes(alpha=merge_bisect.Outcome.MERGED, beta=merge_bisect.Outcome.MERGED)

    def test_group_reload_keeps_the_code_lock_through_the_named_import(self) -> None:
        result = self.invoke_group_reload_image("""\
import fcntl
from importlib.abc import MetaPathFinder
import os
from pathlib import Path
from unittest import TestCase
from scripts import production
from scripts.lib import main_push_lock, waiting_rows
from scripts.production import gate, land_queue, merge_checkpoint
assert str(os.getpid()) == os.environ['FIXTURE_RUNNER_PID']
assert sys.argv[1:] == ['run-group', 'g-fixture']
_, merge_word, code_word = os.environ[merge_checkpoint.GROUP_RELOAD_ENV].split()
checkout = Path.cwd()
merge_path = main_push_lock.common_directory(checkout) / 'showrunner-merge-example.lock'
code_path = waiting_rows.journal_path().with_suffix('.lock')
for path, word in ((merge_path, merge_word), (code_path, code_word)):
    assert os.path.samestat(path.stat(), os.fstat(int(word)))
    with path.open('a') as other, TestCase().assertRaises(BlockingIOError):
        fcntl.flock(other, fcntl.LOCK_EX | fcntl.LOCK_NB)

imported = False

class CheckImportLock(MetaPathFinder):
    def find_spec(self, fullname, path=None, target=None):
        global imported
        if fullname == 'scripts.production.merge_checkpoint':
            with code_path.open('a') as other, TestCase().assertRaises(BlockingIOError):
                fcntl.flock(other, fcntl.LOCK_EX | fcntl.LOCK_NB)
            imported = True
        return None

def run_claim(group_id, *, inherited_merge_fd, daily_limit_words):
    from scripts.production import merge_checkpoint
    assert imported
    assert merge_checkpoint is sys.modules['scripts.production.merge_checkpoint']
    assert (group_id, inherited_merge_fd, daily_limit_words) == ('g-fixture', int(merge_word), '')
    assert not os.get_inheritable(inherited_merge_fd)
    with main_push_lock.merge_lock(checkout, 'example', inherited_fd=inherited_merge_fd):
        assert main_push_lock.held_merge_lock_fds() == (inherited_merge_fd,)
    with gate.hold_checkout_code(fcntl.LOCK_EX | fcntl.LOCK_NB):
        pass
    return 0

del production.merge_checkpoint
del sys.modules['scripts.production.merge_checkpoint']
sys.meta_path.insert(0, CheckImportLock())
land_queue.run_claim = run_claim
raise SystemExit(merge_checkpoint.main())
""")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)


if __name__ == "__main__":
    _ = unittest.main()
