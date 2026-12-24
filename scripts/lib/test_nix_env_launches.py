"""Launch regressions: real entry functions, isolated commands and refusals."""
from __future__ import annotations

from collections.abc import Callable, Mapping
from contextlib import chdir, redirect_stderr, redirect_stdout
from dataclasses import replace
import io
import json
import os
from pathlib import Path
import subprocess
import sys
from typing import cast, override
from unittest.mock import patch
from zoneinfo import ZoneInfo

ROOT = Path(__file__).resolve().parents[2]
from scripts.lib.helper_tree_test_support import VERIFY_HELPERS, copy_helpers

from scripts.herdr import herdr, herdr_sessions
from scripts.herdr import herdr_types
from scripts.production import add_unit, add_showrunner
from scripts.notify import review
from scripts.notify.user_action import NoActionRequired
from scripts.direct.assign_launcher_test_support import backend_fixture_command
from scripts.direct import test_claude_worker
from scripts.accounts import accounts
from scripts.lib import nix_env, session_folder
from scripts.lib.test_models_registry import write_registry
from scripts.production import staff
from scripts.production.production_doc import Production
from scripts.production.staff_test_support import (
    create_staff_launch_claude_account, isolated_staff_file, unit_membership, write_staff_launch_accounts,
)
from scripts.agents.remote import local_machine
from scripts.lib.nix_env_test_support import NixFixture
from scripts.whoami import account
from scripts.lib.test_hang_guard import TEST_HANG_GUARD_SECS


class AgentExecEnvironmentTests(NixFixture):
    def test_exec_removes_operation_configuration_after_the_worktree_environment_load(self) -> None:
        _ = self.envrc(self.work)
        restored = {"KEEP": "loaded", "IN_NIX_SHELL": "impure",
                    "MODELS_LAUNCH_CONFIGURATION": "stale launch", "MODELS_REGISTRY_EDIT_BASE": "stale editor"}
        with (chdir(self.work), patch.dict(os.environ, {"DIRENV_DIFF": json.dumps(restored)}),
              patch.object(os, "execvpe", side_effect=SystemExit(0)) as execute):
            with self.assertRaises(SystemExit):
                _ = nix_env.main(["exec", sys.executable, "--version"])
        execute.assert_called_once()
        self.assertEqual(execute.call_args.args[:2], (sys.executable, [sys.executable, "--version"]))
        environment = cast(dict[str, str], execute.call_args.args[2])
        self.assertEqual(environment["KEEP"], "loaded")
        self.assertEqual(environment["NIX_ENV_ENVRC"], str(self.work / ".envrc"))
        self.assertNotIn("MODELS_LAUNCH_CONFIGURATION", environment)
        self.assertNotIn("MODELS_REGISTRY_EDIT_BASE", environment)


class HerdrLaunchTests(NixFixture):
    @override
    def setUp(self) -> None:
        super().setUp()
        write_staff_launch_accounts(self.home, claude="claude3")
        create_staff_launch_claude_account("claude3", "nix-launch-fixture@example.invalid")
        _ = self.enterContext(patch.object(herdr, "shared_session", return_value="fixture-server"))
        _ = self.enterContext(patch.object(herdr, "start_server"))
        _ = self.enterContext(patch.object(herdr.Herdr, "run_in_pane"))
        _ = self.enterContext(patch.object(os, "execvp", side_effect=AssertionError("unexpected fixture attach")))
        _ = self.enterContext(patch.object(account, "named_account_environment", return_value={"CLAUDE_CONFIG_DIR": str(self.home / ".claude3")}))

    def continued(self, launch: Callable[[], object]) -> object:
        reason = "nix_env: fixture: .envrc loaded but no nix shell (IN_NIX_SHELL unset)"
        events: list[str] = []

        def unavailable(*_args: object, **_kwargs: object) -> nix_env.Refused:
            events.append("environment")
            return nix_env.Refused(reason)

        def open_pane(*_args: object, **_kwargs: object) -> str:
            events.append("pane")
            return "new-pane"

        def start(*_args: object, **_kwargs: object) -> herdr.PromptNotSubmitted:
            events.append("agent")
            return herdr.PromptNotSubmitted("fixture publication is unavailable")

        with (patch.object(nix_env, "ensure", side_effect=unavailable) as ensure,
              patch.object(herdr, "open_tab", side_effect=open_pane),
              patch.object(herdr, "start_agent", side_effect=start)):
            try:
                return launch()
            finally:
                self.assertEqual(Path(cast(str | Path, ensure.call_args.args[0])), self.work)
                self.assertEqual(events, ["environment", "pane", "agent"])

    def test_choke_point_proves_environment_before_opening_and_passes_loaded_env(self) -> None:
        with (patch.object(nix_env, "ensure", return_value=nix_env.Loaded({"IN_NIX_SHELL": "pure", "NIX_LDFLAGS": "-Lfixture"}, self.work / ".envrc")),
              patch.object(herdr, "open_tab", return_value="pane") as opened,
              patch.object(herdr, "start_agent", return_value=herdr.PromptSubmissionNotRequired()) as started):
            result = herdr.launch_agent("host", "space", "title", str(self.work), {}, "claude", [], herdr.NoOpeningPrompt(), 100, agent="fixture")
        self.assertIsInstance(result, herdr.AgentLaunched)
        self.assertEqual(opened.call_args.args[3], str(self.work))
        self.assertEqual(opened.call_args.args[4], {
            "IN_NIX_SHELL": "pure", "NIX_LDFLAGS": "-Lfixture",
            "PYTHONPATH": str(ROOT / "scripts/lib/session_python_startup"),
        })
        started.assert_called_once()
        _ = self.continued(lambda: herdr.launch_agent("host", "space", "title", str(self.work), {}, "claude", [], herdr.NoOpeningPrompt(), 100, agent="fixture"))

    def test_bare_start_in_a_herdr_pane_checks_the_shell_again(self) -> None:
        envrc = self.envrc(self.work)
        self.script(self.bin / "codex", 'import os\nprint(os.environ["PROJECT_SETTING"])\n')
        program = [sys.executable, str(ROOT / "scripts/accounts/accounts.py"), "exec", "--bare", "codex"]

        def start(*_args: object, **_kwargs: object) -> herdr.PromptSubmissionNotRequired:
            environment = cast(dict[str, str], opened.call_args.args[4])
            pane = {**environment, "DIRENV_DIFF": json.dumps({"PROJECT_SETTING": "updated"})}
            launched = subprocess.run(program, cwd=self.work, env=pane, capture_output=True, text=True,
                                      timeout=TEST_HANG_GUARD_SECS, check=True)
            self.assertEqual(launched.stdout.strip(), "updated")
            exports = [entry for entry in self.direnv_calls() if entry["args"] == ["export", "json"]]
            self.assertEqual(exports, [{"args": ["export", "json"], "cwd": str(self.work)}])
            return herdr.PromptSubmissionNotRequired()

        shell = {**self.env, "IN_NIX_SHELL": "impure", "PROJECT_SETTING": "prepared"}
        with (patch.object(nix_env, "ensure", return_value=nix_env.Loaded(shell, envrc)),
              patch.object(herdr, "open_tab", return_value="pane") as opened,
              patch.object(herdr, "start_agent", side_effect=start) as started):
            result = herdr.launch_agent("host", "space", "title", str(self.work), {}, "codex", [],
                                        herdr.NoOpeningPrompt(), 100, agent="fixture")
        started.assert_called_once()
        self.assertIsInstance(result, herdr.AgentLaunched)
        assert isinstance(result, herdr.AgentLaunched)
        self.assertIsInstance(result.outcome, herdr.PromptSubmissionNotRequired)

    def production(self) -> Production:
        return Production(self.root / "child-production.md", "child", "merge", self.root / "checkout", self.root / "log", ZoneInfo("UTC"),
                          staff.StaffRow(staff.StaffId(""), "showrunner", "child", staff.StaffRoot(),
                                         current_session=staff.StaffId("")))

    def test_choke_point_keeps_the_new_tab_when_agent_start_fails(self) -> None:
        with (patch.object(nix_env, "ensure", return_value=nix_env.NoEnvrc(self.env)),
              patch.object(herdr, "open_tab", return_value="new-pane"),
              patch.object(herdr, "start_agent", side_effect=herdr_types.HerdrFailure("start refused")),
              patch.object(herdr, "close_agent") as close):
            result = herdr.launch_agent("host", "space", "title", str(self.work), {}, "codex", [],
                                        herdr.NoOpeningPrompt(), 100, agent="fixture")
        self.assertIsInstance(result, herdr.AgentLaunched)
        assert isinstance(result, herdr.AgentLaunched)
        self.assertIsInstance(result.outcome, herdr.PromptNotSubmitted)
        close.assert_not_called()

    def test_inherited_claude_identity_is_removed_but_target_choices_and_nix_env_survive(self) -> None:
        target = {"CLAUDE_CONFIG_DIR": str(self.home / ".claude3"), "CLAUDE_PROBE_SESSION": "target"}

        def unchanged(directory: Path, environment: Mapping[str, str]) -> nix_env.NoEnvrc:
            _ = directory
            return nix_env.NoEnvrc(dict(environment))

        with (patch.dict("os.environ", {"CLAUDE_TEST_SECRET": "secret", "CLAUDE_PROBE_SESSION": "caller",
                                      "CLAUDE_CODE_OAUTH_TOKEN": "caller-token", "NIX_LDFLAGS": "-Lloaded"}),
              patch.object(nix_env, "ensure", side_effect=unchanged),
              patch.object(herdr, "open_tab", return_value="pane") as opened,
              patch.object(herdr, "start_agent", return_value=herdr.PromptSubmissionNotRequired())):
            _ = herdr.launch_agent("host", "space", "title", str(self.work), target, "claude", [],
                                   herdr.NoOpeningPrompt(), 100, agent="fixture")
        environment = cast(dict[str, str], opened.call_args.args[4])
        self.assertNotIn("CLAUDE_TEST_SECRET", environment)
        self.assertNotIn("CLAUDE_CODE_OAUTH_TOKEN", environment)
        self.assertEqual(environment["CLAUDE_PROBE_SESSION"], "target")
        self.assertEqual(environment["CLAUDE_CONFIG_DIR"], target["CLAUDE_CONFIG_DIR"])
        self.assertEqual(environment["NIX_LDFLAGS"], "-Lloaded")

    def test_launcher_unit_aliases_are_removed_before_target_values_apply(self) -> None:
        aliases = {"PLAN_DELEGATE_" + name: "launcher-" + name for name in (
            "BOARD_DIR", "TEAM_ROLE", "SESSION_DIR", "ACTIVE_DIR", "HISTORY_DIR",
            "CONFIG", "PASS_OWNER", "SYNC_WRITES", "NOW_EPOCH", "FUTURE_SETTING",
        )}

        def unchanged(directory: Path, environment: Mapping[str, str]) -> nix_env.NoEnvrc:
            _ = directory
            return nix_env.NoEnvrc(dict(environment))

        for target in ({}, {"PLAN_DELEGATE_BOARD_DIR": "target-board", "PLAN_DELEGATE_TEAM_ROLE": "target-slot"}):
            with (self.subTest(target=target), patch.dict("os.environ", aliases),
                  patch.object(nix_env, "ensure", side_effect=unchanged) as ensure,
                  patch.object(herdr, "open_tab", return_value="pane") as opened,
                  patch.object(herdr, "start_agent", return_value=herdr.PromptSubmissionNotRequired())):
                _ = herdr.launch_agent("host", "space", "title", str(self.work), target, "claude", [],
                                       herdr.NoOpeningPrompt(), 100, agent="fixture")
                for environment in (cast(Mapping[str, str], ensure.call_args.args[1]),
                                    cast(Mapping[str, str], opened.call_args.args[4])):
                    self.assertEqual({key: value for key, value in environment.items()
                                      if key.startswith("PLAN_DELEGATE_")}, target)

    def test_account_removals_win_over_inherited_and_direnv_variables(self) -> None:
        with (patch.dict("os.environ", {"REMOVE_ME": "inherited"}),
              patch.object(nix_env, "ensure", return_value=nix_env.Loaded(
                  {"IN_NIX_SHELL": "pure", "REMOVE_ME": "direnv"}, self.work / ".envrc")) as ensure,
              patch.object(herdr, "open_tab", return_value="pane") as opened,
              patch.object(herdr, "start_agent", return_value=herdr.PromptSubmissionNotRequired())):
            _ = herdr.launch_agent("host", "space", "title", str(self.work), {}, "claude", [],
                                   herdr.NoOpeningPrompt(), 100, agent="fixture", unset_environment=frozenset({"REMOVE_ME"}))
        self.assertNotIn("REMOVE_ME", cast(dict[str, str], ensure.call_args.args[1]))
        self.assertEqual(opened.call_args.args[4], {
            "IN_NIX_SHELL": "pure",
            "PYTHONPATH": str(ROOT / "scripts/lib/session_python_startup"),
        })

    def test_add_unit_uses_session_cwd_before_opening(self) -> None:
        request = add_unit.UnitLaunch(production=self.production(), identity=add_unit.UnitIdentity("unit", "worker"),
            branch="fixture", worktree=self.root / "unused-checkout", plan=add_unit.Standby(),
            port=add_unit.OmittedCell(), session=add_unit.ResumedSession("sid", self.work), timeout=1)
        errors = io.StringIO()
        with isolated_staff_file(self.root / "staff.json", self.env), redirect_stderr(errors):
            member = unit_membership("child", "unit")
            parent = staff.initial_snapshot().parent_of(member)
            assert parent is not None
            request = replace(request, production=replace(request.production, owner=parent))
            member = staff.set_worktree(member.id, staff.PresentWorktree(local_machine(), request.worktree), expected=member.worktree)
            _ = self.continued(lambda: add_unit.launch_session(request, add_unit.DirectorAgent("opus", add_unit.DefaultEffort()),
                "resume", accounts.NamedAccount("claude3", self.home / ".claude3")))
        self.assertIn("launch names: sid (worker): no staff row; saved name retained", errors.getvalue())

    def test_add_showrunner_uses_requested_cwd_before_opening(self) -> None:
        _ = self.continued(lambda: add_showrunner.launch(self.production(), "opus", "high", None, self.work,
            accounts.NamedAccount("claude3", self.home / ".claude3")))


    def test_failed_shell_check_keeps_the_inherited_shell_and_starts_the_agent(self) -> None:
        with (patch.dict("os.environ", {"IN_NIX_SHELL": "impure"}),
              patch.object(nix_env, "ensure", return_value=nix_env.Refused("blocked")) as ensure,
              patch.object(herdr, "open_tab", return_value="pane") as opened,
              patch.object(herdr, "start_agent", return_value=herdr.PromptSubmissionNotRequired()) as started,
              redirect_stderr(io.StringIO()) as errors):
            result = herdr.launch_agent("host", "space", "title", str(self.work), {}, "claude", ["--resume", "sid"],
                                        herdr.NoOpeningPrompt(), 100, agent="unit")
        self.assertIsInstance(result, herdr.AgentLaunched)
        ensure.assert_called_once()
        self.assertEqual(ensure.call_args.args[0], self.work)
        environment = cast(dict[str, str], opened.call_args.args[4])
        self.assertEqual(environment["IN_NIX_SHELL"], "impure")
        self.assertIn(f"herdr {self.work}: environment is unavailable:", errors.getvalue())
        started.assert_called_once()

    def test_missing_folder_refuses_the_launch_and_opens_nothing(self) -> None:
        missing = self.work / "removed"
        reason = f"nix_env: {missing.resolve()}: directory does not exist"
        with (patch.object(herdr, "open_tab") as opened,
              patch.object(herdr, "start_agent") as started,
              redirect_stderr(io.StringIO()) as errors):
            result = herdr.launch_agent("host", "space", "title", str(missing), {}, "claude", ["--resume", "sid"],
                                        herdr.NoOpeningPrompt(), 100, agent="unit")
        self.assertEqual(result, nix_env.Refused(reason))
        self.assertEqual(str(result), reason)
        opened.assert_not_called()
        started.assert_not_called()
        self.assertEqual(errors.getvalue(), "")

    def test_herdr_sessions_refusal_prints_one_line_and_opens_nothing(self) -> None:
        reason = "nix_env: fixture: missing shell"
        output = io.StringIO()
        with (patch.object(herdr, "security_session", return_value=herdr.NotMacSession()),
              patch.object(accounts, "account_for_unscoped_launch", return_value=accounts.NamedAccount("claude3", self.home / ".claude3")),
              patch.object(herdr, "claude_trust", return_value=herdr.Trusted(self.work, self.home / ".claude.json", self.work)),
              patch.object(herdr, "server_environment", return_value={}), patch.object(herdr, "Herdr") as client,
              patch.object(nix_env, "ensure", return_value=nix_env.Refused(reason)) as ensure,
              patch.object(herdr, "open_tab", return_value="new-pane") as opened,
              patch.object(herdr, "start_agent", return_value=herdr.PromptNotSubmitted("fixture")) as started,
              patch.object(os, "execvp", return_value=None) as attached,
              redirect_stdout(output), redirect_stderr(output)):
            client.configure_mock(**{"return_value.panes.return_value": []})
            result = herdr_sessions.main(["herdr_sessions.py", "start", "--name", "worker", "--cwd", str(self.work)])
        self.assertEqual(result, 0)
        self.assertEqual(Path(cast(str | Path, ensure.call_args.args[0])), self.work)
        self.assertEqual(len(output.getvalue().splitlines()), 1)
        self.assertIn(reason, output.getvalue())
        opened.assert_called_once()
        started.assert_called_once()
        attached.assert_called_once()


class ShellLaunchTests(NixFixture):
    scripts: Path = Path()
    started: Path = Path()

    @override
    def setUp(self) -> None:
        super().setUp()
        self.env[session_folder.ROOT_ENV] = str(self.root / "session")
        self.scripts = copy_helpers(self.home, *VERIFY_HELPERS, "scripts/accounts", "scripts/maintenance",
                                    "scripts/astra", "scripts/usage", "scripts/cli_agent", "scripts/make_a_worktree")
        _ = (self.scripts / "agents/claude_account.sh").write_text('claude_launch_environment() { return 0; }\n')
        _ = (self.scripts / "agents/models_config.sh").write_text(
            (ROOT / "scripts/agents/models_config.sh").read_text()
            + "\nagents_resolve() { AGENT_FAMILY=claude; AGENT_MODEL=fixture; AGENT_CLAUDE_ACCOUNT=workers; }\n"
            + '_agents_resolve_task_from_table() { worker_window=""; agents_resolve "$2"; }\n'
            + "agents_claude_args() { echo '--model fixture'; }\n")
        _ = write_registry(Path(self.env["CONF_DIR"]) / "models.conf")
        self.env.update(MODELS_CONFIG_PUBLISH="0", MODELS_CONFIG_TIER_ONLY="1")
        self.started = self.root / "started.jsonl"
        self.script(self.bin / "claude", '''import json, os, sys
from pathlib import Path
if sys.argv[1:2] == ["agents"]:
    print("[]")
    raise SystemExit(0)
with Path(os.environ["START_LOG"]).open("a") as stream:
    stream.write(json.dumps({"cwd": os.getcwd(), "args": sys.argv[1:],
        "shell": os.environ.get("IN_NIX_SHELL", ""), "codex_home": os.environ.get("CODEX_HOME", "")}) + "\\n")
print('{"type":"result","result":"fixture completed"}')
''')
        self.env["START_LOG"] = str(self.started)
        _ = (self.root / "prompt").write_text("fixture prompt")

    def run_script(self, relative: str, args: list[str], directory: Path) -> subprocess.CompletedProcess[str]:
        command, environment = ["bash", str(self.scripts / relative), *args], self.env
        if relative == "direct/claude_worker.py":
            run, name, cwd, prompt, summary, log = args
            command = test_claude_worker.worker_command(name, Path(run), Path(cwd), Path(prompt), Path(summary), Path(log))
        if relative == "agents/agent_exec.sh":
            with patch("scripts.direct.assign_launcher_test_support.ASSIGN", self.scripts / "direct/assign.sh"):
                command, environment = backend_fixture_command(self.root / "assign-parent", command, environment)
        return subprocess.run(command, cwd=directory, env=environment, capture_output=True, text=True,
                              timeout=TEST_HANG_GUARD_SECS, check=False)

    def launch_contract(self, relative: str, args: list[str], directory: Path, *, caller: Path | None = None) -> None:
        _ = self.envrc(directory)
        with patch.dict(self.env, {"DIRENV_DIFF": "{}"}):
            denied = self.run_script(relative, args, caller or directory)
        self.assertNotEqual(denied.returncode, 0, denied.stdout)
        self.assertFalse(self.started.exists(), denied.stdout + denied.stderr)
        diagnostics = denied.stderr
        log = self.root / "launch.log"
        if log.exists():
            diagnostics += log.read_text()
        self.assertIn("nix_env:", diagnostics)
        self.assertEqual(len([line for line in diagnostics.splitlines() if "nix_env:" in line]), 1)
        self.assertEqual({row["cwd"] for row in self.direnv_calls()}, {str(directory)})
        result = self.run_script(relative, args, caller or directory)
        self.assertTrue(self.started.exists(), result.stdout + result.stderr)
        rows = [cast(dict[str, object], json.loads(line)) for line in self.started.read_text().splitlines()]
        self.assertEqual(rows[0]["cwd"], str(directory))
        self.assertEqual(rows[0]["shell"], "impure")

    def test_agent_exec(self) -> None:
        self.launch_contract("agents/agent_exec.sh", ["test", "readonly", str(self.work), str(self.root / "prompt"),
                             str(self.root / "result"), str(self.root / "launch.log")], self.work)

    def test_cli_agent(self) -> None:
        self.launch_contract("cli_agent/cli_agent.sh", [], self.work)

    def _codex_fixture(self) -> None:
        with (self.scripts / "agents/models_config.sh").open("a") as script:
            _ = script.write("\nagents_resolve() { AGENT_FAMILY=codex; }\n"
                             + "agents_codex_args() { echo '--model fixture'; }\n"
                             + "agents_workers_home() { printf '%s\\n' \"$HOME/.codex1\"; }\n")
        self.script(self.bin / "codex", (self.bin / "claude").read_text().partition("\n")[2])
        self.env["DIRENV_DIFF"] = json.dumps({"IN_NIX_SHELL": "impure", "CODEX_HOME": str(self.root / "project-account")})

    def test_agent_exec_loads_the_codex_working_directory(self) -> None:
        self._codex_fixture()
        self.launch_contract("agents/agent_exec.sh", ["test", "readonly", str(self.work.relative_to(self.root)),
                             "prompt", str(self.root / "result"), "launch.log"], self.work, caller=self.root)
        started = cast(dict[str, object], json.loads(self.started.read_text()))
        arguments = cast(list[str], started["args"])
        self.assertEqual(arguments[arguments.index("-C") + 1], str(self.work))
        self.assertEqual(started["codex_home"], str(self.home / ".codex1"))

    def test_cli_agent_loads_the_codex_shell(self) -> None:
        self._codex_fixture()
        self.launch_contract("cli_agent/cli_agent.sh", [], self.work)
        started = cast(dict[str, object], json.loads(self.started.read_text()))
        self.assertEqual(started["codex_home"], str(self.home / ".codex1"))

    def test_claude_worker(self) -> None:
        _ = (self.home / ".claude.json").write_text(json.dumps({
            "oauthAccount": {"emailAddress": "fixture@example.invalid"}}))
        self.env["CLAUDE_CONFIG_DIR"] = ""
        with isolated_staff_file(self.root / "staff.json", self.env):
            owner = unit_membership("child", "unit")
            self.env["CODEX_THREAD_ID"] = owner.id
            self.launch_contract("direct/claude_worker.py", [str(self.root / "run"), "fixture", str(self.work), str(self.root / "prompt"),
                str(self.root / "result"), str(self.root / "launch.log")], self.work)
        rows = [cast(dict[str, object], json.loads(line)) for line in self.started.read_text().splitlines()]
        arguments = cast(list[str], rows[0]["args"])
        settings = cast(dict[str, dict[str, str]], json.loads(arguments[arguments.index("--settings") + 1]))
        self.assertEqual(settings["env"]["IN_NIX_SHELL"], "impure")
        self.assertEqual(settings["env"]["NIX_LDFLAGS"], "-Lfixture")

    def test_direnv_allow_is_a_failing_helper_call_not_a_warning(self) -> None:
        _ = self.envrc(self.work)
        self.env["DIRENV_DIFF"] = "{}"
        denied = self.run_script("make_a_worktree/direnv_allow.sh", [str(self.work)], self.work)
        self.assertEqual(denied.returncode, 1)
        self.assertEqual(denied.stdout, "")
        self.assertEqual(denied.stderr.splitlines(), [f"nix_env: {self.work}: .envrc loaded but no nix shell (IN_NIX_SHELL unset)"])
        del self.env["DIRENV_DIFF"]
        allowed = self.run_script("make_a_worktree/direnv_allow.sh", [str(self.work)], self.work)
        self.assertEqual(allowed.returncode, 0, allowed.stderr)
        self.assertEqual(allowed.stdout, "")


class NotifyLaunchTests(NixFixture):
    def test_review_refusal_never_starts_reviewer_and_success_passes_loaded_env(self) -> None:
        draft = review.Draft("fixture", "0", "Fixture", NoActionRequired(), "Fixture body.", False)
        calls: list[tuple[list[str], dict[str, str]]] = []

        def runner(argv: list[str], *, timeout: float, env: dict[str, str]) -> subprocess.CompletedProcess[str]:
            self.assertGreater(timeout, 0)
            calls.append((argv, env))
            return subprocess.CompletedProcess(argv, 0, "guide" if argv[0] == "zsh" else "{}", "")

        with (patch.object(review, "GUIDE", self.work), patch.object(review, "reviewer_environment", return_value=(self.env, "fixture")),
              patch.object(review, "reviewer_binary", return_value=review.ResolvedReviewerBinary(self.bin / "claude")),
              patch.object(review, "reviewer_assignment", return_value=("opus", "high")),
              patch.object(nix_env, "ensure", return_value=nix_env.Refused("nix_env: fixture: missing shell")) as ensure,
              patch.object(Path, "cwd", return_value=self.work)):
            result = review.review(draft, False, runner=runner)
            self.assertIsInstance(result, review.Unreviewed)
            if isinstance(result, review.Unreviewed):
                self.assertEqual(result.why, "nix_env: fixture: missing shell")
            ensure.assert_called_once_with(self.work, self.env)
            self.assertEqual(len(calls), 1)  # guide only; reviewer never starts
            ensure.return_value = nix_env.Loaded({**self.env, "IN_NIX_SHELL": "pure"}, self.work / ".envrc")
            _ = review.review(draft, False, runner=runner)
        self.assertEqual(calls[-1][0][0], str(self.bin / "claude"))
        self.assertEqual(calls[-1][1]["IN_NIX_SHELL"], "pure")
