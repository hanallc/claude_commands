"""Test demotion with private staff files, Git worktrees, and fake launchers."""
from __future__ import annotations

import io
import json
import os
import shutil
import subprocess
import tempfile
import unittest
from collections.abc import Callable, Generator
from contextlib import AbstractContextManager, contextmanager, redirect_stderr, redirect_stdout
from dataclasses import replace
from functools import cached_property
from datetime import datetime
from pathlib import Path
from typing import cast, final, override
from unittest import mock
from uuid import uuid4

from scripts.herdr import foreground_test_support
from scripts.accounts import accounts
from scripts.herdr import pane_reader, herdr
from scripts.lib import build_folders, conf, conf_fixture, main_publish, models_registry, output_sweep_request, registry_rows
from scripts.lib.atomic_file import write_text_atomic
from scripts.lib.git_test_support import fixture_git_environment
from scripts.lib.shell_test_support import fixture_zsh_environment
from scripts.lint.memory_test_support import write_private_build_roots
from scripts.production import add_unit, demote_showrunner as demote, production_lifecycle, promote_showrunner, session_staff, showrunner_parent, showrunners, staff, transfer_unit, unit_config, unit_effort, unit_lookup, update_registration
from scripts.production.production_doc import Production, Refusal, read_production
from scripts.production.production_names import MERGE_CHECKOUT_FIELD
from scripts.production.staff_test_support import StaffTestCase, create_staff_launch_claude_account, fixture_member, fixture_session
from scripts.agents import member_launch, pane_record, remote, shutdown, stop_resume, unit_retirement
from scripts.lib.test_models_registry import unchanged_profile, write_registry


class DemoteShowrunnerTests(StaffTestCase):
    parent_name: str = "cargo-liner"
    child_name: str = "cargo-liner-style"
    child_branch: str = "cargo-liner-style"
    plan_relative: Path = Path("plan.md")
    port: unit_config.AppPort | unit_config.NoAppPort = unit_config.NoAppPort()
    style: bool = True
    unit_type: staff.UnitType = "direct"
    checkout: Path = Path()
    child_tree: Path = Path()
    doc: Path = Path()
    child_doc: Path = Path()
    plan: Path = Path()
    events: list[str] = []
    def __init__(self, methodName: str = "runTest") -> None:
        super().__init__(methodName)
        self.detach: mock.Mock = mock.Mock()
        self.timer: mock.Mock = mock.Mock()
        self.stop: mock.Mock = mock.Mock()
        self.start: mock.Mock = mock.Mock()
        self.place: mock.Mock = mock.Mock()
        self.account: mock.Mock = mock.Mock()
        self.observed: mock.Mock = mock.Mock()

    @cached_property
    def parent(self) -> staff.StaffRow:
        return fixture_member("showrunner", name=self.parent_name, doc=staff.LiveDoc(remote.local_machine(), self.doc))

    @cached_property
    def child(self) -> staff.StaffRow:
        row = fixture_member("showrunner", name=self.child_name, parent=self.parent.id,
                             doc=staff.LiveDoc(remote.local_machine(), self.child_doc),
                             showrunner_log=staff.ShowrunnerLog(Path("child.log")))
        return staff.set_home(row.id, staff.SessionHome(self.root / "showrunner-account"))

    @cached_property
    def worker(self) -> staff.StaffRow:
        name = f"{self.child_name}-impl" if self.child.kind == "test_showrunner" else "impl"
        return fixture_member(staff.admission_kind("worker", name), name=name, parent=self.child.id)

    @cached_property
    def claude(self) -> unit_lookup.LiveClaude:
        return unit_lookup.LiveClaude("child-session", self.child.current_session, "fixture.sock", 4242)

    @cached_property
    def marked(self) -> unit_lookup.LabeledSession:
        return unit_lookup.LabeledSession(self.child_name, self.claude, herdr.HerdrPlace("fixture", "w1:p1"),
                                          identity=unit_lookup.LiveSession(self.claude.session_id))

    @override
    def setUp(self) -> None:
        from scripts.accounts.test_role_map import set_fixture_test_route
        from scripts.production.staff_test_support import private_publication_peer

        super().setUp()
        _ = self.enterContext(private_publication_peer(self.root))
        # The fixture files live in a temporary folder; no test reads their durability on disk.
        _ = self.enterContext(mock.patch.object(os, "fsync", return_value=None))
        home = self.root / "home"
        _ = cast(object, self.enterContext(mock.patch.dict(os.environ, {
            **fixture_git_environment(self.root), "GIT_CONFIG_SYSTEM": os.devnull,
            "HOME": str(home), "AGENT_NOTES_DIR": str(home / "launch-notes"),
        }, clear=True)))
        create_staff_launch_claude_account("claude2", "showrunner-fixture@example.invalid")
        set_fixture_test_route(home, claude="claude2", codex="codex1")
        self.checkout = self.root / "parent"
        self.checkout.mkdir()
        self.child_tree = self.root / self.child_branch
        self.doc = self.checkout / "production.md"
        self.child_doc = self.checkout / "child.md"
        self.plan = self.checkout / self.plan_relative
        self.plan.parent.mkdir(parents=True, exist_ok=True)
        for args in (("init", "-q", "-b", "main"), ("config", "user.email", "test@example.invalid"),
                     ("config", "user.name", "test"), ("config", "commit.gpgsign", "false")):
            _ = self.git(*args)
        for path, text in ((self.doc, self.document()),
                           (self.child_doc, self.document(self.child_branch) +
                            ("- **Kind:** style\n" if self.style else "")), (self.plan, "# Unit plan\n")):
            write_text_atomic(path, text)
        _ = self.git("add", ".")
        _ = self.git("commit", "-q", "-m", "fixture")
        _ = self.git("worktree", "add", "-q", "-b", self.child_branch, str(self.child_tree))
        self.plan = self.child_tree / self.plan_relative
        self.child_doc = self.child_tree / "child.md"
        _ = self.git("init", "--bare", "-q", str(self.root / "origin.git"))
        _ = self.git("remote", "add", "origin", str(self.root / "origin.git"))
        _ = self.worker
        fixture_session(self.child.current_session, staff.ClaudeBackend())
        self.events = []
        _ = cast(object, self.enterContext(mock.patch.dict(os.environ, {"SHOWRUNNER_STATE_DIR": str(self.root / "state"),
            "NOTIFIER_STATE_DIR": str(self.root / "notifier"), **fixture_zsh_environment()})))
        _ = self.enterContext(mock.patch.object(herdr, "reboot_lock_path", return_value=self.root / "reboot.lock"))
        _ = self.enterContext(mock.patch.object(update_registration, "local_machine", side_effect=lambda: remote.local_machine()))
        self.observed = self.enterContext(mock.patch.object(unit_lookup, "observed_session_labels", side_effect=self.session_labels))
        _ = self.enterContext(mock.patch.object(promote_showrunner, "_session_status", return_value="idle"))
        _ = staff.set_run(self.parent.id, staff.OpenRun(self.root / "parent-run"))
        _ = self.enterContext(mock.patch.object(promote_showrunner, "read_place", return_value="fixture pane"))
        _ = self.enterContext(mock.patch.object(unit_effort, "verdict", return_value=unit_effort.Ready()))
        self.detach = self.enterContext(mock.patch.object(showrunners, "main", side_effect=self.detach_child))
        self.timer = self.enterContext(mock.patch.object(update_registration, "notifier", side_effect=self.timer_action))
        self.stop = self.enterContext(mock.patch.object(promote_showrunner, "stop_director", side_effect=self.stop_child))
        self.start = self.enterContext(mock.patch.object(add_unit, "main", side_effect=self.start_unit))
        self.place = self.enterContext(mock.patch.object(transfer_unit, "place_unit", side_effect=self.place_unit))
        self.account = self.enterContext(mock.patch.object(accounts, "account_for_group_launch",
                           return_value=accounts.NamedAccount("claude2", self.root / "units-account")))
        _ = self.enterContext(mock.patch.object(pane_record, "publication_for_session", return_value=None))
        _ = self.enterContext(mock.patch.object(update_registration.QuestionStaff, "read", side_effect=self.question_staff))

    @staticmethod
    def document(branch: str = "main") -> str:
        return f"# Production\n\n> **Status: PRODUCTION — running.**\n\n- **Merge branch:** {branch}\n"

    def git(self, *args: str) -> str:
        return subprocess.run(["git", "-C", str(self.checkout), *args], capture_output=True, text=True, check=True).stdout.strip()

    def session_labels(self, *, record: staff.StaffSnapshot) -> session_staff.SessionLabelObservations:
        row = record.by_id(self.child.id)
        return session_staff.SessionLabelObservations((self.marked,) if row is not None and row.kind in ("showrunner", "test_showrunner") else ())

    def retired_unit(self, name: str, branch: str) -> staff.StaffRow:
        tree = self.root / name
        _ = self.git("worktree", "add", "-q", "--detach", str(tree), self.child_branch)
        row = fixture_member("unit", name=name, parent=self.child.id,
                             worktree=staff.PresentWorktree(remote.local_machine(), tree))
        _ = unit_config.write(tree, unit_config.UnitConfig(unit_config.PlanFile(Path("old.md")), unit_config.AppPort(9000), ()))
        _ = unit_config.park(row.id, tree, unit_config.RetiredSession("2026-11-09", row.current_session))
        _ = self.git("worktree", "remove", "--force", str(tree))
        return staff.set_worktree(row.id, staff.RemovedWorktree(remote.local_machine(), tree, staff.ParkedBranch(branch)), expected=row.worktree)

    def question_staff(self) -> update_registration.QuestionStaff:
        return update_registration.QuestionStaff.for_record(staff.snapshot(), session_staff.MemberSources(()))

    def detach_child(self, args: list[str]) -> int:
        self.assertEqual(args, ["detach", self.child_name])
        self.events.append("detach")
        _ = staff.move(self.child.id, staff.STAFF_ROOT)
        return 0

    def timer_action(self, args: list[str]) -> str:
        self.assertIn(args, (["stop", f"showrunner-{self.child.id}"],
                             ["remove", f"showrunner-{self.child.id}"]))
        if args[0] == "stop":
            self.events.append("timer")
        return ""

    def stop_child(self, name: str, marked: unit_lookup.LabeledSession, claude: unit_lookup.LiveClaude) -> bool:
        self.assertEqual((name, marked, claude), (self.child_name, self.marked, self.claude))
        self.events.append("stop")
        return True

    def start_unit(self, args: list[str]) -> int:
        self.events.append("start")
        self.assertEqual(args, ["--production", self.parent_name, self.child_name, str(self.plan_relative),
                               "--unit-type", self.unit_type,
                               "--resume", self.child.current_session, "--cwd", str(self.child_tree),
                               "--config-dir", str(self.root / "units-account"),
                               *(["--port", str(self.port.number)] if isinstance(self.port, unit_config.AppPort) else [])])
        self.assertEqual(staff.by_id(self.child.id), replace(self.child, kind="test_unit" if self.child.kind == "test_showrunner" else "unit",
                         parent=staff.ReportsTo(self.parent.id),
                         unit_type=staff.UnitDetails(self.unit_type),
                         showrunner_log=staff.SHOWRUNNER_LOG_UNFILLED,
                         doc=staff.DOC_UNFILLED, worktree=staff.PresentWorktree(remote.local_machine(), self.child_tree)))
        config = unit_config.read(self.child_tree)
        assert isinstance(config, unit_config.UnitConfig)
        self.assertEqual(config.plan, unit_config.PlanFile(self.plan_relative))
        self.assertEqual(config.port, self.port)
        self.assertEqual(self.git("-C", str(self.child_tree), "branch", "--show-current"), self.child_branch)
        return 0

    def place_unit(self, source: str, request: transfer_unit.UnitTransfer) -> None:
        self.events.append("place")
        self.assertEqual((source, request.member.id, request.parent.id), (self.child_name, self.child.id, self.parent.id))

    def run_command(self, *extra: str) -> tuple[int, str, str]:
        with redirect_stdout(io.StringIO()) as output, redirect_stderr(io.StringIO()) as errors:
            result = demote.main([self.child_name, "--plan", str(self.plan),
                                  *(["--port", str(self.port.number)] if isinstance(self.port, unit_config.AppPort) else []), *extra])
        return result, output.getvalue(), errors.getvalue()

    def journal(self) -> Path:
        return demote.record_path(read_production(self.parent), self.child_name)

    def save_open_promotion(self, worktree: Path) -> Path:
        path = promote_showrunner.promotion_record(read_production(self.parent), "former-name")
        path.parent.mkdir()
        write_text_atomic(path, json.dumps({
            "unit": "former-name", "session_id": self.child.current_session, "session": "fixture", "pane": "w1:p1",
            "socket": "fixture.sock", "pid": "4242", "worktree": str(worktree), "unit_type": "merge"}))
        return path

    def assert_no_actions(self, before: bytes) -> None:
        self.assertEqual(self.events, [])
        self.account.assert_not_called()
        self.assertEqual(self.staff_file.read_bytes(), before)
        self.assertFalse(self.journal().exists())

    def cleanup_files(self) -> tuple[Path, ...]:
        state = self.root / "state"
        files = (state / "counts" / self.child.id,
                 state / "outstanding" / f"{self.child.id}.json",
                 state / "outstanding" / f"{self.child.id}.history.jsonl",
                 state / self.child.id / "history.txt",
                 state / "counts" / self.parent.id)
        for path in files:
            write_text_atomic(path, "retained fixture content\n")
        write_text_atomic(files[1], "[]\n")
        update_registration.write_open_entries(read_production(self.child), [
            {"since": "2026-11-09T10:01", "text": "Keep this reminder"}], self.question_staff())
        return files

    def fixture_notifier(self, args: list[str]) -> str:
        result = subprocess.run(["zsh", str(Path(__file__).parents[1] / "message/notifier.sh"), *args],
                                capture_output=True, text=True, check=True)
        return result.stdout

    def agents_demote(self, *flags: str) -> tuple[int, str, str]:
        with redirect_stdout(io.StringIO()) as output, redirect_stderr(io.StringIO()) as errors:
            code = shutdown.main(["demote", self.child_name, *flags])
        return code, output.getvalue(), errors.getvalue()

    def test_agents_demote_recovers_the_detached_and_converted_child(self) -> None:
        _ = unit_config.write(self.child_tree, unit_config.UnitConfig(unit_config.PlanFile(self.plan_relative), self.port, ()))
        self.stop.side_effect = None
        self.stop.return_value = False
        code, _, err = self.agents_demote()
        self.assertEqual(code, 1, err)
        self.assertIn("stop is not proved", err)

        def stop_saved_child(name: str, marked: unit_lookup.LabeledSession, claude: unit_lookup.LiveClaude) -> bool:
            saved = unit_lookup.LabeledSession(self.child_name, self.claude, self.marked.place)
            self.assertEqual((name, marked, claude), (self.child_name, saved, self.claude))
            self.events.append("stop")
            return True

        self.stop.side_effect = stop_saved_child
        self.start.side_effect = None
        self.start.return_value = 2
        code, _, err = self.agents_demote()
        self.assertEqual(code, 1, err)
        self.assertIn(demote.restore_line(self.journal()), err)
        self.start.side_effect = self.start_unit
        code, out, err = self.agents_demote()
        self.assertEqual(code, 0, out + err)
        self.assertFalse(self.journal().exists())
        self.assertEqual(self.events, ["detach", "timer", "stop", "start", "place"])
        row = staff.by_id(self.child.id)
        assert row is not None
        self.assertEqual((row.kind, row.parent, row.current_session),
                         ("unit", staff.ReportsTo(self.parent.id), self.child.current_session))

    def test_agents_demote_brings_back_a_unit_whose_promotion_did_not_start(self) -> None:
        self.unit_type = "merge"
        _ = unit_config.write(self.child_tree, unit_config.UnitConfig(unit_config.PlanFile(self.plan_relative), self.port, ()))
        self.observed.side_effect = None
        self.observed.return_value = session_staff.SessionLabelObservations(())
        code, _, err = self.agents_demote()
        self.assertEqual(code, 2, err)
        self.assertIn("cannot read the live pane", err)

        promotion = self.save_open_promotion(self.child_tree)
        showrunner_parent.save_notice(self.child_name, showrunner_parent.PendingParentNotice("attach", self.parent_name))

        def detach(args: list[str]) -> int:
            self.assertEqual(args, ["detach", self.child_name])
            with mock.patch.object(showrunners, "tell_others", return_value=showrunners.NoticeDelivery((), ())):
                showrunner_parent.detach_parent(self.child_name)
            self.events.append("detach")
            return 0

        def stop(name: str, _marked: unit_lookup.LabeledSession, claude: unit_lookup.LiveClaude) -> bool:
            self.assertEqual((name, claude.session_id), (self.child_name, self.child.current_session))
            self.events.append("stop")
            return True

        self.detach.side_effect, self.stop.side_effect = detach, stop
        self.start.side_effect = None
        self.start.return_value = 2
        code, _, err = self.agents_demote()
        self.assertEqual(code, 1, err)
        self.assertTrue(promotion.exists())
        self.start.side_effect = self.start_unit
        code, out, err = self.agents_demote()
        self.assertEqual(code, 0, out + err)
        self.assertEqual(self.events, ["detach", "timer", "stop", "start", "place"])
        self.assertFalse(promotion.exists())
        self.assertFalse(self.journal().exists())

    def test_demotion_from_an_open_promotion_keeps_another_unit_worktree_and_branch(self) -> None:
        self.unit_type = "merge"
        merge_tree, merge_branch = self.child_tree, self.child_branch
        self.child_tree, self.child_branch = self.root / "unit-tree", "unit-branch"
        _ = self.git("worktree", "add", "-q", "-b", self.child_branch, str(self.child_tree), merge_branch)
        _ = unit_config.write(self.child_tree, unit_config.UnitConfig(unit_config.PlanFile(self.plan_relative), self.port, ()))
        self.assertEqual(read_production(self.child).checkout, merge_tree)
        promotion = self.save_open_promotion(self.child_tree)
        self.observed.side_effect = None
        self.observed.return_value = session_staff.SessionLabelObservations(())
        self.stop.side_effect = None
        self.stop.return_value = True
        code, out, err = self.agents_demote()
        self.assertEqual(code, 0, out + err)
        self.assertEqual(self.events, ["detach", "timer", "start", "place"])
        self.stop.assert_called_once()
        self.assertFalse(promotion.exists())
        row = staff.by_id(self.child.id)
        assert row is not None
        self.assertEqual(row.worktree, staff.PresentWorktree(remote.local_machine(), self.child_tree))
        self.assertEqual([self.git("-C", str(tree), "branch", "--show-current") for tree in (self.child_tree, merge_tree)],
                         [self.child_branch, merge_branch])

    def test_agents_demotion_preview_keeps_a_finished_journal(self) -> None:
        journal = self.journal()
        demote.save(journal, {"source": self.child.to_json()}, demote.Step.PLACED)
        before = self.staff_state(), journal.read_bytes(), self.git("show-ref"), self.child_doc.read_bytes()
        code, out, err = self.agents_demote("--plan", str(self.plan_relative), "--port", "8124", "--unit-type", "style", "--dry-run")
        self.assertEqual(code, 0, err)
        self.assertEqual(out, f"Showrunner {self.child_name}, parent {self.parent_name}, unit type style\n"
                         + f"Plan {self.plan}, port 8124\nBranch {self.child_branch}, worktree {self.child_tree}\n")
        self.assertEqual((self.staff_state(), journal.read_bytes(), self.git("show-ref"), self.child_doc.read_bytes()), before)
        self.assertFalse((self.root / "reboot.lock").exists())
        self.assertEqual(self.events, [])

    def test_agents_demotion_publication_retry_works_in_a_terminal(self) -> None:
        _ = unit_config.write(self.child_tree, unit_config.UnitConfig(unit_config.PlanFile(self.plan_relative), self.port, ()))
        with mock.patch.object(add_unit, "commit_paths", side_effect=main_publish.Refusal("push failed")):
            code, _, err = self.agents_demote("--plan", str(self.plan_relative), "--unit-type", "direct")
        self.assertEqual(code, 2, err)
        self.assertIn("agents demote: Cannot publish to origin/main: push failed", err)
        self.assertIn(f"agents demote {self.child_name} --plan {self.plan_relative} --unit-type direct", err.splitlines())
        self.assertTrue(self.journal().exists())

    def test_finish_demotion_publishes_the_changed_document_on_main(self) -> None:
        child = replace(read_production(self.child), checkout=self.checkout, merge_branch="main",
                        doc=self.checkout / "child.md")
        write_text_atomic(child.doc, self.document())
        _ = self.git("commit", "-am", "Use main for the child")
        _ = self.git("push", "origin", "main")
        base = self.git("rev-parse", "main")
        with mock.patch.object(output_sweep_request, "submit_merged_worktree_sweep"):
            demote.finish_demotion(child, read_production(self.parent), self.plan_relative)
        tip = self.git("-C", str(self.root / "origin.git"), "rev-parse", "main")
        self.assertEqual(self.git("rev-parse", "main"), tip)
        self.assertEqual(self.git("diff", "--name-only", base, tip), "child.md")
        self.assertIn("> **Status: ended", self.git("show", f"{tip}:child.md"))
        self.assertEqual(self.git("status", "--porcelain", "--", "child.md"), "")

    def test_completed_demotion_removes_only_its_schedule_and_ends_the_old_document(self) -> None:
        files = self.cleanup_files()
        self.timer.side_effect = self.fixture_notifier
        for row in (self.child, self.parent):
            _ = self.fixture_notifier(["new", f"showrunner-{row.id}", "--every", "15",
                                      "--to", f"session:{row.current_session}", "--command", "fixture"])
        other_doc = self.checkout / "other-production.md"
        write_text_atomic(other_doc, self.document())
        other = self.root / "notifier" / f"showrunner-{self.parent.id}"
        unchanged = {path: path.read_bytes() for path in (*files[1:], other_doc, *other.iterdir())}
        before = int(self.git("-C", str(self.child_tree), "rev-list", "--count", "HEAD"))
        code, _, errors = self.run_command()
        self.assertEqual(code, 0, errors)
        self.assertFalse((self.root / "notifier" / f"showrunner-{self.child.id}").exists())
        for path in files[:1]:
            self.assertFalse(path.exists(), str(path))
        for path, content in unchanged.items():
            self.assertEqual(path.read_bytes(), content)
        text = self.child_doc.read_text()
        stamp = datetime.now(read_production(self.parent).zone).date().isoformat()
        self.assertIn(f"> **Status: ended {stamp}.**", text)
        self.assertIn(f"The user demoted this production to the one unit {self.child_name} under {self.parent_name}.", text)
        self.assertIn(f"That unit's plan is `{self.plan_relative}`.", text)
        self.assertIn("This doc is a record and no session reads it as live state.", text)
        self.assertEqual(int(self.git("-C", str(self.child_tree), "rev-list", "--count", "HEAD")), before + 1)
        self.assertEqual(self.git("-C", str(self.child_tree), "diff-tree", "--no-commit-id", "--name-only", "-r", "HEAD"), "child.md")
        self.assertEqual(self.git("-C", str(self.child_tree), "branch", "--show-current"), self.child_branch)

    def test_pending_demotion_keeps_its_registration_and_restore_leaves_it_stopped(self) -> None:
        files = self.cleanup_files()
        self.timer.side_effect = self.fixture_notifier
        _ = self.fixture_notifier(["new", f"showrunner-{self.child.id}", "--every", "15",
                                  "--to", f"session:{self.child.current_session}", "--command", "fixture"])
        write_text_atomic(self.child_doc, self.child_doc.read_text() + "- **Updates:** every 15 minutes\n")
        _ = self.git("-C", str(self.child_tree), "add", "--", "child.md")
        _ = self.git("-C", str(self.child_tree), "commit", "-q", "-m", "schedule fixture updates")
        self.start.side_effect = None
        self.start.return_value = 2
        self.assertEqual(self.run_command()[0], 1)
        instance = self.root / "notifier" / f"showrunner-{self.child.id}"
        self.assertIn("ENABLED=0", (instance / "state").read_text())
        self.assertTrue(all(path.exists() for path in files))
        self.assertNotIn("> **Status: ended", self.child_doc.read_text())
        with (mock.patch.object(stop_resume, "stop", return_value=stop_resume.NotRunning(self.child.current_session)),
              mock.patch.object(herdr, "shared_session", return_value="fixture"),
              mock.patch.object(herdr, "launch_agent", return_value=herdr.AgentLaunched("w1:p2", herdr.PromptSubmissionNotRequired()))):
            self.assertEqual(demote.restore(self.journal()), 0)
        self.assertIn("ENABLED=0", (instance / "state").read_text())
        self.start.side_effect = self.start_unit
        self.assertEqual(self.run_command()[0], 0)
        self.assertFalse(instance.exists())

    def test_failed_document_commit_keeps_the_notifier_available_for_restore(self) -> None:
        files = self.cleanup_files()
        self.timer.side_effect = self.fixture_notifier
        _ = self.fixture_notifier(["new", f"showrunner-{self.child.id}", "--every", "15",
                                  "--to", f"session:{self.child.current_session}", "--command", "fixture"])
        write_text_atomic(self.child_doc, self.child_doc.read_text() + "- **Updates:** every 15 minutes\n")
        _ = self.git("-C", str(self.child_tree), "add", "--", "child.md")
        _ = self.git("-C", str(self.child_tree), "commit", "-q", "-m", "schedule fixture updates")
        commit_paths = add_unit.commit_paths
        def fail_document(production: Production, paths: list[Path], message: str) -> bool:
            if production.owner.id == self.child.id:
                raise OSError("fixture commit failed")
            return commit_paths(production, paths, message)
        with mock.patch.object(add_unit, "commit_paths", side_effect=fail_document):
            self.assertEqual(self.run_command()[0], 1)
        self.assertEqual(json.loads(self.journal().read_text())["step"], demote.Step.PLACED)
        instance = self.root / "notifier" / f"showrunner-{self.child.id}"
        self.assertTrue(instance.is_dir())
        self.assertIn("ENABLED=0", (instance / "state").read_text())
        self.assertTrue(all(path.exists() for path in files))
        with (mock.patch.object(stop_resume, "stop", return_value=stop_resume.NotRunning(self.child.current_session)),
              mock.patch.object(herdr, "shared_session", return_value="fixture"),
              mock.patch.object(herdr, "launch_agent", return_value=herdr.AgentLaunched("w1:p2", herdr.PromptSubmissionNotRequired()))):
            self.assertEqual(demote.restore(self.journal()), 0)
        self.assertIn("ENABLED=0", (instance / "state").read_text())
        self.assertEqual(staff.by_id(self.child.id), self.child)
        self.assertTrue(all(path.exists() for path in files))

    def test_cleanup_retries_after_placement_and_changes_nothing_when_repeated(self) -> None:
        files = self.cleanup_files()
        self.timer.side_effect = self.fixture_notifier
        _ = self.fixture_notifier(["new", f"showrunner-{self.child.id}", "--every", "15",
                                  "--to", f"session:{self.child.current_session}", "--command", "fixture"])
        commit_paths = add_unit.commit_paths
        failed_commit = False
        def commit_document(production: Production, paths: list[Path], message: str) -> bool:
            nonlocal failed_commit
            if production.owner.id == self.child.id and not failed_commit:
                failed_commit = True
                raise OSError("fixture commit failed")
            return commit_paths(production, paths, message)
        with mock.patch.object(add_unit, "commit_paths", side_effect=commit_document):
            # Fail after placement, before the final document commit.
            notifier = self.fixture_notifier
            def fail_remove(args: list[str]) -> str:
                if args[0] == "remove":
                    raise update_registration.RegistrationFailure("notifier", "fixture remove failed")
                return notifier(args)
            self.timer.side_effect = fail_remove
            self.assertEqual(self.run_command()[0], 1)
            self.assertEqual(json.loads(self.journal().read_text())["step"], demote.Step.PLACED)
            self.assertTrue((self.root / "notifier" / f"showrunner-{self.child.id}").is_dir())
            self.assertTrue(all(path.exists() for path in files))
            self.assertEqual(self.run_command()[0], 1)
            self.assertEqual(json.loads(self.journal().read_text())["step"], demote.Step.PLACED)
            self.assertIn("> **Status: ended", self.child_doc.read_text())
            self.timer.side_effect = notifier
            self.assertEqual(self.run_command()[0], 0)
            self.assertEqual(self.git("-C", str(self.child_tree), "status", "--porcelain", "--", "child.md"), "")
            head = self.git("-C", str(self.child_tree), "rev-parse", "HEAD")
            document = self.child_doc.read_bytes()
            demote.finish_demotion(read_production(self.child), read_production(self.parent), self.plan_relative)
            self.assertEqual(self.git("-C", str(self.child_tree), "rev-parse", "HEAD"), head)
            self.assertEqual(self.child_doc.read_bytes(), document)
        self.start.assert_called_once()
        self.place.assert_called_once()
        self.assertTrue(all(path.exists() for path in files[1:]))

    def test_name_only_uses_the_child_plan_and_keeps_explicit_values(self) -> None:
        original_doc = self.child_doc
        for source in ("configuration", "production document"):
            if source == "configuration":
                _ = unit_config.write(self.child_tree, unit_config.UnitConfig(
                    unit_config.PlanFile(self.plan_relative), self.port, ()))
                expected = self.plan
            else:
                (self.child_tree / ".unit.toml").unlink()
                self.child_doc = self.child_tree / "child.md"
                _ = staff.set_doc(self.child.id, staff.LiveDoc(remote.local_machine(), self.child_doc))
                expected = self.child_doc
            for flags in ((), ("--plan", str(self.plan), "--port", "8124")):
                requests: list[demote.Demotion] = []
                checked = demote.checked
                def capture(parent: Production, name: str, plan: Path | unit_config.PlanDefault,
                            record: staff.StaffSnapshot, port: unit_config.AppPort | unit_config.NoAppPort,
                            unit_type: staff.UnitType = "direct") -> demote.Demotion:
                    request = checked(parent, name, plan, record, port, unit_type)
                    requests.append(request)
                    return request
                with (self.subTest(source=source, flags=flags),
                      mock.patch.object(demote, "checked", side_effect=capture),
                      redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()) as errors):
                    code = demote.main([self.child_name, "--dry-run", *flags])
                    self.assertEqual(code, 0, errors.getvalue())
                    self.assertEqual(requests[0].plan, self.plan if flags else expected)
                    self.assertEqual(requests[0].port, unit_config.AppPort(8124) if flags else
                                     self.port if source == "configuration" else unit_config.NoAppPort())
        self.child_doc = original_doc
        _ = staff.set_doc(self.child.id, staff.LiveDoc(remote.local_machine(), original_doc))
        _ = unit_config.write(self.child_tree, unit_config.UnitConfig(
            unit_config.PlanFile(self.plan_relative), self.port, ()))
        with redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()) as errors:
            code = demote.main([self.child_name])
        self.assertEqual(code, 0, errors.getvalue())
        self.assertEqual(self.events, ["detach", "timer", "stop", "start", "place"])

    def test_name_only_without_a_plan_reports_one_refusal_line(self) -> None:
        self.child_doc = self.checkout / "child-production-live.md"
        write_text_atomic(self.child_doc,
                          self.document(self.child_branch) + f"- **{MERGE_CHECKOUT_FIELD}:** {self.child_tree}\n")
        with (self.checkout / ".git/info/exclude").open("a", encoding="utf-8") as excluded:
            _ = excluded.write(f"\n/{self.child_doc.name}\n")
        _ = staff.set_doc(self.child.id, staff.LiveDoc(remote.local_machine(), self.child_doc))
        with redirect_stderr(io.StringIO()) as errors:
            code = demote.main([self.child_name, "--dry-run"])
        self.assertEqual(code, 2)
        self.assertEqual(len(errors.getvalue().splitlines()), 1)
        self.assertIn("plan", errors.getvalue())
        self.assertIn(str(self.child_doc), errors.getvalue())
        self.assertEqual(self.events, [])

    def test_dry_run_stops_nothing_and_writes_nothing(self) -> None:
        before = self.staff_file.read_bytes()
        _ = self.git("rm", str(self.plan_relative))
        _ = self.git("commit", "-q", "-m", "keep the unit plan on the child branch")
        for current_has_plan in (True, False):
            if not current_has_plan:
                _ = self.git("-C", str(self.child_tree), "switch", "-c", "without-plan")
                _ = self.git("-C", str(self.child_tree), "rm", "--", str(self.plan_relative))
                _ = self.git("-C", str(self.child_tree), "commit", "-q", "-m", "remove the plan from the current branch")
                write_text_atomic(self.plan, "# Plan kept only in the checkout\n")
            for plan in (self.plan, self.plan_relative):
                with self.subTest(current_has_plan=current_has_plan, plan=plan):
                    self.assertEqual(self.run_command("--dry-run", "--plan", str(plan))[0], 0)
                    self.assert_no_actions(before)

    def test_refuses_a_child_without_a_parent_showrunner(self) -> None:
        _ = staff.move(self.child.id, staff.STAFF_ROOT)
        before = self.staff_file.read_bytes()
        code, _, errors = self.run_command()
        self.assertEqual(code, 2)
        self.assertIn("has no parent showrunner", errors)
        self.assert_no_actions(before)
        parent = read_production(self.parent.name, record=staff.snapshot())
        with self.assertRaisesRegex(Refusal, f"^{self.child.name} is not attached to {self.parent.name}$"):
            _ = demote.checked(parent, self.child.name, self.plan, staff.snapshot(), unit_config.NoAppPort())

    def test_refuses_a_dirty_child_worktree(self) -> None:
        write_text_atomic(self.child_tree / "dirty.md", "unfinished\n")
        before = self.staff_file.read_bytes()
        self.assertEqual(self.run_command()[0], 2)
        self.assert_no_actions(before)
        for plan in (self.plan, self.child_tree / "untracked-plan.md"):
            with self.subTest(plan=plan):
                write_text_atomic(plan, "changed plan\n")
                code, _, errors = self.run_command("--dry-run", "--plan", str(plan))
                self.assertEqual(code, 2, errors)
                self.assertIn("has uncommitted work; it checkpoints first", errors)
                self.assert_no_actions(before)

    def test_refuses_a_child_with_an_open_run(self) -> None:
        _ = staff.set_run(self.child.id, staff.OpenRun(self.root / "child-run"))
        before = self.staff_file.read_bytes()
        for flags in ((), ("--dry-run",)):
            with self.subTest(flags=flags):
                code, _, errors = self.run_command(*flags)
                self.assertEqual(code, 2)
                self.assertIn("has a /unit:direct run open", errors)
                self.assert_no_actions(before)

    def test_refuses_busy_forms_prompts_and_drafts(self) -> None:
        before = self.staff_file.read_bytes()
        with mock.patch.object(promote_showrunner, "_session_status", return_value="busy"):
            self.assertEqual(self.run_command()[0], 2)
        for reason in ("form", "prompt", "draft"):
            with self.subTest(reason=reason), mock.patch.object(unit_effort, "verdict", return_value=unit_effort.Skipped(reason)):
                self.assertEqual(self.run_command()[0], 2)
        self.assert_no_actions(before)

    def test_accepts_existing_plans_without_a_merge_branch_commit(self) -> None:
        before = self.staff_file.read_bytes()
        original = self.plan.read_text()
        untracked = self.child_tree / "untracked-plan.md"
        ignored = self.child_tree / "ignored-plan.md"
        exclude = Path(self.git("rev-parse", "--git-path", "info/exclude"))
        if not exclude.is_absolute():
            exclude = self.checkout / exclude
        write_text_atomic(exclude, exclude.read_text() + "\nignored-plan.md\n")
        missing = self.child_tree / "missing-plan.md"
        for plan in (self.plan, untracked, self.checkout / self.plan_relative,
                     self.child_tree / ".." / "parent" / self.plan_relative, ignored, missing):
            with self.subTest(plan=plan):
                if plan in (self.plan, untracked, ignored):
                    write_text_atomic(plan, "changed\n")
                try:
                    accepted = plan in (self.plan, untracked, ignored)
                    for flags in (("--dry-run",),) if accepted else ((), ("--dry-run",)):
                        with self.subTest(flags=flags):
                            code, _, errors = self.run_command(*flags, "--plan", str(plan))
                            self.assertEqual(code, 0 if accepted else 2, errors)
                            if accepted:
                                self.assertEqual(errors, "")
                            elif plan == missing:
                                self.assertEqual(errors,
                                    f"agents demote: plan {missing.name} is missing in {self.child_tree}\n")
                            else:
                                self.assertIn("plan must be inside the child checkout", errors)
                            self.assert_no_actions(before)
                finally:
                    if plan == self.plan:
                        write_text_atomic(self.plan, original)
                    elif plan in (untracked, ignored):
                        plan.unlink()

        self.plan = untracked
        self.plan_relative = untracked.relative_to(self.child_tree)
        content = "# Untracked plan kept during demotion\n"
        write_text_atomic(untracked, content)

        def launch_with_plan(args: list[str]) -> int:
            self.assertTrue(untracked.is_file())
            self.assertEqual(untracked.read_text(), content)
            self.assertEqual(args[3], str(self.plan_relative))
            return self.start_unit(args)

        self.start.side_effect = launch_with_plan
        with self.subTest(plan=untracked, full_demote=True):
            code, _, errors = self.run_command()
            self.assertEqual(code, 0, errors)
            self.start.assert_called_once()
            self.assertEqual(self.git("-C", str(self.child_tree), "branch", "--show-current"), self.child_branch)
            self.assertTrue(untracked.is_file())
            self.assertEqual(untracked.read_text(), content)
            self.assertEqual(self.events, ["detach", "timer", "stop", "start", "place"])
            self.assertFalse(self.journal().exists())

    def test_refuses_live_units_and_accepts_retired_units(self) -> None:
        rows = [fixture_member("unit", name=name, parent=self.child.id) for name in ("alpha", "beta")]
        before = self.staff_file.read_bytes()
        code, _, errors = self.run_command("--dry-run")
        self.assertEqual(code, 2, errors)
        for row in rows:
            self.assertIn(row.name, errors)
        self.assert_no_actions(before)
        for row in rows:
            _ = self.retired_unit(row.name, "missing-" + row.name)
        before = self.staff_file.read_bytes()
        code, _, errors = self.run_command("--dry-run")
        self.assertEqual(code, 0, errors)
        self.assert_no_actions(before)
        merged = self.retired_unit("merged", self.child_branch)
        before = self.staff_file.read_bytes()
        code, _, errors = self.run_command("--dry-run")
        self.assertEqual(code, 0, errors)
        self.assertEqual(errors, "")
        self.assertEqual(staff.by_id(merged.id), merged)
        self.assert_no_actions(before)

    def test_refuses_unmerged_branches_and_accepts_merged_or_missing_branches(self) -> None:
        _ = self.enterContext(mock.patch.object(production_lifecycle, "local_machine", return_value=remote.local_machine()))
        commit = self.git("commit-tree", "HEAD^{tree}", "-p", "HEAD", "-m", "unmerged work")
        for name in ("handoff-a", "handoff-b"):
            _ = self.git("branch", name, commit)
            row = self.retired_unit(name, name)
            path = production_lifecycle.wrap_branch_path(row)
            path.parent.mkdir(parents=True, exist_ok=True)
            _ = path.write_text(json.dumps({**production_lifecycle.wrap_branch_facts(row), "branch": "absent"}))
        journal = unit_retirement.retirement_journal(row)
        journal.parent.mkdir(parents=True, exist_ok=True)
        _ = journal.write_text(json.dumps({
            "session": row.current_session, "worktree": str(self.root / row.name),
            "checkout": str(self.checkout), "branch": "journal-work", "pane_id": "", "pane_session": "",
        }))
        _ = self.git("branch", "journal-work", commit)
        before = self.staff_file.read_bytes()
        for on_origin in (False, True):
            with self.subTest(remote=on_origin):
                if on_origin:
                    _ = self.git("push", "origin", "handoff-a", "handoff-b")
                    for name in ("handoff-a", "handoff-b"):
                        _ = self.git("branch", "-D", name)
                code, _, errors = self.run_command("--dry-run")
                self.assertEqual(code, 2, errors)
                for name in ("handoff-a", "handoff-b"):
                    self.assertIn(name, errors)
                self.assertIn("journal-work", errors)
                self.assert_no_actions(before)
        with self.subTest(remote="matching branch tips at different fetch and push destinations"):
            other = self.root / "other-origin.git"
            _ = self.git("clone", "--bare", str(self.root / "origin.git"), str(other))
            for name in ("handoff-a", "handoff-b"):
                self.assertEqual(self.git("-C", str(other), "rev-parse", name),
                                 self.git("ls-remote", "origin", f"refs/heads/{name}").split()[0])
            _ = self.git("remote", "set-url", "--push", "origin", str(other))
            try:
                code, _, errors = self.run_command("--dry-run")
                self.assertEqual(code, 2, errors)
                unmerged = errors.partition("unmerged branches: ")[2].splitlines()
                self.assertTrue(unmerged, errors)
                self.assertCountEqual(unmerged[0].split(", "), ("handoff-a", "handoff-b", "journal-work"))
                self.assert_no_actions(before)
            finally:
                _ = self.git("config", "--unset", "remote.origin.pushurl")
        _ = self.git("-C", str(self.child_tree), "merge", "--ff-only", commit)
        self.assertEqual(self.run_command("--dry-run")[0], 0)
        _ = self.git("push", "origin", "--delete", "handoff-a", "handoff-b")
        self.assertEqual(self.run_command("--dry-run")[0], 0)
        self.assert_no_actions(before)

        with self.subTest(remote="origin moves before fetch while the local tip is unmerged"):
            ref = "refs/heads/handoff-a"
            origin = str(self.root / "origin.git")
            local_tip = self.git("commit-tree", f"{commit}^{{tree}}", "-p", commit, "-m", "Unmerged local work")
            advertised = self.git("-C", origin, "commit-tree", f"{commit}^{{tree}}", "-p", commit, "-m", "Origin work")
            _ = self.git("update-ref", ref, local_tip)
            _ = self.git("-C", origin, "update-ref", ref, advertised)
            retirement_git = unit_retirement.retirement_git

            def advance_origin(unit: unit_retirement.RetiringUnit, *args: str,
                               settings: conf.ConfigRead) -> subprocess.CompletedProcess[str]:
                result = retirement_git(unit, *args, settings=settings)
                if args[0] == "ls-remote" and args[-1] == ref:
                    self.assertEqual(result.stdout.split()[0], advertised)
                    _ = self.git("-C", origin, "update-ref", ref, commit, advertised)
                return result

            with mock.patch.object(unit_retirement, "retirement_git", side_effect=advance_origin):
                code, _, errors = self.run_command("--dry-run")
            self.assertEqual(self.git("-C", origin, "rev-parse", ref), commit)
            self.assertEqual(code, 2, errors)
            self.assertIn("unmerged branches: handoff-a", errors)
            self.assert_no_actions(before)

        _ = self.git("branch", "-D", "handoff-a")
        _ = self.git("update-ref", "refs/heads/journal-work", local_tip)
        production_lifecycle.wrap_branch_path(row).unlink()
        location = row.worktree
        assert isinstance(location, staff.RemovedWorktree)
        with (mock.patch.object(production_lifecycle, "local_machine", return_value="NateDev"),
              mock.patch.object(shutdown, "local_machine", return_value="NateDev"),
              mock.patch.object(unit_retirement, "local_machine", return_value="NateDev")):
            with (self.subTest(machine="natedev", hostname="NateDev"),
                  mock.patch.object(shutdown, "other_machine", return_value="mac"),
                  mock.patch.object(unit_retirement, "other_machine", return_value="mac")):
                local_row = staff.set_worktree(row.id, replace(location, machine="natedev"), expected=location)
                before = self.staff_file.read_bytes()
                code, _, errors = self.run_command("--dry-run")
                self.assertEqual(code, 2, errors)
                self.assertIn("unmerged branches: journal-work", errors)
                self.assert_no_actions(before)

            with (self.subTest(machine="mac", hostname="NateDev"),
                  mock.patch.object(shutdown, "other_machine", return_value="mac"),
                  mock.patch.object(unit_retirement, "other_machine", return_value="mac")):
                remote_row = staff.set_worktree(row.id, replace(location, machine="mac"), expected=local_row.worktree)
                before = self.staff_file.read_bytes()
                with mock.patch.object(unit_retirement, "saved_retirement", wraps=unit_retirement.saved_retirement) as journal_reads:
                    code, _, errors = self.run_command("--dry-run")
                self.assertEqual(code, 0, errors)
                self.assertNotIn(mock.call(remote_row), journal_reads.call_args_list)
                self.assert_no_actions(before)

            with self.subTest(machine="NateDev", hostname="NateDev", machines_config="unreadable"):
                _ = staff.set_worktree(row.id, replace(location, machine="NateDev"), expected=remote_row.worktree)
                before = self.staff_file.read_bytes()
                unreadable = self.root / "unreadable-machines.conf"
                unreadable.mkdir()
                config_path = conf.path

                def fixture_config_path(file: str | Path) -> Path:
                    return unreadable if file == "machines" else config_path(file)

                with mock.patch.object(conf, "path", side_effect=fixture_config_path):
                    code, _, errors = self.run_command("--dry-run")
                self.assertEqual(code, 2, errors)
                self.assertIn("unmerged branches: journal-work", errors)
                self.assert_no_actions(before)

    def test_unknown_retirement_facts_print_one_anomaly_without_refusal(self) -> None:
        row = fixture_member("unit", name="unknown", parent=self.child.id,
                             worktree=staff.RemovedWorktree(remote.local_machine(), self.root / "missing"))
        before = self.staff_file.read_bytes()
        code, _, errors = self.run_command("--dry-run")
        self.assertEqual(code, 0, errors)
        self.assertEqual(len(errors.splitlines()), 1, errors)
        self.assertIn(f"anomaly: {row.name}:", errors)
        self.assert_no_actions(before)

    def test_unknown_origin_prints_one_anomaly_without_refusal(self) -> None:
        _ = self.retired_unit("unknown", "missing-branch")
        _ = self.git("remote", "set-url", "origin", str(self.root / "unavailable.git"))
        before = self.staff_file.read_bytes()
        code, _, errors = self.run_command("--dry-run")
        self.assertEqual(code, 0, errors)
        self.assertEqual(len(errors.splitlines()), 1, errors)
        self.assertIn("anomaly: unknown:", errors)
        self.assert_no_actions(before)

    def test_absent_update_timer_counts_as_stopped(self) -> None:
        def absent_timer(args: list[str]) -> str:
            if args[0] == "stop":
                raise update_registration.RegistrationFailure("notifier", "fixture missing timer")
            return ""
        self.timer.side_effect = absent_timer
        with mock.patch.object(update_registration, "instance", return_value=update_registration.InstanceAbsent()) as instance:
            self.assertEqual(self.run_command()[0], 0)
        instance.assert_called_once_with(f"showrunner-{self.child.id}")
        self.start.assert_called_once()

    def test_other_timer_failures_keep_the_demotion_pending(self) -> None:
        self.timer.side_effect = update_registration.RegistrationFailure("notifier", "fixture stop failed")
        for status in (update_registration.InstancePresent("running"),
                       update_registration.RegistrationFailure("notifier", "fixture status failed")):
            with self.subTest(status=status), mock.patch.object(update_registration, "instance") as instance:
                if isinstance(status, update_registration.RegistrationFailure):
                    instance.side_effect = status
                else:
                    instance.return_value = status
                self.assertEqual(self.run_command()[0], 1)
                self.assertEqual(cast(dict[str, object], json.loads(self.journal().read_text()))["step"], demote.Step.DETACHED)
                self.stop.assert_not_called()
                self.start.assert_not_called()
        self.detach.assert_called_once()

    def test_refuses_a_detached_parent_before_any_change(self) -> None:
        journal = self.journal()
        _ = self.git("switch", "--detach")
        before = self.staff_file.read_bytes()
        for flags in (("--dry-run",), ()):
            result, _, errors = self.run_command(*flags)
            self.assertEqual(result, 2)
            self.assertIn("detached HEAD", errors)
        self.assertEqual(self.events, [])
        self.account.assert_not_called()
        self.assertEqual(self.staff_file.read_bytes(), before)
        self.assertFalse(journal.exists())

    def test_pending_demotion_checks_the_parent_branch_before_any_remaining_step(self) -> None:
        self.stop.side_effect = [False, True]
        self.assertEqual(self.run_command()[0], 1)
        before = self.staff_file.read_bytes(), self.journal().read_bytes(), list(self.events)
        _ = self.git("switch", "-c", "wrong-parent-branch")
        for flags in (("--dry-run",), ()):
            self.assertEqual(self.run_command(*flags)[0], 2)
            self.assertEqual((self.staff_file.read_bytes(), self.journal().read_bytes(), self.events), before)
        self.assertEqual(self.stop.call_count, 1)

    def test_demotion_refuses_a_held_checkout_before_switching_branch_or_role(self) -> None:
        before = staff.initial_snapshot().rows
        branch = self.git("-C", str(self.child_tree), "symbolic-ref", "HEAD")
        with (mock.patch.object(build_folders, "hold_checkout_publication",
                                side_effect=BlockingIOError("publication name is held")) as hold,
              redirect_stderr(io.StringIO()) as errors):
            self.assertNotEqual(demote.main([self.child_name]), 0)
        hold.assert_called_once_with(self.child_tree)
        self.assertIn("publication name is held", errors.getvalue())
        self.stop.assert_not_called()
        self.assertEqual(self.git("-C", str(self.child_tree), "symbolic-ref", "HEAD"), branch)
        self.assertEqual(staff.initial_snapshot().rows, before)

    def test_demotes_the_same_staff_row_and_preserves_the_parent_document(self) -> None:
        _ = self.git("rm", str(self.plan_relative))
        _ = self.git("commit", "-q", "-m", "keep the unit plan on the child branch")
        _ = self.retired_unit("old", "deleted-branch")
        _ = self.git("-C", str(self.child_tree), "branch", "temporary-branch")
        fields: dict[str, object] = {}
        parent_text = self.doc.read_text()
        child_text = self.child_doc.read_text()
        snapshot = Path(self.enterContext(tempfile.TemporaryDirectory())) / "fixture"
        _ = shutil.copytree(self.root, snapshot, symlinks=True)

        def stop_child_after_branch_change(name: str, marked: unit_lookup.LabeledSession,
                                           claude: unit_lookup.LiveClaude) -> bool:
            self.assertTrue(self.stop_child(name, marked, claude))
            _ = self.git("-C", str(self.child_tree), "switch", "temporary-branch")
            return True

        self.stop.side_effect = stop_child_after_branch_change

        for scenario in ("legacy", "saved completion", "enrolled"):
            with self.subTest(scenario=scenario):
                if scenario != "legacy":
                    shutil.rmtree(self.root)
                    _ = shutil.copytree(snapshot, self.root, symlinks=True)
                    self.events.clear()
                    self.account.reset_mock()
                saved_completion = scenario == "saved completion"
                if scenario == "enrolled":
                    _ = self.git("-C", str(self.child_tree), "switch", self.child_branch)
                    integration = self.root / "parent-integration"
                    _ = self.git("worktree", "add", "-qb", "parent-integration", str(integration), "main")
                    parent_live = self.checkout / "parent-production-live.md"
                    child_live = self.checkout / "child-production-live.md"
                    write_text_atomic(parent_live, parent_text.replace(
                        "- **Merge branch:** main\n", "")
                        + f"- **{MERGE_CHECKOUT_FIELD}:** {integration}\n")
                    write_text_atomic(child_live, child_text
                        + f"- **{MERGE_CHECKOUT_FIELD}:** {self.child_tree}\n")
                    with (self.checkout / ".git/info/exclude").open("a", encoding="utf-8") as output:
                        _ = output.write("\n/*-production-live.md\n/production.log\n/child.log\n")
                    _ = staff.set_doc(self.parent.id, staff.LiveDoc(remote.local_machine(), parent_live))
                    self.doc, self.child_doc = parent_live, child_live
                    _ = staff.set_doc(self.child.id, staff.LiveDoc(remote.local_machine(), self.child_doc))
                if saved_completion:
                    demote.save(self.journal(), fields, demote.Step.PLACED)
                document = self.doc.read_bytes()
                main = self.git("symbolic-ref", "HEAD"), self.git("rev-parse", "HEAD"), self.git("ls-files", "--stage")
                with (mock.patch.object(demote, "save", wraps=demote.save) as save,
                      mock.patch.object(demote, "checked", wraps=demote.checked) as checked):
                    plan = self.plan_relative if saved_completion else self.plan
                    code, _, errors = self.run_command("--plan", str(plan))
                self.assertEqual(code, 0, errors)
                checked.assert_called_once()
                fields = cast(dict[str, object], save.call_args.args[1])
                self.assertEqual(self.events, ["detach", "timer", "stop", "start", "place"])
                self.account.assert_called_once_with("unit", resume=True)
                self.assertEqual(staff.by_id(self.worker.id), self.worker)
                self.assertEqual(self.doc.read_bytes(), document)
                self.assertEqual((self.git("symbolic-ref", "HEAD"), self.git("rev-parse", "HEAD"),
                                  self.git("ls-files", "--stage")), main)
                if scenario == "enrolled":
                    self.assertIn("Status: ended", self.child_doc.read_text())
                    self.assertEqual(self.git("ls-files", "--", str(self.doc), str(self.child_doc)), "")
                self.assertEqual(self.git("status", "--porcelain"), "")
                self.assertFalse(self.journal().exists())
                self.assertEqual(self.run_command()[0], 2)
                self.assertEqual(self.events, ["detach", "timer", "stop", "start", "place"])

    def test_placed_or_cleaned_journal_resumes_an_unchanged_unit_without_another_launch(self) -> None:
        with mock.patch.object(demote, "save", wraps=demote.save) as save:
            self.assertEqual(self.run_command()[0], 0)
        fields = cast(dict[str, object], save.call_args.args[1])
        before = self.staff_file.read_bytes(), list(self.events), self.git("-C", str(self.child_tree), "rev-parse", "HEAD")
        for step in (demote.Step.PLACED, demote.Step.CLEANED):
            with self.subTest(step=step):
                demote.save(self.journal(), fields, step)
                with mock.patch.object(demote, "checked", wraps=demote.checked) as checked:
                    self.assertEqual(self.run_command()[0], 0)
                checked.assert_not_called()
                self.assertEqual((self.staff_file.read_bytes(), self.events,
                                  self.git("-C", str(self.child_tree), "rev-parse", "HEAD")), before)
                self.assertFalse(self.journal().exists())
        self.start.assert_called_once()
        self.place.assert_called_once()
        self.assertEqual(self.account.call_count, 1)

    def test_moves_open_questions_once_and_preserves_reminders(self) -> None:
        child = read_production(self.child)
        parent = read_production(self.parent)
        identities = self.question_staff()
        question: update_registration.OutstandingItem = {"since": "2026-11-09T10:00", "text": "Choose a value",
            "question": "Which value?", "asked_by": self.child.id, "urgency": "normal"}
        reminder: update_registration.OutstandingItem = {"since": "2026-11-09T10:01", "text": "Keep this reminder"}
        update_registration.write_open_entries(child, [question, reminder], identities)
        self.stop.return_value = False
        self.stop.side_effect = None
        self.assertEqual(self.run_command()[0], 1)
        self.assertEqual(update_registration.open_entries(child, identities), [reminder])
        moved = update_registration.open_entries(parent, identities)
        self.assertEqual(moved, [question | {"review_id": "Q1"}])
        self.assertEqual(self.run_command()[0], 1)
        self.assertEqual(update_registration.open_entries(parent, identities), moved)
        self.detach.assert_called_once()
        self.timer.assert_called_once()

    def test_rerun_resumes_each_completed_step(self) -> None:
        self.stop.side_effect = [False, True]
        self.assertEqual(self.run_command("--plan", str(self.plan_relative))[0], 1)
        self.assertEqual(cast(dict[str, object], json.loads(self.journal().read_text()))["step"], demote.Step.QUESTIONS_MOVED)
        self.assertEqual(self.run_command()[0], 0)
        self.detach.assert_called_once()
        self.assertEqual(self.timer.call_args_list, [
            mock.call(["stop", f"showrunner-{self.child.id}"]),
            mock.call(["remove", f"showrunner-{self.child.id}"])])
        self.assertEqual(self.stop.call_count, 2)
        self.start.assert_called_once()

    def test_older_document_step_resumes_from_the_converted_row(self) -> None:
        before = self.doc.read_bytes(), self.git("rev-parse", "HEAD")
        self.start.side_effect = None
        self.start.return_value = 2
        self.assertEqual(self.run_command()[0], 1)
        fields = cast(dict[str, object], json.loads(self.journal().read_text()))
        self.assertEqual(fields["step"], demote.Step.CONVERTED)
        fields["step"] = 6
        write_text_atomic(self.journal(), json.dumps(fields) + "\n")
        self.start.side_effect = self.start_unit
        self.assertEqual(self.run_command()[0], 0)
        self.stop.assert_called_once()
        self.detach.assert_called_once()
        self.place.assert_called_once()
        self.assertEqual(self.start.call_count, 2)
        self.assertEqual((self.doc.read_bytes(), self.git("rev-parse", "HEAD")), before)
        self.assertFalse(self.journal().exists())

    def test_restart_failure_prints_one_restore_command_and_retries_only_the_restart(self) -> None:
        self.start.side_effect = None
        self.start.return_value = 2
        code, _, errors = self.run_command()
        self.assertEqual(code, 1)
        self.assertEqual(errors.count(demote.restore_line(self.journal())), 1)
        self.assertEqual(cast(dict[str, object], json.loads(self.journal().read_text()))["step"], demote.Step.CONVERTED)
        pending = self.journal().read_text()
        self.account.return_value = accounts.NamedAccount("claude3", self.root / "current-units-account")
        self.start.return_value = 0
        self.observed.side_effect = None
        for count, (live, opening, flag) in enumerate(((False, False, "--resume"),
                                                     (True, True, "--resume"),
                                                     (True, False, "--attach")), start=2):
            with self.subTest(live=live, opening=opening):
                write_text_atomic(self.journal(), pending)
                self.observed.return_value = session_staff.SessionLabelObservations((self.marked,) if live else ())
                with mock.patch.object(add_unit, "pending_opening", return_value=opening):
                    self.assertEqual(self.run_command()[0], 0)
                self.assertEqual(self.start.call_count, count)
                arguments = cast(list[str], self.start.call_args.args[0])
                self.assertEqual(arguments[arguments.index(flag) + 1], self.child.current_session)
                self.assertEqual(arguments[arguments.index("--config-dir") + 1], str(self.root / "current-units-account"))
                self.assertFalse(self.journal().exists())
        self.stop.assert_called_once()
        self.detach.assert_called_once()

    def test_pending_demotion_defers_when_the_pane_list_is_unreadable(self) -> None:
        self.start.side_effect = None
        self.start.return_value = 2
        self.assertEqual(self.run_command()[0], 1)
        saved = self.journal().read_text()
        self.start.reset_mock()
        self.start.return_value = 0
        self.observed.side_effect = None
        self.observed.return_value = session_staff.SessionLabelObservations((), (
            session_staff.UnreadablePaneList("agents", "pane list denied"),))
        code, _, errors = self.run_command()
        self.assertEqual(code, 1, errors)
        self.assertIn("pane list denied", errors)
        self.assertEqual(self.journal().read_text(), saved)
        self.start.assert_not_called()

    def test_pending_demotion_resumes_after_observing_empty_shells(self) -> None:
        self.start.side_effect = None
        self.start.return_value = 2
        self.assertEqual(self.run_command()[0], 1)
        saved = self.journal().read_text()
        self.start.return_value = 0
        self.observed.side_effect = None
        place = herdr.HerdrPlace("agents", "w1:p2")
        proc = self.root / "demotion-proc"
        foreground_test_support.write_argv(proc, 991001, ["zsh"])
        _ = cast(object, self.enterContext(mock.patch.dict(os.environ, {"HERDR_PROC": str(proc)})))
        for marks in ({}, {"CLAUDE_CODE_SESSION_ID": str(self.child.current_session)}):
            with self.subTest(marks=marks):
                write_text_atomic(self.journal(), saved)
                self.start.reset_mock()
                shell = herdr.HerdrProcess(991001, place, marks, "zsh", str(self.root))
                with (mock.patch.object(herdr, "live_sessions", return_value=[{"name": place.session}]),
                      mock.patch.object(pane_reader.HerdrReader, "listed", return_value=[{"pane_id": place.pane}]),
                      mock.patch.object(pane_reader.HerdrReader, "result", return_value={"process_info": {
                          "shell_pid": 991001, "foreground_process_group_id": 991001,
                          "foreground_processes": [{"pid": 991001, "argv": ["zsh"]}],
                      }})):
                    labels = tuple(item for item in unit_lookup._herdr_labeled(  # pyright: ignore[reportPrivateUsage]
                        {}, unit_lookup.ClaudeRegistryEvidence({}, unit_lookup.RecordsRead()), [shell])
                                   if isinstance(item, unit_lookup.LabeledSession))
                self.observed.return_value = session_staff.SessionLabelObservations(labels)
                code, _, errors = self.run_command()
                self.assertEqual(code, 0, errors)
                self.start.assert_called_once()
                args = cast(list[str], self.start.call_args.args[0])
                self.assertEqual(args[args.index("--resume") + 1], self.child.current_session)
                self.assertFalse(self.journal().exists())

    def test_pending_demotion_restores_the_selected_type(self) -> None:
        self.unit_type = "merge"
        self.start.side_effect = None
        self.start.return_value = 2
        self.assertEqual(self.run_command("--unit-type", "merge")[0], 1)
        fields = cast(dict[str, object], json.loads(self.journal().read_text()))
        self.assertEqual(fields["unit_type"], "merge")
        converted = staff.by_id(self.child.id)
        assert converted is not None
        self.assertEqual(converted.to_json()["unit_type"], "merge")
        self.assertEqual(self.run_command("--unit-type", "style")[0], 2)
        self.start.side_effect = self.start_unit
        self.assertEqual(self.run_command()[0], 0)
        self.stop.assert_called_once()

    def test_pane_placement_failure_does_not_repeat_the_restart(self) -> None:
        self.place.side_effect = OSError("fixture placement failed")
        self.assertEqual(self.run_command()[0], 1)
        self.place.side_effect = self.place_unit
        self.assertEqual(self.run_command()[0], 0)
        self.start.assert_called_once()

    def test_restore_uses_the_configured_role_account_and_original_conversation(self) -> None:
        models = self.root / "restore-models.conf"
        _ = self.enterContext(cast(AbstractContextManager[object],
                                   mock.patch.dict(os.environ, {"MODELS_CONFIG_FILE": str(models)})))
        key = f"showrunner.{self.child_name}"
        value = "claude:sonnet:medium"
        write_text_atomic(models, conf_fixture.TEST_CONFIG_DEFAULTS["models.conf"] + f"\n[roles]\n{key}={value}\n")
        self.start.side_effect = None
        self.start.return_value = 2
        self.assertEqual(self.run_command()[0], 1)
        self.assertNotIn(("roles", key), registry_rows.values(models.read_text()))
        for outcome in (herdr.AgentNotStarted("fixture start failed"), herdr.PromptSubmissionNotRequired()):
            with (self.subTest(outcome=outcome),
                  mock.patch.object(stop_resume, "stop", return_value=stop_resume.NotRunning(self.child.current_session)) as stop,
                  mock.patch.object(herdr, "shared_session", return_value="fixture"),
                  mock.patch.object(herdr, "launch_agent", return_value=herdr.AgentLaunched("w1:p2", outcome)) as start,
                  redirect_stderr(io.StringIO()) as errors):
                self.assertEqual(demote.restore(self.journal()), 1 if isinstance(outcome, herdr.AgentNotStarted) else 0)
                stop.assert_called_once_with(self.child.current_session)
                self.assertEqual(staff.by_id(self.child.id), self.child)
                self.assertEqual(registry_rows.values(models.read_text())["roles", key], value)
                args = start.call_args.args
                self.assertEqual(args[:4], ("fixture", self.child_name, self.child_name, str(self.child_tree)))
                self.assertEqual(cast(dict[str, str], args[4])["CLAUDE_CONFIG_DIR"], str(Path.home() / ".claude2"))
                self.assertIn(self.child.current_session, cast(list[str], args[6]))
                if isinstance(outcome, herdr.AgentNotStarted):
                    self.assertIn("fixture start failed", errors.getvalue())
                    self.assertTrue(self.journal().exists())
                    self.assertEqual(self.timer.call_count, 1)
                else:
                    self.assertFalse(self.journal().exists())

    def test_restore_keeps_the_program_of_the_conversation_when_the_role_names_codex(self) -> None:
        models = self.root / "restore-models.conf"
        _ = write_registry(models, {"roles": {"showrunner": "codex:gpt-test:high"}})
        _ = self.enterContext(cast(AbstractContextManager[object],
                                   mock.patch.dict(os.environ, {"MODELS_CONFIG_FILE": str(models)})))
        self.start.side_effect = None
        self.start.return_value = 2
        self.assertEqual(self.run_command()[0], 1)
        saved = models_registry.LaunchSettings("claude", "saved-model", "low", "")
        with (mock.patch.object(stop_resume, "stop", return_value=stop_resume.NotRunning(self.child.current_session)),
              mock.patch.object(member_launch, "saved_launch_settings", return_value=saved),
              mock.patch.object(herdr, "shared_session", return_value="fixture"),
              mock.patch.object(herdr, "launch_agent", return_value=herdr.AgentLaunched(
                  "w1:p2", herdr.PromptSubmissionNotRequired())) as start):
            self.assertEqual(demote.restore(self.journal()), 0)
        configured = cast(member_launch.ConfiguredLaunch, start.call_args.kwargs["configured"])
        self.assertEqual((configured.account.tool, configured.model, configured.effort), ("claude", "saved-model", "low"))
        self.assertIn("CLAUDE_CONFIG_DIR", cast(dict[str, str], start.call_args.args[4]))

    def pending_codex_demotion(self) -> Path:
        """Stop a live Codex showrunner whose restart as a unit fails."""
        home = self.root / ".codex1"
        self.child = staff.set_home(self.child.id, staff.SessionHome(home))
        self.marked = replace(self.marked, claude=unit_lookup.ClaudeNotRunning(),
                              process=session_staff.ProvedCodexPaneProcess(4242, "codex"))
        self.stop.side_effect = None
        self.stop.return_value = True
        self.start.side_effect = None
        self.start.return_value = 2
        ready = mock.Mock(spec=herdr.PromptInputReady, idle=True)
        _ = self.enterContext(mock.patch.object(herdr.Herdr, "prompt_input_state", return_value=ready))
        _ = self.enterContext(mock.patch.object(accounts, "codex_home_label", return_value="codex1"))
        code, output, errors = self.run_command()
        self.assertEqual(code, 1, output + errors)
        self.assertIn("unit restart failed", errors)
        self.stop.assert_called_once_with(self.child_name, self.marked, promote_showrunner.BoundCodexDirector(
            self.child_name, self.child.current_session, 4242, home))
        return self.journal()

    def test_pending_demotion_resumes_a_live_codex_session(self) -> None:
        _ = self.pending_codex_demotion()
        self.start.return_value = 0
        self.observed.side_effect = None
        self.observed.return_value = session_staff.SessionLabelObservations((self.marked,))
        code, output, errors = self.run_command()
        self.assertEqual(code, 0, output + errors)
        arguments = cast(list[str], self.start.call_args.args[0])
        self.assertEqual(arguments[arguments.index("--resume") + 1], self.child.current_session)
        self.assertEqual(arguments[arguments.index("--account") + 1], "codex1")

    def test_restore_starts_a_live_codex_showrunner_on_codex(self) -> None:
        journal = self.pending_codex_demotion()
        self.assertNotIn("profile_operation", cast(dict[str, object], json.loads(journal.read_text())))
        session = self.child.current_session
        saved = models_registry.LaunchSettings("codex", "saved-model", "low", "")
        with (mock.patch.object(stop_resume, "stop", return_value=stop_resume.NotRunning(session)) as stop,
              mock.patch.object(member_launch, "saved_launch_settings", return_value=saved),
              mock.patch.object(herdr, "shared_session", return_value="fixture"),
              mock.patch.object(herdr.Herdr, "native_session", return_value=session),
              mock.patch.object(herdr, "launch_agent", return_value=herdr.AgentLaunched(
                  "w1:p2", herdr.PromptSubmissionNotRequired())) as start):
            self.assertEqual(demote.restore(journal), 0)
        stop.assert_called_once_with(session, "codex")
        configured = cast(member_launch.ConfiguredLaunch, start.call_args.kwargs["configured"])
        self.assertEqual((configured.account.tool, configured.model), ("codex", "saved-model"))
        self.assertEqual(start.call_args.args[5], "codex")
        self.assertFalse(journal.exists())


@final
class PerformanceDemotionTests(DemoteShowrunnerTests):
    parent_name: str = "hana"
    child_name: str = "fps"
    child_branch: str = "tool-based-ui-frame-time"
    plan_relative: Path = Path("docs/hana/performance-plan.md")
    port: unit_config.AppPort | unit_config.NoAppPort = unit_config.AppPort(8123)
    style: bool = False


class ProfileDemotionTests(unittest.TestCase):
    @contextmanager
    def fixture(self, *, named: bool = True) -> Generator[DemoteShowrunnerTests]:
        case = DemoteShowrunnerTests()
        if named:
            prefix = f"i1716-{uuid4().hex}-2"
            case.parent_name = f"{prefix}-parent"
            case.child_name = f"{prefix}-child"
        try:
            case.setUp()
            models = case.root / "models.conf"
            _ = case.enterContext(cast(AbstractContextManager[object],
                                      mock.patch.dict(os.environ, {"MODELS_CONFIG_FILE": str(models)})))
            write_text_atomic(models, conf_fixture.TEST_CONFIG_DEFAULTS["models.conf"])
            yield case
        finally:
            case.doCleanups()

    def test_test_showrunner_checks_the_test_account_before_stop_and_uses_it_for_resume(self) -> None:
        with self.fixture() as case:
            target = case.root / "test-account"

            def select(role: str, *, resume: bool, test_role: bool = False) -> accounts.NamedAccount:
                self.assertEqual((role, resume), ("unit", True))
                case.events.append("select test" if test_role else "select live")
                return accounts.NamedAccount("claude2", target) if test_role else accounts.NamedAccount("claude1", case.root / "live")

            case.account.side_effect = select
            case.start.side_effect = None
            case.start.return_value = 0
            code, output, error = case.run_command()
            self.assertEqual(code, 0, output + error)
            args = cast(list[str], case.start.call_args.args[0])
            self.assertEqual(args[args.index("--config-dir") + 1], str(target))
            self.assertLess(case.events.index("select test"), case.events.index("stop"))

    def test_group_profile_changes_recover_as_one_operation(self) -> None:
        for direction, stop_at in (("demote", "registry"), ("demote", "staff"), ("restore", "registry"),
                                   ("restore", "staff"), ("demote", "collision"), ("restore", "later edit"),
                                   ("restore", "legacy destination"), ("restore", "no registry change"),
                                   ("demote", "operator edit"), ("restore", "operator edit"),
                                   ("demote", "session change"), ("restore", "session change"),
                                   ("demote", "managed registry")):
            with self.subTest(direction=direction, stop_at=stop_at), self.fixture() as case:
                session = case.child.current_session
                names = (case.child_name + "-alpha", case.child_name + "-beta")
                children = tuple(case.retired_unit(name, "missing-" + name) for name in names)
                neighbor = fixture_member("showrunner", name=case.child_name + "-neighbor")
                namesake = fixture_member("unit", name=names[0], parent=neighbor.id)
                live_neighbor = fixture_member("showrunner", name="fixture-live-neighbor")
                control = fixture_member("unit", name="retained-control", parent=live_neighbor.id)
                old_keys = tuple(f"unit.{case.child_name}/{name}" for name in names)
                new_keys = tuple(f"unit.{case.parent_name}/{name}" for name in names)
                neighbor_key = f"unit.{neighbor.name}/{names[0]}"
                worker_key = f"worker.{case.worker.id}"
                triples = ("claude:sonnet:medium", "claude:opus:high")
                models = models_registry.registry_path()
                baseline = models.read_text() + "\n[roles]\nunit=claude:opus:high\n"
                if stop_at not in ("legacy destination", "no registry change"):
                    for key, value in zip(old_keys, triples, strict=True):
                        baseline += f"{key}={value}\n"
                baseline += f"{neighbor_key}=claude:opus:low\n{worker_key}=codex:sol:medium\n"
                baseline += f"unit.{live_neighbor.name}/{control.name}=claude:sonnet:high\n"
                if stop_at == "collision":
                    baseline += f"{new_keys[1]}=claude:opus:high\n"
                write_text_atomic(models, baseline)
                managed = stop_at == "managed registry"
                if managed:
                    write_private_build_roots(Path(os.environ["CONF_DIR"]) / "build_folders.conf", case.root)
                    _ = case.git("-C", str(case.child_tree), "branch", "temporary-branch")

                    def stop_after_branch_change(name: str, marked: unit_lookup.LabeledSession,
                                                 claude: unit_lookup.LiveClaude) -> bool:
                        self.assertTrue(case.stop_child(name, marked, claude))
                        _ = case.git("-C", str(case.child_tree), "switch", "temporary-branch")
                        return True

                    case.stop.side_effect = stop_after_branch_change
                publication_names = build_folders.checkout_publication_names(case.child_tree) if managed else ()
                before_publications = staff.authority_snapshot().publication_receipts if managed else None

                if stop_at == "collision":
                    code, _, errors = case.run_command()
                    self.assertNotEqual(code, 0)
                    self.assertIn(children[1].id, errors)
                    self.assertEqual(tuple(staff.by_id(row.id) for row in children), children)
                    self.assertEqual(models.read_text(), baseline)
                    case.start.assert_not_called()
                    continue

                if direction == "restore":
                    case.start.side_effect = None
                    case.start.return_value = 2
                    code, _, errors = case.run_command()
                    self.assertEqual(code, 1, errors)
                    self.assertIn(demote.restore_line(case.journal()), errors)
                    if stop_at in ("legacy destination", "no registry change"):
                        self.assertEqual(models.read_text(), baseline)
                        journal = case.journal()
                        fields = cast(dict[str, object], json.loads(journal.read_text()))
                        self.assertIn("profile_operation", fields)
                        receipt_dir = case.staff_file.with_name(case.staff_file.name + "-profiles")
                        self.assertEqual(list(receipt_dir.glob("*.json")), [])
                        if stop_at == "legacy destination":
                            del fields["profile_operation"]
                            write_text_atomic(journal, json.dumps(fields))
                            edited = baseline + f"{old_keys[1]}=claude:opus:medium\n"
                            write_text_atomic(models, edited)
                            with (mock.patch.object(stop_resume, "stop") as stop,
                                  self.assertRaisesRegex(staff.StaffRefused, str(children[1].id))):
                                _ = demote.restore(journal)
                            stop.assert_not_called()
                            self.assertEqual(models.read_text(), edited)
                            self.assertEqual(tuple(staff.by_id(row.id) for row in children),
                                             tuple(replace(row, parent=staff.ReportsTo(case.parent.id)) for row in children))
                        else:
                            with (mock.patch.object(stop_resume, "stop", return_value=stop_resume.NotRunning(case.child.current_session)) as stop,
                                  mock.patch.object(herdr, "shared_session", return_value="fixture"),
                                  mock.patch.object(herdr, "launch_agent",
                                                    return_value=herdr.AgentLaunched("w1:p2", herdr.PromptSubmissionNotRequired()))):
                                self.assertEqual(demote.restore(journal), 0)
                            self.assertEqual(tuple(staff.by_id(row.id) for row in children), children)
                            self.assertEqual(models.read_text(), baseline)
                            self.assertEqual(list(receipt_dir.glob("*.json")), [])
                        continue
                    self.assert_group_profiles(case, children, new_keys, old_keys, triples, case.parent.id)

                target = staff.ProfilePublished if stop_at in ("registry", "managed registry") else staff.ProfileComplete
                save_stage = staff.record_profile_stage

                def interrupt(identity: str, stage: staff.ProfilePublished | staff.ProfileComplete | staff.ProfileRejected) -> None:
                    if isinstance(stage, target):
                        raise OSError(f"interrupt after {stop_at}")
                    save_stage(identity, stage)

                if stop_at == "operator edit":
                    before, after = (old_keys, new_keys) if direction == "demote" else (new_keys, old_keys)
                    self.assert_group_profile_conflict_retry(case, direction, children, before[1])
                    parent = case.parent.id if direction == "demote" else case.child.id
                    self.assert_group_profiles(case, children, after, before, triples, parent)
                elif direction == "demote":
                    with mock.patch.object(staff, "record_profile_stage", side_effect=interrupt):
                        code, _, errors = case.run_command()
                    self.assertEqual(code, 1, errors)
                    self.assertIn(f"interrupt after {stop_at}", errors)
                    self.assert_group_profile_pending(children, old_keys, new_keys, control)
                    if before_publications is not None:
                        self.assertEqual(case.git("-C", str(case.child_tree), "branch", "--show-current"), case.child_branch)
                        self.assertEqual(staff.authority_snapshot().publication_receipts, before_publications)
                        self.assertIn("remains unresolved", build_folders.publication_removal_use(publication_names))
                    if stop_at == "session change":
                        session = staff.native_id(str(uuid4()))
                        _ = staff.update_current_session(case.child.current_session, session)
                        case.start.side_effect = None
                        case.start.return_value = 0
                    self.assertEqual(case.run_command()[0], 0)
                    self.assertEqual(case.run_command()[0], 2)
                    if before_publications is not None:
                        receipts = staff.authority_snapshot().publication_receipts
                        self.assertEqual([receipt.outcome for identity, receipt in receipts.items()
                                          if identity not in before_publications], [staff.PublicationOutcome.COMMITTED])
                        self.assertEqual(build_folders.publication_removal_use(publication_names), "")
                    case.start.assert_called_once()
                    self.assertIn(session, cast(list[str], case.start.call_args.args[0]))
                    self.assert_group_profiles(case, children, new_keys, old_keys, triples, case.parent.id)
                else:
                    with (mock.patch.object(stop_resume, "stop", return_value=stop_resume.NotRunning(case.child.current_session)) as stop,
                          mock.patch.object(herdr, "shared_session", return_value="fixture"),
                          mock.patch.object(herdr, "launch_agent", side_effect=[
                              herdr.AgentLaunched("w1:p2", herdr.AgentNotStarted("fixture restart failed")),
                              herdr.AgentLaunched("w1:p2", herdr.PromptSubmissionNotRequired())]) as launch):
                        if stop_at == "later edit":
                            current = models.read_text().replace(f"{new_keys[1]}={triples[1]}",
                                                                 f"{new_keys[1]}=claude:opus:medium")
                            write_text_atomic(models, current)
                            with self.assertRaisesRegex(staff.StaffRefused, str(children[1].id)):
                                _ = demote.restore(case.journal())
                            self.assertEqual(models.read_text(), current)
                            self.assertEqual(tuple(staff.by_id(row.id) for row in children),
                                             tuple(replace(row, parent=staff.ReportsTo(case.parent.id)) for row in children))
                            launch.assert_not_called()
                            stop.assert_not_called()
                            continue
                        with (mock.patch.object(staff, "record_profile_stage", side_effect=interrupt),
                              self.assertRaisesRegex(OSError, f"interrupt after {stop_at}")):
                            _ = demote.restore(case.journal())
                        launch.assert_not_called()
                        self.assert_group_profile_pending(children, new_keys, old_keys, control)
                        if stop_at == "session change":
                            journal = case.journal().read_bytes()
                            code, _, errors = case.run_command()
                            self.assertEqual(code, 2, errors)
                            self.assertIn(demote.restore_line(case.journal()), errors)
                            self.assertEqual(case.journal().read_bytes(), journal)
                            session = staff.native_id(str(uuid4()))
                            fixture_session(session, staff.ClaudeBackend())
                            _ = staff.update_current_session(case.child.current_session, session)
                        self.assertEqual(demote.restore(case.journal()), 1)
                        self.assert_group_profiles(case, children, old_keys, new_keys, triples, case.child.id)
                        self.assertEqual(demote.restore(case.journal()), 0)
                        self.assertEqual(launch.call_count, 2)
                        self.assertIn(session, cast(list[str], launch.call_args.args[6]))
                    self.assert_group_profiles(case, children, old_keys, new_keys, triples, case.child.id)
                    self.assertEqual(staff.by_id(case.child.id), replace(case.child, current_session=session))
                self.assertEqual(staff.by_id(case.worker.id), case.worker)
                self.assertEqual(staff.by_id(namesake.id), namesake)
                saved = registry_rows.values(models.read_text())
                self.assertEqual(saved[("roles", neighbor_key)], "claude:opus:low")
                self.assertEqual(saved[("roles", worker_key)], "codex:sol:medium")
                self.assertNotIn(("roles", f"showrunner.{case.child_name}"), saved)
                self.assertNotIn(("roles", f"unit.{case.child_name}"), saved)

        for mixed in (False, True):
            with self.subTest(mixed=mixed), self.fixture(named=False) as case:
                child = case.retired_unit("retained", "missing-retained")
                models = models_registry.registry_path()
                record = staff.initial_snapshot()
                if mixed:
                    write_text_atomic(models, models.read_text() + f"\n[roles]\nshowrunner.{case.child_name}=claude:sonnet:medium\n")
                    record = replace(record, rows=tuple(replace(row, kind="test_unit") if row.id == child.id else row
                                                        for row in record.rows))
                case.start.side_effect = None
                case.start.return_value = 2
                with staff.supplied_snapshot(record), unchanged_profile(self, models, demotion=True):
                    code, output, error = case.run_command()
                self.assertEqual(code, 1, output + error)
                journal = cast(dict[str, object], json.loads(case.journal().read_text()))
                self.assertNotIn("profile_operation", journal)
                self.assertEqual(journal["step"], demote.Step.CONVERTED)

        with self.fixture(named=False) as case:
            child = case.retired_unit("retained", "missing-retained")
            models = models_registry.registry_path()
            text = models.read_text() + f"\n[roles]\nunit.{case.child_name}/{child.name}=claude:sonnet:medium\n"
            write_text_atomic(models, text)
            self.assertEqual(case.run_command()[0], 0)
            self.assertEqual(staff.by_id(child.id), replace(child, parent=staff.ReportsTo(case.parent.id)))
            rows = registry_rows.values(models.read_text())
            self.assertNotIn(("roles", f"unit.{case.child_name}/{child.name}"), rows)
            self.assertEqual(rows["roles", f"unit.{case.parent_name}/{child.name}"], "claude:sonnet:medium")

    def test_promote_unit_keeps_the_named_profile_for_a_test_unit(self) -> None:
        for named, own in ((True, True), (False, True), (False, False)):
            with self.subTest(named=named, own=own), self.fixture(named=named) as case:
                name = f"{case.parent_name}-promoted"
                candidate = fixture_member("unit", name=name, parent=case.parent.id)
                worker = fixture_member("test_worker" if named else "worker", name=f"{name}-review", parent=candidate.id)
                path = models_registry.registry_path()
                old, new = f"unit.{case.parent_name}/{name}", f"showrunner.{name}"
                value = "claude:sonnet:medium"
                if own:
                    write_text_atomic(path, path.read_text() + f"\n[roles]\n{old}={value}\n")
                doc = staff.LiveDoc("natedev", case.root / "promoted.md")
                if own:
                    with case.machine("mac"):
                        promoted = staff.promote_unit(candidate.id, name=name, parent=case.parent.id, doc=doc)
                else:
                    with unchanged_profile(self, path):
                        promoted = staff.promote_unit(candidate.id, name=name, parent=case.parent.id, doc=doc)
                self.assertEqual(promoted, replace(candidate, kind="test_showrunner" if named else "showrunner", doc=doc, unit_type=staff.NotUnit()))
                self.assertEqual(staff.by_id(candidate.id), promoted)
                self.assertEqual(staff.by_id(worker.id), worker)
                if not own:
                    continue
                rows = registry_rows.values(path.read_text())
                self.assertEqual(rows["roles", new], value)
                self.assertNotIn(("roles", old), rows)
                owner = models_registry.resolve_profile_owner("showrunner", candidate.id, staff.snapshot())
                profile = models_registry.resolve_owned_profile(owner, models_registry.launch_snapshot())
                self.assertEqual((profile.key.removesuffix(".model"), profile.triple.value()), (new, value))

    def assert_group_profile_conflict_retry(self, case: DemoteShowrunnerTests, direction: str,
                                            children: tuple[staff.StaffRow, ...], key: str) -> None:
        models = models_registry.registry_path()
        original = models.read_text()
        rows = tuple(staff.by_id(child.id) for child in children)
        edited = registry_rows.replay(original, [registry_rows.RowChange("roles", key, f"{key}=claude:opus:medium")], False)
        attempts: list[str] = []
        publish = models_registry.publish_profile_ownership
        record_stage = staff.record_profile_stage

        def edit_before_publication(path: Path, transitions: tuple[staff.ProfileRowTransition, ...],
                                    operation: str, members: tuple[str, ...], settled: Callable[[], bool]) -> str:
            attempts.append(operation)
            if len(attempts) == 1:
                write_text_atomic(models, edited)
            return publish(path, transitions, operation, members, settled)

        def interrupt_after_staff(identity: str, stage: staff.ProfilePublished | staff.ProfileComplete | staff.ProfileRejected) -> None:
            if isinstance(stage, staff.ProfileComplete):
                raise OSError("interrupt the corrected attempt after the staff write")
            record_stage(identity, stage)

        def apply() -> tuple[int, str]:
            if direction == "demote":
                status, _, errors = case.run_command()
                return status, errors
            try:
                return demote.restore(case.journal()), ""
            except (staff.StaffRefused, OSError) as error:
                return 1, str(error)

        with (mock.patch.object(stop_resume, "stop", return_value=stop_resume.NotRunning(case.child.current_session)),
              mock.patch.object(herdr, "shared_session", return_value="fixture"),
              mock.patch.object(herdr, "launch_agent",
                                return_value=herdr.AgentLaunched("w1:p2", herdr.PromptSubmissionNotRequired())),
              mock.patch.object(models_registry, "publish_profile_ownership", side_effect=edit_before_publication)):
            status, errors = apply()
            self.assertNotEqual(status, 0)
            for child in children:
                self.assertIn(child.id, errors)
            self.assertEqual(tuple(staff.by_id(child.id) for child in children), rows)
            self.assertEqual(models.read_text(), edited)
            _ = models_registry.save_registry(models, edited, original, "correct the operator edit")

            with mock.patch.object(staff, "record_profile_stage", side_effect=interrupt_after_staff):
                status, errors = apply()
            self.assertNotEqual(status, 0)
            self.assertIn("interrupt the corrected attempt after the staff write", errors)
            status, errors = apply()
            self.assertEqual(status, 0, errors)

        rejected, corrected = attempts
        self.assertNotEqual(rejected, corrected)

    def assert_group_profile_pending(self, children: tuple[staff.StaffRow, ...],
                                     old_keys: tuple[str, ...], new_keys: tuple[str, ...], control: staff.StaffRow) -> None:
        found = registry_rows.values(models_registry.registry_path().read_text())
        for child, old, new in zip(children, old_keys, new_keys, strict=True):
            self.assertNotIn(("roles", old), found)
            self.assertIn(("roles", new), found)
            with self.assertRaisesRegex(models_registry.ProfileChangePending, str(child.id)):
                _ = models_registry.resolve_profile_owner("unit", child.id, staff.snapshot())
            selector = new.removeprefix("unit.").removesuffix(".model")
            with self.assertRaisesRegex(models_registry.ProfileChangePending, str(child.id)):
                _ = models_registry.resolve_profile_owner("unit", selector, staff.snapshot())
        models = models_registry.registry_path()
        original = models.read_text()
        with self.assertRaises(models_registry.ProfileChangePending):
            _ = models_registry.save_registry(models, original,
                                              original.replace(f"{new_keys[1]}=", f"{new_keys[1]}=edited-"), "edit")
        self.assertEqual(models.read_text(), original)

        record = staff.snapshot()
        parent = record.parent_of(control)
        assert parent is not None
        selector = f"{parent.name}/{control.name}"
        staff_path = Path(os.environ["STAFF_FILE"])
        broken = staff_path.with_name(staff_path.name + "-profiles") / f"{uuid4().hex}.json"
        write_text_atomic(broken, "invalid profile receipt")
        try:
            owner = models_registry.resolve_profile_owner("unit", selector, record)
            resolved = models_registry.resolve_owned_profile(owner, models_registry.launch_snapshot())
            self.assertEqual((resolved.key, resolved.triple.value()), (f"unit.{selector}.model", "claude:sonnet:high"))
        finally:
            broken.unlink()

    def assert_group_profiles(self, case: DemoteShowrunnerTests, children: tuple[staff.StaffRow, ...],
                              keys: tuple[str, ...], stale: tuple[str, ...], triples: tuple[str, ...],
                              parent: staff.StaffId) -> None:
        root = Path(__file__).resolve().parents[2]
        result = subprocess.run(
            [str(root / "scripts/lib/py"), "-c",
             "import json, sys; from scripts.lib import models_registry as m; from scripts.production import staff; "
             + "record, config = staff.snapshot(), m.launch_snapshot(); "
             + "profiles = [m.resolve_owned_profile(m.resolve_profile_owner('unit', identity, record), config) "
             + "for identity in sys.argv[1:]]; print(json.dumps([[p.key.removesuffix('.model'), p.triple.value()] for p in profiles]))",
             *(row.id for row in children)], cwd=root, text=True, capture_output=True, check=True, timeout=15)
        self.assertEqual(json.loads(result.stdout), [list(pair) for pair in zip(keys, triples, strict=True)])
        found = registry_rows.values(models_registry.registry_path().read_text())
        for row, previous in zip(children, stale, strict=True):
            self.assertEqual(staff.by_id(row.id), replace(row, parent=staff.ReportsTo(parent)))
            self.assertNotIn(("roles", previous), found)
        self.assertEqual(staff.by_id(case.worker.id), case.worker)


if __name__ == "__main__":
    _ = unittest.main()
