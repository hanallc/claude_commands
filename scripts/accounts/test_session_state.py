"""Check the display state of a staff member with live activity."""
from __future__ import annotations

from dataclasses import replace
import unittest

from scripts.accounts import session_state
from scripts.production import staff


class SessionStateTests(unittest.TestCase):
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
