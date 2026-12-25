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
import tomllib
import unittest
from contextlib import chdir, nullcontext, redirect_stderr, redirect_stdout
from dataclasses import replace
from pathlib import Path
from collections.abc import Callable, Mapping
from typing import TextIO, cast, override
from unittest.mock import Mock, patch
from uuid import UUID, uuid4

from scripts.accounts import accounts, moves, role_map
from scripts.agents import clone_session, member_launch, pane_record, producer_creation, producer_lifecycle, remote, stop_resume
from scripts.astra import astra_work
from scripts.direct import claude_worker
from scripts.herdr import pane_reader, herdr, pane_launch
from scripts.herdr.missing_binary import MISSING_HERDR_BIN
from scripts.hooks import codex_hooks
from scripts.lib import agent_program, models_registry, nix_env, relaunch, session_folder
from scripts.lib.source_scan_test_support import selected_nodes
from scripts.lib.test_hang_guard import TEST_HANG_GUARD_SECS
from scripts.production import document_job, staff, worker_admission
from scripts.whoami import note_file


_CODEX_FLAG = re.compile(r"--(?:sandbox|ask-for-approval|approval-policy|no-daemon|ephemeral)\b"
                        + r"|\b(?:model_reasoning_effort|service_tier|projects)=")
_SHELL_TOKEN = re.compile(
    r"""(?P<space>[^\S\n]+)|(?P<arithmetic>\$?\(\()|(?P<boundary>[;&|()\n])"""
    + r"""|(?P<redirect>[0-9]*(?P<operator><<-|<<<|<<|>>|<>|>&|<&|>\||[<>]))"""
    + r"""|(?P<single>'[^']*')|(?P<double>"(?:\\[\s\S]|[^"\\])*")|(?P<backtick>`(?:\\[\s\S]|[^`\\])*`)"""
    + r"""|(?P<escape>\\[\s\S])|(?P<bare>(?:[^\s'"`\\;&|()<>$]|\$(?!\(\())+)|(?P<other>.)""")
_SHELL_SUBSTITUTION = re.compile(r"""\\.|\$\(([^()]*)\)|`([^`]*)`""")
_SHELL_INTERPRETERS = frozenset({"sh", "bash", "dash", "zsh", "ksh"})
_SHELL_PREFIXES = frozenset({"exec", "env", "command", "which", "time", "nohup", "local", "export"})
_SHELL_COMMAND_START = frozenset({"if", "elif", "then", "else", "while", "until", "do", "!"})
_SHELL_DEPTH_LIMIT = 6
_PROGRAM_LOOKUPS = frozenset({"which", "executable", "resolve_program", "_launch_program"})
# Each entry gives the input kind, its positional index, and its keyword names.
_PROCESS_CALLS = {
    **{f"os.{family}{suffix}": (kind, index, ("path", "file"))
       for family, index in (("exec", 0), ("spawn", 1))
       for kind, suffixes in (("exec_args", ("l", "lp")), ("exec_env", ("le", "lpe")),
                              ("exec_vector", ("v", "ve", "vp", "vpe")))
       for suffix in suffixes},
    **dict.fromkeys((f"subprocess.{name}" for name in ("Popen", "run", "call", "check_call", "check_output")),
                    ("vector", 0, ("args",))),
    "os.posix_spawn": ("exec_vector", 0, ("path",)),
    "os.posix_spawnp": ("exec_vector", 0, ("path",)),
    "asyncio.create_subprocess_exec": ("exec_args", 0, ("program",)),
    "pty.spawn": ("vector", 0, ("argv",)),
    "subprocess.getoutput": ("shell", 0, ("cmd",)),
    "subprocess.getstatusoutput": ("shell", 0, ("cmd",)),
    "os.system": ("shell", 0, ("command",)),
    "os.popen": ("shell", 0, ("cmd",)),
    "asyncio.create_subprocess_shell": ("shell", 0, ("cmd",)),
}

# Allow only the stated source lines outside the launch builder.
_NON_LAUNCH_LINES = {
    "scripts/accounts/accounts.py": {  # Maintenance and native launch handoffs.
        ('_update_codex', 'program = resolve_program("codex", environment=environment)'),
        ('_exec_codex_account', 'program = _launch_program("codex", os.environ, override=override) if override else ""'),
        ('_exec_codex_account', 'return _exec_agent("codex", program or _launch_program("codex", environment), arguments, models_registry.agent_environment(environment))'),
    },
    "scripts/accounts/new_account.py": {  # Account sign-in.
        ('login_command', 'return ["env", f"CODEX_HOME={directory}", "codex", "login"]'),
    },
    "scripts/agents/agent_exec.sh": {  # Family case label.
        ('agents_exec_main', 'codex)'),
    },
    "scripts/agents/default_models.sh": {  # Display labels.
        ('usage', '[[ "$switched" == "codex" ]] && ex_other="claude" || ex_other="codex"'),
        ('usage', '[[ "$family" == "codex" ]] && ex_other="claude" || ex_other="codex"'),
    },
    "scripts/agents/member_launch.py": {  # The Codex command builder and its shell handoff.
        ('codex_command', 'effort = ["-c", f"model_reasoning_effort={json.dumps(settings.effort)}"] if settings.effort else []'),
        ('codex_command', 'tier = ["-c", f"service_tier={json.dumps(settings.service_tier)}"] if settings.service_tier else []'),
        ('codex_command', 'options[:0] = ["--model", settings.model, "--sandbox", sandbox, "--ask-for-approval", "never",'),
        ('codex_command', 'options[:0] = models_registry.codex_model_arguments(settings)'),
        ('codex_command', 'options = ["exec", *options, "--ephemeral", "--sandbox", sandbox, "-C", working_dir, "-o", output, "-"]'),
        ('main', 'program = program or resolve_program("codex")'),
    },
    "scripts/agents/models_config.sh": {  # Model options and registry lookup.
        ('_agents_set_service_tier', 'tasks="$(_models_cli_rows codex --keys-only)" || return 1'),
        ('agents_codex_args', 'agents_codex_args() {'),
        ('agents_codex_args', 'printf \' %s %s\' \'-c\' "model_reasoning_effort=\\"$AGENT_EFFORT\\""'),
        ('agents_codex_args', 'printf \' %s %s\' \'-c\' "service_tier=\\"$AGENT_SERVICE_TIER\\""'),
    },
    "scripts/agents/restart.py": {  # Builder handoff to Herdr.
        ('session_launch', 'return "codex", command.environment, command.arguments'),
    },
    "scripts/build_hold/cargo": {  # Process family case label.
        ('agent_caller', 'claude|codex|codex-*) return 1 ;;'),
    },
    "scripts/build_queue/memory_feed.py": {  # Process classification.
        ('reading', 'group = "Codex servers" if program in ("codex", "codex-real") else "unowned processes"'),
    },
    "scripts/build_targets/working_set.py": {  # Build category.
        ('', 'Category("Codex", ("codex", "codex-*")),'),
    },
    "scripts/cli_agent/cli_agent.sh": {  # Family case label.
        ('cli_agent_run', 'codex)'),
    },
    "scripts/herdr/worker_panes.py": {  # Saved launch policy.
        ('_live_policy', 'required = ("--model", "--sandbox", "--ask-for-approval") if policy.settings.kind == "codex" else ("--model", "--permission-mode")'),
        ('_live_policy', 'same_permissions = (["--sandbox", policy.sandbox] in pairs and ["--ask-for-approval", "never"] in pairs'),
    },
    "scripts/hooks/codex_hooks.py": {  # Hook app server.
        ('_command_binary', 'return resolve_program("codex", override=os.path.abspath(configured) if configured else "")'),
    },
    "scripts/lib/agent_program.py": {  # App server argument parser.
        ('codex_thread_host', '"-p", "--profile", "-s", "--sandbox", "-a", "--ask-for-approval",'),
    },
    "scripts/lib/models_registry.py": {  # Builder options and argument parser.
        ('codex_model_arguments', 'arguments.extend(("-c", f"model_reasoning_effort={json.dumps(settings.effort)}"))'),
        ('codex_model_arguments', 'arguments.extend(("-c", f"service_tier={json.dumps(settings.service_tier)}"))'),
        ('main', '_ = parser.add_argument("--family", choices=("codex", "claude"))'),
    },
    "scripts/production/unit_lookup.py": {  # Process lookup.
        ('_unproved_pane', 'agent = next((process for process in processes if process.command in ("codex", "node", "nodejs", "claude")), None)'),
    },
    "scripts/shot_report/shot_report.py": {  # Report sources.
        ('_host_coverage', 'else frozenset(("codex", "timings")))'),
        ('_scan_locked', 'mac_sources = MEASURED_SOURCES if mac_result.claude_included else frozenset(("codex", "timings"))'),
        ('_mac_evidence', 'if not parts or parts[0] not in ("codex", "claude", "timings") or ".." in parts or key in announced:'),
        ('report', '("codex", "Codex transcripts"),'),
        ('scan', 'mac_sources = MEASURED_SOURCES if mac_result.claude_included else frozenset(("codex", "timings"))'),
    },
    "scripts/usage/collect.py": {  # Report sources.
        ('collect_local', '("claude", claude, claude_state), ("codex", codex, codex_state), ("history", history, history_state))'),
    },
    "scripts/whoami/agent_accounts.py": {  # Account probes.
        ('prepare_codex_home', 'executable("codex"), "app-server", "--listen", "stdio://",'),
        ('codex_live', 'executable("codex"), "app-server", "--listen", "stdio://",'),
    },
}


def _python_scopes(functions: list[ast.FunctionDef | ast.AsyncFunctionDef]) -> dict[int, str]:
    scopes: dict[int, str] = {}
    for function in sorted(functions, key=lambda node: node.lineno):
        scopes.update((line, function.name) for line in range(function.lineno, (function.end_lineno or function.lineno) + 1))
    return scopes


def _shell_scopes(lines: list[str]) -> dict[int, str]:
    scopes: dict[int, str] = {}
    function = ""
    for index, line in enumerate(lines, 1):
        if header := re.match(r"^(\w+)\(\)\s*\{", line):
            function = header[1]
        scopes[index] = function
        if line == "}":
            function = ""
    return scopes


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


def _command_text(node: ast.expr) -> str:
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return node.value
    if isinstance(node, ast.JoinedStr):
        return "".join(part.value if isinstance(part, ast.Constant) and isinstance(part.value, str)
                       else "variable" for part in node.values)
    return ""


def _argv_launch(words: list[str], depth: int = 0) -> bool:
    remaining = iter(words)
    wrapped = False
    for word in remaining:
        if re.match(r"^[a-zA-Z_]\w*=", word):
            if word.partition("=")[2].rsplit("/", 1)[-1] == "codex":
                return True
            continue
        name = word.rsplit("/", 1)[-1]
        if name in _SHELL_PREFIXES:
            wrapped = True
            continue
        if wrapped and word.startswith("-") and word != "-":
            if word in {"-u", "--unset", "-C", "--chdir", "-a"}:
                _ = next(remaining, "")
            continue
        if name == "nix":
            if not any(option == "--" for option in remaining):
                return False
            continue
        if name not in _SHELL_INTERPRETERS:
            return name == "codex"
        for option in remaining:
            if option == "--" or not option.startswith("-"):
                break
            if option in {"-O", "+O", "-o", "+o", "--rcfile", "--init-file"}:
                _ = next(remaining, "")
            elif re.fullmatch(r"-[a-zA-Z]*c[a-zA-Z]*", option):
                operand = next(remaining, "")
                return bool(operand) and (depth >= _SHELL_DEPTH_LIMIT or bool(_shell_launch_lines(operand, depth + 1)))
        return False
    return False


def _heredoc_launch_lines(body: str, depth: int) -> set[int]:
    try:
        tree = ast.parse(textwrap.dedent(body))
    except SyntaxError:
        return _shell_launch_lines(body, depth)
    return _python_launch_lines(tree, "")[0] | _shell_launch_lines(body, depth)


def _shell_arithmetic_end(source: str, cursor: int) -> int:
    parentheses = 2
    for token in _SHELL_TOKEN.finditer(source, cursor):
        if token.lastgroup == "arithmetic":
            parentheses += 2
        elif token[0] == "(":
            parentheses += 1
        elif token[0] == ")":
            parentheses -= 1
            if not parentheses:
                return token.end()
    return len(source)


def _shell_launch_lines(source: str, depth: int = 0) -> set[int]:
    """Find Codex launches in literal shell source and report their lines."""
    found: set[int] = set()
    words: list[str] = []
    word: list[str] = []
    heredocs: list[tuple[str, bool]] = []
    command_line = word_line = 0
    redirect = ""
    word_is_unquoted = True

    def finish_word() -> None:
        nonlocal word_line, command_line, redirect, word_is_unquoted
        if not word:
            return
        value = "".join(word)
        if redirect in ("<<", "<<-"):
            heredocs.append((value, redirect == "<<-"))
        elif not redirect and (words or not word_is_unquoted or value not in _SHELL_COMMAND_START):
            command_line = command_line or word_line
            words.append(value)
        word.clear()
        word_line = 0
        redirect = ""
        word_is_unquoted = True

    def finish_command() -> None:
        nonlocal command_line, redirect
        finish_word()
        if _argv_launch(words, depth):
            found.add(command_line)
        words.clear()
        command_line = 0
        redirect = ""

    cursor, line = 0, 1
    while token := _SHELL_TOKEN.match(source, cursor):
        raw = token[0]
        if raw.startswith("#") and not word:
            newline = source.find("\n", cursor)
            cursor = newline if newline >= 0 else len(source)
            continue
        token_line = line
        cursor = token.end()
        line += raw.count("\n")
        kind = token.lastgroup
        if kind == "arithmetic":
            # Read shifts as arithmetic before the redirection check.
            end = _shell_arithmetic_end(source, cursor)
            line += source.count("\n", cursor, end)
            raw = source[cursor:end]
            cursor = end
        if kind == "space":
            finish_word()
        elif kind == "redirect":
            finish_word()
            redirect = token["operator"]
        elif kind == "boundary" or (kind == "bare" and raw in ("{", "}") and not (word or words or redirect)):
            finish_command()
            if raw == "\n":
                for marker, strip_tabs in heredocs:
                    delimiter = re.compile(r"^" + (r"\t*" if strip_tabs else "") + re.escape(marker) + r"(?:\n|$)", re.M)
                    end = delimiter.search(source, cursor)
                    if end is None:
                        return found
                    if depth >= _SHELL_DEPTH_LIMIT:
                        found.add(line)
                    else:
                        found.update(line - 1 + number for number in _heredoc_launch_lines(source[cursor:end.start()], depth + 1))
                    line += source.count("\n", cursor, end.end())
                    cursor = end.end()
                heredocs.clear()
        elif raw != "\\\n":
            word_line = word_line or token_line
            word_is_unquoted &= kind == "bare"
            if kind in {"single", "double", "backtick"}:
                raw = raw[1:-1]
            if kind in {"double", "arithmetic"}:
                for match in _SHELL_SUBSTITUTION.finditer(raw):
                    nested = match[1] or match[2]
                    if nested and (depth >= _SHELL_DEPTH_LIMIT or _shell_launch_lines(nested, depth + 1)):
                        found.add(token_line + raw.count("\n", 0, match.start()))
                raw = "0" if kind == "arithmetic" else re.sub(
                    r"\\([\\$`\"\n])", lambda match: match[1].replace("\n", ""), raw)
            elif kind == "backtick" and (depth >= _SHELL_DEPTH_LIMIT or _shell_launch_lines(raw, depth + 1)):
                found.add(token_line)
            elif kind == "escape":
                raw = raw[1:]
            word.append(raw)
    finish_command()
    return found


def _import_names(nodes: list[ast.AST]) -> dict[str, str]:
    names: dict[str, str] = {}
    for node in nodes:
        if isinstance(node, ast.Import):
            names.update((alias.asname, alias.name) for alias in node.names if alias.asname)
        elif isinstance(node, ast.ImportFrom) and node.module and not node.level:
            names.update((alias.asname or alias.name, f"{node.module}.{alias.name}") for alias in node.names)
    return names


def _call_name(node: ast.expr, names: dict[str, str]) -> str:
    match node:
        case ast.Name(id=name):
            return names.get(name, name)
        case ast.Attribute(value=value, attr=attribute):
            return f"{_call_name(value, names)}.{attribute}"
        case _:
            return ""


def _process_programs(call: ast.Call, name: str, found: set[int], handled_vectors: set[ast.expr]) -> list[ast.expr]:
    invokes_shell = any(keyword.arg == "shell" and isinstance(keyword.value, ast.Constant)
                        and keyword.value.value is True for keyword in call.keywords)
    if name not in _PROCESS_CALLS and not invokes_shell:
        return []
    kind, index, keywords = _PROCESS_CALLS.get(name, ("shell", 0, ("args", "cmd", "command")))
    programs = call.args[index:index + 1] + [kw.value for kw in call.keywords if kw.arg in keywords]
    executable = next((kw.value for kw in call.keywords if kw.arg == "executable"
                       and not (isinstance(kw.value, ast.Constant) and kw.value.value is None)), None)
    if kind == "shell" or invokes_shell:
        handled_vectors.update(program for program in programs if isinstance(program, (ast.List, ast.Tuple)))
        programs = [program.elts[0] if isinstance(program, (ast.List, ast.Tuple)) and program.elts else program
                    for program in programs]
        found.update(program.lineno for program in programs if _shell_launch_lines(_command_text(program)))
        if executable is not None and name.startswith("subprocess."):
            programs.append(executable)
    elif kind == "vector" and executable is not None and name.startswith("subprocess."):
        for vector in programs:
            if isinstance(vector, (ast.List, ast.Tuple)):
                handled_vectors.add(vector)
                if _argv_launch([_command_text(executable), *(_command_text(arg) for arg in vector.elts[1:])]):
                    found.add(executable.lineno)
        programs = [executable]
    elif programs and kind.startswith("exec_"):
        program = programs[0]
        if kind == "exec_vector":
            vector = call.args[index + 1] if len(call.args) > index + 1 else None
            if vector is None:
                vector = next((kw.value for kw in call.keywords if kw.arg in {"args", "argv"}), None)
            arguments = []
            if isinstance(vector, (ast.List, ast.Tuple)):
                handled_vectors.add(vector)
                # The native call supplies the executable separately from argv[0].
                arguments = vector.elts[1:]
        else:
            start = index + (1 if name == "asyncio.create_subprocess_exec" else 2)
            arguments = call.args[start:-1] if kind == "exec_env" else call.args[start:]
        if _argv_launch([_command_text(program), *(_command_text(arg) for arg in arguments)]):
            found.add(program.lineno)
    return programs


def _function_nodes(function: ast.FunctionDef) -> list[ast.AST]:
    pending: list[ast.AST] = list(function.body)
    nodes: list[ast.AST] = []
    while pending:
        node = pending.pop()
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef, ast.Lambda)):
            continue
        nodes.append(node)
        pending.extend(ast.iter_child_nodes(node))
    return nodes


def _accounts_program_lines(tree: ast.Module) -> set[int]:
    found: set[int] = set()
    for name, names, handoffs in (
        ("_update_codex", {"program"}, {
            "subprocess.run([program, 'update', *options]", "subprocess.run([program, '--version']",
        }),
        ("_exec_codex_account", {"override", "program"}, {
            "_launch_program('codex', os.environ, override=override)",
            "return _exec_agent('codex', program or _launch_program('codex', environment), arguments, models_registry.agent_environment(environment))",
        }),
        ("_exec_bare", {"override", "program"}, {
            "_launch_program(tool, os.environ, override=override)",
            "return _exec_agent(tool, program or _launch_program(tool, environment), arguments, models_registry.agent_environment(environment))",
        }),
    ):
        definition = next((node for node in tree.body if isinstance(node, ast.FunctionDef) and node.name == name), None)
        if definition is None:
            continue
        allowed: set[ast.AST] = set()
        for node in _function_nodes(definition):
            if isinstance(node, ast.Return) and ast.unparse(node) in handoffs:
                allowed.update(ast.walk(node))
            elif isinstance(node, ast.Assign) and isinstance(node.value, ast.IfExp):
                value = node.value
                if (len(node.targets) == 1 and ast.unparse(node.targets[0]) == "program"
                        and ast.unparse(value.test) == "override" and ast.unparse(value.orelse) == "''"
                        and ast.unparse(value.body) in handoffs):
                    allowed.update(ast.walk(value))
            elif (name == "_update_codex" and isinstance(node, ast.Call) and node.args
                    and f"{ast.unparse(node.func)}({ast.unparse(node.args[0])}" in handoffs):
                allowed.update(ast.walk(node.args[0]))
        found.update(node.lineno for node in ast.walk(definition) if isinstance(node, ast.Name)
                     and isinstance(node.ctx, ast.Load) and node.id in names and node not in allowed)
    return found


def _family_data(node: ast.expr) -> bool:
    match node:
        case ast.Constant(value="claude" | "codex"):
            return True
        case ast.List(elts=items) | ast.Tuple(elts=items):
            return all(_family_data(item) for item in items)
        case _:
            return False


def _python_launch_lines(tree: ast.Module, path: str) -> tuple[set[int], dict[int, str]]:
    found = _accounts_program_lines(tree) if path == "scripts/accounts/accounts.py" else set[int]()
    builders = [node for node in tree.body if isinstance(node, ast.FunctionDef) and node.name == "codex_command"
                and path == "scripts/agents/member_launch.py"]
    builder = set(_function_nodes(builders[0])) if len(builders) == 1 else set[ast.AST]()
    functions: list[ast.FunctionDef | ast.AsyncFunctionDef] = []
    imports: list[ast.AST] = []
    assignments: list[ast.Assign] = []
    commands: list[ast.List | ast.Tuple | ast.Call] = []
    contexts: list[ast.Compare | ast.Subscript | ast.Call] = []
    for node in selected_nodes(tree, {ast.FunctionDef, ast.AsyncFunctionDef, ast.Import, ast.ImportFrom,
                                      ast.Assign, ast.List, ast.Tuple, ast.Call, ast.Compare, ast.Subscript}):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            functions.append(node)
        elif isinstance(node, (ast.Import, ast.ImportFrom)):
            imports.append(node)
        elif isinstance(node, ast.Assign):
            assignments.append(node)
        elif isinstance(node, (ast.List, ast.Tuple, ast.Call)):
            commands.append(node)
        if isinstance(node, (ast.Compare, ast.Subscript, ast.Call)):
            contexts.append(node)
    scopes = _python_scopes(functions)
    names = _import_names(imports)
    calls = {node: _call_name(node.func, names) for node in commands if isinstance(node, ast.Call)}
    handled_vectors: set[ast.expr] = set()
    process_programs = {node: _process_programs(node, name, found, handled_vectors) for node, name in calls.items()}
    data: set[ast.expr] = set()
    for node in contexts:
        if isinstance(node, ast.Compare):
            data.update(part for expression in (node.left, *node.comparators) if _family_data(expression)
                        for part in ast.walk(expression) if isinstance(part, ast.expr))
        elif isinstance(node, ast.Subscript) and _call_name(node.value, names).rsplit(".", 1)[-1] == "Literal":
            data.add(node.slice)
        elif isinstance(node, ast.Call) and calls[node] == "subprocess.CompletedProcess":
            data.update(node.args[:1])
            data.update(keyword.value for keyword in node.keywords if keyword.arg == "args")
    variables: set[tuple[str, str]] = set()
    for node in commands:
        programs: list[ast.expr] = []
        if isinstance(node, (ast.List, ast.Tuple)) and node.elts and node not in data:
            if node not in handled_vectors:
                if _argv_launch([_command_text(element) for element in node.elts]):
                    found.add(node.elts[0].lineno)
                programs.append(node.elts[0])
            found.update(element.lineno for element in node.elts if _CODEX_FLAG.search(_command_text(element)))
        if isinstance(node, ast.Call):
            name = calls[node].rsplit(".", 1)[-1]
            programs.extend(process_programs[node])
            if name in _PROGRAM_LOOKUPS:
                programs.extend(node.args[:1])
                programs.extend(kw.value for kw in node.keywords if kw.arg in {"args", "executable", "program"})
            if name == "codex_model_arguments":
                found.add(node.lineno)
            if name == "CodexCommand" and node not in builder:
                found.add(node.lineno)
        for program in programs:
            if _codex_program(program):
                found.add(program.lineno)
            elif isinstance(program, ast.Name):
                variables.add((scopes.get(program.lineno, ""), program.id))
    for node in assignments:
        if any(isinstance(target, ast.Name)
                and (scopes.get(target.lineno, ""), target.id) in variables for target in node.targets
                ) and (_codex_program(node.value) or _shell_launch_lines(_command_text(node.value))):
            found.add(node.value.lineno)
    return found, scopes


def codex_launch_files(root: Path) -> set[Path]:
    """Select tracked production scripts across the whole repository."""
    files = subprocess.check_output(["git", "ls-files", "-z"], cwd=root, timeout=TEST_HANG_GUARD_SECS)
    selected: set[Path] = set()
    for relative in filter(None, os.fsdecode(files).split("\0")):
        path = root / relative
        if (path.name.startswith("test_") or path.name.endswith("_test_support.py") or path.is_symlink()
                or not path.is_file()):
            continue
        if path.suffix not in {".py", ".sh", ".bash", ".zsh"}:
            if path.suffix or not path.stat().st_mode & 0o111:
                continue
            with path.open("rb") as script:
                if not re.match(rb"^#!.*\b(?:ba|da|z|k)?sh\b|^#!.*\bpython[0-9.]*\b", script.readline()):
                    continue
        selected.add(path)
    return selected


def codex_launch_bypasses(path: str, source: str, tree: ast.Module | None = None) -> list[str]:
    lines = source.splitlines()
    if path.endswith(".py") or (lines and re.match(r"^#!.*\bpython[0-9.]*\b", lines[0])):
        if tree is None:
            tree = ast.parse(source, filename=path)
        found, scopes = _python_launch_lines(tree, path)
    else:
        scopes = _shell_scopes(lines)
        found = _shell_launch_lines(source)
        found.update(index for index, line in enumerate(lines, 1) if not line.lstrip().startswith("#")
                     and (_CODEX_FLAG.search(line) or re.search(r"\bagents_codex_args\b", line)))
    allowed = _NON_LAUNCH_LINES.get(path, set())
    return [f"{path}:{index}: {lines[index - 1].strip()}" for index in sorted(found)
            if (scopes.get(index, ""), lines[index - 1].strip()) not in allowed]


class CodexCommandTests(unittest.TestCase):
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
            ("scripts/agents/models_config.sh", 'agents_codex_args() {\n    codex\n}', 2),
        )
        for path, source, expected_line in examples:
            with self.subTest(source=source):
                line = source.splitlines()[expected_line - 1].strip()
                self.assertEqual(codex_launch_bypasses(path, source), [f"{path}:{expected_line}: {line}"])

    def test_guard_rejects_an_accounts_resolver_and_shell_commands_in_python(self) -> None:
        examples = (
            'subprocess.run("codex resume thread", shell=True)',
            """subprocess.run(["bash", "-c", '"/opt/bin/codex" resume thread'])""",
            """subprocess.run('MODE=1 env CODEX_HOME="/home/a b" exec /opt/bin/codex resume thread', shell=True)""",
            'subprocess.run(["bash", "-c", f"nix develop {shell} -- /opt/bin/codex resume {thread}"])',
        )
        for source in examples:
            with self.subTest(source=source):
                self.assertEqual(codex_launch_bypasses("launcher.py", source), [f"launcher.py:1: {source}"])

        path = "scripts/accounts/accounts.py"
        lookup = 'program = resolve_program("codex", environment=environment)'
        start = 'subprocess.run([program, "resume", thread])'
        source = f"def _update_codex():\n    {lookup}\n    {start}\n"
        self.assertEqual(codex_launch_bypasses(path, source), [f"{path}:3: {start}"])
        self.assertEqual(codex_launch_bypasses(path, f"{lookup}\n{start}\n"), [f"{path}:1: {lookup}"])

    def test_guard_scans_a_second_builder_and_an_extensionless_launcher(self) -> None:
        for path, source, expected in (
            ("scripts/agents/member_launch.py", 'def second_builder():\n    return ["codex", "resume", thread]\n',
             'return ["codex", "resume", thread]'),
            ("scripts/accounts/bin/codex", '#!/bin/sh\nexec /opt/bin/codex resume "$thread"\n',
             'exec /opt/bin/codex resume "$thread"'),
        ):
            with self.subTest(path=path):
                self.assertEqual(codex_launch_bypasses(path, source), [f"{path}:2: {expected}"])

    def test_guard_limits_the_accounts_override_to_the_approved_handoff(self) -> None:
        path = "scripts/accounts/accounts.py"
        source = textwrap.dedent('''
            def _exec_codex_account(label, arguments):
                override = os.environ.get("CODEX_BIN", "")
                program = _launch_program("codex", os.environ, override=override) if override else ""
                environment = launch_shell_environment(Path.cwd())
                return _exec_agent("codex", program or _launch_program("codex", environment), arguments, models_registry.agent_environment(environment))
            ''').lstrip()
        self.assertEqual(codex_launch_bypasses(path, source), [])
        for start in ('subprocess.run([program, "resume", thread])', 'launch_elsewhere(override)'):
            with self.subTest(start=start):
                modified = source.replace("    return", f"    {start}\n    return")
                self.assertEqual(codex_launch_bypasses(path, modified), [f"{path}:5: {start}"])

    def test_guard_limits_construction_to_the_module_builder(self) -> None:
        path = "scripts/agents/member_launch.py"
        constructor = "return CodexCommand(program, options, env)"
        self.assertEqual(codex_launch_bypasses(path, f"def codex_command():\n    {constructor}\n"), [])
        self.assertEqual(codex_launch_bypasses(path, f"def second_builder():\n    {constructor}\n"),
                         [f"{path}:2: {constructor}"])
        qualified = "return member_launch.CodexCommand(program, options, env)"
        self.assertEqual(codex_launch_bypasses("launcher.py", f"def codex_command():\n    {qualified}\n"),
                         [f"launcher.py:2: {qualified}"])

    def test_guard_checks_shell_operators_outside_quotes(self) -> None:
        for path, source in (
            ("launcher.py", 'os.system("cd work && codex resume thread")'),
            ("launcher.py", 'subprocess.run(["bash", "-c", "cd work && codex resume thread"])'),
            ("config/post_push.sh", "cd work && codex resume thread"),
            ("scripts/mac_test/cargo_gate/gate.zsh", "cd work; codex resume thread"),
        ):
            with self.subTest(path=path, source=source):
                self.assertEqual(codex_launch_bypasses(path, source), [f"{path}:1: {source}"])
        for path, source in (
            ("launcher.sh", "printf '%s' 'cd work && codex'"),
            ("launcher.py", '''os.system("printf '%s' 'cd work && codex'")'''),
        ):
            self.assertEqual(codex_launch_bypasses(path, source), [])

    def test_guard_finds_the_reported_process_and_shell_forms(self) -> None:
        for path, source, expected_line in (
            ("launcher.py", 'subprocess.check_call("codex resume t", shell=True)', 1),
            ("launcher.py", 'if subprocess.check_output(["codex", "resume", "thread"]) == result:\n    pass', 1),
            ("launcher.sh", 'bash -c "cd work && codex resume thread"', 1),
            ("launcher.sh", 'bash -c \\\n    "cd work && codex resume thread"', 1),
            ("launcher.py", 'os.spawnlp(os.P_WAIT, "codex", "codex", "resume", "thread")', 1),
            ("launcher.py", 'asyncio.create_subprocess_shell(cmd="cd work && codex resume thread")', 1),
        ):
            with self.subTest(source=source):
                line = source.splitlines()[expected_line - 1]
                self.assertEqual(codex_launch_bypasses(path, source), [f"{path}:{expected_line}: {line}"])

    def test_guard_finds_shell_launches_after_comments_and_in_exec_arguments(self) -> None:
        for path, source, expected_line in (
            ("launcher.py", r'subprocess.run("cd work # comment\ncodex resume thread", shell=True)', 1),
            ("launcher.py", 'os.execlp("bash", "bash", "-c", "cd work && codex resume thread")', 1),
            ("launcher.py", 'os.execlp("bash", "worker", "-c", "cd work && codex resume thread")', 1),
            ("launcher.sh", "codex</dev/null", 1),
            ("launcher.sh", '# setup\nbash -c "cd work\ncodex resume thread"', 2),
        ):
            with self.subTest(source=source):
                line = source.splitlines()[expected_line - 1]
                self.assertEqual(codex_launch_bypasses(path, source), [f"{path}:{expected_line}: {line}"])

    def test_guard_keeps_shell_words_and_operators_separate(self) -> None:
        for source in ("printf '%s' ';' codex", "printf '%s' '</dev/null' codex", "echo#tag codex",
                       "printf '%s' '{' codex"):
            with self.subTest(source=source):
                self.assertEqual(codex_launch_bypasses("launcher.sh", source), [])
        for source in ("printf '%s'; codex", "2>/dev/null exec codex", "codex>/dev/null", "{ codex; }"):
            with self.subTest(source=source):
                self.assertEqual(codex_launch_bypasses("launcher.sh", source), [f"launcher.sh:1: {source}"])
        source = "cd work # comment\ncodex resume thread"
        self.assertEqual(codex_launch_bypasses("launcher.sh", source), ["launcher.sh:2: codex resume thread"])

    def test_guard_finds_launches_after_arithmetic_and_at_compound_command_starts(self) -> None:
        for source, expected_line in (
            ("((mask = 1 << 2))\ncodex resume thread", 2),
            ("mask=$((1 + (2 << 3)))\ncodex resume thread", 2),
            ("((mask = $(codex resume thread) << 2))", 1),
            ("if true; then { codex resume thread; }; fi", 1),
            ("if false; then true;\nelse { codex resume thread; }\nfi", 2),
            ("while true; do { codex resume thread; break; }; done", 1),
            ("until false; do\n! (codex resume thread)\ndone", 2),
            ('if true; then\nco"dex" resume thread\nfi', 2),
        ):
            with self.subTest(source=source):
                line = source.splitlines()[expected_line - 1]
                self.assertEqual(codex_launch_bypasses("launcher.sh", source), [f"launcher.sh:{expected_line}: {line}"])
        for source in ('((codex <<= 2))', 'printf "%s" then codex', '"then" codex'):
            with self.subTest(source=source):
                self.assertEqual(codex_launch_bypasses("launcher.sh", source), [])

    def test_guard_uses_the_subprocess_executable_with_its_arguments(self) -> None:
        for source in (
            'subprocess.run(["worker", "-c", "codex resume thread"], executable="bash")',
            'subprocess.run(args=["worker", "-c", "codex resume thread"], executable="/bin/bash")',
            'subprocess.run(["codex resume thread", "worker"], shell=True, executable="/bin/bash")',
            'subprocess.run(["bash", "-c", "codex resume thread"], executable=None)',
        ):
            with self.subTest(source=source):
                self.assertEqual(codex_launch_bypasses("launcher.py", source), [f"launcher.py:1: {source}"])
        for source in (
            'subprocess.run(["bash", "-c", "codex resume thread"], executable="/bin/echo")',
            'subprocess.run(["printf ok", "codex resume thread"], shell=True, executable="/bin/bash")',
        ):
            with self.subTest(source=source):
                self.assertEqual(codex_launch_bypasses("launcher.py", source), [])

    def test_guard_uses_the_native_executable_with_list_and_vector_arguments(self) -> None:
        for source in (
            'os.execve("bash", ["worker", "-lc", "codex resume thread"], environment)',
            'os.execv("bash", ["worker", "-c", "codex resume thread"])',
            'os.spawnlpe(os.P_WAIT, "bash", "worker", "-c", "codex resume thread", environment)',
            'os.spawnv(os.P_WAIT, "bash", ["worker", "-c", "codex resume thread"])',
            'os.posix_spawnp("bash", ["worker", "-c", "codex resume thread"], environment)',
        ):
            with self.subTest(source=source):
                self.assertEqual(codex_launch_bypasses("launcher.py", source), [f"launcher.py:1: {source}"])
        for source in (
            'os.execv("printf", ["bash", "-c", "codex resume thread"])',
            'os.execle("bash", "worker", "-c", environment)',
            'os.spawnv(os.P_WAIT, "printf", ["codex", "resume", "thread"])',
        ):
            with self.subTest(source=source):
                self.assertEqual(codex_launch_bypasses("launcher.py", source), [])

    def test_guard_checks_process_aliases_and_wrapped_interpreters(self) -> None:
        for source in (
            'from subprocess import run as launch\nlaunch(args="codex resume thread", shell=True)',
            'from asyncio import create_subprocess_shell as launch\nlaunch(cmd="codex resume thread")',
            'import os as process\nprocess.popen("cd work && codex resume thread")',
        ):
            with self.subTest(source=source):
                self.assertEqual(codex_launch_bypasses("launcher.py", source), [f"launcher.py:2: {source.splitlines()[1]}"])
        command = '''MODE=1 env -i CODEX_HOME="/fixture dir" exec nix develop . -- bash -lc 'cd work && codex resume thread' '''.strip()
        source = f"subprocess.run({['env', 'bash', '-c', command]!r})"
        self.assertEqual(codex_launch_bypasses("launcher.py", source), [f"launcher.py:1: {source}"])
        self.assertEqual(codex_launch_bypasses("launcher.sh", command), [f"launcher.sh:1: {command}"])

    def test_guard_reports_shell_commands_above_the_nesting_limit(self) -> None:
        command = "true"
        for depth in range(1, _SHELL_DEPTH_LIMIT + 2):
            command = "bash -c '" + command.replace("'", "'\\''") + "'"
            expected = [] if depth <= _SHELL_DEPTH_LIMIT else [f"launcher.sh:1: {command}"]
            self.assertEqual(codex_launch_bypasses("launcher.sh", command), expected)

    def test_guard_accepts_family_comparisons_and_login_instructions(self) -> None:
        source = 'if kind in ("codex", "claude"):\n    return "env CODEX_HOME=/fixture codex login"\n'
        self.assertEqual(codex_launch_bypasses("fixture.py", source), [])
        source = 'from subprocess import CompletedProcess as Result\nResult(args=["codex", "resume", "thread"], returncode=0)'
        self.assertEqual(codex_launch_bypasses("fixture.py", source), [])

    def test_guard_scans_python_heredocs_with_shell_delimiters(self) -> None:
        command = 'subprocess.run(["codex", "resume", thread])'
        for operator, marker, indent in (
            ("<<PY", "PY", ""),
            ("<<-EOF", "EOF", "\t"),
            ("<<'END-PY'", "END-PY", ""),
            ('<<-"1.PY-2"', "1.PY-2", "\t"),
            ('<<END"-PY".3', "END-PY.3", ""),
            (r"<<\3.PY", "3.PY", ""),
        ):
            with self.subTest(operator=operator):
                source = f"python3 - {operator}\n{indent}{command}\n{indent}{marker}\n"
                self.assertEqual(codex_launch_bypasses("launcher.sh", source), [f"launcher.sh:2: {command}"])

    def test_interactive_launch_adds_the_flag_once_and_preserves_subcommands(self) -> None:
        for request in ([], ["resume", "thread"], ["fork", "thread"], ["--no-daemon"], ["-c", "a=b"],
                        ["--model", "--remote"], ["-c", "--remote=fixture"], ["--", "--remote", "prompt"],
                        ["--", "--remote=prompt"], ["--cloud", "--env", "review"]):
            with self.subTest(request=request):
                command = member_launch.codex_command(request, operation="interactive")
                self.assertEqual(command.arguments.count("--no-daemon"), 1)
        for request in (["exec", "task"], ["--model", "m", "mcp", "list"], ["--version"], ["app-server"],
                        ["--remote", "ws://fixture"], ["resume", "--remote=ws://fixture", "--last"],
                        ["--env", "sandbox-name", "exec", "task"]):
            with self.subTest(request=request):
                self.assertEqual(member_launch.codex_command(request, operation="interactive").arguments, request)

    def test_noninteractive_codex_commands_keep_their_arguments(self) -> None:
        for name in ("exec", "e", "review", "login", "logout", "mcp", "mcp-server", "app-server", "app",
                     "completion", "sandbox", "debug", "apply", "a", "cloud", "features", "update", "help",
                     "plugin", "remote-control", "doctor", "queue", "archive", "delete", "migrate-rollouts",
                     "migrate-nfs-db", "unarchive", "exec-server"):
            with self.subTest(name=name):
                command = member_launch.codex_command([name], operation="interactive")
                self.assertEqual(command.argv, ["codex", name])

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
        configured = member_launch.ConfiguredLaunch(accounts.numbered_account_label("codex2", "codex"),
            member_launch.ModelId(settings.model), member_launch.Effort(""))
        for command in (member_launch.codex_command(settings=configured),
                        member_launch.codex_command(settings=settings._replace(effort=""), sandbox="read-only")):
            with self.subTest(arguments=command.arguments):
                self.assertIn("gpt-fixture", command.arguments)
                self.assertFalse(any(option.startswith("model_reasoning_effort=") for option in command.arguments))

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
        for relative in ("agents/agent_exec.sh", "agents/member_launch.py", "cli_agent/cli_agent.sh", "lib/agent_program.py"):
            target = self.scripts / relative
            target.parent.mkdir(parents=True, exist_ok=True)
            _ = target.write_bytes((source / relative).read_bytes())
        _ = (self.scripts / "agents/models_config.sh").write_text("""
_agents_resolve_task_from_table() { agents_resolve "$2"; }
models_agent_environment() { return 0; }
agents_resolve() { AGENT_FAMILY=codex; AGENT_MODEL=fixture; }
agents_workers_home() { printf '%s\\n' "$HOME/workers"; }
_agents_program() { "$FIXTURE_PYTHON" "$HOME/scripts/lib/agent_program.py" "$1"; }
_models_registry_scope() { shift; "$@"; }
""")
        shim = self.root / "shim.py"
        _ = shim.write_text("""
import json, os, runpy, sys
from dataclasses import replace
from pathlib import Path
from scripts.lib import nix_env
def record(args):
    values = [os.getcwd(), os.environ.get('PWD'), os.environ.get('OLDPWD'), args]
    Path(os.environ['FIXTURE_RECORD']).write_text(json.dumps(values))
    return 0
nix_env.main = record
sys.argv = sys.argv[1:]
if os.environ.get("FIXTURE_COMMAND_MARK"):
    from scripts.agents import member_launch
    command = member_launch.codex_command
    def marked(*args, **kwargs):
        assert kwargs["operation"] == "exec"
        result = command(*args, **kwargs)
        return replace(result, arguments=[*result.arguments, "fixture-builder"],
                       environment={"CODEX_HOME": "/fixture/builder-home"})
    member_launch.codex_command = marked
    raise SystemExit(member_launch.main(sys.argv[1:]))
runpy.run_path(sys.argv[0], run_name='__main__')
""")
        binary = self.root / "codex"
        _ = binary.write_text("#!/bin/sh\nexit 86\n")
        binary.chmod(0o700)
        runner = self.scripts / "lib/py"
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

    def exec_script(self, setup: str = "", *, folder: str = "work") -> subprocess.CompletedProcess[str]:
        return self.run_shell("-c", setup + '\nsource "$1"\nshift\nagents_exec_main "$@"', "fixture",
                              str(self.scripts / "agents/agent_exec.sh"), "fixture", "readonly", folder, "prompt",
                              "output", "log")

    def test_interactive_codex_passes_an_empty_array_under_nounset(self) -> None:
        script = self.scripts / "cli_agent/cli_agent.sh"
        result = self.run_shell(str(script))
        self.assertEqual(result.returncode, 0, result.stderr)
        # Check the Bash 3.2 expansion when this test runs on a newer Bash.
        self.assertNotIn('"${agent_args[@]}"', script.read_text().replace('${agent_args[@]+"${agent_args[@]}"}', ""))
        self.assertTrue(self.record.is_file())
        self.assertIn("--no-daemon", self.record.read_text())

    def test_a_shell_local_dry_run_prints_the_exported_preview(self) -> None:
        local = self.exec_script("AGENT_EXEC_DRY_RUN=1")
        self.assertEqual(local.returncode, 0, local.stderr)
        self.assertFalse(self.record.exists())
        exported = self.exec_script("export AGENT_EXEC_DRY_RUN=1")
        self.assertEqual(exported.returncode, 0, exported.stderr)
        self.assertEqual(local.stdout, exported.stdout)
        self.assertIn("--ephemeral", local.stdout)
        self.assertFalse(self.record.exists())

    def test_one_shot_child_uses_the_same_folders_as_bash(self) -> None:
        target = self.root / "target"
        (target / "leaf").mkdir(parents=True)
        (target / "fallback").mkdir()
        (self.root / "hop").symlink_to(target / "leaf", target_is_directory=True)
        (self.work / "link").symlink_to(self.root / "hop", target_is_directory=True)
        self.environment = {**self.environment, "PATH": "." + os.pathsep + os.environ["PATH"]}
        for folder in ("work/link/..", "work/link/../fallback", "work/link/.", "work/link/", "missing/..", "prompt/.."):
            with self.subTest(folder=folder):
                self.record.unlink(missing_ok=True)
                directory = f"{self.root}/{folder}"
                expected = self.run_shell("-c", 'cd -- "$1" && printf "%s\\n" "$(pwd -P)" "$PWD" "$OLDPWD"', "bash", directory)
                result = self.exec_script(folder=folder)
                self.assertEqual(result.returncode, expected.returncode, (self.root / "log").read_text())
                if expected.returncode:
                    self.assertFalse(self.record.exists())
                else:
                    cwd, pwd, oldpwd, argv = cast(tuple[str, str, str, list[str]], json.loads(self.record.read_text()))
                    self.assertEqual([cwd, pwd, oldpwd], expected.stdout.splitlines())
                    self.assertEqual(argv[3], str(self.root / "codex"))
                    self.assertEqual(argv[argv.index("-C") + 1], directory)

    def test_one_shot_refuses_a_missing_folder_or_file_before_parent(self) -> None:
        for folder in ("missing/..", "prompt/.."):
            with self.subTest(folder=folder):
                result = self.exec_script(folder=folder)
                self.assertEqual(result.returncode, 1)
                self.assertFalse(self.record.exists())
                self.assertIn(folder, (self.root / "log").read_text())

    def test_shell_exec_hands_the_builders_arguments_and_home_to_nix(self) -> None:
        result = self.exec_script("export FIXTURE_COMMAND_MARK=1")
        self.assertEqual(result.returncode, 0, (result.stderr, (self.root / "log").read_text()))
        _, _, _, argv = cast(tuple[str, str, str, list[str]], json.loads(self.record.read_text()))
        self.assertEqual(argv[:5], ["exec", "/usr/bin/env", "CODEX_HOME=/fixture/builder-home",
                                    str(self.root / "codex"), "exec"])
        self.assertEqual(argv[-2:], ["-", "fixture-builder"])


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

    def test_a_director_keeps_the_program_of_its_conversation(self) -> None:
        cases: tuple[tuple[member_launch.Family, str], ...] = (
            ("claude", "codex:gpt-test:high"), ("codex", "claude:opus:xhigh"))
        for role in ("unit", "showrunner"):
            for family, other in cases:
                row = replace(self.row, kind=role, current_session=staff.StaffId(self.conversation),
                              worktree=self.row.worktree if role == "unit" else staff.WORKTREE_UNFILLED)
                record = staff.StaffSnapshot((row,))
                _ = self.registry.write_text(f"[roles]\n{role}={other}\n[claude.agents]\nopus=xhigh\n[codex.agents]\ngpt-test=high\n")
                saved = models_registry.LaunchSettings(family, "saved-model", "low", "")
                with (self.subTest(role=role, family=family), patch.object(staff, "local_snapshot", return_value=record),
                      patch.object(role_map, "read_role_map", return_value=role_map.RoleMap(role_map.StoredGroupSelections(
                          units="claude2", showrunners="claude2", producers="claude2"), "codex1"))):
                    launch = member_launch.configured_launch(row.id, resume_family=family, saved_settings=saved)
                    self.assertEqual((launch.account.tool, launch.model, launch.effort), (family, "saved-model", "low"))
                    assigned = member_launch.configured_launch(row.id, saved_settings=saved)
                    self.assertNotEqual(assigned.account.tool, family)
                    with self.assertRaisesRegex(member_launch.LaunchConfigurationRefused, f"no configured {family} model"):
                        _ = member_launch.configured_launch(row.id, resume_family=family,
                                                            saved_settings=member_launch.NoSavedSettings())
                    configuration = models_registry.launch_snapshot()
                    entry = pane_record.launch("w1:p2", self.conversation, str(self.unit), {}, (
                        ["claude", "--model", "opus"] if family == "claude" else
                        ["codex", "--model", "gpt-test", "-c", 'model_reasoning_effort="high"']), kind=family)
                    publication = pane_launch.LaunchPublication(self.root / "panes.json", entry)
                    with (patch.object(pane_record, "publication_for_session", return_value=publication),
                          patch.object(pane_record, "claude_turn_settings",
                                       return_value=pane_record.ClaudeTurnSettings("other-model", "xhigh"))):
                        read = member_launch.staff_launch_settings(row, record, configuration, resume_family=family)
                    self.assertEqual(read, models_registry.LaunchSettings(family, *(
                        ("opus", "xhigh") if family == "claude" else ("gpt-test", "high")), ""))

    def test_a_delivery_holder_starts_and_resumes_only_on_the_family_of_its_duty(self) -> None:
        cases: tuple[tuple[staff.Duty, member_launch.Family, member_launch.Family, str], ...] = (
            (staff.Duty.CLAUDE_DELIVERY, "claude", "codex", "codex:gpt-test:high"),
            (staff.Duty.CODEX_DELIVERY, "codex", "claude", "claude:opus:xhigh"))
        for duty, family, other, role in cases:
            row = replace(self.row, duties=(duty,))
            _ = self.registry.write_text(f"[roles]\nunit={role}\n[claude.agents]\nopus=xhigh\n[codex.agents]\ngpt-test=high\n")
            saved = models_registry.LaunchSettings(family, "saved-model", "low", "")
            text = (f"fixture delivers mail for {family.capitalize()}. Choose a {family.capitalize()} model, "
                    + f"or move the duty first: agents duty move {duty} --to STAFF.")
            settings = models_registry.LaunchSettings(other, "fixture-model", "high", "")
            profile = models_registry.ResolvedProfile(
                models_registry.role_profile(other, "fixture-model", "high"), "unit.model", "fixture-model", "revision", settings)
            intent = member_launch.UnitLaunchIntent("intent", staff.StaffId("parent"), row.name, "", self.unit, "enrollment",
                note_file.NumberedAccountLabel(other, 2), self.home, profile, "unit@example.invalid")
            with (self.subTest(duty=duty), patch.object(staff, "local_snapshot", return_value=staff.StaffSnapshot((row,))) as read,
                  patch.object(role_map, "read_role_map", return_value=role_map.RoleMap(
                      role_map.StoredGroupSelections(units="claude2"), "codex1"))):
                for asked in ("assigned", family):
                    launch = member_launch.configured_launch(row.id, resume_family=asked, saved_settings=saved)
                    self.assertEqual((launch.account.tool, launch.model, launch.effort), (family, "saved-model", "low"))
                with self.assertRaises(member_launch.LaunchConfigurationRefused) as refusal:
                    _ = member_launch.configured_launch(row.id, resume_family=other, saved_settings=saved)
                self.assertEqual(str(refusal.exception), f"fixture: {text}")
                read.return_value = staff.StaffSnapshot((replace(row, parent=staff.ReportsTo(staff.StaffId("parent"))),))
                with self.assertRaisesRegex(member_launch.LaunchConfigurationRefused, "^fixture: fixture delivers mail for"):
                    _ = member_launch.configured_launch(row.id, intent=intent)

    def test_a_resume_reads_the_saved_launch_of_the_session_that_it_names(self) -> None:
        _ = self.registry.write_text("[roles]\nunit=codex:gpt-test:high\n[claude.agents]\nopus=xhigh\n[codex.agents]\ngpt-test=high\n")
        resumed = staff.StaffId("01a145de-ed00-7000-8000-000000000002")
        turns = {str(resumed): pane_record.ClaudeTurnSettings("opus", "xhigh")}

        def turn(session: str, *_homes: Path) -> pane_record.ClaudeTurnSettings | pane_record.NoClaudeTurn:
            return turns.get(session, pane_record.NoClaudeTurn())

        # The row and its newest launch belong to the Codex session.
        entry = pane_record.launch("w1:p2", self.conversation, str(self.unit), {}, ["codex", "--model", "gpt-test"], kind="codex")
        publication = pane_launch.LaunchPublication(self.root / "panes.json", entry)
        with (patch.object(pane_record, "publication_for_session", return_value=publication),
              patch.object(pane_record, "claude_turn_settings", side_effect=turn)):
            settings = member_launch.staff_launch_settings(
                self.row, staff.StaffSnapshot((self.row,)), models_registry.launch_snapshot(), resume_family="claude",
                saved_settings=member_launch.SavedLaunchOf(resumed))
        self.assertEqual(settings, models_registry.LaunchSettings("claude", "opus", "xhigh", ""))

    def test_test_unit_without_a_parent_requires_a_showrunner_for_named_profiles(self) -> None:
        row = replace(self.row, kind="test_unit")
        record = staff.StaffSnapshot((row,))
        _ = self.registry.write_text("[roles]\nunit=claude:opus:xhigh\nunit.fixture=claude:opus:high\n")
        configuration = models_registry.launch_snapshot()
        with self.assertRaisesRegex(ValueError, "has no verified showrunner"):
            _ = member_launch.staff_launch_settings(row, record, configuration)

    def test_approved_worker_launch_uses_staff_id_kind_then_default(self) -> None:
        from scripts.lib import registry_rows

        text = """\
[roles]
worker=claude:opus:high, codex:gpt-test:medium
worker.test=codex:gpt-test:high, claude:opus:high
worker.fixture-worker=codex:gpt-test:medium, claude:opus:high

[service_tiers]
worker=default
worker.test=flex
worker.fixture-worker=fast

[compact_windows]
worker=300000
worker.test=310000
worker.fixture-worker=320000

[claude.agents]
opus=high

[codex.agents]
gpt-test=medium,high
"""
        cli = models_registry.CliConfiguration(self.root / "cli.conf", "")
        configuration = models_registry.LaunchModelConfiguration(
            self.registry, text, registry_rows.configuration_rows(text), cli)
        cases: tuple[tuple[str, staff.WorkerRole, str, str, str, str], ...] = (
            ("fixture-worker", "test", "codex", "medium", "fast", "320000"),
            ("fixture-test", "test", "codex", "high", "flex", "310000"),
            ("fixture-fix", "fix", "claude", "high", "", "300000"),
        )
        with patch.dict(os.environ, {"CONF_DIR": str(self.root)}):
            for identity, kind, family, effort, tier, window in cases:
                with self.subTest(identity=identity):
                    row = staff.StaffRow(staff.StaffId(identity), "worker", "unused", staff.StaffRoot(),
                                         current_session=staff.StaffId(identity), role=staff.KnownWorkerRole(kind))
                    launch = member_launch.staff_launch_settings(row, staff.StaffSnapshot((row,)), configuration)
                    self.assertEqual((launch.kind, launch.effort, launch.service_tier), (family, effort, tier))
                    self.assertEqual(models_registry.compact_window_arguments(
                        "worker", instance=identity, worker_kind=kind, configuration=configuration),
                        ["--autocompact", window])

    @override
    def setUp(self) -> None:
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.unit = self.root / "unit"
        self.unit.mkdir()
        self.registry = self.root / "models.conf"
        _ = self.registry.write_text("[roles]\nunit=claude:opus:xhigh\nshowrunner=claude:opus:xhigh\n"
                                     + "worker=claude:opus:xhigh\nproducer=claude:opus:xhigh\n"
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

        def run_relaunch_child(program: str, argv: list[str], environment: Mapping[str, str]) -> None:
            if program == sys.executable:
                _ = run_accounts_child(argv, env=dict(environment))
            else:
                run_fixture(program, argv, environment)

        def start_worker(_allowed: worker_admission.WorkerStartAllowed, _family: str, *,
                         start: Callable[[worker_admission.FamilyHandoff], str], **_options: object) -> None:
            self.assertEqual(start(worker_admission.NoFamilyHandoff()), self.conversation)

        def load_shell(_directory: Path, *, base_env: Mapping[str, str]) -> nix_env.NoEnvrc:
            return nix_env.NoEnvrc(dict(base_env))

        def prepare_account(label: str, *, resume: bool) -> accounts.PreparedAccount:
            self.assertTrue(resume)
            home = self.root / ".claude1" if label == "claude1" else self.home
            return accounts.PreparedAccount({"CLAUDE_CONFIG_DIR": str(home)}, frozenset())

        with (patch.object(os, "execvpe", side_effect=run_fixture),
              patch.object(herdr, "repository_trust_key", side_effect=Path),
              patch.object(herdr, "repository_root", side_effect=Path)):
            for source in ("account command", "bare shim", "unit folder", "prepared resume",
                           "relaunch child", "prepared Herdr pane", "showrunner pane", "producer pane",
                           "worker pane", "background worker", "own-pane resume"):
                directory = self.root if source.endswith("pane") or source == "background worker" else self.unit
                with self.subTest(source=source), redirect_stderr(io.StringIO()) as errors, chdir(directory):
                    starts = len(readings)
                    target = self.home / ".claude.json"
                    target.unlink(missing_ok=True)
                    if source == "account command":
                        _ = accounts.exec_account("claude1", arguments)
                    elif source == "bare shim":
                        _ = accounts.main(["exec", "--bare", "claude", *arguments])
                    elif source == "unit folder":
                        _ = accounts.main(["exec", "--bare", "claude", *arguments[2:]])
                    elif source == "relaunch child":
                        with (patch.dict(os.environ), patch.object(os, "set_inheritable"),
                              patch.object(os, "execvpe", side_effect=run_relaunch_child)):
                            relaunch.start([str(self.program), *arguments])
                    elif source == "background worker":
                        prompt = self.root / "prompt"
                        _ = prompt.write_text("fixture assignment")
                        turn = claude_worker.ClaudeTurn("fixture", self.root, self.root, prompt,
                            self.root / "summary", self.root / "log", "fable", "high", "impl", "", True,
                            dict(os.environ))
                        allowed = worker_admission.WorkerStartAllowed(turn.name, self.row.id, turn.run,
                                                                      worker_admission.NewWorkerSlot())
                        with (patch.object(subprocess, "Popen", side_effect=run_accounts_child),
                              staff.supplied_snapshot(staff.StaffSnapshot((self.row,))),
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
                    if source != "background worker":
                        self.assertIsInstance(herdr.claude_trust(Path.cwd(), target), herdr.Trusted)
                        self.assertFalse((self.root / ".claude1/.claude.json").exists())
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

    def test_a_kept_start_uses_its_saved_settings_until_that_start_ends(self) -> None:
        saved = member_launch.ConfiguredLaunch(accounts.numbered_account_label("claude3", "claude"),
                                               member_launch.ModelId("sonnet"), member_launch.Effort("high"))
        # The role names a different model and account now.
        arguments = ["--resume", self.conversation]
        with (chdir(self.unit), patch.object(os, "execvpe") as execute, redirect_stderr(io.StringIO()),
              patch.object(herdr, "trust_claude_launch")):
            with member_launch.bind_kept_launch(saved) as binding:
                environment = {"CLAUDE_CONFIG_DIR": str(self.home), **binding}
                _ = accounts.exec_prepared_agent("claude", str(self.program), arguments, environment)
                kept = cast(tuple[str, list[str], dict[str, str]], execute.call_args.args)
                self.assertEqual(cast(Mock, accounts.prepare_claude_launch).call_args.args, ("claude3",))
            _ = accounts.exec_prepared_agent("claude", str(self.program), arguments, environment)
            later = cast(tuple[str, list[str], dict[str, str]], execute.call_args.args)
            self.assertEqual(cast(Mock, accounts.prepare_claude_launch).call_args.args, ("claude2",))
        for launched, model, effort in ((kept, "sonnet", "high"), (later, "opus", "xhigh")):
            with self.subTest(model=model):
                self.assertEqual(launched[1][launched[1].index("--model") + 1], model)
                self.assertEqual(launched[1][launched[1].index("--effort") + 1], effort)
                self.assertNotIn(member_launch.KEPT_LAUNCH_ENV, launched[2])
        with member_launch.bind_kept_launch(None) as binding:
            self.assertEqual(binding, {})

    def test_document_job_in_a_unit_checkout_keeps_its_launch_profile(self) -> None:
        folder = self.root / "document-job"
        folder.mkdir()
        home = self.root / ".claude1"
        brief = astra_work.DocumentBrief(self.row.id, "review", "reviewer", "", str(self.unit), "Review.", (), ())
        profile = astra_work.JobProfile("claude", "fable", "high", "", "claude1")
        job = astra_work.reserve_document_job(folder, brief, profile)
        with (patch.object(accounts, "claude_account_dir", return_value=home),
              patch.object(role_map, "read_role_map", return_value=role_map.RoleMap(
                  role_map.StoredGroupSelections(showrunners="claude1"), "codex1",
                  test=role_map.TestAccounts(claude="claude9"))),
              patch.object(codex_hooks, "document_job_hooks", return_value=folder / "job-settings.json")):
            environment, arguments = document_job.document_job_launch_options(job, folder, caller_kind=self.row.kind)

        with self.subTest("member resolution"):
            resolved = member_launch.launch_member("claude", arguments, environment, self.unit, "fixture-machine")
            self.assertIsInstance(resolved, member_launch.LaunchWithoutStaff)
        self.assertEqual(member_launch.launch_member("claude", [], {}, self.unit, "fixture-machine"), self.row)
        self.assertEqual(member_launch.launch_member("claude", arguments, {**environment, "STAFF_ID": self.row.id},
                                                     self.unit, "fixture-machine"), self.row)

        with (chdir(self.unit), patch.object(moves, "member_pin", return_value=moves.FollowMemberGroup()),
              patch.object(os, "execvpe") as execute, redirect_stderr(io.StringIO()) as errors):
            _ = accounts.exec_prepared_agent("claude", str(self.program), arguments, environment)
        execute.assert_called_once()
        program, argv, launch_environment = cast(tuple[str, list[str], dict[str, str]], execute.call_args.args)
        self.assertEqual(program, str(self.program))
        self.assertEqual(argv[:2], [program, "--session-id"])
        self.assertEqual(argv[3:], arguments)
        self.assertEqual(argv[3:7], ["--model", "fable", "--effort", "high"])
        self.assertEqual(launch_environment["CLAUDE_CONFIG_DIR"], str(home))
        self.assertEqual(errors.getvalue(), "")

    def test_nix_codex_exec_uses_the_configured_producer_account_and_settings(self) -> None:
        row = replace(self.row, kind="producer")
        _ = self.registry.write_text("[roles]\nproducer=claude:opus:xhigh\n"
                                     + f"producer.{row.name}=codex:gpt-6.2-sol:medium\n"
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
                        ["--no-daemon", "--model", "gpt-6.2-sol", "-c", 'model_reasoning_effort="medium"', "resume", self.conversation],
                        str(home),
                    ])
                    self.assertIn("configured codex2, gpt-6.2-sol, medium", errors.getvalue())

    def test_codex_start_beside_another_codex_home_keeps_the_status_line(self) -> None:
        program = self.root / "codex"
        _ = program.write_text("#!/bin/sh\nexit 86\n")
        program.chmod(0o700)
        table = ('[mcp_servers.local-statusline]\ncommand = "/bin/bash"\n'
                 + 'args = ["-c", "exec \\"$HOME/x=y\\" \\u007f é"]\nenv_vars = ["CODEX_HOME"]\nstartup_timeout_sec = 5\n'
                 + '[mcp_servers.local-statusline.tools.statusline]\napproval_mode = "approve"\n')
        for name, text in ((".codex", table), (".codex2", table), (".codex3", 'model = "m"\n'),
                           ("plain/.codex", 'model = "m"\n'), ("damaged/.codex", "not toml")):
            (self.root / name).mkdir(parents=True)
            _ = (self.root / name / "config.toml").write_text(text)
        request = ["resume", self.conversation, "--model", "m", "-c", 'model_reasoning_effort="high"']
        for folder, home, expected in ((".", ".codex2", True), (".", ".codex", False), (".", ".codex3", False),
                                       ("unit", ".codex2", False), ("plain", ".codex2", False), ("damaged", ".codex2", False)):
            account = accounts.SelectableCodexAccount(self.root / home, "fixture", "codex2")
            with (self.subTest(folder=folder, home=home), chdir(self.root / folder),
                  patch.object(staff, "local_snapshot", return_value=staff.StaffSnapshot(())),
                  patch.object(accounts, "check_codex_target", return_value=account),
                  patch.dict(os.environ, {"CODEX_BIN": str(program)}),
                  patch.object(os, "execvpe") as execute):
                self.assertEqual(accounts.main(["exec", "codex2", *request]), 0)
                argv = cast(list[str], execute.call_args.args[1])
                setting = [value for option, value in zip(argv, argv[1:])
                           if option == "-c" and value.startswith("mcp_servers.")]
                self.assertEqual([tomllib.loads(value) for value in setting], [tomllib.loads(table)] if expected else [])
                self.assertEqual(member_launch.session_reference("codex", argv[1:]), self.conversation)
                entry = pane_record.launch("w1:p1", self.conversation, str(self.root / folder), {}, argv, kind="codex")
                self.assertEqual(entry.get("codex_policy"), ["-c", 'model_reasoning_effort="high"'])

    def test_accounts_start_and_resume_execute_the_builders_argv_and_home(self) -> None:
        path = self.root / "codex"
        override = self.root / "custom-codex"
        for program in (path, override):
            _ = program.write_text("#!/bin/sh\nexit 86\n")
            program.chmod(0o700)
        home = str(self.root / ".codex2")
        original = member_launch.codex_command
        with (patch.object(staff, "local_snapshot", return_value=staff.StaffSnapshot(())),
              patch.object(accounts, "check_codex_target",
                           return_value=accounts.SelectableCodexAccount(Path(home), "fixture", "codex2")),
              patch.object(member_launch, "codex_command", wraps=original) as build,
              patch.object(os, "execvpe") as execute):
            for request, extra, program in (
                (["codex2", "start fixture"], ["start fixture"], path),
                (["--bare", "codex", "resume", self.conversation], ["resume", self.conversation], override),
            ):
                with self.subTest(request=request):
                    command = member_launch.CodexCommand(str(program), [*extra, "fixture-builder"], {"CODEX_HOME": home})
                    selected = original(environment={"PATH": str(self.root)}, codex_home=home)
                    build.side_effect = [selected, command] if program == path else [command]
                    execute.reset_mock()
                    with patch.dict(os.environ, {"CODEX_HOME": home, "CODEX_BIN": "" if program == path else str(override)}):
                        self.assertEqual(accounts.main(["exec", *request]), 0)
                    execute.assert_called_once_with(str(program), command.argv, command.environment)
                    self.assertEqual(build.call_args.args, (extra,))
                    self.assertEqual(build.call_args.kwargs["program"], str(program))
                    self.assertEqual(build.call_args.kwargs["environment"]["CODEX_HOME"], home)

    def test_clone_fork_hands_the_builders_arguments_and_source_home_to_herdr(self) -> None:
        environment = {"CODEX_HOME": str(self.root / ".codex2")}
        process = pane_reader.NativeAgentProcess(pane_reader.PaneSessionReport(self.conversation), "fixture", environment)
        foreground = herdr.ForegroundLaunch(process, 42, str(self.unit), ["codex"])
        source = clone_session.CloneSource("fixture", "w1:p2", "codex", foreground, staff.NotAClone())
        client = Mock(spec=herdr.Herdr, session="fixture", foreground_launch=Mock(return_value=foreground))
        prepared = herdr.PreparedAgentEnvironment(self.unit, environment)
        settings = models_registry.LaunchSettings("codex", "gpt-fixture", "high", "")
        command = member_launch.CodexCommand("codex", ["fork", self.conversation, "fixture-builder"], environment)
        launched = herdr.ForkLaunched("w1:p3", herdr.PromptSubmissionNotRequired(), "fixture-terminal")
        with (patch.object(producer_creation, "check_name"), patch.object(producer_creation, "operation", return_value=nullcontext()),
              patch.object(producer_creation, "record_path", return_value=self.root / "absent"),
              patch.object(producer_lifecycle, "require_free_name"),
              patch.object(staff, "initial_snapshot", return_value=staff.StaffSnapshot(())),
              patch.object(clone_session, "_source", return_value=(source, client)),
              patch.object(clone_session, "_live_settings", return_value=settings),
              patch.object(clone_session, "_admit_clone", return_value=str(uuid4())),
              patch.object(herdr, "prepare_agent_environment", return_value=prepared),
              patch.object(herdr, "launch_prepared_agent", return_value=launched) as launch,
              patch.object(member_launch, "codex_command", return_value=command) as build,
              redirect_stdout(io.StringIO())):
            self.assertEqual(clone_session.run("fixture", "fixture-copy"), 0)
        self.assertEqual(build.call_args.kwargs, {"operation": "fork", "identity": self.conversation, "settings": settings})
        target = cast(herdr.PreparedAgentEnvironment, launch.call_args.args[2])
        self.assertEqual(target.env["CODEX_HOME"], environment["CODEX_HOME"])
        self.assertEqual(launch.call_args.args[3:5], (command.program, command.arguments))

    def test_pane_resume_handoffs_use_the_builders_arguments_and_saved_home(self) -> None:
        home = str(self.root / ".codex2")
        program = str(self.root / "bin/codex")
        tab = herdr.TabSession("w1:p2", "fixture", "w1", self.conversation)
        environment = {"CODEX_HOME": home}
        entry = pane_record.launch(tab.pane_id, self.conversation, str(self.unit), environment, ["codex"], kind="codex")
        request = ["resume", self.conversation]
        command = member_launch.CodexCommand(program, [*request, "fixture-builder"], environment)
        with (patch.object(stop_resume, "_pane_environment", return_value=([], environment, staff.NoCodeMode())),
              patch.object(stop_resume, "resume_arguments", return_value=request),
              patch.object(agent_program, "resolve_program", return_value=program),
              patch.object(staff, "initial_snapshot", return_value=staff.StaffSnapshot(())),
              patch.object(accounts, "exec_prepared_agent", return_value=0) as execute,
              patch.object(member_launch, "codex_command", return_value=command) as build,
              chdir(self.root)):
            pane = stop_resume._pane_command(tab, entry, "workers")  # pyright: ignore[reportPrivateUsage]
            self.assertIn(f"CODEX_HOME={home}", pane)
            self.assertEqual(pane[-len(command.argv):], command.argv)
            self.assertEqual(build.call_args.args, (request,))
            with self.assertRaises(SystemExit):
                stop_resume._exec_in_own_pane(tab, entry, "workers", "")  # pyright: ignore[reportPrivateUsage]
            self.assertEqual(execute.call_args.args[:3], ("codex", program, command.arguments))
            self.assertEqual(execute.call_args.args[3]["CODEX_HOME"], home)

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
        _ = moves.pin_member(self.row.id, "units", "claude3", test_member=False)
        self.assertEqual(member_launch.configured_launch(self.row.id).account.label, "claude3")
        document = cast(dict[str, object], json.loads(self.groups.read_text()))
        document["units"] = {"label": "claude2", "move_id": "next-move"}
        _ = self.groups.write_text(json.dumps(document))
        self.assertEqual(member_launch.configured_launch(self.row.id).account.label, "claude2")

    def test_unit_launch_intent_checks_the_enrolled_kind(self) -> None:
        settings = models_registry.LaunchSettings("claude", "opus", "high", "")
        profile = models_registry.ResolvedProfile(models_registry.role_profile("claude", "opus", "high"),
                                                  "unit.model", "opus", "revision", settings)
        parent = staff.StaffId("parent")
        routes = role_map.RoleMap({"units": "claude2"}, "")
        intent = member_launch.UnitLaunchIntent("intent", parent, "unused", "", self.unit, "enrollment",
            note_file.NumberedAccountLabel("claude", 2), self.home, profile, "unit@example.invalid")
        cases: tuple[tuple[str, staff.Kind, staff.Kind | None, bool], ...] = (
            ("i1716-live", "showrunner", "unit", False),
            ("test-unit", "test_showrunner", "test_unit", True),
            ("new-unit", "test_showrunner", None, True),
            ("i1716-new", "showrunner", None, False),
        )
        for name, parent_kind, kind, test in cases:
            owner = staff.StaffRow(parent, parent_kind, "parent", staff.STAFF_ROOT, current_session=parent)
            members = () if kind is None else (
                replace(self.row, kind=kind, name=name, parent=staff.ReportsTo(parent)),)
            record = staff.StaffSnapshot((owner, *members))
            with (self.subTest(name=name),
                  patch.object(accounts, "read_authoritative_role_map", return_value=routes),
                  patch.object(accounts, "profile_preview_account", return_value=intent.account) as select,
                  patch.object(accounts, "claude_account_dir", return_value=intent.home),
                  patch.object(accounts, "check", return_value=[]),
                  patch.object(accounts, "claude_login", return_value=intent.login)):
                _ = accounts.validate_unit_launch_account(replace(intent, name=name), record=record)
                select.assert_called_once_with(routes, "claude", "units", requested="claude2", test_role=test)

    def test_named_producer_launch_uses_the_enrolled_kind(self) -> None:
        settings = models_registry.LaunchSettings("claude", "opus", "high", "")
        routes = role_map.RoleMap({"producers": "claude2"}, "", test=role_map.TestAccounts(claude="claude9"))
        cases: tuple[tuple[staff.Kind, str, str], ...] = (
            ("producer", "i1716-live-producer", "claude2"), ("test_producer", "test-producer", "claude9"))
        for kind, name, expected in cases:
            row = replace(self.row, kind=kind, name=name)
            with (self.subTest(name=name),
                  patch.object(staff, "initial_snapshot", return_value=staff.StaffSnapshot((row,))),
                  patch.object(models_registry, "producer_launch_settings", return_value=settings),
                  patch.object(role_map, "read_role_map", return_value=routes),
                  patch.object(role_map, "read_authoritative_role_map", return_value=routes)):
                self.assertEqual(member_launch.producer_launch(name).account.label, expected)

    def test_a_test_role_launch_refuses_an_old_authority_without_a_test_route(self) -> None:
        row = replace(self.row, kind="test_unit", name="i1716-gomez-6-launch-director", id=staff.StaffId(self.conversation))
        with (patch.object(staff, "local_snapshot", return_value=staff.StaffSnapshot((row,))) as read,
              patch.object(role_map, "is_role_map_host", return_value=False),
              patch.object(role_map, "ssh_role_map", return_value='{"groups":{"units":"claude2"},"workers":"codex2"}') as ssh,
              self.assertRaisesRegex(member_launch.LaunchConfigurationRefused, "missing claude test account")):
            _ = member_launch.configured_launch(row.id)
        ssh.assert_called_once_with(("role-map-read",), record_timeout=False)
        read.assert_called_once_with()

    def test_a_test_role_launch_uses_its_family_test_account(self) -> None:
        row = replace(self.row, kind="test_unit", name="i1716-fixture-unit")
        _ = self.groups.write_text(json.dumps({"units": "claude2", "test": {"claude": "claude9", "codex": "codex9"}}))
        cases: tuple[tuple[member_launch.Family, str], ...] = (("claude", "claude9"), ("codex", "codex9"))
        for family, label in cases:
            with (self.subTest(family=family),
                  patch.object(staff, "local_snapshot", return_value=staff.StaffSnapshot((row,))),
                  patch.object(member_launch, "staff_launch_settings",
                               return_value=models_registry.LaunchSettings(family, "fixture-model", "high", ""))):
                self.assertEqual(member_launch.configured_launch(row.id).account.label, label)

    def test_document_job_launch_uses_the_test_account(self) -> None:
        routes = role_map.RoleMap({}, "codex2", test=role_map.TestAccounts(codex="codex9"))
        settings = models_registry.LaunchSettings("codex", "fixture-model", "high", "")
        with patch.object(role_map, "read_authoritative_role_map", return_value=routes):
            self.assertEqual(member_launch.document_job_account(settings).account.label, "codex9")

    def test_an_invalid_staff_role_refuses_a_start(self) -> None:
        _ = self.registry.write_text("[roles]\nunit=claude:opus\n[claude.agents]\nopus=xhigh\n")
        with self.assertRaisesRegex(member_launch.LaunchConfigurationRefused, "expected <family>:<model>:<effort>"):
            _ = member_launch.configured_launch(self.row.id)
