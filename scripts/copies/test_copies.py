"""Real-Git acceptance tests for the standing gate checkout contract."""
from __future__ import annotations

from collections.abc import Callable, Collection, Generator, Iterator, Mapping, Sequence
from contextlib import AbstractContextManager, ExitStack, contextmanager, nullcontext, redirect_stderr, redirect_stdout
import fcntl
from functools import partial
import io
import json
import os
from pathlib import Path
import re
import select
import shlex
import shutil
import signal
import stat
import subprocess
import sys
import tempfile
import time
import unittest
from typing import ClassVar, TextIO, cast, final, override
from unittest import mock
from zoneinfo import ZoneInfo

from scripts.agents import detached_wait_test_support as waiter_fixture
from scripts.agents import detached_runs
from scripts.buildlog import record, store
from scripts.buildlog.store import host_name
from scripts.copies import remote_copy_records
from scripts.copies import copies
from scripts.copies.copies_test_support import CALLER_RUN_VARIABLES
from scripts.copies.workspace_test_support import registered_workspace
from scripts.build_hold.owning_session import NoOwningSession
from scripts.build_queue import admission_client, admission_records as records, execution_identity, first_step, placement, queue_wait
from scripts.build_queue import admission_wire as wire
from scripts.build_queue.admission_wire import RunIdentity
from scripts.build_targets import gate_targets as gate_target_rules
from scripts.lib.build_steps import GATE_RESULT_UNKNOWN_STATUS, MAC_LINUX_PRELAUNCH_REFUSED_STATUS, shell_function
from scripts.lib.git_test_support import NO_DETACHED_MAINTENANCE
from scripts.lib.test_hang_guard import TEST_HANG_GUARD_SECS
from scripts.copies.test_remote_copies import expected_remote_lease_columns
from scripts.accounts import accounts
from scripts.direct import recorder_state
from scripts.lib import build_folders, conf, copy_record, git_files, nix_env, process_start, scratch, session_call, session_folder, folder_publication
from scripts.lib.build_copies_test_support import fixture_live_build_root, private_copy_config
from scripts.lib.checkout_test_support import copy_runtime, copy_test_runner
from scripts.lib.python_startup.sitecustomize import TEST_RUNNER_FILES
from scripts.lib.fork_test_support import ForkChild, ForkChildren
from scripts.lint import folder_audit, tmp_sweep
from scripts.lint.memory_test_support import ADMISSION_CONFIG_FIXTURE, write_config_fixture
from textwrap import dedent
from scripts.mac_test import floor_claims, offload
from scripts.mac_test.claim_state import WHOLE_MAC
from scripts.lib.cargo_output_test_support import fake_cargo_output_roots
from scripts.lib.cargo_output import CargoOutputRoots
from scripts.message import sessions
from scripts.production.cli_fixture import ImmutableGitSeed, invoke_cli
from scripts.lib import finished_output, process_supervisor, removal_guard
from scripts.production import checkpoint_gate, delivery_store, merge_bisect, merge_checkpoint, nightly_run, production_doc, staff
from scripts.production.staff_test_support import isolated_staff_file, fixture_member, fixture_worker
from scripts.worktree import worktrees


SSH_SOURCE_TRUST = copies.SshSourceTrust(trusted_caller=offload.trusted_linux_source, trusted_root=nix_env.trusted_root,
                                        registered_worktree=nix_env.registered_worktree)



def launch_copy_fixture(launch: Callable[[], subprocess.CompletedProcess[str]]) -> subprocess.CompletedProcess[str]:
    return launch()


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
               status: int = 0) -> tuple[int | None, mock.MagicMock, str]:
        base = {"UNIT_DETACHED_RUN": "", "CODEX_THREAD_ID": "", "CLAUDE_CODE_SESSION_ID": "claude-session"}
        with (mock.patch.dict(os.environ, base | environment),
              mock.patch.object(session_call, "typed_by_session", return_value=typed),
              mock.patch.object(subprocess, "run",
                                return_value=subprocess.CompletedProcess([], status)) as started,
              redirect_stderr(io.StringIO()) as errors):
            result = copies.detach_run(["run", "--commit", "abc", "--", "gate.py"])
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
        for status, expected, warned in ((4, 4, False), (125, 125, False), (3, None, False), (1, None, True)):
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
        path = build / "proof/queue/topic"
        path.mkdir(parents=True)
        _ = (path / "output").write_text("test output")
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
        self.assertTrue((path / "output").is_file())

    def test_remove_copy_keeps_finished_output_with_a_held_lease(self) -> None:
        path, _ = self.finished_output()
        with path.with_suffix(".lock").open("w") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            status, _, errors = self.remove_as(path, "queue")
        self.assertNotEqual(status, 0)
        self.assertIn("the folder or a child holds a lease", errors)
        self.assertTrue((path / "output").is_file())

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
        self.assertTrue((path / "output").is_file())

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
        self.assertTrue((path / "output").is_file())

    def test_remove_copy_keeps_output_while_worktree_make_holds_the_move_lock(self) -> None:
        path, _ = self.finished_output()
        with worktrees.move_lock():
            status, _, errors = self.remove_as(path, "queue")
        self.assertNotEqual(status, 0)
        self.assertIn("another worktree move or make is in progress", errors)
        self.assertTrue((path / "output").is_file())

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
        self.assertIn("kept:", errors)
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
                with (self.subTest(action=action, command=command), redirect_stderr(io.StringIO()) as errors,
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

    def test_replace_gives_each_run_id_to_the_first_step_and_refuses_a_bad_id_or_a_verify_run(self) -> None:
        tree = Path(self.enterContext(tempfile.TemporaryDirectory()))
        command = ["python3", "scripts/production/gate.py", "--affected"]
        replaced: list[tuple[RunIdentity, ...]] = []
        run_gate = mock.Mock(return_value=subprocess.CompletedProcess(command, MAC_LINUX_PRELAUNCH_REFUSED_STATUS))
        admitted = mock.Mock(spec=first_step.FirstStepAdmission, run_gate=run_gate)

        @contextmanager
        def command_copy(*_: object, replaces: tuple[RunIdentity, ...], **_options: object
                         ) -> Generator[copies.AdmittedCommandCopy]:
            replaced.append(replaces)
            yield copies.AdmittedCommandCopy(tree, admitted)

        cases = ((("--replace", "11:22", "--replace", "33:44"), command, ""),
                 (("--replace", "11",), command, "--replace 11 is not a run id"),
                 (("--replace", "11:22"), ["verify.sh", "check"], "--replace takes a gate or program run"))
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
        self.assertEqual(replaced, [(RunIdentity(11, "22"), RunIdentity(33, "44"))])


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
        with redirect_stderr(io.StringIO()):
            return copies.main(["basedpyright", "--repo", str(self.source), "--production", "sdlc", *extra])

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


def hold_clone_leases(root: Path, owner: str, session: str, names: tuple[str, ...], ready: int, release: int) -> int:
    """Take real folder leases, report their paths, and hold them until the release input closes."""
    with ExitStack() as leases:
        paths: list[str] = []
        for name in names:
            if Path(name).is_absolute():
                checkout = Path(name)
                spec = build_folders.BuildFolderSpec(kind="legacy-stable", parent=checkout.parent,
                                                     suffix_length=0, purpose=checkout.name, owner=owner)
                path = leases.enter_context(build_folders.leased_build_folder(spec))
            else:
                spec = build_folders.BuildFolderSpec(kind="legacy-unique", parent=root, suffix_length=0,
                                                     suffix=copies.clone_owner_prefix(owner) + name, owner=owner)
                path = leases.enter_context(build_folders.leased_build_folder(spec))
                scratch.write_record(path, "gate:previous", time.time())
                copies.register_scratch_clone(path, copies.CloneSource.UNAPPROVED, owner=owner,
                                              repository="origin", session=session)
                copies.mark_mirror(path, owner, "origin", session)
                copies.record_clone_setup_lease(path)
            paths.append(str(path))
        with os.fdopen(ready, "w", encoding="utf-8") as output:
            print(json.dumps(paths), file=output, flush=True)
        with os.fdopen(release, encoding="utf-8") as stop:
            _ = stop.read(1)
    return 0


class LeaseMaker:
    """A forked lease maker with the input, output and wait of a Popen."""

    def __init__(self, child: ForkChild, stdin: TextIO, stdout: TextIO) -> None:
        self.child: ForkChild = child
        self.stdin: TextIO | None = stdin
        self.stdout: TextIO | None = stdout

    def wait(self, timeout: float) -> int:
        result = self.child.result(timeout)
        _ = sys.stderr.write(result.stderr)
        return result.returncode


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


class StandingTests(unittest.TestCase):
    fixture_root: ClassVar[Path]
    fixture_seed: ClassVar[Path]
    copy_environment: ClassVar[Mapping[str, str]]
    base: Path = Path()
    source: Path = Path()
    gates: Path = Path()
    configuration: Path = Path()
    settings: dict[str, str] = {}
    head: str = ""
    published: str = ""
    owner_id: str = ""

    def test_copy_step_passes_its_checkout_hold_from_before_the_maker_lease(self) -> None:
        from scripts.lint.memory_test_support import require_prefix_before_legacy

        maker = build_folders.build_folder_creation
        launcher = build_folders.run_build_command
        held: dict[Path, tuple[int, ...]] = {}
        launched: list[Path] = []

        def check_maker(path: Path, **options: object) -> AbstractContextManager[tuple[int, ...]]:
            require_prefix_before_legacy(path)
            held[path] = build_folders.held_publication_descriptors()
            return maker(path, publish_lease=options.get("publish_lease", False) is True)

        def check_launch(command: Sequence[str], *, path: Path, environment: Mapping[str, str],
                         pass_fds: Sequence[int], publication: build_folders.PublicationHold) -> int:
            require_prefix_before_legacy(path)
            self.assertTrue(publication.descriptors)
            self.assertTrue(set(publication.descriptors).issubset(held[path]))
            launched.append(path)
            return launcher(command, path=path, environment=environment, pass_fds=pass_fds,
                            publication=publication)

        args = copies.CopyArguments()
        args.tree = self.git(self.source, "rev-parse", "HEAD^{tree}")
        args.command = ["sh", "-c", "exit 0"]
        with (mock.patch.object(build_folders, "build_folder_creation", check_maker),
              mock.patch.object(build_folders, "run_build_command", check_launch)):
            self.assertEqual(copies.run_copy_step(self.source, args), 0)
        self.assertEqual(len(launched), 1)

    def test_run_reserves_the_command_names_before_the_maker_lease(self) -> None:
        from scripts.lint.memory_test_support import require_prefix_before_legacy

        snapshot_root = self.base / "scratch"
        snapshot_root.mkdir(exist_ok=True)
        explicit_target = self.base / "build/other/main"
        maker = build_folders.build_folder_creation
        held: dict[Path, tuple[int, ...]] = {}
        launched: list[Path] = []
        published: list[Path] = []

        def check_maker(path: Path, **options: object) -> AbstractContextManager[tuple[int, ...]]:
            if path.parent in (snapshot_root, self.gates, build_folders.build_root()):
                require_prefix_before_legacy(path)
                held[path] = build_folders.held_publication_descriptors()
            return maker(path, publish_lease=options.get("publish_lease", False) is True)

        def inspect_child(arguments: Sequence[str], *, cwd: Path, pass_fds: tuple[int, ...],
                          env: dict[str, str], text: bool) -> object:
            self.assertTrue(text)
            paths = copies.command_write_paths(cwd, env)
            if cwd.parent == self.gates:
                self.assertEqual(arguments[-1], str(explicit_target))
                with build_folders.independent_publications():
                    with build_folders.hold_path_changes((explicit_target,)):
                        pass
            names = build_folders.path_change_names(paths)
            with build_folders.independent_publications(), self.assertRaises(build_folders.PublicationNameHeld):
                with build_folders.hold_publication_names((), shared=names):
                    pass
            allocated = cwd.parent if "COPIES_STEP_OUTPUT" in env else cwd
            self.assertTrue(set(held[allocated]).intersection(pass_fds))
            self.assertTrue(set(build_folders.command_publication_hold(paths).descriptors).issubset(pass_fds))
            launched.append(allocated)
            return object()

        def wait(start: Callable[[], process_supervisor.ManagedProcess[str]]) -> int:
            with mock.patch.object(process_supervisor, "launch", side_effect=inspect_child):
                _ = start()
            return 0

        def check_publish(tree: Path, *_values: object, **_options: object) -> None:
            require_prefix_before_legacy(tree)
            published.append(tree)

        with (mock.patch.object(build_folders, "inherited_temporary_parent", return_value=snapshot_root),
              mock.patch.object(build_folders, "build_folder_creation", check_maker),
              mock.patch.object(copies, "wait_command_child", wait), mock.patch.object(copies, "publish_files", check_publish)):
            args = copies.CopyArguments(repo=str(self.source), item="L2467")
            policy = copies.CommittedSource(self.head)
            self.assertEqual(copies.run_copy(args, ("true", "--target-dir", str(explicit_target)), policy, copies.NO_MERGE), 0)
            args.publish = ["target/result"]
            self.assertEqual(copies.run_copy(args, ("bash", "verify.sh", "check"), policy, copies.NO_MERGE), 0)
        self.assertEqual(len(launched), 2)
        self.assertEqual(published, [launched[0], launched[1] / "source"])

    def test_requested_source_puts_the_snapshot_in_the_build_root(self) -> None:
        with copies.requested_source(self.source, copies.CommittedSource(self.head), copies.NO_MERGE) as snapshot:
            self.assertEqual(snapshot.parent.parent, build_folders.build_root())
            self.assertFalse(snapshot.is_relative_to(build_folders.inherited_temporary_parent()))

    def test_scratch_recorder_clones_a_snapshot_with_an_inherited_hold(self) -> None:
        scratch_root = self.base / "scratch"
        scratch_root.mkdir(exist_ok=True)
        with mock.patch.object(build_folders, "inherited_temporary_parent", return_value=scratch_root):
            with copies.requested_source(self.source, copies.CommittedSource(self.head), copies.NO_MERGE,
                                         command_use=build_folders.AllocateCommandFolder()) as snapshot:
                command = [sys.executable, str(Path(copies.__file__).resolve()), "hold", "--scratch", "--repo",
                           str(snapshot), "--tree", self.git(snapshot, "rev-parse", "HEAD^{tree}"), "--", "true"]
                environment = {**os.environ, "COPIES_STEP_SOURCE": str(snapshot), "COPIES_STEP_POOL": str(self.source)}
                result = copies.launch_command(command, cwd=snapshot, pass_fds=(), env=environment, text=True)
                self.assertEqual(result.returncode, 0)

    def test_copy_retries_its_own_busy_name_on_a_case_insensitive_volume(self) -> None:
        _ = staff.rename(staff.StaffId(self.owner_id), "MixedCase")
        first = self.gates.parent / "MixedCase" / "1"
        with (mock.patch.object(folder_publication, "publication_case_sensitive", return_value=False),
              build_folders.independent_publications(), build_folders.hold_path_changes((first,)),
              build_folders.independent_publications()):
            with copies.standing(self.owner_id, self.source, copies.CommittedSource(self.head)) as tree:
                self.assertEqual(tree, first.with_name("2"))

    def test_run_reports_a_command_publication_refusal_without_a_traceback(self) -> None:
        output = self.base / "output-link"
        output.symlink_to(self.source, target_is_directory=True)
        result = self.run_cli(command=("true", "--target-dir", str(output)))
        self.assertEqual(result.returncode, copies.COPY_ERROR_STATUS, result.stderr)
        self.assertEqual(result.stderr, f"copies: {output}: the Cargo output path uses a symbolic link\n")

    def test_clone_holds_its_destination_before_the_build_use_lock(self) -> None:
        root = copy_record.root()
        root.mkdir(parents=True, exist_ok=True)
        destination = root / "planned"
        probe = build_folders.path_change_names((destination,))
        self.assertEqual(len(probe), 1)
        real_use = cast(Callable[..., AbstractContextManager[None]], getattr(copies, "_build_folder_use"))
        observed: list[Path] = []

        @contextmanager
        def checked_use(*paths: Path) -> Generator[None]:
            self.assertEqual(paths[-1], destination)
            with self.assertRaises(build_folders.PublicationNameHeld), build_folders.hold_publication_names(
                    probe, borrow=False):
                self.fail("the destination was available")
            observed.append(destination)
            with real_use(*paths):
                yield

        with (mock.patch.object(scratch, "target", return_value=destination),
              mock.patch.object(copies, "_build_folder_use", checked_use)):
            self.assertEqual(copies.clone(self.source, "gate:publication"), destination)
        self.assertEqual(observed, [destination])

    @classmethod
    @override
    def setUpClass(cls) -> None:
        root = Path(cls.enterClassContext(tempfile.TemporaryDirectory(prefix="copies-fixture-"))).resolve()
        home = root / "home"
        home.mkdir()
        environment = {key: value for key, value in os.environ.items()
                       if not key.startswith("GIT_") and key != "UNIT_RUN_DIR"}
        environment.update({
            "HOME": str(home), "GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_NOSYSTEM": "1", **NO_DETACHED_MAINTENANCE,
            "GIT_TERMINAL_PROMPT": "0", "GIT_AUTHOR_NAME": "Gate Tests",
            "GIT_AUTHOR_EMAIL": "gate-tests@example.invalid", "GIT_COMMITTER_NAME": "Gate Tests",
            "GIT_COMMITTER_EMAIL": "gate-tests@example.invalid",
        })
        with mock.patch.dict(os.environ, environment, clear=True):
            source_seed = ImmutableGitSeed.create(
                root / "source-seed", "main", "Gate Tests", "gate-tests@example.invalid",
                {"Cargo.toml": "[workspace]\n", "tracked.txt": "published\n", "stable.txt": "unchanged\n",
                 ".gitignore": "target/\nignored.txt\n"},
            )
            builder = cls()
            _ = builder.git(source_seed.origin, "remote", "add", "origin", "https://example.invalid/checkout.git")
            cls.published = builder.git(source_seed.checkout, "rev-parse", "HEAD")
            _ = (source_seed.checkout / "tracked.txt").write_text("source HEAD\n")
            _ = builder.git(source_seed.checkout, "commit", "-qam", "unpushed source commit")
            cls.head = builder.git(source_seed.checkout, "rev-parse", "HEAD")

        cls.fixture_root = root / "case"
        cls.fixture_seed = root / "fixture-seed"
        cls.copy_environment = cls.build_fixture(cls.fixture_root)
        source_seed.copy_to(cls.fixture_root / "checkout", cls.fixture_root / "origin.git")
        _ = cls.fixture_root.rename(cls.fixture_seed)

    @staticmethod
    def build_fixture(base: Path) -> Mapping[str, str]:
        base.mkdir(mode=0o700)
        (base / "temporary").mkdir()
        copy_configuration = private_copy_config(base)
        configuration = Path(copy_configuration.environment["CONF_DIR"])
        home = base / "home"
        home.mkdir()
        _ = write_config_fixture(copy_configuration.settings, """\
locks.probe_wait_seconds=0.25
locks.probe_retry_seconds=1
names.repository_key_length=8
names.suffix_characters=abcdefghijklmnopqrstuvwxyz0123456789_
names.suffix_length=8
patterns.legacy-stable={purpose}
patterns.legacy-unique={purpose}{suffix}
patterns.scratch={purpose}-{suffix}
patterns.standing={repository}/{owner}-gate{suffix}
patterns.target={purpose}
patterns.tool={purpose}{suffix}
prefixes.admit-sock=admit-sock-
prefixes.copies-index=copies-index-
roots.temporary=${TMPDIR}/builds
""" + f"roots.system={base}\nroots.scratch={base / 'scratch'}\n"
            + f"roots.scratch.{conf.local_host_key_name()}={base / 'scratch'}\n")
        _ = write_config_fixture(configuration / "scratch.conf", f"""\
default_life_seconds=86400
record_lock_attempts=3
repo_depth=3
repo_skip=target node_modules .git
suffix_length=6
""")
        _ = write_config_fixture(configuration / "nix_env.conf", """\
command_timeout_seconds=600
trusted_home_folders=rust worktrees
trusted_home_prefix=.claude
""")
        _ = write_config_fixture(configuration / "lint.conf", f"""\
folder_state_dir={home / '.local/state/folder-sweep'}
sweep_max_tree_depth=3
""")
        _ = write_config_fixture(configuration / "build_steps.conf", "names.integrate=integrate\n")
        _ = write_config_fixture(configuration / "build_targets.conf",
            "lanes.claude-aws.claude_commands=16\nlanes.natedev.hana.gpu_tests=2\n")
        _ = (configuration / "build_admission.conf").write_text("""\
# whole: 0..100
agent_swap_share_percent=20
# whole: 0..50
peak_history_share_percent=10
# whole: 1..
peak_hold_seconds.merge-gate=180
# whole: 1..
peak_hold_seconds.targeted-test=180
# range: 5e-324..1.6742321987285425e299
program_first_peak_gib.targeted-test=4
# range: 0..
progress_profile_sweep_seconds=0.05
# whole: 1..86400
remote_start_hold_seconds=1200
# range: 5e-324..
source_check_seconds=1
""" + ADMISSION_CONFIG_FIXTURE.read_text())
        return copy_configuration.environment

    @override
    def setUp(self) -> None:
        _ = self.enterContext(fake_cargo_output_roots(children=True))
        self.base = self.fixture_root
        self.base.mkdir(mode=0o700)
        self.addCleanup(shutil.rmtree, self.base)
        # The configuration and Git remote name this path. Each test gets private files.
        _ = subprocess.run(["cp", "-a", "--", f"{self.fixture_seed}/.", str(self.base)], check=True)
        temporary = self.base / "temporary"
        _ = self.enterContext(mock.patch.object(tempfile, "tempdir", str(temporary)))
        if sys.platform == "linux":
            proc = self.base / "copy-proc"
            proc.mkdir()
            _ = self.enterContext(mock.patch.object(tmp_sweep, "PROC_DIR", str(proc)))
        home = self.base / "home"
        self.configuration = Path(self.copy_environment["CONF_DIR"]) / "copies.conf"
        self.settings = {"owner.verify": "verify",
                         "remote_registry": str(self.base / "remote-mirrors"),
                         "git_timeout_seconds": "10",
                         "guard_timeout_seconds": "10", "guard_choice_limit": "32"}
        self.write_config(self.settings)
        # The test's gates lease their own Cargo cache.
        environment = {key: value for key, value in os.environ.items()
                       if not key.startswith(("GIT_", "COPIES_STEP_")) and key not in (
                           "UNIT_RUN_DIR", "UNIT_DETACHED_RECORD", "CARGO_BUILD_BUILD_DIR", "CARGO_TARGET_DIR", "COPIES_RUN_PID",
                           "BASH_ENV", admission_client.RESERVED_STEP_ENV)}
        environment.update({
            **self.copy_environment,
            "HOME": str(home),
            "HISTORY_DIR": str(self.base / "history"),
            "USER_ZONE": "UTC",
            "GIT_TERMINAL_PROMPT": "0", "GIT_AUTHOR_NAME": "Gate Tests",
            "GIT_AUTHOR_EMAIL": "gate-tests@example.invalid", "GIT_COMMITTER_NAME": "Gate Tests",
            "GIT_COMMITTER_EMAIL": "gate-tests@example.invalid",
            "SCRATCH_ROOT": str(self.base / "scratch"),
            "SCRATCH_HOLDS": str(self.base / "holds.json"),
            "SCRATCH_COPIES_ROOT": str(self.base / "workspaces"),
            # A child's fresh copy goes in the test folder, so a killed child leaves nothing outside it.
            "TMPDIR": str(temporary),
        })
        self.enterContext(mock.patch.dict(os.environ, environment, clear=True))
        self.enterContext(isolated_staff_file(self.base / "staff.json", {}))
        parent = fixture_member("showrunner", name="builds")
        owner = fixture_member("unit", name="copy-owner", parent=parent.id)
        self.owner_id = str(owner.id)
        os.environ["CODEX_THREAD_ID"] = ""
        os.environ["CLAUDE_CODE_SESSION_ID"] = owner.current_session
        self.source = self.base / "checkout"
        self.gates = self.base / "build/origin/copy-owner"

    def lease_machine(self) -> str:
        from scripts.buildlog.store import host_name

        return host_name()

    def write_config(self, settings: Mapping[str, str]) -> None:
        lines = ["[copies]"]
        for key, value in settings.items():
            if key == "git_timeout_seconds":
                lines.append("# range: 5e-324..")
            lines.append(f"{key}={value}")
        _ = self.configuration.write_text("\n".join(lines) + "\n")

    def git(self, path: Path, *arguments: str) -> str:
        return subprocess.run(["git", "-C", str(path), *arguments], capture_output=True,
                              text=True, check=True, timeout=10).stdout.strip()

    def test_live_capture_keeps_shared_git_state_for_independent_trials(self) -> None:
        linked = self.base / "linked"
        _ = self.git(self.source, "worktree", "add", "-qb", "linked", str(linked))
        checkout = git_files.at(linked)
        tracked = linked / "tracked.txt"
        _ = tracked.write_text("staged change\n")
        _ = self.git(linked, "add", "tracked.txt")
        staged_blob = self.git(linked, "rev-parse", ":tracked.txt")
        _ = tracked.write_text("unstaged change\n")
        _ = (linked / "new.txt").write_text("untracked file\n")
        _ = (linked / "ignored.txt").write_text("ignored file\n")
        _ = (linked / "plan.md").write_text("plan file\n")
        record = linked / "staff.json"
        _ = record.write_text("live staff record\n")
        with copies.live_worktree_capture() as capture:
            checkouts = capture.save_checkouts({self.source, linked}, {linked / "plan.md"}, record)
            mounts = {mount.live: mount.stored for mount in checkouts.mounts}
            self.assertEqual(set(mounts), {self.source, linked, checkout.common_dir})
            self.assertEqual(len(checkouts.objects), 1)
            with copies.live_worktree_capture() as other:
                self.assertNotEqual(capture.root, other.root)
                self.assertGreaterEqual(build_folders.build_folder_lock_fd(capture.root), 0)
            original = tracked.read_bytes()
            _ = tracked.write_text("new live change\n")
            blob = checkout.common_dir / "objects" / staged_blob[:2] / staged_blob[2:]
            blob.unlink()
            _ = self.git(self.source, "branch", "added-after-capture")
            for name in ("python", "rust"):
                with self.subTest(trial=name):
                    trial = capture.root / name
                    capture.copy_trial_mounts(trial, checkouts)
                    tree = trial / mounts[linked]
                    common = trial / mounts[checkout.common_dir]
                    registration = common / checkout.git_dir.relative_to(checkout.common_dir)
                    self.assertEqual((tree / ".git").read_bytes(), (linked / ".git").read_bytes())
                    self.assertEqual((tree / "tracked.txt").read_bytes(), original)
                    self.assertEqual((tree / "new.txt").read_text(), "untracked file\n")
                    self.assertEqual((tree / "plan.md").read_text(), "plan file\n")
                    self.assertFalse((tree / "ignored.txt").exists())
                    self.assertFalse((tree / record.name).exists())
                    self.assertEqual(self.git(tree, "--git-dir", str(registration), "--work-tree", str(tree),
                                              "show", ":tracked.txt"), "staged change")
                    self.assertEqual(self.git(tree, "--git-dir", str(registration), "branch", "--list",
                                              "added-after-capture"), "")
                    _ = (tree / "tracked.txt").write_text(f"{name} result\n")
        self.assertFalse(capture.root.exists())
        self.assertEqual(tracked.read_text(), "new live change\n")

    def test_live_capture_keeps_git_metadata_for_an_unselected_checkout(self) -> None:
        unselected = self.base / "unselected"
        _ = self.git(self.source, "worktree", "add", "-q", "--detach", str(unselected))
        _ = (unselected / "private.txt").write_text("outside the selected checkout\n")
        checkout = git_files.at(unselected)
        registration = checkout.git_dir.relative_to(checkout.common_dir)
        with copies.live_worktree_capture() as capture:
            checkouts = capture.save_checkouts({self.source}, set(), self.base / "staff.json")
            mounts = {mount.live: mount.stored for mount in checkouts.mounts}
            self.assertEqual(set(mounts), {self.source, checkout.common_dir})
            saved = capture.root / "before" / mounts[checkout.common_dir] / registration
            expected = {path.relative_to(checkout.git_dir): path.read_bytes()
                        for path in checkout.git_dir.rglob("*") if path.is_file()}
            self.assertIn(Path("HEAD"), expected)
            self.assertEqual({path.relative_to(saved): path.read_bytes()
                              for path in saved.rglob("*") if path.is_file()}, expected)

    def test_live_capture_skips_a_registration_that_vanishes_during_copy(self) -> None:
        for stage in ("after enumeration", "before metadata read"):
            with self.subTest(stage=stage):
                self._check_vanished_registration(stage)

    def _check_vanished_registration(self, stage: str) -> None:
        linked = self.base / stage.replace(" ", "-")
        _ = self.git(self.source, "worktree", "add", "-q", "--detach", str(linked))
        checkout = git_files.at(linked)
        registration = checkout.git_dir
        scan = os.scandir
        copy_stat = shutil.copystat

        @contextmanager
        def scan_during_copy(path: str | os.PathLike[str] | int | None = None) -> Generator[Iterator[os.DirEntry[str]]]:
            directory = Path(path) if isinstance(path, (str, os.PathLike)) else None
            with scan(path) as entries:
                if directory == registration and stage == "after enumeration":
                    listed = list(entries)
                    shutil.rmtree(registration)
                    yield iter(listed)
                else:
                    yield entries

        def copy_stat_after_removal(source: str | os.PathLike[str], target: str | os.PathLike[str], *,
                                    follow_symlinks: bool = True) -> None:
            if Path(source) == registration and stage == "before metadata read":
                self.assertTrue((Path(target) / "HEAD").is_file())
                shutil.rmtree(registration)
            copy_stat(source, target, follow_symlinks=follow_symlinks)

        with (copies.live_worktree_capture() as capture,
              mock.patch.object(os, "scandir", new=scan_during_copy),
              mock.patch.object(shutil, "copystat", new=copy_stat_after_removal)):
            checkouts = capture.save_checkouts({self.source}, set(), self.base / "staff.json")
            mounts = {mount.live: mount.stored for mount in checkouts.mounts}
            saved = capture.root / "before" / mounts[checkout.common_dir]
            self.assertFalse(registration.exists())
            self.assertFalse((saved / registration.relative_to(checkout.common_dir)).exists())

    def test_live_capture_accepts_a_vanished_worktrees_directory(self) -> None:
        for stage in ("before common enumeration", "at enumeration", "before metadata read"):
            with self.subTest(stage=stage):
                self._check_vanished_worktrees_directory(stage)

    def _check_vanished_worktrees_directory(self, stage: str) -> None:
        linked = self.base / "linked"
        _ = self.git(self.source, "worktree", "add", "-q", "--detach", str(linked))
        common = git_files.at(linked).common_dir
        registrations = common / "worktrees"
        scan = os.scandir
        copy_stat = shutil.copystat

        def scan_during_capture(
            path: str | os.PathLike[str] | int | None = None,
        ) -> AbstractContextManager[Iterator[os.DirEntry[str]]]:
            directory = Path(path) if isinstance(path, (str, os.PathLike)) else None
            if ((stage == "before common enumeration" and directory == common)
                    or (stage == "at enumeration" and directory == registrations)):
                _ = self.git(self.source, "worktree", "remove", str(linked))
            return scan(path)

        def copy_stat_after_removal(source: str | os.PathLike[str], target: str | os.PathLike[str], *,
                                    follow_symlinks: bool = True) -> None:
            if Path(source) == registrations and stage == "before metadata read":
                self.assertTrue((Path(target) / linked.name / "HEAD").is_file())
                _ = self.git(self.source, "worktree", "remove", str(linked))
            copy_stat(source, target, follow_symlinks=follow_symlinks)

        with (copies.live_worktree_capture() as capture,
              mock.patch.object(os, "scandir", new=scan_during_capture),
              mock.patch.object(shutil, "copystat", new=copy_stat_after_removal)):
            checkouts = capture.save_checkouts({self.source}, set(), self.base / "staff.json")
            mounts = {mount.live: mount.stored for mount in checkouts.mounts}
            saved = capture.root / "before" / mounts[common]
            self.assertFalse(registrations.exists())
            self.assertFalse((saved / registrations.name).exists())
            self.assertEqual((saved / "HEAD").read_bytes(), (common / "HEAD").read_bytes())

    def test_live_capture_propagates_a_registration_copy_error(self) -> None:
        linked = self.base / "linked"
        _ = self.git(self.source, "worktree", "add", "-q", "--detach", str(linked))
        registration = git_files.at(linked).git_dir
        scan = os.scandir

        def scan_with_error(
            path: str | os.PathLike[str] | int | None = None,
        ) -> AbstractContextManager[Iterator[os.DirEntry[str]]]:
            if isinstance(path, (str, os.PathLike)) and Path(path) == registration:
                raise PermissionError(f"{registration}: cannot read")
            return scan(path)

        with (copies.live_worktree_capture() as capture,
              mock.patch.object(os, "scandir", new=scan_with_error),
              self.assertRaisesRegex(shutil.Error, re.escape(f"{registration}: cannot read"))):
            _ = capture.save_checkouts({linked}, set(), self.base / "staff.json")

    def test_live_capture_skips_the_first_registration_if_it_vanishes(self) -> None:
        common = git_files.at(self.source).common_dir
        registrations = common / "worktrees"
        linked = self.base / "linked"
        registration = registrations / linked.name
        scan = os.scandir
        self.assertFalse(registrations.exists())

        @contextmanager
        def scan_during_capture(path: str | os.PathLike[str] | int | None = None) -> Generator[Iterator[os.DirEntry[str]]]:
            directory = Path(path) if isinstance(path, (str, os.PathLike)) else None
            if directory == common:
                _ = self.git(self.source, "worktree", "add", "-q", "--detach", str(linked))
            with scan(path) as entries:
                if directory == registration:
                    listed = list(entries)
                    _ = self.git(self.source, "worktree", "remove", str(linked))
                    yield iter(listed)
                else:
                    yield entries

        with (copies.live_worktree_capture() as capture,
              mock.patch.object(os, "scandir", new=scan_during_capture)):
            checkouts = capture.save_checkouts({self.source}, set(), self.base / "staff.json")
            mounts = {mount.live: mount.stored for mount in checkouts.mounts}
            saved = capture.root / "before" / mounts[common]
            self.assertFalse(registrations.exists())
            self.assertFalse((saved / registrations.name).exists())
            self.assertEqual((saved / "HEAD").read_bytes(), (common / "HEAD").read_bytes())

    def test_live_capture_skips_a_ref_when_its_parent_becomes_a_file(self) -> None:
        _ = self.git(self.source, "branch", "topic/old")
        common = git_files.at(self.source).common_dir
        topic = common / "refs" / "heads" / "topic"
        scan = os.scandir

        @contextmanager
        def scan_during_capture(path: str | os.PathLike[str] | int | None = None) -> Generator[Iterator[os.DirEntry[str]]]:
            directory = Path(path) if isinstance(path, (str, os.PathLike)) else None
            with scan(path) as entries:
                if directory == topic:
                    listed = list(entries)
                    _ = self.git(self.source, "branch", "-D", "topic/old")
                    _ = self.git(self.source, "branch", "topic")
                    yield iter(listed)
                else:
                    yield entries

        with (copies.live_worktree_capture() as capture,
              mock.patch.object(os, "scandir", new=scan_during_capture)):
            checkouts = capture.save_checkouts({self.source}, set(), self.base / "staff.json")
            mounts = {mount.live: mount.stored for mount in checkouts.mounts}
            saved = capture.root / "before" / mounts[common]
            self.assertTrue(topic.is_file())
            self.assertFalse((saved / topic.relative_to(common) / "old").exists())
            self.assertEqual((saved / "HEAD").read_bytes(), (common / "HEAD").read_bytes())

    def test_live_capture_releases_its_lease_on_term(self) -> None:
        with self.assertRaises(copies.RunTerminated), copies.term_ends_run(), copies.live_worktree_capture() as capture:
            self.assertTrue(capture.root.is_dir())
            signal.raise_signal(signal.SIGTERM)
        self.assertFalse(capture.root.exists())
        with copies.live_worktree_capture() as next_capture:
            self.assertEqual(next_capture.root, capture.root)

    def cli(self, *arguments: str) -> subprocess.CompletedProcess[str]:
        return invoke_cli(copies, lambda: copies.main(list(arguments)), list(arguments),
                          dict(os.environ), self.base)

    def run_cli(self, *options: str, command: tuple[str, ...] = ()) -> subprocess.CompletedProcess[str]:
        return self.cli("run", "--repo", str(self.source),
                        "--commit", "HEAD", "--item", "L2467", *options, "--", *(command or ("true",)))

    def _open_item_phase(self) -> Path:
        run = self.base / "unit-run"
        run.mkdir()
        _ = (run / recorder_state.STATE_FILENAME).write_text(json.dumps({
            recorder_state.OPEN_PHASES_KEY: [{"id": "l2469p7", "status": "active"}],
        }))
        _ = staff.set_run(staff.StaffId(self.owner_id), staff.OpenRun(run))
        return run

    def _submit_item_fixture(self, *options: str, inherited: records.ItemRecord | None = None
                             ) -> tuple[subprocess.CompletedProcess[str], str]:
        saved = self.base / "submitted-item"
        environment = (copies.item_environment(inherited) if inherited is not None else
                       {admission_client.ITEM_ENV: "", admission_client.ITEM_SOURCE_ENV: ""})
        with mock.patch.dict(os.environ, environment):
            result = self.cli("run", "--repo", str(self.source), "--commit", self.head, *options,
                              "--", "sh", "-c", 'printf "%s %s" "$BUILDLOG_ITEM" "$BUILDLOG_ITEM_SOURCE" > "$1"',
                              "save-item", str(saved))
        return result, saved.read_text() if saved.exists() else ""

    def test_run_uses_the_submitted_item_before_the_delivery_and_phase_items(self) -> None:
        _ = self._open_item_phase()
        self._save_delivery_item()
        result, item = self._submit_item_fixture("--merge", self.published, "--item", "L2467")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(item, "L2467 SUBMITTED")

    def test_run_uses_the_delivery_item_before_the_phase_item(self) -> None:
        _ = self._open_item_phase()
        self._save_delivery_item()
        result, item = self._submit_item_fixture("--merge", self.published)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(item, "L2468 DELIVERY_RECORD")

    def _save_delivery_item(self, source: str = "", merged: str = "") -> None:
        delivery_store.save(delivery_store.DeliveryRecord(source or self.head, "L2468",
            delivery_store.DeliveryKind.MERGE, merged or self.published, "main", (), (), None, "2026-12-09T00:00:00Z"))

    def _set_standing_items(self, **items: str) -> None:
        path = Path(self.copy_environment["CONF_DIR"]) / "build_admission.conf"
        with path.open("a") as config:
            for job, item in items.items():
                _ = config.write(f"\nitem.standing.{job}={item}\n")

    def test_run_uses_the_open_phase_item(self) -> None:
        _ = self._open_item_phase()
        result, item = self._submit_item_fixture()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(item, "L2469 PHASE")

    def test_run_uses_the_standing_item_without_a_delivery_or_phase_item(self) -> None:
        self._set_standing_items(maintenance="L2470")
        result, item = self._submit_item_fixture("--owner", "maintenance")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(item, "L2470 STANDING")

    def test_run_refuses_an_invalid_standing_item_before_creating_a_copy(self) -> None:
        self._set_standing_items(nightly="L2470", main_repair="L2471", maintenance="invalid")
        with mock.patch.object(first_step, "admitted_run") as admit:
            result, item = self._submit_item_fixture("--owner", "maintenance")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("--item", result.stderr)
        self.assertEqual(item, "")
        self.assertFalse(self.gates.exists())
        admit.assert_not_called()

    def test_missing_item_switch_needs_all_three_standing_keys(self) -> None:
        self._set_standing_items(nightly="L2470", maintenance="L2471")
        result, item = self._submit_item_fixture()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(item, "MISSING MISSING")
        self.assertEqual(result.stderr.splitlines(),
                         ["List item key item.standing.main_repair is unset. The job will run with MISSING."])

        self._set_standing_items(main_repair="L2472")
        with mock.patch.object(copies, "_command_copy") as admit:
            result, _ = self._submit_item_fixture()
        self.assertEqual(result.returncode, 2)
        self.assertIn("--item", result.stderr)
        self.assertNotIn("will run", result.stderr)
        admit.assert_not_called()

    def test_nightly_type_check_uses_its_standing_item_when_main_matches_a_delivery(self) -> None:
        self.write_config({**self.settings, "owner.nightly": "nightly"})
        self._save_delivery_item()
        observed: list[records.ItemRecord | None] = []

        @contextmanager
        def admit(*_args: object, **_options: object) -> Generator[copies.DirectCommandCopy]:
            observed.append(records.ItemRecord.from_source(os.environ[admission_client.ITEM_ENV],
                                                           os.environ[admission_client.ITEM_SOURCE_ENV]))
            yield copies.DirectCommandCopy(self.source)

        missing = dict.fromkeys((admission_client.ITEM_ENV, admission_client.ITEM_SOURCE_ENV), "")
        with (mock.patch.dict(os.environ, missing),
              mock.patch.object(copies, "_command_copy", side_effect=admit),
              mock.patch.object(first_step, "gate_targets", return_value=placement.GateTargets((), ())),
              mock.patch.object(first_step, "canonical_gate_command", return_value=False),
              mock.patch.object(copies, "launch_command", return_value=subprocess.CompletedProcess([], 0)),
              mock.patch.object(nightly_run, "tell_not_run") as tell):
            command = ("basedpyright", "--repo", str(self.source), "--production", "fixture")
            missing_result = self.cli(*command)
            self._set_standing_items(nightly="L2470")
            configured_result = self.cli(*command)
        self.assertEqual(missing_result.returncode, 0, missing_result.stderr)
        self.assertEqual(missing_result.stderr.splitlines(),
                         ["List item key item.standing.nightly is unset. The job will run with MISSING."])
        self.assertEqual(configured_result.returncode, 0, configured_result.stderr)
        self.assertEqual(configured_result.stderr, "")
        self.assertEqual(observed, [records.ItemRecord("", "STANDING"), records.ItemRecord("L2470", "STANDING")])
        tell.assert_not_called()

    def test_maintenance_and_main_repair_use_their_standing_items_on_a_delivered_commit(self) -> None:
        self._save_delivery_item()
        self._set_standing_items(maintenance="L2470", main_repair="L2471")
        for owner, number in (("maintenance", "L2470"), ("main-repair", "L2471")):
            with self.subTest(owner=owner):
                result, item = self._submit_item_fixture("--owner", owner)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(item, f"{number} STANDING")

    def test_promotion_smoke_uses_the_commits_delivery_item_without_merge(self) -> None:
        self._save_delivery_item()
        smoke = self.base / "smoke_launch.sh"
        _ = smoke.write_text('printf "%s %s" "$BUILDLOG_ITEM" "$BUILDLOG_ITEM_SOURCE" > "$3"\n')
        saved = self.base / "smoke.log"
        with mock.patch.dict(os.environ, copies.item_environment(records.ItemRecord("L2469", "PHASE"))):
            result = self.cli("run", "--repo", str(self.source), "--commit", self.published, "--",
                              "bash", str(smoke), ".", self.published, str(saved))
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(saved.read_text(), "L2468 DELIVERY_RECORD")

    def test_nested_merge_uses_its_delivery_item_before_the_inherited_phase_item(self) -> None:
        tree = self.git(self.source, "rev-parse", f"{self.head}^{{tree}}")
        feature = self.git(self.source, "commit-tree", tree, "-p", self.head, "-m", "Feature")
        _ = self.git(self.source, "branch", "feature", feature)
        self._save_delivery_item(feature, feature)
        result, item = self._submit_item_fixture("--merge", "feature", inherited=records.ItemRecord("L2469", "PHASE"))
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(item, "L2468 DELIVERY_RECORD")
        path = self._detached_item_run(self._open_item_phase(), "copies.py", "run", "--repo", str(self.source),
                                       "--commit", self.head, "--merge", "feature", "--", "true")
        saved = cast(dict[str, object], json.loads(path.read_text()))
        self.assertEqual(saved["item"], records.ItemRecord("L2468", "DELIVERY_RECORD").payload())

    def test_unit_merge_uses_the_change_item_of_an_unnumbered_checkpoint(self) -> None:
        tree = self.git(self.source, "rev-parse", f"{self.head}^{{tree}}")
        commit = self.git(self.source, "commit-tree", tree, "-p", self.head, "-m", "Feature",
                          "-m", "Change-Review-Item: L2468")
        owner = staff.local_snapshot().by_id(staff.StaffId(self.owner_id))
        assert owner is not None
        production = production_doc.Production(self.base / "production.md", "fixture", "main", self.source,
                                               self.base / "production.log", ZoneInfo("UTC"), owner)
        unit = merge_checkpoint.Unit("fixture", self.base / "plan.md", self.source, "main", owner.id)
        request = merge_checkpoint.MergeRequest(
            production, unit, "fixture", commit, merge_checkpoint.CodeCheckpoint(), merge_checkpoint.GitPush(),
            production_doc.NoPromotion(), (), frozenset(), frozenset(), (unit,), self.base, (),
            merge_checkpoint.NoReviewTrial(), "Update the package.", False, "", "after", 0, 0, "")
        with (mock.patch.dict(os.environ, copies.item_environment(records.ItemRecord("L2469", "PHASE"))),
              mock.patch.object(merge_checkpoint, "checkpoint_tests", return_value="green") as gate):
            self.assertEqual(merge_checkpoint.tests(request, (), commit), "green")
        self.assertEqual(gate.call_args.kwargs["item"], records.ItemRecord("L2468", "SUBMITTED"))

    def test_verify_session_dir_uses_its_open_phase_without_a_caller_identity(self) -> None:
        run = self._open_item_phase()
        scripts = Path(__file__).resolve().parents[1]
        verify = scripts / "direct/verify.sh"
        setup = verify.read_text().split('VERIFY_SESSION_TEMP_REQUESTED=0\n', 1)[1].split('\nCMD=', 1)[0]
        script = ('set -eu\n' + setup + '\n' + shell_function(verify.read_text(), "resolve_verify_item")
                  + '\nverify_helper() { "$VERIFY_PY" "$@"; }\nresolve_verify_item\n'
                  + 'printf "%s %s" "$BUILDLOG_ITEM" "$BUILDLOG_ITEM_SOURCE"\n')
        environment = {**os.environ, **dict.fromkeys(("CODEX_THREAD_ID", "CLAUDE_CODE_SESSION_ID",
                                                       "BUILDLOG_OWNER_STAFF_ID", admission_client.ITEM_ENV), ""),
                       "STEP_COPIES_SCRIPT": str(scripts / "copies/copies.py"), "VERIFY_PY": sys.executable}
        result = subprocess.run(["bash", "-c", script, "verify.sh", "--session-dir", str(run), "check"],
                                env=environment, capture_output=True, text=True, timeout=TEST_HANG_GUARD_SECS)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout, "L2469 PHASE")

    def _detached_item_run(self, run: Path, *command: str) -> Path:
        path = Path(self.copy_environment["CONF_DIR"]) / "detached_runs.conf"
        _ = write_config_fixture(path, "live_run_limit=4\n")
        with (mock.patch.dict(os.environ, {admission_client.ITEM_ENV: ""}),
              mock.patch.object(detached_runs, "caller_from_environment",
                                return_value=detached_runs.DirectorCaller("fixture", staff.StaffId(self.owner_id))),
              mock.patch.object(detached_runs, "_retry_failed_slice_stops"),
              mock.patch.object(detached_runs, "_launch_supervisor", return_value=mock.Mock(pid=1)) as launch,
              redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()) as errors):
            self.assertEqual(detached_runs.main(["start", "--session-dir", str(run), "--", *command]), 0,
                             errors.getvalue())
        return cast(Path, launch.call_args.args[0])

    def test_detached_verify_uses_its_explicit_item_before_the_open_phase(self) -> None:
        path = self._detached_item_run(self._open_item_phase(), "bash", "verify.sh", "test", "--item", "L2467")
        saved = cast(dict[str, object], json.loads(path.read_text()))
        self.assertEqual(saved["item"], records.ItemRecord("L2467", "SUBMITTED").payload())

    def test_detached_record_saves_one_item_and_refuses_one_without_its_source(self) -> None:
        path = self._detached_item_run(self._open_item_phase(), "bash", "verify.sh", "test")
        saved = cast(dict[str, object], json.loads(path.read_text()))
        self.assertEqual(saved["item"], records.ItemRecord("L2469", "PHASE").payload())
        self.assertNotIn("item_source", saved)
        saved["item"] = {"item": "L2469"}
        _ = path.write_text(json.dumps(saved))
        with self.assertRaisesRegex(ValueError, "must contain its item and source"):
            _ = waiter_fixture.run_and_finish(path)

    def test_batch_test_selected_only_by_the_second_row_uses_its_item(self) -> None:
        owner = staff.local_snapshot().by_id(staff.StaffId(self.owner_id))
        assert owner is not None
        production = production_doc.Production(self.base / "production.md", "fixture", "main", self.source,
                                               self.base / "production.log", ZoneInfo("UTC"), owner)
        unit = merge_checkpoint.Unit("fixture", self.base / "plan.md", self.source, "main", owner.id)
        first = merge_checkpoint.MergeRequest(
            production, unit, "l2467p1", self.published, merge_checkpoint.CodeCheckpoint(), merge_checkpoint.GitPush(),
            production_doc.NoPromotion(), (), frozenset(), frozenset(), (unit,), self.base, (),
            merge_checkpoint.NoReviewTrial(), "Update the first package.", False, "", "after", 0, 0, "", list_item="L2467")
        second = first._replace(phase="l2468p1", commit=self.head, list_item="L2468")
        requests = (first, second)
        record = merge_checkpoint.BatchResumeRecord(self.base / "batch.json", requests, requests)
        rollback = merge_checkpoint.BatchGateRun(production, self.published, self.head, self.published, record)
        steps = {name: checkpoint_gate.CheckpointTestStep(f"package {name}", ["verify.sh", "test", name], self.source)
                 for name in ("first", "second")}
        paths = {first.commit: ("first",), second.commit: ("second",)}
        observed: list[tuple[str, str]] = []

        def select_steps(_production: production_doc.ProductionDocument, names: tuple[str, ...],
                         _commands: tuple[tuple[str, ...], ...]) -> list[checkpoint_gate.CheckpointTestStep]:
            return [steps[name] for name in names]

        def run(_production: production_doc.ProductionDocument, group: Sequence[checkpoint_gate.CheckpointTestStep],
                *_args: object, run_to_end: bool = False, **_kwargs: object) -> str | tuple[checkpoint_gate.CommandRun, ...]:
            observed.extend((step.label, os.environ[admission_client.ITEM_ENV]) for step in group)
            if run_to_end:
                return tuple(checkpoint_gate.CommandRun(step, merge_bisect.Passed()) for step in group)
            return ", ".join(step.label for step in group)

        with (mock.patch.object(checkpoint_gate, "test_steps", side_effect=select_steps),
              mock.patch.object(checkpoint_gate, "run_test_steps", side_effect=run)):
            log = self.base / "batch.log"
            _ = merge_checkpoint.run_batch_tests(first, tuple(steps), requests, lambda row: paths[row.commit], log, rollback)
            result = merge_checkpoint.run_batch_tests(first, tuple(steps), requests, lambda row: paths[row.commit],
                                                       log, rollback, run_to_end=True)
        self.assertEqual(result.no_verdict, None)
        self.assertEqual(observed, [("package first", "L2467"), ("package second", "L2468")] * 2)

    def test_run_saves_the_item_in_the_remote_assignment(self) -> None:
        revision = self.commit_gate_script("""\
            import os
            from pathlib import Path
            import sys

            payload = Path(os.environ["BUILDLOG_PLACEMENT_FILE"]).read_bytes()
            Path(sys.argv[2]).write_bytes(payload)
        """)
        target = placement.PlacementDestination("ssh", "mac-linux", "fixture-guest", WHOLE_MAC, 1)
        owner = placement.SubmittingOwner("fixture", os.getpid(), "123")
        source = execution_identity.SourceKeyKnown("fixture-source")
        session = NoOwningSession()
        assignment = placement.PlacementAssignment("fixture-episode", "fixture-attempt", target, source,
                                                    owner, session, 1.0)
        profile = records.ProgramProfile("gate", str(self.base), str(self.source),
                                         records.HistoryPeakSizing(1, records.FirstProgramPeak(1), 0.0))
        payload = self.base / "remote-assignment.json"
        command = (sys.executable, "scripts/production/gate.py", "--tests-only", str(payload))
        constraints = placement.PlacementConstraints(source, command, str(self.source), "", session,
                                                     (placement.PlacementCandidate(target),))
        request = wire.PlacementRequest(assignment.episode, owner, assignment.since, profile, constraints)
        item = records.ItemRecord("L2467", "SUBMITTED")

        def assign(candidate: wire.PlacementRequest, *_: object) -> wire.Assignment:
            transferred = wire.parse_request(wire.encode_request(candidate))
            assert isinstance(transferred, wire.PlacementRequest)
            self.assertEqual(transferred.identity.item, item)
            return wire.Assignment(assignment)

        with (mock.patch.object(first_step, "_gate_request", return_value=request),
              mock.patch.object(first_step, "gate_targets", return_value=placement.GateTargets(("mac-linux",), ())),
              mock.patch.object(admission_client, "_control_reply", side_effect=assign) as placed,
              mock.patch.object(admission_client, "cancel_placement", return_value=wire.Ok())):
            result = self.run_cli("--commit", revision, command=command)
        self.assertEqual(result.returncode, 0, result.stderr)
        placed.assert_called_once()
        transferred = wire.read_assignment(payload)
        self.assertEqual(transferred.assignment, assignment)
        self.assertEqual(transferred.item, item)

    def test_run_keeps_a_numbered_copy_with_the_childs_reason(self) -> None:
        reason = "checkout exit is unconfirmed"
        result = self.run_cli(command=(
            "sh", "-euc", 'printf %s "$1" > "$COPIES_KEEP_FILE"', "writer",
            reason,
        ))
        self.assertEqual(result.returncode, 0, result.stderr)
        first = self.gates / "1"
        self.assertEqual(build_folders.build_folder_state(first), "kept")
        self.assertEqual(first.with_name("1.keep").read_text(), reason)
        self.assertIs(build_folders.folder_lease_fields(first)["released"], False)
        listing = self.cli("list")
        self.assertEqual(listing.returncode, 0, listing.stderr)
        row = next(line.split("\t") for line in listing.stdout.splitlines() if str(first) in line)
        self.assertEqual(row[7], "kept")
        with build_folders.folder_removal_lease(first) as lease:
            self.assertIsInstance(lease, build_folders.RefusedRemovalLease)
        location = self.base / "command-location"
        next_run = self.run_cli(command=(
            "sh", "-euc", 'printf %s "$(pwd -P)" > "$1"', "writer",
            str(location),
        ))
        self.assertEqual(next_run.returncode, 0, next_run.stderr)
        self.assertEqual(Path(location.read_text()), self.gates / "2")
        self.assertTrue(first.is_dir())

    def test_run_reuses_a_numbered_copy_when_the_child_leaves_no_reason(self) -> None:
        result = self.run_cli(command=(
            "sh", "-euc",
            'case $COPIES_KEEP_FILE in /*) ;; *) exit 1 ;; esac; test ! -e "$COPIES_KEEP_FILE"; '
            + 'touch "$COPIES_KEEP_FILE"; exit 7',
        ))
        self.assertEqual(result.returncode, 7, result.stderr)
        first = self.gates / "1"
        self.assertEqual(build_folders.build_folder_state(first), "free")
        self.assertFalse(first.with_name("1.keep").exists())
        self.assertIs(build_folders.folder_lease_fields(first)["released"], True)
        location = self.base / "command-location"
        next_run = self.run_cli(command=(
            "sh", "-euc", 'printf %s "$(pwd -P)" > "$1"', "writer",
            str(location),
        ))
        self.assertEqual(next_run.returncode, 0, next_run.stderr)
        self.assertEqual(Path(location.read_text()), first)

    def test_verify_releases_its_source_before_the_remote_step_uses_the_moved_worktree(self) -> None:
        trusted = Path.home() / "rust"
        trusted.mkdir()
        _ = write_config_fixture(Path(os.environ["CONF_DIR"]) / "nix_env.conf", "trusted_home_folders=rust\n")
        storage = self.base / "build/origin/source-store/1"
        storage.mkdir(parents=True)
        _ = self.git(storage, "init", "-qb", "main")
        _ = (storage / "tracked.txt").write_text("Saved source.\n")
        _ = self.git(storage, "add", ".")
        _ = self.git(storage, "commit", "-qm", "Save the source")
        old = trusted / "before"
        moved = trusted / "after"
        _ = self.git(storage, "worktree", "add", "-qb", "before", str(old))
        head = self.git(old, "rev-parse", "HEAD")
        record_path = self.base / "run.json"
        driver = self.base / "copies.py"
        _ = driver.write_text(dedent("""\
            import json
            import os
            import sys
            import time
            from pathlib import Path

            from scripts.copies import copies
            from scripts.lib import process_start

            pid = os.getpid()
            started = process_start.process_start(pid)
            assert isinstance(started, process_start.Started)
            path = Path(os.environ["UNIT_DETACHED_RECORD"])
            path.write_text(json.dumps({
                "run_id": path.stem, "session_dir": str(path.parent), "worker": "copies-test",
                "staff_id": os.environ["BUILDLOG_OWNER_STAFF_ID"], "label": "Verify fixture",
                "log": str(path.with_suffix(".log")), "started_at": time.time(), "pid": os.getppid(),
                "director_dir": "", "done_message_file": "",
                "status": "running", "command_pid": pid, "command_group": os.getpgid(pid),
                "command_started": started.start, "command": [sys.executable, *sys.argv],
            }))
            raise SystemExit(copies.main(sys.argv[1:]))
            """))
        verifier = self.base / "verify.sh"
        _ = verifier.write_text(dedent("""\
            import json
            import os
            import subprocess
            import sys
            from pathlib import Path

            sys.path.insert(0, sys.argv[2])
            from scripts.copies import copies
            from scripts.lib import copy_record, nix_env
            from scripts.mac_test.offload import trusted_linux_source

            print("Snapshot ready", flush=True)
            if sys.stdin.readline() != "continue\\n":
                raise SystemExit(2)
            source = Path(os.environ["COPIES_STEP_SOURCE"])
            tree = subprocess.check_output(["git", "write-tree"], cwd=source, text=True).strip()
            caller = Path(os.environ["COPIES_STEP_REPOSITORY"])
            git_dir = Path(os.environ["COPIES_STEP_GIT_DIR"])
            trust = copies.SshSourceTrust(trusted_linux_source, nix_env.trusted_root, nix_env.registered_worktree)
            with copies.remote_step_source(source, tree, caller, trust, caller_git_dir=git_dir) as checkout:
                saved = copy_record.read_record(checkout / copy_record.RECORD)
                assert isinstance(saved, copy_record.Registered)
                Path(sys.argv[1]).write_text(json.dumps({
                    "snapshot": str(source), "file": (checkout / "tracked.txt").read_text(),
                    "source": saved.fields.get("source_path"), "commit": saved.fields.get("source_commit"),
                }))
            """))
        checkout = Path(copies.__file__).resolve().parents[2]
        output = self.base / "verify-result.json"
        errors = self.base / "verify-errors"
        environment = {**os.environ, "PYTHONPATH": str(checkout), "UNIT_DETACHED_RUN": "1",
                       "UNIT_DETACHED_RECORD": str(record_path), "BUILDLOG_OWNER_STAFF_ID": self.owner_id}
        command = [sys.executable, str(driver), "run", "--repo", str(old), "--commit", "HEAD", "--item", "L2467", "--",
                   sys.executable, str(verifier), str(output), str(checkout)]
        with errors.open("w+") as logs, process_supervisor.launch(command, cwd=old, env=environment, text=True,
                stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=logs) as child:
            assert child.stdout is not None and child.stdin is not None
            output_pipe = cast(TextIO, child.stdout)
            self.assertTrue(select.select([output_pipe], [], [], TEST_HANG_GUARD_SECS)[0],
                            "Verify did not reach its snapshot.")
            self.assertEqual(output_pipe.readline().strip(), "Snapshot ready", errors.read_text())
            with self.subTest(check="source lease"):
                with build_folders.folder_removal_lease(storage, create=True, wait=False) as lease:
                    self.assertIsInstance(lease, build_folders.HeldFolderRemovalLease)
            with self.subTest(check="release record"):
                released = cast(dict[str, object], json.loads(record_path.read_text()))
                self.assertIs(released.get("copies_source_released"), True)
            if sys.platform == "linux":
                cwd = Path(os.readlink(f"/proc/{child.pid}/cwd"))
                self.assertFalse(cwd.is_relative_to(old), cwd)
            _ = self.git(storage, "worktree", "move", str(old), str(moved))
            _ = (moved / "tracked.txt").write_text("Later edit.\n")
            _ = child.stdin.write("continue\n")
            child.stdin.flush()
            _ = child.communicate(timeout=TEST_HANG_GUARD_SECS)
            self.assertEqual(child.returncode, 0, errors.read_text())
        result = cast(dict[str, str], json.loads(output.read_text()))
        self.assertEqual((result["file"], result["source"], result["commit"]), ("Saved source.\n", str(moved), head))
        self.assertNotEqual(Path(result["snapshot"]), moved)

    def test_claude_and_codex_workers_use_their_unit_owner(self) -> None:
        unit = next(row for row in staff.local_snapshot().rows if row.kind == "unit")
        worker = fixture_worker("builds-impl", unit.id)
        for variable in ("CLAUDE_CODE_SESSION_ID", "CODEX_THREAD_ID"):
            with self.subTest(variable=variable), mock.patch.dict(os.environ, {
                "CLAUDE_CODE_SESSION_ID": "", "CODEX_THREAD_ID": "", variable: worker.current_session,
            }):
                if variable == "CODEX_THREAD_ID":
                    self.assertEqual(copies.caller_owner(), str(unit.id))
                    continue
                location = self.base / "command-location"
                result = self.run_cli(command=(
                    "sh", "-euc", """printf '["%s", "%s"]' "$(pwd -P)" "$COPIES_STEP_OWNER" > "$1\"""", "writer",
                    str(location),
                ))
                self.assertEqual(result.returncode, 0, result.stderr)
                folder, owner = cast(list[str], json.loads(location.read_text()))
                self.assertEqual(owner, str(unit.id))
                self.assertEqual(Path(folder), self.gates / "1")
                self.assertEqual(build_folders.build_folder_state(Path(folder)), "free")
                with copies.standing(owner, self.source, copies.CommittedSource(self.head)) as tree:
                    self.assertEqual(self.lease(tree)["unit"], self.gates.name)
                removed = self.cli("remove")
                self.assertEqual(removed.returncode, 0, removed.stderr)
                self.assertEqual(removed.stdout.splitlines(), [f"selected {tree}", f"removed {tree}"])
                self.assertFalse(tree.exists())

        # The user, 11-16: a test or lint run showed as a gate of the base commit's subject.
        for step, merging, purpose in (("integrate", False, "integrate"), ("lint", True, "lint"), ("run", False, "run")):
            with self.subTest(step=step, merging=merging):
                revision = self.git(self.source, "rev-parse", "HEAD")
                _ = self.git(self.source, "commit", "--allow-empty", "-qm", "Later source work")
                merge = copies.MergeRevision(self.git(self.source, "rev-parse", "HEAD")) if merging else copies.NO_MERGE
                with copies.standing(self.owner_id, self.source, copies.CommittedSource(revision), merge=merge, step=step) as tree:
                    lease = self.lease(tree)
                    self.assertEqual(lease["unit"], tree.parent.name)
                    self.assertEqual((lease["work"], lease["purpose"]), (step, purpose))

    def test_a_renamed_unit_uses_its_current_name(self) -> None:
        with copies.standing(self.owner_id, self.source, copies.CommittedSource(self.head)) as original:
            _ = (original / "target/artifact").write_text("warm")
        _ = staff.rename(staff.StaffId(self.owner_id), "renamed")
        with copies.standing(self.owner_id, self.source, copies.CommittedSource(self.head)) as renamed:
            self.assertEqual(renamed, original.parent.with_name("renamed") / "1")
            self.assertEqual((original / "target/artifact").read_text(), "warm")

    def test_distinct_units_use_their_own_first_copy(self) -> None:
        parent = fixture_member("showrunner", name="another-production")
        other = fixture_member("unit", name="other-owner", parent=parent.id)
        with copies.standing(self.owner_id, self.source, copies.CommittedSource(self.head)) as first:
            with copies.standing(str(other.id), self.source, copies.CommittedSource(self.head)) as second:
                self.assertEqual(first, self.gates / "1")
                self.assertEqual(second, self.gates.with_name("other-owner") / "1")
        with copies.standing(str(other.id), self.source, copies.CommittedSource(self.head)) as reused:
            self.assertEqual(reused, second)
            self.assertEqual(self.git(reused, "rev-parse", "HEAD"), self.head)

    def test_a_role_keeps_its_copy_when_a_staff_row_changes_name(self) -> None:
        with copies.standing("toolchain-trial", self.source, copies.CommittedSource(self.head)) as tree:
            _ = (tree / "target/artifact").write_text("role cache")
        _ = staff.rename(staff.StaffId(self.owner_id), "renamed")
        copies.remove_trees(self.owner_id)
        with copies.standing("toolchain-trial", self.source, copies.CommittedSource(self.head)) as reused:
            self.assertEqual(reused, tree)
            self.assertEqual(reused, tree)
            self.assertEqual((reused / "target/artifact").read_text(), "role cache")
        copies.remove_trees("toolchain-trial")
        self.assertTrue(tree.exists())

    def test_missing_staff_row_refuses_run_and_remove_in_one_line(self) -> None:
        with mock.patch.dict(os.environ, {"CLAUDE_CODE_SESSION_ID": "absent", "CODEX_THREAD_ID": ""}):
            for arguments in (("run", "--repo", str(self.source), "--commit", "HEAD", "--item", "L2467", "--", "true"),
                              ("remove",)):
                with self.subTest(arguments=arguments):
                    result = self.cli(*arguments)
                    self.assertEqual(result.returncode, 2, result.stderr)
                    self.assertEqual(result.stderr, "copies: calling session has no staff row or unit owner\n")
                    self.assertFalse(self.gates.exists())

    def verify_admission_source(self, repo: Path) -> tuple[Path, int]:
        """Run a verify command_tree on repo. Give the admitted source and the count of new snapshots."""
        admitted = mock.Mock(spec=first_step.FirstStepAdmission)
        with (mock.patch.object(copies, "requested_source", wraps=copies.requested_source) as freeze,
              mock.patch.object(first_step, "admitted_run", return_value=nullcontext(admitted)) as admit):
            with copies.command_tree(self.owner_id, repo, copies.CommittedSource("HEAD"),
                                     ("bash", "verify.sh", "test", "fixture")) as tree:
                self.assertTrue(tree.is_dir())
        admit.assert_called_once()
        return cast(Path, admit.call_args.args[1]), freeze.call_count

    def test_a_verify_on_a_frozen_snapshot_takes_no_second_snapshot(self) -> None:
        # A second snapshot names the first as its repository. direnv then blocks its .envrc (the cargo-liner bump gate).
        with copies.requested_source(self.source, copies.CommittedSource(self.head), copies.NO_MERGE) as snapshot:
            source, snapshots = self.verify_admission_source(snapshot)
            self.assertEqual(snapshots, 0)
            self.assertEqual(source, snapshot)
            self.assertEqual(copy_record.source_of(source),
                             copy_record.RecordedCopySource(self.source.resolve(), self.head))

    def test_a_verify_on_a_checkout_still_takes_its_own_snapshot(self) -> None:
        source, snapshots = self.verify_admission_source(self.source)
        self.assertEqual(snapshots, 1)
        self.assertNotEqual(source, self.source.resolve())
        self.assertEqual(source.parent.parent, build_folders.build_root())

    def test_free_copy_does_not_resolve_the_queue_name(self) -> None:
        command = ("bash", "-c", "bash /fixture/verify.sh check hana")
        with mock.patch.object(queue_wait, "command_queue_name", wraps=queue_wait.command_queue_name) as resolve:
            with copies.command_tree(self.owner_id, self.source, copies.CommittedSource(self.head), command) as tree:
                self.assertTrue(tree.is_dir())
        resolve.assert_not_called()

    def test_copy_uses_the_requested_tree_if_head_moves_after_lookup(self) -> None:
        incoming = self.incoming()
        requested_tree = self.git(self.source, "rev-parse", f"{incoming}^{{tree}}")
        real_git = copies.git

        def advance_head() -> None:
            _ = self.git(self.source, "update-ref", "HEAD", incoming, self.head)

        def git(repo: Path, *arguments: str, data: bytes | None = None) -> bytes:
            if repo == self.source and arguments[-2:] == ("HEAD^{commit}", "HEAD^{tree}"):
                # Move HEAD between Git's two revision arguments.
                result = real_git(repo, *arguments[:-1], data=data)
                advance_head()
                return result + real_git(repo, *arguments[:-2], "HEAD^{tree}")
            result = real_git(repo, *arguments, data=data)
            if repo == self.source and arguments[:1] == ("log",):
                advance_head()
            return result

        output = self.base / "copy-tree"
        args = copies.CopyArguments()
        args.tree = requested_tree
        args.command = ["sh", "-eu", "-c", 'git rev-parse HEAD^{tree} > "$1"', "copy-command", str(output)]
        with mock.patch.object(copies, "git", side_effect=git):
            self.assertEqual(copies.run_copy_step(self.source, args), 0)
        self.assertEqual(self.git(self.source, "rev-parse", "HEAD"), incoming)
        self.assertEqual(output.read_text().strip(), requested_tree)

    def test_copy_accepts_a_source_that_configures_utf16_log_output(self) -> None:
        _ = self.git(self.source, "config", "i18n.logOutputEncoding", "UTF-16")
        tree = self.git(self.source, "rev-parse", "HEAD^{tree}")
        output = self.base / "copy-head"
        result = self.cli("hold", "--repo", str(self.source), "--tree", tree,
                          "--", "sh", "-eu", "-c",
                          'git rev-parse HEAD > "$1"', "copy-command", str(output))
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(output.read_text().strip(), self.head)

    def lease(self, tree: Path) -> dict[str, object]:
        return cast(dict[str, object], json.loads(tree.with_name(tree.name + ".lease.json").read_text()))

    def snapshot(self, path: Path) -> dict[str, bytes]:
        return {str(entry.relative_to(path)): entry.read_bytes()
                for entry in path.rglob("*") if entry.is_file()}

    def incoming(self) -> str:
        _ = self.git(self.source, "switch", "-qc", "incoming")
        _ = (self.source / "incoming.txt").write_text("merged content\n")
        _ = self.git(self.source, "add", "incoming.txt")
        _ = self.git(self.source, "commit", "-qm", "incoming feature")
        commit = self.git(self.source, "rev-parse", "HEAD")
        _ = self.git(self.source, "switch", "-q", "main")
        return commit

    def forked(self, action: Callable[[], int]) -> subprocess.CompletedProcess[str]:
        """Run the action in a forked child, in place of a new Python with its imports."""
        with ForkChildren() as children:
            return children.start(action).result(TEST_HANG_GUARD_SECS)

    def forked_copies(self, *arguments: str) -> subprocess.CompletedProcess[str]:
        def run_cli() -> int:
            sys.argv = [str(Path(copies.__file__).resolve()), *arguments]
            return copies.main(list(arguments))

        return self.forked(run_cli)

    def fresh_base(self) -> str:
        _ = self.git(self.source, "rm", "Cargo.toml")
        _ = self.git(self.source, "commit", "-qm", "remove the root build manifest")
        return self.git(self.source, "rev-parse", "HEAD")

    def test_fresh_gate_holds_the_commit_and_lock_then_removes_its_task_folder(self) -> None:
        base = self.fresh_base()
        with copies.standing(self.owner_id, self.source, copies.CommittedSource(base)) as tree:
            self.assertEqual(tree, self.gates / '1')
            self.assertEqual(self.git(tree, 'rev-parse', 'HEAD'), base)
            self.assertEqual(build_folders.build_folder_state(tree), 'held')
            self.assertEqual(list(scratch.registered_copy_paths()), [])
            self.assertEqual(self.git(self.source, 'branch', '--show-current'), 'main')
        self.assertTrue(tree.exists())
        self.assertEqual(build_folders.build_folder_state(tree), 'free')

    def test_a_staff_name_with_a_dot_gets_a_valid_fresh_folder(self) -> None:
        base = self.fresh_base()
        _ = staff.rename(staff.StaffId(self.owner_id), 'unit.test')
        with copies.standing(self.owner_id, self.source, copies.CommittedSource(base)) as tree:
            self.assertEqual(tree.name, '1')
            self.assertEqual(self.git(tree, 'rev-parse', 'HEAD'), base)
            self.assertEqual(self.lease(tree)['unit'], tree.parent.name)
            listing = self.cli('list')
            self.assertIn('unit.test', listing.stdout)
        self.assertEqual(build_folders.build_folder_state(tree), 'free')

    def test_fresh_gate_removes_its_folder_after_a_caller_exception(self) -> None:
        base = self.fresh_base()
        failure = ValueError("the gate failed")
        folders: list[Path] = []
        with self.assertRaises(ValueError) as raised:
            with copies.standing(self.owner_id, self.source, copies.CommittedSource(base)) as tree:
                folders.append(tree)
                raise failure
        self.assertIs(raised.exception, failure)
        self.assertTrue(folders[0].exists())
        self.assertEqual(build_folders.build_folder_state(folders[0]), "free")

    def test_fresh_gate_removes_its_folder_after_a_merge_conflict(self) -> None:
        _ = self.fresh_base()
        _ = self.git(self.source, "switch", "-qc", "incoming")
        _ = (self.source / "tracked.txt").write_text("incoming conflict\n")
        _ = self.git(self.source, "commit", "-qam", "incoming conflict")
        _ = self.git(self.source, "switch", "-q", "main")
        _ = (self.source / "tracked.txt").write_text("base conflict\n")
        _ = self.git(self.source, "commit", "-qam", "base conflict")
        base = self.git(self.source, "rev-parse", "HEAD")
        with self.assertRaises(copies.PreparationError):
            with copies.standing(self.owner_id, self.source, copies.CommittedSource(base),
                                 merge=copies.MergeRevision("incoming")):
                self.fail("A conflicting merge must not enter the caller")
        self.assertEqual(list((self.base / "scratch").rglob("checkout")), [])

    def test_fresh_gates_of_one_owner_overlap_without_reusing_a_tree(self) -> None:
        base = self.fresh_base()
        with copies.standing(self.owner_id, self.source, copies.CommittedSource(base)) as first:
            with copies.standing(self.owner_id, self.source, copies.CommittedSource(base)) as second:
                self.assertNotEqual(first, second)
                self.assertTrue(first.exists())
                self.assertTrue(second.exists())
                self.assertTrue(second.is_relative_to(self.gates))
            self.assertTrue(second.exists())
            self.assertTrue(first.exists())
        self.assertTrue(first.exists())

    def test_overlapping_gates_build_in_their_own_leased_caches(self) -> None:
        previous = os.environ.get('CARGO_BUILD_BUILD_DIR')
        with copies.standing(self.owner_id, self.source, copies.CommittedSource('HEAD')) as first:
            first_output = Path(os.environ['CARGO_BUILD_BUILD_DIR'])
            with copies.standing(self.owner_id, self.source, copies.CommittedSource('HEAD')) as second:
                second_output = Path(os.environ['CARGO_BUILD_BUILD_DIR'])
                self.assertNotEqual(first_output, second_output)
                self.assertEqual(first_output, first / "target")
                self.assertEqual(second_output, second / "target")
                for tree in (first, second):
                    self.assertFalse((tree / 'target').is_symlink())
                    self.assertEqual(self.git(tree, 'status', '--porcelain'), '')
                    self.assertEqual(build_folders.build_folder_state(tree), 'held')
            self.assertEqual(os.environ['CARGO_BUILD_BUILD_DIR'], str(first_output))
        self.assertEqual(os.environ.get('CARGO_BUILD_BUILD_DIR'), previous)
        self.assertEqual(build_folders.build_folder_state(first), 'free')
        self.assertEqual(build_folders.build_folder_state(second), 'free')
        # A command inside a build copy inherits that copy's cache; a gate it opens builds in its own copy's cache.
        outer = str(self.base / "cargo" / "outer-copy1")
        with mock.patch.dict(os.environ, {"CARGO_BUILD_BUILD_DIR": outer}):
            with copies.standing(self.owner_id, self.source, copies.CommittedSource('HEAD')) as first:
                self.assertEqual(os.environ['CARGO_BUILD_BUILD_DIR'], str(first / "target"))
            self.assertEqual(os.environ['CARGO_BUILD_BUILD_DIR'], outer)
        for output in (str(self.base / "explicit-output"), "relative-output"):
            with self.subTest(output=output), mock.patch.dict(os.environ, {"CARGO_BUILD_BUILD_DIR": output}):
                with copies.standing(self.owner_id, self.source, copies.CommittedSource('HEAD')) as first:
                    self.assertEqual(os.environ['CARGO_BUILD_BUILD_DIR'], str(first / "target"))
                    with copies.standing(self.owner_id, self.source, copies.CommittedSource('HEAD')) as second:
                        self.assertEqual(os.environ['CARGO_BUILD_BUILD_DIR'], str(second / "target"))
                    self.assertEqual(os.environ['CARGO_BUILD_BUILD_DIR'], str(first / "target"))

    def test_rescued_workspace_retry_removes_unchanged_source_and_keeps_new_edits(self) -> None:
        for changed in (False, True):
            with self.subTest(changed=changed):
                name = f"rescued-retry-{changed}"
                task = f"gate:{name}"
                tree = copies.workspace_path(self.owner_id, self.source, name)
                manifest = self.base / f"{name}.json"
                _ = manifest.write_text(json.dumps({"version": 2, "canonical": str(self.source), "base": self.head,
                    "crates": {"saved": {"checkout": str(tree), "stage": "abandoned"}}}))
                created: dict[Path, os.stat_result] = {}
                with registered_workspace(self.owner_id, self.source, self.head, name=name, branch="worker",
                                      task=task, run_manifest=manifest, on_create=created.__setitem__):
                    _ = (tree / "tracked.txt").write_text("saved dirty workspace\n")
                with (mock.patch.object(copies, "rescue_workspace", wraps=copies.rescue_workspace) as rescue,
                      mock.patch.object(scratch, "remove", side_effect=OSError("stop after intent"))):
                    with self.assertRaisesRegex(copies.CopyError, "stop after intent"):
                        copies.end_workspaces(task, [tree], created=created)
                    rescue.assert_called_once()
                self.assertTrue(scratch.removal_mark(tree).is_file())
                if changed:
                    _ = (tree / "tracked.txt").write_text("new edit after rescue\n")
                with mock.patch.object(copies, "rescue_workspace", side_effect=AssertionError("duplicate rescue")):
                    if changed:
                        with self.assertRaisesRegex((copies.CopyError, scratch.ScratchError), "uncommitted changes"):
                            copies.end_workspaces(task, [tree], created=created)
                    else:
                        copies.end_workspaces(task, [tree], created=created)
                if changed:
                    self.assertEqual((tree / "tracked.txt").read_text(), "new edit after rescue\n")
                    self.assertTrue(scratch.removal_mark(tree).is_file())
                else:
                    self.assertFalse(tree.exists())
                    self.assertFalse(scratch.removal_mark(tree).exists())

    def test_workspace_cleanup_exports_clean_branch_commits_before_deletion(self) -> None:
        run_git = copies.git

        def refuse_export(repo: Path, *arguments: str, data: bytes | None = None) -> bytes:
            if arguments and arguments[0] == "fetch":
                raise copies.CopyError("stash rescue export refused")
            return run_git(repo, *arguments, data=data)

        for source_gone, export_failure in ((False, False), (True, False), (False, True), (True, True)):
            with self.subTest(source_gone=source_gone, export_failure=export_failure):
                source = self.base / f"rescue-source-{source_gone}-{export_failure}"
                _ = self.git(self.base, "clone", "-q", str(self.source), str(source))
                for key in ("user.name", "user.email"):
                    _ = self.git(source, "config", key, self.git(self.source, "config", key))
                name = f"rescue-{source_gone}-{export_failure}"
                task = f"gate:{name}"
                tree = copies.workspace_path(self.owner_id, source, name)
                manifest = self.base / f"{name}.json"
                _ = manifest.write_text(json.dumps({"version": 2, "canonical": str(source), "base": self.head,
                    "crates": {"saved": {"checkout": str(tree), "stage": "abandoned"}}}))
                created: dict[Path, os.stat_result] = {}
                with registered_workspace(self.owner_id, source, self.head, name=name, branch="worker",
                                      task=task, run_manifest=manifest, on_create=created.__setitem__):
                    _ = (tree / "tracked.txt").write_text("unpublished clean commit\n")
                    _ = self.git(tree, "commit", "-qam", "workspace commit")
                    tip = self.git(tree, "rev-parse", "HEAD")
                    _ = self.git(tree, "branch", "saved-work")
                    _ = self.git(tree, "reset", "--hard", self.head)
                    stash_contents = (f"first stashed edit {name}", f"second stashed edit {name}")
                    for content in stash_contents:
                        _ = (tree / "tracked.txt").write_text(content + "\n")
                        _ = self.git(tree, "stash", "push", "-qm", content)
                    stashes = self.git(tree, "reflog", "show", "--format=%H", "refs/stash").splitlines()
                    self.assertEqual(len(stashes), 2)
                    for stash in stashes:
                        self.assertNotEqual(subprocess.run(["git", "-C", str(source), "cat-file", "-e", stash],
                            check=False, capture_output=True).returncode, 0)
                    _ = self.git(tree, "repack", "-a", "-d")
                    (tree / ".git/objects/info/alternates").unlink()
                if source_gone:
                    _ = self.git(tree, "remote", "set-url", "origin", "https://example.invalid/gone.git")
                    shutil.rmtree(source)
                if export_failure:
                    with mock.patch.object(copies, "git", side_effect=refuse_export):
                        with self.assertRaisesRegex(copies.CopyError, "stash rescue export refused"):
                            copies.end_workspaces(task, [tree], created=created)
                    self.assertTrue(tree.exists())
                    self.assertEqual(self.git(tree, "reflog", "show", "--format=%H", "refs/stash").splitlines(), stashes)
                copies.end_workspaces(task, [tree], created=created)
                self.assertFalse(tree.exists())
                root = copy_record.copies_root()
                destination = (root.with_name(root.name + "-rescues.git") if source_gone
                               else copies.copy_source(source))
                refs = self.git(destination, "for-each-ref", "--format=%(refname)", "refs/rescue/").splitlines()
                self.assertTrue(refs)
                self.assertTrue(any(subprocess.run(["git", "-C", str(destination), "merge-base", "--is-ancestor",
                    tip, ref], check=False).returncode == 0 for ref in refs))
                self.assertEqual(self.git(destination, "show", tip + ":tracked.txt"), "unpublished clean commit")
                for stash, content in zip(stashes, reversed(stash_contents), strict=True):
                    self.assertTrue(any(subprocess.run(["git", "-C", str(destination), "merge-base", "--is-ancestor",
                        stash, ref], check=False).returncode == 0 for ref in refs))
                    self.assertEqual(self.git(destination, "show", stash + ":tracked.txt"), content)

    def test_nested_manifest_and_uncommitted_root_manifest_keep_a_fresh_gate(self) -> None:
        _ = self.fresh_base()
        nested = self.source / "scripts/proof_crate"
        nested.mkdir(parents=True)
        _ = (nested / "Cargo.toml").write_text("[workspace]\n")
        _ = self.git(self.source, "add", ".")
        _ = self.git(self.source, "commit", "-qm", "add a nested manifest")
        base = self.git(self.source, "rev-parse", "HEAD")
        _ = (self.source / "Cargo.toml").write_text("[workspace]\n")
        with copies.standing(self.owner_id, self.source, copies.CommittedSource(base)) as tree:
            self.assertTrue(tree.is_relative_to(self.gates))
            self.assertTrue((tree / "scripts/proof_crate/Cargo.toml").exists())
            self.assertFalse((tree / "Cargo.toml").exists())
        self.assertTrue(tree.exists())

    def test_committed_root_manifest_reuses_output_despite_working_file_removal(self) -> None:
        (self.source / "Cargo.toml").unlink()
        with copies.standing(self.owner_id, self.source, copies.CommittedSource(self.head)) as tree:
            output = tree / "target/compiled"
            _ = output.write_text("retained output")
        with copies.standing(self.owner_id, self.source, copies.CommittedSource(self.head)) as reused:
            self.assertEqual(reused, tree)
            self.assertEqual(reused, tree)
            self.assertEqual(output.read_text(), "retained output")
            self.assertEqual((reused / "Cargo.toml").read_text(), "[workspace]\n")

    def test_fresh_gate_applies_working_changes_before_a_merge(self) -> None:
        base = self.fresh_base()
        incoming = self.incoming()
        _ = (self.source / "untracked.txt").write_text("working content\n")
        with copies.standing(self.owner_id, self.source, copies.WorktreeSource(base, self.source),
                             merge=copies.MergeRevision("incoming")) as tree:
            self.assertTrue(tree.is_relative_to(self.gates))
            self.assertEqual(self.git(tree, "rev-parse", "HEAD^2"), incoming)
            self.assertEqual((tree / "incoming.txt").read_text(), "merged content\n")
            self.assertEqual((tree / "untracked.txt").read_text(), "working content\n")
        self.assertTrue(tree.exists())

    def test_fresh_gate_removal_failure_preserves_the_caller_exception(self) -> None:
        base = self.fresh_base()
        failure = ValueError('the gate failed')
        tree = self.gates / '1'
        with self.assertRaises(ValueError) as raised:
            with copies.standing(self.owner_id, self.source, copies.CommittedSource(base)) as held:
                self.assertEqual(held, tree)
                _ = (held / 'target/proof').write_text('keep the output')
                raise failure
        self.assertIs(raised.exception, failure)
        self.assertEqual((tree / 'target/proof').read_text(), 'keep the output')
        self.assertEqual(build_folders.build_folder_state(tree), 'free')

    def test_clone_cli_creates_a_task_owned_checkout_without_a_root_busy_mark(self) -> None:
        arguments = ("clone", str(self.source), "--task", "gate:camera")
        blocked_registry = self.base / "unwritable-registry"
        blocked_registry.touch()
        self.write_config({**self.settings, "remote_registry": str(blocked_registry)})
        with self.subTest(holder="unwritable registry"):
            result = self.cli(*arguments, "--name", "camera")
            self.assertEqual(result.returncode, 0, result.stderr)
        self.write_config(self.settings)
        checkout = Path(result.stdout.strip())
        self.assertTrue(checkout.is_relative_to(self.base / "scratch"))
        self.assertEqual((checkout / "tracked.txt").read_text(), "source HEAD\n")
        self.assertFalse((checkout / scratch.BUSY).exists())
        record = scratch.task_of(checkout)
        assert isinstance(record, copy_record.Registered)
        self.assertEqual(record.task, "gate:camera")
        self.assertIs(record.fields["test_hana_clone"], True)
        self.assertEqual(record.fields["source_path"], str(self.source))
        self.assertEqual(record.fields["source_commit"], self.git(checkout, "rev-parse", "HEAD"))
        self.assertEqual([entry.path for entry in scratch.end("gate:camera")], [checkout])
        self.assertTrue(checkout.is_dir())
        self.assertEqual((self.source / "tracked.txt").read_text(), "source HEAD\n")

        with self.subTest(holder="retired explicit owner"):
            folder = scratch.target("gate:camera", "retired-owner").parent
            before = set(folder.iterdir())
            missing_owner = "00000000-0000-4000-8000-000000000001"
            refused = self.cli(*arguments, "--name", "retired-owner", "--owner", missing_owner)
            self.assertEqual(set(folder.iterdir()), before, refused.stderr)
            self.assertNotEqual(refused.returncode, 0, refused.stdout)
            self.assertIn("copy owner is absent from staff", refused.stderr)

        with self.subTest(holder="implicit Mac clone has a natedev owner"):
            from scripts.agents import remote
            from scripts.production.staff_test_support import private_publication_peer

            row = staff.by_id(staff.StaffId(self.owner_id))
            assert row is not None
            staff_file = Path(os.environ["STAFF_FILE"])
            saved = staff_file.read_bytes()
            with private_publication_peer(self.base):
                _ = staff.set_worktree(row.id, staff.PresentWorktree("natedev", self.source), expected=row.worktree)
            try:
                with mock.patch.object(remote, "local_machine", return_value="mac"):
                    result = self.cli(*arguments, "--name", "peer-owner")
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual((Path(result.stdout.strip()) / "tracked.txt").read_text(), "source HEAD\n")
            finally:
                _ = staff_file.write_bytes(saved)

        for explicit in (True, False):
            with self.subTest(holder="owner disappears during clone", explicit=explicit):
                staff_file = Path(os.environ["STAFF_FILE"])
                saved = staff_file.read_bytes()
                initialize = copies.initialize_git
                created: list[Path] = []

                def retire_during_clone(path: Path, source: Path) -> None:
                    initialize(path, source)
                    created.append(path)
                    _ = staff_file.write_text('{"schema": 2, "rows": []}\n')

                try:
                    with mock.patch.object(copies, "initialize_git", side_effect=retire_during_clone):
                        result = self.cli(*arguments, "--name", "owner-lost",
                                          *(("--owner", self.owner_id) if explicit else ()))
                finally:
                    _ = staff_file.write_bytes(saved)
                (created_path,) = created
                self.assertEqual((created_path / "tracked.txt").read_text(), "source HEAD\n")
                self.assertIsInstance(scratch.task_of(created_path), copy_record.Registered)
                self.assertNotEqual(result.returncode, 0, result.stdout)
                self.assertIn("copy owner is absent from staff", result.stderr)
                self.assertIn(f"localhost:{created_path}", result.stderr)

        dashless = self.owner_id.replace("-", "")
        partly_dashed = self.owner_id.replace("-", "", 1)
        for maker_owner, caller_owner in ((self.owner_id, dashless), (dashless, self.owner_id),
                                          (partly_dashed, self.owner_id), (partly_dashed, partly_dashed)):
            with self.subTest(maker=maker_owner, caller=caller_owner), \
                    tempfile.TemporaryDirectory(prefix="clone-spelling-", dir=checkout.parent) as directory, \
                    mock.patch.dict(os.environ, {copy_record.ROOT_ENV: directory}):
                with self.clone_lease_fixture(Path(directory), maker_owner, "fixture", [], second=False) as (maker, trees):
                    assert maker.stdin is not None
                    maker.stdin.close()
                    self.assertEqual(maker.wait(timeout=TEST_HANG_GUARD_SECS), 0)
                    result = self.cli(*arguments, "--name", "new-clone", "--owner", caller_owner)
                    self.assertNotEqual(result.returncode, 0, result.stdout)
                    self.assertIn("The holder ended for these clones.", result.stderr)
                    self.assertIn(str(trees[0]), result.stderr)

        for holder in ("gone", "implicit owner", "live", "registration exited", "another owner",
                       "another host", "reused", "unreadable", "malformed start", "replaced clone",
                       "protected checkout", "wrong clone path", "invalid repository", "same owner replacement",
                       "unusual start", "session command", "lease after setup", "implicit lease after setup"):
            with self.subTest(holder=holder), tempfile.TemporaryDirectory(prefix="lease case ",
                                                                         dir=checkout.parent) as directory, \
                    mock.patch.dict(os.environ, {copy_record.ROOT_ENV: directory}), ExitStack() as scope:
                root = Path(directory)
                self.write_config({**self.settings, "remote_registry": str(root / "mirrors")})
                owner = "another-owner" if holder == "another owner" else self.owner_id
                saved_session = "--flag-like" if holder == "session command" else "fixture"
                parent = root
                setup: list[Path] = []
                if holder == "session command":
                    session_root = root / "sessions"
                    parent = session_root / "clone maker"
                    parent.mkdir(parents=True)
                    _ = cast(object, scope.enter_context(mock.patch.dict(os.environ, {session_folder.ROOT_ENV: str(session_root)})))
                if holder in ("lease after setup", "implicit lease after setup"):
                    owner_options = ("--owner", owner) if holder == "lease after setup" else ()
                    result = self.cli(*arguments, "--name", "previous", "--repository", "origin",
                                      "--session", saved_session, *owner_options)
                    self.assertEqual(result.returncode, 0, result.stderr)
                    completed = Path(result.stdout.strip())
                    self.assertEqual((completed / "tracked.txt").read_text(), "source HEAD\n")
                    setup.append(completed)
                with self.clone_lease_fixture(parent, owner, saved_session, setup, second=holder == "gone") as (maker, existing):
                    assert maker.stdin is not None
                    if holder not in ("live", "registration exited"):
                        maker.stdin.close()
                        self.assertEqual(maker.wait(timeout=TEST_HANG_GUARD_SECS), 0)
                    tree = existing[0]
                    if holder in ("registration exited", "protected checkout", "wrong clone path", "malformed start",
                                  "invalid repository", "another host", "same owner replacement"):
                        # The registrar runs separately from the folder lease holder.
                        register = ("register-remote", "--host", "localhost", "--path", str(tree), "--owner", owner,
                                    "--repository", "origin", "--session", "fixture")
                        if holder == "registration exited":
                            # This holder starts the real command line; the others fork the same CLI.
                            registration = subprocess.run([sys.executable, str(Path(copies.__file__).resolve()),
                                *register], text=True, capture_output=True, check=False, timeout=TEST_HANG_GUARD_SECS)
                        else:
                            registration = self.forked_copies(*register)
                        self.assertEqual(registration.returncode, 0, registration.stderr)
                    if holder in ("reused", "unreadable", "malformed start", "unusual start"):
                        fields = copies.clone_lease_fields(tree)
                        if holder == "unreadable":
                            fields["pid"] = "unknown"
                        elif holder == "malformed start":
                            fields.update(pid=os.getpid(), process_start="bad identity")
                        elif holder == "unusual start":
                            current = process_start.process_start(os.getpid())
                            assert isinstance(current, process_start.Started)
                            fields.update(pid=os.getpid(), process_start=(
                                "0" + current.start if os.uname().sysname == "Linux" else "Sun Feb 31 22:00:00 2020"))
                        else:
                            fields.update(pid=os.getpid(), process_start=(
                                "0" if os.uname().sysname == "Linux" else "Wed Nov  4 22:00:00 2020"))
                        _ = build_folders.lease_path(tree).write_text(json.dumps(fields))
                    elif holder in ("another host", "invalid repository"):
                        path = remote_copy_records.remote_record_path(remote_copy_records.RemoteMirror(owner, copies.SelectedRepository("origin"),
                                                                           "localhost", str(tree), saved_session))
                        fields = cast(dict[str, object], json.loads(path.read_text()))
                        if holder == "another host":
                            fields["host"] = "other-host"
                        else:
                            del fields["repo"]
                        _ = path.write_text(json.dumps(fields))
                    elif holder == "replaced clone":
                        copies.mark_mirror(tree, "another-owner", "origin", "fixture")
                    elif holder == "same owner replacement":
                        copies.mark_mirror(tree, owner, "origin", "replacement")
                        copies.register_scratch_clone(tree, copies.CloneSource.UNAPPROVED,
                                                     owner=owner, repository="origin", session="replacement")
                    elif holder == "wrong clone path":
                        _ = scratch.update_record(tree, lambda current: {
                            **(current.fields if isinstance(current, copy_record.Registered) else {}),
                            "clone_path": str(root / "different clone"),
                        })

                    if holder in ("gone", "implicit owner", "reused", "session command", "lease after setup",
                                  "implicit lease after setup"):
                        before = sorted(root.rglob("*"))
                        contents = self.snapshot(root)
                        owner_options = () if holder in ("implicit owner", "implicit lease after setup") else ("--owner", self.owner_id)
                        result = self.cli(*arguments, "--name", "camera", *owner_options)
                        self.assertNotEqual(result.returncode, 0)
                        self.assertEqual(result.stdout, "")
                        lines = result.stderr.splitlines()
                        self.assertEqual(lines[1:1 + len(existing)], [str(path) for path in existing])
                        self.assertEqual(lines[1 + len(existing)], "Run one removal command per path.")
                        commands = [shlex.split(line) for line in lines[2 + len(existing):]]
                        session_options = ([f"--session={saved_session}"] if holder == "session command"
                                           else ["--session", saved_session])
                        self.assertEqual(commands, [[
                            "~/.claude/scripts/lib/py", "~/.claude/scripts/copies/copies.py", "mirror-remove",
                            "--path", str(path), "--owner", self.owner_id, "--repository", "origin",
                            *session_options, "--host", "localhost",
                        ] for path in existing])
                        for path, command in zip(existing, commands, strict=True):
                            removal = copies.parse_copy_arguments(command[2:])
                            self.assertEqual((removal.action, removal.path, removal.owner, removal.repository,
                                              removal.session, removal.host),
                                             ("mirror-remove", str(path), self.owner_id, "origin", saved_session, "localhost"))
                        self.assertEqual(sorted(root.rglob("*")), before)
                        self.assertEqual(self.snapshot(root), contents)
                    else:
                        # The name check runs after the guard and before Git creates another clone.
                        options = [*arguments, "--name", "invalid/name"]
                        result = invoke_cli(copies, lambda: copies.main(options), options, dict(os.environ),
                                            tree if holder == "protected checkout" else self.base)
                        self.assertIn("a name is letters, digits, - and _", result.stderr)

    @contextmanager
    def clone_lease_fixture(self, root: Path, owner: str, session: str, setup: list[Path], *, second: bool
                            ) -> Generator[tuple[LeaseMaker, list[Path]]]:
        """Hold real folder leases until the fixture closes the maker's input."""
        names = tuple(map(str, setup)) if setup else ("old-clone-1", "old-clone-2") if second else ("old-clone",)
        ready_read, ready_write = os.pipe()
        release_read, release_write = os.pipe()
        with ForkChildren() as children, os.fdopen(ready_read, encoding="utf-8") as output, \
                os.fdopen(release_write, "w", encoding="utf-8") as release:
            try:
                # A forked maker has its own pid and start time, and needs no new Python with its imports.
                child = children.start(lambda: hold_clone_leases(root, owner, session, names, ready_write, release_read),
                                       close_fds=(ready_read, release_write), pass_fds=(ready_write, release_read))
            finally:
                os.close(ready_write)
                os.close(release_read)
            maker = LeaseMaker(child, release, output)
            assert maker.stdout is not None and maker.stdin is not None
            self.assertTrue(select.select([output], [], [], TEST_HANG_GUARD_SECS)[0],
                            "The maker did not report the leases.")
            line = output.readline()
            self.assertTrue(line, "The maker exited before it reported the leases.")
            paths = [Path(path) for path in cast(list[str], json.loads(line))]
            try:
                yield maker, paths
            finally:
                if not maker.stdin.closed:
                    maker.stdin.close()
                    self.assertEqual(maker.wait(timeout=TEST_HANG_GUARD_SECS), 0)

    def test_owner_remove_uses_the_local_clone_marker_and_lease(self) -> None:
        remove_cases = ("no registry", "no task record", "ended lease holder")
        for case in (*remove_cases, "another owner", "live lease", "live claim", "uncommitted changes",
                     "registered outside scope"):
            with self.subTest(case=case):
                session_root = self.base / case
                session = session_root / "caller"
                session.mkdir(parents=True)
                with (mock.patch.dict(os.environ, {session_folder.ROOT_ENV: str(session_root)}),
                      mock.patch.object(session_folder, "caller_folder", return_value=session)):
                    tree = copies.clone(self.source, "gate:old-clone", owner=self.owner_id, repository="hana",
                                        session="fixture", register_mirror=case == "registered outside scope")
                if case in ("no task record", "uncommitted changes"):
                    (tree / copy_record.RECORD).unlink()
                if case == "uncommitted changes":
                    _ = (tree / "tracked.txt").write_text("keep this edit\n")
                if case == "another owner":
                    copies.mark_mirror(tree, "other-owner", "hana", "fixture")
                lease = build_folders.lease_path(tree)
                if case in ("ended lease holder", "live lease"):
                    fields = copies.clone_lease_fields(tree)
                    if case == "ended lease holder":
                        with subprocess.Popen(["true"]) as holder:
                            self.assertEqual(holder.wait(timeout=TEST_HANG_GUARD_SECS), 0)
                        pid = holder.pid
                    else:
                        pid = os.getpid()
                    _ = lease.write_text(json.dumps({**fields, "released": False, "pid": pid}))
                claims = frozenset({"hana"}) if case == "live claim" else frozenset[str]()
                with (mock.patch.dict(os.environ, {session_folder.ROOT_ENV: str(session_root)}),
                      mock.patch.object(floor_claims, "read_claims", return_value=floor_claims.ClaimSnapshot(claims))):
                    options = ("--repo", str(self.source)) if case == "registered outside scope" else ()
                    result = self.cli("remove", *options)
                if case in remove_cases:
                    self.assertEqual(result.returncode, 0, result.stderr)
                    self.assertEqual(result.stdout.splitlines(), [f"selected {tree}", f"removed {tree}"])
                    self.assertFalse(tree.exists())
                    self.assertFalse(lease.exists())
                    self.assertFalse(tree.with_name(tree.name + ".lock").exists())
                    self.assertEqual(copies.owned_remote_mirrors(self.owner_id), [])
                elif case == "registered outside scope":
                    self.assertEqual(result.returncode, 0, result.stderr)
                    self.assertEqual(result.stdout.splitlines(), [
                        "No copies selected. Use copies.py remove --copy PATH to request a specific copy.",
                    ])
                    self.assertTrue(tree.is_dir())
                    self.assertTrue(lease.is_file())
                    mirror, = copies.owned_remote_mirrors(self.owner_id)
                    self.assertEqual(mirror.path, str(tree))
                else:
                    self.assertTrue(tree.is_dir())
                    self.assertNotEqual(result.returncode, 0)
                    line, = result.stderr.splitlines()
                    self.assertIn(str(tree), line)
                    reason = {"another owner": "another owner", "live lease": "lease holder",
                              "live claim": "busy", "uncommitted changes": "uncommitted changes"}[case]
                    self.assertIn(reason, line)

    def test_task_end_during_clone_setup_keeps_completion_fields(self) -> None:
        task = "gate:clone-setup"
        ended = time.time()
        initialize = copies.initialize_git

        def end_during_setup(path: Path, source: Path) -> None:
            self.assertEqual([entry.path for entry in scratch.end(task, now=ended)], [path])
            self.assertTrue(path.is_dir())
            initialize(path, source)

        with mock.patch.object(copies, "initialize_git", side_effect=end_during_setup):
            checkout = copies.clone(self.source, task)
        record = scratch.task_of(checkout)
        assert isinstance(record, copy_record.Registered)
        self.assertEqual(record.fields.get("ended"), ended)
        self.assertEqual(record.fields.get("ended_task"), task)
        self.assertIs(record.fields["test_hana_clone"], True)
        self.assertEqual(record.fields["source_path"], str(self.source))
        self.assertEqual(record.fields["source_commit"], self.head)

    def test_ssh_copy_preserves_the_validated_caller_anchor(self) -> None:
        trusted = Path.home() / "rust"
        trusted.mkdir()
        config = Path(os.environ["CONF_DIR"]) / "nix_env.conf"
        _ = write_config_fixture(config, "trusted_home_folders=rust\n")
        binaries = self.base / "bin"
        binaries.mkdir()
        direnv = binaries / "direnv"
        _ = direnv.write_text("#!/bin/sh\nexit 1\n")
        direnv.chmod(0o755)
        fixture_path = str(binaries) + os.pathsep + os.environ["PATH"]

        plain = trusted / "plain"
        _ = self.git(self.source, "clone", "-q", str(self.source), str(plain))
        repository = trusted / "repository"
        _ = self.git(plain, "clone", "-q", str(plain), str(repository))
        for checkout in (repository, self.source):
            _ = (checkout / ".envrc").write_text("export FIXTURE_ENVRC=1\n")
            _ = self.git(checkout, "add", ".envrc")
            _ = self.git(checkout, "commit", "-qm", "Add the approved envrc")
        approved_commit = self.git(repository, "rev-parse", "HEAD")

        outside = self.base / "linked-outside"
        _ = self.git(repository, "worktree", "add", "-q", "--detach", str(outside))
        inside = trusted / "linked-inside"
        _ = self.git(self.source, "worktree", "add", "-q", "--detach", str(inside))
        task_clone = copies.clone(repository, "gate:ssh-envrc")
        _ = self.git(task_clone, "commit", "--allow-empty", "-qm", "Advance the task clone")
        self.assertNotEqual(self.git(task_clone, "rev-parse", "HEAD"), approved_commit)
        readable = copies.clone(plain, "gate:ssh-readable")
        invalid = copies.clone(plain, "gate:ssh-invalid-anchor")
        _ = scratch.update_record(invalid, lambda record: {
            **(record.fields if isinstance(record, copy_record.Registered) else {}),
            "generated_source": True, "source_commit": "f" * len(self.head),
        })
        for caller in (readable, invalid):
            record_path = copy_record.record_path(caller)
            assert record_path is not None
            self.assertIsInstance(copy_record.read_record(record_path), copy_record.Registered)

        cases = (
            ("trusted-envrc", repository, True, str(repository), approved_commit),
            ("linked-outside", outside, True, str(repository), approved_commit),
            ("linked-inside", inside, True, str(inside), self.git(inside, "rev-parse", "HEAD")),
            ("task-clone", task_clone, True, str(repository), approved_commit),
            ("trusted-no-envrc", plain, True, str(plain), self.head),
            ("untrusted-readable-record", readable, False, None, None),
            ("approved-with-invalid-anchor", invalid, True, None, None),
        )
        for name, caller, caller_approved, anchor_path, anchor_commit in cases:
            with self.subTest(caller=name), mock.patch.dict(os.environ, {"PATH": fixture_path}):
                self.assertEqual(offload.trusted_linux_source(caller), caller_approved)
                with copies.requested_source(caller, copies.CommittedSource("HEAD"), copies.NO_MERGE) as source:
                    _ = (source / "tracked.txt").write_text("the admitted change\n")
                    tree = copies.staged_tree(source, include_worktree=True)
                    with copies.remote_step_source(source, tree, caller, SSH_SOURCE_TRUST) as checkout:
                        self.assertEqual((checkout / "tracked.txt").read_text(), "the admitted change\n")
                        approved = anchor_path is not None
                        self.assertEqual(offload.trusted_linux_source(checkout), approved,
                                         "SSH copy approval differs from its validated anchor")
                        record = copy_record.read_record(checkout / copy_record.RECORD)
                        assert isinstance(record, copy_record.Registered)
                        self.assertEqual(record.fields.get("source_path"), anchor_path)
                        self.assertEqual(record.fields.get("source_commit"), anchor_commit)
                        self.assertEqual("generated_source" in record.fields, approved)

    def test_ssh_copy_checks_envrc_against_the_prepared_merge(self) -> None:
        trusted = Path.home() / "rust"
        trusted.mkdir()
        _ = write_config_fixture(Path(os.environ["CONF_DIR"]) / "nix_env.conf", "trusted_home_folders=rust\n")
        binaries = self.base / "bin"
        binaries.mkdir()
        direnv = binaries / "direnv"
        _ = direnv.write_text("#!/bin/sh\nexit 1\n")
        direnv.chmod(0o755)
        fixture_path = str(binaries) + os.pathsep + os.environ["PATH"]
        initial = "export FIRST=0\n# Keep the two edits separate.\n\n# More settings.\n\nexport LAST=0\n"
        incoming_envrc = initial.replace("LAST=0", "LAST=1")

        for name in ("incoming-envrc", "three-way-envrc", "stale-origin-envrc", "task-clone-envrc",
                     "worktree-envrc", "staged-envrc", "worktree-with-committed-envrc"):
            with self.subTest(merge=name), mock.patch.dict(os.environ, {"PATH": fixture_path}):
                repository = trusted / name
                _ = self.git(self.source, "clone", "-q", str(self.source), str(repository))
                _ = (repository / ".envrc").write_text(initial)
                _ = self.git(repository, "add", ".envrc")
                _ = self.git(repository, "commit", "-qm", "Add the envrc")
                base = self.git(repository, "rev-parse", "HEAD")
                stale = name == "stale-origin-envrc"
                publisher = repository
                if stale:
                    upstream = self.base / "upstream.git"
                    publisher = self.base / "publisher"
                    _ = self.git(repository, "clone", "-q", "--bare", str(repository), str(upstream))
                    _ = self.git(repository, "remote", "set-url", "origin", str(upstream))
                    _ = self.git(repository, "clone", "-q", str(upstream), str(publisher))
                    _ = self.git(repository, "update-ref", "refs/remotes/origin/incoming", base)

                _ = self.git(publisher, "switch", "-qc", "incoming")
                staged = name == "staged-envrc"
                worktree = name == "worktree-with-committed-envrc"
                edited = name == "worktree-envrc" or staged
                expected = incoming_envrc
                if edited:
                    _ = (publisher / "merged.txt").write_text("merge without an envrc change\n")
                    _ = self.git(publisher, "add", "merged.txt")
                    expected = initial.replace("LAST=0", "LAST=2")
                else:
                    _ = (publisher / ".envrc").write_text(incoming_envrc)
                    _ = self.git(publisher, "add", ".envrc")
                _ = self.git(publisher, "commit", "-qm", "Prepare the incoming change")
                incoming = self.git(publisher, "rev-parse", "HEAD")
                _ = self.git(publisher, "switch", "-q", "main")
                revision = "incoming"
                if stale:
                    _ = self.git(publisher, "push", "-q", "origin", "incoming")
                    with self.assertRaises(copies.GitExit):
                        _ = copies.commit_at(repository, incoming)
                    revision = "origin/incoming"
                if name == "three-way-envrc":
                    local_envrc = initial.replace("FIRST=0", "FIRST=1")
                    _ = (repository / ".envrc").write_text(local_envrc)
                    _ = self.git(repository, "commit", "-qam", "Change the first setting")
                    expected = incoming_envrc.replace("FIRST=0", "FIRST=1")

                caller = repository
                if name == "task-clone-envrc":
                    caller = copies.clone(repository, "gate:ssh-merge-envrc")
                    _ = self.git(caller, "commit", "--allow-empty", "-qm", "Advance the task clone")
                    _ = self.git(caller, "update-ref", "refs/heads/incoming", incoming)
                policy: copies.SourcePolicy = copies.CommittedSource("HEAD")
                merge: copies.MergePolicy = copies.MergeRevision(revision)
                if edited:
                    _ = (caller / ".envrc").write_text(expected)
                    if staged:
                        _ = self.git(caller, "add", ".envrc")
                        policy = copies.StagedSource(copies.staged_tree(caller))
                        merge = copies.NO_MERGE
                    else:
                        policy = copies.WorktreeSource("HEAD", caller)
                if worktree:
                    _ = (caller / "tracked.txt").write_text("uncommitted worktree bytes\n")
                    policy = copies.WorktreeSource("HEAD", caller)
                self.assertTrue(offload.trusted_linux_source(caller))

                before: dict[Path, tuple[str, bytes]] = {}
                for watched in dict.fromkeys((caller, repository)):
                    fetch_head = Path(self.git(watched, "rev-parse", "--path-format=absolute", "--git-path", "FETCH_HEAD"))
                    _ = fetch_head.write_bytes(b"keep the existing FETCH_HEAD\n")
                    before[fetch_head] = self.git(watched, "for-each-ref"), fetch_head.read_bytes()
                with copies.requested_source(caller, policy, merge) as source:
                    prepared = self.git(source, "rev-parse", "HEAD")
                    if not staged:
                        self.assertEqual(self.git(source, "rev-parse", "HEAD^2"), incoming)
                    self.assertEqual((source / ".envrc").read_text(), expected)
                    _ = (source / "tracked.txt").write_text("change after snapshot preparation\n")
                    tree = copies.staged_tree(source, include_worktree=True)
                    with copies.remote_step_source(source, tree, caller, SSH_SOURCE_TRUST) as checkout:
                        self.assertEqual((checkout / ".envrc").read_text(), expected)
                        self.assertEqual(offload.trusted_linux_source(checkout), not edited,
                                         "SSH envrc approval differs from the prepared merge")
                        record = copy_record.read_record(checkout / copy_record.RECORD)
                        assert isinstance(record, copy_record.Registered)
                        self.assertIs(record.fields.get("generated_source"), True)
                        if edited:
                            self.assertNotIn("source_commit", record.fields)
                            self.assertNotIn("source_path", record.fields)
                        else:
                            self.assertEqual(record.fields["source_path"], str(repository))
                            reference = record.fields["source_commit"]
                            assert isinstance(reference, str)
                            self.assertEqual(copies.commit_at(repository, reference), reference)
                            if worktree:
                                self.assertNotEqual(reference, prepared)
                                self.assertEqual(self.git(repository, "show", f"{reference}:tracked.txt"),
                                                 self.git(repository, "show", "HEAD:tracked.txt"))
                                self.assertEqual(self.git(repository, "rev-parse", f"{reference}^2"), incoming)
                            else:
                                self.assertEqual(reference, prepared)
                for watched in dict.fromkeys((caller, repository)):
                    fetch_head = Path(self.git(watched, "rev-parse", "--path-format=absolute", "--git-path", "FETCH_HEAD"))
                    self.assertEqual((self.git(watched, "for-each-ref"), fetch_head.read_bytes()), before[fetch_head])

    def test_clone_git_child_keeps_both_destination_locks_after_parent_death(self) -> None:
        task = "gate:orphan-clone"
        child = """import os, sys
ready, release, *locks = map(int, sys.argv[2:])
os.write(ready, os.fsencode(sys.argv[1]) + b'\\n')
os.read(release, 1)
for lock in locks:
    os.close(lock)
"""
        maker = """import subprocess, sys
from pathlib import Path
from unittest.mock import patch
from scripts.copies import copies

source, task, child, ready, release = sys.argv[1:]
run = subprocess.run
ready, release = int(ready), int(release)

def pause_clone(arguments, **options):
    if arguments[0] != 'git' or arguments[5:8] != ['-C', source, 'clone']:
        return run(arguments, **options)
    locks = options['pass_fds']
    options['pass_fds'] = (*locks, ready, release)
    destination = Path(arguments[-1]).parent
    return run([sys.executable, '-c', child, str(destination), str(ready), str(release), *map(str, locks)], **options)

with patch.object(subprocess, 'run', pause_clone):
    copies.clone(Path(source), task, 'orphan')
"""
        with ExitStack() as pipes:
            ready_read, ready_write = os.pipe()
            ready = pipes.enter_context(os.fdopen(ready_read, "r", encoding="utf-8"))
            ready_writer = pipes.enter_context(os.fdopen(ready_write, "wb"))
            release_read, release_write = os.pipe()
            release_reader = pipes.enter_context(os.fdopen(release_read, "rb"))
            release = pipes.enter_context(os.fdopen(release_write, "wb"))
            process = pipes.enter_context(subprocess.Popen(
                [sys.executable, "-c", maker, str(self.source), task, child, str(ready_write), str(release_read)],
                env={**os.environ, session_folder.ROOT_ENV: str(self.base / "session")},
                pass_fds=(ready_write, release_read), stderr=subprocess.PIPE))
            ready_writer.close()
            release_reader.close()
            try:
                self.assertTrue(select.select([ready], [], [], TEST_HANG_GUARD_SECS)[0], "Git did not start")
                line = ready.readline().strip()
                if not line:
                    _, error = process.communicate(timeout=TEST_HANG_GUARD_SECS)
                    self.fail(f"The clone maker exited before Git started: {error.decode(errors='replace')}")
                checkout = Path(line)
                self.assertTrue(checkout.is_relative_to(self.base / "scratch"))
                process.kill()
                _ = process.wait(timeout=TEST_HANG_GUARD_SECS)
                self.assertEqual(build_folders.build_folder_state(checkout), "held")
                with scratch.busy_path(checkout).open("rb") as other, self.assertRaises(BlockingIOError):
                    fcntl.flock(other, fcntl.LOCK_EX | fcntl.LOCK_NB)
                result = scratch.remove_task_copy(checkout, task, time.time())
                self.assertEqual(result, scratch.KeptFolder(checkout, scratch.BUSY_REASON))
                self.assertTrue(checkout.is_dir())
                release.close()
                self.assertTrue(select.select([ready], [], [], TEST_HANG_GUARD_SECS)[0], "Git did not exit")
                self.assertEqual(ready.read(), "")
                self.assertTrue(scratch.end_copy(checkout, task, time.time()))
                self.assertFalse(checkout.exists())
            finally:
                release.close()
                if process.poll() is None:
                    process.kill()
                    _ = process.wait(timeout=TEST_HANG_GUARD_SECS)

    def test_removal_retry_claims_a_missing_busy_mark_and_refuses_a_linked_checkout(self) -> None:
        task = "gate:retry-source"
        clone = copies.clone(self.source, task, "source")
        with mock.patch.object(scratch, "remove", side_effect=OSError("stop after removal intent")):
            with self.assertRaisesRegex(OSError, "stop after removal intent"):
                _ = scratch.remove_task_copy(clone, task, time.time())
        self.assertTrue(scratch.removal_mark(clone).is_file())
        busy = scratch.busy_path(clone)
        busy.unlink()
        destination = self.base / "late-worktree"
        request = build_folders.LinkedEditableRepository(destination, clone,
                                                         build_folders.NewWorktreeBranch("late", self.head))
        with self.assertRaisesRegex(BlockingIOError, "source removal has already started"):
            _ = build_folders.create_build_folder(request)
        self.assertFalse(destination.exists())
        self.assertEqual(self.git(clone, "branch", "--list", "late"), "")

        work = clone / "new-work" / scratch.BUSY
        work.parent.mkdir()
        _ = work.write_text("Keep this file")
        kept = scratch.remove_task_copy(clone, task, time.time())
        self.assertIsInstance(kept, scratch.KeptFolder)
        self.assertEqual(work.read_text(), "Keep this file")
        work.unlink()
        work.parent.rmdir()
        busy.unlink(missing_ok=True)

        remove = scratch.remove

        original = clone.stat()

        def check_retry(path: Path) -> None:
            self.assertTrue(os.path.samestat(path.stat(), original))
            with (path / busy.relative_to(clone)).open("rb") as other, self.assertRaises(BlockingIOError):
                fcntl.flock(other, fcntl.LOCK_SH | fcntl.LOCK_NB)
            with self.assertRaises(BlockingIOError):
                _ = build_folders.create_build_folder(request)
            remove(path)

        with mock.patch.object(scratch, "remove", side_effect=check_retry):
            self.assertTrue(scratch.end_copy(clone, task, time.time()))
        self.assertFalse(scratch.removal_mark(clone).exists())
        self.assertFalse(destination.exists())

    def clone_trust_files(self, trusted_homes: tuple[int, ...] = (0, 1, 2)) -> tuple[Path, ...]:
        home = Path.home()
        (home / ".claude").mkdir(exist_ok=True)
        paths = [home / ".claude.json"]
        for number in (1, 2):
            account = home / f".claude{number}"
            account.mkdir(exist_ok=True)
            paths.append(account / ".claude.json")
        for index, path in enumerate(paths):
            _ = path.write_text(json.dumps({"keep": [1, 2], "projects": {
                str(self.source.resolve()): {"hasTrustDialogAccepted": index in trusted_homes, "keep": "source"},
                "/other": {"hasTrustDialogAccepted": False, "keep": [index, {"nested": True}]},
            }}))
            path.chmod(0o640)
        return tuple(paths)

    def trust_projects(self, path: Path) -> dict[str, dict[str, object]]:
        return cast(dict[str, dict[str, object]], accounts.read_json_object(path)["projects"])

    def assert_clone_trust(self, checkout: Path, paths: tuple[Path, ...]) -> None:
        key = str(checkout.resolve())
        record = scratch.task_of(checkout)
        assert isinstance(record, copy_record.Registered)
        self.assertEqual(record.fields["claude_trust_folder"], key)
        for path in paths:
            self.assertEqual(self.trust_projects(path)[key], {"hasTrustDialogAccepted": True})

    def test_clone_inherits_trust_in_every_home_and_preserves_other_values(self) -> None:
        paths = self.clone_trust_files()
        before = {path: accounts.read_json_object(path) for path in paths}
        checkout = copies.clone(self.source, "gate:trusted")
        self.assert_clone_trust(checkout, paths)
        for path in paths:
            after = accounts.read_json_object(path)
            projects = self.trust_projects(path)
            del projects[str(checkout.resolve())]
            self.assertEqual(projects, before[path]["projects"])
            self.assertEqual(after["keep"], before[path]["keep"])
            self.assertEqual(path.stat().st_mode & 0o777, 0o640)

    def test_clone_trusted_in_only_one_home_gains_trust_in_every_home(self) -> None:
        for index in range(3):
            with self.subTest(home=index):
                paths = self.clone_trust_files((index,))
                checkout = copies.clone(self.source, f"gate:trusted-{index}")
                self.assert_clone_trust(checkout, paths)

    def test_clone_of_an_untrusted_source_changes_no_account_file(self) -> None:
        paths = self.clone_trust_files(())
        before = {path: path.read_bytes() for path in paths}
        checkout = copies.clone(self.source, "gate:untrusted")
        record = scratch.task_of(checkout)
        assert isinstance(record, copy_record.Registered)
        self.assertNotIn("claude_trust_folder", record.fields)
        self.assertEqual({path: path.read_bytes() for path in paths}, before)

    def test_clone_uses_the_main_checkout_trust_for_a_linked_source(self) -> None:
        paths = self.clone_trust_files((2,))
        linked = self.base / "linked-source"
        _ = self.git(self.source, "worktree", "add", "--detach", str(linked), "HEAD")
        checkout = copies.clone(linked, "gate:linked-trust")
        self.assert_clone_trust(checkout, paths)

    def test_clone_skips_a_home_without_a_trust_file(self) -> None:
        paths = self.clone_trust_files((0,))
        paths[2].unlink()
        errors = io.StringIO()
        with redirect_stderr(errors):
            checkout = copies.clone(self.source, "gate:missing-trust")
        self.assert_clone_trust(checkout, paths[:2])
        self.assertFalse(paths[2].exists())
        self.assertEqual(list(paths[2].parent.iterdir()), [])
        self.assertEqual(errors.getvalue(), "")

    def test_clone_reports_one_bad_home_and_updates_other_homes(self) -> None:
        paths = self.clone_trust_files((1,))
        _ = paths[0].write_text("{bad JSON")
        errors = io.StringIO()
        with redirect_stderr(errors):
            checkout = copies.clone(self.source, "gate:bad-trust")
        self.assert_clone_trust(checkout, paths[1:])
        self.assertEqual(paths[0].read_text(), "{bad JSON")
        self.assertEqual(len(errors.getvalue().splitlines()), 1)
        self.assertTrue(errors.getvalue().startswith("accounts: anomaly:"))

    def add_clone_project_settings(self, checkout: Path, paths: tuple[Path, ...]) -> None:
        key = str(checkout.resolve())
        for path in paths:
            document = accounts.read_json_object(path)
            projects = cast(dict[str, dict[str, object]], document["projects"])
            projects[key].update({"keep": ["clone setting"], "lastCost": 1.5, "exampleFiles": ["tracked.txt"]})
            projects[key + "-neighbor"] = {"keep": "neighbor"}
            projects[key + "/child"] = {"hasTrustDialogAccepted": True}
            _ = path.write_text(json.dumps(document))

    def assert_clone_project_removed(self, checkout: Path, paths: tuple[Path, ...]) -> None:
        key = str(checkout.resolve())
        for path in paths:
            projects = self.trust_projects(path)
            self.assertNotIn(key, projects)
            self.assertEqual(projects[key + "-neighbor"], {"keep": "neighbor"})
            self.assertEqual(projects[key + "/child"], {"hasTrustDialogAccepted": True})
            self.assertIn("/other", projects)
            self.assertIn(str(self.source.resolve()), projects)

    def test_mirror_receiver_names_the_check_that_refused_it(self) -> None:
        tree = self.base / "mirrors" / "hana"
        tree.mkdir(parents=True)
        _ = (tree / floor_claims.MIRROR_SESSION).write_text("reader\n")
        receive = ("mirror-receive", "--path", str(tree), "--owner", "verify",
                   "--repository", "hana", "--session", "writer", "--", "true")
        with floor_claims.mirror_lock_path(tree).open("a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            refused = self.cli(*receive)
        self.assertEqual(refused.returncode, 2)
        self.assertIn("busy; held by session reader (mirror lease)", refused.stderr)

        processes = copies.MirrorProcessScan(tmp_sweep.ProcessUsesUnavailable(), frozenset())
        with mock.patch.object(copies, "scan_mirror_processes", return_value=processes):
            refused = self.cli(*receive)
        self.assertEqual(refused.returncode, 2)
        self.assertIn("busy; held by an unreadable holder (mirror process check)", refused.stderr)

    def test_mirror_receiver_refusal_names_each_process_and_its_use(self) -> None:
        tree = self.base / "mirrors" / "hana"
        tree.mkdir(parents=True)
        _ = (tree / floor_claims.MIRROR_SESSION).write_text("reader\n")
        with subprocess.Popen(["cat"], cwd=tree, stdin=subprocess.PIPE) as child:
            assert child.stdin is not None
            uses = tmp_sweep.ProcessUsesKnown([
                (str(tree), child.pid, tmp_sweep.WORKS_IN),
                (str(tree / "file"), child.pid, tmp_sweep.MAPS_FILE),
                (str(tree / "output"), child.pid, tmp_sweep.WRITES_FILE),
            ], commands={child.pid: "cat"})
            try:
                with mock.patch.object(copies, "scan_mirror_processes",
                                       return_value=copies.MirrorProcessScan(uses, frozenset())):
                    refused = self.cli("mirror-receive", "--path", str(tree), "--owner", "verify",
                                       "--repository", "hana", "--session", "writer", "--", "true")
            finally:
                child.stdin.close()
        self.assertEqual(refused.returncode, 2)
        self.assertIn(f"pid {child.pid} cat (cwd, mapped file, written file)", refused.stderr)
        self.assertNotIn("session reader", refused.stderr)

    def test_invalid_mirror_record_still_reports_the_writer(self) -> None:
        tree = self.base / "mirrors" / "hana"
        tree.mkdir(parents=True)
        _ = (tree / floor_claims.MIRROR_RECORD).write_text("[]")
        pid = os.getpid() + 1
        uses = tmp_sweep.ProcessUsesKnown([(str(tree / "output"), pid, tmp_sweep.WRITES_FILE)],
                                         commands={pid: "writer"})
        key = "e" * 32
        with (mock.patch.object(copies, "scan_mirror_processes",
                                return_value=copies.MirrorProcessScan(uses, frozenset())),
              mock.patch.dict(os.environ, {floor_claims.MIRROR_REFUSAL_KEY: key})):
            result = self.cli("mirror-receive", "--path", str(tree), "--owner", "verify",
                              "--repository", "hana", "--session", "writer", "--", "true")
        self.assertEqual(result.returncode, 2, result.stderr)
        prefix = f"{floor_claims.MIRROR_REFUSAL_RESULT}{key} "
        records = [json.loads(line.removeprefix(prefix)) for line in result.stderr.splitlines()
                   if line.startswith(prefix)]
        self.assertEqual(records, [{"check": "mirror process check", "processes": f"pid {pid} writer (written file)"}])

    def test_copies_removal_clears_clone_trust_before_deleting_the_folder(self) -> None:
        paths = self.clone_trust_files()
        checkout = copies.clone(self.source, "gate:remove-trust")
        self.add_clone_project_settings(checkout, paths)
        copies.mark_mirror(checkout, "clone-owner", "hana", "fixture")
        remove = scratch.remove

        def delete(folder: Path) -> None:
            self.assertTrue(scratch.removal_mark(checkout).exists())
            self.assert_clone_project_removed(checkout, paths)
            remove(folder)

        processes = copies.MirrorProcessScan(tmp_sweep.ProcessUsesKnown([]), frozenset())
        with (mock.patch.object(copies, "scan_mirror_processes", return_value=processes),
              mock.patch.object(copies, "mirror_metadata_locks",
                                return_value=nullcontext(floor_claims.ClaimSnapshot(frozenset()))),
              mock.patch.object(scratch, "remove", side_effect=delete)):
            result = self.cli("mirror-remove", "--path", str(checkout), "--owner", "clone-owner",
                              "--repository", "hana", "--session", "fixture")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertFalse(checkout.exists())
        self.assert_clone_project_removed(checkout, paths)

    def test_mirror_removal_writes_one_row_with_the_size_removed(self) -> None:
        checkout = copies.clone(self.source, "gate:remove-record")
        copies.mark_mirror(checkout, "clone-owner", "hana", "fixture")
        size = int(subprocess.check_output(["du", "-sk", str(checkout)], text=True).split()[0]) * 1024
        processes = copies.MirrorProcessScan(tmp_sweep.ProcessUsesKnown([]), frozenset())
        with (mock.patch.object(copies, "scan_mirror_processes", return_value=processes),
              mock.patch.object(copies, "mirror_metadata_locks",
                                return_value=nullcontext(floor_claims.ClaimSnapshot(frozenset()))),
              mock.patch.object(record, "sweep_trim") as sweep_trim):
            result = self.cli("mirror-remove", "--path", str(checkout), "--owner", "clone-owner",
                              "--repository", "hana", "--session", "fixture")
            again = self.cli("mirror-remove", "--path", str(checkout), "--owner", "clone-owner",
                             "--repository", "hana", "--session", "fixture")
        self.assertEqual((result.returncode, again.returncode), (0, 0), result.stderr + again.stderr)
        self.assertFalse(checkout.exists())
        self.assertGreater(size, 0)
        sweep_trim.assert_called_once_with(str(checkout), size, "whole", "mirror removal", mock.ANY)

    def test_mirror_retry_keeps_authority_until_absent_source_cargo_recovery_finishes(self) -> None:
        checkout = copies.clone(self.source, "gate:mirror-recovery")
        copies.mark_mirror(checkout, "clone-owner", "hana", "fixture")
        authority = floor_claims.removal_authority_path(checkout)
        cargo_mark, task_mark = scratch.cargo_removal_mark(checkout), scratch.removal_mark(checkout)
        scratch.atomic_record(cargo_mark, [])
        processes = copies.MirrorProcessScan(tmp_sweep.ProcessUsesKnown([]), frozenset())
        with (mock.patch.object(copies, "scan_mirror_processes", return_value=processes),
              mock.patch.object(copies, "mirror_metadata_locks",
                                return_value=nullcontext(floor_claims.ClaimSnapshot(frozenset())))):
            with mock.patch.object(scratch, "finish_removal", side_effect=OSError("stop after source deletion")):
                first = self.cli("mirror-remove", "--path", str(checkout), "--owner", "clone-owner",
                                 "--repository", "hana", "--session", "fixture")
            self.assertNotEqual(first.returncode, 0)
            self.assertFalse(checkout.exists())
            self.assertTrue(authority.is_file())
            with mock.patch.object(scratch, "clean_cargo_outputs", side_effect=scratch.CargoOutputKept("Cargo refuses recovery")):
                refused = self.cli("mirror-remove", "--path", str(checkout), "--owner", "clone-owner",
                                   "--repository", "hana", "--session", "fixture")
            self.assertNotEqual(refused.returncode, 0)
            self.assertIn("Cargo refuses recovery", refused.stderr)
            self.assertTrue(authority.is_file())
            self.assertTrue(task_mark.is_file())
            self.assertTrue(cargo_mark.is_file())
            finished = self.cli("mirror-remove", "--path", str(checkout), "--owner", "clone-owner",
                                "--repository", "hana", "--session", "fixture")
        self.assertEqual(finished.returncode, 0, finished.stderr)
        self.assertFalse(authority.exists())
        self.assertFalse(task_mark.exists())
        self.assertFalse(cargo_mark.exists())

    def test_temporary_review_keeps_clone_trust(self) -> None:
        paths = self.clone_trust_files()
        checkout = copies.clone(self.source, "gate:sweep-trust")
        self.add_clone_project_settings(checkout, paths)
        before = tuple(path.read_bytes() for path in paths)
        entry = tmp_sweep.RemovableEntry(str(checkout), str(checkout.parent), time.time(), 1)
        result = tmp_sweep.Sweep()
        plan = removal_guard.RemovalList(removal_guard.Tool.TEMPORARY)
        self.assertFalse(tmp_sweep.remove_entry(entry, result, False, plan=plan))
        self.assertEqual(list(plan.rows), [checkout])
        self.assertTrue(checkout.is_dir())
        self.assertEqual(result.kept.get("manual review"), [str(checkout)])
        self.assertEqual(tuple(path.read_bytes() for path in paths), before)

    def test_folder_audit_clears_clone_trust(self) -> None:
        paths = self.clone_trust_files()
        checkout = copies.clone(self.source, "gate:audit-trust")
        self.add_clone_project_settings(checkout, paths)
        self.assertEqual(folder_audit.remove(checkout, time.time(), time.time()), folder_audit.REMOVED)
        self.assertFalse(checkout.exists())
        self.assert_clone_project_removed(checkout, paths)

    def test_task_end_clears_clone_trust(self) -> None:
        paths = self.clone_trust_files()
        checkout = copies.clone(self.source, "gate:end-trust")
        self.add_clone_project_settings(checkout, paths)
        self.assertTrue(scratch.end_copy(checkout, "gate:end-trust", time.time()))
        self.assert_clone_project_removed(checkout, paths)

    def test_mirror_removal_checks_for_user_changes(self) -> None:
        for state in ("untracked", "tracked"):
            with self.subTest(state=state):
                task = f"gate:mirror-work-{state}"
                checkout = copies.clone(self.source, task)
                copies.mark_mirror(checkout, "clone-owner", "hana", "fixture")
                self.assertEqual(self.git(checkout, "status", "--porcelain"), "")
                for name in floor_claims.MIRROR_METADATA:
                    self.assertTrue((checkout / name).is_file())
                work = checkout / ("new-work.txt" if state == "untracked" else "tracked.txt")
                original = work.read_text() if work.exists() else ""
                _ = work.write_text("user work in a registered mirror")
                result = scratch.remove_task_copy(checkout, task, time.time())
                self.assertIsInstance(result, scratch.KeptFolder)
                assert isinstance(result, scratch.KeptFolder)
                self.assertEqual(work.read_text(), "user work in a registered mirror")
                self.assertIn("uncommitted changes", result.reason)
                if state == "untracked":
                    work.unlink()
                else:
                    _ = work.write_text(original)
                self.assertTrue(scratch.end_copy(checkout, task, time.time()))
                self.assertFalse(checkout.exists())

    def test_old_mirror_cleanup_checks_user_work_without_metadata_exclusions(self) -> None:
        for state in ("clean", "untracked", "tracked", "tracked-metadata", "invalid-record", "wrong-session"):
            with self.subTest(state=state):
                task = f"gate:old-mirror-{state}"
                checkout = copies.clone(self.source, task)
                copies.mark_mirror(checkout, "clone-owner", "hana", "fixture")
                exclude = checkout / ".git/info/exclude"
                patterns = {f"/{name}" for name in floor_claims.MIRROR_METADATA}
                _ = exclude.write_text("\n".join(line for line in exclude.read_text().splitlines()
                                               if line not in patterns) + "\n")
                status = self.git(checkout, "status", "--porcelain").splitlines()
                self.assertEqual(set(status), {f"?? {name}" for name in floor_claims.MIRROR_METADATA})
                work = checkout / "new-work.txt"
                if state == "tracked":
                    work = checkout / "tracked.txt"
                elif state in ("tracked-metadata", "invalid-record"):
                    work = checkout / floor_claims.MIRROR_RECORD
                elif state == "wrong-session":
                    work = checkout / floor_claims.MIRROR_SESSION
                if state == "tracked-metadata":
                    _ = self.git(checkout, "add", "--", work.name)
                    _ = self.git(checkout, "commit", "-qm", "Track the mirror record")
                    fields = cast(dict[str, object], json.loads(work.read_text()))
                    _ = work.write_text(json.dumps({**fields, "user_note": "keep this work"}))
                elif state != "clean":
                    _ = work.write_text("keep this work")
                result = scratch.remove_task_copy(checkout, task, time.time())
                if state == "clean":
                    self.assertIsInstance(result, scratch.RemovedCopy)
                    self.assertFalse(checkout.exists())
                else:
                    self.assertIsInstance(result, scratch.KeptFolder)
                    assert isinstance(result, scratch.KeptFolder)
                    self.assertTrue(checkout.is_dir())
                    self.assertIn("uncommitted changes", result.reason)
                    self.assertIn("keep this work", work.read_text())
                    self.assertFalse(scratch.removal_mark(checkout).exists())

    def test_removal_keeps_the_clone_when_a_read_only_account_denies_trust_removal(self) -> None:
        paths = self.clone_trust_files()
        checkout = copies.clone(self.source, "gate:denied-trust")
        _ = self.enterContext(fake_cargo_output_roots(CargoOutputRoots(checkout, checkout / "target", checkout / "target")))
        blocked = paths[1]
        blocked.chmod(0o444)
        blocked.parent.chmod(0o555)
        try:
            with self.assertRaisesRegex(scratch.ScratchError, "PermissionError") as failure:
                _ = scratch.remove_task_copy(checkout, "gate:denied-trust", time.time())
            self.assertTrue(checkout.is_dir())
            self.assertFalse(scratch.removal_mark(checkout).exists())
            self.assertIn(str(blocked), str(failure.exception))
            self.assertIn(str(checkout.resolve()), self.trust_projects(blocked))
        finally:
            blocked.parent.chmod(0o755)
            blocked.chmod(0o640)
        self.assertTrue(scratch.end_copy(checkout, "gate:denied-trust", time.time()))
        self.assertFalse(checkout.exists())
        self.assertFalse(scratch.removal_mark(checkout).exists())
        for path in paths:
            self.assertNotIn(str(checkout.resolve()), self.trust_projects(path))

    def test_removal_rechecks_unsaved_work_after_a_denied_trust_write(self) -> None:
        paths = self.clone_trust_files()
        task = "gate:retry-unsaved"
        checkout = copies.clone(self.source, task)
        _ = self.enterContext(fake_cargo_output_roots(CargoOutputRoots(checkout, checkout / "target", checkout / "target")))
        blocked = paths[1]
        blocked.chmod(0o444)
        blocked.parent.chmod(0o555)
        work = checkout / "new-work.txt"
        try:
            with self.assertRaisesRegex(scratch.ScratchError, "PermissionError"):
                _ = scratch.remove_task_copy(checkout, task, time.time())
            self.assertTrue(checkout.is_dir())
            record = scratch.task_of(checkout)
            assert isinstance(record, copy_record.Registered)
            self.assertEqual(record.fields["claude_trust_folder"], str(checkout.resolve()))
            _ = work.write_text("work written after the failed trust update")
        finally:
            blocked.parent.chmod(0o755)
            blocked.chmod(0o640)
        result = scratch.remove_task_copy(checkout, task, time.time())
        self.assertIsInstance(result, scratch.KeptFolder)
        assert isinstance(result, scratch.KeptFolder)
        self.assertEqual(work.read_text(), "work written after the failed trust update")
        self.assertIn("uncommitted changes", result.reason)
        self.assertFalse(scratch.removal_mark(checkout).exists())
        self.assertIn(str(checkout.resolve()), self.trust_projects(blocked))
        work.unlink()
        self.assertTrue(scratch.end_copy(checkout, task, time.time()))
        self.assertFalse(checkout.exists())
        for path in paths:
            self.assertNotIn(str(checkout.resolve()), self.trust_projects(path))

    def test_removal_rechecks_unsaved_work_after_cargo_review_fails(self) -> None:
        task = "gate:retry-cargo-cleanup"
        checkout = copies.clone(self.source, task)
        cache = self.base / "external-cargo-output"
        cache.mkdir()
        _ = (cache / "output").write_text("saved build output")
        roots = CargoOutputRoots(checkout, checkout / "target", cache)
        _ = self.enterContext(fake_cargo_output_roots(roots))
        with mock.patch.object(scratch, "cargo_checkout_peers", return_value=()):
            with (mock.patch.object(removal_guard.RemovalList, "publish", side_effect=OSError("Cargo review failed")),
                  self.assertRaisesRegex(OSError, "Cargo review failed")):
                _ = scratch.remove_task_copy(checkout, task, time.time())
            self.assertTrue(checkout.is_dir())
            self.assertTrue(scratch.cargo_removal_mark(checkout).exists())
            work = checkout / "new-work.txt"
            _ = work.write_text("work written after Cargo review failed")

            result = scratch.remove_task_copy(checkout, task, time.time())
            self.assertIsInstance(result, scratch.KeptFolder)
            assert isinstance(result, scratch.KeptFolder)
            self.assertEqual(work.read_text(), "work written after Cargo review failed")
            self.assertIn("uncommitted changes", result.reason)
            self.assertFalse(scratch.removal_mark(checkout).exists())
            self.assertTrue(scratch.cargo_removal_mark(checkout).exists())
            self.assertEqual((cache / "output").read_text(), "saved build output")

            work.unlink()
            self.assertTrue(scratch.end_copy(checkout, task, time.time()))
        self.assertFalse(checkout.exists())
        self.assertEqual((cache / "output").read_text(), "saved build output")
        [plan] = (Path.home() / removal_guard.LIST_DIRECTORY).glob("*.jsonl")
        [line] = plan.read_text().splitlines()
        row = removal_guard.ListedEntry.parse(line)
        self.assertEqual((row.tool, row.path, row.fingerprint), (removal_guard.Tool.CARGO, cache, ""))
        self.assertFalse(scratch.removal_mark(checkout).exists())
        self.assertFalse(scratch.cargo_removal_mark(checkout).exists())

    def test_removal_retries_with_only_the_external_mark_and_changes_no_account_file(self) -> None:
        paths = self.clone_trust_files()
        checkout = copies.clone(self.source, "gate:retry-trust")
        self.add_clone_project_settings(checkout, paths)

        def stopped(folder: Path) -> None:
            (folder / copy_record.RECORD).unlink()
            raise OSError("stopped removal")

        with mock.patch.object(scratch, "remove", side_effect=stopped):
            with self.assertRaisesRegex(OSError, "stopped removal"):
                scratch.remove_marked(checkout)
        self.assertTrue(scratch.removal_mark(checkout).exists())
        self.assert_clone_project_removed(checkout, paths)
        before = {path: (path.read_bytes(), path.stat().st_ino, path.stat().st_mtime_ns) for path in paths}
        scratch.remove_marked(checkout)
        self.assertFalse(checkout.exists())
        self.assertFalse(scratch.removal_mark(checkout).exists())
        self.assertEqual({path: (path.read_bytes(), path.stat().st_ino, path.stat().st_mtime_ns) for path in paths}, before)

    def test_clone_records_the_trust_key_before_writing_account_files(self) -> None:
        paths = self.clone_trust_files()
        before = {path: path.read_bytes() for path in paths}
        with mock.patch.object(accounts, "set_claude_folder_trust", side_effect=KeyboardInterrupt):
            with self.assertRaises(KeyboardInterrupt):
                _ = copies.clone(self.source, "gate:stop-before-trust")
        folder = next(folder.path for folder in scratch.folders() if folder.task == "gate:stop-before-trust")
        record = scratch.task_of(folder)
        assert isinstance(record, copy_record.Registered)
        self.assertEqual(record.fields["claude_trust_folder"], str(folder.resolve()))
        self.assertTrue(scratch.end_copy(folder, "gate:stop-before-trust", time.time()))
        self.assertEqual({path: path.read_bytes() for path in paths}, before)

    def test_removal_without_a_recorded_trust_key_keeps_account_trust(self) -> None:
        paths = self.clone_trust_files(())
        checkout = copies.clone(self.source, "gate:no-trust-field")
        self.assertIsInstance(accounts.set_claude_folder_trust(checkout, trusted=True), accounts.FolderTrustComplete)
        before = {path: path.read_bytes() for path in paths}
        self.assertTrue(scratch.end_copy(checkout, "gate:no-trust-field", time.time()))
        self.assertEqual({path: path.read_bytes() for path in paths}, before)

    def test_clone_trust_key_survives_task_transfer_and_renewal(self) -> None:
        paths = self.clone_trust_files()
        checkout = copies.clone(self.source, "gate:original")
        scratch.hand_over(checkout, "next-unit", "gate:transferred")
        scratch.renew(checkout)
        self.assert_clone_trust(checkout, paths)
        record = scratch.task_of(checkout)
        assert isinstance(record, copy_record.Registered)
        fields = scratch.fields_for_task(record.fields, "gate:another")
        self.assertEqual(fields["claude_trust_folder"], str(checkout.resolve()))

    def shared_source_commit(self) -> tuple[Path, str]:
        source = self.base / "shared-source"
        _ = self.git(self.base, "clone", "--shared", "-q", str(self.source), str(source))
        for key in ("user.name", "user.email"):
            _ = self.git(source, "config", key, self.git(self.source, "config", key))
        _ = self.git(source, "checkout", "-q", "--detach")
        _ = (source / "tracked.txt").write_text("shared source commit\n")
        _ = self.git(source, "commit", "-qam", "commit only in shared source")
        return source, self.git(source, "rev-parse", "HEAD")

    def test_clone_keeps_a_commit_that_exists_only_in_its_shared_source(self) -> None:
        source, commit = self.shared_source_commit()
        checkout = copies.clone(source, task="gate:shared-source")
        self.assertEqual(self.git(checkout, "rev-parse", "HEAD"), commit)
        self.assertEqual((checkout / "tracked.txt").read_text(), "shared source commit\n")
        record = scratch.task_of(checkout)
        assert isinstance(record, copy_record.Registered)
        self.assertEqual(record.fields["source_commit"], commit)

    def test_workspace_selects_a_detached_commit_that_exists_only_in_its_shared_source(self) -> None:
        source, commit = self.shared_source_commit()
        with registered_workspace(self.owner_id, source, commit, name="detached", branch="worker") as tree:
            self.assertEqual(self.git(tree, "rev-parse", "HEAD"), commit)
            self.assertEqual((tree / "tracked.txt").read_text(), "shared source commit\n")
            record = scratch.task_of(tree)
            assert isinstance(record, copy_record.Registered)
            self.assertEqual(record.fields["source_commit"], commit)

    def test_clone_cli_with_one_until_value_ends_only_the_selected_clone(self) -> None:
        checkouts: list[Path] = []
        records: list[copy_record.Registered] = []
        for name in ("first", "second"):
            result = self.cli("clone", str(self.source), "--until", "2099-01-01 09:30", "--name", name)
            self.assertEqual(result.returncode, 0, result.stderr)
            checkout = Path(result.stdout.strip())
            record = scratch.task_of(checkout)
            assert isinstance(record, copy_record.Registered)
            checkouts.append(checkout)
            records.append(record)
        self.assertNotEqual(records[0].task, records[1].task)

        self.assertEqual([entry.path for entry in scratch.end(records[0].task)], [checkouts[0]])
        self.assertTrue(checkouts[0].is_dir())
        self.assertEqual((checkouts[1] / "tracked.txt").read_text(), "source HEAD\n")
        self.assertEqual(self.git(checkouts[1], "rev-parse", "HEAD"), self.head)
        self.assertEqual(scratch.task_of(checkouts[1]), records[1])

    def symlink_scratch_root(self) -> Path:
        physical = self.base / "physical-scratch"
        physical.mkdir()
        alias = self.base / "scratch-alias"
        alias.symlink_to(physical, target_is_directory=True)
        os.environ["SCRATCH_ROOT"] = str(alias)
        info = self.base.stat()
        self.enterContext(build_folders.verified_guest_removal_root(self.base, (info.st_dev, info.st_ino)))
        return alias

    def test_clone_through_symlink_scratch_root(self) -> None:
        alias = self.symlink_scratch_root()
        result = self.cli("clone", str(self.source), "--task", "gate:symlink", "--name", "camera")
        self.assertEqual(result.returncode, 0, result.stderr)
        checkout = Path(result.stdout.strip())
        self.assertTrue(checkout.is_relative_to(alias))
        self.assertNotEqual(checkout, checkout.resolve())
        self.assertEqual(self.git(checkout, "rev-parse", "--absolute-git-dir"),
                         str((checkout / ".git").resolve()))
        self.assertEqual(self.git(checkout, "rev-parse", "HEAD"), self.head)
        self.assertEqual((checkout / "tracked.txt").read_text(), "source HEAD\n")
        self.assertEqual([entry.path for entry in scratch.end("gate:symlink")], [checkout])
        self.assertTrue(checkout.is_dir())

    def test_symlink_scratch_clone_refuses_foreign_git_directory(self) -> None:
        _ = self.symlink_scratch_root()
        checkout = copies.clone(self.source, task="gate:foreign")
        with mock.patch.dict(os.environ, {"GIT_DIR": str(self.source / ".git")}):
            with self.assertRaisesRegex(copies.CopyError, "Git directory is .*expected"):
                copies.initialize_git(checkout, self.source)
        self.assertEqual(self.git(checkout, "rev-parse", "HEAD"), self.head)

    def test_symlink_scratch_clone_refuses_symlink_git_directory(self) -> None:
        _ = self.symlink_scratch_root()
        checkout = copies.clone(self.source, task="gate:git-link")
        metadata = checkout / ".git"
        saved = checkout / "saved-git"
        _ = metadata.rename(saved)
        metadata.symlink_to(saved, target_is_directory=True)
        with self.assertRaisesRegex(copies.CopyError, "must own its .git directory"):
            copies.initialize_git(checkout, self.source)

    def test_apply_changes_through_symlink_scratch_root(self) -> None:
        _ = self.symlink_scratch_root()
        checkout = copies.clone(self.source, task="gate:apply-link")
        _ = (self.source / "untracked.txt").write_text("new file\n")
        _ = copies.apply_changes(checkout, self.source, self.head)
        self.assertEqual((checkout / "untracked.txt").read_text(), "new file\n")

    def test_borrower_order_resolves_stored_git_directory(self) -> None:
        alias = self.symlink_scratch_root()
        with registered_workspace(self.owner_id, self.source, self.head, name="a-parent", branch="parent") as parent:
            pass
        with registered_workspace(self.owner_id, parent, self.head, name="z-child", branch="child") as child:
            pass
        link = alias / "parent"
        link.symlink_to(parent, target_is_directory=True)
        _ = scratch.update_record(child, lambda record: {
            **(record.fields if isinstance(record, copy_record.Registered) else {}),
            "borrows_from": str(link / ".git"),
        })
        self.assertEqual([tree for tree, _ in copies.owned_workspaces(self.owner_id)], [child, parent])

    def test_first_use_owns_git_and_never_changes_source_branch(self) -> None:
        _ = self.git(self.source, "status", "--porcelain")
        before = {key: value for key, value in self.snapshot(self.source).items() if not key.startswith(".git/")}
        source_index = (self.source / ".git/index").read_bytes()
        with copies.standing(self.owner_id, self.source, copies.CommittedSource("HEAD")) as tree:
            self.assertEqual(tree, self.gates / "1")
            self.assertTrue(tree.is_relative_to(self.gates))
            self.assertFalse((tree / "target").is_symlink())
            self.assertTrue((tree / ".git").is_file())
            self.assertEqual(self.git(tree, "rev-parse", "--path-format=absolute", "--git-common-dir"), str(self.source / ".git"))
            self.assertEqual(self.git(tree, "rev-parse", "HEAD"), self.head)
            self.assertEqual(self.git(tree, "branch", "--show-current"), "")
            self.assertEqual(self.git(tree, "status", "--porcelain"), "")
        self.assertEqual({key: value for key, value in self.snapshot(self.source).items() if not key.startswith(".git/")}, before)
        self.assertEqual((self.source / ".git/index").read_bytes(), source_index)
        self.assertEqual(self.git(self.source, "rev-parse", "main"), self.head)

    def test_copies_use_upstream_url_and_tracking_refs_instead_of_local_branches(self) -> None:
        _ = self.git(self.source, "branch", "builds", self.head)
        _ = self.git(self.source, "update-ref", "refs/remotes/origin/builds", self.published)
        origin = self.git(self.source, "remote", "get-url", "origin")
        with ExitStack() as stack:
            trees = [stack.enter_context(copies.standing(self.owner_id, self.source, copies.CommittedSource(self.head))),
                     stack.enter_context(registered_workspace(self.owner_id, self.source, self.head,
                                                         name="upstream", branch="worker")),
                     copies.clone(self.source, task="gate:upstream", word="upstream")]
            for tree in trees:
                with self.subTest(tree=tree):
                    if tree == trees[0]:
                        self.assertEqual(self.git(tree, "rev-parse", "--path-format=absolute", "--git-common-dir"),
                                         str(self.source / ".git"))
                        self.assertEqual(self.git(tree, "remote", "get-url", "origin"),
                                         self.git(self.source, "remote", "get-url", "origin"))
                        self.assertEqual(self.git(tree, "rev-parse", "origin/builds"), self.published)
                        self.assertEqual(self.git(tree, "branch", "--show-current"), "")
                        continue
                    self.assertEqual(self.git(tree, "remote", "get-url", "origin"), origin)
                    self.assertEqual(self.git(tree, "rev-parse", "origin/builds"), self.published)
                    self.assertNotEqual(self.git(tree, "rev-parse", "origin/builds"),
                                        self.git(self.source, "rev-parse", "builds"))
                    self.assertEqual(self.git(tree, "remote", "get-url", "source"), str(self.source))
                    self.assertEqual(self.git(tree, "config", "--get-all", "remote.source.fetch"),
                                     "+refs/heads/*:refs/remotes/source/*")
                    self.assertEqual(self.git(tree, "rev-parse", "source/builds"), self.head)
                    self.assertIsNone(scratch.repo_problem(tree))
                    self.assertEqual((tree / ".git/objects/info/alternates").read_text().strip(),
                                     str(self.source / ".git/objects"))

    def test_existing_copies_heal_local_origin_and_prune_local_branch_refs(self) -> None:
        _ = self.git(self.source, "branch", "builds", self.head)
        _ = self.git(self.source, "update-ref", "refs/remotes/origin/builds", self.published)
        with copies.standing(self.owner_id, self.source, copies.CommittedSource(self.head)) as standing:
            pass
        with registered_workspace(self.owner_id, self.source, self.head, name="heal", branch="worker") as workspace:
            pass
        for tree in (workspace,):
            _ = self.git(tree, "remote", "set-url", "origin", str(self.source))
            _ = self.git(tree, "update-ref", "refs/remotes/origin/builds", self.head)
            _ = self.git(tree, "update-ref", "refs/remotes/origin/local-only", self.head)
            _ = self.git(tree, "symbolic-ref", "refs/remotes/origin/HEAD", "refs/remotes/origin/builds")
            _ = self.git(tree, "remote", "remove", "source")
        with ExitStack() as stack:
            trees = [stack.enter_context(copies.standing(self.owner_id, self.source, copies.CommittedSource(self.head))),
                     stack.enter_context(registered_workspace(self.owner_id, self.source, self.head,
                                                         name="heal", branch="worker"))]
            self.assertEqual(trees[0], standing)
            self.assertEqual(trees[0], standing)
            self.assertEqual(trees[1], workspace)
            for tree in trees:
                with self.subTest(tree=tree):
                    if tree == trees[0]:
                        self.assertEqual(self.git(tree, "rev-parse", "--path-format=absolute", "--git-common-dir"),
                                         str(self.source / ".git"))
                        self.assertEqual(self.git(tree, "remote", "get-url", "origin"),
                                         self.git(self.source, "remote", "get-url", "origin"))
                        self.assertEqual(self.git(tree, "rev-parse", "origin/builds"), self.published)
                        self.assertEqual(self.git(tree, "branch", "--show-current"), "")
                        continue
                    self.assertEqual(self.git(tree, "remote", "get-url", "origin"),
                                     self.git(self.source, "remote", "get-url", "origin"))
                    self.assertEqual(self.git(tree, "rev-parse", "origin/builds"), self.published)
                    self.assertEqual(self.git(tree, "for-each-ref", "--format=%(refname) %(objectname)",
                                              "refs/remotes/origin"),
                                     self.git(self.source, "for-each-ref", "--format=%(refname) %(objectname)",
                                              "refs/remotes/origin"))
                    self.assertEqual(self.git(tree, "remote", "get-url", "source"), str(self.source))
                    self.assertEqual(self.git(tree, "rev-parse", "source/builds"), self.head)
                    self.assertIsNone(scratch.repo_problem(tree))
        for tree in (workspace,):
            self.assertEqual(self.git(tree, "rev-parse", "origin/builds"), self.published)

    def test_origin_head_is_copied_only_when_the_source_records_it(self) -> None:
        _ = self.git(self.source, "symbolic-ref", "refs/remotes/origin/HEAD", "refs/remotes/origin/main")
        with copies.standing(self.owner_id, self.source, copies.CommittedSource(self.head)) as tree:
            self.assertEqual(self.git(tree, "rev-parse", "origin/HEAD"), self.published)
        _ = self.git(self.source, "symbolic-ref", "--delete", "refs/remotes/origin/HEAD")
        with copies.standing(self.owner_id, self.source, copies.CommittedSource(self.head)) as tree:
            self.assertEqual(self.git(tree, "for-each-ref", "--format=%(refname)",
                                      "refs/remotes/origin/HEAD"), "")

    def test_end_of_use_refreshes_source_branches_for_the_copy_sweep(self) -> None:
        with ExitStack() as stack:
            trees = [stack.enter_context(copies.standing(self.owner_id, self.source, copies.CommittedSource(self.head))),
                     stack.enter_context(registered_workspace(self.owner_id, self.source, self.head,
                                                         name="saved", branch="worker"))]
            incoming = self.incoming()
        self.assertTrue(trees[0].exists())
        for tree in trees[1:]:
            with self.subTest(tree=tree):
                self.assertEqual(self.git(tree, "rev-parse", "source/incoming"), incoming)
                self.assertIsNone(scratch.repo_problem(tree))

    def test_source_without_origin_keeps_local_url_and_branch_tracking(self) -> None:
        _ = self.git(self.source, "remote", "remove", "origin")
        _ = self.git(self.source, "branch", "builds", self.head)
        with registered_workspace(self.owner_id, self.source, self.head, name="no-origin", branch="no-origin") as tree:
            self.assertEqual(self.git(tree, "remote", "get-url", "origin"), str(self.source))
            self.assertEqual(self.git(tree, "rev-parse", "origin/builds"), self.head)
            self.assertEqual(self.git(tree, "remote", "get-url", "source"), str(self.source))
            self.assertEqual(self.git(tree, "rev-parse", "source/builds"), self.head)

    def test_warm_copies_refresh_moved_and_deleted_refs_without_a_new_head(self) -> None:
        _ = self.git(self.source, "branch", "retired", self.head)
        _ = self.git(self.source, "update-ref", "refs/remotes/origin/retired", self.published)
        with copies.standing("verify-unit", self.source, copies.CommittedSource(self.head)) as standing:
            pass
        with registered_workspace("verify-unit", self.source, self.head, name="refs", branch="worker") as workspace:
            pass
        _ = self.git(self.source, "branch", "-D", "retired")
        _ = self.git(self.source, "update-ref", "-d", "refs/remotes/origin/retired")
        _ = self.git(self.source, "update-ref", "refs/remotes/origin/main", self.head)
        with ExitStack() as stack:
            trees = [stack.enter_context(copies.standing("verify-unit", self.source, copies.CommittedSource(self.head))),
                     stack.enter_context(registered_workspace("verify-unit", self.source, self.head,
                                                         name="refs", branch="worker"))]
            self.assertEqual(trees[0], standing)
            self.assertEqual(trees[0], standing)
            self.assertEqual(trees[1], workspace)
            for tree in trees:
                with self.subTest(tree=tree):
                    self.assertEqual(self.git(tree, "rev-parse", "origin/main"), self.head)
                    self.assertEqual(self.git(tree, "for-each-ref", "--format=%(refname)",
                                              "refs/remotes/source/retired", "refs/remotes/origin/retired"), "")
                    self.assertEqual((tree / "tracked.txt").read_text(), "source HEAD\n")

    def test_warm_copies_remove_tracking_refs_after_source_objects_are_pruned(self) -> None:
        retired = self.incoming()
        with copies.standing("verify-unit", self.source, copies.CommittedSource(self.head)) as standing:
            pass
        with registered_workspace("verify-unit", self.source, self.head, name="pruned", branch="worker") as workspace:
            pass
        _ = self.git(self.source, "branch", "-D", "incoming")
        _ = self.git(self.source, "reflog", "expire", "--expire=now", "--all")
        _ = self.git(self.source, "gc", "--prune=now")
        with ExitStack() as stack:
            trees = [stack.enter_context(copies.standing("verify-unit", self.source, copies.CommittedSource(self.head))),
                     stack.enter_context(registered_workspace("verify-unit", self.source, self.head,
                                                         name="pruned", branch="worker"))]
            self.assertEqual(trees[0], standing)
            self.assertEqual(trees[0], standing)
            self.assertEqual(trees[1], workspace)
            for tree in trees[1:]:
                with self.subTest(tree=tree):
                    fetched = subprocess.run(["git", "-C", str(tree), "fetch", "--quiet", "source"],
                                             capture_output=True, text=True, timeout=10)
                    self.assertEqual(fetched.returncode, 0, fetched.stderr)
                    listed = subprocess.run(["git", "-C", str(tree), "for-each-ref",
                                             "--format=%(refname) %(objectname)"],
                                            capture_output=True, text=True, timeout=10)
                    self.assertEqual(listed.returncode, 0, listed.stderr)
                    self.assertEqual(listed.stderr, "")
                    self.assertNotIn("refs/remotes/source/incoming", listed.stdout)
                    self.assertNotIn(retired, listed.stdout)
                    self.assertEqual(self.git(tree, "rev-parse", "HEAD"), self.head)
                    self.assertEqual((tree / "tracked.txt").read_text(), "source HEAD\n")

    def test_new_commit_reuses_tree_keeps_unchanged_mtime_and_target(self) -> None:
        with copies.standing(self.owner_id, self.source, copies.CommittedSource(self.head)) as tree:
            stable = tree / "stable.txt"
            os.utime(stable, ns=(1_500_000_000_000_000_000, 1_500_000_000_000_000_000))
            # Keep this an unchanged tracked file after arranging its sentinel timestamp.
            _ = self.git(tree, "update-index", "--refresh")
            unchanged_mtime = stable.stat().st_mtime_ns
            cache = tree / "target/debug/compiled"
            cache.parent.mkdir(parents=True, exist_ok=True)
            _ = cache.write_bytes(b"warm build output")
            _ = (tree / "leftover.txt").write_text("remove untracked work\n")
        _ = (self.source / "tracked.txt").write_text("new commit\n")
        _ = self.git(self.source, "commit", "-qam", "next source commit")
        next_commit = self.git(self.source, "rev-parse", "HEAD")
        with copies.standing(self.owner_id, self.source, copies.CommittedSource("HEAD")) as reused:
            self.assertEqual(reused, tree)
            self.assertEqual(reused, tree)
            self.assertEqual(self.git(reused, "rev-parse", "HEAD"), next_commit)
            self.assertEqual((reused / "stable.txt").stat().st_mtime_ns, unchanged_mtime)
            self.assertEqual(cache.read_bytes(), b"warm build output")
            self.assertFalse((tree / "leftover.txt").exists())
            self.assertEqual(self.git(reused, "status", "--porcelain"), "")
        self.assertIn(scratch.CACHE_TAG_SIGNATURE, (tree / "target/CACHEDIR.TAG").read_text())
        self.assertTrue((tree / "target" / scratch.USE_STAMP).is_file())

    def test_held_first_tree_sends_second_caller_to_second_tree(self) -> None:
        with copies.standing(self.owner_id, self.source, copies.CommittedSource(self.head)) as first:
            with copies.standing(self.owner_id, self.source, copies.CommittedSource(self.head)) as second:
                self.assertEqual(second, first.with_name('2'))
                self.assertEqual(build_folders.build_folder_state(first), 'held')
                self.assertEqual(build_folders.build_folder_state(second), 'held')
            self.assertEqual(build_folders.build_folder_state(second), 'free')

    def test_configured_root_contains_only_the_two_standing_checkouts(self) -> None:
        with copies.standing(self.owner_id, self.source, copies.CommittedSource(self.head)) as first:
            with copies.standing(self.owner_id, self.source, copies.CommittedSource(self.head)) as second:
                self.assertEqual(first, self.gates / '1')
                self.assertEqual(second, self.gates / '2')
                self.assertEqual(sorted(path.name for path in self.gates.iterdir() if path.is_dir()),
                                 ['1', '2'])
                for tree in (first, second):
                    self.assertTrue((tree / '.git').is_file())
                    self.assertTrue((tree / 'tracked.txt').is_file())
                    self.assertEqual(self.lease(tree)['unit'], tree.parent.name)

    def test_copies_settings_select_the_fixture_or_the_code_checkout(self) -> None:
        path, values = remote_copy_records.config_settings()
        self.assertEqual(path, self.configuration)
        self.assertEqual(values["remote_registry"], str(self.base / "remote-mirrors"))
        with mock.patch.dict(os.environ):
            del os.environ["CONF_DIR"]
            path, _ = remote_copy_records.config_settings()
        self.assertEqual(path, Path(copies.__file__).resolve().parents[2] / "config/copies.conf")

    def test_missing_or_invalid_required_configuration_refuses_before_clone(self) -> None:
        variants = [
            {**self.settings, key: value}
            for key, value in (("remote_registry", ""),
                               ("git_timeout_seconds", "0"), ("git_timeout_seconds", "nan"),
                               ("guard_timeout_seconds", "inf"))
        ]
        variants.extend({key: value for key, value in self.settings.items() if key != missing}
                        for missing in ("remote_registry", "git_timeout_seconds", "guard_timeout_seconds"))
        for settings in variants:
            with self.subTest(settings=settings):
                self.write_config(settings)
                result = self.run_cli()
                self.assertEqual(result.returncode, 2, result.stderr)
                self.assertFalse(self.gates.exists())
        for legacy in ("absent", "empty", "relative"):
            with self.subTest(legacy_root=legacy):
                settings = {key: value for key, value in self.settings.items() if key != "root"}
                if legacy != "absent":
                    settings["root"] = "" if legacy == "empty" else "unused-relative-root"
                self.write_config(settings)
                result = self.run_cli()
                self.assertEqual(result.returncode, 0, result.stderr)
                with copies.standing(self.owner_id, self.source, copies.CommittedSource(self.head)) as tree:
                    self.assertEqual(tree, self.gates / "1")

    def test_copy_roots_use_build_folders(self) -> None:
        scratch_root = self.base / "configured-scratch"
        workspace_root = self.base / "configured-workspaces"
        configuration = Path(os.environ["CONF_DIR"]) / "build_folders.conf"
        _ = configuration.write_text(f"roots.scratch={scratch_root}\nroots.workspace={workspace_root}\n", encoding="utf-8")
        environment = {key: value for key, value in os.environ.items()
                       if key not in (copy_record.ROOT_ENV, copy_record.COPIES_ENV)}
        with mock.patch.dict(os.environ, environment, clear=True):
            self.assertEqual(remote_copy_records.load_config().remote_registry, self.base / "remote-mirrors")
            self.assertEqual(copy_record.root(), scratch_root)
            self.assertEqual(copy_record.copies_root(), workspace_root)

    def test_linked_source_uses_canonical_repository_folder_name(self) -> None:
        linked = self.base / "linked-worktree"
        _ = self.git(self.source, "worktree", "add", "--detach", str(linked), self.published)
        with copies.standing(self.owner_id, linked, copies.CommittedSource("HEAD")) as tree:
            self.assertEqual(tree, self.gates / "1")
            self.assertEqual(self.git(tree, "rev-parse", "HEAD"), self.published)
            self.assertTrue((tree / ".git").is_file())

    def test_main_worktree_and_local_clones_share_the_upstream_identity(self) -> None:
        linked = self.base / "worktree"
        _ = self.git(self.source, "worktree", "add", "--detach", str(linked), self.head)
        checkout = self.base / "clone/checkout"
        reload = self.base / "clone/reload"
        for path, origin in ((checkout, self.source), (reload, checkout)):
            _ = self.git(self.base, "clone", "-q", str(origin), str(path))
        _ = self.git(self.source, "remote", "set-url", "origin", "git@example.invalid:team/project.git")
        for source in (self.source, linked, checkout, reload):
            with self.subTest(source=source):
                self.assertEqual(copies.repository_name(source), "project")
        _ = self.git(reload, "remote", "set-url", "origin", checkout.as_uri())
        self.assertEqual(copies.repository_name(reload), "project")
        _ = self.git(self.source, "remote", "set-url", "origin", "work:team/project.git")
        _ = self.git(self.source, "remote", "set-url", "--add", "origin", "ssh://backup.invalid/project.git")
        _ = self.git(self.source, "config", "url.ssh://fallback.invalid/.insteadOf", "work:")
        _ = self.git(self.source, "config", "url.ssh://preferred.invalid/team/.insteadOf", "work:team/")
        resolved = self.git(self.source, "remote", "get-url", "origin")
        self.assertEqual(resolved, "ssh://preferred.invalid/team/project.git")
        self.assertEqual(copies.origin_url(self.source), resolved)

    def test_repository_without_origin_uses_main_checkout_name(self) -> None:
        _ = self.git(self.source, "remote", "remove", "origin")
        linked = self.base / "worktree"
        _ = self.git(self.source, "worktree", "add", "--detach", str(linked), self.head)
        bare = self.base / "bare.git"
        _ = self.git(self.base, "clone", "-q", "--bare", str(self.source), str(bare))
        _ = self.git(bare, "remote", "remove", "origin")
        bare_linked = self.base / "bare-worktree"
        _ = self.git(bare, "worktree", "add", "--detach", str(bare_linked), self.head)
        for source, main in ((self.source, self.source), (linked, self.source),
                             (bare, bare), (bare_linked, bare)):
            with self.subTest(source=source):
                self.assertEqual(copies.main_checkout(source), main)
                self.assertEqual(copies.repository_name(source), main.name)

    def test_relative_origin_uses_the_main_checkout_from_each_worktree(self) -> None:
        _ = self.git(self.source, "remote", "set-url", "origin", "../origin.git")
        upstream = self.source.parent / "origin.git"
        _ = self.git(upstream, "remote", "set-url", "origin", "git@example.invalid:team/widget.git")
        linked = self.base / "worktrees" / "unit"
        _ = self.git(self.source, "worktree", "add", "--detach", str(linked), self.head)
        for source in (self.source, linked):
            with self.subTest(source=source), copies.standing(self.owner_id, source, copies.CommittedSource("HEAD")) as tree:
                self.assertEqual(tree.name, "1")
                self.assertEqual(self.git(tree, "rev-parse", "HEAD"), self.head)

    def test_separate_git_directory_uses_the_main_checkout_origin(self) -> None:
        main = self.base / "widget"
        metadata = self.base / "state" / "widget-index"
        metadata.parent.mkdir()
        _ = self.git(self.base, "clone", "-q", "--separate-git-dir", str(metadata), str(self.source), str(main))
        _ = self.git(main, "remote", "set-url", "origin", "https://example.invalid/widget.git")
        self.assertEqual(copies.repository_name(main), "widget")
        # Linked worktrees need the main path recorded when Git metadata lives elsewhere.
        _ = self.git(main, "config", "core.worktree", str(main))
        linked = self.base / "separate-worktree"
        _ = self.git(main, "worktree", "add", "--detach", str(linked), "HEAD")
        for source in (main, linked):
            with self.subTest(source=source), copies.standing(self.owner_id, source, copies.CommittedSource("HEAD")) as tree:
                self.assertEqual(copies.main_checkout(source), main)
                self.assertEqual(tree.name, "1")
                self.assertEqual(self.git(tree, "rev-parse", "HEAD"), self.head)

    def test_gate_borrows_the_last_store_and_keeps_source_commits_after_clones_are_deleted(self) -> None:
        first, second = self.base / "first", self.base / "second"
        for checkout, source in ((first, self.source), (second, first)):
            _ = self.git(self.base, "clone", "--shared", "-q", str(source), str(checkout))
        # Git resolves a relative alternate from the object store that contains it.
        _ = (second / ".git/objects/info/alternates").write_text(
            os.path.relpath(first / ".git/objects", second / ".git/objects") + "\n")
        _ = (second / "only-in-source.txt").write_text("source-only object\n")
        _ = self.git(second, "add", "only-in-source.txt")
        _ = self.git(second, "commit", "-qm", "source-only commit")
        commit = self.git(second, "rev-parse", "HEAD")
        linked = self.base / "linked"
        _ = self.git(second, "worktree", "add", "--detach", str(linked), commit)
        for source in (second, linked):
            with self.subTest(source=source), copies.standing(self.owner_id, source, copies.CommittedSource(commit)) as tree:
                self.assertEqual(self.git(tree, "rev-parse", "--path-format=absolute", "--git-common-dir"),
                                 str(self.source / ".git"))
                self.assertEqual(self.git(tree, "rev-parse", "HEAD"), commit)
                saved = copies.clone(tree, task="gate:retained-proof")
        shutil.rmtree(first)
        shutil.rmtree(second)
        self.assertEqual(self.git(saved, "rev-list", "--objects", "--all", "--quiet"), "")
        self.assertEqual(self.git(saved, "show", "HEAD:only-in-source.txt"), "source-only object")

    def test_gate_copies_a_registered_scratch_store_without_alternates(self) -> None:
        source = copies.clone(self.source, task="gate:independent")
        _ = self.git(source, "repack", "-a", "-d")
        (source / ".git/objects/info/alternates").unlink()
        with copies.standing(self.owner_id, source, copies.CommittedSource("HEAD")) as tree:
            self.assertFalse((tree / ".git/objects/info/alternates").exists())
            self.assertEqual(self.git(tree, "rev-parse", "HEAD"), self.head)
            saved = copies.clone(tree, task="gate:retained-proof")
        shutil.rmtree(source)
        self.assertEqual(self.git(saved, "rev-list", "--objects", "--all", "--quiet"), "")
        self.assertEqual(self.git(saved, "show", "HEAD:tracked.txt"), "source HEAD")

    def test_gate_copies_a_registered_store_with_multiple_alternates_without_borrowing(self) -> None:
        source = copies.clone(self.source, task="gate:multiple-alternates")
        _ = (source / ".git/objects/info/alternates").write_text(
            str(self.source / ".git/objects") + "\n" + str(self.base / "origin.git/objects") + "\n")
        with copies.standing(self.owner_id, source, copies.CommittedSource("HEAD")) as tree:
            self.assertFalse((tree / ".git/objects/info/alternates").exists())
            self.assertEqual(self.git(tree, "rev-parse", "HEAD"), self.head)
            saved = copies.clone(tree, task="gate:retained-proof")
        shutil.rmtree(source)
        self.assertEqual(self.git(saved, "rev-list", "--objects", "--all", "--quiet"), "")
        self.assertEqual(self.git(saved, "show", "HEAD:tracked.txt"), "source HEAD")

    def test_local_origin_cycle_refuses_a_gate(self) -> None:
        other = self.base / "other-clone"
        _ = self.git(self.base, "clone", "-q", str(self.source), str(other))
        _ = self.git(self.source, "remote", "set-url", "origin", str(other))
        with self.assertRaisesRegex(copies.CopyError, "local origins form a cycle"):
            with copies.standing(self.owner_id, self.source, copies.CommittedSource("HEAD")):
                self.fail("a local origin cycle started a gate")

    def test_repository_removal_keeps_workspace_identity_after_source_deletion(self) -> None:
        _ = self.git(self.source, "remote", "set-url", "origin", "git@example.invalid:team/widget.git")
        selector = self.base / "selector"
        _ = self.git(self.base, "clone", "-q", str(self.source), str(selector))
        _ = self.git(selector, "remote", "set-url", "origin", "git@example.invalid:team/widget.git")
        with registered_workspace(self.owner_id, self.source, "HEAD", name="worker", branch="worker") as tree:
            pass
        _ = self.git(tree, "repack", "-a", "-d")
        (tree / ".git/objects/info/alternates").unlink()
        shutil.rmtree(self.source)
        result = self.cli("remove", "--repo", str(selector))
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertFalse(tree.exists())

    def test_remove_reports_a_filesystem_failure_as_a_copy_error(self) -> None:
        with registered_workspace(self.owner_id, self.source, 'HEAD', name='removal', branch='removal') as tree:
            pass
        with mock.patch.object(scratch, 'remove', side_effect=OSError('removal interrupted')):
            with self.assertRaisesRegex(copies.CopyError, 'removal interrupted'):
                copies.remove_trees(self.owner_id)
        self.assertTrue(tree.exists())
        self.assertIsInstance(scratch.pending_removal(tree), copy_record.Registered)
        copies.remove_trees(self.owner_id)
        self.assertFalse(tree.exists())
        self.assertIsInstance(scratch.pending_removal(tree), copy_record.NotRegistered)

    def test_new_editable_workspace_points_to_the_worktree_tool(self) -> None:
        destination = copies.workspace_path(self.owner_id, self.source, "new-editor")
        for present in (False, True):
            with self.subTest(present=present):
                if present:
                    destination.mkdir(parents=True)
                with (self.assertRaisesRegex(copies.CopyError, "worktrees.py make <repo> <unit> <short-name>"),
                      copies.workspace(self.owner_id, self.source, self.head, name="new-editor", branch="editor")):
                    self.fail("an unregistered workspace reached the caller")
                self.assertEqual(destination.exists(), present)
                if present:
                    self.assertEqual(list(destination.iterdir()), [])

    def test_workspace_records_ownership_and_preserves_edits_on_resume(self) -> None:
        name = "crate-run-package"
        branch = "style-crate/run/package"
        with registered_workspace(self.owner_id, self.source, self.head, name=name, branch=branch) as tree:
            record = scratch.task_of(tree)
            self.assertIsInstance(record, copy_record.Registered)
            assert isinstance(record, copy_record.Registered)
            self.assertEqual(record.fields["owner_unit"], self.owner_id)
            self.assertEqual(record.fields["source_commit"], self.head)
            self.assertEqual(record.fields["borrows_from"], str(self.source / ".git"))
            self.assertEqual(self.git(tree, "rev-parse", "--absolute-git-dir"), str(tree / ".git"))
            self.assertEqual(self.git(tree, "status", "--porcelain"), "")
            _ = (tree / "tracked.txt").write_text("pending recovery\n")
            _ = self.git(tree, "add", "tracked.txt")
            _ = (tree / "untracked.txt").write_text("pending file\n")
            with scratch.busy_locks(tree, create=False) as idle:
                self.assertFalse(idle)
            with self.assertRaisesRegex(copies.CopyError, "busy"):
                with registered_workspace(self.owner_id, self.source, self.head, name=name, branch=branch):
                    self.fail("a concurrent caller entered the workspace")
        with copies.workspace(self.owner_id, self.source, self.head, name=name, branch=branch) as resumed:
            self.assertEqual(resumed, tree)
            self.assertEqual((resumed / "tracked.txt").read_text(), "pending recovery\n")
            self.assertEqual(self.git(resumed, "diff", "--cached", "--name-only"), "tracked.txt")
            self.assertTrue((resumed / "untracked.txt").is_file())
        self.assertEqual(self.git(self.source, "rev-parse", "HEAD"), self.head)

    def test_workspace_retries_each_initialization_boundary_without_resetting_finished_edits(self) -> None:
        for boundary in ("registration", "clone", "checkout", "config"):
            with self.subTest(boundary=boundary):
                tree = copies.workspace_path(self.owner_id, self.source, boundary)
                original_git = copies.git
                original_register = scratch.register_copy
                interrupted = False
                def register(path: Path, **fields: str) -> None:
                    nonlocal interrupted
                    original_register(path, **fields)
                    if boundary == "registration" and not interrupted:
                        interrupted = True
                        raise RuntimeError("interrupted init")
                def git(repo: Path, *arguments: str, data: bytes | None = None) -> bytes:
                    nonlocal interrupted
                    result = original_git(repo, *arguments, data=data)
                    match = ((boundary == "clone" and "clone" in arguments)
                             or (boundary == "checkout" and "checkout" in arguments)
                             or (boundary == "config" and repo == tree and len(arguments) == 3
                                 and arguments[:2] == ("config", "user.email")))
                    if match and not interrupted:
                        interrupted = True
                        raise RuntimeError("interrupted init")
                    return result
                with mock.patch.object(scratch, "register_copy", side_effect=register), mock.patch.object(copies, "git", side_effect=git):
                    with self.assertRaisesRegex(RuntimeError, "interrupted init"):
                        with registered_workspace(self.owner_id, self.source, self.head, name=boundary, branch="worker"):
                            self.fail("initialization reached the caller")
                record = scratch.task_of(tree)
                assert isinstance(record, copy_record.Registered)
                self.assertEqual(record.fields["copy_commit"], "")
                self.assertEqual(copies.workspace_repository(record), copies.repository_name(self.source))
                with registered_workspace(self.owner_id, self.source, self.head, name=boundary, branch="worker") as resumed:
                    self.assertEqual(self.git(resumed, "rev-parse", "HEAD"), self.head)
                    _ = (resumed / "tracked.txt").write_text("finished workspace edit\n")
                with registered_workspace(self.owner_id, self.source, self.head, name=boundary, branch="worker") as resumed:
                    self.assertEqual((resumed / "tracked.txt").read_text(), "finished workspace edit\n")

    def test_workspace_reads_identity_after_the_checkout(self) -> None:
        real_git = copies.git

        def git(repo: Path, *arguments: str, data: bytes | None = None) -> bytes:
            result = real_git(repo, *arguments, data=data)
            if arguments[:1] == ("checkout",):
                _ = self.git(self.source, "config", "user.name", "Checkout Hook")
                _ = self.git(self.source, "config", "user.email", "hook@example.invalid")
            return result

        with mock.patch.object(copies, "git", side_effect=git):
            with registered_workspace(self.owner_id, self.source, self.head, name="identity", branch="worker") as tree:
                self.assertEqual(self.git(tree, "config", "user.name"), "Checkout Hook")
                self.assertEqual(self.git(tree, "config", "user.email"), "hook@example.invalid")

    def test_legacy_workspace_keeps_commits_index_journal_and_the_checkout_at_task_end(self) -> None:
        tree = self.base / "old-run/worker"
        tree.mkdir(parents=True)
        copies.initialize_git(tree, self.source)
        _ = self.git(tree, "checkout", "-q", "-B", "worker", self.head)
        _ = (tree / "stable.txt").write_text("legacy commit\n")
        _ = self.git(tree, "commit", "-qam", "legacy worker commit")
        tip = self.git(tree, "rev-parse", "HEAD")
        _ = (tree / "tracked.txt").write_text("legacy index\n")
        _ = self.git(tree, "add", "tracked.txt")
        journal = tree / ".git/style-batch-intent.json"
        _ = journal.write_text("journal\n")
        _ = (tree / "pending.txt").write_text("pending\n")
        with registered_workspace(self.owner_id, self.source, self.head, name="legacy", branch="worker",
                              task="gate:legacy-run", path=tree) as resumed:
            self.assertEqual(resumed, tree)
            self.assertEqual(self.git(tree, "rev-parse", "HEAD"), tip)
            self.assertEqual(self.git(tree, "diff", "--cached", "--name-only"), "tracked.txt")
            self.assertEqual(journal.read_text(), "journal\n")
            self.assertEqual((tree / "pending.txt").read_text(), "pending\n")
        with redirect_stderr(io.StringIO()) as errors:
            copies.end_workspaces("gate:legacy-run", [tree])
        self.assertGreater(scratch.holds()[str(tree)]["ended"], 0)
        self.assertIn(f"kept for a manual removal list: {tree} (scratch, task gate:legacy-run ended)", errors.getvalue())
        self.assertEqual(self.git(tree, "rev-parse", "HEAD"), tip)
        self.assertEqual(self.git(tree, "diff", "--cached", "--name-only"), "tracked.txt")
        self.assertEqual(journal.read_text(), "journal\n")
        self.assertEqual((tree / "pending.txt").read_text(), "pending\n")

    def test_legacy_workspace_refuses_matching_relative_urls_for_different_repositories(self) -> None:
        tree = self.base / "old-run/worker"
        tree.mkdir(parents=True)
        copies.initialize_git(tree, self.source)
        _ = self.git(tree, "checkout", "-q", "-B", "worker", self.head)
        _ = self.git(self.base, "clone", "-q", "--bare", str(self.source), str(tree.parent / "origin.git"))
        for repo in (self.source, tree):
            _ = self.git(repo, "remote", "set-url", "origin", "../origin.git")

        with self.assertRaisesRegex(copies.CopyError, "legacy workspace source differs"):
            with registered_workspace(self.owner_id, self.source, self.head, name="legacy", branch="worker", path=tree):
                self.fail("the unrelated workspace reached the caller")

        self.assertIsInstance(scratch.task_of(tree), copy_record.NotRegistered)
        self.assertEqual(self.git(tree, "rev-parse", "HEAD"), self.head)
        self.assertEqual(self.git(tree, "remote", "get-url", "origin"), "../origin.git")

    def test_workspace_uses_the_existing_copy_sweep(self) -> None:
        with registered_workspace(self.owner_id, self.source, self.published,
                              name="sweep-package", branch="worker") as tree:
            self.assertIn(tree, list(scratch.copy_paths()))
            record = scratch.task_of(tree)
            assert isinstance(record, copy_record.Registered)
            self.assertFalse(scratch.end_copy(tree, record.task, time.time()))
        record = scratch.task_of(tree)
        assert isinstance(record, copy_record.Registered)
        self.assertTrue(scratch.end_copy(tree, record.task, time.time()))
        self.assertFalse(tree.exists())

        with self.subTest(ended_workspace="unlinked native copy with unsaved work"):
            with registered_workspace(self.owner_id, self.source, self.published,
                                  name="unsaved-sweep-package", branch="worker", task="gate:unlinked-run") as unsaved:
                _ = (unsaved / "pending.txt").write_text("keep unsaved work\n")
            record = scratch.task_of(unsaved)
            assert isinstance(record, copy_record.Registered)
            self.assertNotIn("crate_run", record.fields)
            copies.end_workspaces(record.task, [unsaved])
            self.assertTrue(unsaved.exists())
            ended = scratch.task_of(unsaved)
            assert isinstance(ended, copy_record.Registered)
            self.assertEqual(ended.fields["ended_task"], record.task)
            self.assertIsInstance(scratch.lifetime(unsaved), scratch.Ended)
            self.assertEqual((unsaved / "pending.txt").read_text(), "keep unsaved work\n")

    def test_workspace_refuses_another_base_or_branch_without_resetting(self) -> None:
        with registered_workspace(self.owner_id, self.source, self.head, name="reserved", branch="worker") as tree:
            _ = (tree / "tracked.txt").write_text("keep these edits\n")
        for revision, branch in ((self.published, "worker"), (self.head, "other")):
            with self.subTest(revision=revision, branch=branch):
                with self.assertRaises(copies.CopyError):
                    with registered_workspace(self.owner_id, self.source, revision, name="reserved", branch=branch):
                        self.fail("a different request entered the workspace")
                self.assertEqual((tree / "tracked.txt").read_text(), "keep these edits\n")

    def test_proof_reuses_its_held_standing_checkout(self) -> None:
        with copies.standing(self.owner_id, self.source, copies.CommittedSource(self.head)) as tree:
            with copies.standing(self.owner_id, tree, copies.CommittedSource(self.head)) as proof:
                self.assertEqual(proof, tree)
                with build_folders.collector_lease(proof, wait=False) as idle:
                    self.assertFalse(idle)
            self.assertEqual([path for path in self.gates.iterdir() if path.is_dir()], [tree])

    def test_worker_proof_uses_the_source_repository_gate_pool(self) -> None:
        with copies.standing(self.owner_id, self.source, copies.CommittedSource(self.head)) as frozen:
            with registered_workspace(self.owner_id, self.source, self.head, name="package", branch="worker") as worker:
                with copies.standing(self.owner_id, worker, copies.CommittedSource(self.head)) as proof:
                    self.assertEqual(proof, frozen.with_name("2"))

    def test_apply_uncommitted_captures_staged_unstaged_and_untracked(self) -> None:
        _ = (self.source / "tracked.txt").write_text("staged edit\n")
        _ = self.git(self.source, "add", "tracked.txt")
        _ = (self.source / "stable.txt").write_text("unstaged edit\n")
        _ = (self.source / "untracked.bin").write_bytes(b"binary\x00payload")
        _ = (self.source / "ignored.txt").write_text("ignored\n")
        _ = self.git(self.source, "status", "--porcelain")
        before = {key: value for key, value in self.snapshot(self.source).items() if not key.startswith(".git/")}
        source_index = (self.source / ".git/index").read_bytes()
        with copies.standing(self.owner_id, self.source, copies.WorktreeSource(self.head, self.source)) as tree:
            self.assertEqual((tree / "tracked.txt").read_text(), "staged edit\n")
            self.assertEqual((tree / "stable.txt").read_text(), "unstaged edit\n")
            self.assertEqual((tree / "untracked.bin").read_bytes(), b"binary\x00payload")
            self.assertFalse((tree / "ignored.txt").exists())
            self.assertEqual(self.git(tree, "rev-parse", "HEAD^"), self.head)
            self.assertEqual(self.git(tree, "log", "-1", "--format=%s"),
                             f"gate: uncommitted {self.source} at {self.head[:7]}")
            self.assertEqual(self.git(tree, "status", "--porcelain"), "")
        self.assertEqual({key: value for key, value in self.snapshot(self.source).items() if not key.startswith(".git/")}, before)
        self.assertEqual((self.source / ".git/index").read_bytes(), source_index)

    def test_apply_changes_refuses_an_untracked_nested_repository(self) -> None:
        nested = self.source / "nested"
        nested.mkdir()
        _ = self.git(nested, "init", "--quiet")
        _ = (nested / "file").write_text("nested source\n")
        _ = self.git(nested, "add", ".")
        _ = self.git(nested, "commit", "-qm", "nested source")
        with copies.standing(self.owner_id, self.source, copies.CommittedSource(self.head)) as tree:
            with self.assertRaisesRegex(copies.PreparationError, "NestedRepository: nested"):
                _ = copies.apply_changes(tree, self.source, self.head)
            self.assertFalse((tree / "nested").exists())

    def test_apply_changes_error_names_untracked_files(self) -> None:
        _ = (self.source / "untracked.txt").write_text("new source\n")
        with copies.standing(self.owner_id, self.source, copies.CommittedSource(self.head)) as tree:
            with mock.patch.object(copies, "staged_tree", side_effect=copies.PreparationError("fixture failure")):
                with self.assertRaisesRegex(copies.PreparationError, "files: untracked.txt; fixture failure"):
                    _ = copies.apply_changes(tree, self.source, self.head)

    def test_private_capture_timeout_exits_three_and_names_changed_files(self) -> None:
        _ = (self.source / "tracked.txt").write_text("changed source\n")
        _ = (self.source / "untracked.txt").write_text("new source\n")
        real_run = cast(Callable[..., object], subprocess.run)
        for step in ("add", "write-tree"):
            with self.subTest(step=step):
                def timeout_capture(arguments: list[str], **options: object) -> object:
                    if arguments[:3] == ["git", "-C", str(self.source)] and arguments[3] == step:
                        raise subprocess.TimeoutExpired(arguments, float(self.settings["git_timeout_seconds"]))
                    return real_run(arguments, **options)
                with mock.patch("scripts.copies.copies.subprocess.run", side_effect=timeout_capture):
                    result = self.run_cli("--apply-uncommitted", str(self.source))
                self.assertEqual(result.returncode, 3, result.stderr)
                self.assertIn("tracked.txt", result.stderr)
                self.assertIn("untracked.txt", result.stderr)
                arguments = "add --all -- ." if step == "add" else "write-tree"
                self.assertIn(f"git {arguments} in {self.source}: timed out after 10 seconds", result.stderr)

    def test_merge_fetches_source_ref_and_creates_a_merge_commit(self) -> None:
        incoming = self.incoming()
        with copies.standing(self.owner_id, self.source, copies.CommittedSource(self.head), merge=copies.MergeRevision("incoming")) as tree:
            self.assertEqual(self.git(tree, "rev-parse", "HEAD^1"), self.head)
            self.assertEqual(self.git(tree, "rev-parse", "HEAD^2"), incoming)
            self.assertEqual((tree / "incoming.txt").read_text(), "merged content\n")
            self.assertEqual(self.git(tree, "status", "--porcelain"), "")

    def test_apply_precedes_merge(self) -> None:
        incoming = self.incoming()
        _ = (self.source / "untracked.txt").write_text("applied before merge\n")
        with copies.standing(self.owner_id, self.source, copies.WorktreeSource(self.head, self.source), merge=copies.MergeRevision("incoming")) as tree:
            self.assertEqual(self.git(tree, "rev-parse", "HEAD^2"), incoming)
            self.assertTrue(self.git(tree, "log", "-1", "--format=%s", "HEAD^1").startswith("gate: uncommitted "))
            self.assertEqual((tree / "untracked.txt").read_text(), "applied before merge\n")

    def test_merge_conflict_exits_three_names_file_and_next_use_resets(self) -> None:
        _ = self.git(self.source, "switch", "-qc", "conflict")
        _ = (self.source / "tracked.txt").write_text("incoming conflict\n")
        _ = self.git(self.source, "commit", "-qam", "conflicting change")
        _ = self.git(self.source, "switch", "-q", "main")
        _ = (self.source / "tracked.txt").write_text("uncommitted conflict\n")
        result = self.run_cli("--apply-uncommitted", str(self.source), "--merge", "conflict")
        self.assertEqual(result.returncode, 3, result.stderr)
        self.assertIn("tracked.txt", result.stdout + result.stderr)
        with copies.standing(self.owner_id, self.source, copies.CommittedSource(self.head)) as tree:
            self.assertEqual(tree, self.gates / "1")
            self.assertEqual((tree / "tracked.txt").read_text(), "source HEAD\n")
            self.assertEqual(self.git(tree, "status", "--porcelain"), "")
            self.assertFalse((tree / ".git/MERGE_HEAD").exists())

    def test_failed_apply_exits_three_releases_lock_and_resets(self) -> None:
        _ = (self.source / "tracked.txt").write_text("patch based on source HEAD\n")
        result = self.run_cli("--commit", self.published, "--apply-uncommitted", str(self.source))
        self.assertEqual(result.returncode, 3, result.stderr)
        self.assertIn("tracked.txt", result.stdout + result.stderr)
        with copies.standing(self.owner_id, self.source, copies.CommittedSource(self.head)) as tree:
            self.assertEqual(tree, self.gates / "1")
            self.assertEqual(self.git(tree, "rev-parse", "HEAD"), self.head)
            self.assertEqual(self.git(tree, "status", "--porcelain"), "")

    def test_direct_cargo_uses_the_numbered_copy_and_its_lock(self) -> None:
        cargo = self.base / "cargo"
        _ = cargo.write_text(f"#!{sys.executable}\n" + dedent("""\
            import os
            import sys
            from pathlib import Path

            assert sys.argv[1] == "test"
            assert Path(os.environ["CARGO_TARGET_DIR"]) == Path.cwd() / "target"
            os.fstat(int(os.environ["NUMBERED_COPY_LOCK_FD"]))
            Path(sys.argv[2]).write_text(str(Path.cwd()))
            """))
        cargo.chmod(0o700)
        evidence = self.base / "cargo-cwd"
        result = self.run_cli(command=(str(cargo), "test", str(evidence)))
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(Path(evidence.read_text().strip()).resolve(), self.gates / "1")

    def test_run_publishes_identical_bytes_after_a_repeat_build(self) -> None:
        program = dedent("""\
            path=$CARGO_TARGET_DIR/debug/artifact
            if [ "$1" = repeat ]; then
                printf 'same artifact' | cmp -s - "$path"
            fi
            mkdir -p "${path%/*}"
            printf 'same artifact' > "$path"
            """)
        cargo = self.base / "cargo"
        _ = cargo.write_text('#!/bin/sh\nexec "$@"\n')
        cargo.chmod(0o700)
        for build in ("first", "repeat"):
            with self.subTest(build=build):
                result = self.run_cli("--publish", "target/debug/artifact",
                                      command=(str(cargo), "sh", "-euc", program, "writer", build))
                self.assertEqual(result.returncode, 0, result.stderr)
                lines = [line for line in result.stdout.splitlines() if line.startswith("published: ")]
                self.assertEqual(len(lines), 1, result.stderr)
                path, commit = lines[0].removeprefix("published: ").rsplit(" ", 1)
                self.assertEqual(commit, self.head)
                self.assertEqual(Path(path).read_bytes(), b"same artifact")

    def commit_gate_script(self, program: str) -> str:
        script = self.source / "scripts/production/gate.py"
        script.parent.mkdir(parents=True, exist_ok=True)
        _ = script.write_text(dedent(program))
        _ = self.git(self.source, "add", str(script))
        _ = self.git(self.source, "commit", "-qm", "Install the gate fixture")
        return self.git(self.source, "rev-parse", "HEAD")

    def commit_gate_validator(self) -> str:
        scripts = Path(__file__).resolve().parents[1]
        package = self.source / "scripts/__init__.py"
        package.parent.mkdir(exist_ok=True)
        _ = package.write_text(f"__path__.append({str(scripts)!r})\n")
        _ = self.git(self.source, "add", str(package))
        return self.commit_gate_script((scripts / "production/gate.py").read_text())

    def test_run_refuses_a_named_gate_without_a_test_mode_before_admission(self) -> None:
        _ = self.commit_gate_validator()
        with mock.patch.object(first_step, "admitted_run") as admit:
            result = self.run_cli(command=("./scripts/lib/py", "scripts/production/gate.py", "--module", "x"))
        self.assertEqual(result.returncode, 2)
        self.assertEqual(result.stderr, "copies: --module needs --tests-only or --affected\n")
        admit.assert_not_called()

    def test_run_reports_the_gate_refusal_for_an_invalid_nightly_owner(self) -> None:
        from scripts.production import gate

        _ = self.commit_gate_validator()
        arguments = ("--nightly", "--merge-branch", "builds", "--unit", "Bad!")
        with (mock.patch.object(gate, "checked_gate_target", return_value=gate.NO_GATE_ASSIGNMENT),
              redirect_stderr(io.StringIO()) as direct_errors):
            self.assertEqual(gate.main(arguments), 1)
        command = (sys.executable, "scripts/production/gate.py", *arguments)
        with mock.patch.object(first_step, "admitted_run",
                               side_effect=first_step.FirstStepRefused("Fixture reached admission")) as admit:
            result = self.run_cli(command=command)
        admit.assert_not_called()
        self.assertEqual(result.returncode, 1)
        self.assertEqual(result.stderr, direct_errors.getvalue())
        self.assertEqual(result.stderr, "REFUSED: 'Bad!': owner must match [a-z0-9][a-z0-9_-]*\n")

    def test_run_checks_the_absolute_gate_parser_against_the_snapshot(self) -> None:
        _ = self.commit_gate_script("""\
            def check_prepared_gate_source(arguments, parser, source):
                parser.error("The snapshot parser ran")
            """)
        launcher = Path(__file__).resolve().parents[1] / "production/gate.py"
        arguments = ("--checkout", "{tree}", "--tests-only", "--module", "copies/test_copies.py")
        for script in (str(launcher), "{tree}/scripts/production/gate.py"):
            with self.subTest(script=script):
                result = self.run_cli(command=(sys.executable, script, *arguments))
                self.assertEqual(result.returncode, 2)
                self.assertEqual(result.stderr, "copies: The snapshot parser ran\n")

    def test_installed_gate_validates_named_modules_in_the_snapshot_before_admission(self) -> None:
        _ = self.commit_gate_validator()
        launcher = Path(__file__).resolve().parents[1] / "production/gate.py"
        command = (sys.executable, str(launcher), "--checkout", "{tree}", "--tests-only", "--module", "lib/test_new.py")
        with mock.patch.object(first_step, "admitted_run",
                               side_effect=first_step.FirstStepRefused("Fixture reached admission")) as admit:
            missing = self.run_cli(command=command)
            self.assertEqual(missing.returncode, 2)
            self.assertIn("--module 'lib/test_new.py' does not name a test module", missing.stderr)
            admit.assert_not_called()

            module = self.source / "scripts/lib/test_new.py"
            module.parent.mkdir(parents=True, exist_ok=True)
            module.touch()
            _ = self.git(self.source, "add", str(module))
            _ = self.git(self.source, "commit", "-qm", "Add the named module to the snapshot")
            found = self.run_cli(command=command)
            self.assertNotEqual(found.returncode, 0)
            self.assertEqual(found.stderr, "copies: Fixture reached admission\n")
            admit.assert_called_once()

    def test_gate_started_by_a_shell_in_a_copy_submits_its_commit(self) -> None:
        runtime = self.base / "tools"
        copy_runtime(runtime)
        copy_test_runner(self.source)
        _ = self.git(self.source, "add", "--", *TEST_RUNNER_FILES)
        commit = self.commit_gate_script(f"""\
            from pathlib import Path
            from unittest.mock import patch

            from scripts.copies import copies
            from scripts.production import gate

            def submit(args, command, policy, merge, **_options):
                assert Path(args.repo) == Path.cwd(), args.repo
                assert Path(args.repo) != Path({str(self.source)!r}), args.repo
                assert policy.revision == gate.checked_git(Path.cwd(), "rev-parse", "HEAD")
                assert command == ["./scripts/lib/py", "scripts/production/gate.py",
                                   "--tests-only", "--repo", "{{tree}}"], command
                return 17

            with patch.object(copies, "run_copy", side_effect=submit) as submit_run:
                result = gate.main()
                submit_run.assert_called_once()
            raise SystemExit(result)
            """)
        environment = {key: value for key, value in os.environ.items()
                       if key not in (*CALLER_RUN_VARIABLES, "GATE_PARENT_PID")}
        with mock.patch.dict(os.environ, environment, clear=True):
            result = self.cli("run", "--repo", str(self.source), "--commit", commit, "--item", "L2467",
                              "--", "sh", "-c", 'exec "$@"', "gate-shell", "env",
                              f"VERIFY_SCRIPT_PIN={runtime}", str(runtime / "scripts/lib/py"),
                              "scripts/production/gate.py", "--tests-only")
        self.assertEqual(result.returncode, 17, result.stdout + result.stderr)

    def test_run_refuses_a_module_with_the_scripts_prefix_before_admission(self) -> None:
        _ = self.commit_gate_validator()
        with mock.patch.object(first_step, "admitted_run") as admit:
            result = self.run_cli(command=("./scripts/lib/py", "scripts/production/gate.py",
                                           "--tests-only", "--module", "scripts/lib/test_fixture.py"))
        self.assertEqual(result.returncode, 2)
        self.assertIn("--module 'scripts/lib/test_fixture.py' needs a path under scripts/", result.stderr)
        self.assertIn("lib/test_x.py", result.stderr)
        admit.assert_not_called()

    def test_run_refuses_a_module_absent_from_the_requested_commit_before_admission(self) -> None:
        revision = self.commit_gate_validator()
        test = self.source / "scripts/lib/test_fixture.py"
        test.parent.mkdir(parents=True)
        test.touch()
        _ = self.git(self.source, "add", str(test))
        _ = self.git(self.source, "commit", "-qm", "Add the test module")
        with mock.patch.object(first_step, "admitted_run") as admit:
            result = self.run_cli("--commit", revision, command=(
                "./scripts/lib/py", "scripts/production/gate.py", "--tests-only", "--module", "lib/test_fixture.py"))
        self.assertEqual(result.returncode, 2)
        self.assertIn("--module 'lib/test_fixture.py' does not name a test module", result.stderr)
        admit.assert_not_called()

    def test_run_checks_both_gate_script_spellings_with_a_dot_segment(self) -> None:
        _ = self.commit_gate_validator()
        arguments = ("--tests-only", "--module", "lib/test_missing.py")
        for script in ("./scripts/production/gate.py", "{tree}/./scripts/production/gate.py"):
            with (self.subTest(script=script),
                  mock.patch.object(first_step, "admitted_run",
                                    side_effect=first_step.FirstStepRefused("Fixture reached admission")) as admit):
                result = self.run_cli(command=(sys.executable, script, *arguments))
                admit.assert_not_called()
                self.assertEqual(result.returncode, 2)
                self.assertIn("--module 'lib/test_missing.py' does not name a test module", result.stderr)

    def test_run_admits_a_module_from_the_requested_commit_once(self) -> None:
        _ = self.commit_gate_validator()
        test = self.source / "scripts/lib/test_fixture.py"
        test.parent.mkdir(parents=True)
        test.touch()
        _ = self.git(self.source, "add", str(test))
        _ = self.git(self.source, "commit", "-qm", "Add the test module")
        revision = self.git(self.source, "rev-parse", "HEAD")
        _ = self.git(self.source, "rm", str(test))
        _ = self.git(self.source, "commit", "-qm", "Remove the test module")
        with mock.patch.object(first_step, "admitted_run",
                               side_effect=first_step.FirstStepRefused("Fixture reached admission")) as admit:
            result = self.run_cli("--commit", revision, command=("./scripts/lib/py", "scripts/production/gate.py",
                "--affected", "--module", "lib/test_fixture.py", "--repo", "{tree}"))
        self.assertEqual(result.returncode, 2)
        self.assertEqual(result.stderr, "copies: Fixture reached admission\n")
        admit.assert_called_once()

    def test_run_refuses_an_inner_repo_outside_the_requested_snapshot(self) -> None:
        revision = self.commit_gate_validator()
        test = self.source / "scripts/lib/test_fixture.py"
        test.parent.mkdir()
        test.touch()
        with mock.patch.object(first_step, "admitted_run") as admit:
            result = self.run_cli("--commit", revision, command=(sys.executable, "scripts/production/gate.py",
                "--tests-only", "--module", "lib/test_fixture.py", "--repo", str(self.source)))
        self.assertEqual(result.returncode, 2, result.stdout)
        self.assertIn("The gate --repo must stay in the prepared source.", result.stderr)
        admit.assert_not_called()

    def test_run_refuses_a_repo_path_that_only_matches_the_validation_snapshot(self) -> None:
        _ = self.commit_gate_validator()
        test = self.source / "scripts/lib/test_fixture.py"
        test.parent.mkdir()
        test.touch()
        _ = self.git(self.source, "add", str(test))
        _ = self.git(self.source, "commit", "-qm", "Add the test module")
        for repo in ("../source", "./{tree}"):
            with self.subTest(repo=repo), mock.patch.object(first_step, "admitted_run") as admit:
                result = self.run_cli(command=(sys.executable, "scripts/production/gate.py",
                    "--tests-only", "--module", "lib/test_fixture.py", f"--checkout={repo}"))
                self.assertEqual(result.returncode, 2, result.stdout)
                self.assertIn("Use --repo '{tree}'.", result.stderr)
                admit.assert_not_called()

    def test_run_launches_alternate_gate_script_paths_without_early_validation(self) -> None:
        revision = self.commit_gate_script("""\
            from pathlib import Path
            import sys

            def check_prepared_gate_source(arguments, parser, source):
                raise AssertionError("An alternate script path reached validation")

            assert sys.argv[1:] == ["--targeted", str(Path.cwd())]
            """)
        for script in (str(self.source / "scripts/production/gate.py"),
                       "{tree}/scripts/production/../production/gate.py", "scripts/production/../production/gate.py"):
            with self.subTest(script=script):
                run_gate = mock.Mock(side_effect=launch_copy_fixture)
                admitted = mock.Mock(spec=first_step.FirstStepAdmission, run_gate=run_gate)
                with mock.patch.object(first_step, "admitted_run", return_value=nullcontext(admitted)) as admit:
                    result = self.run_cli("--commit", revision,
                                          command=(sys.executable, script, "--targeted", "{tree}"))
                self.assertEqual(result.returncode, 0, result.stderr)
                admit.assert_called_once()
                run_gate.assert_called_once()

    def test_run_checks_only_the_requested_module_paths(self) -> None:
        _ = self.commit_gate_validator()
        named = self.source / "scripts/lib/test_fixture.py"
        named.parent.mkdir()
        named.touch()
        unrelated = self.source / "scripts/test_unrelated.py"
        unrelated.touch()
        _ = self.git(self.source, "add", str(named), str(unrelated))
        _ = self.git(self.source, "commit", "-qm", "Add the fixture modules")
        with mock.patch.object(first_step, "admitted_run",
                               side_effect=first_step.FirstStepRefused("Fixture reached admission")) as admit:
            result = self.run_cli(command=(sys.executable, "scripts/production/gate.py",
                "--tests-only", "--module", "lib/test_fixture.py"))
        self.assertEqual(result.returncode, 2)
        self.assertEqual(result.stderr, "copies: Fixture reached admission\n")
        admit.assert_called_once()

    def test_run_uses_the_gate_parser_from_the_requested_revision(self) -> None:
        revision = self.commit_gate_script("""\
            def check_prepared_gate_source(arguments, parser, source):
                parser.add_argument("--selected-option", action="store_true", required=True)
                parser.parse_args(arguments)
            """)
        _ = self.commit_gate_validator()
        command = (sys.executable, "scripts/production/gate.py")
        with mock.patch.object(first_step, "admitted_run",
                               side_effect=first_step.FirstStepRefused("Fixture reached admission")) as admit:
            refused = self.run_cli("--commit", revision, command=command)
            self.assertEqual(refused.returncode, 2)
            self.assertIn("the following arguments are required: --selected-option", refused.stderr)
            admit.assert_not_called()
            result = self.run_cli("--commit", revision, command=(*command, "--selected-option"))
        self.assertEqual(result.returncode, 2)
        self.assertEqual(result.stderr, "copies: Fixture reached admission\n")
        admit.assert_called_once()

    def test_run_preserves_a_legacy_gate_without_a_validator(self) -> None:
        revision = self.commit_gate_script("""\
            import argparse

            assert __name__ == "__main__"
            parser = argparse.ArgumentParser()
            parser.add_argument("--targeted", action="store_true", required=True)
            parser.parse_args()
            """)
        _ = self.commit_gate_validator()
        run_gate = mock.Mock(side_effect=launch_copy_fixture)
        admitted = mock.Mock(spec=first_step.FirstStepAdmission, run_gate=run_gate)
        with mock.patch.object(first_step, "admitted_run", return_value=nullcontext(admitted)) as admit:
            result = self.run_cli("--commit", revision,
                                  command=(sys.executable, "scripts/production/gate.py", "--targeted"))
        self.assertEqual(result.returncode, 0, result.stderr)
        admit.assert_called_once()
        run_gate.assert_called_once()

    def test_run_does_not_validate_an_unrelated_gate_script_or_module(self) -> None:
        _ = self.commit_gate_validator()
        vendor_script = "vendor/tool/scripts/production/gate.py"
        for name in ("tools/gate.py", vendor_script):
            script = self.source / name
            script.parent.mkdir(parents=True)
            _ = script.write_text("import sys\nassert sys.argv[1:] == ['--report']\n")
            _ = self.git(self.source, "add", str(script))
        _ = self.git(self.source, "commit", "-qm", "Add the report commands")
        for program in (("tools/gate.py",), ("-m", "tools.gate"), (vendor_script,)):
            with self.subTest(program=program):
                run_gate = mock.Mock(side_effect=launch_copy_fixture)
                admitted = mock.Mock(spec=first_step.FirstStepAdmission, run_gate=run_gate)
                with mock.patch.object(first_step, "admitted_run", return_value=nullcontext(admitted)):
                    result = self.run_cli(command=(sys.executable, *program, "--report"))
                self.assertEqual(result.returncode, 0, result.stderr)
                run_gate.assert_called_once()

    def test_run_passes_qualified_gate_module_arguments_to_the_child(self) -> None:
        _ = self.commit_gate_script("""\
            import sys

            def check_prepared_gate_source(arguments, parser, source):
                raise AssertionError("A module invocation reached validation")

            assert sys.argv[1:] == ["--tests-only", "--module", "x"]
            """)
        run_gate = mock.Mock(side_effect=launch_copy_fixture)
        admitted = mock.Mock(spec=first_step.FirstStepAdmission, run_gate=run_gate)
        command = (sys.executable, "-m", "scripts.production.gate")
        with mock.patch.object(first_step, "admitted_run", return_value=nullcontext(admitted)) as admit:
            refused = self.run_cli(command=(*command, "--module", "x"))
            self.assertEqual(refused.returncode, 2)
            self.assertEqual(refused.stderr, "copies: --module needs --tests-only or --affected\n")
            admit.assert_not_called()
            result = self.run_cli(command=(*command, "--tests-only", "--module", "x"))
        self.assertEqual(result.returncode, 0, result.stderr)
        admit.assert_called_once()
        run_gate.assert_called_once()

    def test_run_launches_the_qualified_gate_without_a_prepared_handoff(self) -> None:
        revision = self.commit_gate_script(f"""\
            import os
            from pathlib import Path
            import sys

            def parse(arguments, parser):
                parser.add_argument("--repo")
                return parser.parse_args(arguments)

            def check_prepared_gate_source(arguments, parser, source):
                parse(arguments, parser)

            if __name__ == "__main__":
                import argparse

                root = Path.cwd()
                assert Path(__file__).parents[2] == root
                assert parse(sys.argv[1:], argparse.ArgumentParser()).repo == str(root)
                assert {copies.PREPARED_GATE_FD!r} not in os.environ
            """)
        _ = self.commit_gate_script("raise SystemExit(9)\n")
        run_gate = mock.Mock(side_effect=launch_copy_fixture)
        admitted = mock.Mock(spec=first_step.FirstStepAdmission, run_gate=run_gate)
        with mock.patch.object(first_step, "admitted_run", return_value=nullcontext(admitted)):
            result = self.run_cli("--commit", revision,
                command=(sys.executable, "-m", "scripts.production.gate", "--repo", "{tree}"))
        self.assertEqual(result.returncode, 0, result.stderr)
        run_gate.assert_called_once()

    def test_run_prints_gate_help_without_admission(self) -> None:
        _ = self.commit_gate_validator()
        with mock.patch.object(first_step, "admitted_run") as admit:
            result = self.run_cli(command=(sys.executable, "scripts/production/gate.py", "--help"))
        self.assertEqual(result.returncode, 0)
        self.assertIn("usage: gate.py", result.stdout)
        admit.assert_not_called()

    def test_run_uses_tree_cwd_substitution_and_command_exit_status(self) -> None:
        output = self.base / "command-result.json"
        evidence = self.base / "build-evidence.json"
        # A shell writer starts no Python process, so each case costs one start less.
        program = dedent("""\
            printf '["%s", "%s"]' "$(pwd -P)" "$2" > "$1"
            built=target
            mkdir -p "$built/debug" "$built/release"
            printf 'binary\\000x' > "$built/debug/x"
            chmod 751 "$built/debug/x"
            printf 'binary\\000y' > "$built/release/y"
            chmod 705 "$built/release/y"
            mkdir -p "$built/debug/broken"
            printf '["%s", "%s"]' "$(git rev-parse HEAD)" "$(pwd -P)/target" > "$3"
            exit "$4"
            """)
        verifier = self.base / "verify.sh"
        _ = verifier.write_text(dedent("""\
            python=$1 script=$2 program=$3
            shift 3
            tree=$(git write-tree)
            exec "$python" "$script" hold --repo "$COPIES_STEP_SOURCE" --tree "$tree" \
                -- sh -euc "$program" writer "$@"
            """))
        copy_write = program.replace("built=target", 'built="$CARGO_TARGET_DIR"')
        cases = (
            ("plain", (), 7, False),
            ("published", ("target/debug/x", "target/release/y"), 0, False),
            ("command-failed", ("target/debug/x", "target/release/y"), 7, False),
            ("applied", ("target/debug/x",), 0, True),
            ("partly-built", ("target/debug/x", "target/debug/missing"), 7, False),
            ("not-built", ("target/debug/missing",), 0, False),
            ("not-built-command-failed", ("target/debug/missing",), 7, False),
            ("copy-failed", ("target/debug/x", "target/debug/broken"), 0, False),
            ("copy-and-command-failed", ("target/debug/x", "target/debug/broken"), 7, False),
            ("retained-copy-file", ("target/debug/x",), 0, False),
            ("touched-copy-file", ("target/debug/x",), 0, False),
            ("explicit-target-dir", ("target/debug/x",), 0, False),
            ("two-changed-target-dirs", ("target/debug/x",), 0, False),
            ("metadata-only", ("target/debug/x",), 0, False),
            ("copy-symlink-loop", ("target/debug/loop", "report.txt"), 0, False),
            ("replaced-copy-symlink-loop", ("target/debug/loop",), 0, False),
        )
        for label, requested, command_exit, apply in cases:
            with self.subTest(case=label):
                previous_target = self.gates / "1/target"
                if previous_target.is_dir():
                    shutil.rmtree(previous_target)
                options = [part for path in requested for part in ("--publish", path)]
                if apply:
                    _ = (self.source / "untracked.txt").write_text("gate publication\n")
                    options.extend(("--apply-uncommitted", str(self.source)))
                folders_before = {folder.path for folder in scratch.folders()}
                arguments = (str(output), "checkout={tree}/tracked.txt", str(evidence), str(command_exit))
                if label in ("retained-copy-file", "touched-copy-file", "metadata-only", "copy-symlink-loop",
                             "replaced-copy-symlink-loop"):
                    with copies.standing(self.owner_id, self.source, copies.CommittedSource(self.head)) as copy:
                        old = copy / "target/debug/x"
                        old.parent.mkdir(parents=True, exist_ok=True)
                        _ = old.write_bytes(b"old binary")
                        if label in ("copy-symlink-loop", "replaced-copy-symlink-loop"):
                            loop = old.with_name("loop")
                            loop.unlink(missing_ok=True)
                            loop.symlink_to(loop.name)
                    touch = "touch target/debug/x\n"
                    copy_command = copy_write
                    if label == "touched-copy-file":
                        copy_command = touch + copy_write
                    elif label == "metadata-only":
                        copy_command = touch
                    elif label == "copy-symlink-loop":
                        copy_command = "printf 'step report\\n' > report.txt"
                    elif label == "replaced-copy-symlink-loop":
                        copy_command = dedent("""\
                            rm target/debug/loop
                            printf replacement > target/debug/loop
                            """)
                    result = self.run_cli(*options, command=(
                        "sh", "-eu", str(verifier), sys.executable,
                        str(Path(copies.__file__).resolve()), copy_command, *arguments,
                    ))
                    self.assertEqual(result.returncode, 0, result.stderr)
                    published = [Path(line.removeprefix("published: ").rsplit(" ", 1)[0])
                                 for line in result.stdout.splitlines() if line.startswith("published: ")]
                    if label == "metadata-only":
                        self.assertEqual(published, [])
                    elif label == "copy-symlink-loop":
                        self.assertEqual([path.name for path in published], ["report.txt"], result.stderr)
                        self.assertEqual(published[0].read_text(), "step report\n")
                    elif label == "replaced-copy-symlink-loop":
                        self.assertEqual([path.name for path in published], ["loop"], result.stderr)
                        self.assertEqual(published[0].read_bytes(), b"replacement")
                    else:
                        self.assertEqual(len(published), 1, result.stderr)
                        self.assertEqual(published[0].read_bytes(), b"binary\x00x")
                    expected = b"binary\x00x" if label in ("retained-copy-file", "touched-copy-file") else b"old binary"
                    self.assertEqual(old.read_bytes(), expected)
                    continue
                if label in ("explicit-target-dir", "two-changed-target-dirs"):
                    inherited = self.base / label
                    stale = inherited / "debug/x"
                    stale.parent.mkdir(parents=True)
                    _ = stale.write_bytes(b"stale inherited binary")
                    # The last argument names the target folder, after "--target-dir".
                    target_program = program.replace("built=target", 'built="$6"')
                    target_directory = "target"
                    if label == "two-changed-target-dirs":
                        target_directory = "target/override"
                        target_program = (
                            'mkdir -p "$CARGO_TARGET_DIR/debug"\n'
                            + "printf 'new default binary' > \"$CARGO_TARGET_DIR/debug/x\"\n"
                            + target_program)
                    with mock.patch.dict(os.environ, {"CARGO_TARGET_DIR": str(inherited)}):
                        result = self.run_cli(*options, command=(
                            "sh", "-euc", target_program, "writer", *arguments, "--target-dir", target_directory,
                        ))
                    self.assertEqual(result.returncode, 0, result.stderr)
                    published = [Path(line.removeprefix("published: ").rsplit(" ", 1)[0])
                                 for line in result.stdout.splitlines() if line.startswith("published: ")]
                    self.assertEqual(len(published), 1, result.stderr)
                    self.assertEqual(published[0].read_bytes(), b"binary\x00x")
                    self.assertEqual(stale.read_bytes(), b"stale inherited binary")
                    continue
                result = self.run_cli(*options, command=("sh", "-euc", program, "writer", *arguments))
                self.assertEqual(result.returncode, command_exit, result.stderr)
                row = cast(list[str], json.loads(output.read_text()))
                checkout = Path(row[0])
                self.assertEqual(row, [str(checkout), f"checkout={checkout}/tracked.txt"])
                self.assertEqual(checkout, self.gates / "1")
                self.assertEqual(build_folders.build_folder_state(checkout), "free")
                commit, target = cast(list[str], json.loads(evidence.read_text()))
                self.assertEqual(Path(target), checkout / "target")
                if apply:
                    self.assertNotEqual(commit, self.head)
                else:
                    self.assertEqual(commit, self.head)
                lines = [line for line in result.stdout.splitlines() if line.startswith("published: ")]
                folders_after = {folder.path for folder in scratch.folders()}
                if "target/debug/broken" in requested:
                    self.assertIn("copies: publish:", result.stderr)
                    self.assertIn("Is a directory", result.stderr)
                    self.assertEqual(lines, [], result.stdout)
                    self.assertEqual(folders_after, folders_before)
                    continue
                missing = [path for path in requested if path.endswith("/missing")]
                self.assertEqual(result.stderr.splitlines(),
                                 [f"copies: publish: {path} not built" for path in missing])
                built = [path for path in requested if path not in missing]
                self.assertEqual(len(lines), len(built), result.stdout)
                if not built:
                    self.assertEqual(folders_after, folders_before)
                    continue
                published = [Path(line.removeprefix("published: ").rsplit(" ", 1)[0]) for line in lines]
                publication = published[0].parent
                self.assertEqual(folders_after - folders_before, {publication})
                self.assertTrue(publication.is_relative_to(self.base / "scratch"))
                self.assertFalse(publication.is_relative_to(checkout))
                self.assertEqual([path.parent for path in published], [publication] * len(built))
                self.assertEqual([path.name for path in published], [Path(path).name for path in built])
                self.assertEqual([line.rsplit(" ", 1)[1] for line in lines], [commit] * len(built))
                record = scratch.task_of(publication)
                assert isinstance(record, copy_record.Registered)
                self.assertTrue(record.fields["throwaway"])
                self.assertTrue(record.task.startswith("until:"))
                manifest = cast(dict[str, object], json.loads((publication / "manifest.json").read_text()))
                self.assertEqual(manifest, {
                    "repository": self.source.name, "commit": commit, "command_exit": command_exit,
                    "files": [path.name for path in published],
                })
                files = {"target/debug/x": (b"binary\x00x", 0o751), "target/release/y": (b"binary\x00y", 0o705)}
                expected = [files[relative] for relative in built]
                copies.remove_trees(self.owner_id)
                for path, (content, mode) in zip(published, expected, strict=True):
                    self.assertTrue(path.is_absolute())
                    self.assertFalse(path.is_symlink())
                    self.assertTrue(stat.S_ISREG(path.stat().st_mode))
                    self.assertEqual(path.read_bytes(), content)
                    self.assertEqual(stat.S_IMODE(path.stat().st_mode), mode)

    def test_list_reports_tree_owner_repo_commit_busy_pid_and_target_size(self) -> None:
        mirror = remote_copy_records.RemoteMirror(self.owner_id, copies.SelectedRepository(self.source.name),
                                     'remote-host', 'mirror/mixed-records', 'former-holder')
        for layout in ('local-only', 'mixed'):
            with self.subTest(layout=layout):
                if layout == 'mixed':
                    copies.register_remote(mirror)
                with copies.standing(self.owner_id, self.source, copies.CommittedSource(self.head)) as tree:
                    result = self.cli('list')
                    self.assertEqual(result.returncode, 0, result.stderr)
                    line = next(line for line in result.stdout.splitlines() if str(tree) in line)
                    for value in ('copy-owner', 'origin', self.head[:7], 'busy', str(os.getpid())):
                        self.assertIn(value, line)
                    self.assertIn(f'\t{host_name()}\t', line)
                result = self.cli('list')
                self.assertEqual(result.returncode, 0, result.stderr)
                line = next(line for line in result.stdout.splitlines() if str(tree) in line)
                self.assertIn('idle', line)
                self.assertRegex(line, r'\s\d+(?:\.\d+)?[KMGTPE]?B?\s*$')
                lines = result.stdout.splitlines()
                columns = lines[0].split('	')
                self.assertEqual(columns, ['number', 'owner', 'repository', 'host', 'path', 'session',
                                           'commit', 'state', 'holder_pid', 'target'])
                rows = [dict(zip(columns, row.split('	'), strict=True)) for row in lines[1:]]
                self.assertEqual([row['number'] for row in rows], ['1'] if layout == 'local-only' else ['1', '2'])
                if layout == 'mixed':
                    remote = next(row for row in rows if row['path'] == mirror.path)
                    self.assertEqual((remote['owner'], remote['repository'], remote['host']),
                                     ('copy-owner', self.source.name, 'remote-host'))
                    self.assertEqual((remote['state'], remote['session'], remote['holder_pid']),
                                     expected_remote_lease_columns('idle', '-', '-'))

    def test_list_owner_display_preserves_gate_folder_names(self) -> None:
        for staff_read in ('readable', 'unreadable'):
            with self.subTest(staff=staff_read), ExitStack() as contexts:
                with copies.standing(self.owner_id, self.source, copies.CommittedSource(self.head)) as tree:
                    _ = staff.rename(staff.StaffId(self.owner_id), 'renamed')
                    if staff_read == 'unreadable':
                        _ = cast(object, contexts.enter_context(mock.patch.dict(os.environ, {'STAFF_FILE': str(self.base)})))
                    before = self.snapshot(tree)
                    result = self.cli('list')
                    self.assertEqual(result.returncode, 0, result.stderr)
                    self.assertEqual(tree.name, '1')
                    self.assertEqual(self.snapshot(tree), before)
                    self.assertIn(f"\t{tree.parent.name}\t", result.stdout)

    def test_remove_refuses_busy_tree_then_deletes_both_idle_trees_and_repeats(self) -> None:
        with copies.standing(self.owner_id, self.source, copies.CommittedSource(self.head)) as first:
            with copies.standing(self.owner_id, self.source, copies.CommittedSource(self.head)) as second:
                result = self.cli('remove', '--repo', str(self.source))
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual([line.split(': ', 1)[0] for line in result.stdout.splitlines()],
                                 [f'selected {first}', f'kept {first}', f'selected {second}', f'kept {second}'])
                self.assertTrue(first.is_dir())
                self.assertTrue(second.is_dir())
                self.assertEqual(build_folders.build_folder_state(first), 'held')
                self.assertEqual(build_folders.build_folder_state(second), 'held')
        result = self.cli('remove', '--repo', str(self.source))
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout.splitlines(),
                         [f'selected {first}', f'removed {first}', f'selected {second}', f'removed {second}'])
        self.assertFalse(first.exists())
        self.assertFalse(second.exists())
        repeated = self.cli('remove', '--repo', str(self.source))
        self.assertEqual(repeated.returncode, 0, repeated.stderr)
        self.assertEqual(repeated.stdout.splitlines(), [
            "No copies selected. Use copies.py remove --copy PATH to request a specific copy.",
        ])

    def test_remove_reports_selected_and_removed_copies(self) -> None:
        with copies.standing(self.owner_id, self.source, copies.CommittedSource(self.head)) as numbered:
            pass
        with registered_workspace(self.owner_id, self.source, self.head, name="worker", branch="worker") as workspace:
            pass
        mirror = remote_copy_records.RemoteMirror(self.owner_id, copies.SelectedRepository(self.source.name),
                                     "remote-host", "mirror/worker", "fixture")
        copies.register_remote(mirror)

        with mock.patch.object(copies, "request_mirror_removal") as request:
            result = self.cli("remove")

        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout.splitlines(), [
            f"selected {numbered}",
            f"removed {numbered}",
            f"selected {mirror.host}:{mirror.path}",
            f"removed {mirror.host}:{mirror.path}",
            f"selected {workspace}",
            f"removed {workspace}",
        ])
        request.assert_called_once_with(mirror, mode=copies.MirrorRemovalMode.REMOVE,
                                        retirement=remote_copy_records.ORDINARY_COPY_REMOVAL)
        self.assertFalse(numbered.exists())
        self.assertFalse(workspace.exists())
        self.assertFalse(remote_copy_records.remote_record_path(mirror).exists())

    def test_remove_reports_an_empty_selection(self) -> None:
        with copies.standing("other-unit", self.source, copies.CommittedSource(self.head)) as other:
            pass
        result = self.cli("remove")
        self.assertEqual((result.returncode, result.stderr), (0, ""))
        self.assertEqual(result.stdout.splitlines(), [
            "No copies selected. Use copies.py remove --copy PATH to request a specific copy.",
        ])
        self.assertTrue(other.is_dir())

    def test_remove_writes_one_build_log_row_for_each_released_copy(self) -> None:
        from scripts.buildlog import record

        with copies.standing(self.owner_id, self.source, copies.CommittedSource(self.head)) as tree:
            pass
        with mock.patch.object(record, "sweep_trim") as sweep_trim, redirect_stdout(io.StringIO()) as output:
            copies.release_unit_copies(tree.parent.name, self.source)
        self.assertEqual(sweep_trim.call_args_list, [
            mock.call(str(tree), 0, "whole", "copy release", mock.ANY, outcome="intent"),
            mock.call(str(tree), mock.ANY, "whole", "copy release", mock.ANY),
        ])
        self.assertEqual(output.getvalue(), f"removed {tree}\n")
        self.assertFalse(tree.exists())

    @unittest.skipUnless(sys.platform == "linux", "requires Linux process evidence")
    def test_remove_ignores_an_unreadable_pid(self) -> None:
        with copies.standing(self.owner_id, self.source, copies.CommittedSource(self.head)) as tree:
            pass
        proc = Path(tmp_sweep.PROC_DIR)
        pid = 2**22
        (proc / str(pid)).mkdir()
        (proc / "self").mkdir()
        _ = (proc / "self/status").write_text(f"NSpid:\t{os.getpid()}\n")
        scan = tmp_sweep.removal_process_paths(str(tree))
        assert isinstance(scan, tmp_sweep.ProcessUsesKnown)
        self.assertEqual(scan.unreadable_process_pids, (pid,))
        with mock.patch.object(os, "kill", return_value=None) as probe:
            removed = self.cli("remove", "--repo", str(self.source))
        probe.assert_not_called()
        self.assertEqual(removed.returncode, 0, removed.stderr)
        self.assertEqual(removed.stdout.splitlines(), [f"selected {tree}", f"removed {tree}"])
        self.assertFalse(tree.exists())

    def test_owner_removal_deletes_a_gate_while_its_workspace_is_live(self) -> None:
        with copies.standing(self.owner_id, self.source, copies.CommittedSource(self.head)) as gate:
            pass
        with registered_workspace(self.owner_id, self.source, self.head, name="live", branch="worker") as tree:
            with self.assertRaises(copies.CopyError) as refusal:
                copies.remove_trees(self.owner_id)
            self.assertIn(str(tree), str(refusal.exception))
            self.assertEqual(len(str(refusal.exception).splitlines()), 1)
            self.assertTrue(gate.exists())
            self.assertEqual(self.git(tree, "rev-parse", "HEAD"), self.head)
            record = scratch.task_of(tree)
            assert isinstance(record, copy_record.Registered)
            self.assertNotIn("ended_task", record.fields)

    def idle_gate_source(self) -> Path:
        with copies.standing(self.owner_id, self.source, copies.CommittedSource(self.head)) as gate:
            return gate

    def test_owner_removal_preserves_a_gate_and_its_busy_workspace_borrower(self) -> None:
        gate = self.idle_gate_source()
        with registered_workspace(self.owner_id, gate, self.head, name='borrower', branch='worker') as tree:
            with self.assertRaises(copies.CopyError) as refusal:
                copies.remove_trees(self.owner_id)
            self.assertIn(str(tree), str(refusal.exception))
            self.assertTrue(gate.exists())
            self.assertEqual(self.git(tree, 'rev-parse', 'HEAD'), self.head)
            record = scratch.task_of(tree)
            assert isinstance(record, copy_record.Registered)
            self.assertNotIn('ended_task', record.fields)

    def test_owner_removal_deletes_an_idle_workspace_before_its_gate_source(self) -> None:
        gate = self.idle_gate_source()
        with registered_workspace(self.owner_id, gate, self.head, name="borrower", branch="worker") as tree:
            pass
        copies.remove_trees(self.owner_id)
        self.assertFalse(tree.exists())
        self.assertTrue(gate.exists())

    def test_owner_removal_preserves_a_gate_borrowed_by_another_owners_workspace(self) -> None:
        gate = self.idle_gate_source()
        with registered_workspace('other-unit', gate, self.head, name='borrower', branch='worker') as tree:
            pass
        copies.remove_trees(self.owner_id)
        self.assertTrue(gate.exists())
        self.assertEqual(self.git(tree, 'rev-parse', 'HEAD'), self.head)
        record = scratch.task_of(tree)
        assert isinstance(record, copy_record.Registered)
        self.assertNotIn('ended_task', record.fields)

    def test_owner_removal_reads_relative_alternates_despite_a_damaged_workspace_record(self) -> None:
        gate = self.idle_gate_source()
        with registered_workspace(self.owner_id, gate, self.head, name='borrower', branch='worker') as tree:
            pass
        objects = tree / '.git/objects'
        common = Path(self.git(gate, 'rev-parse', '--path-format=absolute', '--git-common-dir'))
        _ = (objects / 'info/alternates').write_text(os.path.relpath(common / 'objects', objects) + '\n')
        record = tree / copy_record.RECORD
        _ = record.write_text('{invalid')
        with self.assertRaises(copies.CopyError) as refusal:
            copies.remove_trees(self.owner_id)
        self.assertIn(str(record), str(refusal.exception))
        self.assertTrue(gate.exists())
        self.assertEqual(self.git(tree, 'rev-parse', 'HEAD'), self.head)

    def test_owner_removal_checks_the_borrowed_path_of_a_gate_tombstone(self) -> None:
        gate = self.idle_gate_source()
        with registered_workspace('other-unit', gate, self.head, name='borrower', branch='worker') as tree:
            pass
        legacy = self.base / 'old-gate.removing'
        legacy.mkdir(parents=True)
        _ = (legacy / 'source.txt').write_text('legacy work')
        copies.remove_trees(self.owner_id)
        self.assertTrue(gate.exists())
        self.assertEqual((legacy / 'source.txt').read_text(), 'legacy work')
        self.assertEqual(self.git(tree, 'rev-parse', 'HEAD'), self.head)

    def test_owner_removal_deletes_an_idle_repository_while_another_gate_is_busy(self) -> None:
        other = self.base / 'other-repository'
        _ = self.git(self.base, 'clone', '-q', str(self.source), str(other))
        _ = self.git(other, 'remote', 'set-url', 'origin', 'https://example.invalid/other.git')
        with copies.standing(self.owner_id, self.source, copies.CommittedSource(self.head)) as busy:
            with copies.standing(self.owner_id, other, copies.CommittedSource('HEAD')) as idle:
                pass
            copies.remove_trees(self.owner_id)
            self.assertTrue(idle.exists())
            self.assertEqual(build_folders.build_folder_state(idle), 'free')
            self.assertEqual(build_folders.build_folder_state(busy), 'held')
        copies.remove_trees(self.owner_id)
        self.assertTrue(busy.exists())

    def test_remove_cli_reports_a_kept_workspace_and_a_removed_gate(self) -> None:
        with copies.standing(self.owner_id, self.source, copies.CommittedSource(self.head)) as gate:
            pass
        with registered_workspace(self.owner_id, self.source, self.head, name="live", branch="worker") as tree:
            result = self.cli("remove")
            self.assertEqual(result.returncode, 2, result.stderr)
            self.assertIn(str(tree), result.stderr)
            self.assertEqual(result.stdout.splitlines(), [f"selected {gate}", f"removed {gate}", f"selected {tree}"])
            self.assertFalse(gate.exists())
            self.assertFalse(build_folders.lease_path(gate).exists())
            self.assertEqual(self.git(tree, "rev-parse", "HEAD"), self.head)

    def test_owner_removal_reports_each_workspace_with_unsaved_work_on_a_separate_line(self) -> None:
        trees: list[Path] = []
        for name in ("first", "second"):
            with registered_workspace(self.owner_id, self.source, self.head, name=name, branch="worker") as tree:
                _ = (tree / "tracked.txt").write_text(f"unsaved {name}\n")
                trees.append(tree)
        with self.assertRaises(copies.CopyError) as refusal:
            copies.remove_trees(self.owner_id)
        failures = str(refusal.exception).splitlines()
        self.assertEqual(len(failures), 2, str(refusal.exception))
        for tree, failure in zip(trees, failures, strict=True):
            self.assertIn(str(tree), failure)
            self.assertIn("kept", failure)
            self.assertEqual((tree / "tracked.txt").read_text(), f"unsaved {tree.name}\n")
        refs = self.git(self.source, "for-each-ref", "--format=%(refname)", "refs/rescue/").splitlines()
        self.assertEqual(len(refs), 2)
        self.assertEqual({self.git(self.source, "show", ref + ":tracked.txt") for ref in refs},
                         {"unsaved first", "unsaved second"})

    def test_owner_removal_covers_repositories_and_editable_copies(self) -> None:
        other = ImmutableGitSeed.create(self.base / "other", "main", "Gate Tests",
                                        "gate-tests@example.invalid", {"Cargo.toml": "[workspace]\n", "other.txt": "content"}).checkout
        other = other.rename(other.with_name("other-repository"))
        _ = self.git(other, "remote", "set-url", "origin", "https://example.invalid/other.git")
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

    def test_owner_removal_retries_busy_and_interrupted_trees_without_a_source(self) -> None:
        with registered_workspace(self.owner_id, self.source, self.head, name='removal-retry', branch='removal-retry') as tree:
            result = self.cli('remove')
            self.assertEqual(result.returncode, 2, result.stderr)
            self.assertIn('busy', result.stderr)
            self.assertTrue(tree.exists())
        with mock.patch.object(scratch, 'remove', side_effect=OSError('interrupted owner removal')):
            result = self.cli('remove')
        self.assertEqual(result.returncode, 2, result.stderr)
        self.assertIsInstance(scratch.pending_removal(tree), copy_record.Registered)
        _ = self.git(tree, "repack", "-a", "-d")
        (tree / ".git/objects/info/alternates").unlink()
        shutil.rmtree(self.source)
        result = self.cli('remove')
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertFalse(tree.exists())
        self.assertEqual(self.cli('remove').returncode, 0)

    def test_owner_removal_finishes_a_deleted_editable_copy(self) -> None:
        with registered_workspace(self.owner_id, self.source, self.head,
                              name="deleted-worker", branch="worker") as tree:
            pass
        record = scratch.task_of(tree)
        assert isinstance(record, copy_record.Registered)
        _ = scratch.hold(tree, record.task, "keep the worker during its run")
        delete = scratch.remove

        def interrupt(path: Path) -> None:
            delete(path)
            raise OSError("interrupted after folder deletion")

        with mock.patch.object(scratch, "remove", side_effect=interrupt):
            result = self.cli("remove")
        self.assertEqual(result.returncode, 2, result.stderr)
        self.assertFalse(tree.exists())
        self.assertTrue(scratch.removal_mark(tree).exists())
        result = self.cli("remove")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertFalse(scratch.removal_mark(tree).exists())
        self.assertNotIn(str(tree), scratch.holds())
        self.assertEqual(self.cli("remove").returncode, 0)

    def test_busy_editable_copy_identifies_its_holder(self) -> None:
        with registered_workspace(self.owner_id, self.source, self.head,
                              name="busy-worker", branch="worker") as tree:
            with mock.patch.object(sessions, "running_sessions", return_value=[]):
                result = self.cli("remove")
            self.assertEqual(result.returncode, 2, result.stderr)
            self.assertIn(str(tree), result.stderr)
            self.assertIn(f"pid {os.getpid()}", result.stderr)

    def test_repository_removal_skips_a_workspace_with_a_deleted_source(self) -> None:
        other = ImmutableGitSeed.create(self.base / "other", "main", "Gate Tests",
                                        "gate-tests@example.invalid", {"Cargo.toml": "[workspace]\n", "other.txt": "content"}).checkout
        other = other.rename(other.with_name("unrelated-repository"))
        with registered_workspace(self.owner_id, other, "HEAD", name="other-worker", branch="worker") as kept:
            pass
        with copies.standing(self.owner_id, self.source, copies.CommittedSource(self.head)) as tree:
            pass
        shutil.rmtree(other)
        result = self.cli("remove", "--repo", str(self.source))
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertFalse(tree.exists())
        self.assertTrue(kept.exists())

    def test_explicit_repository_scopes_select_only_the_requested_repository(self) -> None:
        with copies.standing(self.owner_id, self.source, copies.CommittedSource(self.head)) as tree:
            pass
        copies.remove_trees(self.owner_id, copies.SelectedRepository(self.source.name))
        self.assertTrue(tree.exists())
        copies.remove_trees(self.owner_id, copies.AllRepositories())

    def test_owner_removal_requires_a_repository_scope_in_the_python_api(self) -> None:
        with copies.standing(self.owner_id, self.source, copies.CommittedSource(self.head)) as tree:
            pass
        for value in ("", str(self.source), self.source):
            with self.subTest(value=value), self.assertRaisesRegex(copies.CopyError, "repository scope"):
                copies.remove_trees(self.owner_id, cast(copies.RepositoryScope, cast(object, value)))
            self.assertTrue(tree.exists())
        copies.remove_trees(self.owner_id, copies.AllRepositories())
        self.assertTrue(tree.exists())

    def test_owner_removal_allows_an_ordinary_copy_with_a_crate_name(self) -> None:
        with registered_workspace(self.owner_id, self.source, self.head, name="crate-notes", branch="notes") as tree:
            pass
        copies.remove_trees(self.owner_id)
        self.assertFalse(tree.exists())
        for stage in ("integrated", "abandoned"):
            with self.subTest(crate_stage=stage):
                name = "crate-" + stage
                terminal = copies.workspace_path(self.owner_id, self.source, name)
                active = copies.workspace_path(self.owner_id, self.source, name + "-active")
                manifest_path = self.base / (name + ".json")
                crates = {"terminal": {"checkout": str(terminal), "stage": stage},
                          "active": {"checkout": str(active), "stage": "selected"}}
                manifest = {"version": 2, "canonical": str(self.source), "base": self.head, "crates": crates}
                _ = manifest_path.write_text(json.dumps(manifest))
                with registered_workspace(self.owner_id, self.source, self.head, name=name,
                                      branch="worker", run_manifest=manifest_path):
                    pass
                with registered_workspace(self.owner_id, self.source, self.head, name=name + "-active",
                                      branch="worker", run_manifest=manifest_path):
                    pass
                with self.assertRaisesRegex(copies.CopyError, "not terminal") as refused:
                    copies.remove_trees(self.owner_id)
                self.assertIn(str(active), str(refused.exception))
                self.assertFalse(terminal.exists())
                self.assertTrue(active.exists())
                crates["active"]["stage"] = "abandoned"
                _ = manifest_path.write_text(json.dumps(manifest))
                copies.remove_trees(self.owner_id)
                self.assertFalse(active.exists())

    def test_owner_removal_preserves_a_crate_copy_without_terminal_evidence(self) -> None:
        name = "crate-recovery"
        tree = copies.workspace_path(self.owner_id, self.source, name)
        manifest_path = self.base / "crate-recovery.json"
        manifest = json.dumps({
            "version": 2, "canonical": str(self.source), "base": self.head,
            "crates": {"sample": {"checkout": str(tree), "stage": "selected"}},
        })
        _ = manifest_path.write_text(manifest)
        with registered_workspace(self.owner_id, self.source, self.head, name=name, branch="worker",
                                  run_manifest=manifest_path) as worker:
            self.assertEqual(worker, tree)
        _ = scratch.hold(tree, f"gate:{name}", copies.LEGACY_WORKER_HOLD_REASON)
        scratch.hand_over(tree, self.owner_id, "gate:changed-task")
        record = scratch.task_of(tree)
        assert isinstance(record, copy_record.Registered)

        with self.subTest(evidence="blank run link"):
            _ = scratch.update_record(tree, lambda _: {**record.fields, "crate_run": ""})
            with self.assertRaisesRegex(copies.CopyError, "repair crate run link"):
                copies.remove_trees(self.owner_id)
            self.assertTrue(tree.is_dir())
            self.assertEqual(manifest_path.read_text(), manifest)
            self.assertIn(str(tree), scratch.holds())
        _ = scratch.update_record(tree, lambda _: record.fields.copy())

        for evidence in ("missing", "corrupt"):
            with self.subTest(evidence=evidence):
                if evidence == "missing":
                    manifest_path.unlink()
                else:
                    _ = manifest_path.write_text("{invalid")
                with self.assertRaisesRegex(copies.CopyError, "repair crate run") as refused:
                    copies.remove_trees(self.owner_id)
                self.assertIn(str(manifest_path), str(refused.exception))
                self.assertTrue(tree.is_dir())
            _ = manifest_path.write_text(manifest)

        with mock.patch.object(scratch, "remove", side_effect=OSError("interrupted removal")):
            with self.assertRaisesRegex(OSError, "interrupted removal"):
                scratch.remove_marked(tree)
        marker = scratch.removal_mark(tree)
        saved = marker.read_bytes()
        for missing in (tree / ".git", tree):
            with self.subTest(missing=missing.name):
                shutil.rmtree(missing)
                with self.assertRaisesRegex(copies.CopyError, "not terminal") as refused:
                    copies.remove_trees(self.owner_id)
                self.assertIn(str(manifest_path), str(refused.exception))
                self.assertEqual(marker.read_bytes(), saved)
                self.assertEqual(manifest_path.read_text(), manifest)
                self.assertEqual(tree.exists(), missing != tree)

    def test_owner_removal_preserves_a_source_with_an_adopted_borrower(self) -> None:
        with registered_workspace(self.owner_id, self.source, self.head, name="parent", branch="worker") as parent:
            pass
        child = self.base / "adopted/borrower"
        child.mkdir(parents=True)
        copies.initialize_git(child, parent)
        _ = self.git(child, "checkout", "-q", "-B", "borrower", self.head)
        with registered_workspace("other-unit", parent, self.head, name="borrower", branch="borrower", path=child):
            pass
        with self.assertRaisesRegex(copies.CopyError, "borrowed") as refusal:
            copies.remove_trees(self.owner_id)
        self.assertIn(str(child), str(refusal.exception))
        self.assertTrue(parent.exists())
        self.assertEqual(self.git(child, "cat-file", "-p", self.head), self.git(parent, "cat-file", "-p", self.head))
        for pending in (child, parent):
            with self.subTest(pending=pending):
                with mock.patch.object(scratch, "remove", side_effect=RuntimeError("interrupted removal")):
                    with self.assertRaisesRegex(RuntimeError, "interrupted removal"):
                        scratch.remove_marked(pending)
                with self.assertRaisesRegex(copies.CopyError, "borrowed"):
                    copies.remove_trees(self.owner_id)
                self.assertTrue(parent.exists())
                self.assertEqual(self.git(child, "rev-parse", "HEAD"), self.head)
        copies.remove_trees("other-unit")
        copies.remove_trees(self.owner_id)
        self.assertFalse(child.exists())
        self.assertFalse(parent.exists())

    def test_owner_removal_matches_transferred_names_without_constructing_unsafe_paths(self) -> None:
        for owner in ("Verify", "unit_name"):
            with self.subTest(owner=owner):
                with registered_workspace(self.owner_id, self.source, self.head, name=owner, branch="worker") as tree:
                    pass
                record = scratch.task_of(tree)
                assert isinstance(record, copy_record.Registered)
                scratch.hand_over(tree, owner, record.task)
                copies.remove_trees(owner)
                self.assertFalse(tree.exists())
        for owner in ("../escape", str(self.base / "outside")):
            with self.subTest(owner=owner), mock.patch.object(copies, "workspace_path", side_effect=AssertionError("unsafe path")):
                copies.remove_trees(owner)

    def test_owner_removal_finds_adopted_copies_with_a_changed_hold_reason(self) -> None:
        tree = self.base / "adopted/worker"
        tree.mkdir(parents=True)
        copies.initialize_git(tree, self.source)
        _ = self.git(tree, "checkout", "-q", "-B", "worker", self.head)
        with registered_workspace(self.owner_id, self.source, self.head, name="adopted", branch="worker", path=tree):
            pass
        record = scratch.task_of(tree)
        assert isinstance(record, copy_record.Registered)
        scratch.hand_over(tree, "Next_unit", record.task)
        _ = scratch.hold(tree, record.task, "a different hold reason")
        copies.remove_trees("Next_unit")
        self.assertFalse(tree.exists())
        self.assertNotIn(str(tree), scratch.holds())

    def test_owner_transfer_after_selection_preserves_the_new_owners_copy(self) -> None:
        with registered_workspace(self.owner_id, self.source, self.head, name="transfer", branch="worker") as tree:
            pass
        select_workspaces = copies.owned_workspaces

        def transfer(owner: str, repo: copies.RepositoryScope) -> list[tuple[Path, copy_record.Registered]]:
            selected = select_workspaces(owner, repo)
            scratch.hand_over(tree, "next-unit", selected[0][1].task)
            return selected

        with mock.patch.object(copies, "owned_workspaces", side_effect=transfer):
            with self.assertRaisesRegex(copies.CopyError, "changed"):
                copies.remove_trees(self.owner_id)
        self.assertTrue(tree.exists())
        record = scratch.task_of(tree)
        assert isinstance(record, copy_record.Registered)
        self.assertEqual(record.fields["owner_unit"], "next-unit")
        self.assertNotIn("ended_task", record.fields)

    def test_owner_removal_deletes_borrowers_before_their_sources(self) -> None:
        with registered_workspace(self.owner_id, self.source, self.head, name="a-parent", branch="worker") as parent:
            pass
        with registered_workspace(self.owner_id, parent, self.head, name="z-child", branch="worker") as child:
            pass
        copies.remove_trees(self.owner_id)
        self.assertFalse(child.exists())
        self.assertFalse(parent.exists())

    def test_owner_removal_preserves_an_external_borrower_and_does_not_end_a_busy_copy(self) -> None:
        with registered_workspace(self.owner_id, self.source, self.head, name="a-source", branch="worker") as parent:
            with self.assertRaisesRegex(copies.CopyError, "busy"):
                copies.remove_trees(self.owner_id)
            record = scratch.task_of(parent)
            assert isinstance(record, copy_record.Registered)
            self.assertNotIn("ended_task", record.fields)
        with registered_workspace("other-unit", parent, self.head, name="borrower", branch="worker") as child:
            pass
        with self.assertRaisesRegex(copies.CopyError, "borrowed"):
            copies.remove_trees(self.owner_id)
        self.assertTrue(parent.exists())
        self.assertTrue(child.exists())

    def test_owner_removal_refuses_a_damaged_record_until_repaired(self) -> None:
        with copies.standing(self.owner_id, self.source, copies.CommittedSource(self.head)) as gate:
            pass
        with registered_workspace(self.owner_id, self.source, self.head, name="damaged", branch="worker") as tree:
            pass
        path = tree / copy_record.RECORD
        record = path.read_text()
        _ = path.write_text("{invalid")
        with self.assertRaisesRegex(copies.CopyError, "repair record") as refusal:
            copies.remove_trees(self.owner_id)
        self.assertIn(str(path), str(refusal.exception))
        self.assertTrue(tree.exists())
        self.assertTrue(gate.exists())
        _ = path.write_text(record)
        copies.remove_trees(self.owner_id)
        self.assertFalse(tree.exists())

    def test_invalid_owner_refuses_without_creating_a_tree(self) -> None:
        for owner in ("../escape", "Verify", "unit/name", "-unit", ""):
            with self.subTest(owner=owner):
                with self.assertRaises(copies.CopyError), copies.standing(owner, self.source, copies.CommittedSource("HEAD")):
                    self.fail("invalid owner started a tree")
                self.assertFalse(self.gates.exists())

    def test_underscore_owner_succeeds_in_a_numbered_copy(self) -> None:
        member = fixture_member("unit", name="unit_name",
            parent=next(row.id for row in staff.local_snapshot().rows if row.kind == "showrunner"))
        result_file = self.base / "command-owner"
        with mock.patch.dict(os.environ, {"CLAUDE_CODE_SESSION_ID": member.current_session, "CODEX_THREAD_ID": ""}):
            result = self.run_cli(command=(
                "sh", "-euc", """printf '["%s", "%s"]' "$COPIES_STEP_OWNER" "$(pwd -P)" > "$1\"""", "writer",
                str(result_file)))
        self.assertEqual(result.returncode, 0, result.stderr)
        owner, checkout = cast(list[str], json.loads(result_file.read_text()))
        self.assertEqual(owner, str(member.id))
        self.assertEqual(Path(checkout), self.gates.with_name("unit_name") / "1")
        self.assertEqual(build_folders.build_folder_state(Path(checkout)), "free")
        with copies.standing(owner, self.source, copies.CommittedSource(self.head)) as tree:
            self.assertEqual(tree, self.gates.with_name("unit_name") / "1")
        self.assertFalse(self.gates.exists())

    def test_record_is_local_metadata_and_repeated_use_preserves_tree(self) -> None:
        with copies.standing(self.owner_id, str(self.source), copies.CommittedSource(self.head)) as tree:
            stable = (tree / 'stable.txt').stat()
            record = self.lease(tree)
            self.assertEqual(record['unit'], self.gates.name)
            self.assertEqual(record['repository'], 'origin')
            self.assertEqual(record['commit'], self.head)
            self.assertEqual(record['pid'], os.getpid())
            self.assertIsInstance(record['last_use'], str)
            self.assertEqual(self.git(tree, 'status', '--porcelain'), '')
            self.assertFalse((tree / '.gate.json').exists())
            self.assertTrue(tree.with_name(tree.name + '.lease.json').is_file())
        with copies.standing(self.owner_id, self.source, copies.CommittedSource(self.head)) as reused:
            self.assertEqual(reused, tree)
            self.assertEqual((reused / 'stable.txt').stat().st_mtime_ns, stable.st_mtime_ns)
            self.assertEqual(self.git(reused, 'status', '--porcelain'), '')
        self.assertEqual(list((self.base / 'workspaces').glob('**/.scratch.json')), [])

    def test_interrupted_first_record_publication_preserves_the_unregistered_folder(self) -> None:
        source = self.source

        def interrupted_standing() -> int:
            # This runs in the forked child only, so the replaced os.replace never reaches the test process.
            replace = os.replace

            def interrupt(path: str | os.PathLike[str], destination: str | os.PathLike[str], *,
                          src_dir_fd: int | None = None, dst_dir_fd: int | None = None) -> None:
                if str(destination).endswith(".lease.json"):
                    os._exit(19)
                replace(path, destination, src_dir_fd=src_dir_fd, dst_dir_fd=dst_dir_fd)

            # build_folders calls os.replace, as the old child program replaced it.
            os.replace = interrupt
            with copies.standing(copies.caller_owner(), source, copies.CommittedSource("HEAD")):
                pass
            return 0

        interrupted = self.forked(interrupted_standing)
        self.assertEqual(interrupted.returncode, 19, interrupted.stderr)
        tree = self.gates / '1'
        self.assertFalse(tree.with_name(tree.name + '.lease.json').exists())
        with copies.standing(self.owner_id, self.source, copies.CommittedSource(self.head)) as recovered:
            self.assertEqual(recovered, tree.with_name("2"))
            self.assertEqual(self.git(recovered, "rev-parse", "HEAD"), self.head)
            self.assertTrue(self.lease(recovered)["ready"])
        self.assertTrue(tree.is_dir())
        self.assertFalse(tree.with_name(tree.name + ".lease.json").exists())

    def test_interrupted_remove_finishes_even_after_record_is_deleted(self) -> None:
        with registered_workspace(self.owner_id, self.source, self.head, name='deleted-record', branch='deleted-record') as tree:
            pass
        def interrupt(path: Path) -> None:
            (path / copy_record.RECORD).unlink()
            raise OSError('interrupted directory removal')
        with mock.patch.object(scratch, 'remove', side_effect=interrupt):
            result = self.cli('remove', '--repo', str(self.source))
        self.assertEqual(result.returncode, 2, result.stderr)
        self.assertIsInstance(scratch.pending_removal(tree), copy_record.Registered)
        result = self.cli('remove', '--repo', str(self.source))
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertFalse(tree.exists())

    def test_relocated_source_keeps_the_old_copy_and_uses_a_new_copy(self) -> None:
        with copies.standing(self.owner_id, self.source, copies.CommittedSource(self.head)) as tree:
            cache = tree / 'target/compiled'
            _ = cache.write_text('warm')
        relocated = self.base / 'relocated' / self.source.name
        relocated.parent.mkdir()
        _ = self.source.rename(relocated)
        _ = self.git(relocated, 'worktree', 'repair', str(tree))
        with copies.standing(self.owner_id, relocated, copies.CommittedSource(self.head)) as reused:
            self.assertEqual(reused, tree.with_name("2"))
            self.assertEqual(cache.read_text(), "warm")
            self.assertFalse((reused / "target/compiled").exists())
            self.assertEqual(self.git(reused, "rev-parse", "--path-format=absolute", "--git-common-dir"), str(relocated / ".git"))
            self.assertEqual(self.git(reused, 'remote', 'get-url', 'origin'), self.git(relocated, 'remote', 'get-url', 'origin'))

    def test_replacement_source_keeps_the_copy_with_missing_git_metadata(self) -> None:
        origin = self.git(self.source, 'remote', 'get-url', 'origin')
        with copies.standing(self.owner_id, self.source, copies.CommittedSource(self.head)) as tree:
            cache = tree / 'target/compiled'
            _ = cache.write_text('warm')
        shutil.rmtree(self.source)
        _ = self.git(self.base, 'clone', '-q', '--branch', 'main', origin, str(self.source))
        self.assertEqual(self.git(self.source, 'rev-parse', 'HEAD'), self.published)
        with copies.standing(self.owner_id, self.source, copies.CommittedSource("HEAD")) as fresh:
            self.assertEqual(fresh, tree.with_name("2"))
            self.assertEqual(self.git(fresh, "rev-parse", "HEAD"), self.published)
            self.assertFalse((fresh / "target/compiled").exists())
        self.assertEqual(cache.read_text(), 'warm')
        self.assertTrue(tree.exists())
        self.assertEqual(build_folders.build_folder_state(tree), 'free')

    def test_caller_oserror_passes_through_without_conversion(self) -> None:
        failure = OSError("caller failed writing its own output")
        with self.assertRaises(OSError) as raised:
            with copies.standing(self.owner_id, self.source, copies.CommittedSource(self.head)):
                raise failure
        self.assertIs(raised.exception, failure)

    def test_post_use_failure_has_distinct_error_and_preserves_caller_failure(self) -> None:
        failure = ValueError('workspace verdict failed')
        tree = copies.workspace_path(self.owner_id, self.source, 'refresh')
        with mock.patch.object(copies, 'mark_target', side_effect=OSError('refresh failed')):
            with self.assertRaises(copies.PostUseError) as raised:
                with registered_workspace(self.owner_id, self.source, self.head, name='refresh', branch='refresh') as held:
                    self.assertEqual(held, tree)
                    raise failure
        self.assertIs(raised.exception.caller_error, failure)
        with scratch.busy_locks(tree, create=False) as idle:
            self.assertTrue(idle)
        self.assertEqual(build_folders.build_folder_state(tree), 'free')

        copy = self.gates / "1"
        for verdict in ("green", "red"):
            with self.subTest(verdict=verdict):
                with ExitStack() as patches, self.assertRaises(copies.PostUseError) as raised:
                    with copies.standing(self.owner_id, self.source, copies.CommittedSource(self.head)) as held:
                        self.assertEqual(held, copy)
                        _ = patches.enter_context(mock.patch("scripts.lib.build_folders._write_lease",
                            side_effect=OSError("lease release failed")))
                        if verdict == "red":
                            raise failure
                self.assertIs(raised.exception.caller_error, failure if verdict == "red" else None)
                self.assertIn("lease release failed", str(raised.exception))
                self.assertTrue(copy.exists())
                self.assertEqual(build_folders.build_folder_state(copy), "free")

    def test_initial_record_names_requested_commit_before_git_initialization(self) -> None:
        real_git = shutil.which("git")
        assert real_git is not None
        binaries = self.base / "bin"
        binaries.mkdir()
        marker = self.base / "lease-before-checkout"
        fake = binaries / "git"
        _ = fake.write_text(dedent(f"""\
            #!/bin/sh
            if [ "$1" = -C ] && [ "$3" = checkout ]; then
                {shlex.quote(sys.executable)} - "$2" <<'PYTHON' || exit "$?"
            import json, os, pathlib, sys
            path = pathlib.Path(sys.argv[1])
            lease = json.loads(path.with_name(path.name + '.lease.json').read_text())
            assert lease['commit'] == os.environ['COPY_TEST_COMMIT']
            pathlib.Path(os.environ['COPY_TEST_MARKER']).write_text(lease['commit'])
            PYTHON
            fi
            exec {shlex.quote(real_git)} "$@"
            """))
        fake.chmod(0o755)
        with mock.patch.dict(os.environ, {"PATH": str(binaries) + os.pathsep + os.environ["PATH"],
                "COPY_TEST_MARKER": str(marker), "COPY_TEST_COMMIT": self.head}):
            with copies.standing(self.owner_id, self.source, copies.CommittedSource(self.head)) as tree:
                self.assertEqual(self.git(tree, "rev-parse", "HEAD"), self.head)
        self.assertEqual(marker.read_text(), self.head)
        git = copies.git
        partial = self.base / "partial-clone"
        partial.mkdir()

        def failed_clone(repo: Path, *arguments: str, data: bytes | None = None) -> bytes:
            if arguments[:1] == ("clone",):
                stage = Path(arguments[-1])
                self.assertEqual(stage.parent, partial)
                _ = (stage / "partial").write_text("unfinished clone")
                raise copies.CopyError("clone failed")
            return git(repo, *arguments, data=data)

        with mock.patch.object(copies, "git", side_effect=failed_clone), \
             self.assertRaisesRegex(copies.CopyError, "clone failed"):
            copies.initialize_git(partial, self.source)
        self.assertEqual(list(partial.iterdir()), [])

    def test_claim_state_distinguishes_owned_and_busy_checkout(self) -> None:
        tree = self.gates / "1"
        with copies.claim_tree(tree, create=True) as first:
            self.assertIs(first, copies.ClaimState.ACQUIRED)
            with copies.claim_tree(tree, create=False) as second:
                self.assertIs(second, copies.ClaimState.BUSY)
        with copies.claim_tree(tree, create=False) as released:
            self.assertIs(released, copies.ClaimState.ACQUIRED)

    def test_applied_untracked_files_have_current_mtime_and_preserve_mode(self) -> None:
        source = self.source / "untracked-build-input"
        _ = source.write_text("new source contents")
        source.chmod(0o755)
        os.utime(source, (1, 1))
        with copies.standing(self.owner_id, self.source, copies.WorktreeSource(self.head, self.source)) as tree:
            applied = tree / source.name
            self.assertEqual(applied.read_text(), "new source contents")
            self.assertGreater(applied.stat().st_mtime_ns, source.stat().st_mtime_ns)
            self.assertEqual(applied.stat().st_mode & 0o777, 0o755)

    def test_each_git_step_uses_runtime_timeout_and_next_use_resets(self) -> None:
        real_git = shutil.which("git")
        self.assertIsNotNone(real_git)
        assert real_git is not None
        wrappers = self.base / "bin"
        wrappers.mkdir()
        wrapper = wrappers / "git"
        fifo = self.base / "git-timeout"
        os.mkfifo(fifo)
        _ = wrapper.write_text(dedent(f"""\
            #!/bin/sh
            for arg do
                if [ "$arg" = "$GATE_TEST_BLOCK" ]; then
                    read -r line < {shlex.quote(str(fifo))}
                fi
            done
            exec {shlex.quote(real_git)} "$@"
            """))
        wrapper.chmod(0o755)
        for step in ("clone", "fetch", "checkout", "clean", "apply", "merge"):
            with self.subTest(step=step):
                self.write_config({**self.settings, "git_timeout_seconds": "0.1"})
                with mock.patch.dict(os.environ, {"PATH": str(wrappers) + os.pathsep + os.environ["PATH"],
                                                  "GATE_TEST_BLOCK": step}):
                    with self.assertRaisesRegex(copies.CopyError, f"git {step}.*timed out after 0.1"):
                        _ = copies.git(self.source, step)
        self.write_config(self.settings)
        with copies.standing(self.owner_id, self.source, copies.CommittedSource(self.head)) as tree:
            self.assertEqual(self.git(tree, "rev-parse", "HEAD"), self.head)

    def test_copy_preparation_errors_name_the_git_command_and_stderr_before_use(self) -> None:
        real_git = shutil.which("git")
        assert real_git is not None
        wrappers = self.base / "bin"
        wrappers.mkdir()
        wrapper = wrappers / "git"
        _ = wrapper.write_text(dedent(f"""\
            #!/bin/sh
            for arg do
                if [ "$arg" = "$COPY_TEST_FAIL" ]; then
                    printf '%s\\n' 'fixture copy Git failure' >&2
                    exit 47
                fi
            done
            exec {shlex.quote(real_git)} "$@"
            """))
        wrapper.chmod(0o755)
        for step in ("add", "checkout", "clean"):
            with self.subTest(step=step):
                with mock.patch.dict(os.environ, {"PATH": str(wrappers) + os.pathsep + os.environ["PATH"],
                                                  "COPY_TEST_FAIL": step}):
                    with self.assertRaises(copies.CopyError) as refused:
                        with copies.standing(self.owner_id, self.source, copies.CommittedSource(self.head)):
                            self.fail("a copy preparation failure reached the caller")
                self.assertIn(step, str(refused.exception))
                self.assertIn("fixture copy Git failure", str(refused.exception))
                with copies.standing(self.owner_id, self.source, copies.CommittedSource(self.head)) as recovered:
                    self.assertEqual(self.git(recovered, "rev-parse", "HEAD"), self.head)

    def test_merge_origin_ref_fetches_upstream_even_when_source_tracking_is_stale(self) -> None:
        incoming = self.incoming()
        _ = self.git(self.source, "push", "-q", "origin", "incoming")
        _ = self.git(self.source, "update-ref", "refs/remotes/origin/incoming", self.published)
        before = self.git(self.source, "rev-parse", "origin/incoming")
        with copies.standing(self.owner_id, self.source, copies.CommittedSource(self.head), merge=copies.MergeRevision("origin/incoming")) as tree:
            self.assertEqual(self.git(tree, "rev-parse", "HEAD^2"), incoming)
            self.assertEqual((tree / "incoming.txt").read_text(), "merged content\n")
        self.assertEqual(self.git(self.source, "rev-parse", "origin/incoming"), before)

    def test_merge_relative_origin_fetches_upstream_main_from_source_directory(self) -> None:
        incoming = self.incoming()
        _ = self.git(self.source, "push", "-q", "origin", "incoming:main")
        origin = self.git(self.source, "remote", "get-url", "origin")
        relative = os.path.relpath(origin, self.source)
        _ = self.git(self.source, "remote", "set-url", "origin", relative)
        _ = self.git(self.source, "update-ref", "refs/remotes/origin/main", self.published)

        result = self.forked_copies(
            "run", "--repo", str(self.source), "--commit", "HEAD", "--item", "L2467",
            "--merge", "origin/main", "--", "sh", "-c", "git rev-parse HEAD^2; cat incoming.txt")

        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout.splitlines(), [incoming, "merged content"])
        self.assertEqual(list((self.base / "temporary").iterdir()), [])
        self.assertEqual(self.git(self.source, "rev-parse", "origin/main"), self.published)
        self.assertEqual(self.git(self.source, "remote", "get-url", "origin"), relative)

    def test_command_keeps_busy_lock_after_wrapper_is_killed(self) -> None:
        command = ("import os,sys; output=open('/proc/'+str(os.getppid())+'/fd/1','w'); "
                   "print(os.getpid(), os.getcwd(), file=output, flush=True); sys.stdin.read(1)")
        wrapper = """import pathlib,sys
from scripts.copies import copies
from scripts.production import checkpoint_gate
with copies.standing(copies.caller_owner(), pathlib.Path(sys.argv[1]), copies.CommittedSource('HEAD')) as tree:
    checkpoint_gate.run_test_command([sys.executable, '-c', sys.argv[2]], tree)
"""
        arguments = [sys.executable, "-c", wrapper, str(self.source), command]
        process = subprocess.Popen(
            arguments,
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        try:
            self.assertIsNotNone(process.stdout)
            output = cast(TextIO, process.stdout)
            self.assertTrue(select.select([output], [], [], 10)[0], "command did not start")
            pid, checkout = output.readline().strip().split(" ", 1)
            child = int(pid)
            # The wrapper cannot remove its copy after a kill; the test folder removes it.
            self.assertTrue(Path(checkout).is_relative_to(self.gates), checkout)
            process.kill()
            _ = process.wait(timeout=10)
            os.kill(child, 0)
            first = self.gates / "1"
            self.assertEqual(build_folders.build_folder_state(first), "held",
                             "wrapper death released a surviving command's checkout")
            with copies.standing(self.owner_id, self.source, copies.CommittedSource(self.head)) as second:
                self.assertEqual(second, first.with_name("2"))
        finally:
            if process.stdin is not None:
                _ = process.stdin.write("x")
                process.stdin.close()
                process.stdin = None
            if process.poll() is None:
                process.kill()
            _ = process.communicate(timeout=10)


if __name__ == "__main__":
    _ = unittest.main()
