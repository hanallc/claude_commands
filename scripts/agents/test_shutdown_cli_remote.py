"""Test shutdown cli remote."""
from __future__ import annotations
from scripts.production import list_records
import io
import sys
import fcntl
import json
import math
import os
from collections.abc import Callable, Generator, Sequence
from contextlib import ExitStack, contextmanager, redirect_stdout
from dataclasses import replace
from typing import cast, final
from scripts.mac_test import mac_transport
from scripts.production import retired_units
from scripts.production.staff_test_support import fixture_member, fixture_runtime_id
from pathlib import Path
from unittest import mock
from scripts.build_queue import admission_records
from scripts.copies import remote_copy_records
from scripts.copies import copies
from scripts.copies.copies_test_support import fake_remote_removal, publish_mirror
from scripts.copies.remote_test_support import local_mirror_removal_transport
from scripts.lib import build_folders, conf, file_lock
from scripts.lib.atomic_file import write_text_atomic
from scripts.production import unit_move, staff, unit_config, change_review, the_list
from scripts.agents import shutdown, remote, stop_resume, unit_retirement
from scripts.agents.stop_results import StopResult
from scripts.worktree import worktree_links
from scripts.agents.shutdown_cli_test_support import (
    DIRECTOR, RetireUnitFixture, SEAT, git, setUpModule as setUpModule,
)


@final
class RetireUnitTests(RetireUnitFixture):
    def test_remote_retirement_retries_failed_steps_before_or_after_row_removal(self) -> None:
        delayed = ("delayed copy helper after owner reuse", "delayed copy helper after a new receipt")
        deferred = ("mirror host is unreachable during receipt cleanup",
                    "mirror owner is stored without UUID dashes",
                    "Linux mirror host reads the staff authority over SSH")
        for failure in ("stop", "remove", "branch", "origin", "ssh", "answer", "hold", "copy", "journal", "journal removal",
                        "authority write", "legacy authority write", "authority response",
                        "removed worktree with a saved token", "pane-only cleanup with a saved token",
                        *delayed, *deferred, *self.RETIRED_JOURNAL_CASES):
            with self.subTest(failure=failure):
                case = RetireUnitTests()
                case.setUp()
                try:
                    if failure in delayed:
                        case.check_delayed_copy_cleanup(new_receipt=failure == delayed[1])
                        continue
                    if failure in deferred:
                        case.check_deferred_retired_mirror(dashless=failure == deferred[1], linux_receiver=failure == deferred[2])
                        continue
                    row = case.move_to_other_machine()
                    journal = case.root / "remote-shutdown/retire-worktrees" / f"{row.id}.json"
                    if failure in self.RETIRED_JOURNAL_CASES:
                        case.check_retired_record_journal(row, journal, failure)
                        continue
                    branch = "alpha-branch"
                    pane_only = failure == "pane-only cleanup with a saved token"
                    saved_token = ""
                    if failure == "legacy authority write":
                        _ = git(case.checkout, "worktree", "remove", "--force", str(case.worktree))
                        journal.parent.mkdir(parents=True)
                        write_text_atomic(journal, json.dumps({"session": row.current_session, "worktree": str(case.worktree),
                            "checkout": str(case.checkout), "branch": branch, "pane_id": "", "pane_session": ""}))
                    if pane_only or failure == "removed worktree with a saved token":
                        _ = git(case.checkout, "worktree", "remove", "--force", str(case.worktree))
                        row = staff.set_worktree(row.id, staff.RemovedWorktree("mac", case.worktree,
                            staff.ParkedBranch(branch)), expected=row.worktree)
                        if pane_only:
                            case.worktree.mkdir()
                            _ = case.stop_session(DIRECTOR)
                            _ = case.stop_session(SEAT)
                            case.calls.clear()
                        with mock.patch.dict(os.environ, {"SHUTDOWN_STATE_DIR": str(journal.parent.parent)}):
                            saved_token = case.save_retirement_before_staff_write(row, pane_only=pane_only)
                    remove_member = staff.remove_unit_for_retirement

                    def fail_authority(unit: staff.StaffRow, parent: staff.StaffRow, workers: Sequence[staff.StaffRow], token: str) -> None:
                        case.assertEqual(remote.local_machine(), "mac")
                        if saved_token:
                            case.assertEqual(token, saved_token)
                        if failure == "authority response":
                            remove_member(unit, parent, workers, token)
                        raise staff.StaffUnreadable(f"fixture {failure} failed")

                    remove = shutdown.retirement_remove
                    def blocked_remove(unit: unit_retirement.RetiringUnit, checked: shutdown.RetirementCheck, *,
                                         close_tabs: Callable[[], str], settings: conf.ConfigRead) -> list[str]:
                        case.assertEqual(remote.local_machine(), "mac")
                        if failure == "remove":
                            return ["fixture removal failed"]
                        if failure == "origin":
                            _ = git(case.checkout, "worktree", "remove", "--force", str(case.worktree))
                            _ = git(case.checkout, "branch", "-D", "alpha-branch")
                            return ["fixture branch deletion failed"]
                        result = remove(unit, checked, close_tabs=close_tabs, settings=settings)
                        return ["fixture completion failed"] if failure == "branch" else result
                    def stop(identity: str, *, deadline: float = math.inf) -> StopResult:
                        case.assertEqual(remote.local_machine(), "mac")
                        if failure == "stop":
                            return stop_resume.StopFailed(identity, "fixture stop failed")
                        return case.stop_session(identity, deadline=deadline)
                    with (mock.patch.object(shutdown, "retirement_remove", side_effect=blocked_remove),
                          mock.patch.object(stop_resume, "stop", side_effect=stop),
                          mock.patch.object(shutdown, "run_remote", side_effect=case.remote_call) as ssh,
                          mock.patch.object(copies, "remove_trees", wraps=copies.remove_trees) as trees,
                          mock.patch.object(shutdown, "retirement_holds", wraps=shutdown.retirement_holds) as holds):
                        if failure == "copy":
                            trees.side_effect = admission_records.CopyError("TEST copy removal failed")
                        if failure in ("ssh", "answer"):
                            ssh.side_effect = None
                            ssh.return_value = (255, "") if failure == "ssh" else (0, "unreadable answer")
                        if failure == "hold":
                            holds.side_effect = None
                            holds.return_value = (DIRECTOR,)
                        if failure == "journal":
                            _ = git(case.checkout, "worktree", "remove", "--force", str(case.worktree))
                            code, output = case.retire()
                            case.assertEqual(code, 0, output)
                            case.assertIn("Retirement is incomplete:", output)
                            case.assertIn("branch is unknown", output)
                            case.assertEqual(staff.by_id(row.id), row)
                            case.assertEqual(case.stops(), [])
                            case.assertNotEqual(git(case.checkout, "ls-remote", "--heads", "origin", "alpha-branch"), "")
                            continue
                        if failure == "journal removal":
                            unlink = Path.unlink
                            def refuse_journal(path: Path, missing_ok: bool = False) -> None:
                                if path == journal:
                                    case.assertIsNone(staff.by_id(row.id))
                                    raise PermissionError("fixture journal removal failed")
                                unlink(path, missing_ok=missing_ok)
                            with mock.patch.object(Path, "unlink", refuse_journal):
                                code, output = case.retire()
                            case.assertEqual(code, 0, output)
                            case.assertEqual(output.count("Cleanup journal retained."), 1, output)
                            case.assertIn("Journal cleanup is incomplete: fixture journal removal failed", output)
                            case.assertNotIn("alpha retired", output)
                            case.assertTrue(journal.exists())
                            code, output = case.retire()
                            case.assertEqual(code, 0, output)
                            case.assertFalse(journal.exists())
                            continue
                        if saved_token or failure in ("authority write", "legacy authority write", "authority response"):
                            with mock.patch.object(staff, "remove_unit_for_retirement", side_effect=fail_authority):
                                code, output = case.retire()
                            case.assertEqual(code, 0 if failure == "authority response" else 1, output)
                            case.assertIn(f"fixture {failure} failed", output)
                            case.assertEqual(staff.by_id(row.id), None if failure == "authority response" else row)
                            case.assertEqual(case.stops(), [])
                            trees.assert_not_called()
                            case.assertTrue(journal.exists())
                            case.assertNotEqual(git(case.checkout, "branch", "--list", branch), "")
                            with (mock.patch.object(shutdown, "retirement_pane",
                                                   side_effect=AssertionError("journal lost")),
                                  mock.patch.object(staff, "remove_unit_for_retirement", wraps=remove_member) as retry):
                                code, output = case.retire()
                            case.assertEqual(code, 0, output)
                            if saved_token:
                                retry.assert_called_once()
                                case.assertEqual(retry.call_args.args[3], saved_token)
                            case.assertIsNone(staff.by_id(row.id))
                            case.assertFalse(journal.exists())
                            if pane_only:
                                case.assertTrue(case.worktree.is_dir())
                                case.assertNotEqual(git(case.checkout, "branch", "--list", branch), "")
                                case.assertNotEqual(git(case.root / "origin.git", "branch", "--list", branch), "")
                            else:
                                case.assertFalse(case.worktree.exists())
                                case.assertEqual(git(case.checkout, "branch", "--list", branch), "")
                                case.assertEqual(git(case.root / "origin.git", "branch", "--list", branch), "")
                            continue
                        code, output = case.retire()
                    if failure in ("stop", "copy", "hold", "remove", "branch", "origin"):
                        case.assertEqual(code, 0, output)
                        case.assertIn(f"Cleanup journal retained. Run agents retire {row.id} again.", output)
                    else:
                        case.assertEqual(code, 1, output)
                    if failure == "copy":
                        case.assertIn("Copy cleanup is incomplete: TEST copy removal failed", output)
                    if failure in ("ssh", "answer"):
                        case.assertFalse(unit_retirement.retirement_journal(row).exists())
                        case.assertFalse(journal.exists())
                    case.assertNotIn("alpha retired", output)
                    case.assertEqual(staff.by_id(row.id), row if failure in ("ssh", "answer") else None)
                    case.assertIsInstance(unit_config.read_parked(row.id, cleanup=False), unit_config.ConfigMissing)
                    case.assertEqual(case.worktree.exists(), failure not in ("origin", "branch"))
                    if failure == "origin":
                        case.assertIn("fixture branch deletion failed", output)
                        _ = git(case.checkout, "switch", "--detach", "main")
                        write_text_atomic(case.checkout / "work.txt", "unmerged remote work\n")
                        _ = git(case.checkout, "commit", "-qam", "Unmerged remote work")
                        commit = git(case.checkout, "rev-parse", "HEAD")
                        _ = git(case.checkout, "switch", "main")
                        _ = git(case.checkout, "push", "-q", "origin", f"{commit}:refs/heads/alpha-branch")
                        code, output = case.retire()
                        case.assertEqual(code, 0, output)
                        case.assertIn("Checkout cleanup is incomplete: unmerged commits on alpha-branch", output)
                        case.assertIsNone(staff.by_id(row.id))
                        case.assertTrue(journal.exists())
                        case.assertIn(commit, git(case.checkout, "ls-remote", "--heads", "origin", "alpha-branch"))
                        _ = git(case.checkout, "merge", "-q", "--ff-only", commit)
                    code, output = case.retire()
                    case.assertEqual(code, 0, output)
                    case.assertFalse(case.worktree.exists())
                    case.assertIsNone(staff.by_id(row.id))
                    case.assertFalse(journal.exists())
                    if failure == "origin":
                        case.assertEqual(git(case.checkout, "ls-remote", "--heads", "origin", "refs/heads/alpha-branch"), "")
                finally:
                    case.doCleanups()

    def test_retirement_keeps_the_transcript_in_its_original_folder(self) -> None:
        folder = self.outside_director()
        transcript = self.config / "projects" / worktree_links.project_folder(folder) / f"{DIRECTOR}.jsonl"
        old = self.root / "old-checkout"
        _ = transcript.write_text("\n".join(json.dumps({"cwd": str(cwd)})
                                            for cwd in (old, old, folder, folder)) + "\n")
        before = transcript.read_bytes(), transcript.stat().st_mtime_ns
        code, output = self.retire()
        self.assertEqual(code, 0, output)
        self.assertIsNone(staff.by_id(self.unit_staff_id))
        self.assertFalse(self.worktree.exists())
        self.assertEqual((transcript.read_bytes(), transcript.stat().st_mtime_ns), before)

    def test_retirement_allows_a_worktree_with_only_the_project_started_line(self) -> None:
        plan = self.worktree / "work.txt"
        _ = plan.write_text(plan.read_text() + "- **Project started:** 2026-10-18T22:00:00-04:00\n")
        code, output = self.retire()
        self.assertEqual(code, 0, output)
        self.assertFalse(self.worktree.exists())
        self.assertIsNone(staff.by_id(self.unit_staff_id))

    def test_retirement_refuses_a_held_worktree_lock(self) -> None:
        row = staff.by_id(self.unit_staff_id)
        assert row is not None
        with mock.patch.object(staff, "slot_operation", side_effect=staff.StaffRefused("alpha: another operation holds this row")):
            code, output = self.retire()
        self.assertEqual(code, 0, output)
        self.assertEqual(output.splitlines(), [
            f"Retirement is incomplete: alpha: another operation holds this row. Run agents retire {row.id} again."
        ])
        self.assertEqual(staff.by_id(row.id), row)
        self.assertTrue(self.worktree.is_dir())
        self.assertEqual(self.stops(), [])

        for held in (False, True):
            with self.subTest(held=held):
                case = RetireUnitTests()
                case.setUp()
                try:
                    lease = case.worktree.with_name(case.worktree.name + ".lease.json")
                    lock = case.worktree.with_name(case.worktree.name + ".lock")
                    _ = lease.write_text("{}\n")
                    lock.touch()
                    with lock.open("r+") as descriptor:
                        if held:
                            fcntl.flock(descriptor, fcntl.LOCK_EX)
                        code, output = case.retire()

                    self.assertEqual(code, 0, output)
                    if held:
                        self.assertIn("the worktree lock is held", output)
                    self.assertEqual(case.worktree.is_dir(), held)
                    self.assertEqual(staff.by_id(case.unit_staff_id) is not None, held)
                    self.assertEqual(lease.is_file(), held)
                    self.assertEqual(lock.is_file(), held)
                finally:
                    case.doCleanups()

    def test_retirement_removes_the_gate_copy_owned_by_the_unit_worktree(self) -> None:
        owner = copies.source_owner(self.worktree)
        with copies.standing(owner, self.worktree, copies.CommittedSource("HEAD")) as checkout:
            self.assertTrue(checkout.exists())
        code, output = self.retire()
        self.assertEqual(code, 0, output)
        self.assertTrue(checkout.exists())
        self.assertEqual(build_folders.build_folder_state(checkout), "free")

    def test_retirement_removes_only_its_remote_mirrors(self) -> None:
        mine = remote_copy_records.RemoteMirror(str(self.unit_staff_id), copies.SelectedRepository("hana"), "mac", "mirror/alpha", "alpha-session")
        other = remote_copy_records.RemoteMirror("beta-unit", copies.SelectedRepository("hana"), "mac", "mirror/beta", "beta-session")

        def probe_leases(_previous: staff.StaffId, _owner: staff.StaffId) -> None:
            with self.assertRaises(copies.BusyRemoteMirror), copies.remote_lease(mine):
                self.fail("Retirement released the unit's mirror lease before it moved List items.")
            with copies.remote_lease(other):
                pass

        with (fake_remote_removal((mine, other)) as remove,
              mock.patch.object(copies, "request_mirror_removal") as check,
              mock.patch.object(shutdown, "retirement_move_list_items", side_effect=probe_leases) as move_items):
            code, output = self.retire()
        self.assertEqual(code, 0, output)
        move_items.assert_called_once()
        check.assert_called_once_with(mine, mode=copies.MirrorRemovalMode.CHECK)
        remove.assert_called_once_with(mine)
        self.assertEqual(copies.owned_remote_mirrors("beta-unit"), [other])

    def test_retirement_refuses_a_busy_remote_mirror_without_changing_the_unit(self) -> None:
        row = staff.by_id(self.unit_staff_id)
        assert row is not None
        self.check_busy_mirror_refusal(row)

    def test_retirement_checks_the_mirror_hosts_floor_lease_before_writing(self) -> None:
        row = staff.by_id(self.unit_staff_id)
        assert row is not None
        mirror = remote_copy_records.RemoteMirror(str(row.id), copies.SelectedRepository("hana"), "mac",
                                     str(self.root / "mirrors/alpha"), "alpha-session")
        before = staff.authority_snapshot()
        with local_mirror_removal_transport(self.root):
            self.prepare_mirror_receiver()
            self.assertEqual(publish_mirror(mirror), 0)
            path = Path(mirror.path)
            with build_folders.mac_mirror_hold(path, build_folders.MacMirrorHold.SHARED):
                entries = set(path.parent.iterdir())
                code, output = self.retire()
                self.assertEqual(code, 1, output)
                self.assertIn("busy", output)
                self.assertEqual(set(path.parent.iterdir()), entries)
        self.assertEqual(staff.authority_snapshot(), before)
        self.assertEqual(self.stops(), [])
        self.assertFalse(unit_retirement.retirement_journal(row).exists())
        self.assertTrue(self.worktree.exists())
        self.assertTrue(remote_copy_records.remote_record_path(mirror).exists())

    def test_retirement_refuses_an_unrelated_process_before_writing(self) -> None:
        row = staff.by_id(self.unit_staff_id)
        assert row is not None
        child = self.orphan_child("TEST-visitor")
        before = staff.authority_snapshot()
        with (mock.patch.object(unit_move, "processes_inside", return_value=[child.pid]),
              mock.patch.object(shutdown, "retirement_move_list_items") as move_items):
            code, output = self.retire()
        self.assertEqual(code, 1, output)
        self.assertIn(f"unowned process {child.pid}", output)
        self.assertEqual(staff.authority_snapshot(), before)
        self.assertEqual(self.stops(), [])
        self.assertFalse(unit_retirement.retirement_journal(row).exists())
        self.assertTrue(self.worktree.exists())
        self.assertIsNone(child.poll())
        move_items.assert_not_called()

    def test_remote_retirement_requires_a_writable_forwarding_journal(self) -> None:
        row = self.move_to_other_machine()
        journal = unit_retirement.retirement_journal(row)
        before = staff.authority_snapshot()

        def write(path: Path, content: str) -> None:
            if path == journal:
                raise PermissionError("fixture forwarding journal is read-only")
            write_text_atomic(path, content)

        with mock.patch.object(shutdown, "write_text_atomic", side_effect=write):
            code, output = self.retire()
        self.assertEqual(code, 1, output)
        self.assertIn("fixture forwarding journal is read-only", output)
        self.assertEqual(staff.authority_snapshot(), before)
        self.assertEqual(self.stops(), [])
        self.assertFalse(journal.exists())
        self.assertFalse((self.root / "remote-shutdown/retire-worktrees" / journal.name).exists())
        self.assertTrue(self.worktree.exists())

    def test_retirement_validates_change_review_before_moving_list_items(self) -> None:
        row = staff.by_id(self.unit_staff_id)
        assert row is not None
        before = staff.authority_snapshot()
        folder = self.root / "change-review"
        folder.mkdir()
        review = folder / f"{change_review.PREFIX}alpha.md"
        malformed = f"{change_review.SECTION}\n\n| Producer | Change |\n| --- | --- |\n| {row.id} |\n"
        _ = review.write_text(malformed)
        entry = mock.Mock(keeper=row.id, item=mock.Mock(id="1", owner=row.id))
        with (mock.patch.object(change_review, "lists_directory", return_value=folder),
              mock.patch.object(list_records, "scan_list_records", return_value=(entry,)),
              mock.patch.object(the_list, "move_owner") as move):
            code, output = self.retire()
        self.assertEqual(code, 1, output)
        self.assertEqual(review.read_text(), malformed)
        self.assertEqual(staff.authority_snapshot(), before)
        self.assertEqual(self.stops(), [])
        self.assertFalse(unit_retirement.retirement_journal(row).exists())
        move.assert_not_called()

    def test_remote_retirement_refuses_a_busy_mirror_without_writing_a_forwarding_journal(self) -> None:
        row = self.move_to_other_machine()
        registry = self.root / "caller-mirrors"
        remote_registry = self.root / "worktree-mirrors"
        remote_registry.mkdir()

        def registry_for_host() -> Path:
            return remote_registry if remote.local_machine() == "mac" else registry

        with mock.patch.object(remote_copy_records, "remote_registry", side_effect=registry_for_host):
            self.check_busy_mirror_refusal(row)
        self.assertEqual(list(remote_registry.glob("*.json")), [])
        self.assertFalse((self.root / "remote-shutdown/retire-worktrees" / f"{row.id}.json").exists())

    def test_list_check_failure_keeps_unit_duties(self) -> None:
        row = staff.by_id(self.unit_staff_id)
        assert row is not None
        parent = staff.snapshot().parent_of(row)
        assert parent is not None
        _ = staff.move_duty(staff.Duty.SCRATCH_FOLDER_CLEANER, row.id)
        before = self.staff.staff_file.read_bytes()
        with mock.patch.object(shutdown, "retirement_list_ownership", side_effect=OSError("fixture check failed")):
            code, output = self.retire("--duty-to", parent.id)
        self.assertEqual(code, 1, output)
        self.assertIn("fixture check failed", output)
        self.assertEqual(self.staff.staff_file.read_bytes(), before)
        self.assertFalse(unit_retirement.retirement_journal(row).exists())

    def test_remote_retirement_refuses_a_busy_worktree_mirror_without_writing_a_forwarding_journal(self) -> None:
        row = self.move_to_other_machine()
        registry = self.root / "caller-mirrors"
        remote_registry = self.root / "worktree-mirrors"

        def registry_for_host() -> Path:
            return remote_registry if remote.local_machine() == "mac" else registry

        mirror = remote_copy_records.RemoteMirror(str(row.id), copies.SelectedRepository("hana"), "mac", "mirror/alpha", "alpha-session")
        with ExitStack() as held:
            with mock.patch.object(remote_copy_records, "remote_registry", return_value=remote_registry):
                copies.register_remote(mirror)
                _ = held.enter_context(copies.remote_lease(mirror))
            with mock.patch.object(remote_copy_records, "remote_registry", side_effect=registry_for_host):
                code, output = self.retire()
        self.assertEqual(code, 1, output)
        self.assertIn("alpha-session", output)
        self.assertIn("mirror/alpha", output)
        self.assertEqual(staff.by_id(row.id), row)
        self.assertEqual(self.stops(), [])
        self.assertFalse(unit_retirement.retirement_journal(row).exists())
        self.assertFalse((self.root / "remote-shutdown/retire-worktrees" / f"{row.id}.json").exists())

    def test_remote_retirement_rechecks_mirrors_before_moving_the_duty(self) -> None:
        row = self.move_to_other_machine()
        duty = staff.Duty.SCRATCH_FOLDER_CLEANER
        _ = staff.move_duty(duty, row.id)
        before = staff.authority_snapshot()
        parent = before.parent_of(row)
        assert parent is not None
        mirror = remote_copy_records.RemoteMirror(str(row.id), copies.SelectedRepository("hana"), "mac", "mirror/alpha", "alpha-session")
        registry = self.root / "worktree-mirrors"
        with mock.patch.object(remote_copy_records, "remote_registry", return_value=registry):
            copies.register_remote(mirror)
            registration = remote_copy_records.remote_record_path(mirror)

        def registry_for_host() -> Path:
            return registry if remote.local_machine() == "mac" else self.root / "caller-mirrors"

        journal = unit_retirement.retirement_journal(row)
        worktree_journal = self.root / "remote-shutdown/retire-worktrees" / journal.name
        with (mock.patch.object(remote_copy_records, "remote_registry", side_effect=registry_for_host),
              mock.patch.object(copies, "request_mirror_removal",
                               side_effect=[None, copies.RemoteHostUnreachable("fixture mirror host offline")]) as probe,
              mock.patch.object(shutdown, "retirement_move_list_items", wraps=shutdown.retirement_move_list_items) as move):
            code, output = self.retire("--duty-to", parent.id)
        self.assertEqual(code, 0, output)
        self.assertIn("Retirement checks are incomplete: fixture mirror host offline", output)
        self.assertEqual(probe.call_count, 2)
        self.assertEqual(staff.authority_snapshot(), before)
        self.assertEqual(self.stops(), [])
        self.assertFalse(journal.exists())
        self.assertFalse(worktree_journal.exists())
        self.assertTrue(registration.is_file())
        move.assert_not_called()

        with (mock.patch.object(remote_copy_records, "remote_registry", side_effect=registry_for_host),
              fake_remote_removal(()), mock.patch.object(copies, "request_mirror_removal")):
            code, output = self.retire("--duty-to", parent.id)
        self.assertEqual(code, 0, output)
        self.assertIn("alpha retired", output)
        self.assertEqual(staff.duty_holder(staff.snapshot(), duty), replace(parent, duties=(duty,)))
        self.assertFalse(journal.exists())
        self.assertFalse(worktree_journal.exists())

    def test_remote_retirement_refuses_a_missing_duty_recipient_before_changes(self) -> None:
        row = self.move_to_other_machine()
        duty = staff.Duty.SCRATCH_FOLDER_CLEANER
        _ = staff.move_duty(duty, row.id)
        before = staff.authority_snapshot()
        parent = before.parent_of(row)
        assert parent is not None
        journal = unit_retirement.retirement_journal(row)
        worktree_journal = self.root / "remote-shutdown/retire-worktrees" / journal.name

        code, output = self.retire()

        self.assertEqual(code, 1, output)
        self.assertIn(f"Run agents retire {row.id} --duty-to {parent.id}", output)
        self.assertIn("Retirement removed nothing", output)
        self.assertNotIn("Retirement is incomplete", output)
        self.assertEqual(staff.authority_snapshot(), before)
        self.assertEqual(self.stops(), [])
        self.assertFalse(journal.exists())
        self.assertFalse(worktree_journal.exists())

    def test_remote_retirement_refuses_an_invalid_duty_recipient_before_changes(self) -> None:
        row = self.move_to_other_machine()
        _ = staff.move_duty(staff.Duty.SCRATCH_FOLDER_CLEANER, row.id)
        before = staff.authority_snapshot()
        worker, = before.find(kind="worker", parent=row.id)
        journal = unit_retirement.retirement_journal(row)
        worktree_journal = self.root / "remote-shutdown/retire-worktrees" / journal.name

        for recipient in ("typo", worker.id, row.id):
            with self.subTest(recipient=recipient):
                code, output = self.retire("--duty-to", recipient)
                self.assertEqual(code, 1, output)
                self.assertIn(f"{recipient}: choose", output)
                self.assertIn("Retirement removed nothing", output)
                self.assertNotIn("Retirement is incomplete", output)
                self.assertEqual(staff.authority_snapshot(), before)
                self.assertEqual(self.stops(), [])
                self.assertFalse(journal.exists())
                self.assertFalse(worktree_journal.exists())

    def test_remote_retirement_checks_unknown_duties_before_writing_journals(self) -> None:
        row = self.move_to_other_machine()
        snapshot = staff.authority_snapshot()
        parent = snapshot.parent_of(row)
        assert parent is not None
        unknown = replace(row, unknown_duties=("future-duty",))
        write_text_atomic(self.staff.staff_file, replace(snapshot, rows=tuple(
            unknown if member.id == row.id else member for member in snapshot.rows)).encode())
        before = staff.authority_snapshot()
        with mock.patch.object(shutdown, "save_retirement_completion", wraps=shutdown.save_retirement_completion) as save:
            code, output = self.retire("--duty-to", parent.id, reference=unknown.id)
        save.assert_not_called()
        self.assertEqual(code, 1, output)
        self.assertIn("holds duties unknown to this copy", output)
        self.assertIn("Retirement removed nothing", output)
        self.assertEqual(staff.authority_snapshot(), before)
        self.assertEqual(self.stops(), [])
        self.assertFalse(unit_retirement.retirement_journal(row).exists())

        for targets, reason in (([parent.id], "holds duties unknown to this copy"),
                                (parent.id, "invalid retirement duty recipients"),
                                ([1], "invalid retirement duty recipients")):
            with self.subTest(targets=targets):
                arguments = {"action": "retire", "identity": row.id, "merge_branch": "main", "duty_to": targets,
                             "rows": [member.to_json() for member in before.rows]}
                with mock.patch.object(shutdown, "save_retirement_completion", wraps=shutdown.save_retirement_completion) as save:
                    code, output = self.remote_call(["_unit-local"], json.dumps(arguments))
                save.assert_not_called()
                self.assertEqual(code, 1, output)
                reply = cast(dict[str, object], json.loads(output))
                self.assertIs(reply.get("retirement_started"), False)
                self.assertIn(reason, str(reply["output"]))
                self.assertFalse((self.root / "remote-shutdown/retire-worktrees" / f"{row.id}.json").exists())

    def test_retirement_completion_keeps_duties_on_inactive_rows(self) -> None:
        row = fixture_member("producer", name="fixture-inactive-duty", worktree=staff.PresentWorktree("mac", self.worktree))
        row = replace(row, duties=(staff.Duty.SCRATCH_FOLDER_CLEANER,))
        for inactive in (replace(row, retirement=staff.RetiredProducer("fixture")),
                         replace(row, doc=staff.WrappedDoc("mac", self.doc))):
            with self.subTest(row=inactive):
                self.assertFalse(staff.hand_over_retirement_duties(staff.StaffSnapshot((inactive,)), inactive, (row.id,)))
                self.assertEqual(shutdown.retirement_completed_row(inactive), inactive)

    def test_remote_retirement_keeps_the_forwarding_journal_when_retire_loses_ssh(self) -> None:
        for delivered in (False, True):
            with self.subTest(delivered=delivered):
                case = RetireUnitTests()
                case.setUp()
                try:
                    case.check_lost_retirement_reply(delivered)
                finally:
                    case.doCleanups()

    def check_lost_retirement_reply(self, deliver_request: bool) -> None:
        row = self.move_to_other_machine()
        before = staff.authority_snapshot()
        journal = unit_retirement.retirement_journal(row)
        actions: list[object] = []

        def lose_retire(args: list[str], stdin: str = "", limit: remote.RemoteCallLimit = remote.STANDARD_TIME_LIMIT,
                        *, propagate_timeout: bool = False) -> tuple[int, str]:
            if args == ["_unit-local"]:
                payload = cast(dict[str, object], json.loads(stdin))
                action = payload["action"]
                actions.append(action)
                if action == shutdown.RetirementRun.RETIRE.value:
                    self.assertTrue(journal.is_file())
                    if deliver_request:
                        _ = self.remote_call(args, stdin, limit, propagate_timeout=propagate_timeout)
                    return 255, ""
            return self.remote_call(args, stdin, limit, propagate_timeout=propagate_timeout)

        with mock.patch.object(shutdown, "run_remote", side_effect=lose_retire), ExitStack() as attempt:
            if deliver_request:
                _ = attempt.enter_context(mock.patch.object(copies, "remove_trees", side_effect=copies.CopyError("fixture copy failure")))
            code, output = self.retire()
        self.assertEqual(actions, ["retire-check", "retire"])
        self.assertTrue(journal.is_file())
        if deliver_request:
            self.assertEqual(code, 0, output)
            self.assertIn("Remote cleanup is incomplete", output)
            self.assertNotIn("Cannot confirm retirement", output)
            self.assertIsNone(staff.by_id(row.id))
        else:
            self.assertEqual(code, 1, output)
            self.assertIn("Cannot confirm retirement on the worktree host", output)
            self.assertIn("Cleanup journal retained.", output)
            self.assertNotIn("Retirement removed nothing", output)
            self.assertEqual(staff.authority_snapshot(), before)
            self.assertEqual(self.stops(), [])

        code, output = self.retire()
        self.assertEqual(code, 0, output)
        self.assertIn("alpha retired", output)
        self.assertFalse(journal.exists())

    def test_remote_retirement_refreshes_the_forwarding_journal_after_a_session_change(self) -> None:
        row = self.move_to_other_machine()
        journal = unit_retirement.retirement_journal(row)

        def lose_retire(args: list[str], stdin: str = "", limit: remote.RemoteCallLimit = remote.STANDARD_TIME_LIMIT,
                        *, propagate_timeout: bool = False) -> tuple[int, str]:
            if args == ["_unit-local"]:
                payload = cast(dict[str, object], json.loads(stdin))
                if payload["action"] == shutdown.RetirementRun.RETIRE.value:
                    return 255, ""
            return self.remote_call(args, stdin, limit, propagate_timeout=propagate_timeout)

        with mock.patch.object(shutdown, "run_remote", side_effect=lose_retire):
            code, output = self.retire()
        self.assertEqual(code, 1, output)
        self.assertIn("Cannot confirm retirement on the worktree host", output)
        self.assertEqual(shutdown.retirement_json(journal)["completed_row"], row.to_json())

        _ = self.stop_session(row.current_session)
        session = staff.native_id(fixture_runtime_id("retirement-forwarding-retry"))
        updated = staff.update_current_session(row.current_session, session)
        with mock.patch.object(copies, "remove_trees", side_effect=copies.CopyError("fixture copy failure")):
            code, output = self.retire()
        self.assertEqual(code, 0, output)
        self.assertIn("Copy cleanup is incomplete: fixture copy failure", output)
        self.assertIsNone(staff.by_id(row.id))
        self.assertEqual(shutdown.retirement_json(journal)["completed_row"], updated.to_json())

        code, output = self.retire()
        self.assertEqual(code, 0, output)
        self.assertIn("alpha retired", output)
        self.assertFalse(journal.exists())
        self.assertFalse(self.worktree.exists())

    def test_staff_id_retries_use_the_receipts_worktree_host_journal(self) -> None:
        row = self.move_to_other_machine()
        journal = unit_retirement.retirement_journal(row)
        worktree_journal = self.root / "remote-shutdown/retire-worktrees" / journal.name

        def lose_retire(args: list[str], stdin: str = "", limit: remote.RemoteCallLimit = remote.STANDARD_TIME_LIMIT,
                        *, propagate_timeout: bool = False) -> tuple[int, str]:
            if (args == ["_unit-local"]
                    and cast(dict[str, object], json.loads(stdin))["action"] == shutdown.RetirementRun.RETIRE.value):
                return 255, ""
            return self.remote_call(args, stdin, limit, propagate_timeout=propagate_timeout)

        with mock.patch.object(shutdown, "run_remote", side_effect=lose_retire):
            code, output = self.retire()
        self.assertEqual(code, 1, output)
        self.assertEqual(shutdown.retirement_json(journal)["completed_row"], row.to_json())

        _ = self.stop_session(row.current_session)
        session = staff.native_id(fixture_runtime_id("retirement-worktree-retry"))
        updated = staff.update_current_session(row.current_session, session)
        with mock.patch.object(copies, "remove_trees", side_effect=copies.CopyError("fixture copy failure")):
            code, output = self.remote_call(["retire", row.id])
            self.assertEqual(code, 0, output)
            self.assertIn("Copy cleanup is incomplete: fixture copy failure", output)
            self.assertIsNone(staff.by_id(row.id))
            self.assertIsInstance(staff.authority_snapshot().retirement_cleanup.get(row.id), staff.RetirementCheckoutClaim)
            self.assertEqual(shutdown.retirement_json(worktree_journal)["completed_row"], updated.to_json())

            code, output = self.retire()
            self.assertEqual(code, 0, output)
            self.assertIn("Copy cleanup is incomplete: fixture copy failure", output)
            self.assertEqual(shutdown.retirement_json(journal)["completed_row"], row.to_json())
            self.assertTrue(worktree_journal.exists())

        code, output = self.retire()
        self.assertEqual(code, 0, output)
        self.assertIn("alpha retired", output)
        self.assertNotIn(row.id, staff.authority_snapshot().retirement_cleanup)
        self.assertEqual([(item.staff_id, item.name) for item in retired_units.read_records().records], [(row.id, row.name)])
        self.assertFalse(journal.exists())
        self.assertFalse(worktree_journal.exists())
        self.assertFalse(self.worktree.exists())

    def test_staff_id_retry_keeps_both_journals_until_the_host_records_retirement(self) -> None:
        row = self.move_to_other_machine()
        journal = unit_retirement.retirement_journal(row)
        host_journal = self.root / "remote-shutdown/retire-worktrees" / journal.name
        with mock.patch.object(copies, "remove_trees", side_effect=copies.CopyError("fixture copy failure")):
            code, output = self.retire()
        self.assertEqual(code, 0, output)
        self.assertIn(row.id, staff.authority_snapshot().retirement_cleanup)
        record = retired_units.record_retirement

        def fail_host_record(member: staff.StaffRow) -> None:
            if remote.local_machine() == "mac":
                raise OSError("fixture host record failure")
            record(member)

        with mock.patch.object(retired_units, "record_retirement", side_effect=fail_host_record):
            code, output = self.retire()
        self.assertEqual(code, 0, output)
        self.assertEqual(output.count("fixture host record failure"), 1, output)
        self.assertNotIn("alpha retired", output)
        self.assertNotIn(row.id, staff.authority_snapshot().retirement_cleanup)
        self.assertTrue(journal.exists())
        self.assertTrue(host_journal.exists())
        self.assertEqual(retired_units.read_records().records, ())

        code, output = self.retire()
        self.assertEqual(code, 0, output)
        self.assertEqual(output.splitlines().count("alpha retired"), 1, output)
        self.assertEqual([item.staff_id for item in retired_units.read_records().records], [row.id])
        self.assertFalse(journal.exists())
        self.assertFalse(host_journal.exists())

    def test_local_retirement_reports_failure_after_duties_move(self) -> None:
        for failure in (OSError("fixture staff removal failure"), staff.StaffNotFound(self.unit_staff_id)):
            with self.subTest(failure=failure):
                case = RetireUnitTests()
                case.setUp()
                try:
                    case.check_local_duty_retry(failure)
                finally:
                    case.doCleanups()

    def check_local_duty_retry(self, failure: Exception) -> None:
        row = staff.by_id(self.unit_staff_id)
        assert row is not None
        recipient = fixture_member("unit", name="other-unit", parent=row.parent)
        duty = staff.Duty.SCRATCH_FOLDER_CLEANER
        _ = staff.move_duty(duty, row.id)
        with mock.patch.object(staff, "remove_unit_for_retirement", side_effect=failure):
            code, output = self.retire("--duty-to", recipient.id)
        self.assertEqual(code, 1, output)
        self.assertIn("Retirement is incomplete", output)
        self.assertNotIn("Retirement removed nothing", output)
        self.assertEqual(staff.duty_holder(staff.snapshot(), duty), replace(recipient, duties=(duty,)))
        self.assertEqual(staff.by_id(row.id), row)
        code, output = self.retire()
        self.assertEqual(code, 0, output)
        self.assertIn("alpha retired", output)
        self.assertIsNone(staff.by_id(row.id))

    def test_remote_retirement_keeps_both_journals_after_a_duty_transfer(self) -> None:
        for split in (False, True):
            with self.subTest(split=split):
                case = RetireUnitTests()
                case.setUp()
                try:
                    case.check_interrupted_duty_transfer(split)
                finally:
                    case.doCleanups()

    def check_interrupted_duty_transfer(self, split: bool) -> None:
        row = self.move_to_other_machine()
        duty = staff.Duty.SCRATCH_FOLDER_CLEANER
        _ = staff.move_duty(duty, row.id)
        parent = staff.authority_snapshot().parent_of(row)
        assert parent is not None
        arguments = ["--duty-to", parent.id]
        extra = staff.Duty.SIMPLIFY_REPORTS
        other = fixture_member("unit", name="other-unit", parent=parent.id)
        if split:
            _ = staff.move_duty(extra, row.id)
            arguments.extend(("--duty-to", f"{extra}={other.id}"))
        journal = unit_retirement.retirement_journal(row)
        worktree_journal = self.root / "remote-shutdown/retire-worktrees" / journal.name

        def lose_reply(args: list[str], stdin: str = "", limit: remote.RemoteCallLimit = remote.STANDARD_TIME_LIMIT,
                          *, propagate_timeout: bool = False) -> tuple[int, str]:
            code, output = self.remote_call(args, stdin, limit, propagate_timeout=propagate_timeout)
            if (args == ["_unit-local"]
                    and cast(dict[str, object], json.loads(stdin))["action"] == shutdown.RetirementRun.RETIRE.value):
                reply = cast(dict[str, object], json.loads(output))
                self.assertIs(reply["retirement_started"], True)
                return 255, ""
            return code, output

        with mock.patch.object(staff, "remove_unit_for_retirement", side_effect=OSError("fixture staff removal failure")):
            with mock.patch.object(shutdown, "run_remote", side_effect=lose_reply):
                code, output = self.retire(*arguments)
            self.assertEqual(code, 1, output)
            self.assertIn("Cannot confirm retirement on the worktree host", output)
            self.assertIn("Cleanup journal retained.", output)
            self.assertNotIn("Retirement removed nothing", output)
            self.assertEqual(staff.by_id(row.id), row)
            self.assertEqual(staff.duty_holder(staff.authority_snapshot(), duty), replace(parent, duties=(duty,)))
            if split:
                self.assertEqual(staff.duty_holder(staff.snapshot(), extra), replace(other, duties=(extra,)))
            self.assertTrue(journal.exists())
            self.assertTrue(worktree_journal.exists())

            code, output = self.retire()
            self.assertEqual(code, 1, output)
            self.assertIn("Retirement is incomplete: fixture staff removal failure", output)
            self.assertNotIn("Retirement removed nothing", output)
            self.assertTrue(journal.exists())
            self.assertTrue(worktree_journal.exists())

        code, output = self.retire()
        self.assertEqual(code, 0, output)
        self.assertIn("alpha retired", output)
        self.assertFalse(journal.exists())
        self.assertFalse(worktree_journal.exists())

    def test_remote_retirement_keeps_the_recipient_after_a_rename(self) -> None:
        row = self.move_to_other_machine()
        recipient = fixture_member("unit", name="other-unit", parent=row.parent)
        duty = staff.Duty.SCRATCH_FOLDER_CLEANER
        _ = staff.move_duty(duty, row.id)

        def rename_after_check(args: list[str], stdin: str = "",
                               limit: remote.RemoteCallLimit = remote.STANDARD_TIME_LIMIT) -> tuple[int, str]:
            result = self.remote_call(args, stdin, limit)
            if args == ["_unit-local"]:
                payload = cast(dict[str, object], json.loads(stdin))
                if payload["action"] in ("retire-check", "retire"):
                    self.assertEqual(payload["duty_to"], [f"{duty}={recipient.id}"])
                if payload["action"] == "retire-check":
                    _ = staff.rename(recipient.id, "unit-one")
            return result

        with mock.patch.object(shutdown, "run_remote", side_effect=rename_after_check):
            code, output = self.retire("--duty-to", recipient.name)
        self.assertEqual(code, 0, output)
        holder = staff.duty_holder(staff.authority_snapshot(), duty)
        assert isinstance(holder, staff.StaffRow)
        self.assertEqual((holder.id, holder.name), (recipient.id, "unit-one"))
        self.assertIsNone(staff.by_id(row.id))

    def second_retirement(self, row: staff.StaffRow, finish_first: Callable[[], None], *arguments: str,
                          before_lock: bool = False, claim_only: bool = False) -> tuple[int, str]:
        lock = unit_retirement.retirement_journal(row).with_suffix(".lock")
        name = row.id if claim_only else row.name
        notice = f"Another retirement of {name} is in progress. This command waits for it."

        @contextmanager
        def release_first(path: Path, *, wait: bool = True) -> Generator[file_lock.LockResult]:
            if path == lock and wait != before_lock:
                self.assertEqual(cast(io.StringIO, sys.stdout).getvalue().splitlines(), [notice] if wait else [])
                with redirect_stdout(io.StringIO()), mock.patch.object(shutdown, "run_remote", self.remote_call):
                    finish_first()
                holder.close()
            with file_lock.exclusive(path, wait=wait) as result:
                yield result

        with ExitStack() as holder:
            _ = holder.enter_context(shutdown.forwarding_lock(row.id, row.name))
            with mock.patch.object(shutdown, "exclusive", release_first):
                code, output = self.retire(*arguments)
        self.assertEqual(output.splitlines().count(notice), 0 if before_lock else 1, output)
        return code, output

    def finish_remote_retirement(self, row: staff.StaffRow) -> None:
        record = staff.authority_snapshot()
        unit = shutdown.retirement_find_unit(shutdown.unit_production_name(row, record), row.id, record=record)
        self.assertEqual(shutdown.retire_forwarded_unit(unit, record, duty_to=(), mark_started=lambda: None), 0)
        self.assertIsNone(staff.authority_snapshot().by_id(row.id))

    def test_second_retirement_waits_and_reports_the_retired_unit(self) -> None:
        row = self.move_to_other_machine()
        with mock.patch.object(shutdown, "run_remote", side_effect=AssertionError("unexpected second request")):
            code, output = self.second_retirement(row, lambda: self.finish_remote_retirement(row))
        self.assertEqual(code, 0, output)
        self.assertEqual(output.splitlines()[1:], [f"{row.name} is already retired."])

    def test_second_retirement_reads_staff_when_the_first_finishes_before_the_lock(self) -> None:
        row = self.move_to_other_machine()
        with mock.patch.object(shutdown, "run_remote", side_effect=AssertionError("unexpected second request")):
            code, output = self.second_retirement(row, lambda: self.finish_remote_retirement(row), before_lock=True)
        self.assertEqual(code, 0, output)
        self.assertEqual(output.splitlines(), [f"{row.name} is already retired."])

    def test_second_retirement_waits_for_the_remote_checkout_claim(self) -> None:
        row = self.move_to_other_machine()
        with mock.patch.object(copies, "remove_trees", side_effect=copies.CopyError("fixture copy failure")):
            code, output = self.retire()
        self.assertEqual(code, 0, output)
        record = staff.authority_snapshot()
        self.assertIsNone(record.by_id(row.id))
        self.assertIsInstance(record.retirement_cleanup.get(row.id), staff.RetirementCheckoutClaim)

        def finish_cleanup() -> None:
            self.assertEqual(shutdown.retirement_completion_for_reference(row.id, record), 0)
            self.assertNotIn(row.id, staff.authority_snapshot().retirement_cleanup)

        with mock.patch.object(shutdown, "run_remote", side_effect=AssertionError("unexpected second request")):
            code, output = self.second_retirement(row, finish_cleanup, claim_only=True)
        self.assertEqual(code, 0, output)
        self.assertEqual(output.splitlines()[1:], [f"{row.id} is already retired."])

    def test_second_retirement_reports_the_changed_branch_after_retirement(self) -> None:
        row = self.move_to_other_machine()

        def leave_checkout() -> None:
            with mock.patch.object(copies, "remove_trees", side_effect=copies.CopyError("fixture copy failure")):
                self.finish_remote_retirement(row)
            _ = git(self.worktree, "switch", "-qc", "replacement")

        def retry(args: list[str], stdin: str = "",
                  limit: remote.RemoteCallLimit = remote.STANDARD_TIME_LIMIT) -> tuple[int, str]:
            try:
                return self.remote_call(args, stdin, limit)
            except shutdown.RetirementRace:
                # SSH omits the exception on stderr.
                return 1, ""

        with mock.patch.object(shutdown, "run_remote", side_effect=retry):
            code, output = self.second_retirement(row, leave_checkout)
        self.assertEqual(code, 0, output)
        self.assertEqual(output.splitlines()[1:], [
            f"{row.name} is already retired.",
            "The local branch changed after the merge check. The checkout is present. "
            + f"This attempt removed no branch refs. Run agents retire {row.id} again.",
        ])

    def test_retry_of_a_retired_unit_succeeds_when_the_cleanup_cannot_start(self) -> None:
        row = self.move_to_other_machine()

        def leave_checkout() -> None:
            with mock.patch.object(copies, "remove_trees", side_effect=copies.CopyError("fixture copy failure")):
                self.finish_remote_retirement(row)

        incomplete = "Cleanup is incomplete: fixture failure. " \
            + f"Cleanup journal retained. Run agents retire {row.id} again."
        with mock.patch.object(shutdown, "run_remote", side_effect=ValueError("fixture failure")):
            code, output = self.second_retirement(row, leave_checkout)
        self.assertEqual(code, 0, output)
        self.assertEqual(output.splitlines()[1:], [f"{row.name} is already retired.", incomplete])
        with mock.patch.object(shutdown, "forwarding_lock", side_effect=PermissionError("fixture failure")):
            code, output = self.retire()
        self.assertEqual(code, 0, output)
        self.assertEqual(output.splitlines(), [incomplete])

    def test_second_retirement_uses_the_staff_record_after_the_duty_moves(self) -> None:
        row = self.move_to_other_machine()
        duty = staff.Duty.SCRATCH_FOLDER_CLEANER
        _ = staff.move_duty(duty, row.id)
        parent = staff.authority_snapshot().parent_of(row)
        assert parent is not None

        def move_duty() -> None:
            _ = staff.move_duty(duty, parent.id)

        code, output = self.second_retirement(row, move_duty, "--duty-to", parent.id)
        self.assertEqual(code, 0, output)
        record = staff.authority_snapshot()
        self.assertIsNone(record.by_id(row.id))
        self.assertEqual(staff.duty_holder(record, duty), record.by_id(parent.id))

    def test_remote_retirement_moves_duties_for_an_older_host(self) -> None:
        for failure in ("none", "retire-check", "retire", "second move"):
            with self.subTest(failure=failure):
                case = RetireUnitTests()
                case.setUp()
                try:
                    case.check_older_host_retirement(failure)
                finally:
                    case.doCleanups()

    def check_older_host_retirement(self, failure: str) -> None:
        row = self.move_to_other_machine()
        duty = staff.Duty.SCRATCH_FOLDER_CLEANER
        extra = staff.Duty.SIMPLIFY_REPORTS
        _ = staff.move_duty(duty, row.id)
        if failure == "second move":
            _ = staff.move_duty(extra, row.id)
        before = staff.authority_snapshot()
        parent = before.parent_of(row)
        assert parent is not None
        journal = unit_retirement.retirement_journal(row)
        lock = journal.with_suffix(".lock")
        requests: list[dict[str, object]] = []
        refuse = failure

        def older_host(args: list[str], stdin: str = "",
                       limit: remote.RemoteCallLimit = remote.STANDARD_TIME_LIMIT) -> tuple[int, str]:
            if args != ["_unit-local"]:
                return self.remote_call(args, stdin, limit)
            payload = cast(dict[str, object], json.loads(stdin))
            action = payload["action"]
            if action == "retire-check":
                current = staff.authority_snapshot()
                member = current.by_id(row.id)
                owner = current.parent_of(row)
                assert member is not None and owner is not None
                rows = cast(list[object], payload["rows"])
                self.assertIn(member.to_json(), rows)
                self.assertIn(owner.to_json(), rows)
            if action == "retire":
                requests.append(payload.copy())
            if action == "retire-check" or action == refuse:
                code = int(action == refuse)
                return code, json.dumps({
                    "code": code, "identity": row.id, "session": row.current_session,
                    "machine": "mac", "worktree": str(self.worktree), "output": "refused" if code else "",
                })
            _ = payload.pop("duty_to", None)
            code, output = self.remote_call(args, json.dumps(payload), limit)
            reply = cast(dict[str, object], json.loads(output))
            _ = reply.pop("retirement_protocol", None)
            return code, json.dumps(reply)

        move = staff.move_duty

        def stop_second_move(duty: staff.Duty, to: str, *, expected_holder: staff.StaffId | None = None) -> staff.DutyMove:
            if duty == extra:
                raise staff.StaffRefused("fixture second move failed")
            return move(duty, to, expected_holder=expected_holder)

        with mock.patch.object(shutdown, "run_remote", side_effect=older_host):
            with ExitStack() as attempt:
                if failure == "second move":
                    _ = attempt.enter_context(mock.patch.object(staff, "move_duty", side_effect=stop_second_move))
                code, output = self.retire("--duty-to", parent.id, "--duty-to", f"{duty}={parent.id}")
            if failure != "none":
                self.assertEqual(code, 1, output)
                self.assertFalse(journal.exists())
                self.assertFalse((self.root / "remote-shutdown/retire-worktrees" / journal.name).exists())
                if failure == "retire-check":
                    self.assertEqual(staff.authority_snapshot(), before)
                    self.assertEqual(self.stops(), [])
                    self.assertEqual(requests, [])
                    return
                current = staff.authority_snapshot()
                self.assertEqual(staff.duty_holder(current, duty), replace(parent, duties=(duty,)))
                refuse = "none"
                if failure == "second move":
                    self.assertIn("Retirement is incomplete", output)
                    self.assertNotIn("Retirement removed nothing", output)
                    self.assertEqual(staff.duty_holder(current, extra), replace(row, duties=(extra,)))
                    code, output = self.retire("--duty-to", parent.id)
                else:
                    self.assertEqual(current.by_id(row.id), row)
                    code, output = self.retire()
        self.assertEqual(code, 0, output)
        self.assertEqual(len(requests), 2 if failure == "retire" else 1)
        for request in requests:
            self.assertEqual(request["duty_to"], [])
            self.assertIn(row.to_json(), cast(list[object], request["rows"]))
        final_record = staff.authority_snapshot()
        self.assertIsNone(final_record.by_id(row.id))
        self.assertEqual(staff.duty_holder(final_record, duty), final_record.by_id(parent.id))
        self.assertFalse(lock.exists())

    def test_legacy_mirror_check_preserves_the_old_callers_status_codes(self) -> None:
        before = staff.authority_snapshot()
        mirror = remote_copy_records.RemoteMirror(str(self.unit_staff_id), copies.SelectedRepository("hana"),
                                     "mac", "mirror/alpha", "alpha-session")
        copies.register_remote(mirror)
        registration = remote_copy_records.remote_record_path(mirror)
        cases = ((None, 0), (copies.RemoteMirrorKept("fixture mirror is busy"), 1),
                 (copies.RemoteHostUnreachable("fixture host offline"), 2))
        for error, expected in cases:
            with (self.subTest(expected=expected), redirect_stdout(io.StringIO()) as output,
                  mock.patch.object(copies, "request_mirror_removal", side_effect=[error]) as probe):
                code = shutdown.main(["_retire-check-mirrors", str(self.unit_staff_id)])
            self.assertEqual(code, expected, output.getvalue())
            probe.assert_called_once_with(mirror, mode=copies.MirrorRemovalMode.CHECK)
            self.assertEqual(staff.authority_snapshot(), before)
            self.assertEqual(self.stops(), [])
            self.assertTrue(registration.is_file())

    def test_retirement_refuses_a_mirror_hosts_usage_error(self) -> None:
        row = staff.by_id(self.unit_staff_id)
        assert row is not None
        mirror = remote_copy_records.RemoteMirror(str(row.id), copies.SelectedRepository("hana"), "mac", "mirror/alpha", "alpha-session")
        copies.register_remote(mirror)
        before = staff.authority_snapshot()
        reply = mac_transport.MacCommandExited(2, "rc=2", "error: unrecognized arguments: --check", "")
        with mock.patch.object(mac_transport, "run_mac_command", return_value=reply):
            code, output = self.retire()
        self.assertEqual(code, 1, output)
        self.assertIn("mirror check failed with a usage error", output)
        self.assertIn("Update copies.py on mac", output)
        self.assertEqual(staff.authority_snapshot(), before)
        self.assertEqual(self.stops(), [])
        self.assertFalse(unit_retirement.retirement_journal(row).exists())

    def test_mac_retirement_names_the_failed_list_operation(self) -> None:
        for write, operation in ((False, "check"), (True, "move")):
            with (self.subTest(operation=operation), mock.patch.object(sys, "platform", "darwin"),
                  mock.patch.object(shutdown, "run_remote", return_value=(255, "")),
                  self.assertRaisesRegex(shutdown.RetirementBeforeRemoval,
                                         f"Cannot {operation} the unit's List items and review rows on natedev")):
                shutdown.retirement_list_ownership(self.unit_staff_id, staff.StaffId("parent"), write=write)

    def test_pane_only_retirement_retry_keeps_a_busy_mirror(self) -> None:
        row = self.move_to_other_machine()
        _ = git(self.checkout, "worktree", "remove", "--force", str(self.worktree))
        row = staff.set_worktree(row.id, staff.RemovedWorktree("mac", self.worktree,
                                 staff.ParkedBranch("alpha-branch")), expected=row.worktree)
        self.worktree.mkdir()
        _ = self.stop_session(DIRECTOR)
        _ = self.stop_session(SEAT)
        self.calls.clear()
        with mock.patch.dict(os.environ, {"SHUTDOWN_STATE_DIR": str(self.root / "remote-shutdown")}):
            _ = self.save_retirement_before_staff_write(row, pane_only=True)
            journal = unit_retirement.retirement_journal(row)
        mirror = remote_copy_records.RemoteMirror(str(row.id), copies.SelectedRepository("hana"), "mac", "mirror/alpha", "alpha-session")
        copies.register_remote(mirror)
        with copies.remote_lease(mirror), mock.patch.object(copies, "remove_trees") as remove:
            code, output = self.retire()
        self.assertEqual(code, 0, output)
        self.assertIsNone(staff.by_id(row.id))
        self.assertFalse(journal.exists())
        self.assertFalse(unit_retirement.retirement_journal(row).exists())
        self.assertTrue(self.worktree.is_dir())
        self.assertTrue(remote_copy_records.remote_record_path(mirror).is_file())
        remove.assert_not_called()

    def test_local_retirement_without_a_mirror_does_not_need_the_mac(self) -> None:
        other = remote_copy_records.RemoteMirror("beta-unit", copies.SelectedRepository("hana"), "mac", "mirror/beta", "beta-session")
        copies.register_remote(other)
        with (mock.patch.object(shutdown, "other_machine", return_value="mac"),
              mock.patch.object(unit_retirement, "other_machine", return_value="mac"),
              mock.patch.object(shutdown, "read_peer_retirement_mirrors", return_value=(255, "")) as peer):
            code, output = self.retire()
        self.assertEqual(code, 0, output)
        self.assertIsNone(staff.by_id(self.unit_staff_id), output)
        self.assertFalse(self.worktree.exists())
        self.assertTrue(remote_copy_records.remote_record_path(other).is_file())
        peer.assert_not_called()

    def test_local_retirement_removes_a_localhost_mirror_without_the_mac(self) -> None:
        mirror = remote_copy_records.RemoteMirror(str(self.unit_staff_id), copies.SelectedRepository("hana"), "localhost",
                                     str(self.root / "mirrors/alpha"), "alpha-session")
        with (local_mirror_removal_transport(self.root),
              mock.patch.object(shutdown, "other_machine", return_value="mac"),
              mock.patch.object(unit_retirement, "other_machine", return_value="mac"),
              mock.patch.object(shutdown, "read_peer_retirement_mirrors", return_value=(255, "")) as peer):
            self.prepare_mirror_receiver()
            self.assertEqual(publish_mirror(mirror), 0)
            code, _, diagnostic = self.retire_with_mirror_diagnostic()
        self.assertEqual(code, 0, diagnostic)
        self.assertIsNone(staff.by_id(self.unit_staff_id), diagnostic)
        self.assertFalse(Path(mirror.path).exists(), diagnostic)
        self.assertFalse(remote_copy_records.remote_record_path(mirror).exists(), diagnostic)
        peer.assert_not_called()

    def test_local_mac_retirement_refuses_a_busy_mirror_in_the_natedev_registry(self) -> None:
        row = staff.by_id(self.unit_staff_id)
        assert row is not None
        row = staff.set_worktree(row.id, staff.PresentWorktree("mac", self.worktree), expected=row.worktree)
        before = staff.authority_snapshot()
        sessions_before = self.claude.copy()
        mirror = remote_copy_records.RemoteMirror(str(row.id), copies.SelectedRepository("hana"), "mac", "mirror/alpha", "alpha-session")
        with (ExitStack() as held, mock.patch.object(shutdown, "local_machine", return_value="mac"),
                                   mock.patch.object(unit_retirement, "local_machine", return_value="mac"),
              mock.patch.object(shutdown, "other_machine", return_value="natedev"),
              mock.patch.object(unit_retirement, "other_machine", return_value="natedev"),
              mock.patch.object(shutdown, "retirement_move_list_items") as move_items):
            with mock.patch.object(remote_copy_records, "remote_registry", return_value=self.root / "peer-mirrors"):
                copies.register_remote(mirror)
                _ = held.enter_context(copies.remote_lease(mirror))
                registration = remote_copy_records.remote_record_path(mirror)
            code, output = self.retire()
        self.assertEqual(code, 1, output)
        self.assertIn("alpha-session", output)
        self.assertIn("mirror/alpha", output)
        self.assertEqual(staff.authority_snapshot(), before)
        self.assertEqual(self.claude, sessions_before)
        self.assertEqual(self.stops(), [])
        self.assertFalse(unit_retirement.retirement_journal(row).exists())
        self.assertTrue(self.worktree.exists())
        self.assertTrue(registration.is_file())
        move_items.assert_not_called()

    def test_retirement_can_retry_copy_cleanup_after_a_remote_removal_fails(self) -> None:
        row = staff.by_id(self.unit_staff_id)
        assert row is not None
        mirror = remote_copy_records.RemoteMirror(str(row.id), copies.SelectedRepository("hana"), "mac", "mirror/alpha", "alpha-session")
        with (fake_remote_removal((mirror,)) as remove,
              mock.patch.object(copies, "request_mirror_removal")):
            with mock.patch.object(copies, "remove_remote_mirror", side_effect=copies.CopyError("fixture mirror removal failed")):
                code, output = self.retire()
            self.assertEqual(code, 0, output)
            self.assertIn("Copy cleanup is incomplete: fixture mirror removal failed", output)
            self.assertIsNone(staff.by_id(row.id))
            self.assertTrue(unit_retirement.retirement_journal(row).exists())
            self.assertTrue(self.worktree.is_dir())
            self.assertTrue(remote_copy_records.remote_record_path(mirror).exists())
            code, output = self.retire()
        self.assertEqual(code, 0, output)
        remove.assert_called_once_with(mirror)
        self.assertFalse(unit_retirement.retirement_journal(row).exists())
        self.assertFalse(self.worktree.exists())

    def use_short_staff_id(self) -> None:
        snapshot = staff.authority_snapshot()
        short_id = staff.StaffId("s12345678901")
        rows = tuple(replace(member, id=short_id) if member.id == self.unit_staff_id else
                     replace(member, parent=staff.ReportsTo(short_id)) if member.reports_to(self.unit_staff_id) else member
                     for member in snapshot.rows)
        write_text_atomic(self.staff.staff_file, replace(snapshot, rows=rows).encode())
        self.unit_staff_id = short_id

    def test_staff_id_retry_uses_the_forwarding_journal_when_the_host_cannot_finish(self) -> None:
        for problem in ("short ID", "damaged row", "missing journal", "staff read"):
            with self.subTest(problem=problem):
                case = RetireUnitTests()
                case.setUp()
                try:
                    case.check_forwarding_retry(problem)
                finally:
                    case.doCleanups()

    def check_forwarding_retry(self, problem: str) -> None:
        if problem == "short ID":
            self.use_short_staff_id()
        row = self.move_to_other_machine()
        forwarding = unit_retirement.retirement_journal(row)
        journal = self.root / "remote-shutdown/retire-worktrees" / forwarding.name
        with mock.patch.object(copies, "remove_trees", side_effect=copies.CopyError("fixture copy failure")):
            code, output = self.retire()
        self.assertEqual(code, 0, output)
        saved = forwarding.read_bytes()
        if problem == "damaged row":
            facts = shutdown.retirement_json(journal)
            facts["completed_row"] = {}
            write_text_atomic(journal, json.dumps(facts))
        elif problem == "missing journal":
            journal.unlink()

        def retry(args: list[str], stdin: str = "",
                  limit: remote.RemoteCallLimit = remote.STANDARD_TIME_LIMIT) -> tuple[int, str]:
            if args == ["_retired-retry-journal", row.id]:
                if problem == "short ID":
                    return 1, "invalid staff ID"
                if problem == "missing journal":
                    return 0, ""
                if problem == "staff read":
                    _ = self.enterContext(mock.patch.object(staff, "authority_snapshot", side_effect=staff.StaffUnreadable("fixture read failed")))
                    return 0, "fixture host report\n"
            return self.remote_call(args, stdin, limit)

        with mock.patch.object(shutdown, "run_remote", side_effect=retry):
            code, output = self.retire()
        self.assertEqual(code, 0, output)
        if problem == "short ID":
            self.assertEqual(output.splitlines().count("alpha retired"), 1, output)
            self.assertNotIn("invalid staff ID", output)
            self.assertFalse(self.worktree.exists())
            self.assertFalse(forwarding.exists())
        else:
            self.assertEqual(output.count("is incomplete"), 1, output)
            self.assertNotIn("cannot retry retirement journal", output)
            if problem == "staff read":
                self.assertEqual(output.count("fixture read failed"), 1, output)
                self.assertEqual(output.splitlines().count("fixture host report"), 1, output)
            self.assertEqual(forwarding.read_bytes(), saved)
            self.assertTrue(self.worktree.is_dir())

    def test_remote_retirement_can_retry_by_staff_id_without_a_forwarding_journal(self) -> None:
        self.use_short_staff_id()
        row = self.move_to_other_machine()
        with mock.patch.object(copies, "remove_trees", side_effect=copies.CopyError("fixture copy failure")):
            code, output = self.retire()
        self.assertEqual(code, 0, output)
        self.assertIn("Cleanup journal retained", output)
        self.assertIsNone(staff.by_id(row.id))
        unit_retirement.retirement_journal(row).unlink()
        code, output = self.retire()
        self.assertEqual(code, 0, output)
        self.assertIn("alpha retired", output)
        self.assertFalse(self.worktree.exists())

    def test_retirement_removes_an_idle_remote_mirror_through_the_remote_command(self) -> None:
        mirror = remote_copy_records.RemoteMirror(str(self.unit_staff_id), copies.SelectedRepository("hana"), "mac",
                                     str(self.root / "mirrors/alpha"), "alpha-session")
        with local_mirror_removal_transport(self.root):
            self.prepare_mirror_receiver()
            self.assertEqual(publish_mirror(mirror), 0)
            code, _, diagnostic = self.retire_with_mirror_diagnostic()
        self.assertEqual(code, 0, diagnostic)
        self.assertFalse(Path(mirror.path).exists(), diagnostic)
        self.assertFalse(remote_copy_records.remote_record_path(mirror).exists(), diagnostic)
