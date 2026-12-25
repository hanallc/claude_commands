"""Check executable launch sites without running any launcher.

Python argv assignments are followed within each function. Shell launch lines
are scanned after comments are removed. A script must load nix_env or delegate
to the guarded herdr launch function. Top-level same-module guard functions
call nix_env.ensure (including a dynamically imported loader) or another guard
by bare name; nested functions and methods do not establish module guards.
"""
from __future__ import annotations

import ast
from dataclasses import dataclass
from pathlib import Path
import re
import tempfile
import unittest

from scripts.lib.ast_walk import append_children, walk_nodes
from scripts.lib.code_kind import is_test_code
from scripts.lib.source_scan_test_support import module_nodes


@dataclass(frozen=True)
class UnguardedLaunch:
    path: str
    line: int


PROCESS_CALLS = {"Popen", "run", "call", "check_call", "check_output", "execvp", "execvpe", "execv", "execve", "execl", "execlp", "system"}
NO_ARGV_REFERENCES: frozenset[str] = frozenset()
PYTHON_START_WORDS = re.compile(r"""(?:claude|codex)/*["']""")
NON_START_COMMANDS = {"agents", "logs", "queue", "stop", "auth", "login", "--version", "--help"}
_BARE_START = re.compile(r"\bexec\s+--bare\s+(?:claude|codex)\b")
_SHELL_LOOKUP = re.compile(r"""\b(?:command\s+-v|which)\s+(['"]?)(?:claude|codex)\1(?=[\s;)&|`]|$)""")


def argv_strings(node: ast.AST, assignments: dict[str, ast.AST], visited: frozenset[str] = NO_ARGV_REFERENCES) -> list[str]:
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return [node.value]
    if isinstance(node, ast.Name) and node.id in assignments and node.id not in visited:
        return argv_strings(assignments[node.id], assignments, visited | {node.id})
    if isinstance(node, (ast.List, ast.Tuple)):
        return [word for item in node.elts for word in argv_strings(item, assignments, visited)]
    if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Add):
        return argv_strings(node.left, assignments, visited) + argv_strings(node.right, assignments, visited)
    if isinstance(node, ast.Call):
        return [word for item in node.args for word in argv_strings(item, assignments, visited)]
    return []


def scope_nodes(scope: ast.Module | ast.FunctionDef | ast.AsyncFunctionDef) -> list[ast.AST]:
    nodes: list[ast.AST] = []
    pending: list[ast.AST] = [scope]
    while pending:
        node = pending.pop()
        if node is not scope and isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            continue
        nodes.append(node)
        append_children(node, pending)
    return nodes


def calls_guard(nodes: list[ast.AST], guards: set[str]) -> bool:
    return any(isinstance(node, ast.Call) and isinstance(node.func, ast.Name)
               and node.func.id in guards for node in nodes)


def module_guard_functions(functions: dict[str, list[ast.AST]]) -> set[str]:
    guards: set[str] = set()
    for name, nodes in functions.items():
        if not any(isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)
                   and node.func.attr == "ensure" for node in nodes):
            continue
        loaders = {"nix_env"}
        for node in nodes:
            if isinstance(node, ast.Assign):
                targets = [target.id for target in node.targets if isinstance(target, ast.Name)]
                value = node.value
            elif isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name) and node.value is not None:
                targets = [node.target.id]
                value = node.value
            else:
                continue
            if any(isinstance(part, ast.Call) and isinstance(part.func, ast.Name)
                   and part.func.id == "import_module" and part.args
                   and isinstance(part.args[0], ast.Constant) and isinstance(part.args[0].value, str)
                   and part.args[0].value.endswith("nix_env") for part in walk_nodes(value)):
                loaders.update(targets)
        if any(isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)
               and isinstance(node.func.value, ast.Name) and node.func.value.id in loaders
               and node.func.attr == "ensure" for node in nodes):
            guards.add(name)
    while guards:
        discovered = {name for name, nodes in functions.items() if calls_guard(nodes, guards)}
        if discovered <= guards:
            return guards
        guards.update(discovered)
    return guards


def python_launches(path: Path, source: str, relative: str, tree: ast.Module | None = None) -> list[UnguardedLaunch]:
    tree = ast.parse(source, filename=str(path)) if tree is None else tree
    top_level = {node: scope_nodes(node) for node in tree.body
                 if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))}
    guards = module_guard_functions({node.name: nodes for node, nodes in top_level.items()})
    found: list[UnguardedLaunch] = []
    scopes: list[ast.Module | ast.FunctionDef | ast.AsyncFunctionDef] = [tree]
    scopes.extend(node for node in module_nodes(tree) if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)))
    for scope in scopes:
        nodes = top_level[scope] if scope in top_level else scope_nodes(scope)
        assignments: dict[str, ast.AST] = {target.id: node.value for node in nodes if isinstance(node, ast.Assign)
                       for target in node.targets if isinstance(target, ast.Name)}
        guarded = any(isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)
                      and isinstance(node.func.value, ast.Name) and node.func.value.id == "nix_env"
                      and node.func.attr == "ensure" for node in nodes)
        guarded = guarded or any(isinstance(node, ast.Constant) and isinstance(node.value, str)
                                 and "nix_env.py" in node.value for node in nodes)
        guarded = guarded or calls_guard(nodes, guards)
        guarded = guarded or (scope in top_level and scope.name in guards)
        for node in nodes:
            if not isinstance(node, ast.Call):
                continue
            if relative != "lib/agent_program.py" and _agent_lookup(node):
                found.append(UnguardedLaunch(relative, node.lineno))
                continue
            name = node.func.attr if isinstance(node.func, ast.Attribute) else node.func.id if isinstance(node.func, ast.Name) else ""
            if name == "start_agent" and any(keyword.arg == "kind" and isinstance(keyword.value, ast.Constant)
                                              and keyword.value.value in {"claude", "codex"} for keyword in node.keywords):
                if not guarded:
                    found.append(UnguardedLaunch(relative, node.lineno))
                continue
            if name not in PROCESS_CALLS or not node.args:
                continue
            words = argv_strings(node.args[1] if name.startswith("execv") and len(node.args) > 1 else node.args[0], assignments)
            if relative != "lib/agent_program.py" and _process_lookup(words):
                found.append(UnguardedLaunch(relative, node.lineno))
                continue
            agents = [index for index, word in enumerate(words) if ("claude" in word or "codex" in word)
                      and Path(word).name in {"claude", "codex"}]
            starts = any(index + 1 >= len(words) or words[index + 1] not in NON_START_COMMANDS for index in agents)
            starts = starts or ("agent" in words and "start" in words)
            if starts and not guarded:
                found.append(UnguardedLaunch(relative, node.lineno))
    return list(dict.fromkeys(found))


def _agent_lookup(node: ast.Call) -> bool:
    if not (isinstance(node.func, ast.Attribute) and node.func.attr == "which"
            and isinstance(node.func.value, ast.Name) and node.func.value.id == "shutil"):
        return False
    program = node.args[0] if node.args else next((item.value for item in node.keywords if item.arg == "cmd"), None)
    return isinstance(program, ast.Constant) and program.value in ("claude", "codex")


def _process_lookup(words: list[str]) -> bool:
    return (words[:2] in (["which", "claude"], ["which", "codex"])
            or any(_SHELL_LOOKUP.search(word) for word in words))


def shell_launches(source: str, relative: str) -> list[UnguardedLaunch]:
    guarded = "nix_env.py" in source or "nix_env.ensure(" in source
    found: list[UnguardedLaunch] = []
    for number, line in enumerate(source.splitlines(), 1):
        code = line.lstrip()
        if not code or code.startswith("#"):
            continue
        if _SHELL_LOOKUP.search(code):
            found.append(UnguardedLaunch(relative, number))
            continue
        if _BARE_START.search(code):
            if "accounts.py" not in code:
                found.append(UnguardedLaunch(relative, number))
            continue
        starts = bool(re.search(r"\bexec\s+(?:claude|codex)\b|\bclaude\s+(?:-p\b|--print\b|--bg\b)|\bcodex\s+exec\b|\bherdr\b.*\bagent\s+start\b", code))
        if starts and not guarded:
            found.append(UnguardedLaunch(relative, number))
    return found


def unguarded_launches(scripts: Path) -> list[UnguardedLaunch]:
    found: list[UnguardedLaunch] = []
    for path in sorted(scripts.rglob("*")):
        if path.is_file() and scans_launches(path):
            found.extend(file_launches(path, path.relative_to(scripts).as_posix(), path.read_text(encoding="utf-8")))
    return found


def scans_launches(path: Path) -> bool:
    """Select the Python and shell files that are not test code."""
    return (path.suffix in {".py", ".sh"} or path.name in {"claude", "codex"}) and not is_test_code(path)


def file_launches(path: Path, relative: str, source: str, tree: ast.Module | None = None) -> list[UnguardedLaunch]:
    """Give the unguarded launches of one file; tree is the parse of source when the caller has one."""
    if path.suffix == ".sh" or path.name in {"claude", "codex"}:
        return shell_launches(source, relative)
    # A Python start needs a literal that ends in claude or codex, or the words agent and start.
    if PYTHON_START_WORDS.search(source) or ("agent" in source and "start" in source):
        return python_launches(path, source, relative, tree)
    return []


class ClaudeLaunchScanTests(unittest.TestCase):
    def test_guard_in_another_function_does_not_cover_an_unguarded_start(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            source = ('import nix_env, subprocess\n'
                      'def guarded(cwd):\n'
                      '    result = nix_env.ensure(cwd)\n'
                      '    subprocess.Popen(["claude", "--print"], env=result.env)\n'
                      'def unguarded():\n'
                      '    subprocess.Popen(["codex", "exec", "prompt"])\n'
                      'def restore():\n'
                      '    herdr.start_agent("session", "pane", kind="codex")\n')
            _ = (root / "mixed.py").write_text(source)
            self.assertEqual(unguarded_launches(root), [UnguardedLaunch("mixed.py", 6), UnguardedLaunch("mixed.py", 8)])

    def test_planted_python_shell_and_herdr_starts_fail_the_scan(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            cases = {"print.py": 'import subprocess\nsubprocess.run(["claude", "--print", "prompt"])\n',
                     "codex.py": 'import subprocess\ndef start():\n    argv = ["codex", "exec", "prompt"]\n    subprocess.Popen(argv)\n',
                     "exec.py": 'import os\nos.execvpe("claude", ["claude", "-p", "prompt"], {})\n',
                     "launch.sh": '#!/bin/sh\nexec claude --bg prompt\n',
                     "herdr.py": 'import subprocess\nsubprocess.run(["herdr", "agent", "start", "worker", "--kind", "claude"])\n',
                     "env.py": 'import subprocess\nsubprocess.run(["env", "-u", "--package", "claude", "--print", "prompt"])\n'}
            for name, source in cases.items():
                _ = (root / name).write_text(source)
            for name in ("test_launch.py", "fake_launch.py", "launch_test_support.py"):
                _ = (root / name).write_text(cases["print.py"])
            self.assertEqual({item.path for item in unguarded_launches(root)}, set(cases))

    def test_same_module_ensure_guard_covers_its_caller(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            source = ('import nix_env, subprocess\n'
                      'def start():\n'
                      '    prepare_shell(".")\n'
                      '    subprocess.Popen(["claude", "--print"])\n'
                      'def prepare_shell(cwd):\n'
                      '    return nix_env.ensure(cwd)\n')
            _ = (root / "launch.py").write_text(source)
            self.assertEqual(unguarded_launches(root), [])

    def test_dynamic_import_guard_and_indirect_caller_cover_starts(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            source = ('from importlib import import_module\n'
                      'from typing import cast\n'
                      'import subprocess\n'
                      'def start():\n'
                      '    prepare_shell(".")\n'
                      '    subprocess.Popen(["claude", "--print"])\n'
                      'def prepare_shell(cwd):\n'
                      '    return launch_shell_environment(cwd)\n'
                      'def direct_start():\n'
                      '    launch_shell_environment(".")\n'
                      '    subprocess.Popen(["codex", "exec"])\n'
                      'def launch_shell_environment(cwd):\n'
                      '    loader = cast(X, cast(object, import_module("scripts.lib.nix_env")))\n'
                      '    return loader.ensure(cwd)\n')
            _ = (root / "launch.py").write_text(source)
            self.assertEqual(unguarded_launches(root), [])

    def test_import_without_ensure_does_not_establish_a_guard(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            for load in ('import nix_env', 'loader = cast(X, import_module("scripts.lib.nix_env"))'):
                with self.subTest(load=load):
                    source = ('def prepare_shell(cwd):\n'
                              f'    {load}\n'
                              'def start():\n'
                              '    prepare_shell(".")\n'
                              '    subprocess.Popen(["claude", "--print"])\n')
                    _ = (root / "launch.py").write_text(source)
                    self.assertEqual(unguarded_launches(root), [UnguardedLaunch("launch.py", 5)])

    def test_other_module_attribute_call_does_not_establish_a_guard(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            source = ('def launch_shell_environment(cwd):\n'
                      '    return nix_env.ensure(cwd)\n'
                      'def start():\n'
                      '    other.launch_shell_environment(".")\n'
                      '    subprocess.Popen(["codex", "exec"])\n')
            _ = (root / "launch.py").write_text(source)
            self.assertEqual(unguarded_launches(root), [UnguardedLaunch("launch.py", 5)])

    def test_accounts_has_no_unguarded_start_exemption(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            (root / "accounts").mkdir()
            source = 'import nix_env, subprocess\nsubprocess.Popen(["codex", "exec", "prompt"])\n'
            _ = (root / "accounts/accounts.py").write_text(source)
            _ = (root / "accounts/other.py").write_text(source)
            self.assertEqual(unguarded_launches(root), [UnguardedLaunch("accounts/accounts.py", 2),
                                                       UnguardedLaunch("accounts/other.py", 2)])

    def test_nested_functions_and_methods_do_not_establish_module_guards(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            for definition in ('def container():\n    def prepare_shell(cwd):\n        nix_env.ensure(cwd)\n',
                               'class Shell:\n    def prepare_shell(self, cwd):\n        nix_env.ensure(cwd)\n',
                               'def prepare_shell(cwd):\n    def unused():\n        nix_env.ensure(cwd)\n',
                               'def prepare_shell(cwd):\n    class Unused:\n        value = nix_env.ensure(cwd)\n'):
                with self.subTest(definition=definition):
                    source = definition + ('def start():\n'
                                           '    prepare_shell(".")\n'
                                           '    subprocess.Popen(["claude", "--print"])\n')
                    _ = (root / "launch.py").write_text(source)
                    self.assertEqual(unguarded_launches(root), [UnguardedLaunch("launch.py", 6)])

    def test_guard_cycle_without_ensure_does_not_cover_a_start(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            source = ('def first(cwd):\n'
                      '    second(cwd)\n'
                      'def second(cwd):\n'
                      '    first(cwd)\n'
                      'def start():\n'
                      '    first(".")\n'
                      '    subprocess.Popen(["codex", "exec"])\n')
            _ = (root / "launch.py").write_text(source)
            self.assertEqual(unguarded_launches(root), [UnguardedLaunch("launch.py", 7)])

    def test_guarded_script_and_non_launch_queries_are_accepted(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            _ = (root / "guard.sh").write_text('exec python3 nix_env.py exec /absolute/claude --print prompt\n')
            _ = (root / "guard_claude.sh").write_text('exec python3 nix_env.py exec-claude /absolute/claude --print prompt\n')
            _ = (root / "claude").write_text('#!/bin/sh\nexec py accounts.py exec --bare claude "$@"\n')
            _ = (root / "query.py").write_text('import subprocess\nsubprocess.run(["claude", "agents", "--json"])\n')
            _ = (root / "package.py").write_text('import subprocess\nsubprocess.run(["mac_queue_run.py", "--package=claude", "--", "zsh"])\n')
            self.assertEqual(unguarded_launches(root), [])

    def test_executable_lookup_requires_the_shared_resolver(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            shell = ('#!/bin/sh\n# command -v codex\n'
                     'claude=$(command -v "claude")\ncodex=$(which codex)\ncommand -v git\n'
                     'exec py nix_env.py exec "$claude"\n')
            python = ('import shutil, subprocess\nclaude = shutil.which("claude")\n'
                      'codex = shutil.which(cmd="codex")\nshutil.which("git")\n'
                      'subprocess.run(["which", "codex"])\n'
                      'subprocess.run("command -v claude", shell=True)\n')
            _ = (root / "lookup.sh").write_text(shell)
            _ = (root / "lookup.py").write_text(python)
            (root / "lib").mkdir()
            _ = (root / "lib/agent_program.py").write_text(python.split("subprocess.run(", 1)[0])
            self.assertCountEqual(unguarded_launches(root), [UnguardedLaunch("lookup.py", 2),
                UnguardedLaunch("lookup.py", 3), UnguardedLaunch("lookup.py", 5), UnguardedLaunch("lookup.py", 6),
                UnguardedLaunch("lookup.sh", 3), UnguardedLaunch("lookup.sh", 4)])
