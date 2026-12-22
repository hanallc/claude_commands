"""Check the display state of a staff member with live activity."""
from __future__ import annotations

from dataclasses import replace
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from scripts.accounts import session_state
from scripts.agents import detached_runs
from scripts.herdr import worker_panes
from scripts.lib.unit_runs import LauncherRunDirectories
from scripts.production import staff


class SessionStateTests(unittest.TestCase):
    def test_detached_work_keeps_worker_owners_when_their_run_folders_overlap(self) -> None:
        first, second, third = (staff.StaffId(name) for name in ("first", "second", "third"))
        with TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            common, other, linked = (root / name for name in ("common", "other", "linked"))
            common.mkdir()
            linked.symlink_to(common, target_is_directory=True)
            runs = LauncherRunDirectories({first: (common, other), second: (common, other), third: (linked,)}, {})
            with (patch.object(worker_panes, "worker_detached_directories", return_value=runs),
                  patch.object(detached_runs, "live_runs_in_folders", return_value=[]) as read):
                observed = session_state.running_detached_work(staff.StaffSnapshot(()))
        read.assert_called_once_with({common: frozenset({first, second, third}), other: frozenset({first, second})})
        self.assertEqual(observed.inputs, (common / "detached_runs", other / "detached_runs"))

    def test_live_activity_takes_precedence_over_exit_and_preserves_pause(self) -> None:
        identity = staff.native_id("10000000-0000-4000-8000-000000000000")
        row = staff.StaffRow(identity, "unit", "fixture", staff.StaffRoot(), current_session=identity,
                             exited=staff.Exited("2000-01-01T00:00:00+00:00", "operator", "fixture"))
        for activity in ("busy", "idle"):
            live = session_state.LiveActivity(activity)
            self.assertEqual(session_state.classify(row, live), activity)
            paused = replace(row, paused=staff.Paused("2000-01-01T00:00:00+00:00", "operator", "fixture"))
            self.assertEqual(session_state.classify(paused, live), "paused")
        self.assertEqual(session_state.classify(row, session_state.NoLiveSession()), "exited")
