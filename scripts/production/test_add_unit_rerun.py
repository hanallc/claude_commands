"""A stopped add-unit command finishes on the same row and session."""
from __future__ import annotations

from collections.abc import Callable, Sequence
from contextlib import ExitStack, nullcontext, redirect_stderr, redirect_stdout
from datetime import datetime, timedelta, timezone
from dataclasses import replace
import fcntl
import io
import json
import os
from pathlib import Path
import runpy
import shlex
import signal
import sys
from subprocess import CompletedProcess
from typing import cast, override
from uuid import UUID, uuid4
from unittest.mock import patch

from scripts.production.add_unit_test_support import AddUnitTestCase, configure_test_zone, fixture_claude_pane_launch
from scripts.production import add_showrunner, add_unit, showrunners
from scripts.production import add_showrunner_test_support
from scripts.accounts import accounts, moves, role_map
from scripts.agents import member_launch, pane_record, remote, shutdown, stop_resume, worker_lifecycle
from scripts.herdr import pane_reader, foreground_test_support, herdr, herdr_types, pane_launch, turn_end, worker_panes
from scripts.direct import pass_record
from scripts.direct.assign_launcher_test_support import AssignLauncherFixture
from scripts.production import production_admission, unit_lookup
from scripts.production.admission_test_support import write_legacy_receipt
from scripts.message import sessions
from scripts.lib import atomic_file, build_folders, land_main, main_publish, main_push_lock, models_registry, output_sweep_request, registry_rows
from scripts.lib.models_registry import LaunchSettings
from scripts.lib.fixture_test_support import set_up_fixture
from scripts.lib.test_models_registry import write_registry
from scripts.lint.memory_test_support import config_environment, write_config_fixture, write_main_checkout_fixture
from scripts.production.cli_fixture import invoke_cli
from scripts.production.rename_rerun_test_support import saved_fixture
from scripts.production.production_doc import Production, Refusal, read_production
from scripts.production import staff, unit_config
from scripts.production.staff_test_support import fixture_runtime_id, unit_membership
from scripts.production.test_add_unit_accounts import PILOT_PROFILE, pilot_cli, prepare_pilot_launch, write_pilot_account
from scripts.whoami import agent_accounts, quota_state
from scripts.worktree import worktree_records, worktrees

REAL_OPENING_SUBMIT = herdr.Herdr.submit_opening_prompt


def setUpModule() -> None:
    configure_test_zone()


class PendingShowrunnerTests(add_showrunner_test_support.AddShowrunnerFixture):
    def test_codex_showrunner_saves_its_pane_before_identity_is_available(self) -> None:
        from scripts.production.staff_test_support import use_test_tree

        prefix = f"i1716-{uuid4().hex[:12]}-9-showrunner"

        parent = staff.by_path("top")
        assert parent is not None
        _ = staff.rename(use_test_tree(parent).id, prefix + "-parent")
        self.check_pending_codex_showrunner(prefix)

    def test_live_codex_showrunner_continues_its_first_start(self) -> None:
        self.check_pending_codex_showrunner("live-showrunner")

    def test_live_codex_showrunner_drops_an_empty_start_and_uses_the_current_role(self) -> None:
        self.check_pending_codex_showrunner("live-dropped", {"empty-start": ("pilot-terminal", False)})

    def check_pending_codex_showrunner(self, prefix: str, cases: dict[str, tuple[str, bool]] | None = None) -> None:
        cases = cases or {
            "same-foreground": ("pilot-terminal", False),
            "stopped-after-opening": ("pilot-terminal", False),
            "replacement-foreground": ("", True),
        }
        home, _, _ = write_pilot_account(self.env)

        def pilot_login(directory: Path | None = None) -> str | None:
            return "pilot@example.invalid" if directory == home else None

        _ = self.enterContext(patch.object(agent_accounts, "codex_email_on_disk", side_effect=pilot_login))
        _ = self.enterContext(patch.object(add_showrunner, "local_machine", return_value="natedev"))
        self.env.update(config_environment(self.root / "config"))
        registry = self.root / "pilot-models.conf"
        cache = self.root / "pilot-models-cache.json"
        _ = cache.write_text(json.dumps({"models": [{"slug": "gpt-6-astra", "visibility": "list",
                                                     "supported_reasoning_levels": [{"effort": "xhigh"}, {"effort": "high"}]}]}) + "\n")
        self.env.update(MODELS_CONFIG_FILE=str(registry), MODELS_LAUNCH_CONFIGURATION="", MODELS_CONFIG_TIER_ONLY="1")
        self.env["CODEX_MODELS_CACHE_FILE"] = str(cache)
        for case, (saved_terminal, replacement_foreground) in cases.items():
            with self.subTest(case=case):
                self.assert_pending_codex_recovery(f"{prefix}-{case}", home, saved_terminal, replacement_foreground, registry)

    def assert_pending_codex_recovery(self, name: str, home: Path, saved_terminal: str,
                                      replacement_foreground: bool, registry: Path) -> None:
        role = f"showrunner.{name}"
        _ = write_registry(registry, {"roles": {role: PILOT_PROFILE}})
        identity, pane, pid = fixture_runtime_id(name), "w1:p1", 199101
        doc = self.doc(name)
        environment: dict[str, str] = {}
        arguments: list[str] = []
        starting = True
        foreground_identity = identity
        foreground_pid = pid
        foreground_started = "fixture-start"
        attempts = 0
        launch_arguments: list[list[str]] = []

        def launch(host: str, space: str, title: str, cwd: str, _environment: dict[str, str], *,
                   kind: str, agent: str, agent_arguments: list[str], opening: object,
                   timeout_ms: int, unset_environment: frozenset[str],
                   configured: member_launch.ConfiguredLaunch) -> herdr.AgentLaunched:
            del agent, timeout_ms
            self.assertIn("MODELS_CONFIG_FILE", unset_environment)
            self.assertEqual((space, title, Path(cwd), kind), (name, name, doc.parent, "codex"))
            self.assertIsInstance(opening, herdr.NoOpeningPrompt)
            self.assertNotIn("--remote-control", agent_arguments)
            launch_arguments.append(agent_arguments)
            environment.update(accounts.configured_launch_environment(configured), HERDR_SESSION=host, HERDR_PANE_ID=pane)
            arguments.extend(("codex", *configured.arguments()))
            return herdr.AgentLaunched(pane, herdr.PromptSubmissionNotRequired())

        def foreground(_pane: str) -> pane_launch.CurrentLaunch:
            if starting:
                (claim,) = (Path(self.env["SHOWRUNNER_STATE_DIR"]) / "pending-codex").glob("*.json")
                self.assertEqual(add_unit.read_opening(claim)["pane"], pane)
                raise pane_reader.CodexPaneStarting(pane_reader.StartingCodexPane(pid))
            entry = pane_launch.launch(pane, foreground_identity, str(doc.parent), environment, arguments, kind="codex")
            entry.update(pid=foreground_pid, proc_start=foreground_started)
            return entry

        def native_process(observed_pid: int, kind: str) -> pane_reader.NativeAgentProcess:
            self.assertEqual((observed_pid, kind), (foreground_pid, "codex"))
            return pane_reader.NativeAgentProcess(pane_reader.EnvironmentThread(foreground_identity), foreground_started, environment)

        def foreground_process(_pane: str, _terminal: str) -> herdr.AgentProcessIdentity:
            return herdr.AgentProcessIdentity(foreground_pid, 123)

        def process_arguments(_pid: int) -> list[str]:
            return arguments

        def submit(_pane: str, prompt: herdr.OpeningPrompt, at: datetime, _timeout: int) -> herdr.PromptSubmitted:
            nonlocal attempts
            self.assertEqual(prompt.transcript, herdr.SessionTranscript(home, foreground_identity))
            self.assertIn(str(doc), prompt.text)
            self.assertEqual(prompt.claimed_recipient, herdr.ClaimedPromptRecipient(
                saved_terminal, herdr.PromptRecipientProcess(foreground_pid, foreground_started),
                herdr.AgentProcessIdentity(foreground_pid, 123)))
            attempts += 1
            if attempts == 1:
                self.assertTrue(prompt.may_type)
                assert prompt.before_type is not None
                prompt.before_type()
                raise SystemExit(91)
            self.assertFalse(prompt.may_type)
            return herdr.PromptSubmitted(at)

        with (patch.object(role_map, "is_role_map_host", return_value=True),
              patch.object(herdr, "start_server"), patch.object(herdr, "launch_agent", side_effect=launch) as started,
              patch.object(herdr.Herdr, "command_terminal", return_value=saved_terminal),
              patch.object(pane_reader.HerdrReader, "pane_row", return_value={"terminal_id": "pilot-terminal"}),
              patch.object(herdr.Herdr, "panes", return_value=[{"pane_id": pane, "terminal_id": "pilot-terminal"}]),
              patch.object(herdr, "codex_processes_for_launch", return_value=()),
              patch.object(herdr, "close_agent") as closed,
              patch.object(herdr.Herdr, "pane_activity", return_value=herdr.PaneRunning(("codex",))) as activity,
              patch.object(herdr.Herdr, "pane_agent_process", side_effect=foreground_process),
              patch.object(herdr.Herdr, "native_session", return_value=identity),
              patch.object(add_showrunner, "codex_launch_place", return_value=herdr.HerdrPlace("agents", pane)) as locate,
              patch.object(herdr.Herdr, "codex_launch", side_effect=foreground),
              patch.object(pane_reader, "native_process", side_effect=native_process),
              patch.object(pane_record, "process_arguments", side_effect=process_arguments),
              patch.object(herdr.Herdr, "submit_opening_prompt", side_effect=submit) as submitted,
              patch.object(add_showrunner, "running", return_value=False),
              patch.object(add_showrunner, "showrunner_appeared", return_value=True),
              patch.object(showrunners, "main", return_value=0)):
            first = self.run_command(name)
            self.assertIn("identity is unavailable", first.stderr)
            [claim] = list((Path(self.env["SHOWRUNNER_STATE_DIR"]) / "pending-codex").glob("*.json"))
            fields = add_unit.read_opening(claim)
            self.assertEqual((fields["pane"], fields["terminal"], fields["home"], fields["profile"]),
                             (pane, saved_terminal, str(home), PILOT_PROFILE))
            self.assertIsNone(staff.by_path(name))
            submitted.assert_not_called()
            claim_before = claim.read_bytes()
            staff_before = self.staff.staff_file.read_bytes()
            if name.endswith("-empty-start"):
                activity.return_value = herdr.PaneAtShell()
                current = PILOT_PROFILE.replace(":xhigh", ":high")
                _ = write_registry(registry, {"roles": {role: current}})
                again = self.run_command(name)
                self.assertIn(add_unit.dropped_start(name), again.stdout, again.stderr)
                self.assertIn("identity is unavailable", again.stderr)
                closed.assert_called_once_with("agents", pane)
                self.assertEqual(started.call_count, 2)
                fields = add_unit.read_opening(claim)
                self.assertEqual(fields["profile"], current)
                # The pane at the shell also proves the end of a start without a process mark.
                del fields["launch_marker"]
                _ = claim.write_text(json.dumps(fields))
                self.assertIn(add_unit.dropped_start(name), self.run_command(name).stdout)
                self.assertEqual((started.call_count, closed.call_count), (3, 2))
                # A pane ID alone does not prove the pane of this start.
                fields = add_unit.read_opening(claim)
                fields["terminal"] = ""
                _ = claim.write_text(json.dumps(fields))
                self.assertIn(f"{name}: pane {pane} stays open.", self.run_command(name).stdout)
                self.assertEqual((started.call_count, closed.call_count), (4, 2))
                return
            starting = False
            if replacement_foreground:
                foreground_identity = fixture_runtime_id(name + "-replacement")
                foreground_pid = pid + 1
                foreground_started = "replacement-start"
            # The role can change to Claude while the Codex process runs. A live start also keeps its account.
            live = name.startswith("live-")
            changed = "claude:opus:high" if live else f"claude:opus:high, {PILOT_PROFILE}"
            _ = write_registry(registry, {"roles": {role: changed}})
            if live:
                checked = self.run_command(name, "--check")
                self.assertEqual(checked.returncode, 0, checked.stderr)
                self.assertEqual(claim.read_bytes(), claim_before)
            with patch.object(accounts, "select_unit_codex_account", side_effect=accounts.AccountsError("the account changed")
                              ) if live else nullcontext():
                retry = self.run_command(name)
            _ = write_registry(registry, {"roles": {role: PILOT_PROFILE}})
            started.assert_called_once()
            if replacement_foreground:
                self.assertEqual(retry.returncode, 2, retry.stdout + retry.stderr)
                self.assertIn("the pending Codex launch has no saved terminal ID", retry.stderr)
                submitted.assert_not_called()
                self.assertEqual(claim.read_bytes(), claim_before)
                self.assertEqual(self.staff.staff_file.read_bytes(), staff_before)
                self.assertIsNone(staff.by_path(name))
                return
            self.assertEqual(retry.returncode, 91, retry.stderr)
            if name.endswith("-stopped-after-opening"):
                locate.return_value = pane_reader.NotInHerdr()
                unproved = self.run_command(name)
                self.assertEqual(unproved.returncode, 2, unproved.stderr)
                self.assertIn("the saved opening is unconfirmed", unproved.stderr)
                started.assert_called_once()
                owner = staff.by_path(name)
                assert owner is not None
                receipt = Path(self.env["SHOWRUNNER_STATE_DIR"]) / owner.id / "add_showrunner.json"
                at = datetime.fromisoformat(add_unit.read_opening(receipt)["started_at"])
                rollout = home.with_name(".codex") / "sessions" / f"rollout-{identity}.jsonl"
                rollout.parent.mkdir(exist_ok=True)
                (home / "sessions").symlink_to(rollout.parent, target_is_directory=True)
                _ = rollout.write_text(json.dumps({
                    "type": "event_msg", "timestamp": (at + timedelta(seconds=1)).isoformat(),
                    "payload": {"type": "user_message", "message": add_showrunner.opening_prompt(doc, "codex", False)},
                }) + "\n")
                foreground_pid += 1
                foreground_started = "resumed-start"
                finished = self.run_command(name)
                self.assertEqual(finished.returncode, 0, finished.stderr)
                self.assertEqual(launch_arguments[-1][-2:], ["resume", identity])
                submitted.assert_called_once()
                self.assertFalse(claim.exists())
                return
            foreground_started = "replacement-start"
            replaced = self.run_command(name)
            self.assertEqual(replaced.returncode, 2, replaced.stderr)
            self.assertIn("the saved Codex opening recipient changed", replaced.stderr)
            submitted.assert_called_once()
            foreground_started = "fixture-start"
            finished = self.run_command(name)
            self.assertEqual(finished.returncode, 0, finished.stderr)
            self.assertEqual(submitted.call_count, 2)
            self.assertFalse(claim.exists())
        owner = staff.by_path(name)
        assert owner is not None
        self.assertEqual((owner.current_session, owner.home), (identity, staff.SessionHome(home)))
        self.assertEqual(owner.kind, "showrunner" if name.startswith("live-") else "test_showrunner")
        self.assertEqual(owner.ownership, staff.RecordedOwnership(1, "codex", "natedev"))


class AddUnitRerunTests(AddUnitTestCase):
    @override
    def setUp(self) -> None:
        super().setUp()
        write_main_checkout_fixture(Path(self.env["CONF_DIR"]), "origin", self.checkout)

    def dead_pending_resume(self) -> tuple[add_unit.RequestedUnitLaunch, Path]:
        worktree = self.unit_tree("alpha")
        owner = self.prepare_restored_worktree("alpha", worktree)
        request = add_unit.RequestedUnitLaunch(
            production=read_production(self.production_name), requested_name="alpha", unit="alpha",
            branch="alpha-worktree", worktree=worktree,
            plan=add_unit.PlanGiven(Path("docs/plans/given.md")),
            port=add_unit.OmittedCell(),
            session=add_unit.ResumedSession(owner.current_session, worktree), timeout=5,
        )
        pending = add_unit.opening_record(request.production, request.unit)
        pending.parent.mkdir(parents=True, exist_ok=True)
        _ = pending.write_text(json.dumps({
            "session_id": owner.current_session,
            "config_dir": str(Path(self.env["HOME"]) / ".claude2"),
            "prompt": "/unit:direct docs/plans/given.md",
            "launched_at": datetime.now(timezone.utc).isoformat(),
        }) + "\n")
        return request, pending

    def test_dead_pending_resume_does_not_bypass_the_recorded_worktree(self) -> None:
        request, pending = self.dead_pending_resume()
        assert isinstance(request.session, add_unit.ResumedSession)
        wrong = self.root / "prior-session"
        wrong.mkdir()
        request = replace(request, session=request.session._replace(cwd=wrong))
        before = pending.read_bytes()
        with (patch.dict(os.environ, self.env),
              patch.object(sessions, "session_liveness", return_value=sessions.SessionNotLive())):
            selected = add_unit.account_for_launch(request)
            with self.assertRaisesRegex(Refusal, "its staff row names"):
                _ = add_unit.preflight(request, selected)
        assert isinstance(request.session, add_unit.ResumedSession)
        with (patch.object(sessions, "session_liveness", return_value=sessions.SessionNotLive()),
              patch.object(unit_lookup, "labeled_session", return_value=None)):
            checked = self.cli("alpha", "docs/plans/given.md", "--resume",
                               request.session.session_id, "--cwd", str(wrong))
        self.assertEqual(checked.returncode, 2, checked.stdout + checked.stderr)
        self.assertIn("its staff row names", checked.stderr)
        self.assertEqual(pending.read_bytes(), before)

    def test_dead_pending_lookup_keeps_the_labeled_session_fallback_and_evidence(self) -> None:
        request, pending = self.dead_pending_resume()
        before = pending.read_bytes()
        marked = unit_lookup.LabeledSession(
            "alpha", unit_lookup.LiveClaude("alpha", self.env["FAKE_CLAUDE_SESSION_ID"], "/fixture", 1234),
            herdr.HerdrPlace("agents", "w1:p1"),
            identity=unit_lookup.LiveSession(unit_membership("build-followups", "alpha").current_session))
        with (patch.dict(os.environ, self.env),
              patch.object(sessions, "session_liveness", return_value=sessions.SessionNotLive()),
              patch.object(unit_lookup, "labeled_session", return_value=marked) as lookup):
            found = add_unit.launched_unit(request)
        self.assertEqual(found, add_unit.LabeledSessionFound(marked))
        lookup.assert_called_once_with(request.production.name, request.unit)
        self.assertTrue(pending.exists(), "read-only marked lookup removed the pending opening")
        self.assertEqual(pending.read_bytes(), before)

    def test_execution_cleans_dead_pending_opening_after_read_only_discovery(self) -> None:
        request, pending = self.dead_pending_resume()
        before = pending.read_bytes()
        with (patch.dict(os.environ, self.env),
              patch.object(sessions, "session_liveness", return_value=sessions.SessionNotLive()),
              patch.object(unit_lookup, "labeled_session", return_value=None)):
            self.assertEqual(add_unit.model_for_resume(request), "opus")
            self.assertTrue(pending.exists(), "model discovery removed the pending opening")
            self.assertEqual(pending.read_bytes(), before)
            with patch.object(add_unit, "launch_session", side_effect=RuntimeError("stopped at new backend")) as launch:
                result = self.cli("alpha", "docs/plans/given.md")
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertIn("stopped at new backend", result.stderr)
        launch.assert_called_once()
        self.assertFalse(pending.exists(), "execution retained the dead pending opening")

    def test_live_claude_unit_continues_its_conversation_with_the_saved_settings(self) -> None:
        with (patch.object(add_unit, "launched_unit", return_value=add_unit.NoLabeledSession()),
              patch.object(herdr.Herdr, "submit_opening_prompt", side_effect=RuntimeError("stopped before prompt"))):
            stopped = self.cli("alpha", "docs/plans/given.md")
        self.assertEqual(stopped.returncode, 1, stopped.stderr)
        pending = self.checkout / ".git/add-unit-openings/alpha.json"
        opening = add_unit.read_opening(pending)
        self.assertEqual((opening["model"], opening["effort"]), ("opus", "xhigh"))
        home = Path(opening["config_dir"])
        self.assertEqual(home.name, ".claude2")
        # The conversation is in the folder of another account.
        transcript = home.with_name(".claude3") / "projects/fixture" / f"{opening['session_id']}.jsonl"
        transcript.parent.mkdir(parents=True, exist_ok=True)
        # The Claude fixture made an empty transcript in the folder of the first account.
        (home / "projects/fixture" / transcript.name).unlink()
        saved = pending.read_bytes()
        # The role changes to Codex before the repeat. Code Mode has no saved value.
        self.write_agent_config(family="codex", claude_set=False)
        _ = write_registry(self.agent_config, replace_sections=("code_mode",), update=True)
        for conversation, code_mode in ((True, False), (True, True), (False, False)):
            _ = transcript.write_text('{"type":"user"}\n' + json.dumps({"type": "repl-mode", "replMode": code_mode}) + "\n")
            with (self.subTest(conversation=conversation, code_mode=code_mode),
                  patch.object(sessions, "session_liveness", return_value=sessions.SessionNotLive()),
                  patch.object(unit_lookup, "labeled_session", return_value=None),
                  patch.object(accounts, "select_unit_codex_account", side_effect=accounts.AccountsError("Codex start")),
                  patch.object(herdr, "launch_agent", side_effect=RuntimeError("stopped at launch")) as launch):
                _ = pending.write_bytes(saved)
                if not conversation:
                    transcript.unlink()
                again = self.cli("alpha", "docs/plans/given.md")
                if conversation:
                    self.assertIn("stopped at launch", again.stderr)
                    self.assertNotIn("dropped", again.stdout)
                    self.assertTrue(pending.exists())
                    arguments = cast(list[str], launch.call_args.kwargs["agent_arguments"])
                    self.assertEqual(arguments[arguments.index("--model") + 1], "opus")
                    self.assertEqual(arguments[arguments.index("--effort") + 1], "xhigh")
                    self.assertEqual(arguments[arguments.index("--resume") + 1], opening["session_id"])
                    environment = cast(dict[str, str], launch.call_args.args[4])
                    self.assertEqual(environment["CLAUDE_CONFIG_DIR"], str(home))
                    self.assertEqual(environment.get("CLAUDE_CODE_EXPERIMENTAL_CODE_MODE"), "1" if code_mode else None)
                    self.assertIn(member_launch.KEPT_LAUNCH_ENV, environment)
                    self.assertFalse(Path(environment[member_launch.KEPT_LAUNCH_ENV]).exists())
                else:
                    launch.assert_not_called()
                    self.assertIn(add_unit.dropped_start("alpha"), again.stdout, again.stderr)
                    self.assertIn("Codex start", again.stderr)
                    self.assertFalse(pending.exists())

    def test_a_new_start_takes_the_row_of_a_claude_start_without_a_conversation(self) -> None:
        first = self.prepare_restored_worktree("alpha", self.unit_tree("alpha"))
        self.assertNotEqual(first.current_session, self.env.get("FAKE_CLAUDE_SESSION_ID"))
        transcript = Path(self.env["HOME"]) / ".claude3/projects/fixture" / f"{first.current_session}.jsonl"
        transcript.parent.mkdir(parents=True, exist_ok=True)
        _ = transcript.write_text('{"type":"user"}\n')
        with patch.object(add_unit, "launch_session", side_effect=RuntimeError("a session opened")) as launch:
            kept = self.cli("alpha", "docs/plans/given.md")
        launch.assert_not_called()
        self.assertEqual((kept.returncode, kept.stderr), (
            2, "add_unit: alpha is stopped and keeps its conversation. Run agents resume alpha.\n"))
        with patch.dict(os.environ, self.env):
            self.assertEqual(unit_membership(self.production_name, "alpha"), first)
        transcript.unlink()
        with patch.object(sessions, "session_liveness", wraps=sessions.session_liveness) as liveness:
            finished = self.successful("alpha", "docs/plans/given.md")
        self.assertIn("alpha started:", finished.stdout)
        self.assertIn(first.current_session, [call.args[0] for call in liveness.call_args_list])
        with patch.dict(os.environ, self.env):
            row = unit_membership(self.production_name, "alpha")
        self.assertEqual((row.id, row.current_session), (first.id, self.env["FAKE_CLAUDE_SESSION_ID"]))

    def test_the_plan_of_a_stopped_brief_unit_gives_its_row_to_the_new_session(self) -> None:
        started = self.successful("alpha", "Write the plan first.")
        self.assertIn("alpha started:", started.stdout)
        brief = self.prepare_restored_worktree("alpha", self.unit_tree("alpha"),
                                               plan=f"docs/plans/{self.production_name}-alpha.md")
        self.assertNotEqual(brief.current_session, self.env["FAKE_CLAUDE_SESSION_ID"])
        transcript = Path(self.env["HOME"]) / ".claude3/projects/fixture" / f"{brief.current_session}.jsonl"
        transcript.parent.mkdir(parents=True, exist_ok=True)
        _ = transcript.write_text('{"type":"user"}\n')
        document = self.doc.read_bytes()
        with patch.object(sessions, "session_liveness", return_value=sessions.LiveSessionProcess(1234)):
            running = self.cli("alpha", "docs/plans/given.md")
        self.assertEqual((running.returncode, running.stderr), (
            2, "add_unit: alpha still runs its brief. Run agents stop alpha, then repeat this start.\n"))
        self.assertEqual(self.doc.read_bytes(), document)
        with patch.object(add_unit, "launch_session", side_effect=RuntimeError("stopped before the launch")):
            stopped = self.cli("alpha", "docs/plans/given.md")
        self.assertIn("stopped before the launch", stopped.stderr)
        with patch.dict(os.environ, self.env):
            self.assertEqual(unit_membership(self.production_name, "alpha").current_session, brief.current_session)
        # The switch to the plan is saved. The retry still replaces the brief conversation.
        _ = self.successful("alpha", "docs/plans/given.md")
        with patch.dict(os.environ, self.env):
            row = unit_membership(self.production_name, "alpha")
        self.assertEqual((row.id, row.current_session), (brief.id, self.env["FAKE_CLAUDE_SESSION_ID"]))
        self.assertTrue(transcript.exists())
        self.assertEqual(list((self.checkout / ".git/add-unit-replaced-briefs").iterdir()), [])

    def test_main_brief_publishes_only_the_stub_before_launch(self) -> None:
        _ = self.git("switch", "-c", "main")
        _ = self.doc.write_text(self.production_doc("main"))
        _ = self.git("commit", "-am", "Use main for this production")
        _ = self.git("push", "origin", "main")
        _ = self.git("symbolic-ref", "HEAD", "refs/heads/main", cwd=self.origin)
        head = self.git("rev-parse", "main")
        words = "Keep the committed brief in the unit worktree."
        with (saved_fixture(self.root) as restore, saved_fixture(self.staff.root) as restore_staff,
              patch.object(output_sweep_request, "submit_merged_worktree_sweep")):
            for case in ("current", "behind", "settings", "push failure", "lost reply",
                         "interrupted", "plan transition", "attach"):
                with self.subTest(case=case):
                    restore_staff()
                    restore()
                    unit = "beta" if case == "attach" else "alpha"
                    stub = f"docs/plans/build-followups-{unit}.md"
                    base = head
                    if case == "current":
                        hook = self.checkout / ".claude/config/post_push.sh"
                        hook.parent.mkdir(parents=True, exist_ok=True)
                        _ = hook.write_text("exit 7\n")
                    if case == "settings":
                        setting = self.checkout / "config/local.conf"
                        setting.parent.mkdir(exist_ok=True)
                        _ = setting.write_text("pending=true\n")
                        _ = self.git("add", str(setting))
                        _ = self.git("commit", "-m", "tune(local): pending change")
                    if case == "behind":
                        base = self.git("commit-tree", "main^{tree}", "-p", head, "-m", "Advance main")
                        _ = self.git("push", "origin", f"{base}:main")
                    if case in ("plan transition", "attach"):
                        _ = (self.checkout / stub).write_text(f"# {unit}\n")
                        _ = self.git("add", stub)
                        _ = self.git("commit", "-m", f"production(build-followups): add unit {unit} (brief)")
                        _ = self.git("push", "origin", "main")
                        base = self.git("rev-parse", "main")
                        _ = self.git("worktree", "add", "-b", unit, str(self.unit_tree(unit)), "main")
                        _ = unit_config.write(self.unit_tree(unit), unit_config.UnitConfig(
                            unit_config.PlanFile(Path(stub)), unit_config.NoAppPort(), ()))
                    _ = self.plan.write_text("Staged plan\n")
                    _ = self.git("add", str(self.plan))
                    _ = (self.checkout / ".gitignore").write_text("local-only\n")
                    remit = stub if case == "plan transition" else words
                    if case == "attach":
                        identity = "62ccbd64-f22e-5647-b20e-7899aa39d766"
                        _, trace = self.prepare_attach()
                        with patch.object(main_publish, "publish_paths", side_effect=main_publish.Refusal("push failed")):
                            result = self.cli(unit, stub, "--attach", identity, "--cwd", str(self.unit_tree(unit)))
                        self.assertEqual(trace, ["stop"], result.stderr)
                        self.assertIn(shlex.join(["--resume", identity, "--cwd", str(self.unit_tree(unit))]), result.stderr)
                        self.assertNotIn("--attach", result.stderr)
                        continue
                    if case == "push failure":
                        hook = self.origin / "hooks/pre-receive"
                        hook.parent.mkdir(exist_ok=True)
                        _ = hook.write_text("#!/bin/sh\necho 'fixture refused push' >&2\nexit 1\n")
                        hook.chmod(0o755)
                        result = self.cli("alpha", remit)
                        hook.unlink()
                        self.assertEqual(result.returncode, 2, result.stdout + result.stderr)
                        self.assertIn("push", result.stderr)
                        self.assertEqual(self.git("diff-files", "--name-only", "--", stub), "")
                        self.assertEqual(self.git("ls-files", "--", stub), "")
                        self.assertEqual(self.git("show", ":docs/plans/given.md"), "Staged plan")
                        self.assertIn(shlex.join(["--production", self.production_name, "alpha", remit]), result.stderr)
                        self.assertEqual(self.git("rev-parse", "main", cwd=self.origin), base)
                        self.assertEqual(self.git("rev-parse", "main"), base)
                    if case == "lost reply":
                        land = land_main.land

                        def lose_reply(checkout: Path, commit: str) -> None:
                            _ = land(checkout, commit)
                            raise land_main.LandError("lost push reply")

                        with patch.object(land_main, "land", side_effect=lose_reply):
                            result = self.cli("alpha", remit)
                        self.assertEqual(result.returncode, 2, result.stdout + result.stderr)
                        self.assertIn("lost push reply", result.stderr)
                        self.assertIn(shlex.join(["--production", self.production_name, "alpha", remit]), result.stderr)
                        self.assertEqual(self.git("rev-parse", "main"), base)
                        self.assertNotEqual(self.git("rev-parse", "main", cwd=self.origin), base)
                    if case in ("interrupted", "plan transition"):
                        with patch.object(main_publish, "install_live_checkout", side_effect=OSError("interrupted after push")):
                            result = self.cli("alpha", remit)
                        self.assertIn("interrupted after push", result.stderr)
                        self.assertEqual(self.git("rev-parse", "main"), base)
                        self.assertNotEqual(self.git("rev-parse", "main", cwd=self.origin), base)
                    self.assertFalse(any(fixture_claude_pane_launch(call) for call in self.herdr_calls()))
                    result = self.successful("alpha", remit)
                    if case == "current":
                        self.assertIn("post-push hook: failed (exit 7)", result.stderr)
                        self.assertIn("--retry-hook", result.stderr)
                    tip = self.git("rev-parse", "main", cwd=self.origin)
                    if case == "plan transition":
                        self.assertIn(self.git("rev-list", "--count", f"{base}..{tip}"), ("1", "2"))
                        self.assertEqual(self.git("log", "-1", "--format=%s", tip),
                                         "production(build-followups): add unit alpha (plan)")
                    else:
                        self.assertEqual(self.git("rev-parse", "main^", cwd=self.origin), base)
                    if case == "settings":
                        self.assertEqual(self.git("rev-parse", "main^"), tip)
                        self.assertEqual(self.git("show", "main:config/local.conf"), "pending=true")
                        self.assertFalse((self.unit_tree("alpha") / "config/local.conf").exists())
                    else:
                        self.assertEqual(self.git("rev-parse", "main"), tip)
                    self.assertEqual(self.git("rev-parse", "HEAD", cwd=self.unit_tree("alpha")), tip)
                    self.assertEqual(self.git("diff", "--name-only", base, tip), "" if case == "plan transition" else stub)
                    self.assertEqual(self.git("diff", "--cached", "--name-only"), "docs/plans/given.md")
                    self.assertEqual(self.git("show", ":docs/plans/given.md"), "Staged plan")
                    self.assertEqual((self.checkout / ".gitignore").read_text(), "local-only\n")
                    self.assertTrue(any(fixture_claude_pane_launch(call) for call in self.herdr_calls()))

    def test_retry_after_brief_commit_updates_the_worktree_before_launch(self) -> None:
        commit = add_unit.commit_unit

        def interrupted(request: add_unit.UnitLaunch, transition: add_unit.NoPlanTransition | add_unit.BriefToPlanTransition) -> None:
            commit(request, transition)
            raise OSError("stopped after brief commit")

        with patch.object(add_unit, "commit_unit", side_effect=interrupted):
            stopped = self.cli("alpha", "Keep the committed brief in the unit worktree.")
        self.assertEqual(stopped.returncode, 1, stopped.stdout + stopped.stderr)
        worktree = self.unit_tree("alpha")
        config = unit_config.read(worktree)
        assert isinstance(config, unit_config.UnitConfig)
        assert isinstance(config.plan, unit_config.PlanFile)
        self.assertFalse((worktree / config.plan.path).exists())
        _ = self.successful("alpha", "Keep the committed brief in the unit worktree.")
        self.assertEqual((worktree / config.plan.path).read_bytes(), (self.checkout / config.plan.path).read_bytes())
        self.assertEqual(self.git("-C", str(worktree), "rev-parse", "HEAD"),
                         self.git("rev-parse", "build-followups"))
        row = next(row for row in staff.find(kind="unit") if row.name == "alpha")
        before = (self.staff.staff_file.read_bytes(), self.doc.read_bytes(), (worktree / ".unit.toml").read_bytes(),
                  self.git("-C", str(worktree), "rev-parse", "HEAD"))
        starts = sum(fixture_claude_pane_launch(command) for command in self.herdr_calls())
        _ = self.successful("alpha", "Keep the committed brief in the unit worktree.")
        self.assertEqual((self.staff.staff_file.read_bytes(), self.doc.read_bytes(), (worktree / ".unit.toml").read_bytes(),
                          self.git("-C", str(worktree), "rev-parse", "HEAD")), before)
        self.assertEqual(staff.by_id(row.id), row)
        self.assertEqual(sum(fixture_claude_pane_launch(command) for command in self.herdr_calls()), starts)

    def test_retry_finishes_a_registered_unit_checkout(self) -> None:
        arguments = ("alpha", "docs/plans/given.md")
        with patch.object(worktrees, "ensure_target_link", side_effect=OSError("output setup stopped")):
            stopped = self.cli(*arguments)
        self.assertEqual(stopped.returncode, 1, stopped.stdout + stopped.stderr)
        self.assertIn("output setup stopped", stopped.stderr)
        tree = self.unit_tree("alpha")
        inode = tree.stat().st_ino
        with patch.dict(os.environ, self.env):
            record_path = worktree_records.record_file(tree)
            pending = worktree_records.read_record(record_path)
        self.assertIs(pending.stage, worktree_records.MakeStage.MAKING)
        self.assertFalse((tree / "target").is_symlink())

        _ = self.successful(*arguments)

        self.assertEqual(worktree_records.read_record(record_path), replace(pending, stage=worktree_records.MakeStage.DONE))
        self.assertEqual(tree.stat().st_ino, inode)
        self.assertIsInstance(pending.layout, worktree_records.RecordedWorktreeOutput)
        assert isinstance(pending.layout, worktree_records.RecordedWorktreeOutput)
        self.assertEqual((tree / "target").readlink(), pending.layout.output)

    def test_retry_finishes_an_empty_pending_unit_checkout(self) -> None:
        tree = self.unit_tree("alpha")
        arguments = ("alpha", "docs/plans/given.md")

        def stop_before_git(request: build_folders.LinkedEditableRepository) -> None:
            self.assertEqual(request.path, tree)
            tree.mkdir(parents=True)
            raise OSError("checkout stopped before Git")

        with patch.object(build_folders, "create_build_folder", side_effect=stop_before_git):
            stopped = self.cli(*arguments)
        self.assertEqual(stopped.returncode, 1, stopped.stderr)
        self.assertIn("checkout stopped before Git", stopped.stderr)
        inode = tree.stat().st_ino
        with patch.dict(os.environ, self.env):
            record_path = worktree_records.record_file(tree)
        self.assertIs(worktree_records.read_record(record_path).stage, worktree_records.MakeStage.MAKING)
        self.assertEqual(list(tree.iterdir()), [])

        _ = self.successful(*arguments)

        self.assertEqual(tree.stat().st_ino, inode)
        self.assertIs(worktree_records.read_record(record_path).stage, worktree_records.MakeStage.DONE)
        self.assertIn("/unit:direct", self.opening_prompt())

    def test_launch_refreshes_the_record_of_an_existing_unit_checkout(self) -> None:
        tree = self.unit_tree("alpha")
        branch = "alpha-worktree"
        _ = self.git("worktree", "add", "-b", branch, str(tree), "build-followups")
        base = self.git("rev-parse", branch)
        legacy = worktrees.new_record(tree, branch, self.checkout, base, "old-owner", "")
        with patch.dict(os.environ, self.env):
            worktrees.write_record(legacy)
            record_path = worktree_records.record_file(tree)
            expected = worktrees.output_record("origin", "alpha", "worktree")

        _ = self.successful("alpha", "docs/plans/given.md")

        self.assertEqual(worktree_records.read_record(record_path),
                         replace(legacy, owner="alpha", merge_branch="build-followups", layout=expected))
        self.assertEqual((tree / "target").readlink(), expected.output)
        self.assertIn("/unit:direct", self.opening_prompt())

    def test_retry_after_config_publication_reuses_the_row_file_and_launch(self) -> None:
        publish = unit_config.write

        def interrupted(worktree: Path, config: unit_config.UnitConfig) -> None:
            _ = publish(worktree, config)
            raise OSError("stopped after config publication")

        arguments = ("alpha", "docs/plans/given.md", "--port", "8123",
                     "--responsibility", "nightly")
        with patch.object(unit_config, "write", side_effect=interrupted):
            stopped = self.cli(*arguments)
        self.assertEqual(stopped.returncode, 1, stopped.stdout + stopped.stderr)
        self.assertEqual(staff.find(kind="unit"), [])
        path = self.unit_tree("alpha") / ".unit.toml"
        before = path.read_bytes(), path.stat().st_mtime_ns
        self.assertFalse(any(fixture_claude_pane_launch(command) for command in self.herdr_calls()))
        submitted: list[str] = []

        def submit(client: herdr.Herdr, pane: str, opening: herdr.OpeningPrompt,
                   _at: datetime, _timeout: int) -> herdr.PromptSubmitted:
            assert isinstance(opening.transcript, herdr.SessionTranscript)
            row = staff.by_id(staff.native_id(opening.transcript.session_id))
            assert row is not None
            self.assertEqual((row.name, row.worktree), ("alpha", staff.PresentWorktree("natedev", path.parent)))
            submitted.append(row.id)
            client.prompt(pane, opening.text, target=opening.transcript.session_id)
            return herdr.PromptSubmitted(datetime.now(timezone.utc))

        with patch.object(herdr.Herdr, "submit_opening_prompt", submit):
            _ = self.successful(*arguments)
        row = next(row for row in staff.find(kind="unit") if row.name == "alpha")
        self.assertEqual(submitted, [row.id])
        self.assertEqual(row.id, self.env["FAKE_CLAUDE_SESSION_ID"])
        self.assertEqual((path.read_bytes(), path.stat().st_mtime_ns), before)
        self.assertNotIn("STAFF_ID", self.pane_environment())
        calls = self.herdr_calls()
        _ = self.successful(*arguments)
        self.assertEqual((path.read_bytes(), path.stat().st_mtime_ns), before)
        self.assertEqual(staff.by_id(row.id), row)
        self.assertEqual([command for command in self.herdr_calls()[len(calls):]
                          if fixture_claude_pane_launch(command) or command[2:4] in (["pane", "close"], ["tab", "create"])], [])

    def test_codex_standby_passes_the_first_prompt_to_herdr_start(self) -> None:
        pilot = prepare_pilot_launch(self)
        with patch.dict(os.environ, self.env):
            production = read_production(pilot.parent.name)
        self.assert_fresh_codex_unit(production, pilot.name, case="standby")

    def test_resume_selects_codex_from_the_staff_id_profile_without_an_intent(self) -> None:
        pilot = prepare_pilot_launch(self)
        worktree = self.unit_tree(pilot.name)
        row = self.prepare_restored_worktree(pilot.name, worktree, branch=f"{pilot.name}-worktree")
        key = staff.test_unit_profile_key(row.id)
        _ = write_registry(pilot.registry, {"roles": {key.removesuffix(".model"): PILOT_PROFILE}}, update=True)
        _ = self.git("commit", "-qam", "Save the unit model", cwd=pilot.registry.parent.parent)
        _ = self.git("push", "origin", "HEAD", cwd=pilot.registry.parent.parent)
        with patch.dict(os.environ, self.env):
            production = read_production(pilot.parent.name)
            self.assertFalse(add_unit.unit_intent_path(production, row.name).exists())
        with patch.object(accounts, "select_unit_codex_account", side_effect=Refusal("fixture selected Codex")) as choose:
            result = self.cli(row.name, "--resume", row.current_session, "--cwd", str(worktree))
        self.assertEqual(result.returncode, 2, result.stdout + result.stderr)
        self.assertIn("fixture selected Codex", result.stderr)
        choose.assert_called_once_with("", test_role=True)

    def test_fresh_codex_unit_gets_its_identity_after_the_first_prompt(self) -> None:
        pilot = prepare_pilot_launch(self)
        with patch.dict(os.environ, self.env):
            production = read_production(pilot.parent.name)
        cases = ("plan", "retained-shell", "missing-pane", "exited", "reused-pid",
                 "live-pid", "prompt-not-delivered", "start-not-delivered", "moved-pane", "lost-move-reply",
                 "lost-uncaptured-process", "reused-pane", "wrong-home", "exit-before-owner",
                 "first-turn-timeout", "missing-terminal")
        for case in cases:
            with self.subTest(launch=case):
                self.assert_fresh_codex_unit(production, pilot.name + "-" + case, case=case)

    def test_codex_unit_exits_while_staff_waits_for_the_record_lock(self) -> None:
        pilot = prepare_pilot_launch(self)
        with patch.dict(os.environ, self.env):
            production = read_production(pilot.parent.name)
        self.assert_fresh_codex_unit(production, pilot.name, case="exit-during-staff-lock")

    def test_legacy_and_reused_codex_panes_keep_their_pending_claims(self) -> None:
        pilot = prepare_pilot_launch(self)
        with patch.dict(os.environ, self.env):
            production = read_production(pilot.parent.name)
        for case in ("other-codex", "other-wrong-home", "unproved-legacy", "reused-editor", "resumed-replacement"):
            with self.subTest(launch=case):
                self.assert_fresh_codex_unit(production, pilot.name + "-" + case, case=case)

    def test_codex_retry_clears_a_legacy_claim_when_the_pane_is_missing(self) -> None:
        pilot = prepare_pilot_launch(self)
        with patch.dict(os.environ, self.env):
            production = read_production(pilot.parent.name)
        self.assert_fresh_codex_unit(production, pilot.name, case="legacy-missing-pane")

    def test_retirement_after_interrupted_staff_enrollment_releases_the_pilot_name(self) -> None:
        pilot = prepare_pilot_launch(self)
        ensure = add_unit.ensure_staff_unit

        def interrupt(*args: object, **kwargs: object) -> None:
            _ = cast(Callable[..., staff.StaffRow], ensure)(*args, **kwargs)
            raise SystemExit(91)

        with patch.dict(os.environ, self.env):
            production = read_production(pilot.parent.name)
            with patch.object(add_unit, "ensure_staff_unit", side_effect=interrupt) as enrollment:
                self.assert_fresh_codex_unit(production, pilot.name, case="admitted-intent", unit_type="merge")
                enrollment.assert_called_once()
            member = staff.authority_snapshot().by_current_session(fixture_runtime_id(pilot.name))
            assert member is not None
            token = uuid4().hex
            staff.remove_unit_for_retirement(member, pilot.parent, (), token)
            staff.finish_unit_retirement(member.id, token)
            with patch.object(remote, "run_remote", return_value=(0, "absent")):
                models_registry.remove_retired_models(None, frozenset(), pilot_reserved=add_unit.pilot_profile_reserved)
            self.assert_fresh_codex_unit(production, pilot.name, case="reuse-retired-name", native_suffix="-new",
                                         unit_type="direct")

    def test_retirement_after_a_lost_owner_reply_releases_the_pilot_name(self) -> None:
        pilot = prepare_pilot_launch(self)
        publish = staff.publish_owner

        def lose_reply(expected: staff.StaffRow, native_session: staff.StaffId, family: staff.NativeFamily,
                       host: str, *, started_at: datetime, unit_process: staff.UnitProcess | None = None) -> staff.StaffRow:
            _ = publish(expected, native_session, family, host, started_at=started_at, unit_process=unit_process)
            raise SystemExit(91)

        with patch.dict(os.environ, self.env):
            production = read_production(pilot.parent.name)
            with patch.object(staff, "publish_owner", side_effect=lose_reply) as publication:
                self.assert_fresh_codex_unit(production, pilot.name, case="admitted-intent", unit_type="merge")
                publication.assert_called_once()
            record = staff.authority_snapshot()
            member = record.by_current_session(fixture_runtime_id(pilot.name))
            assert member is not None
            self.assertTrue(add_unit.unit_intent_path(production, pilot.name).exists())
            token = uuid4().hex
            staff.remove_unit_for_retirement(member, pilot.parent, (), token)
            staff.finish_unit_retirement(member.id, token)
            with patch.object(remote, "run_remote", return_value=(0, "absent")):
                models_registry.remove_retired_models(None, frozenset(), pilot_reserved=add_unit.pilot_profile_reserved)
            self.assert_fresh_codex_unit(production, pilot.name, case="reuse-retired-name", native_suffix="-new",
                                         unit_type="direct")

    def test_ordinary_test_unit_retry_recovers_its_older_opening_without_an_intent(self) -> None:
        pilot = prepare_pilot_launch(self)
        worktree = self.unit_tree(pilot.name)
        member = self.prepare_restored_worktree(pilot.name, worktree, branch=f"{pilot.name}-worktree")
        with patch.dict(os.environ, self.env):
            production = read_production(pilot.parent.name)
            self.assertFalse(add_unit.unit_intent_path(production, pilot.name).exists())
            pending = add_unit.opening_record(production, pilot.name)
        legacy = pending.parent.parent / pending.name
        legacy.parent.mkdir(parents=True, exist_ok=True)
        saved = json.dumps({"session_id": member.current_session, "unit_type": "direct", "prompt": "Resume work"})
        _ = legacy.write_text(saved)
        with patch.object(add_unit, "account_for_launch", side_effect=Refusal("fixture stopped before launch")) as select:
            result = self.cli(pilot.name, "--resume", member.current_session, "--cwd", str(worktree))
        self.assertIn("fixture stopped before launch", result.stderr)
        request = cast(add_unit.RequestedUnitLaunch, select.call_args.args[0])
        self.assertFalse(request.allow_namesakes)
        self.assertFalse(legacy.exists())
        self.assertEqual(pending.read_text(), saved)

    def test_one_remaining_intent_cannot_claim_an_unidentified_pane(self) -> None:
        pilot = prepare_pilot_launch(self)
        with patch.dict(os.environ, self.env):
            production = read_production(pilot.parent.name)
            other_doc = production.doc.with_name("other-production.md")
            _ = other_doc.write_bytes(production.doc.read_bytes())
            other = self.staff.record_production(pilot.parent.name + "-other", other_doc, log=Path("docs/other-log.md"))
            intent = add_unit.unit_intent_path(production, pilot.name)
            with patch.object(quota_state, "no_worker_mode", side_effect=intent.is_file):
                result = pilot_cli(self, pilot.name, "--account", "codex2")
            self.assertIn("pilot start deferred", result.stderr)
            self.assertFalse(add_unit.unit_intent_path(read_production(other), pilot.name).exists())
            pending = add_unit.opening_record(production, pilot.name)
            legacy = pending.parent.parent / pending.name
            legacy.parent.mkdir(parents=True, exist_ok=True)
            saved = json.dumps({"session_id": "", "pane": "w1:p2", "unit_type": "direct"})
            _ = legacy.write_text(saved)
            with patch.object(quota_state, "no_worker_mode", return_value=True):
                result = pilot_cli(self, pilot.name, "--account", "codex2")
            self.assertEqual(result.returncode, 2, result.stderr)
            self.assertFalse(pending.exists())
            self.assertEqual(legacy.read_text(), saved)
            self.assertIn("cannot verify the production", result.stderr)
            self.assertIn(shlex.join(["rm", "--", str(legacy)]), result.stderr)

    def test_upgrade_recovers_the_flat_base_after_a_test_brief_commit(self) -> None:
        self.check_flat_brief_base(after_commit=True)

    def test_upgrade_recovers_the_flat_base_before_a_test_brief_commit(self) -> None:
        self.check_flat_brief_base(after_commit=False)

    def check_flat_brief_base(self, *, after_commit: bool) -> None:
        pilot = prepare_pilot_launch(self)
        commit = add_unit.commit_unit
        brief = "Keep the brief after the upgrade."

        def interrupted(request: add_unit.UnitLaunch, transition: add_unit.NoPlanTransition | add_unit.BriefToPlanTransition) -> None:
            if after_commit:
                commit(request, transition)
            raise OSError("interrupted brief commit")

        with patch.object(add_unit, "commit_unit", side_effect=interrupted):
            stopped = pilot_cli(self, pilot.name, brief, "--account", "codex2")
        self.assertIn("interrupted brief commit", stopped.stderr)
        folder = self.checkout / ".git" / "add-unit-admissions"
        legacy = folder / f"{pilot.name}.base"
        _ = (folder / pilot.parent.id / legacy.name).rename(legacy)
        worktree = self.unit_tree(pilot.name)
        self.assertEqual(legacy.read_text().strip(), self.git("-C", str(worktree), "rev-parse", "HEAD").strip())
        with patch.object(add_unit, "launch_session", side_effect=Refusal("fixture stopped before launch")):
            result = pilot_cli(self, pilot.name, brief, "--account", "codex2")
        self.assertIn("fixture stopped before launch", result.stderr)
        self.assertEqual(self.git("-C", str(worktree), "rev-parse", "HEAD"), self.git("rev-parse", "HEAD"))
        self.assertFalse(legacy.exists())

    def test_interrupted_admissions_keep_separate_bases_for_same_named_test_units(self) -> None:
        pilot = prepare_pilot_launch(self)
        with patch.dict(os.environ, self.env):
            production = read_production(pilot.parent.name)
        identity = staff.native_id(fixture_runtime_id("other-parent"))
        other = replace(production, owner=replace(pilot.parent, id=identity, current_session=identity, name="other"))
        launch = add_unit.UnitLaunch(production=production, identity=add_unit.UnitIdentity(pilot.name, pilot.name),
            worktree=self.unit_tree(pilot.name), branch="fixture", plan=add_unit.PlanGiven(Path("docs/plans/given.md")),
            port=add_unit.OmittedCell(), session=add_unit.NewSession(), timeout=5)
        ready = add_unit.ReadyToLaunch(launch, add_unit.NoUnitRow(), add_unit.DirectorAgent("fixture", add_unit.DefaultEffort()))
        second = ready._replace(launch=replace(launch, production=other))
        with (patch.object(add_unit, "admit_unit", return_value=add_unit.UnitAdmissionPending()),
              patch.object(add_unit, "write_stub"), patch.object(add_unit, "commit_unit", side_effect=OSError("interrupted")) as commit,
              patch.object(add_unit, "git") as git):
            for request, base in ((ready, "first"), (second, "second")):
                git.return_value = CompletedProcess([], 0, base, "")
                with self.assertRaisesRegex(OSError, "interrupted"):
                    _ = add_unit.publish_unit(request)
            commit.side_effect = None
            _ = add_unit.publish_unit(second)
            folder = self.checkout / ".git" / "add-unit-admissions"
            first_base = folder / pilot.parent.id / f"{pilot.name}.base"
            self.assertEqual(first_base.read_text().strip(), "first")
            self.assertFalse((folder / identity / first_base.name).exists())
            git.return_value = CompletedProcess([], 0, "first", "")
            _ = add_unit.publish_unit(ready)
            self.assertFalse(first_base.exists())

    def test_retiring_one_pilot_preserves_another_productions_pending_opening(self) -> None:
        pilot = prepare_pilot_launch(self)
        with patch.dict(os.environ, self.env):
            production = read_production(pilot.parent.name)
            self.assert_fresh_codex_unit(production, pilot.name, case="admitted-intent")
            identity = staff.native_id(fixture_runtime_id("other-parent"))
            other = replace(production, owner=replace(pilot.parent, id=identity, current_session=identity, name="other"))
            pending = add_unit.opening_record(other, pilot.name)
            pending.parent.mkdir(parents=True, exist_ok=True)
            saved = json.dumps({"session_id": "", "pane": "w2:p2", "unit_type": "merge"})
            _ = pending.write_text(saved)
            member = staff.authority_snapshot().by_current_session(fixture_runtime_id(pilot.name))
            assert member is not None
            token = uuid4().hex
            staff.remove_unit_for_retirement(member, pilot.parent, (), token)
            staff.finish_unit_retirement(member.id, token)
            with patch.object(remote, "run_remote", return_value=(0, "absent")):
                models_registry.remove_retired_models(None, frozenset(), pilot_reserved=add_unit.pilot_profile_reserved)
            self.assert_fresh_codex_unit(production, pilot.name, case="reuse-retired-name", native_suffix="-new")
            self.assertFalse(add_unit.opening_record(production, pilot.name).exists())
            self.assertEqual(pending.read_text(), saved)

    def test_add_unit_reuses_the_name_after_an_admitted_pilot_retires(self) -> None:
        pilot = prepare_pilot_launch(self)
        with patch.dict(os.environ, self.env):
            production = read_production(pilot.parent.name)
        cases: tuple[tuple[str, staff.UnitType | None], ...] = (("explicit", "direct"), ("default", None), ("legacy", None))
        for mode, unit_type in cases:
            with self.subTest(unit_type=mode):
                name = f"{pilot.name}-{mode}"
                self.assert_fresh_codex_unit(production, name, case="admitted-intent", unit_type="merge")
                with patch.dict(os.environ, self.env):
                    recorded = staff.authority_snapshot()
                    member = recorded.by_current_session(fixture_runtime_id(name))
                    assert member is not None
                    path = add_unit.unit_intent_path(production, name)
                    self.assertIsInstance(add_unit.read_pilot_approval(path), add_unit.ConfirmedPilotPublication)
                    pending = add_unit.opening_record(production, name)
                    self.assertEqual(add_unit.read_opening(pending)["unit_type"], "merge")
                    legacy = pending.parent.parent / pending.name
                    if mode == "legacy":
                        _ = pending.rename(legacy)
                    token = uuid4().hex
                    staff.remove_unit_for_retirement(member, pilot.parent, (), token)
                    staff.finish_unit_retirement(member.id, token)
                    with patch.object(remote, "run_remote", return_value=(0, "absent")):
                        models_registry.remove_retired_models(None, frozenset(), pilot_reserved=add_unit.pilot_profile_reserved)
                    self.assertNotIn(f"unit.{name}", models_registry.parse_registry(pilot.registry.read_text())["roles"])
                self.assert_fresh_codex_unit(production, name, case="reuse-retired-name", native_suffix="-reused",
                                             unit_type=unit_type)
                with patch.dict(os.environ, self.env):
                    self.assertFalse(legacy.exists())
                    reused = staff.authority_snapshot().by_current_session(fixture_runtime_id(name + "-reused"))
                    assert reused is not None
                    self.assertEqual((reused.name, reused.unit_type), (name, staff.UnitDetails("direct")))

    def test_codex_retry_keeps_a_legacy_claim_when_the_enrolled_conversation_runs(self) -> None:
        pilot = prepare_pilot_launch(self)
        with patch.dict(os.environ, self.env):
            production = read_production(pilot.parent.name)
        self.assert_fresh_codex_unit(production, pilot.name, case="admitted-intent")
        with patch.dict(os.environ, self.env):
            record = staff.authority_snapshot()
            member = record.by_current_session(fixture_runtime_id(pilot.name))
            assert member is not None
            owner = models_registry.resolve_profile_owner("unit", member.id, record)
            assert isinstance(owner, models_registry.EnrolledProfileOwner)
            intent = add_unit.unit_intent_path(production, pilot.name)
            fields = cast(dict[str, object], json.loads(intent.read_text()))
            fields["enrollment_revision"] = owner.enrollment_revision
            _ = intent.write_text(json.dumps(fields))
        opening = add_unit.opening_record(production, pilot.name)
        cases: tuple[dict[str, str], ...] = (
            {}, {"first_turn_pid": "199101", "first_turn_start": "123"}, {"launch_marker": "old-launch"},
        )
        for evidence in cases:
            with self.subTest(evidence=evidence):
                claim = json.dumps({"herdr_session": "agents", "pane": "w1:p2", "terminal": "old-terminal", **evidence})
                _ = opening.write_text(claim)
                with (patch.object(pane_reader.HerdrReader, "pane_row", return_value=pane_reader.NoPane("w1:p2")),
                      patch.object(pane_reader.HerdrReader, "panes", return_value=[]),
                      patch.object(herdr, "agent_process_identity", return_value=None),
                      patch.object(herdr, "codex_processes_for_launch", return_value=()),
                      patch.object(herdr, "read_conversation", return_value=herdr.LiveConversation("codex", (199100,))) as read,
                      patch.object(add_unit, "launch_session", side_effect=Refusal("The fixture refused a second launch.")) as launch):
                    result = pilot_cli(self, pilot.name, "--account", "codex2")
                self.assertEqual(result.returncode, 2, result.stderr)
                self.assertIn("the enrolled Codex conversation still runs", result.stderr)
                self.assertIn(f"Run agents stop {member.id} to stop the enrolled unit.", result.stderr)
                self.assertNotIn("to retry", result.stderr)
                self.assertEqual(opening.read_text(), claim)
                read.assert_called_once_with(fixture_runtime_id(pilot.name), "codex")
                launch.assert_not_called()

    def test_codex_retry_checks_the_live_staff_session_when_the_claim_names_an_old_session(self) -> None:
        self.assert_codex_stop_then_retry(replacement=True)

    def test_codex_retry_waits_for_the_daemon_to_release_a_thread_without_a_process(self) -> None:
        native = staff.native_id(fixture_runtime_id("daemon-only-unit"))
        member = staff.StaffRow(native, "test_unit", "fixture-daemon-unit", staff.StaffRoot(), current_session=native)
        with patch.object(herdr, "read_conversation", side_effect=(
                herdr.LiveConversation("codex", ()), herdr.StoppedConversation())):
            with self.assertRaisesRegex(add_unit.EnrolledCodexConversationRunning,
                                        f"the Codex account daemon still holds conversation {native}") as refusal:
                add_unit.require_stopped_codex_unit(member.name, member)
            add_unit.require_stopped_codex_unit(member.name, member)
        self.assertEqual(str(refusal.exception),
                         f"{member.name}: the Codex account daemon still holds conversation {native}. "
                         + "A connection may still have it open. "
                         + "Repeat Add Unit after the last session that uses it ends.")
        self.assertNotIn("agents stop", str(refusal.exception))

    def test_codex_retry_resumes_the_retained_session_after_agents_stop(self) -> None:
        self.assert_codex_stop_then_retry()

    def test_codex_retry_recovers_a_flat_opening_after_a_handoff(self) -> None:
        self.assert_codex_stop_then_retry(replacement=True, legacy=True)

    def test_retirement_after_an_interrupted_codex_reopen_releases_the_flat_opening(self) -> None:
        self.assert_codex_stop_then_retry(replacement=True, retire=True)

    def test_retired_flat_handoff_requires_the_original_codex_receipt(self) -> None:
        self.assert_codex_stop_then_retry(replacement=True, retire=True, legacy=True)

    def assert_codex_stop_then_retry(self, *, replacement: bool = False, legacy: bool = False, retire: bool = False) -> None:
        pilot = prepare_pilot_launch(self)
        with patch.dict(os.environ, self.env):
            production = read_production(pilot.parent.name)
        self.assert_fresh_codex_unit(production, pilot.name, case="admitted-intent")
        pending = add_unit.opening_record(production, pilot.name)
        original = fixture_runtime_id(pilot.name)
        identity = fixture_runtime_id(pilot.name + "-replacement") if replacement else original
        with patch.dict(os.environ, self.env):
            member = staff.authority_snapshot().by_current_session(original)
            assert member is not None and isinstance(member.home, staff.SessionHome)
            if replacement:
                member = staff.publish_owner(member, staff.native_id(identity), "codex", "natedev", started_at=datetime.now(timezone.utc))
        home = member.home
        assert isinstance(home, staff.SessionHome)
        if replacement:
            fields = add_unit.read_opening(pending)
            fields["prompt_attempted"] = "yes"
            _ = pending.write_text(json.dumps(fields))
            rollout = Path(self.env["HOME"]) / ".codex" / "sessions" / f"rollout-{original}.jsonl"
            rollout.parent.mkdir(exist_ok=True)
            (home.path / "sessions").symlink_to(rollout.parent, target_is_directory=True)
            delivered_at = datetime.fromisoformat(fields["launched_at"]) + timedelta(seconds=1)
            _ = rollout.write_text(json.dumps({"type": "event_msg", "timestamp": delivered_at.isoformat(),
                                               "payload": {"type": "user_message", "message": fields["prompt"]}}) + "\n")
        claim = pending.read_bytes()
        if legacy and not retire:
            _ = pending.rename(pending.parent.parent / pending.name)
        pid = 199111
        live_pid = True
        native = pane_reader.NativeAgentProcess(pane_reader.EnvironmentThread(identity), "fixture-start", {})

        def observe(asked: str, kind: str = "") -> herdr.LiveConversation | herdr.StoppedConversation:
            self.assertIn(kind, ("", "codex"))
            if asked == identity and live_pid:
                return herdr.LiveConversation("codex", (pid,))
            return herdr.StoppedConversation()

        def stop_process(target: int, signum: signal.Signals) -> None:
            nonlocal live_pid
            self.assertEqual((target, signum), (pid, signal.SIGTERM))
            live_pid = False

        def process_exists(target: int, started: str) -> bool:
            self.assertEqual((target, started), (pid, native.started))
            return live_pid

        with (patch.object(pane_reader.HerdrReader, "pane_row", return_value=pane_reader.NoPane("w1:p1")),
              patch.object(pane_reader.HerdrReader, "panes", return_value=[]),
              patch.object(herdr, "agent_process_identity", return_value=None),
              patch.object(herdr, "codex_processes_for_launch", return_value=()),
              patch.object(herdr, "read_conversation", side_effect=observe),
              patch.object(add_unit, "launch_session", side_effect=Refusal("The fixture refused a second launch.")) as launch):
            refused = pilot_cli(self, pilot.name, "--account", "codex2")
            self.assertEqual(refused.returncode, 2, refused.stderr)
            self.assertIn(f"the enrolled Codex conversation still runs as {identity}.", refused.stderr)
            self.assertEqual(pending.read_bytes(), claim)
            launch.assert_not_called()
            stop_text = refused.stderr.split(" Run ", 1)[1].split(" to stop ", 1)[0]
            command = shlex.split(stop_text)
            self.assertEqual(command, ["agents", "stop", member.id])
            with (patch.object(stop_resume, "_record_launches"), patch.object(stop_resume, "_retire_prompt"),
                  patch.object(pane_reader, "native_process", return_value=native),
                  patch.object(herdr, "check_native_target", return_value=True),
                  patch.object(stop_resume, "_same_process", side_effect=process_exists),
                  patch.object(stop_resume, "_signal_process", side_effect=stop_process)):
                stopped = invoke_cli(shutdown, lambda: shutdown.main(command[1:]), command[1:], self.env,
                                     self.checkout, production_state=True)
            self.assertEqual(stopped.returncode, 0, stopped.stderr)
            self.assertIsInstance(observe(identity, "codex"), herdr.StoppedConversation)

        pane, terminal = "w2:p2", "new-terminal"
        place = herdr.HerdrPlace("agents", pane)
        process = herdr.AgentProcessIdentity(pid, 123)
        launch_record = pane_launch.launch(pane, identity, str(self.unit_tree(pilot.name)), {}, [], kind="codex")
        launch_record.update(pid=pid, proc_start=native.started)
        verified = add_unit.VerifiedCodexLaunch(place, herdr.SessionTranscript(home.path, identity), launch_record, [])
        with (patch.object(pane_reader.HerdrReader, "pane_row", return_value=pane_reader.NoPane("w1:p1")),
              patch.object(pane_reader.HerdrReader, "panes", return_value=[]),
              patch.object(herdr, "agent_process_identity", return_value=None),
              patch.object(herdr, "codex_processes_for_launch", return_value=()),
              patch.object(herdr, "read_conversation", side_effect=observe),
              patch.object(herdr, "start_server"),
              patch.object(herdr.Herdr, "open_tab", return_value=pane) as open_tab,
              patch.object(herdr.Herdr, "command_terminal", return_value=terminal),
              patch.object(herdr, "launch_prepared_agent", return_value=herdr.AgentLaunched(pane, herdr.PromptSubmissionNotRequired())) as start,
              patch.object(add_unit, "verify_codex_director", return_value=verified),
              patch.object(add_unit, "claimed_codex_process", return_value=process),
              patch.object(herdr.Herdr, "pane_agent_process", return_value=process),
              patch.object(pane_reader, "native_process", return_value=native),
              patch.object(herdr, "local_process_generation_matches", return_value=True),
              patch.object(add_unit, "submit_codex_director", return_value=herdr.PromptSubmitted(datetime.now(timezone.utc))) as submit):
            if not replacement or retire:
                open_tab.side_effect = TimeoutError("The fixture could not open the pane.")
                interrupted = pilot_cli(self, pilot.name, "--account", "codex2")
                self.assertEqual(interrupted.returncode, 2, interrupted.stderr)
                self.assertIn("The fixture could not open the pane.", interrupted.stderr)
                self.assertEqual(add_unit.read_opening(pending)["resume"], identity)
                open_tab.side_effect = None
            retried = None if retire else pilot_cli(self, pilot.name, "--account", "codex2")
        if retire:
            legacy_path = pending.parent.parent / pending.name
            _ = pending.rename(legacy_path)
            if legacy:
                old = {key: value for key, value in add_unit.read_opening(legacy_path).items()
                       if not key.startswith("handoff_")}
                _ = legacy_path.write_text(json.dumps(old))
            with patch.dict(os.environ, self.env):
                current = staff.authority_snapshot().by_id(member.id)
                assert current is not None
                token = uuid4().hex
                staff.remove_unit_for_retirement(current, pilot.parent, (), token)
                staff.finish_unit_retirement(member.id, token)
                with patch.object(remote, "run_remote", return_value=(0, "absent")):
                    models_registry.remove_retired_models(None, frozenset(), pilot_reserved=add_unit.pilot_profile_reserved)
                if legacy:
                    saved = legacy_path.read_bytes()
                    wrong = add_unit.read_opening(legacy_path)
                    wrong["prompt_confirmed_at"] = wrong["launched_at"]
                    _ = legacy_path.write_text(json.dumps(wrong))
                    refused = pilot_cli(self, pilot.name, "--account", "codex2")
                    self.assertIn("cannot verify the production", refused.stderr)
                    self.assertEqual(add_unit.read_opening(legacy_path), wrong)
                    _ = legacy_path.write_bytes(saved)
                self.assert_fresh_codex_unit(production, pilot.name, case="reuse-retired-name", native_suffix="-new")
            self.assertFalse(legacy_path.exists())
            return
        assert retried is not None
        self.assertEqual(retried.returncode, 0, retried.stderr)
        start.assert_called_once()
        self.assertEqual(start.call_args.args[4][-2:], ["resume", identity])
        self.assertEqual(submit.call_count, 0 if replacement else 1)
        self.assertFalse(pending.exists())
        self.assertFalse(add_unit.unit_intent_path(production, pilot.name).exists())
        with patch.dict(os.environ, self.env):
            retained = staff.authority_snapshot().by_id(member.id)
            assert retained is not None
            self.assertEqual(retained.current_session, identity)

    def assert_fresh_codex_unit(self, production: Production, name: str, *, case: str, native_suffix: str = "",
                                unit_type: staff.UnitType | None = None) -> None:
        options = ("docs/plans/given.md",) if case == "plan" else ()
        if unit_type is not None:
            options = (*options, "--unit-type", unit_type)
        pane, terminal, pid = "w1:p1", "pilot-terminal", 199100
        process = herdr.AgentProcessIdentity(pid, 123)
        identity = fixture_runtime_id(name + native_suffix)
        opening = add_unit.opening_record(production, name)
        worktree = self.unit_tree(name)
        environment: dict[str, str] = {}
        arguments: list[str] = []
        events: list[str] = []
        has_session = False
        replacement = case in ("other-codex", "other-wrong-home", "reused-editor", "resumed-replacement")
        running = case in ("prompt-not-delivered", "unproved-legacy") or replacement
        retained = case in ("retained-shell", "prompt-not-delivered")
        current_pane = pane
        attempts = 0
        exited_at_lock = False
        acquire_flock = worker_lifecycle.acquire_flock
        record_lock = f"{self.staff.staff_file}.lock"

        def exit_at_record_lock(handle: int | worker_lifecycle.LockFileDescriptor, *,
                                mode: int = fcntl.LOCK_EX, deadline: float = worker_lifecycle.NO_LOCK_DEADLINE) -> None:
            nonlocal exited_at_lock
            acquire_flock(handle, mode=mode, deadline=deadline)
            if (mode == fcntl.LOCK_EX and getattr(handle, "name", None) == record_lock
                    and add_unit.read_opening(opening).get("session_id") == identity):
                exited_at_lock = True
        real_start_command = herdr.Herdr.start_command
        saved_process = process if case == "live-pid" else (
            herdr.AgentProcessIdentity(pid, 124) if case == "reused-pid" else None)
        if retained or case in ("missing-pane", "legacy-missing-pane", "exited", "reused-pid", "live-pid",
                                "lost-uncaptured-process", "reused-pane", "missing-terminal", "unproved-legacy") or replacement:
            opening.parent.mkdir(parents=True, exist_ok=True)
            fields = {
                "session_id": "", "unit_type": "direct", "prompt": "Wait on standby.", "resume": "",
                "launched_at": datetime.now(timezone.utc).isoformat(), "herdr_session": "agents",
                "pane": pane if retained or case in ("missing-terminal", "unproved-legacy") or replacement else "w1:p2",
                "terminal": terminal,
            }
            if case in ("exited", "reused-pid", "live-pid", "prompt-not-delivered", "reused-pane", "missing-terminal"):
                fields.update(first_turn_pid=str(pid), first_turn_start="123")
            if case in ("lost-uncaptured-process", "missing-pane", "retained-shell", "other-codex", "other-wrong-home"):
                fields["launch_marker"] = "profiles.unit_launch_lost.model=\"gpt-6-astra\""
            if case in ("missing-terminal", "reused-editor", "unproved-legacy"):
                del fields["terminal"]
            if case == "resumed-replacement":
                fields.update(session_id=identity, pane="w1:p2", terminal="missing-terminal",
                              launch_marker="profiles.unit_launch_lost.model=\"gpt-6-astra\"")
            _ = opening.write_text(json.dumps(fields))
        before = opening.read_bytes() if opening.exists() else b""

        def role_start() -> str:
            path = add_unit.SCRIPTS / "hooks/session-start-direct-resume.py"
            main = cast(Callable[[], None], runpy.run_path(str(path))["main"])
            payload = json.dumps({"native_family": "codex", "source": "startup", "session_id": identity})
            output = io.StringIO()
            with patch("sys.stdin", io.StringIO(payload)), redirect_stdout(output):
                main()
            return output.getvalue()

        def prepare_shell(target: str, command: list[str], *, terminal: str) -> None:
            self.assertEqual((target, terminal), (pane, "pilot-terminal"))
            self.assertEqual(command[0], ".")
            exports = shlex.split(Path(command[1]).read_text())
            setting = next(value for value in exports if value.startswith("CODEX_HOME="))
            environment["CODEX_HOME"] = setting.split("=", 1)[1]

        def start_command(client: herdr.Herdr, argv: list[str], kind: str, target: str,
                          timeout: float) -> CompletedProcess[str]:
            nonlocal running, has_session
            result = real_start_command(client, argv, kind, target, timeout)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual((kind, target), ("codex", pane))
            received = self.herdr_calls()[-1]
            self.assertEqual(received[2:4], ["agent", "start"])
            options = received[received.index("--") + 1:]
            claim = add_unit.read_opening(opening)
            self.assertEqual(options[-2:], ["--", claim["first_turn_prompt"]])
            self.assertIn("Do not use tools.", options[-1])
            self.assertNotIn("resume", options)
            self.assertNotIn("--remote-control", options)
            self.assertEqual(role_start(), "")
            environment.update(HERDR_SESSION=client.session, HERDR_PANE_ID=pane)
            arguments[:] = ["codex", *options]
            running = has_session = True
            events.extend(("start", "session report"))
            return result

        def start(host: str, destination: herdr.ExistingPane, _prepared: herdr.PreparedAgentEnvironment,
                  kind: str, argv: list[str], _opening: object, _timeout: int, *,
                  agent: str, client: herdr.Herdr, configured: member_launch.ConfiguredLaunch) -> herdr.AgentLaunched:
            nonlocal running, current_pane, attempts
            del agent, client
            self.assertEqual((kind, destination), ("codex", herdr.ExistingPane(current_pane, terminal)))
            self.assertNotIn("resume", argv)
            self.assertNotIn("--remote-control", argv)
            claim = add_unit.read_opening(opening)
            self.assertEqual(claim["terminal"], terminal)
            self.assertEqual(argv[-2:], ["--", claim["first_turn_prompt"]])
            self.assertIn("Do not use tools.", argv[-1])
            self.assertIsNone(staff.authority_snapshot().by_current_session(identity))
            attempts += 1
            if case == "start-not-delivered" and attempts == 1:
                return herdr.AgentLaunched(pane, herdr.AgentNotStarted("the fixture did not receive the start"))
            events.append("start")
            running = True
            arguments[:] = ["codex", *configured.arguments(), *member_launch.without_settings("codex", argv)]
            if case in ("moved-pane", "lost-move-reply"):
                current_pane = "w2:p3"
            environment.update(accounts.configured_launch_environment(configured),
                               HERDR_SESSION=host, HERDR_PANE_ID=destination.pane)
            if case == "wrong-home":
                environment["CODEX_HOME"] = str(self.root / "other-codex")
                has_native_identity()
            if case == "lost-move-reply":
                raise herdr_types.HerdrFailure("the fixture lost the launch reply after moving the terminal")
            return herdr.AgentLaunched(current_pane, herdr.PromptSubmissionNotRequired())

        def native_session(target: str, _kind: str, _timeout: float) -> str:
            nonlocal has_session
            self.assertNotEqual(case, "standby", "The start command must publish the standby session report")
            self.assertEqual(target, current_pane)
            self.assertTrue(running)
            self.assertEqual(arguments[-2], "--")
            has_session = True
            events.append("session report")
            return identity

        def foreground(target: str, _arguments: Sequence[str] = ()) -> pane_launch.CurrentLaunch:
            self.assertEqual(target, current_pane)
            if case == "other-wrong-home":
                raise Refusal("the Codex pane has another account home")
            if not has_session:
                raise pane_reader.CodexPaneStarting(pane_reader.StartingCodexPane(pid))
            entry = pane_launch.launch(target, identity, str(worktree), environment, arguments, kind="codex")
            entry.update(pid=pid, proc_start="pilot-start")
            return entry

        def activity(_pane: str) -> herdr.PaneAtShell | herdr.PaneRunning:
            return herdr.PaneRunning(("codex",)) if running else herdr.PaneAtShell()

        def process_identity(_pid: int) -> herdr.AgentProcessIdentity | None:
            return saved_process

        def process_generation_matches(_process: herdr.AgentProcessIdentity) -> bool:
            return not exited_at_lock

        def has_native_identity() -> None:
            nonlocal has_session
            has_session = True

        def foreground_process(_target: str, _terminal: str) -> herdr.AgentProcessIdentity:
            if case == "reused-editor" and not attempts:
                raise herdr_types.HerdrFailure("expected one foreground agent process")
            self.assertFalse(exited_at_lock, "Staff publication read Herdr under the record lock.")
            if case == "exit-before-owner" and add_unit.read_opening(opening).get("session_id"):
                raise herdr_types.HerdrFailure("the Codex process exited")
            return process

        def pane_row(target: str) -> dict[str, str] | pane_reader.NoPane:
            if case == "reused-pane" and target == "w1:p2":
                return {"pane_id": target, "terminal_id": "another-terminal"}
            return ({"pane_id": current_pane, "terminal_id": terminal} if target == current_pane
                    else pane_reader.NoPane(target))

        def wait_first_turn(target: str, _timeout: int) -> herdr.ObservedAgentState:
            self.assertEqual(target, current_pane)
            if case == "first-turn-timeout":
                raise TimeoutError("fixture first turn timed out")
            events.append("first turn ended")
            return herdr.ObservedAgentState(herdr.AgentStatus.DONE)

        def submit(target: str, prompt: herdr.OpeningPrompt, at: datetime, _timeout: int) -> herdr.PromptSubmitOutcome:
            self.assertNotEqual(case, "resumed-replacement", "Retry submitted to a process without the launch marker.")
            self.assertEqual(target, current_pane)
            owner = staff.authority_snapshot().by_current_session(identity)
            assert owner is not None
            self.assertEqual((owner.name, owner.parent), (name, staff.ReportsTo(production.owner.id)))
            self.assertEqual(prompt.transcript, herdr.SessionTranscript(Path(environment["CODEX_HOME"]), identity))
            expected_type = unit_type or "direct"
            self.assertEqual(owner.unit_type, staff.UnitDetails(expected_type))
            self.assertIn(f"Read ~/.claude/commands/unit/{expected_type}.md in full.", prompt.text)
            self.assertEqual(add_unit.read_opening(opening)["session_id"], identity)
            if case == "admitted-intent":
                raise SystemExit(91)
            if case == "standby":
                self.assertIn("Read ~/.claude/commands/unit/direct.md in full.", role_start())
                return herdr.PromptNotSubmitted("destination never became ready for input", state="not_sent")
            events.append("opening")
            return herdr.PromptSubmitted(at)

        def retry_standby() -> CompletedProcess[str]:
            saved = add_unit.read_opening(opening)
            self.assertEqual(saved["session_id"], identity)
            self.assertNotIn("prompt_attempted", saved)
            owner = staff.authority_snapshot().by_current_session(identity)
            assert owner is not None
            self.assertEqual(owner.name, name)
            self.assertTrue(add_unit.unit_intent_path(production, name).is_file())
            info = {"shell_pid": pid - 1, "foreground_process_group_id": pid,
                    "foreground_processes": [{"pid": pid, "argv": arguments}]}
            foreground_test_support.write_reply_argv(Path(self.env["HERDR_PROC"]), {"process_info": info})
            rollout = Path(self.env["HOME"]) / ".codex" / "sessions" / f"rollout-{identity}.jsonl"
            rollout.parent.mkdir(exist_ok=True)
            (Path(environment["CODEX_HOME"]) / "sessions").symlink_to(rollout.parent, target_is_directory=True)
            at = datetime.fromisoformat(saved["launched_at"]) + timedelta(seconds=1)
            sent = ""

            def result(*command: str) -> dict[str, object]:
                if command == ("agent", "get", pane):
                    return {"agent": {"agent": "codex", "agent_status": "done", "interactive_ready": True}}
                self.assertEqual(command, ("pane", "process-info", "--pane", pane))
                return {"process_info": info}

            def run(*command: str) -> str:
                nonlocal sent
                if command == ("pane", "read", pane, "--source", "visible", "--format", "ansi"):
                    return ("› \x1b[2mAsk Codex to do anything\x1b[0m\n\n"
                            "  pilot-director unit for pilot-showrunner |\n"
                            "  ~/worktrees/pilot-director/worktree | pilot-\n"
                            "  director…\n"
                            "  ← for agents · ? for shortcuts             ⚠ 1 warning · f2 to view")
                self.assertEqual(command[:3], ("agent", "prompt", pane))
                self.assertEqual(len(command), 4)
                self.assertIn(saved["prompt"], command[3])
                self.assertEqual(staff.by_id(owner.id), owner)
                self.assertEqual(add_unit.read_opening(opening).get("prompt_attempted"), "yes")
                self.assertEqual(sent, "", "The launcher typed the opening again.")
                sent = command[3]
                events.append("opening")
                raise SystemExit(91)

            with (patch.object(pane_reader.HerdrReader, "result", side_effect=result),
                  patch.object(pane_reader.HerdrReader, "run", side_effect=run),
                  patch.object(herdr.Herdr, "submit_opening_prompt", REAL_OPENING_SUBMIT),
                  patch.object(sessions, "running_sessions", return_value=[])):
                stopped = pilot_cli(self, name, *options, "--account", "codex2")
                self.assertEqual(stopped.returncode, 91, stopped.stderr)
                waiting = pilot_cli(self, name, *options, "--account", "codex2", "--timeout", "0.05")
                self.assertEqual(waiting.returncode, 2, waiting.stderr)
                self.assertTrue(opening.exists())
                with rollout.open("a", encoding="utf-8") as stream:
                    _ = stream.write(json.dumps({"type": "event_msg", "timestamp": at.isoformat(),
                        "payload": {"type": "user_message", "message": sent}}) + "\n")
                return pilot_cli(self, name, *options, "--account", "codex2")

        native_process = pane_reader.NativeAgentProcess(pane_reader.EnvironmentThread(identity), "pilot-start", environment)
        launch = nullcontext() if case == "standby" else patch.object(herdr, "launch_prepared_agent", side_effect=start)
        lock = (patch.object(worker_lifecycle, "acquire_flock", side_effect=exit_at_record_lock)
                if case == "exit-during-staff-lock" else nullcontext())
        replacement_pane = herdr.HerdrPlace("agents", pane)
        replacement_launch = add_unit.VerifiedCodexLaunch(replacement_pane,
            herdr.SessionTranscript(self.root / "codex2", identity),
            {**pane_launch.launch(pane, identity, str(worktree), {}, arguments, kind="codex"),
             "pid": pid, "proc_start": "pilot-start"}, arguments)
        with (ExitStack() as patches, patch.object(herdr.Herdr, "run_in_pane", side_effect=prepare_shell),
              patch.object(herdr.Herdr, "start_command", autospec=True, side_effect=start_command),
              patch.object(herdr.Herdr, "open_tab", return_value="w2:p2" if case == "reused-editor" else pane) as opened,
              patch.object(herdr.Herdr, "command_terminal", return_value=terminal),
              patch.object(pane_reader.HerdrReader, "panes", side_effect=lambda: [pane_row(current_pane)] if running else []),
              patch.object(pane_reader.HerdrReader, "pane_row", side_effect=pane_row),
              patch.object(herdr.Herdr, "pane_activity", side_effect=activity),
              patch.object(herdr, "agent_process_identity", side_effect=process_identity),
              patch.object(herdr.Herdr, "pane_agent_process", side_effect=foreground_process),
              patch.object(herdr, "codex_processes_for_launch",
                           return_value=(process,) if case == "lost-uncaptured-process" else ()),
              patch.object(herdr.Herdr, "codex_launch", side_effect=foreground),
              patch.object(herdr.Herdr, "native_session", side_effect=native_session),
              patch.object(herdr.Herdr, "prompt_terminal") as prompted,
              patch.object(herdr.Herdr, "wait_turn_end", side_effect=wait_first_turn),
              patch.object(pane_reader, "native_process", return_value=native_process),
              patch.object(herdr.Herdr, "native_pane_process", return_value=native_process),
              patch.object(pane_record, "process_arguments", return_value=arguments)):
            _ = patches.enter_context(launch)
            _ = patches.enter_context(lock)
            if case == "resumed-replacement":
                _ = patches.enter_context(patch.object(herdr, "read_conversation", return_value=herdr.LiveConversation("codex", (pid,))))
                _ = patches.enter_context(patch.object(pane_reader, "process_placement", return_value=replacement_pane))
                _ = patches.enter_context(patch.object(add_unit, "verify_codex_director", return_value=replacement_launch))
            _ = patches.enter_context(patch.object(herdr, "start_server"))
            _ = patches.enter_context(patch.object(herdr, "local_process_generation_matches",
                                                   side_effect=process_generation_matches))
            if case == "standby":
                with patch.object(herdr.Herdr, "submit_opening_prompt", side_effect=submit):
                    pending = pilot_cli(self, name, *options, "--account", "codex2")
                self.assertEqual(pending.returncode, 2, pending.stderr)
                self.assertIn("destination never became ready for input", pending.stderr)
                result = retry_standby()
            else:
                with patch.object(herdr.Herdr, "submit_opening_prompt", side_effect=submit):
                    if replacement or case == "unproved-legacy":
                        result = pilot_cli(self, name, *options, "--account", "codex2")
                        self.assertEqual(result.returncode, 2, result.stdout + result.stderr)
                        self.assertIn("to inspect", result.stderr)
                        self.assertNotIn("SIGTERM", result.stderr)
                        self.assertEqual(opening.read_bytes(), before)
                        opened.assert_not_called()
                        if case != "reused-editor":
                            self.assertIsNone(staff.authority_snapshot().by_current_session(identity))
                            return
                        self.assertIn(shlex.join(["rm", "--", str(opening)]), result.stderr)
                        opening.unlink()
                        current_pane = "w2:p2"
                    if case in ("lost-uncaptured-process", "wrong-home", "exit-before-owner", "first-turn-timeout",
                                "exit-during-staff-lock"):
                        result = pilot_cli(self, name, *options, "--account", "codex2")
                        self.assertEqual(result.returncode, 2, result.stdout + result.stderr)
                        self.assertIsNone(staff.authority_snapshot().by_current_session(identity))
                        if case not in ("exit-before-owner", "exit-during-staff-lock"):
                            self.assertIn("to stop the saved process", result.stderr)
                        if case == "lost-uncaptured-process":
                            opened.assert_not_called()
                        return
                    if case in ("lost-move-reply", "prompt-not-delivered", "live-pid", "start-not-delivered"):
                        stopped = pilot_cli(self, name, *options, "--account", "codex2")
                        self.assertEqual(stopped.returncode, 2, stopped.stderr)
                        self.assertIn("to retry", stopped.stderr)
                        self.assertIsNone(staff.authority_snapshot().by_current_session(identity))
                        if case in ("lost-move-reply", "start-not-delivered"):
                            self.assertEqual(add_unit.read_opening(opening)["pane"], pane)
                        else:
                            self.assertIn("to stop the saved process", stopped.stderr)
                            self.assertIn("AgentProcessIdentity(199100, 123)", stopped.stderr)
                            opened.assert_not_called()
                            self.assertEqual(events, [])
                            saved_process = None
                            running = False
                    result = pilot_cli(self, name, *options, "--account", "codex2")
            if case == "admitted-intent":
                self.assertEqual(result.returncode, 91, result.stderr)
                return
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(opened.call_count, int(not retained))
            prompted.assert_not_called()
        self.assertEqual(events, ["start", "session report", "first turn ended", "opening"])
        self.assertFalse(opening.exists())
        self.assertFalse(add_unit.unit_intent_path(production, name).exists())

    def test_prune_checks_peer_reservations_before_locking_the_registry(self) -> None:
        pilot = prepare_pilot_launch(self)
        key = f"unit.{pilot.name}.model"
        registry = write_registry(self.root / "prune-models.conf", {"roles": {key.removesuffix(".model"): PILOT_PROFILE}})
        lock = registry.with_name(registry.name + ".lock")

        def peer_reservation(_address: registry_rows.RoleKey, _value: str, _record: staff.StaffSnapshot) -> bool:
            with lock.open("a") as handle:
                try:
                    fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
                except BlockingIOError:
                    self.fail("Prune checked a peer reservation under the registry lock.")
            return False

        with patch.dict(os.environ, {**self.env, "MODELS_CONFIG_FILE": str(registry), "MODELS_CONFIG_PUBLISH": "0"}):
            record = replace(staff.authority_snapshot(), retired_test_model_keys=frozenset((key,)))
            with (patch.object(staff, "authority_snapshot", return_value=record),
                  patch.object(staff, "local_snapshot", return_value=record)):
                models_registry.remove_retired_models(None, frozenset(), pilot_reserved=peer_reservation)
        self.assertNotIn(key.removesuffix(".model"), models_registry.parse_registry(registry.read_text()).get("roles", {}))

    def test_prune_requires_the_peer_to_confirm_the_pilot_is_absent(self) -> None:
        key = "unit.retired-test-pilot.model"
        registry = write_registry(self.root / "prune-models.conf", {"roles": {key.removesuffix(".model"): PILOT_PROFILE}})
        identity = staff.native_id(fixture_runtime_id("remote-production"))
        parent = staff.StaffRow(identity, "test_showrunner", "remote-production", staff.StaffRoot(),
                                current_session=identity, doc=staff.LiveDoc("mac", self.doc))
        record = staff.StaffSnapshot((parent,), retired_test_model_keys=frozenset((key,)))
        with (patch.dict(os.environ, {**self.env, "MODELS_CONFIG_FILE": str(registry), "MODELS_CONFIG_PUBLISH": "0"}),
              patch.object(sys, "platform", "linux"),
              patch.object(remote, "local_machine", return_value="natedev"),
              patch.object(remote, "other_machine", return_value="mac"),
              patch.object(staff, "authority_snapshot", return_value=record),
              patch.object(staff, "local_snapshot", return_value=record),
              patch.object(remote, "run_remote") as peer):
            for reply in ((255, ""), (1, "unavailable"), (0, "unknown"), (0, "active"), (0, "absent")):
                with self.subTest(reply=reply):
                    peer.reset_mock(return_value=True)
                    peer.return_value = reply
                    models_registry.remove_retired_models(None, frozenset(), pilot_reserved=add_unit.pilot_profile_reserved)
                    peer.assert_called_once_with(["_pilot-intent-active", key, PILOT_PROFILE])
                    roles = models_registry.parse_registry(registry.read_text()).get("roles", {})
                    self.assertEqual(key.removesuffix(".model") in roles, reply != (0, "absent"))

    def test_prune_clears_an_absent_unit_key_only_after_the_peer_checks_all_profiles(self) -> None:
        key = "unit.retired-pilot.model"
        registry = write_registry(self.root / "prune-models.conf", {"roles": {}})
        identity = staff.native_id(fixture_runtime_id("remote-production"))
        parent = staff.StaffRow(identity, "test_showrunner", "remote-production", staff.StaffRoot(),
                                current_session=identity, doc=staff.LiveDoc("mac", self.doc))
        record = staff.StaffSnapshot((parent,), retired_test_model_keys=frozenset((key,)))
        environment = {**self.env, "MODELS_CONFIG_FILE": str(registry), "MODELS_CONFIG_PUBLISH": "0"}
        with (patch.dict(os.environ, environment), patch.object(staff, "authority_snapshot", return_value=record),
              patch.object(staff, "is_owner", return_value=True), patch.object(staff, "clear_retired_test_model_keys") as clear,
              patch.object(remote, "local_machine", return_value="natedev"),
              patch.object(remote, "other_machine", return_value="mac"),
              patch.object(remote, "run_remote") as peer):
            for reply in ((0, "active"), (2, "unsupported"), (0, "absent")):
                with self.subTest(reply=reply):
                    peer.reset_mock()
                    clear.reset_mock()
                    peer.return_value = reply
                    models_registry.remove_retired_models(None, frozenset(), pilot_reserved=add_unit.pilot_profile_reserved)
                    peer.assert_called_once_with(["_pilot-intent-active", key])
                    expected: frozenset[str] = frozenset((key,)) if reply == (0, "absent") else frozenset()
                    clear.assert_called_once_with(expected)

    def test_prune_reports_an_unreachable_mac_and_removes_local_rows(self) -> None:
        remote_id = staff.native_id(fixture_runtime_id("remote-production"))
        peer_parent = staff.StaffRow(remote_id, "test_showrunner", "remote-production", staff.StaffRoot(),
                                     current_session=remote_id, doc=staff.LiveDoc("mac", self.doc))
        local_id = staff.native_id(fixture_runtime_id("local-production"))
        local_parent = staff.StaffRow(local_id, "showrunner", "local-production", staff.StaffRoot(),
                                      current_session=local_id, doc=staff.LiveDoc("natedev", self.root / "local-production.md"))
        kept = ("unit.orphan.model", "unit.remote-production/orphan.model")
        pruned = ("unit.local-production/orphan.model", f"unit.%00/{fixture_runtime_id('retired-test-unit')}.model")
        record = staff.StaffSnapshot((peer_parent, local_parent), retired_test_model_keys=frozenset((*kept, *pruned)))
        roles = dict.fromkeys((key.removesuffix(".model") for key in (*kept, *pruned)), PILOT_PROFILE)
        registry = write_registry(self.root / "prune-models.conf", {"roles": roles}, replace_sections=("roles",))
        environment = {**self.env, "MODELS_CONFIG_FILE": str(registry), "MODELS_CONFIG_PUBLISH": "0"}
        arguments = ["prune-test-state"]
        with (patch.object(staff, "authority_snapshot", return_value=record),
              patch.object(staff, "local_snapshot", return_value=record),
              patch.object(staff, "is_owner", return_value=True), patch.object(role_map, "is_role_map_host", return_value=True),
              patch.object(remote, "local_machine", return_value="natedev"),
              patch.object(remote, "other_machine", return_value="mac"),
              patch.object(remote, "run_remote", return_value=(255, "")) as peer,
              patch.object(moves, "test_pin_members", return_value=frozenset()), patch.object(moves, "remove_retired_test_pins")):
            result = invoke_cli(shutdown, lambda: shutdown.main(arguments), arguments, environment, self.checkout,
                                production_state=True)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertCountEqual(result.stderr.splitlines(),
                              [f"Kept {key} because mac did not answer the pilot intent check." for key in kept])
        self.assertEqual(models_registry.parse_registry(registry.read_text())["roles"],
                         dict.fromkeys((key.removesuffix(".model") for key in kept), PILOT_PROFILE))
        self.assertCountEqual([call.args[0][1] for call in peer.call_args_list], kept)

    def test_prune_reports_an_unknown_document_host_or_a_failed_intent_check(self) -> None:
        key = "unit.retired-pilot.model"
        registry = write_registry(self.root / "prune-models.conf", {"roles": {key.removesuffix(".model"): PILOT_PROFILE}})
        identity = staff.native_id(fixture_runtime_id("remote-production"))
        environment = {**self.env, "MODELS_CONFIG_FILE": str(registry), "MODELS_CONFIG_PUBLISH": "0"}
        for host, calls, reason in (
            ("other-host", 0, "the pilot intent check has no route to other-host"),
            ("mac", 1, "the pilot intent check failed"),
        ):
            parent = staff.StaffRow(identity, "test_showrunner", "remote-production", staff.StaffRoot(),
                                    current_session=identity, doc=staff.LiveDoc(host, self.doc))
            record = staff.StaffSnapshot((parent,), retired_test_model_keys=frozenset((key,)))
            stderr = io.StringIO()
            with (self.subTest(host=host), patch.dict(os.environ, environment),
                  patch.object(staff, "authority_snapshot", return_value=record),
                  patch.object(remote, "local_machine", return_value="natedev"),
                  patch.object(remote, "other_machine", return_value="mac"),
                  patch.object(remote, "run_remote", side_effect=OSError("fixture check failed")) as peer,
                  redirect_stderr(stderr)):
                models_registry.remove_retired_models(None, frozenset(), pilot_reserved=add_unit.pilot_profile_reserved)
                self.assertEqual(stderr.getvalue(), f"Kept {key} because {reason}.\n")
                self.assertEqual(peer.call_count, calls)
                self.assertEqual(models_registry.parse_registry(registry.read_text())["roles"][key.removesuffix(".model")], PILOT_PROFILE)

    def test_prune_keeps_a_replaced_profile_without_a_checked_reservation(self) -> None:
        key = "unit.replaced.model"
        updated = "codex:gpt-6-astra:high"
        registry = write_registry(self.root / "prune-models.conf", {"roles": {key.removesuffix(".model"): PILOT_PROFILE}})

        def peer(_address: registry_rows.RoleKey, value: str, _record: staff.StaffSnapshot) -> bool:
            self.assertEqual(value, PILOT_PROFILE)
            _ = registry.write_text(registry.read_text().replace(PILOT_PROFILE, updated))
            return False

        with patch.dict(os.environ, {**self.env, "MODELS_CONFIG_FILE": str(registry), "MODELS_CONFIG_PUBLISH": "0"}):
            record = replace(staff.authority_snapshot(), retired_test_model_keys=frozenset((key,)))
            with (patch.object(staff, "authority_snapshot", return_value=record),
                  patch.object(staff, "local_snapshot", return_value=record)):
                models_registry.remove_retired_models(None, frozenset(), pilot_reserved=peer)
        self.assertEqual(models_registry.parse_registry(registry.read_text())["roles"][key.removesuffix(".model")], updated)

    def test_prune_preserves_an_older_pilot_before_retry_after_a_document_move(self) -> None:
        pilot = prepare_pilot_launch(self)
        with patch.dict(os.environ, self.env):
            production = read_production(pilot.parent.name)
            intent = add_unit.unit_intent_path(production, pilot.name)
            with patch.object(quota_state, "no_worker_mode", side_effect=intent.is_file):
                result = pilot_cli(self, pilot.name, "--account", "codex2")
            self.assertIn("pilot start deferred", result.stderr)
            locator = staff.record_path().with_name("pilot-launch-intents") / pilot.parent.id / intent.name
            locator.unlink()
            before = pilot.registry.read_bytes()
            write_legacy_receipt(pilot.parent.id)
            destination = staff.LiveDoc(remote.local_machine(), production.doc.with_name("moved-production.md"))
            production_admission.prepare_document_rebind(pilot.parent, destination)
            _ = production.doc.rename(destination.path)
            # Prune can run before Staff records the new document path.
            key = f"unit.{pilot.name}.model"
            record = replace(staff.authority_snapshot(), retired_test_model_keys=frozenset((key,)))
            with (patch.dict(os.environ, {"MODELS_CONFIG_PUBLISH": "0"}),
                  patch.object(staff, "authority_snapshot", return_value=record),
                  patch.object(staff, "local_snapshot", return_value=record),
                  patch.object(remote, "run_remote", return_value=(0, "absent")) as peer):
                models_registry.remove_retired_models(None, frozenset(), pilot_reserved=add_unit.pilot_profile_reserved)
            self.assertEqual(pilot.registry.read_bytes(), before)
            peer.assert_not_called()
            moved = production_admission.complete_document_rebind(pilot.parent, destination)
            self.assertEqual(locator.read_text().strip(), str(intent))
            self.assertEqual(add_unit.unit_intent_path(read_production(moved), pilot.name), intent)

    def test_pilot_retry_keeps_its_publication_and_pending_native_pane(self) -> None:
        pilot = prepare_pilot_launch(self)
        identity, pane, pid = fixture_runtime_id(pilot.name), "w1:p1", 199100
        worktree = self.unit_tree(pilot.name)
        options = ("--account", "codex2")
        with patch.dict(os.environ, self.env):
            production = read_production(pilot.parent.name)
            authority = role_map.read_authoritative_role_map()
            with (patch.object(role_map, "is_role_map_host", return_value=False),
                  patch.object(role_map, "ssh_role_map", return_value=role_map.encode_role_map(authority))):
                self.assertEqual(role_map.read_role_map(fresh=True).workers, "codex2")
        intent = add_unit.unit_intent_path(production, pilot.name)
        opening = add_unit.opening_record(production, pilot.name)
        profile_key = f"unit.{pilot.name}"
        registry_checkout = pilot.registry.parent.parent
        staff_before = self.staff.staff_file.read_bytes()

        def assert_authority_refuses(saved_intent: bytes | None, tip: str) -> None:
            configuration = pilot.registry.read_bytes()
            for problem in ("changed selection", "offline"):
                with self.subTest(problem=problem, published=saved_intent is not None), \
                        patch.object(role_map, "is_role_map_host", return_value=False):
                    changed = role_map.encode_role_map(replace(authority, test=role_map.TestAccounts(codex="codex3")))
                    with patch.object(role_map, "ssh_role_map", return_value=changed,
                                      side_effect=OSError("fixture authority is offline") if problem == "offline" else None):
                        refused = pilot_cli(self, pilot.name, *options)
                    expected = ("the codex test account is codex3" if problem == "changed selection"
                                else "fixture authority is offline")
                    self.assertIn(expected, refused.stderr)
                    self.assertEqual(intent.read_bytes() if intent.is_file() else None, saved_intent)
                    self.assertEqual(self.staff.staff_file.read_bytes(), staff_before)
                    self.assertEqual(pilot.registry.read_bytes(), configuration)
                    self.assertEqual(self.git("--git-dir", str(pilot.remote), "rev-parse", "main"), tip)
                    self.assertFalse(worktree.exists())
                    self.assertEqual(self.herdr_calls(), [])

        assert_authority_refuses(None, self.git("--git-dir", str(pilot.remote), "rev-parse", "main"))
        with patch.object(quota_state, "no_worker_mode", side_effect=intent.is_file):
            interrupted = pilot_cli(self, pilot.name, *options)
        self.assertEqual(interrupted.returncode, 2, interrupted.stdout + interrupted.stderr)
        self.assertIn("pilot start deferred: no-worker mode", interrupted.stderr)
        saved = cast(dict[str, object], json.loads(intent.read_text()))
        saved_intent = intent.read_bytes()
        commit = self.git("--git-dir", str(pilot.remote), "rev-parse", "main")
        self.assertEqual((saved["parent_id"], saved["name"], saved["account"], saved["profile"], saved["profile_commit"]),
                         (pilot.parent.id, pilot.name, "codex2", PILOT_PROFILE, commit))
        self.assertIs(saved["pilot_expected_absent"], True)
        self.assertEqual(saved["pilot_publication"], "confirmed")
        self.assertEqual(saved["key"], profile_key + ".model")
        self.assertIn(f"{profile_key}={PILOT_PROFILE}",
                      self.git("--git-dir", str(pilot.remote), "show", f"{commit}:config/models.conf"))
        before_prune = pilot.registry.read_bytes()
        with patch.dict(os.environ, self.env):
            models_registry.remove_retired_models(None, frozenset(), pilot_reserved=add_unit.pilot_profile_reserved)
        self.assertEqual(pilot.registry.read_bytes(), before_prune)
        with self.subTest(operation="prune after the production document moves"):
            moved = replace(pilot.parent, doc=staff.LiveDoc("mac", self.root / "moved-production.md"))
            record = staff.StaffSnapshot((moved,), retired_test_model_keys=frozenset((profile_key,)))
            with (patch.dict(os.environ, {**self.env, "MODELS_CONFIG_PUBLISH": "0"}),
                  patch.object(staff, "authority_snapshot", return_value=record),
                  patch.object(remote, "run_remote", return_value=(0, "absent")) as peer):
                models_registry.remove_retired_models(None, frozenset(), pilot_reserved=add_unit.pilot_profile_reserved)
            self.assertEqual(pilot.registry.read_bytes(), before_prune)
            peer.assert_not_called()
        with self.subTest(operation="prune without retirement evidence or a launch intent"):
            saved_intent = intent.read_bytes()
            intent.unlink()
            try:
                with (patch.dict(os.environ, {**self.env, "MODELS_CONFIG_PUBLISH": "0"}),
                      patch.object(remote, "run_remote", return_value=(0, "absent"))):
                    models_registry.remove_retired_models(None, frozenset(), pilot_reserved=add_unit.pilot_profile_reserved)
                self.assertEqual(pilot.registry.read_bytes(), before_prune)
            finally:
                _ = intent.write_bytes(saved_intent)
        self.assertEqual(self.staff.staff_file.read_bytes(), staff_before)
        self.assertFalse(worktree.exists())
        self.assertEqual(self.herdr_calls(), [])

        with self.subTest(operation="drop confirmed pilot intent"):
            configuration = pilot.registry.read_bytes()
            arguments = ["--production", pilot.parent.name, pilot.name, "--drop-launch-intent"]
            refused = invoke_cli(add_unit, lambda: add_unit.main(arguments), arguments, self.env, self.checkout,
                                 production_state=True)
            self.assertEqual(refused.returncode, 2, refused.stdout + refused.stderr)
            self.assertIn("cannot drop a launch intent with a confirmed pilot publication", refused.stderr)
            self.assertEqual(intent.read_bytes(), saved_intent)
            self.assertEqual(pilot.registry.read_bytes(), configuration)
            self.assertEqual(self.git("--git-dir", str(pilot.remote), "rev-parse", "main"), commit)
            self.assertEqual(self.staff.staff_file.read_bytes(), staff_before)
            self.assertFalse(worktree.exists())
            self.assertEqual(self.herdr_calls(), [])

        with main_push_lock.merge_lock(registry_checkout, "pilot-retry-test"):
            pending_publication = pilot_cli(self, pilot.name, *options)
        self.assertIn("publication is pending", pending_publication.stderr)
        self.assertIn("A merge of pilot-retry-test runs now. Run the same command again when it ends.",
                      pending_publication.stderr)
        self.assertEqual(intent.read_bytes(), saved_intent)
        self.assertEqual(self.staff.staff_file.read_bytes(), staff_before)
        self.assertFalse(worktree.exists())

        assert_authority_refuses(saved_intent, commit)

        published_text = pilot.registry.read_text()
        with self.subTest(problem="a local draft masks a changed shared profile"):
            _ = write_registry(pilot.registry, {"roles": {profile_key.removesuffix(".model"): "codex:astra:high"}}, update=True)
            _ = self.git("commit", "-qam", "Change the shared pilot profile", cwd=registry_checkout)
            _ = self.git("push", "origin", "main", cwd=registry_checkout)
            changed = self.git("--git-dir", str(pilot.remote), "rev-parse", "main")
            _ = pilot.registry.write_text(published_text)
            refused = pilot_cli(self, pilot.name, *options)
            self.assertNotEqual(refused.returncode, 0, refused.stdout)
            self.assertIn("published pilot row changed", refused.stderr)
            self.assertEqual(intent.read_bytes(), saved_intent)
            self.assertEqual(pilot.registry.read_text(), published_text)
            self.assertEqual(self.git("--git-dir", str(pilot.remote), "rev-parse", "main"), changed)
            self.assertEqual(self.staff.staff_file.read_bytes(), staff_before)
            self.assertFalse(worktree.exists())
            self.assertEqual(self.herdr_calls(), [])
        _ = self.git("reset", "--hard", commit, cwd=registry_checkout)
        _ = self.git("push", "--force-with-lease", "origin", "main", cwd=registry_checkout)

        arguments: list[str] = []
        environment: dict[str, str] = {}
        starts: list[herdr.ExistingPane] = []
        starting = True
        capacity_lost = False
        verify_director = add_unit.verify_codex_director

        def start(host: str, destination: herdr.ExistingPane, prepared: herdr.PreparedAgentEnvironment,
                  kind: str, options: list[str], prompt: object, timeout_ms: int, *, agent: str,
                  client: herdr.Herdr, configured: member_launch.ConfiguredLaunch) -> herdr.AgentLaunched:
            del timeout_ms, agent, client
            starts.append(destination)
            self.assertEqual(kind, "codex")
            self.assertIsInstance(prompt, herdr.NoOpeningPrompt)
            self.assertNotIn("--remote-control", options)
            self.assertEqual(Path(prepared.env[member_launch.UNIT_LAUNCH_INTENT_ENV]), intent)
            self.assertEqual((configured.account.label, configured.model, configured.effort),
                             ("codex2", "gpt-6-astra", "xhigh"))
            arguments[:] = ["codex", *configured.arguments(), *member_launch.without_settings("codex", options)]
            environment.update(accounts.configured_launch_environment(configured), HERDR_SESSION=host, HERDR_PANE_ID=pane)
            return herdr.AgentLaunched(pane, herdr.PromptSubmissionNotRequired())

        def foreground(_pane: str) -> pane_launch.CurrentLaunch:
            if starting:
                raise pane_reader.CodexSessionPending(f"pid {pid}: Codex launch identity is unavailable")
            entry = pane_launch.launch(pane, identity, str(worktree), environment, arguments, kind="codex")
            entry.update(pid=pid, proc_start="pilot-start")
            return entry

        def verify_then_lose_capacity(place: herdr.HerdrPlace, home: Path, folder: Path,
                                      settings: LaunchSettings) -> add_unit.VerifiedCodexLaunch:
            nonlocal capacity_lost
            verified = verify_director(place, home, folder, settings)
            capacity_lost = True
            return verified

        def submit(_pane: str, prompt: herdr.OpeningPrompt, at: datetime, _timeout: int) -> herdr.PromptSubmitted:
            self.assertEqual(prompt.transcript, herdr.SessionTranscript(pilot.account_home, identity))
            self.assertEqual(add_unit.read_opening(opening)["session_id"], identity)
            owner = staff.authority_snapshot().by_current_session(identity)
            assert owner is not None
            self.assertEqual((owner.name, owner.parent), (pilot.name, staff.ReportsTo(pilot.parent.id)))
            return herdr.PromptSubmitted(at)

        def process_arguments(_pid: int) -> list[str]:
            return arguments

        with (patch.object(herdr, "start_server"), patch.object(herdr, "launch_prepared_agent", side_effect=start),
              patch.object(herdr.Herdr, "open_tab", return_value=pane) as opened,
              patch.object(herdr.Herdr, "command_terminal", return_value="pilot-terminal"),
              patch.object(pane_reader.HerdrReader, "pane_row", return_value={"terminal_id": "pilot-terminal"}),
              patch.object(herdr.Herdr, "pane_activity", return_value=herdr.PaneRunning(("codex",))),
              patch.object(herdr.Herdr, "pane_agent_process", return_value=herdr.AgentProcessIdentity(pid, 123)),
              patch.object(herdr, "local_process_generation_matches", return_value=True),
              patch.object(herdr.Herdr, "wait_turn_end", return_value=herdr.ObservedAgentState(herdr.AgentStatus.DONE)),
              patch.object(herdr.Herdr, "codex_launch", side_effect=foreground),
              patch.object(pane_reader, "native_process", return_value=pane_reader.NativeAgentProcess(
                  pane_reader.EnvironmentThread(identity), "pilot-start", environment)),
              patch.object(pane_record, "process_arguments", side_effect=process_arguments),
              patch.object(add_unit, "verify_codex_director", side_effect=verify_then_lose_capacity),
              patch.object(quota_state, "no_worker_mode", side_effect=lambda: capacity_lost),
              patch.object(herdr.Herdr, "submit_opening_prompt", side_effect=submit) as submitted):
            pending = pilot_cli(self, pilot.name, *options)
            self.assertIn("identity is unavailable", pending.stderr)
            receipt = add_unit.read_opening(opening)
            self.assertEqual((receipt["pane"], receipt["terminal"], receipt["session_id"]), (pane, "pilot-terminal", ""))
            self.assertEqual(intent.read_bytes(), saved_intent)
            self.assertEqual(self.staff.staff_file.read_bytes(), staff_before)
            submitted.assert_not_called()
            starting = False
            resumed = pilot_cli(self, pilot.name, *options)
            self.assertTrue(capacity_lost)
            self.assertEqual(resumed.returncode, 0, resumed.stderr)
            opened.assert_called_once()
            submitted.assert_called_once()
        self.assertEqual(starts, [herdr.ExistingPane(pane, "pilot-terminal")])
        self.assertEqual(environment["CODEX_HOME"], str(pilot.account_home))
        owner = staff.authority_snapshot().by_current_session(identity)
        assert owner is not None
        self.assertEqual((owner.current_session, owner.home, owner.ownership),
                         (identity, staff.SessionHome(pilot.account_home), staff.RecordedOwnership(1, "codex", "natedev")))
        self.assertEqual([row for row in staff.find(kind="test_unit") if row.name == pilot.name], [owner])
        self.assertEqual(self.git("--git-dir", str(pilot.remote), "rev-parse", "main"), commit)
        self.assertFalse(opening.exists())
        self.assertFalse(intent.exists())

        with self.subTest(problem="interruption before parent acknowledgment"):
            self.assert_pilot_acknowledgment(pilot.name)

        with self.subTest(problem="the unit default changes before publication"):
            name = pilot.name + "-before-publication"
            pending_intent = add_unit.unit_intent_path(production, name)
            before_staff = self.staff.staff_file.read_bytes()
            before_launches = self.herdr_calls()
            with main_push_lock.merge_lock(registry_checkout, "pilot-before-publication-test"):
                deferred = pilot_cli(self, name, *options)
            self.assertNotEqual(deferred.returncode, 0, deferred.stdout)
            self.assertIn("publication is pending", deferred.stderr)
            self.assertIn("merge", deferred.stderr)
            initial_intent = pending_intent.read_bytes()
            fields = cast(dict[str, object], json.loads(initial_intent))
            self.assertEqual(fields["pilot_publication"], "pending")
            self.assertNotIn("profile_commit", fields)
            self.assertIn(["roles", "unit.model", "claude:opus:high"], cast(list[object], fields["pilot_preconditions"]))
            self.assertEqual(self.git("--git-dir", str(pilot.remote), "rev-parse", "main"), commit)

            _ = write_registry(pilot.registry, {'roles': {'unit': 'claude:sonnet:high'}}, update=True)
            _ = self.git("commit", "-qam", "Change the shared unit default", cwd=registry_checkout)
            _ = self.git("push", "origin", "main", cwd=registry_checkout)
            changed_default = pilot.registry.read_bytes()
            tip = self.git("--git-dir", str(pilot.remote), "rev-parse", "main")
            refused = pilot_cli(self, name, *options)
            self.assertNotEqual(refused.returncode, 0, refused.stdout)
            self.assertIn("changed after preview", refused.stderr)
            self.assertEqual(pending_intent.read_bytes(), initial_intent)
            self.assertEqual(pilot.registry.read_bytes(), changed_default)
            self.assertEqual(self.git("--git-dir", str(pilot.remote), "rev-parse", "main"), tip)
            self.assertEqual(self.staff.staff_file.read_bytes(), before_staff)
            self.assertFalse(self.unit_tree(name).exists())
            self.assertEqual(self.herdr_calls(), before_launches)

    def assert_pilot_acknowledgment(self, pilot_name: str) -> None:
        with ExitStack() as scope:
            fixture = set_up_fixture(scope.callback, AssignLauncherFixture())
            from scripts.production.staff_test_support import use_test_tree

            _ = write_config_fixture(Path(os.environ["CONF_DIR"]) / "machines.conf")
            unit = use_test_tree(fixture.native.fixture.parent)
            prior_parent = staff.local_snapshot().parent_of(unit)
            assert prior_parent is not None
            parent = staff.rename(prior_parent.id, pilot_name.removeprefix("i1716-") + "-parent")
            unit = staff.rename(unit.id, pilot_name)
            worker_name = pilot_name + "-worker"
            worker = fixture.native.opened(worker_name, "review").row
            worktree, run = fixture.project, fixture.session_dir
            assignment_id = uuid4().hex
            receipt = worktree / "pilot-assignment.json"
            worker_result = receipt.with_suffix(".worker-result.json")
            parent_ack = receipt.with_suffix(".parent-ack.json")
            result_file = worktree / "pilot-result.json"
            result = "The pilot finished the fixture task."
            fixture.native.agent.final = json.dumps({"parent_assignment_id": assignment_id, "result": result})
            fixture.write_phase_prompt("7", "Assignment core", f"Return the result for parent assignment {assignment_id}.")

            def assignment_cli(action: str, caller: staff.StaffRow, *flags: str) -> CompletedProcess[str]:
                command = ["--pilot-assignment", action, "--receipt", str(receipt), "--parent", parent.name,
                           "--unit", unit.name, "--worker", worker.name, "--parent-assignment-id", assignment_id, *flags]
                environment = {**os.environ, "CODEX_THREAD_ID": caller.current_session, "CLAUDE_CODE_SESSION_ID": ""}
                return invoke_cli(add_unit, lambda: add_unit.main(command), command, environment, worktree,
                                  production_state=True)

            reserved = assignment_cli("reserve", unit)
            self.assertEqual(reserved.returncode, 0, reserved.stderr)
            launched = fixture.launch("review", "--to", worker.name)
            self.assertEqual(launched.returncode, 0, launched.stdout + launched.stderr)
            self.assertEqual(fixture.native.finish(worker.name), turn_end.TurnOutcome.DONE)
            [started] = [event for event in fixture.events() if event["event_type"] == "pass_started"]
            dispatch_id = str(started["pass_instance_id"])
            [finished] = [event for event in fixture.events() if event["event_type"] == "pass_finished"]
            self.assertEqual((finished["pass_instance_id"], finished["status"]), (dispatch_id, "completed"))
            passed = worker_panes.worker_pass(worker, run)
            self.assertIn(assignment_id, Path(str(passed["prompt_file"])).read_text())
            completion = pass_record.hook_completion(passed)
            assert isinstance(completion, pass_record.HookCompletion)
            reply = Path(completion.reply_file)
            self.assertIn("DONE " + pass_record.dispatch_delivery(passed).completion_id, reply.read_text())
            recorded = assignment_cli("worker-result", unit, "--run", str(run), "--result-file", str(reply))
            self.assertEqual(recorded.returncode, 0, recorded.stderr)
            envelope = cast(dict[str, object], json.loads(recorded.stdout))
            self.assertEqual((envelope["parent_assignment_id"], envelope["worker_dispatch_id"], envelope["result"]),
                             (assignment_id, dispatch_id, result))
            accepted_by_worker = worker_result.read_bytes()
            saved_assignment = receipt.read_bytes()
            self.assertFalse(parent_ack.exists())

            for changed_id, reason in (("parent_assignment_id", "does not match the saved pilot assignment"),
                                       ("worker_dispatch_id", "does not match the accepted worker dispatch")):
                with self.subTest(changed_id=changed_id):
                    _ = result_file.write_text(json.dumps({**envelope, changed_id: uuid4().hex}))
                    refused = assignment_cli("acknowledge", parent, "--result-file", str(result_file))
                    self.assertNotEqual(refused.returncode, 0, refused.stdout)
                    self.assertIn(reason, refused.stderr)
                    self.assertFalse(parent_ack.exists())
                    self.assertEqual(worker_result.read_bytes(), accepted_by_worker)
                    self.assertEqual(receipt.read_bytes(), saved_assignment)

            _ = result_file.write_text(recorded.stdout)
            accepted = assignment_cli("acknowledge", parent, "--result-file", str(result_file))
            self.assertEqual(accepted.returncode, 0, accepted.stderr)
            ack_before = parent_ack.read_bytes(), parent_ack.stat().st_mtime_ns
            self.assertEqual(json.loads(ack_before[0]), envelope)
            before_history = fixture.events()
            retry = assignment_cli("acknowledge", parent, "--result-file", str(result_file))
            self.assertEqual(retry.returncode, 0, retry.stderr)
            self.assertEqual(retry.stdout, accepted.stdout)
            self.assertEqual((parent_ack.read_bytes(), parent_ack.stat().st_mtime_ns), ack_before)
            self.assertEqual(worker_result.read_bytes(), accepted_by_worker)
            self.assertEqual(receipt.read_bytes(), saved_assignment)
            self.assertEqual(fixture.events(), before_history)
            self.assertEqual(fixture.turn_starts, 1)

    def test_live_resumed_session_finishes_its_pending_opening_without_second_start(self) -> None:
        prior = self.root / "prior-session"
        prior.mkdir()
        arguments = ("alpha", "docs/plans/given.md", "--resume", "62ccbd64-f22e-5647-b20e-7899aa39d766", "--cwd", str(prior),
                     "--autocompact", "200k")
        with (patch.object(sessions, "session_liveness", return_value=sessions.SessionNotLive()),
              patch.object(add_unit, "launched_unit", return_value=add_unit.NoLabeledSession()),
              patch.object(herdr.Herdr, "submit_opening_prompt", side_effect=RuntimeError("stopped before prompt"))):
            stopped = self.cli(*arguments)
        self.assertEqual(stopped.returncode, 1, stopped.stderr)
        marked = unit_lookup.LabeledSession("alpha", unit_lookup.LiveClaude("alpha", "62ccbd64-f22e-5647-b20e-7899aa39d766", "/fixture", 1234),
                                       herdr.HerdrPlace("agents", "w1:p1"), identity=unit_lookup.LiveSession(unit_membership("build-followups", "alpha").current_session))
        before = sum(fixture_claude_pane_launch(row) for row in self.herdr_calls())
        with (patch.object(sessions, "session_liveness", return_value=sessions.LiveSessionProcess(1234)),
              patch.object(add_unit, "launched_unit", return_value=add_unit.LabeledSessionFound(marked)),
              patch.object(add_unit, "wait_for_remote_control", return_value=marked)):
            finished = self.successful(*arguments)
        self.assertIn("alpha started:", finished.stdout)
        self.assertIn("Run /unit:direct", self.opening_prompt())
        self.assertEqual(sum(fixture_claude_pane_launch(row) for row in self.herdr_calls()), before)
        self.assertFalse((self.checkout / ".git/add-unit-openings/alpha.json").exists())

    def test_closed_pending_session_does_not_block_a_different_marked_session(self) -> None:
        with (patch.object(add_unit, "launched_unit", return_value=add_unit.NoLabeledSession()),
              patch.object(herdr.Herdr, "submit_opening_prompt", side_effect=RuntimeError("stopped before prompt"))):
            stopped = self.cli("alpha", "docs/plans/given.md")
        self.assertEqual(stopped.returncode, 1, stopped.stderr)
        marked = unit_lookup.LabeledSession("alpha", unit_lookup.LiveClaude("alpha", "replacement", "/fixture", 1234),
                                       herdr.HerdrPlace("agents", "w1:p1"), identity=unit_lookup.LiveSession(unit_membership("build-followups", "alpha").current_session))
        before = len(self.herdr_calls())
        with (patch.object(add_unit, "launched_unit", return_value=add_unit.LabeledSessionFound(marked)),
              patch.object(add_unit, "wait_for_remote_control", return_value=marked),
              patch.object(sessions, "session_liveness", return_value=sessions.SessionNotLive())):
            finished = self.successful("alpha", "docs/plans/given.md")
        self.assertIn("alpha started:", finished.stdout)
        self.assertFalse((self.checkout / ".git/add-unit-openings/alpha.json").exists())
        self.assertFalse(any(fixture_claude_pane_launch(row) or row[2:4] == ["agent", "prompt"]
                             for row in self.herdr_calls()[before:]))

    def test_other_live_pending_session_is_refused_and_keeps_its_record(self) -> None:
        with (patch.object(add_unit, "launched_unit", return_value=add_unit.NoLabeledSession()),
              patch.object(herdr.Herdr, "submit_opening_prompt", side_effect=RuntimeError("stopped before prompt"))):
            stopped = self.cli("alpha", "docs/plans/given.md")
        self.assertEqual(stopped.returncode, 1, stopped.stderr)
        marked = unit_lookup.LabeledSession("alpha", unit_lookup.LiveClaude("alpha", "replacement", "/fixture", 1234),
                                       herdr.HerdrPlace("agents", "w1:p1"), identity=unit_lookup.LiveSession(unit_membership("build-followups", "alpha").current_session))
        with (patch.object(add_unit, "launched_unit", return_value=add_unit.LabeledSessionFound(marked)),
              patch.object(sessions, "session_liveness", return_value=sessions.LiveSessionProcess(5678))):
            refused = self.cli("alpha", "docs/plans/given.md")
        self.assertEqual(refused.returncode, 2, refused.stderr)
        self.assertIn("pending opening does not name the session that carries the unit's session label", refused.stderr)
        self.assertTrue((self.checkout / ".git/add-unit-openings/alpha.json").exists())

    def test_unsubmitted_opening_on_rerun_is_a_refusal_then_can_finish(self) -> None:
        with (patch.object(add_unit, "launched_unit", return_value=add_unit.NoLabeledSession()),
              patch.object(herdr.Herdr, "submit_opening_prompt", side_effect=RuntimeError("stopped before prompt"))):
            stopped = self.cli("alpha", "docs/plans/given.md")
        self.assertEqual(stopped.returncode, 1, stopped.stderr)
        session_id = self.env["FAKE_CLAUDE_SESSION_ID"]
        arguments = self.agent_arguments()
        self.assertEqual(arguments[0], "--session-id")
        self.assertEqual(UUID(arguments[1]).version, 4)
        self.assertEqual(arguments.count("--session-id"), 1)
        marked = unit_lookup.LabeledSession("alpha", unit_lookup.LiveClaude("alpha", session_id, "/fixture", 1234),
                                       herdr.HerdrPlace("agents", "w1:p1"), identity=unit_lookup.LiveSession(unit_membership("build-followups", "alpha").current_session))
        with (patch.object(add_unit, "launched_unit", return_value=add_unit.LabeledSessionFound(marked)),
              patch.object(add_unit, "wait_for_remote_control", return_value=marked)):
            with patch.object(herdr.Herdr, "submit_opening_prompt", return_value=herdr.PromptNotSubmitted("pane busy")):
                refused = self.cli("alpha", "docs/plans/given.md")
            self.assertEqual(refused.returncode, 2, refused.stderr)
            self.assertIn("add_unit: alpha: opening prompt not submitted: pane busy", refused.stderr)
            self.assertTrue((self.checkout / ".git/add-unit-openings/alpha.json").exists())
            finished = self.successful("alpha", "docs/plans/given.md")
        self.assertIn("alpha started:", finished.stdout)
        self.assertFalse((self.checkout / ".git/add-unit-openings/alpha.json").exists())

    def test_interrupted_brief_stub_publish_reruns_with_the_whole_source(self) -> None:
        write = atomic_file.write_text_atomic

        def interrupted_stub(path: Path, text: str) -> None:
            if "## Source\n\n" in text and "Keep every source word." in text:
                with patch("scripts.lib.atomic_file.os.fsync", side_effect=OSError("full disk")):
                    write(path, text)
            else:
                write(path, text)

        with patch.object(add_unit, "write_text_atomic", side_effect=interrupted_stub):
            stopped = self.cli("alpha", "Keep every source word.")
        self.assertEqual(stopped.returncode, 1, stopped.stderr)
        # Locate by its content after the rerun, without relying on the stub naming rule.
        finished = self.successful("alpha", "Keep every source word.")
        self.assertIn("alpha started:", finished.stdout)
        stubs = [path for path in self.plan.parent.glob("*.md") if "Keep every source word." in path.read_text()]
        self.assertEqual(len(stubs), 1)
        self.assertIn("## Source\n\n", stubs[0].read_text())
        self.assertEqual(self.git("status", "--porcelain", "--", str(self.doc), str(stubs[0])), "")

    def test_started_session_without_opening_gets_its_prompt_on_rerun_without_second_start(self) -> None:
        with (patch.object(add_unit, "launched_unit", return_value=add_unit.NoLabeledSession()),
              patch.object(herdr.Herdr, "submit_opening_prompt", side_effect=RuntimeError("stopped before prompt"))):
            stopped = self.cli("alpha", "docs/plans/given.md")
        self.assertEqual(stopped.returncode, 1, stopped.stderr)
        session_id = self.env["FAKE_CLAUDE_SESSION_ID"]
        arguments = self.agent_arguments()
        self.assertEqual(arguments[0], "--session-id")
        self.assertEqual(UUID(arguments[1]).version, 4)
        self.assertEqual(arguments.count("--session-id"), 1)
        marked = unit_lookup.LabeledSession("alpha", unit_lookup.LiveClaude("alpha", session_id, "/fixture", 1234),
                                       herdr.HerdrPlace("agents", "w1:p1"), identity=unit_lookup.LiveSession(unit_membership("build-followups", "alpha").current_session))
        before = sum(fixture_claude_pane_launch(row) for row in self.herdr_calls())
        submitted: list[herdr.OpeningPrompt] = []

        def submit_prompt(_client: herdr.Herdr, _pane: str, opening: herdr.OpeningPrompt,
                          _at: datetime, _timeout: int) -> herdr.PromptSubmitted:
            submitted.append(opening)
            return herdr.PromptSubmitted(datetime.now(timezone.utc))

        with (patch.object(add_unit, "launched_unit", return_value=add_unit.LabeledSessionFound(marked)),
              patch.object(add_unit, "wait_for_remote_control", return_value=marked),
              patch.object(herdr.Herdr, "submit_opening_prompt",
                           submit_prompt)):
            finished = self.successful("alpha", "docs/plans/given.md")
        self.assertIn("alpha started:", finished.stdout)
        self.assertEqual(len(submitted), 1)
        self.assertEqual(submitted[0].text, "/unit:direct docs/plans/given.md")
        self.assertEqual(sum(fixture_claude_pane_launch(row) for row in self.herdr_calls()), before)
        pending = self.checkout / ".git/add-unit-openings/alpha.json"
        self.assertFalse(pending.exists())
