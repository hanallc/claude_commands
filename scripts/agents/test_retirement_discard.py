"""Test agents retire --discard: a hidden copy of the files, then the removal of exactly the approved files."""
from __future__ import annotations

import os
import re
import shutil
import subprocess
from collections.abc import Callable, Sequence
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from typing import final, override
from unittest import mock

from scripts.agents import retirement_discard, shutdown, stop_resume, unit_retirement
from scripts.agents.shutdown_cli_test_support import (
    DIRECTOR, RetireUnitFixture, SEAT, git, setUpModule as setUpModule,
)
from scripts.lib import conf, git_rescue
from scripts.lib.conf import UseConfiguredValue
from scripts.production import staff, unit_move
from scripts.production.production_doc import read_production
from scripts.production.staff_test_support import fixture_member, fixture_runtime_id
from scripts.worktree import worktrees

PRODUCER = fixture_runtime_id("discard-producer")


@final
class RetireDiscardTests(RetireUnitFixture):
    producer_id: str = ""
    draft: Path = Path()

    @override
    def setUp(self) -> None:
        super().setUp()
        self.producer_id = fixture_member("producer", name="boss", runtime_id=PRODUCER).id
        self.enterContext(mock.patch.dict(os.environ, {"CLAUDE_CODE_SESSION_ID": PRODUCER, "CODEX_THREAD_ID": ""}))
        _ = git(self.checkout, "push", "-q", "origin", "main")
        self.draft = self.worktree / "work.txt"
        _ = self.draft.write_text("changed\n", encoding="utf-8")
        _ = (self.worktree / "new.txt").write_text("new\n", encoding="utf-8")

    def state(self) -> str:
        return git_rescue.folder_state(self.worktree)

    def ref(self, state: str) -> str:
        return f"refs/rescue/retired/alpha/{state}"

    def saved(self, state: str, name: str) -> str:
        return git(self.checkout, "show", f"{self.ref(state)}:{name}")

    def assert_team_stays(self) -> None:
        self.assertIsNotNone(staff.by_id(self.unit_staff_id))
        self.assertTrue(self.worktree.is_dir())
        self.assertEqual(self.stops(), [])

    def assert_team_ended(self) -> None:
        self.assertIsNone(staff.by_id(self.unit_staff_id))
        self.assertFalse(self.worktree.exists())
        self.assertFalse(retirement_discard.second_name(self.worktree).exists())
        self.assertFalse(retirement_discard.last_name(self.worktree).exists())
        self.assertEqual(git(self.checkout, "branch", "--list", "alpha-branch"), "")
        self.assertNotIn(self.unit_staff_id, staff.authority_snapshot().retirement_cleanup)

    def before_command(self, words: tuple[str, ...], action: Callable[[], None]) -> None:
        """Run one action directly before the first Git command that has these words."""
        original = self.fake_run
        waiting = [action]

        def run(argv: list[str], cwd: Path | None = None, *,
                settings: conf.ConfigRead | UseConfiguredValue = UseConfiguredValue.CURRENT) -> subprocess.CompletedProcess[str]:
            if waiting and argv[0] == "git" and tuple(argv[3:3 + len(words)]) == words:
                waiting.pop()()
            return original(argv, cwd, settings=settings)

        _ = self.enterContext(mock.patch.object(unit_retirement, "retirement_run", run))

    def before_stop(self, action: Callable[[], None]) -> None:
        """Run one action directly before the first stop of a session."""
        original = self.stop_session
        waiting = [action]

        def stop(identity: str, *, deadline: float = 0) -> object:
            if waiting:
                waiting.pop()()
            return original(identity, deadline=deadline)

        _ = self.enterContext(mock.patch.object(stop_resume, "stop", stop))

    def test_the_refusal_names_the_state_and_the_command_that_ends_the_team(self) -> None:
        state = self.state()
        code, output = self.retire()
        self.assertEqual(code, 1, output)
        self.assertEqual(output.splitlines(), [
            f"refused: uncommitted work in {self.worktree}: work.txt, new.txt",
            f"State of these files: {state}",
            "A producer can end the team and keep a hidden copy of the files:",
            f"agents retire {self.unit_staff_id} --discard {state}",
        ])
        self.assert_team_stays()
        self.assertEqual(git(self.checkout, "for-each-ref", "refs/rescue"), "")

    def test_the_command_uses_the_name_of_the_team_when_only_one_member_has_it(self) -> None:
        row = staff.by_id(self.unit_staff_id)
        assert row is not None
        # The showrunner of the fixture has the same name as the unit.
        self.assertEqual(shutdown.retirement_reference(row, staff.snapshot()), row.id)
        self.assertEqual(shutdown.retirement_reference(row, staff.StaffSnapshot((row,))), "alpha")

    def test_the_yes_of_a_producer_saves_the_files_and_ends_the_team(self) -> None:
        _ = (self.worktree / ".unit.toml").write_text("ignored = true\n", encoding="utf-8")
        state = self.state()
        code, output = self.retire("--discard", state)
        self.assertEqual(code, 0, output)
        lines = output.splitlines()
        self.assertRegex(lines[0], f"^Saved the files of alpha on [a-z]+: {re.escape(self.ref(state))}$")
        self.assertEqual(lines[1], f"One file back: git -C {self.checkout} show {self.ref(state)}:<file> > <new file>"
                         .replace(f"{Path.home()}/", "~/"))
        self.assertEqual(lines[-1], "alpha retired")
        self.assertNotIn("git push", output)
        self.assert_team_ended()
        self.assertEqual(self.saved(state, "work.txt"), "changed")
        self.assertEqual(self.saved(state, "new.txt"), "new")
        self.assertEqual(self.saved(state, ".unit.toml"), "ignored = true")
        self.assertEqual(git(self.checkout, "for-each-ref", "--format=%(refname)", "refs/rescue"), self.ref(state))
        log = worktrees.discard_log().read_text(encoding="utf-8")
        self.assertIn(f"retired=alpha state={state} producer=boss ({self.producer_id}) copy={self.ref(state)}", log)

    def test_one_command_moves_a_duty_and_saves_the_files(self) -> None:
        duty = staff.Duty.SCRATCH_FOLDER_CLEANER
        _ = staff.move_duty(duty, self.unit_staff_id)
        unit = staff.duty_holder(staff.snapshot(), duty)
        assert isinstance(unit, staff.StaffRow)
        parent = staff.snapshot().parent_of(unit)
        assert parent is not None
        state = self.state()
        with self.subTest("a refused recipient keeps the duty and the files"):
            code, output = self.retire("--duty-to", f"{duty}={unit.id}", "--discard", state)
            self.assertEqual(code, 1, output)
            self.assert_team_stays()
            self.assertEqual(staff.duty_holder(staff.snapshot(), duty), unit)
            self.assertEqual(git(self.checkout, "for-each-ref", "refs/rescue"), "")
        holder = replace(parent, duties=(duty,))
        with mock.patch.object(shutdown, "retirement_production_of", return_value=read_production(holder)):
            code, output = self.retire("--duty-to", f"{duty}={parent.id}", "--discard", state)
        self.assertEqual(code, 0, output)
        self.assert_team_ended()
        self.assertEqual(staff.duty_holder(staff.snapshot(), duty), holder)
        self.assertEqual(self.saved(state, "work.txt"), "changed")

    def test_a_folder_with_only_new_files_is_saved_and_removed(self) -> None:
        _ = git(self.worktree, "checkout", "--", "work.txt")
        state = self.state()
        code, output = self.retire("--discard", state)
        self.assertEqual(code, 0, output)
        self.assert_team_ended()
        self.assertEqual(self.saved(state, "new.txt"), "new")

    def test_a_change_before_the_save_refuses_and_names_the_new_state(self) -> None:
        old = self.state()
        _ = self.draft.write_text("later\n", encoding="utf-8")
        new = self.state()
        code, output = self.retire("--discard", old)
        self.assertEqual(code, 1, output)
        self.assertEqual(output.splitlines(), [
            f"refused: the files in {self.worktree} changed after the yes for {old}. Nothing was removed.",
            "Changed files now: work.txt, new.txt",
            f"State of these files: {new}",
            "A producer can approve the new state:",
            f"agents retire {self.unit_staff_id} --discard {new}",
        ])
        self.assert_team_stays()
        self.assertEqual(git(self.checkout, "for-each-ref", "refs/rescue"), "")

    def check_late_change(self, state: str) -> None:
        """The folder stays after a late change, and the yes for the new state ends the team."""
        code, output = self.retire("--discard", state)
        self.assertEqual(code, 0, output)
        self.assertIn(f"refused: the files in {self.worktree} changed after the yes for {state}. Nothing was removed.", output)
        self.assertNotIn("alpha retired", output)
        self.assertEqual(self.draft.read_text(encoding="utf-8"), "late\n")
        self.assertFalse(retirement_discard.second_name(self.worktree).exists())
        new = self.state()
        self.assertIn(f"agents retire {self.unit_staff_id} --discard {new}", output)
        with self.subTest("the old yes is not good for the new files"):
            code, output = self.retire()
            self.assertIn("changed after the yes", output)
            self.assertTrue(self.draft.exists())
        code, output = self.retire("--discard", new)
        self.assertEqual(code, 0, output)
        self.assertIn("alpha retired", output)
        self.assert_team_ended()
        self.assertEqual(self.saved(state, "work.txt"), "changed")
        self.assertEqual(self.saved(new, "work.txt"), "late")

    def write_late(self) -> None:
        _ = self.draft.write_text("late\n", encoding="utf-8")

    def test_a_change_after_the_sessions_stop_keeps_the_folder(self) -> None:
        self.before_stop(self.write_late)
        self.check_late_change(self.state())

    def write_late_ignored(self) -> None:
        _ = (self.worktree / ".unit.toml").write_text("late = true\n", encoding="utf-8")

    def test_ignored_files_written_after_the_first_copy_are_saved(self) -> None:
        self.before_stop(self.write_late_ignored)
        state = self.state()
        code, output = self.retire("--discard", state)
        self.assertEqual(code, 0, output)
        self.assert_team_ended()
        self.assertIn(f"{self.ref(state)}-2", output)
        self.assertEqual(self.saved(f"{state}-2", ".unit.toml"), "late = true")

    def test_a_failed_second_copy_returns_the_folder_and_the_next_run_completes(self) -> None:
        _ = (self.worktree / ".unit.toml").write_text("early = true\n", encoding="utf-8")
        moved = retirement_discard.second_name(self.worktree)
        real_rescue = git_rescue.rescue
        before: dict[Path, bytes] = {}

        def files(folder: Path) -> dict[Path, bytes]:
            return {path.relative_to(folder): path.read_bytes() for path in folder.rglob("*")
                    if path.is_file() and path != folder / ".git"}

        def rescue(folder: Path, name: str, *, generated: Sequence[Path] = (), retain_head: bool = False,
                   earlier: str = "") -> git_rescue.RescueResult:
            if folder == moved:
                before.update(files(folder))
                raise git_rescue.RescueError(("git",), "disk is full")
            return real_rescue(folder, name, generated=generated, retain_head=retain_head, earlier=earlier)

        self.before_stop(self.write_late_ignored)
        state = self.state()
        with mock.patch.object(git_rescue, "rescue", rescue):
            code, output = self.retire("--discard", state)
        self.assertEqual(code, 0, output)
        self.assertIn("cannot save the files of alpha: git: disk is full", output)
        self.assertNotIn("alpha retired", output)
        self.assertTrue(self.worktree.is_dir())
        self.assertFalse(moved.exists())
        self.assertFalse(retirement_discard.last_name(self.worktree).exists())
        self.assertEqual(before[Path(".unit.toml")], b"late = true\n")
        self.assertEqual(files(self.worktree), before)
        for name, text in (("work.txt", "changed"), ("new.txt", "new"), (".unit.toml", "early = true")):
            self.assertEqual(self.saved(state, name), text)
        code, output = self.retire()
        self.assertEqual(code, 0, output)
        self.assertIn("alpha retired", output)
        self.assert_team_ended()
        self.assertEqual(self.saved(f"{state}-2", ".unit.toml"), "late = true")

    def test_a_stop_during_the_deletion_is_completed_by_the_next_run(self) -> None:
        delete = shutil.rmtree
        waiting = [True]

        def stop_in_the_middle(path: Path, *, ignore_errors: bool = False) -> None:
            if waiting:
                waiting.clear()
                (path / ".git").unlink()
                (path / "work.txt").unlink()
                raise KeyboardInterrupt
            delete(path, ignore_errors=ignore_errors)

        state = self.state()
        with (mock.patch.object(retirement_discard, "shutil", SimpleNamespace(rmtree=stop_in_the_middle)),
              self.assertRaises(KeyboardInterrupt)):
            _ = self.retire("--discard", state)
        self.assertTrue(retirement_discard.last_name(self.worktree).exists())
        code, output = self.retire()
        self.assertEqual(code, 0, output)
        self.assertIn("alpha retired", output)
        self.assert_team_ended()
        self.assertEqual(self.saved(state, "work.txt"), "changed")

    def test_a_change_directly_before_the_move_returns_the_folder(self) -> None:
        self.before_command(("worktree", "move"), self.write_late)
        self.check_late_change(self.state())

    def test_a_program_in_the_moved_folder_returns_the_folder(self) -> None:
        moved = retirement_discard.second_name(self.worktree)

        def inside(folder: Path) -> list[int]:
            return [4242] if folder == moved else []

        state = self.state()
        with mock.patch.object(unit_move, "processes_inside", inside):
            code, output = self.retire("--discard", state)
        self.assertEqual(code, 0, output)
        self.assertIn(f"live processes remain in {self.worktree}", output)
        self.assertEqual(self.draft.read_text(encoding="utf-8"), "changed\n")
        self.assertFalse(moved.exists())
        code, output = self.retire()
        self.assertIn("alpha retired", output)
        self.assert_team_ended()

    def test_a_second_run_after_a_crash_needs_no_second_yes(self) -> None:
        for words in (("worktree", "move"), ("worktree", "remove"), ("update-ref", "-d")):
            with self.subTest(words=words):
                case = self if words == ("worktree", "move") else RetireDiscardTests()
                if case is not self:
                    case.setUp()
                    self.addCleanup(case.doCleanups)

                def crash() -> None:
                    raise KeyboardInterrupt

                def stay(_unit: unit_retirement.RetiringUnit, *, settings: conf.ConfigRead) -> None:
                    del settings

                state = case.state()
                case.before_command(words, crash)
                with (mock.patch.object(retirement_discard, "return_folder", stay),
                      case.assertRaises(KeyboardInterrupt)):
                    _ = case.retire("--discard", state)
                case.assertEqual(case.saved(state, "work.txt"), "changed")
                code, output = case.retire()
                case.assertEqual(code, 0, output)
                case.assertIn("alpha retired", output)
                case.assert_team_ended()

    def test_the_idle_shell_of_the_pane_does_not_stop_the_removal(self) -> None:
        def inside(folder: Path) -> list[int]:
            return [4243] if folder.exists() else []

        def idle(_pane: object, pid: int) -> bool:
            return pid == 4243

        with (mock.patch.object(unit_move, "processes_inside", inside),
              mock.patch.object(shutdown, "retirement_idle_shell", idle)):
            code, output = self.retire("--discard", self.state())
        self.assertEqual(code, 0, output)
        self.assert_team_ended()

    def test_a_second_run_copies_ignored_files_that_changed(self) -> None:
        state = self.state()
        with mock.patch.object(staff, "remove_unit_for_retirement", side_effect=OSError("no staff write")):
            code, output = self.retire("--discard", state)
        self.assertEqual(code, 1, output)
        self.assert_team_stays()
        _ = (self.worktree / ".unit.toml").write_text("later = true\n", encoding="utf-8")
        code, output = self.retire()
        self.assertEqual(code, 0, output)
        self.assert_team_ended()
        self.assertEqual(self.saved(f"{state}-2", ".unit.toml"), "later = true")

    def test_the_approval_replaces_a_saved_reason_to_keep_the_folder(self) -> None:
        _ = git(self.worktree, "checkout", "--", "work.txt")
        with mock.patch.object(staff, "remove_unit_for_retirement", side_effect=OSError("no staff write")):
            _ = self.retire()
        self.assert_team_stays()
        code, output = self.retire("--discard", self.state())
        self.assertEqual(code, 0, output)
        self.assert_team_ended()

    def test_files_that_retire_cannot_delete_do_not_keep_the_retire_open(self) -> None:
        with (self.checkout / ".git/info/exclude").open("a", encoding="utf-8") as exclude:
            _ = exclude.write("/cache/\n")
        cache = self.worktree / "cache"
        cache.mkdir()
        _ = (cache / "file").write_text("ignored\n", encoding="utf-8")
        state = self.state()
        cache.chmod(0o500)
        last = retirement_discard.last_name(self.worktree)
        self.addCleanup(lambda: (last / "cache").chmod(0o700))
        code, output = self.retire("--discard", state)
        self.assertEqual(code, 0, output)
        self.assertIn(f"Kept {last}: retire could not delete all of its files.", output)
        self.assertIn("alpha retired", output)
        self.assertEqual(git(self.checkout, "branch", "--list", "alpha-branch"), "")
        self.assertEqual(self.saved(state, "cache/file"), "ignored")

    def test_only_a_producer_can_use_the_option(self) -> None:
        state = self.state()
        for caller in (DIRECTOR, SEAT, ""):
            with (self.subTest(caller=caller), mock.patch.dict(os.environ, {"CLAUDE_CODE_SESSION_ID": caller})):
                code, output = self.retire("--discard", state)
                self.assertNotEqual(code, 0)
                self.assertIn("only a producer can use --discard", output)
                self.assert_team_stays()
        code, output = self.retire("--discard", "yes")
        self.assertNotEqual(code, 0)
        self.assertIn("is not a state", output)
        self.assert_team_stays()

    def commit_work(self) -> str:
        _ = git(self.worktree, "add", "-A")
        _ = git(self.worktree, "commit", "-q", "-m", "checkpoint(alpha): not merged")
        return git(self.worktree, "rev-parse", "HEAD")

    def test_a_head_commit_off_main_is_saved_with_its_history(self) -> None:
        commit = self.commit_work()
        state = self.state()
        code, output = self.retire()
        self.assertEqual(code, 1, output)
        self.assertEqual(output.splitlines()[0], f"refused: unmerged commits on alpha-branch: {commit}")
        self.assertEqual(output.splitlines()[-1], f"agents retire {self.unit_staff_id} --discard {state}")
        code, output = self.retire("--discard", state)
        self.assertEqual(code, 0, output)
        self.assertNotIn("git push", output)
        self.assert_team_ended()
        self.assertEqual(git(self.checkout, "merge-base", commit, self.ref(state)), commit)
        self.assertEqual(self.saved(state, "work.txt"), "changed")

    def test_a_commit_of_the_origin_branch_that_the_folder_does_not_have_still_refuses(self) -> None:
        base = git(self.worktree, "rev-parse", "HEAD")
        _ = git(self.worktree, "add", "work.txt")
        other = git(self.worktree, "commit-tree", "-p", base, "-m", "Other work", git(self.worktree, "write-tree"))
        _ = git(self.worktree, "reset", "-q")
        _ = git(self.worktree, "push", "-q", "origin", f"{other}:refs/heads/alpha-branch")
        code, output = self.retire("--discard", self.state())
        self.assertEqual(code, 1, output)
        self.assertIn(f"refused: unmerged commits on alpha-branch: {other}", output)
        self.assertNotIn("--discard", output)
        self.assert_team_stays()

    def test_a_folder_with_another_repository_is_refused(self) -> None:
        _ = git(self.root, "init", "-q", str(self.worktree / "inner"))
        code, output = self.retire()
        self.assertEqual(code, 1, output)
        self.assertNotIn("--discard", output)
        code, output = self.retire("--discard", "0" * 12 + "-" + "0" * 12)
        self.assertEqual(code, 1, output)
        self.assertIn("another Git repository is inside: inner", output)
        self.assert_team_stays()

    def test_a_failed_save_leaves_the_team_unchanged(self) -> None:
        with mock.patch.object(git_rescue, "rescue", side_effect=git_rescue.RescueError(("git",), "disk is full")):
            code, output = self.retire("--discard", self.state())
        self.assertEqual(code, 1, output)
        self.assertIn("disk is full", output)
        self.assert_team_stays()

    def test_a_team_on_the_other_machine_uses_the_same_command(self) -> None:
        _ = self.move_to_other_machine()
        state = self.state()
        code, output = self.retire()
        self.assertEqual(code, 1, output)
        self.assertIn(f"agents retire {self.unit_staff_id} --discard {state}", output)
        code, output = self.retire("--discard", "0" * 12 + "-" + "0" * 12)
        self.assertEqual(code, 1, output)
        self.assertIn("changed after the yes", output)
        self.assert_team_stays()
        code, output = self.retire("--discard", state)
        self.assertEqual(code, 0, output)
        self.assertIn(f"Saved the files of alpha on mac: {self.ref(state)}", output)
        self.assertIn(f"One file back: ssh mac 'git -C {self.checkout} show {self.ref(state)}:<file>' > <new file>"
                      .replace(f"{Path.home()}/", "~/"), output)
        self.assertIn("alpha retired", output)
        self.assert_team_ended()

    def test_a_late_change_on_the_other_machine_takes_a_new_yes(self) -> None:
        _ = self.move_to_other_machine()
        self.before_command(("worktree", "move"), self.write_late)
        self.check_late_change(self.state())
