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
    ("scripts/mac_test/offload.py", "probe_reachability"): "SSH runs true to check only the connection.",
    ("scripts/mac_test/offload.py", "reconnect_mac_attempt"): "SSH status classifies the loss of the connection.",
    ("scripts/mac_test/mac_transport.py", "stop_remote"): "Success requires the group-specific mac_stopped receipt.",
    ("scripts/mac_test/mac_transport.py", "stream_remote"): "The stream needs mac_exit to report a command result.",
    ("scripts/mac_test/mac_queue_run.py", "read_smoke_result"): "Success requires the saved mac_smoke_status receipt.",
    ("scripts/production/mac_run.sh", "short_ssh: true"): "SSH runs true to check only the connection.",
    ("scripts/production/mac_run.sh", "short_ssh: rev-parse"): "Success requires the printed Git object ID.",
    ("scripts/production/mac_run.sh", "legacy scratch cleanup"): "Success requires the printed cleanup receipt.",
    ("scripts/notify/question_pushes.py", "opening"): "Success requires a valid Question reply in JSON.",
    ("scripts/shot_report/shot_report.py", "_mac_evidence"): "Success requires a status receipt on stderr and a complete file.",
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


def mac_ssh_process(node: ast.AST, argv: set[str], mac_file: bool) -> bool:
    if not isinstance(node, ast.Call) or not node.args:
        return False
    if name(node.func) == "enter_context":
        return mac_ssh_process(node.args[0], argv, mac_file)
    return name(node.func) in PROCESS_CALLS and mac_ssh_argv(node.args[0], argv, mac_file)


def python_status_reads(source: str, path: str) -> Iterator[tuple[str, int]]:
    tree = ast.parse(source, filename=path)
    mac_file = Path(path).name in MAC_FILES
    for block in ast.walk(tree):
        if not isinstance(block, (ast.Module, ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            continue
        scope = "<module>" if isinstance(block, ast.Module) else block.name
        nodes = list(block_nodes(block))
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
            if mac_ssh_process(value, argv, mac_file) or isinstance(value, ast.Name) and value.id in processes:
                processes.add(name(target))
        parents = {child: node for node in nodes for child in ast.iter_child_nodes(node)}
        for node in nodes:
            if isinstance(node, ast.Attribute) and node.attr in STATUS_READS:
                if name(node.value) not in processes and not mac_ssh_process(node.value, argv, mac_file):
                    continue
                if node.attr in {"wait", "poll"}:
                    parent = parents.get(node)
                    consumer = parents.get(parent) if parent is not None else None
                    if (isinstance(consumer, ast.Expr) or isinstance(consumer, ast.Assign)
                        and all(name(target) == "_" for target in consumer.targets)
                        or isinstance(consumer, ast.Compare)
                        and any(isinstance(value, ast.Constant) and value.value is None for value in consumer.comparators)):
                        continue
                yield scope, node.lineno
            elif isinstance(node, ast.Call) and mac_ssh_process(node, argv, mac_file):
                if name(node.func) in REQUIRED_SSH_STATUS or any(
                    arg.arg == "check" and isinstance(arg.value, ast.Constant) and arg.value.value is True
                    for arg in node.keywords
                ):
                    yield scope, node.lineno


def shell_status_reads(source: str, path: str) -> Iterator[tuple[str, int]]:
    source = source.replace("\\\n", " ")
    for number, line in enumerate(source.splitlines(), 1):
        if line.lstrip().startswith("#"):
            continue
        if path == "scripts/production/mac_run.sh" and re.search(r"\bshort_ssh\b.*\|\|", line):
            command = "true" if re.search(r"\btrue\b", line) else "rev-parse" if "rev-parse" in line else line.strip()
            yield f"short_ssh: {command}", number
        elif (re.search(r"\bssh\s", line) and re.search(r"\|\||&&|^\s*(if|elif|!)\s", line)
              and (path == "scripts/production/mac_run.sh" or re.search(r"\bssh\b.*\bmac\b", line))):
            if path == "scripts/production/mac_run.sh" and "confirmation=$(ssh " in line:
                yield "legacy scratch cleanup", number
            else:
                yield line.strip(), number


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
        self.assertEqual(list(python_status_reads(old_sweep, path)), [("ensure_mac_disk_floor", 6)])
        self.assertNotIn((path, "ensure_mac_disk_floor"), ALLOW)
        root = Path(__file__).resolve().parents[2]
        violations: list[str] = []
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
            violations.extend(f"{path}:{line} ({scope})" for scope, line in reads(source, path)
                              if (path, scope) not in ALLOW)
        self.assertEqual(violations, [])
