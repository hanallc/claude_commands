"""Check the shared sender and its test guard."""
from __future__ import annotations

import ast
from collections.abc import Iterator
from pathlib import Path
import re
import shlex
import unittest

from scripts.lib.code_kind import is_test_code


SCRIPTS = Path(__file__).resolve().parents[1]
SENDER_MODULE = "scripts.message.send"
WRAPPER_MODULE = "scripts.message.session_send"
RELEASE_COMMANDS = {"release-producer-batch", "release-director-batch", "release-legacy-review"}
SHELL_CONTROL_COMMANDS = {"clear-check", "repeat-notices", '"$job"'}


def literal(node: ast.AST) -> str:
    return node.value if isinstance(node, ast.Constant) and isinstance(node.value, str) else ""


def bound_value(node: ast.expr, bindings: dict[str, ast.expr]) -> ast.expr:
    seen: set[str] = set()
    while isinstance(node, ast.Name) and node.id in bindings and node.id not in seen:
        seen.add(node.id)
        node = bindings[node.id]
    return node


def path_text(node: ast.expr, bindings: dict[str, ast.expr], depth: int = 0) -> str:
    if depth > 12:
        return ""
    node = bound_value(node, bindings)
    if isinstance(node, ast.JoinedStr):
        return "".join(path_text(part, bindings, depth + 1) for part in node.values)
    if isinstance(node, ast.FormattedValue):
        if node.conversion in (-1, ord("s")) and node.format_spec is None:
            return path_text(node.value, bindings, depth + 1) or "{value}"
        return "{value}"
    if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Div):
        base = path_text(node.left, bindings, depth + 1)
        part = path_text(node.right, bindings, depth + 1)
        return f"{base}/{part}"
    if isinstance(node, ast.Call) and len(node.args) == 1:
        if isinstance(node.func, ast.Name) and node.func.id in {"str", "Path"}:
            return path_text(node.args[0], bindings, depth + 1)
        if isinstance(node.func, ast.Attribute) and node.func.attr == "with_name":
            filename = literal(node.args[0])
            return "message/send.py" if filename == "send.py" else filename
    return literal(node)


def qualified_name(node: ast.expr, imports: dict[str, str]) -> str:
    if isinstance(node, ast.Name):
        return imports.get(node.id, node.id)
    if isinstance(node, ast.Attribute):
        return f"{qualified_name(node.value, imports)}.{node.attr}"
    return ""


def sender_path(node: ast.expr, bindings: dict[str, ast.expr], imports: dict[str, str]) -> bool:
    node = bound_value(node, bindings)
    if qualified_name(node, imports) == WRAPPER_MODULE + ".SEND_SCRIPT":
        return True
    value = path_text(node, bindings)
    return value == "message/send.py" or value.endswith("/message/send.py")


def command_parts(node: ast.expr, bindings: dict[str, ast.expr], depth: int = 0) -> list[ast.expr]:
    if depth > 12:
        return []
    node = bound_value(node, bindings)
    if isinstance(node, (ast.List, ast.Tuple)):
        return node.elts
    if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Add):
        return command_parts(node.left, bindings, depth + 1) + command_parts(node.right, bindings, depth + 1)
    return []


def call_arg(call: ast.Call, index: int, keyword: str = "") -> ast.expr:
    if len(call.args) > index:
        return call.args[index]
    return next((item.value for item in call.keywords if item.arg == keyword), ast.Constant(value=None))


def launches_sender(command: ast.expr, bindings: dict[str, ast.expr], imports: dict[str, str],
                    *, batch_release: bool, shell: bool = False) -> bool:
    command = bound_value(command, bindings)
    if isinstance(command, (ast.Constant, ast.JoinedStr)):
        if not shell:
            return sender_path(command, bindings, imports)
        try:
            parts = [ast.Constant(value=word) for word in shlex.split(path_text(command, bindings))]
        except ValueError:
            return False
    else:
        parts = command_parts(command, bindings)
    if not parts:
        return False
    script_index = 0
    if not sender_path(parts[0], bindings, imports):
        executable = Path(path_text(parts[0], bindings)).name
        if executable not in {"", "{value}"} and re.fullmatch(r"py(?:thon(?:[0-9.]+)?)?", executable) is None:
            return False
        script_index = 1
        while script_index < len(parts) and literal(parts[script_index]) in {"-u", "-B", "-E", "-I", "-s", "-S"}:
            script_index += 1
    if script_index >= len(parts):
        return False
    script, *arguments = parts[script_index:]
    if literal(script) == "-m":
        return bool(arguments) and literal(arguments[0]) == SENDER_MODULE
    return sender_path(script, bindings, imports) and not (
        batch_release and bool(arguments) and literal(arguments[0]) in RELEASE_COMMANDS)


SCOPE_NODES = (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef, ast.Lambda)


def scope_nodes(node: ast.AST) -> Iterator[ast.AST]:
    for child in ast.iter_child_nodes(node):
        yield child
        if not isinstance(child, SCOPE_NODES):
            yield from scope_nodes(child)


def from_wrapper(argument: ast.expr, imports: dict[str, str]) -> bool:
    return isinstance(argument, ast.Call) and qualified_name(argument.func, imports) == WRAPPER_MODULE + ".send_arguments"


def checked_options(argument: ast.expr, bindings: dict[str, ast.expr], imports: dict[str, str]) -> bool:
    seen: set[ast.expr] = set()
    for _ in range(12):
        argument = bound_value(argument, bindings)
        if not isinstance(argument, ast.Call) or argument in seen:
            return False
        seen.add(argument)
        if qualified_name(argument.func, imports) == SENDER_MODULE + ".parse":
            return from_wrapper(call_arg(argument, 0, "argv"), imports)
        if not isinstance(argument.func, ast.Attribute) or argument.func.attr != "_replace":
            return False
        argument = argument.func.value
    return False


def python_sender_bypasses(source: str, *, batch_release: bool = False) -> list[int]:
    return sorted(set(scan_scope(ast.parse(source), {"session_send": WRAPPER_MODULE}, {}, batch_release=batch_release)))


def scan_scope(scope: ast.AST, imports: dict[str, str], bindings: dict[str, ast.expr],
               *, batch_release: bool) -> Iterator[int]:
    imports = imports.copy()
    bindings = bindings.copy()
    nodes = sorted(scope_nodes(scope), key=lambda node: getattr(node, "lineno", 0))
    for node in nodes:
        if isinstance(node, ast.arg):
            _ = bindings.pop(node.arg, None)
        elif isinstance(node, ast.Import):
            imports.update((name.asname, name.name) for name in node.names if name.asname)
        elif isinstance(node, ast.ImportFrom) and node.module is not None:
            imports.update((name.asname or name.name, f"{node.module}.{name.name}") for name in node.names)
        elif isinstance(node, ast.Assign):
            bindings.update((target.id, node.value) for target in node.targets if isinstance(target, ast.Name))
        elif isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name) and node.value is not None:
            bindings[node.target.id] = node.value
        elif isinstance(node, ast.Call) and sender_bypass(node, imports, bindings, batch_release=batch_release):
            yield node.lineno
    for node in nodes:
        if isinstance(node, SCOPE_NODES):
            yield from scan_scope(node, imports, bindings, batch_release=batch_release)


def sender_bypass(node: ast.Call, imports: dict[str, str], bindings: dict[str, ast.expr], *, batch_release: bool) -> bool:
    operation = qualified_name(node.func, imports)
    argument = call_arg(node, 0, "args")
    if operation == SENDER_MODULE + ".main":
        return True
    if operation == SENDER_MODULE + ".parse":
        return not from_wrapper(call_arg(node, 0, "argv"), imports)
    if operation == SENDER_MODULE + ".send":
        return not checked_options(call_arg(node, 0, "options"), bindings, imports)
    if operation in {"subprocess.run", "subprocess.Popen", "subprocess.call", "subprocess.check_call",
                     "subprocess.check_output", "os.system"}:
        shell = operation == "os.system" or any(
            item.arg == "shell" and isinstance(item.value, ast.Constant) and item.value.value is True
            for item in node.keywords)
        return launches_sender(argument, bindings, imports, batch_release=batch_release, shell=shell)
    if operation in {"os.execv", "os.execve", "os.execvp", "os.execvpe", "os.posix_spawn", "os.posix_spawnp"}:
        return (sender_path(call_arg(node, 0, "path"), bindings, imports)
                or launches_sender(call_arg(node, 1, "args"), bindings, imports, batch_release=batch_release))
    if operation in {"runpy.run_path", "run_path", "_start_detached"}:
        script = call_arg(node, 1, "script") if operation == "_start_detached" else argument
        return sender_path(script, bindings, imports)
    return False


def shell_sender_bypasses(source: str, *, notifier: bool = False) -> list[int]:
    aliases = set(re.findall(r"(?m)^\s*(\w+)=\S*[/}]send\.py[\"']?\s*$", source))
    senders = r"(?:[\w./~{}:$-]*/message/send\.py|scripts\.message\.send)"
    if aliases:
        senders += r"|\$\{?(?:" + "|".join(sorted(aliases)) + r")\b\}?"
    invocation = re.compile(r"(?:^|[\s(])[\"']?(?:" + senders + r")[\"']?\s+(\S+)")
    return [number for number, line in enumerate(source.splitlines(), 1)
            if not line.lstrip().startswith("#") and (match := invocation.search(line))
            and not (notifier and match[1].rstrip(")") in SHELL_CONTROL_COMMANDS)]


class SessionSendTests(unittest.TestCase):
    def test_scripts_use_the_shared_sender(self) -> None:
        bypasses: list[str] = []
        for path in sorted(SCRIPTS.rglob("*")):
            if path.suffix not in {".py", ".sh", ".zsh"} or is_test_code(path):
                continue
            relative = path.relative_to(SCRIPTS).as_posix()
            if relative in {"message/send.py", "message/session_send.py"} or not path.is_file():
                continue
            source = path.read_text()
            if not any(word in source for word in ("send.py", "scripts.message", "session_send")):
                continue
            lines = (python_sender_bypasses(source, batch_release=relative == "message/review_hold.py")
                     if path.suffix == ".py" else shell_sender_bypasses(source, notifier=relative == "message/notifier.sh"))
            bypasses.extend(f"{relative}:{line}" for line in lines)
        self.assertEqual(bypasses, [], "Use the shared sender in scripts")

    def test_source_check_finds_command_aliases_and_module_invocations(self) -> None:
        source = (
            'from scripts.message import session_send as wrapper, send as sender\n'
            + 'script = root / "message" / "send.py"\n'
            + 'subprocess.run([python, str(script), "--to", address])\n'
            + 'subprocess.run([python, "-m", "scripts.message.send", *args])\n'
            + 'sender.parse(["--to", destination])\n'
            + 'subprocess.run(wrapper.send_argv("--to", destination, urgent=False))\n'
            + 'sender.parse(wrapper.send_arguments("--to", destination, urgent=True))\n'
            + 'subprocess.run("python3 scripts/message/send.py --to fixture", shell=True)\n'
            + 'import_module("scripts.message.send")\n'
        )
        self.assertEqual(python_sender_bypasses(source), [3, 4, 5, 8])
        self.assertEqual(shell_sender_bypasses('SEND=$root/message/send.py\n"$PY" "$SEND" "${args[@]}"'), [2])

    def test_source_check_finds_an_f_string_command_and_a_direct_send(self) -> None:
        source = (
            'from scripts.message import send as sender\n'
            + 'from scripts.message.send import send as deliver\n'
            + 'subprocess.run([python, f"{scripts}/message/send.py", "--to", address])\n'
            + 'sender.send(options)\n'
            + 'deliver(options)\n'
            + 'subprocess.run(f"{python} {scripts}/message/send.py --to fixture", shell=True)\n'
            + 'subprocess.run(f"echo {scripts}/message/send.py --to fixture", shell=True)\n'
        )
        self.assertEqual(python_sender_bypasses(source), [3, 4, 5, 6])

    def test_source_check_follows_a_typed_path_to_the_call(self) -> None:
        source = (
            'import subprocess as proc\n'
            + 'sender: Path = root / "message" / "send.py"\n'
            + 'command = [python, str(sender), "--to", address]\n'
            + 'save_paths([sender])\n'
            + 'proc.run(args=command)\n'
            + 'proc.run(["cat", str(sender)])\n'
        )
        self.assertEqual(python_sender_bypasses(source), [5])

    def test_source_check_resolves_the_sender_path_inside_an_f_string(self) -> None:
        source = (
            'root = Path("/example/scripts")\n'
            + 'message = root / "message"\n'
            + 'sender = message / "send.py"\n'
            + """subprocess.run([python, f"{root / 'message' / 'send.py'}", "--to", address])\n"""
            + """subprocess.run(f"python3 '{sender}' --to fixture", shell=True)\n"""
            + 'saved = [f"{sender}"]\n'
            + 'subprocess.run(["cat", f"{sender}"])\n'
        )
        self.assertEqual(python_sender_bypasses(source), [4, 5])

    def test_sender_callers_install_the_guard_in_set_up_module(self) -> None:
        scripts = Path(__file__).resolve().parents[1]
        targets = {"session_send_argv", "send_holder_message", "send_floor_alert", "deliver_reading_alert"}
        missing: list[str] = []
        for path in sorted(scripts.rglob("*.py")):
            if not (path.name.startswith("test_") or path.name.endswith("_test.py")):
                continue
            if path == scripts / "message/test_send.py":
                continue
            source = path.read_text()
            # A sender caller names a target: a parse of each other file only costs time.
            if not any(target in source for target in targets):
                continue
            module = ast.parse(source, filename=str(path))
            if not any((isinstance(node, ast.Name) and node.id in targets)
                       or (isinstance(node, ast.Attribute) and node.attr in targets)
                       for node in ast.walk(module)):
                continue
            guarded = any(
                isinstance(node, ast.FunctionDef) and node.name == "setUpModule"
                and any(isinstance(call, ast.Call)
                        and ((isinstance(call.func, ast.Name) and call.func.id == "forbid_real_sender")
                             or (isinstance(call.func, ast.Attribute) and call.func.attr == "forbid_real_sender"))
                        for call in ast.walk(node))
                for node in module.body
            )
            if not guarded:
                missing.append(str(path.relative_to(scripts)))
        self.assertEqual(missing, [], "Sender tests must install forbid_real_sender in setUpModule")


if __name__ == "__main__":
    _ = unittest.main()
