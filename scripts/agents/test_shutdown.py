"""Test producer stops and stray removal with private session files."""

from __future__ import annotations

import fcntl
import io
import json
import math
import os
import select
import shlex
import signal
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from collections.abc import Callable
from contextlib import ExitStack, redirect_stderr, redirect_stdout
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from typing import TYPE_CHECKING, cast, override
from unittest.mock import call, patch

from scripts.production import list_records
from scripts.agents import (
    pane_record, remote, restart, restart_support, shutdown, shutdown_failures, shutdown_record, stop_resume,
    test_stop_resume, unit_retirement,
)
from scripts.herdr import pane_reader, herdr, herdr_types, pane_launch
from scripts.herdr.test_herdr import codex_foreground_cases
from scripts.herdr.test_worker_panes import PaneWorld
from scripts.lib import atomic_file, build_folders, conf, finished_output, git_exclude, module_budget, ssh_command, waiting_rows, waits
from scripts.lib.git_test_support import commit_repository, fixture_git_environment
from scripts.lib.groups_file_test_support import checked_groups_file, fixture_groups_file
from scripts.lib.test_hang_guard import TEST_HANG_GUARD_SECS
from scripts.lint.memory_test_support import write_config_fixture
from scripts.message import review_hold, roster, send as message_send, send_budget, sessions
from scripts.production import (
    change_review, courier_index, demote_showrunner, production_admission, production_doc, producer_map, record_store, retired_units, showrunners, staff,
    the_list, unit_move, unit_queue, worker,
)
from scripts.production.staff_test_support import StaffTestCase, fixture_member, fixture_runtime_id
from scripts.production.test_production_doc import enrolled_document
from scripts.whoami import quota_state
from scripts.worktree import worktree_records, worktrees

if TYPE_CHECKING:
    from scripts.accounts.test_accounts import PaneWorkerMoveTests


NATIVE_PROCESS = pane_reader.native_process
PANE_ACTIVITY = herdr.Herdr.pane_activity


class DirectorGroupRecoveryShellTests(StaffTestCase):
    def recovery_command(self) -> list[str]:
        agents, lib = self.root / "agents", self.root / "lib"
        agents.mkdir()
        lib.mkdir()
        launcher = agents / "director_group_recovery.sh"
        _ = shutil.copy2(Path(shutdown.__file__).with_name(launcher.name), launcher)
        python = lib / "py"
        _ = python.write_text("#!/bin/sh\nprintf '%s\\n' \"$@\" >> " + shlex.quote(str(self.root / "calls")) + "\n")
        python.chmod(0o755)
        self.enterContext(patch.dict(os.environ, HOME=str(self.root), XDG_STATE_HOME=str(self.root / "xdg"),
                                          SHUTDOWN_STATE_DIR=str(self.root / "shutdown")))
        return [str(launcher), "director"]

    def test_idle_scan_starts_recovery_only_for_work_or_uncertainty(self) -> None:
        command = [self.recovery_command()[0], "--retry"]
        path = review_hold.BatchRecipientKey.director("idle").state_path
        path.parent.mkdir(parents=True)
        self.write_json(path, {"typed_at": None, "messages": [], "releasing": None, "ready": False,
                               "timer": None, "paused": [], "wait": "group"})
        calls = self.root / "calls"
        _ = subprocess.run(command, check=True, timeout=TEST_HANG_GUARD_SECS)
        self.assertFalse(calls.exists())
        for value in ("{", '{"messages":[],"paused":[]}', '{"unknown":1}', '{"messages":[{}]}', '{"paused":[{}]}', '{"releasing":{"id":"saved"}}'):
            with self.subTest(value=value):
                _ = path.write_text(value)
                _ = subprocess.run(command, check=True, timeout=TEST_HANG_GUARD_SECS)
                self.assertEqual(calls.read_text().splitlines(), [str(self.root / "agents/shutdown.py"), "_retry-director-groups"])
                calls.unlink()
        path.unlink()
        journal = review_hold.retirement_journal_folder() / "retired.json"
        journal.parent.mkdir(parents=True, exist_ok=True)
        journal.touch()
        _ = subprocess.run(command, check=True, timeout=TEST_HANG_GUARD_SECS)
        self.assertEqual(calls.read_text().splitlines(), [str(self.root / "agents/shutdown.py"), "_retry-director-groups"])

    def test_scan_starts_only_for_courier_work_that_waits(self) -> None:
        command = [self.recovery_command()[0], "--retry"]
        calls, now = self.root / "calls", time.time()
        record = self.root / ".local/state/staff/staff.json"
        due = record.with_name(courier_index.COURIER_DUE) / "staff-member"
        index, fault = record.with_name(courier_index.COURIER_INDEX), record.with_name(courier_index.FAULT_STATE)
        due.parent.mkdir(parents=True)
        (due.parent / ".staff-member.temporary").touch()
        for name, path, text, changed_at, is_work in (
            ("new record", record, "{}", now, False),
            ("equal index", index, "{}", now, False),
            ("old index", index, "{}", now - 1, True),
            ("failed build", fault, "{}", now, True),
            ("new reason", due, f"{now} word", 0.0, False),
            ("owed notice", due, f"{now - 601} word", 0.0, True),
            ("recent start before the notice time", due, f"{now - 601} word", now - 5, True),
            ("start after the notice time", due, f"{now - 700} word", now - 5, False),
            ("sent notice", due, f"{now - 601} word", courier_index.NOTICE_SENT, False),
            ("try in the last period", due, f"{now - 1300} word", now - 200, True),
            ("damaged file", due, "other", now, True),
        ):
            with self.subTest(name):
                _ = path.write_text(text)
                os.utime(path, (changed_at, changed_at))
                _ = subprocess.run(command, check=True, timeout=TEST_HANG_GUARD_SECS)
                self.assertEqual(calls.exists(), is_work)
                calls.unlink(missing_ok=True)
            if path != record:
                path.unlink()

    def test_a_courier_fault_and_a_group_fault_do_not_stop_each_other(self) -> None:
        for courier, groups, code in ((None, 0, 0), (RuntimeError("no record"), 0, 1), (None, 1, 1)):
            steps: list[str] = []

            def courier_work(fault: RuntimeError | None = courier, steps: list[str] = steps) -> None:
                steps.append("courier")
                if fault is not None:
                    raise fault

            def group_scan(result: int = groups, steps: list[str] = steps) -> int:
                steps.append("groups")
                return result

            with (self.subTest(courier=courier, groups=groups), redirect_stderr(io.StringIO()) as errors,
                  patch.object(staff, "check_courier_work", courier_work),
                  patch.object(shutdown, "scan_director_group_recovery", group_scan)):
                self.assertEqual(shutdown.main(["_retry-director-groups"]), code)
                self.assertEqual(steps, ["courier", "groups"])
                self.assertEqual(errors.getvalue(), f"cargo-courier scan: {courier}\n" if courier else "")

    def test_empty_legacy_timer_still_hands_off_to_the_scan(self) -> None:
        result = subprocess.run(self.recovery_command(), capture_output=True, text=True,
                                check=False, timeout=TEST_HANG_GUARD_SECS)
        self.assertEqual((result.returncode, result.stdout, result.stderr), (0, "", ""))
        self.assertEqual((self.root / "calls").read_text().splitlines(),
                         [str(self.root / "agents/shutdown.py"), "_recover-director-groups", "director"])

    def test_scan_and_legacy_ticks_route_saved_groups_and_mailboxes(self) -> None:
        command = self.recovery_command()
        groups = self.root / ".local/state/adhoc_review/.batches"
        groups.mkdir(parents=True)
        damaged = groups / "director:damaged.json"
        _ = damaged.write_text("{")
        _ = subprocess.run(command, check=True, timeout=TEST_HANG_GUARD_SECS)
        damaged.unlink()
        saved = groups / "director:later.json"
        saved.touch()
        _ = subprocess.run(command, check=True, timeout=TEST_HANG_GUARD_SECS)
        saved.unlink()
        mailbox = self.root / "xdg/message/queue/staff_director.jsonl"
        mailbox.parent.mkdir(parents=True)
        mailbox.touch()
        _ = subprocess.run(command, check=True, timeout=TEST_HANG_GUARD_SECS)
        _ = subprocess.run([command[0], "--scan"], check=True, timeout=TEST_HANG_GUARD_SECS)
        _ = subprocess.run([command[0], "--retry"], check=True, timeout=TEST_HANG_GUARD_SECS)
        program = str(self.root / "agents/shutdown.py")
        self.assertEqual((self.root / "calls").read_text().splitlines(),
                         [program, "_recover-director-groups", "director"] * 3
                         + [program, "_scan-director-groups", program, "_retry-director-groups"])

    @unittest.skipUnless(sys.platform == "linux", "requires Linux memory accounting")
    def test_empty_recovery_tick_shell_memory_stays_below_the_limit(self) -> None:
        command = self.recovery_command()
        # Pause the shell at the handoff to Python so the test measures only the launcher.
        pause = """handoff() {
    printf 'ready\n'
    read -r reply
    command exec "$@"
}
alias exec=handoff
. "$0"
"""
        with subprocess.Popen(["/bin/sh", "-c", pause, *command],
                              stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True) as process:
            assert process.stdout is not None
            try:
                ready, _, _ = select.select([process.stdout], [], [], TEST_HANG_GUARD_SECS)
                self.assertTrue(ready)
                self.assertEqual(process.stdout.readline(), "ready\n")
                memory = module_budget.process_memory(process.pid)
                limit = waits.wait_memory_limit_kb()
                used = memory.pss_kb + memory.swap_kb
                print(f"director recovery shell Pss plus swap {used} kB, limit {limit} kB", file=sys.__stdout__)
                self.assertLessEqual(used, limit)
                self.assertFalse((self.root / "calls").exists())
            finally:
                _ = process.communicate("\n", timeout=TEST_HANG_GUARD_SECS)
        self.assertEqual((self.root / "calls").read_text().splitlines(),
                         [str(self.root / "agents/shutdown.py"), "_recover-director-groups", "director"])


def local_unit(name: str, parent: staff.StaffId) -> staff.StaffRow:
    worktree = staff.PresentWorktree(remote.local_machine(), Path("/fixture") / name)
    return fixture_member("unit", name=name, parent=parent, worktree=worktree)


class RetirementProofTests(StaffTestCase):
    @override
    def setUp(self) -> None:
        super().setUp()
        self.enterContext(patch.dict(os.environ, SHUTDOWN_STATE_DIR=str(self.root / "shutdown")))

    def test_legacy_retirement_preserves_names_before_staff_removal(self) -> None:
        from scripts.agents.shutdown_cli_test_support import RetireUnitFixture

        case = RetireUnitFixture()
        self.addCleanup(case.doCleanups)
        case.setUp()
        row = staff.by_id(case.unit_staff_id)
        assert row is not None
        journal = unit_retirement.retirement_journal(row)
        case.check_retired_record_journal(row, journal, "a complete journal from the old writer")
        history = retired_units.read_records()
        self.assertEqual(history.problems, ())
        self.assertEqual([(item.staff_id, item.name, item.former_names) for item in history.records],
                         [(row.id, row.name, row.former_names)])
        retired_units.delete_record(row.id)
        self.write_json(journal, case.legacy_retirement_facts(row))
        with redirect_stdout(io.StringIO()) as notice:
            self.assertTrue(shutdown.forget_retirement_journal(row.id, row.id))
        self.assertIn("no retirement record", notice.getvalue())
        self.assertEqual(retired_units.read_records(), retired_units.RetirementHistory((), ()))

    def test_completed_retirement_retains_proof_across_retries(self) -> None:
        parent = fixture_member("showrunner", name="studio")
        for name in ("complete", "blocked", "kept", "short"):
            with self.subTest(name=name):
                row = fixture_member("unit", name=name, parent=parent.id,
                                     worktree=staff.PresentWorktree(remote.local_machine(), self.root / name))
                self.forget_rows(row.id)
                if name == "short":
                    row = replace(row, id=staff.StaffId("s12345678901"))
                journal = unit_retirement.retirement_journal(row)
                facts: dict[str, object] = {
                    "session": row.current_session, "branch": name, "worktree": str(self.root / name),
                    "checkout": str(self.root), "pane_id": "", "pane_session": "", "cleanup_complete": True,
                    "cleanup_token": "a" * 32, "completed_row": row.to_json(), "parent": parent.to_json(), "workers": [],
                }
                if name == "kept":
                    facts["kept_work"] = "local changes"
                self.write_json(journal, facts)
                if name == "blocked":
                    obstacle = retired_units.record_folder() / f"{row.id}.json"
                    obstacle.mkdir(parents=True)
                    self.assertIs(shutdown.finish_retirement_from_journal(row), shutdown.RetirementResult.PENDING)
                    self.assertEqual(unit_retirement.saved_retirement(row), facts)
                    obstacle.rmdir()
                expected = shutdown.RetirementResult.KEPT if name == "kept" else shutdown.RetirementResult.COMPLETE
                self.assertIs(shutdown.finish_retirement_from_journal(row), expected)
                self.assertEqual(unit_retirement.saved_retirement(row), {})
                history = retired_units.read_records()
                self.assertEqual(history.problems, ())
                self.assertEqual([(item.staff_id, item.name) for item in history.records], [(row.id, row.name)])
                self.write_json(journal, facts)
                self.assertIs(shutdown.finish_retirement_from_journal(row), expected)
                self.assertEqual(retired_units.read_records(), history)
                retired_units.delete_record(row.id)


class EnrolledProductionShutdownTests(StaffTestCase):
    repository: Path = Path()
    integration: Path = Path()
    document: Path = Path()
    owner_id: staff.StaffId = staff.StaffId("")
    environment: dict[str, str] = {}

    @override
    def setUp(self) -> None:
        super().setUp()
        self.repository = self.root / "main"
        self.integration = self.root / "integration"
        self.environment = {**os.environ, **fixture_git_environment(self.root), "GIT_CONFIG_SYSTEM": os.devnull,
                            "XDG_STATE_HOME": str(self.root / "state"),
                            "CHANGE_REVIEW_DIR": str(self.root / "change-review"),
                            "SHOWRUNNER_STATE_DIR": str(self.root / "showrunner")}
        self.enterContext(patch.dict(os.environ, self.environment, clear=True))
        _ = subprocess.run(["git", "init", "-qb", "main", str(self.repository)], env=self.environment, check=True)
        _ = commit_repository(self.repository, "Fixture", allow_empty=True, env=self.environment)
        _ = self.git("worktree", "add", "-qb", "integration", str(self.integration))
        self.document = self.repository / "docs/plans/fixture-production-live.md"
        enrolled_document(self.document, self.integration)
        owner = fixture_member(
            "showrunner", name="fixture", doc=staff.LiveDoc(remote.local_machine(), self.document),
            showrunner_log=staff.ShowrunnerLog(Path("docs/plans/fixture-log.md")))
        self.owner_id = owner.id

    @property
    def owner(self) -> staff.StaffRow:
        owner = staff.by_id(self.owner_id)
        assert owner is not None
        return owner

    def git(self, *arguments: str) -> str:
        return subprocess.run(["git", "-C", str(self.repository), *arguments], env=self.environment, check=True,
                              text=True, capture_output=True).stdout

    def test_retirement_removes_unit_worktrees_and_preserves_protected_branches(self) -> None:
        origin = self.root / "origin.git"
        _ = subprocess.run(["git", "init", "-q", "--bare", str(origin)], env=self.environment, check=True)
        _ = self.git("remote", "add", "origin", str(origin))
        staging = self.root / "staging"
        _ = self.git("worktree", "add", "-qb", "staging", str(staging))
        _ = self.git("push", "-q", "origin", "main", "integration", "staging")
        unit = fixture_member("unit", name="fixture-merges", parent=self.owner.id,
                              worktree=staff.PresentWorktree(remote.local_machine(), staging))
        production = production_doc.read_production(self.owner)
        settings_path = self.root / "production.conf"
        _ = write_config_fixture(settings_path, "retire_command_timeout_seconds=5\n")
        settings = conf.read(settings_path)
        collision = self.root / "collision"
        _ = self.git("worktree", "add", "-qb", "collision", str(collision))
        _ = self.git("push", "-q", "origin", "collision")
        peer = self.root / "peer"
        _ = self.git("clone", "-qb", "collision", str(origin), str(peer))
        other_doc = peer / "other-production.md"
        _ = other_doc.write_text("- **Merge branch:** collision\n")
        _ = fixture_member("showrunner", name="other", doc=staff.LiveDoc(remote.local_machine(), other_doc))
        for target, branch, kept, keep_origin in (
            (self.integration, "integration", True, True),
            (staging, "staging", False, False),
            (collision, "collision", False, True),
        ):
            with self.subTest(branch=branch):
                retiring = unit_retirement.RetiringUnit(production, unit.name, target, branch, unit)
                with (redirect_stderr(io.StringIO()) as notices,
                      patch.object(finished_output, "submit_unused_folder_sweep") as submit):
                    checked = shutdown.retirement_check(retiring, settings=settings)
                    if kept:
                        with self.assertRaisesRegex(shutdown.RetirementKeptWork, "protected production"):
                            _ = shutdown.retirement_remove(retiring, checked, close_tabs=lambda: "", settings=settings)
                    else:
                        self.assertEqual(shutdown.retirement_remove(retiring, checked, close_tabs=lambda: "", settings=settings), [])
                if kept:
                    self.assertEqual(notices.getvalue(), "")
                    submit.assert_not_called()
                else:
                    submit.assert_called_once_with(production.checkout)
                self.assertEqual(target.exists(), kept)
                self.assertEqual(bool(self.git("branch", "--list", branch)), kept)
                self.assertEqual(bool(self.git("ls-remote", "--heads", "origin", branch)), keep_origin)
        self.assertTrue(self.integration.is_dir())
        self.assertTrue(self.git("branch", "--list", "integration"))
        self.assertTrue(self.git("ls-remote", "--heads", "origin", "integration"))

    def test_retirement_saves_a_tip_that_only_the_merge_branch_holds(self) -> None:
        origin = self.root / "origin.git"
        _ = subprocess.run(["git", "init", "-q", "--bare", str(origin)], env=self.environment, check=True)
        _ = self.git("remote", "add", "origin", str(origin))
        feature = self.root / "feature"
        _ = self.git("worktree", "add", "-qb", "feature", str(feature), "integration")
        tip = commit_repository(feature, "Feature", allow_empty=True, env=self.environment)
        _ = self.git("-C", str(self.integration), "merge", "-q", "--ff-only", "feature")
        _ = self.git("push", "-q", "origin", "main", "integration", "feature")
        unit = fixture_member("unit", name="feature", parent=self.owner.id,
                              worktree=staff.PresentWorktree(remote.local_machine(), feature))
        settings_path = self.root / "production.conf"
        _ = write_config_fixture(settings_path, "retire_command_timeout_seconds=5\n")
        settings = conf.read(settings_path)
        retiring = unit_retirement.RetiringUnit(production_doc.read_production(self.owner), unit.name, feature, "feature", unit)
        hidden = f"refs/rescue/discarded/feature/{tip[:12]}"
        with (redirect_stderr(io.StringIO()), redirect_stdout(io.StringIO()) as output,
              patch.object(finished_output, "submit_unused_folder_sweep")):
            checked = shutdown.retirement_check(retiring, settings=settings)
            with patch.object(worktrees, "check_discard_ref", side_effect=worktree_records.Refused(1, "TEST copy fault")):
                self.assertEqual(shutdown.retirement_remove(retiring, checked, close_tabs=lambda: "", settings=settings),
                                 ["TEST copy fault"])
            self.assertTrue(feature.is_dir())
            self.assertEqual(self.git("rev-parse", "refs/heads/feature").strip(), tip)
            self.assertTrue(self.git("ls-remote", "--heads", "origin", "feature"))
            self.assertEqual(shutdown.retirement_remove(retiring, checked, close_tabs=lambda: "", settings=settings), [])
        self.assertFalse(feature.exists())
        self.assertEqual(self.git("branch", "--list", "feature"), "")
        self.assertEqual(self.git("ls-remote", "--heads", "origin", "feature"), "")
        self.assertEqual(self.git("rev-parse", hidden).strip(), tip)
        self.assertIn(f"{hidden}: git push origin {tip}:refs/heads/feature", output.getvalue())

    def test_retirement_git_keeps_the_checkout_prefix_after_its_parent_exits(self) -> None:
        tools = self.root / "retirement-git-bin"
        tools.mkdir()
        ready = self.root / "git-ready"
        resume = self.root / "git-resume"
        for fifo in (ready, resume):
            os.mkfifo(fifo)
        git = tools / "git"
        _ = git.write_text('#!/bin/sh\nprintf "ready\\n" > "$RETIRE_GIT_READY"\nread -r answer < "$RETIRE_GIT_RESUME"\n')
        git.chmod(0o700)
        settings = self.root / "production.conf"
        _ = write_config_fixture(settings, "retire_command_timeout_seconds=15\n")
        environment = {**self.environment, "PATH": str(tools) + os.pathsep + self.environment["PATH"],
                       "RETIRE_GIT_READY": str(ready), "RETIRE_GIT_RESUME": str(resume)}
        launch = """
import sys
from pathlib import Path
from scripts.agents import unit_retirement
from scripts.lib import build_folders, conf
root, checkout, settings = map(Path, sys.argv[1:])
name = build_folders.PublicationName(root, checkout)
with build_folders.hold_publication_names((name,)):
    unit_retirement.retirement_run(["git", "-C", str(root), "worktree", "remove", str(checkout)],
                                   settings=conf.read(settings))
"""
        command = [sys.executable, "-c", launch, str(self.root), str(self.integration), str(settings)]
        with ExitStack() as scope:
            ready_fd = os.open(ready, os.O_RDWR)
            _ = scope.callback(os.close, ready_fd)
            resume_fd = os.open(resume, os.O_RDWR)
            _ = scope.callback(os.close, resume_fd)
            with subprocess.Popen(command, env=environment) as parent:
                try:
                    self.assertTrue(select.select([ready_fd], [], [], 10)[0])
                    self.assertEqual(os.read(ready_fd, 64), b"ready\n")
                    parent.kill()
                    _ = parent.wait(timeout=10)
                    name = build_folders.PublicationName(self.root, self.integration)
                    with self.assertRaises(build_folders.PublicationNameHeld), build_folders.hold_publication_names(
                            (name,), borrow=False):
                        self.fail("the checkout prefix was free while Git could remove it")
                finally:
                    _ = os.write(resume_fd, b"continue\n")

    def test_retirement_moves_list_items_before_removal_and_keeps_them_on_retry(self) -> None:
        parent = self.owner
        worktree = self.root / "retiring"
        unit = fixture_member("unit", name="fixture-retires", parent=parent.id,
                              worktree=staff.PresentWorktree(remote.local_machine(), worktree))
        first = fixture_member("producer", name="first")
        second = fixture_member("producer", name="second")
        config = self.root / "config"
        _ = write_config_fixture(config / "console.conf", f"page.list.owner={first.id}\n")
        with patch.dict(os.environ, {"CONF_DIR": str(config), "USER_ZONE": "UTC"}):
            opened = the_list.add(first.id, "Open item", owner=unit.id, source="fixture", changes={})
            untouched = the_list.add(first.id, "Other item", owner=parent.id, source="fixture", changes={})
            _ = write_config_fixture(config / "console.conf", f"page.list.owner={second.id}\n")
            delivered = the_list.add(second.id, "Delivered item", owner=unit.id, source="fixture",
                                     changes={"state": list_records.ItemState.DELIVERED})
            closed = the_list.add(second.id, "Closed item", owner=unit.id, source="fixture", changes={})
            closed = the_list.close(second.id, closed.id, "Checked.", source="fixture")
        settings_path = config / "production.conf"
        _ = write_config_fixture(settings_path, "retire_command_timeout_seconds=5\n")
        settings = conf.read(settings_path)
        production = production_doc.read_production(parent)
        retiring = unit_retirement.RetiringUnit(production, unit.name, worktree, "fixture", unit)
        members = staff.authority_snapshot()
        saved: dict[str, object] = {"pane_only": True, "session": unit.current_session, "worktree": str(worktree),
                                    "checkout": str(self.integration), "branch": "fixture",
                                    "pane_id": "", "pane_session": ""}
        review = Path(self.environment["CHANGE_REVIEW_DIR"]) / "change-review - fixture.md"
        review.parent.mkdir()
        original = ("## To review\n| # | Change | Producer |\n| --- | --- | --- |\n"
                    f"| C1 | Pending | {unit.id} |\n"
                    "## Reviewed\n| # | Change | Producer | Verdict |\n| --- | --- | --- | --- |\n"
                    f"| C2 | Reviewed | {unit.id} | works |\n"
                    f"| C3 | Other owner | {second.id} | works |\n")
        _ = review.write_text(original, encoding="utf-8")
        expected = original.replace(str(unit.id), str(parent.id))

        with (patch.object(change_review, "write_bytes_atomic", side_effect=OSError("fixture review write failed")),
              patch.object(staff, "remove_unit_for_retirement") as remove,
              self.assertRaisesRegex(shutdown.RetirementBeforeRemoval, "fixture review write failed")):
            _ = shutdown.retire_local_unit(retiring, settings=settings, record=members, saved=saved)
        remove.assert_not_called()
        self.assertEqual(review.read_text(encoding="utf-8"), original)

        def interrupt_removal(*_arguments: object) -> None:
            self.assertEqual(review.read_text(encoding="utf-8"), expected)
            raise OSError("fixture interrupted removal")

        with (patch.object(staff, "remove_unit_for_retirement", side_effect=interrupt_removal),
              self.assertRaisesRegex(shutdown.RetirementBeforeRemoval, "fixture interrupted removal")):
            _ = shutdown.retire_local_unit(retiring, settings=settings, record=members, saved=saved)
        self.assertEqual(staff.by_id(unit.id), unit)
        review_time = review.stat().st_mtime_ns
        moved: list[tuple[staff.StaffId, list_records.ListItem]] = []
        for keeper, before in ((first.id, opened), (second.id, delivered), (second.id, closed)):
            item = list_records.load(keeper, before.id)
            entry = item.log[-1]
            self.assertEqual(entry.what, list_records.FieldChange("Updated", {"owner": parent.id}))
            self.assertEqual(entry.source, "agents retire")
            self.assertEqual(item, replace(before, owner=parent.id, log=(*before.log, entry)))
            moved.append((keeper, item))
        with patch.object(shutdown, "run_retirement_cleanup", return_value=shutdown.RetirementResult.COMPLETE):
            result = shutdown.retire_local_unit(retiring, settings=settings, record=members,
                                                saved=unit_retirement.saved_retirement(unit))
        self.assertIs(result, shutdown.RetirementResult.COMPLETE)
        self.assertIsNone(staff.by_id(unit.id))
        for keeper, item in moved:
            self.assertEqual(list_records.load(keeper, item.id), item)
        self.assertEqual(list_records.load(first.id, untouched.id), untouched)
        self.assertEqual(review.read_text(encoding="utf-8"), expected)
        self.assertEqual(review.stat().st_mtime_ns, review_time)

    def test_retirement_forwards_the_list_move_before_removing_a_unit_on_mac(self) -> None:
        parent = self.owner
        unit = local_unit("fixture-retires", parent.id)
        with (patch.object(sys, "platform", "darwin"),
              patch.object(shutdown, "run_remote", return_value=(1, "The List read failed.")) as forward,
              self.assertRaisesRegex(shutdown.RetirementBeforeRemoval, "The List read failed")):
            shutdown.retirement_move_list_items(unit.id, parent.id)
        forward.assert_called_once_with(["_retire-list-owner", unit.id, parent.id])

    def test_retirement_remote_handler_moves_review_rows_for_the_current_showrunner(self) -> None:
        parent = self.owner
        unit = local_unit("fixture-retires", parent.id)
        other = fixture_member("showrunner", name="other")
        with (patch.object(list_records, "scan_list_records", return_value=()),
              patch.object(change_review, "move_producer", return_value=[]) as move):
            self.assertEqual(shutdown.main(["_retire-list-owner", unit.id, other.id]), 1)
            move.assert_not_called()
            self.assertEqual(shutdown.main(["_retire-list-owner", unit.id, parent.id]), 0)
        move.assert_called_once_with(unit.id, parent.id, write=True)

    def test_mac_unit_rename_keeps_the_old_name_until_natedev_has_the_new_one(self) -> None:
        unit = local_unit("fixture-old", self.owner.id)
        shutdown.rename_prepare_notice(unit, "fixture-new")
        row = staff.rename(unit.id, "fixture-new")
        notice = shutdown.rename_notice_path(unit.id)
        with (patch.object(shutdown, "rename_queued_unit_addresses"), patch.object(staff, "is_owner", return_value=False),
              patch.object(staff, "record_command", side_effect=[1, 0]) as command):
            with self.assertRaisesRegex(unit_move.RenameRefused, "Run the rename again"):
                _ = shutdown.repair_unit_name_references(row, staff.snapshot())
            self.assertIn("fixture-old", notice.read_text())
            self.assertTrue(shutdown.repair_unit_name_references(row, staff.snapshot()))
        self.assertNotIn("fixture-old", notice.read_text())
        self.assertEqual([found.args[1] for found in command.call_args_list],
                         [["_rename-unit-records", unit.id, "fixture-old", "fixture-new"]] * 2)

    def test_mac_demote_runs_on_natedev_also_as_a_dry_run(self) -> None:
        for arguments in (["demote", "fixture-show"], ["demote", "fixture-show", "--dry-run"]):
            with (self.subTest(arguments=arguments), patch.object(staff, "is_owner", return_value=False),
                  patch.object(ssh_command, "forward", return_value=0) as forward,
                  patch.object(demote_showrunner, "main") as local):
                self.assertEqual(shutdown.main(arguments), 0)
                local.assert_not_called()
                self.assertEqual(forward.call_args.args, ("agents/shutdown.py", arguments))

    def test_unit_rename_handler_changes_the_list_and_the_queues(self) -> None:
        unit = local_unit("fixture-new", self.owner.id)
        arguments = ["_rename-unit-records", unit.id, "fixture-old", "fixture-new"]
        with (patch.object(the_list, "rename_unit_references") as references,
              patch.object(unit_queue, "rename_dependencies") as dependencies):
            self.assertEqual(shutdown.main(arguments), 0)
            references.assert_called_once_with(unit.id, "fixture-old", "fixture-new", unique=True)
            dependencies.assert_called_once_with(unit.id, "fixture-old", "fixture-new")
            _ = local_unit("fixture-old", self.owner.id)
            self.assertEqual(shutdown.main(arguments), 0)
            references.assert_called_with(unit.id, "fixture-old", "fixture-new", unique=False)
            dependencies.assert_called_once()

    def test_mac_showrunner_rename_finishes_on_the_next_run(self) -> None:
        row = self.owner
        with (patch.object(staff, "is_owner", return_value=False),
              patch.object(staff, "record_command", side_effect=[1, 0, 1, 0]) as command):
            with self.assertRaises(unit_move.RenameRefused):
                shutdown._prepare_review_rename(row, "renamed")  # pyright: ignore[reportPrivateUsage]
            shutdown._prepare_review_rename(row, "renamed")  # pyright: ignore[reportPrivateUsage]
            self.assertFalse(shutdown._finish_review_rename(row))  # pyright: ignore[reportPrivateUsage]
            renamed = replace(row, name="renamed")
            with self.assertRaises(unit_move.RenameRefused):
                _ = shutdown._finish_review_rename(renamed)  # pyright: ignore[reportPrivateUsage]
            self.assertTrue(shutdown._finish_review_rename(renamed))  # pyright: ignore[reportPrivateUsage]
            self.assertFalse(shutdown._finish_review_rename(renamed))  # pyright: ignore[reportPrivateUsage]
        words = ["_rename-review-list", "fixture", "renamed"]
        self.assertEqual([found.args[1] for found in command.call_args_list], [[*words, "--check"]] * 2 + [words] * 2)

    def test_review_list_handler_renames_the_list_one_time(self) -> None:
        folder = self.root / "change-review"
        folder.mkdir(exist_ok=True)
        source = change_review.list_file("fixture")
        content = change_review.skeleton(source, self.document, change_review.today())
        _ = source.write_text(content, encoding="utf-8")
        words = ["_rename-review-list", "fixture", "renamed"]
        self.assertEqual(shutdown.main([*words, "--check"]), 0)
        self.assertEqual(source.read_text(encoding="utf-8"), content)
        for _ in range(2):
            self.assertEqual(shutdown.main(words), 0)
            self.assertFalse(source.exists())
            self.assertIn("showrunner: renamed\n", change_review.list_file("renamed").read_text(encoding="utf-8"))

    def test_live_rename_resumes_an_interrupted_branch_rename_without_changing_main(self) -> None:
        state = self.root / "showrunner"
        excludes = self.repository / ".git/info/exclude"
        with excludes.open("a", encoding="utf-8") as output:
            _ = output.write(f"\n/{self.document.relative_to(self.repository).as_posix()}\n/docs/plans/fixture-log.md\n")
        with patch.object(showrunners, "SHOWRUNNER_STATE_DIR", state):
            production_admission.require_admission(production_doc.read_production(self.owner))
        tracked = production_doc.legacy_document_path(self.document)
        historical = self.repository / "former-proposals"
        _ = tracked.write_text("- **Proposals:** former-proposals\n")
        _ = commit_repository(self.repository, "Record former proposals", str(tracked), env=self.environment)
        index = self.repository / ".git/index"
        head, before = self.git("rev-parse", "HEAD"), index.read_bytes()
        destination = self.document.with_name("renamed-production-live.md")
        request = shutdown.rename_plan(self.owner.id, "renamed", to_doc=str(destination), to_branch="renamed-integration")
        move = request.move
        assert isinstance(move, shutdown.LiveDocBranchMove)
        with self.subTest(stage="interrupted exclusion removal"):
            def interrupt(checkout: Path, source: str) -> None:
                self.assertEqual(checkout / source, self.document)
                locks = (production_doc.live_paths_lock_file(self.integration),
                         waiting_rows.journal_path().with_suffix(".lock"))
                for path in locks:
                    with path.open("r") as lock, self.assertRaises(BlockingIOError):
                        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                raise OSError("interrupted exclusion removal")

            with (patch.object(git_exclude, "remove_exact_exclusion", side_effect=interrupt),
                  self.assertRaisesRegex(OSError, "interrupted exclusion removal")):
                _ = shutdown.rename_move_doc(request, move)
            self.assertEqual(self.owner.doc, staff.LiveDoc(remote.local_machine(), self.document))
            self.assertTrue(destination.is_file())
            with self.assertRaises(production_doc.ProductionPathsError):
                _ = production_doc.live_file_conflicts(self.repository, "HEAD")
            retry_doc = shutdown.rename_plan(self.owner.id, "renamed", to_doc=str(destination), to_branch=move.branch)
            assert isinstance(retry_doc.move, shutdown.LiveDocBranchMove)
            self.assertTrue(shutdown.rename_move_doc(retry_doc, retry_doc.move))
        document_bytes = destination.read_bytes()
        self.assertTrue(shutdown.rename_move_branch(move))
        retry = shutdown.rename_plan(self.owner.id, "renamed", to_doc=str(destination), to_branch=move.branch)
        self.assertIsInstance(retry.move, shutdown.KeepDocBranch)
        self.assertEqual(destination.read_bytes(), document_bytes)
        row = staff.by_id(self.owner.id)
        assert row is not None and isinstance(row.doc, staff.LiveDoc)
        self.assertEqual(row.doc.path, destination)
        self.assertFalse(self.document.exists())
        git_exclude.require_untracked_ignored(self.repository, destination.relative_to(self.repository).as_posix())
        self.assertEqual(production_doc.read_production(row).merge_branch, move.branch)
        old_pattern = "/" + self.document.relative_to(self.repository).as_posix()
        self.assertNotIn(old_pattern, (self.repository / ".git/info/exclude").read_text().splitlines())
        self.assertIn(historical, record_store.known_folders(record_store.RecordKind.PROPOSAL, row.id,
                                                            document=destination, strict=True))
        self.assertEqual((self.git("branch", "--show-current"), self.git("rev-parse", "HEAD"), index.read_bytes()),
                         ("main\n", head, before))

    def test_unit_rename_records_the_unit_name_as_the_home_branch_target(self) -> None:
        sources = self.root / "sources"
        output = self.root / "output"
        config = self.root / "config"
        _ = write_config_fixture(config / "build_folders.conf",
            f"roots.workspace={sources}\nroots.build={output}\nroots.build.natedev={output}\n")
        cases = (
            ("pulse_shape", "pulse_wave", "worktree", "pulse_shape", "pulse_wave"),
            ("synth", "voice", "review", "synth-review", "voice"),
            ("oscillator", "tone", "worktree", "oscillator-worktree", "tone"),
        )

        def rename_owner(row: staff.StaffRow, name: str) -> staff.StaffRow:
            return staff.rename(row.id, name)

        _ = write_config_fixture(config / "models.conf")
        with (patch.dict(os.environ, {"CONF_DIR": str(config)}),
              patch.object(shutdown, "rename_owner", side_effect=rename_owner),
              patch.object(shutdown, "rename_repair_displays", return_value=False),
              patch.object(shutdown, "rename_send_notice"),
              patch.object(unit_move, "continue_rename", return_value=False),
              redirect_stdout(io.StringIO())):
            for old, new, short_name, branch, expected in cases:
                with self.subTest(branch=branch):
                    source = sources / "main" / old / short_name
                    source.parent.mkdir(parents=True)
                    _ = self.git("worktree", "add", "-qb", branch, str(source))
                    row = fixture_member("unit", name=old, parent=self.owner_id,
                                         worktree=staff.PresentWorktree(remote.local_machine(), source))

                    _ = shutdown.rename_apply_unit(shutdown.rename_plan(row.id, new))

                    self.assertEqual(unit_move.pending_rename(row.id), unit_move.PendingRename(
                        source, sources / "main" / new / short_name, branch, expected, new, branch_change=True))


def pending_resume_row(row: staff.StaffRow) -> staff.StaffRow:
    assert isinstance(row.paused, staff.Paused)
    pending = staff.ResumePending(f"agents-resume:{row.id}:{row.paused.since}", row.paused)
    return replace(row, paused=staff.Active(), resume_pending=pending)


class PauseWorkersTests(StaffTestCase):
    @override
    def setUp(self) -> None:
        from scripts.production.staff_test_support import private_publication_peer

        super().setUp()
        _ = self.enterContext(private_publication_peer(self.root))

    def test_producer_pause_leaves_the_split_showrunner_and_other_producer_running(self) -> None:
        first = fixture_member("producer", name="first")
        second = fixture_member("producer", name="second")
        lead = fixture_member("showrunner", name="lead")
        own = local_unit("own", lead.id)
        other = local_unit("other", lead.id)
        child = local_unit("child", lead.id)
        mapping = producer_map.ProducerMapSnapshot({lead.id: first.id, other.id: second.id})
        with (patch.object(producer_map, "read_rows", return_value=mapping),
              patch.object(shutdown, "_message", return_value={"kind": "sent"}),
              redirect_stdout(io.StringIO()) as output):
            self.assertEqual(shutdown.main(["pause", first.name, "--why", "fixture", "--progress"]), 0)
        paused = {row.id for row in staff.snapshot().rows if isinstance(row.paused, staff.Paused)}
        self.assertEqual(paused, {first.id, own.id, child.id})
        steps = [cast(dict[str, object], json.loads(line.removeprefix("pause-progress ")))
                 for line in output.getvalue().splitlines()
                 if line.startswith("pause-progress ")]
        self.assertEqual([step["done"] for step in steps], [0, 1, 2, 3])
        self.assertEqual({step["member"] for step in steps[1:]}, paused)

    def test_named_resume_leaves_the_paused_parent_and_sibling(self) -> None:
        lead = fixture_member("showrunner", name="lead")
        child = local_unit("child", lead.id)
        sibling = local_unit("sibling", lead.id)
        for row in (lead, child, sibling):
            _ = staff.pause(row.id, "fixture")
        with (patch.object(herdr, "reboot_lock", side_effect=ExitStack),
              patch.object(shutdown, "_paused_resume_needs_message", return_value=True),
              patch.object(shutdown, "_deliver_pending_resume", return_value=0) as deliver,
              redirect_stdout(io.StringIO())):
            self.assertEqual(shutdown.main(["resume", child.name]), 0)
        deliver.assert_called_once()
        self.assertEqual(cast(staff.StaffRow, deliver.call_args.args[0]).id, child.id)
        self.assertEqual({row.id for row in staff.snapshot().rows if isinstance(row.paused, staff.Paused)},
                         {lead.id, sibling.id})

    def test_named_pause_and_resume_change_the_tree(self) -> None:
        lead = fixture_member("showrunner", name="lead")
        child = local_unit("child", lead.id)
        nested = fixture_member("showrunner", name="nested", parent=lead.id)
        descendant = local_unit("descendant", nested.id)

        def deliver(row: staff.StaffRow, *, started: stop_resume.ClaudeUp | None = None) -> int:
            self.assertIsNone(started)
            pending = row.resume_pending
            assert isinstance(pending, staff.ResumePending)
            _ = staff.finish_resume(row.id, pending.key)
            return 0

        with (patch.object(herdr, "reboot_lock", side_effect=ExitStack),
              patch.object(shutdown, "_message", return_value={"kind": "sent"}),
              patch.object(shutdown, "_forward_resume", return_value=None),
              patch.object(shutdown, "_paused_resume_needs_message", return_value=True),
              patch.object(shutdown, "_deliver_pending_resume", side_effect=deliver), redirect_stdout(io.StringIO())):
            self.assertEqual(shutdown.main(["pause", lead.name, "--why", "fixture"]), 0)
            self.assertEqual({row.id for row in staff.snapshot().rows if isinstance(row.paused, staff.Paused)},
                             {lead.id, child.id, nested.id, descendant.id})
            self.assertEqual(shutdown.main(["resume", nested.name]), 0)
            self.assertEqual({row.id for row in staff.snapshot().rows if isinstance(row.paused, staff.Paused)},
                             {lead.id, child.id, descendant.id})
            self.assertEqual(shutdown.main(["resume", lead.name]), 0)
        self.assertTrue(all(isinstance(row.paused, staff.Active) for row in staff.snapshot().rows))

    def test_named_pause_keeps_the_worker_and_resume_sends_one_continuation(self) -> None:
        owner = fixture_member("showrunner", name="production")
        director = local_unit("selected", owner.id)
        child = fixture_member("worker", name="impl", parent=director.id)
        world = PaneWorld()
        world.setup(self)
        world.add(director, "w1:p0")
        world.add(child, "w1:p1")
        world.locations["w1:p1"]["agent_status"] = "working"
        processes = world.foreground.copy()

        with (patch.object(shutdown, "other_machine", return_value="mac"),
              patch.object(unit_retirement, "other_machine", return_value="mac"),
              patch.object(herdr, "reboot_lock", side_effect=ExitStack),
              patch.object(herdr, "read_conversation", return_value=herdr.LiveConversation("claude", (123,))),
              patch.object(restart, "stop_row", side_effect=world.stop),
              patch.object(shutdown, "_message", return_value={"kind": "sent"}) as send,
              patch.object(stop_resume, "running_on_account",
                           return_value=stop_resume.ClaudeUp(director.current_session, "w1:p0", "claude2")),
              patch.object(stop_resume, "resume") as start,
              patch.object(worker, "restore") as restore,
              patch.object(worker, "resume_workers") as worker_message,
              redirect_stdout(io.StringIO())):
            self.assertEqual(shutdown.main(["pause", director.name, "--keep-workers", "--why", "maintenance"]), 0)
            paused = staff.snapshot().by_id(director.id)
            assert paused is not None and isinstance(paused.paused, staff.Paused)
            self.assertTrue(paused.paused.keep_workers)
            send.assert_called_once_with(director,
                "Finish your current turn. Hold at the prompt. Do not start new work. Wait for agents resume.")
            send.reset_mock()
            self.assertEqual(shutdown.main(["resume", director.name]), 0)
            send.assert_called_once_with(pending_resume_row(paused), "Continue where you stopped.", require_live=True,
                                         key=f"agents-resume:{director.id}:{paused.paused.since}")
        self.assertEqual(staff.by_id(director.id), director)
        self.assertEqual(staff.by_id(child.id), child)
        self.assertEqual(world.foreground, processes)
        self.assertEqual(world.locations["w1:p1"]["agent_status"], "working")
        self.assertEqual(world.stops, [])
        start.assert_not_called()
        restore.assert_not_called()
        worker_message.assert_not_called()

    def test_production_pause_keeps_workers_and_skips_the_excluded_director(self) -> None:
        owner = fixture_member("showrunner", name="production")
        selected = fixture_member("unit", name="selected", parent=owner.id)
        excluded = fixture_member("unit", name="excluded", parent=owner.id)
        world = PaneWorld()
        world.setup(self)
        for index, director in enumerate((selected, excluded), start=1):
            child = fixture_member("worker", name="impl", parent=director.id)
            world.add(director, f"w{index}:p0", workspace=f"w{index}", tab=f"w{index}:t1")
            world.add(child, f"w{index}:p1", workspace=f"w{index}", tab=f"w{index}:t1")
        processes = world.foreground.copy()
        with (patch.object(herdr, "reboot_lock", side_effect=ExitStack),
              patch.object(herdr, "read_conversation", return_value=herdr.LiveConversation("claude", (123,))),
              patch.object(restart, "stop_row", side_effect=world.stop),
              patch.object(shutdown, "_message", return_value={"kind": "sent"}) as send,
              redirect_stdout(io.StringIO())):
            self.assertEqual(shutdown.main(["pause", "--production", owner.name, "--except", excluded.name,
                                            "--keep-workers", "--why", "maintenance"]), 0)
        paused = staff.by_id(selected.id)
        assert paused is not None and isinstance(paused.paused, staff.Paused)
        self.assertTrue(paused.paused.keep_workers)
        self.assertEqual(staff.by_id(excluded.id), excluded)
        self.assertEqual(world.foreground, processes)
        self.assertEqual(world.stops, [])
        send.assert_called_once()
        self.assertEqual(send.call_args.args[0], selected)

    def test_production_pause_refuses_running_and_stopped_codex_directors(self) -> None:
        owner = fixture_member("showrunner", name="production")
        running = fixture_member("unit", name="running", parent=owner.id)
        stopped = fixture_member("unit", name="stopped", parent=owner.id)
        claude = fixture_member("unit", name="claude", parent=owner.id)
        observations = {
            running.current_session: herdr.LiveConversation("codex", (123,)),
            stopped.current_session: herdr.StoppedConversation(),
            claude.current_session: herdr.LiveConversation("claude", (124,)),
        }
        with (patch.object(herdr, "read_conversation", side_effect=observations.__getitem__),
              patch.object(pane_launch, "current_kind", return_value="codex") as saved_kind,
              patch.object(shutdown, "_message", return_value={"kind": "sent"}) as send,
              patch.object(stop_resume, "stop_unit_workers") as stop,
              redirect_stdout(io.StringIO()) as output, redirect_stderr(io.StringIO()) as errors):
            self.assertEqual(shutdown.main(["pause", "--production", owner.name,
                                            "--keep-workers", "--why", "maintenance"]), 2)

        paused = staff.by_id(claude.id)
        assert paused is not None and isinstance(paused.paused, staff.Paused)
        self.assertTrue(paused.paused.keep_workers)
        self.assertEqual(staff.by_id(running.id), running)
        self.assertEqual(staff.by_id(stopped.id), stopped)
        self.assertEqual(output.getvalue(), "claude: paused\n")
        self.assertCountEqual(errors.getvalue().splitlines(), [
            f"{row.name}: --keep-workers refused. The running Codex hook is unverified. Use the default pause."
            for row in (running, stopped)])
        saved_kind.assert_called_once_with(stopped)
        send.assert_called_once()
        self.assertEqual(send.call_args.args[0], claude)
        stop.assert_not_called()

    def test_named_codex_pause_refuses_the_director_on_the_peer(self) -> None:
        owner = fixture_member("showrunner", name="production")
        director = fixture_member("unit", name="selected", parent=owner.id,
                                  worktree=staff.PresentWorktree("mac", self.root))

        def peer(arguments: list[str]) -> tuple[int, str]:
            self.assertEqual(arguments, ["_keep-workers-check", str(director.id), str(director.current_session)])
            with (patch.object(shutdown, "local_machine", return_value="mac"),
                  patch.object(unit_retirement, "local_machine", return_value="mac"),
                  patch.object(herdr, "read_conversation", return_value=herdr.LiveConversation("codex", (123,))),
                  redirect_stdout(io.StringIO()) as reply):
                return shutdown.main(arguments), reply.getvalue().strip()

        with (patch.object(shutdown, "local_machine", return_value="natedev"),
              patch.object(unit_retirement, "local_machine", return_value="natedev"),
              patch.object(shutdown, "run_remote", side_effect=peer) as check_peer,
              patch.object(shutdown, "_message") as send,
              patch.object(stop_resume, "stop_unit_workers") as stop,
              redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()) as errors):
            arguments = ["pause", director.name, "--keep-workers", "--why", "maintenance"]
            self.assertEqual(shutdown.main(arguments), 2)

        self.assertEqual(staff.by_id(director.id), director)
        check_peer.assert_called_once()
        self.assertEqual(errors.getvalue(),
                         "selected: --keep-workers refused. The running Codex hook is unverified. Use the default pause.\n")
        send.assert_not_called()
        stop.assert_not_called()

    def test_plain_pause_stops_the_worker_and_leaves_the_director_running(self) -> None:
        owner = fixture_member("showrunner", name="production")
        director = fixture_member("unit", name="selected", parent=owner.id,
                                  worktree=staff.PresentWorktree("natedev", self.root))
        child = fixture_member("worker", name="impl", parent=director.id)
        world = PaneWorld()
        world.setup(self)
        world.add(director, "w1:p0")
        world.add(child, "w1:p1")
        with (patch.object(shutdown, "local_machine", return_value="natedev"),
              patch.object(unit_retirement, "local_machine", return_value="natedev"),
              patch.object(shutdown, "other_machine", return_value="mac"),
              patch.object(unit_retirement, "other_machine", return_value="mac"),
              patch.object(herdr, "reboot_lock", side_effect=ExitStack),
              patch.object(restart, "stop_row", side_effect=world.stop),
              patch.object(shutdown, "_message", return_value={"kind": "sent"}),
              redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()) as errors):
            self.assertEqual(shutdown.main(["pause", director.name, "--why", "maintenance"]), 0, errors.getvalue())
        paused = staff.by_id(director.id)
        assert paused is not None and isinstance(paused.paused, staff.Paused)
        self.assertFalse(paused.paused.keep_workers)
        self.assertEqual(world.stops, [child.current_session])
        self.assertEqual(set(world.foreground), {"w1:p0"})

    def test_pause_reports_success_when_the_offline_notice_is_queued(self) -> None:
        self.check_offline_pause("")

    def test_pause_keeps_the_offline_notice_with_an_agent_stamp(self) -> None:
        self.check_offline_pause("fixture-agent")

    def check_offline_pause(self, thread: str) -> None:
        owner = fixture_member("showrunner", name="production")
        director = local_unit("selected", owner.id)
        queued = {"kind": "queued", "reason": "the director is offline"}
        with (patch.object(herdr, "reboot_lock", side_effect=ExitStack),
              patch.object(stop_resume, "stop_unit_workers", return_value=()),
              patch.object(restart_support, "send_message", return_value=queued) as send_notice,
              redirect_stdout(io.StringIO()) as output, redirect_stderr(io.StringIO()) as errors):
            self.assertEqual(shutdown.main(["pause", director.name, "--why", "maintenance"]), 0)
        paused = staff.by_id(director.id)
        assert paused is not None
        self.assertIsInstance(paused.paused, staff.Paused)
        self.assertEqual(output.getvalue(), "selected: paused\n")
        self.assertEqual(errors.getvalue(), f"anomaly: selected: pause notice: {queued}\n")
        send_notice.assert_called_once()

        offline = local_unit("offline", owner.id)
        state = self.root / "offline-notice"
        mailbox = message_send.ConversationRecipient(message_send.machine(), str(offline.current_session))

        def run_sender(command: list[str], *, input: str, **_options: object) -> subprocess.CompletedProcess[str]:
            sent, diagnostics = io.StringIO(), io.StringIO()
            with (patch.object(sys, "stdin", io.StringIO(input)),
                  redirect_stdout(sent), redirect_stderr(diagnostics)):
                code = message_send.main(command[1:])
            self.assertIn(f"KEPT: Saved the message for staff:{owner.id}", sent.getvalue())
            self.assertIn("no live director answers to ", sent.getvalue())
            return subprocess.CompletedProcess(command, code, sent.getvalue(), diagnostics.getvalue())

        with (self.subTest(notice="offline handoff"),
              patch.dict(os.environ, {"CODEX_THREAD_ID": thread}),
              patch.object(staff, "runtime_id", return_value=""),
              patch.object(review_hold, "start_kept_delivery"),
              patch.object(herdr, "reboot_lock", side_effect=ExitStack),
              patch.object(stop_resume, "stop_unit_workers", return_value=()),
              patch.object(restart_support, "_send_command", return_value=["send.py", "--here"]),
              patch.object(send_budget, "seconds", return_value=5),
              patch.object(restart_support, "subprocess", SimpleNamespace(run=run_sender)),
              patch.object(message_send, "STATE", state),
              patch.object(roster, "roster", return_value=roster.Roster([], [])),
              patch.object(message_send, "resolve_recipient", return_value=message_send.ClaudeRecipient(mailbox.address)),
              patch.object(message_send, "relay_plan", return_value=message_send.SessionIdWithoutLiveRecipient(mailbox)),
              redirect_stdout(io.StringIO()) as output, redirect_stderr(io.StringIO()) as errors):
            _ = write_config_fixture(Path(os.environ["CONF_DIR"]) / "send.conf")
            self.assertEqual(shutdown.main(["pause", offline.name, "--why", "maintenance"]), 0)
        paused = staff.by_id(offline.id)
        assert paused is not None
        self.assertIsInstance(paused.paused, staff.Paused)
        self.assertEqual(output.getvalue(), "offline: paused\n")
        self.assertIn("no live director answers to ", errors.getvalue())
        path, = (state / "queue").glob("*.jsonl")
        notice, = message_send.read_queue(path)
        self.assertEqual(notice["to"], f"staff:{owner.id}")
        self.assertIn(mailbox.address, notice["text"])
        self.assertIn(review_hold.PAUSE_NOTICE, notice["text"])

    def test_live_kept_worker_resume_restores_the_pause_after_rejection(self) -> None:
        owner = fixture_member("showrunner", name="production")
        director = local_unit("selected", owner.id)
        paused = staff.pause(str(director.id), "maintenance", keep_workers=True)
        live = stop_resume.ClaudeUp(director.current_session, "w1:p0", "claude2")
        for delivered in (False, True):
            def send_continuation(*_args: object, **_kwargs: object) -> restart_support.MessageSendOutcome:
                self.assertEqual(staff.by_id(director.id), pending_resume_row(paused))
                if delivered:
                    return {"kind": "sent"}
                return {"kind": "rejected", "reason": "fixture socket miss"}

            with (self.subTest(delivered=delivered),
                  patch.object(herdr, "reboot_lock", side_effect=ExitStack),
                  patch.object(stop_resume, "running_on_account", return_value=live),
                  patch.object(stop_resume, "resume") as start,
                  patch.object(shutdown, "_message", side_effect=send_continuation) as send,
                  patch.object(shutdown_record, "remove_started") as remove,
                  redirect_stdout(io.StringIO())):
                self.assertEqual(shutdown.main(["resume", director.name]), 0 if delivered else 1)
            start.assert_not_called()
            assert isinstance(paused.paused, staff.Paused)
            send.assert_called_once_with(pending_resume_row(paused), "Continue where you stopped.", require_live=True,
                                         key=f"agents-resume:{director.id}:{paused.paused.since}")
            if delivered:
                remove.assert_called_once_with([str(director.id)])
            else:
                remove.assert_not_called()
            self.assertEqual(staff.by_id(director.id), director if delivered else paused)

    def test_kept_worker_resume_uses_the_live_staff_route_on_retry(self) -> None:
        owner = fixture_member("showrunner", name="production")
        director = local_unit("selected", owner.id)
        paused = staff.pause(str(director.id), "maintenance", keep_workers=True)
        live = stop_resume.ClaudeUp(director.current_session, "w1:p0", "claude2")

        with (patch.object(herdr, "reboot_lock", side_effect=ExitStack),
              patch.object(stop_resume, "running_on_account", return_value=live) as probe,
              patch.object(stop_resume, "resume") as start,
              patch.object(restart_support, "_send_command", return_value=["send.py"]),
              patch.object(restart_support, "_deliver_message",
                           side_effect=[RuntimeError("socket unavailable"), {"kind": "sent"}]) as send,
              patch.object(shutdown_record, "remove_started") as remove,
              redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO())):
            self.assertEqual(shutdown.main(["resume", director.name]), 1)
            self.assertEqual(staff.by_id(director.id), pending_resume_row(paused))
            remove.assert_not_called()
            self.assertEqual(shutdown.main(["resume", director.name]), 0)
        start.assert_not_called()
        probe.assert_called_once()
        remove.assert_called_once_with([str(director.id)])
        assert isinstance(paused.paused, staff.Paused)
        argv = ["send.py", "--to", str(director.id), "--from", "shutdown", "--summary", "agents lifecycle",
                "--recipient-kind", "unit", "--key", f"agents-resume:{director.id}:{paused.paused.since}", "--once-per-key"]
        self.assertEqual(send.call_args_list, [call(argv, str(director.id), "Continue where you stopped.")] * 2)
        self.assertEqual(staff.by_id(director.id), director)


    def test_resume_keeps_pending_after_a_lost_peer_reply_and_recovers_the_receipt(self) -> None:
        owner = fixture_member("showrunner", name="production")
        director = local_unit("selected", owner.id)
        paused = staff.pause(str(director.id), "maintenance", keep_workers=True)
        pending = pending_resume_row(paused)
        assert isinstance(pending.resume_pending, staff.ResumePending)
        key = pending.resume_pending.key
        origin_state = self.root / "origin-messages"
        peer_state = self.root / "peer-messages"
        attempts = 0
        peer_live = True
        receipt_visible = False

        def invoke_sender(args: list[str], text: str) -> subprocess.CompletedProcess[str]:
            output, errors = io.StringIO(), io.StringIO()
            with (patch.object(sys, "stdin", io.StringIO(text)),
                  redirect_stdout(output), redirect_stderr(errors)):
                code = message_send.main(args)
            return subprocess.CompletedProcess(args, code, output.getvalue(), errors.getvalue())

        def run_sender(command: list[str], *, input: str, **_options: object) -> subprocess.CompletedProcess[str]:
            return invoke_sender(command[1:], input)

        def route(*_args: object, **_kwargs: object) -> message_send.RemoteDelivery:
            if not peer_live:
                message_send.usage_error(f"no live session answers to staff ID {director.id}")
            return message_send.RemoteDelivery("mac", director.id)

        def ssh(command: list[str], text: str, _timeout: float) -> tuple[int, str, str]:
            nonlocal attempts
            self.assertEqual(command[-2], "mac")
            args = shlex.split(command[-1])[2:]
            if args == ["once-receipt", key]:
                if not receipt_visible:
                    return 255, "", "fixture receipt unavailable"
                with patch.object(message_send, "STATE", peer_state):
                    result = invoke_sender(args, "")
                return result.returncode, result.stdout, result.stderr
            attempts += 1
            self.assertEqual(message_send.read_key_states()[key].get("once_remote"),
                             {"host": "mac", "recipient": director.id})
            if attempts == 1:
                self.assertEqual(text, "Continue where you stopped.")
                with patch.object(message_send, "STATE", peer_state):
                    message_send.record_once(key)
                return 255, "", "fixture lost reply"
            return 3, f"FAILED: {message_send.BEFORE_ACCEPTANCE}no live staff recipient\n", ""

        live = stop_resume.ClaudeUp(director.current_session, "w1:p0", "claude2")
        arguments = ["resume", director.name]
        with (patch.object(herdr, "reboot_lock", side_effect=ExitStack),
              patch.object(stop_resume, "running_on_account", return_value=live),
              patch.object(restart_support, "_send_command", return_value=["send.py"]),
              patch.object(restart_support, "subprocess", SimpleNamespace(run=run_sender)),
              patch.object(shutdown_record, "remove_started"),
              patch.object(message_send, "STATE", origin_state),
              patch.object(message_send, "resolve_recipient", side_effect=route) as resolve,
              patch.object(roster, "roster", return_value=roster.Roster([], [])),
              patch.object(message_send, "run", side_effect=ssh),
              redirect_stdout(io.StringIO()) as output):
            self.assertEqual(shutdown.main(arguments), 1)
            self.assertEqual(staff.by_id(director.id), pending)
            self.assertEqual(shutdown.main(arguments), 1)
            self.assertEqual(staff.by_id(director.id), pending)
            peer_live = False
            self.assertEqual(shutdown.main(arguments), 1)
            self.assertEqual(staff.by_id(director.id), pending)
            self.assertNotIn(": active", output.getvalue())

            receipt_visible = True
            resolve.reset_mock()
            self.assertEqual(shutdown.main(arguments), 0)
            resolve.assert_not_called()
        self.assertEqual(staff.by_id(director.id), director)
        self.assertEqual(attempts, 2)
        self.assertEqual(output.getvalue(), "selected: active\n")


class ProfileResumeTests(StaffTestCase):
    @override
    def setUp(self) -> None:
        from scripts.accounts.test_accounts import write_pane_move_staff_settings
        from scripts.lib import testing_folders
        from scripts.lib.test_models_registry import write_registry

        config = Path(self.enterContext(tempfile.TemporaryDirectory()))
        private = write_pane_move_staff_settings(config)
        private["MODELS_CONFIG_FILE"] = str(write_registry(config / "models.conf"))
        _ = cast(object, self.enterContext(patch.dict(os.environ, private)))
        environment = testing_folders.run_environment() | private
        with patch.object(testing_folders, "run_environment", return_value=environment):
            super().setUp()

    def private_pane_move(self, *, test_roles: bool = True) -> PaneWorkerMoveTests:
        from scripts.agents.test_set_model import set_up_pane_move

        fixture = set_up_pane_move(self, self.root / "move-templates", test_roles=test_roles)
        config = fixture.root / "conf"
        _ = cast(object, self.enterContext(patch.dict(os.environ, {
            "CONF_DIR": str(config), "MODELS_CONFIG_FILE": str(config / "models.conf"),
        })))
        return fixture

    def test_resume_publishes_the_staged_profile_before_starting_a_worker(self) -> None:
        self.assert_resume_publishes_the_staged_profile(legacy_group=False)

    def test_live_worker_resume_publishes_the_staged_profile(self) -> None:
        self.assert_resume_publishes_the_staged_profile(legacy_group=False, live=True)

    def test_live_worker_publishes_before_parent_restore(self) -> None:
        self.assert_resume_publishes_the_staged_profile(legacy_group=False, live=True, route="parent")

    def test_live_worker_publishes_before_forward_to_mac(self) -> None:
        self.assert_resume_publishes_the_staged_profile(legacy_group=False, live=True, route="mac")

    def test_live_worker_publishes_on_the_mac_after_forward(self) -> None:
        self.assert_resume_publishes_the_staged_profile(legacy_group=False, live=True, route="mac", remote_receipt=True)

    def test_live_worker_resume_keeps_the_published_profile(self) -> None:
        self.assert_resume_publishes_the_staged_profile(legacy_group=False, live=True, pending=False)

    def test_resume_refuses_a_legacy_pilot_receipt_without_a_registry(self) -> None:
        self.assert_resume_publishes_the_staged_profile(legacy_group=True)

    def test_resume_refuses_a_receipt_from_another_registry(self) -> None:
        self.assert_resume_publishes_the_staged_profile(legacy_group=False, alternate_registry=True)

    def test_resume_refuses_a_receipt_from_another_host(self) -> None:
        self.assert_resume_publishes_the_staged_profile(legacy_group=False, remote_receipt=True)

    def test_resume_reports_profile_publication_failures_on_one_line(self) -> None:
        director = local_unit("i1716-fixture-publication", fixture_member("test_showrunner", name="i1716-fixture-12-production").id)
        pause = staff.Paused("2026-11-24T08:31:00-08:00", "director", "review")
        _ = staff.set_hold(director.id, pause)
        for error, reason in (
            (herdr_types.HerdrFailure("Fixture pane failed.\nNo reply."), "Fixture pane failed. No reply."),
            (staff.StaffNotFound(director.id), f"staff member not found: {director.id}"),
        ):
            with (self.subTest(error=type(error).__name__),
                  patch.object(shutdown, "_forward_resume", return_value=None),
                  patch.object(shutdown, "_finish_paused_profile_publication", side_effect=error),
                  patch.object(stop_resume, "resume") as start,
                  redirect_stderr(io.StringIO()) as errors):
                self.assertEqual(shutdown.main(["resume", director.name]), 1)
                self.assertEqual(errors.getvalue(), f"{director.name}: {reason}\n")
                start.assert_not_called()

    def assert_resume_publishes_the_staged_profile(self, *, legacy_group: bool, alternate_registry: bool = False,
                                                  remote_receipt: bool = False, live: bool = False,
                                                  pending: bool = True, route: str = "local") -> None:
        from datetime import datetime, timezone

        from scripts.accounts import accounts, moves, next_moves, role_map
        from scripts.accounts.test_moves import ProfileWorkerGroupTests
        from scripts.agents.test_set_model import set_fixture_test_route
        from scripts.agents import member_launch
        from scripts.lib import models_registry

        fixture = self.private_pane_move(test_roles=not live)
        member = fixture.worker("live-paused-publication" if live else "i1716-fixture-paused-publication", live=False)
        fixture.dispatch(member, status="completed")
        registry = ProfileWorkerGroupTests.profile_registry(fixture, "claude")
        at = datetime.now(timezone.utc).isoformat()
        member_with_pause = staff.set_hold(member.id, staff.Paused(at, "", "Fixture pause."))
        _ = checked_groups_file(role_map.groups_file())
        role_map.write_role_map(role_map.RoleMapChange("showrunners", "claude2", "Fixture account.", at))
        set_fixture_test_route(fixture.root / "home", claude="claude2")
        self.assertTrue(moves.pin_member(member.id, "showrunners", "claude2", test_member=not live))
        scope = (moves.ProfileMoveScope("impl") if legacy_group else
                 moves.ProfileMoveScope("worker", member.name if alternate_registry else member.id))
        if legacy_group or alternate_registry:
            _ = cast(object, self.enterContext(patch.dict(os.environ, {moves.PROFILE_PILOT_REGISTRY_ENV: str(registry)})))
        target = moves.ProfileMoveTarget("sonnet", "medium", "claude2")
        request = "paused-profile-resume-fixture"
        if live:
            reason = accounts.PickReason("claude2", accounts.NoWindow(), accounts.NoWindow(), "fixture")
            capacity = accounts.ProfileAccountCapacity("claude2", (reason,))
            _ = self.enterContext(patch.object(accounts, "profile_account_capacity", return_value=capacity))
        preview = accounts.preview_move(scope, target, request, pilot=legacy_group)
        self.assertTrue(preview["eligible"], preview)
        before = registry.read_bytes()

        if pending:
            with patch.object(models_registry, "apply_profile_edit", side_effect=OSError("Fixture interruption.")):
                with self.assertRaisesRegex(OSError, "Fixture interruption"):
                    _ = accounts.apply_move(preview["preview_id"], request, scope=scope, target=target, pilot=legacy_group)
            self.assertEqual(registry.read_bytes(), before)
        else:
            result = accounts.apply_move(preview["preview_id"], request, scope=scope, target=target)
            self.assertEqual(result.exit_code, 0, result)
        marker = moves.paused_profile_publication(member.id, "showrunners")
        if pending:
            assert marker is not None
            self.assertIs(marker.action, moves.MemberPinAction.PROFILE if legacy_group else moves.MemberPinAction.MOVE)
            self.assertEqual(marker.registry_host, role_map.ROLE_MAP_HOST)
        else:
            self.assertIsNone(marker)
        if alternate_registry:
            saved = moves.profile_submission_for_request(request)
            assert saved is not None
            self.assertIs(saved.pilot, True)
        if legacy_group:
            (receipt,) = (moves.store_file().parent / "profile-move-requests").glob("*.json")
            data = cast(dict[str, object], json.loads(receipt.read_text()))
            del data["pilot"]
            del data["registry"]
            _ = receipt.write_text(json.dumps(data))
            saved = moves.profile_submission_for_request(request)
            assert saved is not None
            self.assertIsNone(saved.pilot)

        other_registry = self.root / "other-models.conf"
        _ = other_registry.write_bytes(before)
        if remote_receipt:
            assert marker is not None
            groups = fixture_groups_file(fixture.root / "home")
            data = cast(dict[str, object], json.loads(groups.read_text()))
            pins = cast(dict[str, dict[str, object]], data["paused_profile_pins"])
            pins[member.id]["registry_host"] = "mac"
            _ = groups.write_text(json.dumps(data))
            marker = replace(marker, registry_host="mac")

        def start(_identity: str, **_options: object) -> stop_resume.ClaudeUp:
            self.assertEqual(moves.paused_profile_operation(member.id, "showrunners"), "")
            self.assertNotEqual(registry.read_bytes(), before)
            launch = member_launch.configured_launch(member.id)
            self.assertEqual(launch.account.label, "claude2")
            self.assertEqual(launch.arguments(), ["--model", "sonnet", "--effort", "medium"])
            return stop_resume.ClaudeUp(member.current_session, "w1:p0", "claude2")

        with (ExitStack() as stack,
              patch.object(accounts, "run_profile_on_registry_host", side_effect=AssertionError("Resume contacted a peer.")),
              patch.object(stop_resume, "member_machine", return_value=remote.local_machine()),
              patch.object(unit_retirement, "unit_machine_is_local", return_value=True),
              patch.object(herdr, "reboot_lock", side_effect=ExitStack),
              patch.object(shutdown, "_paused_resume_needs_message", return_value=False),
              patch.object(stop_resume, "resume", side_effect=start) as resume,
              patch.object(quota_state, "no_worker_mode", return_value=False),
              patch.object(shutdown, "_message", return_value={"kind": "accepted"}),
              patch.object(shutdown_record, "remove_started"), redirect_stdout(io.StringIO()),
              redirect_stderr(io.StringIO()) as errors):
            if route != "local":
                def launch(*_args: object, **_kwargs: object) -> int:
                    if remote_receipt:
                        self.assertEqual(registry.read_bytes(), before)
                        with (patch.object(next_moves, "profile_registry_host", return_value="mac"),
                              patch.object(unit_retirement, "unit_machine_is_local", return_value=True)):
                            return shutdown.main(["resume", "--here", member.id])
                    _ = start(member.current_session)
                    return worker.ExitCode.OK

                def machine(row: staff.StaffRow) -> str:
                    if route == "mac":
                        return "mac"
                    return "" if row.id == member.id else remote.local_machine()

                _ = stack.enter_context(patch.object(stop_resume, "member_machine", side_effect=machine))
                _ = stack.enter_context(patch.object(unit_retirement, "unit_machine_is_local", return_value=route == "parent"))
                endpoint = (worker, "restore") if route == "parent" else (shutdown, "_resume_on")
                forwarded = stack.enter_context(patch.object(*endpoint, side_effect=launch))
                self.assertEqual(shutdown.main(["resume", member.name]), 0, errors.getvalue())
                forwarded.assert_called_once()
                if remote_receipt:
                    resume.assert_called_once()
                return
            if alternate_registry:
                _ = cast(object, stack.enter_context(patch.dict(os.environ, {"MODELS_CONFIG_FILE": str(other_registry)})))
            if alternate_registry or legacy_group or remote_receipt:
                self.assertEqual(shutdown.main(["resume", member.name]), 1, errors.getvalue())
                resume.assert_not_called()
                self.assertIn(moves.PAUSED_PROFILE_PUBLICATION_PENDING, errors.getvalue())
                self.assertEqual(staff.by_id(member.id), member_with_pause)
                self.assertEqual(registry.read_bytes(), before)
                self.assertEqual(other_registry.read_bytes(), before)
                self.assertEqual(moves.paused_profile_publication(member.id, "showrunners"), marker)
                return
            self.assertEqual(shutdown.main(["resume", member.name]), 0, errors.getvalue())
            self.assertEqual(other_registry.read_bytes(), before)
        resume.assert_called_once()
        current = staff.by_id(member.id)
        assert current is not None
        self.assertIsInstance(current.paused, staff.Active)

    def test_queued_profile_waits_when_quota_drops_at_the_launch_check(self) -> None:
        from datetime import datetime, timezone

        from scripts.accounts import accounts, moves, next_moves, role_map
        from scripts.accounts.test_moves import ProfileWorkerGroupTests
        from scripts.agents.test_set_model import set_fixture_test_route

        fixture = self.private_pane_move()
        worker = fixture.worker("i1716-fixture-queued-launch-check")
        fixture.dispatch(worker, status="active")
        registry = ProfileWorkerGroupTests.profile_registry(fixture, "claude")
        fixture.account_home("claude2").mkdir(exist_ok=True)
        now = datetime.now(timezone.utc)
        _ = staff.set_home(worker.id, staff.SessionHome(fixture.account_home("claude1")))
        choice = accounts.PickReason("claude2", accounts.NoWindow(), accounts.NoWindow(), "ready", has_room=True)
        entry = next_moves.ProfileNextMove("queued-quota-fixture", registry, moves.ProfileMoveScope("worker", worker.id),
            moves.ProfileMoveTarget("opus", "medium", "claude2"), "claude", next_moves.TargetReset(now), now)
        set_fixture_test_route(fixture.root / "home", claude="claude2")
        routes = role_map.RoleMap(role_map.StoredGroupSelections(showrunners="claude2"), "codex2",
                                  test=role_map.TestAccounts(claude="claude2"))
        refusal = accounts.MoveRefused("claude2 is out of usage", quota=True)

        def run_local(request: next_moves.ProfileNextMove) -> subprocess.CompletedProcess[str]:
            command = ["run-queued-profile", request.controller_request]
            with redirect_stdout(io.StringIO()) as output, redirect_stderr(io.StringIO()) as errors:
                status = accounts.main(command)
            return subprocess.CompletedProcess(command, status, output.getvalue(), errors.getvalue())

        with (patch.object(next_moves, "next_moves_file", return_value=fixture.root / "next_moves.json"),
              patch.object(accounts, "read_authoritative_role_map", return_value=routes),
              patch.object(accounts, "_profile_reset_usage_ready", return_value=True),
              patch.object(accounts, "profile_account_capacity",
                           return_value=accounts.ProfileAccountCapacity("claude2", (choice,))),
              patch.object(accounts, "check_move_target", return_value=refusal) as launch_check,
              patch.object(accounts, "_run_queued_profile_move", side_effect=run_local),
              patch.dict(os.environ, {"MODELS_CONFIG_FILE": str(registry), moves.PROFILE_PILOT_REGISTRY_ENV: str(registry)})):
            next_moves.add_profile_next_move(entry)
            self.assertEqual(accounts.run_queued_profile_moves(now), ["worker: claude2 is out of usage"])
            launch_check.assert_called_once()
            self.assertEqual(next_moves.read_profile_next_moves(), (replace(entry, reason=refusal.reason),))
            self.assertIsNone(moves.profile_submission_for_request(entry.controller_request))


class ProductionResumeTests(StaffTestCase):
    def test_resume_recovers_a_saved_continuation_before_the_active_path(self) -> None:
        director = local_unit("selected", fixture_member("showrunner", name="production").id)
        pause = staff.Paused("2026-11-24T08:31:00-08:00", "director", "review")
        _ = staff.set_hold(str(director.id), pause)
        pending = staff.begin_resume(director.id, pause)
        assert isinstance(pending.resume_pending, staff.ResumePending)

        with (patch.object(herdr, "reboot_lock", side_effect=ExitStack),
              patch.object(stop_resume, "resume") as start,
              patch.object(quota_state, "no_worker_mode", return_value=False),
              patch.object(shutdown, "_message", return_value={"kind": "accepted"}) as send,
              patch.object(shutdown_record, "remove_started") as remove,
              redirect_stdout(io.StringIO()) as output):
            self.assertEqual(shutdown.main(["resume", director.name]), 0)

        start.assert_not_called()
        send.assert_called_once_with(pending, "Continue where you stopped. Resume your existing workers. Do not open new workers.",
                                     key=pending.resume_pending.key)
        remove.assert_called_once_with([str(director.id)])
        self.assertEqual(output.getvalue(), "selected: active\n")
        self.assertEqual(staff.by_id(director.id), director)

    def test_a_transferred_member_gets_its_continuation_after_the_end_of_the_pause(self) -> None:
        director = local_unit("selected", fixture_member("showrunner", name="production").id)
        pause = staff.Paused("2026-11-24T08:31:00-08:00", "director", "review")
        text = "Continue where you stopped. Resume your existing workers. Do not open new workers."
        director = staff.set_mailbox_owner(director, staff.MailboxOwner.CARGO_COURIER)

        def resume(deliver: Callable[..., subprocess.CompletedProcess[str]]) -> tuple[int, str, str]:
            with (patch.object(herdr, "reboot_lock", side_effect=ExitStack),
                  patch.object(quota_state, "no_worker_mode", return_value=False),
                  patch.dict(os.environ, SHUTDOWN_SEND="send.py"),
                  patch.object(subprocess, "run", side_effect=deliver) as run,
                  patch.object(shutdown_record, "remove_started") as remove,
                  redirect_stdout(io.StringIO()) as output, redirect_stderr(io.StringIO()) as errors):
                code = shutdown.main(["resume", director.name])
            run.assert_called_once()
            self.assertEqual(remove.call_args_list, [] if code else [call([str(director.id)])])
            return code, output.getvalue(), errors.getvalue()

        def answer(outcome: str, code: int) -> Callable[..., subprocess.CompletedProcess[str]]:
            def deliver(command: list[str], *, input: str, **_options: object) -> subprocess.CompletedProcess[str]:
                # The pause ended before the send, and the text is no pause message with a key.
                row = staff.by_id(director.id)
                assert row is not None
                self.assertIsInstance(row.paused, staff.Active)
                self.assertEqual((input, "--key" in command), (text, False))
                self.assertIn("--urgent", command)
                return subprocess.CompletedProcess(command, code, f"{outcome}: a reason\n", "")

            return deliver

        def stop(*_arguments: object, **_options: object) -> subprocess.CompletedProcess[str]:
            raise KeyboardInterrupt

        for outcome in ("SENT", "KEPT"):
            with self.subTest(outcome=outcome):
                _ = staff.set_hold(str(director.id), pause)
                _ = staff.begin_resume(director.id, pause)
                if outcome == "SENT":
                    # A stop in the send and a send without a result leave the continuation for the next command.
                    with self.assertRaises(KeyboardInterrupt):
                        _ = resume(stop)
                    code, _, errors = resume(answer("PENDING", 5))
                    self.assertEqual((code, "anomaly: selected: continuation delivery" in errors), (1, True), errors)
                self.assertEqual(resume(answer(outcome, 0)), (0, "selected: active\n", ""))
                self.assertEqual(staff.by_id(director.id), director)

    def test_production_resume_reads_the_pause_mode_after_the_previous_resume(self) -> None:
        owner = fixture_member("showrunner", name="production")
        units = [local_unit(name, owner.id) for name in ("alpha", "beta")]
        pause = staff.Paused("2026-11-24T08:31:00-08:00", "director", "review", keep_workers=True)
        first, second = [staff.set_hold(str(row.id), pause) for row in sorted(units, key=lambda row: row.id)]
        plain_pause = replace(pause, keep_workers=False)

        def send(row: staff.StaffRow, _text: str, *, require_live: bool = False, key: str) -> restart_support.MessageSent:
            self.assertEqual(key, f"agents-resume:{row.id}:{pause.since}")
            if row.id == first.id:
                self.assertTrue(require_live)
                _ = staff.set_hold(str(second.id), plain_pause)
            return {"kind": "sent"}

        with (patch.object(herdr, "reboot_lock", side_effect=ExitStack),
              patch.object(shutdown, "_paused_resume_needs_message", return_value=True),
              patch.object(quota_state, "no_worker_mode", return_value=False),
              patch.object(shutdown, "_message", side_effect=send) as messages,
              patch.object(shutdown_record, "remove_started"), redirect_stdout(io.StringIO())):
            self.assertEqual(shutdown.main(["resume", "--production", owner.name]), 0)

        self.assertEqual(messages.call_args_list, [call(pending_resume_row(first), "Continue where you stopped.", require_live=True,
                                                     key=f"agents-resume:{first.id}:{pause.since}"),
            call(pending_resume_row(replace(second, paused=plain_pause)),
                 "Continue where you stopped. Resume your existing workers. Do not open new workers.",
                 key=f"agents-resume:{second.id}:{pause.since}")])

    def test_production_resume_continues_after_a_held_row(self) -> None:
        owner = fixture_member("showrunner", name="production")
        units = [local_unit(name, owner.id) for name in ("alpha", "beta", "gamma")]
        pause = staff.Paused("2026-11-24T08:31:00-08:00", "director", "review")
        first, held, last = [staff.set_hold(str(row.id), pause) for row in sorted(units, key=lambda row: row.id)]
        lock = self.staff_file.parent / "rows" / f"{held.id}.lock"
        lock.parent.mkdir(exist_ok=True)
        holder = f"agents move {held.name} claude2"

        with (lock.open("w") as stream, redirect_stdout(io.StringIO()) as output,
              redirect_stderr(io.StringIO()) as errors, patch.object(herdr, "reboot_lock", side_effect=ExitStack),
              patch.object(shutdown, "_paused_resume_needs_message", return_value=True),
              patch.object(quota_state, "no_worker_mode", return_value=False),
              patch.object(shutdown, "_message", return_value={"kind": "sent"}) as send,
              patch.object(shutdown_record, "remove_started")):
            fcntl.flock(stream, fcntl.LOCK_EX | fcntl.LOCK_NB)
            json.dump({"pid": os.getpid(), "command": holder}, stream)
            stream.flush()
            self.assertEqual(shutdown.main(["resume", "--production", owner.name]), 2)

        self.assertEqual(output.getvalue().splitlines(), [f"{first.name}: active", f"{last.name}: active"])
        self.assertEqual(errors.getvalue().splitlines(),
                         [f"shutdown: StaffRefused: {held.name}: another operation holds this row (pid {os.getpid()}: {holder})"])
        message = "Continue where you stopped. Resume your existing workers. Do not open new workers."
        self.assertEqual(send.call_args_list, [call(pending_resume_row(row), message, key=f"agents-resume:{row.id}:{pause.since}")
                                               for row in (first, last)])
        self.assertEqual(staff.by_id(first.id), replace(first, paused=staff.Active()))
        self.assertEqual(staff.by_id(held.id), held)
        self.assertEqual(staff.by_id(last.id), replace(last, paused=staff.Active()))


class ProducerCommandsTests(unittest.TestCase):
    def world(self) -> test_stop_resume.StopResumeTests:
        case = test_stop_resume.StopResumeTests("runTest")
        case.setUp()
        self.addCleanup(case.doCleanups)
        return case

    def register(self, case: test_stop_resume.StopResumeTests, *, wrapper_reads: int = 0) -> str:
        identity = case.entry["session_id"]
        directory = case.root / "sessions"
        directory.mkdir(exist_ok=True)
        _ = (directory / "123.json").write_text(json.dumps({
            "pid": 123, "sessionId": identity, "name": "alpha",
            "messagingSocketPath": "", "updatedAt": 1, "procStart": "generation-1"}))
        case.live.return_value = sessions.LiveSessionProcess(123)

        def delivered(pid: int, number: int) -> None:
            if (pid, number) == (123, signal.SIGTERM):
                (directory / "123.json").unlink()
                case.live.return_value = sessions.SessionNotLive()
                case.process.return_value = sessions.SessionNotLive()

        case.kill.side_effect = delivered

        def probe(pid: int, number: int) -> None:
            if number:
                case.kill(pid, number)

        _ = case.enterContext(patch.object(os, "kill", side_effect=probe))
        original = case.client.result

        def process_info(*arguments: str, deadline: float = math.inf) -> dict[str, object]:
            nonlocal wrapper_reads
            if arguments == ("pane", "process-info", "--pane", "w1:p9"):
                return {"process_info": {"shell_pid": 998042, "foreground_process_group_id": 999,
                    "foreground_processes": [{"pid": 999, "name": "codex", "argv": ["codex"]}]}}
            if arguments == ("pane", "process-info", "--pane", "w1:p2") and (directory / "123.json").is_file():
                return {"process_info": {"shell_pid": 998042, "foreground_process_group_id": 123,
                    "foreground_processes": [{"pid": 123, "name": "claude", "argv": ["claude"]}]}}
            if arguments == ("pane", "process-info", "--pane", "w1:p2") and wrapper_reads:
                wrapper_reads -= 1
                return {"process_info": {"shell_pid": 998042, "foreground_process_group_id": 122,
                    "foreground_processes": [{"pid": 122, "name": "python3", "argv": ["python3", "relaunch.py"]}]}}
            return original(*arguments, deadline=deadline)

        _ = case.enterContext(patch.object(case.client, "result", side_effect=process_info))
        return identity

    def test_stop_selects_the_producer_process_with_duplicate_or_unreported_panes(self) -> None:
        _ = cast(object, self.enterContext(patch.dict(os.environ, {"USER_ZONE": "UTC"})))
        with self.subTest(selection="registry-references"):
            case = self.world()
            identity = case.entry["session_id"]
            other = fixture_runtime_id("registry-display-name")
            registered = [{"sessionId": other, "name": "registry-worker"}]
            with patch.object(sessions, "running_sessions", return_value=registered):
                self.assertEqual(stop_resume.stop_target("registry-worker"),
                                 stop_resume.SessionNotFound("registry-worker"))
                self.assertEqual(stop_resume.stop_target(other), other)
                registered[0]["name"] = identity
                self.assertEqual(stop_resume.stop_target(identity), identity)
                registered[0]["name"] = case.entry["name"]
                self.assertEqual(stop_resume.stop_target(case.entry["name"]), identity)
            case.kill.assert_not_called()
            case.doCleanups()

        for selection in ("duplicate-label", "registry-only"):
            with self.subTest(selection=selection):
                case = self.world()
                identity = self.register(case)
                if selection == "duplicate-label":
                    _ = fixture_member("producer", name="alpha", runtime_id=identity)
                    case.client.rows.append({"pane_id": "w1:p8", "terminal_id": "other-terminal",
                        "tab_id": "other-tab", "workspace_id": "w1", "label": "alpha",
                        "agent_session": {"kind": "id", "value": fixture_runtime_id("stray")}})
                else:
                    _ = case.client.rows[0].pop("agent_session")
                    pane_record.save("agents", {})
                    rejected = io.StringIO()
                    with redirect_stdout(rejected):
                        status = shutdown.main(["stop", "alpha"])
                    self.assertEqual((status, rejected.getvalue().strip(), case.kill.call_args_list),
                                     (2, "alpha: no session on this machine", []))
                output = io.StringIO()
                with patch.object(pane_reader, "native_process", NATIVE_PROCESS), redirect_stdout(output):
                    status = shutdown.main(["stop", identity if selection == "registry-only" else "alpha"])
                self.assertEqual(status, 0, output.getvalue())
                self.assertEqual(case.kill.call_args_list, [call(123, signal.SIGTERM)])
                self.assertIn(f"{identity}: stopped pid 123", output.getvalue())
                self.assertEqual(case.client.closed, [])
                case.doCleanups()

        from scripts.agents.test_shutdown_cli import DIRECTOR, RetireUnitTests
        from scripts.copies import copies
        from scripts.lib import conf

        case = RetireUnitTests()
        case.setUp()
        self.addCleanup(case.doCleanups)
        unit = shutdown.retirement_find_unit("alpha", "alpha")
        parent = staff.snapshot().parent_of(unit.staff_member)
        assert parent is not None
        member = replace(unit.staff_member, id=staff.StaffId(fixture_runtime_id("fixed-retiring-holder")))
        self.assertNotEqual(member.id, member.current_session)
        unit = replace(unit, staff_member=member)
        record = staff.StaffSnapshot((parent, member))
        holds = Path(os.environ["BUILD_HOLD_DIR"])
        fixed_hold = (holds / DIRECTOR).rename(holds / member.id)
        settings = conf.read("production")
        token = "a" * 32
        assert isinstance(member.worktree, staff.PresentWorktree)
        claim = staff.RetirementCheckoutClaim(token, member.worktree.machine, unit.worktree.resolve(), unit.worktree)
        authority = staff.StaffSnapshot((parent,), retirement_cleanup={member.id: claim})
        with (patch.object(staff, "authority_snapshot", return_value=authority),
              patch.object(staff, "require_stopped"),
              patch.object(shutdown, "retirement_remove", return_value=[]) as remove,
              patch.object(copies, "remove_trees") as trees, redirect_stdout(io.StringIO()) as output):
            code = shutdown.retirement_clear_worktree(unit, settings=settings, record=record,
                pane_workers=[], pane=pane_reader.NoPane("alpha"), cleanup_token=token)
        self.assertIs(code, shutdown.RetirementResult.COMPLETE, output.getvalue())
        self.assertIn(["build_hold.py", "release", "--holder", member.id], case.calls)
        self.assertFalse(fixed_hold.exists())
        remove.assert_called_once()
        trees.assert_called_once_with(str(member.id))

        case.doCleanups()
        from scripts.herdr.test_worker_panes import WorkerPaneTests

        case = WorkerPaneTests("runTest")
        case.setUp()
        self.addCleanup(case.doCleanups)
        _ = case.enterContext(patch.object(pane_record, "RECORD_DIR", pane_launch.record_directory()))
        owner = case.worker("selected-native")
        foreign = replace(owner, id=staff.StaffId("foreign-native"),
                          current_session=staff.StaffId("019b3a40-4250-7000-8000-000000000199"))
        case.world.add(owner, "w1:p7", label="misleading-current")
        case.world.add(foreign, "w1:p8", label=owner.name)
        case.world.locations["w1:p7"]["agent_session"] = {"value": "stale-report"}
        case.world.locations["w1:p8"]["agent_session"] = {"value": owner.current_session}
        case.world.record(owner, "w1:p8")
        entries = pane_record.read("agents")
        _ = entries.pop("w1:p7", None)
        pane_record.save("agents", entries)

        with self.subTest(record="reused pane"):
            self.assertEqual(shutdown.retirement_pane(owner, staff.snapshot()),
                             shutdown.RetiringPane("agents", "w1:p7", "terminal-w1:p7"))


    def test_stray_cleanup_uses_the_proved_owner_and_keeps_a_codex_parents_pane(self) -> None:
        world = self.world()
        client = world.client
        codex = fixture_runtime_id("stray-codex-parent")
        claude = world.entry["session_id"]
        pane = "w1:p2"
        terminal = "w1:p2-terminal"
        receipt = world.root / "panes/.producer-admission-alpha"
        _ = receipt.write_text(json.dumps({"pane": pane, "terminal": terminal}))
        native = {456: pane_reader.NativeAgentProcess(pane_reader.PaneSessionReport(codex), "start-codex", {}),
                  457: pane_reader.NativeAgentProcess(pane_reader.EnvironmentThread(claude), "start-claude", {})}
        observed = {codex: herdr.LiveConversation("codex", (456,)),
                    claude: herdr.LiveConversation("claude", (457,))}
        def read_native(pid: int, *_args: object) -> pane_reader.NativeAgentProcess:
            return native[pid]

        read = client.result
        with (codex_foreground_cases(world.root) as cases,
              patch.object(client, "pane_activity", return_value=herdr.PaneRunning(("codex", "claude"))),
              patch.object(herdr, "read_conversation", side_effect=observed.__getitem__),
              patch.object(pane_reader, "native_process", side_effect=read_native),
              patch.object(stop_resume, "producer_conflicts", return_value=[(claude, "")]),
              patch.object(shutdown, "save_producer_cleanup")):
            for case in cases:
                def result(*args: str, deadline: float = math.inf) -> dict[str, object]:
                    if args == ("pane", "process-info", "--pane", pane):
                        return {"process_info": case.info}
                    return read(*args, deadline=deadline)

                with (self.subTest(case=case.name), patch.object(client, "result", side_effect=result),
                      patch.object(shutdown, "finish_producer_cleanup", return_value=0) as finish):
                    self.assertEqual(shutdown.stray_producer_panes(client, codex),
                                     [shutdown.StrayProducerPane(pane, terminal)] if case.owner_proved else [])
                    self.assertEqual(shutdown.remove_stray_producer("alpha", claude), 0)
                    cleanup = cast(shutdown.PendingProducerCleanup, finish.call_args.args[1])
                    self.assertEqual(cleanup.panes, ())
                    self.assertFalse(cleanup.admission_matches)
        self.assertEqual(client.closed, [])

    def test_remove_stray_preserves_the_real_producer_and_completes_a_rerun(self) -> None:
        for target, failure_step in (("stray", ""), ("wrapper", ""), ("current", ""), ("split", ""), ("pane-admission", ""),
                ("other-admission", ""), ("foreign-session-on-pane", ""), ("no-row", ""), ("unrelated-unproved", ""),
                ("unretained-admission", ""), ("wrapper-timeout", "shell"),
                ("transcript-failure", "transcript"), ("pane-failure", "pane"),
                ("stop-progress-failure", "stop-progress"), ("transcripts-only", "")):
            with self.subTest(target=target):
                case = self.world()
                identity = self.register(case, wrapper_reads=1 if target == "wrapper" else 0)
                if target == "wrapper":
                    _ = case.enterContext(patch.object(type(case.client), "pane_activity", PANE_ACTIVITY))
                if target == "wrapper" or failure_step == "shell":
                    clock = SimpleNamespace(monotonic=lambda: case.clock.elapsed, sleep=case.advance)
                    _ = case.enterContext(patch.object(herdr, "time", clock))
                current = identity if target == "current" else fixture_runtime_id("real-alpha")
                expected = (() if target == "no-row" else
                            (fixture_member("producer", name="alpha", runtime_id=current),))
                if target == "split":
                    case.client.rows.append({"pane_id": "w1:p8", "terminal_id": "other-terminal",
                        "tab_id": "w1:t9", "workspace_id": "w1", "label": "other"})
                elif target == "unrelated-unproved":
                    case.client.rows.append({"pane_id": "w1:p9", "terminal_id": "unknown-terminal",
                        "tab_id": "unknown-tab", "workspace_id": "w1", "label": "unknown"})
                receipt = case.root / "panes/.producer-admission-alpha"
                if target == "unretained-admission" or failure_step:
                    pane_record.save("agents", {})
                if failure_step in ("pane", "stop-progress"):
                    _ = case.client.rows[0].pop("agent_session")
                saved = ({"pane": "w1:p2", "terminal": "w1:p2-terminal"}
                         if target == "unretained-admission" or failure_step else
                         {"pane": "w1:p2"} if target == "pane-admission" else
                         {"session_id": fixture_runtime_id("other-admission"), "pane": "w1:p8"}
                         if target == "other-admission" else
                         {"session_id": fixture_runtime_id("other-admission"), "pane": "w1:p2",
                          "terminal": "w1:p2-terminal"} if target == "foreign-session-on-pane" else
                         {"session_id": identity, "pane": "w1:p2"})
                _ = receipt.write_text(json.dumps(saved))
                transcripts: list[Path] = []
                for account in (".claude3", ".claude4"):
                    folder = case.root / account / "projects/private"
                    folder.mkdir(parents=True)
                    path = folder / f"{identity}.jsonl"
                    _ = path.write_text("retained transcript\n")
                    transcripts.append(path)
                if target == "transcripts-only":
                    (case.root / "sessions/123.json").unlink()
                    case.live.return_value = sessions.SessionNotLive()
                    case.process.return_value = sessions.SessionNotLive()
                    case.client.rows.clear()
                    pane_record.save("agents", {})
                    receipt.unlink()
                _ = shutdown_failures.reserve_notice_key(identity)
                output = io.StringIO()
                with patch.object(pane_reader, "native_process", NATIVE_PROCESS), redirect_stdout(output):
                    if failure_step:
                        unlink = Path.unlink

                        def fail_transcript(path: Path, missing_ok: bool = False) -> None:
                            if path == transcripts[-1]:
                                raise OSError("fixture transcript deletion failure")
                            unlink(path, missing_ok=missing_ok)

                        def fail_stop_progress(path: Path, text: str, *, new_file_mode: int | None = None) -> None:
                            if path.name == f".producer-cleanup-alpha-{identity}" and json.loads(text)["step"] == "admission":
                                raise OSError("fixture stop progress failure")
                            atomic_file.write_text_atomic(path, text, new_file_mode=new_file_mode)

                        with ExitStack() as failure:
                            if failure_step == "transcript":
                                _ = failure.enter_context(patch.object(Path, "unlink", new=fail_transcript))
                            elif failure_step == "shell":
                                _ = failure.enter_context(patch.object(case.client, "pane_activity",
                                                                       return_value=herdr.PaneRunning(("python3",))))
                            elif failure_step == "stop-progress":
                                _ = failure.enter_context(patch.object(shutdown, "write_text_atomic", new=fail_stop_progress))
                            else:
                                _ = failure.enter_context(patch.object(case.client, "close_retained_pane", return_value=False))
                            failed = shutdown.main(["remove-stray", "alpha", identity])
                        self.assertNotEqual(failed, 0)
                        pending = pane_reader.json_object(cast(object, json.loads(
                            (receipt.parent / f".producer-cleanup-alpha-{identity}").read_text())), "pending cleanup")
                        if failure_step == "shell":
                            self.assertEqual(pending["step"], "panes")
                            self.assertEqual(case.client.closed, [])
                            self.assertTrue(all(path.exists() for path in transcripts))
                        self.assertEqual(pending["session"], identity)
                        self.assertEqual(pending["processes"], [{"pid": 123, "started": "generation-1", "kind": "claude"}])
                        self.assertEqual(pending["panes"], [{"pane": "w1:p2", "tab": "w1:t9", "terminal": "w1:p2-terminal"}])
                        self.assertEqual(pending["admission"], saved)
                        self.assertTrue(pending["admission_matches"])
                    with redirect_stderr(io.StringIO()) as errors:
                        status = shutdown.main(["remove-stray", "alpha", identity])
                    if target == "wrapper":
                        self.assertEqual(status, 0, errors.getvalue())
                        self.assertIn(f"{identity}: removed stray", output.getvalue())
                    if failure_step:
                        self.assertIn(f"{identity}: removed stray", output.getvalue())
                    if target != "current":
                        repeated = shutdown.main(["remove-stray", "alpha", identity])
                        self.assertEqual(repeated, 0, output.getvalue())
                if target == "current":
                    self.assertNotEqual(status, 0)
                    self.assertEqual(case.kill.call_args_list, [])
                    self.assertEqual(case.client.closed, [])
                    self.assertEqual([path.read_text() for path in transcripts], ["retained transcript\n"] * 2)
                    self.assertEqual(json.loads(receipt.read_text())["session_id"], identity)
                elif target == "transcripts-only":
                    self.assertEqual(status, 0, output.getvalue())
                    self.assertEqual(case.kill.call_args_list, [])
                    self.assertEqual(case.client.closed, [])
                    self.assertEqual(sessions.transcript_locations(identity), [])
                    self.assertIn(f"{identity}: removed stray", output.getvalue())
                    self.assertIn(f"{identity}: unchanged", output.getvalue())
                else:
                    self.assertEqual(status, 0, output.getvalue())
                    self.assertEqual(case.kill.call_args_list, [call(123, signal.SIGTERM)])
                    self.assertEqual(case.client.closed, ["w1:p2"])
                    self.assertEqual(sessions.transcript_locations(identity), [])
                    if target in ("other-admission", "foreign-session-on-pane"):
                        self.assertEqual(json.loads(receipt.read_text()), saved)
                    else:
                        self.assertEqual(list(receipt.parent.glob(receipt.name)), [])
                    self.assertIn(f"{identity}: unchanged", output.getvalue())
                    if target == "split":
                        self.assertEqual([pane["pane_id"] for pane in case.client.panes()], ["w1:p8"])
                    elif target == "unrelated-unproved":
                        self.assertEqual([pane["pane_id"] for pane in case.client.panes()], ["w1:p9"])
                self.assertEqual(staff.initial_snapshot().rows, expected)
                # A refused removal keeps the record of the failed start.
                self.assertEqual(shutdown_failures.any_active(), target == "current")
                case.doCleanups()

    def test_remove_stray_deletes_only_a_leftover_failed_start_record(self) -> None:
        _ = self.world()
        identity, other = fixture_runtime_id("stray"), fixture_runtime_id("other")
        for session in (identity, other):
            _ = shutdown_failures.reserve_notice_key(session)
        with redirect_stdout(io.StringIO()) as output:
            self.assertEqual(shutdown.remove_stray_producer("alpha", identity), 0)
            self.assertEqual(shutdown.remove_stray_producer("alpha", identity), 0)
        self.assertEqual(output.getvalue().splitlines(),
                         [f"{identity}: removed the record of its failed start", f"{identity}: unchanged"])
        self.assertIsInstance(shutdown_failures.active(other), shutdown_failures.ActiveRestartFailure)
