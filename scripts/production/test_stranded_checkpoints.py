"""Tests for checkpoint evidence and the checkpoint store."""

from __future__ import annotations

import io
import json
import os
import shlex
import subprocess
import sys
import time
from collections.abc import Callable
from pathlib import Path
from types import SimpleNamespace
from typing import cast
from unittest.mock import ANY, patch

from scripts.agents import remote, retirement_journal
from scripts.lib.git_test_support import commit_repository
from scripts.production import checkpoint_store, land_runs, production_doc, staff, stranded_checkpoints
from scripts.production.cli_fixture import invoke_cli
from scripts.production.staff_test_support import StaffTestCase, fixture_member


class StrandedCheckpointTests(StaffTestCase):
    def git(self, repo: Path, *arguments: str) -> str:
        return subprocess.run(["git", "-C", str(repo), *arguments], check=True,
                              capture_output=True, text=True).stdout.strip()

    def checkpoint_repository(self) -> tuple[Path, str]:
        repo = self.root / "repo"
        repo.mkdir()
        _ = self.git(repo, "init", "-qb", "main")
        main = commit_repository(repo, "Main", allow_empty=True)
        _ = self.git(repo, "update-ref", "refs/remotes/origin/main", main)
        return repo, main

    def test_checkpoint_carried_by_a_queued_or_running_commit_is_in_merge(self) -> None:
        repo, _ = self.checkpoint_repository()
        earlier = commit_repository(repo, "Checkpoint", allow_empty=True)
        carrier = commit_repository(repo, "Merge tip", allow_empty=True)
        unrelated = self.git(repo, "commit-tree", "HEAD^{tree}", "-m", "Independent checkpoint")
        record = checkpoint_store.OpenCheckpoint(
            "unit", staff.StaffId("unit"), staff.StaffId("parent"), "10", earlier, 10, repo)
        for evidence in (stranded_checkpoints.MergeEvidence((carrier,), (), ()),
                         stranded_checkpoints.MergeEvidence((), (carrier,), ())):
            with self.subTest(evidence=evidence):
                self.assertIsInstance(stranded_checkpoints.checkpoint_state(record, evidence),
                                      stranded_checkpoints.CheckpointInMerge)
                self.assertIsInstance(stranded_checkpoints.checkpoint_state(record._replace(commit=unrelated), evidence),
                                      stranded_checkpoints.CheckpointOutsideMerge)
        missing = stranded_checkpoints.MergeEvidence(("1" * 40,), (), ())
        self.assertIsInstance(stranded_checkpoints.checkpoint_state(record, missing),
                              stranded_checkpoints.CheckpointOutsideMerge)

    def test_foreign_queue_row_does_not_hide_local_carry_evidence(self) -> None:
        repo, main = self.checkpoint_repository()
        commit = commit_repository(repo, "Checkpoint", allow_empty=True)
        carrier = commit_repository(repo, "Carrier", allow_empty=True)
        foreign = self.root / "foreign"
        foreign.mkdir()
        _ = self.git(foreign, "init", "-qb", "main")
        foreign_commit = commit_repository(foreign, "Foreign", allow_empty=True)
        gate = self.root / "gate"
        gate.mkdir()
        added = "2026-11-15T17:55:00+00:00"
        _ = (gate / "land_queue.json").write_text(json.dumps([
            dict(label="foreign", batch="", commits=[foreign_commit], added=added),
            dict(label="local", batch="", commits=[carrier], added=added),
        ]))
        record = checkpoint_store.OpenCheckpoint(
            "unit", staff.StaffId("unit"), staff.StaffId("owner"), "1", commit, 10, repo)
        with patch.dict(os.environ, {"GATE_STATE_DIR": str(gate)}):
            evidence = stranded_checkpoints.lands()
        assert isinstance(evidence, stranded_checkpoints.MergeEvidence), evidence
        self.assertIsInstance(stranded_checkpoints.checkpoint_state(record, evidence),
                              stranded_checkpoints.CheckpointQueued)
        _ = self.git(repo, "update-ref", "-d", "refs/remotes/origin/main", main)
        self.assertIsInstance(stranded_checkpoints.checkpoint_state(record, evidence),
                              checkpoint_store.EvidenceUnavailable)

    def test_queue_uses_the_carrier_checkout_and_requires_its_tip(self) -> None:
        repo, _ = self.checkpoint_repository()
        checkpoint = commit_repository(repo, "Checkpoint", allow_empty=True)
        checkout = self.root / "showrunner-checkout"
        _ = self.git(repo, "clone", "--quiet", str(repo), str(checkout))
        _ = self.git(repo, "remote", "add", "origin", "git@code.example:team/repo.git")
        _ = self.git(checkout, "remote", "set-url", "origin", "https://code.example/team/repo")
        carrier = commit_repository(checkout, "Carrier", allow_empty=True)
        record = checkpoint_store.OpenCheckpoint(
            "unit", staff.StaffId("unit"), staff.StaffId("parent"), "1", checkpoint, 10, repo)
        gate = self.root / "gate"
        gate.mkdir()
        line = gate / "land_queue.json"
        row = dict(label="showrunner checkpoint", batch="", commits=[carrier], repository=str(checkout),
                   added="2026-11-15T17:55:00+00:00")
        with patch.dict(os.environ, {"GATE_STATE_DIR": str(gate)}):
            _ = line.write_text(json.dumps([row]))
            evidence = stranded_checkpoints.lands()
            assert isinstance(evidence, stranded_checkpoints.MergeEvidence), evidence
            self.assertIsInstance(stranded_checkpoints.checkpoint_state(record, evidence),
                                  stranded_checkpoints.CheckpointQueued)

            _ = line.write_text(json.dumps([{**row, "commits": ["f" * 40]}]))
            evidence = stranded_checkpoints.lands()
            assert isinstance(evidence, stranded_checkpoints.MergeEvidence), evidence
            unknown = stranded_checkpoints.checkpoint_state(record, evidence)
            assert isinstance(unknown, checkpoint_store.EvidenceUnavailable), unknown
            self.assertIn(str(checkout), unknown.reason)

            _ = self.git(checkout, "remote", "set-url", "origin", str(self.root / "another-repository"))
            self.assertIsInstance(stranded_checkpoints.checkpoint_state(record, evidence),
                                  stranded_checkpoints.CheckpointOutsideMerge)

    def test_running_merge_uses_its_production_checkout(self) -> None:
        repo, _ = self.checkpoint_repository()
        checkpoint = commit_repository(repo, "Checkpoint", allow_empty=True)
        checkout = self.root / "showrunner-checkout"
        _ = self.git(repo, "clone", "--quiet", str(repo), str(checkout))
        _ = self.git(repo, "remote", "add", "origin", "ssh://git@code.example/team/repo.git")
        _ = self.git(checkout, "remote", "set-url", "origin", "https://code.example/team/repo")
        carrier = commit_repository(checkout, "Running carrier", allow_empty=True)
        gate = self.root / "gate"
        gate.mkdir()
        _ = (gate / "land_queue.json").write_text("[]")
        record = checkpoint_store.OpenCheckpoint(
            "unit", staff.StaffId("unit"), staff.StaffId("parent"), "1", checkpoint, 10, repo)
        command = "\0".join(("python", "/tool/scripts/production/merge_checkpoint.py", "--production", "runner"))
        with (patch.dict(os.environ, {"GATE_STATE_DIR": str(gate)}),
              patch.object(stranded_checkpoints, "read_proc_text", return_value=command),
              patch.object(production_doc, "read_production", return_value=SimpleNamespace(checkout=checkout)) as production,
              land_runs.landing((carrier,))):
            evidence = stranded_checkpoints.lands()
            production.assert_called_once_with("runner")
        assert isinstance(evidence, stranded_checkpoints.MergeEvidence), evidence
        self.assertIsInstance(stranded_checkpoints.checkpoint_state(record, evidence),
                              stranded_checkpoints.CheckpointInMerge)

    def test_unreadable_queue_destination_defers_only_its_matching_checkpoint(self) -> None:
        repo, _ = self.checkpoint_repository()
        checkpoint = commit_repository(repo, "Checkpoint", allow_empty=True)
        failed = fixture_member("showrunner", name="stale-destination")
        active = fixture_member("showrunner", name="other-destination")
        gate = self.root / "gate"
        gate.mkdir()
        _ = (gate / "land_queue.json").write_text(json.dumps([
            {"label": "Stale queue row", "destination": failed.name, "commits": ["1" * 40], "batch": "",
             "added": "2026-11-15T17:55:00+00:00"}]))
        record = checkpoint_store.OpenCheckpoint(
            "unit", staff.StaffId("unit"), failed.id, "1", checkpoint, 10, repo)
        with patch.dict(os.environ, {"GATE_STATE_DIR": str(gate)}):
            evidence = stranded_checkpoints.lands()
        assert isinstance(evidence, stranded_checkpoints.MergeEvidence), evidence
        unknown = stranded_checkpoints.checkpoint_state(record, evidence)
        assert isinstance(unknown, checkpoint_store.EvidenceUnavailable), unknown
        self.assertIn(failed.name, unknown.reason)
        self.assertIsInstance(stranded_checkpoints.checkpoint_state(record._replace(parent=active.id), evidence),
                              stranded_checkpoints.CheckpointOutsideMerge)

    def test_delayed_writes_reconcile_the_checkpoint_and_phase_drop(self) -> None:
        repo, main = self.checkpoint_repository()
        first = commit_repository(repo, "Older independent checkpoint", allow_empty=True)
        latest = self.git(repo, "commit-tree", f"{main}^{{tree}}", "-p", main, "-m", "Newer independent checkpoint")
        state = self.root / "stall-watch"
        older = checkpoint_store.OpenCheckpoint(
            "unit", staff.StaffId("unit"), staff.StaffId("parent"), "1", first, 20, repo, event_id="older")
        newer = older._replace(commit=latest, checkpoint_time=40, event_id="newer")
        slot = {"unit_id": older.unit_id, "phase": older.phase}
        self.assertTrue(stranded_checkpoints.save_checkpoint(state, newer))
        self.assertTrue(stranded_checkpoints.save_checkpoint(state, older))
        self.assertEqual(checkpoint_store.open_checkpoints(state).records, (newer, older))
        self.assertFalse(stranded_checkpoints.save_checkpoint(
            state, older._replace(commit=main, checkpoint_time=15, event_id="older-ancestor")))
        self.assertTrue(checkpoint_store.apply_change(
            state, {**slot, "action": "void", "event_id": "void", "event_time": 30,
                    "commit": older.commit, "time": 20, "voided_event_id": "older"}))
        self.assertEqual(checkpoint_store.open_checkpoints(state).records, (newer,))
        self.assertFalse(stranded_checkpoints.save_checkpoint(state, older))

        self.assertTrue(checkpoint_store.apply_change(
            state, {**slot, "action": "drop", "event_id": "drop", "event_time": 35}))
        self.assertFalse(stranded_checkpoints.save_checkpoint(
            state, older._replace(checkpoint_time=34, event_id="before-drop")))
        self.assertTrue(stranded_checkpoints.save_checkpoint(
            state, older._replace(checkpoint_time=36, event_id="after-drop")))
        self.assertEqual([item.checkpoint_time for item in checkpoint_store.open_checkpoints(state).records], [40, 36])

        self.assertTrue(checkpoint_store.apply_change(
            state, {**slot, "action": "void", "event_id": "later-void", "event_time": 50,
                    "commit": older.commit, "time": 45, "voided_event_id": "in-transit"}))
        self.assertFalse(stranded_checkpoints.save_checkpoint(
            state, older._replace(checkpoint_time=45, event_id="in-transit")))

    def test_divergent_checkpoints_stay_open_and_close_independently(self) -> None:
        repo, main = self.checkpoint_repository()
        first = commit_repository(repo, "First checkpoint", allow_empty=True)
        second = self.git(repo, "commit-tree", f"{main}^{{tree}}", "-p", main, "-m", "Another checkpoint")
        successor = self.git(repo, "commit-tree", f"{main}^{{tree}}", "-p", second, "-m", "Contains the second")
        state = self.root / "stall-watch"
        oldest = checkpoint_store.OpenCheckpoint(
            "unit", staff.StaffId("unit"), staff.StaffId("owner"), "1", first, 10, repo)
        middle = oldest._replace(commit=second, checkpoint_time=20)
        latest = oldest._replace(commit=successor, checkpoint_time=30)
        for record in (oldest, middle, latest):
            self.assertTrue(stranded_checkpoints.save_checkpoint(state, record))
        self.assertEqual(checkpoint_store.open_checkpoints(state).records, (latest, oldest))
        slot = checkpoint_store.checkpoint_path(state, oldest.unit_id, oldest.phase)
        self.assertTrue(checkpoint_store.replace_checkpoint(slot, oldest, checkpoint_store.CheckpointAbsent()))
        self.assertEqual(checkpoint_store.open_checkpoints(state).records, (latest,))

    def test_merge_row_with_no_commits_or_batch_is_unavailable(self) -> None:
        gate = self.root / "gate"
        gate.mkdir()
        line = gate / "land_queue.json"
        _ = line.write_text(json.dumps([
            {"label": "owner empty", "commits": [], "batch": "", "added": "2026-11-15T17:55:00+00:00"}]))
        with patch.dict(os.environ, {"GATE_STATE_DIR": str(gate)}):
            result = stranded_checkpoints.lands()
        assert isinstance(result, checkpoint_store.EvidenceUnavailable), result
        self.assertIn(str(line), result.reason)

    def test_landed_result_closes_a_checkpoint_without_git(self) -> None:
        record = checkpoint_store.OpenCheckpoint(
            "unit", staff.StaffId("unit"), staff.StaffId("parent"), "10", "a" * 40, 10,
            self.root / "missing-repo", repository_host="mac")
        evidence = stranded_checkpoints.MergeEvidence((), (), (record.commit,))
        with patch.object(subprocess, "run", side_effect=AssertionError("A landed checkpoint ran Git.")):
            self.assertIsInstance(stranded_checkpoints.checkpoint_state(record, evidence),
                                  stranded_checkpoints.CheckpointLanded)

    def test_checkpoint_and_merge_reads_reject_nonregular_files(self) -> None:
        state = self.root / "stall-watch"
        record = checkpoint_store.OpenCheckpoint(
            "unit", staff.StaffId("unit"), staff.StaffId("parent"), "10", "a" * 40, 10, self.root)
        slot = checkpoint_store.checkpoint_path(state, record.unit_id, record.phase)
        slot.parent.mkdir(parents=True)
        os.mkfifo(slot)
        gate = self.root / "gate"
        gate.mkdir()
        line = gate / "land_queue.json"
        line.mkdir()
        with patch.dict(os.environ, {"GATE_STATE_DIR": str(gate)}):
            for path, result in ((slot, checkpoint_store.read_checkpoint(slot)), (line, stranded_checkpoints.lands())):
                assert isinstance(result, checkpoint_store.EvidenceUnavailable), result
                self.assertIn(str(path), result.reason)
                self.assertIn("expected a regular file", result.reason)

    def test_remote_git_calls_share_the_checkpoints_deadline(self) -> None:
        record = checkpoint_store.OpenCheckpoint(
            "unit", staff.StaffId("unit"), staff.StaffId("parent"), "10", "a" * 40, 10,
            self.root / "remote-repo", repository_host="mac")
        evidence = stranded_checkpoints.MergeEvidence(("b" * 40,), (), ())
        clock = [100.0]
        timeouts: list[float] = []

        def remote_git(command: list[str], *, timeout: float, input: str, **_options: object
                       ) -> subprocess.CompletedProcess[str]:
            self.assertEqual((command[0], command[-2]), ("ssh", "mac"))
            git = shlex.split(command[-1])
            self.assertEqual(git[:3], ["git", "-C", str(record.repository)])
            timeouts.append(timeout)
            if git[3] == "merge-base":
                self.assertEqual(input, "")
                clock[0] += 1
                return subprocess.CompletedProcess(command, 1, "", "")
            if git[3] == "cat-file":
                return subprocess.CompletedProcess(command, 0, evidence.queued[0] + " commit\n", "")
            self.assertEqual(git[3:], ["rev-list", "--stdin", "--not", "origin/main"])
            self.assertEqual(input, evidence.queued[0] + "\n")
            return subprocess.CompletedProcess(command, 0, record.commit + "\n", "")

        with (patch.object(time, "monotonic", side_effect=lambda: clock[0]),
              patch.object(subprocess, "run", side_effect=remote_git)):
            self.assertIsInstance(stranded_checkpoints.checkpoint_state(record, evidence, deadline=103),
                                  stranded_checkpoints.CheckpointInMerge)
        self.assertEqual(timeouts, [3, 2, 2])

    def test_ordered_store_writes_keep_a_closed_slot_closed(self) -> None:
        state = self.root / "stall-watch"
        first = checkpoint_store.OpenCheckpoint(
            "unit", staff.StaffId("unit"), staff.StaffId("parent"), "10", "a" * 40, 10, self.root)
        last = first._replace(commit="b" * 40, checkpoint_time=30)
        slot = {"unit_id": first.unit_id, "phase": first.phase}
        save: dict[str, object] = {"action": "save", "event_id": "first", "event_time": 10,
                "record": checkpoint_store.encode_record(first)}
        drop: dict[str, object] = {**slot, "action": "drop", "event_id": "drop", "event_time": 20, "time": 20}
        reopen: dict[str, object] = {"action": "save", "event_id": "reopen", "event_time": 30,
                  "record": checkpoint_store.encode_record(last)}
        path = checkpoint_store.checkpoint_path(state, first.unit_id, first.phase)

        self.assertTrue(checkpoint_store.apply_change(state, drop))
        self.assertFalse(checkpoint_store.apply_change(state, save))
        self.assertIsInstance(checkpoint_store.read_checkpoint(path), checkpoint_store.CheckpointAbsent)
        self.assertTrue(checkpoint_store.apply_change(state, reopen))
        self.assertEqual(checkpoint_store.read_checkpoint(path), last)
        before = path.read_bytes(), path.stat().st_mtime_ns
        self.assertFalse(checkpoint_store.apply_change(state, reopen))
        self.assertFalse(checkpoint_store.apply_change(state, drop))
        self.assertFalse(checkpoint_store.apply_change(
            state, {**slot, "action": "void", "event_id": "old-void", "event_time": 25,
                    "time": 30, "commit": last.commit}))
        self.assertEqual(checkpoint_store.read_checkpoint(path), last)
        self.assertEqual((path.read_bytes(), path.stat().st_mtime_ns), before)
        self.assertTrue(checkpoint_store.apply_change(state, {**drop, "event_id": "close", "event_time": 40}))
        self.assertFalse(stranded_checkpoints.save_checkpoint(state, last, seed=True))
        self.assertIsInstance(checkpoint_store.read_checkpoint(path), checkpoint_store.CheckpointAbsent)

    def test_seed_replays_divergent_queued_voided_and_dropped_checkpoints(self) -> None:
        repo, main = self.checkpoint_repository()
        commits = {name: self.git(repo, "commit-tree", f"{main}^{{tree}}", "-p", main, "-m", name)
                   for name in ("older", "latest", "running", "dropped", "existing", "landed", "prior-run")}
        commits["voided"] = self.git(repo, "commit-tree", f"{main}^{{tree}}", "-p", commits["prior-run"], "-m", "voided")
        commits["queued"] = self.git(repo, "commit-tree", f"{main}^{{tree}}", "-p", commits["older"], "-m", "queued")
        parent = fixture_member("showrunner", name="seed-owner")
        unit = fixture_member("unit", name="seed-unit", parent=parent.id,
                              worktree=staff.PresentWorktree("natedev", repo))
        history = self.root / "history"
        runs = history / "runs"
        runs.mkdir(parents=True)

        def checkpoint(phase: str, commit: str, at: int) -> dict[str, object]:
            return {"event_type": "checkpoint", "phase_id": phase, "checkpoint_commit": commit,
                    "timestamp_epoch": at}

        def write_history(name: str, started: int, *events: dict[str, object]) -> None:
            header = {"event_type": "run_started", "run_id": name, "run_started_at": started,
                      "owner_staff_id": unit.id, "working_dir": str(repo)}
            _ = (runs / f"{name}.jsonl").write_text("".join(json.dumps(event) + "\n" for event in (header, *events)))

        write_history("first", 10, checkpoint("10", commits["older"], 20), checkpoint("20", commits["older"], 21),
                      checkpoint("30", commits["older"], 22),
                      checkpoint("50", commits["dropped"], 22), checkpoint("80", commits["prior-run"], 23),
                      {**checkpoint("80", commits["voided"], 24), "event_id": "voided-checkpoint"},
                      {"event_type": "checkpoint_voided", "phase_id": "80", "event_id": "void",
                       "timestamp_epoch": 25, "voided_event_id": "voided-checkpoint"})
        write_history("second", 30, checkpoint("10", commits["latest"], 40), checkpoint("20", main, 41),
                      checkpoint("30", commits["queued"], 42), checkpoint("40", commits["running"], 43),
                      {"event_type": "phase_dropped", "phase_id": "50", "timestamp_epoch": 44},
                      checkpoint("60", commits["existing"], 45), checkpoint("70", commits["landed"], 46))
        state = self.root / "stall-watch"
        preserved = checkpoint_store.OpenCheckpoint(
            unit.name, unit.id, parent.id, "60", commits["older"], 15, repo / ".git",
            checkpoint_store.ReportedCheckpoint(25))
        self.assertTrue(stranded_checkpoints.save_checkpoint(state, preserved))
        prior_run = checkpoint_store.OpenCheckpoint(
            unit.name, unit.id, parent.id, "80", commits["prior-run"], 23, repo / ".git")
        self.assertTrue(stranded_checkpoints.save_checkpoint(state, prior_run))
        self.assertTrue(stranded_checkpoints.save_checkpoint(
            state, prior_run._replace(commit=commits["voided"], checkpoint_time=24, event_id="voided-checkpoint")))
        self.assertTrue(checkpoint_store.apply_change(
            state, dict(action="void", unit_id=unit.id, phase="80", event_id="void", event_time=25,
                        time=24, commit=commits["voided"], voided_event_id="voided-checkpoint")))
        self.assertEqual(checkpoint_store.open_checkpoints(state).records, (preserved,))
        gate = self.root / "gate"
        gate.mkdir()
        _ = (gate / "land_queue.json").write_text(json.dumps([
            {"label": "seed-owner queued", "batch": "", "commits": [commits["queued"]],
             "added": "2026-11-15T17:55:00+00:00"}]))
        environment = {**os.environ, "UNIT_HISTORY_DIR": str(history), "STALL_WATCH_STATE_DIR": str(state),
                       "GATE_STATE_DIR": str(gate)}
        with patch.dict(os.environ, environment), land_runs.landing((commits["running"],)):
            land_runs.record_result(commit=commits["landed"], production=parent.name,
                                    unit=unit.name, phase="70", landed=True)
            first = invoke_cli(stranded_checkpoints, stranded_checkpoints.main, ["seed"], environment, self.root)
            second = invoke_cli(stranded_checkpoints, stranded_checkpoints.main, ["seed"], environment, self.root)
        self.assertEqual((first.returncode, first.stderr), (0, ""))
        self.assertEqual(first.stdout.splitlines(), [
            f"{unit.name} phase 10: {commits['older']}", f"{unit.name} phase 10: {commits['latest']}",
            f"{unit.name} phase 20: {commits['older']}", f"{unit.name} phase 30: {commits['queued']}",
            f"{unit.name} phase 80: {commits['prior-run']}", "Seeded 5 checkpoint records."])
        self.assertEqual((second.returncode, second.stdout, second.stderr), (0, "Seeded 0 checkpoint records.\n", ""))
        seeded = checkpoint_store.OpenCheckpoint(
            unit.name, unit.id, parent.id, "10", commits["latest"], 40, repo / ".git")
        opened = checkpoint_store.open_checkpoints(state)
        self.assertEqual(opened.problems, ())
        older = seeded._replace(commit=commits["older"], checkpoint_time=20)
        self.assertCountEqual(opened.records, (
            preserved, seeded, prior_run, older, older._replace(phase="20", checkpoint_time=21),
            seeded._replace(phase="30", commit=commits["queued"], checkpoint_time=42)))

    def test_seed_resolves_a_missing_worktree_from_the_retirement_journal(self) -> None:
        repo, _ = self.checkpoint_repository()
        commit = commit_repository(repo, "Parked checkpoint", allow_empty=True)
        _ = self.git(repo, "branch", "parked", commit)
        parent = fixture_member("showrunner", name="parked-owner")
        removed = self.root / "retired-worktree"
        unit = fixture_member("unit", name="parked-unit", parent=parent.id,
                              worktree=staff.RemovedWorktree(remote.local_machine(), removed, staff.ParkedBranch("parked")))
        events: list[dict[str, object]] = [
            {"event_type": "checkpoint", "phase_id": "10", "event_id": "parked-checkpoint",
             "timestamp_epoch": 20, "checkpoint_commit": commit, "working_dir": str(removed)}]
        journal = self.root / "retirement.json"
        state = self.root / "stall-watch"
        gate = self.root / "gate"
        gate.mkdir()
        _ = (gate / "land_queue.json").write_text("[]")
        history = stranded_checkpoints.HistoryCandidates({(unit.id, "10"): events}, {}, ())
        with (patch.object(retirement_journal, "retirement_journal", return_value=journal),
              patch.object(stranded_checkpoints, "history_candidates", return_value=history),
              patch.dict(os.environ, {"GATE_STATE_DIR": str(gate)})):
            missing_errors = io.StringIO()
            with patch.object(sys, "stderr", missing_errors), patch.object(sys, "stdout", io.StringIO()):
                self.assertEqual(stranded_checkpoints.seed(state, staff.snapshot()), 1)
            self.assertIn("the retirement record has no repository", missing_errors.getvalue())
            self.assertEqual(checkpoint_store.open_checkpoints(state).records, ())

            _ = journal.write_text(json.dumps(dict(branch="parked", checkout=str(repo), worktree=str(removed),
                                                    session=unit.current_session, pane_id="", pane_session="")))
            with patch.object(sys, "stdout", io.StringIO()):
                self.assertEqual(stranded_checkpoints.seed(state, staff.snapshot()), 0)
            opened, = checkpoint_store.open_checkpoints(state).records
            self.assertEqual((opened.repository, opened.commit), (repo / ".git", commit))

    def test_remote_seed_publishes_proven_slots_and_reports_incomplete_history(self) -> None:
        repo, _ = self.checkpoint_repository()
        commit = commit_repository(repo, "Checkpoint on the source machine", allow_empty=True)
        parent = fixture_member("showrunner", name="remote-seed-owner")
        unit = fixture_member("unit", name="remote-seed-unit", parent=parent.id,
                              worktree=staff.RemovedWorktree("mac", repo))
        snapshot = staff.snapshot()
        source_history = self.root / "mac-history"
        runs = source_history / "runs"
        runs.mkdir(parents=True)
        for phase in ("10", "20"):
            run = f"phase-{phase}"
            events: list[dict[str, object]] = [
                {"event_type": "run_started", "run_id": run, "run_started_at": 10,
                 "owner_staff_id": unit.id, "working_dir": str(repo)},
                {"event_type": "phase_started", "phase_id": phase, "phase_instance_id": run,
                 "phase_started_at": 12},
                {"event_type": "checkpoint", "phase_id": phase, "phase_instance_id": run,
                 "event_id": f"checkpoint-{phase}", "checkpoint_commit": commit, "timestamp_epoch": 20},
            ]
            path = runs / f"{run}.jsonl"
            _ = path.write_text("".join(json.dumps(event) + "\n" for event in events) + ("{broken\n" if phase == "20" else ""))

        source = self.root / "mac-store"
        owner = self.root / "natedev-store"
        gate = self.root / "natedev-gate"
        gate.mkdir()
        _ = (gate / "land_queue.json").write_text("[]")
        environment = {**os.environ, "UNIT_HISTORY_DIR": str(source_history), "STALL_WATCH_STATE_DIR": str(source),
                       "GATE_STATE_DIR": str(self.root / "mac-gate")}
        owner_environment = {**environment, "STALL_WATCH_STATE_DIR": str(owner), "GATE_STATE_DIR": str(gate),
                             "UNIT_HISTORY_DIR": str(self.root / "natedev-history")}

        run = cast(Callable[..., subprocess.CompletedProcess[str]], subprocess.run)

        def run_on_source(command: list[str], **options: object) -> subprocess.CompletedProcess[str]:
            if command[0] != "ssh":
                return run(command, **options)
            self.assertEqual(command[-2], "mac")
            git = shlex.split(command[-1])
            self.assertEqual(git[:3], ["git", "-C", str(repo / ".git")])
            return run(git, **options)

        def contact_store(command: str, body: str = "") -> str:
            with (patch.object(staff, "is_owner", return_value=True),
                  patch.object(remote, "local_machine", return_value="natedev"),
                  patch.object(sys, "stdin", io.StringIO(body)),
                  patch.object(subprocess, "run", side_effect=run_on_source)):
                result = invoke_cli(stranded_checkpoints, stranded_checkpoints.main, command.split(),
                                    owner_environment, self.root)
            if result.returncode:
                raise OSError(result.stderr.strip())
            return result.stdout

        with (patch.object(staff, "snapshot", return_value=snapshot),
              patch.object(staff, "is_owner", return_value=False),
              patch.object(remote, "local_machine", return_value="mac"),
              patch.object(checkpoint_store, "contact_store", side_effect=contact_store) as requests):
            result = invoke_cli(stranded_checkpoints, stranded_checkpoints.main, ["seed"], environment, self.root)
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertIn(f"{unit.name} phase 10: {commit}", result.stdout)
        self.assertIn("phase 20", result.stderr)
        requests.assert_any_call("apply", ANY)
        self.assertEqual(checkpoint_store.open_checkpoints(source).records, ())
        self.assertEqual(checkpoint_store.open_checkpoints(owner).records, (
            checkpoint_store.OpenCheckpoint(unit.name, unit.id, parent.id, "10", commit, 20, repo / ".git",
                                                repository_host="mac", event_id="checkpoint-10"),))
