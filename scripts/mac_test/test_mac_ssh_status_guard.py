"""Find reads of SSH status in Mac command callers."""
from __future__ import annotations

import ast
from collections.abc import Iterator
from pathlib import Path
import re
from textwrap import dedent
import unittest


STATUS_READS = {"returncode", "status", "wait", "poll", "check_returncode"}
PROCESS_CALLS = {"run", "Popen", "call", "check_call", "check_output", "capture", "capture_copy"}
REQUIRED_SSH_STATUS = {"call", "check_call", "check_output"}
MAC_FILES = {"mac_transport.py", "mac_queue_run.py", "offload.py", "mac_test.py"}

ALLOW = {
    ("scripts/mac_test/offload.py", "probe_reachability",
     "isinstance(result, CommandOutput) and result.status == 0"),
    ("scripts/mac_test/offload.py", "reconnect_mac_attempt",
     "transport_failed = reply.returncode == 255 and any(map(eligibility.ssh_transport_failed, "
     + "errors.decode(errors='replace').splitlines()))"),
    ("scripts/mac_test/offload.py", "remote_fixed_folder", "status = holder.wait(timeout=max(0, deadline - time.monotonic()))"),
    ("scripts/mac_test/mac_transport.py", "stop_remote",
     "return result.returncode == 0 and result.stdout in (receipt + b'\\n', receipt + b'\\r\\n')"),
    ("scripts/mac_test/mac_queue_run.py", "read_smoke_result", "result.returncode or not result.stdout"),
    ("scripts/production/mac_run.sh", "<shell>",
     'short_ssh "$probe_timeout" true 2>/dev/null || { print "mac unreachable"; exit 3 }'),
    ("scripts/production/mac_run.sh", "<shell>",
     'base=$(short_ssh "$probe_timeout" "git -C $source_arg rev-parse --verify $sha^{commit} 2>/dev/null || '
     + 'git -C $source_arg rev-parse --verify HEAD") || exit 4'),
    ("scripts/production/mac_run.sh", "<shell>",
     'if ! confirmation=$(ssh "${ssh_options[@]}" "$host" "/bin/zsh -c ${(q)remote}") || '
     + "[[ $confirmation != 'mac_run: scratch cleanup complete' ]]; then"),
    ("scripts/notify/question_pushes.py", "opening", "reply.returncode != 0"),
    ("scripts/notify/question_pushes.py", "opening",
     "raise OSError(f'cannot read Question on mac: {reply.stderr.strip() or reply.returncode}')"),
    ("scripts/shot_report/shot_report.py", "_mac_evidence",
     "receipt = mac_transport.read_mac_status(result.returncode, errors, '')"),
}



def name(node: ast.AST) -> str:
    if isinstance(node, ast.Name):
        return node.id
    if isinstance(node, ast.Attribute):
        return node.attr
    return ""


def block_nodes(node: ast.AST) -> Iterator[ast.AST]:
    for child in ast.iter_child_nodes(node):
        if not isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            yield child
            yield from block_nodes(child)


def mac_ssh_argv(node: ast.AST, variables: set[str], mac_file: bool) -> bool:
    if isinstance(node, ast.Name):
        return node.id in variables
    if isinstance(node, ast.Call):
        return name(node.func) in {"ssh_prefix", "remote_command", "wrapped_command"}
    if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Add):
        return mac_ssh_argv(node.left, variables, mac_file)
    if not isinstance(node, (ast.List, ast.Tuple)) or not node.elts:
        return False
    first = node.elts[0]
    if isinstance(first, ast.Starred):
        return mac_ssh_argv(first.value, variables, mac_file)
    ssh = isinstance(first, ast.Constant) and first.value == "ssh" or name(first) == "ssh"
    return ssh and (mac_file or any(
        (isinstance(part, ast.Constant) and isinstance(part.value, str)
         and part.value.rsplit("@", 1)[-1] == "mac")
        or name(part) in {"mac_host", "mac_target"}
        or (isinstance(part, ast.Starred) and isinstance(part.value, ast.Call)
            and name(part.value.func) == "mac_ssh_options")
        for part in node.elts[1:]))


def process_call_name(node: ast.AST, aliases: dict[str, str]) -> str:
    return aliases.get(node.id, node.id) if isinstance(node, ast.Name) else name(node)


def mac_ssh_process(node: ast.AST, argv: set[str], mac_file: bool, aliases: dict[str, str]) -> bool:
    if not isinstance(node, ast.Call):
        return False
    if name(node.func) == "enter_context" and node.args:
        return mac_ssh_process(node.args[0], argv, mac_file, aliases)
    if process_call_name(node.func, aliases) not in PROCESS_CALLS:
        return False
    arguments = node.args[0] if node.args else next((arg.value for arg in node.keywords if arg.arg == "args"), node)
    return mac_ssh_argv(arguments, argv, mac_file)


def statement_text(node: ast.AST, parents: dict[ast.AST, ast.AST]) -> str:
    while not isinstance(node, ast.stmt):
        node = parents[node]
    return ast.unparse(node.test if isinstance(node, ast.If) else node)


def python_status_reads(source: str, path: str) -> Iterator[tuple[str, int, str]]:
    tree = ast.parse(source, filename=path)
    mac_file = Path(path).name in MAC_FILES
    parents: dict[ast.AST, ast.AST] = {}
    blocks: list[ast.Module | ast.FunctionDef | ast.AsyncFunctionDef | ast.ClassDef] = []
    pending: list[ast.AST] = [tree]
    # Keep the breadth-first order of ast.walk so each owner supplies its aliases first.
    for node in pending:
        if isinstance(node, (ast.Module, ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            blocks.append(node)
        for child in ast.iter_child_nodes(node):
            parents[child] = node
            pending.append(child)
    scope_aliases: dict[ast.AST, dict[str, str]] = {}
    for block in blocks:
        scope = "<module>" if isinstance(block, ast.Module) else block.name
        nodes = list(block_nodes(block))
        parent = parents.get(block)
        while parent is not None and parent not in scope_aliases:
            parent = parents.get(parent)
        aliases = scope_aliases[parent].copy() if parent is not None else {}
        for node in nodes:
            if isinstance(node, ast.ImportFrom) and node.level == 0 and node.module == "subprocess":
                aliases.update((alias.asname or alias.name, alias.name) for alias in node.names)
        if not isinstance(block, ast.ClassDef):
            scope_aliases[block] = aliases
        bindings: list[tuple[ast.AST, ast.AST]] = []
        for node in nodes:
            if isinstance(node, ast.Assign):
                bindings.extend((target, node.value) for target in node.targets)
            elif isinstance(node, (ast.AnnAssign, ast.NamedExpr)) and node.value is not None:
                bindings.append((node.target, node.value))
            elif isinstance(node, ast.withitem) and node.optional_vars is not None:
                bindings.append((node.optional_vars, node.context_expr))
        argv: set[str] = set()
        processes: set[str] = set()
        for target, value in bindings:
            if mac_ssh_argv(value, argv, mac_file):
                argv.add(name(target))
            if mac_ssh_process(value, argv, mac_file, aliases) or isinstance(value, ast.Name) and value.id in processes:
                processes.add(name(target))
        for node in nodes:
            if isinstance(node, ast.Attribute) and node.attr in STATUS_READS:
                if name(node.value) not in processes and not mac_ssh_process(node.value, argv, mac_file, aliases):
                    continue
                if node.attr in {"wait", "poll"}:
                    parent = parents.get(node)
                    consumer = parents.get(parent) if parent is not None else None
                    if (isinstance(consumer, ast.Expr) or isinstance(consumer, ast.Assign)
                        and all(name(target) == "_" for target in consumer.targets)
                        or isinstance(consumer, ast.Compare)
                        and any(isinstance(value, ast.Constant) and value.value is None for value in consumer.comparators)):
                        continue
                yield scope, node.lineno, statement_text(node, parents)
            elif isinstance(node, ast.Call) and mac_ssh_process(node, argv, mac_file, aliases):
                if process_call_name(node.func, aliases) in REQUIRED_SSH_STATUS or any(
                    arg.arg == "check" and isinstance(arg.value, ast.Constant) and arg.value.value is True
                    for arg in node.keywords
                ):
                    yield scope, node.lineno, statement_text(node, parents)


def shell_status_reads(source: str, path: str) -> Iterator[tuple[str, int, str]]:
    source = source.replace("\\\n", " ")
    lines = [(number, line.strip()) for number, line in enumerate(source.splitlines(), 1)
             if line.strip() and not line.lstrip().startswith("#")]
    for index, (number, line) in enumerate(lines):
        mac_runner = path == "scripts/production/mac_run.sh"
        direct = re.search(r"\bssh\s", line) and (
            mac_runner or re.search(r'\bssh\b.*(?:\bmac\b|\$\{?(?:host|mac_host|mac_target)\}?)', line))
        if not direct and not (mac_runner and re.search(r"\bshort_ssh\b", line)):
            continue
        following = lines[index + 1][1] if index + 1 < len(lines) else ""
        if re.search(r"\|\||&&|^(if|elif|!)\s|\$\?", line):
            continuation = (" " + following) if line.endswith(("||", "&&")) else ""
            yield "<shell>", number, line + continuation
        elif re.search(r"\$\?", following):
            yield "<shell>", number, line + " " + following


class MacSshStatusGuardTests(unittest.TestCase):
    def test_mac_command_callers_do_not_use_the_ssh_exit_as_the_command_result(self) -> None:
        old_sweep = dedent('''\
            def ensure_mac_disk_floor():
                result = controller.capture(
                    ["ssh", "-n", "-tt", "-S", "none", *ssh_options(config), config.host, sweep_command],
                    CommandTimeLimit(timeout),
                )
                if result.status != 0:
                    return "failed"
            ''')
        path = "scripts/mac_test/offload.py"
        self.assertEqual(list(python_status_reads(old_sweep, path)),
                         [("ensure_mac_disk_floor", 6, "result.status != 0")])
        self.assertNotIn((path, "ensure_mac_disk_floor", "result.status != 0"), ALLOW)
        root = Path(__file__).resolve().parents[2]
        violations: list[str] = []
        exceptions: set[tuple[str, str, str]] = set()
        for path_object in sorted((root / "scripts").rglob("*")):
            if path_object.suffix not in {".py", ".sh"} or path_object.name.startswith("test_"):
                continue
            path = path_object.relative_to(root).as_posix()
            if "node_modules" in path_object.parts:
                continue
            source = path_object.read_text(encoding="utf-8")
            if "ssh" not in source:
                continue
            reads = python_status_reads if path_object.suffix == ".py" else shell_status_reads
            for scope, line, statement in reads(source, path):
                key = (path, scope, statement)
                if key in ALLOW and key not in exceptions:
                    exceptions.add(key)
                else:
                    violations.append(f"{path}:{line} ({scope}): {statement}")
        self.assertEqual(violations, [])
        self.assertEqual(exceptions, ALLOW)

    def test_status_guard_finds_keyword_arguments_and_shell_status_reads(self) -> None:
        for imported, call, prefix, indent, scope, line in (
            ("", "subprocess.run", "", "", "<module>", 2),
            ("import subprocess as sp\n", "sp.run", "", "", "<module>", 3),
            ("from subprocess import run as r\n", "r", "", "", "<module>", 3),
            ("", "r", "def outer():\n    from subprocess import run as r\n    def inner():\n", "        ", "inner", 5),
        ):
            with self.subTest(call=call, scope=scope):
                source = (imported + prefix + f'{indent}result = {call}(args=["ssh", "mac", "work"])\n'
                          + f'{indent}if result.returncode:\n{indent}    pass')
                self.assertEqual(list(python_status_reads(source, "file.py")), [(scope, line, "result.returncode")])
        self.assertEqual(list(shell_status_reads('ssh "$host" work && echo done', "file.sh")),
                         [("<shell>", 1, 'ssh "$host" work && echo done')])
        source = 'ssh "$host" work\nstatus=$?'
        self.assertEqual(list(shell_status_reads(source, "file.sh")),
                         [("<shell>", 1, 'ssh "$host" work status=$?')])
