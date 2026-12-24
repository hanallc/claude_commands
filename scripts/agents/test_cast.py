"""Exercise producer casts with fixture panes and a private staff record."""
from __future__ import annotations

import io
import json
import os
import shlex
import subprocess
import time
import unittest
from pathlib import Path
from collections.abc import Callable, Generator, Mapping
from typing import cast as typed
from contextlib import ExitStack, contextmanager, redirect_stderr, redirect_stdout
from datetime import datetime, timedelta, timezone
from unittest.mock import patch

from scripts.accounts import accounts
from scripts.agents import cast, pane_record, producer_creation, producer_lifecycle, remote, restart, restart_support, shutdown, stop_resume
from scripts.agents.test_stop_resume import (
    STOP_BUDGET_SECONDS, STOP_GRACE_SECONDS, ProducerAdmissionWorld, producer_first_fixture, set_producer_profile,
)
from scripts.herdr import fake_herdr, herdr, pane_launch, pane_reader
from scripts.lib import models_registry, session_footer
from scripts.lib.test_models_registry import write_registry
from scripts.message import codex_daemon, roster
from scripts.production import staff
from scripts.production.staff_test_support import fixture_list_producer, fixture_runtime_id
from scripts.worktree import worktrees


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

    def test_cast_options_require_the_matching_role(self) -> None:
        for role, flags in (
            ("producer", ["--showrunner", "studio"]),
            ("producer", ["--plan", "unit.md"]),
            ("producer", ["--unit-type", "style"]),
            ("unit", ["--showrunner", "studio", "--job", ""]),
            ("unit", []),
        ):
            with self.subTest(role=role, flags=flags):
                output = io.StringIO()
                with redirect_stderr(output), self.assertRaises(SystemExit) as raised:
                    _ = shutdown.main(["cast", "desk", role, *flags])
                self.assertEqual(raised.exception.code, 2)
                self.assertIn(f"Use agents cast SESSION {role} [NAME]", output.getvalue())

    def test_duplicate_tab_and_id_without_name(self) -> None:
        first, second = fixture_runtime_id("first"), fixture_runtime_id("second")
        panes = [{"pane_id": "p1", "session_id": first, "label": "same"},
                 {"pane_id": "p2", "session_id": second, "label": "same"}]
        with (producer_first_fixture("codex") as world,
              patch.object(world.case.client, "panes", return_value=panes),
              patch.object(pane_launch, "native_sessions", side_effect=[{first}, {second}])):
            status, text = self.invoke("same", "producer", "--dry-run")
            self.assertEqual(status, 2, text)
            self.assertNotIn("Repeat the same command", text)
            self.assertIn(f"pane p1, session {first}", text)
            self.assertIn(f"pane p2, session {second}", text)
            status, text = self.invoke(first, "producer", "--dry-run")
            self.assertEqual(status, 2)
            self.assertNotIn("Repeat the same command", text)
            self.assertIn("give NAME", text)
            status, text = self.invoke(first, "unit", "--showrunner", "studio", "--dry-run")
            self.assertEqual(status, 2, text)
            self.assertIn(f"agents cast {first} unit NAME --showrunner studio", text)

    def test_unknown_tab_name_lists_the_live_plain_conversations(self) -> None:
        with producer_first_fixture("claude") as world:
            staffed = fixture_runtime_id("staffed")
            row = staff.StaffRow(staff.native_id(staffed), "unit", "alpha", staff.STAFF_ROOT,
                                 current_session=staff.native_id(staffed))
            world.case.tab_titles["w1:t8"] = "Test session"
            world.case.client.rows.extend([
                {"pane_id": world.pane, "workspace_id": "w1", "tab_id": "w1:t8", "label": "", "session_id": world.identity},
                {"pane_id": "w1:p9", "workspace_id": "w1", "tab_id": "w1:t9", "label": "", "session_id": staffed}])
            with patch.object(staff, "initial_snapshot", return_value=staff.StaffSnapshot((row,))):
                status, text = self.invoke("dwight", "producer")
            self.assertEqual(status, 2, text)
            self.assertIn("dwight: no live conversation. Give the current tab name, or the session ID and NAME.\n", text)
            self.assertIn(f"tab Test session, session {world.identity}: agents cast {world.identity} producer NAME", text)
            self.assertNotIn(staffed, text)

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
                    self.assertNotIn("Repeat the same command", text)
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
                self.assertNotIn("Repeat the same command", text)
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
                      patch.object(staff, "list_keeper_id") as keeper,
                      patch.object(restart_support, "send_message", return_value={"kind": "sent"}) as send,
                      patch.object(stop_resume, "stop", return_value=stop_resume.NotRunning(world.identity)),
                      patch.object(stop_resume, "resume", return_value=stop_resume.ClaudeUp(world.identity, world.pane, "fixture")) as resume,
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
                        row = cast.observe(client, world.pane, world.identity, name).model_row(name)
                        _ = cast.save_profile(models_registry.prepare_cast_profile(models_registry.current_launch_snapshot(), row))
                    else:
                        readme.unlink()
                    self.assertIsNone(staff.initial_snapshot().by_current_session(world.identity))
                    self.assertFalse(producer_creation.cast_path(name).exists())
                    self.assertEqual(world.arguments, [])
                    with patch.object(models_registry, "save_registry", wraps=models_registry.save_registry) as save:
                        status, text = self.invoke(name, "producer")
                        self.assertEqual(status, 0, text)
                        self.assertEqual(save.call_count, 0 if retry else 1)
                    keeper.assert_not_called()
                    send.assert_not_called()
                    self.assertIn("test producers send no notice to the List producer", text)
                    self.assertEqual(resume.call_args.kwargs["why"],
                                     f"You are now test producer {name}. You have no assignments. Contact no session. "
                                     + "Reply only to a message that you receive.")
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
            for matching in (False, True):
                if matching:
                    _ = write_registry(world.case.root / "configuration/models.conf",
                                       {"roles": {"producer.dwight": f"claude:opus:{shown.effort}"}}, update=True)
                before = models_registry.current_launch_snapshot().text
                for flags in ([], ["--dry-run"]):
                    with self.subTest(matching=matching, flags=flags):
                        status, text = self.invoke("dwight", "producer", *flags)
                        self.assertEqual(status, 2, text)
                        self.assertNotIn("Repeat the same command", text)
                        for message in messages:
                            self.assertIn(message, text)
                        self.assertEqual(models_registry.current_launch_snapshot().text, before)
                        self.assertFalse(readme.exists())
                        self.assertFalse(producer_creation.cast_path("dwight").exists())
                        self.assertIsNone(staff.initial_snapshot().by_current_session(world.identity))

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
                self.assertNotIn("Repeat the same command", text)
                self.assertIn(f"the conversation uses codex:{model}:{effort}", text)
                save.assert_not_called()
                prepare.assert_not_called()
                self.assertEqual(models_registry.current_launch_snapshot().text, before)
                self.assertFalse((world.folder / "README.md").exists())
                self.assertIsNone(staff.initial_snapshot().by_current_session(world.identity))
                self.assertFalse(producer_creation.cast_path("dwight").exists())

    @contextmanager
    def journal_fixture(self) -> Generator[ProducerAdmissionWorld]:
        with (producer_first_fixture("codex") as world,
              patch.object(roster, "roster", return_value=roster.Roster([], [])),
              patch.object(accounts, "session_started_at", return_value=datetime.now(timezone.utc)),
              patch.object(accounts.WorkerModelRecorder, "codex_transcript_model",
                           return_value=accounts.ObservedSessionModel("gpt-test", "medium")),
              patch.object(producer_lifecycle, "install_producer_media_rules"),
              patch.object(producer_lifecycle, "tell_list_producer"),
              patch.object(stop_resume, "stop_producer", return_value=stop_resume.NotRunning(world.identity)),
              patch.object(stop_resume, "resume", return_value=stop_resume.ClaudeUp(world.identity, world.pane, "fixture")),
              patch.dict(os.environ, {"MODELS_CONFIG_PUBLISH": "later"})):
            (world.folder / "README.md").unlink()
            self.live_pane(world, "original")
            yield world

    def test_cast_preview_reads_a_plain_daemon_client_without_a_pane_report(self) -> None:
        native = pane_reader.native_process
        with self.journal_fixture() as world:
            world.case.client.rows[-1]["session_id"] = ""
            proc = Path(os.environ["HERDR_PROC"])
            fake_herdr.write_argv(proc, 456, ["codex"])
            (proc / "456/cwd").symlink_to(world.folder)
            session = codex_daemon.DaemonSession(world.identity, str(world.folder), "idle", user_thread=True)
            with (patch.object(pane_reader, "native_process", native),
                  patch.object(pane_reader, "process_environment", return_value=world.environment),
                  patch.object(codex_daemon, "loaded_sessions", return_value=[session])):
                status, text = self.invoke(world.identity, "producer", "dwight", "--dry-run")
            self.assertEqual(status, 0, text)
            self.assertIn(world.identity, text)

    def test_cast_test_producer_keeps_home_without_blocking_a_unit_branch(self) -> None:
        with self.journal_fixture() as world, patch.object(remote, "local_machine", return_value="natedev"):
            home = world.case.root
            world.folder = home
            status, text = self.invoke(world.identity, "producer", "i1716-dwight")
            self.assertEqual(status, 0, text)
            snapshot = staff.initial_snapshot()
            row, = snapshot.rows
            self.assertEqual(row.kind, "test_producer")
            self.assertEqual(row.worktree, staff.PresentWorktree("natedev", home))

            checkout = home / "checkout"
            _ = subprocess.run(["git", "init", "-q", "-b", "main", str(checkout)], check=True)
            self.assertEqual(worktrees.branch_keep_reason(checkout, "unit-feature", snapshot), "")

    def test_new_conversation_replaces_only_at_the_first_write(self) -> None:
        old = fixture_runtime_id("previous")
        for active, by_id in ((False, True), (True, True), (True, False)):
            with self.subTest(active=active, by_id=by_id), self.journal_fixture() as world:
                journal = producer_creation.cast_path("dwight")
                producer_creation.write_record(journal, {"stage": "started", "session": "previous",
                                                        "identity": old, "job": "Old work"})
                before = journal.read_bytes()
                if active:
                    world.case.client.rows.append({"pane_id": "w1:p9", "workspace_id": "w1", "terminal_id": "old",
                                                   "label": "previous", "session_id": old})
                args = (world.identity if by_id else "original", "producer", "dwight", "--job", "New work")

                def sessions(_client: herdr.Herdr, pane: Mapping[str, object]) -> set[str]:
                    return {str(pane["session_id"])}

                with patch.object(pane_launch, "native_sessions", side_effect=sessions):
                    status, text = self.invoke(*args, "--dry-run")
                    self.assertEqual(status, 0, text)
                    self.assertIn("job New work", text)
                    self.assertEqual(journal.read_bytes(), before)
                    with patch.object(stop_resume, "prove_producer_adoption", side_effect=ValueError("profile changed")):
                        status, text = self.invoke(*args)
                    self.assertEqual(status, 2, text)
                    self.assertIn("profile changed", text)
                    self.assertNotIn("Repeat the same command", text)
                    self.assertEqual(journal.read_bytes(), before)
                    status, text = self.invoke(*args)
                self.assertEqual(status, 0, text)
                row, = staff.initial_snapshot().rows
                self.assertEqual(row.current_session, world.identity)
                self.assertIn("producer.dwight=codex:gpt-test:medium", models_registry.current_launch_snapshot().text)
                self.assertEqual((world.folder / "README.md").read_text(), producer_lifecycle.producer_readme("dwight", "New work"))
                self.assertFalse(journal.exists())

    def test_started_cast_accepts_another_selector_after_staff_admission(self) -> None:
        for by_id in (True, False):
            with self.subTest(by_id=by_id), self.journal_fixture() as world:
                first, second = (world.identity, "original") if by_id else ("original", world.identity)
                with patch.object(pane_record, "write", side_effect=OSError("pane write")):
                    status, text = self.invoke(first, "producer", "dwight", "--job", "Saved work")
                self.assertEqual(status, 2, text)
                self.assertIn("agents retire dwight", text)
                journal = producer_creation.cast_path("dwight")
                self.assertEqual(producer_creation.read_record(journal)["stage"], "started")
                self.assertNotIn("staff", producer_creation.read_record(journal))
                original, = staff.initial_snapshot().rows
                status, text = self.invoke(second, "producer", "dwight")
                self.assertEqual(status, 0, text)
                self.assertIn("job Saved work", text)
                self.assertNotIn("already producer", text)
                row, = staff.initial_snapshot().rows
                self.assertEqual(row.id, original.id)
                self.assertFalse(journal.exists())

    def test_stopped_cast_accepts_only_its_own_selectors(self) -> None:
        for selector in ("id", "original", "dwight"):
            with self.subTest(selector=selector), self.journal_fixture() as world:
                with patch.object(stop_resume, "resume", return_value=stop_resume.ResumeFailed(world.identity, "stopped")):
                    status, text = self.invoke(world.identity, "producer", "dwight")
                self.assertEqual(status, 2, text)
                self.assertIn("Repeat the same command", text)
                self.assertIn("agents retire dwight", text)
                journal = producer_creation.cast_path("dwight")
                self.assertEqual(producer_creation.read_record(journal)["stage"], "admitted")
                row, = staff.initial_snapshot().rows
                self.assertEqual(producer_creation.read_record(journal)["staff"], row.id)
                world.case.client.rows.clear()
                world.active = False
                status, text = self.invoke("unrelated", "producer", "dwight")
                self.assertEqual(status, 2, text)
                self.assertIn("no live conversation", text)
                self.assertNotIn("Repeat the same command", text)
                panes = [{"pane_id": pane, "label": "original", "session_id": world.identity} for pane in ("p1", "p2")]
                with (patch.object(world.case.client, "panes", return_value=panes),
                      patch.object(pane_launch, "native_sessions", return_value={world.identity})):
                    status, text = self.invoke("original", "producer", "dwight")
                self.assertEqual(status, 2, text)
                self.assertIn("several tabs match", text)
                self.assertNotIn("Repeat the same command", text)
                status, text = self.invoke(world.identity if selector == "id" else selector, "producer", "dwight")
                self.assertEqual(status, 0, text)
                self.assertIn(f"before {world.identity}, after {world.identity}", text)
                self.assertFalse(journal.exists())

    def test_staff_owner_controls_a_stale_journal(self) -> None:
        with self.journal_fixture() as world:
            journal = producer_creation.cast_path("dwight")
            old = fixture_runtime_id("previous")
            producer_creation.write_record(journal, {"stage": "admitted", "session": old, "identity": old, "staff": old})
            before = journal.read_bytes()
            for current in (old, world.identity):
                row = staff.StaffRow(staff.native_id(old), "producer", "dwight", staff.STAFF_ROOT,
                                     current_session=staff.native_id(current))
                with patch.object(staff, "initial_snapshot", return_value=staff.StaffSnapshot((row,))):
                    args = (world.identity, "producer", "dwight")
                    if current == old:
                        status, text = self.invoke(*args)
                        self.assertEqual(status, 2, text)
                        self.assertIn(f"agents cast {world.identity} producer NEW_NAME", text)
                        self.assertNotIn("Repeat the same command", text)
                        self.assertEqual(journal.read_bytes(), before)
                    else:
                        for flags in (("--dry-run",), ()):
                            status, text = self.invoke(*args, *flags)
                            self.assertEqual(status, 0, text)
                            self.assertIn("already producer dwight", text)
                            self.assertEqual(journal.exists(), bool(flags))

    def test_retirement_after_a_failed_notice_and_transfer_frees_the_name(self) -> None:
        with self.journal_fixture() as world:
            _ = fixture_list_producer()
            journal = producer_creation.cast_path("dwight")
            args = (world.identity, "producer", "dwight")
            with patch.object(producer_lifecycle, "tell_list_producer", side_effect=ValueError("notice failed")):
                status, text = self.invoke(*args)
            self.assertEqual(status, 2, text)
            self.assertIn("notice failed", text)
            saved = producer_creation.read_record(journal)
            self.assertEqual(saved["stage"], "resumed")
            before = journal.read_bytes(), journal.stat().st_mtime_ns
            status, text = self.invoke(*args, "--dry-run")
            self.assertEqual(status, 0, text)
            self.assertEqual(text, "Finish the saved cast for producer dwight and send the List notice.\n")
            self.assertEqual((journal.read_bytes(), journal.stat().st_mtime_ns), before)
            row = staff.initial_snapshot().by_current_session(world.identity)
            assert row is not None
            replacement = staff.native_id(fixture_runtime_id("new producer conversation"))
            proof = staff.NativeOwnerStart("codex", remote.local_machine(), datetime.now(timezone.utc))
            moved = staff.update_current_session(row.current_session, replacement, expected_owner=row, owner_start=proof)
            _ = (world.folder / "handoff.md").write_text("No work.")
            with (patch.object(producer_lifecycle, "_machinery_stop"), patch.object(staff, "require_stopped")):
                self.assertEqual(producer_lifecycle.retire("dwight", to=None), 0)
            self.assertFalse(journal.exists())
            self.assertEqual(saved["staff"], moved.id)
            status, text = self.invoke(*args)
            self.assertEqual(status, 0, text)
            self.assertIn(f"before {world.identity}, after {world.identity}", text)

    def test_another_staff_row_cannot_continue_the_same_conversation(self) -> None:
        with self.journal_fixture() as world:
            journal = producer_creation.cast_path("dwight")
            args = (world.identity, "producer", "dwight")
            with patch.object(producer_lifecycle, "tell_list_producer", side_effect=ValueError("notice failed")):
                status, text = self.invoke(*args)
            self.assertEqual(status, 2, text)
            self.assertIn("notice failed", text)
            replacement = staff.StaffRow(staff.native_id(fixture_runtime_id("replacement")), "producer", "dwight",
                                         staff.STAFF_ROOT, current_session=staff.native_id(world.identity))
            with (patch.object(staff, "initial_snapshot", return_value=staff.StaffSnapshot((replacement,))),
                  patch.object(producer_lifecycle, "tell_list_producer") as notice):
                status, text = self.invoke(*args)
                self.assertEqual(status, 0, text)
                self.assertIn("already producer dwight", text)
                notice.assert_not_called()
                self.assertFalse(journal.exists())

    def test_unowned_journal_cannot_resume_a_stopped_producer(self) -> None:
        for stage in ("started", "admitted", "resumed"):
            with self.subTest(stage=stage), self.journal_fixture() as world:
                journal = producer_creation.cast_path("dwight")
                producer_creation.write_record(journal, {"stage": stage, "session": "original", "identity": world.identity,
                                                        "job": "Old work", "tab": "original", "pane": world.pane})
                with patch.object(world.case.client, "panes", return_value=[]):
                    status, text = self.invoke("original", "producer", "dwight")
                self.assertEqual(status, 2, text)
                self.assertIn("no live conversation", text)
                self.assertNotIn("Repeat the same command", text)
                status, text = self.invoke("original", "producer", "dwight", "--job", "New work")
                self.assertEqual(status, 0, text)
                self.assertIn("job Old work" if stage == "started" else "job New work", text)
                self.assertFalse(journal.exists())

    def test_invalid_stage_gives_the_removal_command(self) -> None:
        with self.journal_fixture() as world:
            journal = producer_creation.cast_path("dwight")
            for fields in ({}, {"stage": "unknown"}):
                producer_creation.write_record(journal, {"identity": world.identity, "session": "original", **fields})
                status, text = self.invoke("original", "producer", "dwight")
                self.assertEqual(status, 2, text)
                self.assertIn(f"rm {shlex.quote(str(journal))}\nThen repeat the command.", text)
                self.assertNotIn("Repeat the same command", text)
                self.assertTrue(journal.exists())
            journal.unlink()
            status, text = self.invoke("original", "producer", "dwight")
            self.assertEqual(status, 0, text)

    def test_cast_repeats_each_interrupted_write(self) -> None:
        name = "i1716-p7h-prod"
        for failure in ("publication unconfirmed", "README", "staff", "second proof", "pane publication", "notice"):
            with (self.subTest(failure=failure), producer_first_fixture("codex") as world,
                  patch.object(roster, "roster", return_value=roster.Roster([], [])),
                  patch.object(accounts, "session_started_at", return_value=datetime.now(timezone.utc)),
                  patch.object(accounts.WorkerModelRecorder, "codex_transcript_model") as rollout,
                  patch.object(producer_lifecycle, "install_producer_media_rules"),
                  patch.object(producer_lifecycle, "tell_list_producer") as notice,
                  patch.object(stop_resume, "stop_producer", return_value=stop_resume.NotRunning(world.identity)) as stop,
                  patch.object(stop_resume, "resume", return_value=stop_resume.ClaudeUp(world.identity, world.pane, "fixture")) as resume,
                  patch.dict(os.environ, {"MODELS_CONFIG_PUBLISH": "later"})):
                world.folder = world.folder.rename(world.folder.with_name(name))
                readme = world.folder / "README.md"
                readme.unlink()
                self.live_pane(world, name)
                journal = producer_creation.cast_path(name)
                first = accounts.ObservedSessionModel("gpt-test", "medium")
                rollout.return_value = first
                args = (world.identity, "producer", name)
                with ExitStack() as fault:
                    if failure == "README":
                        _ = fault.enter_context(patch.object(producer_lifecycle, "prepare_folder", side_effect=OSError(failure)))
                    elif failure == "staff":
                        _ = fault.enter_context(patch.object(staff, "ensure", side_effect=staff.StaffRefused(failure)))
                    elif failure == "publication unconfirmed":
                        apply = models_registry.apply_cast_profile

                        def unconfirmed(edit: models_registry.ConditionalProfileRows) -> models_registry.SavedRegistry:
                            return apply(edit)._replace(publication=models_registry.RegistryPublication.UNCONFIRMED)

                        _ = fault.enter_context(patch.object(models_registry, "apply_cast_profile", side_effect=unconfirmed))
                    elif failure == "notice":
                        notice.side_effect = ValueError("List notice failed")
                    else:
                        count = 3 if failure == "pane publication" else 2
                        rollout.side_effect = [first] * count + [accounts.ObservedSessionModel("gpt-test", "high")]
                    status, text = self.invoke(*args)
                self.assertEqual(status, 2, text)
                self.assertIn("Repeat the same command", text)
                self.assertIn("model row", text)
                self.assertEqual(producer_creation.read_record(journal)["stage"], "resumed" if failure == "notice" else "started")
                self.assertEqual(readme.exists(), failure not in ("README", "publication unconfirmed"))
                self.assertEqual(len(staff.initial_snapshot().rows), int(failure in ("pane publication", "notice")))
                if failure == "notice":
                    stop.assert_called_once()
                    resume.assert_called_once()
                    notice.reset_mock()
                    notice.side_effect = None
                else:
                    stop.assert_not_called()
                rollout.side_effect = None
                rollout.return_value = accounts.ObservedSessionModel("gpt-test", "high")
                status, text = self.invoke(*args)
                self.assertEqual(status, 0, text)
                self.assertFalse(journal.exists())
                self.assertTrue(readme.is_file())
                row, = staff.initial_snapshot().rows
                self.assertEqual(row.current_session, world.identity)
                self.assertTrue(pane_record.read(world.case.client.session)[world.pane].get("producer_binding"))
                lines = models_registry.current_launch_snapshot().text.splitlines()
                effort = "medium" if failure == "notice" else "high"
                self.assertEqual([line for line in lines if line.startswith(f"producer.{name}=")],
                                 [f"producer.{name}=codex:gpt-test:{effort}"])
                with (patch.object(producer_creation, "write_record") as write,
                      patch.object(models_registry, "save_registry") as save):
                    status, text = self.invoke(*args)
                    self.assertEqual(status, 0, text)
                    self.assertIn(f"already producer {name}", text)
                    write.assert_not_called()
                    save.assert_not_called()
                notice.assert_called_once()
                stop.assert_called_once()
                resume.assert_called_once()

    @staticmethod
    def live_pane(world: ProducerAdmissionWorld, name: str = "dwight") -> None:
        world.active = True
        client = world.case.client
        variable = "CODEX_HOME" if world.kind == "codex" else "CLAUDE_CONFIG_DIR"
        world.environment = {variable: str(world.home), "HERDR_SESSION": client.session, "HERDR_PANE_ID": world.pane}
        client.rows.append({"pane_id": world.pane, "workspace_id": "w1", "terminal_id": "fixture",
                            "label": name, "session_id": world.identity})

    def test_claude_key_must_match_both_accounts(self) -> None:
        with (producer_first_fixture("claude") as world,
              patch.object(roster, "roster", return_value=roster.Roster([], [])),
              patch.object(restart, "claude_pane_profile", return_value=session_footer.ScreenModel("opus-4-6", "high"))):
            self.live_pane(world)
            destination = accounts.NamedAccount("claude4", world.case.root / ".claude4")
            project = destination.dir / "projects/example"
            project.mkdir(parents=True)
            _ = (project / f"{world.identity}.jsonl").write_text("{}")
            readme = world.folder / "README.md"
            readme.unlink()
            before = models_registry.current_launch_snapshot().text
            for same in (False, True):
                def version(key: str, home: Path, timeout: float) -> str:
                    del timeout
                    suffix = "4-6" if same or home == world.home else "4-5"
                    return f"claude-{key}-{suffix}"

                with (self.subTest(same=same), patch.object(accounts, "role_account", return_value=destination),
                      patch.object(restart, "claude_account_model", side_effect=version)):
                    status, text = self.invoke("dwight", "producer", *(["--dry-run"] if same else []))
                    self.assertEqual(status, 0 if same else 2, text)
                    self.assertIn("producer.dwight=claude:opus:high" if same else "claude4", text)
                    self.assertFalse(readme.exists())
                    self.assertFalse(producer_creation.cast_path("dwight").exists())
                    self.assertEqual(models_registry.current_launch_snapshot().text, before)

    def test_codex_rollout_retry_and_registry_effort(self) -> None:
        started = datetime.now(timezone.utc)
        with (producer_first_fixture("codex") as world, patch.object(accounts, "session_started_at", return_value=started)):
            self.live_pane(world)
            path = world.home / "sessions" / f"rollout-{world.identity}.jsonl"
            path.parent.mkdir(exist_ok=True)
            header = json.dumps({"type": "session_meta", "timestamp": started.isoformat(), "payload": {"id": world.identity}})
            _ = path.write_text(header + "\n{")
            model = "gpt-6.3-astra"
            effort = "persistent"
            _ = write_registry(world.case.root / "configuration/models.conf", {"codex.agents": {model: effort}}, update=True)
            turn = json.dumps({"type": "turn_context", "timestamp": started.isoformat(),
                               "payload": {"model": model, "effort": effort}})

            def complete(_seconds: float) -> None:
                with path.open("a") as stream:
                    _ = stream.write(turn[1:] + "\n")

            with patch.object(time, "sleep", side_effect=complete) as retry:
                target = cast.observe(world.case.client, world.pane, world.identity, "dwight")
                retry.assert_called_once()
            self.assertEqual((target.settings.model, target.settings.effort), (model, effort))
            self.assertEqual(cast.observe(world.case.client, world.pane, world.identity, "dwight"), target)

    def test_codex_before_first_turn_requires_both_arguments(self) -> None:
        started = datetime.now(timezone.utc)
        with (producer_first_fixture("codex") as world, patch.object(accounts, "session_started_at", return_value=started),
              patch.object(roster, "roster", return_value=roster.Roster([], []))):
            self.live_pane(world)
            path = world.home / "sessions" / f"rollout-{world.identity}.jsonl"
            path.parent.mkdir(exist_ok=True)
            prior = (started - timedelta(days=1)).isoformat()
            _ = path.write_text(json.dumps({"type": "session_meta", "timestamp": prior, "payload": {"id": world.identity}}) + "\n"
                                + json.dumps({"type": "turn_context", "timestamp": prior,
                                              "payload": {"model": "old", "effort": "low"}}) + "\n")
            readme = world.folder / "README.md"
            readme.unlink()
            before = models_registry.current_launch_snapshot().text
            for flags in ([], ["--model", "gpt-test"]):
                world.arguments.append(["resume", world.identity, *flags])
                status, text = self.invoke("dwight", "producer")
                self.assertEqual(status, 2, text)
                self.assertNotIn("Repeat the same command", text)
                self.assertIn("send one message", text)
                self.assertFalse(readme.exists())
                self.assertFalse(producer_creation.cast_path("dwight").exists())
                self.assertEqual(models_registry.current_launch_snapshot().text, before)
            world.arguments.append(["resume", world.identity, "--model", "gpt-test", "-c", 'model_reasoning_effort="high"'])
            status, text = self.invoke("dwight", "producer", "--dry-run")
            self.assertEqual(status, 0, text)
            self.assertIn("producer.dwight=codex:gpt-test:high", text)

    def test_cast_waits_for_the_codex_daemon_before_resume(self) -> None:
        self.check_daemon_stop(drops=True)

    def test_cast_does_not_start_when_the_daemon_keeps_the_thread(self) -> None:
        self.check_daemon_stop(drops=False)

    def check_daemon_stop(self, *, drops: bool) -> None:
        read = herdr.read_conversation
        stop = stop_resume.stop_producer
        with self.journal_fixture() as world:
            case = world.case
            remaining = 2
            native = pane_reader.NativeAgentProcess(codex_daemon.DaemonThread(world.identity), "generation-1", world.environment)

            def same_process(_pid: int, _started: str) -> bool:
                return world.active

            def signal_exit(_pid: int, _signal: int) -> None:
                world.active = False

            def scan(*, wanted: str) -> herdr.CodexConversations:
                nonlocal remaining
                self.assertEqual(wanted, world.identity)
                if world.active:
                    return herdr.CodexConversations({wanted: (456,)}, ())
                if not drops or remaining:
                    remaining -= 1
                    return herdr.CodexConversations({wanted: ()}, ())
                return herdr.CodexConversations({}, ())

            def resume(_session: str, *, why: str, client: herdr.Herdr) -> stop_resume.ClaudeUp | stop_resume.ResumeFailed:
                del why, client
                current = stop_resume.running_on_account(world.identity, world.pane, kind="codex")
                if isinstance(current, stop_resume.ResumeFailed):
                    return current
                return stop_resume.ClaudeUp(world.identity, world.pane, "codex1")

            with (patch.object(pane_reader, "native_process", return_value=native),
                  patch.object(stop_resume, "stop_producer", stop),
                  patch.object(stop_resume, "_signal_process", side_effect=signal_exit),
                  patch.object(stop_resume, "_same_process", side_effect=same_process),
                  patch.object(herdr, "check_native_target", return_value=True),
                  patch.object(herdr, "read_conversation", read),
                  patch.object(herdr, "codex_conversations", side_effect=scan),
                  patch.object(stop_resume, "resume", side_effect=resume) as start):
                status, text = self.invoke(world.identity, "producer", "dwight")
            if not drops:
                self.assertEqual(status, 2, text)
                self.assertIn("Codex still holds the conversation", text)
                start.assert_not_called()
                self.assertAlmostEqual(case.clock.elapsed, STOP_BUDGET_SECONDS + 60)
                return
            self.assertEqual(status, 0, text)
            start.assert_called_once()
            self.assertAlmostEqual(case.clock.elapsed, 0.2)
            self.assertLessEqual(case.clock.elapsed, STOP_GRACE_SECONDS)

    def test_cast_reports_an_unconfirmed_source_close(self) -> None:
        with self.journal_fixture() as world:
            with (patch.object(stop_resume, "resume", return_value=stop_resume.ClaudeUp(world.identity, "w2:p8", "codex1")),
                  patch.object(world.case.client, "close_tab_confirmed", return_value=False)):
                status, text = self.invoke(world.identity, "producer", "dwight")
            self.assertEqual(status, 0, text)
            self.assertIn(f"Kept the source pane {world.pane}.", text)

    def test_cast_closes_only_its_empty_source_terminal(self) -> None:
        for route in ("new", "same", "retry", "resumed", "busy", "replacement"):
            with self.subTest(route=route), self.journal_fixture() as world:
                client = world.case.client
                source = world.pane
                destination = source if route == "same" else "w2:p8"
                args = (world.identity, "producer", "dwight")

                def resume(*_args: object, **_kwargs: object) -> stop_resume.ClaudeUp:
                    world.active = route == "busy"
                    if route == "replacement":
                        client.rows[-1]["terminal_id"] = "other"
                    return stop_resume.ClaudeUp(world.identity, destination, "codex1")

                if route == "retry":
                    with patch.object(stop_resume, "resume", return_value=stop_resume.ResumeFailed(world.identity, "failed")):
                        self.assertEqual(self.invoke(*args)[0], 2)
                    self.assertFalse(client.closed)
                    world.active = False
                with patch.object(stop_resume, "resume", side_effect=resume) as start:
                    if route == "resumed":
                        with patch.object(client, "close_tab_confirmed", side_effect=RuntimeError("interrupted")):
                            self.assertEqual(self.invoke(*args)[0], 2)
                    status, text = self.invoke(*args)
                    start.assert_called_once()
                self.assertEqual(status, 0, text)
                self.assertEqual(client.closed, [source] if route in ("new", "retry", "resumed") else [])
                self.assertEqual(any(row["pane_id"] == source for row in client.rows), not client.closed)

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
                  patch.object(staff, "list_keeper_id", return_value=staff.StaffId(fixture_runtime_id("keeper"))),
                  patch.object(restart_support, "send_message", return_value={"kind": "sent"}) as send,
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
                send.assert_called_once()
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
