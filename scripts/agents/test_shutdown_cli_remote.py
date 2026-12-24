"""Test shutdown cli remote."""
from __future__ import annotations
from scripts.production import list_records
import fcntl
import json
import math
import os
from collections.abc import Callable, Sequence
from contextlib import ExitStack
from pathlib import Path
from unittest import mock
from scripts.build_queue import admission_records
from scripts.copies import remote_copy_records
from scripts.copies import copies
from scripts.copies.copies_test_support import fake_remote_removal, publish_mirror
from scripts.copies.remote_test_support import local_mirror_removal_transport
from scripts.lib import build_folders, conf
from scripts.lib.atomic_file import write_text_atomic
from scripts.production import unit_move, staff, unit_config, change_review, the_list
from scripts.agents import shutdown, remote, stop_resume, unit_retirement
from scripts.agents.stop_results import StopResult
from scripts.worktree import worktree_links
from scripts.agents.shutdown_cli_test_support import (
    DIRECTOR, RetireUnitFixture, SEAT, git, setUpModule as setUpModule,
)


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
                                         close_tabs: Callable[[], str], own_shell: Callable[[int], bool],
                                         settings: conf.ConfigRead) -> list[str]:
                        case.assertEqual(remote.local_machine(), "mac")
                        if failure == "remove":
                            return ["fixture removal failed"]
                        if failure == "origin":
                            _ = git(case.checkout, "worktree", "remove", "--force", str(case.worktree))
                            _ = git(case.checkout, "branch", "-D", "alpha-branch")
                            return ["fixture branch deletion failed"]
                        result = remove(unit, checked, close_tabs=close_tabs, own_shell=own_shell, settings=settings)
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

    def test_remote_retirement_can_retry_by_staff_id_without_a_forwarding_journal(self) -> None:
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
