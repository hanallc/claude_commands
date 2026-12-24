"""Check restart record migration with private staff and shutdown stores."""
from __future__ import annotations

import fcntl
import io
import json
import os
import shlex
import subprocess
import sys
import tempfile
from contextlib import redirect_stderr
from dataclasses import replace
from pathlib import Path
from typing import cast, override
from unittest.mock import patch


from scripts.production import staff
from scripts.production.staff_test_support import (
    create_staff_launch_claude_account, fixture_member, fixture_runtime_id, write_staff_launch_accounts,
)
from scripts.accounts import accounts
from scripts.agents import pane_record, remote, restart, shutdown_record, worker_lifecycle
from scripts.agents.test_support import ShutdownTestCase
from scripts.herdr import pane_reader, herdr
from scripts.herdr.missing_binary import MISSING_HERDR_BIN
from scripts.lint.memory_test_support import write_config_fixture
from scripts.lib.test_models_registry import write_registry
from scripts.worktree import worktree_records


class ShutdownRecordTests(ShutdownTestCase):
    root: Path = Path()

    @override
    def setUp(self) -> None:
        super().setUp()
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        write_staff_launch_accounts(self.root)
        _ = cast(object, self.enterContext(patch.dict(os.environ, {
            "HOME": str(self.root), "AGENT_NOTES_DIR": str(self.root / "notes"),
            "SHUTDOWN_STATE_DIR": str(self.root / "shutdown"), "HERDR_BIN": MISSING_HERDR_BIN})))
        create_staff_launch_claude_account("claude2", "claude2@example.invalid")

    def test_command_limit_ends_before_a_free_record_lock(self) -> None:
        output = io.StringIO()
        with (shutdown_record.active_operation(record_lock_seconds=5),
              worker_lifecycle.operation_deadline(deadline=10),
              patch("time.monotonic", return_value=11),
              self.assertRaises(shutdown_record.RecordBusy) as caught):
            shutdown_record.remove_started(["worker"])
        self.assertIn("command time limit", str(caught.exception))
        self.assertNotIn("busy", str(caught.exception))
        with redirect_stderr(output):
            restart._report_record_busy("worker", "worker", caught.exception, "retry-command")  # pyright: ignore[reportPrivateUsage]
        self.assertIn("Nate runs retry-command there.", output.getvalue())
        self.assertNotIn("Nate waits", output.getvalue())

    def test_lock_wait_ends_before_the_command_limit(self) -> None:
        with (shutdown_record.active_operation(record_lock_seconds=5),
              shutdown_record.record_path().with_suffix(".lock").open("a") as holder,
              worker_lifecycle.operation_deadline(deadline=30)):
            fcntl.flock(holder, fcntl.LOCK_EX)
            with (patch("time.monotonic", side_effect=[10, 11, 15, 15]),
                  patch("select.select"),
                  self.assertRaisesRegex(shutdown_record.RecordBusy, "the record is busy")):
                shutdown_record.remove_started(["worker"])

    def test_row_folder_translates_only_local_saved_paths(self) -> None:
        old = self.root / "former"
        new = self.root / "current"
        new.mkdir()
        machine = remote.local_machine()
        other = "mac" if machine != "mac" else "natedev"
        owner = fixture_member("showrunner", name="record-owner")
        unit = fixture_member("unit", name="moved", parent=owner.id)
        rows = staff.StaffSnapshot(())
        with patch.object(worktree_records, "resolve_saved_path", return_value=new) as resolve:
            launch = replace(unit, launch_folder=staff.SessionLaunchFolder(machine, old))
            self.assertEqual(shutdown_record.row_folder(launch, rows), (machine, new))
            tree = replace(unit, worktree=staff.PresentWorktree(machine, old))
            self.assertEqual(shutdown_record.row_folder(tree, rows), (machine, new))
            remote_tree = replace(tree, worktree=staff.PresentWorktree(other, old))
            self.assertEqual(shutdown_record.row_folder(remote_tree, rows), (other, old))
        self.assertEqual([call.args for call in resolve.call_args_list], [(old,), (old,)])

    def nested_showrunner(self, machine: str) -> tuple[staff.StaffRow, Path]:
        checkout = (self.root / "checkout").resolve()
        _ = subprocess.run(["git", "init", "-q", str(checkout)], check=True)
        document = checkout / "docs" / "fixture-production.md"
        document.parent.mkdir()
        _ = document.write_text("# Fixture production\n")
        row = fixture_member("showrunner", name="nested", doc=staff.LiveDoc(machine, document))
        return row, checkout

    def test_restart_starts_a_showrunner_in_the_git_top_level(self) -> None:
        row, checkout = self.nested_showrunner(remote.local_machine())
        record = staff.StaffSnapshot((row,))
        configuration = self.root / "conf"
        _ = write_config_fixture(configuration / "shutdown.conf")
        _ = write_registry(configuration / "models.conf")
        home = self.root / ".claude2"
        launch_result = herdr.AgentLaunched("w1:p1", herdr.PromptSubmissionNotRequired())

        def prepare(_session: str, cwd: str, env: dict[str, str],
                    unset: frozenset[str]) -> herdr.PreparedAgentEnvironment:
            return herdr.PreparedAgentEnvironment(Path(cwd), env, unset)

        with (patch.dict(os.environ, {"CONF_DIR": str(configuration)}),
              patch.object(herdr, "read_conversation", return_value=herdr.StoppedConversation()),
              patch.object(pane_record, "publication_for_session", return_value=None),
              patch.object(restart, "session_launch", return_value=("claude", {}, ["--resume", row.current_session])),
              patch.object(restart, "named_account_environment", return_value={"CLAUDE_CONFIG_DIR": str(home)}),
              patch.object(herdr.Herdr, "saved_row_tab", return_value=herdr.NewTab(row.name, row.name)),
              patch.object(pane_reader.HerdrReader, "panes", return_value=[]),
              patch.object(herdr.Herdr, "remember_row_tab"),
              patch.object(herdr, "prepare_session_environment", side_effect=prepare),
              patch.object(herdr, "launch_prepared_agent", return_value=launch_result) as launch):
            self.assertEqual(restart.start_row(row, record, herdr.Herdr("fixture"),
                target_account=accounts.NamedAccount("claude2", home),
                worker_scope=restart.WorkerRestartScope.SELECTED_ROWS), "w1:p1")
        launch.assert_called_once()
        prepared = cast(herdr.PreparedAgentEnvironment, launch.call_args.args[2])
        self.assertEqual(prepared.directory, checkout)

    def test_restart_starts_no_pane_for_a_removed_worktree(self) -> None:
        folder = self.root / "removed"
        boss = fixture_member("showrunner", name="boss")
        row = fixture_member("unit", name="gone", parent=boss.id,
                             worktree=staff.RemovedWorktree(remote.local_machine(), folder))
        record = staff.StaffSnapshot((boss, row))
        with (patch.object(herdr, "read_conversation", return_value=herdr.StoppedConversation()),
              patch.object(herdr, "prepare_session_environment") as prepare,
              patch.object(herdr, "launch_prepared_agent") as launch,
              self.assertRaises(ValueError) as refused):
            _ = restart.start_row(row, record, herdr.Herdr("fixture"))
        self.assertEqual(str(refused.exception), f"gone: the worktree {folder} was removed; no pane starts")
        prepare.assert_not_called()
        launch.assert_not_called()
        self.assertEqual(shutdown_record.row_folder(row, record), (remote.local_machine(), folder))

    def test_restart_refuses_a_saved_row_whose_folder_is_missing(self) -> None:
        """List 698: a row whose saved folder is gone starts no pane in another folder."""
        boss = fixture_member("showrunner", name="boss")
        tree = self.root / "deleted-tree"
        unit = fixture_member("unit", name="lost", parent=boss.id,
                              worktree=staff.PresentWorktree(remote.local_machine(), tree))
        session = replace(fixture_member("showrunner", name="standalone"),
                          launch_folder=staff.SessionLaunchFolder(remote.local_machine(), self.root / "deleted-folder"))
        record = staff.StaffSnapshot((boss, unit, session))
        configuration = self.root / "conf"
        _ = write_config_fixture(configuration / "shutdown.conf")
        _ = write_registry(configuration / "models.conf")
        for row, folder in ((unit, tree), (session, self.root / "deleted-folder")):
            with self.subTest(row=row.name):
                self.assertFalse(folder.exists())
                with (patch.dict(os.environ, {"CONF_DIR": str(configuration)}),
                      patch.object(herdr, "read_conversation", return_value=herdr.StoppedConversation()),
                      patch.object(pane_record, "publication_for_session", return_value=None),
                      patch.object(restart, "session_launch", return_value=("claude", {}, ["--resume", row.current_session])),
                      patch.object(restart, "named_account_environment", return_value={}),
                      patch.object(herdr.Herdr, "saved_row_tab", return_value=herdr.NewTab(row.name, row.name)),
                      patch.object(pane_reader.HerdrReader, "panes", return_value=[]),
                      patch.object(herdr.Herdr, "remember_row_tab"),
                      patch.object(herdr, "launch_prepared_agent") as launch,
                      self.assertRaises(OSError) as refused):
                    _ = restart.start_row(row, record, herdr.Herdr("fixture"),
                                          target_account=accounts.NamedAccount("claude2", self.root / ".claude2"),
                                          worker_scope=restart.WorkerRestartScope.SELECTED_ROWS)
                self.assertEqual(str(refused.exception), f"nix_env: {folder}: directory does not exist")
                launch.assert_not_called()
                self.assertFalse(folder.exists())

    def test_remote_showrunner_folder_comes_from_the_document_machine(self) -> None:
        row, checkout = self.nested_showrunner("mac")
        run = subprocess.run

        def run_fixture(arguments: list[str], *, input: str, capture_output: bool,
                        text: bool, check: bool) -> subprocess.CompletedProcess[str]:
            self.assertEqual(arguments[:4], ["ssh", "-o", "BatchMode=yes", "mac"])
            command = shlex.split(arguments[4])
            return run([sys.executable, *command[1:]], input=input, capture_output=capture_output,
                       text=text, check=check)

        with (patch.object(remote, "other_machine", return_value="mac"),
              patch.object(subprocess, "run", side_effect=run_fixture) as transport):
            self.assertEqual(shutdown_record.row_folder(row, staff.StaffSnapshot((row,))), ("mac", checkout))
        transport.assert_called_once()

    def test_shutdown_rerun_after_first_worker_stop(self) -> None:
        owner = fixture_member("showrunner", name="record-owner")
        unit = fixture_member("unit", name="retained-unit", parent=owner.id)
        first = fixture_member("worker", name="impl", parent=unit.id)
        second = fixture_member("worker", name="test", parent=unit.id)
        shutdown_record.update(started=[], pending=[unit.id, first.id, second.id, first.id])
        shutdown_record.update(started=[first.id], pending=[unit.id, second.id])
        shutdown_record.update(started=[first.id], pending=[unit.id, second.id])
        self.assertEqual(shutdown_record.read(), [unit.id, second.id])
        self.assertCountEqual(staff.snapshot().find(kind="worker", parent=unit.id), [first, second])

    def test_remove_started_uses_the_record_lock_and_preserves_other_rows(self) -> None:
        row = fixture_member("producer", name="record-started")
        shutdown_record.save(["earlier", str(row.id), "other"])
        with staff.row_operation(str(row.id)):
            with patch.object(fcntl, "flock", wraps=fcntl.flock) as locked:
                shutdown_record.remove_started([str(row.id)])
        locked.assert_called_once()
        self.assertEqual(locked.call_args.args[1], fcntl.LOCK_EX)
        self.assertEqual(shutdown_record.read(), ["earlier", "other"])

    def test_migration_resumes_after_first_file_and_finished_rerun_changes_nothing(self) -> None:
        owner = fixture_member("showrunner", name="record-owner")
        unit = fixture_member("unit", name="old", parent=owner.id)
        unit = staff.update_current_session(unit.current_session,
            staff.native_id(fixture_runtime_id("record-unit-current")))
        shutdown_record.save(["old", str(owner.current_session), str(unit.current_session)])
        staff_before = staff.snapshot().rows

        changed = shutdown_record.migrate(stop_after_first=True)

        self.assertEqual(len(changed), 1)
        self.assertEqual(shutdown_record.read(), [str(unit.id), str(owner.id)])
        path = shutdown_record.record_path()
        before = (path.read_bytes(), path.stat().st_mtime_ns)
        self.assertEqual(shutdown_record.migrate(), ())
        self.assertEqual(shutdown_record.migrate(), ())
        self.assertEqual((path.read_bytes(), path.stat().st_mtime_ns), before)
        self.assertEqual(staff.snapshot().rows, staff_before)

    def test_migration_converts_known_entries_and_preserves_missing_entries_on_rerun(self) -> None:
        owner = fixture_member("showrunner", name="record-owner")
        unit = fixture_member("unit", name="known", parent=owner.id)
        shutdown_record.save([unit.name, "missing"])
        path = shutdown_record.record_path()
        staff_before = staff.snapshot().rows
        errors = io.StringIO()

        with redirect_stderr(errors):
            self.assertEqual(shutdown_record.migrate(), (str(path),))
        self.assertEqual(shutdown_record.read(), [str(unit.id), "missing"])
        before = (path.read_bytes(), path.stat().st_mtime_ns, path.stat().st_ctime_ns)
        with redirect_stderr(errors):
            self.assertEqual(shutdown_record.migrate(), ())
            self.assertEqual(shutdown_record.migrate(), ())
        self.assertEqual((path.read_bytes(), path.stat().st_mtime_ns, path.stat().st_ctime_ns), before)
        self.assertEqual(errors.getvalue().splitlines(),
            ["missing: migration anomaly: staff ownership is unavailable"] * 3)
        self.assertEqual(staff.snapshot().rows, staff_before)

    def test_migration_resolves_ownership_again_after_clear_without_a_second_row(self) -> None:
        owner = fixture_member("showrunner", name="record-owner")
        unit = fixture_member("unit", name="clear", parent=owner.id)
        shutdown_record.save([unit.name])
        before = staff.snapshot()
        cleared = replace(unit, current_session=staff.native_id(fixture_runtime_id("cleared-session")))
        after = staff.StaffSnapshot(tuple(cleared if row.id == unit.id else row for row in before.rows))
        saved = shutdown_record.record_path().read_bytes()
        with patch.object(staff, "snapshot", side_effect=[before, after]):
            with self.assertRaisesRegex(ValueError, "ownership changed"):
                _ = shutdown_record.migrate()
        self.assertEqual(shutdown_record.record_path().read_bytes(), saved)

        with patch.object(staff, "snapshot", return_value=after):
            self.assertEqual(len(shutdown_record.migrate()), 1)
        self.assertEqual(shutdown_record.read(), [str(unit.id)])
        self.assertEqual(staff.snapshot().rows, before.rows)

    def test_record_rejects_a_copied_identity_object_without_replacing_it(self) -> None:
        path = shutdown_record.record_path()
        path.parent.mkdir(parents=True, exist_ok=True)
        content = json.dumps([{"session_id": "native-session", "unit": "copied-name"}])
        _ = path.write_text(content, encoding="utf-8")
        with self.assertRaises(ValueError):
            _ = shutdown_record.read()
        self.assertEqual(path.read_text(encoding="utf-8"), content)
