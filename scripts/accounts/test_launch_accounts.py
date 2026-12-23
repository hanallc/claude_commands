"""Claude launchers resolve an account centrally, then render that decision."""
from __future__ import annotations

import ast
import io
import os
import re
import subprocess
import sys
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from typing import cast, final, override
from unittest.mock import patch
from uuid import UUID

from scripts.accounts.home_test_support import scratch_account_home
from scripts.accounts import accounts, nix_env_fake as fixtures, role_map
from scripts.agents import member_launch
from scripts.lib import models_registry, session_folder
from scripts.lib.groups_file_test_support import checked_groups_file
from scripts.lib.probe_session import PROBE_ENV
from scripts.production import staff


# These are account decisions with a separate, explicit contract.
EXCEPTIONS = {
    ("accounts/accounts.py", "exec_account"): "the user explicitly names the account",
    ("agents/restart.py", "session_launch"): "a resume retains the account that holds its transcript",
    ("message/send.py", "relay"): "the relay retains the caller account or uses the showrunners resolver",
    ("notify/review.py", "reviewer_environment"): "a headless model check uses the account of its group through group_account",
}
SELECTORS = frozenset({"pick", "placement", "role_account", "group_account", "group_label"})
RENDERERS = frozenset({"prepared_account", "account_prefix", "named_account_environment", "account_dir"})


def called(node: ast.Call) -> str:
    return node.func.id if isinstance(node.func, ast.Name) else node.func.attr if isinstance(node.func, ast.Attribute) else ""


def names(node: ast.AST) -> set[str]:
    return {child.id for child in ast.walk(node) if isinstance(child, ast.Name)}


def starts_claude(nodes: list[ast.AST], parents: dict[ast.AST, ast.AST]) -> bool:
    for child in nodes:
        if isinstance(child, ast.Call) and called(child) == "start_agent" and any(
                key.arg == "kind" and isinstance(key.value, ast.Constant) and key.value.value == "claude"
                for key in child.keywords):
            return True
        if isinstance(child, (ast.List, ast.Tuple)) and child.elts:
            parent = parents.get(child)
            if (isinstance(parent, ast.Subscript) and parent.slice is child
                    or isinstance(parent, (ast.For, ast.AsyncFor)) and parent.iter is child
                    or isinstance(parent, ast.keyword) and parent.arg == "choices"):
                continue
            first = child.elts[0]
            if isinstance(first, ast.Constant) and first.value == "claude":
                # Identity and roster queries do not launch an agent.
                if len(child.elts) > 1 and isinstance(child.elts[1], ast.Constant) and child.elts[1].value in {
                        "auth", "agents", "rm", "--version"}:
                    continue
                return True
        if isinstance(child, ast.Constant) and isinstance(child.value, str) and re.search(
                r"\b(?:command|exec) claude(?:\s|$)", child.value):
            return True
    return False


def launch_account_violations(source: str, path: str) -> list[str]:
    tree = ast.parse(source)
    functions: dict[str, ast.FunctionDef | ast.AsyncFunctionDef | ast.Module] = {
        node.name: node for node in ast.walk(tree) if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))}
    functions["<module>"] = ast.Module(body=[node for node in tree.body
        if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef))], type_ignores=[])
    calls: dict[str, list[ast.Call]] = {}
    callees: dict[str, set[str]] = {}
    launchers: set[str] = set()
    for name, body in functions.items():
        # Include nested functions in each enclosing scan. Only vectors need their parent.
        children: list[ast.AST] = [body]
        parents: dict[ast.AST, ast.AST] = {}
        for parent in children:
            for child in ast.iter_child_nodes(parent):
                children.append(child)
                if isinstance(child, (ast.List, ast.Tuple)):
                    parents[child] = parent
        calls[name] = [child for child in children if isinstance(child, ast.Call)]
        callees[name] = {called(call) for call in calls[name]}
        if starts_claude(children, parents) and (path, name) not in EXCEPTIONS:
            launchers.add(name)
    # Account selection can live in a helper that returns to a launcher, or in
    # a caller that passes its selection down. Audit both sides of that edge.
    connected = set(launchers)
    while True:
        expanded = connected | {name for name, targets in callees.items() if targets & connected}
        expanded |= {target for name in connected for target in callees[name]
                     if target in functions and (path, target) not in EXCEPTIONS}
        if expanded == connected:
            break
        connected = expanded
    resolvers = {"account_for_group_launch", "account_for_unscoped_launch"}
    resolver_helpers = {name for name, targets in callees.items() if targets & resolvers}
    while True:
        expanded = resolver_helpers | {name for name, targets in callees.items() if targets & resolver_helpers}
        if expanded == resolver_helpers:
            break
        resolver_helpers = expanded
    problems: list[str] = []
    audited = connected | {name for file, name in EXCEPTIONS if file == path and name in functions}
    for name in sorted(audited):
        body = functions[name]
        nodes = calls[name]
        for node in nodes:
            if called(node) in SELECTORS:
                reviewer_role = ((path, name) == ("notify/review.py", "reviewer_environment")
                                 and called(node) == "group_account" and node.args
                                 and isinstance(node.args[0], ast.Name) and node.args[0].id == "group")
                if not reviewer_role:
                    problems.append(f"{path}:{node.lineno}: {name} selects with {called(node)} instead of account_for_group_launch")
        if (path, name) in EXCEPTIONS:
            continue
        arguments = body.args.args if isinstance(body, (ast.FunctionDef, ast.AsyncFunctionDef)) else []
        trusted = {arg.arg for arg in arguments if arg.annotation is not None and any(
            word in ast.unparse(arg.annotation) for word in ("ClaudeLaunchAccount", "NamedAccount", "SessionShutdown", "ResumeParts", "Session"))}
        assignments = [node for node in ast.walk(body) if isinstance(node, (ast.Assign, ast.AnnAssign)) and node.value is not None]
        while True:
            added = set(trusted)
            for assignment in assignments:
                value = assignment.value
                assert value is not None
                selected = any(isinstance(node, ast.Call) and called(node) in {"account_for_group_launch", "account_for_unscoped_launch", *resolver_helpers}
                               for node in ast.walk(value))
                retained = bool(names(value) & trusted)
                if selected or retained:
                    targets = assignment.targets if isinstance(assignment, ast.Assign) else [assignment.target]
                    for target in targets:
                        if isinstance(target, ast.Name):
                            added.add(target.id)
            if added == trusted:
                break
            trusted = added
        for assignment in assignments:
            targets = assignment.targets if isinstance(assignment, ast.Assign) else [assignment.target]
            for target in targets:
                if (isinstance(target, ast.Subscript) and isinstance(target.slice, ast.Constant)
                        and target.slice.value == "CLAUDE_CONFIG_DIR"):
                    value = assignment.value
                    assert value is not None
                    if not names(value) & trusted:
                        problems.append(f"{path}:{assignment.lineno}: {name} sets CLAUDE_CONFIG_DIR without a resolved account or record")
        for mapping in (node for node in ast.walk(body) if isinstance(node, ast.Dict)):
            for key, value in zip(mapping.keys, mapping.values):
                if (isinstance(key, ast.Constant) and key.value == "CLAUDE_CONFIG_DIR"
                        and not names(value) & trusted):
                    problems.append(f"{path}:{mapping.lineno}: {name} builds CLAUDE_CONFIG_DIR without a resolved account or record")
        for node in nodes:
            if called(node) in RENDERERS and node.args:
                argument = node.args[0]
                if isinstance(argument, ast.Constant) and isinstance(argument.value, str):
                    problems.append(f"{path}:{node.lineno}: {name} renders a literal account instead of a resolved one")
                elif called(node) != "account_dir" and not names(argument) & trusted:
                    problems.append(f"{path}:{node.lineno}: {name} renders an account without a resolver or record")
    return problems


def shell_launch_account_violations(source: str, path: str) -> list[str]:
    active = "\n".join(line for line in source.splitlines() if not line.lstrip().startswith("#"))
    if not re.search(r"\bclaude(?:\s|$)|CLAUDE_BIN", active):
        return []
    problems: list[str] = []
    launches = re.search(
        r'(?m)^\s*(?:(?:exec|command|open_window)\s+)?claude(?=\s|$)(?!\s*=)'
        + r'|\bcommand=\(claude\b|"\$\{CLAUDE_BIN\}" "\$\{launch_args', active)
    shared_environment = (re.search(r'^\s*claude_launch_environment\s', active, re.M)
                          and 'claude_account.sh"' in active)
    if launches and not shared_environment and "CLAUDE_CONFIG_DIR=" not in active:
        problems.append(f"{path}: Claude launch has no resolved account environment")
    resolved_lines = {source[:match.start()].count("\n") + 1
                      for match in re.finditer(r'(?ms)^[ \t]*CLAUDE_CONFIG_DIR="\$\((.*?)^[ \t]*\)"', source)
                      if "account_for_unscoped_launch(" in match.group(1)}
    for number, line in enumerate(source.splitlines(), 1):
        if line.lstrip().startswith("#"):
            continue
        if re.search(r"accounts(?:\.py)?\s+(?:pick|placement|role)\b", line):
            problems.append(f"{path}:{number}: shell launcher selects its own account")
        if (re.search(r"\bCLAUDE_CONFIG_DIR=", line) and number not in resolved_lines
                and not re.search(r"resolver|record|account_for_group_launch", line)):
            problems.append(f"{path}:{number}: shell launcher sets an account without a resolved account or record")
    return problems


@final
class ExecLaunchShellTests(unittest.TestCase):
    def __init__(self, methodName: str = "runTest") -> None:
        super().__init__(methodName)
        self.root = Path()
        self.folder = Path()
        self.home = Path()
        self.loader = fixtures.fake_nix_loader()
        self.launch_id = UUID("a717b397-73c3-42ce-b896-42a984b8bc05")

    @override
    def setUp(self) -> None:
        _ = self.enterContext(patch.object(session_folder, "uuid4", return_value=self.launch_id))
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.folder = self.root / "launch folder" / "nested"
        self.folder.mkdir(parents=True)
        self.home = self.root / "home"
        self.home.mkdir()
        self.loader = fixtures.fake_nix_loader()
        _ = cast(object, self.enterContext(patch.object(accounts, "import_module", side_effect=fixtures.imports_with_nix_loader(self.loader))))
        _ = cast(object, self.enterContext(scratch_account_home(self.home, {"PATH": os.defpath,
            "KEEP": "base", "UNSET_BY_SHELL": "old", "AGENT_NOTES_DIR": str(self.home / "notes"),
            session_folder.ROOT_ENV: str(self.root / "session"),
            "SHUTDOWN_STATE_DIR": str(self.home / "shutdown"),
            "NOTIFIER_SESSIONS_DIR": str(self.home / "sessions")}, clear=True)))
        _ = self.enterContext(patch.object(Path, "cwd", return_value=self.folder))
        _ = self.enterContext(patch.object(sys.stdin, "isatty", return_value=False))
        prepared = accounts.PreparedAccount({"CLAUDE_CONFIG_DIR": str(self.home / ".claude4")},
                                            frozenset({"CLAUDE_CODE_OAUTH_TOKEN"}))
        _ = self.enterContext(patch.object(accounts, "prepared_account", return_value=prepared))
        _ = self.enterContext(patch.object(accounts, "check_codex_target", return_value=accounts.SelectableCodexAccount(
            self.home / ".codex2", "fixture@example.invalid", "codex2")))
        _ = self.enterContext(patch.object(accounts, "role_account", return_value=accounts.CodexWorkersAccount(
            "codex2", self.home / ".codex2")))
        # No test may start a shell, agent, probe, or remote command.
        _ = self.enterContext(patch.object(subprocess, "run", side_effect=AssertionError("unexpected subprocess")))
        _ = self.enterContext(patch.object(subprocess, "Popen", side_effect=AssertionError("unexpected subprocess")))

    def launch_arguments(self, tool: str, arguments: list[str]) -> list[str]:
        if tool == "claude":
            return ["--session-id", str(self.launch_id), *arguments]
        return arguments if arguments[:1] == ["update"] else ["--no-daemon", *arguments]

    def run_exec(self, label: str) -> tuple[int, str, str]:
        output, error = io.StringIO(), io.StringIO()
        with redirect_stdout(output), redirect_stderr(error):
            code = accounts.main(["exec", label, "--", "argument with spaces"])
        return code, output.getvalue(), error.getvalue()

    def test_background_launch_uses_the_admitted_kind_without_reading_local_staff(self) -> None:
        groups = checked_groups_file(role_map.groups_file())
        groups.parent.mkdir(parents=True, exist_ok=True)
        configuration = models_registry.LaunchModelConfiguration(self.root / "models.conf", "", ())
        settings = models_registry.LaunchSettings("claude", "opus", "high", "")
        profile = models_registry.ResolvedProfile(models_registry.role_profile("claude", "opus", "high"),
                                                  "worker.implement.model", "opus", configuration.revision, settings)
        cases: tuple[tuple[member_launch.WorkerStaffKind, str, str, str], ...] = (
            ("worker", "i1716-fixture-live-worker", "", "claude2"),
            ("test_worker", "fixture-test-worker", ',"test":{"claude":"claude3"}', "claude3"),
            ("test_worker", "fixture-test-worker", "", ""),
        )
        for kind, name, route, expected in cases:
            _ = groups.write_text('{"showrunners":"claude2"' + route + '}')
            argv = accounts.prepared_worker_exec_command(staff.KnownWorkerRole("impl"), "claude", ["--bg", "--name", name], kind=kind)
            with (self.subTest(kind=kind, name=name, route=route),
                  patch.dict(os.environ, {"STAFF_ID": str(self.launch_id)}),
                  patch.object(staff, "local_snapshot", side_effect=staff.StaffUnreadable("fixture staff is unreadable")) as read,
                  patch.object(role_map, "is_role_map_host", return_value=True),
                  patch.object(models_registry, "current_launch_snapshot", return_value=configuration),
                  patch.object(models_registry, "resolve_profile", return_value=profile),
                  patch.object(models_registry, "claude_model", return_value="fixture-opus"),
                  patch.object(accounts, "_launch_program", return_value="claude"),
                  patch.object(accounts, "prepare_claude_launch",
                               return_value=accounts.PreparedAccount({}, frozenset())) as prepare,
                  patch.object(os, "execvpe", side_effect=OSError("fixture stops before exec")) as execute,
                  redirect_stderr(io.StringIO()) as errors):
                self.assertEqual(accounts.main([*argv[2:4], *argv[5:]]), 2)
                self.assertIn("requires the role, worker kind", errors.getvalue())
                self.assertEqual(accounts.main(argv[2:]), 2)
                read.assert_not_called()
                if expected:
                    prepare.assert_called_once_with(expected, resume=False)
                    execute.assert_called_once()
                else:
                    self.assertIn("missing claude test account", errors.getvalue())
                    execute.assert_not_called()

    def test_background_worker_without_a_role_resolves_its_account(self) -> None:
        identity = staff.StaffId(str(self.launch_id))
        groups = checked_groups_file(role_map.groups_file())
        groups.parent.mkdir(parents=True, exist_ok=True)
        _ = groups.write_text('{"showrunners":"claude2","test":{"claude":"claude3"}}')
        test_home, live_home = str(self.home / ".claude3"), str(self.home / ".claude2")
        unit = staff.StaffRow(identity, "unit", "fixture-live-unit", staff.STAFF_ROOT, current_session=identity)
        configuration = member_launch.ConfiguredLaunch(accounts.numbered_account_label("claude2", "claude"),
            member_launch.ModelId("fixture-opus"), member_launch.Effort("high"))
        cases: tuple[tuple[member_launch.WorkerStaffKind, str], ...] = (
            ("test_worker", test_home),
            ("worker", live_home),
        )
        for kind, expected in cases:
            prepared = accounts.PreparedAccount({"CLAUDE_CONFIG_DIR": expected}, frozenset())
            with (self.subTest(kind=kind),
                  patch.dict(os.environ, {"STAFF_ID": identity, "CLAUDE_CONFIG_DIR": str(self.home / ".claude4")}),
                  patch.object(staff, "local_snapshot", return_value=staff.StaffSnapshot((unit,))) as read,
                  patch.object(role_map, "is_role_map_host", return_value=True),
                  patch.object(member_launch, "configured_launch", return_value=configuration) as resolve,
                  patch.object(accounts, "_launch_program", return_value="claude"),
                  patch.object(accounts, "prepare_claude_launch", return_value=prepared),
                  patch.object(os, "execvpe", side_effect=OSError("fixture stops before exec")) as execute,
                  redirect_stderr(io.StringIO())):
                self.assertEqual(accounts.main(["exec-prepared-worker", "", kind, "claude", "--bg", "--name", "fixture-worker"]), 2)
            self.assertEqual(execute.call_args.args[2]["CLAUDE_CONFIG_DIR"], expected)
            if kind == "worker":
                resolve.assert_called_once_with(identity, worker_family="claude")
                self.assertIn("fixture-opus", cast(list[str], execute.call_args.args[1]))
            else:
                read.assert_not_called()
                resolve.assert_not_called()

    def test_every_label_loads_the_launch_folder_before_exec_on_both_platforms(self) -> None:
        envrc = self.folder.parent / ".envrc"
        _ = envrc.write_text("use flake\n")
        session_root = self.root / "sessions"
        session_root.mkdir()
        # The helper owns allowing this file and returns the resulting shell.
        shell = {"HOME": str(self.home), "PATH": str(self.root / "shell-bin"), "KEEP": "base",
                 "IN_NIX_SHELL": "impure", "FROM_SHELL": "yes", "CLAUDE_CONFIG_DIR": "wrong",
                 "CODEX_HOME": "wrong", "CLAUDE_CODE_OAUTH_TOKEN": "fixture-token",
                 "SESSION_TEMP_ROOT": str(session_root)}
        arguments = ["argument with spaces"]
        for platform in ("linux", "darwin"):
            for label in ("claude", "claude1", "claude2", "claude3", "claude4", "units", "showrunners",
                          "codex1", "codex2", "workers"):
                with (self.subTest(platform=platform, label=label), patch.object(sys, "platform", platform),
                      patch.object(self.loader, "ensure", return_value=fixtures.FakeLoadedShell(shell, envrc)) as ensure,
                      patch.object(accounts, "resolve_program", return_value="/fixture/agent") as resolve,
                      patch.object(os, "execvpe") as launch):
                    self.assertEqual(self.run_exec(label), (0, "", ""))
                    ensure.assert_called_once_with(self.folder, os.environ)
                    launch.assert_called_once()
                    program, argv, environment = cast(tuple[str, list[str], dict[str, str]], launch.call_args.args)
                    self.assertEqual(environment["FROM_SHELL"], "yes")
                    self.assertNotIn("UNSET_BY_SHELL", environment)
                    if label.startswith("codex") or label == "workers":
                        self.assertEqual(environment["CODEX_HOME"], str(self.home / ".codex2"))
                        tool = "codex"
                    else:
                        if label == "claude":
                            self.assertNotIn("CLAUDE_CONFIG_DIR", environment)
                        else:
                            self.assertEqual(environment["CLAUDE_CONFIG_DIR"], str(self.home / ".claude4"))
                        self.assertNotIn("CLAUDE_CODE_OAUTH_TOKEN", environment)
                        tool = "claude"
                    self.assertEqual((program, argv), ("/fixture/agent", ["/fixture/agent", *self.launch_arguments(tool, arguments)]))
                    resolved_environment = environment.copy()
                    if tool == "claude":
                        temporary = Path(resolved_environment.pop("TMPDIR"))
                        folder = session_root / resolved_environment.pop(session_folder.FOLDER_ENV)
                        self.assertEqual(temporary, session_folder.temp_folder(folder))
                        self.assertEqual(session_folder.folder_for(session_root, str(self.launch_id)), folder)
                    resolve.assert_called_once_with(tool, environment=resolved_environment, override="")
                    self.assertEqual(shell["CLAUDE_CONFIG_DIR"], "wrong")
                    self.assertNotIn("FROM_SHELL", os.environ)

    def test_loaded_shell_cannot_change_the_callers_home(self) -> None:
        shell = {**os.environ, "HOME": str(self.root / "project-home"), "IN_NIX_SHELL": "impure"}
        for label in ("claude", "claude4", "codex2", "workers"):
            with (self.subTest(label=label),
                  patch.object(self.loader, "ensure", return_value=fixtures.FakeLoadedShell(shell, self.folder / ".envrc")),
                  patch.object(accounts, "resolve_program", return_value="/fixture/agent"),
                  patch.object(os, "execvpe") as launch):
                self.assertEqual(self.run_exec(label), (0, "", ""))
                environment = cast(dict[str, str], launch.call_args.args[2])
                self.assertEqual(environment["HOME"], str(self.home))
                if label == "claude":
                    self.assertNotIn("CLAUDE_CONFIG_DIR", environment)
                self.assertEqual(shell["HOME"], str(self.root / "project-home"))

    def test_execute_only_program_is_returned_when_wrapper_check_cannot_read_it(self) -> None:
        for tool in ("claude", "codex"):
            program = fixtures.installed_program(self.root / "execute-only", tool)
            with (self.subTest(tool=tool), patch.object(Path, "open", side_effect=PermissionError("execute only"))):
                self.assertEqual(accounts.resolve_program(tool, environment={"PATH": str(Path(program).parent)}), program)

    def test_folder_without_envrc_execs_with_the_unchanged_base_environment(self) -> None:
        for label in ("claude", "claude4", "codex2", "workers"):
            with (self.subTest(label=label),
                  patch.object(self.loader, "ensure", return_value=fixtures.FakeNoEnvrc(dict(os.environ))) as ensure,
                  patch.object(accounts, "resolve_program", return_value="/fixture/agent"),
                  patch.object(os, "execvpe") as launch):
                self.assertEqual(self.run_exec(label), (0, "", ""))
                ensure.assert_called_once_with(self.folder, os.environ)
                environment = cast(dict[str, str], launch.call_args.args[2])
                self.assertEqual(environment["KEEP"], "base")
                self.assertEqual(environment["UNSET_BY_SHELL"], "old")
                self.assertNotIn("IN_NIX_SHELL", environment)
                self.assertFalse((self.folder / ".envrc").exists())

    def test_missing_helper_fails_only_exec_with_a_clear_error(self) -> None:
        with (patch.object(accounts, "import_module", side_effect=ImportError("fixture helper missing")), patch.object(os, "execvpe") as launch,
              patch.object(accounts, "status_report", return_value="fixture status")):
            self.assertEqual(self.run_exec("claude"), (1, "",
                "accounts: nix shell helper unavailable (scripts/lib/nix_env.py); update the shared scripts\n"))
            output = io.StringIO()
            with redirect_stdout(output):
                self.assertEqual(accounts.main(["status"]), 0)
            self.assertEqual(output.getvalue(), "fixture status\n")
            launch.assert_not_called()

    def test_program_is_resolved_from_the_loaded_shell_path(self) -> None:
        for label, tool in (("claude", "claude"), ("codex2", "codex")):
            program = fixtures.installed_program(self.root / "shell", tool)
            shell = {**os.environ, "PATH": str(Path(program).parent), "IN_NIX_SHELL": "impure"}
            with (self.subTest(label=label),
                  patch.object(self.loader, "ensure", return_value=fixtures.FakeLoadedShell(shell, self.folder / ".envrc")),
                  patch.object(os, "execvpe") as launch):
                self.assertEqual(self.run_exec(label), (0, "", ""))
                self.assertEqual(launch.call_args.args[:2], (program, [program, *self.launch_arguments(tool, ["argument with spaces"])]))

    def test_exec_skips_nix_shell_wrappers_before_the_real_program(self) -> None:
        for label, tool in (("claude", "claude"), ("codex2", "codex")):
            wrapper = Path(fixtures.installed_program(self.root / "wrappers", tool))
            _ = wrapper.write_text('#!/bin/sh\nexec python3 /fixture/nix_env.py exec "$@"\n')
            program = fixtures.installed_program(self.root / "real", tool)
            shell = {**os.environ, "PATH": os.pathsep.join((str(wrapper.parent), str(Path(program).parent))),
                     "IN_NIX_SHELL": "impure"}
            with (self.subTest(label=label),
                  patch.object(self.loader, "ensure", return_value=fixtures.FakeLoadedShell(shell, self.folder / ".envrc")) as ensure,
                  patch.object(os, "execvpe") as launch):
                self.assertEqual(self.run_exec(label), (0, "", ""))
                ensure.assert_called_once_with(self.folder, os.environ)
                self.assertEqual(launch.call_args.args[:2], (program, [program, *self.launch_arguments(tool, ["argument with spaces"])]))

    def test_configured_codex_start_disables_the_daemon(self) -> None:
        identity = staff.StaffId(str(self.launch_id))
        unit = staff.StaffRow(identity, "unit", "fixture-unit", staff.STAFF_ROOT, current_session=identity)
        configured = member_launch.ConfiguredLaunch(accounts.numbered_account_label("codex2", "codex"),
            member_launch.ModelId("gpt-test"), member_launch.Effort("high"))
        with (patch.object(member_launch, "launch_member", return_value=unit),
              patch.object(member_launch, "configured_launch", return_value=configured),
              patch.object(accounts, "resolve_program", return_value="/fixture/codex"),
              patch.object(os, "execvpe") as launch):
            self.assertEqual(self.run_exec("codex2"), (0, "", ""))
        self.assertEqual(launch.call_args.args[1], ["/fixture/codex", "--no-daemon", "--model", "gpt-test",
            "-c", 'model_reasoning_effort="high"', "argument with spaces"])

    def test_a_resume_in_its_own_pane_gives_a_codex_director_its_staff_id(self) -> None:
        identity = staff.StaffId(str(self.launch_id))
        cases: tuple[tuple[member_launch.Family, str, staff.Kind, str | None], ...] = (
            ("codex", "codex2", "producer", identity), ("codex", "codex2", "showrunner", identity),
            ("codex", "codex2", "unit", identity), ("codex", "codex2", "test_unit", identity),
            ("codex", "codex2", "worker", None), ("codex", "codex2", "test_worker", None),
            ("claude", "claude2", "unit", None))
        for tool, label, kind, expected in cases:
            member = staff.StaffRow(identity, kind, "fixture-member", staff.STAFF_ROOT, current_session=identity)
            configured = member_launch.ConfiguredLaunch(accounts.numbered_account_label(label, tool),
                member_launch.ModelId("fixture-model"), member_launch.Effort("high"))
            # The resume command removes the inherited id before it starts the agent in its own pane.
            environment = staff.child_environment({**os.environ, "STAFF_ID": "inherited"})
            self.assertNotIn("STAFF_ID", environment)
            _ = environment.pop("HERDR_AGENT_PANE", None)
            with (self.subTest(tool=tool, kind=kind), patch.object(member_launch, "launch_member", return_value=member),
                  patch.object(member_launch, "configured_launch", return_value=configured),
                  patch.object(accounts, "prepare_claude_launch", return_value=accounts.PreparedAccount({}, frozenset())),
                  patch("scripts.herdr.herdr.trust_claude_launch"),
                  redirect_stderr(io.StringIO()), patch.object(os, "execvpe") as launch):
                arguments = ["resume", identity] if tool == "codex" else ["--resume", identity]
                _ = accounts.exec_prepared_agent(tool, f"/fixture/{tool}", arguments, environment)
                started = cast(dict[str, str], launch.call_args.args[2])
                self.assertEqual((started.get("STAFF_ID"), started.get("HERDR_AGENT_PANE")),
                                 (expected, "1" if expected else None))

    def test_plain_and_prepared_codex_starts_disable_the_daemon_only_for_local_interactive_sessions(self) -> None:
        interactive: tuple[list[str], ...] = ([], ["--model", "fixture"], ["resume", str(self.launch_id)],
                                              ["resume", "--last"], ["write a test"])
        unchanged = (["--no-daemon"], ["exec", "task"], ["login"], ["mcp", "list"], ["queue"],
                     ["remote-control"], ["app-server"], ["--version"], ["--help"], ["--remote=ws://fixture"])
        with (patch.object(accounts, "resolve_program", return_value="/fixture/codex"),
              patch.object(os, "execvpe") as launch):
            for label in ("codex1", "codex2"):
                for arguments in (*interactive, *unchanged):
                    with self.subTest(label=label, arguments=arguments):
                        launch.reset_mock()
                        self.assertEqual(accounts.main(["exec", label, *arguments]), 0)
                        launch.assert_called_once()
                        expected = ["--no-daemon", *arguments] if arguments in interactive else arguments
                        self.assertEqual(launch.call_args.args[1], ["/fixture/codex", *expected])

            for arguments, expected in (([], ["--no-daemon"]), (["--no-daemon"], ["--no-daemon"]),
                                        (["resume", "--last"], ["--no-daemon", "resume", "--last"])):
                with self.subTest(prepared=arguments):
                    launch.reset_mock()
                    _ = accounts.exec_prepared_agent("codex", "/fixture/codex", arguments, dict(os.environ))
                    self.assertEqual(launch.call_args.args[1], ["/fixture/codex", *expected])

    def test_numbered_codex_uses_the_callers_override_before_loading_the_shell(self) -> None:
        default = fixtures.installed_program(self.home, "codex")
        override = fixtures.installed_program(self.root / "overrides", "custom-codex")
        caller = {"CODEX_BIN": Path(override).name, "PATH": str(Path(override).parent)}
        shell = {**os.environ, "CODEX_BIN": default, "PATH": str(Path(default).parent), "IN_NIX_SHELL": "impure"}
        for label in ("codex2", "workers"):
            with (self.subTest(label=label), patch.dict(os.environ, caller),
                  patch.object(self.loader, "ensure", return_value=fixtures.FakeLoadedShell(shell, self.folder / ".envrc")),
                  patch.object(os, "execvpe") as launch):
                self.assertEqual(self.run_exec(label), (0, "", ""))
                program, argv, environment = cast(tuple[str, list[str], dict[str, str]], launch.call_args.args)
                self.assertEqual((program, argv), (override, [override, "--no-daemon", "argument with spaces"]))
                self.assertEqual(environment["CODEX_HOME"], str(self.home / ".codex2"))
                self.assertEqual(environment["IN_NIX_SHELL"], "impure")

    def test_account_and_bare_exec_skip_launchers_and_start_the_installed_program(self) -> None:
        launchers = Path(accounts.__file__).resolve().parent / "bin"
        for arguments, tool in ((["claude1"], "claude"), (["workers"], "codex"),
                                (["--bare", "claude"], "claude"), (["--bare", "codex"], "codex")):
            program = fixtures.installed_program(self.home, tool)
            shell = {**os.environ, "PATH": str(launchers), "IN_NIX_SHELL": "impure"}
            with (self.subTest(arguments=arguments),
                  patch.object(self.loader, "ensure", return_value=fixtures.FakeLoadedShell(shell, self.folder / ".envrc")) as ensure,
                  patch.object(os, "execvpe") as launch):
                self.assertTrue(os.access(launchers / tool, os.X_OK))
                self.assertEqual(accounts.main(["exec", *arguments, "argument with spaces"]), 0)
                ensure.assert_called_once_with(self.folder, os.environ)
                launch.assert_called_once()
                self.assertEqual(launch.call_args.args[:2], (program, [program, *self.launch_arguments(tool, ["argument with spaces"])]))

    def test_bare_exec_preserves_the_callers_account_and_codex_update_arguments(self) -> None:
        account = {"CLAUDE_CONFIG_DIR": str(self.home / ".claude7"), "CLAUDE_CODE_OAUTH_TOKEN": "caller-token",
                   "CLAUDE_CODE_REMOTE_MEMORY_DIR": str(self.home / ".claude"), "CODEX_HOME": str(self.home / ".codex7")}
        shell = {**os.environ, "CLAUDE_CONFIG_DIR": "project-account", "CODEX_HOME": "project-home",
                 "CLAUDE_CODE_REMOTE_MEMORY_DIR": "project-memory", "CLAUDE_CODE_SESSION_ID": "stale-session"}
        for tool, arguments in (("claude", ["--print", "hello"]), ("codex", ["update", "--force"])):
            program = fixtures.installed_program(self.home, tool)
            with (self.subTest(tool=tool), patch.dict(os.environ, account),
                  patch.object(self.loader, "ensure", return_value=fixtures.FakeLoadedShell(shell, self.folder / ".envrc")),
                  patch.object(os, "execvpe") as launch):
                self.assertEqual(accounts.main(["exec", "--bare", tool, *arguments]), 0)
                launched, argv, environment = cast(tuple[str, list[str], dict[str, str]], launch.call_args.args)
                self.assertEqual((launched, argv), (program, [program, *self.launch_arguments(tool, arguments)]))
                self.assertEqual({key: environment[key] for key in account}, account)
                self.assertEqual(environment.get("CLAUDE_CODE_SESSION_ID"), os.environ.get("CLAUDE_CODE_SESSION_ID"))

    def test_bare_exec_rejects_a_missing_override_before_loading_the_shell(self) -> None:
        for tool in ("claude", "codex"):
            _ = fixtures.installed_program(self.home, tool)
            override = self.root / "missing"
            key = f"{tool.upper()}_BIN"
            error = io.StringIO()
            with (self.subTest(tool=tool), patch.dict(os.environ, {key: str(override)}), redirect_stderr(error),
                  patch.object(self.loader, "ensure") as ensure, patch.object(os, "execvpe") as launch):
                self.assertEqual(accounts.main(["exec", "--bare", tool]), 2)
                self.assertIn(f"{key} is not executable: {override}", error.getvalue())
                ensure.assert_not_called()
                launch.assert_not_called()

    def test_bare_exec_uses_the_callers_override_and_the_loaded_shell(self) -> None:
        for tool in ("claude", "codex"):
            default = fixtures.installed_program(self.home, tool)
            override = fixtures.installed_program(self.root / "overrides", f"custom-{tool}")
            key = f"{tool.upper()}_BIN"
            caller = {key: Path(override).name, "PATH": str(Path(override).parent)}
            shell = {**os.environ, key: default, "PATH": str(Path(default).parent), "IN_NIX_SHELL": "impure"}
            with (self.subTest(tool=tool), patch.dict(os.environ, caller),
                  patch.object(self.loader, "ensure", return_value=fixtures.FakeLoadedShell(shell, self.folder / ".envrc")) as ensure,
                  patch.object(os, "execvpe") as launch):
                self.assertEqual(accounts.main(["exec", "--bare", tool, "argument with spaces"]), 0)
                ensure.assert_called_once_with(self.folder, os.environ)
                program, argv, environment = cast(tuple[str, list[str], dict[str, str]], launch.call_args.args)
                self.assertEqual((program, argv), (override, [override, *self.launch_arguments(tool, ["argument with spaces"])]))
                self.assertEqual(environment["IN_NIX_SHELL"], "impure")

    def test_bare_claude_resume_on_a_terminal_starts_claude_directly(self) -> None:
        program = fixtures.installed_program(self.home, "claude")
        with (patch.object(sys.stdin, "isatty", return_value=True),
              patch.dict(os.environ, {"SHOWRUNNER_UNIT": "fixture"}),
              patch.object(os, "execvpe") as launch):
            self.assertEqual(accounts.main(["exec", "--bare", "claude", "--resume", "x"]), 0)
        launched, argv, environment = cast(tuple[str, list[str], dict[str, str]], launch.call_args.args)
        self.assertEqual((launched, argv), (program, [program, "--resume", "x"]))
        self.assertNotIn("CLAUDE_CONFIG_DIR", environment)
        self.assertNotIn(PROBE_ENV, environment)
        self.assertEqual(environment["SHOWRUNNER_UNIT"], "fixture")

    def test_bare_claude_passes_model_options_and_the_argument_separator_unchanged(self) -> None:
        program = fixtures.installed_program(self.home, "claude")
        for arguments in (["--model"], ["--model", "sonnet"], ["--", "--model"]):
            with (self.subTest(arguments=arguments),
                  patch.object(models_registry, "claude_model", return_value="changed"),
                  patch.object(os, "execvpe") as launch):
                self.assertEqual(accounts.main(["exec", "--bare", "claude", *arguments]), 0)
                self.assertEqual(launch.call_args.args[:2], (program, [program, *self.launch_arguments("claude", arguments)]))

    def test_bare_exec_rejects_probe_and_account_labels(self) -> None:
        for arguments, message in ((["--probe", "claude"], "--bare cannot be used with --probe"),
                                   (["claude1"], "--bare requires claude or codex without an account label")):
            error = io.StringIO()
            with (self.subTest(arguments=arguments), redirect_stderr(error),
                  patch.object(self.loader, "ensure") as ensure, patch.object(os, "execvpe") as launch):
                self.assertEqual(accounts.main(["exec", "--bare", *arguments]), 2)
                self.assertEqual(error.getvalue(), f"accounts: {message}\n")
                ensure.assert_not_called()
                launch.assert_not_called()

    def test_wrapper_path_falls_back_to_installed_program_and_refuses_wrapper_only(self) -> None:
        wrapper = Path(fixtures.installed_program(self.root / "wrappers", "claude"))
        _ = wrapper.write_text('#!/bin/sh\nexec python3 -m lib.nix_env exec "$@"\n')
        program = Path(fixtures.installed_program(self.home, "claude"))
        shell = {**os.environ, "PATH": str(wrapper.parent)}
        with (patch.object(self.loader, "ensure", return_value=fixtures.FakeNoEnvrc(shell)),
              patch.object(os, "execvpe") as launch):
            self.assertEqual(self.run_exec("claude"), (0, "", ""))
            self.assertEqual(launch.call_args.args[0], str(program))
            launch.reset_mock()
            _ = program.write_text(wrapper.read_text())
            code, output, error = self.run_exec("claude")
            self.assertEqual((code, output), (2, ""))
            self.assertIn("claude program not found", error)
            launch.assert_not_called()


class LaunchAccountTests(unittest.TestCase):
    def test_tool_choices_and_annotations_do_not_turn_status_rendering_into_a_launcher(self) -> None:
        source = '''\
def status(tool: Literal["claude", "codex"]):
    parser.add_argument("tool", choices=("claude", "codex"))
    for tool in ("claude", "codex"):
        selected = accounts.group_label(groups, "units")
    return selected
'''
        self.assertEqual(launch_account_violations(source, "fixture.py"), [])

    def test_selecting_a_role_or_picking_an_account_in_a_launcher_is_rejected(self) -> None:
        for selection in ('accounts.role_account("unit")', 'accounts.pick("claude", now)'):
            for arguments in ('"--resume", "session"', '"-p", "prompt"', '"prompt"', 'prompt'):
                source = f'''\
def launch():
    selected = {selection}
    env = {{}}
    env["CLAUDE_CONFIG_DIR"] = str(selected.dir)
    subprocess.run(["claude", {arguments}], env=env)
'''
                with self.subTest(selection=selection, arguments=arguments):
                    problems = launch_account_violations(source, "fixture.py")
                    self.assertTrue(any("selects with" in problem for problem in problems), problems)

    def test_native_herdr_launches_reject_independent_account_selection(self) -> None:
        source = '''
def launch():
    selected = accounts.role_account("unit")
    herdr.open_tab("unit", "production", "unit", cwd, named_account_environment(selected.dir))
    herdr.start_agent("unit", pane, kind="claude", agent="unit", agent_arguments=[])
'''
        problems = launch_account_violations(source, "fixture.py")
        self.assertTrue(any("selects with" in problem for problem in problems), problems)
        resolved = source.replace('accounts.role_account("unit")',
                                  'accounts.account_for_group_launch("unit", resume=False)')
        self.assertEqual(launch_account_violations(resolved, "fixture.py"), [])

    def test_rendering_a_resolved_account_or_a_recorded_target_is_allowed(self) -> None:
        for setup, render in ((
                'selected = accounts.account_for_group_launch("unit", resume=True)',
                'accounts.prepared_account(selected.label, resume=True)'), (
                'target = record["target"]', 'accounts.prepared_account(target, resume=True)')):
            for arguments in ('"--resume", "session"', '"-p", "prompt"', '"prompt"', 'prompt'):
                source = f'''\
def launch(record: SessionShutdown):
    {setup}
    prepared = {render}
    subprocess.run(["claude", {arguments}], env=prepared.variables)
'''
                with self.subTest(setup=setup, arguments=arguments):
                    self.assertEqual(launch_account_violations(source, "fixture.py"), [])

    def test_hardcoded_launch_directory_is_rejected_even_without_a_picker(self) -> None:
        for environment in ('env = {}; env["CLAUDE_CONFIG_DIR"] = "/somewhere/.claude3"',
                            'env = {"CLAUDE_CONFIG_DIR": directory}'):
            source = f'''\
def launch():
    {environment}
    subprocess.run(["claude", "--resume", "session"], env=env)
'''
            with self.subTest(environment=environment):
                self.assertTrue(any("CLAUDE_CONFIG_DIR" in problem for problem in launch_account_violations(source, "fixture.py")))

    def test_preparing_an_arbitrary_supplied_label_does_not_count_as_resolving_a_launch_account(self) -> None:
        source = '''\
def launch(label: str):
    prepared = accounts.prepared_account(label, resume=False)
    subprocess.run(["claude"], env=prepared.variables)
'''
        self.assertTrue(any("without a resolver or record" in problem
                            for problem in launch_account_violations(source, "fixture.py")))

    def test_selection_at_module_scope_is_checked_as_a_launch_decision(self) -> None:
        source = '''\
selected = accounts.role_account("unit")
subprocess.run(["claude", "--resume", "session"], env={"CLAUDE_CONFIG_DIR": str(selected.dir)})
'''
        self.assertTrue(any("selects with role_account" in problem
                            for problem in launch_account_violations(source, "fixture.py")))

    def test_recorded_resume_exception_does_not_allow_selecting_a_groups_launch_account(self) -> None:
        source = '''\
def session_launch(identity: str):
    selected = accounts.role_account("unit")
    return selected
'''
        self.assertTrue(any("selects with role_account" in problem
                            for problem in launch_account_violations(source, "agents/restart.py")))

    def test_shell_launches_without_any_account_selection_are_rejected(self) -> None:
        for path, source in (
                ("fixtures/unresolved-launch.sh", 'claude --print --dangerously-skip-permissions -- "$prompt" > "$log" 2>&1'),
                ("fixtures/window-launch.sh", 'exec env -u CLAUDE_CODE_MESSAGING_SOCKET \\\n    claude -n "$session_name" --permission-mode auto /fixture\n'
                 + 'open_window claude -n "$session_name" /fixture'),
                ("fixtures/background.sh", '"${CLAUDE_BIN}" "${launch_args[@]}"')):
            with self.subTest(path=path):
                self.assertTrue(any("no resolved account" in problem
                                    for problem in shell_launch_account_violations(source, path)))

    def test_embedded_python_binary_lookup_does_not_count_as_a_shell_launch(self) -> None:
        source = '''\
claude = os.environ.get("CLAUDE_BIN") or str(Path.home() / ".local/bin/claude")
subprocess.run([claude, "agents", "--json"], capture_output=True, text=True)
'''
        self.assertEqual(shell_launch_account_violations(source, "direct/assign_claude.py"), [])


if __name__ == "__main__":
    _ = unittest.main()
