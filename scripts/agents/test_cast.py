"""Exercise producer casts with fixture panes and a private staff record."""
from __future__ import annotations

import io
import os
import unittest
from pathlib import Path
from collections.abc import Callable
from typing import cast as typed
from contextlib import redirect_stderr, redirect_stdout
from datetime import datetime, timezone
from unittest.mock import patch

from scripts.accounts import accounts
from scripts.agents import cast, pane_record, producer_creation, producer_lifecycle, remote, restart, shutdown, stop_resume
from scripts.agents.test_stop_resume import producer_first_fixture, resume_dwight, set_producer_profile
from scripts.herdr import herdr, pane_launch
from scripts.lib import models_registry, session_footer
from scripts.lib.test_models_registry import write_registry
from scripts.message import roster
from scripts.production import staff
from scripts.production.staff_test_support import fixture_runtime_id


def fixture_version(key: str, home: Path, timeout: float) -> str:
    del timeout
    if home.name != ".claude3":
        raise AssertionError(home)
    return f"claude-{key}-4-6"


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
                      patch.object(cast, "resolve", return_value=(world.pane, world.identity, "dwight")),
                      patch.object(models_registry, "save_registry") as save):
                    status, text = self.invoke("dwight", "producer")
                    save.assert_not_called()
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
                  patch.object(restart, "claude_account_model", side_effect=fixture_version),
                  patch.object(restart, "claude_pane_profile", return_value=session_footer.ScreenModel("opus-4-6", "high")),
                  patch.object(producer_lifecycle, "prepare_folder") as prepare,
                  patch.object(stop_resume, "stop_producer") as stop):
                status, text = self.invoke("dwight", "producer", "--dry-run")
            self.assertEqual(status, 0, text)
            self.assertIn("producer.dwight=claude:opus:high", text)
            self.assertIn(str(world.home), text)
            self.assertIn("claude3", text.splitlines())
            self.assertIn(str(world.folder / "README.md"), text)
            self.assertEqual(before, staff.initial_snapshot().rows)
            self.assertFalse(producer_creation.cast_path("dwight").exists())
            prepare.assert_not_called()
            stop.assert_not_called()

    def test_claude_needs_the_transcript_in_the_producer_account_before_save(self) -> None:
        with producer_first_fixture("claude") as world:
            target = cast.Target(world.pane, "dwight", world.identity,
                                 models_registry.LaunchSettings("claude", "opus", "high", ""), world.home, "claude3")
            destination = accounts.NamedAccount("claude4", world.case.root / ".claude4")
            with (patch.object(roster, "roster", return_value=roster.Roster([], [])),
                  patch.object(cast, "resolve", return_value=(world.pane, world.identity, "dwight")),
                  patch.object(cast, "observe", return_value=target),
                  patch.object(accounts, "role_account", return_value=destination),
                  patch.object(models_registry, "save_registry") as save,
                  patch.object(stop_resume, "stop_producer") as stop):
                status, text = self.invoke("dwight", "producer")
                self.assertEqual(status, 2, text)
                self.assertIn(f"agents move {world.identity} claude4", text)
                save.assert_not_called()
                stop.assert_not_called()
                project = destination.dir / "projects/example"
                project.mkdir(parents=True)
                _ = (project / f"{world.identity}.jsonl").write_text("{}")
                status, text = self.invoke("dwight", "producer", "--dry-run")
                self.assertEqual(status, 0, text)

    def test_preview_shows_the_workers_account_and_thread(self) -> None:
        with producer_first_fixture("codex") as world:
            target = cast.Target(world.pane, "dwight", world.identity,
                                 models_registry.LaunchSettings("codex", "gpt-test", "high", ""), world.home, "codex2")
            with (patch.object(roster, "roster", return_value=roster.Roster([], [])),
                  patch.object(cast, "resolve", return_value=(world.pane, world.identity, "dwight")),
                  patch.object(cast, "observe", return_value=target)):
                status, text = self.invoke("dwight", "producer", "--dry-run")
                self.assertEqual(status, 0, text)
                self.assertIn(f"codex2 -> codex1 (workers account); same conversation {world.identity}", text.splitlines())

    def test_manual_cast_uses_the_live_profile_and_reuses_an_interrupted_save(self) -> None:
        name = "i1716-p7h-prod"
        for kind in ("codex", "claude"):
            for retry in (False, True):
                with (self.subTest(kind=kind, retry=retry), producer_first_fixture(kind) as world,
                      patch.object(roster, "roster", return_value=roster.Roster([], [])),
                      patch.object(accounts, "session_started_at", return_value=datetime.now(timezone.utc)),
                      patch.object(accounts.WorkerModelRecorder, "codex_transcript_model",
                                   return_value=accounts.ObservedSessionModel("gpt-test", "medium")),
                      patch.object(restart, "claude_account_model", side_effect=fixture_version),
                      patch.object(restart, "claude_pane_profile", return_value=session_footer.ScreenModel("opus-4-6", "high")),
                      patch.object(producer_lifecycle, "install_producer_media_rules"),
                      patch.object(producer_lifecycle, "tell_list_producer"),
                      patch.object(stop_resume, "stop", return_value=stop_resume.NotRunning(world.identity)),
                      patch.object(stop_resume, "resume", return_value=stop_resume.ClaudeUp(world.identity, world.pane, "fixture")),
                      patch.dict(os.environ, {"MODELS_CONFIG_PUBLISH": "later"})):
                    world.folder = world.folder.rename(world.folder.with_name(name))
                    world.active = True
                    client = world.case.client
                    variable = "CODEX_HOME" if kind == "codex" else "CLAUDE_CONFIG_DIR"
                    world.environment = {variable: str(world.home), "HERDR_SESSION": client.session, "HERDR_PANE_ID": world.pane}
                    client.rows.append({"pane_id": world.pane, "workspace_id": "w1", "terminal_id": "fixture",
                                        "label": name, "session_id": world.identity})
                    readme = world.folder / "README.md"
                    original = readme.read_text()
                    profile = "codex:gpt-test:medium" if kind == "codex" else "claude:opus:high"
                    if retry:
                        _ = cast.save_profile(cast.observe(client, world.pane, world.identity, name).model_row(name))
                    else:
                        readme.unlink()
                    self.assertIsNone(staff.initial_snapshot().by_current_session(world.identity))
                    self.assertFalse(producer_creation.cast_path(name).exists())
                    self.assertEqual(world.arguments, [])
                    with patch.object(models_registry, "save_registry", wraps=models_registry.save_registry) as save:
                        status, text = self.invoke(name, "producer")
                        self.assertEqual(status, 0, text)
                        self.assertEqual(save.call_count, 0 if retry else 1)
                    self.assertIn(f"producer.{name}=" + profile, models_registry.current_launch_snapshot().text)
                    self.assertIsNotNone(staff.initial_snapshot().by_current_session(world.identity))
                    self.assertTrue(pane_record.read(client.session)[world.pane].get("profile_revision"))
                    self.assertTrue(readme.is_file())
                    if retry:
                        self.assertEqual(readme.read_text(), original)

    def test_unknown_claude_version_leaves_no_row_readme_or_journal(self) -> None:
        self.assert_cast_refused(session_footer.ScreenModel("opus-4-5", "high"), "opus-4-5", "/model")

    def test_disallowed_claude_effort_leaves_no_row_readme_or_journal(self) -> None:
        self.assert_cast_refused(session_footer.ScreenModel("opus-4-6", "medium"),
                                 "effort 'medium' is not allowed for agent 'opus'")

    def assert_cast_refused(self, shown: session_footer.ScreenModel, *messages: str) -> None:
        with (producer_first_fixture("claude") as world,
              patch.object(roster, "roster", return_value=roster.Roster([], [])),
              patch.object(restart, "claude_account_model", side_effect=fixture_version),
              patch.object(restart, "claude_pane_profile", return_value=shown)):
            _ = write_registry(world.case.root / "configuration/models.conf", {"claude.agents": {"opus": "high"}}, update=True)
            world.active = True
            client = world.case.client
            world.environment = {"CLAUDE_CONFIG_DIR": str(world.home), "HERDR_SESSION": client.session, "HERDR_PANE_ID": world.pane}
            client.rows.append({"pane_id": world.pane, "workspace_id": "w1", "terminal_id": "fixture",
                                "label": "dwight", "session_id": world.identity})
            readme = world.folder / "README.md"
            readme.unlink()
            before = models_registry.current_launch_snapshot().text
            status, text = self.invoke("dwight", "producer")
            self.assertEqual(status, 2, text)
            for message in messages:
                self.assertIn(message, text)
            self.assertEqual(models_registry.current_launch_snapshot().text, before)
            self.assertFalse(readme.exists())
            self.assertFalse(producer_creation.cast_path("dwight").exists())
            self.assertIsNone(staff.initial_snapshot().by_current_session(world.identity))

    def test_resume_by_name_checks_the_account_version(self) -> None:
        for version, effort in (("opus-4-6", "high"), ("opus-4-6", ""), ("opus-4-5", "high")):
            with (self.subTest(version=version, effort=effort), producer_first_fixture("claude") as world,
                  patch.object(restart, "claude_account_model", side_effect=fixture_version),
                  patch.object(restart, "claude_pane_profile", return_value=session_footer.ScreenModel(version, "high")),
                  patch.object(stop_resume, "producer_conflicts", return_value=[(world.identity, world.pane)])):
                _ = write_registry(world.case.root / "configuration/models.conf",
                                   {"roles": {"producer.dwight": f"claude:opus:{effort}"}}, update=True)
                world.active = True
                client = world.case.client
                world.environment = {"CLAUDE_CONFIG_DIR": str(world.home), "HERDR_SESSION": client.session, "HERDR_PANE_ID": world.pane}
                client.rows.append({"pane_id": world.pane, "workspace_id": "w1", "terminal_id": "fixture",
                                    "label": "dwight", "session_id": world.identity})
                result = resume_dwight()
                if version == "opus-4-6":
                    self.assertIsInstance(result, stop_resume.ClaudeUp, result)
                    self.assertIsNotNone(staff.initial_snapshot().by_current_session(world.identity))
                else:
                    self.assertIsInstance(result, stop_resume.ResumeFailed, result)
                    self.assertIn(version, str(result))
                    self.assertIsNone(staff.initial_snapshot().by_current_session(world.identity))
                self.assertEqual(world.arguments, [])

    def test_changed_rollout_leaves_no_profile_readme_or_journal(self) -> None:
        with (producer_first_fixture("codex") as world,
              patch.object(roster, "roster", return_value=roster.Roster([], [])),
              patch.object(accounts, "session_started_at", return_value=datetime.now(timezone.utc)),
              patch.object(accounts.WorkerModelRecorder, "codex_transcript_model") as rollout,
              patch.object(cast, "save_profile") as save,
              patch.object(producer_lifecycle, "prepare_folder") as prepare):
            world.active = True
            client = world.case.client
            world.environment = {"CODEX_HOME": str(world.home), "HERDR_SESSION": client.session, "HERDR_PANE_ID": world.pane}
            client.rows.append({"pane_id": world.pane, "workspace_id": "w1", "terminal_id": "fixture",
                                "label": "dwight", "session_id": world.identity})
            (world.folder / "README.md").unlink()
            before = models_registry.current_launch_snapshot().text
            for model, effort in (("other", "medium"), ("gpt-test", "high")):
                rollout.side_effect = [accounts.ObservedSessionModel("gpt-test", "medium"),
                                       accounts.ObservedSessionModel(model, effort)]
                status, text = self.invoke("dwight", "producer")
                self.assertEqual(status, 2, text)
                self.assertIn(f"the conversation uses codex:{model}:{effort}", text)
                save.assert_not_called()
                prepare.assert_not_called()
                self.assertEqual(models_registry.current_launch_snapshot().text, before)
                self.assertFalse((world.folder / "README.md").exists())
                self.assertIsNone(staff.initial_snapshot().by_current_session(world.identity))
                self.assertFalse(producer_creation.cast_path("dwight").exists())

    def test_id_adopts_the_live_thread_and_retries_after_stop(self) -> None:
        with producer_first_fixture("codex") as world:
            client = world.case.client
            world.active = True
            world.environment = {"CODEX_HOME": str(world.home), "HERDR_SESSION": client.session, "HERDR_PANE_ID": world.pane}
            client.rows.append({"pane_id": world.pane, "workspace_id": "w1", "terminal_id": "fixture",
                                "label": "original", "session_id": world.identity})
            world.arguments.append(["--model", "gpt-test", "-c", 'model_reasoning_effort="medium"'])
            readme = world.folder / "README.md"
            readme.unlink()
            shared_resume = stop_resume.resume

            def resume(session: str, *, why: str, client: herdr.Herdr) -> stop_resume.ClaudeUp:
                self.assertIs(client, world.case.client)
                row = staff.initial_snapshot().rows_by_id[staff.StaffId(session)]
                self.assertEqual(row.current_session, world.identity)
                self.assertEqual(why, "You are now producer dwight. Run $producer-produce and continue your last unfinished work.")
                self.assertEqual(row.home, staff.SessionHome(world.home))
                entry = pane_launch.launch(world.pane, world.identity, str(world.folder), world.environment, ["codex"], kind="codex")
                arguments = stop_resume.resume_arguments(entry)
                self.assertIn("gpt-test", arguments)
                self.assertIn('model_reasoning_effort="medium"', arguments)
                self.assertEqual(arguments[:2], ["resume", world.identity])
                return stop_resume.ClaudeUp(world.identity, "w1:p8", "codex2")

            with (patch.object(roster, "roster", return_value=roster.Roster([], [])),
                  patch.object(accounts, "session_started_at", return_value=datetime.now(timezone.utc)),
                  patch.object(accounts.WorkerModelRecorder, "codex_transcript_model",
                               return_value=accounts.ObservedSessionModel("gpt-test", "medium")),
                  patch.object(producer_lifecycle, "install_producer_media_rules"),
                  patch.object(producer_lifecycle, "tell_list_producer"),
                  patch.object(stop_resume, "stop", return_value=stop_resume.NotRunning(world.identity)),
                  patch.object(models_registry, "save_registry", wraps=models_registry.save_registry) as save,
                  patch.dict(os.environ, {"MODELS_CONFIG_PUBLISH": "later"}),
                  patch.object(stop_resume, "resume", return_value=stop_resume.ResumeFailed(
                      world.identity, "No conversation found")) as start):
                args = (world.identity, "producer", "dwight", "--job", "Plan the work")
                status, text = self.invoke(*args)
                self.assertEqual(status, 2, text)
                self.assertIn("No conversation found", text)
                self.assertIn(world.pane, [row["pane_id"] for row in client.rows])
                self.assertFalse(world.started_panes)
                self.assertIn("producer.dwight=codex:gpt-test:medium", models_registry.current_launch_snapshot().text)
                save.assert_called_once()
                self.assertIn("Plan the work", readme.read_text())
                world.active = False
                start.side_effect = shared_resume
                with patch.object(pane_record, "publication_for_session", return_value=None):
                    status, text = self.invoke(*args)
                self.assertEqual(status, 2, text)
                self.assertIn(f"No saved launch for conversation {world.identity}", text)
                self.assertIn(world.pane, [row["pane_id"] for row in client.rows])
                self.assertFalse(world.started_panes)
                start.side_effect = resume
                status, text = self.invoke(*args)
                self.assertEqual(status, 0, text)
                self.assertIn(f"before {world.identity}, after {world.identity}", text)
                self.assertFalse(producer_creation.cast_path("dwight").exists())
                self.assertIn("codex1 -> codex2 (workers account)", text)
                save.assert_called_once()

                record = staff.initial_snapshot()
                workers = typed(Callable[[staff.StaffSnapshot, str], tuple[staff.StaffRow, ...]],
                                getattr(accounts, "_workers_move_rows"))
                for default in ("codex:gpt-test:high", "claude:opus:high"):
                    with self.subTest(default=default), patch.object(accounts, "_session_counts_machine", return_value=remote.local_machine()):
                        set_producer_profile(default)
                        rows = workers(record, "codex")
                        self.assertIn(world.identity, [row.current_session for row in rows])
                        producer = next(row for row in rows if row.current_session == world.identity)
                        entry = pane_launch.launch(world.pane, producer.current_session, str(world.folder),
                                                   world.environment, ["codex"], kind="codex")
                        self.assertEqual(stop_resume.resume_arguments(entry)[:2], ["resume", world.identity])
