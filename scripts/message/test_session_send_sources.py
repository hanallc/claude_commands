"""Check the shared sender and its test guard."""
from __future__ import annotations

import ast
from pathlib import Path
import re
import unittest

from scripts.lib.code_kind import is_test_code


SCRIPTS = Path(__file__).resolve().parents[1]
SENDER_MODULE = "scripts.message.send"
WRAPPER_MODULE = "scripts.message.session_send"
RELEASE_COMMANDS = {"release-producer-batch", "release-director-batch", "release-legacy-review"}
SHELL_CONTROL_COMMANDS = {"clear-check", "repeat-notices", '"$job"'}


def literal(node: ast.AST) -> str:
    return node.value if isinstance(node, ast.Constant) and isinstance(node.value, str) else ""


def sender_path(node: ast.AST, names: set[str], wrappers: set[str]) -> bool:
    value = literal(node)
    if value.endswith("message/send.py") and not any(part.isspace() for part in value):
        return True
    if isinstance(node, ast.Name):
        return node.id in names
    if isinstance(node, ast.Attribute) and isinstance(node.value, ast.Name):
        return node.value.id in wrappers and node.attr == "SEND_SCRIPT"
    if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Div):
        return (sender_path(node.right, names, wrappers)
                or literal(node.right) == "send.py" and isinstance(node.left, ast.BinOp)
                and literal(node.left.right).endswith("message"))
    if isinstance(node, ast.Call) and len(node.args) == 1:
        if isinstance(node.func, ast.Name) and node.func.id in {"str", "Path"}:
            return sender_path(node.args[0], names, wrappers)
        if isinstance(node.func, ast.Attribute) and node.func.attr == "with_name":
            return literal(node.args[0]) == "send.py"
    return False


def python_sender_bypasses(source: str, *, batch_release: bool = False) -> list[int]:
    tree = ast.parse(source)
    nodes = list(ast.walk(tree))
    wrappers = {"session_send"}
    sender_modules: set[str] = set()
    sender_functions: dict[str, str] = {}
    sender_paths: set[str] = set()
    for node in nodes:
        if isinstance(node, ast.Import):
            for name in node.names:
                if name.name == SENDER_MODULE and name.asname:
                    sender_modules.add(name.asname)
                if name.name == WRAPPER_MODULE and name.asname:
                    wrappers.add(name.asname)
        if isinstance(node, ast.ImportFrom) and node.module == "scripts.message":
            for name in node.names:
                if name.name == "send":
                    sender_modules.add(name.asname or name.name)
                if name.name == "session_send":
                    wrappers.add(name.asname or name.name)
        if isinstance(node, ast.ImportFrom) and node.module == SENDER_MODULE:
            sender_functions.update((name.asname or name.name, name.name)
                                    for name in node.names if name.name in {"main", "parse"})
        if isinstance(node, ast.Assign) and sender_path(node.value, sender_paths, wrappers):
            sender_paths.update(target.id for target in node.targets if isinstance(target, ast.Name))

    bypasses: set[int] = set()
    for node in nodes:
        if isinstance(node, (ast.List, ast.Tuple)) and (
                any(sender_path(item, sender_paths, wrappers) for item in node.elts)
                or any(literal(flag) == "-m" and literal(module) == SENDER_MODULE
                       for flag, module in zip(node.elts, node.elts[1:]))):
            if batch_release and any(literal(item) in RELEASE_COMMANDS for item in node.elts):
                continue
            bypasses.add(node.lineno)
        if not isinstance(node, ast.Call):
            continue
        func = node.func
        command = (literal(node.args[0]) if node.args else "")
        if (command and isinstance(func, ast.Attribute) and func.attr in {"run", "Popen", "system"}
                and shell_sender_bypasses(command)):
            bypasses.add(node.lineno)
        if isinstance(func, ast.Name):
            operation = sender_functions.get(func.id, "")
        elif isinstance(func, ast.Attribute) and func.attr in {"main", "parse"}:
            from_sender = (isinstance(func.value, ast.Name) and func.value.id in sender_modules
                           or ast.unparse(func.value) == SENDER_MODULE)
            operation = func.attr if from_sender else ""
        else:
            operation = ""
        if operation == "parse" and node.args and isinstance(node.args[0], ast.Call):
            builder = node.args[0].func
            if (isinstance(builder, ast.Attribute) and builder.attr == "send_arguments"
                    and isinstance(builder.value, ast.Name) and builder.value.id in wrappers):
                continue
        if operation or (isinstance(func, ast.Name) and func.id in {"_start_detached", "run_path"}
                         and any(sender_path(arg, sender_paths, wrappers) for arg in node.args)):
            bypasses.add(node.lineno)
    return sorted(bypasses)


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
