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
from typing import cast
from unittest.mock import ANY, patch

from scripts.agents import remote
from scripts.lib.git_test_support import commit_repository
from scripts.production import land_runs, staff, stranded_checkpoints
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
        record = stranded_checkpoints.OpenCheckpoint(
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
                              stranded_checkpoints.EvidenceUnavailable)

    def test_merge_row_with_no_commits_or_batch_is_unavailable(self) -> None:
        gate = self.root / "gate"
        gate.mkdir()
        line = gate / "land_queue.json"
        _ = line.write_text(json.dumps([
            {"label": "owner empty", "commits": [], "batch": "", "added": "2026-11-15T17:55:00+00:00"}]))
        with patch.dict(os.environ, {"GATE_STATE_DIR": str(gate)}):
            result = stranded_checkpoints.lands()
        assert isinstance(result, stranded_checkpoints.EvidenceUnavailable), result
        self.assertIn(str(line), result.reason)

    def test_landed_result_closes_a_checkpoint_without_git(self) -> None:
        record = stranded_checkpoints.OpenCheckpoint(
            "unit", staff.StaffId("unit"), staff.StaffId("parent"), "10", "a" * 40, 10,
            self.root / "missing-repo", repository_host="mac")
        evidence = stranded_checkpoints.MergeEvidence((), (), (record.commit,))
        with patch.object(subprocess, "run", side_effect=AssertionError("A landed checkpoint ran Git.")):
            self.assertIsInstance(stranded_checkpoints.checkpoint_state(record, evidence),
                                  stranded_checkpoints.CheckpointLanded)

    def test_checkpoint_and_merge_reads_enforce_size_limits(self) -> None:
        state = self.root / "stall-watch"
        record = stranded_checkpoints.OpenCheckpoint(
            "unit", staff.StaffId("unit"), staff.StaffId("parent"), "10", "a" * 40, 10, self.root)
        self.assertTrue(stranded_checkpoints.save_checkpoint(state, record))
        slot = stranded_checkpoints.checkpoint_path(state, record.unit_id, record.phase)
        gate = self.root / "gate"
        gate.mkdir()
        line = gate / "land_queue.json"
        _ = line.write_text("[]")
        with patch.dict(os.environ, {"GATE_STATE_DIR": str(gate)}):
            with patch.object(stranded_checkpoints, "MERGE_BYTES", 16):
                _ = line.write_text("[]" + " " * 16)
                oversized_line = stranded_checkpoints.lands()
            _ = slot.write_bytes(slot.read_bytes() + b" " * stranded_checkpoints.RECORD_BYTES)
            oversized_record = stranded_checkpoints.read_checkpoint(slot)
            for result in (oversized_record, oversized_line):
                assert isinstance(result, stranded_checkpoints.EvidenceUnavailable), result
                self.assertIn("read limit", result.reason)

    def test_remote_git_calls_share_the_checkpoints_deadline(self) -> None:
        record = stranded_checkpoints.OpenCheckpoint(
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
            self.assertEqual(git[3:], ["rev-list", "--stdin", "--not", "origin/main"])
            self.assertEqual(input, evidence.queued[0] + "\n")
            return subprocess.CompletedProcess(command, 0, record.commit + "\n", "")

        with (patch.object(time, "monotonic", side_effect=lambda: clock[0]),
              patch.object(subprocess, "run", side_effect=remote_git)):
            self.assertIsInstance(stranded_checkpoints.checkpoint_state(record, evidence, deadline=103),
                                  stranded_checkpoints.CheckpointInMerge)
        self.assertEqual(timeouts, [3, 2])

    def test_ordered_store_writes_keep_a_closed_slot_closed(self) -> None:
        state = self.root / "stall-watch"
        first = stranded_checkpoints.OpenCheckpoint(
            "unit", staff.StaffId("unit"), staff.StaffId("parent"), "10", "a" * 40, 10, self.root)
        last = first._replace(commit="b" * 40, checkpoint_time=30)
        slot = {"unit_id": first.unit_id, "phase": first.phase}
        save: dict[str, object] = {"action": "save", "event_id": "first", "event_time": 10,
                "record": stranded_checkpoints.encode_record(first)}
        drop: dict[str, object] = {**slot, "action": "drop", "event_id": "drop", "event_time": 20, "time": 20}
        reopen: dict[str, object] = {"action": "save", "event_id": "reopen", "event_time": 30,
                  "record": stranded_checkpoints.encode_record(last)}
        path = stranded_checkpoints.checkpoint_path(state, first.unit_id, first.phase)

        self.assertTrue(stranded_checkpoints.apply_change(state, drop))
        self.assertFalse(stranded_checkpoints.apply_change(state, save))
        self.assertIsInstance(stranded_checkpoints.read_checkpoint(path), stranded_checkpoints.CheckpointAbsent)
        self.assertTrue(stranded_checkpoints.apply_change(state, reopen))
        self.assertEqual(stranded_checkpoints.read_checkpoint(path), last)
        before = path.read_bytes(), path.stat().st_mtime_ns
        self.assertFalse(stranded_checkpoints.apply_change(state, reopen))
        self.assertFalse(stranded_checkpoints.apply_change(state, drop))
        self.assertFalse(stranded_checkpoints.apply_change(
            state, {**slot, "action": "void", "event_id": "old-void", "event_time": 25,
                    "time": 30, "commit": last.commit}))
        self.assertEqual(stranded_checkpoints.read_checkpoint(path), last)
        self.assertEqual((path.read_bytes(), path.stat().st_mtime_ns), before)
        self.assertTrue(stranded_checkpoints.apply_change(state, {**drop, "event_id": "close", "event_time": 40}))
        self.assertFalse(stranded_checkpoints.save_checkpoint(state, last, seed=True))
        self.assertIsInstance(stranded_checkpoints.read_checkpoint(path), stranded_checkpoints.CheckpointAbsent)

    def test_seed_selects_latest_stranded_checkpoints_and_preserves_existing_records(self) -> None:
        repo, main = self.checkpoint_repository()
        commits = {name: self.git(repo, "commit-tree", f"{main}^{{tree}}", "-p", main, "-m", name)
                   for name in ("older", "latest", "queued", "running", "dropped", "existing", "landed", "prior-run")}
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
                      checkpoint("50", commits["dropped"], 22), checkpoint("80", commits["prior-run"], 23))
        write_history("second", 30, checkpoint("10", commits["latest"], 40), checkpoint("20", main, 41),
                      checkpoint("30", commits["queued"], 42), checkpoint("40", commits["running"], 43),
                      {"event_type": "phase_dropped", "phase_id": "50", "timestamp_epoch": 44},
                      checkpoint("60", commits["existing"], 45), checkpoint("70", commits["landed"], 46))
        state = self.root / "stall-watch"
        preserved = stranded_checkpoints.OpenCheckpoint(
            unit.name, unit.id, parent.id, "60", commits["older"], 15, repo / ".git",
            stranded_checkpoints.ReportedCheckpoint(25))
        self.assertTrue(stranded_checkpoints.save_checkpoint(state, preserved))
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
            f"{unit.name} phase 10: {commits['latest']}", f"{unit.name} phase 80: {commits['prior-run']}",
            "Seeded 2 checkpoint records."])
        self.assertEqual((second.returncode, second.stdout, second.stderr), (0, "Seeded 0 checkpoint records.\n", ""))
        seeded = stranded_checkpoints.OpenCheckpoint(
            unit.name, unit.id, parent.id, "10", commits["latest"], 40, repo / ".git")
        opened = stranded_checkpoints.open_checkpoints(state)
        self.assertEqual(opened.problems, ())
        prior_run = stranded_checkpoints.OpenCheckpoint(
            unit.name, unit.id, parent.id, "80", commits["prior-run"], 23, repo / ".git")
        self.assertCountEqual(opened.records, (preserved, seeded, prior_run))

    def test_remote_seed_publishes_proven_slots_and_reports_incomplete_history(self) -> None:
        repo, _ = self.checkpoint_repository()
        commit = commit_repository(repo, "Checkpoint on the source machine", allow_empty=True)
        parent = fixture_member("showrunner", name="remote-seed-owner")
        unit = fixture_member("unit", name="remote-seed-unit", parent=parent.id,
                              worktree=staff.PresentWorktree("mac", repo))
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
              patch.object(stranded_checkpoints, "contact_store", side_effect=contact_store) as requests):
            result = invoke_cli(stranded_checkpoints, stranded_checkpoints.main, ["seed"], environment, self.root)
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertIn(f"{unit.name} phase 10: {commit}", result.stdout)
        self.assertIn("phase 20", result.stderr)
        requests.assert_any_call("apply", ANY)
        self.assertEqual(stranded_checkpoints.open_checkpoints(source).records, ())
        self.assertEqual(stranded_checkpoints.open_checkpoints(owner).records, (
            stranded_checkpoints.OpenCheckpoint(unit.name, unit.id, parent.id, "10", commit, 20, repo / ".git",
                                                repository_host="mac", event_id="checkpoint-10"),))
