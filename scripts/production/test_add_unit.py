"""Exercise add_unit through its command line with isolated git and launcher state."""

from __future__ import annotations

from scripts.production.staff_test_support import (
    ClaudeBackendFixture, StaffTestCase, create_staff_launch_claude_account, fixture_member, fixture_runtime_id, unit_membership,
)

from scripts.lib import build_folders, names
from scripts.lib.atomic_file import write_text_atomic
from scripts.lib.test_names import fixture_names
from scripts.lib.test_models_registry import claude_catalog_environment, write_registry
from scripts.lib.transcript_test_support import compressed_copy
from scripts.lint.memory_test_support import write_config_fixture, write_main_checkout_fixture

import io
import json
import os
import shlex
import socket
import shutil
import subprocess
import time
import unittest
from contextlib import nullcontext, redirect_stderr, redirect_stdout
from dataclasses import replace
from datetime import datetime, timedelta, tzinfo
from pathlib import Path
from typing import Callable, cast, final, override
from uuid import UUID
from unittest.mock import call, patch
from zoneinfo import ZoneInfo

from scripts.accounts import accounts
from scripts.agents import code_mode, member_launch, pane_record, remote, restart
from scripts.agents.test_support import registry_confirmation
from scripts.production import add_unit
from scripts.production.cli_fixture import invoke_cli
from scripts.production.test_add_unit_accounts import PILOT_PROFILE, pilot_cli, prepare_pilot_launch
from scripts.production import unit_lookup
from scripts.direct import phase_reservation, recorder_state
from scripts.message import sessions
from scripts.herdr.herdr import HerdrPlace
from scripts.herdr import herdr
from scripts.herdr.fake_herdr import CommandResponse
from scripts.worktree import worktree_records, worktrees


from scripts.production.add_unit_test_support import AddUnitTestCase, configure_test_zone, SHARED, RemoteControlDeadlineClock, fixture_claude_pane_launch


LAUNCHED_AT = datetime(2026, 10, 6, 12, tzinfo=ZoneInfo("America/Los_Angeles"))


def setUpModule() -> None:
    configure_test_zone()

    def start_command(client: herdr.Herdr, argv: list[str], kind: str, pane: str,
                      timeout: float) -> subprocess.CompletedProcess[str]:
        del client, kind, pane
        return herdr.run_program(argv, timeout)

    # Use the existing fake transport. Herdr tests cover the waiting CLI process.
    _ = unittest.enterModuleContext(patch.object(herdr.Herdr, "start_command", start_command))


from scripts.production import staff, unit_config
from scripts.production.production_doc import Production, read_production
from scripts.herdr.missing_binary import MISSING_HERDR_BIN

class NativeClaudeUnitTests(StaffTestCase):
    @override
    def setUp(self) -> None:
        super().setUp()
        _ = self.fixture_git(self.root, "init", "-qb", "main")
        _ = write_registry(Path(os.environ["CONF_DIR"]) / "models.conf")
        create_staff_launch_claude_account("claude2", "native-unit-fixture@example.invalid")
        _ = cast(object, self.enterContext(patch.dict(os.environ, {"MODELS_CONFIG_PUBLISH": "0"})))

    def pending_opening_fixture(self) -> tuple[add_unit.UnitLaunch, add_unit.LabeledSessionFound, Path, str, str]:
        native = fixture_runtime_id("pending-opening-rerun")
        document = self.production("demo")
        _ = document.write_text(document.read_text() + "\n- **Merge branch:** `main`\n")
        production = read_production("demo")
        request = add_unit.UnitLaunch(production=production, branch="demo-alpha", worktree=self.root,
            plan=add_unit.PlanGiven(Path("plan.md")), port=add_unit.OmittedCell(),
            session=add_unit.NewSession(), timeout=5, identity=add_unit.UnitIdentity("alpha", "alpha"))
        place = HerdrPlace("agents", "w1:p1")
        marked = add_unit.LabeledSessionFound(unit_lookup.LabeledSession("alpha",
            unit_lookup.LiveClaude("alpha", native, str(self.root), 101), place,
            identity=unit_lookup.LiveSession(native)))
        pending = add_unit.opening_record(production, "alpha")
        pending.parent.mkdir(parents=True, exist_ok=True)
        text = "/unit:direct plan.md"
        write_text_atomic(pending, json.dumps({"session_id": native, "prompt": text,
            "config_dir": str(self.root), "launched_at": LAUNCHED_AT.isoformat()}))
        return request, marked, pending, native, text

    def test_resume_uses_the_saved_launch_mode_before_the_role_setting(self) -> None:
        request, _, _, source, prompt = self.pending_opening_fixture()
        _ = fixture_member("unit", name="alpha", parent=request.production.owner.id, runtime_id=source,
                           worktree=staff.PresentWorktree(remote.local_machine(), self.root))
        request = replace(request, session=add_unit.ResumedSession(source, self.root))
        home = self.root / "unit-account"
        transcript = home / "projects" / "fixture" / f"{source}.jsonl"
        transcript.parent.mkdir(parents=True)
        write_text_atomic(transcript, "{\n")
        write_text_atomic(home / ".claude.json", "{}\n")
        for saved, setting in ((True, ""), (True, "false"), (False, "true")):
            with self.subTest(saved=saved, setting=setting):
                _ = write_registry(Path(os.environ["CONF_DIR"]) / "models.conf",
                                   {"roles": {"unit.demo/alpha.code_mode": setting}} if setting else {})
                environment = {"CLAUDE_CONFIG_DIR": str(home)}
                if saved:
                    environment[code_mode.CODE_MODE_ENV] = "1"
                entry = pane_record.launch("w1:p1", source, str(self.root), environment, ["claude", "--resume", source])
                with (patch.object(pane_record, "RECORD_DIR", self.root / "panes"),
                      patch.dict(os.environ, {"SHUTDOWN_STATE_DIR": str(self.root / "shutdown")}),
                      patch.object(code_mode, "transcript_mode", side_effect=AssertionError("parsed a saved launch")),
                      patch.object(herdr, "start_server"),
                      patch.object(herdr, "launch_agent", return_value=herdr.AgentLaunched(
                          "w1:p1", herdr.PromptSubmitted(LAUNCHED_AT))) as launch):
                    pane_record.write("agents", entry)
                    outcome = add_unit.launch_session(request, add_unit.director_agent(request), prompt,
                                                      accounts.NamedAccount("claude2", home))
                self.assertIsInstance(outcome, herdr.PromptSubmitted)
                arguments = cast(list[str], launch.call_args.kwargs["agent_arguments"])
                environment = cast(dict[str, str], launch.call_args.args[4])
                unset = cast(frozenset[str], launch.call_args.kwargs.get("unset_environment", frozenset()))
                self.assertEqual(arguments[arguments.index("--resume") + 1], source)
                self.assertEqual(environment.get(code_mode.CODE_MODE_ENV), "1" if saved else None)
                self.assertEqual("--remote-control" in arguments, not saved)
                self.assertEqual(code_mode.CODE_MODE_ENV in unset, not saved)

    def test_resume_starts_a_code_mode_takeover_on_the_same_unit_row(self) -> None:
        request, _, pending, source, prompt = self.pending_opening_fixture()
        row = fixture_member("unit", name="alpha", parent=request.production.owner.id, runtime_id=source,
                             worktree=staff.PresentWorktree(remote.local_machine(), self.root))
        request = add_unit.UnitLaunch(production=request.production, branch=request.branch, worktree=self.root,
            plan=request.plan, port=request.port, session=add_unit.ResumedSession(source, self.root),
            timeout=5, identity=request.identity)
        home = self.root / "unit-account"
        transcript = home / "projects" / "fixture" / f"{source}.jsonl"
        transcript.parent.mkdir(parents=True)
        write_text_atomic(transcript, '{"type":"repl-mode","replMode":false}\n')
        write_text_atomic(home / ".claude.json", "{}\n")
        _ = write_registry(Path(os.environ["CONF_DIR"]) / "models.conf",
                           {"roles": {"unit.demo/alpha.code_mode": "true"}}, update=True)
        fresh = fixture_runtime_id("unit-takeover")
        backend = ClaudeBackendFixture(fresh, home)
        with (patch.dict(os.environ, {"SHUTDOWN_STATE_DIR": str(self.root / "shutdown")}),
              patch.object(herdr, "start_server"), patch.object(herdr, "launch_agent", side_effect=backend.launch)):
            outcome = add_unit.launch_session(request, add_unit.director_agent(request), prompt,
                                             accounts.NamedAccount("claude2", home))
        self.assertIsInstance(outcome, herdr.PromptSubmitted)
        self.assertEqual(backend.environment[code_mode.CODE_MODE_ENV], "1")
        self.assertNotIn("--resume", backend.arguments)
        self.assertNotIn("--remote-control", backend.arguments)
        admitted = backend.before_opening.by_id(row.id)
        assert admitted is not None
        self.assertEqual(admitted.current_session, fresh)
        self.assertNotIn("code_mode", admitted.to_json())
        self.assertFalse(pending.exists())

    def test_pending_unit_with_empty_composer_reports_manual_recovery(self) -> None:
        request, marked, pending, _native, _text = self.pending_opening_fixture()
        saved = pending.read_bytes()
        with (patch.dict(os.environ, {"HERDR_BIN": MISSING_HERDR_BIN}),
              patch.object(add_unit, "ensure_staff_unit"),
              patch.object(herdr.Herdr, "panes", return_value=[]),
              patch.object(herdr.Herdr, "run", return_value="────────\n❯ \n────────"),
              patch.object(herdr.Herdr, "_wait_for_submit", return_value=None),
              patch.object(herdr.Herdr, "_prompt") as typed,
              patch.object(herdr.Herdr, "_send_keys") as keys):
            outcome = add_unit.finish_opening(request, marked)
        assert isinstance(outcome, herdr.PromptNotSubmitted)
        self.assertIn("sent once, not confirmed", outcome.reason)
        self.assertIn("Check the retained pane and send the prompt by hand if absent.", outcome.reason)
        self.assertEqual(outcome.state, "unknown")
        self.assertEqual(pending.read_bytes(), saved)
        typed.assert_not_called()
        keys.assert_not_called()
        with patch.object(herdr, "close_agent") as close:
            self.assertEqual(add_unit.close_unsent_session(request, outcome), "")
        close.assert_not_called()

    def test_pending_opening_rerun_sends_enter_without_typing_again(self) -> None:
        request, marked, pending, native, text = self.pending_opening_fixture()
        place = marked.unit.place
        screen = f"────────\n❯ {text}\n────────"
        with patch.dict(os.environ, {"HERDR_BIN": MISSING_HERDR_BIN}):
            client = herdr.Herdr("agents")

        def enter(_pane: str, *_keys: str) -> None:
            path = self.root / "projects/fixture" / f"{native}.jsonl"
            path.parent.mkdir(parents=True)
            _ = path.write_text(json.dumps({"type": "user", "timestamp": datetime.now(LAUNCHED_AT.tzinfo).isoformat(),
                "message": {"role": "user", "content": text}}) + "\n")

        def check_transcript(receipt: Callable[[], object], _deadline: float) -> herdr.PromptSubmitted | None:
            result = receipt()
            return result if isinstance(result, herdr.PromptSubmitted) else None

        def visible(*_args: str) -> str:
            return screen

        with (patch.object(add_unit, "ensure_staff_unit"),
              patch.object(herdr, "Herdr", return_value=client),
              patch.object(herdr, "check_target", return_value=True),
              patch.object(herdr, "prompt_recipient_process", return_value=herdr.PromptRecipientProcess(101, "fixture")),
              patch.object(client, "pane_row", return_value={"pane_id": place.pane, "terminal_id": "fixture"}),
              patch.object(client, "readiness", return_value={"agent_status": herdr.AgentStatus.IDLE, "interactive_ready": True}),
              patch.object(client, "run", side_effect=visible),
              patch.object(client, "_wait_for_submit", side_effect=check_transcript),
              patch.object(client, "_prompt") as transport,
              patch.object(client, "_send_keys", side_effect=enter) as keys):
            self.assertIsInstance(add_unit.finish_opening(request, marked), herdr.PromptSubmitted)
            transport.assert_not_called()
            keys.assert_called_once_with(place.pane, "Enter")
        self.assertFalse(pending.exists())

    def test_add_unit_keeps_the_session_when_a_started_transport_records_its_turn_late(self) -> None:
        request, marked, pending, native, text = self.pending_opening_fixture()
        place = marked.unit.place
        transcript = herdr.SessionTranscript(self.root, native)
        with patch.dict(os.environ, {"HERDR_BIN": MISSING_HERDR_BIN}):
            client = herdr.Herdr(place.session)
        screen = "────────\n❯ \n────────"
        now = time.monotonic()

        def advance(seconds: float) -> None:
            nonlocal now
            now += seconds

        with (patch.object(time, "monotonic", side_effect=lambda: now),
              patch.object(time, "sleep", side_effect=advance),
              patch.object(client, "wait_for_prompt_input", return_value=herdr.PromptInputReady(screen, True)),
              patch.object(client, "pane_row", return_value={"pane_id": place.pane, "terminal_id": "fixture"}),
              patch.object(client, "run", return_value=screen),
              patch.object(herdr, "prompt_recipient_process", return_value=herdr.PromptRecipientProcess(101, "fixture")),
              patch.object(herdr, "check_target", return_value=True),
              patch.object(client, "_prompt") as transport,
              patch.object(client, "_send_keys") as keys,
              patch.object(herdr, "close_agent") as close):
            outcome = client.submit_opening_prompt(place.pane, herdr.OpeningPrompt(text, transcript), LAUNCHED_AT, 1000)
            self.assertEqual(outcome.state, "unknown")
            self.assertEqual(add_unit.close_unsent_session(request, outcome), "")
            self.assertTrue(pending.exists())

            path = self.root / "projects/fixture" / f"{native}.jsonl"
            at = LAUNCHED_AT + timedelta(seconds=1)
            write_text_atomic(path, json.dumps({"type": "user", "timestamp": at.isoformat(),
                "message": {"role": "user", "content": text}}) + "\n")
            with patch.object(add_unit, "ensure_staff_unit"):
                recovered = add_unit.finish_opening(request, marked)
            assert not isinstance(recovered, add_unit.NoPendingOpening)
            self.assertEqual(recovered.state, "confirmed")
            self.assertEqual(add_unit.close_unsent_session(request, recovered), "")
            self.assertFalse(pending.exists())
        transport.assert_called_once_with(place.pane, text)
        keys.assert_not_called()
        close.assert_not_called()

    def test_saved_transcript_model_uses_the_newest_file(self) -> None:
        native = fixture_runtime_id("saved-model")
        projects = Path.home() / ".claude/projects"
        old = projects / "old" / f"{native}.jsonl"
        newest = projects / "newest" / f"{native}.jsonl"
        for path, model, modified in ((old, "older-model", 10), (newest, "saved-model", 20)):
            path.parent.mkdir(parents=True)
            _ = path.write_text(json.dumps({"type": "assistant", "message": {"model": model}}) + "\n")
            os.utime(path, (modified, modified))
        for compressed in (False, True):
            with self.subTest(compressed=compressed):
                if compressed:
                    for path in (old, newest):
                        _ = compressed_copy(path)
                self.assertEqual(add_unit.transcript_model(native), "saved-model")

    def test_resume_uses_the_renamed_native_owner_for_arguments_and_tab(self) -> None:
        document = self.production("demo")
        _ = document.write_text(document.read_text() + "\n- **Merge branch:** `main`\n")
        runner = fixture_member("showrunner", name="demo", doc=staff.LiveDoc("natedev", document))
        owner = fixture_member("unit", name="saved-name", parent=runner.id)
        current = staff.native_id(fixture_runtime_id("renamed-unit-current"))
        _ = staff.update_current_session(owner.current_session, current)
        _ = staff.rename(owner.id, "row-name")
        decoy = fixture_member("unit", name="decoy", parent=runner.id, runtime_id=fixture_runtime_id("decoy"))
        # An older record can still have a row that uses this former name.
        record = cast(dict[str, object], json.loads(self.staff_file.read_text()))
        fields = next(row for row in cast(list[dict[str, object]], record["rows"]) if row["id"] == decoy.id)
        fields["name"] = "saved-name"
        self.write_json(self.staff_file, record)
        request = add_unit.UnitLaunch(
            production=read_production(runner.name), branch="kept", worktree=self.root,
            plan=add_unit.PlanGiven(Path("plan.md")), port=add_unit.OmittedCell(),
            session=add_unit.ResumedSession(current, self.root), timeout=5,
            identity=add_unit.UnitIdentity("saved-name", "saved-name"))
        from scripts.accounts.accounts import NamedAccount

        caller = claude_catalog_environment(self.root / "caller-account", {"fable": "claude-fable-caller-fixture"})
        selected = Path.home() / ".claude2"
        _ = claude_catalog_environment(selected, {"fable": "claude-fable-selected-fixture"})
        _ = write_registry(Path(os.environ["CONF_DIR"]) / "models.conf",
                           {"production.claude": {"director": "fable:high"}}, update=True)
        for director_model, saved_model in (
            ("fixture", ""),
            ("fable", ""),
            ("fixture", "fable"),
            ("fixture", "claude-fable-saved-fixture"),
        ):
            with (self.subTest(director=director_model, saved=saved_model),
                  patch.dict(os.environ, {**caller, "HERDR_BIN": MISSING_HERDR_BIN}),
                  patch.object(herdr, "start_server"), patch.object(herdr, "open_tab", return_value="w1:p1"),
                  patch.object(herdr.Herdr, "run_in_pane"),
                  patch.object(herdr, "read_conversation", return_value=herdr.StoppedConversation()),
                  patch.object(herdr, "start_agent", return_value=herdr.PromptSubmitted(LAUNCHED_AT)) as start,
                  patch.object(herdr, "launch_agent", wraps=herdr.launch_agent) as launch):
                _ = add_unit.launch_session(request, add_unit.DirectorAgent(director_model, add_unit.DefaultEffort()),
                    "resume", NamedAccount("claude2", selected), model=saved_model)
            arguments = cast(list[str], launch.call_args.kwargs["agent_arguments"])
            started = cast(list[str], start.call_args.args[3])
            self.assertEqual(started[started.index("--model") + 1], "claude-fable-selected-fixture")
            self.assertEqual(arguments[arguments.index("-n") + 1], "row-name")
            self.assertEqual(arguments[arguments.index("--remote-control") + 1], "row-name")
            self.assertEqual(launch.call_args.args[2], "row-name")
            environment = cast(dict[str, str], launch.call_args.args[4])
            self.assertEqual(environment["CLAUDE_CONFIG_DIR"], str(selected))
            self.assertNotIn("STAFF_ID", environment)
            self.assertFalse(any(key.startswith("SHOWRUNNER_") for key in environment))

    def test_fresh_unit_uses_the_observed_claude_id_before_its_opening_prompt(self) -> None:
        document = self.production("demo")
        _ = document.write_text(document.read_text() + "\n- **Merge branch:** `main`\n")
        runner = fixture_member("showrunner", name="demo", doc=staff.LiveDoc("natedev", document))
        production = read_production(runner.name)
        folder = self.root / "fresh"
        folder.mkdir()
        identity = fixture_runtime_id("fresh-Claude")
        backend = ClaudeBackendFixture(identity, self.root / "claude-account")
        request = add_unit.UnitLaunch(
            production=production, branch="fresh", worktree=folder,
            plan=add_unit.PlanGiven(Path("plan.md")), port=add_unit.OmittedCell(),
            session=add_unit.NewSession(), timeout=5,
            identity=add_unit.UnitIdentity("fresh", "fresh"))
        from scripts.accounts.accounts import NamedAccount

        with (patch.object(herdr, "start_server"), patch.object(herdr, "launch_agent", side_effect=backend.launch)):
            outcome = add_unit.launch_session(request, add_unit.DirectorAgent("fixture", add_unit.DefaultEffort()),
                "/unit:direct plan.md", NamedAccount("claude2", backend.configuration))
        self.assertIsInstance(outcome, herdr.PromptSubmitted)
        row = backend.before_opening.by_id(staff.StaffId(identity))
        assert row is not None
        self.assertEqual((row.id, row.name, row.parent), (identity, "fresh", staff.ReportsTo(runner.id)))
        self.assertNotIn("--session-id", backend.arguments)
        self.assertNotIn("--resume", backend.arguments)
        self.assertNotIn("STAFF_ID", backend.environment)
        self.assertFalse(any(key.startswith("SHOWRUNNER_") for key in backend.environment))


@final
class AddUnitLaunchTests(AddUnitTestCase):
    def test_pilot_profile_refuses_conflicts_and_leaves_ordinary_launch_available(self) -> None:
        pilot = prepare_pilot_launch(self)
        occupied = pilot.name + "-occupied"
        member = fixture_member("unit", name=occupied, parent=pilot.parent.id)
        override = pilot.name + "-override"
        _ = write_registry(pilot.registry, {"roles": {f"unit.{override}.model": "claude:opus:high"}}, update=True)
        _ = self.git("commit", "-qam", "Set a private unit override", cwd=pilot.registry.parent.parent)
        _ = self.git("push", "origin", "main", cwd=pilot.registry.parent.parent)
        before = self.repository_state(), self.staff.staff_file.read_bytes(), pilot.registry.read_bytes()
        with patch.dict(os.environ, self.env):
            production = read_production(pilot.parent.name)
        for name, profile, flags, problem in (
            ("fixture-control", PILOT_PROFILE, (), "requires a test unit"),
            (pilot.name, "codex:astra", (), "<family>:<model>:<effort>"),
            (pilot.name, PILOT_PROFILE, ("--model", "opus"), "--model requires --resume"),
            (occupied, PILOT_PROFILE, (), "requires a new unit"),
            (override, PILOT_PROFILE, (), "override"),
        ):
            with self.subTest(name=name, profile=profile, flags=flags):
                refused = pilot_cli(self, name, "--standby", *flags, profile=profile)
                self.assertNotEqual(refused.returncode, 0, refused.stdout)
                self.assertIn(problem.casefold(), refused.stderr.casefold())
                self.assertEqual((self.repository_state(), self.staff.staff_file.read_bytes(), pilot.registry.read_bytes()), before)
                self.assertFalse(add_unit.unit_intent_path(production, name).exists())
                self.assertFalse(self.unit_tree(name).exists())
        self.assertEqual(staff.by_id(member.id), member)
        self.assertEqual(self.herdr_calls(), [])
        for name in ("fixture-control", "pilot-assignment"):
            with self.subTest(name=name):
                self.prepare_herdr_launch(name, "--standby")
                arguments = [name, "--production", self.production_name, "--standby"]
                launched = invoke_cli(add_unit, lambda: add_unit.main(arguments), arguments, self.env, self.checkout,
                                      production_state=True)
                self.assertEqual(launched.returncode, 0, (launched.stdout, launched.stderr))
                self.assert_staff_folder(name, self.unit_tree(name))
                self.assertFalse(add_unit.unit_intent_path(production, name).exists())
                self.assertEqual(pilot.registry.read_bytes(), before[2])

    @override
    def setUp(self) -> None:
        super().setUp()
        self.configure_main_checkout(self.checkout)

    def configure_main_checkout(self, checkout: Path) -> None:
        write_main_checkout_fixture(Path(self.env["CONF_DIR"]), "origin", checkout)

    def test_admission_refuses_an_unapproved_repository_before_allocation(self) -> None:
        config = Path(self.env["CONF_DIR"]) / "build_folders.conf"
        _ = write_config_fixture(config, "main_checkout.origin=\n")
        before = self.repository_state(), self.staff.staff_file.read_bytes(), self.doc.read_bytes()

        result = self.cli("alpha", "--brief", "Write a plan")

        self.assertEqual(result.returncode, 2, result.stdout + result.stderr)
        self.assertIn("repo name is not approved: origin", result.stderr)
        self.assertEqual((self.repository_state(), self.staff.staff_file.read_bytes(), self.doc.read_bytes()), before)
        self.assertFalse(self.unit_tree("alpha").exists())
        self.assertFalse((self.root / "build/origin").exists())
        with patch.dict(os.environ, self.env):
            affected = build_folders.checkout_publication_names(self.unit_tree("alpha"))
            self.assertTrue(affected)
            self.assertEqual(build_folders.publication_removal_use(affected), "")

    def test_plan_unit_type_controls_admission_and_repeated_launch(self) -> None:
        with patch.dict(os.environ, self.env):
            production = read_production(self.production_name)
            self.assertIsNone(staff.serving_merge_unit(production.owner.id))
        _ = self.successful("alpha", "--unit-type", "style", "--plan", "docs/plans/given.md")
        self.assertEqual(self.opening_prompt(), "/unit:style docs/plans/given.md")
        with patch.dict(os.environ, self.env):
            row = next(row for row in staff.find(kind="unit") if row.name == "alpha")
            self.assertEqual(row.unit_type, staff.UnitDetails("style"))
        before_calls = self.herdr_calls()
        _ = self.successful("alpha", "--plan", "docs/plans/given.md")
        self.assertFalse(any(fixture_claude_pane_launch(row) or row[2:4] == ["agent", "prompt"]
                             for row in self.herdr_calls()[len(before_calls):]))
        result = self.cli("alpha", "--unit-type", "merge", "--plan", "docs/plans/given.md")
        self.assertEqual(result.returncode, 2, result.stderr)
        self.assertIn("unit_type conflicts", result.stderr)
        with patch.dict(os.environ, self.env):
            self.assertEqual(staff.by_id(row.id), row)

    def test_standby_merge_loads_its_command_before_waiting(self) -> None:
        _ = self.successful("merges", "--unit-type", "merge", "--permanent")
        prompt = self.opening_prompt()
        self.assertIn("Load /unit:merge before waiting for orders.", prompt)
        self.assertIn("on standby", prompt)
        self.assertNotIn("/unit:direct", prompt)

    def test_brief_approval_names_the_selected_command(self) -> None:
        _ = self.successful("alpha", "--unit-type", "style", "--brief", "Judge the style tickets.")
        self.assertIn("approval before you run /unit:style ", self.opening_prompt())

    def assert_observed_identity(self, row: staff.StaffRow) -> None:
        pid = int(self.env["FAKE_CLAUDE_PID"])
        registry = sessions.read_session(Path(self.env["NOTIFIER_SESSIONS_DIR"]) / f"{pid}.json")
        assert not isinstance(registry, sessions.UnreadableSessionRecord)
        self.assertEqual(registry["sessionId"], self.env["FAKE_CLAUDE_SESSION_ID"])
        with patch.dict(os.environ, self.env):
            self.assertEqual(registry.get("procStart"), sessions.process_start(pid))
        self.assertEqual((row.id, row.current_session), (registry["sessionId"], registry["sessionId"]))

    def assert_staff_folder(self, name: str, folder: Path) -> None:
        with patch.dict(os.environ, self.env):
            row = next(row for row in staff.find(kind="unit") if row.name == name)
        self.assertEqual(row.worktree, staff.PresentWorktree("natedev", folder))

    def assert_unit_config(self, folder: Path, plan: unit_config.PlanFile | unit_config.StandbyPlan,
                           port: unit_config.AppPort | None = None) -> None:
        config = unit_config.read(folder)
        assert isinstance(config, unit_config.UnitConfig)
        self.assertEqual(config.plan, plan)
        if port is not None:
            self.assertEqual(config.port, port)

    def assert_staff_units(self, *names: str) -> None:
        with patch.dict(os.environ, self.env):
            self.assertEqual([row.name for row in staff.find(kind="unit")], list(names))

    def pin_launch_clock(self) -> None:
        def now(zone: tzinfo | None = None) -> datetime:
            return LAUNCHED_AT.astimezone(zone)

        _ = self.enterContext(patch.object(add_unit, "datetime", wraps=datetime, now=now))
        # Keep the subprocess CLI check while giving it the same clock as in-process calls.
        script = self.root / "clocked_add_unit.py"
        _ = script.write_text(
            "import sys\nfrom datetime import datetime\nfrom unittest.mock import patch\n"
            + "from scripts.production import add_unit\n"
            + f"at = datetime.fromisoformat({LAUNCHED_AT.isoformat()!r})\n"
            + "with patch.object(add_unit, 'datetime', wraps=datetime) as clock:\n"
            + "    clock.now.side_effect = lambda zone: at.astimezone(zone)\n"
            + "    raise SystemExit(add_unit.main(sys.argv[1:]))\n", encoding="utf-8")
        _ = self.enterContext(patch("scripts.production.add_unit_test_support.SCRIPT", script))

    def test_real_brief_admission_can_switch_to_its_approved_plan(self) -> None:
        _ = self.successful("alpha", "--brief", "Write a full plan.")
        worktree = self.unit_tree("alpha")
        before = unit_config.read(worktree)
        assert isinstance(before, unit_config.UnitConfig)
        assert isinstance(before.plan, unit_config.PlanFile)
        stub = self.checkout / before.plan.path
        source = stub.read_bytes()
        # End the brief's fixture session before opening the approved plan.
        (self.state / f"herdr-live-{SHARED}").unlink()
        for pid in (101, 102):
            shutil.rmtree(self.root / "proc" / str(pid))
        director = self.env["FAKE_CLAUDE_PID"]
        shutil.rmtree(self.root / "proc" / director)
        (Path(self.env["NOTIFIER_SESSIONS_DIR"]) / f"{director}.json").unlink()
        before_calls = len(self.herdr_calls())
        _ = self.successful("alpha", "--plan", "docs/plans/given.md")
        self.assertEqual(unit_config.read(worktree), unit_config.UnitConfig(
            unit_config.PlanFile(Path("docs/plans/given.md")), before.port, before.responsibilities))
        prompts = [row[-1] for row in self.herdr_calls()[before_calls:] if row[2:4] == ["agent", "prompt"]]
        self.assertEqual(prompts, ["/unit:direct docs/plans/given.md"])
        self.assert_staff_folder("alpha", self.unit_tree("alpha"))
        self.assertEqual(stub.read_bytes(), source)

    def test_name_only_uses_the_plan_in_unit_config(self) -> None:
        worktree = self.unit_tree("alpha")
        _ = self.git("worktree", "add", "-b", "alpha-worktree", str(worktree), "build-followups")
        _ = unit_config.write(worktree, unit_config.UnitConfig(
            unit_config.PlanFile(Path("docs/plans/given.md")), unit_config.NoAppPort(), ()))
        _ = self.successful("alpha")
        self.assertIn("/unit:direct docs/plans/given.md", self.opening_prompt())

    def test_hana_unit_without_a_port_gets_an_unused_port(self) -> None:
        write_text_atomic(self.checkout / "crates/hana/Cargo.toml", '[package]\nname = "hana"\n')
        _ = self.git("add", "crates/hana/Cargo.toml")
        _ = self.git("commit", "-m", "record the Hana application")
        with socket.socket() as held:
            held.bind(("127.0.0.1", 0))
            held.listen()
            occupied = cast(tuple[str, int], held.getsockname())[1]
            _ = self.successful("alpha", "--plan", "docs/plans/given.md")
            saved = unit_config.read(self.unit_tree("alpha"))
            assert isinstance(saved, unit_config.UnitConfig)
            self.assertIsInstance(saved.port, unit_config.AppPort)
            assert isinstance(saved.port, unit_config.AppPort)
            self.assertNotEqual(saved.port.number, occupied)

    def test_hana_saved_config_without_a_port_gets_a_port_from_the_range(self) -> None:
        from scripts.lib import conf

        write_text_atomic(self.checkout / "crates/hana/Cargo.toml", '[package]\nname = "hana"\n')
        _ = self.git("add", "crates/hana/Cargo.toml")
        _ = self.git("commit", "-m", "record the Hana application")
        worktree = self.unit_tree("alpha")
        _ = self.git("worktree", "add", "-b", "alpha-worktree", str(worktree), "build-followups")
        _ = unit_config.write(worktree, unit_config.UnitConfig(
            unit_config.PlanFile(Path("docs/plans/given.md")), unit_config.NoAppPort(), ()))
        _ = self.successful("alpha", "--plan", "docs/plans/given.md")
        saved = unit_config.read(worktree)
        assert isinstance(saved, unit_config.UnitConfig)
        self.assertIsInstance(saved.port, unit_config.AppPort)
        assert isinstance(saved.port, unit_config.AppPort)
        settings = conf.read("production")
        self.assertGreaterEqual(saved.port.number, settings.whole("unit_port_first"))
        self.assertLessEqual(saved.port.number, settings.whole("unit_port_last"))

    def test_name_only_without_a_plan_reports_one_refusal_line(self) -> None:
        result = self.cli("alpha")
        self.assertEqual(result.returncode, 2)
        self.assertEqual(len(result.stderr.splitlines()), 1)
        self.assertIn("plan", result.stderr)
        self.assertIn(str(self.unit_tree("alpha") / ".unit.toml"), result.stderr)
        self.assertEqual(self.servers_started(), [])

    def test_adopting_an_existing_config_without_a_port_flag_keeps_its_recorded_port(self) -> None:
        worktree = self.unit_tree("alpha")
        _ = self.git("worktree", "add", "-b", "alpha-worktree", str(worktree), "build-followups")
        expected = unit_config.UnitConfig(unit_config.PlanFile(Path("docs/plans/given.md")),
                                         unit_config.AppPort(8123), ())
        _ = unit_config.write(worktree, expected)
        _ = self.successful("alpha", "--plan", "docs/plans/given.md")
        self.assertEqual(unit_config.read(worktree), expected)
        path = worktree / ".unit.toml"
        before = path.read_bytes(), path.stat().st_mtime_ns
        _ = self.successful("alpha", "--plan", "docs/plans/given.md", "--responsibility", "nightly-review")
        self.assertEqual(unit_config.read(worktree), expected)
        self.assertEqual((path.read_bytes(), path.stat().st_mtime_ns), before)

    def unrecorded_unit_home(self) -> Path:
        worktree = self.unit_tree("alpha")
        _ = self.git("worktree", "add", "-b", "alpha-worktree", str(worktree), "build-followups")
        with patch.dict(os.environ, self.env):
            self.assertIsNone(worktree_records.checkout_record(worktree))
        return worktree

    def test_adopted_unit_home_can_acquire_a_phase_reservation(self) -> None:
        main = Path(self.env["HOME"]) / "rust/origin"
        main.parent.mkdir(parents=True, exist_ok=True)
        _ = self.checkout.rename(main)
        self.checkout.symlink_to(main, target_is_directory=True)
        self.configure_main_checkout(main)
        with patch.dict(os.environ, self.env):
            owner = read_production(self.production_name).owner
            assert isinstance(owner.doc, staff.LiveDoc)
            _ = staff.set_doc(owner.id, staff.LiveDoc(owner.doc.machine, self.doc.resolve()))
        worktree = self.unrecorded_unit_home()

        _ = self.successful("alpha", "--plan", "docs/plans/given.md")

        head = self.git("rev-parse", "HEAD", cwd=worktree)
        facts = {"reservation_id": "r1", "coordination_run_id": "c1", "phase_start_head": head}
        answer = {"status": "clear", "payload": {"data": {"acquisition": facts}}}
        calls = self.root / "berth-calls"
        berth = self.bin / "cargo-berth"
        _ = berth.write_text("#!/bin/sh\n"
                             + f'printf "%s\\n" "$PWD" "$CARGO_BERTH_SESSION_ID" "$@" > {shlex.quote(str(calls))}\n'
                             + f"printf '%s\\n' {shlex.quote(json.dumps(answer))}\n")
        berth.chmod(0o755)
        run = self.root / "phase-run"
        run.mkdir()
        phase = phase_reservation.phase_directory(run, "1")
        with patch.dict(os.environ, self.env):
            row = next(row for row in staff.find(kind="unit") if row.name == "alpha")
            _ = (run / recorder_state.STATE_FILENAME).write_text(json.dumps({
                "owner_staff_id": row.id, "open_phases": [{"id": "1", "status": "active"}]}))
            _ = phase_reservation.enroll(phase, "1", "board_ready")
            _ = (phase / phase_reservation.FILES_FILE).write_text("docs/plans/given.md\n")
            with (patch.dict(os.environ, {"CLAUDE_CODE_SESSION_ID": row.current_session, "CODEX_THREAD_ID": ""}),
                  redirect_stdout(io.StringIO()) as output, redirect_stderr(io.StringIO()) as errors):
                code = phase_reservation.main(["claim", "--session-dir", str(run), "--phase", "1",
                                               "--repo", str(worktree)])

        self.assertEqual(code, 0, errors.getvalue())
        self.assertIn("Active, reservation r1", output.getvalue())
        self.assertEqual(calls.read_text().splitlines(), [str(worktree), row.current_session + ".phase-1",
                                                       "check", "docs/plans/given.md", "--json"])
        self.assertEqual(phase_reservation.read_state(phase), {
            "kind": phase_reservation.ACTIVE, "active_phase_reservation": {**facts, "phase": "1"}})

    def test_adopting_a_unit_home_moves_a_real_target_directory_into_its_output(self) -> None:
        worktree = self.unrecorded_unit_home()
        target = worktree / "target"
        target.mkdir()
        _ = (target / "artifact").write_text("existing output\n")
        inode = target.stat().st_ino

        _ = self.successful("alpha", "--plan", "docs/plans/given.md")

        with patch.dict(os.environ, self.env):
            expected = worktrees.output_record("origin", "alpha", "worktree")
            record = worktree_records.read_record(worktree_records.record_file(worktree))
        self.assertEqual((record.stage, record.layout), (worktree_records.MakeStage.DONE, expected))
        self.assertEqual(target.readlink(), expected.output)
        # An empty output takes the earlier target by rename, so the build cache stays warm.
        self.assertEqual(expected.output.stat().st_ino, inode)
        self.assertEqual((expected.output / "artifact").read_text(), "existing output\n")
        self.assertEqual(list(worktree.parent.glob(".saved-target-*")), [])

    def test_adopting_a_unit_home_retries_after_output_setup_fails(self) -> None:
        worktree = self.unrecorded_unit_home()
        with patch.dict(os.environ, self.env):
            layout = worktrees.output_record("origin", "alpha", "worktree")
            record_file = worktree_records.record_file(worktree)
        layout.output.parent.mkdir(parents=True)
        _ = layout.output.write_text("conflicting output\n")
        head = self.git("rev-parse", "HEAD", cwd=worktree)

        failed = self.cli("alpha", "--plan", "docs/plans/given.md")

        self.assertEqual(failed.returncode, 1, failed.stdout + failed.stderr)
        self.assertIn(f"{layout.output}: expected a real output folder", failed.stderr)
        self.assertEqual(layout.output.read_text(), "conflicting output\n")
        self.assertFalse(record_file.exists())
        self.assertFalse(any(fixture_claude_pane_launch(command) for command in self.herdr_calls()))

        layout.output.unlink()
        _ = self.successful("alpha", "--plan", "docs/plans/given.md")

        record = worktree_records.read_record(record_file)
        self.assertEqual((record.stage, record.base, record.layout), (worktree_records.MakeStage.DONE, head, layout))
        self.assertEqual((worktree / "target").readlink(), layout.output)
        self.assertEqual(self.git("rev-parse", "HEAD", cwd=worktree), head)

    def test_adopting_a_diverged_unit_home_records_and_keeps_its_base(self) -> None:
        worktree = self.unrecorded_unit_home()
        _ = self.git("commit", "--allow-empty", "-m", "Unit work", cwd=worktree)
        _ = self.git("commit", "--allow-empty", "-m", "Production work")
        head = self.git("rev-parse", "HEAD", cwd=worktree)
        self.assertNotEqual(self.git("merge-base", "alpha-worktree", "build-followups"), head)

        _ = self.successful("alpha", "--plan", "docs/plans/given.md")

        with patch.dict(os.environ, self.env):
            record_file = worktree_records.record_file(worktree)
        record = worktree_records.read_record(record_file)
        self.assertEqual((record.base, record.branch, record.owner, record.merge_branch),
                         (head, "alpha-worktree", "alpha", "build-followups"))
        self.assertEqual(self.git("rev-parse", "HEAD", cwd=worktree), head)

        _ = self.git("commit", "--allow-empty", "-m", "Later unit work", cwd=worktree)
        _ = self.successful("alpha", "--plan", "docs/plans/given.md")

        self.assertEqual(worktree_records.read_record(record_file).base, head)

    def test_an_existing_config_port_conflict_refuses_before_admission_or_launch(self) -> None:
        worktree = self.unit_tree("alpha")
        _ = self.git("worktree", "add", "-b", "alpha-worktree", str(worktree), "build-followups")
        _ = unit_config.write(worktree, unit_config.UnitConfig(
            unit_config.PlanFile(Path("docs/plans/given.md")), unit_config.AppPort(8123), ()))
        path = worktree / ".unit.toml"
        before = path.read_bytes(), path.stat().st_mtime_ns, self.staff.staff_file.read_bytes(), self.doc.read_bytes()
        result = self.cli("alpha", "--plan", "docs/plans/given.md", "--port", "8124")
        self.assertNotEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn(str(path), result.stdout + result.stderr)
        self.assertIn("port", result.stdout + result.stderr)
        self.assertEqual((path.read_bytes(), path.stat().st_mtime_ns,
                          self.staff.staff_file.read_bytes(), self.doc.read_bytes()), before)
        self.assertFalse(any(fixture_claude_pane_launch(command) for command in self.herdr_calls()))

    def test_exclude_refusal_stops_config_publication_and_worker_launch(self) -> None:
        from scripts.lib import git_exclude

        worktree = self.unit_tree("alpha")
        with patch.object(git_exclude, "ensure_excluded",
                          side_effect=git_exclude.ExcludeRefused(f"{worktree}: fixture exclude refusal")) as exclude:
            result = self.cli("alpha", "--plan", "docs/plans/given.md")
        self.assertNotEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("fixture exclude refusal", result.stdout + result.stderr)
        exclude.assert_called_once_with(worktree, "/target")
        self.assertFalse((worktree / ".unit.toml").exists())
        self.assertFalse(any(fixture_claude_pane_launch(command) for command in self.herdr_calls()))

    def test_plan_launch_admits_its_real_worktree_and_writes_port_and_repeatable_responsibilities(self) -> None:
        _ = self.successful("alpha", "--plan", "docs/plans/given.md", "--port", "8123",
                            "--responsibility", "nightly", "--responsibility", "build-check",
                            "--responsibility", "nightly")
        row = next(row for row in staff.find(kind="unit") if row.name == "alpha")
        worktree = self.unit_tree("alpha")
        self.assertEqual(row.worktree, staff.PresentWorktree("natedev", worktree))
        self.assertEqual(build_folders.build_folder_state(worktree), "free")
        lease = cast(dict[str, object], json.loads(worktree.with_name(worktree.name + ".lease.json").read_text()))
        self.assertEqual(lease["purpose"], worktree.name)
        self.assertEqual(unit_config.read(worktree), unit_config.UnitConfig(
            unit_config.PlanFile(Path("docs/plans/given.md")), unit_config.AppPort(8123), ("nightly", "build-check")))
        ignored = subprocess.run(["git", "-C", str(worktree), "check-ignore", "-q", ".unit.toml"], check=False)
        self.assertEqual(ignored.returncode, 0)
        tracked = subprocess.run(["git", "-C", str(worktree), "ls-files", "--error-unmatch", ".unit.toml"],
                                 capture_output=True, check=False)
        self.assertNotEqual(tracked.returncode, 0)
        self.assertNotIn("STAFF_ID", self.pane_environment())
        self.assert_observed_identity(row)

    def test_saves_explicit_paths_and_named_responsibilities_in_unit_config(self) -> None:
        _ = self.successful("alpha", "--standby", "--responsibility", "nightly-review",
                            "--responsibility", "scripts/production/add_unit.py",
                            "--responsibility", "scripts/production/unit_config.py",
                            "--responsibility", "settings.json")
        config = unit_config.read(self.unit_tree("alpha"))
        assert isinstance(config, unit_config.UnitConfig)
        self.assertEqual(config.responsibilities, tuple(sorted((
            "nightly-review", "scripts/production/add_unit.py", "scripts/production/unit_config.py",
            "settings.json"))))

    def test_invalid_explicit_responsibilities_refuse_without_writes(self) -> None:
        for responsibility in ("", "all production scripts", "../outside"):
            with self.subTest(responsibility=responsibility):
                before = self.repository_state(), self.staff.staff_file.read_bytes(), self.doc.read_bytes()
                result = self.cli("alpha", "--brief", "Repair the scripts", "--responsibility", responsibility)
                self.assertEqual(result.returncode, 2, result.stdout + result.stderr)
                self.assertIn("responsibilities: invalid name or repository path", result.stderr)
                self.assertEqual((self.repository_state(), self.staff.staff_file.read_bytes(), self.doc.read_bytes()), before)
                self.assertFalse((self.unit_tree("alpha")).exists())
                self.assertFalse((self.checkout / "docs/plans/build-followups-alpha.md").exists())
                self.assertFalse(self.log.exists())

    def test_standby_admission_leaves_the_production_document_unchanged(self) -> None:
        before = self.doc.read_bytes()
        result = self.cli("alpha", "--standby")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("alpha", result.stdout)
        self.assertEqual(self.doc.read_bytes(), before)
        self.assertTrue((self.unit_tree("alpha")).exists())
        self.assertEqual(unit_config.read(self.unit_tree("alpha")), unit_config.UnitConfig(
            unit_config.StandbyPlan(), unit_config.NoAppPort(), ()))

    def test_named_responsibilities_are_written_once(self) -> None:
        _ = self.successful("alpha", "--standby", "--responsibility", "nightly-review",
                            "--responsibility", "build-check", "--responsibility", "nightly-review")
        config = unit_config.read(self.unit_tree("alpha"))
        assert isinstance(config, unit_config.UnitConfig)
        self.assertEqual(config.responsibilities, ("build-check", "nightly-review"))

    def test_standby_launch_writes_the_standby_plan_in_its_unit_config(self) -> None:
        _ = self.successful("alpha", "--standby")
        self.assertEqual(unit_config.read(self.unit_tree("alpha")), unit_config.UnitConfig(
            unit_config.StandbyPlan(), unit_config.NoAppPort(), ()))

    def test_permanent_launch_writes_the_permanent_plan_in_its_unit_config(self) -> None:
        _ = self.successful("alpha", "--permanent")
        self.assertEqual(unit_config.read(self.unit_tree("alpha")), unit_config.UnitConfig(
            unit_config.PermanentPlan(), unit_config.NoAppPort(), ()))

    def test_brief_launch_writes_its_existing_relative_stub_plan_in_the_unit_config(self) -> None:
        _ = self.successful("alpha", "--brief", "Build the missing reader.")
        config = unit_config.read(self.unit_tree("alpha"))
        assert isinstance(config, unit_config.UnitConfig)
        self.assertIsInstance(config.plan, unit_config.PlanFile)
        assert isinstance(config.plan, unit_config.PlanFile)
        self.assertFalse(config.plan.path.is_absolute())
        self.assertTrue((self.checkout / config.plan.path).is_file())

    def test_existing_unit_name_under_another_production_requires_an_explicit_move(self) -> None:
        old_doc = self.staff.production("old", "alpha", workspace="original")
        original = fixture_member("showrunner", name="original", doc=staff.LiveDoc("natedev", old_doc))
        old = fixture_member("unit", name="alpha", parent=original.id)
        before = self.staff.staff_file.read_bytes()
        document = old_doc.read_bytes()
        for attempt in range(2):
            with self.subTest(attempt=attempt):
                result = self.cli("alpha", "--plan", "docs/plans/given.md")
                self.assertEqual(result.returncode, 2, result.stdout + result.stderr)
                self.assertEqual(result.stderr,
                    "add_unit: alpha is under original; to move it, run: staff.py move original/alpha build-followups\n")
                self.assertEqual(staff.by_id(old.id), old)
                self.assertEqual(self.staff.staff_file.read_bytes(), before)
                self.assertEqual(old_doc.read_bytes(), document)
        self.assertEqual(self.herdr_calls(), [])

    def test_reserved_unit_names_stop_before_admission(self) -> None:
        before = self.staff.staff_file.read_bytes()
        for name in ("main", "ci"):
            with self.subTest(name=name):
                result = self.cli(name, "--standby")
                self.assertEqual(result.returncode, 2, result.stdout + result.stderr)
                self.assertIn(f"unit name {name!r} is reserved", result.stderr)
        self.assertEqual(self.staff.staff_file.read_bytes(), before)
        self.assertEqual(self.herdr_calls(), [])

    def test_former_unit_name_stops_before_admission(self) -> None:
        production = staff.by_path(self.production_name)
        assert production is not None
        unit = fixture_member("unit", name="alpha", parent=production.id)
        _ = staff.rename(unit.id, "beta")
        before = self.staff.staff_file.read_bytes()
        document = self.doc.read_text()
        head = self.git("rev-parse", "HEAD")

        result = self.cli("alpha", "--brief", "Read the cache.")

        self.assert_no_launch_change(document, head)
        self.assertEqual(self.herdr_calls(), [])
        self.assertEqual(self.staff.staff_file.read_bytes(), before)
        self.assertEqual(result.returncode, 2, result.stdout + result.stderr)
        self.assertIn("alpha: another staff row has this name", result.stderr)

    def test_new_launch_carries_the_ensured_staff_identity(self) -> None:
        _ = self.successful("alpha", "--standby")
        rows = [row for row in staff.find(kind="unit") if row.name == "alpha"]
        self.assertEqual(len(rows), 1)
        self.assertNotIn("STAFF_ID", self.pane_environment())
        self.assert_observed_identity(rows[0])

    def test_resumed_launch_carries_the_ensured_staff_identity(self) -> None:
        _ = self.successful("alpha", "--standby", "--resume", "62ccbd64-f22e-5647-b20e-7899aa39d766", "--cwd", str(self.checkout))
        rows = [row for row in staff.find(kind="unit") if row.name == "alpha"]
        self.assertEqual(len(rows), 1)
        self.assertNotIn("STAFF_ID", self.pane_environment())
        self.assert_observed_identity(rows[0])

    def test_unit_admission_distinguishes_pending_backend_from_published_membership(self) -> None:
        admit = add_unit.admit_unit
        requests: list[add_unit.UnitLaunch] = []
        pending: list[add_unit.UnitAdmissionPending | add_unit.UnitMembershipPublished] = []

        def observe(request: add_unit.UnitLaunch, *,
                    record: staff.StaffSnapshot) -> add_unit.UnitAdmissionPending | add_unit.UnitMembershipPublished:
            result = admit(request, record=record)
            requests.append(request)
            pending.append(result)
            self.assertEqual(staff.find(kind="unit"), [])
            self.assertFalse(any(fixture_claude_pane_launch(command) for command in self.herdr_calls()))
            return result

        with patch.object(add_unit, "admit_unit", side_effect=observe):
            _ = self.successful("alpha", "--plan", "docs/plans/given.md")
        self.assertEqual(len(pending), 1)
        self.assertIsInstance(pending[0], add_unit.UnitAdmissionPending)
        with patch.dict(os.environ, self.env):
            published = admit(requests[0])
        self.assertIsInstance(published, add_unit.UnitMembershipPublished)
        assert isinstance(published, add_unit.UnitMembershipPublished)
        self.assertEqual(published.row, staff.by_current_session(self.env["FAKE_CLAUDE_SESSION_ID"]))
        self.assertEqual(published.row.name, "alpha")

    def test_add_unit_rerun(self) -> None:
        original = add_unit.ensure_staff_unit

        for after in (False, True):
            before = self.staff.staff_file.read_bytes()

            def interrupted(production: Production, unit: str, *,
                            worktree: staff.PresentWorktree | staff.WorktreeUnfilled,
                            runtime_id: str = "", unit_type: staff.UnitType | None = None) -> staff.StaffRow:
                self.assertEqual(runtime_id, self.env["FAKE_CLAUDE_SESSION_ID"])
                self.assertEqual(self.staff.staff_file.read_bytes(), before)
                if after:
                    _ = original(production, unit, worktree=worktree, runtime_id=runtime_id, unit_type=unit_type)
                raise RuntimeError("stopped at staff step")

            with patch.object(add_unit, "ensure_staff_unit", side_effect=interrupted):
                stopped = self.cli("alpha", "--plan", "docs/plans/given.md")
            self.assertEqual(stopped.returncode, 1, stopped.stderr)
            if not after:
                self.assertEqual(self.staff.staff_file.read_bytes(), before)
                self.assertEqual(staff.find(kind="unit"), [])
            self.assertNotIn("STAFF_ID", self.pane_environment())
        starts = sum(fixture_claude_pane_launch(command) for command in self.herdr_calls())
        _ = self.successful("alpha", "--plan", "docs/plans/given.md")
        record = staff.snapshot()
        units = record.find(kind="unit")
        self.assertEqual(len(units), 1)
        self.assertEqual((units[0].name, units[0].id), ("alpha", self.env["FAKE_CLAUDE_SESSION_ID"]))
        self.assertEqual(sum(fixture_claude_pane_launch(command) for command in self.herdr_calls()), starts)
        document, data, head = self.doc.read_bytes(), self.staff.staff_file.read_bytes(), self.git("rev-parse", "HEAD")
        _ = self.successful("alpha", "--plan", "docs/plans/given.md")
        self.assertEqual((self.doc.read_bytes(), self.staff.staff_file.read_bytes(), self.git("rev-parse", "HEAD")),
                         (document, data, head))

    def test_pending_admission_keeps_the_saved_type_without_a_retry_flag(self) -> None:
        with patch.object(add_unit, "ensure_staff_unit", side_effect=RuntimeError("interrupted admission")):
            stopped = self.cli("alpha", "--plan", "docs/plans/given.md", "--unit-type", "merge")
        self.assertEqual(stopped.returncode, 1, stopped.stderr)
        self.assertEqual(staff.find(kind="unit"), [])
        production = read_production(self.production_name)
        fields = cast(dict[str, str], json.loads(add_unit.opening_record(production, "alpha").read_text()))
        self.assertEqual(fields["unit_type"], "merge")
        conflicting = self.cli("alpha", "--plan", "docs/plans/given.md", "--unit-type", "style")
        self.assertEqual(conflicting.returncode, 2, conflicting.stderr)
        self.assertIn("conflicts with pending admission", conflicting.stderr)
        _ = self.successful("alpha", "--plan", "docs/plans/given.md")
        row = staff.find(kind="unit")[0]
        self.assertEqual(row.to_json()["unit_type"], "merge")

    def test_new_row_with_a_running_labeled_session_refuses_before_any_write(self) -> None:
        prior = self.root / "prior-session"
        _ = self.git("worktree", "add", "-b", "old-alpha", str(prior), "build-followups")
        owner = unit_membership("build-followups", "alpha")
        owner = staff.update_current_session(owner.current_session,
            staff.native_id("62ccbd64-f22e-5647-b20e-7899aa39d766"))
        owner = staff.set_worktree(owner.id, staff.PresentWorktree("natedev", prior), expected=owner.worktree)
        document = self.doc.read_bytes()
        repository = self.repository_state()
        head = self.git("rev-parse", "build-followups")
        plans = {path: path.read_bytes() for path in self.plan.parent.iterdir() if path.is_file()}
        marked = unit_lookup.LabeledSession("alpha",
            unit_lookup.LiveClaude("alpha", owner.current_session, "/fixture/socket", 4242),
            HerdrPlace("running-host", "w1:p1"), identity=unit_lookup.LiveSession(owner.current_session))
        modes = (("--plan", "docs/plans/given.md"), ("--brief", "Write the missing plan."),
                 ("--standby",), ("--permanent",))
        for mode in modes:
            launches = ((),) if mode[0] == "--brief" else (
                (), ("--resume", "62ccbd64-f22e-5647-b20e-7899aa39d766", "--cwd", str(prior), "--autocompact", "200k"))
            for flags in launches:
                with self.subTest(mode=mode, flags=flags):
                    arguments = ["--production", self.production_name, "alpha", *mode, *flags]
                    with (patch.object(add_unit, "launched_unit", return_value=add_unit.LabeledSessionFound(marked)),
                          patch.object(sessions, "session_liveness", return_value=sessions.SessionNotLive()),
                          patch.object(add_unit, "launch_session") as launched,
                          patch.object(add_unit, "wait_for_remote_control", return_value=marked) as waited,
                          patch.object(herdr, "close_agent") as closed):
                        result = self.cli("alpha", *mode, *flags)

                    self.assertEqual(result.returncode, 2, (result.stdout, result.stderr))
                    if flags:
                        self.assertEqual(result.stderr,
                            "add_unit: unit alpha already runs in session running-host but has no .unit.toml; "
                            + "end that session, then run " + shlex.join(["add_unit.py", *arguments]) + "\n")
                    else:
                        self.assertEqual(result.stderr, f"add_unit: {prior / '.unit.toml'}: configuration is missing\n")
                    self.assertEqual(self.doc.read_bytes(), document)
                    self.assertEqual(self.git("rev-parse", "build-followups"), head)
                    self.assertEqual(self.repository_state(), repository)
                    self.assertEqual({path: path.read_bytes() for path in self.plan.parent.iterdir()
                                      if path.is_file()}, plans)
                    self.assertFalse((self.unit_tree("alpha")).exists())
                    self.assertEqual(self.git("branch", "--list", "alpha", "alpha-worktree"), "")
                    self.assertFalse((Path(self.env["HOME"]) / ".local/state/unit-launch").exists())
                    self.assertFalse(self.log.exists())
                    self.assertFalse(self.config.exists())
                    self.assertEqual(self.servers_started(), [])
                    launched.assert_not_called()
                    waited.assert_not_called()
                    closed.assert_not_called()

    def test_missing_production_doc_refuses_with_a_nonzero_exit_before_any_launch(self) -> None:
        document = self.doc.read_text()
        head = self.git("rev-parse", "HEAD")
        errors = io.StringIO()
        missing = self.checkout / "missing-production.md"
        _ = fixture_member("showrunner", name="missing", doc=staff.LiveDoc("natedev", missing))
        with patch.dict(os.environ, self.env), redirect_stderr(errors):
            code = add_unit.main(["--production", "missing", "alpha", "--permanent",
                                  "--resume", "62ccbd64-f22e-5647-b20e-7899aa39d766", "--cwd", str(self.root)])
        self.assertEqual(code, 2, errors.getvalue())
        self.assertIn("cannot read production doc:", errors.getvalue())
        self.assertIn(str(missing), errors.getvalue())
        self.assert_no_launch_change(document, head)

    def test_new_work_launch_still_waits_for_remote_control(self) -> None:
        output = io.StringIO()
        with redirect_stdout(output):
            result, error, commands, launches, _writes = self.run_with_labeled_session(
                unit_lookup.ClaudeNotRunning(), already_labeled=False
            )
        self.assertEqual(result, 0, error)
        self.assertEqual(commands, [])
        self.assertEqual(launches, 1)
        self.assertEqual(output.getvalue(), "alpha started: herdr session attach agents, workspace build-followups, tab alpha\n")

    def test_unit_start_not_ready_prints_screen_and_sends_no_prompt_or_key(self) -> None:
        screen = "Do you trust this folder?"
        self.herdr_overrides["--session agents agent get w1:p1"] = CommandResponse(
            code=1, stdout=json.dumps({"error": {"code": "agent_not_ready", "message": "dialog"}}))
        self.herdr_overrides[f"--session {SHARED} pane read w1:p1 --source visible"] = CommandResponse(code=0, stdout=screen)
        result = self.cli("alpha", "--plan", "docs/plans/given.md")
        self.assertEqual(result.returncode, 1, result.stderr)
        self.assertIn("opening prompt not submitted:", result.stderr)
        self.assertIn(screen, result.stderr)
        self.assertFalse(any(row[2:4] in (["server", "stop"], ["pane", "close"], ["tab", "close"])
                             for row in self.herdr_calls()))
        self.assertFalse(any(row[2:4] in (["agent", "prompt"], ["pane", "send-keys"], ["pane", "send-text"])
                             for row in self.herdr_calls()))

    def test_a_prompt_never_typed_closes_the_new_session_so_a_rerun_starts_it(self) -> None:
        for unit, typed, ending in (("alpha", False, "its session is closed: run the same command again"),
                                    ("beta", True, "prompt typed 1 times")):
            with self.subTest(typed=typed):
                place = herdr.HerdrPlace(SHARED, "w1:p1")
                found = add_unit.LabeledSessionFound(unit_lookup.LabeledSession(f"{unit}-unit",
                    unit_lookup.ClaudeNotRunning(), place,
                    identity=unit_lookup.LiveSession(fixture_runtime_id("unsubmitted:" + unit))))
                state = "unknown" if typed else "not_sent"
                outcome = herdr.PromptNotSubmitted("destination never became ready for input"
                                                   + ("; prompt typed 1 times" if typed else ""), state=state)
                with (patch.object(herdr, "start_agent", return_value=outcome),
                      patch.object(add_unit, "launched_unit", side_effect=[add_unit.NoLabeledSession(), found]),
                      patch.object(herdr, "close_agent") as closed):
                    result = self.cli(unit, "--plan", "docs/plans/given.md")
                self.assertEqual(result.returncode, 1, result.stderr)
                self.assertTrue(result.stderr.rstrip().endswith(ending), result.stderr)
                self.assertEqual(closed.call_args_list, [] if typed else [call(SHARED, "w1:p1")])

    def test_job_name_configuration_does_not_change_tab_or_pane_session_name(self) -> None:
        with patch.object(names, "runtime_names", return_value=fixture_names(director="coordinator")):
            result = self.successful("alpha", "--plan", "docs/plans/given.md")
        calls = self.herdr_calls()
        self.assertIn(["--session", SHARED, "tab", "rename", "w1:t1", "alpha"], calls)
        self.assertIn(["--session", SHARED, "pane", "rename", "w1:p1", "alpha"], calls)
        arguments = self.agent_arguments()
        self.assertEqual(arguments[arguments.index("-n") + 1], "alpha")
        self.assertIn("tab alpha", result.stdout)
        self.assertNotIn("tab build-followups ·", result.stdout)

    def test_unit_launch_passes_a_typed_opening_prompt_once(self) -> None:
        with patch.object(herdr, "start_agent", wraps=herdr.start_agent) as start:
            result = self.successful("alpha", "--plan", "docs/plans/given.md")
        self.assertEqual(result.returncode, 0)
        start.assert_called_once()
        opening = cast(object, start.call_args.args[4])
        self.assertIsInstance(opening, herdr.OpeningPrompt)
        assert isinstance(opening, herdr.OpeningPrompt)
        self.assertEqual(opening.text, "/unit:direct docs/plans/given.md")
        self.assert_staff_folder("alpha", self.unit_tree("alpha"))
        self.assertEqual(self.git("rev-parse", "alpha"),
                         self.git("rev-parse", "build-followups"))
        self.assertEqual((self.unit_tree("alpha") / "docs/plans/given.md").read_bytes(), self.plan.read_bytes())

    def test_server_start_timeout_exits_one_with_its_text_instead_of_a_traceback(self) -> None:
        timeout = subprocess.TimeoutExpired("fixture server start", 10)
        errors = io.StringIO()
        with (patch.dict(os.environ, self.env), redirect_stderr(errors),
              patch.object(herdr, "start_server", side_effect=timeout) as start,
              patch.object(herdr, "open_tab") as opened,
              patch.object(herdr, "start_agent") as agent):
            code = add_unit.main(["--production", self.production_name, "alpha", "--plan", "docs/plans/given.md"])
        self.assertEqual(code, 1)
        self.assertEqual(errors.getvalue(), f"add_unit: {timeout}\n")
        start.assert_called_once_with(SHARED, 90_000)
        opened.assert_not_called()
        agent.assert_not_called()

    def test_a_running_shared_server_is_adopted_and_gets_the_units_tab(self) -> None:
        self.herdr_overrides[f"--session {SHARED} status server"] = CommandResponse(code=0, stdout="status: running\n")
        _ = self.successful("alpha", "--plan", "docs/plans/given.md")
        self.assertEqual(self.servers_started(), [])
        self.assertEqual(self.opened()[:6], ["--session", SHARED, "workspace", "create", "--label", "build-followups"])

    def test_new_work_uses_a_migrated_units_recorded_checkout_and_branch(self) -> None:
        recorded = self.root / "migrated-alpha"
        with patch.dict(self.env, {"FAKE_RESTORED_SESSION_ID": self.env["FAKE_CLAUDE_SESSION_ID"]}):
            owner = self.prepare_restored_worktree("alpha", recorded, branch="old-alpha")
        before = self.repository_state()
        _ = self.successful("alpha", "--plan", "docs/plans/given.md")
        self.assert_staff_folder("alpha", recorded)
        self.assertEqual(unit_membership("build-followups", "alpha").id, owner.id)
        self.assertEqual(self.git("branch", "--show-current", cwd=recorded), "old-alpha")
        self.assertIn(str(recorded), self.opened())
        self.assertEqual(self.repository_state(), before)
        self.assertFalse(self.unit_tree("alpha").exists())

    def test_new_work_refuses_a_recorded_checkout_without_unit_config(self) -> None:
        recorded = self.root / "migrated-alpha"
        _ = self.prepare_restored_worktree("alpha", recorded, branch="old-alpha")
        config = recorded / ".unit.toml"
        config.unlink()
        before = self.repository_state(), self.staff.staff_file.read_bytes()
        result = self.cli("alpha", "--plan", "docs/plans/given.md")
        self.assertEqual(result.returncode, 2, result.stdout + result.stderr)
        self.assertEqual(result.stderr, f"add_unit: {config}: configuration is missing\n")
        self.assertEqual((self.repository_state(), self.staff.staff_file.read_bytes()), before)
        self.assertFalse(self.unit_tree("alpha").exists())
        self.assertFalse(config.exists())
        self.assertFalse(any(fixture_claude_pane_launch(row) for row in self.herdr_calls()))

    def test_new_work_refuses_recorded_production_checkouts(self) -> None:
        merge_checkout = self.root / "merge-checkout"
        _ = self.git("worktree", "add", "--force", str(merge_checkout), "build-followups")
        for recorded, reason in (
                (self.checkout, "the showrunner checkout"),
                (merge_checkout, "the production merge branch build-followups")):
            with self.subTest(recorded=recorded):
                _ = self.prepare_restored_worktree("alpha", recorded)
                config = recorded / ".unit.toml"
                before = self.repository_state(), self.staff.staff_file.read_bytes(), config.read_bytes()
                result = self.cli("alpha", "--plan", "docs/plans/given.md")
                self.assertEqual(result.returncode, 2, result.stdout + result.stderr)
                self.assertEqual(result.stderr, f"add_unit: {recorded}: a unit cannot use {reason}\n")
                self.assertEqual((self.repository_state(), self.staff.staff_file.read_bytes(), config.read_bytes()), before)
                self.assertFalse(self.unit_tree("alpha").exists())
                self.assertFalse(any(fixture_claude_pane_launch(row) for row in self.herdr_calls()))

    def test_standby_launch_records_state_without_writing_a_plan(self) -> None:
        self.pin_launch_clock()
        _ = self.successful("alpha", "--standby", "--port", "8123", subprocess_cli=True)
        worktree = self.unit_tree("alpha")
        self.assert_staff_folder("alpha", self.unit_tree("alpha"))
        self.assert_unit_config(worktree, unit_config.StandbyPlan(), unit_config.AppPort(8123))
        self.assertNotIn("add unit", self.git("log", "-1", "--format=%s"))
        self.assertFalse((self.checkout / "docs/plans/build-followups-alpha.md").exists())
        self.assertFalse((worktree / "docs/plans/build-followups-alpha.md").exists())
        # Adding a unit registers nothing: the showrunner's update timer already names the doc.
        self.assertFalse(self.config.exists())
        self.assertEqual({key: value for key, value in self.pane_environment().items() if key.startswith("SHOWRUNNER_")}, {})
        command = self.opening_prompt()
        prompt = (f"You are alpha in production build-followups (doc {self.doc}), "
                  "under the showrunner, whose `SendMessage` address `~/.claude/scripts/lib/py "
                  "~/.claude/scripts/production/showrunners.py address build-followups` prints (look it up "
                  "before each message: it changes when the showrunner restarts), on standby. "
                  f"Work only in your worktree {worktree}, "
                  "branch alpha. Do nothing until the showrunner sends you work.")
        self.assertIn(prompt, command)
        self.assert_director_flags("opus", "xhigh")
        self.assertRegex(self.log.read_text(),
                         rf"^- {LAUNCHED_AT:%H:%M %Z}: added alpha \(standby\), worktree ")

    def test_permanent_launch_says_wrap_keeps_it(self) -> None:
        _ = self.successful("alpha", "--permanent")
        self.assert_staff_folder("alpha", self.unit_tree("alpha"))
        self.assertIn("on standby. You are permanent: wrap never retires you. Work only in your worktree",
                      self.opening_prompt())

    def test_standby_rejects_other_modes_before_any_change(self) -> None:
        original = self.doc.read_text()
        head = self.git("rev-parse", "HEAD")
        for args in (("--standby", "--plan", "docs/plans/given.md"),
                     ("--standby", "--brief", "Write a plan")):
            with self.subTest(args=args):
                result = self.cli("alpha", *args)
                self.assertEqual(result.returncode, 2, (result.stdout, result.stderr))
                self.assertEqual(len((result.stdout + result.stderr).strip().splitlines()), 1)
                self.assertEqual(self.doc.read_text(), original)
                self.assertEqual(self.git("rev-parse", "HEAD"), head)
                self.assertFalse(self.config.exists())
                self.assertFalse(self.log.exists())
                self.assertFalse((self.unit_tree("alpha")).exists())
                self.assertEqual(self.servers_started(), [])

    def test_plan_adds_worktree_launches_and_records(self) -> None:
        self.pin_launch_clock()
        pushed = self.git("--git-dir", str(self.origin), "rev-parse", "refs/heads/build-followups")
        result = self.successful("alpha", "--plan", "docs/plans/given.md", "--port", "8123")
        worktree = self.unit_tree("alpha")
        self.assert_staff_folder("alpha", worktree)
        # An add pushes nothing: the unit branch waits for its first checkpoint push, which sets the upstream.
        self.assertEqual(self.git("--git-dir", str(self.origin), "rev-parse", "refs/heads/build-followups"), pushed)
        self.assertEqual(self.git("--git-dir", str(self.origin), "for-each-ref", "--format=%(refname)", "refs/heads"),
                         "refs/heads/build-followups")
        self.assertEqual(self.git("for-each-ref", "--format=%(refname) upstream=%(upstream)",
                                  "refs/heads/alpha"),
                         "refs/heads/alpha upstream=")
        self.assertEqual(self.git("rev-parse", "--abbrev-ref", "HEAD", cwd=worktree),
                         "alpha")
        self.assertEqual(self.git("rev-parse", "HEAD", cwd=worktree),
                         self.git("rev-parse", "build-followups"))
        self.assertEqual(self.servers_started(), [["--user", "start", "herdr-agents.service"]])
        self.assertEqual(self.opened()[:8], ["--session", SHARED, "workspace", "create", "--label", "build-followups",
                                             "--cwd", str(worktree)])
        self.assertIn(["--session", SHARED, "tab", "rename", "w1:t1",
                       "alpha"], self.herdr_calls())
        self.assertIn(["--session", SHARED, "pane", "rename", "w1:p1", "alpha"], self.herdr_calls())
        self.assertEqual({key: value for key, value in self.pane_environment().items()
                          if key.startswith(("SHOWRUNNER_", "CLAUDE_", "HERDR_")) or key == "ENABLE_TOOL_SEARCH"},
                         {"ENABLE_TOOL_SEARCH": "true", "HERDR_AGENT_PANE": "1",
            "CLAUDE_CONFIG_DIR": str(Path(self.env["HOME"]) / ".claude2"),
            "CLAUDE_CODE_REMOTE_MEMORY_DIR": str(Path(self.env["HOME"]) / ".claude")})
        arguments = self.agent_arguments()
        self.assertEqual(UUID(arguments[1]).version, 4)
        self.assertNotIn("--resume", arguments)
        self.assertEqual(arguments,
            ["--session-id", arguments[1], "--model", "opus", "--effort", "xhigh", "--remote-control", "alpha", "-n", "alpha", "--settings", '{"disableAgentView": true}'])
        self.assertEqual(self.opening_prompt(), "/unit:direct docs/plans/given.md")
        self.assertEqual(len([row for row in self.herdr_calls() if row[2:4] == ["agent", "prompt"]]), 1)
        # Adding a unit registers nothing: the showrunner's update timer already names the doc.
        self.assertFalse(self.config.exists())
        self.assertRegex(self.log.read_text(),
                         rf"^- {LAUNCHED_AT:%H:%M %Z}: added alpha \(plan\), worktree ")
        self.assertEqual(len(self.log.read_text().splitlines()), 1)
        self.assertIn("alpha started: herdr session attach agents, workspace build-followups, tab alpha", result.stdout)

    def test_code_mode_starts_without_remote_control(self) -> None:
        _ = write_registry(self.agent_config, {"roles": {"unit.alpha.code_mode": "true"}}, update=True)
        with patch.object(add_unit, "wait_for_remote_control") as waited:
            _ = self.successful("alpha", "--plan", "docs/plans/given.md")
        waited.assert_not_called()
        arguments = self.agent_arguments()
        self.assertNotIn("--remote-control", arguments)
        self.assertEqual(arguments[arguments.index("-n"):], ["-n", "alpha", "--settings", '{"disableAgentView": true}'])
        self.assertEqual(self.pane_environment()["CLAUDE_CODE_EXPERIMENTAL_CODE_MODE"], "1")
        with patch.dict(os.environ, self.env):
            row = next(row for row in staff.find(kind="unit") if row.name == "alpha")
        self.assertNotIn("code_mode", row.to_json())

    def test_promote_to_unit_confirms_the_code_mode_replacement(self) -> None:
        prior, trace = self.prepare_attach()
        source = "62ccbd64-f22e-5647-b20e-7899aa39d766"
        replacement = fixture_runtime_id("attach-code-mode-replacement")
        home = Path(self.env["HOME"]) / ".claude2"
        transcript = home / "projects" / "fixture" / f"{source}.jsonl"
        transcript.parent.mkdir(parents=True, exist_ok=True)
        write_text_atomic(transcript, '{"type":"repl-mode","replMode":false}\n')
        _ = write_registry(self.agent_config, {"roles": {"unit.alpha.code_mode": "true"}}, update=True)
        backend = ClaudeBackendFixture(replacement, home)
        with (patch.object(herdr, "start_server"),
              patch.object(herdr, "launch_agent", side_effect=backend.launch),
              patch.object(restart, "wait_for_confirmation",
                           return_value=registry_confirmation(frozenset({replacement}))) as confirmed,
              patch.object(sessions, "session_processes", wraps=sessions.session_processes) as processes):
            result = self.successful("alpha", "--permanent", "--attach", source, "--cwd", str(prior))
        self.assertEqual(trace, ["stop", "launch"])
        self.assertNotIn("--resume", backend.arguments)
        self.assertEqual(backend.environment[code_mode.CODE_MODE_ENV], "1")
        confirmed.assert_called_once_with(frozenset({replacement}), 90.0)
        processes.assert_called_with(replacement)
        self.assertIn(f"attached {replacement} as alpha: one process, pid 202", result.stdout)

    def test_resume_original_id_finishes_the_bound_takeover_opening(self) -> None:
        self.check_resume_original_id()

    def test_resume_original_id_retries_a_stopped_takeover(self) -> None:
        self.check_resume_original_id(stopped=True)

    def test_resume_original_id_retries_a_takeover_when_the_bind_fails(self) -> None:
        self.check_resume_original_id(stopped=True, bind_fails=True)

    def test_resume_refuses_a_takeover_from_another_command(self) -> None:
        from scripts.agents import stop_resume

        _ = self.successful("alpha", "--plan", "docs/plans/given.md")
        home = Path(self.env["HOME"]) / ".claude2"
        self.env["SHUTDOWN_STATE_DIR"] = str(self.root / "shutdown")
        replacement = fixture_runtime_id("other-command-replacement")
        with patch.dict(os.environ, self.env):
            row = unit_membership(self.production_name, "alpha")
            assert isinstance(row.worktree, staff.PresentWorktree)
            folder = row.worktree.path
            source = row.current_session
            transcript = home / "projects" / "fixture" / f"{source}.jsonl"
            write_text_atomic(transcript, '{"type":"repl-mode","replMode":false}\n')
            opening = stop_resume.code_mode_opening(row, staff.initial_snapshot(), folder, home,
                code_mode.CodeModeSwitch(transcript), extra_prompt="Read the fixture log.")
            opening = code_mode.record_takeover_launch(opening, row, folder, [])
            _ = opening.before_prompt(herdr.SessionTranscript(home, replacement))
            pending = stop_resume.pending_director_opening(row)
            assert isinstance(pending, code_mode.PendingDirectorOpening)

        with (patch.object(add_unit, "publish_unit") as publication,
              patch.object(stop_resume, "resume") as resumed):
            result = self.cli("alpha", "--resume", source, "--cwd", str(folder))
        self.assertEqual(result.returncode, 2)
        self.assertIn("a takeover from another command is pending", result.stderr)
        publication.assert_not_called()
        resumed.assert_not_called()
        self.assertTrue(pending.path.exists())

    def check_resume_original_id(self, *, stopped: bool = False, bind_fails: bool = False) -> None:
        from scripts.agents import stop_resume

        _ = self.successful("alpha", "--plan", "docs/plans/given.md")
        home = Path(self.env["HOME"]) / ".claude2"
        with patch.dict(os.environ, self.env):
            row = unit_membership(self.production_name, "alpha")
            row = staff.set_home(row.id, staff.SessionHome(home))
            production = read_production(self.production_name)
        assert isinstance(row.worktree, staff.PresentWorktree)
        source = row.current_session
        replacement = fixture_runtime_id("resume-takeover-replacement")
        transcript = home / "projects" / "fixture" / f"{source}.jsonl"
        transcript.parent.mkdir(parents=True, exist_ok=True)
        write_text_atomic(transcript, '{"type":"repl-mode","replMode":false}\n')
        key = "unit.alpha.code_mode"
        _ = write_registry(self.agent_config, {"roles": {key: "true"}}, update=True)
        self.env["SHUTDOWN_STATE_DIR"] = str(self.root / "shutdown")
        pending = add_unit.opening_record(production, "alpha")
        prompts: list[str] = []

        def start(_host: str, _space: str, _title: str, _cwd: str, _environment: dict[str, str], *,
                  opening: object, **_options: object) -> herdr.AgentLaunched:
            assert isinstance(opening, herdr.OpeningPrompt)
            prompts.append(opening.text)
            binding = (patch.object(staff, "update_current_session", side_effect=InterruptedError("fixture bind failed"))
                       if bind_fails else nullcontext())
            with binding:
                _ = opening.before_prompt(herdr.SessionTranscript(home, replacement))
            return herdr.AgentLaunched("w1:p1", herdr.PromptNotSubmitted("fixture opening interrupted"))

        def liveness(identity: str) -> sessions.LiveSessionProcess | sessions.SessionNotLive:
            if identity == replacement and (not stopped or (bind_fails and recovered_attempts)):
                return sessions.LiveSessionProcess(202)
            return sessions.SessionNotLive()

        def resume(identity: str, *, keep_workers: bool) -> stop_resume.ResumeFailed | stop_resume.ClaudeUp:
            self.assertEqual((identity, keep_workers), (row.id, True))
            if bind_fails:
                self.assertFalse(pending.exists())
            else:
                self.assertEqual(add_unit.read_opening(pending)["session_id"], replacement)
            current = staff.by_id(row.id)
            assert current is not None
            self.assertEqual(current.current_session, source if bind_fails and not recovered_attempts else replacement)
            saved = stop_resume.pending_director_opening(current)
            assert isinstance(saved, code_mode.PendingDirectorOpening)
            self.assertEqual((saved.source, saved.session, saved.text), (source, replacement, prompts[0]))
            if bind_fails and not recovered_attempts:
                _ = staff.update_current_session(current.current_session, saved.session)
            if recovered_attempts:
                saved.confirm()
                return stop_resume.ClaudeUp(replacement, "w1:p1", "claude2")
            recovered_attempts.append(identity)
            return stop_resume.ResumeFailed(replacement, "fixture opening remains pending")

        arguments = ("alpha", "--resume", source, "--cwd", str(row.worktree.path))
        recovered_attempts: list[str] = []
        with (patch.object(sessions, "session_liveness", side_effect=liveness),
              patch.object(unit_lookup, "labeled_session", return_value=None),
              patch.object(herdr, "process_placement", return_value=HerdrPlace("agents", "w1:p1")),
              patch.object(herdr.Herdr, "native_session", return_value=replacement),
              patch.object(herdr, "launch_agent", side_effect=start) as launch,
              patch.object(add_unit, "wait_for_remote_control") as wait,
              patch.object(stop_resume, "resume", side_effect=resume) as resume_saved):
            first = self.cli(*arguments)
            self.assertIn("fixture bind failed" if bind_fails else "fixture opening interrupted", first.stderr)
            if bind_fails:
                self.assertFalse(pending.exists())
            else:
                fields = add_unit.read_opening(pending)
                self.assertEqual((fields.pop("resume"), fields["session_id"]), (source, replacement))
                write_text_atomic(pending, json.dumps(fields) + "\n")
            _ = write_registry(self.agent_config, {"roles": {key: "false"}}, update=True)
            with patch.object(herdr.Herdr, "submit_opening_prompt",
                              return_value=herdr.PromptSubmitted(LAUNCHED_AT)) as submit:
                if stopped:
                    self.assertIn("fixture opening remains pending", self.cli(*arguments).stderr)
                    self.assertEqual(pending.exists(), not bind_fails)
                recovered = self.successful(*arguments)
        self.assertIn("alpha started", recovered.stdout)
        launch.assert_called_once()
        wait.assert_not_called()
        if stopped:
            self.assertEqual(resume_saved.call_count, 2)
            submit.assert_not_called()
        else:
            submit.assert_called_once()
            opening = cast(herdr.OpeningPrompt, submit.call_args.args[1])
            self.assertEqual((opening.transcript, opening.text), (herdr.SessionTranscript(home, replacement), prompts[0]))
            self.assertFalse(opening.may_type)
        self.assertFalse(pending.exists())
        with patch.dict(os.environ, self.env):
            admitted = unit_membership(self.production_name, "alpha")
            self.assertEqual((admitted.id, admitted.current_session), (row.id, replacement))
            self.assertIs(stop_resume.pending_director_opening(admitted), code_mode.DirectorOpeningDelivery.COMPLETE)

    def test_a_default_launch_keeps_remote_control_and_no_code_mode(self) -> None:
        for name, named in (("alpha", False), ("i1716-00e4a339-5-ordinary", True)):
            with self.subTest(named_sibling=named):
                if named:
                    _ = write_registry(self.agent_config, {
                        "production.claude": {"director": "opus:xhigh"},
                        "roles": {
                            "unit.i1716-00e4a339-5-sibling.model": "codex:gpt-test:high",
                            "unit.code_mode": "true",
                            f"unit.{name}.code_mode": "false",
                        },
                    })
                    (self.state / "claude-arguments.jsonl").unlink()
                _ = self.successful(name, "--plan", "docs/plans/given.md")
                self.assertIn("--remote-control", self.agent_arguments())
                self.assertNotIn("CLAUDE_CODE_EXPERIMENTAL_CODE_MODE", self.pane_environment())
                self.assertNotIn(member_launch.UNIT_LAUNCH_INTENT_ENV, self.pane_environment())
                with patch.dict(os.environ, self.env):
                    row = next(row for row in staff.find(kind="unit") if row.name == name)
                self.assertNotIn("code_mode", row.to_json())
                self.assertIsInstance(row.ownership, staff.LegacyOwnership)

    def test_a_review_named_unit_opens_unit_direct(self) -> None:
        _ = self.successful("review", "--plan", "docs/plans/given.md")
        self.assertIn(shlex.quote("/unit:direct docs/plans/given.md"), self.launch_command())
        self.assertNotIn("/review:direct", self.launch_command())

    def test_a_rerun_finds_the_unit_by_its_mark_after_its_tab_was_renamed(self) -> None:
        _ = self.successful("alpha", "--plan", "docs/plans/given.md")
        self.herdr_overrides[f"--session {SHARED} pane list"] = CommandResponse(code=0, stdout=json.dumps({
            "result": {"panes": [{"pane_id": "w1:p1", "tab_id": "w1:t1", "label": "renamed"}]}}))
        result = self.successful("alpha", "--plan", "docs/plans/given.md")
        self.assertEqual(len(self.servers_started()), 1)
        self.assertEqual(sum(fixture_claude_pane_launch(row) for row in self.herdr_calls()), 1)
        self.assertIn("alpha started: herdr session attach agents, workspace build-followups, tab alpha", result.stdout)
        self.assertEqual(len(self.log.read_text().splitlines()), 1)

    def existing_config(self, plan: unit_config.PlanFile | unit_config.StandbyPlan, branch: str) -> None:
        worktree = self.unit_tree("alpha")
        _ = self.git("worktree", "add", "-b", branch, str(worktree), "build-followups")
        _ = unit_config.write(worktree, unit_config.UnitConfig(plan, unit_config.NoAppPort(), ()))

    def test_an_existing_config_on_another_branch_refuses_before_launch(self) -> None:
        self.existing_config(unit_config.PlanFile(Path("docs/plans/given.md")), "other-branch")
        document = self.doc.read_text()
        head = self.git("rev-parse", "HEAD")
        result = self.cli("alpha", "--plan", "docs/plans/given.md")
        self.assertEqual(result.returncode, 2, (result.stdout, result.stderr))
        self.assertIn("Branch is 'other-branch'; expected 'alpha'", result.stderr)
        self.assertEqual((self.doc.read_text(), self.git("rev-parse", "HEAD"), self.servers_started()), (document, head, []))

    def test_an_existing_standby_config_uses_standby_mode(self) -> None:
        self.existing_config(unit_config.StandbyPlan(), "alpha-worktree")
        head = self.git("rev-parse", "HEAD")
        _ = self.successful("alpha", "--standby")
        self.assertEqual(self.git("rev-parse", "HEAD"), head)
        self.assertIn("added alpha (standby)", self.log.read_text())

    def test_another_units_worktree_refuses_before_launch(self) -> None:
        _ = self.prepare_restored_worktree("beta", self.unit_tree("alpha"))
        document = self.doc.read_text()
        head = self.git("rev-parse", "HEAD")
        result = self.cli("alpha", "--plan", "docs/plans/given.md")
        self.assertEqual(result.returncode, 2, (result.stdout, result.stderr))
        self.assertIn("already used by beta", result.stderr)
        self.assertEqual((self.doc.read_text(), self.git("rev-parse", "HEAD"), self.servers_started()), (document, head, []))

    def test_refuses_invalid_session_name_without_any_change(self) -> None:
        document = self.doc.read_text()
        head = self.git("rev-parse", "HEAD")
        result = self.cli("new director", "--plan", "docs/plans/given.md", "--resume", "62ccbd64-f22e-5647-b20e-7899aa39d766",
                          "--cwd", str(self.root / "prior-session"), "--config-dir", str(Path(self.env["HOME"]) / ".claude2"))
        self.assertEqual(result.returncode, 2, (result.stdout, result.stderr))
        self.assertEqual(len(result.stderr.strip().splitlines()), 1)
        self.assertIn("name must contain only letters", result.stderr)
        self.assert_no_launch_change(document, head)

    def test_berth_target_is_set_only_when_berth_config_exists(self) -> None:
        _ = self.successful("alpha", "--plan", "docs/plans/given.md")
        self.assertNotIn("cargoBerthTarget", self.git("config", "--local", "--list"))

    def test_berth_target_is_set_when_config_exists(self) -> None:
        berth = self.checkout / ".claude/config/berth.toml"
        _ = berth.parent.mkdir(parents=True)
        _ = berth.write_text("", encoding="utf-8")
        _ = self.successful("alpha", "--plan", "docs/plans/given.md")
        self.assertEqual(self.git("config", "branch.alpha.cargoBerthTarget"),
                         "build-followups")

    def test_brief_commits_stub_with_verbatim_words_and_approval_prompt(self) -> None:
        self.pin_launch_clock()
        words = "Investigate the slow build.\nKeep the user's exact wording."
        result = self.successful("alpha", "--brief", words)
        stub = self.checkout / "docs/plans/build-followups-alpha.md"
        self.assertTrue(stub.exists())
        content = stub.read_text()
        self.assertIn("# alpha", content)
        self.assertNotIn("Production:", content)
        self.assertIn("## Source", content)
        self.assertIn(words, content)
        self.assertIn(f"{LAUNCHED_AT:%Y-%m-%d %H:%M %Z}", content)
        self.assert_staff_folder("alpha", self.unit_tree("alpha"))
        self.assert_unit_config(self.unit_tree("alpha"), unit_config.PlanFile(Path("docs/plans/build-followups-alpha.md")))
        self.assertEqual(self.git("show", "--pretty=format:", "--name-only", "HEAD"), "docs/plans/build-followups-alpha.md")
        prompt = self.opening_prompt()
        self.assertIn("Write the full phased plan there", prompt)
        self.assertIn("wait for its approval before you run /unit:direct docs/plans/build-followups-alpha.md", prompt)
        self.assertIn("alpha started: herdr session attach agents, workspace build-followups, tab alpha", result.stdout)
        self.assert_director_flags("opus", "xhigh")

    def test_branch_takes_the_production_name_and_the_stub_sits_beside_the_production_doc(self) -> None:
        _ = self.git("checkout", "-b", "init/catalyst")
        self.doc = self.checkout / "docs/hana/tool-based-ui-production.md"
        _ = self.doc.parent.mkdir(parents=True)
        _ = self.doc.write_text(self.production_doc("init/catalyst"), encoding="utf-8")
        _ = self.git("add", "docs/hana/tool-based-ui-production.md")
        _ = self.git("commit", "-m", "production under another merge branch")
        self.production_name = "hana"
        _ = self.staff.record_production(self.production_name, self.doc)
        for unit, plan in (("lfo", "docs/hana/hana-lfo.md"), ("pulse_shape", "docs/hana/hana-pulse-shape.md")):
            with self.subTest(unit=unit):
                _ = self.successful(unit, "--brief", "Add the tool")
                worktree = self.unit_tree(unit)
                self.assert_staff_folder(unit, worktree)
                self.assert_unit_config(worktree, unit_config.PlanFile(Path(plan)))
                self.assertEqual(self.git("branch", "--show-current", cwd=worktree), unit)
                self.assertEqual(self.git("show", "--pretty=format:", "--name-only", "HEAD"), plan)
        self.assertFalse((self.checkout / "docs/plans/init").exists())
        self.assertEqual(self.git("branch", "--list", "init/catalyst-lfo"), "")

    def test_timeout_keeps_session_then_rerun_finishes_without_duplicate_steps(self) -> None:
        _ = (self.state / "ready").unlink()
        # Exercise a pending poll and deadline expiry without sleeping ten seconds.
        clock = RemoteControlDeadlineClock()
        with patch.object(add_unit, "time", clock):
            first = self.cli("alpha", "--plan", "docs/plans/given.md", "--timeout", "10")
        self.assertEqual(clock.sleeps, [0.5])
        self.assertEqual(first.returncode, 1, (first.stdout, first.stderr))
        self.assertIn("/remote-control did not become active", first.stderr)
        self.assertIn("(herdr agents:", first.stderr)
        self.assertEqual(first.stderr.count("anomaly: alpha: registry has no remote-control evidence\n"), 1)
        self.assertFalse(self.config.exists())
        self.assertFalse(self.log.exists())
        commit = self.git("rev-parse", "HEAD")
        _ = (self.state / "ready").touch()
        _ = self.successful("alpha", "--plan", "docs/plans/given.md")
        self.assertEqual(self.git("rev-parse", "HEAD"), commit)
        self.assert_staff_units("alpha")
        self.assertEqual(len(self.servers_started()), 1)
        # Adding a unit registers nothing: the showrunner's update timer already names the doc.
        self.assertFalse(self.config.exists())
        self.assertEqual(len(self.log.read_text().splitlines()), 1)

    def test_a_bound_claude_unit_requires_the_bridge_before_staff_admission(self) -> None:
        name = "i1716-00e4a339-5-bridge"
        _ = write_registry(self.agent_config, {"roles": {f"unit.{name}.model": "claude:opus:high"}})
        (self.state / "ready").unlink()
        before = self.staff.staff_file.read_bytes()
        with patch.object(add_unit, "time", RemoteControlDeadlineClock()):
            result = self.cli(name, "--standby", "--timeout", "10")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("/remote-control did not become active", result.stderr)
        self.assertEqual(self.staff.staff_file.read_bytes(), before)
        self.assertEqual([entry for entry in self.herdr_calls()
                          if entry[2:4] in (["pane", "send-text"], ["agent", "prompt"])], [])

    def test_refusals_change_no_repository_or_registry_state(self) -> None:
        cases: tuple[tuple[str, tuple[str, ...]], ...] = (
            ("no mode", ("alpha",)),
            ("two modes", ("alpha", "--plan", "docs/plans/given.md", "--brief", "words")),
            ("missing plan", ("alpha", "--plan", "docs/plans/missing.md")),
        )
        initial = self.doc.read_text()
        head = self.git("rev-parse", "HEAD")
        for label, arguments in cases:
            with self.subTest(label=label):
                result = self.cli(*arguments)
                self.assertEqual(result.returncode, 2, (result.stdout, result.stderr))
                self.assertEqual(len((result.stdout + result.stderr).strip().splitlines()), 1)
                self.assertEqual(self.doc.read_text(), initial)
                self.assertEqual(self.git("rev-parse", "HEAD"), head)
                self.assertFalse(self.config.exists())

    def test_refuses_missing_staff_log(self) -> None:
        path = Path(self.env["STAFF_FILE"])
        saved = cast(dict[str, object], json.loads(path.read_text()))
        rows = cast(list[dict[str, object]], saved["rows"])
        owner = next(row for row in rows if row["name"] == "build-followups")
        _ = owner.pop("showrunner_log")
        _ = path.write_text(json.dumps(saved))
        result = self.cli("alpha", "--plan", "docs/plans/given.md")
        self.assertEqual(result.returncode, 2, (result.stdout, result.stderr))
        self.assertFalse((self.unit_tree("alpha")).exists())
        self.assert_staff_units()

    def test_a_doc_without_a_user_zone_line_still_adds_a_unit(self) -> None:
        # The zone is the user's setting; a production doc no longer has to name one.
        original = self.doc.read_text()
        _ = self.doc.write_text(original.replace("- **User zone:** America/Los_Angeles — reports use PDT\n", ""))
        result = self.cli("alpha", "--plan", "docs/plans/given.md")
        self.assertEqual(result.returncode, 0, (result.stdout, result.stderr))
        self.assert_staff_folder("alpha", self.unit_tree("alpha"))

    def test_refuses_checkout_off_merge_branch(self) -> None:
        _ = self.git("checkout", "--detach")
        result = self.cli("alpha", "--plan", "docs/plans/given.md")
        self.assertEqual(result.returncode, 2, (result.stdout, result.stderr))
        self.assertIn("detached HEAD", result.stderr)
        self.assertFalse((self.unit_tree("alpha")).exists())
        self.assert_staff_units()

    def test_new_work_records_no_scheduled_prompt(self) -> None:
        _ = self.successful("alpha", "--plan", "docs/plans/given.md")

        # herdr records the typed opening prompt under script-prompts; no scheduled prompt is kept.
        self.assertFalse((self.pause_state / "scheduled-prompts").exists())

    def commit_brief_row(self) -> Path:
        stub = self.checkout / "docs/plans/build-followups-alpha.md"
        _ = stub.write_text(
            "# Alpha\n\n> **Production: build-followups** — unit `alpha`\n\n"
            + "## Source\n\nWrite a full plan.\n", encoding="utf-8")
        _ = self.git("add", "docs/plans/build-followups-alpha.md")
        _ = self.git("commit", "-m", "production(build-followups): add unit alpha (brief)")
        self.existing_config(unit_config.PlanFile(Path("docs/plans/build-followups-alpha.md")), "alpha-worktree")
        return stub

    def test_brief_row_records_plan_mode_on_its_stub_and_reuses_running_plan(self) -> None:
        stub = self.commit_brief_row()
        content = stub.read_bytes()
        head = self.git("rev-parse", "HEAD")

        _ = self.successful("alpha", "--plan", "docs/plans/build-followups-alpha.md")

        self.assertEqual(self.opening_prompt(), "/unit:direct docs/plans/build-followups-alpha.md")
        self.assertEqual(len(self.servers_started()), 1)
        self.assertEqual(stub.read_bytes(), content)
        plan_head = self.git("rev-parse", "HEAD")
        self.assertNotEqual(plan_head, head)
        self.assertEqual(self.git("log", "-1", "--format=%s"),
                         "production(build-followups): add unit alpha (plan)")
        self.assertEqual(self.git("rev-parse", "HEAD^{tree}"), self.git("rev-parse", f"{head}^{{tree}}"))
        self.assertIn("added alpha (plan)", self.log.read_text())
        prompts = [row for row in self.herdr_calls() if row[2:4] == ["agent", "prompt"]]
        marked = unit_lookup.LabeledSession("alpha",
            unit_lookup.LiveClaude("alpha", "plan-session-id", "/fixture/socket", 4242),
            HerdrPlace("plan-host", "w1:p1"), identity=unit_lookup.LiveSession(unit_membership("build-followups", "alpha").current_session))

        with patch.object(add_unit, "launched_unit", return_value=add_unit.LabeledSessionFound(marked)), \
                patch.object(add_unit, "wait_for_remote_control", return_value=marked):
            retry = self.successful("alpha", "--plan", "docs/plans/build-followups-alpha.md")

        self.assertNotIn("runs its brief", retry.stderr)
        self.assertEqual(self.git("rev-parse", "HEAD"), plan_head)
        self.assertEqual(stub.read_bytes(), content)
        self.assertEqual(len(self.servers_started()), 1)
        self.assertEqual([row for row in self.herdr_calls() if row[2:4] == ["agent", "prompt"]], prompts)

    def test_brief_row_uses_new_plan(self) -> None:
        stub = self.commit_brief_row()
        content = stub.read_bytes()
        head = self.git("rev-parse", "HEAD")

        _ = self.successful("alpha", "--plan", "docs/plans/given.md")

        self.assertEqual(self.opening_prompt(), "/unit:direct docs/plans/given.md")
        self.assertEqual(len(self.servers_started()), 1)
        self.assertNotEqual(self.git("rev-parse", "HEAD"), head)
        self.assertEqual((self.unit_tree("alpha") / "docs/plans/given.md").read_bytes(), self.plan.read_bytes())
        self.assertEqual(stub.read_bytes(), content)
        self.assertIn("added alpha (plan)", self.log.read_text())

    def test_running_brief_refuses_plan_mode_before_any_write(self) -> None:
        stub = self.commit_brief_row()
        worktree = self.unit_tree("alpha")
        owner = unit_membership("build-followups", "alpha")
        owner = staff.update_current_session(owner.current_session,
            staff.native_id("62ccbd64-f22e-5647-b20e-7899aa39d766"))
        owner = staff.set_worktree(owner.id, staff.PresentWorktree("natedev", worktree), expected=owner.worktree)
        marker = worktree / "in-progress.txt"
        _ = marker.write_text("Work from the brief.\n", encoding="utf-8")
        _ = self.log.write_text("The brief is still running.\n", encoding="utf-8")
        repository = self.repository_state()
        history = self.git("log", "--format=%H:%s", "build-followups")
        worktree_status = self.git("status", "--porcelain", cwd=worktree)
        saved = {path: path.read_bytes() for path in (
            self.doc, self.log, stub, self.plan, marker,
            worktree / "docs/plans/build-followups-production.md",
            worktree / "docs/plans/build-followups-alpha.md",
        )}
        marked = unit_lookup.LabeledSession("alpha",
            unit_lookup.LiveClaude("alpha", owner.current_session, "/fixture/socket", 4242),
            HerdrPlace("brief-host", "w1:p1"), identity=unit_lookup.LiveSession(owner.current_session))

        launches = ((), ("--resume", "62ccbd64-f22e-5647-b20e-7899aa39d766", "--cwd", str(worktree)))
        for plan in ("docs/plans/given.md", "docs/plans/build-followups-alpha.md"):
            for flags in launches:
                with self.subTest(plan=plan, flags=flags):
                    with patch.object(add_unit, "launched_unit", return_value=add_unit.LabeledSessionFound(marked)), \
                            patch.object(sessions, "session_liveness", return_value=sessions.SessionNotLive()), \
                            patch.object(add_unit, "wait_for_remote_control", return_value=marked) as waited:
                        result = self.cli("alpha", "--plan", plan, *flags)

                    self.assertEqual(result.returncode, 2, (result.stdout, result.stderr))
                    self.assertIn("unit alpha runs its brief in session brief-host; end that session, then run",
                                  result.stderr)
                    self.assertIn(f"--plan {plan}", result.stderr)
                    self.assertEqual(self.repository_state(), repository)
                    self.assertEqual(self.git("log", "--format=%H:%s", "build-followups"), history)
                    self.assertEqual(self.git("status", "--porcelain", cwd=worktree), worktree_status)
                    self.assertEqual({path: path.read_bytes() for path in saved}, saved)
                    self.assertEqual(self.servers_started(), [])
                    self.assertFalse(any(row[2:4] == ["agent", "prompt"] for row in self.herdr_calls()))
                    waited.assert_not_called()

    def test_brief_row_resume_with_missing_replacement_plan_refuses_before_any_write(self) -> None:
        stub = self.commit_brief_row()
        worktree = self.unit_tree("alpha")
        marker = worktree / "in-progress.txt"
        _ = marker.write_text("Keep the brief work.\n", encoding="utf-8")
        _ = self.log.write_text("The brief is stopped.\n", encoding="utf-8")
        repository = self.repository_state()
        history = self.git("log", "--format=%H:%s", "build-followups")
        worktree_status = self.git("status", "--porcelain", cwd=worktree)
        saved = {path: path.read_bytes() for path in (
            self.doc, self.log, stub, self.plan, marker,
            worktree / "docs/plans/build-followups-production.md",
            worktree / "docs/plans/build-followups-alpha.md",
        )}

        with patch.object(add_unit, "launched_unit", return_value=add_unit.NoLabeledSession()), \
                patch.object(sessions, "session_liveness", return_value=sessions.SessionNotLive()):
            result = self.cli("alpha", "--plan", "docs/plans/missing.md", "--resume", "62ccbd64-f22e-5647-b20e-7899aa39d766",
                              "--cwd", str(worktree))

        self.assertEqual(result.returncode, 2, (result.stdout, result.stderr))
        self.assertIn("plan docs/plans/missing.md is missing on build-followups",
                      result.stderr)
        self.assertEqual(self.repository_state(), repository)
        self.assertEqual(self.git("log", "--format=%H:%s", "build-followups"), history)
        self.assertEqual(self.git("status", "--porcelain", cwd=worktree), worktree_status)
        self.assertEqual({path: path.read_bytes() for path in saved}, saved)
        self.assertFalse((worktree / "docs/plans/missing.md").exists())
        self.assertEqual(self.servers_started(), [])
        self.assertFalse(any(row[2:4] == ["agent", "prompt"] for row in self.herdr_calls()))

    def test_brief_source_without_add_subject_uses_late_plan_in_existing_worktree(self) -> None:
        stub = self.commit_brief_row()
        _ = self.git("commit", "--amend", "-m", "prepare a brief unit")
        worktree = self.unit_tree("alpha")
        unit_tip = self.git("rev-parse", "HEAD", cwd=worktree)
        marker = worktree / "in-progress.txt"
        _ = marker.write_text("Keep the unit's work.\n", encoding="utf-8")
        plan_path = "docs/plans/approved-later.md"
        late_plan = self.checkout / plan_path
        _ = late_plan.write_text(
            "# Approved plan\n\n> **Production: build-followups** — unit `alpha`\n\n"
            + "## Phases\n\n1. Finish the unit.\n", encoding="utf-8")
        _ = self.git("add", plan_path)
        _ = self.git("commit", "-m", "approve the full plan")
        content = stub.read_bytes()
        self.assertFalse((worktree / plan_path).exists())

        _ = self.successful("alpha", "--plan", plan_path)

        self.assertEqual(self.opening_prompt(), f"/unit:direct {plan_path}")
        self.assertEqual(len(self.servers_started()), 1)
        self.assert_unit_config(worktree, unit_config.PlanFile(Path(plan_path)))
        self.assertEqual((worktree / plan_path).read_bytes(), late_plan.read_bytes())
        self.assertEqual(self.git("rev-parse", "HEAD", cwd=worktree), unit_tip)
        self.assertEqual(marker.read_text(), "Keep the unit's work.\n")
        self.assertEqual(stub.read_bytes(), content)

    def test_standby_row_refuses_plan_mode_with_the_mode_and_command(self) -> None:
        self.existing_config(unit_config.StandbyPlan(), "alpha-worktree")
        original = self.doc.read_text()
        head = self.git("rev-parse", "HEAD")

        result = self.cli("alpha", "--plan", "docs/plans/given.md")

        self.assertEqual(result.returncode, 2, (result.stdout, result.stderr))
        self.assertIn("unit alpha was added in standby mode; plan mode cannot reuse its row", result.stderr)
        self.assertIn("--standby", result.stderr)
        self.assertNotIn("already taken", result.stderr)
        self.assertEqual((self.doc.read_text(), self.git("rev-parse", "HEAD"), self.servers_started()), (original, head, []))

    def test_kebab_alias_refuses_existing_branch_and_worktree_row(self) -> None:
        _ = self.successful("mul_add", "--plan", "docs/plans/given.md")
        original = self.doc.read_text()
        head = self.git("rev-parse", "HEAD")
        result = self.cli("mul-add", "--plan", "docs/plans/given.md")
        self.assertEqual(result.returncode, 2, (result.stdout, result.stderr))
        self.assertEqual(self.doc.read_text(), original)
        self.assert_staff_units("mul_add")
        self.assertEqual(self.git("rev-parse", "HEAD"), head)

    def test_existing_local_or_origin_branch_refuses_before_any_write(self) -> None:
        for location in ("local", "origin"):
            with self.subTest(location=location):
                branch = "alpha"
                if location == "local":
                    _ = self.git("branch", branch)
                else:
                    _ = self.git("branch", "-D", branch)
                    _ = self.git("push", "origin", f"HEAD:refs/heads/{branch}")
                original = self.doc.read_text()
                head = self.git("rev-parse", "HEAD")
                result = self.cli("alpha", "--brief", "Write a plan")
                self.assertEqual(result.returncode, 2, (result.stdout, result.stderr))
                self.assertEqual(self.doc.read_text(), original)
                self.assertEqual(self.git("rev-parse", "HEAD"), head)
                self.assertFalse((self.checkout / "docs/plans/build-followups-alpha.md").exists())

    def test_occupied_worktree_refuses_before_row_commit_or_stub(self) -> None:
        occupied = self.unit_tree("alpha")
        occupied.mkdir(parents=True)
        _ = (occupied / "marker").write_text("keep", encoding="utf-8")
        original = self.doc.read_text()
        head = self.git("rev-parse", "HEAD")
        result = self.cli("alpha", "--brief", "Write a plan")
        self.assertEqual(result.returncode, 2, (result.stdout, result.stderr))
        self.assertEqual(self.doc.read_text(), original)
        self.assertEqual(self.git("rev-parse", "HEAD"), head)
        self.assertEqual((occupied / "marker").read_text(), "keep")
        self.assertFalse((self.checkout / "docs/plans/build-followups-alpha.md").exists())

    def test_unrelated_repository_on_expected_branch_refuses_before_commit(self) -> None:
        occupied = self.unit_tree("alpha")
        occupied.mkdir(parents=True)
        _ = self.git("init", "-b", "alpha", cwd=occupied)
        original = self.doc.read_text()
        head = self.git("rev-parse", "HEAD")
        result = self.cli("alpha", "--plan", "docs/plans/given.md")
        self.assertEqual(result.returncode, 2, (result.stdout, result.stderr))
        self.assertEqual(self.doc.read_text(), original)
        self.assertEqual(self.git("rev-parse", "HEAD"), head)

    def test_another_live_session_leaves_the_launch_alone(self) -> None:
        self.herdr_overrides["--session default session list --json"] = CommandResponse(code=0, stdout=json.dumps(
            herdr.SessionListResult(sessions=[herdr.SessionEntry(name="alpha2", running=True, default=False,
                session_dir="/fixture", socket_path="/fixture/socket")])))
        self.herdr_overrides["--session alpha2 pane list"] = CommandResponse(
            code=0, stdout=json.dumps({"result": {"panes": []}}))
        _ = self.successful("alpha", "--plan", "docs/plans/given.md")
        self.assertEqual(len(self.servers_started()), 1)

    def test_remote_control_timeout_names_the_unit_and_place(self) -> None:
        request = add_unit.UnitLaunch(
            production=read_production(self.production_name), identity=add_unit.UnitIdentity("alpha", "alpha"),
            branch="alpha-worktree", worktree=self.unit_tree("alpha"), plan=add_unit.Standby(),
            port=add_unit.OmittedCell(), session=add_unit.NewSession(), timeout=0,
        )
        marked = unit_lookup.LabeledSession("alpha", unit_lookup.ClaudeNotRunning(),
            HerdrPlace("native", "w1:p1"), identity=unit_lookup.LiveSession(fixture_runtime_id("remote-control-alpha")))
        errors = io.StringIO()
        with patch.object(add_unit, "launched_unit", return_value=add_unit.LabeledSessionFound(marked)), redirect_stderr(errors):
            with self.assertRaises(RuntimeError) as caught:
                _ = add_unit.wait_for_remote_control(request)
        self.assertEqual(str(caught.exception), "alpha (herdr native:w1:p1): /remote-control did not become active")
        self.assertEqual(errors.getvalue(), "anomaly: alpha: registry has no remote-control evidence\n")

    def test_remote_control_reads_the_session_registry(self) -> None:
        request = add_unit.UnitLaunch(
            production=read_production(self.production_name), identity=add_unit.UnitIdentity("alpha", "alpha"),
            branch="alpha-worktree", worktree=self.unit_tree("alpha"), plan=add_unit.Standby(),
            port=add_unit.OmittedCell(), session=add_unit.NewSession(), timeout=0,
        )
        registry = self.root / "registry"
        registry.mkdir()
        place = HerdrPlace("native", "w1:p1")
        live = unit_lookup.LiveClaude("alpha", "62ccbd64-f22e-5647-b20e-7899aa39d766", "/socket", 4242)
        identity = unit_lookup.LiveSession(live.session_id)
        starting = unit_lookup.LabeledSession("alpha", unit_lookup.ClaudeNotRunning(), place, identity=identity)
        marked = unit_lookup.LabeledSession("alpha", live, place, identity=identity)
        cases: tuple[tuple[str, dict[str, str], bool], ...] = (
            ("bridged", {"bridgeSessionId": "session_bridge"}, True),
            ("no bridge", {}, False),
            ("empty bridge", {"bridgeSessionId": ""}, False),
            ("another session's record", {"sessionId": "session-other", "bridgeSessionId": "session_bridge"}, False))
        for label, extra, active in cases:
            with self.subTest(label):
                _ = (registry / "4242.json").write_text(json.dumps({
                    "pid": 4242, "sessionId": "62ccbd64-f22e-5647-b20e-7899aa39d766", "name": "alpha", "messagingSocketPath": "/socket",
                    "updatedAt": 1, **extra}))
                # The first lookup finds the native identity before the record names the live Claude.
                with patch.dict(os.environ, {"NOTIFIER_SESSIONS_DIR": str(registry)}), \
                        patch.object(add_unit, "launched_unit", side_effect=[
                            add_unit.LabeledSessionFound(starting), add_unit.LabeledSessionFound(marked)]), \
                        redirect_stderr(errors := io.StringIO()):
                    if active:
                        self.assertEqual(add_unit.wait_for_remote_control(request), marked)
                        self.assertEqual(errors.getvalue(), "")
                    else:
                        with self.assertRaisesRegex(RuntimeError, "did not become active$"):
                            _ = add_unit.wait_for_remote_control(request)
                        self.assertEqual(errors.getvalue(), "anomaly: alpha: registry has no remote-control evidence\n")

    def test_underscore_name_and_checkout_without_trunk_suffix(self) -> None:
        document_before = self.doc.read_bytes()
        renamed = self.root / "project"
        _ = self.checkout.rename(renamed)
        self.checkout = renamed
        self.configure_main_checkout(renamed)
        self.doc = renamed / "docs/plans/build-followups-production.md"
        self.plan = renamed / "docs/plans/given.md"
        _ = (Path(self.env["HOME"]) / ".claude2/.claude.json").write_text(json.dumps({
            "oauthAccount": {"emailAddress": "owner@example.com"},
            "projects": self.trusted_projects()}), encoding="utf-8")
        _ = self.staff.record_production("build-followups", self.doc)
        _ = self.successful("mul_add", "--plan", "docs/plans/given.md")
        self.assertEqual(self.doc.read_bytes(), document_before)
        self.assert_staff_folder("mul_add", self.unit_tree("mul_add"))
        self.assertEqual(self.git("rev-parse", "--abbrev-ref", "HEAD",
                                  cwd=self.unit_tree("mul_add")), "mul_add")


if __name__ == "__main__":
    _ = unittest.main()
