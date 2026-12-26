"""Check pilot launch, continuation, and Accounts contracts with private state."""
from __future__ import annotations

from contextlib import ExitStack, redirect_stdout
from dataclasses import replace
from datetime import datetime, timezone
import io
import json
import os
import re
import shlex
import subprocess
import sys
from pathlib import Path
import tempfile
from typing import cast, override
import unittest
from unittest.mock import patch
from uuid import uuid4

from scripts.accounts import accounts, moves, role_map, session_state
from scripts.agents import member_launch, remote, restart, shutdown, shutdown_record, stop_resume
from scripts.astra import astra_work
from scripts.direct import assign
from scripts.hooks import codex_hooks
from scripts.hooks.test_codex_hooks import STUB
from scripts.agents.test_catch_up import claude_record, codex_item, codex_message
from scripts.herdr import pane_reader, herdr, pane_launch, turn_end, worker_panes
from scripts.herdr.herdr_types import HerdrFailure
from scripts.lib import conf, conf_fixture, models_registry, session_folder
from scripts.lint.memory_test_support import write_config_fixture
from scripts.lib.fsync_test_support import fsync_skipped
from scripts.lib.groups_file_test_support import checked_groups_file
from scripts.lib.test_hang_guard import TEST_HANG_GUARD_SECS
from scripts.lib.test_models_registry import write_registry
from scripts.production import document_job, staff
from scripts.production.cli_fixture import invoke_cli
from scripts.production.staff_test_support import fixture_runtime_id
from scripts.review_links import accounts_page, console
from scripts.review_links.setting_controls_test_support import CLI_CONFIG_FIXTURE, MODEL_CONFIG_FIXTURE
from scripts.whoami import agent_accounts, note_file, quota_state, run_out


SCRIPTS = Path(__file__).resolve().parents[1]


class RoleFamilyPilotTests(unittest.TestCase):
    root: Path = Path()
    staff_file: Path = Path()
    registry: Path = Path()

    def __init__(self, methodName: str = "runTest") -> None:
        super().__init__(methodName)
        self.parent: staff.StaffRow = staff.StaffRow(staff.StaffId(str(uuid4())), "test_showrunner", "i1716-pilot-parent",
            staff.StaffRoot(), current_session=staff.StaffId(str(uuid4())))
        self.unit: staff.StaffRow = staff.StaffRow(staff.StaffId(str(uuid4())), "test_unit", "i1716-pilot-unit",
            staff.ReportsTo(self.parent.id), current_session=staff.StaffId(str(uuid4())), unit_type=staff.UnitDetails("direct"))

    @override
    def setUp(self) -> None:
        # Fixture files live in a temporary folder. On a loaded disk each sync can wait for seconds.
        _ = self.enterContext(fsync_skipped())
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        config = self.root / "config"
        config.mkdir()
        _ = (config / "build_folders.conf").write_text(f"roots.build={self.root / 'build'}\n"
            + f"roots.session={self.root / 'sessions'}\n" + f"roots.system={self.root / 'tmp'}\n"
            + "# range: 0.001..\nlocks.probe_wait_seconds=2\n"
            + "# range: 0.001..\nlocks.probe_retry_seconds=0.01\n", encoding="utf-8")
        conf_fixture.write_session_retries_fixture(config)
        _ = (config / "catch_up.conf").write_text(
            "".join(f"# whole: 1..\n{key}={value}\n" for key, value in
                    (("blocks", 2), ("message_chars", 4000), ("tool_chars", 500), ("window_bytes", 4096))),
            encoding="utf-8")
        _ = (config / "direct.conf").write_text(
            "# range: 0..1\nworker_split_ratio=0.5\n# range: 1..60\npane_agent_start_seconds=1\n"
            + "# range: 0.01..600\nworker_publish_lock_seconds=15\n", encoding="utf-8")
        self.staff_file = self.root / "staff.json"
        self.registry = config / "models.conf"
        routes = role_map.RoleMap(role_map.StoredGroupSelections(units="claude1", showrunners="claude1", producers="claude1"),
                                  "codex2", test=role_map.TestAccounts(claude="claude1", codex="codex2"))
        account_state = self.root / ".local/state/accounts"
        account_state.mkdir(parents=True)
        groups = checked_groups_file(account_state / "groups.json")
        _ = groups.write_text(json.dumps({**routes.groups, "test": {"claude": "claude1", "codex": "codex2"}}), encoding="utf-8")
        _ = (account_state / "accounts.json").write_text(json.dumps({"workers": routes.workers}), encoding="utf-8")
        _ = write_registry(self.registry, {"roles": {
            "design_reviewer": "claude:sonnet:medium", "worker.review": "codex:sol:high",
        }}, base_text=MODEL_CONFIG_FIXTURE)
        _ = (config / "cli.conf").write_text(CLI_CONFIG_FIXTURE, encoding="utf-8")
        _ = (config / "review_links.conf").write_text("""# range: 1..60
page_refresh_seconds=15
# range: 0..60
page_typing_quiet_seconds=2
# range: 1..10
accounts_move_refresh_seconds=2
# whole: 1..120
page_request_timeout_seconds=30
# whole: 0..120
accounts_moves_shown_after_end_minutes=10
# whole: 0..100
accounts_fable_dim_left_percent=1
# whole: 0..100
accounts_quota_warning_percent=5
# whole: 0..100
accounts_quota_urgent_percent=2
# whole: 1..
accounts_quota_same_window_seconds=3600
""", encoding="utf-8")
        _ = (config / "accounts.conf").write_text(f"""notes_directory={self.root / 'notes'}
# whole: 1..60
group_stop_drain_seconds=10
# whole: 1..
rate.lookback_minutes=60
# whole: 1..
rate.last_rise_reach_minutes=120
# whole: 1..
rate.restart_usage_report_delay_minutes=5
# whole: 1..
usage_stale_minutes=10
# whole: 1..
github_unlock_notice_days=3
# range: 0..100
move.next_percent=0
""", encoding="utf-8")
        _ = (config / "shutdown.conf").write_text("# range: 1..60\nstart_seconds=3\n", encoding="utf-8")
        _ = (config / "console.conf").write_text("""# range: 0..120
status.round_trip_limit_seconds=1
# range: 0..120
status.render_limit_seconds=1
# range: 0..120
status.reading_delay_seconds=1
# range: 1..120
status.accounts.age_limit_seconds=45
""", encoding="utf-8")
        _ = (config / "user_zone.conf").write_text("zone=UTC\n", encoding="utf-8")
        _ = write_config_fixture(config / "machines.conf")
        _ = (config / "staff.conf").write_text(
            "producer_workspace=pilot-producers\n" + "# range: 1..\ndelivery_receipt_days=1\n", encoding="utf-8")
        _ = (config / "statusline.conf").write_text("", encoding="utf-8")
        for folder in (".claude", ".claude1", ".codex", ".codex2", "unit", "run", "bin", "tmp", "sessions", "proc"):
            (self.root / folder).mkdir()
        (self.root / "repository/config").mkdir(parents=True)
        (self.root / ".claude/scripts").symlink_to(SCRIPTS, target_is_directory=True)
        _ = (self.root / ".codex/models_cache.json").write_text(json.dumps({"models": [
            {"slug": "gpt-6.2-astra", "visibility": "list", "supported_reasoning_levels": [{"effort": "xhigh"}]},
            {"slug": "gpt-6.2-sol", "visibility": "list", "supported_reasoning_levels": [{"effort": "high"}]},
        ]}), encoding="utf-8")
        _ = cast(object, self.enterContext(patch.dict(os.environ, {
            "HOME": str(self.root), "PATH": os.environ.get("PATH", os.defpath),
            "CONF_DIR": str(config), "STAFF_FILE": str(self.staff_file),
            "MODELS_CONFIG_FILE": str(self.registry), "MODELS_CONFIG_PUBLISH": "0", "MODELS_CONFIG_TIER_ONLY": "1",
            "XDG_STATE_HOME": str(self.root / "state"), "SHUTDOWN_STATE_DIR": str(self.root / "shutdown"),
            "REVIEW_LINKS_ROOT": str(self.root / "review"), "SESSION_TEMP_ROOT": str(self.root / "sessions"),
            "CODEX_HOME": str(self.root / ".codex2"), "CLAUDE_CONFIG_DIR": str(self.root / ".claude1"),
            "CLAUDE_PYTHON": sys.executable, "TMPDIR": str(self.root / "tmp"), "GIT_CONFIG_NOSYSTEM": "1",
            "PYTHONDONTWRITEBYTECODE": "1", "GIT_CONFIG_GLOBAL": os.devnull,
            "VERIFY_SCRIPT_PIN": str(SCRIPTS.parent), "VERIFY_SCRIPT_REPO": str(self.root / "repository"),
            "VERIFY_PROC_ROOT": str(self.root / "proc"), "DEVTOOLS_TEST_LIVE_BUILD_ROOT": str(self.root / "host-build"),
            "SESSION_FORMER_ROOT": str(self.root / "former-sessions"),
        }, clear=True)))
        _ = self.enterContext(patch.object(tempfile, "tempdir", str(self.root / "tmp")))
        _ = self.enterContext(patch.object(conf, "_read_repository", side_effect=AssertionError("Repository config read.")))
        _ = self.enterContext(patch.object(role_map, "is_role_map_host", return_value=True))
        _ = self.enterContext(patch.object(role_map, "read_role_map", return_value=routes))
        _ = self.enterContext(patch.object(accounts, "read_authoritative_role_map", return_value=routes))
        _ = self.enterContext(patch.object(moves, "store_file", return_value=self.root / "moves.jsonl"))
        _ = self.enterContext(patch.object(run_out, "READINGS_LOG", self.root / "readings.jsonl"))
        self.unit = replace(self.unit, worktree=staff.PresentWorktree(remote.local_machine(), self.root / "unit"),
                            home=staff.SessionHome(self.root / ".claude1"), run=staff.OpenRun(self.root / "run"),
                            ownership=staff.RecordedOwnership(1, "claude", remote.local_machine()))
        self.write_staff(self.unit)

    def write_staff(self, unit: staff.StaffRow, *workers: staff.StaffRow) -> None:
        _ = self.staff_file.write_text(staff.StaffSnapshot((self.parent, unit, *workers)).encode(), encoding="utf-8")

    def accounts_page(self, *members: tuple[staff.StaffRow, str, accounts.ObservedSessionModel],
                      move_form: bool = False) -> str:
        counts: dict[tuple[Path, str], dict[str, session_state.SessionState]] = {}
        models: dict[tuple[Path, str], accounts.CountedSessionModel] = {}
        names: dict[tuple[Path, str], str] = {}
        for member, role, model in members:
            assert isinstance(member.home, staff.SessionHome)
            folder, identity = member.home.path, member.current_session
            counts.setdefault((folder, role), {})[identity] = "busy"
            models[folder, identity] = model
            names[folder, identity] = member.name
        rows = tuple(accounts_row(label, self.root / f".{label}") for label in ("claude1", "codex2"))
        observed = accounts.LocalRoleSessions(counts, {}, (), (), (), False, frozenset(), models, names)
        counted, _ = accounts._count_role_sessions(rows, observed)  # pyright: ignore[reportPrivateUsage]
        reading = accounts.StatusReading(counted, (), (), timezone.utc, datetime.now(timezone.utc),
                                         local_sessions=observed)
        with (patch.object(accounts, "read_status", return_value=reading),
              patch.object(quota_state, "no_worker_mode", return_value=False),
              patch.object(accounts_page, "tokens_board", return_value=""),
              patch.object(accounts_page, "github_unlock_board", return_value=""),
              patch.object(accounts_page, "logins_board", return_value=""),
              patch.object(accounts_page, "active_faults", return_value="")):
            if move_form:
                return accounts_page.page(document_jobs=staff.local_snapshot(), serve_move_form=True).decode()
            return accounts_page.page().decode()

    def assert_model(self, page: str, member: staff.StaffRow, model: str, effort: str, role: str) -> None:
        self.assertIn(f'id="model-count-{model}-{effort}-{role}" tabindex="0" aria-label="1: {member.name}"', page)

    def test_codex_unit_uses_workers_pool_and_appears_under_units(self) -> None:
        _ = write_registry(self.registry, {"roles": {"unit": "codex:astra:xhigh"}}, update=True)
        launch = member_launch.configured_launch(self.unit.id)
        self.assertEqual((launch.account.label, launch.model, launch.effort), ("codex2", "gpt-6.2-astra", "xhigh"))
        self.assertEqual(launch.arguments(), ["--model", "gpt-6.2-astra", "-c", 'model_reasoning_effort="xhigh"'])
        published = replace(self.unit, home=staff.SessionHome(self.root / ".codex2"),
                            ownership=staff.RecordedOwnership(1, "codex", remote.local_machine()))
        self.write_staff(published)
        page = self.accounts_page((published, "units", accounts.ObservedSessionModel(launch.model, launch.effort)))
        self.assert_model(page, published, launch.model, launch.effort, "units")
        self.assertNotIn(f'id="model-count-{launch.model}-{launch.effort}-workers"', page)

    def test_document_roles_have_fresh_launch_arguments_and_separate_counts(self) -> None:
        designer = self.document_worker("designer", "astra-designer", "codex", self.root / ".codex2")
        reviewer = self.document_worker("reviewer", "astra-reviewer", "claude", self.root / ".claude1")
        ordinary = self.document_worker("ordinary", "review", "codex", self.root / ".codex2")
        self.write_staff(self.unit, designer, reviewer, ordinary)

        design_dir = self.root / "design"
        review_dir = self.root / "review-input"
        design_dir.mkdir()
        review_dir.mkdir()
        design = worker_panes.launch_policy("astra-designer")
        review = worker_panes.launch_policy("astra-reviewer")
        design_arguments = worker_panes.launch_arguments(design, "", design_dir)
        review_arguments = worker_panes.launch_arguments(review, "", review_dir)
        self.assertEqual((design.settings.kind, design.settings.model, design.settings.effort),
                         ("codex", "gpt-6.2-astra", "xhigh"))
        self.assertEqual((review.settings.kind, review.settings.model, review.settings.effort),
                         ("claude", "sonnet", "medium"))
        self.assertEqual(design_arguments[design_arguments.index("-C") + 1], str(design_dir))
        self.assert_fresh_launch("codex", design_arguments)
        self.assert_fresh_launch("claude", review_arguments)
        self.assertEqual(review_arguments[review_arguments.index("--permission-mode") + 1], "plan")
        self.assertNotEqual(designer.current_session, reviewer.current_session)
        page = self.accounts_page(
            (designer, "workers", accounts.ObservedSessionModel(design.settings.model, design.settings.effort)),
            (reviewer, "workers", accounts.ObservedSessionModel("claude-sonnet-fixture", review.settings.effort)),
            (ordinary, "test_worker", accounts.ObservedSessionModel("gpt-6.2-sol", "high")),
            move_form=True,
        )
        after = self.accounts_page(
            (reviewer, "workers", accounts.ObservedSessionModel("claude-sonnet-fixture", review.settings.effort)),
            (ordinary, "test_worker", accounts.ObservedSessionModel("gpt-6.2-sol", "high")),
            move_form=True,
        )
        for markup, codex_busy in ((page, 2), (after, 1)):
            _, label, rest = markup.partition('aria-label="test_worker busy sessions, last 24 hours"')
            self.assertTrue(label)
            details = "</tr>".join(rest.split("</tr>", 3)[1:3])
            for account, busy in (("codex2", codex_busy), ("claude1", 1)):
                self.assertRegex(details, rf'>{account}</span></td><td class="right">{busy}</td>')
            self.assertNotIn('data-model-sort="designer"', markup)
            self.assertNotIn('data-model-sort="reviewer"', markup)
            for model in ("gpt-6.2-astra-xhigh", "claude-sonnet-fixture-medium", "gpt-6.2-sol-high"):
                self.assertNotIn(f'id="model-count-{model}-workers"', markup)

    def document_worker(self, name: str, role: staff.WorkerRole, family: staff.NativeFamily, home: Path) -> staff.StaffRow:
        return staff.StaffRow(staff.StaffId(str(uuid4())), "test_worker", f"i1716-pilot-{name}", staff.ReportsTo(self.unit.id),
                              current_session=staff.StaffId(str(uuid4())), role=staff.KnownWorkerRole(role),
                              home=staff.SessionHome(home), ownership=staff.RecordedOwnership(1, family, remote.local_machine()))

    def test_document_roles_use_next_job_profiles_without_inheriting_history(self) -> None:
        checkout = self.root / "documents"
        checkout.mkdir()
        self.install_document_hooks()
        previous: list[str] = []
        sessions: set[str] = set()
        roles: tuple[tuple[staff.DocumentJobRole, staff.WorkerRole], ...] = (
            ("designer", "astra-designer"), ("reviewer", "astra-reviewer"))
        profiles = tuple(replace(self.document_worker(role, worker_role, "claude", self.root / ".claude1"),
                                 name=f"pilot-document-profile-{role}") for role, worker_role in roles)
        self.write_staff(self.unit, *profiles)
        for (role, _), member in zip(roles, profiles, strict=True):
            name = member.name
            settings = ["set-model", role, "opus", "high", "--member", name, "--request-id", uuid4().hex]
            with redirect_stdout(io.StringIO()) as output:
                self.assertEqual(shutdown.main([*settings, "--dry-run"]), 0)
            keys = cast(dict[str, object], json.loads(output.getvalue()))
            preview_id = keys["preview_id"]
            assert isinstance(preview_id, str)
            with redirect_stdout(io.StringIO()):
                self.assertEqual(shutdown.main([*settings, "--preview-id", preview_id]), 0)
            with self.subTest(role=role, family="claude"):
                self.assert_document_job(checkout, role, name, "claude", previous, sessions)

            fields = dict(action="preview", scope={"profile_key": f"{role}.{name}"},
                          target={"profile": "codex:astra:xhigh"}, request_id=uuid4().hex)
            preview = console.accounts_move(console.accounts_move_request(fields))
            saved = console.accounts_move(console.accounts_move_request(
                {**fields, "action": "submit", "preview_id": preview["preview_id"]}))
            self.assertEqual(saved["state"], "saved", saved)
            with self.subTest(role=role, family="codex"):
                self.assert_document_job(checkout, role, name, "codex", previous, sessions)
        self.assertEqual(len(sessions), 4)

    def install_document_hooks(self) -> None:
        binary = self.root / "bin/codex"
        server = binary.with_name("codex-app-server")
        _ = server.write_text(STUB.replace("__PYTHON__", sys.executable), encoding="utf-8")
        server.chmod(0o700)
        for executable in (binary, binary.with_name("claude")):
            _ = executable.write_text(f"#!{sys.executable}\n"
                + "import json, os, sys\nfrom uuid import uuid4\n"
                + "args = sys.argv[1:]\n"
                + f"if args[-1:] == ['app-server']: os.execv({str(server)!r}, [{str(server)!r}, *args])\n"
                + "native = args[args.index('--session-id') + 1] if '--session-id' in args else str(uuid4())\n"
                + "print(json.dumps([native, args, dict(os.environ), os.getcwd()]))\n", encoding="utf-8")
            executable.chmod(0o700)
        herdr_fixture = self.root / "bin/herdr"
        # The test answers each Herdr request. No process can reach the real program.
        _ = herdr_fixture.write_text("#!/bin/sh\nexit 1\n", encoding="utf-8")
        herdr_fixture.chmod(0o700)
        managed = self.root / "config/managed-settings.json"
        _ = managed.write_text("{}\n", encoding="utf-8")
        system_managed = (Path("/Library/Application Support/ClaudeCode") if sys.platform == "darwin"
                          else Path("/etc/claude-code")) / "managed-settings.json"
        read_text = Path.read_text

        def read_settings(path: Path, encoding: str | None = None, errors: str | None = None,
                          newline: str | None = None) -> str:
            return read_text(managed if path == system_managed else path, encoding, errors, newline)

        _ = self.enterContext(patch.object(Path, "read_text", new=read_settings))
        _ = (self.root / "config/copies.conf").write_text(
            f"remote_registry={self.root / 'copy-mirrors'}\n"
            + "# range: 0.001..\ngit_timeout_seconds=30\n"
            + "# range: 0.001..\nguard_timeout_seconds=10\n"
            + "# whole: 1..\nguard_choice_limit=32\n"
            + "# whole: 1..\nmax_shell_work=131072\n"
            + "# whole: 1..\nmax_syntax_depth=32\n"
            + "allow.copies/copies.py=The fixture allows the copy command.\n", encoding="utf-8")
        os.environ.update(PATH=f"{binary.parent}{os.pathsep}{os.environ['PATH']}", HERDR_BIN=str(herdr_fixture),
                          STUB_STATE=str(self.root / "codex-hook-server.json"), CLAUDE_BIN=str(binary.with_name("claude")))
        self.assertEqual(Path(os.environ["CODEX_HOME"]), self.root / ".codex2")
        installed = invoke_cli(codex_hooks, codex_hooks.main, ["install"], dict(os.environ), self.root / "unit")
        self.assertEqual(installed.returncode, 0, installed.stdout + installed.stderr)

    def job_hooks(self, settings: Path, event: str, tool: str = "") -> list[str]:
        config = cast(dict[str, dict[str, list[dict[str, object]]]], json.loads(settings.read_text(encoding="utf-8")))
        return [handler["command"] for group in config["hooks"][event]
                if not tool or group.get("matcher") in (tool, "*")
                for handler in cast(list[dict[str, str]], group["hooks"])]

    def run_job_hook(self, command: str, payload: dict[str, object], launch: herdr.ForegroundLaunch, *,
                     stop: bool = False) -> subprocess.CompletedProcess[str]:
        environment = {**os.environ, **launch.process.environment}
        words = [word.replace("$HOME", environment["HOME"]) for word in shlex.split(command)]
        hook = turn_end if stop else codex_hooks
        if stop or "job-tool" in words:
            # A new process for each of these hooks can be slow on a busy host. Check the command, then run its entry point here.
            self.assertEqual([Path(word).resolve() for word in words[:2]],
                             [SCRIPTS / "lib/py", Path(hook.__file__).resolve()])
            # The Stop handler's synchronous entry point needs an option that the installed command does not have.
            self.assertEqual(words[2:], [] if stop else ["job-tool", "claude"])
            with patch.object(sys, "stdin", io.StringIO(json.dumps(payload))):
                result = invoke_cli(hook, hook.main, ["--handle-hook"] if stop else words[2:], environment, Path(launch.cwd))
        else:
            result = subprocess.run(["sh", "-c", command], cwd=launch.cwd, env=environment, input=json.dumps(payload),
                capture_output=True, text=True, timeout=TEST_HANG_GUARD_SECS, check=False)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        return result

    def assert_document_job(self, checkout: Path, role: staff.DocumentJobRole, profile: str, family: staff.NativeFamily,
                            previous: list[str], sessions: set[str]) -> None:
        request = uuid4().hex
        job_id = astra_work.document_job_id(self.unit.id, request)
        folder = astra_work.job_folder(job_id)
        account: accounts.AccountSelection = (accounts.NamedAccount("claude1", self.root / ".claude1") if family == "claude"
                                             else accounts.CodexWorkersAccount("codex2", self.root / ".codex2"))
        home = account.dir if isinstance(account, accounts.NamedAccount) else account.home
        brief = checkout / f"{request}-brief.md"
        document = checkout / f"{request}-input.md"
        plan = checkout / f"{request}-plan.md"
        paths = checkout / f"{request}-paths"
        brief_text = f"Private brief for {request}."
        long_brief = role == "reviewer"
        brief_body = brief_text + ("\nRead this private fixture.\n" * 1300 if long_brief else "")
        full_brief = folder / "full-brief.md"
        document_text = f"Private document for {request}."
        _ = brief.write_text(brief_body, encoding="utf-8")
        _ = document.write_text(document_text, encoding="utf-8")
        _ = paths.write_text(plan.name + "\n", encoding="utf-8")
        expected_input = astra_work.job_revision(checkout, document.name)
        reply_text = f"The private job {request} finished."
        reply = f"{reply_text}\nDONE {job_id}"
        foreground: list[herdr.ForegroundLaunch] = []
        prompts: list[str] = []
        pane: pane_reader.PaneIdentity = {"pane_id": "w1:p1", "workspace_id": "w1", "terminal_id": "fixture-terminal",
                                    "session_id": None}
        closed = self.root / "document-pane-closed"
        closed.unlink(missing_ok=True)
        pending = astra_work.document_jobs_root() / "pending" / job_id

        def account_for_job(settings: models_registry.LaunchSettings) -> member_launch.ConfiguredLaunch:
            self.assertEqual(settings.kind, family)
            label = note_file.parse_account_label(account.label)
            assert isinstance(label, note_file.NumberedAccountLabel)
            return member_launch.ConfiguredLaunch(label, member_launch.ModelId(settings.model), member_launch.Effort(settings.effort))

        shell: dict[str, str] = {}

        def pane_result(reader: pane_reader.HerdrReader, *options: str, **_limits: float) -> dict[str, object]:
            if options == ("pane", "list"):
                self.assertEqual(reader.session, "pilot")
                return {"panes": [] if closed.exists() else [pane]}
            if options[:2] == ("pane", "split"):
                self.assertEqual(options[options.index("--cwd") + 1], str(checkout))
                for flag, value in zip(options, options[1:]):
                    if flag == "--env":
                        key, _, setting = value.partition("=")
                        shell[key] = setting
                return {"pane": pane}
            self.assertEqual(options[:2], ("agent", "get"))
            if not foreground:
                raise HerdrFailure("no agent", "agent_not_found")
            return {"agent": {"agent": family, "terminal_id": pane["terminal_id"], "agent_status": "idle"}}

        def pane_run(reader: pane_reader.HerdrReader, *options: str, **_limits: float) -> str:
            name = astra_work.read_document_job(folder).name
            # The launcher names the pane and the client, and reads the screen for the exit marker. An empty screen has no marker.
            self.assertEqual(reader.session, "pilot")
            self.assertIn(options, (("pane", "rename", pane["pane_id"], name), ("agent", "rename", pane["pane_id"], name),
                                    ("pane", "read", pane["pane_id"], "--source", "recent", "--lines", "100"),
                                    ("pane", "close", pane["pane_id"])))
            if options[1] == "close":
                closed.touch()
            return ""

        def configured_servers(_checkout: Path, arguments: list[str], _environment: dict[str, str]) -> list[str]:
            settings = [value for flag, value in zip(arguments, arguments[1:]) if flag == "-c"]
            return [value.split(".")[1].split("=")[0] for value in settings
                    if value.startswith("mcp_servers.") and "={" in value]

        def transcript(native: str) -> Path:
            return (home / "sessions" / f"rollout-{native}.jsonl" if family == "codex"
                    else home / "projects" / "documents" / f"{native}.jsonl")

        def run_native(command: list[str]) -> subprocess.CompletedProcess[str]:
            started = subprocess.run(command, cwd=checkout, env=shell, capture_output=True, text=True,
                                     timeout=TEST_HANG_GUARD_SECS, check=False)
            self.assertEqual(started.returncode, 0, started.stderr)
            identity, options, environment, cwd = cast(tuple[str, list[str], dict[str, str], str], json.loads(started.stdout))
            native = staff.native_id(identity)
            self.assert_fresh_launch(family, options)
            self.assertNotEqual(native, self.unit.current_session)
            self.assertNotIn(native, sessions)
            self.assertFalse(transcript(native).exists())
            self.assertEqual(cwd, str(checkout))
            self.assertEqual(environment["CLAUDE_CONFIG_DIR" if family == "claude" else "CODEX_HOME"], str(home))
            self.assertEqual(environment[member_launch.DOCUMENT_JOB_ENV], str(folder))
            self.assertEqual(options[options.index("--model") + 1], "opus" if family == "claude" else "gpt-6.2-astra")
            if family == "claude":
                self.assertEqual(options[options.index("--session-id") + 1], native)
                self.assertEqual(options[options.index("--effort") + 1], "high")
                self.assertEqual(options[options.index("--settings") + 1], str(folder / "job-settings.json"))
            else:
                self.assertIn('model_reasoning_effort="xhigh"', options)
            pane["session_id"] = native
            process = pane_reader.NativeAgentProcess(pane_reader.PaneSessionReport(native), "fixture-start", environment)
            foreground.append(herdr.ForegroundLaunch(process, 123, cwd, options))
            return started

        def run_in_pane(selected: str, command: list[str], *, terminal: str = "", exit_marker: str = "") -> None:
            self.assertEqual(selected, pane["pane_id"])
            if command[0] == ".":
                shell.update(source_launch_script(command[1], checkout, shell))
            else:
                self.assertEqual((family, terminal), ("claude", pane["terminal_id"]))
                self.assertTrue(exit_marker)
                self.assertEqual(command[:3], [str(SCRIPTS / "lib/nix_env.py"), "exec-claude", "--prepared"])
                self.assertIn(command[command.index("--") + 1], ("claude", str(self.root / "bin/claude")))
                _ = run_native(command)

        def start_command(argv: list[str], kind: str, selected: str, _timeout: float) -> subprocess.CompletedProcess[str]:
            self.assertEqual((kind, family, selected), ("codex", "codex", pane["pane_id"]))
            return run_native([str(self.root / "bin/codex"), *argv[argv.index("--") + 1:]])

        def submit(_pane: str, text: str, *, target: str, on_submission: herdr.TrackedPromptSubmission) -> None:
            launch = foreground[-1]
            native = launch.process.current_identity
            self.assertEqual(target, native)
            on_submission()
            inputs = [text, document.read_text(encoding="utf-8")]
            self.assertEqual(full_brief.is_file(), long_brief)
            if long_brief:
                inputs.append(full_brief.read_text(encoding="utf-8"))
                self.assertIn(brief_body, inputs[-1])
                if family == "claude":
                    self.assertIn(f"Read the full job brief in {full_brief}.", text)
            else:
                self.assertIn(brief_body, text)
            if family == "codex":
                prefix = "model_instructions_file="
                (value,) = (value.removeprefix(prefix) for flag, value in zip(launch.arguments, launch.arguments[1:])
                            if flag == "-c" and value.startswith(prefix))
                context = Path(cast(str, json.loads(value)))
                self.assertEqual(context, folder / "context.md")
                inputs.append(context.read_text(encoding="utf-8"))
                self.assertIn(document_text, inputs[-1])
                if long_brief:
                    self.assertIn(brief_body, inputs[-1])
            for other in previous:
                for content in inputs:
                    self.assertNotIn(other, content)
            prompts.append(text)
            job = astra_work.read_document_job(folder)
            self.assertIn(expected_input, job.brief.documents)
            self.assertEqual(job.brief.plan_paths, (str(plan),) if role == "designer" else ())
            settings = hook_settings(launch)
            if family == "claude":
                (read_hook,) = self.job_hooks(settings, "PreToolUse", "Read")
                read_result = self.run_job_hook(read_hook, {"cwd": str(checkout), "hook_event_name": "PreToolUse",
                    "session_id": native, "tool_name": "Read", "tool_input": {"file_path": str(document)}}, launch)
                self.assertEqual(read_result.stdout, "")
            for edit in (plan, document):
                fields: dict[str, object] = {"cwd": str(checkout), "hook_event_name": "PreToolUse", "session_id": native}
                if family == "claude":
                    tool = "Write"
                    fields["tool_input"] = {"file_path": str(edit)}
                else:
                    tool = "apply_patch"
                    fields["tool_input"] = {"command": f"*** Begin Patch\n*** Add File: {edit}\n+Private output\n*** End Patch"}
                fields["tool_name"] = tool
                commands = self.job_hooks(settings, "PreToolUse", tool)
                self.assertTrue(commands)
                denials: list[str] = []
                for command in commands:
                    checked = self.run_job_hook(command, fields, launch)
                    if checked.stdout:
                        decision = cast(dict[str, dict[str, str]], json.loads(checked.stdout))["hookSpecificOutput"]
                        self.assertEqual(decision["permissionDecision"], "deny")
                        denials.append(decision["permissionDecisionReason"])
                if role == "designer" and edit == plan:
                    self.assertEqual(denials, [])
                    _ = edit.write_text("Private output\n", encoding="utf-8")
                else:
                    reason = ("The edit is outside the named plan paths." if role == "designer"
                              else "This reviewer has read-only access.")
                    self.assertTrue(any(reason in denial for denial in denials), denials)
            events = ([
                {"type": "event_msg", "payload": {"type": "task_started"}},
                {"type": "event_msg", "payload": {"type": "user_message", "message": text}},
                {"type": "event_msg", "payload": {"type": "agent_message", "message": reply}},
                {"type": "event_msg", "payload": {"type": "task_complete"}},
            ] if family == "codex" else [claude_record(0, "user", text), claude_record(1, "assistant", reply)])
            path = transcript(native)
            path.parent.mkdir(parents=True, exist_ok=True)
            _ = path.write_text("".join(json.dumps(row) + "\n" for row in events), encoding="utf-8")

        def hook_settings(launch: herdr.ForegroundLaunch) -> Path:
            if family == "codex":
                return Path(launch.process.environment["CODEX_HOME"]) / "hooks.json"
            (path,) = (value for flag, value in zip(launch.arguments, launch.arguments[1:]) if flag == "--settings")
            settings = Path(path)
            self.assertEqual(settings.parent, folder)
            return settings

        def prepare(cwd: str, env: dict[str, str]) -> herdr.PreparedAgentEnvironment:
            return herdr.PreparedAgentEnvironment(Path(cwd), {**os.environ, **env})

        def observe(_pane: str, _family: staff.NativeFamily) -> herdr.ForegroundLaunch:
            return foreground[-1]

        def pane_row(selected: str) -> pane_reader.PaneIdentity | pane_reader.NoPane:
            return pane_reader.NoPane(selected) if closed.exists() else pane

        args = ["--role", role, "--request-id", request, "--profile-name", profile,
                "--prompt", str(brief), "--cwd", str(checkout), "--document", document.name]
        if role == "designer":
            args += ["--paths", str(paths)]
        env = {**os.environ, "HERDR_PANE_ID": "w1:p0", "CODEX_THREAD_ID": self.unit.current_session}
        with (patch.object(assign, "require_live_director"),
              patch.object(quota_state, "no_worker_mode", return_value=False),
              patch.object(worker_panes, "start_hold", return_value=None),
              patch.object(member_launch, "document_job_account", side_effect=account_for_job),
              patch.object(accounts, "configured_launch_account", return_value=account),
              patch.object(herdr, "prepare_agent_environment", side_effect=prepare),
              patch.object(herdr, "shared_session", return_value="pilot"),
              patch.object(pane_reader, "herdr_binary", return_value="fixture-herdr"),
              patch.object(pane_reader.HerdrReader, "result", new=pane_result),
              patch.object(document_job, "_enabled_servers", side_effect=configured_servers),
              patch.object(pane_reader.HerdrReader, "run", new=pane_run),
              patch.object(herdr.Herdr, "run_in_pane", side_effect=run_in_pane),
              patch.object(herdr.Herdr, "command_terminal", return_value=pane["terminal_id"]),
              patch.object(herdr.Herdr, "composer", return_value=herdr.ComposerInput("")),
              patch.object(herdr.Herdr, "start_command", side_effect=start_command),
              patch.object(herdr.Herdr, "codex_launch", side_effect=pane_reader.CodexSessionPending),
              patch.object(pane_reader.HerdrReader, "pane_row", side_effect=pane_row),
              patch.object(herdr.Herdr, "foreground_launch", side_effect=observe),
              patch.object(herdr.Herdr, "prompt", side_effect=submit)):
            result = invoke_cli(assign, assign.main, args, env, checkout)
            self.assertEqual(result.returncode, 0, result.stderr)
            job = astra_work.read_document_job(folder)
            assert isinstance(job.launch, astra_work.JobLaunchProved), f"{type(job.launch).__name__}: {result.stderr}"
            native = staff.native_id(foreground[-1].process.current_identity)
            self.assertEqual((job.profile.family, job.profile.model, job.profile.effort, job.brief.profile_name),
                             (family, "opus" if family == "claude" else "gpt-6.2-astra",
                              "high" if family == "claude" else "xhigh", profile))
            self.assertEqual(job.launch.native_id, native)
            self.assertNotIn(native, sessions)
            sessions.add(native)
            self.assertIsInstance(job.outcome, astra_work.JobStillRunning)
            self.assertIsNotNone(staff.local_snapshot().by_id(native))
            self.assertTrue(pending.is_file())
            _ = staff.import_assignment_delivery(self.unit.id, f"document-job:{job_id}",
                                                staff.DeliveryReceiptEvidence(datetime.now(timezone.utc)))
            launch = foreground[-1]
            # The first Stop handler records the completion. A Codex home also has the role hook of a director.
            stop_command, *_ = self.job_hooks(hook_settings(launch), "Stop")
            self.assertFalse(closed.exists())
            _ = self.run_job_hook(stop_command, {
                "hook_event_name": "Stop", "session_id": native, "cwd": str(checkout),
                "transcript_path": str(transcript(native)),
            }, launch, stop=True)
            self.assertTrue(closed.is_file())
            outcome = astra_work.read_document_job(folder).outcome
            assert isinstance(outcome, astra_work.DocumentJobOutcome), outcome
            self.assertEqual((outcome.status, outcome.reply.strip()), ("completed", reply))
            final = invoke_cli(assign, assign.main, args, env, checkout)
            self.assertEqual((final.returncode, final.stdout.strip()), (0, reply), final.stderr)
            self.assertTrue(closed.is_file())
            self.assertIsNone(staff.local_snapshot().by_id(native))
            self.assertFalse(pending.exists())
        self.assertEqual(len(foreground), 1)
        self.assertEqual(len(prompts), 1)
        self.assertEqual(plan.is_file(), role == "designer")
        self.assertEqual(astra_work.job_revision(checkout, document.name), expected_input)
        previous.extend((brief_text, document_text, reply_text))

    def test_continuing_roles_switch_both_ways_with_one_receipt_per_request(self) -> None:
        claude_binary = self.root / "bin/claude"
        _ = claude_binary.write_text(f"#!{sys.executable}\n"
            + "import json, os, sys\nprint(json.dumps([sys.argv[1:], dict(os.environ)]))\n", encoding="utf-8")
        claude_binary.chmod(0o700)
        os.environ["CLAUDE_BIN"] = str(claude_binary)
        producer = replace(self.parent, id=staff.StaffId(str(uuid4())), kind="test_producer",
                           name="i1716-pilot-producer", current_session=staff.StaffId(str(uuid4())))
        showrunner = replace(self.parent, doc=staff.LiveDoc(remote.local_machine(), self.root / "production.md"))
        worker = self.document_worker("worker", "review", "claude", self.root / ".claude1")
        _ = write_registry(self.registry, {"roles": {"worker.review": "claude:opus:high, codex:sol:high"}}, update=True)
        entries = (("producers", producer), ("showrunners", showrunner), ("units", self.unit), ("workers", worker))
        rows = [replace(row, home=staff.SessionHome(self.root / ".claude1"),
                        run=self.unit.run, ownership=staff.RecordedOwnership(1, "claude", remote.local_machine()),
                        delivery_receipts={"accepted-work": datetime.now(timezone.utc)})
                for _, row in entries]
        _ = self.staff_file.write_text(staff.StaffSnapshot(tuple(rows)).encode(), encoding="utf-8")
        for (role, _row), member in zip(entries, rows, strict=True):
            with self.subTest(role=role):
                codex = self.switch_member(role, member, "codex")
                claude = self.switch_member(role, codex, "claude")
                self.assertNotEqual(member.current_session, claude.current_session)
        self.assertEqual(len(tuple(moves.profile_submissions())), 8)

    def switch_member(self, role: str, source: staff.StaffRow, family: staff.NativeFamily) -> staff.StaffRow:
        scope = moves.ProfileMoveScope(role, source.id)
        target = (moves.ProfileMoveTarget("astra", "xhigh") if family == "codex" else
                  moves.ProfileMoveTarget("opus", "high"))
        request = uuid4().hex
        destination = staff.native_id(fixture_runtime_id(request))
        source_family = "claude" if family == "codex" else "codex"
        account = (accounts.CodexWorkersAccount("codex2", self.root / ".codex2") if family == "codex" else
                   accounts.NamedAccount("claude1", self.root / ".claude1"))
        home = self.root / (".codex2" if family == "codex" else ".claude1")
        source_logs = self.root / (".claude1/projects/fixture" if source_family == "claude" else ".codex2/sessions")
        source_logs.mkdir(parents=True, exist_ok=True)
        transcript = source_logs / f"{source.current_session}.jsonl"
        turns = [f"Private source turn {number} for {source.current_session}." for number in range(4)]
        if source_family == "claude":
            summary = "Private summary of the Claude conversation."
            records = [claude_record(0, "user", summary, isCompactSummary=True),
                       *(claude_record(index, "assistant", [{"type": "text", "text": turn}])
                         for index, turn in enumerate(turns, 1))]
        else:
            summary = "The Codex summary is encrypted."
            records = [codex_item(0, {}, "compacted"),
                       *(codex_message(index, "assistant", turn) for index, turn in enumerate(turns, 1))]
        _ = transcript.write_text("".join(json.dumps(record) + "\n" for record in records), encoding="utf-8")
        prompts: list[str] = []
        foreground: list[herdr.ForegroundLaunch] = []
        shell_environment: dict[str, str] = {}
        _, directory = shutdown_record.launch_folder(source, staff.local_snapshot())
        if family == "codex":
            expected_permissions = ["--no-daemon", "-C", str(directory), "-c", 'projects={' + json.dumps(str(directory))
                                    + '={trust_level="trusted"}}']
            if role == "workers":
                expected_permissions = [*expected_permissions, "--sandbox", "read-only",
                                        "--ask-for-approval", "never", "-c", "notice.hide_rate_limit_model_nudge=true"]
        elif role == "workers":
            stop_command = shlex.join([str(SCRIPTS / "lib/py"), str(SCRIPTS / "herdr/turn_end.py")])
            hooks = {"hooks": {"Stop": [{"hooks": [{"type": "command", "command": stop_command, "async": True}]}]}}
            expected_permissions = ["--permission-mode", "plan", "--settings", json.dumps(hooks, separators=(",", ":"))]
        else:
            expected_permissions = ["--settings", '{"disableAgentView": true}']
        since = datetime.now(timezone.utc)

        def receive(text: str) -> None:
            if source.kind != "worker":
                self.assertIn(f"Use the saved run at {self.root / 'run'}.", text)
            command = re.search(r"Run `([^`]+)` and save its output to ([^\n]+)", text)
            assert command is not None
            args = shlex.split(command[1])
            prefix = "session" if source_family == "claude" else "codex"
            self.assertEqual(args[2:], [f"{prefix}:{source.current_session}", "--since-compaction"])
            output = Path(command[2].removesuffix("."))
            self.assertTrue(output.parent.is_dir(), output)
            folder = session_folder.folder_for(self.root / "sessions", destination)
            assert folder is not None
            self.assertEqual(folder.parent, self.root / "sessions")
            self.assertEqual(output.parent, session_folder.temp_folder(folder))
            record = session_folder.read_record(folder)
            assert record is not None
            self.assertEqual(record["session_id"], destination)
            with output.open("w", encoding="utf-8") as history:
                command_result = subprocess.run(args, cwd=directory, env=shell_environment,
                    stdout=history, stderr=subprocess.PIPE, text=True, timeout=TEST_HANG_GUARD_SECS, check=False)
            self.assertEqual(command_result.returncode, 0, command_result.stderr)
            received = output.read_text(encoding="utf-8")
            self.assertIn(summary, received)
            for turn in turns:
                self.assertIn(turn, received)
            prompts.append(text)

        def prompt(pane: str, text: str, *, target: str) -> None:
            self.assertEqual((pane, target), ("pilot-pane", destination))
            receive(text)
            logs = home / "sessions"
            logs.mkdir(exist_ok=True)
            _ = (logs / f"{destination}.jsonl").write_text(json.dumps(codex_message(0, "user", text)) + "\n",
                                                            encoding="utf-8")

        def submit_claude(pane: str, text: str) -> None:
            self.assertEqual(pane, "pilot-pane")
            receive(text)
            logs = home / "projects/fixture"
            logs.mkdir(parents=True, exist_ok=True)
            entry = claude_record(0, "user", text, timestamp=datetime.now(timezone.utc).isoformat())
            _ = (logs / f"{destination}.jsonl").write_text(json.dumps(entry) + "\n", encoding="utf-8")

        def observe_command(kind: staff.NativeFamily, options: list[str], environment: dict[str, str]) -> None:
            nonlocal destination
            self.assertEqual(kind, family)
            self.assert_fresh_launch(kind, options)
            if kind == "claude":
                destination = staff.native_id(options[options.index("--session-id") + 1])
                folder = session_folder.folder_for(self.root / "sessions", destination)
                assert folder is not None
                self.assertEqual(Path(environment["TMPDIR"]), session_folder.temp_folder(folder))
            self.assertEqual(permission_arguments(options), expected_permissions)
            native = pane_reader.NativeAgentProcess(pane_reader.PaneSessionReport(destination), "fixture-start", environment.copy())
            foreground.append(herdr.ForegroundLaunch(native, 123, str(directory), [kind, *options]))

        def run_in_pane(pane: str, command: list[str], *, terminal: str = "", exit_marker: str = "") -> None:
            self.assertEqual((pane, terminal), ("pilot-pane", "pilot-terminal"))
            if command[0] == ".":
                shell_environment.update(source_launch_script(command[1], directory, dict(os.environ)))
            else:
                self.assertTrue(exit_marker)
                self.assertEqual(command[:3], [str(SCRIPTS / "lib/nix_env.py"), "exec-claude", "--prepared"])
                self.assertIn(command[command.index("--") + 1], ("claude", str(self.root / "bin/claude")))
                result = subprocess.run(command, cwd=directory, env=shell_environment,
                    capture_output=True, text=True, timeout=TEST_HANG_GUARD_SECS, check=False)
                self.assertEqual(result.returncode, 0, result.stderr)
                options, environment = cast(tuple[list[str], dict[str, str]], json.loads(result.stdout))
                observe_command("claude", options, environment)

        def start_command(argv: list[str], _kind: str, pane: str, _timeout: float) -> subprocess.CompletedProcess[str]:
            self.assertEqual(pane, "pilot-pane")
            self.assertEqual(argv[argv.index("--kind") + 1], "codex")
            observe_command("codex", argv[argv.index("--") + 1:], shell_environment)
            return subprocess.CompletedProcess(argv, 0, "", "")

        def result_reply(*arguments: str) -> dict[str, object]:
            if arguments[:2] == ("agent", "get") and not foreground:
                raise HerdrFailure("no agent", "agent_not_found")
            return {"agent": {"agent": "claude", "agent_status": "idle", "terminal_id": "pilot-terminal"}}

        def prepare(_name: str, directory: str, env: dict[str, str], _removed: frozenset[str]
                    ) -> herdr.PreparedAgentEnvironment:
            return herdr.PreparedAgentEnvironment(Path(directory), env)

        def observe(_pane: str, _family: staff.NativeFamily) -> herdr.ForegroundLaunch:
            return foreground[-1]

        with patch.object(pane_reader, "herdr_binary", return_value="fixture-herdr"):
            client = herdr.Herdr("pilot")
        pane_row: pane_reader.PaneIdentity = {"pane_id": "pilot-pane", "terminal_id": "pilot-terminal", "workspace_id": "w1",
                                       "session_id": None}
        with ExitStack() as patches:
            _ = patches.enter_context(patch.object(accounts, "check_profile_switch_account", return_value=account))
            _ = patches.enter_context(patch.object(stop_resume, "preflight_profile_switch"))
            _ = patches.enter_context(patch.object(stop_resume, "export_profile_switch"))
            _ = patches.enter_context(patch("scripts.backup.state_backup_peer.restore_for_switch"))
            stop = patches.enter_context(patch.object(stop_resume, "stop", return_value=stop_resume.Stopped(source.current_session, 1)))
            _ = patches.enter_context(patch.object(herdr, "read_conversation", return_value=herdr.StoppedConversation()))
            _ = patches.enter_context(patch.object(herdr, "shared_session", return_value="pilot"))
            _ = patches.enter_context(patch.object(herdr, "Herdr", return_value=client))
            _ = patches.enter_context(patch.object(client, "command_terminal", return_value="pilot-terminal"))
            _ = patches.enter_context(patch.object(client, "pane_activity", return_value=herdr.PaneAtShell()))
            _ = patches.enter_context(patch.object(client, "pane_row", return_value=pane_row))
            _ = patches.enter_context(patch.object(client, "run", return_value=""))
            _ = patches.enter_context(patch.object(client, "result", side_effect=result_reply))
            _ = patches.enter_context(patch.object(client, "composer", return_value=herdr.ComposerInput("")))
            _ = patches.enter_context(patch.object(client, "start_command", side_effect=start_command))
            _ = patches.enter_context(patch.object(client, "run_in_pane", side_effect=run_in_pane))
            _ = patches.enter_context(patch.object(client, "codex_launch", side_effect=pane_reader.CodexSessionPending))
            _ = patches.enter_context(patch.object(client, "foreground_launch", side_effect=observe))
            _ = patches.enter_context(patch.object(client, "prompt", side_effect=prompt))
            _ = patches.enter_context(patch.object(client, "wait_for_prompt_input", return_value=herdr.PromptInputReady(idle=True)))
            _ = patches.enter_context(patch.object(herdr, "prompt_recipient_process",
                return_value=herdr.PromptRecipientUnavailable("fixture process")))
            _ = patches.enter_context(patch.object(herdr, "check_target", return_value=True))
            _ = patches.enter_context(patch.object(client, "_prompt", side_effect=submit_claude))
            _ = patches.enter_context(patch.object(pane_launch, "staff_admitted"))
            _ = patches.enter_context(patch.object(restart, "profile_switch_pane", return_value="pilot-pane"))
            verify_screen = patches.enter_context(patch.object(restart, "verify_live_pane_profile"))
            _ = patches.enter_context(patch.object(herdr, "prepare_session_environment", side_effect=prepare))
            _ = patches.enter_context(patch.object(worker_panes, "codex_start_session"))
            _ = patches.enter_context(patch.object(worker_panes, "worker_run", return_value=self.root / "run"))
            preview = accounts.preview_move(scope, target, request)
            self.assertEqual((preview["eligible"], preview["account"]), (True, account.label), preview)
            result = accounts.apply_move(preview["preview_id"], request, scope=scope, target=target)
            self.assertEqual(result.exit_code, 0, result.report)
            self.assertEqual(accounts.apply_move(preview["preview_id"], request, scope=scope, target=target), result)
        stop.assert_called_once_with(source.current_session, source_family)
        verify_screen.assert_called_once()
        self.assertEqual(len(prompts), 1)
        if family == "claude":
            self.assertIsInstance(herdr.submitted_prompt(herdr.SessionTranscript(home, destination), prompts[0], since),
                                  herdr.PromptSubmitted)
        self.assertEqual(len(foreground), 1)
        owner = staff.resolve_owner(staff.local_snapshot(), source.id)
        assert isinstance(owner, staff.StaffOwner), owner
        assert isinstance(source.ownership, staff.RecordedOwnership)
        self.assertEqual((owner.row.id, owner.native_session, owner.family, owner.generation),
                         (source.id, destination, family, source.ownership.generation + 1))
        self.assertEqual((owner.row.home, owner.row.parent, owner.row.run, owner.row.delivery_receipts),
                         (staff.SessionHome(home), source.parent, source.run, source.delivery_receipts))
        self.assertIs(moves.read_member_move_claims(source.id).admitted, moves.NoAdmittedMemberMove.NONE)
        saved = moves.profile_submission_for_request(request)
        assert saved is not None
        self.assertTrue(saved.result)
        return owner.row

    def assert_fresh_launch(self, family: staff.NativeFamily, options: list[str]) -> None:
        for index, option in enumerate(options):
            flag = option.partition("=")[0]
            self.assertNotIn(flag, {"resume", "--resume", "-r", "--continue", "--fork-session", "fork"})
            if flag == "-c":
                self.assertEqual(family, "codex", options)
                value = option[3:] if option.startswith("-c=") else options[index + 1]
                self.assertRegex(value, r"^[\w.]+(?:\.\"[^\"]+\")?[^=]*=")


def source_launch_script(path: str, directory: Path, environment: dict[str, str]) -> dict[str, str]:
    result = subprocess.run(["bash", "--noprofile", "--norc", "-c", '. "$1"; env -0', "pilot", path],
        cwd=directory, env=environment, capture_output=True, text=True, timeout=TEST_HANG_GUARD_SECS, check=True)
    fields = (item.partition("=") for item in result.stdout.split("\0"))
    return {key: value for key, separator, value in fields if separator}


def permission_arguments(options: list[str]) -> list[str]:
    """Keep every option except the model, conversation ID and display name."""
    comparable: list[str] = []
    remaining = iter(options)
    presentation = {"--model", "-m", "--effort", "--autocompact", "--session-id", "--remote-control", "--name", "-n"}
    for argument in remaining:
        flag, equals, value = argument.partition("=")
        if flag in presentation:
            if not equals:
                _ = next(remaining)
        elif flag in ("-c", "--config"):
            value = value if equals else next(remaining)
            key = value.partition("=")[0].strip()
            if key not in {"model_reasoning_effort", "service_tier"} and not re.fullmatch(
                    r"profiles\.profile_switch_[\da-f-]+\.model", key):
                comparable.extend((flag, value))
        else:
            comparable.append(argument)
    return comparable


def accounts_row(label: str, folder: Path) -> accounts.StatusRow:
    now = datetime.now(timezone.utc)
    return accounts.StatusRow(label, "claude" if label.startswith("claude") else "codex", str(folder),
                              "pilot@example.invalid", (), 60, accounts.StatusUnavailable(), 0, "no", False,
                              now, agent_accounts.UsageReadOutcome.OK, now)


if __name__ == "__main__":
    _ = unittest.main()
