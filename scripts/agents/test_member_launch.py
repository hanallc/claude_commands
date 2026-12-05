"""Check configured launch settings at the executable boundary."""
from __future__ import annotations

import ast
import io
import json
import os
import re
import subprocess
import sys
import tempfile
import unittest
from contextlib import chdir, nullcontext, redirect_stderr
from dataclasses import replace
from pathlib import Path
from collections.abc import Callable, Mapping
from typing import TextIO, cast, override
from unittest.mock import Mock, patch
from uuid import UUID, uuid4

from scripts.accounts import accounts, moves, role_map
from scripts.agents import member_launch, pane_record, remote, stop_resume
from scripts.direct import claude_worker
from scripts.herdr import herdr, pane_launch
from scripts.herdr.missing_binary import MISSING_HERDR_BIN
from scripts.lib import models_registry, nix_env, relaunch, session_folder
from scripts.production import staff, worker_admission


_CODEX_FLAG = re.compile(r"--(?:sandbox|ask-for-approval|approval-policy|no-daemon|ephemeral)\b"
                        + r"|\b(?:model_reasoning_effort|service_tier|projects|CODEX_HOME)="
                        + r"|\b(?:agents_codex_args|codex_model_arguments)\b")
_CODEX_NAME = re.compile(r"(?:^|[/_'\"\s])codex(?:['\"\s)]|$)")
_CODEX_OPTION = re.compile(r"(?:^|['\"\s])(?:--model|-m|resume|fork|exec)(?:['\"\s=]|$)")
_SHELL_CODEX_COMMAND = re.compile(r"(?:^|[/\s'\"])codex['\"]?\s+(?:--model|-m|resume|fork|exec)\b")

# Keep exceptions on the exact lines that inspect arguments or supply other commands.
_NON_LAUNCH_FLAGS = {
    "accounts/accounts.py": {
        """command = 'CODEX_HOME="$HOME/.codex" "$HOME/.local/bin/codex" update >&2 && "$HOME/.local/bin/codex" --version'""",
        'return f"CODEX_HOME={shlex.quote(str(selected.home))}"',
        'login = (f"run CODEX_HOME={shlex.quote(str(status.home))} codex login" if isinstance(status, CodexStatus)',
        'return f"env CODEX_HOME={shlex.quote(str(home))} codex login"',
        'step = (f"CODEX_HOME={shlex.quote(str(selected.home))} codex login" if selected.home.is_dir()',
    },
    "accounts/new_account.py": {
        'return ["env", f"CODEX_HOME={directory}", "codex", "login"]',
        """return f'env CODEX_HOME="$HOME/.{self.account.label}" codex login'""",
        'return f"env CODEX_HOME={self.account.folder} codex logout"',
    },
    "agents/codex_trust.py": {'return "projects={" + projects + "}"'},
    # This compatibility function prints fragments for the model registry tests.
    "agents/models_config.sh": {
        'agents_codex_args() {',
        r'''printf ' %s %s' '-c' "model_reasoning_effort=\"$AGENT_EFFORT\""''',
        r'''printf ' %s %s' '-c' "service_tier=\"$AGENT_SERVICE_TIER\""''',
    },
    "herdr/herdr.py": {
        '"-C", "--cd", "-p", "--profile", "-s", "--sandbox", "-a", "--ask-for-approval",',
        'elif option in {"--no-daemon", "--no-alt-screen", "--full-auto", "--search", "--oss",',
        'if "--no-daemon" not in arguments:',
    },
    "herdr/pane_launch.py": {
        'if option in {"--sandbox", "--ask-for-approval", "-c"}:',
        'if option != "-c" or not value.startswith("projects="):',
    },
    "herdr/worker_panes.py": {
        'service_tier=recorded["service_tier"])',
        'if _argument_values(arguments, frozenset({"--sandbox", "-s"})) != [READ_ONLY_SANDBOX]:',
        'if _argument_values(arguments, frozenset({"--ask-for-approval", "-a"})) != ["never"]:',
        'required = ("--model", "--sandbox", "--ask-for-approval") if policy.settings.kind == "codex" else ("--model", "--permission-mode")',
        'same_permissions = (["--sandbox", policy.sandbox] in pairs and ["--ask-for-approval", "never"] in pairs',
        'sandbox, permission = pairs.get("--sandbox", ""), pairs.get("--permission-mode", "")',
        '(not sandbox or pairs.get("--ask-for-approval") != "never") or owner.kind == "claude" and not permission):',
    },
    "lib/agent_program.py": {'"-p", "--profile", "-s", "--sandbox", "-a", "--ask-for-approval",'},
    "lib/live_state_tests.py": {
        """'self.set_processes(f"{os.getppid()} 1 claude claude", f"40 {os.getppid()} codex codex exec task")'),""",
    },
    # Only member_launch calls this model option helper.
    "lib/models_registry.py": {
        'def codex_model_arguments(settings: LaunchSettings) -> list[str]:',
        'arguments.extend(("-c", f"model_reasoning_effort={json.dumps(settings.effort)}"))',
        'arguments.extend(("-c", f"service_tier={json.dumps(settings.service_tier)}"))',
    },
    "lib/nix_env.py": {
        'assignment.startswith("CODEX_HOME=") and Path(target).is_absolute()',
        'environment["CODEX_HOME"] = assignment.removeprefix("CODEX_HOME=")',
    },
    "whoami/account.py": {
        'if entry.startswith(b"CODEX_HOME="):',
        'return ProcessCodexHome(Path(os.fsdecode(entry.removeprefix(b"CODEX_HOME="))))',
    },
    "whoami/agent_accounts.py": {
        'step = (f"CODEX_HOME={shlex.quote(str(selected.home))} codex login" if selected.home.is_dir()',
    },
}


def codex_launch_bypasses(path: str, source: str) -> list[str]:
    lines = source.splitlines()
    allowed = {line.strip() for line in _NON_LAUNCH_FLAGS.get(path, ())}
    found = {index for index, line in enumerate(lines, 1) if not line.lstrip().startswith("#")
             and line.strip() not in allowed and (_CODEX_FLAG.search(line) or _SHELL_CODEX_COMMAND.search(line))}
    if path.endswith(".py") and "codex" in source:
        for node in ast.walk(ast.parse(source, filename=path)):
            if not isinstance(node, (ast.List, ast.Tuple)) or not node.elts:
                continue
            if _CODEX_NAME.search(ast.unparse(node.elts[0])) and any(
                    _CODEX_OPTION.search(ast.unparse(part)) for part in node.elts[1:]):
                found.add(node.lineno)
    return [f"{path}:{index}: {lines[index - 1].strip()}" for index in sorted(found)]


class CodexCommandTests(unittest.TestCase):
    def test_one_module_builds_codex_start_arguments(self) -> None:
        scripts = Path(__file__).resolve().parents[1]
        bypasses: list[str] = []
        for path in sorted(scripts.rglob("*")):
            relative = path.relative_to(scripts).as_posix()
            if (path.suffix not in {".py", ".sh"} or relative == "agents/member_launch.py"
                    or path.name.startswith("test_") or path.name.endswith("_test_support.py")):
                continue
            bypasses.extend(codex_launch_bypasses(relative, path.read_text(encoding="utf-8")))
        self.assertEqual(bypasses, [])

    def test_guard_finds_commands_with_different_program_forms(self) -> None:
        examples = (
            ("launcher.py", 'command = ("codex", "resume", thread)'),
            ("launcher.py", 'command = [resolve_program("codex"), "--model", model]'),
            ("launcher.py", 'command = ["/usr/bin/codex", "fork", thread]'),
            ("launcher.py", 'command = [program, "--sandbox", sandbox]'),
            ("launcher.sh", 'exec "$HOME/bin/codex" --model "$model"'),
        )
        for path, source in examples:
            with self.subTest(source=source):
                self.assertEqual(codex_launch_bypasses(path, source), [f"{path}:1: {source}"])

    def test_start_resume_and_fork_use_the_selected_home_and_settings(self) -> None:
        settings = models_registry.LaunchSettings("codex", "gpt-fixture", "high", "fast")
        home = Path("/fixture/selected-home")
        environment = {"CODEX_HOME": "/fixture/old-home", "TERM": "fixture"}
        start = member_launch.codex_command(settings=settings, sandbox="read-only", program="/fixture/codex",
            environment=environment, codex_home=home)
        resumed = member_launch.codex_command(("--sandbox", "read-only"), operation="resume", identity="thread",
            settings=settings, environment=environment, codex_home=home)
        forked = member_launch.codex_command(("--", "fixture words"), operation="fork", identity="thread",
            settings=settings, environment=environment, codex_home=home)
        self.assertEqual(start.argv[:2], ["/fixture/codex", "--no-daemon"])
        self.assertEqual(resumed.argv[:3], ["codex", "resume", "thread"])
        self.assertEqual(forked.argv[:3], ["codex", "fork", "thread"])
        self.assertEqual(forked.arguments[-2:], ["--", "fixture words"])
        self.assertEqual(environment["CODEX_HOME"], "/fixture/old-home")
        for command in (start, resumed, forked):
            self.assertEqual(command.environment, {"CODEX_HOME": str(home), "TERM": "fixture"})
            self.assertIn("gpt-fixture", command.arguments)
            self.assertIn('model_reasoning_effort="high"', command.arguments)
            self.assertIn('service_tier="fast"', command.arguments)

    def test_shell_exec_keeps_the_extra_arguments_and_reads_the_prompt_from_stdin(self) -> None:
        settings = models_registry.LaunchSettings("codex", "gpt-fixture", "", "flex")
        command = member_launch.codex_command(("--add-dir", "/extra"), operation="exec",
            settings=settings, sandbox="read-only", working_dir="/work", output="result", codex_home="/home/workers")
        self.assertEqual(command.arguments, ["exec", "-m", "gpt-fixture", "-c", 'service_tier="flex"',
            "--add-dir", "/extra", "--ephemeral", "--sandbox", "read-only", "-C", "/work", "-o", "result", "-"])
        self.assertEqual(command.environment, {"CODEX_HOME": "/home/workers"})


class ConfiguredLaunchTests(unittest.TestCase):
    root: Path = Path()
    unit: Path = Path()
    registry: Path = Path()
    groups: Path = Path()
    conversation: str = ""
    home: Path = Path()
    program: Path = Path()

    @property
    def row(self) -> staff.StaffRow:
        return staff.StaffRow(staff.StaffId("fixture"), "unit", "fixture", staff.StaffRoot(),
                              current_session=staff.StaffId(self.conversation),
                              worktree=staff.PresentWorktree("fixture-machine", self.unit))

    @override
    def setUp(self) -> None:
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.unit = self.root / "unit"
        self.unit.mkdir()
        self.registry = self.root / "models.conf"
        _ = self.registry.write_text("[production.claude]\ndirector=opus:xhigh\nshowrunner=opus:xhigh\n"
                                     + "[direct.claude]\nimpl=opus:xhigh\n[producer_defaults]\nmodel=claude:opus:xhigh\n"
                                     + "[claude.agents]\nopus=xhigh\nfable=high\n")
        self.groups = self.root / "groups.json"
        _ = self.groups.write_text('{"units": "claude2"}')
        self.conversation = str(uuid4())
        self.home = self.root / ".claude2"
        self.program = self.root / "claude"
        _ = self.program.write_text(f"#!{sys.executable}\nimport json, os, sys\n"
                                    + "print(json.dumps([sys.argv[1:], os.environ.get('CLAUDE_CONFIG_DIR'), "
                                    + "os.environ.get('ANTHROPIC_API_KEY')]))\n")
        self.program.chmod(0o700)
        path = os.environ.get("PATH", os.defpath)
        _ = self.enterContext(patch.object(staff, "local_snapshot", return_value=staff.StaffSnapshot((self.row,))))
        _ = self.enterContext(patch.object(remote, "local_machine", return_value="fixture-machine"))
        _ = self.enterContext(patch.object(role_map, "read_role_map",
                        return_value=role_map.RoleMap(role_map.StoredGroupSelections(
                            units="claude2", showrunners="claude2", producers="claude2"), "")))
        _ = self.enterContext(patch.object(role_map, "groups_file", return_value=self.groups))
        _ = self.enterContext(patch.object(role_map, "is_role_map_host", return_value=True))
        _ = self.enterContext(patch.object(models_registry, "registry_path", return_value=self.registry))
        _ = self.enterContext(patch.object(accounts, "prepare_claude_launch",
                        return_value=accounts.PreparedAccount({"CLAUDE_CONFIG_DIR": str(self.home)}, frozenset())))
        _ = self.enterContext(patch.object(accounts, "check_claude_launch_credit"))
        _ = self.enterContext(patch.object(accounts, "launch_shell_environment", return_value={
            "PATH": str(self.root) + os.pathsep + path, "HOME": str(self.root),
            "CLAUDE_CONFIG_DIR": str(self.root / ".claude1"),
            "ANTHROPIC_API_KEY": "fixture-key"}))
        _ = cast(object, self.enterContext(patch.dict(os.environ,
            {"HOME": str(self.root), "CLAUDE_BIN": str(self.program), "PATH": path, "HERDR_BIN": MISSING_HERDR_BIN,
             "CLAUDE_CONFIG_DIR": str(self.root / ".claude1"),
             "CONF_DIR": str(Path(__file__).resolve().parents[2] / "config")}, clear=True)))
        _ = self.enterContext(patch.object(sys.stdin, "isatty", return_value=False))
        _ = self.enterContext(patch.object(session_folder, "configured_root", return_value=self.root / "no-folders"))

    def test_staff_starts_use_configured_values_and_terminal_starts_keep_the_request(self) -> None:
        arguments = ["--resume", self.conversation, "--model=fable", "--effort", "high", "--", "prompt"]
        entry = pane_record.launch("w1:p2", self.conversation, str(self.unit), {},
                                  ["claude", "--model", "fable", "--effort", "high"])
        readings: list[tuple[list[str], str | None, str | None]] = []
        real_popen = subprocess.Popen

        def run_fixture(program: str, argv: list[str], environment: Mapping[str, str]) -> None:
            self.assertEqual(program, str(self.program))
            with patch.object(subprocess, "Popen", new=real_popen):
                output = subprocess.check_output(argv, env=environment, text=True)
            argv, home, key = cast(tuple[list[str], str | None, str | None], json.loads(output))
            readings.append((argv, home, key))

        def run_accounts_child(command: list[str], **options: object) -> object:
            if command[:2] == ["bash", "-c"]:
                return cast(Callable[..., object], real_popen)(command, **options)
            self.assertEqual(command[:2], [sys.executable, str(Path(accounts.__file__).resolve())])
            self.assertIn(command[2], ("exec-prepared", "exec-prepared-worker"))
            environment = cast(dict[str, str], options["env"])
            with patch.dict(os.environ, environment, clear=True):
                _ = accounts.main(command[2:])
            if "stdout" in options:
                _ = cast(TextIO, options["stdout"]).write("backgrounded · abcdef12\n")
            return Mock(wait=Mock(return_value=0))

        def start_worker(_allowed: worker_admission.WorkerStartAllowed, _family: str, *,
                         start: Callable[[worker_admission.FamilyHandoff], str], **_options: object) -> None:
            self.assertEqual(start(worker_admission.NoFamilyHandoff()), self.conversation)

        def load_shell(_directory: Path, *, base_env: Mapping[str, str]) -> nix_env.NoEnvrc:
            return nix_env.NoEnvrc(dict(base_env))

        def prepare_account(label: str, *, resume: bool) -> accounts.PreparedAccount:
            self.assertTrue(resume)
            home = self.root / ".claude1" if label == "claude1" else self.home
            return accounts.PreparedAccount({"CLAUDE_CONFIG_DIR": str(home)}, frozenset())

        with patch.object(os, "execvpe", side_effect=run_fixture):
            for source in ("account command", "bare shim", "unit folder", "prepared resume",
                           "relaunch child", "prepared Herdr pane", "showrunner pane", "producer pane",
                           "worker pane", "background worker", "own-pane resume"):
                directory = self.root if source.endswith("pane") or source == "background worker" else self.unit
                with self.subTest(source=source), redirect_stderr(io.StringIO()) as errors, chdir(directory):
                    starts = len(readings)
                    if source == "account command":
                        _ = accounts.exec_account("claude1", arguments)
                    elif source == "bare shim":
                        _ = accounts.main(["exec", "--bare", "claude", *arguments])
                    elif source == "unit folder":
                        _ = accounts.main(["exec", "--bare", "claude", *arguments[2:]])
                    elif source == "relaunch child":
                        with patch.object(subprocess, "Popen", side_effect=run_accounts_child):
                            self.assertEqual(relaunch.run([str(self.program), *arguments]), 0)
                    elif source == "background worker":
                        prompt = self.root / "prompt"
                        _ = prompt.write_text("fixture assignment")
                        turn = claude_worker.ClaudeTurn("fixture", self.root, self.root, prompt,
                            self.root / "summary", self.root / "log", "fable", "high", "impl", "", True,
                            dict(os.environ))
                        allowed = worker_admission.WorkerStartAllowed(turn.name, self.row.id, turn.run,
                                                                      worker_admission.NewWorkerSlot())
                        with (patch.object(subprocess, "Popen", side_effect=run_accounts_child),
                              patch.object(worker_admission, "admit", return_value=allowed),
                              patch.object(worker_admission, "switch_worker", side_effect=start_worker),
                              patch.object(worker_admission, "assignment_id"),
                              patch.object(claude_worker, "_registered", return_value=self.conversation),
                              patch.object(claude_worker, "_stop_unpublished"),
                              patch.object(nix_env, "ensure", side_effect=load_shell)):
                            self.assertIsInstance(claude_worker.open_worker(turn), claude_worker.Unchanged)
                    elif source == "own-pane resume":
                        start_own_pane = cast(Callable[[herdr.TabSession, pane_launch.NativePaneLaunch, str, str], None],
                                              getattr(stop_resume, "_exec_in_own_pane"))
                        tab = herdr.TabSession("w1:p2", "fixture", "w1", self.conversation)
                        requested_home = str(self.root / ".claude1")
                        with (patch.object(stop_resume, "_pane_environment",
                                           return_value=([], {"CLAUDE_CONFIG_DIR": requested_home}, staff.NoCodeMode())),
                              patch.object(herdr, "trust_claude_launch"),
                              patch.object(staff, "initial_snapshot", return_value=staff.StaffSnapshot(())),
                              patch.object(accounts, "prepare_claude_launch", side_effect=prepare_account),
                              self.assertRaises(SystemExit) as stopped):
                            start_own_pane(tab, entry, "claude1", "prompt")
                        self.assertIsNone(stopped.exception.code)
                    elif source.endswith("pane"):
                        client = herdr.Herdr("fixture")
                        owner = session_folder.Member(self.row.id, self.row.name)
                        live_agent = {"agent": {"terminal_id": "terminal", "agent": "claude", "agent_status": "idle"}}
                        row = self.row
                        if source == "showrunner pane":
                            row = replace(row, kind="showrunner")
                        elif source == "producer pane":
                            row = replace(row, kind="producer")
                        elif source == "worker pane":
                            row = replace(row, kind="worker", role=staff.KnownWorkerRole("impl"))

                        def run_in_pane(pane: str, command: list[str], *, terminal: str, exit_marker: str) -> None:
                            self.assertEqual((pane, terminal), ("w1:p2", "terminal"))
                            self.assertTrue(exit_marker)
                            self.assertEqual(command[0], str(Path(nix_env.__file__).resolve()))
                            _ = nix_env.main(command[1:])

                        with (patch.object(staff, "local_snapshot", return_value=staff.StaffSnapshot((row,))),
                              patch.object(herdr, "reboot_lock", return_value=nullcontext()),
                              patch.object(client, "run_in_pane", side_effect=run_in_pane),
                              patch.object(client, "result", return_value=live_agent),
                              patch.object(client, "run", return_value=""),
                              patch.object(client, "pane_row", return_value={"terminal_id": "terminal"}),
                              patch.object(client, "composer", return_value=herdr.ComposerInput(""))):
                            started = client.start_agent(self.row.name, "w1:p2", "claude", arguments[2:],
                                                         herdr.NoOpeningPrompt(), 5000,
                                                         claude_pane=herdr.ClaudePaneLaunch(owner, "terminal"))
                        self.assertIsInstance(started, herdr.PromptSubmissionNotRequired)
                    else:
                        with patch.object(pane_record, "claude_turn_settings",
                                          return_value=pane_record.ClaudeTurnSettings("fable", "high")) as last_turn:
                            resume = pane_record.resume_arguments(entry, record=staff.StaffSnapshot((self.row,)),
                                                                 mode=staff.NoCodeMode())
                        last_turn.assert_not_called()
                        _ = accounts.exec_prepared_agent("claude", str(self.program), resume,
                                                        {"CLAUDE_CONFIG_DIR": str(self.root / ".claude1")})
                    self.assertEqual(len(readings), starts + 1)
                    argv, home, key = readings[-1]
                    self.assertEqual(argv.count("--model"), 1)
                    self.assertEqual(argv.count("--effort"), 1)
                    self.assertEqual(argv[argv.index("--model") + 1], "opus")
                    self.assertEqual(argv[argv.index("--effort") + 1], "xhigh")
                    self.assertEqual(home, str(self.home))
                    self.assertIsNone(key)
                    if source == "background worker":
                        self.assertEqual(argv[0], "--bg")
                    else:
                        self.assertIn("configured claude2, opus, xhigh", errors.getvalue())
            terminal = ["--session-id", str(uuid4()), "--model=fable", "--effort=high"]
            with chdir(self.root), redirect_stderr(io.StringIO()) as errors:
                _ = accounts.main(["exec", "--bare", "claude", *terminal])
            self.assertEqual(readings[-1], (terminal, str(self.root / ".claude1"), "fixture-key"))
            self.assertEqual(errors.getvalue(), "")
            request = ["--print", "--model=fable", "--effort=high", "--", "review prompt"]
            with (self.subTest(source="print in a unit worktree"), chdir(self.unit),
                  redirect_stderr(io.StringIO()) as errors):
                starts = len(readings)
                _ = accounts.main(["exec", "--bare", "claude", *request])
                self.assertEqual(len(readings), starts + 1)
                argv, home, key = readings[-1]
                self.assertEqual(argv[0], "--session-id")
                self.assertEqual(UUID(argv[1]).version, 4)
                self.assertNotEqual(argv[1], self.conversation)
                self.assertEqual((argv[2:], home, key), (request, str(self.root / ".claude1"), "fixture-key"))
                self.assertEqual(errors.getvalue(), "")

    def test_nix_codex_exec_uses_the_configured_producer_account_and_settings(self) -> None:
        row = replace(self.row, kind="producer")
        _ = self.registry.write_text("[producer_defaults]\nmodel=codex:gpt-6.2-sol:medium\n"
                                     + "[codex.agents]\ngpt-6.2-sol=medium\n")
        program = self.root / "codex"
        _ = program.write_text(f"#!{sys.executable}\nimport json, os, sys\n"
                               + "print(json.dumps([sys.argv[1:], os.environ['CODEX_HOME']]))\n")
        program.chmod(0o700)
        home = self.root / ".codex2"
        output: list[str] = []

        def run_fixture(target: str, argv: list[str], environment: Mapping[str, str]) -> None:
            self.assertEqual(target, str(program))
            output.append(subprocess.check_output(argv, env=environment, text=True))

        with (patch.object(staff, "local_snapshot", return_value=staff.StaffSnapshot((row,))),
              patch.object(role_map, "read_role_map", return_value=role_map.RoleMap({}, "codex2")),
              patch.object(accounts, "check_codex_target",
                           return_value=accounts.SelectableCodexAccount(home, "fixture", "codex2")),
              patch.object(nix_env, "ensure", return_value=nix_env.NoEnvrc(dict(os.environ))),
              patch.object(os, "execvpe", side_effect=run_fixture)):
            for wrapper in ([], ["/usr/bin/env", f"CODEX_HOME={self.root / '.codex1'}"]):
                with self.subTest(wrapper=wrapper), redirect_stderr(io.StringIO()) as errors:
                    starts = len(output)
                    _ = nix_env.main(["exec", *wrapper, str(program), "resume", self.conversation,
                                      "--model", "fable", "-c", "model_reasoning_effort=high"])
                    self.assertEqual(len(output), starts + 1)
                    self.assertEqual(json.loads(output[-1]), [
                        ["--model", "gpt-6.2-sol", "-c", 'model_reasoning_effort="medium"', "resume", self.conversation],
                        str(home),
                    ])
                    self.assertIn("configured codex2, gpt-6.2-sol, medium", errors.getvalue())

    def test_staff_launch_sources_have_one_direct_agent_exec(self) -> None:
        scripts = Path(__file__).resolve().parents[1]
        exec_calls = {"execv", "execve", "execvp", "execvpe", "execl", "execle", "execlp", "execlpe"}
        endpoints = {
            Path(accounts.__file__): {"_exec_agent", "_exec_bare", "_exec_codex_account",
                                      "_exec_program", "exec_prepared_agent"},
            Path(nix_env.__file__): {"_exec_claude"},
            Path(stop_resume.__file__): {"_exec_in_own_pane"},
            Path(claude_worker.__file__): {"_start"},
            scripts / "message/send.py": {"run"},
            scripts / "notify/review.py": {"structured_call"},
            scripts / "hooks/codex_hooks.py": {"_command_binary"},
        }
        allowed = {
            scripts / "message/send.py": "The relay runs a one-shot Claude query without a staff row.",
            scripts / "notify/review.py": "The reviewer runs a one-shot Claude query without a staff row.",
            scripts / "hooks/codex_hooks.py": "Hook setup uses the Codex app server without a staff row.",
        }
        direct: list[tuple[str, str]] = []
        for path, functions in endpoints.items():
            if path in allowed:
                continue
            tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
            launches = {node.name: node for node in tree.body if isinstance(node, ast.FunctionDef)
                        and node.name in functions}
            self.assertEqual(set(launches), functions, str(path))
            for name, node in launches.items():
                if path == Path(claude_worker.__file__):
                    workers = [call for call in ast.walk(node)
                               if isinstance(call, ast.Call) and ast.unparse(call.func) == "subprocess.Popen"]
                    worker, = workers
                    command = ast.unparse(worker.args[0])
                    self.assertTrue(any(isinstance(item, ast.Assign)
                        and any(ast.unparse(target) == command for target in item.targets)
                        and isinstance(item.value, ast.Call)
                        and ast.unparse(item.value.func) == "accounts.prepared_worker_exec_command"
                        for item in ast.walk(node)))
                for call in ast.walk(node):
                    if (isinstance(call, ast.Call) and isinstance(call.func, ast.Attribute)
                            and isinstance(call.func.value, ast.Name) and call.func.value.id == "os"
                            and call.func.attr in exec_calls):
                        direct.append((path.relative_to(scripts).as_posix(), name))
        self.assertEqual(direct, [("accounts/accounts.py", "_exec_program")])

    def test_a_member_pin_expires_when_its_group_moves(self) -> None:
        moves.pin_member(self.row.id, "units", "claude3")
        self.assertEqual(member_launch.configured_launch(self.row.id).account.label, "claude3")
        document = cast(dict[str, object], json.loads(self.groups.read_text()))
        document["units"] = {"label": "claude2", "move_id": "next-move"}
        _ = self.groups.write_text(json.dumps(document))
        self.assertEqual(member_launch.configured_launch(self.row.id).account.label, "claude2")

    def test_a_staff_role_without_effort_refuses_a_start(self) -> None:
        _ = self.registry.write_text("[production.claude]\ndirector=opus\n[claude.agents]\nopus=xhigh\n")
        with self.assertRaisesRegex(member_launch.LaunchConfigurationRefused, "production.director: missing effort"):
            _ = member_launch.configured_launch(self.row.id)
