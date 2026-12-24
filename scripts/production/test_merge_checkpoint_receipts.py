"""Exercise checkpoint merges against disposable repositories and command stubs."""

from __future__ import annotations

from scripts.direct import progress_history
from scripts.direct.recorder_fixture import invoke_recorder
from scripts.production import staff
from scripts.production.cli_fixture import process_boundary

import json
import os
from unittest.mock import patch
import subprocess
import sys
import unittest
from typing import cast, final


# Importable once merge_checkpoint has put scripts/lib on the path.


from scripts.production.checkpoint_run_test_support import use_forked_publisher
from scripts.production.merge_checkpoint_test_support import MergeCheckpointFixture, SCRIPT, configure_test_environment
from scripts.lib.test_hang_guard import TEST_HANG_GUARD_SECS


def setUpModule() -> None:
    configure_test_environment()
    use_forked_publisher()


@final
class MergeCheckpointTests(MergeCheckpointFixture):
    # Keep the unit CLI process boundary.
    @process_boundary
    def test_checkpoint_receipt_names_pushed_merge_and_source_once_on_retry(self) -> None:
        checkpoint = self.checkpoint()
        first = self.run_checkpoint(checkpoint)
        self.assertEqual(first.process.returncode, 0, first.process.stdout + first.process.stderr)
        merge = self.git("rev-parse", "HEAD")
        receipt, = self.receipts()
        self.assertEqual((receipt["project"], receipt["phase_id"], receipt["merge_commit"],
                          receipt["source_checkpoint"], receipt["target_branch"]),
                         ("hana", "2", merge, checkpoint, "production"))
        self.assertEqual(receipt["timestamp_epoch"], float(self.git("show", "-s", "--format=%ct", merge)))
        self.assertTrue(str(receipt["merged_at"]).endswith("+00:00"))
        retried = self.run_checkpoint(checkpoint)
        self.assertEqual(retried.process.returncode, 0, retried.process.stdout + retried.process.stderr)
        self.assertEqual(self.receipts(), [receipt])
        readback = subprocess.run([sys.executable, str(SCRIPT.parent.parent / "direct" / "progress_history.py"),
                                   "receipts", "--project", "hana", "--merge-commit", merge], cwd=self.checkout, env=self.env,
                                  capture_output=True, text=True, check=False, timeout=TEST_HANG_GUARD_SECS)
        self.assertEqual(readback.returncode, 0, readback.stderr)
        report = cast(dict[str, object], json.loads(readback.stdout))
        self.assertEqual((report["covered_n"], report["missing_n"], report["receipts"]), (1, 0, [receipt]))
    def test_rolled_back_checkpoint_writes_no_receipt(self) -> None:
        checkpoint = self.checkpoint()
        _ = (self.state / "fail-checkpoint-test").touch()
        failed = self.run_checkpoint(checkpoint)
        self.assertNotEqual(failed.process.returncode, 0)
        self.assertEqual(self.git("rev-parse", "HEAD"), failed.before)
        self.assertEqual(self.receipts(), [])
    def test_abbreviated_checkpoint_keeps_full_hash_wait_attribution_and_receipt(self) -> None:
        checkpoint = self.checkpoint()
        short = self.git("rev-parse", "--short", checkpoint, cwd=self.unit)
        session = self.start_history_run("abbreviated-checkpoint", self.unit)
        _ = self.record_history("start-phase", "--session-dir", str(session), "--phase-id", "2", "--phase-title", "Gate")
        _ = self.record_history("checkpoint", "--session-dir", str(session), "--phase", "2", "--commit", checkpoint)
        _ = self.record_history("finish-phase", "--session-dir", str(session), "--phase-id", "2", "--status", "completed")

        merged = self.run_checkpoint(short)
        self.assertEqual(merged.process.returncode, 0, merged.process.stdout + merged.process.stderr)
        report = self.record_history("waits")
        self.assertEqual(report["attribution_miss_n"], 0)
        wait, = cast(list[dict[str, object]], report["waits"])
        attribution = cast(dict[str, object], wait["wait_attribution"])
        self.assertEqual(attribution["state"], "CheckpointPhase")
        self.assertEqual(wait["checkpoint_commit"], checkpoint)
        phase, = cast(list[dict[str, object]], report["phases"])
        self.assertEqual(wait["phase_instance_id"], phase["phase_instance_id"])
        receipt, = self.receipts()
        self.assertEqual(receipt["source_checkpoint"], checkpoint)

        retried = self.run_checkpoint(checkpoint)
        self.assertEqual(retried.process.returncode, 0, retried.process.stdout + retried.process.stderr)
        self.assertEqual(self.receipts(), [receipt])
    def test_child_receipt_survives_retry_and_rebuilds_a_missed_write(self) -> None:
        _ = self.child_production()
        checkpoint = self.checkpoint()
        first = self.run_handoff(self.git("rev-parse", "--short", checkpoint, cwd=self.unit))
        self.assertEqual(first.returncode, 0, first.stdout + first.stderr)
        merge = self.git("rev-parse", "HEAD")
        receipt, = self.receipts()
        self.assertEqual((receipt["merge_commit"], receipt["source_checkpoint"], receipt["issue"]),
                         (merge, checkpoint, "example-style hand-off"))
        retried = self.run_handoff(checkpoint)
        self.assertEqual(retried.returncode, 0, retried.stdout + retried.stderr)
        self.assertEqual(self.receipts(), [receipt])
        (self.root / "history" / "merge_receipts.jsonl").unlink()
        recovered = self.run_handoff(checkpoint)
        self.assertEqual(recovered.returncode, 0, recovered.stdout + recovered.stderr)
        self.assertEqual(self.receipts(), [receipt])
    def test_receipt_reader_names_a_merge_that_has_no_receipt(self) -> None:
        checkpoint = self.checkpoint()
        _ = self.git("merge", "--no-ff", "-m", "fixture merge without recording", checkpoint)
        merge = self.git("rev-parse", "HEAD")
        result = subprocess.run([sys.executable, str(SCRIPT.parent.parent / "direct" / "progress_history.py"),
                                 "receipts", "--merge-commit", merge], cwd=self.checkout, env=self.env,
                                capture_output=True, text=True, check=False, timeout=TEST_HANG_GUARD_SECS)
        self.assertEqual(result.returncode, 0, result.stderr)
        report = cast(dict[str, object], json.loads(result.stdout))
        self.assertEqual((report["covered_n"], report["missing_n"], report["missing"]),
                         (0, 1, [{"state": "ReceiptMissing", "merge_commit": merge}]))
    def test_gate_wait_uses_the_units_named_phase_and_closes_on_red(self) -> None:
        director = next(row for row in staff.local_snapshot().find(kind="unit") if row.name == "alpha")
        checkpoint = self.checkpoint()
        session = self.root / "unit-runs" / "alpha-run"
        recorder = SCRIPT.parent.parent / "direct" / "progress_history.py"
        for arguments in (
            ["start-run", "--session-dir", str(session), "--working-dir", str(self.unit),
             "--main-family", "codex", "--main-model", "fixture", "--main-effort", "high",
             "--main-session-id", str(director.current_session)],
            ["start-phase", "--session-dir", str(session), "--phase-id", "2", "--phase-title", "Gate"],
            ["checkpoint", "--session-dir", str(session), "--phase", "2", "--commit", checkpoint],
            ["start-phase", "--session-dir", str(session), "--phase-id", "3", "--phase-title", "Parallel"],
        ):
            result = subprocess.run([sys.executable, str(recorder), *arguments], cwd=self.unit, env=self.env,
                                    capture_output=True, text=True, check=False, timeout=TEST_HANG_GUARD_SECS)
            self.assertEqual(result.returncode, 0, result.stderr)
        _ = (self.state / "fail-checkpoint-test").touch()
        failed = self.run_checkpoint(checkpoint)
        self.assertNotEqual(failed.process.returncode, 0)
        rows = [cast(dict[str, object], json.loads(line)) for line in
                (self.root / "history" / "runs" / "alpha-run.jsonl").read_text().splitlines()]
        rows.extend(cast(dict[str, object], json.loads(line)) for line in
                    (self.root / "history" / "wait_attribution.jsonl").read_text().splitlines())
        started, = [row for row in rows if row["event_type"] == "wait_started"]
        finished, = [row for row in rows if row["event_type"] == "wait_finished"]
        phase, = [row for row in rows if row["event_type"] == "phase_started" and row["phase_id"] == "2"]
        self.assertEqual((started["wait_kind"], started["phase_instance_id"], started["unit"], started["owner_session"]),
                         ("WaitingForMergeGate", phase["phase_instance_id"], "alpha", director.current_session))
        self.assertEqual(started["wait_id"], finished["wait_id"])
        self.assertEqual(cast(dict[str, object], finished["wait_end"])["state"], "Finished")

        (self.state / "fail-checkpoint-test").unlink()
        refusal = SystemExit("wait refused " + chr(0xD800))
        with patch.object(progress_history, "start_checkpoint_wait", side_effect=refusal):
            merged = self.run_checkpoint(checkpoint)
        self.assertEqual(merged.process.returncode, 0, merged.process.stdout + merged.process.stderr)
        self.assertIn(r"wait: NotRecorded — wait refused \ud800", merged.process.stdout)

    def test_merge_after_phase_finish_records_the_checkpoint_instances_gate_wait(self) -> None:
        checkpoint = self.checkpoint()
        session = self.root / "unit-runs" / "finished-alpha"
        recorder = SCRIPT.parent.parent / "direct" / "progress_history.py"
        for arguments in (
            ["start-run", "--session-dir", str(session), "--working-dir", str(self.unit),
             "--main-family", "codex", "--main-model", "fixture", "--main-session-id", "unit-director"],
            ["start-phase", "--session-dir", str(session), "--phase-id", "2", "--phase-title", "Finished"],
            ["checkpoint", "--session-dir", str(session), "--phase", "2", "--commit", checkpoint],
            ["finish-phase", "--session-dir", str(session), "--phase-id", "2", "--status", "completed"],
        ):
            recorded = subprocess.run([sys.executable, str(recorder), *arguments], env=self.env, cwd=self.unit,
                                      capture_output=True, text=True, check=False, timeout=TEST_HANG_GUARD_SECS)
            self.assertEqual(recorded.returncode, 0, recorded.stderr)
        merged = self.run_checkpoint(checkpoint)
        self.assertEqual(merged.process.returncode, 0, merged.process.stdout + merged.process.stderr)
        read = subprocess.run([sys.executable, str(recorder), "waits", "--session-dir", str(session)],
                              env=self.env, cwd=self.unit, capture_output=True, text=True, check=False, timeout=TEST_HANG_GUARD_SECS)
        self.assertEqual(read.returncode, 0, read.stderr)
        report = cast(dict[str, object], json.loads(read.stdout))
        wait, = cast(list[dict[str, object]], report["waits"])
        phase, = cast(list[dict[str, object]], report["phases"])
        self.assertEqual((wait["wait_kind"], wait["phase_instance_id"], phase["wait_n"]),
                         ("WaitingForMergeGate", phase["phase_instance_id"], 1))
        self.assertEqual(cast(dict[str, object], wait["wait_end"])["state"], "Finished")
    def assert_active_phase_wait(self, across_runs: bool, checkpoint_events: int) -> None:
        checkpoint = self.checkpoint(push=False)
        first = self.start_history_run("first", self.unit)
        _ = self.record_history("start-phase", "--session-dir", str(first), "--phase-id", "2", "--phase-title", "First")
        if checkpoint_events:
            _ = self.record_history("checkpoint", "--session-dir", str(first), "--phase", "2", "--commit", checkpoint)
        _ = self.record_history("finish-phase", "--session-dir", str(first), "--phase-id", "2", "--status", "completed")
        if across_runs:
            _ = self.record_history("finish-run", "--session-dir", str(first), "--status", "completed")
        second = self.start_history_run("second", self.unit) if across_runs else first
        _ = self.record_history("start-phase", "--session-dir", str(second), "--phase-id", "2", "--phase-title", "Second")
        if checkpoint_events == 2:
            _ = self.record_history("checkpoint", "--session-dir", str(second), "--phase", "2", "--commit", checkpoint)

        with patch.dict(os.environ, self.env, clear=True):
            attribution = progress_history.resolve_checkpoint(checkpoint, self.unit, "2")
        started = invoke_recorder(["start-checkpoint-wait", "--commit", checkpoint, "--working-dir", str(self.unit),
                                   "--phase-id", "2", "--unit", "alpha"], self.env, self.unit, check=True)
        _ = self.record_history("finish-external-wait", "--wait-id", started.stdout.strip())
        report = self.record_history("waits")
        phases = cast(list[dict[str, object]], report["phases"])
        waits = cast(list[dict[str, object]], report["waits"])
        self.assertEqual(len(phases), 2)
        self.assertEqual(phases[0]["run_id"] != phases[1]["run_id"], across_runs)
        if checkpoint_events == 1:
            assert isinstance(attribution, progress_history.ResolvedCheckpointPhase)
            expected = phases[0]["run_id"], phases[0]["phase_instance_id"]
            self.assertEqual((attribution.identity["run_id"], attribution.identity["phase_instance_id"]), expected)
            self.assertEqual(len(waits), 1)
            self.assertEqual((waits[0]["run_id"], waits[0]["phase_instance_id"]), expected)
            self.assertEqual([phase["wait_n"] for phase in phases], [1, 0])
        else:
            assert isinstance(attribution, progress_history.UnresolvedWaitAttribution)
            self.assertEqual(len(attribution.candidates), 2)
            self.assertIn(f"has {checkpoint_events} records", attribution.reason)
            self.assertEqual(waits, [])
            self.assertEqual(report["missing_record_n"], 1)
            for phase in phases:
                self.assertEqual(phase["state"], "UncertainCoverage")
                self.assertNotIn("wait_n", phase)
                self.assertTrue(phase["reason"])
                self.assertTrue(phase["candidates"])

    def test_checkpoint_event_selects_the_first_repeated_phase_instance(self) -> None:
        for across_runs in (False, True):
            for second_active in (False, True):
                with self.subTest(across_runs=across_runs, second_active=second_active):
                    # Each matrix cell owns a disposable repository and history root.
                    fixture = MergeCheckpointTests("runTest")
                    fixture.setUp()
                    try:
                        if second_active:
                            fixture.assert_active_phase_wait(across_runs, 1)
                        else:
                            fixture.assert_checkpoint_provenance(across_runs=across_runs, second_active=False,
                                                                 checkpoint_events=1)
                    finally:
                        self.assertTrue(fixture.doCleanups())
    def test_missing_or_duplicate_checkpoint_events_make_every_candidate_uncertain(self) -> None:
        for across_runs in (False, True):
            for second_active in (False, True):
                for checkpoint_events in (0, 2):
                    with self.subTest(across_runs=across_runs, second_active=second_active, checkpoint_events=checkpoint_events):
                        fixture = MergeCheckpointTests("runTest")
                        fixture.setUp()
                        try:
                            if second_active:
                                fixture.assert_active_phase_wait(across_runs, checkpoint_events)
                            else:
                                fixture.assert_checkpoint_provenance(across_runs=across_runs, second_active=False,
                                                                     checkpoint_events=checkpoint_events)
                        finally:
                            self.assertTrue(fixture.doCleanups())
    def test_child_handoff_wait_has_production_ownership_without_phase_coverage(self) -> None:
        _ = self.child_production()
        # A real child run may have phases; its branch checkpoint still belongs to the production.
        session = self.start_history_run("child", self.unit)
        _ = self.record_history("start-phase", "--session-dir", str(session), "--phase-id", "2", "--phase-title", "Child unit")
        checkpoint = self.checkpoint()
        merged = self.run_handoff(checkpoint)
        self.assertEqual(merged.returncode, 0, merged.stdout + merged.stderr)
        report = self.record_history("waits")
        wait, = cast(list[dict[str, object]], report["waits"])
        attribution = cast(dict[str, object], wait["wait_attribution"])
        self.assertEqual(attribution["state"], "ProductionHandoff")
        self.assertTrue(attribution["reason"])
        self.assertNotIn("phase_instance_id", wait)
        self.assertEqual(report["missing_record_n"], 0)
        phase, = cast(list[dict[str, object]], report["phases"])
        self.assertEqual((phase["state"], phase["wait_n"]), ("Covered", 0))


if __name__ == "__main__":
    _ = unittest.main()
