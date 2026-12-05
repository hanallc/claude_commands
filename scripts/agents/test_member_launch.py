"""Check configured launch settings at the executable boundary."""
from __future__ import annotations

import ast
import io
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import textwrap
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
from scripts.lib.test_hang_guard import TEST_HANG_GUARD_SECS
from scripts.production import staff, worker_admission


_CODEX_FLAG = re.compile(r"--(?:sandbox|ask-for-approval|approval-policy|no-daemon|ephemeral)\b"
                        + r"|\b(?:model_reasoning_effort|service_tier|projects|CODEX_HOME)="
                        + r"|\b(?:agents_codex_args|codex_model_arguments)\b")
_SHELL_PROGRAM = r'''["']?(?:[^\s"'();|&<>]+/)?codex["']?(?=$|[\s);|&<>])'''
_SHELL_CODEX_COMMAND = re.compile(
    r"(?:^|[;|&({$])\s*(?:(?:exec|env|command|which|if|elif|then|while|until|do|time|nohup|!)\s+|-[\w-]+\s+|\w+=\S+\s+)*"
    + _SHELL_PROGRAM + r"|\b\w+=" + _SHELL_PROGRAM)
_HEREDOC = re.compile(r"(?<!<)<<(?!<)-?\s*(?:['\"])?([A-Za-z_][A-Za-z_0-9]*)(?:['\"])?")
_PROGRAM_CALLS = frozenset({"which", "exec", "executable", "resolve_program", "_launch_program", "Popen", "run",
                            "execv", "execve", "execvp", "execvpe", "execl", "execlp", "execle", "execlpe"})

# Allow only the stated source lines outside the launch builder.
_NON_LAUNCH_LINES = {
    "accounts/accounts.py": {  # Account maintenance, sign-in, and routing through the Accounts gate.
        """command = 'CODEX_HOME="$HOME/.codex" "$HOME/.local/bin/codex" update >&2 && "$HOME/.local/bin/codex" --version'""",
        'return f"CODEX_HOME={shlex.quote(str(selected.home))}"',
        'login = (f"run CODEX_HOME={shlex.quote(str(status.home))} codex login" if isinstance(status, CodexStatus)',
        'return f"env CODEX_HOME={shlex.quote(str(home))} codex login"',
        'step = (f"CODEX_HOME={shlex.quote(str(selected.home))} codex login" if selected.home.is_dir()',
        'program = resolve_program("codex", environment=environment)',  # Update and version check.
        'program = _launch_program("codex", os.environ, override=override) if override else ""',  # Accounts gate.
        'return _exec_agent("codex", program or _launch_program("codex", environment), arguments, models_registry.agent_environment(environment))',
    },
    "accounts/new_account.py": {  # Account sign-in, sign-out, and form parsing.
        'return ["env", f"CODEX_HOME={directory}", "codex", "login"]',
        """return f'env CODEX_HOME="$HOME/.{self.account.label}" codex login'""",
        'return f"env CODEX_HOME={self.account.folder} codex logout"',
        'given_tool = argv[0] if argv[:1] in (["claude"], ["codex"]) and len(argv) > 1 else None',  # Parser.
    },
    "agents/agent_exec.sh": {"codex)"},  # Family case label.
    "agents/codex_trust.py": {'return "projects={" + projects + "}"'},  # Trust option for the builder.
    "agents/default_models.sh": {  # Display labels.
        '[[ "$switched" == "codex" ]] && ex_other="claude" || ex_other="codex"',
        '[[ "$family" == "codex" ]] && ex_other="claude" || ex_other="codex"',
    },
    # This compatibility function prints fragments for the model registry tests.
    "agents/models_config.sh": {
        'agents_codex_args() {',
        r'''printf ' %s %s' '-c' "model_reasoning_effort=\"$AGENT_EFFORT\""''',
        r'''printf ' %s %s' '-c' "service_tier=\"$AGENT_SERVICE_TIER\""''',
        'tasks="$(_models_cli_rows codex --keys-only)" || return 1',  # Registry lookup.
    },
    "agents/restart.py": {'return "codex", command.environment, command.arguments'},  # Builder result.
    "build_queue/memory_feed.py": {
        'group = "Codex servers" if program in ("codex", "codex-real") else "unowned processes"',  # Process label.
    },
    "build_targets/working_set.py": {'Category("Codex", ("codex", "codex-*")),'},  # Build category.
    "cli_agent/cli_agent.sh": {"codex)"},  # Family case label.
    "herdr/herdr.py": {  # Process argument checks.
        'kind: Literal["codex", "claude"]',  # Family type.
        '"-C", "--cd", "-p", "--profile", "-s", "--sandbox", "-a", "--ask-for-approval",',
        'elif option in {"--no-daemon", "--no-alt-screen", "--full-auto", "--search", "--oss",',
        'if "--no-daemon" not in arguments:',
    },
    "herdr/pane_launch.py": {  # Saved argument checks.
        'if option in {"--sandbox", "--ask-for-approval", "-c"}:',
        'if option != "-c" or not value.startswith("projects="):',
    },
    "herdr/worker_panes.py": {  # Saved launch settings and policy checks.
        'def _turn_end_arguments(kind: Literal["codex", "claude"]) -> list[str]:',  # Family type.
        'service_tier=recorded["service_tier"])',
        'if _argument_values(arguments, frozenset({"--sandbox", "-s"})) != [READ_ONLY_SANDBOX]:',
        'if _argument_values(arguments, frozenset({"--ask-for-approval", "-a"})) != ["never"]:',
        'required = ("--model", "--sandbox", "--ask-for-approval") if policy.settings.kind == "codex" else ("--model", "--permission-mode")',
        'same_permissions = (["--sandbox", policy.sandbox] in pairs and ["--ask-for-approval", "never"] in pairs',
        'sandbox, permission = pairs.get("--sandbox", ""), pairs.get("--permission-mode", "")',
        '(not sandbox or pairs.get("--ask-for-approval") != "never") or owner.kind == "claude" and not permission):',
    },
    "hooks/codex_hooks.py": {
        'return resolve_program("codex", override=os.path.abspath(configured) if configured else "")',  # App server.
    },
    "lib/agent_program.py": {'"-p", "--profile", "-s", "--sandbox", "-a", "--ask-for-approval",'},  # Argument parser.
    # Only member_launch calls this model option helper.
    "lib/models_registry.py": {
        'def codex_model_arguments(settings: LaunchSettings) -> list[str]:',
        'arguments.extend(("-c", f"model_reasoning_effort={json.dumps(settings.effort)}"))',
        'arguments.extend(("-c", f"service_tier={json.dumps(settings.service_tier)}"))',
        '_ = parser.add_argument("--family", choices=("codex", "claude"))',  # Parser choices.
    },
    "production/codex_hard_stop.py": {'AgentKind = Literal["codex", "claude"]'},  # Family type.
    "production/unit_lookup.py": {
        'agent = next((process for process in processes if process.command in ("codex", "node", "nodejs", "claude")), None)',
    },  # Process lookup.
    "shot_report/shot_report.py": {  # Report sources.
        'if not parts or parts[0] not in ("codex", "claude", "timings") or ".." in parts or key in announced:',
        'else frozenset(("codex", "timings")))',
        '("codex", "Codex transcripts"),',
        'mac_sources = MEASURED_SOURCES if mac_result.claude_included else frozenset(("codex", "timings"))',
    },
    "usage/collect.py": {  # Usage report sources.
        '("claude", claude, claude_state), ("codex", codex, codex_state), ("history", history, history_state))',
        '("claude", claude), ("codex", codex), ("history", history))',
    },
    "lib/nix_env.py": {  # Pass the prepared home to the Accounts gate.
        'assignment.startswith("CODEX_HOME=") and Path(target).is_absolute()',
        'environment["CODEX_HOME"] = assignment.removeprefix("CODEX_HOME=")',
    },
    "whoami/account.py": {  # Read the home from a running process.
        'if entry.startswith(b"CODEX_HOME="):',
        'return ProcessCodexHome(Path(os.fsdecode(entry.removeprefix(b"CODEX_HOME="))))',
    },
    "whoami/agent_accounts.py": {
        'step = (f"CODEX_HOME={shlex.quote(str(selected.home))} codex login" if selected.home.is_dir()',  # Sign-in text.
        'executable("codex"), "app-server", "--listen", "stdio://",',  # Quota app server.
    },
}


def _codex_program(node: ast.expr) -> bool:
    match node:
        case ast.Constant(value=str() as value):
            return value == "codex" or value.endswith("/codex")
        case ast.JoinedStr(values=[*_, ast.Constant(value=str() as tail)]):
            return tail.endswith("/codex")
        case ast.BinOp(op=ast.Div(), right=right):
            return _codex_program(right)
        case ast.Call(func=ast.Name(id="Path" | "str"), args=[argument]):
            return _codex_program(argument)
        case _:
            return False


def _python_launch_lines(source: str) -> set[int]:
    if "codex" not in source:
        return set()
    found: set[int] = set()
    nodes = list(ast.walk(ast.parse(source)))
    variables: set[str] = set()
    for node in nodes:
        if isinstance(node, (ast.List, ast.Tuple)) and node.elts and _codex_program(node.elts[0]):
            found.add(node.elts[0].lineno)
        elif isinstance(node, (ast.List, ast.Tuple)) and node.elts and isinstance(node.elts[0], ast.Name):
            variables.add(node.elts[0].id)
        if isinstance(node, ast.Call):
            name = node.func.id if isinstance(node.func, ast.Name) else (
                node.func.attr if isinstance(node.func, ast.Attribute) else "")
            if name in _PROGRAM_CALLS:
                programs = node.args[:1] + [kw.value for kw in node.keywords if kw.arg in {"args", "executable", "program"}]
                found.update(program.lineno for program in programs if _codex_program(program))
                variables.update(program.id for program in programs if isinstance(program, ast.Name))
    for node in nodes:
        if isinstance(node, ast.Assign) and _codex_program(node.value) and any(
                isinstance(target, ast.Name) and target.id in variables for target in node.targets):
            found.add(node.value.lineno)
    return found


def _shell_launch_lines(lines: list[str]) -> set[int]:
    found: set[int] = set()
    marker = ""
    body: list[str] = []
    for index, line in enumerate(lines, 1):
        if not line.lstrip().startswith("#") and _SHELL_CODEX_COMMAND.search(line):
            found.add(index)
        if marker:
            if line.strip() != marker:
                body.append(line)
                continue
            try:
                python = textwrap.dedent("\n".join(body))
                found.update(index - len(body) - 1 + number for number in _python_launch_lines(python))
            except SyntaxError:
                pass  # The shell scan also covers heredoc bodies.
            marker = ""
        elif heredoc := _HEREDOC.search(line.partition("#")[0]):
            marker = heredoc[1]
            body = []
    return found


def codex_launch_bypasses(path: str, source: str) -> list[str]:
    lines = source.splitlines()
    found = _python_launch_lines(source) if path.endswith(".py") else _shell_launch_lines(lines)
    found.update(index for index, line in enumerate(lines, 1)
                 if not line.lstrip().startswith("#") and _CODEX_FLAG.search(line))
    allowed = _NON_LAUNCH_LINES.get(path, set())
    return [f"{path}:{index}: {lines[index - 1].strip()}" for index in sorted(found)
            if lines[index - 1].strip() not in allowed]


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
            ("launcher.py", 'command = ("codex", "resume", thread)', 1),
            ("launcher.py", 'command = [resolve_program("codex"), "--model", model]', 1),
            ("launcher.py", 'command = ["/usr/bin/codex", "fork", thread]', 1),
            ("launcher.py", 'command = [program, "--sandbox", sandbox]', 1),
            ("launcher.py", 'program = shutil.which("codex")\ncommand = (program, "resume", thread)', 1),
            ("launcher.py", 'program = "/usr/bin/codex"\ncommand = (program, "resume", thread)', 1),
            ("launcher.py", 'os.execvp("codex", argv)', 1),
            ("launcher.sh", 'exec "$HOME/bin/codex" --model "$model"', 1),
            ("launcher.sh", 'cmd=(codex resume "$thread")', 1),
            ("launcher.sh", 'program=$(command -v codex)\n"$program" resume "$thread"', 1),
            ("launcher.sh", 'python3 - <<\'PY\'\nprogram = shutil.which("codex")\nos.execv(program, (program,))\nPY', 2),
            ("launcher.sh", "bash <<'SH'\nprogram=$(which codex)\n\"$program\"\nSH", 2),
            ("agents/models_config.sh", 'agents_codex_args() {\n    codex\n}', 2),
        )
        for path, source, expected_line in examples:
            with self.subTest(source=source):
                line = source.splitlines()[expected_line - 1].strip()
                self.assertEqual(codex_launch_bypasses(path, source), [f"{path}:{expected_line}: {line}"])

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


class ShellCodexLaunchTests(unittest.TestCase):
    root: Path = Path()
    scripts: Path = Path()
    work: Path = Path()
    record: Path = Path()
    bash: str = ""
    environment: Mapping[str, str] = {}

    @override
    def setUp(self) -> None:
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.work = self.root / "work"
        self.work.mkdir()
        self.record = self.root / "record"
        source = Path(__file__).resolve().parents[1]
        self.scripts = self.root / "scripts"
        for relative in ("agents/agent_exec.sh", "agents/member_launch.py", "cli_agent/cli_agent.sh"):
            target = self.scripts / relative
            target.parent.mkdir(parents=True, exist_ok=True)
            _ = target.write_bytes((source / relative).read_bytes())
        _ = (self.scripts / "agents/models_config.sh").write_text("""
models_launch_configuration() { return 0; }
models_agent_environment() { return 0; }
agents_resolve() { AGENT_FAMILY=codex; AGENT_MODEL=fixture; }
agents_workers_home() { printf '%s\\n' "$HOME/workers"; }
_models_registry_scope() { shift; "$@"; }
""")
        shim = self.root / "shim.py"
        _ = shim.write_text("""
import json, os, runpy, sys
from pathlib import Path
from scripts.lib import nix_env
def record(args):
    values = [os.getcwd(), os.environ.get('PWD'), os.environ.get('OLDPWD'), args]
    Path(os.environ['FIXTURE_RECORD']).write_text(json.dumps(values))
    return 0
nix_env.main = record
sys.argv = sys.argv[1:]
runpy.run_path(sys.argv[0], run_name='__main__')
""")
        binary = self.root / "codex"
        _ = binary.write_text("#!/bin/sh\nexit 86\n")
        binary.chmod(0o700)
        runner = self.scripts / "lib/py"
        runner.parent.mkdir()
        _ = runner.write_text('#!/bin/sh\nexec "$FIXTURE_PYTHON" "$FIXTURE_SHIM" "$@"\n')
        runner.chmod(0o700)
        _ = (self.root / "prompt").write_text("fixture prompt")
        entry = Path(member_launch.__file__).resolve()
        self.environment = {"HOME": str(self.root), "PATH": str(self.root) + os.pathsep + os.environ["PATH"],
            "PYTHONPATH": str(entry.parents[2]), "VERIFY_PY_ENTRY": str(entry),
            "FIXTURE_PYTHON": sys.executable, "FIXTURE_SHIM": str(shim),
            "FIXTURE_RECORD": str(self.record), "PWD": str(self.root), "OLDPWD": str(self.root / "old")}
        self.bash = shutil.which("bash") or "/bin/bash"
        for candidate in dict.fromkeys(("/bin/bash", self.bash, shutil.which("bash3"), shutil.which("bash32"))):
            if candidate and Path(candidate).is_file():
                version = subprocess.check_output([candidate, "-c", 'printf "%s" "$BASH_VERSION"'], text=True,
                                                  timeout=TEST_HANG_GUARD_SECS)
                if version.startswith("3.2."):
                    self.bash = candidate
                    break

    def run_shell(self, *arguments: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run([self.bash, *arguments], env=self.environment, cwd=self.root, text=True,
                              capture_output=True, timeout=TEST_HANG_GUARD_SECS, check=False)

    def exec_script(self, setup: str = "") -> subprocess.CompletedProcess[str]:
        return self.run_shell("-c", setup + '\nsource "$1"\nshift\nagents_exec_main "$@"', "fixture",
                              str(self.scripts / "agents/agent_exec.sh"), "fixture", "readonly", "work", "prompt",
                              "output", "log")

    def test_interactive_codex_passes_an_empty_array_under_nounset(self) -> None:
        script = self.scripts / "cli_agent/cli_agent.sh"
        result = self.run_shell(str(script))
        self.assertEqual(result.returncode, 0, result.stderr)
        # Check the Bash 3.2 expansion when this test runs on a newer Bash.
        self.assertNotIn('"${agent_args[@]}"', script.read_text().replace('${agent_args[@]+"${agent_args[@]}"}', ""))
        self.assertTrue(self.record.is_file())

    def test_a_shell_local_dry_run_prints_the_exported_preview(self) -> None:
        local = self.exec_script("AGENT_EXEC_DRY_RUN=1")
        self.assertEqual(local.returncode, 0, local.stderr)
        self.assertFalse(self.record.exists())
        exported = self.exec_script("export AGENT_EXEC_DRY_RUN=1")
        self.assertEqual(exported.returncode, 0, exported.stderr)
        self.assertEqual(local.stdout, exported.stdout)
        self.assertIn("--ephemeral", local.stdout)
        self.assertFalse(self.record.exists())

    def test_one_shot_child_gets_the_work_and_caller_folders(self) -> None:
        result = self.exec_script()
        self.assertEqual(result.returncode, 0, result.stderr)
        received = cast(list[object], json.loads(self.record.read_text()))
        self.assertEqual(received[:3], [str(self.work), str(self.work), str(self.root)])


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
