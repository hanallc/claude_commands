"""Exercise producer casts with fixture panes and a private staff record."""
from __future__ import annotations

import io
import unittest
from contextlib import redirect_stderr, redirect_stdout
from datetime import datetime, timezone
from unittest.mock import patch

from scripts.accounts import accounts
from scripts.agents import cast, producer_creation, producer_lifecycle, restart, shutdown, stop_resume
from scripts.agents.test_stop_resume import producer_first_fixture
from scripts.herdr import herdr, pane_launch
from scripts.lib import session_footer
from scripts.message import roster
from scripts.production import staff
from scripts.production.staff_test_support import fixture_runtime_id


class CastTests(unittest.TestCase):
    def invoke(self, *arguments: str) -> tuple[int, str]:
        output = io.StringIO()
        with redirect_stdout(output), redirect_stderr(output):
            status = shutdown.main(["cast", *arguments])
        return status, output.getvalue()

    def test_duplicate_tab_and_id_without_name(self) -> None:
        first, second = fixture_runtime_id("first"), fixture_runtime_id("second")
        panes = [{"pane_id": "p1", "session_id": first, "label": "same"},
                 {"pane_id": "p2", "session_id": second, "label": "same"}]
        with (producer_first_fixture("codex") as world,
              patch.object(world.case.client, "panes", return_value=panes),
              patch.object(pane_launch, "native_sessions", side_effect=[{first}, {second}])):
            status, text = self.invoke("same", "producer", "--dry-run")
            self.assertEqual(status, 2, text)
            self.assertIn(f"pane p1, session {first}", text)
            self.assertIn(f"pane p2, session {second}", text)
            status, text = self.invoke(first, "producer", "--dry-run")
            self.assertEqual(status, 2)
            self.assertIn("give NAME", text)

    def test_name_and_role_conflicts(self) -> None:
        with producer_first_fixture("claude") as world:
            for role in ("producer", "unit"):
                identity = world.identity if role == "unit" else fixture_runtime_id("other")
                row = staff.StaffRow(staff.native_id(identity), role, "dwight", staff.STAFF_ROOT,
                                     current_session=staff.native_id(identity))
                with (self.subTest(role=role), patch.object(staff, "initial_snapshot", return_value=staff.StaffSnapshot((row,))),
                      patch.object(cast, "resolve", return_value=(world.pane, world.identity, "dwight"))):
                    status, text = self.invoke("dwight", "producer", "--dry-run")
                    self.assertEqual(status, 2)
                    self.assertIn("another staff row" if role == "producer" else "already unit", text)
                    self.assertIn("agents ", text)

    def test_tab_preview_reads_the_claude_profile_without_writes(self) -> None:
        with producer_first_fixture("claude") as world:
            client = world.case.client
            world.active = True
            world.environment = {"CLAUDE_CONFIG_DIR": str(world.home), "HERDR_SESSION": client.session,
                                 "HERDR_PANE_ID": world.pane}
            world.case.tab_titles["w1:t8"] = "dwight"
            client.rows.append({"pane_id": world.pane, "workspace_id": "w1", "terminal_id": "fixture",
                                "tab_id": "w1:t8", "label": "manual", "session_id": world.identity})
            before = staff.initial_snapshot().rows
            with (patch.object(roster, "roster", return_value=roster.Roster([], [])),
                  patch.object(restart, "claude_pane_profile", return_value=session_footer.ScreenModel("opus-4-6", "high")),
                  patch.object(producer_lifecycle, "prepare_folder") as prepare,
                  patch.object(stop_resume, "stop_producer") as stop):
                status, text = self.invoke("dwight", "producer", "--dry-run")
            self.assertEqual(status, 0, text)
            self.assertIn("producer.dwight=claude:claude-opus-4-6:high", text)
            self.assertIn(str(world.home), text)
            self.assertIn(str(world.folder / "README.md"), text)
            self.assertEqual(before, staff.initial_snapshot().rows)
            self.assertFalse(producer_creation.cast_path("dwight").exists())
            prepare.assert_not_called()
            stop.assert_not_called()

    def test_id_adopts_the_live_thread_and_retries_after_stop(self) -> None:
        with producer_first_fixture("codex") as world:
            client = world.case.client
            world.active = True
            world.environment = {"CODEX_HOME": str(world.home), "HERDR_SESSION": client.session, "HERDR_PANE_ID": world.pane}
            client.rows.append({"pane_id": world.pane, "workspace_id": "w1", "terminal_id": "fixture",
                                "label": "original", "session_id": world.identity})
            readme = world.folder / "README.md"
            readme.unlink()
            def resume(session: str, *, why: str, client: herdr.Herdr) -> stop_resume.ClaudeUp:
                self.assertIs(client, world.case.client)
                row = staff.initial_snapshot().rows_by_id[staff.StaffId(session)]
                self.assertEqual(row.current_session, world.identity)
                self.assertIn("you are now producer dwight", why)
                self.assertIn("$producer-produce", why)
                self.assertEqual(row.home, staff.SessionHome(world.home))
                profile = stop_resume.cast_profile(world.identity)
                assert profile is not None
                self.assertEqual((profile.settings.model, profile.settings.effort, profile.home), ("gpt-own", "high", world.home))
                entry = pane_launch.launch(world.pane, world.identity, str(world.folder), world.environment, ["codex"], kind="codex")
                arguments = stop_resume.resume_arguments(entry)
                self.assertIn("gpt-own", arguments)
                self.assertIn('model_reasoning_effort="high"', arguments)
                self.assertEqual(arguments[:2], ["resume", world.identity])
                return stop_resume.ClaudeUp(world.identity, "w1:p8", "codex1")

            with (patch.object(roster, "roster", return_value=roster.Roster([], [])),
                  patch.object(accounts, "session_started_at", return_value=datetime.now(timezone.utc)),
                  patch.object(accounts.WorkerModelRecorder, "codex_transcript_model",
                               return_value=accounts.ObservedSessionModel("gpt-own", "high")),
                  patch.object(producer_lifecycle, "install_producer_media_rules"),
                  patch.object(producer_lifecycle, "tell_list_producer"),
                  patch.object(stop_resume, "stop", return_value=stop_resume.NotRunning(world.identity)),
                  patch.object(stop_resume, "resume", side_effect=OSError("fixture interruption")) as start):
                args = (world.identity, "producer", "dwight", "--job", "Plan the work")
                status, text = self.invoke(*args)
                self.assertEqual(status, 2, text)
                self.assertIn("fixture interruption", text)
                self.assertIn("Plan the work", readme.read_text())
                world.active = False
                start.side_effect = resume
                status, text = self.invoke(*args)
                self.assertEqual(status, 0, text)
                self.assertIn(f"before {world.identity}, after {world.identity}", text)
                self.assertFalse(producer_creation.cast_path("dwight").exists())
                self.assertIsNone(stop_resume.cast_profile(world.identity))
