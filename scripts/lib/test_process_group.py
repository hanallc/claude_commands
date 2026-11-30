"""Keep group signals behind the shared pid check, including shell callers."""

from __future__ import annotations

from scripts.lib.checkout_test_support import copy_startup

import ast
from collections.abc import Callable
from contextlib import ExitStack, redirect_stderr
import io
import json
import os
from pathlib import Path
import re
import runpy
import select
import shlex
import shutil
import signal
import subprocess
import sys
import tempfile
import time
import unittest
from typing import cast, override
from unittest.mock import MagicMock, patch

from scripts.lib.py_floor_test_support import interpreter_cache_environment
from scripts.lib import process_group
from scripts.lib.helper_tree_test_support import verify_test_environment
from scripts.lib.shell_test_support import refusing_bash_startup, shell_functions
from scripts.lib.source_scan_test_support import module_nodes
from scripts.lib.test_hang_guard import TEST_HANG_GUARD_SECS
from scripts.lint.memory_test_support import config_environment
from scripts.message import darwin_test_processes as darwin


def shell_without_redirections(line: str) -> str:
    """Remove redirections and preserve commands inside process substitutions."""
    tokens = re.finditer(
        r'''(?:[^\s;&|()<>'"\\]|\\.|'[^']*'|"(?:[^"\\]|\\.)*")+'''
        + r'''|[<>]\(|&>>|<<<|<<-|>>|<<|>&|<&|<>|>\||&>|&&|\|\||[^\s]''', line)
    parts: list[re.Match[str]] = []
    target = False
    for token in tokens:
        if target:
            target = False
            if token.group() not in {"<(", ">("}:
                continue
        if token.group() in {"<", ">", ">>", "<<", "<<-", "<<<", ">&", "<&", "<>", ">|", "&>", "&>>"}:
            if (parts and token.group() not in {"&>", "&>>"} and parts[-1].group().isdigit()
                    and parts[-1].end() == token.start()):
                _ = parts.pop()
            target = True
            continue
        parts.append(token)
    return " ".join(part.group() for part in parts)


def shell_group_kills(line: str) -> bool:
    """Find group operands, including commands quoted for a nested shell."""
    if "kill" not in line:
        return False
    lexer = shlex.shlex(shell_without_redirections(line), posix=True, punctuation_chars=";&|()")
    lexer.whitespace_split = True
    try:
        words = list(lexer)
    except ValueError:
        return False  # A continued shell string is not a complete command line.
    command_position = True
    for position, word in enumerate(words):
        if word in {";", "&", "&&", "|", "||", "(", ")"}:
            command_position = True
            continue
        if not command_position:
            continue
        if word in {"if", "then", "while", "until", "do", "!", "exec", "command", "builtin", "env", "nohup", "sudo"}:
            continue
        if re.match(r"^[A-Za-z_][A-Za-z_0-9]*=", word):
            continue
        command_position = False
        if Path(word).name in {"bash", "sh", "zsh", "dash", "ksh"}:
            for offset, option in enumerate(words[position + 1:], position + 1):
                if not option.startswith("-"):
                    break
                if "c" in option[1:] and offset + 1 < len(words):
                    if shell_group_kills(words[offset + 1]):
                        return True
                    break
        if Path(word).name != "kill":
            continue
        arguments = iter(words[position + 1:])
        options = True
        first = True
        for argument in arguments:
            if argument in {";", "&", "&&", "|", "||", ")"}:
                break
            if options and argument == "--":
                options = False
                continue
            if options and argument in {"-s", "-n"}:
                _ = next(arguments, "")
                first = False
                continue
            if options and first and re.fullmatch(r"-(?:[A-Za-z]+|\d+)", argument):
                first = False
                continue
            first = False
            if argument == "0" or re.match(r"^-(?:\d|\$|`)", argument):
                return True
    return False


def unguarded_group_signals(scripts: Path) -> list[str]:
    """Inspect source without executing any candidate signal."""
    findings: list[str] = []
    for path in sorted(scripts.rglob("*")):
        if path.is_file() and scans_group_signals(path):
            findings.extend(group_signal_findings(path, path.relative_to(scripts), path.read_text(encoding="utf-8")))
    return findings


def scans_group_signals(path: Path) -> bool:
    """Select Python and shell files, and other files that start with a #! line."""
    if path.suffix in {".py", ".sh", ".bash"}:
        return True
    with path.open("rb") as candidate:
        return candidate.readline().startswith(b"#!")


def group_signal_findings(path: Path, relative: Path, source: str, tree: ast.Module | None = None) -> list[str]:
    """Give the unguarded group signal lines of one file; tree is the parse of source when the caller has one."""
    # Each finding needs the word kill: a parse of each other file only costs time.
    if "kill" not in source.replace("\\\n", ""):
        return []
    lines: set[int] = set()
    if path.suffix == ".py" or (source.startswith("#!") and "python" in source.partition("\n")[0]):
        tree = ast.parse(source, filename=str(path)) if tree is None else tree
        direct_names = {"killpg"}
        names: list[ast.Name] = []
        for node in module_nodes(tree):
            if isinstance(node, ast.ImportFrom):
                for alias in node.names:
                    if alias.name == "killpg":
                        direct_names.add(alias.asname or alias.name)
                        lines.add(node.lineno)
            elif isinstance(node, ast.Attribute) and node.attr == "killpg":
                lines.add(node.lineno)
            elif isinstance(node, ast.Name):
                names.append(node)
            elif isinstance(node, ast.Constant) and isinstance(node.value, str):
                text = node.value.replace("\\\n", "")
                if "kill" in text and any("kill" in line and (shell_group_kills(line)
                                                              or re.search(r"\.\s*killpg\s*\(", line))
                                          for line in text.splitlines()):
                    lines.add(node.lineno)
        lines.update(node.lineno for node in names if node.id in direct_names)
    else:
        for number, line in enumerate(source.replace("\\\n", "").splitlines(), 1):
            if "kill" in line and (re.search(r"(?:\.\s*|\b)killpg\s*\(|\bfrom\s+os\s+import\s+killpg\b", line)
                                   or shell_group_kills(line)):
                lines.add(number)
    if relative == Path("lib/process_group.py"):
        allowed = next((node for node in ast.walk(tree if tree is not None else ast.parse(source))
                        if isinstance(node, ast.FunctionDef) and node.name == "_send_checked_group"), None)
        if allowed is not None:
            send_line = next((node.lineno for node in ast.walk(allowed)
                              if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)
                              and isinstance(node.func.value, ast.Name)
                              and node.func.value.id == "os" and node.func.attr == "killpg"), 0)
            lines.discard(send_line)
    return [f"{relative}:{number}" for number in sorted(lines)]


class PrivateGroupFixture(unittest.TestCase):
    def private_child(self) -> subprocess.Popen[str]:
        child = subprocess.Popen(
            [sys.executable, "-c", "import sys; sys.stdin.read()"],
            stdin=subprocess.PIPE, start_new_session=True, text=True,
        )
        self.addCleanup(child.communicate, timeout=TEST_HANG_GUARD_SECS)
        return child


class ProcessGroupTests(PrivateGroupFixture):
    def test_stop_process_group_sends_no_signal_after_reaping(self) -> None:
        child = subprocess.Popen([sys.executable, "-c", "pass"], stdout=subprocess.PIPE, start_new_session=True)
        self.addCleanup(process_group.stop_process_group, child)
        self.assertEqual(child.wait(timeout=10), 0)
        with patch.object(process_group, "send_process_group") as send:
            process_group.stop_process_group(child)
        send.assert_not_called()
        assert child.stdout is not None
        self.assertTrue(child.stdout.closed)

    @unittest.skipUnless(hasattr(os, "waitid"), "the test checks the wait status without reaping")
    def test_stop_process_group_sends_both_signals_before_reaping(self) -> None:
        child = subprocess.Popen([sys.executable, "-c", "pass"], start_new_session=True)
        self.addCleanup(process_group.stop_process_group, child)
        process_group.wait_for_group_leader_exit(child, timeout=10)
        sent: list[int] = []

        def record(pid: int, signum: int) -> None:
            self.assertEqual(pid, child.pid)
            self.assertIsNone(child.returncode)
            self.assertIsNotNone(os.waitid(os.P_PID, pid, os.WEXITED | os.WNOWAIT | os.WNOHANG))
            sent.append(signum)

        with patch.object(process_group, "send_process_group", record):
            process_group.stop_process_group(child)
        self.assertEqual(sent, [signal.SIGTERM, signal.SIGKILL])
        self.assertEqual(child.returncode, 0)

    def test_invalid_ids_raise_without_sending_a_signal(self) -> None:
        invalid: tuple[object, ...] = (MagicMock(), True, False, 0, 1, -2, os.getpgrp())
        with patch.object(os, "killpg") as send:
            for pid in invalid:
                with self.subTest(pid=repr(pid)):
                    with self.assertRaises(ValueError):
                        _ = process_group.check_process_group(pid)
                    with self.assertRaises(ValueError):
                        process_group.send_process_group(pid, signal.SIGTERM)
                    send.assert_not_called()

    def test_private_child_group_reaches_the_os_send(self) -> None:
        child = self.private_child()
        with patch.object(os, "killpg") as send:
            process_group.send_process_group(child.pid, signal.SIGTERM)
            send.assert_called_once_with(child.pid, signal.SIGTERM)

    def test_only_the_group_leader_can_terminate_its_own_group(self) -> None:
        pid = os.getpid()
        with patch.object(os, "killpg") as send, patch.object(os, "getpgrp", return_value=pid + 1):
            with self.assertRaises(ValueError):
                process_group.terminate_owned_process_group()
            send.assert_not_called()
        with patch.object(os, "killpg") as send, patch.object(os, "getpgrp", return_value=pid):
            process_group.terminate_owned_process_group()
            send.assert_called_once_with(pid, signal.SIGTERM)

    def test_cli_refuses_invalid_ids_without_sending_a_signal(self) -> None:
        invalid: tuple[object, ...] = (MagicMock(), True, False, 0, 1, -2, os.getpgrp())
        with patch.object(os, "killpg") as send, redirect_stderr(io.StringIO()):
            for pid in invalid:
                with self.subTest(pid=repr(pid)):
                    with patch.object(sys, "argv", ["process_group.py", str(pid), "TERM"]):
                        with self.assertRaises(SystemExit) as refused:
                            _ = runpy.run_path(str(Path(process_group.__file__)), run_name="__main__")
                    self.assertEqual(refused.exception.code, 2)
                    send.assert_not_called()

    def test_cli_sends_a_named_signal_to_a_private_child_group(self) -> None:
        child = self.private_child()
        with patch.object(os, "killpg") as send:
            self.assertEqual(process_group.main([str(child.pid), "KILL"]), 0)
            send.assert_called_once_with(child.pid, signal.SIGKILL)


class DescendantSignalTests(unittest.TestCase):
    def test_fixture_lifeline_releases_the_child_and_removes_the_fifo(self) -> None:
        with tempfile.TemporaryDirectory() as temporary, ExitStack() as children:
            path = Path(temporary) / "lifeline"
            source = ("import sys\n"
                      + "with open(sys.argv[1], 'rb') as control:\n"
                      + "    print('ready', flush=True)\n"
                      + "    assert control.read(1) == b''\n")
            with process_group.fixture_process_lifeline(path):
                child = children.enter_context(subprocess.Popen([sys.executable, "-c", source, str(path)],
                                                                 stdout=subprocess.PIPE, text=True))
                assert child.stdout is not None
                self.assertTrue(select.select([child.stdout], [], [], TEST_HANG_GUARD_SECS)[0])
                self.assertEqual(child.stdout.readline(), "ready\n")
                self.assertIsNone(child.poll())
            self.assertEqual(child.wait(timeout=TEST_HANG_GUARD_SECS), 0)
            self.assertFalse(path.exists())

    @unittest.skipUnless(sys.platform == "linux", "Linux provides pidfds.")
    def test_pidfd_cleanup_stops_a_survivor_after_the_leader_exits(self) -> None:
        with (
            subprocess.Popen(["sleep", "60"]) as leader,
            subprocess.Popen(["sleep", "60"]) as survivor,
        ):
            with process_group.fixture_process_cleanup((leader.pid, survivor.pid)):
                leader.terminate()
                self.assertEqual(leader.wait(timeout=TEST_HANG_GUARD_SECS), -signal.SIGTERM)
                self.assertIsNone(survivor.poll())
            self.assertEqual(survivor.wait(timeout=TEST_HANG_GUARD_SECS), -signal.SIGKILL)

    def test_darwin_cleanup_signals_only_verified_descendants(self) -> None:
        owner = os.getpid()
        leader, child, foreign, reused = range(owner + 1, owner + 5)
        descendant = darwin.OwnedProcessIdentity(child, unique_id=10, version=1)
        other = darwin.OwnedProcessIdentity(foreign, unique_id=11, version=1)
        before = darwin.OwnedProcessIdentity(reused, unique_id=12, version=1)
        after = darwin.OwnedProcessIdentity(reused, unique_id=13, version=1)
        table = f"{leader} {owner}\n{child} {leader}\n{foreign} 1\n{reused} {leader}\n"
        with (patch.object(sys, "platform", "darwin"),
              patch.object(subprocess, "check_output", return_value=table),
              patch.object(darwin, "identity", side_effect=(descendant, other, before, descendant, after)),
              patch.object(darwin, "signal_identity") as send):
            with process_group.fixture_process_cleanup((child, foreign, reused)):
                send.assert_not_called()
            send.assert_called_once_with(descendant, signal.SIGKILL)

    def test_signals_a_grandchild_through_a_pidfd(self) -> None:
        if sys.platform != "linux":
            owner = os.getpid()
            child = process_group.ProcessParentLink(owner, 100)
            grandchild = process_group.ProcessParentLink(2, 101)
            with (patch.object(process_group, "_read_process_parent", side_effect=(grandchild, child, child, grandchild)),
                  patch.object(os, "pidfd_open", return_value=8, create=True),
                  patch.object(os, "close") as close,
                  patch.object(signal, "pidfd_send_signal", create=True) as send):
                process_group.signal_descendant(3, signal.SIGTERM)
                send.assert_called_once_with(8, signal.SIGTERM)
                close.assert_called_once_with(8)
            return
        command = (
            "import signal, subprocess, sys; "
            "child = subprocess.Popen([sys.executable, '-c', 'import sys; sys.stdin.read()'], "
            "stdin=subprocess.PIPE); "
            "print(child.pid, flush=True); "
            "raise SystemExit(0 if child.wait() == -signal.SIGTERM else 1)"
        )
        parent = subprocess.Popen([sys.executable, "-c", command],
                                  stdout=subprocess.PIPE, text=True, start_new_session=True)
        self.addCleanup(process_group.stop_process_group, parent)
        assert parent.stdout is not None
        child = int(cast(str, parent.stdout.readline()))
        process_group.signal_descendant(child, signal.SIGTERM)
        self.assertEqual(parent.wait(timeout=TEST_HANG_GUARD_SECS), 0)

    def test_refuses_the_callers_parent(self) -> None:
        parent = os.getppid()
        link = process_group.ProcessParentLink(1, 100)
        with (patch.object(process_group, "_read_process_parent", return_value=link),
              patch.object(os, "pidfd_open", return_value=8, create=True),
              patch.object(os, "close") as close,
              patch.object(signal, "pidfd_send_signal", create=True) as send):
            with self.assertRaises(process_group.NotDescendantProcess):
                process_group.signal_descendant(parent, signal.SIGTERM)
            send.assert_not_called()
            if parent > 1:
                close.assert_called_once_with(8)

    def test_refuses_a_reused_pid(self) -> None:
        original = process_group.ProcessParentLink(os.getpid(), 100)
        replacement = process_group.ProcessParentLink(os.getpid(), 101)
        with (patch.object(process_group, "_read_process_parent", side_effect=(original, replacement)),
              patch.object(os, "pidfd_open", return_value=8, create=True),
              patch.object(os, "close") as close,
              patch.object(signal, "pidfd_send_signal", create=True) as send):
            with self.assertRaises(process_group.ChangedProcessIdentity):
                process_group.signal_descendant(2, signal.SIGTERM)
            send.assert_not_called()
            close.assert_called_once_with(8)


def process_ended(pid: int) -> bool:
    """Wait a short time for a process to leave or become a zombie."""
    deadline = time.monotonic() + process_group.STOP_WAIT_SECONDS + 5
    while time.monotonic() < deadline:
        state = subprocess.run(["ps", "-o", "stat=", "-p", str(pid)], capture_output=True, text=True,
                               timeout=TEST_HANG_GUARD_SECS, check=False).stdout.strip()
        if not state or state.startswith("Z"):
            return True
        time.sleep(.05)
    return False


class RunProcessGroupTests(unittest.TestCase):
    def test_a_finished_command_returns_at_once_and_leaves_no_child(self) -> None:
        started = time.monotonic()
        done = process_group.run_process_group(
            ["sh", "-c", r"sleep 30 & echo $!; printf 'said \377' >&2"], timeout=TEST_HANG_GUARD_SECS)
        self.assertLess(time.monotonic() - started, 20)
        self.assertEqual((done.returncode, done.stderr), (0, "said \ufffd"))
        self.assertTrue(process_ended(int(done.stdout)))

    def test_a_timeout_stops_the_command_and_its_child(self) -> None:
        folder = Path(self.enterContext(tempfile.TemporaryDirectory()))
        record = folder / "child"
        written = shlex.quote(str(folder / "child.new"))
        with self.assertRaises(subprocess.TimeoutExpired) as stopped:
            _ = process_group.run_process_group(
                ["sh", "-c", f"sleep 30 & echo $! > {written}; mv {written} {shlex.quote(str(record))}; echo waiting; wait"],
                timeout=15)
        self.assertEqual(cast(str, stopped.exception.output), "waiting\n")
        self.assertTrue(process_ended(int(record.read_text())))


class ShellProcessGroupTests(PrivateGroupFixture):
    root: Path = Path()
    fixture_environment: dict[str, str] = {}

    @override
    def setUp(self) -> None:
        directory = self.enterContext(tempfile.TemporaryDirectory())
        self.root = Path(directory)
        scripts = Path(__file__).resolve().parents[1]
        for name in ("direct/board.sh", "direct/file_lock.sh", "direct/verify.sh", "lib/py", "lib/process_group.py",
                     "lib/process_start.py", "lib/conf.sh", "lib/conf_record.sh", "lib/conf.py", "lib/conf_reads.py"):
            destination = self.root / "scripts" / name
            destination.parent.mkdir(parents=True, exist_ok=True)
            _ = shutil.copy2(scripts / name, destination)
        copy_startup(self.root)
        home = self.root / "home"
        home.mkdir()
        self.fixture_environment = {**config_environment(self.root / "config"),
                                    "HOME": str(home), **interpreter_cache_environment(self.root / "cache"),
                                    "VERIFY_PROCESS_GROUP_LIB": str(self.root / "scripts/lib")}

    @property
    def environment(self) -> dict[str, str]:
        return {**verify_test_environment(), **self.fixture_environment}

    def release_child_group(self, child: subprocess.Popen[str]) -> subprocess.CompletedProcess[str]:
        board = self.root / "scripts/direct/board.sh"
        session = self.root / "session"
        acquired = subprocess.run(
            ["bash", str(board), "acquire", str(session), "impl", "cargo", "--pid", str(child.pid)],
            env=self.environment, capture_output=True, text=True, timeout=TEST_HANG_GUARD_SECS,
        )
        self.assertEqual(acquired.returncode, 0, acquired.stdout + acquired.stderr)
        stat = Path(f"/proc/{child.pid}/stat")
        if stat.exists():
            start = stat.read_text().rsplit(") ", 1)[1].split()[19]
        else:
            start = subprocess.check_output(["ps", "-p", str(child.pid), "-o", "lstart="], text=True).strip()
        _ = (session / "locks/cargo.d/owned").write_text(json.dumps({"group": child.pid, "start": start}))
        return subprocess.run(
            ["bash", str(board), "release", str(session), "impl", "cargo", "--pid", str(child.pid)],
            env=self.environment, capture_output=True, text=True, timeout=TEST_HANG_GUARD_SECS,
        )

    def forward(self) -> Callable[[int, object], None]:
        """Load the real embedded handler without executing its fork or signals."""
        source = (self.root / "scripts/direct/verify.sh").read_text()
        embedded = source.split("STEP_OWNER_PY='", 1)[1].split("\n'\n", 1)[0]
        tree = ast.parse(embedded)
        statements = [node for node in tree.body if isinstance(node, (ast.Import, ast.ImportFrom))]
        handlers = [node for node in ast.walk(tree) if isinstance(node, ast.FunctionDef) and node.name == "forward"]
        self.assertEqual(len(handlers), 1)
        module = ast.Module(body=[*statements, handlers[0]], type_ignores=[])
        namespace: dict[str, object] = {"child": self.private_child().pid}
        exec(compile(module, str(self.root / "scripts/direct/verify.sh"), "exec"), namespace)
        return cast(Callable[[int, object], None], namespace["forward"])

    def fake_helper(self, status: int) -> None:
        _ = (self.root / "scripts/lib/process_group.py").write_text(
            "import pathlib, sys\n"
            + f"pathlib.Path({str(self.root / 'helper-arguments')!r}).write_text(' '.join(sys.argv[1:]))\n"
            + "print('fixture helper diagnostic', file=sys.stderr)\n"
            + f"raise SystemExit({status})\n")

    def cancel_step(self, function: str, child: subprocess.Popen[str]) -> subprocess.CompletedProcess[str]:
        verify = self.root / "scripts/direct/verify.sh"
        definitions = shell_functions(
            verify, "first_free_fd", "save_verify_exit_stderr", "finish_exit_diagnostics", "wait_for_verify_child",
            "wait_for_verify_step_group", "finish_verify_temp_allocation", "close_verify_session_temp",
            "stop_verify_step", function,
        )
        watch = self.root / "watch"
        watch.mkdir(exist_ok=True)
        driver = """
RUN_STEP_PID="$1"
STEP_RECORD_SCRIPT="$2"
TREE_WATCH_DIR="$3"
PY="$HOME/no-helper"
TREE_CHANGED_STATUS=77
CMD=check
RUN_STARTED=0
after_tree_change() { return 0; }
stop_tree_watch() { :; }
release_token() { :; }
note_event() { :; }
interrupt_hold_wait() { :; }
verify_cleanup() { :; }
final_pass_finish() { :; }
finish_verify_run() { :; }
stop_interrupted_run_log() { :; }
"""
        if function == "verify_interrupted":
            driver += """
VERIFY_START_DIR="$4"
PY="$VERIFY_START_DIR/../lib/py"
save_verify_exit_stderr
exit_diagnostics="$TREE_WATCH_DIR/exit-diagnostics"
"""
        return subprocess.run(
            ["bash", "-c", definitions + driver + f"\n{function} 15\n", "fixture",
             str(child.pid), str(verify.with_name("step_record.py")), str(watch),
             str(Path(__file__).resolve().parents[1] / "direct")],
            env=self.environment, capture_output=True, text=True, timeout=TEST_HANG_GUARD_SECS,
        )

    def test_copied_verify_cancellation_uses_the_local_helper(self) -> None:
        self.fake_helper(0)
        child = self.private_child()
        startup = refusing_bash_startup(self.root)
        for function, status, signum, bash_env in (
            ("cancel_tree_run", 77, "KILL", ""),
            ("verify_interrupted", 143, "15", ""),
            ("cancel_tree_run", 77, "KILL", str(startup)),
        ):
            with (self.subTest(function=function, caller_startup=bool(bash_env)),
                  patch.dict(os.environ, {"BASH_ENV": bash_env})):
                result = self.cancel_step(function, child)
                self.assertEqual(result.returncode, status, result.stdout + result.stderr)
                self.assertEqual((self.root / "helper-arguments").read_text(), f"{child.pid} {signum}")
                self.assertNotIn("process group helper failed", result.stderr)

    def test_verify_cancellation_reports_missing_or_refused_local_helpers(self) -> None:
        child = self.private_child()
        for function in ("cancel_tree_run", "verify_interrupted"):
            for failure in ("missing", "refused"):
                with self.subTest(function=function, failure=failure):
                    self.fake_helper(2)
                    if failure == "missing":
                        (self.root / "scripts/lib/process_group.py").unlink()
                    result = self.cancel_step(function, child)
                    self.assertIn("process group helper failed", result.stderr)
                    self.assertIsNone(child.poll(), "a refused helper must not fall back to an unchecked signal")

    def test_copied_board_releases_its_private_group_without_a_home_helper(self) -> None:
        child = self.private_child()
        result = self.release_child_group(child)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertFalse((self.root / "session/locks/cargo.d").exists())
        self.assertEqual(child.wait(timeout=TEST_HANG_GUARD_SECS), -signal.SIGKILL)

    def test_board_helper_failure_keeps_the_claim_and_child_and_reports_the_cause(self) -> None:
        for failure in ("missing", "refused"):
            with self.subTest(failure=failure):
                self.fake_helper(2)
                if failure == "missing":
                    (self.root / "scripts/lib/process_group.py").unlink()
                child = self.private_child()
                result = self.release_child_group(child)
                self.assertNotEqual(result.returncode, 0, result.stdout + result.stderr)
                self.assertIn("process group helper failed", result.stderr)
                self.assertIn("process_group.py" if failure == "missing" else "fixture helper diagnostic", result.stderr)
                self.assertTrue((self.root / "session/locks/cargo.d").exists())
                self.assertIsNone(child.poll(), "helper refusal must not signal the individual child")
                shutil.rmtree(self.root / "session")

    def test_verify_forward_uses_its_local_helper_without_an_individual_signal(self) -> None:
        self.fake_helper(0)
        forward = self.forward()
        with patch.dict(os.environ, self.environment, clear=True), patch.object(os, "kill") as individual:
            forward(signal.SIGTERM, None)
        individual.assert_not_called()
        self.assertTrue((self.root / "helper-arguments").read_text().endswith(f" {signal.SIGTERM}"))

    def test_verify_helper_failure_reports_the_cause_without_individual_fallback(self) -> None:
        forward = self.forward()
        for failure in ("missing", "refused"):
            with self.subTest(failure=failure):
                self.fake_helper(2)
                if failure == "missing":
                    (self.root / "scripts/lib/process_group.py").unlink()
                with patch.dict(os.environ, self.environment, clear=True), patch.object(os, "kill") as individual:
                    with self.assertRaises(SystemExit) as refused:
                        forward(signal.SIGTERM, None)
                individual.assert_not_called()
                self.assertIn("process group helper failed", str(refused.exception))
                self.assertIn("process_group.py" if failure == "missing" else "fixture helper diagnostic", str(refused.exception))

    def test_verify_only_uses_individual_fallback_for_a_missing_group(self) -> None:
        self.fake_helper(3)
        forward = self.forward()
        with patch.dict(os.environ, self.environment, clear=True), patch.object(os, "kill") as individual:
            forward(signal.SIGTERM, None)
        arguments = (self.root / "helper-arguments").read_text().split()
        individual.assert_called_once_with(int(arguments[0]), signal.SIGTERM)


class ProcessGroupSourceTests(unittest.TestCase):
    def test_guard_finds_planted_python_shell_and_heredoc_sends(self) -> None:
        python_send = "os." + "killpg"
        shell_send = "ki" + "ll"
        cases = {
            "raw.py": f"import os\n{python_send}(pid, 15)\n",
            "alias.py": "import os as platform\nplatform." + "killpg(pid, 15)\n",
            "direct.py": "from os import " + "killpg as send\nsend(pid, 15)\n",
            "raw.sh": f'{shell_send} -TERM -- "-$CHILD_PID"\n',
            "numeric.sh": f"{shell_send} -9 -12345\n",
            "equals.sh": f"{shell_send} = 0\n",
            "command_equals.sh": f"command {shell_send} = 0\n",
            "nested_equals.sh": f'bash -c "{shell_send} = 0"\n',
            "nested_equals.py": f"import subprocess\nsubprocess.run(['bash', '-c', '{shell_send} = 0'])\n",
            "shell_equals.py": f"import subprocess\nsubprocess.run('{shell_send} = 0', shell=True)\n",
            "system_equals.py": f"import os\nos.system('{shell_send} = 0')\n",
            "assignment_shell.py": f"script = 'x=1\\n{shell_send} -TERM -0'\n",
            "redirect_stderr.sh": f"{shell_send} -TERM -0 2>/dev/null\n",
            "redirect_stdin.sh": f"{shell_send} -TERM -0 < /dev/null\n",
            "redirect_both.sh": f"{shell_send} -TERM 0&>/dev/null\n",
            "redirect_both_append.sh": f"{shell_send} -TERM 0&>>/dev/null\n",
            "process_substitution_input.sh": f"cat <({shell_send} -TERM -0)\n",
            "process_substitution_output.sh": f"cat >({shell_send} -TERM -0)\n",
            "redirect_process_substitution_input.sh": f"cat < <({shell_send} -TERM -0)\n",
            "redirect_process_substitution_output.sh": f"cat > >({shell_send} -TERM -0)\n",
            "spaced_descriptor.sh": f"{shell_send} -TERM 0 >/dev/null\n",
            "quoted_descriptor.sh": f'{shell_send} -TERM "0">/dev/null\n',
            "quoted_operator.sh": f'{shell_send} -TERM ">" 0\n',
            "continued.sh": f'{shell_send} -TERM \\\n-- "-$CHILD_PID"\n',
            "no_extension": f'#!/bin/bash\n{shell_send} -- "-$CHILD_PID"\n',
            "lib/process_group.py": f"def send_process_group(pid, sig):\n    {python_send}(pid, sig)\n{python_send}(pid, sig)\n",
            "heredoc.sh": f"python3 - <<'PY'\nimport os\n{python_send}(pid, 15)\nPY\n",
        }
        with tempfile.TemporaryDirectory() as directory:
            scripts = Path(directory)
            for name, source in cases.items():
                (scripts / name).parent.mkdir(parents=True, exist_ok=True)
                _ = (scripts / name).write_text(source)
            _ = (scripts / "safe.sh").write_text(
                'python3 scripts/lib/process_group.py "$CHILD_PID" TERM\nkill -TERM "$CHILD_PID"\n')
            _ = (scripts / "prose.py").write_text(
                f"body = 'Type ! {shell_send} -TERM -12345 in the other session.'\n"
                + f'''reason = 'the body says to type "{shell_send} -TERM -12345"'\n''')
            safe_cases = {
                "worker.py": """worker = \"\"\"
    kill = 'put-object' in arguments if during_launch < 0 else 'run-instances' in arguments if during_launch else 'get-object' in arguments and arguments[arguments.index('--key') + 1].endswith('/result.json')
\"\"\"
""",
                "annotated_worker.py": 'worker = "kill: bool = during_launch < 0"\n',
                "spaced_annotation_worker.py": 'worker = "kill : bool = during_launch < 0"\n',
            }
            for number, redirect in enumerate(("<", ">", ">>", "<<", "<<<", ">&", "<&", "&>", "2>", "0>")):
                name = f"redirect_before_group_{number}.sh"
                cases[name] = f"{shell_send} -TERM {redirect} /dev/null -- -0\n"
                _ = (scripts / name).write_text(cases[name])
                safe_cases[f"redirect_target_{number}.sh"] = f"{shell_send} -TERM {redirect} 0\n"
            for name, source in safe_cases.items():
                _ = (scripts / name).write_text(source)
            found = {finding.split(":", 1)[0] for finding in unguarded_group_signals(scripts)}
            self.assertEqual(found, set(cases))

    def test_guard_finds_zero_groups_nested_shells_and_embedded_python_aliases(self) -> None:
        shell_send = "ki" + "ll"
        attribute = "kill" + "pg"
        cases = {
            "zero.sh": f"{shell_send} -TERM -- 0\n",
            "negative_zero.sh": f'{shell_send} -TERM -- "-0"\n',
            "nested.sh": f"bash -c '{shell_send} -TERM -- \"-$PID\"'\n",
            "nested_python.py": f"import subprocess\nsubprocess.run(['bash', '-c', '{shell_send} -TERM -- 0'])\n",
            "heredoc.sh": f"python3 - <<'PY'\nimport os as platform\nplatform.{attribute}(pid, 15)\nPY\n",
            "attribute.py": f"get_platform().{attribute}(pid, 15)\n",
            "bare.py": f"{attribute}(pid, 15)\n",
        }
        with tempfile.TemporaryDirectory() as directory:
            scripts = Path(directory)
            for name, source in cases.items():
                _ = (scripts / name).write_text(source)
            found = {finding.split(":", 1)[0] for finding in unguarded_group_signals(scripts)}
            self.assertEqual(found, set(cases))


if __name__ == "__main__":
    _ = unittest.main()
