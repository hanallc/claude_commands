"""Exercise set-model with fixture registries, hosts and panes."""

from __future__ import annotations

import io
import json
import math
import os
import shlex
import subprocess
import tempfile
import time
import unittest
from collections.abc import Callable, Generator
from contextlib import ExitStack, contextmanager, nullcontext, redirect_stderr, redirect_stdout
from dataclasses import dataclass, replace
from datetime import datetime, timedelta, timezone
from functools import partial
from pathlib import Path
from textwrap import wrap
from types import SimpleNamespace
from typing import ClassVar, cast, override
from unittest.mock import patch
from uuid import uuid4

from scripts.accounts import accounts, moves, next_moves, pane_moves, role_map, test_accounts, unit_watchdog, worker_names
from scripts.accounts.test_role_map import set_fixture_test_route as set_fixture_test_route
from scripts.backup import state_backup, state_backup_peer
from scripts.agents import member_launch, pane_record, remote, restart, set_model, shutdown, stop_resume, test_stop_resume, worker_lifecycle
from scripts.agents.profile_switch_journal import settings_from_profile
from scripts.agents.stop_results import shutdown_state_root
from scripts.herdr import pane_reader, herdr, herdr_types, worker_panes
from scripts.lib import conf_fixture, models_registry, nix_env, registry_rows, session_footer
from scripts.lib.fixture_test_support import set_up_fixture
from scripts.lib.groups_file_test_support import checked_groups_file, fixture_groups_file
from scripts.lib.test_models_registry import claude_catalog_environment, write_registry
from scripts.lint import memory_test_support
from scripts.message import codex_daemon, process_identity, sessions
from scripts.production import session_staff, staff, unit_lookup
from scripts.production.staff_test_support import LIVE_DIRECTOR_KINDS, fixture_member, fixture_runtime_id
from scripts.herdr.missing_binary import MISSING_HERDR_BIN
from scripts.review_links.accounts_move_test_support import program_move, save_program_move
from scripts.statusline import codex_footer
from scripts.whoami import note_file

REGISTRY = """[roles]
producer=claude:fable:high
unit=claude:opus:medium
showrunner=claude:opus:medium
worker=codex:gpt-6.1-sol:medium
designer=codex:astra:medium
design_reviewer=codex:astra:medium
[code_mode]
unit=false
showrunner=false
[codex.agents]
gpt-6.1-sol=medium,high
gpt-6.2-sol=medium,high
gpt-6-astra=medium,high
gpt-6.2-astra=medium,high
[codex.families]
sol=gpt-6.1-sol
astra=gpt-6-astra
[claude.agents]
opus=medium,high
fable=medium,high
[claude.families]
opus=opus
fable=fable
"""
OPUS_ID = "claude-opus-5-5"
OPUS_COMMAND = f"/model {OPUS_ID}"
DAEMON = codex_daemon.CodexDaemon(Path("/fixture"), Path("/fixture/control.sock"))
PROFILE_FIXTURE = "i1716-00e4a339-3-"
MOVE_FIXTURE = "i1716-00e4a339-l2487-"


def codex_settings_record(thread: str, model: str, effort: str) -> str:
    return json.dumps({
        "timestamp": "2026-11-19T20:30:00.000Z",
        "type": "event_msg",
        "payload": {
            "type": "thread_settings_applied",
            "thread_id": thread,
            "thread_settings": {"model": model, "reasoning_effort": effort},
        },
    }) + "\n"


@dataclass
class FakePane:
    family: str
    history: str
    draft: str = ""
    refuses: bool = False
    status: str = ""
    model: str = ""
    selected_model: str = ""
    agent_status: herdr.AgentStatus = herdr.AgentStatus.IDLE
    marker: str = "›"
    codex_rollout: Path = Path()
    codex_records: tuple[str, ...] = ()
    final_status: str | None = None
    conversation: str = ""
    next_conversation: str = ""
    account_home: Path | None = None
    scrolled_up: bool = False

    def screen(self) -> str:
        if self.family == "codex":
            composer = f"  {self.marker} {self.draft}"
        else:
            composer = f"────────\n❯ {self.draft}\n────────"
        return f"{self.history}\n{composer}\n\n  {self.status}"

    def append_codex_records(self, *records: str) -> None:
        if not records:
            return
        self.codex_rollout.parent.mkdir(parents=True, exist_ok=True)
        with self.codex_rollout.open("a") as stream:
            stream.writelines(records)


class FakeHerdr(herdr.Herdr):
    fixtures: ClassVar[dict[str, FakePane]] = {}
    calls: ClassVar[list[tuple[str, ...]]] = []

    def __init__(self, session: str) -> None:
        assert session == "fixture"
        super().__init__(session)

    @override
    def pane_row(self, pane: str) -> pane_reader.PaneIdentity:
        assert pane in self.fixtures
        return {"pane_id": pane, "workspace_id": "fixture", "terminal_id": f"terminal-{pane}",
                "session_id": f"native-{pane}"}

    @override
    def result(self, *arguments: str, deadline: float = math.inf) -> dict[str, object]:
        del deadline
        match arguments:
            case ["pane", "list"]:
                return {"panes": [self.pane_row(pane) for pane in self.fixtures]}
            case ["agent", "get", pane]:
                return {"agent": {"agent_status": self.fixtures[pane].agent_status, "interactive_ready": True}}
            case _:
                raise AssertionError(arguments)

    @override
    def run(self, *arguments: str, deadline: float = math.inf) -> str:
        del deadline
        match arguments:
            case ["pane", "read", pane, "--source", "visible", "--format", "ansi"]:
                fixture = self.fixtures[pane]
                return "Earlier output" if fixture.scrolled_up else fixture.screen()
            case ["pane", "read", pane, *_]:
                return self.fixtures[pane].screen()
            case ["agent", "prompt", pane, text]:
                self.submit(pane, text)
                return ""
            case _:
                raise AssertionError(arguments)

    def submit(self, pane: str, text: str) -> None:
        fixture = self.fixtures[pane]
        assert not fixture.draft
        self.calls.append((pane, f"native-{pane}", text))
        fixture.conversation = fixture.next_conversation
        if fixture.family == "claude":
            fixture.history += f"\n❯ {text}"
        else:
            fixture.append_codex_records(*fixture.codex_records)
            if not fixture.refuses:
                _, model, *options = text.split()
                effort = options[0].removeprefix("--reasoning=") if options else "medium"
                fixture.append_codex_records(codex_settings_record(f"native-{pane}", model, effort))
                fixture.status = f"{model} {effort}" if fixture.final_status is None else fixture.final_status
            return
        if fixture.refuses:
            return
        match text.split():
            case ["/model", model]:
                fixture.model = fixture.selected_model or model.removeprefix("claude-").replace("-", " ", 1).replace("-", ".").title()
                fixture.status = f"{fixture.model} medium"
            case ["/effort", "auto"]:
                fixture.history += "\n⎿ Effort level set to auto"
                fixture.status = f"{fixture.model} medium"
            case ["/effort", effort]:
                fixture.status = f"{fixture.model} {effort}" if fixture.final_status is None else fixture.final_status
            case _:
                raise AssertionError(text)


def absent_peer(arguments: list[str], *, limit: remote.RemoteCallLimit) -> tuple[int, str]:
    assert limit == remote.STANDARD_TIME_LIMIT
    assert arguments[:2] == [set_model.LOCAL_COMMAND, "observe"]
    return 0, json.dumps({identity: ["absent", ""] for identity in arguments[2::2]})


def set_up_pane_move(test: unittest.TestCase, template: Path, *, test_roles: bool = True) -> test_accounts.PaneWorkerMoveTests:
    """Give the shared pane fixture private settings."""
    test_stop_resume.profile_switch_configuration().copy_to(template)
    with (template / "accounts.conf").open("a") as settings:
        _ = settings.write("# whole: 1..\ntranscript_chunk_bytes=65536\n")

    def copy_private_accounts(_source: Path, destination: Path) -> Path:
        return memory_test_support.copy_config_file_fixture(template / "accounts.conf", destination)

    with (patch.object(memory_test_support, "_CONFIG_ROOT", template),
          patch.object(test_accounts, "copy_config_file_fixture", side_effect=copy_private_accounts)):
        fixture = set_up_fixture(test.addCleanup, test_accounts.PaneWorkerMoveTests(test_roles=test_roles))
    if test_roles:
        set_fixture_test_route(fixture.root / "home", claude="claude9", codex="codex9")
    return fixture


class SetModelTests(unittest.TestCase):
    root: Path = Path()
    registry: Path = Path()

    @override
    def setUp(self) -> None:
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.registry = self.root / "config/models.conf"
        self.registry.parent.mkdir()
        _ = self.registry.write_text(REGISTRY)
        self.write_cache()
        self.write_catalog(self.root, OPUS_ID)
        binary = self.root / "claude"
        _ = binary.write_text("#!/bin/sh\nif [ \"$1\" = --version ]; then printf '%s\\n' '2.1.319'; fi\n")
        binary.chmod(0o700)
        _ = (self.root / "codex.toml").write_text('model = "gpt-6.2-sol"\n')
        (self.root / "last_success").touch()
        config = self.root / "config"
        _ = (config / "machines.conf").write_text(conf_fixture.TEST_CONFIG_DEFAULTS["machines.conf"])
        _ = (config / "script_prompts.conf").write_text("# whole: 1..\nmax_records=4096\n")
        _ = (config / "set_model.conf").write_text(
            "default_effort=high\n"
            + "# range: 0..10\nscreen_wait_seconds=0\n"
            + "# range: 0.1..120\npane_timeout_seconds=30\n")
        _ = (config / "cli.conf").write_text("interactive.family=codex\ninteractive.codex.model=sol:high\n")
        _ = cast(object, self.enterContext(patch.dict(os.environ, {
            "MODELS_CONFIG_PUBLISH": "0", "MODELS_CONFIG_TIER_ONLY": "0",
            "MODELS_CONFIG_FILE": str(self.registry),
            "CODEX_MODELS_CACHE_FILE": str(self.root / "models-cache.json"),
            "CODEX_CONFIG_FILE": str(self.root / "codex.toml"),
            "CODEX_CATALOG_SYNC_STATE_FILE": str(self.root / "last_success"),
            "CLAUDE_CONFIG_DIR": str(self.root),
            "CONVERSATION_PAUSE_STATE_DIR": str(self.root / "evidence"),
            "HERDR_BIN": MISSING_HERDR_BIN, "CONF_DIR": str(config), "PATH": f"{self.root}{os.pathsep}{os.environ['PATH']}",
        })))
        FakeHerdr.fixtures = {}
        FakeHerdr.calls = []
        _ = self.enterContext(patch.object(herdr, "Herdr", FakeHerdr))
        _ = self.enterContext(patch.object(FakeHerdr, "native_pane_process", side_effect=self.native_pane_process))
        _ = self.enterContext(patch.object(codex_daemon, "read_daemons", return_value=[]))
        _ = self.enterContext(patch.object(remote, "other_machine", return_value="mac"))
        _ = self.enterContext(patch.object(remote, "run_remote", side_effect=absent_peer))
        _ = self.enterContext(patch.object(moves, "store_file", return_value=self.root / "moves.jsonl"))

    def pane_move_fixture(self, *, test_roles: bool = True) -> test_accounts.PaneWorkerMoveTests:
        fixture = set_up_pane_move(self, self.root / "move-templates", test_roles=test_roles)
        _ = (fixture.root / "conf/set_model.conf").write_bytes((self.registry.parent / "set_model.conf").read_bytes())
        return fixture

    def test_rename_moves_all_approved_rows_with_the_unit(self) -> None:
        fixture = self.pane_move_fixture(test_roles=False)
        _ = self.registry.write_text("""\
[roles]
unit=claude:opus:medium
unit.director=claude:opus:high, codex:sol:high

[compact_windows]
unit.director=300000

[service_tiers]
unit.director=flex
""")
        renamed = staff.rename(fixture.owner_id, "approved-rename")
        self.assertEqual(renamed.name, "approved-rename")
        self.assertEqual(registry_rows.values(self.registry.read_text()), {
            ("roles", "unit"): "claude:opus:medium",
            ("roles", "unit.approved-rename"): "claude:opus:high, codex:sol:high",
            ("compact_windows", "unit.approved-rename"): "300000",
            ("service_tiers", "unit.approved-rename"): "flex",
        })

    def native_pane_process(self, pane: str, kind: str, timeout: float, *,
                            pane_row: object = None) -> pane_reader.NativeAgentProcess:
        del timeout, pane_row
        fixture = FakeHerdr.fixtures[pane]
        assert fixture.family == kind
        identity = fixture.conversation or f"native-{pane}"
        home_key = "CODEX_HOME" if kind == "codex" else "CLAUDE_CONFIG_DIR"
        return pane_reader.NativeAgentProcess(pane_reader.EnvironmentThread(identity), "fixture-start",
                                        {home_key: str(fixture.account_home or self.root)})

    def write_catalog(self, directory: Path, opus: str) -> None:
        catalog = directory / "cache/model-catalog/fixture-cc.json"
        catalog.parent.mkdir(parents=True, exist_ok=True)
        _ = catalog.write_text(json.dumps({"fetchedAt": 1, "catalog": {"config": {
            "provider_alias_targets": {"opus": {"default": opus}, "fable": {"default": "claude-fable-5-2"}},
            "models": [{"id": opus}, {"id": "claude-fable-5-2"}],
        }}}))

    def write_cache(self, *extra: str) -> None:
        slugs = ("gpt-6.1-sol", "gpt-6.2-sol", "gpt-6-astra", "gpt-6.2-astra", *extra)
        _ = (self.root / "models-cache.json").write_text(json.dumps({"models": [
            {"slug": slug, "visibility": "list",
             "supported_reasoning_levels": [{"effort": effort} for effort in ("medium", "high", "xhigh")]}
            for slug in slugs
        ]}))

    def member(self, name: str, kind: staff.Kind = "producer") -> staff.StaffRow:
        return staff.StaffRow(staff.StaffId(f"staff-{name}"), staff.admission_kind(kind, name), name, staff.StaffRoot(),
                              worktree=staff.PresentWorktree("natedev", self.root),
                              home=staff.SessionHome(self.root), current_session=staff.StaffId(f"native-{name}"),
                              unit_type=staff.UnitDetails("direct") if kind == "unit" else staff.NotUnit())

    def row(self, name: str, observed: FakePane, kind: staff.Kind = "producer", *, member: staff.StaffRow | None = None
            ) -> tuple[staff.StaffRow, unit_lookup.LabeledSession]:
        row = self.member(name, kind) if member is None else member
        if observed.family == "codex":
            observed.codex_rollout = self.root / "sessions" / f"rollout-{row.current_session}.jsonl"
        FakeHerdr.fixtures[name] = observed
        pid = 10 + len(FakeHerdr.fixtures)
        claude = (unit_lookup.LiveClaude(name, row.current_session, "", pid)
                  if observed.family == "claude" else unit_lookup.ClaudeNotRunning())
        process = (session_staff.ObservedProcess(pid, "claude") if observed.family == "claude"
                   else session_staff.ProvedCodexPaneProcess(pid, "codex"))
        return row, unit_lookup.LabeledSession(
            name, claude, unit_lookup.Place("fixture", name), process, unit_lookup.LiveSession(row.current_session),
            generation=session_staff.ProvedProcessGeneration(pid, "fixture-start"))

    def invoke(self, *arguments: str, panes: tuple[tuple[staff.StaffRow, unit_lookup.LabeledSession], ...] = (),
               absent: tuple[staff.StaffRow, ...] = (),
               on_wait: Callable[[float], None] = lambda _: None) -> tuple[int, str, str]:
        record = staff.StaffSnapshot((*absent, *(row for row, _ in panes)))
        observations = session_staff.SessionLabelObservations(tuple(pane for _, pane in panes))
        out, err = io.StringIO(), io.StringIO()
        active_deadline = -math.inf
        elapsed = 0.0

        def monotonic() -> float:
            nonlocal active_deadline, elapsed
            deadline = worker_lifecycle.effective_deadline()
            if deadline != active_deadline:
                active_deadline = deadline
                elapsed = 0.0
            return time.monotonic() + elapsed

        def sleep(seconds: float) -> None:
            nonlocal elapsed
            elapsed += seconds
            on_wait(seconds)

        with (staff.supplied_snapshot(record),
              patch.object(unit_lookup, "observed_session_labels", return_value=observations),
              patch.object(set_model, "time", SimpleNamespace(monotonic=monotonic, sleep=sleep)),
              redirect_stdout(out), redirect_stderr(err)):
            code = shutdown.main([set_model.COMMAND, *arguments])
        return code, out.getvalue(), err.getvalue()

    def assert_panes(self, result: tuple[int, str, str], expected_code: int, expected_output: str) -> None:
        code, out, err = result
        self.assertEqual((code, out), (expected_code, expected_output))
        self.assertEqual(err.removeprefix("role default: saved locally\nrole default: publication disabled\n"), "")

    def saved_profile(self) -> str:
        return models_registry.parse_registry(self.registry.read_text())["roles"]["producer"]

    def test_each_harness_verifies_the_selected_model_in_idle_and_working_panes(self) -> None:
        for family, model, initial, commands in (
            ("claude", "opus", "Fable 5.2 high", (OPUS_COMMAND, "/effort high")),
            ("codex", "sol", "gpt-6.1-sol medium", ("/model gpt-6.2-sol --reasoning=high",)),
            ("codex", "astra", "gpt-6-astra medium", ("/model gpt-6.2-astra --reasoning=high",)),
        ):
            for status in (herdr.AgentStatus.IDLE, herdr.AgentStatus.WORKING):
                with self.subTest(model=model, status=status):
                    _ = self.registry.write_text(REGISTRY)
                    FakeHerdr.calls.clear()
                    fixture = FakePane(family, "Fixture history", status=initial, agent_status=status)
                    pane = self.row("brain", fixture)
                    with patch.object(models_registry, "save_registry", wraps=models_registry.save_registry) as writer:
                        for _ in range(2):
                            self.assert_panes(self.invoke("producers", model, "high", panes=(pane,)), 0, "100 percent\n")
                        writer.assert_called_once()
                    dormant = ", claude:fable:high" if family == "codex" else ""
                    self.assertEqual(self.saved_profile(), f"{family}:{model}:high{dormant}")
                    submitted = commands if family == "claude" else commands * 2
                    self.assertEqual(FakeHerdr.calls, [("brain", "native-brain", command) for command in submitted])

    def test_f001_preserves_unsent_text(self) -> None:
        command = "/model gpt-6.2-sol --reasoning=high"
        for draft in (command, " "):
            with self.subTest(draft=draft):
                fixture = FakePane("codex", "Fixture history", draft=draft)
                pane = self.row("brain", fixture)
                self.assert_panes(self.invoke("producers", "sol", panes=(pane,)), 1, "brain: has unsent text\n")
                self.assertEqual(fixture.draft, draft)
                self.assertEqual(FakeHerdr.calls, [])

    def test_f012_and_f015_confirm_from_fresh_rollout_records(self) -> None:
        command = "/model gpt-6.2-sol --reasoning=high"
        match = codex_settings_record("native-brain", "gpt-6.2-sol", "high")
        conflict = codex_settings_record("native-brain", "gpt-6.2-sol", "medium")
        other = codex_settings_record("native-other", "gpt-6.2-sol", "high")
        mixed = json.dumps({
            "type": "event_msg",
            "payload": {"type": "user_message", "message": f"user text {command}"},
        }) + "\n"
        for name, before, after, problem in (
            ("fresh", (), (match,), ""),
            ("stale", (match,), (), "unconfirmed"),
            ("stale partial line", (match[:-1],), ("\n",), "unconfirmed"),
            ("wrong thread", (), (other,), "unconfirmed"),
            ("later conflict", (), (match, conflict), "unconfirmed"),
            ("partial last line", (), (match[:-1],), "unconfirmed"),
            ("partial conflict", (), (match, conflict[:-1]), "unconfirmed"),
            ("malformed complete line", (), (match, "{\n"), "unconfirmed: the Codex rollout has a malformed record"),
            ("missing rollout", (), (), "unconfirmed"),
            ("mixed input", (), (match, mixed), "input mixed with user text"),
        ):
            with self.subTest(name=name):
                FakeHerdr.calls.clear()
                fixture = FakePane("codex", "Fixture history", refuses=True, codex_records=after, status="gpt-6.2-sol high")
                pane = self.row("brain", fixture)
                fixture.codex_rollout.unlink(missing_ok=True)
                fixture.append_codex_records(*before)
                self.assert_panes(self.invoke("producers", "sol", panes=(pane,)),
                                  1 if problem else 0, f"brain: {problem}\n" if problem else "100 percent\n")
                self.assertEqual(FakeHerdr.calls, [("brain", "native-brain", command)])

    def test_f012_checks_for_user_input_after_the_first_settings_match(self) -> None:
        command = "/model gpt-6.2-sol --reasoning=high"
        for name, record, problem in (
            ("mixed", {
                "type": "event_msg",
                "payload": {"type": "user_message", "message": f"user text {command}"},
            }, "input mixed with user text"),
            ("text", {
                "type": "event_msg",
                "payload": {"type": "user_message", "message": "new user prompt"},
            }, "unconfirmed"),
            ("image", {
                "type": "response_item",
                "payload": {
                    "type": "message",
                    "role": "user",
                    "content": [{"type": "input_image", "image_url": "data:image/png;base64,abc"}],
                },
            }, "unconfirmed"),
        ):
            with self.subTest(prompt=name):
                fixture = FakePane("codex", "Fixture history")
                pane = self.row("brain", fixture)
                waits: list[float] = []

                def record_prompt(seconds: float) -> None:
                    waits.append(seconds)
                    if len(waits) == 1:
                        fixture.append_codex_records(json.dumps(record) + "\n")

                result = self.invoke("producers", "sol", panes=(pane,), on_wait=record_prompt)
                self.assert_panes(result, 1, f"brain: {problem}\n")
                self.assertEqual(waits, [herdr.PANE_POLL_SECONDS])

    def test_f017_does_not_wait_after_a_user_prompt(self) -> None:
        prompt = json.dumps({
            "type": "event_msg",
            "payload": {"type": "user_message", "message": "new user prompt"},
        }) + "\n"
        fixture = FakePane("codex", "Fixture history", codex_records=(prompt,))
        pane = self.row("brain", fixture)
        waits: list[float] = []

        result = self.invoke("producers", "sol", panes=(pane,), on_wait=waits.append)

        self.assert_panes(result, 1, "brain: unconfirmed\n")
        self.assertEqual(waits, [])

    def test_f012_rejects_settings_that_change_during_the_final_target_check(self) -> None:
        fixture = FakePane("codex", "Fixture history")
        pane = self.row("brain", fixture)
        check_target = FakeHerdr.check_command_target

        def record_conflict(client: FakeHerdr, pane: str, terminal: str, *, target: str, codex: bool) -> None:
            check_target(client, pane, terminal, target=target, codex=codex)
            if FakeHerdr.calls:
                fixture.append_codex_records(codex_settings_record(target, "gpt-6.2-sol", "medium"))

        with patch.object(FakeHerdr, "check_command_target", record_conflict):
            self.assert_panes(self.invoke("producers", "sol", panes=(pane,)), 1, "brain: unconfirmed\n")

    def test_f015_ignores_screen_confirmation(self) -> None:
        receipt = "• Model changed to gpt-6.2-sol high for this session only"
        fixture = FakePane("codex", f"Fixture history\n{receipt}", refuses=True, status="gpt-6.2-sol high")
        pane = self.row("brain", fixture)
        self.assert_panes(self.invoke("producers", "sol", panes=(pane,)), 1, "brain: unconfirmed\n")
        self.assertEqual(FakeHerdr.calls, [("brain", "native-brain", "/model gpt-6.2-sol --reasoning=high")])

    def test_account_preview_proves_the_codex_profile_without_a_shown_model(self) -> None:
        pane = "i1716-pilot-director"
        identity = f"native-{pane}"
        fixture = FakePane("codex", "• ready")
        unit = replace(self.member(pane, "unit"), ownership=staff.RecordedOwnership(1, "codex", remote.local_machine()))
        observation = self.row(pane, fixture, member=unit)
        _ = (self.root / "models_cache.json").write_text(json.dumps({"models": [
            {"slug": "gpt-6.2-sol", "display_name": "GPT-6.2 Sol"},
        ]}))
        fields = {"assignment": "i1716-pilot-director unit for i1716-pilot-showrunner",
                  "role": "unit-director", "branch": "i1716-pilot-director-worktree"}
        snapshot: dict[str, object] = {"thread": {"id": identity,
            "workspace": {"cwd": str(Path.home() / "worktrees/claude/i1716-pilot-director/worktree")},
            "model": {"display_name": "GPT-6.2 Sol", "reasoning_level": "high"}}}

        payload = codex_footer.footer_payload(snapshot)
        rendered = subprocess.run(
            ["jq", "-r", "--arg", "pwd", payload["cwd"],
             "--arg", "account", "codex2", *(argument for name, value in fields.items() for argument in ("--arg", name, value)),
             "-f", str(Path(codex_footer.__file__).with_name("statusline.jq"))],
            env={**os.environ, "TZ": "America/New_York"}, input=json.dumps(payload), capture_output=True, text=True, check=True,
        )
        lines = [line for row in rendered.stdout.rstrip("\n").split("\n") for line in wrap(codex_footer.SGR.sub("", row), 68)]
        self.assertGreater(len(lines), 3)
        fixture.status = "\n  ".join(lines[:3]) + "…\n  ← for agents · ? for shortcuts    ⚠ 1 warning · f2 to view"
        self.assertNotIn("GPT-6.2 Sol", fixture.status)
        started = process_identity.process_start(os.getpid())
        assert started is not None
        native = replace(self.native_pane_process(pane, "codex", 1), started=started)
        launch = herdr.ForegroundLaunch(native, 11, str(self.root),
                                       ["codex", "--model", "gpt-6-astra", "-c", "model_reasoning_effort=medium"])
        routes = role_map.RoleMap(role_map.StoredGroupSelections(), "codex2", test=role_map.TestAccounts(codex="codex1"))
        now = datetime.now(timezone.utc).isoformat()
        earlier = datetime(2000, 1, 1, tzinfo=timezone.utc).isoformat()
        header = {"timestamp": earlier, "type": "session_meta", "payload": {"id": identity}}
        old_turn = {"timestamp": earlier, "type": "turn_context", "payload": {"model": "gpt-6-astra", "effort": "medium"}}
        current_turn = {"timestamp": now, "type": "turn_context", "payload": {"model": "gpt-6.2-sol", "effort": "high"}}
        current_settings = cast(dict[str, object], json.loads(codex_settings_record(identity, "gpt-6.2-sol", "high")))
        settings_row = {**current_settings, "timestamp": now}
        fixture.codex_rollout.parent.mkdir()

        with (patch.object(FakeHerdr, "foreground_launch", return_value=launch),
              patch.object(FakeHerdr, "native_pane_process", return_value=native),
              patch.object(accounts, "check_profile_switch_account",
                           return_value=accounts.CodexWorkersAccount("codex1", self.root / ".codex1")),
              patch.object(accounts, "read_authoritative_role_map", return_value=routes),
              patch.object(accounts, "codex_home_label", return_value="codex2")):
            cut_footer = fixture.status
            for label, rows, status, proved in (
                ("settings", (settings_row,), cut_footer, True),
                ("turn", (current_turn,), cut_footer, True),
                ("stale", (), cut_footer, False),
                ("unmarked footer", (current_turn,), "long assignment", True),
                ("no footer", (current_turn,), "", True),
            ):
                with self.subTest(evidence=label):
                    fixture.status = status
                    _ = fixture.codex_rollout.write_text("".join(json.dumps(row) + "\n"
                        for row in (header, old_turn, *rows)))
                    code, output, error = self.invoke("units", "--member", unit.name, "--account", "codex1", "--dry-run",
                                                      panes=(observation,))
                    if proved:
                        self.assertEqual(code, 0, error)
                        preview = cast(set_model.ModelPreview, json.loads(output))
                        self.assertTrue(preview["account_verified"], preview["reason"])
                        self.assertEqual(preview["actual_profile"],
                                         {"family": "codex", "model": "gpt-6.2-sol", "effort": "high"})
                        self.assertEqual((preview.get("actual_account"), preview["account"]), ("codex2", "codex1"))
                    else:
                        self.assertEqual(code, 2, output + error)
                        self.assertIn("the Codex profile is unproved", error)
        self.assertEqual(FakeHerdr.calls, [])

    def test_codex_receipt_confirms_the_change_when_the_footer_shows_no_model(self) -> None:
        profile = {session_footer.ScreenModel("gpt-6.2-sol", "high")}
        for footer in ("long assignment | long folder…", "Status line unavailable", ""):
            pane = self.row("brain", FakePane("codex", "Fixture history", status="gpt-6.1-sol medium", final_status=footer))
            with (self.subTest(footer=footer),
                  patch.object(accounts, "codex_pane_models", return_value=profile) as model):
                self.assert_panes(self.invoke("producers", "sol", panes=(pane,)), 0, "100 percent\n")
                model.assert_called_once()

    def test_codex_receipt_requires_the_new_footer_before_the_pane_deadline(self) -> None:
        command_footer = FakeHerdr.command_footer
        mismatch = "the footer did not confirm the model and effort"
        for footer, read_reaches_deadline, problem in (
            ("gpt-6.1-sol high", False, mismatch),
            ("gpt-6.2-sol medium", False, mismatch),
            ("gpt-6.2-sol high", True, "unconfirmed"),
        ):
            with self.subTest(footer=footer, read_reaches_deadline=read_reaches_deadline):
                fixture = FakePane("codex", "Fixture history", agent_status=herdr.AgentStatus.WORKING,
                                   status="gpt-6.1-sol medium", final_status=footer)
                pane = self.row("brain", fixture)
                now = time.monotonic()

                def read_footer(client: FakeHerdr, pane_id: str, terminal: str, *, target: str,
                                codex: bool) -> tuple[str, ...]:
                    nonlocal now
                    if read_reaches_deadline:
                        now = worker_lifecycle.effective_deadline()
                        raise herdr_types.HerdrFailure("fixture footer read timed out")
                    return command_footer(client, pane_id, terminal, target=target, codex=codex)

                with (patch.object(FakeHerdr, "command_footer", read_footer),
                      patch.object(time, "monotonic", side_effect=lambda: now)):
                    self.assert_panes(self.invoke("producers", "sol", panes=(pane,)), 1, f"brain: {problem}\n")

    def test_f002_rejects_an_incorrect_claude_footer(self) -> None:
        for status in ("", "Fable 5.2 high", "Fable 5.2", "Opus 5.5 medium", "claude1 | Opus 5.5 h…"):
            with self.subTest(status=status):
                FakeHerdr.calls.clear()
                fixture = FakePane("claude", "Fixture history", status="Fable 5.2 medium", final_status=status,
                                   agent_status=herdr.AgentStatus.WORKING)
                pane = self.row("brain", fixture)
                self.assert_panes(self.invoke("producers", "opus", panes=(pane,)),
                                  1, "brain: the screen did not confirm the model and effort\n")
                self.assertEqual([call[-1] for call in FakeHerdr.calls], [OPUS_COMMAND, "/effort high"])

    def test_claude_confirms_working_pane_when_the_footer_changes(self) -> None:
        for scenario, scrolled, ellipsis, expected_code, expected_output in (
            ("live viewport", False, "", 0, "100 percent\n"),
            ("scrolled viewport", True, "", 0, "100 percent\n"),
            ("narrow viewport", False, "…", 0, "100 percent\n"),
            ("narrow scrolled viewport", True, " …", 0, "100 percent\n"),
            ("process check timed out", False, "", 1, "brain: the screen did not confirm the model and effort\n"),
        ):
            with self.subTest(scenario=scenario):
                FakeHerdr.calls.clear()
                fixture = FakePane("claude", "Fixture history", status="Fable 5.2 medium",
                                   agent_status=herdr.AgentStatus.WORKING, refuses=True)
                name = "fixture-footer" if ellipsis else "brain"
                pane = self.row(name, fixture)
                waited_for: list[str] = []
                now = time.monotonic()

                def update_footer(seconds: float) -> None:
                    del seconds
                    command = FakeHerdr.calls[-1][-1]
                    waited_for.append(command)
                    if command == "/effort high" and scrolled:
                        fixture.scrolled_up = True
                    if waited_for.count(command) == 2:
                        status = "Opus 5.5 medium" if command == OPUS_COMMAND else "Opus 5.5 high"
                        fixture.status = f"claude1 | {status}{ellipsis}" if ellipsis else status

                def check_process(pane_id: str, kind: str, timeout: float, *,
                                  pane_row: object = None) -> pane_reader.NativeAgentProcess:
                    nonlocal now
                    if scenario == "process check timed out" and fixture.status == "Opus 5.5 high":
                        now += timeout
                        self.assertEqual(now, worker_lifecycle.effective_deadline())
                        raise subprocess.TimeoutExpired(["herdr", "pane", "process-info"], timeout)
                    return self.native_pane_process(pane_id, kind, timeout, pane_row=pane_row)

                with (patch.object(FakeHerdr, "native_pane_process", side_effect=check_process),
                      patch.object(set_model, "_checks", return_value=set_model.ScreenChecks(0, 1)),
                      patch.object(time, "monotonic", side_effect=lambda: now)):
                    self.assert_panes(self.invoke("producers", "opus", panes=(pane,), on_wait=update_footer),
                                      expected_code, expected_output)
                self.assertEqual([call[-1] for call in FakeHerdr.calls], [OPUS_COMMAND, "/effort high"])
                self.assertEqual(waited_for, [OPUS_COMMAND, OPUS_COMMAND, "/effort high", "/effort high"])

    def test_claude_waits_until_the_pane_deadline_without_a_footer_change(self) -> None:
        fixture = FakePane("claude", "Fixture history", status="Opus 5.5 medium",
                           agent_status=herdr.AgentStatus.WORKING, refuses=True)
        pane = self.row("brain", fixture)
        waits: list[float] = []
        initial_budget = 0.0

        def record_wait(seconds: float) -> None:
            nonlocal initial_budget
            if not waits:
                initial_budget = worker_lifecycle.effective_deadline() - time.monotonic()
            waits.append(seconds)

        self.assert_panes(self.invoke("producers", "opus", panes=(pane,), on_wait=record_wait),
                          1, "brain: the screen did not confirm the model and effort\n")
        self.assertEqual(FakeHerdr.calls, [("brain", "native-brain", "/effort high")])
        self.assertGreater(initial_budget, 0)
        self.assertAlmostEqual(sum(waits), initial_budget, delta=0.25)

    def test_f002_the_same_terminal_can_change_conversations(self) -> None:
        fixture = FakePane("codex", "Fixture history", next_conversation="native-other")
        self.assert_panes(self.invoke("producers", "sol", panes=(self.row("brain", fixture),)),
                          1, "brain: brain: the conversation changed\n")

    def test_failed_screen_check_names_only_the_failed_session(self) -> None:
        panes = tuple(self.row(name, FakePane("claude", "Set model to Fable 5.2", refuses=refuses))
                      for name, refuses in (("brain", False), ("morty", True)))
        self.assert_panes(self.invoke("producers", "opus", "high", panes=panes), 1, "morty: the screen did not confirm the model\n")

    def test_no_running_session_changes_only_the_default(self) -> None:
        _ = self.registry.write_text(REGISTRY)
        self.assert_panes(self.invoke("producers", "opus"), 0, "100 percent\n")
        self.assertEqual(self.saved_profile(), "claude:opus:high")
        self.assertEqual(registry_rows.changes(REGISTRY, self.registry.read_text()), [
            registry_rows.RowChange("roles", "producer", "producer=claude:opus:high"),
        ])
        self.assertEqual(FakeHerdr.calls, [])

    def test_f014_default_save_failure_suppresses_success_with_no_running_sessions(self) -> None:
        with patch.object(models_registry, "save_registry", side_effect=OSError("fixture save failure")):
            code, out, err = self.invoke("producers", "opus")
        self.assertEqual((code, out), (1, ""))
        self.assertIn("role default: local save failed: fixture save failure", err)

    def test_active_document_job_keeps_its_profile(self) -> None:
        name = f"i1716-{uuid4().hex[:8]}-designer"
        parent = staff.StaffId(fixture_runtime_id("profile-parent"))
        native = staff.StaffId(fixture_runtime_id(name))
        row = staff.StaffRow(native, "test_worker", name, staff.ReportsTo(parent), current_session=native,
            ownership=staff.RecordedOwnership(1, "codex", "natedev"),
            job_binding=staff.DocumentJobBinding("fixture-job", "designer", 1))
        before = self.registry.read_bytes()
        with patch.object(staff, "initial_snapshot", return_value=staff.StaffSnapshot((row,))):
            with self.assertRaisesRegex(ValueError, "active document job keeps its saved profile\n" +
                "The job receipt records the model, effort, and account for this launch"):
                _ = set_model.preview_move(set_model.ProfileMoveScope("workers", row.name),
                                           set_model.ProfileMoveTarget("opus", "high", "", False), "job-model-change")
        self.assertEqual(self.registry.read_bytes(), before)
        self.assertEqual(FakeHerdr.calls, [])

    def test_live_document_job_keeps_its_profile_during_a_worker_model_change(self) -> None:
        parent = staff.native_id(fixture_runtime_id("live-profile-parent"))
        native = staff.native_id(fixture_runtime_id("live-profile-job"))
        row = staff.StaffRow(native, "worker", "live-profile-job", staff.ReportsTo(parent), current_session=native,
                             ownership=staff.RecordedOwnership(1, "codex", "natedev"), role=staff.KnownWorkerRole("impl"),
                             job_binding=staff.DocumentJobBinding("a" * 64, "reviewer", 1, live_worker=True))
        record = staff.StaffSnapshot((row,))
        before = self.registry.read_bytes()
        with patch.object(staff, "initial_snapshot", return_value=record):
            with self.assertRaisesRegex(ValueError, "/set_model reviewer MODEL EFFORT"):
                _ = set_model.preview_move(set_model.ProfileMoveScope("workers", row.name),
                                           set_model.ProfileMoveTarget("sol", "high", "", False), "live-job-model-change")
        self.assertEqual(self.registry.read_bytes(), before)
        with patch.object(set_model, "_update_sessions", return_value={}) as update:
            self.assert_panes(self.invoke("workers", "sol", "high", absent=(row,)), 0, "100 percent\n")
        self.assertEqual(update.call_args.args[0], [])

    def test_role_defaults_reach_their_launch_readers(self) -> None:
        for role, model, section, key, kind, slug in (
            ("directors", "fable", "production", "director", "claude", "fable"),
            ("showrunners", "opus", "production", "showrunner", "claude", "opus"),
            ("impl", "sol", "direct", "impl", "codex", "gpt-6.2-sol"),
        ):
            with self.subTest(role=role):
                self.assert_panes(self.invoke(role, model, "high"), 0, "100 percent\n")
                resolved = models_registry.launch_settings(section, key)
                self.assertEqual((resolved.kind, resolved.model, resolved.effort), (kind, slug, "high"))
        self.assertEqual(models_registry.launch_settings("direct", "test").effort, "medium")

    def test_approved_set_model_adds_the_first_codex_showrunner_profile(self) -> None:
        _ = self.registry.write_text(REGISTRY)
        previous = registry_rows.parse_registry(REGISTRY)["roles"]["showrunner"]
        self.assert_panes(self.invoke("showrunners", "sol", "high"), 0, "100 percent\n")
        roles = registry_rows.parse_registry(self.registry.read_text())["roles"]
        self.assertEqual(roles["showrunner"], f"codex:sol:high, {previous}")

    def test_set_model_workers_updates_document_defaults(self) -> None:
        _ = self.registry.write_text(REGISTRY)
        FakeHerdr.calls.clear()
        designer = replace(self.member("designer", "worker"), role=staff.KnownWorkerRole("astra-designer"))
        reviewer = replace(self.member("reviewer", "worker"), role=staff.KnownWorkerRole("astra-reviewer"))
        panes = (self.row("designer", FakePane("codex", "Fixture history"), member=designer),
                 self.row("reviewer", FakePane("codex", "Fixture history"), member=reviewer))
        self.assert_panes(self.invoke("workers", "sol", "high", panes=panes), 0, "100 percent\n")
        for task in ("designer", "reviewer"):
            result = models_registry.launch_settings("design_roles", task)
            self.assertEqual(result, models_registry.LaunchSettings("codex", "gpt-6.2-sol", "high", ""))
        self.assertEqual(FakeHerdr.calls, [
            (member.name, member.current_session, "/model gpt-6.2-sol --reasoning=high")
            for member in (designer, reviewer)
        ])

    def test_set_model_group_sends_the_model_only_to_real_producers(self) -> None:
        live = self.row("fixture-live-producer", FakePane("codex", "Fixture history"))
        test = self.row("fixture-test-producer", FakePane("codex", "Fixture history"), kind="test_producer")
        code, _, error = self.invoke("producers", "sol", "high", panes=(live, test))
        self.assertEqual(code, 0, error)
        self.assertEqual([call[1] for call in FakeHerdr.calls], [live[0].current_session])

    def test_unit_move_passes_the_new_default_to_the_native_resume(self) -> None:
        registry = REGISTRY.replace("unit=claude:opus:medium", "unit=claude:fable:medium")
        for save_first, model, effort in ((True, "opus", "high"), (False, "fable", "medium")):
            with self.subTest(save_first=save_first), ExitStack() as scope:
                _ = self.registry.write_text(registry)
                case = test_stop_resume.StopResumeTests(configuration=test_stop_resume.profile_switch_configuration())
                _ = scope.enter_context(patch.object(moves, "store_file", return_value=case.root / "moves.jsonl"))
                _ = set_up_fixture(scope.callback, case)
                set_fixture_test_route(case.root, claude="claude4")
                config = Path(os.environ["CONF_DIR"])
                _ = (config / "set_model.conf").write_bytes((self.registry.parent / "set_model.conf").read_bytes())
                identity = case.entry["session_id"]
                machine = remote.local_machine()
                parent = fixture_member("showrunner", name="fixture-restart-parent",
                                        doc=staff.LiveDoc(machine, case.root / "production.md"))
                row = fixture_member("unit", name="fixture-restart-director", parent=parent.id, runtime_id=identity,
                                     worktree=staff.PresentWorktree(machine, case.root))
                row = staff.set_home(row.id, staff.SessionHome(case.root / ".claude3"))
                if save_first:
                    self.assert_panes(self.invoke("units", "opus", "high"), 0, "100 percent\n")

                def start(*pane_command: str) -> str:
                    command = shlex.split(pane_command[3])
                    account_index = command.index("exec") + 1
                    _ = accounts.exec_prepared_agent("claude", str(self.root / "claude"),
                                                     command[account_index + 1:], dict(os.environ))
                    return ""

                def launch(program: str, arguments: list[str], environment: dict[str, str]) -> None:
                    del program, arguments, environment
                    if not save_first:
                        self.assert_panes(self.invoke("units", "opus", "high", absent=(row,)),
                                          1, f"{row.name}: an account move of this unit runs\n")

                case.start.side_effect = start
                with patch.object(os, "execvpe", side_effect=launch) as native:
                    moved = stop_resume.move(identity, "claude4", why="fixture move")
                self.assertEqual(moved, stop_resume.ClaudeUp(identity, "w1:p2", "claude4"))
                native.assert_called_once()
                arguments = cast(list[str], native.call_args.args[1])
                self.assertEqual(arguments[arguments.index("--model") + 1], model)
                self.assertEqual(arguments[arguments.index("--effort") + 1], effort)
                self.assertEqual(arguments[arguments.index("--resume") + 1], identity)

    def test_other_harness_is_named_and_receives_no_input(self) -> None:
        pane = self.row("brain", FakePane("codex", "Fixture history"))
        self.assert_panes(self.invoke("producers", "opus", "high", panes=(pane,)), 1, "brain: the session runs Codex. opus requires Claude.\n")
        self.assertEqual(self.saved_profile(), "claude:opus:high")
        self.assertEqual(FakeHerdr.calls, [])

    def test_f003_worktree_host_does_not_hide_a_remote_conversation(self) -> None:
        row = self.member("brain")
        with patch.object(remote, "run_remote", side_effect=[
            (0, '{"staff-brain": ["pane", ""]}'),
            (0, '{"staff-brain": ["failed", "the remote pane is blocked"]}'),
        ]) as call:
            self.assert_panes(self.invoke("producers", "opus", absent=(row,)), 1, "brain: the remote pane is blocked\n")
        self.assertEqual([entry.kwargs for entry in call.call_args_list],
                         [{"limit": remote.STANDARD_TIME_LIMIT}, {"limit": {"kind": "while link alive"}}])
        self.assertEqual([entry.args for entry in call.call_args_list], [
            ([set_model.LOCAL_COMMAND, "observe", "staff-brain", "native-brain"],),
            ([set_model.LOCAL_COMMAND, "apply", "claude", "opus", "high", "staff-brain", "native-brain"],),
        ])
        with patch.object(remote, "run_remote", return_value=(0, "{}")):
            self.assert_panes(self.invoke("producers", "opus", absent=(row,)), 1, "brain: mac did not report a result for the session\n")

    def test_f004_daemon_thread_without_a_pane_is_named(self) -> None:
        row = self.member("brain")
        threads = [codex_daemon.DaemonSession(row.current_session, str(self.root), "idle")]
        with patch.object(codex_daemon, "read_daemons", return_value=[codex_daemon.DaemonRead(DAEMON, threads)]):
            self.assert_panes(self.invoke("producers", "sol", absent=(row,)), 1, "brain: the live session has no herdr pane\n")

    def test_a_producer_start_reads_the_value_that_set_model_wrote(self) -> None:
        named, other = PROFILE_FIXTURE + "producer-named", "fixture-producer-other"
        key = f"producer.{named}"
        _ = write_registry(self.registry, {"roles": {"producer": "claude:opus:medium",
                                                     key: "claude:fable:high"}}, base_text=REGISTRY)
        panes = tuple(self.row(name, FakePane("claude", "Fixture history", status="Opus 5.5 medium"))
                      for name in (named, other))
        self.assert_panes(self.invoke("producers", "fable", "high", panes=panes), 0, "100 percent\n")
        started = models_registry.producer_launch_settings()
        self.assertEqual((started.kind, started.model, started.effort), ("claude", "fable", "high"))
        self.assertEqual(models_registry.parse_registry(self.registry.read_text())["roles"][key],
                         "claude:fable:high")
        self.assertEqual(FakeHerdr.calls, [
            (other, f"native-{other}", text) for text in ("/model claude-fable-5-2", "/effort high")
        ])
        named_settings = models_registry.producer_launch_settings(name=named, staff_id=panes[0][0].id)
        self.assertEqual((named_settings.kind, named_settings.model, named_settings.effort),
                         ("claude", "fable", "high"))

    def test_f006_refresh_catalog_and_confirm_the_exact_version(self) -> None:
        self.write_cache("gpt-6.3-sol")
        (self.root / "last_success").unlink()
        pane = self.row("brain", FakePane("codex", "Fixture history"))
        self.assert_panes(self.invoke("producers", "sol", panes=(pane,)), 0, "100 percent\n")
        self.assertIn(("brain", "native-brain", "/model gpt-6.3-sol --reasoning=high"), FakeHerdr.calls)
        pane = self.row("brain", FakePane("claude", "Fixture history", selected_model="Opus 5.4"))
        self.assert_panes(self.invoke("producers", "opus", panes=(pane,)), 1, "brain: the screen did not confirm the model\n")
        self.assertEqual(FakeHerdr.calls[-1], ("brain", "native-brain", OPUS_COMMAND))
        (self.root / "cache/model-catalog/fixture-cc.json").unlink()
        before = FakeHerdr.calls.copy()
        self.assert_panes(self.invoke("producers", "opus", panes=(pane,)), 1, "brain: could not resolve opus to one Claude model version\n")
        self.assertEqual(FakeHerdr.calls, before)

    def profile_members(self) -> tuple[staff.StaffRow, staff.StaffRow, staff.StaffRow, staff.StaffRow]:
        def row(identity: str, name: str, kind: staff.Kind,
                parent: staff.ReportsTo | staff.StaffRoot) -> staff.StaffRow:
            member = self.member(PROFILE_FIXTURE + name, kind)
            return replace(member, id=staff.StaffId(PROFILE_FIXTURE + identity), parent=parent,
                           current_session=staff.StaffId(PROFILE_FIXTURE + identity + "-native"))

        east = row("east", "east#1", "showrunner", staff.StaffRoot())
        west = row("west", "west=1", "showrunner", staff.StaffRoot())
        first = row("unit-east", "duplicate", "unit", staff.ReportsTo(east.id))
        second = row("unit-west", "duplicate", "unit", staff.ReportsTo(west.id))
        return east, west, first, second

    def protect_profile_fixture(self, members: tuple[staff.StaffRow, ...], *paths: Path) -> None:
        for row in members:
            self.assertTrue(row.id.startswith(PROFILE_FIXTURE), row.id)
            self.assertTrue(row.current_session.startswith(PROFILE_FIXTURE), row.current_session)
        for path in (self.registry, *paths):
            self.assertTrue(path.resolve().is_relative_to(self.root.resolve()), path)

    def profile_fixture_git(self, *arguments: str) -> str:
        return subprocess.run(
            ["git", "-C", str(self.root), "-c", "core.hooksPath=/dev/null",
             "-c", "user.name=Profile Test", "-c", "user.email=profile@example.invalid", *arguments],
            text=True, capture_output=True, check=True, timeout=15,
        ).stdout

    def profile_preview(self, *arguments: str, members: tuple[staff.StaffRow, ...]) -> set_model.ModelPreview:
        status, output, errors = self.invoke(*arguments, absent=members)
        self.assertEqual((status, errors), (0, ""), errors)
        return cast(set_model.ModelPreview, json.loads(output))

    def test_named_model_preview_uses_only_the_test_account(self) -> None:
        name = "fixture-preview-test-producer"
        row = replace(self.member(name, "test_producer"), home=staff.SessionHome(self.root / ".claude2"))
        routes = role_map.RoleMap(role_map.StoredGroupSelections(producers="claude2"), "codex2",
                                  test=role_map.TestAccounts(claude="claude9"))
        scope = set_model.ProfileMoveScope("producers", name)
        target = set_model.ProfileMoveTarget("opus", "high", "", False)
        request = "fixture-profile-route"
        with (staff.supplied_snapshot(staff.StaffSnapshot((row,))),
              patch.object(accounts, "read_authoritative_role_map", return_value=routes) as read):
            preview = set_model.preview_move(scope, target, request)
            self.assertEqual(preview["account"], "claude9")
            self.assertEqual([member["account"] for member in preview.get("members", ())], ["claude9"])
            refusal = set_model.preview_move(scope, replace(target, account="claude2"), request)
            self.assertIn("the claude test account is claude9", refusal["reason"])
            default = set_model.ProfileMoveScope("producers", "")
            live = set_model.preview_move(default, target, request)
            read.return_value = replace(routes, test=role_map.TestAccounts())
            self.assertEqual(set_model.preview_move(default, target, request), live)
            self.assertEqual(set_model.preview_move(scope, target, request)["reason"], "missing claude test account")

    def test_model_preview_refuses_a_test_account_that_fails_readiness(self) -> None:
        row = self.member("i1716-fixture-preview-unready")
        routes = role_map.RoleMap(role_map.StoredGroupSelections(producers="claude2"), "codex2",
                                  test=role_map.TestAccounts(codex="codex9"))
        scope = set_model.ProfileMoveScope("producers", row.name)
        target = set_model.ProfileMoveTarget("sol", "high", "codex9", False)
        reason = "codex9: fixture account is unavailable"
        for scheduled, pilot, check in (
                (True, False, "scheduled_profile_destination"),
                (False, True, "profile_account_capacity")):
            with (self.subTest(scheduled=scheduled, pilot=pilot),
                  staff.supplied_snapshot(staff.StaffSnapshot((row,))),
                  patch.object(accounts, "read_authoritative_role_map", return_value=routes),
                  patch.object(accounts, check, side_effect=accounts.AccountsError(reason)) as readiness):
                preview = set_model.preview_move(scope, target, "fixture-unready", pilot=pilot, scheduled=scheduled)
                self.assertEqual((preview["account"], preview["eligible"], preview["account_verified"]), ("", False, False))
                self.assertEqual(preview["reason"], reason)
                members = preview.get("members")
                assert members is not None
                member, = members
                self.assertEqual((member["account"], member["eligible"], member["reason"]), ("", False, reason))
                readiness.assert_called_once()

    def test_account_move_preview_checks_the_test_route_before_account_readiness(self) -> None:
        row = self.member("i1716-fixture-move-producer")
        routes = role_map.RoleMap(role_map.StoredGroupSelections(producers="claude2"), "codex2",
                                  test=role_map.TestAccounts(claude="claude9"))
        scope = set_model.ProfileMoveScope("producers", row.name)
        target = set_model.ProfileMoveTarget("", "", "claude2", False)
        with (staff.supplied_snapshot(staff.StaffSnapshot((row,))),
              patch.object(set_model, "_observe", return_value={row.id: set_model.SessionResult(set_model.SessionState.ABSENT)}),
              patch.object(restart, "session_launch", side_effect=FileNotFoundError),
              patch.object(accounts, "read_authoritative_role_map", return_value=routes),
              patch.object(accounts, "check_profile_switch_account") as check):
            refused = set_model.preview_move(scope, target, "fixture-account-route")
            self.assertIn("the claude test account is claude9", refused["reason"])
            check.assert_not_called()
            check.side_effect = accounts.AccountsError("fixture account is unavailable")
            refused = set_model.preview_move(scope, replace(target, account="claude9"), "fixture-account-route")
            self.assertEqual((refused["account"], refused["eligible"], refused["account_verified"]), ("", False, False))
            self.assertEqual(refused["reason"], "fixture account is unavailable")
            check.reset_mock(side_effect=True)
            preview = set_model.preview_move(scope, replace(target, account="claude9"), "fixture-account-route")
            self.assertTrue(preview["eligible"], preview)
            check.assert_called_once_with("claude", "claude9")

    def test_refused_account_preview_names_the_recorded_account_of_a_stopped_member(self) -> None:
        home = staff.SessionHome(self.root / ".codex2")
        row = replace(self.member("i1716-fixture-stopped-worker"), kind="test_worker", home=home,
                      role=staff.KnownWorkerRole("impl"))
        routes = role_map.RoleMap(role_map.StoredGroupSelections(), "codex2", test=role_map.TestAccounts(codex="codex2"))
        launch = ("codex", {"CODEX_HOME": str(self.root / ".codex")}, list[str]())

        def label(path: Path) -> str:
            return "codex2" if path == home.path else "~/.codex"

        scope, target = moves.ProfileMoveScope("workers", row.id), moves.ProfileMoveTarget(account="codex1")
        with (staff.supplied_snapshot(staff.StaffSnapshot((row,))),
              patch.object(set_model, "_observe", return_value={row.id: set_model.SessionResult(set_model.SessionState.ABSENT)}),
              patch.object(restart, "session_launch", return_value=launch),
              patch.object(accounts, "codex_home_label", side_effect=label),
              patch.object(accounts, "read_authoritative_role_map", return_value=routes)):
            preview = set_model.preview_move(scope, target, "fixture-stopped-worker")
        self.assertIn("the codex test account is codex2", preview["reason"])
        self.assertEqual(preview.get("actual_account"), "codex2")

    def test_combined_preview_keeps_the_saved_catalog_and_private_git_state(self) -> None:
        members = self.profile_members()
        remote_repo = self.root / "remote.git"
        cli = self.registry.with_name("cli.conf")
        index = self.root / ".git/index"
        marker = self.root / "last_success"
        with (patch.dict(os.environ, {"HOME": str(self.root), "MODELS_CONFIG_PUBLISH": "1"}),
              patch.object(models_registry, "DEFAULT_PATH", self.registry)):
            accounts_file = worker_names.accounts_config_file()
            groups_file = fixture_groups_file(self.root)
            self.protect_profile_fixture(members, accounts_file, groups_file, cli, index, marker, remote_repo)
            accounts_file.parent.mkdir(parents=True)
            _ = accounts_file.write_text('{"workers":"codex2"}\n')
            groups_file.parent.mkdir(parents=True, exist_ok=True)
            _ = groups_file.write_text('{"producers":"claude2"}\n')
            self.write_cache("gpt-6.3-sol")
            marker.unlink()
            _ = self.profile_fixture_git("init", "-b", "main")
            _ = self.profile_fixture_git("init", "--bare", "-b", "main", str(remote_repo))
            _ = self.profile_fixture_git("remote", "add", "origin", str(remote_repo))
            _ = self.profile_fixture_git("add", str(self.registry), str(cli))
            _ = self.profile_fixture_git("commit", "-m", "Save the fixture configuration")
            _ = self.profile_fixture_git("push", "origin", "main")

            def saved_state() -> tuple[bytes, bytes, bytes, bytes, bytes, str, str, bool]:
                return (self.registry.read_bytes(), cli.read_bytes(), index.read_bytes(),
                        accounts_file.read_bytes(), groups_file.read_bytes(),
                        self.profile_fixture_git("show-ref"), self.profile_fixture_git("ls-remote", "origin"),
                        marker.exists())

            before = saved_state()
            with ExitStack() as effects:
                for module, name in (
                    (models_registry, "_sync_catalog"), (models_registry, "save_registry"), (models_registry, "_publish"),
                    (staff, "row_operation"), (set_model, "_update_sessions"), (remote, "run_remote"),
                    (role_map, "_atomic_write"), (role_map, "ssh_role_map"),
                ):
                    _ = effects.enter_context(patch.object(module, name, side_effect=AssertionError(name)))
                dry = self.profile_preview("units", "sol", "--dry-run", members=members)
                self.assertEqual(dry["profile"], {"family": "codex", "model": "gpt-6.1-sol", "effort": "high"})
                self.assertEqual(saved_state(), before)
                producer = self.profile_preview("producers", "fable", "high", "--account", "claude2", "--dry-run",
                                                members=members)
                self.assertEqual((producer["account"], producer["eligible"]), ("claude2", True))
                self.assertEqual(saved_state(), before)
                arguments = ("producers", "sol", "high", "--account", "codex2")
                request = (*arguments, "--request-id", PROFILE_FIXTURE + "request", "--dry-run")
                preview = self.profile_preview(*request, members=members)
                self.assertEqual((preview["role"], preview["key"]), ("producer", "producer"))
                self.assertEqual((preview["account"], preview["request_id"], preview["profile"]),
                                 ("codex2", PROFILE_FIXTURE + "request", dry["profile"]))
                self.assertEqual(saved_state(), before)
                replay = self.profile_preview(*request, "--preview-id", preview["preview_id"], members=members)
                self.assertEqual(replay, preview)
                self.assertEqual(saved_state(), before)
                changed = (*arguments, "--request-id", PROFILE_FIXTURE + "other-request",
                           "--preview-id", preview["preview_id"], "--dry-run")
                code, out, error = self.invoke(*changed, absent=members)
                self.assertEqual((code, out), (2, ""))
                self.assertIn("the preview is stale", error)
                self.assertEqual(saved_state(), before)

    def test_mac_preview_reads_authority_and_leaves_the_cache_as_it_found_it(self) -> None:
        members = self.profile_members()
        with (patch.dict(os.environ, {"HOME": str(self.root)}),
              patch.object(role_map, "is_role_map_host", return_value=False)):
            cache = role_map.role_map_cache_file()
            self.protect_profile_fixture(members, cache)
            cache.parent.mkdir(parents=True)
            _ = cache.write_text('{"at":"2026-12-06T23:00:00Z","map":{"groups":{},"workers":"codex9"}}\n')
            authority = role_map.encode_role_map(role_map.RoleMap(role_map.StoredGroupSelections(), "codex3"))
            group_target = ("producers", "sol", "high")

            def cached_state() -> tuple[bytes, int] | None:
                return (cache.read_bytes(), cache.stat().st_mtime_ns) if cache.exists() else None

            for present in (True, False):
                if not present:
                    cache.unlink()
                before = cached_state()
                for requested, reached, selected, reason in (
                    ("", True, "codex3", ""),
                    ("", False, "", "fixture authority unreachable"),
                    ("codex3", True, "codex3", ""),
                    ("codex999999", True, "", "codex999999: no capacity for gpt-6.1-sol"),
                ):
                    arguments = (*group_target, "--account", requested) if requested else group_target
                    with (self.subTest(cache=present, authority=reached, account=requested), ExitStack() as effects):
                        def transport(command: tuple[str, ...], *, record_timeout: bool = True) -> str:
                            self.assertEqual(command, ("role-map-read",))
                            self.assertFalse(record_timeout)
                            if not reached:
                                raise OSError("fixture authority unreachable")
                            return authority

                        _ = effects.enter_context(patch.object(role_map, "ssh_role_map", side_effect=transport))
                        _ = effects.enter_context(patch.object(
                            accounts, "profile_account_capacity", return_value=accounts.ProfileAccountCapacity("", ())))
                        for module, name in (
                            (role_map, "_atomic_write"), (models_registry, "_sync_catalog"),
                            (models_registry, "save_registry"), (staff, "row_operation"),
                            (set_model, "_update_sessions"), (remote, "run_remote"),
                        ):
                            _ = effects.enter_context(patch.object(module, name, side_effect=AssertionError(name)))
                        preview = self.profile_preview(*arguments, "--dry-run", members=members)
                        self.assertEqual(preview["account"], requested or selected)
                        self.assertEqual(preview["account_verified"], bool(selected))
                        self.assertEqual(preview["eligible"], bool(selected))
                        self.assertEqual(cached_state(), before)
                        if reason:
                            self.assertIn(reason, preview["reason"])
                        if reason and not requested:
                            code, out, error = self.invoke(
                                *arguments, "--preview-id", preview["preview_id"], absent=members)
                            self.assertEqual((code, out), (2, ""))
                            self.assertIn(reason, error)
                            self.assertEqual(cached_state(), before)

    def test_group_submission_checks_the_preview_under_the_registry_lock(self) -> None:
        name = PROFILE_FIXTURE + "group-producer"
        identity = staff.StaffId(name + "-native")
        member = replace(self.member(name), id=staff.StaffId(name), current_session=identity)
        pane = self.row(name, FakePane("codex", "Fixture history", conversation=identity), member=member)
        args = ("producers", "sol", "high", "--request-id", PROFILE_FIXTURE + "group-request")

        with patch.dict(os.environ, {"HOME": str(self.root)}):
            accounts_file = worker_names.accounts_config_file()
            self.protect_profile_fixture((member,), accounts_file)
            accounts_file.parent.mkdir(parents=True)
            _ = accounts_file.write_text('{"workers":"codex2"}\n')
            named = f"producer.{registry_rows.encode_component(name)}=codex:astra:medium\n"
            base = REGISTRY + conf_fixture.APPROVED_MODEL_PROFILES
            changes = (
                ("change default", base, base.replace("producer=claude:fable:high", "producer=claude:opus:medium")),
                ("add override", base, base + named),
                ("change override", base + named, base + named.replace("astra:medium", "astra:high")),
                ("remove override", base + named, base),
            )
            for change, initial, concurrent in changes:
                with self.subTest(change=change):
                    self.check_group_submission_conflict(member, pane, args, initial, concurrent)

    def test_worker_default_submission_updates_the_live_default_and_pane(self) -> None:
        routes = role_map.RoleMap(role_map.StoredGroupSelections(), "codex2")
        cases: tuple[tuple[str, staff.WorkerRole], ...] = (
            ("workers", "impl"), ("impl", "impl"), ("test", "test"), ("fix", "fix"), ("review", "review"),
        )
        for role, task in cases:
            with self.subTest(role=role), patch.object(accounts, "read_authoritative_role_map", return_value=routes):
                _ = self.registry.write_text(REGISTRY + conf_fixture.APPROVED_MODEL_PROFILES.replace(":xhigh", ":high"))
                FakeHerdr.calls.clear()
                name = "live-worker"
                live = replace(self.member(name, "worker"), role=staff.KnownWorkerRole(task))
                pane = self.row(name, FakePane("codex", "Fixture history", status="gpt-6.1-sol high"), member=live)
                request = (role, "sol", "medium", "--request-id", PROFILE_FIXTURE + role)
                before = self.registry.read_bytes()
                with patch.object(staff, "initial_snapshot", side_effect=AssertionError("read staff during the default preview")):
                    preview = self.profile_preview(*request, "--dry-run", members=(live,))
                self.assertTrue(preview["eligible"], preview)
                self.assertNotIn("members", preview)
                self.assertEqual(self.registry.read_bytes(), before)
                self.assert_panes(self.invoke(*request, "--preview-id", preview["preview_id"], panes=(pane,)), 0, "100 percent\n")
                key = "worker" if role == "workers" else (
                    "worker.implement" if task == "impl" else f"worker.{task}")
                self.assertEqual(registry_rows.values(self.registry.read_text())[("roles", key)], "codex:sol:medium")
                self.assertEqual(FakeHerdr.calls, [(name, f"native-{name}", "/model gpt-6.1-sol --reasoning=medium")])

    def test_live_member_moves_and_returns_to_the_role_profile(self) -> None:
        from scripts.accounts import pane_moves
        from scripts.agents import stop_results

        east = self.member("east", "showrunner")
        west = self.member("west", "showrunner")
        unit = replace(self.member("same", "unit"), parent=staff.ReportsTo(east.id))
        other = replace(self.member("second", "unit"), name=unit.name, parent=staff.ReportsTo(west.id))
        worker = replace(self.member("writer", "worker"), parent=staff.ReportsTo(unit.id), role=staff.KnownWorkerRole("impl"))
        producer = self.member("producer-one")
        rows = tuple(replace(row, home=staff.SessionHome(self.root / ".claude1"))
                     for row in (producer, east, west, unit, other, worker))
        record = staff.StaffSnapshot(rows)
        routes = role_map.RoleMap(role_map.StoredGroupSelections(producers="claude1", units="claude1",
                                                                  showrunners="claude1"), "codex1")
        destination = accounts.NamedAccount("claude2", self.root / ".claude2")
        self.write_catalog(destination.dir, OPUS_ID)
        choice = accounts.PickReason("claude2", accounts.NoWindow(), accounts.NoWindow(), "ready")
        capacity = accounts.ProfileAccountCapacity("claude2", (choice,))
        with (patch.dict(os.environ, {"HOME": str(self.root)}), staff.supplied_snapshot(record),
              patch.object(herdr, "shared_session", return_value="fixture"),
              patch.object(accounts, "read_authoritative_role_map", return_value=routes),
              patch.object(unit_lookup, "observed_session_labels", return_value=session_staff.SessionLabelObservations(())),
              patch.object(accounts, "profile_account_capacity", return_value=capacity),
              patch.object(restart, "session_launch", side_effect=FileNotFoundError),
              patch.object(accounts, "check_profile_switch_account", return_value=destination),
              patch.object(pane_moves, "finish_worker_authority_claim", return_value=True),
              patch.object(pane_moves, "run_for_worker", return_value=self.root)):
            for row, selector, key in (
                    (producer, producer.name, "producer.producer-one"), (producer, producer.id, "producer.producer-one"),
                    (east, east.id, "showrunner.east"), (unit, unit.id, "unit.east/same"),
                    (worker, worker.id, f"worker.{worker.id}")):
                with self.subTest(selector=selector):
                    _ = self.registry.write_text(REGISTRY.replace("worker=codex:gpt-6.1-sol", "worker=claude:opus"))
                    before = self.registry.read_bytes()
                    scope = moves.ProfileMoveScope(row.kind, selector)
                    request = uuid4().hex
                    account = moves.ProfileMoveTarget(account="claude2")
                    preview = accounts.preview_move(scope, account, request, pilot=True)
                    self.assertEqual((preview.get("owner"), preview["account"]), (row.id, "claude2"), preview)
                    moved = stop_results.ClaudeUp(row.id, "w1:p1", "claude2")
                    with (patch.object(set_model, "_account_process_home", return_value=destination.dir),
                          patch.object(stop_resume, "move_sessions", return_value=[moved]),
                          patch.object(pane_moves, "move_worker", return_value=moved),
                          patch.object(set_model, "verify_live_pane_profile") as verified):
                        result = accounts.apply_move(preview["preview_id"], request, scope=scope, target=account, pilot=True)
                    verified.assert_called_once()
                    self.assertEqual(verified.call_args.args[1:],
                                     ("w1:p1", row.current_session, settings_from_profile(preview["profile"])))
                    self.assertEqual(result.report.get("observed_profile"), preview["profile"])
                    self.assertEqual((result.exit_code, result.report.get("observed_account")), (0, "claude2"), result)
                    self.assertEqual(self.registry.read_bytes(), before)
                    request = uuid4().hex
                    model = "opus" if row == producer else "fable"
                    arguments = (row.kind, model, "high", "--member", selector, "--request-id", request, "--account", "claude2")
                    dry = self.profile_preview(*arguments, "--dry-run", members=rows)
                    self.assertEqual(self.registry.read_bytes(), before)
                    current = record.by_id(row.id)
                    assert current is not None
                    fixture = FakePane("claude", "Fixture history", status="Fable 5.2 high" if row == producer else "Opus 5.5 medium",
                                       account_home=destination.dir)
                    pane = self.row(row.name, fixture, member=current)
                    code, output, error = self.invoke(*arguments, "--preview-id", dry["preview_id"], panes=(pane,),
                                                     absent=tuple(item for item in rows if item.id != row.id))
                    self.assertEqual(code, 0, error or output)
                    roles = models_registry.parse_registry(self.registry.read_text())["roles"]
                    self.assertEqual(roles[key], f"claude:{model}:high")
                    self.assertEqual(fixture.status, "Opus 5.5 high" if row == producer else "Fable 5.2 high")
                    self.assertIn('"observed_account": "claude2"', output)
                    if row == unit:
                        self.assertNotIn("unit.same", roles)
                        self.assertNotIn("unit.west/same", roles)
                    request = uuid4().hex
                    removal = moves.ProfileMoveTarget(remove_override=True)
                    preview = accounts.preview_move(scope, removal, request, pilot=True)
                    with patch.object(remote, "run_remote", return_value=(0, json.dumps({row.id: ["absent", ""]}))):
                        result = accounts.apply_move(preview["preview_id"], request, scope=scope, target=removal, pilot=True)
                    self.assertEqual(result.exit_code, 0, result)
                    self.assertNotIn(key, models_registry.parse_registry(self.registry.read_text())["roles"])

    def test_idle_worker_keeps_the_account_and_uses_the_new_model_at_start(self) -> None:
        for family, model, paused in (("claude", "fable", False), ("codex", "gpt-6-astra", False), ("codex", "gpt-6-astra", True)):
            with self.subTest(family=family, paused=paused):
                self.check_worker_keeps_account(family, model, paused)

    def check_worker_keeps_account(self, family: str, model: str, paused: bool) -> None:
        current = f"{family}1"
        worker = replace(self.member("writer", "worker"), role=staff.KnownWorkerRole("impl"),
                         home=staff.SessionHome(self.root / f".{current}"))
        if paused:
            worker = replace(worker, paused=staff.Paused(datetime.now(timezone.utc).isoformat(), "", "Fixture pause."))
        _ = self.registry.write_text(REGISTRY.replace("worker=codex:gpt-6.1-sol:medium",
            "worker=codex:gpt-6.1-sol:medium, claude:opus:medium"))
        scope = moves.ProfileMoveScope("worker", worker.id)
        target = moves.ProfileMoveTarget(model, "high", current)
        routes = role_map.RoleMap(role_map.StoredGroupSelections(showrunners="claude2"), "codex2")
        choice = accounts.PickReason(current, accounts.NoWindow(), accounts.NoWindow(), "ready")
        with (staff.supplied_snapshot(staff.StaffSnapshot((worker,))),
              patch.object(accounts, "read_authoritative_role_map", return_value=routes),
              patch.object(role_map, "read_role_map", return_value=routes),
              patch.object(accounts, "codex_home_label", return_value=current),
              patch.object(accounts, "profile_account_capacity", return_value=accounts.ProfileAccountCapacity(current, (choice,))),
              patch.object(accounts, "check_profile_switch_account", return_value=accounts.NamedAccount(current, self.root / f".{current}")),
              patch.object(unit_lookup, "observed_session_labels", return_value=session_staff.SessionLabelObservations(())),
              patch.object(remote, "run_remote", return_value=(0, json.dumps({worker.id: ["absent", ""]}))),
              patch.object(moves, "pin_member", side_effect=AssertionError("Keep changed a pin.")),
              patch.object(moves, "member_pin", return_value=moves.FollowMemberGroup())):
            # Without its own setting, the worker gets the role default, which is a Codex model.
            for selection, expected in ((target, (family, model)),
                                        (moves.ProfileMoveTarget(remove_override=True), ("codex", "gpt-6.1-sol"))):
                request = uuid4().hex
                preview = accounts.preview_move(scope, selection, request, pilot=True)
                self.assertEqual((preview["profile"]["family"], preview["profile"]["model"]), expected)
                self.assertTrue(preview["eligible"], preview)
                result = accounts.apply_move(preview["preview_id"], request, scope=scope, target=selection, pilot=True)
                self.assertEqual(result.report.get("status"), "scheduled", result)
                if selection == target and not paused:
                    self.assertEqual(result.report["account"], f"{family}2")
                    self.assertEqual(result.report.get("members", [])[0]["account"], f"{family}2")
                roles = models_registry.parse_registry(self.registry.read_text())["roles"]
                self.assertEqual(f"worker.{worker.id}" in roles, selection == target)

    @contextmanager
    def live_role(self, *members: tuple[staff.StaffRow, unit_lookup.LabeledSession], label: str = "claude1",
                  workers: str = "codex1", ready: str = "claude2") -> Generator[None]:
        """Supply the live sessions of a role and the accounts that they use."""
        routes = role_map.RoleMap(role_map.StoredGroupSelections(producers=label, units=label, showrunners=label), workers)
        choice = accounts.PickReason(ready, accounts.NoWindow(), accounts.NoWindow(), "ready")
        with (staff.supplied_snapshot(staff.StaffSnapshot(tuple(row for row, _ in members))),
              patch.object(role_map, "is_role_map_host", return_value=True),
              patch.object(accounts, "read_authoritative_role_map", return_value=routes),
              patch.object(accounts, "profile_account_capacity", return_value=accounts.ProfileAccountCapacity(ready, (choice,))),
              patch.object(unit_lookup, "observed_session_labels", return_value=session_staff.SessionLabelObservations(
                  tuple(pane for _, pane in members)))):
            yield

    def live_producer(self, name: str, status: str = "Fable 5.2 high") -> tuple[staff.StaffRow, unit_lookup.LabeledSession]:
        home = self.root / ".claude1"
        self.write_catalog(home, OPUS_ID)
        self.write_catalog(self.root / ".claude2", OPUS_ID)
        row = replace(self.member(name), home=staff.SessionHome(home))
        return self.row(name, FakePane("claude", "Fixture history", status=status, account_home=home), member=row)

    def test_fable_account_preview(self) -> None:
        desk = self.live_producer("desk", "claude1 | Fable 5.2 high 91.0% | 346,489 | weekly 77% left")
        scope = moves.ProfileMoveScope("producer", desk[0].id)
        launch = herdr.ForegroundLaunch(self.native_pane_process("desk", "claude", 1), 11, str(self.root), ["claude"])
        with self.live_role(desk), patch.object(FakeHerdr, "foreground_launch", return_value=launch):
            preview = accounts.preview_move(scope, moves.ProfileMoveTarget(account="claude2"), uuid4().hex, pilot=True)
        self.assertEqual(preview["reason"], "")
        self.assertTrue(preview["eligible"])
        self.assertEqual(preview["actual_profile"], {"family": "claude", "model": "fable-5-2", "effort": "high"})

    def test_role_default_restarts_each_live_session_that_uses_it(self) -> None:
        from scripts.agents import stop_results

        _ = self.registry.write_text(REGISTRY.replace("[roles]\n", "[roles]\nproducer.iris=claude:fable:medium\n"))
        desk, brain, iris = (self.live_producer(name) for name in ("desk", "brain", "iris"))
        FakeHerdr.fixtures["iris"].status = "Fable 5.2 medium"
        scope, target = moves.ProfileMoveScope("producer"), moves.ProfileMoveTarget("opus", "high", "claude2")
        request, order = uuid4().hex, list[str]()

        def select(group: str, account: str, **_options: object) -> None:
            self.assertEqual(self.saved_profile(), "claude:opus:high")
            order.append(f"{group}:{account}")

        def restart_sessions(ids: tuple[str, ...], account: str, **options: object) -> tuple[stop_results.ClaudeUp, ...]:
            self.assertTrue(options["restart"])
            order.append(account)
            for identity in ids:
                fixture = FakeHerdr.fixtures[identity.removeprefix("staff-")]
                fixture.status, fixture.account_home = "Opus 5.5 high", self.root / ".claude2"
            return tuple(stop_results.ClaudeUp(identity, "w1:p1", account) for identity in ids)

        with (self.live_role(desk, brain, iris),
              patch.object(accounts, "set_group_account", side_effect=select),
              patch.object(moves, "pin_member", return_value=True) as pin,
              patch.object(accounts, "move_sessions", side_effect=restart_sessions) as restarted):
            preview = accounts.preview_move(scope, target, request, pilot=True)
            self.assertEqual([item["member"] for item in preview.get("members", [])], ["brain", "desk"])
            self.assertTrue(preview["eligible"], preview)
            result = accounts.apply_move(preview["preview_id"], request, scope=scope, target=target, pilot=True)
            repeated = accounts.apply_move(preview["preview_id"], request, scope=scope, target=target, pilot=True)
        self.assertEqual((result.exit_code, result.report.get("status")), (0, "confirmed"), result)
        self.assertEqual(repeated, result)
        self.assertEqual(order, ["producers:claude2", "claude2"])
        self.assertEqual(restarted.call_args.args[0], ("staff-brain", "staff-desk"))
        self.assertEqual(models_registry.parse_registry(self.registry.read_text())["roles"]["producer.iris"], "claude:fable:medium")
        pin.assert_called_once_with("staff-iris", "producers", "claude1", test_member=False)
        self.assertEqual(moves.read_moves(), [])

    def test_role_default_keeps_a_finished_restart_when_another_one_continues(self) -> None:
        from scripts.agents import stop_results

        desk, brain = self.live_producer("desk"), self.live_producer("brain")
        scope, target = moves.ProfileMoveScope("producer"), moves.ProfileMoveTarget("opus", "high", "claude1")
        request, calls = uuid4().hex, list[tuple[str, ...]]()

        def restart_sessions(ids: tuple[str, ...], account: str, **_options: object) -> tuple[accounts.SessionMoveOutcome, ...]:
            calls.append(ids)
            FakeHerdr.fixtures["brain"].status = "Opus 5.5 high"
            return tuple(stop_results.ClaudeUp(identity, "w1:p1", account) if identity == "staff-brain"
                         else accounts.SessionMoveRefused(identity, "The stop failed.") if len(calls) > 1
                         else stop_results.ResumePending(identity, account, "The resume waits.") for identity in ids)

        with (self.live_role(desk, brain, ready=""),
              patch.object(accounts, "set_group_account", side_effect=AssertionError("The account did not change.")),
              patch.object(accounts, "move_sessions", side_effect=restart_sessions)):
            preview = accounts.preview_move(scope, target, request, pilot=True)
            first = accounts.apply_move(preview["preview_id"], request, scope=scope, target=target, pilot=True)
            self.assertEqual((first.exit_code, first.report.get("status")), (1, "pending"), first)
            self.assertEqual({item["member"]: item.get("short_reason") for item in first.report.get("members", [])},
                             {"brain": None, "desk": "The session stopped and waits to start on claude1."})
            _ = self.registry.write_text(self.registry.read_text() + "# A later edit.\n")
            second = accounts.apply_move(preview["preview_id"], request, scope=scope, target=target, pilot=True)
        self.assertEqual(calls, [("staff-brain", "staff-desk"), ("staff-desk",)])
        self.assertEqual([(item["member"], item["status"], item["reason"]) for item in second.report.get("members", [])],
                         [("brain", "confirmed", ""), ("desk", "rolled back", "The stop failed.")])
        self.assertEqual(second.report["reason"], "desk: The stop failed.")

    def test_a_repeated_role_command_continues_the_open_move(self) -> None:
        from scripts.agents import stop_results

        desk, brain = self.live_producer("desk"), self.live_producer("brain")
        calls = list[tuple[str, ...]]()

        def restart_sessions(ids: tuple[str, ...], account: str, **_options: object) -> tuple[accounts.SessionMoveOutcome, ...]:
            calls.append(ids)
            return tuple(stop_results.ClaudeUp(identity, "w1:p1", account) if identity == "staff-brain"
                         else stop_results.ResumePending(identity, account, "The resume waits.") for identity in ids)

        def command(*options: str) -> dict[str, object]:
            with redirect_stdout(io.StringIO()) as output:
                _ = shutdown.main(["set-model", "producers", "opus", "high", "--account", "claude1", *options])
            return cast(dict[str, object], json.loads(output.getvalue()))

        with self.live_role(desk, brain, ready=""), patch.object(accounts, "move_sessions", side_effect=restart_sessions):
            first = command()
            self.assertEqual(first["status"], "pending", first)
            # The settings of brain show late. Only the proof of brain repeats.
            repeated = command()
            named = command("--request-id", str(first["request_id"]))
            for name in ("brain", "desk"):
                FakeHerdr.fixtures[name].status = "Opus 5.5 high"
            ended = command()
            _ = command()
        self.assertEqual(calls[:3], [("staff-brain", "staff-desk"), ("staff-desk",), ("staff-desk",)])
        self.assertEqual({repeated["operation_id"], named["operation_id"], ended["operation_id"]}, {first["operation_id"]})
        self.assertEqual(ended["status"], "confirmed")
        # The Move ended, so the last command is a new Move.
        self.assertEqual(calls[3:], [("staff-brain", "staff-desk")])

    def test_save_restarts_each_live_session_that_uses_the_role_default_at_save(self) -> None:
        from scripts.agents import stop_results

        desk, brain, morty, bob = (self.live_producer(name) for name in ("desk", "brain", "morty", "bob"))
        scope, target = moves.ProfileMoveScope("producer"), moves.ProfileMoveTarget("opus", "high", "claude2")

        def restart_sessions(ids: tuple[str, ...], account: str, **_options: object) -> tuple[stop_results.ClaudeUp, ...]:
            for identity in ids:
                fixture = FakeHerdr.fixtures[identity.removeprefix("staff-")]
                fixture.status, fixture.account_home = "Opus 5.5 high", self.root / ".claude2"
            return tuple(stop_results.ClaudeUp(identity, "w1:p1", account) for identity in ids)

        with self.live_role(desk, brain, morty):
            preview = accounts.preview_move(scope, target, "window", pilot=True)
        self.assertEqual({item["member"] for item in preview.get("members", [])}, {"desk", "brain", "morty"})
        # The window is open. Brain ends, morty gets its own setting and bob starts.
        _ = self.registry.write_text(self.registry.read_text().replace(
            "[roles]\n", "[roles]\nproducer.morty=claude:fable:high\n"))
        with (self.live_role(desk, morty, bob), patch.object(accounts, "set_group_account"),
              patch.object(moves, "pin_member", return_value=True) as pin,
              patch.object(accounts, "move_sessions", side_effect=restart_sessions) as restarted):
            result = accounts.apply_move(moves.profile_preview_digest(preview["preview_id"]), "window", scope=scope,
                                         target=target, digest=True, pilot=True)
        self.assertEqual((result.exit_code, result.report.get("status"), result.report["reason"]), (0, "confirmed", ""))
        self.assertEqual(self.saved_profile(), "claude:opus:high")
        self.assertEqual([call.args[0] for call in restarted.call_args_list], [("staff-bob", "staff-desk")])
        self.assertEqual([item["member"] for item in result.report.get("members", [])], ["bob", "desk"])
        pin.assert_called_once_with("staff-morty", "producers", "claude1", test_member=False)
        self.assertEqual(moves.read_moves(), [])

    def test_save_refuses_an_account_that_is_not_valid_any_more(self) -> None:
        desk = self.live_producer("desk")
        scope, target = moves.ProfileMoveScope("producer"), moves.ProfileMoveTarget("opus", "high", "claude2")
        with self.live_role(desk):
            preview = accounts.preview_move(scope, target, "window", pilot=True)
        with (self.live_role(desk, ready=""), patch.object(accounts, "move_sessions", side_effect=AssertionError("No restart.")),
              self.assertRaises(ValueError)):
            _ = accounts.apply_move(preview["preview_id"], "window", scope=scope, target=target, pilot=True)
        self.assertEqual(self.saved_profile(), "claude:fable:high")

    def test_a_session_with_its_own_account_restarts_on_that_account(self) -> None:
        desk, brain = self.live_producer("desk"), self.live_producer("brain")
        scope, target = moves.ProfileMoveScope("producer"), moves.ProfileMoveTarget("opus", "high", "claude1")
        pinned = note_file.parse_account_label("claude2")
        assert isinstance(pinned, note_file.NumberedAccountLabel)
        calls = list[tuple[tuple[str, ...], str]]()

        def restart_sessions(ids: tuple[str, ...], account: str, **_options: object) -> tuple[accounts.SessionMoveOutcome, ...]:
            calls.append((ids, account))
            return tuple(accounts.SessionMoveRefused(identity, "The stop failed.") for identity in ids)

        def pin(member: staff.StaffId, _group: str, **_options: object) -> note_file.NumberedAccountLabel | moves.FollowMemberGroup:
            return pinned if member == desk[0].id else moves.FollowMemberGroup()

        with (self.live_role(desk, brain), patch.object(moves, "member_pin", side_effect=pin),
              patch.object(accounts, "move_sessions", side_effect=restart_sessions)):
            preview = accounts.preview_move(scope, target, "own-account", pilot=True)
            self.assertEqual([(item["member"], item["account"]) for item in preview.get("members", [])],
                             [("brain", "claude1"), ("desk", "claude2")])
            result = accounts.apply_move(preview["preview_id"], "own-account", scope=scope, target=target, pilot=True)
        self.assertEqual(calls, [(("staff-brain",), "claude1"), (("staff-desk",), "claude2")])
        self.assertEqual(result.report["reason"], "brain: The stop failed.; desk: The stop failed.")

    def move_role(self, model: str, account: str, request: str) -> set_model.ProfileMoveResult:
        scope, target = moves.ProfileMoveScope("producer"), moves.ProfileMoveTarget(model, "high", account)
        preview = accounts.preview_move(scope, target, request, pilot=True)
        return accounts.apply_move(preview["preview_id"], request, scope=scope, target=target, pilot=True)

    def test_a_queued_role_move_ends_with_the_open_move_that_it_continues(self) -> None:
        from scripts.agents import stop_results

        desk, brain = self.live_producer("desk"), self.live_producer("brain")
        calls = list[tuple[str, ...]]()

        def restart_sessions(ids: tuple[str, ...], account: str, **_options: object) -> tuple[accounts.SessionMoveOutcome, ...]:
            calls.append(ids)
            waits = len(calls) == 1
            for identity in ids:
                if not waits or identity == "staff-brain":
                    FakeHerdr.fixtures[identity.removeprefix("staff-")].status = "Opus 5.5 high"
            return tuple(stop_results.ResumePending(identity, account, "The resume waits.") if waits and identity == "staff-desk"
                         else stop_results.ClaudeUp(identity, "w1:p1", account) for identity in ids)

        queued = next_moves.ProfileNextMove(
            "timed-move", self.registry.resolve(), moves.ProfileMoveScope("producer"),
            moves.ProfileMoveTarget("opus", "high", "claude1"), "claude",
            next_moves.ProfilePercent("claude1", 5, next_moves.QuotaMeasure.ALL_MODELS), datetime.now(timezone.utc),
            registry_host="fixture")
        with (self.live_role(desk, brain, ready="claude1"), patch.object(accounts, "move_sessions", side_effect=restart_sessions),
              patch.object(accounts, "scheduled_profile_destination"),
              patch.object(next_moves, "profile_queue_admission", return_value=nullcontext())):
            self.assertEqual(self.move_role("opus", "claude1", "page").report.get("status"), "pending")
            self.assertTrue(accounts._apply_queued_profile_move(queued))  # pyright: ignore[reportPrivateUsage]
        self.assertEqual(calls, [("staff-brain", "staff-desk"), ("staff-desk",)])

    def test_a_session_that_gets_its_own_setting_leaves_the_open_move(self) -> None:
        from scripts.agents import stop_results

        desk = self.live_producer("desk")
        with (self.live_role(desk, ready=""), patch.object(accounts, "move_sessions", return_value=(
                stop_results.ClaudeUp("staff-desk", "w1:p1", "claude1"),)) as restarted):
            self.assertEqual(self.move_role("opus", "claude1", "first").report.get("status"), "pending")
            _ = self.registry.write_text(self.registry.read_text().replace(
                "[roles]\n", "[roles]\nproducer.desk=claude:fable:high\n"))
            self.assertEqual(self.move_role("opus", "claude1", "second").report.get("status"), "scheduled")
        restarted.assert_called_once()

    def test_a_repeat_after_a_stop_pins_the_session_with_its_own_setting(self) -> None:
        from scripts.agents import stop_results

        _ = self.registry.write_text(REGISTRY.replace("[roles]\n", "[roles]\nproducer.iris=claude:fable:medium\n"))
        desk, iris = self.live_producer("desk"), self.live_producer("iris")
        changed = role_map.RoleMap(role_map.StoredGroupSelections(producers="claude2", units="claude1", showrunners="claude1"),
                                   "codex1")
        with (self.live_role(desk, iris), patch.object(accounts, "set_group_account"),
              patch.object(accounts, "move_sessions", return_value=(
                  stop_results.ResumePending("staff-desk", "claude2", "The resume waits."),))):
            with patch.object(moves, "pin_member", side_effect=SystemExit), self.assertRaises(SystemExit):
                _ = self.move_role("opus", "claude2", "stopped")
            with (patch.object(accounts, "read_authoritative_role_map", return_value=changed),
                  patch.object(moves, "pin_member", return_value=True) as pin):
                _ = self.move_role("opus", "claude2", "repeated")
        pin.assert_called_once_with("staff-iris", "producers", "claude1", test_member=False)

    def test_an_open_program_change_of_a_role_continues_and_is_not_only_proved(self) -> None:
        desk = self.live_producer("desk")
        operations = list[str]()

        def switch(row: staff.StaffRow, _record: object, _settings: object, _account: str, operation: str,
                   *_values: object, **_options: object) -> stop_resume.ProfileSwitchResult:
            operations.append(operation)
            return (stop_resume.ProfileSwitchPending("The start waits.") if len(operations) == 1
                    else stop_resume.ProfileSwitchRolledBack(row, "Codex did not start."))

        with (self.live_role(desk), patch.object(stop_resume, "switch_profile", side_effect=switch),
              patch.object(set_model, "_profile_account_proof", return_value=set_model.SessionResult(
                  set_model.SessionState.CONFIRMED, account="codex1")),
              patch.object(moves, "member_pin", return_value=moves.FollowMemberGroup())):
            statuses = [self.move_role("gpt-6.1-sol", "codex1", request).report.get("status") for request in ("one", "two")]
        self.assertEqual(statuses, ["pending", "rolled back"])
        self.assertEqual((len(operations), len(set(operations))), (2, 1))

    def test_a_role_move_reports_a_session_that_is_not_found(self) -> None:
        from scripts.agents import inventory, stop_results

        desk, brain = self.live_producer("desk"), self.live_producer("brain")
        with (self.live_role(desk, brain, ready=""), patch.object(inventory, "listing", return_value=[]), patch.object(stop_resume, "move_sessions", return_value=[
                stop_results.SessionNotFound("staff-brain"), stop_results.SessionNotFound("staff-desk")])):
            result = self.move_role("opus", "claude1", "absent")
        self.assertEqual(result.report["reason"], "brain: no saved session was found; desk: no saved session was found")

    def test_role_default_without_live_sessions_is_saved_for_new_sessions(self) -> None:
        scope, target = moves.ProfileMoveScope("showrunner"), moves.ProfileMoveTarget("fable", "high", "claude1")
        request = uuid4().hex
        with self.live_role(), patch.object(accounts, "move_sessions", side_effect=AssertionError("No session runs.")):
            preview = accounts.preview_move(scope, target, request, pilot=True)
            self.assertEqual((preview["eligible"], preview.get("members")), (True, []))
            result = accounts.apply_move(preview["preview_id"], request, scope=scope, target=target, pilot=True)
            with redirect_stdout(io.StringIO()) as output:
                self.assertEqual(shutdown.main(["set-model", "showrunners", "fable", "high", "--account", "claude1"]), 0)
        self.assertEqual((result.exit_code, result.report.get("status")), (0, "scheduled"), result)
        self.assertEqual(json.loads(output.getvalue())["status"], "scheduled")
        self.assertIn("claude:fable:high", models_registry.parse_registry(self.registry.read_text())["roles"]["showrunner"])

    def test_failed_program_change_of_a_role_keeps_the_old_setting_of_the_session(self) -> None:
        desk = self.live_producer("desk")
        scope, target = moves.ProfileMoveScope("producer"), moves.ProfileMoveTarget("gpt-6.1-sol", "high", "codex1")
        request = uuid4().hex

        def switch(row: staff.StaffRow, _record: object, settings: models_registry.LaunchSettings, account: str, *_values: object,
                   publish_profile: Callable[[], object], verify_profile: Callable[[], None],
                   restore_profile: Callable[[], None], pin_account: bool) -> stop_resume.ProfileSwitchResult:
            self.assertEqual((settings.kind, account, pin_account), ("codex", "codex1", False))
            _ = publish_profile()
            verify_profile()
            self.assertTrue(self.saved_profile().startswith("codex:gpt-6.1-sol:high"))
            restore_profile()
            return stop_resume.ProfileSwitchRolledBack(row, "Codex did not start.")

        with (self.live_role(desk), patch.object(stop_resume, "switch_profile", side_effect=switch),
              patch.object(staff, "authority_snapshot", return_value=staff.StaffSnapshot((desk[0],))),
              patch.object(moves, "member_pin", return_value=moves.FollowMemberGroup())):
            preview = accounts.preview_move(scope, target, request, pilot=True)
            result = accounts.apply_move(preview["preview_id"], request, scope=scope, target=target, pilot=True)
        self.assertEqual((result.report.get("status"), result.report["reason"]), ("rolled back", "desk: Codex did not start."), result)
        roles = models_registry.parse_registry(self.registry.read_text())["roles"]
        self.assertEqual(roles["producer.desk"], "claude:fable:high")
        saved = moves.profile_submission_for_request(request)
        assert saved is not None
        self.assertEqual(json.loads(saved.progress)["rollback_rows"], {
            desk[0].id: {"key": "producer.desk", "previous": "producer.desk=claude:fable:high", "published": ""}})
        self.assertTrue(roles["producer"].startswith("codex:gpt-6.1-sol:high"), roles)

    def parked_writer(self, parent_machine: str = "natedev") -> dict[str, object]:
        from scripts.agents import stop_results

        parent = replace(self.member("desk", "unit"), worktree=staff.PresentWorktree(parent_machine, self.root))
        writer = replace(self.member("writer", "worker"), role=staff.KnownWorkerRole("impl"),
                         parent=staff.ReportsTo(parent.id), worktree=staff.WorktreeUnfilled(),
                         home=staff.SessionHome(self.root / ".codex1"))
        passed: dict[str, object] = {
            "status": "active", "delivery": {"completion_id": "stage"}, "parked_completion_id": "stage",
            "parked_launch": {"thread": writer.current_session, "family": "codex", "model": "gpt-6-astra", "effort": "high"}}
        self.enterContext(self.live_role(ready="codex1"))
        _ = self.enterContext(staff.supplied_snapshot(staff.StaffSnapshot((parent, writer))))
        _ = self.enterContext(patch.object(remote, "local_machine", return_value="natedev"))
        _ = self.enterContext(patch.object(remote, "run_remote", return_value=(0, json.dumps({writer.id: ["absent", ""]}))))
        _ = self.enterContext(patch.object(accounts, "codex_home_label", side_effect=accounts.claude_config_label))
        _ = self.enterContext(patch.object(accounts, "workers_to_restart", return_value=(writer,)))
        _ = self.enterContext(patch.object(accounts, "restart_workers", return_value={
            writer.id: stop_results.ClaudeUp(writer.id, "w1:p1", "codex1")}))
        _ = self.enterContext(patch.object(pane_moves, "run_for_worker", return_value=self.root))
        _ = self.enterContext(patch.object(worker_panes, "worker_pass", return_value=passed))
        return passed

    def save_writer_role(self, effort: str = "high") -> moves.ProfileMoveResult:
        scope, target = moves.ProfileMoveScope("impl"), moves.ProfileMoveTarget("astra", effort, "codex1")
        request = uuid4().hex
        preview = accounts.preview_move(scope, target, request, pilot=True)
        return accounts.apply_move(preview["preview_id"], request, scope=scope, target=target, pilot=True)

    def test_role_confirms_a_parked_worker(self) -> None:
        _ = self.parked_writer()
        result = self.save_writer_role()
        member, = result.report.get("members", [])
        self.assertEqual((member["status"], result.exit_code), ("confirmed", 0), member["reason"])
        self.assertEqual(member.get("observed_profile"), member["profile"])
        self.assertEqual(member.get("observed_account"), "codex1")

    def test_local_role_does_not_ask_the_mac(self) -> None:
        _ = self.parked_writer()
        with patch.object(remote, "run_remote", return_value=(255, "")) as peer:
            result = self.save_writer_role()
        peer.assert_not_called()
        self.assertEqual((result.report.get("status"), result.exit_code), ("confirmed", 0))

    def test_role_asks_the_mac_for_a_worker_of_a_mac_unit(self) -> None:
        _ = self.parked_writer(parent_machine="mac")
        with patch.object(remote, "run_remote", return_value=(255, "")) as peer:
            result = self.save_writer_role()
        peer.assert_called_once_with([set_model.LOCAL_COMMAND, "prove-profile", "codex", "gpt-6-astra", "high",
                                      "staff-writer", "native-writer"], limit=remote.STANDARD_TIME_LIMIT)
        self.assertEqual(result.report.get("status"), "pending")
        self.assertIn("could not check mac: exit 255", result.report["reason"])

    def test_role_schedules_a_worker_that_finished_its_task(self) -> None:
        self.parked_writer()["status"] = "done"
        result = self.save_writer_role()
        self.assertEqual((result.report.get("status"), result.exit_code), ("scheduled", 0))

    def test_role_reports_a_different_parked_effort(self) -> None:
        _ = self.parked_writer()
        result = self.save_writer_role("medium")
        self.assertEqual(result.report.get("status"), "pending")
        self.assertRegex(result.report["reason"], "effort.*high.*medium")

    def test_repeated_save_confirms_a_parked_worker_without_restart(self) -> None:
        passed = self.parked_writer()
        launch = passed.pop("parked_launch")
        first = self.save_writer_role()
        self.assertEqual(first.report.get("status"), "pending")
        passed["parked_launch"] = launch
        with patch.object(accounts, "restart_workers") as restart:
            repeated = self.save_writer_role()
        restart.assert_not_called()
        self.assertEqual(repeated.report.get("operation_id"), first.report.get("operation_id"))
        self.assertEqual(repeated.report.get("status"), "confirmed")

    def test_new_role_move_ends_only_superseded_restarts(self) -> None:
        desk = self.live_producer("desk")
        with (self.live_role(desk), patch.object(stop_resume, "switch_profile",
              return_value=stop_resume.ProfileSwitchPending("The start waits.")),
              patch.object(moves, "member_pin", return_value=moves.FollowMemberGroup())):
            first = self.move_role("gpt-6.1-sol", "codex1", "switch")
            self.assertEqual(first.report.get("status"), "pending")
        with self.live_role(ready="claude1"):
            _ = self.move_role("opus", "claude1", "new-default")
        _ = self.parked_writer()
        earlier = self.save_writer_role("medium")
        self.assertEqual(earlier.report.get("status"), "pending")
        _ = self.save_writer_role()
        later = self.save_writer_role("medium")
        self.assertNotEqual(earlier.report.get("operation_id"), later.report.get("operation_id"))
        saved = {item.request_id: item.result for item in moves.profile_submissions()}
        self.assertFalse(saved["switch"])
        self.assertTrue(saved[earlier.report["request_id"]])
        ended = cast(moves.ModelPreview, json.loads(saved[earlier.report["request_id"]]))
        member, = ended.get("members", [])
        self.assertEqual((member["status"], member["reason"]), ("scheduled", ""))

    def test_worker_role_restarts_its_workers_and_changes_the_account_of_all_workers(self) -> None:
        from scripts.agents import stop_results

        home = staff.SessionHome(self.root / ".codex1")
        writer = replace(self.member("writer", "worker"), role=staff.KnownWorkerRole("impl"), home=home)
        tester = replace(self.member("tester", "worker"), role=staff.KnownWorkerRole("test"), home=home)
        scope, target = moves.ProfileMoveScope("impl"), moves.ProfileMoveTarget("astra", "high", "codex2")
        request, order = uuid4().hex, list[str]()

        def restart_workers(restart: dict[staff.StaffId, str], account: str, **_options: object
                            ) -> dict[staff.StaffId, accounts.SessionMoveOutcome]:
            # The other worker moves to the account and keeps its settings.
            self.assertEqual((account, {row: bool(operation) for row, operation in restart.items()}),
                             ("codex2", {writer.id: True, tester.id: False}))
            order.append("moved")
            return {tester.id: accounts.SessionIdlePaneClosed(tester.id),
                    writer.id: stop_results.ClaudeUp(writer.id, "w1:p1", account)}

        def swap(role: str, account: str, *, worker_moves: str, **_options: object) -> None:
            order.append(f"{role}:{account}:{worker_moves}")

        with (self.live_role(ready="codex2"), staff.supplied_snapshot(staff.StaffSnapshot((writer, tester))),
              patch.object(accounts, "workers_to_restart", return_value=(writer, tester)) as selected,
              patch.object(accounts, "swap", side_effect=swap), patch.object(accounts, "restart_workers", side_effect=restart_workers),
              patch.object(set_model, "_profile_account_proof", return_value=set_model.SessionResult(
                  set_model.SessionState.CONFIRMED, account="codex2"))):
            preview = accounts.preview_move(scope, target, request, pilot=True)
            self.assertEqual([call.args[1:] for call in selected.call_args_list], [("codex2", {writer.id})])
            result = accounts.apply_move(preview["preview_id"], request, scope=scope, target=target, pilot=True)
        self.assertEqual(order, ["workers:codex2:none", "moved"])
        self.assertEqual([(item["member"], item["status"]) for item in result.report.get("members", [])],
                         [("writer", "confirmed"), ("tester", "scheduled")])
        self.assertEqual([item["profile"]["model"] for item in result.report.get("members", [])],
                         ["gpt-6-astra", "gpt-6.1-sol"])

    def test_worker_role_on_the_same_account_restarts_only_its_own_workers(self) -> None:
        home = staff.SessionHome(self.root / ".codex1")
        writer = replace(self.member("writer", "worker"), role=staff.KnownWorkerRole("impl"), home=home)
        tester = replace(self.member("tester", "worker"), role=staff.KnownWorkerRole("test"), home=home)
        scope, target = moves.ProfileMoveScope("impl"), moves.ProfileMoveTarget("astra", "high", "codex1")
        operations = list[str]()

        def restart_workers(restart: dict[staff.StaffId, str], account: str, **_options: object
                            ) -> dict[staff.StaffId, accounts.SessionMoveOutcome]:
            self.assertEqual((account, list(restart)), ("codex1", [writer.id]))
            operations.append(restart[writer.id])
            return {writer.id: accounts.SessionMoveRefused(writer.id, accounts.UnconfirmedMove.CONTINUATION)}

        with (self.live_role(ready="codex1"), staff.supplied_snapshot(staff.StaffSnapshot((writer, tester))),
              patch.object(accounts, "workers_to_restart", return_value=(writer, tester)),
              patch.object(accounts, "swap", side_effect=AssertionError("The account did not change.")),
              patch.object(accounts, "restart_workers", side_effect=restart_workers),
              patch.object(set_model, "_profile_account_proof", return_value=set_model.SessionResult(
                  set_model.SessionState.UNKNOWN))):
            preview = accounts.preview_move(scope, target, "same-account", pilot=True)
            self.assertEqual([item["member"] for item in preview.get("members", [])], ["writer"])
            results = [accounts.apply_move(preview["preview_id"], "same-account", scope=scope, target=target, pilot=True)
                       for _ in range(2)]
        self.assertEqual([result.report.get("status") for result in results], ["pending", "pending"])
        self.assertEqual(len(operations), 2)
        self.assertEqual(len(set(operations)), 1)

    def test_worker_role_on_the_account_of_the_showrunners_saves_the_account_of_the_workers(self) -> None:
        _ = self.registry.write_text(REGISTRY.replace("worker=codex:gpt-6.1-sol:medium", "worker=claude:fable:high"))
        scope, target = moves.ProfileMoveScope("impl"), moves.ProfileMoveTarget("opus", "high", "claude1")
        with (self.live_role(ready="claude1"), patch.object(accounts, "workers_to_restart", return_value=()),
              patch.object(role_map, "write_role_map") as written):
            preview = accounts.preview_move(scope, target, "own-workers-account", pilot=True)
            self.assertEqual((preview.get("actual_account"), preview["account"]), ("claude1", "claude1"))
            result = accounts.apply_move(preview["preview_id"], "own-workers-account", scope=scope, target=target, pilot=True)
        self.assertEqual(result.exit_code, 0, result)
        # The workers do not follow a later move of the showrunners.
        [change] = [cast(role_map.WorkersClaudeRouteChange, call.args[0]) for call in written.call_args_list]
        self.assertEqual(change.account, role_map.claude_workers_route("claude1"))

    def test_live_account_preview_requires_the_running_family_and_model_capacity(self) -> None:
        row = self.member("desk", "showrunner")
        scope = moves.ProfileMoveScope("showrunner", row.id)
        routes = role_map.RoleMap(role_map.StoredGroupSelections(), "codex1")
        _ = self.registry.write_text(REGISTRY.replace("showrunner=claude:opus:medium", "showrunner=claude:fable:medium"))
        with (patch.object(accounts, "read_authoritative_role_map", return_value=routes),
              patch.object(unit_lookup, "observed_session_labels", return_value=session_staff.SessionLabelObservations(())),
              patch.object(restart, "session_launch", side_effect=FileNotFoundError),
              patch.object(accounts, "check_profile_switch_account", return_value=accounts.NamedAccount("claude2", self.root)),
              patch.object(accounts, "profile_account_capacity", return_value=accounts.ProfileAccountCapacity("", ()))):
            for family in ("claude", "codex"):
                member = replace(row, home=staff.SessionHome(self.root / f".{family}1"))
                with self.subTest(family=family), staff.supplied_snapshot(staff.StaffSnapshot((member,))):
                    target = moves.ProfileMoveTarget(account=f"{family}2")
                    if family == "codex":
                        with self.assertRaisesRegex(ValueError, "no configured codex model"):
                            _ = accounts.preview_move(scope, target, uuid4().hex)
                    else:
                        preview = accounts.preview_move(scope, target, uuid4().hex)
                        self.assertFalse(preview["eligible"])
                        self.assertIn("no capacity for fable", preview["reason"])

    def test_retry_checks_fable_capacity_before_starting_a_live_move(self) -> None:
        row = replace(self.member("desk"), home=staff.SessionHome(self.root / ".claude1"))
        scope = moves.ProfileMoveScope("producer", row.id)
        target = moves.ProfileMoveTarget(account="claude2")
        request = uuid4().hex
        choice = accounts.PickReason("claude2", accounts.NoWindow(), accounts.NoWindow(), "ready")
        routes = role_map.RoleMap(role_map.StoredGroupSelections(producers="claude1"), "codex1")
        with (staff.supplied_snapshot(staff.StaffSnapshot((row,))),
              patch.object(accounts, "read_authoritative_role_map", return_value=routes),
              patch.object(accounts, "profile_account_capacity", return_value=accounts.ProfileAccountCapacity("claude2", (choice,))) as capacity,
              patch.object(accounts, "check_profile_switch_account", return_value=accounts.NamedAccount("claude2", self.root / ".claude2")),
              patch.object(unit_lookup, "observed_session_labels", return_value=session_staff.SessionLabelObservations(())),
              patch.object(restart, "session_launch", side_effect=FileNotFoundError),
              patch.object(herdr, "shared_session", return_value="fixture"),
              patch.object(FakeHerdr, "panes", return_value=[]),
              patch.object(accounts, "move_profile_account", return_value=accounts.SessionMoveRefused(row.id, "Offline")) as move):
            preview = accounts.preview_move(scope, target, request)
            first = accounts.apply_move(preview["preview_id"], request, scope=scope, target=target)
            self.assertEqual(first.report.get("status"), "pending")
            self.assertEqual([item.get("short_reason") for item in first.report.get("members", [])], ["Offline."])
            capacity.return_value = accounts.ProfileAccountCapacity("", ())
            retry = accounts.apply_move(preview["preview_id"], request, scope=scope, target=target)
            self.assertIn("no capacity for fable", retry.report["reason"])
            move.assert_called_once()

    def test_account_only_move_uses_the_peer_unit_pane(self) -> None:
        from scripts.agents import stop_results

        parent = self.member("parent", "showrunner")
        row = replace(self.member("desk", "unit"), parent=staff.ReportsTo(parent.id),
                      home=staff.SessionHome(self.root / ".claude1"))
        fixture = FakePane("claude", "Fixture", status="Opus 5.5 medium", account_home=self.root / ".claude1")
        _, pane = self.row(row.name, fixture, member=row)
        destination = accounts.NamedAccount("claude2", self.root / ".claude2")
        self.write_catalog(destination.dir, OPUS_ID)
        self.write_catalog(self.root / ".claude1", OPUS_ID)
        routes = role_map.RoleMap(role_map.StoredGroupSelections(units="claude1"), "codex1")
        choice = accounts.PickReason("claude2", accounts.NoWindow(), accounts.NoWindow(), "ready")
        calls: list[str] = []

        lose_reply = False
        older = False
        replies: list[dict[str, object]] = []

        def move(*_args: object, operation: str, **_options: object) -> list[stop_results.ClaudeUp]:
            calls.append("peer")
            at = datetime.now(timezone.utc)
            member = moves.MoveMemberProgress(moves.MoveMember(row.id, row.name),
                moves.MemberMoved(at, timedelta(), target=destination.label), moves.MoveMemberKind.STAFF)
            progress = moves.MoveProgress(operation, "units", destination.label, "", moves.MoveInitiator.CONSOLE, at, (member,))
            moves.write_move_progress(moves.TrackedMove(progress, moves.own_claim_owner(), at, ended=at))
            fixture.account_home = destination.dir
            return [stop_results.ClaudeUp(row.id, row.name, destination.label)]

        def peer(arguments: list[str], *, limit: remote.RemoteCallLimit) -> tuple[int, str]:
            del limit
            output = io.StringIO()
            with (patch.object(unit_lookup, "observed_session_labels", return_value=session_staff.SessionLabelObservations((pane,))),
                  patch.object(stop_resume, "move_sessions", side_effect=move), redirect_stdout(output)):
                code = set_model.on_remote(arguments[1:])
            if lose_reply and arguments[1] == "move-account":
                return 1, ""
            replies[:] = [cast(dict[str, object], json.loads(line)) for line in output.getvalue().splitlines()]
            if older:
                # An older version sends only the entry of the session.
                return code, "".join(json.dumps({row.id: reply[row.id]}) + "\n" for reply in replies)
            return code, output.getvalue()

        with (staff.supplied_snapshot(staff.StaffSnapshot((parent, row))),
              patch.object(accounts, "read_authoritative_role_map", return_value=routes),
              patch.object(accounts, "profile_account_capacity", return_value=accounts.ProfileAccountCapacity("claude2", (choice,))),
              patch.object(accounts, "check_profile_switch_account", return_value=destination),
              patch.object(restart, "session_launch", side_effect=FileNotFoundError),
              patch.object(unit_lookup, "observed_session_labels", return_value=session_staff.SessionLabelObservations(())),
              patch.object(remote, "run_remote", side_effect=peer)):
            scope = moves.ProfileMoveScope("unit", row.id)
            target = moves.ProfileMoveTarget(account="claude2")
            request = uuid4().hex
            preview = accounts.preview_move(scope, target, request)
            result = accounts.apply_move(preview["preview_id"], request, scope=scope, target=target)
            self.assertEqual(calls, ["peer"])
            self.assertEqual((result.exit_code, result.report.get("observed_account")), (0, "claude2"), result)
            self.assertEqual(result.report.get("observed_profile"), preview["profile"])

            fixture.account_home = self.root / ".claude1"
            request = uuid4().hex
            preview = accounts.preview_move(scope, target, request)
            lose_reply = True
            lost = accounts.apply_move(preview["preview_id"], request, scope=scope, target=target)
            self.assertEqual(lost.report.get("status"), "pending")
            self.assertEqual(calls, ["peer", "peer"])
            lose_reply = False
            fixture.account_home = self.root / ".claude3"
            self.write_catalog(fixture.account_home, OPUS_ID)
            retry = accounts.apply_move(preview["preview_id"], request, scope=scope, target=target)
            self.assertEqual(calls, ["peer", "peer"])
            self.assertEqual(fixture.account_home, self.root / ".claude3")
            self.assertNotEqual(retry.report.get("observed_account"), "claude2")

            fixture.account_home = self.root / ".claude1"
            busy = "Another operation uses this session now."
            for outcome, words, short, older in (
                    (accounts.SessionMoveRefused(row.id, "Offline"), "not moved", "Offline.", False),
                    (moves.MoveWaitingForRow(row.id, "Offline"), "move pending", busy, False),
                    (accounts.SessionMoveRefused(row.id, "Offline"), "not moved", None, True)):
                request = uuid4().hex
                preview = accounts.preview_move(scope, target, request)
                with self.subTest(words, older=older), patch.object(accounts, "move_profile_account", return_value=outcome):
                    refused = accounts.apply_move(preview["preview_id"], request, scope=scope, target=target)
                    self.assertEqual([(item["status"], item["reason"], item.get("short_reason"))
                                      for item in refused.report.get("members", [])],
                                     [("pending", f"{row.id}: {words}: Offline", short)])
                    # An older caller reads exactly these three fields and ignores the other keys.
                    [reply] = replies
                    self.assertEqual(reply[row.id], ["failed", f"{row.id}: {words}: Offline", ""])

    def test_live_worker_refuses_a_timed_move_and_another_codex_account(self) -> None:
        worker = replace(self.member("writer", "worker"), role=staff.KnownWorkerRole("impl"),
                         home=staff.SessionHome(self.root / ".codex1"))
        routes = role_map.RoleMap(role_map.StoredGroupSelections(), "codex1")
        scope = moves.ProfileMoveScope("worker", worker.id)
        target = moves.ProfileMoveTarget("sol", "high", "codex2")
        before = self.registry.read_bytes()
        with (staff.supplied_snapshot(staff.StaffSnapshot((worker,))),
              patch.object(accounts, "read_authoritative_role_map", return_value=routes),
              patch.object(set_model, "_observe", return_value={worker.id: set_model.SessionResult(set_model.SessionState.ABSENT)}),
              patch.object(restart, "session_launch", side_effect=FileNotFoundError)):
            for choice in (target, moves.ProfileMoveTarget(account="codex2")):
                with self.subTest(choice=choice):
                    request = uuid4().hex
                    with self.assertRaisesRegex(ValueError, "Only test members"):
                        _ = accounts.preview_move(scope, choice, request, pilot=True, scheduled=True)
                    preview = accounts.preview_move(scope, choice, request, pilot=True)
                    self.assertFalse(preview["eligible"])
                    with self.assertRaisesRegex(ValueError, "configured worker account codex1"):
                        _ = accounts.apply_move(preview["preview_id"], request, scope=scope, target=choice, pilot=True)
            self.assertEqual(self.registry.read_bytes(), before)

    def test_live_uuid_submission_refuses_a_stale_preview(self) -> None:
        identity = staff.native_id(fixture_runtime_id("live-model-member"))
        member = replace(self.member("live-model-member"), id=identity, name="i1716-live-model-member")
        before = self.registry.read_bytes()
        with patch.object(accounts, "read_authoritative_role_map", return_value=role_map.RoleMap(
                role_map.StoredGroupSelections(producers="claude1"), "codex1")):
            code, output, error = self.invoke("producers", "opus", "high", "--member", identity,
                                             "--request-id", "fixture-request", "--preview-id", "fixture-preview",
                                             absent=(member,))
        self.assertEqual((code, output), (2, ""))
        self.assertEqual(error, "set-model: the preview is stale or belongs to a different request\n")
        self.assertEqual(self.registry.read_bytes(), before)

    def check_group_submission_conflict(self, member: staff.StaffRow,
                                        pane: tuple[staff.StaffRow, unit_lookup.LabeledSession],
                                        args: tuple[str, ...], initial: str, concurrent: str) -> None:
        save = models_registry.save_registry
        _ = self.registry.write_text(initial)
        preview = self.profile_preview(*args, "--dry-run", members=(member,))

        def compete(path: Path, before: str, after: str, description: str, *,
                    edit_latest: Callable[[str], str] | None = None,
                    publish_conditionally: bool = False) -> models_registry.SavedRegistry:
            _ = self.registry.write_text(concurrent)
            return save(path, before, after, description, edit_latest=edit_latest,
                        publish_conditionally=publish_conditionally)

        with patch.object(models_registry, "save_registry", side_effect=compete):
            code, output, error = self.invoke(*args, "--preview-id", preview["preview_id"], panes=(pane,))
        self.assertEqual((code, output), (2, ""))
        self.assertIn("changed after preview", error)
        self.assertEqual(self.registry.read_text(), concurrent)
        self.assertEqual(FakeHerdr.calls, [])

    def test_plain_design_role_commands_save_and_update_live_sessions(self) -> None:
        before = REGISTRY + conf_fixture.APPROVED_MODEL_PROFILES.replace(":xhigh", ":high")
        _ = self.registry.write_text(before)
        _ = self.profile_fixture_git("init", "-b", "main")
        _ = self.profile_fixture_git("add", str(self.registry))
        _ = self.profile_fixture_git("commit", "-m", "Save the design profiles")
        head = self.profile_fixture_git("rev-parse", "HEAD")
        self.write_cache("gpt-6.3-astra")
        for role, key, publish in (
            ("designer", "designer", ""),
            ("reviewer", "design_reviewer", ""),
            ("designers", "designer", ""),
            ("designer", "designer", "later"),
            ("workers", "designer", ""),
        ):
            shared = patch.object(models_registry, "DEFAULT_PATH", self.registry) if publish else nullcontext()
            receipt = "deferred" if publish == "later" else "disabled"
            with (self.subTest(role=role, publish=publish), shared,
                  patch.dict(os.environ, {"HOME": str(self.root), "MODELS_CONFIG_PUBLISH": publish or "0"})):
                _ = self.registry.write_text(before)
                (self.root / "last_success").unlink(missing_ok=True)
                FakeHerdr.calls.clear()
                name = "fixture-design-" + key
                member = replace(self.member(name, "worker"), role=staff.KnownWorkerRole(
                    "astra-designer" if key == "designer" else "astra-reviewer"))
                pane = self.row(name, FakePane("codex", "Fixture history"), member=member)
                if role == "designer":
                    preview = self.profile_preview(role, "astra", "high", "--dry-run", members=())
                    self.assertEqual(preview["key"], key)
                self.assertEqual(self.invoke(role, "astra", "xhigh", panes=(pane,)),
                                 (0, "100 percent\n", f"role default: saved locally\nrole default: publication {receipt}\n"))
                snapshot = models_registry.preview_snapshot()
                profile_role = "reviewer" if key == "design_reviewer" else key
                selected = models_registry.resolve_profile(profile_role, "", "", "", "", snapshot)
                effort = selected.triple.effort
                assert isinstance(effort, models_registry.ConfiguredEffort)
                self.assertEqual((selected.settings.model, selected.triple.model, effort.name),
                                 ("gpt-6.3-astra", "astra", "xhigh"))
                rows = models_registry.parse_registry(self.registry.read_text())
                self.assertEqual(rows["roles"][key], "codex:astra:xhigh")
                self.assertEqual(FakeHerdr.calls, [(name, member.current_session, "/model gpt-6.3-astra --reasoning=xhigh")])
                self.assertEqual(self.profile_fixture_git("rev-parse", "HEAD"), head)

    def test_design_roles_have_the_names_designer_and_reviewer(self) -> None:
        self.assertEqual(set_model.select_role("designer"), set_model.Role("worker", ("astra-designer",)))
        self.assertEqual(set_model.select_role("reviewers"), set_model.Role("worker", ("astra-reviewer",)))
        for word in ("astra-designer", "astra-reviewer"):
            with self.subTest(word=word), self.assertRaises(ValueError) as refused:
                _ = set_model.preview_move(set_model.ProfileMoveScope(word, ""),
                                           set_model.ProfileMoveTarget("sol", "high", "", False), "old-name")
            names = str(refused.exception).partition("Valid roles: ")[2].split(", ")
            self.assertEqual(names[-2:], ["designer", "reviewer"])
            self.assertNotIn(word, names)

    def test_ad_hoc_preview_keeps_account_selection_for_the_job_start(self) -> None:
        role_first = REGISTRY + conf_fixture.APPROVED_MODEL_PROFILES.replace(":xhigh", ":high")
        name = "preview-test-designer"
        designer = replace(self.member(name, "test_worker"), role=staff.KnownWorkerRole("astra-designer"))
        named_key = f"designer.{name}"
        for before, role, member, section, key in (
            (role_first, "designer", name, "roles", named_key),
            (role_first, "designers", "", "roles", "designer"),
        ):
            with (self.subTest(section=section, key=key), patch.dict(os.environ, {"HOME": str(self.root)}),
                  patch.object(role_map, "is_role_map_host", return_value=False),
                  patch.object(role_map, "ssh_role_map", side_effect=AssertionError("read the account authority"))):
                _ = self.registry.write_text(before)
                request = (role, "sol", "medium", "--request-id", PROFILE_FIXTURE + f"next-job-{key}")
                if member:
                    request += ("--member", member)
                preview = self.profile_preview(*request, "--dry-run", members=(designer,) if member else ())
                self.assertTrue(preview["eligible"])
                self.assertEqual((preview["account"], preview["account_verified"]), ("", False))
                self.assertEqual((preview["source"], preview["key"]), (key, key))
                self.assertEqual(self.registry.read_text(), before)
                submitted = self.profile_preview(*request, "--preview-id", preview["preview_id"],
                                                 members=(designer,) if member else ())
                self.assertEqual(submitted, preview)
                after = self.registry.read_text()
                self.assertEqual(registry_rows.changes(before, after),
                                 [registry_rows.RowChange("roles", key, f"{key}=codex:sol:medium")])
        self.assertEqual(FakeHerdr.calls, [])

    def test_checkpoint_rollback_restores_an_override_equal_to_the_default(self) -> None:
        name = "i1716-gomez-8-explicit-rollback"
        member = replace(self.member(name), id=staff.StaffId(name),
                         ownership=staff.RecordedOwnership(1, "claude", remote.local_machine()))
        key = f"producer.{name}"
        _ = write_registry(self.registry, {"roles": {key: "claude:fable:high"}},
                           base_text=REGISTRY + conf_fixture.APPROVED_MODEL_PROFILES)
        original = self.registry.read_text()
        scope = set_model.ProfileMoveScope("producers", member.id)
        target = set_model.ProfileMoveTarget("sol", "high", "codex2")
        request = name + "-request"
        record = staff.StaffSnapshot((member,))
        routes = role_map.RoleMap(role_map.StoredGroupSelections(), "codex2", test=role_map.TestAccounts(codex="codex2"))
        interrupted = False

        def switch(row: staff.StaffRow, _record: staff.StaffSnapshot, _settings: models_registry.LaunchSettings,
                   _account: str, _operation: str, _revision: str, _before: models_registry.LaunchSettings, *,
                   publish_profile: Callable[[], object], restore_profile: Callable[[], None],
                   **_options: object) -> stop_resume.ProfileSwitchRolledBack:
            nonlocal interrupted
            if not interrupted:
                _ = publish_profile()
                interrupted = True
                raise SystemExit("Fixture exit after profile publication.")
            restore_profile()
            return stop_resume.ProfileSwitchRolledBack(row, "Fixture destination failed.")

        with (staff.supplied_snapshot(record),
              patch.object(accounts, "read_authoritative_role_map", return_value=routes),
              patch.object(restart, "prepare_profile_switch"),
              patch.object(stop_resume, "switch_profile", side_effect=switch)):
            preview = accounts.preview_move(scope, target, request)
            self.assertTrue(preview["eligible"], preview)
            with self.assertRaisesRegex(SystemExit, "Fixture exit after profile publication"):
                _ = accounts.apply_move(preview["preview_id"], request, scope=scope, target=target)
            self.assertEqual(registry_rows.values(self.registry.read_text())[("roles", key)],
                             "codex:sol:high, claude:fable:high")
            submission, = (self.root / "profile-move-requests").glob("*.json")
            fields = cast(dict[str, object], json.loads(submission.read_text()))
            self.assertEqual(fields["request_id"], request)
            del fields["progress"]
            _ = submission.write_text(json.dumps(fields))
            result = accounts.apply_move(preview["preview_id"], request, scope=scope, target=target)
        self.assertEqual((result.exit_code, result.report.get("status")), (1, "rolled back"))
        restored = self.registry.read_text()
        self.assertEqual(registry_rows.rows(restored), registry_rows.rows(original))
        _ = self.registry.write_text(restored.replace("producer=claude:fable:high", "producer=claude:opus:medium"))
        owner = models_registry.resolve_profile_owner("producer", member.id, record)
        profile = models_registry.resolve_owned_profile(owner, models_registry.preview_snapshot())
        self.assertEqual((profile.key, profile.settings.model, profile.settings.effort), (f"{key}.model", "fable", "high"))

    def test_i1716_rollback_resumes_the_saved_source_when_its_account_refuses(self) -> None:
        self.check_test_rollback_account(route_changes=False)

    def test_i1716_rollback_uses_the_current_test_route(self) -> None:
        self.check_test_rollback_account(route_changes=True)

    def check_test_rollback_account(self, *, route_changes: bool) -> None:
        fixture = test_stop_resume.StopResumeTests(configuration=test_stop_resume.profile_switch_configuration())
        _ = self.enterContext(patch.object(moves, "store_file", return_value=fixture.root / "moves.jsonl"))
        _ = set_up_fixture(self.addCleanup, fixture)
        machine = remote.local_machine()
        member = fixture_member("test_producer", name="i1716-gomez-8-source-account-refused",
                                worktree=staff.PresentWorktree(machine, fixture.root))
        source_home = staff.SessionHome(fixture.root / ".claude3")
        member = staff.set_home(member.id, source_home)
        member = staff.publish_owner(member, member.current_session, "claude", machine,
                                     started_at=datetime.now(timezone.utc))
        key = f"producer.{member.name}"
        profiles = REGISTRY.replace("sol=gpt-6.1-sol", "sol=gpt-6.2-sol") + conf_fixture.APPROVED_MODEL_PROFILES
        _ = write_registry(self.registry, {"roles": {key: "claude:fable:high"}},
                           base_text=profiles)
        scope = set_model.ProfileMoveScope("producers", member.name)
        target = set_model.ProfileMoveTarget("sol", "high", "codex1")
        request = member.name + "-request"
        fixture.select_launch_account("workers", "codex1")
        set_fixture_test_route(fixture.root, claude="claude3", codex="codex1")
        resumes: list[tuple[staff.SessionHome, tuple[str, ...]]] = []
        expected_home = staff.SessionHome(fixture.root / ".claude4") if route_changes else source_home

        def check_account(family: staff.NativeFamily, label: str, **_options: bool) -> accounts.AccountSelection:
            if route_changes and (family, label) == ("claude", "claude4"):
                return accounts.NamedAccount(label, expected_home.path)
            if (family, label) != ("codex", "codex1"):
                raise accounts.AccountsError(f"Fixture account {label} is ineligible.")
            return accounts.CodexWorkersAccount(label, fixture.root / ".codex1")

        def start(launch: restart.ProfileSwitchLaunch, pane: str, client: herdr.Herdr, *,
                  started_at: datetime) -> restart.ProvedSwitchDestination:
            self.assertIs(client, fixture.client)
            if launch.settings.kind == "codex":
                if route_changes:
                    set_fixture_test_route(fixture.root, claude="claude4", codex="codex1")
                raise restart.ProfileDestinationNotStarted("Fixture destination did not start.")
            resumes.append((launch.home, launch.arguments[:2]))
            proof = staff.NativeOwnerStart(launch.settings.kind, machine, started_at)
            return restart.ProvedSwitchDestination(member.current_session, pane, proof)

        with (patch.object(accounts, "check_profile_switch_account", side_effect=check_account),
              patch.object(stop_resume, "stop", return_value=stop_resume.Stopped(member.current_session, 123)),
              patch.object(herdr, "read_conversation", return_value=herdr.StoppedConversation()),
              patch.object(state_backup_peer, "preflight_for_switch", return_value=None),
              patch.object(state_backup_peer, "export_for_switch", return_value=None),
              patch.object(restart, "profile_switch_pane", side_effect=["w1:p6", "w1:p2"]),
              patch.object(fixture.client, "command_terminal", side_effect={"w1:p6": "terminal-w1:p6", "w1:p2": "terminal-w1:p2"}.get),
              patch.object(restart, "start_profile_destination", new=start),
              patch.object(restart, "resume_profile_work", return_value=herdr.PromptSubmitted(datetime.now(timezone.utc)))):
            preview = accounts.preview_move(scope, target, request)
            result = accounts.apply_move(preview["preview_id"], request, scope=scope, target=target)

        self.assertEqual((result.exit_code, result.report.get("status")), (1, "rolled back"), result.report)
        self.assertEqual(resumes, [(expected_home, ("--resume", member.current_session))])
        owner = staff.resolve_owner(staff.authority_snapshot(), member.id)
        assert isinstance(owner, staff.StaffOwner), owner
        self.assertEqual((owner.native_session, owner.family, owner.generation), (member.current_session, "claude", 2))
        self.assertEqual(registry_rows.values(self.registry.read_text())[("roles", key)], "claude:fable:high")

    def test_rollback_restores_a_producer_before_its_source_starts(self) -> None:
        self.check_rollback_source_start("producer")

    def test_rollback_restores_a_showrunner_before_its_source_starts(self) -> None:
        self.check_rollback_source_start("showrunner")

    def test_rollback_restores_a_unit_before_its_source_starts(self) -> None:
        self.check_rollback_source_start("unit")

    def test_rollback_restores_a_worker_before_its_source_starts(self) -> None:
        self.check_rollback_source_start("worker")

    def check_rollback_source_start(self, role: str) -> None:
        """Run the Accounts start check for a source of each family, then for a second try after a failed start."""
        for family in ("claude", "codex"):
            with self.subTest(source=family), ExitStack() as scope:
                self.check_rollback_source_family(role, family, scope)

    def profile_switch_member(self, role: str, stack: ExitStack) -> tuple[test_stop_resume.StopResumeTests, staff.StaffRow]:
        """Publish a test member of this role. A worker shares its folder with its unit."""
        from scripts.direct import pass_record
        from scripts.lib import unit_runs

        fixture = test_stop_resume.StopResumeTests(configuration=test_stop_resume.profile_switch_configuration())
        _ = stack.enter_context(patch.object(moves, "store_file", return_value=fixture.root / "moves.jsonl"))
        _ = set_up_fixture(stack.callback, fixture)
        machine = remote.local_machine()
        place = staff.PresentWorktree(machine, fixture.root)
        document = fixture.root / "production.md"
        _ = document.write_text("# Fixture production\n")
        _ = subprocess.run(["git", "init", "-q", str(fixture.root)], check=True, capture_output=True)
        fresh = lambda: str(uuid4())
        if role == "producer":
            member = fixture_member("test_producer", name="i1716-rollback-producer", worktree=place, runtime_id=fresh())
        else:
            member = fixture_member("test_showrunner", name="i1716-rollback-showrunner",
                                    doc=staff.LiveDoc(machine, document), runtime_id=fresh())
        if role in ("unit", "worker"):
            member = fixture_member("test_unit", name="i1716-rollback-director", parent=member.id, worktree=place,
                                    runtime_id=fresh())
        if role == "worker":
            run = fixture.root / "rollback-run"
            run.mkdir()
            pass_record.write_state(run, {unit_runs.OWNER_FIELD: member.id, "open_phases": []})
            _ = staff.set_run(member.id, staff.OpenRun(run))
            member = fixture_member("test_worker", name="i1716-rollback-worker", parent=member.id, runtime_id=fresh())
            member = staff.set_worker_role(member.id, staff.KnownWorkerRole("fix"))
        return fixture, member

    def check_rollback_source_family(self, role: str, family: staff.NativeFamily, stack: ExitStack) -> None:
        fixture, member = self.profile_switch_member(role, stack)
        machine = remote.local_machine()
        homes = {"claude": fixture.root / ".claude3", "codex": fixture.root / ".codex1"}
        labels = {"claude": "claude3", "codex": "codex1"}
        profiles = {"claude": ("opus", "high"), "codex": ("sol", "high")}
        other: staff.NativeFamily = "codex" if family == "claude" else "claude"
        member = staff.set_home(member.id, staff.SessionHome(homes[family]))
        member = staff.publish_owner(member, member.current_session, family, machine, started_at=datetime.now(timezone.utc))
        key = models_registry.resolve_profile_owner(role, member.id, staff.authority_snapshot()).key.removesuffix(".model")
        source_row = f"{family}:{':'.join(profiles[family])}"
        _ = write_registry(self.registry, {"roles": {key: source_row}},
                           base_text=REGISTRY.replace("sol=gpt-6.1-sol", "sol=gpt-6.2-sol") + conf_fixture.APPROVED_MODEL_PROFILES)
        original = registry_rows.rows(self.registry.read_text())
        fixture.select_launch_account("workers", "codex1")
        set_fixture_test_route(fixture.root, claude="claude3", codex="codex1")
        starts: list[str] = []

        def check_account(tool: staff.NativeFamily, label: str, **_options: bool) -> accounts.AccountSelection:
            self.assertEqual(label, labels[tool])
            return accounts.CodexWorkersAccount(label, homes[tool]) if tool == "codex" else accounts.NamedAccount(label, homes[tool])

        def start(launch: restart.ProfileSwitchLaunch, pane: str, _client: herdr.Herdr, *,
                  started_at: datetime) -> restart.ProvedSwitchDestination:
            if launch.settings.kind == other:
                raise restart.ProfileDestinationNotStarted("Fixture destination did not start.")
            with patch.object(os, "execvpe", side_effect=SystemExit(0)) as execute, self.assertRaises(SystemExit):
                _ = accounts.exec_prepared_agent(launch.settings.kind, launch.settings.kind, list(launch.arguments),
                                                 {**os.environ, **launch.environment, "STAFF_ID": member.id})
            execute.assert_called_once()
            starts.append(launch.settings.kind)
            if len(starts) == 1:
                raise restart.ProfileDestinationNotStarted("Fixture source did not start.")
            proof = staff.NativeOwnerStart(launch.settings.kind, machine, started_at)
            return restart.ProvedSwitchDestination(member.current_session, pane, proof)

        for patcher in (
                patch.object(accounts, "check_profile_switch_account", side_effect=check_account),
                patch.object(stop_resume, "stop", return_value=stop_resume.Stopped(member.current_session, 123)),
                patch.object(herdr, "read_conversation", return_value=herdr.StoppedConversation()),
                patch.object(state_backup_peer, "preflight_for_switch", return_value=None),
                patch.object(state_backup_peer, "export_for_switch", return_value=None),
                patch.object(restart, "profile_switch_pane", side_effect=["w1:p6", "w1:p2"]),
                patch.object(fixture.client, "command_terminal", side_effect="terminal-{}".format),
                patch.object(restart, "start_profile_destination", new=start),
                patch.object(restart, "resume_profile_work", return_value=herdr.PromptSubmitted(datetime.now(timezone.utc)))):
            _ = stack.enter_context(patcher)
        scope = set_model.ProfileMoveScope(role, member=member.id)
        target = set_model.ProfileMoveTarget(*profiles[other], labels[other])
        request = member.name + "-request"
        preview = accounts.preview_move(scope, target, request)
        self.assertTrue(preview["eligible"], preview)
        results = [accounts.apply_move(preview["preview_id"], request, scope=scope, target=target) for _ in range(2)]
        self.assertEqual([result.report.get("status") for result in results], ["pending", "rolled back"],
                         [result.report for result in results])
        self.assertIn("Fixture source did not start.", results[0].report.get("reason", ""))
        self.assertEqual(starts, [family, family])
        owner = staff.resolve_owner(staff.authority_snapshot(), member.id)
        assert isinstance(owner, staff.StaffOwner), owner
        self.assertEqual((owner.native_session, owner.family, owner.generation), (member.current_session, family, 2))
        self.assertEqual(registry_rows.rows(self.registry.read_text()), original)

    LIVE_PROFILES: ClassVar[dict[staff.NativeFamily, tuple[str, str]]] = {"claude": ("opus", "high"), "codex": ("sol", "high")}

    @contextmanager
    def live_move_world(self, kind: staff.Kind, family: staff.NativeFamily, *, default: str = ""
                        ) -> Generator[tuple[test_stop_resume.LiveSwitchWorld, str]]:
        """Run one live member with its own model row. Give the key of that row too."""
        with ExitStack() as stack:
            fixture = test_stop_resume.StopResumeTests(configuration=test_stop_resume.profile_switch_configuration())
            _ = stack.enter_context(patch.object(moves, "store_file", return_value=fixture.root / "moves.jsonl"))
            _ = set_up_fixture(stack.callback, fixture)
            world = test_stop_resume.LiveSwitchWorld(fixture, kind, family, name=f"l2400-move-{kind}")
            key = models_registry.resolve_profile_owner(kind, world.member.id, staff.authority_snapshot()).key.removesuffix(".model")
            roles = {key: f"{family}:{':'.join(self.LIVE_PROFILES[family])}"}
            if default:
                roles[kind] = default
            _ = write_registry(self.registry, {"roles": roles},
                               base_text=REGISTRY.replace("sol=gpt-6.1-sol", "sol=gpt-6.2-sol") + conf_fixture.APPROVED_MODEL_PROFILES)
            fixture.select_launch_account("workers", "codex1")
            fixture.select_launch_account(role_map.member_account_role(moves.member_group(world.member), "claude"), "claude3")

            def capacity(tool: staff.NativeFamily, *_: object) -> accounts.ProfileAccountCapacity:
                label = world.account(tool).label
                return accounts.ProfileAccountCapacity(
                    label, (accounts.PickReason(label, accounts.NoWindow(), accounts.NoWindow(), "ready"),))

            _ = stack.enter_context(patch.object(accounts, "profile_account_capacity", side_effect=capacity))
            _ = stack.enter_context(world.connected())
            yield world, key

    def model_row(self, key: str) -> str:
        return models_registry.parse_registry(self.registry.read_text())["roles"].get(key, "")

    def live_command(self, world: test_stop_resume.LiveSwitchWorld, family: staff.NativeFamily, *, account: bool = True,
                     remove: bool = False, dry_run: bool = False) -> tuple[int, set_model.ModelPreview, str]:
        output, errors = io.StringIO(), io.StringIO()
        model, effort = ("", "") if remove else self.LIVE_PROFILES[family]
        with redirect_stdout(output), redirect_stderr(errors):
            code = set_model.run(world.member.kind + "s", model, effort, member=world.member.id,
                                 account=world.account(family).label if account and not remove else "",
                                 dry_run=dry_run, remove_override=remove)
        return code, cast(set_model.ModelPreview, json.loads(output.getvalue())), errors.getvalue()

    def assert_live_launch(self, world: test_stop_resume.LiveSwitchWorld, family: staff.NativeFamily) -> None:
        launch = world.launches[-1]
        self.assertEqual((launch.settings.kind, launch.settings.effort, launch.home),
                         (family, "high", staff.SessionHome(world.account(family).home)))
        self.assertIn(launch.settings.model, " ".join(launch.arguments))

    def test_one_move_changes_the_model_effort_and_account_of_a_live_member(self) -> None:
        for kind in LIVE_DIRECTOR_KINDS:
            for source in self.LIVE_PROFILES:
                with self.subTest(kind=kind, source=source), self.live_move_world(kind, source) as (world, key):
                    other: staff.NativeFamily = "codex" if source == "claude" else "claude"
                    # The second Move goes the other way.
                    for family in (other, source):
                        code, report, _errors = self.live_command(world, family)
                        self.assertEqual((code, report.get("status")), (0, "confirmed"), report)
                        world.assert_settled(world.row.current_session, family)
                        self.assertTrue(self.model_row(key).startswith(f"{family}:{':'.join(self.LIVE_PROFILES[family])}"))
                        self.assert_live_launch(world, family)
                        group = role_map.member_account_role(moves.member_group(world.row), family)
                        pin = moves.member_pin(world.member.id, group, test_member=False)
                        assert not isinstance(pin, moves.FollowMemberGroup), pin
                        self.assertEqual(pin.label, world.account(family).label)
                    self.assertEqual((world.row.id, world.row.name, world.row.parent),
                                     (world.member.id, world.member.name, world.member.parent))
                    self.assertEqual(len(world.launches), 2)

    def test_the_accounts_page_request_changes_the_program_of_a_live_member(self) -> None:
        for kind in LIVE_DIRECTOR_KINDS:
            for source in self.LIVE_PROFILES:
                other: staff.NativeFamily = "codex" if source == "claude" else "claude"
                with self.subTest(kind=kind, source=source), self.live_move_world(kind, source) as (world, _key):
                    profile = f"{other}:{':'.join(self.LIVE_PROFILES[other])}"
                    [row] = save_program_move(
                        program_move(kind + "s", world.member.id, profile, world.account(other).label), uuid4().hex)
                    self.assertEqual((row["state"], row["reason"]), ("proved", ""), row)
                    self.assertNotEqual(world.row.current_session, world.member.current_session)
                    world.assert_settled(world.row.current_session, other)
                    self.assert_live_launch(world, other)

    def test_a_model_and_account_command_keeps_the_same_program_and_conversation(self) -> None:
        from scripts.agents import stop_results

        ready = accounts.PickReason("claude2", accounts.NoWindow(), accounts.NoWindow(), "ready")
        for kind in LIVE_DIRECTOR_KINDS:
            with self.subTest(kind=kind), self.live_move_world(kind, "claude") as (world, key):
                selected = ["claude3"]

                def proof(*_: object) -> set_model.SessionResult:
                    return set_model.SessionResult(set_model.SessionState.CONFIRMED, account=selected[-1])

                def move(row: staff.StaffRow, _record: staff.StaffSnapshot, account: str, *_: object) -> stop_results.ClaudeUp:
                    selected.append(account)
                    return stop_results.ClaudeUp(row.current_session, "w1:p1", account)

                output = io.StringIO()
                destination = accounts.NamedAccount("claude2", world.case.root / ".claude2")
                with (patch.object(accounts, "profile_account_capacity",
                                   return_value=accounts.ProfileAccountCapacity("claude2", (ready,))),
                      patch.object(accounts, "check_profile_switch_account", return_value=destination),
                      patch.object(accounts, "move_profile_account", side_effect=move),
                      patch.object(set_model, "_profile_account_proof", side_effect=proof),
                      patch.object(set_model, "_checks", return_value=set_model.ScreenChecks(0, 30)),
                      patch.object(set_model, "_update_sessions", return_value={
                          world.member.id: set_model.SessionResult(set_model.SessionState.CONFIRMED)}),
                      redirect_stdout(output)):
                    code = set_model.run(kind + "s", "fable", "high", member=world.member.id, account="claude2")
                report = cast(set_model.ModelPreview, json.loads(output.getvalue()))
                self.assertEqual((code, report.get("status"), report.get("observed_account")), (0, "confirmed", "claude2"), report)
                self.assertEqual(self.model_row(key), "claude:fable:high")
                self.assertEqual((selected, world.launches, world.stopped), (["claude3", "claude2"], [], []))
                self.assertEqual(world.row.current_session, world.member.current_session)

    def test_remove_moves_a_live_member_to_the_program_of_its_default(self) -> None:
        for kind in LIVE_DIRECTOR_KINDS:
            for source in self.LIVE_PROFILES:
                other: staff.NativeFamily = "codex" if source == "claude" else "claude"
                default = f"{other}:{':'.join(self.LIVE_PROFILES[other])}"
                with (self.subTest(kind=kind, source=source),
                      self.live_move_world(kind, source, default=default) as (world, key)):
                    _code, preview, errors = self.live_command(world, other, remove=True, dry_run=True)
                    self.assertIn("A new conversation starts. It reads the old conversation first.", errors.splitlines())
                    self.assertEqual(preview["account"], world.account(other).label)
                    self.assertEqual(world.launches, [])
                    code, report, _errors = self.live_command(world, other, remove=True)
                    self.assertEqual((code, report.get("status")), (0, "confirmed"), report)
                    world.assert_settled(world.row.current_session, other)
                    self.assertNotEqual(world.row.current_session, world.member.current_session)
                    self.assertEqual(self.model_row(key), "")
                    self.assert_live_launch(world, other)

    def test_remove_with_the_same_program_keeps_the_live_conversation(self) -> None:
        for kind in LIVE_DIRECTOR_KINDS:
            with (self.subTest(kind=kind), self.live_move_world(kind, "claude", default="claude:fable:medium") as (world, _key),
                  patch.object(set_model, "_apply_prepared_profile", return_value=0) as apply):
                _code, preview, errors = self.live_command(world, "claude", remove=True, dry_run=True)
                self.assertEqual((preview["profile"]["family"], preview["profile"]["model"]), ("claude", "fable"))
                self.assertNotIn("A new conversation starts", errors)
                self.assertEqual(set_model.run(kind + "s", "", "", member=world.member.id, remove_override=True), 0)
                apply.assert_called_once()
                self.assertEqual((world.launches, world.stopped), ([], []))
                self.assertEqual(world.row, world.member)

    def test_the_same_command_continues_an_open_live_move(self) -> None:
        for kind in LIVE_DIRECTOR_KINDS:
            with self.subTest(kind=kind):
                self.check_open_live_move(kind, remove=False)

    def test_the_same_command_continues_an_open_live_remove(self) -> None:
        self.check_open_live_move("unit", remove=True)

    def check_open_live_move(self, kind: staff.Kind, *, remove: bool) -> None:
        with self.live_move_world(kind, "claude", default="codex:sol:high" if remove else "") as (world, key):
            before = self.model_row(key)
            world.refuse_start |= {"claude", "codex"}
            code, report, _errors = self.live_command(world, "codex", remove=remove)
            self.assertEqual((code, report.get("status")), (1, "pending"), report)
            self.assertIsInstance(world.claim, moves.MemberMoveClaim)
            world.refuse_start.clear()
            code, second, _errors = self.live_command(world, "codex", remove=remove)
            self.assertEqual((code, second.get("status"), second.get("operation_id")),
                             (1, "rolled back", report.get("operation_id")), second)
            world.assert_settled(world.member.current_session, "claude")
            self.assertEqual(self.model_row(key), before)
            code, third, _errors = self.live_command(world, "codex", remove=remove)
            self.assertEqual((code, third.get("status")), (0, "confirmed"), third)
            world.assert_settled(world.row.current_session, "codex")

    def test_a_stopped_live_move_continues_after_the_new_session_is_published(self) -> None:
        for source in self.LIVE_PROFILES:
            other: staff.NativeFamily = "codex" if source == "claude" else "claude"
            with (self.subTest(source=source), self.live_move_world("unit", source) as (world, _key)):
                with (patch.object(staff, "end_live_switch", side_effect=SystemExit("Fixture stop.")),
                      self.assertRaisesRegex(SystemExit, "Fixture stop")):
                    _ = self.live_command(world, other)
                code, report, _errors = self.live_command(world, other)
                self.assertEqual((code, report.get("status")), (0, "confirmed"), report)
                world.assert_settled(world.row.current_session, other)
                self.assertEqual(len(world.launches), 1)

    def test_a_paused_live_member_saves_its_model_row_and_account(self) -> None:
        for kind in LIVE_DIRECTOR_KINDS:
            for source in self.LIVE_PROFILES:
                other: staff.NativeFamily = "codex" if source == "claude" else "claude"
                with self.subTest(kind=kind, source=source), self.live_move_world(kind, source) as (world, key):
                    world.end_session()
                    _ = staff.pause(str(world.member.id), "fixture", keep_workers=True)
                    code, report, _errors = self.live_command(world, other)
                    self.assertEqual((code, report.get("status")), (0, "scheduled"), report)
                    self.assertTrue(self.model_row(key).startswith(other + ":"))
                    group = role_map.member_account_role(moves.member_group(world.row), other)
                    pin = moves.member_pin(world.member.id, group, test_member=False)
                    assert not isinstance(pin, moves.FollowMemberGroup), pin
                    self.assertEqual(pin.label, world.account(other).label)
                    self.assertEqual((world.launches, world.stopped), ([], []))
                    self.assertEqual(world.row.current_session, world.member.current_session)

    def test_a_repeat_for_a_paused_live_member_keeps_the_first_model_row(self) -> None:
        for source in self.LIVE_PROFILES:
            other: staff.NativeFamily = "codex" if source == "claude" else "claude"
            source_settings = models_registry.LaunchSettings(source, *self.LIVE_PROFILES[source], "")
            with (self.subTest(source=source), self.live_move_world("unit", source) as (world, key),
                  patch.object(member_launch, "saved_launch_settings", return_value=source_settings)):
                before = self.model_row(key)
                world.end_session()
                _ = staff.pause(str(world.member.id), "fixture", keep_workers=True)
                with (patch.object(moves, "pin_member", side_effect=SystemExit("Fixture stop.")),
                      self.assertRaisesRegex(SystemExit, "Fixture stop")):
                    _ = self.live_command(world, other)
                self.assertTrue(self.model_row(key).startswith(other + ":"))
                for _attempt in range(2):
                    code, report, _errors = self.live_command(world, other)
                    self.assertEqual((code, report.get("status")), (0, "scheduled"), report)
                world.refuse_start.add(other)
                with redirect_stderr(io.StringIO()):
                    _ = stop_resume.resume(str(world.member.id))
                self.assertEqual(self.model_row(key), before)
                world.assert_settled(world.member.current_session, source)

    def test_a_pause_during_a_live_move_names_the_command_that_finishes_it(self) -> None:
        with self.live_move_world("unit", "claude") as (world, _key):
            with (patch.object(restart, "start_profile_destination", side_effect=ValueError("Fixture start is unknown.")),
                  self.subTest(step="open")):
                code, report, _errors = self.live_command(world, "codex")
                self.assertEqual((code, report.get("status")), (1, "pending"), report)
            _ = staff.pause(str(world.member.id), "fixture", keep_workers=True)
            code, report, _errors = self.live_command(world, "codex")
            text = report.get("reason", "")
            self.assertEqual((code, text), (1, "the member paused during the switch. To finish the move, "
                                               + f"run `agents resume {world.member.name}`."))
            [member] = report.get("members", [])
            self.assertEqual(member.get("short_reason"), "The session paused during the move.")
            options = shutdown._parse_command(shlex.split(text.split("`")[1])[1:])  # pyright: ignore[reportPrivateUsage]
            self.assertEqual(options.command, "resume")

    def test_a_confirmed_live_move_reports_the_note_of_the_switch(self) -> None:
        with self.live_move_world("unit", "claude") as (world, _key):
            note = "cannot read the unread messages of the old session: Fixture refusal."
            with patch.object(stop_resume, "switch_profile", return_value=stop_resume.ProfileSwitchConfirmed(world.member, note)):
                code, report, _errors = self.live_command(world, "codex")
            self.assertEqual((code, report.get("status"), report.get("reason")), (0, "confirmed", note))

    def test_a_live_move_uses_the_saved_launch_when_no_row_has_its_program(self) -> None:
        saved = models_registry.LaunchSettings("codex", "gpt-6.2-sol", "medium", "")
        with (self.live_move_world("unit", "codex") as (world, key),
              patch.object(member_launch, "saved_launch_settings", return_value=saved)):
            text = registry_rows.replay(self.registry.read_text(), [registry_rows.RowChange("roles", key, "")], False)
            _ = self.registry.write_text(text)
            _code, preview, _errors = self.live_command(world, "claude", dry_run=True)
            self.assertEqual(preview["actual_profile"], {"family": "codex", "model": "gpt-6.2-sol", "effort": "medium"})
            code, report, _errors = self.live_command(world, "claude")
            self.assertEqual((code, report.get("status")), (0, "confirmed"), report)

    def test_a_live_member_cannot_schedule_a_move(self) -> None:
        for kind in LIVE_DIRECTOR_KINDS:
            with self.subTest(kind=kind), self.live_move_world(kind, "claude") as (world, _key):
                for target in (moves.ProfileMoveTarget("sol", "high", "codex1"), moves.ProfileMoveTarget(account="claude3")):
                    with self.assertRaisesRegex(ValueError, "^Only test members can schedule a move\\.$"):
                        _ = accounts.preview_move(moves.ProfileMoveScope(kind, world.member.id), target, uuid4().hex, scheduled=True)

    def test_a_live_move_names_an_account_without_capacity(self) -> None:
        with (self.live_move_world("producer", "claude") as (world, _key),
              patch.object(accounts, "profile_account_capacity", return_value=accounts.ProfileAccountCapacity("", ()))):
            _code, preview, _errors = self.live_command(world, "codex", dry_run=True)
            with self.assertRaises(ValueError) as refused:
                _ = self.live_command(world, "codex")
        text = preview["reason"]
        self.assertEqual(str(refused.exception), text)
        self.assertEqual(text, f"codex1: no capacity for {preview['profile']['model']}. To see the accounts, run `agents status`. "
                               + "Then move again with a different account.")
        options = shutdown._parse_command(shlex.split(text.split("`")[1])[1:])  # pyright: ignore[reportPrivateUsage]
        self.assertEqual(options.command, "status")

    def test_a_claude_switch_start_finds_the_worker_in_a_folder_of_its_unit(self) -> None:
        start_agent = herdr.Herdr.start_agent  # The client of the fixture replaces it.
        stack = self.enterContext(ExitStack())
        fixture, member = self.profile_switch_member("worker", stack)
        machine = remote.local_machine()
        unit = staff.authority_snapshot().unit_by_worktree(machine, fixture.root)
        assert unit is not None
        self.assertEqual(member.parent, staff.ReportsTo(unit.id))
        _ = write_registry(self.registry, {"roles": {f"unit.{unit.name}": "codex:sol:high", f"worker.{member.id}": "claude:opus:high"}},
                           base_text=REGISTRY + conf_fixture.APPROVED_MODEL_PROFILES)
        set_fixture_test_route(fixture.root, claude="claude3", codex="codex1")
        session = str(uuid4())
        configured = member_launch.configured_launch(member.id, worker_family="claude")
        commands: list[list[str]] = []

        def start(_name: str, _pane: str, _kind: str, _terminal: str, command: list[str], *_: object) -> None:
            commands.append(command)

        client = fixture.client
        place = herdr.ProfileSwitchPaneLaunch("w1:p2", "terminal-w1:p2")
        missing = herdr_types.HerdrFailure("no agent", "agent_not_found")
        with (patch.object(herdr, "read_conversation", return_value=herdr.StoppedConversation()),
              patch.object(client, "start_agent", new=partial(start_agent, client)), patch.object(client, "run_in_pane"),
              patch.object(client, "result", side_effect=missing),
              patch.object(client, "_start_in_shell", side_effect=start)):
            launched = herdr.launch_prepared_agent(client.session, place, herdr.PreparedAgentEnvironment(fixture.root, {}), "claude",
                ["--session-id", session], herdr.NoOpeningPrompt(), 1000, agent=member.id, client=client, configured=configured)
        self.assertEqual(len(commands), 1, launched)
        command = commands[0][1:]
        previous = Path.cwd()
        self.addCleanup(os.chdir, previous)
        os.chdir(fixture.root)
        with patch.object(os, "execvpe", side_effect=SystemExit(0)) as execute, self.assertRaises(SystemExit):
            _ = nix_env.main(command)
        arguments = cast(list[str], execute.call_args.args[1])
        self.assertEqual(arguments[arguments.index("--session-id") + 1], session)
        self.assertEqual(arguments[arguments.index("--model") + 1], configured.model)

    def test_next_set_model_completes_the_switch_claim_after_host_loss(self) -> None:
        fixture = test_stop_resume.StopResumeTests(configuration=test_stop_resume.profile_switch_configuration())
        _ = self.enterContext(patch.object(moves, "store_file", return_value=fixture.root / "moves.jsonl"))
        _ = set_up_fixture(self.addCleanup, fixture)
        machine = remote.local_machine()
        member = fixture_member("test_producer", name="i1716-gomez-8-switch-host-loss",
                                worktree=staff.PresentWorktree(machine, fixture.root))
        member = staff.set_home(member.id, staff.SessionHome(fixture.root / ".claude3"))
        started = datetime.now(timezone.utc)
        member = staff.publish_owner(member, member.current_session, "claude", machine, started_at=started)
        owner = staff.resolve_owner(staff.snapshot(), member.id)
        assert isinstance(owner, staff.StaffOwner), owner
        destination = staff.native_id(fixture_runtime_id(member.name + "-destination"))
        profiles = REGISTRY.replace("sol=gpt-6.1-sol", "sol=gpt-6.2-sol") + conf_fixture.APPROVED_MODEL_PROFILES
        _ = write_registry(self.registry, base_text=profiles)
        fixture.select_launch_account("workers", "codex2")
        set_fixture_test_route(fixture.root, claude="claude3", codex="codex1")
        account = accounts.CodexWorkersAccount("codex1", fixture.root / ".codex1")
        watchdog = unit_watchdog._restart  # pyright: ignore[reportPrivateUsage]

        def proved_start(launch: restart.ProfileSwitchLaunch, pane: str, _client: herdr.Herdr, *,
                         started_at: datetime) -> restart.ProvedSwitchDestination:
            self.assertEqual((launch.settings.kind, launch.home), ("codex", staff.SessionHome(account.home)))
            self.assertIn("gpt-6.2-sol", launch.arguments)
            return restart.ProvedSwitchDestination(destination, pane, staff.NativeOwnerStart("codex", machine, started_at))

        arguments = ("producers", "sol", "high")
        output = io.StringIO()
        with (patch.object(accounts, "check_profile_switch_account", return_value=account),
              patch.object(stop_resume, "stop", return_value=stop_resume.NotRunning(member.current_session)) as stop,
              patch.object(herdr, "read_conversation", return_value=herdr.StoppedConversation()),
              patch.object(state_backup_peer, "preflight_for_switch", return_value=None),
              patch.object(state_backup_peer, "export_for_switch", return_value=None),
              patch.object(state_backup_peer, "restore_for_switch", return_value=None),
              patch.object(restart, "profile_switch_pane", return_value="w1:p6"),
              patch.object(fixture.client, "command_terminal", return_value="terminal-w1:p6"),
              patch.object(restart, "start_profile_destination", side_effect=proved_start) as start,
              patch.object(restart, "resume_profile_work", return_value=herdr.PromptSubmitted(started)) as resume_work,
              redirect_stdout(output)):
            with (patch.object(restart, "export_profile_work", side_effect=SystemExit("Fixture member host stopped.")),
                  self.assertRaisesRegex(SystemExit, "Fixture member host stopped")):
                _ = set_model.run(*arguments, member=member.name, account="codex1")
            claim = moves.read_member_move_claims(member.id).admitted
            assert isinstance(claim, moves.MemberMoveClaim), claim
            self.assertIs(claim.request.driver, moves.ProfileFamilyMove.SWITCH)

            with (patch.object(unit_watchdog, "local_machine", return_value=machine),
                  patch.object(sessions, "session_liveness", return_value=sessions.SessionNotLive()),
                  patch.object(stop_resume, "resume") as resume,
                  patch.object(stop_resume, "move_sessions") as move_sessions):
                self.assertEqual(watchdog("codex1", member.current_session, member.id, owner.generation),
                                 unit_watchdog.RecoveryPending())
            resume.assert_not_called()
            move_sessions.assert_not_called()
            stop.assert_not_called()
            start.assert_not_called()
            resume_work.assert_not_called()
            self.assertEqual(moves.read_member_move_claims(member.id).admitted, claim)

            code = set_model.run(*arguments, member=member.name, account="codex1")

        self.assertEqual(code, 0, output.getvalue())
        report = cast(set_model.ModelPreview, json.loads(output.getvalue()))
        self.assertEqual((report.get("status"), report.get("operation_id")), ("confirmed", claim.request.operation))
        self.assertIs(moves.read_member_move_claims(member.id).admitted, moves.NoAdmittedMemberMove.NONE)
        moved = staff.resolve_owner(staff.authority_snapshot(), member.id)
        assert isinstance(moved, staff.StaffOwner), moved
        self.assertEqual((moved.native_session, moved.family, moved.generation), (destination, "codex", owner.generation + 1))
        start.assert_called_once()
        resume_work.assert_called_once()

    def test_worker_group_retains_all_switch_claims_until_the_group_succeeds(self) -> None:
        self.check_worker_group_switch_claims(roll_back=False)

    def test_worker_group_releases_all_switch_claims_after_one_member_rolls_back(self) -> None:
        self.check_worker_group_switch_claims(roll_back=True)

    def test_worker_group_continues_when_one_admission_is_refused(self) -> None:
        self.check_worker_group_switch_claims(roll_back=False, admission_refused=True)

    def test_stopped_main_worker_group_retries_both_directors_with_one_operation(self) -> None:
        self.check_worker_group_switch_claims(roll_back=False, legacy_progress=True)

    def test_approved_named_worker_move_starts_with_the_first_codex_profile(self) -> None:
        fixture = self.pane_move_fixture()
        with (fixture.root / "conf/shutdown.conf").open("a") as config:
            _ = config.write("# range: 1..300\nstart_seconds=2\n")
        at = datetime.now(timezone.utc)
        worker = fixture.worker("i1716-wednesday-candidate-worker", live=False)
        fixture.dispatch(worker, status="completed")
        worker = staff.set_home(worker.id, staff.SessionHome(fixture.account_home("claude1")))
        worker = staff.publish_owner(worker, worker.current_session, "claude", remote.local_machine(), started_at=at)
        registry = fixture.root / "conf/models.conf"
        _ = write_registry(registry, {"roles": {"worker": "claude:opus:high", f"worker.{worker.id}": "claude:opus:high"},
            "claude.agents": {"opus": "high"}, "codex.agents": {"gpt-test": "high"}}, base_text="[test_fixture]\n")
        self.write_cache("gpt-test")
        role_map.write_role_map(role_map.RoleMapChange("workers", "codex2", "Fixture pool.", at.isoformat()))
        scope = set_model.ProfileMoveScope("workers", worker.id)
        target = set_model.ProfileMoveTarget("gpt-test", "high", "codex9")
        request = worker.name + "-request"
        home = fixture.account_home(target.account)
        pane = "w1:p1"
        self.assertIn(pane, fixture.world.locations)

        def conversation(identity: str, kind: str = "", **_options: object
                         ) -> herdr.LiveConversation | herdr.StoppedConversation:
            return fixture.conversation(identity, kind)

        def launch_fixture(name: str, destination: herdr.ProfileSwitchPaneLaunch,
                           prepared: herdr.PreparedAgentEnvironment, kind: str, arguments: list[str],
                           opening: herdr.NoOpeningPrompt, timeout_ms: int, *, agent: str, client: herdr.Herdr,
                           configured: member_launch.ConfiguredLaunch,
                           agent_name: str | herdr.AgentNameSource) -> herdr.AgentLaunched:
            self.assertIs(client, fixture.world)
            self.assertIsInstance(agent_name, str)
            prepared = replace(prepared, env={**prepared.env, "HERDR_PANE_ID": destination.pane,
                                               "HERDR_SESSION": client.session})
            started = fixture.world.launch(name, destination, prepared, kind, arguments, opening, timeout_ms,
                                           agent=agent, configured=configured)
            pid, _, _ = fixture.world.foreground[started.pane]
            process = fixture.world.processes[pid]
            fixture.world.locations[started.pane]["agent_session"] = {"value": process.identity.id}
            fixture.world.processes[pid] = replace(process, identity=pane_reader.PaneSessionReport(process.identity.id))
            return started

        def receive_prompt(pane_id: str, prompt: str, *, target: str) -> None:
            self.assertEqual(pane_id, pane)
            with (home / "sessions" / f"{target}.jsonl").open("a") as transcript:
                _ = transcript.write(json.dumps({"type": "event_msg",
                    "payload": {"type": "user_message", "message": prompt}}) + "\n")

        with (patch.dict(os.environ, {"MODELS_CONFIG_FILE": str(registry)}),
              patch.object(herdr, "open_tab", return_value=pane),
              patch.object(herdr, "read_conversation", side_effect=conversation),
              patch.object(herdr, "launch_prepared_agent", side_effect=launch_fixture),
              patch.object(fixture.world, "command_footer", return_value=("gpt-test high",)),
              patch.object(fixture.world, "prompt", side_effect=receive_prompt) as prompt,
              patch.object(state_backup_peer, "preflight_for_switch"),
              patch.object(state_backup_peer, "export_for_switch"),
              patch.object(state_backup_peer, "restore_for_switch")):
            preview = accounts.preview_move(scope, target, request)
            self.assertTrue(preview["eligible"], preview)
            result = accounts.apply_move(preview["preview_id"], request, scope=scope, target=target)
        self.assertEqual((result.exit_code, result.report.get("status")), (0, "confirmed"), result.report)
        prompt.assert_called_once()
        current = staff.authority_snapshot().by_id(worker.id)
        assert current is not None
        self.assertNotEqual(current.current_session, worker.current_session)
        self.assertEqual(current.home, staff.SessionHome(home))
        self.assertIsInstance(fixture.conversation(worker.current_session, "claude"), herdr.StoppedConversation)
        self.assertIsInstance(fixture.conversation(current.current_session, "codex"), herdr.LiveConversation)
        self.assertIn(f"worker.{worker.id}=codex:gpt-test:high, claude:opus:high", registry.read_text())

    def test_worker_switch_retries_after_a_pause_between_stop_and_export(self) -> None:
        fixture = self.pane_move_fixture()
        machine = remote.local_machine()
        at = datetime.now(timezone.utc)
        worker = fixture.worker("i1716-gomez-14-pause-before-export", live=False)
        fixture.dispatch(worker, status="completed")
        worker = staff.set_home(worker.id, staff.SessionHome(fixture.account_home("claude1")))
        worker = staff.publish_owner(worker, worker.current_session, "claude", machine, started_at=at)
        registry = fixture.root / "conf/models.conf"
        _ = write_registry(registry, {'roles': {'worker.implement': 'claude:opus:high'}},
                           base_text=registry.read_text() + conf_fixture.APPROVED_MODEL_PROFILES)
        self.write_cache("gpt-test")
        role_map.write_role_map(role_map.RoleMapChange("workers", "codex2", "Fixture pool.", at.isoformat()))
        _ = checked_groups_file(role_map.groups_file())
        role_map.write_role_map(role_map.RoleMapChange("showrunners", "claude1", "Fixture pool.", at.isoformat()))
        scope = set_model.ProfileMoveScope("workers")
        named = set_model.ProfileMoveScope("workers", worker.name)
        target = set_model.ProfileMoveTarget("gpt-test", "high", "codex9")
        request = worker.name + "-request"
        stopped: list[str] = []
        launched: list[staff.NativeFamily] = []

        def stop(identity: str, _family: str) -> stop_resume.Stopped:
            stopped.append(identity)
            if identity == worker.current_session:
                _ = staff.set_hold(worker.id, staff.Paused(at.isoformat(), "", "Fixture pause."))
            return stop_resume.Stopped(identity, 123)

        def start(launch: restart.ProfileSwitchLaunch, pane: str, _client: herdr.Herdr, *,
                  started_at: datetime) -> restart.ProvedSwitchDestination:
            family = launch.settings.kind
            launched.append(family)
            destination = staff.native_id(fixture_runtime_id(f"{worker.name}-{family}-destination"))
            return restart.ProvedSwitchDestination(destination, pane, staff.NativeOwnerStart(family, machine, started_at))

        with (patch.dict(os.environ, {"MODELS_CONFIG_FILE": str(registry)}),
              patch.object(stop_resume, "stop", side_effect=stop),
              patch.object(restart, "profile_switch_pane", return_value="w1:p2"),
              patch.object(fixture.world, "command_terminal", return_value="terminal-w1:p2"),
              patch.object(restart, "start_profile_destination", side_effect=start),
              patch.object(restart, "resume_profile_work", return_value=herdr.PromptSubmitted(at)) as resume,
              patch.object(state_backup_peer, "preflight_for_switch", return_value=None),
              patch.object(state_backup_peer, "export_for_switch", return_value=None) as export,
              patch.object(state_backup_peer, "restore_for_switch", return_value=None)):
            preview = accounts.preview_move(scope, target, request)
            self.assertTrue(preview["eligible"], preview)

            def submit() -> set_model.ProfileMoveResult:
                return accounts.apply_move(preview["preview_id"], request, scope=scope, target=target)

            pending = submit()
            self.assertEqual((pending.exit_code, pending.report.get("status")), (1, "pending"), pending.report)
            self.assertEqual(stopped, [worker.current_session])
            self.assertEqual(launched, [])
            export.assert_not_called()
            claims = moves.read_member_move_claims(worker.id)
            claim = claims.admitted
            assert isinstance(claim, moves.MemberMoveClaim), claim
            operation = claim.request.operation
            self.assertEqual(pending.report.get("operation_id"), operation)
            path = shutdown_state_root() / "profile-switches" / moves.native_row_key(operation) / moves.native_row_key(worker.id)
            journal = stop_resume.ProfileSwitchJournal.read(path, worker)
            self.assertIs(journal.step, stop_resume.ProfileSwitchStep.STOPPED)
            self.assertFalse(journal.exported)
            snapshot = staff.authority_snapshot()
            current = snapshot.by_id(worker.id)
            assert current is not None
            self.assertIsInstance(current.paused, staff.Paused)
            self.assertIsInstance(staff.resolve_owner(snapshot, worker.id), staff.OwnerFenced)

            competing = request + "-competing"
            another = accounts.preview_move(named, target, competing)
            try:
                refused = accounts.apply_move(another["preview_id"], competing, scope=named, target=target)
            except ValueError as error:
                reason = str(error)
            else:
                self.assertNotEqual(refused.exit_code, 0, refused.report)
                reason = refused.report.get("reason", "")
            self.assertIn("is still open, and the worker is paused.", reason)
            self.assertEqual(moves.read_member_move_claims(worker.id), claims)
            self.assertEqual(stop_resume.ProfileSwitchJournal.read(path, worker), journal)
            self.assertEqual(stopped, [worker.current_session])
            self.assertEqual(launched, [])
            export.assert_not_called()

            _ = staff.resume(worker.id)
            result = submit()
            self.assertEqual((result.exit_code, result.report.get("status"), result.report.get("operation_id")),
                             (0, "confirmed", operation), result.report)
            self.assertEqual(stopped, [worker.current_session])
            self.assertEqual(launched, ["codex"])
            export.assert_called_once_with(operation=operation, members=(worker.id,))
            resume.assert_called_once()
            self.assertIs(moves.read_member_move_claims(worker.id).admitted, moves.NoAdmittedMemberMove.NONE)

            next_target = set_model.ProfileMoveTarget("opus", "high", "claude9")
            next_request = request + "-return"
            next_preview = accounts.preview_move(named, next_target, next_request)
            next_account = accounts.NamedAccount(next_target.account, fixture.account_home(next_target.account))
            with patch.object(accounts, "check_profile_switch_account", return_value=next_account):
                next_result = accounts.apply_move(next_preview["preview_id"], next_request, scope=named, target=next_target)
            self.assertEqual((next_result.exit_code, next_result.report.get("status")), (0, "confirmed"), next_result.report)
            next_operation = next_result.report.get("operation_id", "")
            self.assertTrue(next_operation)
            self.assertNotEqual(next_operation, operation)
            self.assertEqual(launched, ["codex", "claude"])
            self.assertEqual(export.call_count, 2)
            export.assert_called_with(operation=next_operation, members=(worker.id,))
            self.assertIs(moves.read_member_move_claims(worker.id).admitted, moves.NoAdmittedMemberMove.NONE)

    def test_set_model_worker_group_restores_one_real_peer_revision(self) -> None:
        self.check_worker_group_peer_revisions(director_count=1)

    def test_set_model_worker_group_exports_each_directors_run(self) -> None:
        self.check_worker_group_peer_revisions(director_count=2)

    def test_set_model_worker_group_skips_the_partition_that_fails_preflight(self) -> None:
        self.check_worker_group_peer_revisions(director_count=2, refuse_preflight=True)

    def test_set_model_worker_group_retries_only_the_refused_export(self) -> None:
        self.check_worker_group_peer_revisions(director_count=2, refuse_export=True)

    def test_set_model_worker_group_completes_exported_workers_and_retries_the_pending_stop(self) -> None:
        self.check_worker_group_peer_revisions(director_count=1, refuse_stop=True)

    def test_set_model_worker_group_reuses_both_partitions_after_interruption(self) -> None:
        self.check_worker_group_peer_revisions(director_count=2, interrupt_before_export=True)

    def check_worker_group_peer_revisions(self, *, director_count: int, refuse_export: bool = False,
                                          refuse_stop: bool = False, refuse_preflight: bool = False,
                                          interrupt_before_export: bool = False) -> None:
        from scripts.direct import pass_record, phase_reservation, progress_history

        fixture = self.pane_move_fixture()
        director = staff.rename(fixture.owner_id, "i1716-gomez-13-peer-worker-director")
        machine = remote.local_machine()
        at = datetime.now(timezone.utc)
        directors = [director]
        if director_count == 2:
            assert isinstance(director.parent, staff.ReportsTo)
            checkout = fixture.root / "second-checkout"
            checkout.mkdir()
            directors.append(fixture_member("test_unit", name="i1716-gomez-13-peer-second-director",
                                            parent=director.parent, worktree=staff.PresentWorktree(machine, checkout)))
        peer = test_stop_resume.ProfileSwitchRevision(self)
        groups: list[tuple[staff.StaffRow, ...]] = []
        runs: list[tuple[Path, pass_record.AssignmentRecoveryKey]] = []
        for number, owner in enumerate(directors, 1):
            group: list[staff.StaffRow] = []
            for slot in range(1, 4 if refuse_stop else 3):
                worker = fixture.worker(f"i1716-gomez-13-peer-worker-{number}-{slot}", live=False)
                if owner.id != director.id:
                    worker = staff.move(worker.id, staff.ReportsTo(owner.id))
                worker = staff.set_worker_role(worker.id, staff.KnownWorkerRole("review"))
                worker = staff.set_home(worker.id, staff.SessionHome(fixture.account_home("claude1")))
                group.append(staff.publish_owner(worker, worker.current_session, "claude", machine, started_at=at))
            run = fixture.root / f"peer-worker-run-{number}"
            owner = staff.set_run(owner.id, staff.OpenRun(run))
            worker = group[0]
            instance = fixture_runtime_id(worker.name + "-assignment")
            key = pass_record.AssignmentRecoveryKey(fixture_runtime_id(owner.name + "-run"),
                fixture_runtime_id(owner.name + "-phase"), worker.id, worker.name, instance, instance)
            peer.backup.recorder_fixture(run, owner, worker, key, True, pass_record.AssignmentDeliveryState.PREPARED)
            (run / "phases/3" / phase_reservation.STATE_FILE).unlink()
            groups.append(tuple(group))
            runs.append((run, key))
        registry = fixture.root / "conf/models.conf"
        _ = write_registry(registry, {
            'roles': {'worker.implement': 'claude:opus:high', 'worker.review': 'claude:opus:high'},
        },
                           base_text=registry.read_text() + conf_fixture.APPROVED_MODEL_PROFILES)
        self.write_cache("gpt-test")
        role_map.write_role_map(role_map.RoleMapChange("workers", "codex2", "Fixture pool.", at.isoformat()))
        scope = set_model.ProfileMoveScope("workers")
        target = set_model.ProfileMoveTarget("gpt-test", "high", "codex9")
        request = director.name + "-request"
        if refuse_export:
            peer.refuse_export.add(groups[0][0].id)
        if refuse_stop:
            peer.refuse_stop.add(groups[0][1].id)
        if refuse_preflight:
            peer.refuse_preflight.add(groups[0][0].id)
        with patch.dict(os.environ, {"MODELS_CONFIG_FILE": str(registry), "UNIT_RUN_DIR": str(runs[0][0])}), peer.connected(*groups):
            preview = set_model.preview_move(scope, target, request)
            self.assertTrue(preview["eligible"], preview)

            def submit() -> set_model.ProfileMoveResult:
                return set_model.apply_move(preview["preview_id"], request, scope=scope, target=target)

            if interrupt_before_export:
                inputs = json.dumps((scope.role, scope.member, target.model, target.effort, target.account, target.remove_override))
                result = self.retry_interrupted_worker_group(peer, groups, submit, request, inputs, preview["preview_id"])
            else:
                result = submit()
            group_ids = [frozenset(row.id for row in group) for group in groups]
            self.assertCountEqual(peer.preflight_attempts, group_ids)
            if refuse_preflight:
                self.assertEqual((result.exit_code, result.report.get("status")), (1, "pending"), result.report)
                outcomes = {item["owner"]: item for item in result.report.get("members", [])}
                snapshot = staff.authority_snapshot()
                for row in groups[0]:
                    self.assertEqual(outcomes[row.id]["status"], "pending")
                    self.assertIn("Fixture preflight refused.", outcomes[row.id]["reason"])
                    self.assertEqual(snapshot.by_id(row.id), row)
                    self.assertIs(moves.read_member_move_claims(row.id).admitted, moves.NoAdmittedMemberMove.NONE)
                for row in groups[1]:
                    self.assertEqual(outcomes[row.id]["status"], "confirmed")
                    owner = staff.resolve_owner(snapshot, row.id)
                    assert isinstance(owner, staff.StaffOwner), owner
                    self.assertEqual((owner.family, owner.generation), ("codex", 2))
                self.assertCountEqual(peer.stopped, [row.current_session for row in groups[1]])
                self.assertCountEqual(peer.started, group_ids[1])
                self.assertCountEqual(peer.resumed, group_ids[1])
                self.assertEqual(peer.export_attempts, [(peer.exported[0], group_ids[1])])
                return
            if refuse_stop:
                first, pending, last = groups[0]
                finished = (first, last)
                self.assertEqual((result.exit_code, result.report.get("status")), (1, "pending"), result.report)
                outcomes = {item["owner"]: item for item in result.report.get("members", [])}
                self.assertEqual(outcomes[pending.id]["status"], "pending")
                self.assertIn("Fixture source stop is unproved.", outcomes[pending.id]["reason"])
                operation = outcomes[first.id]["operation_id"]
                completed = frozenset(row.id for row in finished)
                self.assertEqual(peer.export_attempts, [(operation, completed)])
                self.assertCountEqual(peer.stopped, [row.current_session for row in finished])
                self.assertCountEqual(peer.started, completed)
                self.assertCountEqual(peer.resumed, completed)
                snapshot = staff.authority_snapshot()
                for row in finished:
                    self.assertEqual(outcomes[row.id]["status"], "confirmed")
                    owner = staff.resolve_owner(snapshot, row.id)
                    assert isinstance(owner, staff.StaffOwner), owner
                    self.assertEqual((owner.family, owner.generation), ("codex", 2))
                self.assertIsInstance(staff.resolve_owner(snapshot, pending.id), staff.OwnerFenced)
                claim = moves.read_member_move_claims(pending.id).admitted
                self.assertIsInstance(claim, moves.MemberMoveClaim)
                archive, = peer.staged_revisions()
                revision = state_backup_peer.read_revision(archive)
                run, key = runs[0]
                self.assertTrue(progress_history.has_peer_revision(run, revision.digest, (key,)))

                paused = staff.set_hold(first.id, staff.Paused(at.isoformat(), "", "Fixture pause after completion."))
                peer.refuse_stop.clear()
                retried = submit()
                self.assertEqual((retried.exit_code, retried.report.get("status")), (0, "confirmed"), retried.report)
                self.assertEqual(retried.report.get("operation_id"), result.report.get("operation_id"))
                retry_outcomes = {item["owner"]: item for item in retried.report.get("members", [])}
                self.assertEqual(retry_outcomes[first.id], outcomes[first.id])
                self.assertEqual(staff.authority_snapshot().by_id(first.id), paused)
                self.assertEqual([members for _, members in peer.export_attempts], [completed, frozenset({pending.id})])
                self.assertCountEqual(peer.stopped, [row.current_session for row in groups[0]])
                self.assertCountEqual(peer.started, [row.id for row in groups[0]])
                self.assertCountEqual(peer.resumed, peer.started)
                for row in groups[0]:
                    self.assertIs(moves.read_member_move_claims(row.id).admitted, moves.NoAdmittedMemberMove.NONE)
                return
            initial_exports = peer.export_attempts.copy()
            operations = {members: operation for operation, members in initial_exports}
            self.assertCountEqual([members for _, members in initial_exports], group_ids)
            self.assertEqual(len(set(operations.values())), director_count)
            if refuse_export:
                self.assertEqual((result.exit_code, result.report.get("status")), (1, "pending"), result.report)
                outcomes = {item["owner"]: item for item in result.report.get("members", [])}
                snapshot = staff.authority_snapshot()
                for row in groups[0]:
                    self.assertEqual(outcomes[row.id]["status"], "pending")
                    self.assertIn("Fixture export refused.", outcomes[row.id]["reason"])
                    self.assertIsInstance(staff.resolve_owner(snapshot, row.id), staff.OwnerFenced)
                    claim = moves.read_member_move_claims(row.id).admitted
                    assert isinstance(claim, moves.MemberMoveClaim), claim
                    self.assertEqual(claim.request.operation, operations[group_ids[0]])
                for row in groups[1]:
                    self.assertEqual(outcomes[row.id]["status"], "confirmed")
                    self.assertIsInstance(staff.resolve_owner(snapshot, row.id), staff.StaffOwner)
                self.assertCountEqual(peer.resumed, group_ids[1])
                self.assertEqual(peer.exported, [operations[group_ids[1]]])
                peer.refuse_export.clear()
                result = submit()
                self.assertEqual(peer.export_attempts, [*initial_exports, (operations[group_ids[0]], group_ids[0])])

            self.assertEqual((result.exit_code, result.report.get("status")), (0, "confirmed"), result.report)
            outcomes = {item["owner"]: item for item in result.report.get("members", [])}
            self.assertEqual(set(outcomes), set().union(*group_ids))
            for members, ids, (run, key) in zip(groups, group_ids, runs, strict=True):
                operation = operations[ids]
                for row in members:
                    self.assertEqual((outcomes[row.id]["status"], outcomes[row.id]["operation_id"]), ("confirmed", operation))
                revision = peer.assert_revision(operation, members)
                self.assertTrue(progress_history.has_peer_revision(run, revision.digest, (key,)))

    def retry_interrupted_worker_group(self, peer: test_stop_resume.ProfileSwitchRevision,
                                       groups: list[tuple[staff.StaffRow, ...]],
                                       submit: Callable[[], set_model.ProfileMoveResult],
                                       request: str, inputs: str, preview_id: str) -> set_model.ProfileMoveResult:
        stage = cast(Callable[..., stop_resume.ProfileSwitchStopped | stop_resume.ProfileSwitchResult],
                     stop_resume.stop_profile_switch)
        staged: set[staff.StaffId] = set()
        partitions = [frozenset(row.id for row in group) for group in groups]
        by_member = {member: partition for partition in partitions for member in partition}

        def interrupt(row: staff.StaffRow, *args: object, **kwargs: object
                      ) -> stop_resume.ProfileSwitchStopped | stop_resume.ProfileSwitchResult:
            result = stage(row, *args, **kwargs)
            assert isinstance(result, stop_resume.ProfileSwitchStopped), result
            staged.add(row.id)
            partition = by_member[row.id]
            if partition == partitions[0]:
                # Hold the first export until both partitions have admitted claims.
                return stop_resume.ProfileSwitchPending("Fixture held the first export.")
            if partition.issubset(staged):
                raise SystemExit("Fixture interrupted before export.")
            return result

        with (patch.object(stop_resume, "stop_profile_switch", side_effect=interrupt),
              self.assertRaisesRegex(SystemExit, "Fixture interrupted before export.")):
            _ = submit()

        self.assertEqual(staged, set(by_member))
        self.assertCountEqual(peer.stopped, [row.current_session for group in groups for row in group])
        self.assertEqual(peer.export_attempts, [])
        self.assertEqual(peer.started, [])
        saved = moves.read_profile_submission(request, inputs, preview_id)
        assert saved is not None
        self.assertFalse(saved.result)
        progress = cast(set_model.ProfileMoveProgress, json.loads(saved.progress))
        self.assertEqual(progress["group_exports"], [])

        claimed: dict[frozenset[staff.StaffId], str] = {}
        snapshot = staff.authority_snapshot()
        for group, partition in zip(groups, partitions, strict=True):
            for row in group:
                self.assertIsInstance(staff.resolve_owner(snapshot, row.id), staff.OwnerFenced)
                assert isinstance(row.parent, staff.ReportsTo)
                self.assertEqual(progress["group_parents"][row.id], row.parent.id)
                claim = moves.read_member_move_claims(row.id).admitted
                assert isinstance(claim, moves.MemberMoveClaim), claim
                operation = claim.request.operation
                self.assertEqual(operation, claimed.setdefault(partition, operation))
        self.assertEqual(len(set(claimed.values())), len(partitions))

        # The claim has the operation of the group, not of the request. Only the request finishes the switch.
        row = snapshot.by_id(groups[0][0].id)
        assert row is not None and isinstance(row.parent, staff.ReportsTo)
        claim = moves.read_member_move_claims(row.id).admitted
        self.assertNotIn(saved.operation_id, claimed.values())
        with worker_panes.worker_lock(row.parent.id, staff.WorkerName.parse(row.name)) as hold:
            assert isinstance(hold, worker_panes.WorkerLockHold), hold
            with self.assertRaisesRegex(ValueError, "still open. The switch cannot be read: the request of the switch is not saved"):
                _ = stop_resume.settle_worker_switch(row, snapshot, hold, "codex2")
            # A restore of a test worker ignores this switch.
            self.assertIs(stop_resume.prepare_worker_change(row, hold, close_finished=True), stop_resume.NoOpenProfileMove.CURRENT)
            self.assertIs(stop_resume.resume_worker_program(row, snapshot, hold), stop_resume.NoOpenProfileMove.CURRENT)
        self.assertEqual(staff.authority_snapshot().by_id(row.id), row)
        self.assertEqual(moves.read_member_move_claims(row.id).admitted, claim)

        with patch.object(moves, "admit_member_move", side_effect=AssertionError("Retry admitted a new claim.")):
            result = submit()
        self.assertEqual(result.report.get("operation_id"), saved.operation_id)
        self.assertCountEqual(peer.export_attempts, [(operation, partition) for partition, operation in claimed.items()])
        return result

    def check_worker_group_switch_claims(self, *, roll_back: bool, admission_refused: bool = False,
                                         legacy_progress: bool = False) -> None:
        from scripts.direct import pass_record
        from scripts.lib import unit_runs

        fixture = self.pane_move_fixture()
        machine = remote.local_machine()
        at = datetime.now(timezone.utc)
        workers: list[staff.StaffRow] = []
        for number in range(1, 4):
            worker = fixture.worker(f"i1716-gomez-10-group-{number}", live=False)
            fixture.dispatch(worker, status="completed")
            worker = staff.set_home(worker.id, staff.SessionHome(fixture.account_home("claude1")))
            workers.append(staff.publish_owner(worker, worker.current_session, "claude", machine, started_at=at))
        if legacy_progress:
            checkout = fixture.root / "main-second-checkout"
            checkout.mkdir()
            second = fixture_member("test_unit", name="i1716-gomez-14-main-second-director", parent=fixture.owner.parent,
                                    worktree=staff.PresentWorktree(machine, checkout))
            second_run = fixture.root / "main-second-run"
            second_run.mkdir()
            pass_record.write_state(second_run, {unit_runs.OWNER_FIELD: second.id, "open_phases": []})
            _ = staff.set_run(second.id, staff.OpenRun(second_run))
            workers[-1] = staff.move(workers[-1].id, staff.ReportsTo(second.id))
            self.assertEqual(len({row.parent for row in workers}), 2)
        registry = fixture.root / "conf/models.conf"
        _ = write_registry(registry, {'roles': {'worker.implement': 'claude:opus:high'}},
                           base_text=registry.read_text() + conf_fixture.APPROVED_MODEL_PROFILES)
        self.write_cache("gpt-test")
        role_map.write_role_map(role_map.RoleMapChange("workers", "codex2", "Fixture pool.", at.isoformat()))
        scope = set_model.ProfileMoveScope("workers")
        target = set_model.ProfileMoveTarget("gpt-test", "high", "codex9")
        request = "i1716-gomez-10-group-request"
        destinations = {row.id: staff.native_id(fixture_runtime_id(f"{row.name}-destination")) for row in workers}
        proofs: dict[staff.StaffId, staff.NativeOwnerStart] = {}
        imports: list[staff.StaffId] = []
        resumed: list[staff.StaffId] = []
        admitted_operations: list[str] = []
        queued = moves.MemberMoveRequest(request + "-queued", "fixture revision", "codex1")
        refused = not admission_refused
        moving = moves.NoAdmittedMemberMove.NONE
        if admission_refused:
            _ = moves.queue_member_move(workers[2].id, queued)
            moving = moves.admit_member_move(workers[2].id, queued, queued.revision)
            self.assertIsInstance(moving, moves.MemberMoveClaim)

        def start(launch: restart.ProfileSwitchLaunch, pane: str, _client: herdr.Herdr, *,
                  started_at: datetime) -> restart.ProvedSwitchDestination:
            member = launch.member.id
            proof = staff.NativeOwnerStart(launch.settings.kind, machine, started_at)
            if launch.settings.kind == "claude":
                self.assertEqual(member, workers[1].id)
                return restart.ProvedSwitchDestination(workers[1].current_session, pane, proof)
            if roll_back and refused:
                if member == workers[0].id:
                    for row in workers:
                        _ = moves.queue_member_move(row.id, queued)
                if member == workers[1].id:
                    raise restart.ProfileDestinationNotStarted("Fixture member 2 destination did not start.")
            self.assertEqual(proofs.setdefault(member, proof), proof)
            return restart.ProvedSwitchDestination(destinations[member], pane, proof)

        def restore(*, member: staff.StaffId, destination: staff.StaffId, native_start: str, account_home: Path) -> None:
            self.assertEqual((destination, staff.NativeOwnerStart.decode(native_start), account_home),
                             (destinations[member], proofs[member], fixture.account_home(target.account)))
            self.assertIsInstance(staff.resolve_owner(staff.snapshot(), member), staff.OwnerFenced)
            claim = moves.read_member_move_claims(member).admitted
            assert isinstance(claim, moves.MemberMoveClaim), claim
            admitted_operations.append(claim.request.operation)
            if not admission_refused and (not roll_back or refused):
                claims = [moves.read_member_move_claims(row.id).admitted for row in workers]
                self.assertTrue(all(isinstance(item, moves.MemberMoveClaim) for item in claims), claims)
                self.assertEqual({item.request.operation for item in claims if isinstance(item, moves.MemberMoveClaim)},
                                 {claim.request.operation})
            imports.append(member)
            if member == workers[1].id and refused:
                raise state_backup.BackupRefused("Fixture member 2 peer evidence is unavailable.")

        def resume(launch: restart.ProfileSwitchLaunch, published: staff.StaffRow, _pane: str, source: staff.StaffRow,
                   _family: staff.NativeFamily, _operation: str, since: datetime, _client: herdr.Herdr) -> herdr.PromptSubmitted:
            identity = source.current_session if launch.settings.kind == "claude" else destinations[published.id]
            self.assertEqual(published.current_session, identity)
            resumed.append(published.id)
            return herdr.PromptSubmitted(since)

        def stop(identity: str, _family: str) -> stop_resume.Stopped:
            return stop_resume.Stopped(identity, 123)

        def reserve(launch: restart.ProfileSwitchLaunch, _client: herdr.Herdr) -> str:
            return f"pane-{launch.member.name}"

        def fixture_terminal(pane: str) -> str:
            return f"terminal-{pane}"

        with (patch.dict(os.environ, {"MODELS_CONFIG_FILE": str(registry)}),
              patch.object(stop_resume, "stop", side_effect=stop) as signal,
              patch.object(restart, "profile_switch_pane", side_effect=reserve),
              patch.object(fixture.world, "command_terminal", side_effect=fixture_terminal),
              patch.object(restart, "start_profile_destination", side_effect=start),
              patch.object(fixture.world, "pane_activity", return_value=herdr.PaneRunning(("codex",))),
              patch.object(restart, "resume_profile_work", side_effect=resume),
              patch.object(state_backup_peer, "preflight_for_switch", return_value=None) as preflight,
              patch.object(state_backup_peer, "export_for_switch", return_value=None) as export,
              patch.object(state_backup_peer, "restore_for_switch", side_effect=restore),
              patch.object(moves, "finish_profile_switch_group", wraps=moves.finish_profile_switch_group) as finish):
            preview = accounts.preview_move(scope, target, request)
            self.assertTrue(preview["eligible"], preview)

            def submit() -> set_model.ProfileMoveResult:
                return accounts.apply_move(preview["preview_id"], request, scope=scope, target=target)

            if legacy_progress:
                inputs = json.dumps((scope.role, scope.member, target.model, target.effort, target.account, target.remove_override))
                rows: dict[str, set_model.ProfileRowRollback] = {}
                for row in workers:
                    key = models_registry.resolve_profile_owner("worker", row.id, staff.authority_snapshot()).key
                    rows[row.id] = {"key": key, "previous": "", "published": f"{key}=codex:gpt-test:high"}
                with moves.claim_profile_submission(request, inputs, preview["preview_id"], json.dumps(preview)) as saved:
                    _ = moves.record_profile_submission_progress(saved, json.dumps(rows))
                expected = {item["owner"]: item for item in preview.get("members", [])}
                original = models_registry.LaunchSettings("claude", "opus", "high", "")
                settings = models_registry.LaunchSettings("codex", "gpt-test", "high", "")
                with patch.object(herdr, "read_conversation", return_value=herdr.StoppedConversation()):
                    for row in workers:
                        staged = stop_resume.stop_profile_switch(row, staff.authority_snapshot(), settings, target.account,
                            saved.operation_id, expected[row.id]["revision"], original,
                            publish_profile=lambda: None, verify_profile=lambda: None, restore_profile=lambda: None,
                            pin_account=True, retain_claim=False)
                        assert isinstance(staged, stop_resume.ProfileSwitchStopped), staged
                        path = shutdown_state_root() / "profile-switches" / moves.native_row_key(saved.operation_id) / moves.native_row_key(row.id)
                        journal = stop_resume.ProfileSwitchJournal.read(path, row)
                        self.assertIs(journal.step, stop_resume.ProfileSwitchStep.STOPPED)
                        test_stop_resume.save_main_switch_journal(path, journal)
                        claim = moves.read_member_move_claims(row.id).admitted
                        assert isinstance(claim, moves.MemberMoveClaim), claim
                        self.assertEqual(claim.request.operation, saved.operation_id)
                _ = write_registry(registry, {"roles": {
                    entry["key"].removesuffix(".model"): entry["published"].partition("=")[2]
                    for entry in rows.values()
                }}, update=True)
                self.assertEqual(signal.call_count, len(workers))
                preflight.reset_mock()
                refused = False
                with patch.object(moves, "admit_member_move", side_effect=AssertionError("Retry admitted a new claim.")):
                    result = submit()
                self.assertEqual((result.exit_code, result.report.get("status"), result.report.get("operation_id")),
                                 (0, "confirmed", saved.operation_id), result.report)
                self.assertEqual([(item["status"], item["operation_id"]) for item in result.report.get("members", [])],
                                 [("confirmed", saved.operation_id)] * len(workers))
                self.assertEqual(signal.call_count, len(workers))
                preflight.assert_not_called()
                export.assert_not_called()
                finish.assert_not_called()
                self.assertEqual(imports, [])
                self.assertCountEqual(resumed, [row.id for row in workers])
                for row in workers:
                    self.assertIs(moves.read_member_move_claims(row.id).admitted, moves.NoAdmittedMemberMove.NONE)
                self.assertEqual(submit(), result)
                return

            if admission_refused:
                pending = submit()
                self.assertEqual((pending.exit_code, pending.report.get("status")), (1, "pending"), pending.report)
                outcomes = {item["owner"]: item for item in pending.report.get("members", [])}
                self.assertEqual([outcomes[row.id]["status"] for row in workers], ["confirmed", "confirmed", "pending"])
                self.assertIn("is still open. To finish it, run `agents ", outcomes[workers[2].id]["reason"])
                self.assertRegex(outcomes[workers[2].id].get("short_reason", ""), r"^An earlier move to \w+ is not complete\.$")
                self.assertEqual(imports, [row.id for row in workers[:2]])
                self.assertEqual(resumed, imports)
                finish.assert_not_called()
                operation = pending.report.get("operation_id", "")
                self.assertTrue(operation)
                export.assert_called_once_with(operation=operation, members=tuple(row.id for row in workers[:2]))
                record = staff.authority_snapshot()
                for row in workers[:2]:
                    claim = moves.read_member_move_claims(row.id).admitted
                    assert isinstance(claim, moves.MemberMoveClaim), claim
                    self.assertEqual((claim.request.operation, claim.request.driver), (operation, moves.ProfileFamilyMove.SWITCH))
                    path = shutdown_state_root() / "profile-switches" / moves.native_row_key(operation) / moves.native_row_key(row.id)
                    self.assertTrue(path.is_file(), path)
                    journal = stop_resume.ProfileSwitchJournal.read(path, row)
                    self.assertIs(journal.step, stop_resume.ProfileSwitchStep.WORK_CONFIRMED)
                    self.assertEqual(journal.destination, destinations[row.id])
                    owner = staff.resolve_owner(record, row.id)
                    assert isinstance(owner, staff.StaffOwner), owner
                    self.assertEqual(owner.native_session, destinations[row.id])
                self.assertEqual(moves.read_member_move_claims(workers[2].id).admitted, moving)
                self.assertEqual(record.by_id(workers[2].id), workers[2])
                return

            if roll_back:
                terminal = submit()
                self.assertEqual((terminal.exit_code, terminal.report.get("status")), (1, "rolled back"), terminal.report)
                outcomes = {outcome["owner"]: outcome for outcome in terminal.report.get("members", [])}
                self.assertEqual([outcomes[row.id]["status"] for row in workers], ["confirmed", "rolled back", "confirmed"])
                self.assertIn("Fixture member 2 destination did not start.", outcomes[workers[1].id]["reason"])
                operation = terminal.report.get("operation_id", "")
                self.assertTrue(operation)
                expected = {row.id: moves.MemberMoveRequest(operation, outcomes[row.id]["revision"], target.account,
                                                           moves.ProfileFamilyMove.SWITCH) for row in workers}
                finish.assert_called_once_with(expected)
                released = [moves.read_member_move_claims(row.id) for row in workers]
                self.assertEqual([claims.admitted for claims in released], [moves.NoAdmittedMemberMove.NONE] * 3)
                self.assertEqual([claims.pending for claims in released], [queued] * 3)
                self.assertEqual(imports, [workers[0].id, workers[2].id])
                self.assertEqual(resumed, [row.id for row in workers])
                with patch.object(moves, "_write_member_move_claims", side_effect=AssertionError("Retry wrote the member claims.")):
                    self.assertEqual(submit(), terminal)
                self.assertEqual([moves.read_member_move_claims(row.id) for row in workers], released)
                self.assertEqual(imports, [workers[0].id, workers[2].id])
                self.assertEqual(resumed, [row.id for row in workers])

                refused = False
                next_request = request + "-next"
                next_target = replace(target, account="")
                next_preview = accounts.preview_move(scope, next_target, next_request)
                self.assertTrue(next_preview["eligible"], next_preview)
                next_result = accounts.apply_move(next_preview["preview_id"], next_request, scope=scope, target=next_target)
                next_operation = next_result.report.get("operation_id", "")
                self.assertTrue(next_operation)
                self.assertNotEqual(next_operation, operation)
                next_outcomes = {item["owner"]: item for item in next_result.report.get("members", [])}
                self.assertEqual(set(next_outcomes), set(expected))
                self.assertEqual(next_outcomes[workers[1].id]["status"], "confirmed", next_result.report)
                self.assertEqual(imports, [workers[0].id, workers[2].id, workers[1].id])
                self.assertEqual(admitted_operations, [operation, operation, next_operation])
                return

            pending = submit()
            self.assertEqual((pending.exit_code, pending.report.get("status")), (1, "pending"), pending.report)
            outcomes = {outcome["owner"]: outcome for outcome in pending.report.get("members", [])}
            self.assertEqual([outcomes[row.id]["status"] for row in workers], ["confirmed", "pending", "confirmed"])
            self.assertIn("Fixture member 2 peer evidence is unavailable.", outcomes[workers[1].id]["reason"])
            self.assertEqual(resumed, [workers[0].id, workers[2].id])
            finish.assert_not_called()
            for row in workers:
                claim = moves.read_member_move_claims(row.id).admitted
                assert isinstance(claim, moves.MemberMoveClaim), claim
                self.assertEqual(claim.request.operation, pending.report.get("operation_id"))
            self.assertIsInstance(staff.resolve_owner(staff.snapshot(), workers[1].id), staff.OwnerFenced)
            refused = False
            # The registry of the test workers holds the test defaults.
            with redirect_stdout(io.StringIO()), patch.object(moves, "is_profile_pilot_registry", return_value=True):
                code = set_model.run(scope.role, target.model, target.effort, account=target.account, request_id=request,
                                     preview_id=preview["preview_id"])
            self.assertEqual(code, 0)
            confirmed = submit()
            self.assertEqual((confirmed.exit_code, confirmed.report.get("status")), (0, "confirmed"), confirmed.report)
            self.assertEqual(confirmed.report.get("operation_id"), pending.report.get("operation_id"))
            self.assertEqual(submit(), confirmed)

        self.assertEqual(imports, [*(row.id for row in workers), workers[1].id])
        self.assertEqual(resumed, [workers[0].id, workers[2].id, workers[1].id])
        for row in workers:
            self.assertIs(moves.read_member_move_claims(row.id).admitted, moves.NoAdmittedMemberMove.NONE)

    def test_live_worker_group_reports_only_the_worker_in_an_account_move(self) -> None:
        panes: list[tuple[staff.StaffRow, unit_lookup.LabeledSession]] = []
        for number in range(1, 4):
            name = f"live-implementer-{number}"
            member = replace(self.member(name, "worker"), role=staff.KnownWorkerRole("impl"))
            panes.append(self.row(name, FakePane("codex", "Fixture history", status="gpt-6.2-sol medium"), member=member))
        moving = panes[2][0]
        move = self.move_record(moving)
        moves.write_move_progress(replace(move, progress=replace(move.progress, group="workers")))
        with (patch.object(moves, "admit_member_move", side_effect=AssertionError("Admitted a live profile switch.")),
              patch.object(state_backup_peer, "preflight_for_switch", side_effect=AssertionError("Checked a live role.")),
              patch.object(state_backup_peer, "export_for_switch", side_effect=AssertionError("Exported a live role."))):
            self.assert_panes(self.invoke("workers", "sol", "high", panes=tuple(panes)), 1,
                              f"{moving.name}: an account move of this unit runs\n")
        self.assertEqual(FakeHerdr.calls, [(row.name, row.current_session, "/model gpt-6.2-sol --reasoning=high")
                                         for row, _ in panes[:2]])
        settings = models_registry.launch_settings("direct", "impl")
        self.assertEqual((settings.kind, settings.model, settings.effort), ("codex", "gpt-6.2-sol", "high"))

    def test_a_delivery_holder_refuses_a_model_of_the_other_family(self) -> None:
        parent = self.member("parent", "showrunner")
        holder = replace(self.member("hermes", "unit"), parent=staff.ReportsTo(parent.id), duties=(staff.Duty.CLAUDE_DELIVERY,))
        row = self.row("hermes", FakePane("claude", "Fixture history"), member=holder)
        before = self.registry.read_text()
        for options in ((), ("--dry-run",)):
            with self.subTest(options=options):
                code, _output, error = self.invoke("units", "sol", "high", "--member", holder.id, *options,
                                                   panes=(row,), absent=(parent,))
                self.assertEqual(code, 2)
                self.assertIn("hermes delivers mail for Claude. Choose a Claude model, or move the duty first: "
                              + "agents duty move claude-delivery --to STAFF.", error)
                self.assertEqual((self.registry.read_text(), FakeHerdr.calls), (before, []))

    def test_a_role_change_leaves_out_a_delivery_holder_of_the_other_family(self) -> None:
        text = ("mercury stays on Codex, because it delivers mail for Codex. To change it, move the duty first: "
                + "agents duty move codex-delivery --to STAFF.")
        desk = self.live_producer("desk")
        holder = replace(self.member("mercury"), home=staff.SessionHome(self.root / ".codex2"),
                         duties=(staff.Duty.CODEX_DELIVERY,))
        mercury = self.row("mercury", FakePane("codex", "Fixture history", status="gpt-6.2-sol high"), member=holder)
        with self.live_role(desk, mercury):
            preview = accounts.preview_move(moves.ProfileMoveScope("producer"), moves.ProfileMoveTarget("opus", "high", "claude2"),
                                            uuid4().hex, pilot=True)
        self.assertEqual([item["member"] for item in preview.get("members", [])], ["desk"])
        self.assertEqual(preview.get("left_out"), [text])
        self.assert_panes(self.invoke("producers", "opus", "high", panes=(desk, mercury)), 0, f"{text}\n100 percent\n")
        self.assertNotIn("mercury", str(FakeHerdr.calls))

    def test_live_codex_units_and_showrunners_take_the_new_default(self) -> None:
        with patch.object(state_backup_peer, "restore_for_switch", side_effect=AssertionError("Restored a live role.")):
            director = self.row("director", FakePane("codex", "Fixture history"), "unit")
            self.assert_panes(self.invoke("directors", "sol", "high", panes=(director,)), 0, "100 percent\n")
            self.assertEqual(models_registry.launch_settings("production", "director").kind, "codex")
            self.assertEqual(FakeHerdr.calls, [("director", "native-director", "/model gpt-6.2-sol --reasoning=high")])
            FakeHerdr.calls.clear()

            showrunner = self.row("showrunner", FakePane("codex", "Fixture history"), "showrunner")
            self.assert_panes(self.invoke("showrunners", "sol", panes=(showrunner,)), 0, "100 percent\n")
            config = models_registry.parse_registry(self.registry.read_text())
            self.assertEqual(config["roles"]["showrunner"], "codex:sol:high, claude:opus:medium")
            self.assertEqual(models_registry.launch_settings("production", "showrunner", "claude").kind, "claude")
            self.assertEqual(FakeHerdr.calls, [
                ("showrunner", "native-showrunner", "/model gpt-6.2-sol --reasoning=high")
            ])

    def test_a_plain_showrunner_default_keeps_the_live_session_on_claude(self) -> None:
        row = self.row("showrunner", FakePane("claude", "Fixture history"), "showrunner")
        with patch.object(stop_resume, "switch_profile", side_effect=AssertionError("The program changed.")):
            code, output, _error = self.invoke("showrunners", "sol", "high", panes=(row,))
        self.assertEqual((code, output), (1, "showrunner: the session runs Claude. gpt-6.2-sol requires Codex.\n"))
        roles = models_registry.parse_registry(self.registry.read_text())["roles"]
        self.assertEqual(roles["showrunner"], "codex:sol:high, claude:opus:medium")
        self.assertEqual(FakeHerdr.calls, [])

    def test_retry_saved_producer_override_removal(self) -> None:
        cases = (
            ("codex:sol:high", ("/model gpt-6.1-sol --reasoning=high",), "gpt-6.1-sol high"),
            ("codex:sol:", ("/model gpt-6.1-sol",), "gpt-6.1-sol medium"),
            ("claude:opus:", (OPUS_COMMAND, "/effort auto"), "Opus 5.5 medium"),
        )
        for inherited, commands, status in cases:
            with self.subTest(role="retry a saved producer removal", inherited=inherited):
                self.check_producer_removal_retry(inherited, commands, status)

    def check_producer_removal_retry(self, inherited: str, commands: tuple[str, ...], status: str) -> None:
        family, _model, effort = inherited.split(":")
        name = f"i1716-00e4a339-5-removal-{family}-{effort or 'native'}"
        member = replace(self.member(name), id=staff.StaffId(name))
        observed = FakePane(family, "Fixture history", status="Fable 5.2 high" if family == "claude" else "")
        pane = self.row(name, observed, member=member)
        override = "claude:fable:high" if family == "claude" else "codex:astra:medium"
        removed = f"producer.{name}={override}\n"
        other = "producer.i1716-00e4a339-5-other=codex:astra:high\n"
        base = (REGISTRY + conf_fixture.APPROVED_MODEL_PROFILES).replace(
            "producer=claude:fable:high", f"producer={inherited}")
        _ = self.registry.write_text(base + removed + other)
        pin, group = ("codex3", "workers") if family == "codex" else ("claude3", "producers")
        with (patch.dict(os.environ, {"HOME": str(self.root)}),
              patch.object(role_map, "is_role_map_host", return_value=True),
              patch.object(set_model, "_account_process_home", return_value=self.root / f".{pin}"),
              patch.object(accounts, "codex_home_label", side_effect=accounts.claude_config_label)):
            accounts_file = worker_names.accounts_config_file()
            accounts_file.parent.mkdir(parents=True, exist_ok=True)
            _ = accounts_file.write_text('{"workers":"codex2"}\n')
            groups_file = fixture_groups_file(self.root)
            groups_file.parent.mkdir(parents=True, exist_ok=True)
            _ = groups_file.write_text('{"producers":"claude2"}\n')
            set_fixture_test_route(self.root, claude="claude3", codex="codex3")
            self.assertTrue(moves.pin_member(member.id, group, pin, test_member=True, action=moves.MemberPinAction.ROLLBACK))
            request = ("producers", "--member", member.id, "--remove-override", "--request-id", name)
            preview = self.profile_preview(*request, "--dry-run", members=(member,))
            self.assertEqual(preview["account"], pin)
            submit = (*request, "--preview-id", preview["preview_id"])
            before = FakeHerdr.calls.copy()
            with patch.object(set_model, "_update_sessions", side_effect=ValueError("fixture stopped before live update")):
                code, _out, error = self.invoke(*submit, panes=(pane,))
            self.assertEqual(code, 2)
            self.assertIn("fixture stopped before live update", error)
            saved = self.registry.read_text()
            self.assertEqual(models_registry.parse_registry(saved), models_registry.parse_registry(base + other))
            self.assertEqual(FakeHerdr.calls, before)
            code, output, error = self.invoke(*submit, panes=(pane,))
        self.assertEqual(code, 0, output + error)
        self.assertEqual(self.registry.read_text(), saved)
        self.assertEqual(FakeHerdr.calls[len(before):],
                         [(name, member.current_session, command) for command in commands])
        self.assertEqual(observed.status, status)
        next_default = "claude:opus:medium" if family == "claude" else "codex:sol:medium"
        _ = self.registry.write_text(saved.replace(f"producer={inherited}", f"producer={next_default}"))
        current = models_registry.preview_snapshot()
        owner = models_registry.resolve_profile_owner("producer", member.id, staff.StaffSnapshot((member,)))
        profile = models_registry.resolve_owned_profile(owner, current)
        self.assertEqual((profile.key, profile.settings.kind, profile.settings.effort), ("producer.model", family, "medium"))
        self.assertEqual(models_registry.parse_registry(self.registry.read_text())["roles"]["producer.i1716-00e4a339-5-other"],
                         "codex:astra:high")
        self.check_producer_restarts_on_preserved_pin(member, pin, family)

    def check_producer_restarts_on_preserved_pin(self, member: staff.StaffRow, pin: str, family: str) -> None:
        home = self.root / f".{pin}"
        row = replace(member, worktree=staff.PresentWorktree(remote.local_machine(), self.root))
        record = staff.StaffSnapshot((row,))
        client = FakeHerdr("fixture")
        settings = dict(test_stop_resume.profile_switch_configuration().files)
        _ = self.registry.with_name("shutdown.conf").write_bytes(settings["shutdown.conf"])
        notes = self.root / "notes"
        notes.mkdir(exist_ok=True)
        _ = self.registry.with_name("accounts.conf").write_text(f"notes_directory={notes}\n")
        _ = (notes / f"{pin}.md").write_text("---\nlogin: fixture@example.invalid\n---\n")

        def prepare(_identity: str, folder: str, environment: dict[str, str],
                    _remove: frozenset[str]) -> herdr.PreparedAgentEnvironment:
            return herdr.PreparedAgentEnvironment(Path(folder), environment)

        with (patch.dict(os.environ, {"HOME": str(self.root), "SHUTDOWN_STATE_DIR": str(self.root / "shutdown"),
                                      "AGENT_NOTES_DIR": str(notes)}),
              staff.supplied_snapshot(record), patch.object(staff, "local_snapshot", return_value=record),
              patch.object(staff, "set_home") as save_home, patch.object(role_map, "is_role_map_host", return_value=True),
              patch.object(accounts, "_codex_move_target", return_value=accounts.SelectableCodexAccount(home, "fixture", pin)),
              patch.object(accounts, "check_claude_launch_credit"), patch.object(herdr, "read_conversation", return_value=herdr.StoppedConversation()),
              patch.object(pane_record, "publication_for_session", return_value=None),
              patch.object(herdr, "row_workspace", return_value="fixture"), patch.object(client, "panes", return_value=[]),
              patch.object(client, "producer_row_tab", return_value=herdr.ExistingPane("w1:p1", "fixture-terminal")),
              patch.object(client, "remember_row_tab"),
              patch.object(herdr, "prepare_session_environment", side_effect=prepare),
              patch.object(herdr, "launch_prepared_agent", return_value=herdr.AgentLaunched("w1:p1", herdr.PromptSubmissionNotRequired())) as native,
              redirect_stdout(io.StringIO())):
            self.assertEqual(restart.start_row(row, record, client, worker_scope=restart.WorkerRestartScope.SELECTED_ROWS), "w1:p1")
        launch = cast(member_launch.ConfiguredLaunch, native.call_args.kwargs["configured"])
        environment = cast(herdr.PreparedAgentEnvironment, native.call_args.args[2]).env
        account_key = "CODEX_HOME" if family == "codex" else "CLAUDE_CONFIG_DIR"
        self.assertEqual((launch.account.label, launch.account.tool, launch.effort), (pin, family, "medium"))
        self.assertEqual(environment[account_key], str(home))
        save_home.assert_called_once_with(row.id, staff.SessionHome(home))

    def test_f006_use_the_selected_process_account(self) -> None:
        other = self.root / "other-claude"
        self.write_catalog(other, "claude-opus-5-6")
        row, pane = self.row("brain", FakePane("claude", "Fixture history"))
        process = pane_reader.NativeAgentProcess(pane_reader.EnvironmentThread(row.current_session), "fixture-start", {})
        with patch.object(FakeHerdr, "native_pane_process", return_value=process):
            self.assert_panes(self.invoke("producers", "opus", panes=((row, pane),)),
                              1, "brain: the selected pane's Claude account is unresolved: the process home is unknown\n")
        self.assertEqual(FakeHerdr.calls, [])
        process = replace(process, environment={"CLAUDE_CONFIG_DIR": str(other)})
        with patch.object(FakeHerdr, "native_pane_process", return_value=process):
            self.assert_panes(self.invoke("producers", "opus", panes=((row, pane),)), 0, "100 percent\n")
        self.assertEqual(FakeHerdr.calls[0][-1], "/model claude-opus-5-6")

    def move_record(self, row: staff.StaffRow) -> moves.TrackedMove:
        now = datetime.now(timezone.utc)
        member = moves.MoveMemberProgress(moves.MoveMember(row.id, row.name), moves.MemberMoving(now, "claude2"),
                                          moves.MoveMemberKind.STAFF)
        progress = moves.MoveProgress("a" * 32, "units", "claude2", "", moves.MoveInitiator.CONSOLE, now, (member,))
        return moves.TrackedMove(progress, moves.own_claim_owner(), now)

    def test_local_rollout_reports_only_a_running_move_for_the_staff_id(self) -> None:
        name = "fixture-local-move"
        member_row = replace(self.member(name, "unit"), id=staff.StaffId(name))
        row, pane = self.row(name, FakePane("claude", "Fixture history"), member=member_row)
        running = self.move_record(row)
        member, = running.progress.members
        queued = replace(running, progress=replace(running.progress, members=(replace(member, state=moves.MoveQueued()),)))
        other = replace(row, id=staff.StaffId(MOVE_FIXTURE + "other"))
        process_error = "pid 21: native registry identity is unavailable; process starts or exits"
        unresolved = f"the selected pane's Claude account is unresolved: {process_error}"
        move_reason = "an account move of this unit runs"
        ended = replace(running, ended=running.updated)
        expired = replace(running, remote_expires=running.updated - timedelta(seconds=1))
        unrelated = self.move_record(other)
        for label, before, during, expected in (
            ("already moving", running, running, move_reason),
            ("starts during update", queued, running, move_reason),
            ("starts after save", queued, running,
             "the account move uses the new model and effort if it restarts this unit"),
            ("peer starts after save", queued, running, move_reason),
            ("queued", queued, queued, unresolved),
            ("ended", ended, ended, unresolved),
            ("expired peer", expired, expired, unresolved),
            ("other staff ID", unrelated, unrelated, unresolved),
        ):
            with self.subTest(label=label):
                moves.write_move_progress(before)

                def read_process(pane: str, kind: str, timeout: float) -> pane_reader.NativeAgentProcess:
                    nonlocal during
                    del pane, kind, timeout
                    if label in ("starts after save", "peer starts after save"):
                        during = self.move_record(row)
                        if label == "peer starts after save":
                            during = replace(during, remote_expires=during.updated + timedelta(minutes=1))
                    moves.write_move_progress(during)
                    raise pane_reader.NativeRegistryChanging(process_error)

                with patch.object(FakeHerdr, "native_pane_process", side_effect=read_process) as read:
                    self.assert_panes(self.invoke("units", "opus", "high", panes=((row, pane),)),
                                      1, f"{name}: {expected}\n")
                self.assertEqual(read.call_count, 0 if label == "already moving" else 1)
                self.assertEqual(moves.read_tracked_move(running.progress.batch_id),
                                 before if label == "already moving" else during)
        self.assertEqual(FakeHerdr.calls, [])

    def test_peer_rollout_reports_a_move_that_starts_during_pane_checks(self) -> None:
        name = "fixture-peer-move"
        member = replace(self.member(name, "unit"), id=staff.StaffId(name))
        row, pane = self.row(name, FakePane("claude", "Fixture history"), member=member)
        moving = self.move_record(row)
        record = staff.StaffSnapshot((row,))
        peer_store = self.root / "peer" / "moves.jsonl"
        reason = "pid 21: native registry identity is unavailable; process starts or exits"
        for stage in ("observe", "apply"):
            with self.subTest(stage=stage):
                moves_path = peer_store.parent / "move-progress" / f"{moving.progress.batch_id}.json"
                moves_path.unlink(missing_ok=True)

                def read_labels(*, probe_address: bool) -> session_staff.SessionLabelObservations:
                    del probe_address
                    if stage == "observe":
                        moves.write_move_progress(moving)
                        return session_staff.SessionLabelObservations((), registry_failures=(reason,))
                    return session_staff.SessionLabelObservations((pane,))

                def read_process(pane: str, kind: str, timeout: float) -> pane_reader.NativeAgentProcess:
                    del pane, kind, timeout
                    moves.write_move_progress(moving)
                    raise pane_reader.NativeRegistryChanging(reason)

                def run_peer(arguments: list[str], *, limit: remote.RemoteCallLimit) -> tuple[int, str]:
                    del limit
                    out = io.StringIO()
                    with (staff.supplied_snapshot(record), redirect_stdout(out),
                          patch.object(moves, "store_file", return_value=peer_store),
                          patch.object(unit_lookup, "observed_session_labels", side_effect=read_labels),
                          patch.object(FakeHerdr, "native_pane_process", side_effect=read_process)):
                        status = set_model.on_remote(arguments[1:])
                    return status, out.getvalue()

                with patch.object(remote, "run_remote", side_effect=run_peer) as peer:
                    self.assert_panes(self.invoke("units", "opus", "high", absent=(row,)),
                                      1, f"{name}: an account move of this unit runs\n")
                self.assertEqual(peer.call_count, 1 if stage == "observe" else 2)

    def test_f008_the_ultra_composer_accepts_a_model_change(self) -> None:
        fixture = FakePane("codex", "Fixture history", marker="»", status="gpt-6.1-sol ultra")
        self.assert_panes(self.invoke("producers", "sol", panes=(self.row("brain", fixture),)), 0, "100 percent\n")
        self.assertEqual(FakeHerdr.calls, [("brain", "native-brain", "/model gpt-6.2-sol --reasoning=high")])

    def test_f009_keep_completed_results_when_the_peer_disconnects(self) -> None:
        rows = (self.member("brain"), self.member("morty"))
        with patch.object(remote, "run_remote", side_effect=[
            (0, '{"staff-brain": ["pane", ""], "staff-morty": ["pane", ""]}'),
            (255, '{"staff-brain": ["confirmed", ""]}\n{"staff-morty"'),
        ]) as peer:
            result = self.invoke("producers", "sol", absent=rows)
        self.assertEqual(result[0], 1)
        self.assertTrue(result[1].startswith("morty: invalid reply from mac:"))
        self.assertNotIn("brain:", result[1])
        self.assertEqual(peer.call_args_list[-1].kwargs, {"limit": {"kind": "while link alive"}})

    def test_f009_one_pane_deadline_keeps_the_next_pane_result(self) -> None:
        panes = tuple(self.row(name, FakePane("codex", "Fixture history")) for name in ("brain", "morty"))
        record = staff.StaffSnapshot(tuple(row for row, _ in panes))
        observations = session_staff.SessionLabelObservations(tuple(pane for _, pane in panes))
        output = io.StringIO()

        def update(place: unit_lookup.Place, identity: str, target: models_registry.LaunchSettings,
                   checks: set_model.ScreenChecks) -> str:
            del identity, target, checks
            self.assertTrue(math.isfinite(worker_lifecycle.effective_deadline()))
            if place.pane == "brain":
                raise TimeoutError("fixture deadline")
            return ""

        with (staff.supplied_snapshot(record), patch.object(unit_lookup, "observed_session_labels", return_value=observations),
              patch.object(set_model, "update_pane", side_effect=update), redirect_stdout(output)):
            self.assertEqual(set_model.on_remote(["apply", "codex", "gpt-6.2-sol", "high",
                                                 "staff-brain", "native-brain", "staff-morty", "native-morty"]), 0)
        self.assertEqual(output.getvalue().splitlines(), [
            '{"staff-brain": ["failed", "the pane exceeded its update deadline"]}',
            '{"staff-morty": ["confirmed", ""]}',
        ])

    def closed_pane_result(self, second: session_staff.SessionLabelObservations) -> tuple[int, str, str]:
        """Update three sessions when the middle pane has no row after the first observation."""
        FakeHerdr.calls.clear()
        panes = tuple(self.row(name, FakePane("codex", "Fixture history")) for name in ("alpha", "brain", "morty"))
        first = session_staff.SessionLabelObservations(tuple(pane for _, pane in panes))
        read_row = FakeHerdr.pane_row

        def pane_row(client: FakeHerdr, pane: str) -> pane_reader.PaneIdentity | pane_reader.NoPane:
            return pane_reader.NoPane(pane) if pane == "brain" else read_row(client, pane)

        record = staff.StaffSnapshot(tuple(row for row, _ in panes))
        out, err = io.StringIO(), io.StringIO()
        with (staff.supplied_snapshot(record), patch.object(FakeHerdr, "pane_row", pane_row),
              patch.object(unit_lookup, "observed_session_labels", side_effect=[first, second]),
              redirect_stdout(out), redirect_stderr(err)):
            code = shutdown.main([set_model.COMMAND, "producers", "sol", "high"])
        command = "/model gpt-6.2-sol --reasoning=high"
        self.assertEqual(FakeHerdr.calls, [(name, f"native-{name}", command) for name in ("alpha", "morty")])
        return code, out.getvalue(), err.getvalue()

    def test_a_pane_that_closes_during_the_update_is_not_a_failure(self) -> None:
        self.assert_panes(self.closed_pane_result(session_staff.SessionLabelObservations(())), 0, "100 percent\n")

    def test_a_live_session_with_an_unknown_terminal_fails_alone(self) -> None:
        _, live = self.row("brain", FakePane("codex", "Fixture history"))
        self.assert_panes(self.closed_pane_result(session_staff.SessionLabelObservations((live,))),
                          1, "brain: brain: the terminal is unknown\n")

    def test_an_unknown_second_observation_keeps_the_first_failure(self) -> None:
        unknown = session_staff.SessionLabelObservations((), registry_failures=("the registry is unreadable",))
        self.assert_panes(self.closed_pane_result(unknown), 1, "brain: brain: the terminal is unknown\n")

    def test_a_pane_that_closes_on_the_peer_is_not_a_failure(self) -> None:
        row, pane = self.row("brain", FakePane("codex", "Fixture history"))
        live, closed = session_staff.SessionLabelObservations((pane,)), session_staff.SessionLabelObservations(())
        for label, observations in (("before the update", [live, closed]), ("during the update", [live, live, closed])):
            with self.subTest(closed=label):
                reads = iter(observations)

                def run_peer(arguments: list[str], *, limit: remote.RemoteCallLimit) -> tuple[int, str]:
                    del limit
                    out = io.StringIO()
                    with (staff.supplied_snapshot(staff.StaffSnapshot((row,))), redirect_stdout(out),
                          patch.object(FakeHerdr, "pane_row", return_value=pane_reader.NoPane("brain")),
                          patch.object(unit_lookup, "observed_session_labels", side_effect=reads)):
                        status = set_model.on_remote(arguments[1:])
                    return status, out.getvalue()

                with patch.object(remote, "run_remote", side_effect=run_peer) as peer:
                    self.assert_panes(self.invoke("producers", "sol", absent=(row,)), 0, "100 percent\n")
                self.assertEqual(peer.call_count, 2)
                self.assertEqual(list(reads), [])
        self.assertEqual(FakeHerdr.calls, [])

    def test_f010_publication_failure_keeps_local_saves_and_pane_results(self) -> None:
        panes = tuple(self.row(name, FakePane("codex", "Fixture history", refuses=refuses))
                      for name, refuses in (("new", False), ("morty", True)))
        save = models_registry.save_registry

        def fail_publication(path: Path, before: str, after: str, description: str) -> models_registry.SavedRegistry:
            saved = save(path, before, after, description)
            return saved._replace(publication=models_registry.RegistryPublication.UNCONFIRMED, detail="fixture SSH failure")

        with patch.object(models_registry, "save_registry", side_effect=fail_publication):
            code, out, err = self.invoke("producers", "sol", panes=panes)
        self.assertEqual((code, out), (1, "morty: unconfirmed\n"))
        self.assertEqual(err.splitlines(), [
            "role default: saved locally", "role default: publication unconfirmed: fixture SSH failure",
        ])
        self.assertEqual(self.saved_profile(), "codex:sol:high, claude:fable:high")

    def test_f011_use_the_production_resolver_for_claude_showrunners(self) -> None:
        self.assert_panes(self.invoke("showrunners", "fable"), 0, "100 percent\n")
        config = models_registry.parse_registry(self.registry.read_text())
        self.assertEqual(config["roles"]["unit"], "claude:opus:medium")
        self.assertEqual(config["roles"]["showrunner"], "claude:fable:high")
        self.assertEqual(models_registry.launch_settings("production", "showrunner", "claude"),
                         models_registry.LaunchSettings("claude", "fable", "high", ""))

    def test_unknown_model_lists_names_before_any_change(self) -> None:
        code, out, error = self.invoke("producers", "unknown", "high")
        self.assertEqual((code, out), (2, ""))
        self.assertIn("Valid models:", error)
        for name in ("fable", "opus", "sol", "astra"):
            self.assertIn(name, error)
        self.assertEqual(self.registry.read_text(), REGISTRY)
        self.assertEqual(FakeHerdr.calls, [])


class AccountProfileRetryTests(unittest.TestCase):
    def test_resume_keeps_the_new_workers_account_after_a_staged_profile(self) -> None:
        from scripts.production import worker as worker_commands

        folder = Path(self.enterContext(tempfile.TemporaryDirectory()))
        fixture = set_up_pane_move(self, folder / "move-templates", test_roles=False)
        worker = fixture.worker("paused-codex", family="codex", live=False)
        _ = staff.set_worker_role(worker.id, staff.KnownWorkerRole("impl"))
        _ = staff.set_run(fixture.owner.id, staff.OpenRun(fixture.run_dir))
        at = datetime.now(timezone.utc).isoformat()
        _ = staff.set_home(worker.id, staff.SessionHome(fixture.root / ".codex3"))
        _ = staff.set_hold(worker.id, staff.Paused(at, "", "Fixture pause."))
        _ = checked_groups_file(role_map.groups_file())
        role_map.write_role_map(role_map.RoleMapChange("workers", "codex1", "Initial.", at))
        scope = moves.ProfileMoveScope("worker", worker.id)
        target = moves.ProfileMoveTarget("gpt-test", "medium", "codex1")
        request = uuid4().hex
        choice = accounts.PickReason("codex1", accounts.NoWindow(), accounts.NoWindow(), "ready")
        with (patch.object(accounts, "codex_home_label", return_value="codex3"),
              patch.object(accounts, "profile_account_capacity", return_value=accounts.ProfileAccountCapacity("codex1", (choice,)))):
            preview = accounts.preview_move(scope, target, request)
            with (patch.object(models_registry, "apply_profile_edit", side_effect=OSError("Fixture interruption")),
                  self.assertRaisesRegex(OSError, "Fixture interruption")):
                _ = accounts.apply_move(preview["preview_id"], request, scope=scope, target=target)
            self.assertTrue(moves.paused_profile_operation(worker.id, "workers"))
            role_map.write_role_map(role_map.RoleMapChange("workers", "codex2", "Changed.", at))
            with (patch.object(stop_resume, "member_machine", return_value=""),
                  patch.object(worker_commands, "restore", return_value=worker_commands.ExitCode.OK),
                  redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()) as errors):
                self.assertEqual(shutdown.main(["resume", worker.id]), 0, errors.getvalue())
            launch = member_launch.configured_launch(worker.id)
            self.assertEqual((launch.account.label, launch.effort), ("codex2", "medium"))
            self.assertEqual(moves.paused_profile_operation(worker.id, "workers"), "")
            self.assertEqual(fixture.world.launches, [])

    def test_paused_same_family_move_blocks_resume_until_profile_and_pin_publish(self) -> None:
        from scripts.accounts.test_moves import ProfileWorkerGroupTests
        from scripts.agents import member_launch

        folder = Path(self.enterContext(tempfile.TemporaryDirectory()))
        fixture = set_up_pane_move(self, folder / "move-templates")
        worker = fixture.worker("i1716-fixture-paused-publication", live=False)
        fixture.dispatch(worker, status="completed")
        registry = ProfileWorkerGroupTests.profile_registry(fixture, "claude")
        at = datetime.now(timezone.utc).isoformat()
        _ = staff.set_hold(worker.id, staff.Paused(at, "", "Fixture pause."))
        _ = checked_groups_file(role_map.groups_file())
        role_map.write_role_map(role_map.RoleMapChange("showrunners", "claude3", "Fixture account.", at))
        set_fixture_test_route(fixture.root / "home", claude="claude1", codex="codex9")
        self.assertTrue(moves.pin_member(worker.id, "showrunners", "claude1", test_member=True))
        set_fixture_test_route(fixture.root / "home", claude="claude2", codex="codex9")
        scope = set_model.ProfileMoveScope("worker", worker.id)
        target = set_model.ProfileMoveTarget("opus", "medium", "claude2")
        request = "paused-profile-publication-fixture"
        preview = accounts.preview_move(scope, target, request)
        self.assertTrue(preview["eligible"], preview)
        before = registry.read_bytes()

        def apply() -> moves.ProfileMoveResult:
            return accounts.apply_move(preview["preview_id"], request, scope=scope, target=target)

        with patch.object(set_model, "_publish_named_edit", side_effect=OSError("Fixture publication interrupted.")):
            with self.assertRaisesRegex(OSError, "publication interrupted"):
                _ = apply()
        self.assertEqual(registry.read_bytes(), before)
        with self.assertRaisesRegex(member_launch.LaunchConfigurationRefused, "paused profile move is pending"):
            _ = member_launch.configured_launch(worker.id)
        receipt = moves.profile_submission_for_request(request)
        self.assertIsNotNone(receipt)
        result = apply()
        self.assertEqual((result.exit_code, result.report.get("status")), (0, "scheduled"), result.report)
        launch = member_launch.configured_launch(worker.id)
        self.assertEqual((launch.account.label, launch.effort), ("claude2", "medium"))
        self.assertEqual(fixture.world.launches, [])

    def test_retry_saves_the_running_account_after_a_worker_row_hold(self) -> None:
        from scripts.accounts.test_moves import ProfileWorkerGroupTests

        folder = Path(self.enterContext(tempfile.TemporaryDirectory()))
        fixture = set_up_pane_move(self, folder / "move-templates", test_roles=False)
        worker = fixture.worker()
        fixture.dispatch(worker)
        _ = ProfileWorkerGroupTests.profile_registry(fixture, "claude")
        home = fixture.account_home("claude1")
        _ = staff.set_home(worker.id, staff.SessionHome(home))
        fixture.world.locations["w1:p1"]["agent_session"] = {"value": worker.current_session}
        pid = fixture.world.foreground["w1:p1"][0]
        fixture.world.processes[pid].environment["CLAUDE_CONFIG_DIR"] = str(home)
        _ = checked_groups_file(role_map.groups_file())
        role_map.write_role_map(role_map.RoleMapChange("showrunners", "claude2", "Fixture group.",
                                                     datetime.now(timezone.utc).isoformat()))
        scope = moves.ProfileMoveScope("workers", worker.id)
        target = moves.ProfileMoveTarget(account="claude1")
        request = uuid4().hex
        ready = accounts.PickReason("claude1", accounts.NoWindow(), accounts.NoWindow(), "ready")
        with (patch.object(accounts, "profile_account_capacity", return_value=accounts.ProfileAccountCapacity("claude1", (ready,))),
              patch.object(accounts, "check_profile_switch_account", return_value=accounts.NamedAccount("claude1", home)),
              patch.object(set_model, "verify_live_pane_profile")):
            preview = accounts.preview_move(scope, target, request)
            with patch.object(worker_panes, "check_worker_lock", return_value=worker_panes.Kept("row held")):
                first = accounts.apply_move(preview["preview_id"], request, scope=scope, target=target)
            self.assertEqual(first.report.get("status"), "pending")
            self.assertIn("row held", first.report["reason"])
            self.assertIsInstance(moves.member_pin(worker.id, "showrunners", test_member=False), moves.FollowMemberGroup)
            retry = accounts.apply_move(preview["preview_id"], request, scope=scope, target=target)
            self.assertEqual(retry.report.get("status"), "confirmed", retry.report)
            self.assertEqual(moves.member_pin(worker.id, "showrunners", test_member=False),
                             note_file.NumberedAccountLabel("claude", 1))
        fixture.stop.assert_not_called()
        self.assertEqual(fixture.world.launches, [])

    def test_retry_finishes_the_peer_claim_without_moving_the_worker_again(self) -> None:
        from scripts.accounts.test_moves import WorkerGroupAdmissionTests
        from scripts.herdr.test_worker_panes import PaneWorld

        folder = Path(self.enterContext(tempfile.TemporaryDirectory()))
        fixture = set_up_pane_move(self, folder / "move-templates")
        with (fixture.root / "conf/shutdown.conf").open("a") as settings:
            _ = settings.write("# range: 0..300\nstart_seconds=20\n")
        world = fixture.world
        assert isinstance(world, PaneWorld)
        _ = cast(object, self.enterContext(world.process_starts()))
        worker = fixture.worker("i1716-gomez-2-account-peer-retry")
        fixture.dispatch(worker)
        registry = fixture.root / "conf/models.conf"
        _ = write_registry(registry, {"roles": {"worker.implement": "claude:opus:high"}},
                           base_text=registry.read_text() + conf_fixture.APPROVED_MODEL_PROFILES)
        WorkerGroupAdmissionTests.record_pane_receipts(fixture, worker, "claude2")
        catalog = claude_catalog_environment(fixture.account_home("claude2"), {"opus": "claude-opus-4-8"})
        _ = cast(object, self.enterContext(patch.dict(os.environ, {"PATH": catalog["PATH"]})))
        source = fixture.account_home("claude1")
        _ = staff.set_home(worker.id, staff.SessionHome(source))
        _ = staff.set_home(fixture.owner.id, staff.SessionHome(source))
        source_pid = fixture.world.foreground["w1:p1"][0]
        fixture.world.processes[source_pid].environment["CLAUDE_CONFIG_DIR"] = str(source)
        at = datetime.now(timezone.utc).isoformat()
        _ = checked_groups_file(role_map.groups_file())
        role_map.write_role_map(role_map.RoleMapChange("showrunners", "claude1", "Fixture group.", at))
        set_fixture_test_route(fixture.root / "home", claude="claude2", codex="codex9")
        authority_store = moves.store_file()
        serve = WorkerGroupAdmissionTests().use_pane_peer(fixture)
        finishes: list[tuple[str, ...]] = []

        def send(arguments: tuple[str, ...], *, record_timeout: bool = True) -> str:
            del record_timeout
            if arguments[:2] == ("member-move-claim", "finish"):
                finishes.append(arguments)
                if len(finishes) == 1:
                    raise OSError("Fixture lost the peer finish call.")
            return serve(arguments)

        scope = set_model.ProfileMoveScope("workers", worker.id)
        target = set_model.ProfileMoveTarget(account="claude2")
        request = worker.name + "-request"
        with (patch.object(role_map, "is_role_map_host", return_value=False),
              patch.object(role_map, "ssh_role_map", side_effect=send),
              patch.object(fixture.world, "command_footer", return_value=("Opus 4.8 high",)),
              patch.object(accounts, "move_profile_account", wraps=accounts.move_profile_account) as executor):
            preview = accounts.preview_move(scope, target, request)
            pending = accounts.apply_move(preview["preview_id"], request, scope=scope, target=target)
            self.assertEqual((pending.exit_code, pending.report.get("status")), (1, "pending"), pending.report)
            self.assertIn("move completion unconfirmed", pending.report["reason"])
            with patch.object(moves, "store_file", return_value=authority_store):
                claim = moves.read_member_move_claims(worker.id).admitted
            assert isinstance(claim, moves.MemberMoveClaim)
            self.assertEqual(claim.request.operation, pending.report.get("operation_id"))

            result = accounts.apply_move(preview["preview_id"], request, scope=scope, target=target)
            self.assertEqual((result.exit_code, result.report.get("status"), result.report.get("observed_account")),
                             (0, "confirmed", "claude2"), result.report)
            self.assertEqual(accounts.apply_move(preview["preview_id"], request, scope=scope, target=target), result)
            executor.assert_called_once()
        finish = ("member-move-claim", "finish", worker.id, claim.request.operation, str(claim.generation))
        self.assertEqual(finishes, [finish, finish])
        self.assertIs(moves.read_member_move_claims(worker.id).admitted, moves.NoAdmittedMemberMove.NONE)
        with patch.object(moves, "store_file", return_value=authority_store):
            self.assertIs(moves.read_member_move_claims(worker.id).admitted, moves.NoAdmittedMemberMove.NONE)
        self.assertEqual(fixture.world.stops, [worker.current_session])
        self.assertEqual(len(fixture.world.launches), 1)
        self.assertEqual(len([command for command in fixture.world.commands if command[:2] == ("agent", "prompt")]), 1)


if __name__ == "__main__":
    _ = unittest.main()
