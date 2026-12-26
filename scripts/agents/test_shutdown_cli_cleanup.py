"""Test shutdown cli cleanup."""
from __future__ import annotations
from typing import final
import fcntl
import io
import json
import os
import shlex
import signal
import shutil
import subprocess
import sys
import time
from collections.abc import Callable, Generator, Sequence
from contextlib import ExitStack, contextmanager, redirect_stdout
from dataclasses import replace
from pathlib import Path
from typing import cast
from unittest import mock
from scripts.agents import worker_lifecycle
from scripts.agents.shutdown import retirement_production_of
from scripts.copies import copies
from scripts.herdr import herdr, herdr_types, pane_reader, pane_launch, worker_panes
from scripts.herdr.herdr import HerdrPlace
from scripts.lib import berth_board, build_folder_lock, build_folders, conf, merged_branch, origin_deletion, process_group, process_start
from scripts.lib import session_move
from scripts.lib.atomic_file import write_text_atomic
from scripts.lib.conf import UseConfiguredValue
from scripts.message import roster, session_records, sessions
from scripts.production import unit_move, staff
from scripts.production.staff_test_support import fixture_member, fixture_worker, fixture_runtime_id, use_test_tree
from scripts.agents import shutdown, remote, pane_record, unit_retirement
from scripts.worktree import worktree_records, worktrees
from scripts.agents.shutdown_cli_test_support import (
    DIRECTOR, RUN_COMMAND, RetireUnitFixture, SEAT, git, session, setUpModule as setUpModule,
)

# The fixture replaces this reader, so keep the real one.
RESERVATIONS = shutdown.retirement_reservations
ABSENT = Path("/absent")


@final
class RetireUnitTests(RetireUnitFixture):
    def test_sigterm_wait_reads_the_retirement_settings_once(self) -> None:
        with (mock.patch.object(conf, "read", wraps=conf.read) as reads,
              mock.patch.object(os, "kill") as send,
              mock.patch.object(shutdown, "retirement_alive", return_value=False)):
            self.assertEqual(shutdown.retirement_terminate([1234], {1234: "fixture"}), [])
        send.assert_called_once_with(1234, signal.SIGTERM)
        reads.assert_called_once_with("production")

    def test_retirement_commands_use_only_the_remaining_operation_budget(self) -> None:
        path = self.limits(command="900")
        with (mock.patch.dict(os.environ, {"CONF_DIR": str(Path(path).parent)}),
              mock.patch.object(time, "monotonic", return_value=100.0),
              worker_lifecycle.operation_deadline(deadline=100.25),
              mock.patch.object(subprocess, "run", return_value=subprocess.CompletedProcess([], 0)) as run):
            _ = RUN_COMMAND(["fixture-command"])
            self.assertEqual(run.call_args.kwargs["timeout"], 0.25)
        with (mock.patch.dict(os.environ, {"CONF_DIR": str(Path(path).parent)}),
              mock.patch.object(time, "monotonic", return_value=100.0),
              worker_lifecycle.operation_deadline(deadline=99.0),
              mock.patch.object(subprocess, "run") as run):
            with self.assertRaises(worker_lifecycle.OperationDeadlineExpired):
                _ = RUN_COMMAND(["fixture-command"])
            run.assert_not_called()

    def test_retirement_sigterm_wait_stops_at_the_shared_operation_deadline(self) -> None:
        path = self.limits(poll="1", wait="10")
        now = 100.0
        sleeps: list[float] = []

        def sleep(seconds: float) -> None:
            nonlocal now
            sleeps.append(seconds)
            now += seconds

        with (mock.patch.dict(os.environ, {"CONF_DIR": str(Path(path).parent)}),
              mock.patch.object(time, "monotonic", side_effect=lambda: now),
              mock.patch.object(time, "sleep", side_effect=sleep),
              mock.patch.object(os, "kill") as send,
              mock.patch.object(shutdown, "retirement_alive", return_value=True),
              worker_lifecycle.operation_deadline(deadline=100.25)):
            with self.assertRaises(worker_lifecycle.OperationDeadlineExpired):
                _ = shutdown.retirement_terminate([1234], {1234: "fixture"})
        send.assert_called_once_with(1234, signal.SIGTERM)
        self.assertEqual(sleeps, [0.25])

    def test_changed_command_timeout_is_read_at_each_use_without_reloading_the_module(self) -> None:
        path = self.limits(command="17")
        with mock.patch.dict(os.environ, {"CONF_DIR": str(Path(path).parent)}), \
                mock.patch.object(subprocess, "run", return_value=subprocess.CompletedProcess([], 0)) as run:
            _ = RUN_COMMAND(["fixture-command"])
            self.assertEqual(run.call_args.kwargs["timeout"], 17)
            _ = self.limits(command="23")
            _ = RUN_COMMAND(["fixture-command"])
            self.assertEqual(run.call_args.kwargs["timeout"], 23)

    def test_changed_poll_and_term_wait_control_real_sigterm_loop_and_cap_the_last_sleep(self) -> None:
        path = self.limits()
        with mock.patch.dict(os.environ, {"CONF_DIR": str(Path(path).parent)}):
            for poll, wait in ((0.3, 0.8), (0.7, 1.2)):
                with self.subTest(poll=poll, wait=wait):
                    _ = self.limits(poll=str(poll), wait=str(wait))
                    with (mock.patch.object(os, "kill") as send_signal,
                          mock.patch.object(shutdown, "retirement_alive", return_value=True),
                          mock.patch.object(time, "monotonic", side_effect=[0, 0, wait - 0.1, wait]),
                          mock.patch.object(time, "sleep") as sleep):
                        left = shutdown.retirement_terminate([1234], {1234: "fixture"})
                    send_signal.assert_called_once_with(1234, signal.SIGTERM)
                    self.assertEqual(len(sleep.call_args_list), 2)
                    self.assertEqual(sleep.call_args_list[0].args, (poll,))
                    self.assertAlmostEqual(cast(float, sleep.call_args_list[1].args[0]), 0.1)
                    self.assertEqual(left, ["fixture: still runs after SIGTERM"])

    def test_an_explicit_shorter_wait_caps_the_configured_term_wait(self) -> None:
        path = self.limits(poll="1", wait="10")
        with (mock.patch.dict(os.environ, {"CONF_DIR": str(Path(path).parent)}),
              mock.patch.object(os, "kill"),
              mock.patch.object(shutdown, "retirement_alive", return_value=True),
              mock.patch.object(time, "monotonic", side_effect=[0, 0, 0.1]),
              mock.patch.object(time, "sleep") as sleep):
            _ = shutdown.retirement_terminate([1234], {1234: "fixture"}, wait=0.1)
        sleep.assert_called_once_with(0.1)

    def test_a_missing_retirement_config_file_refuses_with_its_path_and_key(self) -> None:
        path = self.root / "absent" / "production.conf"
        with mock.patch.dict(os.environ, {"CONF_DIR": str(Path(path).parent)}), self.assertRaises(conf.Unusable) as error:
            _ = RUN_COMMAND(["fixture-command"])
        self.assertIn(str(path), str(error.exception))
        self.assertIn("retire_command_timeout_seconds", str(error.exception))

    def test_retirement_removes_only_empty_test_unit_folders(self) -> None:
        for scenario in ("empty", "file", "interrupted", "live", "replaced", "renamed", "unverifiable", "reassigned",
                         "unit file", "shared", "unit retry", "outside", "linked root", "lock", "held lock", "foreign lock",
                         "changed lock"):
            with self.subTest(scenario=scenario), ExitStack() as stack:
                case = RetireUnitTests()
                case.setUp()
                _ = stack.callback(case.doCleanups)
                row = staff.by_id(case.unit_staff_id)
                assert row is not None
                destination = build_folders.worktree_path("origin", row.name, worktrees.UNIT_WORKTREE_NAME)
                self.assertTrue(destination.is_relative_to(case.root))
                if scenario == "outside":
                    destination = case.root / "legacy" / "director"
                elif scenario == "unverifiable":
                    destination = destination.with_name("director")
                elif scenario == "linked root":
                    (case.root / "disk").mkdir()
                    workspace = destination.parents[2]
                    workspace.parent.mkdir(parents=True, exist_ok=True)
                    workspace.symlink_to(case.root / "disk", target_is_directory=True)
                    destination = destination.resolve()
                    self.assertTrue(destination.is_relative_to(case.root / "disk"))
                folder = destination.parent
                folder.mkdir(parents=True)
                _ = git(case.checkout, "worktree", "move", str(case.worktree), str(destination))
                case.worktree = destination
                row = staff.set_worktree(row.id, staff.PresentWorktree(remote.local_machine(), destination),
                                         expected=row.worktree)
                if scenario != "live":
                    row = use_test_tree(row)
                    # Use the real reader because the fixture cached the live showrunner.
                    _ = stack.enter_context(mock.patch.object(shutdown, "retirement_production_of", retirement_production_of))
                root = case.root / "build"
                _ = stack.enter_context(build_folders.use_build_root(root))
                name = "former" if scenario == "renamed" else row.name
                layout = worktrees.output_record("hana", name, "director")
                output = layout.output
                self.assertTrue(output.is_relative_to(root))
                output.mkdir(parents=True)
                lock = output.with_name(output.name + ".lock")
                if scenario in ("lock", "held lock", "changed lock"):
                    with lock.open("xb+") as marker:
                        build_folder_lock.mark_lock(marker.fileno())
                    if scenario == "held lock":
                        holder = stack.enter_context(lock.open("rb+"))
                        fcntl.flock(holder, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    elif scenario == "changed lock":
                        hold_lock = build_folder_lock.hold_named_lock

                        @contextmanager
                        def change_after_lock(path: Path, root: Path, *, mode: int, create: bool,
                                              busy: BlockingIOError, changed: Exception) -> Generator[int | None]:
                            with hold_lock(path, root, mode=mode, create=create, busy=busy, changed=changed) as descriptor:
                                _ = lock.write_text("other-folder-lock\n")
                                yield descriptor

                        _ = stack.enter_context(mock.patch.object(build_folder_lock, "hold_named_lock", change_after_lock))
                elif scenario == "foreign lock":
                    _ = lock.write_text("keep")
                record = worktrees.new_record(case.worktree, "alpha-branch", case.checkout,
                                              git(case.checkout, "rev-parse", "main"), row.name, "main")
                if scenario == "unverifiable":
                    record = replace(record, stage=worktrees.MakeStage.MAKING)
                if scenario == "unit retry":
                    worktrees.write_record(record)
                    with mock.patch.object(session_move, "remove_retired_folder", side_effect=session_move.MoveRefused("busy")):
                        code, report = case.retire()
                    self.assertEqual(code, 0, report)
                    self.assertIn("Journal cleanup is incomplete", report)
                    self.assertTrue(unit_retirement.retirement_journal(row).is_file())
                else:
                    worktrees.write_record(replace(record, layout=layout))
                if scenario == "unit file":
                    _ = (folder / "notes").write_text("keep")
                if scenario == "shared":
                    _ = fixture_member("test_unit", name="other", parent=row.parent,
                                       worktree=staff.PresentWorktree(remote.local_machine(), folder),
                                       runtime_id=fixture_runtime_id("other"))
                if scenario == "reassigned":
                    with mock.patch.object(staff, "remove_unit_for_retirement", side_effect=staff.StaffUnreadable("busy")):
                        code, report = case.retire()
                    self.assertEqual(code, 1, report)
                    self.assertIn("busy", report)
                    layout = worktrees.output_record("hana", row.name, "next")
                    layout.output.mkdir()
                    worktrees.write_record(replace(record, layout=layout))
                if scenario == "file":
                    _ = (output / "draft").write_text("work")
                if scenario in ("interrupted", "replaced"):
                    with mock.patch("scripts.lib.session_move.remove_retired_folder", side_effect=PermissionError("busy")):
                        code, report = case.retire()
                    self.assertEqual(code, 0, report)
                    self.assertIn(f"Cleanup journal retained. Run agents retire {row.id} again.", report, report)
                    self.assertTrue(unit_retirement.retirement_journal(row).is_file())
                    self.assertNotIn(row.id, staff.authority_snapshot().retirement_cleanup)
                    self.assertFalse(worktrees.record_file(case.worktree).exists())
                    if scenario == "replaced":
                        other = case.root / "replacement"
                        _ = git(case.checkout, "worktree", "add", "-q", "--detach", str(other))
                        (other / "target").symlink_to(output, target_is_directory=True)
                        _ = fixture_member("test_unit", name=row.name, parent=row.parent,
                                           worktree=staff.PresentWorktree(remote.local_machine(), other),
                                           runtime_id=fixture_runtime_id("replacement"))
                code, report = case.retire()
                self.assertEqual(code, 0, report)
                self.assertIn("alpha retired", report)
                self.assertNotIn(row.id, staff.authority_snapshot().retirement_cleanup)
                if scenario == "unit file":
                    self.assertEqual((folder / "notes").read_text(), "keep")
                    self.assertIn(f"Keeping {folder}. notes: unexpected name or file type. It stays.", report.splitlines())
                elif scenario == "shared":
                    self.assertEqual(list(folder.iterdir()), [])
                    self.assertIn(f"Keeping {folder}. an active staff home uses this folder. It stays.", report.splitlines())
                elif scenario in ("outside", "live"):
                    self.assertEqual(list(folder.iterdir()), [])
                    self.assertNotIn(f"Keeping {folder}.", report)
                else:
                    self.assertEqual(list(folder.parent.iterdir()), [], report)
                if scenario == "unit retry":
                    self.assertFalse(unit_retirement.retirement_journal(row).exists())
                    self.assertTrue(output.is_dir())
                elif scenario == "file":
                    self.assertEqual((output / "draft").read_text(), "work")
                    self.assertIn(f"Keeping {output}. draft: unexpected name or file type. It stays.", report.splitlines(), report)
                elif scenario == "replaced":
                    self.assertTrue(output.is_dir())
                    self.assertIn(f"Keeping {output}. an active staff home uses this output. It stays.", report.splitlines(), report)
                elif scenario == "unverifiable":
                    self.assertTrue(output.is_dir())
                    self.assertIn(f"{row.name}: {case.worktree}: worktree creation is incomplete. The build output stays.",
                                  report.splitlines())
                elif scenario == "reassigned":
                    self.assertEqual(list(output.parent.iterdir()), [output])
                elif scenario == "held lock":
                    self.assertCountEqual(output.parent.iterdir(), [output, lock])
                    self.assertIn(f"Keeping {output}. another process holds the build folder lock. It stays.", report.splitlines())
                elif scenario == "changed lock":
                    self.assertTrue(output.is_dir())
                    self.assertCountEqual(output.parent.iterdir(), [output, lock])
                    self.assertEqual(lock.read_text(), "other-folder-lock\n")
                    self.assertIn(f"Keeping {output}. the build folder lock changed. It stays.", report.splitlines())
                elif scenario == "foreign lock":
                    self.assertEqual(list(output.parent.iterdir()), [lock])
                    self.assertEqual(lock.read_text(), "keep")
                    self.assertIn(f"Keeping {output.parent}. {lock.name}: unexpected name or file type. It stays.", report.splitlines())
                elif scenario == "live":
                    self.assertTrue(output.is_dir())
                else:
                    self.assertEqual(list(output.parent.parent.iterdir()), [], report)

    def test_retirement_retries_cleanup_from_the_journal_after_record_removal(self) -> None:
        row = staff.by_id(self.unit_staff_id)
        assert row is not None
        tip = git(self.worktree, "rev-parse", "HEAD")
        with mock.patch.object(shutdown, "retirement_remove", side_effect=OSError("TEST interrupted retirement")):
            code, output = self.retire()
        self.assertEqual(code, 0, output)
        self.assertIn("interrupted retirement", output)
        self.assertIsNone(staff.by_id(row.id))
        self.assertTrue(self.worktree.is_dir())
        self.assertEqual(git(self.checkout, "rev-parse", "alpha-branch"), tip)
        self.assertIn("Cleanup journal retained.", output)
        self.assertIn(f"agents retire {row.id}", output)
        self.assertTrue(unit_retirement.retirement_journal(row).exists())
        names = build_folders.publication_names((self.worktree,))
        self.assertEqual(shutdown.unit_workspace_use(self.worktree, names), "an open retirement holds this folder")
        code, output = self.retire()
        self.assertEqual(code, 0, output)
        self.assertIsNone(staff.by_id(row.id))
        self.assertFalse(unit_retirement.retirement_journal(row).exists())
        self.assertFalse(self.worktree.exists())
        self.assertNotIn(row.id, staff.authority_snapshot().retirement_cleanup)

    def test_retirement_claim_blocks_checkout_assignment_during_cleanup_and_retry(self) -> None:
        row = self.move_to_other_machine()
        parent = row.parent
        assert isinstance(parent, staff.ReportsTo)
        replacement = fixture_member("unit", name="replacement", parent=parent.id)
        alias = self.worktree.parent / ".." / self.worktree.parent.name / self.worktree.name
        claimed = staff.PresentWorktree("mac", alias)
        identity = fixture_runtime_id("retirement-replacement-admission")
        refusal = (f"{alias}: agents retire {row.id} holds this checkout. "
                   "The hold ends automatically when that retire finishes.")
        release = shutdown.retirement_release_reservations

        def try_to_assign(unit: unit_retirement.RetiringUnit, *, settings: conf.ConfigRead) -> None:
            self.assertEqual(remote.local_machine(), "mac")
            self.assertIsNone(staff.authority_snapshot().by_id(row.id))
            with mock.patch.object(remote, "local_machine", return_value="natedev"):
                with self.assertRaises(staff.StaffRefused) as admission:
                    _ = staff.ensure("unit", name="new", parent=parent, worktree=claimed, runtime_id=identity)
                self.assertEqual(str(admission.exception), refusal)
                with self.assertRaises(staff.StaffRefused) as update:
                    _ = staff.set_worktree(replacement.id, claimed, expected=replacement.worktree)
                self.assertEqual(str(update.exception), refusal)
                _ = staff.ensure("unit", name="other-host", parent=parent,
                                 worktree=staff.PresentWorktree("natedev", alias),
                                 runtime_id=fixture_runtime_id("retirement-other-host"))
            release(unit, settings=settings)

        with mock.patch.object(shutdown, "retirement_release_reservations", side_effect=try_to_assign) as attempt:
            with mock.patch.object(shutdown, "retirement_remove", return_value=["fixture cleanup refusal"]):
                code, output = self.retire()
            self.assertEqual(code, 0, output)
            self.assertIn("fixture cleanup refusal", output)
            self.assertTrue(self.worktree.exists())
            code, output = self.retire()
        self.assertEqual(code, 0, output)
        self.assertEqual(attempt.call_count, 2)
        self.assertFalse(self.worktree.exists())
        admitted = staff.ensure("unit", name="new", parent=parent, worktree=claimed, runtime_id=identity)
        self.assertEqual(admitted.worktree, claimed)

    def test_local_retirement_reuses_the_journal_after_an_authority_write_fails(self) -> None:
        copy_failures = ("copy receipt publication fails before replace", "copy receipt durability is unconfirmed")
        for scenario in ("present worktree", "removed worktree with a saved token", *copy_failures, *self.RETIRED_JOURNAL_CASES):
            with self.subTest(scenario=scenario):
                separate_case = scenario != "present worktree"
                case = RetireUnitTests() if separate_case else self
                if separate_case:
                    case.setUp()
                try:
                    if scenario in copy_failures:
                        case.check_copy_receipt_write_failure(replaced=scenario == copy_failures[1])
                        continue
                    removed = scenario == "removed worktree with a saved token"
                    if removed:
                        case.park_without_worktree()
                    row = staff.by_id(case.unit_staff_id)
                    assert row is not None
                    journal = unit_retirement.retirement_journal(row)
                    if scenario in self.RETIRED_JOURNAL_CASES:
                        case.check_retired_record_journal(row, journal, scenario)
                        continue
                    token = ""
                    if removed:
                        assert isinstance(row.worktree, staff.RemovedWorktree)
                        token = case.save_retirement_before_staff_write(row)
                    with mock.patch.object(staff, "remove_unit_for_retirement", side_effect=staff.StaffUnreadable("fixture write failed")):
                        code, output = case.retire()
                    case.assertEqual(code, 1, output)
                    case.assertIn("fixture write failed", output)
                    case.assertEqual(staff.by_id(row.id), row)
                    case.assertEqual(case.stops(), [])
                    saved = journal.read_bytes()
                    with mock.patch.object(staff, "remove_unit_for_retirement", side_effect=staff.StaffNotFound(row.id)):
                        code, output = case.retire()
                    case.assertEqual(code, 1, output)
                    case.assertIn("The unit changed before retirement. Retirement is incomplete.", output)
                    case.assertEqual(staff.by_id(row.id), row)
                    if token:
                        facts = cast(dict[str, object], json.loads(saved))
                        case.assertEqual(facts["cleanup_token"], token)

                    def lose_response(unit: staff.StaffRow, parent: staff.StaffRow, workers: Sequence[staff.StaffRow], token: str) -> None:
                        case.assertEqual(journal.read_bytes(), saved)
                        remove(unit, parent, workers, token)
                        raise staff.StaffUnreadable("fixture response lost")

                    remove = staff.remove_unit_for_retirement
                    with mock.patch.object(staff, "remove_unit_for_retirement", side_effect=lose_response):
                        code, output = case.retire()
                    case.assertEqual(code, 0, output)
                    case.assertEqual(output.splitlines(), [
                        "Staff removal response failed: fixture response lost. Cleanup journal retained. " +
                        f"Run agents retire {row.id} again.",
                    ])
                    case.assertIsNone(staff.by_id(row.id))
                    case.assertEqual(journal.read_bytes(), saved)
                    case.assertEqual(case.stops(), [])
                    code, output = case.retire()
                    case.assertEqual(code, 0, output)
                    case.assertFalse(journal.exists())
                    case.assertFalse(case.worktree.exists())
                    case.assertEqual(git(case.checkout, "branch", "--list", "alpha-branch"), "")
                finally:
                    if separate_case:
                        case.doCleanups()

    def test_retirement_keeps_a_worker_added_after_the_cleanup_snapshot(self) -> None:
        row = staff.by_id(self.unit_staff_id)
        assert row is not None
        added: list[staff.StaffRow] = []

        pane = shutdown.retirement_pane

        def admit_worker(member: staff.StaffRow, record: staff.StaffSnapshot) -> shutdown.RetiringPane | pane_reader.NoPane:
            added.append(fixture_worker("late-worker", row.id))
            return pane(member, record)

        with mock.patch.object(shutdown, "retirement_pane", side_effect=admit_worker):
            code, output = self.retire()
        self.assertNotEqual(code, 0, output)
        self.assertEqual(output.splitlines(), [
            f"The unit's workers changed before retirement. Retirement removed nothing. Run agents retire {row.id} again."
        ])
        self.assertEqual(staff.by_id(row.id), row)
        self.assertEqual(staff.by_id(added[0].id), added[0])
        self.assertEqual(self.stops(), [])

    def test_remote_retirement_keeps_a_unit_resumed_on_the_worktree_host(self) -> None:
        row = self.move_to_other_machine()
        worker, = staff.snapshot().find(kind="worker", parent=row.id)
        read_liveness = session_records.session_liveness
        resumed = False
        lock_refusals: dict[staff.StaffId, str] = {}

        def resume_after_stop(_identity: str) -> None:
            nonlocal resumed
            self.assertEqual(remote.local_machine(), "mac")
            for member in (row, worker):
                try:
                    with staff.slot_operation(member.id, member.name, join=False):
                        pass
                except staff.StaffRefused as error:
                    lock_refusals[member.id] = str(error)
            resumed = True

        def liveness(identity: str) -> sessions.LiveSessionProcess | sessions.SessionNotLive:
            if resumed and identity == row.current_session and remote.local_machine() == "mac":
                self.assertNotIn("STAFF_OPERATION_FD", os.environ)
                with self.assertRaisesRegex(staff.StaffRefused, "another operation holds this row"):
                    with staff.slot_operation(row.id, row.name, join=False):
                        self.fail("the resume lock must be held during the liveness check")
                return sessions.LiveSessionProcess(4101)
            observed = read_liveness(identity)
            assert isinstance(observed, (sessions.LiveSessionProcess, sessions.SessionNotLive))
            return observed

        with (mock.patch.object(copies, "remove_trees", side_effect=resume_after_stop),
              mock.patch.object(session_records, "session_liveness", side_effect=liveness)):
            code, output = self.retire()
        self.assertEqual(code, 0, output)
        self.assertIn("Session cleanup is incomplete:", output)
        self.assertIn("native session is live", output)
        self.assertIn(f"Cleanup journal retained. Run agents retire {row.id} again.", output)
        self.assertIsNone(staff.by_id(row.id))
        self.assertTrue(self.worktree.is_dir())
        self.assertEqual(lock_refusals.keys(), {row.id, worker.id})
        self.assertTrue(all("another operation holds this row" in refusal for refusal in lock_refusals.values()))

    def test_remote_retirement_refuses_stale_staff_or_production_before_cleanup(self) -> None:
        for changed in ("parent binding", "parent document", "merge branch", "workers"):
            with self.subTest(changed=changed):
                case = RetireUnitTests()
                case.setUp()
                try:
                    row = case.move_to_other_machine()
                    expected: list[staff.StaffRow] = []
                    branch = "refs/heads/alpha-branch"
                    tip = git(case.worktree, "rev-parse", branch)

                    def change_after_request(args: list[str], stdin: str = "",
                                             limit: remote.RemoteCallLimit = remote.STANDARD_TIME_LIMIT) -> tuple[int, str]:
                        if args == ["_unit-local"] and not expected:
                            parent = staff.snapshot().parent_of(row)
                            assert parent is not None
                            if changed == "parent binding":
                                other = fixture_member("showrunner", name="other-production")
                                expected.append(staff.move(row.id, staff.ReportsTo(other.id)))
                            else:
                                expected.append(row)
                                if changed == "parent document":
                                    _ = staff.set_doc(parent.id, staff.LiveDoc(remote.local_machine(), case.root / "replacement.md"))
                                elif changed == "merge branch":
                                    _ = git(case.checkout, "switch", "-c", "next")
                                else:
                                    _ = fixture_worker("late-worker", row.id)
                        return case.remote_call(args, stdin, limit)

                    with (mock.patch.object(shutdown, "run_remote", side_effect=change_after_request),
                          mock.patch.object(copies, "remove_trees") as remove):
                        code, output = case.retire()
                    case.assertEqual(code, 1, output)
                    subject = {"parent binding": "unit", "workers": "unit's workers"}.get(changed, "production")
                    case.assertEqual(output.splitlines(), [
                        f"The {subject} changed before retirement. Retirement removed nothing. Run agents retire {row.id} again."
                    ])
                    case.assertEqual(staff.by_id(row.id), expected[0])
                    case.assertEqual(case.stops(), [])
                    remove.assert_not_called()
                    case.assertTrue(case.worktree.is_dir())
                    case.assertEqual(git(case.checkout, "rev-parse", branch), tip)
                    case.assertEqual(git(case.root / "origin.git", "rev-parse", branch), tip)
                    case.assertFalse((case.root / "remote-shutdown/retire-worktrees" / f"{row.id}.json").exists())
                finally:
                    case.doCleanups()

    def test_remote_retirement_removes_the_row_before_cleanup_can_race_a_transfer(self) -> None:
        for transfer_before_removal in (True, False):
            with self.subTest(transfer_before_removal=transfer_before_removal):
                case = RetireUnitTests()
                case.setUp()
                try:
                    row = case.move_to_other_machine()
                    receiving = fixture_member("showrunner", name="receiving")
                    tip = git(case.worktree, "rev-parse", "HEAD")
                    pane = shutdown.retirement_pane

                    def transfer_before_cleanup(member: staff.StaffRow, record: staff.StaffSnapshot) -> shutdown.RetiringPane | pane_reader.NoPane:
                        if transfer_before_removal:
                            _ = staff.move(row.id, staff.ReportsTo(receiving.id))
                        return pane(member, record)

                    def check_absence(_identity: str) -> None:
                        with case.assertRaises(staff.StaffNotFound):
                            _ = staff.move(row.id, staff.ReportsTo(receiving.id))
                        with case.assertRaises(staff.StaffNotFound):
                            _ = staff.change_director(row.id, staff.ShowrunnerRole(
                                row.name, receiving.id, staff.LiveDoc("mac", case.root / "new.md")))

                    with (mock.patch.object(shutdown, "retirement_pane", side_effect=transfer_before_cleanup),
                          mock.patch.object(copies, "remove_trees", side_effect=check_absence) as cleanup):
                        code, output = case.retire()
                    if transfer_before_removal:
                        case.assertEqual(code, 1, output)
                        case.assertEqual(output.splitlines(), [
                            f"The unit or its production changed before retirement. Retirement removed nothing. Run agents retire {row.id} again."
                        ])
                        case.assertEqual(staff.by_id(row.id), replace(row, parent=staff.ReportsTo(receiving.id)))
                        case.assertEqual(case.stops(), [])
                        cleanup.assert_not_called()
                        case.assertEqual(git(case.worktree, "rev-parse", "HEAD"), tip)
                        case.assertEqual(git(case.root / "origin.git", "rev-parse", "alpha-branch"), tip)
                    else:
                        case.assertEqual(code, 0, output)
                        cleanup.assert_called_once_with(str(row.id))
                        case.assertIsNone(staff.by_id(row.id))
                        case.assertFalse(case.worktree.exists())
                finally:
                    case.doCleanups()

    def test_retirement_removes_an_old_record_with_a_removed_worktree(self) -> None:
        self.park_without_worktree()
        row = staff.by_id(self.unit_staff_id)
        assert row is not None
        self.assertIsInstance(row.worktree, staff.RemovedWorktree)
        local_tip = git(self.checkout, "rev-parse", "alpha-branch")
        origin_tip = git(self.root / "origin.git", "rev-parse", "alpha-branch")
        _ = self.stop_session(DIRECTOR)
        _ = self.stop_session(SEAT)
        code, output = self.retire()
        self.assertEqual(code, 0, output)
        self.assertIsNone(staff.by_id(row.id))
        self.assertEqual(git(self.checkout, "rev-parse", "alpha-branch"), local_tip)
        self.assertEqual(git(self.root / "origin.git", "rev-parse", "alpha-branch"), origin_tip)

    def test_retirement_keeps_local_and_origin_tips_that_change_after_the_check(self) -> None:
        for where in ("local", "origin", "origin after checkout removal"):
            with self.subTest(where=where):
                case = RetireUnitTests()
                case.setUp()
                try:
                    row = staff.by_id(case.unit_staff_id)
                    assert row is not None
                    branch = "refs/heads/alpha-branch"
                    old = git(case.checkout, "rev-parse", branch)
                    new = git(case.checkout, "commit-tree", "-p", old, "-m", "New work", f"{old}^{{tree}}")
                    origin = case.root / "origin.git"
                    release = worktrees.release_worktree_pair

                    def advance(_identity: str) -> None:
                        if where == "local":
                            _ = git(case.checkout, "update-ref", branch, new, old)
                        elif where == "origin":
                            _ = git(case.checkout, "push", "-q", "origin", f"{new}:{branch}")

                    def release_after_removal(path: Path) -> None:
                        if where == "origin after checkout removal":
                            _ = git(case.checkout, "push", "-q", "origin", f"{new}:{branch}")
                        release(path)

                    with (mock.patch.object(copies, "remove_trees", side_effect=advance),
                          mock.patch.object(worktrees, "release_worktree_pair", side_effect=release_after_removal)):
                        code, output = case.retire()
                    side = "local" if where == "local" else "origin"
                    removed = where == "origin after checkout removal"
                    checkout = "absent" if removed else "present"
                    message = (f"The {side} branch changed after the merge check. The checkout is {checkout}. " +
                               f"This attempt removed no branch refs. Run agents retire {row.id} again.")
                    self.assertEqual(code, 1, output)
                    self.assertEqual(output.splitlines(), [*(case.saved_branch_lines(old) if removed else []), message])
                    self.assertIsNone(staff.by_id(row.id))
                    self.assertEqual(git(case.checkout, "rev-parse", branch), new if where == "local" else old)
                    self.assertEqual(git(origin, "rev-parse", branch), old if where == "local" else new)
                    self.assertEqual(case.worktree.is_dir(), not removed)
                    self.assertTrue(unit_retirement.retirement_journal(row).exists())
                finally:
                    case.doCleanups()

    def test_retirement_reports_a_missing_staff_receipt_before_checkout_removal(self) -> None:
        row = staff.by_id(self.unit_staff_id)
        assert row is not None
        read_staff = staff.authority_snapshot
        confirm_receipt = True

        def finish_copy_cleanup(_identity: str) -> None:
            nonlocal confirm_receipt
            confirm_receipt = False

        def authority() -> staff.StaffSnapshot:
            record = read_staff()
            return record if confirm_receipt else replace(record, retirement_cleanup={})

        with (mock.patch.object(staff, "authority_snapshot", side_effect=authority),
              mock.patch.object(copies, "remove_trees", side_effect=finish_copy_cleanup)):
            code, output = self.retire()
        self.assertEqual(code, 1, output)
        self.assertEqual(output.splitlines(), [
            "The staff record does not confirm retirement. The checkout is present. " +
            f"This attempt removed no branch refs. Run agents retire {row.id} again."
        ])
        self.assertIsNone(staff.by_id(row.id))
        self.assertTrue(self.worktree.is_dir())
        self.assertTrue(unit_retirement.retirement_journal(row).exists())
        self.assertTrue(git(self.checkout, "branch", "--list", "alpha-branch"))
        self.assertTrue(git(self.root / "origin.git", "branch", "--list", "alpha-branch"))

    def test_retirement_classifies_origin_push_failures_and_reports_completed_removals(self) -> None:
        for failure in ("origin mismatch", "push destination changes before the final tip check",
                        "push destination changes during the final tip read", "named origin receive pack",
                        "stale lease", "unrelated push error", "stale lease with local ref absent"):
            with self.subTest(failure=failure):
                case = RetireUnitTests()
                case.setUp()
                try:
                    row = staff.by_id(case.unit_staff_id)
                    assert row is not None
                    ref = "refs/heads/alpha-branch"
                    old = git(case.checkout, "rev-parse", ref)
                    new = git(case.checkout, "commit-tree", "-p", old, "-m", "New tip", f"{old}^{{tree}}")
                    local_absent = failure == "stale lease with local ref absent"
                    if failure == "origin mismatch" or failure.startswith("push destination changes"):
                        origin = case.root / "origin.git"
                        push_origin = case.root / "push.git"
                        _ = git(case.root, "clone", "-q", "--bare", str(origin), str(push_origin))

                        def change_push_destination() -> None:
                            _ = git(case.checkout, "remote", "set-url", "--push", "origin", str(push_origin))

                        check_tips = shutdown.require_retirement_branch_tips
                        origin_tip = shutdown.retirement_origin_tip

                        def check_branch(unit: unit_retirement.RetiringUnit, tips: merged_branch.BranchTips, *,
                                         settings: conf.ConfigRead, origin_protected: bool = False) -> None:
                            if failure.endswith("before the final tip check") and not case.worktree.exists():
                                change_push_destination()
                            check_tips(unit, tips, settings=settings, origin_protected=origin_protected)

                        def read_tip(unit: unit_retirement.RetiringUnit, branch_ref: str, *,
                                     settings: conf.ConfigRead) -> merged_branch.PresentTip | merged_branch.AbsentTip:
                            tip = origin_tip(unit, branch_ref, settings=settings)
                            if failure.endswith("during the final tip read") and branch_ref == ref and not case.worktree.exists():
                                change_push_destination()
                            return tip

                        if failure == "origin mismatch":
                            change_push_destination()
                        case.pane_world.add(row, "w1:p1", live=False)
                        with (mock.patch.object(shutdown, "require_retirement_branch_tips", side_effect=check_branch),
                              mock.patch.object(shutdown, "retirement_origin_tip", side_effect=read_tip)):
                            code, output = case.retire()
                        case.assertEqual(code, 0, output)
                        case.assertIn("Origin mismatch between", output)
                        case.assertIsNone(staff.by_id(row.id))
                        case.assertEqual(git(case.checkout, "rev-parse", ref), old)
                        case.assertEqual(git(origin, "rev-parse", ref), old)
                        case.assertEqual(git(push_origin, "rev-parse", ref), old)
                        if failure != "origin mismatch":
                            case.assertFalse(case.worktree.exists())
                            case.assertNotIn("w1:p1", case.pane_world.locations)
                            case.assertFalse(unit_retirement.retirement_journal(row).exists())
                        continue
                    if failure == "named origin receive pack":
                        origin = case.root / "origin.git"
                        invocation = case.root / "receive-pack.log"
                        receive_pack = case.root / "receive-pack"
                        write_text_atomic(receive_pack, "#!/bin/sh\n" +
                            f"printf '%s\\n' \"$1\" > {shlex.quote(str(invocation))}\n" +
                            'exec git-receive-pack "$@"\n')
                        receive_pack.chmod(0o755)
                        _ = git(case.checkout, "config", "remote.origin.receivepack", str(receive_pack))
                        code, output = case.retire()
                        case.assertEqual(code, 0, output)
                        case.assertTrue(invocation.exists(), output)
                        case.assertEqual(invocation.read_text(encoding="utf-8").splitlines(), [str(origin)])
                        case.assertEqual(git(origin, "branch", "--list", "alpha-branch"), "")
                        continue
                    if local_absent:
                        case.save_active_retirement_without_checkout()
                        _ = git(case.checkout, "update-ref", "-d", ref, old)
                    push = origin_deletion._git  # pyright: ignore[reportPrivateUsage]

                    def after_lease(repository: Path, timeout: float, *args: str,
                                    stable_locale: bool = False) -> subprocess.CompletedProcess[str]:
                        if args[:1] == ("push",) or args[4:5] == ("push",):
                            if failure == "unrelated push error":
                                return subprocess.CompletedProcess(args, 1, "", "permission denied to push")
                            _ = git(case.checkout, "push", "-q", "origin", f"{new}:{ref}")
                        return push(repository, timeout, *args, stable_locale=stable_locale)

                    with mock.patch.object(origin_deletion, "_git", side_effect=after_lease):
                        code, output = case.retire()
                    if failure == "unrelated push error":
                        self.assertEqual(code, 0, output)
                        self.assertEqual(output.splitlines(), [
                            *case.saved_branch_lines(old),
                            f"Checkout cleanup is incomplete: Kept origin ref {ref}: stderr: permission denied to push. " +
                            f"Cleanup journal retained. Run agents retire {row.id} again.",
                        ])
                    else:
                        self.assertEqual(code, 1, output)
                        facts = ("The checkout was already absent. The local ref was already absent" if local_absent
                                 else "This attempt removed the checkout. This attempt removed the local ref")
                        self.assertEqual(output.splitlines(), [
                            *case.saved_branch_lines(old),
                            f"The origin branch changed after the merge check. {facts}. " +
                            f"Git rejected the origin lease. Run agents retire {row.id} again.",
                        ])
                    self.assertFalse(case.worktree.exists())
                    self.assertEqual(git(case.checkout, "branch", "--list", "alpha-branch"), "")
                    self.assertEqual(git(case.root / "origin.git", "rev-parse", ref),
                                     old if failure == "unrelated push error" else new)
                    self.assertTrue(unit_retirement.retirement_journal(row).exists())
                finally:
                    case.doCleanups()

    def test_retirement_reports_a_local_ref_missing_before_the_merge_check(self) -> None:
        row = staff.by_id(self.unit_staff_id)
        assert row is not None
        sample = shutdown.retirement_branch_tips

        def no_local(unit: unit_retirement.RetiringUnit, branch: str, *, settings: conf.ConfigRead) -> merged_branch.BranchTips:
            checked = sample(unit, branch, settings=settings)
            return replace(checked, local=merged_branch.AbsentTip()) if branch == unit.branch else checked

        with mock.patch.object(shutdown, "retirement_branch_tips", side_effect=no_local):
            code, output = self.retire()
        self.assertEqual(code, 1, output)
        self.assertEqual(output.splitlines(), [
            "The local branch was missing before the merge check. The checkout is present. " +
            f"This attempt removed no branch refs. Run agents retire {row.id} again.",
        ])
        self.assertEqual(staff.by_id(row.id), row)
        self.assertTrue(self.worktree.is_dir())

    def test_retirement_keeps_dirty_work_hidden_from_the_default_status(self) -> None:
        dirty = self.worktree / "untracked.txt"
        write_text_atomic(dirty, "keep this work\n")
        _ = git(self.checkout, "config", "status.showUntrackedFiles", "no")
        self.assertEqual(git(self.worktree, "status", "--short"), "")
        tip = git(self.checkout, "rev-parse", "alpha-branch")
        code, output = self.retire()
        self.assertEqual(code, 0, output)
        self.assertEqual(output.splitlines(), [
            f"Retirement kept {self.worktree} and its branch refs: uncommitted work in {self.worktree}: untracked.txt.",
        ])
        self.assertIsNone(staff.by_id(self.unit_staff_id))
        self.assertEqual(dirty.read_text(), "keep this work\n")
        self.assertEqual(git(self.checkout, "rev-parse", "alpha-branch"), tip)
        self.assertEqual(git(self.root / "origin.git", "rev-parse", "alpha-branch"), tip)

    def test_legacy_retirement_keeps_a_replacement_checkout_at_the_old_path(self) -> None:
        self.park_without_worktree()
        row = staff.by_id(self.unit_staff_id)
        assert row is not None
        _ = git(self.checkout, "worktree", "add", "-qb", "replacement", str(self.worktree), "main")
        _ = git(self.worktree, "push", "-q", "origin", "replacement")
        commit = git(self.worktree, "rev-parse", "HEAD")
        code, output = self.retire()
        self.assertEqual(code, 1, output)
        self.assertIn(f"checkout {self.worktree} still exists", output)
        self.assertEqual(staff.by_id(row.id), row)
        self.assertEqual(git(self.worktree, "rev-parse", "HEAD"), commit)
        self.assertIn(commit, git(self.checkout, "ls-remote", "--heads", "origin", "replacement"))
        self.assertEqual(self.stops(), [])

    def test_remote_legacy_retirement_checks_the_saved_repository_and_cleans_up_the_pane(self) -> None:
        self.park_without_worktree()
        origin = self.root / "origin.git"
        tip = git(self.checkout, "rev-parse", "alpha-branch")
        row = self.move_to_other_machine()
        row = staff.set_worktree(row.id, staff.RemovedWorktree("mac", self.worktree,
            staff.ParkedBranch("alpha-branch")), expected=row.worktree)
        self.pane_world.add(row, "w1:p1", live=False)
        _ = self.stop_session(DIRECTOR)
        _ = self.stop_session(SEAT)
        journal = self.root / "remote-shutdown/retire-worktrees" / f"{row.id}.json"
        journal.parent.mkdir(parents=True)
        write_text_atomic(journal, json.dumps(self.legacy_retirement_facts(row, pane=True)))
        with (mock.patch.object(build_folders, "repo_word", side_effect=OSError("repository word unreadable")) as word,
              mock.patch.object(shutdown, "retirement_check") as check,
              mock.patch.object(shutdown, "retirement_remove") as remove):
            code, output = self.retire()
        self.assertEqual(code, 0, output)
        self.assertIsNone(staff.by_id(row.id))
        self.assertFalse(journal.exists())
        self.assertNotIn("w1:p1", self.pane_world.locations)
        self.assertEqual(git(self.checkout, "rev-parse", "alpha-branch"), tip)
        self.assertEqual(git(origin, "rev-parse", "alpha-branch"), tip)
        word.assert_not_called()
        check.assert_not_called()
        remove.assert_not_called()

    def test_retirement_retries_a_failed_pane_session_read_or_parked_config_removal(self) -> None:
        for failure in ("pane session read", "parked configuration removal"):
            with self.subTest(failure=failure):
                case = RetireUnitTests()
                case.setUp()
                try:
                    case.check_remote_cleanup_retry(failure)
                finally:
                    case.doCleanups()

    def test_retirement_reports_worker_pane_read_reasons_once(self) -> None:
        row = staff.snapshot().find(kind="worker", parent=self.unit_staff_id)[0]
        for fails_in_stop in (False, True):
            with self.subTest(fails_in_stop=fails_in_stop):
                def observe(_parent: staff.StaffId, _record: staff.StaffSnapshot) -> list[worker_panes.WorkerPane]:
                    if fails_in_stop:
                        raise PermissionError("fixture pane evidence unavailable")
                    return [worker_panes._uncertain(row, "fixture pane evidence unavailable")]  # pyright: ignore[reportPrivateUsage]

                read = observe if not fails_in_stop else mock.Mock(side_effect=[[], PermissionError("fixture pane evidence unavailable")])
                with mock.patch.object(worker_panes, "observe", side_effect=read):
                    code, output = self.retire()
                self.assertEqual(code, 0, output)
                owner = self.unit_staff_id if fails_in_stop else row.name
                self.assertEqual(output.splitlines(), [
                    f"Session cleanup is incomplete: {owner}: fixture pane evidence unavailable. " +
                    f"Cleanup journal retained. Run agents retire {self.unit_staff_id} again.",
                ])
                self.assertTrue(self.worktree.is_dir())

    def test_retirement_reports_a_saved_staff_parse_failure_without_deleting_the_checkout(self) -> None:
        row = self.move_to_other_machine()
        journal = self.root / "remote-shutdown/retire-worktrees" / f"{row.id}.json"
        with mock.patch.object(copies, "remove_trees", side_effect=copies.CopyError("fixture copy failure")):
            code, output = self.retire()
        self.assertEqual(code, 0, output)
        original = journal.read_text()
        saved = cast(dict[str, object], json.loads(original))
        saved["parent"] = 1
        write_text_atomic(journal, json.dumps(saved))
        with mock.patch.object(shutdown, "retirement_remove") as remove:
            code, output = self.retire()
        self.assertEqual(code, 0, output)
        self.assertEqual(len(output.splitlines()), 1, output)
        self.assertIn("Cleanup is incomplete:", output)
        self.assertIn("Cleanup journal retained.", output)
        self.assertNotIn('"cleanup_complete": true', journal.read_text())
        self.assertTrue(self.worktree.is_dir())
        self.assertIsNone(staff.by_id(row.id))
        self.assertTrue(unit_retirement.retirement_journal(row).exists())
        remove.assert_not_called()
        write_text_atomic(journal, original)
        code, output = self.retire()
        self.assertEqual(code, 0, output)
        self.assertFalse(self.worktree.exists())
        self.assertFalse(journal.exists())

    def test_retirement_reports_remote_completion_errors_and_preserves_race_refusals(self) -> None:
        row = self.move_to_other_machine()
        reference = staff.authority_snapshot().qualified_name(row)
        journal = self.root / "remote-shutdown/retire-worktrees" / f"{row.id}.json"
        with mock.patch.object(copies, "remove_trees", side_effect=copies.CopyError("fixture copy failure")):
            code, output = self.retire()
        self.assertEqual(code, 0, output)

        def fail_completion(args: list[str], stdin: str = "",
                            limit: remote.RemoteCallLimit = remote.STANDARD_TIME_LIMIT) -> tuple[int, str]:
            del limit
            request = cast(dict[str, object], json.loads(stdin))
            self.assertEqual(args, ["_unit-local"])
            self.assertEqual(request["action"], "retire-complete")
            return 1, json.dumps({
                "code": 1, "identity": row.id, "session": row.current_session,
                "machine": "mac", "worktree": str(self.worktree), "output": "fixture remote completion failed",
            })

        with mock.patch.object(shutdown, "run_remote", side_effect=fail_completion):
            code, output = self.retire(reference=reference)
        self.assertEqual(code, 0, output)
        self.assertEqual(output.splitlines(), [
            "Remote cleanup is incomplete: fixture remote completion failed. Cleanup journal retained. "
            + f"Run agents retire {row.id} again.",
        ])
        self.assertTrue(journal.exists())
        self.assertTrue(unit_retirement.retirement_journal(row).exists())
        _ = git(self.worktree, "switch", "-qc", "replacement")
        code, output = self.retire(reference=reference)
        self.assertEqual(code, 1, output)
        self.assertEqual(output.splitlines(), [
            "The local branch changed after the merge check. The checkout is present. "
            + f"This attempt removed no branch refs. Run agents retire {row.id} again.",
        ])
        self.assertEqual(git(self.worktree, "branch", "--show-current"), "replacement")
        self.assertTrue(journal.exists())
        self.assertTrue(unit_retirement.retirement_journal(row).exists())

    def test_staff_id_retirement_retry_exits_zero_when_ssh_fails(self) -> None:
        row = self.move_to_other_machine()
        journal = self.root / "remote-shutdown/retire-worktrees" / f"{row.id}.json"
        with mock.patch.object(copies, "remove_trees", side_effect=copies.CopyError("fixture copy failure")):
            code, output = self.retire()
        self.assertEqual(code, 0, output)

        requests: list[str] = []

        def fail_completion(args: list[str], stdin: str = "",
                            limit: remote.RemoteCallLimit = remote.STANDARD_TIME_LIMIT) -> tuple[int, str]:
            del limit
            requests.append(args[0])
            if args == ["_unit-local"]:
                request = cast(dict[str, object], json.loads(stdin))
                self.assertEqual(request["action"], "retire-complete")
                return 1, json.dumps({
                    "code": 1, "identity": row.id, "session": row.current_session,
                    "machine": "mac", "worktree": str(self.worktree), "output": "fixture remote completion failed",
                })
            self.assertEqual(args, ["_retired-retry-journal", row.id])
            self.assertEqual(stdin, "")
            return 255, "fixture remote completion failed"

        forwarding = unit_retirement.retirement_journal(row)
        for retained in (True, False):
            with self.subTest(retained=retained), mock.patch.object(shutdown, "run_remote", side_effect=fail_completion):
                if not retained:
                    forwarding.unlink()
                requests.clear()
                code, output = self.retire()
                self.assertEqual(code, 0, output)
                self.assertEqual(requests, ["_retired-retry-journal", *(["_unit-local"] if retained else [])])
                detail = "Cleanup journal retained. " if retained else ""
                self.assertEqual(output.splitlines(), [
                    "Remote cleanup is incomplete: fixture remote completion failed. "
                    + f"{detail}Run agents retire {row.id} again.",
                ])
                self.assertTrue(journal.exists())
                self.assertEqual(forwarding.exists(), retained)

    def test_retirement_reports_a_remote_checkout_race(self) -> None:
        row = self.move_to_other_machine()
        journal = self.root / "remote-shutdown/retire-worktrees" / f"{row.id}.json"
        with mock.patch.object(copies, "remove_trees", side_effect=copies.CopyError("fixture copy failure")):
            code, output = self.retire()
        self.assertEqual(code, 0, output)
        _ = git(self.worktree, "switch", "-qc", "replacement")

        requests: list[str] = []

        def retry_reply(args: list[str], stdin: str = "",
                        limit: remote.RemoteCallLimit = remote.STANDARD_TIME_LIMIT) -> tuple[int, str]:
            requests.append(args[0])
            if args == ["_unit-local"]:
                self.assertEqual(cast(dict[str, object], json.loads(stdin))["action"], "retire-complete")
                return self.remote_call(args, stdin, limit)
            self.assertEqual(args, ["_retired-retry-journal", row.id])
            try:
                return self.remote_call(args, stdin, limit)
            except shutdown.RetirementRace:
                # The SSH reply omits an uncaught exception on stderr.
                return 1, ""

        with mock.patch.object(shutdown, "run_remote", side_effect=retry_reply):
            code, output = self.retire()
        self.assertEqual(code, 1, output)
        self.assertEqual(requests, ["_retired-retry-journal", "_unit-local"])
        self.assertEqual(output.splitlines(), [
            "The local branch changed after the merge check. The checkout is present. "
            + f"This attempt removed no branch refs. Run agents retire {row.id} again.",
        ])
        self.assertEqual(git(self.worktree, "branch", "--show-current"), "replacement")
        self.assertTrue(journal.exists())
        self.assertTrue(unit_retirement.retirement_journal(row).exists())

    def test_retirement_succeeds_when_the_forwarding_lock_cannot_be_removed(self) -> None:
        row = self.move_to_other_machine()
        lock = unit_retirement.retirement_journal(row).with_suffix(".lock")
        unlink = Path.unlink

        def keep_lock(path: Path, missing_ok: bool = False) -> None:
            if path == lock:
                raise PermissionError("fixture lock removal failed")
            unlink(path, missing_ok=missing_ok)

        with mock.patch.object(Path, "unlink", keep_lock):
            code, output = self.retire()
        self.assertEqual(code, 0, output)
        self.assertIn("alpha retired", output)
        self.assertIsNone(staff.by_id(row.id))
        self.assertFalse(self.worktree.exists())
        self.assertTrue(lock.is_file())

    def test_retirement_retries_forwarding_journal_removal_after_remote_cleanup(self) -> None:
        row = self.move_to_other_machine()
        journal = unit_retirement.retirement_journal(row)
        worktree_journal = self.root / "remote-shutdown/retire-worktrees" / journal.name
        with mock.patch.object(copies, "remove_trees", side_effect=copies.CopyError("fixture copy failure")):
            code, output = self.retire()
        self.assertEqual(code, 0, output)
        self.assertIn(row.id, staff.authority_snapshot().retirement_cleanup)
        unlink = Path.unlink

        def fail_unlink(path: Path, missing_ok: bool = False) -> None:
            if path == journal:
                raise PermissionError("fixture journal unlink failed")
            unlink(path, missing_ok=missing_ok)

        with mock.patch.object(Path, "unlink", fail_unlink):
            code, output = self.retire()
        self.assertEqual(code, 0, output)
        self.assertIn(
            "Journal cleanup is incomplete: fixture journal unlink failed. Cleanup journal retained. "
            + f"Run agents retire {row.id} again.", output.splitlines(),
        )
        self.assertNotIn(row.id, staff.authority_snapshot().retirement_cleanup)
        self.assertFalse(worktree_journal.exists())
        self.assertFalse(self.worktree.exists())
        self.assertTrue(journal.exists())

        code, output = self.retire()
        self.assertEqual(code, 0, output)
        self.assertFalse(journal.exists())

    def test_retirement_reports_missing_cleanup_facts_at_both_journal_reads(self) -> None:
        for when in ("before the first read", "before the second read"):
            with self.subTest(when=when):
                case = RetireUnitTests()
                case.setUp()
                try:
                    row = case.move_to_other_machine()
                    journal = case.root / "remote-shutdown/retire-worktrees" / f"{row.id}.json"
                    with mock.patch.object(copies, "remove_trees", side_effect=copies.CopyError("fixture copy failure")):
                        code, output = case.retire()
                    case.assertEqual(code, 0, output)
                    locks = shutdown.retirement_member_locks

                    @contextmanager
                    def erase_after_lock(owner: staff.StaffRow, record: staff.StaffSnapshot) -> Generator[None]:
                        with locks(owner, record):
                            journal.unlink()
                            yield

                    if when == "before the first read":
                        journal.unlink()
                    with mock.patch.object(shutdown, "retirement_member_locks", erase_after_lock):
                        code, output = case.retire()
                    case.assertEqual(code, 0, output)
                    case.assertEqual(output.splitlines(), [
                        f"Cleanup is incomplete: the staff claim for {row.id} remains, but the cleanup facts are missing.",
                    ])
                    case.assertTrue(case.worktree.exists())
                    case.assertFalse(journal.exists())
                    case.assertTrue(unit_retirement.retirement_journal(row).exists())
                    case.assertIn(row.id, staff.authority_snapshot().retirement_cleanup)
                finally:
                    case.doCleanups()

    def test_retirement_retry_keeps_the_new_terminal_after_the_old_shell_exits(self) -> None:
        with self.subTest("remote pane close"):
            case = RetireUnitTests()
            case.setUp()
            try:
                case.check_remote_cleanup_retry("pane close")
            finally:
                case.doCleanups()

        row = staff.by_id(self.unit_staff_id)
        assert row is not None
        identity = "w1:p1"
        self.pane_world.add(row, identity, live=False)
        pid = pane_record.pane_shell_pid(HerdrPlace("alpha", identity))
        with (mock.patch.object(process_start, "process_start", return_value=process_start.Started("old")),
              mock.patch.object(self.pane_world, "close_retained_pane", return_value=False)):
            code, output = self.retire()
        self.assertEqual(code, 0, output)
        self.assertIn("Pane cleanup is unconfirmed:", output)
        self.assertFalse(self.worktree.exists())
        self.pane_world.locations[identity]["terminal_id"] = "replacement-terminal"
        read_start = process_start.process_start
        observed = process_start.Started("old")

        def read(pid_to_read: int) -> process_start.ProcessStart:
            return observed if pid_to_read == pid else read_start(pid_to_read)

        with (mock.patch.object(process_start, "process_start", side_effect=read),
              mock.patch.object(self.pane_world, "close_retained_pane", wraps=self.pane_world.close_retained_pane) as close):
            code, output = self.retire()
            self.assertEqual(code, 0, output)
            self.assertIn("Pane cleanup is unconfirmed:", output)
            self.assertIsNone(staff.by_id(row.id))
            observed = process_start.Started("reused-pid")
            code, output = self.retire()
            self.assertEqual(code, 0, output)
            self.assertNotIn(identity, [call.args[0] for call in close.call_args_list])
        self.assertIsNone(staff.by_id(row.id))
        self.assertEqual(self.pane_world.locations[identity]["terminal_id"], "replacement-terminal")

    def test_retirement_retry_refuses_a_different_checked_out_branch(self) -> None:
        row = staff.by_id(self.unit_staff_id)
        assert row is not None

        def fail_remove(argv: list[str], cwd: Path | None = None, *,
                        settings: conf.ConfigRead | UseConfiguredValue = UseConfiguredValue.CURRENT
                        ) -> subprocess.CompletedProcess[str]:
            if argv[3:5] == ["worktree", "remove"]:
                return subprocess.CompletedProcess(argv, 1, "", "fixture removal failed")
            return self.fake_run(argv, cwd=cwd, settings=settings)

        with mock.patch.object(unit_retirement, "retirement_run", side_effect=fail_remove):
            code, output = self.retire()
        self.assertEqual(code, 0, output)
        self.assertIn("fixture removal failed", output)
        self.assertTrue(unit_retirement.retirement_journal(row).exists())
        _ = git(self.worktree, "switch", "-qc", "replacement")
        code, output = self.retire()
        self.assertEqual(code, 1, output)
        self.assertIn("The local branch changed after the merge check", output)
        self.assertIsNone(staff.by_id(row.id))
        self.assertEqual(git(self.worktree, "branch", "--show-current"), "replacement")
        self.assertEqual(git(self.checkout, "branch", "--list", "alpha-branch").strip(), "alpha-branch")

    def test_retirement_ignores_an_unrelated_malformed_producer_receipt(self) -> None:
        receipt = pane_record.record_directory() / ".producer-retire-unrelated"
        receipt.parent.mkdir(parents=True, exist_ok=True)
        write_text_atomic(receipt, "{broken")
        code, output = self.retire(reference="alpha/alpha")
        self.assertEqual(code, 0, output)
        self.assertIsNone(staff.by_id(self.unit_staff_id))
        self.assertEqual(receipt.read_text(encoding="utf-8"), "{broken")

    def test_retirement_can_retry_a_journal_unlink_after_staff_removal(self) -> None:
        for reference in ("", "alpha/alpha"):
            with self.subTest(reference=reference):
                case = RetireUnitTests()
                case.setUp()
                try:
                    row = staff.by_id(case.unit_staff_id)
                    assert row is not None
                    journal = unit_retirement.retirement_journal(row)
                    unlink = Path.unlink

                    def fail_unlink(path: Path, missing_ok: bool = False) -> None:
                        if path == journal:
                            raise PermissionError("fixture journal unlink failed")
                        unlink(path, missing_ok=missing_ok)

                    with mock.patch.object(Path, "unlink", fail_unlink):
                        code, output = case.retire(reference=reference)
                    self.assertEqual(code, 0, output)
                    self.assertNotIn("alpha retired", output)
                    self.assertTrue(journal.exists())
                    code, output = case.retire(reference=reference)
                    self.assertEqual(code, 0, output)
                    self.assertIsNone(staff.by_id(row.id))
                    self.assertFalse(journal.exists())
                finally:
                    case.doCleanups()

    def test_retirement_checks_detached_head_and_removes_the_merged_checkout(self) -> None:
        _ = git(self.worktree, "switch", "--detach")
        write_text_atomic(self.worktree / "work.txt", "detached work\n")
        _ = git(self.worktree, "commit", "-qam", "Keep detached work")
        commit = git(self.worktree, "rev-parse", "HEAD")
        code, output = self.retire()
        self.assertEqual(code, 1, output)
        self.assertIn(f"unmerged commits on HEAD: {commit}", output)
        self.assertEqual(git(self.worktree, "rev-parse", "HEAD"), commit)
        _ = git(self.checkout, "merge", "-q", "--no-ff", "-m", "Merge the detached work", commit)
        write_text_atomic(self.worktree / "work.txt", "late detached work\n")
        _ = git(self.worktree, "commit", "-qam", "Keep late detached work")
        late = git(self.worktree, "rev-parse", "HEAD")
        _ = git(self.worktree, "reset", "--hard", commit)
        read_dirty = shutdown.retirement_dirty_paths
        removal_started = False

        def finish_copy_cleanup(_identity: str) -> None:
            nonlocal removal_started
            removal_started = True

        def switch_after_status(path: Path, *, settings: conf.ConfigRead) -> tuple[list[str], bool]:
            result = read_dirty(path, settings=settings)
            if removal_started:
                _ = git(path, "reset", "--hard", late)
            return result

        with (mock.patch.object(copies, "remove_trees", side_effect=finish_copy_cleanup),
              mock.patch.object(shutdown, "retirement_dirty_paths", side_effect=switch_after_status)):
            code, output = self.retire()
        self.assertEqual(code, 1, output)
        self.assertIn("The local branch changed after the merge check", output)
        self.assertEqual(git(self.worktree, "rev-parse", "HEAD"), late)
        self.assertIsNone(staff.by_id(self.unit_staff_id))
        _ = git(self.checkout, "merge", "-q", "--no-ff", "-m", "Merge the late detached work", late)
        code, output = self.retire()
        self.assertEqual(code, 0, output)
        self.assertIsNone(staff.by_id(self.unit_staff_id))
        self.assertFalse(self.worktree.exists())

    @staticmethod
    def open_reservation(identity: str = "reservation-1", *, target: str = "refs/heads/main", holder: Path = ABSENT,
                         lifecycle: str = "outstanding") -> berth_board.Reservation:
        return berth_board.Reservation(identity, target, holder, "refs/heads/alpha", ("a.txt",), lifecycle, "clear")

    @contextmanager
    def berth_answers(self, held: berth_board.Reservation, code: int, stdout: str, stderr: str = "") -> Generator[list[Path | None]]:
        """Answer each release with one result; the list has the folder of each release."""
        folders: list[Path | None] = []

        def run(argv: list[str], cwd: Path | None = None, *,
                settings: conf.ConfigRead | UseConfiguredValue = UseConfiguredValue.CURRENT) -> subprocess.CompletedProcess[str]:
            if argv[0] != "cargo-berth":
                return self.fake_run(argv, cwd, settings=settings)
            self.assertEqual(argv, ["cargo-berth", "release", held.reservation_id, "--json"])
            folders.append(cwd)
            return subprocess.CompletedProcess(argv, code, stdout, stderr)

        with (mock.patch.object(shutdown, "retirement_reservations", return_value=(held,)),
              mock.patch.object(unit_retirement, "retirement_run", side_effect=run)):
            yield folders

    def released_output(self) -> str:
        output = io.StringIO()
        with redirect_stdout(output):
            shutdown.retirement_release_reservations(shutdown.retirement_find_unit("alpha", "alpha"), settings=conf.read("production"))
        return output.getvalue()

    def test_a_finished_berth_reservation_is_released_on_replay(self) -> None:
        ended = json.dumps({"output_contract_version": 7, "payload": {"kind": "no_facts", "reservation_state": "already_ended"}})
        for code, stdout, stderr in ((5, "already has a final disposition", ""),
                                     (5, "", "already has a final disposition"),
                                     (5, ended, ""), (0, "", "")):
            with self.subTest(code=code, stdout=stdout, stderr=stderr), self.berth_answers(self.open_reservation(), code, stdout, stderr):
                self.assertEqual(self.released_output(), "")

    def test_an_open_reservation_is_named_with_the_command_that_ends_it(self) -> None:
        # List 3093: `cargo-berth release` cannot judge a reservation after the retire removed its checkout.
        target = git(self.checkout, "symbolic-ref", "HEAD")
        main = shlex.quote(str(worktree_records.main_checkout(self.worktree)))
        self.assertNotEqual(main, str(self.worktree))
        command = (f"When the work is on {target.removeprefix('refs/heads/')}, end it on {remote.local_machine()} with: env -C {main} "
                   f'cargo-berth resolve reservation-1 --integrated-as "$(git -C {main} rev-parse {target})"\n')
        opening = "Reservation reservation-1 stays open after this retire. cargo-berth: "
        waits = json.dumps({"message": "It waits for a merge. Run `cargo-berth integrate reservation-1`."})
        unread = json.dumps({"message": "Berth cannot read a.txt. Restore access to the holder worktree. "
                                        + "Run `cargo-berth release reservation-1` again."})
        for code, stdout, stderr, expected in (
                (8, waits, "", opening + "It waits for a merge.\n"),
                (9, unread, "", opening + "Berth cannot read a.txt.\n"),
                (5, "", "the ledger is locked", "anomaly: " + opening + "the ledger is locked\n")):
            with self.subTest(code=code), self.berth_answers(self.open_reservation(target=target), code, stdout, stderr):
                self.assertEqual(self.released_output(), expected + command)
        with self.subTest("unknown target"), self.berth_answers(self.open_reservation(target="refs/heads/gone"), 8, waits):
            self.assertEqual(self.released_output(), opening + "It waits for a merge.\n")

    def test_an_open_reason_gives_no_command_and_keeps_the_names_of_the_files(self) -> None:
        # The texts of cargo-berth 943a3e094b (output.rs, verb/release/kept_tip.rs, verb/release/checkpoint_recovery.rs).
        name = "Reservation r1"
        exits = ("If a commit of the target has the work of all files of the reservation, run `cargo-berth resolve r1 "
                 "--integrated-as <commit>`. If the owner dropped the work, or if later work replaced it and each file of the "
                 "reservation is on the target with its final content, run `cargo-berth release r1 --abandon --why <why>`. "
                 "This command ends the protection of all files of the reservation.")
        absent = f"{name} remains outstanding; its protected tip 2222 is absent from refs/heads/main."
        missing = "The integration target does not have these files of reservation r1: src/command/a b.rs, v1. 2.txt, Makefile."
        check = ("Check these files of reservation r1: changed.rs. cargo-berth cannot prove that the integration target has their "
                 "released work, because the content is different or Git cannot compare it.")
        held = (f"{name} does not protect the later changes of these files: foreign.rs. cargo-berth cannot prove that each commit "
                "after 2222 is work of this reservation. Reservation r2 of another worktree holds these files.")
        landing = "When the files are there, run `cargo-berth release r1`."
        outstanding = f"{name} remains outstanding; pending paths: src/lib.rs."
        refused = "cargo-berth refused the checkpoint of r1. The target is `main`."
        retry = "Run `cargo-berth release r1`."
        for message, expected in (
                (f"{absent} Run `cargo-berth integrate r1`. {exits}\n{missing} {landing} {check}", f"{absent} {missing} {check}"),
                (f"{outstanding} Integrate the pending changes. {retry}\n{missing} {landing} {exits}", f"{outstanding} {missing}"),
                (f"{absent} Run `cargo-berth integrate r1`.\n{held} To protect the changes, run `cargo-berth claim --head 2222 "
                 + "--path 'a. b.rs'`. If this claim needs an answer, cargo-berth prints the command.", f"{absent} {held}"),
                (f"{name} remains outstanding. Git object 3333 is missing. Restore the missing Git objects. Run `cargo-berth "
                 + "release r1` again.", f"{name} remains outstanding. Git object 3333 is missing."),
                (f"{name} stays open. Run `cargo-berth release r1` again when the network works. Cause: no route",
                 f"{name} stays open. Cause: no route"),
                (f"{refused} Confirm that all changes in 2222 belong in this checkpoint. Run the commands in this worktree. It must have no uncommitted changes. Replace <new-branch> with an "
                 + "unused branch name. Stop if any command fails. Exit code 8 from the last command is the correct result: the "
                 + "checkpoint is saved, and the reservation stays open. Check for changes with `git status --short`. The `git "
                 + "restore` steps overwrite uncommitted changes, even in files that this commit does not change. Only the holder "
                 + "of reservation r2 can approve and run step 1. Do not run it for another holder. Wait until step 1 succeeds "
                 + "before you start step 2.\n1. Only if the holder of r2 agrees, that holder runs `cargo-berth release r2 "
                 + "--keep-work --why 'Keep the original commit'`.\n2. `git switch -c <new-branch> 1111`\n3. `git cherry-pick -x "
                 + f"2222`\n4. `cargo-berth release r1`\n{missing}", f"{refused} {missing}"),
                (f"{refused} cargo-berth cannot isolate your work in this range.\n1. Compare the commits with `main`.\n2. On a new "
                 + "branch, rebuild only your changes with the other owner.\n3. Check the claim boundaries before you retry "
                 + "`cargo-berth release r1`.", f"{refused} cargo-berth cannot isolate your work in this range."),
                *((f"{name} stays open. {action}", f"{name} stays open.") for action in (
                    f"Restore access to the worktree. {retry}", f"Integrate topic. {retry}",
                    f"Restore the tip on the target. {retry}", f"Register a worktree for the target. {retry}",
                    "Restore the commit to the target. Run cargo-berth release r1 again.",
                    "Restore the target branch. Then run `cargo-berth release r1`.",
                    "To confirm the merge, run `cargo-berth release r1` without that variable.",
                    "Put your own commits directly on 2222.", "Correct the cause.", "Install Git with merge replay support.",
                    "Create a new branch from `main` with only your own commits. Abandon the old claims.",
                    "If the work goes to a different branch, run `cargo-berth retarget r1 --target <branch>`. If the work landed, run "
                    + "`cargo-berth resolve r1 --integrated-as <commit>`.")),
                (f"{name} stays open. Check `odd name.rs`.", f"{name} stays open. Check `odd name.rs`.")):
            with self.subTest(expected):
                result = subprocess.CompletedProcess(["cargo-berth"], 8, json.dumps({"message": message}), "")
                self.assertEqual(shutdown.retirement_open_reason(result), expected)

    def test_a_retire_reads_the_reservations_of_its_own_checkout(self) -> None:
        unit = shutdown.retirement_find_unit("alpha", "alpha")
        own = self.open_reservation(holder=self.worktree)
        board = berth_board.Board((own, self.open_reservation("other", holder=self.checkout),
                                   self.open_reservation("ended", holder=self.worktree, lifecycle="released")))
        with mock.patch.object(berth_board, "read_board", return_value=board) as read:
            self.assertEqual(RESERVATIONS(unit), (own,))
            read.assert_called_once_with(self.worktree)
            read.reset_mock()
            self.assertEqual(RESERVATIONS(replace(unit, worktree=ABSENT)), ())
            read.assert_called_once_with(unit.production.checkout)

    def test_an_unreadable_board_is_named_and_a_repository_without_cargo_berth_is_not(self) -> None:
        for board, expected in (
                (berth_board.BoardUnavailable("the ledger\nis damaged."),
                 f"The cargo-berth board of {self.worktree} is not readable: the ledger is damaged. "
                 + "The retire cannot name the open reservations of this unit.\n"),
                (berth_board.BoardUnavailable("no ledger", ledger_missing=True), ""),
                (berth_board.Board((), configured=False), "")):
            with (self.subTest(board=board), mock.patch.object(berth_board, "read_board", return_value=board),
                  mock.patch.object(shutdown, "retirement_reservations", RESERVATIONS)):
                self.assertEqual(self.released_output(), expected)

    def test_a_remote_retire_names_an_open_reservation_again_after_an_interruption(self) -> None:
        _ = self.move_to_other_machine()
        reply = json.dumps({"message": "It waits for a merge."})
        line = "Reservation reservation-1 stays open after this retire. cargo-berth: It waits for a merge."
        held = self.open_reservation(target=git(self.checkout, "symbolic-ref", "HEAD"))
        with self.berth_answers(held, 8, reply) as folders:
            with mock.patch.object(shutdown, "retirement_close_idle_shell", return_value=False):
                _, output = self.retire()
            self.assertIn(line, output)
            self.assertIn("cargo-berth resolve reservation-1 --integrated-as", output)
            self.assertFalse(self.worktree.exists())
            code, output = self.retire()
        self.assertEqual(code, 0, output)
        self.assertIn(line, output)
        self.assertIn("cargo-berth resolve reservation-1 --integrated-as", output)
        self.assertEqual(len(folders), 2)
        self.assertEqual(folders[0], self.worktree)
        self.assertNotEqual(folders[1], self.worktree)

    def test_dead_sessions_orphan_group_is_signalled_after_identity_checks(self) -> None:
        child = self.orphan_child(DIRECTOR)
        self.claude = []
        unit = shutdown.retirement_find_unit("alpha", "alpha")
        settings = conf.read("production")
        for platform, ps_status in (("linux", 0), ("darwin", 0), ("darwin", 1)):
            with self.subTest(platform=platform, ps_status=ps_status), ExitStack() as reads:
                if platform == "darwin":
                    _ = reads.enter_context(mock.patch.object(sys, "platform", platform))
                    _ = reads.enter_context(mock.patch.object(Path, "read_bytes", side_effect=FileNotFoundError(2, "No such file or directory", "/proc/TEST/environ")))
                    _ = reads.enter_context(mock.patch.object(Path, "read_text", side_effect=FileNotFoundError(2, "No such file or directory", "/proc/TEST/stat")))
                    _ = reads.enter_context(mock.patch.object(pane_record, "process_parent", return_value=123))
                    _ = reads.enter_context(mock.patch.object(pane_reader, "darwin_process_environment", return_value={"CLAUDE_CODE_SESSION_ID": DIRECTOR}))
                    _ = reads.enter_context(mock.patch.object(shutdown, "retirement_proc_start", return_value="TEST-start"))
                    _ = reads.enter_context(mock.patch.object(unit_retirement, "retirement_run", return_value=subprocess.CompletedProcess(
                        ["ps"], ps_status, f"{child.pid}\n", "TEST-incomplete process list" if ps_status else "")))
                    _ = reads.enter_context(mock.patch.object(unit_move, "processes_inside", return_value=[child.pid]))
                    _ = reads.enter_context(mock.patch.object(process_start, "process_start", return_value=process_start.Started("TEST-start")))
                with (mock.patch.object(process_group, "send_process_group") as send,
                      mock.patch.object(shutdown, "retirement_alive", return_value=False)):
                    left = shutdown.retirement_stop_orphan(unit, child.pid, DIRECTOR, settings=settings)
                if ps_status:
                    send.assert_not_called()
                    self.assertEqual(len(left), 1, left)
                    self.assertIn(f"unowned process {child.pid}", left[0])
                    self.assertIn("ps -axo pid=: TEST-incomplete process list", left[0])
                else:
                    self.assertEqual(left, [])
                    send.assert_called_once_with(child.pid, signal.SIGTERM)
                self.assertIsNone(child.poll(), "the test patches the signal; the child still runs")

    def checkout_tab(self) -> int:
        row = staff.by_id(self.unit_staff_id)
        assert row is not None
        world = self.pane_world
        world.add(row, "w1:p3", live=False, label="shell", tab="w1:t3")
        world.screens["w1:p3"] = "previous command\ncheckout% "
        result = world.result

        def read(*arguments: str, **limits: float) -> dict[str, object]:
            if arguments[:2] == ("tab", "list"):
                return {"tabs": [{"tab_id": "w1:t3", "label": "notes"}]}
            if arguments == ("pane", "process-info", "--pane", "w1:p3") and "w1:p3" in world.foreground:
                if world.foreground["w1:p3"][1] == "sleep":
                    # The descendant reader sees sleep. The foreground group still belongs to the shell.
                    with mock.patch.dict(world.foreground):
                        del world.foreground["w1:p3"]
                        return result(*arguments, **limits)
            return result(*arguments, **limits)

        _ = self.enterContext(mock.patch.object(world, "result", side_effect=read))
        _ = self.enterContext(mock.patch.object(herdr, "live_sessions", return_value=[{"name": "agents"}]))
        return pane_record.pane_shell_pid(HerdrPlace("agents", "w1:p3"))

    def test_retirement_closes_only_empty_tabs_inside_the_checkout_after_the_check(self) -> None:
        shell = self.checkout_tab()
        row = staff.by_id(self.unit_staff_id)
        assert row is not None
        world = self.pane_world
        world.add(row, "w1:p4", live=False, label="outside", tab="w1:t4")
        world.screens["w1:p4"] = "elsewhere% "
        parent = staff.snapshot().parent_of(row)
        assert parent is not None
        world.record(parent, "w1:p3")
        self.assertIn("w1:p3", pane_record.read(world.session))
        unit = shutdown.retirement_find_unit("alpha", "alpha")
        world.add(row, "w1:p5", live=False, label="logs", tab="w1:t5")
        world.screens["w1:p5"] = "checkout%"
        world.record(parent, "w1:p5")
        logs = pane_record.pane_shell_pid(HerdrPlace("agents", "w1:p5"))
        retire_launch = pane_launch.retire_launch

        def remove_launch(path: Path, pane: str, original: pane_launch.PaneLaunch) -> None:
            if pane == "w1:p5":
                raise OSError("cannot save launch records")
            retire_launch(path, pane, original)

        with (mock.patch.object(unit_move, "processes_inside", return_value=[shell, logs]),
              mock.patch.object(pane_launch, "retire_launch", side_effect=remove_launch)):
            result = shutdown.retire_local_unit(unit, settings=conf.read("production"), record=staff.snapshot(),
                                                saved={}, run=shutdown.RetirementRun.CHECK)
            self.assertEqual(result, shutdown.RetirementResult.COMPLETE)
            self.assertEqual(world.closed, [])
            self.assertTrue(self.worktree.exists())
            code, output = self.retire()
        self.assertEqual(code, 0, output)
        self.assertFalse(self.worktree.exists(), output)
        self.assertIn('closed the empty tab "notes" (agents:w1:p3)', output)
        self.assertIn(("w1:p3", "terminal-w1:p3"), world.closed)
        self.assertNotIn("w1:p3", pane_record.read(world.session))
        self.assertIn(("w1:p5", "terminal-w1:p5"), world.closed)
        self.assertIn("anomaly: agents:w1:p5: cannot save launch records", output.splitlines())
        self.assertNotIn("stays open", output)
        self.assertIn("w1:p4", world.locations)
        self.assertNotIn("outside", output)

    def test_retirement_names_the_checkout_tab_that_has_work_or_unknown_facts(self) -> None:
        shell = self.checkout_tab()
        world = self.pane_world
        for case, reason in (("editor", f"a program runs in the foreground: vim (process {shell + 88})"),
                             ("job", "background job"), ("agent", "agent runs"),
                             ("text", "unsent text"), ("screen", "cannot read the screen")):
            with self.subTest(case=case), ExitStack() as changes:
                inside = [shell]
                if case == "editor":
                    world.foreground["w1:p3"] = (shell + 88, "vim", ["vim"])
                    inside.insert(0, shell + 88)
                if case == "agent":
                    world.activate("TEST-visitor", "w1:p3", "claude")
                if case == "job":
                    world.foreground["w1:p3"] = (shell + 88, "sleep", ["sleep", "60"])
                if case == "text":
                    changes.enter_context(mock.patch.dict(world.screens, {"w1:p3": "checkout% echo hello"}))
                if case == "screen":
                    _ = changes.enter_context(mock.patch.object(world, "read", side_effect=herdr_types.HerdrFailure("offline")))
                _ = changes.enter_context(mock.patch.object(unit_move, "processes_inside", return_value=inside))
                _ = changes.enter_context(mock.patch.object(shutdown, "retirement_process_ended", return_value=False))
                code, output = self.retire()
                _ = world.foreground.pop("w1:p3", None)
                self.assertEqual(code, 1, output)
                self.assertIn('tab "notes" (agents:w1:p3) stays open', output)
                self.assertIn(reason, output)
                self.assertIn(f"End its work or close the tab, then run agents retire {self.unit_staff_id}.", output)
                self.assertEqual(world.closed, [])
                self.assertTrue(self.worktree.exists())
                self.assertIsNotNone(staff.by_id(self.unit_staff_id))

    def test_retirement_keeps_the_checkout_when_a_program_starts_after_the_check(self) -> None:
        shell = self.checkout_tab()
        world = self.pane_world

        def inside(folder: Path) -> list[int]:
            self.assertEqual(folder, self.worktree)
            if self.unit_staff_id in staff.authority_snapshot().retirement_cleanup:
                world.foreground["w1:p3"] = (shell + 88, "vim", ["vim"])
                return [shell + 88, shell]
            return [shell]

        with mock.patch.object(unit_move, "processes_inside", side_effect=inside):
            code, output = self.retire()
        self.assertEqual(code, 0, output)
        self.assertIn('tab "notes" (agents:w1:p3) stays open', output)
        self.assertIn(f"a program runs in the foreground: vim (process {shell + 88})", output)
        self.assertIn(f"agents retire {self.unit_staff_id}", output)
        self.assertIn("Cleanup journal retained", output)
        self.assertIn("w1:p3", world.locations)
        self.assertTrue(self.worktree.exists())

    def test_retirement_skips_orphan_signals_when_a_pane_is_unreadable(self) -> None:
        shell = self.checkout_tab()
        child = self.orphan_child(DIRECTOR)
        world = self.pane_world

        def inside(folder: Path) -> list[int]:
            self.assertEqual(folder, self.worktree)
            if self.unit_staff_id in staff.authority_snapshot().retirement_cleanup:
                world.shells["w1:p3"] = child.pid
                world.unknown["w1:p3"] = "process info unavailable"
                return [child.pid]
            return [shell]

        with (mock.patch.object(unit_move, "processes_inside", side_effect=inside),
              mock.patch.object(process_group, "send_process_group") as send,
              mock.patch.object(shutdown, "retirement_stop_orphan", wraps=shutdown.retirement_stop_orphan) as stop):
            code, output = self.retire()
        self.assertEqual(code, 0, output)
        stop.assert_not_called()
        send.assert_not_called()
        self.assertIn('Cannot read tab "notes" (agents:w1:p3)', output)
        self.assertIn("Cleanup journal retained", output)
        self.assertTrue(self.worktree.exists())
        self.assertIn("w1:p3", world.locations)

    def test_retirement_checks_the_checkout_again_before_it_closes_a_tab(self) -> None:
        for change in ("folder", "lock", "reused pid"):
            with self.subTest(change=change), ExitStack() as stack:
                case = RetireUnitTests()
                case.setUp()
                _ = stack.callback(case.doCleanups)
                shell = case.checkout_tab()
                inside = [shell]
                remove = copies.remove_trees

                def change_checkout(owner: str) -> None:
                    remove(owner)
                    if change == "folder":
                        inside.clear()
                    elif change == "reused pid":
                        case.pane_world.shells["w1:p3"] = shell + 88
                    else:
                        lease = case.worktree.with_name(case.worktree.name + ".lease.json")
                        _ = lease.write_text("{}\n")
                        lock = case.worktree.with_name(case.worktree.name + ".lock")
                        descriptor = stack.enter_context(lock.open("w+"))
                        fcntl.flock(descriptor, fcntl.LOCK_EX)

                with (mock.patch.object(unit_move, "processes_inside", return_value=inside),
                      mock.patch.object(copies, "remove_trees", side_effect=change_checkout)):
                    code, output = case.retire()
                self.assertEqual(code, 0, output)
                self.assertIn("w1:p3", case.pane_world.locations, output)
                self.assertEqual(case.worktree.exists(), change != "folder", output)
                if change == "lock":
                    self.assertIn("the worktree lock is held", output)
                elif change == "reused pid":
                    self.assertIn("live processes remain", output)
                else:
                    self.assertNotIn("notes", output)

    def test_unowned_or_live_sessions_process_is_named_and_never_signalled(self) -> None:
        unit = shutdown.retirement_find_unit("alpha", "alpha")
        settings = conf.read("production")
        for platform in ("linux", "darwin"):
            for session_id, live_owner in ((SEAT, False), (DIRECTOR, True)):
                with self.subTest(platform=platform, session_id=session_id, live_owner=live_owner), ExitStack() as reads:
                    child = self.orphan_child(session_id)
                    self.claude = [session(DIRECTOR, "alpha", 4101)] if live_owner else []
                    if platform == "darwin":
                        _ = reads.enter_context(mock.patch.object(sys, "platform", platform))
                        _ = reads.enter_context(mock.patch.object(Path, "read_bytes", side_effect=FileNotFoundError(2, "No such file or directory", "/proc/TEST/environ")))
                        _ = reads.enter_context(mock.patch.object(Path, "read_text", side_effect=FileNotFoundError(2, "No such file or directory", "/proc/TEST/stat")))
                        _ = reads.enter_context(mock.patch.object(pane_record, "process_parent", return_value=123))
                        _ = reads.enter_context(mock.patch.object(pane_reader, "darwin_process_environment", return_value={"CLAUDE_CODE_SESSION_ID": session_id}))
                        _ = reads.enter_context(mock.patch.object(shutdown, "retirement_proc_start", return_value="TEST-start"))
                        _ = reads.enter_context(mock.patch.object(unit_retirement, "retirement_run", return_value=subprocess.CompletedProcess(
                            ["ps"], 0, "TEST-shell\n", "")))
                    with mock.patch.object(process_group, "send_process_group") as send:
                        left = shutdown.retirement_stop_orphan(unit, child.pid, DIRECTOR, settings=settings)
                    send.assert_not_called()
                    self.assertEqual(len(left), 1, left)
                    for detail in (f"unowned process {child.pid}, parent ", "command ", "start ", str(self.worktree)):
                        self.assertIn(detail, left[0])
                    if platform == "darwin":
                        self.assertNotIn("Errno 2", left[0])
                        self.assertIn("parent 123, command TEST-shell, start TEST-start", left[0])
                        self.assertEqual(shutdown.retirement_process_session(child.pid), session_id)
                        self.assertEqual(shutdown.retirement_command_name(child.pid), "TEST-shell")

        rows = [("mac", True, "w1:p1", True, False), ("mac", False, "w1:p1", True, False),
                ("mac", True, "w1:p3", True, False), (remote.local_machine(), False, "w1:p1", True, False)]
        rows.extend((machine, at_shell, "w1:p1", inside_worktree, removal_fails)
                    for machine in (remote.local_machine(), "mac")
                    for at_shell, inside_worktree, removal_fails in ((True, False, False),
                                                                    (False, False, False), (True, True, True)))
        for machine, at_shell, pane, inside_worktree, removal_fails in rows:
            with self.subTest(machine=machine, at_shell=at_shell, pane=pane,
                              inside_worktree=inside_worktree, removal_fails=removal_fails):
                case = RetireUnitTests()
                case.setUp()
                try:
                    if machine == remote.local_machine():
                        row = staff.by_id(case.unit_staff_id)
                        assert row is not None
                    else:
                        row = case.move_to_other_machine()
                    case.pane_world.add(row, "w1:p1", live=False)
                    if pane != "w1:p1":
                        case.pane_world.add(row, pane, live=False, label="TEST-visitor")
                    shell = pane_record.pane_shell_pid(HerdrPlace("agents", pane))
                    succeeds = not removal_fails and (not inside_worktree or at_shell and pane == "w1:p1")
                    closes = succeeds and at_shell and pane == "w1:p1"
                    if not at_shell:
                        case.pane_world.activate("TEST-visitor", "w1:p1", "claude")
                    def inside(worktree: Path) -> list[int]:
                        case.assertEqual(worktree, case.worktree)
                        return [shell] if inside_worktree and pane in case.pane_world.locations else []
                    close = case.pane_world.close_retained_pane
                    def close_last(identity: str, *, terminal: str = "") -> bool:
                        case.assertEqual(remote.local_machine(), machine)
                        case.assertFalse(case.worktree.exists())
                        case.assertIsNone(staff.authority_snapshot().by_id(case.unit_staff_id))
                        return close(identity, terminal=terminal)
                    remove = shutdown.retirement_remove
                    def remove_worktree(unit: unit_retirement.RetiringUnit, checked: shutdown.RetirementCheck, *,
                                         close_tabs: Callable[[], str], settings: conf.ConfigRead) -> list[str]:
                        return ["TEST-removal failed"] if removal_fails else remove(unit, checked, close_tabs=close_tabs, settings=settings)
                    with (mock.patch.object(unit_move, "processes_inside", side_effect=inside),
                          mock.patch.object(shutdown, "retirement_process_session", return_value=""),
                          mock.patch.object(shutdown, "retirement_proc_start", return_value="TEST-start"),
                          mock.patch.object(shutdown, "retirement_process_ended", return_value=False),
                          mock.patch.object(shutdown, "retirement_remove", side_effect=remove_worktree),
                          mock.patch.object(case.pane_world, "close_retained_pane", side_effect=close_last),
                          mock.patch.object(process_group, "send_process_group") as send):
                        code, output = case.retire()
                    send.assert_not_called()
                    case.assertEqual(case.pane_world.signals, [])
                    case.assertEqual(code, 0 if succeeds or removal_fails else 1, output)
                    case.assertEqual(case.pane_world.closed, [("w1:p1", "terminal-w1:p1")] if closes else [])
                    if succeeds:
                        if closes:
                            case.assertNotIn("anomaly:", output)
                        else:
                            case.assertEqual(output.count("Cleanup journal retained."), 1, output)
                            case.assertIn("Foreground work remains: pane alpha:w1:p1 stays open.", output)
                            case.assertIn("w1:p1", case.pane_world.locations)
                        case.assertFalse(case.worktree.exists())
                        case.assertIsNone(staff.by_id(row.id))
                    else:
                        if removal_fails:
                            case.assertIn("TEST-removal failed", output)
                        else:
                            case.assertIn(f"unowned process {shell}", output)
                            case.assertEqual(staff.by_id(row.id), row)
                            case.assertFalse(unit_retirement.retirement_journal(row).exists())
                            case.assertFalse((case.root / "remote-shutdown/retire-worktrees" / f"{row.id}.json").exists())
                        case.assertTrue(case.worktree.is_dir())
                        if removal_fails:
                            case.assertIsNone(staff.by_id(row.id))
                finally:
                    case.doCleanups()

        replacements = (
            ("local active cleanup", remote.local_machine()),
            ("remote active cleanup", "mac"),
            ("remote active cleanup without saved shell identity", "mac"),
            ("local old record without saved shell identity", remote.local_machine()),
            ("remote old record without saved shell identity", "mac"),
        )
        for scenario, machine in replacements:
            with self.subTest(scenario=scenario):
                case = RetireUnitTests()
                case.setUp()
                try:
                    old_record = "old record" in scenario
                    journal_retry = scenario == "remote active cleanup without saved shell identity"
                    if machine == remote.local_machine():
                        row = staff.by_id(case.unit_staff_id)
                        assert row is not None
                        journal = unit_retirement.retirement_journal(row)
                    else:
                        row = case.move_to_other_machine()
                        journal = case.root / "remote-shutdown/retire-worktrees" / f"{row.id}.json"
                    case.pane_world.add(row, "w1:p1", live=False)
                    assert isinstance(row.parent, staff.ReportsTo)
                    other = fixture_member("unit", name="TEST-other", parent=row.parent.id,
                                           runtime_id=fixture_runtime_id("TEST-other"))
                    observed = pane_record.launch("w1:p1", other.current_session, str(case.root),
                                                 {"CLAUDE_CONFIG_DIR": str(case.config)}, ["claude", "-n", other.name])
                    replacement = pane_launch.retained_launch(observed, staff.snapshot())
                    remove = shutdown.retirement_remove

                    def replace_pane() -> None:
                        case.pane_world.locations["w1:p1"]["terminal_id"] = "TEST-new-terminal"
                        case.pane_world.locations["w1:p1"]["label"] = other.name
                        pane_record.write("alpha", observed)

                    def replace_after_cleanup(unit: unit_retirement.RetiringUnit, checked: shutdown.RetirementCheck, *,
                                         close_tabs: Callable[[], str], settings: conf.ConfigRead) -> list[str]:
                        result = remove(unit, checked, close_tabs=close_tabs, settings=settings)
                        case.assertEqual(result, [])
                        replace_pane()
                        return result

                    origin = case.root / "origin.git"
                    local_refs, origin_refs = git(case.checkout, "for-each-ref"), git(origin, "for-each-ref")
                    if old_record:
                        _ = git(case.checkout, "worktree", "remove", "--force", str(case.worktree))
                        row = staff.set_worktree(row.id, staff.RemovedWorktree(machine, case.worktree,
                            staff.ParkedBranch("alpha-branch")), expected=row.worktree)
                        _ = case.stop_session(DIRECTOR)
                        _ = case.stop_session(SEAT)
                        journal.parent.mkdir(parents=True)
                        write_text_atomic(journal, json.dumps(case.legacy_retirement_facts(row, pane=True)))
                        replace_pane()
                    saved_pane = case.pane_world.locations["w1:p1"].copy()
                    with (mock.patch.object(shutdown, "retirement_remove", side_effect=replace_after_cleanup),
                          mock.patch.object(roster, "peer_snapshot", return_value=roster.Roster([], [])),
                          mock.patch.object(process_group, "send_process_group") as send):
                        if journal_retry:
                            first_code, first_output = case.retire()
                            case.assertEqual(first_code, 0, first_output)
                            case.assertIsNone(staff.by_id(row.id))
                            case.assertTrue(journal.exists())
                            legacy = cast(dict[str, object], json.loads(journal.read_text(encoding="utf-8")))
                            _ = legacy.pop("shell_pid", None)
                            _ = legacy.pop("shell_start", None)
                            write_text_atomic(journal, json.dumps(legacy) + "\n")
                        code, output = case.retire()
                    send.assert_not_called()
                    case.assertEqual(code, 0, output)
                    case.assertEqual(case.pane_world.closed, [])
                    case.assertEqual(pane_record.read("alpha").get("w1:p1"), replacement)
                    case.assertEqual(case.pane_world.locations["w1:p1"]["terminal_id"], "TEST-new-terminal")
                    case.assertIn("terminal identity changed", output)
                    if old_record:
                        case.assertEqual(case.pane_world.locations["w1:p1"], saved_pane)
                        case.assertIn("retired record removed", output)
                        case.assertFalse(journal.exists())
                        case.assertEqual(git(case.checkout, "for-each-ref"), local_refs)
                        case.assertEqual(git(origin, "for-each-ref"), origin_refs)
                    else:
                        case.assertEqual(output.count("Cleanup journal retained."), 1, output)
                        case.assertIn("Pane cleanup is unconfirmed: alpha:w1:p1:", output)
                    if journal_retry:
                        case.assertIn("The journal has no shell identity.", output)
                        case.assertIn(f"Run agents retire {row.id} again.", output)
                    case.assertFalse(case.worktree.exists())
                    case.assertIsNone(staff.by_id(row.id))
                finally:
                    case.doCleanups()

    def test_a_process_that_ended_after_the_list_gives_no_line(self) -> None:
        self.claude = []
        unit = shutdown.retirement_find_unit("alpha", "alpha")
        settings = conf.read("production")
        child = self.orphan_child(DIRECTOR)
        child.kill()
        _ = child.wait()
        self.assertEqual(shutdown.retirement_stop_orphan(unit, child.pid, DIRECTOR, settings=settings), [])
        live = self.orphan_child(SEAT)
        for observed, lines in ((process_start.Zombie("TEST-start"), 0), (process_start.Unreadable("TEST-unreadable"), 1)):
            with (self.subTest(observed=observed),
                  mock.patch.object(process_start, "process_start", return_value=observed)):
                left = shutdown.retirement_stop_orphan(unit, live.pid, DIRECTOR, settings=settings)
                self.assertEqual(len(left), lines, left)

    def test_a_process_that_ended_after_the_list_does_not_refuse_the_retire(self) -> None:
        self.claude = []
        unit = shutdown.retirement_find_unit("alpha", "alpha")
        settings = conf.read("production")
        ended = self.orphan_child(DIRECTOR)
        ended.kill()
        _ = ended.wait()
        live = self.orphan_child(SEAT)

        def check(pid: int) -> None:
            with mock.patch.object(unit_move, "processes_inside", return_value=[pid]):
                shutdown.check_retirement_processes(unit, staff.snapshot(), pane_reader.NoPane("TEST-pane"), settings=settings)

        check(ended.pid)
        with self.assertRaisesRegex(shutdown.RetirementBeforeRemoval, f"unowned process {live.pid}"):
            check(live.pid)
        with (mock.patch.object(process_start, "process_start", return_value=process_start.Unreadable("TEST-unreadable")),
              self.assertRaisesRegex(shutdown.RetirementBeforeRemoval, f"unowned process {ended.pid}")):
            check(ended.pid)

    def test_orphan_start_time_change_before_signal_refuses_without_sending(self) -> None:
        child = self.orphan_child(DIRECTOR)
        self.claude = []
        unit = shutdown.retirement_find_unit("alpha", "alpha")
        birth = shutdown.retirement_proc_start(child.pid)
        with (mock.patch.object(shutdown, "retirement_proc_start", side_effect=[birth, birth, birth, "reused"]),
              mock.patch.object(process_group, "send_process_group") as send):
            left = shutdown.retirement_stop_orphan(unit, child.pid, DIRECTOR, settings=conf.read("production"))
        send.assert_not_called()
        self.assertTrue(any("identity changed before signal" in line for line in left), left)

    def test_refuses_uncommitted_work_and_an_unmerged_checkpoint_and_changes_nothing(self) -> None:
        for machine in (remote.local_machine(), "mac"):
            with self.subTest(machine=machine):
                case = self if machine == remote.local_machine() else RetireUnitTests()
                if case is not self:
                    case.setUp()
                    self.addCleanup(case.doCleanups)
                    _ = case.move_to_other_machine()
                _ = (case.worktree / "late.txt").write_text("late\n", encoding="utf-8")
                _ = git(case.worktree, "add", "late.txt")
                _ = git(case.worktree, "commit", "-q", "-m", "checkpoint(alpha): the late work")
                _ = (case.worktree / "draft.txt").write_text("draft\n", encoding="utf-8")
                before = case.doc.read_text(encoding="utf-8")

                code, output = case.retire()

                case.assertEqual(code, 1)
                case.assertIn(f"refused: uncommitted work in {case.worktree}: draft.txt", output)
                case.assertEqual(case.calls, [])
                case.assertTrue(case.worktree.is_dir())
                case.assertEqual(case.doc.read_text(encoding="utf-8"), before)

                case.assertIn("unmerged commits on alpha-branch", output)
                case.assertIsInstance(case.unit_worktree(), staff.PresentWorktree)

        for unmerged, tail_match, fetch_tags in ((False, False, False), (True, False, False),
                                                (True, True, False), (False, False, True)):
            with self.subTest(origin_merge_branch=True, unmerged=unmerged, tail_match=tail_match, fetch_tags=fetch_tags):
                case = RetireUnitTests()
                case.setUp()
                try:
                    if not tail_match:
                        _ = git(case.checkout, "push", "-q", "origin", "main")
                    _ = git(case.checkout, "branch", "-m", "main", "local-checkout")
                    _ = git(case.checkout, "update-ref", "-d", "refs/remotes/origin/main")
                    if unmerged:
                        write_text_atomic(case.worktree / "late.txt", "late\n")
                        _ = git(case.worktree, "add", "late.txt")
                        _ = git(case.worktree, "commit", "-q", "-m", "checkpoint(alpha): the late work")
                    commit = git(case.worktree, "rev-parse", "HEAD")
                    if tail_match:
                        _ = git(case.checkout, "push", "-q", "origin", f"{commit}:refs/heads/a/main")
                    if fetch_tags:
                        _ = git(case.checkout, "config", "remote.origin.tagOpt", "--tags")
                        _ = git(case.checkout, "push", "-q", "origin", f"{commit}:refs/tags/TEST-origin-tag")
                        case.assertEqual(git(case.checkout, "for-each-ref", "refs/tags/TEST-origin-tag"), "")
                    unit = shutdown.retirement_find_unit("alpha", "alpha")
                    refusals = shutdown.retirement_refusals(unit, settings=conf.read("production"))
                    case.assertEqual(refusals, [f"unmerged commits on alpha-branch: {commit}"] if unmerged else [])
                    case.assertEqual(git(case.checkout, "branch", "--list", "main"), "")
                    case.assertEqual(git(case.checkout, "for-each-ref", "refs/remotes/origin/main"), "")
                    if fetch_tags:
                        case.assertEqual(git(case.checkout, "for-each-ref", "refs/tags/TEST-origin-tag"), "")
                    case.assertEqual(case.calls, [])
                    case.assertTrue(case.worktree.is_dir())
                finally:
                    case.doCleanups()

        for branch_state, expect_refusal in (
            ("cherry-picked", False),
            ("content through another merge, later file change", False),
            ("content missing", True),
            ("cherry-picked then reverted", True),
            ("conflict", True),
            ("missing merge ref after rev-list", True),
            ("stale local, published revert", True),
            ("custom driver", True),
            ("merge-only content", True),
        ):
            with self.subTest(branch_state=branch_state):
                case = RetireUnitTests()
                case.setUp()
                try:
                    if branch_state == "merge-only content":
                        _ = git(case.worktree, "reset", "--hard", "main")
                        write_text_atomic(case.worktree / "merge-only.txt", "work saved by the merge\n")
                        _ = git(case.worktree, "add", "merge-only.txt")
                        tree = git(case.worktree, "write-tree")
                        commit = git(case.worktree, "commit-tree", tree, "-p", "main^1", "-p", "main^2", "-m", "Keep merge work")
                        _ = git(case.worktree, "reset", "--hard", commit)
                        code, output = case.retire()
                        case.assertEqual(code, 0, output)
                        case.assertEqual(output.splitlines(), [
                            f"Retirement kept {case.worktree} and its branch refs: unmerged commits on alpha-branch: {commit}.",
                        ])
                        case.assertEqual(git(case.worktree, "rev-parse", "HEAD"), commit)
                        case.assertEqual(git(case.checkout, "rev-parse", "alpha-branch"), commit)
                        case.assertIsNone(staff.by_id(case.unit_staff_id))
                        continue
                    if branch_state == "custom driver":
                        _ = git(case.checkout, "config", "merge.keepours.driver", "true")
                        write_text_atomic(case.worktree / ".gitattributes", "work.txt merge=keepours\n")
                        _ = git(case.worktree, "add", ".gitattributes")
                        _ = git(case.worktree, "commit", "-qm", "Select the custom driver")
                        _ = git(case.checkout, "merge", "--no-ff", "-qm", "Merge the attributes", "alpha-branch")
                    write_text_atomic(case.worktree / "work.txt", "unit change\n")
                    _ = git(case.worktree, "commit", "-qam", "Change the unit file")
                    commit = git(case.worktree, "rev-parse", "HEAD")
                    if branch_state in ("cherry-picked", "cherry-picked then reverted", "stale local, published revert"):
                        _ = git(case.checkout, "cherry-pick", "-x", commit)
                        if branch_state == "cherry-picked then reverted":
                            _ = git(case.checkout, "revert", "--no-edit", "HEAD")
                        if branch_state == "stale local, published revert":
                            _ = git(case.checkout, "switch", "--detach")
                            _ = git(case.checkout, "revert", "--no-edit", "HEAD")
                            _ = git(case.checkout, "push", "-q", "origin", "HEAD:refs/heads/main")
                            _ = git(case.checkout, "switch", "main")
                    elif branch_state == "content through another merge, later file change":
                        _ = git(case.checkout, "switch", "-c", "integration")
                        _ = git(case.checkout, "merge", "--no-ff", "-m", "Merge the unit change", "alpha-branch")
                        _ = git(case.checkout, "switch", "main")
                        _ = git(case.checkout, "merge", "--no-ff", "-m", "Merge integration", "integration")
                        _ = git(case.worktree, "commit", "--amend", "-qm", "Describe the unit change")
                        write_text_atomic(case.checkout / "Cargo.toml", "[workspace]\nresolver = \"2\"\n")
                        _ = git(case.checkout, "commit", "-qam", "Set the workspace resolver")
                    elif branch_state in ("conflict", "custom driver"):
                        write_text_atomic(case.checkout / "work.txt", "main change\n")
                        _ = git(case.checkout, "commit", "-qam", "Change the same file on main")
                    unit = shutdown.retirement_find_unit("alpha", "alpha")
                    settings = conf.read("production")
                    if branch_state == "missing merge ref after rev-list":
                        _ = git(case.root / "origin.git", "update-ref", "-d", "refs/heads/main")
                        _ = git(case.checkout, "switch", "--detach")
                        real_git = shutil.which("git")
                        assert real_git is not None
                        shim = case.root / "git"
                        write_text_atomic(shim, f"""#!/bin/sh
git={shlex.quote(real_git)}
"$git" "$@" || exit $?
if [ "$3" = rev-list ]; then
    "$git" "$1" "$2" update-ref -d refs/heads/main
fi
""")
                        shim.chmod(0o755)
                        with (mock.patch.dict(os.environ, {"PATH": f"{case.root}{os.pathsep}{os.environ['PATH']}"}),
                              case.assertRaisesRegex(shutdown.RetirementRace, "The production changed before retirement")):
                            _ = shutdown.retirement_refusals(unit, settings=settings)
                        continue
                    if branch_state != "stale local, published revert":
                        _ = git(case.checkout, "push", "-q", "origin", "main")
                    refusals = shutdown.retirement_refusals(unit, settings=settings)
                    case.assertEqual(refusals, [f"unmerged commits on alpha-branch: {commit}"] if expect_refusal else [])
                finally:
                    case.doCleanups()

        with self.subTest(branch_with_line_separator=True):
            case = RetireUnitTests()
            case.setUp()
            try:
                branch = "work\u2028in-progress"
                _ = git(case.worktree, "branch", "-m", branch)
                write_text_atomic(case.worktree / "work.txt", "unmerged work\n")
                _ = git(case.worktree, "commit", "-qam", "Unmerged checkpoint")
                tip = git(case.worktree, "rev-parse", "HEAD")
                status, output = case.retire()
                self.assertEqual(status, 1, output)
                self.assertIn(f"unmerged commits on {branch}: {tip}", output)
                self.assertEqual(git(case.checkout, "rev-parse", f"refs/heads/{branch}"), tip)
                self.assertTrue(case.worktree.is_dir())
            finally:
                case.doCleanups()

        for moving_branch in ("alpha-branch", "main"):
            with self.subTest(moving_branch=moving_branch):
                case = RetireUnitTests()
                case.setUp()
                try:
                    ref = f"refs/heads/{moving_branch}"
                    unit_ref = "refs/heads/alpha-branch"
                    unit_tip = git(case.checkout, "rev-parse", unit_ref)
                    tip = git(case.checkout, "rev-parse", ref)
                    if moving_branch == "main":
                        moved = git(case.checkout, "rev-parse", "refs/remotes/origin/main")
                        unmerged = unit_tip
                    else:
                        write_text_atomic(case.worktree / "work.txt", "late work\n")
                        _ = git(case.worktree, "commit", "-qam", "Late checkpoint")
                        moved = git(case.worktree, "rev-parse", "HEAD")
                        _ = git(case.worktree, "reset", "--hard", tip)
                        unmerged = moved
                    unit_queries = 0

                    def move_during_read(argv: list[str], cwd: Path | None = None, *,
                                         settings: conf.ConfigRead | UseConfiguredValue = UseConfiguredValue.CURRENT
                    ) -> subprocess.CompletedProcess[str]:
                        nonlocal unit_queries
                        if argv[3:4] == ["ls-remote"] and unit_ref in argv[4:]:
                            unit_queries += 1
                            if unit_queries == 2:
                                _ = git(case.checkout, "update-ref", ref, moved, tip)
                        return case.fake_run(argv, cwd=cwd, settings=settings)

                    with mock.patch.object(unit_retirement, "retirement_run", side_effect=move_during_read):
                        status, output = case.retire()
                    self.assertEqual(status, 0, output)
                    self.assertIn("Checkout cleanup is incomplete:", output)
                    self.assertIn(f"unmerged commits on alpha-branch: {unmerged}", output)
                    self.assertIn("Cleanup journal retained.", output)
                    self.assertEqual(git(case.checkout, "rev-parse", ref), moved)
                    self.assertIn(unit_tip, git(case.checkout, "ls-remote", "origin", unit_ref))
                    self.assertTrue(case.worktree.is_dir())
                    status, output = case.retire()
                    self.assertEqual(status, 0, output)
                    self.assertIn("Checkout cleanup is incomplete:", output)
                    self.assertIn(f"unmerged commits on alpha-branch: {unmerged}", output)
                    self.assertIn("Cleanup journal retained.", output)
                finally:
                    case.doCleanups()

        for disappearing in ("alpha-branch", "main"):
            with self.subTest(disappearing=disappearing):
                case = RetireUnitTests()
                case.setUp()
                try:
                    origin = case.root / "origin.git"
                    branch = f"refs/heads/{disappearing}"
                    tip = git(case.checkout, "rev-parse", "refs/heads/main")
                    _ = git(case.checkout, "push", "-q", "origin",
                            "main", f"{tip}:{branch}" if disappearing != "main" else "alpha-branch",
                            f"{tip}:refs/heads/retained")
                    removed = False

                    def remove_after_advertisement(argv: list[str], cwd: Path | None = None, *,
                                                   settings: conf.ConfigRead | UseConfiguredValue = UseConfiguredValue.CURRENT
                    ) -> subprocess.CompletedProcess[str]:
                        nonlocal removed
                        result = case.fake_run(argv, cwd=cwd, settings=settings)
                        if argv[3:4] == ["ls-remote"] and branch in argv[4:] and not removed:
                            _ = git(origin, "update-ref", "-d", branch, tip)
                            removed = True
                        return result

                    with mock.patch.object(unit_retirement, "retirement_run", side_effect=remove_after_advertisement):
                        status, output = case.retire()
                    self.assertEqual(status, 1, output)
                    self.assertIn(f"couldn't find remote ref {branch}", output)
                    self.assertEqual(git(origin, "rev-parse", "refs/heads/retained"), tip)
                    self.assertTrue(case.worktree.is_dir())
                finally:
                    case.doCleanups()

        with self.subTest(other_worktree_rebases_branch=True):
            case = RetireUnitTests()
            case.setUp()
            try:
                branch = "refs/heads/alpha-branch"
                tip = git(case.checkout, "rev-parse", branch)
                other = case.root / "rebasing-worktree"
                _ = git(case.checkout, "worktree", "add", "--detach", str(other), tip)
                state = Path(git(other, "rev-parse", "--absolute-git-dir")) / "rebase-merge"
                state.mkdir()
                write_text_atomic(state / "head-name", branch + "\n")
                write_text_atomic(state / "orig-head", tip + "\n")
                write_text_atomic(state / "onto", git(case.checkout, "rev-parse", "main") + "\n")
                status, output = case.retire()
                self.assertEqual(status, 1, output)
                self.assertIn(str(other), output)
                self.assertEqual(git(case.checkout, "rev-parse", branch), tip)
                self.assertTrue(state.is_dir())
            finally:
                case.doCleanups()

        with self.subTest(suffix_only_advertisement=True):
            case = RetireUnitTests()
            case.setUp()
            try:
                origin = case.root / "origin.git"
                branch = "refs/heads/alpha-branch"
                suffix = f"refs/heads/archive/{branch}"
                tip = git(origin, "rev-parse", branch)
                _ = git(origin, "update-ref", suffix, tip)
                _ = git(origin, "update-ref", "-d", branch, tip)
                status, output = case.retire()
                self.assertEqual(status, 0, output)
                self.assertIn("alpha retired", output)
                self.assertEqual(git(case.checkout, "ls-remote", "--heads", "origin", branch), f"{tip}\t{suffix}")
                self.assertEqual(git(origin, "rev-parse", suffix), tip)
                self.assertFalse(case.worktree.is_dir())
            finally:
                case.doCleanups()

        with self.subTest(fixture_ignores_inherited_git_directory=True):
            directory = git(self.worktree, "rev-parse", "--absolute-git-dir")
            with mock.patch.dict(os.environ, {"GIT_DIR": str(self.root / "origin.git")}):
                self.assertEqual(git(self.worktree, "rev-parse", "--absolute-git-dir"), directory)

    def test_the_recorders_project_started_line_is_not_uncommitted_work(self) -> None:
        plan = self.worktree / "work.txt"
        recorded = plan.read_text(encoding="utf-8") + "- **Project started:** 2026-10-18T22:00:00-04:00\n"
        _ = plan.write_text(recorded, encoding="utf-8")

        unit = shutdown.retirement_find_unit("alpha", "alpha")
        self.assertEqual(shutdown.retirement_refusals(unit, settings=conf.read("production")), [])
        # A line a person wrote beside it is still uncommitted work.
        _ = plan.write_text(recorded + "a note\n", encoding="utf-8")
        code, output = self.retire()
        self.assertEqual(code, 1)
        self.assertIn(f"refused: uncommitted work in {self.worktree}: work.txt", output)

    def test_retires_a_unit_with_a_seat_a_worker_and_a_reviewer(self) -> None:
        for machine in (remote.local_machine(), "mac", "NaTeS-MacBook-Pro.LOCAL"):
            with self.subTest(machine=machine):
                case = self if machine == remote.local_machine() else RetireUnitTests()
                if case is not self:
                    case.setUp()
                    self.addCleanup(case.doCleanups)
                    _ = case.move_to_other_machine(machine)
                code, output = case.retire()

                case.assertEqual(code, 0, output)
                case.assertEqual(case.stops(), [
                    ["stop_resume.stop", DIRECTOR],
                    ["stop_resume.stop", SEAT],
                    ["build_hold.py", "release", "--holder", DIRECTOR],
                ])
                case.assertIn("alpha retired", output)
                case.assertIsNone(staff.by_id(case.unit_staff_id))
                case.assertFalse(case.worktree.exists())
                case.assertEqual(git(case.checkout, "branch", "--list", "alpha-branch"), "")
                case.assertEqual(git(case.checkout, "ls-remote", "--heads", "origin", "alpha-branch"), "")
                case.assertEqual(git(case.checkout, "status", "--porcelain", "--untracked-files=no"), "")
