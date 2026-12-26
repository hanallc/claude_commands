"""Real-Git acceptance tests for the standing gate checkout contract."""
from __future__ import annotations
from collections.abc import Callable, Collection, Generator
from contextlib import AbstractContextManager, contextmanager, nullcontext, redirect_stderr, redirect_stdout
import fcntl
from functools import partial
import io
import json
import os
from pathlib import Path
import shlex
import subprocess
import sys
import tempfile
import unittest
from typing import TextIO, cast, final, override
from unittest import mock
from scripts.buildlog import store
from scripts.buildlog.store import host_name
from scripts.copies import remote_copy_records
from scripts.copies import copies
from scripts.copies.workspace_test_support import registered_workspace
from scripts.build_queue import admission_records as records, first_step, placement
from scripts.build_queue.queue_view_test_support import publish_queue_view
from scripts.build_targets import gate_targets as gate_target_rules
from scripts.lib.build_steps import GATE_RESULT_UNKNOWN_STATUS, MAC_LINUX_PRELAUNCH_REFUSED_STATUS
from scripts.lib.run_number import RunNumber
from scripts.lib.test_hang_guard import TEST_HANG_GUARD_SECS
from scripts.lib import build_folders, conf, copy_record, scratch, session_call, folder_publication
from scripts.lib.build_copies_test_support import fixture_live_build_root, private_copy_config
from scripts.lint import tmp_sweep
from scripts.lint.memory_test_support import write_config_fixture
from textwrap import dedent
from scripts.mac_test import floor_claims
from scripts.production.cli_fixture import ImmutableGitSeed, invoke_cli
from scripts.lib import finished_output, removal_guard
from scripts.production.nightly_test_support import nightly_cgroup
from scripts.production import nightly_run, staff
from scripts.production.staff_test_support import isolated_staff_file, fixture_member
from scripts.worktree import worktrees
from scripts.copies.standing_copy_test_support import StandingCopyFixture


class ImportTests(unittest.TestCase):
    def test_import_loads_no_modules_from_unit_labels(self) -> None:
        program = dedent("""
            import sys
            import scripts.copies.copies

            forbidden = {
                "scripts.message.unit_labels",
                "scripts.production.showrunners",
                "scripts.production.session_staff",
                "scripts.lib.unit_runs",
            }
            unwanted = sorted(forbidden.intersection(sys.modules))
            if unwanted:
                raise SystemExit("Unexpected imports: " + ", ".join(unwanted))
        """)
        result = subprocess.run(
            [sys.executable, "-c", program], cwd=Path(__file__).resolve().parents[2],
            capture_output=True, text=True, check=False,
        )
        self.assertEqual(result.returncode, 0, result.stderr)


class GateCommandEnvironmentTests(unittest.TestCase):
    def test_command_assignments_keep_the_supervisor_socket_and_run(self) -> None:
        prefix = ["env", "ADMISSION_SOCKET=/tmp/other.sock", "BUILDLOG_RUN=other", "BUILDLOG_PLACEMENT_FILE=other",
                  "FIXTURE=value"]
        self.assertEqual(copies.gate_assignments(prefix), {"FIXTURE": "value"})


class DetachRunTests(unittest.TestCase):
    """List 1079: a run that a Claude session typed lives through a stop of the session."""

    def detach(self, environment: dict[str, str], *, typed: bool = True,
               status: int = 0, options: tuple[str, ...] = ()) -> tuple[int | None, mock.MagicMock, str]:
        base = {"UNIT_DETACHED_RUN": "", "CODEX_THREAD_ID": "", "CLAUDE_CODE_SESSION_ID": "claude-session"}
        with (mock.patch.dict(os.environ, base | environment),
              mock.patch.object(session_call, "typed_by_session", return_value=typed),
              mock.patch.object(subprocess, "run",
                                return_value=subprocess.CompletedProcess([], status)) as started,
              redirect_stderr(io.StringIO()) as errors):
            result = copies.detach_run(["run", "--commit", "abc", *options, "--", "gate.py"])
        return result, started, errors.getvalue()

    def test_a_typed_claude_run_starts_under_detached_runs_and_ends_the_call(self) -> None:
        result, started, _ = self.detach({})
        self.assertEqual(result, 0)
        arguments = cast(list[str], started.call_args.args[0])
        self.assertTrue(arguments[1].endswith("scripts/agents/detached_runs.py"))
        self.assertEqual(arguments[2:4], ["start", "--label"])
        self.assertEqual(arguments[4], "copies.py run --commit abc -- gate.py")
        separator = arguments.index("--", 5)
        self.assertTrue(arguments[separator + 2].endswith("scripts/copies/copies.py"))
        self.assertEqual(arguments[separator + 3:], ["run", "--commit", "abc", "--", "gate.py"])

    def test_detach_keeps_replacement_numbers_only_in_the_command(self) -> None:
        options = ("--replace", "20261225T082204-11-96dd", "--replace", "20261225T082204-33-96dd")
        result, started, _ = self.detach({}, options=options)
        self.assertEqual(result, 0)
        arguments = cast(list[str], started.call_args.args[0])
        self.assertEqual(arguments[4], "copies.py run --commit abc -- gate.py")
        self.assertEqual(arguments[-6:], [*options, "--", "gate.py"])

    def test_a_run_stays_attached_when_it_is_detached_codex_or_not_typed(self) -> None:
        for name, environment, typed in (("already detached", {"UNIT_DETACHED_RUN": "1"}, True),
                                         ("codex", {"CODEX_THREAD_ID": "thread"}, True),
                                         ("no claude session", {"CLAUDE_CODE_SESSION_ID": ""}, True),
                                         ("made by a program", {}, False)):
            with self.subTest(name):
                result, started, _ = self.detach(environment, typed=typed)
                self.assertIsNone(result)
                started.assert_not_called()

    def test_the_detach_status_decides_the_call(self) -> None:
        for status, expected, warned in ((4, None, True), (125, 125, False), (126, 126, False),
                                         (3, None, False), (1, None, True)):
            with self.subTest(status=status):
                result, _, errors = self.detach({}, status=status)
                self.assertEqual(result, expected)
                self.assertEqual("running attached" in errors, warned)

    def test_main_returns_the_detached_status_without_a_copy(self) -> None:
        arguments = ["run", "--repo", ".", "--commit", "abc", "--item", "L2467", "--", "true"]
        with (mock.patch.object(copies, "detach_run", return_value=0) as detached,
              mock.patch.object(copies, "run_copy") as run_copy):
            self.assertEqual(copies.main(arguments), 0)
        detached.assert_called_once_with(arguments)
        run_copy.assert_not_called()


class CopyRemoverTests(unittest.TestCase):
    @override
    def setUp(self) -> None:
        logs = self.enterContext(tempfile.TemporaryDirectory())
        self.enterContext(mock.patch.dict(os.environ, {"BUILDLOG_DIR": logs}))

    def remove_as(self, path: Path, owner: str) -> tuple[int, str, str]:
        with (mock.patch.object(copies, "caller_copy_owner", return_value=copies.CopyRemover(owner, frozenset())),
              redirect_stdout(io.StringIO()) as output, redirect_stderr(io.StringIO()) as errors):
            status = copies.main(["remove", "--copy", str(path)])
        return status, output.getvalue(), errors.getvalue()

    def finished_output(self) -> tuple[Path, Path]:
        root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        configuration = private_copy_config(root)
        build = root / "build"
        home = root / "home"
        home.mkdir()
        host = conf.host_key_name(configuration.machine)
        _ = write_config_fixture(configuration.settings,
                                 f"removal.mode=report\nremoval.path_templates.{host}={build}/<repo>/<unit>/<short>\n")
        _ = cast(object, self.enterContext(mock.patch.dict(os.environ, {
            **configuration.environment, "HOME": str(home), "BUILDLOG_DIR": str(root / "buildlog"),
            "WORKTREES_STATE_DIR": str(root / "worktree-state"),
        })))
        publish_queue_view(root / "buildlog")
        path = build / "proof/queue/topic"
        path.mkdir(parents=True)
        _ = (path / ".rustc_info.json").write_text("test output")
        worktree = copy_record.worktree_root() / "proof/queue/topic"
        worktree.parent.mkdir(parents=True)
        guard = removal_guard.read(build_top=build, names=removal_guard.KnownNames(
            frozenset({"proof"}), frozenset({"queue"})))
        _ = self.enterContext(mock.patch.object(removal_guard, "read", return_value=guard))
        _ = self.enterContext(mock.patch.object(tmp_sweep, "live_entry_use", return_value=""))
        _ = self.enterContext(mock.patch.object(tmp_sweep, "removal_process_paths",
                                                return_value=tmp_sweep.ProcessUsesKnown([])))
        _ = self.enterContext(mock.patch.object(finished_output, "form_folder_use", partial(
            finished_output.form_folder_use, check_hold=lambda _: False, read_linux_uses=lambda _: {},
            read_mac_use=lambda _: finished_output.NoBuildProcessUse(),
        )))
        return path, worktree

    def test_remove_copy_removes_finished_output_in_report_mode(self) -> None:
        path, _ = self.finished_output()
        status, printed, errors = self.remove_as(path, "queue")
        self.assertEqual((status, errors), (0, ""), printed + errors)
        self.assertIn(f"removed {path}: finished worktree output", printed)
        self.assertFalse(path.exists())
        records = "".join(file.read_text() for file in Path(os.environ["BUILDLOG_DIR"]).rglob("*.jsonl"))
        self.assertIn('"finished worktree"', records)
        self.assertIn(str(path), records)

    def test_remove_copy_keeps_output_with_a_live_worktree(self) -> None:
        path, worktree = self.finished_output()
        worktree.mkdir()
        status, _, errors = self.remove_as(path, "queue")
        self.assertNotEqual(status, 0)
        self.assertIn("the worktree still exists", errors)
        self.assertTrue((path / ".rustc_info.json").is_file())

    def test_a_task_clone_in_a_unit_folder_is_no_finished_output(self) -> None:
        path, worktree = self.finished_output()
        form = build_folders.WorktreeOutput("proof", "queue", "topic")
        self.assertTrue(build_folders.worktree_removed(form, worktree.parents[2]))
        for record in ({"task": "gate:proof", "test_hana_clone": True, "clone_path": str(path)}, "unreadable"):
            with self.subTest(record=record):
                _ = (path / copy_record.RECORD).write_text(json.dumps(record))
                self.assertFalse(build_folders.worktree_removed(form, worktree.parents[2]))
                status, _, errors = self.remove_as(path, "queue")
                self.assertNotEqual(status, 0, errors)
                self.assertTrue((path / ".rustc_info.json").is_file())
        _ = (path / copy_record.RECORD).write_text(json.dumps(
            {"task": "gate:proof", "test_hana_clone": True, "clone_path": str(path)}))
        self.assertEqual(finished_output.hand_removal_use(path), "a task clone uses this folder")

    def test_remove_copy_keeps_finished_output_with_a_held_lease(self) -> None:
        path, _ = self.finished_output()
        with path.with_suffix(".lock").open("w") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            status, _, errors = self.remove_as(path, "queue")
        self.assertNotEqual(status, 0)
        self.assertIn("the folder or a child holds a lease", errors)
        self.assertTrue((path / ".rustc_info.json").is_file())

    def test_remove_copy_keeps_finished_output_with_process_use(self) -> None:
        path, _ = self.finished_output()
        use = finished_output.TargetUse(123, "works in the output folder")
        original = finished_output.form_folder_use

        def used(folder: Path, guard: removal_guard.RemovalGuard) -> str:
            return original(folder, guard, {str(path): use}, read_mac_use=lambda _: use)

        with mock.patch.object(finished_output, "form_folder_use", used):
            status, _, errors = self.remove_as(path, "queue")
        self.assertNotEqual(status, 0)
        self.assertIn("pid 123 works in the output folder", errors)
        self.assertTrue((path / ".rustc_info.json").is_file())

    def test_remove_copy_keeps_output_when_the_worktree_returns_during_verification(self) -> None:
        path, worktree = self.finished_output()
        verify = removal_guard.ListedEntry.verify

        def verify_and_make(row: removal_guard.ListedEntry, checked: removal_guard.CheckedEntry) -> None:
            verify(row, checked)
            worktree.mkdir()
            with self.assertRaises(worktrees.WorktreeMoveLockHeld):
                with worktrees.move_lock():
                    self.fail("a worktree make acquired the removal lock")
            with self.assertRaises(build_folders.BuildFolderClaimHeld):
                with build_folders.build_folder_creation(path):
                    self.fail("a builder acquired the removal claim")

        with mock.patch.object(removal_guard.ListedEntry, "verify", verify_and_make):
            status, _, errors = self.remove_as(path, "queue")
        self.assertNotEqual(status, 0)
        self.assertIn("no longer a finished worktree output", errors)
        self.assertTrue((path / ".rustc_info.json").is_file())

    def test_remove_copy_keeps_output_while_worktree_make_holds_the_move_lock(self) -> None:
        path, _ = self.finished_output()
        with worktrees.move_lock():
            status, _, errors = self.remove_as(path, "queue")
        self.assertNotEqual(status, 0)
        self.assertIn("another worktree move or make is in progress", errors)
        self.assertTrue((path / ".rustc_info.json").is_file())

    def test_the_current_showrunner_of_the_unit_may_remove_its_copy(self) -> None:
        folder = Path(self.enterContext(tempfile.TemporaryDirectory()))
        environment: dict[str, str] = {}
        _ = self.enterContext(isolated_staff_file(folder / "staff.json", environment))
        _ = cast(object, self.enterContext(mock.patch.dict(os.environ, environment)))
        showrunner = fixture_member("showrunner", name="current")
        other = fixture_member("showrunner", name="other")
        moved = fixture_member("unit", name="moved", parent=showrunner.id)
        _ = fixture_member("unit", name="elsewhere", parent=other.id)
        removed = staff.RemovedWorktree(host_name(), folder / "workspaces/old")
        _ = fixture_member("unit", name="retired", parent=showrunner.id, worktree=removed)
        _ = fixture_member("unit", name="retired-elsewhere", parent=other.id, worktree=removed)
        # bob 2026-12-02 (List 969): a unit name that no active staff row holds can be removed by its showrunner.
        cases: tuple[tuple[dict[str, str], bool], ...] = (({"unit": "moved", "showrunner": "old"}, True),
                                                            ({"unit": "elsewhere", "showrunner": "current"}, True),
                                                            ({"unit": "elsewhere", "showrunner": "old"}, False),
                                                            ({"unit": "gone", "showrunner": "old"}, True),
                                                            ({"unit": "Retired"}, True),
                                                            ({"unit": "retired-elsewhere"}, False),
                                                            ({"unit": "", "showrunner": ""}, True),
                                                            ({}, True))
        for caller, rows in ((showrunner, cases),
                             (moved, tuple((fields, fields.get("unit") == "moved") for fields, _ in cases))):
            with mock.patch.dict(os.environ, {"CLAUDE_CODE_SESSION_ID": caller.current_session, "CODEX_THREAD_ID": ""}):
                remover = copies.caller_copy_owner()
            for fields, allowed in rows:
                with self.subTest(caller=caller.name, fields=fields):
                    self.assertEqual(remover.may_remove(fields), allowed)

    def test_unit_removes_a_copy_after_parent_rename_and_output_without_a_lease(self) -> None:
        output_folder, _ = self.finished_output()
        environment: dict[str, str] = {}
        _ = self.enterContext(isolated_staff_file(Path(os.environ["HOME"]) / "staff.json", environment))
        _ = cast(object, self.enterContext(mock.patch.dict(os.environ, environment)))
        parent = fixture_member("showrunner", name="previous")
        unit = fixture_member("unit", name="queue", parent=parent.id)
        copy = output_folder / "test-runs/run"
        copy.mkdir(parents=True)
        copy.with_suffix(".lock").touch()
        ended = subprocess.run(["sh", "-c", "echo $$"], capture_output=True, text=True, check=True, timeout=5)
        lease = build_folders.lease_path(copy)
        _ = lease.write_text(json.dumps({"pid": int(ended.stdout), "unit": unit.name, "showrunner": parent.name}))
        _ = staff.rename(parent.id, "current")
        self.assertFalse(build_folders.lease_path(output_folder).exists())

        with mock.patch.dict(os.environ, {"CLAUDE_CODE_SESSION_ID": unit.current_session, "CODEX_THREAD_ID": ""}):
            for path, reason in ((copy, "test run folder of an ended process"),
                                 (output_folder, "finished worktree output")):
                with (self.subTest(path=path), redirect_stdout(io.StringIO()) as printed,
                      redirect_stderr(io.StringIO()) as errors):
                    status = copies.main(["remove", "--copy", str(path)])
                    self.assertEqual((status, errors.getvalue()), (0, ""), printed.getvalue() + errors.getvalue())
                    self.assertIn(f"removed {path}: {reason}", printed.getvalue())
                    self.assertFalse(path.exists())
        self.assertFalse(lease.exists())

    def test_former_copy_unit_name_uses_the_current_owner(self) -> None:
        folder = Path(self.enterContext(tempfile.TemporaryDirectory()))
        environment: dict[str, str] = {}
        _ = self.enterContext(isolated_staff_file(folder / "staff.json", environment))
        _ = cast(object, self.enterContext(mock.patch.dict(os.environ, environment)))
        showrunner = fixture_member("showrunner", name="current")
        unrelated = fixture_member("showrunner", name="unrelated")
        unit = fixture_member("unit", name="aws-old", parent=showrunner.id)
        renamed = staff.rename(unit.id, "aws")
        for caller, allowed in ((renamed, True), (showrunner, True), (unrelated, False)):
            with (self.subTest(caller=caller.name),
                  mock.patch.dict(os.environ, {"CLAUDE_CODE_SESSION_ID": caller.current_session, "CODEX_THREAD_ID": ""})):
                remover = copies.caller_copy_owner()
                self.assertEqual(remover.may_remove({"unit": "aws-old", "showrunner": "previous"}), allowed)
                self.assertEqual(remover.may_remove({"unit": "unknown", "showrunner": "previous"}), caller.kind == "showrunner")

    def test_promotion_keeps_former_copy_names_reserved(self) -> None:
        folder = Path(self.enterContext(tempfile.TemporaryDirectory()))
        environment: dict[str, str] = {}
        _ = self.enterContext(isolated_staff_file(folder / "staff.json", environment))
        _ = cast(object, self.enterContext(mock.patch.dict(os.environ, environment)))
        parent = fixture_member("showrunner", name="parent")
        unrelated = fixture_member("showrunner", name="unrelated")
        unit = fixture_member("unit", name="aws-old", parent=parent.id)
        _ = staff.rename(unit.id, "aws")
        promoted = staff.promote_unit(unit.id, name="aws", parent=parent.id,
                                      doc=staff.LiveDoc("natedev", folder / "production.md"))
        for caller, allowed in ((unrelated, False), (promoted, True), (parent, True)):
            with (self.subTest(caller=caller.name),
                  mock.patch.dict(os.environ, {"CLAUDE_CODE_SESSION_ID": caller.current_session, "CODEX_THREAD_ID": ""})):
                remover = copies.caller_copy_owner()
                self.assertEqual(remover.may_remove({"unit": "aws-old"}), allowed)
        with mock.patch.dict(os.environ, {"CLAUDE_CODE_SESSION_ID": unrelated.current_session, "CODEX_THREAD_ID": ""}):
            self.assertFalse(copies.caller_copy_owner().may_remove({"unit": "parent"}))

    def test_former_copy_name_grants_nothing_when_another_unit_has_it(self) -> None:
        folder = Path(self.enterContext(tempfile.TemporaryDirectory()))
        staff_file = folder / "staff.json"
        environment: dict[str, str] = {}
        _ = self.enterContext(isolated_staff_file(staff_file, environment))
        _ = cast(object, self.enterContext(mock.patch.dict(os.environ, environment)))
        parent = fixture_member("showrunner", name="parent")
        other_parent = fixture_member("showrunner", name="other")
        unit = fixture_member("unit", name="aws", parent=parent.id)
        other = fixture_member("unit", name="aws-old", parent=other_parent.id)
        document = cast(dict[str, object], json.loads(staff_file.read_text()))
        fields = next(row for row in cast(list[dict[str, object]], document["rows"]) if row["id"] == unit.id)
        fields["former_names"] = ["AWS-OLD"]
        _ = staff_file.write_text(json.dumps(document))

        for caller, allowed in ((unit, False), (parent, False), (other, True), (other_parent, True)):
            with (self.subTest(caller=caller.name),
                  mock.patch.dict(os.environ, {"CLAUDE_CODE_SESSION_ID": caller.current_session, "CODEX_THREAD_ID": ""})):
                lease_unit = "aws-old" if allowed else "AWS-OLD"
                self.assertEqual(copies.caller_copy_owner().may_remove({"unit": lease_unit}), allowed)

    def test_only_an_unshared_former_unit_name_grants_copy_removal(self) -> None:
        root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        configuration = private_copy_config(root)
        _ = write_config_fixture(configuration.settings, "removal.mode=report\n")
        _ = cast(object, self.enterContext(mock.patch.dict(os.environ, configuration.environment)))
        _ = self.enterContext(isolated_staff_file(root / "staff.json", {}))
        first_parent = fixture_member("showrunner", name="first")
        second_parent = fixture_member("showrunner", name="second")
        first_unit = fixture_member("unit", name="catalog", parent=first_parent.id)
        _ = staff.rename(first_unit.id, "models")
        second_unit = fixture_member("unit", name="models", parent=second_parent.id)
        first_unit = staff.rename(first_unit.id, "frontend")
        second_unit = staff.rename(second_unit.id, "backend")

        build = build_folders.build_root() / "claude"
        ended = subprocess.run(["sh", "-c", "echo $$"], capture_output=True, text=True, check=True, timeout=5)
        shared, unique = (build / name / "topic/test-runs/run" for name in ("models", "catalog"))
        for name, path in (("models", shared), ("catalog", unique)):
            path.mkdir(parents=True)
            path.with_suffix(".lock").touch()
            fields = {"pid": int(ended.stdout), "unit": name, "showrunner": first_parent.name}
            _ = build_folders.lease_path(path).write_text(json.dumps(fields))

        for caller, path, allowed in ((first_unit, shared, False), (second_unit, shared, False),
                                      (first_unit, unique, True)):
            with (self.subTest(caller=caller.name, path=path),
                  mock.patch.dict(os.environ, {"CLAUDE_CODE_SESSION_ID": caller.current_session, "CODEX_THREAD_ID": ""}),
                  redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()) as errors):
                status = copies.main(["remove", "--copy", str(path)])
                self.assertEqual(status == 0, allowed, errors.getvalue())
                self.assertEqual(path.exists(), not allowed)
                if not allowed:
                    self.assertIn("the copy belongs to unit 'models', not to the caller", errors.getvalue())

    def test_remove_copy_accepts_only_an_owned_empty_test_run_parent_of_a_removed_copy(self) -> None:
        root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.enterContext(mock.patch.dict(os.environ, private_copy_config(root).environment))
        build = build_folders.build_root()
        unit = build / "test-runs/claude/queue"
        orphaned, live, occupied, link = (unit / str(number) for number in (1, 2, 3, 4))
        orphaned.mkdir(parents=True)
        live.mkdir()
        (build / "claude/queue/2").mkdir(parents=True)
        marker = occupied / "run"
        marker.mkdir(parents=True)
        outside = root / "outside"
        outside.mkdir()
        link.symlink_to(outside, target_is_directory=True)
        (unit.parent / "linked").symlink_to(unit, target_is_directory=True)

        status, _, error = self.remove_as(orphaned, "other")
        self.assertNotEqual(status, 0)
        self.assertIn("belongs to unit 'queue'", error)
        self.assertTrue(orphaned.is_dir())
        self.assertEqual(self.remove_as(orphaned, "queue"), (0, f"pruned {orphaned}\n", ""))
        self.assertFalse(orphaned.exists())
        self.assertTrue(unit.is_dir())
        self.assertEqual(self.remove_as(occupied, "queue"),
                         (0, f"kept {occupied}: the test-run copy parent is not empty\n", ""))
        self.assertTrue(marker.is_dir())
        status, _, error = self.remove_as(live, "queue")
        self.assertNotEqual(status, 0)
        self.assertIn("the numbered copy or its lock exists", error)
        self.assertTrue(live.is_dir())
        for path in (link, unit.parent / "linked" / occupied.name):
            with self.subTest(path=path):
                self.assertNotEqual(self.remove_as(path, "queue")[0], 0)
        self.assertTrue(link.is_symlink())
        self.assertTrue(outside.is_dir())
        self.assertTrue(marker.is_dir())
        sole = unit.with_name("sole") / "1"
        sole.mkdir(parents=True)
        self.assertEqual(self.remove_as(sole, "sole"), (0, f"pruned {sole}, {sole.parent}\n", ""))
        self.assertFalse(sole.exists())
        self.assertFalse(sole.parent.exists())
        self.assertTrue(sole.parent.parent.is_dir())

    def test_second_prune_keeps_a_replacement_unit_directory(self) -> None:
        root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.enterContext(mock.patch.dict(os.environ, private_copy_config(root).environment))
        topic = build_folders.build_root() / "test-runs/claude/queue/topic"
        topic.mkdir(parents=True)
        unit = topic.parent
        moved = unit.with_name("moved")
        replacement = root / "replacement"
        replacement.mkdir()
        identity = replacement.stat()
        prune = cast(Callable[..., None], getattr(build_folders, "_rmdir_with_current_parent"))

        def replace_unit(path: Path, *arguments: object, **options: object) -> None:
            if path == unit:
                _ = unit.rename(moved)
                _ = replacement.rename(unit)
            prune(path, *arguments, **options)

        with mock.patch.object(build_folders, "_rmdir_with_current_parent", replace_unit):
            self.assertEqual(self.remove_as(topic, "queue"), (0, f"pruned {topic}\n", ""))
        self.assertTrue(os.path.samestat(identity, unit.stat()))
        self.assertTrue(moved.is_dir())

    def test_remove_copy_prunes_only_empty_named_gate_parents(self) -> None:
        root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.enterContext(mock.patch.dict(os.environ, private_copy_config(root).environment))
        build = build_folders.build_root()
        empty = build / "test-runs/claude/queue/topic"
        empty.mkdir(parents=True)
        output = build / "claude/queue/topic"
        output.mkdir(parents=True)
        run = build / "test-runs/claude/live/topic/run"
        run.mkdir(parents=True)

        status, _, error = self.remove_as(empty, "other")
        self.assertNotEqual(status, 0)
        self.assertIn("belongs to unit 'queue'", error)
        self.assertTrue(empty.is_dir())
        status, message, error = self.remove_as(run.parent, "live")
        self.assertEqual((status, error), (0, ""))
        self.assertIn("parent is not empty", message)
        self.assertTrue(run.is_dir())

        kept = (0, f"kept {empty}: its worktree output exists\n", "")
        self.assertEqual(self.remove_as(empty, "queue"), kept)
        self.assertTrue(empty.is_dir())
        self.assertTrue(output.is_dir())
        output.rmdir()
        output.symlink_to(root / "absent", target_is_directory=True)
        self.assertEqual(self.remove_as(empty, "queue"), kept)
        self.assertTrue(empty.is_dir())
        self.assertTrue(output.is_symlink())
        output.unlink()

        with build_folders.build_folder_creation(output):
            self.assertEqual(self.remove_as(empty, "queue"), (0, f"kept {empty}: its worktree output claim is held\n", ""))
            self.assertTrue(empty.is_dir())

        self.assertEqual(self.remove_as(empty, "queue"), (0, f"pruned {empty}, {empty.parent}\n", ""))
        self.assertFalse(empty.parent.exists())
        self.assertTrue(empty.parent.parent.is_dir())

    def test_remove_copy_prunes_the_named_gate_parent_after_an_ended_run(self) -> None:
        root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.enterContext(mock.patch.dict(os.environ, private_copy_config(root).environment))
        build = build_folders.build_root()
        output = build / "claude/queue/topic"
        output.mkdir(parents=True)
        path = build / "test-runs/claude/queue/topic/run"
        lock = path.with_name(path.name + ".lock")
        lease = build_folders.lease_path(path)
        ended = subprocess.run(["sh", "-c", "echo $$"], capture_output=True, text=True, check=True, timeout=5)
        parent = path.parent
        delete = build_folders.CheckedRemovalTree.remove

        def check_row(tree: build_folders.CheckedRemovalTree, *, repair_access: bool = False) -> None:
            [log] = store.root().glob("*/*.jsonl")
            row = cast(dict[str, object], json.loads(log.read_text().splitlines()[-1]))
            self.assertEqual((row["folder"], row["outcome"]), (str(path), "intent"))
            delete(tree, repair_access=repair_access)

        _ = self.enterContext(mock.patch.object(build_folders.CheckedRemovalTree, "remove", check_row))
        removal = f"removed {path}: test run folder of an ended process"
        for output_exists, outcome in ((True, f"Kept {parent}: its worktree output exists"),
                                       (False, f"Pruned {parent}, {parent.parent}")):
            with self.subTest(output_exists=output_exists):
                path.mkdir(parents=True)
                lock.touch()
                _ = lease.write_text(json.dumps({"pid": int(ended.stdout)}))
                self.assertEqual(self.remove_as(path, "queue"), (0, f"{removal}. {outcome}\n", ""))
                for entry in (path, lock, lease):
                    self.assertFalse(entry.exists(), entry)
                if output_exists:
                    self.assertTrue(parent.is_dir())
                    output.rmdir()
        self.assertFalse(parent.parent.exists())
        self.assertTrue(parent.parent.parent.is_dir())

    def test_remove_copy_prunes_an_empty_build_unit_under_its_allocation_lock(self) -> None:
        root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.enterContext(mock.patch.dict(os.environ, private_copy_config(root).environment))
        unit = build_folders.build_root() / "claude/queue"
        unit.mkdir(parents=True)

        with build_folders.unit_allocation_lock(unit, exclusive=False):
            status, _, error = self.remove_as(unit, "queue")
            self.assertNotEqual(status, 0)
            self.assertIn("the unit allocation lock is held", error)
            self.assertTrue(unit.is_dir())

        entry = unit / "local"
        entry.touch()
        self.assertNotEqual(self.remove_as(unit, "queue")[0], 0)
        self.assertTrue(entry.is_file())
        entry.unlink()
        self.assertEqual(self.remove_as(unit, "queue"), (0, f"removed {unit}: empty build unit folder\n", ""))
        self.assertFalse(unit.exists())
        self.assertTrue(unit.parent.is_dir())

    @unittest.skipUnless(sys.platform == "linux", "Linux identifies binds by mount ID.")
    def test_remove_copy_keeps_a_parent_beneath_a_unit_bind(self) -> None:
        root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.enterContext(mock.patch.dict(os.environ, private_copy_config(root).environment))
        parent = build_folders.build_root() / "test-runs/claude/queue/topic"
        parent.mkdir(parents=True)
        unit = parent.parent.stat()
        mount_id = removal_guard.mount_id

        def unit_mount(descriptor: int) -> str:
            return "bound unit" if os.path.samestat(unit, os.fstat(descriptor)) else mount_id(descriptor)

        with mock.patch.object(removal_guard, "mount_id", side_effect=unit_mount):
            self.assertNotEqual(self.remove_as(parent, "queue")[0], 0)
        self.assertTrue(parent.is_dir())

    def test_remove_copy_records_a_failed_empty_parent_prune(self) -> None:
        root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.enterContext(mock.patch.dict(os.environ, private_copy_config(root).environment))
        unit = build_folders.build_root() / "claude/queue"
        unit.mkdir(parents=True)
        rmdir = os.rmdir

        def fail(path: str | bytes | os.PathLike[str] | os.PathLike[bytes], *,
                 dir_fd: int | None = None) -> None:
            if path == unit.name and dir_fd is not None:
                raise OSError("prune refused")
            rmdir(path, dir_fd=dir_fd)

        with mock.patch.object(os, "rmdir", side_effect=fail):
            self.assertNotEqual(self.remove_as(unit, "queue")[0], 0)
        [log] = store.root().glob("*/*.jsonl")
        rows = [cast(dict[str, object], json.loads(line)) for line in log.read_text().splitlines()]
        self.assertEqual([(row["folder"], row["bytes_freed"], row["outcome"]) for row in rows],
                         [(str(unit), 0, "intent"), (str(unit), 0, "failed")])
        self.assertTrue(unit.is_dir())

    def test_remove_copy_syncs_a_prune_row_before_rmdir(self) -> None:
        root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.enterContext(mock.patch.dict(os.environ, private_copy_config(root).environment))
        parent = build_folders.build_root() / "test-runs/claude/queue/topic"
        parent.mkdir(parents=True)
        rmdir = os.rmdir
        fsync = os.fsync
        synced: list[Path] = []

        def sync(descriptor: int) -> None:
            fsync(descriptor)
            for path in store.root().glob("*/*.jsonl"):
                if os.path.samestat(os.fstat(descriptor), path.stat()):
                    synced.append(path)

        def check_row(path: str | bytes | os.PathLike[str] | os.PathLike[bytes], *,
                      dir_fd: int | None = None) -> None:
            if path in (parent.name, parent.parent.name) and dir_fd is not None:
                assert isinstance(path, str)
                checked = parent if path == parent.name else parent.parent
                self.assertTrue(synced)
                row = cast(dict[str, object], json.loads(synced[-1].read_text().splitlines()[-1]))
                self.assertEqual((row["kind"], row["folder"], row["extent"], row["cause"]),
                                 ("sweep_trim", str(checked), "whole", "copy release"))
            rmdir(path, dir_fd=dir_fd)

        with (mock.patch.object(os, "fsync", side_effect=sync),
              mock.patch.object(os, "rmdir", side_effect=check_row)):
            self.assertEqual(self.remove_as(parent, "queue"), (0, f"pruned {parent}, {parent.parent}\n", ""))
        self.assertEqual(len(synced), 2)
        self.assertFalse(parent.parent.exists())

    def test_remove_copy_releases_an_ended_direct_test_run_and_its_leftover_pair(self) -> None:
        root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        environment = {**os.environ, **private_copy_config(root).environment}
        parent = root / "build/claude/queue/topic/test-runs"
        path = parent / "run"
        path.mkdir(parents=True)
        lock = path.with_name(path.name + ".lock")
        lease = build_folders.lease_path(path)
        lock.touch()
        _ = lease.write_text(json.dumps({"pid": os.getpid()}))
        marker = path / "output"
        _ = marker.write_text("test output")
        arguments = ["remove", "--copy", str(path)]
        with mock.patch.object(copies, "caller_copy_owner", return_value=copies.CopyRemover("queue", frozenset())):
            result = invoke_cli(copies, lambda: copies.main(arguments), arguments, environment, root)
            self.assertNotEqual(result.returncode, 0)
            self.assertIn("the lease does not prove that the test run process has ended", result.stderr)
            self.assertTrue(marker.is_file())
            self.assertTrue(lock.is_file())
            self.assertTrue(lease.is_file())

            ended = subprocess.run(["sh", "-c", "echo $$"], capture_output=True, text=True, check=True, timeout=5)
            _ = lease.write_text(json.dumps({"pid": int(ended.stdout)}))
            result = invoke_cli(copies, lambda: copies.main(arguments), arguments, environment, root)
            self.assertEqual((result.returncode, result.stdout, result.stderr),
                             (0, f"removed {path}: test run folder of an ended process\n", ""))
            for entry in (path, lock, lease):
                self.assertFalse(entry.exists(), entry)
            self.assertTrue(parent.is_dir())

            lock.touch()
            _ = lease.write_text(json.dumps({"pid": int(ended.stdout)}))
            result = invoke_cli(copies, lambda: copies.main(arguments), arguments, environment, root)
            self.assertEqual((result.returncode, result.stdout, result.stderr),
                             (0, f"removed {path}: lock and lease pair of a removed folder\n", ""))
            for entry in (lock, lease):
                self.assertFalse(entry.exists(), entry)
            self.assertTrue(parent.is_dir())


class GoneUnitLockTests(unittest.TestCase):
    root: Path = Path()
    unit: Path = Path()
    claim_tree: Path = Path()
    locks: tuple[Path, ...] = ()
    showrunner_id: staff.StaffId = staff.StaffId("")
    showrunner_session: str = ""

    @override
    def setUp(self) -> None:
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        configuration = private_copy_config(self.root)
        environment = {**configuration.environment, "BUILDLOG_DIR": str(self.root / "buildlog")}
        _ = self.enterContext(isolated_staff_file(self.root / "staff.json", environment))
        _ = cast(object, self.enterContext(mock.patch.dict(os.environ, environment)))
        showrunner = fixture_member("showrunner", name="owner")
        self.showrunner_id = showrunner.id
        self.showrunner_session = showrunner.current_session
        build = build_folders.build_root()
        self.unit = build / "proof/old"
        self.claim_tree = build / ".build-claim-locks/proof/old"
        self.locks = (self.claim_tree / "nested/copy.lock", self.claim_tree.with_suffix(".lock"),
                      build / ".unit-locks/proof/old.lock")
        for lock in self.locks:
            lock.parent.mkdir(parents=True, exist_ok=True)
            lock.touch()

    def record_unit(self, *, retired: bool = True) -> None:
        worktree = self.root / "workspaces/proof/old/main"
        machine = host_name()
        location = staff.RemovedWorktree(machine, worktree) if retired else staff.PresentWorktree(machine, worktree)
        _ = fixture_member("unit", name="old", parent=self.showrunner_id, worktree=location)

    def remove(self, session: str) -> tuple[int, str, str]:
        with (mock.patch.dict(os.environ, {"CLAUDE_CODE_SESSION_ID": session, "CODEX_THREAD_ID": ""}),
              redirect_stdout(io.StringIO()) as output, redirect_stderr(io.StringIO()) as errors):
            status = copies.main(["remove", "--copy", str(self.unit)])
        return status, output.getvalue(), errors.getvalue()

    def assert_locks_stay(self) -> None:
        for lock in self.locks:
            self.assertTrue(lock.is_file(), lock)

    def test_remove_copy_removes_the_gone_units_three_lock_forms(self) -> None:
        self.record_unit()
        status, printed, errors = self.remove(self.showrunner_session)
        self.assertEqual((status, errors), (0, ""), printed + errors)
        self.assertIn(f"removed {self.unit}: locks of a gone unit", printed)
        self.assertFalse(self.claim_tree.exists())
        self.assertTrue(self.claim_tree.parent.is_dir())
        for lock in self.locks:
            self.assertFalse(lock.exists(), lock)

    def test_remove_copy_keeps_locks_of_an_active_unit(self) -> None:
        self.record_unit(retired=False)
        status, _, errors = self.remove(self.showrunner_session)
        self.assertNotEqual(status, 0)
        self.assertIn("an active staff row names old", errors)
        self.assert_locks_stay()

    def test_remove_copy_keeps_locks_when_only_the_local_record_shows_removal(self) -> None:
        self.record_unit(retired=False)
        authority = staff.snapshot()
        (unit,) = authority.find(kind="unit")
        active = unit.worktree
        assert isinstance(active, staff.PresentWorktree)
        _ = staff.set_worktree(unit.id, staff.RemovedWorktree(active.machine, active.path), expected=active)

        with mock.patch.object(staff, "authority_snapshot", return_value=authority):
            status, _, errors = self.remove(self.showrunner_session)

        self.assertNotEqual(status, 0)
        self.assertIn("an active staff row names old", errors)
        self.assert_locks_stay()

    def test_remove_copy_keeps_locks_while_the_unit_folder_exists(self) -> None:
        self.record_unit()
        self.unit.mkdir(parents=True)
        status, printed, errors = self.remove(self.showrunner_session)
        self.assertEqual((status, errors), (0, ""), printed + errors)
        self.assertIn("empty build unit folder", printed)
        self.assert_locks_stay()
        self.assertEqual(self.remove(self.showrunner_session)[0], 0)
        self.assertFalse(self.claim_tree.exists())

    def test_remove_copy_keeps_all_locks_if_any_unit_lock_is_held(self) -> None:
        self.record_unit()
        for path in self.locks:
            with self.subTest(path=path), path.open("rb") as lock:
                fcntl.flock(lock, fcntl.LOCK_SH | fcntl.LOCK_NB)
                status, _, errors = self.remove(self.showrunner_session)
                self.assertNotEqual(status, 0)
                self.assertIn("lock is held", errors)
                self.assert_locks_stay()

    def test_remove_copy_refuses_a_link_in_the_gone_unit_lock_tree(self) -> None:
        self.record_unit()
        outside = self.root / "outside.lock"
        _ = outside.write_text("keep this")
        link = self.claim_tree / "linked.lock"
        link.symlink_to(outside)
        status, _, errors = self.remove(self.showrunner_session)
        self.assertNotEqual(status, 0)
        self.assertIn("expected a regular lock file or directory", errors)
        self.assertEqual(outside.read_text(), "keep this")
        self.assertTrue(link.is_symlink())
        self.assert_locks_stay()

    @unittest.skipUnless(sys.platform == "linux", "requires Linux mount IDs")
    def test_remove_copy_keeps_gone_unit_locks_under_a_bound_repository(self) -> None:
        self.record_unit()
        bound = self.claim_tree.parent
        identity = bound.stat()
        read_mount = removal_guard.mount_id

        def mount_id(descriptor: int) -> str:
            return "bound repository" if os.path.samestat(identity, os.fstat(descriptor)) else read_mount(descriptor)

        with (mock.patch.object(folder_publication, "linux_mount_points", return_value={Path("/"), bound}),
              mock.patch.object(removal_guard, "mount_id", side_effect=mount_id)):
            status, _, errors = self.remove(self.showrunner_session)
        self.assertNotEqual(status, 0)
        self.assertIn("crosses a mount", errors)
        self.assert_locks_stay()

    def test_remove_copy_keeps_all_locks_when_a_new_entry_appears(self) -> None:
        self.record_unit()
        require_authority = copies.require_gone_unit_showrunner
        added = self.claim_tree / "new.lock"
        checks = 0

        def add_during_recheck(parent: build_folders.BuildUnitParent) -> str:
            nonlocal checks
            checks += 1
            if checks == 2:
                added.touch()
            return require_authority(parent)

        with mock.patch.object(copies, "require_gone_unit_showrunner", add_during_recheck):
            status, _, errors = self.remove(self.showrunner_session)
        self.assertNotEqual(status, 0)
        self.assertIn("the unit lock tree changed", errors)
        self.assertTrue(added.is_file())
        self.assert_locks_stay()

    def test_remove_copy_blocks_a_new_child_claim_during_lock_cleanup(self) -> None:
        self.record_unit()
        require_authority = copies.require_gone_unit_showrunner
        root = build_folders.build_root()
        checks = 0

        def try_claim_during_recheck(parent: build_folders.BuildUnitParent) -> str:
            nonlocal checks
            checks += 1
            if checks == 2:
                with self.assertRaises(build_folders.BuildFolderClaimHeld):
                    with build_folders.build_folder_claim_lock(self.unit / "new", root, exclusive=True):
                        self.fail("the child claim acquired a lock during cleanup")
            return require_authority(parent)

        with mock.patch.object(copies, "require_gone_unit_showrunner", try_claim_during_recheck):
            status, printed, errors = self.remove(self.showrunner_session)
        self.assertEqual((status, errors), (0, ""), printed + errors)
        self.assertEqual(checks, 2)
        self.assertFalse(self.claim_tree.exists())

    def test_remove_copy_refuses_a_caller_other_than_the_units_showrunner(self) -> None:
        self.record_unit()
        other = fixture_member("showrunner", name="other")
        status, _, errors = self.remove(other.current_session)
        self.assertNotEqual(status, 0)
        self.assertIn("the caller is not the showrunner of old", errors)
        self.assert_locks_stay()

    def test_remove_copy_accepts_any_showrunner_when_no_unit_row_exists(self) -> None:
        other = fixture_member("showrunner", name="other")
        status, printed, errors = self.remove(other.current_session)
        self.assertEqual((status, errors), (0, ""), printed + errors)
        self.assertFalse(self.claim_tree.exists())
        for lock in self.locks:
            self.assertFalse(lock.exists(), lock)

    def test_remove_copy_refuses_a_unit_caller_with_or_without_a_retired_row(self) -> None:
        caller = fixture_member("unit", name="caller", parent=self.showrunner_id)
        for retired in (False, True):
            with self.subTest(retired=retired):
                if retired:
                    self.record_unit()
                status, _, errors = self.remove(caller.current_session)
                self.assertNotEqual(status, 0)
                self.assertIn("showrunner", errors)
                self.assert_locks_stay()
        self.assertFalse((self.root / "buildlog").exists())

    def test_remove_copy_records_the_callers_staff_name_for_each_lock(self) -> None:
        self.record_unit()
        status, printed, errors = self.remove(self.showrunner_session)
        self.assertEqual((status, errors), (0, ""), printed + errors)
        records = [
            cast(dict[str, object], json.loads(line))
            for file in (self.root / "buildlog" / host_name()).glob("*.jsonl")
            for line in file.read_text().splitlines()
        ]
        self.assertEqual(
            [(row["kind"], row["path"], row["caller"]) for row in records],
            [("unit_lock_removal", str(lock), "owner") for lock in self.locks],
        )

    def test_remove_copy_stops_when_it_cannot_sync_the_record(self) -> None:
        self.record_unit()
        with mock.patch.object(store, "append_line", side_effect=OSError("fixture sync failure")):
            status, _, errors = self.remove(self.showrunner_session)
        self.assertNotEqual(status, 0)
        self.assert_locks_stay()
        self.assertIn("could not sync the build log record", errors)

    def test_remove_copy_keeps_a_replaced_lock_and_all_later_locks(self) -> None:
        self.record_unit()
        earlier, target, allocation = self.locks
        replacement = self.root / "replacement.lock"
        _ = replacement.write_text("replacement")
        append_line = store.append_line
        records: list[object] = []

        def replace_after_sync(path: Path, row: object) -> None:
            append_line(path, row)
            records.append(row)
            if len(records) == 2:
                _ = replacement.replace(target)

        with mock.patch.object(store, "append_line", replace_after_sync):
            status, _, errors = self.remove(self.showrunner_session)
        self.assertNotEqual(status, 0)
        self.assertIn(f"kept {self.unit}: ", errors)
        self.assertIn(str(target), errors)
        self.assertEqual(len(records), 2)
        self.assertFalse(earlier.exists())
        self.assertEqual(target.read_text(), "replacement")
        self.assertTrue(allocation.is_file())

    def test_remove_copy_holds_missing_outer_locks_without_recording_them(self) -> None:
        self.record_unit()
        child, claim, allocation = self.locks
        claim.unlink()
        allocation.unlink()
        require_authority = copies.require_gone_unit_showrunner
        checks = 0

        def try_outer_locks(parent: build_folders.BuildUnitParent) -> str:
            nonlocal checks
            checks += 1
            if checks == 2:
                for path in (claim, allocation):
                    with self.subTest(path=path), path.open("a+b") as contender:
                        with self.assertRaises(BlockingIOError):
                            fcntl.flock(contender, fcntl.LOCK_SH | fcntl.LOCK_NB)
            return require_authority(parent)

        with mock.patch.object(copies, "require_gone_unit_showrunner", try_outer_locks):
            status, printed, errors = self.remove(self.showrunner_session)
        self.assertEqual((status, errors), (0, ""), printed + errors)
        self.assertEqual(checks, 2)
        for path in self.locks:
            self.assertFalse(path.exists(), path)
        records = [row for file in (self.root / "buildlog").rglob("*.jsonl") for row in store.locked_rows(file)]
        self.assertEqual([row["path"] for row in records], [str(child)])

    def test_remove_copy_repeat_with_no_locks_writes_no_record(self) -> None:
        self.record_unit()
        self.assertEqual(self.remove(self.showrunner_session)[0], 0)
        claim_parent = self.locks[1].parent
        allocation_parent = self.locks[2].parent
        claim_parent.rmdir()
        allocation_parent.rmdir()
        records = {file: file.read_bytes() for file in (self.root / "buildlog").rglob("*.jsonl")}

        self.assertEqual(self.remove(self.showrunner_session), (0, "", ""))
        for lock in self.locks:
            self.assertFalse(lock.exists(), lock)
        self.assertEqual({file: file.read_bytes() for file in (self.root / "buildlog").rglob("*.jsonl")}, records)


class RunCopyTests(unittest.TestCase):
    def test_only_a_prepared_gate_can_take_aws_placement(self) -> None:
        installed = str(Path(copies.__file__).resolve().parents[1] / "production/gate.py")
        tree = Path(self.enterContext(tempfile.TemporaryDirectory()))
        aws_and_local = ("claude-aws", "natedev")
        for script, requested, expected in (
            ("scripts/production/gate.py", aws_and_local, aws_and_local),
            ("{tree}/scripts/production/gate.py", aws_and_local, aws_and_local),
            (installed, aws_and_local, aws_and_local),
            ("gate.py", aws_and_local, ("natedev",)),
            ("gate.py", ("claude-aws",), ()),
        ):
            command = ["python3", script, "--checkout", "{tree}", "--tests-only"]
            launched = mock.Mock(return_value=subprocess.CompletedProcess(command, 17))
            admitted = mock.Mock(spec=first_step.FirstStepAdmission, run_gate=launched)
            with (self.subTest(script=script, requested=requested), redirect_stderr(io.StringIO()) as errors,
                  mock.patch.object(copies, "caller_owner", return_value="fixture"),
                  mock.patch.object(first_step, "gate_targets", return_value=placement.GateTargets(requested, ())),
                  # No caller names the gate's machines, so AWS-first holds here; the test checks only the restriction.
                  mock.patch.object(gate_target_rules, "aws_first_holds", return_value=False),
                  mock.patch.object(copies, "_command_copy", return_value=nullcontext(
                      copies.AdmittedCommandCopy(tree, admitted))) as prepare):
                status = copies.main(["run", "--repo", str(tree), "--commit", "HEAD", "--item", "L2467", "--", *command])
            if expected:
                self.assertEqual(status, 17, errors.getvalue())
                prepare.assert_called_once()
                targets = cast(placement.GateTargets, prepare.call_args.kwargs["gate_targets"])
                self.assertEqual(targets.names, expected)
                # Only a gate outside the copy has no prepared handoff; its request says so (L2760 C2).
                self.assertEqual(prepare.call_args.kwargs["no_handoff"], script == "gate.py")
            else:
                self.assertIn("A gate outside the copy requires natedev or mac-linux", errors.getvalue())
                self.assertNotEqual(status, 0)
                prepare.assert_not_called()

    def test_merge_test_flag_refuses_commands_that_do_not_run_tests(self) -> None:
        tree = Path(self.enterContext(tempfile.TemporaryDirectory()))
        script = ["python3", "scripts/production/gate.py"]
        for action in ("run", "gate-step"):
            for command in (["cargo", "test"], [*script, "--promote-only", "--merge-branch", "fixture"],
                            [*script, "nightly-check"], [*script, "--types-only", "--merge-branch", "fixture"],
                            [*script, "--tests-only", "--help"]):
                with (self.subTest(action=action, command=command), nightly_cgroup(), redirect_stderr(io.StringIO()) as errors,
                      mock.patch.object(copies, "detach_run", return_value=None),
                      mock.patch.object(copies, "caller_owner", side_effect=copies.CopyError("reached copy")),
                      mock.patch.object(first_step, "gate_targets", side_effect=copies.CopyError("reached placement"))):
                    source = ["--commit", "HEAD"] if action == "run" else []
                    status = copies.main([action, "--repo", str(tree), *source, "--merge-test", "--", *command])
                    self.assertEqual(status, copies.COPY_ERROR_STATUS)
                    # gate-step refuses a command that is not a gate before it reads the mark.
                    self.assertRegex(errors.getvalue(), "(--merge-test requires a test gate|gate-step requires a gate command)")

    def test_remote_copy_commands_keep_the_plain_path_in_argv(self) -> None:
        for path, path_word in (
            ("state/mac's mirrors/cargo-liner", """'state'/'mac'"'"'s mirrors'/'cargo-liner'"""),
            ("/private/mac's mirrors/cargo-liner", """'/private/mac'"'"'s mirrors/cargo-liner'"""),
            (".local/state/build-target/mirror/team/cargo-liner",
             "'.local'/'state'/'build-target'/'mirror'/'team'/'cargo-liner'"),
            (".local/state/build-target/mirror/cargo-liner-key/linux-s1",
             "'.local'/'state'/'build-target'/'mirror'/'cargo-liner-key'/'linux-s1'"),
        ):
            mirror = remote_copy_records.RemoteMirror("owner", copies.SelectedRepository("cargo-liner"), "fixture", path, "session")
            for action in ("mirror-use", "mirror-receive", "mirror-remove"):
                with self.subTest(action=action, path=path):
                    command = copies.remote_copies_command(action, mirror)
                    self.assertIn(f"--path {path_word} --owner ", command)
                    self.assertEqual(shlex.split(command)[2:], [
                        action, "--path", path, "--owner", "owner", "--repository", "cargo-liner",
                        "--session", "session",
                    ])

    def test_gate_cleanup_error_keeps_the_gate_status(self) -> None:
        command = ["python3", "scripts/production/gate.py", "--tests-only"]
        tree = Path(self.enterContext(tempfile.TemporaryDirectory()))
        for status in (MAC_LINUX_PRELAUNCH_REFUSED_STATUS, GATE_RESULT_UNKNOWN_STATUS):
            with self.subTest(status=status), redirect_stderr(io.StringIO()) as errors:
                run_gate = mock.Mock(return_value=subprocess.CompletedProcess(command, status))
                admitted = mock.Mock(spec=first_step.FirstStepAdmission, run_gate=run_gate)

                @contextmanager
                def command_copy() -> Generator[copies.AdmittedCommandCopy]:
                    yield copies.AdmittedCommandCopy(tree, admitted)
                    raise copies.CopyError("cannot release gate placement")

                with (mock.patch.object(copies, "caller_owner", return_value="fixture"),
                      mock.patch.object(first_step, "gate_targets", return_value=placement.GateTargets(("mac-linux",), ())),
                      mock.patch.object(copies, "_command_copy", return_value=command_copy())):
                    result = copies.main(["run", "--repo", str(tree), "--commit", "HEAD", "--item", "L2467",
                                          "--", *command])
                self.assertEqual(result, status)
                run_gate.assert_called_once()
                self.assertEqual(errors.getvalue(), "Gate cleanup failed. cannot release gate placement\n")


    def test_copy_run_passes_the_aws_handoff_to_both_gate_entry_paths(self) -> None:
        installed = str(Path(copies.__file__).resolve().parents[1] / "production/gate.py")
        tree = Path(self.enterContext(tempfile.TemporaryDirectory()))
        for script, requested in (
            ("scripts/production/gate.py", ("claude-aws", "mac-linux", "natedev")),
            ("{tree}/scripts/production/gate.py", ("claude-aws", "natedev")),
            (installed, ("claude-aws", "mac-linux", "natedev")),
            (installed, ("claude-aws",)),
        ):
            command = ["python3", script, "--checkout", "{tree}", "--tests-only"]
            with self.subTest(script=script, requested=requested):
                def run_assigned_gate(launch: Callable[[], subprocess.CompletedProcess[str]]
                                      ) -> subprocess.CompletedProcess[str]:
                    return launch()

                run_gate = mock.Mock(side_effect=run_assigned_gate)
                admitted = mock.Mock(spec=first_step.FirstStepAdmission, run_gate=run_gate)
                targets: list[tuple[str, ...]] = []

                @contextmanager
                def command_copy(*_: object, gate_targets: placement.GateTargets, **_options: object
                                 ) -> Generator[copies.AdmittedCommandCopy]:
                    targets.append(gate_targets.names)
                    yield copies.AdmittedCommandCopy(tree, admitted)

                with (mock.patch.object(copies, "caller_owner", return_value="fixture"),
                      mock.patch.object(first_step, "gate_targets", return_value=placement.GateTargets(requested, ())),
                      mock.patch.object(copies, "run_prepared_gate",
                                        return_value=subprocess.CompletedProcess(command, 0)) as handoff,
                      mock.patch.object(copies, "launch_command", side_effect=AssertionError("Missing gate handoff")),
                      mock.patch.object(copies, "_command_copy", side_effect=command_copy)):
                    result = copies.main(["run", "--repo", str(tree), "--commit", "HEAD", "--item", "L2467",
                                          "--", *command])
                self.assertEqual(targets, [requested])
                run_gate.assert_called_once()
                handoff.assert_called_once()
                self.assertEqual(result, 0)

    def test_replace_gives_each_run_number_to_the_first_step_and_refuses_another_form(self) -> None:
        tree = Path(self.enterContext(tempfile.TemporaryDirectory()))
        command = ["python3", "scripts/production/gate.py", "--affected"]
        replaced: list[tuple[RunNumber, ...]] = []
        run_gate = mock.Mock(return_value=subprocess.CompletedProcess(command, MAC_LINUX_PRELAUNCH_REFUSED_STATUS))
        admitted = mock.Mock(spec=first_step.FirstStepAdmission, run_gate=run_gate)

        @contextmanager
        def command_copy(*_: object, replaces: tuple[RunNumber, ...], **_options: object
                         ) -> Generator[copies.AdmittedCommandCopy]:
            replaced.append(replaces)
            yield copies.AdmittedCommandCopy(tree, admitted)

        cases = ((("--replace", "20261225T082204-11-96dd", "--replace", "20261225T082204-33-96dd"), command, ""),
                 (("--replace", "11:22"), command, "--replace 11:22 is not a run number. Use the number in the start message"))
        for options, run_command, refusal in cases:
            with self.subTest(options=options, command=run_command[0]), redirect_stderr(io.StringIO()) as errors, \
                 mock.patch.object(copies, "caller_owner", return_value="fixture"), \
                 mock.patch.object(first_step, "gate_targets", return_value=placement.GateTargets(("mac-linux",), ())), \
                 mock.patch.object(copies, "_command_copy", side_effect=command_copy):
                result = copies.main(["run", "--repo", str(tree), "--commit", "HEAD", "--item", "L2467",
                                      *options, "--", *run_command])
            if refusal:
                self.assertNotEqual(result, 0)
                self.assertIn(refusal, errors.getvalue())
            else:
                self.assertEqual(result, MAC_LINUX_PRELAUNCH_REFUSED_STATUS)
        self.assertEqual(replaced, [(RunNumber("20261225T082204-11-96dd"), RunNumber("20261225T082204-33-96dd"))])

    def test_replace_passes_both_numbers_to_verify(self) -> None:
        tree = Path(self.enterContext(tempfile.TemporaryDirectory()))
        options = ["--replace", "20261225T082204-11-96dd", "--replace", "20261225T082204-33-96dd"]
        command = ["verify.sh", "check"]
        with (redirect_stderr(io.StringIO()) as errors,
              mock.patch.object(copies, "caller_owner", return_value="fixture"),
              mock.patch.object(copies, "requested_source", return_value=nullcontext(tree)),
              mock.patch.object(copies, "copy_source", return_value=tree),
              mock.patch.object(build_folders, "build_folder_lock_fd", return_value=4),
              mock.patch.object(copies, "launch_command", return_value=subprocess.CompletedProcess(command, 0)) as launch,
              mock.patch.object(copies, "finish_copy_result", return_value=0)):
            self.assertEqual(copies.main(["run", "--repo", str(tree), "--commit", "HEAD", "--item", "L2467",
                                          *options, "--", *command]), 0, errors.getvalue())
        self.assertEqual(launch.call_args.args[0], command + options)


@final
class TypeCheckVerbTests(unittest.TestCase):
    source: Path = Path()
    commit: str = ""

    @override
    def setUp(self) -> None:
        from scripts.lib.git_test_support import commit_repository, fixture_git_environment

        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        environment = fixture_git_environment(root)
        _ = cast(object, self.enterContext(mock.patch.dict(os.environ, environment, clear=True)))
        origin, self.source = root / "origin", root / "source"
        _ = subprocess.run(["git", "init", "-q", "-b", "main", str(origin)], check=True,
                           capture_output=True, timeout=TEST_HANG_GUARD_SECS)
        _ = (origin / "README").write_text("fixture\n")
        _ = commit_repository(origin, "Base", env=environment)
        _ = subprocess.run(["git", "clone", "-q", str(origin), str(self.source)], check=True,
                           capture_output=True, timeout=TEST_HANG_GUARD_SECS)
        _ = (origin / "README").write_text("fixture change\n")
        self.commit = commit_repository(origin, "Change after the clone", env=environment)
        _ = cast(object, self.enterContext(mock.patch.object(nightly_run, "tell_not_run")))

    def notice(self) -> mock.MagicMock:
        return cast(mock.MagicMock, nightly_run.tell_not_run)

    def type_check(self, *extra: str) -> int:
        with nightly_cgroup(), redirect_stderr(io.StringIO()):
            return copies.main(["basedpyright", "--repo", str(self.source), "--production", "sdlc", *extra])

    def assert_type_check_refused(self, arguments: list[str]) -> None:
        from scripts.lib import process_stop

        with (redirect_stderr(io.StringIO()) as errors,
              mock.patch.object(process_stop, "cgroup_path", return_value=Path("/fixture/worker.service")) as path,
              mock.patch.object(copies, "detach_run") as detach, mock.patch.object(nightly_run, "git") as git,
              mock.patch.object(copies, "run_copy") as run):
            self.assertEqual(copies.main(arguments), 2)
            self.assertEqual(errors.getvalue(), "copies: a full type check runs only in the nightly check "
                             + "(claude-nightly.service). Run basedpyright on your changed files.\n")
            path.assert_called_once_with(os.getpid())
            detach.assert_not_called()
            git.assert_not_called()
            run.assert_not_called()

    def test_basedpyright_refuses_before_fetch_or_placement(self) -> None:
        self.assert_type_check_refused(["basedpyright", "--repo", str(self.source), "--production", "fixture"])

    def test_run_refuses_the_type_gate_before_detach_or_placement(self) -> None:
        self.assert_type_check_refused(["run", "--repo", str(self.source), "--commit", "HEAD", "--", "./scripts/lib/py",
                                        "scripts/production/gate.py", "--types-only", "--nightly-report",
                                        "--merge-branch", "main"])

    def test_nightly_run_accepts_the_type_gate(self) -> None:
        with (nightly_cgroup(), mock.patch.object(copies, "detach_run", return_value=None),
              mock.patch.object(copies, "run_copy", return_value=0) as run):
            self.assertEqual(copies.main(["run", "--repo", str(self.source), "--commit", "HEAD", "--",
                                          "./scripts/lib/py", "scripts/production/gate.py", "--types-only"]), 0)
            run.assert_called_once()

    def test_scheduled_type_check_fetches_the_branch_and_enables_nightly_reporting(self) -> None:
        git = nightly_run.git
        _ = git(self.source.parent / "origin", "tag", "fixture-tag")
        _ = git(self.source, "config", "fetch.prune", "true")
        _ = git(self.source, "update-ref", "refs/remotes/origin/stale", "HEAD")
        refs = git(self.source, "show-ref")
        fetch_head = self.source / ".git/FETCH_HEAD"
        _ = fetch_head.write_text("fixture fetch head\n", encoding="utf-8")
        with (mock.patch.object(copies, "run_copy", return_value=0) as run,
              mock.patch.object(nightly_run, "git", wraps=git) as calls):
            self.assertEqual(self.type_check(), 0)
        source_repo = self.source.resolve()
        self.assertEqual(calls.call_args_list, [
            mock.call(source_repo, "check-ref-format", "refs/heads/main"),
            mock.call(source_repo, "ls-remote", "origin", "refs/heads/main", strip_output=False),
            mock.call(source_repo, "fetch", "--no-write-fetch-head", "--no-tags", "--no-prune", "--refmap=",
                      "--no-recurse-submodules", "origin", self.commit),
        ])
        self.assertEqual(git(self.source, "cat-file", "-t", self.commit), "commit")
        self.assertEqual(git(self.source, "show-ref"), refs)
        self.assertEqual(fetch_head.read_text(encoding="utf-8"), "fixture fetch head\n")
        args, command, source, merge = cast(
            tuple[copies.CopyArguments, list[str], copies.CommittedSource, copies.NoMerge], run.call_args.args)
        self.assertEqual(command, ["./scripts/lib/py", "scripts/production/gate.py", "--types-only", "--nightly-report",
                                   "--merge-branch", "main", "--production", "sdlc", "--repo", "{tree}"])
        self.assertEqual(source, copies.CommittedSource(self.commit))
        self.assertIs(merge, copies.NO_MERGE)
        self.assertEqual(args.owner, copies.fallback_owner("nightly"))
        self.notice().assert_not_called()

    def test_a_moved_tracking_ref_does_not_change_the_type_check_commit(self) -> None:
        tracking_tip = "a" * 40
        moved_tip = "b" * 40

        def git(_repo: Path, command: str, *_words: str, strip_output: bool = True) -> str:
            nonlocal tracking_tip
            match command:
                case "check-ref-format":
                    return ""
                case "ls-remote":
                    reply = f"{self.commit}\trefs/heads/main\n"
                    return reply.strip() if strip_output else reply
                case "fetch":
                    tracking_tip = moved_tip
                    return ""
                case "rev-parse":
                    return tracking_tip
                case _:
                    raise AssertionError(command)

        with (mock.patch.object(nightly_run, "git", side_effect=git),
              mock.patch.object(copies, "run_copy", return_value=0) as run):
            self.assertEqual(self.type_check(), 0)
        run.assert_called_once()
        self.assertEqual(run.call_args.args[2], copies.CommittedSource(self.commit))
        self.assertEqual(tracking_tip, moved_tip)

    def test_invalid_remote_branch_answers_tell_the_owner_without_fetching(self) -> None:
        row = f"{self.commit}\trefs/heads/main\n"
        for reply in ("", "abcd\trefs/heads/main\n", row + row, row + "\n", row.replace("main", "other")):
            self.notice().reset_mock()
            with (self.subTest(reply=reply),
                  mock.patch.object(nightly_run, "git", side_effect=["", reply]) as git,
                  mock.patch.object(copies, "run_copy") as run):
                self.assertEqual(self.type_check(), 2)
            self.notice().assert_called_once_with(
                "main", "sdlc", "nightly git ls-remote: expected one full commit ID for origin refs/heads/main")
            run.assert_not_called()
            self.assertEqual(git.call_count, 2)

    def test_the_queue_steps_name_the_nightly_owner(self) -> None:
        # A timer job sets no owner variable; the queue refuses a step that does not say who started it.
        named: list[records.QueueCaller | records.OwnerNotGiven] = []

        def run_copy(*_: object) -> int:
            named.append(records.request_owner(str(self.source)))
            return 0

        with (mock.patch.object(copies, "run_copy", side_effect=run_copy),
              mock.patch.dict(os.environ, dict.fromkeys(records.OWNER_VARIABLES, "")),
              mock.patch.object(records, "family_owner",
                                return_value=records.OwnerNotGiven("systemd · claude-nightly.service"))):
            self.assertEqual(self.type_check(), 0)
            self.assertEqual(os.environ["CLAUDE_SESSION_NAME"], "")
        self.assertEqual(named, [records.QueueCaller("", copies.fallback_owner("nightly"), "")])

    def test_a_red_result_sends_no_second_notice(self) -> None:
        with mock.patch.object(copies, "run_copy", return_value=1):
            self.assertEqual(self.type_check(), 1)
        self.notice().assert_not_called()

    def test_a_run_with_no_result_tells_the_owner(self) -> None:
        for name, effect, status, reason in (
                ("absent branch", None, 2, "nightly git ls-remote: expected one full commit ID for origin refs/heads/absent"),
                ("refusal", first_step.FirstStepRefused("the queue refused the run"), 2, "the queue refused the run"),
                ("placement exit", GATE_RESULT_UNKNOWN_STATUS, GATE_RESULT_UNKNOWN_STATUS,
                 f"The type check ended with exit {GATE_RESULT_UNKNOWN_STATUS}")):
            self.notice().reset_mock()
            branch = "absent" if name == "absent branch" else "main"
            with (self.subTest(name=name),
                  mock.patch.object(copies, "run_copy", side_effect=effect if isinstance(effect, Exception) else None,
                                    return_value=effect) as run):
                self.assertEqual(self.type_check("--branch", branch), status)
                self.assertEqual(run.call_count, int(name != "absent branch"))
                branch_word, production, told = cast(tuple[str, str, str], self.notice().call_args.args)
                self.assertEqual((branch_word, production), (branch, "sdlc"))
                self.assertTrue(told.startswith(reason), told)


class RemoteMirrorLeaseTests(unittest.TestCase):
    def test_mirror_removal_check_validates_the_publication_root(self) -> None:
        root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        mirror = root / "scratch" / "repo"
        mirror.mkdir(parents=True)
        copies.mark_mirror(mirror, "alpha", "repo", "mirror-session")
        args = copies.CopyArguments(owner="alpha", repository="repo", check=True)
        with (mock.patch.dict(os.environ, {**private_copy_config(root).environment, "TMPDIR": str(root)}),
              mock.patch.object(floor_claims, "read_claims", return_value=floor_claims.ClaimSnapshot(frozenset())),
              mock.patch.object(copies, "scan_mirror_processes",
                                return_value=copies.MirrorProcessScan(tmp_sweep.ProcessUsesKnown([]), frozenset()))):
            names = copies.mirror_publication_names(mirror, mirror)
            self.assertEqual(len(names), 1)
            unbound = sorted(root.rglob("*"))
            self.assertEqual(copies.remove_leased_mirror(mirror, args), 0)
            self.assertEqual(sorted(root.rglob("*")), unbound)
            with build_folders.hold_publication_names(names):
                pass
            (record,) = root.rglob("roots.json")
            before = sorted(root.rglob("*"))
            # A release removes an unheld lock file (List 2645), so the holder creates it as publication_lock does.
            with self.subTest("held root"), (record.parent / "roots.lock").open("ab") as lease:
                fcntl.flock(lease.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                with self.assertRaisesRegex(BlockingIOError, "publication root record is held"):
                    _ = copies.remove_leased_mirror(mirror, args)
            (record.parent / "roots.lock").unlink()
            invalid = json.dumps({str(names[0].root): [0, 0]})
            _ = record.write_text(invalid, encoding="utf-8")
            with self.subTest("changed root"), self.assertRaisesRegex(ValueError, "publication root identity changed"):
                _ = copies.remove_leased_mirror(mirror, args)
            self.assertEqual(record.read_text(encoding="utf-8"), invalid)
            self.assertEqual(sorted(root.rglob("*")), before)

    def test_mirror_removal_check_refuses_a_held_publication_name(self) -> None:
        root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        scratch_root = root / "scratch"
        mirror = scratch_root / "group" / "repo"
        mirror.mkdir(parents=True)
        stage = mirror.parent / ".removing-1-0123456789abcdef"
        copies.mark_mirror(mirror, "alpha", "repo", "mirror-session")
        args = copies.CopyArguments(owner="alpha", repository="repo", check=True)
        with (mock.patch.dict(os.environ, {**private_copy_config(root).environment, "TMPDIR": str(root)}),
              mock.patch.object(build_folders, "removal_stage_path", return_value=stage),
              mock.patch.object(floor_claims, "read_claims", return_value=floor_claims.ClaimSnapshot(frozenset())),
              mock.patch.object(copies, "scan_mirror_processes",
                                return_value=copies.MirrorProcessScan(tmp_sweep.ProcessUsesKnown([]), frozenset()))):
            for path in (mirror, stage, mirror.parent):
                with self.subTest(path=path):
                    names = copies.mirror_publication_names(mirror, path)
                    self.assertEqual(len(names), 1)
                    with build_folders.hold_publication_names(names):
                        before = sorted(root.rglob("*"))
                        with self.assertRaisesRegex(OSError, "publication name is held"):
                            _ = copies.remove_leased_mirror(mirror, args)
                        self.assertEqual(sorted(root.rglob("*")), before)

    def test_mirror_removal_check_reads_claims_and_processes_without_writes(self) -> None:
        root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        config = private_copy_config(root)
        tree = root / "mirrors" / "repo"
        tree.mkdir(parents=True)
        copies.mark_mirror(tree, "alpha", "repo", "mirror-session")
        _ = write_config_fixture(Path(config.environment["CONF_DIR"]) / "mac_test.conf", "mirror_root=~/mirrors")
        record = tree / floor_claims.MIRROR_RECORD
        before = record.read_bytes(), sorted(root.rglob("*"))
        args = copies.CopyArguments(owner="alpha", repository="repo", check=True)
        idle = tmp_sweep.ProcessUsesKnown([])
        busy = tmp_sweep.ProcessUsesKnown([(str(tree), 4321, tmp_sweep.WORKS_IN)])
        for claims, processes, refusal in (
            (floor_claims.ClaimSnapshot(frozenset()), idle, ""),
            (floor_claims.ClaimSnapshot(frozenset({"repo"})), idle, "busy"),
            (floor_claims.ClaimSnapshot(frozenset()), busy, "mirror process check"),
        ):
            with (self.subTest(refusal=refusal),
                  mock.patch.dict(os.environ, {**config.environment, "HOME": str(root), "TMPDIR": str(root)}),
                  mock.patch.object(floor_claims, "read_claims", return_value=claims),
                  mock.patch.object(copies, "scan_mirror_processes",
                                    return_value=copies.MirrorProcessScan(processes, frozenset()))):
                if refusal:
                    with self.assertRaisesRegex(copies.MirrorClaimRefused, refusal):
                        _ = copies.remove_leased_mirror(tree, args)
                else:
                    self.assertEqual(copies.remove_leased_mirror(tree, args), 0)
                self.assertEqual((record.read_bytes(), sorted(root.rglob("*"))), before)

    def test_fixed_receiver_passes_a_hold_that_survives_its_parent(self) -> None:
        root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        scratch_root = root / "scratch"
        mirror = scratch_root / "repo"
        mirror.mkdir(parents=True)
        args = copies.CopyArguments(owner="alpha", repository="repo", session="new")
        name = build_folders.PublicationName(scratch_root, mirror)
        inherited: list[int] = []
        receiver = cast(Callable[..., int], getattr(copies, "_receive_mirror"))

        def transfer(command: list[str], descriptors: tuple[int, ...], environment: dict[str, str]) -> int:
            self.assertEqual(command[0], sys.executable)
            self.assertTrue(environment[floor_claims.MIRROR_LEASE_FDS])
            checkout = int(command[4])
            for descriptor in descriptors:
                if descriptor != checkout:
                    inherited.append(os.dup(descriptor))
            return 0

        with mock.patch.dict(os.environ, {**private_copy_config(root).environment, "TMPDIR": str(root)}):
            try:
                with (mock.patch.object(build_folders, "is_fixed_build_folder", return_value=True),
                      mock.patch.object(copies, "run_mirror_receiver", side_effect=transfer)):
                    self.assertEqual(receiver(mirror, args, ["rsync", "--server", ".", str(mirror)]), 0)
                with (self.assertRaises(build_folders.PublicationNameHeld),
                      build_folders.hold_publication_names((name,), borrow=False)):
                    self.fail("the transfer retained no prefix descriptor")
            finally:
                for descriptor in inherited:
                    os.close(descriptor)
            with build_folders.hold_publication_names((name,)):
                self.assertTrue(mirror.is_dir())

    def test_receiver_releases_lower_locks_before_retrying_the_recovery_group(self) -> None:
        root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        scratch_root = root / "scratch"
        mirror = scratch_root / "repo"
        mirror.mkdir(parents=True)
        authority = floor_claims.removal_authority_path(mirror)
        args = copies.CopyArguments(owner="alpha", repository="repo", session="new")
        name = build_folders.PublicationName(scratch_root, mirror)
        receiver = cast(Callable[..., int], getattr(copies, "_receive_mirror"))
        events: list[str] = []

        @contextmanager
        def group(_path: Path, mode: build_folders.MacMirrorHold, **_: object) -> Generator[int]:
            events.append(mode.name)
            if mode is build_folders.MacMirrorHold.UPGRADE:
                with build_folders.hold_publication_names((name,), borrow=False):
                    self.assertEqual(events[-2:], ["SHARED", "UPGRADE"])
            yield 0

        @contextmanager
        def legacy(*_args: object, **_kwargs: object) -> Generator[None]:
            events.append("legacy")
            _ = authority.write_text("{}\n")
            try:
                yield
            finally:
                events.append("release")

        with (mock.patch.dict(os.environ, {**private_copy_config(root).environment, "TMPDIR": str(root)}),
              mock.patch.object(build_folders, "mac_mirror_hold", group),
              mock.patch.object(copies, "local_mirror_lease", legacy),
              mock.patch.object(build_folders, "is_fixed_build_folder", return_value=True),
              mock.patch.object(copies, "run_mirror_receiver", return_value=0)):
            self.assertEqual(receiver(mirror, args, ["true"]), 0)
        self.assertEqual(events, ["SHARED", "legacy", "release", "SHARED", "UPGRADE", "legacy", "release"])

    def test_mirror_removal_reserves_the_stage_before_the_legacy_lock(self) -> None:
        temp = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        root = temp / "scratch"
        mirror = root / "repo"
        mirror.mkdir(parents=True)
        stage = root / ".removing-1-0123456789abcdef"
        with (mock.patch.dict(os.environ, {**private_copy_config(temp).environment, "TMPDIR": str(temp)}),
              mock.patch.object(build_folders, "removal_stage_path", return_value=stage),
              mock.patch.object(copies, "_open_checked_mirror_lock") as legacy):
            names = copies.mirror_publication_names(mirror, stage)
            self.assertEqual(len(names), 1)
            hold = build_folders.hold_publication_names

            @contextmanager
            def independent_hold(changes: Collection[build_folders.PublicationName], *,
                                 extend: bool = False, check_only: bool = False
                                 ) -> Generator[build_folders.PublicationHold]:
                with hold(changes, extend=extend, borrow=False, check_only=check_only) as acquired:
                    yield acquired

            with (hold(names), mock.patch.object(build_folders, "hold_publication_names", independent_hold),
                  self.assertRaises(build_folders.PublicationNameHeld)):
                _ = copies.remove_leased_mirror(mirror, copies.CopyArguments(owner="alpha", repository="repo"))
        legacy.assert_not_called()
        self.assertTrue(mirror.is_dir())

    def test_receive_recreates_the_mirror_and_clears_intent_in_the_checked_parent(self) -> None:
        root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        _ = fixture_live_build_root(self, root)
        parent = root / "mirror-parent"
        mirror = parent / "repo"
        mirror.mkdir(parents=True)
        copies.mark_mirror(mirror, "alpha", "repo", "old")
        _ = (mirror / "old-output").write_text("remove")
        authority = floor_claims.removal_authority_path(mirror)
        _ = authority.write_bytes((mirror / floor_claims.MIRROR_RECORD).read_bytes())
        moved = root / "moved"
        replacement = root / "replacement"
        replacement.mkdir()
        canary = replacement / authority.name
        _ = canary.write_text("keep")
        rename = cast(Callable[[int, str, str], None], getattr(build_folders, "_rename_without_replacing"))

        def swap_after_staging(directory: int, source: str, target: str) -> None:
            rename(directory, source, target)
            if source == mirror.name:
                _ = parent.rename(moved)
                parent.symlink_to(replacement, target_is_directory=True)

        with (mock.patch.dict(os.environ, {"TMPDIR": str(root)}),
              mock.patch.object(build_folders, "_rename_without_replacing", swap_after_staging)):
            copies.receive_metadata(mirror, copies.CopyArguments(owner="alpha", repository="repo", session="new"))
        self.assertEqual((moved / mirror.name / floor_claims.MIRROR_SESSION).read_text(), "new\n")
        self.assertFalse((moved / mirror.name / "old-output").exists())
        self.assertFalse((moved / authority.name).exists())
        self.assertEqual(canary.read_text(), "keep")
        self.assertFalse((replacement / mirror.name).exists())

    def test_task_mirror_removal_uses_the_parent_held_during_the_owner_read(self) -> None:
        root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        _ = fixture_live_build_root(self, root)
        parent = root / "scratch"
        mirror = parent / "repo"
        mirror.mkdir(parents=True)
        copies.mark_mirror(mirror, "alpha", "repo", "owner")
        scratch.atomic_record(mirror / copy_record.RECORD, {
            "task": "gate:mirror", "test_hana_clone": True, "clone_path": str(mirror),
        })
        moved = root / "moved"
        replacement = root / "replacement"
        canary = replacement / mirror.name / "canary"
        canary.parent.mkdir(parents=True)
        _ = canary.write_text("keep")
        read = cast(Callable[[build_folders.AuthorizedRemovalParent, str], dict[str, object]],
                    getattr(copies, "_read_checked_mirror_record"))

        def swap(folder: build_folders.AuthorizedRemovalParent, name: str) -> dict[str, object]:
            record = read(folder, name)
            if not moved.exists():
                _ = parent.rename(moved)
                parent.symlink_to(replacement, target_is_directory=True)
            return record

        with (mock.patch.dict(os.environ, {"TMPDIR": str(root), copy_record.ROOT_ENV: str(parent)}),
              mock.patch.object(copy_record, "root", return_value=parent),
              mock.patch.object(floor_claims, "read_claims", return_value=floor_claims.ClaimSnapshot(frozenset())),
              mock.patch.object(copies, "_read_checked_mirror_record", swap),
              mock.patch.object(copies, "record_mirror_removal"),
              mock.patch.object(copies, "_remove_mirror_tree", side_effect=AssertionError("expected task removal"))):
            self.assertEqual(copies.remove_leased_mirror(mirror, copies.CopyArguments(
                owner="alpha", repository="repo", session="owner")), 0)
        self.assertFalse((moved / mirror.name).exists())
        self.assertEqual(canary.read_text(), "keep")

    def test_mirror_removal_checks_the_original_lease_after_a_parent_swap(self) -> None:
        root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        parent = root / "mirrors"
        tree = parent / "repo"
        tree.mkdir(parents=True)
        copies.mark_mirror(tree, "alpha", "repo", "owner")
        replacement = root / "replacement"
        canary = replacement / tree.name / "canary"
        canary.parent.mkdir(parents=True)
        copies.mark_mirror(canary.parent, "alpha", "repo", "owner")
        _ = canary.write_text("keep")
        moved = root / "moved"
        acquire = cast(Callable[..., AbstractContextManager[TextIO]], getattr(copies, "_open_checked_mirror_lock"))

        def swap(held: build_folders.AuthorizedRemovalParent, name: str) -> AbstractContextManager[TextIO]:
            if name == floor_claims.mirror_lock_path(tree).name:
                _ = parent.rename(moved)
                _ = replacement.rename(parent)
            return acquire(held, name)

        with (mock.patch.dict(os.environ, {"TMPDIR": str(root)}),
              floor_claims.mirror_lock_path(tree).open("a+") as lock,
              mock.patch.object(copies, "_open_checked_mirror_lock", side_effect=swap)):
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            with self.assertRaisesRegex(copies.CopyError, "busy.*mirror lease"):
                _ = copies.remove_leased_mirror(tree, copies.CopyArguments(
                    owner="alpha", repository="repo", session="owner"))
        self.assertEqual((tree / canary.name).read_text(), "keep")
        self.assertTrue((moved / tree.name).is_dir())
        self.assertFalse(floor_claims.mirror_lock_path(tree).exists())

    def test_mirror_removal_checks_the_original_repository_claim_after_a_root_swap(self) -> None:
        root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        config = private_copy_config(root)
        _ = write_config_fixture(root / "config/mac_test.conf", "mirror_root=~/mirrors")
        parent = root / "mirrors"
        tree = parent / "folder"
        tree.mkdir(parents=True)
        copies.mark_mirror(tree, "alpha", "protected", "owner")
        replacement = root / "replacement"
        other = replacement / tree.name
        other.mkdir(parents=True)
        copies.mark_mirror(other, "alpha", "other", "owner")
        moved = root / "moved"
        reads: list[Path] = []

        def swap(_timeout: float) -> floor_claims.ClaimSnapshot:
            reads.append(parent.rename(moved))
            _ = replacement.rename(parent)
            with (self.assertRaises(BlockingIOError),
                  build_folders.mac_mirror_hold(moved / tree.name, build_folders.MacMirrorHold.EXCLUSIVE, root=moved)):
                self.fail("the floor lease is free on the original mirror root")
            return floor_claims.ClaimSnapshot(frozenset({"protected"}))

        with (mock.patch.dict(os.environ, {**config.environment, "HOME": str(root), "TMPDIR": str(root)}),
              mock.patch.object(floor_claims, "read_claims", side_effect=swap)):
            with self.assertRaisesRegex(copies.CopyError, "busy; held by session"):
                _ = copies.remove_leased_mirror(tree, copies.CopyArguments(
                    owner="alpha", repository="protected", session="owner"))
        self.assertEqual(reads, [moved])
        self.assertEqual(list(parent.iterdir()), [tree])
        self.assertTrue((moved / tree.name).is_dir())

    def test_mirror_removal_checks_the_held_root_when_the_mirror_record_is_missing(self) -> None:
        for claim_source, relative in (("ancestor record", Path("ancestor/folder")),
                                       ("directory layout", Path("protected")),
                                       ("symbolic link", Path("folder"))):
            with self.subTest(claim_source=claim_source):
                root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
                config = private_copy_config(root)
                _ = write_config_fixture(root / "config/mac_test.conf", "mirror_root=~/mirrors")
                parent = root / "mirrors"
                tree = parent / relative
                tree.mkdir(parents=True)
                if claim_source == "ancestor record":
                    copies.mark_mirror(tree.parent, "alpha", "protected", "claim-owner")
                if claim_source == "symbolic link":
                    (parent / "protected").symlink_to(tree, target_is_directory=True)
                authority = floor_claims.removal_authority_path(tree)
                _ = authority.write_text(json.dumps({"owner": "alpha", "repo": "other", "session": "owner"}))
                replacement = root / "replacement"
                other = replacement / relative
                other.mkdir(parents=True)
                copies.mark_mirror(other, "alpha", "other", "owner")
                moved = root / "moved"

                def swap(_timeout: float) -> floor_claims.ClaimSnapshot:
                    _ = parent.rename(moved)
                    _ = replacement.rename(parent)
                    return floor_claims.ClaimSnapshot(frozenset({"protected"}), repository_holders={
                        "protected": floor_claims.RepositoryClaimHolder("claim-owner", "tests"),
                    })

                with (mock.patch.dict(os.environ, {**config.environment, "HOME": str(root), "TMPDIR": str(root)}),
                      mock.patch.object(floor_claims, "read_claims", side_effect=swap),
                      mock.patch.object(copies, "record_mirror_removal")):
                    refusal = "busy" if claim_source == "symbolic link" else r"session claim-owner \(tests\)"
                    with self.assertRaisesRegex(copies.MirrorClaimRefused, refusal):
                        _ = copies.remove_leased_mirror(tree, copies.CopyArguments(
                            owner="alpha", repository="other", session="owner"))
                self.assertTrue((moved / relative).is_dir())
                self.assertTrue((moved / authority.relative_to(parent)).is_file())
                self.assertTrue((tree / floor_claims.MIRROR_RECORD).is_file())

    @unittest.skipUnless(sys.platform == "linux", "The Linux lock table identifies the holder.")
    def test_busy_error_names_the_holder_before_the_mirror_record_changes(self) -> None:
        registry = Path(self.enterContext(tempfile.TemporaryDirectory()))
        mirror = remote_copy_records.RemoteMirror("alpha", copies.SelectedRepository("hana"), "host", "mirror/hana", "previous")
        with mock.patch.object(remote_copy_records, "remote_registry", return_value=registry):
            copies.register_remote(mirror)
            record = remote_copy_records.remote_record_path(mirror)
            previous = record.read_bytes()
        program = dedent("""
            import os
            from pathlib import Path
            import subprocess
            import sys
            from unittest import mock
            from scripts.copies import copies, remote_copy_records

            registry, program, session = sys.argv[1:]
            mirror = remote_copy_records.RemoteMirror("alpha", copies.SelectedRepository("hana"), "host", "mirror/hana", session)
            with mock.patch.object(remote_copy_records, "remote_registry", return_value=Path(registry)):
                if session == "live":
                    with copies.remote_lease(mirror):
                        subprocess.run([sys.executable, "-c", program, registry, program, "contender"],
                                       env={**os.environ, "CLAUDE_CODE_SESSION_ID": "contender"}, check=True)
                else:
                    try:
                        with copies.remote_lease(mirror):
                            raise AssertionError("The contender acquired the lease.")
                    except copies.BusyRemoteMirror as error:
                        print(error)
            """)
        environment = {**os.environ, "CLAUDE_CODE_SESSION_ID": "live"}
        for name in ("UNIT_RUN_DIR", "PLAN_DELEGATE_BOARD_DIR", "UNIT_SESSION_DIR", "PLAN_DELEGATE_SESSION_DIR"):
            _ = environment.pop(name, None)
        result = subprocess.run([sys.executable, "-c", program, str(registry), program, "live"], env=environment,
                                check=True, capture_output=True, text=True, timeout=TEST_HANG_GUARD_SECS)
        self.assertEqual(record.read_bytes(), previous)
        self.assertIn("busy; held by session live", result.stdout)


class StandingTests(StandingCopyFixture):
    def test_owner_removal_covers_repositories_and_editable_copies(self) -> None:
        other = ImmutableGitSeed.create(self.base / "other", "main", "Gate Tests",
                                        "gate-tests@example.invalid", {"Cargo.toml": "[workspace]\n", "other.txt": "content"}).checkout
        other = other.rename(other.with_name("other-repository"))
        _ = self.git(other, "remote", "set-url", "origin", "https://example.invalid/other.git")
        self.publish_head(self.source, other)
        with copies.standing(self.owner_id, self.source, copies.CommittedSource(self.head)) as first:
            pass
        with copies.standing(self.owner_id, other, copies.CommittedSource("HEAD")) as second:
            pass
        with registered_workspace(self.owner_id, self.source, self.head,
                              name="worker", branch="worker") as worker:
            pass
        legacy = self.base / "legacy-run/worker"
        legacy.mkdir(parents=True)
        copies.initialize_git(legacy, self.source)
        _ = self.git(legacy, "checkout", "-q", "-B", "legacy", self.head)
        with registered_workspace(self.owner_id, self.source, self.head, name="legacy", branch="legacy",
                              task="gate:legacy-run", path=legacy):
            pass
        with copies.standing("other-unit", self.source, copies.CommittedSource(self.head)) as kept:
            pass
        narrowed = self.cli("remove", "--repo", str(other))
        self.assertEqual(narrowed.returncode, 0, narrowed.stderr)
        self.assertFalse(second.exists())
        self.assertTrue(first.exists())
        result = self.cli("remove")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertFalse(first.exists())
        self.assertFalse(worker.exists())
        self.assertFalse(legacy.exists())
        self.assertNotIn(str(legacy), scratch.holds())
        self.assertTrue(kept.exists())
        copies.remove_trees(self.owner_id)


if __name__ == "__main__":
    _ = unittest.main()
