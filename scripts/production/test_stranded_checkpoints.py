"""Test local checkpoint seeding."""

from __future__ import annotations

import io
import json
import os
from contextlib import redirect_stdout
from unittest.mock import patch

from scripts.lib import unit_runs
from scripts.production import checkpoint_store, staff, stranded_checkpoints
from scripts.production.staff_test_support import StaffTestCase


class StrandedCheckpointTests(StaffTestCase):
    def test_seed_creates_only_absent_files_from_local_histories(self) -> None:
        state = self.root / "stall-watch"
        history = self.root / "history"
        runs = history / "runs"
        runs.mkdir(parents=True)
        repo = self.root / "recorded-repository"
        unit = "local-unit"
        commit = "1" * 40
        checkpoint = checkpoint_store.Checkpoint(unit, "6", commit, 100, repo, "first", reported=250)
        self.assertTrue(checkpoint_store.save(state, checkpoint))
        kept = checkpoint_store.checkpoint_path(state, unit, "6", commit)
        old_content = kept.read_bytes()
        old_mtime = kept.stat().st_mtime_ns

        def event(phase: str, hash_digit: str, at: int, event_id: str) -> dict[str, object]:
            return {"event_type": "checkpoint", "phase_id": phase, "checkpoint_commit": hash_digit * 40,
                    "timestamp_epoch": at, "event_id": event_id, "checkpoint_repository": str(repo)}

        start = {"event_type": "run_started", unit_runs.OWNER_FIELD: unit}
        events = [start, event("6", "1", 100, "first"), event("6", "2", 110, "second"),
                  event("6", "3", 120, "voided"),
                  {"event_type": "checkpoint_voided", "voided_event_id": "voided"},
                  event("8", "4", 130, "dropped")]
        _ = (runs / "one.jsonl").write_text("".join(json.dumps(row) + "\n" for row in events))
        later = [start, {"event_type": "phase_dropped", "phase_id": "8", "timestamp_epoch": 140}]
        _ = (runs / "two.jsonl").write_text("".join(json.dumps(row) + "\n" for row in later))
        with (patch.dict(os.environ, {"UNIT_HISTORY_DIR": str(history)}),
              patch.object(staff, "snapshot", side_effect=AssertionError("read staff")),
              patch.object(stranded_checkpoints, "refresh_main", side_effect=AssertionError("fetched main"))):
            for expected in ("Created 1 checkpoint files.", "Created 0 checkpoint files."):
                output = io.StringIO()
                with redirect_stdout(output):
                    self.assertEqual(stranded_checkpoints.seed(state), 0)
                self.assertEqual(output.getvalue().strip(), expected)
        records, problems = checkpoint_store.read_all(state)
        self.assertEqual(problems, [])
        self.assertCountEqual(records, [checkpoint, checkpoint_store.Checkpoint(unit, "6", "2" * 40, 110, repo, "second")])
        self.assertEqual((kept.read_bytes(), kept.stat().st_mtime_ns), (old_content, old_mtime))
