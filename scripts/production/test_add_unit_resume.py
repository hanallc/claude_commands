"""Exercise add_unit through its command line with isolated git and launcher state."""

from __future__ import annotations

import io
import json
import os
import shlex
import subprocess
import tempfile
import unittest
from contextlib import ExitStack, redirect_stdout
from datetime import UTC, datetime
from pathlib import Path
from collections.abc import Callable, Mapping
from typing import TypedDict, cast, final, override
from unittest.mock import Mock, patch

from scripts.lib.atomic_file import write_text_atomic
from scripts.lib.test_models_registry import write_registry
from scripts.lib.transcript_test_support import compressed_copy
from scripts.lint.memory_test_support import write_main_checkout_fixture
from scripts.production import add_unit
from scripts.production import staff, unit_config
from scripts.production import unit_lookup
from scripts.message import session_records, sessions
from scripts.accounts import accounts
from scripts.lib import models_registry
from scripts.agents import cast as agent_cast, producer_creation, member_launch, restart, pane_record, shutdown as agents, stop_resume
from scripts.herdr import herdr, pane_launch, pane_reader
from scripts.herdr.fake_herdr import CommandResponse
from scripts.production.cli_fixture import invoke_cli
from scripts.herdr.herdr import HerdrPlace
from scripts.agents.test_support import ShutdownTestCase


from scripts.production.add_unit_test_support import ATTACH_SOURCE_PID, AddUnitTestCase, configure_test_zone, fixture_claude_exec, fixture_claude_pane_launch, SCRIPT
from scripts.production.staff_test_support import fixture_member, fixture_runtime_id, showrunner_relationship, unit_membership


SUBMIT_OPENING = herdr.Herdr.submit_opening_prompt


def setUpModule() -> None:
    configure_test_zone()


@final
class AddUnitResumeTests(AddUnitTestCase):
    @override
    def setUp(self) -> None:
        super().setUp()
        write_main_checkout_fixture(Path(self.env["CONF_DIR"]), "origin", self.checkout)

    def test_resume_keeps_the_outside_plan(self) -> None:
        worktree = self.unit_tree("alpha")
        plan = self.root / "outside.md"
        target = self.root / "target.md"
        _ = target.write_text("# Outside plan\n")
        plan.symlink_to(target)
        row = self.prepare_restored_worktree("alpha", worktree, plan=str(plan))
        _ = self.successful("alpha", "--resume", row.current_session, "--cwd", str(worktree))
        saved = unit_config.read(worktree)
        assert isinstance(saved, unit_config.UnitConfig)
        self.assertEqual(saved.plan, unit_config.PlanFile(plan))
        arguments = self.agent_arguments()
        self.assertEqual(arguments[arguments.index("--resume") + 1], row.current_session)

    def test_resume_preserves_existing_config_settings_and_launches_with_the_same_staff_id(self) -> None:
        self.write_agent_config(director="sonnet:high")
        worktree = self.unit_tree("alpha")
        _ = self.git("worktree", "add", str(worktree), "-b", "alpha-worktree")
        row = unit_membership("build-followups", "alpha")
        fixed_id = row.id
        row = staff.update_current_session(row.current_session, staff.native_id("3001165e-ca76-59c2-9490-878224585fad"))
        row = staff.set_worktree(row.id, staff.PresentWorktree("natedev", worktree), expected=row.worktree)
        saved = unit_config.UnitConfig(unit_config.PlanFile(Path("docs/plans/given.md")),
                                      unit_config.AppPort(8123), ("nightly-review", "build-check"))
        _ = unit_config.write(worktree, saved)
        path = worktree / ".unit.toml"
        before = path.read_bytes(), path.stat().st_mtime_ns
        source = Path(self.env["HOME"]) / ".claude5/projects/prior" / f"{row.current_session}.jsonl"
        write_text_atomic(source, json.dumps({"type": "assistant", "message": {"model": "opus"}}) + "\n")
        _ = self.successful("alpha", "--resume", row.current_session, "--cwd", str(worktree), "--model", "opus")
        self.assertEqual((path.read_bytes(), path.stat().st_mtime_ns), before)
        self.assertEqual(unit_config.read(worktree), saved)
        self.assertEqual(staff.by_id(fixed_id), row)
        self.assertEqual(row.id, fixed_id)
        self.assertNotEqual(row.id, row.current_session)
        self.assertNotIn("STAFF_ID", self.pane_environment())
        arguments = self.agent_arguments()
        self.assertEqual(arguments[arguments.index("--resume") + 1], row.current_session)
        self.assertEqual(arguments[arguments.index("--model") + 1], "sonnet")
        self.assertEqual(self.git("ls-files", ".unit.toml", cwd=worktree), "")

    def check_kept_conversation_mode(self, mode: staff.CodeMode | staff.NoCodeMode) -> None:
        _ = write_registry(self.agent_config, replace_sections=("code_mode",), update=True)
        worktree = self.unit_tree("alpha")
        _ = self.git("worktree", "add", str(worktree), "-b", "alpha-worktree")
        row = unit_membership("build-followups", "alpha")
        row = staff.set_worktree(row.id, staff.PresentWorktree("natedev", worktree), expected=row.worktree)
        source = Path(self.env["HOME"]) / ".claude5/projects/prior" / f"{row.current_session}.jsonl"
        write_text_atomic(source, json.dumps({"type": "assistant", "message": {"model": "opus"}}) + "\n"
                          + json.dumps({"type": "repl-mode", "replMode": isinstance(mode, staff.CodeMode)}) + "\n")
        _ = self.successful("alpha", "--resume", row.current_session, "--cwd", str(worktree))
        arguments = self.agent_arguments()
        self.assertEqual(arguments[arguments.index("--resume") + 1], row.current_session)
        self.assertEqual(self.pane_environment().get("CLAUDE_CODE_EXPERIMENTAL_CODE_MODE"),
                         "1" if isinstance(mode, staff.CodeMode) else None)
        saved = staff.by_id(row.id)
        assert saved is not None
        self.assertEqual(saved.code_mode, mode)

    def test_a_kept_ordinary_conversation_starts_without_code_mode(self) -> None:
        self.check_kept_conversation_mode(staff.NoCodeMode())

    def test_a_kept_code_mode_conversation_starts_in_code_mode(self) -> None:
        self.check_kept_conversation_mode(staff.CodeMode())

    def test_unreadable_staff_refuses_resume_before_closing_its_stopped_pane(self) -> None:
        prior = self.root / "prior-session"
        prior.mkdir()
        self.staff.staff_file.parent.mkdir(parents=True, exist_ok=True)
        _ = self.staff.staff_file.write_text("broken record", encoding="utf-8")
        before = (self.doc.read_bytes(), self.git("rev-parse", "HEAD"), self.staff.staff_file.read_bytes())
        stopped = unit_lookup.LabeledSession("alpha", unit_lookup.ClaudeNotRunning(),
                                        HerdrPlace("old-host", "w2:p3"), identity=unit_lookup.LiveSession(fixture_runtime_id("unreadable-stopped-session")))
        with (patch.object(add_unit, "launched_unit", return_value=add_unit.LabeledSessionFound(stopped)),
              patch.object(sessions, "session_liveness", return_value=sessions.SessionNotLive()),
              patch.object(herdr, "close_agent") as closed):
            result = self.cli("alpha", "docs/plans/given.md", "--resume", "62ccbd64-f22e-5647-b20e-7899aa39d766", "--cwd", str(prior))
        self.assertEqual(result.returncode, 2, result.stderr)
        self.assertIn("StaffUnreadable", result.stderr)
        closed.assert_not_called()
        self.assertEqual((self.doc.read_bytes(), self.git("rev-parse", "HEAD"), self.staff.staff_file.read_bytes()), before)
        self.assertFalse(any(fixture_claude_pane_launch(row) for row in self.herdr_calls()))

    def test_new_row_resume_closes_the_stopped_marked_tab_then_launches(self) -> None:
        prior = self.root / "prior-session"
        prior.mkdir()
        old_head = self.git("rev-parse", "build-followups")
        row = unit_membership("build-followups", "alpha")
        row = staff.update_current_session(row.current_session, staff.native_id("62ccbd64-f22e-5647-b20e-7899aa39d766"))
        _ = staff.set_worktree(row.id, staff.PresentWorktree("natedev", self.unit_tree("alpha")), expected=row.worktree)
        stopped = unit_lookup.LabeledSession("alpha", unit_lookup.ClaudeNotRunning(),
                                        HerdrPlace("old-host", "w2:p3"), identity=unit_lookup.LiveSession(unit_membership("build-followups", "alpha").current_session))
        running = unit_lookup.LabeledSession("alpha",
            unit_lookup.LiveClaude("alpha", "62ccbd64-f22e-5647-b20e-7899aa39d766", "/fixture/socket", 4242),
            HerdrPlace("agents", "w1:p1"), identity=unit_lookup.LiveSession(unit_membership("build-followups", "alpha").current_session))
        order = Mock()
        with (patch.object(add_unit, "launched_unit", return_value=add_unit.LabeledSessionFound(stopped)),
              patch.object(sessions, "session_liveness", return_value=sessions.SessionNotLive()),
              patch.object(herdr, "close_agent") as closed,
              patch.object(herdr, "start_agent", wraps=herdr.start_agent) as started,
              patch.object(add_unit, "wait_for_remote_control", return_value=running) as waited):
            order.attach_mock(closed, "close")
            order.attach_mock(started, "start")
            result = self.successful("alpha", "docs/plans/given.md", "--resume", "62ccbd64-f22e-5647-b20e-7899aa39d766",
                                     "--cwd", str(prior))

        closed.assert_called_once_with("old-host", "w2:p3")
        started.assert_called_once()
        self.assertEqual(order.mock_calls[0][0], "close")
        self.assertEqual(order.mock_calls[1][0], "start")
        waited.assert_called_once()
        self.assertIn("alpha started:", result.stdout)
        row = unit_membership("build-followups", "alpha")
        self.assertEqual(row.worktree, staff.PresentWorktree("natedev", self.unit_tree("alpha")))
        self.assertEqual(self.git("rev-parse", "build-followups"), old_head)
        self.assertTrue((self.unit_tree("alpha")).is_dir())
        self.assertEqual(self.git("rev-parse", "alpha"),
                         self.git("rev-parse", "build-followups"))
        self.assertEqual(self.opened()[7], str(prior))
        arguments = self.agent_arguments()
        self.assertEqual(arguments[arguments.index("--resume") + 1], "62ccbd64-f22e-5647-b20e-7899aa39d766")
        self.assertIn("Run /unit:direct", self.opening_prompt())

    def test_resume_writes_trust_for_session_cwd_instead_of_worktree(self) -> None:
        prior = self.root / "untrusted-session"
        prior.mkdir()
        with fixture_claude_exec(self.root, self.opened):
            result = self.cli("alpha", "docs/plans/given.md", "--resume", "62ccbd64-f22e-5647-b20e-7899aa39d766",
                              "--cwd", str(prior), "--account", "claude2")
        self.assertEqual(result.returncode, 0, (result.stdout, result.stderr))
        with patch.dict(os.environ, self.env):
            self.assertIsInstance(herdr.claude_trust(prior, Path(self.env["HOME"]) / ".claude2/.claude.json"), herdr.Trusted)
        self.assertNotIn("trust anomaly:", result.stderr)
        self.assertIn("alpha started:", result.stdout)
        self.assertEqual(self.opened()[7], str(prior))

    def test_running_resume_refuses_before_any_launch_write(self) -> None:
        prior = self.root / "prior-session"
        prior.mkdir()
        started = sessions.process_start(os.getpid())
        assert started is not None
        self.write_resume_registry_record(started)
        document = self.doc.read_text()
        head = self.git("rev-parse", "HEAD")
        result = self.cli("alpha", "--resume", "62ccbd64-f22e-5647-b20e-7899aa39d766", "--cwd", str(prior))
        self.assertEqual(result.returncode, 2, (result.stdout, result.stderr))
        self.assertEqual(result.stderr, f"add_unit: session 62ccbd64-f22e-5647-b20e-7899aa39d766 already runs as pid {os.getpid()}. "
                         + "Run agents cast 62ccbd64-f22e-5647-b20e-7899aa39d766 unit alpha --showrunner build-followups.\n")
        self.assert_no_launch_change(document, head)
        self.assertEqual([row for row in self.herdr_calls() if row[2:4] not in (["session", "list"], ["pane", "list"], ["pane", "process-info"])], [])
        self.assertEqual(self.git("branch", "--list", "alpha", "alpha-worktree"), "")
        # Brief launches must refuse before their stub is written too.
        result = self.cli("alpha", "Repair the unit", "--resume", "62ccbd64-f22e-5647-b20e-7899aa39d766", "--cwd", str(prior))
        self.assertEqual(result.returncode, 2, (result.stdout, result.stderr))
        self.assertFalse((self.checkout / "docs/plans/build-followups-alpha.md").exists())
        self.assert_no_launch_change(document, head)
        self.assertEqual([row for row in self.herdr_calls() if row[2:4] not in (["session", "list"], ["pane", "list"], ["pane", "process-info"])], [])

    def test_resume_with_unreadable_process_identity_refuses_with_the_reason(self) -> None:
        prior = self.root / "prior-session"
        prior.mkdir()
        self.write_resume_registry_record("recorded-start")
        document = self.doc.read_text()
        head = self.git("rev-parse", "HEAD")
        with (patch.object(sessions, "process_start", return_value=None),
              patch.object(session_records, "process_start", return_value=None)):
            result = self.cli("alpha", "--resume", "62ccbd64-f22e-5647-b20e-7899aa39d766", "--cwd", str(prior))
        self.assertEqual(result.returncode, 2, (result.stdout, result.stderr))
        self.assertEqual(result.stderr, "add_unit: cannot tell whether session 62ccbd64-f22e-5647-b20e-7899aa39d766 runs: "
                         + f"process identity unreadable for pid {os.getpid()}\n")
        self.assert_no_launch_change(document, head)
        self.assertEqual([row for row in self.herdr_calls() if row[2:4] not in (["session", "list"], ["pane", "list"], ["pane", "process-info"])], [])

    def test_resume_with_stale_registry_identity_still_launches(self) -> None:
        prior = self.root / "prior-session"
        prior.mkdir()
        self.write_resume_registry_record("a-previous-process-start")
        result = self.successful("alpha", "--resume", "62ccbd64-f22e-5647-b20e-7899aa39d766", "--cwd", str(prior))
        self.assertIn("alpha started:", result.stdout)
        arguments = self.agent_arguments()
        self.assertEqual(arguments[arguments.index("--resume") + 1], "62ccbd64-f22e-5647-b20e-7899aa39d766")
        self.assertIn(str(prior), self.opened())
        starts = [row for row in self.herdr_calls() if fixture_claude_pane_launch(row)]
        self.assertEqual(len(starts), 1)

    def prepare_cast(self) -> list[str]:
        launch = add_unit.launch_session
        _, trace = self.prepare_attach()
        processes = sessions.session_processes

        def observed(identity: str) -> sessions.SessionProcesses | sessions.SessionLivenessUnknown:
            return sessions.SessionProcesses((202,)) if "launch" in trace else processes(identity)

        def start(*args: object, **kwargs: object) -> herdr.PromptSubmitOutcome:
            trace.append("launch")
            return cast(Callable[..., herdr.PromptSubmitOutcome], launch)(*args, **kwargs)

        _ = self.enterContext(patch.object(add_unit, "launch_session", side_effect=start))
        _ = self.enterContext(patch.object(sessions, "session_processes", side_effect=observed))
        _ = self.enterContext(patch.object(add_unit, "prove_claude_director"))
        _ = self.enterContext(patch.object(herdr, "reboot_lock_path", return_value=self.root / "reboot.lock"))
        return trace

    def cast_unit(self, *options: str, folder: Path, codex: bool = False,
                  by_id: bool = False) -> subprocess.CompletedProcess[str]:
        identity = "62ccbd64-f22e-5647-b20e-7899aa39d766"
        home = Path(self.env["HOME"]) / (".codex1" if codex else ".claude")
        settings = (models_registry.LaunchSettings("codex", "gpt-test", "high", "") if codex
                    else models_registry.LaunchSettings("claude", "opus-version", "xhigh", ""))
        process = pane_reader.NativeAgentProcess(pane_reader.EnvironmentThread(identity), "fixture",
                                                 {"CLAUDE_CONFIG_DIR": self.env["HOME"] + "/.claude"})
        source = herdr.ForegroundLaunch(process, ATTACH_SOURCE_PID, str(folder), [settings.kind])
        words = [identity, "unit", "alpha"] if by_id else ["alpha", "unit"]
        argv = ["cast", *words, "--showrunner", self.production_name, *options]
        def version(key: str, _home: Path) -> str:
            return key + "-version"

        with (patch.object(pane_launch, "native_sessions", return_value={identity}),
              patch.object(stop_resume, "producer_adoption_launch", return_value={"kind": settings.kind}),
              patch.object(stop_resume, "producer_conversation_profile", return_value=(settings, home)),
              patch.object(restart, "claude_account_version", side_effect=version),
              patch.object(herdr.Herdr, "foreground_launch", return_value=source),
              patch.object(herdr, "reboot_lock_path", return_value=self.root / "reboot.lock")):
            return invoke_cli(agents, lambda: agents.main(argv), argv, self.env, self.checkout, production_state=True)

    def test_cast_resumes_the_same_conversation_as_a_unit(self) -> None:
        trace = self.prepare_cast()
        self.write_agent_config(director="sonnet:high")
        folder = self.plan.parent
        self.prepare_herdr_launch("alpha", "--attach", "62ccbd64-f22e-5647-b20e-7899aa39d766", "--cwd", str(folder))
        result = self.cast_unit(folder=folder)
        self.assertEqual(result.returncode, 0, (result.stdout, result.stderr))
        self.assertEqual(trace, ["stop", "launch"])
        row = staff.initial_snapshot().by_current_session("62ccbd64-f22e-5647-b20e-7899aa39d766")
        assert row is not None
        self.assertEqual(row.name, "alpha")
        self.assertEqual(row.kind, "unit")
        self.assertEqual(row.parent, staff.ReportsTo(staff.showrunner_owner(self.production_name).id))
        self.assertEqual(row.current_session, "62ccbd64-f22e-5647-b20e-7899aa39d766")
        self.assertEqual(row.worktree, staff.PresentWorktree("natedev", self.unit_tree("alpha")))
        self.assertEqual(self.opened()[7], str(folder))
        args = self.agent_arguments()
        self.assertEqual(args[args.index("--resume") + 1], row.current_session)
        self.assertEqual(args[args.index("--model") + 1], "opus")
        self.assertEqual(args[args.index("--effort") + 1], "xhigh")
        self.assertIn("unit.alpha=claude:opus:xhigh", self.agent_config.read_text())
        self.assertIn("unit=claude:sonnet:high", self.agent_config.read_text())
        self.assertEqual(unit_config.read(self.unit_tree("alpha")),
                         unit_config.UnitConfig(unit_config.StandbyPlan(), unit_config.NoAppPort(), ()))
        self.assertIn("Unit alpha under build-followups, tab alpha, pane w1:p1", result.stdout)
        self.assertIn(f"Same conversation {row.current_session}, folder {folder}, worktree {self.unit_tree('alpha')}", result.stdout)
        before = self.staff.staff_state()
        again = self.cast_unit(folder=folder, by_id=True)
        self.assertEqual(again.returncode, 0, again.stderr)
        self.assertIn("is already unit alpha under build-followups", again.stdout)
        self.assertEqual(self.staff.staff_state(), before)
        self.assertEqual(trace, ["stop", "launch"])

    def check_cast_mode(self, mode: staff.CodeMode | staff.NoCodeMode) -> None:
        _ = self.prepare_cast()
        _ = write_registry(self.agent_config, replace_sections=("code_mode",), update=True)
        folder = self.plan.parent
        identity = "62ccbd64-f22e-5647-b20e-7899aa39d766"
        write_text_atomic(Path(self.env["HOME"]) / ".claude/projects/prior" / f"{identity}.jsonl",
                          json.dumps({"type": "repl-mode", "replMode": isinstance(mode, staff.CodeMode)}) + "\n")
        self.prepare_herdr_launch("alpha", "--attach", identity, "--cwd", str(folder))
        result = self.cast_unit(folder=folder)
        self.assertEqual(result.returncode, 0, (result.stdout, result.stderr))
        arguments = self.agent_arguments()
        self.assertEqual(arguments[arguments.index("--resume") + 1], identity)
        self.assertEqual(self.pane_environment().get("CLAUDE_CODE_EXPERIMENTAL_CODE_MODE"),
                         "1" if isinstance(mode, staff.CodeMode) else None)
        row = staff.initial_snapshot().by_current_session(identity)
        assert row is not None
        self.assertEqual(row.code_mode, mode)

    def test_cast_keeps_an_ordinary_conversation_without_code_mode(self) -> None:
        self.check_cast_mode(staff.NoCodeMode())

    def test_cast_keeps_a_code_mode_conversation_in_code_mode(self) -> None:
        self.check_cast_mode(staff.CodeMode())

    def test_cast_closes_the_source_pane_after_the_unit_opens_in_another_pane(self) -> None:
        _ = self.prepare_cast()
        folder = self.plan.parent
        identity = "62ccbd64-f22e-5647-b20e-7899aa39d766"
        self.prepare_herdr_launch("alpha", "--attach", identity, "--cwd", str(folder))
        command_terminal = herdr.Herdr.command_terminal

        def terminal(client: herdr.Herdr, pane: str) -> str:
            return "source-terminal" if pane == "w9:p9" else command_terminal(client, pane)

        with (patch.object(agent_cast, "resolve", return_value=("w9:p9", identity, "alpha")),
              patch.object(herdr.Herdr, "command_terminal", new=terminal),
              patch.object(herdr.Herdr, "close_tab_confirmed", return_value=True) as close):
            result = self.cast_unit(folder=folder)
        self.assertEqual(result.returncode, 0, (result.stdout, result.stderr))
        self.assertIn("tab alpha, pane w1:p1", result.stdout)
        close.assert_called_once_with("w9:p9", terminal="source-terminal")

    def test_cast_codex_recovers_the_same_client_after_a_launch_interruption(self) -> None:
        self.check_cast_interruption("alpha", True, "before prompt")

    def test_cast_repeats_after_each_interruption(self) -> None:
        for codex in (False, True):
            for index, step in enumerate(("profile", "client", "before prompt", "stopped", "confirmed", "cleanup")):
                with self.subTest(codex=codex, step=step):
                    self.check_cast_interruption(f"case{int(codex)}{index}", codex, step)

        self.check_cast_interruption("later", True, "appeared")

    def test_cast_restarts_an_enrolled_test_unit_after_prompt_delivery(self) -> None:
        from scripts.accounts.test_role_map import set_fixture_test_route

        self.use_test_production()
        set_fixture_test_route(Path(self.env["HOME"]), claude="claude2", codex="codex1")
        for codex in (False, True):
            with self.subTest(codex=codex):
                self.check_cast_interruption(f"sent{int(codex)}", codex, "sent")

    def check_cast_interruption(self, name: str, codex: bool, step: str) -> None:
        folder = self.plan.parent
        identity = fixture_runtime_id(name)
        self.prepare_herdr_launch(name, "--attach", identity, "--cwd", str(folder))
        home = Path(self.env["HOME"]) / (".codex1" if codex else ".claude2")
        selected = accounts.SelectableCodexAccount(home, "unit@example.invalid", "codex1")
        pane, terminal = "w1:p2", "cast-terminal"
        process = herdr.AgentProcessIdentity(199100, 123)
        native = pane_reader.NativeAgentProcess(pane_reader.EnvironmentThread(identity), "started", {})
        trace: list[str] = []
        arguments: list[str] = []
        prompts: list[str] = []
        times: list[datetime] = []
        family = "codex" if codex else "claude"
        settings = models_registry.LaunchSettings("codex", "gpt-test", "high", "") if codex else (
            models_registry.LaunchSettings("claude", "opus", "xhigh", ""))
        line = f"unit.{name}={family}:{settings.model}:{settings.effort}"
        screen = "Codex\n› \n  gpt-test high" if codex else "──────\n❯ \n──────"
        def current_pid() -> int:
            return process.pid if "launch" in trace else ATTACH_SOURCE_PID

        def foreground(_pane: str, _kind: str) -> herdr.ForegroundLaunch:
            return herdr.ForegroundLaunch(native, current_pid(), str(folder), [family])
        target = agent_cast.Target(pane, name, identity, settings, home, "codex1" if codex else "claude2")
        live = True
        interrupted = False
        save = agent_cast.save_profile
        complete = producer_creation.write_record
        write_log = add_unit.record

        def interrupt(at: str) -> None:
            nonlocal interrupted
            if not interrupted and step == at:
                interrupted = True
                raise OSError(f"interrupted at {at}")

        def saved(edit: models_registry.ConditionalProfileRows) -> models_registry.LaunchModelConfiguration:
            result = save(edit)
            interrupt("profile")
            return result

        def activity(_pane: str) -> herdr.PaneRunning | herdr.PaneAtShell:
            return herdr.PaneRunning(("codex",)) if live else herdr.PaneAtShell()

        def observe(_identity: str, _kind: str) -> herdr.LiveConversation | herdr.StoppedConversation:
            nonlocal live
            if step == "appeared" and interrupted and not live and trace == ["stop", "launch"]:
                live = True
                return herdr.StoppedConversation()
            return herdr.LiveConversation("codex", (current_pid(),)) if live else herdr.StoppedConversation()

        def liveness(_identity: str) -> sessions.LiveSessionProcess | sessions.SessionNotLive:
            return sessions.LiveSessionProcess(current_pid()) if live else sessions.SessionNotLive()

        def stop(session: str, kind: str = "claude", *, exact_native: bool = False,
                 on_target: Callable[[staff.SessionProcessGeneration], None] | None = None) -> stop_resume.Stopped:
            nonlocal live
            self.assertEqual((session, kind, exact_native), (identity, family, codex))
            if codex:
                assert on_target is not None
                on_target(staff.SessionProcessGeneration(current_pid(), native.started))
            self.assertIn(line, self.agent_config.read_text())
            trace.append("stop")
            live = False
            return stop_resume.Stopped(identity, current_pid())

        def start(*args: object, **kwargs: object) -> herdr.AgentLaunched:
            nonlocal live
            self.assertFalse(live)
            live = True
            trace.append("launch")
            configured = cast(member_launch.ConfiguredLaunch, kwargs["configured"])
            self.assertEqual(configured.bound_home, home)
            environment = cast(herdr.PreparedAgentEnvironment, args[2]).env if codex else cast(dict[str, str], args[4])
            intent = member_launch.bound_unit_launch(environment)
            assert isinstance(intent, member_launch.UnitLaunchIntent)
            self.assertEqual(intent.checkout, folder.resolve())
            if not codex:
                self.assertEqual(args[3], str(folder))
            if step == "sent":
                record = staff.authority_snapshot()
                member = member_launch.launch_member(settings.kind, cast(list[str], args[4] if codex else kwargs["agent_arguments"]),
                                                      environment, folder, "natedev")
                if trace.count("launch") == 1:
                    self.assertIsInstance(member, member_launch.LaunchWithoutStaff)
                    owner = models_registry.prospective_unit_owner(name, intent.parent_id, intent.intent_id, record)
                else:
                    assert isinstance(member, staff.StaffRow)
                    _ = accounts.validate_unit_launch_account(intent, record=record, member=member)
                    self.assertEqual(member_launch.configured_launch(member.id, intent=intent), configured)
                    owner = models_registry.resolve_profile_owner("unit", member.id, record)
                    assert isinstance(owner, models_registry.EnrolledProfileOwner)
                self.assertEqual(owner.enrollment_revision, intent.enrollment_revision)
            if codex:
                self.assertEqual(cast(herdr.ExistingPane, args[1]).pane, pane)
                self.assertEqual(cast(herdr.PreparedAgentEnvironment, args[2]).directory, folder)
                self.assertEqual(args[3], "codex")
                arguments[:] = cast(list[str], args[4])
                if step == "appeared" and not interrupted:
                    live = False
                    interrupt("appeared")
                interrupt("client")
                return herdr.AgentLaunched(pane, herdr.PromptSubmissionNotRequired())
            arguments[:] = cast(list[str], kwargs["agent_arguments"])
            interrupt("client")
            if isinstance(kwargs["opening"], herdr.NoOpeningPrompt):
                return herdr.AgentLaunched(pane, herdr.PromptSubmissionNotRequired())
            opening = cast(herdr.OpeningPrompt, kwargs["opening"])
            _ = opening.before_prompt(herdr.SessionTranscript(home, identity))
            outcome = herdr.Herdr("agents").submit_opening_prompt(pane, opening, datetime.now(UTC), 1000)
            return herdr.AgentLaunched(pane, outcome)

        def send(_pane: str, text: str) -> None:
            nonlocal live
            if step == "stopped" and not interrupted:
                live = False
                interrupt("stopped")
            interrupt("before prompt")
            prompts.append(text)
            times.append(datetime.now(UTC))

        def turns(cursor: herdr.TranscriptCursor) -> list[tuple[datetime, dict[str, object]]]:
            return [(at, {"type": "user", "content": text}) for at, text in zip(times, prompts, strict=True)
                    if at >= cursor.since]

        def confirmed(path: Path, fields: Mapping[str, object]) -> None:
            nonlocal live
            if "completed_pane" in fields:
                if step == "sent" and not interrupted:
                    live = False
                    interrupt("sent")
                interrupt("confirmed")
            complete(path, fields)

        def log(request: add_unit.UnitLaunchConfiguration) -> None:
            interrupt("cleanup")
            write_log(request)

        def labeled(_request: add_unit.UnitLaunch) -> add_unit.LabeledSessionFound | add_unit.NoLabeledSession:
            if not live:
                return add_unit.NoLabeledSession()
            return add_unit.LabeledSessionFound(unit_lookup.LabeledSession(name,
                unit_lookup.LiveClaude(name, identity, str(home), process.pid), HerdrPlace("agents", pane),
                identity=unit_lookup.LiveSession(identity)))

        entry = pane_launch.launch(pane, identity, str(folder), {"CODEX_HOME": str(home)}, ["codex"], kind="codex")
        entry.update(pid=process.pid, proc_start=native.started)
        verified = add_unit.VerifiedCodexLaunch(HerdrPlace("agents", pane), herdr.SessionTranscript(home, identity), entry, arguments)
        before = self.cast_state(), self.agent_config.read_bytes()
        recipient = herdr.PromptRecipientProcess(process.pid, native.started)
        with ExitStack() as stack:
            _ = stack.enter_context(patch.object(agent_cast, "resolve", return_value=(pane, identity, name)))
            _ = stack.enter_context(patch.object(agent_cast, "observe", return_value=target))
            _ = stack.enter_context(patch.object(agent_cast, "save_profile", side_effect=saved))
            _ = stack.enter_context(patch.object(herdr.Herdr, "foreground_launch", side_effect=foreground))
            _ = stack.enter_context(patch.object(herdr, "reboot_lock_path", return_value=self.root / "reboot.lock"))
            _ = stack.enter_context(patch.object(herdr.Herdr, "readiness", return_value={"agent_status": herdr.AgentStatus.DONE, "interactive_ready": True}))
            _ = stack.enter_context(patch.object(herdr.Herdr, "_visible_screen", return_value=screen))
            _ = stack.enter_context(patch.object(accounts, "select_unit_codex_account", return_value=selected))
            _ = stack.enter_context(patch.object(accounts, "checked_codex_account", return_value=selected))
            _ = stack.enter_context(patch.object(herdr, "read_conversation", side_effect=observe))
            _ = stack.enter_context(patch.object(sessions, "session_liveness", side_effect=liveness))
            def attach(session: str, pid: int) -> add_unit.RunningSessionHandoff:
                return add_unit.RunningSessionHandoff(session, pid, "started", "fixture")

            _ = stack.enter_context(patch.object(add_unit, "attach_source", side_effect=attach))
            _ = stack.enter_context(patch.object(add_unit, "require_stopped_session"))
            _ = stack.enter_context(patch.object(add_unit, "launched_unit", side_effect=labeled))
            _ = stack.enter_context(patch.object(add_unit, "prove_claude_director"))
            _ = stack.enter_context(patch.object(add_unit, "finish_attach", return_value=process.pid))
            _ = stack.enter_context(patch.object(stop_resume, "stop", side_effect=stop))
            _ = stack.enter_context(patch.object(herdr, "start_server"))
            _ = stack.enter_context(patch.object(herdr.Herdr, "open_tab", return_value=pane))
            _ = stack.enter_context(patch.object(herdr.Herdr, "command_terminal", return_value=terminal))
            _ = stack.enter_context(patch.object(herdr, "launch_prepared_agent", side_effect=start))
            _ = stack.enter_context(patch.object(herdr, "launch_agent", side_effect=start))
            _ = stack.enter_context(patch.object(herdr.Herdr, "pane_row", return_value={"terminal_id": terminal}))
            _ = stack.enter_context(patch.object(herdr.Herdr, "pane_activity", side_effect=activity))
            _ = stack.enter_context(patch.object(add_unit, "complete_codex_first_turn", return_value=(verified, process)))
            _ = stack.enter_context(patch.object(add_unit, "claimed_codex_process", return_value=process))
            _ = stack.enter_context(patch.object(herdr.Herdr, "pane_agent_process", return_value=process))
            _ = stack.enter_context(patch.object(pane_reader, "native_process", return_value=native))
            _ = stack.enter_context(patch.object(herdr, "local_process_generation_matches", return_value=True))
            _ = stack.enter_context(patch.object(herdr.Herdr, "submit_opening_prompt", SUBMIT_OPENING))
            _ = stack.enter_context(patch.object(herdr.Herdr, "wait_for_prompt_input", return_value=herdr.PromptInputReady(screen, True, codex)))
            _ = stack.enter_context(patch.object(herdr, "check_target", return_value=True))
            _ = stack.enter_context(patch.object(herdr, "prompt_recipient_process", return_value=recipient))
            _ = stack.enter_context(patch.object(herdr.Herdr, "_codex_prompt_recipient", return_value=recipient))
            _ = stack.enter_context(patch.object(herdr.TranscriptCursor, "read_turns", turns))
            _ = stack.enter_context(patch.object(stop_resume.CodexProducerPromptCursor, "read_turns", turns))
            _ = stack.enter_context(patch.object(herdr.Herdr, "_prompt", side_effect=send))
            _ = stack.enter_context(patch.object(producer_creation, "write_record", side_effect=confirmed))
            _ = stack.enter_context(patch.object(add_unit, "record", side_effect=log))
            words = ["cast", identity, "unit", name, "--showrunner", self.production_name]
            def invoke(argv: list[str]) -> subprocess.CompletedProcess[str]:
                return invoke_cli(agents, lambda: agents.main(argv), argv, self.env, self.checkout, production_state=True)
            preview = invoke([*words, "--dry-run"])
            self.assertEqual(preview.returncode, 0, preview.stderr)
            self.assertIn(line, preview.stdout)
            self.assertIn(f"model {settings.model}, effort {settings.effort}", preview.stdout)
            self.assertEqual((self.cast_state(), self.agent_config.read_bytes()), before)
            self.assertEqual(trace, [])
            first = invoke(words)
            self.assertIn(f"interrupted at {step}", first.stderr)
            command = shlex.split(first.stdout.split("If the cast stops, run ")[1].splitlines()[0])
            self.assertEqual(command[:len(words)+1], ["agents", *words])
            if step == "appeared":
                opening = self.checkout / f".git/add-unit-openings/{name}.json"
                evidence = opening.read_bytes(), self.cast_state(), self.agent_config.read_bytes()
                retry = invoke(command[1:])
                self.assertIn("Repeat the cast command.", retry.stderr)
                self.assertEqual((opening.read_bytes(), self.cast_state(), self.agent_config.read_bytes()), evidence)
                self.assertEqual(trace, ["stop", "launch"])
            result = invoke(command[1:])
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            self.assertIn(f"Unit {name} under build-followups, tab {name}, pane {pane}", result.stdout)
            self.assertIn(f"Same conversation {identity}, folder {folder}, worktree {self.unit_tree(name)}", result.stdout)
        expected = ["stop", "launch"]
        if step in ("client", "appeared"):
            expected *= 2
        elif step in ("stopped", "sent"):
            expected.append("launch")
        self.assertEqual(trace, expected)
        self.assertTrue(live)
        self.assertEqual(arguments[arguments.index("resume" if codex else "--resume") + 1], identity)
        self.assertEqual(arguments[arguments.index("--model") + 1], settings.model)
        self.assertEqual(len(prompts), 1)
        if codex:
            self.assertEqual(arguments[-2:], ["resume", identity])
            self.assertIn('model_reasoning_effort="high"', arguments)
            self.assertIn("$unit-direct", prompts[0])
        row = staff.initial_snapshot().by_current_session(identity)
        assert row is not None
        self.assertEqual((row.name, row.parent), (name, staff.ReportsTo(staff.showrunner_owner(self.production_name).id)))
        self.assertEqual(self.agent_config.read_text().count(line), 1)
        self.assertFalse((self.checkout / ".git/add-unit-openings" / f"{name}.json").exists())
        self.assertFalse(list((self.checkout / ".git/add-unit-intents").glob(f"*/{name}.json")))
        self.assertFalse(list(Path(self.env["HERDR_PANE_RECORD_DIR"]).glob(".unit-cast-*")))

    def test_cast_recovery_command_resumes_after_the_stop(self) -> None:
        trace = self.prepare_cast()
        folder = self.plan.parent
        identity = "62ccbd64-f22e-5647-b20e-7899aa39d766"
        with patch.object(add_unit, "require_stopped_session", side_effect=OSError("interrupted after stop")):
            result = self.cast_unit("--unit-type", "style", "--plan", "./docs/plans/given.md", folder=folder)
        self.assertEqual(result.returncode, 1, result.stderr)
        self.assertEqual(trace, ["stop"])
        self.assertIsNone(staff.initial_snapshot().by_current_session(identity))
        command = shlex.split(result.stdout.split("If the cast stops, run ")[1].splitlines()[0])
        self.assertEqual(command[:5], ["agents", "cast", identity, "unit", "alpha"])
        command[command.index("--plan") + 1] = "./docs/plans/given.md"
        other = fixture_member("test_showrunner", name="other")
        _ = fixture_member("test_unit", name="alpha", parent=other.id, runtime_id=fixture_runtime_id("late-alpha"))
        _ = write_registry(self.agent_config, {"roles": {"unit.alpha": "claude:sonnet:high"}})
        self.prepare_herdr_launch("alpha", "docs/plans/given.md", "--unit-type", "style", "--resume", identity, "--cwd", str(folder))
        with patch.object(add_unit, "wait_for_remote_control"):
            resumed = invoke_cli(agents, lambda: agents.main(command[1:]), command[1:], self.env, self.checkout, production_state=True)
        self.assertEqual(resumed.returncode, 0, resumed.stdout + resumed.stderr)
        self.assertIn("unit.alpha=claude:sonnet:high", self.agent_config.read_text())
        self.assertIn("unit.build-followups/alpha=claude:opus:xhigh", self.agent_config.read_text())
        self.assertEqual(trace, ["stop", "launch"])
        row = unit_membership(self.production_name, "alpha")
        self.assertEqual((row.current_session, row.unit_type), (identity, staff.UnitDetails("style")))
        self.assertEqual(self.opened()[7], str(folder))

    def test_cast_finishes_a_pending_opening(self) -> None:
        trace = self.prepare_cast()
        folder = self.plan.parent
        identity = "62ccbd64-f22e-5647-b20e-7899aa39d766"
        self.prepare_herdr_launch("alpha", "--attach", identity, "--cwd", str(folder))
        with patch.object(herdr.Herdr, "submit_opening_prompt", side_effect=RuntimeError("before prompt")):
            result = self.cast_unit(folder=folder)
        self.assertEqual(result.returncode, 1, result.stderr)
        self.assertEqual(trace, ["stop", "launch"])
        command = shlex.split(result.stdout.split("If the cast stops, run ")[1].splitlines()[0])
        opening = self.checkout / ".git/add-unit-openings/alpha.json"
        saved = opening.read_bytes()
        marked = unit_lookup.LabeledSession("alpha", unit_lookup.LiveClaude("alpha", identity, "/fixture", 1234),
                                            HerdrPlace("agents", "w1:p1"), identity=unit_lookup.LiveSession(identity))
        with (patch.object(sessions, "session_liveness", return_value=sessions.LiveSessionProcess(1234)),
              patch.object(add_unit, "launched_unit", return_value=add_unit.LabeledSessionFound(marked)),
              patch.object(add_unit, "wait_for_remote_control", return_value=marked)):
            preview = self.cast_unit("--dry-run", folder=folder, by_id=True)
            self.assertEqual(preview.returncode, 0, preview.stderr)
            self.assertIn("Finish the pending opening for unit alpha under build-followups.", preview.stdout)
            self.assertEqual(opening.read_bytes(), saved)
            with patch.object(herdr.Herdr, "submit_opening_prompt", side_effect=RuntimeError("before prompt")):
                retry = invoke_cli(agents, lambda: agents.main(command[1:]), command[1:], self.env, self.checkout, production_state=True)
            self.assertIn("before prompt", retry.stderr)
            finished = self.cast_unit(folder=folder, by_id=True)
            self.assertEqual(finished.returncode, 0, finished.stdout + finished.stderr)
            self.assertNotIn("is already unit", finished.stdout)
            self.assertFalse(opening.exists())
            self.assertEqual(trace, ["stop", "launch"])

    def test_cast_recovery_command_resumes_a_stopped_pending_opening(self) -> None:
        trace = self.prepare_cast()
        folder = self.plan.parent
        identity = "62ccbd64-f22e-5647-b20e-7899aa39d766"
        self.prepare_herdr_launch("alpha", "--attach", identity, "--cwd", str(folder))
        with patch.object(herdr.Herdr, "submit_opening_prompt", side_effect=RuntimeError("before prompt")):
            result = self.cast_unit(folder=folder)
        self.assertEqual(result.returncode, 1, result.stderr)
        command = shlex.split(result.stdout.split("If the cast stops, run ")[1].splitlines()[0])
        opening = self.checkout / ".git/add-unit-openings/alpha.json"
        self.assertTrue(opening.exists())
        plain = ["--production", self.production_name, "--resume", identity, "--cwd", str(folder), "--", "alpha"]
        with patch.object(sessions, "session_liveness", return_value=sessions.SessionNotLive()):
            refused = invoke_cli(add_unit, lambda: add_unit.main(plain), plain, self.env, self.checkout, production_state=True)
        self.assertIn(f"resumes in {folder}; its staff row names {self.unit_tree('alpha')}", refused.stderr)
        self.prepare_herdr_launch("alpha", "--resume", identity, "--cwd", str(folder))
        with (patch.object(sessions, "session_liveness", return_value=sessions.SessionNotLive()),
              patch.object(add_unit, "launched_unit", return_value=add_unit.NoLabeledSession()),
              patch.object(add_unit, "wait_for_remote_control")):
            resumed = invoke_cli(agents, lambda: agents.main(command[1:]), command[1:], self.env, self.checkout, production_state=True)
        self.assertEqual(resumed.returncode, 0, resumed.stdout + resumed.stderr)
        self.assertEqual(trace, ["stop", "launch", "launch"])
        self.assertEqual(self.agent_config.read_text().count("unit.alpha=claude:opus:xhigh"), 1)
        self.assertEqual(unit_membership(self.production_name, "alpha").current_session, identity)
        self.assertFalse(opening.exists())

    def cast_state(self) -> tuple[tuple[bytes, int], bytes, bytes, str, str]:
        return (self.staff.staff_state(), self.plan.read_bytes(), self.doc.read_bytes(),
                self.git("show-ref"), self.git("worktree", "list", "--porcelain"))

    def test_cast_preserves_the_other_kind_of_unit_and_an_ordinary_opening(self) -> None:
        trace = self.prepare_cast()
        other = fixture_member("test_showrunner", name="other")
        _ = fixture_member("test_unit", name="alpha", parent=other.id, runtime_id=fixture_runtime_id("other-alpha"))
        self.prepare_herdr_launch("alpha", "--attach", "62ccbd64-f22e-5647-b20e-7899aa39d766", "--cwd", str(self.plan.parent))
        opening = self.checkout / ".git/add-unit-openings/alpha.json"
        opening.parent.mkdir(parents=True, exist_ok=True)
        saved = json.dumps({"session_id": "62ccbd64-f22e-5647-b20e-7899aa39d766"})
        _ = opening.write_text(saved)
        refused = self.cast_unit(folder=self.plan.parent)
        self.assertIn("Repeat the original add_unit.py command", refused.stdout)
        self.assertEqual(opening.read_text(), saved)
        self.assertEqual(trace, [])
        opening.unlink()
        _ = write_registry(self.agent_config, {"roles": {"unit.alpha": "claude:sonnet:high"}})
        result = self.cast_unit(folder=self.plan.parent)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("unit.alpha=claude:sonnet:high", self.agent_config.read_text())
        self.assertIn("unit.build-followups/alpha=claude:opus:xhigh", self.agent_config.read_text())

    def test_cast_refuses_a_test_unit_with_a_live_namesake_before_the_stop(self) -> None:
        from scripts.accounts.test_role_map import set_fixture_test_route

        self.use_test_production()
        set_fixture_test_route(Path(self.env["HOME"]), claude="claude2")
        other = fixture_member("showrunner", name="other")
        _ = fixture_member("unit", name="alpha", parent=other.id, runtime_id=fixture_runtime_id("live-alpha"))
        trace = self.prepare_cast()
        before = self.cast_state(), self.agent_config.read_bytes()
        for flags in (("--dry-run",), ()):
            result = self.cast_unit(*flags, folder=self.plan.parent)
            self.assertIn("alpha: another staff row has this name", result.stderr)
            self.assertEqual((self.cast_state(), self.agent_config.read_bytes()), before)
            self.assertEqual(trace, [])
            self.assertFalse(list(Path(self.env["HERDR_PANE_RECORD_DIR"]).glob(".unit-cast-*")))

    def test_cast_stops_a_session_with_an_open_turn_or_form(self) -> None:
        trace = self.prepare_cast()
        folder = self.plan.parent
        turn = {"agent get": json.dumps({"result": {"agent": {"agent_status": "working"}}})}
        form = {f"--session {herdr.SHARED_SESSION} pane read w1:p1 --source visible --format ansi":
                "Do you trust this folder?\n❯ 1. Yes\n  2. No"}
        for screen, options, stopped in ((form, ("--dry-run",), False), (turn, ("--dry-run",), False), (turn, (), True)):
            with self.subTest(screen=screen, options=options):
                self.herdr_overrides = {call: CommandResponse(code=0, stdout=text) for call, text in screen.items()}
                self.prepare_herdr_launch("alpha", "--attach", "62ccbd64-f22e-5647-b20e-7899aa39d766", "--cwd", str(folder))
                result = self.cast_unit(*options, folder=folder)
                self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                self.assertEqual(trace, ["stop", "launch"] if stopped else [])

    def test_cast_refuses_before_the_stop_or_any_unit_change(self) -> None:
        trace = self.prepare_cast()
        identity = "62ccbd64-f22e-5647-b20e-7899aa39d766"
        prepared = add_unit.prepare_unit_profile

        def other_profile(*args: object, family: models_registry.ProfileFamily) -> add_unit.UnitProfilePreparation | None:
            self.assertEqual(family, "assigned")
            result = cast(Callable[..., add_unit.UnitProfilePreparation | None], prepared)(*args, family=family)
            assert result is not None
            settings = models_registry.LaunchSettings("claude", "sonnet", "high", "")
            return result._replace(profile=result.profile._replace(settings=settings))

        for case, reason in (
            ("repository", "Choose a session in the repository for build-followups"),
            ("profile", "alpha would start with sonnet high, but its session uses opus xhigh. "
             + f"Run agents cast {identity} unit NEW_NAME --showrunner build-followups."),
            ("role", "already producer desk"),
            ("parent", "/showrunner:transfer_unit"),
        ):
            with self.subTest(case=case):
                if case == "role":
                    desk = fixture_member("producer", name="desk")
                    _ = staff.update_current_session(desk.current_session, staff.native_id(identity))
                elif case == "parent":
                    _ = staff.update_current_session(staff.native_id(identity), staff.native_id(fixture_runtime_id("replacement")))
                    other = showrunner_relationship("other")
                    _ = fixture_member("unit", name="alpha", parent=other.id, runtime_id=identity)
                before = self.cast_state()
                prepare = patch.object(add_unit, "prepare_unit_profile", side_effect=other_profile if case == "profile" else prepared)
                with prepare:
                    result = self.cast_unit(folder=self.origin if case == "repository" else self.plan.parent)
                self.assertEqual(result.returncode, 2, (result.stdout, result.stderr))
                self.assertIn(reason, result.stderr)
                self.assertEqual(trace, [])
                self.assertEqual(self.cast_state(), before)
                with patch.dict(os.environ, self.env):
                    self.assertIsInstance(sessions.session_liveness(identity), sessions.LiveSessionProcess)

    def test_cast_preview_checks_the_plan_without_a_stop_or_write(self) -> None:
        trace = self.prepare_cast()
        folder = self.plan.parent
        extra = ("docs/plans/phase one.md", "PLAN")
        for path in extra:
            _ = (self.checkout / path).write_text(self.plan.read_text())
        _ = self.git("add", "--", *extra)
        _ = self.git("commit", "-m", "Add explicit plan paths")
        link = Path(self.env["HOME"]) / ".claude2/commands"
        link.unlink()
        before = self.cast_state()
        registry = self.agent_config.read_bytes()
        for plan in ("docs/plans/given.md", *extra, "docs/plans/missing.md"):
            with self.subTest(plan=plan):
                result = self.cast_unit("--plan", plan, "--unit-type", "style", "--dry-run", folder=folder, by_id=True)
                self.assertEqual(self.agent_config.read_bytes(), registry)
                if plan.endswith("missing.md"):
                    self.assertEqual(result.returncode, 2, result.stderr)
                    self.assertIn("missing on build-followups", result.stderr)
                else:
                    self.assertEqual(result.returncode, 0, result.stderr)
                    self.assertEqual(result.stdout,
                        "unit.alpha=claude:opus:xhigh\n"
                        + f"Session 62ccbd64-f22e-5647-b20e-7899aa39d766, tab alpha, pane w1:p1, folder {folder}\n"
                        + f"Unit alpha, showrunner build-followups, type style, plan {plan}\n"
                        + f"Branch alpha, worktree {self.unit_tree('alpha')}\n"
                        + "Account claude -> claude2, model opus, effort xhigh\n")
                self.assertEqual(trace, [])
                self.assertEqual(self.cast_state(), before)
                self.assertFalse(link.is_symlink())
                self.assertFalse(self.unit_tree("alpha").exists())
                self.assertFalse((self.root / "reboot.lock").exists())

    def test_attach_stops_then_launches_once_with_staff_marks_and_finishes(self) -> None:
        prior, trace = self.prepare_attach()
        identity = "62ccbd64-f22e-5647-b20e-7899aa39d766"
        transcript = Path(self.env["HOME"]) / ".claude/projects/prior" / f"{identity}.jsonl"
        write_text_atomic(transcript, json.dumps({"type": "assistant", "message": {"model": "sonnet"}}) + "\n")
        stop_for_attach = add_unit.stop_for_attach

        def stop(source: add_unit.RunningSessionHandoff) -> None:
            stop_for_attach(source)
            with transcript.open("a") as stream:
                _ = stream.write(json.dumps({"type": "assistant", "message": {"model": "opus"},
                                             "effort": "xhigh"}) + "\n")

        with patch.object(add_unit, "stop_for_attach", side_effect=stop):
            result = self.successful("alpha", "--unit-type", "merge", "--attach",
                                     identity, "--cwd", str(prior))
        self.assertEqual(trace, ["stop", "launch"])
        starts = [row for row in self.herdr_calls() if fixture_claude_pane_launch(row)]
        self.assertEqual(len(starts), 1)
        arguments = self.agent_arguments()
        self.assertEqual(arguments[arguments.index("--resume") + 1], "62ccbd64-f22e-5647-b20e-7899aa39d766")
        self.assertEqual(arguments[:4], ["--model", "opus", "--effort", "xhigh"])
        self.assertFalse(any(key.startswith("SHOWRUNNER_") for key in self.pane_environment()))
        self.assertIn(str(prior), self.opened())
        self.assertIn("attached 62ccbd64-f22e-5647-b20e-7899aa39d766 as alpha: one process, pid 202", result.stdout)
        row = unit_membership("build-followups", "alpha")
        self.assertEqual(row.unit_type, staff.UnitDetails("merge"))
        self.assertIn("Load /unit:merge before waiting for orders.", self.opening_prompt())
        self.assertEqual(row.worktree, staff.PresentWorktree("natedev", self.unit_tree("alpha")))
        self.assertNotIn("STAFF_ID", self.pane_environment())
        arguments = self.agent_arguments()
        self.assertEqual(arguments[arguments.index("--resume") + 1], row.current_session)
        # No remit and no unit record: the attached unit waits on standby (List 672).
        self.assertEqual(unit_config.read(self.unit_tree("alpha")),
                         unit_config.UnitConfig(unit_config.StandbyPlan(), unit_config.NoAppPort(), ()))

    def test_attach_requires_cwd_supported_mode_and_exclusive_session_flag(self) -> None:
        document, head = self.doc.read_text(), self.git("rev-parse", "HEAD")
        cases = ((["--attach", "62ccbd64-f22e-5647-b20e-7899aa39d766"], "--attach and --cwd"),
                 (["repair", "--attach", "62ccbd64-f22e-5647-b20e-7899aa39d766", "--cwd", str(self.root)], "--attach cannot take a brief"),
                 (["--attach", "62ccbd64-f22e-5647-b20e-7899aa39d766", "--resume", "other", "--cwd", str(self.root)], "not allowed"))
        for arguments, message in cases:
            with self.subTest(arguments=arguments):
                result = self.cli("alpha", *arguments)
                self.assertEqual(result.returncode, 2, (result.stdout, result.stderr))
                self.assertIn(message, result.stderr)
                self.assert_no_launch_change(document, head)

    def test_attach_refuses_absent_and_unknown_sessions_before_writes(self) -> None:
        prior = self.root / "prior-session"
        prior.mkdir()
        document, head = self.doc.read_text(), self.git("rev-parse", "HEAD")
        for liveness, reason in ((sessions.SessionNotLive(), "session 62ccbd64-f22e-5647-b20e-7899aa39d766 does not run; use --resume"),
                                 (sessions.SessionLivenessUnknown("registry permission denied"), "registry permission denied")):
            with (self.subTest(reason=reason), patch.object(sessions, "session_liveness", return_value=liveness),
                  patch.object(stop_resume, "stop") as shutdown):
                result = self.cli("alpha", "--attach", "62ccbd64-f22e-5647-b20e-7899aa39d766", "--cwd", str(prior))
                self.assertEqual(result.returncode, 2, (result.stdout, result.stderr))
                self.assertIn(reason, result.stderr)
                shutdown.assert_not_called()
                self.assert_no_launch_change(document, head)

    def test_attach_refuses_process_still_registered_after_stop(self) -> None:
        prior, trace = self.prepare_attach(after_stop=(303,))
        result = self.cli("alpha", "--attach", "62ccbd64-f22e-5647-b20e-7899aa39d766", "--cwd", str(prior))
        self.assertEqual(result.returncode, 2, (result.stdout, result.stderr))
        self.assertIn("processes still run after shutdown; pids found: [303]", result.stderr)
        self.assertEqual(trace, ["stop"])

    def test_attach_checks_old_pid_even_after_registry_record_disappears(self) -> None:
        prior, trace = self.prepare_attach()
        with patch.object(sessions, "process_liveness", return_value=sessions.LiveSessionProcess(os.getpid())):
            result = self.cli("alpha", "--attach", "62ccbd64-f22e-5647-b20e-7899aa39d766", "--cwd", str(prior))
        self.assertEqual(result.returncode, 2, (result.stdout, result.stderr))
        self.assertIn(f"pids found: [{os.getpid()}]", result.stderr)
        self.assertEqual(trace, ["stop"])

    def test_attach_reports_duplicate_processes_after_launch_without_touching_them(self) -> None:
        prior, trace = self.prepare_attach(after_launch=(202, 303))
        result = self.cli("alpha", "docs/plans/given.md", "--attach", "62ccbd64-f22e-5647-b20e-7899aa39d766", "--cwd", str(prior))
        self.assertEqual(result.returncode, 2, (result.stdout, result.stderr))
        self.assertEqual(trace, ["stop", "launch"])
        self.assertIn("ATTACH UNPROVEN", result.stderr)
        self.assertIn("pids found: [202, 303]", result.stderr)
        self.assertNotIn("attached 62ccbd64-f22e-5647-b20e-7899aa39d766 as", result.stdout)
        self.assertEqual(len([row for row in self.herdr_calls() if fixture_claude_pane_launch(row)]), 1)
        self.assertEqual([row for row in self.herdr_calls() if row[2:4] in (["agent", "stop"], ["server", "stop"])], [])

    def test_a_resume_in_its_row_worktree_off_the_naming_pattern_launches_there(self) -> None:
        """hana's startup-polish row predates the naming rule (2026-10-19); its resume was refused."""
        recorded = self.commit_row_off_the_naming_pattern()
        result = self.cli("trunk", "docs/plans/given.md", "--resume", "62ccbd64-f22e-5647-b20e-7899aa39d766",
                          "--cwd", str(recorded), "--config-dir", str(Path(self.env["HOME"]) / ".claude2"))
        # The fixture marks only alpha, so the launch ends at the mark wait, after the row check.
        self.assertNotIn("Worktree is", result.stderr)
        self.assertEqual(self.opened()[self.opened().index("--cwd") + 1], str(recorded))

    def test_a_resume_outside_its_row_worktree_is_refused_with_exit_two(self) -> None:
        recorded = self.commit_row_off_the_naming_pattern()
        elsewhere = self.root / "elsewhere"
        elsewhere.mkdir()
        document = self.doc.read_text()
        head = self.git("rev-parse", "HEAD")
        result = self.cli("trunk", "docs/plans/given.md", "--resume", "62ccbd64-f22e-5647-b20e-7899aa39d766",
                          "--cwd", str(elsewhere), "--config-dir", str(Path(self.env["HOME"]) / ".claude2"))
        self.assertEqual(result.returncode, 2, (result.stdout, result.stderr))
        self.assertEqual(result.stderr,
                         f"add_unit: unit trunk resumes in {elsewhere.resolve()}; its staff row names {recorded}\n")
        self.assert_no_launch_change(document, head)

    def test_retired_plan_resume_refuses_admission(self) -> None:
        prior = self.root / "prior-session"
        prior.mkdir()
        row = unit_membership("build-followups", "alpha")
        row = staff.update_current_session(row.current_session, staff.native_id("62ccbd64-f22e-5647-b20e-7899aa39d766"))
        row = staff.set_worktree(row.id, staff.RemovedWorktree("natedev", self.unit_tree("alpha")), expected=row.worktree)
        before = self.repository_state()
        head = self.git("rev-parse", "HEAD")

        with patch.object(add_unit, "ensure_worktree") as worktree_step:
            result = self.cli("alpha", "docs/plans/given.md", "--resume", "62ccbd64-f22e-5647-b20e-7899aa39d766",
                              "--cwd", str(prior))

        self.assertEqual(result.returncode, 2, result.stdout + result.stderr)
        self.assertEqual(result.stderr, f"add_unit: unit alpha has a removed worktree. Use agents retire {row.id} to free the name.\n")
        worktree_step.assert_not_called()
        starts = [row for row in self.herdr_calls() if fixture_claude_pane_launch(row)]
        self.assertEqual(starts, [])
        self.assertEqual(staff.by_id(row.id), row)
        self.assertEqual(self.repository_state(), before)
        self.assertEqual(self.git("rev-parse", "HEAD"), head)
        self.assertFalse((self.unit_tree("alpha")).exists())

    def test_retired_permanent_resume_keeps_the_existing_branch_and_refuses_admission(self) -> None:
        prior = self.root / "prior-session"
        prior.mkdir()
        _ = self.git("branch", "alpha-worktree")
        row = unit_membership("build-followups", "alpha")
        row = staff.update_current_session(row.current_session, staff.native_id("62ccbd64-f22e-5647-b20e-7899aa39d766"))
        row = staff.set_worktree(row.id, staff.RemovedWorktree("natedev", self.unit_tree("alpha")), expected=row.worktree)
        before = self.repository_state()

        result = self.cli("alpha", "--resume", "62ccbd64-f22e-5647-b20e-7899aa39d766", "--cwd", str(prior))

        self.assertEqual(result.returncode, 2, result.stdout + result.stderr)
        self.assertEqual(result.stderr, f"add_unit: unit alpha has a removed worktree. Use agents retire {row.id} to free the name.\n")
        self.assertFalse(any(fixture_claude_pane_launch(call) for call in self.herdr_calls()))
        self.assertEqual(staff.by_id(row.id), row)
        self.assertEqual(self.repository_state(), before)
        self.assertFalse((self.unit_tree("alpha")).exists())

    def test_retired_as_built_plan_resumes_without_a_production_header(self) -> None:
        plan = "docs/as-built/alpha.md"
        path = self.checkout / plan
        path.parent.mkdir(parents=True)
        _ = path.write_text("# Alpha as built\n\nThe plan is complete.\n", encoding="utf-8")
        _ = self.git("add", plan)
        _ = self.git("commit", "-m", "add the as-built plan")
        _ = self.git("push", "origin", "build-followups")
        worktree = self.unit_tree("alpha")
        _ = self.prepare_restored_worktree("alpha", worktree, plan=plan)
        document = self.doc.read_bytes()

        _ = self.successful("alpha", plan, "--resume", "62ccbd64-f22e-5647-b20e-7899aa39d766", "--cwd", str(worktree))

        starts = [row for row in self.herdr_calls() if fixture_claude_pane_launch(row)]
        self.assertEqual(len(starts), 1)
        arguments = self.agent_arguments()
        self.assertEqual(arguments[arguments.index("--resume") + 1], "62ccbd64-f22e-5647-b20e-7899aa39d766")
        self.assertEqual(self.opened()[self.opened().index("--cwd") + 1], str(worktree))
        self.assertEqual(self.doc.read_bytes(), document)

    def test_active_as_built_plan_resume_accepts_its_recorded_plan_without_a_header(self) -> None:
        plan = "docs/as-built/alpha.md"
        path = self.checkout / plan
        path.parent.mkdir(parents=True)
        _ = path.write_text("# Alpha as built\n", encoding="utf-8")
        _ = self.git("add", plan)
        _ = self.git("commit", "-q", "-m", "record the as-built plan")
        worktree = self.unit_tree("alpha")
        _ = self.prepare_restored_worktree("alpha", worktree, plan=plan)
        before = self.repository_state()

        changed_plan = "docs/as-built/other.md"
        result = self.cli("alpha", changed_plan, "--resume", "62ccbd64-f22e-5647-b20e-7899aa39d766",
                          "--cwd", str(worktree))
        self.assertEqual(result.returncode, 2, (result.stdout, result.stderr))
        self.assertIn(f"unit alpha Plan is {plan!r}; expected {changed_plan!r}", result.stderr)
        self.assertEqual(self.repository_state(), before)
        self.assertEqual([call for call in self.herdr_calls()
                          if call[2:4] not in (["session", "list"], ["pane", "list"], ["pane", "process-info"])], [])

        _ = self.successful("alpha", plan, "--resume", "62ccbd64-f22e-5647-b20e-7899aa39d766",
                            "--cwd", str(worktree))

        self.assertEqual(self.repository_state(), before)
        self.assertEqual(len([call for call in self.herdr_calls() if fixture_claude_pane_launch(call)]), 1)

    def test_retired_plan_resume_reuses_its_worktree_after_a_failed_launch(self) -> None:
        worktree = self.unit_tree("alpha")
        _ = self.prepare_restored_worktree("alpha", worktree)
        before = self.repository_state()

        _ = self.successful("alpha", "docs/plans/given.md", "--resume", "62ccbd64-f22e-5647-b20e-7899aa39d766",
                            "--cwd", str(worktree))

        self.assertEqual(self.repository_state(), before)
        starts = [row for row in self.herdr_calls() if fixture_claude_pane_launch(row)]
        self.assertEqual(len(starts), 1)
        arguments = self.agent_arguments()
        self.assertEqual(arguments[arguments.index("--resume") + 1], "62ccbd64-f22e-5647-b20e-7899aa39d766")
        self.assertEqual(self.opened()[self.opened().index("--cwd") + 1], str(worktree))

    def test_rerun_keeps_marked_herdr_and_prints_its_herdr_attach_command(self) -> None:
        output = io.StringIO()
        with redirect_stdout(output):
            result, error, commands, launches, writes = self.run_with_labeled_session(unit_lookup.ClaudeNotRunning())
        self.assertEqual(result, 0, error)
        self.assertEqual(commands, [])
        self.assertEqual(launches, 0)
        self.assertEqual(writes, 1)
        self.assertEqual(output.getvalue(), "alpha started: herdr session attach agents, workspace build-followups, tab alpha\n")

    def test_resume_from_a_brief_is_refused(self) -> None:
        result = self.cli("alpha", "Do it.", "--resume", "62ccbd64-f22e-5647-b20e-7899aa39d766", "--cwd", str(self.root))
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("--resume cannot take a brief; give a plan path or no remit", result.stdout + result.stderr)

    def test_resume_uses_session_id_cwd_and_promote_prompt(self) -> None:
        self.write_agent_config(director="sonnet:high")
        identity = "62ccbd64-f22e-5647-b20e-7899aa39d766"
        home = Path(self.env["HOME"])
        source, target = home / ".claude4", home / ".claude2"
        transcript = source / "projects/prior" / f"{identity}.jsonl"
        write_text_atomic(transcript, json.dumps({"type": "assistant", "message": {"model": "opus"},
                                                  "effort": "xhigh"}) + "\n")
        prior = self.root / "prior-session"
        prior.mkdir()
        with (patch.dict(os.environ, self.env),
              patch.object(pane_record, "RECORD_DIR", Path(self.env["HERDR_PANE_RECORD_DIR"]))):
            pane_record.write("recorded-herdr", pane_record.launch("w1:p1", identity, str(prior),
                {"CLAUDE_CONFIG_DIR": str(source)}, ["claude", "-n", "alpha", "--model", "sonnet"]))
        corrupt = Path(self.env["HERDR_PANE_RECORD_DIR"]) / "unrelated-herdr.json"
        # An unreadable launch record of another pane does not stop the resume.
        write_text_atomic(corrupt, "{broken\n")
        _ = self.successful("alpha", "docs/plans/given.md", "--resume", identity,
                            "--cwd", str(prior), "--unit-type", "style", "--config-dir", str(target))
        corrupt.unlink()
        self.assertEqual(self.opened()[7], str(prior))
        self.assertEqual(self.pane_environment()["CLAUDE_CONFIG_DIR"], str(Path(self.env["HOME"]) / ".claude2"))
        self.assertEqual(self.agent_arguments(), [
            "--model", "sonnet", "--effort", "high", "--resume", "62ccbd64-f22e-5647-b20e-7899aa39d766",
            "-n", "alpha", "--remote-control", "alpha", "--settings", '{"disableAgentView": true}',
        ])
        self.assert_director_flags("sonnet", "high")
        command = self.opening_prompt()
        self.assertIn("You are now alpha in production build-followups", command)
        promoted_plan = self.unit_tree("alpha") / "docs/plans/given.md"
        self.assertTrue(promoted_plan.exists())
        self.assertIn(f"Run /unit:style {promoted_plan}", command)
        selected = staff.unit_command(unit_membership("build-followups", "alpha"))
        self.assertEqual(selected, "/unit:style")
        contract = SCRIPT.parents[2] / "commands/unit/style.md"
        self.assertTrue(contract.is_file())
        self.assertIn("<RestartTakeover/>", contract.read_text())

    def test_excluded_standing_plan_launches_and_keeps_the_units_copy(self) -> None:
        plan = Path("docs/style-production/units/alpha-unit.md")
        source = self.checkout / plan
        source.parent.mkdir(parents=True)
        header = "# Standing plan\n\n> **Production: build-followups** — unit `alpha`\n"
        standing = header + "> **Standing:** style_plan.py\n"
        _ = source.write_text(standing, encoding="utf-8")
        initial = self.repository_state()
        refusal = f"plan {plan} is missing on build-followups"

        with self.subTest(plan="untracked but not excluded"):
            result = self.cli("alpha", plan.as_posix())
            self.assertEqual(result.returncode, 2, (result.stdout, result.stderr))
            self.assertIn(refusal, result.stderr)
            self.assertEqual(self.repository_state(), initial)

        exclude = self.checkout / ".git/info/exclude"
        _ = exclude.write_text(exclude.read_text() + "\n/docs/style-production/\n", encoding="utf-8")
        _ = source.write_text(header, encoding="utf-8")
        with self.subTest(plan="excluded without Standing header"):
            result = self.cli("alpha", plan.as_posix())
            self.assertEqual(result.returncode, 2, (result.stdout, result.stderr))
            self.assertIn(refusal, result.stderr)
            self.assertEqual(self.repository_state(), initial)

        _ = source.write_text(standing, encoding="utf-8")
        _ = self.successful("alpha", plan.as_posix())
        worktree = self.unit_tree("alpha")
        copied = worktree / plan
        self.assertEqual(copied.read_text(encoding="utf-8"), standing)
        self.assertEqual(self.git("check-ignore", "--", plan.as_posix(), cwd=worktree), plan.as_posix())
        self.assertEqual(self.git("ls-tree", "HEAD", "--", plan.as_posix()), "")
        self.assertIn(f"/unit:direct {plan}", self.opening_prompt())

        progress = standing + "\n### Phase 1 — ticket in progress\n"
        _ = copied.write_text(progress, encoding="utf-8")
        _ = source.write_text(standing + "\nShowrunner template changed\n", encoding="utf-8")
        _ = self.successful("alpha", plan.as_posix())
        self.assertEqual(copied.read_text(encoding="utf-8"), progress)

        with self.subTest(plan="committed only on the unit branch"):
            _ = self.git("add", "-f", "--", plan.as_posix(), cwd=worktree)
            _ = self.git("commit", "-q", "-m", "commit the unit plan", cwd=worktree)
            write_text_atomic(source, header)
            row = unit_membership("build-followups", "alpha")
            with patch.object(sessions, "session_liveness", return_value=sessions.SessionNotLive()):
                _ = self.successful("alpha", plan.as_posix(), "--resume", row.current_session,
                                    "--cwd", str(worktree))
            self.assertEqual(copied.read_text(encoding="utf-8"), progress)

    def test_transcript_model_reads_latest_turn_and_crosses_chunk_boundaries(self) -> None:
        root = Path(self.env["HOME"]) / ".claude/projects"
        old = root / "old/62ccbd64-f22e-5647-b20e-7899aa39d766.jsonl"
        newest = root / "new/62ccbd64-f22e-5647-b20e-7899aa39d766.jsonl"
        for path in (old, newest):
            path.parent.mkdir(parents=True)
        with patch.dict(os.environ, self.env):
            for older, latest, old_mtime, new_mtime, compressed in (
                ({}, {}, 1, 2, False),
                ({"timestamp": "2026-11-19T10:00:00Z"}, {"timestamp": "2026-11-19T09:00:00-05:00"}, 2, 1, False),
                ({"timestamp": "2026-11-19T10:00:00Z"}, {"timestamp": "2026-11-19T14:00:00Z"}, 2, 1, True),
            ):
                with self.subTest(latest=latest, compressed=compressed):
                    _ = old.write_text(json.dumps({"type": "assistant", "message": {"model": "old-model"}, **older}))
                    _ = newest.write_text(
                        json.dumps({"type": "assistant", "message": {"model": "opus", "content": "é" * 70000}, **latest})
                        + '\n' + json.dumps({"type": "assistant", "message": {"model": "<synthetic>"}}) + '\n{partial')
                    source = compressed_copy(newest) if compressed else newest
                    os.utime(old, (old_mtime, old_mtime))
                    os.utime(source, (new_mtime, new_mtime))
                    self.assertEqual(add_unit.transcript_model("62ccbd64-f22e-5647-b20e-7899aa39d766"), "opus")
            self.assertEqual(add_unit.transcript_model("absent"), "")


class PythonExecutionEnvironment(TypedDict):
    root: str
    extraPaths: list[str]


class PythonImportConfiguration(TypedDict):
    executionEnvironments: list[PythonExecutionEnvironment]


@final
class UnitLaunchProtocolTests(ShutdownTestCase):
    @override
    def setUp(self) -> None:
        super().setUp()
        home = self.enterContext(tempfile.TemporaryDirectory())
        home_context = cast(object, self.enterContext(
            patch.dict(os.environ, {"HOME": home})
        ))
        del home_context

    def resume_instructions(self) -> str:
        command = SCRIPT.parents[2] / "commands/showrunner/produce.md"
        return command.read_text(encoding="utf-8").split("**Resume.**", 1)[1].split(
            "</LaunchUnits>", 1
        )[0]

    def test_manual_unit_resume_uses_add_unit_without_selecting_the_current_unit_role(self) -> None:
        instructions = self.resume_instructions()
        self.assertIn("add_unit.py", instructions)
        self.assertIn("--resume <session-id>", instructions)
        self.assertNotIn("env unit", instructions)
        self.assertNotIn("claude --resume", instructions)

    def test_manual_unit_resume_uses_configured_units_account_and_names_missing_configuration_command(self) -> None:
        instructions = self.resume_instructions()
        self.assertIn("starts it on the pane launch's account, else the configured units account", instructions)
        self.assertIn("units account is not configured", instructions)
        self.assertIn("accounts.py move units", instructions)

    def test_production_import_paths_resolve_the_accounts_package(self) -> None:
        """F005: production's configured import search can find scripts.accounts."""
        root = SCRIPT.parents[2]
        configuration = cast(
            PythonImportConfiguration,
            cast(object, json.loads((root / "pyrightconfig.json").read_text(encoding="utf-8"))),
        )
        environment = next(
            candidate for candidate in configuration["executionEnvironments"]
            if candidate["root"] == "scripts/production"
        )

        self.assertTrue(any(
            (root / search_path / "scripts/accounts/accounts.py").is_file()
            for search_path in [environment["root"], *environment["extraPaths"]]
        ))


if __name__ == "__main__":
    _ = unittest.main()
